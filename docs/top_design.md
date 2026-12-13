# top design：组件之间的数据类型与接口

> 目的：把 [structure.md](structure.md) 里的部件拆到「可以对着写代码」的粒度——先只到**组件边界**：每个跨部件传递的消息用什么类型、走哪个接口、多大、什么时候算成功或失败。函数内部实现与类成员留到 low design。
> 本文只规定接口与数据，不规定算法实现。

## 1. 范围与设计约束

- 覆盖范围：structure.md 里的九个部件——用户与 lead、MCP 工具面、任务调度器、注册表、ACP 客户端、进程管理、任务账本、事件入口、审计日志、看板导出，以及 worker 与外部事件源。
- 不在本文：函数内部逻辑、SQL 语句、性能优化。

| 编号 | 设计约束 |
| --- | --- |
| C1 | 一个 `task_id` 只能有一个终态（`done` / `failed` / `cancelled`），状态切换只走允许的路径 |
| C2 | 一个 `agent_id` 同时最多持有 1 个 `running` 任务 |
| C3 | 所有跨部件请求都带 `trace_id`，审计行里必须出现同一个 `trace_id` |
| C4 | 所有带 `since_seq` 的查询返回 `seq > since_seq`，`next_seq` 只增不减 |
| C5 | `task.assign`、`task.complete`、`ask.answer` 对同一 `(actor, client_request_id)` 重复调用返回同一结果 |
| C6 | 审计行首尾相接（`prev_hash` / `hash`），任何删改都会在下一行暴露 |
| C7 | 同一条 lead 通知（`task_id` + `kind` + `summary` 哈希）只能落到推送或收件箱之一；24 小时内重复调用返回首次 `LeadDelivery` |

## 2. 类型约定

- 代码侧：Python 3.12 的不可变数据类（`@dataclass(frozen=True, slots=True)`），跨线程传递安全。
- 线缆侧：MCP 与 ACP 都用 JSON-RPC 2.0 + JSON，字段名 `snake_case` 原样透传；时间一律 ISO 8601 UTC 毫秒字符串，例如 `2026-12-12T10:21:33.512Z`。
- 未知字段：接收方忽略并保留（写审计时原样存 `args`），保证加字段不破坏旧实现。
- 版本：审计行带 `schema_version`；工具参数只加可选字段，破坏性变更换工具名（如 `task.assign_v2`）。
- 错误：接口返回 `Ack` 或带 `error` 的结果，错误码见第 6 节；异常不跨进程边界。

## 3. 标量类型

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `TaskId` | `int` | 任务编号，账本自增 | 无 |
| `AgentId` | `str` | 在册 Agent 名，如 `worker-A` | 无 |
| `TemplateName` | `str` | 可拉起模板名，如 `claude-worker` | 无 |
| `SessionId` | `str` | ACP 会话句柄 | 无 |
| `QuestionId` | `str` | 待决策编号 | 无 |
| `MessageId` | `str` | 同侪消息编号 | 无 |
| `EventId` | `str` | 外部事件编号 | 无 |
| `TraceId` | `str` | 一次请求或轮次的追踪号 | 无 |
| `Seq` | `int` | 单调递增序号，用于增量查询 | 无 |
| `Timestamp` | `str` | ISO 8601 UTC 毫秒时间字符串 | 无 |
| `Sha256` | `str` | 内容摘要，`sha256:<hex>` 形式 | 无 |
| `Capability` | `str` | 能力标签，如 `python`、`docs` | 无 |

## 4. 枚举

### 4.1 TaskState

任务状态。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `QUEUED` | `str` | 已入队，尚未派发 | `"queued"` |
| `RUNNING` | `str` | 已派给 worker，轮次进行中 | `"running"` |
| `BLOCKED` | `str` | 等人决策或补信息，暂停推进 | `"blocked"` |
| `DONE` | `str` | 已交结果并被接收 | `"done"` |
| `FAILED` | `str` | 执行失败或重试耗尽 | `"failed"` |
| `CANCELLED` | `str` | lead 撤回或改派 | `"cancelled"` |

### 4.2 AgentState

Agent 忙闲。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `IDLE` | `str` | 在线且空闲，可接活 | `"idle"` |
| `BUSY` | `str` | 在线但正持有一个任务 | `"busy"` |
| `OFFLINE` | `str` | 进程不在或会话失效 | `"offline"` |

### 4.3 ProcessState

子进程状态。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `STARTING` | `str` | 已拉起，尚未完成握手 | `"starting"` |
| `READY` | `str` | 握手完成，可派活 | `"ready"` |
| `EXITED` | `str` | 进程已正常退出 | `"exited"` |
| `FAILED` | `str` | 进程异常退出或拉起失败 | `"failed"` |

### 4.4 PeerKind

同侪消息意图。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `INFORM` | `str` | 知会，不要求回复 | `"inform"` |
| `REQUEST` | `str` | 请求，要求对方回复 | `"request"` |
| `REPLY` | `str` | 对某条请求的回复 | `"reply"` |

### 4.5 EventType

外部事件类型。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `CI_STATUS` | `str` | CI 构建状态变化 | `"ci_status"` |
| `GIT_PUSH` | `str` | 仓库收到新提交 | `"git_push"` |
| `TIMER` | `str` | 定时器触发 | `"timer"` |
| `FILE_CHANGED` | `str` | 被监视文件发生变化 | `"file_changed"` |
| `EXTERNAL` | `str` | 其它外部系统推来的事件 | `"external"` |

### 4.6 DecisionSource

决策来源，写审计用。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `RULE` | `str` | 命中放行或拒绝规则，自动裁决 | `"rule"` |
| `LEAD` | `str` | lead 在自治范围内自行判断 | `"lead"` |
| `USER` | `str` | 升级给用户，由用户拍板 | `"user"` |
| `TIMEOUT` | `str` | 无人应答超时，按拒绝处理 | `"timeout"` |

### 4.7 PermissionDecision

权限应答取值。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ALLOW_ONCE` | `str` | 仅本次放行 | `"allow_once"` |
| `ALLOW_ALWAYS` | `str` | 本会话内同类请求都放行 | `"allow_always"` |
| `REJECT` | `str` | 拒绝本次请求 | `"reject"` |

### 4.8 ErrorCode

错误码。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `INVALID_ARGUMENT` | `str` | 参数缺失、超长、`deadline` 已过 | `"invalid_argument"` |
| `NOT_FOUND` | `str` | 任务、Agent 或待决策不存在 | `"not_found"` |
| `CONFLICT` | `str` | worker 忙、任务已终态、问题已答 | `"conflict"` |
| `UNAVAILABLE` | `str` | 进程不在、会话失效、hub 正在关闭 | `"unavailable"` |
| `TIMEOUT` | `str` | 长轮询到点、轮次超时 | `"timeout"` |
| `DENIED` | `str` | 权限被规则或决策拒绝 | `"denied"` |
| `INTERNAL` | `str` | 未预期异常 | `"internal"` |

## 5. 数据结构

每个类给一段说明加一张字段表，列依次是名称、类型、功能、默认值；「无」表示必填。

### 5.1 ErrorEnvelope

跨接口的错误详情，嵌在 `Ack` 或结果里。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `code` | `ErrorCode` | 错误码，调用方据此决定重试还是换方案 | 无 |
| `message` | `str` | 一句话说明，给人看 | 无 |
| `details` | `dict[str, str] \| None` | 补充信息，如冲突的 `task_id` | `None` |

### 5.2 Ack

通用受理回执。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 是否成功 | 无 |
| `error` | `ErrorEnvelope \| None` | 失败原因，成功时为 `None` | `None` |

### 5.3 RequestMeta

每个请求都带的元信息。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `trace_id` | `TraceId` | 串起同一次请求的所有审计行 | 无 |
| `actor` | `str` | 发起方：`lead`、`worker-A`、`hub`、`external:<来源>` | 无 |
| `client_request_id` | `str \| None` | 幂等键，重复提交返回同一结果 | `None` |

### 5.4 AgentTemplate

可拉起的 Agent 模板。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `name` | `TemplateName` | 模板名，lead 点名时用 | 无 |
| `adapter` | `str` | 适配器：`claude` / `codex` / `dsh` / `gemini` | 无 |
| `command` | `str` | 启动命令 | 无 |
| `args` | `tuple[str, ...]` | 命令参数 | `()` |
| `workdir` | `str` | 工作目录 | 无 |
| `env_keys` | `tuple[str, ...]` | 需要注入的环境变量键名，只存键不存值 | `()` |

### 5.5 AgentDescriptor

在册 Agent 的当前快照。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 在册名 | 无 |
| `template` | `TemplateName` | 由哪个模板拉起 | 无 |
| `capabilities` | `tuple[Capability, ...]` | 能力标签，lead 选人与调度校验用 | `()` |
| `state` | `AgentState` | 忙闲状态 | `AgentState.IDLE` |
| `current_task` | `TaskId \| None` | 当前持有的任务号 | `None` |
| `pid` | `int \| None` | 进程号，进程不在时为 `None` | `None` |
| `started_at` | `Timestamp \| None` | 进程启动时间 | `None` |

### 5.6 AgentPage

`agent.list` 的返回：候选人与可拉起模板。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agents` | `tuple[AgentDescriptor, ...]` | 在册 Agent 快照 | `()` |
| `templates` | `tuple[AgentTemplate, ...]` | 可拉起模板，供 lead 决定是否新建 | `()` |

### 5.7 TaskSpec

lead 派活时的任务描述，`task.assign` 的请求体。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `goal` | `str` | 任务目标，上限 8 KiB | 无 |
| `acceptance` | `str` | 验收标准，上限 2 KiB | 无 |
| `deadline` | `Timestamp` | 截止时间，必须晚于当前时间 | 无 |
| `worker` | `str` | lead 点名的在册名或模板名 | 无 |
| `capabilities` | `tuple[Capability, ...]` | 要求的能力标签，供调度校验覆盖 | `()` |

### 5.8 Task

账本里的任务记录。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 任务编号 | 无 |
| `spec` | `TaskSpec` | 原始任务描述 | 无 |
| `state` | `TaskState` | 当前状态 | `TaskState.QUEUED` |
| `assignee` | `AgentId \| None` | 实际执行的 worker | `None` |
| `attempts` | `int` | 已尝试次数，用于重试上限 | `0` |
| `created_at` | `Timestamp` | 创建时间 | 无 |
| `updated_at` | `Timestamp` | 最近一次状态变化时间 | 无 |
| `refs` | `tuple[str, ...]` | 指回旧任务、提交或文件 | `()` |

### 5.9 TaskReceipt

`task.assign` 的返回，表示是否受理。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 任务编号 | 无 |
| `state` | `TaskState` | 受理后的状态，通常为 `queued` | 无 |
| `accepted` | `bool` | 是否受理 | 无 |
| `error` | `ErrorEnvelope \| None` | 不受理的原因 | `None` |

### 5.10 TaskEvent

一次状态变化记录，供 `task.status` 与审计还原。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `seq` | `Seq` | 全局递增序号 | 无 |
| `task_id` | `TaskId` | 所属任务 | 无 |
| `from_state` | `TaskState \| None` | 变化前状态，新建时为 `None` | `None` |
| `to_state` | `TaskState` | 变化后状态 | 无 |
| `cause` | `str` | 触发原因，人可读 | 无 |
| `at` | `Timestamp` | 发生时间 | 无 |

### 5.11 TaskResult

worker 交结果，`task.complete` 的请求体。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 所属任务 | 无 |
| `summary` | `str` | 结果摘要，上限 16 KiB | 无 |
| `refs` | `tuple[str, ...]` | 证据：提交、文件、产物路径，最多 32 项 | `()` |
| `usage` | `dict[str, int] \| None` | token 或调用次数等用量 | `None` |

### 5.12 TaskView

`task.status` 的返回。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task` | `Task` | 任务当前快照 | 无 |
| `last_events` | `tuple[TaskEvent, ...]` | 最近若干条状态变化 | `()` |

### 5.13 TaskFilter

`task.list` 的查询条件。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `state` | `TaskState \| None` | 只看某个状态 | `None` |
| `worker` | `AgentId \| None` | 只看某个 worker 的任务 | `None` |
| `limit` | `int` | 返回条数上限，1..200 | `50` |

### 5.14 TaskListPage

`task.list` 的返回。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `tasks` | `tuple[Task, ...]` | 任务列表 | `()` |
| `next_cursor` | `str \| None` | 下一页游标，无更多时为 `None` | `None` |

### 5.15 PeerMessage

worker 之间经 hub 中转的消息。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `message_id` | `MessageId` | 消息编号 | 无 |
| `task_id` | `TaskId` | 所属任务，消息随任务生命周期失效 | 无 |
| `sender` | `AgentId` | 发送方 | 无 |
| `recipient` | `AgentId` | 接收方，单播 | 无 |
| `kind` | `PeerKind` | 知会、请求或回复 | `PeerKind.INFORM` |
| `body` | `str` | 正文，上限 4 KiB | 无 |
| `refs` | `tuple[str, ...]` | 引用：消息号、文件、任务号 | `()` |
| `created_at` | `Timestamp` | 发送时间 | 无 |

### 5.16 PeerDelivery

`peer.send` 的返回，说明投递结果。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `status` | `str` | `delivered` 已入收件箱 / `queued` 等对方来取 / `undeliverable` 不可达 | 无 |
| `message_id` | `MessageId` | 消息编号 | 无 |
| `reason` | `str \| None` | 不可达时的原因 | `None` |

### 5.17 InboxQuery

`peer.inbox` 的查询条件。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `recipient` | `AgentId` | 谁的收件箱 | 无 |
| `task_id` | `TaskId \| None` | 只取某任务的消息 | `None` |
| `since_seq` | `Seq \| None` | 从哪个序号之后取 | `None` |
| `timeout_s` | `int` | 长轮询等待秒数，1..60 | `30` |

### 5.18 InboxPage

`peer.inbox` 的返回。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `messages` | `tuple[PeerMessage, ...]` | 本次取到的消息 | `()` |
| `next_seq` | `Seq` | 下次续取的游标 | 无 |
| `remaining` | `int` | 还没取走的条数 | `0` |

### 5.19 RawEvent

外部投递进来的原始事件，`ingest` 的入参。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `type` | `EventType` | 事件类型 | 无 |
| `source` | `str` | 来源标识：`gitea`、`ci`、`timer`、`fs`、脚本名 | 无 |
| `payload` | `dict[str, object] \| None` | 事件载荷，上限 16 KiB | `None` |
| `task_id` | `TaskId \| None` | 关联任务，可空 | `None` |

### 5.20 ExternalEvent

归一化并落库之后的事件。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `event_id` | `EventId` | 事件编号 | 无 |
| `seq` | `Seq` | 全局递增序号，订阅游标 | 无 |
| `type` | `EventType` | 事件类型 | 无 |
| `source` | `str` | 来源标识 | 无 |
| `task_id` | `TaskId \| None` | 关联任务 | `None` |
| `payload_hash` | `Sha256` | 载荷摘要，载荷超限时只留它 | 无 |
| `payload` | `dict[str, object] \| None` | 载荷本身，超限时为 `None` | `None` |
| `occurred_at` | `Timestamp` | 事件发生时间 | 无 |

### 5.21 EventQuery

`event.inbox` 与 `event.list` 的查询条件。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `types` | `tuple[EventType, ...]` | 只取这些类型，空表示全部 | `()` |
| `task_id` | `TaskId \| None` | 只取某任务相关事件 | `None` |
| `since_seq` | `Seq \| None` | 从哪个序号之后取 | `None` |
| `timeout_s` | `int` | 长轮询秒数，0 表示只取当前 | `30` |

### 5.22 EventPage

事件查询的返回。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `events` | `tuple[ExternalEvent, ...]` | 本次取到的事件 | `()` |
| `next_seq` | `Seq` | 下次续取的游标 | 无 |
| `remaining` | `int` | 剩余条数 | `0` |

### 5.23 PermissionAsk

worker 被拦时 hub 生成的问题。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 问题编号 | 无 |
| `task_id` | `TaskId` | 关联任务 | 无 |
| `agent_id` | `AgentId` | 发起请求的 worker | 无 |
| `tool` | `str` | 要调用的工具名 | 无 |
| `command` | `str \| None` | 要执行的命令，非执行类工具为 `None` | `None` |
| `paths` | `tuple[str, ...]` | 涉及的路径 | `()` |
| `options` | `tuple[PermissionDecision, ...]` | 允许的答案集合 | 无 |
| `expires_at` | `Timestamp` | 超时时间，到点按拒绝处理 | 无 |

### 5.24 PendingQuestion

`ask.pending` 返回的一条待决策。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ask` | `PermissionAsk` | 问题详情 | 无 |
| `remaining_s` | `int` | 剩余秒数 | 无 |

### 5.25 PendingPage

`ask.pending` 的返回。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `questions` | `tuple[PendingQuestion, ...]` | 待决策清单 | `()` |

### 5.26 DecisionAnswer

lead 的答复，`ask.answer` 的请求体。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 回答哪一个问题 | 无 |
| `decision` | `PermissionDecision` | 放行一次、本会话放行或拒绝 | 无 |
| `text` | `str` | 权限请求时是理由，elicitation 时是答案正文，上限 4 KiB | 无 |
| `source` | `DecisionSource` | 决策来源，写审计 | 无 |

### 5.27 AuditRecord

一条审计记录，对应 JSON Lines 里的一行。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ts` | `Timestamp` | 发生时间 | 无 |
| `seq` | `Seq` | 全局递增序号，缺号即可疑 | 无 |
| `schema_version` | `int` | 日志格式版本 | `1` |
| `layer` | `str` | 所属层：`acp` / `mcp` / `sched` / `proc` / `event` / `decision` / `hub` | 无 |
| `kind` | `str` | 层内事件名，如 `tools/call` | 无 |
| `actor` | `str` | 发起方 | 无 |
| `target` | `str` | 接收方 | 无 |
| `task_id` | `TaskId \| None` | 关联任务 | `None` |
| `trace_id` | `TraceId \| None` | 追踪号 | `None` |
| `direction` | `str` | `in` / `out` / `internal` | 无 |
| `method` | `str \| None` | 协议方法或工具名 | `None` |
| `args_hash` | `Sha256 \| None` | 参数摘要 | `None` |
| `args` | `dict[str, object] \| None` | 脱敏后的参数 | `None` |
| `result` | `str` | `ok` / `error:<code>` / `denied` / `timeout` | 无 |
| `duration_ms` | `int \| None` | 处理耗时 | `None` |
| `prev_hash` | `Sha256` | 上一行的哈希 | 无 |
| `hash` | `Sha256` | 本行哈希 | 无 |

### 5.28 ProcessInfo

进程管理对外汇报的一条状态。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 所属 Agent | 无 |
| `state` | `ProcessState` | 进程状态 | 无 |
| `pid` | `int \| None` | 进程号 | `None` |
| `command` | `str` | 启动命令 | 无 |
| `started_at` | `Timestamp \| None` | 启动时间 | `None` |
| `exit_code` | `int \| None` | 退出码，未退出时为 `None` | `None` |
| `restarts` | `int` | 已重启次数 | `0` |

### 5.29 Snapshot

看板导出的一份全量快照。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `generated_at` | `Timestamp` | 生成时间 | 无 |
| `agents` | `tuple[AgentDescriptor, ...]` | Agent 快照 | `()` |
| `tasks` | `tuple[Task, ...]` | 任务快照 | `()` |
| `processes` | `tuple[ProcessInfo, ...]` | 进程快照 | `()` |
| `counters` | `dict[str, int]` | 计数：在线数、排队数、失败数等 | `{}` |

### 5.30 ProgressEvent

执行进度的一条记录，worker 侧产生、账本存储、lead 侧读取。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `seq` | `Seq` | 全局递增序号，增量拉取用 | 无 |
| `task_id` | `TaskId` | 所属任务 | 无 |
| `kind` | `str` | 进度类型：`text` / `tool` / `state` | 无 |
| `summary` | `str` | 一行摘要，如「改了 3 个文件」 | 无 |
| `at` | `Timestamp` | 发生时间 | 无 |

### 5.31 TaskProgressPage

`task.progress` 的返回。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 所属任务 | 无 |
| `events` | `tuple[ProgressEvent, ...]` | 增量进度事件 | `()` |
| `next_seq` | `Seq` | 下次续取的游标 | 无 |
| `task_state` | `TaskState` | 当前任务状态 | 无 |

### 5.32 LeadNotice

一条投给 lead 的结果或待决策通知：终态通知与超时后的 `awaiting_decision` 由调度器组装，升级时的 `awaiting_decision` 由 ACP 客户端组装；统一经 ACP 客户端投递。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 通知对应哪个任务 | 无 |
| `kind` | `str` | `task_done` / `task_failed` / `task_cancelled` / `awaiting_decision` | 无 |
| `state` | `TaskState \| None` | 生成通知时的任务状态；无任务态的待决策为 `None` | `None` |
| `summary` | `str` | 通知正文摘要，含任务号、状态、目标摘要与结果摘要，上限 2 KiB | 无 |
| `reason` | `str \| None` | 失败或取消原因，正常完成时为 `None` | `None` |
| `refs` | `tuple[str, ...]` | 证据线索，最多 8 项 | `()` |
| `at` | `Timestamp` | 生成时间 | 无 |

### 5.33 LeadDelivery

一次 lead 通知的投递结果，保证推送与收件箱二选一。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `status` | `str` | `delivered` 当轮推送成功 / `inboxed` 已落 lead 收件箱 | 无 |
| `message_id` | `MessageId \| None` | `inboxed` 时写入收件箱的消息号 | `None` |
| `session_id` | `SessionId \| None` | `delivered` 时被推送的 lead 会话 | `None` |
| `at` | `Timestamp` | 投递时间 | 无 |

### 5.34 TaskWaitResult

`task.wait` 的返回：终态快照与结果，或到点时的当前快照。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task` | `TaskView` | 任务当前快照 | 无 |
| `result` | `TaskResult \| None` | 任务为 `done` 时的结果，其余状态为 `None` | `None` |
| `timed_out` | `bool` | 是否到点返回；终态返回为 `False` | `False` |


## 6. 组件接口

约定：`→` 请求到响应（同步调用或 RPC），`⇢` 只发通知不回执。

### 6.1 MCP 工具面

```python
# 任务
agent.list(AgentQuery) -> AgentPage
task.assign(TaskSpec, RequestMeta) -> TaskReceipt
task.status(TaskId) -> TaskView
task.list(TaskFilter) -> TaskListPage
task.progress(task_id: TaskId, since_seq: Seq = 0, limit: int = 50) -> TaskProgressPage
task.wait(task_id: TaskId, timeout_s: int = 30) -> TaskWaitResult
task.complete(TaskResult, RequestMeta) -> Ack
task.cancel(TaskId, reason: str, RequestMeta) -> Ack
# 同侪
peer.send(PeerMessage, RequestMeta) -> PeerDelivery
peer.inbox(InboxQuery) -> InboxPage
peer.reply(message_id: MessageId, body: str, RequestMeta) -> Ack
# 人工决策
ask.pending(TaskId | None) -> PendingPage
ask.answer(DecisionAnswer, RequestMeta) -> Ack
# 外部事件
event.inbox(EventQuery) -> EventPage
event.list(EventQuery) -> EventPage
```

`AgentQuery` 是 `{capability: Capability | None}` 的查询对象。所有工具返回都附 `unread_peer` 与 `unread_event` 两个计数。

### 6.2 任务调度器

```python
submit(spec: TaskSpec) -> TaskReceipt
dispatch(task_id: TaskId) -> DispatchOutcome          # dispatched / queued / rejected
on_round_finished(task_id: TaskId, outcome: RoundOutcome) -> None
on_permission_timeout(question_id: QuestionId) -> None
cancel(task_id: TaskId, reason: str) -> Ack
release_agent(agent_id: AgentId) -> None
```

`DispatchOutcome = {status, task_id, agent_id?, error?}`；`RoundOutcome = {task_id, stop_reason, error?}`。

### 6.3 注册表

```python
register(descriptor: AgentDescriptor) -> Ack
occupy(agent_id: AgentId, task_id: TaskId) -> bool     # False 表示已被占用或离线
release(agent_id: AgentId) -> Ack
mark_offline(agent_id: AgentId, reason: str) -> Ack
get(agent_id: AgentId) -> AgentDescriptor | None
page(query: AgentQuery) -> AgentPage
```

### 6.4 任务账本

```python
create_task(spec: TaskSpec) -> Task
transition(task_id: TaskId, to: TaskState, cause: str, at: Timestamp) -> TaskEvent
attach_result(result: TaskResult) -> Ack
task(task_id: TaskId) -> Task | None
result(task_id: TaskId) -> TaskResult | None
events(task_id: TaskId, since_seq: Seq = 0) -> tuple[TaskEvent, ...]
page(filter: TaskFilter) -> TaskListPage
rebuild_from_audit(audit_dir: str) -> Ack              # 灾备：从审计重放
```

账本的同侪消息接口（`append_message(PeerMessage) -> Seq`、`inbox(InboxQuery) -> InboxPage`、`reply(...) -> Ack`）见任务账本 design 的 7.9–7.11；其中 `hub → lead`、`kind = inform` 的系统通知允许挂在终态任务上，其余同侪消息仍拒绝终态任务（终态后要沟通只能新开任务）。

### 6.5 ACP 客户端

```python
ensure_session(agent: AgentDescriptor) -> SessionHandle
prompt(session: SessionId, text: str) -> RoundOutcome
async notify_lead(notice: LeadNotice, meta: RequestMeta) -> LeadDelivery
cancel(session: SessionId) -> Ack
close(session: SessionId) -> Ack
# 反向回调，由 hub 注册
on_update(session: SessionId, update: ProgressEvent) -> None
on_permission(session: SessionId, ask: PermissionAsk) -> PermissionDecision
```

`ProgressEvent = {kind, summary, at}`；`SessionHandle = {session_id, agent_id, capabilities}`。`notify_lead` 按 C7 推送与收件箱二选一；`wake_task` 是 MCP 工具面注册给调度器的回调（不是 MCP 工具），只在任务进入终态后调用。

### 6.6 进程管理

```python
spawn(template: AgentTemplate, reason: str) -> ProcessInfo
stop(agent_id: AgentId, reason: str) -> Ack
status(agent_id: AgentId) -> ProcessInfo | None
on_exit(agent_id: AgentId, exit_code: int) -> None
```

### 6.7 事件入口

```python
ingest(raw: RawEvent) -> ExternalEvent      # 校验、归一化、落库、唤醒
wake(event: ExternalEvent) -> None          # 唤醒匹配的挂起订阅
```

### 6.8 审计日志

```python
emit(record: AuditRecord) -> None           # 入队；队列满则阻塞生产者
flush() -> Ack                              # 测试与退出前强制落盘
last_hash() -> Sha256                       # 供下一行接链
```

### 6.9 看板导出

```python
export(snapshot: Snapshot) -> str           # 返回状态目录路径
schedule(interval_s: int = 2) -> None
```

## 7. 接口总表

| 从 | 到 | 通道 | 接口（请求 → 响应） | 同步性 |
| --- | --- | --- | --- | --- |
| lead | MCP 工具面 | MCP `tools/call` | `agent.list` / `task.assign` / `ask.answer` | 同步 |
| worker | MCP 工具面 | MCP `tools/call` | `task.complete`、`peer.*`、`event.inbox` | 同步（长轮询） |
| lead | MCP 工具面 | MCP `tools/call` | `task.progress`（看执行进度） | 同步 |
| lead | MCP 工具面 | MCP `tools/call` | `task.wait`（同一 turn 内等任务到终态） | 同步（长轮询，≤ 60 s） |
| MCP 工具面 | 注册表 | 函数调用 | `page` / `occupy` / `release` | 同步 |
| MCP 工具面 | 任务账本 | 函数调用 | `create_task` / `page` / `task` / `result` | 同步 |
| MCP 工具面 | 任务调度器 | 函数调用 | `submit` / `dispatch` / `cancel` | 同步 |
| 任务调度器 | 注册表 | 函数调用 | `occupy` / `release` / `get` | 同步 |
| 任务调度器 | ACP 客户端 | 函数调用 | `ensure_session` / `prompt` / `notify_lead` | 异步（开轮次即返回控制权） |
| 任务调度器 | 任务账本 | 函数调用 | `transition` / `attach_result` / `result` | 同步 |
| 任务调度器 | MCP 工具面 | 回调 | `wake_task(task_id, TaskView)` | 通知 |
| 任务调度器 | 进程管理 | 函数调用 | `spawn` / `stop` | 异步（spawn 返回即算提交） |
| ACP 客户端 | worker | ACP `session/prompt` | `prompt(text)` → `RoundOutcome` | 轮次级异步 |
| ACP 客户端 | lead | ACP `session/prompt` | `notify_lead` 推送：同一会话开新 turn | 提交即返回 |
| ACP 客户端 | 任务账本 | 函数调用 | `append_message`（忙或无会话时写 lead 收件箱） | 同步 |
| worker | ACP 客户端 | ACP 通知与请求 | `session/update`、`request_permission` | 流式 |
| ACP 客户端 | 任务调度器 | 回调 | `on_round_finished` | 通知 |
| 外部系统 | 事件入口 | Unix socket / CLI | `ingest(RawEvent)` → `ExternalEvent` | 同步回执 |
| 事件入口 | 任务账本 | 函数调用 | 写事件行并分配 `seq` | 同步 |
| 事件入口 | MCP 工具面 | 回调 | `wake(event)` | 通知 |
| 所有部件 | 审计日志 | 函数调用 | `emit(AuditRecord)` | 入队即返回 |

## 8. 错误码语义

| 错误码 | 触发点 | 调用方该怎么做 |
| --- | --- | --- |
| `invalid_argument` | 参数缺失、字段超长、`deadline` 已过 | 修参数重试，不重试同参数 |
| `not_found` | `task_id` / `agent_id` / `question_id` 不存在 | 拉 `task.list` 或 `agent.list` 刷新 |
| `conflict` | worker 忙、任务终态、问题已答 | 换目标或等终态释放，不循环重试 |
| `unavailable` | 进程不在、会话失效、hub 正在关闭 | 退避重试；lead 可改派 |
| `timeout` | 长轮询到点、轮次超时 | 带 `since_seq` 继续；超时不算失败 |
| `denied` | 权限被规则或决策拒绝 | 换方案，不重复请求同一命令 |
| `internal` | 未预期异常 | 带 `trace_id` 报给 lead，写审计 |

## 9. 数据量与配额

| 字段 | 上限 | 超限行为 |
| --- | --- | --- |
| `TaskSpec.goal` | 8 KiB | `invalid_argument` |
| `TaskSpec.acceptance` | 2 KiB | `invalid_argument` |
| `TaskResult.summary` | 16 KiB | 截断并在 `refs` 留全文路径，同时写审计 |
| `TaskResult.refs` | 32 项、每项 256 B | `invalid_argument` |
| `PeerMessage.body` | 4 KiB | `invalid_argument` |
| `RawEvent.payload` | 16 KiB | 只存 `payload_hash` 与截断摘要，原始载荷落盘留档 |
| `DecisionAnswer.text` | 4 KiB | `invalid_argument` |
| `LeadNotice.summary` | 2 KiB | 截断到 2 KiB 并在审计留 `summary_hash` 与长度 |
| `LeadNotice.refs` | 8 项、每项 256 B | 截断到前 8 项 |
| `TaskWaitResult` | 1 个任务快照 + 至多 1 个结果 | 只读，不分页 |
| `task.wait.timeout_s` | 1..60 | 夹到边界；只读调用不记录事件 |
| 审计单行 | 8 KiB | 参数超限只留哈希与键名 |
| `timeout_s` | 1..60（`event.inbox` 允许 0） | 夹到边界并写事件 |
| `TaskFilter.limit` | 1..200 | 夹到边界 |

## 10. 用接口重画的流程图

### 10.1 接口视角：谁调用谁、带什么类型

```mermaid
flowchart LR
    subgraph EXT["外部"]
        SRC["外部事件源"]
        USR["用户"]
    end
    subgraph HUB["hub 进程"]
        MCP["MCP 工具面"]
        SCH["任务调度器"]
        REG["注册表"]
        ACPC["ACP 客户端"]
        PMGR["进程管理"]
        K["任务账本"]
        ENT["事件入口"]
        AUD["审计日志"]
    end
    LEAD["lead"]
    W["worker"]

    USR -->|"自然语言"| LEAD
    LEAD -->|"agent.list / task.assign（类型见 6.1）"| MCP
    LEAD -->|"task.wait(TaskId,timeout_s)->TaskWaitResult"| MCP
    MCP -->|"submit(TaskSpec)->TaskReceipt"| SCH
    MCP -->|"page(AgentQuery)"| REG
    MCP -->|"result(TaskId)->TaskResult?"| K
    SCH -->|"occupy(AgentId,TaskId)->bool"| REG
    SCH -->|"ensure_session / prompt"| ACPC
    SCH -->|"notify_lead(LeadNotice)->LeadDelivery"| ACPC
    SCH -->|"transition(TaskId,TaskState)"| K
    SCH -->|"wake_task(TaskId,TaskView)"| MCP
    SCH -->|"spawn(AgentTemplate)->ProcessInfo"| PMGR
    ACPC -->|"session/prompt(text)"| W
    ACPC -->|"session/prompt（lead 通知）"| LEAD
    ACPC -->|"append_message(PeerMessage)->Seq"| K
    W -->|"session/update(ProgressEvent)"| ACPC
    W -->|"task.complete(TaskResult)->Ack"| MCP
    SRC -->|"ingest(RawEvent)->ExternalEvent"| ENT
    ENT -->|"append(ExternalEvent)"| K
    ENT -->|"wake(ExternalEvent)"| MCP
    MCP -->|"emit(AuditRecord)"| AUD
    ACPC -->|"emit(AuditRecord)"| AUD
    SCH -->|"emit(AuditRecord)"| AUD
    PMGR -->|"emit(AuditRecord)"| AUD
```

边上写的是 `方法(请求类型)->响应类型`，实现时照抄签名；完整清单见第 7 节。

### 10.2 一次派活：接口与类型逐跳

```mermaid
sequenceDiagram
    autonumber
    participant L as lead
    participant M as MCP 工具面
    participant K as 任务账本
    participant S as 任务调度器
    participant R as 注册表
    participant A as ACP 客户端
    participant P as 进程管理
    participant W as worker

    L->>M: agent.list(AgentQuery) -> AgentPage
    M->>R: page(AgentQuery) -> AgentPage
    M-->>L: AgentPage（含 templates）
    L->>M: task.assign(TaskSpec) -> TaskReceipt
    M->>K: create_task(TaskSpec) -> Task(queued)
    M-->>L: TaskReceipt(task_id, queued)，立即返回
    S->>K: task(task_id) / events(task_id)
    S->>R: get(assignee) -> AgentDescriptor
    alt 在册且 idle
        S->>R: occupy(agent_id, task_id) -> true
    else 点名模板
        S->>P: spawn(AgentTemplate) -> ProcessInfo
        P->>R: register(AgentDescriptor) -> Ack
        S->>R: occupy(agent_id, task_id) -> true
    else 不可用
        S->>K: transition(task_id, queued, cause) -> TaskEvent
        S->>M: on_task_requeued(TaskId, reason)
    end
    S->>A: prompt(session_id, text) -> RoundOutcome
    A->>W: session/prompt(text)
    W-->>A: session/update(ProgressEvent)
    A->>K: 写进度事件
    W->>M: task.complete(TaskResult) -> Ack
    M->>K: attach_result(TaskResult) -> TaskEvent
    M->>S: release_agent(agent_id, meta)
    S->>K: result(task_id) -> TaskResult | None
    S->>A: notify_lead(LeadNotice(task_done), meta) -> LeadDelivery
    alt lead 会话空闲
        A->>L: session/prompt(通知正文)，同会话开新 turn
    else lead 忙或无会话
        A->>K: append_message(PeerMessage(hub→lead)) -> Seq
    end
    S->>M: wake_task(task_id, TaskView)
    M-->>L: TaskWaitResult（若有 task.wait 等待者）
```

### 10.3 权限与人工决策：类型怎么流动

```mermaid
sequenceDiagram
    autonumber
    participant W as worker
    participant A as ACP 客户端
    participant K as 任务账本
    participant M as MCP 工具面
    participant L as lead
    participant U as 用户

    W->>A: request_permission(tool, command, paths, options)
    A->>A: 规则判定：白名单 / 硬性拒绝 / 自治类别
    alt 规则命中
        A-->>W: PermissionDecision(allow_once 或 reject)
    else 升级
        A->>M: PermissionAsk(question_id, task_id, tool, paths, options, expires_at)
        M-->>L: PendingQuestion（ask.pending 可取）
        L->>U: 转述工具、命令、路径、建议
        U-->>L: 允许一次 / 拒绝 / 记住此路径
        L->>M: ask.answer(DecisionAnswer) -> Ack
        M-->>A: DecisionAnswer
        A-->>W: PermissionDecision
        A->>K: emit(AuditRecord: decision_source)
    end
```

## 11. 与 structure.md 的对应

| structure.md 部件 | 本文接口 | 数据结构 |
| --- | --- | --- |
| MCP 工具面 | 6.1、第 7 节 | TaskSpec / TaskReceipt / TaskWaitResult / InboxPage / EventPage / PendingPage |
| 任务调度器 | 6.2 | DispatchOutcome / RoundOutcome / LeadNotice（组装） |
| 注册表 | 6.3 | AgentDescriptor / AgentPage |
| ACP 客户端 | 6.5 | SessionHandle / ProgressEvent / PermissionAsk / LeadNotice / LeadDelivery |
| 进程管理 | 6.6 | ProcessInfo / AgentTemplate |
| 任务账本 | 6.4 | Task / TaskEvent / TaskResult |
| 事件入口 | 6.7 | RawEvent / ExternalEvent |
| 审计日志 | 6.8 | AuditRecord |
| 看板导出 | 6.9 | Snapshot / ProcessInfo |

## 12. 留给 low design 的问题

各部件细化文档放在 `docs/design/` 下，已落 [design/mcp_tool_surface.md](design/mcp_tool_surface.md)（MCP 工具面）、[design/task_ledger.md](design/task_ledger.md)（任务账本）与 [design/registry.md](design/registry.md)（注册表）；其余部件按同一格式补齐。


- 每个数据类的序列化与反序列化放在哪一层：`domain/serde.py` 还是各包内部？
- `on_permission` 回调的超时与取消：超时后由 ACP 客户端还是调度器发起 `cancel`？
- 注册表的 `page` 是否需要分页游标（当前一次全量返回）。
- `rebuild_from_audit` 的重放边界：只重建任务与事件，还是也重建审计自身索引。
- 看板 `Snapshot` 的裁剪策略：任务超过 500 条时是否只导出最近 N 条。
- MCP 工具面的 `unread_peer` / `unread_event` 是每次实时算，还是随收件箱维护计数。

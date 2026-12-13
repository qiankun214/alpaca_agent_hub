# top design：组件之间的数据类型与接口

> 目的：把 [structure.md](structure.md) 里的部件拆到「可以对着写代码」的粒度——先只到**组件边界**：每个跨部件传递的消息用什么类型、走哪个接口、多大、什么时候算成功或失败。函数内部实现与类成员留到 low design。
> 本文只规定接口与数据，不规定算法实现。

## 1. 范围与设计约束

- 覆盖范围：structure.md 里的十个部件——用户与 lead、MCP 工具面、任务调度器、注册表、ACP 客户端、进程管理、任务账本、事件入口、审计日志、看板导出，以及 worker 与外部事件源；另含第 6.10 节的装配与 CLI（进程内组合层，不是独立运行部件）。
- 不在本文：函数内部逻辑、SQL 语句、性能优化。

| 编号 | 设计约束 |
| --- | --- |
| C1 | 一个 `task_id` 只能有一个终态（`done` / `failed` / `cancelled`），状态切换只走允许的路径 |
| C2 | 一个 `agent_id` 同时最多持有 1 个 `running` 或 `blocked` 任务 |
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
- 错误：同步接口返回 `Ack` 或带 `error` 的结果；异步接口失败抛带 `ErrorEnvelope` 的异常（如 `AcpError`），不跨进程边界。错误码见第 8 节。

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
| `RoundId` | `str` | 轮次标识，形如 `r-{task_id}-{attempts}-{毫秒}` | 无 |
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
| `READY` | `str` | 已拉起并登记，可建会话；不表示 ACP 握手完成 | `"ready"` |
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

### 4.9 StopReason

一次 ACP 轮次结束的原因；调度器与 ACP 客户端只认这一套值。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `END_TURN` | `str` | 正常结束 | `"end_turn"` |
| `MAX_TOKENS` | `str` | token 触顶 | `"max_tokens"` |
| `MAX_TURNS` | `str` | 轮次或工具请求触顶 | `"max_turns"` |
| `CANCELLED` | `str` | 被 `cancel` 中断 | `"cancelled"` |
| `ERROR` | `str` | 本地或协议错误，具体码在 `error` 里 | `"error"` |

### 4.10 QuestionKind

待决策的类型；权限与 elicitation 共用一张待决策表，答案形态不同。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `PERMISSION` | `str` | 枚举选项的权限请求 | `"permission"` |
| `ELICITATION` | `str` | 文本或表单的信息索取 | `"elicitation"` |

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
| `role` | `str` | `lead` / `worker`；全配置恰好一个 lead | `"worker"` |
| `spawn` | `bool` | hub 是否拉起该模板；P0 的 lead 必须为 `false`，worker 必须为 `true` | `true` |
| `adapter` | `str` | 适配器：`claude` / `codex` / `dsh` / `gemini` | 无 |
| `command` | `str` | 启动命令；`spawn = true` 时必填 | 无 |
| `args` | `tuple[str, ...]` | 命令参数 | `()` |
| `workdir` | `str` | 工作目录；缺省为 hub 工作目录 `.` | `"."` |
| `env_keys` | `tuple[str, ...]` | 需要注入的环境变量键名，只存键不存值 | `()` |
| `capabilities` | `tuple[Capability, ...]` | 能力标签；拉起后写进 `AgentDescriptor.capabilities` | `()` |

模板是预设，不是实例：一个模板可拉起多个实例，实例 `agent_id` 由进程管理分配，格式为 `template.name#n`（`#1`、`#2`…，跳过仍存活的实例）；模板名不得包含 `#`，避免与实例名冲突；同一模板的实例共享 `command` / `args` / `env` / `workdir`，由调度器派给空闲实例，全局进程数受 `max_processes` 限制。

P0 的 lead 是外部 Agent：配置里恰好一个 `role = "lead"` 且 `spawn = false`，hub 不拉起它、不为它建 ACP 会话，也不把它登记进注册表；它通过 `alpaca_agent_hub mcp --stdio` 桥连到 hub（见 6.10）。`spawn = false` 的模板只声明身份、能力与角色，不进入 `agent.list` 的 `templates` 列表，不能被 `task.assign` 当成 worker。worker 必须 `spawn = true`；P1 才支持 `spawn = true` 的 lead（hub 托管 lead）与配套用户入口。

### 5.5 AgentDescriptor

在册 Agent 的当前快照。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 在册名 | 无 |
| `template` | `TemplateName` | 由哪个模板拉起 | 无 |
| `role` | `str` | `worker`；P0 只有 worker 进注册表，lead 外部接入不登记 | `"worker"` |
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
| `worker` | `str` | lead 点名的在册实例名或模板名 | 无 |
| `capabilities` | `tuple[Capability, ...]` | 要求的能力标签，供调度校验覆盖 | `()` |

### 5.8 Task

账本里的任务记录。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 任务编号 | 无 |
| `spec` | `TaskSpec` | 原始任务描述 | 无 |
| `state` | `TaskState` | 当前状态 | `TaskState.QUEUED` |
| `assignee` | `AgentId \| None` | 实际执行的 worker | `None` |
| `attempts` | `int` | 进入 `running` 的次数；派发重试由调度器的 `dispatch_tries` 记，不写这里 | `0` |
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
| `cursor` | `str \| None` | 上一页返回的 `next_cursor`，首页为 `None` | `None` |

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
| `occurred_at` | `Timestamp \| None` | 源头发生时间；空表示等于 `received_at` | `None` |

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
| `occurred_at` | `Timestamp` | 事件发生时间，由来源给或等于收到时间 | 无 |
| `received_at` | `Timestamp` | 事件入口收到的时间；与 `occurred_at` 分开落库 | 无 |

### 5.21 EventQuery

`event.inbox` 与 `event.list` 的查询条件。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `types` | `tuple[EventType, ...]` | 只取这些类型，空表示全部 | `()` |
| `task_id` | `TaskId \| None` | 只取某任务相关事件 | `None` |
| `source` | `str \| None` | 只取某个来源，空表示全部 | `None` |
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

### 5.23.1 ElicitationAsk

worker 用 elicitation 向客户端要信息时 hub 生成的问题；与 `PermissionAsk` 共用待决策表与超时，只是答案形态不同。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 问题编号 | 无 |
| `task_id` | `TaskId` | 关联任务 | 无 |
| `agent_id` | `AgentId` | 发起请求的 worker | 无 |
| `message` | `str` | 对端给的说明，清洗后 ≤ 2 KiB | 无 |
| `schema` | `dict[str, object]` | 期望的答案结构，≤ 8 KiB | `{}` |
| `expires_at` | `Timestamp` | 超时时间，到点按拒绝处理 | 无 |

### 5.24 PendingQuestion

`ask.pending` 返回的一条待决策；权限与 elicitation 二选一。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `kind` | `QuestionKind` | 这一条是权限还是 elicitation | 无 |
| `permission` | `PermissionAsk \| None` | 权限问题，`kind = permission` 时非空 | `None` |
| `elicitation` | `ElicitationAsk \| None` | 信息索取，`kind = elicitation` 时非空 | `None` |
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

`seq`、`prev_hash`、`hash`、`args_hash` 是审计内部字段：生产者只填业务字段，`emit` 会覆盖前三个并按脱敏后参数重算 `args_hash`。

### 5.28 ProcessInfo

进程管理对外汇报的一条状态。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 所属 Agent | 无 |
| `state` | `ProcessState` | 进程状态 | 无 |
| `pid` | `int \| None` | 进程号 | `None` |
| `command` | `str` | 启动命令（打码后） | 无 |
| `workdir` | `str \| None` | 工作目录；未拉起或已清理时为 `None` | `None` |
| `stdio_held` | `bool` | stdio 句柄是否仍由进程管理持有 | `False` |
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
| `counters` | `dict[str, int]` | 计数与导出状态位，保留键见下方说明 | `{}` |

`counters` 的跨组件契约键是 `tasks_truncated`、`export_ok`、`export_failed_at`、`export_last_ok_at`、`stale_after_s`、`audit_backpressure`、`audit_degraded`、`audit_last_ok_at`。前五个由看板导出写，后三个由审计 `status.json` 映射；查看器只读这些键，不自行推断。`schema_version`、`agents_*`、`tasks_*`、`processes_*`、`events_tail` 等计数键由看板导出 4.9 定义，查看器忽略未知键。

### 5.30 ProgressEvent

执行进度的一条记录，worker 侧产生、账本存储、lead 侧读取。ACP 客户端的 `on_update` 回调不直接传这个类型，传 5.38 的 `ProgressDraft`，由客户端绑定 `task_id` 与 `seq` 后再落账本。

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

### 5.35 DispatchOutcome

`dispatch` 的返回：三种回答与可重试原因。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `status` | `str` | `dispatched` / `queued` / `rejected` | 无 |
| `task_id` | `TaskId` | 本次派发的任务 | 无 |
| `agent_id` | `AgentId \| None` | 成功派发或已占用时的 worker | `None` |
| `error` | `ErrorEnvelope \| None` | `rejected` / `queued` 的原因 | `None` |
| `reason` | `str \| None` | 机器可读短原因：`busy`、`offline`、`not_registered`、`capability`、`backoff`、`inflight`、`terminal` | `None` |
| `retry_at` | `Timestamp \| None` | `queued` 且带退避时的下次尝试时间 | `None` |

### 5.36 RoundOutcome

一次轮次结束的回调参数；`on_round_finished` 的入参。ACP 客户端产出时 `round_id` / `session_id` / `trace_id` / `finished_at` 均非空；调度器接收侧保留可空以兼容旧回调，缺省时按 `task_id` 生成审计用追踪号。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 哪个任务的轮次 | 无 |
| `stop_reason` | `StopReason` | 结束原因 | 无 |
| `error` | `ErrorEnvelope \| None` | 轮次以错误结束时带上 | `None` |
| `round_id` | `RoundId \| None` | 轮次号，调度器据此去重 | `None` |
| `session_id` | `SessionId \| None` | 轮次所在会话 | `None` |
| `trace_id` | `TraceId \| None` | 本次轮次的追踪号 | `None` |
| `finished_at` | `Timestamp \| None` | 轮次结束时间 | `None` |

### 5.37 PromptTicket

`prompt` 提交成功后的回执；提交成功不等于轮次完成。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `round_id` | `RoundId` | 本次轮次号 | 无 |
| `task_id` | `TaskId \| None` | 绑定的任务；通知轮次为 `None` | `None` |
| `session_id` | `SessionId` | 轮次所在会话 | 无 |
| `started_at` | `Timestamp` | 提交时间 | 无 |
| `deadline_at` | `Timestamp` | 建议的轮次截止时间 | 无 |

### 5.38 ProgressDraft

ACP 客户端回调里尚未绑定 `task_id` 与全局 `seq` 的进度草稿；落账本前由客户端补齐。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `kind` | `str` | `text` / `tool` / `state` | 无 |
| `summary` | `str` | 一行摘要，≤ 2 KiB | 无 |
| `at` | `Timestamp` | 发生时间 | 无 |

### 5.39 AgentChannel

进程管理交给 ACP 客户端的原始 stdio 通道；ACP 在事件循环里包装成 StreamReader/StreamWriter，`close` 不关闭原始 fd。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 通道属于哪个 Agent | 无 |
| `stdin` | `BinaryIO` | 子进程标准输入的原始管道 | 无 |
| `stdout` | `BinaryIO` | 子进程标准输出的原始管道 | 无 |
| `generation` | `str` | 代际标识，建议 `{pid}-{started_at}` | 无 |
| `workdir` | `str` | 该 Agent 的工作目录，进 `session/new` 的 `cwd` | 无 |
| `started_at` | `Timestamp` | 进程启动时间 | 无 |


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

`AgentQuery` 是 `{capability: Capability | None, template: TemplateName | None}` 的查询对象；`agent.list` 只暴露 `capability`，调度器内部用 `template` 找同模板的空闲实例。所有工具返回都附 `unread_peer` 与 `unread_event` 两个计数。`wake_task(task_id, TaskView)` 与 `on_event(ExternalEvent)` 是工具面暴露给调度器/事件入口的进程内回调，不是 MCP 工具，不计入 15 个工具。

### 6.2 任务调度器

```python
async submit(task: Task, meta: RequestMeta) -> TaskReceipt
async dispatch(task_id: TaskId, meta: RequestMeta) -> DispatchOutcome
def on_round_finished(task_id: TaskId, outcome: RoundOutcome) -> None
def track_question(ask: PermissionAsk | ElicitationAsk, task_id: TaskId, agent_id: AgentId,
                   session_id: SessionId, trace_id: TraceId) -> QuestionWatch
def on_permission_timeout(question_id: QuestionId) -> None
async cancel(task_id: TaskId, reason: str, meta: RequestMeta) -> Ack
def release_agent(agent_id: AgentId, meta: RequestMeta | None = None) -> None
```

`DispatchOutcome` 见 5.35，`RoundOutcome` 见 5.36；`QuestionWatch` 是调度器内部的权限问题镜像，见调度器 4.8，只在进程内传递。

### 6.3 注册表

```python
register(descriptor: AgentDescriptor, meta: RequestMeta) -> Ack
occupy(agent_id: AgentId, task_id: TaskId, meta: RequestMeta) -> bool  # False 表示已被占用或离线
release(agent_id: AgentId, meta: RequestMeta) -> Ack
mark_offline(agent_id: AgentId, reason: str, meta: RequestMeta) -> Ack
get(agent_id: AgentId) -> AgentDescriptor | None
page(query: AgentQuery) -> AgentPage
```

读接口 `get` / `page` 不带 `meta`；四个写接口必须带，用于审计串联。

### 6.4 任务账本

```python
create_task(spec: TaskSpec, meta: RequestMeta,
            refs: tuple[str, ...] = (), at: Timestamp | None = None) -> Task
transition(task_id: TaskId, to: TaskState, cause: str, at: Timestamp,
           meta: RequestMeta, assignee: AgentId | None = None) -> TaskEvent
attach_result(result: TaskResult, meta: RequestMeta, at: Timestamp) -> TaskEvent
task(task_id: TaskId) -> Task | None
result(task_id: TaskId) -> TaskResult | None
events(task_id: TaskId, since_seq: Seq = 0) -> tuple[TaskEvent, ...]
page(filter: TaskFilter) -> TaskListPage
# 进度
append_progress(task_id: TaskId, kind: str, summary: str, at: Timestamp,
                meta: RequestMeta) -> Ack
progress(task_id: TaskId, since_seq: Seq = 0, limit: int = 50) -> TaskProgressPage
# 同侪消息
append_message(message: PeerMessage, meta: RequestMeta) -> Seq
inbox(query: InboxQuery, meta: RequestMeta, limit: int = 50) -> InboxPage
reply(message_id: MessageId, body: str, meta: RequestMeta, at: Timestamp) -> Seq
# 外部事件
append_event(type: EventType, source: str, task_id: TaskId | None,
             payload: dict[str, object] | None, occurred_at: Timestamp,
             received_at: Timestamp, meta: RequestMeta) -> ExternalEvent
event_page(query: EventQuery, meta: RequestMeta,
           consume: bool = False, limit: int = 50) -> EventPage
unread(agent_id: AgentId) -> UnreadCounts
unfinished() -> tuple[Task, ...]
maintain(now: Timestamp, meta: RequestMeta, progress_retention_days: int = 7,
         retention_days: int = 30, full_check: bool = False) -> MaintenanceReport
```

`hub → lead`、`kind = inform` 的系统通知允许挂在终态任务上，其余同侪消息仍拒绝终态任务。`rebuild_from_audit` 已移除：账本只从 SQLite 在线备份恢复，审计不做状态重建。重启恢复时账本不自动迁移：调度器 `reconcile` 把 `running` 置 `failed`（不自动重跑），把 `blocked` 按截止与 `attempts` 置 `queued` 或 `cancelled`。

### 6.5 ACP 客户端

```python
async ensure_session(agent: AgentDescriptor, channel: AgentChannel,
                     meta: RequestMeta) -> SessionHandle
async prompt(session: SessionId, text: str, meta: RequestMeta,
             task_id: TaskId | None = None, timeout_s: int | None = None) -> PromptTicket
async cancel(session: SessionId, reason: str, meta: RequestMeta) -> Ack
async close(session: SessionId, reason: str, meta: RequestMeta) -> Ack
async resolve(question_id: QuestionId, decision: PermissionDecision, text: str,
              source: DecisionSource, meta: RequestMeta) -> Ack
def pending(task_id: TaskId | None = None) -> PendingPage
async notify_lead(notice: LeadNotice, meta: RequestMeta) -> LeadDelivery
# 反向回调，由 hub 注册
def on_update(session: SessionId, update: ProgressDraft) -> None
def on_permission(session: SessionId, ask: PermissionAsk) -> PermissionDecision | None
def on_round_finished(task_id: TaskId, outcome: RoundOutcome) -> None
```

`ProgressDraft` 见 5.38，`PromptTicket` 见 5.37，`AgentChannel` 见 5.39；`SessionHandle = {session_id, agent_id, capabilities}`。`on_permission` 返回 `None` 表示已登记、等 `resolve`；`notify_lead` 按 C7 二选一——P0 的 lead 是外部 Agent、hub 没有 lead 会话，只走收件箱；P1 的 hub 托管 lead 才有推送。`close` 只回收会话，不杀进程。

### 6.6 进程管理

```python
spawn(template: AgentTemplate, reason: str, meta: RequestMeta,
      agent_id: AgentId | None = None) -> ProcessInfo
stop(agent_id: AgentId, reason: str, meta: RequestMeta) -> Ack
status(agent_id: AgentId) -> ProcessInfo | None
list_status() -> tuple[ProcessInfo, ...]
channel(agent_id: AgentId) -> AgentChannel | None
on_exit(agent_id: AgentId, exit_code: int) -> None
```

`spawn` 同步阻塞到登记完成并返回 `ProcessInfo(state=ready)`；只接受 `role = "worker"` 且 `spawn = true` 的模板，lead 模板（`role = "lead"` / `spawn = false`）一律拒绝，由外部接入；`agent_id` 为空时由进程管理分配实例名（`template.name#1`、`#2`…），显式传入时必须未被存活实例占用；实例总数受全局 `max_processes` 限制，满员返回 `unavailable`；`list_status` 一次返回全部进程快照，供看板避免逐个调用；`channel` 只读，返回原始 stdio 通道，不存在或未就绪时为 `None`。

### 6.7 事件入口

```python
ingest(raw: RawEvent, meta: RequestMeta) -> ExternalEvent  # 校验、归一化、落库、唤醒
wake(event: ExternalEvent) -> None                        # 提交给 MCP 的 on_event，不保证已唤醒
```

### 6.8 审计日志

```python
emit(record: AuditRecord) -> None           # 入队；队列满则阻塞生产者
flush() -> Ack                              # 测试与退出前强制落盘
last_hash() -> Sha256                       # 供下一行接链
query(filter: AuditQuery) -> AuditPage      # 命令行只读查询
verify(filter: AuditQuery) -> VerifyReport  # 命令行完整性校验
```

### 6.9 看板导出

```python
export(snapshot: Snapshot, meta: RequestMeta | None = None) -> str  # 返回状态目录路径
schedule(interval_s: int = 2) -> None
mark_dirty(source: str) -> None             # 内部：装配层在状态变更后调用
close() -> None                             # 内部：关闭调度线程
```

### 6.10 装配与 CLI

装配层是进程内组合层，不是独立运行部件：读 `configs/agents.toml`、构造九个部件、注册回调与网关、按顺序启停，并提供命令行入口与 MCP 传输桥。它不持有业务状态，不做任务判定。完整设计见 [design/assembly.md](design/assembly.md)。

```python
build(config_path: str) -> Hub                  # 读配置、校验、构造并接线，不启动
async start(hub: Hub) -> None                   # 启动顺序见下
async stop(hub: Hub) -> None                    # 反向停
def main(argv: list[str]) -> int                # run / mcp --stdio / event / audit / dashboard
```

配置：`[hub]` 有 `state_dir`、`transport`（P0 只允许 `stdio`，`http` 是 P1）、`mcp_socket`、`event_socket`，以及仅 P1 使用的 `mcp_port` / `token_env`；`[agents.<name>]` 映射成 `AgentTemplate`，含 `role` / `spawn` / `capabilities` / `adapter` / `command` / `args` / `env_keys` / `workdir`。启动前校验：恰好一个 `role = "lead"` 且 P0 为 `spawn = false`；worker 必须 `spawn = true`；`capabilities` 每模板至多 16 个；`spawn = true` 时 `command` 必填。校验失败直接报错退出，不带半套配置启动。装配层给注册表传**完整**模板目录（含 `spawn = false` 的 lead，供 `register` 明确拒绝），给进程管理只传 `spawn = true` 的模板（管理只负责拉起 worker）。

MCP 传输：hub 在 `state/run/mcp.sock` 监听本机 Unix stream socket（目录 0700、socket 0600），**不开 TCP 端口**。worker 与外部 lead 都通过 `alpaca_agent_hub mcp --stdio` 桥接入：shim 连 socket，先发 `hub/hello`（`agent_id` + `role`），再由 hub 的 MCP 传输层绑定身份并转发 JSON-RPC。worker 的 shim 由 ACP `session/new` 的 `mcpServers` 拉起，env 带 socket 路径、实例名与 `role = "worker"`；外部 lead 在自己的 MCP 配置里用同一个 shim，env 指向同一 socket、`agent_id` 为配置 lead 名、`role = "lead"`。身份校验：lead 必须匹配配置且只允许一条连接；worker 必须在册且 role 为 worker；同 uid + socket 0600 是 P0 的信任边界，P1 的 HTTP 才用令牌。

lead 接入：P0 的 lead 是外部 Agent，hub 不 spawn、不建 lead 会话、不登记它；`notify_lead` 只写账本收件箱，lead 靠每次工具返回的 `unread`、`task.wait` 或 `task.progress` 取结果。P1 才支持 `spawn = true` 的 hub 托管 lead、用户入口与 ACP 推送。

启动顺序：审计 → 账本 → 注册表 → 进程管理 → ACP → 调度器 → MCP（含 Unix socket）→ 事件入口 → 看板；关闭反向，先停监听、再停调度与进程、最后 `flush` 审计与关闭看板。装配层负责把 MCP 的 `wake_task`/`on_event`、进程管理的 `on_exit`、ACP 的 `on_round_finished`/`on_permission_timeout`/`track_question`、看板的 `mark_dirty` 接上，并把事件入口与 MCP 传输层的线程回调经 `call_soon_threadsafe` 排回事件循环。ACP 的 `AgentChannel` 由调度器从进程管理 `channel(agent_id)` 取到后传入 `ensure_session`，装配层不再单独注入 channel provider。

CLI：`run` 启动前台 hub；`mcp --stdio` 是上述 shim；`event`、`audit`、`dashboard` 分别是事件投递、审计查询、看板导出/读视图。退出码：0 成功、2 本地参数/配置错、3 hub 不可达、4 hub 拒绝、5 超时、6 内部错。`audit verify` 与 `dashboard --desktop` 是 P1，P0 不注册或明确报未实现。

## 7. 接口总表

| 从 | 到 | 通道 | 接口（请求 → 响应） | 同步性 |
| --- | --- | --- | --- | --- |
| lead | MCP 工具面 | `mcp --stdio` shim → Unix socket | `agent.list` / `task.assign` / `task.status` / `task.list` / `task.progress` / `task.wait` / `task.cancel` / `peer.send` / `ask.pending` / `ask.answer` / `event.inbox` / `event.list` | 同步（长轮询） |
| worker | MCP 工具面 | `mcp --stdio` shim → Unix socket | `agent.list` / `task.status` / `task.complete` / `peer.send` / `peer.inbox` / `peer.reply` / `event.inbox` / `event.list` | 同步（长轮询） |
| lead / worker | MCP 传输层 | stdio shim → Unix socket | `hub/hello`（`agent_id` + `role`）→ 绑定身份，随后 `initialize` / `tools/*` | 同步 |
| MCP 工具面 | 注册表 | 函数调用 | `page` / `get` | 同步 |
| MCP 工具面 | 任务账本 | 函数调用 | `create_task` / `page` / `task` / `events` / `result` / `attach_result` / `progress` / `inbox` / `append_message` / `reply` / `event_page` / `unread` | 同步 |
| MCP 工具面 | 任务调度器 | 函数调用 | `submit` / `cancel` / `release_agent` | 异步 / 通知 |
| MCP 工具面 | ACP 客户端 | 函数调用 | `pending` / `resolve` | 同步 / 异步 |
| 任务调度器 | 注册表 | 函数调用 | `get` / `page` / `occupy` / `release` | 同步 |
| 任务调度器 | 任务账本 | 函数调用 | `task` / `events` / `transition` / `result`（`unfinished` 仅 P1 恢复用） | 同步 |
| 任务调度器 | ACP 客户端 | 函数调用 | `ensure_session` / `prompt` / `cancel` / `close` / `notify_lead` | 异步（开轮次即返回） |
| 任务调度器 | 进程管理 | 函数调用 | `spawn`（经 `asyncio.to_thread`）/ `stop` / `channel` | spawn 阻塞到 ready；stop 同步回收 |
| 任务调度器 | MCP 工具面 | 回调 | `wake_task(task_id, TaskView)` | 通知 |
| ACP 客户端 | worker | ACP `session/prompt` | `prompt(text)` → `PromptTicket`，结果走 `on_round_finished` | 轮次级异步 |
| ACP 客户端 | lead | 任务账本 `append_message` | `notify_lead` P0 只写收件箱；P1 托管 lead 才走 ACP `session/prompt` 推送 | 同步 / 提交即返回 |
| ACP 客户端 | 任务账本 | 函数调用 | `append_progress` / `append_message` | 同步 |
| worker | ACP 客户端 | ACP 通知与请求 | `session/update`、`request_permission`、elicitation | 流式 |
| ACP 客户端 | 任务调度器 | 回调 | `on_round_finished` / `on_permission_timeout` / `track_question` | 通知 |
| 进程管理 | 注册表 | 函数调用 | `register` / `mark_offline`（经事件循环网关） | 同步 |
| 进程管理 | 任务调度器 | 回调 | `release_agent(agent_id, meta?)`（经事件循环网关） | 通知 |
| 外部系统 | 事件入口 | Unix socket / CLI | `ingest(RawEvent, meta)` → `ExternalEvent` | 同步回执 |
| 事件入口 | 任务账本 | 函数调用 | `append_event(..., received_at, meta)`；`task` 查任务存在性 | 同步 |
| 事件入口 | MCP 工具面 | 回调 | `on_event(event)`（线程安全入口） | 通知 |
| 看板导出 | 注册表 / 进程管理 / 任务账本 / 审计 | 函数调用 / 只读文件 | `page` / `list_status` / 只读连接 / `status.json` | 同步 |
| CLI | 审计 / 看板导出 / 事件入口 | 进程内调用 / Unix socket | `query`（`verify` 为 P1）/ `export` / `schedule` / `ingest` | 同步 |
| CLI / 运维 | 任务账本 | 函数调用 | `maintain`（P1） | 同步 |
| 装配层 | 全部部件 | 进程内调用 | `build` / `start` / `stop`；注册回调与网关 | 启动/关闭 |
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
| `TaskResult.summary` | 16 KiB | `invalid_argument`（`LeadNotice` 组装时再截到 2 KiB） |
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
| `dashboard.schedule.interval_s` | 1..60 | `invalid_argument` |
| `EventQuery.source` | 128 B | `invalid_argument` |
| `AgentTemplate.capabilities` | 16 个标签、每个 32 B | 启动时报错，不进入运行期 |

`RawEvent.payload` 超过 16 KiB 时，事件入口把原文写到 `state/events/oversize/<sha256>.json`，账本只留 `payload_hash`；清理责任归事件入口的 P1 维护任务（P0 只写不删）。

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
        DIAG["看板导出"]
        AUD["审计日志"]
    end
    FS["状态目录 state/"]
    LEAD["lead"]
    W["worker"]

    USR -->|"自然语言"| LEAD
    LEAD -->|"agent.list / task.assign（类型见 6.1）"| MCP
    LEAD -->|"task.wait(TaskId,timeout_s)->TaskWaitResult"| MCP
    MCP -->|"submit(Task,meta)->TaskReceipt"| SCH
    MCP -->|"page(AgentQuery)"| REG
    MCP -->|"result(TaskId)->TaskResult?"| K
    SCH -->|"occupy(AgentId,TaskId,meta)->bool"| REG
    SCH -->|"channel(AgentId)->AgentChannel"| PMGR
    SCH -->|"ensure_session(agent,channel,meta) / prompt(...,task_id) / cancel"| ACPC
    SCH -->|"notify_lead(LeadNotice)->LeadDelivery"| ACPC
    SCH -->|"transition(TaskId,TaskState)"| K
    SCH -->|"wake_task(TaskId,TaskView)"| MCP
    SCH -->|"spawn(AgentTemplate)->ProcessInfo(ready)"| PMGR
    ACPC -->|"session/prompt(text)"| W
    ACPC -->|"session/prompt（lead 通知）"| LEAD
    ACPC -->|"append_progress / append_message(PeerMessage)->Seq"| K
    W -->|"session/update(ProgressDraft)"| ACPC
    W -->|"task.complete(TaskResult)->Ack"| MCP
    SRC -->|"ingest(RawEvent,meta)->ExternalEvent"| ENT
    ENT -->|"append_event(...,received_at,meta)"| K
    ENT -->|"on_event(ExternalEvent)"| MCP
    DIAG -->|"page(AgentQuery)"| REG
    DIAG -->|"list_status()"| PMGR
    DIAG -->|"export(Snapshot)"| FS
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
    M->>K: create_task(TaskSpec, meta) -> Task(queued)
    M->>S: submit(task, meta) -> TaskReceipt
    M-->>L: TaskReceipt(task_id, queued)，立即返回
    S->>K: task(task_id) / events(task_id)
    S->>R: get(worker) -> AgentDescriptor
    alt 在册且 idle
        S->>R: occupy(agent_id, task_id, meta) -> true
        S->>P: channel(agent_id) -> AgentChannel
        S->>A: ensure_session(agent, channel, meta) -> SessionHandle
    else 点名模板
        S->>P: spawn(AgentTemplate, reason, meta) -> ProcessInfo(ready)（to_thread，阻塞到 register）
        P->>R: register(AgentDescriptor, meta) -> Ack
        S->>P: channel(agent_id) -> AgentChannel
        S->>A: ensure_session(agent, channel, meta) -> SessionHandle
        S->>R: occupy(agent_id, task_id, meta) -> true
    else 不可用
        S->>K: transition(task_id, queued, cause) -> TaskEvent
        Note over S,K: 可重试失败按退避自动重排；不可重试或重试耗尽才 notify_lead(task_failed)
    end
    S->>A: prompt(session_id, brief, meta, task_id, timeout_s) -> PromptTicket
    S->>K: transition(task_id, running, cause, at, meta, assignee) -> TaskEvent
    A->>W: session/prompt(text)
    W-->>A: session/update(ProgressDraft)
    A->>K: append_progress(..., meta)
    W->>M: task.complete(TaskResult) -> Ack
    M->>K: attach_result(TaskResult, meta, at) -> TaskEvent
    M->>S: release_agent(agent_id, meta)
    S->>K: result(task_id) -> TaskResult | None
    S->>A: notify_lead(LeadNotice(task_done), meta) -> LeadDelivery
    alt lead 会话空闲
        A->>L: session/prompt(通知正文)，同会话开新 turn
    else lead 忙或无会话
        A->>K: append_message(PeerMessage(hub→lead), meta) -> Seq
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
    participant M as MCP 工具面
    participant L as lead
    participant U as 用户
    participant AUD as 审计日志

    W->>A: request_permission(tool, command, paths, options)
    A->>A: 规则判定：白名单 / 硬性拒绝 / 自治类别
    alt 规则命中
        A-->>W: PermissionDecision(allow_once 或 reject)
        A->>AUD: emit(AuditRecord: decision_source=rule)
    else 升级
        A->>A: 登记 AskRecord + track_question(ask, task_id, ...)
        M->>A: pending(task_id) -> PendingPage
        M-->>L: PendingQuestion(kind, permission/elicitation, remaining_s)
        L->>U: 转述工具、命令、路径、建议
        U-->>L: 允许一次 / 拒绝 / 记住此路径
        L->>M: ask.answer(DecisionAnswer) -> Ack
        M->>A: resolve(question_id, decision, text, source, meta) -> Ack
        A-->>W: PermissionDecision
        A->>AUD: emit(AuditRecord: decision_source)
    end
```

## 11. 与 structure.md 的对应

| structure.md 部件 | 本文接口 | 数据结构 |
| --- | --- | --- |
| MCP 工具面 | 6.1、第 7 节 | TaskSpec / TaskReceipt / TaskWaitResult / InboxPage / EventPage / PendingPage / PeerDelivery |
| 任务调度器 | 6.2 | DispatchOutcome / RoundOutcome / QuestionWatch / LeadNotice（组装） |
| 注册表 | 6.3 | AgentDescriptor / AgentPage |
| ACP 客户端 | 6.5 | SessionHandle / AgentChannel / PromptTicket / ProgressDraft / PermissionAsk / ElicitationAsk / LeadNotice / LeadDelivery |
| 进程管理 | 6.6 | ProcessInfo / AgentTemplate / AgentChannel |
| 任务账本 | 6.4 | Task / TaskEvent / TaskResult / TaskProgressPage / ExternalEvent |
| 事件入口 | 6.7 | RawEvent / ExternalEvent |
| 审计日志 | 6.8 | AuditRecord / AuditStatus |
| 看板导出 | 6.9 | Snapshot / ProcessInfo |
| 装配与 CLI | 6.10 | AgentChannel（只读透传）/ 各组件配置对象 |

## 12. 留给 low design 的问题

各部件细化文档已全部落在 `docs/design/` 下：[mcp_tool_surface.md](design/mcp_tool_surface.md)、[scheduler.md](design/scheduler.md)、[registry.md](design/registry.md)、[acp_client.md](design/acp_client.md)、[process_manager.md](design/process_manager.md)、[task_ledger.md](design/task_ledger.md)、[event_entry.md](design/event_entry.md)、[audit_log.md](design/audit_log.md)、[dashboard_export.md](design/dashboard_export.md)、[assembly.md](design/assembly.md)。

仍未决、留给 low design 或后续迭代：

- 每个数据类的序列化与反序列化放在哪一层：`domain/serde.py` 还是各包内部？
- ACP v2 的异步 `prompt` 取结果方式与超时归属；当前先锁 v1 + 回调。
- elicitation 的线缆字段名与 `requestedSchema` 形状随 ACP SDK 版本不同，实现时按 SDK 核对。
- `session/load` / `session/resume` 只在能力声明支持时使用，默认新建会话。
- MCP 工具面启用 Streamable HTTP 后的 `mcpServers` 写法、令牌注入与能力降级（P1）。
- MCP stdio shim 的背压、断线重连与多连接上限：P0 一条连接、不自动重连，P1 再补。
- 外部 lead 的身份只靠本机同 uid + socket 文件 0600；P1 的 HTTP 才引入令牌。
- hub 托管 lead（`spawn = true`）时的用户入口（ACP Agent 或 CLI 聊天循环）与 ACP 推送：P1。
- 装配层按 6.10 与 [design/assembly.md](design/assembly.md) 映射现有配置：`AgentSpec.env` 的键名即 `env_keys`，`workdir` 缺省 `.`，`[process]` 段缺失时用默认值；新增 `role` / `spawn` / `capabilities` 三个字段。

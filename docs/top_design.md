# top design：组件之间的数据类型与接口

> 目的：把 [structure.md](structure.md) 里的部件拆到「可以对着写代码」的粒度——但只到**组件边界**：每个跨部件传递的消息用什么类型、走哪个接口、多大、什么时候算成功或失败。函数内部实现与类成员留到 low design。
> 本文只规定接口与数据，不规定算法实现。工具参数与返回的逐项契约见 [mcp.md](mcp.md)；持久化表与字段见 [datatype.md](datatype.md)。

## 1. 范围与设计约束

- 覆盖范围：structure.md 中的用户、外部 runtime 宿主、lead session、worker session，以及 hub 内的 MCP 工具面、调度核心、注册表、ACP 客户端、任务账本、审计日志；另含装配与 CLI（进程内组合层，不是独立运行部件）。
- 不在本文：函数内部逻辑、SQL 语句、性能优化。
- lead session 在 hub 外，由 runtime 宿主承载，是用户直接对话的界面；hub 不拉起、不登记、不托管 lead session，也不提供用户入口。worker 是同一 runtime 宿主中的 session；hub 不启动 worker 进程，worker 的创建、复用与关闭通过 ACP 向 runtime 宿主请求。

| 编号 | 设计约束 |
| --- | --- |
| C1 | 一个 `task_id` 只能有一个终态（`done` / `failed` / `cancelled`），状态切换只走允许的路径；worker 轮次结束不等于任务完成。 |
| C2 | 一个 `agent_id` 同时最多持有 1 个 `running` 或 `blocked` 任务。 |
| C3 | 所有跨部件请求都带 `trace_id`，同一请求产生的审计行使用同一个 `trace_id`。 |
| C4 | 各追加表使用本表自增的 `seq`，不维护全库序号；`seq` 不跨表比较。 |
| C5 | `user_task.open`、`task.assign`、`task.complete`、`user_task.finish`、`ask.answer` 对同一 `(actor, client_request_id)` 的重复调用返回同一结果。 |
| C6 | 审计行首尾相接（`prev_hash` / `hash`），任何删改都会在下一行暴露。 |
| C7 | worker 子任务进入终态（`done` / `failed` / `cancelled`）或出现待决策时，调度核心至多写一条 `lead_triggers`；lead 触发只经宿主提供的已有 lead session 的 ACP `session/prompt` 注入，不在 MCP 工具返回中分发；ACP prompt 被接受后才写 `delivered_at`。 |
| C8 | 用户任务以 lead 的 `user_task.finish` 为终态；仍有 `queued` / `running` / `blocked` 子任务时不允许结束，结束后不再接受新的 `task.assign`，该用户任务未投递的 lead 触发不再投递。 |
| C9 | 每个 worker 子任务归属一个用户任务；用户任务的 `request` 保存完整原文，不摘要、不截断。 |
| C10 | worker 是 runtime 宿主中的 session；worker profile 由 runtime 宿主预定义，hub 只读取与传递。hub 不启动、停止或回收 worker 进程，不接收或决定 `command` / `args` / `cwd` / `env`。 |

## 2. 类型约定

- 代码侧：Python 3.12 的不可变数据类（`@dataclass(frozen=True, slots=True)`），跨线程传递安全。
- 线缆侧：MCP 与 ACP 都用 JSON-RPC 2.0 + JSON，字段名 `snake_case` 原样透传；时间一律 ISO 8601 UTC 毫秒字符串，例如 `2026-12-12T10:21:33.512Z`。
- 未知字段：接收方忽略并保留（写审计时原样存 `args`），保证加字段不破坏旧实现。
- 版本：审计行带 `schema_version`；工具参数只加可选字段，破坏性变更换工具名。
- 错误：同步接口返回 `Ack` 或带 `error` 的结果；异步接口失败抛带 `ErrorEnvelope` 的异常（如 `AcpError`），不跨进程边界。错误码见第 8 节。
- 身份：MCP 的 `actor` / `role` 由连接上的 `hub/hello` 绑定，不由工具参数传入；`RequestMeta.actor` 只表示已绑定的内部调用方。

## 3. 标量类型

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `UserTaskId` | `int` | 用户任务编号，由 `user_tasks.user_task_id` 自增分配 | 无 |
| `TaskId` | `int` | 任务编号，由 `tasks.task_id` 自增分配 | 无 |
| `AgentId` | `str` | 在册 worker session 的逻辑名，如 `worker-A`；hub 分配，区分大小写 | 无 |
| `ProfileName` | `str` | runtime 宿主预定义的 worker profile 名，如 `claude-worker` | 无 |
| `SessionId` | `str` | ACP 会话句柄；可以是 worker 会话或宿主提供的已有 lead session | 无 |
| `QuestionId` | `str` | 待决策编号 | 无 |
| `TraceId` | `str` | 一次请求或轮次的追踪号 | 无 |
| `RoundId` | `str` | 轮次标识，形如 `r-{task_id}-{attempts}-{毫秒}` | 无 |
| `Seq` | `int` | 指定表或文件内单调递增的序号；不跨表比较 | 无 |
| `Timestamp` | `str` | ISO 8601 UTC 毫秒时间字符串 | 无 |
| `Sha256` | `str` | 内容摘要，`sha256:<hex>` 形式 | 无 |
| `Capability` | `str` | 能力标签，如 `python`、`docs` | 无 |

## 4. 枚举

### 4.1 TaskState

worker 子任务状态。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `QUEUED` | `str` | 已入队，尚未派发 | `"queued"` |
| `RUNNING` | `str` | 已派给 worker，轮次进行中 | `"running"` |
| `BLOCKED` | `str` | 等人决策或补信息，暂停推进 | `"blocked"` |
| `DONE` | `str` | 已交结果并被接收 | `"done"` |
| `FAILED` | `str` | 执行失败或重试耗尽 | `"failed"` |
| `CANCELLED` | `str` | lead 撤回或改派 | `"cancelled"` |

### 4.2 AgentState

worker 忙闲。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `IDLE` | `str` | 在线且空闲，可接活 | `"idle"` |
| `BUSY` | `str` | 在线但正持有一个任务 | `"busy"` |
| `OFFLINE` | `str` | runtime 宿主中不存在该 session 或会话失效 | `"offline"` |

### 4.3 UserTaskState

用户任务状态。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `OPEN` | `str` | 进行中，等待 lead 拆分或评审 | `"open"` |
| `DONE` | `str` | lead 判定整个用户任务完成 | `"done"` |
| `CANCELLED` | `str` | lead 取消用户任务 | `"cancelled"` |

### 4.4 DecisionSource

决策来源，写审计用。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `RULE` | `str` | 命中放行或拒绝规则，自动裁决 | `"rule"` |
| `LEAD` | `str` | lead 在自治范围内自行判断 | `"lead"` |
| `USER` | `str` | 升级给用户，由用户拍板 | `"user"` |
| `TIMEOUT` | `str` | 无人应答超时，按拒绝处理 | `"timeout"` |

### 4.5 PermissionDecision

权限应答取值。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ALLOW_ONCE` | `str` | 仅本次放行 | `"allow_once"` |
| `ALLOW_ALWAYS` | `str` | 本会话内同类请求都放行 | `"allow_always"` |
| `REJECT` | `str` | 拒绝本次请求 | `"reject"` |

### 4.6 ErrorCode

错误码。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `INVALID_ARGUMENT` | `str` | 参数缺失、超长、`deadline` 已过等 | `"invalid_argument"` |
| `NOT_FOUND` | `str` | 用户任务、任务、Agent 或待决策不存在 | `"not_found"` |
| `CONFLICT` | `str` | worker 忙、任务已终态、用户任务仍有活动子任务、问题已答 | `"conflict"` |
| `UNAVAILABLE` | `str` | runtime 宿主 ACP 入口不可用、worker session 不可用、lead ACP 入口不可用或 hub 正在关闭 | `"unavailable"` |
| `TIMEOUT` | `str` | 轮次超时或等待到点 | `"timeout"` |
| `DENIED` | `str` | 调用方角色不被允许，或权限被规则 / 决策拒绝 | `"denied"` |
| `INTERNAL` | `str` | 未预期异常 | `"internal"` |

### 4.7 StopReason

一次 ACP 轮次结束的原因；调度核心与 ACP 客户端只认这一套值。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `END_TURN` | `str` | 正常结束 | `"end_turn"` |
| `MAX_TOKENS` | `str` | token 触顶 | `"max_tokens"` |
| `MAX_TURNS` | `str` | 轮次或工具请求触顶 | `"max_turns"` |
| `CANCELLED` | `str` | 被 `cancel` 中断 | `"cancelled"` |
| `ERROR` | `str` | 本地或协议错误，具体码在 `error` 里 | `"error"` |

### 4.8 QuestionKind

待决策的类型；权限与 elicitation 共用一套待决策记录，答案形态不同。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `PERMISSION` | `str` | 枚举选项的权限请求 | `"permission"` |
| `ELICITATION` | `str` | 文本或表单的信息索取 | `"elicitation"` |

### 4.9 LeadTriggerKind

worker 状态变化触发的种类。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `TASK_DONE` | `str` | worker 子任务 `done` | `"task_done"` |
| `TASK_FAILED` | `str` | worker 子任务 `failed` | `"task_failed"` |
| `TASK_CANCELLED` | `str` | worker 子任务 `cancelled` | `"task_cancelled"` |
| `AWAITING_DECISION` | `str` | 权限或 elicitation 待决策 | `"awaiting_decision"` |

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

每个跨部件请求都带的元信息。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `trace_id` | `TraceId` | 串起同一次请求的所有审计行 | 无 |
| `actor` | `str` | 已绑定身份的发起方：`lead`、`worker-A` 或 `hub` | 无 |
| `client_request_id` | `str \| None` | 幂等键，重复提交返回同一结果 | `None` |

### 5.4 WorkerProfile

runtime 宿主预定义、只读提供给 hub 的 worker 画像；hub 只读取、展示和传递，不写 profile，也不在 hub 内执行其工具 / 权限语义。lead 是已存在的 session，不再由模板声明身份。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `name` | `ProfileName` | profile 名；lead 点名、hub 传给 runtime 宿主时用 | 无 |
| `capabilities` | `tuple[Capability, ...]` | 能力标签；供 lead 选人与调度校验 | `()` |
| `tools` | `tuple[str, ...]` | 该 profile 在宿主侧可用的工具名；hub 只读取 / 传递 | `()` |
| `permissions` | `tuple[str, ...]` | 该 profile 在宿主侧的权限标签；hub 只读取 / 传递 | `()` |

同一个 profile 可以被 runtime 宿主创建多个 worker session；hub 为每个 session 分配独立的 `agent_id` 并登记。hub 不按 profile 名生成实例名，也不读取或决定启动命令 / 参数 / 工作目录 / 环境变量。

### 5.5 AgentDescriptor

在册 worker session 的当前快照。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 在册名 | 无 |
| `profile` | `ProfileName` | 所属 worker profile | 无 |
| `role` | `str` | 恒为 `worker`；lead 不登记 | `"worker"` |
| `capabilities` | `tuple[Capability, ...]` | 能力标签，lead 选人与调度校验用 | `()` |
| `state` | `AgentState` | 忙闲状态 | `AgentState.IDLE` |
| `current_task` | `TaskId \| None` | 当前持有的任务号 | `None` |
| `session_id` | `SessionId \| None` | runtime 宿主中的 worker ACP 会话号；离线可空 | `None` |
| `updated_at` | `Timestamp` | 最近一次状态变化时间 | 无 |

### 5.6 AgentQuery

查询 worker session 的条件；`agent.list` 只暴露 `capability`，调度核心内部可用 `profile` 找同 profile 的空闲 session。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `capability` | `Capability \| None` | 只看具备该能力标签的 worker | `None` |
| `profile` | `ProfileName \| None` | 只看某个 profile 的 worker session | `None` |

### 5.7 AgentPage

`agent.list` 的返回：在册 worker session 与 runtime 宿主提供的 worker profile。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agents` | `tuple[AgentDescriptor, ...]` | 在册 worker 快照 | `()` |
| `profiles` | `tuple[WorkerProfile, ...]` | runtime 宿主提供的 worker profile，供 lead 决定是否新建 | `()` |

### 5.8 UserTask

用户任务的根记录。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `user_task_id` | `UserTaskId` | 用户任务编号 | 无 |
| `request` | `str` | 用户任务完整原文；不摘要、不截断 | 无 |
| `state` | `UserTaskState` | 当前状态 | `UserTaskState.OPEN` |
| `created_at` | `Timestamp` | 创建时间 | 无 |
| `updated_at` | `Timestamp` | 最近一次状态变化时间 | 无 |

### 5.9 UserTaskReceipt

`user_task.open` 的返回。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `user_task_id` | `UserTaskId` | 新建的用户任务 | 无 |
| `state` | `UserTaskState` | 登记后的状态，通常为 `open` | 无 |

### 5.10 TaskSpec

lead 派活时的任务描述，`task.assign` 的请求体；`user_task_id` 由工具参数单独传入。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `goal` | `str` | 任务目标，上限 8 KiB | 无 |
| `acceptance` | `str` | 验收标准，上限 2 KiB | 无 |
| `deadline` | `Timestamp` | 截止时间，必须晚于当前时间 | 无 |
| `worker` | `str` | lead 点名的在册 worker session 名或 runtime 宿主 worker profile 名 | 无 |
| `capabilities` | `tuple[Capability, ...]` | 要求的能力标签，供调度校验覆盖 | `()` |

### 5.11 Task

账本里的 worker 子任务记录。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 任务编号 | 无 |
| `user_task_id` | `UserTaskId` | 所属用户任务 | 无 |
| `spec` | `TaskSpec` | 原始任务描述 | 无 |
| `state` | `TaskState` | 当前状态 | `TaskState.QUEUED` |
| `assignee` | `AgentId \| None` | 实际执行的 worker | `None` |
| `attempts` | `int` | 进入 `running` 的次数；派发重试由调度核心另记 | `0` |
| `created_at` | `Timestamp` | 创建时间 | 无 |
| `updated_at` | `Timestamp` | 最近一次状态变化时间 | 无 |

### 5.12 TaskReceipt

`task.assign` 的返回，表示是否受理。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 任务编号 | 无 |
| `state` | `TaskState` | 受理后的状态，通常为 `queued` | 无 |
| `accepted` | `bool` | 是否受理 | 无 |
| `error` | `ErrorEnvelope \| None` | 不受理的原因 | `None` |

### 5.13 TaskEvent

一次状态变化记录，供 `task.status` 与审计还原。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `seq` | `Seq` | 本表内递增的序号 | 无 |
| `task_id` | `TaskId` | 所属任务 | 无 |
| `from_state` | `TaskState \| None` | 变化前状态，新建时为 `None` | `None` |
| `to_state` | `TaskState` | 变化后状态 | 无 |
| `cause` | `str` | 触发原因，人可读 | 无 |
| `at` | `Timestamp` | 发生时间 | 无 |

### 5.14 TaskResult

worker 交结果，`task.complete` 的请求体。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 所属任务 | 无 |
| `summary` | `str` | 结果摘要，上限 16 KiB | 无 |
| `refs` | `tuple[str, ...]` | 证据：提交、文件、产物路径，最多 32 项、每项 256 B | `()` |
| `usage` | `dict[str, int] \| None` | token 或调用次数等用量 | `None` |

### 5.15 TaskView

`task.status` 的返回。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task` | `Task` | 任务当前快照 | 无 |
| `last_events` | `tuple[TaskEvent, ...]` | 最近若干条状态变化 | `()` |

### 5.16 TaskFilter

`task.list` 的查询条件。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `state` | `TaskState \| None` | 只看某个状态 | `None` |
| `worker` | `AgentId \| None` | 只看某个 worker 的任务 | `None` |
| `user_task_id` | `UserTaskId \| None` | 只看某个用户任务下的子任务 | `None` |
| `limit` | `int` | 返回条数上限，1..200 | `50` |
| `cursor` | `str \| None` | 上一页返回的 `next_cursor`，首页为 `None` | `None` |

### 5.17 TaskListPage

`task.list` 的返回。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `tasks` | `tuple[Task, ...]` | 任务列表 | `()` |
| `next_cursor` | `str \| None` | 下一页游标，没有更多时为 `None` | `None` |

### 5.18 PermissionAsk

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

### 5.19 ElicitationAsk

worker 用 elicitation 向客户端要信息时 hub 生成的问题；与权限问题共用待决策表与超时，只是答案形态不同。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 问题编号 | 无 |
| `task_id` | `TaskId` | 关联任务 | 无 |
| `agent_id` | `AgentId` | 发起请求的 worker | 无 |
| `message` | `str` | 对端给的说明，清洗后 ≤ 2 KiB | 无 |
| `schema` | `dict[str, object]` | 期望的答案结构，≤ 8 KiB | `{}` |
| `expires_at` | `Timestamp` | 超时时间，到点按拒绝处理 | 无 |

### 5.20 PendingQuestion

`ask.pending` 返回的一条待决策；权限与 elicitation 二选一。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `kind` | `QuestionKind` | 这一条是权限还是 elicitation | 无 |
| `permission` | `PermissionAsk \| None` | 权限问题，`kind = permission` 时非空 | `None` |
| `elicitation` | `ElicitationAsk \| None` | 信息索取，`kind = elicitation` 时非空 | `None` |
| `remaining_s` | `int` | 剩余秒数 | 无 |

### 5.21 PendingPage

`ask.pending` 的返回。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `questions` | `tuple[PendingQuestion, ...]` | 待决策清单 | `()` |

### 5.22 DecisionAnswer

lead 的答复，`ask.answer` 的请求体。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 回答哪一个问题 | 无 |
| `decision` | `PermissionDecision` | 放行一次、本会话放行或拒绝 | 无 |
| `text` | `str` | 权限请求时是理由，elicitation 时是答案正文，上限 4 KiB | 无 |
| `source` | `DecisionSource` | 决策来源，写审计 | 无 |

### 5.23 AuditRecord

一条审计记录，对应 JSON Lines 里的一行。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ts` | `Timestamp` | 发生时间 | 无 |
| `seq` | `Seq` | 本审计文件内递增的序号，缺号即可疑 | 无 |
| `schema_version` | `int` | 日志格式版本 | `1` |
| `layer` | `str` | 所属层：`acp` / `mcp` / `sched` / `ledger` / `lead` / `decision` / `hub` | 无 |
| `kind` | `str` | 层内事件名，如 `tools/call` | 无 |
| `actor` | `str` | 发起方 | 无 |
| `target` | `str` | 接收方 | 无 |
| `task_id` | `TaskId \| None` | 关联任务 | `None` |
| `user_task_id` | `UserTaskId \| None` | 关联用户任务 | `None` |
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

### 5.24 LeadTrigger

`lead_triggers` 队列中的一条记录，由调度核心生成；一行一次待注入的唤醒。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `seq` | `Seq` | 本表内递增的序号，投递顺序 | 无 |
| `user_task_id` | `UserTaskId` | 触发所属用户任务 | 无 |
| `task_id` | `TaskId` | 触发所属 worker 子任务 | 无 |
| `kind` | `LeadTriggerKind` | 触发种类 | 无 |
| `at` | `Timestamp` | 生成时间 | 无 |
| `delivered_at` | `Timestamp \| None` | ACP prompt 被宿主接受并触发下一轮的时间；`None` 表示待投递 | `None` |

### 5.25 LeadNotice

ACP 客户端注入一条 lead 触发时携带的结构化消息。它由调度核心从 `UserTask.request`、`Task` 与 `TaskResult` 组装；不落库。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `user_task_id` | `UserTaskId` | 所属用户任务 | 无 |
| `task_id` | `TaskId` | 触发所属 worker 子任务 | 无 |
| `kind` | `LeadTriggerKind` | 触发种类 | 无 |
| `task_state` | `TaskState` | worker 子任务当前状态 | 无 |
| `request` | `str` | 用户任务完整原文，不带摘要、不截断 | 无 |
| `result` | `TaskResult \| None` | `task_state = done` 时的结果，其余状态为 `None` | `None` |
| `reason` | `str \| None` | 失败或取消原因；正常完成时为 `None` | `None` |
| `at` | `Timestamp` | 生成时间 | 无 |

### 5.26 LeadDelivery

`notify_lead` 的返回：ACP prompt 是否已经被宿主接受并触发 lead 下一轮。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `status` | `str` | `delivered` 已触发 / `conflict` lead 正忙 / `unavailable` ACP 入口不可用 | 无 |
| `session_id` | `SessionId \| None` | 被注入的已有 lead session；不可用时为 `None` | `None` |
| `error` | `ErrorEnvelope \| None` | `conflict` / `unavailable` 的详情 | `None` |
| `at` | `Timestamp` | 结果时间 | 无 |

### 5.27 TaskWaitResult

`task.wait` 的返回：终态快照与结果，或到点时的当前快照。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task` | `TaskView` | 任务当前快照 | 无 |
| `result` | `TaskResult \| None` | 任务为 `done` 时的结果，其余状态为 `None` | `None` |
| `timed_out` | `bool` | 是否到点返回；终态返回为 `False` | `False` |

### 5.28 DispatchOutcome

`dispatch` 的返回：三种回答与可重试原因。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `status` | `str` | `dispatched` / `queued` / `rejected` | 无 |
| `task_id` | `TaskId` | 本次派发的任务 | 无 |
| `agent_id` | `AgentId \| None` | 成功派发或已占用时的 worker | `None` |
| `error` | `ErrorEnvelope \| None` | `rejected` / `queued` 的原因 | `None` |
| `reason` | `str \| None` | 机器可读短原因：`busy`、`offline`、`not_registered`、`capability`、`backoff`、`inflight`、`terminal` | `None` |
| `retry_at` | `Timestamp \| None` | `queued` 且带退避时的下次尝试时间 | `None` |

### 5.29 RoundOutcome

一次 worker 轮次结束的回调参数，是 `on_round_finished` 的入参。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 哪个任务的轮次 | 无 |
| `stop_reason` | `StopReason` | 结束原因 | 无 |
| `error` | `ErrorEnvelope \| None` | 轮次以错误结束时带上 | `None` |
| `round_id` | `RoundId \| None` | 轮次号，调度核心据此去重 | `None` |
| `session_id` | `SessionId \| None` | 轮次所在会话 | `None` |
| `trace_id` | `TraceId \| None` | 本次轮次的追踪号 | `None` |
| `finished_at` | `Timestamp \| None` | 轮次结束时间 | `None` |

### 5.30 PromptTicket

`prompt` 提交成功后的回执；提交成功不等于轮次完成。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `round_id` | `RoundId` | 本次轮次号 | 无 |
| `task_id` | `TaskId \| None` | 绑定的任务；非任务轮次为 `None` | `None` |
| `session_id` | `SessionId` | 轮次所在会话 | 无 |
| `started_at` | `Timestamp` | 提交时间 | 无 |
| `deadline_at` | `Timestamp` | 建议的轮次截止时间 | 无 |

### 5.31 SessionHandle

一类 ACP 会话的句柄；worker session 由 hub 通过 ACP 向 runtime 宿主请求创建，外部 lead session 由宿主提供。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session_id` | `SessionId` | ACP 会话号 | 无 |
| `agent_id` | `AgentId` | 该会话的 Agent 身份；lead session 用配置的 lead 身份 | 无 |
| `capabilities` | `tuple[str, ...]` | ACP 协商得到的会话能力 | `()` |

## 6. 组件接口

约定：`→` 请求到响应（同步调用或 RPC），`⇢` 只发通知不回执。返回类型中的 `ErrorEnvelope` 以失败结果或异常携带，不跨进程。

### 6.1 MCP 工具面

```python
# 用户任务
user_task.open(request: str, meta: RequestMeta) -> UserTaskReceipt
user_task.finish(user_task_id: UserTaskId, outcome: UserTaskState, meta: RequestMeta) -> Ack
# 任务
agent.list(query: AgentQuery) -> AgentPage
task.assign(user_task_id: UserTaskId, spec: TaskSpec, meta: RequestMeta) -> TaskReceipt
task.status(task_id: TaskId) -> TaskView
task.list(filter: TaskFilter) -> TaskListPage
task.wait(task_id: TaskId, timeout_s: int = 30) -> TaskWaitResult
task.complete(result: TaskResult, meta: RequestMeta) -> Ack
task.cancel(task_id: TaskId, reason: str, meta: RequestMeta) -> Ack
# 人工决策
ask.pending(task_id: TaskId | None = None) -> PendingPage
ask.answer(answer: DecisionAnswer, meta: RequestMeta) -> Ack
# 调度核心回调，不是 MCP 工具
wake_task(task_id: TaskId, view: TaskView) -> None
```

`user_task.finish` 的 `outcome` 只接受 `done` / `cancelled`；`user_task.open` 只登记、不触发 lead。`agent.list` 只暴露 `AgentQuery.capability`；工具参数和返回字段见 [mcp.md](mcp.md)。工具返回不携带未读通知计数：任务终态与待决策由调度核心写入 `lead_triggers`，再由 ACP 客户端注入 lead session。

### 6.2 调度核心

调度核心负责任务调度与 worker session 池，不启动、不停止 worker 进程。点名在册 worker session 时直接占用；点名 worker profile 时先用注册表找同 profile 的空闲 session，没有才通过 ACP 客户端向 runtime 宿主请求创建。worker session 丢失时由 ACP 客户端回调 `on_session_closed`；调度核心只处理任务与 session 状态，不管理 runtime 进程。

```python
async submit(task: Task, meta: RequestMeta) -> TaskReceipt
async dispatch(task_id: TaskId, meta: RequestMeta) -> DispatchOutcome
def on_round_finished(task_id: TaskId, outcome: RoundOutcome) -> None
def on_session_closed(agent_id: AgentId, session_id: SessionId, reason: str) -> None
def track_question(ask: PermissionAsk | ElicitationAsk, task_id: TaskId,
                   agent_id: AgentId, session_id: SessionId, trace_id: TraceId) -> None
def on_permission_timeout(question_id: QuestionId) -> None
async cancel(task_id: TaskId, reason: str, meta: RequestMeta) -> Ack
def release_agent(agent_id: AgentId, meta: RequestMeta | None = None) -> None
```

`track_question` 由 ACP 客户端在升级权限 / elicitation 时调用，调度核心据此写入 `awaiting_decision` 触发；`on_round_finished`、`on_session_closed` 与 `on_permission_timeout` 是 ACP 客户端回调。`on_session_closed` 将对应 worker 置为 `offline`；若它仍持有活动任务，任务置 `failed` 并写入 lead 触发。调度核心负责按 `lead_triggers` 顺序构造 `LeadNotice` 并调用 ACP 客户端 `notify_lead`；只有用户任务仍为 `open` 时才投递，用户任务结束后未投递的触发不再投递。调度核心可通过 ACP 客户端读取 runtime 宿主的 worker profile 目录，用于校验 profile 目标与能力覆盖。

### 6.3 注册表

```python
register(descriptor: AgentDescriptor, meta: RequestMeta) -> Ack
occupy(agent_id: AgentId, task_id: TaskId, meta: RequestMeta) -> bool  # False 表示已被占用或离线
release(agent_id: AgentId, meta: RequestMeta) -> Ack
mark_offline(agent_id: AgentId, reason: str, meta: RequestMeta) -> Ack
get(agent_id: AgentId) -> AgentDescriptor | None
page(query: AgentQuery) -> AgentPage
```

读接口 `get` / `page` 不带 `meta`；四个写接口必须带，用于审计串联。lead session 不登记；`register` 只接受 worker descriptor。

### 6.4 任务账本

```python
open_user_task(request: str, meta: RequestMeta) -> UserTask
finish_user_task(user_task_id: UserTaskId, outcome: UserTaskState, meta: RequestMeta) -> Ack
user_task(user_task_id: UserTaskId) -> UserTask | None
create_task(user_task_id: UserTaskId, spec: TaskSpec, meta: RequestMeta,
            at: Timestamp | None = None) -> Task
transition(task_id: TaskId, to_state: TaskState, cause: str, at: Timestamp,
           meta: RequestMeta, assignee: AgentId | None = None) -> TaskEvent
attach_result(result: TaskResult, meta: RequestMeta, at: Timestamp) -> TaskEvent
task(task_id: TaskId) -> Task | None
result(task_id: TaskId) -> TaskResult | None
events(task_id: TaskId, since_seq: Seq = 0) -> tuple[TaskEvent, ...]
page(filter: TaskFilter) -> TaskListPage
append_lead_trigger(user_task_id: UserTaskId, task_id: TaskId,
                    kind: LeadTriggerKind, at: Timestamp,
                    meta: RequestMeta) -> LeadTrigger
pending_lead_triggers(limit: int = 50) -> tuple[LeadTrigger, ...]
mark_lead_trigger_delivered(seq: Seq, at: Timestamp, meta: RequestMeta) -> Ack
```

`open_user_task` 保存完整原文；`create_task` 校验用户任务仍为 `open`；`finish_user_task` 校验没有 `queued` / `running` / `blocked` 子任务。`append_lead_trigger` 只在用户任务仍为 `open` 时生成；`pending_lead_triggers` 按 `seq` 升序取未投递项；`mark_lead_trigger_delivered` 由调度核心在 ACP prompt 返回 `delivered` 后调用。账本不实现重启恢复、保留期清理、进度查询、worker 间通信或外部事件。

### 6.5 ACP 客户端

```python
def worker_profiles() -> tuple[WorkerProfile, ...]
async new_worker_session(agent_id: AgentId, profile: ProfileName,
                         meta: RequestMeta) -> SessionHandle
async prompt(session: SessionId, text: str, meta: RequestMeta,
             task_id: TaskId | None = None, timeout_s: int | None = None) -> PromptTicket
async cancel(session: SessionId, reason: str, meta: RequestMeta) -> Ack
async close(session: SessionId, reason: str, meta: RequestMeta) -> Ack
async resolve(question_id: QuestionId, decision: PermissionDecision, text: str,
              source: DecisionSource, meta: RequestMeta) -> Ack
def pending(task_id: TaskId | None = None) -> PendingPage
async notify_lead(notice: LeadNotice, meta: RequestMeta) -> LeadDelivery
# 反向回调
def on_permission(session: SessionId, ask: PermissionAsk) -> PermissionDecision | None
def on_round_finished(task_id: TaskId, outcome: RoundOutcome) -> None
def on_session_closed(agent_id: AgentId, session_id: SessionId, reason: str) -> None
```

`worker_profiles()` 读取 runtime 宿主预定义的只读 worker profile 目录；`new_worker_session` 通过宿主的多会话 ACP 入口按 profile 请求创建 worker session，并携带 hub 分配的 `agent_id`。`prompt` / `cancel` / `close` 只用于 worker session；`close` 关闭 worker session，不停止 runtime 进程，也不关闭 lead session。外部 lead session 由宿主提供已有 ACP 入口和 `SessionHandle`，`notify_lead` 只对那个已有 session 发 `session/prompt`，不调用 `session/new` / `session/close`；用户界面与 lead 的权限由宿主负责。`notify_lead` 返回 `delivered` / `conflict` / `unavailable`，`conflict` / `unavailable` 时调度核心保留触发。`session/update` 与 elicitation 按 ACP 接收；本期不做进度查询或持久化，也不提供 `on_update` 回调。`on_session_closed` 在 runtime 宿主报告 worker session 关闭或丢失时通知调度核心。

### 6.6 审计日志

```python
emit(record: AuditRecord) -> None
flush() -> Ack
last_hash() -> Sha256
```

`emit` 入队即返回；通用字段覆盖 `seq`、`prev_hash`、`hash` 与脱敏后的 `args_hash`。审计日志由只读文件消费者追溯；本期不开放 MCP 查询、不提供审计查询 CLI，也不实现轮转、保留期、完整性校验与写盘失败兜底。

### 6.7 装配与 CLI

装配层是进程内组合层，不是独立运行部件：读配置、构造 hub 部件、接线、按顺序启停，并提供命令行入口。它不持有业务状态，不做任务判定。

```python
build(config_path: str) -> Hub
async start(hub: Hub) -> None
async stop(hub: Hub) -> None
def main(argv: list[str]) -> int
```

配置与启动：

- hub 配置给出可接受的 lead 身份、权限规则、runtime host ACP 入口与 hub 自身设置；worker profile 由 runtime 宿主预定义，hub 只读取和传递，不在 hub 配置中保存 `command` / `args` / `cwd` / `env` 或 worker 启动模板。校验失败直接报错退出。
- 宿主提供已有 lead session 的 ACP 入口与 `SessionHandle`，以及 worker profile 目录，装配时交给 ACP 客户端；hub 不启动 lead、不调用 `session/new` 创建 lead session、不接管用户界面。lead session 的 MCP 配置由它自己的宿主注入，使用同一个 `alpaca_agent_hub mcp --stdio` shim。
- MCP 传输只开本机 Unix socket `state/run/mcp.sock`（目录 0700、socket 0600），不开 TCP 端口。lead session 以自己的 MCP 连接接入；worker session 的 shim 由 runtime 宿主在 `session/new` 时注入。连接先发 `hub/hello`（`agent_id` + `role`），lead 必须匹配配置，worker 必须在注册表中。
- 启动顺序：审计 → 任务账本 → 注册表 → ACP 客户端（连接 runtime 宿主多会话入口、读取 worker profile 目录）→ 调度核心 → MCP 工具面；关闭反向。worker session 由调度核心在 dispatch 时通过 ACP 客户端按 profile 请求 runtime 宿主创建或复用，hub 不启动、不回收 worker 进程。装配层把 MCP 的 `wake_task` 与 ACP 的 `on_round_finished` / `on_permission_timeout` / `track_question` / `on_session_closed` 接到对应部件。
- CLI 保留 `run`（启动前台 hub）与 `mcp --stdio`（Agent 接入桥）。lead session 不由 hub 启动，本期不提供用户入口或额外的查询命令。

## 7. 接口总表

| 从 | 到 | 通道 | 接口（请求 → 响应） | 同步性 |
| --- | --- | --- | --- | --- |
| lead session | MCP 工具面 | `mcp --stdio` shim → Unix socket | `agent.list` / `user_task.open` / `task.assign` / `task.status` / `task.list` / `task.wait` / `task.cancel` / `user_task.finish` / `ask.pending` / `ask.answer` | 同步（`task.wait` 长轮询） |
| worker session | MCP 工具面 | `mcp --stdio` shim → Unix socket | `agent.list` / `task.status` / `task.complete` | 同步 |
| lead session / worker session | MCP 传输层 | stdio shim → Unix socket | `hub/hello`（`agent_id` + `role`）→ 绑定身份，随后 `initialize` / `tools/*` | 同步 |
| MCP 工具面 | 注册表 | 函数调用 | `page(AgentQuery) → AgentPage` | 同步 |
| MCP 工具面 | 任务账本 | 函数调用 | `open_user_task` / `finish_user_task` / `user_task` / `create_task` / `task` / `events` / `result` / `attach_result` / `page` | 同步 |
| MCP 工具面 | 调度核心 | 函数调用 | `submit(Task, meta) → TaskReceipt` / `cancel` / `release_agent` | 异步 / 通知 |
| MCP 工具面 | ACP 客户端 | 函数调用 | `worker_profiles() → tuple[WorkerProfile, ...]` / `pending(TaskId?) → PendingPage` / `resolve(DecisionAnswer) → Ack` | 同步 / 异步 |
| 调度核心 | 注册表 | 函数调用 | `get(AgentId) → AgentDescriptor?` / `page(AgentQuery) → AgentPage` / `occupy` / `release` | 同步 |
| 调度核心 | 任务账本 | 函数调用 | `task` / `events` / `transition` / `result` / `append_lead_trigger` / `pending_lead_triggers` / `mark_lead_trigger_delivered` / `user_task` | 同步 |
| 调度核心 | ACP 客户端 | 函数调用 | `worker_profiles()` / `new_worker_session` / `prompt` / `cancel` / `close` / `notify_lead(LeadNotice) → LeadDelivery` | 异步（开轮次即返回）/ 提交即返回 |
| 调度核心 | MCP 工具面 | 回调 | `wake_task(TaskId, TaskView)` | 通知 |
| ACP 客户端 | runtime 宿主（worker session） | ACP | `session/new(profile)` / `session/prompt(text) → PromptTicket` / `session/cancel` / `session/close`；结果走 `on_round_finished` | 轮次级异步 |
| ACP 客户端 | runtime 宿主（lead session） | ACP | 已有 lead session `session/prompt(LeadNotice) → LeadDelivery` | 提交即返回 |
| ACP 客户端 | runtime 宿主（profile 目录） | ACP / 宿主适配器 | `worker_profiles() → tuple[WorkerProfile, ...]` | 同步读取 |
| ACP 客户端 | 调度核心 | 回调 | `on_round_finished` / `on_session_closed` / `on_permission_timeout` / `track_question` | 通知 |
| worker session | ACP 客户端 | ACP 通知 / 请求 | `session/update`、`request_permission`、`elicitation` | 流式 |
| 装配层 | 全部部件 | 进程内调用 | `build` / `start` / `stop`；注册回调与网关，注入宿主提供的 lead session ACP 入口与 worker profile 目录 | 启动 / 关闭 |
| 所有部件 | 审计日志 | 函数调用 | `emit(AuditRecord)` | 入队即返回 |

## 8. 错误码语义

| 错误码 | 触发点 | 调用方该怎么做 |
| --- | --- | --- |
| `invalid_argument` | 参数缺失、字段超长、`deadline` 已过、`outcome` 非法 | 修参数重试，不重试同参数 |
| `not_found` | `user_task_id` / `task_id` / `agent_id` / `question_id` 不存在，或任务不属于该 worker | 用 `task.list` / `agent.list` / `ask.pending` 刷新后再试 |
| `conflict` | worker 忙、任务已终态、用户任务仍有活动子任务、问题已答、同一幂等键的参数不同 | 换目标 / 先处理活动子任务 / 不重复回答 |
| `unavailable` | runtime 宿主 ACP 入口不可用、worker session 不可用、lead session ACP 入口不可用、hub 正在关闭 | 退避重试；lead 可改派或等宿主恢复 |
| `timeout` | 轮次超时；`task.wait` 到点不是错误，由 `TaskWaitResult.timed_out` 表示 | 需要超时错误的上层带 `trace_id` 记录；task.wait 按 timed_out 继续 |
| `denied` | 调用方角色不允许，或权限被规则 / 决策拒绝 | 换方案，不重复请求同一命令 |
| `internal` | 未预期异常 | 带 `trace_id` 报给 lead，写审计 |

## 9. 数据量与配额

| 字段 | 上限 | 超限行为 |
| --- | --- | --- |
| `UserTask.request` | 不设业务上限 | 不摘要、不截断；下层传输 / 存储失败时返回错误，禁止静默裁剪 |
| `TaskSpec.goal` | 8 KiB | `invalid_argument` |
| `TaskSpec.acceptance` | 2 KiB | `invalid_argument` |
| `TaskEvent.cause` | 512 B | `invalid_argument` |
| `TaskResult.summary` | 16 KiB | `invalid_argument` |
| `TaskResult.refs` | 32 项、每项 256 B | `invalid_argument` |
| `DecisionAnswer.text` | 4 KiB | `invalid_argument` |
| `ElicitationAsk.message` | 2 KiB | 截断到 2 KiB 并写审计 |
| `ElicitationAsk.schema` | 8 KiB | `invalid_argument` |
| `TaskFilter.limit` | 1..200 | 夹到边界 |
| `task.wait.timeout_s` | 1..60 | 夹到边界；只读调用不记录事件 |
| 审计单行 | 8 KiB | 参数超限只留哈希与键名 |

`LeadNotice.request` 直接来自 `UserTask.request`，不截断；`LeadNotice.result` 沿用 `TaskResult` 的字段上限。本期不提供进度、事件、看板或 worker 间消息的配额。

## 10. 用接口重画的流程图

### 10.1 接口视角：谁调用谁、带什么类型

```mermaid
flowchart LR
    U["用户"]
    H["runtime 宿主"]
    L["lead session"]
    W["worker session"]

    subgraph HUB["hub 进程"]
        MCP["MCP 工具面"]
        CORE["调度核心"]
        REG["注册表"]
        ACPC["ACP 客户端"]
        LEDGER["任务账本"]
        AUD["审计日志"]
    end

    DB["SQLite state/hub.db"]
    AF["审计文件 state/audit/"]

    U -->|"对话"| L
    L -->|"回复"| U
    H -->|"承载"| L
    H -->|"承载 / 创建"| W
    L -->|"工具调用（见 mcp.md）"| MCP
    MCP -->|"page(AgentQuery)→AgentPage"| REG
    MCP -->|"open_user_task / create_task / finish_user_task / page / result"| LEDGER
    MCP -->|"submit(Task,meta)→TaskReceipt / cancel / release_agent"| CORE
    MCP -->|"worker_profiles()→tuple[WorkerProfile, ...] / pending(TaskId?)→PendingPage / resolve(DecisionAnswer)→Ack"| ACPC
    CORE -->|"get / page / occupy / release"| REG
    CORE -->|"task / transition / append_lead_trigger / mark_lead_trigger_delivered"| LEDGER
    CORE -->|"worker_profiles() / new_worker_session / prompt / cancel / close / notify_lead(LeadNotice)→LeadDelivery"| ACPC
    CORE -->|"wake_task(TaskId,TaskView)"| MCP
    ACPC <-->|"session/new(profile) / session/prompt / session/cancel / session/close"| H
    H -.->|"worker profile 目录（只读）"| ACPC
    H -->|"注入已有 lead session 并启动一轮"| L
    ACPC -->|"on_round_finished / on_session_closed / on_permission_timeout / track_question"| CORE
    W -->|"task.complete(TaskResult)"| MCP
    W -->|"session/update / request_permission / elicitation"| ACPC
    MCP -->|"emit(AuditRecord)"| AUD
    ACPC -->|"emit(AuditRecord)"| AUD
    CORE -->|"emit(AuditRecord)"| AUD
    REG -->|"emit(AuditRecord)"| AUD
    LEDGER -->|"emit(AuditRecord)"| AUD
    REG -->|"agents"| DB
    LEDGER -->|"用户任务、任务、结果、lead 触发"| DB
    AUD -->|"追加写入"| AF
```

边上写的是 `方法(请求类型)->响应类型`；完整清单见第 7 节，MCP 工具字段见 [mcp.md](mcp.md)。

### 10.2 一次用户任务：从登记到 lead 注入

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant H as runtime 宿主
    participant L as lead session
    participant M as MCP 工具面
    participant K as 任务账本
    participant S as 调度核心
    participant R as 注册表
    participant A as ACP 客户端
    participant W as worker session

    U->>L: 完整用户任务原文
    L->>M: user_task.open(request)
    M->>K: open_user_task(request, meta) -> UserTask
    M-->>L: UserTaskReceipt(user_task_id, open)
    L->>M: task.assign(user_task_id, TaskSpec)
    M->>K: user_task(user_task_id) / create_task(user_task_id, spec, meta) -> Task
    M->>S: submit(task, meta) -> TaskReceipt
    M-->>L: TaskReceipt(task_id, queued)
    S->>K: task(task_id) / events(task_id)
    S->>R: get(worker) / page(AgentQuery(profile, state=idle)) -> AgentPage
    alt 点名在册 worker session
        S->>R: occupy(agent_id, task_id, meta) -> true
    else 点名 profile 且有空闲 session
        S->>R: occupy(agent_id, task_id, meta) -> true
    else 点名 profile 且无空闲 session
        S->>A: new_worker_session(agent_id, profile, meta) -> SessionHandle
        A->>H: session/new(profile, mcpServers=hub shim)
        H->>W: 创建 worker session
        H-->>A: SessionHandle(session_id, agent_id, capabilities)
        A-->>S: SessionHandle
        S->>R: register(AgentDescriptor, meta) / occupy(agent_id, task_id, meta)
    end
    S->>A: prompt(session, brief, meta, task_id, timeout_s) -> PromptTicket
    S->>K: transition(task_id, running, cause, at, meta, assignee) -> TaskEvent
    A->>H: session/prompt(text)
    H->>W: 执行子任务
    W->>M: task.complete(TaskResult) -> Ack
    M->>K: attach_result(result, meta, at) -> TaskEvent
    M->>S: release_agent(agent_id, meta)
    S->>K: result(task_id) -> TaskResult?
    S->>K: append_lead_trigger(user_task_id, task_id, TASK_DONE, at, meta) -> LeadTrigger
    S->>A: notify_lead(LeadNotice, meta) -> LeadDelivery
    A->>H: session/prompt（已有 lead session）
    H->>L: 写入 session，启动下一轮
    A-->>S: LeadDelivery(status)
    alt delivered
        S->>K: mark_lead_trigger_delivered(seq, at, meta) -> Ack
    else conflict / unavailable
        Note over S: 触发留在 lead_triggers 待重试
    end
    S->>M: wake_task(task_id, TaskView)
    M-->>L: TaskWaitResult（若有等待者）
```

`user_task.open` 只登记，不生成 lead 触发。用户任务完成由 lead 再调用 `user_task.finish`；worker session 丢失、超时或 cancelled 触发走同一 `LeadTrigger` / `LeadNotice` / `notify_lead` 链路，不另开通知机制。

### 10.3 权限与人工决策：待决策如何触发 lead

```mermaid
sequenceDiagram
    autonumber
    participant W as worker session
    participant H as runtime 宿主
    participant A as ACP 客户端
    participant S as 调度核心
    participant K as 任务账本
    participant M as MCP 工具面
    participant L as lead session
    participant U as 用户
    participant AUD as 审计日志

    W->>H: request_permission(tool, command, paths, options)
    H->>A: request_permission(tool, command, paths, options)
    A->>A: 规则判定：规则放行 / 硬性拒绝 / lead 自治
    alt 规则命中
        A-->>H: PermissionDecision
        H-->>W: PermissionDecision
        A->>AUD: emit(AuditRecord)
    else 升级
        A->>S: track_question(ask, task_id, agent_id, session_id, trace_id) -> None
        S->>K: append_lead_trigger(user_task_id, task_id, AWAITING_DECISION, at, meta) -> LeadTrigger
        S->>A: notify_lead(LeadNotice, meta) -> LeadDelivery
        A->>H: session/prompt（已有 lead session）
        H->>L: 注入并触发下一轮
        L->>M: ask.pending(task_id) -> PendingPage
        M->>A: pending(task_id) -> PendingPage
        M-->>L: PendingPage
        alt lead 自治
            Note over L: lead 决定并给出理由
        else 用户拍板
            L->>U: 转述权限请求与建议
            U-->>L: 允许 / 拒绝
        end
        L->>M: ask.answer(DecisionAnswer)
        M->>A: resolve(question_id, decision, text, source, meta) -> Ack
        A-->>H: PermissionDecision
        H-->>W: PermissionDecision
        A->>AUD: emit(AuditRecord)
    end
```

## 11. 与 structure.md 的对应

| structure.md 部件 | 本文接口 | 数据结构 |
| --- | --- | --- |
| 外部 runtime 宿主 / lead session | 6.1、6.5、6.7 | WorkerProfile / UserTask / UserTaskReceipt / SessionHandle / LeadNotice / LeadDelivery |
| MCP 工具面 | 6.1、7 | AgentPage / UserTaskReceipt / TaskReceipt / TaskView / TaskWaitResult / PendingPage |
| 调度核心 | 6.2 | DispatchOutcome / RoundOutcome / LeadTrigger（生成）/ LeadNotice（组装） |
| 注册表 | 6.3 | AgentDescriptor / AgentQuery / AgentPage |
| ACP 客户端 | 6.5 | SessionHandle / WorkerProfile / PromptTicket / PermissionAsk / ElicitationAsk / LeadNotice / LeadDelivery |
| 任务账本 | 6.4 | UserTask / TaskSpec / Task / TaskEvent / TaskResult / TaskFilter / LeadTrigger |
| 审计日志 | 6.6 | AuditRecord |
| 装配与 CLI | 6.7 | 配置对象 / 宿主提供的 lead session 入口与 worker profile 目录 |
| worker session | 6.1、6.5 | TaskResult / PermissionAsk / ElicitationAsk |

## 12. 留给 low design 的问题

各组件设计文档（`docs/design/`）仍保留旧一轮的拆分口径，需按本 top design 与 [structure.md](structure.md) 同步；本期数据、接口与工具契约分别以 [datatype.md](datatype.md)、本文和 [mcp.md](mcp.md) 为准。

仍未决、留给 low design 或后续迭代：

- 各数据类的序列化 / 反序列化放在哪一层：`domain/serde.py` 还是各包内部？
- runtime 宿主如何把已有 lead session 与 worker session 暴露为多会话 ACP 入口：会话号如何配置、连接如何建立、用户轮次与注入轮次如何排队，以及是否需要 `session/load` / `session/resume`。
- runtime 宿主如何只读暴露 worker profile 目录，以及 `session/new` 的 profile 参数形态；hub 的 `agent_id` 分配、同 profile 空闲 session 复用、关闭与跨重启边界如何实现。
- ACP v2 的异步 `prompt` 取结果方式与超时归属；当前锁 v1 + 回调。
- elicitation 的线缆字段名与 `requestedSchema` 形状随 ACP SDK 版本不同，实现时按 SDK 核对。
- `session/load` / `session/resume` 只在能力声明支持时使用，默认向 runtime 宿主请求新建 worker session。
- MCP `tools/list` 的 schema 生成、stdio shim 的背压、断线重连与多连接上限。
- worker session 创建 / 复用、关闭、丢失处理与同 profile 池化的具体实现；hub 不管理 runtime 进程；独立 ACP 子进程 worker 模式见 [proposal.md](proposal.md)。
- 用户任务原文不截断时，传输与 SQLite 层的错误如何映射为 `invalid_argument` / `unavailable`，不能静默裁剪。
- 审计日志的只读查看方式（直接读 JSON Lines 还是后续 CLI）、过滤、校验与保留期；这些不影响本期运行。
- 旧组件设计文档（`mcp_tool_surface`、`scheduler`、`registry`、`acp_client`、`task_ledger`、`audit_log`、`assembly`）与新组件的对齐顺序；`event_entry`、`dashboard_export` 已不在本期。

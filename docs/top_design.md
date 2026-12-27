# top design：组件之间的数据类型与接口

> 目的：把 [structure.md](structure.md) 里的部件拆到「可以对着写代码」的粒度——但只到**组件边界**：每个跨部件传递的消息用什么类型、走哪个接口、多大、什么时候算成功或失败。函数内部实现与类成员留到 low design。
> 本文只规定接口与数据，不规定算法实现。工具参数与返回的逐项契约见 [mcp.md](mcp.md)；持久化表与字段见 [datatype.md](datatype.md)。

## 1. 范围与设计约束

- 覆盖范围：structure.md 中的用户、DSH / Claude Code lead 运行时（lead session 与 lead 注入插件）、worker 运行时（worker session）、hub 内的 MCP 工具面、调度核心、注册表、worker 适配器、lead 注入适配器、任务账本、审计日志；另含装配与 CLI（进程内组合层，不是独立运行部件）。
- 不在本文：函数内部逻辑、SQL 语句、性能优化。
- lead session 在 hub 外，由用户的 DSH 或 Claude Code 运行时承载，是用户直接对话的界面；hub 不拉起、不登记、不托管 lead session，也不提供用户入口。worker 由 hub 通过 DSH / Claude Code 原生 SDK 启动与恢复，是 hub 登记的会话；worker 的创建、复用、休眠与关闭由 worker 适配器负责，hub 不创建或托管 lead。

| 编号 | 设计约束 |
| --- | --- |
| C1 | 一个 `task_id` 只能有一个终态（`done` / `failed` / `cancelled`），状态切换只走允许的路径；worker 轮次结束不等于任务完成。 |
| C2 | 一个 `agent_id` 同时最多持有 1 个 `running` 或 `blocked` 任务。 |
| C3 | 所有跨部件请求都带 `trace_id`，同一请求产生的审计行使用同一个 `trace_id`。 |
| C4 | 各追加表使用本表自增的 `seq`，不维护全库序号；`seq` 不跨表比较。 |
| C5 | `user_task.open`、`task.assign`、`task.complete`、`user_task.finish`、`ask.answer` 对同一 `(actor, client_request_id)` 的重复调用返回同一结果。 |
| C6 | 审计行首尾相接（`prev_hash` / `hash`），任何删改都会在下一行暴露。 |
| C7 | worker 子任务进入终态（`done` / `failed` / `cancelled`）或出现待决策时，调度核心至多写一条 `lead_triggers`；lead 触发只经对应运行时的 lead 注入插件写入 lead session，不在 MCP 工具返回中分发；插件接受 / 写入之后才写 `delivered_at`，之后不重试；没有忙碌冲突语义。 |
| C8 | 用户任务以 lead 的 `user_task.finish` 为终态；仍有 `queued` / `running` / `blocked` 子任务时不允许结束，结束后不再接受新的 `task.assign`，该用户任务未投递的 lead 触发不再投递。 |
| C9 | 每个 worker 子任务归属一个用户任务；用户任务的 `request` 保存完整原文，不摘要、不截断。 |
| C10 | worker 由 hub 用 DSH / Claude Code 原生 SDK 启动，worker profile 由 hub 配置定义并有唯一运行时类型；每个活跃 worker 一个 runtime 进程。hub 负责启动、恢复与回收 worker runtime，但不创建或托管 lead session。 |
| C11 | `task.assign` 必须带 `workspace`；hub 校验它位于配置的允许根目录内。任务与 worker 会话都绑定 workspace，同 profile、同 workspace 才能复用 / 恢复，换 workspace 必须新建 worker。 |
| C12 | 任务完成后，worker 在轮次空闲 / 宽限后结束 runtime 进程但保留会话；取消、超时、权限 / 提问超时、runtime 崩溃也保留可恢复会话。恢复失败时 worker 置 `offline`、任务置 `failed` 并写 lead 触发，不自动新建。 |
| C13 | 每个 hub 同一时刻只绑定一个 lead（DSH 或 Claude Code，由配置选择）；lead 注入插件只接受对应运行时与逻辑 lead 身份的连接。 |

## 2. 类型约定

- 代码侧：Python 3.12 的不可变数据类（`@dataclass(frozen=True, slots=True)`），跨线程传递安全。
- 线缆侧：MCP 与 lead 插件桥都用 JSON-RPC 2.0 + JSON；两个 worker SDK 的本地传输由适配器封装，跨部件仍使用本文类型。字段名 `snake_case` 原样透传；时间一律 ISO 8601 UTC 毫秒字符串，例如 `2026-12-12T10:21:33.512Z`。
- 未知字段：接收方忽略并保留（写审计时原样存 `args`），保证加字段不破坏旧实现。
- 版本：审计行带 `schema_version`；工具参数只加可选字段，破坏性变更换工具名。
- 错误：同步接口返回 `Ack` 或带 `error` 的结果；异步接口失败抛带 `ErrorEnvelope` 的异常（如 `WorkerAdapterError` / `LeadBridgeError`），不跨进程边界。错误码见第 8 节。
- 身份：MCP 的 `actor` / `role` 由连接上的 `hub/hello` 绑定，lead 插件的运行时 / lead 身份由连接上的 `lead/hello` 绑定，均不由工具或请求参数传入；`RequestMeta.actor` 只表示已绑定的内部调用方。

## 3. 标量类型

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `UserTaskId` | `int` | 用户任务编号，由 `user_tasks.user_task_id` 自增分配 | 无 |
| `TaskId` | `int` | 任务编号，由 `tasks.task_id` 自增分配 | 无 |
| `AgentId` | `str` | 在册 worker session 的逻辑名，如 `worker-A`；hub 分配，区分大小写 | 无 |
| `ProfileName` | `str` | hub 配置中的 worker profile 名，如 `claude-worker` | 无 |
| `SessionId` | `str` | worker runtime 的会话号（DSH 或 Claude Code 的 session id）；休眠恢复时沿用 | 无 |
| `WorkspacePath` | `str` | worker 任务与会话绑定的绝对工作目录 | 无 |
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
| `IDLE` | `str` | 空闲，可接活；进程在跑或处于休眠由 `hibernated` 区分 | `"idle"` |
| `BUSY` | `str` | 正持有一个活动任务；`blocked` 任务的会话可能已休眠 | `"busy"` |
| `OFFLINE` | `str` | 会话不存在、已丢失或恢复失败，不可派活 | `"offline"` |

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
| `CONFLICT` | `str` | worker 忙、任务已终态、用户任务仍有活动子任务、问题已答、幂等键参数不同 | `"conflict"` |
| `UNAVAILABLE` | `str` | worker runtime 启动 / 恢复失败、lead 注入插件不可用或未连接、hub 正在关闭 | `"unavailable"` |
| `TIMEOUT` | `str` | 轮次超时或等待到点 | `"timeout"` |
| `DENIED` | `str` | 调用方角色不被允许，或权限被规则 / 决策拒绝 | `"denied"` |
| `INTERNAL` | `str` | 未预期异常 | `"internal"` |

### 4.7 StopReason

一次 worker 轮次结束的原因；worker 适配器把 SDK 结果归一化成这一套值。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `END_TURN` | `str` | 正常结束 | `"end_turn"` |
| `MAX_TOKENS` | `str` | token 触顶 | `"max_tokens"` |
| `MAX_TURNS` | `str` | 轮次或工具请求触顶 | `"max_turns"` |
| `CANCELLED` | `str` | 被 `cancel` 中断 | `"cancelled"` |
| `ERROR` | `str` | 本地或协议错误，具体码在 `error` 里 | `"error"` |

### 4.8 QuestionKind

待决策的类型；权限与原生提问共用一套待决策记录，答案形态不同。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `PERMISSION` | `str` | 枚举选项的权限请求 | `"permission"` |
| `QUESTION` | `str` | 运行时原生提问（DSH `user-question/ask` 或 Claude `AskUserQuestion`） | `"question"` |

### 4.9 LeadTriggerKind

worker 状态变化触发的种类。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `TASK_DONE` | `str` | worker 子任务 `done` | `"task_done"` |
| `TASK_FAILED` | `str` | worker 子任务 `failed` | `"task_failed"` |
| `TASK_CANCELLED` | `str` | worker 子任务 `cancelled` | `"task_cancelled"` |
| `AWAITING_DECISION` | `str` | 权限或原生提问待决策 | `"awaiting_decision"` |

### 4.10 RuntimeKind

worker 与 lead 注入所属的运行时类型。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `DSH` | `str` | DSH 运行时 | `"dsh"` |
| `CLAUDE` | `str` | Claude Code 运行时 | `"claude"` |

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

hub 配置定义的 worker 画像；`agent.list` 展示其中的名称、运行时类型、能力、工具与权限。模型 / preset / 凭据环境变量引用与 SDK 选项属于同一 profile 的运行时配置，不出现在 MCP 返回中；hub 不在 SQLite 建 profile 表。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `name` | `ProfileName` | profile 名；lead 点名、hub 交给 worker 适配器时用 | 无 |
| `runtime` | `RuntimeKind` | 该 profile 的 worker 运行时类型 | 无 |
| `capabilities` | `tuple[Capability, ...]` | 能力标签；供 lead 选人与调度校验 | `()` |
| `tools` | `tuple[str, ...]` | 该 profile 的工具名；由对应 worker 适配器映射到 DSH preset 或 Claude SDK 选项 | `()` |
| `permissions` | `tuple[str, ...]` | 该 profile 的权限标签；由 hub 权限规则与运行时配置共同执行 | `()` |

同一个 profile 可对应多个 worker 会话；hub 为每个会话分配独立的 `agent_id` 并登记。profile 只决定能力与运行时配置，不固定 workspace；workspace 由 `task.assign` 传入并在会话创建后绑定。模型、权限、凭据环境变量引用与 DSH preset / Claude SDK 选项由装配层从同一 profile 配置读取。

### 5.5 AgentDescriptor

在册 worker session 的当前快照。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 在册名 | 无 |
| `profile` | `ProfileName` | 所属 worker profile | 无 |
| `runtime` | `RuntimeKind` | 该 worker 的运行时类型；创建时写入，恢复时据此选择适配器 | 无 |
| `role` | `str` | 恒为 `worker`；lead 不登记 | `"worker"` |
| `capabilities` | `tuple[Capability, ...]` | 能力标签，lead 选人与调度校验用 | `()` |
| `workspace` | `WorkspacePath` | 与会话绑定的绝对工作目录 | 无 |
| `state` | `AgentState` | 忙闲状态 | `AgentState.IDLE` |
| `hibernated` | `bool` | runtime 进程已结束、会话仍可恢复时为真；与 `state` 正交 | `False` |
| `current_task` | `TaskId \| None` | 当前持有的任务号 | `None` |
| `session_id` | `SessionId \| None` | worker runtime 的会话号；`idle` / `busy` 时非空，`offline` 可空 | `None` |
| `updated_at` | `Timestamp` | 最近一次状态变化时间 | 无 |

### 5.6 AgentQuery

查询 worker session 的条件；`agent.list` 只暴露 `capability`，调度核心内部用 `profile`、`workspace` 与状态找同 profile、同 workspace 的空闲 / 休眠 worker。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `capability` | `Capability \| None` | 只看具备该能力标签的 worker | `None` |
| `profile` | `ProfileName \| None` | 只看某个 profile 的 worker session | `None` |
| `workspace` | `WorkspacePath \| None` | 只看绑定某个 workspace 的 worker | `None` |
| `state` | `AgentState \| None` | 只看某个状态的 worker | `None` |
| `hibernated` | `bool \| None` | 只看正在运行或已休眠的 worker | `None` |

### 5.7 AgentPage

`agent.list` 的返回：在册 worker session 与 hub 配置的 worker profile。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agents` | `tuple[AgentDescriptor, ...]` | 在册 worker 快照 | `()` |
| `profiles` | `tuple[WorkerProfile, ...]` | hub 配置的 worker profile，供 lead 决定是否新建 | `()` |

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
| `workspace` | `WorkspacePath` | 绝对工作目录，必须位于 hub 配置的允许根目录内；任务与 worker 会话据此绑定 | 无 |
| `worker` | `str` | lead 点名的在册 worker 名或 hub 配置的 worker profile 名 | 无 |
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

`command` 与 `paths` 来自 SDK 提供的工具入参；DSH 的 `approval/request` 通过 `callId` 关联 `tool/call` 事件补齐，无法补全时保持 `None` / 空元组，不伪造参数。

### 5.19 QuestionAsk

worker 使用运行时原生提问（DSH `user-question/ask` 或 Claude `AskUserQuestion`）时 hub 生成的问题；与权限问题共用待决策表与超时，答案是逐项选择 / 自由文本。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 问题编号 | 无 |
| `task_id` | `TaskId` | 关联任务 | 无 |
| `agent_id` | `AgentId` | 发起请求的 worker | 无 |
| `questions` | `tuple[QuestionItem, ...]` | 需要回答的问题项 | 无 |
| `expires_at` | `Timestamp` | 超时时间，到点按拒绝处理 | 无 |

### 5.20 PendingQuestion

`ask.pending` 返回的一条待决策；权限与原生提问二选一。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `kind` | `QuestionKind` | 这一条是权限还是原生提问 | 无 |
| `permission` | `PermissionAsk \| None` | 权限问题，`kind = permission` 时非空 | `None` |
| `question` | `QuestionAsk \| None` | 原生提问，`kind = question` 时非空 | `None` |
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
| `decision` | `PermissionDecision \| None` | 权限请求时是放行一次、本会话放行或拒绝；原生提问不传 | `None` |
| `answers` | `tuple[QuestionAnswer, ...]` | 原生提问的逐项答案；权限请求为空 | `()` |
| `text` | `str` | 权限请求时是理由；原生提问时是补充自由文本，上限 4 KiB | `""` |
| `source` | `DecisionSource` | 决策来源，写审计 | 无 |

### 5.23 AuditRecord

一条审计记录，对应 JSON Lines 里的一行。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ts` | `Timestamp` | 发生时间 | 无 |
| `seq` | `Seq` | 本审计文件内递增的序号，缺号即可疑 | 无 |
| `schema_version` | `int` | 日志格式版本 | `1` |
| `layer` | `str` | 所属层：`worker` / `mcp` / `sched` / `ledger` / `lead` / `decision` / `hub` | 无 |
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
| `delivered_at` | `Timestamp \| None` | lead 注入插件接受 / 写入对应会话的时间；`None` 表示待投递 | `None` |

### 5.25 LeadNotice

调度核心交给 lead 注入适配器的结构化消息。它由调度核心从 `UserTask.request`、`Task` 与 `TaskResult` 组装；不落库。适配器把它渲染成 `LeadInjection`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `user_task_id` | `UserTaskId` | 所属用户任务 | 无 |
| `task_id` | `TaskId` | 触发所属 worker 子任务 | 无 |
| `trigger_seq` | `Seq` | 生成该消息的 `lead_triggers.seq`，用于去重与插件回执关联 | 无 |
| `kind` | `LeadTriggerKind` | 触发种类 | 无 |
| `task_state` | `TaskState` | worker 子任务当前状态 | 无 |
| `request` | `str` | 用户任务完整原文，不带摘要、不截断 | 无 |
| `result` | `TaskResult \| None` | `task_state = done` 时的结果，其余状态为 `None` | `None` |
| `reason` | `str \| None` | 失败或取消原因；正常完成时为 `None` | `None` |
| `at` | `Timestamp` | 生成时间 | 无 |

### 5.26 LeadDelivery

`notify_lead` 的返回：lead 注入插件是否已经接受 / 写入本次注入。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `status` | `str` | `accepted` 插件已接受 / 已写入 / `unavailable` 插件未连接、握手不匹配或写入失败 | 无 |
| `session_id` | `SessionId \| None` | 插件报告的 lead 会话号；未知时为 `None` | `None` |
| `error` | `ErrorEnvelope \| None` | `unavailable` 的详情 | `None` |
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
| `reason` | `str \| None` | 机器可读短原因：`busy`、`offline`、`not_registered`、`capability`、`workspace`、`resume_failed`、`backoff`、`inflight`、`terminal` | `None` |
| `retry_at` | `Timestamp \| None` | `queued` 且带退避时的下次尝试时间 | `None` |

### 5.29 RoundOutcome

一次 worker 轮次结束的回调参数，是 `on_round_finished` 的入参。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 哪个 worker 的轮次 | 无 |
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

worker 适配器启动 / 恢复 worker 会话后的句柄。lead 不使用 `SessionHandle`；lead 注入走插件连接。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session_id` | `SessionId` | worker runtime 的会话号 | 无 |
| `agent_id` | `AgentId` | 该会话的在册逻辑名 | 无 |
| `runtime` | `RuntimeKind` | 该会话所属的运行时 | 无 |
| `workspace` | `WorkspacePath` | 该会话绑定的 workspace | 无 |

### 5.32 QuestionItem

原生提问中的一个问题项，来自 DSH `user-question/ask` 或 Claude `AskUserQuestion`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `id` | `str` | 运行时给出的问题 id；`ask.answer` 必须按它回填 | 无 |
| `text` | `str` | 问题正文，清洗后 ≤ 2 KiB | 无 |
| `header` | `str \| None` | 短标签；运行时未提供时为 `None` | `None` |
| `options` | `tuple[QuestionOption, ...]` | 可选答案；空表示自由文本 | `()` |
| `multi_select` | `bool` | 是否允许多选 | `False` |
| `detail` | `str \| None` | 运行时附带的说明；≤ 4 KiB | `None` |

### 5.33 QuestionOption

原生提问中的一个可选项。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `label` | `str` | 选项标签；`ask.answer` 的 `selected` 使用它 | 无 |
| `description` | `str \| None` | 选项说明 | `None` |
| `preview` | `str \| None` | 选项预览内容 | `None` |

### 5.34 QuestionAnswer

lead 对原生提问中一项的回答。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `id` | `str` | 对应的 `QuestionItem.id` | 无 |
| `selected` | `tuple[str, ...]` | 选中的选项标签；多选按运行时要求给出多个 | `()` |
| `custom` | `str \| None` | 自由文本补充，≤ 2 KiB | `None` |

### 5.35 LeadHello

lead 注入插件连接 `state/run/lead.sock` 后发来的握手。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `runtime` | `RuntimeKind` | 插件所属的 lead 运行时 | 无 |
| `lead_id` | `str` | 逻辑 lead 身份；必须匹配 hub 配置 | 无 |
| `protocol_version` | `int` | lead 桥接协议版本 | `1` |
| `session_id` | `SessionId \| None` | DSH 插件可报告其目标 lead session；Claude Code 插件可空 | `None` |

### 5.36 LeadInjection

hub 的 lead 注入适配器发给插件的已渲染注入内容。插件不解析正文，只负责写入对应运行时。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `text` | `str` | 已渲染的完整消息；包含原始用户任务与任务结果，不截断 | 无 |
| `meta` | `dict[str, str]` | 供 Claude Code channel 标签与审计使用的标识；键为 `user_task_id`、`task_id`、`kind`、`trigger_seq` | `{}` |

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

`user_task.finish` 的 `outcome` 只接受 `done` / `cancelled`；`user_task.open` 只登记、不触发 lead。`agent.list` 只暴露 `AgentQuery.capability`，其 profiles 来自 hub 配置；`task.assign` 的 `TaskSpec` 必须带 `workspace`；`ask.answer` 对权限用 `decision`，对原生提问用 `answers`。工具参数和返回字段见 [mcp.md](mcp.md)。工具返回不携带未读通知计数：任务终态与待决策由调度核心写入 `lead_triggers`，再由 lead 注入适配器交给对应插件写入 lead session。

### 6.2 调度核心

调度核心负责任务调度、worker 会话生命周期与休眠恢复。点名在册 worker 时先校验 workspace，再占用 / 恢复；点名 worker profile 时先用注册表找同 profile、同 workspace 的空闲 / 休眠 worker，没有才请求 worker 适配器启动新 runtime；恢复失败按失败路径处理。任务完成后等 worker 轮次空闲或宽限到达，再请求适配器结束进程并标记休眠。worker 适配器回调轮次、空闲、丢失与待决策事件；调度核心不直接调用 DSH / Claude SDK，也不拼接运行时配置。

```python
async submit(task: Task, meta: RequestMeta) -> TaskReceipt
async dispatch(task_id: TaskId, meta: RequestMeta) -> DispatchOutcome
def on_round_finished(outcome: RoundOutcome) -> None
def on_worker_idle(agent_id: AgentId, idle_at: Timestamp) -> None
def on_worker_lost(agent_id: AgentId, reason: str, recoverable: bool) -> None
def track_question(ask: PermissionAsk | QuestionAsk, task_id: TaskId,
                   agent_id: AgentId, session_id: SessionId, trace_id: TraceId) -> None
def on_question_timeout(question_id: QuestionId) -> None
async cancel(task_id: TaskId, reason: str, meta: RequestMeta) -> Ack
def release_agent(agent_id: AgentId, meta: RequestMeta | None = None) -> None
```

`track_question` 由 worker 适配器在权限或原生提问升级时调用，调度核心据此写入 `awaiting_decision` 触发；`on_round_finished`、`on_worker_idle`、`on_worker_lost` 与 `on_question_timeout` 是适配器回调。`on_worker_lost` 把会话仍可恢复的 worker 置为 `idle` + `hibernated`，否则 `offline`；若它仍持有活动任务，任务置 `failed` 并写入 lead 触发。`on_worker_idle` 在没有新任务且宽限到达时触发回收（调用 `stop_worker`，成功后 `mark_hibernated`）。`on_question_timeout` 按拒绝处理并请求适配器结束 worker，任务置 `blocked`。调度核心负责按 `lead_triggers` 顺序构造 `LeadNotice` 并调用 lead 注入适配器 `notify_lead`；只有用户任务仍为 `open` 时才投递，用户任务结束后未投递的触发不再投递。调度核心从 hub 配置读取 worker profile，用于校验 profile 目标与能力覆盖。

### 6.3 注册表

```python
register(descriptor: AgentDescriptor, meta: RequestMeta) -> Ack
occupy(agent_id: AgentId, task_id: TaskId, meta: RequestMeta) -> bool  # False 表示已被占用或离线
release(agent_id: AgentId, meta: RequestMeta) -> Ack
mark_hibernated(agent_id: AgentId, meta: RequestMeta) -> Ack
mark_offline(agent_id: AgentId, reason: str, meta: RequestMeta) -> Ack
get(agent_id: AgentId) -> AgentDescriptor | None
page(query: AgentQuery) -> AgentPage
```

读接口 `get` / `page` 不带 `meta`；五个写接口必须带，用于审计串联。lead session 不登记；`register` 只接受 worker descriptor。`mark_hibernated` 在 runtime 进程结束、会话已持久化后调用；`mark_offline` 清除 `current_task`、`session_id` 与 `hibernated`，保留 profile / runtime / workspace。恢复休眠 worker 时先由适配器恢复，再调用 `occupy`。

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

`open_user_task` 保存完整原文；`create_task` 校验用户任务仍为 `open` 并保存 `TaskSpec.workspace`；`finish_user_task` 校验没有 `queued` / `running` / `blocked` 子任务。`append_lead_trigger` 只在用户任务仍为 `open` 时生成；`pending_lead_triggers` 按 `seq` 升序取未投递项；`mark_lead_trigger_delivered` 由调度核心在 lead 注入适配器返回 `accepted` 后调用。账本不实现重启恢复、保留期清理、进度查询、worker 间通信或外部事件；hub 启动时活动任务置失败、休眠覆盖由装配 / 调度核心完成。

### 6.5 worker 运行时适配（DSH / Claude Code）

```python
async open_worker(agent_id: AgentId, profile: ProfileName, workspace: WorkspacePath,
                  meta: RequestMeta) -> SessionHandle
async resume_worker(agent_id: AgentId, session_id: SessionId, profile: ProfileName,
                    workspace: WorkspacePath, meta: RequestMeta) -> SessionHandle
async prompt(handle: SessionHandle, text: str, meta: RequestMeta,
             task_id: TaskId | None = None, timeout_s: int | None = None) -> PromptTicket
async stop_worker(handle: SessionHandle, reason: str, meta: RequestMeta) -> Ack
async resolve(question_id: QuestionId, answer: DecisionAnswer, meta: RequestMeta) -> Ack
def pending(task_id: TaskId | None = None) -> PendingPage
# 回调给调度核心
def on_round_finished(outcome: RoundOutcome) -> None
def on_worker_idle(agent_id: AgentId, idle_at: Timestamp) -> None
def on_worker_lost(agent_id: AgentId, reason: str, recoverable: bool) -> None
def track_question(ask: PermissionAsk | QuestionAsk, task_id: TaskId,
                   agent_id: AgentId, session_id: SessionId, trace_id: TraceId) -> None
def on_question_timeout(question_id: QuestionId) -> None
```

`open_worker` / `resume_worker` 由 DSH worker 适配器与 Claude Code worker 适配器分别实现：DSH 通过 `deepseek-harness-sdk` 为每个 worker 启动一个 runtime 并以 per-launch patch 设置 preset、模型 / 权限与 hub MCP shim；Claude Code 通过 `claude-agent-sdk` 为每个 worker 启动一个子进程，传入按会话的 `mcp_servers`、权限回调、agent 定义与模型选项。两个适配器由装配层注入各自的运行时配置映射，按 `ProfileName` 解析模型、凭据环境变量引用与 SDK 选项；profile 的 `WorkerProfile` 视图只供 `agent.list` 与能力校验。`prompt` 只提交一轮并返回 `PromptTicket`，提交成功不等于轮次完成；`stop_worker` 结束当前 worker 的 runtime 进程，供休眠回收、取消、超时与失败路径调用，会话历史保留；DSH 没有 `cancel` / `close`，因此取消 / 关闭 / 超时都以 `stop_worker` 实现，Claude 适配器可在结束前先调用 SDK 中断。`pending` / `resolve` 与四档规则由两个适配器共享的待决策层提供，`resolve` 把 `DecisionAnswer` 映射为对应运行时的权限或提问答案，`track_question` / `on_question_timeout` 与调度核心对接。`on_round_finished`、`on_worker_idle` 与 `on_worker_lost` 由适配器根据 SDK 回调生成：`on_worker_lost` 报告进程 / 会话丢失及是否仍可恢复；适配器不写任务账本、不选人、不判定任务完成。

低层设计见 [runtime_adapters.md](design/runtime_adapters.md) 与 [process_manager.md](design/process_manager.md)。

### 6.6 lead 注入适配器

```python
# hub 侧
def bind_plugin(hello: LeadHello) -> Ack
async notify_lead(notice: LeadNotice, meta: RequestMeta) -> LeadDelivery
# 本地 IPC：插件 → hub 发送 lead/hello(LeadHello) -> Ack；
# hub → 插件 发送 lead/inject(LeadInjection) -> LeadDelivery
```

hub 在 `state/run/lead.sock` 上监听本地 IPC，只接受与配置的 `lead.runtime`、`lead_id` 匹配的插件连接，且同一时刻只保留一个 lead 连接。`bind_plugin` 校验 `LeadHello` 并绑定该连接；`notify_lead` 把 `LeadNotice` 渲染成 `LeadInjection`（正文包含原始用户任务与任务结果，不截断；`meta` 为 `user_task_id`、`task_id`、`kind`、`trigger_seq`，其中 `trigger_seq` 取自 `LeadNotice.trigger_seq`），经 `lead/inject` 发给插件并等待 `LeadDelivery`。`LeadDelivery.status = accepted` 表示 DSH 插件已把消息排入 lead session 下一轮队列，或 Claude Code channel 插件已把通知写入传输层；`unavailable` 表示插件未连接、握手不匹配或写入失败，调度核心保留触发。调度核心按 `lead_triggers.seq` 顺序串行调用，同一连接同一时刻至多一个在途 `lead/inject`。没有忙碌冲突语义，也不等待模型处理；accepted 后不再重试，插件断连不丢已入队触发。

- **DSH lead 的实现**：装在承载 lead 的 DSH runtime 内，用 DSH 原生 Agent 接口把注入排入目标 lead session 的下一轮队列；配置里有目标 lead session。详细契约见 [DSH lead 插件设计](design/dsh_lead_plugin.md)。
- **Claude Code lead 的实现**：作为 Claude Code 插件里的 MCP server 运行，声明 `claude/channel` capability，收到注入后发 `notifications/claude/channel`；用户在交互式会话中以 `--channels` 启用。详细契约见 [Claude Code channel 插件设计](design/claude_channel_plugin.md)。
- 两个插件都不创建或关闭 lead session、不转发 lead 的权限、不提供 worker 管理或 worker profile；hub 不向 lead 发送 `MCP` 工具请求，注入只走 `lead.sock`。

### 6.7 审计日志

```python
emit(record: AuditRecord) -> None
flush() -> Ack
last_hash() -> Sha256
```

`emit` 入队即返回；通用字段覆盖 `seq`、`prev_hash`、`hash` 与脱敏后的 `args_hash`。审计日志由只读文件消费者追溯；本期不开放 MCP 查询、不提供审计查询 CLI，也不实现轮转、保留期、完整性校验与写盘失败兜底。

### 6.8 装配与 CLI

装配层是进程内组合层，不是独立运行部件：读配置、构造 hub 部件、接线、按顺序启停，并提供命令行入口。它不持有业务状态，不做任务判定。

```python
build(config_path: str) -> Hub
async start(hub: Hub) -> None
async stop(hub: Hub) -> None
def main(argv: list[str]) -> int
```

配置与启动：

- hub 配置给出 lead 运行时与逻辑 `lead_id`、权限规则、worker profile（含运行时类型、能力、工具、权限、模型 / preset / Claude SDK 选项与凭据环境变量引用）、允许的 workspace 根目录、进程上限 / 回收宽限期等参数。密钥值只来自环境或 `.env`。校验失败直接报错退出。
- 装配层构造 DSH / Claude worker 适配器并注入 profile 配置映射；构造 lead 注入适配器并启动 `lead.sock` 服务；构造 MCP 工具面并开始监听 `mcp.sock`。hub 不启动 lead、不创建 lead session、不接管用户界面；lead 的 MCP 配置由用户自己注入，使用 `alpaca_agent_hub mcp --stdio` shim；lead 注入插件由用户 runtime 启动并异步连接。
- MCP 与 lead 插件桥只开本机 Unix socket：`state/run/mcp.sock` 与 `state/run/lead.sock`（目录 0700、socket 0600），不开 TCP 端口。worker session 的 MCP shim 由 worker 适配器在启动 / 恢复 runtime 时注入；连接先发 `hub/hello`（`agent_id` + `role`），lead 必须匹配配置，worker 必须在注册表中。
- 启动顺序：审计 → 任务账本 → 注册表 → worker 适配器与 lead 注入适配器 → 调度核心 → MCP 工具面与 lead 桥接服务；关闭反向。启动恢复由装配层 / 调度核心执行：把上一运行的活动任务置 `failed` 并写 lead 触发、把有会话的 worker 置 `idle` + `hibernated`、保留未投递触发；不自动 resume worker。worker runtime 在 dispatch 或恢复时由 worker 适配器按需启动 / 恢复。装配层把 MCP 的 `wake_task`、worker 适配器的 `on_round_finished` / `on_worker_idle` / `on_worker_lost` / `track_question` / `on_question_timeout` 与 lead 注入适配器的 `notify_lead` 接到对应部件。
- CLI 保留 `run`（启动前台 hub）与 `mcp --stdio`（Agent 接入桥）。lead session 不由 hub 启动，本期不提供用户入口或额外的查询命令。

## 7. 接口总表

| 从 | 到 | 通道 | 接口（请求 → 响应） | 同步性 |
| --- | --- | --- | --- | --- |
| lead session | MCP 工具面 | `mcp --stdio` shim → Unix socket | `agent.list` / `user_task.open` / `task.assign` / `task.status` / `task.list` / `task.wait` / `task.cancel` / `user_task.finish` / `ask.pending` / `ask.answer` | 同步（`task.wait` 长轮询） |
| worker session | MCP 工具面 | `mcp --stdio` shim → Unix socket | `agent.list` / `task.status` / `task.complete` | 同步 |
| lead session / worker session | MCP 传输层 | stdio shim → Unix socket | `hub/hello`（`agent_id` + `role`）→ 绑定身份，随后 `initialize` / `tools/*` | 同步 |
| lead 注入插件 | lead 注入适配器 | `lead.sock` | `lead/hello(LeadHello)` → `Ack` | 同步 |
| lead 注入适配器 | lead 注入插件 | `lead.sock` | `lead/inject(LeadInjection)` → `LeadDelivery` | 同步等待插件回执 |
| MCP 工具面 | 注册表 | 函数调用 | `page(AgentQuery) → AgentPage` | 同步 |
| MCP 工具面 | 任务账本 | 函数调用 | `open_user_task` / `finish_user_task` / `user_task` / `create_task` / `task` / `events` / `result` / `attach_result` / `page` | 同步 |
| MCP 工具面 | 调度核心 | 函数调用 | `submit(Task, meta) → TaskReceipt` / `cancel` / `release_agent` | 异步 / 通知 |
| MCP 工具面 | worker 适配器 | 函数调用 | `pending(TaskId?) → PendingPage` / `resolve(DecisionAnswer) → Ack` | 同步 / 异步 |
| MCP 工具面 | hub 配置 | 函数调用 | `profiles() → tuple[WorkerProfile, ...]` | 同步 |
| 调度核心 | 注册表 | 函数调用 | `get(AgentId) → AgentDescriptor?` / `page(AgentQuery) → AgentPage` / `occupy` / `release` / `mark_hibernated` / `mark_offline` | 同步 |
| 调度核心 | 任务账本 | 函数调用 | `task` / `events` / `transition` / `result` / `append_lead_trigger` / `pending_lead_triggers` / `mark_lead_trigger_delivered` / `user_task` | 同步 |
| 调度核心 | worker 适配器 | 函数调用 | `open_worker` / `resume_worker` / `prompt` / `stop_worker` / `resolve` | 异步（开轮次即返回）/ 提交即返回 |
| 调度核心 | lead 注入适配器 | 函数调用 | `notify_lead(LeadNotice) → LeadDelivery` | 异步等待插件回执 |
| 调度核心 | MCP 工具面 | 回调 | `wake_task(TaskId, TaskView)` | 通知 |
| worker 适配器 | DSH / Claude worker runtime | DSH SDK / Claude Agent SDK | 启动 / 恢复 / 结束进程、prompt、权限 / 提问回调、轮次与空闲事件 | 轮次级异步 |
| worker 适配器 | 调度核心 | 回调 | `on_round_finished` / `on_worker_idle` / `on_worker_lost` / `track_question` / `on_question_timeout` | 通知 |
| lead 注入插件 | lead session | DSH 原生会话接口 / Claude channel | DSH `followup` 注入 / `notifications/claude/channel` | 提交即返回 |
| 装配层 | 全部部件 | 进程内调用 | `build` / `start` / `stop`；注册回调与网关，注入 worker profile 配置、lead 绑定与允许的 workspace 根目录 | 启动 / 关闭 |
| 所有部件 | 审计日志 | 函数调用 | `emit(AuditRecord)` | 入队即返回 |

## 8. 错误码语义

| 错误码 | 触发点 | 调用方该怎么做 |
| --- | --- | --- |
| `invalid_argument` | 参数缺失、字段超长、`deadline` 已过、`outcome` 非法、workspace 不在允许根目录内、原生提问答案缺项或无效 | 修参数重试，不重试同参数 |
| `not_found` | `user_task_id` / `task_id` / `agent_id` / `question_id` 不存在，或任务不属于该 worker | 用 `task.list` / `agent.list` / `ask.pending` 刷新后再试 |
| `conflict` | worker 忙、任务已终态、用户任务仍有活动子任务、问题已答、同一幂等键的参数不同、显式 worker 与 workspace 不匹配 | 换目标 / 先处理活动子任务 / 不重复回答 |
| `unavailable` | worker runtime 启动 / 恢复失败、worker 会话不可用、lead 注入插件未连接或写入失败、hub 正在关闭 | 退避重试；lead 可改派或等环境恢复 |
| `timeout` | 轮次超时；`task.wait` 到点不是错误，由 `TaskWaitResult.timed_out` 表示 | 需要超时错误的上层带 `trace_id` 记录；task.wait 按 timed_out 继续 |
| `denied` | 调用方角色不允许，或权限被规则 / 决策拒绝 | 换方案，不重复请求同一命令 |
| `internal` | 未预期异常 | 带 `trace_id` 报给 lead，写审计 |

## 9. 数据量与配额

| 字段 | 上限 | 超限行为 |
| --- | --- | --- |
| `UserTask.request` | 不设业务上限 | 不摘要、不截断；下层传输 / 存储失败时返回错误，禁止静默裁剪 |
| `TaskSpec.goal` | 8 KiB | `invalid_argument` |
| `TaskSpec.acceptance` | 2 KiB | `invalid_argument` |
| `TaskSpec.workspace` | 4096 B | `invalid_argument` |
| `TaskEvent.cause` | 512 B | `invalid_argument` |
| `TaskResult.summary` | 16 KiB | `invalid_argument` |
| `TaskResult.refs` | 32 项、每项 256 B | `invalid_argument` |
| `DecisionAnswer.text` | 4 KiB | `invalid_argument` |
| `QuestionAsk.questions` | 总 JSON 16 KiB | `invalid_argument` |
| `QuestionItem.text` | 2 KiB | 截断到 2 KiB 并写审计 |
| `QuestionItem.detail` | 4 KiB | 截断到 4 KiB 并写审计 |
| `QuestionAnswer.custom` | 2 KiB | `invalid_argument` |
| `TaskFilter.limit` | 1..200 | 夹到边界 |
| `task.wait.timeout_s` | 1..60 | 夹到边界；只读调用不记录事件 |
| 审计单行 | 8 KiB | 参数超限只留哈希与键名 |

`LeadNotice.request` 直接来自 `UserTask.request`，不截断；`LeadNotice.result` 沿用 `TaskResult` 的字段上限；`LeadInjection.text` 沿用渲染后的完整原文。本期不提供进度、事件、看板或 worker 间消息的配额。

## 10. 用接口重画的流程图

### 10.1 接口视角：谁调用谁、带什么类型

```mermaid
flowchart LR
    U["用户"]
    L["lead session"]
    P["lead 注入插件"]
    W["worker session"]

    subgraph HUB["hub 进程"]
        MCP["MCP 工具面"]
        CORE["调度核心"]
        REG["注册表"]
        WAD["worker 适配器"]
        LIA["lead 注入适配器"]
        LEDGER["任务账本"]
        AUD["审计日志"]
    end

    CFG["hub 配置"]
    DB["SQLite state/hub.db"]
    AF["审计文件 state/audit/"]

    U -->|"对话"| L
    L -->|"回复"| U
    L -->|"工具调用（见 mcp.md）"| MCP
    W -->|"任务工具调用"| MCP
    W -->|"SDK 事件 / 权限 / 提问"| WAD
    WAD -->|"SDK 拉起 / prompt / resume / stop"| W
    MCP -->|"page(AgentQuery)→AgentPage"| REG
    MCP -->|"open_user_task / create_task / finish_user_task / page / result"| LEDGER
    MCP -->|"submit(Task,meta)→TaskReceipt / cancel / release_agent"| CORE
    MCP -->|"pending(TaskId?)→PendingPage / resolve(DecisionAnswer)→Ack"| WAD
    MCP -->|"profiles()→tuple[WorkerProfile, ...]"| CFG
    CORE -->|"get / page / occupy / release / mark_hibernated / mark_offline"| REG
    CORE -->|"task / transition / append_lead_trigger / mark_lead_trigger_delivered"| LEDGER
    CORE -->|"open_worker / resume_worker / prompt / stop_worker / resolve"| WAD
    CORE <-->|"notify_lead(LeadNotice)→LeadDelivery"| LIA
    LIA <-->|"lead/hello(LeadHello) / lead/inject(LeadInjection)→LeadDelivery"| P
    P -->|"注入并触发"| L
    CFG -->|"worker profiles / 允许根目录"| CORE
    CFG -->|"lead 绑定"| LIA
    CORE -->|"wake_task(TaskId,TaskView)"| MCP
    WAD -->|"on_round_finished / on_worker_idle / on_worker_lost / track_question / on_question_timeout"| CORE
    MCP -->|"emit(AuditRecord)"| AUD
    WAD -->|"emit(AuditRecord)"| AUD
    LIA -->|"emit(AuditRecord)"| AUD
    CORE -->|"emit(AuditRecord)"| AUD
    REG -->|"emit(AuditRecord)"| AUD
    LEDGER -->|"emit(AuditRecord)"| AUD
    REG -->|"agents"| DB
    LEDGER -->|"用户任务、任务、结果、lead 触发"| DB
    AUD -->|"追加写入"| AF
```

边上写的是 `方法(请求类型)->响应类型`；完整清单见第 7 节，MCP 工具字段见 [mcp.md](mcp.md)。worker 会话与 lead session 不在同一个运行时；lead session 由用户现有运行时承载，worker runtime 由 hub 的 worker 适配器按 profile 与环境启动 / 恢复。

### 10.2 一次用户任务：从登记到 lead 注入

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant L as lead session
    participant M as MCP 工具面
    participant K as 任务账本
    participant S as 调度核心
    participant R as 注册表
    participant WA as worker 适配器
    participant W as worker session
    participant LI as lead 注入适配器
    participant P as lead 注入插件

    U->>L: 完整用户任务原文
    L->>M: user_task.open(request)
    M->>K: open_user_task(request, meta) -> UserTask
    M-->>L: UserTaskReceipt(user_task_id, open)
    L->>M: task.assign(user_task_id, TaskSpec)
    M->>K: user_task(user_task_id) / create_task(user_task_id, spec, meta) -> Task
    M->>S: submit(task, meta) -> TaskReceipt
    M-->>L: TaskReceipt(task_id, queued)
    S->>K: task(task_id) / events(task_id)
    S->>R: get(worker) / page(AgentQuery(profile, workspace, state=idle)) -> AgentPage
    alt 需要新 worker
        S->>WA: open_worker(agent_id, profile, workspace, meta) -> SessionHandle
        WA->>W: 拉起 SDK runtime，按 profile 配置 MCP / 模型 / 权限
        W-->>WA: SessionHandle
        WA-->>S: SessionHandle
        S->>R: register(descriptor, meta) / occupy(agent_id, task_id, meta)
    else 命中休眠 worker
        S->>WA: resume_worker(agent_id, session_id, profile, workspace, meta) -> SessionHandle
        WA->>W: 重启 runtime 并 resume 同一 session
        W-->>WA: SessionHandle
        WA-->>S: SessionHandle
        S->>R: occupy(agent_id, task_id, meta) -> true
    else 命中在册空闲 worker
        S->>R: occupy(agent_id, task_id, meta) -> true
    end
    S->>K: transition(task_id, running, cause, at, meta, assignee) -> TaskEvent
    S->>WA: prompt(handle, brief, meta, task_id, timeout_s) -> PromptTicket
    WA->>W: SDK session/prompt（入队）
    W->>M: task.complete(TaskResult) -> Ack
    M->>K: attach_result(result, meta, at) -> TaskEvent
    M->>S: release_agent(agent_id, meta)
    S->>K: result(task_id) -> TaskResult?
    S->>K: append_lead_trigger(user_task_id, task_id, TASK_DONE, at, meta) -> LeadTrigger
    S->>LI: notify_lead(LeadNotice, meta) -> LeadDelivery
    LI->>P: lead/inject(LeadInjection)
    P->>L: 原生注入并触发下一轮
    P-->>LI: LeadDelivery(accepted)
    LI-->>S: LeadDelivery(status)
    alt accepted
        S->>K: mark_lead_trigger_delivered(seq, at, meta) -> Ack
    else unavailable
        Note over S: 触发留在 lead_triggers 待重试
    end
    S->>M: wake_task(task_id, TaskView)
    M-->>L: TaskWaitResult（若有等待者）
```

`user_task.open` 只登记，不生成 lead 触发。用户任务完成由 lead 再调用 `user_task.finish`；worker 会话失败、超时、cancelled 与 `blocked` 触发走同一 `LeadTrigger` / `LeadNotice` / `notify_lead` 链路，不另开通知机制。`task.assign` 的 `TaskSpec` 带 `workspace`；恢复失败的 `resume_worker` 错误走任务失败与 lead 触发，不在序列里重复展开。

### 10.3 权限与人工决策：待决策如何触发 lead

```mermaid
sequenceDiagram
    autonumber
    participant W as worker session
    participant WA as worker 适配器
    participant S as 调度核心
    participant K as 任务账本
    participant M as MCP 工具面
    participant L as lead session
    participant LI as lead 注入适配器
    participant P as lead 注入插件
    participant U as 用户
    participant AUD as 审计日志

    W->>WA: SDK 权限请求 / 原生提问事件
    WA->>WA: 归一化为 PermissionAsk / QuestionAsk；DSH 按 callId 补 tool/call 参数
    WA->>WA: 规则判定：规则放行 / 硬性拒绝 / lead 自治
    alt 规则命中
        WA-->>W: 允许 / 拒绝（DSH 映射为 allowed-once / rejected）
        WA->>AUD: emit(AuditRecord)
    else 升级
        WA->>S: track_question(ask, task_id, agent_id, session_id, trace_id) -> None
        S->>K: append_lead_trigger(user_task_id, task_id, AWAITING_DECISION, at, meta) -> LeadTrigger
        S->>LI: notify_lead(LeadNotice, meta) -> LeadDelivery
        LI->>P: lead/inject(LeadInjection)
        P->>L: 注入并触发下一轮
        L->>M: ask.pending(task_id) -> PendingPage
        M->>WA: pending(task_id) -> PendingPage
        M-->>L: PendingPage
        alt lead 自治
            Note over L: lead 决定并给出理由
        else 用户拍板
            L->>U: 转述权限 / 提问与建议
            U-->>L: 允许 / 拒绝或回答
        end
        L->>M: ask.answer(DecisionAnswer)
        M->>WA: resolve(question_id, answer, meta) -> Ack
        WA-->>W: 原生权限 / 提问答案
        WA->>AUD: emit(AuditRecord)
    end
```

DSH 的 `approval/request` 只有工具名与 `callId`，适配器按 `callId` 关联 `session.event` 中的 `tool/call` 补齐参数；Claude Code 的 `can_use_tool` 直接给出工具入参。权限与原生提问共用待决策、`awaiting_decision` 触发与超时；超时按拒绝处理，适配器结束 worker runtime，任务置 `blocked`。`allow_always` 记在该 worker 会话内，后续同类请求由 hub 自动按一次放行处理。

### 10.4 worker 休眠与恢复

```mermaid
sequenceDiagram
    autonumber
    participant L as lead session
    participant M as MCP 工具面
    participant S as 调度核心
    participant R as 注册表
    participant WA as worker 适配器
    participant W as worker session
    participant K as 任务账本
    participant LI as lead 注入适配器
    participant P as lead 注入插件

    W->>M: task.complete(TaskResult) -> Ack
    M->>K: attach_result(result, meta, at) -> TaskEvent
    M->>S: release_agent(agent_id, meta)
    S->>K: append_lead_trigger(...) -> LeadTrigger
    S->>LI: notify_lead(LeadNotice, meta)
    LI->>P: lead/inject(LeadInjection)
    P-->>LI: LeadDelivery(accepted)
    LI-->>S: LeadDelivery
    W-->>WA: SDK 轮次结束、会话空闲
    WA->>S: on_worker_idle(agent_id, idle_at)
    S->>R: get(agent_id) -> AgentDescriptor
    alt 没有新任务且宽限期到达
        S->>WA: stop_worker(handle, "hibernate", meta) -> Ack
        WA->>W: 结束 runtime 进程并等待会话落盘
        W-->>WA: 进程退出
        WA-->>S: Ack
        S->>R: mark_hibernated(agent_id, meta) -> Ack
    else 已被新任务占用
        Note over S: 取消回收，继续使用现有进程
    end
    L->>M: agent.list(capability)
    M->>R: page(AgentQuery) -> AgentPage
    M-->>L: AgentPage（含 idle、hibernated 的 worker）
    L->>M: task.assign(..., worker=agent_id, workspace)
    M->>S: submit(task, meta) -> TaskReceipt
    S->>R: get(agent_id) -> AgentDescriptor
    S->>WA: resume_worker(agent_id, session_id, profile, workspace, meta) -> SessionHandle
    WA->>W: 启动 runtime 并恢复同一会话
    W-->>WA: SessionHandle
    WA-->>S: SessionHandle
    alt resume 成功
        S->>R: occupy(agent_id, task_id, meta)
        S->>WA: prompt(handle, brief, meta, task_id) -> PromptTicket
        WA->>W: SDK session/prompt（入队）
    else resume 失败
        S->>R: mark_offline(agent_id, "resume_failed", meta)
        S->>K: transition(task_id, failed, cause, at, meta, assignee) -> TaskEvent
        S->>K: append_lead_trigger(...) -> LeadTrigger
        S->>LI: notify_lead(LeadNotice, meta)
        LI->>P: lead/inject(LeadInjection)
        P-->>LI: LeadDelivery
        LI-->>S: LeadDelivery
    end
```

## 11. 与 structure.md 的对应

| structure.md 部件 | 本文接口 | 数据结构 |
| --- | --- | --- |
| lead session / lead 注入插件 | 6.1、6.6、6.8、7 | LeadHello / LeadInjection / LeadNotice / LeadDelivery / UserTask / UserTaskReceipt |
| worker 运行时 / worker session | 6.1、6.5、7 | WorkerProfile / SessionHandle / TaskResult / PermissionAsk / QuestionAsk / QuestionItem / QuestionOption / QuestionAnswer |
| MCP 工具面 | 6.1、7 | AgentPage / UserTaskReceipt / TaskReceipt / TaskView / TaskWaitResult / PendingPage |
| 调度核心 | 6.2 | DispatchOutcome / RoundOutcome / LeadTrigger（生成）/ LeadNotice（组装） |
| 注册表 | 6.3 | AgentDescriptor / AgentQuery / AgentPage |
| worker 适配器 | 6.5 | SessionHandle / PromptTicket / PermissionAsk / QuestionAsk / RoundOutcome |
| lead 注入适配器 | 6.6 | LeadNotice / LeadInjection / LeadDelivery |
| 任务账本 | 6.4 | UserTask / TaskSpec / Task / TaskEvent / TaskResult / TaskFilter / LeadTrigger |
| 审计日志 | 6.7 | AuditRecord |
| 装配与 CLI | 6.8 | 配置对象 / worker profile 配置 / lead 绑定 / 允许的 workspace 根目录 |

## 12. 留给 low design 的问题

本 top design 已与 [structure.md](structure.md) 同步；`docs/design/` 下的组件设计（[runtime_adapters.md](design/runtime_adapters.md)、[process_manager.md](design/process_manager.md)、[DSH lead 插件设计](design/dsh_lead_plugin.md)、[Claude Code channel 插件设计](design/claude_channel_plugin.md) 等）已按本文与新口径同步。本期数据、接口与工具契约分别以 [datatype.md](datatype.md)、本文和 [mcp.md](mcp.md) 为准。

仍未决、留给 low design 或后续迭代：

- 各数据类的序列化 / 反序列化放在哪一层：`domain/serde.py` 还是各包内部？
- 两种 worker 适配器的会话存储布局（DSH home / Claude 配置目录）、模型与凭据环境变量注入、进程上限、回收宽限期、启动 / 恢复 / 结束超时与孤儿进程清理。
- worker profile 配置修改后，休眠会话恢复时使用旧配置快照还是最新 profile；DSH preset 定义或运行时版本变化时的兼容处理。
- DSH `approval/request` 与 `session.event` 中 `tool/call` 的到达顺序、`callId` 缺失、参数截断与多事件并发。
- lead 插件桥接协议的具体帧格式、`lead/hello` 的认证与重试退避、唯一 lead 连接与插件版本协商。
- Claude Code channels 研究预览的版本变化、channel 注册状态不可探测时的运行提示，以及开发 flag / allowlist 的部署方式。
- 原生提问逐项答案的校验（多选、选项标签、自由文本）、DSH `user-question/ask` 与 Claude `AskUserQuestion` 的字段映射，以及超时取消 / 拒绝的表现。
- MCP `tools/list` 的 schema 生成、stdio shim 的背压、断线重连与多连接上限。
- worker 休眠回收的定时与并发控制、恢复失败与 `blocked` 任务占用的交互、hub 重启时旧 `queued` 任务的后续处理。
- 用户任务原文不截断时，传输与 SQLite 层的错误如何映射为 `invalid_argument` / `unavailable`，不能静默裁剪。
- 审计日志的只读查看方式（直接读 JSON Lines 还是后续 CLI）、过滤、校验与保留期；这些不影响本期运行。

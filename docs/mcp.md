# MCP 工具接口

> 范围：本期 hub 通过 MCP 暴露的 11 个工具。每个工具列出能力、输入参数、返回参数与错误处理；`event.*`、`task.progress`、worker 间通信工具不在本期。
> 口径以 [structure.md](structure.md) 和 [datatype.md](datatype.md) 为准；领域类型沿用 [top_design.md](top_design.md) 与 [datatype.md](datatype.md)，任务与用户任务的字段以 datatype 为准。
> 用户面对的接口仍是外部 lead session，MCP 不提供用户入口。lead 先用 `user_task.open` 保存用户原始任务，再通过 `task.assign` 拆子任务；worker 的终态与待决策由 hub 经 ACP `session/prompt` 注入 lead session，不依赖 MCP 工具返回的未读计数。
> worker 是同一 runtime 宿主中的 session，不是 hub 启动的进程；worker profile 由 runtime 宿主预定义，hub 只读取、展示和传递。lead 点名 profile 时，hub 复用同 profile 的空闲 worker session，没有才请求 runtime 宿主创建；不传 `command` / `args` / `cwd` / `env`。

## 通用约定

- MCP 方法只使用 `initialize`、`tools/list`、`tools/call`、`notifications/cancelled`。
- hub 在 `state/run/mcp.sock` 监听本机 Unix 域套接字，不开 TCP 端口。lead session 在 hub 外，经自己的 `alpaca_agent_hub mcp --stdio` 配置接入；worker session 由 hub 按 profile 请求 runtime 宿主创建或复用，在宿主 `session/new` 时注入同一 shim。
- 连接先发 `hub/hello`（`agent_id` + `role`）绑定身份；工具参数里的 `actor` / `role` 不作为身份来源。
- 所有 `tools/call` 可另带请求元信息 `client_request_id`（幂等键）与 `trace_id`。
- 成功返回 `ok = true`；失败返回 `ok = false` 与 `error`（`ErrorEnvelope`）。受理类工具没有业务 `data`。
- 所有工具都可能返回 `internal`，遇到时带上 `trace_id` 报给 lead 并查审计，下面不重复列出。
- 工具返回不携带未读计数。worker 进入终态或出现待决策时，hub 写 `lead_triggers`，再由 ACP 客户端向宿主提供的已有 lead session 发 `session/prompt`；这条触发链路不是 MCP 工具。`task.wait` 仍保留为同一 turn 内等待结果、或重读终态任务结果的同步工具。

### 协议方法

| 方法 | 用途 |
| --- | --- |
| `initialize` | 握手，协商协议版本与能力 |
| `tools/list` | 返回本期 11 个工具及各自 schema |
| `tools/call` | 调用一个工具；请求可用 `client_request_id` 幂等 |
| `notifications/cancelled` | 取消一个仍挂起的工具请求 |

## 工具清单

| 工具 | 调用方 | 能力 |
| --- | --- | --- |
| `agent.list` | lead / worker | 查看在册 worker session 与 runtime 宿主 worker profile，供 lead 选人、worker 协调查看 |
| `user_task.open` | lead | 保存一次完整用户任务，返回 `user_task_id`；不触发 lead |
| `task.assign` | lead | 在指定用户任务下点名 worker session / runtime 宿主 worker profile 建子任务并入队 |
| `task.status` | lead / worker | 查询任务当前状态、占用者与最近状态变化 |
| `task.list` | lead | 按状态、worker、用户任务盘点任务 |
| `task.complete` | worker | 交付任务结果并释放占用，进入 `done` |
| `task.cancel` | lead | 取消任务并释放占用 |
| `task.wait` | lead | 同步等待任务终态，或读取终态结果 |
| `user_task.finish` | lead | 以 `done` / `cancelled` 结束用户任务 |
| `ask.pending` | lead | 查看等待回答的权限与 elicitation 请求 |
| `ask.answer` | lead | 回答一条待决策并写回发起请求的 worker |

## 1. `agent.list`

**能力**：lead 或 worker 列出在册 worker session 的能力、忙闲与当前任务，以及 runtime 宿主提供的 worker profile；lead 用来选人，worker 用来协调查看。

**输入参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `capability` | `Capability \| None` | 只返回具备该能力标签的 worker session；profile 目录不按此过滤 | `None` |

**返回参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 调用是否成功 | 无 |
| `data.agents` | `tuple[AgentDescriptor, ...]` | 在册 worker session 快照，含能力、profile、忙闲、当前任务与会话号 | `()` |
| `data.profiles` | `tuple[WorkerProfile, ...]` | runtime 宿主提供的 worker profile；hub 只读取与传递 | `()` |
| `error` | `ErrorEnvelope \| None` | 失败原因 | `None` |

**错误处理**

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `invalid_argument` | `capability` 不是字符串 | 修正参数后重试 |

## 2. `user_task.open`

**能力**：lead 把用户任务的完整原文保存到 hub，建立 `open` 状态的用户任务并返回 `user_task_id`。原文不摘要、不截断；后续每个 `task.assign` 都必须归属这个 `user_task_id`。登记本身不触发 lead。

**输入参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `request` | `str` | 用户任务完整原文；不摘要、不截断 | 无 |

**返回参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 调用是否成功 | 无 |
| `data.user_task_id` | `UserTaskId` | 新用户任务编号 | 无 |
| `data.state` | `UserTaskState` | 当前状态，通常为 `open` | 无 |
| `error` | `ErrorEnvelope \| None` | 失败原因 | `None` |

**错误处理**

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `invalid_argument` | `request` 缺失、不是字符串或为空 | 补齐完整用户任务后重试 |
| `denied` | worker 调用 | 由 lead 登记 |
| `unavailable` | 任务账本不可用 | 退避重试 |

## 3. `task.assign`

**能力**：lead 点名一个在册 worker session 或 runtime 宿主 worker profile，在指定用户任务下建子任务并入队，立即返回任务号与 `queued`；派发异步进行。点名 profile 时，hub 先复用同 profile 的空闲 worker session，没有才请求 runtime 宿主创建。目标不在册、profile 无法创建或正忙不在这里同步报错，由调度核心按退避重试，重试耗尽或不可重试时才通知 lead。

**输入参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `user_task_id` | `UserTaskId` | 子任务所属用户任务 | 无 |
| `goal` | `str` | 任务目标，UTF-8 不超过 8 KiB | 无 |
| `acceptance` | `str` | 验收标准，UTF-8 不超过 2 KiB | 无 |
| `deadline` | `Timestamp` | 截止时间，必须晚于当前时间 | 无 |
| `worker` | `str` | lead 点名的在册 worker session 名或 runtime 宿主 worker profile 名 | 无 |
| `capabilities` | `tuple[Capability, ...]` | 要求的能力标签，供调度校验覆盖 | `()` |

**返回参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 调用是否成功 | 无 |
| `data.task_id` | `TaskId` | 任务编号 | 无 |
| `data.state` | `TaskState` | 受理后的状态，通常为 `queued` | 无 |
| `data.accepted` | `bool` | 是否受理 | 无 |
| `data.error` | `ErrorEnvelope \| None` | 不受理的原因 | `None` |
| `error` | `ErrorEnvelope \| None` | 失败原因 | `None` |

**错误处理**

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `invalid_argument` | 缺参、字段超长、`deadline` 已过、`user_task_id` 不是正整数 | 修正参数后重试 |
| `not_found` | `user_task_id` 对应的用户任务不存在 | 先 `user_task.open`，或使用正确编号 |
| `conflict` | 用户任务已 `done` / `cancelled`，或同一 `client_request_id` 的重试参数不同 | 换用户任务 / 请求键，或按首次结果处理 |
| `unavailable` | 账本或调度核心不可用 | 退避重试 |
| `denied` | worker 调用 | 交给 lead |

## 4. `task.status`

**能力**：lead 或 worker 查任务当前状态、占用者、所属用户任务与最近若干次状态变化；worker 只能查自己持有的任务。

**输入参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要查的任务 | 无 |

**返回参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 调用是否成功 | 无 |
| `data.task` | `Task` | 任务当前快照；含 `user_task_id` 与当前占用者 | 无 |
| `data.last_events` | `tuple[TaskEvent, ...]` | 最近的状态变化 | `()` |
| `error` | `ErrorEnvelope \| None` | 失败原因 | `None` |

**错误处理**

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `not_found` | 任务不存在，或任务不属于该 worker | 用 `task.list` 或 `agent.list` 刷新后再试 |
| `invalid_argument` | `task_id` 不是正整数 | 修正参数后重试 |

## 5. `task.list`

**能力**：lead 按状态、worker 或用户任务盘点任务队列与在飞任务。

**输入参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `state` | `TaskState \| None` | 只看某个状态 | `None` |
| `worker` | `AgentId \| None` | 只看某个 worker 的任务 | `None` |
| `user_task_id` | `UserTaskId \| None` | 只看某个用户任务下的子任务 | `None` |
| `limit` | `int` | 每页条数，1..200 | `50` |
| `cursor` | `str \| None` | 上一页返回的 `next_cursor`，首页为 `None` | `None` |

**返回参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 调用是否成功 | 无 |
| `data.tasks` | `tuple[Task, ...]` | 任务列表 | `()` |
| `data.next_cursor` | `str \| None` | 下一页游标，没有更多时为 `None` | `None` |
| `error` | `ErrorEnvelope \| None` | 失败原因 | `None` |

**错误处理**

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `invalid_argument` | 状态值非法、`limit` 越界、`user_task_id` 非法 | 修正参数后重试 |
| `denied` | worker 调用 | 交给 lead |

## 6. `task.complete`

**能力**：worker 交付结果与证据，把任务置为 `done` 并释放占用；这是 worker 子任务完成的唯一入口，轮次结束不触发。任务进入终态后，只要用户任务未结束，hub 会写入 lead 触发，由 ACP 客户端注入外部 lead session，不通过本工具的返回值或未读字段通知。

**输入参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要交付的任务 | 无 |
| `summary` | `str` | 结果摘要，UTF-8 不超过 16 KiB | 无 |
| `refs` | `tuple[str, ...]` | 证据：提交、文件、产物路径，最多 32 项、每项 256 B | `()` |
| `usage` | `dict[str, int] \| None` | token 或调用次数等用量 | `None` |

**返回参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 是否交付成功 | 无 |
| `error` | `ErrorEnvelope \| None` | 失败原因 | `None` |

**错误处理**

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `not_found` | 任务不存在 | 检查 `task_id` |
| `conflict` | 任务不是 `running`（同一 worker 对已完成任务的重复提交按幂等成功处理），或当前不由该 worker 持有 | 不重试；确认任务归属 |
| `invalid_argument` | `summary` 或 `refs` 超限 | 截短后重试 |
| `denied` | lead 调用 | 由 worker 交付结果 |

## 7. `task.cancel`

**能力**：lead 撤回任务，取消当前轮次并把任务置为 `cancelled`，同时释放 worker；只取消，不支持暂停后续跑。任务进入终态后按 lead 触发链路通知外部 lead session。

**输入参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要取消的任务 | 无 |
| `reason` | `str` | 取消原因，不超过 512 B，写审计 | 无 |

**返回参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 是否取消成功 | 无 |
| `error` | `ErrorEnvelope \| None` | 失败原因 | `None` |

**错误处理**

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `not_found` | 任务不存在 | 检查 `task_id` |
| `conflict` | 任务已终态 | 刷新任务状态，不重复取消 |
| `invalid_argument` | `reason` 超长 | 截短后重试 |
| `denied` | worker 调用 | 交给 lead |

## 8. `task.wait`

**能力**：lead 在同一个 turn 内等任务到终态；已终态立即返回，未终态最多等待 60 秒，到点返回当前快照。它也能重读已终态任务的结果，但不代替 lead 触发队列，也不消费终态注入。

**输入参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要等的任务 | 无 |
| `timeout_s` | `int` | 等待秒数，1..60，越界夹到边界 | `30` |

**返回参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 调用是否成功 | 无 |
| `data.task` | `TaskView` | 当前任务快照与最近状态变化 | 无 |
| `data.result` | `TaskResult \| None` | 任务为 `done` 时的结果，其余状态为 `None` | `None` |
| `data.timed_out` | `bool` | 是否到点返回，终态返回为 `False` | `False` |
| `error` | `ErrorEnvelope \| None` | 失败原因 | `None` |

**错误处理**

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `not_found` | 任务不存在 | 检查 `task_id` |
| `invalid_argument` | `task_id` 不是正整数 | 修正参数后重试 |
| `conflict` | 同一任务已有等待者 | 等上一次等待结束或取消后再等 |
| `denied` | worker 调用 | 交给 lead |
| `unavailable` | 账本不可用或 hub 正在关闭 | 稍后重试 |

## 9. `user_task.finish`

**能力**：lead 用一个终态结束用户任务：`done` 表示已验收，`cancelled` 表示放弃。用户任务下仍有 `queued` / `running` / `blocked` 子任务时不能结束；成功后不再允许新的 `task.assign`，该用户任务尚未投递的 lead 触发不再投递。

**输入参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `user_task_id` | `UserTaskId` | 要结束的用户任务 | 无 |
| `outcome` | `str` | `done` 或 `cancelled` | 无 |

**返回参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 是否结束成功 | 无 |
| `error` | `ErrorEnvelope \| None` | 失败原因 | `None` |

**错误处理**

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `not_found` | 用户任务不存在 | 检查 `user_task_id` |
| `conflict` | 仍有活动子任务；或用户任务已以另一个 outcome 结束 | 先处理或取消活动子任务；同一 outcome 的重复提交按幂等成功处理 |
| `invalid_argument` | `outcome` 不是 `done` / `cancelled`，或 `user_task_id` 非法 | 修正参数后重试 |
| `denied` | worker 调用 | 交给 lead |

## 10. `ask.pending`

**能力**：lead 列出等待回答的权限请求与信息索取，含类型、来源 worker、任务、详情与剩余时间。

**输入参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId \| None` | 只看某个任务的待决策 | `None` |

**返回参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 调用是否成功 | 无 |
| `data.questions` | `tuple[PendingQuestion, ...]` | 待决策清单，每条含类型、详情与剩余秒数 | `()` |
| `error` | `ErrorEnvelope \| None` | 失败原因 | `None` |

**错误处理**

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `invalid_argument` | `task_id` 不是正整数 | 修正参数后重试 |
| `denied` | worker 调用 | 交给 lead |

## 11. `ask.answer`

**能力**：lead 回答一条待决策，把结果回填给发起请求的 worker；lead 自治答复时在 `text` 中留理由，`source` 供审计区分 lead 自治与用户拍板。

**输入参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 要回答的问题 | 无 |
| `decision` | `PermissionDecision` | `allow_once` 本次放行、`allow_always` 本会话放行或 `reject` | 无 |
| `text` | `str` | 权限请求时是理由；elicitation 时是答案正文，不超过 4 KiB | 无 |
| `source` | `DecisionSource` | 决策来源，只接受 `lead` 或 `user` | 无 |

**返回参数**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 是否回答成功 | 无 |
| `error` | `ErrorEnvelope \| None` | 失败原因 | `None` |

**错误处理**

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `not_found` | 问题不存在 | 用 `ask.pending` 刷新 |
| `conflict` | 问题已答或已超时 | 刷新待决策列表，不重复回答 |
| `invalid_argument` | `decision` 不在允许选项内、`text` 超长、`source` 不是 `lead` / `user` | 修正参数后重试 |
| `denied` | worker 调用 | 交给 lead |

## 本期限制

- 不提供 `peer.*`；worker 之间不通过 hub 互相发消息，worker 间通信由其他信息模块处理。
- 不提供 `event.*` 与 `task.progress`；外部事件、进度见 [proposal.md](proposal.md)。
- 不提供用户入口。用户直接在外部 lead session 中对话；`user_task.open` 由 lead 调用，用于把原始任务保存到 hub。
- 不提供 `unread_*` 计数。worker 终态与待决策由 hub 写 `lead_triggers`，再经 ACP `session/prompt` 注入 lead session 并触发下一轮。

# 数据结构设计：用户任务、任务账本与注册表

> 范围：任务账本（含用户任务与 lead 触发）与注册表的**持久化数据结构**，只列当前方案需要的 SQLite 表、字段、索引与约束。运行期临时对象（事务句柄、查询游标、在途注入等）不在这里展开，由实现按组件设计自行组织。
> 上游依据：[structure.md](structure.md)、[top_design.md](top_design.md)、[任务账本设计](design/task_ledger.md)、[注册表设计](design/registry.md)。本文按「奥卡姆剃刀」收敛：能直接查已有表的，不另建表；能从配置装载的，不落库；能从其他字段派生的，不再存一份。与旧口径的差异与同步状态见第 6 节。

## 1. 设计约束

| 编号 | 设计约束 |
| --- | --- |
| D1 | 任务账本和注册表共用 `state/hub.db` 一套 SQLite 文件，使用同一套打开、校验与迁移流程，不新建第二个数据库。 |
| D2 | 只持久化会变化的状态。worker profile 由 hub 配置定义（含运行时类型、能力、工具、权限、模型 / preset / Claude SDK 选项与凭据环境变量引用），hub 只按 profile 启动或恢复 worker，不把 profile 写入 SQLite，也不另建 `profiles` / `templates` 表；hub 配置另外保留 lead 绑定、权限规则与允许的 workspace 根目录。 |
| D3 | 注册表只有 `agents` 一张表，且只登记 worker session。不建 `task_owners` 反向表；用 `agents.current_task` 的部分唯一索引保证「一个任务至多一个持有者」。lead session 由用户现有的运行时承载，不在这里登记。 |
| D4 | 结果是一任务一份、只在 `done` 时可空，因此并入 `tasks` 的 `result_*` 列，不建 `task_results` 表。 |
| D5 | 每张需要单调序号的表用自己的自增列，不建全库 `seq_counter`。`seq` 只在本表内比较。 |
| D6 | `agents` 表保存当前 worker session 的持久快照，包括可恢复的休眠会话。hub 启动时不把有 `session_id` 的行清空，而是置为 `idle` + `hibernated=true`；上一运行的 `running` / `blocked` 任务置 `failed` 并写 lead 触发，`queued` 任务不自动派发；不自动恢复或重新附加运行时进程。运行期记录不删除。 |
| D7 | 不建 `worker_status` 之类的派生表或视图；外部只读查看器只读 `agents`，需要任务详情时按 `current_task` 关联 `tasks`。 |
| D8 | 本期只做用户任务、worker 子任务状态与结果、lead 触发与 worker session 当前状态。worker 间通信整体移交其他信息模块：不建相关消息表，不保留相关工具；外部事件输入与进度拉取先不做：不建 `external_events`、`agent_event_cursors`、`progress_events`，`event.*` 与 `task.progress` 一并推迟。 |
| D9 | 任务与 worker 会话都绑定 `workspace`（绝对路径）；worker 会话同时记录 `runtime` 与休眠状态。workspace 的允许根目录只来自 hub 配置，不落表；换 workspace 必须新建 worker，不靠改已有行实现。 |

### 1.1 本次取舍

| 项 | 功能 | 必要性判断 | 结论 |
| --- | --- | --- | --- |
| `tasks.workspace` 与 `agents.workspace` | 记录任务与 worker 会话绑定的工作目录 | 任务只能派给同 workspace 的 worker；休眠会话要按原 workspace 恢复；没有它无法执行「会话绑定 workspace」与允许根目录校验 | 保留，二者都非空 |
| `agents.runtime` | 记录 worker 属于 DSH 还是 Claude Code | hub 重启后需要知道用哪个 worker 适配器恢复休眠会话；不能只从可变的 profile 配置推断 | 保留 |
| `agents.hibernated` | 表示 runtime 进程已经结束、会话仍可恢复 | 休眠 worker 在 `agent.list` 中显示为空闲可恢复；调度核心需要区分“空闲但进程在跑”与“空闲且已休眠” | 保留 |
| `tasks.deadline` | 任务级截止时间；`task.assign` 校验它晚于当前时间，调度排队按它排序，到期由调度核心取消并把任务置为 `failed` | 没有其它字段能表达任务级时限；没有它，排队与执行只能依赖固定超时，lead 也无法表达紧急程度。字段本身很轻，保留 | 保留 |
| `tasks.refs` | 建任务时记录血缘或意图，例如指回旧任务、提交或文件 | 当前 `task.assign` 并不接收它，MCP 工具面建任务时传空；任务状态、调度与结果都不读它。需要说明来源时可以写进 `goal`，追溯可以看审计日志 | 删除；结果证据仍由 `tasks.result_refs` 保留 |
| `progress_events` | 保存 SDK 的流式进度摘要，供 `task.progress` 按游标拉取与看板时间线展示 | 它只服务进度展示，不参与任务状态、结果与 worker 状态；进度是可丢的观察数据，重启后也没有恢复价值。整个表连同进度缓冲、`task.progress` 一起移出本期 | 本期不建 |
| `external_events` / `agent_event_cursors` | 外部事件入口的落库与每个 Agent 的未读游标 | 本期明确不做外部事件输入，这两张表没有写入来源 | 本期不建，连同 `event.*` 与事件入口 |
| worker 间通信 | worker 之间的消息、收件箱与回复 | 不属于本项目范围；worker 间通信交给其他信息模块，本项目只保留 hub 对 lead session 的状态变化注入 | 删除，不建消息表、不保留相关工具 |
| `user_tasks` | 保存每次用户任务的完整原文与状态 | lead 每次评审都要对照原始任务，原文不能只依赖某个 Agent 的会话上下文；lead 在用户自己的 session 里，通过 `user_task.open` 把完整原文交给 hub | 新增根表 |
| `lead_triggers` | hub 把 worker 终态和待决策交给 lead 注入插件的触发队列 | lead session 在 hub 外，需要可排队、可注入的唤醒；只存 user_task_id、task_id、kind、时间与投递状态，不重复存任务正文 | 新增触发队列表 |
| worker profile | hub 配置定义的 worker 画像 | hub 按 profile 启动 / 恢复 worker，profile 不变化于运行期，也不参与 SQLite 查询 | 不建表；由 hub 配置装载 |

## 2. 通用约定

### 2.1 字段与类型

- 表名、字段名用小写 `snake_case`；代码侧类型用 `top_design.md` 的标量类型与枚举。
- 时间一律为 ISO 8601 UTC 毫秒字符串（如 `2026-12-12T10:21:33.512Z`），代码侧类型为 `Timestamp`。
- 枚举按小写字符串存（`queued`、`idle`、`open` 等），不存 Python 枚举名。
- 数组与对象用 JSON 文本存；写入前规范化为键排序、无多余空格、`ensure_ascii=False` 的形式。元组与数组互转。
- 字段表四列的含义：字段名、代码侧类型（括号内为 SQLite 存储形态）、用途与约束、默认值。默认值「无」表示必填，`None` 表示可空。
- SQLite 的 `NULL` 对应代码侧 `None`；时间与配额按 UTF-8 字节数校验，用户任务原文不截断。

### 2.2 标量类型

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `UserTaskId` | `int` | 用户任务编号，由 `user_tasks.user_task_id` 自增分配 | 无 |
| `TaskId` | `int` | 任务编号，由 `tasks.task_id` 自增分配 | 无 |
| `AgentId` | `str` | 在册 worker 的逻辑名，如 `worker-A`；hub 分配，区分大小写 | 无 |
| `ProfileName` | `str` | hub 配置中的 worker profile 名，如 `claude-worker` | 无 |
| `SessionId` | `str` | 对应 worker runtime 的会话号（DSH 或 Claude Code 的 session id） | 无 |
| `WorkspacePath` | `str` | worker 任务与会话绑定的绝对路径 | 无 |
| `Seq` | `int` | **本表内**单调递增的序号 | 无 |
| `Timestamp` | `str` | ISO 8601 UTC 毫秒时间字符串 | 无 |
| `Capability` | `str` | 能力标签，如 `python`、`docs` | 无 |

### 2.3 枚举

#### 2.3.1 TaskState

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `QUEUED` | `str` | 已入队，尚未派发 | `"queued"` |
| `RUNNING` | `str` | 已派给 worker，轮次进行中 | `"running"` |
| `BLOCKED` | `str` | 等人决策或补信息，暂停推进 | `"blocked"` |
| `DONE` | `str` | 已交结果并被接收 | `"done"` |
| `FAILED` | `str` | 执行失败、无法恢复或重试耗尽 | `"failed"` |
| `CANCELLED` | `str` | lead 撤回或改派 | `"cancelled"` |

#### 2.3.2 AgentState

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `IDLE` | `str` | 空闲，可接活（进程在跑或处于休眠；由 `hibernated` 区分） | `"idle"` |
| `BUSY` | `str` | 正持有一个活动任务；会话可能因 `blocked` 而休眠 | `"busy"` |
| `OFFLINE` | `str` | 会话不存在、已丢失或恢复失败，不可派活 | `"offline"` |

#### 2.3.3 UserTaskState

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `OPEN` | `str` | 进行中，等待 lead 拆分或评审 | `"open"` |
| `DONE` | `str` | lead 判定整个用户任务完成 | `"done"` |
| `CANCELLED` | `str` | lead 取消用户任务 | `"cancelled"` |

#### 2.3.4 RuntimeKind

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `DSH` | `str` | DSH 运行时 | `"dsh"` |
| `CLAUDE` | `str` | Claude Code 运行时 | `"claude"` |

## 3. 表清单

| 表 | 主键 | 用途 | 主要写入方 |
| --- | --- | --- | --- |
| `user_tasks` | `user_task_id` | 每次用户任务的完整原文与状态 | MCP 工具面（lead 调用 `user_task.open` / `user_task.finish`） |
| `tasks` | `task_id` | worker 子任务当前状态、任务描述、workspace 与结果 | 调度核心、MCP 工具面 |
| `task_events` | `seq` | 子任务状态迁移历史，只追加 | 账本写接口 |
| `lead_triggers` | `seq` | hub 给 lead session 的状态变化触发队列 | 调度核心（worker 终态、待决策） |
| `agents` | `agent_id` | 当前 worker 会话身份、profile、运行时、workspace、会话号、能力、忙闲、休眠与占用 | 调度核心、worker 适配器回调 |

任务账本的负责人仍然是任务账本模块，注册表的负责人仍然是注册表模块；两者共用 SQLite 文件和 schema 版本，建表、打开校验与迁移走同一套流程。写侧共用同一写连接或同一把写锁，避免两个独立 writer 互相竞争。读侧（外部只读客户端、CLI）只开只读连接，不写表。

## 4. 表定义

### 4.1 `user_tasks`

用户任务的根记录，一行一个；保存完整原文，供 lead 每次判断时重新对照。由 lead session 通过 `user_task.open` 写入，hub 不读取用户与 lead 的对话。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `user_task_id` | `UserTaskId`（`INTEGER`） | 主键、自增；用户任务号 | 无 |
| `request` | `str`（`TEXT`） | 用户任务的完整原文；不摘要、不截断 | 无 |
| `state` | `UserTaskState`（`TEXT`） | `open` / `done` / `cancelled` | `"open"` |
| `created_at` | `Timestamp`（`TEXT`） | 创建时间 | 无 |
| `updated_at` | `Timestamp`（`TEXT`） | 最近一次状态变化时间 | 无 |

约束：

- `state` 只允许三态；用户任务结束时由 lead 的 `user_task.finish` 写入终态，hub 不自动完成。
- 用户任务的每个子任务通过 `tasks.user_task_id` 归属；用户任务结束后不再接受新子任务。
- 原文完整保存；`user_task.open` 不做摘要或截断。
- 用户任务登记本身不生成 lead 触发；只有 worker 子任务终态或待决策才生成。

### 4.2 `tasks`

worker 子任务，一行一个；保存当前状态、任务描述、workspace 与结果。结果是一任务一份，所以直接放本表；只有 `done` 时 `result_*` 非空。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId`（`INTEGER`） | 主键、自增；任务号 | 无 |
| `user_task_id` | `UserTaskId`（`INTEGER`） | 非空，外键 `user_tasks(user_task_id)`；所属用户任务 | 无 |
| `goal` | `str`（`TEXT`） | 任务目标；UTF-8 ≤ 8 KiB | 无 |
| `acceptance` | `str`（`TEXT`） | 验收标准；UTF-8 ≤ 2 KiB | 无 |
| `deadline` | `Timestamp`（`TEXT`） | 截止时间；晚于创建时间 | 无 |
| `workspace` | `WorkspacePath`（`TEXT`） | lead 传入并经 hub 校验的绝对工作目录；子任务只能派给同一 workspace 的 worker | 无 |
| `worker` | `str`（`TEXT`） | lead 点名的在册 worker 名或 hub 配置的 worker profile 名，保留原样 | 无 |
| `capabilities` | `tuple[Capability, ...]`（`TEXT`，JSON 数组） | 任务要求的能力标签 | `()` |
| `state` | `TaskState`（`TEXT`） | 六态之一 | 无 |
| `assignee` | `AgentId \| None`（`TEXT`） | 当前持有者；`running` / `blocked` 时必填 | `None` |
| `attempts` | `int`（`INTEGER`） | 进入 `running` 的次数；≥ 0 | `0` |
| `result_summary` | `str \| None`（`TEXT`） | `done` 时的结果摘要；≤ 16 KiB；其余状态为 `None` | `None` |
| `result_refs` | `tuple[str, ...] \| None`（`TEXT`，JSON 数组） | `done` 时的交付证据；≤ 32 项、每项 256 B | `None` |
| `result_usage` | `dict[str, int] \| None`（`TEXT`，JSON 对象） | `done` 时的 token 或调用次数等用量 | `None` |
| `created_at` | `Timestamp`（`TEXT`） | 创建时间 | 无 |
| `updated_at` | `Timestamp`（`TEXT`） | 最近一次状态或结果变化的时间，也是任务完成时间 | 无 |

表级约束：

- `state` 只允许六态；`state IN ('running', 'blocked')` 时 `assignee` 必须非空；`attempts >= 0`；`workspace` 非空。
- `state = 'done'` 时 `result_summary` 必须非空；其余状态三个 `result_*` 必须为 `NULL`。这样不会出现「已完成但没有结果」或「未完成却有半份结果」。`done` 且没有证据时 `result_refs` 写空数组，`result_usage` 仍可为 `NULL`。
- `assignee` 上的部分唯一索引只覆盖 `running` / `blocked`，保证一个 Agent 同时最多持有一个活动任务。
- `workspace` 在 `task.assign` 时校验是否位于 hub 配置的允许根目录内；表本身不存根目录。worker session 的 `workspace` 与任务的 `workspace` 必须一致才能派发。
- `task()` 读取后把 `goal`、`acceptance`、`deadline`、`workspace`、`worker`、`capabilities` 组装成 `TaskSpec`，其余字段（含 `user_task_id`）组装成 `Task`；`result()` 读取三个 `result_*` 列组装成 `TaskResult`。任务血缘字段已不在表里。

### 4.3 `task_events`

状态迁移历史，只追加；新建任务也写一条 `from_state = NULL → queued`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `seq` | `Seq`（`INTEGER`） | 主键、自增；本表内递增 | 无 |
| `task_id` | `TaskId`（`INTEGER`） | 非空，外键 `tasks(task_id)`；所属任务 | 无 |
| `from_state` | `TaskState \| None`（`TEXT`） | 变化前状态；新建时为 `None` | `None` |
| `to_state` | `TaskState`（`TEXT`） | 变化后状态；CHECK 六态 | 无 |
| `cause` | `str`（`TEXT`） | 一句话原因；≤ 512 B | 无 |
| `at` | `Timestamp`（`TEXT`） | 发生时间 | 无 |

`task_events` 的 `seq` 只在本表递增；它和 `lead_triggers` 的 `seq` 不共享序列，也不需要跨表比较。

### 4.4 `lead_triggers`

hub 给 lead session 的状态变化触发队列，一行一次待注入的唤醒；只记引用、类型和投递状态，不重复存原文或结果。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `seq` | `Seq`（`INTEGER`） | 主键、自增；本表内递增，投递顺序 | 无 |
| `user_task_id` | `UserTaskId`（`INTEGER`） | 非空，外键 `user_tasks(user_task_id)`；触发所属用户任务 | 无 |
| `task_id` | `TaskId`（`INTEGER`） | 非空，外键 `tasks(task_id)`；触发所属 worker 子任务 | 无 |
| `kind` | `str`（`TEXT`） | `task_done` / `task_failed` / `task_cancelled` / `awaiting_decision` | 无 |
| `at` | `Timestamp`（`TEXT`） | 生成时间 | 无 |
| `delivered_at` | `Timestamp \| None`（`TEXT`） | lead 注入适配器接受或写入对应插件的时间；`None` 表示待投递 | `None` |

- `task_done` / `task_failed` / `task_cancelled` 在 worker 子任务进入终态时生成；`awaiting_decision` 在出现权限或原生提问待决策时生成。用户任务登记、更新本身不生成 trigger。
- hub 按 `seq` 顺序取 `delivered_at IS NULL` 的触发，组装状态变化消息，由 lead 注入适配器渲染成 `LeadInjection` 并推给 DSH lead 插件或 Claude Code channel 插件；插件不在线、握手不匹配或写入失败时留在队列。
- `delivered_at` 的含义是“插件已接受 / 已写入”，不是“lead 已处理”：DSH 插件在消息进入 lead session 的下一轮队列后接受；Claude Code channel 插件在 `notifications/claude/channel` 写入传输层后接受，Claude Code 本身不回确认。accepted 后不再重试；channel 未启用时可能已被 Claude Code 静默丢弃，这是已接受的风险。
- 用户任务进入 `done` / `cancelled` 后，该用户任务未投递的触发不再投递。
- hub 重启后未投递的触发继续保留，lead 注入插件连接后按 `seq` 顺序投递；上一运行 `running` / `blocked` 任务置 `failed` 时新写入的触发也走同一队列。
- 触发只面向 lead session，不用于 worker 间通信。

### 4.5 `agents`

当前 worker session 状态表，一张表对应注册表的全部持久内容。`AgentDescriptor` 直接由它映射，不再另设内部 `AgentRecord`。lead session 不在这里登记；worker profile 由 hub 配置提供，不在 hub 中登记成行。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId`（`TEXT`） | 主键；在册 worker 的逻辑名，调度核心分配 | 无 |
| `profile` | `ProfileName`（`TEXT`） | hub 配置的 worker profile 名；不建外键 | 无 |
| `runtime` | `RuntimeKind`（`TEXT`） | `dsh` / `claude`；创建时由 profile 写入，恢复时据此选择适配器 | 无 |
| `role` | `str`（`TEXT`） | 在册角色；只有 worker 进注册表，恒为 `"worker"` | `"worker"` |
| `capabilities` | `tuple[Capability, ...]`（`TEXT`，JSON 数组） | 从 worker profile 读取、去重排序后的能力标签 | `()` |
| `workspace` | `WorkspacePath`（`TEXT`） | worker 会话绑定的绝对工作目录；创建后不变 | 无 |
| `state` | `AgentState`（`TEXT`） | `idle` / `busy` / `offline` | `AgentState.IDLE` |
| `hibernated` | `bool`（`INTEGER`） | runtime 进程已结束、会话仍可恢复时为真；与 `state` 正交 | `false` |
| `current_task` | `TaskId \| None`（`INTEGER`） | 当前持有的任务号；非空时指向 `tasks(task_id)` | `None` |
| `session_id` | `SessionId \| None`（`TEXT`） | 对应 worker runtime 的会话号；`idle` / `busy` 时必填，休眠时保留；`offline` 可空 | `None` |
| `updated_at` | `Timestamp`（`TEXT`） | 最近一次变更时间；外部只读查看器用它判断新鲜度 | 无 |

约束与生命周期：

- `current_task` 非空的记录由部分唯一索引保证「一个任务至多被一个 worker 持有」；不必再建 `task_owners` 反向表。
- `state = busy` 时 `current_task` 与 `session_id` 非空；`state = idle` 时 `current_task` 为 `None`、`session_id` 非空；`state = offline` 时 `current_task` 为 `None`、`hibernated = false`，`session_id` 可空（不可恢复时清空）。
- `hibernated = true` 只允许出现在 `state` 为 `idle` 或 `busy`、且 `session_id` 非空的行；`busy` + `hibernated = true` 表示 `blocked` 任务占着会话但 runtime 已停止。
- `register()` 写入新 session 的 `profile` / `runtime` / `workspace` / `session_id` / `capabilities`，初始 `idle`、`hibernated = false`、`current_task = None`。
- `occupy()` 在 worker runtime 已启动（或本来就在跑）后写 `busy` 与 `current_task`；恢复休眠 worker 时先由适配器恢复，再占用。
- `release()` 清空 `current_task` 并把 `state` 置回 `idle`，保留 `profile`、`runtime`、`workspace`、`session_id` 与 `hibernated`；`blocked` 任务结束后若进程已停止，行保持 `idle` + `hibernated = true`。
- `mark_hibernated()` 在 runtime 进程结束、会话已持久化后写 `hibernated = true`；`state` 保持 `idle` 或 `busy`。`mark_offline()` 把 `state` 置为 `offline`、清空 `current_task`、`session_id` 与 `hibernated`；保留 `profile`、`runtime`、`workspace` 供审计。
- hub 启动时把上一运行仍在 `running` / `blocked` 的任务置 `failed` 并写 lead 触发；把有 `session_id` 的 worker 行置 `idle`、`hibernated = true`、清空 `current_task`；`offline` 行保持；不自动恢复或重新附加 runtime 进程。需要 worker 时由 lead 点名，调度核心再请求 worker 适配器恢复或新建，并以已有或新的 `agent_id` 登记。
- `AgentDescriptor` 增加 `runtime` / `workspace` / `hibernated`，与 `agents` 表一致；不再保留 `last_reason`。离线原因只进审计与日志。

### 4.6 索引

| 索引 | 列与条件 | 功能 |
| --- | --- | --- |
| `ux_tasks_active_assignee` | `tasks(assignee)`，条件 `state IN ('running', 'blocked')` | 一个 Agent 同时最多一个活动任务 |
| `ix_tasks_user_task` | `tasks(user_task_id, updated_at DESC, task_id DESC)` | 按用户任务列出 / 分页子任务 |
| `ix_tasks_state_updated` | `tasks(state, updated_at DESC, task_id DESC)` | 按状态分页 |
| `ix_tasks_updated` | `tasks(updated_at DESC, task_id DESC)` | 全量分页与游标 |
| `ix_tasks_assignee_state` | `tasks(assignee, state)` | worker 过滤与未完成任务 |
| `ix_task_events_task_seq` | `task_events(task_id, seq)` | 状态变化增量 |
| `ix_lead_triggers_pending` | `lead_triggers(seq)`，条件 `delivered_at IS NULL` | 按顺序取待投递的 lead 触发 |
| `ux_agents_current_task` | `agents(current_task)`，条件 `current_task IS NOT NULL` | 一个任务至多一个持有者 |
| `ux_agents_session_id` | `agents(session_id)`，条件 `session_id IS NOT NULL` | runtime session 与 worker 一行一一映射 |
| `ix_agents_profile_workspace_state` | `agents(profile, workspace, state, hibernated)` | 按 profile 与 workspace 找空闲 / 休眠 worker |

## 5. 当前 worker 状态的可视化

**数据源就是 `agents` 表**；不新建状态表、视图或缓存表。注册表的写操作在返回前提交，查看器用只读连接读它时看到的是最近一次已提交状态。需要任务详情时用 `current_task = tasks.task_id` 关联 `tasks`。

| 展示项 | 来源 |
| --- | --- |
| Worker 名称 | `agents.agent_id` |
| worker profile | `agents.profile` |
| 运行时 | `agents.runtime` |
| 能力 | `agents.capabilities` |
| workspace | `agents.workspace` |
| 忙闲 / 在线 | `agents.state` |
| 是否休眠可恢复 | `agents.hibernated` |
| 当前任务 | `agents.current_task` |
| 当前会话 | `agents.session_id` |
| 任务目标、状态、截止时间 | `tasks.goal`、`tasks.state`、`tasks.deadline`（按 `current_task` 关联） |
| 最近变更 / 状态新鲜度 | `agents.updated_at` |

`agents` 表只保留当前状态快照：hub 启动后，上一运行有会话的 worker 被置为空闲并标记休眠，因此打开查看器看到 `idle` + `hibernated = true` 表示会话可在下次点名时恢复；`offline` 行不可恢复。hub 是否在运行、runtime 是否存活不能从文件是否存在推断，需结合 `updated_at` 与审计日志。worker 状态的历史看审计日志，不在本表。

## 6. 与上游文档的差异与同步状态

本文是任务账本、注册表、用户任务与 lead 触发的持久化权威。本文已按新的 worker SDK、休眠会话与 workspace 口径修改，已同步到 [structure.md](structure.md)、[spec.md](spec.md)、[top_design.md](top_design.md) 与 [mcp.md](mcp.md)。与旧口径的差异如下：

1. **worker profile 不落库**：worker profile 由 hub 配置定义，含运行时类型、能力、工具、权限、模型 / preset / Claude SDK 选项与凭据环境变量引用，不在 hub 中建表。
2. **注册表保存休眠与恢复信息**：`agents` 增加 `runtime`、`workspace`、`hibernated`，`session_id` 在休眠时必须保留；hub 启动不重置为 `offline`，而是把有会话的 worker 置 `idle` + `hibernated = true`；`running` / `blocked` 任务失败并写 lead 触发；不自动恢复进程。
3. **任务与会话绑定 workspace**：`tasks.workspace` 与 `agents.workspace` 非空；`task.assign` 校验允许根目录；同 profile、同 workspace 才能复用 / 恢复，换 workspace 必须新建 worker。
4. **lead 触发改走插件**：`lead_triggers.delivered_at` 变为“lead 注入插件接受或写入”的时间；没有忙碌冲突，accepted 后不重试；Claude Code channel 未启用时可能静默丢弃，按 accepted 记录。
5. **hub 重启**：活动任务（`running` / `blocked`）置 `failed` 并写 lead 触发；`queued` 不自动派发；休眠 worker 与未投递触发继续保留，不自动恢复进程或 worker。
6. **旧组件设计文档**：`docs/design/acp_client.md`、`registry.md`、`scheduler.md`、`task_ledger.md`、`assembly.md`、`p0_p1.md` 与 [proposal.md](proposal.md) 中仍按旧口径描述的部分尚未同步，属于后续任务；`agents` 相关字段以本文为准。
7. **仍留 low design 的问题**：worker 适配器的会话存储布局、凭据环境变量注入、进程上限 / 回收宽限期 / 恢复超时；DSH `tool/call` 与审批的到达顺序；Claude Code channel 预览期约束；均见 [top_design.md](top_design.md) 第 12 节。

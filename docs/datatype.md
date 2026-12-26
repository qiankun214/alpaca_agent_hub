# 数据结构设计：用户任务、任务账本与注册表

> 范围：任务账本（含用户任务与 lead 触发）与注册表的**持久化数据结构**，只列当前方案需要的 SQLite 表、字段、索引与约束。运行期临时对象（事务句柄、查询游标、在途注入等）不在这里展开，由实现按组件设计自行组织。
> 上游依据：[structure.md](structure.md)、[top_design.md](top_design.md)、[任务账本设计](design/task_ledger.md)、[注册表设计](design/registry.md)。本文按「奥卡姆剃刀」收敛：能直接查已有表的，不另建表；能从配置装载的，不落库；能从其他字段派生的，不再存一份。与上游旧口径的差异集中在第 6 节。

## 1. 设计约束

| 编号 | 设计约束 |
| --- | --- |
| D1 | 任务账本和注册表共用 `state/hub.db` 一套 SQLite 文件，使用同一套打开、校验与迁移流程，不新建第二个数据库。 |
| D2 | 只持久化会变化的状态。worker profile 是 runtime 宿主预定义的只读画像（含能力、工具与权限范围），hub 只读取与传递，不落 SQLite，也不另建 `profiles` / `templates` 表；hub 配置只保留 lead 身份、权限规则与 runtime host ACP 入口等自身设置。 |
| D3 | 注册表只有 `agents` 一张表，且只登记 worker session。不建 `task_owners` 反向表；用 `agents.current_task` 的部分唯一索引保证「一个任务至多一个持有者」。lead session 由外部 runtime 宿主管理，不在这里登记。 |
| D4 | 结果是一任务一份、只在 `done` 时可空，因此并入 `tasks` 的 `result_*` 列，不建 `task_results` 表。 |
| D5 | 每张需要单调序号的表用自己的自增列，不建全库 `seq_counter`。`seq` 只在本表内比较。 |
| D6 | `agents` 表只是本次 hub 运行期的当前 worker session 状态。hub 启动时把上次留下的行置为 `offline`、清空占用与 `session_id`；hub 不启动、不重建 runtime 宿主中的 session，需要时再向 runtime 宿主请求创建并分配新的 `agent_id`。运行期记录不删除。 |
| D7 | 不建 `worker_status` 之类的派生表或视图；外部只读查看器只读 `agents`，需要任务详情时按 `current_task` 关联 `tasks`。 |
| D8 | 本期只做用户任务、worker 子任务状态与结果、lead 触发与 worker session 当前状态。worker 间通信整体移交其他信息模块：不建相关消息表，不保留相关工具；外部事件输入与进度拉取先不做：不建 `external_events`、`agent_event_cursors`、`progress_events`，`event.*` 与 `task.progress` 一并推迟。 |

### 1.1 本次取舍

| 项 | 功能 | 必要性判断 | 结论 |
| --- | --- | --- | --- |
| `tasks.deadline` | 任务级截止时间；`task.assign` 校验它晚于当前时间，调度排队按它排序，到期由调度核心取消并把任务置为 `failed` | 没有其它字段能表达任务级时限；没有它，排队与执行只能依赖固定超时，lead 也无法表达紧急程度。字段本身很轻，保留 | 保留 |
| `tasks.refs` | 建任务时记录血缘或意图，例如指回旧任务、提交或文件 | 当前 `task.assign` 并不接收它，MCP 工具面建任务时传空；任务状态、调度与结果都不读它。需要说明来源时可以写进 `goal`，追溯可以看审计日志 | 删除；结果证据仍由 `tasks.result_refs` 保留 |
| `progress_events` | 保存 ACP 的流式进度摘要，供 `task.progress` 按游标拉取与看板时间线展示 | 它只服务进度展示，不参与任务状态、结果与 worker 状态；进度是可丢的观察数据，重启后也没有恢复价值。整个表连同进度缓冲、`task.progress` 一起移出本期 | 本期不建 |
| `external_events` / `agent_event_cursors` | 外部事件入口的落库与每个 Agent 的未读游标 | 本期明确不做外部事件输入，这两张表没有写入来源 | 本期不建，连同 `event.*` 与事件入口 |
| worker 间通信 | worker 之间的消息、收件箱与回复 | 不属于本项目范围；worker 间通信交给其他信息模块，本项目只保留 hub 对 lead session 的状态变化注入 | 删除，不建消息表、不保留相关工具 |
| `user_tasks` | 保存每次用户任务的完整原文与状态 | lead 每次评审都要对照原始任务，原文不能只依赖某个 Agent 的会话上下文；lead 在用户自己的 session 里，通过 `user_task.open` 把完整原文交给 hub | 新增根表 |
| `lead_triggers` | hub 把 worker 终态和待决策通过 ACP 交给 lead session 的触发队列 | lead session 在 hub 外，需要可排队、可注入的唤醒；只存 user_task_id、task_id、kind、时间与投递状态，不重复存任务正文 | 新增触发队列表 |
| worker profile | runtime 宿主预定义的 worker 权限 / 工具 / 能力画像 | hub 只读取、展示和传递，不写 profile，也不在 hub 里解释其工具 / 权限语义 | 不建表；由 runtime 宿主提供 |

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
| `AgentId` | `str` | 在册 worker session 的逻辑名，如 `worker-A`；hub 分配，区分大小写 | 无 |
| `ProfileName` | `str` | runtime 宿主预定义的 worker profile 名，如 `claude-worker` | 无 |
| `SessionId` | `str` | runtime 宿主中的 worker ACP 会话号 | 无 |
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
| `FAILED` | `str` | 执行失败或重试耗尽 | `"failed"` |
| `CANCELLED` | `str` | lead 撤回或改派 | `"cancelled"` |

#### 2.3.2 AgentState

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `IDLE` | `str` | 在线且空闲，可接活 | `"idle"` |
| `BUSY` | `str` | 在线但正持有一个任务 | `"busy"` |
| `OFFLINE` | `str` | runtime 宿主中不存在该 session 或会话失效 | `"offline"` |

#### 2.3.3 UserTaskState

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `OPEN` | `str` | 进行中，等待 lead 拆分或评审 | `"open"` |
| `DONE` | `str` | lead 判定整个用户任务完成 | `"done"` |
| `CANCELLED` | `str` | lead 取消用户任务 | `"cancelled"` |

## 3. 表清单

| 表 | 主键 | 用途 | 主要写入方 |
| --- | --- | --- | --- |
| `user_tasks` | `user_task_id` | 每次用户任务的完整原文与状态 | MCP 工具面（lead 调用 `user_task.open` / `user_task.finish`） |
| `tasks` | `task_id` | worker 子任务当前状态、任务描述与结果 | 调度核心、MCP 工具面 |
| `task_events` | `seq` | 子任务状态迁移历史，只追加 | 账本写接口 |
| `lead_triggers` | `seq` | hub 给 lead session 的状态变化触发队列 | 调度核心（worker 终态、待决策） |
| `agents` | `agent_id` | 当前 worker session 身份、profile、会话号、能力、忙闲与占用 | 调度核心 |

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

worker 子任务，一行一个；保存当前状态、任务描述与结果。结果是一任务一份，所以直接放本表；只有 `done` 时 `result_*` 非空。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId`（`INTEGER`） | 主键、自增；任务号 | 无 |
| `user_task_id` | `UserTaskId`（`INTEGER`） | 非空，外键 `user_tasks(user_task_id)`；所属用户任务 | 无 |
| `goal` | `str`（`TEXT`） | 任务目标；UTF-8 ≤ 8 KiB | 无 |
| `acceptance` | `str`（`TEXT`） | 验收标准；UTF-8 ≤ 2 KiB | 无 |
| `deadline` | `Timestamp`（`TEXT`） | 截止时间；晚于创建时间 | 无 |
| `worker` | `str`（`TEXT`） | lead 点名的在册 worker session 名或 runtime 宿主 worker profile 名，保留原样 | 无 |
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

- `state` 只允许六态；`state IN ('running', 'blocked')` 时 `assignee` 必须非空；`attempts >= 0`。
- `state = 'done'` 时 `result_summary` 必须非空；其余状态三个 `result_*` 必须为 `NULL`。这样不会出现「已完成但没有结果」或「未完成却有半份结果」。`done` 且没有证据时 `result_refs` 写空数组，`result_usage` 仍可为 `NULL`。
- `assignee` 上的部分唯一索引只覆盖 `running` / `blocked`，保证一个 Agent 同时最多持有一个活动任务。
- `task()` 读取后把 `goal`、`acceptance`、`deadline`、`worker`、`capabilities` 组装成 `TaskSpec`，其余字段（含 `user_task_id`）组装成 `Task`；`result()` 读取三个 `result_*` 列组装成 `TaskResult`。任务血缘字段已不在表里。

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
| `delivered_at` | `Timestamp \| None`（`TEXT`） | hub 已通过 ACP `session/prompt` 向宿主提供的 lead session 注入并取得接受的时间；`None` 表示待投递 | `None` |

- `task_done` / `task_failed` / `task_cancelled` 在 worker 子任务进入终态时生成；`awaiting_decision` 在出现权限或 elicitation 待决策时生成。用户任务登记、更新本身不生成 trigger。
- hub 按 `seq` 顺序取 `delivered_at IS NULL` 的触发，组装一条状态变化消息，由 ACP 客户端对宿主提供的已有 lead session 发 `session/prompt`；lead 忙、ACP 入口忙或不可用时留在队列。消息的内容由 `user_tasks.request` 与对应 `tasks` 结果组装，不在本表另存副本。
- 用户任务进入 `done` / `cancelled` 后，该用户任务未投递的触发不再投递。
- 触发只面向 lead session，不用于 worker 间通信。

### 4.5 `agents`

当前 worker session 状态表，一张表对应注册表的全部持久内容。`AgentDescriptor` 直接由它映射，不再另设内部 `AgentRecord`。lead session 不在这里登记；worker profile 由 runtime 宿主提供，不在 hub 中登记成行。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId`（`TEXT`） | 主键；本次 worker session 的逻辑名，调度核心分配 | 无 |
| `profile` | `ProfileName`（`TEXT`） | runtime 宿主预设的 worker profile 名；不建外键 | 无 |
| `role` | `str`（`TEXT`） | 在册角色；只有 worker 进注册表，恒为 `"worker"` | `"worker"` |
| `capabilities` | `tuple[Capability, ...]`（`TEXT`，JSON 数组） | 从 worker profile 读取、去重排序后的能力标签 | `()` |
| `state` | `AgentState`（`TEXT`） | `idle` / `busy` / `offline` | `AgentState.IDLE` |
| `current_task` | `TaskId \| None`（`INTEGER`） | 当前持有的任务号；非空时指向 `tasks(task_id)` | `None` |
| `session_id` | `SessionId \| None`（`TEXT`） | runtime 宿主中当前 worker session 的 ACP 会话号；`idle` / `busy` 时必填，`offline` 可空 | `None` |
| `updated_at` | `Timestamp`（`TEXT`） | 最近一次变更时间；外部只读查看器用它判断新鲜度 | 无 |

约束与生命周期：

- `current_task` 非空的记录由部分唯一索引保证「一个任务至多被一个 worker session 持有」；不必再建 `task_owners` 反向表。
- `state = busy` 时 `current_task` 与 `session_id` 均非空；`state = idle` 时 `current_task` 为 `None`、`session_id` 非空；`state = offline` 时 `current_task` 为 `None`，`session_id` 可空。
- `occupy()` 写 `busy` 与 `current_task`；`release()` 清空 `current_task`（保留 `session_id`）；`register()` 写入新 session 的 `profile` / `session_id` / `capabilities`，一律为 `idle`、`current_task = None`；`mark_offline()` 把 `state` 置为 `offline`，并清空 `current_task`、`session_id`。
- hub 启动时把上一运行留下的所有行置为 `offline`、更新 `updated_at`，并清空 `current_task` 与 `session_id`；不自动创建、不重新附加 runtime 宿主中的旧 session。需要 worker 时由调度核心向 runtime 宿主请求新 session，并以新的 `agent_id` 登记。运行期记录不删除，没有 `unregister()`。
- 不再保留 `last_reason`；离线原因只进审计与日志。`AgentDescriptor` 增加 `profile` / `session_id` / `updated_at`，其余字段与 `agents` 表一致。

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

## 5. 当前 worker 状态的可视化

**数据源就是 `agents` 表**；不新建状态表、视图或缓存表。注册表的写操作在返回前提交，查看器用只读连接读它时看到的是最近一次已提交状态。需要任务详情时用 `current_task = tasks.task_id` 关联 `tasks`。

| 展示项 | 来源 |
| --- | --- |
| Worker 名称 | `agents.agent_id` |
| worker profile | `agents.profile` |
| 能力 | `agents.capabilities` |
| 忙闲 / 在线 | `agents.state` |
| 当前任务 | `agents.current_task` |
| 当前会话 | `agents.session_id` |
| 任务目标、状态、截止时间 | `tasks.goal`、`tasks.state`、`tasks.deadline`（按 `current_task` 关联） |
| 最近变更 / 状态新鲜度 | `agents.updated_at` |

`agents` 表只保留当前运行态快照：hub 启动时上一轮的行被置为 `offline`，因此打开查看器看到 `offline` 或旧行时，应结合 `updated_at` 与 hub 是否在运行判断新鲜度；worker 的在线 / 忙闲不以文件是否存在或 runtime 是否存活直接推断。worker 状态的历史看审计日志，不在本表。

## 6. 与上游文档的差异与待同步项

本文按新要求先把数据结构收敛；下面几项需要随后同步到组件设计文档，否则会出现两份口径：

1. **注册表落 SQLite**：[registry.md](design/registry.md) 5.1 / 13.1 的「只在内存、不持久化」改为本文的 `agents` 表；依赖表、时序图中的 `agents` 资源从字典改为 SQLite 表，并补上 hub 启动复位与数据库错误时的处理。
2. **去掉注册表的冗余结构，改用宿主 session**：不再有 `task_owners` 表、`TaskOwnerRecord`、内部 `AgentRecord`、`last_reason` 与持久化 `templates` 表；`AgentDescriptor` 增加 `profile` / `session_id` / `updated_at`，不再有 `pid` / `started_at`。`agent.list` 的 worker profile 由 runtime 宿主提供，hub 只读取与传递，不落库。
3. **任务账本精简与通信边界**：[task_ledger.md](design/task_ledger.md) 的 `task_results` 合入 `tasks` 的 `result_*` 列；`seq_counter` 与全局序号改为各追加表自增；`tasks.refs` 删除；`Seq` 因此只表示表内序号，不能再跨表比较。`progress_events`、`external_events`、`agent_event_cursors`、`task.progress`、`event.*` 与事件入口按第 1.1 节本期不建或不接。worker 间通信整体移出本项目，相关工具与消息表不再存在。
4. **用户任务、外部 lead session 与同一 runtime 的 worker session**：新增 `user_tasks`、`tasks.user_task_id` 与 `lead_triggers`；lead session 仍在 hub 外并作为用户界面，hub 不托管它、不提供用户入口。worker session 也在 runtime 宿主中，由 hub 按 worker profile 请求宿主创建或复用；hub 不启动 worker 进程，也不持有 `command` / `args` / `cwd` / `env`。用户任务由 lead 调用 `user_task.open` 登记，完成由 `user_task.finish` 标记；worker 子任务终态和待决策写入 `lead_triggers`，由 hub 的 ACP 客户端对宿主提供的已有 lead session 发 `session/prompt` 写入并触发下一轮。`task.assign` 增加 `user_task_id`，`task.list` 增加 `user_task_id` 过滤；[top_design.md](top_design.md)、[mcp_tool_surface.md](design/mcp_tool_surface.md)、[acp_client.md](design/acp_client.md)、[assembly.md](design/assembly.md) 与 runtime 宿主 ACP 入口适配待同步。
5. **worker 状态查看**：`agents` 表可供外部只读 SQLite 客户端访问；专用看板与导出已移入 [proposal.md](proposal.md)，现有 [dashboard_export.md](design/dashboard_export.md) 待同步。
6. **调度核心去进程化**：worker 现在是 runtime 宿主的 session，hub 不启动、不回收 worker 进程；进程管理及独立 ACP 子进程 worker 模式一并移入 [proposal.md](proposal.md)。[scheduler.md](design/scheduler.md) 与 [process_manager.md](design/process_manager.md) 待按新模型同步。
7. **待你确认的取舍**：`agents` 的旧行是否跨 hub 重启保留为 `offline`（当前保留并清空占用）；每表独立 `seq` 是否接受（当前不再维护全局序列）；worker profile 目录的只读接口与宿主 `session/new` 的 profile 参数形态留到 low design。

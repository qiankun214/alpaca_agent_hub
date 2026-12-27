# design spec：任务账本

> 组件级设计：把 [top_design.md](../top_design.md) 6.4 的任务账本接口细化到「表怎么建、事务怎么划、一次写入改哪些行、错了返回哪种错误」，并说明它与注册表共享 SQLite 的方式。
> 上游依据：类型与接口见 [top_design.md](../top_design.md) 的 3 至 6 节；表、字段、索引见 [datatype.md](../datatype.md) 4；部件职责与链路见 [structure.md](../structure.md)；MCP 工具参数见 [mcp.md](../mcp.md)；非本期边界见 [proposal.md](../proposal.md)。
> 本文只写账本的存储契约与行为边界，不含 SQL 语句与 Python 实现；内部结构均为 hub 进程内实现细节，不跨进程。

## 1. 职责与边界

任务账本（下称「账本」）是 hub 的持久状态落点：它把每次用户任务、worker 子任务、状态迁移历史与给 lead 的触发队列写进 SQLite（嵌入式关系数据库），当前状态以库为准，不做内存权威缓存。

负责：

- **用户任务**：保存 `user_tasks` 的完整原文与 `open` / `done` / `cancelled` 状态；结束时校验没有活动子任务。
- **worker 子任务**：建任务、校验并记录状态迁移、把结果写入 `tasks` 的 `result_*` 列、按任务号或过滤条件读取。
- **状态迁移历史**：`task_events` 只追加，每个任务有创建事件与后续迁移事件。
- **lead 触发队列**：`lead_triggers` 只追加引用、种类与投递时间，不存原文或结果副本。
- **共享存储**：与注册表共用 `state/hub.db`、同一套打开校验与同一写连接/写锁；任务账本负责 `user_tasks` / `tasks` / `task_events` / `lead_triggers` 四张表，`agents` 由注册表负责（见 [registry.md](registry.md)）。
- **只读查询**：提供 `user_task`、`task`、`result`、`events`、`page`、`pending_lead_triggers` 等只读接口。
- **审计投递**：成功写入事务提交后，向审计日志投递 `layer = ledger` 的记录（见 10）。

不负责：

- **不决定状态往哪走**：`transition` 只校验调用方给的 `to_state` 是否在允许迁移表里，不根据业务推断下一状态，不自动完成、自动改派或自动重试。
- **不派发、不占用 Agent**：派给谁、占用与释放由 lead 与调度核心决定，`agents` 由注册表维护；账本只守 C2 的数据库唯一约束。
- **不组装 lead 通知、不调用 lead 注入插件**：`LeadNotice` 组装与 `notify_lead` 归调度核心与 lead 注入适配器，账本只落 `lead_triggers`。
- **不做幂等去重**：`meta.client_request_id` 的去重归 MCP 工具面；账本只在 `finish_user_task`、`attach_result`、`mark_lead_trigger_delivered` 上提供自身的自然幂等语义（见 5.9）。
- **不认证、不授权**：角色与可见性由 MCP 工具面与调度核心处理，账本只做数据约束（见 6）。
- **不提供网络接口**：账本不是独立服务，只在 hub 进程内被调用；读侧可由外部只读 SQLite 客户端直接打开 `state/hub.db`。
- **不做自动重启恢复、保留期清理、备份与 schema 迁移**：账本自身不在打开时修改业务状态；hub 重启恢复由装配层 / 调度核心经既有接口完成（见 5.1、9.5），自动恢复在途任务等容灾能力属于非本期边界（见 1.2）。

### 1.1 本期范围

- 本期共 5 张 SQLite 表：`user_tasks`、`tasks`、`task_events`、`lead_triggers`、`agents`。账本负责前 4 张，`agents` 由注册表负责；二者共用文件与写锁（见 5.1）。
- 结果并入 `tasks.result_summary` / `tasks.result_refs` / `tasks.result_usage` 三列，没有独立结果表；任务血缘 `tasks.refs` 删除（见 [datatype.md](../datatype.md) 1.1）。
- 每张追加表（`task_events`、`lead_triggers`）使用本表自增 `seq`，不设全库序号，`Seq` 不跨表比较。
- 任务账本接口严格为 [top_design.md](../top_design.md) 6.4 的 13 个：`open_user_task`、`finish_user_task`、`user_task`、`create_task`、`transition`、`attach_result`、`task`、`result`、`events`、`page`、`append_lead_trigger`、`pending_lead_triggers`、`mark_lead_trigger_delivered`。
- 账本自身启动只做当前 schema 的建表与打开校验（见 5.1、9.3），不直接把上次运行留下的业务状态改写成别的状态，也不补投触发；hub 重启时把上一运行仍在 `running` / `blocked` 的任务置 `failed` 并写 lead 触发，由装配层 / 调度核心在打开后调用账本的 `transition` 与 `append_lead_trigger` 完成（见 5.1、9.5），`queued` 任务保持且不自动派发，休眠 worker 与未投递触发保留。
- 用户任务的 `request` 保存完整原文，不摘要、不截断（见 5.5、7.1）。

### 1.2 非本期与提案边界

以下能力不在本期，边界以 [proposal.md](../proposal.md) 为准，本文不把它们写成账本的当前接口或表：

- 外部事件输入、按游标的事件读取与事件来源。
- 任务进度采集、进度缓冲与按增量查询。
- worker 之间的通信与消息投递。
- 专用可视化界面、导出文件与运维查询命令。
- 备份、恢复、schema 迁移、保留期清理、完整性检查运维、WAL（Write-Ahead Logging，预写日志）检查点。
- 自动重建会话、hub 重启后自动 resume worker、自动派发 `queued` 任务、自动重投 lead 触发、审计跨重启补写等容灾能力。

因此本期 schema 中不包含外部事件表、进度表、消息表、事件游标表、全局序号表或独立结果表；结果字段已在 `tasks`，事件历史已在 `task_events`，lead 唤醒已在 `lead_triggers`。

worker runtime 的进程上限、回收宽限期、启动 / 恢复 / 结束超时与孤儿进程清理等进程管理细节属于 low design，不是账本接口；hub 已通过 worker 适配器启动与回收 worker runtime。

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| MCP 工具面 | `open_user_task` / `finish_user_task` / `user_task` / `create_task` / `attach_result` / `task` / `result` / `events` / `page` | 调用账本 | 把工具调用翻译成账本读写；角色与可见性在工具面已校验 |
| 调度核心 | `transition` / `task` / `events` / `result` / `user_task` / `append_lead_trigger` / `pending_lead_triggers` / `mark_lead_trigger_delivered` | 调用账本 | 推进状态、取快照、组 `LeadNotice`、投递并标记 lead 触发 |
| 账本 → 审计日志 | `emit(AuditRecord)` | 单向投递 | 只在成功写入事务提交后投递；入队即返回，失败不回滚业务写入 |
| 账本 ↔ 注册表 | 共享 `StorageHandle`（同一 `state/hub.db`、同一写连接/写锁） | 共享资源 | 账本不读写 `agents` 业务行；注册表不另开写连接，打开与校验走同一流程 |
| 只读 SQLite 客户端 | 直接读 `state/hub.db` | 旁路读取 | 不经过账本接口、不参与业务事务；只开只读连接 |
| 装配层 | 打开共享存储并构造账本；交接启动恢复 | 启动 / 关闭 | 启动顺序为审计 → 任务账本 → 注册表 → worker 适配器与 lead 注入适配器 → 调度核心 → MCP 工具面，关闭反向；启动恢复由装配层 / 调度核心经账本既有接口完成（见 5.1） |

账本只依赖共享存储（SQLite 文件、单写连接/写锁）、审计日志的 `emit` 与进程内调用方；它不 import MCP 工具面、worker 适配器、lead 注入适配器、注册表或调度核心，也不反向调用它们。账本与注册表通过共享存储层协作，而不是互相调用：账本初始化时通过共享存储层打开 `state/hub.db`，按 datatype 建齐 5 张表与索引，随后注册表复用同一 `StorageHandle`；该存储层是否拆成独立模块属于实现放置，行为契约不变（见 12.4）。

## 3. 设计结构

图中箭头表示数据流，边上写流过的数据；返回沿原边反向流动，不重复画。分区按账本接口族划分：用户任务、任务写入、任务读取、lead 触发各一个接口区；**公共写事务与单写锁、读事务、序列化、共享打开校验、SQLite 文件与审计日志在区外**，被各区共用。

```mermaid
flowchart TB
    MCP["MCP 工具面<br/>lead / worker 工具调用"]
    CORE["调度核心<br/>推进状态、投递 lead 触发"]
    REG["注册表<br/>agents 表"]
    AUD["审计日志<br/>state/audit/"]

    subgraph Z_USER["用户任务接口区"]
        UOPEN["open_user_task<br/>登记用户任务"]
        UFIN["finish_user_task<br/>结束用户任务"]
        UGET["user_task<br/>按号取用户任务"]
    end
    subgraph Z_TASKW["任务写接口区"]
        CREATE["create_task<br/>建任务与首条事件"]
        TRANS["transition<br/>校验并写状态迁移"]
        ATTR["attach_result<br/>写结果并置 done"]
    end
    subgraph Z_TASKR["任务读接口区"]
        TGET["task<br/>取任务快照"]
        RES["result<br/>取任务结果"]
        EVT["events<br/>按 seq 取迁移"]
        PAGE["page<br/>按过滤分页"]
    end
    subgraph Z_TRIG["lead 触发接口区"]
        APP["append_lead_trigger<br/>写触发"]
        PEND["pending_lead_triggers<br/>取未投递触发"]
        MARK["mark_lead_trigger_delivered<br/>填 delivered_at"]
    end

    WTX["write_tx<br/>BEGIN IMMEDIATE + 进程写锁"]
    RTX["read_tx<br/>只读快照"]
    SER["serde<br/>JSON 规范化与行类型互转"]
    OPEN["共享打开校验<br/>建表、版本与完整性"]
    DB["SQLite state/hub.db<br/>user_tasks / tasks / task_events / lead_triggers / agents"]

    MCP -- "request + meta" --> UOPEN
    MCP -- "user_task_id + outcome + meta" --> UFIN
    MCP -- "user_task_id" --> UGET
    MCP -- "user_task_id + TaskSpec + meta" --> CREATE
    MCP -- "TaskResult + meta + at" --> ATTR
    MCP -- "task_id" --> TGET
    MCP -- "task_id" --> RES
    MCP -- "task_id + since_seq" --> EVT
    MCP -- "TaskFilter" --> PAGE

    CORE -- "user_task_id" --> UGET
    CORE -- "task_id + to_state + cause + at + meta + assignee" --> TRANS
    CORE -- "task_id" --> TGET
    CORE -- "task_id" --> RES
    CORE -- "task_id + since_seq" --> EVT
    CORE -- "user_task_id + task_id + kind + at + meta" --> APP
    CORE -- "limit" --> PEND
    CORE -- "seq + at + meta" --> MARK

    UOPEN -- "user_tasks 行" --> WTX
    UFIN -- "user_tasks 更新" --> WTX
    UGET -- "SELECT user_tasks" --> RTX
    CREATE -- "tasks + task_events 行" --> WTX
    TRANS -- "tasks 更新 + task_events 行" --> WTX
    ATTR -- "tasks.result_* + state + task_events 行" --> WTX
    TGET -- "SELECT tasks" --> RTX
    RES -- "SELECT result_*" --> RTX
    EVT -- "SELECT task_events" --> RTX
    PAGE -- "SELECT tasks + cursor" --> RTX
    APP -- "lead_triggers 行" --> WTX
    PEND -- "SELECT lead_triggers + user_tasks" --> RTX
    MARK -- "更新 delivered_at" --> WTX

    UOPEN -- "AuditRecord" --> AUD
    UFIN -- "AuditRecord" --> AUD
    CREATE -- "AuditRecord" --> AUD
    TRANS -- "AuditRecord" --> AUD
    ATTR -- "AuditRecord" --> AUD
    APP -- "AuditRecord" --> AUD
    MARK -- "AuditRecord" --> AUD

    WTX -- "SQL 参数与行" --> SER
    RTX -- "查询参数" --> SER
    SER -- "绑定参数与规范化 JSON" --> DB
    DB -- "行、自增 seq" --> SER
    SER -- "Task / TaskEvent / LeadTrigger 等" --> RTX

    OPEN -- "共享写连接与写锁" --> WTX
    OPEN -- "只读连接池" --> RTX
    OPEN -- "建表与完整性校验" --> DB
    REG -- "共享写锁（非账本接口）" --> WTX
    REG -- "agents 行" --> DB
    REG -- "同一打开校验" --> OPEN
```

## 4. 运行时的数据结构

本节列账本内部对象；它们只在 hub 进程内存在，不跨进程、不落库。持久化表见 5.2，对外类型字段严格沿用 [top_design.md](../top_design.md) 的 5.x 节（映射见 4.7）。

### 4.1 LedgerConfig

打开账本时的存储配置，来自 hub 配置的存储段或默认值。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `db_path` | `str` | SQLite 文件路径，与注册表共用 | `"state/hub.db"` |
| `busy_timeout_ms` | `int` | 拿不到共享写锁时的等待毫秒数 | `5000` |
| `read_pool_size` | `int` | 只读连接池上限 | `4` |
| `schema_version` | `int` | 本期认的 `user_version` | `1` |

### 4.2 StorageHandle

账本与注册表共享的存储句柄；打开流程见 5.1。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `write_conn` | `object` | 唯一写连接 | 无 |
| `write_lock` | `object` | 账本与注册表共用的进程内写锁 | 无 |
| `read_pool` | `list[object]` | 只读连接池 | `[]` |
| `schema_version` | `int` | 打开的 schema 版本 | `1` |
| `closed` | `bool` | 是否已关闭 | `False` |

### 4.3 WriteTx

一次写接口调用内的事务句柄，不跨调用复用。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `conn` | `object` | 写连接 | 无 |
| `trace_id` | `TraceId` | 本次写入的追踪号，写审计用 | 无 |
| `opened_at` | `Timestamp` | `BEGIN IMMEDIATE` 的时间 | 无 |
| `statements` | `int` | 已执行语句数，用于诊断慢事务 | `0` |

### 4.4 ReadTx

一次读接口调用内的一致性快照句柄。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `conn` | `object` | 从只读连接池借出的连接 | 无 |
| `snapshot_at` | `Timestamp` | 开始读事务的时间 | 无 |
| `statements` | `int` | 已执行语句数 | `0` |

### 4.5 ListCursor

`page` 的分页游标，对调用方不透明；内部编解码由账本实现。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `updated_at` | `Timestamp` | 上一页最后一行的更新时间 | 无 |
| `task_id` | `TaskId` | 同一时间下的决胜键 | 无 |

### 4.6 LedgerError

账本抛给进程内调用方的领域异常，携带 `top_design` 的 `ErrorEnvelope`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `error` | `ErrorEnvelope` | 错误码、说明与补充信息 | 无 |
| `interface` | `str` | 抛出错误的账本接口名 | 无 |

### 4.7 上游类型映射

本文不重复定义字段，类型形状以 top_design 为准：

| 类型 | 来源 | 账本映射 |
| --- | --- | --- |
| `UserTask` | top_design 5.8 | `user_tasks` 行；`request` 原样返回，`state` 为 `UserTaskState` |
| `TaskSpec` | top_design 5.10 | `tasks` 的 `goal` / `acceptance` / `deadline` / `workspace` / `worker` / `capabilities` 列；由 `task()` 组装 |
| `Task` | top_design 5.11 | `tasks` 行去掉三个 `result_*` 列；含 `user_task_id` 与 `spec` |
| `TaskResult` | top_design 5.14 | `result()` 在 `done` 时读 `tasks.result_summary` / `result_refs` / `result_usage` 组装；`task_id` 取自任务号 |
| `TaskEvent` | top_design 5.13 | `task_events` 行 |
| `TaskFilter` | top_design 5.16 | `page` 的过滤条件 |
| `TaskListPage` | top_design 5.17 | `page` 的返回 |
| `LeadTrigger` | top_design 5.24 | `lead_triggers` 行 |
| `RequestMeta` | top_design 5.3 | 写接口入参；账本只使用 `trace_id` 与 `actor` |
| `Ack` | top_design 5.2 | `finish_user_task` 与 `mark_lead_trigger_delivered` 的返回 |

## 5. 存储/状态/协议契约

### 5.1 文件、共享存储与打开校验

- 数据库路径默认 `state/hub.db`（`LedgerConfig.db_path`），与注册表共用。状态目录权限 `0700`，库文件与 `-wal` / `-shm` 文件权限 `0600`；数据库文件不进仓库。
- 账本与注册表共用共享存储层：只有一条写连接和一把进程内写锁，写操作在锁内串行；读操作走只读连接池（最多 `read_pool_size` 条），用完归还。二者不得各自打开独立写连接。该共享层可由实现拆成独立模块，行为契约见本节与 5.4。
- 启动顺序由装配层保证：审计 → 任务账本 → 注册表 → worker 适配器与 lead 注入适配器 → 调度核心 → MCP 工具面；关闭反向。任务账本在初始化时通过共享存储层打开数据库、按 datatype 建齐 5 张表与索引并完成校验，随后注册表复用同一 `StorageHandle`。账本不修改 `agents` 业务行。
- 打开流程：

  1. 确保状态目录存在（`0700`），以读写模式打开数据库文件；打开失败拒绝启动。
  2. 设置 `PRAGMA`：`journal_mode = WAL`、`synchronous = FULL`、`foreign_keys = ON`、`busy_timeout = 配置值`、编码 UTF-8。
  3. 执行 `PRAGMA quick_check`；不通过拒绝启动，不删库重建。
  4. 读取 `PRAGMA user_version`：
     - 版本为 `0` 且库中尚无业务表：在一个写事务里建 5 张表与全部索引，设置 `user_version = 1`。
     - 版本为 `1`：校验 5 张表与索引存在；缺失或不一致拒绝启动。
     - 其他版本：拒绝启动并返回 `unavailable`，不做迁移。
  5. 返回 `StorageHandle`，注册表复用。

- 本期只认当前 schema（`LedgerConfig.schema_version = 1`）。没有 schema 迁移、备份、恢复、完整性修复或自动重建；任何版本不符或库损坏都让 hub 启动失败，由运维按 proposal 的边界处理。
- 账本打开本身不改业务状态：不把 `running` / `blocked` 任务改成别的状态，不给 `task_events` 追加行，不重发或补投 `lead_triggers`，不调用 `transition` / `attach_result`。上一轮留下的任务、用户任务、休眠 worker 与未投递触发原样保留。
- **hub 重启恢复经既有接口完成**：装配层 / 调度核心在账本打开后，对上一运行仍在 `running` / `blocked` 的任务逐条调用 `transition(task_id, failed, cause, at, meta)`（`transition` 进入终态时保留原 `assignee` 供归因）并 `append_lead_trigger(user_task_id, task_id, task_failed, at, meta)`；`queued` 任务保持 `queued` 且不自动派发；有 `session_id` 的 worker 由注册表置 `idle` + `hibernated = true`，不自动恢复 runtime 进程；未投递的 `lead_triggers` 保留，lead 注入插件连接后按 `seq` 继续投递。账本不为重启另设接口、状态或表（见 9.5）。
- 关闭时只关闭连接与连接池；没有进度缓冲需要刷写，不修改业务状态。

### 5.2 表定义与约束

本期共 5 张表，账本负责前 4 张：

| 表 | 归属 | 用途 |
| --- | --- | --- |
| `user_tasks` | 任务账本 | 每次用户任务的完整原文与状态 |
| `tasks` | 任务账本 | worker 子任务当前状态、任务描述与结果 |
| `task_events` | 任务账本 | 子任务状态迁移历史，只追加 |
| `lead_triggers` | 任务账本 | hub 给 lead session 的状态变化触发队列 |
| `agents` | 注册表 | 当前 worker session 身份、profile、runtime、workspace、会话号、能力、忙闲、休眠与占用 |

`agents` 的字段与约束按 [datatype.md](../datatype.md) 4.5 与 [registry.md](registry.md)，本文不重复；账本与它只共享文件、打开校验、schema 版本与写锁。字段、类型、可空性、默认值与表级约束严格按 datatype 4.1 至 4.4。

#### 5.2.1 `user_tasks`

用户任务的根记录，一行一个；保存完整原文，供 lead 每次判断时重新对照。由 lead 通过 `user_task.open` 写入，hub 不读取用户与 lead 的对话。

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
- 用户任务登记本身不生成 lead 触发；只有调度核心在 worker 子任务终态或待决策时调用 `append_lead_trigger`，才写入 `lead_triggers`。

#### 5.2.2 `tasks`

worker 子任务，一行一个；保存当前状态、任务描述、workspace 与结果。结果是一任务一份，所以直接放本表；只有 `done` 时 `result_*` 非空。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId`（`INTEGER`） | 主键、自增；任务号 | 无 |
| `user_task_id` | `UserTaskId`（`INTEGER`） | 非空，外键 `user_tasks(user_task_id)`；所属用户任务 | 无 |
| `goal` | `str`（`TEXT`） | 任务目标；UTF-8 ≤ 8 KiB | 无 |
| `acceptance` | `str`（`TEXT`） | 验收标准；UTF-8 ≤ 2 KiB | 无 |
| `deadline` | `Timestamp`（`TEXT`） | 截止时间；晚于创建时间 | 无 |
| `workspace` | `WorkspacePath`（`TEXT`） | lead 传入并经校验的绝对工作目录；任务只能派给同一 workspace 的 worker；UTF-8 ≤ 4096 B | 无 |
| `worker` | `str`（`TEXT`） | lead 点名的在册 worker 名或 hub 配置中的 worker profile 名，保留原样 | 无 |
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
- `workspace` 非空、必须是绝对路径且不超过 4096 B；`task.assign` 的允许根目录校验由 MCP 工具面按 hub 配置完成，账本只保存与读取，不读取 hub 配置。
- `state = 'done'` 时 `result_summary` 必须非空，`result_refs` 必须非 `NULL`（没有证据时写空数组 `[]`）；其余状态三个 `result_*` 必须为 `NULL`。`done` 时 `result_usage` 仍可为 `NULL`。
- `assignee` 上的部分唯一索引只覆盖 `running` / `blocked`，保证一个 Agent 同时最多持有一个活动任务（C2）。
- `deadline` 必须晚于创建时间，由账本在写入前校验，不依赖数据库时间函数。
- `task()` 读取后把 `goal`、`acceptance`、`deadline`、`workspace`、`worker`、`capabilities` 组装成 `TaskSpec`，其余字段（含 `user_task_id`）组装成 `Task`；`result()` 读取三个 `result_*` 列组装成 `TaskResult`。任务血缘字段已不在表里。

#### 5.2.3 `task_events`

状态迁移历史，只追加；新建任务也写一条 `from_state = NULL → queued`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `seq` | `Seq`（`INTEGER`） | 主键、自增；本表内递增 | 无 |
| `task_id` | `TaskId`（`INTEGER`） | 非空，外键 `tasks(task_id)`；所属任务 | 无 |
| `from_state` | `TaskState \| None`（`TEXT`） | 变化前状态；新建时为 `None` | `None` |
| `to_state` | `TaskState`（`TEXT`） | 变化后状态；CHECK 六态 | 无 |
| `cause` | `str`（`TEXT`） | 一句话原因；≤ 512 B | 无 |
| `at` | `Timestamp`（`TEXT`） | 发生时间 | 无 |

`task_events` 的 `seq` 只在本表递增；它和 `lead_triggers` 的 `seq` 不共享序列，也不需要跨表比较。事件行只由 `create_task`、`transition`、`attach_result` 在同一写事务里追加；账本不提供修改或删除事件行的接口。

#### 5.2.4 `lead_triggers`

hub 给 lead session 的状态变化触发队列，一行一次待注入的唤醒；只记引用、类型和投递状态，不重复存原文或结果。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `seq` | `Seq`（`INTEGER`） | 主键、自增；本表内递增，投递顺序 | 无 |
| `user_task_id` | `UserTaskId`（`INTEGER`） | 非空，外键 `user_tasks(user_task_id)`；触发所属用户任务 | 无 |
| `task_id` | `TaskId`（`INTEGER`） | 非空，外键 `tasks(task_id)`；触发所属 worker 子任务 | 无 |
| `kind` | `str`（`TEXT`） | `task_done` / `task_failed` / `task_cancelled` / `awaiting_decision` | 无 |
| `at` | `Timestamp`（`TEXT`） | 生成时间 | 无 |
| `delivered_at` | `Timestamp \| None`（`TEXT`） | lead 注入适配器把触发交给对应 lead 注入插件并取得 `accepted` / 写入的时间；`None` 表示待投递。它不是模型已处理时间 | `None` |

约束：

- `task_done` / `task_failed` / `task_cancelled` 在 worker 子任务进入终态时由调度核心调用 `append_lead_trigger` 生成；`awaiting_decision` 在出现权限请求（DSH `approval/request`、Claude `can_use_tool`）或原生提问（DSH `user-question/ask`、Claude `AskUserQuestion`）待决策时由调度核心生成。用户任务登记、更新本身不生成触发。
- `lead_triggers` 的 `seq` 只在本表递增；账本按 `seq` 升序取待投递行。
- 调度核心经 lead 注入适配器把 `LeadNotice` 渲染成 `LeadInjection` 并交给对应插件；插件 accepted 或写入后调度核心才调 `mark_lead_trigger_delivered`。`accepted` 只表示已进入 lead 队列 / 已写入传输层，不等待模型处理，也没有处理确认；`unavailable` 时触发留在队列。插件侧按 `trigger_seq` 去重，账本不重试、不删除触发。
- 用户任务进入 `done` / `cancelled` 后，该用户任务未投递的触发不再投递；账本不删除这些行，由 `pending_lead_triggers` 过滤掉（见 5.8）。
- 触发只面向 lead session，不用于 worker 间通信。
- 表上没有 `(task_id, kind)` 唯一约束；C7 的「至多一条」由调度核心的生成逻辑保证，账本只记录每次 `append_lead_trigger` 调用。

### 5.3 索引

索引严格按 [datatype.md](../datatype.md) 4.6：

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

后三条索引属于 `agents` 表，由共享打开流程创建，语义归注册表文档；其中 `ix_agents_profile_workspace_state` 支撑调度核心按同 profile、同 workspace 找空闲 / 休眠 worker。账本的 `page` 使用 `ix_tasks_updated` / `ix_tasks_state_updated` / `ix_tasks_user_task` / `ix_tasks_assignee_state`；`events` 使用 `ix_task_events_task_seq`；`pending_lead_triggers` 使用 `ix_lead_triggers_pending`。

### 5.4 事务、连接与写锁

- **一次写接口调用 = 一个写事务**。先做不依赖数据库的参数校验，再在共享写锁内 `BEGIN IMMEDIATE`；读当前行、校验状态与关系、写表、`COMMIT`。任何一步失败都 `ROLLBACK`，不允许只写一半。
- **一次读接口调用 = 一个读事务**。多语句读在同一只读快照里完成；不同接口调用之间不保证原子，调用方按「可能略旧」处理。
- **写锁**：账本与注册表共用同一把进程内写锁/同一条写连接，写事务严格串行；只读连接不阻塞写。`busy_timeout_ms` 到点仍拿不到锁就返回 `unavailable`，不无限等待。
- **自增序号**：每个追加表的主键由 SQLite 分配；`task_events.seq` 与 `lead_triggers.seq` 各自只在本表内递增，调用方不得自带序号。事务回滚后不留下行；不保证序号连续，也绝不把两张表的 `seq` 互相比较。
- **事务内不等待外部动作**：不 `sleep`、不做长轮询、不调用 worker 适配器 / lead 注入适配器、不调用调度核心或注册表；等待与唤醒是 MCP 工具面 / 调度核心的职责。
- **提交后再写审计**：账本审计记录在 `COMMIT` 成功后投递；投递失败不回滚业务数据，也不改变返回值。
- **崩溃恢复**：进程崩溃后由 SQLite 按 WAL 自动回滚未提交事务；账本打开时不做业务状态修复，hub 启动恢复由装配层 / 调度核心经既有接口完成（见 5.1、9.5）。
- **只读连接**：读接口从只读连接池借连接，用完归还；外部只读客户端不经过账本的连接池，也不参与账本事务。

### 5.5 时间、枚举、JSON 与配额

- **时间**：一律用 ISO 8601 UTC 毫秒字符串，形如 `2026-12-12T10:21:33.512Z`；只接受带 `Z` 的 UTC 值，拒绝本地时间、无时区或格式不一致的输入（`invalid_argument`）。`open_user_task` 与 `finish_user_task` 没有 `at` 参数，取调用时的 UTC 毫秒时间；`create_task` 的 `at` 为空时取当前时间。
- **时间关系**：`tasks.deadline` 必须晚于创建时间；`transition` 的 `at` 与 `attach_result` 首次完成时的 `at` 不得早于任务当前 `updated_at`（等于允许）；重复提交的幂等分支不因 `at` 更晚或更早而改写已完成的 `updated_at`（见 7.6、5.9）。
- **枚举**：按小写字符串存（`queued`、`open`、`task_done` 等），不存 Python 枚举名；写入前校验枚举值，非法值返回 `invalid_argument`。
- **JSON**：`capabilities`、`result_refs`、`result_usage` 以 JSON 文本存列；序列化用键排序、无多余空格、`ensure_ascii=False` 的规范形式；元组与数组互转。账本读写时使用同一规范形式，结果幂等比较也基于它。
- **配额**：写入前按 UTF-8 字节数校验，不依赖数据库字符长度函数；超限返回 `invalid_argument`，不静默截断。

| 字段 | 上限 | 超限行为 |
| --- | --- | --- |
| `UserTask.request` | 不设业务上限 | 不摘要、不截断；类型错或空串返回 `invalid_argument`；SQLite 存储失败返回 `unavailable` |
| `TaskSpec.goal` | 8 KiB | `invalid_argument` |
| `TaskSpec.acceptance` | 2 KiB | `invalid_argument` |
| `TaskSpec.workspace` | 4096 B | `invalid_argument` |
| `TaskEvent.cause` | 512 B | `invalid_argument` |
| `TaskResult.summary` | 16 KiB | `invalid_argument`；`done` 时必须非空 |
| `TaskResult.refs` | 32 项、每项 256 B | `invalid_argument`；空证据写 `[]` |
| `TaskFilter.limit` | 1..200 | 夹到边界；MCP 工具面可先按 mcp.md 对越界参数返回 `invalid_argument` |
| `pending_lead_triggers.limit` | 1..200，默认 50 | 夹到边界（本文件 low design 补充） |

`TaskResult.usage` 的值必须是非负整数、键必须是字符串；不设业务大小上限。`TaskSpec.worker` 必须是非空字符串；`TaskSpec.goal` 与 `TaskSpec.acceptance` 必须是字符串；`TaskSpec.workspace` 必须是非空绝对路径字符串。`events` 本期不设返回条数上限（见 12.4）。

### 5.6 错误映射

账本只使用 top_design 4.6 的错误码，不发明新码。

| 错误码 | 账本触发点 | 调用方处理 |
| --- | --- | --- |
| `invalid_argument` | 参数类型错、缺失或为空、枚举非法、配额超限、时间格式错、`deadline` 不晚于创建时间、`at` 早于 `updated_at`、`spec.workspace` 不是非空绝对路径或超 4096 B、游标无法解码、`outcome` 不是 `done` / `cancelled`、任务不归属所给用户任务（见 7.11）、`meta` 缺 `trace_id` / `actor` | 修参数后重试；不要用同参数循环重试 |
| `not_found` | 需要目标行才能继续但 `user_task_id` / `task_id` / `lead_triggers.seq` 不存在 | 用 `user_task` / `task` / `page` 刷新；不要凭空造号 |
| `conflict` | 用户任务仍有 `queued` / `running` / `blocked` 子任务；用户任务已是另一个终态；用户任务不是 `open` 时建任务或写触发；非法状态迁移、终态再迁移、同态迁移、`transition` 指向 `done`；C2 唯一索引冲突；`attach_result` 的 actor 不是当前持有者、任务不在 `running`、已完成但结果不同 | 刷新状态、换目标或先处理活动子任务；不要循环重试 |
| `unavailable` | 共享存储打不开或已关闭、写锁等待超时、磁盘满、IO 失败、库损坏、`quick_check` 失败、schema 版本不认、SQLite 拒绝存储完整 `request`（不静默裁剪）、只读连接池耗尽 | 退避重试；启动期失败按启动错误处理，不删库重建 |
| `internal` | 未预期异常；通过前面校验后仍命中 CHECK / 外键等内部不变量（属于实现缺陷） | 带 `trace_id` 报给 lead，查日志与审计 |

补充映射：

- SQLite 写锁超时、IO 错误、磁盘满、库损坏、schema 版本不符 → `unavailable`。
- `ux_tasks_active_assignee` 唯一约束冲突 → `conflict`（C2）。
- 外键缺失 → 若已在前一步校验中检查则按 `not_found`；未预料的外键错误按 `internal`。
- CHECK 约束失败 → 若参数校验完整应到不了数据库；到达时按 `internal`，不伪装成用户参数错误。
- 用户任务原文过大时，绝不截断：参数本身的类型/空串按 `invalid_argument`，写入时 SQLite 的存储拒绝（含单值长度上限 `SQLITE_TOOBIG`）按 `unavailable`。
- 账本不产生 `denied` 与 `timeout`：角色/可见性由 MCP 工具面校验，超时由调度核心与 worker 适配器处理，账本没有长轮询。
- `TaskSpec.workspace` 的允许根目录校验不在账本内：账本只校验非空、绝对路径与长度，MCP 工具面按 hub 配置的允许根目录校验，调度核心再校验 workspace 与 worker 会话绑定一致。

### 5.7 状态机与硬约束

用户任务状态：

| 当前状态 | 允许的下一状态 | 触发 | 说明 |
| --- | --- | --- | --- |
| 无（新建） | `open` | `open_user_task` | 登记后即为 `open`；不生成 lead 触发 |
| `open` | `done` / `cancelled` | `finish_user_task` | 必须先没有 `queued` / `running` / `blocked` 子任务 |
| `done` / `cancelled` | 无 | — | 终态不再迁移；同一 outcome 重复提交按幂等成功处理 |

worker 子任务状态与允许的迁移：

| 当前状态 | 允许的下一状态 | 触发者 | 说明 |
| --- | --- | --- | --- |
| 无（新建） | `queued` | `create_task` | 建任务即入队，`assignee = None`、`attempts = 0` |
| `queued` | `running` | 调度核心 `transition` | 校验通过并占用 worker；`assignee` 必填，`attempts` 加一 |
| `queued` | `failed` | 调度核心 `transition` | 截止时间到期等；此时 `assignee` 为 `None` |
| `queued` | `cancelled` | 调度核心（lead 取消） | 尚无执行者 |
| `running` | `blocked` | 调度核心 `transition` | 权限 / 原生提问超时按拒绝并结束 worker runtime 后；保留当前 `assignee` |
| `running` | `failed` | 调度核心 `transition` | 轮次失败、worker 无法恢复、runtime 丢失、截止时间到期、hub 重启 |
| `running` | `cancelled` | 调度核心（lead 取消） | 撤回任务 |
| `running` | `done` | 仅 `attach_result` | 结果、状态与事件同一事务写入；`transition` 不接受 `to_state = done` |
| `blocked` | `queued` | 调度核心 `transition` | 账本保留的迁移边；本期没有工具触发、调度核心不调用，lead 以新的 `task.assign` 重新派发；清空 `assignee` |
| `blocked` | `failed` | 调度核心 `transition` | 截止时间到期、worker 无法恢复、hub 重启 |
| `blocked` | `cancelled` | 调度核心（lead 取消） | 撤回或放弃 |
| `done` / `failed` / `cancelled` | 无 | — | 终态不可迁移；C1 |

硬约束与规则：

- **C1：一个 `task_id` 只有一个终态**。终态没有出边；对终态任务做任何 `transition` 返回 `conflict`。`attach_result` 只在 `running → done` 时写入；同一任务已 `done` 且同一 worker 重复提交同一结果时只返回首次完成事件，不产生第二个终态。
- **C2：一个 Agent 同时最多持有一个 `running` 或 `blocked` 任务**。由 `ux_tasks_active_assignee` 部分唯一索引兜底；更新撞索引时返回 `conflict` 并回滚，不做自动排队。
- **完成只走 `attach_result`**。`transition` 拒绝 `to_state = done`，避免出现「状态是 `done` 但没有结果」的任务；`running → done` 只在 `attach_result` 中发生。
- **轮次结束不等于完成**。worker 的 SDK 轮次结束不会自动调用 `attach_result`，也不会把任务改成 `done`；调度核心按轮次结果与超时规则决定调用 `transition` 置 `failed` / `blocked`，或保持任务等待；完成只能由 worker 的 `task.complete` 经 `attach_result` 落入。
- **同态迁移不允许**。`transition` 的 `to_state` 等于当前状态时返回 `conflict`，不写任务事件；派发失败留下的 `queued` 不通过重复 `transition(queued)` 记录。
- **`assignee` 规则**：进入 `running` 时 `assignee` 必填；`blocked` 沿用当前 `assignee`；若启用保留边 `blocked → queued` 则清空 `assignee`；进入终态时保留原持有者，便于事后归因。`running` / `blocked` 必须有 `assignee` 由数据库 CHECK 兜底。
- **`attempts` 规则**：只在进入 `running` 时加一；`blocked → queued` 不增加；`attempts` 是「进入 running 的次数」，不是派发重试次数（派发重试由调度核心另记）。
- **`transition` 不触及其他部件**：不写 `lead_triggers`、不修改 `agents`、不释放注册表占用、不结束 worker runtime；这些动作分别由调度核心调用 `append_lead_trigger`、注册表接口与 worker 适配器完成。
- **hub 重启**：账本不在打开时自行改状态；装配层 / 调度核心对上一运行 `running` / `blocked` 的任务逐条调用 `transition(failed)` 与 `append_lead_trigger(task_failed)`，终态任务保留原 `assignee`；`queued` 任务不自动派发，休眠 worker 与未投递触发保留（见 5.1、9.5）。

### 5.8 lead 触发队列语义

- 账本不在 `transition` 或 `attach_result` 内自动写触发；调度核心在 worker 子任务进入终态（`done` / `failed` / `cancelled`）或出现待决策时调用 `append_lead_trigger`，账本只记录这一次调用。C7 的「至多一条」由调度核心保证。
- `append_lead_trigger` 只在用户任务仍为 `open` 时生成；用户任务已 `done` / `cancelled` 时返回 `conflict`。
- `pending_lead_triggers` 只返回 `delivered_at IS NULL` 且所属用户任务仍为 `open` 的行，按 `seq` 升序取前 `limit` 条；用户任务结束后未投递的行保留在表中，但不再返回、不再投递。
- `mark_lead_trigger_delivered` 只由调度核心在 lead 注入适配器返回 `accepted`（插件已接受 / 已写入）后调用；账本只填 `delivered_at`，不检查用户任务当前状态，也不调用 lead 注入插件、不重试。
- `delivered_at` 只表示插件已接受或已写入，不表示模型已处理；没有处理确认，也没有忙碌冲突语义。插件不可用或未连接时触发留在队列，`accepted` 之后不重试。
- `append_lead_trigger` 的 `kind` 与任务当前状态的对应（终态三种 / 待决策）由调度核心保证；账本校验 `kind` 属于四种枚举值、任务存在且归属匹配，但不校验该对应关系，也不阻止同一任务的重复触发行。
- 触发的载荷（`LeadNotice`）由调度核心从 `user_tasks.request`、`Task` 与 `TaskResult` 组装，账本只提供这三个查询与 `LeadTrigger` 行，不在 `lead_triggers` 中重复存原文或结果。

### 5.9 分页、游标与幂等语义

**分页**：

- `page` 按 `updated_at DESC, task_id DESC` 排序；`filter.state` / `filter.worker` / `filter.user_task_id` 之间是 AND；`filter.worker` 匹配 `tasks.assignee`（不匹配 `tasks.worker` 点名目标）。
- 取 `limit + 1` 行判断是否还有下一页；返回前丢掉多出的一行，有更多时以最后一行的 `(updated_at, task_id)` 编码 `next_cursor`，否则 `next_cursor = None`。
- 游标对调用方不透明，由账本编码（编码格式是内部约定）；无法解码的游标返回 `invalid_argument`。翻页时 `state` / `worker` / `user_task_id` 必须与首页一致，账本不校验游标是否来自同一组过滤条件。
- 翻页不是快照：两次查询之间任务状态变化会改变 `updated_at`，同一条任务可能移到下一页或已读页；需要稳定快照时调用方应一次取够或重新查询。
- `filter.user_task_id` 指向不存在的用户任务时返回空页，不报 `not_found`。

**`events` 增量**：

- 返回 `task_events` 中 `task_id = ?` 且 `seq > since_seq` 的行，按 `seq` 升序。
- `seq` 只在本表递增；调用方用上一批最后一条的 `seq` 作为下一次的 `since_seq`，不能把 `lead_triggers.seq` 当作同一序列。
- 任务不存在或没有迁移事件时返回空元组，不报 `not_found`。本期不设返回条数上限（见 12.4）。

**自然幂等**：

- `finish_user_task`：用户任务已是同一终态时返回 `Ack(ok=true)`，不写库、不写审计；已是另一终态时返回 `conflict`；仍为 `open` 且有活动子任务时返回 `conflict`。
- `attach_result`：任务已 `done`、`meta.actor` 等于当前 `assignee`、本次 `summary` / `refs` / `usage` 与已存结果逐字段等价时，返回该任务首次的 `done` 事件，不写库、不写审计；结果不同或 actor 不同返回 `conflict`。已处 `failed` / `cancelled` 的任务返回 `conflict`。MCP 的 `task.complete` 对同一 worker 已完成任务在工具面直接按幂等成功短路、不调用本接口；这里的等价判定只在直接内部调用时生效，不改变 mcp.md 的幂等成功口径。
- `mark_lead_trigger_delivered`：触发已有 `delivered_at` 时返回 `Ack(ok=true)`，保留首次时间、不写库、不写审计；`seq` 不存在返回 `not_found`。
- **其余写接口不做请求键去重**：`open_user_task`、`create_task`、`append_lead_trigger` 每次调用都会插入新行；`transition` 重复同一迁移会因状态已变或终态而返回 `conflict`。`meta.client_request_id` 的跨接口去重由 MCP 工具面处理（见 13.2）。

## 6. 身份与权限

账本不认证、不授权，只信任进程内调用方传入的 `RequestMeta`；它的防御性校验只针对数据约束，不替代 MCP 工具面的角色矩阵与可见性规则。

| 接口 | 账本的数据约束检查 | 失败码 |
| --- | --- | --- |
| `open_user_task` / `finish_user_task` / `create_task` / `transition` / `append_lead_trigger` / `mark_lead_trigger_delivered` | 校验 `meta.trace_id` 与 `meta.actor` 非空；不校验角色 | `invalid_argument` |
| `attach_result` | `meta.actor` 必须等于当前 `tasks.assignee`；已完成任务重复提交还要求 actor 相同 | `conflict` |
| `user_task` / `task` / `result` / `events` / `page` / `pending_lead_triggers` | 不校验角色；不接收 `meta` | 无（参数类型错为 `invalid_argument`） |

其他边界：

- **角色**：`user_task.open`、`task.assign`、`user_task.finish`、`task.cancel` 等由 MCP 工具面按连接身份 `lead` / `worker` 拒绝越权（`denied`）；`attach_result` 的 worker 归属由 MCP `task.complete` 先校验，账本再以 `meta.actor = assignee` 兜底。
- **可见性**：worker 只能查自己持有的任务、只能看自己的待决策，由 MCP 工具面强制；账本读接口按入参返回，不按角色过滤。
- **只在本机进程内使用**：账本不监听端口、不暴露 MCP 工具；Agent 不能经 hub 接口绕过 MCP 角色检查直接写库。
- **文件权限**：状态目录 `0700`，库文件与 `-wal` / `-shm` 文件 `0600`；库里有用户任务原文、任务目标与结果摘要，按敏感数据对待。外部只读客户端只能只读打开。
- **SQL 注入**：所有值走参数绑定；表名、列名、排序方向来自代码常量，不接受调用方拼接。
- **日志**：只记 `user_task_id`、`task_id`、`seq`、行数与错误码；不把 `request`、`goal`、`acceptance`、`summary`、`refs`、`cause` 正文打进日志。
- **不加密**：SQLite 文件不加密；需要静态加密时使用文件系统或磁盘层，不在账本内做。
- **`meta` 字段**：账本只看 `trace_id` 与 `actor`；`client_request_id` 由 MCP 工具面用于去重，账本不持久化它。

## 7. 接口规格

约定：`meta` 是 top_design 5.3 的 `RequestMeta`，账本只用 `trace_id` 与 `actor`。所有写接口在一个写事务里提交后返回，没有异步回调；所有读接口在一个只读快照里完成，不写审计。返回类型不是 `Ack` 的接口在失败时抛 `LedgerError`（内含 `ErrorEnvelope`）；返回 `Ack` 的 `finish_user_task` 与 `mark_lead_trigger_delivered` 把失败放进 `Ack.error` 且 `ok = false`。`user_task` / `task` / `result` 对「不存在」返回 `None`，`events` 返回空元组，`page` 返回空页，不把这些当成错误。下面每个接口列参数、返回、错误与备注。

### 7.1 open_user_task

```python
open_user_task(request: str, meta: RequestMeta) -> UserTask
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `request` | `str` | 用户任务完整原文；不摘要、不截断 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方；写接口必备 | 无 |

**返回**：`UserTask`，字段按 top_design 5.8；`state = open`，`created_at = updated_at =` 调用时的 UTC 毫秒时间，`request` 原样保存并返回。

**错误**：

- `invalid_argument`：`request` 不是字符串或为空串；`meta` 缺 `trace_id` / `actor`。
- `unavailable`：共享存储不可用、写锁超时、IO 或存储失败（包括 SQLite 拒绝存储完整原文）；不截断原文。
- `internal`：未预期异常。

**备注**：

- 一个写事务只插入 `user_tasks`；不写 `task_events` 或 `lead_triggers`，不触发 lead，也不创建任何子任务。
- `request` 完整保存；账本不做摘要、不截断、不做规范化。空串在参数校验阶段拒绝。
- 不在账本内按 `client_request_id` 去重；重复调用会新建一行，去重由 MCP 工具面处理（见 5.9、13.2）。
- `user_task_id` 由 SQLite 自增分配，调用方不得提供；角色校验由 MCP 工具面完成（worker 调用返回 `denied`）。

### 7.2 finish_user_task

```python
finish_user_task(user_task_id: UserTaskId, outcome: UserTaskState, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `user_task_id` | `UserTaskId` | 要结束的用户任务 | 无 |
| `outcome` | `UserTaskState` | 终态；只接受 `done` 或 `cancelled` | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方；写接口必备 | 无 |

**返回**：`Ack`；成功时 `ok = true`、`error = None`。

**错误**：

- `invalid_argument`：`user_task_id` 不是正整数；`outcome` 不是 `done` / `cancelled`；`meta` 缺 `trace_id` / `actor`。
- `not_found`：用户任务不存在。
- `conflict`：仍有 `queued` / `running` / `blocked` 子任务；或用户任务已以另一个 outcome 结束。
- `unavailable` / `internal`：共享存储或未预期异常。

**备注**：

- 一个写事务：读用户任务当前状态 → 若已有终态，同一 outcome 走幂等成功、不同 outcome 返回 `conflict` → 若为 `open`，统计该用户任务下 `queued` / `running` / `blocked` 子任务数量，非零返回 `conflict` → 否则更新 `user_tasks.state = outcome` 与 `updated_at` → 提交。
- 成功结束只改 `user_tasks`；不取消、不修改子任务，不删除也不标记 `lead_triggers`。该用户任务未投递的触发仍留在表中，但被 `pending_lead_triggers` 过滤掉（见 5.8）。
- 同一 outcome 重复提交返回 `Ack(ok=true)`，不写库、不写审计；这是 C5 在本接口上的自然幂等。
- 结束后再对这个用户任务调用 `create_task` 返回 `conflict`；`append_lead_trigger` 也返回 `conflict`。
- 用户任务结束本身不生成 lead 触发。

### 7.3 user_task

```python
user_task(user_task_id: UserTaskId) -> UserTask | None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `user_task_id` | `UserTaskId` | 要查的用户任务 | 无 |

**返回**：`UserTask | None`；不存在返回 `None`，不抛 `not_found`。`request` 返回完整原文。

**错误**：

- `invalid_argument`：`user_task_id` 不是正整数。
- `unavailable` / `internal`：共享存储或未预期异常。

**备注**：只读一个快照；不读子任务、结果或事件，不写审计。需要子任务时另调 `page` 或 `task`。

### 7.4 create_task

```python
create_task(user_task_id: UserTaskId, spec: TaskSpec, meta: RequestMeta,
            at: Timestamp | None = None) -> Task
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `user_task_id` | `UserTaskId` | 所属用户任务 | 无 |
| `spec` | `TaskSpec` | 任务描述；字段见 top_design 5.10，下文拆列 | 无 |
| `spec.goal` | `str` | 任务目标；UTF-8 ≤ 8 KiB | 无 |
| `spec.acceptance` | `str` | 验收标准；UTF-8 ≤ 2 KiB | 无 |
| `spec.deadline` | `Timestamp` | 截止时间；必须晚于创建时间 | 无 |
| `spec.workspace` | `WorkspacePath` | lead 传入并经校验的绝对工作目录；UTF-8 ≤ 4096 B | 无 |
| `spec.worker` | `str` | lead 点名的在册 worker 名或 hub 配置中的 worker profile 名，保留原样 | 无 |
| `spec.capabilities` | `tuple[Capability, ...]` | 任务要求的能力标签 | `()` |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |
| `at` | `Timestamp \| None` | 创建时间；空表示当前 UTC 毫秒时间 | `None` |

**返回**：`Task`，字段按 top_design 5.11；`state = queued`、`assignee = None`、`attempts = 0`、`created_at = updated_at =` 创建时间；`task_id` 由 SQLite 自增分配；三个 `result_*` 列为 `NULL`。

**错误**：

- `invalid_argument`：`user_task_id` 不是正整数；`spec` 字段类型错或超配额；`spec.worker` 为空或不是字符串；`spec.workspace` 为空、不是绝对路径或超 4096 B；`deadline` 不晚于创建时间；`at` 时间格式错；`meta` 缺 `trace_id` / `actor`。
- `not_found`：`user_task_id` 对应的用户任务不存在。
- `conflict`：用户任务不是 `open`（已 `done` / `cancelled`）。
- `unavailable` / `internal`：共享存储或未预期异常。

**备注**：

- 一个写事务：校验用户任务存在且 `open` → 插入 `tasks`（写入 `goal` / `acceptance` / `deadline` / `workspace` / `worker` / `capabilities`、`state = queued`、`assignee = NULL`、`attempts = 0`、`created_at = updated_at =` 创建时间）→ 插入 `task_events`（`from_state = NULL`、`to_state = queued`、`cause = "created"`、`at = 创建时间`，`seq` 由本表自增）→ 提交。
- 不派发、不占用 worker、不写 `lead_triggers`、不调用调度核心；任务停在 `queued` 由调用方后续提交调度。
- `spec.worker` 原样保存，不在账本里解析为在册 worker 或 profile；`spec.workspace` 原样保存，允许根目录校验由 MCP 工具面完成（见 5.2.2）；`capabilities` 按 5.5 规范化。
- 不按 `client_request_id` 去重；重复调用会建出多个任务。
- `at` 为空时用当前 UTC 毫秒时间；非空时同时作为任务创建时间与首条事件的 `at`。

### 7.5 transition

```python
transition(task_id: TaskId, to_state: TaskState, cause: str, at: Timestamp,
           meta: RequestMeta, assignee: AgentId | None = None) -> TaskEvent
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要推进的任务 | 无 |
| `to_state` | `TaskState` | 目标状态 | 无 |
| `cause` | `str` | 一句话原因；UTF-8 ≤ 512 B，进 `task_events` | 无 |
| `at` | `Timestamp` | 发生时间；不得早于任务当前 `updated_at` | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |
| `assignee` | `AgentId \| None` | `to_state = running` 时必填；其他状态必须为 `None` | `None` |

**返回**：`TaskEvent`，字段按 top_design 5.13；含本次 `seq`、`from_state`、`to_state`、`cause`、`at`。

**错误**：

- `invalid_argument`：`task_id` 不是正整数；`to_state` 非法；`cause` 类型错或超 512 B；`at` 格式错或早于任务当前 `updated_at`；`to_state = running` 缺 `assignee`，或进入其他状态时传了非空 `assignee`；`meta` 缺 `trace_id` / `actor`。
- `not_found`：任务不存在。
- `conflict`：5.7 迁移表不允许的迁移；终态再迁移；同态迁移；`to_state = done`（只能由 `attach_result` 完成）；C2 唯一索引冲突。
- `unavailable` / `internal`：共享存储或未预期异常。

**备注**：

- 一个写事务：按 `task_id` 读当前行 → 用 5.7 的迁移表校验 `current_state → to_state`，并校验 `to_state ≠ done`、时间不倒退、C1 与 `assignee` 规则 → 更新 `tasks`（新状态、按 5.7 处理 `assignee`、进入 `running` 时 `attempts` 加一、`updated_at = at`）→ 追加 `task_events`（`from_state =` 当前状态、`to_state`、`cause`、`at`，`seq` 由本表自增）→ 提交。
- 返回的 `TaskEvent` 就是刚写入的事件行；C2 由 `ux_tasks_active_assignee` 兜底，撞索引时返回 `conflict` 并回滚。
- 不写 `lead_triggers`、不修改 `agents`、不释放注册表占用、不结束 worker runtime；进入终态后的触发由调度核心调用 `append_lead_trigger`。
- `to_state = running` 的 `assignee` 是否在册、能力是否覆盖由调度核心校验；账本只校验非空与 C2。
- 同态迁移不写事件、不更新 `updated_at`，直接返回 `conflict`；派发失败与重试不通过重复 `transition(queued)` 记录。

### 7.6 attach_result

```python
attach_result(result: TaskResult, meta: RequestMeta, at: Timestamp) -> TaskEvent
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `result` | `TaskResult` | 结果本体；字段见 top_design 5.14，下文拆列 | 无 |
| `result.task_id` | `TaskId` | 要交付的任务 | 无 |
| `result.summary` | `str` | 结果摘要；UTF-8 ≤ 16 KiB 且非空 | 无 |
| `result.refs` | `tuple[str, ...]` | 交付证据；最多 32 项、每项 256 B | `()` |
| `result.usage` | `dict[str, int] \| None` | token 或调用次数等用量 | `None` |
| `meta` | `RequestMeta` | 追踪号与交结果的 worker；`actor` 必须是当前 `assignee` | 无 |
| `at` | `Timestamp` | 交结果时间 | 无 |

**返回**：`TaskEvent`，字段按 top_design 5.13；正常交付为 `running → done` 的事件；幂等命中时返回该任务已有的 `to_state = done` 事件。

**错误**：

- `invalid_argument`：`result.task_id` 不是正整数；`summary` 类型错、为空或超 16 KiB；`refs` 类型错、项数超 32 或单项超 256 B；`usage` 类型错、值不是非负整数；`at` 格式错（首次完成时还要求不早于任务当前 `updated_at`）；`meta` 缺 `trace_id` / `actor`。
- `not_found`：任务不存在。
- `conflict`：`meta.actor` 不是当前 `assignee`；任务不是 `running` 且不是「同一 actor 已完成并提交同一结果」；任务已是 `failed` / `cancelled`；任务已 `done` 但本次结果与已存结果不同。
- `unavailable` / `internal`：共享存储或未预期异常。

**备注**：

- 正常路径在一个写事务里：读任务当前行 → 校验 `meta.actor = tasks.assignee` 且 `state = running` → 更新 `tasks` 的 `state = done`、`result_summary`、`result_refs`、`result_usage`、`updated_at = at`（保留 `assignee`）→ 追加 `task_events`（`from_state = running`、`to_state = done`、`cause = "result_attached"`、`at`，`seq` 由本表自增）→ 提交。结果、状态与事件不会出现只写一半。
- **幂等**：任务已 `done` 且 `meta.actor = assignee` 时，比较本次 `summary` / `refs` / `usage` 与 `tasks` 中的 `result_summary` / `result_refs` / `result_usage`（按 5.5 的规范形式逐字段等价）；相同则返回该任务已有的 `done` 事件，不写库、不写审计；不同则返回 `conflict`。`at` 在幂等分支只校验格式，不改写首次完成时间。
- 任务处于 `failed` / `cancelled` 时不能交结果；任务处于 `queued` / `blocked` 时不能直接完成，必须回到 `running` 后才能交付。
- 只有 `done` 时三个 `result_*` 非空（`result_usage` 可为 `NULL`）；`result_summary` 必须非空。结果只写 `tasks`，不另建行；`result()` 直接读这三列。
- `attach_result` 不写 `lead_triggers`；完成后由调度核心按 C7 调用 `append_lead_trigger`。

### 7.7 task

```python
task(task_id: TaskId) -> Task | None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要查的任务 | 无 |

**返回**：`Task | None`；不存在返回 `None`。`Task` 含 `spec`、`state`、`assignee`、`attempts`、`created_at`、`updated_at` 与 `user_task_id`，不含结果字段。

**错误**：

- `invalid_argument`：`task_id` 不是正整数。
- `unavailable` / `internal`：共享存储或未预期异常。

**备注**：只读一个快照，不读结果与事件，不写审计。结果另调 `result`，事件另调 `events`。

### 7.8 result

```python
result(task_id: TaskId) -> TaskResult | None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要取结果的任务 | 无 |

**返回**：`TaskResult | None`。只有任务 `state = done` 时返回 `TaskResult`（`task_id`、`summary`、`refs`、`usage`，字段按 top_design 5.14）；任务不存在、未完成或已 `failed` / `cancelled` 都返回 `None`。

**错误**：

- `invalid_argument`：`task_id` 不是正整数。
- `unavailable` / `internal`：共享存储或未预期异常。

**备注**：只读 `tasks` 一行的状态与三个 `result_*` 列，不写审计、不改状态；不返回 `not_found`。结果摘要最长 16 KiB，账本不替调用方截断。

### 7.9 events

```python
events(task_id: TaskId, since_seq: Seq = 0) -> tuple[TaskEvent, ...]
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要查的任务 | 无 |
| `since_seq` | `Seq` | 只返回 `seq > since_seq` 的事件；按本表 `task_events.seq` 比较 | `0` |

**返回**：按 `task_events.seq` 升序的 `TaskEvent` 元组；任务不存在或没有匹配事件时返回空元组。返回全部匹配行，本期不设条数上限。

**错误**：

- `invalid_argument`：`task_id` 不是正整数；`since_seq` 不是非负整数。
- `unavailable` / `internal`：共享存储或未预期异常。

**备注**：只读一个快照，不写审计；不报 `not_found`。`seq` 只与 `task_events` 本表比较，不能与 `lead_triggers.seq` 或任务号比较；调用方用最后一条的 `seq` 续取。

### 7.10 page

```python
page(filter: TaskFilter) -> TaskListPage
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `filter` | `TaskFilter` | 查询条件；字段见 top_design 5.16，下文拆列 | 无 |
| `filter.state` | `TaskState \| None` | 只看某个状态 | `None` |
| `filter.worker` | `AgentId \| None` | 只看 `assignee` 等于该 worker 的任务 | `None` |
| `filter.user_task_id` | `UserTaskId \| None` | 只看某个用户任务下的子任务 | `None` |
| `filter.limit` | `int` | 每页条数，1..200；越界夹到边界 | `50` |
| `filter.cursor` | `str \| None` | 上一页返回的 `next_cursor`，首页为 `None` | `None` |

**返回**：`TaskListPage`，字段按 top_design 5.17；`tasks` 按 `updated_at DESC, task_id DESC` 排序，`next_cursor` 为不透明字符串，没有更多时为 `None`。

**错误**：

- `invalid_argument`：`filter.state` 非法；`filter.user_task_id` 不是正整数；`filter.worker` 不是字符串或 `None`；`filter.limit` 不是整数；`filter.cursor` 无法解码。
- `unavailable` / `internal`：共享存储或未预期异常。

**备注**：

- 过滤条件为 AND；`worker` 只匹配 `tasks.assignee`，不匹配 `tasks.worker` 点名目标。取 `limit + 1` 行判断是否还有下一页，返回前丢掉多出行并编码 `next_cursor`。
- 用户任务不存在时返回空页，不报 `not_found`。翻页不保证跨调用快照一致；游标不携带过滤条件，调用方应保持过滤条件一致。
- `limit` 按 top_design 9 在账本层夹到 1..200；MCP 工具面可按 mcp.md 对越界参数先返回 `invalid_argument`，账本仍做边界兜底。
- 只读，不写审计；`Task` 快照不含结果字段，需要结果时按 `task_id` 另调 `result`。

### 7.11 append_lead_trigger

```python
append_lead_trigger(user_task_id: UserTaskId, task_id: TaskId,
                    kind: LeadTriggerKind, at: Timestamp,
                    meta: RequestMeta) -> LeadTrigger
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `user_task_id` | `UserTaskId` | 触发所属用户任务 | 无 |
| `task_id` | `TaskId` | 触发所属 worker 子任务 | 无 |
| `kind` | `LeadTriggerKind` | `task_done` / `task_failed` / `task_cancelled` / `awaiting_decision` | 无 |
| `at` | `Timestamp` | 生成时间 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

**返回**：`LeadTrigger`，字段按 top_design 5.24；`seq` 由 `lead_triggers` 表自增分配，`delivered_at = None`。

**错误**：

- `invalid_argument`：`user_task_id` / `task_id` 不是正整数；`kind` 不在四种取值内；`at` 格式错；`meta` 缺 `trace_id` / `actor`；任务的 `user_task_id` 与传入的 `user_task_id` 不匹配。
- `not_found`：用户任务或任务不存在。
- `conflict`：用户任务不是 `open`（已 `done` / `cancelled`）。
- `unavailable` / `internal`：共享存储或未预期异常。

**备注**：

- 一个写事务：读用户任务状态 → 读任务所属用户任务 → 校验用户任务 `open` 且任务归属一致 → 插入 `lead_triggers`（`delivered_at = NULL`、`seq` 由本表自增）→ 提交。不修改 `user_tasks`、`tasks` 或 `agents`。
- 用户任务登记与结束本身不生成触发；只有调度核心在 worker 子任务进入终态或出现待决策时调用本接口。C7 的「至多一条」由调度核心保证；账本不阻止重复触发行，也不校验 `kind` 与任务当前状态的对应关系。
- 不按 `client_request_id` 去重；不组装 `LeadNotice`、不调用 lead 注入插件。

### 7.12 pending_lead_triggers

```python
pending_lead_triggers(limit: int = 50) -> tuple[LeadTrigger, ...]
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `limit` | `int` | 最多返回条数；1..200，越界夹到边界 | `50` |

**返回**：`tuple[LeadTrigger, ...]`；只含 `delivered_at IS NULL` 且所属用户任务仍为 `open` 的行，按 `lead_triggers.seq` 升序；用户任务已结束的未投递行不返回。

**错误**：

- `invalid_argument`：`limit` 不是整数。
- `unavailable` / `internal`：共享存储或未预期异常。

**备注**：只读，不写审计、不修改 `delivered_at`；`seq` 只在本表内比较。返回的行由调度核心组装 `LeadNotice`，交给 lead 注入适配器渲染为 `LeadInjection` 并推给对应插件；插件返回 `accepted`（DSH）或通知已写入（Claude Code channel）后，再由调度核心调 `mark_lead_trigger_delivered`。`unavailable` 时触发保留，后续按 `seq` 重试。

### 7.13 mark_lead_trigger_delivered

```python
mark_lead_trigger_delivered(seq: Seq, at: Timestamp, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `seq` | `Seq` | 要标记的 `lead_triggers.seq` | 无 |
| `at` | `Timestamp` | lead 注入插件接受 / 写入本次触发的时间 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

**返回**：`Ack`；成功时 `ok = true`、`error = None`；已投递的重复调用同样返回成功。

**错误**：

- `invalid_argument`：`seq` 不是正整数；`at` 格式错；`meta` 缺 `trace_id` / `actor`。
- `not_found`：`seq` 对应的触发不存在。
- `unavailable` / `internal`：共享存储或未预期异常。

**备注**：

- 一个写事务：读该 `seq` 的 `delivered_at` → 不存在返回 `not_found` → 已非 `NULL` 时返回 `Ack(ok=true)`，保留首次时间、不写库、不写审计 → 否则把 `delivered_at` 设为 `at`、提交并写审计。
- 不检查用户任务当前状态；`delivered_at` 记录的是 lead 注入插件已接受 / 已写入的事实，不代表模型已处理，是否该投递由调度核心判断。账本不调用 lead 注入插件、不重试、不删除触发。
- 重复调用幂等成功。`at` 只在首次写入时生效；不校验 `at` 与触发生成时间的先后。

## 8. 调用时序

规则：

- 参与者取自 3 的结构：接口函数、共享写事务或读事务、目标表与审计日志；一次调用涉及的元素都画出。
- 每张图只画成功路径；非法参数、冲突、存储故障等分支写在 7 与 9，不塞进图。
- 每个图后用编号列表逐步说明；编号与图中 `autonumber` 一致，编号项数等于图中消息数，Note 不占编号。每步写清输入来自哪一步、处理与输出。

### 8.1 open_user_task

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP 工具面
    participant K as open_user_task
    participant W as write_tx
    participant U as user_tasks
    participant A as 审计日志

    C->>K: open_user_task(request, meta)
    K->>K: 校验 request 非空、meta 完整
    K->>W: begin_immediate()
    W->>U: INSERT request、state=open、created_at、updated_at
    U-->>W: user_task_id
    W-->>K: commit()
    K->>A: emit(AuditRecord(layer=ledger, kind=open_user_task))
    K-->>C: UserTask(user_task_id, request, open, ...)
```

1. 输入：MCP 工具面收到 lead 的 `user_task.open`，把 `request` 与 `meta` 交给 `open_user_task`；输出：调用进入账本。
2. 输入：第 1 步的 `request` 与 `meta`；处理：校验 `request` 是非空字符串、`meta` 有 `trace_id` 与 `actor`，不通过则在开事务前返回 `invalid_argument`；输出：校验通过。
3. 输入：第 2 步的校验结果；处理：在共享写锁内对写连接执行 `BEGIN IMMEDIATE`；输出：`WriteTx`。
4. 输入：第 3 步的写事务与第 1 步的 `request`；处理：向 `user_tasks` 插入完整原文、`state = open`、`created_at = updated_at =` 当前 UTC 毫秒时间；输出：待分配的 `user_task_id`。
5. 输入：第 4 步的插入；处理：SQLite 自增分配 `user_task_id`；输出：新编号。
6. 输入：第 3 步的事务与第 4、5 步的写入；处理：`COMMIT`；输出：提交成功。
7. 输入：第 6 步的提交结果与第 1 步的 `meta`；处理：投递 `AuditRecord(layer=ledger, kind=open_user_task)`；输出：审计入队。
8. 输入：第 4 至 6 步写入的行与第 5 步的编号；处理：组装 `UserTask`；输出：返回给 MCP 工具面。

### 8.2 finish_user_task

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP 工具面
    participant K as finish_user_task
    participant W as write_tx
    participant U as user_tasks
    participant T as tasks
    participant A as 审计日志

    C->>K: finish_user_task(user_task_id, outcome, meta)
    K->>K: 校验 outcome 为 done 或 cancelled
    K->>W: begin_immediate()
    W->>U: SELECT state FROM user_tasks WHERE user_task_id = ?
    U-->>W: state = open
    W->>T: SELECT count(*) WHERE user_task_id = ? AND state IN (queued, running, blocked)
    T-->>W: 0
    W->>U: UPDATE state = outcome, updated_at
    W-->>K: commit()
    K->>A: emit(AuditRecord(layer=ledger, kind=finish_user_task))
    K-->>C: Ack(ok=true)
```

1. 输入：MCP 工具面把 `user_task_id`、`outcome` 与 `meta` 交给 `finish_user_task`；输出：调用进入账本。
2. 输入：第 1 步的参数；处理：校验 `user_task_id` 为正整数、`outcome` 仅取 `done` / `cancelled`、`meta` 完整，不通过则返回 `invalid_argument`；输出：校验通过。
3. 输入：第 2 步的校验结果；处理：在共享写锁内执行 `BEGIN IMMEDIATE`；输出：`WriteTx`。
4. 输入：第 3 步的事务与第 1 步的 `user_task_id`；处理：读取该用户任务当前状态；输出：`state`。
5. 输入：第 4 步的读取；处理：成功路径下状态为 `open`（终态与冲突分支不画，见 9.4）；输出：状态值。
6. 输入：第 5 步的 `open` 与第 3 步的事务；处理：统计该用户任务下 `queued` / `running` / `blocked` 子任务数；输出：活动子任务数。
7. 输入：第 6 步的统计；处理：成功路径下数量为 `0`（非零返回 `conflict` 的回滚分支不画）；输出：可结束。
8. 输入：第 7 步的可结束状态与第 1 步的 `outcome`；处理：更新 `user_tasks.state = outcome`、`updated_at`；输出：待提交的更新。
9. 输入：第 8 步的更新；处理：`COMMIT`；输出：提交成功。
10. 输入：第 9 步的提交结果与第 1 步的 `meta`；处理：投递 `AuditRecord(layer=ledger, kind=finish_user_task)`；输出：审计入队。
11. 输入：第 9 步的提交结果；处理：返回 `Ack(ok=true, error=None)`；输出：MCP 工具面得到成功回执。

### 8.3 user_task

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP 工具面
    participant K as user_task
    participant R as read_tx
    participant U as user_tasks

    C->>K: user_task(user_task_id)
    K->>R: begin_read()
    R->>U: SELECT * FROM user_tasks WHERE user_task_id = ?
    U-->>R: UserTaskRow 或空
    R-->>K: end_read()
    K-->>C: UserTask | None
```

1. 输入：MCP 工具面把 `user_task_id` 交给 `user_task`；输出：调用进入账本。
2. 输入：第 1 步的 `user_task_id`；处理：从只读连接池借连接并开启读事务；输出：`ReadTx`。
3. 输入：第 2 步的读事务与第 1 步的编号；处理：查询 `user_tasks` 一行；输出：行或空结果。
4. 输入：第 3 步的查询；处理：数据库返回 `UserTaskRow` 或空（不存在不报 `not_found`）；输出：行数据。
5. 输入：第 4 步的结果；处理：结束读事务并归还连接；输出：快照结果。
6. 输入：第 4、5 步的行；处理：原样组装 `UserTask`（含完整 `request`），空结果返回 `None`；输出：返回给 MCP 工具面。

### 8.4 create_task

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP 工具面
    participant K as create_task
    participant W as write_tx
    participant U as user_tasks
    participant T as tasks
    participant E as task_events
    participant A as 审计日志

    C->>K: create_task(user_task_id, spec, meta, at)
    K->>K: 校验 spec 配额、workspace、worker、deadline
    K->>W: begin_immediate()
    W->>U: SELECT state FROM user_tasks WHERE user_task_id = ?
    U-->>W: state = open
    W->>T: INSERT tasks(goal, acceptance, deadline, workspace, worker, capabilities, state=queued, assignee=NULL, attempts=0, ...)
    T-->>W: task_id
    W->>E: INSERT task_events(from_state=NULL, to_state=queued, cause=created)
    E-->>W: seq
    W-->>K: commit()
    K->>A: emit(AuditRecord(layer=ledger, kind=create_task))
    K-->>C: Task(task_id, user_task_id, spec, queued, ...)
```

1. 输入：MCP 工具面把 `user_task_id`、`spec`、`meta` 与可选的 `at` 交给 `create_task`；输出：调用进入账本。
2. 输入：第 1 步的 `spec` 与 `at`；处理：校验各项配额、`spec.worker` 非空、`spec.workspace` 非空且为绝对路径、`deadline` 晚于创建时间、`at` 格式与 `meta` 完整，不通过则在开事务前返回 `invalid_argument`；输出：校验通过。
3. 输入：第 2 步的校验结果；处理：在共享写锁内执行 `BEGIN IMMEDIATE`；输出：`WriteTx`。
4. 输入：第 3 步的事务与第 1 步的 `user_task_id`；处理：读取用户任务状态；输出：`state`。
5. 输入：第 4 步的读取；处理：成功路径下仍在 `open`（不存在或已结束的回滚分支不画）；输出：允许创建。
6. 输入：第 5 步的允许、第 1 步的 `spec` 与创建时间；处理：插入 `tasks` 行，写入 `goal` / `acceptance` / `deadline` / `workspace` / `worker` / `capabilities`、`state = queued`、`assignee = NULL`、`attempts = 0`、`created_at = updated_at =` 创建时间；输出：待分配的 `task_id`。
7. 输入：第 6 步的插入；处理：SQLite 自增分配 `task_id`；输出：新任务号。
8. 输入：第 7 步的 `task_id` 与创建时间；处理：追加 `task_events` 行，`from_state = NULL`、`to_state = queued`、`cause = "created"`、`at =` 创建时间；输出：待分配的 `seq`。
9. 输入：第 8 步的插入；处理：`task_events` 本表自增分配 `seq`；输出：新事件号。
10. 输入：第 6 至 9 步的写入；处理：`COMMIT`；输出：提交成功。
11. 输入：第 10 步的提交结果与第 1 步的 `meta`；处理：投递 `AuditRecord(layer=ledger, kind=create_task)`；输出：审计入队。
12. 输入：第 6、7 步的任务行与第 1 步的入参；处理：组装 `Task`（`state = queued`）并返回；输出：MCP 工具面得到任务快照。

### 8.5 transition

```mermaid
sequenceDiagram
    autonumber
    participant C as 调度核心
    participant K as transition
    participant W as write_tx
    participant T as tasks
    participant E as task_events
    participant A as 审计日志

    C->>K: transition(task_id, to_state, cause, at, meta, assignee)
    K->>K: 校验 to_state、cause、assignee 规则
    K->>W: begin_immediate()
    W->>T: SELECT state, assignee, attempts, updated_at WHERE task_id = ?
    T-->>W: TaskRow
    W->>W: 校验迁移表、C1、时间与 C2
    W->>T: UPDATE state、assignee、attempts、updated_at
    W->>E: INSERT task_events(from_state, to_state, cause, at)
    E-->>W: seq
    W-->>K: commit()
    K->>A: emit(AuditRecord(layer=ledger, kind=transition))
    K-->>C: TaskEvent(seq, from_state, to_state, cause, at)
```

1. 输入：调度核心把 `task_id`、`to_state`、`cause`、`at`、`meta` 与可选的 `assignee` 交给 `transition`；输出：调用进入账本。
2. 输入：第 1 步的参数；处理：校验枚举、`cause` 配额、`assignee` 规则与 `at` 格式，参数错误在开事务前返回 `invalid_argument`；输出：参数通过。
3. 输入：第 2 步的校验结果；处理：在共享写锁内执行 `BEGIN IMMEDIATE`；输出：`WriteTx`。
4. 输入：第 3 步的事务与第 1 步的 `task_id`；处理：读取任务当前行；输出：状态、`assignee`、`attempts`、`updated_at`。
5. 输入：第 4 步的查询；处理：数据库返回当前行（不存在返回 `not_found` 的分支不画）；输出：`TaskRow`。
6. 输入：第 5 步的当前行与第 1 步的目标状态；处理：按 5.7 的迁移表校验 `current → to_state`、C1（终态/同态/`to_state = done`）、`at` 不早于 `updated_at` 与 C2；输出：允许迁移。
7. 输入：第 6 步的允许与第 1 步的目标状态；处理：更新 `tasks` 的 `state`、按 5.7 处理 `assignee`、进入 `running` 时 `attempts` 加一、`updated_at = at`；输出：待提交的任务更新。
8. 输入：第 7 步的更新与第 1 步的 `cause` / `at`；处理：追加 `task_events`（`from_state`、`to_state`、`cause`、`at`），`seq` 由本表自增；输出：待分配的 `seq`。
9. 输入：第 8 步的插入；处理：`task_events` 自增分配 `seq`；输出：新事件号。
10. 输入：第 7 至 9 步的写入；处理：`COMMIT`；输出：提交成功。
11. 输入：第 10 步的提交结果与第 1 步的 `meta`；处理：投递 `AuditRecord(layer=ledger, kind=transition)`；输出：审计入队。
12. 输入：第 8、9 步的事件行与第 5 步的旧状态；处理：组装 `TaskEvent` 并返回；输出：调度核心得到本次迁移事件。

### 8.6 attach_result

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP 工具面
    participant K as attach_result
    participant W as write_tx
    participant T as tasks
    participant E as task_events
    participant A as 审计日志

    C->>K: attach_result(result, meta, at)
    K->>K: 校验 summary、refs、usage、at
    K->>W: begin_immediate()
    W->>T: SELECT state, assignee, result_* WHERE task_id = ?
    T-->>W: TaskRow
    W->>W: 校验 actor=assignee、state=running 或同一结果幂等
    W->>T: UPDATE state=done、result_summary、result_refs、result_usage、updated_at
    W->>E: INSERT task_events(from_state=running, to_state=done, cause=result_attached)
    E-->>W: seq
    W-->>K: commit()
    K->>A: emit(AuditRecord(layer=ledger, kind=attach_result))
    K-->>C: TaskEvent(seq, running, done, result_attached, at)
```

1. 输入：MCP 工具面把 `TaskResult`、`meta` 与 `at` 交给 `attach_result`；输出：调用进入账本。
2. 输入：第 1 步的 `result` 与 `at`；处理：校验 `task_id`、`summary` 非空且不超 16 KiB、`refs` 项数与单项长度、`usage` 值类型、`at` 格式与 `meta` 完整，不通过则在开事务前返回 `invalid_argument`；输出：参数通过。
3. 输入：第 2 步的校验结果；处理：在共享写锁内执行 `BEGIN IMMEDIATE`；输出：`WriteTx`。
4. 输入：第 3 步的事务与第 1 步的 `result.task_id`；处理：读取任务当前状态、`assignee` 与三个 `result_*` 列；输出：当前行。
5. 输入：第 4 步的查询；处理：数据库返回当前行（不存在返回 `not_found` 的分支不画）；输出：`TaskRow`。
6. 输入：第 5 步的当前行与第 1 步的 `meta` / `result`；处理：校验 `meta.actor = assignee`；成功路径要求 `state = running`，或 `done` 且同 actor 同结果的幂等分支；输出：允许写入。
7. 输入：第 6 步的允许与第 1 步的结果；处理：更新 `tasks` 为 `state = done`、写入 `result_summary` / `result_refs` / `result_usage`、`updated_at = at`、保留 `assignee`；输出：待提交的结果与状态。
8. 输入：第 7 步的更新与第 1 步的 `at`；处理：追加 `task_events`（`from_state = running`、`to_state = done`、`cause = "result_attached"`、`at`），`seq` 由本表自增；输出：待分配的 `seq`。
9. 输入：第 8 步的插入；处理：`task_events` 自增分配 `seq`；输出：新事件号。
10. 输入：第 7 至 9 步的写入；处理：`COMMIT`；输出：提交成功。
11. 输入：第 10 步的提交结果与第 1 步的 `meta`；处理：投递 `AuditRecord(layer=ledger, kind=attach_result)`；输出：审计入队。
12. 输入：第 8、9 步的事件行与第 5 步的旧状态；处理：组装 `TaskEvent` 并返回；输出：MCP 工具面得到完成事件。

### 8.7 task

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP 工具面
    participant K as task
    participant R as read_tx
    participant T as tasks

    C->>K: task(task_id)
    K->>R: begin_read()
    R->>T: SELECT * FROM tasks WHERE task_id = ?
    T-->>R: TaskRow 或空
    R-->>K: end_read()
    K-->>C: Task | None
```

1. 输入：MCP 工具面把 `task_id` 交给 `task`；输出：调用进入账本。
2. 输入：第 1 步的 `task_id`；处理：借只读连接并开启读事务；输出：`ReadTx`。
3. 输入：第 2 步的读事务与第 1 步的任务号；处理：查询 `tasks` 一行；输出：行或空结果。
4. 输入：第 3 步的查询；处理：数据库返回 `TaskRow` 或空；输出：行数据。
5. 输入：第 4 步的结果；处理：结束读事务并归还连接；输出：快照结果。
6. 输入：第 4、5 步的行；处理：把 `goal` / `acceptance` / `deadline` / `workspace` / `worker` / `capabilities` 组装为 `TaskSpec`，其余列组装为 `Task`，空结果返回 `None`；输出：返回给 MCP 工具面。

### 8.8 result

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP 工具面 / 调度核心
    participant K as result
    participant R as read_tx
    participant T as tasks

    C->>K: result(task_id)
    K->>R: begin_read()
    R->>T: SELECT state, result_summary, result_refs, result_usage WHERE task_id = ?
    T-->>R: Row 或空
    R-->>K: end_read()
    K-->>C: TaskResult | None（仅 done）
```

1. 输入：MCP 工具面或调度核心把 `task_id` 交给 `result`；输出：调用进入账本。
2. 输入：第 1 步的 `task_id`；处理：借只读连接并开启读事务；输出：`ReadTx`。
3. 输入：第 2 步的读事务与第 1 步的任务号；处理：读取任务状态与三个 `result_*` 列；输出：行或空结果。
4. 输入：第 3 步的查询；处理：数据库返回行或空；输出：行数据。
5. 输入：第 4 步的结果；处理：结束读事务并归还连接；输出：快照结果。
6. 输入：第 4、5 步的行；处理：仅当 `state = done` 时把三个结果列组装为 `TaskResult`（`refs` 转元组、`usage` 转字典），其余返回 `None`；输出：返回给调用方。

### 8.9 events

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP 工具面 / 调度核心
    participant K as events
    participant R as read_tx
    participant E as task_events

    C->>K: events(task_id, since_seq)
    K->>K: 校验 since_seq 非负
    K->>R: begin_read()
    R->>E: SELECT * WHERE task_id = ? AND seq > ? ORDER BY seq
    E-->>R: TaskEventRow[]
    R-->>K: end_read()
    K-->>C: tuple[TaskEvent, ...]
```

1. 输入：MCP 工具面或调度核心把 `task_id` 与 `since_seq` 交给 `events`；输出：调用进入账本。
2. 输入：第 1 步的 `since_seq`；处理：校验它是非负整数，否则返回 `invalid_argument`；输出：校验通过。
3. 输入：第 2 步的校验结果；处理：借只读连接并开启读事务；输出：`ReadTx`。
4. 输入：第 3 步的读事务与第 1 步的参数；处理：查询 `task_events` 中该任务且 `seq > since_seq` 的行，按 `seq` 升序；输出：行集合。
5. 输入：第 4 步的查询；处理：数据库返回 `TaskEventRow[]` 或空；输出：行数据。
6. 输入：第 5 步的结果；处理：结束读事务并归还连接；输出：快照结果。
7. 输入：第 5、6 步的行；处理：逐行组装 `TaskEvent` 元组（空结果返回空元组）；输出：返回给调用方。

### 8.10 page

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP 工具面
    participant K as page
    participant R as read_tx
    participant T as tasks

    C->>K: page(TaskFilter)
    K->>K: 校验过滤、夹取 limit、解码 cursor
    K->>R: begin_read()
    R->>T: SELECT * WHERE 过滤 AND (updated_at, task_id) < cursor ORDER BY updated_at DESC, task_id DESC LIMIT limit + 1
    T-->>R: TaskRow[]
    R-->>K: end_read()
    K->>K: 裁掉多取行、编码 next_cursor
    K-->>C: TaskListPage
```

1. 输入：MCP 工具面把 `TaskFilter` 交给 `page`；输出：调用进入账本。
2. 输入：第 1 步的 `filter`；处理：校验 `state` / `worker` / `user_task_id` / `limit` 类型，把 `limit` 夹到 1..200，解码 `cursor`；输出：规范化后的过滤条件。
3. 输入：第 2 步的过滤条件；处理：借只读连接并开启读事务；输出：`ReadTx`。
4. 输入：第 3 步的读事务与第 2 步的过滤条件；处理：按 AND 拼参数化查询，按 `updated_at DESC, task_id DESC` 排序取 `limit + 1` 行；输出：最多 `limit + 1` 行。
5. 输入：第 4 步的查询；处理：数据库返回 `TaskRow[]` 或空；输出：行数据。
6. 输入：第 5 步的结果；处理：结束读事务并归还连接；输出：快照结果。
7. 输入：第 5、6 步的行与第 2 步的 `limit`；处理：若多于 `limit` 行则裁掉多出的一行并编码 `next_cursor`，否则 `next_cursor = None`；输出：任务列表与游标。
8. 输入：第 7 步的结果；处理：组装 `TaskListPage`；输出：返回给 MCP 工具面。

### 8.11 append_lead_trigger

```mermaid
sequenceDiagram
    autonumber
    participant C as 调度核心
    participant K as append_lead_trigger
    participant W as write_tx
    participant U as user_tasks
    participant T as tasks
    participant L as lead_triggers
    participant A as 审计日志

    C->>K: append_lead_trigger(user_task_id, task_id, kind, at, meta)
    K->>K: 校验 kind 枚举、at 格式、meta 完整
    K->>W: begin_immediate()
    W->>U: SELECT state FROM user_tasks WHERE user_task_id = ?
    U-->>W: state = open
    W->>T: SELECT user_task_id FROM tasks WHERE task_id = ?
    T-->>W: 任务所属 user_task_id
    W->>W: 校验用户任务 open 且归属一致
    W->>L: INSERT lead_triggers(..., delivered_at=NULL)
    L-->>W: seq
    W-->>K: commit()
    K->>A: emit(AuditRecord(layer=ledger, kind=append_lead_trigger))
    K-->>C: LeadTrigger(seq, user_task_id, task_id, kind, at, None)
```

1. 输入：调度核心把 `user_task_id`、`task_id`、`kind`、`at` 与 `meta` 交给 `append_lead_trigger`；输出：调用进入账本。
2. 输入：第 1 步的参数；处理：校验 `kind` 属于四种枚举、`at` 格式、整数编号与 `meta` 完整，参数错误在开事务前返回 `invalid_argument`；输出：参数通过。
3. 输入：第 2 步的校验结果；处理：在共享写锁内执行 `BEGIN IMMEDIATE`；输出：`WriteTx`。
4. 输入：第 3 步的事务与第 1 步的 `user_task_id`；处理：读取用户任务当前状态；输出：`state`。
5. 输入：第 4 步的读取；处理：成功路径下状态为 `open`（不存在或已结束的分支不画）；输出：状态值。
6. 输入：第 3 步的事务与第 1 步的 `task_id`；处理：读取任务的所属用户任务；输出：`tasks.user_task_id`。
7. 输入：第 6 步的查询；处理：数据库返回任务的 `user_task_id`（不存在返回 `not_found` 的分支不画）；输出：归属值。
8. 输入：第 5 步的状态与第 7 步的归属；处理：校验用户任务为 `open` 且与第 1 步的 `user_task_id` 一致；输出：允许插入。
9. 输入：第 8 步的允许与第 1 步的参数；处理：插入 `lead_triggers`（`user_task_id`、`task_id`、`kind`、`at`、`delivered_at = NULL`），`seq` 由本表自增；输出：待分配的 `seq`。
10. 输入：第 9 步的插入；处理：`lead_triggers` 自增分配 `seq`；输出：新序号。
11. 输入：第 9、10 步的写入；处理：`COMMIT`；输出：提交成功。
12. 输入：第 11 步的提交结果与第 1 步的 `meta`；处理：投递 `AuditRecord(layer=ledger, kind=append_lead_trigger)`；输出：审计入队。
13. 输入：第 9、10 步的行与第 1 步的参数；处理：组装 `LeadTrigger`（`delivered_at = None`）并返回；输出：调度核心得到触发行。

### 8.12 pending_lead_triggers

```mermaid
sequenceDiagram
    autonumber
    participant C as 调度核心
    participant K as pending_lead_triggers
    participant R as read_tx
    participant L as lead_triggers

    C->>K: pending_lead_triggers(limit)
    K->>K: 校验并夹取 limit
    K->>R: begin_read()
    R->>L: SELECT l.* JOIN user_tasks u ON l.user_task_id = u.user_task_id WHERE l.delivered_at IS NULL AND u.state = open ORDER BY l.seq LIMIT ?
    L-->>R: LeadTriggerRow[]
    R-->>K: end_read()
    K-->>C: tuple[LeadTrigger, ...]
```

1. 输入：调度核心把 `limit` 交给 `pending_lead_triggers`；输出：调用进入账本。
2. 输入：第 1 步的 `limit`；处理：校验为整数并夹到 1..200（默认 50）；输出：有效条数。
3. 输入：第 2 步的有效条数；处理：借只读连接并开启读事务；输出：`ReadTx`。
4. 输入：第 3 步的读事务与第 2 步的条数；处理：查询 `delivered_at IS NULL` 且所属用户任务 `open` 的触发，按 `seq` 升序取前 `limit` 条；输出：行集合。
5. 输入：第 4 步的查询；处理：数据库返回 `LeadTriggerRow[]` 或空；输出：行数据。
6. 输入：第 5 步的结果；处理：结束读事务并归还连接；输出：快照结果。
7. 输入：第 5、6 步的行；处理：逐行组装 `LeadTrigger` 元组（空结果返回空元组）；输出：返回给调度核心。

### 8.13 mark_lead_trigger_delivered

```mermaid
sequenceDiagram
    autonumber
    participant C as 调度核心
    participant K as mark_lead_trigger_delivered
    participant W as write_tx
    participant L as lead_triggers
    participant A as 审计日志

    C->>K: mark_lead_trigger_delivered(seq, at, meta)
    K->>K: 校验 seq、at、meta
    K->>W: begin_immediate()
    W->>L: SELECT delivered_at FROM lead_triggers WHERE seq = ?
    L-->>W: delivered_at = NULL
    W->>W: 校验行存在；已投递则幂等成功
    W->>L: UPDATE lead_triggers SET delivered_at = at WHERE seq = ? AND delivered_at IS NULL
    W-->>K: commit()
    K->>A: emit(AuditRecord(layer=ledger, kind=mark_lead_trigger_delivered))
    K-->>C: Ack(ok=true)
```

1. 输入：调度核心把 `seq`、`at` 与 `meta` 交给 `mark_lead_trigger_delivered`；输出：调用进入账本。
2. 输入：第 1 步的参数；处理：校验 `seq` 为正整数、`at` 格式与 `meta` 完整，参数错误在开事务前返回 `invalid_argument`；输出：参数通过。
3. 输入：第 2 步的校验结果；处理：在共享写锁内执行 `BEGIN IMMEDIATE`；输出：`WriteTx`。
4. 输入：第 3 步的事务与第 1 步的 `seq`；处理：读取该触发的 `delivered_at`；输出：字段值或空。
5. 输入：第 4 步的查询；处理：成功路径下 `delivered_at` 为 `NULL`（不存在返回 `not_found`、已投递走幂等成功，分支不画）；输出：待投递状态。
6. 输入：第 5 步的字段；处理：确认行存在且尚未投递；若已投递则直接返回 `Ack(ok=true)` 而不写库、不写审计；输出：允许更新。
7. 输入：第 6 步的允许与第 1 步的 `at`；处理：把 `delivered_at` 设为 `at`（条件 `delivered_at IS NULL`）；输出：待提交的更新。
8. 输入：第 7 步的更新；处理：`COMMIT`；输出：提交成功。
9. 输入：第 8 步的提交结果与第 1 步的 `meta`；处理：投递 `AuditRecord(layer=ledger, kind=mark_lead_trigger_delivered)`；输出：审计入队。
10. 输入：第 8 步的提交结果；处理：返回 `Ack(ok=true, error=None)`；输出：调度核心得到成功回执。

## 9. 处理流程

### 9.1 一次写接口调用

```mermaid
flowchart TD
    A["收到写接口调用"] --> B{"参数类型、配额、时间格式合法？"}
    B -- 否 --> E1["返回 invalid_argument；未开事务"]
    B -- 是 --> C["BEGIN IMMEDIATE（共享写锁）"]
    C --> D{"目标行存在、状态与关系允许？"}
    D -- 否 --> E2["ROLLBACK；返回 not_found 或 conflict"]
    D -- "幂等命中，无需写入" --> E3["结束事务；返回既有结果或 Ack(ok=true)"]
    D -- 是 --> F["INSERT / UPDATE 目标表；追加表 seq 由本表自增"]
    F --> G{"C1、C2、CHECK 与唯一约束通过？"}
    G -- 否 --> E2
    G -- 是 --> H["COMMIT"]
    H --> I["emit AuditRecord(layer=ledger)"]
    I --> J["返回 UserTask / Task / TaskEvent / LeadTrigger / Ack"]
    C --> E4["写锁超时、IO 失败、磁盘满：ROLLBACK，返回 unavailable"]
    F --> E4
    H --> E4
```

### 9.2 一次读接口调用

```mermaid
flowchart TD
    A["收到读接口调用"] --> B{"参数与游标合法？"}
    B -- 否 --> E1["返回 invalid_argument"]
    B -- 是 --> C["开启读事务（只读快照）"]
    C --> D["按过滤条件查询目标表"]
    D --> E{"查询或存储失败？"}
    E -- 是 --> E2["结束事务；返回 unavailable 或 internal"]
    E -- 否 --> F["组装结果；不存在或空结果返回 None 或空页"]
    F --> G["结束读事务并归还连接"]
    G --> H["返回 UserTask / Task / TaskResult / tuple / TaskListPage"]
```

### 9.3 共享存储打开与校验

```mermaid
flowchart TD
    A["装配层按启动顺序初始化任务账本"] --> B["确保 state 目录存在（0700）"]
    B --> C["打开 state/hub.db 共享写连接与只读连接"]
    C --> D["设置 PRAGMA：WAL、synchronous=FULL、foreign_keys=ON、busy_timeout"]
    D --> E["PRAGMA quick_check"]
    E -- 失败 --> X["拒绝启动：unavailable；不删库重建"]
    E -- 通过 --> F{"PRAGMA user_version"}
    F -- "0 且无业务表" --> G["一个事务建 5 张表与索引；置 user_version=1"]
    F -- "1" --> H["校验 5 张表与索引存在"]
    H -- 缺失或不一致 --> X
    H -- 通过 --> I["返回共享 StorageHandle"]
    G --> I
    F -- "其他版本" --> X
    I --> J["注册表复用同一 StorageHandle 与写锁"]
    I --> K["账本打开本身不改 user_tasks / tasks 业务状态；不补投 lead_triggers"]
    J --> L["调度核心用账本接口完成启动恢复：running / blocked 任务置 failed 并写触发"]
    L --> M["queued 任务保持且不自动派发；休眠 worker 与未投递触发保留"]
```

### 9.4 用户任务结束与触发投递边界

```mermaid
flowchart TD
    A["finish_user_task(user_task_id, outcome)"] --> B{"outcome 为 done 或 cancelled？"}
    B -- 否 --> E1["Ack(ok=false, invalid_argument)"]
    B -- 是 --> C{"用户任务存在？"}
    C -- 否 --> E2["Ack(ok=false, not_found)"]
    C -- 是 --> D{"当前状态"}
    D -- "已是同一终态" --> E3["Ack(ok=true)；不写库、不写审计"]
    D -- "已是其他终态" --> E4["Ack(ok=false, conflict)"]
    D -- open --> E{"存在 queued / running / blocked 子任务？"}
    E -- 是 --> E5["Ack(ok=false, conflict)"]
    E -- 否 --> F["写 user_tasks.state=outcome、updated_at"]
    F --> G["提交并写审计"]
    G --> H["Ack(ok=true)"]
    H --> I["之后 create_task 与 append_lead_trigger 返回 conflict"]
    H --> J["pending_lead_triggers 不再返回该用户任务的触发"]
```

### 9.5 hub 重启时的账本调用

该流程由装配层 / 调度核心在账本打开后执行，只调用 7 节既有接口；账本自身打开不改业务状态（见 5.1）。

```mermaid
flowchart TD
    A["hub 启动，账本打开并校验完成"] --> B["调度核心读取上一运行任务"]
    B --> C{"任务状态"}
    C -- "running / blocked" --> D["transition(task_id, failed, cause=hub_restarted, at, meta)"]
    D --> E["append_lead_trigger(user_task_id, task_id, task_failed, at, meta)"]
    C -- queued --> F["保持 queued，不自动派发"]
    E --> G["注册表把有 session_id 的 worker 置 idle + hibernated=true；offline 保持"]
    F --> G
    G --> H["未投递 lead_triggers 保留，插件连接后按 seq 继续投递"]
    H --> I["不自动 resume worker runtime、不重建 lead session"]
```

## 10. 审计

账本只为自己实际写入的事务投递审计记录；读接口不写审计。审计通过审计日志的 `emit(AuditRecord)`，`layer = ledger`。

| 接口 / `kind` | 触发时机 | `task_id` | `user_task_id` | `args` 要点 |
| --- | --- | --- | --- | --- |
| `open_user_task` | `user_tasks` 插入提交后 | `None` | 新编号 | `state = open`、`request_bytes` |
| `finish_user_task` | 用户任务状态更新提交后 | `None` | 目标编号 | `from_state`、`to_state` |
| `create_task` | `tasks` 与首条 `task_events` 提交后 | 新任务号 | 所属用户任务 | `state = queued`、`workspace`、`worker`、`task_events.seq` |
| `transition` | `tasks` 更新与 `task_events` 提交后 | 任务号 | 任务所属用户任务 | `from_state`、`to_state`、`cause`、`task_events.seq` |
| `attach_result` | `tasks` 结果与 `done` 事件提交后 | 任务号 | 任务所属用户任务 | `from_state`、`to_state`、`summary_bytes`、`refs_count`、`usage_key_count`、`task_events.seq` |
| `append_lead_trigger` | `lead_triggers` 插入提交后 | 任务号 | 用户任务号 | `kind`、`lead_triggers.seq` |
| `mark_lead_trigger_delivered` | `delivered_at` 首次写入提交后 | 任务号 | 用户任务号 | `seq`、`delivered_at` |

规则：

- 通用字段：`layer = ledger`、`actor = meta.actor`、`target = "ledger"`、`direction = internal`、`method = None`、`result = ok`、`trace_id = meta.trace_id`；`duration_ms` 为写事务耗时。`seq`、`prev_hash`、`hash`、`args_hash` 由审计日志的 `emit` 覆盖与重算，账本不填。
- 只在 `COMMIT` 成功且本次调用实际改写了行时投递；幂等命中（同一终态重复 `finish_user_task`、同结果重复 `attach_result`、已投递重复 `mark_lead_trigger_delivered`）不写库也不追加账本审计；`invalid_argument` / `not_found` / `conflict` 等失败由失败调用方（如 MCP 工具面）在自己的层记录，账本不重复记。
- 审计里不写入 `request`、`goal`、`acceptance`、`summary`、`refs` 等正文；`request_bytes`、`summary_bytes`、`refs_count` 只记长度或数量；状态迁移的短 `cause` 按结构图要求保留。
- 投递失败不回滚已提交的业务数据；账本不重试、不等待 `flush`。审计写盘失败的处理归审计日志组件，不静默丢失由它负责。
- 读接口不写审计；它们随调用方的 `tools/call` 或调度记录留痕，账本不重复记。调度核心自己的 `sched` / `lead` 层记录与账本 `ledger` 层使用同一 `trace_id` 串联，互不替代。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 表与 schema | 新库打开时建齐 5 张表与 10 条索引并置 `user_version = 1`；版本不符、缺表、`quick_check` 失败都拒绝启动；库中不存在独立结果表、消息表、进度表、事件表、事件游标表或全局序号表 |
| 共享存储 | 账本与注册表打开同一文件并共用一把写锁/写连接；注册表不另开写连接；外部只读连接只读且能看到已提交状态；`agents` 业务行由注册表操作 |
| 打开行为 | 账本自身打开含 `running` / `blocked` 任务的库时不改任务状态、不追加事件、不补投触发；`queued` 与未投递触发保留；不自动创建或重建会话 |
| hub 启动恢复 | 调度核心经 `transition` 与 `append_lead_trigger` 把上一运行 `running` / `blocked` 任务置 `failed` 并写 `task_failed` 触发（用户任务仍 `open` 时）；`queued` 任务保持且不自动派发；休眠 worker 与未投递触发保留；账本不新增恢复接口或表 |
| 用户任务 | `open_user_task` 原样保存超长 `request`（含多字节字符），不截断；空串返回 `invalid_argument`；`finish_user_task` 在仍有 `queued` / `running` / `blocked` 子任务时返回 `conflict`；同 outcome 重复提交成功且不写库；不同 outcome 返回 `conflict`；结束后 `create_task` 与 `append_lead_trigger` 返回 `conflict`；读写用户任务原文逐字节一致 |
| 建任务 | 用户任务不存在返回 `not_found`；非 `open` 返回 `conflict`；配额 8 KiB / 2 KiB / workspace 4096 B 边界；`spec.workspace` 为空或非绝对路径返回 `invalid_argument`；`deadline` 不晚于创建时间返回 `invalid_argument`；成功时 `workspace` 原样保存、`state = queued`、`assignee = NULL`、`attempts = 0`、三个 `result_*` 为 `NULL`，并追加一条 `NULL → queued` 事件 |
| 状态机 | 5.7 的每条允许边都能走通；每条禁止边返回 `conflict`；终态不能再迁移；`to_state = done` 被 `transition` 拒绝；同态迁移返回 `conflict`；进入 `running` 时 `attempts` 加一；`blocked → queued` 清空 `assignee`；终态保留 `assignee` |
| C1 / C2 | 终态任务再次 `attach_result` 或 `transition` 不产生第二个终态；同一 `assignee` 已有 `running` 或 `blocked` 任务时，第二个 `transition(running)` 撞唯一索引返回 `conflict`；索引在并发下仍生效 |
| 结果 | `attach_result` 在 `running` 时把三个 `result_*`、`state = done` 与 `running → done` 事件写入同一事务；结果与状态不会只写一半；`summary` 为空或超 16 KiB、`refs` 超 32 或单项超 256 B 返回 `invalid_argument`；`meta.actor` 不是 `assignee` 返回 `conflict`；`done` 时 `result()` 返回与原值一致的 `TaskResult`，非 `done` 或任务不存在返回 `None` |
| 结果幂等 | 同一 worker 对已完成任务重复提交等价 `summary` / `refs` / `usage` 时返回首次 `done` 事件，不新增事件、不写审计；结果不同返回 `conflict`；`failed` / `cancelled` 任务不能再交结果；`queued` / `blocked` 不能直接完成 |
| 分页 | 同一 `updated_at` 的多行按 `task_id` 稳定排序；游标翻页不重不漏；非法游标返回 `invalid_argument`；`state` / `worker` / `user_task_id` 组合过滤为 AND；`worker` 只匹配 `assignee`；`limit` 夹到 1..200；不存在的用户任务返回空页；翻页不保证快照 |
| 事件 | `events` 按 `task_events.seq` 升序返回 `seq > since_seq` 的增量；任务不存在返回空元组；`since_seq` 非法返回 `invalid_argument`；`task_events.seq` 与 `lead_triggers.seq` 独立，不参与跨表比较 |
| lead 触发 | 只有用户任务 `open` 时 `append_lead_trigger` 成功；已结束返回 `conflict`；用户任务不存在或任务不存在返回 `not_found`；任务归属不匹配返回 `invalid_argument`；`kind` 只接受四种枚举（`awaiting_decision` 覆盖权限与原生提问）；`pending_lead_triggers` 按 `seq` 升序、排除已投递与已结束用户任务的行；`limit` 夹取；`mark_lead_trigger_delivered` 写插件接受 / 写入时间、重复调用幂等成功且不改首次时间、未知 `seq` 返回 `not_found`；账本不判断插件是否处理、不等待处理确认 |
| 时间与序列化 | 非 UTC、无 `Z`、格式错的时间被拒；`at` 早于 `updated_at` 被拒；`capabilities` / `result_refs` / `result_usage` 写入后从库中读出与规范化 JSON 一致；元组与数组互转；枚举按小写字符串存 |
| 存储故障 | 写锁超时、磁盘满、库只读、IO 失败返回 `unavailable` 且不留下半行；`request` 写入被 SQLite 拒绝时返回 `unavailable` 而非截断；未预料异常返回 `internal` 且不泄露正文 |
| 审计 | 每次实际写入恰好一条 `layer = ledger` 记录，`trace_id` 与调用方一致，`task_id` / `user_task_id` 正确；幂等命中与失败不追加账本审计；读接口不写审计；审计不含 `request` / `goal` / `acceptance` / `summary` / `refs` 正文；审计投递失败不回滚业务 |
| 身份与权限 | `attach_result` 以 `meta.actor` 校验持有者；只读接口不按角色过滤，可见性由 MCP 工具面负责；库文件权限 `0600`、目录 `0700`；SQL 参数绑定；日志不含正文 |

## 12. 覆盖与对应

### 12.1 structure.md 对应

| structure.md 的部件或链路 | 本文对应 |
| --- | --- |
| 任务账本：把用户任务、子任务、状态迁移、结果与 lead 触发写入 SQLite，只存当前状态 | 1、5.2、5.7、5.8、7 |
| 一次用户任务：`user_task.open` 登记 → `task.assign` 建任务 → `task.complete` 交结果 → lead 触发 → `user_task.finish` | 7.1、7.4、7.6、7.11、7.13、8.1、8.4、8.6、8.11、8.13、9.4 |
| 状态、持久化与失败模式：`state/hub.db` 的 5 张表；hub 重启时 `running` / `blocked` 任务置 `failed`、`queued` 不自动派发、休眠 worker 与未投递触发保留 | 5.1、5.2、5.4、9.5、1.2 |
| worker 无法恢复 / runtime 丢失：任务置 `failed` 并写 lead 触发 | 5.7 的 `running` / `blocked → failed`、7.5、7.11；调用方是调度核心 |
| 任务与会话绑定 workspace：`tasks.workspace` 非空，任务只能派给同一 workspace 的 worker | 5.2.2、5.5、5.6、7.4 |
| 权限与人工决策：服务器权限请求或原生提问待决策写 `awaiting_decision` 触发；超时按拒绝并结束 worker runtime 后任务置 `blocked` | 5.7、5.8、7.11、7.12 |
| lead 注入：`LeadNotice` 由 lead 注入适配器渲染为 `LeadInjection` 交给对应插件，accepted / 写入即写 `delivered_at`，无处理确认、无忙冲突 | 5.2.4、5.8、7.11 至 7.13 |
| 审计日志：`layer = ledger` 的任务与用户任务迁移、结果记录 | 10 |
| 当前 worker 状态由 `agents` 表直接查看，任务详情关联 `tasks` | 1.1、5.2（`agents` 归注册表）、5.3；账本不提供 `agents` 接口 |
| 启动顺序：审计 → 任务账本 → 注册表 → worker 适配器与 lead 注入适配器 → 调度核心 → MCP 工具面；账本打开后由装配层 / 调度核心做启动恢复 | 2、5.1、9.3、9.5 |

### 12.2 top_design.md 对应

| top_design 内容 | 本文对应 |
| --- | --- |
| 6.4 的 13 个接口 | 7.1 至 7.13，签名与返回类型一致 |
| 5.8 `UserTask` / 5.10 `TaskSpec` / 5.11 `Task` / 5.13 `TaskEvent` / 5.14 `TaskResult` | 5.2 的 `user_tasks` / `tasks` / `task_events` 与 4.7 的映射 |
| 5.16 `TaskFilter` / 5.17 `TaskListPage` | 7.10、5.9 |
| 5.24 `LeadTrigger` | 5.2.4、5.8、7.11 至 7.13 |
| C1 单终态、C2 一个 Agent 最多一个活动任务 | 5.7、5.6（唯一约束冲突映射） |
| C4 各追加表自增 `seq`、不跨表比较 | 5.2.3、5.2.4、5.4、5.9 |
| C5 同 `(actor, client_request_id)` 重复调用返回同一结果 | 5.9 的自然幂等与 13.2 的幂等键边界 |
| C7 lead 触发至多一条、插件 accepted / 写入后才写 `delivered_at`，无处理确认 | 5.8、7.11、7.13；账本只记录调用，C7 由调度核心保证 |
| C8 结束用户任务的条件与结束后不再接受任务/不再投递触发 | 5.7、5.8、7.2、7.4、7.11、7.12 |
| C9 每个子任务归属用户任务、`request` 不截断 | 5.2.1、5.2.2、5.5、7.1、7.4 |
| C10 / C12 worker 由 hub 通过 SDK 启动、休眠与恢复；恢复失败置 `offline`、任务 `failed` 并写触发 | 5.7 的 `running` / `blocked → failed`、5.8、7.5、7.11；账本只记录 `assignee` 与状态 |
| C11 `task.assign` 必须带 `workspace`，任务绑定 workspace | 5.2.2、5.5、5.6、7.4 |
| C13 一个 hub 同一时刻绑定一个 lead，触发由对应插件写入 lead session | 5.2.4、5.8、7.11 至 7.13 |
| 3、4 的类型与枚举 | 4.7、5.2、5.5、7 的参数类型 |
| top_design 8 的错误码与 9 的配额 | 5.6、5.5、7 的各接口错误 |

### 12.3 函数覆盖表

| 接口 / 元素 | 接口规格 | 调用时序 | 其他 |
| --- | --- | --- | --- |
| `open_user_task` | 7.1 | 8.1 | 5.2.1、5.5、9.1 |
| `finish_user_task` | 7.2 | 8.2 | 5.7、5.8、9.4 |
| `user_task` | 7.3 | 8.3 | 5.9 |
| `create_task` | 7.4 | 8.4 | 5.2.2、5.7 |
| `transition` | 7.5 | 8.5 | 5.7、9.1 |
| `attach_result` | 7.6 | 8.6 | 5.2.2、5.7、5.9 |
| `task` | 7.7 | 8.7 | 4.7 |
| `result` | 7.8 | 8.8 | 5.2.2、5.9 |
| `events` | 7.9 | 8.9 | 5.2.3、5.9 |
| `page` | 7.10 | 8.10 | 5.3、5.9 |
| `append_lead_trigger` | 7.11 | 8.11 | 5.2.4、5.8 |
| `pending_lead_triggers` | 7.12 | 8.12 | 5.3、5.8 |
| `mark_lead_trigger_delivered` | 7.13 | 8.13 | 5.8、5.9 |
| hub 启动恢复（经 `transition` / `append_lead_trigger`，非账本新接口） | 5.1、5.7 | — | 9.5 |
| 共享写事务 / 写锁（`write_tx`） | 5.4 | 8.1 至 8.6、8.11、8.13 | 9.1 |
| 共享读事务（`read_tx`） | 5.4 | 8.3、8.7 至 8.10、8.12 | 9.2 |
| 共享打开校验（`StorageHandle` / `open`） | 4.2、5.1 | — | 9.3、9.5 |
| 序列化（`serde`） | 5.5 | 全部读写的行互转 | 4.7 |
| 审计投递 | 10 | 8.1、8.2、8.4、8.5、8.6、8.11、8.13 | 10 |

### 12.4 与上游文档的差异与 low design 说明

**已按 golden 对齐**：

- 持久化只保留 5 张表；账本负责 `user_tasks` / `tasks` / `task_events` / `lead_triggers`，`agents` 归注册表并与账本共用 `state/hub.db`、打开校验与写锁（datatype D1 至 D9）。
- 结果并入 `tasks.result_*`，不建独立结果表；删除 `tasks.refs`；`seq` 改为各追加表自增，不再有全局序号；旧版的同侪消息、外部事件、进度、事件游标与消息表不进入本期 schema 和接口。
- 接口严格取 top_design 6.4 的 13 个，没有额外方法；`Task` / `TaskSpec` / `TaskResult` / `TaskEvent` / `TaskFilter` / `TaskListPage` / `LeadTrigger` 字段与 top_design 5.x 一致。
- 表、字段、索引、约束按 datatype 4.1 至 4.6；配额按 top_design 9；错误码按 top_design 4.6 与 8。
- 语义按 mcp.md 与 structure.md：`task.complete` 以 `attach_result` 落结果并置 `done`；`user_task.finish` 校验活动子任务；用户任务结束后的触发不再投递；worker 轮次结束不等于完成；不引入新状态、新工具或新错误码。
- 按新的 worker SDK 架构：`tasks.workspace` 与 `TaskSpec.workspace` 非空且保存；`TaskSpec.worker` 是 lead 点名的在册 worker 名或 hub 配置中的 worker profile 名；`lead_triggers.delivered_at` 只表示 lead 注入插件 accepted / 写入，不表示模型处理，无忙碌冲突，accepted 后不重试。
- 不在账本内实现自动重启恢复、保留期清理、进度查询、worker 间通信或外部事件（proposal）；账本打开只做当前 schema 的建表与校验。hub 重启时把活动任务置失败并写触发由装配层 / 调度核心调用既有接口完成（见 9.5），账本不为重启新增接口、表或状态。

**low design 补充与决策**：

1. **共享存储打开入口**：启动顺序要求任务账本先于注册表；本文约定账本初始化时通过共享存储层打开 `state/hub.db`，按 datatype 建齐 5 张表与索引，注册表复用同一 `StorageHandle` 与写锁。共享层可拆为独立模块，接口与行为不变。
2. **当前 schema 版本**：采用 `PRAGMA user_version = 1` 作为当前 schema 标志，只做建表与版本/表存在性校验，不做迁移、备份、修复；版本不符或 `quick_check` 失败拒绝启动。datatype 只写了「共用 schema 版本」，具体数值由本文补充。
3. **账本打开不改业务状态，启动恢复经既有接口**：账本打开本身不把 `running` / `blocked` 改成别的状态、不补投触发；hub 重启后由装配层 / 调度核心对每个活动任务调用 `transition(failed)` 与 `append_lead_trigger(task_failed)`，`queued` 保持且不自动派发；注册表把有 `session_id` 的 worker 置 `idle` + `hibernated = true`；未投递触发保留。账本不新增启动恢复接口。
4. **用户任务结束与触发**：`finish_user_task` 不删除也不标记未投递的触发，由 `pending_lead_triggers` 过滤「用户任务仍为 `open`」来兑现「结束后不再投递」。被过滤的行保留在表中，本期不做保留期清理（运维边界见 proposal）。
5. **投递标记幂等**：`mark_lead_trigger_delivered` 对已投递的重复调用返回 `Ack(ok=true)`、保留首次 `delivered_at`、不再写审计。
6. **结果幂等**：schema 没有结果哈希列；`attach_result` 用 `summary` / `refs` / `usage` 的规范化等价比较判断重复提交，等价时返回该任务已有的 `done` 事件。重复提交要求 `meta.actor` 等于当前 `assignee`。
7. **状态迁移边**：5.7 是账本执行的完整迁移表；同态迁移拒绝、`transition` 不接受 `to_state = done`、`blocked → failed` 用于截止时间到期、worker 无法恢复或 hub 重启。`attempts` 只在进入 `running` 时加一；终态保留 `assignee`。`blocked → queued` 是账本保留的迁移边，本期末开放（无工具触发，调度核心不调用），未来启用时清空 `assignee`。
8. **时间顺序**：`transition.at` 与首次 `attach_result.at` 不得早于任务当前 `updated_at`；`create_task.deadline` 必须晚于创建时间。这是账本的防御性校验，调用方仍按 mcp.md 校验 `deadline` 晚于当前时间。
9. **`page` 的 `worker` 过滤**：只匹配 `tasks.assignee`，不匹配 `tasks.worker` 的点名目标；理由是 datatype 只提供 `ix_tasks_assignee_state` 索引，`TaskFilter.worker` 的类型是 `AgentId`。`limit` 在账本层按 top_design 9 夹到 1..200；mcp.md 对工具参数越界写 `invalid_argument`，由 MCP 工具面在调用前拒绝，账本仍保留边界兜底。
10. **`events` 上限**：本文不设单次返回条数上限（top_design 6.4 未定义），调用方按最后一条 `seq` 续取；旧设计中的 200 条批上限不再保留。
11. **原文存储失败**：`request` 为空或类型错返回 `invalid_argument`；SQLite 写入拒绝完整原文返回 `unavailable`，绝不截断。`TaskSpec.goal` / `acceptance` / `workspace` 与 `TaskResult.summary` / `refs` 的超限一律返回 `invalid_argument`。
12. **审计**：`layer = ledger`，`kind` 取接口名；只在提交且实际写入行时投递；`args` 不含正文，但保留短 `cause`；`request_bytes` / `summary_bytes` / `refs_count` 只记长度或数量。
13. **`pending_lead_triggers` 限额**：`limit` 默认 50，账本层夹到 1..200；该限额是内部防御，不新增 MCP 参数。
14. **错误承载**：除两个返回 `Ack` 的接口外，失败抛 `LedgerError`；`user_task` / `task` / `result` 的「不存在」用 `None` 表达，`events` 用空元组，`page` 用空页，不把查询无结果映射成 `not_found`。
15. **事件/结果空语义**：`events` 不因任务不存在报 `not_found`；`result` 只在 `done` 时返回 `TaskResult`；`attach_result` 的 `result_summary` 必须非空，`refs` 为空时存空数组，`usage` 可为 `NULL`。
16. **内部原因常量**：`create_task` 的创建事件 `cause` 固定为 `"created"`，`attach_result` 的完成事件 `cause` 固定为 `"result_attached"`；这些是账本内部约定的短句，不是业务枚举。`transition` 的 `cause` 由调用方传入并按 512 B 校验。
17. **workspace 校验分工**：账本只校验 `TaskSpec.workspace` 非空、绝对路径与 4096 B 上限并原样保存；允许根目录校验由 MCP 工具面按 hub 配置执行，worker 会话的 workspace 绑定与「同 workspace 才能派发 / 恢复」由调度核心与注册表校验。账本不读取 hub 配置，也不保存允许根目录。
18. **`delivered_at` 语义**：账本不判断模型是否处理，也不把 `lead/inject` 的 accepted 当作处理确认；`mark_lead_trigger_delivered` 由调度核心在 lead 注入适配器返回 accepted 后调用。Claude Code channel 在未启用时可能被静默丢弃、hub 仍记 accepted，是该路径已接受的风险，账本不区分。

### 12.5 与 proposal.md 的边界

proposal 中列出的外部事件输入、进度、专用可视化、运维管理、容灾与自动恢复以及 worker 间通信，本文均不实现、不建表、不提供接口；worker runtime 由 hub 的 worker 适配器通过 DSH / Claude SDK 启动、恢复与结束，这不改变账本的 5 张表与 13 个接口。本文的 5 张表与 13 个接口是本期的冻结范围；恢复其中一项前需先改 [structure.md](../structure.md) 与 [datatype.md](../datatype.md)，再同步本文。

## 13. 未决问题

### 13.1 已决策

- **5 张表与共享存储**：结果并入 `tasks`，不建独立结果表；不建全局序号表，各追加表自增 `seq`；`agents` 归注册表，与账本共用文件、打开校验与写锁（2026-12-27）。
- **账本只做当前 schema**：打开时建表/校验；不做 schema 迁移、备份、恢复、保留期清理与自动重启恢复；打开不改业务状态（2026-12-27）。
- **接口与契约**：采用 top_design 6.4 的 13 个接口与类型；不新增接口；`TaskFilter.worker` 只匹配 `assignee`；`events` 按 `task_events.seq` 增量（2026-12-27）。
- **状态机**：5.7 的迁移表；同态迁移拒绝；`transition` 不接收 `to_state = done`；`attach_result` 是唯一完成入口；C1 单终态与 C2 唯一索引由数据库兜底；进入 `running` 时 `attempts` 加一（2026-12-27）。
- **用户任务**：`request` 不截断；`finish_user_task` 先校验没有 `queued` / `running` / `blocked` 子任务，同一 outcome 重复提交幂等成功；结束后新 `create_task` 与 `append_lead_trigger` 返回 `conflict`（2026-12-27）。
- **结果与幂等**：结果三列与 `state = done`、`running → done` 事件同一事务；无结果哈希列时以三字段规范化等价判断幂等，等价返回首次 `done` 事件；结果只允许 `done` 时非空（2026-12-27）。
- **lead 触发**：账本不在 `transition` / `attach_result` 中自动写触发，由调度核心调用 `append_lead_trigger`；只在用户任务 `open` 时生成；`pending_lead_triggers` 按 `seq` 升序、仅取未投递且用户任务仍 `open` 的行；C7 的至多一条由调度核心保证（2026-12-27）。
- **投递标记**：`mark_lead_trigger_delivered` 填 `delivered_at`，重复调用幂等成功、保留首次时间、不写审计；不检查用户任务状态（2026-12-27）。
- **hub 重启恢复**：账本打开不修改任务；装配层 / 调度核心经 `transition` 将上一运行 `running` / `blocked` 任务置 `failed` 并 `append_lead_trigger(task_failed)`，`queued` 保持且不自动派发；休眠 worker 与未投递触发保留；不新增恢复接口、表或状态（2026-12-27）。
- **workspace**：`tasks.workspace` 与 `TaskSpec.workspace` 非空，账本校验绝对路径与 4096 B 并原样保存；允许根目录校验归 MCP 工具面，会话 workspace 绑定校验归调度核心与注册表（2026-12-27）。
- **lead 触发投递语义**：`delivered_at` 表示 lead 注入插件 accepted / 写入，不是模型处理；无处理确认、无忙碌冲突；插件按 `trigger_seq` 去重，accepted 后不重试，`unavailable` 留队列（2026-12-27）。
- **分页**：`page` 按 `updated_at DESC, task_id DESC`，取 `limit + 1` 行判断下一页，游标不透明、解码失败返回 `invalid_argument`；`limit` 夹到 1..200（2026-12-27）。
- **错误与审计**：错误码只用 top_design 4.6 的 `invalid_argument` / `not_found` / `conflict` / `unavailable` / `internal`，不产生 `denied` / `timeout`；审计 `layer = ledger`，只在实际写入提交后投递，不写正文（2026-12-27）。
- **旧模型清除**：旧版的任务结果独立表、消息表、事件表、事件游标、进度表、全局序号表、任务血缘 `tasks.refs`、旧分期口径与本文件之外的同侪/事件/进度接口全部不进入本期设计（2026-12-27）。

### 13.2 仍未决

- **跨重启的请求幂等**：C5 要求同 `(actor, client_request_id)` 重复调用返回同一结果，但本期 5 张表没有持久化请求键的位置，本文明确账本不按 `client_request_id` 去重；`open_user_task`、`create_task`、`append_lead_trigger` 的重复提交去重依赖 MCP 工具面的内存表。hub 重启后内存表丢失，窗口内重发可能新建用户任务、子任务或触发。是否在后续增加持久化幂等键（需要改 schema）尚未决定。
- **启动恢复细节**：调度核心 / 装配层对上一运行活动任务调用 `transition(failed)` 与 `append_lead_trigger(task_failed)` 的执行顺序、失败任务的 `cause` 文案与并发保护，以及用户任务已结束时的触发过滤，留 low design；账本只提供既有接口。
- **workspace 路径规范化**：账本按原样保存 `TaskSpec.workspace`，不做符号链接、相对段或大小写归一；允许根目录匹配与路径存在性校验的具体规则（是否取真实路径）需在工具面与调度核心侧确认，账本不擅自改写路径。

# design spec：专用看板与查看器（未来设计，非本期）

> 状态：**非本期提案设计**。本文对应 [proposal.md](../proposal.md) 第 3 节「专用看板与查看器」，描述将来如果恢复专用看板时的设计方向。**本文所有能力均为未来设计或拟新增，不是本期已实现、已承诺或计划内交付的功能；恢复前必须先按第 4 节修改 golden 文档。**
> 上游依据：本期边界见 [structure.md](../structure.md)「不在本期」与 [proposal.md](../proposal.md)；SQLite 五张表与当前 worker 状态查看口径见 [datatype.md](../datatype.md)；注册表当前状态见 [registry.md](registry.md)；任务账本与审计文件格式见 [task_ledger.md](task_ledger.md)、[top_design.md](../top_design.md) 与 [audit_log.md](audit_log.md)；worker 运行时适配见 [runtime_adapters.md](runtime_adapters.md)，worker 进程回收、休眠与恢复见 [process_manager.md](process_manager.md)；MCP 工具面见 [mcp.md](../mcp.md)。
> 本文只写未来设计方向、文件契约与测试边界，不含 Python 实现与 SQL 语句。

## 1. 定位与非本期声明

**本期不提供专用看板与查看器。** 本期不内建以下能力：

- 不内建看板导出：不生成 `state/dashboard/state.json`、`state.js`、`events.jsonl` 与 `index.html`；
- 不提供浏览器 `file://` 页面、桌面窗口，也不提供 `dashboard` 子命令（包括 `dashboard --text` 与一次性导出命令）；
- 不新增看板 MCP 工具、看板专用表或看板专用只读查询接口；
- 不提供看板写操作（暂停、重派、重启）与审计检索页。

**当前替代方案**：用任意 SQLite 只读客户端打开 `state/hub.db`，直接读 `agents` 表（含 `runtime`、`workspace`、`hibernated` 等当前字段）；需要任务详情时按 `agents.current_task = tasks.task_id` 关联 `tasks`，需要用户任务时按 `tasks.user_task_id` 关联 `user_tasks`。审计直接读 `state/audit/` 下的 JSON Lines。详见第 2.1 节。

本文后续凡写「未来」「拟新增」「恢复后」的内容，均指 proposal 第 3 节恢复后的设计，不代表本期交付物。定位上，未来的专用看板是 hub 的**只读输出端**：把当前 SQLite 与审计文件投影成可在本机直接读取的文件，不参与业务判定、不写回业务状态、不监听任何端口。

## 2. 本期替代与边界

### 2.1 本期替代

| 查看需求 | 本期做法 | 主要数据 |
| --- | --- | --- |
| 当前 worker session | 任意 SQLite 只读客户端直接查 `agents` | `agent_id`、`profile`、`runtime`、`role`、`capabilities`、`workspace`、`state`、`hibernated`、`current_task`、`session_id`、`updated_at` |
| worker 休眠与恢复线索 | 直接读 `agents`，不推断进程是否存活 | `state`、`hibernated`、`runtime`、`workspace`、`session_id`；`state = idle` 且 `hibernated = true` 表示 runtime 进程已结束、会话可按 `session_id` 恢复；`offline` 不可恢复；`runtime` 决定恢复时使用哪个适配器 |
| 当前任务与归属 | 按 `agents.current_task = tasks.task_id` 关联；需要用户任务时再按 `tasks.user_task_id` 关联 `user_tasks` | `tasks.task_id`、`state`、`goal`、`deadline`、`workspace`、`assignee`、`worker`、`attempts`、`updated_at` 等 |
| 状态历史 | 只读 `task_events` | `seq`、`task_id`、`from_state`、`to_state`、`cause`、`at`；`seq` 只在本表比较 |
| 触发与投递 | 只读 `lead_triggers` | `seq`、`user_task_id`、`task_id`、`kind`、`at`、`delivered_at` |
| 审计 | 直接读 `state/audit/` 下的 JSON Lines | 本期不提供查询命令、过滤、校验、轮转或保留期 |

本期不维护看板快照或文件协议，查看的是数据库与文件的当前值，没有额外的导出延迟。`state/hub.db` 的五张表与索引见 [datatype.md](../datatype.md)；`agents` 展示口径见其第 5 节；任务状态与账本字段口径见 [task_ledger.md](task_ledger.md)；worker runtime 的启动、恢复与休眠见 [structure.md](../structure.md)「worker 休眠与恢复」与 [spec.md](../spec.md)「会话生命周期」；各追加表的 `seq` 互相独立，不能跨表比较。

### 2.2 本期事实与未来边界

| 本期事实 | 对未来看板设计的约束 |
| --- | --- |
| hub 按 worker profile 通过 DSH / Claude Code 原生 SDK 启动、恢复与结束 worker runtime；每个活跃 worker 一个进程，worker 会话绑定 `profile` 与 `workspace`；休眠表示 runtime 进程已结束、会话可按 `session_id` 恢复。 | 未来看板只读 `agents` 的 `state`、`hibernated`、`runtime`、`workspace`、`session_id`；不能展示进程号、进程组、stdio、重启次数或日志，也没有进程表数据源；不得据此推断进程是否存活，更不得启动、恢复或结束 worker runtime。 |
| hub 不创建、不关闭、不托管 lead session；lead 是用户在 DSH 或 Claude Code 中打开的已有会话，也是唯一用户接口，hub 只经本机 `state/run/lead.sock` 的 lead 注入插件追加状态变化并触发下一轮。 | 未来看板不能创建、注入或关闭 lead session，不能成为用户入口；lead 不登记在 `agents` 中；看板不能借 lead 注入适配器或插件下发任何消息。 |
| 本期不自动恢复在途任务、不自动重建会话、不自动重派；worker 休眠与恢复由 lead 点名后的调度核心按需触发。 | 未来看板的失败只能是只读输出失败，不能触发重派、启动 / 恢复 / 结束 worker runtime、会话重建或自动恢复；本文的未来基线保持只读。 |
| 本期 SQLite 只有 `user_tasks`、`tasks`、`task_events`、`lead_triggers`、`agents` 五张表；没有模板表、进程表、进度表、外部事件表或 worker 间消息表；`agents` 已含 `runtime`、`workspace`、`hibernated` 等当前字段。 | 未来看板的数据源只能是这五张表与审计 JSON Lines；不得在文档或实现中假设不存在的表、字段或时间线。 |
| 追加表的 `seq` 各自独立，不能跨表比较。 | 未来时间线与游标按「表名 + 本表 `seq`」处理，不按共享全局序号合并。 |
| 本期 MCP 共 11 个工具，不含看板专用工具或看板查询接口。 | 未来看板不新增 MCP 工具；查看器只读文件，不通过 MCP 访问 hub。 |
| 本期审计只有 JSON Lines，没有查询 CLI，也没有健康摘要文件。 | 未来审计健康必须以 proposal 第 4 节的审计运维扩展为前提；未恢复时显示未知，不伪造红色健康位。 |
| worker profile 由 hub 配置定义并有唯一运行时类型，`agent.list` 只读展示，不在 SQLite 建表。 | 未来看板可以展示 `agents.profile` 与 `agents.runtime` 等字段，但不得在 hub 里另建 profile / 模板表，也不得解释 hub 配置里的工具与权限。 |

## 3. 未来范围（非本期）

以下均为恢复专用看板后的拟新增范围，不是本期交付物。

### 3.1 本未来设计包含

| 未来能力（均拟新增） | 内容 | 说明 |
| --- | --- | --- |
| 看板导出 | `state/dashboard/` 下的 `state.json`、`state.js`、`events.jsonl`、`index.html` | 只读消费 SQLite 与审计文件，写文件不写业务库 |
| 浏览器页 | 用 `file://` 打开 `index.html`，由 `state.js?_=时间戳` 加载快照 | 不建监听端口，不依赖 HTTP |
| 桌面窗口 | 本机窗口读取 `state.json` 与 `events.jsonl`；原设计方向为 Tkinter | 与浏览器页互不依赖 |
| `dashboard --text` | 在终端打印同一份一屏快照 | 未来 CLI，不是本期入口 |
| 快照组装与裁剪 | 组装 `agents`、`tasks` 与计数，按状态优先级裁剪 | 数据来源见 5.1 |
| 调度与失败处理 | 周期检查、脏标记唤醒、合并窗口、原子写、失败保留旧文件 | 是否放进 hub 进程见 9.2 |
| 审计健康（条件） | 读取 proposal 第 4 节恢复后可能提供的审计健康摘要 | 本期没有该摘要文件 |

### 3.2 依赖其他提案才有的内容

| 未来内容 | 依赖 | 本文的处理 |
| --- | --- | --- |
| 进度时间线 | proposal 第 2 节（恢复进度采集、进度存储与进度查询工具） | 本设计不以进度为数据源；只有进度恢复后，才按 5.7 另行扩展，不能预先假造。 |
| 进程表与进程级展示 | 当前没有进程表或进程级持久字段；需另立提案与数据源设计并先改 golden | worker runtime 进程由 hub 按 worker profile 与 workspace 启动、恢复和结束，但 `agents` 只有 `runtime`、`state`、`hibernated`、`session_id`；本设计不展示 pid、进程组、stdio、重启次数或日志，也不从会话状态推断进程。 |
| 外部事件时间线 | proposal 第 1 节 | 本期与本文都不纳入；恢复后另行设计。 |
| worker 间消息 | 其他信息模块（本项目不承担） | 不建消息表、不加入看板时间线。 |
| 审计检索页 | proposal 第 4 节（审计运维、查询 CLI、过滤与格式化） | 不在本未来设计；本设计只保留条件性的审计健康摘要。 |
| 看板写操作（暂停、重派、重启） | proposal 第 3 节明确不在只读看板基线内，恢复时先改 golden 并另立设计 | 本文的只读基线不包含；即使将来保留，也不得让看板启动、恢复或结束 worker runtime、创建或注入 lead session、或自动恢复在途任务。 |

## 4. 对 golden 的扩展点（恢复前）

恢复看板前必须先修改以下 golden 文档；下表是本文建议的扩展点，均未在本期发生。

| golden 位置 | 需要的扩展 | 本文建议 | 本期状态 |
| --- | --- | --- | --- |
| [structure.md](../structure.md) | 新增未来的看板只读输出部件与输出文件；从「不在本期」移出专用看板；保留只读、零端口边界 | 作为只读输出端，不改派活、记账与触发链路 | 未修改 |
| [top_design.md](../top_design.md) | 新增未来类型（`Snapshot`、`DashboardConfig`、`DashboardEvent`、`ExportHealth`、条件性的 `AuditHealth`）与未来接口 | 接口只服务只读输出，不暴露 MCP 工具 | 未修改 |
| [datatype.md](../datatype.md) | 不新增持久化表；只读现有五张表 | 看板自身的事件流是文件而非 SQLite 表；只读 `agents` 的 `runtime`、`workspace`、`hibernated` 等当前字段；进度表只有在 proposal 第 2 节恢复后才另行增加 | 未修改 |
| [mcp.md](../mcp.md) | 不新增工具 | 看板写操作如需存在，另立提案，不并入当前 11 个工具 | 未修改 |
| 配置 | 新增未来的 `[dashboard]` 配置节（目录、周期、配额等） | 本期没有看板配置项 | 未修改 |
| CLI | 新增未来的 `dashboard` 子命令（如 `--text`、一次性导出、桌面窗口） | 本期 CLI 只保留 `run` 与 `mcp --stdio` | 未修改 |
| 审计 | 若未来看板在 hub 内写失败审计，需要定义记录层与 `kind`；审计健康需要 proposal 第 4 节提供摘要 | 失败审计是条件能力；本期不新增审计层或摘要文件 | 未修改 |

本文建议的未来内部接口如下（尚未写入 top_design.md；`mark_dirty` 与 `close` 是装配层内部入口，不是 MCP 工具）：

```python
export(meta: RequestMeta | None = None) -> str
schedule(interval_s: int = 2) -> None
mark_dirty(source: str) -> None
close(timeout_s: int = 5) -> None
```

本文建议由 `export` 自己用只读连接读取 SQLite 并组装快照，不新增 `snapshot_provider` 一类跨部件取数接口；组装、裁剪、时间线与写盘都在看板这一只读输出端内部完成。这样不要求注册表或任务账本反向依赖看板，也与 proposal 第 3 节「优先只读消费 SQLite」一致。

**已按 golden 对齐**：本文不修改 golden，也不要求本期同步 golden；文中已按当前 [structure.md](../structure.md)、[top_design.md](../top_design.md)、[datatype.md](../datatype.md) 与 [mcp.md](../mcp.md) 的口径对齐，不把进程、进度、模板或看板写操作写成当前能力，不新增本期 MCP 工具或持久化表。相对 golden 的补充仅是未来设计细节（文件协议、配额、调度与失败语义）；剩余问题见 9.2。恢复看板时，上表扩展点需要与 golden 在同一轮一起修改。

## 5. 设计方向（未来设计）

### 5.1 数据源与快照口径

| 未来快照块（拟新增） | 数据源 | 读取字段与口径 |
| --- | --- | --- |
| Worker session 卡片 | `agents` | `agent_id`、`profile`、`runtime`、`role`、`capabilities`、`workspace`、`state`、`hibernated`、`current_task`、`session_id`、`updated_at`；`state` 与 `hibernated` 正交；不读取任何进程字段 |
| 任务板 | `tasks` | `task_id`、`user_task_id`、`goal`、`acceptance`、`deadline`、`workspace`、`worker`、`capabilities`、`state`、`assignee`、`attempts`、`created_at`、`updated_at`；完整结果正文不放进快照 |
| 时间线 | `task_events` | `seq`、`task_id`、`from_state`、`to_state`、`cause`、`at`；首轮只取该表尾部 200 条 |
| 触发摘要 | `lead_triggers` | 待投递与已投递计数，字段来自 `seq`、`user_task_id`、`task_id`、`kind`、`at`、`delivered_at`；`seq` 只在本表比较 |
| 用户任务摘要 | `user_tasks` | `user_task_id`、`state` 与计数；默认不导出 `request` 全文 |
| 审计健康（条件） | 未来审计健康摘要 | 仅在 proposal 第 4 节恢复后读取；本期没有该文件，未恢复时显示未知，不判红 |

- 未来看板只开只读 SQLite 连接（`mode=ro`），直接读上述五张表，读取的是最近一次已提交状态；不经过任务账本或注册表的写接口，也不经过 worker 适配器或 lead 注入适配器，不写业务表，也不占用业务连接池。
- 未来快照不内嵌 `user_tasks.request` 全文与完整的 `tasks.result_summary`；任务正文中的 `goal`（≤ 8 KiB）与 `acceptance`（≤ 2 KiB）可按需展示，完整内容仍由 SQLite 只读客户端直接查询。这是针对敏感内容与快照大小的建议，见 9.2。
- 未来看板不读取进度、进程、外部事件或 worker 间消息；它们的依赖关系见 3.2 与 5.7。
- 未来看板把 `hibernated` 当作与 `state` 正交的快照字段：`state = idle` 且 `hibernated = true` 只表示该 worker 会话可从 `session_id` 恢复，不表示进程仍在运行、也不表示看板会触发恢复；`offline` 行按不可恢复展示。
- 未来看板不扫描审计卷、不重建哈希链；审计的当前替代是直接读 JSON Lines，未来导出链路只读取条件性的健康摘要，见第 7 节。

### 5.2 未来设计结构

下图是恢复看板后的拟新增结构（非本期）。`Z_CUR` 分区只作本期替代对照，不属于未来导出链路；图中未来节点、文件和接口均未在本期实现。

```mermaid
flowchart TB
    CFG["未来 [dashboard] 配置"]
    HUB["hub 装配层（未来接线）<br/>状态写入成功后 mark_dirty"]
    DB["SQLite state/hub.db<br/>五张表只读"]
    AUD["审计文件 state/audit/<br/>JSON Lines"]
    AUDH["未来 read_audit_health()<br/>仅在 proposal 第 4 节恢复后"]

    subgraph Z_CUR["本期替代（对照，不是本设计功能）"]
        ALT["任意 SQLite 只读客户端<br/>直接读审计 JSON Lines"]
    end

    subgraph Z_READ["未来快照与导出（只读）"]
        SNAP["assemble_snapshot()<br/>读五张表并组装"]
        TR["trim_snapshot()<br/>任务裁剪与配额"]
        CNT["build_counters()<br/>计数与导出状态"]
        EV["build_events()<br/>task_events 时间线"]
        SER["serialize()<br/>state.json / state.js"]
        AW["atomic_write()<br/>临时文件 → fsync → rename"]
    end

    subgraph Z_SCHED["未来调度（非本期）"]
        SCH["schedule(interval_s)<br/>后台周期"]
        DRT["mark_dirty(source)<br/>只唤醒"]
        DEG["publish_degraded()<br/>失败保留旧文件"]
    end

    subgraph Z_VIEW["未来查看器（只读）"]
        BR["浏览器页<br/>file:// 打开 index.html"]
        DESK["桌面窗口 / dashboard --text<br/>读 state.json 与 events.jsonl"]
    end

    F_JSON["state/dashboard/state.json（拟新增）"]
    F_JS["state/dashboard/state.js（拟新增）"]
    F_EV["state/dashboard/events.jsonl（拟新增）"]
    F_HTML["state/dashboard/index.html（拟新增）"]

    ALT -- "只读 agents/tasks" --> DB
    ALT -- "只读 JSON Lines" --> AUD
    HUB -- "业务写入（本期既有）" --> DB
    HUB -- "变更通知（可选）" --> DRT
    DB -- "五张表行" --> SNAP
    AUD -- "未来健康摘要（条件）" --> AUDH
    AUDH -- "AuditHealth（条件）" --> CNT
    CFG -- "周期" --> SCH
    CFG -- "裁剪配额" --> TR
    DRT -- "唤醒" --> SCH
    SCH -- "每轮组装" --> SNAP
    SNAP -- "裁剪前快照" --> TR
    TR -- "裁剪后快照" --> CNT
    TR -- "裁剪后快照" --> SER
    SNAP -- "事件增量" --> EV
    EV -- "事件尾部" --> SER
    CNT -- "counters" --> SER
    EV -- "追加行" --> F_EV
    SER -- "字节" --> AW
    AW -- "替换" --> F_JSON
    AW -- "替换" --> F_JS
    AW -- "缺失时复制" --> F_HTML
    SCH -- "失败时" --> DEG
    DEG -- "降级字节" --> SER
    F_JS -- "加载" --> BR
    F_HTML -- "页面" --> BR
    F_JSON -- "读取" --> DESK
    F_EV -- "读取" --> DESK
```

未来数据流只有只读 SQLite 与文件，不经过 worker 适配器、lead 注入适配器、lead 注入插件或 MCP 工具面。`mark_dirty` 是可选优化：没有它时，周期轮询仍会重新读取 SQLite 并导出。

### 5.3 快照、裁剪与配额

未来 `Snapshot` 建议只包含输出所需的投影：

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `generated_at` | `Timestamp` | 未来快照的生成时间 | 无 |
| `agents` | `tuple[AgentDescriptor, ...]` | 来自 `agents` 表的 worker session 快照，按 `agent_id` 升序 | `()` |
| `tasks` | `tuple[Task, ...]` | 来自 `tasks` 表、经裁剪的当前任务 | `()` |
| `counters` | `dict[str, int]` | 计数与导出状态位，见下表 | `{}` |

未来 `agents` 投影沿用当前 `AgentDescriptor`，包含 `runtime`、`workspace` 与 `hibernated`；其中 `hibernated` 与 `state` 正交，只表示会话可恢复，不表示进程存活或看板会触发恢复。

未来 `state.js` 的事件尾部单独生成，不放进 `Snapshot` 的 JSON 主体。未来 `DashboardEvent` 是看板自身的事件行（内部结构，不跨进程、不落 SQLite），字段建议为 `seq`、`key`、`at`、`kind`、`task_id`、`agent_id`、`from_state`、`to_state`、`summary`；其中 `kind` 只来自 `task.state`、`agent.state` 与 `dashboard.start`；worker 的 `hibernated` 只作为快照字段展示，不单独生成事件；进度相关取值只有 5.7 的依赖恢复后才讨论，进程级数据不在本设计范围。`task_events.seq` 与 `lead_triggers.seq` 不共享序号；看板事件的 `seq` 来自自身文件尾部，不能与账本表序号比较。

任务超过上限时按状态优先级裁剪：

| 优先级 | 状态 | 每态上限 | 排序 | 说明 |
| --- | --- | --- | --- | --- |
| 1 | `running` | 200 | `updated_at` 降序、`task_id` 降序 | 在飞任务最需要被看见 |
| 2 | `blocked` | 200 | 同上 | 等待决策或补信息 |
| 3 | `queued` | 200 | 同上 | 积压需要可见，但可最后截断 |
| 4 | `done` | 100 | 同上 | 最近完成 |
| 5 | `failed` | 100 | 同上 | 最近失败 |
| 6 | `cancelled` | 100 | 同上 | 最近取消 |

- 任务总数上限 `max_tasks = 500`；按优先级依次填，同一状态超过每态上限时丢弃更旧条目并把 `counters.tasks_truncated` 置 `1`。这些数值是未来建议值，不是本期配额。
- `counters` 建议保留：`schema_version`（固定 `1`）、`agents_online` / `agents_idle` / `agents_busy` / `agents_offline` / `agents_hibernated`、`tasks_queued` / `tasks_running` / `tasks_blocked` / `tasks_done` / `tasks_failed` / `tasks_cancelled`、`tasks_exported`、`tasks_truncated`、`user_tasks_open` / `user_tasks_done` / `user_tasks_cancelled`、`lead_triggers_pending` / `lead_triggers_delivered`、`events_tail`、`export_ok` / `export_failed_at` / `export_last_ok_at`、`stale_after_s`；`agents_hibernated` 与 `agents_idle` / `agents_busy` 正交，对应 `hibernated = true` 的会话数。
- 不设置 `processes_*`、进程存活或进度类计数；审计健康计数 `audit_backpressure`、`audit_degraded`、`audit_last_ok_at` 只在 proposal 第 4 节恢复并存在健康摘要契约后加入，缺省时查看器显示未知，不以 `0` 冒充健康。
- `events.jsonl` 只保留尾部 `events_tail = 200` 条给 `state.js`；文件超过 `events_max_bytes = 8 MiB` 时滚动到 `events_keep_lines = 2000` 行。被裁掉的任务与更早历史仍在 SQLite 或审计文件中，可用只读客户端查询。
- 快照不设单字段字节上限之外的额外目标限制；完整任务原文与结果正文不进入快照，避免看板文件随用户任务变大。

### 5.4 文件协议、原子写与只读消费

未来导出拟新增以下四个文件，全部位于 `state/dashboard/`（本期不创建）：

| 文件（均拟新增） | 内容 | 未来写入者 | 未来读者 | 原子性 |
| --- | --- | --- | --- | --- |
| `state.json` | 一份未来 `Snapshot` 的紧凑 JSON | 未来导出 | 桌面窗口 | 整文件替换 |
| `state.js` | `window.__HUB_STATE__` 与 `window.__HUB_EVENTS__` 两个全局 | 未来导出 | 浏览器页 | 整文件替换 |
| `events.jsonl` | 一行一条未来 `DashboardEvent` | 未来导出 | 桌面窗口；导出自身读尾部 | 追加并 `fsync`；滚动时整文件替换 |
| `index.html` | 静态页，加载 `state.js` 并展示快照 | 首次缺失时从包内复制 | 浏览器页 | 整文件替换 |

- 目录权限拟为 `0700`、文件权限拟为 `0600`；`state/` 已由 `.gitignore` 忽略，看板文件不进入版本库。
- 编码拟统一 UTF-8、不带 BOM、换行 `\n`；时间拟为 ISO 8601 UTC 毫秒字符串；JSON 紧凑、键顺序固定；中文原样写出。
- 未来 `state.json` 的顶层键顺序建议为 `generated_at`、`agents`、`tasks`、`counters`；`state.js` 由两行组成，第一行赋值 `window.__HUB_STATE__`，第二行赋值 `window.__HUB_EVENTS__`，`events` 与 `state.json` 必须来自同一份快照与同一批事件。
- 未来浏览器页拟用 `file://` 打开 `index.html`，以 `<script src="state.js?_=时间戳">` 加载快照，查询串只用于绕过缓存，不改变文件内容；不建立任何监听端口。
- 未来 `events.jsonl` 每行一个对象，字段顺序固定；单行摘要超长时截断并标注。写入时先追加事件、再替换 `state.js`，最后替换 `state.json`，避免时间线领先于状态文件。
- 未来整文件写入拟走同目录临时文件 → `fsync` → `rename` → 目录 `fsync`；临时文件需权限一致，失败时删除临时文件并保留旧文件，重试一次。启动时可清理过期临时文件。
- 未来 `index.html` 拟在缺失时复制，已存在时不覆盖，以免抹掉用户自定义页面；包内静态页缺失时只告警，不中断导出。
- 未来查看器只读消费这些文件：浏览器读取 `index.html` 与 `state.js`，桌面窗口读取 `state.json` 与 `events.jsonl`，`dashboard --text` 打印同一份快照的一屏视图。查看器不写文件、不调用 hub、不建立端口。本期替代中的 SQLite 只读客户端不依赖这些文件。

### 5.5 调度、脏标记与合并窗口

未来若采用 hub 内后台导出，建议的配置如下（均为拟新增，不是本期配置项）：

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `state_dir` | `str` | 状态目录，相对 hub 工作目录 | `"state/dashboard"` |
| `interval_s` | `int` | 周期导出的秒数，建议限制在 1..60 | `2` |
| `coalesce_ms` | `int` | 变更通知的合并窗口 | `250` |
| `full_refresh_s` | `int` | 无变更也强制导出的兜底周期 | `60` |
| `max_tasks` | `int` | 快照内任务总数上限 | `500` |
| `max_active_per_state` | `int` | 活跃态每态最多导出条数 | `200` |
| `max_terminal_per_state` | `int` | 终态每态最多导出条数 | `100` |
| `events_tail` | `int` | 给查看器的事件尾部条数 | `200` |
| `events_max_bytes` | `int` | `events.jsonl` 滚动阈值 | `8388608` |
| `events_keep_lines` | `int` | 滚动后保留的行数 | `2000` |
| `stale_after_s` | `int` | 查看器判「陈旧」的秒数 | `120` |
| `close_timeout_s` | `int` | 关闭时等待最后写完成的秒数 | `5` |
| `error_publish_interval_s` | `int` | 降级快照两次重写的最小间隔 | `10` |
| `error_audit_interval_s` | `int` | 失败审计的最小间隔（条件启用时） | `60` |

- 未来 `schedule(interval_s=2)` 启动后台导出线程后立即返回；周期等待用单调时钟，每 `interval_s` 醒来一次作为漏通知的兜底，每 `full_refresh_s = 60` 秒至少强制导出一次。
- 未来 hub 装配层可在注册表或任务账本成功写入后调用 `mark_dirty(source)`；它只置脏并唤醒等待线程，不取数、不写文件、不阻塞业务。没有该通知时，周期轮询仍然正确。
- 线程醒来后先在 `coalesce_ms = 250` 毫秒内合并同一波通知，再读取 SQLite 并组装快照；导出进行中再次置脏，本轮结束后应立即再跑一轮，不丢新变更。
- 未来无变更时可跳过写盘：比较 `agents`、`tasks`、计数与 `export_ok`，忽略 `generated_at` 等时间字段；`export_ok` 从 `0` 回到 `1` 必须算变化。首次启动、关闭前与兜底周期不跳过。
- 未来 `close(timeout_s=5)` 拟置停止标志并做最后一次写；超时只记日志，不让 hub 卡在关闭路径上。关闭后不再接受新的导出或变更通知。

下图是一次未来周期导出的拟新增时序（非本期；图中箭头计数与下方编号一一对应）：

```mermaid
sequenceDiagram
    autonumber
    participant H as hub 装配层（未来接线）
    participant S as 未来 schedule
    participant D as 未来 mark_dirty
    participant E as 未来 export
    participant DB as SQLite 只读连接
    participant F as state/dashboard 文件

    H->>S: schedule(interval_s)（未来调用）
    S->>S: 校验参数并启动后台线程
    S-->>H: 返回 None（立即返回）
    H->>D: mark_dirty(source)（可选通知）
    D-->>S: 唤醒等待
    S->>S: 在合并窗口内合并同一波通知
    S->>E: export(meta)
    E->>DB: 以 mode=ro 读取五张表
    DB-->>E: 当前行数据
    E->>E: 组装快照、裁剪任务、生成时间线、计算计数
    E->>F: 原子写 state.json/state.js，追加 events.jsonl，必要时复制 index.html
    F-->>E: 写入完成或保留旧文件
    E-->>S: 返回状态目录路径或错误
    S->>S: 清脏标记，等待下一周期或唤醒
```

1. 未来 hub 装配层把 `interval_s` 交给 `schedule`，定义后台导出；这是未来接线，不是本期调用。
2. `schedule` 校验参数并启动后台线程，线程持有停止标志与脏标记。
3. `schedule` 立即把 `None` 返回给装配层，首轮导出在后台进行。
4. hub 的注册表或任务账本写成功后，装配层可选调用 `mark_dirty(source)`；它不是业务接口，不等待返回值。
5. `mark_dirty` 唤醒正在等待的 `schedule` 线程。
6. 线程在合并窗口内合并同一波通知，只准备一次取数。
7. 线程调用未来 `export(meta)`，进入只读导出。
8. `export` 以 `mode=ro` 打开 SQLite 并读取五张表，取得最近一次已提交状态。
9. SQLite 返回行数据；`export` 不写库。
10. `export` 在内部组装快照、裁剪任务、从 `task_events` 生成时间线并计算计数。
11. `export` 原子写 `state.json` 与 `state.js`，追加 `events.jsonl`，必要时复制 `index.html`。
12. 文件系统返回写入完成；任一步失败时旧文件保留，控制权回到 `export`。
13. `export` 向线程返回状态目录路径或错误。
14. 线程清脏标记并等待下一周期或下一次唤醒；失败时保留脏标记，下一轮重试。

### 5.6 失败处理与降级

未来导出的失败**不改变任何业务状态**，也不让 hub 崩溃；失败处理均为拟新增方向：

| 失败阶段 | 典型原因 | 未来处理 | 文件结果 |
| --- | --- | --- | --- |
| 读取/组装 | SQLite 不可读、五张表查询失败、只读连接打开失败 | 记录失败，用上次快照发布降级视图，保持脏标记 | `export_ok = 0`；没有上次快照时写空快照 |
| 时间线/事件 | `task_events` 读取失败、`events.jsonl` 追加或滚动失败 | 不写 `state.js` / `state.json`，保留旧文件，保持脏标记 | 时间线宁可落后，也不领先于状态文件 |
| 序列化 | 字段异常或编码失败 | 保留旧文件，记录失败 | 旧文件不动 |
| 写盘 | 磁盘满、只读文件系统、权限变化、`rename` 失败 | 删除临时文件，保留旧文件；每个文件重试一次 | 旧文件不动 |

- 未来降级视图建议复制 `last_snapshot`，只把 `counters.export_ok` 置 `0` 并更新 `export_failed_at`；不更新 `last_snapshot`，也不追加事件，恢复后仍按上次基线补事件。降级文件重写间隔建议为 `error_publish_interval_s = 10` 秒，每个失败仍写应用日志。
- 未来 `state.js` 与 `state.json` 必须来自同一份快照；任一写失败时保留旧文件，不把一个文件的新内容与另一个文件的旧内容宣布为成功。
- 未来审计健康摘要不可读或不存在时，若 proposal 第 4 节尚未恢复健康契约，显示未知并继续导出；若契约已存在但摘要损坏，同样只标未知或降级，不让整次导出失败。不能把「审计健康摘要不存在」直接等同于审计写盘失败。
- 未来事件追加失败时不替换状态文件：宁可让时间线落后一轮，也不让查看器看到指向未落盘事件的状态。
- 未来失败不重放业务请求、不重建会话、不重派任务、不启动或结束 worker runtime、不创建或注入 lead session；重试只针对本轮读取、序列化或写文件。
- 未来下一轮成功时把 `export_ok` 写回 `1`，并保留 `export_failed_at` 供查看器显示；若审计契约支持，可写一条恢复记录为失败窗口收尾。

下图是一次未来读取失败与降级发布的拟新增时序（非本期；图中箭头计数与下方编号一一对应）：

```mermaid
sequenceDiagram
    autonumber
    participant S as 未来 schedule
    participant E as 未来 export
    participant DB as SQLite 只读连接
    participant D as 未来 publish_degraded
    participant F as state/dashboard 文件
    participant L as 应用日志
    participant A as 未来审计投递

    S->>E: export(meta)
    E->>DB: 以 mode=ro 读取五张表
    DB-->>E: 抛出 unavailable
    E-->>S: 返回错误码 unavailable
    S->>D: publish_degraded(last_snapshot, error)
    D->>D: 复制上次快照，置 export_ok=0、export_failed_at
    D->>F: 原子写降级 state.json/state.js
    F-->>D: 成功或失败（失败保留旧文件）
    D-->>S: 返回降级发布结果
    S->>L: 写应用日志（每次失败）
    S->>A: 限频投递未来导出失败记录（条件启用）
    A-->>S: 入队即返回
    S->>S: 保留脏标记，等待下一轮重试
```

1. 未来 `schedule` 线程调用 `export(meta)`，开始一轮读取与导出。
2. `export` 以 `mode=ro` 读取 SQLite 五张表。
3. SQLite 抛出 `unavailable`（例如数据库不可读、路径不可用或查询失败）。
4. `export` 把错误码 `unavailable` 返回给线程，本轮没有完整快照。
5. 线程调用未来 `publish_degraded(last_snapshot, error)`；没有上次快照时使用空快照。
6. `publish_degraded` 复制上次快照，把 `counters.export_ok` 置 `0` 并更新 `export_failed_at`。
7. `publish_degraded` 原子写降级的 `state.json` 与 `state.js`。
8. 文件系统返回成功或失败；失败时旧文件保留，查看器仍读到完整旧文件。
9. `publish_degraded` 把降级发布结果返回给线程。
10. 线程写应用日志，每个失败都记录。
11. 线程在限频窗口内投递未来导出失败记录；只有未来审计契约扩展后才启用。
12. 未来审计投递入队即返回；审计投递失败不回滚已写文件。
13. 线程保留脏标记并等待下一轮重试；下一次成功导出会把 `export_ok` 写回 `1`。

### 5.7 未来扩展与依赖

- **进度**：只有 proposal 第 2 节恢复进度采集、进度表与进度查询工具后，未来看板才可以增加进度时间线。届时应按 `at` 与表名、本表 `seq` 处理事件，不能假设与 `task_events` 共享序号；进度节流与查询配额由恢复进度时的设计决定，本设计不预置。
- **进程**：worker runtime 进程由 hub 的 worker 适配器（[runtime_adapters.md](runtime_adapters.md)）按 worker profile 与 workspace 启动、恢复和结束，进程回收与休眠恢复见 [process_manager.md](process_manager.md)，但当前没有进程表，`agents` 只有 `runtime`、`state`、`hibernated`、`session_id`；本设计不显示 pid、进程组、stdio、重启次数与日志，也不从会话状态推断进程状态。若未来要看板展示进程级数据，需另立提案与数据源设计并先改 golden。
- **worker 间消息与外部事件**：不属于本项目本期范围；未来若由其他信息模块或 proposal 第 1 节提供，也必须先改 golden，本文不把它们加入当前时间线。
- **审计检索**：proposal 第 4 节的审计查询能力可以独立于看板实现；本设计最多提供未来的审计健康摘要，不包含查询页、过滤或链校验。
- **写操作**：暂停、重派、重启若要在未来存在，需要独立的提案与权限、审计设计，并显式修改 golden；即使存在，也不得让看板启动、恢复或结束 worker runtime、创建或注入 lead session，或触发自动恢复。

## 6. 依赖与调用方向（未来）

| 调用方 / 被调方 | 调用或读取 | 方向 | 说明 |
| --- | --- | --- | --- |
| hub 装配层或生命周期 | 未来 `schedule`、`close` | 同步调用 | 只在未来接线后存在；本期不存在该调用 |
| hub 业务写入（经装配层转发） | 未来 `mark_dirty(source)` | 单向通知 | 可选优化；不等待、不失败、不读返回值 |
| 未来看板导出 | SQLite `state/hub.db` | 只读连接 | 直接读五张表，`mode=ro`；不经过注册表或任务账本接口，不写库 |
| 未来看板导出 | 审计文件 | 条件只读 | 只读 proposal 第 4 节可能提供的健康摘要；不扫描卷、不重建链 |
| 未来看板导出 | 文件系统 | 同步写入 | 只写 `state/dashboard/`，原子替换；不写仓库跟踪文件 |
| 未来看板导出 | 未来审计投递 | 条件投递 | 只有未来审计契约支持时才写失败与恢复记录 |
| 未来浏览器页 / 桌面窗口 / `dashboard --text` | `index.html`、`state.js`、`state.json`、`events.jsonl` | 只读消费 | 不经过接口；不建端口、不调用 hub |
| 未来 `dashboard` CLI | 未来导出或文件 | 未来调用 | 本期 CLI 只有 `run` 与 `mcp --stdio` |

依赖方向：未来看板依赖标准库的 SQLite、文件系统与线程（若采用后台线程），以及现有 `domain` / `errors` 的类型与错误码；它**不依赖** worker 适配器、lead 注入适配器、MCP 工具面、调度核心或任务账本的写接口，不 import 协议层与 `hub` 的具体实现。数据源只有只读 SQLite 与文件系统；`mark_dirty` 是装配层对内部只读输出的可选唤醒，不是业务依赖。未来看板不启动、恢复或结束 worker runtime，不创建或注入 lead session，也不触发自动恢复。

## 7. 审计与健康（未来）

本期事实：审计日志写在 `state/audit/` 下的 JSON Lines，每行带 `prev_hash` 与 `hash` 链；本期不开放审计的 MCP 查询，不提供审计查询 CLI，也不实现轮转、保留期、完整性校验与写盘失败兜底。查看审计的当前替代是直接读取这些 JSON Lines。

- 未来看板不修改业务审计、不扫描审计卷、不重建哈希链，也不重复记录每一次成功导出或查看器读取。
- 未来审计健康是条件能力。只有 proposal 第 4 节恢复审计运维并定义健康摘要后，未来看板才读取该摘要；本期没有 `state/audit/status.json`，不能把它当作现存文件。未恢复时，查看器显示「未知」，不显示红色故障，也不把缺少摘要当成审计写盘失败。
- 未来若审计健康契约存在，建议摘要字段如下（均为未来类型，非本期）：
  - `mode`：`ok` / `degraded` / `fatal`；
  - `backpressure`：审计队列是否处于背压；
  - `generated_at`：摘要发布时间；
  - `last_ok_at`：最近一次正常时间，`mode = ok` 时为本次 `generated_at`，否则为 `None`。
- 未来失败审计（条件）：只有未来审计契约支持时，导出失败与恢复各写一条记录。建议使用层 `hub`、未来 `kind` 为 `dashboard.export_failed` 与 `dashboard.export_recovered`；`args` 只含阶段、状态目录、错误码与文件数，不含任务目标、验收标准、结果摘要或用户任务原文。本期没有这两个 `kind`。
- 未来失败审计限频：同类失败首次一条，之后每 `error_audit_interval_s = 60` 秒最多一条；每个失败仍写应用日志。只有此前确实进入失败窗口才写恢复记录，普通成功与跳过周期不写。
- 未来审计投递失败不改变导出结果：已写文件不回滚，看板不因审计投递失败而失败；若尚未启用未来审计记录，失败只进应用日志。

## 8. 测试与验收要点（未来）

以下用例只适用于未来恢复看板后的实现；在本期它们不是已实现功能的测试。

| 层次 | 用例 |
| --- | --- |
| 边界回归 | 不新增看板 MCP 工具、不新增持久化表；不出现进程、进度、外部事件或 worker 间消息字段；不调用 worker 适配器或 lead 注入插件、不创建或注入 lead session、不启动 / 恢复 / 结束 worker runtime、不自动恢复 |
| 数据源 | 只以 `mode=ro` 读 `user_tasks`、`tasks`、`task_events`、`lead_triggers`、`agents`；不写业务库；各表 `seq` 独立，不跨表比较；`agents` 的 `runtime`、`workspace`、`hibernated` 原样展示；`offline` 与 `hibernated = true` 的 worker session 保留展示 |
| 快照 | `agents` 按 `agent_id` 升序，`state` 与 `hibernated` 分列展示；任务按状态优先级与 `updated_at` / `task_id` 降序；时间线只用 `task_events`；首轮最多取尾部 200 条；不出现进程或进度块 |
| 裁剪 | 501 条任务时只导出 500 条；`running` 优先；终态每态最多 100 条；`tasks_truncated = 1`；被裁任务仍能用 SQLite 只读客户端查到 |
| 格式 | `state.json` 可被 JSON 解析；`state.js` 的两个全局可被 JS 解析；中文不被转义；日期为 UTC 毫秒；末尾换行符合约定；`events.jsonl` 每行一个完整对象 |
| 原子写 | 在 `rename` 前中断时旧文件仍可解析；临时文件不残留；`state.json` 写失败时 `state.js` 不单独宣布成功；`index.html` 已存在时不覆盖 |
| 权限 | 未来状态目录 `0700`、文件 `0600`；已有目录权限更宽时只告警；`state/` 不被版本库跟踪 |
| 调度 | 未来 `schedule` 启动后立即返回；无变更周期不写文件；`mark_dirty` 后在合并窗口内导出；导出中的新脏标记不丢；60 秒兜底；关闭前最后写 |
| 失败 | SQLite 失败时发布降级视图且 `export_ok = 0`；写盘失败保留旧文件；事件追加失败不写状态文件；失败不改变业务状态、不崩 hub |
| 审计健康 | 未来健康契约存在时按摘要映射；契约不存在或摘要缺失时显示未知，不判红；不扫描审计卷、不重建链；未来失败审计受 60 秒限频 |
| 查看器契约 | 浏览器用 `file://` 打开并读取 `state.js`；桌面读取 `state.json` 与 `events.jsonl`；`export_ok = 0` 或审计健康异常（条件）时显示警示，`generated_at` 陈旧时显示陈旧 |
| 零端口 | 未来导出与查看器路径不创建 TCP、UDP 或 Unix socket；测试期间没有 `listen`；浏览器只走 `file://` |
| 并发与关闭 | 手动导出与后台调度串行写同一目录；`close` 超时不阻塞 hub；关闭后不再接受导出 |
| 依赖隔离 | 未来看板不 import worker 适配器、lead 注入适配器、MCP 工具面或 `hub` 具体实现；只用标准库只读 SQLite；不依赖注册表、任务账本、worker 适配器或进程管理的写接口 |
| 扩展依赖 | 进度相关测试只在 proposal 第 2 节恢复后出现；进程级展示没有持久化数据源，若另立提案后再补对应测试；二者不得作为本期或本设计的默认验收项 |

## 9. 未决问题

### 9.1 已决策（本未来设计建议）

- **非本期与当前替代（按 proposal 第 3 节）**：本期不内建导出、浏览器页、桌面窗口与 `dashboard` 命令；当前替代是 SQLite 只读客户端与审计 JSON Lines 直读。未来看板恢复前必须先改 golden。
- **只读 SQLite 直读**：未来导出自己用 `mode=ro` 读取五张表，不新增 `snapshot_provider` 或注册表、账本的取数接口。理由是与 proposal 的「优先只读消费 SQLite」一致，避免业务部件反向依赖看板；代价是查询会随 schema 变化而需要同步调整。
- **只读基线**：本未来设计不包含暂停、重派、重启等写操作；它们如要恢复，必须先在 proposal 与 golden 中补充范围，再另立设计，且不得启动、恢复或结束 worker runtime、创建或注入 lead session、或自动恢复在途任务。
- **进度与进程按依赖后置**：没有 proposal 第 2 节的恢复，就不显示进度时间线；进程级展示没有进程表或进程级持久字段，需另立提案并先改 golden；不能从 `task_events` 或会话状态之外的推测数据补造。
- **文件协议与原子写**：未来保留 `state/dashboard/` 四文件、`file://` 浏览器页、桌面窗口与 `dashboard --text`，并采用同目录临时文件、`fsync`、`rename` 的原子替换；查看器只读，不开端口。
- **审计健康条件化**：不把本期不存在的 `state/audit/status.json` 当作事实；只有 proposal 第 4 节恢复审计健康契约后才展示健康位，未恢复时显示未知。
- **不导出完整敏感正文**：未来默认不把 `user_tasks.request` 全文与完整 `tasks.result_summary` 放进快照；保留任务目标、验收标准与短时间线摘要，完整内容由 SQLite 只读客户端查询。

### 9.2 仍未决

- **恢复时机与运行形态**：看板何时按 proposal 第 9 节推进；未来实现是 hub 内后台线程还是独立只读进程？若独立运行，就没有 `mark_dirty`，只能周期轮询。
- **审计健康契约**：proposal 第 4 节是否、何时提供健康摘要，摘要字段与缺失时的查看器表达如何统一；本设计暂按「显示未知、不判红」预留。
- **快照敏感内容**：是否在快照中包含 `user_tasks.request` 或更长的结果摘要？当前建议不包含，需由实际查看需求与安全评估决定。
- **`lead_triggers` 的展示范围**：未来只显示待投递与已投递计数，还是把触发时间线加入 `events.jsonl`？若加入，需要定义事件去重、排序与敏感字段。
- **事件文件边界与陈旧判定**：`events.jsonl` 按 8 MiB 滚动还是按天保留；无变更时 `generated_at` 不更新，是否需要单独心跳；多 hub 或多状态目录如何隔离。
- **未来进度扩展**：若 proposal 第 2 节恢复，进度如何与任务状态时间线合并、是否单独配额、是否会被高频进度淹没；这些需要与提案 2 一起定。
- **未来进程扩展**：worker runtime 进程由 hub 按 worker profile 与 workspace 启动、恢复和结束，但当前没有进程表或进程级持久字段；若未来要看板显示 pid、重启次数、日志等，需要另立提案与数据源设计，并避免把进程状态重新变成业务依赖；当前不做假设。
- **未来写操作**：暂停、重派、重启的权限、审批、审计与失败语义；是否值得提供，以及如何在不破坏 hub 边界的前提下表达。
- **未来 CLI 与桌面形态**：`dashboard --text`、一次性导出、桌面窗口的命令名、参数与实现技术（原设计方向为 Tkinter）尚未定；本期只保留 `run` 与 `mcp --stdio`。
- **schema 版本守卫**：未来看板读取 SQLite 时若遇到不兼容 schema，是拒绝读取还是依赖未来的迁移能力？本期不实现迁移，恢复看板时需与 proposal 第 4 节一起确定。

# design spec：看板导出

> 组件级设计：把 [top_design.md](../top_design.md) 6.9 的 `export` 与 `schedule` 细化到「一次导出取哪些数、怎么裁剪、四个文件各是什么格式、失败时保留什么、谁在什么时候触发」。
> 上游依赖：数据类型见 [top_design.md](../top_design.md) 3–5（`Snapshot`、`AgentDescriptor`、`Task`、`ProcessInfo`、`RequestMeta`）；部件职责与看板约束见 [structure.md](../structure.md)「看板（浏览器与桌面）」；运行环境与零端口约定见 [spec.md](../spec.md)「进程与端口」；任务与事件的读取口径见 [task_ledger.md](task_ledger.md)；注册表的读取口径对齐注册表 design（`docs/design/registry.md`）。
> 本文只写文件契约、调度与失败边界，不含 Python 实现，也不设计浏览器页与桌面窗口的内部。

## 1. 职责与边界

看板导出是 hub 的**单向输出端**：把注册表、任务账本与进程管理里的当前事实汇成一份 `Snapshot`，裁剪后写成状态目录里的 `state.json`、`state.js`、`events.jsonl`，并保证 `index.html` 可用。它只在文件系统上写，不参与业务判定，也不接受任何写回。

负责：

- **组装快照**：从注册表 `page` 取 Agent 快照，用自开的只读连接（`mode=ro`）从任务账本读 `tasks` / `task_results` / `task_events`，从进程管理 `status` 取进程快照，按固定顺序与固定时间格式组装 `Snapshot`，输出给序列化；
- **审计健康**：只读审计发布的 `state/audit/status.json`，把背压与降级摘要写进 `Snapshot.counters`，让查看器在审计背压或写盘失败时标红；不读审计卷、`spool/` 与链；
- **裁剪**：任务总量超过上限时按状态优先级裁剪，事件只保留尾部 200 条给查看器，避免快照随运行时间无限变大；
- **序列化**：把同一份快照写成紧凑 JSON 的 `state.json`，再包成 `window.__HUB_STATE__` 的 `state.js`，事件追加成一行一条的 `events.jsonl`；
- **原子写**：同目录临时文件 → `fsync` → `rename`，目录与文件权限分别 `0700` / `0600`，读者不会读到半截 JSON；
- **调度**：默认每 2 秒检查一次，状态变更时立即补写；没有变更时跳过写盘；导出跑在后台线程，不阻塞调度与 MCP 工具面；
- **失败兜底**：取数失败时保留上次数据并发布降级快照（`export_ok = 0`），写盘失败时保留旧文件；失败不改变任何业务状态，也不让 hub 崩溃；
- **分发静态页**：`index.html` 随包分发，状态目录没有时由导出复制过去；
- **关闭前最后一次写**：hub 正常关闭时把当前快照再写一次，确认四个文件完整。

不负责：

- **不读也不写业务状态**：不 `occupy`、不 `transition`、不 `attach_result`，不暂停或重派任务；看板是只读视图，写操作按 [structure.md](../structure.md)「推迟项」处理；
- **不设计查看器内部**：浏览器页与桌面窗口是本文的消费方，本文只约定它们读哪些文件、字段怎么解释、陈旧与失败怎么显示；页面布局、Tkinter 控件与 `--text` 的排版不在本文；
- **不做权限与决策**：不判断谁能看看板，不记录权限决策；看板不暴露成 MCP 工具，也不给 Agent 直接调用；
- **不做审计检索**：审计仍由 `alpaca_agent_hub audit` 命令行提供；看板的时间线只覆盖最近事件，不是审计视图；它只读 `status.json` 的健康摘要，不解析卷、不重建链；
- **不占账本连接池、不写账本**：只开 `mode=ro` 连接直接读三张表，不经过 `page`、不借账本的 `read_pool`、不写 SQLite；schema 变更时本模块要同步改查询，见 5.4、12.4；
- **不做长期归档**：`events.jsonl` 只保留看板时间线需要的一段；完整发生过的历史在审计日志与任务账本里；
- **不监听端口**：不建 TCP、UDP 或 Unix socket；浏览器走 `file://`，桌面在本机读文件；
- **不做业务重试**：取数失败不重放请求、不替调用方刷新注册表或账本；只按调度周期重试整次导出。

本模块守住的硬约束：**读者永远只看到完整文件**（原子写），**看板只读**（不产生业务写入），**零端口**（不开任何监听），**状态目录不入库**（文件权限 `0600`，目录 `0700`，并需在 `.gitignore` 显式忽略 `state/`，见 12.4）。

### 1.1 P0 部分：核心闭环

分级口径见 [p0_p1.md](p0_p1.md)：P0 是正常运行时完成「lead 派活 → worker 执行 → 交结果 → lead 汇总」闭环所必需的功能，并包含看板与审计；P1 是只在异常恢复、运维、升级或可选形态下才用到的功能。P0 不得依赖任何 P1 能力。

| 能力 / 机制 | 对应章节或接口 | P0 说明 |
| --- | --- | --- |
| 状态导出 `export(snapshot, meta) -> str` | 7.1、8.1 | 唯一写文件的入口，返回状态目录绝对路径；成功即四个文件可读；重试不重复追加已写事件；失败按 5.8 返回错误码。 |
| 周期与变更触发 `schedule(interval_s=2) -> None` | 7.2、8.2 | 拉起 `dashboard-export` 后台线程后立即返回，不阻塞 hub 启动；周期检查、`mark_dirty` 唤醒与 60 秒兜底都靠它；幂等且 `interval_s` 限 1..60。 |
| 内部入口 `mark_dirty(source)` 与 `close(timeout_s)` | 5.6、5.9、6.1 | 装配层在注册表、账本、进程管理写成功后置脏并唤醒；`close` 停线程并做关闭前最后一次写。二者不是跨组件接口，但缺了看板就不实时或收不了尾。 |
| 四个文件 `state.json`、`state.js`、`events.jsonl`、`index.html` | 5.1、5.2 | 缺任一个查看器都不完整：两份快照给浏览器与桌面，事件流给时间线，静态页给 `file://` 入口；`index.html` 缺失时从包内复制。 |
| 文件格式与编码（紧凑 JSON、固定键序、UTF-8、ISO 8601 UTC 毫秒、`state.js` 两个全局） | 5.2 | 查看器零构建、零依赖解析的前提；格式一变浏览器页与 `--text` 同时失效。 |
| 原子写（同目录临时文件 → `fsync` → `rename` → 目录 `fsync`，失败重试 1 次，按事件、`state.js`、`state.json` 顺序） | 5.3 | 撑住「读者永远只看到完整文件」硬约束；事件先落盘保证时间线不领先于状态文件。 |
| `events.jsonl` 追加、`seq` 生成、`key` 去重与 8 MiB 滚动 | 5.3、4.6 | 时间线不重复、文件有界；去重键跨重试稳定，滚动不重置 `seq`，新事件从文件尾部续号。 |
| 快照组装（注册表 `page`、账本只读连接四表、进程 `list_status`、固定排序、时间防回拨） | 5.4、8.2 | 四块内容与计数都从这里来；排序固定才能让查看器对比与测试断言。 |
| 裁剪与配额（`max_tasks` 500、活跃态每态 200、终态每态 100、`tasks_truncated`） | 5.5 | 快照与浏览器渲染不随运行时间无限增长；被裁任务仍可由 CLI 或只读查询查到。 |
| 调度节拍（2 秒周期、250 毫秒合并窗口、无变更跳过写盘、60 秒兜底、脏标记不丢） | 5.6 | 让看板接近实时又不空转；某次通知丢失由兜底周期补上，导出中的新变更留到下一轮立即跑。 |
| `counters` 保留键与陈旧判定（`export_ok`、`export_failed_at`、`export_last_ok_at`、`stale_after_s` 等） | 4.9、4.12 | 查看器只读这些键判陈旧与标红；`export` 写出前补齐缺失键，查看器不必处理缺键。 |
| 审计健康只读（`status.json` 的 `mode`、`backpressure`、`last_ok_at` 映射成三个计数位） | 5.4、4.12 | 审计背压或写盘失败时看板必须标红；状态文件读不到只降级计数并记日志，不让整次导出失败。 |
| 失败兜底（四阶段分类、保留旧文件、降级发布 `export_ok = 0`、不改变业务状态、不崩 hub） | 5.7、9 | 看板坏了不影响闭环；写盘失败时不再写降级文件，避免在不可用磁盘上扩大故障面。 |
| 失败与恢复审计（`dashboard.export_failed`、`dashboard.export_recovered`，首次加每 60 秒一条，`args` 不含正文） | 10、4.7 | 审计日志与看板同为 P0；连续失败只留窗口首条，详细排障看应用日志。 |
| 错误映射（`invalid_argument`、`unavailable`、`internal`） | 5.8 | 手动导出与 CLI 据此决定是否重试整次导出，不让裸异常穿出去，也不把 `timeout` 暴露给查看器。 |
| 启动生命周期（建目录 `0700`、确保 `index.html`、打开账本只读连接、首轮导出写 `dashboard.start`） | 5.9 | 正常启动一次走通，看板才有第一份数据；首轮失败按降级走，不阻塞 hub 启动。 |
| 关闭前最后一次写（`close` 最多等 5 秒，最后写失败只记日志） | 5.6、5.9 | 用户明确要求 P0；保证退出前四个文件完整，且不允许把 hub 卡在关闭路径上。 |
| 浏览器页读视图（`file://` 打开 `index.html`，`state.js?_=时间戳` 绕过缓存） | 8.4 | 零端口查看器的主路径；不建监听、不依赖 HTTP，换端口不成立也不影响它。 |
| `--text` 读视图（无图形环境把同一份 `Snapshot` 打印一屏） | 8.4、2 | 跳板机上没有图形环境，这是 P0 的查看退路，也是浏览器之外的唯一形态。 |
| 状态目录、权限与不入库（`state/dashboard`、目录 `0700`、文件 `0600`、`.gitignore` 忽略 `state/`） | 5.1、1 | 安全边界：目录里含任务目标与命令行，`0600` 是第二道保护；不写仓库跟踪文件。 |
| 只读边界与零端口（不 `occupy`、不 `transition`、不写账本、不建任何 socket） | 1、6.1、6.2 | 看板只读是硬约束；P0 不提供暂停、重派、重启等控制面，也不暴露成 MCP 工具。 |

只实现 P0 时本模块的形态：`schedule` 线程按 2 秒周期与 `mark_dirty` 唤醒，`export` 把装配层给的同一份 `Snapshot` 写成 `state.json`、`state.js`、`events.jsonl` 并保证 `index.html` 可用，浏览器双击 `file://` 就能看到四块，跳板机上用 `--text` 打印同一屏。取数失败时保留旧文件或发布 `export_ok = 0` 的降级快照，进程不崩、业务状态不变；hub 正常关闭时做最后一次写。桌面窗口不存在（`--desktop` 未实现），崩溃后的临时文件清理、末行修复与 `seq` 续号也不做——P0 只保证正常写入与重试期间查看器读到完整文件，P1 才保证进程被杀后的清理与续号回看。

P0 跨模块依赖：读注册表 `registry.page`（5.4 一次取全部在册 Agent，含 `offline`）；读进程 `process_manager.list_status`（5.4 一次取全量 `ProcessInfo`）；读任务账本用自开的 `mode=ro` 连接，按 `task_ledger` 5.2 的列直读 `tasks` / `task_results` / `task_events` / `progress_events`（不走账本接口、不占 `read_pool`，因此不写成 `task_ledger.page`）；读审计健康用 `state/audit/status.json`（`audit_log` 4.12 发布，只读文件，不读卷与 `spool/`）；写失败与恢复审计用 `audit_log.emit`（10）；取数入口 `snapshot_provider` 与变更通知 `mark_dirty` 由 hub 装配层注入与转发；类型与错误码只用 `domain` 与 `errors`。

P0 为 P1 预留的边界：`--desktop` 与 `--text` 两个查看器入口已在 8.4 定下，P0 只实现 `--text` 与浏览器页，P1 填桌面窗口时不改文件契约；`ExportHealth` 的 `consecutive_failures`、`last_error_code`、`last_error_phase`、`recovered_pending` 字段已存在，P0 用来限频，P1 在此基础上加退避与告警升级，不必改结构；`events.jsonl` 的 `seq` 与启动时从文件尾部回填 `seen_keys` 的路径已留出，P1 的崩溃续号直接复用；`state_dir` 是 `DashboardConfig` 的配置项，P1 的多实例隔离只改默认值或目录名规则；`error_publish_interval_s` 与 `error_audit_interval_s` 已是配置项，P1 调退避节奏不动接口；`counters.schema_version` 与「`index.html` 已存在不覆盖」的策略已为升级留位，P1 的 schema 版本判断与静态页对齐不改协议。

### 1.2 P1 部分：非核心功能

| 能力 / 机制 | 对应章节或接口 | 延后理由与 P0 降级 |
| --- | --- | --- |
| 桌面 Tkinter 窗口（`dashboard --desktop`，每秒读 `state.json` 与 `events.jsonl` 尾部 200 行） | 8.4、2 | 浏览器页加 `--text` 已覆盖查看需求；P0 只提供 `file://` 页与 `--text` 一屏，P1 才保证窗口形态、控件与每秒重读。 |
| 失败重试的退避增强（连续失败的指数退避、告警升级、降级重写频率调优） | 5.7、13.2 | P0 只保证保留旧文件、每个周期重试整次导出、失败与恢复各一条审计；P1 才保证更细的退避与告警升级。 |
| 崩溃后的启动恢复（残留临时文件清理、末行截断修复、`seq` 从文件尾部续号、重启后不把旧 `state.json` 当差分基线） | 5.1、5.3、5.9 | P0 只保证正常写入与重试期间读者看到完整文件；崩溃残留的清理与续号回看 P1 才保证，P0 首启按空目录处理。 |
| `events.jsonl` 长期归档与更早历史（按天保留、更早事件补写） | 1、5.3、13.1、13.2 | 文档 1 明确不做长期归档；P0 只留尾部 200 条给查看器、按 8 MiB 滚动，完整历史在审计日志与任务账本，归档 P1 才做。 |
| 账本 schema 升级守卫（`PRAGMA user_version` 高于支持版本时拒绝读、schema 改列时同步查询） | 5.9、12.4 | 正常闭环只碰当前版本；P0 只按 5.4 的现状查询，升级期的版本判断与兼容 P1 才保证。 |
| 静态页升级对齐（`index.html` 已存在不覆盖，升级后旧页与新字段的手动替换） | 5.3、13.1 | P0 只保证缺失时复制、存在时不覆盖、包内缺失只告警；升级后的页面兼容与字段同步 P1 才处理。 |
| 多 hub 与多状态目录隔离（目录名带实例标识等） | 13.2 | 当前假设一个工作目录一个 hub；同机多实例互相覆盖的问题 P1 才处理，P0 不做目录隔离。 |
| 看板陈旧判定的心跳文件（替代只用 `generated_at` 的组合判据） | 13.2 | 13.2 仍未决、当前不加文件；P0 只用 `generated_at` 与 `export_ok` 组合解释，P1 才考虑心跳。 |

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用什么 | 方向 | 说明 |
| --- | --- | --- | --- |
| hub 装配层 | `export(snapshot, meta)` | 同步调用 | 手动导出或由 `schedule` 线程调用；传入已组装的 `Snapshot` |
| hub 生命周期 | `schedule(interval_s)`、`close(timeout_s)` | 同步调用 | 启动时拉起后台线程，关闭时停线程并做最后一次写 |
| 注册表 | `page(AgentQuery)` | 同步读取 | 在 hub 事件循环上调用，只取 `agents`，忽略 `templates` |
| 任务账本（SQLite） | 自开只读连接，读 `tasks` / `task_results` / `task_events` / `progress_events` | 同步读取 | `mode=ro`，不占账本 `read_pool`、不经过 `page`；六态分列与时间线都从这四张表读 |
| 进程管理 | `list_status()` | 同步读取 | 一次取全量 `ProcessInfo`，按 `agent_id` 映射；缺行跳过 |
| 注册表 / 任务账本 / 进程管理（经 hub 装配层转发） | `mark_dirty(source)` | 单向通知 | 成功改变状态后置脏并唤醒导出线程；不等待、不失败 |
| 审计日志 → `state/audit/status.json` | 读 `mode` / `backpressure` / `generated_at` | 只读消费 | 只做审计健康计数；不读卷、`spool/`、链，也不写审计 |
| 看板导出 → 审计日志 | `emit(AuditRecord)` | 单向投递 | 只在失败与恢复时各一条；入队即返回，失败不回滚文件 |
| 看板导出 → 文件系统 | 目录创建、临时文件、`fsync`、`rename` | 同步 IO | 只写状态目录，不读仓库内其他文件 |
| 浏览器页 / 桌面窗口 | 读 `index.html`、`state.js`、`state.json`、`events.jsonl` | 只读消费 | 不经过接口；文件格式见 5.2，读取时序见 8.4 |

依赖方向：`gui` 只依赖 `domain` 的类型与 `errors` 的错误码，通过装配层注入的 `registry` / `processes` / `audit` 接口取数与投递；任务账本**不经过接口**，由 `gui` 自己开 `mode=ro` 的 SQLite 连接按账本 5.2 的列直接读。它**不 import `acp`、`mcp_server`，也不 import `hub` 的具体实现**，不写 SQLite、不借账本的连接池。装配层负责把注册表、进程管理与审计接进来；这样 `hub` 不需要反向依赖看板，也不会形成环。

账本读取按 `task_ledger.md` 5.1 的既定口径：看板导出自己开只读连接（`mode=ro`）读同一个库文件，不经过账本接口、不占账本 `read_pool`。代价是账本 schema 变化时本模块要同步改查询，见 5.4、12.4。

## 3. 设计结构

图中的箭头表示数据流，标注的是流过去的数据；返回数据沿原边反向流动，只画一次。分区按本模块的两个接口划分：`export` 与 `schedule` 各一个执行区；**公共的取数、裁剪、计数、校验、差分、事件追加、序列化与原子写不分区**，画在区外，被两个执行区共用；`last_snapshot`、四个输出文件与 `index.html` 资源作为共享资源也画在区外。

```mermaid
flowchart TB
    REG["注册表<br/>page(AgentQuery)"]
    K["任务账本<br/>状态迁移与变更通知"]
    LEDGER["read_ledger()<br/>账本 SQLite mode=ro<br/>读 tasks / task_results / task_events"]
    PM["进程管理<br/>list_status()"]
    CLK["系统时钟<br/>now()"]
    HUB["hub 装配层<br/>snapshot_provider() 在事件循环取数"]
    AUDSTAT["read_audit_status()<br/>审计 status.json 健康摘要"]
    ASSET["包内 index.html<br/>静态页资源"]
    VIEW_B["浏览器页<br/>file:// 读取"]
    VIEW_D["桌面窗口<br/>每秒读取"]

    subgraph Z_EXPORT["export 执行区"]
        EXP["export(snapshot, meta)<br/>读事件并写一次快照"]
    end
    subgraph Z_SCHED["schedule 执行区"]
        SCH["schedule(interval_s)<br/>启动后台线程"]
        LOOP["run_loop()<br/>等待周期与唤醒"]
        DIRTY["mark_dirty(source)<br/>置脏并唤醒"]
        DEG["publish_degraded()<br/>失败时保留数据标红"]
    end

    ASM["assemble_snapshot()<br/>组装 Snapshot"]
    TRIM["trim_tasks()<br/>按状态配额裁剪"]
    CNT["build_counters()<br/>计数与导出状态位"]
    VAL["validate_snapshot()<br/>校验时间、唯一性与排序"]
    DIFF["diff_snapshot()<br/>比对 Agent 与进程"]
    EVAPP["append_events()<br/>生成并追加事件"]
    SER["serialize()<br/>紧凑 JSON 与 JS 包裹"]
    AW["atomic_write()<br/>临时文件 → fsync → rename"]
    HEALTH["record_failure / record_success<br/>失败窗口与限频"]
    LSUP["last_snapshot<br/>上次差分基线与事件尾部"]

    F_JS["state.js"]
    F_JSON["state.json"]
    F_EV["events.jsonl"]
    F_HTML["index.html"]
    AUD["审计日志<br/>失败与恢复"]

    HUB -- "AgentPage / ProcessInfo[]" --> ASM
    REG -- "AgentPage" --> HUB
    REG -- "变更通知" --> DIRTY
    K -- "写 tasks / task_results / task_events" --> LEDGER
    K -- "变更通知" --> DIRTY
    PM -- "ProcessInfo" --> HUB
    PM -- "变更通知" --> DIRTY
    CLK -- "Timestamp" --> ASM
    CLK -- "Timestamp" --> HEALTH

    ASM -- "六态 state 列表" --> LEDGER
    LEDGER -- "Task 元组" --> ASM
    EXP -- "since_seq" --> LEDGER
    LEDGER -- "TaskEvent / 结果摘要" --> EXP

    AUDSTAT -- "AuditHealth" --> CNT
    CNT -- "读 status.json" --> AUDSTAT

    HUB -- "schedule(interval_s)" --> SCH
    SCH -- "已启动" --> HUB
    SCH -- "启动线程" --> LOOP
    SCH -- "首轮置脏" --> DIRTY
    DIRTY -- "唤醒" --> LOOP
    LOOP -- "clear_dirty / wait" --> DIRTY
    LOOP -- "Snapshot" --> EXP
    LOOP -- "失败原因" --> DEG
    LOOP -- "失败 / 成功" --> HEALTH
    LOOP -- "emit 失败或恢复" --> AUD

    ASM -- "Snapshot" --> TRIM
    TRIM -- "Snapshot + dropped" --> CNT
    CNT -- "Snapshot" --> LOOP
    EXP -- "Snapshot" --> VAL
    VAL -- "规范化 Snapshot" --> DIFF
    LSUP -- "上次快照" --> DIFF
    LSUP -- "上次快照" --> DEG
    DIFF -- "Agent/Process 变化" --> EVAPP
    EVAPP -- "DashboardEvent[]" --> SER
    EVAPP -- "追加行 + fsync" --> F_EV
    DEG -- "Snapshot(export_ok=0)" --> SER
    SER -- "state.js / state.json 字节" --> AW
    AW -- "rename" --> F_JS
    AW -- "rename" --> F_JSON
    AW -- "rename" --> F_HTML
    ASSET -- "HTML 字节" --> AW
    EXP -- "更新游标" --> LSUP
    EXP -- "ensure_index_html" --> ASSET
    HEALTH -- "是否告警" --> LOOP
    HEALTH -- "AuditRecord" --> AUD
    AUD -- "入队即返回" --> HEALTH

    F_JS -- "window.__HUB_STATE__ / __HUB_EVENTS__" --> VIEW_B
    VIEW_B -- "script src 带时间戳" --> F_JS
    F_HTML -- "静态页" --> VIEW_B
    VIEW_B -- "双击打开" --> F_HTML
    F_JSON -- "Snapshot" --> VIEW_D
    VIEW_D -- "每 1 秒读" --> F_JSON
    F_EV -- "尾部事件行" --> VIEW_D
    VIEW_D -- "读尾部 200 行" --> F_EV
```

`REG` / `K` / `PM` 到 `DIRTY` 的「变更通知」由 hub 装配层在它们的写调用成功之后转发，不是这三个部件 import 导出器；画在资源侧只是标出通知来源，依赖方向仍只有装配层指向本模块，见 2。

函数清单：

| 函数 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `export` | 校验快照、读账本事件、写四个文件 | `Snapshot`、可选 `RequestMeta` | 状态目录路径 |
| `schedule` | 启动后台导出线程并按周期/变更触发 | `interval_s` | 无（立即返回） |
| `run_loop` | 等待周期、唤醒、合并窗口、决定是否导出 | 停止事件、脏标记 | 循环直到停止 |
| `mark_dirty` | 记录一次状态变更并唤醒线程 | `source` | 无 |
| `assemble_snapshot` | 把原始页与账本任务组装成 `Snapshot` | `SnapshotSource`、`LedgerRows`、时间 | `Snapshot` |
| `trim_tasks` | 按状态优先级裁剪任务 | 任务元组、上限 | 任务元组与丢弃数 |
| `build_counters` | 从快照、导出健康与审计健康生成计数 | 快照、`ExportHealth`、`AuditHealth` | `dict[str, int]` |
| `validate_snapshot` | 校验时间、唯一性、排序与配额 | `Snapshot` | 规范化 `Snapshot` 或 `invalid_argument` |
| `diff_snapshot` | 比较上次与本次快照的 Agent 与进程 | 上次/本次 `Snapshot` | `SnapshotDiff` |
| `append_events` | 把账本事件与 Agent/进程变化写成行并追加 | `LedgerRows`、`SnapshotDiff`、时间 | 事件尾部与新增行 |
| `read_ledger` | 用只读连接读三张表（画成 `LEDGER` 节点） | 六态 `state` 列表、`since_seq` | `LedgerRows` |
| `read_audit_status` | 只读审计健康摘要（画成 `AUDSTAT` 节点） | `state/audit/status.json` 路径 | `AuditHealth` |
| `serialize` | 生成 `state.js` / `state.json` 字节 | `Snapshot`、事件尾部 | 两份字节 |
| `atomic_write` | 临时文件、`fsync`、`rename`、目录同步 | 路径、字节、模式 | 成功或 `unavailable` |
| `publish_degraded` | 用上次快照发布 `export_ok = 0` | 上次快照、错误 | 降级快照或失败 |
| `record_failure` / `record_success` | 维护失败窗口、限频与恢复标记 | 阶段、错误、时间 | 是否写审计 / 是否恢复 |
| `close` | 停止线程并做最后一次写 | 超时秒数 | 无 |

调用规则（设计约束）：

- **`export` 写文件、只读账本，不做业务写**；注册表与进程管理的取数在 `schedule` 的 `snapshot_provider` 里完成，账本任务在 `assemble_snapshot` 里读，账本事件与结果摘要在 `export` 里读，全部走 `mode=ro` 连接。
- **所有写盘必须走 `atomic_write`**（`events.jsonl` 的追加走 5.3 的追加规则），处理器不得直接 `open(..., "w")`。
- **只有 `schedule` 的线程与手动 `export` 调用者能触发写盘**；两者共用一把写锁，不能并发写同一状态目录。
- **`mark_dirty` 只置位与唤醒，不做取数、不写文件**；它可以在任意线程被调用。
- **失败路径不改变业务状态**：不调用注册表、账本或进程管理的写接口，不取消任务，不重试业务请求。
- **公共函数不分区**：`assemble_snapshot`、`trim_tasks`、`build_counters`、`validate_snapshot`、`diff_snapshot`、`append_events`、`read_ledger`、`read_audit_status`、`serialize`、`atomic_write` 被两个执行区共用，因此画在区外；`publish_degraded` 只服务 `schedule` 的失败路径，放在 `schedule` 执行区。

## 4. 运行时的数据结构

`Snapshot`、`AgentDescriptor`、`Task`、`ProcessInfo`、`RequestMeta` 沿用 [top_design.md](../top_design.md) 5.29 / 5.5 / 5.8 / 5.28 / 5.3，不重复字段。本节只列本模块内部结构与 `Snapshot.counters` 的保留键。

### 4.1 DashboardConfig

导出器的配置，来自 `configs/agents.toml` 的 `[dashboard]` 与默认值。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `state_dir` | `str` | 状态目录，相对 hub 工作目录 | `"state/dashboard"` |
| `interval_s` | `int` | 周期导出的秒数，1..60 | `2` |
| `coalesce_ms` | `int` | 变更通知的合并窗口 | `250` |
| `max_tasks` | `int` | 快照内任务总数上限 | `500` |
| `max_active_per_state` | `int` | 活跃态每态最多导出条数 | `200` |
| `max_terminal_per_state` | `int` | 终态每态最多导出条数 | `100` |
| `events_tail` | `int` | 给查看器的事件尾部条数 | `200` |
| `events_max_bytes` | `int` | `events.jsonl` 滚动阈值 | `8388608` |
| `events_keep_lines` | `int` | 滚动后保留的行数 | `2000` |
| `stale_after_s` | `int` | 查看器判「陈旧」的秒数 | `120` |
| `full_refresh_s` | `int` | 无变更也强制导出的兜底周期 | `60` |
| `error_audit_interval_s` | `int` | 同类失败两次审计的最小间隔 | `60` |
| `error_publish_interval_s` | `int` | 降级快照两次重写的最小间隔 | `10` |
| `provider_timeout_s` | `int` | 等待 `snapshot_provider` 的超时 | `2` |
| `close_timeout_s` | `int` | 关闭时等待最后写完成的秒数 | `5` |
| `dir_mode` | `int` | 状态目录与父目录权限 | `0o700` |
| `file_mode` | `int` | 状态文件权限 | `0o600` |
| `index_html` | `str` | 包内静态页路径 | `"agent_hub/gui/index.html"` |

### 4.2 SnapshotSource

`schedule` 从 hub 事件循环取回的原始页，尚未裁剪；只在导出线程内使用一次。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agents` | `AgentPage` | 注册表返回的全部 Agent 与模板 | 无 |
| `processes` | `tuple[ProcessInfo \| None, ...]` | 与 `agents.agents` 同序的进程快照 | 无 |
| `process_errors` | `tuple[str, ...]` | 单个 Agent 取进程失败的原因，只进日志 | `()` |
| `collected_at` | `Timestamp` | 取数完成的 UTC 时间 | 无 |

### 4.3 SnapshotDiff

两次快照之间的 Agent 与进程差异，`append_events` 据此生成对应事件；任务状态与进度时间线来自 `LedgerRows`，不在这里差分。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `started` | `bool` | 是否是本次进程的首次导出 | `False` |
| `since` | `Timestamp \| None` | 上次基线的 `generated_at`，用于生成幂等键；首轮为 `None` | `None` |
| `agents_changed` | `tuple[AgentChange, ...]` | 在线、忙闲、任务号或进程号变化的 Agent | `()` |
| `processes_changed` | `tuple[ProcessChange, ...]` | 状态、退出码或重启次数变化的进程 | `()` |

### 4.4 AgentChange

一个 Agent 的前后对照。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 在册名 | 无 |
| `before` | `AgentDescriptor \| None` | 上次快照里的记录；首次出现为 `None` | `None` |
| `after` | `AgentDescriptor \| None` | 本次快照里的记录；消失为 `None` | `None` |

### 4.5 ProcessChange

一个进程的前后对照。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 所属 Agent | 无 |
| `before` | `ProcessInfo \| None` | 上次快照里的进程；新增为 `None` | `None` |
| `after` | `ProcessInfo \| None` | 本次快照里的进程；消失为 `None` | `None` |

### 4.6 DashboardEvent

`events.jsonl` 的一行，也是 `state.js` 里 `window.__HUB_EVENTS__` 的一条。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `seq` | `Seq` | 看板事件序号，跨重启从文件尾部续号 | 无 |
| `key` | `str` | 幂等键，重试或重启后据此跳过重复行 | 无 |
| `at` | `Timestamp` | 事件发生时间；任务事件取 `task_events.at`，Agent/进程取本次 `generated_at` | 无 |
| `kind` | `str` | `task.state` / `task.progress` / `agent.state` / `process.state` / `dashboard.start` | 无 |
| `task_id` | `TaskId \| None` | 关联任务 | `None` |
| `agent_id` | `AgentId \| None` | 关联 Agent | `None` |
| `from_state` | `str \| None` | 变化前状态；新建为 `None` | `None` |
| `to_state` | `str \| None` | 变化后状态 | `None` |
| `summary` | `str` | 一行摘要，最多 200 字符 | `""` |

`key` 的生成规则：任务事件用 `task:<task_id>:<账本 task_events.seq>`；进度事件用 `progress:<task_id>:<账本 progress_events.seq>`，同一条账本事件跨重试稳定；Agent 事件用 `agent:<agent_id>:<from_state>:<to_state>:<since>`，进程事件用 `process:<agent_id>:<from_state>:<to_state>:<restarts>:<since>`，`since` 是 4.3 里上次基线的时间；启动事件用 `start:<generated_at>`。同一批事件重试时任务 `seq` 与 `since` 都不变，键相同，可据此跳过已写入的行；启动事件是唯一例外，首轮写失败重试可能留下两条 `dashboard.start`，不影响四项数据，时间线可接受。

### 4.7 ExportHealth

导出器的失败窗口与限频状态，只在内存里，重启清零。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `consecutive_failures` | `int` | 连续失败次数 | `0` |
| `last_error_code` | `str \| None` | 最近一次失败的错误码 | `None` |
| `last_error_phase` | `str \| None` | `assemble` / `events` / `serialize` / `write` | `None` |
| `last_error_at` | `Timestamp \| None` | 最近一次失败时间 | `None` |
| `last_audit_at` | `Timestamp \| None` | 最近一次失败审计时间 | `None` |
| `last_publish_at` | `Timestamp \| None` | 最近一次降级发布尝试时间 | `None` |
| `last_ok_at` | `Timestamp \| None` | 最近一次成功导出时间 | `None` |
| `recovered_pending` | `bool` | 是否有失败窗口等待恢复审计 | `False` |

### 4.8 ExportOutcome

一次导出的内部结果，供 `schedule` 决定是否保持脏标记；不对外暴露。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 是否完整写出 | 无 |
| `state_dir` | `str` | 状态目录绝对路径 | 无 |
| `files_written` | `tuple[str, ...]` | 本次实际写出的文件名 | `()` |
| `degraded` | `bool` | 是否发布了降级快照 | `False` |
| `event_count` | `int` | 本次追加的事件条数 | `0` |
| `error` | `ErrorEnvelope \| None` | 失败原因 | `None` |
| `duration_ms` | `int` | 从开始到返回的耗时 | `0` |

### 4.9 counters 保留键

`Snapshot.counters` 的类型是 `dict[str, int]`。top_design 5.29 已把下列键正式写进 `Snapshot` 契约；本文只给每个键的含义，查看器只读这些键，不猜测别的含义。

| 键 | 含义 | 取值 |
| --- | --- | --- |
| `schema_version` | 看板数据版本 | 固定 `1` |
| `agents_online` | 在线 Agent 数（`idle` + `busy`） | 非负整数 |
| `agents_idle` | 空闲 Agent 数 | 非负整数 |
| `agents_busy` | 忙碌 Agent 数 | 非负整数 |
| `agents_offline` | 离线 Agent 数 | 非负整数 |
| `tasks_queued` / `tasks_running` / `tasks_blocked` | 快照内各活跃态条数 | 非负整数 |
| `tasks_done` / `tasks_failed` / `tasks_cancelled` | 快照内各终态条数 | 非负整数 |
| `tasks_exported` | 快照内任务总数 | 非负整数 |
| `tasks_truncated` | 是否发生裁剪 | `0` / `1` |
| `processes_starting` / `processes_ready` / `processes_exited` / `processes_failed` | 进程状态计数 | 非负整数 |
| `events_tail` | 本次写进 `state.js` 的事件条数 | 0..200 |
| `audit_backpressure` | 审计是否处于背压 | `0` / `1` |
| `audit_degraded` | 审计是否降级或致命 | `0` / `1` |
| `audit_last_ok_at` | 审计最近一次正常状态的发布时间（epoch 秒）；`0` 表示未知 | 非负整数 |
| `export_ok` | 最近一次发布是否完整 | `0` / `1` |
| `export_failed_at` | 最近一次失败时间（epoch 秒） | `0` 表示没有失败过 |
| `export_last_ok_at` | 最近一次成功时间（epoch 秒） | `0` 表示尚未成功 |
| `stale_after_s` | 查看器判陈旧的秒数 | 正整数 |

`export` 在写出前补齐缺失的保留键（按 `0`，`schema_version` 固定 `1`），查看器不必处理缺键；`counters` 里未在表中列出的额外键原样保留，查看器忽略。

### 4.10 LastSnapshot

上一次已推进事件基线的快照；只在导出器内存里，重启后为空。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `snapshot` | `Snapshot \| None` | 上次差分基线；首次为 `None` | `None` |
| `last_task_event_seq` | `Seq` | 已写进时间线的最大 `task_events.seq` | `0` |
| `last_progress_seq` | `Seq` | 已写进时间线的最大 `progress_events.seq` | `0` |
| `events_tail` | `tuple[DashboardEvent, ...]` | 上次写进 `state.js` 的事件尾部，降级发布复用 | `()` |
| `generated_at` | `Timestamp \| None` | 上次基线的生成时间，用于防时钟回拨 | `None` |

`LastSnapshot` 在 `append_events` 成功之后、状态文件写入之前推进：这样写盘失败后重试不会重复追加事件，只会补写文件；重启后为空，因此不把上次进程的事件再补一遍。

### 4.11 LedgerRows

`read_ledger` 用只读连接取回的一组行；`tasks`、`task_events` 与 `progress_events` 可以由多次调用分别取，不保证跨调用同一快照。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `tasks` | `tuple[Task, ...]` | 六态当前任务，按状态与 `updated_at` / `task_id` 排序 | `()` |
| `results` | `dict[TaskId, str]` | 最近一段 `task_results.summary`，按 200 字符截断，只给时间线摘要 | `{}` |
| `events` | `tuple[TaskEvent, ...]` | `seq > last_task_event_seq` 的任务事件，按 `seq` 升序，最多 200 条 | `()` |
| `progress` | `tuple[ProgressEvent, ...]` | `seq > last_progress_seq` 的进度事件，按 `seq` 升序，最多 200 条 | `()` |

四张表按 `task_ledger.md` 5.2 的列名直接读：`tasks` 提供六态与卡字段，`task_events` 提供状态时间线与 `task_id` / `from_state` / `to_state` / `cause` / `at`，`task_results` 只取 `summary` 做 `done` 事件的摘要，`progress_events` 提供执行进度时间线（`task_id` / `kind` / `summary` / `at`）；结果正文不写进 `Snapshot`。生成事件时 `task.state` 的 `summary` 优先用 `results[task_id]`（`to_state = done` 且找得到结果），否则用 `event.cause`，两者都截断 200 字符。账本 schema 改列或改枚举时，本模块必须同步改这些查询。

### 4.12 AuditHealth

从 `state/audit/status.json` 取的最小健康摘要，只用于 `counters`；不读审计卷、`spool/` 与链。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `mode` | `str` | `ok` / `degraded` / `fatal` | `"ok"` |
| `backpressure` | `bool` | 审计队列是否已满并阻塞生产者 | `False` |
| `generated_at` | `Timestamp` | 审计发布该状态的时间 | 无 |
| `last_ok_at` | `Timestamp \| None` | 审计发布的最近一次正常时间：`mode = ok` 时为本次 `generated_at`，否则为 `None` | `None` |

## 5. 契约

### 5.1 状态目录、文件与生命周期

- 默认目录 `state_dir = state/dashboard`，相对 hub 的工作目录解析；**不相对仓库根**，也不写进 `docs/`、`src/` 或配置文件所在目录。它与账本 `state/hub.db`、审计 `state/audit/` 共用 `state/` 根。
- 目录链 `state/` 与 `state/dashboard/` 权限 `0700`；四个文件权限 `0600`。目录不能设 `0600`（没有执行位就无法进入），所以结构文档里的「权限 0600」按文件理解，见 12.4。
- 状态目录不入库：`state/`（看板、账本、审计等共用同一个根）已由 `.gitignore` 忽略，见 12.4。里面含 Agent 命令行与任务目标，按敏感数据处理；工作目录目前没有进快照，见 12.4。
- 文件与职责：

| 文件 | 内容 | 写入者 | 读者 | 原子性 |
| --- | --- | --- | --- | --- |
| `state.json` | 一份 `Snapshot` 的紧凑 JSON | `export` / `publish_degraded` | 桌面窗口 | 整文件替换 |
| `state.js` | `window.__HUB_STATE__` 与 `window.__HUB_EVENTS__` | `export` / `publish_degraded` | 浏览器页 | 整文件替换 |
| `events.jsonl` | 一行一条 `DashboardEvent` 的追加流 | `append_events` | 桌面窗口；导出自身读取尾部 | 追加 + `fsync`；滚动时整文件替换 |
| `index.html` | 静态页，加载 `state.js` 并渲染四块 | 首次缺失时从包内复制 | 浏览器页 | 整文件替换 |

- 外部只读资源：`state/hub.db` 以 `mode=ro` 打开，只读 `tasks` / `task_results` / `task_events`，不写、不借账本 `read_pool`；`state/audit/status.json` 只读健康摘要，不读审计卷与 `spool/`。两者都不在状态目录表里，也不由导出创建。
- 账本 schema 由 `task_ledger.md` 5.9 管理；表、列或枚举变化时本模块必须同步改 5.4 的三条查询，否则 `read_ledger` 会以 `unavailable` 失败。这是只读连接的代价，见 12.4。
- 生命周期：`schedule` 启动 → 建目录 → 确保 `index.html` → 调度线程打开账本只读连接 → 首轮导出（写 `dashboard.start`）→ 周期/变更导出 → `close` 时关闭连接并最后导出 → 线程退出。手动 `export` 可以在这条生命周期之外单独调用，使用调用线程自己的只读连接，但仍使用同一目录与同一把写锁。
- 目录里允许短暂出现 `.<文件名>.tmp.<pid>.<随机>` 临时文件；启动时清理超过 1 小时的残留临时文件，并记一条日志。

### 5.2 文件格式与编码

- 编码一律 UTF-8、不带 BOM；换行 `\n`；所有 JSON 用紧凑形式（`,` 与 `:` 后不加空格）；`ensure_ascii = False`，中文原样写出。
- 时间一律 ISO 8601 UTC 毫秒字符串，例如 `2026-12-13T03:24:56.123Z`；`Snapshot.generated_at` 必须是这个形式。
- `state.json` 的顶层键顺序固定为 `generated_at`、`agents`、`tasks`、`processes`、`counters`，与 [top_design.md](../top_design.md) 5.29 一致；文件末尾恰好一个 `\n`。
- `state.js` 的内容是两行：

```text
window.__HUB_STATE__ = <与 state.json 相同的 JSON>;
window.__HUB_EVENTS__ = <事件尾部 JSON 数组>;
```

  JSON 里的 U+2028、U+2029 转成 `\u2028` / `\u2029`，避免旧 JS 引擎把行分隔符当换行；通过 `<script src>` 加载，所以不转义 `</script>`。`state.js` 与 `state.json` 必须来自同一份 `Snapshot` 与同一批事件，不能各自生成。
- `events.jsonl` 一行一个对象，字段顺序固定为 `seq`、`key`、`at`、`kind`、`task_id`、`agent_id`、`from_state`、`to_state`、`summary`，行尾 `\n`；单行不超过 2 KiB，`summary` 超过 200 字符时截断并加 `…`。
- `index.html` 是 UTF-8 静态页，用 `<script src="state.js?_=时间戳">` 加载快照；`?` 查询串只用于绕过缓存，文件本身不改名。
- 数字一律十进制，不用科学计数法；`null` 表示空值，不写空字符串代替；布尔用 `true` / `false`，不写 `0` / `1`。

### 5.3 原子写、追加与一致性

- **目录准备**：写前确保父目录存在，按 `0700` 创建；已存在时若权限比 `0700` 宽，记一条告警但不擅自 `chmod` 别人的目录。
- **整文件替换**：在目标文件同目录建临时文件 `.<文件名>.tmp.<pid>.<uuid>`，用 `O_CREAT | O_EXCL` 与 `0600` 打开；循环写完全部字节；`os.fsync(fd)`；关闭；`os.replace(tmp, target)`；最后 `fsync` 父目录。任一步失败都删除临时文件并返回 `unavailable`，旧文件保持原样。
- **为什么必须同目录**：`rename` 只在同一文件系统内原子；跨目录或跨盘会退化成复制，读者可能看到半截。
- **重试**：`atomic_write` 整体重试 1 次（新建临时文件）；仍失败就放弃本次文件，保留旧文件，记失败。
- **多文件顺序**：先追加 `events.jsonl`，再写 `state.js`，最后写 `state.json`。事件先落盘，保证 `state.js` 里的 `__HUB_EVENTS__` 不会比文件本身新；浏览器优先拿到新快照，桌面最多晚一个写盘间隔。
- **多文件不是事务**：`state.js` 成功而 `state.json` 失败时，两个文件短暂不同代；失败方保留旧文件，`schedule` 保持脏标记，下一轮重写。查看器各自读到的文件都是完整的，不会解析失败。
- **事件先推进基线**：`append_events` 成功后就更新 `LastSnapshot` 的快照、`last_task_event_seq`、`last_progress_seq` 与事件尾部，再写 `state.js` / `state.json`。这样状态文件写失败后的重试不会重复追加事件，只会补写文件；如果进程在写文件前崩溃，内存基线丢失，重启后首轮只写 `dashboard.start`，也不会重复事件。
- **`index.html`**：缺失时从包内复制（同样走 `atomic_write`）；已存在时不覆盖，即使与包内版本不同，只记一条日志，避免抹掉用户自定义页。
- **`events.jsonl` 追加**：用 `O_APPEND | O_CREAT | O_WRONLY` 与 `0600` 打开，把本批所有行拼成一个字节串一次写入，再 `fsync`；不逐行打开、不逐行 `fsync`。将 `task_events` 与 `progress_events` 按各自的 `seq` 做归并排序（两者共用账本全局序号），再按 4.6 的 `key` 去重：`seen_keys` 在启动时从文件尾部 `events_keep_lines` 行建立，滚动后只保留尾部键；命中键的行直接跳过，不分配新 `seq`。启动时检查文件末尾：最后一个字节不是 `\n` 时，截断到最后一个 `\n`，丢弃可能写了一半的最后一行，并记一条日志；中间解析失败的行保留，查看器跳过并计数。
- **滚动**：追加前若「当前大小 + 本批大小 > `events_max_bytes`」，先读尾部 `events_keep_lines` 行，用 `atomic_write` 重写 `events.jsonl`，再追加本批。滚动期间读者可能短暂读到旧文件或新文件，两者都是完整行；滚动不重置 `seq`，新事件继续从文件尾部的最大 `seq` 加一。
- **读者不会读到半截 JSON**：`state.json` 与 `state.js` 只会被 `rename` 整体替换；`events.jsonl` 的一行在单次 `write` 内完成，且启动时修复尾行。这是本模块对查看器的核心承诺。

### 5.4 快照组装、排序与时间

- **Agent**：注册表 `page(AgentQuery(capability=None))` 一次取回全部在册 Agent；只取 `agents`，忽略 `templates`。按 `agent_id` 升序写入 `Snapshot.agents`；`offline` 的 Agent 也保留，隐藏会让看板误以为名字不存在。
- **账本连接**：调度线程持有一条 `sqlite3` 只读连接，按 `mode=ro` 打开 `state/hub.db`；手动导出在调用线程临时开一条，用完关闭。连接不跨线程共享、不借账本 `read_pool`、不开写连接、不设长事务。每次 `read_ledger` 调用在自己的读事务里完成；`tasks`、`task_events` 与 `progress_events` 是多次调用，不保证跨调用同一快照，允许事件与卡片差一个周期（事件可能比卡片新）。
- **任务卡片**：字段直接来自 `Task`，含目标、截止时间、`assignee`、`attempts`（重试次数）；看板只读，不计算新的重试次数。
- **任务**：直接查 `tasks`：六个状态各一次 `WHERE state = ? ORDER BY updated_at DESC, task_id DESC LIMIT <每态上限> + 1`；`task_results` / `task_events` / `progress_events` 的读取见 4.11 与 8.1。组装顺序固定为 `queued`、`running`、`blocked`、`done`、`failed`、`cancelled`，同状态内按 `updated_at` 降序、`task_id` 降序；裁剪见 5.5。
- **Agent 卡片**：字段来自 `AgentDescriptor`（名称、能力、忙闲、当前任务、pid、`started_at`）；「最近事件」从本次时间线里按 `agent_id` 取最近一条，没有则留空。
- **进程**：调进程管理 `list_status()` 一次取全量 `ProcessInfo`，按 `agent_id` 映射到 `Snapshot.agents`；没有对应行的 Agent 跳过。`ProcessInfo.command` 已由进程管理打码，超过 512 B 时按 UTF-8 字节截断并加 `…`，环境变量值不进入 `ProcessInfo`，也不由导出补写、不回落原始 argv。`ProcessInfo` 已含 `workdir` 与 `stdio_held`，进程表直接展示工作目录与 stdio 是否在握，导出不自行拼路径、不推断句柄状态。
- **时间**：`generated_at` 取组装开始时的 UTC 时间；如果比上次快照的 `generated_at` 早（时钟回拨），取上次值加 1 毫秒，保证严格递增。`collected_at` 只用于日志，不写进 `Snapshot`。
- **审计健康**：`read_audit_status` 读 `state/audit/status.json`；`mode = ok` 时 `audit_degraded = 0`，`degraded` / `fatal` 时为 `1`，`backpressure` 原样映射为 `audit_backpressure`，`audit_last_ok_at` 直接取 `status.json` 的 `last_ok_at` 转 epoch 秒（审计在 `mode = ok` 时写入本次 `generated_at`，降级/致命时为 `null`），`null` 或字段缺失时记 `0`。文件缺失、JSON 损坏时置 `audit_degraded = 1`、`audit_last_ok_at = 0`，记一条日志，**不让整次导出失败**。
- **计数**：`assemble_snapshot` 末尾调用 `build_counters`，从裁剪后的 `agents` / `tasks` / `processes`、当前 `ExportHealth` 与 `AuditHealth` 生成 4.9 的键；`export_ok` 在组装时先按健康状态给值，`export` 在序列化前把本次要写的快照置 `export_ok = 1`、`export_last_ok_at` 为当前时间，`export_failed_at` 保留最近失败时间；写盘失败时文件没有替换，旧文件里的 `export_ok` 仍是 `0`。
- **排序稳定**：同一份状态每次组装出同样的顺序，便于查看器对比与测试断言；`Snapshot` 的元组不依赖字典遍历顺序。
- **首轮与不补历史**：启动时把 `last_task_event_seq` 初始化为账本里的 `max(0, MAX(task_events.seq) - events_tail)`，`last_progress_seq` 同理取 `max(0, MAX(progress_events.seq) - events_tail)`；首轮两张表各最多取最近 200 条，合并后按 `seq` 排序取尾部 200 条，不补更早历史；之后分别按 `seq > last_task_event_seq` 与 `seq > last_progress_seq` 增量取，再合并按 `seq` 排序。更早的历史在账本与审计里。

### 5.5 裁剪与配额

任务超过 500 条时**不全量导出**，按下面的优先级裁剪：

| 优先级 | 状态 | 每态上限 | 排序 | 说明 |
| --- | --- | --- | --- | --- |
| 1 | `running` | `max_active_per_state` = 200 | `updated_at` 降序 | 在飞任务最重要，先占名额 |
| 2 | `blocked` | 200 | 同上 | 等人决策，需要被看见 |
| 3 | `queued` | 200 | 同上 | 积压需要被看见，但可最后截断 |
| 4 | `done` | `max_terminal_per_state` = 100 | 同上 | 最近完成 |
| 5 | `failed` | 100 | 同上 | 最近失败 |
| 6 | `cancelled` | 100 | 同上 | 最近取消 |

- 先按优先级依次填，累计到 `max_tasks = 500` 即停；同一状态超过上限时只留最近若干条，其余丢弃并置 `tasks_truncated = 1`。
- `tasks_exported` 是实际写进快照的条数；各 `tasks_<state>` 是实际条数，不是全库条数。看板据此显示「本列只显示最近 N 条」，不谎称全量。
- 被丢弃的任务仍可通过 CLI 的 `task.list` 或只读连接查询；看板不承担全量盘点的职责。
- 事件：`state.js` 里的 `__HUB_EVENTS__` 只放尾部 `events_tail = 200` 条；`events.jsonl` 本身可以更长，超过 `events_max_bytes` 时按 5.3 滚动到 `events_keep_lines = 2000` 行。
- `Snapshot` 本身没有单字段字节上限；`TaskSpec.goal` 与 `acceptance` 已在账本侧限长，导出不二次裁剪，只依赖目录 `0600` 保护。
- `index.html` 不设大小上限；它是静态资源，不随快照增长。

### 5.6 调度、脏标记与合并窗口

- `schedule(interval_s=2)` 启动一个名为 `dashboard-export` 的后台线程，立即返回；注册表与进程管理的取数通过 `snapshot_provider` 排回事件循环，账本三表与审计 `status.json` 由本线程用自己的只读连接/文件读取组装、裁剪、序列化与写盘。
- **周期**：线程用 `threading.Event.wait(timeout=到下次周期)` 等待；每 `interval_s` 醒来一次，作为漏通知的兜底；每 `full_refresh_s = 60` 秒至少强制导出一次，避免某次 `mark_dirty` 丢失后看板永久停更。
- **立即补写**：hub 装配层在注册表、任务账本、进程管理成功改变状态后调用 `mark_dirty(source)`，把脏标记置真并 `set` 唤醒事件；线程醒来后先等 `coalesce_ms = 250` 毫秒，把同一波变更合并成一次导出，再取数与写盘。
- **无变更跳过**：取到 `Snapshot` 后与 `last_snapshot` 比较；只比较 `agents`、`tasks`、`processes`、4.9 里的结构性计数（含审计健康位）与 `export_ok`，忽略 `generated_at`、`export_last_ok_at` 与 `events_tail`。全部相同且不是首次、不是关闭、未到 `full_refresh_s` 时，**不调用 `export`、不写任何文件**，只清脏标记并回到等待。`export_ok` 从 `0` 回到 `1` 算变化，保证恢复后一定重写一次。
- **脏标记不丢**：导出进行中又收到 `mark_dirty`，标记保持为真；本轮结束后立即再跑一轮，不把新变更留到下一个 2 秒周期。
- **首轮**：线程启动即置脏，先写一份带 `dashboard.start` 事件的快照；首轮失败按 5.7 降级，不阻塞 hub 启动。
- **关闭**：`close(timeout_s=5)` 置停止标志并唤醒线程；线程无论是否有脏标记，都把当前 `last_snapshot` 再写一次，确认四个文件完整，然后退出；从未成功导出时跳过最后一次写并记日志；仍处于失败窗口时走降级发布，不把 `export_ok` 置回 `1`；`close` 最多等 `close_timeout_s`，超时只记日志，不让 hub 卡死。
- **`schedule` 幂等**：同一导出器重复调用 `schedule` 不新建线程；传入新的 `interval_s`（1..60）时更新周期，越界返回 `invalid_argument`。
- **时钟**：周期等待用单调时钟，不用墙钟；`generated_at` 用墙钟并按 5.4 防回拨。这样系统时间调整不会让导出线程睡过头或空转。

### 5.7 失败语义与重试

失败分四类，处理不同，**都不改变业务状态**：

| 阶段 | 典型原因 | 处理 | 文件结果 |
| --- | --- | --- | --- |
| `assemble` | 注册表 `page` 抛错、账本只读连接打开或 `tasks` 查询失败、`provider` 超时 | `record_failure`；用上次快照发布降级版；保持脏标记 | `state.js` / `state.json` 数据仍是上次，`export_ok = 0`；没有上次快照时写空快照 |
| `events` | `task_events` / `task_results` / `progress_events` 读取失败、`events.jsonl` 追加失败、滚动重写失败 | `record_failure`；**不写** `state.js` / `state.json`，保留旧文件；保持脏标记 | 旧文件不动，避免时间线领先于状态 |
| `serialize` | 快照字段异常、JSON 编码失败 | `record_failure`；**不写** `state.js` / `state.json`，保留旧文件；保持脏标记 | 旧文件不动 |
| `write` | 磁盘满、只读文件系统、权限被改 | `record_failure`；重试 1 次；仍失败保留旧文件；保持脏标记 | 旧文件不动；临时文件清掉 |

- **进程取数失败不拖垮整次导出**：`list_status()` 抛错时把 `processes` 置空、`process_errors` 记原因，注册表与账本部分照常组装；单个 `ProcessInfo` 字段异常只跳过该行。
- **审计状态不可读不拖垮导出**：`status.json` 缺失、JSON 损坏或 `last_ok_at` 缺失时，`audit_degraded = 1`、`audit_last_ok_at = 0`，记日志后继续写状态文件；审计故障只让查看器标红，不停止看板。
- **降级发布**：`publish_degraded` 复制 `last_snapshot`（没有则用空快照），把 `counters.export_ok` 置 `0`、`export_failed_at` 置当前 epoch 秒，`export_last_ok_at` 沿用上次成功值；然后按正常序列化与原子写发布。降级发布**不更新 `last_snapshot`**，恢复后 Agent/进程仍按上次快照差分，任务事件与进度事件分别按 `last_task_event_seq` / `last_progress_seq` 补，失败期间发生的变化会在恢复后的第一轮补进时间线。降级发布不追加 `events.jsonl`，避免在故障路径上再扩大写失败面；失败原因进应用日志与审计。
- **限频**：降级快照最多每 `error_publish_interval_s = 10` 秒重写一次；同类失败最多每 `error_audit_interval_s = 60` 秒写一条审计。两者都不改变「每个失败都记日志」。
- **恢复**：`record_success` 在连续失败后第一次成功时返回「恢复」，`export_ok` 回到 `1`，写一条恢复审计；`export_failed_at` 保留上次失败时间供查看器显示。恢复不追加 `events.jsonl` 行，时间线只记录业务变化与启动。
- **谁记失败、谁记成功**：`export` 在自己的校验、事件、序列化、写盘失败时先 `record_failure` 再抛出；`schedule` 在整轮 `export` 返回成功后调 `record_success`。手动导出失败也会记健康，但没有调度线程收尾，下一次调度成功时再关窗口。
- **不崩 hub**：`export` 的异常在 `schedule` 线程内被捕获；手动 `export` 把异常映射成 `unavailable` / `invalid_argument` / `internal` 返回给调用方；两种情况都不触发进程退出。
- **不重试业务请求**：失败只重试写文件与下一轮取数，不重新派活、不重建会话、不改任务状态。

### 5.8 错误映射

| 错误码 | 触发点 | 调用方该怎么做 |
| --- | --- | --- |
| `invalid_argument` | `interval_s` 不在 1..60、`Snapshot` 时间格式错、`task_id` / `agent_id` 重复、`counters` 含非整数 | 修参数或修组装代码；不要用同参数循环重试 |
| `unavailable` | 目录不可写、磁盘满、`rename` 失败、`fsync` 失败、账本只读连接打开或查询失败、`provider` 超时、hub 正在关闭 | 退避后重试整次导出；看板保留旧文件，不删数据 |
| `internal` | 序列化中的未预期异常 | 带 `trace_id` 报给 lead，查应用日志 |

没有 `not_found`、`conflict`、`denied`、`timeout`：导出不按编号查单个对象，不做并发抢占，不做权限判定；`provider` 超时在内部归入 `unavailable`，不把 `timeout` 暴露给查看器。

### 5.9 启动、重启与关闭

- **启动**：读配置 → 确保 `state/` 与 `state/dashboard/`（`0700`）→ 清理过期临时文件 → 确保 `index.html` → 打开账本只读连接，读 `MAX(task_events.seq)` 并回退 `events_tail` 初始化 `last_task_event_seq` → 从 `events.jsonl` 尾部读最大 `seq`（文件不存在或尾行损坏时从 1 开始）→ 首轮导出。**不把旧 `state.json` 当作差分基线**，避免重启后重复生成上次已经写过的事件；旧文件在首轮成功后被覆盖。
- **崩溃**：进程被杀时可能留下临时文件或半行事件；下次启动按 5.3 清理临时文件、修复尾行。旧 `state.json` / `state.js` 仍然是完整文件，查看器不会解析失败，只是 `generated_at` 较旧。
- **重启后的时间线**：`events.jsonl` 的 `seq` 从尾部续号；`last_task_event_seq` 与 `last_progress_seq` 分别从账本尾部回退 200 条重新扫一遍，已写过的行按 `key` 去重，因此不会重复，但只回看最近 200 条，更早的不补。空档在审计与账本里。
- **关闭**：`close` 先置停止标志，再让线程做最后一次导出；最后写失败只记日志，不阻塞 hub 退出。关闭后不再响应 `mark_dirty`，也不接受新的 `export` 调用（返回 `unavailable`）。
- **不做 schema 迁移**：`state.json` 加字段时靠查看器忽略未知字段；`schema_version` 变化才需要改查看器，导出端不读旧文件做迁移。
- **账本 schema 版本**：只读连接打开后读 `PRAGMA user_version`；高于本模块支持的版本时 `read_ledger` 返回 `unavailable` 并记日志，不改库、不猜列；见 12.4。

## 6. 身份与权限

### 6.1 允许的调用方

| 调用方 | 可调接口 | 说明 |
| --- | --- | --- |
| hub 装配层 | `export` | 手动导出；`Snapshot` 由装配层组装，导出只信任其结构校验 |
| hub 生命周期 | `schedule`、`close` | 启动与关闭；只有它能拉起/停止后台线程 |
| CLI `dashboard --export` | `export` | 一次性导出，进程退出前写完；不启动调度线程 |
| 注册表 / 任务账本 / 进程管理（经 hub 装配层转发） | `mark_dirty` | 只通知，不读返回值，不阻塞业务 |
| 浏览器页 / 桌面窗口 | 无 | 只读文件；不是本模块的调用方 |

看板不暴露成 MCP 工具，也不接受 Agent 直接调用；`Snapshot` 由 hub 进程内构造，`export` 仍做结构校验，防止组装 bug 把半成品写出去。`meta.actor` 只用于审计，不参与权限判定；导出器没有角色概念。

### 6.2 线程与调用纪律

- `schedule` 的后台线程只做「组装、裁剪、序列化、写盘」；注册表与进程管理的读调用通过 `snapshot_provider` 排回 hub 事件循环，符合它们的调用纪律；账本只读连接由该线程独占，审计 `status.json` 也在该线程读，不跨线程共享连接。
- `export` 是同步阻塞调用，做磁盘 IO；**事件循环线程不得直接调用 `export`**，必须 `await asyncio.to_thread(export, snapshot)` 或由 `schedule` 线程/CLI 主线程调用。
- 同一导出器只有一把写锁：手动 `export` 与 `schedule` 的导出串行，不会同时写同一目录；SQLite 只读连接按线程各持一条，不跨线程共享。
- `mark_dirty` 可以在任意线程调用：只做一次原子置位与 `Event.set()`，不加业务锁、不取数。
- `last_snapshot`、`ExportHealth` 与事件尾部由一把短锁保护；写盘期间不持锁，避免下一轮导出与 `mark_dirty` 被磁盘 IO 拖住。
- `snapshot_provider` 在事件循环上执行，只取注册表与进程管理，目标是在 100 毫秒内返回；超过 `provider_timeout_s = 2` 秒按 `unavailable` 处理，本次降级，不无限等。
- 日志只记 `state_dir`、阶段、错误码、文件数与耗时；不记任务目标、验收标准、命令行正文与事件 `summary`。

## 7. 接口规格

约定：`meta` 是 [top_design.md](../top_design.md) 5.3 的 `RequestMeta`；导出只用 `trace_id` 与 `actor` 写失败审计，`client_request_id` 不参与去重（导出可安全重放）。`export` 是唯一写文件的接口，`schedule` 只负责触发。

### 7.1 export

```python
export(snapshot: Snapshot, meta: RequestMeta | None = None) -> str
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `snapshot` | `Snapshot` | 要写出的全量快照，字段见 top_design 5.29 | 无 |
| `snapshot.generated_at` | `Timestamp` | 生成时间，必须不早于上次快照 | 无 |
| `snapshot.agents` | `tuple[AgentDescriptor, ...]` | Agent 快照，按 `agent_id` 唯一 | `()` |
| `snapshot.tasks` | `tuple[Task, ...]` | 任务快照，`task_id` 唯一 | `()` |
| `snapshot.processes` | `tuple[ProcessInfo, ...]` | 进程快照，`agent_id` 唯一 | `()` |
| `snapshot.counters` | `dict[str, int]` | 计数与导出状态位，见 4.9 | `{}` |
| `meta` | `RequestMeta \| None` | 追踪号与调用方；空时生成 `dash-<uuid>` | `None` |

- 返回：状态目录的绝对路径（`str`）。返回成功表示 `events.jsonl` 已追加、`state.js` 与 `state.json` 已替换、`index.html` 可用；不表示 `state.json` 里的 `generated_at` 一定比调用方时钟新（时钟回拨时按 5.4 处理）。
- 错误：`invalid_argument`（时间格式、唯一性、`counters` 类型或 `generated_at` 倒退）、`unavailable`（目录/文件 IO、`rename`、`fsync`、磁盘满、只读文件系统、账本只读连接打开或 `task_events` / `task_results` 查询失败、hub 关闭中）、`internal`（序列化未预期异常）。
- 幂等：**不重复追加已写事件**。任务事件按 `task_events.seq` 的 `key` 去重，Agent/进程事件按 `since` 去重；同一 `Snapshot` 重试不会产生重复行。若两次调用之间账本有新事件，第二次会正常追加这些新事件，这是预期行为；上次写了一半的文件会在本次重写补齐。
- 备注：`export` 用只读连接读 `task_events` / `task_results`，表或列变化时必须同步改查询（见 5.4、12.4）。失败时按 5.7 记 `ExportHealth` 并限频写审计；`export` 自己不发布降级快照，降级只由 `schedule` 在取数失败时调用 `publish_degraded`。手动调用方若需要降级视图，先构造上次快照再调用。

### 7.2 schedule

```python
schedule(interval_s: int = 2) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `interval_s` | `int` | 周期导出秒数，1..60 | `2` |

- 返回：`None`；线程启动后立即返回，不等待首轮导出完成。
- 错误：`invalid_argument`（`interval_s` 不在 1..60）、`unavailable`（hub 正在关闭、线程创建失败）。
- 幂等：**是**。已启动时重复调用只更新周期，不新建线程；相同参数重复调用无副作用。
- 备注：启动即置脏做首轮导出；之后按 5.6 的周期、`mark_dirty` 与 `full_refresh_s` 决定是否写盘。`mark_dirty(source)` 是本模块的内部入口，不是跨组件接口：装配层在注册表、账本、进程管理成功写入后调用它，参数只用于日志；top_design 6.9 已列该内部入口，见 12.4。`close` 同属内部入口，见 5.6、5.9。

## 8. 调用时序

画图与说明的规则：

- 参与者取自「设计结构」里的函数与资源；参与本次调用的元素一个都不能省，公共流水线按实际出现画成独立参与者。
- 每张图先写「过程 / 调用方 / 输入 / 输出」，再给有序列表；列表编号与图中 `autonumber` 的编号一一对应，`Note` 不占编号。
- 每一步写清：① 输入来自前面哪一步的产出；② 对输入做了什么；③ 产出什么。第 1 步先把调用方与请求定义清楚。
- 8.1 与 8.2 对应两个接口；8.3 是 `schedule` 的失败路径，8.4 是查看器消费路径，都不是新接口，因此 7 仍只有两个接口规格。

### 8.1 export

过程：一次完整导出；调用方：hub 装配层手动调用或 `schedule` 线程；输入：`Snapshot` 与可选 `RequestMeta`；输出：状态目录路径。

```mermaid
sequenceDiagram
    autonumber
    participant C as 调用方（装配层 / schedule 线程）
    participant E as export
    participant V as validate_snapshot
    participant D as diff_snapshot
    participant L as last_snapshot
    participant LEDGER as read_ledger / 只读连接
    participant A as append_events
    participant H as index.html 资源
    participant S as serialize
    participant W as atomic_write
    participant F as 状态目录

    C->>E: export(snapshot, meta)
    E->>V: validate_snapshot(snapshot)
    V-->>E: 规范化 Snapshot 或 invalid_argument
    E->>D: diff_snapshot(last_snapshot, snapshot)
    D->>L: 读上次快照与事件尾部
    L-->>D: Snapshot 或 None
    D-->>E: SnapshotDiff
    E->>LEDGER: read_ledger(last_task_event_seq)
    LEDGER-->>E: LedgerRows（task_events / task_results 摘要）
    E->>A: append_events(LedgerRows, SnapshotDiff, generated_at)
    A->>F: 追加 events.jsonl 行并 fsync
    F-->>A: 已落盘的新 seq
    A-->>E: DashboardEvent[]（尾部 200 条）
    E->>L: 更新 last_snapshot、last_task_event_seq 与事件尾部
    E->>H: ensure_index_html(state_dir)
    H-->>E: 已存在 / 已复制 / 警告
    E->>S: serialize(snapshot, events_tail)
    S-->>E: state.js 与 state.json 字节
    E->>W: atomic_write(state.js, bytes)
    W->>F: 临时文件 → fsync → rename
    F-->>W: 已替换
    W-->>E: 已写入
    E->>W: atomic_write(state.json, bytes)
    W->>F: 临时文件 → fsync → rename
    F-->>W: 已替换
    W-->>E: 已写入
    E-->>C: 状态目录路径
```

1. 调用方把 `Snapshot` 与可选的 `RequestMeta` 交给 `export`；`Snapshot` 已由装配层或 8.2 的 `assemble_snapshot` 产出，`meta` 空时导出生成 `dash-<uuid>`。
2. `export` 调 `validate_snapshot`，输入第 1 步的 `Snapshot`，校验时间格式、`task_id` / `agent_id` 唯一性、`counters` 类型与 `generated_at` 不早于上次。
3. `validate_snapshot` 返回规范化后的 `Snapshot`（固定排序）；不合法时短路为 `invalid_argument`，不写任何文件。
4. `export` 调 `diff_snapshot`，输入规范化快照与 `last_snapshot`，只找 Agent 与进程的变化；任务时间线不在这里差分。
5. `diff_snapshot` 读 `last_snapshot` 里的快照与事件尾部；首次导出时为空。
6. `last_snapshot` 返回上次快照或 `None`，`None` 表示这是本次进程首轮。
7. `diff_snapshot` 返回 `SnapshotDiff`；首轮只置 `started = True`，任务事件另从账本读。
8. `export` 调 `read_ledger`，输入 `last_task_event_seq` 与 `last_progress_seq`，用只读连接取增量任务事件、进度事件与 `done` 事件的结果摘要。
9. `read_ledger` 返回 `LedgerRows`（`task_events` 与 `progress_events` 各按 `seq` 升序、`task_results.summary` 已截断 200 字符）。
10. `export` 调 `append_events`，输入 `LedgerRows`、`SnapshotDiff` 与本次 `generated_at`，要求生成事件行并按 `seq` 递增。
11. `append_events` 先按 `key` 跳过 `seen_keys` 里已有的行，再把剩余行拼成一批追加到 `events.jsonl` 并 `fsync`；必要时先按 5.3 滚动（滚动复用 `atomic_write`，本图只画非滚动路径）。
12. 状态目录确认落盘并把新的最大 `seq` 返回给 `append_events`。
13. `append_events` 返回本次新增事件与尾部 200 条，供 `state.js` 内嵌。
14. `export` 更新 `last_snapshot`、`last_task_event_seq`、`last_progress_seq` 与事件尾部；此后即使状态文件写失败，重试也不会重复追加事件。
15. `export` 调 `ensure_index_html`，输入状态目录；页面不存在时复制包内 `index.html`，存在时保留。
16. `index.html` 资源返回「已存在 / 已复制 / 警告」；包内资源缺失只警告，不中断导出。
17. `export` 调 `serialize`，输入规范化快照与第 13 步的事件尾部，生成 `state.js` 与 `state.json` 两份字节。
18. `serialize` 返回两份字节；两者来自同一份快照与同一批事件，键顺序固定。
19. `export` 调 `atomic_write` 写 `state.js`，输入文件路径、字节与 `0600` 模式。
20. `atomic_write` 在状态目录建临时文件，写完后 `fsync` 文件并 `rename` 成 `state.js`。
21. 状态目录确认 `state.js` 已替换；旧文件要么完整旧版，要么完整新版。
22. `atomic_write` 把成功交回 `export`。
23. `export` 再次调 `atomic_write` 写 `state.json`，输入同一批字节里的 JSON 部分。
24. `atomic_write` 重复临时文件 → `fsync` → `rename` 的流程。
25. 状态目录确认 `state.json` 已替换。
26. `atomic_write` 把成功交回 `export`。
27. `export` 把状态目录绝对路径返回给调用方，本次导出结束。

### 8.2 schedule

过程：启动后台线程后，周期检查与变更唤醒交替，只有内容变化或到兜底周期才写盘；调用方：hub 生命周期（启动/关闭）与 hub 装配层转发的变更通知；输入：`interval_s`；输出：无（文件由后台写）。

```mermaid
sequenceDiagram
    autonumber
    participant HUB as hub 装配层
    participant SCH as schedule
    participant LOOP as run_loop
    participant DIRTY as mark_dirty / wake_event
    participant PROV as snapshot_provider
    participant LEDGER as read_ledger / 只读连接
    participant ASM as assemble_snapshot
    participant TRIM as trim_tasks
    participant CNT as build_counters
    participant AUDSTAT as read_audit_status
    participant EXP as export

    HUB->>SCH: schedule(interval_s=2)
    SCH->>SCH: 校验 1..60、线程未启动、登记关闭钩子
    SCH->>LOOP: 启动 dashboard-export 线程 run_loop()
    SCH-->>HUB: 返回 None（已启动）
    LOOP->>DIRTY: mark_dirty("startup")
    DIRTY-->>LOOP: dirty = true
    LOOP->>PROV: snapshot_provider()
    PROV-->>LOOP: AgentPage / ProcessInfo[]
    LOOP->>ASM: assemble_snapshot(source, now)
    ASM->>LEDGER: read_ledger(六态 state)
    LEDGER-->>ASM: Task 元组
    ASM->>TRIM: trim_tasks(tasks, max_tasks=500)
    TRIM-->>ASM: tasks + dropped
    ASM->>CNT: build_counters(agents, tasks, processes, health)
    CNT->>AUDSTAT: read_audit_status()
    AUDSTAT-->>CNT: AuditHealth
    CNT-->>ASM: counters
    ASM-->>LOOP: Snapshot
    LOOP->>EXP: export(snapshot, meta)
    EXP-->>LOOP: 状态目录路径
    LOOP->>DIRTY: clear_dirty()
    LOOP->>DIRTY: wait(timeout=2s)
    HUB->>DIRTY: mark_dirty("ledger.transition")
    DIRTY-->>LOOP: 唤醒
    LOOP->>LOOP: 合并 250ms 窗口内的多次通知
    LOOP->>PROV: snapshot_provider()
    PROV-->>LOOP: 新页
    LOOP->>ASM: assemble_snapshot(source, now)
    ASM->>LEDGER: read_ledger(六态 state)
    LEDGER-->>ASM: Task 元组
    ASM-->>LOOP: Snapshot（与上次相同）
    LOOP->>LOOP: 差分无变化，跳过 export
    LOOP->>DIRTY: wait(next)
    HUB->>LOOP: close() 置 stop_event
    LOOP->>EXP: export(last_snapshot.snapshot, meta)
    EXP-->>LOOP: 状态目录路径
    LOOP-->>SCH: 线程退出
    SCH-->>HUB: close 完成
```

1. hub 装配层把 `interval_s = 2` 交给 `schedule`，定义本次启动的后台导出。
2. `schedule` 校验参数、确认线程尚未启动，并登记关闭钩子；不合法时直接 `invalid_argument`。
3. `schedule` 启动 `dashboard-export` 线程执行 `run_loop`，线程持有停止事件与脏标记。
4. `schedule` 立即向 hub 返回 `None`；首轮导出在后台进行，不阻塞 hub 启动。
5. `run_loop` 调 `mark_dirty("startup")`，把首轮标成待导出。
6. 脏标记返回 `dirty = true`，线程不必等待第一个 2 秒周期。
7. `run_loop` 调 `snapshot_provider`，把注册表与进程管理的取数请求排回 hub 事件循环。
8. `snapshot_provider` 在事件循环上读注册表 `page` 与进程管理 `status`，返回 `AgentPage` / `ProcessInfo[]`。
9. `run_loop` 把原始页与当前时间交给 `assemble_snapshot`。
10. `assemble_snapshot` 调 `read_ledger`，用只读连接按六态查 `tasks`。
11. `read_ledger` 返回六态任务元组；账本 schema 改列时这里要同步改。
12. `assemble_snapshot` 调 `trim_tasks`，输入六态任务元组与 `max_tasks = 500`。
13. `trim_tasks` 按 5.5 的优先级裁剪，返回任务元组与丢弃数。
14. `assemble_snapshot` 调 `build_counters`，输入 Agent、裁剪后任务、进程与 `ExportHealth`。
15. `build_counters` 调 `read_audit_status` 读 `state/audit/status.json`。
16. `read_audit_status` 返回 `AuditHealth`；文件缺失或损坏时按 `audit_degraded = 1` 继续。
17. `build_counters` 返回 4.9 的计数字典，含审计背压与降级位。
18. `assemble_snapshot` 把 `Snapshot` 交回 `run_loop`。
19. `run_loop` 调 `export`，传入快照与该轮 `meta`；首轮事件里带 `dashboard.start`。
20. `export` 写完文件并返回状态目录路径。
21. `run_loop` 清脏标记，表示本轮变更已写出。
22. `run_loop` 用 `wait(timeout=2s)` 等下一次周期或唤醒。
23. 运行期账本完成一次状态迁移，hub 调 `mark_dirty("ledger.transition")`。
24. 脏标记唤醒 `run_loop`，不必等满 2 秒。
25. `run_loop` 在 250 毫秒合并窗口内收拢同一波通知，只准备一次取数。
26. `run_loop` 再次调 `snapshot_provider` 取新页。
27. `snapshot_provider` 返回新页；此时可能包含刚迁移的 Agent 或进程状态。
28. `run_loop` 再次调 `assemble_snapshot` 组装。
29. `assemble_snapshot` 再次调 `read_ledger` 读六态任务。
30. `read_ledger` 返回任务元组；与上一轮相同。
31. `assemble_snapshot` 返回新 `Snapshot`；若与上次相同，则第 32 步判定跳过（trim 与 counters 的细节与首轮相同，图里省略）。
32. `run_loop` 比较 `Snapshot` 与 `last_snapshot.snapshot` 的 `agents`、`tasks`、`processes`、结构性计数与 `export_ok`（含审计健康位）；全部相同则不调用 `export`，本轮不写文件。
33. `run_loop` 回到等待；每 60 秒的兜底周期会强制导出一次，防漏通知。
34. hub 关闭时调用 `close()`，置 `stop_event`。
35. `run_loop` 退出前把当前快照再写一次，调用 `export(last_snapshot.snapshot, meta)`；从未成功导出时跳过并记日志，处于失败窗口时改走 `publish_degraded`。
36. `export` 返回最后一次写出的状态目录路径。
37. `run_loop` 通知 `schedule` 线程已退出。
38. `schedule` 完成 `close`，hub 可以退出，账本只读连接随线程关闭。

### 8.3 导出失败兜底

过程：取数失败后发布降级快照并限频告警；调用方：`schedule` 线程；输入：异常与上次快照；输出：降级文件或保留旧文件，外加一条审计。

```mermaid
sequenceDiagram
    autonumber
    participant R as run_loop
    participant P as snapshot_provider
    participant H as record_failure / record_success
    participant G as publish_degraded
    participant S as serialize
    participant W as atomic_write
    participant F as 状态目录
    participant L as 应用日志
    participant A as 审计日志

    R->>P: snapshot_provider()
    P-->>R: 抛出 unavailable（注册表/进程管理取数或账本连接失败）
    R->>H: record_failure("assemble", error)
    H-->>R: 是否在告警窗口（首败或距上次 ≥ 60s）
    R->>G: publish_degraded(last_snapshot, error)
    G->>G: 复制上次快照，置 export_ok=0、export_failed_at
    G->>S: serialize(degraded, events_tail)
    S-->>G: state.js / state.json 字节
    Note over G,W: 下面两次写入任一失败，都进入保留分支
    G->>W: atomic_write(state.js, bytes)
    W->>F: 临时文件 → fsync → rename
    F-->>W: 已替换
    W-->>G: OK
    G->>W: atomic_write(state.json, bytes)
    W->>F: 临时文件 → fsync → rename
    F-->>W: 已替换
    W-->>G: OK
    alt 两个文件都成功
        G-->>R: 已发布（export_ok = 0）
    else 任一文件写失败（磁盘满 / 只读）
        W-->>G: unavailable
        G-->>R: 保留上次文件
    end
    R->>L: log.error(phase, error_code, state_dir)
    R->>A: emit(dashboard.export_failed)（窗口内）
    A-->>R: 入队即返回
    Note over R,H: 后续某一轮成功导出后
    R->>H: record_success()
    H-->>R: 关闭失败窗口，返回 recovered
    R->>A: emit(dashboard.export_recovered)
    A-->>R: 入队即返回
```

1. `run_loop` 调 `snapshot_provider` 取本轮数据。
2. `snapshot_provider` 在事件循环上取注册表或进程管理失败，或 `assemble_snapshot` 的账本只读连接打不开，抛出 `unavailable`；本轮没有完整快照。
3. `run_loop` 调 `record_failure("assemble", error)`，把连续失败次数加一。
4. `record_failure` 返回是否进入告警窗口：首次失败或距上次审计 ≥ 60 秒时为真。
5. `run_loop` 调 `publish_degraded`，输入 `last_snapshot` 与错误；没有上次快照时用空快照。
6. `publish_degraded` 复制上次快照，把 `counters.export_ok` 置 `0`、`export_failed_at` 置当前 epoch 秒，保留数据部分，**不更新** `last_snapshot`。
7. `publish_degraded` 调 `serialize`，输入降级快照与 `last_snapshot.events_tail`（没有上次尾部时为空数组），生成两份字节。
8. `serialize` 返回降级后的 `state.js` 与 `state.json` 字节。
9. `publish_degraded` 调 `atomic_write` 写 `state.js`，失败则走 18–19 的保留分支。
10. `atomic_write` 建临时文件、`fsync` 并 `rename` 到 `state.js`。
11. 状态目录确认替换成功，查看器下次加载会看到红色状态位。
12. `atomic_write` 返回成功；`publish_degraded` 继续写 `state.json`。
13. `publish_degraded` 调 `atomic_write` 写 `state.json`，与 `state.js` 使用同一份降级快照。
14. `atomic_write` 对 `state.json` 重复临时文件、`fsync` 与 `rename`。
15. 状态目录确认 `state.json` 替换成功。
16. `atomic_write` 返回成功。
17. 两份文件都成功时，`publish_degraded` 向 `run_loop` 返回「已发布」，`export_ok = 0` 保留在文件里。
18. 任一 `atomic_write` 返回 `unavailable` 时，已写成功的文件保留，未写成功的旧文件不覆盖；磁盘满或只读是最常见原因。
19. `publish_degraded` 返回「部分或全部保留」，查看器仍能看到可解析的完整文件。
20. `run_loop` 把阶段、错误码与状态目录写进应用日志；每个失败都记，不受限频影响。
21. `run_loop` 在告警窗口内调 `audit.emit`，投递 `dashboard.export_failed`；窗口外不写，避免每 2 秒一条。
22. 审计日志把记录入队并立即返回；投递失败只影响审计，不影响已发布的降级文件。
23. 后续某一轮 `export` 成功后，`run_loop` 调 `record_success`；输入是该轮 `export` 的返回值。
24. `record_success` 关闭失败窗口，返回 `recovered = true`。
25. `run_loop` 调 `audit.emit` 投递 `dashboard.export_recovered`，给失败窗口收尾。
26. 审计日志入队并立即返回；恢复后的第一轮导出会把 `export_ok` 写回 `1`，并补齐失败期间变化的任务事件。

### 8.4 查看器读取

过程：浏览器与桌面各读一次状态目录；调用方：用户；输入：`index.html`、`state.js`、`state.json`、`events.jsonl`；输出：一屏只读快照。两条路径合在一张图里，用连续步骤区分。

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant B as 浏览器页
    participant H as index.html
    participant J as state.js
    participant D as 桌面窗口
    participant S as state.json
    participant E as events.jsonl

    U->>B: 双击 index.html（file://）
    B->>H: 加载静态页
    H-->>B: DOM 与刷新脚本
    B->>J: 请求 state.js?_=时间戳
    J-->>B: window.__HUB_STATE__ / __HUB_EVENTS__
    B->>B: 渲染四块，按 counters 判陈旧与标红
    U->>D: dashboard --desktop 或 --text
    D->>S: 每 1 秒读 state.json
    S-->>D: Snapshot
    D->>E: 读 events.jsonl 尾部 200 行
    E-->>D: DashboardEvent[]
    D->>D: 渲染；无图形环境退 --text 打印一屏
```

1. 用户用浏览器双击状态目录里的 `index.html`，地址是 `file://`，不经过任何端口。
2. 浏览器加载静态页 `index.html`。
3. `index.html` 返回 DOM 与刷新脚本；脚本每 2 秒换一次 `state.js` 的查询串。
4. 浏览器请求 `state.js?_=<时间戳>`，查询串只用于绕过缓存，不改变文件内容。
5. `state.js` 返回 `window.__HUB_STATE__` 与 `window.__HUB_EVENTS__`；前者是 `Snapshot`，后者是事件尾部 200 条。
6. 浏览器渲染 Agent 卡片、任务看板、进程表与时间线；`counters.export_ok = 0`、`audit_backpressure = 1` 或 `audit_degraded = 1` 时显示红色「导出失败 / 审计背压」，`generated_at` 超过 `counters.stale_after_s` 时显示黄色「数据未更新」。
7. 桌面路径与浏览器互不依赖：用户执行 `alpaca_agent_hub dashboard --desktop`；没有图形环境时用 `--text` 在终端打印一屏。
8. 桌面窗口每 1 秒读一次 `state.json`。
9. `state.json` 返回当前 `Snapshot`；文件由原子写替换，读取不会看到半截 JSON。
10. 桌面窗口再读 `events.jsonl` 的尾部 200 行。
11. `events.jsonl` 返回事件行；桌面窗口跳过无法解析的坏行并显示计数。
12. 桌面窗口渲染四块；`--text` 时把同一份快照打印成一屏，审计背压/降级与导出失败同样标红。

## 9. 处理流程

一次导出从触发到落盘与审计的主流程如下；失败分支都在图里给出出口，不在 8 的时序图里重复。

```mermaid
flowchart TD
    A["触发：手动 export / schedule 唤醒 / 关闭前最后一次"] --> B{"参数、配置与快照格式合法？"}
    B -- 否 --> E1["invalid_argument：不写任何文件"]
    B -- 是 --> C{"hub 正在关闭或导出器已停？"}
    C -- 是 --> E2["unavailable：保留旧文件"]
    C -- 否 --> D["取数：注册表/进程走 snapshot_provider；账本与审计在导出线程读"]
    D --> D1["读账本 tasks / task_events / task_results 与审计 status.json"]
    D1 --> F{"账本读取成功？"}
    F -- 否 --> G["record_failure(assemble)；publish_degraded(last_snapshot)"]
    G --> H{"降级文件写成功？"}
    H -- 是 --> I["state.js / state.json：数据保留，export_ok = 0"]
    H -- 否 --> J["保留旧文件，不覆盖"]
    I --> K["应用日志 + 限频审计 dashboard.export_failed"]
    J --> K
    K --> L["保持脏标记，下一轮重试"]
    F -- 是 --> FA{"审计 status.json 可读？"}
    FA -- 否 --> FB["audit_degraded = 1；记日志，继续"]
    FB --> M
    FA -- 是 --> M["diff_snapshot：Agent/进程变化；append_events 合并账本事件"]
    M --> N["append_events：追加 events.jsonl 并 fsync"]
    N --> O{"追加成功？"}
    O -- 否 --> P["record_failure(events)；保留旧 state 文件"]
    P --> K
    O -- 是 --> Q0["更新 last_snapshot、last_task_event_seq 与事件尾部"]
    Q0 --> Q["serialize：state.js（含事件尾部）与 state.json"]
    Q --> QS{"序列化成功？"}
    QS -- 否 --> QT["record_failure(serialize)；保留旧文件"]
    QT --> K
    QS -- 是 --> R["atomic_write：state.js → state.json，各重试 1 次"]
    R --> S{"全部成功？"}
    S -- 否 --> T["record_failure(write)；保留旧文件，保持脏标记"]
    T --> K
    S -- 是 --> U["本次导出成功；export_ok 在序列化前已置 1"]
    U --> V{"此前有失败窗口？"}
    V -- 是 --> W["写审计 dashboard.export_recovered"]
    V -- 否 --> X["返回状态目录路径"]
    W --> X
```

说明：

- **手动导出**不经过 `snapshot_provider`，`D` 节点的输入是调用方传进来的 `Snapshot`；取数失败的责任在调用方，`export` 只处理格式与写盘失败。
- **`schedule` 导出**的注册表/进程管理取数在事件循环上完成，账本与审计在导出线程读；账本失败进入 `G`，审计失败走 `FB`；单个进程 `status` 失败只跳过该行，不进入 `G`。
- **事件追加失败**不写状态文件：宁可时间线落后，也不让 `state.js` 里的 `__HUB_EVENTS__` 指向尚未落盘的事件。
- **`state.js` 与 `state.json` 任一失败**都保留旧文件并保持脏标记，下一轮重写；不会只写一个文件就宣布成功。
- **降级发布**只在取数失败时发生；写盘失败时磁盘可能已不可用，再写降级文件只会扩大故障面，所以直接保留旧文件。
- **审计 `status.json` 读不到不触发导出失败**：只把 `audit_degraded` 置 `1` 并记日志，状态文件照常写；这样审计故障不会连带把看板数据停更。

## 10. 审计

导出不为每次成功写审计，也不为每次周期写；只在**失败窗口**与**恢复**时各写一条，避免每 2 秒一条把审计撑大。失败窗口与限频由 4.7 的 `ExportHealth` 维护。

审计的背压与降级不是本模块写的审计记录：它来自审计发布的 `state/audit/status.json`，只映射成 `counters` 的三个健康位，不写 `AuditRecord`、不改审计文件，也不把队列深度、`spool` 等内部细节带进看板。

| 字段 | `dashboard.export_failed` | `dashboard.export_recovered` |
| --- | --- | --- |
| `layer` | `hub` | `hub` |
| `kind` | `dashboard.export_failed` | `dashboard.export_recovered` |
| `actor` | `meta.actor`（没有时为 `hub`） | 同左 |
| `target` | `dashboard` | `dashboard` |
| `task_id` | `None` | `None` |
| `trace_id` | `meta.trace_id` 或本轮 `dash-<uuid>` | 同左 |
| `direction` | `internal` | `internal` |
| `method` | `export` / `schedule` | `export` / `schedule` |
| `args` | `{phase, state_dir, error_code, files, degraded}` | `{state_dir, failed_seconds, files}` |
| `result` | `error:<code>` | `ok` |
| `duration_ms` | 失败阶段耗时 | 恢复时本次导出耗时 |

规则：

- **成功不写**：普通导出成功不写审计；它的结果是文件本身，查看器与测试都能验证，重复记录只会稀释审计。
- **失败限频**：同类失败首次写一条，之后每 `error_audit_interval_s = 60` 秒最多一条；每个失败仍写应用日志，日志不替代审计，审计也不替代日志。
- **恢复写一条**：只有此前确实进入失败窗口才写 `dashboard.export_recovered`，把窗口收尾；没有失败不写。
- **不含正文**：`args` 不出现任务目标、验收标准、命令正文、事件 `summary`；只记阶段、目录、错误码与文件数。`state_dir` 写绝对路径，便于排障，但目录里已有 `0600` 保护。
- **投递失败不改变结果**：`emit` 入队即返回；审计投递失败只记应用日志，不回滚已写文件，也不让 `export` 失败。
- **不记每次周期**：跳过的周期、无变更的周期、查看器读取都不写审计；查看器的读取不经过本模块，也不产生审计。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 组装 | 六态各查一次时按 `queued` / `running` / `blocked` / `done` / `failed` / `cancelled` 顺序输出；同态按 `updated_at` 降序、`task_id` 降序；`offline` Agent 保留 |
| 组装失败 | 注册表 `page` 抛错或账本只读连接打不开时发布降级快照，`export_ok = 0`；单个进程 `status` 失败只跳过该行，其他行照常 |
| 账本只读 | `mode=ro` 打不开、`tasks` / `task_events` / `task_results` 缺列时返回 `unavailable`；连接不占账本 `read_pool`、不产生写事务；`task_events` 按 `seq > last_task_event_seq` 增量，首轮最多 200 条 |
| 审计健康 | `status.json` 为 `ok` / `degraded` / `backpressure` / 缺失四种情形分别得到 `audit_degraded`、`audit_backpressure` 与 `audit_last_ok_at`；缺失时只降级计数，不中断导出 |
| 裁剪 | 501 条任务时只导出 500 条；`running` 优先保留；终态每态最多 100 条；`tasks_truncated = 1`；被截断的任务仍能通过 CLI `task.list` 或只读查询查到 |
| 时间 | 非 UTC、无 `Z`、毫秒缺失、`generated_at` 倒退都被拒；时钟回拨时组装把时间钳到上次 + 1 毫秒 |
| 格式 | `state.json` 可被 JSON 解析，末尾恰好一个 `\n`；`state.js` 两个全局可被 JS 解析；中文不被转义；U+2028 / U+2029 被转义 |
| 事件 | 首轮写 `dashboard.start` 并最多回放最近 200 条 `task_events`，更早不补；同一快照重复导出不产生重复事件；重启后 `seq` 从文件尾部续号；滚动后行仍完整 |
| 原子写 | 在 `rename` 前杀进程，旧文件仍可解析；临时文件在启动时被清理；`state.json` 写入失败时 `state.js` 不会单独宣布成功 |
| 权限 | 目录 `0700`、文件 `0600`；已有目录权限更宽时只告警不擅自改；Umask 不影响显式模式 |
| 调度 | 首轮立即导出；无变更周期不写文件；`mark_dirty` 后 250 毫秒内合并并导出；导出中的新脏标记不丢；60 秒兜底导出 |
| 失败 | 取数失败发布降级且 `export_ok = 0`；写盘失败保留旧文件；失败审计首条后 60 秒内不再写；恢复写一条 recovered |
| 零端口 | 导出与查看器路径不创建任何 socket；测试期间没有 `listen`；浏览器只走 `file://` |
| 查看器契约 | 浏览器能从 `state.js` 拿到 `__HUB_STATE__` 与 `__HUB_EVENTS__`；桌面能读 `state.json`；`export_ok = 0`、`audit_backpressure = 1` 或 `audit_degraded = 1` 触发红色，`generated_at` 陈旧触发黄色 |
| 并发 | 手动 `export` 与 `schedule` 同时触发时写锁串行，不产生交叉写；`close` 与正在进行的导出不互相阻塞超过超时 |
| 关闭 | `close` 后线程退出；最后一次导出把当前快照再写一次，确认四个文件完整；关闭后 `export` 返回 `unavailable` |
| 依赖 | 目录不可写、磁盘满、只读文件系统返回 `unavailable`，不抛裸异常；不 import `acp` / `mcp_server` / `hub` 具体实现，只用标准库 `sqlite3` 开 `mode=ro` 连接 |

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 的部件或链路 | 本文对应 |
| --- | --- |
| 看板导出：取注册表快照与账本事件，原子写三个文件 | 1、5.4、7.1、8.1 |
| 账本读取：只读连接读 `tasks` / `task_results` / `task_events`，不占 `read_pool` | 2、5.1、5.4、4.11、12.4 |
| 审计背压/降级：队列满或写盘失败时看板标红 | 1、4.12、4.9、5.4、8.4 |
| 浏览器页：`<script src="state.js?_=时间戳">`、`file://` 加载 | 2、5.2、8.4 |
| 桌面窗口：读 `state.json`、每 1 秒重读、`--text` 退回 | 2、5.2、8.4 |
| 导出的四个文件 | 5.1–5.3、7.1 |
| 零端口、原子写、默认不落仓库、只读 | 1、5.1、5.3、6 |
| 四块内容与数据来源 | 5.4（Agent 卡片、任务看板、进程表）、4.6 与 5.3（时间线）、8.4（渲染） |
| 约束：默认每 2 秒、状态变更立即补写 | 5.6、8.2 |
| 推迟项：暂停、重派、重启与审计检索页 | 1、13.2 |

### 12.2 与 top_design.md 及上游约定的对应

| 上游接口 / 约定 | 本文 | 说明 |
| --- | --- | --- |
| `export(snapshot, meta) -> str` | 7.1 | 与 6.9 一致（可选 `meta`）；返回绝对状态目录路径；失败按 5.8 映射 |
| `schedule(interval_s=2) -> None` | 7.2 | 与 6.9 一致；内部 `mark_dirty` / `close` 也已在 6.9；`interval_s` 限 1..60；幂等 |
| `Snapshot`（5.29） | 4.9、5.4 | 字段不重复定义；`counters` 的保留键已写进 5.29，4.9 只解释含义 |
| `ProcessInfo`（5.28） | 5.4 | `command` 超过 512 B 截断；`workdir` / `stdio_held` 原样展示；不补环境变量 |
| 账本只读连接（`task_ledger` 5.1） | 5.4、4.11 | 不走 `top_design` 6.4 的 `page`；按账本 5.2 的列直接读，schema 变更由本模块同步 |
| 审计 `status.json`（`audit_log` 4.12） | 4.12、4.9 | 只读 `mode` / `backpressure` / `generated_at` / `last_ok_at`，不读卷与 `spool` |
| 12「`Snapshot` 的裁剪策略」 | 5.5、13.1 | 关闭该未决项：500 条上限与状态优先级 |

### 12.3 函数覆盖表

| 函数 / 元素 | 出现的图或流程 |
| --- | --- |
| `export` | 8.1、9 |
| `schedule` | 8.2、9 |
| `run_loop` | 8.2、8.3、9 |
| `mark_dirty` | 8.2、9 |
| `assemble_snapshot` | 8.2、9 |
| `trim_tasks` | 8.2、9 |
| `build_counters` | 8.2、9 |
| `validate_snapshot` | 8.1、9 |
| `diff_snapshot` | 8.1、9 |
| `append_events` | 8.1、9 |
| `read_ledger` | 8.1、8.2、9 |
| `read_audit_status` | 8.2、9 |
| `serialize` | 8.1、8.3、9 |
| `atomic_write` | 8.1、8.3、9 |
| `publish_degraded` | 8.3、9 |
| `record_failure` / `record_success` | 8.3、9 |
| `close` | 8.2、5.6、5.9 |
| 查看器读取 | 8.4 |
| 审计日志 | 8.3、10 |

接口共 2 个（7.1、7.2），时序图共 4 张（8.1–8.4）；8.3 是 `schedule` 的失败路径、8.4 是查看器的消费路径，都不对应新接口。自检时按「7 的接口小节 2 个」与「8 的时序小节 4 个」分别核对，覆盖表按函数/元素列，不按接口列。

### 12.4 与上游文档的差异

以下是本文与上游文档的差异；已同步的标「已同步」，仍需上游 MR 跟进的标「待同步」。

- **已同步：看板读账本的方式（与 `task_ledger` 5.1 对齐）**：5.1 已允许看板自己开 `mode=ro` 的只读连接读同一个库；本文按此执行，不占账本 `read_pool`、不经过 `page`，直接按 5.2 的列读 `tasks` / `task_results` / `task_events`，5.1 不需要再补句。代价是账本 schema 改列或改枚举时本模块必须同步改 5.4 的查询。
- **已同步：时间线覆盖状态与进度**：本文从 `task_events` 取状态事件，从 `progress_events` 取进度事件；两者按全局 `seq` 合并排序，首轮各取最近 200 条、合并后取尾部 200 条。进度事件以 `task.progress` 入线，摘要取 `ProgressEvent.summary`；`task.state` 仍取 `cause`/结果摘要。账本 5.1 已允许看板只读连接读 `progress_events`。
- **已同步：`Snapshot.counters` 的契约键**：top_design 5.29 已把 `tasks_truncated`、`export_ok`、`export_failed_at`、`export_last_ok_at`、`stale_after_s`、`audit_backpressure`、`audit_degraded`、`audit_last_ok_at` 写进跨组件契约；本文 4.9 解释这些键与其余计数键（`schema_version`、`agents_*`、`tasks_*`、`processes_*`、`events_tail`）的含义，不再建议加 `truncated` / `export_status` 之类的正式字段。
- **已同步：`AuditStatus.last_ok_at`**：`audit_log` 4.12 已补 `last_ok_at`（`mode = ok` 时为本次 `generated_at`，否则为 `null`）。本文 4.12 / 5.4 直接读它并转 epoch 秒，不再用 `generated_at` 推断，也不需要在消费方保留上次 ok。
- **已同步：`state.js` 的第二个全局**：structure 的文件说明已改成「快照 + 事件尾部」，与本文一致：`state.js` 同时定义 `window.__HUB_STATE__` 与 `window.__HUB_EVENTS__`，不再是「同内容」单全局。
- **已同步：`index.html` 的复制职责**：structure 已补「导出负责首次复制」；本文按缺失时复制、存在时不覆盖、包内资源缺失只告警执行。
- **已同步：权限的表述**：structure 看板节已改成「目录 `0700`、文件 `0600`」，与本文 5.1 / 5.3 一致。
- **已同步：`.gitignore`**：`.gitignore` 已加 `state/`，默认目录 `state/dashboard` 与审计的 `state/audit/` 都在忽略范围内，`git status` 不会再看到未跟踪的运行期文件。
- **已同步：`export` 的 `meta` 与内部通知入口**：top_design 6.9 已列 `export(snapshot, meta)`、`mark_dirty(source)` 与 `close()`；本文 7.1 / 7.2 与之一致，`mark_dirty` / `close` 仍只是内部入口，不写成 MCP 工具。
- **已同步：`schedule` 的参数范围**：top_design 9 已补 `dashboard.schedule.interval_s` 的 1..60 配额；本文 7.2 与之一致。
- **已同步：进程管理批量查询**：top_design 6.6 与进程管理 7.6 已补 `list_status() -> tuple[ProcessInfo, ...]`；本文 5.4 改为一次取全量进程表，不再逐个 `status`。
- **已同步：`ProcessInfo` 的 `workdir` 与 `stdio_held`**：top_design 5.28 已补这两列；本文 5.4 的进程表直接用它们展示工作目录与 stdio 是否在握，不由导出拼接路径或推断句柄状态。
- **保留的取舍：序列化的落点**：top_design 12 问「每个数据类的序列化放在哪一层」。本文把序列化放在 `gui` 内部（5.2），不放进 `domain/serde.py`；理由是只有看板需要这套紧凑 JSON / JS 包裹，`domain` 保持纯数据。这是本文的设计结论，不要求上游改接口。
- **旧代码**：仓库里没有 `src/agent_hub/gui/` 目录，也没有 `index.html` 资源；`src/agent_hub/observability.py` 只提供日志。实现时需新建 `gui/` 包与静态页，并按本文重写，不沿用任何旧导出原型。`spec.md` 的房间、待办与 `waiting_reply` 状态模型已被 `structure.md` 的 `peer.*` 与六态状态机取代，本文只对齐后者。

## 13. 未决问题

### 13.1 已决策

- **快照组装来源与顺序（2026-12-13）**：Agent 取注册表 `page`，任务用自开的 `mode=ro` 连接直接读 `tasks` / `task_results` / `task_events`，进程取进程管理 `status`；输出按 `agent_id`、六态固定顺序、`updated_at` / `task_id` 排序。理由：三处事实各有权威，账本读取按 `task_ledger` 5.1 的既定口径不经过 `page`、不占 `read_pool`；固定排序让查看器与测试可对比。代价是每轮一次注册表调用、三表查询与 N 次进程查询，Agent 多时调用次数线性增长；账本 schema 变化必须同步改查询。
- **任务裁剪（2026-12-13）**：超过 500 条时按 `running` → `blocked` → `queued` → `done` → `failed` → `cancelled` 的优先级填，活跃态每态最多 200 条、终态每态最多 100 条，总数封顶 500；丢弃时置 `tasks_truncated = 1`。理由：看板首先要在飞与待决策任务，终态只要最近若干；全量导出会让文件与浏览器渲染随运行时间无限增长。代价是老终态不上板，需要全量盘点时用 `task.list`；每态计数是「导出内计数」，不是全库计数。
- **事件尾部与滚动（2026-12-13）**：`state.js` 只内嵌尾部 200 条；`events.jsonl` 追加写，超过 8 MiB 时滚动保留 2000 行。理由：浏览器只展示一屏时间线，200 条足够；文件必须有界，否则长期运行会撑爆状态目录。代价是滚动会丢掉更早的看板事件，完整历史只在审计日志与账本里。
- **文件格式（2026-12-13）**：`state.json` 紧凑 JSON + 末尾换行；`state.js` 两个全局（`__HUB_STATE__`、`__HUB_EVENTS__`）；`events.jsonl` 一行一事件；UTF-8、`ensure_ascii = False`、键顺序固定。理由：查看器零构建、零依赖，JSON 与 JS 都能直接解析；末尾换行让 `diff` 与 `tail` 行为稳定。`state.js` 的两个全局已在 structure 与 top_design 同步，见 12.4。
- **原子写（2026-12-13）**：同目录临时文件 → `fsync` 文件 → `rename` → `fsync` 目录；文件 `0600`、目录 `0700`；失败重试 1 次，仍失败保留旧文件。理由：读者永远看到完整文件，崩溃最多丢一个临时文件。代价是每个文件多一次 `fsync`，2 秒一次的快照在慢盘上可能略增延迟；目录 `fsync` 在不支持的平台上只记一次告警。
- **调度与脏标记（2026-12-13）**：后台线程每 2 秒检查，`mark_dirty` 立即唤醒，250 毫秒合并窗口，无变更跳过写盘，60 秒兜底强制导出一次；注册表/进程管理取数经 `snapshot_provider` 回事件循环，账本与审计在后台线程读，写盘也在后台线程。理由：立即补写让看板接近实时，跳过写盘避免空转，线程与事件循环分工避免阻塞工具面。代价是实现比「每 2 秒无条件写」复杂，且 60 秒兜底会产生少量冗余写。
- **审计健康只读摘要（2026-12-13）**：只读 `state/audit/status.json` 的 `mode` / `backpressure` / `generated_at` / `last_ok_at`，映射成 `audit_degraded` / `audit_backpressure` / `audit_last_ok_at` 三个计数；不读审计卷、`spool/`、链，也不写审计。`audit_last_ok_at` 直接取审计发布的 `last_ok_at`（`mode = ok` 时为本次 `generated_at`，否则为 `null` 并记 0），不再由消费方推断。理由：structure 要求背压或写盘失败时看板标红，`status.json` 就是审计对外发布的摘要；把内部字段搬进看板会让两边耦合。代价是审计故障时 `last_ok_at` 为 `null`，看板只能显示「未知」。
- **零端口与查看器消费（2026-12-13）**：导出不建任何 socket；浏览器用 `file://` + `state.js?_=时间戳`，桌面每秒读 `state.json`，无图形环境退 `--text`。查看器是消费方，本文只约定文件格式、`export_ok` / `audit_backpressure` / `audit_degraded` 与 `generated_at` 的语义，不设计其内部。理由：公共跳板机不能假设有端口；文件是唯一跨进程界面。代价是浏览器拿不到 HTTP 推送，刷新粒度由 2 秒轮询决定。
- **状态目录（2026-12-13）**：默认 `state/dashboard`，相对 hub 工作目录，与账本 `state/hub.db`、审计 `state/audit/` 共用 `state/` 根；目录 `0700`、文件 `0600`；启动清理过期临时文件；`.gitignore` 已忽略 `state/`。理由：默认路径与 structure 一致，权限与敏感内容匹配；不写仓库跟踪文件。代价是默认仍物理位于工作目录内，需要 `.gitignore` 兜底，否则会被 `git status` 看到。
- **失败语义（2026-12-13）**：取数失败发布降级快照（数据保留、`export_ok = 0`），写盘失败保留旧文件；失败不改变业务状态、不崩 hub；降级发布每 10 秒最多一次，失败日志每次都写。理由：查看器需要知道「数据是旧的还是导出坏了」，降级状态位能表达；写失败时磁盘可能已不可用，再写只会扩大故障。代价是取数失败时 `state.js` 会被重写为降级版，虽然数据相同但多一次写盘。
- **只读边界（2026-12-13）**：看板不发指令；暂停、重派、重启与审计检索都推迟。理由与 structure 的「推迟项」一致：先让读视图稳定，再讨论控制面；控制面会引入权限、确认与审计的新链路，不能顺带做。代价是看板只能看不能操作。
- **审计口径（2026-12-13）**：成功与跳过都不写；失败首次与每 60 秒一条 `dashboard.export_failed`，恢复时一条 `dashboard.export_recovered`；`args` 不含正文。理由：每 2 秒一条会把审计撑大且没有信息增量；失败与恢复成对出现才可追溯。代价是连续失败期间审计只保留窗口首条，详细排障要看应用日志。
- **`counters` 保留键（2026-12-13）**：`tasks_truncated`、`export_ok`、`export_failed_at`、`export_last_ok_at`、`stale_after_s`、`audit_backpressure`、`audit_degraded`、`audit_last_ok_at` 已在 top_design 5.29 正式化，不再给 `Snapshot` 加 `truncated` / `export_status` / `audit_status` 字段。理由：保留键已经能表达查看器需要的状态，另加字段会让同一信息出现两套写法，还要改 `Snapshot` 的 wire 形态；代价是查看器必须按 4.9 的键名读。
- **`index.html` 复制（2026-12-13）**：缺失时从包内复制，已存在时不覆盖，包内缺失只告警。理由：静态页是随仓库分发的资源，用户可能自定义；导出不应抹掉用户改动。代价是升级后旧页可能不认识新字段，需要查看器忽略未知字段或用户手动替换。
- **`schedule` 幂等与范围（2026-12-13）**：重复调用只更新周期，不新建线程；`interval_s` 限 1..60，越界 `invalid_argument`。理由：装配层可能在测试或重启路径重复调用，幂等让调用方不必判断；上下限防止 0 秒忙等与超长周期让看板失真。

### 13.2 仍未决

- **进度事件的保留与量**：本期时间线已读 `progress_events`，但它仍是按任务写入的进度摘要，不保证全量；如果任务多、进度密，200 条时间线可能被进度淹没。是否给看板单独配额或按任务折叠，留待实际使用后调。
- **查看器的陈旧判定**：无变更时 `generated_at` 本来就不更新，黄色「数据未更新」可能被误读为导出停滞。要不要单独写一个心跳文件，或让 `events.jsonl` 的空周期写心跳行？当前不加文件，靠 `export_ok` 与 `generated_at` 组合解释。
- **事件滚动阈值**：8 MiB / 2000 行是估值，取决于任务变更频率。要不要改成按天数（如保留 7 天）而不是按大小？按大小实现简单，按天数更符合人的预期；当前倾向前者。
- **多 hub / 多状态目录**：同一台机器跑两个 hub 时，各自 `state/dashboard` 会互相覆盖。要不要在目录名里带 hub 实例标识？当前假设一个工作目录一个 hub。
- **降级快照的重写频率**：每 10 秒重写一次降级 `state.js` / `state.json`，在长时间故障时会持续写盘。是否改成只在状态位变化时写一次，其余周期只写日志？当前保留 10 秒，让查看器的 `export_failed_at` 能更新。
- **已同步：`ProcessInfo.command` 的脱敏**：`ProcessInfo.command` 由进程管理在生成 `command_display` 时就已打码（见进程管理 5.4 / 7.1），看板只按 512 B 截断并展示，不重复打码、也不回退到原始 argv；目录 `0600` 是第二道保护，不是唯一保护。
- **浏览器页的 `state.js` 内嵌事件**：`__HUB_EVENTS__` 让 `state.js` 变大（200 条事件），是否改成单独的 `events.js`？当前合在一个文件，减少一次请求；事件变大后再拆。

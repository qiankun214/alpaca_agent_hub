# design spec：任务账本

> 组件级设计：把 [top_design.md](../top_design.md) 第 6.4 节的任务接口细化到「表怎么建、事务怎么划、一次写入改哪些行、错了返回哪种错误」，并补齐 top design 未列出的同侪消息、外部事件与进度落库接口。
> 上游依赖：数据类型见 [top_design.md](../top_design.md) 第 3–5 节；部件职责见 [structure.md](../structure.md)；调用方与参数校验见 [design/mcp_tool_surface.md](mcp_tool_surface.md)。
> 本文只写存储契约与行为边界，不含 SQL 语句与 Python 实现。

## 1. 职责与边界

任务账本（下称「账本」）是 hub 的状态落点：把 hub 内存在跑的任务、同侪消息、外部事件与执行进度写进一个 SQLite（嵌入式关系数据库）文件，重启后按库恢复，供调度器、MCP 工具面与看板读取。

负责：

- **任务**：建任务、校验并记录状态迁移、落任务结果、按任务号或过滤条件查询；
- **结果读取**：为调度器与 `task.wait` 提供只读的 `result(task_id)`，取某任务已交的结果摘要与证据；
- **同侪消息**：把 `peer.send` 的消息放进收件箱，按收件人与游标取未读并标记已读，闭环 `peer.reply`；
- **外部事件**：把事件入口归一化后的事件编号入库，按类型、任务与游标供 `event.*` 读取；
- **进度**：把 ACP 客户端归一化的 `session/update` 追加成进度行，供 lead 增量查看；
- **恢复与维护**：启动时列出未完成任务、按保留期清理旁路数据；灾备由 SQLite 在线备份负责，不做审计重放；
- **序号**：为所有追加型记录分配一个全局递增的 `seq`，供 `since_seq` 游标续取。

不负责：

- **不决定状态往哪走**：`transition` 只校验调用方给的 `to` 是否在允许的迁移表里，不根据业务推断下一状态，也不自动完成、自动改派；
- **不派活、不选人、不占用 Agent**：派给谁由 lead 决定，占用由注册表记录；账本只守「一个 Agent 同时最多一个 `running` 或 `blocked` 任务」这条数据约束；
- **不唤醒长轮询**：写入提交后只返回新 `seq`，唤醒挂起项是 MCP 工具面的职责（由它的挂起表与 `on_event` 回调完成）；
- **不写业务审计**：账本只在任务状态迁移成功后投递一条摘要给审计日志；工具调用、权限决策、消息投递的审计由各生产者自己写，避免同一次动作出现两套互相矛盾的记录；
- **不裁决权限**：不判断谁能调哪个工具、谁能读谁的收件箱；只对少数数据约束做防御性校验（见「身份与权限」）；
- **不做幂等去重**：`client_request_id` 去重表归 MCP 工具面（内存、默认 24 小时、TTL 可配置）；账本只保证自身写入在重复键上不产生重复行（见 7.3、7.9、7.11）；
- **不在内存里维护权威状态**：任务状态以库为准，账本不缓存任务对象；重启后只靠库与审计恢复；
- **不提供网络接口**：账本不是独立服务，只在 hub 进程内被调用。

关于「只存现在是什么状态」：账本确实保留 `task_events`、`progress_events`、`peer_messages` 与 `external_events` 这些追加行，但它们是**推进当前状态、投递与游标续取所必需的最小数据**，不是审计。账本不做哈希链、不保证不可删改、也不承担完整留痕；完整发生过什么由审计日志负责。保留期清理也只动这些旁路行，不动 `tasks` / `task_events` / `task_results`。

### 1.1 P0 部分：核心闭环

分级口径见 [p0_p1.md](p0_p1.md)：P0 是正常运行时完成「lead 派活 → worker 执行 → 交结果 → lead 汇总」闭环所必需的功能，并包含看板与审计；P1 是只在异常恢复、运维、升级或可选形态下才用到的功能。P0 不得依赖任何 P1 能力。

| 能力 / 机制 | 对应章节或接口 | P0 说明 |
| --- | --- | --- |
| `create_task`：建任务入队 | 7.1、8.1 | 校验 `TaskSpec` 的配额、时间与 `refs` 后写 `tasks` 与首条 `task_events(NULL → queued)`，`state = queued`、`assignee = NULL`、`attempts = 0`；`deadline` 不晚于创建时间返回 `invalid_argument`；不幂等，重复调用会建出两个任务，去重归 MCP 工具面。 |
| `transition`：状态迁移 | 7.2、8.2、5.7 | 只按 5.7 迁移表校验 `current → to`，不推断业务、不调调度器与 ACP：终态无出边（C1），`running` / `blocked` 的占用由 `ux_tasks_active_assignee` 兜住（C2），进入 `running` 时 `attempts` 加一，`to = done` 一律拒绝；`queued → queued` 只记派发失败原因，不改状态与 `attempts`。 |
| `attach_result` / `result`：结果落库与读取 | 7.3、7.17、8.3、8.13 | 结果行、`tasks.state = done` 与 `task_events(running → done)` 在同一写事务里写；`meta.actor` 必须等于当前 `assignee`，同一结果哈希重复交结果走幂等返回、不同哈希返回 `conflict`；`result` 只开读事务，不写审计、不改状态、不读事件与进度，不存在或未交结果都返回 `None`。 |
| `task` / `events` / `page`：任务查询 | 7.4、7.5、7.6、4.6、8.4、8.5 | 只读快照；`events` 每批最多 200 条、按 `seq` 升序，任务不存在返回空元组；`page` 按 `updated_at DESC, task_id DESC` 排序并返回不透明 `next_cursor`，`worker` 过滤对排队任务再匹配 `tasks.worker`，翻页不是快照。 |
| 进度：`append_progress` / `flush_progress` / `progress` | 7.7、7.8、4.8、4.9、8.6 | 有界缓冲（1000 条或 200 ms）承接 `session/update`，`Ack` 只表示已受理；`flush_progress` 在写事务里批量取号并一次提交，缓冲满时同步刷写形成背压；`progress` 在同一读事务里取增量与 `task_state`，`next_seq` 取本批最大 `seq` 与 `since_seq` 的较大者，空批不前进。 |
| 同侪消息：`append_message` / `inbox` / `reply` | 7.9、7.10、7.11、4.4、8.7–8.9 | 消息入箱取号并返回 `Seq`，供 MCP 工具面唤醒等待者；`inbox` 取未读与写 `read_at` 同事务，`remaining` 按同一过滤条件算；`reply` 写回复行并回填原消息的 `replied_at` / `reply_seq` / `reply_hash`；`message_id` 与 `(message_id, body)` 按键幂等；终态任务只放行 `hub → lead` 的 `inform` 系统通知。 |
| 外部事件：`append_event` / `event_page` | 7.12、7.13、8.10、8.11 | 按规范 JSON 算 `payload_hash`，超 16 KiB 只留哈希、原文由事件入口另存；`event_id = evt-{seq}`；`occurred_at` 与 `received_at` 都原样落库；只有不带 `types` / `task_id` / `source` 的 `event.inbox` 推进 `agent_event_cursors`，带过滤查询只按 `since_seq` 返回。 |
| `unread`：未读计数 | 7.14、4.5、8.12 | 一个读事务里算 `recipient` 的未读行数与全局事件游标之后的条数，没有游标视为 0；只读计数、不搬消息体，由 MCP 工具面在每次返回前填 `unread_peer` / `unread_event`。 |
| 序号：`next_seq` 与 `seq_counter` | 5.4、5.2 | 所有追加行只在写事务内取号，计数器随事务提交或回滚，回滚不消耗、提交后不复用、清理也不回收；调用方不得自带序号，空批与游标规则保证不漏行。 |
| 表与索引 | 5.2、5.3 | P0 建齐 8 张表与 P0 查询用到的 10 条索引：`ux_tasks_active_assignee` 守 C2，`ix_tasks_*` 服务分页与未完成过滤，`ix_task_events_task_seq`、`ix_peer_recipient_unread`、`ix_peer_task_seq`、`ix_external_task_seq`、`ix_external_type_seq`、`ix_progress_task_seq` 服务游标与未读读取。 |
| 事务与锁 | 5.1、5.4、4.2、4.3 | 单写连接由进程内互斥锁串行，一次写接口一个 `BEGIN IMMEDIATE` 事务，失败整体 `ROLLBACK`；只读连接池最多 `read_pool_size` 条，读不阻塞写；WAL + `synchronous=FULL` + `foreign_keys=ON`，`busy_timeout` 到点返回 `unavailable`，写事务里不等待外部事件。 |
| 时间、序列化、配额与 limit 夹取 | 5.5 | 时间只收 ISO 8601 UTC 毫秒；JSON 用键排序、无多余空格、`ensure_ascii=False` 的规范形式，哈希基于同一形式；配额按 UTF-8 字节在写入前校验，超限返回 `invalid_argument` 不静默截断；`page` / `progress` / `inbox` / `event_page` 的 `limit` 夹到 1..200，`events` 单次最多 200 条。 |
| 错误映射 | 5.6 | 只用 `invalid_argument` / `not_found` / `conflict` / `denied` / `unavailable` / `internal`，账本没有 `timeout`；`unavailable` 覆盖拿不到写锁、IO 失败、库损坏与 `user_version` 不认。 |
| 身份与数据约束 | 6 | `attach_result` 的 actor 必须等于 `assignee`，`inbox` 的 `recipient` 与 `reply` 的回复者按 6 校验；不认证、不授权、不监听端口；状态目录 `0700`、库文件 `0600`，值全部参数绑定，日志只记号与行数、不含正文。 |
| 打开、关闭与库校验 | 5.1、9.2 | 打开时建目录与文件、跑 `quick_check`、读 `user_version`、建表与索引；只接受当前版本，版本不认或库损坏都返回 `unavailable` 拒绝启动，不自动删库重建；关闭前先 `flush_progress()` 再关连接。 |
| 崩溃恢复与状态权威 | 5.4、5.7、13.1 | 崩溃后由 SQLite 按 WAL 自动回滚未提交事务，打开时不改业务状态、不自动修复；任务状态以库为准、不在内存缓存；P0 不删 `tasks` / `task_events` / `task_results`，与 13.1 的保留策略一致。 |
| 写流程与游标规则 | 9.1、9.4 | 写接口统一走「校验 → `BEGIN IMMEDIATE` → 校验行与状态 → 取号 → 写表 → `COMMIT`」；游标取本批最大 `seq`、空批不前进；`inbox` 与不带过滤的 `event.inbox` 是 at-most-once，带过滤查询不写游标、可重复读。 |
| 审计 | 10、8.1–8.3 | 只在 `COMMIT` 成功后投递 `ledger.create` / `ledger.transition` / `ledger.complete` 三类 `layer = hub` 记录；入队即返回，失败不回滚业务、不重试；读接口不写审计，失败也不写。 |
| 看板旁路读 | 2、5.1 | 看板用 `mode=ro` 只读连接直接读 `tasks` / `task_results` / `task_events` / `progress_events`，不经过账本接口、不参与事务；schema 变更时看板导出要同步改，这是 P0 保留的已知耦合。 |

只实现 P0 时本模块的形态：建任务、状态迁移、交结果与读结果、进度、同侪消息、外部事件、未读与查询全部可用，调度器、MCP 工具面、ACP 客户端、事件入口与看板都能按第 2 节的调用方向工作。不提供 `unfinished`、`maintain`、备份恢复与 schema 迁移：打开只接受当前 `user_version` 的库，不做保留期清理，进度、已读消息与外部事件只增不减。重启后旧任务行原样保留，调度器不重建、不 reconcile，`running` / `blocked` 行上的 `assignee` 仍被 C2 占用，同名 Agent 不再可派，需要 lead 调 `task.cancel`（P0 工具）或运维显式 `transition` 收敛后才能复用。库损坏时只返回 `unavailable`，P0 内没有备份可恢复；关闭前只保证 `flush_progress()` 把已受理的进度落盘，进程崩溃仍会丢最后一批。看板仍可直接只读库，但库结构变化时要同步改看板导出，这是 P0 保留的已知耦合。

P0 跨模块依赖：`audit_log.emit(AuditRecord)`——任务状态迁移提交后单向投递，入队即返回、失败不回滚业务（见 10）。除此之外只有状态目录与 SQLite 文件的文件系统依赖，不是模块接口；账本不 import `acp`、`mcp_server`、注册表或调度器（见 2）。其余交互都是别的部件调到账本：调度器、MCP 工具面、ACP 客户端、事件入口与 CLI 的调用方向见 2，账本不反向调用它们。

P0 为 P1 预留的边界：`unfinished()` 的只读签名与「不自动改状态」语义已定，P1 的调度器 reconcile 直接接；`maintain` 的签名、`MaintenanceReport`（见 4.7）与 `LedgerConfig` 的三个保留 / 校验字段（见 4.1）已定义，P1 填实现即可、不改调用方；`user_version` 与打开流程里的「按需迁移」槽位（见 5.1、5.9）已占位，P1 只在版本低于当前时填迁移函数；`state/backup/` 路径、`VACUUM INTO` 约定（见 5.8）与 `flush_progress()` 的公共入口已存在，P1 的备份与迁移前刷写直接复用；错误码 `unavailable` 已覆盖「库损坏 / 版本不认」，P1 不新增码。

### 1.2 P1 部分：非核心功能

| 能力 / 机制 | 对应章节或接口 | 延后理由与 P0 降级 |
| --- | --- | --- |
| `unfinished`：重启时列出未完成任务 | 7.15、9.2、2 | 只在调度器重启时用，正常闭环不经过；P0 不提供，重启后旧任务行原样保留、调度器不 reconcile。降级：`running` / `blocked` 行上的占用继续按 C2 生效，同名 Agent 不可再派，只能由 lead 调 `task.cancel` 或运维显式 `transition` 释放；P0 只保证新任务能正常跑完，P1 才保证重启后把残留任务重派、置 `failed` 或置 `cancelled`。 |
| `maintain`：保留期清理与库检查 | 7.16、9.3、4.1、4.7、13.1 | 只在运维时用，正常闭环不调用；P0 不清理，`progress_events`、已读 `peer_messages`、`external_events` 只增不减，容量靠监控；`progress_retention_days`、`retention_days`、`full_check_on_open` 与 `MaintenanceReport` 在 P0 只占位不生效。`tasks` / `task_events` / `task_results` 本来就不删（见 13.1），P0 与 P1 一致；CLI 的维护入口随之延后，P0 的 CLI 只能查询。 |
| 保留期专用索引 | 5.3 | `ix_peer_read_at`、`ix_external_occurred`、`ix_progress_at` 只服务清理的删除条件与扫描，P0 的查询用不到；P0 先不建，P1 落地清理时按 5.1 的建索引步骤用 `CREATE INDEX IF NOT EXISTS` 补上，是加法变更，不改 `user_version`。 |
| 备份 | 5.8、13.1 | 日常运维动作，不在账本接口内；P0 不提供备份入口与目录，库损坏只能停服人工处理。P1 才保证「先 `flush_progress()`、再 `VACUUM INTO`、对备份跑 `quick_check`、最后 `rename`」以及每天一次、保留 30 天的节奏。 |
| 恢复 | 5.8、12.2、13.1 | 只在库损坏或迁移失败时用；P0 没有备份可恢复，`unavailable` 之后只能人工换库。P1 才保证停 hub、清 `-wal` / `-shm`、替换 `hub.db` 后由 `quick_check` 与 `user_version` 把关；`rebuild_from_audit` 已移除（见 12.2、13.1），P0 与 P1 都不做审计重放。 |
| schema 迁移 | 5.9、5.1、5.6 | 只在升级时用；P0 只认 `user_version = 1`，低于或高于当前都返回 `unavailable` 拒绝启动，不跑迁移，打开流程里的「按需迁移」分支留空。P1 才保证迁移前 `VACUUM INTO` 备份、每个迁移一个事务、失败 `ROLLBACK` 并拒绝启动、不提供降级。 |
| 全量完整性校验与 WAL 检查点 | 4.1、9.3 | 只在排障与运维时用；P0 打开时只跑 `quick_check`（它是启动路径的一部分，仍归 P0），不跑 `integrity_check`，也不主动 `wal_checkpoint(TRUNCATE)`，WAL 靠 SQLite 自动检查点。P1 才提供 `full_check_on_open` 与 `maintain` 的 `full_check` 选项，并在清理后做截断式检查点。 |

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| 任务调度器 | `create_task`、`transition`、`unfinished`、`result` | 同步调用 | 建任务、推进状态、启动时取未完成任务、终态后读结果组通知 |
| MCP 工具面（`task.*`） | `create_task`、`attach_result`、`task`、`result`、`events`、`page`、`progress` | 同步调用 | 工具面负责身份、参数与幂等，账本只落库 |
| MCP 工具面（`peer.*`） | `append_message`、`inbox`、`reply`、`unread` | 同步调用 | 消息入箱、取未读、回复与未读计数 |
| MCP 工具面（`event.*`） | `event_page`、`unread` | 同步调用 | 按游标取事件，未读计数 |
| 事件入口 | `append_event` | 同步调用 | 归一化后的事件落库并取得 `seq` |
| ACP 客户端 | `append_progress` | 同步调用 | 把 `session/update` 归一化后放进进度缓冲 |
| 账本 → 审计日志 | `emit(AuditRecord)` | 单向投递 | 只投任务状态迁移摘要；入队即返回，失败不回滚业务写入 |
| 看板导出 | 只读 SQLite 连接 | 旁路读取 | 不经过账本接口，不参与事务；连接数与权限见 5.1 |
| CLI / 运维 | `page`、`maintain` | 同步调用 | 查询、按保留期清理 |

账本自身只依赖三样东西：SQLite 文件、状态目录的文件系统、审计日志的投递接口。它**不** import `acp`、`mcp_server`、注册表或调度器，避免形成环；它也不知道 Agent 是否在线、任务该派给谁。

## 3. 设计结构

图中的箭头表示数据流，标注的是流过去的数据；返回数据沿原边反向流动，只画一次。分区按账本的接口族划分：任务、进度、同侪消息、外部事件、维护各一个执行区；**公共的写事务、读事务、序号分配、序列化与打开校验不分区**，画在区外；SQLite 表作为持久化资源也画在区外，被各执行区共用。

```mermaid
flowchart TB
    SCH["任务调度器<br/>取队列、下发、超时 cancel"]
    MCP["MCP 工具面处理器<br/>task.* / peer.* / event.*"]
    ENT["事件入口<br/>外部事件归一化"]
    ACP["ACP 客户端<br/>session/update 归一化"]
    CLI["CLI<br/>维护与只读查询"]
    AUD["审计日志<br/>状态迁移留痕"]

    subgraph Z_TASK["任务执行区"]
        CT["create_task<br/>建任务并入队"]
        TR["transition<br/>校验并推进状态机"]
        AR["attach_result<br/>落结果并置 done"]
        TK["task<br/>按号取任务"]
        RES["result<br/>按号取结果"]
        EV["events<br/>按游标取状态变化"]
        PG["page<br/>按过滤分页列任务"]
        UF["unfinished<br/>列未完成任务"]
    end
    subgraph Z_PROG["进度执行区"]
        AP["append_progress<br/>校验并入缓冲"]
        BUF["progress_buffer<br/>有界队列"]
        FL["flush_progress<br/>批量提交"]
        PR["progress<br/>按游标取进度与状态"]
    end
    subgraph Z_PEER["同侪消息执行区"]
        AM["append_message<br/>消息入收件箱"]
        IB["inbox<br/>取未读并标已读"]
        RP["reply<br/>生成回复并闭环"]
    end
    subgraph Z_EVENT["外部事件执行区"]
        AE["append_event<br/>事件入库并编号"]
        EP["event_page<br/>按游标取事件"]
    end
    subgraph Z_RECOVER["维护区"]
        MT["maintain<br/>清理过期行"]
    end

    WTX["write_tx(op)<br/>写事务"]
    RTX["read_tx(op)<br/>一致性快照读"]
    SEQ["next_seq(tx)<br/>分配全局序号"]
    SER["serde<br/>数据类与行互转"]
    OPEN["open_db() / close()<br/>连接、校验与退出"]
    UNR["unread<br/>汇总未读计数"]

    DB_TASK["任务表与序号表<br/>tasks / task_events / task_results / seq_counter"]
    DB_PEER["同侪表<br/>peer_messages"]
    DB_EVENT["事件表<br/>external_events / agent_event_cursors"]
    DB_PROG["进度表<br/>progress_events"]

    SCH -- "TaskSpec" --> CT
    SCH -- "TaskId + TaskState" --> TR
    SCH -- "启动时" --> UF
    SCH -- "TaskId" --> RES
    MCP -- "TaskSpec" --> CT
    MCP -- "TaskResult" --> AR
    MCP -- "TaskId" --> TK
    MCP -- "TaskId" --> RES
    MCP -- "TaskId + since_seq" --> EV
    MCP -- "TaskFilter" --> PG
    MCP -- "agent_id" --> UNR
    MCP -- "PeerMessage" --> AM
    MCP -- "InboxQuery + actor" --> IB
    MCP -- "MessageId + body" --> RP
    MCP -- "EventQuery + actor" --> EP
    ACP -- "ProgressDraft" --> AP
    ENT -- "归一化事件字段" --> AE
    CLI -- "保留期参数" --> MT
    CLI -- "TaskFilter" --> PG

    CT -- "TaskSpec + refs" --> WTX
    TR -- "TaskId + to + cause" --> WTX
    AR -- "TaskResult + actor" --> WTX
    AP -- "TaskId" --> T
    T -- "存在" --> AP
    AP -- "ProgressDraft" --> BUF
    AP -- "缓冲满/关闭" --> FL
    FL -- "取批" --> BUF
    BUF -- "ProgressDraft[]" --> FL
    FL -- "批量行" --> WTX
    AM -- "PeerMessage" --> WTX
    IB -- "InboxQuery" --> WTX
    RP -- "MessageId + body" --> WTX
    AE -- "事件字段" --> WTX
    EP -- "EventQuery" --> WTX
    MT -- "保留期" --> WTX
    MT -- "先 flush" --> FL

    TK -- "TaskId" --> RTX
    RES -- "TaskId" --> RTX
    EV -- "TaskId + since_seq" --> RTX
    PG -- "TaskFilter" --> RTX
    PR -- "TaskId + since_seq" --> RTX
    UF -- "无" --> RTX
    UNR -- "agent_id" --> RTX

    WTX -- "SQL 参数" --> SER
    RTX -- "SQL 参数" --> SER
    SER -- "任务行" --> DB_TASK
    SER -- "同侪行" --> DB_PEER
    SER -- "事件行与游标" --> DB_EVENT
    SER -- "进度行" --> DB_PROG
    WTX -- "取号" --> SEQ
    SEQ -- "序号" --> SER
    SEQ -- "递增计数器" --> DB_TASK
    DB_TASK -- "行/快照" --> SER
    DB_PEER -- "行/计数" --> SER
    DB_EVENT -- "行/计数" --> SER
    DB_PROG -- "行" --> SER
    SER -- "数据类" --> RTX
    DB_TASK -- "完整性检查" --> OPEN
    OPEN -- "写连接" --> WTX
    OPEN -- "读连接" --> RTX
    OPEN -- "启动" --> FL
    FL -- "停止/join" --> OPEN

    CT -- "create_task 审计" --> AUD
    TR -- "transition 审计" --> AUD
    AR -- "complete 审计" --> AUD
```

函数清单：

| 函数 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `create_task` | 校验任务描述并写入 `queued` 任务 | `TaskSpec`、`RequestMeta`、`refs`、`at` | `Task` |
| `transition` | 校验迁移并推进任务状态 | `TaskId`、`TaskState`、`cause`、`at`、`meta`、`assignee` | `TaskEvent` |
| `attach_result` | 原子写入结果并把任务置 `done` | `TaskResult`、`meta`、`at` | `TaskEvent` |
| `task` | 按任务号取当前快照 | `TaskId` | `Task \| None` |
| `result` | 按任务号取已交结果 | `TaskId` | `TaskResult \| None` |
| `events` | 按游标取状态变化 | `TaskId`、`since_seq` | `tuple[TaskEvent, ...]` |
| `page` | 按状态或 worker 分页列任务 | `TaskFilter` | `TaskListPage` |
| `append_progress` | 校验并放入进度缓冲 | `TaskId`、`kind`、`summary`、`at`、`meta` | `Ack` |
| `flush_progress` | 把缓冲批量写入 `progress_events` | 进度缓冲 | 提交行数 |
| `progress` | 按游标取进度与当前状态 | `TaskId`、`since_seq`、`limit` | `TaskProgressPage` |
| `append_message` | 把同侪消息写入收件箱 | `PeerMessage`、`meta` | `Seq` |
| `inbox` | 取未读消息并标记已读 | `InboxQuery`、`meta`、`limit` | `InboxPage` |
| `reply` | 生成回复消息并闭环原请求 | `MessageId`、`body`、`meta`、`at` | `Seq` |
| `append_event` | 事件编号并入库 | 类型、来源、任务号、载荷、发生时间、收到时间、`meta` | `ExternalEvent` |
| `event_page` | 按游标与过滤取事件 | `EventQuery`、`meta`、`consume`、`limit` | `EventPage` |
| `unread` | 汇总某 Agent 的未读数 | `AgentId` | `UnreadCounts` |
| `unfinished` | 列出未完成任务 | 无 | `tuple[Task, ...]` |
| `maintain` | 按保留期清理并检查库 | `now`、`meta`、保留期、`full_check` | `MaintenanceReport` |

调用规则（设计约束）：

- 所有写入必须走 `write_tx`，所有读取必须走 `read_tx`；处理器不得直接持有连接或拼 SQL。唯一例外是 `append_progress`：它只把草稿放进缓冲，真正的写入由 `flush_progress` 批量走 `write_tx`。
- 所有追加行的 `seq` 只能在写事务内由 `next_seq` 分配，禁止调用方自带序号。
- `append_progress` 返回 `Ack` 只表示「已受理」，不表示「已落盘」；最多 `progress_flush_ms` 或 `progress_batch_size` 条后可见，崩溃会丢最后一批。关闭、维护、备份前先 `flush_progress`。
- `transition` 只做数据校验与落库，不调用注册表、调度器、ACP 客户端，也不发通知。
- `inbox` 与 `event_page` 虽以「读」命名，但因为可能要写 `read_at` 或推进游标，统一走写事务；其余读函数不得产生副作用。
- 任务状态迁移的审计在 `COMMIT` 之后投递；投递失败不回滚已提交的数据，也不改变返回值。
- 账本只认识 `RequestMeta.trace_id` 与 `actor`，不认识角色；身份校验见「身份与权限」。

## 4. 运行时的数据结构

### 4.1 LedgerConfig

打开账本时的配置，来自 `configs/agents.toml` 与默认值。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `db_path` | `str` | SQLite 文件路径 | `"state/hub.db"` |
| `read_pool_size` | `int` | 进程内只读连接上限 | `4` |
| `busy_timeout_ms` | `int` | 等锁超时 | `5000` |
| `progress_retention_days` | `int` | 进度行保留天数 | `7` |
| `progress_batch_size` | `int` | 进度缓冲上限与单批最大行数 | `1000` |
| `progress_flush_ms` | `int` | 进度缓冲最长等待时间 | `200` |
| `retention_days` | `int` | 已读消息与外部事件保留天数 | `30` |
| `full_check_on_open` | `bool` | 打开时是否跑全量 `integrity_check` | `False` |

### 4.2 WriteTx

一次写接口调用内的事务句柄，不跨调用复用。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `conn` | `object` | 写连接，`check_same_thread=False` 并由锁串行 | 无 |
| `trace_id` | `TraceId` | 本次写入的追踪号，写审计用 | 无 |
| `started_at` | `Timestamp` | `BEGIN IMMEDIATE` 的时间 | 无 |
| `statements` | `int` | 已执行语句数，用于诊断慢事务 | `0` |

### 4.3 ReadTx

一次读接口调用内的一致性快照句柄。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `conn` | `object` | 只读连接，从连接池借出 | 无 |
| `snapshot_at` | `Timestamp` | 开始读事务的时间 | 无 |
| `statements` | `int` | 已执行语句数 | `0` |

### 4.4 StoredMessage

账本内部的一行同侪消息；对外仍返回 `PeerMessage` 与 `seq`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `message` | `PeerMessage` | 消息本体 | 无 |
| `seq` | `Seq` | 全局序号，收件箱游标 | 无 |
| `read_at` | `Timestamp \| None` | 被取走的时间；`None` 表示未读 | `None` |
| `replied_at` | `Timestamp \| None` | 被回复的时间；仅 `request` 会填 | `None` |
| `reply_seq` | `Seq \| None` | 回复消息的序号 | `None` |

### 4.5 UnreadCounts

每次工具返回前由 MCP 工具面填入的未读计数。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `peer` | `int` | 收件箱未读条数 | `0` |
| `event` | `int` | 事件游标之后的事件条数 | `0` |

### 4.6 ListCursor

`task.list` 的分页游标，对调用方不透明。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `updated_at` | `Timestamp` | 上一页最后一行的更新时间 | 无 |
| `task_id` | `TaskId` | 同一时间下的决胜键 | 无 |

### 4.7 MaintenanceReport

`maintain` 的结果。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `progress_deleted` | `int` | 删除的进度行数 | `0` |
| `messages_deleted` | `int` | 删除的已读消息数 | `0` |
| `events_deleted` | `int` | 删除的外部事件数 | `0` |
| `integrity_ok` | `bool` | 完整性检查是否通过 | `True` |
| `checkpointed` | `bool` | 是否完成 WAL 检查点 | `False` |

### 4.8 ProgressDraft

进度缓冲里的一行，尚未分配 `seq`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 所属任务 | 无 |
| `kind` | `str` | `text` / `tool` / `state` | 无 |
| `summary` | `str` | 一行摘要 | 无 |
| `at` | `Timestamp` | 发生时间 | 无 |

### 4.9 ProgressBuffer

有界进度缓冲；满或到时间就交给批量刷写。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `drafts` | `deque[ProgressDraft]` | 待提交的进度草稿 | `deque()` |
| `capacity` | `int` | 最大条数，满则触发刷写 | `1000` |
| `flush_ms` | `int` | 最长等待时间 | `200` |
| `last_flush_at` | `Timestamp \| None` | 上次成功提交时间 | `None` |
| `last_error` | `str \| None` | 最近一次刷写失败原因 | `None` |

## 5. 存储契约

### 5.1 文件、连接与打开流程

- 默认路径 `state/hub.db`，可由配置覆盖；目录权限 `0700`，库文件与 `-wal`、`-shm` 权限 `0600`，不进仓库（`.gitignore` 已忽略 `*.db*`）。
- 写连接只有 1 条，所有写事务由进程内互斥锁串行；写连接跨线程复用，但同一时刻只允许一个写事务。只读连接最多 `read_pool_size` 条，按调用借出、用完归还，同一时刻只归一个线程。
- 看板导出自己开只读连接（`mode=ro`）读同一个文件；CLI 做维护时走账本接口，做查询时也可以走只读连接。它们都不参与账本的连接池，看板不写库。看板为了拿全量快照与时间线直接用只读连接读 `tasks` / `task_results` / `task_events` / `progress_events`，避免为它扩一套分页接口；代价是 schema 变更时看板导出要同步改。
- 打开顺序：建目录 → 建/开文件 → `quick_check`（`full_check_on_open` 为真时改跑 `integrity_check`）→ 读 `user_version` → 按需迁移（见 5.9）→ 建表/索引 → 开写连接与只读连接。任一步失败都拒绝启动，不自动删库重建。
- `PRAGMA` 取值：

| 项 | 值 | 作用 |
| --- | --- | --- |
| `journal_mode` | `WAL`（Write-Ahead Logging，预写日志） | 读写并行；崩溃后由 SQLite 自动恢复 |
| `synchronous` | `FULL` | 每次提交都落盘；账本是状态权威，不用 `NORMAL` 换性能 |
| `foreign_keys` | `ON` | 阻止悬空的任务引用 |
| `busy_timeout` | `5000` | 外部只读进程短暂持锁时等待，超时返回 `unavailable` |
| `user_version` | `1` | 本文定义的 schema 版本 |
| `encoding` | `UTF-8` | 文本与 JSON 统一编码 |

### 5.2 表

#### tasks

任务当前状态，一行一个任务；只保留「现在是什么」，状态变化在 `task_events`。

| 列名 | 类型 | 约束 | 用途 |
| --- | --- | --- | --- |
| `task_id` | `INTEGER` | 主键、自增 | 任务号，对外即 `TaskId` |
| `goal` | `TEXT` | 非空 | 任务目标，UTF-8 不超过 8 KiB |
| `acceptance` | `TEXT` | 非空 | 验收标准，不超过 2 KiB |
| `deadline` | `TEXT` | 非空 | 截止时间，ISO 8601 UTC 毫秒字符串 |
| `worker` | `TEXT` | 非空 | lead 点名的在册名或模板名，保留原样供复盘 |
| `capabilities` | `TEXT` | 非空、默认 `[]` | 能力标签的 JSON 数组 |
| `state` | `TEXT` | 非空、枚举检查 | 六态之一，见 5.7 |
| `assignee` | `TEXT` | 可空 | 当前持有者；`queued` 时为 `NULL`，`blocked` 也算持有 |
| `attempts` | `INTEGER` | 非空、默认 `0`、不小于 0 | 进入 `running` 的次数 |
| `refs` | `TEXT` | 非空、默认 `[]` | 指回旧任务、提交或文件的 JSON 数组 |
| `created_at` | `TEXT` | 非空 | 创建时间 |
| `updated_at` | `TEXT` | 非空 | 最近一次状态变化时间 |

表级检查：`state IN ('running', 'blocked')` 时 `assignee` 必须非空；`attempts >= 0`。

#### task_events

任务状态变化，只追加；`task.status` 的「最近状态变化」与恢复时间线来自这里。

| 列名 | 类型 | 约束 | 用途 |
| --- | --- | --- | --- |
| `seq` | `INTEGER` | 主键 | 全局序号，增量游标 |
| `task_id` | `INTEGER` | 非空、外键 `tasks` | 所属任务 |
| `from_state` | `TEXT` | 可空 | 变化前状态；新建时为 `NULL` |
| `to_state` | `TEXT` | 非空、枚举检查 | 变化后状态 |
| `cause` | `TEXT` | 非空 | 一句话原因，不超过 512 B |
| `at` | `TEXT` | 非空 | 发生时间 |

#### task_results

任务结果，一行一个任务；与 `tasks.state='done'` 在同一事务里写入。

| 列名 | 类型 | 约束 | 用途 |
| --- | --- | --- | --- |
| `task_id` | `INTEGER` | 主键、外键 `tasks` | 一任务一结果 |
| `summary` | `TEXT` | 非空 | 结果摘要，不超过 16 KiB |
| `refs` | `TEXT` | 非空、默认 `[]` | 证据引用，最多 32 项 |
| `usage` | `TEXT` | 可空 | token 或调用次数的 JSON 对象 |
| `result_hash` | `TEXT` | 非空 | 规范化结果的 `sha256:<hex>`，重复交结果时比对 |
| `at` | `TEXT` | 非空 | 交结果时间 |

#### peer_messages

同侪消息收件箱，一行一条消息；`read_at` 为空表示未读。

| 列名 | 类型 | 约束 | 用途 |
| --- | --- | --- | --- |
| `seq` | `INTEGER` | 主键 | 全局序号，收件箱游标 |
| `message_id` | `TEXT` | 非空、唯一 | 消息号，`peer.reply` 用它定位原消息 |
| `task_id` | `INTEGER` | 非空、外键 `tasks` | 消息所属任务 |
| `sender` | `TEXT` | 非空 | 发送方 |
| `recipient` | `TEXT` | 非空 | 接收方，单播 |
| `kind` | `TEXT` | 非空、枚举检查 | `inform` / `request` / `reply` |
| `body` | `TEXT` | 非空 | 正文，不超过 4 KiB |
| `refs` | `TEXT` | 非空、默认 `[]` | 引用的消息号、文件或任务号的 JSON 数组 |
| `created_at` | `TEXT` | 非空 | 发送时间 |
| `read_at` | `TEXT` | 可空 | 被收件人取走的时间；`NULL` 未读 |
| `replied_at` | `TEXT` | 可空 | 被回复的时间；仅 `request` |
| `reply_seq` | `INTEGER` | 可空 | 回复消息的 `seq` |
| `reply_hash` | `TEXT` | 可空 | 回复正文的哈希，用于重复 `reply` 的幂等判断 |

#### external_events

外部事件，一行一个事件；`payload` 超限时只留哈希。

| 列名 | 类型 | 约束 | 用途 |
| --- | --- | --- | --- |
| `seq` | `INTEGER` | 主键 | 全局序号，事件游标 |
| `event_id` | `TEXT` | 非空、唯一 | 事件号，写作 `evt-{seq}` |
| `type` | `TEXT` | 非空、枚举检查 | 五类事件之一 |
| `source` | `TEXT` | 非空 | 来源标识，如 `gitea`、`ci`、`timer`、`fs` |
| `task_id` | `INTEGER` | 可空、外键 `tasks` | 关联任务；不关联时为 `NULL` |
| `payload_hash` | `TEXT` | 非空 | 载荷规范化 JSON 的哈希 |
| `payload` | `TEXT` | 可空 | 载荷 JSON；超过 16 KiB 时为 `NULL` |
| `occurred_at` | `TEXT` | 非空 | 事件发生时间，由事件入口给 |
| `received_at` | `TEXT` | 非空 | hub 收到事件的时间，由事件入口给；与 `occurred_at` 分开 |

#### progress_events

执行进度，只追加；按任务与游标增量读取。

| 列名 | 类型 | 约束 | 用途 |
| --- | --- | --- | --- |
| `seq` | `INTEGER` | 主键 | 全局序号，进度游标 |
| `task_id` | `INTEGER` | 非空、外键 `tasks` | 所属任务 |
| `kind` | `TEXT` | 非空、枚举检查 | `text` / `tool` / `state` |
| `summary` | `TEXT` | 非空 | 一行摘要，不超过 2 KiB |
| `at` | `TEXT` | 非空 | 发生时间 |

#### agent_event_cursors

每个 Agent 的全局事件游标，一行一个 Agent；只由不带过滤的 `event.inbox` 推进。

| 列名 | 类型 | 约束 | 用途 |
| --- | --- | --- | --- |
| `agent_id` | `TEXT` | 主键 | Agent 名 |
| `last_seq` | `INTEGER` | 非空、默认 `0` | 已看过的事件序号上界 |
| `updated_at` | `TEXT` | 非空 | 最近推进时间 |

#### seq_counter

全局序号计数器，只有一行。

| 列名 | 类型 | 约束 | 用途 |
| --- | --- | --- | --- |
| `id` | `INTEGER` | 主键、检查 `id = 1` | 保证单行 |
| `value` | `INTEGER` | 非空 | 已分配的最大序号 |

### 5.3 索引

| 索引 | 列 | 用途 |
| --- | --- | --- |
| `ux_tasks_active_assignee` | `tasks(assignee)`，条件 `state IN ('running', 'blocked')` | 强制「一个 Agent 同时最多一个 `running` 或 `blocked` 任务」 |
| `ix_tasks_state_updated` | `tasks(state, updated_at DESC, task_id DESC)` | 按状态分页 |
| `ix_tasks_updated` | `tasks(updated_at DESC, task_id DESC)` | 全量分页与游标 |
| `ix_tasks_assignee_state` | `tasks(assignee, state)` | worker 过滤、未完成任务 |
| `ix_task_events_task_seq` | `task_events(task_id, seq)` | 状态变化增量 |
| `ix_peer_recipient_unread` | `peer_messages(recipient, seq)`，条件 `read_at IS NULL` | 收件箱与未读计数 |
| `ix_peer_task_seq` | `peer_messages(task_id, seq)` | 任务内消息 |
| `ix_peer_read_at` | `peer_messages(read_at)`，条件 `read_at IS NOT NULL` | 保留期清理 |
| `ix_external_task_seq` | `external_events(task_id, seq)`，条件 `task_id IS NOT NULL` | 任务相关事件 |
| `ix_external_type_seq` | `external_events(type, seq)` | 类型过滤 |
| `ix_external_occurred` | `external_events(occurred_at)` | 保留期清理 |
| `ix_progress_task_seq` | `progress_events(task_id, seq)` | 进度增量 |
| `ix_progress_at` | `progress_events(at)` | 保留期清理 |

### 5.4 事务与序号

- **一次写接口调用 = 一个写事务**。用 `BEGIN IMMEDIATE` 先拿写锁，再读当前行、校验、分配序号、写入、`COMMIT`；任何一步失败都 `ROLLBACK`，不允许只写一半。`append_progress` 是唯一例外：它只入缓冲，由 `flush_progress` 把一批放进一个写事务。
- **一次读接口调用 = 一个读事务**。多语句读（如 `progress` 同时读进度行与任务状态）在同一个读事务里完成，保证看到同一快照；不同接口调用之间不保证原子，调用方按「可能略旧」处理。
- **序号只增不复用**。`next_seq` 在写事务内执行「把计数器加一，返回新值」；事务回滚时计数器一起回滚，所以不会留下空洞；提交后该号即被占用，即使对应行后来被保留期清理也不回收。
- **写事务里不等待外部事件**。账本不做长轮询、不 `sleep`、不调用 ACP；等待是 MCP 工具面挂起表的职责。
- **提交后再写审计**。任务状态迁移的审计记录在 `COMMIT` 成功之后投递；投递失败只影响审计，不改变已提交的业务数据。
- **锁与超时**。写连接由互斥锁串行，读连接不阻塞写；外部进程（看板）只读时不会阻塞写。`busy_timeout` 到点仍拿不到锁就返回 `unavailable`，不无限等待。
- **恢复**。进程崩溃后由 SQLite 依据 WAL 自动回滚未提交事务；账本打开时不做「自动修复业务状态」，`unfinished` 只读，怎么处理由调度器决定。

### 5.5 时间、序列化与配额

- 时间一律用 ISO 8601 UTC 毫秒字符串，形如 `2026-12-12T10:21:33.512Z`；只接受带 `Z` 的 UTC 值，拒绝本地时间、无时区或秒级以下精度不一致的输入。事件的两个时间都按这条校验：`occurred_at` 是源头发生时间，`received_at` 是 hub 收到时间，两者都落库；排序只用 `seq`，不按时间重排。
- 数组与对象以 JSON 文本存列，序列化用「键排序、无多余空格、`ensure_ascii=False`」的规范形式；哈希基于同一规范形式，保证同一内容得到同一摘要。结果哈希覆盖 `summary`、`refs`、`usage` 三个字段，不含 `task_id` 与时间；回复哈希只覆盖正文。
- 枚举按 `top_design` 的小写字符串值存（`queued`、`inform`、`ci_status` 等），不存 Python 枚举名。
- 配额在写入前按 UTF-8 字节数校验，不依赖数据库字符长度函数。

| 字段 | 上限 | 超限行为 |
| --- | --- | --- |
| `tasks.goal` | 8 KiB | `invalid_argument` |
| `tasks.acceptance` | 2 KiB | `invalid_argument` |
| `tasks.refs` | 32 项、每项 256 B | `invalid_argument` |
| `transition.cause` | 512 B | `invalid_argument` |
| `task_results.summary` | 16 KiB | `invalid_argument`；截断策略由 MCP 工具面执行，账本不静默截断 |
| `task_results.refs` | 32 项、每项 256 B | `invalid_argument` |
| `peer_messages.body` | 4 KiB | `invalid_argument` |
| `peer_messages.refs` | 32 项、每项 256 B | `invalid_argument` |
| `external_events.payload` | 16 KiB | 只存 `payload_hash`，`payload` 置 `NULL`；原始载荷由事件入口另存留档 |
| `external_events.source` | 128 B | `invalid_argument` |
| `progress_events.summary` | 2 KiB | `invalid_argument` |
| `page.limit` | 1..200 | 夹到边界 |
| `progress.limit` | 1..200 | 夹到边界 |
| `events` 单次返回 | 200 条 | 取最早的 200 条；更多时调用方按最后一条 `seq` 续取 |
| `inbox.limit` | 1..200 | 夹到边界 |
| `event_page.limit` | 1..200 | 夹到边界 |

### 5.6 错误映射

账本只返回 `top_design` 已定义的错误码，不发明新码。

| 错误码 | 触发点 | 调用方该怎么做 |
| --- | --- | --- |
| `invalid_argument` | 枚举值非法、配额超限、时间格式错、`deadline` 不晚于创建时间、游标无法解码、`limit` 非数字 | 修参数后重试；不要用同参数循环重试 |
| `not_found` | 需要任务行或消息行才能继续，但对应行不存在 | 拉 `task.list` 或重新取消息，确认对象还在 |
| `conflict` | 非法迁移、终态重复迁移、`assignee` 已被别的 `running` / `blocked` 任务占用、任务已终态还要发消息、`message_id` 相同但内容不同、`reply` 已用不同正文回复 | 刷新状态或换目标；不要循环重试 |
| `denied` | `inbox` 的 `recipient` 与 `meta.actor` 不一致、`reply` 的回复者不是原接收方 | 用绑定身份重发；这是调用方 bug 或越权 |
| `unavailable` | 拿不到写锁、磁盘 IO 失败、库文件损坏、`user_version` 高于当前实现 | 退避重试或报给 lead；损坏时走备份，不删库 |
| `internal` | 未预期异常 | 带 `trace_id` 报给 lead，查账本日志 |

账本没有 `timeout`：它不做长轮询、不等待外部事件；`timeout` 由 MCP 工具面的挂起表产生。

### 5.7 状态机与硬约束

任务状态与允许的迁移：

| 当前状态 | 允许的下一状态 | 触发者 | 说明 |
| --- | --- | --- | --- |
| 无（新建） | `queued` | `create_task` | 建任务即入队 |
| `queued` | `running` | 调度器 | 校验通过并占用 worker；`attempts` 加一 |
| `queued` | `queued` | 调度器 | 派发失败只记原因，状态不变，`attempts` 不变 |
| `queued` | `cancelled` | lead 或调度器 | 撤回，或超时取消 |
| `running` | `done` | `attach_result` | 唯一完成入口，轮次结束不触发 |
| `running` | `failed` | 调度器 | 进程异常退出、重试耗尽 |
| `running` | `blocked` | 调度器 | 收到权限超时或缺信息事件，暂停推进 |
| `running` | `cancelled` | lead 或调度器 | 撤回，或超时 `cancel` |
| `blocked` | `queued` | 调度器 | lead 补完信息后重新排队；清空 `assignee` 释放占用 |
| `blocked` | `cancelled` | lead 或调度器 | 撤回、确认无法补齐信息，或持有进程退出；释放占用 |
| `done` / `failed` / `cancelled` | 无 | — | 终态，不再迁移 |

两条硬约束：

- **C1：一个任务只能有一个终态**。终态没有出边，`transition` 对「终态到任何状态」一律返回 `conflict`；`attach_result` 在 `done` 上重复调用只允许「同一结果哈希」的幂等返回。
- **C2：一个 Agent 同时最多持有一个 `running` 或 `blocked` 任务**。由 `ux_tasks_active_assignee` 部分唯一索引强制；插入或更新撞索引时返回 `conflict`，不做自动排队。
- **完成只走 `attach_result`**。`transition` 拒绝 `to = done`，避免出现「状态是 done 但没有结果行」的任务；调用方要用 `attach_result` 交结果。

`assignee` 与 `attempts` 的规则：

- 进入 `running` 时 `assignee` 必填，`attempts` 加一；缺少 `assignee` 返回 `invalid_argument`。
- `attempts` 是进入 `running` 的次数；进入 `running` 前的派发重试由调度器 `dispatch_tries` 记，不写 `attempts`。`attempts` 只用于 `blocked` 回队列的次数上限（见调度器 5.5）。
- 从 `blocked` 回到 `queued` 时清空 `assignee`，释放占用；历史归属留在 `task_events`。
- 进入终态时保留 `assignee`，便于事后归因「谁交的」「谁被取消」。
- `blocked` 也算持有：C2 覆盖 `running` 与 `blocked`。要接新任务，必须先把 `blocked` 改成 `queued`（清空 `assignee`）或 `cancelled`；这保证等人期间上下文与占用一致，代价是 worker 在等待期间不能接活。持有 `blocked` 任务的进程退出时，调度器必须把它改成 `queued` 或 `cancelled`，否则这个 Agent 名会一直被占。

### 5.8 备份与恢复

日常备份由 CLI / 运维定时执行，不在账本接口内；账本只保证库是单文件、可在线取一致快照。

- **方式**：备份前先 `flush_progress()`，确保已受理的进度落盘；再用 `VACUUM INTO 'state/backup/hub-YYYYMMDD.db.tmp'`，完成后对备份跑 `PRAGMA quick_check`，通过后 `rename` 为 `hub-YYYYMMDD.db`。`VACUUM INTO` 生成紧凑的单文件，不带 WAL / SHM。
- **频率与保留**：每天一次，保留 30 天，与审计保留期对齐；备份目录 `0700`、文件 `0600`，不进仓库。
- **运行时机**：WAL 下读写不互相阻塞，`VACUUM INTO` 取一致读快照；长读会推迟 WAL checkpoint，建议低峰执行；备份失败不影响 hub 继续服务，但看板应能告警。
- **恢复**：停 hub → 删除 `hub.db-wal`、`hub.db-shm` → 把备份复制为 `hub.db` → 启动时由 `quick_check` 与 `user_version` 检查把关。备份与恢复都不做审计重放。

### 5.9 schema 迁移

- **版本**：用 `PRAGMA user_version` 记磁盘文件的 schema 版本，当前为 `1`；代码维护「目标版本 + 每个版本一个迁移函数」。
- **打开时**：文件版本等于当前 → 直接打开；低于当前 → 先备份、再按序迁移；高于当前 → 拒绝启动，旧代码不认新库。
- **迁移前备份**：`flush_progress()` 后 `VACUUM INTO 'state/backup/hub-pre-v<old>-YYYYMMDD.db'`，并对备份跑 `quick_check`；备份失败就不迁移。
- **每个迁移一个事务**：`BEGIN IMMEDIATE` → 执行变更 → `PRAGMA user_version = n` → `COMMIT`；任一步失败 `ROLLBACK` 并拒绝启动，不带着半套 schema 服务。
- **破坏性变更**（改 CHECK、改列类型、改主键/外键、删列）：按 SQLite 标准表重建——事务外 `PRAGMA foreign_keys = OFF`，事务内建新表、复制数据、删旧表、改名、重建索引；提交前跑 `PRAGMA foreign_key_check`，提交后恢复 `PRAGMA foreign_keys = ON`。
- **优先加法**：加列、加索引用 `ALTER TABLE` / `CREATE INDEX`；能加列就不重建，只有约束或类型必须改时才重建。
- **不降级**：不提供回退到旧 schema 的脚本；需要回退时停服并恢复迁移前备份。
- **验证**：迁移脚本用旧版本 fixture 在副本上跑，迁移后 `quick_check` 与关键查询通过；不直接在唯一的生产库上试。

## 6. 身份与权限

账本不认证、不授权，只信任进程内调用方传入的 `RequestMeta`；它的防御性校验只针对数据约束，不替代 MCP 工具面的权限矩阵。

| 接口 | 账本检查 | 失败码 |
| --- | --- | --- |
| `attach_result` | `meta.actor` 必须等于当前 `assignee` | `conflict` |
| `result` | 不校验角色；只读结果，不改状态、不写审计 | 无 |
| `inbox` | `query.recipient` 必须等于 `meta.actor` | `denied` |
| `reply` | `meta.actor` 必须是原消息的 `recipient` | `denied` |
| `event_page` | `meta.actor` 只用于推进自己的游标，不校验别人 | 无 |
| `page` | 不校验角色；worker 只能看自己的过滤由 MCP 工具面强制 | 无 |
| `create_task` / `transition` | 不校验角色；调用方是调度器或 lead 侧工具面 | 无 |

其他边界：

- **只在本机进程内使用**：不监听端口，不暴露 MCP 工具；任何 Agent 都不能直接读写 SQLite 文件。
- **文件权限**：状态目录 `0700`，库文件 `0600`；备份文件沿用同样权限。库里有任务目标、验收标准、消息正文与结果摘要，按敏感数据对待。
- **SQL 注入**：所有值走参数绑定；表名、列名、排序方向都来自代码常量，不接受调用方拼字符串。
- **日志**：只记 `task_id`、`message_id`、`seq`、行数与错误码；不把 `goal`、`body`、`summary` 打进日志。
- **不加密**：SQLite 文件不加密；需要静态加密时用文件系统或磁盘层，不在账本内做。

## 7. 接口规格

约定：`meta` 是 `top_design` 5.3 的 `RequestMeta`，账本只用 `trace_id` 与 `actor`，`client_request_id` 留给 MCP 工具面去重。所有写接口都在提交后返回；没有异步回调。

### 7.1 create_task

```python
create_task(spec: TaskSpec, meta: RequestMeta, refs: tuple[str, ...] = (),
            at: Timestamp | None = None) -> Task
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `spec` | `TaskSpec` | 任务描述，字段见 `top_design` 5.7 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |
| `refs` | `tuple[str, ...]` | 指回旧任务、提交或文件 | `()` |
| `at` | `Timestamp \| None` | 创建时间；空表示当前时间 | `None` |

- 返回：`Task`，`state = queued`，`assignee = None`，`attempts = 0`，`created_at = updated_at = at`。
- 错误：`invalid_argument`（配额、`deadline` 不晚于 `at`、`refs` 超限）、`unavailable`、`internal`。
- 幂等：不幂等；重复调用会建出两个任务。按 `client_request_id` 的去重归 MCP 工具面的内存表（默认 24 小时、TTL 可配置）；hub 重启后窗口内重试仍可能建出两个任务，这是已知限制，需要时升级为在 `tasks` 上持久化 `(request_actor, client_request_id)` 唯一键。
- 备注：即使 MCP 工具面已经校验过，账本仍重做配额与时间校验，作为最后一道防线；这是有意重复。`refs` 记录的是「这个任务从哪来」（血缘/意图），与 `TaskResult.refs`（交付证据）分开存，不在完成时合并。

### 7.2 transition

```python
transition(task_id: TaskId, to: TaskState, cause: str, at: Timestamp,
           meta: RequestMeta, assignee: AgentId | None = None) -> TaskEvent
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要推进的任务 | 无 |
| `to` | `TaskState` | 目标状态 | 无 |
| `cause` | `str` | 一句话原因，进 `task_events` | 无 |
| `at` | `Timestamp` | 发生时间，不能早于 `updated_at` | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |
| `assignee` | `AgentId \| None` | `to = running` 时必填；`to = blocked` 沿用当前 `assignee` | `None` |

- 返回：`TaskEvent`，含本次 `seq`、`from_state`、`to_state`、`cause`、`at`。
- 错误：`not_found`、`invalid_argument`（时间倒退、`cause` 超长、`to = running` 缺 `assignee`）、`conflict`（非法迁移、终态重复迁移、`assignee` 已有别的 `running` / `blocked` 任务）、`unavailable`、`internal`。
- 幂等：不幂等；同一个迁移重复调用返回 `conflict`，由调用方的幂等键或状态判断处理。
- 备注：`queued → queued` 只用于记录派发失败原因，状态与 `attempts` 都不变；它不代替重试计数——进入 `running` 前的派发重试由调度器的 `dispatch_tries` 记。`transition` 拒绝 `to = done`，完成只能走 `attach_result`。`assignee` 是否在册、能力是否覆盖由调度器校验，账本只校验非空与 C2。`transition` 不释放注册表占用、不取消 ACP 轮次，那些是调度器与 ACP 客户端的动作。

### 7.3 attach_result

```python
attach_result(result: TaskResult, meta: RequestMeta, at: Timestamp) -> TaskEvent
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `result` | `TaskResult` | 结果摘要、证据与用量；`task_id` 指向任务 | 无 |
| `meta` | `RequestMeta` | 追踪号与交结果的 worker | 无 |
| `at` | `Timestamp` | 交结果时间 | 无 |

- 返回：`TaskEvent`，`from_state = running`、`to_state = done`。
- 错误：`not_found`、`invalid_argument`（摘要或 `refs` 超限、`at` 早于 `updated_at`）、`conflict`（任务不在 `running`、`meta.actor` 不是当前 `assignee`、`done` 但结果哈希不同）、`unavailable`、`internal`。
- 幂等：**是**。任务已是 `done` 且本次结果哈希与 `task_results.result_hash` 相同时，返回首次的 `TaskEvent`，不再写一行；哈希不同返回 `conflict`。
- 备注：结果、任务状态与 `task_events` 在同一事务里写，避免出现「有结果但状态还是 running」或反过来。`attach_result` 是唯一把任务置 `done` 的入口；轮次结束不调用它。结果里的 `refs` 只写 `task_results`，不回写 `tasks.refs`，保持「意图」与「证据」两种语义分开。

### 7.4 task

```python
task(task_id: TaskId) -> Task | None
```

- 返回：任务当前快照；不存在返回 `None`，由调用方决定映射成 `not_found`。
- 错误：`unavailable`、`internal`；不因「不存在」报错。
- 幂等：天然幂等，只读。
- 备注：不读结果、不读事件；结果与事件各有接口，调用方按需组合。

### 7.5 events

```python
events(task_id: TaskId, since_seq: Seq = 0) -> tuple[TaskEvent, ...]
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要查的任务 | 无 |
| `since_seq` | `Seq` | 只返回 `seq > since_seq` 的行 | `0` |

- 返回：按 `seq` 升序的状态变化；最多 200 条，超过时取最早的 200 条，调用方按最后一条 `seq` 续取。
- 错误：`unavailable`、`internal`；任务不存在返回空元组，不报 `not_found`。
- 幂等：天然幂等，只读。
- 备注：`task.status` 先调 `task()` 判存在，再调 `events()` 取时间线；两个调用各有自己的读事务，不保证跨调用同一快照。

### 7.6 page

```python
page(filter: TaskFilter) -> TaskListPage
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `filter.state` | `TaskState \| None` | 只看某状态 | `None` |
| `filter.worker` | `AgentId \| None` | 只看某 worker；`assignee` 或 `worker` 命中都算 | `None` |
| `filter.limit` | `int` | 返回条数，1..200 | `50` |
| `filter.cursor` | `str \| None` | 上一页返回的 `next_cursor`，首页为 `None` | `None` |

- 返回：`TaskListPage`，`tasks` 按 `updated_at DESC, task_id DESC` 排序，`next_cursor` 是不透明字符串；没有更多时为 `None`。
- 错误：`invalid_argument`（状态值非法、游标无法解码、`limit` 非数字）、`unavailable`、`internal`。
- 幂等：天然幂等，只读。
- 备注：实现取 `limit + 1` 行判断是否还有下一页，返回前丢掉多出的一行。`worker` 过滤匹配 `assignee`；对 `assignee` 为空的排队任务，再按 `tasks.worker`（lead 点名的在册名或模板名）匹配。这样模板名能查到尚未派发的任务，又不会把已经派给别人的任务算进来。翻页时 `state` 与 `worker` 必须与首页保持一致；游标本身不带过滤条件，账本不校验它是否来自同一组条件。翻页也不是快照：两次查询之间任务状态变化会改变 `updated_at`，同一条任务可能移到已读页或下一页；需要稳定快照时一次取够。

### 7.7 append_progress

```python
append_progress(task_id: TaskId, kind: str, summary: str, at: Timestamp,
                meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 所属任务 | 无 |
| `kind` | `str` | `text` / `tool` / `state` | 无 |
| `summary` | `str` | 一行摘要，不超过 2 KiB | 无 |
| `at` | `Timestamp` | 发生时间 | 无 |
| `meta` | `RequestMeta` | 追踪号与 ACP 客户端 | 无 |

- 返回：`Ack`。`ok = true` 只表示**已受理进缓冲**，不表示已落盘；最多 `progress_flush_ms`（默认 200 ms）或 `progress_batch_size`（默认 1000 条）后由 `flush_progress` 批量提交，`progress()` 才能读到。
- 错误：`not_found`（入缓冲前查任务不存在）、`invalid_argument`（`kind` 非法、摘要超长）、`unavailable`（缓冲满且同步刷写失败）、`internal`。
- 幂等：不幂等；重复进度行不影响状态，重复写只是多一行。进度不是权威记录，崩溃丢失最后一批是可接受的。
- 备注：任务已终态时仍接受晚到的进度，只追加不改状态；进度写入不更新 `tasks.updated_at`，避免「有进度」被误当成「状态变了」。缓冲满时调用线程等待一次同步刷写（背压），不丢事件；关闭、`maintain`、备份前都先 `flush_progress`。后台刷写失败时保留本批、记 `last_error` 并退避重试；连续失败让新调用在缓冲满时收到 `unavailable`，不静默丢进度。

### 7.8 progress

```python
progress(task_id: TaskId, since_seq: Seq = 0, limit: int = 50) -> TaskProgressPage
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要看的任务 | 无 |
| `since_seq` | `Seq` | 只返回 `seq > since_seq` 的行 | `0` |
| `limit` | `int` | 返回条数，1..200 | `50` |

- 返回：`TaskProgressPage`，含增量进度、`next_seq` 与当前 `task_state`。
- 错误：`not_found`（任务不存在，因为要返回 `task_state`）、`invalid_argument`（`limit` 非数字）、`unavailable`、`internal`。
- 幂等：天然幂等，只读。
- 备注：`next_seq = max(since_seq, 本次返回的最大 seq)`；空页返回 `next_seq = since_seq`，调用方用同一个游标继续拉即可，不会漏掉后续行。进度是批量提交的，最近 `progress_flush_ms` 内的行可能还没落盘；读不到时稍后重试即可，不要把它当成「任务没有进度」。

### 7.9 append_message

```python
append_message(message: PeerMessage, meta: RequestMeta) -> Seq
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `message` | `PeerMessage` | 消息本体，`message_id` 由调用方生成 | 无 |
| `meta` | `RequestMeta` | 追踪号与发送方 | 无 |

- 返回：新消息的 `Seq`，供 MCP 工具面唤醒挂起的收件箱等待者。
- 错误：`not_found`（`task_id` 不存在）、`invalid_argument`（正文或 `refs` 超限、`sender` 与 `recipient` 相同）、`conflict`（任务已终态、`message_id` 已存在但内容不同）、`unavailable`、`internal`。
- 幂等：**按键幂等**。`message_id` 已存在且所有字段与本次相同，返回已有 `seq`；内容不同返回 `conflict`。
- 备注：返回 `Seq` 而不是 `PeerDelivery`；`delivered` / `queued` / `undeliverable` 由 MCP 工具面结合注册表判定，账本不知道 Agent 是否在线。消息只允许挂到非终态任务上，终态任务的后续沟通应新开任务；**唯一例外是给 lead 的系统通知**——`sender = hub`、`recipient = lead`、`kind = inform` 的通知允许挂到终态任务上，因为终态结果必须在任务已经进入终态之后才能投递（见 7.17 与 13.1）。这个例外只放宽收件人与发送方的组合，其它同侪消息仍按终态拒绝。

### 7.10 inbox

```python
inbox(query: InboxQuery, meta: RequestMeta, limit: int = 50) -> InboxPage
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `query.recipient` | `AgentId` | 谁的收件箱，必须等于 `meta.actor` | 无 |
| `query.task_id` | `TaskId \| None` | 只取某任务的消息 | `None` |
| `query.since_seq` | `Seq \| None` | 只取 `seq > since_seq` 的未读 | `None`（按 0） |
| `query.timeout_s` | `int` | 账本忽略；长轮询由 MCP 挂起表实现 | `30` |
| `meta` | `RequestMeta` | 追踪号与取件人 | 无 |
| `limit` | `int` | 本次最多取几条，1..200 | `50` |

- 返回：`InboxPage`，含消息、`next_seq`、`remaining`。
- 错误：`denied`（`recipient` 不是 `meta.actor`）、`invalid_argument`（`limit` 非数字）、`unavailable`、`internal`。
- 幂等：不幂等；取走即标记 `read_at`，重复调用返回下一批未读。
- 备注：只返回 `read_at IS NULL` 且 `seq > since_seq` 的行；在同一个写事务里标记已读，避免「返回了但没标记」导致重复投递。`remaining` 是本次之后还能取到的未读条数（`seq > next_seq`），不是全库未读总数。这是 at-most-once：如果 MCP 响应在账本提交后丢失，这批消息不会重投；它们是协作提示，靠任务重试或 lead 重问补。

### 7.11 reply

```python
reply(message_id: MessageId, body: str, meta: RequestMeta, at: Timestamp) -> Seq
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `message_id` | `MessageId` | 要回复的原消息 | 无 |
| `body` | `str` | 回复正文，不超过 4 KiB | 无 |
| `meta` | `RequestMeta` | 追踪号与回复者 | 无 |
| `at` | `Timestamp` | 回复时间 | 无 |

- 返回：新回复消息的 `Seq`，供 MCP 工具面唤醒原发送方。
- 错误：`not_found`、`denied`（回复者不是原 `recipient`）、`invalid_argument`（正文超长）、`conflict`（原消息不是 `request`、已用不同正文回复过）、`unavailable`、`internal`。
- 幂等：**按键幂等**。原消息已被回复且本次正文哈希与 `reply_hash` 相同，返回已有 `reply_seq`；正文不同返回 `conflict`。
- 备注：回复本身也是一条 `peer_messages` 行（`message_id = rep-{seq}`，`kind = reply`，`sender = 回复者`，`recipient = 原 sender`，`refs` 含原 `message_id`），进入原发送方的收件箱；同时把原消息的 `replied_at`、`reply_seq`、`reply_hash` 填上。两步在同一事务里完成。任务已经终态时仍允许回复，因为这是对已存在请求的闭环；新消息（`append_message`）则不允许挂到终态任务。

### 7.12 append_event

```python
append_event(type: EventType, source: str, task_id: TaskId | None,
             payload: dict[str, object] | None, occurred_at: Timestamp,
             received_at: Timestamp, meta: RequestMeta) -> ExternalEvent
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `type` | `EventType` | 事件类型 | 无 |
| `source` | `str` | 来源标识，不超过 128 B | 无 |
| `task_id` | `TaskId \| None` | 关联任务，可空 | 无 |
| `payload` | `dict[str, object] \| None` | 事件载荷 | `None` |
| `occurred_at` | `Timestamp` | 事件发生时间 | 无 |
| `received_at` | `Timestamp` | hub 收到事件的时间，由事件入口给 | 无 |
| `meta` | `RequestMeta` | 追踪号与事件入口 | 无 |

- 返回：`ExternalEvent`，含 `event_id = evt-{seq}`、`seq`、`payload_hash`；载荷超限时 `payload = None`。
- 错误：`not_found`（`task_id` 非空但任务不存在）、`invalid_argument`（类型非法、来源超长、时间格式错）、`unavailable`、`internal`。
- 幂等：不幂等；同一外部事件重复投递会得到多行。需要去重时由事件入口在调用前按来源与载荷做，账本不猜。
- 备注：账本只存 `payload_hash`；超过 16 KiB 的原始载荷由事件入口自己落盘留档，账本不承担归档职责。`event_id` 由账本按 `seq` 生成，保证稳定且可读。`occurred_at` 与 `received_at` 都原样写入 `external_events` 的对应列；账本不推断、不改写、不要求 `received_at` 晚于 `occurred_at`，两者只作为时间线索返回给订阅方。

### 7.13 event_page

```python
event_page(query: EventQuery, meta: RequestMeta, consume: bool = False,
           limit: int = 50) -> EventPage
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `query.types` | `tuple[EventType, ...]` | 只取这些类型，空表示全部 | `()` |
| `query.task_id` | `TaskId \| None` | 只取某任务相关事件 | `None` |
| `query.source` | `str \| None` | 只取某个来源的事件 | `None` |
| `query.since_seq` | `Seq \| None` | 只取 `seq > since_seq` | `None`（按 0） |
| `meta` | `RequestMeta` | 追踪号与读取者，用于推进个人游标 | 无 |
| `consume` | `bool` | 是否推进全局游标；仅当 `types` 为空且 `task_id`、`source` 都为 `None` 时生效，带过滤时忽略 | `False` |
| `limit` | `int` | 本次最多取几条，1..200 | `50` |

- 返回：`EventPage`，含事件、`next_seq`、`remaining`。
- 错误：`invalid_argument`（类型或来源值非法、`limit` 非数字）、`unavailable`、`internal`。
- 幂等：不带过滤且 `consume = False` 时天然幂等；不带过滤且 `consume = True` 时推进全局游标，重复调用会从新游标继续；带 `types`、`task_id` 或 `source` 的查询无论 `consume` 取何值都不写游标，按传入的 `since_seq` 重复读同一批是幂等的。
- 备注：**只有不带 `types`、`task_id`、`source` 的 `event.inbox` 才推进 `agent_event_cursors`**；带过滤的查询（含 `event.list`）只按 `since_seq` 返回，不写游标，调用方用返回的 `next_seq` 自己续取。`unread.event` 只反映全局游标之后的全量事件，不按过滤条件拆分。不带过滤的 `consume = True` 也是 at-most-once：提交后响应丢失，这批事件不会重投；带过滤不写游标，响应丢失只会重复读、不会漏。

### 7.14 unread

```python
unread(agent_id: AgentId) -> UnreadCounts
```

- 返回：`UnreadCounts`，`peer` 是 `recipient = agent_id` 且 `read_at IS NULL` 的条数，`event` 是 `seq > 该 Agent 事件游标` 的条数。
- 错误：`unavailable`、`internal`。
- 幂等：天然幂等，只读。
- 备注：MCP 工具面在每次返回前调用它填 `unread_peer` / `unread_event`；它只读计数，不搬消息体。没有游标的 Agent 视为 `last_seq = 0`。`event` 是全局游标之后的全量事件数，不按 `types` / `task_id` / `source` 过滤拆分。

### 7.15 unfinished

```python
unfinished() -> tuple[Task, ...]
```

- 返回：`state` 为 `queued`、`running` 或 `blocked` 的任务，按 `task_id` 升序。
- 错误：`unavailable`、`internal`。
- 幂等：天然幂等，只读。
- 备注：只读，不自动把 `running` 改成别的状态；hub 重启后看到 `running` 任务已经没人执行，怎么处理（重派、置 `failed`、置 `cancelled`）由调度器决定，并调用 `transition` 留下记录。`blocked` 只用于等人，不用于「进程已退出」。

### 7.16 maintain

```python
maintain(now: Timestamp, meta: RequestMeta, progress_retention_days: int = 7,
         retention_days: int = 30, full_check: bool = False) -> MaintenanceReport
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `now` | `Timestamp` | 计算保留期的基准时间 | 无 |
| `meta` | `RequestMeta` | 追踪号与执行者 | 无 |
| `progress_retention_days` | `int` | 进度行保留天数 | `7` |
| `retention_days` | `int` | 已读消息与外部事件保留天数 | `30` |
| `full_check` | `bool` | 是否跑 `integrity_check` | `False` |

- 返回：`MaintenanceReport`，见 4.7。
- 错误：`invalid_argument`（保留期为负）、`unavailable`（IO 失败、检查不通过）、`internal`。
- 幂等：可重复执行；保留期边界附近的重复清理只会多删已过期行，结果报告数字不同，但不会破坏仍在保留期内的数据。
- 备注：执行前先 `flush_progress()`，把已受理的进度落盘。只删 `progress_events`、已读的 `peer_messages`、过期的 `external_events`；**不删** `tasks`、`task_events`、`task_results` 与未读消息。这是已定策略：任务与状态事件是账本的状态权威，永不删除，容量靠监控与后续归档解决。删除过期外部事件后，相关 Agent 的未读数会随之减少，这是保留期的代价。已读消息被清理后，回复消息里的 `refs` 可能指向已删除的原消息；保留期后引用只作线索，不再保证可解析。删除与 `wal_checkpoint(TRUNCATE)` 分开：先提交删除，再做检查点，避免长事务把 WAL 撑大。

### 7.17 result

```python
result(task_id: TaskId) -> TaskResult | None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要取结果的任务 | 无 |

- 返回：`task_results` 里该任务的结果行，组装成 `TaskResult`；任务存在但尚未交结果（如仍在 `running`、`blocked`，或已 `failed` / `cancelled`）时返回 `None`。
- 错误：`unavailable`（拿不到读连接、IO 失败、库文件损坏、`user_version` 高于当前实现）、`internal`；**不因为任务不存在或没有结果返回 `not_found`**，与 `task` 的「不存在返回 `None`」口径一致，由调用方决定映射。
- 幂等：天然幂等，只读。
- 备注：这是 top_design 6.4 新增的只读接口，供调度器在终态后组 `LeadNotice`、供 MCP 工具面的 `task.wait` 返回结果摘要。它只开一个 `read_tx` 读 `task_results` 一行，**不写审计、不改状态、不读 `task_events` / 进度**；需要状态时调用方另调 `task`。结果行里的 `summary` 最长 16 KiB，调度器与 `task.wait` 各自按自己的上限（`LeadNotice.summary` 2 KiB）截断，账本不替它们截断。

## 8. 调用时序

画图与说明的规则：

- 参与者取自「设计结构」里的函数、公共流水线与持久化资源；**参与本次调用的元素一个都不能省**。公共流水线（`write_tx`、`read_tx`、`next_seq`、`serde`）按实际出现画成独立参与者，不折叠成黑盒。
- 读取类接口按使用场景合并：`task` 与 `events` 合成一次 `task.status` 读取，`append_progress` 与 `progress` 合成「入缓冲 + 批量刷写 + 读取」一张图；`result` 单独一张（只读结果，不与 `task` 合并，调用方可能只关心结果）；启动恢复与保留期维护是批处理，用 9 的流程图表达，不硬画成请求响应式的时序图。
- 每张图先写「过程 / 调用方 / 输入 / 输出」，再给有序列表；列表编号与图中 `autonumber` 的编号一一对应。
- 每一步写清：① 输入来自前面哪一步的产出；② 对输入做了什么；③ 产出什么。第 1 步先把调用方与请求定义清楚。
- 图只画成功路径；非法迁移、越权、配额超限等错误分支写在 7 的接口规格与 9.1 的处理流程里，不塞进每张图。

### 8.1 create_task

过程：一次建任务；调用方：MCP `task_assign`；输入：`TaskSpec`、`RequestMeta`、`refs`、`at`；输出：`Task(queued)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP task_assign
    participant L as create_task
    participant W as write_tx
    participant T as tasks
    participant Q as seq_counter
    participant E as task_events
    participant A as 审计日志

    C->>L: create_task(TaskSpec, meta, refs, at)
    L->>W: begin_immediate()
    W->>W: 校验配额、时间与 refs
    W->>T: 插入 tasks(queued)
    W->>Q: next_seq()
    Q-->>W: seq
    W->>E: 插入 task_events(NULL → queued)
    W-->>L: commit()
    L-->>C: Task(task_id, queued)
    L->>A: emit(ledger.create)
```

1. MCP `task_assign` 收到 `TaskSpec` 后，把 `TaskSpec`、`RequestMeta`、可选的 `refs` 与 `at` 交给 `create_task`，并带入本次请求的追踪号。
2. `create_task` 调 `write_tx` 开 `BEGIN IMMEDIATE` 写事务；输入是本次写入的闭包，输出事务句柄 `WriteTx`。
3. 在事务里按 5.5 的配额校验 `goal`、`acceptance`、`refs` 与 `deadline`；输入是第 1 步的 `TaskSpec` 与 `at`，输出「校验通过」或回滚用的 `invalid_argument`。
4. 校验通过后向 `tasks` 插入一行：`state = queued`、`assignee = NULL`、`attempts = 0`、`created_at = updated_at = at`（`at` 为空时取当前时间）。
5. `create_task` 调 `next_seq()`，请求为新建的状态变化分配序号；输入是当前写事务。
6. `seq_counter` 把计数器加一并返回新 `seq`。
7. 用这个 `seq` 向 `task_events` 插入 `from_state = NULL`、`to_state = queued`、`cause = "created"`、`at = created_at` 的一行。
8. `write_tx` 提交事务，把成功结果交回 `create_task`。
9. `create_task` 把 `Task(task_id, queued)` 返回给 `task_assign`。
10. 提交成功后，`create_task` 向审计日志投递 `AuditRecord(layer = hub, kind = ledger.create)`；投递失败不回滚第 3–8 步。

### 8.2 transition

过程：一次状态迁移；调用方：任务调度器或 `task_cancel` 处理器；输入：`TaskId`、目标 `TaskState`、`cause`、`at`、`RequestMeta`、可选 `assignee`；输出：`TaskEvent`。

```mermaid
sequenceDiagram
    autonumber
    participant C as 调度器 / task_cancel
    participant L as transition
    participant W as write_tx
    participant T as tasks
    participant Q as seq_counter
    participant E as task_events
    participant A as 审计日志

    C->>L: transition(task_id, to, cause, at, meta, assignee?)
    L->>W: begin_immediate()
    W->>T: 读当前行
    T-->>W: Task(current_state)
    W->>W: 校验迁移表与 C2
    W->>T: 更新 state / assignee / attempts / updated_at
    W->>Q: next_seq()
    Q-->>W: seq
    W->>E: 插入 task_events(from → to)
    W-->>L: commit()
    L-->>C: TaskEvent(seq)
    L->>A: emit(ledger.transition)
```

1. 调用方（调度器或 `task_cancel` 处理器）把 `task_id`、目标 `to`、`cause`、`at`、`RequestMeta` 与可选的 `assignee` 交给 `transition`。
2. `transition` 调 `write_tx` 开写事务；输入是本次迁移的闭包，输出 `WriteTx`。
3. 在事务里按 `task_id` 读 `tasks` 当前行。
4. `tasks` 返回 `Task(current_state, assignee, attempts)`。
5. `transition` 用 5.7 的迁移表校验 `current_state → to`；`to = running` 时检查 `assignee` 非空，`to = blocked` 时检查任务已有 `assignee`，并由部分唯一索引兜住 C2；不合法就回滚并返回 `conflict` 或 `invalid_argument`。
6. 校验通过后更新 `tasks`：写入新 `state`、按 5.7 处理 `assignee`、`to = running` 时 `attempts` 加一、`updated_at = at`。
7. `transition` 调 `next_seq()` 为这次状态变化取号。
8. `seq_counter` 返回新 `seq`。
9. 用这个 `seq` 向 `task_events` 插入 `from_state`、`to_state`、`cause`、`at`。
10. `write_tx` 提交事务，把结果交回 `transition`。
11. `transition` 把 `TaskEvent(seq)` 返回给调用方。
12. 提交成功后向审计日志投递 `AuditRecord(layer = hub, kind = ledger.transition)`。

### 8.3 attach_result

过程：一次交结果并置 `done`；调用方：MCP `task_complete`；输入：`TaskResult`、`RequestMeta`、`at`；输出：`TaskEvent(running → done)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP task_complete
    participant L as attach_result
    participant W as write_tx
    participant T as tasks
    participant R as task_results
    participant Q as seq_counter
    participant E as task_events
    participant A as 审计日志

    C->>L: attach_result(TaskResult, meta, at)
    L->>W: begin_immediate()
    W->>T: 读任务
    T-->>W: Task(running, assignee)
    W->>W: 校验 actor=assignee 与结果哈希
    W->>R: 插入 task_results
    W->>T: 更新 state=done
    W->>Q: next_seq()
    Q-->>W: seq
    W->>E: 插入 task_events(running → done)
    W-->>L: commit()
    L-->>C: TaskEvent(seq)
    L->>A: emit(ledger.complete)
```

1. MCP `task_complete` 把 `TaskResult`、`RequestMeta` 与 `at` 交给 `attach_result`。
2. `attach_result` 调 `write_tx` 开写事务。
3. 在事务里按 `result.task_id` 读 `tasks` 当前行。
4. `tasks` 返回 `Task(running, assignee)`。
5. `attach_result` 校验 `meta.actor` 等于 `assignee`、任务处于 `running`、`at` 不早于 `updated_at`；不满足就回滚并返回 `conflict` 或 `invalid_argument`（`done` 上的人工重试走 7.3 的幂等分支）。
6. 校验通过后向 `task_results` 插入结果行：摘要、`refs`、`usage`、规范化结果的 `result_hash`、`at`。
7. 更新 `tasks`：`state = done`、`updated_at = at`，保留 `assignee`。
8. `attach_result` 调 `next_seq()` 为完成事件取号。
9. `seq_counter` 返回新 `seq`。
10. 用这个 `seq` 向 `task_events` 插入 `running → done`、`cause = "result_attached"`、`at`。
11. `write_tx` 提交事务，把结果交回 `attach_result`。
12. `attach_result` 把 `TaskEvent(seq)` 返回给 `task_complete`。
13. 提交成功后向审计日志投递 `AuditRecord(layer = hub, kind = ledger.complete)`。

### 8.4 task.status 的读取路径

过程：一次任务状态查询；调用方：MCP `task_status`；输入：`TaskId` 与可选 `since_seq`；输出：`Task | None` 与 `TaskEvent` 列表。`task.status` 还要取进度，进度走 8.6 的 `progress`，本图不重复画。

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP task_status
    participant K1 as task
    participant K2 as events
    participant R as read_tx
    participant T as tasks
    participant E as task_events

    C->>K1: task(task_id)
    K1->>R: begin_read()
    R->>T: SELECT ... WHERE task_id = ?
    T-->>R: TaskRow 或空
    R-->>K1: end_read()
    K1-->>C: Task | None
    C->>K2: events(task_id, since_seq)
    K2->>R: begin_read()
    R->>E: SELECT ... WHERE task_id = ? AND seq > ? ORDER BY seq LIMIT 200
    E-->>R: TaskEventRow[]
    R-->>K2: end_read()
    K2-->>C: tuple[TaskEvent, ...]
```

1. MCP `task_status` 把 `task_id` 交给 `task`。
2. `task` 从连接池借只读连接，开 `begin_read()` 读事务。
3. 在读事务里按 `task_id` 查 `tasks`。
4. `tasks` 返回一行 `TaskRow`，或空结果。
5. `read_tx` 结束读事务，把快照交回 `task`。
6. `task` 把 `Task | None` 返回给 `task_status`。
7. `task_status` 把 `task_id` 与 `since_seq` 交给 `events`。
8. `events` 借只读连接，开 `begin_read()` 读事务。
9. 在读事务里查 `task_events`：`task_id` 相等、`seq > since_seq`，按 `seq` 升序取最多 200 条。
10. `task_events` 返回 `TaskEventRow[]`。
11. `read_tx` 结束读事务。
12. `events` 把 `tuple[TaskEvent, ...]` 返回给 `task_status`。

### 8.5 page

过程：一次任务分页查询；调用方：MCP `task_list` 或 CLI；输入：`TaskFilter`；输出：`TaskListPage`。

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP task_list / CLI
    participant L as page
    participant R as read_tx
    participant T as tasks

    C->>L: page(TaskFilter)
    L->>R: begin_read()
    R->>T: SELECT ... ORDER BY updated_at DESC, task_id DESC LIMIT ? + 1
    T-->>R: TaskRow[]
    R-->>L: end_read()
    L->>L: 解码 cursor、裁剪并编码 next_cursor
    L-->>C: TaskListPage
```

1. 调用方把 `TaskFilter`（状态、worker、limit、`cursor`）交给 `page`；首页 `cursor = None`。
2. `page` 借只读连接，开 `begin_read()` 读事务。
3. 在读事务里按 `filter` 拼参数化查询：按 `updated_at DESC, task_id DESC` 排序，取 `limit + 1` 行；带游标时加上 `(updated_at, task_id) < (cursor.updated_at, cursor.task_id)`。
4. `tasks` 返回最多 `limit + 1` 行。
5. `read_tx` 结束读事务，把行交回 `page`。
6. `page` 解码 `next_cursor`（若有）、裁掉多取的一行、按最后一行的 `(updated_at, task_id)` 编码新的 `next_cursor`。
7. `page` 把 `TaskListPage` 返回给调用方。

### 8.6 进度写入与读取

过程：ACP 客户端把一条进度放入缓冲，后台批量刷写；再由 lead 侧按游标读取。调用方：ACP 客户端与 MCP `task_progress`；输入：进度字段与 `TaskId`；输出：`Ack`（已受理）与 `TaskProgressPage`。

```mermaid
sequenceDiagram
    autonumber
    participant ACP as ACP 客户端
    participant AP as append_progress
    participant PR as progress
    participant M as MCP task_progress
    participant B as progress_buffer
    participant F as flush_progress
    participant W as write_tx
    participant R as read_tx
    participant T as tasks
    participant Q as seq_counter
    participant P as progress_events

    ACP->>AP: append_progress(task_id, kind, summary, at, meta)
    AP->>T: 校验 task_id 存在
    T-->>AP: 存在
    AP->>B: enqueue(ProgressDraft)
    B-->>AP: 已入缓冲
    AP-->>ACP: Ack（已受理）
    Note over AP,M: 以下为后台批量刷写
    F->>B: take_batch()
    B-->>F: ProgressDraft[]
    F->>W: begin_immediate()
    W->>Q: next_seq() × N
    Q-->>W: seqs
    W->>P: 批量插入 progress_events
    W-->>F: commit()
    F->>B: 标记已提交
    Note over F,M: 以下为读取
    M->>PR: progress(task_id, since_seq, limit)
    PR->>R: begin_read()
    R->>P: SELECT ... WHERE task_id = ? AND seq > ? ORDER BY seq LIMIT ?
    P-->>R: ProgressRow[]
    R->>T: SELECT state FROM tasks WHERE task_id = ?
    T-->>R: TaskState
    R-->>PR: end_read()
    PR-->>M: TaskProgressPage(events, next_seq, task_state)
```

1. ACP 客户端把 `task_id`、`kind`、`summary`、`at` 与 `RequestMeta` 交给 `append_progress`。
2. `append_progress` 按 `task_id` 读 `tasks`，确认任务存在；这是读，不开写事务。
3. `tasks` 返回「存在」或空；空则返回 `not_found`，不入缓冲。
4. `append_progress` 把 `ProgressDraft` 放进 `progress_buffer`；如果缓冲已满（`progress_batch_size`），先触发一次同步刷写并等待，形成背压。
5. `progress_buffer` 返回「已入缓冲」。
6. `append_progress` 把 `Ack` 返回给 ACP 客户端；此时**尚未落盘**。
7. 后台 `flush_progress` 在 `progress_flush_ms` 到点或缓冲满时醒来，向 `progress_buffer` 取一批草稿。
8. `progress_buffer` 返回本批 `ProgressDraft[]`。
9. `flush_progress` 调 `write_tx` 开 `BEGIN IMMEDIATE` 写事务。
10. 在事务里按本批行数 N 调 `next_seq()` N 次，为每条进度分配序号；同一事务内取号，提交后连续。
11. `seq_counter` 返回 N 个 `seq`。
12. 用这些 `seq` 向 `progress_events` 批量插入 `task_id`、`kind`、`summary`、`at`。
13. `write_tx` 提交事务；一批只做一次 `COMMIT` 与 fsync。
14. `flush_progress` 通知 `progress_buffer` 本批已提交，缓冲移除这些草稿。
15. 另一次调用：MCP `task_progress` 把 `task_id`、`since_seq`、`limit` 交给 `progress`。
16. `progress` 借只读连接，开 `begin_read()` 读事务。
17. 在读事务里查 `progress_events`：`task_id` 相等、`seq > since_seq`，按 `seq` 升序取最多 `limit` 行。
18. `progress_events` 返回 `ProgressRow[]`。
19. 在同一个读事务里查 `tasks.state`，保证进度与状态来自同一快照。
20. `tasks` 返回当前 `TaskState`。
21. `read_tx` 结束读事务，把行与状态交回 `progress`。
22. `progress` 计算 `next_seq = max(since_seq, 最大 seq)`，把 `TaskProgressPage` 返回给 `task_progress`；最近一批可能还没刷写，读不到时稍后重试。

### 8.7 append_message

过程：一次消息入收件箱；调用方：MCP `peer_send`；输入：`PeerMessage`、`RequestMeta`；输出：新消息的 `Seq`。

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP peer_send
    participant L as append_message
    participant W as write_tx
    participant T as tasks
    participant M as peer_messages
    participant Q as seq_counter

    C->>L: append_message(PeerMessage, meta)
    L->>W: begin_immediate()
    W->>T: 校验 task_id 存在且非终态
    T-->>W: Task(state)
    W->>M: 按 message_id 查重
    M-->>W: 无重复
    W->>Q: next_seq()
    Q-->>W: seq
    W->>M: 插入 peer_messages(read_at=NULL)
    W-->>L: commit()
    L-->>C: Seq
```

1. MCP `peer_send` 把 `PeerMessage`（含 `message_id`、`task_id`、发送方、接收方、正文）与 `RequestMeta` 交给 `append_message`。
2. `append_message` 调 `write_tx` 开写事务。
3. 在事务里按 `task_id` 查 `tasks`，确认任务存在且不是终态；终态任务返回 `conflict`。
4. `tasks` 返回 `Task(state)`。
5. `append_message` 按 `message_id` 查 `peer_messages`；已存在且字段相同则走幂等返回，字段不同返回 `conflict`。
6. `peer_messages` 返回「无重复」。
7. `append_message` 调 `next_seq()` 为消息取号。
8. `seq_counter` 返回新 `seq`。
9. 用这个 `seq` 向 `peer_messages` 插入一行，`read_at = NULL`、`replied_at = NULL`。
10. `write_tx` 提交事务，把结果交回 `append_message`。
11. `append_message` 把 `Seq` 返回给 `peer_send`，供它唤醒收件箱等待者。

### 8.8 inbox

过程：一次取未读并标记已读；调用方：MCP `peer_inbox`；输入：`InboxQuery` 与 `RequestMeta`；输出：`InboxPage`。

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP peer_inbox
    participant L as inbox
    participant W as write_tx
    participant M as peer_messages

    C->>L: inbox(InboxQuery, meta, limit)
    L->>L: 校验 actor = recipient
    L->>W: begin_immediate()
    W->>M: SELECT 未读 ... LIMIT ?
    M-->>W: MessageRow[]
    W->>M: UPDATE read_at
    W->>M: count 剩余未读
    M-->>W: remaining
    W-->>L: commit()
    L->>L: 计算 next_seq
    L-->>C: InboxPage
```

1. MCP `peer_inbox` 把 `InboxQuery`、`RequestMeta` 与 `limit` 交给 `inbox`。
2. `inbox` 校验 `query.recipient` 等于 `meta.actor`；不等就返回 `denied`，不查库。
3. `inbox` 调 `write_tx` 开写事务，因为要标记已读。
4. 在事务里查 `peer_messages`：`recipient` 相等、`read_at IS NULL`、`seq > since_seq`，按 `seq` 升序取最多 `limit` 行。
5. `peer_messages` 返回 `MessageRow[]`。
6. 对本次返回的 `seq` 集合执行 `UPDATE`，把 `read_at` 设为当前时间；空结果时不更新。
7. 在同一个事务里统计剩余未读：`recipient` 相等、`read_at IS NULL`、`seq > max(since_seq, 本批最大 seq)`；没有消息时用 `since_seq`。
8. `peer_messages` 返回 `remaining`。
9. `write_tx` 提交事务，把消息行与剩余数交回 `inbox`。
10. `inbox` 计算 `next_seq = max(since_seq, 本次返回的最大 seq)`；没有消息时等于 `since_seq`。
11. `inbox` 把 `InboxPage(messages, next_seq, remaining)` 返回给 `peer_inbox`。

### 8.9 reply

过程：一次回复并闭环原请求；调用方：MCP `peer_reply`；输入：`MessageId`、正文、`RequestMeta`、`at`；输出：回复消息的 `Seq`。

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP peer_reply
    participant L as reply
    participant W as write_tx
    participant M as peer_messages
    participant Q as seq_counter

    C->>L: reply(message_id, body, meta, at)
    L->>W: begin_immediate()
    W->>M: 读原消息
    M-->>W: MessageRow
    W->>W: 校验 actor=recipient、kind=request、未回复
    W->>M: 标记 replied_at / reply_seq / reply_hash
    W->>Q: next_seq()
    Q-->>W: seq
    W->>M: 插入 reply 行
    W-->>L: commit()
    L-->>C: Seq
```

1. MCP `peer_reply` 把 `message_id`、回复正文、`RequestMeta` 与 `at` 交给 `reply`。
2. `reply` 调 `write_tx` 开写事务。
3. 在事务里按 `message_id` 读原消息。
4. `peer_messages` 返回 `MessageRow`。
5. `reply` 校验 `meta.actor` 等于原消息的 `recipient`、原消息 `kind = request`；若已回复，比较本次正文哈希与 `reply_hash`，相同则走幂等返回，不同则返回 `conflict`。
6. 校验通过后先标记原消息：`replied_at = at`、`reply_seq` 等新回复号（下一步取到后再回填）、`reply_hash = 正文哈希`。
7. `reply` 调 `next_seq()` 为回复消息取号。
8. `seq_counter` 返回新 `seq`。
9. 用这个 `seq` 向 `peer_messages` 插入回复行：`message_id = rep-{seq}`、`sender = meta.actor`、`recipient = 原 sender`、`kind = reply`、`refs` 含原 `message_id`，并把原消息的 `reply_seq` 回填为这个 `seq`。
10. `write_tx` 提交事务，把结果交回 `reply`。
11. `reply` 把回复消息的 `Seq` 返回给 `peer_reply`，供它唤醒原发送方。

### 8.10 append_event

过程：一次外部事件入库；调用方：事件入口；输入：类型、来源、任务号、载荷、发生时间、收到时间、`RequestMeta`；输出：`ExternalEvent`。

```mermaid
sequenceDiagram
    autonumber
    participant C as 事件入口
    participant L as append_event
    participant W as write_tx
    participant T as tasks
    participant Q as seq_counter
    participant E as external_events

    C->>L: append_event(type, source, task_id, payload, occurred_at, received_at, meta)
    L->>L: 计算 payload_hash，超限只留哈希
    L->>W: begin_immediate()
    W->>T: task_id 非空时校验任务
    T-->>W: 存在
    W->>Q: next_seq()
    Q-->>W: seq
    W->>E: 插入 external_events(event_id = evt-{seq}, occurred_at, received_at)
    W-->>L: commit()
    L-->>C: ExternalEvent(seq)
```

1. 事件入口把 `type`、`source`、`task_id`、`payload`、`occurred_at`、`received_at` 与 `RequestMeta` 交给 `append_event`。
2. `append_event` 用 5.5 的规范 JSON 计算 `payload_hash`；载荷超过 16 KiB 时只保留哈希，`payload` 置空，并在返回的 `ExternalEvent` 里保留 `payload_hash`，事件入口据此归档原文。
3. `append_event` 调 `write_tx` 开写事务。
4. 在事务里：`task_id` 非空时查 `tasks` 确认任务存在；不存在返回 `not_found`。
5. `tasks` 返回「存在」。
6. `append_event` 调 `next_seq()` 为事件取号。
7. `seq_counter` 返回新 `seq`。
8. 用这个 `seq` 向 `external_events` 插入一行，`event_id = evt-{seq}`，写入 `type`、`source`、`task_id`、`payload_hash`、`payload`、`occurred_at`、`received_at`。
9. `write_tx` 提交事务，把结果交回 `append_event`。
10. `append_event` 把 `ExternalEvent(seq, event_id, payload_hash, ...)` 返回给事件入口。

### 8.11 event_page

过程：一次按游标取事件；调用方：MCP `event_inbox`（无过滤时 `consume = True`）或 `event_list`（`consume = False`）；输入：`EventQuery`、`RequestMeta`、`consume`、`limit`；输出：`EventPage`。

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP event_inbox / event_list
    participant L as event_page
    participant W as write_tx
    participant E as external_events
    participant K as agent_event_cursors

    C->>L: event_page(EventQuery, meta, consume, limit)
    L->>W: begin_immediate()
    W->>E: SELECT ... WHERE types / task_id / source / seq LIMIT ? + 1
    E-->>W: EventRow[]
    W->>K: consume=true 且无过滤时推进游标
    K-->>W: last_seq
    W->>E: count 剩余匹配
    E-->>W: remaining
    W-->>L: commit()
    L->>L: 计算 next_seq
    L-->>C: EventPage
```

1. MCP `event_inbox` 或 `event_list` 把 `EventQuery`、`RequestMeta`、`consume` 与 `limit` 交给 `event_page`。
2. `event_page` 调 `write_tx` 开写事务；即使 `consume = False` 也用写事务，保证读与（可能的）游标推进在同一路径上，代价是事件查询不并发。
3. 在事务里按 `types`、`task_id`、`source`、`seq > since_seq` 过滤，按 `seq` 升序取 `limit + 1` 行。
4. `external_events` 返回最多 `limit + 1` 行。
5. 仅当 `consume = True` 且 `types` 为空、`task_id` 为 `None`、`source` 为 `None` 时，把 `agent_event_cursors` 中该 Agent 的行推进到 `max(现有 last_seq, 本次返回的最大 seq)`，并写 `updated_at`；没有行则插入一行。带过滤的查询不写游标。
6. `agent_event_cursors` 返回推进后的 `last_seq`。
7. 在同一个事务里统计过滤条件下 `seq > max(since_seq, 本批最大 seq)` 的剩余条数；没有事件时用 `since_seq`。
8. `external_events` 返回 `remaining`。
9. `write_tx` 提交事务，把事件行、`last_seq` 与剩余数交回 `event_page`。
10. `event_page` 计算 `next_seq = max(since_seq, 本次返回的最大 seq)`；没有事件时等于 `since_seq`。
11. `event_page` 把 `EventPage(events, next_seq, remaining)` 返回给调用方。

### 8.12 unread

过程：一次未读计数；调用方：MCP 工具面的 `inject_unread`；输入：`AgentId`；输出：`UnreadCounts`。

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP inject_unread
    participant L as unread
    participant R as read_tx
    participant M as peer_messages
    participant K as agent_event_cursors
    participant E as external_events

    C->>L: unread(agent_id)
    L->>R: begin_read()
    R->>M: count 未读 peer
    M-->>R: peer_count
    R->>K: 读事件游标
    K-->>R: last_seq
    R->>E: count seq > last_seq
    E-->>R: event_count
    R-->>L: end_read()
    L-->>C: UnreadCounts
```

1. MCP 工具面的 `inject_unread` 把 `agent_id` 交给 `unread`。
2. `unread` 借只读连接，开 `begin_read()` 读事务。
3. 在读事务里统计 `peer_messages`：`recipient = agent_id`、`read_at IS NULL`。
4. `peer_messages` 返回 `peer_count`。
5. 在同一个读事务里读 `agent_event_cursors` 的 `last_seq`；没有行视为 `0`。
6. `agent_event_cursors` 返回 `last_seq`。
7. 统计 `external_events` 中 `seq > last_seq` 的条数。
8. `external_events` 返回 `event_count`。
9. `read_tx` 结束读事务。
10. `unread` 把 `UnreadCounts(peer, event)` 返回给 `inject_unread`。

### 8.13 result

过程：一次结果读取；调用方：任务调度器（终态后组通知）或 MCP 工具面（`task.wait` 返回结果）；输入：`TaskId`；输出：`TaskResult | None`。

```mermaid
sequenceDiagram
    autonumber
    participant C as 调度器 / MCP task_wait
    participant L as result
    participant R as read_tx
    participant T as task_results

    C->>L: result(task_id)
    L->>R: begin_read()
    R->>T: SELECT summary, refs, usage WHERE task_id = ?
    T-->>R: ResultRow 或空
    R-->>L: end_read()
    L-->>C: TaskResult | None
```

1. 调用方（任务调度器在 `release_agent` 的 `done` 分支，或 MCP 工具面的 `task_wait` 在任务终态时）把 `task_id` 交给 `result`。
2. `result` 从只读连接池借连接，开 `begin_read()` 读事务。
3. 在读事务里按 `task_id` 查 `task_results` 一行，取 `summary`、`refs`、`usage`。
4. `task_results` 返回一行 `ResultRow`，或空结果。
5. `read_tx` 结束读事务，把行交回 `result`。
6. `result` 把行组装成 `TaskResult` 返回；空结果返回 `None`，由调用方自行决定是「还没交结果」还是「任务不存在」。

## 9. 处理流程

### 9.1 一次写请求的处理流程

```mermaid
flowchart TD
    A["收到写接口调用"] --> B{"参数、时间、配额合法？"}
    B -- 否 --> E1["invalid_argument，未开事务"]
    B -- 是 --> C["BEGIN IMMEDIATE"]
    C --> D{"目标行存在且状态允许？"}
    D -- 否 --> E2["ROLLBACK，返回 not_found / conflict / denied"]
    D -- 是 --> F{"唯一约束冲突？"}
    F -- 是 --> E2
    F -- 否 --> G["需要新行时 next_seq()"]
    G --> H["写 tasks / task_events / task_results / peer_messages / external_events / progress_events"]
    H --> I["COMMIT"]
    I --> J{"是任务状态迁移？"}
    J -- 是 --> K["emit AuditRecord(layer=hub)"]
    J -- 否 --> L["返回结果"]
    K --> L
```

`append_progress` 不走这条主流程：它只做参数与任务存在校验，然后把草稿入缓冲；真正的写入由 `flush_progress` 按 8.6 批量执行。其余写接口按上面的流程一次调用一个事务。

### 9.2 启动与恢复

```mermaid
flowchart TD
    A["open_db()"] --> B{"库文件存在？"}
    B -- 否 --> C["建目录与库、建表、user_version = 1"]
    B -- 是 --> D["quick_check"]
    D -- 失败 --> E["拒绝启动：unavailable，不删库重建"]
    D -- 通过 --> F{"user_version"}
    F -- 低于当前 --> G["先备份再按序迁移"]
    F -- 等于当前 --> H["打开写连接与只读连接"]
    F -- 高于当前 --> E
    G --> H
    H --> I["调度器调 unfinished()"]
    I --> J["返回 queued / running / blocked 任务"]
    J --> K["调度器决定：重派、置 failed 或置 cancelled"]
    K --> L["账本只执行 transition，不自行判定"]
```

### 9.3 维护与保留

```mermaid
flowchart TD
    A["maintain(now, ...)"] --> A2["flush_progress()"]
    A2 --> B["删 progress_events：at < now - 7d"]
    B --> C["删 peer_messages：read_at 非空且 < now - 30d"]
    C --> D["删 external_events：occurred_at < now - 30d"]
    D --> E{"full_check？"}
    E -- 是 --> F["PRAGMA integrity_check"]
    E -- 否 --> G["跳过全量检查"]
    F --> H["wal_checkpoint(TRUNCATE)"]
    G --> H
    H --> I["返回 MaintenanceReport"]
```

### 9.4 游标与未读规则

- **游标取本批最大值**，不取全局计数器：`next_seq = max(since_seq, 本批最大 seq)`。空批返回输入 `since_seq`，这样调用方不会跳过下一批；C4「`next_seq` 只增不减」由 `max` 保证。这是已定口径：游标代表「实际读到哪」，空批不前进，避免调用方把「全库水位前进」误判成「有新事件」；两种口径都不漏行，但不改成全局计数器。
- **剩余数按同一过滤条件算**：`remaining` 统计 `seq > next_seq` 且满足 `recipient` / `types` / `task_id` / `source` 的行，不是全库未读。
- **同侪未读按行标记**：`inbox` 取走即写 `read_at`，未读计数是 `read_at IS NULL` 的行数；不需要单独的游标表。
- **外部事件未读按 Agent 游标**：`agent_event_cursors.last_seq` 是「这个 Agent 看到的全局事件上界」，只有**不带** `types` / `task_id` / `source` 的 `event.inbox` 推进；带过滤的查询用调用方传的 `since_seq`，不写游标，`unread.event` 保持全量口径。这样不会因为先查一种类型或一个来源而跳过另一种历史事件。
- **长轮询不在这里**：账本不做等待与唤醒；MCP 工具面在空批之后挂起，事件或消息到达时由写入方拿到新 `seq` 去唤醒。账本只保证「新行一定拿到更大的 `seq`」。
- **投递语义是 at-most-once**：`inbox` 返回即标记、不带过滤的 `event.inbox` 返回即推进游标；提交后响应丢失，这一批不会重投。消息与事件是协作提示，不是权威状态；需要补信息时由任务重试或 lead 重新询问。带过滤的事件查询不写游标，响应丢失只会重复读、不会漏。
- **过滤与游标已定**：带过滤的事件读取是「游标由调用方自己用 `next_seq` 维护」，账本不替它记；如果将来需要按类型独立未读，再按（Agent，事件类型）拆游标，见 13.1 的事件游标决策。

## 10. 审计

账本只为**任务状态迁移**写审计，不为每次进度、消息、事件写入写审计；后者由各自的生产者按 `structure.md` 的审计表负责，避免同一次动作出现两条不同视角的记录。

| 字段 | 取值 |
| --- | --- |
| `layer` | `hub` |
| `kind` | `ledger.create` / `ledger.transition` / `ledger.complete` |
| `actor` | `meta.actor`（建任务时通常是 lead 侧工具面，迁移时是调度器或 `task_cancel`） |
| `target` | `ledger` |
| `task_id` | 本次迁移的任务号 |
| `trace_id` | `meta.trace_id`，与 MCP 工具面的 `tools/call` 记录可对上 |
| `direction` | `internal` |
| `method` | 接口名，如 `transition` |
| `args` | `{table, action, task_id, from_state, to_state, seq}`，不含任务正文 |
| `result` | `ok`（失败由调用方写） |
| `duration_ms` | 写事务从 `BEGIN IMMEDIATE` 到 `COMMIT` 的耗时 |

规则：

- 只在 `COMMIT` 成功后投递；投递失败不回滚业务写入，但审计日志会按自己的背压与兜底策略处理，账本不重试。
- 读接口（`task`、`result`、`events`、`page`、`progress`、`inbox`、`event_page`、`unread`、`unfinished`）不写审计，因此不带 `trace_id`；它们随调用方的 `tools/call` 记录留痕，账本不重复记。
- 调度器自己也会写 `layer = sched` 的派发记录；账本的 `layer = hub` 记录是「状态已落库」的视角，两者用同一个 `trace_id` 串起来，不互相替代。
- 审计里不出现 `goal`、`acceptance`、`summary`、`body` 等正文；需要正文时看任务结果或收件箱，不在审计里重复。
- 失败（`invalid_argument`、`conflict`、`denied`）不在这里写；MCP 工具面按每次 `tools/call` 写一条带错误码的记录，避免一次失败出现两条审计。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 状态机 | 5.7 的每条允许边都能走通；每条禁止边都返回 `conflict`；终态不能再迁移；`queued → queued` 不增加 `attempts` |
| C2 | 同一 `assignee` 已有 `running` 或 `blocked` 任务时，第二个 `transition(to = running)` 返回 `conflict`；索引在并发下仍生效 |
| 序号 | 事务回滚后 `seq` 不被消耗；并发追加时序号唯一且严格递增；保留期清理不回收序号 |
| 分页 | 同一 `updated_at` 的多行按 `task_id` 稳定排序；游标翻页不重不漏；非法游标返回 `invalid_argument` |
| 配额 | 8 KiB / 2 KiB / 16 KiB / 4 KiB / 32 项 / 200 条边界；超限返回 `invalid_argument`；`payload` 超限只留哈希 |
| 时间 | 非 UTC、无 `Z`、格式错、`deadline` 不晚于创建时间都被拒；`transition.at` 早于 `updated_at` 被拒 |
| 幂等 | 同一 `message_id` 重复入箱返回同一 `seq`；同一 `(message_id, body)` 重复回复返回同一 `seq`；`done` 上同一结果哈希返回首次事件、不同哈希返回 `conflict` |
| 收件箱 | `inbox` 返回与标记已读在同一事务；重复调用取下一批；`remaining` 与 `next_seq` 一致；`recipient` 与 `actor` 不一致返回 `denied` |
| 事件 | 不带过滤的 `event.inbox` 推进游标；带 `types` / `task_id` 的查询与 `event.list` 都不推进；`unread.event` 只在全局游标推进后下降 |
| 投递 | `inbox` 返回即标记、响应丢失不重投；不带过滤的 `event.inbox` 同样；带过滤查询不写游标、可重复读 |
| 进度批量 | `append_progress` 返回 `Ack` 时未落盘；满 1000 条或 200 ms 后由 `flush_progress` 一次提交；flush 后 `progress` 可见；崩溃丢最后一批；缓冲满背压不丢事件；关闭、维护、备份前先 flush |
| 迁移 | 旧版本库按序迁移；迁移前有 `VACUUM INTO` 备份；失败回滚并拒绝启动；`user_version` 高于当前拒绝启动；迁移后 `quick_check` 与关键查询通过 |
| 未读 | `unread` 的 `peer` 与 `event` 分别对应未读行与游标之后的行；没有游标视为 0 |
| 结果只读 | `result` 对未交结果的任务返回 `None`，对 `done` 返回与 `attach_result` 写入一致的字段；不写审计、不改状态；`unavailable` 与 `task` 一致 |
| 终态通知 | `sender = hub`、`recipient = lead`、`kind = inform` 的消息允许挂到终态任务上并返回 `Seq`；其它发送方/接收方组合挂终态任务仍返回 `conflict` |
| 恢复 | 用含 `queued` / `running` / `blocked` 的库启动，`unfinished` 全部列出；`open_db` 不自动改状态；`quick_check` 失败时拒绝启动 |
| 备份 | 用 SQLite 在线备份恢复到新文件后能正常打开；不提供审计重建接口 |
| 维护 | 保留期边界（刚过期、刚进保留期）；只删旁路行，不删任务与状态事件；检查点后 WAL 被截断 |
| 依赖 | 库不可写、磁盘满、只读文件时返回 `unavailable` 而不是抛裸异常；不留下半行 |
| 契约 | 每次成功迁移恰好一条审计；审计不含正文；`trace_id` 与调用方一致；DB 文件权限 `0600` |

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 的部件或链路 | 本文对应 |
| --- | --- |
| 任务账本的职责：落 SQLite、供重启恢复、只存当前状态 | 1、5、7.15 |
| 一次派活：建任务、写进度、交结果 | 7.1、7.3、7.7、8.1、8.3、8.6 |
| 一次派活：调度器终态后读结果并投递 lead | 7.17、8.13 |
| worker 之间通信：落消息、取未读、回复 | 7.9–7.11、8.7–8.9 |
| 订阅与直通：事件落库、按游标补取 | 7.12–7.14、8.10–8.12、9.4 |
| 状态、持久化与失败模式 | 5.4、5.7、9.2 |
| 审计日志：状态迁移留痕 | 10 |

### 12.2 与 top_design.md 的对应

| top_design 6.4 的接口 | 本文 | 说明 |
| --- | --- | --- |
| `create_task` | 7.1 | 增加 `meta`、`refs`、`at` |
| `transition` | 7.2 | 增加 `meta`、`assignee` |
| `attach_result` | 7.3 | 返回值从 `Ack` 改为 `TaskEvent`，增加 `meta`、`at` |
| `task` | 7.4 | 一致 |
| `result` | 7.17 | 新增只读接口；不存在或未交结果都返回 `None`，不写审计 |
| `events` | 7.5 | 增加 200 条上限 |
| `page` | 7.6 | 一致；`TaskFilter` 增加 `cursor`，`worker` 过滤对排队任务再匹配 `tasks.worker` |
| 未列：同侪消息 | 7.9–7.11 | 补齐 `append_message` / `inbox` / `reply` |
| 未列：外部事件 | 7.12–7.13 | 补齐 `append_event` / `event_page` |
| 未列：进度 | 7.7–7.8 | 补齐 `append_progress` / `progress` |
| 未列：未读与恢复 | 7.14–7.15 | 补齐 `unread` / `unfinished` |
| 未列：维护 | 7.16 | 补齐 `maintain` |
| `rebuild_from_audit` | — | 本文移除；灾备只靠 SQLite 备份，`top_design` 6.4 与 structure 已删掉该接口 |

### 12.3 函数覆盖表

| 函数 / 元素 | 出现的图或流程 |
| --- | --- |
| `create_task` | 8.1 |
| `transition` | 8.2 |
| `attach_result` | 8.3 |
| `task` / `events` | 8.4 |
| `result` | 8.13 |
| `page` | 8.5 |
| `append_progress` / `flush_progress` / `progress` | 8.6 |
| `append_message` | 8.7 |
| `inbox` | 8.8 |
| `reply` | 8.9 |
| `append_event` | 8.10 |
| `event_page` | 8.11 |
| `unread` | 8.12 |
| `unfinished` | 9.2 |
| `maintain` | 9.3 |
| `write_tx` / `read_tx` / `next_seq` | 8.1–8.12、9.1 |
| `serde` / `open_db` / `close` | 3（结构图）、9.2、5.4 |
| 审计日志 | 8.1–8.3、10 |
| 看板导出 / CLI | 看板走 5.1 的独立只读连接；CLI 走 8.5（`page`）与 9.3（`maintain`） |

### 12.4 与上游文档的差异

以下是本文与上游文档（`top_design.md`、`structure.md`、`spec.md`、`mcp_tool_surface.md`）的差异；已同步的标「已同步」，仍需上游 MR 跟进的标「待同步」，本文以账本的职责边界为准。

- **已同步：C2 的范围**：`top_design` C2 已改为「一个 `agent_id` 同时最多持有 1 个 `running` 或 `blocked` 任务」，与本文 5.7 一致；调度器的占用与释放也按此处理。
- **已同步：`result` 的落点**：`top_design` 6.4 已列 `result(task_id) -> TaskResult | None`；本文 7.17 / 8.13 给出明细。它只读、不写审计，与 `task` 的口径一致。
- **已同步：终态任务上的 lead 通知**：`top_design` 6.4 已注明 `hub → lead` 的 `inform` 通知允许挂在终态任务上；本文 7.9 的例外与之一致，其余同侪消息仍拒绝终态任务。
- **已同步：`ExternalEvent.received_at`**：`top_design` 5.20 已有 `received_at`；本文 5.2 的 `external_events` 增列、7.12 增参、8.10 写入都按它落库，值由事件入口给。
- **已同步：`EventQuery.source`**：`top_design` 5.21 已加 `source`；本文 7.13 / 8.11 的过滤、以及「只有不带 `types` / `task_id` / `source` 的 `event.inbox` 才推进游标」按它执行。
- **已同步：6.4 的 `meta` 与签名扩展**：top_design 6.4 已按本文补上 `create_task` / `transition` / `attach_result` / `append_progress` / `event_page` 等接口的 `meta`（以及 `refs` / `at` / `consume`），12.2 的对应表不需要再当差异处理。
- **已同步：`PeerDelivery` 的归属**：`mcp_tool_surface` 3.7 已改成「账本只返回 `Seq`，`delivered` / `queued` / `undeliverable` 由 MCP 工具面结合注册表与任务状态判定」，与本文 7.9 / 7.11 的返回类型一致；账本不知道 Agent 是否在线。
- **已同步：`attach_result` 的返回值**：`top_design` 6.4 已改成 `attach_result(result, meta, at) -> TaskEvent`，与本文 7.3 一致。
- **已同步且仍保持移除：`rebuild_from_audit`**：`top_design` 6.4 已删掉这个接口，structure 也已改成「账本从 SQLite 备份恢复，审计只做追溯」；本文 5.8 与 13.1 的结论不变——灾备只靠 SQLite 在线备份，审计不做状态重建。
- **已同步：`attempts` 的口径**：`top_design` 5.8 已改为「进入 `running` 的次数，派发重试由调度器 `dispatch_tries` 记」；本文 5.7 与之一致。
- **已同步：账本与审计的分工**：structure 的权限时序图已把审计写到独立的审计日志；本文明确账本只在任务状态迁移后投递摘要，权限决策的审计由 ACP 客户端直接写。
- **旧模型**：`spec.md` 里的房间、待办与 `waiting_reply` 已被 `structure.md` 的 `peer.*` 与六态状态机取代；本文只对齐 `structure.md` / `top_design.md`，不实现房间模型。

## 13. 未决问题

### 13.1 已决策

- **事件游标粒度（2026-12-12）**：一个 Agent 一条全局游标；只有不带 `types` / `task_id` / `source` 的 `event.inbox` 推进游标，带过滤的查询只按调用方传的 `since_seq` 返回、不写游标；`unread.event` 保持全量口径。理由：避免先查一种类型后跳过另一种类型的历史事件，同时不把游标表扩成按查询组合增长。需要按类型独立未读时再升级。
- **`next_seq` 口径（2026-12-12）**：保持「本批最大值与 `since_seq` 的较大者」，空批返回 `since_seq`，不改成全局计数器水位。理由：游标代表实际读到的位置，空批不前进，调用方不会误判有新事件；两种口径都不漏行。
- **幂等去重表落点（2026-12-12）**：留在 MCP 工具面的内存表，默认 24 小时，TTL 可配置；账本不实现通用去重。只缓存成功结果与确定性错误（`invalid_argument` / `conflict` / `denied`），不缓存 `unavailable` / `internal` / `timeout`；同一个 `client_request_id` 带不同参数返回 `conflict`。hub 重启后内存表丢失，窗口内重发 `task.assign` 可能建两个任务，这是已知风险；真出现时升级为在 `tasks` 上持久化 `(request_actor, client_request_id)` 唯一键。
- **`blocked` 占用 worker（2026-12-12）**：C2 覆盖 `running` 与 `blocked`；`blocked` 的 `assignee` 是当前持有者，回答后任务回 `queued` 时清空并释放。理由：等人期间保留上下文与占用一致，代价是 worker 等待期间不能接活；持有进程退出时由调度器改成 `queued` / `cancelled` 释放。
- **任务保留（2026-12-12）**：`tasks`、`task_events`、`task_results` 永不删除；只清理进度、已读消息与过期事件。理由：任务与状态事件是账本的状态权威，体量又小；先用监控看增长，真需要时再做归档，不提前引入归档查询。
- **灾备方式（2026-12-12）**：移除 `rebuild_from_audit`；账本损坏只从 SQLite 在线备份恢复，审计日志只做追溯，不做状态重建。理由：默认审计脱敏，重建只能得到任务骨架，保留一个半成品接口会制造错误预期；SQLite 在线备份能完整恢复。`top_design` 6.4 与 `structure.md` 的审计重放描述已删除。
- **备份方式（2026-12-12）**：每天用 `VACUUM INTO` 生成 `state/backup/hub-YYYYMMDD.db`，保留 30 天，备份后跑 `quick_check`；恢复时停 hub、清 WAL/SHM、替换 `hub.db`。理由：内置、一致、单文件，不依赖部署环境的快照能力。
- **进度批量（2026-12-12）**：`append_progress` 只入有界缓冲（1000 条 / 200 ms），由 `flush_progress` 批量提交，返回 `Ack` 不代表落盘；崩溃丢最后一批，关闭、维护、备份前先 flush。理由：进度是摘要不是权威记录，批量把每行一次 fsync 降到每批一次；合并留在账本内，ACP 客户端可以继续按 `session/update` 调用。
- **投递语义（2026-12-12）**：`inbox` 返回即标记、不带过滤的 `event.inbox` 返回即推进游标，接受 at-most-once；提交后响应丢失则这一批不重投。理由：与 `spec.md` 的「不重复投递」一致，消息与事件是协作提示、不是权威状态，丢了可由任务重试或 lead 重问补；改成确认机制会把重复处理引进来。
- **两处 refs（2026-12-12）**：`Task.refs` 与 `TaskResult.refs` 分开存；前者是建任务时的血缘/意图，后者是完成时的交付证据，不在 `attach_result` 时合并。理由：两者写入时间与角色不同，合并会失去「原因 vs 结果」的区分；需要一起看时扩读模型，不复制存储。
- **schema 迁移（2026-12-12）**：向前迁移 + 表重建；用 `user_version` 版本化；迁移前 `VACUUM INTO` 备份；每个迁移一个事务；失败回滚并停服恢复；不提供降级。理由：状态机与接口会演进，必须能改 CHECK/类型；只做加法会让约束永远改不动。
- **终态结果的读接口与通知例外（2026-12-13）**：新增只读 `result(task_id)`，并在 `append_message` 上给 `hub → lead` 的 `inform` 通知开终态例外。理由：终态通知必须携带最终状态与结果，只能在 `done` / `failed` / `cancelled` 之后生成；若不开口子，lead 永远收不到结果，或者只能收到「迁移前」的旧状态。代价：收件箱里会出现挂在终态任务上的消息，读侧要按 `refs` 里的 `task:<id>` 自行判断；这个例外只放宽这一种发送方/接收方组合，同侪消息的终态限制不变。

### 13.2 仍未决

暂无。12 项已全部在 13.1 决策；实现中若出现新问题，再补到本节。

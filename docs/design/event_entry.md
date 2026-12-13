# design spec：事件入口

> 组件级设计：把 [top_design.md](../top_design.md) 6.7 的 `ingest` 与 `wake` 细化到「一行报文长什么样、校验哪几步、落库用什么参数、唤醒按什么顺序、错了返回哪种错误」。
> 上游依赖：数据类型见 [top_design.md](../top_design.md) 第 3–5 节（`RawEvent` / `ExternalEvent` / `EventType` / `ExternalEvent.payload_hash` / `RequestMeta`）；部件职责见 [structure.md](../structure.md)「订阅与直通」与「每个框在做什么」；账本落库口径见 [task_ledger.md](task_ledger.md) 7.12 与 8.10；挂起与过滤口径见 [mcp_tool_surface.md](mcp_tool_surface.md) 3.12、8.12、10。
> 本文只写接口契约、运行时结构与行为边界，不含 Python 实现与 SQL 语句。

## 1. 职责与边界

事件入口（下称「入口」）是 hub 的外部信号接入口：把本机 Unix 域套接字（Unix domain socket，下称 socket）、命令行、定时器与文件监视这四类输入，统一校验、归一化成 `ExternalEvent`，写进任务账本，并唤醒在 MCP 工具面上挂起的 `event.inbox`。

负责：

- **接收**：socket 上收到一行 JSON、CLI 投递一行 JSON、定时器到点、被监视文件的签名变化 → 一个 `RawEvent` 与一条 `RequestMeta`；
- **校验**：来源白名单、`EventType`、`task_id`、`occurred_at`、载荷大小、帧大小 → 通过或 `ErrorEnvelope`；
- **归一化**：载荷规范 JSON 与 `payload_hash`、超限载荷落盘、`occurred_at` 与 `received_at`、事件草稿 → 可交给账本的事件字段；
- **落库**：调账本 `append_event` → `ExternalEvent`（含账本分配的 `event_id = evt-{seq}` 与 `seq`）；
- **唤醒**：落库成功后调装配层注入的 `wake(event)` 回调（回调就是 MCP 工具面的 `on_event(event)`）→ MCP 在自己的事件循环里把匹配的挂起项标记就绪（没有挂起项时是 no-op）；
- **去重**：外部系统短时重投在 TTL 内返回首次的 `ExternalEvent`，不新增事件行、不重复唤醒；
- **审计**：每条成功事件一条 `event.ingest`，每条被拒的帧/触发一条 `event.rejected`；
- **生命周期**：socket 文件的创建、权限与残留清理，后台线程启停，关闭时的队列排空。

不负责：

- **不监听 TCP 端口**：structure 的「零端口」约束覆盖入口；本地进程要投递就写 socket 文件，不走网络。MCP 的可选 HTTP 传输是工具面的事，与入口无关。
- **不判断订阅方在线**：入口不持有订阅者名单，也不查注册表；谁在等、等了什么由 MCP 工具面的挂起表记录。没有挂起项时 `wake` 直接 no-op。
- **不做过滤**：`types`、`task_id`、`source` 这些过滤条件属于 `event.inbox` 的查询语义，在 MCP 工具面做；入口只把整条事件广播出去。
- **不维护游标、不重投**：事件在账本里，订阅方按 `since_seq` 补取；入口不记谁读到哪，也不在唤醒失败后补发。
- **不推进任务状态机**：入口不建任务、不改任务状态、不校验任务是否终态；它只把 `task_id` 作为关联线索交给账本，任务不存在时报 `not_found`。
- **不解释载荷业务语义**：`payload` 对入口是不透明 JSON 对象；它不知道 CI 的 `status` 字段是什么意思，也不做字段映射。
- **不裁决权限**：来源白名单只回答「这个来源配置允许吗」，不回答「这个 Agent 能不能看」；后者在 MCP 工具面。
- **不持久化去重表、定时器与文件监视状态**：三者都在内存，hub 重启即空；去重窗口内重投可能多出一行，文件监视重启后以首次签名为基线、不补发历史变化。
- **不清理账本与归档（P0）**：账本的保留期由 `maintain` 负责；P0 的归档目录只写不删，P1 由本模块的维护任务按容量/时间清理（见 13.1）。

本模块守住的硬约束：**事件必须先由账本提交成功，才允许调用 `wake`；唤醒失败不回滚、不重投、不把已提交的事件改成失败。** 入口是事件的搬运工，不是第二个事件存储。

### 1.1 P0 部分：核心闭环

分级口径见 [p0_p1.md](p0_p1.md)：P0 是正常运行时完成「lead 派活 → worker 执行 → 交结果 → lead 汇总」闭环所必需的功能，并包含看板与审计；P1 是只在异常恢复、运维、升级或可选形态下才用到的功能。P0 不得依赖任何 P1 能力。

| 能力 / 机制 | 对应章节或接口 | P0 说明 |
| --- | --- | --- |
| Unix socket 接入：`socket_server` 建 socket 文件与限并发、`handle_conn` 一连接一帧、`parse_frame` 做帧大小与 JSON 结构校验 | 7.1 | 外部系统与 CLI 的唯一投递通道；绑 `state/run/events.sock`（目录 `0700`、文件 `0600`），只接受与 hub 同 uid 的连接，不监听 TCP 端口。 |
| 命令行入口 `cli_event`：参数解析、标准输入本地校验、socket 路径发现与退出码 0/2/3/4/5/6 | 7.2 | 运维脚本与外部系统的最小投递面；本地错误在连 hub 前就退出 2，hub 拒绝映射为 4，不可达为 3。 |
| 校验 `validate_raw`：来源白名单、`EventType`、`task_id` 存在性、`occurred_at`、配额 | 5.5、5.6 | P0 在 socket 与 CLI 两条路径上全部执行；拒绝只返回 5.6 已定义的错误码，不发明新码。 |
| 归一化 `normalize`：规范 JSON、`payload_hash`、`occurred_at` / `received_at` | 4.11、5.5 | `received_at` 只取一次，`occurred_at` 缺省等于它；两者都交给账本原样落库，入口不改写。 |
| 超限载荷归档 `archive_oversize`：规范 JSON 超过 16 KiB 时写 `state/events/oversize/<sha256>.json`，账本只留 `payload_hash` 与 `payload = None` | 5.5、9.1 | P0 必须实现写盘与同 hash 复用，否则 socket/CLI 的大载荷路径无法落库；归档失败按 `unavailable` 拒绝，且发生在写账本之前。 |
| 去重 `dedup_lookup` / `dedup_remember`：键 `(source, type, task_id, payload_hash)`，TTL 300 秒、容量 1024 | 5.3 | 只对 socket 与 CLI 的外部重投生效；命中返回首次 `ExternalEvent`，不写账本、不唤醒、不写审计。 |
| `submit` 与有界队列 `event_queue`：容量 256、单消费者 `ingest`、外部来源 `put_nowait` 满即回 `unavailable` | 5.4、8.1 | 保证落库顺序等于入队顺序；账本慢时队列变满是有意设计，入口不绕开账本写临时存储。 |
| 账本落库：调 `append_event` 写 `external_events`，`seq` 与 `event_id = evt-{seq}` 由账本分配 | 5.2、8.1 | 事件必须先提交成功才允许唤醒；入口不自行编号、不建自己的事件表。 |
| 唤醒 `wake`：落库后同步调装配层注入的 `on_event`，失败只记日志与审计 `wake_result` | 7.5 | 唤醒是通知不是消费；失败不回滚、不重投，订阅方按 `since_seq` 补取。 |
| 审计 `event.ingest` / `event.rejected`：成功一条覆盖接收、归一化、落库、唤醒四段；拒绝一条带 `args.stage` | 10 | 看板与审计按用户口径整体属 P0；去重命中不写审计，只记应用日志。 |
| 事件状态机与硬约束：`received → validated → deduped / normalized → persisted → woken / wake_failed`，失败进 `rejected` | 5.8 | 先提交后唤醒、入口不产生 `seq` / `event_id`、`received_at` 只写一次等约束在 P0 全部成立。 |
| 启动装配与关闭 `bootstrap` / `close`：校验配置、注入 wake 回调、起 `ingest` 工作线程、最后绑 socket；关闭停 accept、排空队列不超过 `shutdown_drain_s`、未处理请求回 `unavailable` | 5.7、9.2、6.2 | 启动失败按相反顺序回滚，不静默降级；正常关闭删除 socket 文件，不留半条已入队请求。P0 只起 `ingest`，两个触发线程留给 P1。 |
| 身份与权限：只接受同 uid 连接、`meta.actor` 与 `trace_id` 由入口生成、不向 Agent 暴露 `event.ingest` 工具 | 6.1 | `source` 不可信，白名单只代表配置接受；真正的身份边界是 socket 的 uid 与文件权限。 |
| 承载上限：帧 64 KiB、载荷 16 KiB、来源 64 B、并发连接 8、队列 256、去重 1024 | 5.5 | P0 按 5.5 的表逐项执行，超限行为（拒绝、归档、淘汰）不因 P1 缺失而改变；定时器与监视的条目上限、`interval_s` / `debounce_ms` 校验一并留给 P1。 |
| 错误映射与回执：四个来源共用的错误码集合；socket 一行 JSON 回执、CLI 退出码 | 5.6 | `conflict` 在入口没有触发点，`wake` 没有错误通道；回执只表示已落库，不表示订阅方已消费。 |
| 重启语义：已落库事件不丢、订阅方按 `since_seq` 补取；未入队请求与去重窗口随进程消失 | 5.1、5.7 | P0 明确不做队列重放；这是可接受的降级，不依赖任何 P1 能力。 |

只实现 P0 时本模块仍是一个完整可用的外部事件入口：socket 与 CLI 两条投递路径、校验、归一化（含超过 16 KiB 的归档写盘）、去重、账本落库、`wake` 与审计都在，配置 `[events].enabled = true` 且 `timers = ()`、`watches = ()` 时可正常启动，`enabled = false` 时只不建 socket、不启线程而事件读取仍走账本，`event.inbox` 的长轮询由 MCP 侧按 `on_event` 唤醒，账本与看板读取不受影响。定时器与文件监视两个来源不存在，`[events].timers` / `watches` 非空时按 5.7「要么完整可用、要么不启动」直接拒绝启动，不静默忽略，也不降级成别的来源。崩溃残留的 socket 文件不会自动清理，需要人工删除；正常关闭仍会 `unlink`，第二个 hub 仍会因 `bind` 失败而拒绝启动。去重表与队列都在内存，重启后为空；已落库事件不丢，订阅方按 `since_seq` 补取。备份、恢复、schema 迁移、账本保留期清理与超限归档清理都不在本模块的 P0：备份恢复与迁移归任务账本（账本的 5.8 / 5.9），保留期清理由 `task_ledger.maintain` 负责；归档清理是 P1 的本模块维护任务，P0 只写不删。

P0 跨模块依赖：`task_ledger.task`（`task_id` 非空时查任务存在性，见 5.2）、`task_ledger.append_event`（落库并分配 `seq` / `event_id`）、`mcp_tool_surface.on_event`（经装配层 `set_wake_callback` 注入为 `wake` 回调）、`audit_log.emit`（`event.ingest` / `event.rejected`）。不依赖注册表、调度器、ACP 与看板；`domain` / `errors` 只取类型与错误码，不算接口。

P0 为 P1 预留的边界：`IngestRequest.transport` 的 `timer` / `fs` 取值、`EventConfig.timers` / `watches` / `watch_poll_s` 字段与 `TimerSpec` / `TimerState` / `WatchSpec` / `WatchState` 类型都已在第 4 节定义，P0 只是不装载非空值、不启动两个触发线程。`submit` 已按来源分两条背压路径（5.4），P0 只实现外部 `put_nowait` 分支，内部 `put(timeout=1s)` 循环由 P1 填，签名不变。`bootstrap` / `close` 的线程清单（5.7、9.2）按「触发线程可为零」设计，P1 只增加 `timer_loop` / `watch_loop` 的启停，不改队列、账本与 `wake` 接口。socket 残留探测挂在 `bind` 之前（5.7），P1 在此处插入 `stat` 与 200 ms `connect` 判断，不改 `bind` 之后的启动顺序。错误码集合（5.6）与审计的 `transport` / `direction = internal` 字段（10）已含 P1 需要的取值，P1 不新增错误码。

### 1.2 P1 部分：非核心功能

| 能力 / 机制 | 对应章节或接口 | 延后理由与 P0 降级 |
| --- | --- | --- |
| 定时器来源：`timer_loop` / `timer_heap`、`TimerSpec` / `TimerState`，固定频率、`missed` 合并、启动不补发、`interval_s` 1..86400、最多 32 个 | 7.3、4.6、4.7、8.3 | 只在需要周期性触发时才用到，外部系统可用 cron 或 webhook 经 socket/CLI 投递同一事件；P0 下 `[events].timers` 必须为空元组，非空按 5.7 拒绝启动，`timer_loop` 与堆都不存在。 |
| 文件监视来源：`watch_loop` / `watch_state`、`WatchSpec` / `WatchState`，1 秒轮询、`debounce_ms` 去抖、大于 1 MiB 不读内容、首轮只建基线 | 7.4、4.8、4.9、8.4 | 只在需要把本机文件变化变成事件时用到，P0 可由脚本用 CLI 投递；P0 下 `[events].watches` 必须为空，非空拒绝启动，不启线程、不留监视状态。 |
| 内部来源的阻塞背压：`put(timeout=1s)` 循环直到入队或关闭 | 5.4、8.3、8.4 | P0 只有外部来源，统一 `put_nowait` 加满即回 `unavailable`；没有「丢了补不回来」的内部触发，就不需要阻塞分支。 |
| 崩溃残留 socket 的探测与自动清理：`bind` 前 `stat` 加 200 ms `connect` 区分活 socket 与崩溃残留 | 5.7、9.2 | P0 只保证正常关闭 `unlink` 与 `bind` 失败拒绝启动（单实例安全边界仍成立），崩溃残留需人工删除；「下次启动自动清理」是 P1 的承诺。 |
| 超限载荷归档目录的清理 | 5.5、5.2、13.1 | P1 由本模块的维护任务按 `[events].archive_retention_days` 与容量双阈值清理；P0 的归档只增不减，需人工清理，但落库与订阅方按 `payload_hash` 取回原文的能力不受影响。 |
| 去重表跨重启持久化 | 5.3、13.2 | 13.2 未决；P0 用内存表，重启窗口内重投会多出一行，订阅方需容忍内容重复；P1 才考虑账本唯一键方案。 |
| 配置热重载（`timers` / `watches` / `sources`） | 2、5.1、13.2 | 13.2 未决且当前倾向不做；P0 启动读一次、运行期只读，改监视项或来源白名单要重启 hub。 |
| 多实例发现、批量帧与唤醒公平性 | 5.8、13.2 | 均为 13.2 未决；P0 用 `--socket` 手工指定实例、一连接一帧、挂起项先到先得，不影响 socket/CLI 投递与 `wake` 的正确性。 |
| 保留期清理、备份恢复与 schema 迁移（归属任务账本） | 5.2 | 事件入口只追加 `external_events`，这些能力由 `task_ledger.maintain` 与账本的 5.8 / 5.9 负责，在账本文档里归 P1；本模块不提供实现，也不引入独立的备份或迁移路径。 |

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用什么 | 方向 | 说明 |
| --- | --- | --- | --- |
| 外部系统 / 运维脚本 | socket 一行 JSON，或 `alpaca_agent_hub event` 命令行 | 同步请求/响应 | 外部只拿到受理回执；回执失败不等于事件一定没落库（见 5.4） |
| `socket_server` / 定时器 / 文件监视 | `submit(raw, meta)` | 进程内同步入队 | 入队成功才拿到 future；外部来源队列满即拒绝，内部来源阻塞重试 |
| `submit` → `ingest` | 有界队列 `event_queue` | 单向数据流 | 单消费者串行处理，保证落库顺序与入队顺序一致 |
| `ingest` → `validate_raw` / `normalize` | 纯函数调用 | 同步 | 校验与归一化不改外部状态；超限归档是唯一副作用 |
| `ingest` → 任务账本 | `append_event(type, source, task_id, payload, occurred_at, received_at, meta)` | 同步调用 | 账本分配 `seq` 与 `event_id`；失败返回 `unavailable` / `internal` |
| `ingest` → `wake` | `wake(event)` | 同步通知 | 落库提交之后调用；失败只记应用日志与审计字段，不向上抛 |
| `wake` → MCP 工具面 | `on_event(event)` | 回调，同步 | 装配层在启动时把 MCP 的 `on_event` 注入为入口的 `wake` 回调；MCP 在自己的事件循环里按挂起项的 `filter` 匹配，入口不传过滤条件 |
| 装配层 → 入口 | `set_wake_callback(cb)` | 启动时一次性注入 | `cb` 就是 MCP 的 `on_event`；入口不要求 MCP 提供注册接口，也不 import `mcp_server` |
| 入口 → 审计日志 | `emit(AuditRecord)` | 入队即返回 | 审计背压与失败处理沿用 structure.md「审计日志」一节的统一策略 |
| 入口 → 配置 | 读 `[events]` | 启动时一次 | 运行期不重载；改定时器或监视项要重启 hub |

入口自身只依赖五样东西：标准库的 socket / threading / queue / heapq / 文件系统、任务账本的 `append_event`、审计日志的投递接口、装配层注入的 wake 回调（MCP 的 `on_event`）、`domain` 与 `errors` 里的类型与错误码。

它**不** import `acp`、`mcp_server`、`hub.registry`、`hub.scheduler`、`gui`：

- 不 import `mcp_server`：唤醒靠注入的回调，避免 `hub` 包反向依赖协议层（见 `spec.md` 的分层规则）；
- 不 import 注册表与调度器：入口不判断谁在线、不碰任务状态；
- 不 import ACP：外部事件不是轮次事件，两者不交叉；
- 不 import 看板：看板从账本与注册表旁路读，入口不为它开接口。

## 3. 设计结构

图中的箭头表示数据流，标注的是流过去的数据；返回数据沿原边反向流动，只画一次。分区按「两个接口 + 三个来源」：`ingest` 与 `wake` 各一个执行区；socket/CLI 接入、定时器、文件监视各一个来源区。**公共的校验、去重、归一化、超限归档不分区**，画在区外被所有来源共用；队列、去重表、账本、挂起表、审计日志作为共享资源也画在区外。CLI 是 hub 外的一个进程，只把 `cli_event` 画成输入来源；装配层的 `bootstrap / close` 也不分区，它的流程只画在 9.2。

```mermaid
flowchart TB
    EXT["外部系统<br/>webhook / CI 回调"]
    CLI["cli_event<br/>alpaca_agent_hub event"]
    CFG["启动配置<br/>[events] sources / timers / watches"]

    subgraph Z_SOCK["socket 接入区（外部推送，含 CLI）"]
        SOCK["socket_server<br/>绑定 0600、accept、限并发"]
        CONN["handle_conn<br/>读一行、等 future、回执"]
        PARSE["parse_frame<br/>JSON 与 64 KiB 校验"]
    end
    subgraph Z_TIMER["定时器区"]
        TLOOP["timer_loop<br/>堆取到期项、补 missed"]
        THEAP["timer_heap<br/>按到期时间排序"]
    end
    subgraph Z_WATCH["文件监视区"]
        WLOOP["watch_loop<br/>轮询签名、去抖"]
        WSTATE["watch_state<br/>上次签名与待发标记"]
        FS["被监视文件<br/>mtime / size / inode"]
    end
    subgraph Z_ING["ingest 执行区"]
        SUB["submit<br/>入队并返回 future"]
        ING["ingest<br/>串行消费并编排"]
    end
    subgraph Z_WAKE["wake 执行区"]
        WK["wake<br/>把事件广播给挂起表"]
    end

    VAL["validate_raw<br/>来源、类型、时间、任务号与配额"]
    DL["dedup_lookup<br/>查外部重投"]
    DR["dedup_remember<br/>登记首次事件"]
    NRM["normalize<br/>规范 JSON、hash、occurred_at"]
    ARC["archive_oversize<br/>超限原文写盘"]

    Q["event_queue<br/>有界 256"]
    DEDT["dedup_table<br/>TTL 300 s / 1024 条"]
    K["任务账本<br/>external_events"]
    MCP["MCP 工具面<br/>按 filter 匹配"]
    SUS["挂起表<br/>PendingPoll(kind=event)"]
    SUBSCRIBER["订阅方 worker<br/>event.inbox 长轮询"]
    AUD["审计日志<br/>layer=event"]
    BOOT["bootstrap / close<br/>注册回调、启停线程、清 socket"]

    EXT -- "一行 JSON" --> SOCK
    SOCK -- "一行回执" --> EXT
    CLI -- "一行 JSON" --> SOCK
    SOCK -- "一行回执" --> CLI
    CFG -- "socket 路径与权限" --> SOCK
    CFG -- "来源白名单" --> VAL
    CFG -- "TimerSpec" --> TLOOP
    CFG -- "WatchSpec" --> WLOOP
    SOCK -- "conn" --> CONN
    CONN -- "raw_line" --> PARSE
    PARSE -- "RawEvent + RequestMeta" --> CONN
    PARSE -- "坏帧摘要" --> AUD
    CONN -- "submit(raw, meta)" --> SUB
    SUB -- "future" --> CONN
    CONN -- "response" --> SOCK
    SUB -- "IngestRequest" --> Q
    Q -- "已入队" --> SUB
    Q -- "IngestRequest" --> ING
    ING -- "RawEvent + meta" --> VAL
    VAL -- "通过 / ErrorEnvelope" --> ING
    VAL -- "task_id" --> K
    K -- "存在 / not_found" --> VAL
    ING -- "RawEvent" --> NRM
    NRM -- "NormalizedEvent" --> ING
    NRM -- "超限原文" --> ARC
    ARC -- "归档路径" --> NRM
    ING -- "DedupKey" --> DL
    DL -- "已有事件 / 未命中" --> ING
    DL -- "key" --> DEDT
    DEDT -- "DedupEntry / None" --> DL
    ING -- "key + ExternalEvent" --> DR
    DR -- "key" --> DEDT
    ING -- "事件字段 + received_at" --> K
    K -- "ExternalEvent" --> ING
    ING -- "ExternalEvent" --> WK
    WK -- "on_event(event)" --> MCP
    MCP -- "woken 数" --> WK
    MCP -- "取挂起项" --> SUS
    SUS -- "PendingPoll 列表" --> MCP
    SUBSCRIBER -- "event.inbox" --> MCP
    MCP -- "EventPage" --> SUBSCRIBER
    MCP -- "读事件" --> K
    K -- "EventPage" --> MCP
    ING -- "AuditRecord" --> AUD
    BOOT -- "注入 on_event 回调" --> MCP
    BOOT -- "绑定 / 清理 socket" --> SOCK
    BOOT -- "启动 / 停止工作线程" --> ING
    BOOT -- "启动 / 停止触发线程" --> TLOOP
    BOOT -- "启动 / 停止触发线程" --> WLOOP
    TLOOP -- "peek_next / push" --> THEAP
    THEAP -- "(due, TimerSpec)" --> TLOOP
    TLOOP -- "RawEvent(timer)" --> SUB
    SUB -- "future" --> TLOOP
    WLOOP -- "stat(path)" --> FS
    FS -- "签名或 ENOENT" --> WLOOP
    WLOOP -- "compare / commit" --> WSTATE
    WSTATE -- "changed / stable" --> WLOOP
    WLOOP -- "RawEvent(file_changed)" --> SUB
    SUB -- "future" --> WLOOP
```

函数清单：

| 函数 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `socket_server` | 建 socket 文件、限并发、accept 后交给 `handle_conn` | 配置、关闭信号 | 连接 |
| `handle_conn` | 每连接一个线程：读一行、入队、等结果、写回执 | 连接 | 响应 |
| `parse_frame` | 帧大小与 JSON 结构校验，生成 `RawEvent` 与 `RequestMeta` | 原始字节 | `RawEvent` 或 `invalid_argument` |
| `submit` | 把请求放进有界队列，返回 future | `RawEvent`、`RequestMeta`、transport | future 或 `unavailable` |
| `ingest` | 队列消费者：校验、去重、归一化、落库、唤醒、审计 | `RawEvent`、`RequestMeta` | `ExternalEvent` |
| `validate_raw` | 来源白名单、类型、时间、任务存在性、配额 | `RawEvent`、`RequestMeta` | 规范字段或 `ErrorEnvelope` |
| `dedup_lookup` | 按 `(source, type, task_id, payload_hash)` 查短时去重表 | `DedupKey` | 首次的 `ExternalEvent` 或未命中 |
| `dedup_remember` | 把首次落库的事件登记进去重表 | `DedupKey`、`ExternalEvent` | 无 |
| `normalize` | 规范 JSON、算 `payload_hash`、决定是否归档、定 `occurred_at` / `received_at` | `RawEvent`、`RequestMeta` | `NormalizedEvent` |
| `archive_oversize` | 超限载荷按 `sha256` 落到状态目录 | 原始载荷、hash | 归档路径 |
| `wake` | 把事件广播给 MCP 工具面，失败只记日志 | `ExternalEvent` | 无 |
| `timer_loop` | 从堆取到期项、组事件、重新排期 | `TimerState` 堆 | `RawEvent` |
| `watch_loop` | 轮询文件签名、去抖、组事件 | `WatchState` | `RawEvent` |
| `set_wake_callback` | 启动时把 MCP 的 `on_event` 注入为 `wake` 回调 | 回调 | 无 |
| `close` | 停 accept、排空队列、停线程、删 socket 文件 | 截止时间 | 无 |

调用规则（设计约束）：

- **外部来源与内部来源走两条背压路径**：socket/CLI 用 `put_nowait`，队列满立即回 `unavailable`；定时器/文件监视用 `put(timeout=1s)` 循环，直到入队或关闭。外部请求可以被调用方重试，内部触发丢了就补不回来，所以前者拒绝、后者阻塞。
- **`ingest` 只有一个消费者线程**：所有落库串行，`seq` 的顺序就是入队顺序；不并发调 `append_event`。
- **`wake` 只在账本提交之后调用**，且必须在一次同步调用内返回；它不得查账本、不得组装 `EventPage`、不得等订阅方，只把整条事件交给注入的 `on_event`。入口只保证「已提交并已交给 MCP」，匹配与唤醒由 MCP 在自己的事件循环里完成，入口不等待唤醒结果。
- **超限归档在落库之前**：先写归档文件、再写账本；归档失败等价于归一化失败，返回 `unavailable`，不入库。账本失败留下的归档文件是无害的（内容寻址，可被后一次同内容事件复用）。
- **审计在唤醒之后投递**：一条成功记录覆盖接收、归一化、落库、唤醒四段；审计投递失败不回滚已提交的事件。
- **`bootstrap / close` 是唯一改线程与 socket 文件的地方**：`ingest`、`wake`、`timer_loop`、`watch_loop` 都不自行创建或销毁线程。

## 4. 运行时的数据结构

### 4.1 EventConfig

启动时从 `configs/agents.toml` 的 `[events]` 段装载，运行期只读。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `enabled` | `bool` | 是否启用事件入口；关闭时不建 socket、不启定时器与监视 | `True` |
| `socket_path` | `str` | socket 文件路径，相对路径按 hub 工作目录解析 | `"state/run/events.sock"` |
| `socket_mode` | `int` | socket 文件权限 | `0o600` |
| `max_connections` | `int` | 同时处理的连接上限，1..32 | `8` |
| `queue_size` | `int` | `event_queue` 容量，16..4096 | `256` |
| `ingest_timeout_s` | `int` | 连接等待落库结果的秒数，1..30 | `5` |
| `frame_limit_bytes` | `int` | 单行帧上限，固定 64 KiB | `65536` |
| `payload_limit_bytes` | `int` | 载荷上限，固定 16 KiB | `16384` |
| `oversize_dir` | `str` | 超限载荷归档目录 | `"state/events/oversize"` |
| `dedup_ttl_s` | `int` | 去重窗口秒数，0 表示关闭去重 | `300` |
| `dedup_capacity` | `int` | 去重表最大条数，64..8192 | `1024` |
| `sources` | `tuple[str, ...]` | 允许的来源白名单；空元组表示全部拒绝 | `("gitea", "ci", "timer", "fs", "cli", "external")` |
| `timers` | `tuple[TimerSpec, ...]` | 定时器定义，最多 32 个 | `()` |
| `watches` | `tuple[WatchSpec, ...]` | 文件监视定义，最多 32 个 | `()` |
| `watch_poll_s` | `int` | 文件轮询间隔秒数，1..60 | `1` |
| `wake_slow_ms` | `int` | `wake` 超过该耗时记一条慢日志 | `200` |
| `shutdown_drain_s` | `int` | 关闭时排空队列的截止秒数，1..30 | `5` |

### 4.2 IngestRequest

队列里的一条请求；由 `submit` 构造，由 `ingest` 消费。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `raw` | `RawEvent` | 原始事件字段 | 无 |
| `meta` | `RequestMeta` | `trace_id` 与 `actor`；`actor` 由入口按来源生成 | 无 |
| `transport` | `str` | `socket` / `cli` / `timer` / `fs`，只进审计与错误详情 | 无 |
| `submitted_at` | `Timestamp` | 入队时间，用于算排队耗时 | 无 |
| `future` | `Future[ExternalEvent]` | 调用方等待的结果；失败以携带 `ErrorEnvelope` 的异常完成，内部来源只记日志不阻塞 | 无 |

### 4.3 IngestOutcome

一次 `ingest` 在内部回执层的封装，供 socket 回执与内部日志使用；对外接口仍按 7.1 返回 `ExternalEvent`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 是否落库成功 | 无 |
| `event` | `ExternalEvent \| None` | 成功时的事件；去重命中时是首次事件 | `None` |
| `error` | `ErrorEnvelope \| None` | 失败原因 | `None` |
| `dedup_hit` | `bool` | 是否命中去重表 | `False` |
| `queued_ms` | `int` | 从 `submitted_at` 到开始处理 | `0` |
| `elapsed_ms` | `int` | 从开始处理到返回 | `0` |

### 4.4 DedupKey

外部重投的判定键；四个字段都参与，任一不同都算新事件。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `source` | `str` | 来源标识 | 无 |
| `type` | `EventType` | 事件类型 | 无 |
| `task_id` | `TaskId \| None` | 关联任务 | `None` |
| `payload_hash` | `Sha256` | 规范 JSON 的摘要 | 无 |

### 4.5 DedupEntry

去重表的一行，只存首次落库的完整事件，供重投直接返回。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `key` | `DedupKey` | 判定键 | 无 |
| `event` | `ExternalEvent` | 首次返回给调用方的事件 | 无 |
| `expires_at` | `float` | 单调时钟上的过期点 | 无 |

### 4.6 TimerSpec

配置里的一个定时器；到点后由 `timer_loop` 生成事件。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `name` | `str` | 定时器名，进事件载荷与审计 | 无 |
| `interval_s` | `int` | 触发间隔秒数，1..86400 | 无 |
| `payload` | `dict[str, object]` | 自定义载荷，放在事件的 `payload.data` 下 | `{}` |
| `task_id` | `TaskId \| None` | 关联任务，可空 | `None` |
| `enabled` | `bool` | 是否启用 | `True` |

### 4.7 TimerState

堆里的一项；`next_due` 用单调时钟，避免系统时间回拨影响排期。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `spec` | `TimerSpec` | 定时器定义 | 无 |
| `next_due` | `float` | 下一次到点的单调时间 | 无 |
| `last_scheduled_at` | `Timestamp` | 上一次计划触发时间，用于算 `missed` | 无 |
| `missed` | `int` | 上次排期以来被合并的触发次数 | `0` |

### 4.8 WatchSpec

配置里的一个文件监视项。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `name` | `str` | 监视项名，进事件载荷与审计 | 无 |
| `path` | `str` | 被监视文件路径，相对路径按 hub 工作目录解析 | 无 |
| `debounce_ms` | `int` | 稳定判定的去抖窗口，100..10000 | `500` |
| `task_id` | `TaskId \| None` | 关联任务，可空 | `None` |
| `enabled` | `bool` | 是否启用 | `True` |

### 4.9 WatchState

一个监视项的运行时状态；重启后全部为空。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `spec` | `WatchSpec` | 监视定义 | 无 |
| `signature` | `tuple[int, int, int] \| None` | 上次 `(mtime_ns, size, inode)`；文件不存在为 `None` | `None` |
| `baseline_ready` | `bool` | 是否已取过启动基线；未取基线时不发事件 | `False` |
| `pending_since` | `float \| None` | 首次看到变化的单调时间，用于去抖 | `None` |
| `last_emitted` | `tuple[int, int, int] \| None` | 上次发过事件的签名，避免同签名重复发 | `None` |
| `next_poll` | `float` | 下一次轮询的单调时间 | 无 |

### 4.10 ExternalEvent（补充）

`ExternalEvent` 的字段见 top_design 5.20，本文只补一个：`received_at: Timestamp`。它是入口收到事件的时刻，由入口取当前时间，与源头给的 `occurred_at` 分开；订阅方据此判断「这条是刚推的还是补发的」。`received_at` 由入口传给账本并落库到 `external_events.received_at`（见 5.2 与 task_ledger 7.12），`event.list` 原样返回；top_design 5.20 已同步该字段。

### 4.11 NormalizedEvent

`normalize` 的产物，还没有 `event_id` 与 `seq`；它只在入口进程内流转，不跨接口。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `type` | `EventType` | 校验后的事件类型 | 无 |
| `source` | `str` | 校验后的来源标识 | 无 |
| `task_id` | `TaskId \| None` | 校验后的关联任务 | `None` |
| `payload_hash` | `Sha256` | 规范 JSON 的摘要 | 无 |
| `payload` | `dict[str, object] \| None` | 载荷本身；超限归档后为 `None` | `None` |
| `occurred_at` | `Timestamp` | 事件发生时间；缺省时等于 `received_at` | 无 |
| `received_at` | `Timestamp` | 入口收到时间，只取一次 | 无 |
| `oversized` | `bool` | 是否走了超限归档 | `False` |

`NormalizedEvent` 与 `ExternalEvent` 的差别只有两个：没有账本分配的 `event_id` / `seq`，多一个 `oversized` 标记；落库时这两个字段由账本补齐，`oversized` 不落库，只进审计的 `args.oversize`。

## 5. 契约

### 5.1 存储形态与生命周期

- **权威存储是账本**：入口不保存事件副本、不建自己的事件表。成功返回的 `ExternalEvent` 来自账本的 `append_event`，入口只在去重窗口内保留最近事件的一个引用。
- **内存状态**：`event_queue`（有界队列）、`dedup_table`（去重窗口）、`timer_heap` / `watch_state`（触发状态）、`wake_callback`（注入的回调）、线程与关闭标志。这些都不落盘。
- **磁盘状态**：socket 文件（`state/run/events.sock`，目录 `0700`、文件 `0600`）与超限载荷归档（`state/events/oversize/<sha256>.json`，`0600`）。socket 文件在正常关闭时删除；崩溃留下的残留由下次启动清理。
- **生命周期**：`bootstrap` 装配配置 → 注册 wake 回调 → 起工作线程 → 起触发线程 → 绑 socket → 运行；`close` 反向停。运行期没有配置热重载，改 `timers` / `watches` / `sources` 要重启 hub。
- **重启语义**：队列里未处理的请求丢失；已提交但回执未送达的，调用方重试时可能多出一行——去重表也随进程丢失，所以在重启窗口内无法识别重投（见 13.1）。已落库事件不丢，订阅方按 `since_seq` 补取。
- **不做事件缓存**：`event.list` 与 `event.inbox` 直接读账本；入口不提供「最近 N 条」缓存，避免和账本出现两份真相。

### 5.2 账本表与索引口径

入口只追加 `external_events`，不读不改。字段与索引沿用 [task_ledger.md](task_ledger.md) 5.2、5.3；账本的表已含 `received_at` 列，与 `occurred_at` 并列：

| 列 | 类型 | 约束 | 用途 |
| --- | --- | --- | --- |
| `received_at` | `TEXT` | 非空 | 入口收到事件的 ISO 8601 UTC 毫秒时间；与 `occurred_at` 分开落库 |

`append_event` 的调用参数相应为：

```python
append_event(type: EventType, source: str, task_id: TaskId | None,
             payload: dict[str, object] | None, occurred_at: Timestamp,
             received_at: Timestamp, meta: RequestMeta) -> ExternalEvent
```

- `received_at` 由入口在 `normalize` 时取一次当前时间，之后不因处理耗时、重试、去重或唤醒而改变；它与 `occurred_at` 都由入口给值，账本只落库、不改写。
- 入口不新建索引：写入只按 `seq` 追加，查询侧（`event_page`）的 `ix_external_type_seq` / `ix_external_task_seq` 已覆盖。
- `task_id` 非空时账本会做外键校验；入口在调用前先查一次任务存在性，把 `not_found` 尽早返回，避免带着无效关联进入写事务（见 5.6）。
- 账本保留期清理 `external_events` 时，归档文件不会跟着删；两者的保留期目前不联动（见 13.2）。

### 5.3 去重表

- **范围**：只对 `transport = socket` 与 `transport = cli` 的外部推送去重；定时器与文件监视由单线程各产生一次，不进去重表。理由：定时器每拍的 `scheduled_at` 不同、文件签名去抖后只发一次，对它们去重反而可能吞掉合法的连续变化。
- **键**：`(source, type, task_id, payload_hash)`。不含 `occurred_at` 与 `received_at`：外部系统重投时往往不重算时间，若把时间放进键，重投会被当成新事件。
- **容量与过期**：默认 1024 条、TTL 300 秒；插入前惰性清理过期项，超容量时淘汰最早插入的一条。`dedup_ttl_s = 0` 关闭去重。
- **命中行为**：`dedup_lookup` 返回首次的 `ExternalEvent`；`ingest` 不再写账本、不再唤醒，回执与首次相同（`event_id` / `seq` 不变）。命中只记一条应用日志（含 `event_id` 与 `payload_hash`），**不写审计**：它没有改变任何状态，按「成功改变状态才写审计」的口径不重复记账。
- **重启**：表在内存，重启即空。窗口内重投会多出一行，订阅方会看到两条内容相同、`seq` 不同的事件；这是已知代价（见 13.1），不因此把去重表落库。

### 5.4 队列与背压

- **容量**：`event_queue` 默认 256，单消费者 `ingest`。
- **外部来源（socket / CLI）**：`put_nowait`；满则立即回 `unavailable`，不阻塞读线程、不排队等。调用方按 5.6 判定可重试后自行退避；由于第一次可能已提交，重试可能命中去重。
- **内部来源（定时器 / 文件监视）**：`put(timeout=1s)` 循环，直到入队或关闭标志置位。丢一个定时拍会让下一拍的 `missed` 变大；丢一次文件变化则可能永远补不回来，所以选择阻塞而不是丢弃。
- **等待上限**：socket 连接从入队到拿到结果最多等 `ingest_timeout_s`（默认 5 秒）；超时回 `timeout` 并关闭连接。此时事件可能仍在队列里、随后提交成功；调用方重试会命中去重（若 TTL 未过）。
- **慢订阅方不拖住 `ingest`**：唤醒只标记 MCP 挂起表里的 future，不等订阅方取数；订阅方慢只影响它自己那次 `event.inbox` 的返回，不影响入口。
- **慢账本会拖住队列**：`append_event` 是同步调用；账本写锁等待（`busy_timeout` 5 秒）会让 `ingest` 停顿，队列随之变满。这是有意的：账本是权威，入口不绕过它写自己的临时存储。

### 5.5 载荷、时间与配额

- **帧上限 64 KiB**：socket 一行（含 `\n` 之前的内容）与 CLI 从标准输入读到的一行都不得超过 64 KiB；超过时 socket 回 `invalid_argument` 并丢弃剩余字节，CLI 本地直接退出 2，不连 hub。
- **载荷上限 16 KiB**：`payload` 必须是 JSON 对象或 `null`；规范 JSON（键排序、无多余空格、`ensure_ascii=False`、UTF-8）超过 16 KiB 时，`normalize` 调 `archive_oversize` 把原文写到 `state/events/oversize/<sha256>.json`，交给账本的 `payload = None`，`payload_hash` 照常计算。归档先写临时文件再 `rename`，文件权限 `0600`；同一 hash 已存在时直接复用，不重写。
- **归档路径可推导**：订阅方拿到 `ExternalEvent` 后，用 `payload_hash` 的 hex 部分拼出 `state/events/oversize/<hex>.json` 即可取回原文；路径规则写在这里，不额外加字段。超过 64 KiB 的原文在入站时就被拒，不会出现「归档了但读不完」的情况。
- **时间**：`occurred_at` 可选；缺省时等于 `received_at`。两者都必须是 ISO 8601 UTC 毫秒字符串，只接受带 `Z` 的值；`occurred_at` 晚于入口当前时间 5 分钟以上、或早于 1970 年，都按 `invalid_argument` 拒绝（时钟错或格式错）。`received_at` 由入口取当前时间，不做单调性保证，排序一律用 `seq`。
- **来源**：1..64 字节，匹配 `^[a-z0-9][a-z0-9._-]*$`，且必须在 `sources` 白名单里；定时器固定 `timer`，文件监视固定 `fs`，CLI 默认 `cli`，socket 必须显式给。
- **任务号**：可空；非空时必须是正整数，且账本里存在该任务，否则 `not_found`。不静默改成 `None`——静默改字段会让订阅方按 `task_id` 过滤时对不上。

| 字段 / 资源 | 上限 | 超限行为 |
| --- | --- | --- |
| socket / CLI 单行 | 64 KiB | `invalid_argument`（CLI 本地直接退出 2），连接关闭，丢弃剩余字节 |
| `RawEvent.payload` | 16 KiB（规范 JSON） | 只存 `payload_hash`，原文归档，不拒绝 |
| `RawEvent.source` | 64 B | `invalid_argument` |
| `RawEvent.type` | 5 个枚举值之一 | `invalid_argument` |
| `occurred_at` | 合法 UTC 毫秒，且不晚于当前 + 5 分钟 | `invalid_argument` |
| 并发连接 | `max_connections`（默认 8） | 超出的连接收到 `unavailable` 后关闭 |
| `event_queue` | `queue_size`（默认 256） | 外部来源 `unavailable`；内部来源阻塞重试 |
| 定时器数 | 32 | 启动时报错，不进入运行期 |
| 文件监视数 | 32 | 启动时报错，不进入运行期 |
| `TimerSpec.interval_s` | 1..86400 | 启动时报错 |
| `WatchSpec.debounce_ms` | 100..10000 | 启动时报错 |
| 去重表 | `dedup_capacity`（默认 1024） | 淘汰最早插入项 |
| 在途请求 | 每连接 1 条 | 同一连接的第二行不读，直接关闭 |

### 5.6 错误映射

入口只返回 top_design 8 已定义的错误码；更细的原因进应用日志与 `event.rejected` 的 `args.reason`，不发明新码。

| 错误码 | 触发点 | 调用方该怎么做 |
| --- | --- | --- |
| `invalid_argument` | 帧超 64 KiB、JSON 不是对象、`type` 不在枚举、`source` 格式错、`payload` 不是对象、`occurred_at` 格式错或超前、`task_id` 非正整数 | 修报文后重试；不要用同参数循环重试 |
| `denied` | `source` 不在白名单、socket 对端 uid 与 hub 不同 | 改配置或换投递身份；重试同参数没有意义 |
| `not_found` | `task_id` 非空但账本里没有该任务 | 去掉 `task_id` 当全局事件投，或先建任务 |
| `unavailable` | 队列满、hub 正在关闭、账本拿不到写锁、归档写失败 | 退避后重试；重试可能命中去重 |
| `timeout` | 连接等落库结果超过 `ingest_timeout_s` | 带同一载荷重试；先按 `payload_hash` 查 `event.list` 确认是否已落 |
| `internal` | 未预期异常 | 带 `trace_id` 报给 lead；入口已写 `event.rejected` |

`conflict` 在入口没有触发点：重复投递返回首次事件，不当冲突；`wake` 没有错误通道。CLI 的退出码映射见 7.2。

### 5.7 启动、重启与关闭

**启动顺序**（`bootstrap`，见 9.2）：

1. 读 `[events]`，校验来源白名单、定时器与监视项、socket 路径长度与目录权限；任一非法直接报错退出，不带着半套配置启动。
2. 确认账本已打开、审计日志已就绪；否则拒绝启动。
3. 建空队列、去重表、定时器堆；装载监视项基线状态（`baseline_ready = False`）。
4. 由装配层把 MCP 工具面的 `on_event` 注入入口（`set_wake_callback`）；注入失败即拒绝启动——没有回调时事件仍会落库，但订阅方只能等超时，违背「直通」的延迟承诺。入口不要求 MCP 提供 `register_wake_callback`，也不 import `mcp_server`。
5. 起 `ingest` 工作线程；起 `timer_loop` 与 `watch_loop`。
6. 最后绑 socket：建运行目录（`0700`）→ 处理残留 → `bind` → `chmod 0600` → `listen` → 起 accept 线程。socket 放最后，保证第一帧进来时校验、账本、唤醒都已就绪。
7. 任一步失败：按相反顺序停线程、删本进程创建的 socket 文件、关闭队列，然后拒绝启动。入口是可选组件，但一旦在配置里启用，就按「要么完整可用、要么不启动」处理，不静默降级。

**残留 socket 清理**：`bind` 前若路径已存在，先 `stat`：

- 不是 socket 文件 → 拒绝启动，不删除未知文件；
- 是 socket 文件 → 用 200 ms 超时 `connect`：连得上说明另一个 hub 在跑，拒绝启动并提示；连不上（`ECONNREFUSED` / `ENOENT`）说明是上次崩溃的残留，`unlink` 后重新 `bind`。

**关闭**：置关闭标志 → 关监听、停 accept、`unlink` socket 文件（此时新连接被拒）→ 停定时器与文件监视线程（等当前 stat 结束）→ 让 `ingest` 把队列里剩余请求处理完，最多 `shutdown_drain_s`（默认 5 秒）→ 仍未处理的请求逐个置 `unavailable` → 工作线程 join。关闭顺序保证「已经入队的事件要么落库、要么明确失败」，不留下半条。

**崩溃**：进程被 kill 时，队列与未提交的请求消失，已提交的事件在账本里；socket 文件残留，由下次启动清理。入口不试图在崩溃后重放队列——队列里没有可恢复的权威数据。

### 5.8 事件状态与硬约束

一次事件在入口内的生命周期（只在内存，不落状态表）：

| 状态 | 进入条件 | 出口 | 说明 |
| --- | --- | --- | --- |
| `received` | 帧或触发入队 | `validated` / `rejected` | 已有 `transport`、`received_at`、`trace_id` |
| `validated` | 白名单、类型、时间、任务、配额通过 | `deduped` / `normalized` / `rejected` | 字段已规范化 |
| `deduped` | 去重命中 | 返回首次事件 | 不写账本、不唤醒 |
| `normalized` | 规范 JSON 与 hash 完成，超限已归档 | `persisted` / `rejected` | 产出 `payload_hash`、`payload`、`occurred_at` |
| `persisted` | `append_event` 提交成功 | `woken` / `wake_failed` | 拿到 `event_id`、`seq` |
| `woken` | `on_event` 同步匹配到的挂起项（跨线程调度时为空） | 回执 | `wake_result` 与 `woken`（同步匹配数）进审计 |
| `wake_failed` | `on_event` 抛错或超时 | 回执 | 事件仍成功，只记日志与审计字段 |
| `rejected` | 校验、队列或账本失败 | 错误回执 | 写 `event.rejected`，不入库 |

硬约束：

- **先提交后唤醒**：没有 `persisted` 就没有 `woken`；账本失败时绝不调 `wake`。
- **入口不产生 `seq` / `event_id`**：二者只来自账本的 `append_event`；入口不得自行编号或复用旧号。
- **`received_at` 只写一次**：在入队时取当前时间，后续重试、去重、唤醒都不改它；`occurred_at` 也不因处理耗时而变。
- **唤醒是通知，不是消费**：`woken` 只表示事件已交给 MCP（同步路径上是匹配数），不表示订阅方已读；跨线程调度时 `woken = 0` 也不代表没唤醒。入口不因 `woken = 0` 重试或补发。
- **去重只对外部推送**：定时器与文件监视永不进去重表，避免吞掉合法的连续触发。
- **同一 socket 路径只允许一个入口实例**：socket 文件是单实例锁；第二个 hub 启动时因活 socket 拒绝启动，不复用别人的队列。不同状态目录或不同 `socket_path` 可以各跑一个，CLI 用 `--socket` 指定。
- **不维护游标、不重投**：入口不知道谁读到哪；事件补取是订阅方带 `since_seq` 查账本。
- **关闭后不再接受新帧**：监听先关、socket 文件先删；已入队请求要么提交、要么明确回 `unavailable`，不留在半路。

## 6. 身份与权限

### 6.1 允许的调用方

| 调用方 | 可调接口 | 身份来源 | 说明 |
| --- | --- | --- | --- |
| 本机外部进程 | socket 一帧 | 文件权限 `0600` + `SO_PEERCRED` 的 uid | 只接受与 hub 同 uid 的连接；不同 uid 回 `denied` 并关闭 |
| 本机运维脚本 | CLI `event` 子命令 | 同上（CLI 只是 socket 客户端） | 不额外引入凭据；能读 socket 文件的人本来就能投递 |
| 定时器 | `submit` | 入口自身，`actor = external:timer` | 配置里定义，不接受外部输入 |
| 文件监视 | `submit` | 入口自身，`actor = external:fs` | 配置里定义，不接受外部输入 |

MCP 工具面与任务账本是入口的协作方，不是调用方：前者作为 `wake` 的接收方（`on_event`），后者接收 `append_event`。两者的接口都在对方的设计里定义，入口只负责按契约调用。

身份与权限的三条边界：

- **`source` 不可信**：它是报文里的字符串，只用于白名单匹配与审计标注；真正的身份是 socket 的 uid 与文件权限。白名单通过不代表对方可信，只代表这个来源被配置接受。非 Linux 平台没有 `SO_PEERCRED` 时退回文件权限判断，并在启动日志记一条「未校验对端 uid」。
- **`meta.actor` 由入口生成**：`external:<source>`；不接受报文里自带 `actor`，避免外部系统冒充 `lead` 或 `worker`。`trace_id` 也由入口生成，报文里的同名字段忽略。
- **入口不暴露 MCP 工具**：没有 `event.ingest` 这样的工具；Agent 只能读事件，不能造事件。

### 6.2 线程与调用纪律

- **线程**：1 个 accept、最多 `max_connections` 个连接线程、1 个 `ingest`、1 个 `timer_loop`、1 个 `watch_loop`；峰值 12 条左右，全部在 `bootstrap` 里起、在 `close` 里 join。
- **单消费者**：`ingest` 只在工作线程上执行，天然串行；它调用的 `validate_raw`、`normalize`、`dedup_lookup`、账本 `append_event`、`wake` 都在同一线程内完成，不需要锁。不可重入：`ingest` 内部不再调 `submit` 或另一个 `ingest`。
- **连接线程只做 I/O**：读一行、调 `parse_frame`、`submit`、等 future、写回执；不碰账本、不碰去重表、不碰审计队列。唯一例外是坏帧：`parse_frame` 会直接投递一条 `event.rejected`，因为此时请求还没进入队列，没有别的线程能替它记。
- **触发线程只做触发**：`timer_loop` 与 `watch_loop` 组好 `RawEvent` 后调 `submit`；它们不直接调 `ingest`，也不读写账本。
- **`wake` 的阻塞边界**：同步调用，预算 `wake_slow_ms`（默认 200 ms）；超过只记一条慢日志，不重试、不取消。入口只同步调到「把事件交给 MCP」为止；`on_event` 若不在 MCP 的事件循环线程上，必须先 `loop.call_soon_threadsafe` 把匹配与唤醒排回事件循环，不能在入口线程里直接读写挂起表。回调内部不得查账本、不得等 I/O——真正读事件由被唤醒的 `event.inbox` 在自己那边继续。
- **不用 asyncio 的理由**：socket 的 accept/read、文件 `stat`、定时等待都是阻塞调用；用线程模型与账本的同步接口一致，也避免在事件循环里塞阻塞操作。这是对 `spec.md`「异步统一用 asyncio」的有意偏离，线程数有上限、生命周期集中在 `bootstrap` / `close`，代价可接受（见 13.1）。
- **关闭时的锁**：关闭标志用 `threading.Event`；队列用 `queue.Queue` 自带的锁；没有自定义的可重入锁，也没有跨线程共享的可变业务状态。

## 7. 接口规格

约定：`meta` 是 top_design 5.3 的 `RequestMeta`；入口用 `meta.trace_id` 串审计，用 `meta.actor` 标注来源。top_design 6.7 只有两个函数，本文把 `ingest` 按四个来源拆成四个入口契约，所以第 7 节有 5 个小节、第 8 节有 5 张时序图、12.3 有 5 行，彼此一一对应。

### 7.1 ingest：Unix socket 入口

```python
# hub 内部，由 ingest 工作线程调用
ingest(raw: RawEvent, meta: RequestMeta) -> ExternalEvent
```

线缆是一个 JSON 对象一行，字段就是下表里的 `type`、`source`、`task_id`、`payload`、`occurred_at`；没有 `meta`，`trace_id` 与 `actor` 由入口生成。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `type` | `EventType` | 事件类型，取 top_design 4.5 的 `EventType` 枚举值 | 无 |
| `source` | `str` | 来源标识，必须在 `sources` 白名单里 | 无 |
| `task_id` | `TaskId \| None` | 关联任务，可空；非空时任务必须存在 | `None` |
| `payload` | `dict[str, object] \| None` | 不透明载荷，规范 JSON 不超过 16 KiB | `None` |
| `occurred_at` | `Timestamp \| None` | 源头发生时间；空表示等于 `received_at` | `None` |
| `meta` | `RequestMeta` | 入口生成，`actor = external:<source>` | 无 |

- 返回：一行 JSON `{"ok": true, "event_id": "evt-12", "seq": 12, "trace_id": "..."}`；失败为 `{"ok": false, "error": {"code": "...", "message": "..."}, "trace_id": "..."}`。
- 错误：`invalid_argument`、`denied`、`not_found`、`unavailable`、`timeout`、`internal`，判定见 5.6。
- 幂等：不幂等；同一载荷在 `dedup_ttl_s` 内重投返回首次事件（`dedup_hit`），窗口外或重启后会多一行。
- 备注：一连接一帧；同 uid 才接受；`handle_conn` 在 `ingest_timeout_s` 内等不到结果就回 `timeout`，事件可能随后落库。坏行（非 JSON、非对象、超 64 KiB）回 `invalid_argument` 并关闭，原始内容不进日志，只记长度与 hash。

### 7.2 ingest：命令行入口

接口形态：`alpaca_agent_hub event --type ci_status --source ci --task 12 --payload - < payload.json`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `--type` | `EventType` | 事件类型，必填，取枚举值 | 无 |
| `--source` | `str` | 来源标识，必须在白名单里 | `"cli"` |
| `--task` | `int \| None` | 关联任务号 | `None` |
| `--payload` | `str` | `-` 表示从标准输入读一行，其余按内联 JSON 解析 | 无 |
| `--occurred-at` | `str \| None` | 源头时间，ISO 8601 UTC 毫秒 | `None` |
| `--config` | `str` | 配置文件路径，用于解析 socket 路径 | `"configs/agents.toml"` |
| `--socket` | `str \| None` | 直接指定 socket 路径，优先级最高 | `None` |
| `--timeout` | `int` | 连接加等待回执的总秒数，1..60 | `5` |

- 返回：成功时 stdout 一行 `{"ok": true, "event_id": "evt-12", "seq": 12, "trace_id": "..."}`；失败时 stdout 一行错误 JSON，stderr 一句人读说明。
- 退出码：

| 退出码 | 含义 | 触发 |
| --- | --- | --- |
| `0` | 已受理并落库 | hub 回 `ok = true` |
| `2` | 本地参数/报文错误 | argparse 失败、标准输入超 64 KiB、内联 JSON 非法 |
| `3` | hub 不可达 | socket 不存在、连接被拒、写失败、读回执前断开 |
| `4` | hub 拒绝 | `invalid_argument` / `denied` / `not_found` |
| `5` | 超时 | hub 回 `timeout`，或 `--timeout` 内没等到回执 |
| `6` | hub 内部错误 | hub 回 `internal`，或回执不是合法 JSON |

- 错误：沿用 7.1 的错误码，只多做一层退出码映射。
- 幂等：与 7.1 相同；CLI 在 `timeout` 后重试同一载荷可能命中去重。
- 备注：socket 路径的发现顺序是 `--socket` > 环境变量 `ALPACA_AGENT_HUB_EVENT_SOCKET` > 配置文件 `[events].socket_path` > `<状态目录>/run/events.sock`。不读 pid 文件：能连上 socket 就说明 hub 在跑，连不上就是不可达，避免陈旧 pid 误导。

### 7.3 ingest：定时器入口

```python
# timer_loop 内部调用
submit(raw: RawEvent, meta: RequestMeta) -> Future[ExternalEvent]
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `raw.type` | `EventType` | 固定 `timer` | 无 |
| `raw.source` | `str` | 固定 `timer` | 无 |
| `raw.task_id` | `TaskId \| None` | 取 `TimerSpec.task_id` | `None` |
| `raw.payload` | `dict[str, object]` | `timer`、`scheduled_at`、`fired_at`、`missed`、`data` | 无 |
| `meta` | `RequestMeta` | `actor = external:timer`，`trace_id` 每拍生成 | 无 |

- 返回：future；成功解析为 `ExternalEvent`，失败以携带 `ErrorEnvelope` 的异常完成。future 只用于日志与关闭排空，`timer_loop` 不等它。
- 错误：来自 7.1 的同一组错误码；启动期 `interval_s` 非法属于配置错误，直接拒绝启动。
- 幂等：不幂等；每个 `scheduled_at` 只生成一条事件，错过的拍用 `missed` 合并进下一条，不补发 N 条。
- 备注：首次排期是 `now + interval_s`，不在启动瞬间补发；排期用单调时钟，`next_due = last_due + interval_s * (missed + 1)`，保持固定频率、不让延迟累积。

### 7.4 ingest：文件监视入口

```python
# watch_loop 内部调用
submit(raw: RawEvent, meta: RequestMeta) -> Future[ExternalEvent]
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `raw.type` | `EventType` | 固定 `file_changed` | 无 |
| `raw.source` | `str` | 固定 `fs` | 无 |
| `raw.task_id` | `TaskId \| None` | 取 `WatchSpec.task_id` | `None` |
| `raw.payload` | `dict[str, object]` | `watch`、`path`、`change`、`size`、`mtime`、`content_hash`（≤1 MiB 时）、`stable` | 无 |
| `meta` | `RequestMeta` | `actor = external:fs`，`trace_id` 每次变化生成 | 无 |

- 返回：future；成功解析为 `ExternalEvent`，失败以携带 `ErrorEnvelope` 的异常完成。
- 错误：来自 7.1 的同一组错误码；启动期 `debounce_ms` 非法、路径数超 32 属于配置错误，直接拒绝启动。
- 幂等：同一次稳定变化只发一条；同一签名不重复发。重启后第一次轮询只建立基线，不发事件，避免「一启动就看到创建」的风暴。
- 备注：用轮询而不是 inotify：项目只有三个运行时依赖，inotify 要么引第三方库，要么用 ctypes 自己封装，且要处理队列溢出、重命名与跨平台差异；1 秒轮询对 Agent 任务足够（见 13.1）。文件大于 1 MiB 时不读内容，`content_hash = null`，只靠 `(mtime_ns, size, inode)` 判变化。

### 7.5 wake

```python
wake(event: ExternalEvent) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `event` | `ExternalEvent` | 刚落库的完整事件，含 `event_id`、`seq`、`type`、`source`、`task_id`、`payload_hash` | 无 |

- 返回：无。成功只表示「已经把事件交给 MCP 的 `on_event`」，不表示 MCP 已匹配、更不表示订阅方已经取走。
- 错误：没有错误通道；回调抛异常、未注入、超过 `wake_slow_ms` 都只记应用日志，并把 `wake_result`（`ok` / `error` / `skipped`）与 `woken`（`on_event` 同步匹配到的 `poll_id` 数；跨线程调度时为 0）写进 `event.ingest` 审计。`ingest` 不因唤醒失败而回滚或返回失败。
- 幂等：天然幂等；重复 `wake` 最多让 MCP 多做一次匹配，订阅方按 `since_seq` 读，不会重复消费已读事件。
- 备注：回调由装配层在启动时注入（`set_wake_callback`），被注入的是 MCP 的 `on_event(event) -> tuple[PollId, ...]`：返回**同步**匹配到的挂起项；跨线程调用时返回空列表，实际匹配与唤醒由 MCP 的事件循环随后完成。`woken` 只取这个同步数，不能当作“已唤醒”的确认。入口不要求 MCP 提供 `register_wake_callback`，也不 import `mcp_server`。`on_event` 在自己的事件循环线程上按挂起项的 `filter` 匹配 `types` / `task_id` / `source` / `since_seq`；若调用方不在事件循环线程，先 `call_soon_threadsafe` 再碰挂起表。没有挂起项、没有回调（启动/关闭窗口）时 no-op。入口只广播整条事件，过滤都在 MCP 侧做。

## 8. 调用时序

画图与说明的规则：

- 参与者取自第 3 节的函数与依赖部件，名字一致；`archive_oversize` 只在载荷超限时由 `normalize` 调用，画在 9.1 的流程图里，不逐张展开。
- 每张图先写「过程 / 调用方 / 输入 / 输出」，再给有序列表；列表编号与图中 `autonumber` 的编号一一对应，`Note` 不占编号。
- 8.1 是完整链路（接收 → 校验 → 归一化 → 落库 → 唤醒 → 审计 → 回执）；8.2 只画 CLI 进程侧（`handle_conn` 之后的 hub 处理与 8.1 第 4–29 步相同）；8.3、8.4 画完整的「触发 → 入队 → 校验 → 归一化 → 落库 → 唤醒 → 审计」链路，差别是定时器与文件监视不进去重表，所以没有 `dedup_lookup` / `dedup_remember` 两步；8.5 画唤醒与有/无匹配两个分支。
- 图只画首次投递的成功路径；去重命中、校验失败、账本失败、队列满等分支写在 5.6 与 9.1，不塞进每张图。

### 8.1 socket 投递

过程：外部系统经 socket 投递一帧，入口校验、归一化、落库并唤醒；调用方：外部系统；输入：一行 JSON；输出：一行回执。

```mermaid
sequenceDiagram
    autonumber
    participant EXT as 外部系统
    participant SOCK as socket_server
    participant CONN as handle_conn
    participant PARSE as parse_frame
    participant SUB as submit
    participant Q as event_queue
    participant ING as ingest
    participant VAL as validate_raw
    participant NRM as normalize
    participant DL as dedup_lookup
    participant DR as dedup_remember
    participant K as 任务账本
    participant WK as wake
    participant MCP as MCP 工具面
    participant SUS as 挂起表
    participant AUD as 审计日志

    EXT->>SOCK: connect()
    SOCK->>CONN: accept(conn)（新线程）
    CONN->>CONN: read_line(conn, ≤64 KiB, 5 s)
    CONN->>PARSE: parse_frame(raw_line)
    PARSE-->>CONN: RawEvent + RequestMeta
    CONN->>SUB: submit(raw, meta, transport=socket)
    SUB->>Q: put_nowait(IngestRequest)
    Q-->>SUB: 已入队
    SUB-->>CONN: future
    Q->>ING: get()
    ING->>VAL: validate_raw(raw, meta)
    VAL->>K: task_id 非空时查任务
    K-->>VAL: 存在 / not_found
    VAL-->>ING: 通过 / ErrorEnvelope
    ING->>NRM: normalize(raw, meta)
    NRM-->>ING: NormalizedEvent
    ING->>DL: dedup_lookup(DedupKey)
    DL-->>ING: 未命中
    ING->>K: append_event(..., received_at)
    K-->>ING: ExternalEvent(event_id, seq)
    ING->>DR: dedup_remember(key, event)
    ING->>WK: wake(event)
    WK->>MCP: on_event(event)
    MCP->>SUS: 取 kind=event 的挂起项
    SUS-->>MCP: PendingPoll 列表
    MCP-->>WK: woken 数
    WK-->>ING: None（异常只记日志）
    ING->>AUD: emit(event.ingest)
    ING-->>CONN: future.set_result(ExternalEvent)
    CONN-->>EXT: 一行 JSON 回执
```

1. 外部系统用 `connect()` 连 socket 文件；输入是配置里的 `socket_path`，输出一个待接受的连接。
2. `socket_server` 接受连接并交给一个新的 `handle_conn` 线程；输入是监听 socket，输出已建立的连接 `conn`。
3. `handle_conn` 用 `read_line(conn, ≤64 KiB, 5 s)` 读一行；输入是 `conn`，输出原始字节与是否超限、是否超时。
4. `handle_conn` 把原始字节交给 `parse_frame`；输入是原始行，输出 `RawEvent` 与入口生成的 `RequestMeta`（`actor = external:<source>`、`trace_id`）。
5. `parse_frame` 校验 JSON 对象、顶层字段类型与帧大小，返回 `RawEvent + RequestMeta`；不合法时在这里短路成 `invalid_argument`（分支见 9.1）。
6. `handle_conn` 调 `submit(raw, meta, transport=socket)`；输入是第 5 步的 `RawEvent` 与 `RequestMeta`，输出一个 future 或 `unavailable`。
7. `submit` 用 `put_nowait` 把 `IngestRequest` 放进 `event_queue`；输入是请求，输出「已入队」或队列满。
8. `event_queue` 确认入队；队列满时 `submit` 立即回 `unavailable`，不阻塞连接线程。
9. `submit` 把 future 交回 `handle_conn`；`handle_conn` 在 `ingest_timeout_s` 内等它完成，最多 5 秒。
10. 工作线程从 `event_queue` 取走请求；输入是队列里的 `IngestRequest`，输出当前要处理的 `raw`、`meta` 与 `queued_ms`。
11. `ingest` 调 `validate_raw(raw, meta)`；输入是第 10 步的字段，输出规范化字段或 `ErrorEnvelope`。
12. `validate_raw` 在 `task_id` 非空时向账本查任务；输入是任务号，输出任务是否存在。为空时跳过这一步。
13. 账本返回「存在」或 `not_found`；入口据此决定继续还是拒绝，不静默清空 `task_id`。
14. `validate_raw` 把结果交回 `ingest`；通过时字段已规范化，拒绝时是 `invalid_argument` / `denied` / `not_found` 之一。
15. `ingest` 调 `normalize(raw, meta)`；输入是第 14 步的规范化字段，输出 `NormalizedEvent`：规范 JSON、`payload_hash`、`payload`（超限时为 `None`，原文归档）、`occurred_at`、`received_at`。
16. `normalize` 返回 `NormalizedEvent`；`payload` 超过 16 KiB 时，这一步内部调 `archive_oversize` 写盘（见 9.1）。
17. `ingest` 用第 16 步的 `source`、`type`、`task_id`、`payload_hash` 调 `dedup_lookup`；输出首次事件或未命中。
18. `dedup_lookup` 返回「未命中」；命中时直接拿首次事件走第 29 步，不落库、不唤醒（分支见 9.1）。
19. `ingest` 调账本 `append_event`，传入校验后的类型、来源、任务号、载荷、`occurred_at`、`received_at` 与 `meta`。
20. 账本在一个写事务里分配 `seq`、生成 `event_id = evt-{seq}`、插入 `external_events`，返回完整的 `ExternalEvent`。
21. `ingest` 把首次事件登记进去重表：`dedup_remember(key, event)`，不等待返回；后续 `dedup_ttl_s` 内的同键请求直接返回它。
22. `ingest` 调 `wake(event)`；输入是第 20 步的完整事件，输出无。此时事件已经提交，唤醒失败不会回滚。
23. `wake` 调装配层注入的 MCP `on_event(event)`；输入整条事件，输出同步匹配到的 `poll_id` 列表（跨线程调度时为空）。
24. MCP 工具面从挂起表取 `kind = event` 的挂起项；输入 `kind`，输出 `PendingPoll` 列表。`on_event` 不在事件循环线程时，先 `call_soon_threadsafe` 再继续。
25. 挂起表返回列表；MCP 工具面按每个挂起项的 `filter`（`types` / `task_id` / `source` / `since_seq`）判定是否命中，入口不参与。
26. MCP 工具面把同步匹配到的 `poll_id` 列表交回 `wake`，列表长度即本次 `woken`；跨线程调度时列表为空，实际匹配由 MCP 事件循环随后完成，`wake` 仍成功返回。
27. `wake` 把 `None` 交回 `ingest`；回调抛异常或超时也只记日志，`ingest` 继续走审计与回执。
28. `ingest` 向审计日志投递 `event.ingest`：含 `transport`、`source`、`type`、`task_id`、`payload_bytes`、`payload_hash`、`event_id`、`seq`、`woken`、`wake_result`、耗时；载荷正文不进审计。
29. `ingest` 用第 20 步的 `ExternalEvent` 完成 future；`handle_conn` 从等待中醒来。
30. `handle_conn` 把 `{"ok": true, "event_id", "seq", "trace_id"}` 写回 `conn`，外部系统读到回执；读到 `ok = true` 表示事件已提交，读不到或读到 `timeout` 时事件可能已提交，重试前先按 `payload_hash` 确认。

### 8.2 CLI 投递

过程：运维脚本用 CLI 投递一行 JSON，CLI 发现 socket、发送、读回执并映射退出码；调用方：运维脚本；输入：命令行与标准输入；输出：退出码与回执。本图只画 CLI 进程侧与 socket 的握手；`handle_conn` 收到之后的 hub 处理见 8.1 第 4–29 步。

```mermaid
sequenceDiagram
    autonumber
    participant SH as 运维脚本
    participant CLI as cli_event
    participant SOCK as socket_server
    participant CONN as handle_conn

    SH->>CLI: alpaca_agent_hub event --type ... --payload -
    CLI->>CLI: 解析参数、读 stdin、本地校验 ≤64 KiB
    CLI->>CLI: resolve_socket_path()
    CLI->>SOCK: connect(path, 1 s)
    SOCK->>CONN: accept(conn)
    CLI->>CONN: 写一行 JSON
    CONN->>CONN: 解析、入队、校验、落库、唤醒（见 8.1 第 4–29 步）
    CONN-->>CLI: 一行响应 JSON
    CLI->>CLI: 映射退出码 0/2/3/4/5/6
    CLI-->>SH: stdout 回执 + exit code
```

1. 运维脚本调用 `alpaca_agent_hub event`，输入是 `--type`、`--source`、`--task`、`--payload`、`--occurred-at` 等参数；CLI 先解析参数，不合法按退出码 2 结束。
2. CLI 从标准输入（`--payload -`）或内联字符串读一行，本地校验 JSON 对象与 64 KiB 上限；超限直接退出 2，不连 hub。
3. CLI 解析 socket 路径：`--socket` > 环境变量 `ALPACA_AGENT_HUB_EVENT_SOCKET` > 配置文件 `[events].socket_path` > 默认 `<状态目录>/run/events.sock`。
4. CLI 用第 3 步的路径 `connect`，连接超时 1 秒；连不上按 `unavailable` 退出 3。
5. `socket_server` 接受连接并交给 `handle_conn`；这一步在 hub 进程内，CLI 不等待确认，直接写请求。
6. CLI 把第 2 步校验过的对象序列化成一行写进 `conn`；写失败按 `unavailable` 退出 3。
7. `handle_conn` 完成 8.1 第 4–29 步的解析、入队、校验、归一化、落库、唤醒与审计；CLI 在这段时间等回执。
8. `handle_conn` 把 `ok` 或 `error` 回执写回 CLI；回执不是合法 JSON 时 CLI 按 `internal` 退出 6。
9. CLI 按 7.2 的表把结果映射成退出码：`ok` → 0，`invalid_argument` / `denied` / `not_found` → 4，`timeout` → 5，`internal` → 6。
10. CLI 把回执写到 stdout、人读说明写到 stderr，以第 9 步的退出码结束；脚本据此决定是否重试。

### 8.3 定时器触发

过程：`timer_loop` 从堆里取到期项、组事件、入队，`ingest` 校验、归一化、落库、唤醒并审计，最后重排下一拍；调用方：定时器堆；输入：`TimerState`；输出：一条 `timer` 事件。

```mermaid
sequenceDiagram
    autonumber
    participant TLOOP as timer_loop
    participant THEAP as timer_heap
    participant SUB as submit
    participant Q as event_queue
    participant ING as ingest
    participant VAL as validate_raw
    participant NRM as normalize
    participant K as 任务账本
    participant WK as wake
    participant MCP as MCP 工具面
    participant SUS as 挂起表
    participant AUD as 审计日志

    TLOOP->>THEAP: peek_next()
    THEAP-->>TLOOP: (due, TimerSpec)
    TLOOP->>TLOOP: 等到 due（或关闭信号）
    TLOOP->>TLOOP: 组 RawEvent(timer, payload=...)
    TLOOP->>SUB: submit(raw, meta, transport=timer)
    SUB->>Q: put(IngestRequest, timeout=1 s)
    Q-->>SUB: 已入队
    SUB-->>TLOOP: future
    Q->>ING: get()
    ING->>VAL: validate_raw(raw, meta)
    VAL-->>ING: 通过 / ErrorEnvelope
    ING->>NRM: normalize(raw, meta)
    NRM-->>ING: NormalizedEvent
    ING->>K: append_event(..., received_at)
    K-->>ING: ExternalEvent(event_id, seq)
    ING->>WK: wake(event)
    WK->>MCP: on_event(event)
    MCP->>SUS: 取 kind=event 的挂起项
    SUS-->>MCP: PendingPoll 列表
    MCP-->>WK: woken 数
    WK-->>ING: None（异常只记日志）
    ING->>AUD: emit(event.ingest)
    ING-->>TLOOP: future 完成（ExternalEvent）
    TLOOP->>TLOOP: 计算 missed 与 next_due
    TLOOP->>THEAP: push(next_due, TimerState)
```

1. `timer_loop` 调 `timer_heap.peek_next()`，输入是堆顶，输出最早到期的 `(due, TimerSpec)`；堆空时等待关闭信号。
2. `timer_heap` 返回 `(due, TimerSpec)`；`due` 是单调时钟上的时刻。
3. `timer_loop` 用 `Condition.wait(timeout=due - now)` 等到点；中途收到关闭信号就退出，不生成事件。
4. 到点后，`timer_loop` 组 `RawEvent`：`type = timer`、`source = timer`、`task_id` 取配置、`payload` 含 `timer`、`scheduled_at`、`fired_at`、`missed`、`data`。
5. `timer_loop` 调 `submit(raw, meta, transport=timer)`；输入是第 4 步的事件与 `meta`，输出 future。
6. `submit` 用 `put(timeout=1 s)` 把请求放进队列；满则等 1 秒重试，关闭标志置位时放弃。
7. `event_queue` 确认入队；内部来源不像外部来源那样被拒绝，避免丢拍。
8. `submit` 把 future 交回 `timer_loop`；`timer_loop` 不阻塞等它，继续排下一拍。
9. 工作线程从 `event_queue` 取走请求，把 `raw`、`meta` 与 `queued_ms` 交给 `ingest`。
10. `ingest` 调 `validate_raw(raw, meta)`；输入是第 9 步的字段，校验来源白名单、`type = timer`、`occurred_at`、可选的 `task_id` 存在性与配额，输出规范化字段或 `ErrorEnvelope`。
11. `validate_raw` 把结果交回 `ingest`；定时器事件的来源固定为 `timer`，一定在白名单里，失败只可能来自配置被改坏或任务号失效。
12. `ingest` 调 `normalize(raw, meta)`；输入是第 11 步的规范化字段，输出 `NormalizedEvent`：规范 JSON、`payload_hash`、`payload`（定时器载荷不会超 16 KiB）、`occurred_at`、`received_at`。
13. `normalize` 返回 `NormalizedEvent`；定时器不进去重表（见 5.3），所以下一步直接落库。
14. `ingest` 调账本 `append_event`，传入 `type = timer`、`source = timer`、`task_id`、载荷、`occurred_at`、`received_at` 与 `meta`。
15. 账本在一个写事务里分配 `seq`、生成 `event_id = evt-{seq}`、插入 `external_events`，返回完整的 `ExternalEvent`。
16. `ingest` 调 `wake(event)`；输入是第 15 步的完整事件，输出无。此时事件已经提交，唤醒失败不会回滚。
17. `wake` 调装配层注入的 MCP `on_event(event)`；输入整条事件，输出同步匹配到的 `poll_id` 列表（跨线程调度时为空）。
18. MCP 工具面从挂起表取 `kind = event` 的挂起项；输入 `kind`，输出 `PendingPoll` 列表。
19. 挂起表返回列表；MCP 工具面按每个挂起项的 `filter` 判定是否命中，入口不参与。
20. MCP 工具面把 `poll_id` 列表交回 `wake`；没有订阅方等定时器事件时就是空列表。
21. `wake` 把 `None` 交回 `ingest`；回调抛异常或超时也只记日志，`ingest` 继续审计与回执。
22. `ingest` 向审计日志投递 `event.ingest`：`transport = timer`、`source = timer`、`payload_hash`、`event_id`、`seq`、`woken`、耗时；载荷正文不进审计。
23. `ingest` 用第 15 步的 `ExternalEvent` 完成 future；`timer_loop` 从等待中醒来，只用于日志与排空。
24. `timer_loop` 计算 `missed`：若当前时间已超过 `next_due + interval_s`，把跳过的拍数记进下一拍；随后算 `next_due = last_due + interval_s * (missed + 1)`。
25. `timer_loop` 把新的 `TimerState` 推回 `timer_heap`，等待下一次到点；固定频率，不让处理耗时累积成漂移。

### 8.4 文件变化触发

过程：`watch_loop` 轮询文件签名、去抖、组事件、入队，`ingest` 校验、归一化、落库、唤醒并审计；调用方：被监视文件；输入：`WatchState`；输出：一条 `file_changed` 事件。

```mermaid
sequenceDiagram
    autonumber
    participant WLOOP as watch_loop
    participant FS as 被监视文件
    participant WSTATE as watch_state
    participant SUB as submit
    participant Q as event_queue
    participant ING as ingest
    participant VAL as validate_raw
    participant NRM as normalize
    participant K as 任务账本
    participant WK as wake
    participant MCP as MCP 工具面
    participant SUS as 挂起表
    participant AUD as 审计日志

    WLOOP->>FS: stat(path)
    FS-->>WLOOP: 签名或 ENOENT
    WLOOP->>WSTATE: compare(signature)
    WSTATE-->>WLOOP: changed / stable
    WLOOP->>WLOOP: 记 pending_since，等 debounce_ms
    WLOOP->>FS: stat(path)（复核）
    FS-->>WLOOP: 新签名
    WLOOP->>WSTATE: commit(signature)
    WSTATE-->>WLOOP: 已更新
    WLOOP->>WLOOP: 组 RawEvent(file_changed, payload=...)
    WLOOP->>SUB: submit(raw, meta, transport=fs)
    SUB->>Q: put(IngestRequest, timeout=1 s)
    Q-->>SUB: 已入队
    SUB-->>WLOOP: future
    Q->>ING: get()
    ING->>VAL: validate_raw(raw, meta)
    VAL-->>ING: 通过 / ErrorEnvelope
    ING->>NRM: normalize(raw, meta)
    NRM-->>ING: NormalizedEvent
    ING->>K: append_event(..., received_at)
    K-->>ING: ExternalEvent(event_id, seq)
    ING->>WK: wake(event)
    WK->>MCP: on_event(event)
    MCP->>SUS: 取 kind=event 的挂起项
    SUS-->>MCP: PendingPoll 列表
    MCP-->>WK: woken 数
    WK-->>ING: None（异常只记日志）
    ING->>AUD: emit(event.ingest)
    ING-->>WLOOP: future 完成（ExternalEvent）
```

1. `watch_loop` 按 `next_poll` 到点，对每个监视项调 `stat(path)`；输入是配置里的路径，输出 `(mtime_ns, size, inode)` 或 `ENOENT`。
2. `stat` 返回签名或 `ENOENT`；文件不存在时签名记为 `None`，用于识别「新建」与「删除」。
3. `watch_loop` 把签名交给 `watch_state.compare`；输入是本次签名，输出 `changed` / `stable` / `first_poll`。
4. `watch_state` 返回比较结果；`first_poll` 只建立基线，不发事件，避免重启后把现有文件当成新建。
5. 判定为 `changed` 时，`watch_loop` 记下 `pending_since`，等 `debounce_ms`（默认 500 ms），让连续写入先停下来。
6. 去抖窗口到点后，`watch_loop` 再 `stat` 一次；输入同一路径，输出新签名，用于确认变化已稳定。
7. `stat` 返回新签名；与第 2 步相同则是稳定，不同则回到第 5 步重新计时（最长等 `max_debounce_ms` 后强制发一条，`stable = false`）。
8. `watch_loop` 把稳定签名交给 `watch_state.commit`；输入新签名，输出「已更新」。
9. `watch_state` 更新 `signature` 与 `last_emitted`，避免同一签名被下一次轮询重复发。
10. `watch_loop` 组 `RawEvent`：`type = file_changed`、`source = fs`、`task_id` 取配置、`payload` 含 `watch`、绝对路径、`change`（`created` / `modified` / `deleted`）、`size`、`mtime`、`content_hash`（≤1 MiB 时）、`stable`。
11. `watch_loop` 调 `submit(raw, meta, transport=fs)`；输入是第 10 步的事件与 `meta`，输出 future。
12. `submit` 用 `put(timeout=1 s)` 入队；满则等 1 秒重试，关闭标志置位时放弃。
13. `event_queue` 确认入队；内部来源阻塞重试，不丢变化。
14. `submit` 把 future 交回 `watch_loop`；`watch_loop` 不阻塞等结果，继续轮询。
15. 工作线程从 `event_queue` 取走请求，把 `raw`、`meta` 与 `queued_ms` 交给 `ingest`。
16. `ingest` 调 `validate_raw(raw, meta)`；输入是第 15 步的字段，校验来源白名单、`type = file_changed`、`occurred_at`、可选的 `task_id` 存在性与配额，输出规范化字段或 `ErrorEnvelope`。
17. `validate_raw` 把结果交回 `ingest`；文件监视的来源固定为 `fs`，失败只可能来自配置被改坏或任务号失效。
18. `ingest` 调 `normalize(raw, meta)`；输入是第 17 步的规范化字段，输出 `NormalizedEvent`：规范 JSON、`payload_hash`、`payload`（监视载荷不会超 16 KiB）、`occurred_at`、`received_at`。
19. `normalize` 返回 `NormalizedEvent`；文件监视不进去重表（见 5.3），下一步直接落库。
20. `ingest` 调账本 `append_event`，传入 `type = file_changed`、`source = fs`、`task_id`、载荷、`occurred_at`、`received_at` 与 `meta`。
21. 账本在一个写事务里分配 `seq`、生成 `event_id = evt-{seq}`、插入 `external_events`，返回完整的 `ExternalEvent`。
22. `ingest` 调 `wake(event)`；输入是第 21 步的完整事件，输出无。此时事件已经提交，唤醒失败不会回滚。
23. `wake` 调装配层注入的 MCP `on_event(event)`；输入整条事件，输出同步匹配到的 `poll_id` 列表（跨线程调度时为空）。
24. MCP 工具面从挂起表取 `kind = event` 的挂起项；输入 `kind`，输出 `PendingPoll` 列表。`on_event` 不在事件循环线程时，先 `call_soon_threadsafe` 再继续。
25. 挂起表返回列表；MCP 工具面按每个挂起项的 `filter` 判定是否命中，入口不参与。
26. MCP 工具面把 `poll_id` 列表交回 `wake`；没有订阅方等文件事件时就是空列表。
27. `wake` 把 `None` 交回 `ingest`；回调抛异常或超时也只记日志，`ingest` 继续审计与回执。
28. `ingest` 向审计日志投递 `event.ingest`：`transport = fs`、`source = fs`、`payload_hash`、`event_id`、`seq`、`woken`、耗时；路径与内容 hash 在 `args` 里，文件正文不进审计。
29. `ingest` 用第 21 步的 `ExternalEvent` 完成 future；`watch_loop` 只记日志，下一次轮询继续按签名判断，失败的这次变化不重发（见 13.2）。

### 8.5 wake 唤醒挂起订阅

过程：`ingest` 落库后调 `wake`，MCP 工具面按挂起项的过滤条件匹配；有匹配立即应答，无匹配则挂起项继续等；调用方：`ingest`；输入：`ExternalEvent`；输出：无（唤醒结果只进审计）。

```mermaid
sequenceDiagram
    autonumber
    participant ING as ingest
    participant WK as wake
    participant MCP as MCP 工具面
    participant SUS as 挂起表
    participant K as 任务账本
    participant SUBSCRIBER as 订阅方 worker

    ING->>WK: wake(event)
    WK->>MCP: on_event(event)
    MCP->>SUS: 取 kind=event 的挂起项
    SUS-->>MCP: PendingPoll 列表
    MCP->>MCP: 按 filter(types/task_id/source/since_seq) 匹配
    alt 有匹配
        MCP->>SUS: 标记命中项就绪
        SUS-->>MCP: 已标记
        MCP-->>WK: woken 数
        Note over MCP,K: 以下为被唤醒的 event.inbox 继续执行
        MCP->>K: 被唤醒的 event.inbox 读 EventPage
        K-->>MCP: EventPage
        MCP-->>SUBSCRIBER: 返回 EventPage
    else 无匹配
        MCP-->>WK: 0（无匹配）
    end
    WK-->>ING: None
```

1. `ingest` 在账本提交之后调 `wake(event)`；输入是 8.1 第 20 步的完整 `ExternalEvent`，此时事件已经可被 `since_seq` 读到。
2. `wake` 调装配层注入的 MCP `on_event(event)`；输入整条事件，输出同步匹配到的 `poll_id` 列表（跨线程调度时为空）。
3. MCP 工具面从挂起表取 `kind = event` 的挂起项；输入 `kind`，输出当前所有等外部事件的长轮询。
4. 挂起表返回 `PendingPoll` 列表；列表里可能包含不同 `types`、不同 `task_id`、不同 `source`、不同 `since_seq` 的等待者。
5. MCP 工具面逐项按 `filter` 匹配：`types` 为空或包含本事件类型、`task_id` 为空或等于本事件任务号、`source` 为空或等于本事件来源、`since_seq` 小于本事件 `seq`；四项都满足才算命中。
6. 有匹配时，MCP 工具面把命中项标记为就绪；输入是匹配的 `poll_id`，输出是状态变更。
7. 挂起表确认标记；被标记的 future 会在各自 `event.inbox` 恢复时继续执行。
8. MCP 工具面把同步匹配到的 `poll_id` 列表交回 `wake`；列表长度就是审计里的同步 `woken`，跨线程调用时为空、唤醒由事件循环随后完成。
9. 被唤醒的 `event.inbox` 继续执行，按自己的 `since_seq` 与 `types` / `task_id` / `source` 向账本读 `EventPage`；输入是查询条件，输出本次事件页。
10. 账本返回 `EventPage`；这一步是 MCP 工具面的读，不是入口的读，入口已经返回。
11. MCP 工具面把 `EventPage` 返回给订阅方 worker；长轮询结束，调用方拿到事件后用 `next_seq` 续取。
12. 无匹配时，MCP 工具面把 `0` 交回 `wake`；挂起项继续等，直到下一次事件或超时，入口不补发。
13. `wake` 把 `None` 交回 `ingest`；回调抛异常、超时或未注入都只写日志，`ingest` 继续审计与回执，不重试。

## 9. 处理流程

### 9.1 一次事件从入站到审计

```mermaid
flowchart TD
    A["收到一帧 / 一次触发"] --> B{"来源"}
    B -- "socket / CLI" --> C["读一行，限 64 KiB / 5 s"]
    B -- "timer" --> D["组 timer RawEvent"]
    B -- "file_changed" --> E["组 file_changed RawEvent"]
    C --> F{"JSON 对象且字段类型合法？"}
    F -- 否 --> R1["event.rejected：invalid_argument"]
    F -- 是 --> G["submit 入队"]
    D --> G
    E --> G
    G --> H{"队列有空位？"}
    H -- "外部来源且满" --> R2["回 unavailable，写 event.rejected"]
    H -- "内部来源且满" --> H2["等 1 s 重试"]
    H2 --> H
    H -- 是 --> I["ingest 取件"]
    I --> J{"来源在白名单？"}
    J -- 否 --> R3["event.rejected：denied"]
    J -- 是 --> K{"type 合法？"}
    K -- 否 --> R1
    K -- 是 --> L{"occurred_at 合法且不超前？"}
    L -- 否 --> R1
    L -- 是 --> L2{"task_id 为空或任务存在？"}
    L2 -- 否 --> R4["event.rejected：not_found"]
    L2 -- 是 --> M["normalize：规范 JSON、hash、received_at"]
    M --> N{"payload 超过 16 KiB？"}
    N -- 是 --> N2["archive_oversize：写 state/events/oversize/<hash>.json"]
    N -- 否 --> O
    N2 --> O["dedup_lookup"]
    O --> P{"命中？"}
    P -- 是 --> Q["返回首次 ExternalEvent，不落库、不唤醒"]
    P -- 否 --> R["append_event 落库"]
    R --> S{"提交成功？"}
    S -- 否 --> R5["event.rejected：unavailable / internal"]
    S -- 是 --> T["dedup_remember"]
    T --> U["wake(event)"]
    U --> V{"唤醒抛错或超时？"}
    V -- 是 --> V2["记应用日志，wake_result = error"]
    V -- 否 --> V3["wake_result = ok，woken = n"]
    V2 --> W["emit event.ingest"]
    V3 --> W
    W --> X["回执：event_id + seq"]
    Q --> X
    R1 --> Y["回执：error"]
    R2 --> Y
    R3 --> Y
    R4 --> Y
    R5 --> Y
```

说明：

- **坏帧在 `parse_frame` 就短路**，不进入队列；它仍然写一条 `event.rejected`，`args` 里只有传输方式、字节数与行 hash，不存原始内容。
- **队列满是唯一按来源分叉的失败**：外部回 `unavailable`，内部阻塞重试；后者不会把定时器或文件变化静默丢掉。
- **`normalize` 先于去重**：去重键需要 `payload_hash`，所以先规范 JSON、算 hash，再查表；命中时归档已经发生（同 hash 的原文直接复用，不重写），只是不再落库、不再唤醒。
- **`wake` 失败不回滚**：事件已提交，审计记 `wake_result = error`；订阅方会在下一次 `event.inbox` 超时后按 `since_seq` 取到，最多晚一个 `timeout_s`。
- **回执只表示「已落库」**：`ok = true` 不表示订阅方已经处理；需要确认消费的调用方去看审计或让订阅方回话。

### 9.2 启动、绑定 socket 与关闭

```mermaid
flowchart TD
    A["bootstrap"] --> B{"[events].enabled？"}
    B -- 否 --> B1["不建 socket、不启线程，事件读取仍可查账本"]
    B -- 是 --> C["校验配置：sources / timers / watches / socket 路径"]
    C -- 失败 --> E1["拒绝启动"]
    C -- 通过 --> D["建队列、去重表、定时器堆、监视基线"]
    D --> F["装配层注入 wake 回调"]
    F -- 失败 --> E1
    F -- 成功 --> G["起 ingest / timer_loop / watch_loop"]
    G --> H["建 state/run（0700）"]
    H --> I{"socket 路径已存在？"}
    I -- 否 --> K["bind + chmod 0600 + listen"]
    I -- 是 --> J{"是 socket 且连不上？"}
    J -- 否 --> E2["拒绝启动：文件未知或另一 hub 在跑"]
    J -- 是 --> J2["unlink 残留"]
    J2 --> K
    K -- 失败 --> L["停线程、删本次创建的文件、拒绝启动"]
    K -- 成功 --> M["起 accept 线程，进入运行期"]
    M --> N["close：置关闭标志"]
    N --> O["关监听、停 accept、unlink socket"]
    O --> P["停 timer_loop / watch_loop"]
    P --> Q["排空 event_queue，最多 shutdown_drain_s"]
    Q --> R{"还有请求？"}
    R -- 是 --> S["逐个置 unavailable"]
    R -- 否 --> T["join ingest，退出"]
    S --> T
```

说明：socket 放最后绑，保证第一帧进来时校验、账本、唤醒都已就绪；绑定失败按启动失败处理，不降级成「hub 在跑但收不到外部事件」。关闭时先断新连接、再停触发、最后排空队列，保证「已入队的事件要么落库、要么明确失败」。

## 10. 审计

入口只为**成功落库的事件**写一条 `event.ingest`；为每条被拒的帧/触发写一条 `event.rejected`。去重命中与只读查询不写审计。`layer = event`，字段按 top_design 5.27 的 `AuditRecord`：

| 字段 | 取值 |
| --- | --- |
| `ts` | 写记录的时间，UTC 毫秒 |
| `seq` | 审计日志自己的全局序号，不是事件的 `seq` |
| `schema_version` | `1` |
| `layer` | `event` |
| `kind` | `event.ingest` / `event.rejected` |
| `actor` | `meta.actor`：`external:<source>`；定时器 `external:timer`，文件监视 `external:fs` |
| `target` | 成功时 `ledger`；拒绝时 `event` |
| `task_id` | 事件的 `task_id`；没有则 `None` |
| `trace_id` | 入口为本次投递生成的 `trace_id`；回调日志里用同一个值 |
| `direction` | `in`（外部进 hub）；定时器/文件监视用 `internal` |
| `method` | `ingest`；拒绝时也写 `ingest`，具体阶段在 `args.stage` |
| `args_hash` | 审计按脱敏后、收缩前的 `args` 重算的 `sha256`；生产者不自行计算 |
| `args` | 见下方分阶段表；**不含载荷正文、不含文件内容** |
| `result` | `ok` / `error:<code>` |
| `duration_ms` | 从入队到回执（成功）或从收到到拒绝（失败） |

四个阶段分别记什么（都在同一条记录里，用顶层字段与 `args` 区分）：

| 阶段 | 记什么 | 不记什么 |
| --- | --- | --- |
| 接收 | `transport`、`source`、`bytes`、`line_hash`、`received_at` | 原始行、对端路径 |
| 归一化 | `type`、`task_id`、`payload_bytes`、`payload_hash`、`occurred_at`、`oversize`（是否归档） | 载荷正文、归档文件内容 |
| 落库 | `event_id`、`seq`、`ledger_result` | 账本 SQL、写事务细节 |
| 唤醒 | `woken`（`on_event` 同步匹配到的 `poll_id` 数；跨线程调度时为 0，不代表没唤醒）、`wake_result`（`ok` / `error` / `skipped`）、`wake_ms` | 订阅方列表、过滤条件 |

规则：

- **一条成功事件一条记录**：不按四阶段拆成四行。理由：审计量与事件量线性相关，四行会把 CI 与定时器的审计放大四倍，而四段信息都能放进同一行的字段里；按阶段检索先用拒绝记录的 `args.stage` 与成功记录里的对应字段，还不够时再拆。
- **失败由入口写**：外部系统没有审计能力，入口就是它面对账本的调用方，所以 `invalid_argument` / `denied` / `not_found` / `unavailable` / `internal` 的拒绝由入口写 `event.rejected`；账本自己的写入失败也由入口记，账本不重复记。拒绝记录的 `args.stage` 取 `parse`（坏帧）、`queue`（队列满）、`validate`（白名单/类型/时间/任务）、`ledger`（账本失败）四者之一，便于按环节检索。
- **唤醒失败仍算成功事件**：`result = ok`、`args.wake_result = error`；不把已提交的事件改成失败，也不写第二条记录。
- **去重命中不写**：它没有改变状态，只写应用日志（`event_id`、`payload_hash`、`source`）；需要追溯重投时查日志，不用审计。
- **正文只留 hash**：`payload`、文件内容、CLI 标准输入都不进 `args`；需要正文时按 `payload_hash` 去归档目录取，或去账本读 `external_events.payload`。
- **投递失败不回滚**：审计 `emit` 入队即返回；队列满时按审计组件的背压策略阻塞生产者，入口接受这一点，不跳过记录。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 状态机 | 5.8 的每条边都能走通：`received → validated → normalized → persisted → woken`；任一失败进入 `rejected`；`deduped` 不落库；`wake_failed` 仍以成功回执 |
| 校验 | 五个 `EventType` 全部接受，未知类型返回 `invalid_argument`；来源白名单命中/未命中；`task_id` 空、正数、不存在、0、负数；`occurred_at` 缺省、合法、无 `Z`、超前 6 分钟 |
| 帧 | 64 KiB 边界；超 64 KiB 回 `invalid_argument` 并关闭；非 JSON、JSON 数组、`payload` 为数组/字符串全部拒绝；一行后多余字节不读 |
| 载荷 | 16 KiB 边界；超限时账本 `payload = None`、`payload_hash` 可复算、归档文件按 `<sha256>.json` 命中；同 hash 不重写；归档失败回 `unavailable` 且不落库 |
| 去重 | 同键 300 秒内重投返回同一 `event_id`、不新增行、不唤醒；TTL 过期后新增一行；重启后同键会新增一行（已知）；定时器与文件监视不进去重表 |
| 定时器 | 1 秒最小间隔；固定频率不漂移；进程暂停后只发一条并带 `missed`；启动不补发；关闭信号能打断等待；`interval_s` 非法启动失败 |
| 文件监视 | `created` / `modified` / `deleted` 三种变化；连续写入去抖成一条；持续变化在 `max_debounce_ms` 后强制发；重启首轮只建基线；>1 MiB 不读内容、`content_hash = null` |
| 并发 | 8 个连接并发投递，`seq` 无重复、无空洞；第 9 个连接收到 `unavailable`；队列满时外部拒绝、内部阻塞；账本慢时读线程不被拖死 |
| 唤醒 | 有匹配、无匹配、多个等待者不同过滤、挂起表为空、回调未注册、回调抛异常、回调故意慢；每种情况下 `ingest` 都返回成功且审计有 `wake_result` |
| 审计 | 成功恰好一条 `event.ingest`；拒绝恰好一条 `event.rejected`；去重命中零条；`trace_id` 与回执一致；`args` 不含正文；`duration_ms` 非负 |
| 生命周期 | socket 文件 `0600`、目录 `0700`；残留死 socket 被清理、活 socket 拒绝启动、普通文件不删；关闭时队列排空、未处理请求回 `unavailable`；启动失败不留线程与文件 |
| 契约 | 回执字段与 7.1 一致；`event_id = evt-{seq}`；`received_at` 存在且不早于 `occurred_at`；错误码只来自 5.6 的集合；CLI 六种退出码各命中一次 |
| 恢复 | 重启后已落库事件全部可按 `since_seq` 读到；未落库请求消失；去重表为空；监视基线重建且不风暴；定时器从 `now + interval` 重新开始 |

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 的部件或链路 | 本文对应 |
| --- | --- |
| 事件入口的职责：socket / CLI / 定时器 / 文件变化，校验、归一化、落库、唤醒 | 1、5、7、8 |
| 订阅与直通：worker 长轮询、挂起、唤醒、游标补取 | 7.5、8.5、5.1、5.3 |
| 每个框在做什么：事件入口那一段 | 1、3、7.3、7.4 |
| 审计日志：事件入口「接收、归一化、落库、唤醒」 | 10 |
| 状态、持久化与失败模式：hub 重启、子进程、事件补取 | 5.1、5.7、9.2 |
| 权限与安全：只绑本机、文件权限、不暴露工具 | 6.1、5.1、5.7 |
| 零端口约束 | 1、7.1、7.2 |

### 12.2 与 top_design.md 的对应

| top_design 6.7 的接口 | 本文 | 说明 |
| --- | --- | --- |
| `ingest(raw: RawEvent) -> ExternalEvent` | 7.1–7.4 | 增加 `meta`；`RawEvent` 增加可选 `occurred_at`；按来源拆成四个入口；内部先 `submit` 入队，再由工作线程调 `ingest` |
| `wake(event: ExternalEvent) -> None` | 7.5 | 签名不变；装配层把 MCP 的 `on_event` 注入为回调，入口不 import `mcp_server` |

`RawEvent` / `ExternalEvent` / `EventType` 沿用 top_design 5.19 / 5.20 / 4.5；`received_at` 与 `occurred_at` 已同步进 top_design，见 12.4。

本文新增的进程内类型——`EventConfig`、`IngestRequest`、`IngestOutcome`、`DedupKey`、`DedupEntry`、`TimerSpec`、`TimerState`、`WatchSpec`、`WatchState`、`NormalizedEvent`——都只在入口内部使用，不扩 wire，也不改 6.7 的返回类型；需要跨部件传递的只有 `RawEvent`、`ExternalEvent` 与 `RequestMeta`。因此它们不列入 6.7 的接口总表，也不要求其它组件认识。

### 12.3 函数覆盖表

| 接口 / 入口 | 出现的图或流程 |
| --- | --- |
| 7.1 socket 入口 | 8.1（`socket_server`、`handle_conn`、`parse_frame`、`submit`、`event_queue`、`ingest`、`validate_raw`、`normalize`、`dedup_lookup`、`dedup_remember`、`任务账本`、`wake`、`MCP 工具面`、`挂起表`、`审计日志`）、9.1、9.2 |
| 7.2 CLI 入口 | 8.2（`cli_event`、`socket_server`、`handle_conn`）、9.1 |
| 7.3 定时器入口 | 8.3（`timer_loop`、`timer_heap`、`submit`、`event_queue`、`ingest`、`validate_raw`、`normalize`、`任务账本`、`wake`、`MCP 工具面`、`挂起表`、`审计日志`）、9.2 |
| 7.4 文件监视入口 | 8.4（`watch_loop`、`被监视文件`、`watch_state`、`submit`、`event_queue`、`ingest`、`validate_raw`、`normalize`、`任务账本`、`wake`、`MCP 工具面`、`挂起表`、`审计日志`）、9.2 |
| 7.5 wake | 8.5（`ingest`、`wake`、`MCP 工具面`、`挂起表`、`任务账本`、`订阅方 worker`）、10 |

`archive_oversize` 只出现在 9.1（超限分支）与 5.5；`bootstrap` / `set_wake_callback` / `close` 只出现在结构图、5.7 与 9.2。`dedup_lookup` / `dedup_remember` 在 8.1 与 9.1 出现，8.3 / 8.4 不经过它们（定时器与文件监视不去重）。

### 12.4 与上游文档的差异

以下是本文与上游文档的差异；已同步的标「已同步」，仍需上游 MR 跟进的标「待同步」。

- **已同步：`RawEvent.occurred_at`**：top_design 5.19 已补可选 `occurred_at`，缺省等于 `received_at`；本文 5.5 与 7.1–7.4 的字段与之一致。
- **已同步：`ExternalEvent.received_at`**：top_design 5.20 已补 `received_at`；任务账本的 `external_events` 已增列、`append_event` 已增参（见 5.2 与 task_ledger 7.12），入口负责给值。
- **已同步：`EventQuery.source`**：top_design 5.21 已加 `source`；structure「订阅与直通」的过滤三字段（`types`、`task_id`、`source`）与本文 8.5 的匹配、task_ledger 7.13 的过滤口径一致。
- **已同步：唤醒注入**：top_design 6.1 已把 `on_event(ExternalEvent)` 列为工具面暴露给事件入口的进程内回调，装配层把它注入入口的 `wake`；MCP 不提供 `register_wake_callback`。本文 5.7 / 7.5 / 8.5 按此表述，线程安全（`call_soon_threadsafe`）见 6.2。
- **已同步：审计粒度**：structure「审计日志」表把事件入口记成一条覆盖接收、归一化、落库、唤醒的记录；本文 10 写成一条 `event.ingest` 含四段摘要，两者一致。
- **已同步：socket 协议**：structure「订阅与直通」已写明 `state/run/events.sock`、`0600`、只接受同 uid、单行 64 KiB；本文 5.5 与 7.1 在此之上补了最多 8 连接与帧解析。
- **已同步：CLI 示例的类型值**：structure 的示例已改成 `alpaca_agent_hub event --type ci_status`，与 `EventType` 枚举和本文 7.2 一致。
- **已同步：`ingest` 的 `meta`**：top_design 6.7 已把签名写成 `ingest(raw: RawEvent, meta: RequestMeta)`，与本文 7.1–7.4 一致；`trace_id` 与 `actor` 由入口按来源生成。
- **已同步：超限载荷归档**：top_design 9 已写明「超过 16 KiB 的原始载荷由事件入口写到 `state/events/oversize/<sha256>.json`，账本只留 `payload_hash`」；本文 5.5 的路径、落库前写、内容寻址复用与清理归属（13.2 的维护任务）与之一致，task_ledger 7.12 只存哈希。
- **旧代码模型**：`src/agent_hub/hub/store.py` 的 `events` 表是会话事件（`session_id` / `kind` / `payload` / `ts`），`src/agent_hub/acp/events.py` 的 `HubEvent` 是 ACP 流事件，都与外部事件无关；实现时新建入口模块，不复用这两处字段。
- **旧规格**：spec.md 的「房间与待办」「事件表只追加用于回放」描述的是早期房间模型，已被 structure.md 的 `event.*` 与账本 `external_events` 取代；本文只对齐 structure.md / top_design.md，不实现房间模型。

## 13. 未决问题

### 13.1 已决策

- **只开 Unix socket，不开 TCP（2026-12-13）**：路径默认 `state/run/events.sock`，文件 `0600`、目录 `0700`，只接受与 hub 同 uid 的连接；一连接一帧，单行上限 64 KiB。理由：符合「零端口」与「只在本机投递」的边界，文件权限加 `SO_PEERCRED` 足够挡住其它用户；代价是不能跨机器投递，跨机器场景由调用方先落到本机再用 CLI/socket。
- **CLI 用 socket 发现 hub，不读 pid 文件（2026-12-13）**：路径优先级 `--socket` > `ALPACA_AGENT_HUB_EVENT_SOCKET` > 配置 > 默认；连接 1 秒、总等待 `--timeout`（默认 5 秒）；退出码 0/2/3/4/5/6 分别对应成功、本地参数错、hub 不可达、hub 拒绝、超时、内部错。理由：能连上就是活着，pid 文件会留下陈旧值；代价是每次投递多一次 `connect`，但这是本机调用，成本可忽略。
- **来源白名单由配置定义（2026-12-13）**：默认 `gitea` / `ci` / `timer` / `fs` / `cli` / `external`；不在名单返回 `denied`，空名单表示全部拒绝。理由：入口不是认证系统，但需要一条「只接受配置过的来源」的最低防线；代价是新增来源要改配置并重启。
- **载荷超 16 KiB 只留 hash 并落盘（2026-12-13）**：先写 `state/events/oversize/<sha256>.json`，再以 `payload = None` 落库；归档内容寻址、同 hash 复用，写失败按 `unavailable` 拒绝。理由：top_design 9 要求留档但不能把大载荷塞进账本行；内容寻址让订阅方按 `payload_hash` 就能找回原文。代价是归档目录需要额外清理策略。
- **归档清理归本模块的 P1 维护任务（2026-12-13）**：P0 只写不删；P1 增加 `cleanup_archive`，按 `[events].archive_retention_days`（默认 30 天）与目录容量双阈值删除最旧的归档文件，先删文件、再确认账本里对应的 `payload_hash` 已过期或已不可达，避免订阅方按 hash 找不到原文。理由：归档与 `external_events` 的生命周期不同步，交给账本 `maintain` 会让两个模块互相依赖；放在事件入口内，写与删由同一个配置控制。代价是 P1 之前容量靠运维。
- **`ExternalEvent` 增加 `received_at`（2026-12-13）**：入口收到时间与源头 `occurred_at` 分开，二者都落库；`occurred_at` 缺省等于 `received_at`。理由：补发/延迟投递需要区分「什么时候发生」与「什么时候收到」；代价是账本要加一列、`append_event` 加一个参数（见 12.4）。
- **`task_id` 非空就必须存在（2026-12-13）**：入口先查账本，不存在返回 `not_found`，不静默清空。理由：账本外键与 `event.inbox(task_id=...)` 的语义都要求任务存在；静默改字段会让订阅方按任务过滤时对不上。代价是「任务还没建就来的事件」会被拒，调用方应把这类事件当全局事件投（`task_id` 留空）。
- **去重用内存表，不用 `since_seq`（2026-12-13）**：键为 `(source, type, task_id, payload_hash)`，TTL 300 秒、容量 1024，只对外部推送生效。理由：`since_seq` 只能让订阅方少读，不能阻止账本多出一行；去重必须在落库前做。代价是重启后窗口丢失，重投会多一行；订阅方需要容忍内容重复（见 13.2）。
- **外部拒绝、内部阻塞的背压（2026-12-13）**：队列 256；socket/CLI 满则回 `unavailable`，定时器/文件监视满则每 1 秒重试直到入队或关闭。理由：外部请求可以重试，内部触发丢了就补不回来；两者用不同策略，避免丢文件变化。代价是账本长时间不可写时内部线程会一直等，关闭时靠标志退出。
- **`wake` 同步直调、不重试（2026-12-13）**：落库后在同一线程调装配层注入的 MCP `on_event`，预算 200 ms；抛错/超时只记日志与 `wake_result`，不重试、不回滚。理由：事件已在账本，订阅方超时后按 `since_seq` 能补；重试会把慢回调放大成队列堆积。代价是唤醒可能晚一个 `timeout_s`（默认 30 秒）。
- **唤醒注入与线程安全（2026-12-13）**：`wake` 的回调由装配层注入，被注入的是 MCP 的 `on_event(event) -> tuple[PollId, ...]`；MCP 不再提供 `register_wake_callback`，入口也不 import `mcp_server`。`on_event` 不在 MCP 的事件循环线程上时先 `call_soon_threadsafe`，匹配与唤醒都在事件循环里完成；入口只保证「已提交并已交给 MCP」，返回列表只表示同步匹配数（跨线程为空），不能当同步确认。理由：线程模型与事件循环模型的边界只能放在 MCP 侧，入口不持有挂起表；代价是唤醒动作发生在 MCP 的事件循环里。
- **入口只广播、过滤在 MCP（2026-12-13）**：`wake(event)` 传整条事件，`types` / `task_id` / `source` / `since_seq` 的匹配在工具面的挂起表里做；没有挂起项时 no-op。理由：入口不持有订阅者状态，过滤逻辑只应有一份。代价是每次事件都会唤醒所有 `kind=event` 的挂起项做一次匹配，匹配失败的长轮询继续等。
- **文件监视用轮询，不用 inotify（2026-12-13）**：`watch_poll_s` 默认 1 秒，`debounce_ms` 默认 500，签名 `(mtime_ns, size, inode)`；大于 1 MiB 的文件不读内容。理由：项目只有三个运行时依赖，inotify 要么引库要么用 ctypes 自封装，还要处理溢出与重命名；1 秒延迟对 Agent 任务够用。代价是检测延迟最多约 1.5 秒，且高频小文件变化会有轮询开销。
- **定时器用线程 + 堆（2026-12-13）**：`interval_s` 最小 1 秒，固定频率、`next_due = last_due + interval`，暂停后只发一条并带 `missed`，启动不补发。理由：不引调度库，堆加 `Condition.wait` 足够；固定频率避免延迟累积，合并补发避免重启风暴。代价是长时间停机后只得到一条「错过 n 次」的事件，细节需要订阅方自己再查。
- **每条成功事件一条审计（2026-12-13）**：`event.ingest` 含接收、归一化、落库、唤醒四段字段；拒绝写 `event.rejected`；去重命中不写。理由：与账本、注册表「一次成功状态变化一条」一致，避免四倍放大；四段信息用字段区分，够用时再拆。代价是检索单个阶段要读 `args.stage` 与相关字段。
- **启动时 socket 最后绑、失败即停（2026-12-13）**：先校验、注入回调、起线程，最后 bind；残留 socket 先探测再删；普通文件不删；绑定失败拒绝启动。理由：第一帧进来时整条链路必须就绪；「hub 在跑但收不到外部事件」比启动失败更难排查。代价是 socket 路径冲突会让 hub 完全起不来，需要运维先处理残留或另一个实例。
- **线程模型而非 asyncio（2026-12-13）**：socket 每连接一线程、定时器与文件监视各一线程、ingest 单线程，峰值约 12 条。理由：accept/read/stat 都是阻塞调用，线程模型与账本的同步接口一致，也避免把阻塞操作塞进事件循环。代价是与 `spec.md`「异步统一用 asyncio」不一致，需要在实现时集中管理线程生命周期（见 6.2）。

### 13.2 仍未决

- **去重表是否落库**：当前内存 + 300 秒，重启丢窗口，重投会多一行。选项是给账本加 `(source, type, task_id, payload_hash)` 的短时唯一键，代价是每次投递多一次读、且要处理过期清理。当前倾向上卷前先用内存，真实出现「重启后重复事件造成误判」再升级。
- **文件监视失败的那次变化**：`last_emitted` 在提交前更新，`submit` 失败或账本拒绝时这次变化可能永久丢失。选项是失败时回滚 `last_emitted` 让下次重发，代价是可能重复发；当前倾向保持「至少不重复」，把文件监视定位为提示而非权威。
- **配置热重载**：定时器、监视项、来源白名单目前都要重启。选项是监听配置文件/加管理命令；当前倾向不做，避免运行中换来源造成审计口径漂移。
- **多实例与自定义 socket**：同一状态目录只允许一个 hub；不同状态目录可以各跑一个，但 CLI 默认只找当前配置的那个。是否需要显式的实例名/注册表来发现多个 hub？当前倾向用 `--socket` 手工指定，不做自动发现。
- **批量帧**：socket 现在一连接一帧；如果 webhook 批量推送很频繁，是否需要一行多事件或连接内多帧？当前倾向不做，避免帧边界与回执语义变复杂。
- **唤醒公平性**：多个挂起项同时匹配时按挂起表遍历顺序唤醒，没有优先级。是否需要按任务优先级或等待时长排序？当前倾向先到先得，等出现饥饿再改。

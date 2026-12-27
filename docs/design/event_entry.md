# design spec：事件入口（非本期提案设计）

> 定位：本文对应 [proposal.md](../proposal.md) 第 1 节「外部事件输入」，描述的是**非本期**的未来设计，不是本期已实现或已承诺的能力。
> 当前 golden 口径：[structure.md](../structure.md)、[top_design.md](../top_design.md)、[mcp.md](../mcp.md)、[datatype.md](../datatype.md) 中没有事件入口，没有 `external_events` / `agent_event_cursors` 表，没有 `event.*` 工具。恢复这项能力时，先修改这四份 golden，再实现本文。
> 本期替代：外部世界有变化时，由用户或 lead session 把它转成一次带 `workspace` 的 `task.assign`；worker 的选择、恢复与休眠由调度核心处理，事件入口不在本期（见 [proposal.md](../proposal.md) 第 1 节）。
> 本文所有「拟新增」「未来设计」都属于 proposal 第 1 节，不是本期已实现或已承诺能力；与 golden 冲突时以 golden 为准。

## 1. 定位与非本期声明

事件入口是未来提案中的外部信号接入口：把本机 Unix 域套接字（Unix domain socket，下称 socket）、命令行、定时器与文件监视四类输入，统一校验、归一化为外部事件，写入拟新增的 `external_events` 表，并唤醒拟新增的 `event.inbox` 长轮询。它的范围来自 [proposal.md](../proposal.md) 第 1 节；本文只是在恢复该项时把方向细化到接口与流程，不是本期的验收依据。

| 本文提出的未来项 | 当前 golden 状态 |
| --- | --- |
| 事件入口（socket / 命令行 / 定时器 / 文件监视） | [structure.md](../structure.md) 与 [top_design.md](../top_design.md) 没有该部件；[proposal.md](../proposal.md) 第 1 节列为非本期 |
| `external_events` / `agent_event_cursors` 表 | [datatype.md](../datatype.md) 明确本期不建（D8、1.1）；当前只有 `user_tasks`、`tasks`、`task_events`、`lead_triggers`、`agents` 五张表 |
| `event.inbox` / `event.list` 工具 | [mcp.md](../mcp.md) 本期 11 个工具不含；本期限制写明不提供 `event.*` |
| 审计 `event` 层 | [top_design.md](../top_design.md) 5.23 的 `AuditRecord.layer` 当前只有 `worker` / `mcp` / `sched` / `ledger` / `lead` / `decision` / `hub` |
| 事件配额与归档 | [top_design.md](../top_design.md) 9 与 [structure.md](../structure.md) 当前不提供事件配额、事件归档目录 |

**恢复前置条件**：恢复外部事件输入时，先按 [proposal.md](../proposal.md) 的约定修改 [structure.md](../structure.md)（部件、通道、权限、审计与零端口边界），再修改 [top_design.md](../top_design.md)（类型、接口、配额、审计层取值）、[datatype.md](../datatype.md)（新增表与索引）与 [mcp.md](../mcp.md)（新增两个工具）；四份 golden 对齐后，再按本文实现。**本期不修改这些 golden，也不实现本文。**

## 2. 本期替代与边界

### 2.1 本期外部变化如何进入 hub

本期没有自动的外部事件入口。外部世界发生变化时，只有以下路径：

- 用户与 lead session 对话，lead 通过 `user_task.open(request)` 保存完整用户任务原文，再按需用带 `workspace` 的 `task.assign` 把外部变化转成一次（或多次）task 派给 worker session；点名 profile 时由调度核心复用同 profile、同 workspace 的空闲或休眠 worker，没有才通过 [worker 适配器](runtime_adapters.md) 拉起新 worker runtime。这是 proposal 第 1 节写明的本期替代。
- worker task 进入终态或出现待决策时，调度核心写 `lead_triggers`，由 lead 注入适配器经本机 `state/run/lead.sock` 交给 DSH lead 插件或 Claude Code channel 插件写进已有 lead session；这是 hub 内部的状态变化，不属于外部事件。
- worker 之间的通信不在本项目范围，由独立信息模块处理（proposal 第 8 节）。

事件入口与 worker 生命周期解耦：本期与未来事件入口都不直接派发任务、不直接写 `lead_triggers`、不启动 / 恢复 / 休眠 worker runtime；worker 的休眠与恢复只由调度核心按任务占用与 lead 点名触发（进程回收与休眠见 [process_manager.md](process_manager.md)）。未来事件入口会提供新的输入源，但不能改变本期这条闭环；恢复时不得绕过 `user_task.open` / `task.assign` 的任务归属规则。

### 2.2 本期明确不提供

- 不提供事件入口，不监听 `state/run/events.sock`，不提供 `alpaca_agent_hub event` 子命令。
- 不新增 `external_events` / `agent_event_cursors` 表，不建立事件游标。
- 不提供 `event.*` 工具，不支持事件长轮询与过滤。
- 不新增审计 `event` 层，不实现事件归档目录与清理。
- 不把外部变化自动转成 lead trigger；本期的 lead trigger 只由 worker task 终态与待决策产生，也不自动派发、恢复或休眠 worker。

## 3. 未来范围

恢复后的拟新增范围来自 proposal 第 1 节：

| 范围 | 拟新增内容 | 与当前 golden 的关系 |
| --- | --- | --- |
| 事件入口 | 本机 Unix socket、`alpaca_agent_hub event` 命令行、定时器、文件监视四类来源 | 新增部件与 CLI 子命令；本期只有 `run` 与 `mcp --stdio` |
| 归一化与去重 | 规范 JSON、`payload_hash`、`received_at`、短期去重表 | 新增内部处理与有限去重状态 |
| 读取接口 | `event.inbox` 长轮询与 `event.list` 分页查询、按类型 / task / 来源过滤 | 新增 MCP 工具；本期 11 工具不变 |
| 事件存储与游标 | `external_events` 追加表、`agent_event_cursors` 游标表 | 新增持久化表；本期五张表不变 |
| 归档与清理 | 超过 16 KiB 载荷写内容寻址归档目录，按保留期 / 容量清理 | 非本期，当前没有事件归档 |
| 审计 | 审计 `event` 层，成功事件 `event.ingest`、拒绝 `event.rejected` | 扩展审计层取值 |

## 4. 对 golden 的扩展点

### 4.1 扩展点总表

| 扩展点 | 类型 | 拟新增内容 | 需同步修改的 golden 文件 |
| --- | --- | --- | --- |
| `external_events` / `agent_event_cursors` | 持久化表 | 见 5.4 的表字段、索引与约束 | [datatype.md](../datatype.md)、[top_design.md](../top_design.md) |
| `EventType` / `RawEvent` / `ExternalEvent` / `EventQuery` / `EventPage` | 数据类型 | 事件枚举、原始输入、落库事件与查询 / 页类型 | [top_design.md](../top_design.md)（第 4、5 节）、[datatype.md](../datatype.md) |
| `event.inbox` / `event.list` | MCP 工具 | 长轮询、分页查询、过滤与错误契约 | [mcp.md](../mcp.md)、[top_design.md](../top_design.md) 6.1 |
| `on_event` 回调 | 部件间接口 | 事件入口落库后把事件交给 MCP 挂起表 | [top_design.md](../top_design.md) 6.1 / 6.8、[structure.md](../structure.md) |
| 事件入口组件 | 部件 | socket / CLI / 定时器 / 文件监视、队列、`ingest`、`wake` | [structure.md](../structure.md)（部件、通道、权限、审计、零端口） |
| `append_event` / `event_page` | 账本接口 | 写事件、读事件页 | [top_design.md](../top_design.md) 6.4、[datatype.md](../datatype.md) |
| 审计 `event` 层 | 审计扩展 | 新增 layer 取值与事件成功 / 拒绝记录字段 | [structure.md](../structure.md)（审计表）、[top_design.md](../top_design.md) 5.23 |
| `alpaca_agent_hub event` | CLI 子命令 | 向 socket 投递一行 JSON 并映射退出码 | [structure.md](../structure.md)、[top_design.md](../top_design.md) 6.8 |
| 配置 `[events]` | 配置 | socket 路径、来源白名单、定时器与监视项 | [structure.md](../structure.md)（配置与存储）、[top_design.md](../top_design.md) 6.8 |
| 事件配额 | top design 配额 | 帧、载荷、连接、队列、去重、定时器与监视上限 | [top_design.md](../top_design.md) 9 |

### 4.2 恢复时的修改顺序

1. 先改 [structure.md](../structure.md)：新增事件入口部件、数据通道、配置、权限边界与审计 `event` 层说明，并在「不在本期」中移除对应项。
2. 再改 [top_design.md](../top_design.md)：新增事件相关类型与枚举、MCP 工具接口、回调、账本读写接口、审计层取值与配额。
3. 再改 [datatype.md](../datatype.md)：按 5.4 新增 `external_events` 与 `agent_event_cursors` 两张表及其索引，并更新 D8 与表清单。
4. 再改 [mcp.md](../mcp.md)：在工具清单与逐项契约中加入 `event.inbox` / `event.list`，更新工具总数与「本期限制」说明。
5. 最后按本文实现事件入口与读取链路；实现时应以更新后的 golden 为准，本文只作设计方向与细节参考。

**本轮不改任何 golden 文件**；本文中的所有扩展点都保持「非本期」状态。

### 4.3 与当前 golden 的差异（全部为非本期扩展）

| golden 文件 | 当前口径 | 恢复本文时需做的变化（非本期） |
| --- | --- | --- |
| [structure.md](../structure.md) | 事件入口在 [proposal.md](../proposal.md)；CLI 只有 `run` 与 `mcp --stdio`；审计层不含 `event` | 新增事件入口部件与通道（socket / 定时器 / 文件监视），新增 `event` 审计层，新增 `event` 子命令，扩展零端口与权限说明 |
| [top_design.md](../top_design.md) | 无事件类型、无 `event.*` 工具、无 `on_event`、账本不实现外部事件、9 不提供事件配额 | 新增类型与枚举、6.1 的两个工具与 `on_event` 回调、6.4 的 `append_event` / `event_page`、6.8 的装配与 CLI、5.23 的 `event` 层、9 的事件配额 |
| [datatype.md](../datatype.md) | 只有五张表，D8 明确不建 `external_events` / `agent_event_cursors` | 新增两张表与索引，更新表清单、D8 与版本说明 |
| [mcp.md](../mcp.md) | 只有 11 个工具，不提供 `event.*` | 新增 `event.inbox` / `event.list` 的输入、返回与错误处理；更新「本期限制」 |

## 5. 设计方向

以下全部是恢复该项后的未来设计，不属于本期；列出的字段、默认值与上限都是方向性建议，恢复时以更新后的 golden 为准。本文用「拟新增」标注所有当前 golden 不存在的部件、表、工具与字段。

图 1：事件入口的未来结构（拟新增部分以「拟新增」标注）。

```mermaid
flowchart TB
    EXT["外部系统 / 运维脚本"]
    CLI["alpaca_agent_hub event<br/>（拟新增子命令）"]
    CFG["[events] 配置<br/>（拟新增）"]
    TASKS["tasks（本期已有）"]
    BOOT["装配层<br/>注入回调、启停线程"]
    RC["超限载荷归档目录<br/>state/events/oversize/（拟新增）"]

    subgraph ENTRY["事件入口（拟新增，非本期）"]
        SOCK["socket / CLI 接入<br/>state/run/events.sock"]
        TIMER["定时器"]
        WATCH["文件监视"]
        Q["有界队列"]
        ING["ingest<br/>校验 / 归一化 / 去重"]
        WK["wake"]
    end

    EE["external_events<br/>（拟新增表）"]
    CUR["agent_event_cursors<br/>（拟新增表）"]
    MCP["MCP 工具面<br/>event.inbox / event.list（拟新增）"]
    SUS["长轮询挂起表"]
    SUB["订阅方<br/>lead session / worker session"]
    AUD["审计日志<br/>layer=event（拟新增）"]

    EXT -- "一行 JSON / CLI 参数" --> CLI
    CLI -- "socket 投递" --> SOCK
    EXT -- "一行 JSON" --> SOCK
    CFG -- "socket 路径与权限" --> SOCK
    CFG -- "来源白名单" --> ING
    CFG -- "TimerSpec" --> TIMER
    CFG -- "WatchSpec" --> WATCH
    SOCK -- "帧 / 触发" --> Q
    TIMER -- "timer 事件" --> Q
    WATCH -- "file_changed 事件" --> Q
    Q -- "请求" --> ING
    ING -- "task_id 存在性" --> TASKS
    TASKS -- "存在 / not_found" --> ING
    ING -- "超限原文" --> RC
    RC -- "归档路径" --> ING
    ING -- "append_event" --> EE
    ING -- "wake(event)" --> WK
    WK -- "on_event" --> MCP
    MCP -- "event_page" --> EE
    MCP -- "读 / 推进游标" --> CUR
    MCP -- "注册 / 命中挂起项" --> SUS
    SUB -- "event.inbox / event.list" --> MCP
    MCP -- "EventPage" --> SUB
    ING -- "event.ingest / event.rejected" --> AUD
    MCP -- "工具调用审计（mcp 层）" --> AUD
    BOOT -- "set_wake_callback / 启停" --> ING
    BOOT -- "绑定 / 清理 socket" --> SOCK
    BOOT -- "校验配置" --> CFG
```

### 5.1 入口

未来事件入口（拟新增）包含四类来源：

- **本机 Unix socket**：拟新增 `state/run/events.sock`，目录 `0700`、文件 `0600`，只接受与 hub 同 uid 的连接；一连接一帧，单行上限 64 KiB；不监听 TCP。该 socket 与本期 MCP 的 `state/run/mcp.sock`、lead 注入的 `state/run/lead.sock` 是不同入口，本期没有前者。
- **命令行**：拟新增 `alpaca_agent_hub event` 子命令，向 socket 投递一行 JSON；本期 CLI 只有 `run` 与 `mcp --stdio`。socket 发现顺序建议为 `--socket` > 环境变量 > 配置 > 默认路径；连接不上按不可达处理，不靠陈旧的进程信息判断实例。
- **定时器**：拟新增配置项 `[events].timers`；`timer_loop` 按单调时钟固定频率触发，错过的拍用 `missed` 合并到下一次触发，启动时不补发。
- **文件监视**：拟新增配置项 `[events].watches`；`watch_loop` 轮询 `(mtime_ns, size, inode)` 签名，`debounce_ms` 去抖，启动首轮只建基线，大于 1 MiB 不读内容。

未来 `[events]` 配置（拟新增，方向性建议）：

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `enabled` | `bool` | 是否启用事件入口；关闭时不建 socket、不启线程，读取仍走账本 | `True` |
| `socket_path` | `str` | socket 文件路径，相对路径按 hub 工作目录解析 | `"state/run/events.sock"` |
| `socket_mode` | `int` | socket 文件权限 | `0o600` |
| `max_connections` | `int` | 同时处理的连接上限，1..32 | `8` |
| `queue_size` | `int` | 有界队列容量，16..4096 | `256` |
| `frame_limit_bytes` | `int` | 单行帧上限 | `65536` |
| `payload_limit_bytes` | `int` | 载荷规范 JSON 上限，超过时归档 | `16384` |
| `dedup_ttl_s` | `int` | 去重窗口秒数，0 表示关闭去重 | `300` |
| `dedup_capacity` | `int` | 去重表最大条数，64..8192 | `1024` |
| `sources` | `tuple[str, ...]` | 允许的来源白名单；空元组表示全部拒绝 | `("gitea", "ci", "timer", "fs", "cli", "external")` |
| `timers` | `tuple[TimerSpec, ...]` | 定时器定义，最多 32 个 | `()` |
| `watches` | `tuple[WatchSpec, ...]` | 文件监视定义，最多 32 个 | `()` |
| `watch_poll_s` | `int` | 文件轮询间隔秒数，1..60 | `1` |
| `archive_retention_days` | `int` | 超限归档保留天数（未来清理用） | `30` |
| `shutdown_drain_s` | `int` | 关闭时排空队列的截止秒数，1..30 | `5` |

### 5.2 归一化

未来入口把一次输入归一化为事件字段；`RawEvent`（拟新增类型）方向性定义如下：

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `type` | `EventType`（拟新增） | 事件类型；恢复时在 top_design 定义枚举，方向性取值含 `timer`、`file_changed`、`ci_status` 等 | 无 |
| `source` | `str` | 来源标识，1..64 B，匹配 `^[a-z0-9][a-z0-9._-]*$`，须在 `sources` 白名单 | 无 |
| `task_id` | `TaskId \| None` | 关联 task；非空时必须存在于 `tasks` | `None` |
| `payload` | `dict[str, object] \| None` | 不透明 JSON 对象；规范 JSON 上限 16 KiB | `None` |
| `occurred_at` | `Timestamp \| None` | 源头发生时间；缺省等于 `received_at`，必须是带 `Z` 的 UTC 毫秒，不早于 1970，不晚于当前 + 5 分钟 | `None` |

归一化规则（未来设计）：

- 载荷按 JSON 规范化（键排序、无多余空格、`ensure_ascii=False`、UTF-8），计算 `payload_hash`（`sha256:<hex>`）。
- `received_at` 在入口收到时取一次当前时间，之后不因处理耗时、重试、去重或唤醒而改变；`occurred_at` 缺省等于它。
- `task_id` 非空时先确认 task 存在，不存在返回 `not_found`，不静默改成 `None`。
- 载荷规范 JSON 超过 16 KiB 时先写超限归档，再以 `payload = None`、照常保存 `payload_hash` 落库（见 5.6）。

### 5.3 去重

未来用内存表做短时去重（拟新增内部结构，不落库）；判定键 `DedupKey` 方向性定义如下：

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `source` | `str` | 来源标识 | 无 |
| `type` | `EventType` | 事件类型 | 无 |
| `task_id` | `TaskId \| None` | 关联 task | `None` |
| `payload_hash` | `Sha256` | 规范 JSON 的摘要 | 无 |

- 键不含 `occurred_at` 与 `received_at`：外部系统重投通常不重算时间。
- 默认容量 1024 条、TTL 300 秒；`dedup_ttl_s = 0` 关闭去重；超容量淘汰最早插入项。
- 只对 socket 与 CLI 的外部推送去重；定时器与文件监视由入口单线程各产生一次，不进去重表。
- 命中时返回首次落库的 `ExternalEvent`，不写账本、不唤醒、不写审计；只记应用日志。
- 表在内存，hub 重启即空；重启窗口内的重投会多出一行，订阅方需要容忍内容重复（见 9.2）。

### 5.4 事件存储与游标

`external_events`（拟新增表，属于未来 `datatype.md` 扩展）方向性定义如下：

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `seq` | `Seq`（`INTEGER`） | 主键、自增；本表内递增，不跨表比较 | 无 |
| `event_id` | `str`（`TEXT`） | `evt-{seq}`；由账本分配，入口不自行编号 | 无 |
| `type` | `EventType`（`TEXT`） | 事件类型 | 无 |
| `source` | `str`（`TEXT`） | 来源标识 | 无 |
| `task_id` | `TaskId \| None`（`INTEGER`） | 关联 task；`None` 表示不关联；非空时指向 `tasks(task_id)` | `None` |
| `payload` | `dict[str, object] \| None`（`TEXT`，JSON 对象） | 载荷；超过 16 KiB 时为 `None`，原文在归档目录 | `None` |
| `payload_hash` | `Sha256`（`TEXT`） | 规范 JSON 摘要，始终存在 | 无 |
| `occurred_at` | `Timestamp`（`TEXT`） | 事件发生时间 | 无 |
| `received_at` | `Timestamp`（`TEXT`） | 入口收到时间 | 无 |

`agent_event_cursors`（拟新增表）用于记录订阅方读取到哪；它只表示读取进展，不影响 task 状态、结果与 lead trigger：

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId`（`TEXT`） | 主键；订阅方 agent；lead 与 worker 的订阅权限见 9.2 | 无 |
| `last_seq` | `Seq`（`INTEGER`） | 已交付的最后一条 `external_events.seq` | `0` |
| `updated_at` | `Timestamp`（`TEXT`） | 最近推进时间 | 无 |

存储约束与索引建议（未来）：

- `external_events` 只追加，不更新；`seq` 延续「各追加表各自自增、不跨表比较」的口径，与 `task_events`、`lead_triggers` 的 `seq` 互不比较。
- 建议索引：`ix_external_type_seq(type, seq)`、`ix_external_task_seq(task_id, seq)`、`ix_external_source_seq(source, seq)`。
- 入口只通过拟新增的账本接口 `append_event` 写入；读取通过 `event_page`，不在入口另存副本。
- 未来账本接口方向性签名：

```python
append_event(type: EventType, source: str, task_id: TaskId | None,
             payload: dict[str, object] | None, occurred_at: Timestamp,
             received_at: Timestamp, meta: RequestMeta) -> ExternalEvent
event_page(query: EventQuery) -> EventPage
```

图 2：未来一次外部投递的成功路径（socket / CLI 推送，去重未命中）。

```mermaid
sequenceDiagram
    autonumber
    participant EXT as 外部系统 / 运维脚本
    participant SOCK as socket / CLI 接入
    participant ING as ingest
    participant K as 事件账本
    participant WK as wake 回调
    participant MCP as MCP 工具面
    participant AUD as 审计日志

    EXT->>SOCK: 一行 JSON（≤ 64 KiB）
    SOCK->>SOCK: 校验帧与字段，生成 RawEvent 与 RequestMeta
    SOCK->>ING: 入队 IngestRequest
    ING->>ING: validate / normalize（规范 JSON、hash、received_at）
    ING->>ING: dedup_lookup（DedupKey）
    ING->>K: append_event(..., received_at)
    K-->>ING: ExternalEvent(event_id, seq)
    ING->>WK: wake(event)
    WK->>MCP: on_event(event)
    MCP-->>WK: 同步匹配数（woken）
    WK-->>ING: None（失败只记日志）
    ING->>AUD: emit(event.ingest)
    ING-->>SOCK: ExternalEvent
    SOCK-->>EXT: 一行回执（ok, event_id, seq）
```

1. 外部系统或运维脚本向拟新增的 socket 写一行 JSON（经 `alpaca_agent_hub event` 时由 CLI 转成同一 socket 请求）；输入是 `type`、`source`、`task_id`、`payload`、`occurred_at`，输出是一次待接入的请求。
2. 接入层校验帧大小（≤ 64 KiB）与 JSON 对象结构，生成 `RawEvent` 与入口生成的 `RequestMeta`（`actor = external:<source>`、`trace_id`）；失败按 7.2 返回 `invalid_argument`，不进入队列。
3. 接入层把请求放进有界队列并返回 future；队列满时外部来源立即返回 `unavailable`（内部来源的处理见 7.4）。
4. `ingest` 做校验与归一化：检查来源白名单、事件类型、`task_id` 存在性、`occurred_at`，生成规范 JSON、`payload_hash` 与 `received_at`；载荷规范 JSON 超过 16 KiB 时先写超限归档（见 5.6）。
5. `ingest` 用 `(source, type, task_id, payload_hash)` 查去重表；命中时直接返回首次事件，不写账本、不唤醒、不写审计（本图只画未命中路径，见 5.3）。
6. `ingest` 调拟新增的账本接口 `append_event(type, source, task_id, payload, occurred_at, received_at, meta)`；输入是校验归一化后的事件字段，输出等待写入结果。
7. 账本在写事务里分配 `external_events.seq`、生成 `event_id = evt-{seq}` 并插入事件，返回完整的 `ExternalEvent`。
8. `ingest` 在落库成功后调 `wake(event)`；输入是第 7 步的完整事件。此时事件已经提交，唤醒失败不回滚。
9. `wake` 通过装配层注入的回调调 MCP 工具面 `on_event(event)`；输入是整条事件，由 MCP 完成匹配后返回。
10. MCP 工具面按长轮询挂起项的过滤条件（`types` / `task_id` / `source` / `after_seq`）匹配并标记就绪，把同步匹配数（`woken`）交回 `wake`；没有挂起项时 no-op。
11. `wake` 把 `None` 交回 `ingest`；回调异常或超时只记应用日志与审计字段，不向上抛出。
12. `ingest` 向审计日志投递 `event.ingest`（拟新增 `event` 层），内容包含来源、类型、`task_id`、`payload_hash`、`event_id`、`seq`、`woken`、`wake_result` 与耗时；不含载荷正文。
13. `ingest` 用第 7 步的 `ExternalEvent` 完成 future，接入层据此准备回执。
14. 接入层向调用方写一行回执 `{"ok": true, "event_id": ..., "seq": ...}`；回执只表示已落库，不表示订阅方已消费。

### 5.5 长轮询与唤醒

未来读取接口（拟新增 MCP 工具，恢复时在 [mcp.md](../mcp.md) 写逐项契约）：

- **`event.inbox`**：长轮询。调用方给出 `types` / `task_id` / `source` 过滤条件、可选的 `after_seq` 与 `timeout_s`（建议 1..60，默认 30）；省略 `after_seq` 时从 `agent_event_cursors` 读取该 `agent_id` 的 `last_seq`。没有新事件时挂起，直到事件入口唤醒或超时；有事件时返回 `EventPage` 与 `next_seq`，并推进游标（原子性见 9.2）。
- **`event.list`**：只读分页查询 `external_events`，支持相同过滤条件与 `limit`（建议 1..200，默认 50）；不推进 `agent_event_cursors`，不触发唤醒，用于补读与排错。
- **过滤字段**：方向性沿用 `types` / `task_id` / `source` / `after_seq`；`after_seq` 表示只取 `seq` 更大的事件。是否增加 `user_task_id` 过滤与角色限制见 9.2。
- **唤醒**：事件入口只在账本提交成功后调 `wake`，经装配层注入的 `on_event(event)` 交给 MCP。MCP 按挂起项过滤条件匹配并标记就绪；过滤在 MCP 侧做，入口只广播整条事件。
- **失败不回滚**：`wake` 无错误通道；回调异常、超时或未注入时只记日志与审计字段，事件已提交、不回滚、不重投。订阅方按 `after_seq` / 游标补取。

图 3：未来 `event.inbox` 长轮询与游标推进。

```mermaid
sequenceDiagram
    autonumber
    participant C as 订阅方（lead session / worker session）
    participant M as MCP 工具面
    participant P as 长轮询挂起表
    participant E as 事件入口
    participant K as 事件账本
    participant CUR as agent_event_cursors

    C->>M: event.inbox(filter, after_seq, timeout_s)
    M->>K: event_page(filter, after_seq, limit)
    K-->>M: EventPage（空）
    M->>P: 注册长轮询挂起项（filter, after_seq）
    P-->>M: poll_id
    E->>M: wake(event) / on_event(event)
    M->>P: 按 filter 匹配挂起项
    P-->>M: 命中项
    M->>K: event_page(filter, after_seq, limit)
    K-->>M: EventPage（非空）
    M->>CUR: 推进游标（agent_id, 最后 seq）
    CUR-->>M: Ack
    M-->>C: EventPage（next_seq）
```

1. 订阅方（lead session 或 worker session，角色权限见 9.2）调拟新增的 `event.inbox`，输入过滤条件、`after_seq` 与 `timeout_s`；本图假设调用方显式给出 `after_seq`，省略时先读 `agent_event_cursors`。
2. MCP 工具面按过滤条件向拟新增的账本接口 `event_page` 读取 `external_events`；输入是 `types` / `task_id` / `source` / `after_seq` / `limit`。
3. 账本返回当前没有新事件（`EventPage` 为空）；如果已有事件，则直接返回页、不进入挂起路径。
4. MCP 工具面在长轮询挂起表登记一个挂起项（过滤条件与 `after_seq` 已冻结），输入本次请求条件，输出 `poll_id`。
5. 挂起表确认挂起并返回 `poll_id`；调用方保持等待，最多到 `timeout_s`。
6. 未来事件入口在账本提交成功后调 `wake(event)`，经 `on_event` 到达 MCP；输入是刚落库的完整事件。
7. MCP 工具面按挂起项的过滤条件匹配，输入本事件与挂起项列表，输出命中的挂起项。
8. 挂起表返回命中项，MCP 把对应挂起项标记为就绪。
9. 被唤醒的 `event.inbox` 重新向账本读取 `event_page`；输入仍是原过滤条件与 `after_seq`，输出本次事件页（非空）。
10. 账本返回 `EventPage`（非空），其中 `next_seq` 为本页最后一条事件的 `seq`。
11. MCP 工具面准备把 `agent_event_cursors` 中该 `agent_id` 的 `last_seq` 推进到本页最后的 `seq`；输入 `agent_id` 与目标序号，输出待提交的游标更新。
12. 游标表确认更新（`Ack`）；`event.inbox` 的事件读取与游标推进是否同一事务见 9.2。
13. MCP 工具面向订阅方返回 `EventPage`（含 `next_seq`），长轮询结束；订阅方按 `next_seq` 续取，未推进的游标不会丢事件。

### 5.6 归档与清理

- 载荷规范 JSON 超过 16 KiB 时，未来入口先写入 `state/events/oversize/<sha256 hex>.json`（内容寻址，文件权限 `0600`），账本只保存 `payload_hash` 与 `payload = None`；同一 hash 已存在时直接复用。
- 归档必须发生在写账本之前；归档失败按 `unavailable` 拒绝，事件不落库。账本失败留下的归档文件是无害的，可被后一次同内容事件复用。
- 归档路径可由 `payload_hash` 推导，订阅方按 hash 取回原文，不额外增加字段；超过 64 KiB 的原始帧在入站时就被拒，不会出现「归档了但读不完」。
- 未来清理：拟由事件入口的维护任务按 `archive_retention_days` 与目录容量双阈值清理归档；`external_events` 的保留期清理属于运维提案（[proposal.md](../proposal.md) 第 4 节），可能与归档生命周期不同步。恢复时需要同步 proposal 第 1 节的归档清理与第 4 节的表行保留期清理；二者如何联动、游标指向已清理事件时如何处理，见 9.2。

## 6. 依赖与调用方向

恢复后的未来依赖方向如下；本期 golden 中这些接口与表都不存在：

| 调用方 | 被调方 | 未来接口（拟新增） | 方向 | 说明 |
| --- | --- | --- | --- | --- |
| 外部系统 / 运维脚本 | 事件入口 | socket 一行 JSON / `alpaca_agent_hub event` | 同步请求 / 响应 | 只拿受理回执；回执失败不等于未落库 |
| 事件入口 | 任务账本 | `append_event(...)` / `task(task_id)` | 同步调用 | 落库前检查 task 存在性；`seq` 与 `event_id` 由账本分配 |
| 事件入口 | MCP 工具面 | `wake(event)` → `on_event(event)` | 回调，同步 | 装配层在启动时注入；入口不 import MCP |
| MCP 工具面 | 任务账本 | `event_page(EventQuery)` | 同步调用 | `event.inbox` / `event.list` 读 `external_events` |
| MCP 工具面 | 游标表 | 读 / 推进 `agent_event_cursors` | 同步调用 | `event.inbox` 使用；`event.list` 只读不推进 |
| 事件入口 | 审计日志 | `emit(AuditRecord)` | 入队即返回 | 拟新增 `event` 层 |
| 装配层 | 事件入口 | `set_wake_callback` / 启动与关闭 | 启动时 / 关闭 | 注入回调、启停线程、绑定 socket |
| 事件入口 | 配置 | 读 `[events]` | 启动时一次 | 运行期不热重载（见 9.2） |

- 事件入口只依赖标准库 socket / threading / queue / 文件系统、账本事件接口、审计 `emit`、装配层注入的 `on_event`，以及类型与错误码。
- 事件入口不 import 调度核心、注册表、worker 适配器或 lead 注入适配器，也不直接写 `lead_triggers`、不派发任务、不启动 / 恢复 / 休眠 worker runtime；本期的 lead trigger 只由 worker task 终态与待决策产生。未来是否让事件与 lead trigger 或 worker 生命周期联动，先改 golden 再实现（见 9.2）。
- 装配层负责把 `on_event` 注入为 `wake` 回调；入口不要求 MCP 提供额外的注册接口，也不 import `mcp_server`。

## 7. 审计与失败处理

### 7.1 审计

未来拟新增审计 `event` 层；本期 golden 的 `AuditRecord.layer` 没有这个取值。方向性约定：

| 项目 | 未来取值 | 说明 |
| --- | --- | --- |
| `layer` | `event`（拟新增） | 本期 golden 无此层 |
| `kind` | `event.ingest` / `event.rejected` | 成功事件一条 / 拒绝一条 |
| `actor` | `external:<source>` / `external:timer` / `external:fs` | 由入口生成，不接受报文自带 |
| `target` | `ledger` / `event` | 成功落库 / 拒绝 |
| `method` | `ingest` | 具体阶段放在 `args.stage` |
| `direction` | `in` / `internal` | 外部推送 / 定时器与文件监视 |
| `result` | `ok` / `error:<code>` | 唤醒失败仍为 `ok` |
| `args` | 接收、归一化、落库、唤醒摘要 | 不含载荷正文与文件内容 |

- 一条成功事件写一条 `event.ingest`，覆盖接收、归一化、落库、唤醒四段；不按阶段拆成多行。
- 拒绝记录由入口写 `event.rejected`，`args.stage` 取 `parse` / `queue` / `validate` / `ledger`；拒绝只使用现有错误码。
- 唤醒失败仍算成功事件：`result = ok`、`args.wake_result = error`，不把已提交事件改成失败，也不写第二条记录。
- 去重命中不写审计；它没有改变状态，只记应用日志。
- 正文只留 hash；需要原文时按 `payload_hash` 去归档目录取，或去账本读 `payload`。
- 审计 `emit` 的背压与写盘失败策略遵循未来恢复后的审计设计；审计投递失败不回滚已提交事件。

### 7.2 错误映射

未来入口只使用 [top_design.md](../top_design.md) 已定义的错误码；更细原因进应用日志与 `event.rejected` 的 `args.reason`，不发明新码。

| 错误码 | 未来触发点 | 调用方处理 |
| --- | --- | --- |
| `invalid_argument` | 帧超 64 KiB、JSON 不是对象、`type` 不在枚举、`source` 格式错、`payload` 不是对象、`occurred_at` 格式错或超前、`task_id` 非正整数 | 修报文后重试；不要用同参数循环重试 |
| `denied` | `source` 不在白名单、socket 对端 uid 与 hub 不同 | 改配置或换投递身份；重试同参数没有意义 |
| `not_found` | `task_id` 非空但账本里没有该 task | 去掉 `task_id` 当全局事件投，或先建 task |
| `unavailable` | 队列满、hub 正在关闭、账本拿不到写锁、归档写失败 | 退避后重试；重试可能命中去重 |
| `timeout` | 连接等落库结果超过等待上限 | 带同一载荷重试；先按 `payload_hash` 查 `event.list` 确认是否已落 |
| `internal` | 未预期异常 | 带 `trace_id` 报给 lead；入口已写 `event.rejected` |

`conflict` 在入口没有触发点：重复投递返回首次事件，不当冲突；`wake` 没有错误通道。

### 7.3 配额

| 字段 / 资源 | 上限 | 超限行为 |
| --- | --- | --- |
| socket / CLI 单行 | 64 KiB | `invalid_argument`，连接关闭，丢弃剩余字节 |
| `RawEvent.payload` | 16 KiB（规范 JSON） | 只存 `payload_hash`，原文归档，不拒绝 |
| `RawEvent.source` | 64 B | `invalid_argument` |
| `occurred_at` | 合法 UTC 毫秒，且不晚于当前 + 5 分钟 | `invalid_argument` |
| 并发连接 | `max_connections`（默认 8） | 超出的连接回 `unavailable` 后关闭 |
| 有界队列 | `queue_size`（默认 256） | 外部来源 `unavailable`；内部来源阻塞重试 |
| 去重表 | `dedup_capacity`（默认 1024） | 淘汰最早插入项 |
| 定时器数 | 32 | 启动时报错，不进入运行期 |
| 文件监视数 | 32 | 启动时报错，不进入运行期 |
| `TimerSpec.interval_s` | 1..86400 | 启动时报错 |
| `WatchSpec.debounce_ms` | 100..10000 | 启动时报错 |
| 在途请求 | 每连接 1 条 | 同一连接的第二行不读，直接关闭 |

### 7.4 失败处理

- **先提交后唤醒**：没有账本提交成功就不调 `wake`；账本失败时事件不落库、不唤醒。
- **归档在落库前**：先写归档文件再写账本；归档失败按 `unavailable` 拒绝。账本失败留下的归档文件可被后一次同内容事件复用。
- **队列背压**：socket / CLI 等外部来源队列满立即 `unavailable`；定时器 / 文件监视等内部来源阻塞重试，直到入队或关闭，避免丢掉不可重试的变化。
- **关闭**：停止接收、关闭并删除 socket、停内部触发、排空队列到截止时间；仍未处理的外部请求明确返回 `unavailable`，不留在半路。
- **重启**：已落库事件不丢，订阅方按 `after_seq` 补取；枚举队列里的未处理请求消失；去重表为空；文件监视首轮只重建基线，不补发历史变化。
- **启动校验**：校验 `[events]`、账本与审计就绪、注入 `on_event`；任一步失败拒绝启动，不静默降级。socket 放最后绑定，保证第一帧进来时链路已就绪。
- **单实例**：同一 socket 路径只允许一个入口实例；残留 socket 的探测与清理属于未来实现细节，普通文件不删。

## 8. 测试与验收要点

验收前置：

- 恢复该项前，四份 golden 已按 4.2 的顺序更新并通过各自校验；本章测试只在 golden 更新后才有效。
- 本期回归必须保持：MCP 仍是本期 11 个工具、SQLite 仍是五张表，不出现 `event.*`、`external_events`、`agent_event_cursors` 或 `event` 审计层。

| 层次 | 未来验收用例 |
| --- | --- |
| 状态机 | 一次事件可走通 `received → validated → normalized → persisted → woken`；任一失败进入 `rejected`；去重命中不落库；唤醒失败仍以成功回执 |
| 校验 | 事件类型枚举全部接受、未知类型 `invalid_argument`；来源白名单命中 / 未命中；`task_id` 空、正数、不存在、0、负数；`occurred_at` 缺省、合法、无 `Z`、超前 6 分钟 |
| 帧 | 64 KiB 边界；超 64 KiB 返回 `invalid_argument` 并关闭；非 JSON、JSON 数组、`payload` 为数组 / 字符串全部拒绝；一行后多余字节不读 |
| 载荷 | 16 KiB 边界；超限时账本 `payload = None`、`payload_hash` 可复算、归档文件按 `<sha256>.json` 命中；同 hash 不重写；归档失败返回 `unavailable` 且不落库 |
| 去重 | 同键 300 秒内重投返回同一 `event_id`、不新增行、不执行唤醒；TTL 过期后新增一行；重启后同键会新增一行（已知）；定时器与文件监视不进去重表 |
| 定时器 | 最小间隔 1 秒；固定频率不漂移；进程暂停后只发一条并带 `missed`；启动不补发；关闭信号能打断等待 |
| 文件监视 | `created` / `modified` / `deleted` 三种变化；连续写入去抖成一条；重启首轮只建基线；大于 1 MiB 不读内容、`content_hash = null` |
| 并发 | 多个连接并发投递，`seq` 无重复、无空洞；超过连接上限的连接被拒；队列满时外部拒绝、内部阻塞 |
| 唤醒 | 有匹配、无匹配、多个等待者不同过滤、挂起表为空、回调未注入、回调抛异常、回调故意慢；每种情况下事件入口都返回成功且审计有 `wake_result` |
| worker 关系 | 事件入口不派发 task、不写 `lead_triggers`、不启动 / 恢复 / 休眠 / 结束 worker runtime；worker 的触发与休眠恢复只由调度核心按任务与 lead 点名处理 |
| 审计 | 成功恰好一条 `event.ingest`；拒绝恰好一条 `event.rejected`；去重命中零条；`trace_id` 与回执一致；`args` 不含正文；`duration_ms` 非负 |
| 生命周期 | socket 文件 `0600`、目录 `0700`；残留死 socket 被清理、活 socket 拒绝启动、普通文件不删；关闭时队列排空、未处理请求返回 `unavailable`；启动失败不留线程与文件 |
| 契约 | 回执字段与本文一致；`event_id = evt-{seq}`；`received_at` 存在且不早于 `occurred_at`；错误码只来自现有集合；CLI 退出码映射符合恢复后的 golden 契约 |
| 恢复 | 重启后已落库事件可按 `after_seq` 读到；未落库请求消失；去重表为空；监视基线重建且不重复发；定时器从新排期开始 |
| 长轮询 | `event.inbox` 无新事件时挂起，被 `on_event` 唤醒后返回；`event.list` 不推进游标；多过滤条件命中 / 不命中；超时返回当前快照而不是错误（恢复时在 mcp.md 定具体返回） |

## 9. 未决问题

### 9.1 方向性取舍（仍属非本期）

以下取舍已在前一轮讨论中倾向采用，但在恢复该项并修改 golden 前都只是方向性建议，不是本期承诺：

| 取舍 | 方向 | 理由 |
| --- | --- | --- |
| socket 与 TCP | 只开本机 Unix socket，不开 TCP；文件 `0600`、目录 `0700`、只接受同 uid | 符合本期「零端口」与同 uid 信任边界；跨机器场景由调用方先落到本机 |
| CLI 发现入口 | 通过 socket 路径发现，不靠陈旧的进程信息；连接不上即不可达 | 能连上就说明入口在运行，避免陈旧信息误导 |
| 来源白名单 | 由配置定义，默认覆盖 `gitea` / `ci` / `timer` / `fs` / `cli` / `external`；空名单全部拒绝 | 入口不是认证系统，但需要最低防线；新增来源需改配置并重启 |
| 大载荷 | 超过 16 KiB 只留 hash，内容寻址落盘；先归档再落库 | 不能把大载荷塞进账本行；内容寻址让订阅方按 hash 找回原文 |
| `received_at` | 与源头 `occurred_at` 分开落库，缺省等于收到时间 | 补发 / 延迟投递需要区分发生时间与收到时间 |
| `task_id` | 非空必须存在，不存在返回 `not_found`，不静默清空 | 订阅方按 task 过滤时字段必须对得上 |
| 去重 | 内存表、键为 `(source, type, task_id, payload_hash)`、只对外部推送生效 | `after_seq` 只能让订阅方少读，不能阻止账本多一行；去重必须在落库前做 |
| 背压 | 外部来源拒绝（`unavailable`），定时器 / 文件监视内部阻塞重试 | 外部请求可重试，内部触发丢了补不回来 |
| 唤醒 | 落库后同步回调，失败只记日志、不重试、不回滚 | 事件已在账本，订阅方可按 `after_seq` 补取；重试会放大慢回调 |
| 审计粒度 | 一条成功事件一条 `event.ingest`，拒绝写 `event.rejected`，去重命中不写 | 与现有「一次成功状态变化一条」一致，避免四倍放大 |
| 启动与单实例 | socket 最后绑定，启动失败即停；正常关闭删除 socket，崩溃残留需探测 | 第一帧进来时整条链路必须就绪；单实例由 socket 文件保证 |
| 定时器与文件监视实现 | 线程 + 堆的固定频率定时器；文件监视用轮询而不是 inotify | 不引入额外依赖；1 秒轮询对 Agent 任务足够 |
| 唤醒注入与过滤 | 装配层注入 `on_event`；入口只广播，过滤在 MCP | 入口不持有订阅者状态，过滤逻辑只保留一份 |

### 9.2 仍未决

- **与 lead trigger 的关系**：未来事件到达后是否应写入 `lead_triggers`、是否经 lead 注入适配器与对应插件（DSH lead 插件或 Claude Code channel 插件）注入 lead session，还是只通过 `event.inbox` 由 lead / worker 主动读取？本期 lead trigger 只由 worker task 终态与待决策产生；若未来让事件触发 lead，必须定义与 user task / task 的归属、幂等、顺序与重复触发规则。当前倾向上只产生事件、由 lead 决定是否 `task.assign`，不直接写 lead trigger。
- **与 worker 触发 / 休眠 / 恢复的关系**：未来事件入口只负责接收、落库与唤醒读取，不直接派发任务、不写 `lead_triggers`、不启动 / 恢复 / 休眠 / 结束 worker runtime；worker 的占用、休眠与恢复仍由调度核心按任务与 `task.assign` 决定。若将来要让事件直接触发 worker 或影响休眠恢复，必须先改 golden 并定义归属、幂等与顺序。
- **事件订阅原子性**：`event.inbox` 读取事件页与推进 `agent_event_cursors` 是否同一事务？一次返回多条时游标推进到哪条？多个订阅方是否共用 `agent_id` 游标？崩溃后是重复投递还是丢事件？当前倾向至少一次投递，但未定。
- **保留期**：`external_events` 的保留期、超限归档文件清理、`agent_event_cursors` 指向已清理事件时如何重置；是否与 `tasks` / `user_tasks` 生命周期联动？当前归档清理与账本清理可能不同步。
- **权限**：lead session 与 worker session 哪些角色可调 `event.inbox` / `event.list`？worker 能否读取其他 task / user_task 的事件？`source` 白名单只表示配置接受，不是身份认证；socket 同 uid 是投递边界。恢复时需把角色与可见范围写进 mcp.md 与 structure.md。
- **事件是否可转成 task / user task**：未来是否允许事件入口直接生成 user task 或 task，还是只产生事件、由 lead 决定 `task.assign`？当前倾向后一种，保持入口不推进任务状态机。
- **去重表是否落库**：当前倾向内存 + 300 秒，重启丢窗口；选项是在账本加 `(source, type, task_id, payload_hash)` 的短时唯一键，代价是每次投递多一次读与过期清理。
- **文件监视失败的那次变化**：`last_emitted` 在提交前更新，提交失败或账本拒绝时这次变化可能永久丢失；选项是失败时回滚让下次重发，代价是可能重复发。
- **配置热重载**：定时器、监视项、来源白名单目前都要重启；选项是监听配置或加管理命令，当前倾向不做，避免运行中换来源造成审计口径漂移。
- **多实例与自定义 socket**：不同状态目录可以各跑一个入口，但 CLI 默认只找当前配置的那个；是否需要显式实例发现？当前倾向用 `--socket` 手工指定。
- **批量帧**：socket 一连接一帧；如果外部推送频繁，是否需要一行多事件或连接内多帧？当前倾向不做，避免帧边界与回执语义复杂。
- **唤醒公平性**：多个挂起项同时匹配时按挂起表顺序唤醒，没有优先级；是否需要按 task 优先级或等待时长排序？当前倾向先到先得。
- **事件类型与载荷契约**：`EventType` 的具体枚举值、各类型的 `payload` 字段是否需要在恢复时由 top_design 固定，还是保持不透明 JSON；当前倾向前者只固定枚举，载荷保持不透明。

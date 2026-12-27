# design spec：worker 运行时进程与休眠管理

> 组件级低层设计：把 [top_design.md](../top_design.md) 6.5 的 worker 适配器背后「一个活跃 worker 一个 runtime 进程如何启动、恢复、结束、休眠与回收」，以及 6.2 调度核心的 worker 回收、恢复前提细化到可实现的进程生命周期契约。
> 上游依据：[structure.md](../structure.md) 的「worker 休眠与恢复」「运行时适配面」「状态、持久化与失败模式」；类型与接口见 [top_design.md](../top_design.md) 5.4–5.7、5.29–5.31、6.2、6.3、6.5、6.8；工具契约见 [mcp.md](../mcp.md)；持久化字段见 [datatype.md](../datatype.md)；回收时机与占用判定见 [scheduler.md](scheduler.md)，休眠行与启动复位见 [registry.md](registry.md)。SDK 调用、profile / workspace 映射与 SDK 事件翻译由 [runtime_adapters.md](runtime_adapters.md) 负责；本文只写进程生命周期、空闲判定、休眠回收、会话恢复前提、孤儿清理、并发上限与失败策略。
> 本文只写设计契约，不含 Python 实现、SQL、SDK 版本细节与性能优化。术语：worker runtime 进程是 DSH SDK runtime 或 `claude` 子进程；worker session 是它承载、由注册表登记的会话。

## 1. 职责与边界

`WorkerProcessManager`（下称进程管理）是 hub 进程内、由 DSH worker 适配器与 Claude Code worker 适配器共用的低层部件。它把「每个活跃 worker 一个 runtime 进程」落成可管理的进程生命周期：启动、按同一 `session_id` 恢复、结束并保留会话、轮次空闲判定、休眠回收执行、全局进程上限、pid 戳与孤儿清理、启动恢复配合与关闭清理。它不创建或关闭 lead session，不解析 SDK 协议，不写任务账本或注册表。

负责：

- **进程启动与恢复**：按 `ProfileName`、`RuntimeKind`、`WorkspacePath` 与恢复时的 `SessionId`，经适配器注入的 `RuntimeProcessDriver` 拉起或恢复 runtime；启动前检查容量与一个 `agent_id` 一个存活进程，启动后记录进程身份与 SDK 会话号。
- **进程结束与会话保留**：执行调度核心经适配器下发的停止请求，覆盖休眠、取消、超时、权限 / 提问超时、回滚与关闭；成功结束只代表 runtime 进程退出且会话仍可恢复，不代表删除会话。
- **轮次空闲判定**：跟踪每个进程尚未结束的轮次与 SDK 空闲信号，在确有零在飞轮次且会话空闲时计算 `idle_at`，经注入的 `ProcessEventSink` 向适配器发出唯一一次 `on_idle`。
- **休眠回收执行**：调度核心掌握占用与宽限计时；宽限期到达且没有新任务时调用 `stop_worker(handle, "hibernate", meta)`，适配器转调本部件执行停止与会话落盘确认。本部件不自行判断任务占用，也不主动计时休眠。
- **容量与进程身份**：全局 `max_processes` 限制同时存活的 worker runtime 进程数；以 `process_token`、pid 戳（`state/run/agents/<agent_id>.pid`）与 `/proc` 校验识别自己拉起的进程。
- **异常与恢复判定**：接收适配器报告的进程退出 / 会话丢失，清理进程记录与 pid 戳，并按会话是否仍可恢复给出 `recoverable`；结果经 sink 交给适配器转成 `on_worker_lost`。
- **hub 重启与关闭**：启动时在被管进程接受 `start` / `resume` 前执行 `sweep_orphans()`，只回收上一代自己拉起且校验通过进程组；关闭时 `shutdown_all()` 终止受管 worker 进程，不自动恢复或重建运行时。

不负责：

- **不调用 DSH / Claude SDK**：SDK 启动、resume、结束、prompt、权限与原生提问事件均由 [runtime_adapters.md](runtime_adapters.md) 的 worker 适配器实现；本部件只定义驱动端口的进程语义，由适配器注入具体实现。
- **不选人、不派单、不推进任务状态**：不读 `tasks`、不判断完成、不选 profile / workspace、不写 `tasks` / `task_events` / `lead_triggers` / `agents`；`task.complete`、`mark_hibernated`、`mark_offline`、`release` 的调用归调度核心、MCP 工具面与注册表。
- **不创建、关闭、恢复或托管 lead session**：lead 始终由用户已有运行时承载，hub 只管理通过 SDK 拉起的 worker runtime。
- **不决定宽限期与占用**：宽限时长、「没有新任务」与「是否占用」由调度核心按注册表与 hub 配置判断；本部件只提供 `idle_at` 与停止执行。
- **不管理权限与人工决策**：权限四档、`ask.pending` / `ask.answer`、超时判定属于适配器的待决策层；本部件只在调度核心经适配器请求停止时结束进程。
- **不解析协议与日志内容**：不读 SDK 的 stdout / JSON-RPC 帧、不解析 prompt、不写 stderr 日志轮转或进程日志配额；运行时日志与运维属于 [proposal.md](../proposal.md)。
- **不提供 MCP 工具、不新增任务状态、不新增持久化表或错误码**：不新增 SQLite 表，不新增审计层；pid 戳是运行期文件，不是持久化表。

硬约束：**任何 `start` / `resume` 必须先拿到容量名额与 `process_token`，再写 pending pid 戳并调用驱动；任何正常停止只有在进程退出且会话落盘确认后才返回 `Ack(ok=true)`；一个 `agent_id` 同时最多一个存活 worker runtime 进程；进程管理不把任务状态或 worker 忙闲写进 SQLite。**

### 1.1 本期范围

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| 进程启动 | 接口 | `start`：容量检查、写进程记录、pending / active pid 戳、调用 driver 拉起新 runtime | 5.1、8.1 |
| 进程恢复 | 接口 | `resume`：校验同一 `session_id` / profile / workspace，按需恢复会话并记录新进程代 | 5.3、8.2 |
| 进程结束 | 接口 | `stop`：休眠、取消、超时、权限 / 提问超时、回滚、关闭统一结束 runtime 并保留会话 | 5.4、5.5、8.3 |
| 轮次空闲判定 | 机制 | 以未完成轮次与 SDK 空闲信号判定空闲，向适配器发出 `on_idle` | 5.2、8.3 |
| 休眠回收执行 | 机制 | 接受调度核心宽限期后的 `stop_worker("hibernate")`；不自行计时、不判断占用 | 5.4、8.3 |
| 全局进程上限 | 机制 | `max_processes` 容量预留与释放；超限返回 `unavailable`，不驱逐已有 worker | 5.6 |
| 进程退出 / 丢失 | 回调 | `note_process_exit` 清理记录与 pid 戳，计算 `recoverable`，经 sink 上报 `on_lost` | 5.5、8.4 |
| hub 重启与孤儿清理 | 机制 | 启动时 `sweep_orphans()` 只回收上一代校验通过的进程组；不自动 resume / 重建 | 5.7、8.5 |
| hub 关闭 | 接口 | `shutdown_all()` 终止受管 worker 运行时，不自动恢复、不改注册表 | 5.8、9.3 |
| 审计与测试 | 机制 | 复用 `worker` / `hub` 审计层；用假 driver、假 sink 与假 `/proc` 验证 | 10、11 |

### 1.2 非本期与提案

- **自动恢复与自动重建**：worker 会话丢失或恢复失败后的自动重建、自动 resume、自动重派、跨重启恢复队列任务与自动补投触发属于 [proposal.md](../proposal.md) 的容灾范围；本期恢复失败由 lead 决定新建或改派。
- **进程自动重启**：runtime 进程异常退出只上报 `on_worker_lost`，不自动重启、不重放轮次、不重派任务；是否恢复由 lead 点名后经调度核心 `resume_worker` 决定。
- **进程运维**：stderr 日志轮转、进程 / 日志配额、配置热重载、进程资源监控与专用看板属于 [proposal.md](../proposal.md) 的 worker 运行时运维；本期只处理进程生命周期与进程休眠，不处理日志轮转与进程监控。
- **远程与多机部署**：本期进程管理与 worker runtime 只支持同机同容器、同 uid 的本地环境；跨机、跨容器共享状态目录与 TCP 传输不在本期。
- **进程管理不引入新契约**：不新增 MCP 工具、任务状态、SQLite 表、错误码或审计层；能力不足时按现有错误码显式失败，不静默降级。
- **旧模式**：旧的独立 ACP 子进程 worker 提案已不适用；当前 worker 由 hub 通过 DSH / Claude SDK 启动。SDK 适配与接口翻译不在本文，见 [runtime_adapters.md](runtime_adapters.md)。

## 2. 依赖与调用方向

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| 调度核心 → worker 适配器 | 调用 | `open_worker` / `resume_worker` / `prompt` / `stop_worker`；调度核心不直接调用进程管理 | — |
| worker 适配器 → 进程管理 | 调用 | `start` / `resume` / `stop`、`begin_round` / `end_round` / `abort_round`、`note_sdk_idle`、`note_process_exit`、`snapshot` | — |
| 进程管理 → `RuntimeProcessDriver` | 调用 | `launch` / `resume` / `stop`；驱动实现由两个 worker 适配器提供，SDK 细节见 [runtime_adapters.md](runtime_adapters.md) | — |
| 进程管理 → `ProcessEventSink` | 回调 | `on_idle(agent_id, idle_at)`、`on_lost(agent_id, reason, recoverable)`；适配器实现并转发调度核心回调 | — |
| worker 适配器 → 调度核心 | 回调 | `on_round_finished`、`on_worker_idle`、`on_worker_lost`、`track_question`、`on_question_timeout` | — |
| 装配层 → 进程管理 | 初始化 / 关闭 | 构造并注入配置、driver、sink、审计；启动时 `sweep_orphans()`；关闭时 `shutdown_all()` | — |
| 进程管理 → 文件系统 / `/proc` | 单向 | 写 / 读 pid 戳、读进程身份与 `/proc/<pid>/environ` 校验标记；不写 SQLite | — |
| 进程管理 → 审计日志 | 单向投递 | `emit(AuditRecord)`；投递失败不改变已完成的进程状态 | — |
| 进程管理 → 注册表 / 任务账本 / 调度核心 | 无直接调用 | 不读任务、不改注册表、不投递 lead 触发；状态变化经适配器与 sink 交接 | — |

进程管理只依赖 `domain` 的纯类型、`errors` 的错误类型、装配层注入的配置、driver 端口、sink 端口与审计端口；它**不** import worker 适配器实现、调度核心、注册表、任务账本、MCP 工具面或第三方 SDK。两个 worker 适配器共享同一个进程管理实例，因此全局进程上限、pid 戳目录与孤儿清理对所有运行时统一生效；适配器不能绕过它直接启动第二个同 `agent_id` 的 runtime。

## 3. 设计结构

图中的箭头表示数据流，返回数据沿原边反向流动、只画一次。分区按进程管理的接口划分：启动 / 恢复区、停止区、空闲区、重启清理区与关闭区；公共的进程表、容量守卫、pid 戳、driver 端口、sink 端口与审计画在区外。worker 适配器负责 SDK 翻译，驱动端口负责 SDK 进程操作。

```mermaid
flowchart TB
    SCH["调度核心<br/>open_worker / resume_worker / stop_worker"]
    ADP["worker 适配器（DSH / Claude）<br/>SDK 事件翻译与接口实现"]
    ASM["装配层<br/>构造注入、sweep_orphans、shutdown_all"]
    AUD["审计日志"]
    CFG["hub 配置<br/>进程上限与超时"]
    PROC["文件系统与 /proc"]

    subgraph PM["WorkerProcessManager（hub 进程内共享）"]
        LIFE["start / resume / stop<br/>准入、调用 driver、回滚"]
        ROUND["round tracker<br/>begin_round / end_round / note_sdk_idle"]
        LOST["lost handler<br/>note_process_exit、recoverable"]
        SWEEP["OrphanSweeper<br/>sweep_orphans"]
        SHUT["shutdown_all"]
    end

    DRIVER["RuntimeProcessDriver（DSH / Claude 适配器实现）<br/>launch / resume / stop"]
    RT["worker runtime 进程<br/>每个活跃 worker 一个"]
    SINK["ProcessEventSink（适配器）<br/>on_idle / on_lost"]
    TABLE["ProcessTable<br/>agent_id → ProcessRecord"]
    CAP["CapacityGuard<br/>max_processes"]
    STAMP["PidStampStore<br/>state/run/agents"]

    SCH -->|"open_worker / resume_worker / stop_worker"| ADP
    ADP -->|"start / resume / stop"| LIFE
    ADP -->|"begin_round / end_round / note_sdk_idle"| ROUND
    ADP -->|"note_process_exit"| LOST
    LIFE -->|"占用 / 读取 / 更新"| TABLE
    LIFE -->|"检查与预留"| CAP
    LIFE -->|"写 / 删 pid 戳"| STAMP
    LIFE -->|"launch / resume / stop"| DRIVER
    DRIVER -->|"SDK 启动 / 恢复 / 结束进程"| RT
    RT -->|"退出 / 会话落盘 / 空闲事件"| ADP
    DRIVER -->|"RuntimeLaunch / ProcessExit"| LIFE
    ROUND -->|"更新未完成轮次"| TABLE
    ROUND -->|"on_idle"| SINK
    LOST -->|"清理记录 / 删 pid 戳"| TABLE
    LOST -->|"on_lost"| SINK
    SINK -->|"on_worker_idle / on_worker_lost"| ADP
    ADP -->|"回调"| SCH
    STAMP -->|"pid 戳文件"| PROC
    SWEEP -->|"读取并校验"| PROC
    SWEEP -->|"回收已确认的进程组"| RT
    SWEEP -->|"删除陈旧戳"| STAMP
    ASM -->|"启动前 sweep_orphans()"| SWEEP
    ASM -->|"关闭时 shutdown_all()"| SHUT
    SHUT -->|"停止存活记录"| LIFE
    CFG -->|"max_processes 与超时"| LIFE
    CFG -->|"sweep_grace_s"| SWEEP
    LIFE -.->|"emit(AuditRecord)"| AUD
    LOST -.->|"emit(AuditRecord)"| AUD
    SWEEP -.->|"emit(AuditRecord)"| AUD
    SHUT -.->|"emit(AuditRecord)"| AUD
```

说明：

- `start` / `resume` / `stop` 共用进程表与容量守卫；`start` / `resume` 先占位、写 pending pid 戳，再调用 driver；`stop` 负责进程结束与会话落盘确认。
- `round tracker` 只更新内存轮次与空闲时间；`sink` 回调由适配器在 hub 事件循环线程转发，进程管理不直接调用调度核心。
- `OrphanSweeper` 只在启动阶段运行；`shutdown_all` 只在关闭阶段运行；两者都不读 SQLite、不改注册表与任务。
- `ProcessEventSink` 的 `on_lost` 只用于非停止请求导致的进程退出 / 会话丢失；`stop` 失败通过返回值交给适配器，不伪造 `on_lost`（与 [runtime_adapters.md](runtime_adapters.md) 的失败映射一致）。

## 4. 运行时数据结构

以下类型都是 hub 进程内的进程管理内部结构，不跨进程、不写入 SQLite；跨部件类型沿用 [top_design.md](../top_design.md) 第 3–5 节。

### 4.1 ProcessConfig

进程管理从 hub 配置读取的只读参数；与 [runtime_adapters.md](runtime_adapters.md) 的同名超时共享同一份配置值，避免两套默认值。运行期不重载。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `max_processes` | `int` | 同时存活的 worker runtime 进程上限 | `32` |
| `start_timeout_s` | `int` | 等待 driver `launch` 返回会话与进程标识的上限 | `30` |
| `resume_timeout_s` | `int` | 等待 driver `resume` 返回的上限 | `30` |
| `stop_timeout_s` | `int` | 等待进程退出与会话落盘确认的上限 | `5` |
| `sweep_grace_s` | `int` | 孤儿清理时 `SIGTERM` 后等待再 `SIGKILL` 的宽限 | `5` |
| `pid_dir` | `str` | pid 戳目录，默认 `state/run/agents` | `state/run/agents` |

休眠宽限期 `hibernate_grace_s` 属于调度核心的回收策略，由 hub 配置提供并由调度核心计时；进程管理只接收 `on_worker_idle` 与停止请求，不持有该计时器。

### 4.2 ProcessState

进程记录的生命周期状态；不是任务状态，也不写入 `agents` 表。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `STARTING` | `str` | 已预留容量与 pid 戳，正在等待 driver 拉起 / 恢复 | 无 |
| `RUNNING` | `str` | runtime 进程存活，会话号已知；轮次是否在飞由 `rounds` 区分 | 无 |
| `STOPPING` | `str` | 已收到停止请求，正在等待进程退出与会话落盘 | 无 |
| `STOPPED` | `str` | 进程已退出、会话落盘确认，记录保留作幂等查询 | 无 |
| `FAILED` | `str` | 启动失败或意外丢失；可能保留 pid 供后续清理 | 无 |

### 4.3 ProcessRecord

进程管理内存中一个 `agent_id` 的当前进程记录；不落 SQLite。会话恢复所需的 profile / runtime / workspace / session_id 以注册表为准，本记录只保留当前运行代的事实。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 在册 worker 逻辑名，进程表主键 | 无 |
| `runtime` | `RuntimeKind` | 当前进程所属运行时 | 无 |
| `profile` | `ProfileName` | 启动 / 恢复时使用的 worker profile 名 | 无 |
| `workspace` | `WorkspacePath` | 进程绑定的 workspace | 无 |
| `state` | `ProcessState` | 当前进程生命周期状态 | `ProcessState.STARTING` |
| `session_id` | `SessionId \| None` | driver 返回的 SDK 会话号；启动成功后必填 | `None` |
| `process_token` | `str` | 本代进程的随机标识，用于 pid 戳、marker env 与旧进程归属校验 | 无 |
| `pid` | `int \| None` | runtime 进程号 | `None` |
| `pgid` | `int \| None` | runtime 进程组号，用于强制信号与孤儿回收 | `None` |
| `boot_id` | `str \| None` | 宿主本次启动标识，读自 `/proc/sys/kernel/random/boot_id` | `None` |
| `start_ticks` | `int \| None` | `/proc/<pid>/stat` 的进程启动时间，防止 pid 复用 | `None` |
| `argv_hash` | `Sha256 \| None` | 进程命令行规范化的摘要 | `None` |
| `runtime_ref` | `object \| None` | driver 返回的不透明 SDK 句柄，只用于 `driver.stop` | `None` |
| `started_at` | `Timestamp \| None` | 本代进程启动时间 | `None` |
| `idle_since` | `Timestamp \| None` | 最近一次进入空闲的时间；非空闲为 `None` | `None` |
| `sdk_idle` | `bool` | 适配器是否报告当前 SDK 会话空闲 | `False` |
| `rounds` | `dict[RoundId, Timestamp]` | 已提交、尚未结束的轮次 | `{}` |
| `stop_reason` | `str \| None` | 最近一次停止原因；运行中为 `None` | `None` |
| `session_persisted` | `bool \| None` | 最近一次停止 / 退出时 driver 报告的会话落盘结果 | `None` |
| `updated_at` | `Timestamp` | 最近一次变更时间 | 无 |

### 4.4 ProcessSnapshot

`snapshot()` 返回的只读快照，供适配器日志、排障与测试断言使用；不暴露给 MCP 工具面。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 进程对应的 worker | 无 |
| `runtime` | `RuntimeKind` | 运行时类型 | 无 |
| `profile` | `ProfileName` | 启动 profile | 无 |
| `workspace` | `WorkspacePath` | 绑定 workspace | 无 |
| `state` | `ProcessState` | 当前生命周期状态 | 无 |
| `session_id` | `SessionId \| None` | 当前会话号 | `None` |
| `pid` | `int \| None` | 当前进程号 | `None` |
| `started_at` | `Timestamp \| None` | 本代启动时间 | `None` |
| `idle_since` | `Timestamp \| None` | 进入空闲的时间 | `None` |
| `open_rounds` | `int` | 未结束轮次数 | `0` |
| `stop_reason` | `str \| None` | 最近停止原因 | `None` |
| `updated_at` | `Timestamp` | 最近变更时间 | 无 |

### 4.5 ProcessIdentity

driver 在启动 / 恢复返回的进程身份信息，是 pid 戳与孤儿校验的依据。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `pid` | `int` | runtime 进程号 | 无 |
| `pgid` | `int` | runtime 进程组号；应与 `pid` 同组，供按组回收 | 无 |
| `boot_id` | `str` | 宿主启动标识 | 无 |
| `start_ticks` | `int` | `/proc/<pid>/stat` 的启动时间 | 无 |
| `argv_hash` | `Sha256` | 进程命令行规范化后的摘要 | 无 |

### 4.6 PidStamp

`state/run/agents/<agent_id>.pid` 文件内容，一行规范 JSON；目录 `0700`、文件 `0600`，原子替换写入。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `schema_version` | `int` | pid 戳格式版本 | `1` |
| `agent_id` | `AgentId` | 进程对应的 worker | 无 |
| `runtime` | `RuntimeKind` | 运行时类型 | 无 |
| `process_token` | `str` | 与进程环境 marker 相同的归属标识 | 无 |
| `phase` | `str` | `pending`（已完成占位、尚未拿到进程身份）或 `active`（已记录进程身份） | `"pending"` |
| `pid` | `int \| None` | runtime 进程号；pending 阶段为 `None` | `None` |
| `pgid` | `int \| None` | 进程组号；pending 阶段为 `None` | `None` |
| `boot_id` | `str \| None` | 宿主机启动标识 | `None` |
| `start_ticks` | `int \| None` | `/proc/<pid>/stat` 启动时间 | `None` |
| `argv_hash` | `Sha256 \| None` | 命令行摘要 | `None` |
| `started_at` | `Timestamp` | 本代启动时间 | 无 |
| `workspace` | `WorkspacePath` | 启动时的 workspace，排障用 | 无 |

### 4.7 ProcessStartSpec 与 ProcessResumeSpec

适配器调用 `start` / `resume` 时传入的进程请求；`meta` 作为单独参数传递。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 新 worker 或在册休眠 worker 的逻辑名 | 无 |
| `profile` | `ProfileName` | hub 配置中的 worker profile 名 | 无 |
| `runtime` | `RuntimeKind` | 由 profile 选定的运行时 | 无 |
| `workspace` | `WorkspacePath` | hub 校验后的绝对工作目录 | 无 |
| `session_id` | `SessionId \| None` | 仅 `resume` 必填，必须沿用休眠前的会话号 | `None` |

### 4.8 ProcessHandle

`start` / `resume` 成功返回的进程句柄；适配器把它与 top_design 的 `SessionHandle` 关联，供后续 `stop_worker` 使用。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 进程所属 worker | 无 |
| `session_id` | `SessionId` | 本次启动 / 恢复得到的 SDK 会话号 | 无 |
| `runtime` | `RuntimeKind` | 运行时类型 | 无 |
| `workspace` | `WorkspacePath` | 绑定 workspace | 无 |
| `process_token` | `str` | 本代进程标识，用于拒绝过期句柄 | 无 |
| `started_at` | `Timestamp` | 本代启动时间 | 无 |

### 4.9 RuntimeLaunchRequest

进程管理传给 `RuntimeProcessDriver` 的启动 / 恢复请求；driver 只负责 SDK 调用，不重新做容量 / 身份判定。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `mode` | `str` | `open` 或 `resume` | 无 |
| `agent_id` | `AgentId` | worker 逻辑名，用于 SDK 的 shim 身份 | 无 |
| `profile` | `ProfileName` | 供 driver 解析 profile 的运行时配置 | 无 |
| `runtime` | `RuntimeKind` | 运行时类型 | 无 |
| `workspace` | `WorkspacePath` | SDK 工作目录与会话绑定值 | 无 |
| `session_id` | `SessionId \| None` | `resume` 时的既有会话号 | `None` |
| `process_token` | `str` | 本次进程标识 | 无 |
| `marker_env` | `dict[str, str]` | 需注入进程环境的归属标记，默认 `ALPACA_HUB_PROCESS_TOKEN=<token>` | `{}` |
| `meta` | `RequestMeta` | 追踪号与调用方，供 driver 审计串联 | 无 |

### 4.10 RuntimeLaunch

driver 启动 / 恢复成功后返回的结果。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session_id` | `SessionId` | SDK 会话号；`resume` 时应与传入值一致 | 无 |
| `runtime_ref` | `object` | driver 私有 SDK 句柄，进程管理不解释 | 无 |
| `identity` | `ProcessIdentity` | 进程号、进程组与 `/proc` 校验信息 | 无 |
| `started_at` | `Timestamp` | 进程启动时间 | 无 |

### 4.11 ProcessExit

进程退出与会话落盘结果；用于正常停止、异常退出通知与关闭收尾。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `exit_code` | `int \| None` | 归一化退出码；信号终止为 `128 + signal` | `None` |
| `reason` | `str` | 退出原因短句，如 `exited`、`signaled`、`sdk_lost` | 无 |
| `session_persisted` | `bool` | SDK 是否确认会话历史仍可恢复 | `False` |
| `at` | `Timestamp` | 退出 / 丢失时间 | 无 |

### 4.12 SweepReport

`sweep_orphans()` 的返回摘要，用于启动日志与测试断言。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `scanned` | `int` | 扫描到的 pid 戳文件数 | `0` |
| `killed` | `int` | 确认属于上一代并已回收的进程组数 | `0` |
| `skipped` | `int` | 校验不通过、只删除戳或无法处理的文件数 | `0` |
| `removed_files` | `int` | 已删除的 pid 戳文件数 | `0` |
| `finished_at` | `Timestamp` | 扫描结束时间 | 无 |

## 5. 契约

### 5.1 进程生命周期与独占

进程记录状态迁移如下；`starting → running` 需要 driver 返回有效的 `RuntimeLaunch`，`running → stopped` 需要 driver 确认进程退出且会话落盘。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `无记录 → STARTING` | 迁移 | `start` / `resume` 在容量检查与在台检查通过后写占位与 pending pid 戳 | — |
| `STARTING → RUNNING` | 迁移 | driver 返回 `RuntimeLaunch`，进程身份校验通过，写 active pid 戳并保存 `session_id` | — |
| `STARTING → FAILED` | 迁移 | driver 启动失败 / 超时或标识校验失败；回滚占位与 pid 戳，删除记录 | — |
| `RUNNING → STOPPING` | 迁移 | 收到 `stop`；停止接受新的 `begin_round`，记录停止原因 | — |
| `STOPPING → STOPPED` | 迁移 | driver 报告进程退出且 `session_persisted=true`；删除 pid 戳 | — |
| `STOPPING → STOPPING` | 迁移 | 停止失败或超时；保持 `STOPPING`，保留记录与 pid 戳，返回 `unavailable`，不伪造丢失回调 | — |
| `RUNNING → FAILED` | 迁移 | 适配器报告进程意外退出 / 会话丢失；清理 pid 戳并经 sink 上报 `on_lost` | — |
| `STOPPED / FAILED → STARTING` | 迁移 | 同一 `agent_id` 的新 `start` / `resume`；新进程代替换旧记录与 token | — |
| 同一 `agent_id` 重复启动 | 拒绝 | 状态为 `STARTING` / `RUNNING` / `STOPPING` 时返回 `conflict`，不拉起第二个进程 | — |
| 过期句柄停止 | 拒绝 | `handle.session_id` 或 `process_token` 与当前记录不一致时返回 `conflict` | — |

- **唯一写入方**：`ProcessTable` 与 pid 戳只由进程管理写；适配器不直接修改进程记录、不自行写 pid 戳。
- **串行化**：同一 `agent_id` 的 `start` / `resume` / `stop` 与退出通知在 hub 事件循环内串行；并发的同代 `stop` 共享同一个停止过程，不重复发信号。
- **无自动重启**：进程退出后不自动拉起新进程；`STOPPED` / `FAILED` 记录只作为幂等查询与重试依据，直到同 `agent_id` 再次 `start` / `resume`、或 hub 关闭清空内存。

### 5.2 轮次空闲判定

- **轮次登记**：适配器在准备向 SDK 提交 prompt 时调用 `begin_round(agent_id, round_id)`；`round_id` 使用 `PromptTicket` 将返回的轮次号。提交失败时调用 `abort_round`，SDK 轮次结束（正常、错误或取消）时调用 `end_round(agent_id, round_id, at)`。
- **排队也占用**：已登记但尚未真正开始的轮次仍记在 `rounds` 中；因此任务结束后立刻派来的新任务不会被误判为空闲。
- **空闲条件**：记录状态为 `RUNNING`、`rounds` 为空且适配器已报告 `sdk_idle=true` 时，进程进入空闲，`idle_since` 取触发这次转换的时间，并通过 sink 发出唯一一次 `on_idle(agent_id, idle_at)`。
- **退出空闲**：任何新的 `begin_round` 清除 `idle_since` 与 `sdk_idle`；`stop`、意外退出或错误清理也清除空闲状态，但不发出新的 `on_idle`。
- **适配器职责**：SDK 的轮次结束、错误、空闲事件由适配器翻译后调用上述钩子；进程管理按 `round_id` 去重，重复或迟到的 `end_round` / `abort_round` 忽略。适配器不自行判定「无在飞轮次」，也不绕过 `rounds` 直接报告空闲。
- **与占用无关**：进程管理不知道当前任务号与占用；即使 worker 仍持有任务，只要进程级空闲条件成立仍会发出 `on_idle`。调度核心必须结合注册表占用与宽限条件决定是否回收（见 [scheduler.md](scheduler.md)）。

### 5.3 会话落盘与恢复前提

- **会话与进程分离**：对话历史由 DSH / Claude 的 SDK 会话存储保存，路径与隔离方式由 [runtime_adapters.md](runtime_adapters.md) 管理；hub 只在注册表保存 `session_id`、`profile`、`runtime`、`workspace` 与 `hibernated`。进程管理不读取、不复制、不删除会话存储，也不在 SQLite 中保存会话内容。
- **正常停止的确认**：`stop` 只有在 driver 报告进程已退出且 `session_persisted=true` 时返回 `Ack(ok=true)`；此时进程管理删除 pid 戳并保留 `session_id` 给注册表。会话尚未确认落盘时不得返回成功，也不得让调度核心误以为可以 `mark_hibernated`。
- **恢复前提**：`resume` 前由调度核心确认注册表行为 `idle` + `hibernated=true` 且 `session_id` 非空、profile / runtime / workspace 与注册表一致；进程管理再检查同一 `agent_id` 无存活 / 停止中进程、容量未满、hub 未在关闭。driver 负责校验 SDK 会话是否存在、损坏、版本不兼容与运行时可用性。
- **恢复成功**：沿用同一 `agent_id`、`session_id`、`profile`、`runtime`、`workspace`，只生成新的 `process_token`、pid 戳与进程记录；不新会话、不换 workspace、不换 profile。恢复成功后由调度核心登记 / 占用；进程管理不写注册表。
- **恢复失败**：driver 返回错误或超时；进程管理回滚占位与 pid 戳、删除新进程记录（若已拉起半成品则先回收），返回 `unavailable`。不自动改用新会话或新 worker；调度核心据此置 worker `offline`、任务 `failed` 并写 lead 触发，由 lead 决定新建或改派。
- **配置变化**：恢复使用当前 hub 配置中的 profile 映射；是否保存旧 profile 快照、运行时 / preset 版本变化的兼容处理留到 13.2 与 [spec.md](../spec.md) 的低层设计约束。

### 5.4 宽限回收与休眠执行

- **计时在调度核心**：进程管理发出 `on_idle(agent_id, idle_at)` 后，调度核心按 hub 配置的回收宽限期计时，并结合注册表判断「没有新任务」；本部件不持有宽限定时器，也不主动调用 `stop`。
- **回收触发**：宽限期到达且该 worker 未被占用时，调度核心调用 `stop_worker(handle, "hibernate", meta)`，适配器转调 `stop`。若期间新任务占用或产生新的 `begin_round`，调度核心取消这次回收；进程管理不会把该进程当作已休眠。
- **宽限超时仍停止**：任务已释放但进程轮次迟迟不空闲时，调度核心仍可在规则约定的宽限后调用 `stop_worker`；`stop` 不要求 `rounds` 为空，会丢弃未完成轮次并结束进程，不发出轮次结束回调，也不把进程退出当作任务完成。
- **成功后的分工**：`stop` 返回 `Ack(ok=true)` 表示进程退出且会话落盘确认；调度核心随后调用注册表 `mark_hibernated(agent_id, meta)`。进程管理不写注册表，不自行标记休眠；被 `blocked` 任务占用的 worker 在停止后仍由调度核心维持占用并标记休眠。
- **休眠后行为**：会话保持可恢复，worker 在注册表中为 `idle` + `hibernated=true`（或被 `blocked` 任务占用时 `busy` + `hibernated=true`）；进程管理不保留存活进程，也不在后台自动恢复。下一次 `resume` 按 5.3 重新校验。

### 5.5 停止原因与失败策略

停止原因由适配器从 `stop_worker` 的 `reason` 透传，进程管理只记录与审计，不根据原因改任务状态；调度核心才是任务状态与注册表状态的决定方。常见原因和语义如下：

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `hibernate` | 原因 | 任务完成并释放占用后按宽限回收结束进程；成功后由调度核心标记休眠 | — |
| `cancel` | 原因 | lead 撤回任务，结束占用中的 runtime，保留会话 | — |
| `timeout` | 原因 | 任务截止或轮次超时，结束 runtime，保留会话 | — |
| `blocked` | 原因 | 权限或原生提问超时按拒绝处理后结束 runtime；任务由调度核心置 `blocked` | — |
| `rollback` | 原因 | 启动 / 恢复 / 登记失败后清理半成品进程 | — |
| `shutdown` | 原因 | hub 关闭时终止受管 worker 进程 | — |

- **停止成功**：进程退出且会话落盘确认；删除 pid 戳、状态 `STOPPED`、清除未完成轮次与 `sdk_idle`；返回 `Ack(ok=true)` 并写 `worker.process_stop` 审计。不触发 `on_round_finished` 或 `on_idle`。
- **停止失败 / 超时**：在 `stop_timeout_s` 内未确认退出与会话落盘时，保持 `STOPPING`，保留记录与 pid 戳（供重试 / 后续孤儿清理），返回 `Ack(ok=false, error=unavailable)`。**不**通过 sink 伪造 `on_lost`，与会话仍在的可能路径一致；调度核心按自己的失败路径重试或报告。若后续适配器收到真正的进程退出，再按意外退出 / 丢失路径清理。
- **停止中的轮次**：进入 `STOPPING` 后拒绝新的 `begin_round`；适配器已有在飞轮次的回调和待决策关闭由适配器按其契约处理，进程管理不重复发送 `on_round_finished`。
- **意外退出 / 丢失**：适配器收到 SDK 进程退出或会话丢失后调用 `note_process_exit(agent_id, reason, recoverable, at)`。进程管理清理进程记录与 pid 戳，经 sink 发出 `on_lost(agent_id, reason, recoverable)`；`recoverable=true` 表示仍可按 `session_id` 恢复，`false` 表示会话已丢失。调度核心据此置 `idle` + `hibernated` 或 `offline`，并对活动任务置 `failed`、写 lead 触发。
- **失败分类**：启动 / 恢复失败在 driver 或适配器侧分类，进程管理不新增错误码。权限拒绝属于适配器四档处理，不进入本部件；本部件不产生 `denied` / `timeout` 业务错误，等待超时映射到 `unavailable`。

错误映射：

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `invalid_argument` | `ErrorCode` | profile 未配置、runtime / workspace / session_id / reason 非法或缺失 | 无 |
| `conflict` | `ErrorCode` | 同 `agent_id` 已有存活 / 停止中进程；过期 `ProcessHandle`；恢复时 workspace / session 不匹配 | 无 |
| `unavailable` | `ErrorCode` | 容量已满、driver 启动 / 恢复失败或超时、停止超时、会话无法确认落盘、hub 正在关闭 | 无 |
| `internal` | `ErrorCode` | 未预期异常；带 `trace_id` 查 hub 日志 | 无 |

进程管理不使用 `not_found`（`snapshot` 无记录返回 `None`，停止无存活进程按幂等成功）与 `denied`；`timeout` 仅由调度核心的轮次 / 任务超时使用。

### 5.6 全局进程上限与容量

- **计数口径**：`max_processes` 只统计 worker runtime 进程；`STARTING`、`RUNNING`、`STOPPING` 以及退出未确认的 `FAILED` 进程都继续占用名额，直到确认退出或回滚；`STOPPED` 不占名额。lead session 与 MCP shim 子进程不单独计数。
- **预留原子性**：`start` / `resume` 在调用 driver 之前同时完成容量预留与 `agent_id` 在台检查；两者在事件循环内一次判定，避免并发启动超限。
- **超限行为**：容量不足时直接返回 `unavailable`，不排队、不驱逐已有的空闲 / 休眠 / 忙碌 worker，也不自动杀掉其他运行时；适配器把错误交给调度核心，由调度核心按派发退避重试，耗尽或明确不可重试时结束任务并通知 lead。
- **释放时机**：启动失败回滚、正常停止确认、意外退出清理时释放名额；只释放本记录预留的名额，不误释放其他 `agent_id` 的记录。
- **上限范围**：本期只有全局上限；按 profile、运行时或 workspace 的分项上限不在本期。

### 5.7 hub 重启、pid 戳与孤儿清理

- **hub 重启口径**：进程管理的进程表是内存态，重启后为空；不自动 resume、不自动重建运行时、不重新附加旧 SDK 会话。注册表由装配层 / 调度核心按 [structure.md](../structure.md) 与 [datatype.md](../datatype.md) 的启动恢复处理：上一运行 `running` / `blocked` 任务置 `failed` 并写 lead 触发，`queued` 任务不自动派发，有 `session_id` 的 worker 置 `idle` + `hibernated`，`offline` 保持；未投递 lead 触发继续保留。进程管理不读 / 不改这些表。
- **pid 戳**：`state/run/agents/<agent_id>.pid`，目录 `0700`、文件 `0600`；用临时文件 + rename 原子替换。启动前写 `pending` 戳，拿到进程身份后写 `active` 戳；正常停止确认、回滚或意外退出清理时删除；停止失败保留。
- **启动清理时机**：装配层在 worker 适配器与调度核心开放前调用 `sweep_orphans()`；此后再接受 `start` / `resume`。进程管理在清理完成前不允许新进程启动，避免同一个 `agent_id` / 进程组出现两代。
- **归属校验**：只处理本状态目录下自己的 pid 戳；`active` 戳需同时匹配 `boot_id`、`pid` 存在、`pgid`、`start_ticks`、`argv_hash`，并能在 `/proc/<pid>/environ` 读到对应的 `ALPACA_HUB_PROCESS_TOKEN`；全部匹配才判定为上一代 hub 的进程组。`pending` 戳按 `process_token` 在 `/proc/*/environ` 中查找候选进程，再按实际 `pid` / `pgid` / `start_ticks` 校验。
- **回收动作**：对确认的进程组发 `SIGTERM`，等待 `sweep_grace_s` 后对仍未退出的发 `SIGKILL`；删除对应 pid 戳并写 `hub.process_sweep` 审计。只按记录的进程组发信号，不按进程名杀，不触碰 lead、其他 hub 或不属于本状态目录的进程。
- **不匹配处理**：解析失败、`boot_id` 不一致、`/proc` 不存在、`pgid` / 启动时间 / 命令行摘要不符、marker 缺失或环境不可读时，只删除陈旧 pid 戳，不发信号；无法访问 `/proc` 时记录日志并跳过。宁可留下现场，也不误杀。
- **部署边界**：判定依赖 Linux `/proc` 与同机 `/proc` 可见性；容器内 pid 命名空间、`boot_id` 可得性与多个 hub 共享同一状态目录的处理见 13.2。本期不支持跨机器共享状态目录。

### 5.8 hub 关闭

- 装配层先停止 MCP 输入与调度核心，再让两个 worker 适配器停止接收新请求，随后调用 `shutdown_all(meta)`；进程管理置关闭标记，拒绝新的 `start` / `resume`。
- `shutdown_all` 对全部存活 / 停止中记录发起停止：先走 driver 的 SDK 停止语义，等待进程退出与会话落盘；超时则按记录的进程组发 `SIGTERM` / `SIGKILL`，释放名额并删除已确认的 pid 戳。不自动重启、不自动 resume、不调用 sink 的 `on_idle` / `on_lost`，不写注册表或任务状态。
- 关闭成功后保留的会话仍由 SDK 存储保存；下一轮 hub 启动按 5.7 与注册表启动恢复处理，`running` / `blocked` 任务失败、有会话的 worker 置休眠。hub 正常关闭不主动把注册表写成 `offline` 或 `hibernated`，避免在调度核心已停止后产生新的语义写入。
- 关闭期间 `stop` 的等待同样受 `stop_timeout_s` 约束；不能终止的进程保留 pid 戳，交由下次启动的孤儿清理处理；`shutdown_all` 记录失败计数并返回 `Ack`，不无限等待。

## 6. 身份与权限

- **调用方固定**：只有装配层（构造、`sweep_orphans`、`shutdown_all`）、DSH / Claude worker 适配器（`start` / `resume` / `stop`、轮次与退出钩子）以及两个适配器实现的 `RuntimeProcessDriver` / `ProcessEventSink` 能到达本部件。MCP 工具面、lead、worker 与 lead 插件都不能直接调用进程管理；不开放端口、不注册工具。
- **进程身份**：`agent_id` 由调度核心分配并来自在册 worker；`process_token` 由进程管理为每代进程随机生成、不复用；它同时写入 pid 戳与进程环境标记（`ALPACA_HUB_PROCESS_TOKEN`）。适配器必须把它注入 SDK 子进程环境；进程管理校验 marker 与进程组身份后才清理，不凭名字或 `agent_id` 直接杀进程。
- **信任边界**：与 hub 其余部分相同，为本机同 uid 加状态目录权限（`0700` / `0600`）；不配置跨机令牌，不监听 TCP。worker 进程由 hub 用对应 SDK 拉起，运行在同一个信任域；lead 运行时与 lead 凭据不由本部件管理。
- **凭据**：worker 的凭据环境变量由适配器按 profile 引用从 hub 环境 / `.env` 读取并注入 SDK 进程，见 [runtime_adapters.md](runtime_adapters.md)；进程管理只传递自己的 marker env，不读取、不保存、不记录凭据值，也不在审计中记录环境变量内容。lead 的凭据由用户运行时自行管理。
- **权限边界**：进程管理不裁决权限、不执行四档、不处理提问；它只响应调度核心经适配器转发的停止，超时后的权限拒绝与任务 `blocked` 由适配器待决策层与调度核心完成。进程管理不得因为进程空闲或容量紧张绕过这些规则终止任务。
- **数据边界**：SDK stdout / stderr、prompt、工具入参与 worker 输出都按数据对待；本部件不解析、不重写、不拼入系统指令，也不把 worker 输出当成权限同意。审计只记进程元数据与状态摘要。
- **最小权限**：清理只读取 `/proc` 中当前 uid 可读的进程信息；只对本模块确认的进程组发信号；不向 hub 自身进程组或 `pgid <= 1` 发送信号。

## 7. 接口规格

约定：`meta` 是 [top_design.md](../top_design.md) 5.3 的 `RequestMeta`；异步失败抛带 `ErrorEnvelope` 的 `WorkerAdapterError`，`Ack` 型接口把错误放在 `Ack.error`；所有方法在 hub 事件循环线程调用。适配器与 driver、sink 的跨边界类型见第 4 节；跨部件对外契约仍是 [top_design.md](../top_design.md) 6.5 的适配器接口与 6.2 / 6.3 的回调。

### 7.1 方法总览

```python
# 由 worker 适配器调用
async def start(spec: ProcessStartSpec, meta: RequestMeta) -> ProcessHandle
async def resume(spec: ProcessResumeSpec, meta: RequestMeta) -> ProcessHandle
async def stop(handle: ProcessHandle, reason: str, meta: RequestMeta) -> Ack
def begin_round(agent_id: AgentId, round_id: RoundId) -> bool
def end_round(agent_id: AgentId, round_id: RoundId, at: Timestamp) -> None
def abort_round(agent_id: AgentId, round_id: RoundId) -> None
def note_sdk_idle(agent_id: AgentId, at: Timestamp) -> None
def note_process_exit(agent_id: AgentId, reason: str, recoverable: bool,
                      at: Timestamp) -> None
def snapshot(agent_id: AgentId) -> ProcessSnapshot | None
# 由装配层调用
def sweep_orphans() -> SweepReport
async def shutdown_all(meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `start` | 接口 | 新建 worker runtime 进程并返回 `ProcessHandle` | — |
| `resume` | 接口 | 按同一 `session_id` 恢复休眠 worker 的进程 | — |
| `stop` | 接口 | 结束进程并等待会话落盘，保留会话；幂等 | — |
| `begin_round` / `end_round` / `abort_round` | 钩子 | 维护未完成轮次，触发空闲判定 | — |
| `note_sdk_idle` | 钩子 | 适配器报告 SDK 会话空闲；重算空闲并最多发一次 `on_idle` | — |
| `note_process_exit` | 钩子 | 适配器报告意外退出 / 会话丢失，清理并上报 `on_lost` | — |
| `snapshot` | 查询 | 返回当前进程快照或 `None` | — |
| `sweep_orphans` | 启动 | 扫描 pid 戳并回收上一代确认的进程组 | — |
| `shutdown_all` | 关闭 | 停止全部受管 worker 进程，不自动恢复 | — |

### 7.2 start 与 resume

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `spec.agent_id` | `AgentId` | 目标 worker；必须满足注册表名称格式，且当前无存活 / 停止中进程 | 无 |
| `spec.profile` | `ProfileName` | hub 配置中的 worker profile；driver 按它解析 SDK 配置 | 无 |
| `spec.runtime` | `RuntimeKind` | 运行时类型；必须与 profile 的运行时一致 | 无 |
| `spec.workspace` | `WorkspacePath` | 必须为已校验的绝对工作目录；恢复时与注册表绑定一致 | 无 |
| `spec.session_id` | `SessionId \| None` | 仅 `resume` 必填；恢复不得换会话号 | `None` |
| `meta` | `RequestMeta` | 追踪号与调用方；用于审计串联 | 无 |

- **成功**：`start` 返回全新进程代与 `session_id`；`resume` 返回同一 `session_id`、新的 `process_token` 与进程身份。返回前已完成 active pid 戳写入与 `worker.process_start` / `worker.process_resume` 审计。
- **失败**：`invalid_argument`（profile / runtime / workspace / session_id 非法）、`conflict`（同 `agent_id` 已有存活 / 停止中进程，或恢复绑定不一致）、`unavailable`（容量满、driver 启动 / 恢复失败或超时、hub 关闭）。失败路径必须回滚半成品进程与 pid 戳，不留 live 记录；`resume` 失败不自动新建会话。
- **超时**：等待 driver 的时间超过 `start_timeout_s` / `resume_timeout_s` 视为失败；若 driver 已返回部分身份信息，进程管理按记录的进程组尝试回收，然后删除记录与戳。driver 仍负责清理自己的 SDK 句柄。

### 7.3 stop

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `handle` | `ProcessHandle` | 必须匹配当前进程的 `agent_id`、`session_id` 与 `process_token` | 无 |
| `reason` | `str` | 停止原因短句，写审计；不改变任务 / 注册表 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

- **成功**：进程退出且 `session_persisted=true`；状态 `STOPPED`，删除 pid 戳，返回 `Ack(ok=true)`；调用方负责 `mark_hibernated` / 释放占用等注册表动作。
- **无存活进程**：返回 `Ack(ok=true)`（幂等），不写审计、不改注册表；过期句柄与当前进程不一致时返回 `conflict`。
- **失败**：停止超时或 driver 无法结束进程时保留当前记录与 pid 戳，状态保持 `STOPPING`，返回 `Ack(ok=false, error=unavailable)`；不调用 sink 的 `on_lost`。后续重试 `stop` 与下一次启动的孤儿清理可清理残留。
- **副作用边界**：不修改 `tasks` / `agents` / `lead_triggers`，不关闭 lead session，不删除会话存储。

### 7.4 轮次与退出钩子

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `begin_round(agent_id, round_id)` | 钩子 | 在提交 SDK prompt 前登记轮次；返回 `false` 表示进程不在 `RUNNING` 或正在停止，适配器不得提交 | — |
| `end_round(agent_id, round_id, at)` | 钩子 | SDK 轮次结束（正常 / 错误 / 取消）时移除轮次并重算空闲 | — |
| `abort_round(agent_id, round_id)` | 钩子 | prompt 未提交或提交失败时移除轮次；不产生 `on_round_finished` | — |
| `note_sdk_idle(agent_id, at)` | 钩子 | 报告 SDK 空闲；只有 `rounds` 为空且状态为 `RUNNING` 才进入空闲 | — |
| `note_process_exit(agent_id, reason, recoverable, at)` | 钩子 | 意外退出 / 会话丢失；清理记录与 pid 戳并上报 `on_lost` | — |

- `begin_round` 接受新轮次后立即把 `sdk_idle` 置 `false` 并清除 `idle_since`；`end_round` / `abort_round` 对未知 `round_id` 或已结束轮次幂等忽略。
- 正常 `stop` 进入 `STOPPING` 时清空 `rounds` 与空闲状态；适配器不再为这些轮次调用 `end_round`。`stop` 调用仍在等待时到达的进程退出按停止结果处理；`stop` 已返回失败后到达的真实退出按意外退出 / 丢失处理，经 sink 上报 `on_lost`。
- `on_idle` 与 `on_lost` 只通过构造时注入的 sink 发出；sink 实现必须同步、短小，不阻塞事件循环，不反向调用进程管理。

### 7.5 sweep_orphans 与 shutdown_all

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `sweep_orphans()` | 接口 | 启动时扫描 pid 戳，校验并回收上一代进程组，返回 `SweepReport` | — |
| `shutdown_all(meta)` | 接口 | 关闭时停止全部存活 / 停止中记录，保留会话并清理确认的 pid 戳，返回 `Ack` | — |

- `sweep_orphans` 不在运行期周期性调用；启动时若 `pid_dir` 不存在则返回空报告；单个文件处理失败只记日志与跳过计数，不中断其余扫描。
- `shutdown_all` 期间拒绝 `start` / `resume`；`stop` 仍可执行但共享关闭过程；不触发 sink 的 `on_idle` / `on_lost`。关闭后内存进程表清空，pid 戳按确认结果保留或删除；不改注册表与任务账本。

### 7.6 RuntimeProcessDriver 与 ProcessEventSink

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `driver.launch(request)` | 接口 | 用对应 SDK 拉起新 runtime，返回 `RuntimeLaunch`；失败抛带 `ErrorEnvelope` 的错误 | — |
| `driver.resume(request)` | 接口 | 用同一个 `session_id` 恢复 runtime，返回 `RuntimeLaunch`；失败抛错误 | — |
| `driver.stop(runtime_ref, reason)` | 接口 | 结束 SDK runtime 并等待进程退出与会话落盘，返回 `ProcessExit` | — |
| `sink.on_idle(agent_id, idle_at)` | 回调 | 适配器转发调度核心 `on_worker_idle`；只在空闲转换时调用一次 | — |
| `sink.on_lost(agent_id, reason, recoverable)` | 回调 | 适配器转发调度核心 `on_worker_lost`；只在意外退出 / 丢失时调用 | — |

- driver 实现属于两个 worker 适配器，SDK 调用、profile 映射、事件翻译与权限 / 原生提问处理以 [runtime_adapters.md](runtime_adapters.md) 为准；driver 不得绕过进程管理直接登记 worker 或写注册表。
- driver 必须在注入 SDK 进程环境时带上 `request.marker_env`；启动失败必须自行结束已部分创建的 SDK 进程，进程管理在检测到已返回进程标识时会再按进程组兜底回收。
- driver 的 `stop` 是正常情况下结束进程的唯一 SDK 路径；若在 `stop_timeout_s` 内未返回，进程管理按记录的进程组兜底发信号，但结果按 5.5 的失败策略返回，不伪造 `on_lost`。
- sink 由适配器实现；sink 的调用点与 `top_design` 回调一致：`on_idle` → `on_worker_idle`，`on_lost` → `on_worker_lost`。适配器自己的 `on_round_finished`、`track_question`、`on_question_timeout` 仍由适配器处理，不经过 sink。

### 7.7 与调度核心、适配器的对应

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `WorkerAdapterRouter.open_worker` | 适配器接口 | 适配器调用 `start`，成功后把 `ProcessHandle` 转成 top_design 的 `SessionHandle` | — |
| `WorkerAdapterRouter.resume_worker` | 适配器接口 | 适配器调用 `resume`；失败抛 `unavailable`，由调度核心置 worker `offline` | — |
| `WorkerAdapterRouter.stop_worker` | 适配器接口 | 适配器调用 `stop` 并返回其结果；成功后调度核心按需 `mark_hibernated` | — |
| `WorkerAdapterRouter.prompt` | 适配器接口 | prompt 提交前 `begin_round`，失败 `abort_round`；轮次结束由适配器调用 `end_round` 并转发 `on_round_finished` | — |
| `scheduler.on_worker_idle` | 调度核心回调 | 适配器通过 `sink.on_idle` 收到 `idle_at` 后转发；调度核心结合宽限期与占用决定回收 | — |
| `scheduler.on_worker_lost` | 调度核心回调 | 适配器通过 `sink.on_lost` 收到 `reason` / `recoverable` 后转发 | — |
| `registry.mark_hibernated` | 注册表接口 | 仅在 `stop` 返回 `Ack(ok=true)` 后由调度核心调用；进程管理不调用 | — |
| `assembly` 构造 | 装配接口 | 注入 `ProcessConfig`、driver、sink、审计；启动时 `sweep_orphans()`，关闭时 `shutdown_all()` | — |

## 8. 调用时序

每张时序图前写清过程、调用方、输入与输出，图后的编号步骤与图中消息一一对应（`Note` 不占编号）。

### 8.1 启动新 worker 进程

过程：调度核心通过适配器为一个新 worker 拉起 runtime；输入是 `agent_id`、profile、workspace；输出是 `ProcessHandle` / `SessionHandle`。

```mermaid
sequenceDiagram
    autonumber
    participant S as 调度核心
    participant A as worker 适配器
    participant P as WorkerProcessManager
    participant D as RuntimeProcessDriver
    participant R as worker runtime
    participant AUD as 审计日志

    S->>A: open_worker(agent_id, profile, workspace, meta)
    A->>P: start(ProcessStartSpec, meta)
    P->>P: 校验容量与 agent_id 无存活进程，生成 process_token
    P->>P: 写 pending pid 戳
    P->>D: launch(RuntimeLaunchRequest)
    D->>R: 用 SDK 拉起 runtime 并注入 marker env
    R-->>D: 返回 session_id 与进程标识
    D-->>P: RuntimeLaunch(session_id, runtime_ref, identity)
    P->>P: 校验进程标识并写 active pid 戳
    P->>AUD: emit(worker.process_start)
    P-->>A: ProcessHandle(session_id, process_token)
    A-->>S: SessionHandle(session_id, agent_id, runtime, workspace)
```

1. 调度核心把 `open_worker` 交给 worker 适配器；输入是待启动的 `agent_id`、profile、workspace 与 `RequestMeta`。
2. 适配器调用进程管理 `start`，传入 `ProcessStartSpec`。
3. 进程管理检查 `max_processes` 容量、该 `agent_id` 没有存活 / 停止中进程，并生成新的 `process_token`。
4. 进程管理在 `state/run/agents/<agent_id>.pid` 写入 `pending` 阶段 pid 戳，先占据启动名额。
5. 进程管理调用 driver 的 `launch(RuntimeLaunchRequest)`，传入 profile、workspace、会话模式与 marker env。
6. driver 用对应 SDK 拉起 runtime，把 workspace 作为工作目录并注入 marker env。
7. runtime 返回 SDK 会话号与可校验的进程标识。
8. driver 返回 `RuntimeLaunch`，携带 `session_id`、私有 `runtime_ref` 与 `ProcessIdentity`。
9. 进程管理校验进程标识并原子改写为 `active` pid 戳，保存进程记录。
10. 进程管理向审计日志投递 `worker.process_start`，记录运行时、会话、profile、workspace、进程号与耗时。
11. 进程管理向适配器返回 `ProcessHandle`。
12. 适配器把句柄转成 `SessionHandle` 返回调度核心；调度核心随后登记 / 占用 worker。

### 8.2 恢复休眠 worker

过程：调度核心点名休眠 worker，适配器按同一 `session_id` 恢复 runtime；输入是既有会话与绑定信息；输出是同一会话的新 `SessionHandle`。

```mermaid
sequenceDiagram
    autonumber
    participant S as 调度核心
    participant A as worker 适配器
    participant P as WorkerProcessManager
    participant D as RuntimeProcessDriver
    participant R as worker runtime
    participant AUD as 审计日志

    S->>A: resume_worker(agent_id, session_id, profile, workspace, meta)
    A->>P: resume(ProcessResumeSpec, meta)
    P->>P: 校验 session_id、容量与无存活进程
    P->>P: 写 pending pid 戳
    P->>D: resume(RuntimeLaunchRequest(session_id))
    D->>R: 用 SDK resume 同一会话
    R-->>D: 返回同一 session_id 与进程标识
    D-->>P: RuntimeLaunch(session_id, runtime_ref, identity)
    P->>P: 写 active pid 戳
    P->>AUD: emit(worker.process_resume)
    P-->>A: ProcessHandle
    A-->>S: SessionHandle(同一 session_id)
```

1. 调度核心调用 `resume_worker`，传入在册 `agent_id`、原 `session_id`、profile 与绑定 workspace。
2. 适配器调用进程管理 `resume`。
3. 进程管理校验 `session_id` 非空、该 `agent_id` 无存活 / 停止中进程、容量与 hub 未关闭状态。
4. 进程管理写入 `pending` pid 戳并预留启动名额。
5. 进程管理调用 driver 的 `resume`，请求中带同一 `session_id`、profile、workspace 与 marker env。
6. driver 用对应 SDK 恢复同一会话，不创建新会话、不换 workspace。
7. runtime 返回同一 `session_id` 与新的进程标识。
8. driver 返回 `RuntimeLaunch`，会话号必须与请求一致。
9. 进程管理写入 `active` pid 戳并记录新进程代。
10. 进程管理投递 `worker.process_resume` 审计。
11. 进程管理返回新的 `ProcessHandle`。
12. 适配器返回 `SessionHandle`；调度核心随后占用 worker 并提交任务，恢复失败路径见 5.3 与 9.1。

### 8.3 轮次空闲到宽限休眠

过程：worker 轮次结束并空闲，调度核心等待宽限期后调用 `stop_worker("hibernate")`，进程结束但会话保留；输入是 SDK 轮次 / 空闲事件与停止请求；输出是 `Ack(ok=true)` 与 `mark_hibernated`。

```mermaid
sequenceDiagram
    autonumber
    participant R as worker runtime
    participant A as worker 适配器
    participant P as WorkerProcessManager
    participant D as RuntimeProcessDriver
    participant S as 调度核心
    participant G as 注册表
    participant AUD as 审计日志

    R-->>A: SDK 轮次结束事件
    A->>P: end_round(agent_id, round_id, at)
    A->>P: note_sdk_idle(agent_id, idle_at)
    P->>P: 未完成轮次为零且空闲确认，记录 idle_since
    P->>A: sink.on_idle(agent_id, idle_at)
    A->>S: on_worker_idle(agent_id, idle_at)
    S->>S: 启动宽限计时；无新任务到期后触发回收
    S->>A: stop_worker(handle, "hibernate", meta)
    A->>P: stop(handle, "hibernate", meta)
    P->>D: stop(runtime_ref, "hibernate")
    D->>R: 结束 runtime 并等待会话落盘
    R-->>D: 进程退出、会话已持久化
    D-->>P: ProcessExit(session_persisted=true)
    P->>P: 删除 pid 戳，记录 stopped
    P->>AUD: emit(worker.process_stop)
    P-->>A: Ack(ok=true)
    A-->>S: Ack
    S->>G: mark_hibernated(agent_id, meta)
    G-->>S: Ack
```

1. runtime 向适配器报告 SDK 轮次结束。
2. 适配器调用进程管理 `end_round`，移除对应的未完成轮次。
3. 适配器调用 `note_sdk_idle`，报告 SDK 会话空闲。
4. 进程管理确认未完成轮次为零且状态为 `RUNNING`，记录 `idle_since`。
5. 进程管理通过 sink 向适配器发出 `on_idle(agent_id, idle_at)`。
6. 适配器把 `on_worker_idle(agent_id, idle_at)` 转发给调度核心。
7. 调度核心启动宽限计时；若期间无新任务、宽限到达且 worker 未被占用，准备回收。
8. 调度核心调用适配器 `stop_worker(handle, "hibernate", meta)`。
9. 适配器调用进程管理 `stop`，传入当前句柄与原因。
10. 进程管理调用 driver 的 `stop(runtime_ref, "hibernate")`。
11. driver 结束 runtime 进程并等待会话落盘。
12. runtime 退出并报告会话已持久化。
13. driver 返回 `ProcessExit(session_persisted=true)`。
14. 进程管理删除 pid 戳、记录状态 `STOPPED`。
15. 进程管理投递 `worker.process_stop` 审计。
16. 进程管理向适配器返回 `Ack(ok=true)`。
17. 适配器把 `Ack` 返回调度核心。
18. 调度核心调用注册表 `mark_hibernated(agent_id, meta)` 标记休眠。
19. 注册表返回 `Ack`；进程管理不参与这次注册表写入。

### 8.4 进程意外退出与丢失上报

过程：runtime 进程异常消失或 SDK 报告会话丢失；输入是退出原因与是否可恢复；输出是 `on_worker_lost`；调度核心据此收敛 worker 与任务。

```mermaid
sequenceDiagram
    autonumber
    participant R as worker runtime
    participant A as worker 适配器
    participant P as WorkerProcessManager
    participant S as 调度核心

    R-->>A: SDK 报告进程退出或会话丢失
    A->>P: note_process_exit(agent_id, reason, recoverable, at)
    P->>P: 清理进程记录、删除 pid 戳
    P->>A: sink.on_lost(agent_id, reason, recoverable)
    A->>S: on_worker_lost(agent_id, reason, recoverable)
    S->>S: 活动任务置 failed 并写触发；可恢复置 idle+hibernated，否则 offline
```

1. runtime 向适配器报告进程退出或会话丢失。
2. 适配器调用进程管理 `note_process_exit`，传入原因、可恢复性与时间。
3. 进程管理清理进程记录、删除 pid 戳，并保留 `recoverable` 结论。
4. 进程管理通过 sink 发出 `on_lost(agent_id, reason, recoverable)`。
5. 适配器把它转发为调度核心 `on_worker_lost(agent_id, reason, recoverable)`。
6. 调度核心按状态机处理：有活动任务则置 `failed` 并写 lead 触发；`recoverable=true` 时 worker 置 `idle` + `hibernated`，否则置 `offline`。

### 8.5 启动时孤儿清理

过程：hub 启动时装配层在开放 worker 启动前调用孤儿清理；输入是本状态目录的 pid 戳；输出是 `SweepReport` 与清理后的进程组。

```mermaid
sequenceDiagram
    autonumber
    participant ASM as 装配层
    participant P as WorkerProcessManager
    participant FS as 文件系统与 /proc
    participant OLD as 上一代 worker 进程
    participant AUD as 审计日志

    ASM->>P: sweep_orphans()
    P->>FS: 读取 state/run/agents/*.pid
    FS-->>P: PidStamp 列表
    P->>P: 校验 boot_id、marker token、pid/pgid、start_ticks、argv_hash
    alt 全部匹配
        P->>OLD: 对进程组发 SIGTERM，等待 sweep_grace_s 后 SIGKILL
        OLD-->>P: 进程退出
        P->>FS: 删除 pid 戳
    else 任一不匹配或解析失败
        P->>FS: 只删除陈旧 pid 戳，不发信号
    end
    P->>AUD: emit(hub.process_sweep)
    P-->>ASM: SweepReport
```

1. 装配层在开放 worker 适配器与调度核心之前调用 `sweep_orphans()`。
2. 进程管理读取 `state/run/agents/*.pid`。
3. 文件系统返回可解析的 `PidStamp` 列表。
4. 进程管理逐项校验 `boot_id`、marker token、pid / pgid、`start_ticks` 与 `argv_hash`。
5. 全部匹配时，进程管理对记录的进程组发 `SIGTERM`，等待 `sweep_grace_s` 后对未退出进程发 `SIGKILL`。
6. 上一代进程退出。
7. 进程管理删除对应的 pid 戳。
8. 任一校验不匹配或解析失败时，只删除陈旧 pid 戳，不发信号、不杀进程。
9. 进程管理投递 `hub.process_sweep` 审计，记录扫描数、回收数与跳过数。
10. 进程管理向装配层返回 `SweepReport`；随后才允许接受新的 `start` / `resume`。

## 9. 处理流程

### 9.1 启动与恢复流程

```mermaid
flowchart TD
    S0["收到 start / resume"] --> C0{"同一 agent_id 有存活或停止中进程"}
    C0 -->|"是"| R0["返回 conflict"]
    C0 -->|"否"| C1{"max_processes 容量未满"}
    C1 -->|"否"| R1["返回 unavailable；调度核心按派发策略退避或失败"]
    C1 -->|"是"| C2{"参数有效；resume 时 session_id 非空且与会话绑定一致"}
    C2 -->|"否"| R2["返回 invalid_argument"]
    C2 -->|"是"| A0["预留名额，生成 process_token，写 pending pid 戳"]
    A0 --> D0["调用 driver launch / resume（按 timeout 等待）"]
    D0 --> C3{"driver 成功且进程标识有效"}
    C3 -->|"否"| R3["回收半成品、删除 pid 戳与占位，返回 unavailable"]
    C3 -->|"是"| A1["写 active pid 戳、状态 RUNNING、返回 ProcessHandle 并写审计"]
```

- 启动 / 恢复失败时，进程管理不留下 live 进程记录，也不向调度核心发送 `on_lost`；调度核心按 `open_worker` / `resume_worker` 的失败路径处理。
- `resume` 失败不自动改用新会话；`start` 失败不自动换 profile / workspace。两者都由调度核心决定重试、等待或通知 lead。

### 9.2 空闲、停止与意外退出流程

```mermaid
flowchart TD
    E0["适配器送入事件"] --> K{"事件类型"}
    K -->|"begin_round"| B0["登记轮次，清除 idle_since 与 sdk_idle"]
    K -->|"end_round / abort_round"| E1["移除轮次并重算空闲条件"]
    E1 --> C0{"RUNNING 且无轮次且 sdk_idle"}
    C0 -->|"是"| I0["记录 idle_since，经 sink 发出 on_idle"]
    C0 -->|"否"| I1["保持非空闲，不发回调"]
    I0 --> S0["调度核心结合占用与宽限判断；不在本部件计时"]
    S0 -->|"无新任务且宽限到达"| T0["stop_worker(handle, hibernate, meta)"]
    T0 --> T1["stop：置 STOPPING，拒绝新 begin_round，调用 driver.stop"]
    T1 --> C1{"进程退出且 session_persisted"}
    C1 -->|"是"| T2["置 STOPPED，删 pid 戳，返回 Ack(ok=true)"]
    C1 -->|"否"| T3["保留记录与 pid 戳，返回 Ack(false, unavailable)，不伪造 on_lost"]
    K -->|"note_process_exit"| L0["清理记录与 pid 戳，计算 recoverable"]
    L0 --> L1["经 sink 发出 on_lost；调度核心置休眠或 offline"]
    K -->|"note_sdk_idle"| E1
```

- 轮次结束不等于任务完成；进程管理只知道进程是否空闲，调度核心仍以 `task.complete` 与注册表占用处理任务。
- `stop` 对取消、超时、权限 / 提问超时与关闭走同一条路径，区别只在 `reason` 与调用方如何推进任务 / 注册表。
- 停止失败与意外退出分开：停止失败不伪造 `on_lost`；真实进程退出 / 会话丢失才上报 `on_lost`。

### 9.3 hub 启动与关闭配合

- **启动**：装配层先完成审计、任务账本、注册表与启动恢复，再构造进程管理并调用 `sweep_orphans()`；清理完成后 worker 适配器与调度核心才开放。启动恢复把上一运行 `running` / `blocked` 任务置 `failed`，把有 `session_id` 的 worker 置 `idle` + `hibernated`，`queued` 不自动派发；进程管理不读 / 不改任务与注册表。
- **关闭**：装配层先停 MCP 输入与调度核心，再调用 `shutdown_all()` 停止受管 worker 进程；之后关闭适配器、注册表、任务账本与审计。关闭不写注册表、不自动 resume、不自动重建进程；下一轮启动按 5.7 处理。

## 10. 审计

审计复用 [top_design.md](../top_design.md) 5.23 的 `AuditRecord`，不新增 `layer`，不写新字段；成功改变进程状态后投递，投递失败不回滚已完成的进程状态。失败 / 被拒绝的调用由适配器或调度核心按各自层记录，本部件不重复写成功记录。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `worker.process_start` | `AuditRecord.kind` | `layer=worker`；记录 `agent_id`、`runtime`、`profile`、`workspace`、`session_id`、`pid`、`pgid`、`duration_ms`、结果；不含凭据、prompt、marker token | 无 |
| `worker.process_resume` | `AuditRecord.kind` | `layer=worker`；记录恢复的 `agent_id`、同一 `session_id`、`profile`、`runtime`、`workspace`、新 `pid`、耗时 | 无 |
| `worker.process_stop` | `AuditRecord.kind` | `layer=worker`；记录 `agent_id`、`session_id`、`reason`、`pid`、`session_persisted`、是否强制、耗时 | 无 |
| `worker.process_idle` | `AuditRecord.kind` | `layer=worker`；记录 `agent_id`、`session_id`、`idle_at`、`open_rounds`；只在进入空闲时写 | 无 |
| `worker.process_lost` | `AuditRecord.kind` | `layer=worker`；记录 `agent_id`、`reason`、`recoverable`、`pid`、`exit_code`、会话是否还存在 | 无 |
| `hub.process_sweep` | `AuditRecord.kind` | `layer=hub`；记录扫描数、回收数、跳过数、删除文件数与耗时；不记录环境变量值 | 无 |
| `hub.process_shutdown` | `AuditRecord.kind` | `layer=hub`；记录受管进程数、已停止数、未确认数与耗时 | 无 |

- `actor` 取调用 `meta.actor`（适配器 / 调度核心经适配器传入）；装配层的启动清理与关闭取 `hub`。`target` 为 `agent_id`；`method` 为进程管理的方法名（如 `start`、`resume`、`stop`、`sweep_orphans`、`shutdown_all`）。
- 只记录进程元数据与状态摘要，不记录 prompt 正文、工具入参、worker 输出、profile 凭据引用值、环境变量值或 `process_token` 原文；错误消息中也不拼接凭据。
- `worker.process_idle` 只在空闲转换时写，避免每次 SDK 空闲事件重复写审计；`worker.process_lost` 与 `worker.process_stop` 互斥：正常停止写 `stop`，意外退出 / 丢失写 `lost`。
- 审计日志的哈希链、脱敏与写盘边界沿用公共实现；进程管理不新增查询入口、不轮转审计文件。

## 11. 测试要点

以下测试使用假 `RuntimeProcessDriver`、假 `ProcessEventSink`、临时目录与可注入的 `/proc` 读取器；不启动真实 DSH / Claude 进程、不向真实进程组发信号。真实 SDK / 子进程测试打集成标记，详见 [spec.md](../spec.md) 的测试约定。

- **启动**：正常 `start` 先写 pending 再写 active pid 戳，driver 收到正确 `marker_env` 与 workspace，返回 `ProcessHandle` 并写 `worker.process_start`；容量满返回 `unavailable` 且不调用 driver；同 `agent_id` 已有存活 / 停止中进程返回 `conflict`。
- **恢复**：`resume` 使用同一 `session_id`、profile、workspace，返回新 `process_token`；恢复失败回滚占位与 pid 戳、不产生新会话、不写注册表；driver 超时返回 `unavailable`。
- **空闲判定**：`begin_round` 后即使 SDK 空闲也不发 `on_idle`；`end_round` + `note_sdk_idle` 后只发一次；新 `begin_round` 清除空闲；重复 / 迟到 `end_round`、未知 `round_id` 忽略；`abort_round` 不产生轮次回调。
- **停止**：成功停止（进程退出且 `session_persisted=true`）写 `STOPPED`、删除戳、返回 `Ack(ok=true)`；不再发 `on_idle` / `on_lost`；停止期间 `begin_round` 返回 `false`；过期 `process_token` 返回 `conflict`；无存活进程时幂等成功且无审计。
- **停止失败**：driver 超时、会话未确认落盘或无法结束进程时返回 `Ack(false, unavailable)`，保留记录与 pid 戳，不伪造 `on_lost`；重试停止 / 下次清理可回收。
- **意外退出**：`note_process_exit` 清理记录与戳，按传入 `recoverable` 发出一次 `on_lost`；`STOPPING` 期间的退出按停止结果处理，不重复回调。
- **容量与并发**：`max_processes` 名额在占位时预留、回滚 / 停止 / 丢失时释放；并发 `start` 同一 `agent_id` 只有一个成功；`STOPPED` 不占名额；不驱逐其他 worker。
- **pid 戳与孤儿清理**：校验 `boot_id`、marker token、pid / pgid、`start_ticks`、`argv_hash` 任一不匹配都只删除戳不发信号；全部匹配才按进程组回收并写 `hub.process_sweep`；解析失败、无 `/proc`、权限不足走跳过；pending 戳按 token 扫描并校验。
- **关闭**：`shutdown_all` 拒绝新 `start` / `resume`，停止存活记录，不触发 sink 回调、不改注册表 / 任务、保留失败戳；返回 `Ack` 并写 `hub.process_shutdown`。
- **边界与回归**：进程管理不新增 MCP 工具、任务状态、SQLite 表、错误码或审计层；不直接调用调度核心 / 注册表 / 任务账本 / SDK；不使用 TCP；`worker.process_*` 审计只含脱敏进程元数据。

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| worker 运行时 / worker session | 部件 | 一个活跃 worker 一个 runtime 进程；进程结束保留会话，可恢复 | 全文，1、5.3 |
| worker 适配器 | 部件 | SDK 调用、prompt、权限 / 提问与事件翻译由 [runtime_adapters.md](runtime_adapters.md) 负责；本部件提供进程生命周期与驱动端口 | 2、7.6 |
| 调度核心 | 部件 | 宽限计时、占用判断与 `stop_worker` 调用归调度核心；本部件提供 `idle_at` 与停止执行 | 5.2、5.4、7.7 |
| 注册表 | 部件 | 休眠 / 离线状态的写入归注册表与调度核心；本部件不写 `agents` | 5.3、7.7 |
| hub 配置 | 部件 | 进程上限和启动 / 恢复 / 停止超时；宽限期由调度核心读取 | 4.1 |
| worker 休眠与恢复 | 章节 | 空闲判定、宽限回收执行、会话保留与恢复前提 | 5.2–5.4、8.3 |
| 状态、持久化与失败模式 | 章节 | 进程崩溃、恢复失败、启动失败、权限超时、hub 重启与关闭 | 5.5–5.8、9 |
| 审计 | 章节 | 复用 `worker` / `hub` 层记录进程生命周期；不新增层 | 10 |

### 12.2 与 top_design.md 的对应

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| 5.4 `WorkerProfile` | 类型 | profile 名与运行时类型由 hub 配置；进程管理不解释 profile 选项 | 4.7、7.2 |
| 5.29 `RoundOutcome` | 类型 | 轮次结果由适配器转发调度核心；本部件只用 `round_id` 维护轮次 | 5.2、7.4 |
| 5.30 `PromptTicket` | 类型 | 适配器在提交前用 `round_id` 调用 `begin_round`；提交失败 `abort_round` | 7.4 |
| 5.31 `SessionHandle` | 类型 | 适配器把 `ProcessHandle` 映射为 `SessionHandle`；进程管理不改变其字段 | 4.8、7.7 |
| 6.2 调度核心回调 | 接口 | `on_worker_idle` / `on_worker_lost` 由适配器经 sink 转发；本部件不直接调用调度核心 | 2、7.6、7.7 |
| 6.3 注册表 | 接口 | `mark_hibernated` / `mark_offline` / `release` 由调度核心调用；本部件不写注册表 | 5.3、5.4、9.3 |
| 6.5 worker 适配器 | 接口 | `open_worker` / `resume_worker` / `prompt` / `stop_worker` 由适配器实现并委托本部件 | 7.7、8.1–8.3 |
| 6.8 装配与 CLI | 接口 | 装配层注入配置与端口，启动清理、关闭收尾 | 2、5.8、9.3 |
| 8 错误码 | 类型 | 只使用 `invalid_argument` / `conflict` / `unavailable` / `internal`；不新增错误码 | 5.5 |
| 12 留给 low design 的问题 | 章节 | 进程上限、回收宽限期、超时、孤儿清理与重启处理在本文件细化 | 4.1、5.6–5.7、13.2 |

### 12.3 接口覆盖

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `start` | 接口 | 规格与参数、成功 / 失败、时序 | 7.2、8.1、9.1 |
| `resume` | 接口 | 规格、恢复前提、失败回滚、时序 | 5.3、7.2、8.2、9.1 |
| `stop` | 接口 | 停止原因、成功 / 失败、休眠回收、时序 | 5.4–5.5、7.3、8.3 |
| `begin_round` / `end_round` / `abort_round` / `note_sdk_idle` | 钩子 | 空闲判定与边界 | 5.2、7.4、9.2 |
| `note_process_exit` | 钩子 | 意外退出、可恢复性、时序 | 5.5、7.4、8.4 |
| `sweep_orphans` | 接口 | pid 戳校验、孤儿回收、时序 | 5.7、7.5、8.5 |
| `shutdown_all` | 接口 | hub 关闭、失败保留、流程 | 5.8、7.5、9.3 |
| `RuntimeProcessDriver` / `ProcessEventSink` | 端口 | SDK 启动 / 恢复 / 停止与回调转发 | 7.6 |

### 12.4 与上游文档的差异

- 旧版本 `docs/design/process_manager.md` 把进程管理写成非本期的「独立 ACP 子进程 worker」提案，并声明 hub 不启动、不管理 runtime 进程；该口径已过时。当前 golden 规定 hub 用 DSH / Claude 原生 SDK 启动、恢复与结束 worker runtime，每个活跃 worker 一个进程，进程管理在本期范围内。
- 旧稿中的 ACP stdio 通道、`AgentTemplate` 启动模板、`模板名#n` 实例命名、进程级自动重启、stderr 日志轮转、`proc` 审计层与 `source` / `template` 等扩展列不属于当前架构，已删除。worker profile 由 hub 配置定义，workspace 由 `task.assign` 传入，本部件不保存启动模板或 profile 配置。
- 当前契约新增 / 明确了：轮次空闲判定与 `idle_at`、宽限回收的执行边界、会话落盘确认与同一 `session_id` 恢复前提、恢复失败由调度核心置 `offline` / `failed` 并写 lead 触发、取消 / 超时 / 权限或提问超时 / 运行时崩溃保留可恢复会话、hub 重启不自动 resume、全局进程上限、pid 戳与孤儿清理、关闭不写注册表。
- 本文件只改进程管理组件设计；SDK 调用与事件翻译以 [runtime_adapters.md](runtime_adapters.md) 为准，调度核心的宽限计时与占用判定以 [scheduler.md](scheduler.md) 为准，注册表的休眠与启动复位以 [registry.md](registry.md) 为准。

## 13. 未决问题

### 13.1 已决策

- **组件定位**：`WorkerProcessManager` 是 hub 进程内共享的低层进程生命周期部件，被两个 worker 适配器使用，不直接调用 SDK；SDK 启动 / 恢复 / 结束通过适配器注入的 `RuntimeProcessDriver` 完成。
- **一个活跃 worker 一个进程**：同一 `agent_id` 同时最多一个存活 / 停止中进程；启动与恢复都要经过容量检查与在台检查；不自动重启、不自动恢复、不自动重放轮次或任务。
- **空闲判定**：以未完成轮次为空且 SDK 报告空闲为条件，只通过 sink 发一次 `on_idle`；轮次结束不等于任务完成，调度核心结合占用与宽限期决定是否回收。
- **宽限在调度核心**：进程管理不自行计时休眠；回收由调度核心在宽限到达且无新任务时调用 `stop_worker("hibernate")`，成功后由调度核心 `mark_hibernated`。
- **会话保留**：停止、取消、超时、权限 / 提问超时与崩溃都结束进程但保留会话；恢复沿用同一 `session_id`、profile、runtime、workspace；恢复失败不自动新建，由调度核心置 `offline`、任务 `failed` 并写 lead 触发。
- **停止失败不伪造丢失**：`stop` 超时返回 `unavailable` 并保留记录与 pid 戳；不通过 `on_lost` 伪装成意外退出。
- **容量**：全局 `max_processes`；超限返回 `unavailable`，不排队、不驱逐已有 worker；上限只按 worker runtime 进程计。
- **hub 重启**：进程表为空、不自动 resume / 重建；启动时只做孤儿清理；`running` / `blocked` 任务失败、`queued` 不自动派发、有 `session_id` 的 worker 休眠等由装配层 / 调度核心按 golden 执行。
- **孤儿归属**：pid 戳 + `process_token` marker env + `/proc` 多重校验；只回收确认属于上一代 hub 的进程组；校验不通过只删陈旧戳，不杀进程。
- **不新增契约**：不新增 MCP 工具、任务状态、SQLite 表、错误码或审计层；审计复用 `worker` / `hub` 层。

### 13.2 仍未决

- **SDK 进程身份的可得性**：`deepseek-harness-sdk` 与 `claude-agent-sdk` 是否稳定暴露子进程 pid / pgid / 启动时间、是否允许注入自定义环境变量、是否能设独立进程组或按组结束、如何确认会话落盘；这些决定 driver 端口与 pid 戳校验能做到多强，需按目标 SDK 版本核对，必要时在 [runtime_adapters.md](runtime_adapters.md) 中补充降级路径。
- **配置默认值与归属**：`max_processes`、`start_timeout_s` / `resume_timeout_s` / `stop_timeout_s`、`sweep_grace_s` 的最终默认值，以及它们与 `WorkerAdapterConfig` 共用配置键的方式；是否需要按 profile / 运行时 / workspace 的分项上限。
- **profile 变化与历史兼容**：恢复休眠会话时采用当前 profile 配置还是启动时快照；DSH preset / 模型 / Claude SDK 选项或运行时版本变化后的会话兼容与会话存储清理，见 [spec.md](../spec.md) 低层设计问题。
- **停止失败后的处置**：`stop` 超时后由调度核心重试、直接置 `offline` 还是保留 `blocked` 占用；停止失败且进程实际已退出但会话未确认时，是否按丢失处理并写 lead 触发；需要与 [scheduler.md](scheduler.md) 与 [registry.md](registry.md) 对齐。
- **blocked 任务与进程丢失**：`blocked` 任务仍占用 worker 时 runtime 停止或丢失，任务是否直接置 `failed`、是否保留占用，以及 `awaiting_decision` / `task_failed` 触发的关系；当前按调度核心 `on_worker_lost` 语义处理，细节待新调度设计确认。
- **hub 正常关闭时的注册表口径**：关闭时不主动写 `hibernated` / `offline`，仍由下次启动复位；是否应在关闭前把所有存活 worker 标记休眠、是否需要与调度核心协同，留待装配与注册表设计确认。
- **孤儿清理的平台边界**：Linux `/proc`、`/proc/<pid>/environ` 的读取权限、容器 pid 命名空间、`boot_id` 可得性、多个 hub 实例共享状态目录、跨重启遗留的 pending 戳与信号权限；是否需要在非 Linux 环境禁用孤儿清理或提供手工清理入口。
- **资源与日志配额**：进程上限之外是否限制每 profile 进程数、单进程内存 / 文件描述符、stderr 日志与进程级资源监控属于 [proposal.md](../proposal.md)；本期不做，具体接口与配置待后续提案。
- **调度核心宽限计时与 `on_idle` 的交互**：`on_worker_idle` 在 worker 仍占用任务但轮次已空闲时的处理、宽限期从释放还是从空闲起算、停止请求与新 `begin_round` 的竞态顺序，需以新 [scheduler.md](scheduler.md) 定稿为准。
- **driver / sink 的构造与绑定位置**：由装配层显式注入还是由两个 worker 适配器在构造时绑定共享进程管理，属于装配接线细节；最终以 [assembly.md](assembly.md) 与 [runtime_adapters.md](runtime_adapters.md) 为准，不影响本文的契约与错误映射。

# design spec：装配与 CLI

> 组件级设计：把 [top_design.md](../top_design.md) 6.10 的 `build` / `start` / `stop` / `main` 细化到「配置怎么校验、九个部件怎么构造与接线、按什么顺序启停、MCP stdio 桥怎么连、外部 lead 怎么接、命令行怎么分发与退出」。本文同时补上 [p0_p1.md](p0_p1.md) 第 5 节的装配缺口与 B1/B3：P0 的 lead 是外部 Agent，hub 不拉起 lead、不为 lead 建 ACP 会话；MCP 传输是 `mcp --stdio` shim 加本机 Unix socket，不开 TCP 端口。
> 上游依赖：数据类型见 [top_design.md](../top_design.md) 3–5；部件职责与两次 MCP 面见 [structure.md](../structure.md)「角色与边界」「MCP 工具面」「看板」「状态、持久化与失败模式」；九份组件设计见 [docs/design/](.) 下各文件。
> 本文只写装配、配置、CLI、日志与 MCP 传输契约，不含 Python 实现，不改九份组件设计的职责边界。

## 1. 职责与边界

装配层（assembly）是 hub 进程的**组合根与生命周期拥有者**，不是第十个运行部件：它在进程内读配置、构造九个部件、把回调与网关接上、按序启动与反向关闭，并提供命令行入口。MCP stdio 桥由两半组成：hub 侧的 `McpSocketServer`（监听本机 Unix socket、校验 `hub/hello`、把已绑定连接交给 MCP 工具面）与 shim 进程侧的 `ShimProxy`（`alpaca_agent_hub mcp --stdio`，把 stdin/stdout 与 socket 之间的 JSON-RPC 逐行转发）。CLI 是同一个可执行文件的命令分发层，`run` 是前台 hub 守护进程，其余子命令是短命客户端或查看器。

负责：

- **配置**：读 `configs/agents.toml`，校验唯一 lead、`role` / `spawn` / `capabilities`、路径与 P0/P1 开关，归一化成 `HubConfig` 与 `AgentSpec`；配置错误在启动前失败，不带着半套配置运行。
- **构造与接线**：`build` 构造审计、账本、注册表、进程管理、ACP、调度器、MCP 工具面、事件入口、看板九个部件，并注册 `wake_task` / `on_event` / `on_exit` / `on_round_finished` / `on_permission_timeout` / `track_question` / `mark_dirty` 等回调与线程网关。
- **生命周期**：`start` 按「审计 → 账本 → 注册表 → 进程管理 → ACP → 调度器 → MCP → 事件入口 → 看板」启动，`stop` 反向关闭；任一步失败按已启动的逆序回滚，未启动的部件不留线程、不留 socket 文件。
- **MCP 传输**：在 `state_dir/run/mcp.sock` 监听 Unix stream socket（目录 `0700`、socket `0600`），处理 `hub/hello`、单 lead / 单 worker 连接、worker 注册前可重试的 `unavailable`；关闭时断开连接并 `unlink`。
- **外部 lead 接入**：P0 不 `spawn` lead、不为 lead 建 ACP 会话；lead 在自己的编辑器/DSH 里用同一 shim 连 hub，身份是配置里唯一的 `role = "lead"`、`spawn = false`、`agent_id = 配置键`（示例 `main`）。lead 不进注册表、不出现在 `agent.list` 的候选里。
- **CLI**：`run`、`mcp --stdio`、`event`、`audit`、`dashboard` 五个入口的参数解析、stdout/stderr 纪律与退出码；P1 入口（`audit verify`、`dashboard --desktop`）在 P0 明确失败，不静默降级。
- **日志**：初始化 hub 应用日志，统一级别与格式；日志与审计不出现环境变量值、令牌、任务正文与 MCP 载荷正文；shim 的 stdout 只走协议帧。
- **降级与预留**：把 P1 的 HTTP、hub 托管 lead 与推送、shim 自动重连、日志轮转、事件定时器等挡在 P0 之外，并在配置或入口处显式报错。

不负责：

- **不实现业务**：不做任务状态机、不选人、不派活、不裁决权限、不生成通知正文；这些分别在调度器、注册表、MCP 工具面、ACP 客户端。
- **不实现 MCP 工具**：`hub/hello` 是 shim 与 hub 的传输层方法，不是 MCP 工具；十五个 `tools/call` 工具仍归 MCP 工具面，本文不新增、不删除任何 MCP 工具。
- **不拉起 lead**：P0 的 lead 是外部进程；hub 只校验它的身份与连接。P1 才支持 `spawn = true` 的 lead 与用户入口。
- **不管理 Agent 进程**：`spawn` / `stop` / 进程组回收归进程管理；装配层只把模板与 `ManagerConfig` 传进去，不直接 `Popen`。
- **不写业务状态**：不写任务、结果、进度、消息与事件；审计由各生产者投递，装配层只写自己的 `hub.*` 生命周期记录。
- **不做重连与容灾**：P0 的 shim 不自动重连，hub 重启后旧 shim 的工具调用失败；自动重连、进程异常重启、启动孤儿清理都是 P1。
- **不实现 HTTP / 桌面窗口**：Streamable HTTP、`mcp_port` 与 `token_env` 的启用、`dashboard --desktop` 都在 P1。

### 1.1 P0 部分：核心闭环

分级口径与 [p0_p1.md](p0_p1.md) 一致：P0 是正常运行时完成「lead 派活 → worker 执行 → 交结果 → lead 汇总」所必需的功能，加上看板与审计；P1 只在异常恢复、运维、升级或可选形态下才用。P0 不得依赖任何 P1 能力。

| 能力 / 机制 | 对应章节或接口 | P0 说明 |
| --- | --- | --- |
| 配置加载与校验 | 5.1、5.2、7.1 | 读 `agents.toml`，校验恰好一个 lead、`lead.spawn = false`、worker `spawn = true`、`role` 取值、能力标签、路径与 P0 拒绝项；错误在 `build` 阶段返回 `ConfigError`，`run` 退出 2。 |
| `build`：构造九个部件 | 5.3、7.1 | 只构造、不启动；把模板、配置、回调与网关接好；不打开 socket、不起线程、不 spawn 进程。 |
| `start` / `stop` / 回滚 | 5.4、5.5、7.2、7.3 | 按固定顺序启动，反向关闭；任一步失败回滚已启动部件、删本进程创建的 socket、刷审计；`stop` 幂等，信号触发一次。 |
| `Hub` 组合根 | 4.6 | 持有配置、九个部件与 `McpSocketServer` 的引用、启动报告与生命周期状态；不持有业务状态。 |
| `McpSocketServer` | 5.6、7.5 | 在 `state_dir/run/mcp.sock` 监听；目录 `0700`、socket `0600`；处理残留 socket、单实例冲突、连接上限与关闭。 |
| `hub/hello` 身份校验 | 5.6、6.1、9.3 | lead 必须等于配置唯一 lead 且 `spawn = false`，只允许一条连接；worker 必须在注册表且 role 为 worker，同一 agent 只允许一条连接；未注册返回可重试 `unavailable`。 |
| worker shim 注入 | 5.2、5.7 | ACP `session/new` 的 `mcpServers` 用 `alpaca_agent_hub mcp --stdio`，env 三项 `ALPACA_AGENT_HUB_SOCKET` / `ALPACA_AGENT_HUB_AGENT_ID` / `ALPACA_AGENT_HUB_ROLE`；身份不进 argv、日志、审计。 |
| `ShimProxy` | 5.7、7.6 | 连 socket、发 `hub/hello`、按 `retry_after_ms` 重试；hello 成功后逐行转发 MCP JSON-RPC；stdout 只输出协议帧，stderr 只写诊断。 |
| 外部 lead 接入 | 5.10、8.3 | lead 在自己编辑器/DSH 的 MCP 配置里用同一 shim，`agent_id` 等于配置 lead 名、`role = "lead"`；P0 结果只落 lead 收件箱，lead 用 `task.wait` / `task.progress` / 工具返回的 `unread` 取。 |
| CLI `run` | 5.8、7.4 | 前台 hub 守护进程；读配置、`build`、`start`、等信号、`stop`；启动失败退出 2，正常关闭退出 0。 |
| CLI `mcp --stdio` | 5.7、5.8 | 只做 shim；`--socket` / `--agent-id` / `--role` 可覆盖 env；连不上退出 3，hello 被拒退出 4，重试超时退出 5，内部错退出 6。 |
| CLI `event` / `audit` / `dashboard` | 5.8 | `event` 复用事件入口的 socket 客户端；`audit` 做只读查询；`dashboard` 在 P0 只提供 `--text` 与浏览器页（浏览器页直接读 `file://` 状态文件）。 |
| 退出码与 stdout/stderr 纪律 | 5.8、7.4 | 0 成功、2 本地参数/配置错、3 hub 不可达、4 hub 拒绝、5 超时、6 内部错；`audit` 的损坏行保留 1；stdout 只放数据，诊断进 stderr。 |
| hub 应用日志 | 5.9 | 默认 stderr 加 `state_dir/logs/hub.log`（`0600`）；级别取 CLI > 环境变量 > 配置 > `info`；不记密钥、任务正文与 MCP 载荷正文。 |
| 生命周期审计 | 10 | `hub.start` / `hub.stop` / `hub.start_failed` / `hub.socket_conflict` 与 MCP 传输的 `mcp.connect` / `mcp.hello` / `mcp.denied` / `mcp.disconnect`；审计失败不回滚已完成的启动。 |
| P1 开关显式拒绝 | 5.1 | `transport ≠ "stdio"`、`lead.spawn = true`、worker `spawn = false`、非空事件定时器/文件监视、审计 `payload = "full"`、非空 `spill_path` 在 P0 启动校验时拒绝，不静默忽略。 |

只实现 P0 时本模块的形态：单进程、单事件循环、一个前台 `run`；九个部件全部在进程内；MCP 只开一个 Unix socket，不开 TCP 端口；lead 在 hub 外，worker 的 shim 由 ACP 注入，外部 lead 的 shim 由用户自己的 MCP 配置注入。P0 没有 hub 托管 lead、没有 ACP 推送、没有 HTTP、没有 shim 自动重连、没有 `audit verify`、没有 `dashboard --desktop`、没有日志轮转。`run` 启动完成后返回 `StartupReport`，之后只等信号；关闭时按 5.5 反向停，进程管理回收全部进程组，审计 `flush`，看板做最后一次写。

P0 跨模块依赖：`audit_log`（打开、`emit`、`flush`）、`task_ledger`（打开、关闭、`flush_progress`）、`registry`（模板目录）、`process_manager`（模板与 `ManagerConfig`、`shutdown_all`）、`acp_client`（`AcpConfig` 与回调）、`scheduler`（依赖与回调、关闭）、`mcp_tool_surface`（构造与连接交付、关闭连接）、`event_entry`（`bootstrap` / `close`、`set_wake_callback`）、`dashboard_export`（`schedule` / `mark_dirty` / `close`）、`audit_log.emit`。方向是装配层调用它们；它们只持有装配层注入的函数或窄接口，不 import 装配层，避免形成环。

P0 为 P1 预留的边界：`HubConfig` 已含 `transport`、`mcp_port`、`token_env` 三个字段，P0 只接受 `transport = "stdio"`，P1 填 HTTP 时复用；`McpSocketServer` 的 `on_connection` 抽象成「已绑定 `ToolContext` 的连接」，P1 的 HTTP 传输只要给出同样带 `agent_id` / `role` / `session_id` 的连接对象，MCP 工具面不改；`ShimConfig` 已有 `protocol`、超时与重试字段，P1 的自动重连只换连接循环，不改 hello 与转发协议；`AgentSpec.spawn` 已允许 `true` 的 lead，P0 校验拒绝、P1 放开并接用户入口；`start` 返回的 `StartupReport.warnings` / `degraded` 已能承载「P1 配置不生效」的告警。

### 1.2 P1 部分：非核心功能

| 能力 / 机制 | 对应章节或接口 | 延后理由与 P0 降级 |
| --- | --- | --- |
| hub 托管 lead 与用户入口 | 5.1、5.10、13.1 | 正常闭环不需要：P0 的 lead 在用户自己的编辑器/DSH 里，hub 只当 MCP 服务端。P1 才接受 `role = "lead"` 且 `spawn = true` 的模板，由进程管理拉起、ACP 建会话，并新增用户输入到 lead 的入口；P0 遇到该配置直接拒绝启动。 |
| ACP 推送通知 | 5.10、13.1 | 依赖 hub 托管 lead 的会话；P0 的 `notify_lead` 只写账本 lead 收件箱，返回 `LeadDelivery(status = inboxed)`。P1 才在 lead 会话空闲时开通知轮次推送。 |
| Streamable HTTP 传输 | 5.6、5.8 | 可选部署形态；P0 只开本机 Unix socket，不开 TCP。P1 才监听 `127.0.0.1:7341`、从 `token_env` 取令牌、把 HTTP 连接映射到已注册 Agent；P0 的 `mcp_port` / `token_env` 接受但不生效。 |
| shim 自动重连 | 5.7、13.2 | 容灾：P0 的 shim 在 hello 成功后不再重连，hub 重启或 socket 断开即失败；worker 的工具调用失败、进程由调度器按账本处置。P1 才在断开后按退避重连并重发 hello。 |
| 日志轮转与保留 | 5.9 | 运维增强：P0 只保证 `hub.log` 当前文件可读与 `0600`，不按大小/日期轮转；进程管理的子进程 stderr 日志也只在当前代可读（其 P1 项）。P1 才加轮转与保留上限。 |
| `audit verify` | 5.8 | 完整性校验只在排障与运维时用；P0 的 `audit` 只做 `query`，`audit verify` 返回 2 并提示 P1。P0 的审计链仍写、仍可查询，但断点定位要等 P1。 |
| `dashboard --desktop` | 5.8 | 可选查看器；P0 只提供浏览器页与 `--text`。P1 才用 Tkinter 开桌面窗口；P0 传入 `--desktop` 返回 2，不静默退回 `--text`。 |
| 事件定时器与文件监视 | 5.1、5.2 | 可选输入源；P0 只开 socket 与 CLI 两个入口，`[events].timers` / `watches` 非空时由事件入口拒绝启动。P1 才装载并启动两个触发线程，装配层的启动顺序预留了位置。 |
| 配置热重载 | 5.2、13.2 | 模板变化影响已拉起进程的归属与看板展示；P0 改配置要重启 hub。P1 才在装配层换一份模板目录，接口不动。 |

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| 用户 / 运维脚本 | `alpaca_agent_hub run` | 进程启动 | 前台启动 hub；信号触发关闭 |
| 用户 / 运维脚本 | `alpaca_agent_hub mcp --stdio` | 进程启动 | 由 Agent 的 MCP 客户端拉起，不是人直接调用 |
| 运维脚本 | `alpaca_agent_hub event` | 进程调用 | 复用事件入口的 CLI 客户端，连 `events.sock` |
| 运维脚本 | `alpaca_agent_hub audit` | 进程调用 | 直接只读审计卷，不经过 MCP |
| 用户 | `alpaca_agent_hub dashboard --text` | 进程调用 | 只读状态目录，不开端口 |
| CLI `run` | `build` / `start` / `stop` | 同步 / 异步 | 同一进程内调用；`start` / `stop` 在事件循环上 |
| CLI `mcp --stdio` | `ShimProxy` | 同步 | 同一进程内；shim 不 import hub 部件 |
| 装配层 → 审计日志 | 打开、`emit`、`flush` | 同步调用 | 先打开、最后关；生命周期记录单向投递 |
| 装配层 → 任务账本 | 打开、关闭、`flush_progress` | 同步调用 | 传 `state_dir` / `db_path`；不写业务行 |
| 装配层 → 注册表 | 注入完整模板目录 | 初始化 | 传完整目录（含 `spawn = false` 的 lead，供 `register` 明确拒绝）；`page` 只返回 `spawn = true` 的模板；lead 不登记 |
| 装配层 → 进程管理 | 注入模板与 `ManagerConfig`、`shutdown_all` | 初始化 / 关闭 | 只放 worker 模板；关闭时回收全部进程组 |
| 装配层 → ACP 客户端 | 注入 `AcpConfig`、回调 | 初始化 | `mcp_command = alpaca_agent_hub`、`mcp_args = ("mcp", "--stdio")`、`mcp_socket` |
| 装配层 → 任务调度器 | 注入依赖与回调、关闭 | 初始化 / 关闭 | 调度器不 import 装配层 |
| 装配层 → MCP 工具面 | 构造、交付连接、关闭连接 | 初始化 / 运行期 | 不新增工具；只多一个连接来源 |
| 装配层 → 事件入口 | `bootstrap` / `close`、注入 `set_wake_callback` | 初始化 / 关闭 | 把 MCP 的 `on_event` 注入入口 |
| 装配层 → 看板导出 | 注入快照提供者与 `mark_dirty`、`schedule` / `close` | 初始化 / 关闭 | 状态变更后立即补写 |
| `McpSocketServer` → MCP 工具面 | 交付已绑定 `ToolContext` 的连接 | 运行期 | 传输层不解析 `tools/call`；工具面不 import socket server |
| `ShimProxy` → `McpSocketServer` | `connect`、`hub/hello`、逐行转发 | 运行期 | 只走 `mcp.sock`；不读配置、不查注册表 |
| 外部 lead / worker | 启动 `mcp --stdio` | 进程启动 | lead 用用户自己的 MCP 配置；worker 用 ACP 注入的 `mcpServers` |
| 进程管理 → ACP 客户端 | `AgentChannel`（经调度器转交） | 只读同步 | 通道归进程管理；ACP 只包装，不创建、不关闭 |
| 进程管理 → 注册表 / 调度器 | `register` / `mark_offline` / `release_agent` | 回调 / 网关 | 经装配层注入的 `call_soon_threadsafe` 网关 |
| 事件入口 → MCP 工具面 | `on_event` | 回调 | 跨线程时由 MCP 排回事件循环 |
| 调度器 → MCP 工具面 | `wake_task` | 回调 | 唤醒 `task.wait` |
| 全部部件 → 审计日志 | `emit(AuditRecord)` | 单向投递 | 入队即返回；装配层不替它们写业务审计 |

装配层自身依赖的是「九个部件的构造函数 / 打开函数 + 注入的窄接口 + 审计投递 + 标准库的文件、socket、signal、asyncio」。它**不** import 业务实现之外的模块，也**不**被业务部件 import；业务部件只持有装配层注入的函数对象，方向始终是装配层 → 部件。唯一例外是 `mcp --stdio` 的 `ShimProxy`：它不 import 任何 hub 部件，只依赖 `ShimConfig` 与标准库，保证 shim 可以在 Agent 的独立进程里最小启动。

## 3. 设计结构

图中的箭头表示数据流，标注的是流过去的数据；返回数据沿原边反向流动，只画一次。分区按执行区划分：CLI 与装配区负责配置、构造、启停；MCP 传输区负责 socket、hello 与连接绑定；运行部件区是九个部件；状态与资源区是状态根目录、两个 socket 文件与 hub 日志。**`Hub` 是组合根，不画业务方法**；shim 是 Hub 外的独立进程，和外部 lead、worker 一样从外部接入。

```mermaid
flowchart TB
    USR["用户"]
    OPS["运维脚本"]
    LEAD["外部 lead Agent<br/>编辑器 / DSH 内"]
    WORKER["worker 进程<br/>ACP 子进程"]

    subgraph Z_CLI["CLI 与装配区"]
        CLI["main(argv)<br/>run / mcp / event / audit / dashboard"]
        CFG["load_config / validate_config<br/>唯一 lead、spawn 与路径"]
        BUILD["build<br/>构造九部件并接线"]
        START["start<br/>按序启动与回滚"]
        STOP["stop<br/>反向关闭"]
        HUB["Hub<br/>组件引用、启动报告与状态"]
    end

    subgraph Z_MCP["MCP 传输区"]
        SHIM["ShimProxy<br/>mcp --stdio 逐行转发"]
        SRV["McpSocketServer<br/>bind / accept / stop"]
        HELLO["handle_hello<br/>身份、角色与单连接校验"]
        BIND["bind_connection<br/>构造 ToolContext"]
    end

    subgraph Z_PARTS["运行部件区"]
        AUD["审计日志"]
        LED["任务账本"]
        REG["注册表"]
        PM["进程管理"]
        ACP["ACP 客户端"]
        SCH["任务调度器"]
        MCP["MCP 工具面"]
        EVT["事件入口"]
        DSH["看板导出"]
    end

    subgraph Z_STATE["状态与资源区"]
        DIR["state/ 状态根目录"]
        MSOCK["state/run/mcp.sock"]
        ESOCK["state/run/events.sock"]
        LOG["state/logs/hub.log"]
    end

    USR -- "运行 CLI" --> CLI
    OPS -- "event / audit / dashboard" --> CLI
    LEAD -- "启动 mcp --stdio" --> SHIM
    WORKER -- "启动 mcp --stdio" --> SHIM
    LEAD -- "汇总答复" --> USR
    CLI -- "回执与退出码" --> OPS
    CLI -- "run：配置路径" --> CFG
    CLI -- "run：启动" --> START
    CLI -- "run：信号后关闭" --> STOP
    CLI -- "mcp --stdio" --> SHIM
    CLI -- "audit：query" --> AUD
    CLI -- "dashboard：--text" --> DSH
    CLI -- "event：投递" --> ESOCK
    CLI -- "初始化日志" --> LOG
    CFG -- "HubConfig" --> BUILD
    CFG -- "唯一 lead 身份" --> HELLO
    BUILD -- "构造" --> AUD
    BUILD -- "构造" --> LED
    BUILD -- "构造" --> REG
    BUILD -- "构造" --> PM
    BUILD -- "构造" --> ACP
    BUILD -- "构造" --> SCH
    BUILD -- "构造" --> MCP
    BUILD -- "构造" --> EVT
    BUILD -- "构造" --> DSH
    BUILD -- "写组件引用" --> HUB
    START -- "打开/启动" --> AUD
    START -- "打开/启动" --> LED
    START -- "装载模板" --> REG
    START -- "注入模板" --> PM
    START -- "注入配置" --> ACP
    START -- "注入依赖" --> SCH
    START -- "构造/接线" --> MCP
    START -- "启动传输" --> SRV
    START -- "启动入口" --> EVT
    START -- "启动看板" --> DSH
    START -- "写启动报告" --> HUB
    START -- "回滚" --> STOP
    START -- "初始化日志" --> LOG
    STOP -- "反向停" --> DSH
    STOP -- "反向停" --> EVT
    STOP -- "反向停" --> MCP
    STOP -- "反向停" --> SCH
    STOP -- "反向停" --> ACP
    STOP -- "反向停" --> PM
    STOP -- "反向停" --> LED
    STOP -- "反向停" --> AUD
    STOP -- "停止监听" --> SRV
    STOP -- "置关闭状态" --> HUB
    SHIM -- "hello 与 MCP 帧" --> SRV
    SRV -- "已绑定连接" --> BIND
    SRV -- "监听文件" --> MSOCK
    SRV -- "连接断开" --> MCP
    HELLO -- "查 worker" --> REG
    HELLO -- "写绑定" --> BIND
    BIND -- "ToolContext" --> MCP
    MCP -- "agent.list → page" --> REG
    MCP -- "task.* → 账本" --> LED
    MCP -- "submit / cancel" --> SCH
    MCP -- "pending / resolve" --> ACP
    MCP -- "wake_task 回调" --> SCH
    SCH -- "spawn / stop / channel" --> PM
    SCH -- "ensure_session / prompt" --> ACP
    SCH -- "occupy / release" --> REG
    SCH -- "transition / result" --> LED
    SCH -- "wake_task" --> MCP
    PM -- "AgentChannel" --> ACP
    PM -- "register / mark_offline" --> REG
    PM -- "release_agent" --> SCH
    PM -- "子进程 stderr" --> DIR
    ACP -- "append_progress" --> LED
    ACP -- "session/prompt" --> WORKER
    WORKER -- "session/update" --> ACP
    EVT -- "append_event" --> LED
    EVT -- "on_event" --> MCP
    EVT -- "bind / unlink" --> ESOCK
    DSH -- "page" --> REG
    DSH -- "list_status" --> PM
    DSH -- "只读库" --> LED
    DSH -- "审计健康" --> AUD
    DSH -- "原子写四文件" --> DIR
    AUD -- "审计卷" --> DIR
    LED -- "hub.db" --> DIR
    MSOCK -- "位于" --> DIR
    ESOCK -- "位于" --> DIR
    LOG -- "hub 日志" --> DIR
```

函数清单：

| 函数 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `load_config(path)` | 读 TOML、应用默认值、归一化 | 配置文件路径 | `HubConfig` 或 `ConfigError` |
| `validate_config(raw)` | 校验唯一 lead、`role` / `spawn`、路径与 P0 拒绝项 | 原始 TOML 字典 | `HubConfig` 或 `ConfigError` |
| `build(config_path)` | 构造九个部件、接线、不启动 | 配置路径 | `Hub` |
| `start(hub)` | 按序启动、绑定 socket、首轮导出 | `Hub` | `StartupReport` |
| `stop(hub, reason)` | 反向关闭、回收进程组、刷审计 | `Hub`、原因 | `None` |
| `main(argv)` | 解析命令行并分发 | 参数列表 | 退出码 |
| `McpSocketServer.start()` | 建目录、处理残留、bind / chmod / listen | 无 | `None` 或 `StartupError` |
| `McpSocketServer.stop()` | 关监听、断连接、unlink | 无 | `None` |
| `McpSocketServer.handle_hello(record, hello)` | 校验身份、角色、单连接与重试窗口 | 连接记录、`McpHello` | `HelloReply` |
| `McpSocketServer.bind_connection(record)` | 构造 `ToolContext` 并交给 MCP 工具面 | 已校验连接记录 | `None` |
| `ShimProxy.run()` | connect、hello、双向转发 | `ShimConfig` | 退出码 |
| `ShimProxy.connect()` | 连 `mcp.sock`，含 ENOENT / ECONNREFUSED 重试 | `ShimConfig` | socket |
| `ShimProxy.hello(sock)` | 发 `hub/hello`、按 `retry_after_ms` 重试 | socket、`ShimConfig` | `HelloReply` |
| `ShimProxy.pump_stdin(sock)` | stdin 行 → socket | socket | `None` |
| `ShimProxy.pump_socket(sock)` | socket 行 → stdout | socket | `None` |
| `setup_logging(config)` | 装配 stderr 与文件 handler | `HubConfig` | `None` |
| `cli_event` / `cli_audit` / `cli_dashboard` | 三个短命入口 | 命令行参数 | 退出码 |

## 4. 运行时的数据结构

### 4.1 HubConfig

装配层的配置快照；由 `load_config` / `validate_config` 生成，运行期只读。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `config_path` | `str` | 配置来源，日志与报错用 | 无 |
| `state_dir` | `str` | 状态根目录，相对 hub 工作目录解析成绝对路径 | `"state"` |
| `mcp_socket` | `str` | MCP Unix socket 路径 | `"state/run/mcp.sock"` |
| `event_socket` | `str` | 事件入口 socket 路径，传给事件入口 | `"state/run/events.sock"` |
| `transport` | `str` | MCP 传输；P0 只接受 `"stdio"` | `"stdio"` |
| `mcp_port` | `int` | P1 HTTP 端口，P0 接受但不生效 | `7341` |
| `token_env` | `str` | P1 HTTP 令牌环境变量名，P0 接受但不生效 | `"AGENT_HUB_TOKEN"` |
| `log_level` | `str` | hub 应用日志级别 | `"info"` |
| `log_dir` | `str` | hub 日志目录 | `"state/logs"` |
| `shutdown_grace_s` | `int` | 关闭时等待各部件收尾的总宽限 | `10` |
| `start_timeout_s` | `int` | 单部件启动 / 绑定等待上限 | `30` |
| `agents` | `tuple[AgentSpec, ...]` | 全部 Agent 定义，按配置顺序 | `()` |
| `lead` | `AgentSpec` | 唯一 lead；构造时校验，不是独立配置段 | 无 |

### 4.2 AgentSpec

一个 `[agents.<name>]` 段的归一化结果；lead 与 worker 共用同一个结构，靠 `role` / `spawn` 区分。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `name` | `str` | 配置键，即 lead 名或模板名；不得含 `#` | 无 |
| `role` | `str` | `lead` / `worker` | `"worker"` |
| `spawn` | `bool` | hub 是否拉起；P0 lead 必须 `false`，worker 必须 `true` | `true` |
| `adapter` | `str` | 适配器名，供环境与能力画像 | `name` |
| `command` | `str \| None` | 启动命令；`spawn = true` 时必填 | `None` |
| `args` | `tuple[str, ...]` | 启动参数，逐项原样传入 | `()` |
| `env` | `tuple[tuple[str, str], ...]` | 环境变量键值；`${VAR}` 形式在 spawn 时从宿主解析 | `()` |
| `workdir` | `str` | 工作目录，相对 hub 工作目录；必须已存在 | `"."` |
| `capabilities` | `tuple[str, ...]` | 能力标签，spawn 后写进 `AgentDescriptor.capabilities` | `()` |

### 4.3 McpHello

shim 连上 socket 后发送的第一条请求参数；不是 MCP 工具。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `str` | lead 为配置 lead 名，worker 为注册表里的实例名 | 无 |
| `role` | `str` | `lead` / `worker` | 无 |
| `client` | `str` | 可选诊断名，如 `dsh/1.2`；不参与授权 | `""` |
| `protocol` | `int` | shim 协议版本；P0 只接受 `1` | `1` |

### 4.4 ShimConfig

`mcp --stdio` 进程的启动配置；来自三个环境变量、命令行覆盖与默认值。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `socket_path` | `str` | 要连的 `mcp.sock`；`--socket` > `ALPACA_AGENT_HUB_SOCKET` | 无 |
| `agent_id` | `str` | 身份；`--agent-id` > `ALPACA_AGENT_HUB_AGENT_ID` | 无 |
| `role` | `str` | `lead` / `worker`；`--role` > `ALPACA_AGENT_HUB_ROLE` | 无 |
| `client` | `str` | 诊断名，默认 `alpaca_agent_hub/<version>` | 版本串 |
| `protocol` | `int` | shim 协议版本 | `1` |
| `connect_timeout_s` | `float` | 一次 `connect` 的超时 | `1.0` |
| `hello_retry_max_s` | `float` | connect 与 hello 重试的总预算 | `2.0` |
| `hello_retry_ms` | `int` | 首次重试间隔；hub 的 `retry_after_ms` 优先 | `50` |
| `line_max_bytes` | `int` | 单行帧上限，超限退出 | `1048576` |

### 4.5 StartupReport

`start` 成功后的回执；失败时不返回该对象，抛 `StartupError`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `started` | `tuple[str, ...]` | 已成功启动的部件顺序 | `()` |
| `socket_path` | `str` | `mcp.sock` 的绝对路径 | 无 |
| `event_socket` | `str \| None` | 事件 socket 绝对路径；未启用为 `None` | `None` |
| `started_at` | `Timestamp` | 启动完成时间，ISO 8601 UTC 毫秒 | 无 |
| `duration_ms` | `int` | 从 `start` 到就绪的耗时 | `0` |
| `pid` | `int` | hub 进程号 | 无 |
| `warnings` | `tuple[str, ...]` | 不生效的 P1 配置、非 Linux uid 校验降级等 | `()` |
| `degraded` | `tuple[str, ...]` | 启用但降级的部件；P0 正常为空 | `()` |

### 4.6 Hub

组合根；只持有引用与生命周期状态，不持有业务状态。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `config` | `HubConfig` | 配置快照 | 无 |
| `audit` | `AuditLog` | 审计日志部件 | 无 |
| `ledger` | `TaskLedger` | 任务账本部件 | 无 |
| `registry` | `Registry` | 注册表部件 | 无 |
| `process_manager` | `ProcessManager` | 进程管理部件 | 无 |
| `acp_client` | `AcpClient` | ACP 客户端部件 | 无 |
| `scheduler` | `Scheduler` | 任务调度器部件 | 无 |
| `mcp_tool_surface` | `McpToolSurface` | MCP 工具面部件 | 无 |
| `event_entry` | `EventEntry` | 事件入口部件 | 无 |
| `dashboard_export` | `DashboardExport` | 看板导出部件 | 无 |
| `mcp_socket_server` | `McpSocketServer` | MCP 传输监听器 | 无 |
| `state` | `str` | `building` / `running` / `stopping` / `stopped` / `failed` | `"building"` |
| `startup` | `StartupReport \| None` | `start` 成功后写入 | `None` |
| `started_at` | `Timestamp \| None` | 进入 `running` 的时间 | `None` |
| `shutdown_reason` | `str \| None` | `operator` / `signal` / `startup_failed` | `None` |

### 4.7 ConnectionRecord

`McpSocketServer` 内部的一条连接记录，不交给 MCP 工具面；工具面只拿到 `ToolContext`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `conn_id` | `str` | 连接编号，日志与审计用 | 无 |
| `peer_uid` | `int \| None` | `SO_PEERCRED` 的 uid；非 Linux 为 `None` | `None` |
| `agent_id` | `str \| None` | hello 通过后的身份 | `None` |
| `role` | `str \| None` | hello 通过后的角色 | `None` |
| `session_id` | `None` | P0 恒为 `None`；shim 在 `session/new` 之前就连上 | `None` |
| `hello_deadline` | `Timestamp` | 未注册 worker 的重试截止，默认连上后 2 秒 | 无 |
| `state` | `str` | `connected` / `hello_pending` / `bound` / `closed` | `"connected"` |
| `bound_at` | `Timestamp \| None` | hello 通过时间 | `None` |

### 4.8 HelloReply

`handle_hello` 的返回；成功时 shim 进入转发，失败时按 `retryable` 决定是否重试。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 是否绑定成功 | 无 |
| `agent_id` | `str \| None` | 成功时回显身份 | `None` |
| `role` | `str \| None` | 成功时回显角色 | `None` |
| `protocol` | `int` | 协商后的协议版本 | `1` |
| `session_id` | `None` | P0 恒为 `None` | `None` |
| `error` | `ErrorEnvelope \| None` | 失败时的 `denied` / `unavailable` / `protocol` | `None` |
| `retry_after_ms` | `int \| None` | 仅 `unavailable` 给，默认 `50` | `None` |
| `retryable` | `bool` | 是否允许 shim 重试 | `False` |

## 5. 契约

### 5.1 配置文件与校验

配置文件默认 `configs/agents.toml`，P0 的形态：

```toml
[hub]
state_dir = "state"                          # 默认；与账本/审计/看板/结构文档一致
mcp_socket = "state/run/mcp.sock"           # 默认
event_socket = "state/run/events.sock"      # 默认
transport = "stdio"                          # P0 只接受 stdio；http 是 P1
mcp_port = 7341                              # 仅 P1 HTTP，P0 接受不生效
token_env = "AGENT_HUB_TOKEN"                # 仅 P1 HTTP，P0 接受不生效
log_level = "info"
shutdown_grace_s = 10

[agents.main]
role = "lead"                 # 全配置恰好一个
spawn = false                 # P0 lead 必须 false
adapter = "dsh"
capabilities = ["planning", "review"]
# P0 不 spawn lead；command / args / env 可省略，保留给 P1 托管模式

[agents.claude-worker]
role = "worker"               # 可省略，默认 worker
spawn = true                  # 可省略，默认 true
capabilities = ["code", "tests"]
adapter = "claude"
command = "npx"
args = ["-y", "@agentclientprotocol/claude-agent-acp"]
env = { ANTHROPIC_API_KEY = "${ANTHROPIC_API_KEY}" }
```

校验规则：

| 检查项 | 规则 | 失败表现 |
| --- | --- | --- |
| lead 数量 | 全部 `AgentSpec` 中 `role = "lead"` 恰好一个 | `ConfigError`，退出 2 |
| lead 的 spawn | P0 必须 `spawn = false`；`true` 留给 P1 托管模式 | `ConfigError`，明确提示 P1 |
| worker 的 spawn | 必须 `spawn = true`；`false` 的 worker 没有意义 | `ConfigError` |
| `role` 取值 | 只接受 `lead` / `worker` | `ConfigError` |
| `command` | `spawn = true` 时非空；`spawn = false` 的 lead 可省略 | `ConfigError` |
| 名称 | 配置键唯一，不得含 `#`，不得为空 | `ConfigError` |
| 能力标签 | 每个模板最多 16 个、单个最多 64 B、去重后排序 | `ConfigError` |
| `workdir` | 相对 hub 工作目录解析；必须已存在且可进入 | `ConfigError` |
| `env` 键名 | 匹配 `^[A-Za-z_][A-Za-z0-9_]*$`；`spawn = true` 时值只接受 `${VAR}` 且必须能在宿主环境解析；`spawn = false` 的 lead 不读取 env，字面值不影响启动 | `ConfigError`，点名缺失变量或字面值 |
| 路径 | `state_dir` 可创建可写；`mcp_socket` 与 `event_socket` 不同；socket 路径不超过 100 B | `ConfigError` |
| 传输 | `transport = "stdio"`；`http` 在 P0 拒绝 | `ConfigError`，退出 2 |
| 事件开关 | `[events].timers` / `watches` 非空由事件入口在启动时拒绝 | 启动失败，退出 2 |
| 审计开关 | `audit.payload = "full"` 或非空 `spill_path` 由审计在启动时拒绝 | 启动失败，退出 2 |

P0 接受但标注不生效的项：`mcp_port`、`token_env`、重试次数、保留天数、日志上限。它们进 `StartupReport.warnings`，不静默改变行为。`state_dir` 默认 `state`，与账本、审计、看板、`structure.md` 和 `.gitignore` 一致；如果状态目录落在仓库内，启动时检查 `.gitignore` 是否忽略它并给出告警，不擅自改路径。

### 5.2 配置到组件的映射

| 配置来源 | 目标 | 映射 | 说明 |
| --- | --- | --- | --- |
| `[hub].state_dir` | 账本 / 审计 / 看板 / 日志 / socket 默认路径 | 绝对化后传给各组件 | 组件不再各自解析相对路径 |
| `[hub].mcp_socket` | `AcpConfig.mcp_socket`、`McpSocketServer` | 原样绝对化 | worker 的 `mcpServers` 与 socket server 必须同一路径 |
| `[hub].event_socket` | 事件入口 `socket_path` | 原样绝对化 | CLI `event` 也按同一优先级发现 |
| `[hub].transport` | MCP 传输选择 | P0 只允许 `stdio` | `http` 是 P1，P0 拒绝 |
| `[hub].mcp_port` / `token_env` | P1 `McpConfig` | P0 只记录警告 | 不监听、不校验令牌 |
| `[hub].log_level` / `log_dir` | 应用日志 | CLI > 环境变量 > 配置 > `info` | 见 5.9 |
| `[hub].shutdown_grace_s` | `stop` 的总宽限 | 传给各部件关闭等待 | 不是单个进程的 `stop_grace_s` |
| `[agents.*]` | `AgentSpec` | 逐项归一化 | 见 4.2 |
| `AgentSpec` 且 `role = "worker"`、`spawn = true` | `AgentTemplate`、注册表模板目录、进程管理模板 | `name` / `adapter` / `command` / `args` / `workdir` / `env_keys` / `capabilities` / `role` / `spawn` | 注册表拿完整目录，进程管理只拿这些可拉起模板 |
| `AgentSpec` 且 `role = "lead"`、`spawn = false` | `HubConfig.lead`、注册表模板目录、`McpSocketServer` 的 lead 校验 | 构造 `AgentTemplate` 并放进注册表完整目录；不进进程管理、不登记 | P0 的 lead 是外部进程；注册表用这份模板拒绝 `register` |
| `AgentSpec.env` | `AgentTemplate.env_keys` 与进程管理的宿主解析 | 只把键名交给模板；`${VAR}` 在 spawn 时由进程管理从宿主解析 | 值不写进模板、日志、审计 |
| `AcpConfig` 的 `mcp_command` / `mcp_args` / `mcp_socket` | worker 的 `session/new.mcpServers` | 命令 `alpaca_agent_hub`，参数 `("mcp", "--stdio")`，env 三项 | 由 ACP 按 descriptor 生成，不改 `AgentChannel` |
| 进程段 / 看板段 / 事件段 / 调度段 / 账本段 / 审计段 | 各组件配置对象 | `[process]` / `[dashboard]` / `[events]` / `[scheduler]` / `[ledger]` / `[audit]` 缺失用默认值 | 只做字段允许列表校验，不把整份 TOML 透传 |

`AgentSpec.env` 的 `${VAR}` 在 `build` 阶段做存在性检查，spawn 时由进程管理再解析一次；装配层不读取 `.env` 文件，密钥由启动 shell 导出。`spawn = false` 的 lead 模板进注册表 `templates` 的 `by_name`（供 `register` 拒绝），但不出现在 `page.templates`，因此 `agent.list` 看不到它、调度器也找不到它当 worker。

### 5.3 构造与接线

`build` 只做构造与接线，不启动线程、不打开 socket、不 spawn 进程。接线清单：

| 回调 / 网关 | 注册方 | 提供方 | 线程 | 说明 |
| --- | --- | --- | --- | --- |
| `mcp_tool_surface.wake_task` | 装配层 | MCP 工具面 | 事件循环 | 调度器终态后唤醒 `task.wait` |
| `mcp_tool_surface.on_event` | 装配层 | MCP 工具面 | 事件循环（跨线程先 `call_soon_threadsafe`） | 事件入口落库后唤醒 `event.inbox` |
| `event_entry.set_wake_callback` | 装配层 | 事件入口 | 入口工作线程 | 注入的正是上面的 `on_event`；注入失败拒绝启动 |
| `process_manager.on_exit` | 装配层 | 进程管理监督线程 | 监督线程 | 退出后 `mark_offline` 与 `release_agent` 经网关回事件循环 |
| 注册表网关 | 装配层 | 进程管理 → 注册表 | 监督线程 → 事件循环 | `register` / `mark_offline` 只在事件循环执行 |
| 调度器网关 | 装配层 | 进程管理 → 调度器 | 监督线程 → 事件循环 | `release_agent` 失败只记日志，不阻塞回收 |
| `acp_client.on_round_finished` | 装配层 | ACP 客户端 → 调度器 | 事件循环 | 轮次收尾，先 flush 进度 |
| `acp_client.on_permission_timeout` | 装配层 | ACP 客户端 → 调度器 | 事件循环 | 权限超时收敛 |
| `acp_client.track_question` | 装配层 | ACP 客户端 → 调度器 | 事件循环 | 待决策镜像 |
| `acp_client` 的进度汇 / 收件箱汇 | 装配层 | 账本 | 事件循环 | `append_progress` / `append_message`，不另造接口 |
| `dashboard_export.mark_dirty` | 装配层 | 看板导出 | 调用线程 | 状态变更后立即补写；定时器仍按 `schedule` |
| `dashboard_export` 的快照提供者 | 装配层 | 注册表 / 进程管理 / 账本 / 审计 | 看板线程 | 只读取快照，不写业务 |
| `McpSocketServer.on_connection` | 装配层 | MCP 工具面 | 事件循环 | 交付已绑定 `ToolContext` 的连接；工具面只多一个连接来源 |

接线纪律：只有装配层 import 九个部件；部件之间通过 `top_design` 第 7 节的接口与本文注入的回调通信，不反向 import 装配层。`AcpConfig` 由装配层填 `mcp_command` / `mcp_args` / `mcp_socket`，ACP 在 `session/new` 时按 `AgentDescriptor.agent_id` / `role` 生成 env 三项；`AgentChannel` 不增加 MCP 字段。

### 5.4 启动顺序、回滚与就绪

`start` 的顺序与理由：

| 步骤 | 动作 | 理由 | 失败处理 |
| --- | --- | --- | --- |
| 1 | 解析绝对路径、建 `state_dir` 与 `run/logs` 目录（`0700`） | 后续组件都依赖目录存在 | 失败直接退出 2 |
| 2 | 打开审计日志、拿写者锁、跑打开校验 | 审计是唯一不可丢的记录；打开失败后续都无意义 | 回滚 1，退出 2 |
| 3 | 打开任务账本、建表 / 索引、`quick_check` | 账本是状态权威；schema 不认拒绝启动 | 停审计，退出 2 |
| 4 | 装载完整模板目录，注入注册表 | 注册表要拿到 lead 模板才能明确拒绝登记；`page` 只返回可拉起模板 | 关账本与审计，退出 2 |
| 5 | 构造进程管理，注入模板与 `ManagerConfig` | 进程管理此时不 spawn；只在 scheduler 需要时拉起 | 关闭已打开部件，退出 2 |
| 6 | 构造 ACP 客户端，注入 `AcpConfig` 与回调 | ACP 启动不建会话，只准备包装通道 | 同上 |
| 7 | 构造调度器，注入队列 / 定时器 / 账本 / 注册表 / ACP / 进程管理 | P0 建空表后开放 `submit`，不跑 `reconcile` | 同上 |
| 8 | 构造 MCP 工具面，接 `wake_task` / `on_event` | 先有工具面，才能交付 socket 连接 | 同上 |
| 9 | `McpSocketServer.start`：建目录、处理残留、bind、`chmod 0600`、listen | **最后才监听 MCP**，保证第一帧进来时工具面已就绪 | 关工具面、回滚 5–8，退出 2 |
| 10 | 启动事件入口，绑 `events.sock`，注入 `on_event` | 入口是可选组件；启用时「要么完整可用、要么不启动」 | 停 socket server，回滚 8–9，退出 2 |
| 11 | 启动看板调度，做首轮 `export` | 让用户在 hub 就绪前就能看到状态目录 | 停事件入口与 socket server，回滚，退出 2 |
| 12 | `audit.emit(hub.start)`、组装 `StartupReport`、置 `running` | 生命周期留痕；报告只含路径、顺序、耗时与告警 | 报告失败只记日志，不回滚已就绪的 hub |

**回滚**：`start` 用局部 `started` 列表记录已成功步骤；任一步抛错时：

1. 置 `Hub.state = "failed"`，按 `started` 的逆序调用对应 `stop` / `close`，每一步都捕获异常继续回滚。
2. 只删除本进程创建的 `mcp.sock` 与 `events.sock`；不删路径上原有的普通文件（见 5.6）。
3. `audit.flush()` 尽力执行；审计此时可能已关闭，失败只记应用日志。
4. 抛 `StartupError(component, cause, started, rollback_ok)`；`run` 捕获后写 `hub.start_failed`（若审计可用）并退出 2。

**就绪判据**：`start` 返回即 `Hub.state = "running"`，`mcp.sock` 已 `listen`，`events.sock`（启用时）已 `listen`，看板首轮导出已完成或已明确失败但降级记录已写。调度器允许 `submit`，但此时通常还没有任务；worker 由后续 `task.assign` 触发 `spawn`。

### 5.5 关闭顺序与幂等

`stop` 的顺序是启动的逆序，先断输入、再停生产者、最后停状态：

| 步骤 | 动作 | 理由 | 失败处理 |
| --- | --- | --- | --- |
| 1 | 置 `Hub.state = "stopping"` 与全局 `shutdown_event` | 拒绝新任务、新连接与新事件；让等待者退出 | 无 |
| 2 | `dashboard_export.close()`：停调度线程、做最后一次写 | 看板是只读消费方，最后写保证文件完整 | 记录失败，继续 |
| 3 | `event_entry.close()`：关监听、停线程、`unlink` `events.sock`、排空队列或明确 `unavailable` | 先断外部事件，避免停机中还有新事件 | 记录失败，继续 |
| 4 | `McpSocketServer.stop()`：关监听、断全部 shim、`unlink` `mcp.sock` | 先断 MCP 输入；工具面随后不再收到新调用 | 记录失败，继续 |
| 5 | `scheduler.close()`：停定时器、清等待表、不再派发 | 调度器是最后的生产者；此时没有新任务 | 记录失败，继续 |
| 6 | `acp_client.close_all()`：对每个会话发 `session/close`，失败挂起项 | 先回收会话，不杀进程；进程归进程管理 | 记录失败，继续 |
| 7 | `process_manager.shutdown_all()`：`SIGTERM` 进程组、宽限后 `SIGKILL` | 回收全部 worker；P0 没有 hub 托管 lead，所以只需 worker | 记录未回收的 `agent_id`，继续 |
| 8 | 注册表无 `close`；随进程释放 | 注册表是内存表，关闭不写 `offline` | 无 |
| 9 | `ledger.close()`：先 `flush_progress()` 再关连接 | 不丢已受理的进度 | 记录失败，继续 |
| 10 | `audit.emit(hub.stop)`、`audit.flush()`、关审计 | 最后一个停，保证前面的收尾都有落点 | 失败写 stderr，返回 6 |
| 11 | 关闭日志 handler，置 `Hub.state = "stopped"` | 释放文件句柄 | 无 |

`stop` 幂等：`state` 已是 `stopping` / `stopped` 时直接返回；并发信号只让第一个执行关闭，其余等待同一个 `asyncio.Event`。`stop` 不因单个部件失败而中断；返回前聚合失败项，`run` 在有关键失败（审计 flush 失败、进程组未回收）时退出 6，否则退出 0。关闭被第二次信号打断时跳过剩余宽限、直接 `SIGKILL`，仍尝试刷审计，退出 6。

### 5.6 MCP Unix socket 协议

**路径与权限**：`mcp_socket` 默认 `state_dir/run/mcp.sock`；父目录 `0700`，socket 文件 `0600`。路径长度不超过 100 B（Unix domain socket 的 108 B 上限留余量）。socket 文件同时是单实例锁：同一路径只允许一个 hub。

**残留处理**：`bind` 前若路径已存在：

- `stat` 不是 socket 文件 → 拒绝启动，报 `conflict`，不删除未知文件。
- 是 socket 文件 → 用 200 ms 超时 `connect`：连得上说明另一个 hub 活着，报 `conflict`；连不上（`ECONNREFUSED` / `ENOENT`）说明是上次崩溃的残留，`unlink` 后重新 `bind`。
- `bind` 后立即 `chmod 0600` 再 `listen`；失败则 `unlink` 本进程创建的文件并拒绝启动。

**帧格式**：一行一个 JSON-RPC 2.0 对象，UTF-8，单行上限 1 MiB。hello 成功前，只接受 `hub/hello`；成功后，这一行就是 MCP 帧，由 MCP 工具面按自己的 `tools/list` / `tools/call` 处理。`hub/hello` 不是 MCP 工具，不出现在 `tools/list`，不改变十五个工具的清单。

请求示例：

```json
{"jsonrpc":"2.0","id":1,"method":"hub/hello","params":{"agent_id":"claude-worker#1","role":"worker","client":"dsh/1.2","protocol":1}}
```

成功响应：

```json
{"jsonrpc":"2.0","id":1,"result":{"ok":true,"agent_id":"claude-worker#1","role":"worker","protocol":1,"session_id":null}}
```

失败响应：

```json
{"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"agent not registered","data":{"code":"unavailable","retry_after_ms":50,"retryable":true}}}
```

**hello 校验**：

| 场景 | 判定 | 返回 | 连接处理 |
| --- | --- | --- | --- |
| lead 连接 | `agent_id` 等于配置唯一 lead，且 `role = "lead"`、模板 `spawn = false`；已有 lead 连接则拒绝 | `denied` 或成功 | 成功绑定并登记唯一 lead 连接；拒绝后关闭 |
| worker 连接 | `agent_id` 在注册表、`role = "worker"`、模板 `spawn = true`；已有同 agent 连接则拒绝 | 成功、`denied` 或 `unavailable` | 未注册且在 2 秒窗口内返回可重试 `unavailable`；窗口外仍 `unavailable` 但 `retryable = false` |
| hello 结构 / 版本 | 缺字段、类型不对、`role` 非枚举、`protocol ≠ 1`、hello 前出现别的帧 | `protocol` | 回 JSON-RPC `-32602`，关闭连接 |
| 重复 hello | 已 `bound` 的连接再发 hello | `protocol` | 回 `-32602`，关闭连接 |
| uid 不符 | `SO_PEERCRED` 与 hub 不同 uid | `denied` | 关闭连接；非 Linux 无 `SO_PEERCRED` 时退回文件权限并记一条「未校验对端 uid」警告 |
| 未 hello 超时 | 连接建立后 5 秒内没有 hello | `protocol` | 关闭连接 |

`unavailable` 的 `retry_after_ms = 50`，worker 的重试总预算 2 秒（从连接建立起算）。2 秒后仍未注册，`retryable = false`，shim 退出 3；worker 的工具调用不会成功，由调度器按账本与进程状态处置。

**绑定后**：`bind_connection` 构造 `ToolContext`（`agent_id`、`role`、`session_id = None`、`trace_id` 由每次请求生成），把连接交给 MCP 工具面。请求参数里的 `actor` / `agent_id` 一律忽略并记审计；`role` 只来自 hello，不从请求参数取。P0 的 `session_id` 恒为 `None`：shim 在 ACP `session/new` 之前就连上，拿不到会话号；审计用 `agent_id` + `trace_id` 归因。

**连接上限**：`max_connections = max_processes + 1`（worker 上限加一个 lead），默认 33；超出回 `unavailable`，不排队。连接断开时，MCP 工具面清理该 agent 的挂起长轮询与 `task.wait`，返回 `timeout` 或 `unavailable`；装配层**不**把断开当成 Agent 离线，离线仍由进程管理 `mark_offline` 判定。

**关闭**：`McpSocketServer.stop()` 先关 listener，再对全部 `bound` / `hello_pending` 连接发 EOF 并关闭，最后 `unlink` 本进程创建的 socket 文件。已 `bound` 的连接在关闭期间的新 `tools/call` 返回 `unavailable`；不等待长轮询自然超时。hub 重启后 shim 不自动重连（P1），旧 shim 的工具调用失败；worker 由进程管理重启后重新拉起 shim。

**HTTP（P1）**：`transport = "http"` 时改为监听 `127.0.0.1:${mcp_port}`，令牌从 `token_env` 取，令牌映射到已注册 Agent；P0 配置拒绝该值，没有这条路径。HTTP 与 Unix socket 共用同一套 `ToolContext` 与 `on_connection`，不新增 MCP 工具。

### 5.7 stdio shim 的转发与重试

`alpaca_agent_hub mcp --stdio` 只做四件事：读 `ShimConfig`、连 socket、发 `hub/hello`、双向逐行转发。它不读 `agents.toml`、不查注册表、不解释 `tools/call`，也不写审计。

启动流程：

1. `ShimConfig` 从 `--socket` / `--agent-id` / `--role` 与三个环境变量解析；缺 `socket_path` 或 `agent_id` 退出 2。
2. `connect()` 连 `mcp.sock`，单次超时 1 秒；`ENOENT` / `ECONNREFUSED` 在 2 秒预算内按 50 ms 重试，便于「hub 刚启动、lead 先起」的竞争。
3. 发 `hub/hello`；`unavailable` 按 `retry_after_ms` 重试，预算 2 秒；`denied` / `protocol` 不重试。
4. hello 成功后启动两个泵：stdin 行 → socket，socket 行 → stdout。stdin EOF 时半关 socket 写端，等 socket EOF 后退出 0；socket EOF / 断连时退出 3。
5. 任一行超过 1 MiB、JSON 帧不可转发、stdout 写失败时退出 6；stderr 记一行诊断，stdout 不写任何日志。

重试与退出：

| 场景 | hub 回复 / 现象 | shim 行为 | 退出码 |
| --- | --- | --- | --- |
| 未注册、在 2 秒窗口内 | `unavailable`，`retry_after_ms = 50` | 等待后重发 hello；同一连接，不重建 | 继续 |
| 未注册、超过 2 秒 | `unavailable`，`retryable = false` | 停止重试，stderr 说明 agent 未注册 | 3 |
| 身份 / 角色 / 重复连接 | `denied` | 不重试，stderr 说明原因 | 4 |
| hello 结构 / 版本 / 重复 hello | `protocol` | 不重试，stderr 说明协议不匹配 | 6 |
| socket 不存在 / 拒绝 / 中途断开 | connect 或读失败 | 2 秒内重试 connect；仍失败则退出 | 3 |
| 等待 hello 响应超时 | 无响应 | 按总预算结束 | 5 |
| 内部异常、行超限、stdout 写失败 | — | 记 stderr | 6 |

**身份不入 argv / 日志 / 审计**：`agent_id` 与 `role` 只通过 env 传入，shim 不把 env 值打印到 stderr；hub 的审计只记 `agent_id` / `role` / `client`，不记 env 值。**stdout 只走协议**：shim 的 stdout 是 MCP 帧，任何日志、版本号、异常栈都不能写进去；否则 Agent 的 MCP 客户端会把日志当帧解析。

P0 不自动重连：hub 重启或 socket 断开后，shim 退出，worker 的工具调用失败；worker 进程若仍活着，由调度器/进程管理处置，lead 由用户重启编辑器或重新加载 MCP 配置。P1 才在断开后按退避重连并重发 hello。

### 5.8 CLI 子命令与退出码

| 子命令 | P0 参数 | P0 行为 | P1 |
| --- | --- | --- | --- |
| `run` | `--config PATH`、`--log-level LEVEL` | 读配置、`build`、`start`、等信号、`stop`；前台运行 | 无 |
| `mcp --stdio` | `--socket PATH`、`--agent-id ID`、`--role lead\|worker`、`--client NAME` | 只做 shim；参数覆盖 env；stdout 只走 MCP 帧 | 自动重连 |
| `event` | 沿用事件入口 7.2 的 `--type` / `--source` / `--task` / `--payload` / `--occurred-at` / `--config` / `--socket` / `--timeout` | 复用事件入口的 CLI 客户端，连 `events.sock`；退出码按事件入口映射 | 无 |
| `audit` | `--since` / `--until` / `--task` / `--layer` / `--actor` / `--kind` / `--limit` / `--format` | 只读查询审计卷；损坏行 stderr 汇总 | `audit verify` |
| `dashboard` | `--text`、`--config`、`--state-dir` | 打印一屏状态；浏览器页直接双击 `index.html`，CLI 不开端口 | `dashboard --desktop` |
| `version` | 无 | 打印版本号，退出 0；保留现有入口，不属于五个主命令 | 无 |

退出码：

| 退出码 | 含义 | 触发 |
| --- | --- | --- |
| `0` | 成功 | `run` 正常关闭；`mcp` stdin EOF；`event` 落库；`audit` / `dashboard` 正常输出；`version` |
| `1` | 部分成功（仅 `audit`） | 审计查询输出完成但有损坏行；沿用审计文档的 `bad_lines` 口径 |
| `2` | 本地参数 / 配置错，或 P1 入口 | argparse 失败；`ConfigError`；`run` 启动失败；`audit verify` / `dashboard --desktop` / `transport = "http"` |
| `3` | hub 不可达 | socket 不存在、连接被拒、写失败、读回执前断开；shim 重试耗尽 |
| `4` | hub 拒绝 | `denied` / `conflict` / `not_found` / hub 侧 `invalid_argument` |
| `5` | 超时 | 长轮询到点、shim 等 hello 响应超时、CLI 等回执超时 |
| `6` | 内部错 | `internal`、回执不是合法 JSON、shim 行超限 / stdout 写失败、`run` 关闭关键失败 |

`run` 的配置 / 启动失败固定 2；运行期异常退出 6；收到 `SIGINT` / `SIGTERM` 后正常关闭 0，第二次信号强制退出 6。`event` 的 `invalid_argument` / `denied` / `not_found` 统一映射 4，`timeout` 映射 5，`internal` 映射 6，与事件入口 7.2 一致；`audit` 的目录不存在或参数错映射 2，损坏行映射 1。P1 入口不注册成可用功能，返回 2 并提示「P1 未实现」，不静默降级成别的行为。

### 5.9 日志

| 日志 | 去向 | 内容 | 权限 |
| --- | --- | --- | --- |
| hub 应用日志 | stderr + `state_dir/logs/hub.log` | 启动 / 关闭顺序、部件就绪、socket 路径、连接事件、错误与回滚步骤 | 文件 `0600`，目录 `0700` |
| shim 诊断 | stderr | 连接目标、重试次数、hello 结果、退出原因；不打印 env 值与 MCP 载荷 | 由 Agent/用户捕获 |
| 子进程 stderr | `state_dir/logs/<agent_id>.log` | 由进程管理写，装配层不读、不解析 | 进程管理负责 |
| 审计 | `state_dir/audit/` | 见第 10 节；与应用日志分开 | 审计负责 |

级别优先级：`--log-level` > `AGENT_HUB_LOG_LEVEL` > `[hub].log_level` > `info`。格式沿用现有 `observability` 的 `%(asctime)s %(levelname)-7s %(name)s | %(message)s`，P0 不改成 JSON。日志中禁止出现：环境变量值、令牌、任务目标 / 验收标准正文、MCP 请求 / 响应载荷正文、worker 自由文本。路径、命令、`agent_id`、`role`、`conn_id`、`trace_id` 可以出现。P1 才做按大小 / 日期轮转与保留；P0 只保证当前文件可读。

`setup_logging` 在 `main` 读配置之前先装一个 stderr-only 的 handler，保证配置错误也有日志；配置读成功后再加文件 handler。shim 不调用 `setup_logging` 的文件分支，只写 stderr，避免和 Agent 自己的日志文件争用。

### 5.10 外部 lead 接入

P0 的 lead 是用户编辑器 / DSH 里的 Agent，hub 不为它建 ACP 会话。用户在 lead 的 MCP 配置里加一项：

```json
{
  "mcpServers": {
    "hub": {
      "command": "alpaca_agent_hub",
      "args": ["mcp", "--stdio"],
      "env": {
        "ALPACA_AGENT_HUB_SOCKET": "/abs/path/state/run/mcp.sock",
        "ALPACA_AGENT_HUB_AGENT_ID": "main",
        "ALPACA_AGENT_HUB_ROLE": "lead"
      }
    }
  }
}
```

接入步骤：先启动 `alpaca_agent_hub run`，从 `StartupReport` / 日志拿到 `mcp.sock` 的绝对路径；再在 lead 里加载 MCP 配置。lead 的 shim 连上后发 `hub/hello`，hub 校验 `agent_id = "main"`、`role = "lead"`、配置里该模板 `spawn = false`，只允许一条 lead 连接。lead 不进注册表，`agent.list` 的 `agents` 与 `templates` 都不含它；它派活时 `task.assign.worker` 只能点 worker 实例名或 worker 模板名。

结果回 lead 的 P0 路径：

1. 每次工具返回都带 `unread_peer` / `unread_event`，lead 可以在任意一次调用里看到未读。
2. lead 主动 `task.wait` 在同一 turn 内等终态；已终态立即返回，未终态挂起到 `wake_task` 或超时。
3. lead 用 `task.progress` / `task.status` / `task.list` / `peer.inbox` / `event.inbox` 主动拉取。
4. `notify_lead` 在 P0 只写账本 lead 收件箱，返回 `LeadDelivery(status = inboxed)`；hub 没有 lead 的 ACP 会话，不做推送。

lead 断开后 hub 继续运行；调度器写收件箱，lead 重新连上后靠未读计数与 `peer.inbox` 取。P0 只允许一条 lead 连接；同一 `agent_id` 的第二条连接返回 `denied`。P1 才支持 `spawn = true` 的 lead、用户入口与推送；届时 lead 由 hub 拉起，`AgentDescriptor.role = "lead"` 仍不登记进注册表，推送走 ACP 会话。

## 6. 身份与权限

### 6.1 调用方与身份来源

| 调用方 | 身份来源 | 可做什么 | 不能做什么 |
| --- | --- | --- | --- |
| 本机用户 / 运维 | 操作系统 uid + 能读 `mcp.sock` / `events.sock` | 运行 `run`、`event`、`audit`、`dashboard`；能连 socket 就能投递 | 不能伪造 lead / worker 身份；不能改审计卷 |
| 外部 lead | `hub/hello` 的 `agent_id` + `role`，匹配配置唯一 lead 且 `spawn = false`；socket 文件 `0600` + 同 uid | 调 lead 工具集、派活、查进度、等结果 | 不登记、不接任务、不能当 worker；不能开第二条 lead 连接 |
| worker | `hub/hello` 的 `agent_id` + `role`，必须在注册表且 role 为 worker；模板 `spawn = true` | 调 worker 工具集、交结果、收发同侪消息、读事件 | 不能派活、不能取消别人的任务、不能冒充 lead |
| shim 进程 | 启动它的 Agent；自身不认证 | 代表 Agent 建立一条连接 | 不解析业务、不写审计、不能改身份 |
| hub 内部部件 | 进程内函数调用；`meta.actor` 由调用方填 | 按各组件接口协作 | 不能绕过装配层接线；不能反向 import 装配层 |
| HTTP 客户端（P1） | `token_env` 的令牌映射到已注册 Agent | P1 才存在 | P0 无此路径 |

信任边界：P0 不引入令牌。**本机同 uid + socket 文件 `0600` 就是身份边界**；能读 socket 的人本来就能投递事件或连 MCP。`SO_PEERCRED` 在 Linux 上校验 uid；非 Linux 没有该能力时退回文件权限，并在启动日志与 `StartupReport.warnings` 记一条「未校验对端 uid」，不静默假装已校验。`McpHello.client` 只是诊断信息，不参与授权；请求参数里的 `actor` / `agent_id` 一律忽略并记审计。

MCP 工具面的权限矩阵仍由各工具自己的 `role` 判定；装配层只负责把正确的 `role` 绑定到连接上，不替工具面做权限决策。`event` CLI 的 `source` 白名单、`audit` 的只读边界分别由事件入口与审计负责。

### 6.2 线程与调用纪律

- **一个事件循环**：`start` / `stop` / `McpSocketServer` / MCP 工具面 / 调度器 / ACP 都在 asyncio 事件循环上；`run` 用 `asyncio.run` 驱动。
- **同步组件回事件循环**：进程管理监督线程、事件入口工作线程、审计写线程、看板线程通过装配层注入的 `call_soon_threadsafe` 网关回调；网关等待上限 2 秒，超时只记日志，不在后台线程直接碰事件循环对象。
- **不在事件循环里阻塞**：`spawn` / `stop` 由调度器用 `asyncio.to_thread` 包一层；`McpSocketServer` 的 accept / read 用 asyncio 流，不另起阻塞线程。
- **shim 是独立进程**：用两个泵线程或 `selectors` 均可，本文不规定实现；关键是 stdout 只写协议帧、stderr 只写诊断、不在 shim 里解析 MCP。
- **关闭时的锁**：`Hub.state` 与 `shutdown_event` 只由事件循环线程改；`stop` 的重复调用通过 `asyncio.Lock` 串行；信号 handler 只 `loop.call_soon_threadsafe` 置事件，不做清理。
- **审计背压**：`emit` 队列满会阻塞生产者，这是审计的既定策略；装配层接受这一点，不在启动/关闭路径上绕过它。关闭时最后一次 `emit` 可能等待，受 `shutdown_grace_s` 约束。

## 7. 接口规格

### 7.1 build

```python
def build(config_path: str) -> Hub
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `config_path` | `str` | 配置文件路径 | `configs/agents.toml` |

- 返回：`Hub`，九个部件已构造、回调已接好，但未启动。
- 错误：`ConfigError`（退出 2）；构造期不抛 `unavailable` / `conflict`，因为这些是启动期错误。
- 幂等：不幂等；每次调用新建一个 `Hub`，不共享状态。
- 备注：不打开 socket、不起线程、不 spawn 进程、不写业务状态；可以安全地用于配置校验测试。

### 7.2 start

```python
async def start(hub: Hub) -> StartupReport
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `hub` | `Hub` | `build` 的返回值 | 无 |

- 返回：`StartupReport`；`hub.state` 置 `running`。
- 错误：`StartupError`，含 `component`、`cause`、`started`、`rollback_ok`；调用方据此退出 2。
- 幂等：不幂等；`state ≠ "building"` 时返回 `conflict`，不重复启动。
- 备注：顺序见 5.4；任一步失败按 5.4 回滚；`mcp.sock` / `events.sock` 只删本进程创建的文件。

### 7.3 stop

```python
async def stop(hub: Hub, reason: str = "operator") -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `hub` | `Hub` | 已启动的 hub | 无 |
| `reason` | `str` | `operator` / `signal` / `startup_failed` | `"operator"` |

- 返回：无；`hub.state` 置 `stopped`。
- 错误：不抛业务错误；关键失败（审计 flush 失败、进程组未回收）记录在日志与 `shutdown_reason`，`run` 据此退出 6。
- 幂等：是；`stopping` / `stopped` 时直接返回，重复调用等待同一个关闭完成。
- 备注：顺序见 5.5；不因单个部件失败中断；第二次信号可提前升级 `SIGKILL`。

### 7.4 main

```python
def main(argv: list[str] | None = None) -> int
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `argv` | `list[str] \| None` | 命令行参数；`None` 时取 `sys.argv[1:]` | `None` |

- 返回：退出码，见 5.8。
- 错误：argparse 失败由 argparse 退出 2；业务异常映射到 2/3/4/5/6，不把异常栈打到 stdout。
- 幂等：短命命令天然幂等；`run` 不是幂等，同一 `mcp.sock` 第二个实例报 `conflict` 并退出 2。
- 备注：`main` 只做分发与顶层异常映射；实际逻辑在 `build` / `start` / `stop` 与三个 CLI 函数里。

### 7.5 McpSocketServer

```python
class McpSocketServer:
    def __init__(self, path: str, lead: AgentSpec, lookup_worker: Callable[[str], bool],
                 on_connection: Callable[[object], None], audit: object,
                 max_connections: int = 33) -> None: ...
    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def handle_hello(self, record: ConnectionRecord, hello: McpHello) -> HelloReply: ...
    async def bind_connection(self, record: ConnectionRecord) -> None: ...
    async def close_connection(self, conn_id: str, reason: str) -> None: ...
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `path` | `str` | socket 绝对路径 | 无 |
| `lead` | `AgentSpec` | 唯一 lead 的配置，用于 hello 校验 | 无 |
| `lookup_worker` | `Callable[[str], bool]` | 查注册表；返回是否是在册 worker | 无 |
| `on_connection` | `Callable[[object], None]` | 交付已绑定连接给 MCP 工具面 | 无 |
| `audit` | `AuditLog` | 写 `mcp.connect` / `mcp.hello` / `mcp.denied` / `mcp.disconnect` | 无 |
| `max_connections` | `int` | 连接上限 | `33` |

- 返回：`start` / `stop` 返回 `None`；`handle_hello` 返回 `HelloReply`。
- 错误：`start` 在路径冲突、目录不可写、`bind` 失败时抛 `StartupError`；`handle_hello` 不抛，失败都在 `HelloReply.error`。
- 幂等：`start` 重复调用返回 `conflict`；`stop` 重复调用无操作。
- 备注：只解析 hello 与帧边界，不解析 `tools/call`；不在 server 里做业务权限；连接断开只通知工具面，不碰注册表。

### 7.6 ShimProxy

```python
class ShimProxy:
    def __init__(self, config: ShimConfig) -> None: ...
    def run(self) -> int: ...
    def connect(self) -> socket.socket: ...
    def hello(self, sock: socket.socket) -> HelloReply: ...
    def pump_stdin(self, sock: socket.socket) -> None: ...
    def pump_socket(self, sock: socket.socket) -> None: ...
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `config` | `ShimConfig` | socket、身份、重试与行上限 | 无 |
| `run` | — | connect、hello、双向转发、返回退出码 | 无 |
| `connect` | — | 连 socket，含 ENOENT / ECONNREFUSED 重试 | 无 |
| `hello` | — | 发 `hub/hello`、按 `retry_after_ms` 重试 | 无 |
| `pump_stdin` | — | stdin 行 → socket | 无 |
| `pump_socket` | — | socket 行 → stdout | 无 |

- 返回：`run` 返回 0/2/3/4/5/6；`connect` 返回已连接 socket；`hello` 返回 `HelloReply`。
- 错误：连接失败、hello 被拒、行超限、stdout 写失败都在 `run` 里映射成退出码，不向调用方抛未捕获异常。
- 幂等：每次进程启动一条连接；不重连已建立的连接。
- 备注：不读配置文件、不写审计、不打印 env 值；stdout 只写 MCP 帧。

## 8. 调用时序

画图与说明的规则：每张图先写「过程 / 调用方 / 输入 / 输出」，再给有序列表；列表编号与图中 `autonumber` 的编号一一对应，`Note` 不占编号。图只画 P0 的成功路径；hello 重试在 8.2 用一条重试消息表示，失败分支见 5.6 / 5.7 / 9.3。

### 8.1 hub 启动

过程：`run` 读配置、构造九个部件、按序启动、绑 MCP socket、启动事件入口与看板，最后返回 `StartupReport`；调用方：用户/运维；输入：`--config`；输出：运行中的 hub 与启动报告。

```mermaid
sequenceDiagram
    autonumber
    participant RUN as run 入口
    participant ASM as 装配层
    participant CFG as 配置
    participant AUD as 审计日志
    participant LED as 任务账本
    participant REG as 注册表
    participant PM as 进程管理
    participant ACP as ACP 客户端
    participant SCH as 任务调度器
    participant MCP as MCP 工具面
    participant SRV as McpSocketServer
    participant EVT as 事件入口
    participant DSH as 看板导出
    participant FS as 状态目录

    RUN->>ASM: main(["run", "--config", path])
    ASM->>CFG: load_config(path)
    CFG-->>ASM: HubConfig（唯一 lead 已校验）
    ASM->>ASM: build(hub)：构造九部件
    ASM->>AUD: open()：打开审计卷
    AUD-->>ASM: 就绪（写者锁已拿）
    ASM->>LED: open()：建目录、quick_check
    LED-->>ASM: 就绪（schema 版本匹配）
    ASM->>REG: load_templates(完整目录，含 lead 模板)
    REG-->>ASM: TemplateCatalog
    ASM->>PM: 注入模板与 ManagerConfig
    PM-->>ASM: 就绪（未 spawn）
    ASM->>ACP: 注入 AcpConfig 与回调
    ASM->>SCH: 注入依赖与回调
    ASM->>MCP: 构造工具面并接 wake_task / on_event
    ASM->>SRV: start()：bind + listen
    SRV->>FS: 建 state/run，bind 后 chmod 0600
    ASM->>EVT: start()：绑事件 socket
    ASM->>DSH: start()：首轮 export
    DSH->>FS: 原子写四文件
    ASM->>AUD: emit(hub.start)
    AUD-->>ASM: 入队
    ASM-->>RUN: StartupReport
    RUN->>RUN: 进入信号等待
```

1. `run` 入口调用 `main(["run", "--config", path])`；输入是命令行，输出是后续启动流程的入口。
2. 装配层调 `load_config(path)` 读 TOML；输入是路径，输出原始配置或 `ConfigError`。
3. 配置校验唯一 lead、`lead.spawn = false`、worker `spawn = true`、路径与 P0 拒绝项，返回 `HubConfig`；不合法在这里退出 2。
4. 装配层调 `build(hub)` 构造九个部件并接线；输入是 `HubConfig`，输出未启动的 `Hub`，不打开 socket、不起线程。
5. 打开审计日志，拿写者锁；输入是 `state_dir/audit`，输出已就绪的写线程与卷。
6. 审计返回就绪；拿不到锁或卷不可写时 `start` 回滚并退出 2。
7. 打开任务账本，建目录、跑 `quick_check`、建表与索引；输入是 `db_path`，输出可用的读写连接。
8. 账本返回就绪；schema 版本不认或库损坏时按 `unavailable` 拒绝启动，退出 2。
9. 注册表装载完整模板目录；输入是含 `spawn = false` lead 模板的模板元组，输出 `TemplateCatalog`。
10. 注册表返回目录；`by_name` 含 lead 模板供 `register` 拒绝，`page.templates` 只含 `spawn = true` 的 worker 模板。
11. 进程管理注入模板与 `ManagerConfig`；此时不 `spawn`，输出就绪的监督线程与空记录表。
12. 进程管理返回就绪；后续由调度器按需 `spawn`。
13. ACP 客户端注入 `AcpConfig`（含 `mcp_command = alpaca_agent_hub`、`mcp_args = ("mcp", "--stdio")`、`mcp_socket`）与三个回调。
14. 调度器注入队列、定时器、账本、注册表、ACP、进程管理、`wake_task` 与 `notify_lead`；P0 建空表后直接开放 `submit`。
15. MCP 工具面构造并接 `wake_task` / `on_event`；输出可接受连接的处理器，但还没有监听。
16. `McpSocketServer.start()`：建运行目录、处理残留、`bind`、`chmod 0600`、`listen`；输入是 `mcp_socket`，输出可接受连接的 listener。
17. 状态目录确认 `state/run` 存在、socket 文件权限 `0600`；失败则回滚并删本进程创建的文件。
18. 事件入口 `start()` 绑 `events.sock`，注入 `on_event`；输入是 `event_socket`，输出可接受投递的入口。
19. 看板导出 `start()` 启动调度并做首轮 `export`；输入是状态目录与快照提供者，输出首轮状态文件。
20. 看板原子写 `state.json` / `state.js` / `events.jsonl` / `index.html`；输入是首轮快照，输出可被浏览器读取的四文件。
21. 装配层投递 `hub.start`；输入是启动组件、耗时、socket 路径，输出一条 `layer = hub` 审计。
22. 审计入队即返回；投递失败只记应用日志，不回滚已就绪的 hub。
23. 装配层返回 `StartupReport`；输入是已启动顺序、路径、耗时与告警，输出启动回执。
24. `run` 进入信号等待；输入是 `shutdown_event`，输出是关闭触发前的挂起。

### 8.2 worker shim 连接（含 hello 重试）

过程：进程管理拉起 worker，ACP 在 `session/new` 注入 `mcpServers`，worker 启动 shim，shim 连 socket 并发 hello；注册表尚未登记时 hub 返回可重试 `unavailable`，shim 等待后重发，登记成功后绑定并开始转发 MCP；调用方：worker 与 ACP；输入：worker 身份与 socket 路径；输出：一条已绑定的 MCP 连接。

```mermaid
sequenceDiagram
    autonumber
    participant PM as 进程管理
    participant ACP as ACP 客户端
    participant W as worker
    participant SH as ShimProxy
    participant SRV as McpSocketServer
    participant HELLO as handle_hello
    participant REG as 注册表
    participant MCP as MCP 工具面

    PM->>W: spawn 子进程（stdio）
    ACP->>W: session/new(mcpServers=[hub stdio])
    W->>SH: 启动 alpaca_agent_hub mcp --stdio（3 个 env）
    SH->>SRV: connect(mcp.sock, 1 s)
    SRV-->>SH: 已接受
    SH->>SRV: hub/hello {agent_id, role=worker, protocol=1}
    SRV->>HELLO: parse_hello
    HELLO->>REG: get(agent_id)
    REG-->>HELLO: None（尚未 register）
    HELLO-->>SH: error unavailable, retry_after_ms=50
    SH->>SH: 等待 retry_after_ms
    SH->>SRV: hub/hello（重试，≤2 s）
    SRV->>HELLO: parse_hello
    HELLO->>REG: get(agent_id)
    REG-->>HELLO: AgentDescriptor(role=worker)
    HELLO->>SRV: bind_connection
    SRV-->>SH: result ok {protocol=1, session_id=null}
    W->>SH: MCP initialize / tools/list
    SH->>MCP: 逐行转发（经 socket）
    MCP-->>SH: tools/list result
    SH-->>W: stdout 帧
    W->>SH: tools/call task.complete
    SH->>MCP: 逐行转发
    MCP-->>SH: result Ack
    SH-->>W: stdout 帧
    SRV->>MCP: 断开通知，清挂起项
```

1. 进程管理按模板拉起 worker 子进程，stdio 三段就绪；输入是 `AgentTemplate`，输出是带 `AgentChannel` 的 worker。
2. ACP 客户端发 `session/new`，`mcpServers` 里是 `alpaca_agent_hub mcp --stdio` 与三项 env；输入是 worker 的 `agent_id` / `role`，输出带 MCP 挂载的会话。
3. worker 按 `mcpServers` 启动 shim，环境里带 `ALPACA_AGENT_HUB_SOCKET` / `ALPACA_AGENT_HUB_AGENT_ID` / `ALPACA_AGENT_HUB_ROLE`；输入是三项 env，输出是 shim 进程。
4. shim 用 1 秒超时 `connect` `mcp.sock`；输入是 `socket_path`，输出已建立的连接。
5. `McpSocketServer` 接受连接并创建 `ConnectionRecord`，状态 `connected`；输入是 listener，输出待 hello 的连接。
6. shim 发 `hub/hello`，`agent_id` 是 `模板#n`、`role = "worker"`、`protocol = 1`；输入是 `ShimConfig`，输出一条 JSON-RPC 请求。
7. `McpSocketServer` 把 hello 交给 `handle_hello` 解析；输入是原始参数，输出 `McpHello` 或 `protocol` 错误。
8. `handle_hello` 用 `agent_id` 查注册表；输入是实例名，输出 `AgentDescriptor` 或 `None`。
9. 注册表返回 `None`：worker 的 `register` 尚未完成；此时不能绑定，但还不能判死。
10. `handle_hello` 返回 `unavailable`，`retry_after_ms = 50`、`retryable = true`；输入是未注册事实，输出可重试错误。
11. shim 等待 `retry_after_ms`；输入是错误里的毫秒数，输出下一次尝试的时间。
12. shim 在同一连接上重发 `hub/hello`，总预算 2 秒；输入是同一 `ShimConfig`，输出第二次请求。
13. `McpSocketServer` 再次交给 `handle_hello`；输入是原始参数，输出新的校验结果。
14. `handle_hello` 再次查注册表；输入是实例名，输出当前登记状态。
15. 注册表返回 `AgentDescriptor(role = "worker")`；此时进程管理已完成 `register`，可以绑定。
16. `handle_hello` 调 `bind_connection` 构造 `ToolContext`（`session_id = None`）并把连接交给 MCP 工具面；输入是已校验记录，输出绑定完成。
17. `McpSocketServer` 回 `result ok`，带 `protocol = 1` 与 `session_id = null`；输入是绑定结果，输出 hello 成功回执。
18. worker 经 shim 发 MCP `initialize` / `tools/list`；输入是 MCP 客户端请求，输出待转发的帧。
19. shim 把帧逐行转到 socket，`McpSocketServer` 交给 MCP 工具面；输入是帧，输出工具面的处理入口。
20. MCP 工具面返回 `tools/list` 结果；输入是请求，输出工具清单，仍由 shim 逐行转回。
21. shim 把结果写到 stdout；输入是 socket 帧，输送给 worker 的 MCP 客户端。
22. worker 调 `tools/call task.complete`；输入是任务结果，输出待转发的 MCP 请求。
23. shim 逐行转发到 MCP 工具面；输入是请求帧，输出工具面的执行入口。
24. MCP 工具面返回 `Ack`；输入是 `task.complete`，输出结果回执。
25. shim 把 `Ack` 写到 stdout；输入是响应帧，输出给 worker。
26. 连接断开时 `McpSocketServer` 通知 MCP 工具面清理该 agent 的挂起长轮询与 `task.wait`；输入是 `conn_id`，输出清理完成，不标记 Agent 离线。

### 8.3 外部 lead shim 连接

过程：用户在自己的编辑器 / DSH 里启动 lead，lead 按 MCP 配置拉起 shim；shim 连 socket 发 hello，hub 按配置校验唯一 lead 并绑定；lead 随后用 `agent.list` / `task.assign` / `task.wait` / `task.progress` 派活与取结果；调用方：用户与 lead；输入：lead 的 MCP 配置；输出：一条已绑定的 lead 连接与工具结果。

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant L as 外部 lead Agent
    participant SH as ShimProxy
    participant SRV as McpSocketServer
    participant HELLO as handle_hello
    participant CFG as 配置
    participant MCP as MCP 工具面

    U->>L: 需求
    L->>SH: 读取 MCP 配置并启动 mcp --stdio
    SH->>SRV: connect(mcp.sock)
    SRV-->>SH: 已接受
    SH->>SRV: hub/hello {agent_id=main, role=lead, protocol=1}
    SRV->>HELLO: parse_hello
    HELLO->>CFG: 校验唯一 lead 且 spawn=false
    CFG-->>HELLO: 匹配
    HELLO->>SRV: 绑定并登记唯一 lead 连接
    SRV-->>SH: result ok {session_id=null}
    L->>SH: tools/call agent.list
    SH->>MCP: 转发
    MCP-->>SH: AgentPage
    SH-->>L: result
    L->>SH: tools/call task.assign
    SH->>MCP: 转发
    MCP-->>SH: TaskReceipt(queued)
    SH-->>L: result
    L->>SH: tools/call task.wait
    SH->>MCP: 转发
    MCP-->>SH: TaskWaitResult + unread
    SH-->>L: result
    L->>SH: tools/call task.progress
    SH->>MCP: 转发
    MCP-->>SH: TaskProgressPage
    SH-->>L: result
    L->>U: 汇总答复
    Note over MCP,L: P0 不推送；结果写 lead 收件箱，lead 靠 task.wait / task.progress 与工具返回的 unread 取。
```

1. 用户在自己的编辑器 / DSH 里向 lead 提出需求；输入是自然语言，输出是 lead 的下一轮规划。
2. lead 按 MCP 配置启动 `alpaca_agent_hub mcp --stdio`，环境里带 socket、`agent_id = "main"`、`role = "lead"`；输入是 MCP 配置，输出 shim 进程。
3. shim 用 1 秒超时连 `mcp.sock`；输入是 `socket_path`，输出连接。
4. `McpSocketServer` 接受连接并建 `ConnectionRecord`；输入是 listener，输出待 hello 的连接。
5. shim 发 `hub/hello`，`agent_id = "main"`、`role = "lead"`、`protocol = 1`；输入是 `ShimConfig`，输出一条 JSON-RPC 请求。
6. `McpSocketServer` 交给 `handle_hello` 解析；输入是原始参数，输出 `McpHello` 或 `protocol` 错误。
7. `handle_hello` 查配置：唯一 lead 的 `agent_id` 是否是 `main`、是否 `spawn = false`；输入是 lead 配置，输出匹配或拒绝。
8. 配置返回匹配；P0 的 lead 不登记进注册表，只在 `McpSocketServer` 里占一个 lead 连接位。
9. `handle_hello` 绑定连接并登记「唯一 lead 连接已占用」；输入是校验结果，输出绑定完成；已有 lead 连接时这里返回 `denied`。
10. `McpSocketServer` 回 `result ok`，`session_id = null`；输入是绑定结果，输出 hello 成功回执。
11. lead 调 `tools/call agent.list`；输入是 `AgentQuery`，输出待转发请求。
12. shim 把请求逐行转到 MCP 工具面；输入是帧，输出工具面的处理入口。
13. MCP 工具面读注册表，返回 `AgentPage`；输入是查询，输出在册 worker 与可拉起模板，不含 lead。
14. shim 把 `AgentPage` 写回 lead；输入是响应帧，输出给 lead 的工具结果。
15. lead 调 `tools/call task.assign` 点名 worker；输入是 `TaskSpec`，输出待转发请求。
16. shim 转发到 MCP 工具面；输入是帧，输出工具面的执行入口。
17. MCP 工具面建任务并交调度器，返回 `TaskReceipt(queued)`；输入是 `TaskSpec`，输出任务号与 `queued`。
18. shim 把回执写回 lead；输入是响应帧，输出给 lead 的工具结果。
19. lead 调 `tools/call task.wait` 等终态；输入是任务号与 `timeout_s`，输出待转发请求。
20. shim 转发到 MCP 工具面；输入是帧，输出长轮询入口。
21. MCP 工具面返回 `TaskWaitResult` 与 `unread_peer` / `unread_event`；输入是任务号，输出结果或 `timed_out`。
22. shim 把结果写回 lead；输入是响应帧，输出给 lead 的工具结果。
23. lead 调 `tools/call task.progress` 补取进度；输入是任务号与 `since_seq`，输出待转发请求。
24. shim 转发到 MCP 工具面；输入是帧，输出进度查询入口。
25. MCP 工具面返回 `TaskProgressPage`；输入是任务号与游标，输出进度增量。
26. shim 把进度写回 lead；输入是响应帧，输出给 lead 的工具结果。
27. lead 把结果汇总给用户；输入是 `TaskWaitResult` / 进度，输出面向用户的答复。

### 8.4 关闭流程

关闭不画时序图，按 5.5 的顺序执行，失败分支如下：

1. `run` 收到 `SIGINT` / `SIGTERM`，置 `shutdown_event`；第二次信号只把 `force` 置真，不直接 `os._exit`。
2. 看板 `close()`：停调度线程、做最后一次 `export`；失败只记日志，不阻止后续步骤。
3. 事件入口 `close()`：关监听、停线程、`unlink` `events.sock`、排空队列；未处理请求逐个回 `unavailable`。
4. `McpSocketServer.stop()`：关 listener、断全部 shim、`unlink` `mcp.sock`；hub 重启后 shim 不会自动重连。
5. 调度器 `close()`：停定时器、清等待表、不再派发；已派出的轮次由 ACP 的 `close` 收尾。
6. ACP `close_all()`：对每个会话发 `session/close`，失败挂起项；不杀进程、不关原始 fd。
7. 进程管理 `shutdown_all()`：对全部进程组 `SIGTERM`，宽限后 `SIGKILL`；未回收的只记日志，不无限等待。
8. 账本 `close()`：先 `flush_progress()` 再关连接；审计 `emit(hub.stop)`、`flush()`、关审计；最后关日志 handler。
9. 有关键失败（审计 flush 失败、进程组未回收）时 `run` 退出 6；否则退出 0。

## 9. 处理流程

### 9.1 启动到就绪

```text
main(["run"])
  → load_config / validate_config
  → build(Hub)
  → start(Hub)
       → audit.open        （失败：回滚 0，退出 2）
       → ledger.open       （失败：audit.close，退出 2）
       → registry.load     （失败：ledger.close → audit.close，退出 2）
       → process_manager.init
       → acp.init
       → scheduler.init
       → mcp.init
       → mcp_socket_server.start   （失败：回滚 5–9，退出 2）
       → event_entry.start         （失败：socket_server.stop → 回滚 5–8，退出 2）
       → dashboard.start           （失败：event_entry.close → socket_server.stop → 回滚，退出 2）
       → audit.emit(hub.start)
  → 返回 StartupReport，置 running
  → 等 shutdown_event
```

回滚只按已成功的 `started` 列表逆序执行；未启动的部件不调用 `stop`。`mcp.sock` / `events.sock` 只在 `bind` 成功后由本进程创建，回滚时只删这两个文件，不删路径上原有的普通文件。

### 9.2 CLI 分发与退出码

```text
main(argv)
  ├─ run        → load_config → build → start → 等信号 → stop
  ├─ mcp        → 必须带 --stdio；构造 ShimConfig → ShimProxy.run
  ├─ event      → 事件入口的 CLI 客户端 → events.sock → 回执 → 退出码
  ├─ audit      → 审计 query；verify 在 P0 返回 2
  ├─ dashboard  → --text 打印；--desktop 在 P0 返回 2
  └─ version    → 打印版本，退出 0
```

顶层捕获 `ConfigError` / `StartupError` → 2；`Unavailable` / socket 连接失败 → 3；`Denied` / `Conflict` / `NotFound` → 4；`Timeout` → 5；其他未预期异常 → 6。所有异常只写 stderr，不把 traceback 写到 stdout；`run` 在启动失败时不留下 socket 文件与后台线程。

### 9.3 shim 连接状态机

| 状态 | 进入条件 | 出口 | 说明 |
| --- | --- | --- | --- |
| `connected` | accept 成功 | `hello_pending` / `closed` | 已建连接，尚未收到 hello；5 秒没 hello 由 server 关闭 |
| `hello_pending` | 收到合法结构但身份未通过 | `bound` / `closed` | worker 未注册时回 `unavailable`，保持可重试；`denied` / `protocol` 直接关闭 |
| `bound` | `handle_hello` 成功并 `bind_connection` | `closed` | 一条连接一个 `ToolContext`；P0 `session_id = None` |
| `closed` | EOF、stop、拒绝、超时 | — | 通知 MCP 工具面清理挂起项；不标记 Agent 离线 |

单 lead / 单 worker 的约束在 server 的 `lead_conn` 与 `worker_conns[agent_id]` 两个索引上；绑定前先查重，已有连接直接 `denied`，不替换旧连接。

### 9.4 关闭、信号与残留 socket

- **信号**：`run` 在事件循环里用 `loop.add_signal_handler` 注册 `SIGINT` / `SIGTERM`；handler 只 `event.set()`，清理在 `stop` 里做。第二次信号置 `force`，让进程管理的宽限缩短为 0，仍尝试刷审计。
- **幂等**：`stop` 用 `asyncio.Lock` 串行；重复调用等待同一个完成事件，不重复 `unlink`、不重复 `close`。
- **残留 socket**：正常关闭 `unlink`；崩溃时文件残留，下次启动按 5.6 的 200 ms `connect` 判断：活 socket 报 `conflict`，死 socket `unlink` 后重建；普通文件不删。
- **崩溃**：没有 `stop` 可执行；子进程随 stdio 关闭退出，少数卡住的进程组由 P1 的 pid 文件五重校验清理（P0 不做）。残留的 `mcp.sock` / `events.sock` 由下次启动清理。
- **重启**：P0 的 shim 不自动重连；worker 的工具调用失败，lead 重新加载 MCP 配置；任务由 lead 用 `task.cancel` 或重新派活收敛。

## 10. 审计

装配层只写生命周期与传输层记录，不重复各部件自己的业务审计。`layer` 用 `hub` 或 `mcp`，字段沿用 [top_design.md](../top_design.md) 5.27；`args` 不含环境变量值、令牌、MCP 载荷正文与任务正文。

| 记录 | layer | kind | 触发 | args |
| --- | --- | --- | --- | --- |
| 启动完成 | `hub` | `hub.start` | `start` 全部就绪后 | `component_order`、`socket_path`、`duration_ms`、`warnings` |
| 启动失败 | `hub` | `hub.start_failed` | 回滚结束且审计仍可用 | `component`、`error_code`、`started`、`rollback_ok` |
| 关闭 | `hub` | `hub.stop` | `stop` 进入关闭前 | `reason`、`grace_ms`、`unreclaimed` |
| socket 冲突 | `hub` | `hub.socket_conflict` | bind 前发现活 socket 或普通文件 | `path`、`peer_alive` |
| shim 接入 | `mcp` | `mcp.connect` | accept 成功 | `conn_id`、`peer_uid` |
| hello 成功 | `mcp` | `mcp.hello` | 绑定成功 | `agent_id`、`role`、`client`、`protocol` |
| hello 拒绝 | `mcp` | `mcp.denied` | `denied` / `protocol` / 重试窗口耗尽 | `agent_id`、`role`、`code`、`retryable` |
| shim 断开 | `mcp` | `mcp.disconnect` | 连接关闭 | `conn_id`、`agent_id`、`reason` |

规则：

- **成功才写业务记录**：`hub.start` / `hub.stop` 在动作成功后写；`hub.start_failed` 是失败记录，由装配层在回滚后写；`mcp.connect` 在连接建立后写，`mcp.denied` 在拒绝时写。
- **重试不刷审计**：worker 的 hello 重试只记应用日志，不每次写 `mcp.denied`；只有窗口耗尽才写一条带 `retryable = false` 的拒绝。
- **正文只留标识**：`agent_id` / `role` / `client` / `conn_id` / `path` / `code` 可以记；env 值、MCP 请求与响应正文、任务正文不记。`client` 是 Agent 自报，按不可信数据处理。
- **审计失败不回滚**：`emit` 入队即返回；队列满按审计背压阻塞，装配层接受；`hub.start` 投递失败只记应用日志，不回滚已就绪的 hub。审计打开失败则拒绝启动（见 5.4）。
- **关闭顺序**：`hub.stop` 在审计关闭之前投递并 `flush`；之后的 `mcp.disconnect` 若审计已关闭，只记应用日志，不再补写。
- **CLI 本地错误不审计**：参数解析失败、配置错、socket 连不上发生在 hub 之外，没有审计落点；`event` 的投递审计由事件入口写，`audit` 只读，`dashboard` 只读。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 配置 | 零个 / 两个 lead；`lead.spawn = true`；worker `spawn = false`；`role` 非法；名称含 `#`；`command` 缺失；`workdir` 不存在；`env` 键名非法；`${VAR}` 缺失；socket 路径过长；两个 socket 同路径；`transport = "http"` |
| 构造 | `build` 不打开 socket、不起线程、不 spawn 进程；构造后 `Hub.state = "building"`；九个部件引用齐全；回调已接但未触发 |
| 启动顺序 | 审计 → 账本 → 注册表 → 进程管理 → ACP → 调度器 → MCP → socket → 事件入口 → 看板；每步失败都能回滚到上一步；`mcp.sock` 最后 listen |
| 启动回滚 | 在第 2/3/4/5/6/7/8/9/10/11 步注入失败；无残留 socket、无线程、无子进程；审计 `flush` 被调用；退出 2；`StartupReport` 不返回 |
| socket | 目录 `0700`、文件 `0600`；残留死 socket 被清理；活 socket 报 `conflict`；普通文件不被删除；两个 hub 同路径第二个退出 2；关闭后文件消失 |
| hello | lead 身份匹配、`spawn = false`；第二条 lead 连接 `denied`；worker 未注册返回 `unavailable` + `50 ms`；2 秒后 `retryable = false`；worker 在册但 role 不对 `denied`；重复 hello `protocol`；`protocol ≠ 1` `protocol`；uid 不符 `denied` |
| shim 转发 | hello 前 stdin 已有一帧；stdin EOF 半关；socket EOF 退出 3；行超 1 MiB 退出 6；stdout 只有 MCP 帧；stderr 不含 env 值；connect 重试与 hello 重试的预算 |
| 外部 lead | shim 在 hub 启动前先起，2 秒内连上；lead 不进 `agent.list`；`task.assign` 只能点 worker；`task.wait` / `task.progress` 能取到结果；P0 无推送、`notify_lead` 只写收件箱 |
| CLI 退出码 | `run` 配置错 2；`mcp` 连不上 3、被拒 4、等 hello 超时 5、内部 6；`event` 六种退出码各一次；`audit` 损坏行 1；`audit verify` / `dashboard --desktop` 返回 2 |
| 关闭 | `stop` 幂等；第二次信号强制退出 6；进程组全部回收；审计 `flush` 已执行；看板最后一次写完整；socket 文件被删；无残留线程 |
| 日志 | 级别优先级；文件 `0600`；stderr 与文件都有；不含密钥、env 值、任务正文、MCP 载荷；shim stdout 无日志 |
| 审计 | `hub.start` / `hub.stop` / `hub.start_failed` / `mcp.connect` / `mcp.hello` / `mcp.denied` / `mcp.disconnect` 各命中；重试不刷 `mcp.denied`；`args` 不含 env 值与正文；审计失败不回滚 |
| 降级 | `mcp_port` / `token_env` 产生 warning 但不生效；P1 事件定时器由事件入口拒绝；审计 `payload = "full"` / 非空 `spill_path` 被拒绝；非 Linux 无 `SO_PEERCRED` 时 warning |

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 部件 / 主题 | 本文接口 | 说明 |
| --- | --- | --- |
| 角色与边界 | 1、5.10、6.1 | P0 的 lead 在 hub 外；worker 仍是 hub 拉起的子进程；hub 不替 lead 选人 |
| MCP 工具面 | 5.6、5.7、7.5、7.6 | 默认 stdio 经 shim 连本机 Unix socket；HTTP 是 P1；不新增 MCP 工具 |
| ACP 调用面 | 5.2、5.3 | `session/new.mcpServers` 用 `mcp --stdio` 与三项 env；`AgentChannel` 不变 |
| 看板 | 5.4、5.5、5.8 | P0 只提供浏览器页与 `--text`；`dashboard --desktop` 是 P1 |
| 状态、持久化与失败模式 | 5.5、5.6、9.4 | socket 残留、hub 重启后 shim 不重连、停止时回收进程组与刷审计 |
| 审计日志 | 10 | `hub` / `mcp` 两层的生命周期与传输记录；不替部件写业务审计 |

### 12.2 与 top_design.md 的对应

| top_design.md 章节 | 本文内容 | 说明 |
| --- | --- | --- |
| 5.4 AgentTemplate | 4.2、5.1、5.2 | 增 `role` / `spawn` / `capabilities`；`spawn = false` 的 lead 进完整目录但不出现在 `page.templates` |
| 5.5 AgentDescriptor | 5.2 | 增 `role`；worker 进注册表，lead 不登记 |
| 5.39 AgentChannel | 5.2、5.3 | 不变；MCP env 由 ACP 从 descriptor + `AcpConfig.mcp_socket` 生成 |
| 6.10 装配与 CLI | 3、7.1–7.4 | `build` / `start` / `stop` / `main` 的配置、顺序、回滚与退出码 |
| 第 7 节接口总表 | 2、12.3 | 补「lead/worker → stdio shim → MCP 工具面」传输行；CLI 维护 `maintain` 仍标 P1 |
| 第 8 节错误码 | 5.6、5.8 | 业务错误只用既有七码；hello 的 `protocol` 走 JSON-RPC `-32602`，不新增业务码 |
| 第 9 节数据量与配额 | 5.1、5.6 | 模板 `capabilities` 上限沿用注册表 16 个；连接上限 `max_processes + 1` |
| 第 12 节 low design | 13.2 | 补「shim 重连」「外部 lead 身份同 uid 信任」「state/ 口径」 |

### 12.3 函数覆盖表

| 函数 / 入口 | P0/P1 | 覆盖章节 | 说明 |
| --- | --- | --- | --- |
| `load_config` / `validate_config` | P0 | 5.1、5.2、7.1 | 唯一 lead、`spawn`、路径与 P0 拒绝项 |
| `build` | P0 | 5.3、7.1 | 构造九部件与接线，不启动 |
| `start` | P0 | 5.4、7.2、8.1 | 按序启动、绑 socket、首轮导出、回执 |
| `stop` | P0 | 5.5、7.3、8.4 | 反向关闭、回收进程组、刷审计 |
| `main` | P0 | 5.8、7.4、9.2 | 分发五个入口与 `version` |
| `McpSocketServer.start` | P0 | 5.6、7.5 | 目录、残留、bind、chmod、listen |
| `McpSocketServer.stop` | P0 | 5.6、7.5 | 关监听、断连接、unlink |
| `McpSocketServer.handle_hello` | P0 | 5.6、9.3 | lead / worker / 单连接 / 重试窗口 |
| `McpSocketServer.bind_connection` | P0 | 5.6、7.5 | 构造 `ToolContext`，交给工具面 |
| `ShimProxy.run` | P0 | 5.7、7.6 | connect、hello、双向转发、退出码 |
| `ShimProxy.hello` | P0 | 5.7、7.6 | 发 hello、按 `retry_after_ms` 重试 |
| `cli_run` | P0 | 5.8、9.2 | `run` 子命令 |
| `cli_mcp` | P0 | 5.7、5.8 | `mcp --stdio` 子命令 |
| `cli_event` / `cli_audit` / `cli_dashboard` | P0 | 5.8、9.2 | 三个短命入口；`audit verify` / `--desktop` 是 P1 |
| `setup_logging` | P0 | 5.9 | stderr + 文件 handler，级别优先级 |
| `emit_hub_audit` | P0 | 10 | `hub.*` / `mcp.*` 记录 |
| hub 托管 lead + ACP 推送 | P1 | 1.2、5.10 | 放开 `lead.spawn = true`，接用户入口与推送 |
| HTTP 传输 | P1 | 1.2、5.6 | `127.0.0.1:${mcp_port}` + `token_env` |
| shim 自动重连 | P1 | 1.2、5.7 | 断开后退避重连并重发 hello |
| `audit verify` / `dashboard --desktop` | P1 | 1.2、5.8 | P0 返回 2，不静默降级 |

### 12.4 与上游文档的差异

- **lead 的位置**：本文按 D1 把 P0 的 lead 放在 hub 外，`notify_lead` 只写收件箱；[acp_client.md](acp_client.md) 的 1.1 / 5.9 / 8.8 仍按「lead 会话推送」写，需按本轮 brief 改成 P0 inbox、P1 push。
- **MCP 传输**：本文按 D3 用 `mcp --stdio` + Unix socket；[mcp_tool_surface.md](mcp_tool_surface.md) 5.1 / 6.2 / 7.1 仍写「建会话时绑定身份」「stdio 一条连接」，需改为「连接时 `hub/hello` 绑定，`session_id` 可空」；[acp_client.md](acp_client.md) 5.3 的 `mcp_args` 说明「当前 CLI 只有 run / version」也要改。
- **状态目录**：统一用 `state/` 根（`state/run/`、`state/logs/`、`state/audit/`、`state/dashboard/`），与 [task_ledger.md](task_ledger.md)、[audit_log.md](audit_log.md)、[dashboard_export.md](dashboard_export.md)、`structure.md` 和 `.gitignore` 一致。
- **`protocol` 错误**：D3 的 hello 失败码 `protocol` 不在 top_design 第 8 节的业务错误码里；本文把它映射成 JSON-RPC `-32602` + `data.reason = "protocol"`，不新增业务错误码，需在 MCP 传输实现时统一。
- **`transport` 键**：D4 只列了 `mcp_port` / `token_env`，没有给 HTTP 的开关键；本文用 `[hub].transport`，P0 只接受 `"stdio"`，P1 接受 `"http"`。键名需 lead 确认。
- **审计退出码**：本文的全局表保留 `audit` 的 `1`（损坏行），其余入口用 0/2/3/4/5/6；D4 说「沿用事件入口」时没有提 1，需确认它是审计专属的「部分成功」。
- **字面环境值**：`AgentTemplate.env_keys` 只存键名；P0 只支持 `${VAR}`，配置里的字面值在 `build` 拒绝；P1 若要支持固定环境值，再给模板加字段。
- **`version` 子命令**：现有 CLI 有 `version`，本文保留为辅助入口；它不属于 D4 的五个主命令，也不进组件契约。

## 13. 未决问题

### 13.1 已决策

| 决策 | 理由 | 影响 |
| --- | --- | --- |
| P0 的 lead 是外部 Agent，hub 不拉起、不建 ACP 会话 | 用户在自己的编辑器/DSH 里跑 lead，hub 只当 MCP 服务端；避免新增用户入口与 ACP Agent 服务端 | lead 通过 shim 连入；`notify_lead` P0 只写收件箱；推送留 P1 |
| 配置恰好一个 lead，P0 `spawn = false`；worker 必须 `spawn = true` | lead 不进注册表、不参与 `agent.list`；worker 才是被调度与占用的对象 | `spawn = false` 的模板进 `by_name` 但不进 `page.templates`；P0 拒绝 `lead.spawn = true` |
| MCP 传输用 stdio shim + 本机 Unix socket，不开 TCP | P0 零端口；shim 让任意 MCP 客户端都能用同一条 stdio 配置接入 | `mcp.sock` 是单实例锁；HTTP 留 P1 |
| 身份在连接时由 `hub/hello` 绑定 | shim 在 `session/new` 之前就连上，拿不到 ACP 会话号；请求参数里的身份不可信 | `ToolContext.session_id = None`；审计用 `agent_id` + `trace_id` |
| lead 只允许一条连接，worker 每个 agent 只允许一条 | 一条连接一个 `ToolContext`，避免同一身份多路并发与权限歧义 | 第二条连接 `denied`；断开后可重连 |
| worker 未注册时 hello 可重试 2 秒，间隔 50 ms | 进程管理 `spawn` 阻塞到 register，但 shim 可能先起；短重试消除竞争 | 2 秒后仍失败，shim 退出 3；P1 才自动重连 |
| 本机同 uid + socket `0600` 是 P0 的身份边界，不引入令牌 | 单机、单用户，令牌会增加配置与轮换成本；能读 socket 的人本来就能投递 | P1 HTTP 才用 `token_env` |
| P0 CLI 只做 `run` / `mcp --stdio` / `event` / `audit` / `dashboard --text` | 正常闭环与可观测所需的最小入口；P1 入口明确失败 | `audit verify` / `dashboard --desktop` 返回 2 |
| socket 生命周期由装配层统一管：bind 前探测残留、关闭时 unlink | 与事件入口的 socket 口径一致；避免两个 hub 抢同一路径 | 活 socket 报 `conflict`，死 socket 清理，普通文件不删 |

### 13.2 仍未决

| 编号 | 问题 | 现状与影响 | 建议 |
| --- | --- | --- | --- |
| Q1 | worker 的 shim 断开但进程仍活着 | 装配层不标离线，进程管理不知道 shim 已死；worker 的工具调用失败，任务可能挂到轮次超时 | P0 由调度器轮次超时与取消收敛；P1 可让 MCP 断连触达进程管理或加心跳 |
| Q2 | 外部 lead 的同 uid 信任边界 | P0 没有令牌；同一 uid 的任意进程都能用 `role = "lead"` 连入并派活 | 单机单用户 P0 接受；P1 HTTP 用 `token_env`，或给 lead 增加进程级凭据 |
| Q3 | lead 的 `capabilities` 在 P0 没有消费方 | lead 不登记，`agent.list` 看不到它；`capabilities` 只作为配置声明保留 | P0 不消费；P1 托管 lead 时可用于用户入口展示或能力校验 |
| Q4 | shim 背压与超大帧 | P0 只做逐行转发，stdin 快于 socket 时靠内核缓冲与阻塞；单行上限 1 MiB，超限退出 6 | P1 再评估是否需要队列上限、慢消费者告警与半关语义 |
| Q5 | `.env` 的加载 | 装配层不读 `.env`；`${VAR}` 由启动 shell 导出，README 的 `cp .env.example .env` 目前没有代码自动加载 | P0 在 README / 启动脚本里写明导出方式；若要自动加载，另立一个小任务，不改本设计的接口 |
| Q6 | worker 的字面环境值 | `AgentTemplate.env_keys` 只存键名；P0 只支持 `${VAR}`，spawn=true 的 worker 出现字面值会在 `build` 拒绝；spawn=false 的 lead 的 env 不生效 | 需要字面值时给 `AgentTemplate` 加一个 P1 的固定环境字段，或统一用 `${VAR}`；P0 不改 |

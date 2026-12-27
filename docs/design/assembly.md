# design spec：装配与 CLI

> 组件级设计：把 [top_design.md](../top_design.md) 6.7 的 `build` / `start` / `stop` / `main` 细化到「配置怎么校验、hub 部件怎么构造与接线、按什么顺序启停、MCP Unix socket 与 stdio shim 怎么连、宿主提供的 lead session 与 worker profile 怎么传入、命令行怎么分发与退出」。装配层是进程内组合层，不是独立运行部件；各部件职责不变。
> 上游依据：结构与职责见 [structure.md](../structure.md)，类型与接口见 [top_design.md](../top_design.md)，工具契约见 [mcp.md](../mcp.md)，持久化结构见 [datatype.md](../datatype.md)，非本期边界见 [proposal.md](../proposal.md)。
> 本文只写装配、配置、CLI、日志、MCP 传输与宿主接入契约，不含 Python 实现，不新增、不删除 MCP 工具。

## 1. 职责与边界

装配层（assembly）是 hub 进程的**组合根与生命周期拥有者**，不是 hub 的第十个运行部件：它在进程内读配置、构造 hub 各部件、把回调与传输接好、按序启动和反向关闭，并提供命令行入口。MCP 接入由两半组成：hub 侧的 `McpSocketServer`（监听本机 Unix 域套接字、校验 `hub/hello`、把已绑定连接交给 MCP 工具面）与 shim 侧的 `ShimProxy`（`alpaca_agent_hub mcp --stdio`，把 stdin / stdout 与 socket 之间的 JSON-RPC 逐行转发）。CLI 是同一个可执行文件的命令分发层；`run` 是前台 hub 进程，`mcp --stdio` 是 Agent 接入桥。

负责：

- **配置**：读 hub 配置，校验 lead 身份（唯一可接受的 lead）、权限规则、runtime 宿主 ACP 入口与 hub 自身设置（状态目录、socket 路径、日志、关闭宽限等）；归一化成 `HubConfig` 与 `PermissionPolicy`。worker profile 由 runtime 宿主预定义，hub 只读取和传递；hub 配置不保存 worker 的 `command` / `args` / `cwd` / `env`，也不保存 worker 启动配置。校验失败在启动前直接报错退出，不带着半套配置运行。
- **构造与接线**：`build` 构造审计日志、任务账本、注册表、ACP 客户端、调度核心、MCP 工具面与 MCP 传输，把 MCP 的 `wake_task` 与 ACP 的 `on_round_finished` / `on_permission_timeout` / `track_question` / `on_session_closed` 接到对应部件；把宿主提供的 lead session ACP 入口、已有 lead session 的 `SessionHandle` 与 worker profile 目录交给 ACP 客户端。
- **生命周期**：`start` 按「审计 → 任务账本 → 注册表 → ACP 客户端 → 调度核心 → MCP 工具面」启动，`stop` 反向关闭；任一步失败按已启动的逆序回滚；未启动的部件不留线程、不留 socket 文件。
- **MCP 传输**：只在 `state/run/mcp.sock` 监听本机 Unix 域套接字（目录 `0700`、socket 文件 `0600`），不开 TCP 端口；处理 `hub/hello`、连接绑定与关闭时清理；shim 由 Agent 的 MCP 客户端按配置启动。
- **宿主接入**：runtime 宿主提供已有 lead session 的 ACP 入口与 `SessionHandle`，以及 worker profile 目录；装配时交给 ACP 客户端。hub 不启动 lead、不调用 `session/new` 创建 lead session、不接管用户界面；lead session 的 MCP 配置由它自己的宿主注入，使用同一个 `alpaca_agent_hub mcp --stdio` shim。
- **CLI**：`run` 与 `mcp --stdio` 两个入口的参数解析、stdout / stderr 纪律与退出码。`run` 启动前台 hub；`mcp --stdio` 只做 Agent 接入桥。本期不提供用户入口或额外查询命令。
- **日志与审计**：初始化 hub 应用日志，统一级别与格式；生命周期与 MCP 传输留审计记录；日志与审计不出现环境变量值、令牌、任务正文与 MCP 载荷正文；shim 的 stdout 只走协议帧。

不负责：

- **不实现业务**：不做任务状态机、不选人、不派活、不裁决权限、不生成触发正文；这些分别在调度核心、注册表、MCP 工具面、ACP 客户端。
- **不实现 MCP 工具**：`hub/hello` 是 shim 与 hub 的传输层方法，不是 MCP 工具；本期 11 个 `tools/call` 工具仍归 MCP 工具面，本文不新增、不删除任何 MCP 工具。
- **不启动 lead**：lead session 由 runtime 宿主提供，用户界面由宿主承载；hub 只校验它的身份、连接与触发注入。
- **不管理工作进程**：worker session 由调度核心在 dispatch 时通过 ACP 客户端按 worker profile 请求宿主创建或复用；hub 不启动、不停止、不回收 worker 进程，也不持有其运行环境参数。
- **不写业务状态**：不写用户任务、任务、结果与触发；审计由各生产者投递，装配层只写自己的 `hub.*` 生命周期记录与传输层的 `mcp.*` 记录。
- **不做自动恢复与可选形态**：不实现 shim 自动重连、ACP 断连会话收敛、重启后自动重派、可选传输与部署形态；这些在 [proposal.md](../proposal.md)。

### 1.1 本期范围

| 能力 / 机制 | 对应章节或接口 | 本期说明 |
| --- | --- | --- |
| 配置加载与校验 | 5.1、5.2、7.1 | 校验唯一可接受的 lead 身份、权限规则、runtime 宿主 ACP 入口与 hub 路径；拒绝 worker 启动参数或启动配置；错误在 `build` 阶段返回 `ConfigError`，`run` 退出 2。 |
| `build`：构造部件 | 5.3、7.1 | 只构造、不启动；把宿主绑定、权限规则、回调与网关接好；不打开 socket、不起线程。 |
| `start` / `stop` / 回滚 | 5.4、5.5、7.2、7.3 | 按固定顺序启动、反向关闭；任一步失败回滚已启动部件、删除本进程创建的 socket、刷审计；`stop` 幂等。 |
| hub 组合根 | 4.7 | 持有配置、各部件与 MCP 传输的引用、宿主绑定、关闭失败摘要与生命周期状态；不持有业务状态。 |
| 宿主接入 | 5.10、7.1 | 宿主提供已有 lead session 的 ACP 入口与 `SessionHandle` 以及 worker profile 目录；装配时交给 ACP 客户端；hub 不创建 lead session。 |
| `McpSocketServer` | 5.6、7.5 | 在 `state/run/mcp.sock` 监听；目录 `0700`、socket `0600`；处理残留 socket、单实例冲突、关闭与 `unlink`。 |
| `hub/hello` 身份校验 | 5.6、6.1、8.5、8.6 | lead 必须匹配配置中的 lead 身份，不登记；worker 必须在注册表中，role 为 worker；同一身份多连接与连接上限不在本期接口中定义。 |
| worker shim 注入 | 5.10、8.5 | 宿主在 `session/new(profile, mcpServers=hub shim)` 时注入 shim；身份从注入配置传入，不进入业务参数。 |
| `ShimProxy` | 5.7、7.6 | 连 socket、发 `hub/hello`、按 `retry_after_ms` 重试；hello 成功后逐行转发 MCP JSON-RPC；stdout 只输出协议帧，stderr 只写诊断。 |
| 外部 lead 接入 | 5.6、5.10、8.6 | lead session 由宿主承载，使用自己的 MCP 配置经同一个 shim 连入；`agent_id` 等于配置 lead 身份、`role = "lead"`；lead 不登记、不进 `agent.list` 候选。 |
| CLI `run` | 5.8、7.4 | 前台 hub 进程；读配置、`build`、`start`、等信号、`stop`；启动或配置失败退出 2，正常关闭退出 0。 |
| CLI `mcp --stdio` | 5.7、5.8 | 只做 shim；stdout 只走 MCP 帧；连不上 / hello 等待失败按 5.8 退出码返回。 |
| 退出码与 stdout / stderr 纪律 | 5.8、7.4 | 0 成功、2 本地参数或配置错、3 hub 不可达、4 hub 拒绝、5 超时、6 内部错；stdout 只放协议或数据，诊断进 stderr。 |
| hub 应用日志 | 5.9 | 默认 stderr 加 `state_dir/logs/hub.log`（`0600`）；级别取 CLI 参数 > 环境变量 > 配置 > `info`；不记密钥、任务正文与 MCP 载荷正文。 |
| 配置与生命周期审计 | 10 | `hub.start` / `hub.stop` / `hub.start_failed` / `hub.socket_conflict` 与传输层 `mcp.connect` / `mcp.hello` / `mcp.denied` / `mcp.disconnect`；审计失败不回滚已完成的启动。 |
| 回调接线 | 5.3、8.5 | 把 `wake_task`、`on_round_finished`、`on_permission_timeout`、`track_question`、`on_session_closed` 接到对应部件；`wake_task` 不是 MCP 工具。 |
| worker session 创建与复用 | 5.10、8.5 | 调度核心 dispatch 时经 ACP 客户端按 profile 请求宿主创建或复用；hub 不启动或回收 worker 进程。 |

### 1.2 非本期 / 提案

| 能力 | 归类与边界 |
| --- | --- |
| 外部事件输入与事件入口 | 见 [proposal.md](../proposal.md)。本期没有事件 socket、事件命令行或事件工具。 |
| 任务进度与进度查询 | 见 [proposal.md](../proposal.md)。本期 `session/update` 按协议接收，但不落进度、不提供查询。 |
| 专用查看器与导出 | 见 [proposal.md](../proposal.md)。本期当前 worker 状态直接读 `state/hub.db` 的 `agents` 表。 |
| 运维管理 | 备份、恢复、schema 迁移、保留期清理、审计轮转与查询等见 [proposal.md](../proposal.md)；本期只保证当前文件可读。 |
| 容灾与自动恢复 | shim 自动重连、ACP 断连后的会话收敛、hub 重启后自动重派与补投见 [proposal.md](../proposal.md)。 |
| 可选传输与部署形态 | MCP 的其他传输形态、令牌鉴权与额外部署配置见 [proposal.md](../proposal.md)；本期只开本机 Unix socket。 |
| 独立 ACP 子进程 worker 模式 | hub 侧保存 worker 启动配置、管理进程生命周期与隔离的方式见 [proposal.md](../proposal.md)；本期 worker 是宿主中的 session。 |
| hub 托管 lead 与用户入口 | 不在本期边界内，也不是可恢复提案：lead session 始终由 runtime 宿主提供，hub 不托管、不提供用户入口（见 [structure.md](../structure.md) 角色与边界）；可选传输与部署形态见 [proposal.md](../proposal.md)。 |
| worker 之间的通信 | 整体移出本项目，由后续信息模块处理；本期没有相关工具、表或连接。 |

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向与时机 | 说明 |
| --- | --- | --- | --- |
| 用户 / 运维脚本 | `alpaca_agent_hub run` | 进程启动 | 前台启动 hub；信号触发关闭。 |
| Agent 宿主（lead / worker 的 MCP 客户端） | `alpaca_agent_hub mcp --stdio` | 进程启动 | 由宿主按 MCP 配置拉起 shim，不是人直接调用。 |
| CLI `run` | `build` / `start` / `stop` | 同一进程内 | `build` 同步；`start` / `stop` 在事件循环上异步执行。 |
| CLI `mcp --stdio` | `ShimProxy` | 同一进程内 | shim 不 import hub 部件，只依赖 `ShimConfig` 与标准库。 |
| 用户 / 运维 / 宿主 | hub 配置 | 文件读取 | 给出 lead 身份、权限规则、runtime 宿主 ACP 入口与 hub 自身设置；不给出 worker 启动参数。 |
| 装配层 → 审计日志 | 构造、打开、`emit`、`flush`、关闭 | 初始化 / 运行期 / 关闭 | 先打开、最后关；装配层写自己的生命周期记录。 |
| 装配层 → 任务账本 | 构造、打开、关闭；注入 `state/hub.db` | 初始化 / 关闭 | 传绝对路径；不写业务行。 |
| 装配层 → 注册表 | 构造、打开、启动复位、关闭；注入共享数据库 | 初始化 / 关闭 | 注册表与账本共用 `state/hub.db`，按 [datatype.md](../datatype.md) 的同一套打开、校验流程处理；本期不做 schema 迁移。 |
| 装配层 → ACP 客户端 | 注入宿主绑定、权限规则与调度回调 | 初始化 | 宿主绑定含多会话 ACP 入口、已有 lead session 的 `SessionHandle` 与 worker profile 目录。 |
| 装配层 → 调度核心 | 注入注册表 / 账本 / ACP 客户端 / `wake_task` | 初始化 | 调度核心不 import 装配层。 |
| 装配层 → MCP 工具面 | 注入注册表 / 账本 / 调度核心 / ACP 客户端与传输配置 | 初始化 | 不新增工具；只增加连接来源。 |
| 装配层 → MCP 传输 | 构造 `McpSocketServer`、注入 lead 身份与 worker 查询、按 MCP 工具面步骤启停 | 初始化 / 运行期 | 传输层不解析 `tools/call`。 |
| `McpSocketServer` → MCP 工具面 | 交付已绑定身份的连接 / 断开通知 | 运行期 | 工具面不 import socket server。 |
| `ShimProxy` → `McpSocketServer` | `connect`、`hub/hello`、逐行转发 | 运行期 | 只走 `state/run/mcp.sock`；不读配置、不查注册表。 |
| 调度核心 → ACP 客户端 | `worker_profiles` / `new_worker_session` / `prompt` / `cancel` / `close` / `notify_lead` | 运行期 | 异步；提交即返回或按接口返回。 |
| 调度核心 → MCP 工具面 | `wake_task(TaskId, TaskView)` | 运行期回调 | 唤醒 `task.wait`；不是 MCP 工具。 |
| ACP 客户端 → 调度核心 | `on_round_finished` / `on_session_closed` / `on_permission_timeout` / `track_question` | 运行期回调 | 由装配层注入对应方法。 |
| MCP 工具面 → 注册表 / 任务账本 / 调度核心 / ACP 客户端 | `agent.list` / 任务与用户任务接口 / `submit` / `cancel` / `release_agent` / `pending` / `resolve` | 运行期 | 按 [top_design.md](../top_design.md) 7 的接口总表。 |
| ACP 客户端 → runtime 宿主 | `session/new(profile)` / `session/prompt` / `session/cancel` / `session/close` | 运行期 | 工作会话由宿主创建；lead session 由宿主提供，不调用 `session/new` 创建。 |
| 宿主 → ACP 客户端 | 已有 lead session 的 ACP 入口与 `SessionHandle`、worker profile 目录 | 装配 / 启动 | 装配时注入绑定，启动时连接入口并读取 profile 目录。 |
| 全部部件 → 审计日志 | `emit(AuditRecord)` | 运行期 | 入队即返回；装配层不替它们写业务审计。 |

装配层只依赖各部件公开的构造入口、生命周期方法、`top_design.md` 定义的接口和自己注入的窄回调；业务部件不反向 import 装配层，避免形成调用环。装配层自身不实现业务，也不直接写任务表、用户任务表或触发队列。唯一的例外是 `mcp --stdio` 的 `ShimProxy`：它不 import 任何 hub 部件，只依赖 `ShimConfig` 与标准库，保证 shim 可以在 Agent 的独立进程里最小启动。

## 3. 设计结构

图中的箭头表示数据流，标注的是流过去的数据；返回数据沿原边反向流动，只画一次。分区按接口边界划分：装配与 CLI 区负责配置、构造、启停；MCP 传输与身份区负责 socket、hello 与连接绑定；运行部件区是 hub 的六个部件；宿主与外部区是用户、runtime 宿主、已有 lead session 与 worker session。配置、SQLite、审计文件、socket 文件、日志等公共资源画在分区之外。`Hub` 是组合根，只持有引用与生命周期状态，不画业务方法；shim 是 hub 外的独立进程，由宿主按其 MCP 配置拉起。

```mermaid
flowchart TB
    CFG["hub 配置（lead 身份 / 权限规则 / 宿主入口 / 路径）"]
    DB["SQLite state/hub.db"]
    AF["审计文件 state/audit/"]
    SOCK["state/run/mcp.sock"]
    LOG["state/logs/hub.log"]
    STATE["state/ 状态根目录"]

    subgraph Z_CLI["装配与 CLI 区"]
        CLI["main(argv)<br/>run / mcp --stdio"]
        BUILD["build<br/>构造部件与接线"]
        START["start<br/>按序启动与回滚"]
        STOP["stop<br/>反向关闭"]
        HUB["Hub<br/>部件引用 / 生命周期状态"]
    end

    subgraph Z_XPORT["MCP 传输与身份区"]
        SHIM["ShimProxy<br/>mcp --stdio 逐行转发"]
        SRV["McpSocketServer<br/>bind / accept / stop"]
        HELLO["handle_hello<br/>身份与角色校验"]
        BIND["bind_connection<br/>交付已绑定连接"]
    end

    subgraph Z_PARTS["运行部件区"]
        AUD["审计日志"]
        LED["任务账本"]
        REG["注册表"]
        ACP["ACP 客户端"]
        SCH["调度核心"]
        MCP["MCP 工具面"]
    end

    subgraph Z_HOST["宿主与外部"]
        U["用户"]
        HOST["runtime 宿主<br/>多会话 ACP 入口<br/>worker profile 目录"]
        LEAD["lead session（宿主已有）"]
        W["worker session"]
    end

    CLI -->|"config_path"| BUILD
    CLI -->|"run：start"| START
    CLI -->|"run：stop"| STOP
    CLI -->|"mcp --stdio"| SHIM
    CLI -->|"应用日志"| LOG
    CFG -->|"读取与校验"| BUILD
    CFG -->|"lead 身份"| HELLO
    BUILD -->|"HubConfig"| HUB
    START -->|"置 running"| HUB
    STOP -->|"置 stopped"| HUB
    BUILD -->|"构造"| AUD
    BUILD -->|"构造"| LED
    BUILD -->|"构造"| REG
    BUILD -->|"构造"| ACP
    BUILD -->|"构造"| SCH
    BUILD -->|"构造"| MCP
    START -->|"打开 / 启动"| AUD
    START -->|"打开"| LED
    START -->|"打开与启动复位"| REG
    START -->|"连接宿主并读 profile"| ACP
    START -->|"启动"| SCH
    START -->|"启动工具面与传输"| MCP
    START -->|"hub.start 审计"| AUD
    STOP -->|"关闭"| MCP
    STOP -->|"关闭"| SCH
    STOP -->|"关闭"| ACP
    STOP -->|"关闭"| REG
    STOP -->|"关闭"| LED
    STOP -->|"flush 与关闭"| AUD
    STOP -->|"hub.stop 审计"| AUD
    HOST -->|"承载"| LEAD
    HOST -->|"创建 / 承载"| W
    LEAD -->|"对话"| U
    U -->|"需求"| LEAD
    LEAD -->|"MCP 配置"| SHIM
    W -->|"MCP 配置"| SHIM
    ACP <-->|"session/new(profile) / session/prompt / session/cancel / session/close"| HOST
    HOST -->|"worker profile 目录（只读）"| ACP
    SHIM -->|"hub/hello 与 MCP 帧"| SRV
    SRV -->|"监听文件"| SOCK
    SRV -->|"解析 hello"| HELLO
    SRV -->|"已绑定连接 / 断开通知"| MCP
    HELLO -->|"查 worker"| REG
    HELLO -->|"写绑定"| BIND
    BIND -->|"已绑定身份"| MCP
    MCP -->|"agent.list 等"| REG
    MCP -->|"用户任务与任务"| LED
    MCP -->|"submit / cancel / release_agent"| SCH
    MCP -->|"pending / resolve / worker_profiles"| ACP
    SCH -->|"wake_task(TaskId, TaskView)"| MCP
    SCH -->|"占用 / 释放"| REG
    SCH -->|"transition / result / triggers"| LED
    SCH -->|"new_worker_session / prompt / notify_lead"| ACP
    ACP -->|"on_round_finished / on_permission_timeout / track_question / on_session_closed"| SCH
    ACP -->|"emit(AuditRecord)"| AUD
    MCP -->|"emit(AuditRecord)"| AUD
    SCH -->|"emit(AuditRecord)"| AUD
    REG -->|"emit(AuditRecord)"| AUD
    LED -->|"emit(AuditRecord)"| AUD
    DB -->|"位于"| STATE
    AF -->|"位于"| STATE
    SOCK -->|"位于"| STATE
    LOG -->|"位于"| STATE
    LED -->|"任务与用户任务"| DB
    REG -->|"agents"| DB
    AUD -->|"追加写入"| AF
```

函数清单：

| 函数 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `load_config(path)` | 读配置文件、应用默认值、归一化 | 配置文件路径 | `HubConfig` 或 `ConfigError` |
| `validate_config(raw)` | 校验 lead 身份、权限规则、宿主入口与路径，拒绝 worker 启动参数 | 原始 TOML 字典 | `HubConfig` 或 `ConfigError` |
| `resolve_host_binding(config)` | 读取宿主提供的 ACP 入口、已有 lead session 句柄与 worker profile 目录 | `HubConfig` | `RuntimeHostBinding` 或 `ConfigError` |
| `build(config_path)` | 校验配置、构造部件与传输、接线，不启动 | 配置路径 | `Hub` |
| `start(hub)` | 按序启动、连接宿主、启动 MCP 监听 | `Hub` | `None` 或 `StartupError` |
| `stop(hub)` | 反向关闭、清理 socket、刷审计 | `Hub` | `None` |
| `main(argv)` | 解析命令行并分发 | 参数列表 | 退出码 |
| `McpSocketServer.start()` | 建目录、处理残留、bind / chmod / listen | 无 | `None` 或 `StartupError` |
| `McpSocketServer.stop()` | 关监听、断连接、`unlink` | 无 | `None` |
| `McpSocketServer.handle_hello(record, hello)` | 校验 lead / worker 身份、角色与重试窗口 | 连接记录、`McpHello` | `HelloReply` |
| `McpSocketServer.bind_connection(record)` | 构造绑定身份并交给 MCP 工具面 | 已校验连接记录 | `None` |
| `ShimProxy.run()` | connect、hello、双向转发 | `ShimConfig` | 退出码 |
| `ShimProxy.connect()` | 连 `mcp.sock`，含连接重试 | `ShimConfig` | socket |
| `ShimProxy.hello(sock)` | 发 `hub/hello`、按 `retry_after_ms` 重试 | socket、`ShimConfig` | `HelloReply` |
| `ShimProxy.pump_stdin(sock)` | stdin 行 → socket | socket | `None` |
| `ShimProxy.pump_socket(sock)` | socket 行 → stdout | socket | `None` |
| `setup_logging(config)` | 装配 stderr 与文件 handler | `HubConfig` | `None` |

## 4. 运行时的数据结构

### 4.1 HubConfig

装配层的配置快照；由 `load_config` / `validate_config` 生成，运行期只读。字段名与文件键名是 low design 约定，最终以确认后的配置 schema 为准（见 13.2）。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `config_path` | `str` | 配置来源，日志与报错用 | 无 |
| `state_dir` | `str` | 状态根目录，相对 hub 工作目录解析成绝对路径 | `"state"` |
| `hub_db_path` | `str` | SQLite 路径，由 `state_dir` 派生 | `"state/hub.db"` |
| `audit_dir` | `str` | 审计文件目录，由 `state_dir` 派生 | `"state/audit"` |
| `mcp_socket` | `str` | MCP Unix socket 路径；默认位于状态目录的 `run/` 下 | `"state/run/mcp.sock"` |
| `log_dir` | `str` | hub 日志目录 | `"state/logs"` |
| `log_level` | `str` | hub 应用日志级别 | `"info"` |
| `shutdown_grace_s` | `int` | 关闭时等待各部件收尾的总宽限 | `10` |
| `start_timeout_s` | `int` | 连接宿主与被读取 profile 目录的等待上限 | `30` |
| `lead_identity` | `str` | 唯一可接受的 lead 身份，来自配置 `lead.agent_id` | 无 |
| `runtime_host` | `RuntimeHostConfig` | runtime 宿主 ACP 入口的配置 | 无 |
| `permissions` | `PermissionPolicy` | 权限规则，交给 ACP 客户端 | 无 |
| `question_timeout_s` | `int` | 权限 / elicitation 待决策的默认超时秒数 | `180` |

### 4.2 RuntimeHostConfig

hub 配置中描述 runtime 宿主入口的部分；不包含任何 worker 启动参数。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `acp_entry` | `str` | 宿主多会话 ACP 入口的定位；具体形态由宿主适配器决定，属于 low design | 无 |

### 4.3 RuntimeHostBinding

装配时由宿主适配器解析出的运行时绑定；实际建立 ACP 连接与读取 profile 目录在 `start` 的 ACP 客户端步骤进行。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `acp_entry` | `str` | 宿主多会话 ACP 入口定位 | 无 |
| `lead_session` | `SessionHandle` | 宿主提供的已有 lead session 句柄；其 `agent_id` 必须等于 `HubConfig.lead_identity` | 无 |
| `worker_profile_dir` | `str` | 宿主提供的只读 worker profile 目录或等价读取入口 | 无 |

### 4.4 PermissionPolicy

从 hub 配置归一化出的权限规则；由装配层注入 ACP 客户端，装配层自己不裁决。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `allow` | `tuple[str, ...]` | 规则放行的类别或模式 | `()` |
| `deny` | `tuple[str, ...]` | 硬性拒绝的类别或模式；配置只能加严，不能放宽 | `()` |
| `lead_autonomous` | `tuple[str, ...]` | 可由 lead 自治答复的类别或模式 | `()` |

### 4.5 McpHello

shim 连上 socket 后发送的第一条请求参数；不是 MCP 工具。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `str` | lead 为配置中的 lead 身份，worker 为注册表中的在册名字 | 无 |
| `role` | `str` | `lead` 或 `worker`；请求参数里的 `actor` / `role` 不参与身份判定 | 无 |
| `client` | `str` | 可选诊断名，如 `dsh/1.2`；不参与授权 | `""` |

### 4.6 ShimConfig

`mcp --stdio` 进程的启动配置；来自宿主注入的环境变量、命令行覆盖与默认值。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `socket_path` | `str` | 要连的 `mcp.sock`；命令行参数 > 环境变量 | 无 |
| `agent_id` | `str` | 身份；命令行参数 > 环境变量 | 无 |
| `role` | `str` | `lead` / `worker`；命令行参数 > 环境变量 | 无 |
| `client` | `str` | 诊断名，默认 `alpaca_agent_hub/<version>` | 版本串 |
| `connect_timeout_s` | `float` | 一次 `connect` 的超时 | `1.0` |
| `hello_retry_max_s` | `float` | connect 与 hello 重试的总预算 | `2.0` |
| `hello_retry_ms` | `int` | 首次重试间隔；hub 返回的 `retry_after_ms` 优先 | `50` |
| `line_max_bytes` | `int` | 单行帧上限，超限退出 | `1048576` |

### 4.7 Hub

组合根；只持有引用与生命周期状态，不持有业务状态。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `config` | `HubConfig` | 配置快照 | 无 |
| `audit` | `AuditLog` | 审计日志部件 | 无 |
| `ledger` | `TaskLedger` | 任务账本部件 | 无 |
| `registry` | `Registry` | 注册表部件 | 无 |
| `acp_client` | `AcpClient` | ACP 客户端部件 | 无 |
| `scheduler` | `Scheduler` | 调度核心部件 | 无 |
| `mcp_tool_surface` | `McpToolSurface` | MCP 工具面部件 | 无 |
| `mcp_transport` | `McpSocketServer` | MCP 传输监听器 | 无 |
| `host_binding` | `RuntimeHostBinding` | 宿主提供的 lead session 入口与 worker profile 目录 | 无 |
| `state` | `str` | `building` / `running` / `stopping` / `stopped` / `failed` | `"building"` |
| `shutdown_reason` | `str \| None` | `operator` / `signal` / `startup_failed` | `None` |
| `shutdown_failures` | `tuple[str, ...]` | 关闭阶段的失败摘要，供 `run` 决定退出码 | `()` |

### 4.8 ConnectionRecord

`McpSocketServer` 内部的一条连接记录，不交给业务部件；业务部件只拿到绑定后的身份。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `conn_id` | `str` | 连接编号，日志与审计用 | 无 |
| `peer_uid` | `int \| None` | `SO_PEERCRED` 的 uid；非 Linux 为 `None` | `None` |
| `agent_id` | `str \| None` | hello 通过后的身份 | `None` |
| `role` | `str \| None` | hello 通过后的角色 | `None` |
| `state` | `str` | `connected` / `hello_pending` / `bound` / `closed` | `"connected"` |
| `hello_deadline` | `Timestamp` | 未注册 worker 的可重试截止时间 | 无 |
| `bound_at` | `Timestamp \| None` | hello 通过时间 | `None` |

### 4.9 HelloReply

`handle_hello` 的返回；成功时 shim 进入转发，失败时按 `retryable` 决定是否重试。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 是否绑定成功 | 无 |
| `agent_id` | `str \| None` | 成功时回显身份 | `None` |
| `role` | `str \| None` | 成功时回显角色 | `None` |
| `error` | `ErrorEnvelope \| None` | 失败时的 `denied` / `unavailable` | `None` |
| `retry_after_ms` | `int \| None` | 仅 `unavailable` 给，默认 `50` | `None` |
| `retryable` | `bool` | 是否允许 shim 重试 | `False` |

## 5. 存储 / 状态 / 协议契约

### 5.1 配置文件与校验

配置文件路径由 `run --config PATH` 传入；具体文件名与键名属于 low design，本文用下面的示意 schema，不把某个文件路径写成仓库既定事实。配置只描述 hub 自身与 runtime 宿主入口，不描述 worker 的启动方式。

```toml
[hub]
state_dir = "state"
mcp_socket = "state/run/mcp.sock"
log_level = "info"
shutdown_grace_s = 10
question_timeout_s = 180

[lead]
agent_id = "main"            # 唯一可接受的 lead 身份

[runtime_host]
acp_entry = "<宿主提供的多会话 ACP 入口定位>"

[permissions]
allow = []                   # 规则放行
deny = []                    # 硬性拒绝；只能加严
lead_autonomous = []         # 可由 lead 自治答复
```

校验规则：

| 检查项 | 规则 | 失败表现 |
| --- | --- | --- |
| 文件与 TOML | 文件可读、TOML 可解析、只接受 schema 允许的键 | `ConfigError`，退出 2 |
| lead 身份 | 恰好一个非空字符串 `lead.agent_id`；它匹配 `hub/hello` 的 lead 连接，lead 不登记 | `ConfigError`，退出 2 |
| worker 启动参数 | 不接受 `command` / `args` / `cwd` / `env`，不接受 worker 启动配置或 profile 模板段；worker profile 由宿主提供 | `ConfigError`，退出 2 |
| 宿主入口 | `runtime_host.acp_entry` 非空且能被宿主适配器解析；实际 ACP 连接在 `start` 建立 | `ConfigError`，退出 2 |
| 权限规则 | 规则项非空、去重排序；`deny` 覆盖 `allow`；超时为正整数 | `ConfigError`，退出 2 |
| 路径 | `state_dir` 可创建可写；`mcp_socket` 默认位于状态目录的 `run/` 下；Unix socket 路径不超过 100 B；`hub_db_path` 与 `audit_dir` 不同 | `ConfigError`，退出 2 |
| 传输 | 不接受额外的传输或部署类键；本期只有本机 Unix socket | `ConfigError`，退出 2 |
| 未知字段 | 未在 schema 中的键一律报错，不静默忽略，避免旧启动配置被误当成有效配置 | `ConfigError`，退出 2 |

配置校验在 `build` 阶段完成，早于任何目录创建、socket 打开与部件启动。配置错误不写审计，因为审计此时尚未打开；错误信息只写 stderr。

### 5.2 配置到组件的映射

| 配置来源 | 目标 | 映射 | 说明 |
| --- | --- | --- | --- |
| `state_dir` | 审计 / 账本 / 注册表 / 传输 / 日志的默认路径 | 先绝对化，再交给各部件 | 部件不再各自解析相对路径。 |
| `hub_db_path` | 任务账本与注册表 | 绝对路径 | 两者按 [datatype.md](../datatype.md) 共用同一 SQLite 文件与打开、校验流程；本期不做 schema 迁移。 |
| `audit_dir` | 审计日志 | 绝对路径 | 与 SQLite 分开落盘；JSON Lines 与哈希链由审计日志负责。 |
| `mcp_socket` | `McpSocketServer` 与 ACP 客户端的 shim 配置 | 绝对路径 | worker 的 `session/new.mcpServers` 与 lead 的宿主 MCP 配置使用同一路径。 |
| `lead_identity` | `McpSocketServer.handle_hello` 与 `HubConfig` | 原样字符串 | 只用于 lead 连接校验；lead 不登记、不出现在 `agent.list`。 |
| `permissions` | ACP 客户端 | `PermissionPolicy` | 规则判定与四档处理由 ACP 客户端执行。 |
| `start_timeout_s` | ACP 客户端 | 映射 `AcpConfig.session_open_timeout_s`（默认 30） | 连接宿主、`initialize` 与建会话的等待上限。 |
| `question_timeout_s` | ACP 客户端 | 映射 `PermissionConfig.timeout_s`（默认 180） | 超时经 `on_permission_timeout` 回调调度核心。 |
| `runtime_host.acp_entry` | 宿主适配器 → `RuntimeHostBinding` | 解析为 `acp_entry` | worker profile 目录与 lead `SessionHandle` 由宿主侧一起提供，不另写进 hub 配置。 |
| `log_level` / `log_dir` | 应用日志 | CLI 参数 > 环境变量 > 配置 > `info` | 见 5.9。 |
| `shutdown_grace_s` | `stop` 的总宽限 | 传给各部件关闭等待 | 不是单个会话的超时。 |
| worker profile | runtime 宿主 | 只读目录，由 ACP 客户端读取 | 不映射为 hub 配置、不落 SQLite、不在 hub 内执行 profile 的工具与权限语义。 |
| worker 运行环境 | runtime 宿主 | 宿主决定 | hub 不传 `command` / `args` / `cwd` / `env`，也不保存 worker 启用配置。 |

调度核心 `SchedulerConfig.prompt_timeout_s` 与 ACP 客户端 `AcpConfig.prompt_submit_timeout_s` 默认同为 10 秒，分别限制调度核心等待 prompt 提交与 ACP 写帧；装配层对二者做同值校验，不新增配置项。

### 5.3 构造与接线

`build` 只做构造与接线，不启动线程、不打开 socket、不连接宿主。接线清单：

| 回调 / 接口 | 装配层如何接 | 提供方 | 消费方 | 时机与说明 |
| --- | --- | --- | --- | --- |
| `wake_task(task_id, view)` | 注入调度核心依赖 | MCP 工具面 | 调度核心 | 调度核心在任务终态、取消或状态变化后调用；唤醒 `task.wait`；不是 MCP 工具。 |
| `on_round_finished(task_id, outcome)` | 注入 ACP 客户端回调 | 调度核心 | ACP 客户端 | worker 轮次结束时调用；轮次结束不等于任务完成，调度核心按任务状态处理。 |
| `track_question(ask, task_id, agent_id, session_id, trace_id)` | 注入 ACP 客户端回调 | 调度核心 | ACP 客户端 | 权限或 elicitation 升级为待决策时调用；调度核心写 `awaiting_decision` 触发。 |
| `on_permission_timeout(question_id)` | 注入 ACP 客户端回调 | 调度核心 | ACP 客户端 | 待决策超时后由调度核心收敛，任务置 `blocked`。 |
| `on_session_closed(agent_id, session_id, reason)` | 注入 ACP 客户端回调 | 调度核心 | ACP 客户端 | 宿主报告 worker session 关闭或丢失时调用；调度核心置 offline，活动任务置 `failed` 并写触发。 |
| 权限规则 | 注入 ACP 客户端策略 | 装配层 | ACP 客户端 | ACP 客户端在 `session/request_permission` / elicitation 时按规则放行、拒绝或升级；装配层不裁决。 |
| 宿主绑定 | 注入 ACP 客户端 | 装配层 | ACP 客户端 | 含多会话 ACP 入口、已有 lead session 的 `SessionHandle` 与 worker profile 目录；`notify_lead` 只对已有 lead session 发 `session/prompt`。 |
| worker 查询 | 注入 `McpSocketServer` | 注册表 | MCP 传输 | `handle_hello` 用查询校验 worker 是否在册；lead 用配置中的 lead 身份校验。 |
| 连接交付与断开通知 | 注入 `McpSocketServer` | MCP 工具面 | MCP 传输 | 已绑定身份交给工具面；断开时工具面清理该身份的挂起等待，不把 worker 标 offline。 |
| 审计 logger | 注入全部部件 | 审计日志 | 全部部件 | 各部件自己写业务审计；装配层只写 `hub.*` 与传输层 `mcp.*`。 |

接线纪律：只有装配层 import 各部件；部件之间通过 [top_design.md](../top_design.md) 第 7 节的接口与本节注入的回调通信，不反向 import 装配层。`build` 不把宿主绑定解析成网络连接；连接宿主、读取 profile 目录在 `start` 的 ACP 客户端步骤进行。

### 5.4 启动顺序、回滚与就绪

`start` 的顺序与理由：

| 步骤 | 动作 | 理由 | 失败处理 |
| --- | --- | --- | --- |
| 1 | 打开审计日志：建目录、拿写者锁、做打开校验 | 审计是唯一不可丢的记录；打开失败后续都无意义 | 无已启动部件，直接抛 `StartupError`，退出 2 |
| 2 | 打开任务账本：打开 `state/hub.db`、校验 schema 版本、建表与索引、`quick_check` | 账本是状态权威；schema 不认或库损坏时拒绝启动 | 关闭审计，抛 `StartupError` |
| 3 | 打开注册表：使用同一共享数据库；先把旧行全部置 `offline`、清空 `current_task` 与 `session_id`、更新 `updated_at` | 只重置上次运行的 worker session 状态，不自动创建、不重新附加旧 session | 关闭账本与审计，抛 `StartupError` |
| 4 | 启动 ACP 客户端：连接 runtime 宿主多会话入口、读取 worker profile 目录、安装已有 lead session 的 `SessionHandle` | 后续调度核心与 MCP 工具面都要通过 ACP 客户端工作；hub 不创建 lead session | 关闭注册表、账本与审计，抛 `StartupError` |
| 5 | 启动调度核心：建空队列与定时器表，接入回调，不跑重启恢复 | 调度核心开放 `submit` 前必须已有账本、注册表与 ACP 客户端；重启后不自动重派 | 关闭 ACP 客户端、注册表、账本与审计，抛 `StartupError` |
| 6 | 启动 MCP 工具面（含传输）：工具面与 11 个工具就绪，随后启动 `McpSocketServer` 的监听（建 `state/run` 目录 `0700`、处理残留、bind、`chmod 0600`、listen） | MCP 最后开放输入；监听放在最后，保证第一帧进来时工具面已就绪 | 关闭调度核心、ACP 客户端、注册表、账本与审计；删除本进程创建的 socket；抛 `StartupError` |
| 7 | 写 `hub.start` 审计、置 `Hub.state = "running"`、记录启动信息 | 生命周期留痕；报告只含路径、顺序与耗时 | 生命周期审计投递失败只记应用日志，不回滚已就绪的 hub |

**回滚**：`start` 用局部 `started` 列表记录已成功步骤；任一步抛错时：

1. 置 `Hub.state = "failed"`，按 `started` 的逆序调用对应关闭方法，每一步都捕获异常继续回滚。
2. 只删除本进程创建的 `mcp.sock`；不删路径上原有的普通文件。
3. `audit.flush()` 尽力执行；审计此时可能已关闭，失败只记应用日志。
4. 抛 `StartupError`，携带 `component`、`cause`、`started` 与 `rollback_ok`，供 `main` 映射退出码。`StartupError` 只在进程内传递，不跨进程。

**就绪判据**：`start` 返回即 `Hub.state = "running"`，MCP Unix socket 已 `listen`，ACP 客户端已连接宿主并读完 worker profile 目录，工具面与 `wake_task` / ACP 回调已接好，调度核心允许 `submit`。此时通常还没有任务；worker session 由后续 `task.assign` 经调度核心 dispatch 触发创建或复用。hub 不启动、不回收 worker 进程，也不在启动时自动重建旧 session。

### 5.5 关闭顺序与幂等

`stop` 的顺序是启动的逆序，先断输入、再停生产者、最后停状态：

| 步骤 | 动作 | 理由 | 失败处理 |
| --- | --- | --- | --- |
| 1 | 置 `Hub.state = "stopping"`，记录 `shutdown_reason`，拒绝新任务、新连接与新等待者 | 让新调用快速返回 `unavailable`，让等待者退出 | 无 |
| 2 | 关闭 MCP 工具面与传输：关 listener、对连接发 EOF、断全部 shim、`unlink` 本进程创建的 `mcp.sock` | 先断 MCP 输入；工具面随后不再收到新调用 | 记录失败，继续 |
| 3 | 关闭调度核心：停定时器、清 `task.wait` 等待项、不再派发 | 调度核心是最后的生产者；此时没有新任务 | 记录失败，继续 |
| 4 | 关闭 ACP 客户端：对 hub 请求创建的 worker session 尽力发 `session/close`，释放宿主连接 | 关闭 worker session 不等于停止 runtime 进程；不关闭 lead session | 单会话失败只记日志，不阻塞后续 |
| 5 | 关闭注册表：释放引用，不写 `offline` | 注册表是当前运行期状态；下次启动时按 5.4 第 3 步统一复位 | 无 |
| 6 | 关闭任务账本：关闭 `state/hub.db` 连接 | 账面数据在关闭前已提交；不丢未落盘进度 | 记录失败，继续 |
| 7 | 写 `hub.stop`、`audit.flush()`、关闭审计 | 最后一个停，保证前面的收尾都有落点 | 失败写 stderr 并记入 `shutdown_failures` |
| 8 | 关闭日志 handler，置 `Hub.state = "stopped"` | 释放文件句柄 | 无 |

`stop` 幂等：`state` 已是 `stopping` / `stopped` 时直接返回；并发请求等待同一个关闭完成。`stop` 不因单个部件失败而中断；返回前把失败项聚合到 `Hub.shutdown_failures`，`run` 在有关键失败（审计 flush 失败、MCP socket 未清理或关键部件关闭抛未预期异常）时退出 6，否则退出 0。第二次信号跳过剩余宽限，仍尽力刷审计；不直接强杀进程。

### 5.6 MCP Unix socket 协议

**路径与权限**：`mcp_socket` 默认 `state_dir/run/mcp.sock`；父目录 `0700`，socket 文件 `0600`。路径长度不超过 100 B（Unix domain socket 的 108 B 上限留余量）。socket 文件同时是单实例锁：同一路径只允许一个 hub 监听。本期不开 TCP 端口，也不监听其他传输。

**残留处理**：`bind` 前若路径已存在：

- `stat` 不是 socket 文件 → 拒绝启动，报 `conflict`，不删除未知文件。
- 是 socket 文件 → 用 200 ms 超时尝试 `connect`：连得上说明另一个 hub 活着，报 `conflict`；连不上（`ECONNREFUSED` / `ENOENT`）说明是上次退出留下的残留，`unlink` 后重新 `bind`。
- `bind` 后立即 `chmod 0600` 再 `listen`；失败则 `unlink` 本进程创建的文件并拒绝启动。

**帧格式**：一行一个 JSON-RPC 2.0 对象，UTF-8，单行上限 1 MiB。hello 成功前，只接受 `hub/hello`；成功后，这一行就是 MCP 帧，由 MCP 工具面按 `initialize` / `tools/list` / `tools/call` / `notifications/cancelled` 处理。`hub/hello` 不是 MCP 工具，不出现在 `tools/list`，不改变本期 11 个工具的清单。

请求示例：

```json
{"jsonrpc":"2.0","id":1,"method":"hub/hello","params":{"agent_id":"worker-A","role":"worker","client":"dsh/1.2"}}
```

成功响应：

```json
{"jsonrpc":"2.0","id":1,"result":{"ok":true,"agent_id":"worker-A","role":"worker"}}
```

失败响应：

```json
{"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"agent not registered","data":{"code":"unavailable","retry_after_ms":50,"retryable":true}}}
```

**hello 校验**：

| 场景 | 判定 | 返回 | 连接处理 |
| --- | --- | --- | --- |
| lead 连接 | `agent_id` 等于配置中的唯一 lead 身份，且 `role = "lead"` | 成功绑定；lead 不登记 | 成功绑定；不进入注册表，不出现在 `agent.list` |
| worker 连接 | `agent_id` 在注册表中且 `role = "worker"` | 成功绑定 | 成功绑定；断开与关闭由 ACP 会话生命周期另行处理 |
| worker 尚未登记、在重试窗口内 | 注册表查不到该 `agent_id` | `unavailable`，`retry_after_ms = 50`，`retryable = true` | 保持连接可重试；shim 等待后重发 hello |
| worker 尚未登记、超出重试窗口 | 重试预算耗尽 | `unavailable`，`retryable = false` | shim 停止重试并按 5.8 退出 3 |
| 角色与身份不匹配 | `role` 不是 `lead` / `worker`，或 lead 身份不匹配 | `denied` | 关闭连接；worker 未登记按上面的重试行处理 |
| hello 结构错误、重复 hello、hello 前出现别的帧 | 缺少必填字段、类型不对、字段非法、次序不对 | JSON-RPC `-32602`（不新增业务错误码） | 关闭连接 |
| uid 不符 | Linux 上 `SO_PEERCRED` 与 hub 不是同一 uid | `denied` | 关闭连接；非 Linux 无 `SO_PEERCRED` 时退回文件权限并记一条「未校验对端 uid」警告 |
| 未 hello 超时 | 连接建立后 5 秒内没有 hello | 关闭连接 | 释放连接记录 |
| 同一身份多条连接 | 本期没有全局连接上限，也不在接口契约中限定单身份单连接 | 各自绑定；并发语义留给 low design | 见 13.2 Q6 |

**绑定后**：`bind_connection` 把已通过校验的 `(agent_id, role)` 移交 MCP 工具面；请求参数里的 `actor` / `agent_id` 一律忽略并记审计，`role` 只来自 hello。传输层不持有 ACP 会话号：worker 的 `session_id` 由 ACP 客户端与注册表维护，身份归因用 `agent_id` + `trace_id`。连接断开时，`McpSocketServer` 通知 MCP 工具面清理该身份的挂起 `task.wait` 与长轮询；装配层**不**把 MCP 断开当成 worker session 离线，离线由 ACP 的 `on_session_closed` 判定。

**关闭**：`McpSocketServer.stop()` 先关 listener，再对全部连接发 EOF 并关闭，最后 `unlink` 本进程创建的 socket 文件。已绑定连接在关闭期间的新 `tools/call` 返回 `unavailable`；不等待长轮询自然超时。hub 重启后 shim 不自动重连，旧 shim 的工具调用失败；重连属于非本期的容灾能力。

### 5.7 stdio shim 的转发与重试

`alpaca_agent_hub mcp --stdio` 只做四件事：读 `ShimConfig`、连 socket、发 `hub/hello`、双向逐行转发。它不读 hub 配置文件、不查注册表、不解释 `tools/call`，也不写审计。

启动流程：

1. `ShimConfig` 从命令行覆盖与环境变量解析；缺 `socket_path`、`agent_id` 或 `role` 退出 2。
2. `connect()` 连 `mcp.sock`，单次超时 1 秒；`ENOENT` / `ECONNREFUSED` 在 2 秒预算内按 50 ms 重试，便于「hub 刚启动、shim 先启动」的竞争。
3. 发 `hub/hello`；`unavailable` 按 `retry_after_ms` 重试，预算 2 秒；`denied` 不重试；结构错误不重试。
4. hello 成功后启动两个泵：stdin 行 → socket，socket 行 → stdout。stdin EOF 时半关 socket 写端，等 socket EOF 后退出 0；socket EOF / 断连时退出 3。
5. 任一行超过 1 MiB、JSON 帧不可转发、stdout 写失败时退出 6；stderr 记一行诊断，stdout 不写任何日志。

重试与退出：

| 场景 | hub 回复 / 现象 | shim 行为 | 退出码 |
| --- | --- | --- | --- |
| 未注册、在 2 秒窗口内 | `unavailable`，`retry_after_ms = 50` | 等待后重发 hello；同一连接，不重建 | 继续 |
| 未注册、超过 2 秒 | `unavailable`，`retryable = false` | 停止重试，stderr 说明身份未登记 | 3 |
| 身份 / 角色不匹配 | `denied` | 不重试，stderr 说明原因 | 4 |
| hello 结构或次序错误 | JSON-RPC `-32602` | 不重试，stderr 说明协议错误 | 6 |
| socket 不存在 / 拒绝 / 中途断开 | connect 或读失败 | 2 秒内重试 connect；仍失败则退出 | 3 |
| 等待 hello 响应超时 | 无响应 | 按总预算结束 | 5 |
| 内部异常、行超限、stdout 写失败 | — | 记 stderr | 6 |

**身份与输出纪律**：`agent_id` 与 `role` 从宿主注入的配置或命令行参数传入，shim 不把环境变量值打印到 stderr；hub 的审计只记 `agent_id` / `role` / `client`，不记环境变量值。shim 的 stdout 是 MCP 帧，任何日志、版本号、异常栈都不能写进去；否则 Agent 的 MCP 客户端会把日志当帧解析。

本期不自动重连：hub 重启或 socket 断开后，shim 退出，worker 的工具调用失败；后续恢复由宿主重新建立连接或由用户重新加载 MCP 配置。重连与退避属于 [proposal.md](../proposal.md) 的容灾能力。

### 5.8 CLI 子命令与退出码

| 子命令 | 参数 | 本期行为 |
| --- | --- | --- |
| `run` | `--config PATH`、`--log-level LEVEL` | 读配置、`build`、`start`、等信号、`stop`；前台运行；`--config` 缺省时的默认路径属于 low design。 |
| `mcp --stdio` | `--stdio`，可选 `--socket PATH` / `--agent-id ID` / `--role lead\|worker` / `--client NAME` 覆盖宿主注入配置 | 只做 shim；stdout 只走 MCP 帧。 |

本期接口契约只定义 `run` 与 `mcp --stdio`；不提供用户入口、事件入口、审计查询或额外查询命令。若实现保留了纯本地版本打印之类的辅助输出，它不属于 `top_design.md` 6.7 的接口契约，也不承担查询功能。

退出码：

| 退出码 | 含义 | 触发 |
| --- | --- | --- |
| `0` | 成功 | `run` 正常关闭；`mcp` stdin EOF；shim 正常结束 |
| `2` | 本地参数或配置错 | argparse 失败；`ConfigError`；`run` 启动失败；`StartupError` |
| `3` | hub 不可达 | socket 不存在、连接被拒、写失败、读回执前断开；shim 重试耗尽 |
| `4` | hub 拒绝 | `denied` / `conflict` / `not_found` / hub 侧 `invalid_argument` |
| `5` | 超时 | shim 等 hello 响应超时；CLI 等回执超时 |
| `6` | 内部错 | `internal`、回执不是合法 JSON、shim 行超限或 stdout 写失败、`run` 关闭关键失败 |

`run` 的配置 / 启动失败固定 2；运行期未预期异常退出 6；收到 `SIGINT` / `SIGTERM` 后正常关闭 0，第二次信号强制关闭失败时退出 6。shim 在 hello 成功前按 5.7 重试；hello 成功后只要任一泵失败就按 5.7 退出，不自动重连。所有异常只写 stderr，不把异常栈写到 stdout。

### 5.9 日志

| 日志 | 去向 | 内容 | 权限 |
| --- | --- | --- | --- |
| hub 应用日志 | stderr + `state_dir/logs/hub.log` | 启动 / 关闭顺序、部件就绪、socket 路径、连接事件、错误与回滚步骤 | 文件 `0600`，目录 `0700` |
| shim 诊断 | stderr | 连接目标、重试次数、hello 结果、退出原因；不打印环境变量值与 MCP 载荷 | 由宿主 / 用户捕获 |
| 审计 | `state_dir/audit/` | 见第 10 节；与应用日志分开 | 审计负责 |

级别优先级：`--log-level` > `AGENT_HUB_LOG_LEVEL` > `[hub].log_level` > `info`。格式沿用 `observability` 的 `%(asctime)s %(levelname)-7s %(name)s | %(message)s`。日志中禁止出现：环境变量值、令牌、任务目标 / 验收标准正文、MCP 请求 / 响应载荷正文、worker 自由文本。路径、`agent_id`、`role`、`conn_id`、`trace_id` 可以出现。本期只保证当前日志文件可读；轮转与保留见 [proposal.md](../proposal.md)。

`setup_logging` 在 `main` 读配置之前先装一个 stderr-only 的 handler，保证配置错误也有日志；配置读成功后再加文件 handler。shim 不调用 `setup_logging` 的文件分支，只写 stderr，避免和 Agent 自己的日志文件争用。

### 5.10 宿主接入与 worker session

**宿主绑定**：runtime 宿主提供已有 lead session 的 ACP 入口与 `SessionHandle`，以及 worker profile 目录；装配时把这些交给 ACP 客户端。hub 不启动 lead、不调用 `session/new` 创建 lead session、不关闭 lead session、不接管用户界面。lead session 的 MCP 配置由它自己的宿主注入，使用同一个 `alpaca_agent_hub mcp --stdio` shim；用户仍然只和 lead session 对话。

**worker profile**：runtime 宿主预定义并维护只读 profile 目录；`WorkerProfile` 只包含名称、能力、工具与权限范围。hub 通过 ACP 客户端读取、展示和传递 profile，不写 profile，也不在 hub 内执行其工具 / 权限语义。hub 配置不保存 `command` / `args` / `cwd` / `env` 或 worker 启动配置，worker profile 也不落 SQLite。

**worker session 创建与复用**：lead 点名在册 worker session 时直接复用；点名 worker profile 时，调度核心先查注册表中同 profile 的空闲 session，没有才调用 ACP 客户端 `new_worker_session(agent_id, profile, meta)`，由 ACP 客户端向宿主发 `session/new(profile, mcpServers=hub shim)`。宿主决定工作目录、环境、工具和权限，返回 `SessionHandle(session_id, agent_id, capabilities)`；调度核心随后在注册表登记并占用。hub 只传 profile 名、hub 分配的 `agent_id` 与 MCP 配置，不传也不持有 worker 的运行环境参数，不管理进程号。

**lead 触发注入**：worker 子任务终态或待决策由调度核心写 `lead_triggers`，再调用 ACP 客户端 `notify_lead(notice, meta)`；ACP 客户端只对宿主提供的已有 lead session 发 `session/prompt`，不调用 `session/new` / `session/close`。用户轮次与注入轮次的顺序由 runtime 宿主决定；`conflict` 或 `unavailable` 时触发留在队列，由调度核心重试，不在 MCP 工具返回中分发。`user_task.open` 只登记用户任务，不触发 lead。

**宿主不可用**：`start` 时若宿主 ACP 入口无法连接或 worker profile 目录不可读，按启动失败处理（退出 2）。运行期宿主入口不可用或忙时，ACP 调用返回 `unavailable` 或 `LeadDelivery.status = "unavailable"`；任务与触发留在队列，hub 不启动、不替换、不接管 runtime 宿主，也不自动重连。worker session 关闭或丢失由宿主经 ACP 报告，走 `on_session_closed`；hub 不自动重建 session。

## 6. 身份与权限

### 6.1 调用方与身份来源

| 调用方 | 身份来源 | 可做什么 | 不能做什么 |
| --- | --- | --- | --- |
| 本机用户 / 运维 | 操作系统 uid + 能连 `mcp.sock` | 运行 `run`；能连 socket 就能发起 MCP 连接 | 不能伪造 lead / worker 身份；不能改审计文件 |
| runtime 宿主 | 宿主提供的 ACP 入口、已有 lead `SessionHandle` 与 worker profile 目录 | 承载 lead session 与 worker session；创建 worker session；报告会话关闭 | 不由 hub 启动、停止或替换 |
| 外部 lead session | `hub/hello` 的 `agent_id` + `role = "lead"`，匹配配置中的唯一 lead 身份；socket `0600` + 同 uid | 调 lead 工具集、派活、查任务、等结果、回答待决策 | 不登记、不接任务、不能当 worker；不提供用户入口 |
| worker session | `hub/hello` 的 `agent_id` + `role = "worker"`，必须在注册表且在册；profile 的工具与权限由宿主执行 | 调 worker 工具集、交结果、查自己任务 | 不能派活、不能取消别人的任务、不能冒充 lead |
| shim 进程 | 启动它的 Agent 注入的配置；自身不认证 | 代表 Agent 建立一条连接 | 不解析业务、不写审计、不能改身份 |
| hub 内部部件 | 进程内函数调用；`RequestMeta.actor` 由已绑定身份带入 | 按各组件接口协作 | 不能绕过装配层接线；不能反向 import 装配层 |

**信任边界**：本期不引入令牌。**本机同 uid + socket 文件 `0600` 就是身份边界**；能读 socket 的人本来就能连入并调用工具。`SO_PEERCRED` 在 Linux 上校验 uid；非 Linux 没有该能力时退回文件权限，并在启动日志中记录一条「未校验对端 uid」，不静默假装已校验。`McpHello.client` 只是诊断信息，不参与授权；请求参数里的 `actor` / `agent_id` 一律忽略并记审计。MCP 工具面的权限矩阵仍由各工具自己的 `role` 判定；装配层只负责把正确的 `role` 绑定到连接上，不替工具面做权限决策。

**ACP 权限四档**：ACP 客户端在 worker 的 `session/request_permission` 与 elicitation 上按配置规则应答；worker profile 的工具与权限范围由 runtime 宿主执行。hub 的规则与四档处理：

| 档位 | 判定 | 结果 |
| --- | --- | --- |
| 规则放行 | 命中 `allow` 且未命中 `deny` | 直接允许；`decision_source = rule` |
| 硬性拒绝 | 命中 `deny` | 直接拒绝；配置只能加严，不能放宽；`decision_source = rule` |
| lead 自治 | 未命中放行 / 拒绝规则，且命中 `lead_autonomous` | 生成待决策并写 `awaiting_decision` 触发，经 ACP `session/prompt` 注入 lead；lead 能判就通过 `ask.answer` 回答，`source = lead`、`decision_source = lead` |
| 用户拍板 | 未命中上述规则或超出 lead 自治 | 生成待决策并触发 lead；lead 只转述结构化摘要与建议，用户拍板后 lead 用 `source = user` 回答、`decision_source = user` |
| 超时 | 待决策到期无人回答 | 按拒绝处理并 `session/cancel`，任务置 `blocked`；`decision_source = timeout`；经 `on_permission_timeout` 回调调度核心 |

elicitation 与权限走同一待决策通道，只是答案形态不同；`ask.pending` / `ask.answer` 负责读取和回答。装配层只负责把 `PermissionPolicy` 注入 ACP 客户端，不参与单次权限裁决。

### 6.2 线程与调用纪律

- **一个事件循环**：`build` 同步执行；`start` / `stop` 是异步方法，`run` 用 `asyncio.run` 驱动。装配层、MCP 传输、MCP 工具面、调度核心、ACP 客户端与账本 / 注册表调用都在同一事件循环上。
- **宿主适配器的线程**：runtime 宿主适配器如果使用自己的线程接收 ACP 消息，必须先把回调排到事件循环，再调用 ACP 客户端；ACP 客户端再同步调用调度核心的 `on_round_finished` / `on_session_closed` / `on_permission_timeout` / `track_question`。不允许在后台线程直接碰调度核心或在事件循环里做阻塞等待。
- **shim 是独立进程**：stdin / stdout 双向泵可用线程或 `selectors`，不规定实现；关键是 stdout 只写协议帧、stderr 只写诊断、不在 shim 里解析 MCP。
- **关闭时的状态与锁**：`Hub.state` 与关闭事件只由事件循环线程改；`stop` 的重复调用通过锁串行；信号 handler 只把事件置位，不在 handler 里做清理。第二次信号置强制标记，缩短后续宽限。
- **进程内调用顺序**：装配层按 5.4 / 5.5 的顺序调用构造、打开、启动与关闭；业务部件只持有装配层注入的窄接口或回调，不反向 import 装配层。`build` 不打开资源；`start` 只在对应步骤就绪后开放下一步；`stop` 先断输入再停生产者。
- **错误边界**：配置错误由 `build` 抛 `ConfigError`；启动错误由 `start` 抛 `StartupError`；`stop` 不抛业务异常，把失败记入 `Hub.shutdown_failures`。业务错误通过 `Ack` / `ErrorEnvelope` / JSON-RPC 返回，不跨进程传播内部异常。MCP 工具面握手前的协议错误走 JSON-RPC 错误码，不新增业务错误码。
- **审计背压**：`emit` 入队即返回；审计队列满会阻塞生产者，这是审计的既定策略。装配层接受这一点，不在启动 / 关闭路径上绕过它；关闭时最后一次 `emit` 可能等待，受 `shutdown_grace_s` 约束。

## 7. 接口规格

### 7.1 build

```python
def build(config_path: str) -> Hub
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `config_path` | `str` | hub 配置文件路径 | 无 |

- 返回：`Hub`，各部件与传输已构造、回调与宿主绑定已接好，但未启动、未打开资源。
- 错误：`ConfigError`（退出 2）；配置错误不打开审计、不建目录、不绑定 socket。构造期不抛 `unavailable` / `conflict`，因为这些是启动期错误。
- 幂等：不幂等；每次调用新建一个 `Hub`，不共享状态。
- 备注：不打开 socket、不起线程、不连接宿主、不写业务状态；可以安全地用于配置校验测试。

### 7.2 start

```python
async def start(hub: Hub) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `hub` | `Hub` | `build` 的返回值 | 无 |

- 返回：`None`；返回即 `hub.state = "running"`。启动顺序与回滚见 5.4。
- 错误：`StartupError(component, cause, started, rollback_ok)`；`state` 不是 `building` 时抛 `StartupError`（`conflict` 原因），不重复启动。
- 幂等：不幂等；任一步失败按已启动的逆序回滚，失败后 `hub.state = "failed"`。
- 备注：连接宿主、读取 worker profile 目录属于本方法；`mcp.sock` 只删本进程创建的文件；启动不触发 worker session 创建，也不重建旧 session。

### 7.3 stop

```python
async def stop(hub: Hub) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `hub` | `Hub` | 已启动或启动失败的 hub | 无 |

- 返回：`None`；`hub.state` 置 `stopped`。关闭顺序见 5.5。
- 错误：不抛业务错误；关键失败记录在 `hub.shutdown_failures`，`run` 据此退出 6。
- 幂等：是；`stopping` / `stopped` 时重复调用等待同一个关闭完成，不重复 `unlink`、不重复关闭。
- 备注：关闭 MCP 监听与 shim 连接；不关闭 lead session；对 worker session 只发 `session/close`，不停止 runtime 进程。第二次信号可提前结束宽限。

### 7.4 main

```python
def main(argv: list[str]) -> int
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `argv` | `list[str]` | 命令行参数列表，不含程序名 | 无 |

- 返回：退出码，见 5.8。
- 错误：argparse 失败映射为 2；`ConfigError` / `StartupError` → 2；socket 连接失败 → 3；`denied` / `conflict` / `not_found` → 4；`Timeout` → 5；其他未预期异常 → 6。所有异常只写 stderr，不把 traceback 写到 stdout。
- 幂等：短命命令天然幂等；`run` 不是幂等，同一 `mcp.sock` 第二个实例报 `conflict` 并退出 2。
- 备注：`main` 只做分发与顶层异常映射；实际逻辑在 `build` / `start` / `stop` 与 `ShimProxy`。本期只分发 `run` 与 `mcp --stdio`。

### 7.5 McpSocketServer

```python
class McpSocketServer:
    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    def handle_hello(self, record: ConnectionRecord, hello: McpHello) -> HelloReply: ...
    def bind_connection(self, record: ConnectionRecord) -> None: ...
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `path` | `str` | socket 绝对路径 | 无 |
| `lead_identity` | `str` | 配置中的唯一 lead 身份，用于 hello 校验 | 无 |
| `lookup_worker` | `Callable[[str], bool]` | 查注册表；返回是否是在册 worker | 无 |
| `on_connection` | `Callable[[ConnectionRecord], None]` | 把已绑定身份的连接交给 MCP 工具面 | 无 |
| `on_disconnect` | `Callable[[ConnectionRecord], None]` | 连接断开时通知 MCP 工具面清理挂起项 | 无 |
| `audit` | `AuditLog` | 写 `mcp.connect` / `mcp.hello` / `mcp.denied` / `mcp.disconnect` | 无 |
| `line_max_bytes` | `int` | 单行帧上限 | `1048576` |
| `hello_timeout_s` | `int` | 连接建立后等待 hello 的上限 | `5` |

- 返回：`start` / `stop` 返回 `None`；`handle_hello` 返回 `HelloReply`。
- 错误：`start` 在路径冲突、目录不可写、`bind` 失败时抛 `StartupError`；`handle_hello` 不抛业务异常，失败都在 `HelloReply.error` 或 JSON-RPC 错误中。
- 幂等：`start` 重复调用报告冲突；`stop` 重复调用无操作。
- 备注：只解析 hello 与帧边界，不解析 `tools/call`；不在 server 里做业务权限；连接断开只通知工具面，不碰注册表；不限制同一身份连接数（见 13.2 Q6）。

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
| `connect` | — | 连 socket，含连接重试 | 无 |
| `hello` | — | 发 `hub/hello`、按 `retry_after_ms` 重试 | 无 |
| `pump_stdin` | — | stdin 行 → socket | 无 |
| `pump_socket` | — | socket 行 → stdout | 无 |

- 返回：`run` 返回 0 / 2 / 3 / 4 / 5 / 6；`connect` 返回已连接 socket；`hello` 返回 `HelloReply`。
- 错误：连接失败、hello 被拒、行超限、stdout 写失败都在 `run` 里映射成退出码，不向调用方抛未捕获异常。
- 幂等：每次进程启动一条连接；不重连已建立的连接。
- 备注：不读配置文件、不写审计、不打印环境变量值；stdout 只写 MCP 帧。

## 8. 调用时序

画图与说明的规则：每张图先写「过程 / 调用方 / 输入 / 输出」，再给有序列表；列表编号与图中 `autonumber` 的编号一一对应，`Note` 不占编号。讨论失败分支的图在图中显式画出分支，并在步骤中写明。

### 8.1 build

过程：调用方给配置路径，装配层读配置并校验、解析宿主绑定、构造各部件与传输、接好回调，返回尚未启动的 `Hub`；调用方：`main` 或测试；输入：配置文件路径；输出：`Hub`（`state = building`）。

```mermaid
sequenceDiagram
    autonumber
    participant MAIN as 调用方
    participant ASM as 装配层
    participant CFG as 配置加载
    participant HOST as 宿主适配
    participant AUD as 审计日志
    participant LED as 任务账本
    participant REG as 注册表
    participant ACP as ACP 客户端
    participant SCH as 调度核心
    participant MCP as MCP 工具面
    participant HUB as Hub

    MAIN->>ASM: build(config_path)
    ASM->>CFG: load_config / validate_config
    CFG-->>ASM: HubConfig
    ASM->>HOST: resolve_host_binding(HubConfig)
    HOST-->>ASM: RuntimeHostBinding
    ASM->>AUD: 构造审计日志
    ASM->>LED: 构造任务账本
    ASM->>REG: 构造注册表
    ASM->>ACP: 构造 ACP 客户端
    ASM->>SCH: 构造调度核心
    ASM->>MCP: 构造 MCP 工具面与传输配置
    ASM->>HUB: 写入部件引用与 state=building
    ASM-->>MAIN: Hub
```

1. 调用方调用 `build(config_path)`；输入是配置路径，输出是装配入口。
2. 装配层调 `load_config` / `validate_config`；输入是路径，输出 `HubConfig` 或 `ConfigError`。
3. 配置校验唯一 lead 身份、权限规则、宿主入口与路径，返回 `HubConfig`；不合法在这里退出 2。
4. 装配层用 `HubConfig` 解析宿主绑定；输入是宿主入口与 lead 身份，输出宿主提供的 ACP 入口、lead `SessionHandle` 与 worker profile 目录。
5. 宿主适配返回 `RuntimeHostBinding`；此时不建立协议连接，也不读取 profile 内容。
6. 装配层构造审计日志；输入是状态目录，输出已构造但未打开的审计部件。
7. 装配层构造任务账本；输入是 `state/hub.db` 路径与审计，输出已构造但未打开账本。
8. 装配层构造注册表；输入是共享数据库路径与审计，输出已构造但未打开注册表。
9. 装配层构造 ACP 客户端；输入是宿主绑定、权限规则与审计，输出已接好回调的 ACP 客户端。
10. 装配层构造调度核心；输入是注册表、账本、ACP 客户端与 `wake_task`，输出调度核心；此时不派发。
11. 装配层构造 MCP 工具面与传输配置；输入是注册表、账本、调度核心、ACP 客户端、socket 路径与身份查询，输出已接好的 MCP 部件。
12. 装配层把部件引用写入 `Hub` 并置 `state = building`；不打开 socket、不起线程。
13. 装配层返回 `Hub`；调用方可继续 `start`，此时没有任何资源被占用。

### 8.2 start（hub 启动顺序）

过程：`run` 调用 `start(hub)`，装配层按审计 → 任务账本 → 注册表 → ACP 客户端 → 调度核心 → MCP 工具面顺序启动，连接宿主并读取 profile，最后启动 socket 监听，置 `state = running`；调用方：`run`；输入：已构造的 `Hub`；输出：`None`。

```mermaid
sequenceDiagram
    autonumber
    participant RUN as run 入口
    participant ASM as 装配层
    participant AUD as 审计日志
    participant LED as 任务账本
    participant REG as 注册表
    participant ACP as ACP 客户端
    participant HOST as runtime 宿主
    participant SCH as 调度核心
    participant MCP as MCP 工具面
    participant SRV as McpSocketServer
    participant STATE as 状态目录
    participant HUB as Hub

    RUN->>ASM: await start(hub)
    ASM->>AUD: open()（state/audit）
    ASM->>LED: open()（state/hub.db）
    ASM->>REG: open()（共享存储与启动复位）
    ASM->>ACP: open()（宿主入口、profile 目录、lead 会话句柄）
    ACP->>HOST: connect / worker_profiles()
    HOST-->>ACP: worker profiles（只读）与 ACP 通道
    ACP-->>ASM: ACP 客户端就绪
    ASM->>SCH: open()（空队列与定时器）
    ASM->>MCP: open()（工具面就绪）
    ASM->>SRV: start()（bind、chmod、listen）
    SRV->>STATE: 建 state/run 并绑定 mcp.sock
    STATE-->>SRV: socket 监听就绪
    SRV-->>ASM: 监听完成
    ASM->>AUD: emit(hub.start)
    ASM->>HUB: state=running
    ASM-->>RUN: None
```

1. `run` 调用 `start(hub)`；输入是已构造的 `Hub`，输出是启动流程入口。
2. 装配层调审计 `open()`；输入是 `state/audit`，输出可写审计卷；失败则按 5.4 回滚。
3. 装配层调任务账本 `open()`；输入是 `state/hub.db`，输出可读写连接；schema 不认或不通过检查时按 5.4 回滚。
4. 装配层调注册表 `open()`；输入是共享数据库，输出旧行已置 `offline`、占用与 `session_id` 已清空的注册表；不创建或重新附加会话。
5. 装配层调 ACP 客户端 `open()`；输入是宿主入口、已有 lead `SessionHandle` 与 worker profile 目录，输出连接宿主前的准备。
6. ACP 客户端连接宿主入口并读取 worker profile 目录；输入是宿主绑定，输出连接与 profile 快照。
7. 宿主返回 worker profiles（只读）与 ACP 通道；输出不含 worker 启动参数。
8. ACP 客户端就绪并回报装配层；输入是宿主结果，输出可进入调度阶段的客户端。
9. 装配层调调度核心 `open()`；输入是注册表、账本、ACP 客户端与回调，输出空队列与定时器表。
10. 装配层调 MCP 工具面 `open()`；输入是依赖与传输配置，输出 11 个工具就绪的工具面。
11. 装配层调 `McpSocketServer.start()`；输入是 socket 路径，输出监听流程；此时工具面已就绪。
12. 传输层建 `state/run` 目录并对 `state/run/mcp.sock` 执行残留探测、bind、权限设置与监听；输入是路径，输出 socket 文件。
13. 状态目录返回监听就绪；目录权限 `0700`，socket 权限 `0600`。
14. 传输层回报装配层监听完成；输入是监听结果，输出启动步骤成功。
15. 装配层投递 `hub.start`；输入是启动顺序、路径与耗时，输出一条 `layer = hub` 审计；投递失败只记应用日志。
16. 装配层把 `Hub.state` 置为 `running`；此时可接受 MCP 连接，调度核心可接受 `submit`。
17. 装配层返回 `None`；输入是全部步骤成功，输出就绪的 hub 交给 `run` 等待信号。

### 8.3 stop（关闭流程）

过程：`run` 收到信号或调用方请求关闭，装配层置 `stopping`、按 MCP 工具面 → 调度核心 → ACP 客户端 → 注册表 → 任务账本 → 审计的逆序关闭，记录失败摘要，返回 `None`；调用方：`run` 或启动失败回滚；输入：已启动的 `Hub`；输出：关闭完成。

```mermaid
sequenceDiagram
    autonumber
    participant RUN as run 入口
    participant ASM as 装配层
    participant MCP as MCP 工具面
    participant SCH as 调度核心
    participant ACP as ACP 客户端
    participant HOST as runtime 宿主
    participant REG as 注册表
    participant LED as 任务账本
    participant AUD as 审计日志
    participant HUB as Hub

    RUN->>ASM: await stop(hub)
    ASM->>ASM: state=stopping，拒绝新任务与新连接
    ASM->>MCP: close()（停监听、断开 shim、unlink）
    ASM->>SCH: close()（停定时器、清等待项）
    ASM->>ACP: close()（对 worker session 尽力 session/close）
    ACP->>HOST: session/close（仅 worker session）
    HOST-->>ACP: Ack 或错误
    ASM->>REG: close()（释放引用）
    ASM->>LED: close()（关闭 hub.db 连接）
    ASM->>AUD: emit(hub.stop)
    ASM->>AUD: flush() 与 close()
    ASM->>HUB: state=stopped，记录 shutdown_failures
    ASM-->>RUN: None
```

1. `run` 调用 `stop(hub)`；输入是已启动的 `Hub`，输出是关闭流程入口。
2. 装配层置 `state = stopping` 并拒绝新任务、新连接与新等待者；输入是关闭请求，输出不再接受新工作。
3. 装配层关闭 MCP 工具面与传输；输入是传输引用，输出 listener 关闭、shim 断开、`mcp.sock` 被删。
4. 装配层关闭调度核心；输入是调度核心引用，输出定时器停止、等待项清空、不再派发。
5. 装配层关闭 ACP 客户端；输入是 ACP 客户端引用，输出对 worker session 的关闭请求。
6. ACP 客户端向宿主发送 `session/close`；输入是 hub 请求创建的 worker session，输出关闭请求；不关闭 lead session。
7. 宿主回报 `Ack` 或错误；输入是关闭请求，输出单会话关闭结果，失败只记日志。
8. 装配层关闭注册表；输入是注册表引用，输出引用释放，不写 `offline`。
9. 装配层关闭任务账本；输入是账本引用，输出数据库连接关闭。
10. 装配层投递 `hub.stop`；输入是关闭原因与摘要，输出一条 `layer = hub` 审计。
11. 装配层刷写并关闭审计；输入是审计队列，输出落盘结果；失败记入失败摘要。
12. 装配层置 `state = stopped` 并记录 `shutdown_failures`；输入是各步骤结果，输出关闭状态。
13. 装配层返回 `None`；`run` 按失败摘要决定退出码。

### 8.4 main（CLI 分发）

过程：进程入口调用 `main(argv)`，按子命令分发；`run` 分支读配置、构造、启动、等信号、关闭；`mcp --stdio` 分支构造 `ShimConfig` 并运行 `ShimProxy`；调用方：进程入口；输入：参数列表；输出：整数退出码。

```mermaid
sequenceDiagram
    autonumber
    participant ENTRY as 进程入口
    participant MAIN as main(argv)
    participant ASM as 装配 / 子命令
    participant SHIM as ShimProxy

    ENTRY->>MAIN: main(["run", "--config", path])
    MAIN->>ASM: build(path) -> Hub
    ASM-->>MAIN: Hub
    MAIN->>ASM: await start(hub)
    ASM-->>MAIN: None（就绪）
    MAIN->>MAIN: 注册信号并等待 SIGINT / SIGTERM
    MAIN->>ASM: await stop(hub)
    ASM-->>MAIN: None
    MAIN-->>ENTRY: 0（关闭关键失败为 6）
    ENTRY->>MAIN: main(["mcp", "--stdio"])
    MAIN->>MAIN: 解析 --stdio 并构造 ShimConfig
    MAIN->>SHIM: ShimProxy(config).run()
    SHIM-->>MAIN: 退出码
    MAIN-->>ENTRY: int 退出码
```

1. 进程入口以 `main(["run", "--config", path])` 调用；输入是参数列表，输出是分发入口。
2. `main` 在 `run` 分支调用 `build(path)`；输入是配置路径，输出已构造的 `Hub` 或 `ConfigError`。
3. 装配层返回 `Hub`；`main` 随后调用 `start(hub)`。
4. `main` 调用 `await start(hub)`；输入是 `Hub`，输出启动结果；`StartupError` 映射为退出码 2。
5. 启动成功返回 `None`；`main` 进入信号等待。
6. `main` 注册 `SIGINT` / `SIGTERM` 并等待；输入是关闭事件，输出第一次信号后的关闭触发。
7. `main` 调用 `await stop(hub)`；输入是 `Hub`，输出关闭结果；关键失败在最终退出码体现。
8. 关闭返回 `None`；`main` 计算退出码。
9. `main` 把 `run` 的退出码返回进程入口；输入是关闭摘要，输出 `0` 或 `6`。
10. 进程入口以 `main(["mcp", "--stdio"])` 调用；输入是 `mcp --stdio`，输出是 shim 分支入口。
11. `main` 解析 `--stdio` 并构造 `ShimConfig`；输入是命令行参数与环境变量，输出 shim 配置。
12. `main` 调 `ShimProxy(config).run()`；输入是 `ShimConfig`，输出连接、hello 与转发流程。
13. shim 返回退出码；输入是连接、重试与转发结果，输出 0 / 2 / 3 / 4 / 5 / 6。
14. `main` 把 shim 退出码返回进程入口；输入是 shim 结果，输出整数退出码。

### 8.5 worker shim 连接（含 hello 重试与未注册）

过程：调度核心经 ACP 客户端向宿主请求创建 worker session，宿主创建 session 并注入指向 hub 的 shim；worker 启动 shim 连 socket 并发 hello。注册表尚未登记时 hub 返回可重试 `unavailable`，shim 等待后重发，登记成功后绑定并开始转发 MCP；调用方：调度核心、ACP 客户端与 worker session；输入：profile 与 `agent_id`；输出：一条已绑定的 worker MCP 连接。

```mermaid
sequenceDiagram
    autonumber
    participant SCH as 调度核心
    participant ACP as ACP 客户端
    participant HOST as runtime 宿主
    participant W as worker session
    participant SH as ShimProxy
    participant SRV as McpSocketServer
    participant HELLO as handle_hello
    participant REG as 注册表
    participant MCP as MCP 工具面

    SCH->>ACP: new_worker_session(agent_id, profile, meta)
    ACP->>HOST: session/new(profile, mcpServers=hub shim, agent_id)
    HOST->>W: 创建 worker session 并注入 shim 配置
    HOST-->>ACP: SessionHandle(session_id, agent_id, capabilities)
    W->>SH: 启动 alpaca_agent_hub mcp --stdio
    SH->>SRV: connect(state/run/mcp.sock)
    SRV-->>SH: 已接受
    SH->>SRV: hub/hello(agent_id, role=worker)
    SRV->>HELLO: parse_hello
    HELLO->>REG: get(agent_id)
    REG-->>HELLO: None（尚未登记）
    HELLO-->>SH: unavailable，retry_after_ms=50，retryable=true
    SH->>SH: 等待 retry_after_ms
    ACP-->>SCH: SessionHandle
    SCH->>REG: register(AgentDescriptor, meta) 与 occupy(agent_id, task_id, meta)
    REG-->>SCH: Ack 与 true
    SH->>SRV: 重发 hub/hello（同一预算）
    SRV->>HELLO: parse_hello
    HELLO->>REG: get(agent_id)
    REG-->>HELLO: AgentDescriptor(role=worker)
    HELLO->>SRV: bind_connection(record)
    SRV-->>SH: result ok（身份已绑定）
    W->>SH: tools/call task.complete
    SH->>MCP: 逐行转发
    MCP-->>SH: result Ack
    SH-->>W: stdout 帧
    Note over SRV,MCP: hub/hello 是传输层方法，不是 MCP 工具。
```

1. 调度核心调 `new_worker_session(agent_id, profile, meta)`；输入是 profile 与分配的身份，输出建会话请求。
2. ACP 客户端向宿主发 `session/new(profile, mcpServers=hub shim, agent_id)`；输入是 profile、`agent_id` 与 shim 配置，输出建会话请求。
3. 宿主创建 worker session 并注入 shim 配置；输入是 profile 与 MCP 配置，输出宿主中的会话；宿主决定运行环境、工具与权限。
4. 宿主返回 `SessionHandle(session_id, agent_id, capabilities)`；输入是创建结果，输出会话句柄。
5. worker session 启动 `alpaca_agent_hub mcp --stdio`；输入是宿主注入的 shim 配置，输出 shim 进程。
6. shim 连接 `state/run/mcp.sock`；输入是 socket 路径，输出已建立的连接。
7. `McpSocketServer` 接受连接并创建 `ConnectionRecord`；输入是 listener，输出待 hello 的连接。
8. shim 发 `hub/hello`，带 `agent_id` 与 `role = "worker"`；输入是 `ShimConfig`，输出一条 JSON-RPC 请求。
9. 传输层把 hello 交给 `handle_hello` 解析；输入是原始参数，输出 `McpHello` 或结构错误。
10. `handle_hello` 用 `agent_id` 查注册表；输入是身份，输出在册记录或空。
11. 注册表返回空；worker 的登记尚未完成，此时不能绑定但还不能判死。
12. `handle_hello` 返回 `unavailable`，带 `retry_after_ms = 50`、`retryable = true`；输入是未登记事实，输出可重试错误。
13. shim 等待 `retry_after_ms`；输入是错误中的毫秒数，输出下一次尝试时间。
14. ACP 客户端把 `SessionHandle` 交给调度核心；输入是宿主返回的句柄，输出建会话完成。
15. 调度核心在注册表执行 `register(AgentDescriptor, meta)` 与 `occupy(agent_id, task_id, meta)`；输入是句柄与任务，输出在册记录与占用结果。
16. 注册表返回 `Ack` 与 `true`；此时该 worker session 在册且可接任务。
17. shim 在同一连接上重发 `hub/hello`；输入是同一 `ShimConfig` 与剩余预算，输出第二次请求。
18. 传输层再次交给 `handle_hello`；输入是原始参数，输出新的校验结果。
19. `handle_hello` 再次查注册表；输入是身份，输出当前在册记录。
20. 注册表返回 `AgentDescriptor(role = "worker")`；此时可以绑定。
21. `handle_hello` 调 `bind_connection`；输入是已校验记录，输出绑定完成并通知 MCP 工具面。
22. 传输层回 `result ok`；输入是绑定结果，输出 hello 成功回执。
23. worker 经 shim 发 `tools/call task.complete`；输入是任务结果，输出待转发的 MCP 帧。
24. shim 把帧逐行转发给 MCP 工具面；输入是帧，输出工具面的执行入口。
25. MCP 工具面返回 `Ack`；输入是 `task.complete`，输出结果回执。
26. shim 把 `Ack` 写到 stdout；输入是响应帧，输出给 worker 的 MCP 客户端。

### 8.6 lead shim 连接

过程：runtime 宿主为已有 lead session 注入指向 hub 的 MCP 配置，lead session 启动 shim 连 socket 并发 hello；hub 按配置校验 lead 身份并绑定，lead 随后经 shim 调用工具；调用方：runtime 宿主与 lead session；输入：lead 的 MCP 配置；输出：一条已绑定的 lead 连接与工具结果。

```mermaid
sequenceDiagram
    autonumber
    participant HOST as runtime 宿主
    participant LEAD as lead session
    participant SH as ShimProxy
    participant SRV as McpSocketServer
    participant HELLO as handle_hello
    participant CFG as 配置
    participant MCP as MCP 工具面

    HOST->>LEAD: 已有 lead session 注入 MCP 配置（hub shim）
    LEAD->>SH: 启动 alpaca_agent_hub mcp --stdio
    SH->>SRV: connect(state/run/mcp.sock)
    SRV-->>SH: 已接受
    SH->>SRV: hub/hello(agent_id=配置 lead，role=lead)
    SRV->>HELLO: parse_hello
    HELLO->>CFG: 校验 lead 身份等于配置唯一 lead
    CFG-->>HELLO: 匹配（lead 不登记）
    HELLO->>SRV: bind_connection(record)
    SRV-->>SH: result ok（身份已绑定）
    LEAD->>SH: tools/call agent.list
    SH->>MCP: 逐行转发
    MCP-->>SH: AgentPage（agents 与 profiles）
    SH-->>LEAD: 工具结果
    LEAD->>SH: tools/call task.assign
    SH->>MCP: 逐行转发
    MCP-->>SH: TaskReceipt（queued）
    SH-->>LEAD: 工具结果
    Note over LEAD,MCP: 终态与待决策由 hub 经 ACP session/prompt 注入 lead session，不经 shim。
```

1. runtime 宿主为已有 lead session 注入 MCP 配置；输入是宿主绑定与 shim 路径，输出 lead 可用的 MCP 入口；hub 不创建 lead session。
2. lead session 启动 `alpaca_agent_hub mcp --stdio`；输入是 MCP 配置，输出 shim 进程。
3. shim 连接 `state/run/mcp.sock`；输入是 socket 路径，输出已建立的连接。
4. `McpSocketServer` 接受连接并创建 `ConnectionRecord`；输入是 listener，输出待 hello 的连接。
5. shim 发 `hub/hello`，`agent_id` 是配置中的 lead 身份、`role = "lead"`；输入是 `ShimConfig`，输出一条 JSON-RPC 请求。
6. 传输层交给 `handle_hello` 解析；输入是原始参数，输出 `McpHello` 或结构错误。
7. `handle_hello` 查配置中的唯一 lead 身份；输入是 lead 配置，输出匹配或拒绝。
8. 配置返回匹配；lead 不登记进注册表，只在传输层完成连接绑定。
9. `handle_hello` 调 `bind_connection`；输入是校验结果，输出绑定完成。
10. 传输层回 `result ok`；输入是绑定结果，输出 hello 成功回执。
11. lead 调 `tools/call agent.list`；输入是查询，输出待转发的 MCP 请求。
12. shim 把请求逐行转到 MCP 工具面；输入是帧，输出工具面的执行入口。
13. MCP 工具面返回 `AgentPage`，含在册 worker 与宿主 worker profile；输入是查询，输出 `agents` 与 `profiles`，不含 lead。
14. shim 把 `AgentPage` 写回 lead；输入是响应帧，输出给 lead 的工具结果。
15. lead 调 `tools/call task.assign` 点名 worker；输入是任务描述与点名对象，输出待转发的 MCP 请求。
16. shim 转发到 MCP 工具面；输入是帧，输出工具面的执行入口。
17. MCP 工具面建任务并交调度核心，返回 `TaskReceipt`（`queued`）；输入是任务描述，输出任务号与状态。
18. shim 把回执写回 lead；输入是响应帧，输出给 lead 的工具结果；后续状态变化由 ACP 注入 lead session 触发下一轮。

### 8.7 MCP socket 生命周期

过程：启动时传输层准备目录、处理残留 socket、bind / chmod / listen；运行期接受 shim 连接并完成 hello；关闭时停监听、断连接、`unlink`；调用方：装配层、shim 与 MCP 工具面；输入：socket 路径与配置；输出：可用的监听与清理后的路径。

```mermaid
sequenceDiagram
    autonumber
    participant ASM as 装配层
    participant SRV as McpSocketServer
    participant FS as 状态目录
    participant SH as ShimProxy

    ASM->>SRV: start()
    SRV->>FS: 确认 state/run 目录存在（0700）
    SRV->>FS: stat(state/run/mcp.sock)
    FS-->>SRV: 不存在 / 死 socket / 活 socket / 普通文件
    alt 路径已存在且为死 socket
        SRV->>FS: unlink 残留 socket
    else 路径为活 socket 或普通文件
        SRV-->>ASM: 抛 StartupError（conflict）
    end
    SRV->>FS: bind 与 chmod 0600
    SRV->>FS: listen
    FS-->>SRV: 监听就绪
    SRV-->>ASM: None
    SH->>SRV: connect()
    SRV->>SRV: accept 并创建 ConnectionRecord
    SH->>SRV: hub/hello(agent_id, role)
    SRV->>SRV: handle_hello 与 bind_connection
    SRV-->>SH: hello result
    ASM->>SRV: stop()
    SRV->>SRV: 关 listener、断开连接
    SRV->>FS: unlink mcp.sock
    SRV-->>ASM: None
```

1. 装配层调用 `start()`；输入是 socket 路径，输出启动流程。
2. 传输层确认 `state/run` 目录存在并设为 `0700`；输入是状态目录，输出受保护目录。
3. 传输层用 `stat` 检查目标路径；输入是 `mcp.sock` 路径，输出路径状态。
4. 状态目录返回四种结果之一：不存在、死 socket、活 socket、普通文件。
5. 若路径已存在且为死 socket，传输层 `unlink` 残留文件；输入是残留 socket，输出可绑定的空路径。
6. 若路径为活 socket 或普通文件，传输层抛 `StartupError` 并报告 `conflict`；不删除未知文件。
7. 传输层执行 `bind` 与 `chmod 0600`；输入是路径，输出权限受控的 socket 文件。
8. 传输层调用 `listen`；输入是已绑定 socket，输出监听。
9. 状态目录反馈监听就绪；输入是 socket 文件，输出可用状态。
10. 传输层向装配层返回 `None`；输入是监听成功，输出启动步骤完成。
11. shim 发起 `connect()`；输入是 socket 路径，输出连接请求。
12. 传输层 `accept` 并创建 `ConnectionRecord`；输入是连接，输出连接记录。
13. shim 发送 `hub/hello(agent_id, role)`；输入是 `ShimConfig`，输出身份请求。
14. 传输层执行 `handle_hello` 与 `bind_connection`；输入是身份请求，输出绑定结果。
15. 传输层向 shim 返回 hello 结果；输入是绑定结果，输出成功或错误。
16. 装配层调用 `stop()`；输入是传输引用，输出关闭流程。
17. 传输层关闭 listener 并断开全部连接；输入是监听器与连接记录，输出不再接受新连接。
18. 传输层 `unlink` `mcp.sock`；输入是路径，输出清理后的路径；只删本进程创建的文件。
19. 传输层向装配层返回 `None`；输入是清理完成，输出关闭步骤完成。

## 9. 处理流程

### 9.1 启动、回滚与关闭

```mermaid
flowchart TD
    A["main 收到 run"] --> B["load_config / validate_config"]
    B -->|"校验失败"| E2["stderr 输出错误，退出 2"]
    B -->|"通过"| C["build(config_path) -> Hub"]
    C --> D["start(hub) 按固定顺序启动"]
    subgraph START_SEQ["start 顺序"]
        D1["1 审计 open"] --> D2["2 任务账本 open"]
        D2 --> D3["3 注册表 open 与启动复位"]
        D3 --> D4["4 ACP 客户端连接宿主并读 profile"]
        D4 --> D5["5 调度核心 open"]
        D5 --> D6["6 MCP 工具面 open 与 socket 监听"]
    end
    D --> D1
    D1 -.->|"任一步失败"| F["按已启动列表逆序回滚，删本进程 socket，flush 审计"]
    D2 -.->|"任一步失败"| F
    D3 -.->|"任一步失败"| F
    D4 -.->|"任一步失败"| F
    D5 -.->|"任一步失败"| F
    D6 -.->|"任一步失败"| F
    F --> E2
    D6 -->|"成功"| G["state=running，emit hub.start"]
    G --> H["等待 SIGINT / SIGTERM"]
    H --> I["await stop(hub) 反向关闭"]
    I --> J{"关闭有关键失败"}
    J -->|"否"| K["退出 0"]
    J -->|"是"| L["退出 6"]
```

### 9.2 CLI 分发与 shim 重试

```mermaid
flowchart TD
    A["main(argv)"] --> B{"子命令"}
    B -->|"run"| C["读配置 → build → start"]
    C --> D{"配置或启动成功"}
    D -->|"否"| E["stderr 输出错误，退出 2"]
    D -->|"是"| F["等信号 → stop → 退出 0 或 6"]
    B -->|"mcp --stdio"| G["构造 ShimConfig"]
    G --> H["connect mcp.sock（预算内重试）"]
    H --> I{"连接成功"}
    I -->|"否"| J["退出 3"]
    I -->|"是"| K["发 hub/hello"]
    K --> L{"hello 结果"}
    L -->|"unavailable 且 retryable"| M["等待 retry_after_ms 后重发"]
    M --> K
    L -->|"denied"| N["退出 4"]
    L -->|"超时"| O["退出 5"]
    L -->|"结构错误或内部错"| P["退出 6"]
    L -->|"ok"| Q["逐行转发，直到 EOF"]
```

## 10. 审计

装配层与 MCP 传输只写生命周期与传输层记录，不重复各部件自己的业务审计。`layer` 用 `hub` 或 `mcp`，字段沿用 [top_design.md](../top_design.md) 5.23 的 `AuditRecord`；`args` 不含环境变量值、令牌、MCP 载荷正文与任务正文。

| 记录 | layer | kind | 触发 | args |
| --- | --- | --- | --- | --- |
| 启动完成 | `hub` | `hub.start` | `start` 全部就绪、置 `running` 前后 | `component_order`、`socket_path`、`duration_ms` |
| 启动失败 | `hub` | `hub.start_failed` | 回滚结束且审计仍可用 | `component`、`error_code`、`started`、`rollback_ok` |
| 关闭 | `hub` | `hub.stop` | `stop` 进入审计关闭前 | `reason`、`grace_ms`、`shutdown_failures` |
| socket 冲突 | `hub` | `hub.socket_conflict` | 启动发现活 socket 或普通文件 | `path`、`peer_alive` |
| shim 接入 | `mcp` | `mcp.connect` | `accept` 成功 | `conn_id`、`peer_uid` |
| hello 成功 | `mcp` | `mcp.hello` | 绑定成功 | `agent_id`、`role`、`client` |
| hello 拒绝 | `mcp` | `mcp.denied` | `denied` / 结构错误 / 重试窗口耗尽 | `agent_id`、`role`、`code`、`retryable` |
| shim 断开 | `mcp` | `mcp.disconnect` | 连接关闭 | `conn_id`、`agent_id`、`reason` |

规则：

- **成功才写业务记录**：`hub.start` / `hub.stop` 在动作成功后写；`hub.start_failed` 是失败记录，由装配层在回滚后写；`mcp.connect` 在连接建立后写，`mcp.denied` 在拒绝时写。
- **重试不刷审计**：worker 的 hello 重试只记应用日志；只有窗口耗尽或身份明确被拒时才写一条拒绝记录。
- **正文只留标识**：`agent_id` / `role` / `client` / `conn_id` / `path` / `code` 可以记；环境变量值、MCP 请求与响应正文、任务正文不记。`client` 是 Agent 自报，按不可信数据处理。
- **审计失败不回滚**：`emit` 入队即返回；队列满按审计背压阻塞，装配层接受；`hub.start` 投递失败只记应用日志，不回滚已就绪的 hub。审计打开失败则拒绝启动（见 5.4）。
- **关闭顺序**：`hub.stop` 在审计关闭之前投递并 `flush`；之后的 `mcp.disconnect` 若审计已关闭，只记应用日志，不再补写。
- **CLI 本地错误不审计**：参数解析失败、配置错、socket 连不上发生在 hub 之外，没有审计落点；shim 不写审计，`run` 的启动失败若在审计打开前也只写 stderr。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 配置 | 零个 / 两个 lead 身份；缺少 `runtime_host.acp_entry`；出现 worker 的 `command` / `args` / `cwd` / `env` 或启动配置段；权限规则非法；`state_dir` 不可写；路径过长；未知键被拒绝；配置错误在 `build` 阶段抛出，不创建目录、不打开 socket。 |
| 构造 | `build` 不打开 socket、不起线程、不连接宿主；构造后 `Hub.state = "building"`；各部件与传输引用齐全；回调已接但未触发。 |
| 启动顺序 | 审计 → 任务账本 → 注册表 → ACP 客户端 → 调度核心 → MCP 工具面；每步失败都能回滚到上一步；`mcp.sock` 在工具面就绪后才 listen；启动时只连接宿主并读取 profile，不创建 lead session。 |
| 启动回滚 | 在各步骤注入失败；无残留 socket、无线程、无新连接；审计 `flush` 被调用；`hub.state = "failed"`；`StartupError` 带 component、started、rollback_ok；退出 2。 |
| socket | 目录 `0700`、文件 `0600`；残留死 socket 被清理；活 socket 报 `conflict`；普通文件不被删除；两个 hub 同路径第二个退出 2；关闭后文件消失；路径只允许本机 Unix socket。 |
| hello | lead 身份匹配配置；lead 不登记、不出现在 `agent.list`；worker 未登记返回 `unavailable` + `50 ms`、窗口内可重试；窗口外 `retryable = false` 且 shim 退出 3；worker 登记后 hello 成功；角色不匹配 `denied`；重复 hello 或 hello 前出现别帧为 JSON-RPC 错误；uid 不符 `denied`。 |
| shim 转发 | hello 前 stdin 已有帧；stdin EOF 半关；socket EOF 退出 3；行超 1 MiB 退出 6；stdout 只有 MCP 帧；stderr 不含环境变量值；connect 重试与 hello 重试的预算。 |
| 宿主接入 | 宿主提供已有 lead `SessionHandle` 与 worker profile 目录；hub 不调用 `session/new` 创建 lead session；关闭时不关闭 lead session；worker 由调度核心 dispatch 经 ACP 客户端请求宿主创建或复用；`session/new` 只带 profile 名与 MCP shim 配置，不带 worker 运行环境参数。 |
| 回调接线 | 任务终态 / 取消触发 `wake_task`；worker 轮次结束触发 `on_round_finished`；权限或 elicitation 升级触发 `track_question`；待决策超时触发 `on_permission_timeout`；宿主报告 worker session 关闭触发 `on_session_closed`；`wake_task` 不出现在 `tools/list`。 |
| 权限规则 | 命中 `deny` 直接拒绝且配置不能放宽；命中 `allow` 放行；lead 自治升级；未命中转用户拍板；超时按拒绝并置 `blocked`；决策来源写审计。 |
| CLI 退出码 | `run` 配置错 2、正常关闭 0、关键失败 6；`mcp` 连不上 3、被拒 4、等 hello 超时 5、内部错 6；argparse 失败 2；没有额外查询子命令。 |
| 关闭 | `stop` 幂等；第二次信号缩短宽限但仍 flush 审计；worker session 收到 `session/close`，lead session 不受影响；审计 `flush` 已执行；socket 文件被删；无残留线程。 |
| 日志 | 级别优先级；文件 `0600`；stderr 与文件都有；不含环境变量值、密钥、任务正文、MCP 载荷；shim stdout 无日志。 |
| 审计 | `hub.start` / `hub.stop` / `hub.start_failed` / `hub.socket_conflict` / `mcp.connect` / `mcp.hello` / `mcp.denied` / `mcp.disconnect` 各命中；重试不刷 `mcp.denied`；`args` 不含环境变量值与正文；审计失败不回滚启动。 |
| 非本期隔离 | 配置拒绝额外传输与部署键；CLI 不提供事件 / 查询入口；shim 不自动重连；hub 不启动或回收 worker 进程；hub 不创建 lead session。 |

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 部件 / 主题 | 本文接口或章节 | 说明 |
| --- | --- | --- |
| 角色与边界 | 1、5.10、6.1 | lead session 在宿主中、由宿主提供；worker session 由宿主按 profile 创建或复用；hub 不启动、不托管 runtime。 |
| 整体架构 / runtime 宿主接入 | 3、5.2、5.10、8.2 | 装配层注入宿主绑定；hub 通过 ACP 连接宿主多会话入口，读取 worker profile 目录。 |
| MCP 工具面 / 传输与身份 | 5.6、5.7、7.5、7.6、8.5、8.6 | 默认经 shim 连本机 Unix socket；`hub/hello` 绑定身份；不新增 MCP 工具。 |
| 一次用户任务：派活与评审 | 5.3、5.10、8.5 | worker session 由调度核心 dispatch 经 ACP 客户端创建或复用；lead 不登记；状态变化经 `notify_lead` 注入已有 lead session。 |
| 权限与人工确认 | 5.1、5.3、6.1 | 权限规则来自 hub 配置；ACP 客户端执行四档；待决策经 `track_question` 触发 lead。 |
| 审计日志 | 10 | `hub` / `mcp` 两层的生命周期与传输记录；不替部件写业务审计。 |
| 状态、持久化与失败模式 | 5.4、5.5、5.6、6.2、9 | 启动复位、socket 残留、宿主不可用、shim 不自动重连、关闭清理。 |
| 不在本期 | 1.2 | 与 [proposal.md](../proposal.md) 的边界一致。 |

### 12.2 与 top_design.md 的对应

| top_design.md 章节 | 本文内容 | 说明 |
| --- | --- | --- |
| 5.4 `WorkerProfile` | 4.3、5.2、5.10 | 宿主只读提供；hub 配置不保存 worker 启动参数；不落 SQLite。 |
| 5.31 `SessionHandle` | 4.3、5.10、8.5 | 已有 lead session 句柄由宿主提供；worker session 句柄由宿主在 `session/new` 返回。 |
| 6.1 MCP `wake_task` | 5.3、12.3 | 装配层把 `wake_task` 注入调度核心；它不是 MCP 工具。 |
| 6.2 调度核心接口 | 5.3、8.5 | `on_round_finished` / `on_session_closed` / `on_permission_timeout` / `track_question` 由装配层接线。 |
| 6.5 ACP 客户端接口 | 5.3、5.10、6.1 | 注入宿主绑定、权限规则与调度回调；lead session 只走 `notify_lead`。 |
| 6.7 装配与 CLI | 3、7.1–7.4、5.4、5.5 | `build` / `start` / `stop` / `main` 的配置、顺序、回滚与退出码。 |
| 第 7 节接口总表 | 2、12.3 | 补「lead / worker → stdio shim → MCP 工具面」传输行与回调接线行。 |
| 第 8 节错误码 | 5.6、5.8、7 | 业务错误只用既有七码；hello 结构错误走 JSON-RPC `-32602`，不新增业务码。 |
| 第 9 节数据量与配额 | 5.6、5.7 | socket 单行上限与 shim 行上限；不新增业务配额。 |
| 第 12 节 low design | 13.2 | 宿主适配器、lead session 入口形态、配置 schema 等仍未决。 |

### 12.3 函数覆盖表

| 函数 / 入口 | 覆盖章节 | 说明 |
| --- | --- | --- |
| `load_config` / `validate_config` | 5.1、5.2、7.1 | lead 身份、权限规则、宿主入口、路径与未知键校验。 |
| `resolve_host_binding` | 5.2、5.10、7.1 | 解析宿主提供的 ACP 入口、lead `SessionHandle` 与 worker profile 目录。 |
| `build` | 5.3、7.1、8.1 | 构造部件与传输、接线，不启动。 |
| `start` | 5.4、7.2、8.2、9.1 | 按序启动、连接宿主、启动监听、回滚。 |
| `stop` | 5.5、7.3、8.3、9.1 | 反向关闭、清理 socket、刷审计、聚合失败。 |
| `main` | 5.8、7.4、8.4、9.2 | 分发 `run` 与 `mcp --stdio`，映射退出码。 |
| `McpSocketServer.start` | 5.6、7.5、8.7 | 目录、残留、bind、chmod、listen。 |
| `McpSocketServer.stop` | 5.6、7.5、8.7 | 关监听、断连接、`unlink`。 |
| `McpSocketServer.handle_hello` | 5.6、6.1、7.5、8.5、8.6 | lead / worker / 重试窗口 / 拒绝。 |
| `McpSocketServer.bind_connection` | 5.6、7.5、8.5、8.6 | 构造绑定身份，交给 MCP 工具面。 |
| `ShimProxy.run` / `connect` / `hello` / 泵 | 5.7、7.6、8.4 | connect、hello、双向转发、退出码。 |
| `setup_logging` | 5.9 | stderr 与文件 handler、级别优先级。 |
| 通知接线 | 5.3、11 | `wake_task` 与四个 ACP 回调接到对应部件。 |
| 生命周期与传输审计 | 10 | `hub.*` 与 `mcp.*` 记录。 |

### 12.4 与上游文档的差异

**已按 golden 对齐**：

- 装配层是进程内组合层，只做配置、构造、接线、启停与 CLI；不持有业务状态，不做任务判定。
- hub 配置只含 lead 身份、权限规则、runtime 宿主 ACP 入口与 hub 自身设置；worker profile 由宿主预定义，hub 只读取与传递；不保存且不传递 worker 的 `command` / `args` / `cwd` / `env` 或 worker 启动配置。
- 宿主提供已有 lead session 的 ACP 入口与 `SessionHandle`、worker profile 目录；hub 不启动 lead、不调用 `session/new` 创建 lead session、不接管用户界面；lead 的 MCP 配置由宿主注入。
- MCP 只开 `state/run/mcp.sock`（目录 `0700`、socket `0600`），不开 TCP；连接先发 `hub/hello`（`agent_id` + `role`）；lead 匹配配置、worker 在注册表；请求参数身份不参与判定。
- 启动顺序为审计 → 任务账本 → 注册表 → ACP 客户端 → 调度核心 → MCP 工具面，关闭反向；`wake_task` 与 `on_round_finished` / `on_permission_timeout` / `track_question` / `on_session_closed` 接到对应部件。
- worker session 由调度核心在 dispatch 时经 ACP 客户端按 profile 请求宿主创建或复用；hub 不启动、不回收 worker 进程。
- CLI 只保留 `run` 与 `mcp --stdio`；不提供用户入口或额外查询命令。
- 接口签名严格按 `top_design.md` 6.7：`build(config_path: str) -> Hub`、`start(hub) -> None`（异步）、`stop(hub) -> None`（异步）、`main(argv: list[str]) -> int`。
- 审计记录使用 `AuditRecord` 5.23 的字段与 `layer = hub / mcp`；不开放 MCP 查询、不提供审计查询 CLI、不做轮转与写盘失败兜底。

**low design 补充与取舍**：

- 配置文件路径、键名、权限规则模式语言、`question_timeout_s` 与重试窗口的具体值由本文给出示意，尚未定稿（见 13.2 Q3）。
- `McpSocketServer` 由装配层构造，但作为 MCP 工具面步骤的最后子动作启动与关闭；启动顺序表仍按 golden 的六个部件顺序列出，不新增第七个运行部件。
- `start` / `stop` 的签名返回 `None`；启动失败用进程内 `StartupError` 抛出，关闭失败汇总在 `Hub.shutdown_failures`，由 `main` 映射退出码。
- 关闭时对 hub 请求创建的 worker session 尽力发 `session/close`，不关闭 lead session、不停止 runtime 进程；这是 `stop` 对 ACP 客户端 `close` 用途的装配约定。
- `hub/hello` 只绑定 `agent_id` + `role`（`client` 仅诊断），不携带 ACP 会话号；同一身份多连接与连接上限未在接口契约中限定（见 13.2 Q6）。
- 本期不自动重连：运行期宿主入口断开或 shim 断开只按 `unavailable` / 退出码处理，恢复属于 [proposal.md](../proposal.md)。
- 纯本地版本打印如保留只作辅助，不属于 `top_design.md` 6.7 的接口契约。
- 启动时宿主 ACP 入口不可达或 profile 目录不可读按启动失败处理；运行期入口不可用按 golden 的 `unavailable` 留队处理（见 13.2 Q4）。

## 13. 未决问题

### 13.1 已决策

| 决策 | 理由 | 影响 |
| --- | --- | --- |
| 装配层是进程内组合层，不是独立运行部件 | 只负责组合与生命周期，不把业务判定放进装配层 | 配置、回调、启停与 CLI 在本文收敛；业务接口保持在 top_design。 |
| lead session 由宿主提供已有句柄，hub 不启动、不创建、不关闭、不接管用户界面 | lead 是用户正在使用的 session；hub 只通过 ACP `session/prompt` 注入状态变化 | hub 只校验 lead 身份；`notify_lead` 只对已有 lead session 发送。 |
| worker profile 由宿主预定义只读，hub 配置不含 worker 启动参数或启动配置 | worker session 在宿主中创建，运行环境、工具与权限由宿主决定 | hub 只传 profile 名、`agent_id` 与 MCP shim 配置；不接触 worker 运行环境。 |
| MCP 只开本机 Unix socket `state/run/mcp.sock`，不开 TCP | 本期只需本机 Agent 接入；shim 让任意 MCP 客户端用同一 stdio 配置接入 | socket 是单实例锁；其他传输留提案。 |
| 身份在连接时由 `hub/hello` 绑定 | shim 在宿主创建会话时就连上，身份需要在连接层确定；请求参数不可信 | lead 匹配配置、worker 在注册表；请求参数身份被忽略。 |
| 启动顺序固定为审计 → 任务账本 → 注册表 → ACP 客户端 → 调度核心 → MCP 工具面，关闭反向 | 状态与宿主连接先于业务与输入；MCP 最后开放 | 任一步失败按已启动列表回滚。 |
| 本期 CLI 只保留 `run` 与 `mcp --stdio` | 正常闭环只需启动 hub 与 Agent 接入桥；用户入口在 lead session，查询走 SQLite 与文件 | 不提供事件 / 审计 / 额外查询子命令。 |
| 本机同 uid + socket `0600` 是本期身份边界，不引入令牌 | 单机单用户；能读 socket 的人本来就能发起调用 | 非 Linux 无 `SO_PEERCRED` 时退回文件权限并记录警告。 |
| socket 生命周期由装配层统一管理：bind 前探测残留、关闭时 `unlink` | 避免两个 hub 抢同一路径；只删本进程创建的文件 | 活 socket 报 `conflict`，死 socket 清理，普通文件不删。 |
| worker session 由调度核心 dispatch 时经 ACP 客户端创建或复用，hub 不启动或回收 worker 进程 | worker 是宿主中的 session，生命周期归宿主 | hub 不持有 worker 运行环境；不等待、不回收进程。 |

### 13.2 仍未决

| 编号 | 问题 | 现状与影响 | 建议 |
| --- | --- | --- | --- |
| Q1 | runtime 宿主适配器的形态 | hub 配置里的 `acp_entry` 如何定位宿主多会话入口、如何把已有 lead `SessionHandle` 交给 `build`、用户轮次与注入轮次如何排队，都取决于宿主侧实现；本文只定义 `RuntimeHostBinding` 形状 | 先定一个宿主适配器接口与最小实现，再冻结配置字段；确认是否需要 `session/load` / `session/resume`。 |
| Q2 | lead session 入口形态 | 配置只接受一个 lead 身份；若宿主有多个 lead session、lead session 被替换或用户切换会话，身份与已有句柄如何重新绑定尚未定义 | 本期要求每个 hub 实例对应一个由宿主提供的 lead session；替换时重启 hub 或由宿主重新提供句柄，不引入用户入口。 |
| Q3 | 配置 schema 定稿 | 文件名、键名、权限规则模式语言、`question_timeout_s`、重试预算与路径默认值是本文的 low design 示意；配置校验与部署脚本依赖它们 | 实现前确认一份 schema 与示例，并把校验规则同步到配置测试。 |
| Q4 | 启动时宿主不可达的语义 | 本文选择宿主 ACP 入口不可达或 worker profile 目录不可读时启动失败（退出 2）；若希望 hub 在宿主暂时不可用时仍运行，需要把启动与连接解耦，并定义 `agent.list` 的 profile 返回 | 与宿主适配器一起确认；运行期不可用仍按 `unavailable` 留队，不自动重连。 |
| Q5 | worker profile 目录读取接口与 `session/new` 的 profile 参数形态 | 宿主如何只读暴露 profile 目录、`worker_profiles()` 的传输形态、`session/new` 的 profile 字段形状都未定；hub 的 `agent_id` 分配与同 profile 复用需要和宿主对齐 | 由宿主适配器提供 profile 目录与 `session/new(profile)` 的测试夹具；确认同一 profile 多 session 的命名方式。 |
| Q6 | 同一 `agent_id` 多条 shim 连接与 shim 断开 | 本期没有全局连接上限，同一身份可能同时存在多条连接；shim 断开但 worker session 仍活着时，MCP 断开不标记 offline，worker 的工具调用失败要靠轮次超时 / 取消 / session 关闭收敛 | 实现前决定是限制单身份单连接，还是允许重连并区分连接代次；后续容灾可加入心跳或宿主侧重启 shim。 |

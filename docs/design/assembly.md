# design spec：装配与 CLI

> 组件级设计：把 [top_design.md](../top_design.md) 6.8 的 `build` / `start` / `stop` / `main` 细化到「配置怎么校验、hub 部件怎么构造与接线、按什么顺序启停、启动恢复怎么做、MCP 与 lead 桥接服务怎么连、worker profile 与 workspace 怎么传入、CLI 怎么分发与退出」。装配层是进程内组合层，不是独立运行部件；各部件职责不变。
> 上游依据：结构与职责见 [structure.md](../structure.md)，类型与接口见 [top_design.md](../top_design.md)，工具契约见 [mcp.md](../mcp.md)，持久化结构见 [datatype.md](../datatype.md)，非本期边界见 [proposal.md](../proposal.md)；`WorkerAdapterRouter` / `PendingDecisionLayer` / `LeadInjector` 与 `WorkerProcessManager` 的低层设计见 [runtime_adapters.md](runtime_adapters.md) 与 [process_manager.md](process_manager.md)。
> 本文只写装配、配置、CLI、日志、MCP 与 lead 桥接传输、worker profile 与 MCP 配置注入契约，不含 Python 实现，不新增、不删除 MCP 工具。

## 1. 职责与边界

装配层（assembly）是 hub 进程的**组合根与生命周期拥有者**，不是 hub 的第十个运行部件：它在进程内读配置、构造 hub 各部件、把回调与传输接好、按序启动和反向关闭，并提供命令行入口。MCP 接入由两半组成：hub 侧的 `McpSocketServer`（监听本机 Unix 域套接字 `state/run/mcp.sock`、校验 `hub/hello`、把已绑定连接交给 MCP 工具面）与 shim 侧的 `ShimProxy`（`alpaca_agent_hub mcp --stdio`，把 stdin / stdout 与 socket 之间的 JSON-RPC 逐行转发）。lead 注入接入由 hub 侧的 `LeadInjector` 与装在用户运行时里的 lead 注入插件组成：`LeadInjector` 内含监听 `state/run/lead.sock` 的 `LeadSocketServer`；插件由用户运行时启动并异步连接 hub。CLI 是同一个可执行文件的命令分发层；`run` 是前台 hub 进程，`mcp --stdio` 是 Agent 接入桥。

负责：

- **配置**：读 hub 配置，校验 lead 运行时与逻辑 `lead_id`、worker profile（名称、运行时类型、能力、工具、权限、模型 / DSH preset / Claude SDK 选项与凭据环境变量引用）、允许的 workspace 根目录、权限规则、进程上限 / 回收宽限期 / 超时参数、待决策超时与 hub 自身设置（状态目录、socket 路径、日志、关闭宽限等）；归一化成 `HubConfig`。worker profile 由 hub 配置定义，不落 SQLite；密钥值只来自环境变量或 `.env`，配置只保存引用与变量名。校验失败在启动前直接报错退出，不带着半套配置运行。
- **构造与接线**：`build` 构造审计日志、任务账本、注册表、worker 进程管理、worker 适配器（DSH / Claude Code）、LeadInjector、调度核心、MCP 工具面、MCP 传输与 lead 桥接服务；把 MCP 的 `wake_task`、worker 适配器的 `on_round_finished` / `on_worker_idle` / `on_worker_lost` / `track_question` / `on_question_timeout` 与 LeadInjector的 `notify_lead` 接到对应部件；把 worker profile 的运行时配置映射与 MCP shim 配置注入 worker 适配器，把 lead 绑定注入 LeadInjector与传输层，把允许的 workspace 根目录注入调度核心与 MCP 工具面。
- **生命周期**：`start` 按「审计 → 任务账本 → 注册表 → 启动恢复 → `WorkerProcessManager`、`WorkerAdapterRouter` 与 `LeadInjector` → 调度核心 → MCP 工具面与 lead 桥接服务」启动，`stop` 反向关闭；任一步失败按已启动的逆序回滚；未启动的部件不留线程、不留 socket 文件、不留 worker 进程。关闭时经 `WorkerAdapterRouter` 与 `WorkerProcessManager` 结束活跃 worker 的 runtime 进程，但保留会话。
- **启动恢复**：打开账本与注册表后、启动适配器与调度核心前执行：上一运行仍在 `running` / `blocked` 的任务置 `failed` 并写 lead 触发；有 `session_id` 的 worker 置 `idle` + `hibernated=true` 并清空占用；`offline` 行保持；`queued` 任务不自动派发；未投递的 lead 触发保留。不自动恢复或重新附加 worker runtime。
- **MCP 传输**：只在 `state/run/mcp.sock` 监听本机 Unix 域套接字（目录 `0700`、socket 文件 `0600`），不开 TCP 端口；处理 `hub/hello`、连接绑定与关闭时清理；lead 的 MCP 配置由用户按其运行时自行写入并启动 `alpaca_agent_hub mcp --stdio` shim，worker 的 shim 配置由 worker 适配器在启动 / 恢复 runtime 时注入。
- **lead 桥接服务**：只在 `state/run/lead.sock` 监听本机 Unix 域套接字（目录 `0700`、socket 文件 `0600`），校验 `LeadHello` 的运行时、`lead_id`、协议版本与唯一 lead 连接，把已绑定连接交给 LeadInjector；`lead/inject` 的 `accepted` / `unavailable` 原样回传，不开 TCP。hub 不启动、不创建、不关闭 lead session 或 lead 注入插件。
- **worker 运行时接入**：hub 通过 worker 适配器启动、恢复与结束 worker runtime，每个活跃 worker 一个进程；装配层把 worker profile 的运行时配置（模型、DSH preset、Claude SDK 选项、凭据环境变量引用）与约定给 worker runtime 的路径注入适配器，worker 适配器在启动 / 恢复时配置对应 SDK 的 MCP shim、工作目录与进程参数。workspace 来自 `task.assign` 并经允许根校验，worker 会话绑定该 workspace。
- **CLI**：`run` 与 `mcp --stdio` 两个入口的参数解析、stdout / stderr 纪律与退出码。`run` 启动前台 hub；`mcp --stdio` 只做 Agent 接入桥。本期不提供用户入口或额外查询命令。
- **日志与审计**：初始化 hub 应用日志，统一级别与格式；生命周期、MCP 传输、启动恢复留审计记录；日志与审计不出现环境变量值、令牌、任务正文、worker 输出正文与 MCP 载荷正文；shim 的 stdout 只走协议帧。

不负责：

- **不实现业务**：不做任务状态机、不选人、不派活、不裁决权限、不生成触发正文；这些分别在调度核心、注册表、MCP 工具面、worker 适配器与 LeadInjector。
- **不实现 MCP 工具**：`hub/hello` 是 shim 与 hub 的传输层方法，不是 MCP 工具；本期 11 个 `tools/call` 工具仍归 MCP 工具面，本文不新增、不删除任何 MCP 工具。
- **不实现 worker 运行时细节**：不直接拼接 DSH / Claude 的启动指令、不解析 SDK 事件、不实现权限四档与待决策判定；这些由 `WorkerAdapterRouter`（DSH / Claude 适配器）、`PendingDecisionLayer` 与 `WorkerProcessManager` 负责，契约见 [runtime_adapters.md](runtime_adapters.md) 与 [process_manager.md](process_manager.md)。装配层只把配置与回调接好。
- **不创建、不关闭、不托管 lead session**：lead session 由用户当前的 DSH 或 Claude Code 运行时承载，lead 注入插件由该运行时加载；hub 不启动 lead 进程、不启动 lead 插件、不提供用户入口。
- **不写业务状态**：不写用户任务、任务、结果与触发；审计由各生产者投递，装配层只写自己的 `hub.*` 生命周期 / 启动恢复记录与传输层的 `mcp.*` 记录。
- **不做自动恢复与可选形态**：不实现 shim 自动重连、lead 插件重连与断线补投、重启后自动重派或自动恢复在途任务、自动重建 worker runtime、可选传输与部署形态；这些在 [proposal.md](../proposal.md)。恢复在途任务与 worker 进程由 lead 点名触发，重启后不自动执行。

### 1.1 本期范围

| 能力 / 机制 | 对应章节或接口 | 本期说明 |
| --- | --- | --- |
| 配置加载与校验 | 4.1–4.6、5.1、5.2、7.1 | 校验 lead 运行时与唯一 `lead_id`、worker profile、允许的 workspace 根目录、权限规则、进程参数与路径；凭据只引用环境变量名，缺失即报错；错误在 `build` 阶段返回 `ConfigError`，`run` 退出 2。 |
| `build`：构造部件 | 5.3、7.1 | 只构造、不启动；把 worker 适配器、worker 进程管理、LeadInjector与全部回调接好；不打开 socket、不起线程、不拉起 worker runtime。 |
| `start` / `stop` / 回滚 | 5.4、5.5、7.2、7.3 | 按固定顺序启动、反向关闭；任一步失败回滚已启动部件、删除本进程创建的 socket、刷审计；`stop` 幂等；关闭时结束活跃 worker runtime 但保留会话。 |
| 启动恢复 | 5.4、7.2、9.1 | 活动任务置 `failed` 并写 lead 触发；有会话的 worker 置 `idle` + `hibernated`；`queued` 不自动派发；未投递触发保留；不自动恢复 worker runtime。 |
| hub 组合根 | 4.10 | 持有配置、各部件引用、`WorkerProcessManager` 与传输引用、关闭失败摘要与生命周期状态；不持有业务状态。 |
| worker profile 与运行时配置 | 4.3、4.4、5.1、5.2、5.10 | 来自 hub 配置；`agent.list` 只展示名称 / 运行时 / 能力 / 工具 / 权限；模型、DSH preset、Claude SDK 选项与凭据环境变量引用交给 worker 适配器；不落 SQLite、不写审计、不回显密钥值。 |
| workspace 允许根 | 5.1、5.2、5.10 | `task.assign` 带入的 workspace 由 MCP 工具面与调度核心按允许根校验；worker 适配器把它作为 SDK 的工作目录；换 workspace 必须新建 worker。 |
| worker runtime 启动 / 恢复 / 结束 | 5.3、5.4、5.5、5.10、8.5 | 调度核心经 worker 适配器调用原生 SDK 启动 / 恢复 / 结束 worker runtime；每活跃 worker 一个进程；休眠后保留会话。 |
| worker MCP shim 注入 | 5.10、8.5 | 由 worker 适配器在启动 / 恢复 runtime 时注入 shim 配置：同一 `mcp.sock`、`agent_id`、`role = "worker"`；身份不进业务参数。 |
| lead MCP 配置与 lead 桥接 | 5.10、7.7、8.6、8.7 | lead 的 MCP shim 配置由用户运行时自行注入；lead 注入插件经 `lead.sock` 异步连接并握手；`LeadHello` / `LeadInjection` / `LeadDelivery`。 |
| `McpSocketServer` | 5.6、7.5、8.8 | 在 `state/run/mcp.sock` 监听；目录 `0700`、socket `0600`；处理残留 socket、单实例冲突、关闭与 `unlink`。 |
| `hub/hello` 身份校验 | 5.6、6.1、8.5、8.6 | lead 必须匹配配置中的 `lead_id`，不登记；worker 必须在注册表中，role 为 worker；同一身份多连接与连接上限不在本期接口中定义。 |
| `LeadInjector`（内含 `LeadSocketServer`） | 5.3、7.7、8.7 | 在 `state/run/lead.sock` 监听；校验 `LeadHello` 的 runtime、`lead_id`、协议版本与唯一连接；转发 `lead/inject` 并等待 `LeadDelivery`。 |
| `ShimProxy` | 5.7、7.6 | 连 socket、发 `hub/hello`、按 `retry_after_ms` 重试；hello 成功后逐行转发 MCP JSON-RPC；stdout 只输出协议帧，stderr 只写诊断。 |
| CLI `run` | 5.8、7.4 | 前台 hub 进程；读配置、`build`、`start`、等信号、`stop`；启动或配置失败退出 2，正常关闭退出 0，关闭关键失败退出 6。 |
| CLI `mcp --stdio` | 5.7、5.8 | 只做 shim；stdout 只走 MCP 帧；连不上 / hello 等待失败按 5.8 退出码返回。 |
| 退出码与 stdout / stderr 纪律 | 5.8、7.4 | 0 成功、2 本地参数或配置错、3 hub 不可达、4 hub 拒绝、5 超时、6 内部错；stdout 只放协议或数据，诊断进 stderr。 |
| hub 应用日志 | 5.9 | 默认 stderr 加 `state_dir/logs/hub.log`（`0600`）；级别取 CLI 参数 > 环境变量 > 配置 > `info`；不记密钥、任务正文、worker 输出与 MCP 载荷正文。 |
| 配置与生命周期审计 | 10 | `hub.start` / `hub.stop` / `hub.start_failed` / `hub.recover` / `hub.socket_conflict` 与传输层 `mcp.connect` / `mcp.hello` / `mcp.denied` / `mcp.disconnect`；审计失败不回滚已完成的启动。 |
| 回调接线 | 5.3、8.5 | 把 `wake_task`、`on_round_finished`、`on_worker_idle`、`on_worker_lost`、`track_question`、`on_question_timeout` 与 `notify_lead` 接到对应部件；`wake_task` 不是 MCP 工具。 |

### 1.2 非本期 / 提案

| 能力 | 归类与边界 |
| --- | --- |
| 外部事件输入与事件入口 | 见 [proposal.md](../proposal.md)。本期没有事件 socket、事件命令行或事件工具。 |
| 任务进度与进度查询 | 见 [proposal.md](../proposal.md)。本期不落进度、不提供查询。 |
| 专用查看器与导出 | 见 [proposal.md](../proposal.md)。本期当前 worker 状态直接读 `state/hub.db` 的 `agents` 表。 |
| 运维管理 | 备份、恢复、schema 迁移、保留期清理、审计轮转与查询、worker runtime 日志轮转等见 [proposal.md](../proposal.md)；本期只保证当前文件可读。 |
| 容灾与自动恢复 | shim 自动重连、lead 插件断线补投、hub 重启后自动重建在途任务或 worker runtime、worker runtime 启动失败后的自动兜底巡检与孤儿清理策略见 [proposal.md](../proposal.md)；本期只在 lead 点名时启动 / 恢复 worker。 |
| 可选传输与部署形态 | MCP 的其他传输形态、令牌鉴权、远程 / 多机部署与额外部署配置见 [proposal.md](../proposal.md)；本期只开本机 Unix socket。 |
| hub 托管 lead 与用户入口 | 不在本期边界内：lead session 始终由用户运行时承载，hub 不托管、不提供用户入口。 |
| 独立受管子进程模板与进程级运维 | worker 启动模板、模板热重载、pid 文件扫描、进程级日志与资源配额扩展见 proposal 与 [process_manager.md](process_manager.md)；本期 worker runtime 由 worker 适配器按 hub 配置的 worker profile 用原生 SDK 启动。 |
| worker 之间的通信 | 整体移出本项目，由后续信息模块处理；本期没有相关工具、表或连接。 |

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向与时机 | 说明 |
| --- | --- | --- | --- |
| 用户 / 运维脚本 | `alpaca_agent_hub run` | 进程启动 | 前台启动 hub；信号触发关闭。 |
| Agent 运行时（lead / worker 的 MCP 客户端） | `alpaca_agent_hub mcp --stdio` | 进程启动 | lead 的 MCP 配置由用户运行时写入并拉起 shim；worker 的 shim 由 worker 适配器在启动 / 恢复时配置并由 SDK runtime 拉起；不是人直接调用。 |
| CLI `run` | `build` / `start` / `stop` | 同一进程内 | `build` 同步；`start` / `stop` 在事件循环上异步执行。 |
| CLI `mcp --stdio` | `ShimProxy` | 同一进程内 | shim 不 import hub 部件，只依赖 `ShimConfig` 与标准库。 |
| 用户 / 运维 / 宿主 | hub 配置 | 文件读取 | 给出 lead 运行时与 `lead_id`、worker profile、允许的 workspace 根目录、权限规则、进程参数、凭据环境变量引用与 hub 自身设置。 |
| 装配层 → 审计日志 | 构造、打开、`emit`、`flush`、关闭 | 初始化 / 运行期 / 关闭 | 先打开、最后关；装配层写自己的生命周期记录。 |
| 装配层 → 任务账本 | 构造、打开、关闭；注入 `state/hub.db` | 初始化 / 关闭 | 传绝对路径；启动恢复经它读任务并写触发。 |
| 装配层 → 注册表 | 构造、打开、启动复位、关闭；注入共享数据库 | 初始化 / 关闭 | 注册表与账本共用 `state/hub.db`，按 [datatype.md](../datatype.md) 的同一套打开、校验流程处理；本期不做 schema 迁移。 |
| 装配层 → `WorkerProcessManager` | 构造共享实例；注入 `ProcessConfig`、两个适配器的 `RuntimeProcessDriver`、`ProcessEventSink` 与审计；启动时调 `sweep_orphans()`、关闭时调 `shutdown_all()` | 初始化 / 关闭 | 详细接口与内部状态见 [process_manager.md](process_manager.md)；`WorkerProcessManager` 不直接写账本或注册表。 |
| 装配层 → `WorkerAdapterRouter` | 构造并路由到 `DshWorkerAdapter` / `ClaudeWorkerAdapter`；注入 `WorkerRuntimeConfig` 映射、`PermissionConfig`、`McpShimConfig` 与 SDK 启停等待上限 | 初始化 | 两个实现分别解释 DSH preset / Claude SDK 选项；装配层不拼接 SDK 调用。 |
| 装配层 → `LeadInjector` | 构造、注入 `LeadInjectorConfig` 与审计；启动 / 关闭其内部 `LeadSocketServer` | 初始化 / 关闭 | 只处理 `LeadNotice` → `LeadInjection` 与 `LeadDelivery`。 |
| 装配层 → 调度核心 | 注入注册表 / 账本 / worker 适配器 / `wake_task` / 回调 | 初始化 | 调度核心不 import 装配层。 |
| 装配层 → MCP 工具面 | 注入注册表 / 账本 / 调度核心 / worker 适配器 / worker profile 视图 / 允许根 / 审计 | 初始化 | 不新增工具；只增加连接来源。 |
| 装配层 → MCP 传输 | 构造 `McpSocketServer`、注入 lead 身份与 worker 查询、按 5.4 / 5.5 启停 | 初始化 / 运行期 | 传输层不解析 `tools/call`。 |
| `McpSocketServer` → MCP 工具面 | 交付已绑定身份的连接 / 断开通知 | 运行期 | 工具面不 import socket server。 |
| `LeadSocketServer` → `LeadInjector` | 交付 `LeadHello`、转发 `lead/inject` 与 `LeadDelivery` | 运行期 | `LeadInjector` 负责渲染与触发；传输层只送帧。 |
| `ShimProxy` → `McpSocketServer` | `connect`、`hub/hello`、逐行转发 | 运行期 | 只走 `state/run/mcp.sock`；不读配置、不查注册表。 |
| 调度核心 → worker 适配器 | `open_worker` / `resume_worker` / `prompt` / `stop_worker` / `resolve` | 运行期 | 异步；提交即返回或按接口返回。 |
| 调度核心 → 注册表 / 任务账本 | `get` / `page` / `occupy` / `release` / `mark_hibernated` / `mark_offline`；`transition` / `append_lead_trigger` / `pending_lead_triggers` / `mark_lead_trigger_delivered` | 运行期 | 同步调用；读写经部件接口。 |
| 调度核心 → MCP 工具面 | `wake_task(TaskId, TaskView)` | 运行期回调 | 唤醒 `task.wait`；不是 MCP 工具。 |
| 调度核心 → `LeadInjector` | `notify_lead(LeadNotice, meta) -> LeadDelivery` | 运行期 | 调度核心按 `lead_triggers.seq` 顺序投递；`accepted` 后写 `delivered_at`。 |
| worker 适配器 → 调度核心 | `on_round_finished` / `on_worker_idle` / `on_worker_lost` / `track_question` / `on_question_timeout` | 运行期回调 | 由装配层注入对应方法。 |
| worker 适配器 ↔ `WorkerProcessManager` | `start` / `resume` / `stop` / `snapshot`、轮次跟踪 `begin_round` / `end_round` / `abort_round` / `note_sdk_idle`、`note_process_exit` 与 `ProcessEventSink` 的 `on_idle` / `on_lost` | 运行期 | 进程上限、超时与归一化事件由进程管理持有；SDK 启动 / 恢复 / 停止由适配器侧的 `RuntimeProcessDriver` 执行；`sweep_orphans()` 与 `shutdown_all()` 由装配层调用。 |
| worker 适配器 → DSH / Claude worker runtime | SDK 拉起 / prompt / resume / stop、审批与提问回调、轮次 / 空闲 / 丢失事件 | 运行期 | 本机 SDK / 子进程，无 TCP。 |
| worker 适配器 → 调度核心 | `track_question` / `on_question_timeout` 与 `PendingDecisionLayer` | 运行期 | 权限与原生提问经共享待决策层对接调度核心。 |
| `LeadInjector` → lead 注入插件 | 经内部 `LeadSocketServer` 发 `lead/inject`，等待 `LeadDelivery` | 运行期 | 插件由用户运行时启动并异步连接；无处理确认。 |
| lead 注入插件 → lead session | 原生注入并触发下一轮 | 运行期 | 插件侧；DSH `followup` 或 Claude Code channel 通知；hub 不参与。 |
| MCP 工具面 → 注册表 / 任务账本 / 调度核心 / worker 适配器 | `agent.list` / 任务与用户任务接口 / `submit` / `cancel` / `release_agent` / `pending` / `resolve` | 运行期 | 按 [top_design.md](../top_design.md) 7 的接口总表。 |
| 全部部件 → 审计日志 | `emit(AuditRecord)` | 运行期 | 入队即返回；装配层不替它们写业务审计。 |

装配层只依赖各部件公开的构造入口、生命周期方法、`top_design.md` 定义的接口和自己注入的窄回调；业务部件不反向 import 装配层，避免形成调用环。装配层自身不实现业务，也不直接写任务表、用户任务表或触发队列；启动恢复是 golden 明确交给装配层 / 调度核心的例外，它仍通过账本与注册表的公开接口完成。`mcp --stdio` 的 `ShimProxy` 不 import 任何 hub 部件，只依赖 `ShimConfig` 与标准库，保证 shim 可以在 Agent 的独立进程里最小启动。

## 3. 设计结构

图中的箭头表示数据流，标注的是流过去的数据；返回数据沿原边反向流动，只画一次。分区按接口边界划分：装配与 CLI 区负责配置、构造、启停；MCP 传输与身份区负责 `mcp.sock`、hello 与连接绑定；lead 桥接区负责 `lead.sock` 与插件连接；运行部件区是 hub 的八个部件；worker 运行时区是被 hub 启动的 worker 运行时；用户与 lead 运行时区是用户、lead session 与 lead 注入插件。配置、SQLite、审计文件、两个 socket 文件、日志等公共资源画在分区之外。`Hub` 是组合根，只持有引用与生命周期状态，不画业务方法；shim 是 hub 外的独立进程，由 Agent 的 MCP 客户端拉起；worker 运行时是 hub 通过 SDK 启动的独立进程。

```mermaid
flowchart TB
    CFG["hub 配置（lead 运行时与 lead_id / worker profiles / 允许 workspace 根 / 权限 / 进程参数 / 凭据环境引用）"]
    DB["SQLite state/hub.db"]
    AF["审计文件 state/audit/"]
    MCP_SOCK["state/run/mcp.sock"]
    LEAD_SOCK["state/run/lead.sock"]
    LOG["state/logs/hub.log"]
    STATE["state/ 状态根目录"]

    subgraph Z_CLI["装配与 CLI 区"]
        CLI["main(argv)<br/>run / mcp --stdio"]
        BUILD["build<br/>构造部件与接线"]
        START["start<br/>按序启动、启动恢复与回滚"]
        STOP["stop<br/>反向关闭"]
        HUB["Hub<br/>部件引用 / 生命周期状态"]
    end

    subgraph Z_XPORT["MCP 传输与身份区"]
        SHIM["ShimProxy<br/>mcp --stdio 逐行转发"]
        SRV["McpSocketServer<br/>bind / accept / stop"]
        HELLO["handle_hello<br/>身份与角色校验"]
        BIND["bind_connection<br/>交付已绑定连接"]
    end

    subgraph Z_LBRIDGE["lead 桥接区"]
        LSRV["LeadSocketServer<br/>bind / accept / stop"]
        LHELLO["handle_lead_hello<br/>运行时 / lead_id / 协议版本校验"]
        LBIND["bind_plugin<br/>绑定唯一 lead 连接"]
    end

    subgraph Z_PARTS["运行部件区"]
        AUD["审计日志"]
        LED["任务账本"]
        REG["注册表"]
        PROC["worker 进程管理"]
        WAD["worker 适配器<br/>DSH / Claude"]
        LIA["LeadInjector"]
        SCH["调度核心"]
        MCP["MCP 工具面"]
    end

    subgraph Z_WORKER["worker 运行时（每个活跃 worker 一个进程）"]
        W["worker session"]
    end

    subgraph Z_EXT["用户与 lead 运行时"]
        U["用户"]
        LM["lead session"]
        LP["lead 注入插件"]
    end

    CLI -->|"config_path"| BUILD
    CLI -->|"run：start"| START
    CLI -->|"run：stop"| STOP
    CLI -->|"mcp --stdio"| SHIM
    CLI -->|"应用日志"| LOG
    CFG -->|"读取与校验"| BUILD
    CFG -->|"lead 运行时与 lead_id"| LHELLO
    CFG -->|"worker profiles / 允许根 / 权限 / 进程参数"| BUILD
    CFG -->|"worker profiles 视图"| MCP
    BUILD -->|"HubConfig"| HUB
    START -->|"置 running"| HUB
    STOP -->|"置 stopped"| HUB
    BUILD -->|"构造"| AUD
    BUILD -->|"构造"| LED
    BUILD -->|"构造"| REG
    BUILD -->|"构造"| PROC
    BUILD -->|"构造"| WAD
    BUILD -->|"构造"| LIA
    BUILD -->|"构造"| SCH
    BUILD -->|"构造"| MCP
    BUILD -->|"构造"| SRV
    BUILD -->|"构造"| LSRV
    START -->|"打开 / 启动"| AUD
    START -->|"打开"| LED
    START -->|"打开与启动复位"| REG
    START -->|"启动恢复：活动任务置 failed / 有会话 worker 置休眠"| LED
    START -->|"启动"| PROC
    START -->|"启动"| WAD
    START -->|"启动"| LIA
    START -->|"启动"| SCH
    START -->|"启动工具面"| MCP
    START -->|"启动监听"| SRV
    START -->|"启动监听"| LSRV
    START -->|"hub.start / hub.recover 审计"| AUD
    STOP -->|"关闭工具面"| MCP
    STOP -->|"关闭监听"| SRV
    STOP -->|"关闭监听"| LSRV
    STOP -->|"关闭"| SCH
    STOP -->|"关闭"| LIA
    STOP -->|"停止活跃 worker runtime"| WAD
    STOP -->|"关闭"| WAD
    STOP -->|"回收进程句柄"| PROC
    STOP -->|"关闭"| REG
    STOP -->|"关闭"| LED
    STOP -->|"flush 与关闭"| AUD
    STOP -->|"hub.stop 审计"| AUD
    U -->|"对话"| LM
    LM -->|"回复"| U
    LP -->|"原生注入并触发下一轮"| LM
    LM -->|"MCP 配置（用户运行时）"| SHIM
    W -->|"MCP shim（适配器注入配置）"| SHIM
    SHIM -->|"hub/hello 与 MCP 帧"| SRV
    SRV -->|"监听文件"| MCP_SOCK
    SRV -->|"解析 hello"| HELLO
    SRV -->|"已绑定连接 / 断开通知"| MCP
    HELLO -->|"查 worker"| REG
    HELLO -->|"写绑定"| BIND
    BIND -->|"已绑定身份"| MCP
    MCP -->|"agent.list 等"| REG
    MCP -->|"用户任务与任务"| LED
    MCP -->|"submit / cancel / release_agent"| SCH
    MCP -->|"pending / resolve"| WAD
    MCP -->|"emit(AuditRecord)"| AUD
    LP -->|"lead/hello(LeadHello)"| LSRV
    LSRV -->|"监听文件"| LEAD_SOCK
    LSRV -->|"解析 hello"| LHELLO
    LHELLO -->|"校验 lead 运行时与 lead_id"| CFG
    LHELLO -->|"写绑定"| LBIND
    LBIND -->|"唯一 lead 连接"| LIA
    LIA -->|"lead/inject(LeadInjection)"| LSRV
    LSRV -->|"lead/inject / LeadDelivery"| LP
    LSRV -->|"LeadHello / LeadDelivery"| LIA
    LIA -->|"notify_lead(LeadNotice) / 注入记录"| SCH
    SCH -->|"wake_task(TaskId, TaskView)"| MCP
    SCH -->|"占用 / 释放 / 休眠 / 离线"| REG
    SCH -->|"transition / 触发"| LED
    SCH -->|"open_worker / resume_worker / prompt / stop_worker"| WAD
    WAD -->|"SDK 拉起 / prompt / resume / stop"| W
    W -->|"SDK 事件 / 审批 / 提问"| WAD
    WAD -->|"on_round_finished / on_worker_idle / on_worker_lost / track_question / on_question_timeout"| SCH
    WAD -->|"进程槽位 / 进程登记 / 停止"| PROC
    PROC -->|"配额 / 超时 / 回收通知"| WAD
    WAD -->|"emit(AuditRecord)"| AUD
    LIA -->|"emit(AuditRecord)"| AUD
    SCH -->|"emit(AuditRecord)"| AUD
    REG -->|"emit(AuditRecord)"| AUD
    LED -->|"emit(AuditRecord)"| AUD
    PROC -->|"emit(AuditRecord)"| AUD
    DB -->|"位于"| STATE
    AF -->|"位于"| STATE
    MCP_SOCK -->|"位于"| STATE
    LEAD_SOCK -->|"位于"| STATE
    LOG -->|"位于"| STATE
    LED -->|"任务与用户任务"| DB
    REG -->|"agents"| DB
    AUD -->|"追加写入"| AF
```

函数清单：

| 函数 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `load_config(path)` | 读配置文件、读取环境 / `.env` 引用、应用默认值、归一化 | 配置文件路径 | `HubConfig` 或 `ConfigError` |
| `validate_config(raw)` | 校验 lead 运行时与 `lead_id`、worker profile、允许根、权限规则、进程参数与路径 | 原始 TOML 字典 | `HubConfig` 或 `ConfigError` |
| `resolve_worker_configs(config)` | 编译 worker profile 视图与适配器运行时配置，解析凭据环境变量引用 | `HubConfig` | 适配器配置映射与 profile 视图或 `ConfigError` |
| `build(config_path)` | 校验配置、构造部件与传输、接线，不启动 | 配置路径 | `Hub` |
| `recover_on_start(hub)` | 启动恢复：活动任务置 `failed` 并写触发；有会话 worker 置休眠；保留队列 | `Hub` | `RecoverySummary` 或 `StartupError` |
| `start(hub)` | 按序启动、执行启动恢复、启动监听、回滚 | `Hub` | `None` 或 `StartupError` |
| `stop(hub)` | 反向关闭、停止 worker runtime、清理 socket、刷审计 | `Hub` | `None` |
| `main(argv)` | 解析命令行并分发 | 参数列表 | 退出码 |
| `McpSocketServer.start()` | 建目录、处理残留、bind / chmod / listen | 无 | `None` 或 `StartupError` |
| `McpSocketServer.stop()` | 关监听、断连接、`unlink` | 无 | `None` |
| `McpSocketServer.handle_hello(record, hello)` | 校验 lead / worker 身份、角色与重试窗口 | 连接记录、`McpHello` | `HelloReply` |
| `McpSocketServer.bind_connection(record)` | 构造绑定身份并交给 MCP 工具面 | 已校验连接记录 | `None` |
| `LeadInjector.start()` / `stop()` | 启动 / 关闭内部 `LeadSocketServer` | 无 | `None` 或 `StartupError` |
| `LeadInjector.bind_plugin(hello)` | 校验并绑定唯一 lead 连接 | `LeadHello` | `Ack` |
| `LeadInjector.notify_lead(notice, meta)` | 渲染 `LeadInjection` 并经已绑定连接发 `lead/inject` | `LeadNotice`、`RequestMeta` | `LeadDelivery` |
| `LeadSocketServer.handle_hello(record, hello)` | 校验 lead 运行时、`lead_id`、协议版本与唯一连接（内部） | `LeadConnectionRecord`、`LeadHello` | `Ack` |
| `LeadSocketServer.request_inject(injection)` | 经已绑定连接发 `lead/inject` 并等待 `LeadDelivery`（内部） | `LeadInjection` | `LeadDelivery` |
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
| `startup_timeout_s` | `int` | 启动阶段（恢复、监听与适配器就绪）的等待上限 | `30` |
| `hibernate_grace_s` | `int` | 调度核心回收 / 休眠 worker runtime 前的宽限秒数 | `30` |
| `lead` | `LeadInjectorConfig` | lead 注入监听路径、运行时、逻辑身份、协议版本与注入超时 | 无 |
| `worker_profiles` | `tuple[WorkerProfileConfig, ...]` | hub 配置定义的 worker 画像与运行时配置 | `()` |
| `allowed_workspace_roots` | `tuple[str, ...]` | 允许连接的 workspace 绝对根目录 | 无 |
| `permissions` | `PermissionConfig` | 权限规则与待决策超时 | 无 |
| `process` | `ProcessConfig` | 进程上限、回收宽限与超时参数 | 无 |

### 4.2 LeadInjectorConfig

装配层交给 `LeadInjector`（及其内部 `LeadSocketServer`）的配置；决定监听路径、校验哪种 lead 注入插件与哪个逻辑 `lead_id`。DSH 插件要注入的目标 `session_id` 在插件自己的配置里，不在 hub 配置里。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `socket_path` | `str` | `lead.sock` 绝对路径；由 `state_dir` 推导 | `"state/run/lead.sock"` |
| `lead_runtime` | `RuntimeKind` | lead 注入插件与 lead 会话所属运行时：`dsh` / `claude` | 无 |
| `lead_id` | `str` | 逻辑 lead 身份；`lead/hello` 与 lead MCP `hub/hello` 都必须匹配 | 无 |
| `protocol_version` | `int` | hub 接受的 lead 桥接协议版本 | `1` |
| `inject_timeout_s` | `int` | 一次 `lead/inject` 等待 `LeadDelivery` 的超时秒数；超时按 `unavailable` 处理 | `10` |
| `line_max_bytes` | `int` | `lead.sock` 单行 JSON 帧的字节上限 | `1048576` |

### 4.3 WorkerProfileConfig

worker profile 的完整配置：金标 `WorkerProfile`（名称、运行时、能力、工具、权限）加上同一 profile 的运行时配置与凭据环境变量引用。`agent.list` 只展示金标视图；运行时配置只交给对应 worker 适配器。`resolve_worker_configs` 把它编译成按 `ProfileName` 的 `WorkerRuntimeConfig` 映射（`profile` / `runtime` / `dsh` / `claude` / `env_refs`），注入 `WorkerAdapterRouter`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `name` | `ProfileName` | profile 名；lead 点名、hub 交给 worker 适配器时用 | 无 |
| `runtime` | `RuntimeKind` | 该 profile 的 worker 运行时类型 | 无 |
| `capabilities` | `tuple[Capability, ...]` | 能力标签；供 lead 选人与调度校验 | `()` |
| `tools` | `tuple[str, ...]` | 该 profile 的工具名；由对应 worker 适配器映射到 DSH preset 或 Claude SDK 选项 | `()` |
| `permissions` | `tuple[str, ...]` | 该 profile 的权限标签；由 hub 权限规则与运行时配置共同执行 | `()` |
| `dsh` | `DshOptions \| None` | DSH 运行时选项：preset、模型、工具、权限与附加启动选项；契约见 [runtime_adapters.md](runtime_adapters.md) 4.2，Claude profile 为空 | `None` |
| `claude` | `ClaudeOptions \| None` | Claude Agent SDK 选项：agent 定义、模型、工具、权限与 `sdk_options`；契约见 [runtime_adapters.md](runtime_adapters.md) 4.3，DSH profile 为空 | `None` |
| `env_refs` | `tuple[str, ...]` | 凭据环境变量名；值从 hub 环境或 `.env` 读取，仅转发引用 | `()` |

同一个 profile 可对应多个 worker 会话；hub 为每个会话分配独立的 `agent_id` 并登记。profile 只决定能力与运行时配置，不固定 workspace；workspace 由 `task.assign` 传入并在会话创建后绑定。worker profile 不在 SQLite 建表，也不出现在 `agent.list` 的运行时字段里。

### 4.4 凭据环境变量引用

worker profile 的 `env_refs`（对应 `WorkerRuntimeConfig.env_refs`）只保存环境变量名；值在 `build` 时从 hub 环境或 `.env` 读取并仅保存在内存，由 worker 适配器注入到对应 worker runtime，不写日志、审计、任务或 SQLite。引用的变量缺失时启动 / 恢复失败，不静默降级。lead runtime 的凭据由用户自己的运行时管理。

### 4.5 PermissionConfig

从 hub 配置归一化出的权限规则；由装配层注入 `PendingDecisionLayer`（两个 worker 适配器共享的待决策层），装配层自己不裁决。硬性拒绝清单固定，配置只能加严。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `allow_rules` | `tuple[str, ...]` | 规则放行的工具、路径前缀或命令前缀 | `()` |
| `deny_rules` | `tuple[str, ...]` | 配置追加的硬性拒绝项；不能删除或放宽固定清单 | `()` |
| `lead_autonomy` | `tuple[str, ...]` | lead 可自行放行的类别，如 `read_paths`、`workspace_write`、`run_tests` | `()` |
| `timeout_s` | `int` | 从升级为待决策起算的超时，到点按拒绝处理 | `180` |
| `pending_max` | `int` | 每个 worker 同时挂起的待决策上限 | `8` |
| `allow_always_max` | `int` | 每个 worker 会话记录的 `allow_always` 条数上限 | `32` |

### 4.6 ProcessConfig

`WorkerProcessManager`（worker 进程管理）的运行参数；由装配层注入 `WorkerProcessManager`，其中 `start_timeout_s` / `resume_timeout_s` / `stop_timeout_s` 与 `WorkerAdapterConfig` 的同名超时共享同一份配置值。休眠回收宽限 `hibernate_grace_s` 属于调度核心，不在这里；具体如何执行见 [process_manager.md](process_manager.md)。pid 戳目录默认 `state/run/agents`（目录 0700 / 文件 0600）。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `max_processes` | `int` | 全局存活 worker runtime 进程上限；超限 `start` / `resume` 返回 `unavailable`，不驱逐其他 worker | `32` |
| `start_timeout_s` | `int` | 等待 driver `launch` 返回会话与进程标识的上限；与适配器同名超时共享配置值 | `30` |
| `resume_timeout_s` | `int` | 等待 driver `resume` 返回的上限；与适配器同名超时共享配置值 | `30` |
| `stop_timeout_s` | `int` | 等待进程退出与会话落盘确认的上限；与适配器同名超时共享配置值 | `5` |
| `sweep_grace_s` | `int` | 孤儿清理时 `SIGTERM` 后等待再 `SIGKILL` 的宽限 | `5` |
| `pid_dir` | `str` | pid 戳目录，默认位于状态目录的 `run/` 下 | `"state/run/agents"` |

### 4.7 McpHello

shim 连上 socket 后发送的第一条请求参数；不是 MCP 工具。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `str` | lead 为配置中的 `lead_id`，worker 为注册表中的在册名字 | 无 |
| `role` | `str` | `lead` 或 `worker`；请求参数里的 `actor` / `role` 不参与身份判定 | 无 |
| `client` | `str` | 可选诊断名，如 `dsh/1.2`；不参与授权 | `""` |

### 4.8 McpShimConfig

worker 适配器在启动 / 恢复 worker runtime 时注入的 MCP shim 模板；适配器每次 open / resume 再补 `--socket`、`--agent-id`、`--role worker`。DSH 进 per-launch patch，Claude 进 per-session `mcp_servers`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `socket_path` | `str` | 要连的 `mcp.sock`，取 `HubConfig.mcp_socket` | 无 |
| `argv_prefix` | `tuple[str, ...]` | shim 启动前缀，如 `("alpaca_agent_hub", "mcp", "--stdio")` | 无 |

### 4.9 ShimConfig

`mcp --stdio` 进程的启动配置；来自用户 / 适配器注入的环境变量、命令行覆盖与默认值。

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

### 4.10 Hub

组合根；只持有引用与生命周期状态，不持有业务状态。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `config` | `HubConfig` | 配置快照 | 无 |
| `audit` | `AuditLog` | 审计日志部件 | 无 |
| `ledger` | `TaskLedger` | 任务账本部件 | 无 |
| `registry` | `Registry` | 注册表部件 | 无 |
| `process_manager` | `WorkerProcessManager` | worker 进程管理部件 | 无 |
| `worker_adapter_router` | `WorkerAdapterRouter` | 按 `RuntimeKind` 路由到 `DshWorkerAdapter` / `ClaudeWorkerAdapter` 的适配器入口 | 无 |
| `lead_injector` | `LeadInjector` | hub 侧 LeadInjector（内含 `LeadSocketServer`） | 无 |
| `scheduler` | `Scheduler` | 调度核心部件 | 无 |
| `mcp_tool_surface` | `McpToolSurface` | MCP 工具面部件 | 无 |
| `mcp_transport` | `McpSocketServer` | MCP 传输监听器 | 无 |
| `state` | `str` | `building` / `running` / `stopping` / `stopped` / `failed` | `"building"` |
| `shutdown_reason` | `str \| None` | `operator` / `signal` / `startup_failed` | `None` |
| `shutdown_failures` | `tuple[str, ...]` | 关闭阶段的失败摘要，供 `run` 决定退出码 | `()` |

### 4.11 ConnectionRecord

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

### 4.12 HelloReply

`handle_hello` 的返回；成功时 shim 进入转发，失败时按 `retryable` 决定是否重试。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 是否绑定成功 | 无 |
| `agent_id` | `str \| None` | 成功时回显身份 | `None` |
| `role` | `str \| None` | 成功时回显角色 | `None` |
| `error` | `ErrorEnvelope \| None` | 失败时的 `denied` / `unavailable` | `None` |
| `retry_after_ms` | `int \| None` | 仅 `unavailable` 给，默认 `50` | `None` |
| `retryable` | `bool` | 是否允许 shim 重试 | `False` |

### 4.13 LeadConnectionRecord

`LeadInjector` 内部 `LeadSocketServer` 的一条 lead 插件连接记录；不登记进注册表，不参与 `agent.list`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `conn_id` | `str` | 连接编号，日志与审计用 | 无 |
| `peer_uid` | `int \| None` | `SO_PEERCRED` 的 uid；非 Linux 为 `None` | `None` |
| `runtime` | `RuntimeKind \| None` | hello 通过后的 lead 运行时 | `None` |
| `lead_id` | `str \| None` | hello 通过后的逻辑 lead 身份 | `None` |
| `state` | `str` | `connected` / `hello_pending` / `bound` / `closed` | `"connected"` |
| `hello_deadline` | `Timestamp` | 连接建立后等待 `lead/hello` 的截止时间 | 无 |
| `bound_at` | `Timestamp \| None` | hello 通过时间 | `None` |

## 5. 存储 / 状态 / 协议契约

### 5.1 配置文件与校验

配置文件路径由 `run --config PATH` 传入；具体文件名与键名属于 low design，本文用下面的示意 schema，不把某个文件路径写成仓库既定事实。配置描述 hub 自身、lead 绑定、worker profile、允许的 workspace 根、权限规则与进程参数；密钥只引用环境变量名。

```toml
[hub]
state_dir = "state"
mcp_socket = "state/run/mcp.sock"
lead_socket = "state/run/lead.sock"
log_level = "info"
shutdown_grace_s = 10
hibernate_grace_s = 30
startup_timeout_s = 30

[lead]
runtime = "dsh"              # dsh 或 claude
lead_id = "main"             # 唯一可接受的逻辑 lead 身份

[permissions]
allow_rules = []             # 规则放行
deny_rules = []              # 硬性拒绝；只能加严
lead_autonomy = []           # 可由 lead 自治答复
timeout_s = 180              # 权限 / 原生提问待决策超时
pending_max = 8              # 每个 worker 同时挂起的待决策上限
allow_always_max = 32        # 每个 worker 会话的 allow_always 记录上限

[process]
max_processes = 32
start_timeout_s = 30
resume_timeout_s = 30
stop_timeout_s = 5
sweep_grace_s = 5
pid_dir = "state/run/agents"

[workspace]
allowed_roots = ["/srv/work"]  # workspace 必须落在这些绝对根目录下

[[worker_profiles]]
name = "dsh-worker"
runtime = "dsh"
capabilities = ["python", "docs"]
tools = []
permissions = []
env_refs = ["DEEPSEEK_API_KEY"]

[worker_profiles.dsh]
preset = "worker"
model = "deepseek-chat"
permissions = []
tools = []

[[worker_profiles]]
name = "claude-worker"
runtime = "claude"
capabilities = ["python", "review"]
tools = []
permissions = []
env_refs = ["ANTHROPIC_API_KEY"]

[worker_profiles.claude]
agent = "reviewer"
model = "claude-sonnet-4"
permissions = []
sdk_options = {}
```

校验规则：

| 检查项 | 规则 | 失败表现 |
| --- | --- | --- |
| 文件与 TOML | 文件可读、TOML 可解析、只接受 schema 允许的键 | `ConfigError`，退出 2 |
| lead 绑定 | `lead.runtime` 是 `dsh` / `claude`；恰好一个非空字符串 `lead.lead_id`；它匹配 lead MCP 的 `hub/hello` 与 `lead.sock` 的 `LeadHello`；`lead_socket` 与 `mcp_socket` 不同 | `ConfigError`，退出 2 |
| worker profile | 至少可配置多个；`name` 非空且唯一；`runtime` 合法；能力 / 工具 / 权限去重排序；DSH profile 的 `dsh` 与 Claude profile 的 `claude` 不能同时为空或同时出现；两者的键名与类型由对应适配器校验 | `ConfigError`，退出 2 |
| 凭据引用 | `env_refs` 的每一项必须是非空环境变量名；不接受密钥字面量字段；`build` 时每个名字必须能在 hub 环境或 `.env` 中找到，缺失即报错 | `ConfigError`，退出 2 |
| 允许的 workspace 根 | `allowed_roots` 至少一项；每项为绝对路径、去重、规范化；不允许以允许根之外的路径冒充 | `ConfigError`，退出 2 |
| 权限规则 | `allow_rules` / `deny_rules` / `lead_autonomy` 去重排序；`deny_rules` 覆盖 `allow_rules`；`timeout_s` 为正整数；`pending_max` / `allow_always_max` 为非负整数 | `ConfigError`，退出 2 |
| 进程与启动参数 | `max_processes`、`start_timeout_s`、`resume_timeout_s`、`stop_timeout_s`、`sweep_grace_s` 为正整数（`sweep_grace_s` 可为 `0`）；`pid_dir` 为绝对或相对状态目录的合法路径；`hibernate_grace_s` 为非负整数；`startup_timeout_s` 为正整数 | `ConfigError`，退出 2 |
| 路径 | `state_dir` 可创建可写；两个 socket 默认位于状态目录的 `run/` 下；Unix socket 路径不超过 100 B；`hub_db_path` 与 `audit_dir` 不同；`mcp_socket` 与 `lead_socket` 不同 | `ConfigError`，退出 2 |
| 传输 | 不接受额外的传输或部署类键；本期只有本机 Unix socket | `ConfigError`，退出 2 |
| 未知字段 | 未在 schema 中的键一律报错，不静默忽略，避免旧启动配置被误当成有效配置 | `ConfigError`，退出 2 |

配置校验在 `build` 阶段完成，早于任何目录创建、socket 打开与部件启动。凭据引用的解析也在 `build` 完成；密钥值只保留在进程内存中，随适配器注入 worker runtime，不进入日志、审计、任务或 SQLite。配置错误不写审计，因为审计此时尚未打开；错误信息只写 stderr。

### 5.2 配置到组件的映射

| 配置来源 | 目标 | 映射 | 说明 |
| --- | --- | --- | --- |
| `state_dir` | 审计 / 账本 / 注册表 / 传输 / 日志的默认路径 | 先绝对化，再交给各部件 | 部件不再各自解析相对路径。 |
| `hub_db_path` | 任务账本与注册表 | 绝对路径 | 两者按 [datatype.md](../datatype.md) 共用同一 SQLite 文件与打开、校验流程；本期不做 schema 迁移。 |
| `audit_dir` | 审计日志 | 绝对路径 | 与 SQLite 分开落盘；JSON Lines 与哈希链由审计日志负责。 |
| `mcp_socket` | `McpSocketServer` 与 `McpShimConfig.socket_path` | 绝对路径 | worker runtime 的 MCP shim 与 lead 的用户 MCP 配置指向同一路径；适配器补充 `--socket`。 |
| `lead_socket` | `LeadInjectorConfig.socket_path`（`LeadInjector` 内部 `LeadSocketServer`） | 绝对路径 | lead 注入插件按自己的配置连接这个路径；hub 不向插件下发路径。 |
| `lead.runtime` / `lead.lead_id` | `LeadInjectorConfig`、`LeadInjector` 与 `McpSocketServer` | `lead_runtime` / `lead_id` | lead MCP 的 `agent_id` = `lead_id`；`lead/hello` 校验运行时与 `lead_id`；lead 不登记。 |
| `allowed_workspace_roots` | 调度核心与 MCP 工具面 | 规范化绝对路径元组 | `task.assign` 用它校验 workspace；worker 适配器收到校验后的 workspace 作为 SDK 工作目录。 |
| `permissions` | `PendingDecisionLayer`（两个 worker 适配器共享） | `PermissionConfig` | 规则判定与四档处理由待决策层执行；装配层不裁决。 |
| `permissions.timeout_s` | `PendingDecisionLayer` | 超时秒数 | 超时按拒绝处理，经 `on_question_timeout` 回调调度核心并结束 worker runtime。 |
| `process` | `WorkerProcessManager` 与 `WorkerAdapterRouter` | `ProcessConfig` | 进程上限、启动 / 恢复 / 停止 / 孤儿清理参数；`start_timeout_s` / `resume_timeout_s` / `stop_timeout_s` 与适配器同名超时共享配置值；`pid_dir` 默认 `state/run/agents`。 |
| `hibernate_grace_s` | 调度核心 | 调度核心回收 / 休眠宽限 | 不是进程管理参数；由调度核心计时，从占用释放开始。 |
| worker profile 视图 | MCP 工具面 | `WorkerProfile` 元组 | `agent.list` 的 `profiles` 来自 hub 配置；只含名称、运行时、能力、工具、权限。 |
| worker profile 运行时配置 | `WorkerAdapterRouter` | 按 `name` 的 `WorkerRuntimeConfig` 映射（`profile` / `runtime` / `dsh` / `claude` / `env_refs`） | 只交给对应适配器；不进 MCP 返回、不落 SQLite、不写审计。 |
| 适配器启动配置 | `WorkerAdapterRouter` | `WorkerAdapterConfig`：`profiles`（上面的映射）、`mcp_shim`、`permissions`、`start_timeout_s` / `resume_timeout_s` / `stop_timeout_s` / `prompt_submit_timeout_s` / `turn_timeout_s` | 前三项与 `ProcessConfig` 同名超时共享配置值；`prompt_submit_timeout_s` / `turn_timeout_s` 取 [runtime_adapters.md](runtime_adapters.md) 4.5 的默认值，若 hub 配置需要覆盖则作为 schema 可选项（见 13.2 Q3）。 |
| `lead` 的注入超时 | `LeadInjector` | `inject_timeout_s` | `lead/inject` 等待回执的上限；超时按 `unavailable`。 |
| `log_level` / `log_dir` | 应用日志 | CLI 参数 > 环境变量 > 配置 > `info` | 见 5.9。 |
| `shutdown_grace_s` | `stop` 的总宽限 | 传给各部件关闭等待 | 不是单个 worker runtime 的停止超时；后者由 `stop_timeout_s` 控制。 |

`ProcessConfig` 的 `start_timeout_s` / `resume_timeout_s` / `stop_timeout_s` 与 `WorkerAdapterConfig` 的同名超时共享同一份配置值；`prompt_submit_timeout_s` / `turn_timeout_s` 只属于适配器。`hibernate_grace_s` 由调度核心计时，不由进程管理持有。

### 5.3 构造与接线

`build` 只做构造与接线，不启动线程、不打开 socket、不连接 lead 插件、不拉起 worker runtime、不连接 DSH / Claude SDK。接线清单：

| 回调 / 接口 | 装配层如何接 | 提供方 | 消费方 | 时机与说明 |
| --- | --- | --- | --- | --- |
| `wake_task(task_id, view)` | 注入调度核心依赖 | MCP 工具面 | 调度核心 | 调度核心在任务终态、取消或状态变化后调用；唤醒 `task.wait`；不是 MCP 工具。 |
| `on_round_finished(outcome)` | 注入 `WorkerAdapterRouter` / 两个适配器回调 | 调度核心 | worker 适配器 | worker 轮次结束时调用；轮次结束不等于任务完成，调度核心按任务状态处理。 |
| `on_worker_idle(agent_id, idle_at)` | 注入 `WorkerAdapterRouter` / 两个适配器回调 | 调度核心 | worker 适配器 | 轮次空闲且无新任务时由适配器上报（`ProcessEventSink.on_idle` 转换）；调度核心按 `hibernate_grace_s` 请求回收。 |
| `on_worker_lost(agent_id, reason, recoverable)` | 注入 `WorkerAdapterRouter` / 两个适配器回调 | 调度核心 | worker 适配器 | runtime 进程 / 会话丢失时调用（`ProcessEventSink.on_lost` 转换）；调度核心置休眠或 offline，活动任务置 failed 并写触发。 |
| `track_question(ask, task_id, agent_id, session_id, trace_id)` | 注入 worker 适配器 / `PendingDecisionLayer` 回调 | 调度核心 | worker 适配器 | 权限或原生提问升级为待决策时调用；调度核心写 `awaiting_decision` 触发。 |
| `on_question_timeout(question_id)` | 注入 worker 适配器 / `PendingDecisionLayer` 回调 | 调度核心 | worker 适配器 | 待决策超时后由调度核心收敛，结束 worker runtime、任务置 `blocked`。 |
| `notify_lead(notice, meta)` | 注入调度核心依赖 | LeadInjector | 调度核心 | 调度核心按 `lead_triggers.seq` 调用；返回 `LeadDelivery`。 |
| 权限规则 | 注入 `PendingDecisionLayer` | 装配层 | `PendingDecisionLayer` | 在 SDK 审批 / 权限回调时按 `PermissionConfig` 放行、拒绝或升级；装配层不裁决。 |
| worker profile 运行时配置 | 注入 `WorkerAdapterRouter` | 装配层 | `WorkerAdapterRouter` | 按 `ProfileName` 提供 `WorkerRuntimeConfig`：模型、DSH preset、Claude SDK 选项与 `env_refs`；密钥值只在内存。 |
| 进程 / 回收参数 | 注入 `WorkerProcessManager` 与调度核心 | 装配层 | `WorkerProcessManager`、调度核心 | 进程上限、回收宽限期、启动 / 恢复 / 停止 / 孤儿清理。 |
| 进程驱动与事件 sink | 注入 `WorkerProcessManager` | 装配层 / 两个适配器 | `WorkerProcessManager` | 每个适配器提供 `RuntimeProcessDriver`（SDK 启动 / 恢复 / 停止）；`ProcessEventSink` 输出 `on_idle` / `on_lost` 给适配器。 |
| 允许的 workspace 根 | 注入调度核心与 MCP 工具面 | 装配层 | 调度核心、MCP 工具面 | MCP 工具面在 `task.assign` 校验；调度核心再次校验会话 workspace。 |
| worker 查询 | 注入 `McpSocketServer` | 注册表 | MCP 传输 | `handle_hello` 用查询校验 worker 是否在册；lead 用配置中的 `lead_id` 校验。 |
| lead 绑定校验 | 注入 `LeadInjector` 与内部 `LeadSocketServer` | 装配层 | LeadInjector | `LeadHello` 的 runtime / `lead_id` / 协议版本与唯一连接校验；插件连接时调 `bind_plugin`。 |
| 连接交付与断开通知 | 注入 `McpSocketServer` | MCP 工具面 | MCP 传输 | 已绑定身份交给工具面；断开时工具面清理该身份的挂起等待，不把 worker 标 offline。 |
| 审计 logger | 注入全部部件 | 审计日志 | 全部部件 | 各部件自己写业务审计；装配层只写 `hub.*` 与传输层 `mcp.*`。 |

接线纪律：只有装配层 import 各部件；部件之间通过 [top_design.md](../top_design.md) 第 7 节的接口与本节注入的回调通信，不反向 import 装配层。`build` 不解析凭据以外的东西到运行连接，也不拉起 worker runtime；worker runtime 在调度核心 `dispatch` 或恢复时由 worker 适配器按需启动，lead 注入插件由用户运行时启动后异步连接 `lead.sock`。

### 5.4 启动顺序、回滚与就绪

`start` 的顺序与理由：

| 步骤 | 动作 | 理由 | 失败处理 |
| --- | --- | --- | --- |
| 1 | 打开审计日志：建目录、拿写者锁、做打开校验 | 审计是唯一不可丢的记录；打开失败后续都无意义 | 无已启动部件，直接抛 `StartupError`，退出 2 |
| 2 | 打开任务账本：打开 `state/hub.db`、校验 schema 版本、建表与索引、`quick_check` | 账本是状态权威；schema 不认或库损坏时拒绝启动 | 关闭审计，抛 `StartupError` |
| 3 | 打开注册表：使用同一共享数据库 | 注册表与账本共用一套打开流程 | 关闭账本与审计，抛 `StartupError` |
| 4 | 启动恢复：把上一运行 `running` / `blocked` 任务置 `failed` 并写 lead 触发；把有 `session_id` 的 worker 置 `idle` + `hibernated=true`、清空 `current_task`；`offline` 行保持；`queued` 任务不自动派发；未投递触发保留 | 重启后不自动恢复在途任务与进程；保留会话与触发供 lead 后续点名 | 关闭注册表、账本与审计，抛 `StartupError` |
| 5 | 启动 `WorkerProcessManager`（调用 `sweep_orphans()` 回收上一代残留进程）、`WorkerAdapterRouter`（构造 DSH / Claude 适配器）与 `LeadInjector`：注入 `ProcessConfig`、`WorkerRuntimeConfig` 映射、`PermissionConfig`、`McpShimConfig`、`RuntimeProcessDriver`、`ProcessEventSink` 与 `LeadInjectorConfig`；不拉起任何 worker runtime；不创建或连接 lead session | 后续调度核心与 MCP 工具面都要通过适配器工作；worker 在 dispatch / 恢复时按需启动 | 调 `WorkerProcessManager.shutdown_all()`、关闭适配器与 LeadInjector、注册表、账本与审计，抛 `StartupError` |
| 6 | 启动调度核心：建空队列与定时器表，接入回调 | 调度核心开放 `submit` 前必须已有账本、注册表、适配器与进程管理；重启后不自动重派 | 关闭适配器 / 进程管理、注册表、账本与审计，抛 `StartupError` |
| 7 | 启动 MCP 工具面与 lead 桥接服务：工具面与 11 个工具就绪；启动 `McpSocketServer` 监听（建 `state/run` 目录 `0700`、处理残留、bind、`chmod 0600`、listen）；启动 `LeadInjector` 内部的 `LeadSocketServer` 监听（同目录、同权限处理） | MCP 与 lead 桥接都最后开放输入；监听放在最后，保证第一帧进来时工具面与适配器已就绪 | 关闭调度核心、适配器 / 进程管理、注册表、账本与审计；删除本进程创建的 socket；抛 `StartupError` |
| 8 | 写 `hub.start` 审计、置 `Hub.state = "running"`、记录启动信息 | 生命周期留痕；报告只含路径、顺序与耗时 | 生命周期审计投递失败只记应用日志，不回滚已就绪的 hub |

**启动恢复**：第 4 步由 `recover_on_start(hub)` 执行，只调用账本与注册表的公开接口：

1. **活动任务置失败**：读取上一运行仍为 `running` / `blocked` 的任务，经账本 `transition` 置 `failed`（原因写 `hub_restart`），占用释放；若所属用户任务仍为 `open`，经 `append_lead_trigger` 写一条 `task_failed` 触发。触发按 `seq` 排在已有的未投递触发之后。
2. **有会话 worker 置休眠**：有 `session_id` 的 worker 行置 `idle`、`hibernated = true`、清空 `current_task`；保留 `profile`、`runtime`、`workspace` 与 `session_id`；`offline` 行保持。不自动恢复或重新附加 runtime 进程。
3. **保留而非重派**：`queued` 任务留在队列，不自动派发；未投递的 lead 触发留在 `lead_triggers`，等 lead 注入插件连接后继续投递。
4. **不碰 lead**：不创建、不连接、不关闭 lead session；不尝试启动 lead 注入插件。

**回滚**：`start` 用局部 `started` 列表记录已成功步骤；任一步抛错时：

1. 置 `Hub.state = "failed"`，按 `started` 的逆序调用对应关闭方法，每一步都捕获异常继续回滚。
2. 停止启动阶段可能已经拉起的 worker runtime（正常启动流程不会拉起；若适配器启动过程中做了准备也一并释放），保留会话。
3. 只删除本进程创建的 `mcp.sock` 与 `lead.sock`；不删路径上原有的普通文件。
4. `audit.flush()` 尽力执行；审计此时可能已关闭，失败只记应用日志。
5. 抛 `StartupError`，携带 `component`、`cause`、`started` 与 `rollback_ok`，供 `main` 映射退出码。`StartupError` 只在进程内传递，不跨进程。

**就绪判据**：`start` 返回即 `Hub.state = "running"`，`mcp.sock` 与 `lead.sock` 都已 `listen`，启动恢复已完成，工具面与 `wake_task` / worker 适配器回调 / `notify_lead` 已接好，调度核心允许 `submit`。此时通常还没有 worker 进程；worker runtime 由后续 `task.assign` 经调度核心 dispatch 触发适配器按需启动，或 lead 点名休眠 worker 时恢复。hub 不创建 lead session，也不在启动时自动建立或恢复任何 worker 会话。

### 5.5 关闭顺序与幂等

`stop` 的顺序是启动的逆序，先断输入、再停生产者、然后结束 worker runtime，最后停状态：

| 步骤 | 动作 | 理由 | 失败处理 |
| --- | --- | --- | --- |
| 1 | 置 `Hub.state = "stopping"`，记录 `shutdown_reason`，拒绝新任务、新连接、新等待者与新 worker 启动 | 让新调用快速返回 `unavailable`，让等待者退出 | 无 |
| 2 | 关闭 MCP 工具面与传输：关 listener、对连接发 EOF、断全部 shim、`unlink` 本进程创建的 `mcp.sock` | 先断 MCP 输入；工具面随后不再收到新调用 | 记录失败，继续 |
| 3 | 关闭 `LeadInjector` 的内部 `LeadSocketServer`：关 listener、断 lead 插件连接、`unlink` 本进程创建的 `lead.sock` | 不再接收插件握手与回执；未投递触发保留在账本 | 记录失败，继续 |
| 4 | 关闭调度核心：停定时器、清 `task.wait` 等待项、不再派发、不再发起回收 | 调度核心是最后的生产者；此时没有新任务 | 记录失败，继续 |
| 5 | 关闭 LeadInjector：停止渲染与投递，释放待投递引用 | 不再有新的 `notify_lead`；未投递触发留在 `lead_triggers` | 记录失败，继续 |
| 6 | 停止活跃 worker runtime：经 `WorkerAdapterRouter` 调 `stop_worker`（内部转 `WorkerProcessManager.stop`），等待进程退出与会话落盘（受 `stop_timeout_s` 约束） | worker runtime 由 hub 拉起，关闭时必须回收；会话保留供下次恢复，不删除会话存储 | 单个 worker 停止失败记日志，继续；超时记入失败摘要 |
| 7 | 关闭 `WorkerAdapterRouter` 并调 `WorkerProcessManager.shutdown_all()`：回收全部进程句柄、停止监督与回收定时器 | 进程管理是 worker runtime 的最后所有者；此时已没有活跃 worker | 记录失败，继续 |
| 8 | 关闭注册表：释放引用，不写 `offline` | 注册表是当前运行期状态；下次启动由启动恢复按 5.4 第 4 步统一处理 | 无 |
| 9 | 关闭任务账本：关闭 `state/hub.db` 连接 | 账面数据在关闭前已提交；不丢未落盘进度 | 记录失败，继续 |
| 10 | 写 `hub.stop`、`audit.flush()`、关闭审计 | 最后一个停，保证前面的收尾都有落点 | 失败写 stderr 并记入 `shutdown_failures` |
| 11 | 关闭日志 handler，置 `Hub.state = "stopped"` | 释放文件句柄 | 无 |

`stop` 幂等：`state` 已是 `stopping` / `stopped` 时直接返回；并发请求等待同一个关闭完成。`stop` 不因单个部件失败而中断；返回前把失败项聚合到 `Hub.shutdown_failures`，`run` 在有关键失败（审计 flush 失败、任一 socket 未清理、worker runtime 未在时限内停掉或关键部件关闭抛未预期异常）时退出 6，否则退出 0。第二次信号跳过剩余宽限，仍尽力刷审计并仍然尝试停止 worker runtime；不直接强杀进程。关闭不关闭 lead session，也不删除 worker 会话存储。

### 5.6 MCP Unix socket 协议

**路径与权限**：`mcp_socket` 默认 `state_dir/run/mcp.sock`；父目录 `0700`，socket 文件 `0600`。路径长度不超过 100 B（Unix domain socket 的 108 B 上限留余量）。socket 文件同时是单实例锁：同一路径只允许一个 hub 监听。本期不开 TCP 端口，也不监听其他传输。`lead_socket` 的目录与权限要求相同，见 5.10 与 7.7。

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
| lead 连接 | `agent_id` 等于配置中的 `lead_id`，且 `role = "lead"` | 成功绑定；lead 不登记 | 成功绑定；不进入注册表，不出现在 `agent.list` |
| worker 连接 | `agent_id` 在注册表中且 `role = "worker"` | 成功绑定 | 成功绑定；断开与关闭由 worker 适配器 / 注册表生命周期另行处理 |
| worker 尚未登记、在重试窗口内 | 注册表查不到该 `agent_id` | `unavailable`，`retry_after_ms = 50`，`retryable = true` | 保持连接可重试；shim 等待后重发 hello |
| worker 尚未登记、超出重试窗口 | 重试预算耗尽 | `unavailable`，`retryable = false` | shim 停止重试并按 5.8 退出 3 |
| 角色与身份不匹配 | `role` 不是 `lead` / `worker`，或 lead 身份不匹配 | `denied` | 关闭连接；worker 未登记按上面的重试行处理 |
| hello 结构错误、重复 hello、hello 前出现别的帧 | 缺少必填字段、类型不对、字段非法、次序不对 | JSON-RPC `-32602`（不新增业务错误码） | 关闭连接 |
| uid 不符 | Linux 上 `SO_PEERCRED` 与 hub 不是同一 uid | `denied` | 关闭连接；非 Linux 无 `SO_PEERCRED` 时退回文件权限并记一条「未校验对端 uid」警告 |
| 未 hello 超时 | 连接建立后 5 秒内没有 hello | 关闭连接 | 释放连接记录 |
| 同一身份多条连接 | 本期没有全局连接上限，也不在接口契约中限定单身份单连接 | 各自绑定；并发语义留给 low design | 见 13.2 Q6 |

**绑定后**：`bind_connection` 把已通过校验的 `(agent_id, role)` 移交 MCP 工具面；请求参数里的 `actor` / `agent_id` 一律忽略并记审计，`role` 只来自 hello。传输层不持有 worker 的 `session_id`：worker 的 `session_id` 由 worker 适配器与注册表维护，身份归因用 `agent_id` + `trace_id`。连接断开时，`McpSocketServer` 通知 MCP 工具面清理该身份的挂起 `task.wait` 与长轮询；装配层**不**把 MCP 断开当成 worker 离线，离线由 worker 适配器 `on_worker_lost` / 启动恢复判定。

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

**身份与输出纪律**：worker 的 `agent_id` 与 `role = "worker"` 由 worker 适配器在启动 / 恢复时注入 shim 配置；lead 的 `agent_id`（= 配置 `lead_id`）与 `role = "lead"` 由用户运行时的 MCP 配置注入。shim 不把环境变量值打印到 stderr；hub 的审计只记 `agent_id` / `role` / `client`，不记环境变量值。shim 的 stdout 是 MCP 帧，任何日志、版本号、异常栈都不能写进去；否则 Agent 的 MCP 客户端会把日志当帧解析。

本期不自动重连：hub 重启或 socket 断开后，shim 退出，worker 的工具调用失败；后续恢复由 worker 适配器重新拉起 runtime / 重新注入 shim，或由用户重新打开 lead。重连与退避属于 [proposal.md](../proposal.md) 的容灾能力。

### 5.8 CLI 子命令与退出码

| 子命令 | 参数 | 本期行为 |
| --- | --- | --- |
| `run` | `--config PATH`、`--log-level LEVEL` | 读配置、`build`、`start`、等信号、`stop`；前台运行；`--config` 缺省时的默认路径属于 low design。 |
| `mcp --stdio` | `--stdio`，可选 `--socket PATH` / `--agent-id ID` / `--role lead\|worker` / `--client NAME` 覆盖注入配置 | 只做 shim；stdout 只走 MCP 帧。 |

本期接口契约只定义 `run` 与 `mcp --stdio`；不提供用户入口、事件入口、审计查询或额外查询命令。若实现保留了纯本地版本打印之类的辅助输出，它不属于 `top_design.md` 6.8 的接口契约，也不承担查询功能。

退出码：

| 退出码 | 含义 | 触发 |
| --- | --- | --- |
| `0` | 成功 | `run` 正常关闭；`mcp` stdin EOF；shim 正常结束 |
| `2` | 本地参数或配置错 | argparse 失败；`ConfigError`；`run` 启动失败；`StartupError` |
| `3` | hub 不可达 | socket 不存在、连接被拒、写失败、读回执前断开；shim 重试耗尽 |
| `4` | hub 拒绝 | `denied` / `conflict` / `not_found` / hub 侧 `invalid_argument` |
| `5` | 超时 | shim 等 hello 响应超时；CLI 等回执超时 |
| `6` | 内部错 | `internal`、回执不是合法 JSON、shim 行超限或 stdout 写失败、`run` 关闭关键失败 |

`run` 的配置 / 启动失败固定 2；运行期未预期异常退出 6；收到 `SIGINT` / `SIGTERM` 后正常关闭 0，第二次信号仍尽力完成关闭、关键失败时退出 6。shim 在 hello 成功前按 5.7 重试；hello 成功后只要任一泵失败就按 5.7 退出，不自动重连。所有异常只写 stderr，不把异常栈写到 stdout。

### 5.9 日志

| 日志 | 去向 | 内容 | 权限 |
| --- | --- | --- | --- |
| hub 应用日志 | stderr + `state_dir/logs/hub.log` | 启动 / 关闭顺序、启动恢复摘要、部件就绪、socket 路径、连接事件、worker runtime 启动 / 结束摘要、错误与回滚步骤 | 文件 `0600`，目录 `0700` |
| shim 诊断 | stderr | 连接目标、重试次数、hello 结果、退出原因；不打印环境变量值与 MCP 载荷 | 由宿主 / 用户捕获 |
| worker runtime 自身日志 | 由 worker 适配器 / 进程管理按其策略处理 | SDK 事件摘要；不写完整 prompt 与凭据 | 见 [runtime_adapters.md](runtime_adapters.md) / [process_manager.md](process_manager.md) |
| 审计 | `state_dir/audit/` | 见第 10 节；与应用日志分开 | 审计负责 |

级别优先级：`--log-level` > `AGENT_HUB_LOG_LEVEL` > `[hub].log_level` > `info`。格式沿用 `observability` 的 `%(asctime)s %(levelname)-7s %(name)s | %(message)s`。日志中禁止出现：环境变量值、令牌、任务目标 / 验收标准正文、MCP 请求 / 响应载荷正文、prompt 与 worker 自由文本、原样凭据引用之外的密钥值。路径、`agent_id`、`role`、`conn_id`、`trace_id`、`profile`、`runtime` 可以出现。本期只保证当前日志文件可读；轮转与保留见 [proposal.md](../proposal.md)。

`setup_logging` 在 `main` 读配置之前先装一个 stderr-only 的 handler，保证配置错误也有日志；配置读成功后再加文件 handler。shim 不调用 `setup_logging` 的文件分支，只写 stderr，避免和 Agent 自己的日志文件争用。

### 5.10 运行时接入、worker profile 与 MCP 配置注入

**worker profile**：worker profile 由 hub 配置定义；金标 `WorkerProfile` 只包含名称、运行时类型、能力、工具与权限范围，供 `agent.list` 展示与调度校验；同一 profile 的模型、DSH preset、Claude SDK 选项与凭据环境变量引用由 `resolve_worker_configs` 编译为 `WorkerRuntimeConfig` 映射，只交给 `WorkerAdapterRouter` 与对应适配器解释。hub 不把 profile 写入 SQLite，也不在 MCP 返回中暴露模型、凭据引用或 SDK 选项。凭据值只来自 hub 环境或 `.env`，缺失按 5.1 在 `build` 报错；lead runtime 的凭据由用户自己的运行时管理。

**worker runtime 启动 / 恢复 / 结束**：调度核心在 `dispatch` 或恢复时请求 `WorkerAdapterRouter` 的 `open_worker` / `resume_worker`；路由到 `DshWorkerAdapter` / `ClaudeWorkerAdapter` 后，适配器按 `ProfileName` 解析 `WorkerRuntimeConfig`，调 `WorkerProcessManager.start` / `resume`，由进程管理经适配器的 `RuntimeProcessDriver` 用 DSH SDK 拉起一个 DSH runtime，或用 Claude Agent SDK 拉起一个 `claude` 子进程。适配器把校验后的 `workspace` 作为 SDK 工作目录，并把 MCP shim 配置注入该 runtime。每个活跃 worker 一个进程；`prompt` 提交一轮；取消、超时、休眠回收与关闭由调度核心请求 `stop_worker`（适配器转 `WorkerProcessManager.stop`），结束 runtime 进程、保留会话（`session_id` 与存储）。同一会话语义由注册表维护：会话绑定 `profile`、`runtime` 与 `workspace`，换 workspace 必须新建 worker；同一 profile、同 workspace 才能复用或恢复。

**worker MCP 配置注入**：worker session 的 MCP shim 配置由 worker 适配器在启动 / 恢复 runtime 时注入，不是用户配置、也不是业务参数。模板是 `McpShimConfig`（`socket_path` = `mcp_socket`、`argv_prefix` = `("alpaca_agent_hub", "mcp", "--stdio")`）；适配器每次 open / resume 再补 `--socket`、`--agent-id`（刚分配的 worker 逻辑名）、`--role worker`，DSH 进 per-launch patch，Claude 进 per-session `mcp_servers`。运行时进程侧解析为 `ShimConfig`，身份在连接时由 `hub/hello` 绑定。worker 的启动可能早于调度核心完成登记，`mcp.sock` 的 hello 重试窗口覆盖这段竞争（见 8.5）。

**lead MCP 配置与 lead 注入插件**：lead session 是用户 DSH 或 Claude Code 中已有的会话，hub 不创建、不关闭、不托管它，也不替用户写它的 MCP 配置。用户按自己的运行时配置一个指向同一 hub 的 MCP 入口：命令 `alpaca_agent_hub mcp --stdio`，环境 / 参数给出 `socket_path = mcp_socket`、`agent_id = LeadInjectorConfig.lead_id`、`role = "lead"`。hub 只校验该连接的身份，lead 不登记、不出现在 `agent.list`。lead 注入插件是另一条通道：DSH 插件装进用户 DSH runtime 并在自己的配置里给出 `hub_socket = LeadInjectorConfig.socket_path`、`lead_id`、目标 lead `session_id`；Claude Code channel 插件作为用户交互式会话的 MCP channel server，在自己的配置里给出 `hub_socket = LeadInjectorConfig.socket_path`、`lead_id`。插件由用户运行时启动并异步连接 `lead.sock`；连接前触发留在 `lead_triggers`。

**MCP 配置注入汇总**：

| 接入方 | 谁注入配置 | 配置内容 | 时机 |
| --- | --- | --- | --- |
| worker session | worker 适配器 | `McpShimConfig`（`socket_path` + `argv_prefix`）加 open / resume 时补的 `--socket`、`--agent-id`、`--role worker`，运行时侧解析为 `ShimConfig` | 启动 / 恢复 worker runtime 时 |
| lead session 的 MCP 客户端 | 用户运行时（hub 只提供格式说明，不写入） | MCP shim 命令与 `ShimConfig`：`mcp_socket`、`agent_id = LeadInjectorConfig.lead_id`、`role = "lead"`、`client` | 用户打开 lead 或配置其 MCP 时 |
| lead 注入插件 | 用户运行时（插件配置） | `hub_socket = LeadInjectorConfig.socket_path`、`lead_id`、DSH 目标 `session_id`（Claude 插件通常不需要） | 插件启动时；异步连接 `lead.sock` |
| hub 侧监听 | 装配层 | `mcp.sock` 与 `lead.sock` 路径，目录 `0700` / socket `0600` | `start` 第 7 步 |

**宿主不可用与失败语义**：hub 不启动、不替换、不接管 lead session 或用户运行时；lead 插件不在线时触发留在 `lead_triggers`；`accepted` 后不再重试，Claude Code channel 未启用或策略阻止时静默丢弃是已接受的风险。worker runtime 启动失败时任务留在队列并按退避重试；重试耗尽或不可重试时置 `failed` 并写 lead 触发；`ProcessEventSink.on_lost` 经适配器转成 `on_worker_lost`，有活动任务则置 `failed` 并写触发，可恢复时置 `idle` + `hibernated`，否则 `offline`，不自动重启。权限 / 原生提问超时按拒绝处理，结束 worker runtime，任务置 `blocked`，会话保留供恢复。

## 6. 身份与权限

### 6.1 调用方与身份来源

| 调用方 | 身份来源 | 可做什么 | 不能做什么 |
| --- | --- | --- | --- |
| 本机用户 / 运维 | 操作系统 uid + 能连 `mcp.sock` | 运行 `run`；能连 socket 就能发起 MCP 连接 | 不能伪造 lead / worker 身份；不能改审计文件 |
| lead session | `hub/hello` 的 `agent_id` = 配置 `lead_id` + `role = "lead"`，经 `mcp.sock` | 调 lead 工具集、登记用户任务、派活、查任务、等结果、回答待决策 | 不登记、不接任务、不能当 worker；不提供用户入口 |
| worker session | `hub/hello` 的 `agent_id` + `role = "worker"`，必须在注册表且在册 | 调 worker 工具集、交结果、查自己任务 | 不能派活、不能取消别人的任务、不能冒充 lead |
| shim 进程 | 启动它的 Agent 或 worker 适配器注入的配置；自身不认证 | 代表 Agent 建立一条连接 | 不解析业务、不写审计、不能改身份 |
| lead 注入插件 | `lead/hello` 的 `runtime` + `lead_id` 匹配配置、协议版本可接受、同机 uid；经 `lead.sock` | 接收 `lead/inject` 并写入 lead session | 不列在 MCP 工具连接中；不管理 worker；不处理 lead 权限 |
| worker runtime | 由 hub 的 worker 适配器经 `WorkerProcessManager` 用 SDK 拉起；进程归属由 `WorkerProcessManager` 持有，凭据由适配器注入；不直接连 `lead.sock` | 承载 worker session；通过注入的 MCP shim 调工具 | 不能当 lead；不能改写 profile / 任务账本；不处理 lead 注入 |
| hub 内部部件 | 进程内函数调用；`RequestMeta.actor` 由已绑定身份带入 | 按各组件接口协作 | 不能绕过装配层接线；不能反向 import 装配层 |

**信任边界**：本期不引入令牌。**本机同 uid + socket 文件 `0600` 就是身份边界**；能读 socket 的人本来就能连入并调用工具。`SO_PEERCRED` 在 Linux 上校验 uid；非 Linux 没有该能力时退回文件权限，并在启动日志中记录一条「未校验对端 uid」，不静默假装已校验。`McpHello.client` 只是诊断信息，不参与授权；请求参数里的 `actor` / `agent_id` 一律忽略并记审计。MCP 工具面的权限矩阵仍由各工具自己的 `role` 判定；装配层只负责把正确的 `role` 绑定到连接上，不替工具面做权限决策。`lead.sock` 只接受与 `lead` 配置匹配的 `LeadHello`，同一时刻只保留一个 lead 连接；lead 注入插件不登记进注册表。

**worker 权限四档**：hub 的 worker 适配器经共享的 `PendingDecisionLayer`，在 DSH 的 `approval/request`（按 `callId` 关联 `session.event` 的 `tool/call` 补齐入参）或 Claude Code 的 `can_use_tool` 回调上，按装配层注入的 `PermissionConfig` 判定；worker profile 的工具与权限范围由对应 SDK 在启动 / 恢复时配置。规则与四档处理：

| 档位 | 判定 | 结果 |
| --- | --- | --- |
| 规则放行 | 命中 `allow_rules` 且未命中 `deny_rules` | 直接允许；`decision_source = rule` |
| 硬性拒绝 | 命中 `deny_rules` 或固定拒绝清单 | 直接拒绝；配置只能加严，不能放宽；`decision_source = rule` |
| lead 自治 | 未命中放行 / 拒绝规则，且命中 `lead_autonomy` | 生成待决策并写 `awaiting_decision` 触发，经 lead 注入插件写入 lead session；lead 能判就通过 `ask.answer` 回答，`source = lead`、`decision_source = lead` |
| 用户拍板 | 未命中上述规则或超出 lead 自治 | 生成待决策并触发 lead；lead 只转述结构化摘要与建议，用户拍板后 lead 用 `source = user` 回答、`decision_source = user` |
| 超时 | 待决策到期无人回答 | 按拒绝处理并结束 worker runtime，任务置 `blocked`；`decision_source = timeout`；经 `on_question_timeout` 回调调度核心 |

`allow_always` 由 hub 记录在该 worker 会话内：后续同类权限请求自动放行一次并记 `decision_source = rule`。原生提问（DSH `user-question/ask`、Claude `AskUserQuestion`）与权限共用待决策记录、待决策触发与 `ask.pending` / `ask.answer`，答案形态不同；装配层只负责把 `PermissionConfig` 与超时注入 `PendingDecisionLayer`，不参与单次权限裁决，也不处理通用 elicitation。

### 6.2 线程与调用纪律

- **一个事件循环**：`build` 同步执行；`start` / `stop` 是异步方法，`run` 用 `asyncio.run` 驱动。装配层、MCP 传输、MCP 工具面、调度核心、worker 适配器的回调入口、lead 桥接与账本 / 注册表调用都在同一事件循环上。
- **worker 适配器与 SDK 的线程**：DSH SDK runtime 与 Claude 子进程的读写 / 监督线程如果产生回调，必须先把回调排到事件循环，再调用 worker 适配器与调度核心的 `on_round_finished` / `on_worker_idle` / `on_worker_lost` / `track_question` / `on_question_timeout`。不允许在后台线程直接碰调度核心或在事件循环里做阻塞等待。
- **worker 进程管理**：`WorkerProcessManager` 的进程监督、超时、`ProcessEventSink` 的 `on_idle` / `on_lost` 与 `sweep_orphans()` 按 [process_manager.md](process_manager.md) 实现；宽限期计时与回收判定在调度核心。它回调适配器 / 调度核心前必须切回事件循环；进程管理不直接写注册表或任务账本。
- **lead 桥接**：`LeadSocketServer`（`LeadInjector` 内）的连接读写可以有自己的线程 / 任务，但回调 `LeadInjector` 与调度核心前切回事件循环；`lead/inject` 按连接串行，同一连接同一时刻至多一个在途注入。
- **shim 是独立进程**：stdin / stdout 双向泵可用线程或 `selectors`，不规定实现；关键是 stdout 只写协议帧、stderr 只写诊断、不在 shim 里解析 MCP。
- **关闭时的状态与锁**：`Hub.state` 与关闭事件只由事件循环线程改；`stop` 的重复调用通过锁串行；信号 handler 只把事件置位，不在 handler 里做清理。第二次信号置强制标记，缩短后续宽限。
- **进程内调用顺序**：装配层按 5.4 / 5.5 的顺序调用构造、打开、启动与关闭；业务部件只持有装配层注入的窄接口或回调，不反向 import 装配层。`build` 不打开资源、不拉起 worker；`start` 只在对应步骤就绪后开放下一步；`stop` 先断输入再停生产者，最后结束 worker runtime 与释放状态。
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

- 返回：`Hub`，各部件、`WorkerProcessManager`、`WorkerAdapterRouter`（DSH / Claude 适配器）、`LeadInjector` 与传输已构造、回调已接好，但未启动、未打开资源、未拉起 worker runtime。
- 错误：`ConfigError`（退出 2）；配置错误不打开审计、不建目录、不绑定 socket、不解析缺失凭据后的半套配置。构造期不抛 `unavailable` / `conflict`，因为这些是启动期错误。
- 幂等：不幂等；每次调用新建一个 `Hub`，不共享状态。
- 备注：不打开 socket、不起线程、不连接用户运行时、不拉起 worker runtime、不写业务状态；可以安全地用于配置校验测试。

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
- 备注：启动恢复与 `WorkerProcessManager.sweep_orphans()` 属于本方法；拉起 worker runtime 不属于本方法，只在后续 dispatch 或恢复时发生；lead 注入插件由用户运行时启动并异步连接；`mcp.sock` 与 `lead.sock` 只删本进程创建的文件；启动不创建 lead session，也不重建旧会话。

### 7.3 stop

```python
async def stop(hub: Hub) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `hub` | `Hub` | 已启动或启动失败的 hub | 无 |

- 返回：`None`；`hub.state` 置 `stopped`。关闭顺序见 5.5。
- 错误：不抛业务错误；关键失败记录在 `hub.shutdown_failures`，`run` 据此退出 6。
- 幂等：是；`stopping` / `stopped` 时重复调用等待同一个关闭完成，不重复 `unlink`、不重复关闭、不重复停止 worker。
- 备注：关闭 MCP 监听与 shim 连接、`LeadInjector` 的内部监听与插件连接；经 `WorkerAdapterRouter` 结束活跃 worker runtime、调 `WorkerProcessManager.shutdown_all()` 并等待退出 / 会话落盘，保留会话存储；不关闭 lead session；第二次信号可提前结束宽限。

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
- 备注：`main` 只做分发与顶层异常映射；实际逻辑在 `build` / `start` / `stop`、`recover_on_start` 与 `ShimProxy`。本期只分发 `run` 与 `mcp --stdio`。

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
| `lead_identity` | `str` | 配置中的逻辑 `lead_id`，用于 hello 校验 | 无 |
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

### 7.7 LeadInjector（内含 LeadSocketServer）

```python
class LeadInjector:
    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    def bind_plugin(self, hello: LeadHello) -> Ack: ...
    async def notify_lead(self, notice: LeadNotice, meta: RequestMeta) -> LeadDelivery: ...
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `config` | `LeadInjectorConfig` | `lead.sock` 路径、lead 运行时、`lead_id`、协议版本与注入超时 | 无 |
| `lead_socket` | `LeadSocketServer` | 内部监听器：`start` / `stop` / `handle_hello` / `request_inject` | 无 |
| `audit` | `AuditLog` | 握手、`lead/inject` 与 `LeadDelivery` 的 `lead` 层记录 | 无 |
| `hello_timeout_s` | `int` | 连接建立后等待 `lead/hello` 的上限 | `5` |

- 返回：`start` / `stop` 返回 `None`；`bind_plugin` 返回 `Ack`；`notify_lead` 返回 `LeadDelivery`。
- 错误：`start` 在路径冲突、目录不可写、`bind` 失败时抛 `StartupError`；`bind_plugin` 的失败以 `Ack` 错误或 JSON-RPC 错误返回；`notify_lead` 在无连接 / 写入失败 / 超时时返回 `LeadDelivery(status = "unavailable", error = ...)`，不抛业务异常。
- 幂等：`start` 重复调用报告冲突；`stop` 重复调用无操作；`notify_lead` 按连接串行，同一时刻至多一个在途注入。
- 备注：`LeadInjector` 把 `LeadNotice` 渲染成 `LeadInjection`（正文含完整原始用户任务与任务结果；`meta` 含 `user_task_id` / `task_id` / `kind` / `trigger_seq`），经内部 `LeadSocketServer` 发 `lead/inject` 并等待 `LeadDelivery`；只接受与 `LeadInjectorConfig.lead_runtime`、`lead_id`、协议版本匹配且当前无其它 lead 连接的手握。不解析注入正文、不创建 lead session、不写入 lead 会话；同一时刻只保留一个 lead 连接；未知方法返回 JSON-RPC `-32601`。详细契约见 [runtime_adapters.md](runtime_adapters.md)、[dsh_lead_plugin.md](dsh_lead_plugin.md) 与 [claude_channel_plugin.md](claude_channel_plugin.md)。

## 8. 调用时序

画图与说明的规则：每张图先写「过程 / 调用方 / 输入 / 输出」，再给有序列表；列表编号与图中 `autonumber` 的编号一一对应，`Note` 不占编号。讨论失败分支的图在图中显式画出分支，并在步骤中写明。

### 8.1 build

过程：调用方给配置路径，装配层读配置并校验、解析 worker profile 与凭据引用、构造各部件与传输、接好回调，返回尚未启动的 `Hub`；调用方：`main` 或测试；输入：配置文件路径；输出：`Hub`（`state = building`）。

```mermaid
sequenceDiagram
    autonumber
    participant MAIN as 调用方
    participant ASM as 装配层
    participant CFG as 配置加载
    participant AUD as 审计日志
    participant LED as 任务账本
    participant REG as 注册表
    participant PROC as WorkerProcessManager
    participant WAD as WorkerAdapterRouter
    participant LIA as LeadInjector
    participant SCH as 调度核心
    participant MCP as MCP 工具面
    participant SRV as McpSocketServer
    participant LSRV as LeadSocketServer（LeadInjector 内）
    participant HUB as Hub

    MAIN->>ASM: build(config_path)
    ASM->>CFG: load_config / validate_config（lead 绑定、worker profiles、允许根、凭据引用）
    CFG-->>ASM: HubConfig
    ASM->>AUD: 构造审计日志
    ASM->>LED: 构造任务账本
    ASM->>REG: 构造注册表
    ASM->>WAD: 构造 WorkerAdapterRouter（路由 DSH / Claude 适配器；注入 WorkerRuntimeConfig、PermissionConfig、McpShimConfig）
    ASM->>PROC: 构造共享 WorkerProcessManager（ProcessConfig、RuntimeProcessDriver、ProcessEventSink）
    ASM->>LIA: 构造 LeadInjector（注入 LeadInjectorConfig）
    ASM->>SCH: 构造调度核心（注册表 / 账本 / worker 适配器 / 回调）
    ASM->>MCP: 构造 MCP 工具面（注册表 / 账本 / 调度核心 / worker 适配器 / profile 视图）
    ASM->>SRV: 构造 McpSocketServer（注入 lead 身份与连接回调）
    ASM->>LSRV: 构造 LeadSocketServer（注入 lead 绑定与插件绑定回调）
    ASM->>HUB: 写入部件引用与 state=building
    ASM-->>MAIN: Hub
```

1. 调用方调用 `build(config_path)`；输入是配置路径，输出是装配入口。
2. 装配层调 `load_config` / `validate_config`；输入是路径，输出 `HubConfig` 或 `ConfigError`。
3. 配置校验 lead 绑定、worker profile、允许的 workspace 根、权限规则、进程参数、路径与凭据引用，返回 `HubConfig`；不合法在这里退出 2。
4. 装配层构造审计日志；输入是状态目录，输出已构造但未打开的审计部件。
5. 装配层构造任务账本；输入是 `state/hub.db` 路径与审计，输出已构造但未打开账本。
6. 装配层构造注册表；输入是共享数据库路径与审计，输出已构造但未打开注册表。
7. 装配层构造 `WorkerAdapterRouter` 与它路由的 `DshWorkerAdapter` / `ClaudeWorkerAdapter`；输入是 `WorkerRuntimeConfig` 映射、`PermissionConfig`、`McpShimConfig`、SDK 启停等待上限与审计，输出按 `RuntimeKind` 分派的适配器入口；适配器提供各自的 `RuntimeProcessDriver`。
8. 装配层构造共享的 `WorkerProcessManager`；输入是 `ProcessConfig`、DSH / Claude 适配器侧的 `RuntimeProcessDriver`、`ProcessEventSink` 与审计，输出已构造但未启动的进程管理；随后把进程管理引用接回适配器。
9. 装配层构造 `LeadInjector`；输入是 `LeadInjectorConfig`、审计与内部 `LeadSocketServer` 的绑定回调，输出与配置运行时匹配的注入适配器。
10. 装配层构造调度核心；输入是注册表、账本、worker 适配器、进程管理约定与 `wake_task`，输出调度核心；此时不派发。
11. 装配层构造 MCP 工具面；输入是注册表、账本、调度核心、worker 适配器、worker profile 视图、允许根与审计，输出已接好的工具面。
12. 装配层构造 `McpSocketServer`；输入是 `mcp.sock` 路径、lead 身份、worker 查询与连接回调，输出已接好的传输对象。
13. 装配层构造 `LeadInjector` 内部的 `LeadSocketServer`；输入是 `lead.sock` 路径、`LeadInjectorConfig`、插件绑定回调与审计，输出已接好的桥接对象。
14. 装配层把部件引用写入 `Hub` 并置 `state = building`；不打开 socket、不起线程、不拉起 worker runtime。
15. 装配层返回 `Hub`；调用方可继续 `start`，此时没有任何资源被占用。

### 8.2 start（hub 启动顺序）

过程：`run` 调用 `start(hub)`，装配层按审计 → 任务账本 → 注册表 → 启动恢复 → worker 进程管理、worker 适配器与 LeadInjector → 调度核心 → MCP 工具面与 lead 桥接服务顺序启动，最后启动两个 socket 监听，置 `state = running`；调用方：`run`；输入：已构造的 `Hub`；输出：`None`。

```mermaid
sequenceDiagram
    autonumber
    participant RUN as run 入口
    participant ASM as 装配层
    participant AUD as 审计日志
    participant LED as 任务账本
    participant REG as 注册表
    participant PROC as WorkerProcessManager
    participant WAD as WorkerAdapterRouter
    participant LIA as LeadInjector
    participant SCH as 调度核心
    participant MCP as MCP 工具面
    participant SRV as McpSocketServer
    participant LSRV as LeadSocketServer（LeadInjector 内）
    participant STATE as 状态目录
    participant HUB as Hub

    RUN->>ASM: await start(hub)
    ASM->>AUD: open()（state/audit）
    ASM->>LED: open()（state/hub.db）
    ASM->>REG: open()（共享存储）
    ASM->>LED: 查询上一运行的 running / blocked 任务
    LED-->>ASM: 活动任务列表
    ASM->>LED: transition(failed) 与 append_lead_trigger(task_failed)
    LED-->>ASM: TaskEvent 与 LeadTrigger
    ASM->>REG: 启动恢复：有 session_id 的 worker 置 idle + hibernated
    REG-->>ASM: Ack（queued 与未投递触发保留）
    ASM->>PROC: start() 并 sweep_orphans()（回收上一代残留进程）
    ASM->>WAD: start()（路由到 DSH / Claude 适配器，不拉起 runtime）
    ASM->>LIA: start()（注入 LeadInjectorConfig，不创建或连接 lead）
    ASM->>SCH: open()（空队列与定时器）
    ASM->>MCP: open()（11 个工具就绪）
    ASM->>SRV: start()（bind、chmod、listen mcp.sock）
    SRV->>STATE: 建 state/run 并绑定 mcp.sock
    STATE-->>SRV: socket 监听就绪
    SRV-->>ASM: 监听完成
    ASM->>LSRV: start()（bind、chmod、listen lead.sock）
    LSRV->>STATE: 建 state/run 并绑定 lead.sock
    STATE-->>LSRV: socket 监听就绪
    LSRV-->>ASM: 监听完成
    ASM->>AUD: emit(hub.start / hub.recover)
    ASM->>HUB: state=running
    ASM-->>RUN: None
```

1. `run` 调用 `start(hub)`；输入是已构造的 `Hub`，输出是启动流程入口。
2. 装配层调审计 `open()`；输入是 `state/audit`，输出可写审计卷；失败则按 5.4 回滚。
3. 装配层调任务账本 `open()`；输入是 `state/hub.db`，输出可读写连接；schema 不认或不通过检查时按 5.4 回滚。
4. 装配层调注册表 `open()`；输入是共享数据库，输出可用的注册表；随后进入启动恢复。
5. 装配层经任务账本查询上一运行仍为 `running` / `blocked` 的任务；输入是任务状态，输出活动任务列表。
6. 账本返回活动任务列表；输入是查询结果，输出待置失败的任务。
7. 装配层经账本把活动任务 `transition` 为 `failed` 并对仍为 `open` 的用户任务 `append_lead_trigger(task_failed)`；输入是任务与用户任务，输出迁移历史与触发。
8. 账本返回 `TaskEvent` 与 `LeadTrigger`；触发按 `seq` 排在已有未投递触发之后。
9. 装配层经注册表把有 `session_id` 的 worker 置 `idle` + `hibernated=true`、清空 `current_task`；`offline` 保持，`queued` 不派发。
10. 注册表返回 `Ack`；未投递触发、休眠会话与 `queued` 任务保留，不自动恢复 worker runtime。
11. 装配层启动 `WorkerProcessManager` 并调用 `sweep_orphans()`；输入是 `ProcessConfig`、适配器侧 `RuntimeProcessDriver`、`ProcessEventSink` 与审计，输出进程配额、监督就绪与残留进程回收结果。
12. 装配层启动 `WorkerAdapterRouter`（路由 DSH / Claude 适配器）；输入是 `WorkerRuntimeConfig` 映射、`PermissionConfig`、`McpShimConfig` 与 SDK 启停等待上限，输出适配器就绪；不拉起 worker runtime。
13. 装配层启动 `LeadInjector`；输入是 `LeadInjectorConfig` 与内部 `LeadSocketServer` 引用，输出注入适配器就绪；不创建或连接 lead session。
14. 装配层调调度核心 `open()`；输入是注册表、账本、worker 适配器与回调，输出空队列与定时器表。
15. 装配层调 MCP 工具面 `open()`；输入是依赖与 worker profile 视图，输出 11 个工具就绪的工具面。
16. 装配层调 `McpSocketServer.start()`；输入是 `mcp.sock` 路径，输出监听流程；此时工具面已就绪。
17. 传输层建 `state/run` 目录并对 `state/run/mcp.sock` 执行残留探测、bind、权限设置与监听；输入是路径，输出 socket 文件。
18. 状态目录返回监听就绪；目录权限 `0700`，socket 权限 `0600`。
19. 传输层回报装配层监听完成；输入是监听结果，输出启动步骤成功。
20. 装配层调 `LeadInjector` 内部 `LeadSocketServer.start()`；输入是 `lead.sock` 路径与 `LeadInjectorConfig`，输出监听流程。
21. 传输层建 `state/run` 目录并对 `state/run/lead.sock` 执行残留探测、bind、权限设置与监听；输入是路径，输出 socket 文件。
22. 状态目录返回监听就绪；目录权限 `0700`，socket 权限 `0600`。
23. 传输层回报装配层监听完成；输入是监听结果，输出启动步骤成功。
24. 装配层投递 `hub.start` / `hub.recover`；输入是启动顺序、恢复摘要、路径与耗时，输出 `layer = hub` 审计；投递失败只记应用日志。
25. 装配层把 `Hub.state` 置为 `running`；此时可接受 MCP 连接与 lead 插件连接，调度核心可接受 `submit`。
26. 装配层返回 `None`；输入是全部步骤成功，输出就绪的 hub 交给 `run` 等待信号。

### 8.3 stop（关闭流程）

过程：`run` 收到信号或调用方请求关闭，装配层置 `stopping`、按 MCP 工具面 / 传输 → lead 桥接 → 调度核心 → LeadInjector → worker 运行时 → 适配器 / 进程管理 → 注册表 → 任务账本 → 审计的逆序关闭，记录失败摘要，返回 `None`；调用方：`run` 或启动失败回滚；输入：已启动的 `Hub`；输出：关闭完成。

```mermaid
sequenceDiagram
    autonumber
    participant RUN as run 入口
    participant ASM as 装配层
    participant MCP as MCP 工具面
    participant SRV as McpSocketServer
    participant LSRV as LeadSocketServer（LeadInjector 内）
    participant SCH as 调度核心
    participant LIA as LeadInjector
    participant WAD as WorkerAdapterRouter
    participant W as worker runtime
    participant PROC as WorkerProcessManager
    participant REG as 注册表
    participant LED as 任务账本
    participant AUD as 审计日志
    participant HUB as Hub

    RUN->>ASM: await stop(hub)
    ASM->>ASM: state=stopping，拒绝新任务、新连接与新 worker 启动
    ASM->>MCP: close()（停接新工具调用）
    ASM->>SRV: stop()（关 mcp.sock 监听与连接）
    SRV->>SRV: 关 listener、断连接、unlink mcp.sock
    SRV-->>ASM: Ack
    ASM->>LSRV: stop()（关 lead.sock 监听与连接）
    LSRV-->>ASM: Ack
    ASM->>SCH: close()（停定时器、清等待项、不再派发）
    ASM->>LIA: close()（停止投递）
    ASM->>WAD: stop_worker(活跃 worker, "shutdown") -> Ack
    WAD->>W: 结束 runtime 进程并等待会话落盘
    W-->>WAD: 进程退出
    WAD-->>ASM: Ack
    ASM->>WAD: close()（释放适配器）
    ASM->>PROC: shutdown_all()（回收全部进程句柄与监督）
    ASM->>REG: close()（释放引用，不写 offline）
    ASM->>LED: close()（关闭 hub.db 连接）
    ASM->>AUD: emit(hub.stop)
    ASM->>AUD: flush() 与 close()
    ASM->>HUB: state=stopped，记录 shutdown_failures
    ASM-->>RUN: None
```

1. `run` 调用 `stop(hub)`；输入是已启动的 `Hub`，输出是关闭流程入口。
2. 装配层置 `state = stopping` 并拒绝新任务、新连接、新等待者与新 worker 启动；输入是关闭请求，输出不再接受新工作。
3. 装配层关闭 MCP 工具面；输入是工具面引用，输出不再接受新的工具调用。
4. 装配层关闭 `McpSocketServer`；输入是传输引用，输出关闭流程。
5. 传输层关闭 listener、断开全部连接并 `unlink` 本进程创建的 `mcp.sock`；输入是监听器与连接记录，输出清理后的路径。
6. 传输层向装配层返回 `Ack`；输入是清理完成，输出关闭步骤完成。
7. 装配层关闭 `LeadInjector` 的内部 `LeadSocketServer`；输入是桥接引用，输出 listener 关闭、插件连接断开、`lead.sock` 被删。
8. 桥接服务向装配层返回 `Ack`；输入是清理完成，输出关闭步骤完成；未投递触发保留在账本。
9. 装配层关闭调度核心；输入是调度核心引用，输出定时器停止、等待项清空、不再派发与回收。
10. 装配层关闭 `LeadInjector`；输入是适配器引用，输出停止渲染与投递。
11. 装配层逐个请求 `WorkerAdapterRouter` 的适配器 `stop_worker` 结束活跃 worker runtime；输入是活跃 worker 列表与原因 `shutdown`，输出停止请求。
12. worker 适配器结束 runtime 进程并等待会话落盘；输入是 SDK 句柄，输出进程退出请求；会话历史保留，不删除会话存储。
13. worker runtime 进程退出；输入是结束请求，输出退出结果。
14. 适配器把停止结果返回装配层；输入是退出结果，输出 `Ack`；单个失败记日志并继续。
15. 装配层关闭 `WorkerAdapterRouter`；输入是适配器引用，输出句柄与资源释放。
16. 装配层调 `WorkerProcessManager.shutdown_all()`；输入是进程管理引用，输出进程句柄回收与监督停止。
17. 装配层关闭注册表；输入是注册表引用，输出引用释放，不写 `offline`。
18. 装配层关闭任务账本；输入是账本引用，输出数据库连接关闭。
19. 装配层投递 `hub.stop`；输入是关闭原因与摘要，输出一条 `layer = hub` 审计。
20. 装配层刷写并关闭审计；输入是审计队列，输出落盘结果；失败记入失败摘要。
21. 装配层置 `state = stopped` 并记录 `shutdown_failures`；输入是各步骤结果，输出关闭状态。
22. 装配层返回 `None`；`run` 按失败摘要决定退出码。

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

### 8.5 worker runtime 启动与 MCP shim 接入

过程：调度核心对一个点名 profile 的任务没有可复用的空闲 / 休眠 worker，经 `WorkerAdapterRouter` 调对应 worker 适配器的 `open_worker`；适配器调 `WorkerProcessManager.start`，由进程管理经 `RuntimeProcessDriver` 用对应 SDK 拉起 worker runtime，按 profile 配置模型 / preset / 权限 / 凭据并注入 MCP shim；runtime 的 shim 连 `mcp.sock` 发 hello，可能早于注册表登记而按重试窗口等待；调度核心登记并占用 worker、下发 prompt，shim 重试成功后绑定身份，worker 经 shim 调工具；调用方：调度核心、worker 适配器、进程管理与 worker runtime；输入：profile、`agent_id`、`workspace`；输出：一个已启动的 worker 进程与一条已绑定的 worker MCP 连接。

```mermaid
sequenceDiagram
    autonumber
    participant SCH as 调度核心
    participant WAD as WorkerAdapterRouter（Dsh / Claude 适配器）
    participant PROC as WorkerProcessManager
    participant W as worker runtime
    participant SH as ShimProxy
    participant SRV as McpSocketServer
    participant HELLO as handle_hello
    participant REG as 注册表
    participant MCP as MCP 工具面

    SCH->>WAD: open_worker(agent_id, profile, workspace, meta) -> SessionHandle
    WAD->>PROC: start(spec, meta) -> ProcessHandle
    PROC->>W: 通过 RuntimeProcessDriver 用 SDK 拉起 runtime（profile 配置 / workspace / MCP shim）
    W-->>PROC: session_id 与进程就绪
    PROC-->>WAD: ProcessHandle(session_id, pid, ...)
    W->>SH: 启动 alpaca_agent_hub mcp --stdio
    SH->>SRV: connect(state/run/mcp.sock)
    SRV-->>SH: 已接受
    SH->>SRV: hub/hello(agent_id, role=worker)
    SRV->>HELLO: parse_hello
    HELLO->>REG: get(agent_id)
    REG-->>HELLO: None（尚未登记）
    HELLO-->>SH: unavailable，retry_after_ms=50，retryable=true
    SH->>SH: 等待 retry_after_ms
    WAD-->>SCH: SessionHandle(session_id, agent_id, runtime, workspace)
    SCH->>REG: register(AgentDescriptor, meta)
    SCH->>REG: occupy(agent_id, task_id, meta)
    REG-->>SCH: Ack 与 true
    SCH->>WAD: prompt(handle, brief, meta, task_id, timeout_s) -> PromptTicket
    WAD->>W: SDK session/prompt（入队）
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

1. 调度核心经 `WorkerAdapterRouter` 调对应适配器的 `open_worker(agent_id, profile, workspace, meta)`；输入是 profile、身份与经允许根校验的 workspace，输出开启 worker 的请求。
2. 适配器调 `WorkerProcessManager.start(spec, meta)`；输入是 `agent_id`、profile、workspace 与 `ProcessConfig`，输出进程启动请求；超过 `max_processes` 时返回 `unavailable`，不驱逐其他 worker。
3. `WorkerProcessManager` 经对应适配器的 `RuntimeProcessDriver` 用 SDK 拉起 worker runtime，按 worker profile 配置模型 / DSH preset / 权限 / 凭据环境变量，注入 `McpShimConfig` 并把 `workspace` 设为工作目录；输入是运行时配置与 `agent_id`，输出启动请求。
4. worker runtime 返回 `session_id` 与进程就绪；输入是 SDK 启动结果，输出会话标识与句柄。
5. 进程管理把 `ProcessHandle(session_id, pid, ...)` 返回适配器；输入是进程与会话标识，输出进程句柄。
6. runtime 启动 `alpaca_agent_hub mcp --stdio`；输入是适配器注入的 shim 配置，输出 shim 进程。
7. shim 连接 `state/run/mcp.sock`；输入是 socket 路径，输出已建立的连接。
8. `McpSocketServer` 接受连接并创建 `ConnectionRecord`；输入是 listener，输出待 hello 的连接。
9. shim 发 `hub/hello`，带 `agent_id` 与 `role = "worker"`；输入是 `ShimConfig`，输出一条 JSON-RPC 请求。
10. 传输层把 hello 交给 `handle_hello` 解析；输入是原始参数，输出 `McpHello` 或结构错误。
11. `handle_hello` 用 `agent_id` 查注册表；输入是身份，输出在册记录或空。
12. 注册表返回空；worker 的登记尚未完成，此时不能绑定但还不能判死。
13. `handle_hello` 返回 `unavailable`，带 `retry_after_ms = 50`、`retryable = true`；输入是未登记事实，输出可重试错误。
14. shim 等待 `retry_after_ms`；输入是错误中的毫秒数，输出下一次尝试时间。
15. 适配器把 `SessionHandle(session_id, agent_id, runtime, workspace)` 返回调度核心；输入是进程句柄与运行时结果，输出会话句柄。
16. 调度核心在注册表执行 `register(AgentDescriptor, meta)`；输入是句柄与任务，输出在册记录。
17. 调度核心在注册表执行 `occupy(agent_id, task_id, meta)`；输入是在册 worker 与任务，输出占用结果。
18. 注册表返回 `Ack` 与 `true`；此时该 worker session 在册并已被任务占用。
19. 调度核心调 `prompt(handle, brief, meta, task_id, timeout_s)`；输入是句柄、任务说明与轮次超时，输出提交请求。
20. worker 适配器把 prompt 提交给 SDK runtime；输入是任务说明，输出入队受理；提交成功不等于轮次完成。
21. shim 在同一连接上重发 `hub/hello`；输入是同一 `ShimConfig` 与剩余预算，输出第二次请求。
22. 传输层再次交给 `handle_hello`；输入是原始参数，输出新的校验结果。
23. `handle_hello` 再次查注册表；输入是身份，输出当前在册记录。
24. 注册表返回 `AgentDescriptor(role = "worker")`；此时可以绑定。
25. `handle_hello` 调 `bind_connection`；输入是已校验记录，输出绑定完成并通知 MCP 工具面。
26. 传输层回 `result ok`；输入是绑定结果，输出 hello 成功回执。
27. worker 经 shim 发 `tools/call task.complete`；输入是任务结果，输出待转发的 MCP 帧。
28. shim 把帧逐行转发给 MCP 工具面；输入是帧，输出工具面的执行入口。
29. MCP 工具面返回 `Ack`；输入是 `task.complete`，输出结果回执。
30. shim 把 `Ack` 写到 stdout；输入是响应帧，输出给 worker 的 MCP 客户端。

恢复休眠 worker 走同一接入：调度核心调用 `resume_worker(agent_id, session_id, profile, workspace, meta)`，适配器转调 `WorkerProcessManager.resume(spec, meta)`，用同一 `session_id` 与 `workspace` 重新拉起 runtime 并注入 MCP shim；恢复失败时 worker 置 `offline`、任务置 `failed` 并写 lead 触发，不自动新建。

### 8.6 lead session 的 MCP shim 接入

过程：用户在自己的 DSH 或 Claude Code lead session 中配置指向 hub 的 MCP 入口，运行时启动 shim 连 `mcp.sock` 并发 hello；hub 按配置校验 lead 身份并绑定，lead 随后经 shim 调用工具；调用方：用户运行时与 lead session；输入：用户配置的 MCP 入口；输出：一条已绑定的 lead MCP 连接与工具结果。

```mermaid
sequenceDiagram
    autonumber
    participant LEAD as lead session
    participant SH as ShimProxy
    participant SRV as McpSocketServer
    participant HELLO as handle_hello
    participant CFG as 配置
    participant MCP as MCP 工具面

    LEAD->>SH: 按用户配置启动 alpaca_agent_hub mcp --stdio（agent_id=lead_id, role=lead）
    SH->>SRV: connect(state/run/mcp.sock)
    SRV-->>SH: 已接受
    SH->>SRV: hub/hello(agent_id=lead_id, role=lead)
    SRV->>HELLO: parse_hello
    HELLO->>CFG: 校验 lead 身份等于配置 lead_id 且 role=lead
    CFG-->>HELLO: 匹配（lead 不登记）
    HELLO->>SRV: bind_connection(record)
    SRV-->>SH: result ok（身份已绑定）
    LEAD->>SH: tools/call agent.list
    SH->>MCP: 逐行转发
    MCP-->>SH: AgentPage（agents 与 profiles）
    SH-->>LEAD: 工具结果
    LEAD->>SH: tools/call task.assign(workspace)
    SH->>MCP: 逐行转发
    MCP-->>SH: TaskReceipt（queued）
    SH-->>LEAD: 工具结果
    Note over LEAD,MCP: 终态与待决策由 hub 经 lead.sock 注入 lead session，不经 MCP shim。
```

1. lead session 按用户运行时里的 MCP 配置启动 `alpaca_agent_hub mcp --stdio`，`agent_id` 是配置中的 `lead_id`、`role = "lead"`；输入是用户配置，输出 shim 进程；hub 不创建 lead session。
2. shim 连接 `state/run/mcp.sock`；输入是 socket 路径，输出已建立的连接。
3. `McpSocketServer` 接受连接并创建 `ConnectionRecord`；输入是 listener，输出待 hello 的连接。
4. shim 发 `hub/hello`；输入是 `ShimConfig`，输出一条 JSON-RPC 请求。
5. 传输层交给 `handle_hello` 解析；输入是原始参数，输出 `McpHello` 或结构错误。
6. `handle_hello` 查配置中的 `lead_id` 与 `role`；输入是 lead 配置，输出匹配或拒绝。
7. 配置返回匹配；lead 不登记进注册表，只在传输层完成连接绑定。
8. `handle_hello` 调 `bind_connection`；输入是校验结果，输出绑定完成。
9. 传输层回 `result ok`；输入是绑定结果，输出 hello 成功回执。
10. lead 调 `tools/call agent.list`；输入是查询，输出待转发的 MCP 请求。
11. shim 把请求逐行转到 MCP 工具面；输入是帧，输出工具面的执行入口。
12. MCP 工具面返回 `AgentPage`，含在册 worker 与 hub 配置的 worker profile；输入是查询，输出 `agents` 与 `profiles`，不含 lead。
13. shim 把 `AgentPage` 写回 lead；输入是响应帧，输出给 lead 的工具结果。
14. lead 调 `tools/call task.assign` 点名 worker 并带 `workspace`；输入是任务描述、点名对象与 workspace，输出待转发的 MCP 请求。
15. shim 转发到 MCP 工具面；输入是帧，输出工具面的执行入口。
16. MCP 工具面校验 workspace 在允许根内、建任务并交调度核心，返回 `TaskReceipt`（`queued`）；输入是任务描述，输出任务号与状态。
17. shim 把回执写回 lead；输入是响应帧，输出给 lead 的工具结果；后续状态变化由 hub 经 lead 注入插件写入 lead session 触发下一轮。

### 8.7 lead 注入插件握手与注入

过程：lead 注入插件由用户运行时启动并连接 `lead.sock`，发 `LeadHello` 握手；hub 校验运行时、`lead_id`、协议版本与唯一连接并绑定；之后调度核心写触发并调用 `notify_lead`，`LeadInjector` 渲染 `LeadInjection`，经内部 `LeadSocketServer` 发给插件，插件写入 lead session 后返回 `LeadDelivery(accepted)`，调度核心写 `delivered_at`；调用方：lead 注入插件与调度核心；输入：`LeadHello` 或 `LeadNotice`；输出：连接 ready 或一次触发的投递结果。

```mermaid
sequenceDiagram
    autonumber
    participant LP as lead 注入插件
    participant LSRV as LeadSocketServer（LeadInjector 内）
    participant LHELLO as handle_lead_hello
    participant CFG as 配置
    participant LIA as LeadInjector
    participant SCH as 调度核心
    participant LED as 任务账本
    participant LM as lead session

    LP->>LSRV: connect(state/run/lead.sock) 并发送 lead/hello(LeadHello)
    LSRV->>LHELLO: 解析 LeadHello
    LHELLO->>CFG: 校验 runtime、lead_id、protocol_version 与唯一 lead 连接
    CFG-->>LHELLO: 匹配
    LHELLO->>LIA: bind_plugin(LeadHello) -> Ack
    LIA-->>LHELLO: Ack（连接已绑定）
    LSRV-->>LP: Ack（连接 ready）
    SCH->>LED: append_lead_trigger(user_task_id, task_id, kind, at, meta)
    LED-->>SCH: LeadTrigger(seq)
    SCH->>LIA: notify_lead(LeadNotice, meta) -> LeadDelivery
    LIA->>LSRV: lead/inject(LeadInjection)
    LSRV->>LP: lead/inject(LeadInjection)
    LP->>LM: 原生注入（DSH followup / Claude channel）
    LM-->>LP: 入队受理 / 写入传输层
    LP-->>LSRV: LeadDelivery(accepted)
    LSRV-->>LIA: LeadDelivery
    LIA-->>SCH: LeadDelivery
    alt accepted
        SCH->>LED: mark_lead_trigger_delivered(seq, at, meta) -> Ack
    else unavailable
        Note over SCH: 触发留在 lead_triggers 待重试
    end
```

1. lead 注入插件由用户运行时启动，连接 `state/run/lead.sock` 并发送 `lead/hello(LeadHello)`；输入是插件配置，输出握手请求；hub 不启动 lead 插件。
2. `LeadSocketServer` 把 hello 交给 `handle_lead_hello` 解析；输入是原始参数，输出 `LeadHello` 或结构错误。
3. 传输层校验 `runtime` 等于配置的 lead 运行时、`lead_id` 匹配、协议版本可接受且当前没有其它 lead 连接；输入是 `LeadHello` 与配置，输出校验结果。
4. 配置返回匹配；不匹配时通道关闭并让插件退避重连，hub 的触发留在 `lead_triggers`。
5. `handle_lead_hello` 调 `LeadInjector.bind_plugin(LeadHello)`；输入是校验通过的握手，输出绑定结果。
6. 适配器返回 `Ack`；连接归适配器所有。
7. 传输层向插件返回 `Ack`，连接置为 ready；插件开始等待 `lead/inject`。
8. 调度核心写一条 lead 触发：`append_lead_trigger(user_task_id, task_id, kind, at, meta)`；输入是任务终态或待决策事件，输出待投递记录。
9. 账本返回 `LeadTrigger(seq)`；触发按 `seq` 排队。
10. 调度核心调 `LeadInjector.notify_lead(LeadNotice, meta)`；输入是组装好的用户任务原文、任务结果与触发种类，输出投递请求。
11. `LeadInjector` 把 `LeadNotice` 渲染为 `LeadInjection`（正文含完整原始用户任务与任务结果，`meta` 含 `user_task_id` / `task_id` / `kind` / `trigger_seq`），经内部 `LeadSocketServer.request_inject` 发 `lead/inject`；输入是通知与渲染结果，输出待发送帧。
12. 传输层把 `lead/inject(LeadInjection)` 写给已绑定的插件连接；同一连接同一时刻至多一个在途注入。
13. 插件把注入写入 lead session：DSH 用 `followup()` 排入下一轮队列，Claude Code 发 `notifications/claude/channel`；输入是 `LeadInjection`，输出写入动作；插件不解析正文、不截断。
14. lead session 返回入队受理或传输层写入完成；插件不等待模型处理，也没有逐条处理确认。
15. 插件向 hub 返回 `LeadDelivery(accepted)`；输入是写入结果，输出回执。
16. 传输层把 `LeadDelivery` 交给 `LeadInjector`；输入是回执帧，输出适配器结果。
17. `LeadInjector` 把 `LeadDelivery` 返回调度核心；输入是回执，输出投递状态。
18. `accepted` 时调度核心调账本 `mark_lead_trigger_delivered(seq, at, meta)` 写 `delivered_at`，此后不重试；`unavailable` 时触发留在 `lead_triggers` 待重试，不产生 `conflict`。

`accepted` 的含义是插件已把消息排入 lead session 的下一轮队列或写入 Claude Code 传输层，不是 lead 已处理；Claude Code channel 未启用、策略阻止或会话关闭时可能被静默丢弃，hub 仍按 accepted 记 delivered。这是该路径的已知风险，不是冲突语义。

### 8.8 MCP socket 生命周期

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
        D2 --> D3["3 注册表 open"]
        D3 --> D4["4 启动恢复：活动任务 failed + 触发；有会话 worker 休眠"]
        D4 --> D5["5 WorkerProcessManager、WorkerAdapterRouter 与 LeadInjector 启动"]
        D5 --> D6["6 调度核心 open"]
        D6 --> D7["7 MCP 工具面 + mcp.sock 与 lead.sock 监听"]
    end
    D --> D1
    D1 -.->|"任一步失败"| F["按已启动列表逆序回滚，停止 worker runtime，删本进程 socket，flush 审计"]
    D2 -.->|"任一步失败"| F
    D3 -.->|"任一步失败"| F
    D4 -.->|"任一步失败"| F
    D5 -.->|"任一步失败"| F
    D6 -.->|"任一步失败"| F
    D7 -.->|"任一步失败"| F
    F --> E2
    D7 -->|"成功"| G["state=running，emit hub.start / hub.recover"]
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

装配层与 MCP 传输只写生命周期、启动恢复与传输层记录，不重复各部件自己的业务审计；lead 注入记录与 worker SDK / 进程事件由对应部件按下表所在层写入。`layer` 用 `hub`、`mcp`、`lead`、`worker` 或相应业务层；字段沿用 [top_design.md](../top_design.md) 5.23 的 `AuditRecord`。`args` 不含环境变量值、令牌、任务正文、worker 输出正文与 MCP 载荷正文。

| 记录 | layer | kind | 触发 | args |
| --- | --- | --- | --- | --- |
| 启动完成 | `hub` | `hub.start` | `start` 全部就绪、置 `running` 前后 | `component_order`、`socket_paths`、`duration_ms` |
| 启动恢复 | `hub` | `hub.recover` | 启动恢复到任务失败置位与 worker 休眠复位之后 | `failed_tasks`、`hibernated_workers`、`retained_triggers` |
| 启动失败 | `hub` | `hub.start_failed` | 回滚结束且审计仍可用 | `component`、`error_code`、`started`、`rollback_ok` |
| 关闭 | `hub` | `hub.stop` | `stop` 进入审计关闭前 | `reason`、`grace_ms`、`shutdown_failures`、`stopped_workers` |
| socket 冲突 | `hub` | `hub.socket_conflict` | 启动发现活 socket 或普通文件 | `path`、`peer_alive` |
| shim 接入 | `mcp` | `mcp.connect` | `accept` 成功 | `conn_id`、`peer_uid` |
| hello 成功 | `mcp` | `mcp.hello` | 绑定成功 | `agent_id`、`role`、`client` |
| hello 拒绝 | `mcp` | `mcp.denied` | `denied` / 结构错误 / 重试窗口耗尽 | `agent_id`、`role`、`code`、`retryable` |
| shim 断开 | `mcp` | `mcp.disconnect` | 连接关闭 | `conn_id`、`agent_id`、`reason` |

说明：

- **worker 层**：SDK 事件、进程启动 / prompt / resume / stop、轮次 / 空闲 / 丢失、`approval/request` / `user-question/ask` / `can_use_tool` 由 worker 适配器与 `WorkerProcessManager` 按 [runtime_adapters.md](runtime_adapters.md) 与 [process_manager.md](process_manager.md) 写 `layer = worker` 与 `hub` 的记录；装配层不重复写。
- **lead 层**：lead 插件握手、`lead/inject` 与 `LeadDelivery` 由 `LeadInjector` 写 `layer = lead` 的记录；装配层只写传输层的 `lead.sock` 连接 / 拒绝记录（如有）。
- **权限与决策**：四档处理、`allow_always`、超时拒绝与原生提问由 worker 适配器的共享待决策层写 `layer = decision` 的记录；装配层只注入规则。

规则：

- **成功才写业务记录**：`hub.start` / `hub.stop` 在动作成功后写；`hub.start_failed` 是失败记录，由装配层在回滚后写；`hub.recover` 在启动恢复落定后写；`mcp.connect` 在连接建立后写，`mcp.denied` 在拒绝时写。
- **重试不刷审计**：worker 的 hello 重试只记应用日志；只有窗口耗尽或身份明确被拒时才写一条拒绝记录。lead 插件的握手重试同理，由 LeadInjector按 lead 层规则记。
- **正文只留标识**：`agent_id` / `role` / `client` / `conn_id` / `path` / `code` / `profile` / `runtime` / `socket_paths` 可以记；环境变量值、MCP 请求与响应正文、任务正文、prompt 与 worker 输出不记。`client` 是 Agent 自报，按不可信数据处理。
- **审计失败不回滚**：`emit` 入队即返回；队列满按审计背压阻塞，装配层接受；`hub.start` 投递失败只记应用日志，不回滚已就绪的 hub。审计打开失败则拒绝启动（见 5.4）。
- **关闭顺序**：`hub.stop` 在审计关闭之前投递并 `flush`；之后的 `mcp.disconnect` 若审计已关闭，只记应用日志，不再补写。
- **CLI 本地错误不审计**：参数解析失败、配置错、socket 连不上发生在 hub 之外，没有审计落点；shim 不写审计，`run` 的启动失败若在审计打开前也只写 stderr。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 配置 | `lead.runtime` 非法；`lead_id` 缺失 / 为空 / 重复；worker profile 名称重复、runtime 非法、`dsh` / `claude` 选项同时出现或同时缺失、键名非法；`env_refs` 缺 `target` / `source` 或含密钥字面量被拒；引用的 `source` 在环境 / `.env` 缺失时 `build` 报错；`allowed_roots` 含相对路径或为空被拒；权限规则非法；进程参数非正；`state_dir` 不可写；socket 路径过长或两个 socket 同路径；未知键被拒绝；配置错误在 `build` 阶段抛出，不创建目录、不打开 socket。 |
| 构造 | `build` 不打开 socket、不起线程、不拉起 worker runtime、不创建 lead session；构造后 `Hub.state = "building"`；各部件、`WorkerProcessManager`、`WorkerAdapterRouter`（DSH / Claude 适配器）、`LeadInjector` 与两个传输引用齐全；回调已接但未触发；凭据值不进入 `HubConfig`、日志或审计。 |
| 启动顺序 | 审计 → 任务账本 → 注册表 → 启动恢复 → `WorkerProcessManager`（含 `sweep_orphans()`）、`WorkerAdapterRouter` 与 `LeadInjector` → 调度核心 → MCP 工具面 + `mcp.sock` 与 `lead.sock` 监听；每步失败都能回滚到上一步；两个 socket 在工具面/适配器就绪后才 listen；启动不拉起 worker runtime、不创建 lead session。 |
| 启动恢复 | 上一运行 `running` / `blocked` 任务置 `failed` 并写 `task_failed` 触发；有 `session_id` 的 worker 置 `idle` + `hibernated=true` 并清空 `current_task`；`offline` 保持；`queued` 不自动派发；未投递触发保留并按 `seq` 等待；不自动恢复 worker runtime。 |
| 启动回滚 | 在各步骤注入失败；无残留 socket、无线程、无残留 worker 进程；审计 `flush` 被调用；`hub.state = "failed"`；`StartupError` 带 component、started、rollback_ok；退出 2。 |
| socket | 两个 socket 目录 `0700`、文件 `0600`；残留死 socket 被清理；活 socket 报 `conflict`；普通文件不被删除；两个 hub 同路径第二个退出 2；关闭后文件消失；路径只允许本机 Unix socket。 |
| hello | lead 身份匹配配置 `lead_id` 且 `role = "lead"`；lead 不登记、不出现在 `agent.list`；worker 未登记返回 `unavailable` + `50 ms`、窗口内可重试；窗口外 `retryable = false` 且 shim 退出 3；worker 登记后 hello 成功；角色不匹配 `denied`；重复 hello 或 hello 前出现别帧为 JSON-RPC 错误；uid 不符 `denied`。 |
| shim 转发 | hello 前 stdin 已有帧；stdin EOF 半关；socket EOF 退出 3；行超 1 MiB 退出 6；stdout 只有 MCP 帧；stderr 不含环境变量值；connect 重试与 hello 重试的预算。 |
| worker 接入 | 点名 profile 无空闲 worker 时经 `WorkerAdapterRouter` 调 `open_worker`，适配器转 `WorkerProcessManager.start`；每活跃 worker 一个进程；`WorkerRuntimeConfig`（`dsh` / `claude` / `env_refs`）传给适配器且不写审计；`workspace` 作为 SDK 工作目录并绑定会话；MCP shim 由 `McpShimConfig` 加每次 open / resume 的 `--socket`、`--agent-id`、`--role worker` 注入；恢复用同一 `session_id` / workspace 且走 `WorkerProcessManager.resume`；取消 / 超时 / 休眠经 `stop_worker` 转 `WorkerProcessManager.stop` 结束进程并保留会话；`max_processes` 超限返回 `unavailable` 且不驱逐；`ProcessEventSink.on_lost` 经适配器走 `failed` / `hibernated` / `offline`。 |
| lead 桥接 | `LeadHello` 的 runtime 与 leader 不匹配 / 协议版本不支持 / 第二个 lead 连接被拒；`lead/inject` 渲染含完整原始用户任务与任务结果；插件 accepted 后写 `delivered_at`；unavailable 留 `lead_triggers`；无 `conflict`、无处理确认；插件断开不丢未投递触发；hub 不创建 lead session。 |
| 回调接线 | 任务终态 / 取消触发 `wake_task`；worker 轮次结束触发 `on_round_finished`；空闲触发 `on_worker_idle`；丢失触发 `on_worker_lost`；权限或原生提问升级触发 `track_question`；待决策超时触发 `on_question_timeout`；`notify_lead` 由调度核心调用；`wake_task` 不出现在 `tools/list`。 |
| 权限规则 | 命中 `deny_rules` 或固定清单直接拒绝且配置不能放宽；命中 `allow_rules` 放行；lead 自治升级；未命中转用户拍板；`allow_always` 在本会话后续同类请求自动放行且 `decision_source = rule`；超时按拒绝处理、结束 worker runtime 并置 `blocked`；DSH `approval/request` 按 `callId` 补参、Claude `can_use_tool` 取完整入参；原生提问经 `ask.pending` / `ask.answer` 回填；决策来源写审计。 |
| CLI 退出码 | `run` 配置错 2、正常关闭 0、关键失败 6；`mcp` 连不上 3、被拒 4、等 hello 超时 5、内部错 6；argparse 失败 2；没有额外查询子命令。 |
| 关闭 | `stop` 幂等；第二次信号缩短宽限但仍 flush 审计并尽力停止 worker；活跃 worker runtime 被停止且保留会话存储；lead session 与 lead 插件不受影响；两个 socket 文件被删；无残留线程或进程。 |
| 日志 | 级别优先级；文件 `0600`；stderr 与文件都有；不含环境变量值、密钥、任务正文、MCP 载荷、worker 输出；shim stdout 无日志。 |
| 审计 | `hub.start` / `hub.recover` / `hub.stop` / `hub.start_failed` / `hub.socket_conflict` / `mcp.connect` / `mcp.hello` / `mcp.denied` / `mcp.disconnect` 各命中；重试不刷 `mcp.denied`；`args` 不含环境变量值与正文；`hub.recover` 只记计数与摘要；审计失败不回滚启动。 |
| 非本期隔离 | 配置拒绝额外传输与部署键；CLI 不提供事件 / 查询入口；shim 不自动重连；hub 不自动重建在途任务或 worker runtime；hub 不创建 lead session、不启动 lead 插件。 |

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 部件 / 主题 | 本文接口或章节 | 说明 |
| --- | --- | --- |
| 角色与边界 | 1、5.10、6.1 | hub 启动 / 恢复 / 回收 worker runtime，但不创建或托管 lead session；worker profile 来自 hub 配置。 |
| 整体架构 | 3、5.2、5.10、8.2、8.5 | 装配层构造 `WorkerAdapterRouter`、`LeadInjector`、`WorkerProcessManager` 与两个传输；worker runtime 按需启动。 |
| 运行时适配面 | 5.2、5.3、5.10、8.5、8.7 | 注入 profile 与进程配置；`WorkerAdapterRouter`（DSH / Claude 适配器）、`PendingDecisionLayer`、`LeadInjector` 与 `WorkerProcessManager` 的接线；细节链接 [runtime_adapters.md](runtime_adapters.md) 与 [process_manager.md](process_manager.md)。 |
| MCP 工具面 / 传输与身份 | 5.6、5.7、7.5、7.6、8.5、8.6、8.8 | 默认经 shim 连本机 Unix socket；`hub/hello` 绑定身份；worker shim 由适配器注入、lead shim 由用户配置；不新增 MCP 工具。 |
| 一次用户任务：派活与评审 | 5.3、5.10、8.5、8.6、8.7 | `task.assign` 传 workspace；调度核心经 `WorkerAdapterRouter` / `WorkerProcessManager` 启动 / 恢复 worker，状态变化经 `notify_lead` → `lead.sock` → lead 注入插件写回 lead session。 |
| worker 休眠与恢复 | 5.4、5.5、5.10、8.5 | 启动恢复把有会话 worker 置休眠；任务完成后由 `WorkerProcessManager` 结束进程并保留会话；lead 点名时恢复。 |
| lead 注入：两种运行时 | 5.3、5.10、7.7、8.7 | `lead.sock` + DSH lead 插件 / Claude Code channel 插件；`LeadHello` / `LeadInjection` / `LeadDelivery`；无冲突、无处理确认。 |
| 权限与人工确认 | 5.1、5.2、5.3、6.1 | 权限规则与超时注入 `PendingDecisionLayer`；DSH `approval/request` + `tool/call` 补参、Claude `can_use_tool`、四档、`allow_always`、原生提问与超时结束 worker 置 `blocked`。 |
| 审计日志 | 10 | `hub` / `mcp` 生命周期与传输记录；不替部件写业务审计；worker / lead / decision 层由对应部件写入。 |
| 状态、持久化与失败模式 | 5.4、5.5、5.6、6.2、8.5、9 | 启动恢复、socket 残留、worker 启动 / 恢复失败、lead 插件不可用、shim 不自动重连、关闭时停止 worker runtime 并保留会话。 |
| 不在本期 | 1.2 | 与 [proposal.md](../proposal.md) 的边界一致。 |

### 12.2 与 top_design.md 的对应

| top_design.md 章节 | 本文内容 | 说明 |
| --- | --- | --- |
| 5.4 `WorkerProfile` | 4.3、5.1、5.2、5.10 | hub 配置定义；`agent.list` 只暴露金标视图；模型 / preset / SDK 选项 / 凭据引用只交给适配器；不落 SQLite。 |
| 5.5 `AgentDescriptor` | 5.4、5.10 | 启动恢复读 `session_id` / `hibernated` / `workspace`；适配器与注册表按会话语义衔接。 |
| 5.31 `SessionHandle` | 5.10、8.5 | worker 适配器启动 / 恢复后返回；lead 不使用 `SessionHandle`。 |
| 5.35 `LeadHello` / 5.36 `LeadInjection` / 5.26 `LeadDelivery` | 7.7、8.7 | lead 桥接与适配器之间传递；正文由适配器渲染，插件写入并回执。 |
| 6.1 MCP `wake_task` | 5.3、12.3 | 装配层把 `wake_task` 注入调度核心；它不是 MCP 工具。 |
| 6.2 调度核心接口 | 5.3、8.5 | `on_round_finished` / `on_worker_idle` / `on_worker_lost` / `track_question` / `on_question_timeout` 由装配层接线；`notify_lead` 注入调度核心。 |
| 6.5 worker 运行时适配 | 5.3、5.10、8.5 | 注入 `WorkerRuntimeConfig`、`PermissionConfig`、`McpShimConfig` 与启停等待上限；`WorkerAdapterRouter` 路由到 DSH / Claude 适配器，`PendingDecisionLayer` 共享待决策；细节见 [runtime_adapters.md](runtime_adapters.md)。 |
| 6.6 LeadInjector | 5.3、7.7、8.7 | 注入 `LeadInjectorConfig`；`bind_plugin` / `notify_lead` 与内部 `LeadSocketServer` 互连。 |
| 6.7 审计日志 | 10 | `hub` / `mcp` 记录；业务部件各写其层；不改变审计接口。 |
| 6.8 装配与 CLI | 3、7.1–7.4、5.4、5.5 | `build` / `start` / `stop` / `main` 的配置、顺序、启动恢复、回滚与退出码。 |
| 第 7 节接口总表 | 2、12.3 | 补「lead / worker → stdio shim → MCP 工具面」、`lead.sock` 与 worker / lead 适配器接线行。 |
| 第 8 节错误码 | 5.6、5.8、7 | 业务错误只用既有七码；hello 结构错误走 JSON-RPC `-32602`，不新增业务码。 |
| 第 9 节数据量与配额 | 5.6、5.7 | socket 单行上限与 shim 行上限；不新增业务配额。 |
| 第 12 节 low design | 13.2 | worker 适配器、worker 进程管理、lead 插件协议、配置 schema 等仍未决。 |

### 12.3 函数覆盖表

| 函数 / 入口 | 覆盖章节 | 说明 |
| --- | --- | --- |
| `load_config` / `validate_config` | 5.1、5.2、7.1 | lead 绑定、worker profile、允许根、权限规则、进程参数、路径、凭据引用与未知键校验。 |
| `resolve_worker_configs` | 5.1、5.2、5.10 | 编译 worker profile 视图与适配器运行时配置；解析凭据环境变量引用。 |
| `build` | 5.3、7.1、8.1 | 构造部件、进程管理、两个适配器与传输，接线，不启动。 |
| `recover_on_start` | 5.4、8.2、9.1、11 | 活动任务失败并写触发、有会话 worker 休眠、保留队列与触发。 |
| `start` | 5.4、7.2、8.2、9.1 | 按序启动、启动恢复、启动两个监听、回滚。 |
| `stop` | 5.5、7.3、8.3、9.1 | 反向关闭、停止 worker runtime、清理 socket、刷审计、聚合失败。 |
| `main` | 5.8、7.4、8.4、9.2 | 分发 `run` 与 `mcp --stdio`，映射退出码。 |
| `McpSocketServer.start` | 5.6、7.5、8.8 | 目录、残留、bind、chmod、listen。 |
| `McpSocketServer.stop` | 5.6、7.5、8.8 | 关监听、断连接、`unlink`。 |
| `McpSocketServer.handle_hello` | 5.6、6.1、7.5、8.5、8.6 | lead / worker / 重试窗口 / 拒绝。 |
| `McpSocketServer.bind_connection` | 5.6、7.5、8.5、8.6 | 构造绑定身份，交给 MCP 工具面。 |
| `LeadInjector.start` / `stop` | 5.5、7.7、8.7 | 启动 / 关闭内部 `LeadSocketServer`：`lead.sock` 目录、残留、bind、chmod、listen、`unlink`。 |
| `LeadInjector.bind_plugin` / `notify_lead` | 5.3、7.7、8.7 | 绑定唯一 lead 连接；渲染 `LeadInjection` 并取回 `LeadDelivery`。 |
| `LeadSocketServer.handle_hello` / `request_inject`（内部） | 5.6、6.1、7.7、8.7 | 运行时、`lead_id`、协议版本与唯一连接校验；串行下发 `lead/inject` 并等待 `LeadDelivery`。 |
| `WorkerProcessManager` / `WorkerAdapterRouter` / `PendingDecisionLayer` 接线 | 5.2、5.3、5.4、5.5、8.5 | 进程上限、回收宽限、休眠 / 恢复与 SDK 启动 / 恢复 / 停止；`RuntimeProcessDriver`、`ProcessEventSink` 与 `sweep_orphans()` / `shutdown_all()`。 |
| `ShimProxy.run` / `connect` / `hello` / 泵 | 5.7、7.6、8.4 | connect、hello、双向转发、退出码。 |
| `setup_logging` | 5.9 | stderr 与文件 handler、级别优先级。 |
| 回调接线 | 5.3、11 | `wake_task`、五个 worker 适配器回调与 `notify_lead` 接到对应部件。 |
| 生命周期、恢复与传输审计 | 10 | `hub.*` 与 `mcp.*` 记录；worker / lead / decision 层由对应部件写入。 |

### 12.4 与上游文档的差异

**已按 golden 对齐**：

- 装配层是进程内组合层，只做配置、构造、接线、启停、启动恢复与 CLI；不持有业务状态，不做任务判定。
- hub 用 DSH / Claude 原生 SDK 经 `WorkerAdapterRouter`（`DshWorkerAdapter` / `ClaudeWorkerAdapter`）与 `WorkerProcessManager` 启动、恢复与结束 worker runtime；每个活跃 worker 一个进程；hub 启动并回收 worker runtime，但不创建、不关闭、不托管 lead session。
- hub 配置包含 lead 运行时与逻辑 `lead_id`、worker profile（名称、运行时类型、能力、工具、权限、`dsh` / `claude` 运行时配置、`env_refs` 凭据环境变量引用）、允许的 workspace 根目录、权限规则、`ProcessConfig`（`max_processes` / 回收宽限期 / 启动 / 恢复 / 停止 / 孤儿清理参数）与 hub 自身设置；`resolve_worker_configs` 编译成 `WorkerRuntimeConfig` 映射；worker profile 不落 SQLite；密钥只来自环境变量或 `.env`，缺失在 `build` 报错。
- `workspace` 由 lead 在 `task.assign` 传入，经允许根校验后绑定 worker 会话并作为 SDK 工作目录；换 workspace 必须新建 worker；同 profile、同 workspace 才能复用 / 恢复。
- MCP 只开 `state/run/mcp.sock`，lead 注入只开 `state/run/lead.sock`（目录 `0700`、socket `0600`），不开 TCP；两个连接都先握手（`hub/hello` 或 `lead/hello`）再绑定；请求参数身份不参与判定。
- worker MCP shim 由 worker 适配器按 `McpShimConfig` 在启动 / 恢复 runtime 时注入（每次补 `--socket`、`--agent-id`、`--role worker`）；lead 的 MCP shim 由用户运行时自行配置并使用同一个 `alpaca_agent_hub mcp --stdio`。
- lead 注入走 `lead.sock` 上的 DSH lead 插件或 Claude Code channel 插件；`LeadHello` / `LeadInjection` / `LeadDelivery`；`accepted` 即写 `delivered_at`，不等待处理确认，没有冲突语义；插件不在线时触发留在 `lead_triggers`。
- 启动顺序为审计 → 任务账本 → 注册表 → 启动恢复 → `WorkerProcessManager`（含 `sweep_orphans()`）、`WorkerAdapterRouter` 与 `LeadInjector` → 调度核心 → MCP 工具面与 lead 桥接服务，关闭反向；`wake_task`、`on_round_finished` / `on_worker_idle` / `on_worker_lost` / `track_question` / `on_question_timeout` 与 `notify_lead` 接到对应部件。
- 启动恢复：`running` / `blocked` 任务置 `failed` 并写 lead 触发；有 `session_id` 的 worker 置 `idle` + `hibernated=true`；`queued` 不自动派发；未投递触发保留；不自动恢复 worker runtime。
- 权限由 `PendingDecisionLayer` 按注入的 `PermissionConfig` 四档处理，两个 worker 适配器共用；DSH `approval/request` 按 `callId` 关联 `tool/call` 补齐入参，Claude Code 用 `can_use_tool`；`allow_always` 由 hub 记录；超时按拒绝并结束 worker runtime、任务置 `blocked`；原生提问共用 `ask.pending` / `ask.answer`，不再处理通用 elicitation。
- CLI 只保留 `run` 与 `mcp --stdio`；不提供用户入口或额外查询命令。
- 接口签名严格按 `top_design.md` 6.8：`build(config_path: str) -> Hub`、`start(hub) -> None`（异步）、`stop(hub) -> None`（异步）、`main(argv: list[str]) -> int`。
- 审计记录使用 `AuditRecord` 5.23 的字段与对应层；不开放 MCP 查询、不提供审计查询 CLI、不做轮转与写盘失败兜底。
- **删除的旧口径**：旧的 ACP 入口、runtime 宿主接入、宿主提供的 worker profile 目录、旧会话创建 / 关闭链路与 `lead.sock` 之外的 lead 注入路径均不再出现；worker 生命周期改由 hub 经 `WorkerAdapterRouter` 与 `WorkerProcessManager` 负责，lead 注入改由 `lead.sock` 与插件负责。

**low design 补充与取舍**：

- 配置文件路径、键名、权限规则模式语言、进程参数默认值、`timeout_s`、重试窗口与凭据引用解析顺序由本文给出示意，尚未定稿（见 13.2 Q3）。
- `McpSocketServer` 与 `LeadInjector` 内部的 `LeadSocketServer` 由装配层构造，作为各自步骤的最后子动作启动与关闭；它们不是新的运行部件，而是传输层。
- `start` / `stop` 的签名返回 `None`；启动失败用进程内 `StartupError` 抛出，关闭失败汇总在 `Hub.shutdown_failures`，由 `main` 映射退出码。
- 关闭时经 `WorkerAdapterRouter` 与 `WorkerProcessManager` 停止活跃 worker runtime、保留会话；不关闭 lead session，不删除 worker 会话存储。
- `hub/hello` 只绑定 `agent_id` + `role`（`client` 仅诊断），不携带 worker 的 `session_id`；同一身份多连接与连接上限未在接口契约中限定（见 13.2 Q6）。
- 本期不自动重连：worker 适配器重新拉起 runtime / 重新注入 shim，或用户重新打开 lead；shim 与 lead 插件不自动重连，恢复属于 [proposal.md](../proposal.md)。
- 纯本地版本打印如保留只作辅助，不属于 `top_design.md` 6.8 的接口契约。
- worker runtime 的进程启动 / 恢复 / 结束超时、会话存储布局与 `WorkerProcessManager` 内部结构见 [process_manager.md](process_manager.md) 与 [runtime_adapters.md](runtime_adapters.md)；本文只保证配置与接线。
- 启动恢复由装配层经账本 / 注册表公开接口执行；失败的 `running` / `blocked` 任务与休眠 worker 的处理顺序以 5.4 第 4 步为准。

## 13. 未决问题

### 13.1 已决策

| 决策 | 理由 | 影响 |
| --- | --- | --- |
| 装配层是进程内组合层，不是独立运行部件 | 只负责组合与生命周期，不把业务判定放进装配层 | 配置、回调、启停、启动恢复与 CLI 在本文收敛；业务接口保持在 top_design。 |
| hub 启动、恢复与回收 worker runtime，但不创建、不关闭、不托管 lead session | worker 是可被 hub 管理的执行会话；lead 是用户正在使用的会话 | worker 由适配器按 profile 与 workspace 启动 / 恢复 / 结束；lead 注入只经插件。 |
| worker profile 由 hub 配置定义，含模型 / preset / SDK 选项与凭据环境变量引用 | hub 按 profile 启动对应 SDK，需要统一配置；密钥不能落配置 | 不落 SQLite、不进 MCP 返回；凭据缺失在 `build` 报错；`agent.list` 只展示金标视图。 |
| MCP 只开本机 Unix socket `state/run/mcp.sock`，lead 注入只开 `state/run/lead.sock`，不开 TCP | 本期只需本机 Agent 接入；两个通道用途不同，不混用 | 两个 socket 都是单实例锁，目录 `0700`、文件 `0600`；其他传输留提案。 |
| 身份在连接时由 `hub/hello` / `lead/hello` 绑定 | shim 在 runtime 启动时就连上，身份需要在连接层确定；请求参数不可信 | lead 匹配配置、worker 在注册表；lead 插件匹配运行时与逻辑 `lead_id`；请求参数身份被忽略。 |
| 启动顺序固定为审计 → 任务账本 → 注册表 → 启动恢复 → `WorkerProcessManager`（含 `sweep_orphans()`）、`WorkerAdapterRouter` 与 `LeadInjector` → 调度核心 → MCP 工具面与 lead 桥接服务，关闭反向 | 状态与恢复先于业务与输入；MCP 与 lead 桥接最后开放 | 任一步失败按已启动列表回滚；启动不拉起 worker runtime。 |
| 启动恢复：活动任务置 `failed` 并写触发，有会话 worker 置休眠，`queued` 不自动派发，未投递触发保留 | 不自动恢复在途任务与进程；保留会话与触发供 lead 后续点名 | 与 golden 的 hub 重启口径一致；不自动 resume worker。 |
| 本期 CLI 只保留 `run` 与 `mcp --stdio` | 正常闭环只需启动 hub 与 Agent 接入桥；用户入口在 lead session，查询走 SQLite 与文件 | 不提供事件 / 审计 / 额外查询子命令。 |
| 本机同 uid + socket `0600` 是本期身份边界，不引入令牌 | 单机单用户；能读 socket 的人本来就能发起调用 | 非 Linux 无 `SO_PEERCRED` 时退回文件权限并记录警告。 |
| socket 生命周期由装配层统一管理：bind 前探测残留、关闭时 `unlink` | 避免两个 hub 抢同一路径；只删本进程创建的文件 | 活 socket 报 `conflict`，死 socket 清理，普通文件不删。 |
| 关闭时停止活跃 worker runtime 但保留会话 | worker runtime 由 hub 拉起，关闭必须回收；会话上下文供下次恢复 | 下次启动按启动恢复把有会话 worker 置休眠；lead session 不受影响。 |
| lead 注入没有冲突语义，accepted 即写 `delivered_at` | DSH / Claude Code 各自排队；hub 不等待模型处理 | `unavailable` 留 `lead_triggers`；Claude Code channel 静默丢弃是已接受风险。 |

### 13.2 仍未决

| 编号 | 问题 | 现状与影响 | 建议 |
| --- | --- | --- | --- |
| Q1 | `WorkerProcessManager` 与 worker 适配器的边界 | 进程槽位、会话存储布局、启动 / 恢复 / 结束超时、空闲回收与孤儿清理分别由谁持有，跨两个文档需保持一致；本文只定义 `ProcessConfig` 与接线角色 | 以 [runtime_adapters.md](runtime_adapters.md) 与 [process_manager.md](process_manager.md) 为准；实现前冻结两者的接口与失败映射。 |
| Q2 | lead 插件协议与重连细节 | `lead.sock` 帧格式、`lead/hello` 的认证字段、协议版本协商、重连退避与唯一连接的实现细节尚未定；插件由用户运行时启动，hub 只被动接受连接 | 与两个插件设计一起冻结；hub 侧只依赖 `LeadHello` / `LeadInjection` / `LeadDelivery` 字段。 |
| Q3 | 配置 schema 定稿 | 文件名、键名、权限规则模式语言、`timeout_s`、进程参数默认值、凭据引用解析顺序与 `.env` 读取位置是本文的 low design 示意；配置校验与部署脚本依赖它们 | 实现前确认一份 schema 与示例；明确 `build` 时缺少凭据的报错路径。 |
| Q4 | worker profile 修改与休眠会话恢复 | profile 变更（模型 / preset / SDK 选项 / 凭据）后，休眠会话恢复用旧配置快照还是最新 profile；运行时版本 / preset 定义变化后的兼容处理尚未定 | 实现前决定恢复时的配置快照策略，并记录到适配器设计。 |
| Q5 | 启动恢复后的行为 | 上一运行 `queued` 任务不自动派发，之后由 lead 重新点名；重启时 `blocked` 任务置 `failed` 后 worker 的占用释放与休眠、以及新触发与旧未投递触发的顺序细节需与调度核心 / 账本对齐 | 与调度核心设计核对启动恢复时序；测试覆盖重启后的 `agents` 与 `lead_triggers` 快照。 |
| Q6 | 同一 `agent_id` 多条 shim 连接与 shim 断开 | 本期没有全局连接上限，同一身份可能同时存在多条连接；shim 断开但 worker runtime 仍活着时，MCP 断开不标记 offline，worker 的工具调用失败要靠轮次超时 / 取消 / 丢失收敛 | 实现前决定是限制单身份单连接，还是允许重连并区分连接代次；后续容灾可加入心跳。 |
| Q7 | SDK 审批 / 原生提问事件与参数补齐细节 | DSH `approval/request` 与 `session.event` 中 `tool/call` 的到达顺序、`callId` 缺失、参数过大；Claude `can_use_tool` 与 `AskUserQuestion` 字段映射、原生提问逐项答案校验与超时取消 / 拒绝表现尚未定 | 由 [runtime_adapters.md](runtime_adapters.md) 与低层实现确定；保持四档与 `decision_source` 不变。 |
| Q8 | Claude Code channels 预览期约束 | channel 注册状态不可探测、未启用时静默丢弃、`--channels` 与 allowlist / 开发 flag 的部署方式、版本变化尚未定 | 在用户 / 部署文档中明确前提；hub 侧按“写入即 accepted”实现，不把它伪装成可靠投递。 |

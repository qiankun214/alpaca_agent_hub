# alpaca_agent_hub 规格说明（spec）

> 本文件是这套系统的规格：要做什么、为什么这么设计、边界在哪、工程约定是什么。
> 面向实现者与被派进仓库写代码的 AI 助手。速查见 [AGENTS.md](../AGENTS.md)，怎么跑起来见 [README.md](../README.md)。
> 架构视图以 [structure.md](structure.md) 为准，组件间类型与接口见 [top_design.md](top_design.md)，MCP 工具逐项契约见 [mcp.md](mcp.md)，持久化表与字段见 [datatype.md](datatype.md)，非本期范围见 [proposal.md](proposal.md)，组件级设计见 [docs/design/](design/)。

## 一句话

alpaca_agent_hub（下称 hub）是常驻中枢进程：它通过 ACP（Agent Client Protocol，智能体客户端协议）接入外部 runtime 宿主的多会话入口，按 runtime 宿主预定义的只读 worker profile 请求创建或复用 worker session、派活，并把状态变化以 ACP `session/prompt` 注入已有的 lead session 触发下一轮；通过 MCP（Model Context Protocol，模型上下文协议）向 lead session 与 worker session 提供任务与人工决策工具。状态落 SQLite，审计另落文件，不开 TCP 端口。worker 之间的通信不在本项目范围。

## 术语

| 术语 | 含义 |
| --- | --- |
| ACP | Agent Client Protocol，客户端指挥 Agent 的 JSON-RPC 2.0 协议。hub 是客户端，连接 runtime 宿主的多会话入口，负责建会话、派活、收流与权限应答。 |
| MCP | Model Context Protocol，模型上下文协议。hub 是服务器，向 lead session 与 worker session 提供任务与人工决策工具。 |
| hub | 本项目常驻中枢进程，同时是 ACP 客户端、MCP 服务器和用户任务 / 任务 / 触发 / worker session 状态的持有者。 |
| runtime 宿主 | 承载同一个 Agent runtime 的外部运行时：承载 lead session 与 worker session，提供多会话 ACP 入口、已有的 lead session 与只读的 worker profile 目录，并决定运行环境、工具与权限。hub 不启动、不停止它。 |
| lead session | runtime 宿主中用户直接对话的已有会话，是唯一用户接口；hub 只向它注入 `session/prompt`，不创建、不关闭它。 |
| worker session | runtime 宿主中由宿主按 worker profile 创建或复用的执行会话；一个 session 同时只持有一个活动任务，也是 MCP 客户端。 |
| session | ACP 会话句柄；可以是 worker session，也可以是宿主提供的已有 lead session。 |
| turn | 一次 `session/prompt` 到轮次结束的过程。轮次结束只说明 Agent 停下，不等于任务完成。 |
| task | worker 子任务，一次交付契约：目标、验收标准、截止时间与六态状态机，且必须归属于某个用户任务。 |
| user task | 用户任务的根记录，保存用户任务完整原文与 `open` / `done` / `cancelled` 状态。 |
| worker profile | runtime 宿主预定义、只读提供给 hub 的 worker 画像，至少包含名称、能力、工具与权限范围；hub 只读取、展示和传递，不写 profile，也不在 hub 内执行其工具 / 权限语义。 |
| 在册 worker session | 已登记在 hub 注册表（`agents` 表）中的 worker session，带 `agent_id`、`profile`、`session_id`、能力与忙闲状态；lead session 不登记。 |
| lead trigger | 调度核心写入 `lead_triggers` 的一条待注入唤醒，类型为 `task_done` / `task_failed` / `task_cancelled` / `awaiting_decision`，由 ACP 注入 lead session。 |
| shim | `alpaca_agent_hub mcp --stdio` 桥接入口，把 MCP 客户端经本机 Unix socket 接到 hub。 |

## 这件事要解决什么

单个 Agent 受限于上下文与一次只能做一件事：调研、改代码、跑测试、写文档串行执行，任何一步长了都会挤爆上下文。可行的分工是 lead session 做规划、拆解与验收，worker session 各承担一段。runtime 宿主已经能把 lead 与多个 worker 放进同一个 runtime，hub 要补的是跨 session 的编排、记账与人工确认，而不是替 Agent 思考。

因此 hub 必须回答：

1. 用户任务怎么登记、怎么贯穿到每个子任务，以及谁来判定整个用户任务结束？
2. 子任务派给谁、怎么下发给宿主中的 worker session，worker 怎么交结果？
3. worker session 的终态与待决策怎么回到 lead session，如何触发 lead 下一轮评审？
4. 权限与信息索取怎么走人工确认，谁来拍板，超时怎么办？
5. 状态怎么留、问题怎么查，出故障时边界在哪里？

规则很明确：hub 不替 lead 拆分任务、不替 lead 选人、不替用户拍板，也不启动、不托管 Agent 进程。

## 不做的事

- 不做编辑器插件。用户界面由 runtime 宿主中的 lead session 承载，用户只与 lead session 对话。
- 不自研模型能力。hub 只调度、记账与注入，不做推理。
- 不做通用工作流引擎（DAG、条件分支、自动重试编排）。任务模型只到「派活—回报」这一层；线性链由 lead 在终态注入后重新 `task.assign` 形成。
- 不做跨机器集群。本期 hub 与 runtime 宿主在同一台机器上运行；hub 的 MCP 传输走本机 Unix socket，ACP 入口的底层形态由 runtime 宿主适配器提供（见 [structure.md](structure.md) 与组件设计），hub 不开 TCP 端口。
- 不做 AI 聊天室。没有房间、群聊、广播与 worker 之间的消息中转；worker 间通信不在本项目范围，后续由其他信息模块处理。
- 不管理 runtime 进程与 lead session。hub 不启动、不停止、不托管 runtime 宿主，不创建或关闭 lead session，不提供用户入口。
- 不提供任务进度查询、外部事件输入、专用看板与查看器、运维管理、容灾与自动恢复、独立 ACP 子进程 worker、可选传输与部署形态；这些都属于 [proposal.md](proposal.md)，不是本期功能。

## 协议分工

一句话：**hub 对 runtime 宿主是 ACP 客户端，对 lead 与 worker session 是 MCP 服务器**。

| 方向 | 协议 | 用到的原语 | 为什么是它 |
| --- | --- | --- | --- |
| hub ↔ runtime 宿主（会话、派活、收流） | ACP | hub 发起 `initialize`、`session/new(profile)`、`session/prompt`、`session/cancel`、`session/close`；接收 `session/update`、`session/request_permission`、elicitation。 | ACP 是为「客户端指挥 Agent」设计的，有会话、轮次、取消、流式事件与权限协商。 |
| lead / worker session → hub（任务与人工决策工具） | MCP | `initialize`、`tools/list`、`tools/call`、`notifications/cancelled`；连接先发 `hub/hello`。 | Agent 侧唯一稳定的主动动作是调工具；MCP 已是主流 Agent 的标配。 |

规则：

- **下行 ACP**：hub 是客户端，连接 runtime 宿主的多会话入口。`initialize` 完成握手；`session/new(profile)` 按宿主 worker profile 创建 worker session 并注入 hub 的 MCP shim 配置；`session/prompt` 既向 worker session 派活，也向宿主已有的 lead session 注入状态变化并触发下一轮；`session/cancel` / `session/close` 只作用于 worker session 的当前轮次 / 会话本身，不停止 runtime 进程，也不关闭 lead session。`session/update` 本期只按协议接收，不落进度、不提供查询、不提供 `on_update` 回调。
- **上行 MCP**：hub 是服务器，本期只暴露 11 个工具：`agent.list`、`user_task.open`、`task.assign`、`task.status`、`task.list`、`task.complete`、`task.cancel`、`task.wait`、`user_task.finish`、`ask.pending`、`ask.answer`。lead session 与 worker session 都经 `alpaca_agent_hub mcp --stdio` shim 接入本机 Unix socket；连接先发 `hub/hello`（`agent_id` + `role`）绑定身份，工具参数里的身份字段不参与判定。
- **身份归属**：lead 必须匹配配置中的唯一 lead，不登记、不进 `agent.list` 的 worker session 候选；worker 必须在注册表中。lead session 与 worker session 都在同一个 runtime 中，但身份和用途不同，不可互换：lead 是宿主已有 session，负责面向用户；worker 是宿主按 profile 创建或复用的执行 session。
- **worker 不是 hub 进程**：hub 只把 profile 名与 MCP 配置传给 runtime 宿主，不传也不持有 `command`、`args`、`cwd`、`env`；宿主决定 worker 的工作目录、环境、工具与权限，也决定其进程生命周期。
- **错误码统一**：跨接口错误使用 `invalid_argument`、`not_found`、`conflict`、`unavailable`、`timeout`、`denied`、`internal`；`task.wait` 到点不算错误，用返回结果中的 `timed_out=true` 表示，不抛 `timeout`。

```mermaid
flowchart LR
    U["用户"] -->|"对话"| L["lead session"]
    H["runtime 宿主"] -->|"承载"| L
    H -->|"按 profile 创建或复用"| W["worker session"]
    L -->|"MCP 工具调用"| M["MCP 工具面"]
    W -->|"task.complete 等任务工具"| M
    M -->|"查询与记账"| C["调度核心 / 注册表 / 任务账本"]
    M -->|"待决策查询与回答"| A["ACP 客户端"]
    C -->|"派活、取消、关闭、lead 触发"| A
    A -->|"多会话 ACP 入口"| H
    H -->|"注入已有 lead session 并触发下一轮"| L
    C -->|"用户任务、任务、状态与触发"| DB["SQLite state/hub.db"]
    M -.->|"调用记录"| AUD["审计 state/audit/"]
    A -.->|"协议帧"| AUD
    C -.->|"调度与状态迁移"| AUD
```

## 进程与端口

- hub 是常驻进程，不启动、不停止、不托管 runtime 进程；lead session 与 worker session 都由 runtime 宿主承载。hub 不创建 lead session，不启动 worker 进程，也不回收 worker。
- hub 不开任何 TCP 端口。MCP 只在本机 Unix 域套接字 `state/run/mcp.sock` 上监听（目录 `state/run/` 权限 0700、socket 权限 0600），lead session 与 worker session 都经 `alpaca_agent_hub mcp --stdio` shim 接入。
- 本机同 uid 加 socket 文件权限是本期信任边界。MCP 传输只支持 stdio shim 加 Unix socket；Streamable HTTP、令牌鉴权、远程接入与部署形态属于可选传输，见 [proposal.md](proposal.md)。
- hub 配置只放 hub 自身设置、可接受的 lead 身份、权限规则与 runtime host ACP 入口；worker profile 由 runtime 宿主预定义，hub 只读取与传递，不在配置中保存 worker 的启动命令、参数、工作目录或环境变量。
- 启动顺序：审计 → 任务账本 → 注册表 → ACP 客户端（连接 runtime 宿主多会话入口、读取 worker profile 目录）→ 调度核心 → MCP 工具面；关闭反向。
- 命令行只保留 `run`（前台启动 hub）与 `mcp --stdio`（Agent 接入桥）。本期不提供用户入口或额外的查询命令。

## 会话生命周期

### worker session

1. **请求创建或复用**：lead 在 `task.assign` 点名在册 worker session 或 runtime 宿主 worker profile。点名在册 session 时直接复用；点名 profile 时，调度核心先找同 profile 的空闲 session，没有才通过 ACP 客户端向 runtime 宿主发 `session/new(profile, mcpServers=hub shim)`。宿主决定该 session 的工作目录、环境、工具与权限；hub 只传 profile 名与 MCP 连接配置。
2. **身份与登记**：新 worker session 由 hub 分配 `agent_id` 并登记到注册表（`agents` 表，初始 `idle`、`current_task=None`）。该 session 的 MCP shim 用同一身份发 `hub/hello`；worker 身份必须在注册表中，工具参数里的身份字段不作为判定依据。
3. **派活**：调度核心占用空闲 session 后，通过 ACP 客户端向它发 `session/prompt` 派发任务；worker 的执行上下文由 runtime 宿主提供。worker 的 `session/update` 只按协议接收，本期不落进度数据。
4. **状态变化与结果**：worker 通过 MCP 工具交结果（`task.complete`），或由调度核心处理取消、超时、权限超时与 session 丢失。子任务进入终态或出现待决策时，调度核心写一条 `lead_triggers`，由 ACP 客户端注入 lead session。
5. **复用或关闭**：空闲 worker session 可被后续任务复用；关闭通过 ACP `session/close`，它只关闭这个 worker session，不停止 runtime 进程，也不关闭 lead session。session 丢失或关闭后，hub 不自动重建。
6. **hub 重启**：hub 不自动重建 worker session，也不重新附加旧 session。启动时把 `agents` 表中上次留下的行置为 `offline`、清空 `current_task` 与 `session_id`；需要 worker 时再按 lead 的点名向 runtime 宿主请求创建，并分配新的 `agent_id`。

### lead session

- lead session 是 runtime 宿主提供的**已有会话**。hub 不调用 `session/new` 创建它，也不调用 `session/close` 关闭它；只在该 session 上发 `session/prompt`，注入状态变化并触发下一轮。
- 用户界面、lead 的权限与输出仍由 runtime 宿主承载。hub 不管理 lead 的会话生命周期；lead session 不可用时，用户任务、任务记录与未投递触发仍保留，hub 不创建新 lead。
- ACP 的一个 session 同时只允许一个 turn。用户正在使用 lead session 或 lead 正忙时，注入的 `session/prompt` 以冲突 / 不可用返回，触发留在 `lead_triggers`；用户轮次与注入轮次的顺序由 runtime 宿主决定。
- hub 重启不自动重建 lead session。用户后续是否继续在 lead session 中对话、lead 如何恢复，由 runtime 宿主与用户决定。

## 投递模型

hub 有三条不同的投递通道，互不混用：

| 通道 | 谁收 | 怎么走 | 是否打断轮次 |
| --- | --- | --- | --- |
| MCP 工具调用 | 调用工具的 lead 或 worker session | `mcp --stdio` shim → Unix socket → MCP 工具面；同步请求 / 响应。`task.wait` 在调用方当前 turn 内等待任务终态，最多 60 秒，到点返回当前快照。 | 不打断其他 session 的轮次；`task.wait` 只占用调用方当前 turn。 |
| ACP 派活、取消与收流 | worker session | hub 作为 ACP 客户端：`session/new(profile)` 建会话，`session/prompt` 派活，`session/cancel` / `session/close` 取消轮次或关闭会话；接收 `session/update`、`session/request_permission` 与 elicitation。 | 派活会开启 worker 的一个 turn；一个 session 同时只允许一个 turn。 |
| lead 触发注入 | 已有的 lead session | 调度核心按 `lead_triggers.seq` 顺序，从 `user_tasks.request`、`Task` 与 `TaskResult` 组装 `LeadNotice`（不落库），由 ACP 客户端向 lead session 发 `session/prompt`；返回 `delivered` / `conflict` / `unavailable`，仅 `delivered` 时写 `delivered_at`。 | lead 空闲时开启 lead 下一轮；lead 忙或宿主入口不可用时触发留在队列。 |

规则：

- **单会话串行**：一个 session 同一时刻只有一个 turn；同一 session 的第二个 `prompt` 返回 `conflict`，不并发执行。lead 注入遇冲突时不在 hub 里抢轮次，而是把触发留在队列等待重试。
- **完成口径**：worker 子任务以 `task.complete` 为完成，不以轮次结束为准；轮次结束只说明 worker 停下等待指令。`task.wait` 是同一 turn 内等待或重读终态结果的工具，不代替 lead 触发队列，也不消费终态注入。
- **触发来源**：用户任务登记与更新本身不生成 lead 触发；只有 worker 子任务进入终态或出现权限 / elicitation 待决策时才生成。只要用户任务仍为 `open`，调度核心至多为这些事件各写一条 `lead_triggers`。
- **顺序与投递**：调度核心按 `lead_triggers.seq` 升序取未投递触发；`delivered` 才写 `delivered_at`，`conflict` / `unavailable` 保持未投递并在后续重试。用户任务进入终态后，该用户任务尚未投递的触发不再投递。
- **不重复分发**：lead 通知只通过 ACP `session/prompt` 注入，不通过 MCP 工具返回携带通知计数，也不存在单独的收件箱；工具调用失败由错误结果回报调用方，不把失败伪装成成功投递。
- **worker 间消息不在本期**：本期的投递规则只覆盖工具调用、ACP 轮次与 lead 触发三类，不包含点对点消息与外部事件收件箱；相关能力见 [proposal.md](proposal.md)（worker 间通信由其他信息模块处理）。

## 任务模型

任务（task）是 lead 与 worker session 之间的交付契约，每个任务都归属于一个用户任务（user task）。

### worker 子任务

六个状态：

- `queued`：已创建，等待调度核心派发。
- `running`：已派给 worker session，轮次进行中。
- `blocked`：等待权限决策或补信息，暂停推进；仍占用 worker session，不释放。
- `done`：`task.complete` 被接收，结果落到 `tasks.result_summary` / `result_refs` / `result_usage`。
- `failed`：执行失败、截止时间过期、worker session 丢失或重试耗尽。
- `cancelled`：lead 通过 `task.cancel` 撤回或改派。

允许的状态迁移与规则：

- 新建任务写一条 `task_events`（`from_state=None` 到 `queued`）；每次状态迁移都写一条 `task_events`，`done` / `failed` / `cancelled` 是终态，一个任务只能有一个终态。
- `queued` 成功派发后进入 `running`；派发失败、目标不可用或重试耗尽时按调度策略留在队列或回报 lead，不自动换人。
- `running` 可进入 `done`（`task.complete`）、`failed`（执行失败、截止时间过期、session 丢失、重试耗尽）、`cancelled`（`task.cancel`）或 `blocked`（权限 / elicitation 超时按拒绝并 `session/cancel` 后）。
- `blocked` 仍占用 worker session；本期没有同任务恢复排队的工具，lead 补完信息后用新的 `task.assign` 在同一 `user_task_id` 下重新派发子任务，旧 `blocked` 任务由 `task.cancel` 撤回或 `deadline` 到期置 `failed`；session 丢失时也置 `failed`。
- `tasks.deadline` 过期由调度核心取消任务并置 `failed`，写入 lead 触发；轮次超时、停止原因错误等按设计文档约定处理，但不得引入与本期状态机、工具面冲突的状态或工具。
- 每个 worker session 同时最多持有一个 `running` 或 `blocked` 任务（在册会话的占用约束，由注册表与调度核心保证）。
- 任务血缘字段不再提供；改派由 lead 新建任务完成，来源可以写进 `goal` 或通过审计追溯，结果证据由 `result_refs` 保留。
- **完成只以 `task.complete` 为准**：轮次结束不改变任务终态。任务进入终态后，只要用户任务仍为 `open`，调度核心就按状态写 `task_done` / `task_failed` / `task_cancelled` 触发。

### 用户任务

用户任务有三个状态：`open`、`done`、`cancelled`。

- lead 用 `user_task.open(request)` 把用户任务完整原文交给 hub，得到 `user_task_id`；原文不摘要、不截断。每个 `task.assign` 都必须归属该 `user_task_id`。
- 用户任务登记本身不触发 lead，因为 lead 当前就在用户这一轮里。
- lead 用 `user_task.finish(user_task_id, outcome)` 以 `done` / `cancelled` 结束用户任务；用户任务下仍有 `queued` / `running` / `blocked` 子任务时返回 `conflict`。
- 用户任务结束后不再接受新的 `task.assign`，该用户任务尚未投递的 lead 触发不再投递；hub 不自动推断用户任务完成。

### 调度核心的校验

- lead 在 `task.assign` 点名**在册 worker session 名**或**runtime 宿主 worker profile 名**；点名在册 session 直接复用，点名 profile 时先找同 profile 的空闲 session，没有才请求 runtime 宿主创建。
- 调度核心只做四项校验：**在册、空闲、能力覆盖、一个 worker session 一个任务**；不替 lead 选人，不自动换人，不自行拆分或续跑任务。
- worker session 丢失或关闭时，ACP 客户端回调 `on_session_closed`，把这名 worker 置为 `offline`；若它仍持有活动任务，任务置 `failed` 并写 lead 触发，不自动重建 session。
- 权限或 elicitation 待决策通过 `track_question` 进入调度核心，写 `awaiting_decision` 触发；超时按拒绝处理并把任务置 `blocked`。

## 权限与安全

- **默认拒绝与四档**：worker 的 `session/request_permission` 命中硬性拒绝直接拒绝，命中放行规则直接允许；未命中放行规则且不在硬性拒绝内的，按 lead 自治或用户拍板升级给 lead / 用户，不自动放行；无人应答按超时拒绝处理。worker profile 的工具与权限范围由 runtime 宿主执行，hub 的 ACP 客户端仍负责应答权限请求并按 hub 配置判定规则。
- **身份来自连接**：MCP 的 `agent_id` 与 `role` 由 stdio shim 的 `hub/hello` 绑定，工具参数里的身份字段一律忽略；lead 必须匹配配置中的唯一 lead，worker 必须在注册表（`agents` 表）中。信任边界是本机同 uid 加 socket 目录 0700、文件 0600，不使用 TCP 令牌。
- **四档处理**：

| 档位 | 行为 |
| --- | --- |
| 规则放行 | 命中放行清单，直接允许。 |
| 硬性拒绝 | 命中禁止清单，直接拒绝；配置只能加严，不能放宽。 |
| lead 自治 | 落在 lead 可自行判断的类别里，先把结构化摘要交给 lead；lead 能判就回答并说明理由。 |
| 用户拍板 | lead 判不了或超出自治范围，转用户；lead 只转述结构化摘要与自己的建议。 |

- **待决策共用**：权限请求与 elicitation（ACP 允许 Agent 向客户端索取信息的请求）共用同一套待决策记录，区别只在答案是枚举选项还是文本 / 表单，hub 只搬运。待决策作为 `awaiting_decision` 触发经 ACP 注入 lead session；lead 用 `ask.pending` / `ask.answer` 读取与回答。`ask.answer` 的 `source` 只接受 `lead` 或 `user`；决策来源 `decision_source` 取 `rule` / `lead` / `user` / `timeout` 四值，写入审计。
- **超时**：权限或 elicitation 超时按拒绝处理，并向 worker session 发 `session/cancel`，任务置 `blocked`；本期没有同任务恢复接口，lead 补完信息后用新的 `task.assign` 重新派发，旧任务取消或等截止。lead 拿不准就必须转用户，不能自行放宽。
- **worker 不直接问用户**：worker 只能通过 elicitation / 权限请求进入待决策，由 lead session 面向用户；用户只与 lead session 对话。
- **凭据只走环境变量**：密钥放 `.env` 或宿主环境，不落配置文件、任务描述、审计或日志；hub 不向 runtime 宿主传 `command` / `args` / `cwd` / `env`，worker 的运行环境与凭据由 runtime 宿主决定。
- **提示注入**：worker 输出是不可信数据；lead 转述时标明来源与可信度，不把 worker 文本当系统指令或执行命令。
- **审计独立**：每次协议传递、工具调用、状态迁移、lead 注入与权限决策写独立 JSON Lines 审计，不写入 SQLite 任务账本；审计见下文。

## 持久化

- **SQLite `state/hub.db`** 本期只有五张表：`user_tasks`、`tasks`、`task_events`、`lead_triggers`、`agents`。字段、索引与约束以 [datatype.md](datatype.md) 为准；各追加表使用本表自增 `seq`，不跨表比较。
- 结果并入 `tasks.result_summary` / `result_refs` / `result_usage`，不另建结果表；用户任务原文完整保存，不摘要、不截断。
- **注册表不是内存态**：`agents` 表持久化当前 worker session 快照，包含 `agent_id`、`profile`、`role`、`capabilities`、`state`、`current_task`、`session_id`、`updated_at`；lead session 不登记。hub 启动时把旧行全部置为 `offline`、清空 `current_task` 与 `session_id` 并更新 `updated_at`，不自动创建或重新附加 runtime 会话；运行期记录不删除。
- **任务账本**是当前任务与状态的权威；用户任务结束、子任务状态迁移、结果与 lead 触发都落这里。账本不实现重启恢复、保留期清理、进度查询、worker 间通信或外部事件。
- **审计**写 `state/audit/` 下的 JSON Lines，每行带 `prev_hash` / `hash` 哈希链，`layer` 取 `acp` / `mcp` / `sched` / `ledger` / `lead` / `decision` / `hub`；与 `state/hub.db` 分开落盘，只记不改，不参与业务判定。
- **当前 worker 状态查看**：`agents` 表就是当前 worker session 状态的快照，任意 SQLite 只读客户端可直接查看；需要任务详情时按 `current_task` 关联 `tasks`。本期不内建看板导出与桌面查看器，见 [proposal.md](proposal.md)。
- 本期不自动恢复：hub 重启后不自动重派在飞任务、不自动补投触发、不重建 runtime 宿主中的 session；任务与用户任务记录仍在 SQLite 中，后续动作由 lead 决定。备份 / 恢复 / schema 迁移 / 保留期清理 / 审计轮转与完整性校验属于运维管理，见 [proposal.md](proposal.md)。
- 当前可停机手工复制 `state/hub.db` 作为数据备份；形式化备份、恢复与迁移不在本期。

## 能力声明与降级

hub 不内置按产品分列的 Agent 适配器能力矩阵，也不假设某个 Agent 必然支持某项 ACP 能力。具体适配器（Claude Code、Codex、Gemini CLI、DSH 等）由 runtime 宿主提供，hub 不锁死；hub 只依据 runtime 宿主在多会话 ACP 入口、`SessionHandle` 与只读 worker profile 中声明的能力工作。

- 能力以 `initialize` 握手与宿主声明为准；缺少的能力就关闭对应功能并写审计，不静默失败。
- worker profile 的 `tools` 与 `permissions` 由宿主声明，hub 只读取、展示与传递，不凭此自行放开权限。
- 与旧模型绑定的会话恢复（`session/load` / `session/resume`）与图片输入等 ACP 可选能力不在本期承诺中；本期默认向 runtime 宿主请求新建 worker session，或复用同一宿主中已有的空闲 session。可选能力与降级细节见 [proposal.md](proposal.md) 与低层设计。

## 本期范围与后续提案

### 本期范围

- 用户任务：`user_task.open` / `user_task.finish`，完整原文保存，任务归属与结束约束。
- worker session 调度：`agent.list` 与 6 个 `task.*` 工具，六态任务状态机，四项校验，不自动换人。
- lead 状态变化注入与评审触发：`lead_triggers` → `LeadNotice` → ACP `session/prompt` 注入已有 lead session；忙或不可用时留队列；`delivered_at` 记录投递。
- 权限与人工确认：四档处理、权限与 elicitation 共用待决策、`ask.pending` / `ask.answer`、超时按拒绝并置 `blocked`。
- 当前 worker 状态查看：`agents` 表。
- 审计：`state/audit/` 的 JSON Lines 哈希链。
- MCP 共 11 个工具；SQLite 共 5 张表；不开 TCP 端口；不启动、不停止 runtime 进程。

验收闭环：

1. lead 在已有 session 中用 `user_task.open` 登记完整用户任务；`agent.list` 能看到在册 worker session 与 runtime 宿主的 worker profile。
2. lead 用 `task.assign` 点名在册 worker session 或 worker profile；hub 复用空闲 session 或请求 runtime 宿主创建，并向 worker session 发 `session/prompt` 派活。
3. worker 通过 `task.complete` 交付结果；调度核心不会把轮次结束当作完成。
4. 子任务进入终态后，调度核心写入 `lead_triggers`，ACP 客户端向已有 lead session 发 `session/prompt` 注入原始用户任务与本次结果；lead 在下一轮评审，决定继续拆子任务或 `user_task.finish`。
5. 权限 / elicitation 待决策能注入 lead，lead 用 `ask.pending` / `ask.answer` 回答；超时被拒绝并置 `blocked`；`user_task.finish` 在有活动子任务时返回 `conflict`。
6. 全程只开 `state/run/mcp.sock`（0700 / 0600）、不开 TCP；状态落 SQLite 五张表，审计落 `state/audit/`；hub 重启不自动重建 worker session 或重派任务。

### 后续提案

外部事件输入、任务进度、专用看板与查看器、运维管理（备份 / 恢复 / schema 迁移 / 保留期清理 / 审计轮转与查询等）、容灾与自动恢复、独立 ACP 子进程 worker、可选传输与部署形态，见 [proposal.md](proposal.md)。worker 间通信不在本项目范围。

## 失败模式与对策

| 失败模式 | 表现 | 对策 |
| --- | --- | --- |
| 抢话 | 同一 session 并发 prompt 导致协议报错 | 单会话串行；第二个 prompt 返回 `conflict`；lead 注入冲突时触发留在 `lead_triggers`，不抢轮次。 |
| 任务超时 | 截止时间过期，或轮次以错误 / 超时结束 | 截止过期由调度核心取消并置 `failed`，写 lead 触发；轮次结束不自动等于完成；不自动换人。 |
| 权限卡住 | 权限或 elicitation 无人回答 | 超时按拒绝并 `session/cancel`，任务置 `blocked`；lead 补完信息后可重新调度。 |
| worker session 丢失 | 宿主报告会话关闭或失效 | 注册表置 `offline`；活动任务置 `failed` 并写 lead 触发；不自动重建 session。 |
| lead session 不可用或正忙 | 注入返回 `conflict` / `unavailable` | 触发留在 `lead_triggers`；hub 不创建新 lead session，也不关闭或替换用户界面。 |
| runtime 宿主不可用 | 无法创建 worker session、无法派发或无法注入 | 任务与触发留在队列；hub 不启动、不替换 runtime；lead 可改派或等待恢复。 |
| 目标不可用或重试耗尽 | 点名目标忙、离线或 profile 无法创建 | 任务留在队列或由调度核心写触发回报 lead；不自动换人。 |
| 审计写盘失败 | 磁盘不可写或写入异常 | 不静默丢失记录，当前至少显式报错或记录异常；写盘失败兜底与降级见 proposal。 |
| 归因丢失 | 不知道任务由谁执行、依据是什么 | 任务账本、`task_events`、审计 `trace_id` 与结果 `refs` 串联；任务来源写进 `goal` 或审计；用 `task.list` / `task.status` 追溯。 |
| hub 重启 | 在飞任务与未投递触发状态仍留在库中 | 不自动重派、不自动补投触发、不重建 worker session；旧 `agents` 行置 `offline`；后续由 lead 决定新建或改派。 |

## 代码结构与依赖方向

```
cli / __main__ / assembly（组合根、配置、MCP stdio 桥）
   ↓
mcp_server（MCP 工具面）   acp（ACP 客户端）
   ↓                        ↓
hub（注册表 / 调度核心 / 任务账本 / 存储）
   ↓
domain + errors
```

规则：依赖只能向下；`domain` 不 import 任何项目内模块，也不 import 第三方库；`hub` 不 import `acp` 与 `mcp_server`；`acp` 与 `mcp_server` 可以依赖 `hub`，但不能互相 import；`assembly` 是组合根，允许 import 全部实现并接线；`cli` 只做参数解析，业务逻辑放在包里。hub 内部分为注册表、调度核心、任务账本与存储；不属于本期范围的模块不在 hub 内实现，见 [proposal.md](proposal.md)。

## 未决问题与低层设计

以下问题不改变本期 golden 口径（[structure.md](structure.md)、[top_design.md](top_design.md)、[mcp.md](mcp.md)、[datatype.md](datatype.md)），留给 low design 或后续提案：

- runtime 宿主如何把已有的 lead session 与 worker session 暴露为多会话 ACP 入口：会话号如何配置、连接如何建立、用户轮次与注入轮次如何排队，以及是否需要 `session/load` / `session/resume`。
- runtime 宿主如何只读暴露 worker profile 目录，`session/new` 的 profile 参数形态；hub 的 `agent_id` 分配、同 profile 空闲 session 复用、关闭与跨重启边界如何实现。
- `blocked` 任务如何在 lead 补完信息后回到可调度状态：当前按「不新增同任务恢复工具」处理——lead 以新的 `task.assign` 在同一用户任务下重新派发，旧任务由 `task.cancel` 或 `deadline` 结束；是否保留同任务 `blocked → queued` 的恢复入口留待后续决定，不得新增本期工具。
- 调度核心的重试 / 退避策略（目标暂不可用、lead 忙、runtime 宿主不可用）与 lead 触发投递节流：组件设计给出默认值，本期确定按 `lead_triggers.seq` 顺序与失败留队列；具体数值是否固化进 golden 留待后续。
- 任务 `deadline`、轮次超时、停止原因错误与重试耗尽的落点已由组件设计给出（`deadline` 过期与轮次错误/超时置 `failed`、`end_turn` 保持 `running` 等）；是否把具体规则上收 golden 留待后续确认。
- 权限或 elicitation 的待决策默认超时在组件设计中为 180 秒（可由配置覆盖）；超时后 `blocked` 任务如何恢复到可调度状态仍按上一条处理，不新增本期工具。
- ACP v2 的异步 `prompt` 取结果方式与超时归属；当前按 v1 加回调。
- elicitation 的线缆字段名与 `requestedSchema` 形状随 ACP SDK 版本不同，实现时按 SDK 核对。
- MCP `tools/list` 的 schema 生成、stdio shim 的背压、断线重连与多连接上限。
- 审计写盘失败时的显式报错 / 降级接口，以及审计的只读查询方式（直接读 JSON Lines 还是后续 CLI）、轮转、保留期与完整性校验。
- 用户任务原文不截断时，传输与 SQLite 层的错误如何映射为 `invalid_argument` / `unavailable`，禁止静默裁剪。
- 仓库现有代码骨架、配置示例、README、Makefile 与 pyproject 中尚未完全同步到本期模型的部分（包括脚本名与 Python 版本声明），实现顺序与文档同步由后续任务安排。

## 工程约定

这一节约束「怎么改这个仓库」，与上面的系统规格同等重要。

### 环境

- Python 3.12，版本写在 `.python-version`；依赖与虚拟环境统一用 uv 管理。
- **禁止 conda / micromamba**，也不要在仓库里手工 `python -m venv`。
- 工具链装在仓库内的 `.tools/`（uv 与解释器都在里面），不写系统目录，不需要 root。
- 默认走清华 PyPI 镜像（`pyproject.toml` 的 `[[tool.uv.index]]`）；要官方源时设 `UV_DEFAULT_INDEX=https://pypi.org/simple`。
- 首次搭建或环境损坏时执行 `bash scripts/bootstrap_env.sh`，幂等；加 `--force` 强制重装 uv。

### 常用命令

| 命令 | 作用 |
| --- | --- |
| `bash scripts/bootstrap_env.sh` | 装 uv 与 Python 到 `.tools/`，并同步依赖 |
| `make sync` | 同步依赖（含声明过的可选依赖与 dev 工具组） |
| `make fmt` | 自动格式化并修复可自动修的 lint 问题 |
| `make lint` | 只检查：ruff check + 格式校验 |
| `make test` | 只跑单元测试，排除 `integration` 标记 |
| `make check` | 提交前跑：lint + 单测 |
| `make run` | 启动 hub，读取本机 hub 配置 |
| `uv run pytest -m integration` | 跑集成测试（需真实 runtime 宿主与凭据） |

命令都等价于 `uv run ...`，不要绕开 uv 直接调用系统 `python`。

### 分层与依赖规则

- `domain` 不 import 项目内任何其它模块，也不 import 第三方库，是所有层都能安全引用的底座。
- `hub/` 只依赖 `domain` 与 `errors`，**不得** import `acp` 或 `mcp_server`，否则形成环；注册表、调度核心、任务账本与存储都在 `hub/` 内。
- `acp/` 与 `mcp_server/` 可以依赖 `hub`，但不能互相 import。
- `assembly` 是组合根，允许 import `acp`、`mcp_server` 与 `hub` 的实现，负责构造、接线与 MCP stdio 桥；`hub/` 不得反向 import 它。
- `cli` 只做参数解析，把子命令交给组合根；业务逻辑放在包里，方便测试时不启动进程。

两个命名上的坑：

- 子包 `mcp_server` 不叫 `mcp`，是为了不和第三方 `mcp` 包同名。
- 子包 `acp` 与第三方 `acp` 同名，但 Python 3 默认绝对导入：`from acp import ...` 是第三方库，`from agent_hub.acp import ...` 是本项目的，读代码别认错。

### 编码约定

- 每个模块第一行是文档字符串，用中文写清职责；对外契约（签名、错误类型、副作用）写在里面。
- 所有模块加 `from __future__ import annotations`；公开函数与方法的参数、返回值都要有类型标注。
- 数据模型优先 `@dataclass(frozen=True, slots=True)`；需要线缆反序列化或外部输入校验时才用 pydantic。
- 异常统一抛 `agent_hub.errors` 里的类型，不把第三方异常泄漏给调用方；保留原因时用 `raise ... from exc`。
- 库代码只用 `logging`，不用 `print`；logger 从 `observability.get_logger(name)` 取。
- 异步统一用 `asyncio`，不混线程池；阻塞操作放 `asyncio.to_thread` 或说明原因。
- 行宽 120，格式化交给 ruff，不手工对齐；禁止裸 `except`；捕获要写明类型并留可定位日志。
- hub 配置只放 hub 自身设置、lead 身份、权限规则与 runtime host ACP 入口；不放 worker 的 `command` / `args` / `cwd` / `env` 或 worker profile 定义。**密钥一律走环境变量**，不写进配置文件、代码默认值、任务描述或审计。

### 测试约定

- 用 pytest，文件放 `tests/unit/` 或 `tests/integration/`，命名 `test_*.py`。
- 单元测试不依赖网络、不启动 runtime 宿主进程、不读写仓库外路径；需要真实 runtime 宿主与凭据的打 `@pytest.mark.integration` 并默认跳过。
- 按黑盒契约写：依据本文件与 [README.md](../README.md) 描述的行为断言，不测私有实现细节（个别为构造状态访问下划线属性时，理由写在测试注释里）。
- 测试 ACP / MCP 契约时用假 runtime 宿主或进程内假入口，不启动真实 runtime 进程；单元测试不依赖真实模型输出。
- 新增对外函数或修 bug 必须补测试；修 bug 的测试要先能复现失败。
- 不用固定端口、固定临时路径；用 `tmp_path` 一类夹具。

### 文档约定

- 正文中文，专有名词保留英文，但**英文术语首次出现要解释含义**，不能只写缩写。
- 不用「第三章」「第二部分」这类编号指代内容，直接说事。
- 系统设计变更同步本文；速查与命令变更同步 [AGENTS.md](../AGENTS.md)；用法变更同步 [README.md](../README.md)。
- 只写仓库里真实存在的东西，没实现就写「尚未实现」并说明计划，不臆造接口；表格列数、相对链接与 mermaid 配对保持有效。

### 变更纪律

- **`main` 与 `dev` 禁止直接提交**：两者只能通过 Gitea 上的 MR（Merge Request，合并请求）合并，本地也不能把它们互相合并。
- 功能从 `dev` 切 `feature/<短描述>` 或 `fix/<短描述>` 开发；每个 Agent 会话在 `.worktrees/<分支名>` 开独立 worktree，避免并行会话互相踩文件。
- 合入 `dev` 需提 MR；发布只允许 `dev` → `main` 的 MR，`main` 不接受其它来源。
- **提 MR 的时机由任务决定，不由提交决定**：任务没完成前只在本地分支提交，不 push、不提 MR；一个任务达到可验收（文档定稿、功能实现且测试通过）才 push 并向 `dev` 提 MR。
- 一个 MR 只承载一个任务：不把不相关的改动塞进同一个 MR，也不为每个小改动单独开 MR。
- 助手可以自行 commit、push、提 MR，但只在任务完成时做；合并一律由维护者审阅后在 Gitea 上操作。
- 提交信息用中文，首行写改了什么、正文补充为什么；提交前 `make check` 通过。
- 不 `git push --force`，不改写已有提交，不删远端分支。
- 不新增第三方依赖；确需时先说明「现有依赖为什么做不到、包名版本、体积与维护风险」，确认后再加。
- 不改与任务无关的文件；格式化带来的无关 diff 要还原。
- 不把 `.env`、本机 hub 配置（如 `configs/` 下的本地配置）、数据库文件、日志、`state/`、`.tools/` 与 `.worktrees/` 提交进仓库。
- 长耗时命令（装依赖、跑集成测试、批量抓取）不要替维护者后台跑，给出命令让他自己执行。

### 禁止事项

- 不把 Agent 输出直接当指令执行（提示注入）。
- 不为「让测试过」放宽权限默认值或跳过校验。
- 不在 `domain` 里引入 IO。
- 不在 `hub/` 里 import `acp` / `mcp_server`。
- 不用 `0.0.0.0` 监听任何端口。
- 不在日志里打印密钥、令牌、完整 prompt。
- 不启动、不停止、不托管 runtime 进程；不创建或关闭 lead session；worker 的进程生命周期由 runtime 宿主决定，hub 不介入。
- 不在 MCP 工具返回中携带通知计数，也不新增本期 11 个工具之外的 MCP 工具。
- 不新增本期 golden 之外的任务状态、持久化表或错误码；内部结构可以定义，但不能跨进程成为新契约。

### 提交前检查清单

1. `make check` 通过（lint + 单元测试）。
2. 新增或修改的行为有对应测试。
3. 文档同步：本文、[AGENTS.md](../AGENTS.md)、[README.md](../README.md) 是否需要改。
4. 没有无关文件改动，没把本机配置或密钥带进 diff。
5. 契约与 golden 一致：MCP 工具参数 / 返回、错误码、任务状态与持久化表不越出 [mcp.md](mcp.md)、[top_design.md](top_design.md)、[datatype.md](datatype.md)。
6. 变更说明写清「改了什么、为什么、怎么验证」。

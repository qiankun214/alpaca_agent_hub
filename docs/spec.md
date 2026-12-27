# alpaca_agent_hub 规格说明（spec）

> 本文件是这套系统的规格：要做什么、为什么这么设计、边界在哪、工程约定是什么。
> 面向实现者与被派进仓库写代码的 AI 助手。速查见 [AGENTS.md](../AGENTS.md)，怎么跑起来见 [README.md](../README.md)。
> 架构视图以 [structure.md](structure.md) 为准，组件间类型与接口见 [top_design.md](top_design.md)，MCP 工具逐项契约见 [mcp.md](mcp.md)，持久化表与字段见 [datatype.md](datatype.md)，非本期范围见 [proposal.md](proposal.md)，组件级设计见 [docs/design/](design/)。

## 一句话

alpaca_agent_hub（下称 hub）是常驻中枢进程：它用 DSH 与 Claude Code 的原生 SDK 拉起 worker 运行时，按 worker profile 与 lead 传入的 workspace 创建或恢复 worker 会话、派活并收流，再把状态变化交给对应运行时的 lead 注入插件写回已有的 lead session；通过 MCP（Model Context Protocol，模型上下文协议）向 lead session 与 worker session 提供任务与人工决策工具。worker 会话在任务完成后结束运行时进程但保留会话，可按需恢复；状态落 SQLite，审计另落文件；hub 与 lead 插件只走本机 IPC，不开 TCP 端口。worker 之间的通信不在本项目范围。

## 术语

| 术语 | 含义 |
| --- | --- |
| SDK | 本项目中指 `deepseek-harness-sdk`（DSH 的 Python SDK）与 `claude-agent-sdk`（Claude Code 的 Agent SDK）；hub 用它们启动 / 恢复 worker 运行时。 |
| MCP | Model Context Protocol，模型上下文协议。hub 是服务器，向 lead session 与 worker session 提供任务与人工决策工具。 |
| hub | 本项目常驻中枢进程，同时是 worker 运行时管理者、MCP 服务器、lead 注入客户端和用户任务 / 任务 / 触发 / worker 会话状态的持有者。 |
| lead session | 用户当前打开的 DSH 或 Claude Code 会话，是唯一用户接口；hub 不创建、不关闭、不托管它，只通过对应插件追加状态变化并触发下一轮。 |
| lead 注入插件 | 装在 lead 运行时的 DSH 插件或 Claude Code channel 插件，只负责把 hub 的 `LeadInjection` 写进 lead session。 |
| worker session | hub 在 DSH runtime 或 Claude Code SDK 子进程中启动并由注册表登记的会话；绑定 worker profile 与 workspace，一个会话同时只持有一个任务，也是 MCP 客户端。 |
| worker 运行时 | 承载 worker session 的进程：DSH SDK runtime 或 `claude` 子进程；每个活跃 worker 一个，由 hub 的 worker 适配器启动、恢复与结束。 |
| worker profile | hub 配置中的 worker 画像：运行时类型、能力、工具与权限，以及 DSH preset / 模型 / 权限或 Claude SDK 选项的映射；不在 SQLite 建表。 |
| hibernated worker | 运行时进程已经结束、但 session_id 与会话历史仍可恢复的 worker；在注册表中表现为空闲且 `hibernated = true`，可被 lead 点名后恢复。 |
| lead trigger | 调度核心写入 `lead_triggers` 的一条待注入唤醒，类型为 `task_done` / `task_failed` / `task_cancelled` / `awaiting_decision`，由 lead 注入插件写进 lead session。 |
| 在册 worker | 已登记在 hub 注册表（`agents` 表）中的 worker 会话，带 `agent_id`、`profile`、`runtime`、`workspace`、`session_id`、能力、忙闲 / 休眠状态；lead session 不登记。 |
| shim | `alpaca_agent_hub mcp --stdio` 桥接入口，把 MCP 客户端经本机 Unix socket 接到 hub。 |

## 这件事要解决什么

单个 Agent 受限于上下文与一次只能做一件事：调研、改代码、跑测试、写文档串行执行，任何一步长了都会挤爆上下文。可行的分工是 lead session 做规划、拆解与验收，worker session 各承担一段。hub 负责启动 / 恢复 worker 运行时、跨会话编排、记账、人工确认与把状态变化写回 lead，而不是替 Agent 思考。

因此 hub 必须回答：

1. 用户任务怎么登记、怎么贯穿到每个子任务，以及谁来判定整个用户任务结束？
2. 子任务派给谁、如何按 profile 与 workspace 创建或恢复 worker、worker 怎么交结果？
3. worker 会话的终态与待决策怎么回到 lead session，如何触发 lead 下一轮评审？
4. 权限与原生提问怎么走人工确认，谁来拍板，超时怎么办？
5. 状态怎么留、休眠 worker 怎么恢复、出故障时边界在哪里？

规则很明确：hub 不替 lead 拆分任务、不替 lead 选人、不替用户拍板；它启动并回收 worker 运行时进程，但不创建 lead session，也不托管 lead 的用户界面。

## 不做的事

- 不做编辑器插件。用户界面由用户当前的 DSH 或 Claude Code lead session 承载，用户只与 lead session 对话。
- 不自研模型能力。hub 只调度、记账、启动 / 恢复 worker 运行时与注入 lead，不做推理。
- 不做通用工作流引擎（DAG、条件分支、自动重试编排）。任务模型只到「派活—回报」这一层；线性链由 lead 在终态注入后重新 `task.assign` 形成。
- 不做跨机器集群。本期 hub、lead 注入插件与 hub 拉起的 worker runtime 在同一台机器或同一容器内运行；hub 的 MCP、lead 插件接入与 worker 控制使用本机 IPC，不开 TCP 端口。
- 不做 AI 聊天室。没有房间、群聊、广播与 worker 之间的消息中转；worker 间通信不在本项目范围，后续由其他信息模块处理。
- 不创建、不关闭、不托管 lead session；不提供 lead 的用户入口，也不接管 DSH / Claude Code 自身的权限与输出。
- 不处理通用 elicitation；只保留 DSH `user-question/ask` 与 Claude `AskUserQuestion` 两种原生提问。
- 不提供任务进度查询、外部事件输入、专用看板与查看器、运维管理、容灾与自动恢复、图片输入、远程部署、Claude Code channel 的权限中继与双向回复；这些属于 [proposal.md](proposal.md)，不是本期功能。

## 协议分工

一句话：**hub 对 worker 用各运行时原生 SDK，对 lead 用对应运行时的注入插件，对 lead / worker 的工具调用是 MCP 服务器。**

| 方向 | 协议 / 接口 | 用到的原语 | 为什么是它 |
| --- | --- | --- | --- |
| hub ↔ DSH worker | DSH Python SDK（`deepseek-harness-sdk`） | 拉起 runtime、per-launch patch、`session/prompt`、`session/resume`、事件与审批 / 提问回调；结束进程 | 目标是 DSH，直接使用它维护的 SDK |
| hub ↔ Claude Code worker | Claude Agent SDK（`claude-agent-sdk`） | 拉起 `claude` 子进程、按会话传 `mcp_servers` 与权限回调、`interrupt`、resume、结束进程 | 目标是 Claude Code，使用官方 Agent SDK |
| hub ↔ lead 注入插件 | 本机 `state/run/lead.sock` 上的 `lead/hello` / `lead/inject` | 插件握手、推送 `LeadInjection`、返回 `LeadDelivery` | lead 在 hub 外的用户运行时中；只有装在其中的插件能把消息写进该会话 |
| lead / worker session → hub（任务与人工决策工具） | MCP | `initialize`、`tools/list`、`tools/call`、`notifications/cancelled`；连接先发 `hub/hello` | Agent 侧唯一稳定的主动动作是调工具；MCP 已是主流 Agent 的标配 |

规则：

- **worker 由 hub 拉起**：hub 按 profile 用 DSH SDK 或 Claude Agent SDK 启动 worker runtime；每个活跃 worker 一个进程。DSH SDK 没有 `cancel` / `close`，也没有按 session 注入 MCP 或选择 preset 的入口，因此 DSH worker 的取消、关闭、超时都通过结束进程实现，profile 与 MCP 通过每次启动的 patch / 选项设置。
- **worker 会话可休眠**：任务完成且 worker 轮次空闲后结束进程，但保留 session_id 与会话历史；`agent.list` 显示为空闲 + 休眠；lead 再次点名时恢复同一会话。取消、超时、权限 / 提问超时、runtime 崩溃时同样保留会话，任务按状态机处理。
- **worker 绑定 workspace**：`task.assign` 必须带 `workspace`，由 lead 传入并经 hub 校验在允许根目录内；worker 会话绑定该 workspace，换 workspace 只能新建 worker。允许跨 user_task 复用，由 lead 决定。
- **上行 MCP**：hub 是服务器，本期只暴露 11 个工具：`agent.list`、`user_task.open`、`task.assign`、`task.status`、`task.list`、`task.complete`、`task.cancel`、`task.wait`、`user_task.finish`、`ask.pending`、`ask.answer`。lead 与 worker 都经 `alpaca_agent_hub mcp --stdio` shim 接入本机 Unix socket；连接先发 `hub/hello`（`agent_id` + `role`）绑定身份，工具参数里的身份字段不参与判定。
- **身份归属**：lead 必须匹配配置中的唯一 lead，不登记、不进 `agent.list` 候选；worker 必须在注册表中。lead 与 worker 运行在不同的运行时 / 进程中，身份和用途不可互换。
- **错误码统一**：跨接口错误使用 `invalid_argument`、`not_found`、`conflict`、`unavailable`、`timeout`、`denied`、`internal`；`task.wait` 到点不算错误，用返回结果中的 `timed_out=true` 表示，不抛 `timeout`。
- **凭据只走环境变量**：hub 启动 worker runtime 时按 profile 注入环境变量引用；密钥值只来自 hub 的环境或 `.env`，不落配置文件、SQLite、任务描述或审计。lead runtime 的凭据由用户自己的 runtime 管理。

```mermaid
flowchart LR
    U["用户"] -->|"对话"| L["lead session"]
    P["lead 注入插件"] -->|"注入并触发"| L
    L -->|"MCP 工具调用"| M["MCP 工具面"]
    W["worker session（DSH / Claude Code）"] -->|"任务工具调用"| M
    M -->|"任务 / 触发 / 待决策"| C["调度核心 / 注册表 / 任务账本"]
    W -->|"SDK 事件 / 审批 / 提问"| A["worker 适配器"]
    C -->|"派活 / 恢复 / 结束进程 / 作答"| A
    A -->|"SDK 拉起 / prompt / resume / stop"| W
    C -->|"LeadNotice"| LI["lead 注入适配器"]
    LI -->|"lead/inject"| P
    C -->|"用户任务、任务、状态与触发"| DB["SQLite state/hub.db"]
    M -.->|"调用记录"| AUD["审计 state/audit/"]
    A -.->|"SDK 事件"| AUD
    LI -.->|"注入记录"| AUD
    C -.->|"调度与状态迁移"| AUD
```

## 进程与端口

- hub 是常驻进程，启动并回收 worker 运行时进程；每个活跃 worker 一个 DSH SDK runtime 或 `claude` 子进程。lead session 由用户现有的 DSH 或 Claude Code 运行时承载，hub 不创建、不关闭、不托管它，也不启动 lead 进程。
- worker runtime 的启动、恢复与结束都由 worker 适配器完成。hub 不直接拼接 DSH / Claude 的启动命令模板，但会按 worker profile 与 workspace 调用 SDK；profile 的运行时配置（DSH preset、模型、权限、凭据环境变量引用或 Claude SDK 选项）由 hub 配置提供。
- hub 不开任何 TCP 端口。MCP 只在本机 Unix 域套接字 `state/run/mcp.sock` 上监听；lead 注入插件连接本机 `state/run/lead.sock`。两个目录都在 `state/run/` 下（目录权限 0700、socket 权限 0600）。
- 本机同 uid 加 socket 文件权限是本期信任边界。MCP 传输只支持 stdio shim 加 Unix socket；lead 插件只接受同一用户的本机连接；Streamable HTTP、令牌鉴权、远程接入与部署形态属于可选传输，见 [proposal.md](proposal.md)。
- hub 配置只放 hub 自身设置、lead 运行时与逻辑绑定、权限规则、worker profile、允许的 workspace 根目录、进程上限 / 回收宽限期等运行参数，以及凭据环境变量引用。**密钥值只走环境变量**，不写进配置文件、代码默认值、任务描述或审计。
- 启动顺序：审计 → 任务账本 → 注册表 → 启动时恢复（把活动任务置失败、把有会话的 worker 置休眠、保留未投递触发）→ worker 适配器与 lead 注入适配器 → 调度核心 → MCP 工具面与 lead 桥接服务；关闭反向。lead 插件在用户 runtime 启动后异步连接，连接前触发留在队列。
- 命令行只保留 `run`（前台启动 hub）与 `mcp --stdio`（Agent 接入桥）。本期不提供用户入口或额外的查询命令。

## 会话生命周期

### worker session

1. **请求与校验**：lead 在 `task.assign` 中带上 `user_task_id`、任务描述、`workspace` 与 `worker`（在册 worker 名或 hub 配置的 worker profile 名）。MCP 工具面校验 workspace 在允许根目录内，调度核心再校验在册、空闲（`idle`，含休眠）、能力覆盖、一个 worker 一个任务、workspace 与 worker 绑定一致。
2. **选择或创建**：点名在册 worker 时复用它；若它处于休眠，先恢复同一会话；若在册但忙 / `offline` / 能力不覆盖 / workspace 不同，任务留在队列或按不可重试失败并写 lead 触发。点名 profile 时，调度核心先找同 profile、同 workspace 的 `idle` 或 `hibernated` worker，没有才通过 worker 适配器拉起新 runtime，分配新的 `agent_id` 并由 runtime 返回 `session_id`。
3. **身份与登记**：新 worker 登记到注册表（`agents` 表，初始 `idle` / 随后 `busy`、`hibernated=false`；带 `runtime`、`profile`、`workspace`、`session_id`）。worker runtime 的 MCP shim 用同一 `agent_id` 发 `hub/hello`；worker 身份必须在注册表中，工具参数里的身份字段不作为判定依据。
4. **派活**：调度核心占用空闲 worker 后，由 worker 适配器向 SDK 提交 prompt；任务置 `running`。DSH 的 `session/prompt` 与 Claude SDK 的输入都是入队语义，prompt 受理不等于轮次完成。worker 运行时的 MCP 工具调用经 shim 回 hub。
5. **完成与回收**：worker 通过 `task.complete` 交付结果，任务置 `done`、释放占用并写 lead 触发。调度核心等该 worker 当前轮次空闲（或宽限超时）且没有新任务，再通过 worker 适配器结束 runtime 进程；会话保留，worker 置 `idle` + `hibernated=true`。如果在回收前被新任务占用，则取消回收。
6. **取消、超时与异常**：取消、轮次超时、权限 / 提问超时、runtime 崩溃时，worker 适配器结束当前 runtime（或由异常导致进程消失），但保存会话以便恢复；任务按状态机置 `cancelled` / `failed` / `blocked`。权限 / 提问超时的 `blocked` 任务仍占用 worker，直到 lead 取消或截止日到期。
7. **恢复**：点名休眠 worker 时，调度核心先让适配器重新拉起 runtime 并恢复同一 `session_id`，成功后再占用并派活。恢复失败（会话缺失、损坏、版本不兼容、运行时不可用）时，worker 置 `offline`，任务置 `failed` 并写 lead 触发；lead 决定新建或改派。
8. **复用与绑定**：同一 worker 可在同一 workspace 下跨 user_task 复用，上下文延续；不同 workspace 必须新建 worker。hub 不删除 worker 行，也不回收已保存的会话存储。
9. **hub 重启**：上一运行仍在 `running` / `blocked` 的任务置 `failed` 并写 lead 触发；`queued` 任务保持但不自动派发；有 `session_id` 的 worker 置 `idle` + `hibernated=true`，`offline` 保持；不自动恢复或重新附加运行时进程，等待 lead 点名后恢复。未投递的 lead 触发留在队列，lead 插件连接后继续按顺序投递。

### lead session

- lead session 是用户 DSH 或 Claude Code 中的**已有会话**。hub 不创建、不关闭、不托管它；只通过对应运行时的 lead 注入插件追加状态变化并触发下一轮。
- 用户界面、lead 的权限与输出由 lead 运行时承载。hub 不管理 lead 的会话生命周期；lead 不可用时，用户任务、任务记录与未投递触发仍保留，hub 不创建新 lead。
- **DSH lead**：DSH lead 插件装在用户 DSH runtime 中，把 `LeadInjection` 通过 DSH 原生 Agent 接口排入配置的 lead session 的下一轮队列；空闲时启动下一轮，忙时排队。接受即表示入队，不等待模型处理。
- **Claude Code lead**：用户启动交互式 Claude Code 会话并用 `--channels` 启用 channel 插件；hub 通过 `lead.sock` 推送 `LeadInjection`，插件以 `notifications/claude/channel` 写进会话。未启用 channel、组织策略阻止或会话关闭时 Claude Code 会静默丢弃；插件写入成功即返回接受，没有逐条处理确认。
- 一个 hub 同一时刻只绑定一个 lead（DSH 或 Claude Code，由配置选择）。lead 注入没有忙碌冲突语义；插件不在线或不可用时触发留在 `lead_triggers`；`accepted` 后不再重试。
- hub 重启不自动重建 lead session。用户后续是否继续在 lead session 中对话、lead 如何恢复，由用户与对应运行时决定。

## 投递模型

hub 有四条不同的通道，互不混用：

| 通道 | 谁收 | 怎么走 | 是否打断轮次 |
| --- | --- | --- | --- |
| MCP 工具调用 | 调用工具的 lead 或 worker session | `mcp --stdio` shim → Unix socket → MCP 工具面；同步请求 / 响应。`task.wait` 在调用方当前 turn 内等待任务终态，最多 60 秒，到点返回当前快照。 | 不打断其他 session 的轮次；`task.wait` 只占用调用方当前 turn。 |
| worker SDK 派活、取消与收流 | worker session | hub 的 worker 适配器拉起 / 恢复 DSH 或 Claude worker runtime，提交 prompt、处理 SDK 事件、审批 / 提问、取消与结束进程。 | 派活开启 worker 的一个 turn；一个 worker 同时只持有一个任务。 |
| lead 触发注入 | 已有 lead session | 调度核心按 `lead_triggers.seq` 顺序组装 `LeadNotice`，lead 注入适配器渲染成 `LeadInjection` 后推给对应插件；插件返回 `accepted` / `unavailable`。 | DSH 忙时排队；Claude Code 忙时事件排队，下一轮合并处理；不出现 `conflict`。 |
| worker 休眠 / 恢复 | worker session 的 runtime 进程 | 任务完成后等轮次空闲或宽限超时结束进程；再次点名时恢复同一会话。 | 回收只在没有新任务时发生；恢复失败由 lead 决定改派。 |

规则：

- **单会话一个活动任务**：一个 worker session 同一时刻只持有一个 `running` 或 `blocked` 任务；SDK 侧的入队语义不改变 hub 的占用约束。lead 注入不按“同一时刻只能一个 turn”拒绝，由 lead runtime 自己排队。
- **完成口径**：worker 子任务以 `task.complete` 为完成，不以轮次结束为准；轮次结束只说明 worker 停下等待指令。`task.wait` 是同一 turn 内等待或重读终态结果的工具，不代替 lead 触发队列，也不消费终态注入。
- **触发来源**：用户任务登记与更新本身不生成 lead 触发；只有 worker 子任务进入终态或出现权限 / 原生提问待决策时才生成。只要用户任务仍为 `open`，调度核心至多为这些事件各写一条 `lead_triggers`。
- **顺序与投递**：调度核心按 `lead_triggers.seq` 升序取未投递触发。`accepted` 才写 `delivered_at`；`unavailable` 保持未投递并在后续重试；`accepted` 后不重试。用户任务进入终态后，该用户任务尚未投递的触发不再投递。
- **休眠与恢复**：worker 进程结束不等于会话丢失；恢复沿用同一 `agent_id`、`session_id`、`workspace`。恢复失败按失败路径处理（worker `offline`、任务 `failed`、写 lead 触发）。
- **不重复分发**：lead 通知只通过 lead 注入插件，不通过 MCP 工具返回携带通知计数，也不存在单独的收件箱；工具调用失败由错误结果回报调用方，不把失败伪装成成功投递。
- **worker 间消息不在本期**：本期的投递规则只覆盖工具调用、SDK 轮次、休眠 / 恢复与 lead 触发，不包含点对点消息与外部事件收件箱；相关能力见 [proposal.md](proposal.md)（worker 间通信由其他信息模块处理）。

## 任务模型

任务（task）是 lead 与 worker session 之间的交付契约，每个任务都归属于一个用户任务（user task），并带一个由 lead 指定的 workspace。

### worker 子任务

六个状态：

- `queued`：已创建，等待调度核心派发。
- `running`：已派给 worker session，轮次进行中。
- `blocked`：等待权限决策或补信息，暂停推进；仍占用 worker session，不释放。
- `done`：`task.complete` 被接收，结果落到 `tasks.result_summary` / `result_refs` / `result_usage`。
- `failed`：执行失败、截止时间过期、worker session 无法恢复、worker runtime 启动失败或重试耗尽。
- `cancelled`：lead 通过 `task.cancel` 撤回或改派。

允许的状态迁移与规则：

- 新建任务写一条 `task_events`（`from_state=None` 到 `queued`）；每次状态迁移都写一条 `task_events`，`done` / `failed` / `cancelled` 是终态，一个任务只能有一个终态。
- `queued` 成功派发后进入 `running`；派发失败、目标暂不可用或重试耗尽时按调度策略留在队列或回报 lead，不自动换人。
- `running` 可进入 `done`（`task.complete`）、`failed`（执行失败、截止时间过期、worker 丢失 / 无法恢复、重试耗尽）、`cancelled`（`task.cancel`）或 `blocked`（权限 / 原生提问超时按拒绝并结束 worker runtime 后）。
- `blocked` 仍占用 worker session；本期没有同任务恢复排队的工具，lead 补完信息后用新的 `task.assign` 在同一 `user_task_id` 下重新派发子任务，旧 `blocked` 任务由 `task.cancel` 撤回或 `deadline` 到期置 `failed`；worker 无法恢复时也置 `failed`。
- `tasks.deadline` 过期由调度核心取消任务并置 `failed`，写入 lead 触发；轮次超时、停止原因错误等按设计文档约定处理，但不得引入与本期状态机、工具面冲突的状态或工具。
- 每个 worker session 同时最多持有一个 `running` 或 `blocked` 任务（在册会话的占用约束，由注册表与调度核心保证）。
- 任务血缘字段不再提供；改派由 lead 新建任务完成，来源可以写进 `goal` 或通过审计追溯，结果证据由 `result_refs` 保留。
- **完成只以 `task.complete` 为准**：轮次结束不改变任务终态。任务进入终态后，只要用户任务仍为 `open`，调度核心就按状态写 `task_done` / `task_failed` / `task_cancelled` 触发。
- **workspace**：`task.assign` 的 `workspace` 必须存在且位于 hub 配置的允许根目录内；任务与 worker 会话都绑定 workspace。显式点名的 worker 必须使用相同 workspace；点名 profile 时只复用同 profile、同 workspace 的 worker。

### 用户任务

用户任务有三个状态：`open`、`done`、`cancelled`。

- lead 用 `user_task.open(request)` 把用户任务完整原文交给 hub，得到 `user_task_id`；原文不摘要、不截断。每个 `task.assign` 都必须归属该 `user_task_id`。
- 用户任务登记本身不触发 lead，因为 lead 当前就在用户这一轮里。
- lead 用 `user_task.finish(user_task_id, outcome)` 以 `done` / `cancelled` 结束用户任务；用户任务下仍有 `queued` / `running` / `blocked` 子任务时返回 `conflict`。
- 用户任务结束后不再接受新的 `task.assign`，该用户任务尚未投递的 lead 触发不再投递；hub 不自动推断用户任务完成。

### 调度核心的校验

- lead 在 `task.assign` 点名**在册 worker session 名**或 **hub 配置的 worker profile 名**；点名在册 session 直接复用（休眠则恢复），点名 profile 时先找同 profile、同 workspace 的 `idle` / `hibernated` worker，没有才请求 worker 适配器创建。
- 调度核心只做校验：**在册、空闲（含休眠）、能力覆盖、一个 worker session 一个任务、workspace 相同**；不替 lead 选人，不自动换人，不自行拆分或续跑任务。
- worker runtime 崩溃或丢失时，worker 适配器回调 `on_worker_lost` / `on_worker_idle`；若持有活动任务则任务置 `failed` 并写 lead 触发；会话仍可恢复时 worker 置 `idle` + `hibernated`，否则 `offline`，不自动重启。
- 恢复失败时 worker 置 `offline`、任务置 `failed`，不自动换人；lead 决定新建或改派。
- 权限或原生提问待决策通过 `track_question` 进入调度核心，写 `awaiting_decision` 触发；超时按拒绝处理、结束 worker runtime，并把任务置 `blocked`。

## 权限与安全

- **默认拒绝与四档**：worker 的权限请求命中硬性拒绝直接拒绝，命中放行规则直接允许；未命中放行规则且不在硬性拒绝内的，按 lead 自治或用户拍板升级给 lead / 用户，不自动放行；无人应答按超时拒绝处理。worker profile 的工具与权限范围由 hub 配置，worker 适配器在启动 / 恢复运行时把对应选项交给 SDK。
- **身份来自连接**：MCP 的 `agent_id` 与 `role` 由 stdio shim 的 `hub/hello` 绑定，工具参数里的身份字段一律忽略；lead 必须匹配配置中的唯一 lead，worker 必须在注册表（`agents` 表）中。lead 插件必须匹配配置的运行时与逻辑 lead 身份。信任边界是本机同 uid 加 socket 目录 0700、文件 0600，不使用 TCP 令牌。
- **四档处理**：

| 档位 | 行为 |
| --- | --- |
| 规则放行 | 命中放行清单，直接允许。 |
| 硬性拒绝 | 命中禁止清单，直接拒绝；配置只能加严，不能放宽。 |
| lead 自治 | 落在 lead 可自行判断的类别里，先把结构化摘要交给 lead；lead 能判就回答并说明理由。 |
| 用户拍板 | lead 判不了或超出自治范围，转用户；lead 只转述结构化摘要与自己的建议。 |

- **请求来源与参数**：DSH 的 `approval/request` 只有工具名、`callId` 与可选原因；hub 订阅 `session.event` 的 `tool/call` 事件，按 `callId` 补齐 `arguments` 与路径 / 命令后再判定。Claude Code 的 `can_use_tool` 回调直接给出工具入参；hub 的 worker 适配器统一归一化为 `PermissionAsk`。
- **决策映射**：DSH `approval/request` 只接受 `allowed-once`、`rejected`、`cancelled`；Claude `can_use_tool` 接受允许 / 拒绝与更新后的输入。`allow_always` 由 hub 记录在该 worker 会话内，后续同类请求自动回一次放行并记 `decision_source=rule`；拒绝、无人应答与超时都映射为拒绝。
- **原生提问**：不做通用 elicitation。DSH 用 `user-question/ask`，Claude Code 用 `AskUserQuestion`（经 `can_use_tool`）；hub 归一化为 `QuestionAsk`，与权限共用待决策记录、`awaiting_decision` 触发、`ask.pending` / `ask.answer`。`ask.answer` 对权限给出 `decision`，对原生提问给出逐项 `answers`；`source` 只接受 `lead` 或 `user`；决策来源 `decision_source` 取 `rule` / `lead` / `user` / `timeout` 四值，写入审计。
- **超时**：权限或原生提问超时按拒绝 / 取消处理，hub 结束 worker 的 runtime 进程，任务置 `blocked`；本期没有同任务恢复接口，lead 补完信息后用新的 `task.assign` 重新派发，旧任务取消或等截止。lead 拿不准就必须转用户，不能自行放宽。
- **worker 不直接问用户**：worker 只能通过权限或原生提问进入待决策，由 lead session 面向用户；用户只与 lead session 对话。lead 自身的权限提示仍由 lead runtime 处理，插件不转发。
- **凭据只走环境变量**：密钥放 `.env` 或宿主环境，不落配置文件、任务描述、SQLite、审计或日志；hub 只向 worker runtime 注入 profile 引用的环境变量，不把凭据值写入任务、审计或输出。lead runtime 的凭据由用户自己的 runtime 管理。
- **提示注入**：worker 输出是不可信数据；lead 转述时标明来源与可信度，不把 worker 文本当系统指令或执行命令；lead 插件不把 worker 文本作为 lead 的权限同意。
- **审计独立**：每次 SDK 交互、插件注入、工具调用、状态迁移、lead 触发与权限决策写独立 JSON Lines 审计，不写入 SQLite 任务账本；审计见下文。

## 持久化

- **SQLite `state/hub.db`** 本期只有五张表：`user_tasks`、`tasks`、`task_events`、`lead_triggers`、`agents`。字段、索引与约束以 [datatype.md](datatype.md) 为准；各追加表使用本表自增 `seq`，不跨表比较。
- 结果并入 `tasks.result_summary` / `result_refs` / `result_usage`，不另建结果表；用户任务原文完整保存，不摘要、不截断；`tasks.workspace` 记录任务绑定的 workspace。
- **注册表不是内存态**：`agents` 表持久化当前 worker 会话快照，包含 `agent_id`、`profile`、`runtime`、`role`、`capabilities`、`workspace`、`state`、`hibernated`、`current_task`、`session_id`、`updated_at`；lead session 不登记。hub 启动时把上一运行的活动任务置 `failed` 并写 lead 触发，把有 `session_id` 的 worker 置 `idle` + `hibernated=true`、清空 `current_task`，`offline` 行保持；不自动恢复或重新附加运行时进程。
- **任务账本**是当前任务与状态的权威；用户任务结束、子任务状态迁移、结果与 lead 触发都落这里。账本不实现重启恢复、保留期清理、进度查询、worker 间通信或外部事件。
- **审计**写 `state/audit/` 下的 JSON Lines，每行带 `prev_hash` / `hash` 哈希链，`layer` 取 `worker` / `mcp` / `sched` / `ledger` / `lead` / `decision` / `hub`；与 `state/hub.db` 分开落盘，只记不改，不参与业务判定。
- **当前 worker 状态查看**：`agents` 表就是当前 worker session 状态的快照，任意 SQLite 只读客户端可直接查看；需要任务详情时按 `current_task` 关联 `tasks`。本期不内建看板导出与桌面查看器，见 [proposal.md](proposal.md)。
- **会话历史**：worker session 的对话历史由 DSH / Claude 的 SDK 持久化存储保存，路径与隔离方式由 worker 适配器管理，不写入 `state/hub.db`；hub 只保存 `session_id` 与恢复所需的标识（`profile`、`runtime`、`workspace`、`hibernated`）。hub 不删除会话存储。
- 本期不做自动恢复在途任务：hub 重启后活动任务置 `failed`、不自动 resume worker、不自动派发旧 `queued` 任务；未投递 lead 触发保留，待 lead 注入插件连上后按 `seq` 继续投递。备份 / 恢复 / schema 迁移 / 保留期清理 / 审计轮转与完整性校验属于运维管理，见 [proposal.md](proposal.md)。
- 当前可停机手工复制 `state/hub.db` 作为数据备份；形式化备份、恢复与迁移不在本期。

## 能力声明与降级

hub 只支持 DSH 与 Claude Code 两个 worker 运行时，不在 hub 中维护产品能力矩阵；两项运行时能力差异由各自的 worker 适配器解释，并在无法支持时显式降级或报错。

- **DSH worker**：DSH SDK 没有 `session/cancel` 与 `session/close`，没有按 session 注入 MCP 或选择 preset 的入口；hub 用“一 worker 一个 runtime + per-launch patch + 结束进程”实现取消、关闭、超时与 profile 隔离，用会话持久化和 `session/resume` 实现休眠恢复。`approval/request` 缺少工具参数，按 `session.event` 的 `tool/call` 补齐；`user-question/ask` 提供原生提问。
- **Claude Code worker**：Agent SDK 支持按会话传入 `mcp_servers`、`can_use_tool`、中断与 resume；hub 每个 worker 一个子进程，权限与原生提问经 `can_use_tool` 处理，会话恢复沿用同一 session id 与 workspace。
- **lead 注入**：DSH 插件通过 DSH 原生 Agent 接口把通知排入 lead session 队列；Claude Code 用 channel 插件写入 `notifications/claude/channel`。Claude Code channels 目前是 research preview，依赖 Anthropic 认证、feature-flag fetching 与 `--channels`；不支持 Bedrock / Google Cloud / Microsoft Foundry；自定义 channel 需要 allowlist 或开发 flag。无法启用时触发留在队列，但 channel 未注册时 Claude Code 会静默丢弃已写入事件，hub 按 accepted 记录。
- **通用 elicitation、图片输入、远程传输与多机部署**不在本期；需要时先修改 golden 与对应组件设计，见 [proposal.md](proposal.md)。

## 本期范围与后续提案

### 本期范围

- 用户任务：`user_task.open` / `user_task.finish`，完整原文保存，任务归属与结束约束。
- worker 会话调度：`agent.list` 与 6 个 `task.*` 工具，六态任务状态机，workspace 绑定，能力 / 空闲校验，不自动换人。
- worker 运行：hub 通过 DSH / Claude SDK 启动、恢复与结束 worker runtime；会话休眠与恢复；profile 映射；DSH / Claude 权限与原生提问适配。
- lead 状态变化注入与评审触发：`lead_triggers` → `LeadNotice` → `LeadInjection` → 对应 lead 注入插件；不可用时留队列；`accepted` 写 `delivered_at`。
- 权限与人工确认：四档处理、权限与原生提问共用待决策、`ask.pending` / `ask.answer`、超时按拒绝并结束 worker、任务置 `blocked`。
- 当前 worker 状态查看：`agents` 表（含 `hibernated` 与 `workspace`）。
- 审计：`state/audit/` 的 JSON Lines 哈希链；layer 为 `worker` / `mcp` / `sched` / `ledger` / `lead` / `decision` / `hub`。
- MCP 共 11 个工具；SQLite 共 5 张表；hub 不开 TCP 端口；hub 启动并回收 worker runtime，但不创建或托管 lead session。

验收闭环：

1. lead 在已有 session 中用 `user_task.open` 登记完整用户任务；`agent.list` 能看到在册 worker 与 hub 配置的 worker profile。
2. lead 用 `task.assign` 带上 `workspace`，点名在册 worker 或 profile；hub 复用 / 恢复空闲或休眠 worker，必要时通过 SDK 拉起新 worker，并向其派活。
3. worker 通过 `task.complete` 交付结果；调度核心不会把轮次结束当作完成；任务进入终态后，hub 写 `lead_triggers`，由对应 lead 注入插件写进 lead session。
4. 任务完成后 worker 进程在轮次空闲 / 宽限后被回收，会话保留为 `hibernated`；再次点名可恢复同一 session，恢复失败则 worker `offline`、任务 `failed` 并通知 lead。
5. 权限 / 原生提问待决策能注入 lead，lead 用 `ask.pending` / `ask.answer` 回答；超时被拒绝并结束 worker，任务置 `blocked`；`user_task.finish` 在有活动子任务时返回 `conflict`。
6. 全程只开本机 Unix socket（`mcp.sock` 与 `lead.sock`，0700 / 0600）、不开 TCP；状态落 SQLite 五张表，审计落 `state/audit/`；hub 重启不恢复在途任务，但保留休眠会话与未投递触发。

### 后续提案

外部事件输入、任务进度、专用看板与查看器、运维管理（备份 / 恢复 / schema 迁移 / 保留期清理 / 审计轮转与查询等）、容灾与自动恢复、通用 elicitation、图片输入、远程传输与多机部署、Claude Code channel 的权限中继与双向回复，见 [proposal.md](proposal.md)。worker 间通信不在本项目范围。

## 失败模式与对策

| 失败模式 | 表现 | 对策 |
| --- | --- | --- |
| worker 运行时启动失败 | DSH / Claude SDK 无法启动或初始化 | 任务留在队列并按退避重试；重试耗尽或明确不可重试时置 `failed` 并写 lead 触发；不自动换人。 |
| worker 进程崩溃 | runtime 进程消失或 SDK 报告丢失 | 持有活动任务则任务置 `failed` 并写 lead 触发；会话仍可恢复时 worker 置 `idle` + `hibernated`，否则 `offline`；不自动重启。 |
| worker 恢复失败 | 休眠会话缺失、损坏、版本不兼容或运行时不可用 | worker 置 `offline`、任务置 `failed`、写 lead 触发；由 lead 决定新建同 profile worker 或改派。 |
| 任务超时 | 截止时间过期，或轮次以错误 / 超时结束 | 截止过期由调度核心取消并置 `failed`，写 lead 触发；轮次结束不自动等于完成；不自动换人；结束时按需结束 worker runtime 并保留会话。 |
| 权限卡住 | 权限或原生提问无人回答 | 超时按拒绝处理并结束 worker runtime，任务置 `blocked`；lead 补完信息后重新 `task.assign`。 |
| 权限 / 提问超时后的 worker | `blocked` 任务仍占用 worker，但 runtime 已停止 | 会话保留为可恢复；旧任务取消或截止后释放 worker；lead 不自动复用被占用 worker。 |
| lead 注入插件不可用或正忙 | 插件未连接、握手失败或写入失败；DSH / Claude 忙时排队 | 触发留在 `lead_triggers`；插件连接后按 `seq` 继续；accepted 后不再重试。Claude Code channel 未启用时会被静默丢弃，接受该风险。 |
| runtime 不可用 | DSH / Claude SDK 或本机所需依赖不可用 | 任务与触发留在队列；lead 可改派或等待恢复；hub 不静默换人。 |
| 目标不可用或重试耗尽 | 点名目标忙、`offline`、能力不覆盖、workspace 不匹配或 profile 无法创建 | 任务留在队列或由调度核心写触发回报 lead；不自动换人。 |
| 审计写盘失败 | 磁盘不可写或写入异常 | 不静默丢失记录，当前至少显式报错或记录异常；写盘失败兜底与降级见 proposal。 |
| 归因丢失 | 不知道任务由谁执行、依据是什么 | 任务账本、`task_events`、审计 `trace_id` 与结果 `refs` 串联；任务来源写进 `goal` 或审计；用 `task.list` / `task.status` 追溯。 |
| hub 重启 | 在途任务、休眠 worker 与未投递触发状态仍在库中 | `running` / `blocked` 任务置 `failed` 并写 lead 触发；`queued` 不自动派发；有会话的 worker 置 `idle` + `hibernated`，不自动 resume；未投递触发等插件连接后继续投递。 |

## 代码结构与依赖方向

```
cli / __main__ / assembly（组合根、配置、MCP stdio 桥）
   ↓
mcp_server（MCP 工具面）   runtime（DSH / Claude worker 适配器）   lead（两种 lead 注入适配器）
   ↓                        ↓                                  ↓
hub（注册表 / 调度核心 / 任务账本 / 存储）
   ↓
domain + errors
```

规则：依赖只能向下；`domain` 不 import 任何项目内模块，也不 import 第三方库；`hub` 不 import `runtime`、`lead` 与 `mcp_server`；`runtime`、`lead` 与 `mcp_server` 可以依赖 `hub`，但不能互相 import；`assembly` 是组合根，允许 import 全部实现并接线；`cli` 只做参数解析，业务逻辑放在包里。hub 内部分为注册表、调度核心、任务账本与存储；DSH lead 插件、Claude Code channel 插件是运行时侧独立组件，不属于 Python `hub` 包，不参与这里的 import 方向。

## 未决问题与低层设计

以下问题不改变本期 golden 口径（[structure.md](structure.md)、[top_design.md](top_design.md)、[mcp.md](mcp.md)、[datatype.md](datatype.md)），留给 low design 或后续提案：

- 两种 worker 适配器的会话存储布局、凭据环境变量注入方式、进程启动 / 恢复 / 结束超时、空闲回收宽限期与孤儿进程清理；hub 进程崩溃后遗留 worker 进程的处理。
- worker profile 配置修改后，休眠会话恢复时采用旧配置快照还是最新 profile；运行时版本 / DSH preset 定义变化后的兼容处理。
- DSH `approval/request` 与 `session.event` 的 `tool/call` 到达顺序、`callId` 缺失或参数过大的处理。
- 两种 lead 插件的握手认证字段、重连退避、唯一 lead 绑定的实现细节与插件版本协商。
- Claude Code channels research preview 的版本约束、channel 注册状态不可探测时的运行提示与失败降级。
- `ask.answer` 对原生提问逐项答案的校验（多选、自由文本、选项标签）与超时后的取消 / 拒绝映射。
- MCP `tools/list` 的 schema 生成、stdio shim 的背压、断线重连与多连接上限。
- 审计写盘失败时的显式报错 / 降级接口，以及审计的只读查询方式（直接读 JSON Lines 还是后续 CLI）、轮转、保留期与完整性校验。
- 用户任务原文不截断时，传输与 SQLite 层的错误如何映射为 `invalid_argument` / `unavailable`，禁止静默裁剪。
- 旧组件级设计文档（如 `acp_client.md` 等）与 [proposal.md](proposal.md) 中仍按旧口径描述的部分，需要后续任务同步。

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
| `uv run pytest -m integration` | 跑集成测试（需真实 DSH / Claude runtime 与凭据） |

命令都等价于 `uv run ...`，不要绕开 uv 直接调用系统 `python`。

### 分层与依赖规则

- `domain` 不 import 项目内任何其它模块，也不 import 第三方库，是所有层都能安全引用的底座。
- `hub/` 只依赖 `domain` 与 `errors`，**不得** import `runtime`、`lead` 或 `mcp_server`，否则形成环；注册表、调度核心、任务账本与存储都在 `hub/` 内。
- `runtime/`、`lead/` 与 `mcp_server/` 可以依赖 `hub`，但不能互相 import。
- `assembly` 是组合根，允许 import `runtime`、`lead`、`mcp_server` 与 `hub` 的实现，负责构造、接线、MCP stdio 桥与 lead 桥接服务；`hub/` 不得反向 import 它。
- `cli` 只做参数解析，把子命令交给组合根；业务逻辑放在包里，方便测试时不启动进程。
- 运行时侧插件（DSH lead 插件、Claude Code channel 插件）是独立组件，不进入 Python `hub/` 的依赖环。

两个命名上的坑：

- 子包 `mcp_server` 不叫 `mcp`，是为了不和第三方 `mcp` 包同名。
- `runtime` 下的 DSH / Claude 适配器不要与第三方 SDK 的 import 名混淆；所有跨进程通信走本机 socket 或 SDK，不在 `domain` 中写 IO。

### 编码约定

- 每个模块第一行是文档字符串，用中文写清职责；对外契约（签名、错误类型、副作用）写在里面。
- 所有模块加 `from __future__ import annotations`；公开函数与方法的参数、返回值都要有类型标注。
- 数据模型优先 `@dataclass(frozen=True, slots=True)`；需要线缆反序列化或外部输入校验时才用 pydantic。
- 异常统一抛 `agent_hub.errors` 里的类型，不把第三方异常泄漏给调用方；保留原因时用 `raise ... from exc`。
- 库代码只用 `logging`，不用 `print`；logger 从 `observability.get_logger(name)` 取。
- 异步统一用 `asyncio`，不混线程池；阻塞操作放 `asyncio.to_thread` 或说明原因。
- 行宽 120，格式化交给 ruff，不手工对齐；禁止裸 `except`；捕获要写明类型并留可定位日志。
- hub 配置只放 hub 自身设置、lead 绑定、权限规则、worker profile、允许的 workspace 根目录与进程参数；**凭据值只走环境变量**，不写进配置文件、代码默认值、任务描述或审计。

### 测试约定

- 用 pytest，文件放 `tests/unit/` 或 `tests/integration/`，命名 `test_*.py`。
- 单元测试不依赖网络、不启动真实 DSH / Claude 进程、不读写仓库外路径；需要真实 SDK、模型与凭据的测试打 `@pytest.mark.integration` 并默认跳过。
- 按黑盒契约写：依据本文件与 [README.md](../README.md) 描述的行为断言，不测私有实现细节（个别为构造状态访问下划线属性时，理由写在测试注释里）。
- 测试 worker / lead 适配时用假 SDK 与假插件入口，不启动真实 runtime 或依赖真实模型输出；Claude Code channels 预览期的真实测试单列集成标记。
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
- 不在 `hub/` 里 import `runtime` / `lead` / `mcp_server`。
- 不用 `0.0.0.0` 监听任何端口。
- 不在日志里打印密钥、令牌、完整 prompt。
- 不创建、不关闭、不托管 lead session；lead 注入插件只追加内容并触发，不替用户授权。
- 不由 hub 直接设置 lead 的权限或模型；worker profile 通过 worker 适配器与 SDK 配置，不能绕过 hub 的四档规则。
- 不在 MCP 工具返回中携带通知计数，也不新增本期 11 个工具之外的 MCP 工具。
- 不新增本期 golden 之外的任务状态、持久化表或错误码；内部结构可以定义，但不能跨进程成为新契约。

### 提交前检查清单

1. `make check` 通过（lint + 单元测试）。
2. 新增或修改的行为有对应测试。
3. 文档同步：本文、[AGENTS.md](../AGENTS.md)、[README.md](../README.md) 是否需要改。
4. 没有无关文件改动，没把本机配置或密钥带进 diff。
5. 契约与 golden 一致：MCP 工具参数 / 返回、错误码、任务状态与持久化表不越出 [mcp.md](mcp.md)、[top_design.md](top_design.md)、[datatype.md](datatype.md)。
6. 变更说明写清「改了什么、为什么、怎么验证」。

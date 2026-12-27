# alpaca_agent_hub 架构设计

> 一句话：hub 是常驻中枢进程，用 DSH 与 Claude Code 的原生 SDK 拉起 worker 运行时、派活与收流，并把 worker 的状态变化经对应的 lead 注入插件写回已有的 lead session；向上用 MCP（Model Context Protocol，模型上下文协议）为 lead / worker 提供任务与人工决策工具。worker 会话绑定 workspace，任务完成后结束运行时进程但保留会话，之后可按需恢复；状态落 SQLite，审计另落文件，hub 与插件只走本机 IPC，不开 TCP 端口。worker 之间的通信不在本项目范围，后续由其他信息模块处理。
> 本期只保留用户任务、worker 会话调度与休眠恢复、lead 状态变化注入与评审触发、权限与原生提问、当前 worker 状态查看和审计。外部事件输入、进度、专用看板、运维与容灾等见 [proposal.md](proposal.md)。规格见 [spec.md](spec.md)，接口见 [top_design.md](top_design.md)，数据结构见 [datatype.md](datatype.md)，MCP 工具见 [mcp.md](mcp.md)，速查见 [../AGENTS.md](../AGENTS.md)。

## 角色与边界

| 角色 | 是什么 | 硬约束 |
| --- | --- | --- |
| 用户 | 通过 lead session 提出用户任务的人 | 只与 lead session 对话，不直接访问 hub |
| lead session | 用户当前打开的 DSH 或 Claude Code 会话 | 唯一用户接口；hub 不创建、不关闭、不托管它，只经 lead 注入插件追加状态变化并触发下一轮 |
| lead 注入插件 | 装在 lead 运行时的 DSH 插件或 Claude Code channel 插件 | 只把 hub 推送的 lead 触发写进 lead session；不管理 worker，不提供 worker profile，不注册工具；写入成功即返回接受，不等待模型处理 |
| worker session | 由 hub 通过 SDK 拉起并登记的运行时会话 | 绑定 worker profile 与 workspace；一次只持有一个任务；也是 MCP 客户端；进程结束后仍可保留上下文并恢复 |
| worker 运行时 | 承载 worker session 的 DSH runtime 或 Claude Code SDK 子进程 | 每个活跃 worker 一个进程；hub 负责启动、结束与恢复；进程消失后会话历史由适配器保存 |
| hub | 常驻中枢进程 | 启动并回收 worker 运行时，管理 worker 会话、任务、触发与待决策；是 MCP 服务器与 lead 注入客户端；不启动、不拥有、不关闭 lead session，也不提供用户入口 |
| worker profile | hub 配置中的 worker 画像 | 给出运行时类型、能力、工具与权限，以及 DSH preset / 模型 / 权限或 Claude SDK 选项的映射；不在 SQLite 建表 |

hub 只做三件事：**派活**（按 lead 点名的 worker session 或 worker profile 选择、恢复或创建 worker，拉起对应 SDK runtime 并下发任务）、**记账**（用户任务、子任务、结果、会话与审计）、**触发**（worker 终态或待决策时，把 `LeadNotice` 交给 lead 注入适配器，由对应插件写进 lead session 并启动下一轮）。它不替 Agent 思考，也不替 lead 或用户拍板；它启动并回收 worker 进程，但不托管 lead session。

## 整体架构

```mermaid
flowchart LR
    U["用户"]
    subgraph LEAD["lead 运行时（DSH 或 Claude Code，二选一）"]
        L["lead session"]
        LP["lead 注入插件"]
    end
    subgraph HUB["hub 进程"]
        direction TB
        MCP["MCP 工具面"]
        CORE["调度核心"]
        REG["注册表"]
        WAD["worker 适配器"]
        LIA["lead 注入适配器"]
        LEDGER["任务账本"]
        AUD["审计日志"]
    end
    subgraph WR["worker 运行时（每个活跃 worker 一个进程）"]
        W["worker session"]
    end
    CFG["hub 配置"]
    DB["SQLite state/hub.db"]
    AF["审计文件 state/audit/"]

    U -->|"对话"| L
    L -->|"回复"| U
    L -->|"工具调用"| MCP
    W -->|"任务工具调用"| MCP
    W -->|"SDK 事件 / 审批 / 提问"| WAD
    WAD -->|"SDK 拉起 / prompt / resume / stop"| W
    CORE -->|"派活 / 恢复 / 结束 / 作答"| WAD
    CORE <-->|"占用与状态"| REG
    CORE <-->|"任务与触发"| LEDGER
    CORE <-->|"LeadNotice / LeadDelivery"| LIA
    LIA <-->|"lead/inject 请求与回执"| LP
    LP -->|"注入并触发"| L
    MCP -->|"任务与用户任务"| LEDGER
    MCP -->|"派活 / 取消 / 作答"| CORE
    MCP -->|"在册 worker"| REG
    CFG -->|"worker profiles / 允许根目录"| CORE
    CFG -->|"worker profiles"| MCP
    CFG -->|"lead 绑定"| LIA
    REG -->|"worker 状态"| DB
    LEDGER -->|"任务与触发"| DB
    MCP -.->|"调用记录"| AUD
    WAD -.->|"SDK 事件"| AUD
    LIA -.->|"注入记录"| AUD
    CORE -.->|"调度与迁移记录"| AUD
    REG -.->|"占用与离线"| AUD
    LEDGER -.->|"账本记录"| AUD
    AUD -.->|"追加写入"| AF
```

### 每个框在做什么

- **用户**：在 lead session 中提交完整用户任务、接收 lead 的回复与验收答复；不直接访问 hub。
- **lead session**：DSH 或 Claude Code 中用户当前打开的会话。拆解需求、点名 worker session 或 worker profile、根据原始用户任务与 worker 结果判断；通过 MCP 工具调用 hub，收到插件注入的状态变化后开启下一轮。hub 不创建、不关闭、不托管它。
- **lead 注入插件**：运行时侧组件，DSH 与 Claude Code 各有一个实现：DSH lead 插件把 hub 的注入写进 DSH lead session；Claude Code channel 插件作为 MCP channel server 把事件推进 Claude Code 会话。两者只接收 hub 的 `lead/inject`，接受后即回执；不创建 lead，不管理 worker，不处理 lead 的权限。见 [DSH lead 插件设计](design/dsh_lead_plugin.md) 与 [Claude Code channel 插件设计](design/claude_channel_plugin.md)。
- **worker 运行时 / worker session**：由 hub 按 worker profile 与 workspace 启动的 DSH SDK runtime 或 Claude Agent SDK 子进程，每个活跃 worker 一个。worker session 是该运行时中的执行会话，绑定 profile 与 workspace，一次只持有一个任务；进程结束时保留可用 session_id 恢复的会话历史。
- **MCP 工具面**：校验连接身份与参数，把 lead / worker 的工具调用翻译成对调度核心、注册表、任务账本和 worker 适配器的动作，输出任务快照、用户任务回执与请求响应。`agent.list` 同时给出在册 worker 与 hub 配置的 worker profile。
- **调度核心**：管理任务队列、worker 会话生命周期、回收与待决策。按 lead 点名的对象校验「在册、空闲、能力覆盖、一个 worker 一个任务、workspace 相同」；目标为 profile 时复用同 profile、同 workspace 的 idle / hibernated worker，没有才请求 worker 适配器创建；任务完成后等轮次空闲或宽限超时再结束进程并标记休眠；处理恢复、超时、权限 / 提问超时与会话丢失；向 lead 注入适配器提交触发。
- **注册表**：维护 worker 会话状态，一行一个 session，含 `profile`、`runtime`、`workspace`、`capabilities`、`session_id`、`state`、`hibernated`、占用与 `current_task`，供 `agent.list` 与调度核心读取。lead session 不登记；worker profile 不登记为 session。
- **worker 适配器**：DSH 与 Claude Code 各有一个实现，是 hub 内的运行时适配层。负责用对应 SDK 启动 / 恢复 worker 运行时、下发 prompt、结束进程，并把 SDK 的轮次、空闲、丢失、权限与提问事件翻译成 hub 的 `RoundOutcome`、`PermissionAsk`、`QuestionAsk` 等类型；不写任务账本、不选人、不判定任务完成。
- **lead 注入适配器**：hub 内的 lead 注入客户端，负责插件连接与握手、把调度核心的 `LeadNotice` 渲染成 `LeadInjection`、经本地 `lead.sock` 推给对应插件，并按插件回执返回 `accepted` / `unavailable`。不创建或关闭 lead session，不处理 lead 的权限。
- **任务账本**：把用户任务、worker 子任务、状态迁移、结果与 lead 触发写入 SQLite，供 MCP 工具面与调度核心读取；任务与 worker session 都绑定 workspace；它只存当前状态，发生过什么由审计日志承担。
- **审计日志**：按序记录 hub 内部的信息传递，追加 JSON Lines 并算哈希链；只记不改，不参与业务判定。
- **hub 配置**：给出 lead 运行时与绑定、worker profile（运行时类型、能力、工具、权限、模型 / preset / Claude SDK 选项、凭据环境变量引用）、允许的 workspace 根目录、进程上限与回收宽限期等；不保存密钥值。
- **SQLite `state/hub.db`**：存用户任务、子任务、结果、lead 触发与当前 worker 会话状态；worker profile 从配置装载，不落库。
- **审计文件 `state/audit/`**：存审计 JSON Lines，与 SQLite 分开落盘。

## 一次用户任务：派活与评审

用户在 lead session 中给出完整用户任务。lead 先通过 MCP 的 `user_task.open` 把原文交给 hub 保存，再在 `task.assign` 中带上 `workspace` 与任务描述点名 worker session 或 worker profile。hub 校验 workspace 与目标；目标为 profile 时，调度核心先复用同 profile、同 workspace 的空闲或休眠 worker，没有才通过 worker 适配器用对应 SDK 拉起新 worker；目标为在册 worker 时，workspace 必须与它会话绑定的 workspace 相同。每个子任务进入终态后，调度核心写入 lead 触发，并交给 lead 注入适配器与对应插件写进 lead session，写入「原始用户任务 + 本次子任务结果」并触发下一轮。lead 继续调用 `task.assign` 拆子任务，或调用 `user_task.finish` 结束用户任务。

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant L as lead session
    participant M as MCP 工具面
    participant K as 任务账本
    participant S as 调度核心
    participant R as 注册表
    participant WA as worker 适配器
    participant W as worker session
    participant LI as lead 注入适配器
    participant P as lead 注入插件

    U->>L: 完整用户任务原文
    L->>M: user_task.open(request)
    M->>K: open_user_task(request, meta) -> UserTask
    M-->>L: UserTaskReceipt(user_task_id, open)
    L->>M: task.assign(user_task_id, TaskSpec(workspace), meta)
    M->>K: user_task(user_task_id) / create_task(user_task_id, spec, meta) -> Task
    M->>S: submit(task, meta) -> TaskReceipt
    M-->>L: TaskReceipt(task_id, queued)
    S->>K: task(task_id) / events(task_id)
    S->>R: get(worker) / page(AgentQuery(profile, workspace, idle)) -> AgentPage
    alt 需要新 worker
        S->>WA: open_worker(agent_id, profile, workspace, meta) -> SessionHandle
        WA->>W: 拉起 SDK runtime 并按 profile 配置 MCP / 模型 / 权限
        W-->>WA: SessionHandle
        WA-->>S: SessionHandle
        S->>R: register(descriptor, meta) / occupy(agent_id, task_id, meta)
    else 命中休眠 worker
        S->>WA: resume_worker(agent_id, session_id, profile, workspace, meta) -> SessionHandle
        WA->>W: 重启 runtime 并 resume 同一 session
        W-->>WA: SessionHandle
        WA-->>S: SessionHandle
        S->>R: occupy(agent_id, task_id, meta)
    else 命中在册空闲 worker
        S->>R: occupy(agent_id, task_id, meta)
    end
    S->>K: transition(task_id, running, cause, at, meta, assignee) -> TaskEvent
    S->>WA: prompt(handle, brief, meta, task_id, timeout_s) -> PromptTicket
    WA->>W: SDK session/prompt（入队）
    W->>M: task.complete(TaskResult) -> Ack
    M->>K: attach_result(result, meta, at) -> TaskEvent
    M->>S: release_agent(agent_id, meta)
    S->>K: result(task_id) / append_lead_trigger(user_task_id, task_id, TASK_DONE, at, meta) -> LeadTrigger
    S->>LI: notify_lead(LeadNotice, meta) -> LeadDelivery
    LI->>P: lead/inject(LeadInjection)
    P->>L: 原生注入（DSH followup / Claude channel）
    P-->>LI: LeadDelivery(accepted)
    LI-->>S: LeadDelivery
    alt accepted
        S->>K: mark_lead_trigger_delivered(seq, at, meta) -> Ack
    else unavailable
        Note over S: 触发留在 lead_triggers 待重试
    end
    S->>M: wake_task(task_id, TaskView)
    M-->>L: TaskWaitResult（若有等待者）
```

- **用户任务登记**：hub 看不到用户与 lead session 的对话；完整原文由 lead 调 `user_task.open` 交给 hub，之后每个子任务都带同一个 `user_task_id`。登记本身不触发 lead，因为 lead 当前就在用户这一轮里。
- **触发归 hub、判断归 lead**：每个子任务进入终态（`done` / `failed` / `cancelled`），只要用户任务未结束，调度核心就写一条 lead 触发。lead 插件不可用时触发留在 `lead_triggers`，不丢。注入消息包含原始用户任务与本次子任务结果；lead 也可以用 `task.wait` 重新读取已终态子任务的结果。
- **worker 是 hub 管理的会话**：lead 点名在册 worker session 或 hub 配置的 worker profile；hub 按 profile 用原生 SDK 拉起对应 worker 运行时。workspace 由 lead 在 `task.assign` 传入，必须落在 hub 配置的允许根目录内；worker 会话绑定该 workspace，换 workspace 只能新建 worker。
- **选人归 lead**：lead 先用 `agent.list` 看当前 worker 与可用 profile，再在 `task.assign` 里点名；调度核心只做校验后下发，不自行换人。
- **任务完成与评审**：worker 子任务以 `task.complete` 为完成，轮次结束不算；每个子任务终态后只要用户任务未结束，调度核心就写 lead 触发，并由 lead 注入适配器交给对应插件。用户任务以 lead 调用 `user_task.finish` 为完成，hub 不自动推断；仍有 `queued` / `running` / `blocked` 子任务时 `finish` 返回 `conflict`。用户任务结束后不再接受新子任务，未投递触发不再投递。
- **线性链与并行**：线性链 A → B 由 lead 在 A 的终态注入后再 `task.assign` B 形成；并行子任务同理，各自终态都会触发评审。hub 没有 DAG、依赖字段或自动续跑。

## worker 休眠与恢复

worker 的运行时进程与 worker 会话是两回事：会话上下文由 DSH / Claude 的持久化存储保存，进程只是当前执行者。任务完成后，调度核心先释放占用；等该 worker 的轮次空闲（或宽限超时）且没有新任务时，通过 worker 适配器结束进程，并保留会话。之后它在 `agent.list` 里显示为 `state=idle`、`hibernated=true` 的可恢复 worker；lead 点名后再恢复。

```mermaid
sequenceDiagram
    autonumber
    participant L as lead session
    participant M as MCP 工具面
    participant S as 调度核心
    participant R as 注册表
    participant WA as worker 适配器
    participant W as worker session
    participant K as 任务账本
    participant LI as lead 注入适配器
    participant P as lead 注入插件

    W->>M: task.complete(TaskResult) -> Ack
    M->>K: attach_result(result, meta, at) -> TaskEvent
    M->>S: release_agent(agent_id, meta)
    S->>K: append_lead_trigger(...) -> LeadTrigger
    S->>LI: notify_lead(LeadNotice, meta)
    LI->>P: lead/inject(LeadInjection)
    P-->>LI: LeadDelivery(accepted)
    LI-->>S: LeadDelivery
    W-->>WA: SDK 轮次结束、会话空闲
    WA->>S: on_worker_idle(agent_id, idle_at)
    S->>R: get(agent_id) -> AgentDescriptor
    alt 宽限期到达且没有新任务
        S->>WA: stop_worker(handle, "hibernate", meta) -> Ack
        WA->>W: 结束 runtime 进程并等待会话落盘
        W-->>WA: 进程退出
        WA-->>S: Ack
        S->>R: mark_hibernated(agent_id, meta) -> Ack
    else 已被新任务占用
        Note over S: 不回收，继续使用现有进程
    end
    L->>M: agent.list(capability)
    M->>R: page(AgentQuery) -> AgentPage
    M-->>L: AgentPage（含 idle、hibernated 的 worker）
    L->>M: task.assign(..., worker=agent_id, workspace)
    M->>S: submit(task, meta) -> TaskReceipt
    S->>R: get(agent_id) -> AgentDescriptor
    S->>WA: resume_worker(agent_id, session_id, profile, workspace, meta) -> SessionHandle
    WA->>W: 启动 runtime 并 resume 同一会话
    W-->>WA: SessionHandle
    WA-->>S: SessionHandle
    alt resume 成功
        S->>R: occupy(agent_id, task_id, meta)
        S->>WA: prompt(handle, brief, meta, task_id) -> PromptTicket
        WA->>W: SDK session/prompt（入队）
    else resume 失败
        S->>R: mark_offline(agent_id, "resume_failed", meta)
        S->>K: transition(task_id, failed, cause, at, meta, assignee) -> TaskEvent
        S->>K: append_lead_trigger(...) -> LeadTrigger
        S->>LI: notify_lead(LeadNotice, meta)
        LI->>P: lead/inject(LeadInjection)
        P-->>LI: LeadDelivery
        LI-->>S: LeadDelivery
    end
```

- **回收时机**：`task.complete` 只写任务终态并释放占用；结束进程要等该 worker 当前轮次空闲，或宽限期到达。新任务一旦占用该 worker，回收取消；空闲 worker 可在 `agent.list` 里被 lead 继续点名。
- **恢复**：`task.assign` 命中休眠 worker 时，调度核心先让 worker 适配器重新拉起 runtime 并恢复同一 `session_id`，成功后占用并派活。恢复失败（会话缺失、损坏、版本不兼容或运行时不可用）时，worker 置 `offline`、任务置 `failed` 并写 lead 触发，由 lead 决定新建或改派。
- **异常结束也保留会话**：取消、轮次超时、权限 / 提问超时、runtime 崩溃时，worker 适配器结束当前 runtime，但会话仍按可恢复处理；任务按状态机置 `cancelled` / `failed` / `blocked`。权限 / 提问超时的 `blocked` 任务仍占用 worker，待 lead 取消或截止日到期后才释放。
- **绑定关系**：worker 会话绑定 `profile` 与 `workspace`，允许跨 user_task 复用，上下文延续；lead 自己决定是否复用。`runtime`、`session_id`、`workspace` 与休眠状态在 hub 重启后仍保留，恢复按需触发。
- **hub 重启**：上一运行仍在 `running` / `blocked` 的任务置 `failed` 并写 lead 触发；`queued` 任务保持但不自动派发；有 `session_id` 的 worker 置空闲并标记休眠，等待 lead 点名后恢复；不自动重建或重新附加运行时进程。

## lead 注入：两种运行时

hub 只向 lead session 注入**状态变化**，不替 lead 思考，也不更换 lead 的用户界面。lead 是 DSH 还是 Claude Code 由 hub 配置选择；两种运行时各自安装一个只负责注入的插件。

| lead 运行时 | 插件 | hub 侧入口 | 注入方式 | 接受的含义 |
| --- | --- | --- | --- | --- |
| DSH | DSH lead 插件（DSH runtime 内） | `state/run/lead.sock`，`lead/hello` / `lead/inject` | 通过 DSH 原生 Agent 会话接口把消息排入目标 lead session 的下一轮队列 | 已进入会话收件队列；忙时排队，空闲时启动下一轮；不等模型处理 |
| Claude Code | Claude Code channel 插件（交互会话中的 MCP server） | 同上 | 以 `notifications/claude/channel` 推送 channel 事件 | 通知已写入 Claude Code 传输层；无逐条确认；忙时事件排队，下一轮合并处理 |

- **绑定**：hub 配置给出 `lead` 的运行时与逻辑 `lead_id`；对应插件连到 `state/run/lead.sock` 并握手。DSH 插件另外配置要注入的 lead session；Claude Code 插件的连接就是用户启动的交互式会话。一个 hub 同一时刻只绑定一个 lead。
- **没有冲突语义**：两种注入都由 lead runtime 自己排队；注入适配器只返回 `accepted` 或 `unavailable`。`accepted` 即写 `delivered_at`，之后不重试；`unavailable` 时触发留在 `lead_triggers`。
- **没有处理回执**：DSH 的 `followup` 与 Claude Code 的 channel 通知都不等待模型处理；Claude Code 在未启用 channel、组织策略不允许或会话已关闭时会静默丢弃通知，hub 只能按“已写入”记投递。这是选择 channel 路径接受的代价。
- **Claude Code 前提**：lead 必须是用户启动的交互式会话，以 `--channels` 启用插件；channels 目前是 research preview，需要 Anthropic 认证与 feature-flag fetching，不支持 Bedrock / Google Cloud / Microsoft Foundry，自定义 channel 需要 allowlist 或开发 flag。详细契约见 [Claude Code channel 插件设计](design/claude_channel_plugin.md)。
- 插件只在同一台机器或同一容器内连接 hub；hub 不为 lead 注入开 TCP 端口，也不创建 lead session。DSH 插件契约见 [DSH lead 插件设计](design/dsh_lead_plugin.md)。

## 权限与人工确认

worker 的权限请求由 hub 的 worker 适配器接收并套用四档流程；lead 自身的权限与输出仍由 DSH / Claude Code 自己处理，插件不转发 lead 的权限提示。

| 档位 | 行为 |
| --- | --- |
| 规则放行 | 命中放行清单，直接允许。 |
| 硬性拒绝 | 命中禁止清单，直接拒绝；配置只能加严，不能放宽。 |
| lead 自治 | 落在 lead 可自行放行的类别里，先把结构化摘要交给 lead；lead 能判就答并说明理由。 |
| 用户拍板 | lead 判不了或超出自治，转用户；lead 只转述结构化摘要与自己的建议。 |

- **请求来源**：DSH 走 SDK 的 `approval/request`（需要 initialize 显式开启）；`approval/request` 只带工具名、`callId` 与可选原因，hub 通过订阅 `session.event` 中的 `tool/call` 事件按 `callId` 补齐 `arguments`，再按规则判定。Claude Code 走 Agent SDK 的 `can_use_tool` 回调，回调参数里有完整工具入参。
- **决策映射**：两种 SDK 都只支持一次放行或拒绝；`allow_always` 由 hub 记录在该 worker 会话内，后续同类请求自动回一次放行并记 `decision_source=rule`。拒绝、无人应答与超时都映射为拒绝；超时后 hub 结束该 worker 的 runtime 进程，任务置 `blocked`，会话保留供恢复。
- **原生提问**：不再处理通用 elicitation。worker 需要向人澄清时，DSH 用 SDK 的 `user-question/ask`，Claude Code 用 `AskUserQuestion`（经 `can_use_tool`）；hub 归一化成 `QuestionAsk`，与权限共用待决策、待决策触发与 `ask.pending` / `ask.answer`。提问超时按拒绝处理，同样结束 runtime、任务置 `blocked`。
- **待决策**：作为一条 `awaiting_decision` 的 lead 触发，经对应 lead 注入插件写进 lead session；lead 用 `ask.pending` 读、`ask.answer` 答。`ask.answer` 对权限给出 `decision`，对原生提问给出逐项 `answers`；`source` 只接受 `lead` 或 `user`。
- **身份与信任**：MCP 连接由 `hub/hello` 绑定身份；worker 必须在注册表，lead 必须匹配配置。信任边界是同机同 uid 加本地 socket（目录 0700、文件 0600），不开 TCP，也不使用跨机令牌。
- **超时**：权限 / 提问超时按拒绝处理，结束 worker runtime，任务置 `blocked`；本期没有同任务恢复接口，lead 补完信息后用新的 `task.assign` 重新派发，旧 `blocked` 任务由 `task.cancel` 或截止日结束。lead 拿不准必须转用户，不能自行放宽。
- **凭据**：hub 启动 worker runtime 时按 worker profile 注入所需环境变量引用，密钥只来自环境变量或 `.env`，不落配置文件、任务描述、SQLite 与审计；lead runtime 的凭据与登录态由用户自己管理。

## 审计日志

原则：hub 内部每一次信息传递都要留痕；审计只记不改，不参与业务判定，也不用于重建状态。

| 层面 | 传递 | 记录内容 |
| --- | --- | --- |
| worker | 对应 SDK 的进程启动、prompt、resume、stop，轮次 / 空闲 / 丢失事件，`approval/request`、`user-question/ask` 与 `can_use_tool` | 运行时、会话、任务、方向、参数摘要、结果与耗时；prompt 正文只记哈希与长度 |
| lead | 插件握手、`lead/inject` 请求与 `LeadDelivery`，触发写入与投递 | lead 运行时、lead_id、user_task_id、task_id、kind、trigger_seq、accepted / unavailable |
| MCP 工具面 | `tools/list`、`tools/call`（11 个工具） | 调用方身份、工具名、脱敏参数、返回状态、耗时 |
| 调度核心 | worker 复用 / 恢复 / 创建请求、任务入队、占用、下发、回收、休眠、超时 | 任务号、agent_id、profile、workspace、状态、原因 |
| 任务账本 | 用户任务与子任务的状态迁移、结果 | 任务号 / user_task_id、前后状态、原因 |
| 人工决策 | 权限与原生提问的四档处理 | 档位、`decision_source`、理由 |
| hub | 配置装载、启动恢复、进程管理、连接与关闭 | 配置摘要、恢复的休眠会话数、进程与连接状态 |

- 记录以 JSON Lines 追加写到 `state/audit/`，每行带 `prev_hash` / `hash` 哈希链；与 `state/hub.db` 分开落盘。
- 密钥、令牌、密码类字段替换为 `<redacted>`；prompt 与工具参数正文默认只记哈希。
- 只读追溯，不开放 MCP 查询；保留期、轮转、校验与写盘故障的兜底见 [proposal.md](proposal.md)。

## 运行时适配面

hub 内有两类适配器：worker 适配器（DSH / Claude Code）与 lead 注入适配器（DSH / Claude Code）。它们都只依赖本地 SDK / 本地 IPC，不开 TCP。

适配器与进程 / 休眠管理的低层设计见 [runtime_adapters.md](design/runtime_adapters.md) 与 [process_manager.md](design/process_manager.md)。

| 适配器 | 依赖 | 负责 | 明确不做 |
| --- | --- | --- | --- |
| DSH worker 适配器 | `deepseek-harness-sdk`（DSH 的 Python SDK） | 每个活跃 worker 拉起一个 DSH runtime；以 per-launch patch 设置 worker profile 的 preset、模型 / 权限与 hub MCP shim；`prompt`、事件、`approval/request`、`user-question/ask`；进程结束 / 恢复 `session/resume` | 不选人、不写账本；不创建 lead；不处理 DSH 没有暴露的 per-session 能力 |
| Claude Code worker 适配器 | `claude-agent-sdk` | 每个活跃 worker 拉起一个 `claude` 子进程；按 worker profile 与 workspace 配置 `mcp_servers`、权限回调、agent 定义、模型与凭据；`interrupt`、进程结束与 resume | 不选人、不写账本；不把 Claude Code 当 lead；不改变 Claude Code 自身权限规则 |
| DSH lead 注入适配器 | `state/run/lead.sock` | 接收 DSH lead 插件握手，把 `LeadNotice` 渲染为 `LeadInjection` 并推送，回传 `LeadDelivery` | 不创建 / 关闭 lead；不转发 lead 权限；不管理 worker |
| Claude Code lead 注入适配器 | `state/run/lead.sock` | 接收 channel 插件握手，同上推送；按“已写入”记 accepted | 同上；不声明 permission relay，不新增工具 |

- **DSH worker 的能力边界**：DSH SDK 没有 `session/cancel` 与 `session/close`，也没有按 session 注入 MCP 或选择 preset 的入口；因此 hub 采用“一 worker 一个 DSH runtime”，用 per-launch patch 设置 profile，用结束进程实现取消 / 关闭 / 超时，再靠会话持久化恢复。DSH `approval/request` 只有工具名与 `callId`，参数靠 `session.event` 的 `tool/call` 补齐。
- **Claude Code worker 的能力边界**：每个 worker 一个 SDK 子进程；`mcp_servers` 按会话传入，权限走 `can_use_tool`，取消走 `interrupt` / 结束进程；会话历史保存在 Claude Code 的会话存储中，恢复用同一个 session id 与 workspace。
- **worker profile**：由 hub 配置定义，至少包含名称、运行时类型、能力、工具与权限；DSH 侧映射到 preset、模型、权限与 per-launch patch，Claude 侧映射到 SDK 选项。hub 只把 profile 名给 lead 选择，具体运行时参数由适配器解释；profile 不落 SQLite，模型、凭据引用与权限留在 profile 配置。
- **workspace**：`task.assign` 由 lead 传入；hub 校验它位于配置的允许根目录内。worker 会话绑定该 workspace，跨 user_task 复用可以，换 workspace 必须新建 worker。新建或恢复 worker 时，适配器把该路径作为 SDK 的工作目录。
- **lead 插件**：只解决 lead 注入，不承载 worker 适配逻辑；两个插件的详细契约分别见 [DSH lead 插件设计](design/dsh_lead_plugin.md) 与 [Claude Code channel 插件设计](design/claude_channel_plugin.md)。

## MCP 工具面

工具层只用 MCP 标准方法：`initialize`、`tools/list`、`tools/call`、`notifications/cancelled`。

### 传输与身份

hub 在 `state/run/mcp.sock` 上监听本机 Unix 域套接字（目录 `state/run/` 权限 0700、socket 权限 0600）；lead session 用自己的 MCP 配置经 `alpaca_agent_hub mcp --stdio` shim 接入。worker session 的 shim 配置由 worker 适配器在启动 DSH / Claude worker runtime 时注入，指向同一 hub；连接先发 `hub/hello`（`agent_id` + `role`）绑定身份，工具参数里的身份字段不参与判定。lead 必须是配置中的唯一 lead，不登记、不进 `agent.list` 候选；worker 必须在注册表中。lead 注入插件另走 `state/run/lead.sock`，不占用这个 MCP socket。

| 工具 | 调用方 | 参数 | 返回与副作用 |
| --- | --- | --- | --- |
| `agent.list` | lead / worker | `capability`（可选） | 在册 worker 的能力、profile、runtime、workspace、忙闲 / 休眠、当前任务号、会话状态，以及 hub 配置的可用 worker profile |
| `user_task.open` | lead | `request`（完整用户任务原文） | 新建用户任务（`open`），返回 `user_task_id`；供后续 `task.assign` 归属，不触发 lead |
| `task.assign` | lead | `user_task_id`、`goal`、`acceptance`、`deadline`、`workspace`、`worker`（必填，在册 worker session 名或 hub worker profile 名）、`capabilities`（可选） | 在指定用户任务下建子任务并入队，立即返回任务号与 `queued`；workspace 必须落在允许根目录内，worker 会话按 workspace 绑定；点名 profile 时调度核心复用同 profile、同 workspace 的空闲或休眠 worker，没有才拉起新 worker |
| `task.status` | lead / worker | `task_id` | 任务状态机当前值、最近状态变化、占用者、所属 user_task_id、workspace |
| `task.list` | lead | `state`、`worker`、`user_task_id`、`limit`、`cursor` | 任务清单，可按用户任务过滤 |
| `task.complete` | worker | `task_id`、`summary`、`refs`、`usage`（可选） | 任务置 `done`，释放 worker 占用并触发回收评估；终态写 lead 触发 |
| `task.cancel` | lead | `task_id`、`reason` | 取消任务，结束占用的 worker runtime，保留会话；释放占用 |
| `task.wait` | lead | `task_id`、`timeout_s`（1..60，默认 30） | 等子任务到终态并返回快照与结果；到点返回当前快照，终态任务也可用它重读结果。它不代替 lead 触发 |
| `user_task.finish` | lead | `user_task_id`、`outcome`（`done` / `cancelled`） | 结束用户任务；仍有活动子任务时返回 `conflict`，成功后不再触发 |
| `ask.pending` | lead | `task_id`（可选） | 待决策清单：权限请求或原生提问，含任务号、工具、命令、路径、问题、选项、剩余秒数 |
| `ask.answer` | lead | `question_id`、权限时的 `decision`（`allow_once` / `allow_always` / `reject`）、原生提问时的 `answers`、`text`、`source` | 回填权限或原生提问应答；重复回答幂等 |

本期共 11 个工具：`agent.list`、6 个 `task.*`、2 个 `ask.*`、`user_task.open`、`user_task.finish`。lead 由对应 lead 注入插件写入触发，不通过工具返回的未读计数取通知；`task.wait` 保留为同一 turn 内等待结果的工具，评审链路由 lead 触发队列驱动。worker profile 由 hub 配置定义，`agent.list` 的 profiles 也来自 hub 配置。

## 状态、持久化与失败模式

- SQLite `state/hub.db`：保存用户任务（完整原文与状态）、worker 子任务（含 workspace）、状态事件、结果、lead 触发队列与当前 worker session 状态（`agents`，含 `runtime`、`profile`、`session_id`、`workspace`、`hibernated`、占用与状态）。任务和 worker 状态以库为准；hub 重启不自动恢复在途任务，但休眠会话与未投递 lead 触发继续保留，后续按需恢复或投递。
- 内存：调度核心的任务队列与定时器、worker 适配器的进程 / 连接句柄、在飞派活、待决策记录（含超时）、`task.wait` 等待项；随进程消失。待决策不落 SQLite。
- 审计：`state/audit/` 下的 JSON Lines，与 SQLite 分开落盘，见上一节。
- 当前 worker 状态：`agents` 表就是可查看的快照，任意 SQLite 只读客户端可直接看；需要任务详情时按 `current_task` 关联 `tasks`。本期不内建看板，见 [proposal.md](proposal.md)。
- 凭据缺失启动即报错，不静默降级。worker runtime 所需的密钥由 hub 从环境 / `.env` 注入；lead runtime 的凭据由用户自己的 runtime 管理。
- worker 进程崩溃或丢失：适配器报告后，若持有活动任务则任务置 `failed` 并写 lead 触发；会话仍可恢复时把 worker 置为空闲 + 休眠，否则置 `offline`；不自动重启，恢复由 lead 点名触发。
- worker 恢复失败（会话缺失、损坏、版本不兼容）：worker 置 `offline`，任务置 `failed`，写 lead 触发；lead 决定新建同一 profile 的新 worker 或改派。
- 新 worker 运行时启动失败：任务留在队列并按退避重试；重试耗尽或明确不可重试时置 `failed` 并写 lead 触发；不自动换人。
- 权限 / 提问超时：按拒绝处理，结束 worker runtime，任务置 `blocked`；worker 保留会话但继续被该任务占用，直到 lead 取消或截止日到期；lead 补完信息后重新 `task.assign`。
- lead 注入插件不可用或未连接：触发留在 `lead_triggers`；`accepted` 之后不再重试。Claude Code channel 未启用或策略阻止时会被静默丢弃，hub 记 accepted，这是已接受的路径风险。
- hub 重启：上一运行 `running` / `blocked` 任务置 `failed` 并写 lead 触发；`queued` 任务不自动派发；有 `session_id` 的 worker 置空闲 + 休眠，`offline` 保持；不自动 resume 或重建 worker runtime，等待 lead 点名；未投递的 lead 触发等待插件连接后继续投递。
- 审计写盘失败：不静默丢失记录；具体降级方式见 [proposal.md](proposal.md)。
- Agent 输出只当数据，绝不进系统指令。

## 不在本期

外部事件输入、进度、专用看板与查看器、备份 / 恢复 / schema 迁移、保留期清理、容灾与自动恢复、通用 elicitation、图片输入、远程部署与多机部署、lead 的用户入口与管理、Claude Code channel 的权限中继与双向回复、hub 自动重建在途任务，见 [proposal.md](proposal.md)。worker 之间的通信不在本项目范围，后续由其他信息模块处理。

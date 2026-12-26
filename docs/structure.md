# alpaca_agent_hub 架构设计

> 一句话：hub 是常驻中枢进程，通过 ACP 接入外部 runtime 宿主的多会话入口，为 worker session 建会话、派活，并把状态变化注入 lead session；向上用 MCP（Model Context Protocol，模型上下文协议）为 lead / worker session 提供任务与人工决策工具。lead 与 worker 是同一 runtime 中的不同 session；状态落 SQLite，审计另落文件，不开 TCP 端口。worker 之间的通信不在本项目范围，后续由其他信息模块处理。
> 本期只保留用户任务、worker session 调度、lead 状态变化注入与评审触发、权限与人工确认、当前 worker 状态查看和审计。外部事件输入、进度、专用看板、运维与容灾，以及 hub 启动的独立 ACP 子进程 worker，见 [proposal.md](proposal.md)。规格见 [spec.md](spec.md)，接口见 [top_design.md](top_design.md)，数据结构见 [datatype.md](datatype.md)，MCP 工具见 [mcp.md](mcp.md)，速查见 [../AGENTS.md](../AGENTS.md)。

## 角色与边界

| 角色 | 是什么 | 硬约束 |
| --- | --- | --- |
| 用户 | 通过 lead session 提出用户任务的人 | 只与 lead session 对话，不直接访问 hub |
| runtime 宿主 | 承载同一个 Agent runtime 进程的外部运行时 | 承载 lead session 与 worker session；提供多会话 ACP 入口、已有 lead session 和 worker profile 目录；决定运行环境、工具与权限；hub 不启动、不管理它 |
| lead session | runtime 宿主中的用户对话会话 | 唯一用户接口；拆解需求、点名 worker / profile、根据原始用户任务与 worker 结果判断；hub 不托管它 |
| worker | runtime 宿主中的执行 session | 由宿主按 worker profile 创建或复用；一个 session 一次只跑一个任务；也是 MCP 客户端 |
| hub | 常驻中枢进程 | ACP 客户端（连接 runtime 宿主的多会话入口）、MCP 服务器、用户任务 / 任务 / 触发 / worker session 状态持有者；不启动 worker 进程，也不提供用户入口 |

hub 只做三件事：**派活**（按 lead 点名复用空闲 worker session，或向 runtime 宿主请求创建 worker session 后下发）、**记账**（用户任务、子任务、结果与审计）、**触发**（worker session 状态变化时，向 lead session 发 ACP `session/prompt` 并启动下一轮）。它不替 Agent 思考，也不替 lead 或用户拍板，也不启动 worker 进程。

## 整体架构

```mermaid
flowchart LR
    U["用户"]
    H["runtime 宿主（同一 Agent runtime）"]
    L["lead session"]
    W1["worker session A"]
    W2["worker session B"]
    C["hub 配置"]

    subgraph HUB["hub 进程（alpaca_agent_hub）"]
        direction TB
        MCP["MCP 工具面"]
        CORE["调度核心"]
        REG["注册表"]
        ACPC["ACP 客户端"]
        LEDGER["任务账本"]
        AUDIT["审计日志"]
    end

    DB["SQLite state/hub.db"]
    AF["审计文件 state/audit/"]

    U -->|"对话"| L
    L -->|"回复"| U
    H -->|"承载"| L
    H -->|"承载 / 创建"| W1
    H -->|"承载 / 创建"| W2
    L -->|"工具调用"| MCP
    W1 -->|"task.complete"| MCP
    W2 -->|"task.complete"| MCP
    W1 -->|"session/update / request_permission"| ACPC
    W2 -->|"session/update / request_permission"| ACPC
    C -->|"hub 配置"| CORE
    C -.->|"权限配置"| ACPC
    CORE -->|"worker session / 派活 / lead 触发"| ACPC
    ACPC <-->|"session/new(profile) / session/prompt / session/close"| H
    H -.->|"worker profile 目录（只读）"| ACPC
    H -->|"注入 lead session 并触发"| L
    ACPC -->|"轮次结束 / 权限超时 / 待决策 / lead prompt 结果"| CORE
    CORE <-->|"注册 / 占用 / 校验"| REG
    CORE <-->|"用户任务、任务、结果与触发"| LEDGER
    CORE -->|"唤醒等待者"| MCP
    MCP -->|"派活 / 取消 / 等待 / 释放"| CORE
    MCP -->|"agent.list"| REG
    MCP -->|"用户任务 / 任务 / 结果"| LEDGER
    MCP <-->|"ask.pending / ask.answer"| ACPC
    L -->|"user_task.open / task.* / ask.* / user_task.finish"| MCP
    REG -->|"worker session 状态"| DB
    LEDGER -->|"用户任务、任务、结果、触发"| DB
    MCP -.->|"调用记录"| AUDIT
    ACPC -.->|"协议帧"| AUDIT
    CORE -.->|"派发、会话与触发记录"| AUDIT
    REG -.->|"占用与离线"| AUDIT
    LEDGER -.->|"状态迁移"| AUDIT
    AUDIT -.->|"追加写入"| AF
```

### 每个框在做什么

- **用户**：在 lead session 中提交完整用户任务、接收 lead 的回复与验收答复；不直接访问 hub。
- **runtime 宿主**：外部运行时，承载同一个 Agent runtime 进程、lead session 与 worker session，向 hub 暴露多会话 ACP 入口、已有 lead session 和 worker profile 目录。它决定运行环境、工具与权限；hub 不启动、不停止、不管理这个 runtime，也不提供用户入口。
- **lead session**：runtime 宿主中的用户对话 session。根据用户任务拆分并点名 worker session 或 worker profile；每次收到状态变化注入后，根据原始用户任务和已经完成的 worker 结果判断继续拆子任务，还是调用 `user_task.finish` 结束用户任务。它通过 MCP 工具操作系统；开始时用 `user_task.open` 把完整用户任务交给 hub 保存。
- **worker**：runtime 宿主中的 worker session。按 worker profile 获得工具、权限与能力范围；一次只跑一个任务；用 MCP 工具交结果。一个 session 被占用后不能并发接第二个任务。
- **MCP 工具面**：校验连接身份与参数，把 lead session / worker session 的工具调用翻译成对调度核心、注册表、任务账本和 ACP 客户端的动作，输出任务快照、用户任务回执与请求响应。`agent.list` 同时给出在册 worker session 与 runtime 宿主提供的 worker profile 目录。
- **调度核心**：管理任务队列、定时器与 worker session 池。按 lead 点名的对象校验「在册、空闲、能力覆盖、一个 worker session 一个任务」；点名 profile 时先找同 profile 的空闲 session，没有才向 ACP 客户端请求由 runtime 宿主创建新 session；通知 ACP 客户端派活或注入 lead 触发；处理轮次结束、超时、权限超时与 session 丢失。它不启动 worker 进程，不托管 lead session，不替 lead 选人或拆分任务。
- **注册表**：维护当前 worker session 的状态，一行一个 session，包含 `profile`、`capabilities`、`session_id`、忙闲、占用与 `current_task`，供 `agent.list` 与调度核心读取。lead session 不登记；worker profile 也不登记为 session。
- **ACP 客户端**：连接 runtime 宿主的多会话 ACP 入口，读取 worker profile 目录；按 profile 请求创建或复用 worker session，向 worker session 发 prompt，向已有 lead session 注入状态变化并触发下一轮；处理 worker 的 session/update、权限请求与待决策，并回报调度核心。它不启动 runtime 进程，也不创建 lead session。
- **任务账本**：把用户任务（完整原文与状态）、worker 子任务、状态迁移、结果与 lead 触发写入 SQLite，供 MCP 工具面与调度核心读取；它只存当前状态，发生过什么由审计日志承担。
- **审计日志**：按序记录 hub 内部的信息传递，追加 JSON Lines 并算哈希链；只记不改，不参与业务判定。
- **worker profile**：runtime 宿主预定义、只读提供给 hub 的 worker 画像；至少包含名称、能力、工具与权限范围。hub 只读取、展示和传递 profile，不写 profile，也不在 hub 里执行其工具/权限语义。
- **配置与存储**：hub 配置给出 lead 身份、权限规则、runtime host ACP 入口与 hub 自身设置；worker profile 与运行环境由 runtime 宿主持有。`state/hub.db` 存用户任务、子任务、结果、lead 触发与当前 worker session 状态；`state/audit/` 存审计日志。hub 不启动 lead 或 worker 进程；命令行入口 `run` 启动 hub，`mcp --stdio` 是 Agent 接入桥。

## runtime 宿主接入（ACP）

runtime 宿主承载同一个 Agent runtime，lead session 与 worker session 都在这个 runtime 中。hub 不拥有 runtime 进程，也不拥有 lead session；它只通过 runtime 宿主的多会话 ACP 入口工作。

| ACP 调用 | 方向 | 用途 |
| --- | --- | --- |
| `session/new`（带宿主 worker profile） | hub → runtime 宿主 | 在同一 runtime 中创建 worker session；宿主决定工作目录、环境、工具和权限，hub 只传 profile 与 MCP 连接配置 |
| `session/prompt` | hub → runtime 宿主 | 向 worker session 派活，或向已有的 lead session 注入状态变化并触发下一轮 |
| `session/cancel` / `session/close` | hub → runtime 宿主 | 取消 worker session 的当前轮次 / 关闭 worker session；不停止 runtime 进程，也不关闭 lead session |
| `session/update`、`request_permission`、elicitation | runtime 宿主 / worker session → hub | worker 的流式更新、权限请求与 elicitation；本期不落进度数据，权限沿用四档流程 |

- **已有 lead session**：宿主提供已有 lead session 的 ACP 句柄；hub 不调用 `session/new` 创建 lead session，只在该 session 上发 `session/prompt`。用户界面、lead 的权限与输出仍由 runtime 宿主承载。
- **worker profile**：runtime 宿主预定义并维护 profile 目录，hub 只读。每个 profile 至少有名称、能力、工具与权限范围；hub 将 profile 名传给宿主，宿主决定该 session 的工具/权限环境和运行环境。hub 不传 `command`、`args`、`cwd`、`env`。
- **worker session 创建与复用**：lead 点名在册 worker session 时直接复用；点名 profile 时，hub 先复用同 profile 的空闲 session，没有才向 runtime 宿主发送带 profile 的 `session/new`。新 session 计入注册表，之后由 hub 的 ACP 客户端用 `session/prompt` 派活。
- **ACP 的一个 session 同时只允许一个 turn**：用户正在使用 lead session 或 lead 正忙时，注入的 `session/prompt` 以失败/冲突返回，lead 触发留在 `lead_triggers` 中重试；runtime 宿主决定用户轮次与注入轮次的顺序。
- **注入内容**：以状态变化为主，包含 `user_task_id`、`task_id`、kind、终态与结果；需要评审判断时带上 `user_tasks.request` 中的完整原始用户任务。消息在 hub 里组装，不另存副本；`lead_triggers` 只记引用与投递状态。
- **runtime 宿主不可用或忙**：无法创建 worker session 时任务留在队列；无法向 lead session 注入时触发留在队列。hub 不启动、不替换、不接管 runtime 宿主。

## 一次用户任务：派活与评审

用户在 lead session 里给出完整用户任务。lead 先通过 MCP 的 `user_task.open` 把原文交给 hub 保存，再拆分 worker 子任务。lead 点名的 `worker` 可以是在册 worker session，也可以是 runtime 宿主提供的 worker profile；若是 profile，hub 先复用同 profile 的空闲 session，没有才请求宿主新建。每个子任务进入终态后，调度核心写入 lead 触发，并交给 ACP 客户端向已有的 lead session 发 `session/prompt`，写入「原始用户任务 + 本次子任务结果」并触发下一轮。lead 继续调用 `task.assign` 拆子任务，或调用 `user_task.finish` 结束用户任务。

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant H as runtime 宿主
    participant L as lead session
    participant M as MCP 工具面
    participant K as 任务账本
    participant C as 调度核心
    participant R as 注册表
    participant A as ACP 客户端
    participant W as worker session

    U->>L: 完整用户任务原文
    L->>M: user_task.open(request)
    M->>K: open_user_task(request, meta) -> UserTask
    M-->>L: UserTaskReceipt(user_task_id, open)
    L->>M: agent.list(capability)
    M->>R: page(AgentQuery) -> AgentPage
    M->>A: worker_profiles() -> tuple[WorkerProfile, ...]
    M-->>L: AgentPage（agents + profiles）
    L->>M: task.assign(user_task_id, ..., worker=profile 或 agent)
    M->>K: create_task(user_task_id, spec, meta) -> Task
    M->>C: submit(task, meta) -> TaskReceipt
    M-->>L: TaskReceipt(task_id, queued)
    C->>K: task(task_id) / events(task_id)
    alt 点名在册 worker session
        C->>R: get(worker) / occupy(agent_id, task_id, meta) -> true
    else 点名 profile 且有空闲 session
        C->>R: page(AgentQuery(profile, state=idle)) -> AgentPage
        C->>R: occupy(agent_id, task_id, meta) -> true
    else 点名 profile 且无空闲 session
        C->>A: new_worker_session(agent_id, profile, meta)
        A->>H: session/new(profile, mcpServers=hub shim)
        H->>W: 创建 worker session
        H-->>A: SessionHandle(session_id, agent_id, capabilities)
        A-->>C: SessionHandle
        C->>R: register(AgentDescriptor, meta) / occupy(agent_id, task_id, meta)
    end
    C->>A: prompt(session, brief, meta, task_id, timeout_s) -> PromptTicket
    C->>K: transition(task_id, running, cause, at, meta, assignee) -> TaskEvent
    A->>H: session/prompt(text)
    H->>W: 执行子任务
    W->>M: task.complete(TaskResult) -> Ack
    M->>K: attach_result(result, meta, at) -> TaskEvent
    M->>C: release_agent(agent_id, meta)
    C->>K: read result；append_lead_trigger(user_task_id, task_id, TASK_DONE, at, meta) -> LeadTrigger
    C->>A: notify_lead(LeadNotice, meta) -> LeadDelivery
    A->>H: session/prompt（已有 lead session）
    H->>L: 注入状态变化，启动下一轮
    A-->>C: LeadDelivery(status)
    alt delivered
        C->>K: mark_lead_trigger_delivered(seq, at, meta) -> Ack
    else conflict / unavailable
        Note over C: 触发留在 lead_triggers 待重试
    end
    C->>M: wake_task(task_id, TaskView)
    M-->>L: TaskWaitResult（若有等待者）
```

- **用户任务登记**：hub 看不到用户与 lead session 的对话；完整原文由 lead 调 `user_task.open` 交给 hub，之后每个子任务都带同一个 `user_task_id`。`user_task.open` 只登记，不触发 lead，因为 lead 当前就在用户这一轮里。
- **触发归 hub、判断归 lead**：每个子任务进入终态（`done` / `failed` / `cancelled`），只要用户任务未结束，调度核心就写一条 lead 触发。lead 忙或 runtime 宿主入口不可用时触发在 `lead_triggers` 中排队，不丢。注入消息包含原始用户任务与本次子任务结果；lead 也可以用 `task.wait` 重新读取已终态子任务的结果。
- **worker 是 session，不是 hub 进程**：lead 点名在册 worker session 或 runtime 宿主提供的 profile；hub 只请求宿主创建/复用 session，不启动、不停止 runtime 进程，也不接收 `command` / `args` / `cwd` / `env`。
- **选人归 lead**：lead 先用 `agent.list` 看当前 worker session 与可用 profile，再在 `task.assign` 里点名；调度核心只做「session 存在、空闲、能力覆盖、一个 session 一个任务」四项校验后下发，不自行换人。
- **复用与新建**：点名在册 worker session 就直接复用；点名 profile 时，调度核心先找同 profile 的空闲 session，找到就复用，没有才向 runtime 宿主请求创建。新 session 的 `agent_id` 由 hub 分配并写进 MCP shim 配置，宿主自行决定运行环境。
- **任务完成与评审**：worker 子任务以 `task.complete` 为完成，轮次结束不算；每个子任务终态后只要用户任务未结束，调度核心就写 lead 触发，并由 ACP 客户端注入 lead session。用户任务以 lead 调用 `user_task.finish` 为完成，hub 不自动推断；仍有 `queued` / `running` / `blocked` 子任务时 `finish` 返回 `conflict`。用户任务结束后不再接受新子任务，未投递触发不再投递。
- **线性链与并行**：线性链 A → B 由 lead 在 A 的终态注入后再 `task.assign` B 形成；并行子任务同理，各自终态都会触发评审。hub 没有 DAG、依赖字段或自动续跑。

## 权限与人工确认

worker 运行工具时可能被 runtime 宿主的 ACP `session/request_permission` 拦住，也可能用 elicitation 向客户端要信息；hub 是 ACP 客户端，必须应答。worker profile 的权限/工具范围由 runtime 宿主执行，hub 的 ACP 权限处理仍按四档进行：

| 档位 | 行为 |
| --- | --- |
| 规则放行 | 命中放行清单，直接允许 |
| 硬性拒绝 | 命中禁止清单，直接拒绝；配置只能加严，不能放宽 |
| lead 自治 | 落在 lead 可自行放行的类别里，先把摘要交给 lead；lead 能判就答并说明理由 |
| 用户拍板 | lead 判不了或超出自治，转用户；lead 只转述结构化摘要与自己的建议 |

- elicitation 与权限走同一通道：区别只是答案是枚举选项还是文本 / 表单，hub 只搬运。
- 待决策作为一条 lead 触发，经 ACP `session/prompt` 注入 lead session；lead 用 `ask.pending` / `ask.answer` 读取和回答。用户只和 lead session 对话，worker session 不直接触达用户。
- 超时按拒绝并 `session/cancel`，任务置 `blocked`；lead 补完信息后可重新排队。
- 决策要留痕：审计记任务号、工具、档位、`decision_source` 与理由；lead 拿不准就必须转用户。

## 审计日志

原则：hub 内部每一次信息传递都要留痕；审计只记不改，不参与业务判定，也不用于重建状态。

| 层面 | 传递 | 记录内容 |
| --- | --- | --- |
| ACP | `initialize`、`session/new`、`session/prompt`、`session/cancel`、`session/update`、`session/request_permission`、elicitation | 方法名、会话、任务、方向、参数摘要、应答与耗时；prompt 正文默认只记哈希与长度 |
| MCP 工具面 | `tools/list`、`tools/call`（`task.*`、`ask.*`、`agent.list`、`user_task.open`、`user_task.finish`） | 调用方身份、工具名、脱敏参数、返回状态、耗时 |
| 调度核心 | worker session 复用/创建请求、任务入队、占用、下发、超时、lead 触发写入与注入 | 任务号、agent_id、profile、状态、触发原因 |
| 任务账本 | 用户任务与子任务的状态迁移、结果 | 任务号 / user_task_id、前后状态、原因 |
| lead 触发与注入 | 状态变化触发的写入；对 runtime 宿主的已有 lead session 发 ACP `session/prompt` 并启动一轮 | user_task_id、task_id、kind、是否被 ACP prompt 接受 |
| 人工决策 | 权限与 elicitation 的四档处理 | 档位、`decision_source`、理由 |

- 记录以 JSON Lines 追加写到 `state/audit/`，每行带 `prev_hash` / `hash` 哈希链；与 `state/hub.db` 分开落盘。
- 密钥、令牌、密码类字段替换为 `<redacted>`；prompt 与工具参数正文默认只记哈希。
- 只读追溯，不开放 MCP 查询；保留期、轮转、校验与写盘故障的兜底见 [proposal.md](proposal.md)。

## MCP 工具面

工具层只用 MCP 标准方法：`initialize`、`tools/list`、`tools/call`、`notifications/cancelled`。

### 传输与身份

hub 在 `state/run/mcp.sock` 上监听本机 Unix 域套接字，不开 TCP 端口。lead session 在 hub 外，用自己的 MCP 配置经 `alpaca_agent_hub mcp --stdio` 桥接入；worker session 由 hub 请求 runtime 宿主创建，在 `session/new` 时注入指向同一 hub 的 shim。连接先发 `hub/hello`（`agent_id` + `role`）绑定身份，请求参数里的身份字段不参与判定。lead 必须是配置中的 lead，不登记、不进 `agent.list` 候选；worker 必须在注册表中。socket 目录 `0700`、文件 `0600`，本机同 uid 是本期信任边界。

| 工具 | 调用方 | 参数 | 返回与副作用 |
| --- | --- | --- | --- |
| `agent.list` | lead / worker | `capability`（可选） | 在册 worker session 的能力、profile、忙闲、当前任务号、会话状态，以及 runtime 宿主提供的可用 worker profile |
| `user_task.open` | lead | `request`（完整用户任务原文） | 新建用户任务（`open`），返回 `user_task_id`；供后续 `task.assign` 归属，不触发 lead |
| `task.assign` | lead | `user_task_id`、`goal`、`acceptance`、`deadline`、`worker`（必填，在册 worker session 名或 runtime 宿主的 worker profile 名）、`capabilities`（可选） | 在指定用户任务下建子任务入队，立即返回任务号与 `queued`；点名 profile 时由调度核心复用空闲 session 或请求 runtime 宿主新建，session 不可用时留在队列 |
| `task.status` | lead / worker | `task_id` | 任务状态机当前值、最近状态变化、占用者、所属 user_task_id |
| `task.list` | lead | `state`、`worker`、`user_task_id`、`limit`、`cursor` | 任务清单，可按用户任务过滤 |
| `task.complete` | worker | `task_id`、`summary`、`refs`、`usage`（可选） | 任务置 `done`，释放 worker session 占用；终态触发 lead 评审 |
| `task.cancel` | lead | `task_id`、`reason` | 取消任务或改派前置动作，释放 worker session |
| `task.wait` | lead | `task_id`、`timeout_s`（1..60，默认 30） | 等子任务到终态并返回快照与结果；到点返回当前快照，终态任务也可用它重读结果。它不代替 lead 触发 |
| `user_task.finish` | lead | `user_task_id`、`outcome`（`done` / `cancelled`） | 结束用户任务；仍有活动子任务时返回 `conflict`，成功后不再触发 |
| `ask.pending` | lead | `task_id`（可选） | 待决策清单：类型、任务号、工具、命令、路径、选项、剩余秒数 |
| `ask.answer` | lead | `question_id`、`decision`（`allow_once` / `reject` / `allow_always`）、`text` | 回填权限 / elicitation 应答；重复回答幂等 |

本期共 11 个工具：`agent.list`、6 个 `task.*`、2 个 `ask.*`、`user_task.open`、`user_task.finish`。lead 由 ACP 注入触发，不通过工具返回的未读计数取通知；`task.wait` 保留为同一 turn 内等待结果的工具，评审链路由 lead 触发队列驱动。worker profile 由 runtime 宿主预定义，hub 只读取与传递。外部事件与 `task.progress` 工具见 [proposal.md](proposal.md)；worker 间通信由其他信息模块处理。

## ACP 调用面

| 方向 | 方法 | 用途 |
| --- | --- | --- |
| hub 发起 | `initialize` | 与 runtime 宿主多会话入口握手，取得能力声明 |
| hub 发起 | `session/new` | 按 worker profile 在同一 runtime 中创建 worker session；注入 hub 的 MCP shim；不创建 lead session |
| hub 发起 | `session/prompt` | 向 worker session 派活；对已有的 lead session 注入状态变化并触发下一轮 |
| hub 发起 | `session/cancel` | 取消 worker session 当前轮次 |
| hub 发起 | `session/close` | 关闭 worker session；不停止 runtime 进程，也不关闭 lead session |
| hub 接收 | `session/update` | worker session 的流式更新；本期不做进度查询与持久化 |
| hub 接收 | `session/request_permission` | worker 权限协商，按上一节的四档处理；lead 的权限由宿主负责 |
| hub 接收 | `elicitation` | worker 向客户端要信息，与权限同通道升级 |

hub 的 ACP 客户端连接 runtime 宿主的多会话入口：worker session 由 hub 按 profile 请求创建或复用，lead session 由宿主提供；hub 不 `session/new` lead，不启动 runtime 进程。worker profile 目录由宿主提供，hub 只读取与传递。

## 状态、持久化与失败模式

- SQLite `state/hub.db`：保存用户任务（完整原文与状态）、worker 子任务、状态事件、结果、lead 触发队列与当前 worker session 状态（`agents`，含 profile、session_id、忙闲与占用）。任务和 worker session 状态以库为准；重启后不自动重派在飞任务，也不自动补投触发或重建 runtime 会话，自动恢复见 [proposal.md](proposal.md)。字段与表定义见 [datatype.md](datatype.md)。
- 内存：调度核心的任务队列与定时器、worker session 池与 ACP 会话句柄、worker profile 缓存、lead ACP prompt 的在途状态、`task.wait` 等待项；随进程消失。
- 审计：`state/audit/` 下的 JSON Lines，与 SQLite 分开落盘，见上一节。
- 当前 worker 状态：`agents` 表就是可查看的快照，任意 SQLite 只读客户端可直接看；需要任务详情时按 `current_task` 关联 `tasks`。本期不内建看板，见 [proposal.md](proposal.md)。
- 凭据缺失启动即报错，不静默降级。
- runtime 宿主或它的 ACP 入口不可用：无法创建 worker session、无法下发、无法向 lead session 注入；任务与触发留在队列，lead 可改派；hub 不启动或替换 runtime。
- worker session 丢失或关闭：正在执行的任务置 `failed`，写入 lead 触发；不自动重建 session，改派由 lead 决定。
- lead session 不可用：用户当前对话界面消失；hub 仍保留用户任务与触发，但不创建新 lead session。
- runtime 宿主拒绝创建 session 或达到自身会话上限：任务留在队列，不自动换 worker；lead 可改派或稍后重试。
- 权限或 elicitation 无人应答：按拒绝处理并 `session/cancel`，任务置 `blocked`。
- 目标不可用或重试耗尽：任务留在队列或回报 lead，不自动换人。
- 审计写盘失败：不静默丢失记录；具体降级方式见 [proposal.md](proposal.md)。
- Agent 输出只当数据，绝不进系统指令。

## 不在本期

外部事件输入、进度、专用看板与查看器、备份 / 恢复 / schema 迁移、保留期清理、容灾与自动恢复、可选传输与部署形态，见 [proposal.md](proposal.md)。**hub 启动独立 ACP 子进程的 worker 模式**（含 hub 侧的 `command`/`args`/`cwd`/`env` 模板、独立进程生命周期、进程 pid、全局 `max_processes`、进程级日志与配额）也列入 proposal。worker 之间的通信不在本项目范围，后续由其他信息模块处理。审计日志、用户任务、任务账本、注册表、lead 触发、runtime 宿主接入与调度核心属于本期必需内容。

# alpaca_agent_hub 架构设计

> 一句话：hub 是常驻中枢进程，向下用 ACP（Agent Client Protocol，智能体客户端协议）拉起并驱动 worker，向上用 MCP（Model Context Protocol，模型上下文协议）为 lead session 与 worker 提供任务和人工决策工具；lead session 由外部宿主承载，是用户直接对话的界面，hub 不托管它，只通过 ACP 向该 session 注入状态变化并触发下一轮；状态落 SQLite，审计另落文件，不开 TCP 端口。worker 之间的通信不在本项目范围，后续由其他信息模块处理。
> 本期只保留用户任务、worker 派活、lead 状态变化注入与评审触发、权限与人工确认、当前 worker 状态查看和审计。外部事件输入、进度、专用看板、运维与容灾等见 [proposal.md](proposal.md)。规格见 [spec.md](spec.md)，接口见 [top_design.md](top_design.md)，数据结构见 [datatype.md](datatype.md)，速查见 [../AGENTS.md](../AGENTS.md)。

## 角色与边界

| 角色 | 是什么 | 硬约束 |
| --- | --- | --- |
| lead session | 外部宿主承载的 Agent session | 用户直接对话的唯一接口；拆解需求、点名 worker、根据原始用户任务与 worker 结果判断；hub 不拉起、不登记、不管理其进程或会话 |
| lead session 宿主 | 承载 lead session 与用户界面的外部运行时 | 把用户当前 lead session 以 ACP 入口提供给 hub；hub 对已有 session 发 `session/prompt` 注入并触发；用户界面与权限仍由宿主负责 |
| worker | 被调度核心拉起的执行 Agent | 一个会话一次只跑一个任务，不并发；也是 MCP 客户端 |
| hub | 常驻中枢进程 | ACP 客户端（worker 会话与外部 lead session 注入）、MCP 服务器、用户任务 / 任务 / 触发队列持有者；按 lead 点名下发，不替 lead 选人；不托管 lead session，也不提供用户入口 |

hub 只做三件事：**派活**（按 lead 点名把子任务交给 worker）、**记账**（用户任务、子任务、结果与审计）、**触发**（worker 状态变化时，向宿主提供的已有 lead session 发 ACP `session/prompt`，把消息写进该 session 并启动下一轮）。它不替 Agent 思考，也不替 lead 或用户拍板。

## 整体架构

```mermaid
flowchart LR
    U["用户"]
    H["lead session 宿主"]
    L["lead session"]
    C["配置 agents.toml"]

    subgraph HUB["hub 进程（alpaca_agent_hub）"]
        direction TB
        MCP["MCP 工具面"]
        CORE["调度核心"]
        REG["注册表"]
        ACPC["ACP 客户端"]
        LEDGER["任务账本"]
        AUDIT["审计日志"]
    end

    W1["worker A"]
    W2["worker B"]
    DB["SQLite state/hub.db"]
    AF["审计文件 state/audit/"]

    U -->|"对话"| L
    L -->|"回复"| U
    H -->|"写入 session 并启动一轮"| L
    C -->|"worker 模板与权限配置"| CORE
    C -.->|"模板目录"| REG
    C -.->|"权限配置"| ACPC
    CORE -->|"拉起 / 停止"| W1
    CORE -->|"拉起 / 停止"| W2
    CORE <-->|"注册 / 占用 / 校验"| REG
    CORE <-->|"用户任务、任务、结果与触发"| LEDGER
    CORE -->|"连接、派活与 lead 触发"| ACPC
    ACPC -->|"session/prompt"| W1
    ACPC -->|"session/prompt"| W2
    ACPC -->|"session/prompt（已有 session）"| H
    ACPC -->|"轮次结束 / 权限超时 / 待决策 / lead prompt 结果"| CORE
    L -->|"user_task.open / task.* / ask.* / user_task.finish"| MCP
    W1 -->|"session/update"| ACPC
    W1 -->|"task.complete"| MCP
    W2 -->|"task.complete"| MCP
    MCP -->|"派活 / 取消 / 等待 / 释放"| CORE
    CORE -->|"唤醒等待者"| MCP
    MCP -->|"agent.list"| REG
    MCP -->|"用户任务 / 任务 / 结果"| LEDGER
    MCP <-->|"ask.pending / ask.answer"| ACPC
    REG -->|"agents"| DB
    LEDGER -->|"用户任务、任务、结果、触发"| DB
    MCP -.->|"调用记录"| AUDIT
    ACPC -.->|"协议帧"| AUDIT
    CORE -.->|"派发、注入与进程记录"| AUDIT
    REG -.->|"占用与离线"| AUDIT
    LEDGER -.->|"状态迁移"| AUDIT
    AUDIT -.->|"追加写入"| AF
```

### 每个框在做什么

- **用户**：在 lead session 中提交完整的用户任务、接收 lead 回复与验收答复；不直接访问 hub。
- **lead session 宿主**：外部运行时，承载用户面对的 lead session，并把该 session 的 ACP 入口提供给 hub。hub 用这个入口对已有 session 发 `session/prompt`，写入状态变化并触发 lead 的下一轮；用户界面、会话生命周期与 lead 的权限/反馈仍由宿主负责，hub 不拥有 lead 的进程、会话和用户入口。
- **lead session**：外部、用户直接对话的唯一 Agent。根据用户任务拆分并点名 worker 子任务；每次收到状态变化注入后，根据原始用户任务和已经完成的 worker 结果判断继续拆子任务，还是调用 `user_task.finish` 结束用户任务。它通过 MCP 工具操作系统；开始时用 `user_task.open` 把完整用户任务交给 hub 保存。
- **MCP 工具面**：校验连接身份与参数，把 lead session / worker 的工具调用翻译成对调度核心、注册表、任务账本和 ACP 客户端的动作，输出任务快照、用户任务回执与请求响应。
- **调度核心**：合并原来的进程管理与任务调度。维护 worker 进程、ACP 会话、任务队列与定时器；按 lead 点名校验「在册、空闲、能力覆盖、一个 worker 一个任务」，必要时按模板拉起 worker；处理轮次结束、超时、权限超时、进程退出，并唤醒 `task.wait` 等待者。用户任务由 lead 通过工具登记；worker 子任务终态和待决策由调度核心写入 lead 触发，再交给 ACP 客户端对 lead session 发 `session/prompt`。它不托管 lead session，不替 lead 选人或拆分任务。
- **注册表**：把当前 worker 的身份、能力、忙闲、占用与进程号维护在 `agents` 表，供 `agent.list` 与调度核心读取；可拉起模板目录从配置装载，包含 `role` / `spawn` / `capabilities`。lead 不登记在注册表。
- **ACP 客户端**：对 worker 管理 hub 自己的会话：用调度核心给的 stdio 连接建会话、发 prompt、收 update、应答权限与 elicitation，把轮次结束、权限超时与待决策回报给调度核心。对 lead session 只使用宿主提供的已有 session 入口，发 `session/prompt` 注入状态变化；不创建、不关闭、不接管用户界面。
- **任务账本**：把用户任务（完整原文与状态）、worker 子任务、状态迁移、结果与 lead 触发写入 SQLite，供 MCP 工具面与调度核心读取；它只存当前状态，发生过什么由审计日志承担。
- **审计日志**：按序记录 hub 内部的信息传递，追加 JSON Lines 并算哈希链；只记不改，不参与业务判定。
- **worker**：按任务在自身工作目录执行，用 MCP 工具交结果；一个会话一次只跑一个任务。

配置 `configs/agents.toml` 给出 worker 模板、权限与可接受的 lead 身份；`state/hub.db` 存用户任务、子任务、结果、lead 触发与当前 worker 状态；`state/audit/` 存审计日志。装配层负责读配置、构造这些部件并注入模板与 socket，不是单独的运行部件；命令行入口 `run` 启动 hub，`mcp --stdio` 是 Agent 接入桥。lead session 在 hub 外，由外部宿主承载；hub 不启动、不登记、不管理它，也不提供用户入口。

## lead session 注入（ACP）

lead session 的宿主把用户当前使用的 session 以 ACP 入口提供给 hub：hub 的 ACP 客户端连接这个入口，对**已有的** lead session 调用 `session/prompt`，把状态变化作为该 session 的一个新 turn 写入并触发 lead 的下一轮。hub 不调用 `session/new` 创建 lead session，不启动 lead 进程，不接管用户界面；用户仍然直接面对这个 lead session。

| ACP 调用 | 方向 | 用途 |
| --- | --- | --- |
| `initialize` + `session/prompt` | hub → 宿主 ACP 入口 | 在已有 lead session 上写入状态变化并触发下一轮 |
| prompt 被接受 / `conflict` / `unavailable` | 宿主 → hub | 接受则触发已投递；用户或 lead 正在轮次中、或入口不可用时保留触发 |

- 目标 lead session 由宿主绑定并作为 ACP 入口提供；hub 不发现、不切换 lead session。
- 注入消息以状态变化为主：`user_task_id`、`task_id`、`kind`、终态与结果；需要评审判断时，hub 同时带上 `user_tasks.request` 中的完整原始用户任务。消息在 hub 里组装，不另存副本；`lead_triggers` 只记引用与投递状态。
- ACP 一个 session 同时只允许一个 turn；用户正在对话或 lead 忙时，宿主会让 prompt 失败或返回冲突，hub 把触发留在 `lead_triggers` 中重试。宿主负责用户轮次与注入轮次（一次只跑一个 turn）；hub 只保证触发不丢。
- hub 不处理 lead session 的用户界面、权限与输出；这些仍由宿主承载。hub 的 ACP 注入连接只负责写入 prompt 和接收是否接受/冲突/不可用。
- 具体 ACP 连接与 session 目标由宿主的 ACP 入口提供；这是本期的外部依赖，不在 hub 进程内，也不需要再定义一套自定义注入协议。

## 一次用户任务：派活与评审

用户在 lead session 里给出完整用户任务。lead 先通过 MCP 的 `user_task.open` 把原文交给 hub 保存，再拆分 worker 子任务。每个子任务进入终态后，调度核心写入 lead 触发，并交给 ACP 客户端对宿主提供的已有 lead session 发 `session/prompt`，写入「原始用户任务 + 本次子任务结果」并触发下一轮。lead 继续调用 `task.assign` 拆子任务，或调用 `user_task.finish` 结束用户任务。hub 不保存任务依赖，也不自动创建下一个子任务。

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant L as lead session
    participant M as MCP 工具面
    participant H as lead session 宿主
    participant C as 调度核心
    participant K as 任务账本
    participant R as 注册表
    participant A as ACP 客户端
    participant W as worker

    U->>L: 完整用户任务原文
    L->>M: user_task.open(request)
    M->>K: 建 user_task（原文，open）
    M-->>L: user_task_id
    L->>M: agent.list(capability)
    M->>R: 取在册 worker、忙闲与模板
    R-->>M: 快照
    M-->>L: 快照
    L->>M: task.assign(user_task_id, goal, acceptance, deadline, worker)
    M->>K: 建子任务 queued
    M->>C: submit(task)
    M-->>L: 任务号 + queued（立即返回）
    C->>K: 取 queued 任务
    C->>R: 校验在册、空闲、能力并占用；点名模板时拉起并登记 worker
    C->>A: ensure_session / prompt
    A->>W: session/prompt
    W->>M: task.complete(task_id, summary, refs)
    M->>K: attach_result，state=done
    M->>C: release_agent(agent_id)
    M-->>W: 幂等确认
    C->>K: 读 result，写 lead 触发
    C->>A: 投递 lead 触发（状态变化）
    A->>H: session/prompt（已有 lead session）
    H->>L: 写入 session，启动下一轮
    alt 还需要继续拆分
        L->>M: task.assign(同一个 user_task_id, 新子任务)
        Note over L,K: 新子任务终态后再次经 ACP 注入并触发 lead，形成线性链
    else 用户任务完成
        L->>M: user_task.finish(user_task_id, done)
        M->>K: user_task=done，后续不再触发
    end
    L-->>U: 回复 / 汇总
```

- **用户任务登记**：hub 看不到用户与 lead session 的对话；完整原文由 lead 调 `user_task.open` 交给 hub，之后每个子任务都带同一个 `user_task_id`。`user_task.open` 只登记，不触发 lead，因为 lead 当前就在用户这一轮里。
- **触发归 hub、判断归 lead**：每个子任务进入终态（`done` / `failed` / `cancelled`），只要用户任务未结束，调度核心就写一条 lead 触发。lead 忙或宿主 ACP 入口不可用时触发在 `lead_triggers` 中排队，不丢。注入消息包含原始用户任务与本次子任务结果；lead 也可以用 `task.wait` 重新读取已终态子任务的结果。
- **选人归 lead**：lead 先用 `agent.list` 看清谁在线、谁空闲、各自能做什么，再在 `task.assign` 里点名；调度核心只做「在册、空闲、能力覆盖、一个 worker 一个任务」四项校验后下发，不自行换人。目标不可用就留在队列，重试耗尽或不可重试才把原因告诉 lead。
- **复用与新建**：lead 点名在册 worker 就直接派；点名模板时，调度核心先找同模板的空闲实例，找到就复用，没有才拉起新 worker。每个实例的 `agent_id` 形如 `模板名#n`，同一模板可以有多个实例。
- **确认完成**：worker 子任务以 `task.complete` 为完成，轮次结束不算；用户任务以 lead 调用 `user_task.finish` 为完成，hub 不自动推断。用户任务下还有 `queued` / `running` / `blocked` 子任务时，`finish` 返回 `conflict`；lead 先等它们结束或取消。
- **结束后的边界**：用户任务进入 `done` / `cancelled` 后，不再接受新的 `task.assign`，该用户任务尚未投递的触发不再投递。
- **线性链与并行**：线性链 A → B 由 lead 在 A 的终态注入后再 `task.assign` B 形成；并行子任务同理，各自终态都会触发评审。hub 没有 DAG、依赖字段或自动续跑。

## 权限与人工确认

worker 运行工具时可能被 ACP 的 `session/request_permission` 拦住，也可能用 elicitation 向客户端要信息；hub 是 ACP 客户端，必须应答。按四档处理：

| 档位 | 行为 |
| --- | --- |
| 规则放行 | 命中放行清单，直接允许 |
| 硬性拒绝 | 命中禁止清单，直接拒绝；配置只能加严，不能放宽 |
| lead 自治 | 落在 lead 可自行放行的类别里，先把摘要交给 lead；lead 能判就答并说明理由 |
| 用户拍板 | lead 判不了或超出自治，转用户；lead 只转述结构化摘要与自己的建议 |

- elicitation 与权限走同一通道：区别只是答案是枚举选项还是文本 / 表单，hub 只搬运。
- 待决策作为一条 lead 触发，经 ACP `session/prompt` 注入 lead session；lead 用 `ask.pending` / `ask.answer` 读取和回答。用户只和 lead session 对话，worker 不直接触达用户。
- 超时按拒绝并 `session/cancel`，任务置 `blocked`；lead 补完信息后可重新排队。
- 决策要留痕：审计记任务号、工具、档位、`decision_source` 与理由；lead 拿不准就必须转用户。

## 审计日志

原则：hub 内部每一次信息传递都要留痕；审计只记不改，不参与业务判定，也不用于重建状态。

| 层面 | 传递 | 记录内容 |
| --- | --- | --- |
| ACP | `initialize`、`session/new`、`session/prompt`、`session/cancel`、`session/update`、`session/request_permission`、elicitation | 方法名、会话、任务、方向、参数摘要、应答与耗时；prompt 正文默认只记哈希与长度 |
| MCP 工具面 | `tools/list`、`tools/call`（`task.*`、`ask.*`、`agent.list`、`user_task.open`、`user_task.finish`） | 调用方身份、工具名、脱敏参数、返回状态、耗时 |
| 调度核心 | worker 任务入队、占用、下发、超时、进程启停与退出、lead 触发写入与注入 | 任务号、worker、状态、触发原因 |
| 任务账本 | 用户任务与子任务的状态迁移、结果 | 任务号 / user_task_id、前后状态、原因 |
| lead 触发与注入 | 状态变化触发的写入；对宿主提供的 lead session 发 ACP `session/prompt` 并启动一轮 | user_task_id、task_id、kind、是否被 ACP prompt 接受 |
| 人工决策 | 权限与 elicitation 的四档处理 | 档位、`decision_source`、理由 |

- 记录以 JSON Lines 追加写到 `state/audit/`，每行带 `prev_hash` / `hash` 哈希链；与 `state/hub.db` 分开落盘。
- 密钥、令牌、密码类字段替换为 `<redacted>`；prompt 与工具参数正文默认只记哈希。
- 只读追溯，不开放 MCP 查询；保留期、轮转、校验与写盘故障的兜底见 [proposal.md](proposal.md)。

## MCP 工具面

工具层只用 MCP 标准方法：`initialize`、`tools/list`、`tools/call`、`notifications/cancelled`。

### 传输与身份

hub 在 `state/run/mcp.sock` 上监听本机 Unix 域套接字，不开 TCP 端口。lead session 在 hub 外，用自己的 MCP 配置经 `alpaca_agent_hub mcp --stdio` 桥接入；worker 由调度核心拉起，在 `session/new` 时注入指向同一 hub 的 shim。连接先发 `hub/hello`（`agent_id` + `role`）绑定身份，请求参数里的身份字段不参与判定。lead 必须是配置中的 lead，不登记、不进 `agent.list` 候选；worker 必须在注册表中。socket 目录 `0700`、文件 `0600`，本机同 uid 是本期信任边界。

| 工具 | 调用方 | 参数 | 返回与副作用 |
| --- | --- | --- | --- |
| `agent.list` | lead / worker | `capability`（可选） | 在册 worker 的能力、忙闲、当前任务号与可拉起模板 |
| `user_task.open` | lead | `request`（完整用户任务原文） | 新建用户任务（`open`），返回 `user_task_id`；供后续 `task.assign` 归属，不触发 lead |
| `task.assign` | lead | `user_task_id`、`goal`、`acceptance`、`deadline`、`worker`（必填，在册实例名或模板名）、`capabilities`（可选） | 在指定用户任务下建子任务入队，立即返回任务号与 `queued`；派发由调度核心处理，目标不可用留在队列，不自行换人 |
| `task.status` | lead / worker | `task_id` | 任务状态机当前值、最近状态变化、占用者、所属 user_task_id |
| `task.list` | lead | `state`、`worker`、`user_task_id`、`limit`、`cursor` | 任务清单，可按用户任务过滤 |
| `task.complete` | worker | `task_id`、`summary`、`refs`、`usage`（可选） | 任务置 `done`，向注册表释放占用；终态触发 lead 评审 |
| `task.cancel` | lead | `task_id`、`reason` | 取消或改派前置动作，释放 worker |
| `task.wait` | lead | `task_id`、`timeout_s`（1..60，默认 30） | 等子任务到终态并返回快照与结果；到点返回当前快照，终态任务也可用它重读结果。它不代替 lead 触发 |
| `user_task.finish` | lead | `user_task_id`、`outcome`（`done` / `cancelled`） | 结束用户任务；仍有活动子任务时返回 `conflict`，成功后不再触发 |
| `ask.pending` | lead | `task_id`（可选） | 待决策清单：类型、任务号、工具、命令、路径、选项、剩余秒数 |
| `ask.answer` | lead | `question_id`、`decision`（`allow_once` / `reject` / `allow_always`）、`text` | 回填权限 / elicitation 应答；重复回答幂等 |

本期共 11 个工具：`agent.list`、6 个 `task.*`、2 个 `ask.*`、`user_task.open`、`user_task.finish`。lead 由 ACP 注入触发，不通过工具返回的未读计数取通知；`task.wait` 保留为同一 turn 内等待结果的工具，评审链路由 lead 触发队列驱动。外部事件与 `task.progress` 工具见 [proposal.md](proposal.md)；worker 间通信由其他信息模块处理。

## ACP 调用面

| 方向 | 方法 | 用途 |
| --- | --- | --- |
| hub 发起 | `initialize` | 握手，拿对端能力声明 |
| hub 发起 | `session/new` | 建 worker 会话，注入 `mcpServers`（hub 的 stdio shim）与工作目录 |
| hub 发起 | `session/prompt` | 向 worker 派活；对宿主提供的已有 lead session 注入状态变化并触发下一轮 |
| hub 发起 | `session/cancel` | 中断 worker 当前轮次 |
| hub 发起 | `session/close` | 回收 worker 会话；进程由调度核心随后停止 |
| hub 接收 | `session/update` | 流式更新；本期不做进度查询与持久化 |
| hub 接收 | `session/request_permission` | worker 权限协商，按上一节的四档处理；lead 的权限由宿主负责 |
| hub 接收 | `elicitation` | worker 向客户端要信息，与权限同通道升级 |

hub 的 ACP 客户端有两类连接：worker 会话由 hub 建、用、关；外部 lead session 由宿主提供已有 ACP 入口，hub 只发 `session/prompt` 注入，不调用 `session/new` / `session/close`，也不接管用户界面与权限。注入失败或冲突的触发留在 `lead_triggers` 中重试。

## 状态、持久化与失败模式

- SQLite `state/hub.db`：保存用户任务（完整原文与状态）、worker 子任务、状态事件、结果、lead 触发队列与当前 worker 状态（`agents`）。任务与 worker 状态以库为准；重启后不自动重派在飞任务，也不自动补投触发，自动恢复见 [proposal.md](proposal.md)。字段与表定义见 [datatype.md](datatype.md)。
- 内存：调度核心的 worker 任务队列与定时器、worker 的 ACP 会话与轮次句柄、lead ACP prompt 的在途状态、`task.wait` 等待项；随进程消失。
- 审计：`state/audit/` 下的 JSON Lines，与 SQLite 分开落盘，见上一节。
- 当前 worker 状态：`agents` 表就是可查看的快照，任意 SQLite 只读客户端可直接看；需要任务详情时按 `current_task` 关联 `tasks`。本期不内建看板，见 [proposal.md](proposal.md)。
- 凭据缺失启动即报错，不静默降级。
- worker 进程异常退出：正在执行的任务置 `failed`，写入 lead 触发；不自动重启或重跑，改派由 lead 决定。
- lead session 宿主的 ACP 入口不可用/忙：触发留在 `lead_triggers`，宿主恢复后重试；hub 不管理 lead 的进程或用户界面。
- lead session 退出：用户当前对话界面消失；hub 仍保留用户任务与触发，但不自动创建新 lead session。
- 目标不可用或重试耗尽：任务留在队列或回报 lead，不自动换人。
- 权限或 elicitation 无人应答：按拒绝处理并 `session/cancel`，任务置 `blocked`。
- 审计写盘失败：不静默丢失记录；具体降级方式见 [proposal.md](proposal.md)。
- Agent 输出只当数据，绝不进系统指令。

## 不在本期

外部事件输入、进度、专用看板与查看器、备份 / 恢复 / schema 迁移、保留期清理、进程自动重启、孤儿清理、重启自动恢复、可选传输与部署形态等，见 [proposal.md](proposal.md)。worker 之间的通信不在本项目范围，后续由其他信息模块处理。审计日志、用户任务、任务账本、注册表、lead 触发与调度核心属于本期必需内容。lead session 由宿主提供已有 ACP 入口，这是本期的外部依赖；具体宿主适配不在 hub 进程内。

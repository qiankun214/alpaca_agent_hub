# alpaca_agent_hub 架构设计

> 一句话：hub 是常驻中枢进程，向下用 ACP（Agent Client Protocol，智能体客户端协议）拉起并驱动 worker，向上用 MCP（Model Context Protocol，模型上下文协议）为 lead 与 worker 提供任务、点对点消息与人工决策工具；状态落 SQLite，审计另落文件，不开 TCP 端口。
> 本期只保留正常派活闭环、点对点消息、权限与人工确认、当前 worker 状态查看和审计。外部事件输入、进度、专用看板、运维与容灾等见 [proposal.md](proposal.md)。规格见 [spec.md](spec.md)，接口见 [top_design.md](top_design.md)，数据结构见 [datatype.md](datatype.md)，速查见 [../AGENTS.md](../AGENTS.md)。

## 角色与边界

| 角色 | 是什么 | 硬约束 |
| --- | --- | --- |
| lead | 运行在 hub 外的 Agent | 唯一面向用户；拆解需求、点名派发、验收与汇总；hub 不拉起、不登记 |
| worker | 被调度核心拉起的执行 Agent | 一个会话一次只跑一个任务，不并发；也是 MCP 客户端 |
| hub | 常驻中枢进程 | ACP 客户端、MCP 服务器、状态持有者；按 lead 点名下发，不替 lead 选人 |

hub 只做三件事：**派活**（把 lead 点名的任务校验后交给 worker）、**记账**（任务、消息与审计）、**中转**（worker 进程与消息转发）。它不替 Agent 思考，也不替用户拍板——派给谁由 lead 决定。

## 整体架构

```mermaid
flowchart LR
    U["用户"]
    L["lead"]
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

    U -->|"需求与验收"| L
    L -->|"agent.list / task.* / peer.* / ask.*"| MCP
    L -->|"汇总与验收答复"| U
    C -->|"模板与进程配置"| CORE
    C -.->|"模板目录"| REG
    C -.->|"权限配置"| ACPC
    MCP -->|"派活 / 取消 / 等待 / 释放"| CORE
    MCP -->|"agent.list"| REG
    MCP -->|"任务 / 结果 / 消息"| LEDGER
    MCP <-->|"ask.pending / ask.answer"| ACPC
    CORE <-->|"注册 / 占用 / 校验"| REG
    CORE <-->|"任务状态与结果"| LEDGER
    CORE -->|"拉起 / 停止"| W1
    CORE -->|"拉起 / 停止"| W2
    CORE -->|"连接与派活"| ACPC
    CORE -->|"终态通知"| ACPC
    CORE -->|"唤醒等待者"| MCP
    ACPC -->|"轮次结束 / 权限超时"| CORE
    ACPC -->|"session/prompt"| W1
    ACPC -->|"session/prompt"| W2
    W1 -->|"session/update"| ACPC
    W1 -->|"task.complete / peer.send"| MCP
    W2 -->|"peer.inbox / peer.reply"| MCP
    ACPC -->|"写 lead 收件箱"| LEDGER
    REG -->|"agents"| DB
    LEDGER -->|"任务、结果与消息"| DB
    MCP -.->|"调用记录"| AUDIT
    ACPC -.->|"协议帧"| AUDIT
    CORE -.->|"派发与进程记录"| AUDIT
    REG -.->|"占用与离线"| AUDIT
    LEDGER -.->|"状态迁移"| AUDIT
    AUDIT -.->|"追加写入"| AF
```

### 每个框在做什么

- **用户**：提出需求、给验收意见。
- **lead**：hub 外的唯一用户出口；拆解需求，先用 `agent.list` 看 worker 与模板，再用 `task.assign` 点名派发；等待并验收结果，需要时用 `ask.*` 答复待决策，最后汇总给用户。
- **MCP 工具面**：校验连接身份与参数，把 lead / worker 的工具调用翻译成对调度核心、注册表、任务账本和 ACP 客户端的动作，输出任务快照、回执与未读计数。
- **调度核心**：合并原来的进程管理与任务调度。维护任务队列、worker 进程与定时器；按 lead 点名的对象校验「在册、空闲、能力覆盖、一个 worker 一个任务」，必要时按模板拉起 worker；通过 ACP 客户端建会话并下发；处理轮次结束、超时、权限超时、进程退出，读结果、通知 lead 并唤醒 `task.wait`。不替 lead 选人。没有强性能要求，队列、定时器与进程监管都在这个核心内顺序处理，不再拆成两个部件。
- **注册表**：把当前 worker 的身份、能力、忙闲、占用与进程号维护在 `agents` 表，供 `agent.list` 与调度核心读取；可拉起模板目录从配置装载，包含 `role` / `spawn` / `capabilities`。
- **ACP 客户端**：用调度核心给的 stdio 连接建会话、发 prompt、收 update、应答权限与 elicitation，把轮次结束、权限超时回报给调度核心；当前 lead 在 hub 外，终态与待决策通知写进 lead 收件箱。
- **任务账本**：把任务、状态迁移、结果与点对点消息写入 SQLite，供 MCP 工具面与调度核心读取；它只存当前状态，发生过什么由审计日志承担。
- **审计日志**：按序记录 hub 内部的信息传递，追加 JSON Lines 并算哈希链；只记不改，不参与业务判定。
- **worker**：按任务在自身工作目录执行，用 MCP 工具交结果、发点对点消息；一个会话一次只跑一个任务。

配置 `configs/agents.toml` 给出 worker 模板与进程 / 权限配置；`state/hub.db` 存任务、结果、点对点消息与当前 worker 状态；`state/audit/` 存审计日志。装配层负责读配置、构造这些部件并注入模板与 socket，不是单独的运行部件；命令行入口 `run` 启动 hub，`mcp --stdio` 是接入桥。

## 一次派活

派给谁由 lead 决定：lead 先用 `agent.list` 看清谁在线、谁空闲、各自能做什么，再在 `task.assign` 里点名。调度核心不参与比较与打分，只做「在册、空闲、能力覆盖、一个 worker 一个任务」四项校验后下发；目标不可用就留在队列，重试耗尽或不可重试才把原因告诉 lead，不自行换人。

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant L as lead
    participant M as MCP 工具面
    participant R as 注册表
    participant C as 调度核心
    participant K as 任务账本
    participant A as ACP 客户端
    participant W as worker

    U->>L: 需求与验收标准
    L->>L: 拆解子任务，定验收
    L->>M: agent.list(capability)
    M->>R: 取在册 worker、忙闲与模板
    R-->>M: 快照
    M-->>L: 快照
    L->>L: 决定点名的 worker 或模板
    L->>M: task.assign(goal, acceptance, deadline, worker)
    M->>K: 建任务，state=queued
    M->>C: submit(task)
    M-->>L: 任务号 + queued（立即返回）
    C->>K: 取 queued 任务
    C->>R: 校验在册、空闲、能力
    alt 点名的在册 worker 可用
        R-->>C: 可用
    else 点名模板
        C->>C: 复用同模板空闲实例，或拉起新 worker
        C->>R: 登记新 worker
    end
    C->>R: 占用 worker
    C->>A: ensure_session / prompt
    A->>W: session/prompt
    W->>M: task.complete(task_id, summary, refs)
    M->>K: attach_result，state=done
    M->>C: release_agent(agent_id)
    M-->>W: 幂等确认
    C->>K: 读 result
    C->>A: notify_lead(task_done)
    A->>K: 写 lead 收件箱
    C->>M: wake_task(task_id)
    C->>R: 释放占用
    L->>M: task.wait 或下一次工具返回
    M-->>L: 终态与结果
    L-->>U: 验收与汇总
```

- **选人归 lead**：候选比较、任务与人的匹配、拆分粒度都在 lead 的推理里完成；hub 只维护可被查询的事实（谁在、谁忙、会什么），并守住「一个 worker 一个任务」这条硬约束。
- **复用与新建**：lead 点名在册 worker 就直接派；点名模板时，调度核心先找同模板的空闲实例，找到就复用，没有才拉起新 worker。每个实例的 `agent_id` 形如 `模板名#n`，同一模板可以有多个实例。
- **注册与占用**：拉起、登记、占用都由调度核心完成；登记结果置 `idle`，占用由调度核心写注册表。这些都在同一个核心内完成，不再经进程管理回调。
- **结果怎么回 lead**：当前 lead 在 hub 外，hub 没有它的 ACP 会话；结果与待决策通知写入任务账本的 lead 收件箱，lead 下次调工具时随 `unread_peer` 取到，或用 `task.wait` 在同一 turn 内等终态。
- **任务完成判定**：任务是否完成以 `task.complete` 为准，不以轮次结束为准。轮次结束只说明 worker 停下来等指令，任务仍是 `running`；超时由调度核心 `cancel` 并回报 lead，改派与否由 lead 决定。

## 点对点消息

Agent 之间不直连：消息一律经 hub 的 MCP 工具面中转、落任务账本，再按收件箱规则送到对方手里。工具名仍为 `peer.*`。

```mermaid
sequenceDiagram
    autonumber
    participant A as worker A
    participant M as MCP 工具面
    participant R as 注册表
    participant K as 任务账本
    participant B as worker B

    A->>M: peer.send(task_id, to=B, kind, body)
    M->>R: 查 B 是否在线
    alt B 可达
        R-->>M: 在线
        M->>K: 落消息并写审计
        M-->>A: 投递回执
    else B 不可达
        R-->>M: 不在线
        M-->>A: undeliverable
    end
    B->>M: 任意工具调用，或 peer.inbox
    M->>K: 取未读并标记已读
    K-->>M: 未读消息 + 剩余未读数
    M-->>B: 返回附带未读
    B->>M: peer.reply(message_id, text)
    M->>K: 标记原消息已回复并写回复
    M-->>B: 回执
    Note over K,A: 回执进 A 的收件箱，A 下次调工具或 peer.inbox 时取到
```

规则：

- **只经 hub 中转**：worker 没有监听端口，不能直连彼此；每条消息记录发送方、接收方、所属任务与时间。
- **点对点、有向**：`peer.send` 一次一个接收方；没有广播，也不做群聊。
- **不打断正在跑的 worker**：hub 不往运行中的轮次里插话，消息只落收件箱；worker 调 `peer.inbox` 或任意工具时，返回里带未读。
- **生命周期跟随任务**：消息绑定 `task_id`；目标已退出或不可达时，hub 给发送方回 `undeliverable`，不静默丢弃。
- **必要时升级**：跨任务、需要新增人手的沟通不靠点对点消息，走 `task.assign` 交给调度核心，避免私下拉出旁路流程。

## 权限与人工确认

worker 运行工具时可能被 ACP 的 `session/request_permission` 拦住，也可能用 elicitation 向客户端要信息；hub 是 ACP 客户端，必须应答。按四档处理：

| 档位 | 行为 |
| --- | --- |
| 规则放行 | 命中放行清单，直接允许 |
| 硬性拒绝 | 命中禁止清单，直接拒绝；配置只能加严，不能放宽 |
| lead 自治 | 落在 lead 可自行放行的类别里，先把摘要交给 lead；lead 能判就答并说明理由 |
| 用户拍板 | lead 判不了或超出自治，转用户；lead 只转述结构化摘要与自己的建议 |

- elicitation 与权限走同一通道：区别只是答案是枚举选项还是文本 / 表单，hub 只搬运。
- 当前 lead 在 hub 外，没有 ACP 推送；待决策写入 lead 收件箱，lead 用 `ask.pending` / `ask.answer` 读取和回答。用户只和 lead 对话，worker 不直接触达用户。
- 超时按拒绝并 `session/cancel`，任务置 `blocked`；lead 补完信息后可重新排队。
- 决策要留痕：审计记任务号、工具、档位、`decision_source` 与理由；lead 拿不准就必须转用户。

## 审计日志

原则：hub 内部每一次信息传递都要留痕；审计只记不改，不参与业务判定，也不用于重建状态。

| 层面 | 传递 | 记录内容 |
| --- | --- | --- |
| ACP | `initialize`、`session/new`、`session/prompt`、`session/cancel`、`session/update`、`session/request_permission`、elicitation | 方法名、会话、任务、方向、参数摘要、应答与耗时；prompt 正文默认只记哈希与长度 |
| MCP 工具面 | `tools/list`、`tools/call`（`task.*`、`peer.*`、`ask.*`、`agent.list`） | 调用方身份、工具名、脱敏参数、返回状态、耗时 |
| 调度核心 | 建任务、入队、占用、下发、超时、进程启停与退出 | 任务号、worker、状态、触发原因 |
| 任务账本 | 状态迁移 | 任务号、前后状态、原因 |
| 人工决策 | 权限与 elicitation 的四档处理 | 档位、`decision_source`、理由 |

- 记录以 JSON Lines 追加写到 `state/audit/`，每行带 `prev_hash` / `hash` 哈希链；与 `state/hub.db` 分开落盘。
- 密钥、令牌、密码类字段替换为 `<redacted>`；prompt 与工具参数正文默认只记哈希。
- 只读追溯，不开放 MCP 查询；保留期、轮转、校验与写盘故障的兜底见 [proposal.md](proposal.md)。

## MCP 工具面

工具层只用 MCP 标准方法：`initialize`、`tools/list`、`tools/call`、`notifications/cancelled`。

### 传输与身份

hub 在 `state/run/mcp.sock` 上监听本机 Unix 域套接字，不开 TCP 端口。lead 与 worker 都通过 `alpaca_agent_hub mcp --stdio` 桥接入，先发 `hub/hello`（`agent_id` + `role`）绑定身份；请求参数里的身份字段不参与判定。lead 必须是配置中的 lead，不登记、不进 `agent.list` 候选；worker 必须在注册表中。socket 目录 `0700`、文件 `0600`，本机同 uid 是本期信任边界。

| 工具 | 调用方 | 参数 | 返回与副作用 |
| --- | --- | --- | --- |
| `agent.list` | lead / worker | `capability`（可选） | 在册 worker 的能力、忙闲、当前任务号与可拉起模板 |
| `task.assign` | lead | `goal`、`acceptance`、`deadline`、`worker`（必填，在册实例名或模板名）、`capabilities`（可选） | 建任务入队，立即返回任务号与 `queued`；派发由调度核心处理，目标不可用留在队列，不自行换人 |
| `task.status` | lead / worker | `task_id` | 任务状态机当前值、最近状态变化、占用者 |
| `task.list` | lead | `state`、`worker`、`limit`、`cursor` | 任务清单 |
| `task.complete` | worker | `task_id`、`summary`、`refs`、`usage`（可选） | 任务置 `done`，结果由调度核心投给 lead，释放 worker；重复调用幂等 |
| `task.cancel` | lead | `task_id`、`reason` | 取消或改派前置动作，释放 worker |
| `task.wait` | lead | `task_id`、`timeout_s`（1..60，默认 30） | 等任务到终态；到点返回当前快照 |
| `peer.send` | lead / worker | `to`、`kind`（`inform` / `request`）、`text`、`task_id`、`refs`（可选） | 投递到目标收件箱；目标不可达返回 `undeliverable` |
| `peer.inbox` | worker | `timeout_s`、`task_id`（可选）、`since_seq`（可选） | 取未读点对点消息与剩余未读数 |
| `peer.reply` | worker | `message_id`、`text` | 回复一条 `request`，回执进原发送方收件箱 |
| `ask.pending` | lead | `task_id`（可选） | 待决策清单：类型、任务号、工具、命令、路径、选项、剩余秒数 |
| `ask.answer` | lead | `question_id`、`decision`（`allow_once` / `reject` / `allow_always`）、`text` | 回填权限 / elicitation 应答；重复回答幂等 |

本期共 12 个工具：`agent.list`、6 个 `task.*`、3 个 `peer.*`、2 个 `ask.*`。所有工具返回都带 `unread_peer`；任务类工具再带任务快照。外部事件与 `task.progress` 工具见 [proposal.md](proposal.md)。

## ACP 调用面

| 方向 | 方法 | 用途 |
| --- | --- | --- |
| hub 发起 | `initialize` | 握手，拿对端能力声明 |
| hub 发起 | `session/new` | 建会话，注入 `mcpServers`（hub 的 stdio shim）与工作目录 |
| hub 发起 | `session/prompt` | 派活，开一个轮次 |
| hub 发起 | `session/cancel` | 中断当前轮次 |
| hub 发起 | `session/close` | 回收会话；进程由调度核心随后停止 |
| hub 接收 | `session/update` | 流式更新；本期不做进度查询与持久化 |
| hub 接收 | `session/request_permission` | 权限协商，按上一节的四档处理 |
| hub 接收 | `elicitation` | Agent 向客户端要信息，与权限同通道升级 |

## 状态、持久化与失败模式

- SQLite `state/hub.db`：保存任务、状态事件、结果、点对点消息与当前 worker 状态（`agents`）。任务与 worker 状态以库为准；重启后不自动重派在飞任务，自动恢复见 [proposal.md](proposal.md)。字段与表定义见 [datatype.md](datatype.md)。
- 内存：调度核心的任务队列与定时器、ACP 会话与轮次句柄、长轮询等待者；随进程消失。
- 审计：`state/audit/` 下的 JSON Lines，与 SQLite 分开落盘，见上一节。
- 当前 worker 状态：`agents` 表就是可查看的快照，任意 SQLite 只读客户端可直接看；需要任务详情时按 `current_task` 关联 `tasks`。本期不内建看板，见 [proposal.md](proposal.md)。
- 凭据缺失启动即报错，不静默降级。
- worker 进程异常退出：正在执行的任务置 `failed`，不自动重启或重跑，改派由 lead 决定。
- 目标不可用或重试耗尽：任务留在队列或回报 lead，不自动换人。
- 点对点消息不可达：回执返回发送方，不静默丢弃。
- 权限或 elicitation 无人应答：按拒绝处理并 `session/cancel`，任务置 `blocked`。
- 审计写盘失败：不静默丢失记录；具体降级方式见 [proposal.md](proposal.md)。
- Agent 输出只当数据，绝不进系统指令。

## 不在本期

外部事件输入、进度、专用看板与查看器、备份 / 恢复 / schema 迁移、保留期清理、进程自动重启、孤儿清理、重启自动恢复、可选传输与部署形态等，见 [proposal.md](proposal.md)。审计日志、任务账本、注册表与调度核心属于本期必需内容。

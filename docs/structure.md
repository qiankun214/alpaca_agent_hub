# alpaca_agent_hub 架构设计

> 一句话：hub 是常驻中枢进程，向下用 ACP（Agent Client Protocol，智能体客户端协议）拉起并驱动 Agent 子进程，向上用 MCP（Model Context Protocol，模型上下文协议）给它们提供任务与同侪通信工具；全程标准输入输出，不监听端口。
> 完整规格见 [spec.md](spec.md)，速查见 [../AGENTS.md](../AGENTS.md)，组件间接口与数据类型见 [top_design.md](top_design.md)。本文是架构视图：整体结构、每个部件的输入与输出、两条协议面的方法清单。

## 角色与边界

| 角色 | 是什么 | 硬约束 |
| --- | --- | --- |
| lead | 唯一面向用户的 Agent | 理解需求、拆解、派发、验收、汇总，是唯一出口 |
| worker | 被 hub 拉起的执行 Agent | 一个会话一次只跑一个任务，不并发；也是 MCP 客户端 |
| hub | 中枢进程 | 同时是 ACP 客户端（对 worker）、MCP 服务器（对 lead 与 worker）、状态持有者；按 lead 的点名下发，不替 lead 选人 |

hub 只做三件事：**派活**（把 lead 点名的任务校验后交给指定 worker）、**记账**（任务状态机、消息与审计）、**中转**（进程管理、事件归一、worker 之间的消息转发）。它不替 Agent 思考，也不替用户拍板——派给谁由 lead 决定。

本阶段做任务编排与 worker 间的点对点通信；不做 AI 聊天室：没有房间、群聊与广播、@ 待办（推迟项见文末）。

## 整体架构

```mermaid
flowchart LR
    U["用户"]
    L["lead 主 Agent"]
    C["配置 agents.toml"]
    EXT["外部事件源（webhook / CI / 定时器 / 文件变化）"]

    subgraph HUB["hub 进程（alpaca_agent_hub）"]
        direction TB
        MCP["MCP 工具面"]
        SCHED["任务调度器"]
        REG["注册表"]
        ACPC["ACP 客户端"]
        PMGR["进程管理"]
        LEDGER["任务账本"]
        EXP["看板导出"]
        ENTRY["事件入口"]
        AUDIT["审计日志"]
    end

    W1["worker A"]
    W2["worker B"]
    FILES["状态目录 state/"]
    BROW["浏览器页（file://）"]
    DESK["桌面窗口（Tkinter）"]

    U -->|"需求"| L
    L -->|"task.* / peer.*"| MCP
    C -->|"启动参数"| PMGR
    EXT -.->|"外部事件"| ENTRY
    MCP -.->|"调用记录"| AUDIT
    ACPC -.->|"协议帧"| AUDIT
    PMGR -.->|"启停记录"| AUDIT
    ENTRY -.->|"采集记录"| AUDIT
    LEDGER -.->|"状态迁移"| AUDIT
    AUDIT -.->|"按日卷"| FILES
    ENTRY -->|"写入事件"| LEDGER
    ENTRY -->|"唤醒订阅"| MCP
    C -.->|"导出路径与频率"| EXP
    REG -.->|"Agent 快照"| EXP
    LEDGER -.->|"任务事件"| EXP
    EXP -.->|"原子写"| FILES
    FILES -.->|"加载 state.js"| BROW
    FILES -.->|"读取 state.json"| DESK
    MCP -->|"下发派活"| SCHED
    MCP -->|"agent.list"| REG
    MCP -->|"task 快照"| LEDGER
    SCHED <-->|"占用与校验"| REG
    SCHED <-->|"任务事件"| LEDGER
    SCHED -->|"派活指令"| ACPC
    SCHED -->|"notify_lead"| ACPC
    SCHED -->|"wake_task"| MCP
    SCHED -->|"启停与重启"| PMGR
    ACPC -->|"轮次异常"| SCHED
    PMGR -->|"在线状态"| REG
    PMGR -->|"stdio 连接"| ACPC
    ACPC -->|"session/prompt"| W1
    ACPC -->|"session/prompt"| W2
    W1 -->|"session/update"| ACPC
    W1 -->|"task.complete / peer.send"| MCP
    W2 -->|"peer.inbox"| MCP
    ACPC -->|"结果与待决策"| L
    L -->|"答复"| U
```

### 每个框在做什么

- **用户**：根据收到的答复与进度提出需求、给验收意见，输出新的要求或验收结论。
- **lead 主 Agent**：根据用户需求与 hub 推回的进度和结果，把需求拆成子任务、定验收标准，先用 `agent.list` 看清能力与忙闲再在 `task.assign` 里点名派给哪个 worker，必要时用 `peer.*` 追问、用 `task.wait` 在同一个 turn 内等结果，输出面向用户的汇总答复。
- **MCP 工具面**：根据 Agent 的工具调用校验身份与参数，翻译成入队、查询（成员问注册表、任务问账本）、收件箱读写、交结果，以及同一 turn 内等待结果（`task.wait` 长轮询），输出任务快照或投递回执。
- **任务调度器**：根据 lead 在 `task.assign` 里点名的 worker 与注册表的占用状态，校验「在册、空闲、能力覆盖、一个 worker 一个任务」并下发派活指令，超时 `cancel` 后回报 lead；目标不可用就退回队列并按退避重试，重试耗尽或不可重试才说明原因，不自行换人。任务进入终态后，它读结果并经 ACP 客户端把终态通知投回 lead，再唤醒 `task.wait` 的等待者。
- **注册表**：根据进程管理报来的启停与调度器写回的占用，维护每个 Agent 的身份、能力与忙闲，输出供 lead 选人的快照（附可拉起的模板）。
- **ACP 客户端**：根据派活指令与进程管理给的连接建会话、发 `session/prompt`、收 `session/update`，向调度器报轮次异常，并负责把结果与待决策投给 lead：P0 的 lead 是外部 Agent、hub 没有它的会话，统一写账本收件箱；P1 由 hub 托管 lead 且存在会话时才走 ACP 推送。
- **进程管理**：根据配置里的 Agent 定义与 lead 指定的模板维护实例池（复用空闲实例或拉起新实例）并监管退出，向注册表汇报在线状态，输出可供 ACP 客户端使用的标准输入输出连接。
- **任务账本**：根据调度器写入的任务、消息与事件变更落 SQLite，输出重启后供调度器恢复的历史。它只存「现在是什么状态」，发生过什么由审计日志承担。
- **审计日志**：根据协议层、工具面、调度、进程管理与事件入口的每一次信息传递，按序追加 JSON Lines 并算哈希链，负责脱敏、按日轮转与保留期清理，输出可离线检索的事件流。它不参与业务判定，只记不改。
- **事件入口**：根据外部系统经本机 Unix socket 或 `alpaca_agent_hub event` 命令行投来的事件（webhook、CI 回调、定时器、文件变化），校验来源、归一化成统一格式，写入任务账本并唤醒挂起的订阅者，输出标准事件。
- **看板导出**：根据注册表快照、账本事件、进程状态与审计摘要，原子写出 state.json、state.js 与 events.jsonl 到状态目录，供浏览器页与桌面窗口读取，不监听端口、不修改状态。
- **worker**：根据下发的任务在自己的工作目录执行工具链，用 `peer.*` 与其他 worker 交换信息，流式汇报进度并用 `task.complete` 交结果。

一个框只做一件事，所以不是一句话能说清的都被拆开了：hub 里的 MCP 工具面、调度器、注册表、ACP 客户端、进程管理、任务账本各占一个框，而不是笼统画一个「hub」。

装配与 CLI 不属于运行部件：`build` / `start` / `stop` / `main` 的接线契约、配置映射、MCP stdio 桥与线程网关见 [top_design.md](top_design.md) 6.10 与 [design/assembly.md](design/assembly.md)，不单列组件框。

## 一次派活：谁在哪一步做什么

派给谁由 lead 决定：lead 先用 `agent.list` 看清谁在线、谁空闲、各自能做什么，再在 `task.assign` 里点名。hub 的调度器不参与比较与打分，只做「在册、空闲、能力覆盖、一个 worker 一个任务」四项校验后下发；点名的对象不可用就退回队列并按退避重试，重试耗尽或不可重试才把原因告诉 lead，不自行换人。

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant L as lead
    participant M as MCP 工具面
    participant R as 注册表
    participant S as 任务调度器
    participant K as 任务账本
    participant A as ACP 客户端
    participant P as 进程管理
    participant W as worker

    U->>L: 需求与验收标准
    L->>L: 拆解子任务，定每单的验收与截止
    L->>M: MCP agent.list(capability)
    M->>R: 取在册 Agent 的能力、忙闲与模板
    R-->>M: 快照
    M-->>L: 快照
    L->>L: 决定派给谁（在册 worker 或某个模板）
    L->>M: MCP task.assign(goal, acceptance, deadline, worker)
    M->>K: 校验参数，建任务入队（queued）并落库
    M-->>L: 任务号 + queued，立即返回
    L->>U: 已受理，可继续派下一个
    S->>K: 取 queued 任务（带 lead 点名的 worker）
    S->>R: 该 worker 是否在册、空闲、能力覆盖
    alt 在册且可用
        R-->>S: 可用
        S->>R: 标记占用
    else lead 点名的是模板（有空闲实例则复用，否则新建）
        S->>P: 按该模板拉起新 worker
        P->>P: 启动子进程（工作目录、环境变量、凭据）
        P->>R: 注册身份与能力，置 idle
        P-->>S: AgentChannel（stdio 与工作目录）
        S->>A: ensure_session(agent, channel)
        A->>W: initialize（协商协议版本与能力）
        W-->>A: 支持的方法与能力
        A->>W: session/new（mcpServers 指向 hub 工具面）
        W-->>A: session_id
        S->>R: 标记占用
    else 点名对象不可用（忙 / 离线 / 能力不符）
        R-->>S: 原因
        S->>K: 任务回 queued 并附原因
        Note over S,L: 可重试的忙/离线先自动退避重排；能力不符或重试耗尽才通知 lead
    end
    S->>A: 派活（任务号、目标、验收标准）
    A->>W: session/prompt
    W-->>A: session/update（进度）
    A->>K: 写进度事件
    K-->>S: 在飞任务更新
    Note over L,K: 进度只落账本、由 lead 用 task.progress 拉取；结果与待决策才由 ACP 投递
    W->>M: MCP task.complete(task_id, summary, refs)
    M->>K: 置 done、写结果与审计
    M-->>W: 幂等确认
    S->>K: result(task_id) 读结果
    K-->>S: TaskResult
    S->>A: notify_lead(LeadNotice: task_done)
    alt lead 会话空闲
        A->>L: session/prompt（同一会话开新 turn 投递结果）
        L-->>A: 本轮结束
    else lead 正在跑 turn 或没有会话
        A->>K: append_message（写 lead 收件箱）
        Note over K,L: 不双发；lead 下次调工具时随返回附带未读
    end
    S->>M: wake_task(task_id, TaskView)
    S->>R: 释放占用
    L-->>U: 验收与汇总答复
```

P0 的 lead 是外部 Agent、hub 没有它的会话，图中 `alt lead 会话空闲` 的推送分支不执行，一律走 `else` 落收件箱；P1 由 hub 托管 lead 时才启用推送分支。`wake_task` 与释放占用不受影响。

四点说明：

- **选人归 lead**：候选比较、任务与人的匹配、拆分粒度都在 lead 的推理里完成；hub 只维护可被查询的事实（谁在、谁忙、会什么），并守住「一个 worker 一个任务」这条硬约束。这样同一条任务每次派给谁可以被复盘（lead 的决策在对话里），hub 侧也不需要模型。
- **复用与新建**：lead 点名在册 worker 就直接 `session/prompt`；点名模板时，调度器先找该模板的空闲实例，找到就复用，没有才走「进程管理拉起 → initialize → session/new」的完整握手。每个实例的 `agent_id` 形如 `模板名#n`，模板名本身不是实例名；同一模板可以有多个实例；实例都忙且全局进程数未满时再拉起，全局满时任务留在队列，等实例释放再派；实例总数受全局进程上限约束。新建贵在握手与冷启动，所以 lead 在 `agent.list` 里能直接看到谁空闲。
- **注册与占用分工**：进程管理只负责把进程拉起来、向注册表登记在线与能力，占用由调度器写；两者都完成，这个 worker 才进入可派活状态。
- **结果怎么回 lead**：`task.complete` 落账后由调度器读结果、经 ACP 客户端投递；P0 的 lead 是外部 Agent，通知统一写账本收件箱，lead 下次调工具时随 `unread` 取到；lead 也可以不等通知，在同一个 turn 里用 `task.wait` 长轮询等任务到终态（最多 60 秒），或事后用 `task.progress` 拉进度。P1 若由 hub 托管 lead，才启用 ACP 推送并按忙闲二选一。

各部件在这一单里的动作：

| 部件 | 这一步做什么 | 输出 |
| --- | --- | --- |
| 用户 | 提需求、给验收标准、最后验收 | 需求与验收结论 |
| lead | 拆解任务、定验收、查能力与忙闲、点名派发、汇总 | `agent.list` 与 `task.assign` 调用、最终答复 |
| MCP 工具面 | 校验身份与参数，转成账本与注册表的动作 | 任务号、快照、回执、`task.wait` 的等待结果 |
| 任务调度器 | 取队列、校验 lead 点名的 worker、下发、超时 `cancel` 并回报；终态后读结果、`notify_lead` 投递、`wake_task` 唤醒等待者 | 派活与启停指令、`LeadNotice` |
| 注册表 | 回答能力与忙闲，登记与释放占用 | 候选快照、占用状态 |
| 进程管理 | lead 点名模板时复用空闲实例或启动子进程、登记在线、交回连接 | stdio 连接 |
| ACP 客户端 | 新 worker 走 initialize 与 session/new，之后发 prompt、收 update；P0 把结果与待决策写 lead 收件箱，P1 托管 lead 时才按忙闲推送 | 轮次、进度事件、`LeadDelivery` |
| 任务账本 | 落任务、结果与事件，供重启恢复 | 可重放的历史 |
| worker | 执行任务、报进度、交结果 | `task.complete` |

关键判定：**任务是否完成以 `task.complete` 为准，不以轮次结束为准**。轮次结束只说明 worker 停下来等指令，任务仍是 `running`；超时由调度器 `cancel` 并回报 lead，改派与否由 lead 决定。

## worker 之间的通信

worker 之间不直连：消息一律经 hub 的 MCP 工具面中转、落任务账本，再按收件箱规则送到对方手里。

```mermaid
sequenceDiagram
    autonumber
    participant A as worker A
    participant M as MCP 工具面
    participant R as 注册表
    participant K as 任务账本
    participant B as worker B

    A->>M: MCP peer.send(task_id, to=B, kind=request, body)
    M->>R: 查 B 是否在线、是否在同一任务
    alt B 可达
        R-->>M: 在线，收件箱可投
        M->>K: 落消息（发送方、接收方、任务号、时间）并写审计
        M-->>A: 投递回执：已入 B 收件箱
    else B 已退出或不在同一任务
        R-->>M: 不可达
        M-->>A: undeliverable（附原因），建议转 lead 改派
    end
    B->>M: 任意工具调用，或 peer.inbox(task_id)
    M->>K: 取 B 的未读
    K-->>M: 1 条 request + 剩余未读计数
    M-->>B: 结果里附带未读（挂到下一次工具调用，不打断轮次）
    B->>M: MCP peer.reply(message_id, text)
    M->>K: 标记原消息已答复，落回执
    M-->>B: 回执
    Note over K,A: 回执进 A 的收件箱，A 下次调工具或 peer.inbox 时取到
```

规则：

- **只经 hub 中转**：worker 没有监听端口，不能直连彼此；每条消息记录发送方、接收方、所属任务与时间。
- **点对点、有向**：`peer.send` 一次一个接收方；没有广播，也不做群聊（推迟项）。
- **不打断正在跑的 worker**：hub 不往运行中的轮次里插话，消息只落收件箱；worker 调 `peer.inbox` 或任意工具时，返回里带未读，提示它去拉。
- **生命周期跟随任务**：消息绑定 `task_id`；目标 worker 已退出，或超过阈值仍未读，hub 给发送方回 `undeliverable`，由发送方转交 lead 改派或换人。
- **必要时升级**：跨任务、需要新增人手的沟通不靠 peer 消息，走 `task.assign` 交给调度器，避免 worker 之间私下拉出旁路流程。

## 订阅与直通

这里的「事件」来自 hub 之外：Gitea 的 webhook、CI 的构建结果、定时器、被监视文件的变化、别的系统推来的消息。worker 要「外部世界有动静就立刻知道」，协议上没有推送原语，所以链路是：外部事件源 → 事件入口 → 任务账本 → worker 长轮询取走。

```mermaid
sequenceDiagram
    autonumber
    participant B as worker（订阅方）
    participant M as MCP 工具面
    participant K as 任务账本
    participant E as 事件入口
    participant X as 外部事件源

    B->>M: MCP event.inbox(types, task_id, timeout_s=30)
    M->>M: 登记挂起与过滤条件（内存表，不进库）
    X->>E: webhook / CI 回调 / 定时器 / 文件变化
    E->>E: 校验来源与载荷，归一化成事件（类型、来源、任务号、载荷）
    E->>K: 落事件并写审计
    alt 有匹配的挂起订阅
        E->>M: 唤醒（新事件号）
        M->>K: 按过滤条件取事件
        M-->>B: 立即应答：匹配事件 + 剩余未读
    else 无匹配，或到超时
        M-->>B: 空列表 + 未读计数
    end
    B->>M: 下一轮 event.inbox（带 since_seq 续取）
    Note over K: 事件在账本里，订阅断了也能按游标补取
```

外部事件怎么进来：

- **本机 Unix socket**：hub 启动时在 `state/run/events.sock` 开一个 Unix 域套接字（不是 TCP 端口，不占端口号），文件 `0600`、目录 `0700`、只接受同 uid，外部脚本直接写 JSON 行（单行 ≤ 64 KiB）；有它才能在无人值守时被动接收。
- **命令行投递**：`alpaca_agent_hub event --type ci_status --task 12 --payload - < payload.json`，把标准输入的一行 JSON 交给运行中的 hub；适合 hooks 与手工补发。
- **定时器与文件监视**：定时触发、文件变化这两类由事件入口自己产生，不需要外部配合，但走同一条入库与唤醒路径。

为什么 worker 不能直接收：

- **ACP 只有轮次内的客户端到 Agent 通道**。hub 想在 worker 跑着的时候送东西，只能靠它下一次调工具时的返回值；或者用 `session/prompt` 开新轮次，那等于打断。
- **MCP 没有服务端主动推送的原语**。`notifications/*` 只伴随单个请求的生命周期，不能凭空推给客户端；真要做推送就得自定义协议或加 SSE，等于自己发明一套。
- 所以「直通」的等价实现是：worker 把一次工具调用挂在 hub 上，hub 一有匹配事件立刻应答——延迟与推送相同，协议不变，也不需要 worker 监听端口。

规则：

- **挂起有上限**：`timeout_s` 默认 30 秒、上限 60 秒；超时返回空列表，worker 必须重新发起，不靠长连接续命。
- **过滤在 hub 侧做**：`types`、`task_id`、`source` 三个过滤字段，避免订阅方收到无关事件。
- **游标续取**：每轮返回 `since_seq`，worker 用上次的最大序号继续，断线重连不漏事件。
- **不能拿来忙等**：长轮询是等事件，不是等时间；同一 worker 连续空轮询超过阈值，hub 记一条事件并在返回里提示「暂无新事件，建议先做本地工作」。
- **hub 重启即断**：挂起表在内存，随进程消失；事件在账本里，worker 重连后按 `since_seq` 补齐。
- **与 peer 消息分开**：worker 之间的点对点消息走 `peer.*`（见上一节）；外部事件走 `event.*`。两套都经 MCP 工具面，但来源、过滤字段与生命周期不同，不混在一起。

## 权限与人工确认

worker 在跑工具时可能被拦（`session/request_permission`），也可能要问人（elicitation，Agent 向客户端索取信息）。hub 是 ACP 客户端，必须应答；但它不是人，所以按四档处理，档位可配置。

```mermaid
sequenceDiagram
    autonumber
    participant W as worker
    participant A as ACP 客户端
    participant K as 任务账本
    participant AUD as 审计日志
    participant L as lead
    participant U as 用户
    participant S as 任务调度器

    W->>A: ACP session/request_permission(工具、命令、路径、选项)
    A->>A: 规则判定：放行清单 / 硬性拒绝清单 / 是否属 lead 自治类别
    alt 命中放行清单
        A->>AUD: 审计 decision_source=rule
        A-->>W: allow_once
    else 命中硬性拒绝清单
        A->>AUD: 审计（拒绝原因）
        A-->>W: reject_once
    else 需要升级
        A->>L: 待决策摘要（任务号、工具、路径、选项）
        L->>L: 按任务目标与验收标准判断
        alt lead 能定（落在 lead_autonomy 类别）
            L-->>A: ask.answer(decision, 理由一句)
            A->>AUD: 审计 decision_source=lead
            A-->>W: allow_once 或 reject_once
        else 超出自治，转用户
            L->>U: 转述：工具、命令、路径、建议与理由
            U-->>L: 允许一次 / 拒绝 / 记住此路径
            L-->>A: ask.answer(decision)
            A->>AUD: 审计 decision_source=user
            A-->>W: allow_once 或 reject_once
        end
    end
    opt 超时无人应答
        A-->>W: reject_once + session/cancel
        A->>S: on_permission_timeout(question_id)
        S->>K: 任务置 blocked
        S->>A: notify_lead(awaiting_decision)
    end
```

四档规则：

- **① 自动放行**：工具名加路径前缀命中配置文件里的放行清单（例如读仓库内文件、跑测试命令），直接 `allow_once`，不打扰任何人。
- **② 硬性拒绝**：命中固定的危险清单（仓库外路径写入、`sudo`、凭证文件、删除类命令、`git push --force`），直接 `reject_once`。这张清单写死在 `acp/permissions.py`，配置文件只能加严、不能放宽。
- **③ lead 自治**：配置为 `escalation = "lead_first"` 时，非硬性拒绝、又落在 `lead_autonomy` 类别里的请求先给 lead。lead 拿着任务目标与验收标准自己判断，能判就直接 `ask.answer`，不必叫醒用户；判不了或超出自治类别，转第四档。
- **④ 用户拍板**：其余情况由 lead 转述给用户。lead 转述时必须带上自己的建议（建议允许还是拒绝、理由一句），用户只做确认或推翻。

askuser 与权限走同一条通道：worker 用 elicitation 要信息时，同样先按上面的档位走。`lead_first` 下信息类问题 lead 能自己答就直接答（比如「测试用哪个 Python 版本」查配置即可）；涉及目标、验收标准、取舍偏好的，转用户。区别只在答案形态——权限是枚举选项，elicitation 是文本或表单；hub 只搬运，不解释、不改写。

配置项（`configs/agents.toml`）：

```toml
[permissions]
escalation = "lead_first"                              # lead_first | user_direct | deny
lead_autonomy = ["read_paths", "workspace_write", "run_tests"]  # 允许 lead 自行放行的类别
notice_autonomy = ["read_paths"]                       # 通知轮次（无 task_id）允许自动放行的类别
timeout_s = 180                                        # 从升级起算，含 lead 思考时间
```

- `user_direct`：跳过第三档，一步到用户，适合多人共用、lead 不可信的场合。
- `deny`：不升级，判不了直接拒绝，适合无人值守跑批。
- 自治类别取值：`read_paths`（读仓库内路径）、`workspace_write`（任务工作目录内写）、`run_tests`（跑仓库内的测试命令）、`network`、`git_write`（含 push）、`process_spawn`（起新进程）。默认只开前三类。
- **通知轮次**：lead 收到结果/待决策通知时开的轮次没有 `task_id`，不能用 `lead_autonomy` 升级给 lead（lead 就是请求方），改用 `notice_autonomy` 判档：硬性拒绝优先；类别在名单内且 `escalation = "lead_first"` 时直接 `allow_once`；其余 `reject_once`。默认只开 `read_paths`。

规则：

- **用户只和 lead 对话**，worker 永远不直接触达用户。P0 的 lead 外部、没有 ACP 会话，待决策与结果都写 lead 收件箱，lead 下次调工具时顺带取；P1 托管 lead 且会话空闲时才 ACP 推送。
- **结果与待决策走同一条投递通道**：任务终态与待决策都由 ACP 客户端投给 lead——P0 一律写收件箱；P1 托管 lead 且会话空闲时同一会话开新 turn 推送。同一条通知只走一条路，推送与收件箱互斥，不双发。lead 也可以不靠推送，用 `task.wait` 在同一个 turn 内长轮询等终态；`task.wait` 是拉取，不占投递通道。
- **lead 判断要留痕**：自治决策必须在 `ask.answer` 里带一句理由，审计记 `decision_source = lead`，事后能逐条回看。lead 拿不准时一律转用户，不允许「猜一个放行」。
- **只传结构化摘要**：worker 的自由文本不进用户视野，lead 必须重述成「工具、命令、路径、为什么」；防止 worker 借提示注入让用户替它执行操作。
- **超时按拒绝**：从升级起算，默认 180 秒无人应答就拒绝并 `session/cancel`，任务置 `blocked` 而不是 `failed`，因为缺的是人的决定，不是执行失败；lead 补完信息可以让它重新排队。
- **记住只在会话内**：用户选「记住」只进当前会话的内存白名单，hub 重启即失效；长期放行只能改配置文件，改完重启对应 Agent。
- **必留审计**：每次决策都写事件，带任务号、工具、命令前缀、`decision_source`（规则 / lead / 用户 / 超时）。

## 审计日志

原则：**hub 内部发生的每一次信息传递都要留痕**，事后只看日志就能回答「谁在什么时候把什么告诉了谁、结果如何」，不依赖内存，也不依赖重跑。

记录范围：

| 层面 | 传递 | 记录内容 |
| --- | --- | --- |
| ACP 下行 | `initialize`、`session/new`、`session/prompt`、`session/cancel`、`session/update`、`session/request_permission`、elicitation | 方法名、会话号、任务号、方向、参数摘要、应答与耗时；prompt 正文默认只存哈希与长度；进度每轮汇总一条，不逐条记增量 |
| MCP 上行 | `tools/list`、`tools/call`（`task.*`、`peer.*`、`ask.*`、`event.*`、`agent.list`） | 调用方身份、工具名、脱敏后的参数、返回状态、耗时；任务类回执带任务快照 |
| 调度内部 | 建任务、入队、占用、下发、超时 `cancel`、重排、完成 | 任务号、worker、迁移前后状态、触发原因 |
| 进程管理 | 拉起、退出、重启 | 模板名、工作目录、环境变量的键名（不记值）、退出码 |
| 事件入口 | 外部事件接收、归一化、落库、唤醒订阅 | 来源、类型、任务号、载荷哈希 |
| 人工决策 | 权限与 elicitation 的四档处理 | `question_id`、档位、`decision_source`（规则 / lead / 用户 / 超时）、理由、剩余秒数 |

一行长这样（JSON Lines，追加写）：

```json
{"ts":"2026-12-12T10:21:33.512Z","seq":10427,"schema_version":1,"layer":"mcp","kind":"tools/call","actor":"worker-A","target":"hub","task_id":12,"trace_id":"t-9f3c","direction":"in","method":"task.complete","args_hash":"sha256:ab12…","args":{"summary":"…","refs":["src/x.py"]},"result":"ok","duration_ms":3,"prev_hash":"…","hash":"…"}
```

| 字段 | 含义 |
| --- | --- |
| `ts` | UTC 毫秒时间戳 |
| `seq` | 单调递增序号，跨卷连续，用来发现缺口 |
| `schema_version` | 日志格式版本，字段变更时升级 |
| `layer` | `acp` / `mcp` / `sched` / `proc` / `event` / `decision` / `hub` |
| `kind` | 层内事件名，与上表「传递」列对应 |
| `actor` / `target` | 发起方与接收方：`lead`、`worker-A`、`hub`、外部系统名 |
| `task_id` / `trace_id` | 任务号；`trace_id` 串起同一次轮次内的多条记录 |
| `direction` | `in` / `out` / `internal` |
| `method` | 协议方法名或工具名 |
| `args_hash` / `args` | 参数哈希与脱敏后的参数；正文类字段默认只留哈希 |
| `result` | `ok` / `error:<code>` / `denied` / `timeout` |
| `duration_ms` | 从收到到应答的耗时 |
| `prev_hash` / `hash` | 与上一行的链式哈希，用来看出删改 |

脱敏与边界：

- 密钥、令牌、cookie、`Authorization` 头、密码类字段一律替换成 `<redacted>`，**键名保留**，这样能看出「用了凭据」但看不出是什么。
- prompt 与工具参数正文默认只记 `sha256` 与字节数；配置 `audit.payload = "full"` 才存全文，文件权限 0600。
- 路径、命令、`diff` 摘要保留，审计要靠它们定位问题；命令里内联的密钥（`TOKEN=…` 这类）按正则再打一遍码。
- 不记模型原始输出全文，只记哈希、长度与最终 `result`——要看内容去任务结果里看，那里有验收与 `refs`。

完整性：

- 每行 `hash = sha256(prev_hash + 规范化后的该行)`，卷首记录上一卷末哈希；删一行或改一个字节，下一条就对不上。
- 目录 0700、文件 0600；**不提供删除接口**，保留期到期时由清理任务删除并写一条 `tombstone`（留文件名与末哈希）。
- 与任务账本互补：账本是当前状态，审计是发生过什么。账本损坏从 SQLite 在线备份恢复，审计只做追溯、不做状态重建；审计丢失则状态还在、但「为什么变成这样」没了。

写入路径：

- 生产者只把事件投进内存队列（容量 8192），后台线程批量追加并 `fsync`，落盘成功才算记录完成。
- 队列满时**阻塞生产者**并在看板标「审计背压」，既不许丢事件，也不许静默降级。
- 写盘失败：hub 继续服务但看板标红、日志告警；失败期间的事件先落 `state/audit/spool/` 兜底文件，连它都写不进才逐行写 stderr，恢复后按 `seq` 补写。

查询与保留：

- `alpaca_agent_hub audit --since 2026-12-12 --task 12 --layer acp --actor worker-A` 输出匹配行，默认 JSONL，`--format text` 给人读。
- 只读；**不开放 MCP 工具查询**，避免把全量日志暴露给 Agent 自己。
- 按日一卷 `state/audit/audit-YYYYMMDD.jsonl`，单卷超过 64 MiB 提前轮转；默认保留 30 天，配置 `audit.retention_days`。
- 卷顺序按首行 `seq` 排，不按文件名；时钟回拨或同日续卷 `-02` 时仍能按链顺序读。

## 看板（浏览器与桌面）

约束来自运行环境：可能跑在公共跳板机上，不能假设能占端口。所以看板不监听任何端口——hub 只把状态写成文件，两个查看器各自读文件。

看板的数据流很短，不画时序图：

- **看板导出**：根据注册表快照与任务账本事件，原子写出 `state.json`、`state.js`、`events.jsonl` 到状态目录；默认每 2 秒一次，状态变更时立即补写。
- **浏览器页**：用 `<script src="state.js?_=时间戳">` 加载快照，每次换地址绕过缓存；`file://` 下 `fetch` 会被同源策略拦住，脚本可以跨目录加载。
- **桌面窗口**：读 `state.json`，每 1 秒重读；没有图形环境时退回 `--text`，在终端打印一屏快照。
- 三者都不监听端口、不修改状态：看板只读，写操作（暂停、重派、重启）推迟到读视图稳定之后。

导出的文件：

| 文件 | 内容 |
| --- | --- |
| `state.json` | 全量快照：agents、tasks、processes、统计、生成时间 |
| `state.js` | `window.__HUB_STATE__`（快照）+ `window.__HUB_EVENTS__`（事件尾部 200 条），供 `file://` 页面直接加载 |
| `events.jsonl` | 追加写的事件流，一行一个事件；页面只读尾部若干条 |
| `index.html` | 静态页，随仓库分发；导出在状态目录缺失时首次复制，已存在不覆盖 |

两种渲染，同一份数据：

- **浏览器页**：直接双击 `index.html`，每 2 秒换一次 `state.js` 的地址刷新。要给别人看，用跳板机自带的文件共享或你现有的隧道，不由 hub 提供端口。
- **桌面窗口**：`alpaca_agent_hub dashboard --desktop`，用标准库 Tkinter（Python 自带的窗口库）每 1 秒重读 `state.json`；没有图形环境时退回 `--text`，在终端打印一屏快照，适合 SSH 进跳板机直接看。

四块内容与数据来源：

| 区域 | 内容 | 数据来源 |
| --- | --- | --- |
| Agent 卡片 | 名称、能力标签、在线或忙闲、当前任务、进程号与已运行时长、最近事件 | 注册表 |
| 任务看板 | 按 `queued` / `running` / `blocked` / `done` / `failed` / `cancelled` 分列，卡片显示目标、截止时间、占用者、重试次数 | 任务账本 |
| 进程表 | 进程号、命令行、工作目录、启动时间、退出码、重启次数、stdio 是否在握 | 进程管理 `status` |
| 时间线 | 最近 200 条事件（派活、进度、交结果、重启、失败），可按任务号过滤 | 任务账本与 events.jsonl |

约束：

- **不开 TCP 端口**：hub 与看板都不监听 TCP，SSH 会话里也能看；本机的 Unix 域套接字（MCP 桥、事件入口）是文件，不占端口号，权限 0600。
- **原子写**：先写临时文件再 `rename`，读者不会读到半截 JSON；导出间隔默认 2 秒，状态变更时立即再写一次。
- **默认不落仓库**：状态目录默认在工作目录下的 `state/dashboard/`，已被 `.gitignore` 忽略，目录 `0700`、文件 `0600`；里面含命令行与工作目录，不入库。
- **只读**：看板不发指令；暂停、重派、重启这类写操作推迟到读视图稳定之后。浏览器页与桌面窗口是只读消费方，其内部布局与控件不在组件设计范围，按看板导出的文件契约实现。

## lead 接入与 MCP 传输

P0 的 lead 是 hub 之外的 Agent：用户在自己的编辑器或 DSH 里运行它，它通过 hub 的命令行桥接入，不由 hub 拉起，也没有 ACP 会话。hub 的 MCP 工具面在本机 Unix 域套接字 `state/run/mcp.sock` 上监听（目录 0700、socket 0600），不开 TCP 端口；`alpaca_agent_hub mcp --stdio` 把 stdin/stdout 上的 MCP JSON-RPC 逐行转给这个 socket。

- **worker**：hub 拉起 worker 后，ACP 的 `session/new` 用 `mcpServers` 拉起同一个 shim，env 带 socket 路径、实例名与 `role = "worker"`；shim 先发 `hub/hello`，hub 在注册表里核对实例名与角色。
- **lead**：用户的 MCP 配置同样指向 `alpaca_agent_hub mcp --stdio`，env 的 `agent_id` 是配置里唯一的 lead 名、`role` 是 `lead`；hub 按配置校验，不接受未配置的 lead。lead 不进注册表，也不出现在 `agent.list` 的候选里。
- **身份边界**：本机同 uid + socket 文件 0600 是 P0 的信任边界，请求参数里的 `agent_id` / `role` 一律忽略；P1 的 Streamable HTTP 才用令牌。
- **结果投递**：P0 没有 lead 会话，`notify_lead` 只写账本收件箱；lead 靠每次工具返回的 `unread`、`task.wait` 或 `task.progress` 取结果。P1 若由 hub 托管 lead（`spawn = true` 且新增用户入口），才启用 ACP 推送。

## MCP 工具面

协议层只用 MCP 标准方法，不自定义：`initialize`（握手与能力协商）、`tools/list`（列工具）、`tools/call`（调用）、`notifications/cancelled`（取消调用）。

任务工具：

| 工具 | 调用方 | 参数 | 返回与副作用 |
| --- | --- | --- | --- |
| `agent.list` | lead / worker | `capability`（可选） | 在册 Agent 的能力、忙闲、当前任务号与可拉起模板，供 lead 选人 |
| `task.assign` | lead | `goal`、`acceptance`、`deadline`、`worker`（必填，在册实例名或模板名）、`capabilities`（可选） | 建任务入队，立即返回任务号与 `queued`；派发时目标不可用则回队列并按退避重试，重试耗尽或不可重试才通知 lead，不自行换人、不在工具面同步报错 |
| `task.status` | lead / worker | `task_id` | 任务状态机当前值、最近状态变化、占用者 |
| `task.list` | lead | `state`、`worker`、`limit`、`cursor` | 任务清单，用于盘点在飞与积压 |
| `task.complete` | worker | `task_id`、`summary`、`refs`、`usage`（可选） | 任务置 `done`，结果由调度器投给 lead，释放 worker；重复调用幂等 |
| `task.cancel` | lead | `task_id`、`reason` | 取消或改派前置动作，释放 worker |
| `task.progress` | lead | `task_id`、`since_seq`（可选）、`limit` | 进度事件增量：文本、工具调用、状态变化 |
| `task.wait` | lead | `task_id`、`timeout_s`（1..60，默认 30） | 同一 turn 内等任务到终态：已终态立即返回，未终态挂起到被调度器 `wake_task` 唤醒或到点；返回快照与结果（`done` 时），到点置 `timed_out`；只读，不改任务状态、不写业务审计 |

同侪通信工具：

| 工具 | 调用方 | 参数 | 返回与副作用 |
| --- | --- | --- | --- |
| `peer.send` | lead / worker | `to`、`kind`（`inform` / `request`）、`text`、`task_id`、`refs`（可选） | 投递到目标收件箱并写审计；目标不可达返回 `undeliverable`；回复走 `peer.reply` |
| `peer.inbox` | worker | `timeout_s`、`task_id`（可选）、`since_seq`（可选） | 长轮询取未读消息与剩余未读数；超时返回空列表，不阻塞轮次 |
| `peer.reply` | worker | `message_id`、`text` | 回复一条 `request` 消息，回执进入原发送方收件箱 |

外部事件工具：

| 工具 | 调用方 | 参数 | 返回与副作用 |
| --- | --- | --- | --- |
| `event.inbox` | lead / worker | `types`（可选）、`task_id`（可选）、`source`（可选）、`since_seq`（可选）、`timeout_s` | 长轮询取外部事件；有匹配立即返回，超时返回空列表与剩余未读数 |
| `event.list` | lead / worker | `types`、`task_id`、`source`、`since_seq`、`limit` | 按游标补取历史事件，用于重连或补漏 |

人工决策工具：

| 工具 | 调用方 | 参数 | 返回与副作用 |
| --- | --- | --- | --- |
| `ask.pending` | lead | `task_id`（可选） | 待决策清单：类型（权限 / elicitation）、任务号、工具、命令、路径、选项、剩余秒数 |
| `ask.answer` | lead | `question_id`、`decision`（`allow_once` / `reject` / `allow_always`）、`text` | 回填给 worker 的 ACP 应答；`text` 在 elicitation 时是答案、在 lead 自治时是一句理由；`allow_always` 只进本会话白名单；重复回答幂等 |

工具面默认 stdio：每个 Agent 的 `alpaca_agent_hub mcp --stdio` shim 连本机 Unix socket `state/run/mcp.sock`；显式启用 HTTP 是 P1，只绑 `127.0.0.1`。所有工具返回都带 `unread_peer` / `unread_event` 两个未读计数；任务类工具再带任务快照，worker 不需要额外查询接口。

## ACP 调用面

| 方向 | 方法 | 用途 |
| --- | --- | --- |
| hub 发起 | `initialize` | 握手，拿对端能力声明 |
| hub 发起 | `session/new` | 建会话，注入 `mcpServers`（hub 的工具面地址）与工作目录；系统提示优先用 `_meta.system_prompt`，对端不支持时放首轮 prompt 前缀 |
| hub 发起 | `session/prompt` | 派活，开一个轮次 |
| hub 发起 | `session/cancel` | 中断当前轮次（超时、改派、lead 撤回） |
| hub 发起 | `session/close` | 回收会话；进程由调度器随后调进程管理 `stop`，不由 ACP 杀 |
| hub 接收 | `session/update` | 流式进度：文本增量、工具调用、计划 |
| hub 接收 | `session/request_permission` | 权限协商：先查放行与拒绝规则，判不了的升级给 lead，默认拒绝 |
| hub 接收 | `elicitation` | Agent 向客户端要信息（askuser），同样升级给 lead，答案回填 |
| 可选 | `session/load`、`session/resume` | 仅当握手声明支持时使用，否则退化为「新轮次 + 任务摘要上下文」 |

注意 `session/new` 这一行：每个由 hub 拉起的 Agent（worker；P1 的托管 lead）都通过 `mcpServers` 挂到同一个 stdio shim，再由 shim 连 hub 的 MCP 工具面；外部 lead 用自己的 MCP 配置挂同一个 shim。挂载点只有一个，身份由 `hub/hello` 的 `agent_id` + `role` 决定。

## 状态、持久化与失败模式

- 内存：注册表（身份、能力、忙闲）、每个 worker 的当前任务与轮次句柄、各 Agent 的收件箱索引。
- 持久：SQLite 存任务、消息、事件、结果；重启以库为准，内存重建。
- 审计：`state/audit/` 下按日 JSON Lines，带哈希链，与 SQLite 账本分开落盘；写盘失败时看板标红，不静默。
- 凭据缺失启动即报错，不静默降级；进程异常退出把任务置 `failed`，改派由 lead 按策略决定（hub 不自动重跑）；hub 崩溃时子进程随 stdio 关闭退出，启动时再按 pid 文件做五重校验的孤儿清理兜底；重启后从库里恢复未完成任务与待投递消息；peer 消息投递不到不静默丢弃，回执发送方；权限请求默认拒绝，待决策超时或无人应答也按拒绝并 cancel，任务置 blocked；Agent 输出只当数据，绝不进系统指令。

## 推迟项

看板上的写操作（暂停、重派、重启）暂缓：先只有读视图，确认信息够用再加控制。

看板的审计检索页暂缓：先用 `alpaca_agent_hub audit` 命令行查，等查询模式稳定再决定要不要可视化。

AI 聊天室相关的需求暂缓：房间与群聊、广播、@ 待办与超时提醒、历史消息拼装上下文。等点对点通信与任务编排稳定后再单独设计——现在的 `peer.*` 只保证「两个 worker 能就一个任务互相问一句」，不保证「多个 Agent 在一个房间里对话」。

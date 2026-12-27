# design spec：ACP 客户端

> 组件级设计：把 [top_design.md](../top_design.md) 6.5 的 ACP 客户端接口细化到「连接 runtime 宿主的多会话 ACP（Agent Client Protocol，智能体客户端协议）入口、读取只读 worker profile 目录、按 profile 请求 worker session、向 worker session 派活、向宿主提供的已有 lead session 注入状态变化、处理权限与 elicitation」的协议与行为边界。
> 上游依据：部件职责与调用面见 [structure.md](../structure.md)「runtime 宿主接入（ACP）」「ACP 调用面」「权限与人工确认」；类型与接口见 [top_design.md](../top_design.md) 3–6；`ask.*` 的参数与错误契约见 [mcp.md](../mcp.md) 10–11；持久化表见 [datatype.md](../datatype.md)；非本期范围见 [proposal.md](../proposal.md)。
> 本文只写协议契约与行为边界，不含 Python 实现；内部结构只在本模块内有效，不跨进程。

## 1. 职责与边界

ACP 客户端（下称「客户端」）是 hub 与外部 runtime 宿主之间的 ACP 协议端点。它连接 runtime 宿主的**多会话 ACP 入口**：同一 runtime 中的 lead session 与 worker session 都经这个入口收发协议帧。客户端把调度核心的派活、取消与关闭翻译成对 worker session 的 ACP 请求，把 worker 的流式更新、权限请求、elicitation（Agent 向客户端索取信息的请求）与轮次结果翻译回 hub；同时把调度核心组装的 `LeadNotice` 注入宿主提供的**已有 lead session**，触发 lead 下一轮。

负责：

- **连接与握手**：在装配层注入的宿主入口上建立连接并做一次 `initialize` 握手，协商协议版本与能力，把宿主声明的能力归一化成 `HostCapabilities`，记录降级项。
- **读取 worker profile**：通过宿主提供的只读目录适配器读取 `WorkerProfile` 列表，供 `agent.list` 与调度核心校验；只读取、只传递，不写 profile，也不解释其工具/权限语义。
- **创建 worker session**：按 profile 名向 runtime 宿主发 `session/new`，注入指向 hub 的 MCP（Model Context Protocol，模型上下文协议）shim 配置与 hub 分配的 `agent_id`，返回 `SessionHandle`；不创建 lead session。
- **派活与轮次收尾**：`prompt` 只对 worker session 提交轮次并返回 `PromptTicket`；round 的最终响应到达后映射 `stopReason`、组装 `RoundOutcome` 并回调调度核心 `on_round_finished`。
- **取消与关闭**：`cancel` 只取消 worker session 当前轮次；`close` 只关闭 worker session。两者都不停止 runtime 进程，也不关闭 lead session。
- **权限与 elicitation**：接收宿主转来的 `session/request_permission` 与 elicitation，清洗 worker 文本，按规则放行、硬性拒绝、lead 自治、用户拍板四档处理；需要人工决策时登记待决策，经 `pending` / `resolve` 与 `ask.pending` / `ask.answer` 对接；超时按拒绝并 `session/cancel`，再回调调度核心 `on_permission_timeout`。
- **lead 注入**：`notify_lead(notice, meta)` 只对宿主提供的已有 lead session 发 `session/prompt`，返回 `delivered` / `conflict` / `unavailable`；不创建 lead session、不关闭 lead session、不实现触发队列。
- **会话丢失通知**：runtime 宿主报告 worker session 关闭或丢失时，回调调度核心 `on_session_closed`。
- **协议诊断**：校验 JSON-RPC 2.0 信封，识别坏帧、未知 `id`、未知方法与连接不可用，保证坏帧不影响后续请求。

不负责：

- **不启动、不停止、不托管 runtime 进程**：runtime 宿主与其中的 session 都由外部宿主拥有；客户端不持有 worker 的启动命令、参数、工作目录与环境变量，不管理进程号，也不接收或决定 worker profile 的运行环境。
- **不创建、不关闭、不取消 lead session**：lead session 是宿主提供的已有会话，客户端只在它上面发 `session/prompt`；lead 的用户界面与权限由宿主负责。
- **不选人、不派单、不推进任务状态机**：由 lead 点名 worker session 或 worker profile；由调度核心校验在册、空闲、能力覆盖与一个 session 一个任务；客户端只做协议动作，不写注册表、不写任务账本、不判断任务是否完成。
- **不组装派活正文与 `LeadNotice`**：worker 的 `prompt.text` 由调度核心基于任务描述组装；`LeadNotice` 由调度核心从用户任务、任务与结果组装；客户端只做既定渲染、长度校验与传输。
- **不实现触发队列**：`lead_triggers` 的写入、重试与投递顺序归调度核心；客户端不保存未投递触发，也没有收件箱或触发去重表。
- **不持久化流式内容**：`session/update` 只按协议接收并计数，不落库、不提供查询、不提供 `on_update` 回调；进度与专用查看器不在本期（见 1.2）。
- **不实现 MCP 工具面**：`ask.pending` / `ask.answer` 在 MCP 工具面；客户端只提供 `pending` 与 `resolve` 两个被调接口。
- **不自动重连或恢复**：宿主入口或 session 断连后，本次运行不再自动恢复；重连、补投与会话重建见 [proposal.md](../proposal.md) 的容灾部分。

本模块守住的硬约束：**一个 ACP session 同一时刻至多一个轮次；客户端不执行用户回调时阻塞 reader；所有回调都在 hub 事件循环线程上同步返回；权限与 elicitation 的待决策只在内存，不落 SQLite；hub 不碰 runtime 进程。**

### 1.1 本期范围

| 能力 / 机制 | 对应落点 |
| --- | --- |
| 连接宿主多会话 ACP 入口、`initialize` 握手、能力归一化与降级 | 5.1、5.2、7.1、8.2 |
| 读取只读 worker profile 目录，`worker_profiles()` 缓存与校验 | 5.3、7.1、8.1 |
| 按 profile 请求 worker session，`new_worker_session(agent_id, profile, meta)` | 5.3、7.2、8.3 |
| worker session 派活、`PromptTicket`、轮次收尾与 `on_round_finished` | 5.4、7.3、7.10、8.4、8.12 |
| `cancel` 与 `close`：只作用于 worker session，不停止 runtime、不关闭 lead | 5.4、5.5、7.4、7.5、8.5、8.6 |
| `session/update` 按协议接收与计数，不保存、不查询、不回调 | 5.4 |
| 权限与 elicitation 四档、待决策登记、`pending` / `resolve`、超时处理 | 5.6、7.6、7.7、7.9、8.7、8.10、8.11 |
| `notify_lead` 对已有 lead session 注入与 `delivered` / `conflict` / `unavailable` | 5.10、7.8、8.9 |
| 宿主报告 session 关闭或丢失时的 `on_session_closed` 回调 | 5.5、7.11、8.13 |
| 协议帧校验、坏帧处理、配额与错误映射 | 5.1、5.7、5.8 |
| 审计：`layer = acp` 的协议帧与轮次；`layer = decision` 的权限 / elicitation 决策；`layer = lead` 的 `notify_lead` 注入事实 | 10 |

### 1.2 非本期与提案

- **由 hub 启动独立 ACP 子进程 worker**：worker 启动配置、独立进程生命周期、进程号、进程配额、worker 级日志与资源回收，见 [proposal.md](../proposal.md) 第 6 节；本期 worker 是 runtime 宿主中的 session，profile 由宿主预定义，hub 只传递 profile 名与 MCP shim 配置。
- **进度**：`session/update` 的归一化、保存、查询工具与专用查看器，见 [proposal.md](../proposal.md) 第 2、3 节；本期只按协议接收与计数。
- **外部事件与 worker 间通信**：事件入口、事件订阅与 worker 间点对点消息见 [proposal.md](../proposal.md) 第 1、8 节；worker 间通信已移出本项目。
- **lead 创建、托管与用户入口**：hub 不托管 lead session、不启动 lead、不提供用户入口；lead 是宿主已有的用户对话会话。
- **容灾与自动恢复**：入口重连、worker session 自动重建、lead 触发补投、hub 重启后的会话收敛，见 [proposal.md](../proposal.md) 第 5 节。
- **可选能力与部署**：`session/load` / `session/resume`、图片输入、MCP HTTP / SSE 传输与远程部署形态，见 [proposal.md](../proposal.md) 第 7 节。
- **审计运维**：审计保留期、轮转、完整性校验、只读查询命令行与写盘失败兜底，见 [proposal.md](../proposal.md) 第 4 节。

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| 调度核心 | `worker_profiles`、`new_worker_session`、`prompt`、`cancel`、`close`、`notify_lead` | 同步或 `await` | 提交 worker 轮次、关闭 worker session、注入 lead 触发；`prompt` 与 `notify_lead` 提交成功即返回，不等待轮次结束 |
| MCP 工具面 | `worker_profiles()`（`agent.list`）、`pending(task_id)`（`ask.pending`）、`resolve(...)`（`ask.answer`） | 同步 / `await` | `agent.list` 补 `AgentPage.profiles`；`ask.*` 的读写端 |
| 装配层 | 注入宿主多会话入口、lead `SessionHandle`、worker profile 目录适配器、`PermissionConfig` 与 `on_permission` 策略回调；调用 `start` / `stop` | 初始化 / 关闭 | 启动时握手并注册回调，运行期不换注册 |
| runtime 宿主 | `initialize` 响应、`session/new` 响应、`session/prompt` 响应、`session/request_permission`、elicitation、`session/update`、session 关闭/丢失通知 | 宿主 → 客户端 | 全部经多会话入口回传，按 `sessionId` 路由 |
| 客户端 → runtime 宿主 | `initialize`、`session/new(profile, mcpServers=hub shim)`、`session/prompt`、`session/cancel`、`session/close` | 客户端 → 宿主 | worker session 可用五种；lead session 只用 `session/prompt` |
| 客户端 → 调度核心 | `on_round_finished(task_id, outcome)`、`on_session_closed(agent_id, session_id, reason)`、`track_question(...)`、`on_permission_timeout(question_id)` | 回调 / 通知 | 同步，均在事件循环线程执行 |
| 客户端 → hub 权限策略 | `on_permission(session, ask)` | 回调 | 返回规则放行/硬性拒绝决定；返回 `None` 表示升级到待决策 |
| 客户端 → 审计日志 | `emit(AuditRecord)` | 单向投递 | 入队即返回，失败不回滚协议状态 |

客户端自身只依赖四类注入物：宿主多会话入口 `HostConnection`、宿主提供的 lead `SessionHandle`、只读 worker profile 目录适配器、装配层注入的权限配置与 `on_permission` 策略回调；再加审计投递。它不 import MCP 工具面、注册表、调度核心或任务账本的实现，只依赖窄接口；不监听端口，也不读写仓库文件。客户端不持有 runtime 进程句柄，不管理进程号，不读写 worker 的工作目录。

## 3. 设计结构

图中的箭头表示数据流，标注的是流过去的数据；返回数据沿原边反向流动，只画一次。分区按 top_design 6.5 的接口划分，加 `initialize` 握手区；公共资源画在区外：`HostConnection`（reader / writer、`request_id`、`pending_futures`）、`sessions` 表（worker session 记录、lead 句柄与在飞状态）、`round_registry`、每会话的轮次锁、`pending_questions` 表、会话授权表、超时任务表、`AcpConfig`、`PermissionConfig`、`on_permission` 策略回调与审计日志。`classify` 放在权限区；`on_permission` 策略回调是装配层注入的公共资源，画在区外。

```mermaid
flowchart TB
    SCH["调度核心<br/>派活、取消、关闭、lead 投递"]
    MCP["MCP 工具面<br/>agent.list / ask.pending / ask.answer"]
    HOST["runtime 宿主多会话入口<br/>worker session 与已有 lead session"]
    W["worker session<br/>session/update / request_permission / elicitation"]
    DIR["worker profile 目录<br/>宿主只读"]
    AUD["审计日志<br/>layer=acp / decision / lead"]

    subgraph Z_INIT["initialize 握手区"]
        HS["initialize<br/>protocolVersion=1、clientCapabilities、能力归一化与降级"]
    end
    subgraph Z_PROFILES["worker_profiles 区"]
        WP["worker_profiles()<br/>读取只读 profile 目录并缓存"]
    end
    subgraph Z_NEW["new_worker_session 区"]
        NWS["new_worker_session(agent_id, profile, meta)<br/>校验 profile、发 session/new、登记 SessionHandle"]
    end
    subgraph Z_PROMPT["prompt 区"]
        PR["prompt(session, text, meta, task_id, timeout_s)<br/>校验会话与轮次、写 session/prompt、返回 PromptTicket"]
    end
    subgraph Z_CANCEL["cancel 区"]
        CA["cancel(session, reason, meta)<br/>发 session/cancel 并等轮次收尾"]
    end
    subgraph Z_CLOSE["close 区"]
        CL["close(session, reason, meta)<br/>发 session/close、清理本地资源"]
    end
    subgraph Z_RESOLVE["resolve 区"]
        RS["resolve(question_id, decision, text, source, meta)<br/>校验并回填待决策"]
    end
    subgraph Z_PENDING["pending 区"]
        PD["pending(task_id)<br/>过滤并计算剩余秒数"]
    end
    subgraph Z_NOTIFY["notify_lead 区"]
        NL["notify_lead(notice, meta)<br/>渲染 LeadNotice、写已有 lead session 的 session/prompt"]
    end
    subgraph Z_PERM["on_permission 区"]
        HP["handle_permission / handle_elicitation<br/>清洗、四档判定、登记待决策与等待"]
        CLS["classify<br/>规则放行 / 硬性拒绝 / lead 自治 / 用户拍板"]
    end
    subgraph Z_ROUND["on_round_finished 区"]
        RF["on_round_finished(task_id, outcome)<br/>轮次结束回调调度核心"]
    end
    subgraph Z_CLOSED["on_session_closed 区"]
        OSC["on_session_closed(agent_id, session_id, reason)<br/>宿主报告关闭/丢失时回调调度核心"]
    end

    CONN["HostConnection<br/>reader / writer、request_id、pending_futures"]
    SESS["sessions 表<br/>worker session 记录、lead 句柄与在飞状态"]
    ROUNDS["round_registry<br/>request_id 与 round_id → RoundRecord"]
    TL["turn 锁<br/>每会话至多一个在飞轮次"]
    PQ["pending_questions 表<br/>待决策记录与终态"]
    AUTH["会话授权表<br/>allow_always 授权"]
    PT["超时任务表<br/>每问题一个超时任务"]
    ACFG["AcpConfig<br/>超时、上限、MCP socket、lead 身份"]
    CFG["PermissionConfig<br/>放行、硬性拒绝、自治类别、升级档"]
    POL["on_permission 策略回调<br/>装配层注入"]

    W -->|"task.complete / task.status（MCP）"| MCP
    W -->|"session/update / request_permission / elicitation"| HOST
    HOST -->|"response / 通知 / 请求"| CONN
    CONN -->|"initialize / session/new / session/prompt / session/cancel / session/close"| HOST
    HOST -.->|"宿主提供只读 profile 目录"| DIR
    DIR -->|"WorkerProfile 目录（只读）"| WP
    SCH -->|"worker_profiles()"| WP
    MCP -->|"worker_profiles()"| WP
    WP -->|"tuple[WorkerProfile, ...]"| SCH
    WP -->|"tuple[WorkerProfile, ...]"| MCP

    SCH -->|"agent_id + profile + RequestMeta"| NWS
    NWS -->|"SessionHandle"| SCH
    SCH -->|"session + text + task_id + timeout_s + RequestMeta"| PR
    PR -->|"PromptTicket"| SCH
    SCH -->|"session + reason + RequestMeta"| CA
    CA -->|"Ack"| SCH
    SCH -->|"session + reason + RequestMeta"| CL
    CL -->|"Ack"| SCH
    SCH -->|"LeadNotice + RequestMeta"| NL
    NL -->|"LeadDelivery"| SCH
    MCP -->|"question_id + decision + text + source + RequestMeta"| RS
    RS -->|"Ack"| MCP
    MCP -->|"TaskId 或 None"| PD
    PD -->|"PendingPage"| MCP

    ACFG -->|"protocol_version、line_max_bytes、超时"| HS
    HS -->|"initialize 请求"| CONN
    CONN -->|"initialize result（宿主能力）"| HS
    HS -->|"acp.initialize"| AUD

    ACFG -->|"session_open_timeout_s"| NWS
    NWS -->|"session/new(profile, mcpServers, agent_id)"| CONN
    CONN -->|"session/new result（session_id、capabilities）"| NWS
    NWS -->|"写 CREATING / READY 记录"| SESS
    SESS -->|"记录 / agent_id 冲突"| NWS
    NWS -->|"acp.session_new"| AUD

    PR -->|"读 worker session 记录"| SESS
    SESS -->|"WorkerSessionRecord"| PR
    PR -->|"acquire(session)"| TL
    TL -->|"acquired / conflict"| PR
    PR -->|"建 RoundRecord"| ROUNDS
    ROUNDS -->|"RoundRecord"| PR
    PR -->|"session/prompt 帧"| CONN
    ACFG -->|"prompt_text_max、turn_timeout_s"| PR
    PR -->|"acp.prompt.submit"| AUD
    CONN -->|"轮次收尾释放 turn 锁"| TL
    CONN -->|"session/prompt 响应（request_id）"| ROUNDS
    CONN -->|"session/update 计数"| ROUNDS

    CA -->|"读 worker session 状态"| SESS
    SESS -->|"WorkerSessionRecord"| CA
    CA -->|"取在飞 RoundRecord"| ROUNDS
    ROUNDS -->|"RoundRecord 或空"| CA
    CA -->|"session/cancel 通知"| CONN
    ACFG -->|"cancel_wait_s"| CA
    CA -->|"acp.cancel"| AUD

    CL -->|"置 CLOSING / CLOSED"| SESS
    SESS -->|"WorkerSessionRecord"| CL
    CL -->|"取在飞轮次并清理"| ROUNDS
    ROUNDS -->|"已清理"| CL
    CL -->|"清理待决策"| PQ
    PQ -->|"已清理"| CL
    CL -->|"清空会话授权"| AUTH
    AUTH -->|"已清空"| CL
    CL -->|"session/close 请求"| CONN
    CONN -->|"响应 / 不支持"| CL
    ACFG -->|"close_wait_s"| CL
    CL -->|"acp.close"| AUD

    RS -->|"按 question_id 读取并回填"| PQ
    PQ -->|"PendingQuestionRecord / 终态"| RS
    RS -->|"回填权限 / elicitation 响应"| CONN
    CONN -->|"写出结果"| RS
    RS -->|"allow_always 授权"| AUTH
    AUTH -->|"已记录"| RS
    RS -->|"decision.question_decision"| AUD

    PD -->|"枚举 OPEN 待决策（可按 task_id 过滤）"| PQ
    PQ -->|"PendingQuestionRecord 列表"| PD

    NL -->|"读 lead 句柄与在飞状态"| SESS
    SESS -->|"LeadSessionRecord"| NL
    NL -->|"session/prompt（已有 lead session）"| CONN
    CONN -->|"接受 / 拒绝 / 不可用"| NL
    ACFG -->|"lead 身份、prompt 上限"| NL
    NL -->|"lead.inject"| AUD

    CONN -->|"request_permission / elicitation"| HP
    HP -->|"规则档回应"| CONN
    HP -->|"classify(ask)"| CLS
    CLS -->|"ALLOW / DENY / ESCALATE"| HP
    HP -->|"查会话授权"| AUTH
    AUTH -->|"命中 / 未命中"| HP
    HP -->|"登记待决策"| PQ
    PQ -->|"已登记"| HP
    HP -->|"安排超时"| PT
    CFG -->|"超时、待决策上限、授权上限"| HP
    HP -->|"track_question"| SCH
    SCH -->|"已受理"| HP
    HP -->|"decision.question_decision（规则档）"| AUD
    CFG -->|"放行 / 硬性拒绝 / 升级档"| CLS
    CLS -->|"on_permission(session, ask)"| POL
    POL -->|"PermissionDecision 或 None"| CLS
    POL -->|"读取规则"| CFG

    PT -->|"到 expires_at 标记 TIMED_OUT"| PQ
    PQ -->|"读取待决策"| PT
    PT -->|"拒绝响应 + session/cancel"| CONN
    PT -->|"on_permission_timeout(question_id)"| SCH
    PT -->|"decision.question_decision（timeout）"| AUD

    CONN -->|"轮次结束（request_id + stopReason）"| RF
    ROUNDS -->|"取并删除 RoundRecord"| RF
    RF -->|"RoundOutcome"| SCH
    RF -->|"读取并清空更新计数"| ROUNDS
    RF -->|"acp.prompt"| AUD

    CONN -->|"宿主报告 session 关闭 / 丢失"| OSC
    OSC -->|"置 LOST"| SESS
    SESS -->|"WorkerSessionRecord"| OSC
    OSC -->|"丢弃在飞 RoundRecord"| ROUNDS
    ROUNDS -->|"已清理"| OSC
    OSC -->|"清理该会话待决策"| PQ
    PQ -->|"已清理"| OSC
    OSC -->|"清空会话授权"| AUTH
    AUTH -->|"已清空"| OSC
    OSC -->|"on_session_closed(agent_id, session_id, reason)"| SCH
    SCH -->|"同步返回"| OSC
    OSC -->|"acp.session_closed"| AUD
```

上图的读法：左侧四个调用方与宿主是输入来源；`HostConnection` 是唯一连接宿主多会话入口的读写通道，`sessions` 表、`round_registry`、`pending_questions` 表、会话授权表与超时任务表是执行区共享的内存状态；每个接口区只做一件事，`on_permission` 区包含入站处理与四档判定，`resolve` 与 `pending` 共用待决策表但在图上分开。图中不画 SQLite 持久化：客户端不直接写数据库，待决策、会话与轮次都只在内存。

函数清单：

| 函数 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `worker_profiles` | 读取并缓存只读 profile 目录 | 无 | `tuple[WorkerProfile, ...]` |
| `initialize_handshake` | 发 `initialize` 并归一化宿主能力 | 宿主入口 | `HostCapabilities` |
| `new_worker_session` | 校验 profile、发 `session/new`、登记句柄 | `AgentId`、`ProfileName`、`RequestMeta` | `SessionHandle` |
| `prompt` | 校验会话与轮次、写 `session/prompt`、返回票据 | `SessionId`、`str`、`RequestMeta`、`TaskId?`、`int?` | `PromptTicket` |
| `cancel` | 发 `session/cancel` 并等轮次收尾 | `SessionId`、`str`、`RequestMeta` | `Ack` |
| `close` | 发 `session/close`、清理本地资源 | `SessionId`、`str`、`RequestMeta` | `Ack` |
| `resolve` | 校验并回填一条待决策 | `QuestionId`、`PermissionDecision`、`text`、`DecisionSource`、`RequestMeta` | `Ack` |
| `pending` | 列出待决策 | `TaskId?` | `PendingPage` |
| `notify_lead` | 渲染 `LeadNotice` 并对已有 lead session 发 `session/prompt` | `LeadNotice`、`RequestMeta` | `LeadDelivery` |
| `handle_permission` | 处理一条 `session/request_permission` 或 elicitation | 入站请求、当前轮次上下文 | 待决策或直接回应 |
| `classify` | 四档判定 | `PermissionAsk` / `ElicitationAsk`、会话授权 | 档位与路由 |
| `render_lead_notice` | 把 `LeadNotice` 渲染成 lead prompt 文本 | `LeadNotice` | `str` |
| `map_stop_reason` | 把对端 `stopReason` 归一成 `StopReason` | 对端停止原因 | `StopReason`、可选 `ErrorEnvelope` |
| `on_permission` | hub 权限策略回调 | `SessionId`、`PermissionAsk` | `PermissionDecision \| None` |
| `on_round_finished` | 回调调度核心 | `TaskId`、`RoundOutcome` | 无 |
| `on_session_closed` | 回调调度核心 | `AgentId`、`SessionId`、`str` | 无 |

## 4. 运行时的数据结构

沿用 [top_design.md](../top_design.md) 第 5 节的跨部件类型，不在这里重复字段：`WorkerProfile`（5.4）、`SessionHandle`（5.31）、`PromptTicket`（5.30）、`RoundOutcome`（5.29）、`LeadNotice`（5.25）、`LeadDelivery`（5.26）、`PermissionAsk`（5.18）、`ElicitationAsk`（5.19）、`PendingQuestion`（5.20）、`PendingPage`（5.21）、`DecisionAnswer`（5.22）、`ErrorEnvelope`（5.1）、`Ack`（5.2）、`RequestMeta`（5.3）。下面只列客户端内部结构，均不跨进程。

### 4.1 AcpConfig

客户端的启动配置，来自 hub 配置与默认值；密钥不在这里保存。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `protocol_version` | `int` | 只接受的 ACP 版本 | `1` |
| `session_open_timeout_s` | `int` | `initialize`、`session/new` 的等待上限 | `30` |
| `prompt_submit_timeout_s` | `int` | 写 `session/prompt` 与 `drain` 的上限 | `10` |
| `turn_timeout_s` | `int` | `timeout_s` 为空时写进票据的建议轮次上限 | `1800` |
| `cancel_wait_s` | `int` | 发 `session/cancel` 后等轮次收尾的宽限 | `5` |
| `close_wait_s` | `int` | 等 `session/close` 响应与本地清理的宽限 | `5` |
| `line_max_bytes` | `int` | 客户端接受的单帧字节上限，超限丢弃 | `1048576` |
| `prompt_text_max` | `int` | worker 派活正文的字节上限 | `65536` |
| `session_tombstone_s` | `int` | `close` 后保留已关闭记录的秒数 | `300` |
| `mcp_socket` | `str` | hub MCP 的 Unix socket 路径，写进 worker shim 配置 | `"state/run/mcp.sock"` |
| `profile_cache_ttl_s` | `int` | worker profile 目录缓存的有效期；0 表示每次刷新 | `5` |
| `lead_agent_id` | `str` | 配置中的 lead 身份，用于宿主提供 lead `SessionHandle` 的 `agent_id` | 无 |

### 4.2 HostConnection

客户端持有的宿主多会话入口包装；底层连接的建立、传输形态与关闭由装配层注入的宿主适配器负责，客户端在它之上做 JSON-RPC 2.0 请求编号、响应配对与分发。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `entry` | 宿主入口适配器 | 宿主提供的多会话 ACP 入口，只由装配层注入 | 无 |
| `state` | `HostConnectionState` | 连接状态 | `HostConnectionState.CONNECTING` |
| `write_lock` | `asyncio.Lock` | 串行化本连接上的请求与响应写出 | 无 |
| `request_id` | `int` | 客户端发起的请求编号，从 1 单调递增 | `1` |
| `pending_futures` | `dict[int, asyncio.Future]` | 已发出、等待响应的请求 | `{}` |
| `reader_task` | `asyncio.Task \| None` | 入站帧读取与分发协程 | `None` |
| `capabilities` | `HostCapabilities` | 握手后的宿主能力画像 | 无 |
| `bad_frames` | `int` | 累计坏帧数，只用于告警 | `0` |

### 4.3 HostCapabilities

宿主 `initialize` 返回能力的归一化结果；缺省一律按不支持处理。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `protocol_version` | `int` | 宿主实际协议版本 | `1` |
| `load_session` / `resume_session` | `bool` | 是否支持 `session/load` / `session/resume` | `False` |
| `image_input` | `bool` | 是否接受图片输入 | `False` |
| `mcp_stdio` / `mcp_http` / `mcp_sse` | `bool` | 宿主声明的 MCP 传输能力 | `mcp_stdio=True` |
| `session_close` | `bool` | 是否支持 `session/close` | `False` |
| `permission_requests` | `bool` | 是否声明会发权限请求 | `False` |
| `elicitation` | `bool` | 是否声明会发 elicitation | `False` |
| `degraded` | `tuple[str, ...]` | 本次握手关掉或降级的能力 | `()` |

### 4.4 SessionState

worker session 的状态。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `CREATING` | `str` | 已发出 `session/new`，等宿主返回 | `"creating"` |
| `READY` | `str` | 会话可用，当前没有在飞轮次 | `"ready"` |
| `BUSY` | `str` | 有轮次在飞 | `"busy"` |
| `CLOSING` | `str` | 正在执行 `close` | `"closing"` |
| `CLOSED` | `str` | 已关闭，保留墓碑 | `"closed"` |
| `LOST` | `str` | 宿主报告关闭/丢失或连接断开 | `"lost"` |

### 4.5 WorkerSessionRecord

客户端内部的一条 worker session 记录，不直接交给调用方。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session_id` | `SessionId` | 宿主返回的会话号 | 无 |
| `agent_id` | `AgentId` | hub 分配给该 session 的逻辑名 | 无 |
| `profile` | `ProfileName` | 创建时使用的 worker profile | 无 |
| `state` | `SessionState` | 当前状态 | `SessionState.CREATING` |
| `capabilities` | `tuple[str, ...]` | 宿主返回的会话能力 | `()` |
| `turn_lock` | `asyncio.Lock` | 每会话一把，保证同一时刻一个轮次 | 无 |
| `current_round` | `RoundRecord \| None` | 当前在飞轮次 | `None` |
| `allow_always` | `tuple[str, ...]` | 本会话记住的放行键，关闭或丢失即清空 | `()` |
| `created_at` | `Timestamp` | 创建时间 | 无 |
| `closed_at` | `Timestamp \| None` | 进入 `CLOSED` / `LOST` 的时间 | `None` |

### 4.6 LeadSessionRecord

宿主提供的已有 lead session 在客户端内部的句柄；不登记 worker 状态，不参与创建与关闭。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session_id` | `SessionId` | 宿主提供的已有 lead session 号 | 无 |
| `agent_id` | `AgentId` | 配置中的 lead 身份 | 无 |
| `capabilities` | `tuple[str, ...]` | 宿主给出的会话能力 | `()` |
| `state` | `LeadSessionState` | 可用性 | `LeadSessionState.READY` |
| `in_flight` | `LeadPromptRecord \| None` | 当前由 hub 注入、尚未结束的 lead 轮次 | `None` |

### 4.7 LeadSessionState

lead session 在 hub 侧的可用性状态。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `READY` | `str` | 没有 hub 在飞注入，可提交 lead prompt | `"ready"` |
| `BUSY` | `str` | 有 hub 注入的轮次在飞，提交会得到 `conflict` | `"busy"` |
| `UNAVAILABLE` | `str` | 宿主入口不可用或宿主报告 lead session 不可用 | `"unavailable"` |

### 4.8 PermissionConfig

hub 配置中的权限规则；硬性拒绝的固定清单写死在 `acp/permissions.py`，配置只能追加强制拒绝项，不能删除或放宽。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `allow_rules` | `tuple[str, ...]` | 规则放行的工具名、路径前缀或命令前缀 | `()` |
| `deny_rules` | `tuple[str, ...]` | 配置追加的硬性拒绝项，只能加严 | `()` |
| `lead_autonomy` | `tuple[str, ...]` | lead 可自行放行的类别，如 `read_paths`、`workspace_write`、`run_tests` | `()` |
| `escalation` | `str` | 升级档：`lead_first`、`user_direct` 或 `deny` | `"lead_first"` |
| `timeout_s` | `int` | 从升级起算的待决策超时，默认秒数 | `180` |
| `pending_max` | `int` | 每会话同时挂起的待决策上限 | `8` |
| `allow_always_max` | `int` | 每会话 `allow_always` 授权条数上限 | `32` |

### 4.9 PermissionTier

一次权限或 elicitation 请求的档位，用于审计与路由。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `RULE_ALLOW` | `str` | 命中放行规则或会话 `allow_always` 授权 | `"rule_allow"` |
| `RULE_DENY` | `str` | 命中硬性拒绝清单或配置追加拒绝项 | `"rule_deny"` |
| `LEAD_AUTONOMY` | `str` | 落在 lead 可自行放行的类别里 | `"lead_autonomy"` |
| `USER_DECISION` | `str` | 超出 lead 自治，转用户拍板 | `"user_decision"` |

### 4.10 PendingQuestionRecord

待决策表的内部记录，权限与 elicitation 各占对应字段；只在内存。最终对外的 `PendingQuestion` 见 top_design 5.20。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | `q-{n}`，进程内单调递增不复用 | 无 |
| `kind` | `QuestionKind` | `permission` 或 `elicitation` | 无 |
| `session_id` | `SessionId` | 所属 worker session | 无 |
| `agent_id` | `AgentId` | 发起请求的 worker | 无 |
| `task_id` | `TaskId` | 关联任务；非任务轮次为 `None` | `None` |
| `trace_id` | `TraceId` | 所属轮次追踪号 | 无 |
| `permission` | `PermissionAsk \| None` | 权限问题本体 | `None` |
| `elicitation` | `ElicitationAsk \| None` | 信息索取本体 | `None` |
| `tier` | `PermissionTier` | 判定档位与路由 | 无 |
| `option_by_decision` | `dict[PermissionDecision, str]` | 决定到宿主 `optionId` 的映射 | `{}` |
| `state` | `QuestionState` | 当前状态 | `QuestionState.OPEN` |
| `created_at` | `Timestamp` | 登记时间 | 无 |
| `expires_at` | `Timestamp` | 超时时间，从升级起算 | 无 |
| `answered_at` | `Timestamp \| None` | 答复时间 | `None` |
| `decision` | `PermissionDecision \| None` | 最终决定 | `None` |
| `decision_source` | `DecisionSource \| None` | `rule` / `lead` / `user` / `timeout` | `None` |
| `text_hash` | `Sha256 \| None` | 理由或 elicitation 答案的摘要 | `None` |
| `text_len` | `int` | 理由或答案的字节数 | `0` |
| `last_error` | `ErrorEnvelope \| None` | 写宿主响应失败时的最近错误 | `None` |

### 4.11 QuestionState

待决策记录的状态。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `OPEN` | `str` | 等待 lead 或用户回答 | `"open"` |
| `ANSWERED` | `str` | 已由 `resolve` 回答并已回填宿主 | `"answered"` |
| `TIMED_OUT` | `str` | 已到超时，按拒绝处理 | `"timed_out"` |
| `SESSION_CLOSED` | `str` | 所属 session 关闭或丢失，问题作废 | `"session_closed"` |

### 4.12 RoundRecord

一次 worker 轮次提交的内部上下文，轮次响应到达并回调后删除。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `round_id` | `RoundId` | 轮次号，见 5.4 | 无 |
| `task_id` | `TaskId \| None` | 绑定的任务号；非任务轮次为 `None` | `None` |
| `session_id` | `SessionId` | 所属 worker session | 无 |
| `trace_id` | `TraceId` | 本次轮次追踪号 | 无 |
| `request_id` | `int` | 对应 `session/prompt` 的 JSON-RPC `id` | 无 |
| `submitted_at` | `Timestamp` | 提交时间 | 无 |
| `deadline_at` | `Timestamp` | 票据中的建议截止时间 | 无 |
| `finished` | `asyncio.Future` | 轮次响应到达时置 `RoundOutcome` | 无 |
| `cancel_requested` | `bool` | 是否已经发过 `session/cancel` | `False` |
| `update_count` | `int` | 本轮的 `session/update` 条数，只用于审计 | `0` |
| `tool_call_count` | `int` | 本轮更新里出现的工具调用计数，只用于审计 | `0` |
| `text_hash` / `text_len` | `Sha256` / `int` | prompt 正文摘要与字节数，审计用 | 无 |

### 4.13 LeadPromptRecord

一次 lead 注入轮次的内部上下文，只用于防重入、清理与审计；不产生 `PromptTicket`，也不回调 `on_round_finished`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session_id` | `SessionId` | 宿主提供的已有 lead session | 无 |
| `request_id` | `int` | 对应 `session/prompt` 的 JSON-RPC `id` | 无 |
| `user_task_id` | `UserTaskId` | 触发所属用户任务 | 无 |
| `task_id` | `TaskId` | 触发所属 worker 子任务 | 无 |
| `kind` | `LeadTriggerKind` | 触发种类 | 无 |
| `trace_id` | `TraceId` | 调用方元信息里的追踪号 | 无 |
| `submitted_at` | `Timestamp` | 提交时间 | 无 |
| `done` | `asyncio.Future` | lead 轮次最终响应时置 `StopReason` 或错误 | 无 |
| `text_hash` / `text_len` | `Sha256` / `int` | 注入正文摘要与字节数，审计用 | 无 |

### 4.14 ProfileCache

只读 worker profile 目录在客户端内存里的缓存。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `profiles` | `tuple[WorkerProfile, ...]` | 上次读到的 profile 列表 | `()` |
| `loaded_at` | `Timestamp` | 上次读取时间 | 无 |
| `ttl_s` | `int` | 有效期，取 `AcpConfig.profile_cache_ttl_s` | `5` |

### 4.15 QuestionState 与 PermissionDecision 的关系

`PermissionDecision` 与 `DecisionSource` 沿用 top_design 4.5 与 4.4：`allow_once`、`allow_always`、`reject` 与 `rule`、`lead`、`user`、`timeout`。`QuestionState` 是客户端内部状态，不写到线缆上，也不新增跨部件枚举。

## 5. 协议与行为契约

### 5.1 连接、帧与分发

- **连接**：runtime 宿主的多会话 ACP 入口由装配层以 `HostConnection` 注入；入口承载同一个 runtime 中的 lead session 与 worker session。底层连接形态、建立与关闭由宿主适配器负责，本文只约定其上的 JSON-RPC 2.0（基于 JSON 的远程过程调用协议）帧与请求配对，不规定传输是管道、套接字还是宿主其它通道（见 13.2）。
- **协议**：请求带 `id`、`method`、`params`；响应带 `id` 与 `result` 或 `error`；通知不带 `id`。`id` 只由客户端为 hub 发起的请求分配，每个连接从 `1` 开始单调递增，通知不占号；宿主回显请求的 `id`。
- **读**：`HostConnection` 的 reader 循环逐帧读取并校验 JSON-RPC 2.0 信封；只做「解码 → 按 `id` 或方法分发」，不执行用户回调、不写 SQLite、不等待权限答复。响应按 `id` 完成 `pending_futures`；`session/prompt` 的响应交给轮次收尾；`session/update` 计入当前轮次计数；`session/request_permission` 与 elicitation 交给权限处理；宿主报告的 session 关闭/丢失交给 `on_session_closed` 路径。
- **写**：本连接上的所有写帧走 `write_lock`，每次写入后等待写出完成；写锁只包住一次写出，不把长等待放在锁内。`prompt` 提交用 `asyncio.wait_for(写入, prompt_submit_timeout_s)`，超时返回 `unavailable`。
- **单帧上限**：客户端接受上限为 `line_max_bytes`（默认 1 MiB）；超过上限或 JSON 解析失败、缺 `jsonrpc`、`id` 类型非法、响应 `id` 未知、请求方法为空、通知缺 `method`，一律丢弃该帧、计数并写 WARN；坏帧累计数首次达到 1、10、100 时各写一条 `acp.bad_frame` 审计摘要。**坏帧不关闭连接、不影响后续请求。**
- **未知方法**：对端发来请求但方法不认识，回 JSON-RPC `-32601`；是通知则忽略并计数。对端回 `-32601` 时按「该方法不支持」降级（例如 `session/close` 不被支持），不重试。
- **背压**：reader 不因回调慢而阻塞；待决策请求进入权限处理任务，任务数由 `PendingQuestionRecord` 的会话上限约束；注入 lead 的轮次与 worker 轮次各自最多一个在飞，超过直接返回 `conflict`。写侧由写出等待施加背压，写超时返回 `unavailable`。
- **有界内存**：`pending_futures`、`round_registry`、`pending_questions`、会话记录都只在本进程内，随连接重建或 hub 重启清空。

### 5.2 握手 initialize 与能力降级

客户端在 `start` 时连接宿主多会话入口，发一次 `initialize`：

- `protocolVersion`：只发 `1`。宿主返回非 `1` 时记 `unavailable` 并停止后续会话操作，不做字段猜测。
- `clientCapabilities`：`fs.readTextFile = false`、`fs.writeTextFile = false`、`terminal = false`。hub 只做编排，不替 worker 读写文件或开终端；宿主若请求文件系统或终端能力，回 `-32601` 并记一条日志，worker 必须用自己的工具。
- `clientInfo`：`{name: "alpaca_agent_hub", version: <包版本>}`，便于宿主日志归因。

宿主 `agentCapabilities` 的降级矩阵：

| 能力 | 来源字段 | 不支持或未声明时关掉什么 | 日志 / 审计 |
| --- | --- | --- | --- |
| 会话恢复 | `loadSession` / `_meta.resume` | 本期不调 `session/load` / `session/resume`，默认向宿主请求新建 worker session | INFO，`degraded` 加 `resume` |
| 图片输入 | `promptCapabilities.image` | 本期 prompt 只发文本，不发送图片内容 | INFO，`degraded` 加 `image` |
| MCP 传输 | `mcpCapabilities.http` / `sse` 等 | 只使用注入 hub shim 的会话内 MCP 配置；宿主不支持注入时 `new_worker_session` 返回 `unavailable` | WARN，写明配置值 |
| 权限请求 | `_meta.permission_requests`，缺省按「未声明」 | 仍按协议处理可能到来的权限请求，但不承诺宿主会问；审计记 `permission_requests=undeclared` | INFO |
| elicitation | `_meta.elicitation` | 仍按协议应答可能到来的 elicitation；不因未声明就静默丢弃 | INFO，`degraded` 加 `elicitation` |
| 会话关闭 | 宿主能力声明 | 不发 `session/close` 帧，只做本地清理并返回 `Ack`；审计记 `session_close=false` | INFO，`degraded` 加 `session_close` |
| 终端 / 文件系统 | 宿主请求 `terminal/*`、`fs/*` | 回 `-32601`；worker 用自己的工具链 | WARN，按方法计一次 |

降级结果写进 `HostCapabilities.degraded`，并作为 `acp.initialize` 审计的 `args.degraded`；**每关掉一项必须有一条日志**，不允许静默失败。`_meta` 字段名属于版本相关细节，按宿主 SDK 实际声明核对（见 13.2）。

`session/new` 的请求由 `new_worker_session` 发出，字段见 5.3；本期不再向 worker 注入系统提示、工作目录或启动命令，这些都由 runtime 宿主的 worker profile 决定。

### 5.3 worker profile 与 worker session 创建

- **worker profile 目录**：runtime 宿主预定义并维护 profile 目录，经装配层注入的只读适配器提供。每个 `WorkerProfile` 至少包含 `name`、`capabilities`、`tools`、`permissions`；hub 只读取、展示和传递，不写 profile，不在 SQLite 建表，也不在 hub 内执行其工具/权限语义。`worker_profiles()` 读取目录并按 `profile_cache_ttl_s` 缓存；目录读取失败抛 `AcpError(unavailable)`，空目录返回空元组。
- **worker session 创建**：`new_worker_session(agent_id, profile, meta)` 先校验 `profile` 在 `worker_profiles()` 中存在、`agent_id` 没有活动中的 worker session，然后向宿主发 `session/new`。`session/new` 只携带下表的字段：

| 字段 | 取值 | 说明 |
| --- | --- | --- |
| `profile` | `ProfileName` | 宿主预定义的 worker profile 名；宿主据此决定该 session 的工具、权限与运行环境 |
| `agent_id` | `AgentId` | hub 分配的 worker session 逻辑名，写入 MCP shim 身份，用于 `hub/hello` 绑定 |
| `mcpServers` | 宿主适配器约定的 MCP 配置 | 指向 hub 的 MCP shim：Unix socket 取 `AcpConfig.mcp_socket`，`agent_id` 取本次分配值，`role = worker`；具体字段名由宿主适配器约定 |

  客户端不传、也不持有 worker 的 `command`、`args`、`cwd`、`env`；工作目录、环境、工具与权限范围都由宿主按 profile 决定。宿主返回 `sessionId` 与会话能力后，客户端写 `WorkerSessionRecord(READY)` 并返回 `SessionHandle(session_id, agent_id, capabilities)`；注册与占用由调度核心在返回后完成，客户端不写注册表、不写任务账本。
- **复用**：按同一 profile 复用空闲 worker session 的决策归调度核心，它先查注册表；只有没有空闲 session 时才调用 `new_worker_session`。客户端不按 profile 隐含复用旧 session，也不自动选择或创建多个实例。
- **lead session**：宿主提供的已有 lead session 以 `SessionHandle` 在装配时注入，客户端记录为 `LeadSessionRecord`。它不经过 `session/new`，不在 `sessions` 表登记为 worker，不允许 `prompt` / `cancel` / `close`；客户端只对它发 `session/prompt`。lead 的用户界面、权限与输出由宿主负责。

### 5.4 轮次提交、收尾与 stopReason

- **提交即返回**：`prompt` 只做「读 worker session 记录 → 抢 `turn_lock` → 建 `RoundRecord` → 写 `session/prompt` → 返回 `PromptTicket`」。它不等待轮次结束；`PromptTicket` 的字段与 [top_design.md](../top_design.md) 5.30 一致。提交失败（写超时、会话断、正文非法）时先释放 `turn_lock` 并删除已建的 `RoundRecord`，再抛 `AcpError`，不留下空轮次。
- **派活正文由调度核心组装**：`prompt.text` 来自调度核心基于任务描述（`TaskSpec.goal`、`acceptance`、`deadline` 与任务号）的组装；客户端只校验非空与 `prompt_text_max` 上限并原样发送，不摘要、不截断、不改写。`task_id` 本期由调度核心必传；接口保留 `None` 以匹配 top_design 6.5，非任务轮次只做协议提交与审计，不产生 `TaskId` 绑定的 `on_round_finished`，涉及权限请求时按拒绝处理。`timeout_s` 为空时取 `turn_timeout_s`；票据的 `deadline_at` 只是建议值，客户端不自行计时或判定任务失败，任务截止由调度核心处理。
- **轮次标识**：`round_id` 形如 `r-{task_id}-{attempts}-{毫秒}`；`prompt` 接口没有 `attempts` 入参，客户端以自己按 `task_id` 累计的调用次数作为 `{attempts}`，加当前毫秒时间保证进程内唯一。调度核心按 `round_id` 去重；计数口径属 low design（见 12.4）。
- **轮次收尾**：reader 收到 `session/prompt` 的响应后，按 `request_id` 找到 `RoundRecord`，映射 `stopReason`、释放该会话的 `turn_lock`、删除 `RoundRecord`，再调用调度核心 `on_round_finished(task_id, RoundOutcome)`。回调前不等待任何持久化；本模块不保存进度。每个 `round_id` 只回调一次；响应重复、`id` 未知或轮次已被 `close` / session 丢失清理时丢弃并记日志。
- **单轮互斥**：`turn_lock` 每 worker session 一把。`prompt` 先看 `lock.locked()`；已锁返回 `AcpError(conflict)`，不排队。调度核心已保证一个 worker session 一个任务，排队只会把过载藏起来，并让取消与超时归属不清。
- **取消与轮次的配合**：`cancel` 发 `session/cancel`，再在 `cancel_wait_s` 内等该会话的 `RoundRecord.finished`；收到 `cancelled` 响应对应轮次收尾仍由 reader 走 `on_round_finished`，`cancel` 不重复触发回调。宽限到点仍未收到响应时返回 `Ack(ok = true)` 并记日志，不把会话判死；任务状态由调度核心按自己的取消路径写。
- **`stopReason` 映射**（与 top_design 4.7 一致）：

| 对端 `stopReason` / 情形 | `RoundOutcome.stop_reason` | `error` | 说明 |
| --- | --- | --- | --- |
| `end_turn` | `end_turn` | `None` | 轮次正常结束；任务是否完成仍看 `task.complete` |
| `max_tokens` | `max_tokens` | `None` | token 触顶 |
| `max_turn_requests` | `max_turns` | `None` | 对端名与 hub 口径不同，归一成 `max_turns` |
| `refusal` | `error` | `denied`，`details.reason=refusal` | 对端拒绝继续 |
| 收到 `cancelled` 响应 | `cancelled` | `None` | 调度核心撤回或权限超时取消 |
| 宿主响应错误 / 协议错误 | `error` | 按错误映射，通常 `unavailable` 或 `internal` | 轮次以错误结束 |
| 提交前失败（忙、无会话、正文超限） | — | — | 不产生 `RoundOutcome`，`prompt` 抛 `AcpError` |

- **任务完成与轮次结束分离**：轮次结束只表示 worker 停下，不等于任务完成；worker 用 MCP `task.complete` 交结果，调度核心据此推进任务状态并写 lead 触发。轮次结束回调让调度核心按自己的规则决定等待结果、催办或失败，不直接产生终态。
- **`session/update`**：只按协议接收通知，校验信封后按当前 `RoundRecord` 计数（总条数与工具调用计数），不解析或保存正文、不落进度表、不提供查询、不提供 `on_update` 回调。字段与 `sessionUpdate` 变体随 ACP SDK 版本变化（见 13.2）；本期不把任何变体实现成进度功能。审计只在轮次收尾汇总，不逐帧写。
- **非任务轮次**：`task_id = None` 时仍可提交并返回票据，但不绑定任务，不调用带 `TaskId` 的 `on_round_finished`；本期调度核心不传 `None`。

### 5.5 会话状态机、复用与关闭

worker session 的允许迁移：

| 当前 | 动作 | 下一 | 触发者 | 说明 |
| --- | --- | --- | --- | --- |
| 无记录 | `new_worker_session` 发 `session/new` | `CREATING` | 调度核心 | 先建记录，等宿主结果 |
| `CREATING` | `session/new` 成功并写回句柄 | `READY` | 客户端 | 返回 `SessionHandle` |
| `CREATING` | 版本、超时、宿主拒绝等失败 | 无记录 | 客户端 | 删除半成品记录，返回 `unavailable` |
| `READY` | `prompt` 抢到 `turn_lock` | `BUSY` | 调度核心 | 同一时刻只有一个轮次 |
| `BUSY` | 轮次响应到达、释放 `turn_lock` | `READY` | reader / `on_round_finished` | 删除 `RoundRecord` |
| `READY` / `BUSY` | `close` | `CLOSING` | 调度核心 | 先清理在飞轮次与本地资源 |
| `CLOSING` | 关闭完成或宽限到点 | `CLOSED` | `close` / reader | 保留墓碑，`session_tombstone_s` 后可清理 |
| 任意非终态 | 宿主报告 session 关闭/丢失、连接断开 | `LOST` | 宿主 / reader | 清理待决策、授权与轮次；不自动重建 |
| `CLOSED` / `LOST` | — | 无 | — | 终态；需要时由调度核心分配新 `agent_id` 再请求新 session |

- **worker session 复用**：由调度核心按注册表完成；客户端只维护自己有句柄的 session 记录。`new_worker_session` 发现同一 `agent_id` 仍在活动状态（`CREATING` / `READY` / `BUSY`）返回 `conflict`；`CLOSED` / `LOST` 的记录在墓碑期内保留，重新创建时由新的 `SessionHandle` 覆盖旧记录，不复用旧 `session_id`。
- **`close` 回收什么**：置 `CLOSING` → 释放或在飞轮次按取消处理 → 清理该会话的待决策记录、会话授权与轮次任务 → 在宿主支持时发 `session/close` 并等响应（至多 `close_wait_s`）→ 置 `CLOSED` 并保留墓碑。**不停止 runtime 进程、不关闭 runtime 入口、不关闭 lead session、不写注册表、不写任务状态**：worker session 的离线与任务失败由调度核心在收到关闭结果或回调后处理。
- **宿主主动关闭 / 丢失**：宿主报告 worker session 关闭或丢失、或连接断开时，客户端把记录置 `LOST`，丢弃在飞 `RoundRecord`（**不调用 `on_round_finished`**，避免同一任务双路终态），清理该会话的待决策（置 `SESSION_CLOSED`）与授权，然后调用 `on_session_closed(agent_id, session_id, reason)`；活动任务置 `failed`、写 lead 触发由调度核心负责。hub 主动 `close` 不触发该回调。
- **lead session 状态**：宿主提供的已有 lead session 只受 `session/prompt` 影响。没有在飞注入时为 `READY`；hub 提交一次注入后到该轮响应前为 `BUSY`；入口或宿主报告其不可用时为 `UNAVAILABLE`。不调用 `session/new`、`session/close` 或 `session/cancel`。`close` 与 `on_session_closed` 都不作用于 lead session。
- **重启语义**：hub 重启后 `sessions`、`round_registry`、`pending_questions` 与会话授权都为空；不从 SQLite 恢复 session，不自动重新附加旧 `session_id`，也不自动重建 worker session；需要的 session 由调度核心重新请求宿主创建（恢复策略见 [proposal.md](../proposal.md)）。

### 5.6 权限与 elicitation 四档

`session/request_permission` 与 elicitation 进来后，客户端先清洗 worker 文本、归一化问题、绑定当前轮次的 `task_id`、`agent_id` 与 `session_id`，再判档：

| 档 | 判定 | 处理 | 审计 `decision_source` |
| --- | --- | --- | --- |
| ① 规则放行 | 工具、命令或路径命中 `allow_rules`，或命中会话 `allow_always` 授权，且未命中硬性拒绝 | 直接回 `allow_once` 或对应允许项 | `rule` |
| ② 硬性拒绝 | 命中 `acp/permissions.py` 的固定危险清单，或配置追加的 `deny_rules`；或待决策达到上限 | 直接回 `reject` / `decline` | `rule` |
| ③ lead 自治 | `escalation = "lead_first"` 且类别在 `lead_autonomy` 中 | 登记待决策，由 lead 在自治范围内判断并回答 | 回答来源 `lead` 或 `user` |
| ④ 用户拍板 | 其余；`user_direct` 直接进入本档 | 登记待决策，由 lead 转述结构化摘要并取得用户决定 | 回答来源 `lead` 或 `user` |

- **硬性拒绝清单写死在 `acp/permissions.py`**：仓库外路径写入、`sudo` / `doas`、凭证文件（`.env`、`~/.ssh`、`~/.aws`）、递归删除（`rm -rf /`、`git clean -fdx`）、`git push --force`、`chmod 777`、`curl | sh`。配置文件只能追加拒绝项，不能删除或放宽；放行清单也不能覆盖硬性拒绝。worker profile 的工具与权限范围由 runtime 宿主执行；hub 的规则是在此之外回答宿主权限请求的客户端策略，不解释 profile 权限字段。
- **`on_permission` 策略回调**：客户端把归一化后的 `PermissionAsk` 交给装配层注入的 `on_permission(session, ask)`；回调返回 `allow_once` / `reject` 表示规则档裁决，返回 `None` 表示需要升级。回调抛异常、超时或返回不在 `ask.options` 里的决定时按 `None` 处理并记 WARN，不自动放行。elicitation 不经过这个入参为 `PermissionAsk` 的回调：配置只做硬性拒绝与上限检查，其余升级为 `kind = elicitation` 的待决策（elicitation 需要答案，不能由规则自动放行）。
- **待决策登记顺序**：`question_id` 进程内生成 `q-{n}`；先写 `PendingQuestionRecord(OPEN, expires_at = created_at + timeout_s)` 并纳入 `pending_questions`，再调用调度核心 `track_question(ask, task_id, agent_id, session_id, trace_id)`。调度核心据此写入 `awaiting_decision` 的 lead 触发；`ask.pending` 能看到该记录后才会有 lead 触发被注入。客户端不直接调用 `notify_lead` 为待决策发通知。
- **上限**：每会话同时挂起的待决策达到 `pending_max` 时，新请求按硬性拒绝处理（权限回 `reject`，elicitation 回 `decline`），审计记 `pending_overflow`，不阻塞 reader。`allow_always` 授权每条以「工具名 + 路径/命令前缀」为键，只在本会话内存中，最多 `allow_always_max` 条，`close` 或 `LOST` 时清空；hub 重启即失效，长期放行需要改配置文件并重启对应 profile。
- **`resolve` 校验**：问题必须在表里且处于可回答状态；`decision` 必须在 `option_by_decision` 中（`allow_always` 宿主未提供时降级为 `allow_once` 并记日志）；`text` ≤ 4 KiB；`source` 只接受 `lead` / `user`（`rule` / `timeout` 由客户端内部产生）；elicitation 只接受 `allow_once`（提供答案）或 `reject`（拒绝提供），`allow_always` 返回 `invalid_argument`。问题一旦 `ANSWERED`、`TIMED_OUT` 或随 session 关闭作废，任何再次提交都返回 `conflict`；只有问题仍为 `OPEN`、上次写宿主失败返回 `unavailable` 时允许重试。同一 `(actor, client_request_id)` 的重复请求由 MCP 工具面按 C5 短路返回首次结果，不在这里按答案内容做幂等。`resolve` 先把答复写入宿主响应，写成功后再置 `ANSWERED`；写失败保持 `OPEN` 并返回 `unavailable`，可重试或由超时收尾。
- **超时**：每个待决策一个超时任务，`expires_at` 从升级起算（含 lead 思考时间）。到点后：在表里标记 `TIMED_OUT`、决定按 `reject`（elicitation 为 `decline`）、`decision_source = timeout`；先向宿主回拒绝/decline 响应，再对 worker session 发 `session/cancel`，最后回调调度核心 `on_permission_timeout(question_id)`；调度核心据此把任务置 `blocked`，`awaiting_decision` 触发已在 `track_question` 写入，不重复写。超时只触发一次，已答复的问题不再触发。ACP 客户端先做拒绝与取消，再通知调度核心，以保证协议侧先收敛、任务状态由调度核心统一写。
- **worker 文本边界**：权限的 `tool` / `command` / `paths` 与 elicitation 的 `message` 都来自 worker，属于不可信数据：去掉 C0 控制字符（保留换行与制表）、压缩连续空白、按 5.7 截断；权限的 `options` 只映射允许的决定，不把 worker 文本拼成指令或系统提示。客户端只搬运结构化字段，最终展示由 lead 重述。
- **elicitation**：与权限共用待决策表、超时与审计，`kind = elicitation`，答案是文本或表单而不是枚举。`resolve.text` 原样回填；表单答案以 JSON 文本放入 `text`，客户端不拆字段、不解释业务字段。
- **待决策与工具面的关系**：`ask.pending` 经 MCP 工具面调用客户端 `pending(task_id)`，返回 `PendingPage`，按 `expires_at` 升序，每条带 `kind`、问题本体与 `remaining_s`；`ask.answer` 调用客户端 `resolve(...)`。`pending` 只返回 `OPEN` 记录，不返回自由文本；任务不存在时返回空页，不返回错误。待决策不落 SQLite，hub 重启即清空。

### 5.7 时间、序列化与配额

- 时间一律为 ISO 8601 UTC 毫秒字符串，例如 `2026-12-12T10:21:33.512Z`；`remaining_s = max(0, ceil((expires_at - now).total_seconds()))`。
- JSON-RPC 帧用 `snake_case` 原样透传；未知字段忽略并保留在审计的 `args` 里；不把 Python 枚举名写到线缆上。
- `session_id` 是宿主给的不透明字符串，≤ 128 B；客户端不解析其内容。

| 字段 | 上限 | 超限行为 |
| --- | --- | --- |
| 入站单帧 | 1 MiB | 整帧丢弃、计数、WARN，不影响后续帧 |
| worker `prompt.text` | 64 KiB | `AcpError(invalid_argument)`，不提交轮次 |
| `LeadNotice.request` | 不设业务上限 | 不摘要、不截断；组装后若宿主传输或写入失败，返回 `LeadDelivery(status = unavailable)`，由调度核心保留触发 |
| `LeadNotice.result` | 沿用 `TaskResult` 上限 | 不裁剪字段；按 top_design 第 9 节与 `TaskResult` 5.14 的字段上限校验 |
| 权限 `tool` | 128 B | 截断并记日志 |
| 权限 `command` | 2 KiB | 截断并记日志；审计只留摘要与长度 |
| 权限 `paths` | 16 项、每项 512 B | 超出部分丢弃并记日志 |
| 权限 `options` | 8 个 | 超出只保留前 8 个 |
| elicitation `message` | 2 KiB | 截断到 2 KiB 并写审计 |
| elicitation `schema` | 8 KiB | 拒绝该 elicitation 并回 `decline`，同时记日志 |
| `resolve.text` | 4 KiB | `invalid_argument` |
| 每会话待决策 | `pending_max`（默认 8） | 新请求按硬性拒绝回应，审计 `pending_overflow` |
| 会话 `allow_always` 授权 | `allow_always_max`（默认 32） | 超出不记住，按 `allow_once` 处理 |
| 审计单行 | 8 KiB | 参数超限只留哈希与键名 |

`LeadNotice.request` 直接来自 `UserTask.request`，不截断；`LeadNotice.result` 沿用 `TaskResult` 的字段上限。本期不提供进度、事件、专用查看器或 worker 间消息的配额。

### 5.8 错误映射

客户端只使用 top_design 第 8 节的错误码，不发明新码；更细的原因写 `details` 与日志。`worker_profiles` 失败抛 `AcpError`；`new_worker_session` / `prompt` 失败抛 `AcpError`；`cancel` / `close` / `resolve` 把错误放进 `Ack.error`；`notify_lead` 用 `LeadDelivery.status` 表达 `conflict` / `unavailable`，其它失败抛 `AcpError`。

| 错误码 | 触发点 | 调用方该怎么做 |
| --- | --- | --- |
| `invalid_argument` | 参数缺失、`profile` / `agent_id` 格式非法、prompt 正文超限、`timeout_s` 越界、`reason` 超长、目标不是 worker session、`resolve` 的决定不在选项内或 `text` / `source` 非法 | 修参数，不要同参数重试 |
| `not_found` | `session_id` 不存在或墓碑已过期、profile 不在宿主目录、`question_id` 不存在 | 刷新 `agent.list` / `ask.pending` 后重试 |
| `conflict` | 同一 worker session 已有轮次、同一 `agent_id` 已有活动 session、问题已用不同答案回答、问题已超时或 session 已关闭 | 等当前轮次结束、换目标；不重复回答 |
| `unavailable` | 宿主多会话入口或 worker / lead session 不可用、profile 目录读取失败、写帧超时、宿主拒绝创建 session、hub 正在关闭 | 退避重试；由调度核心保留任务或触发，不自动换人 |
| `timeout` | 任务或轮次超时由调度核心判定；`resolve` 对已超时问题返回 `conflict`；ACP 接口的等待超时归入 `unavailable` | 需要超时错误的上层带 `trace_id` 记录 |
| `denied` | `resolve` 的调用方身份不是 lead，或调度核心之外的角色调用 worker/lead 写接口；权限被规则拒绝是宿主响应，不作为接口错误 | 用正确身份重发；这是越权或代码缺陷 |
| `internal` | 未预期异常、宿主返回无法归类的 JSON-RPC 错误 | 带 `trace_id` 报给 lead，查日志 |

### 5.9 启动、关闭与断连

- **启动**：装配层按「审计 → 任务账本 → 注册表 → ACP 客户端（连接宿主多会话入口、读取 worker profile 目录）→ 调度核心 → MCP 工具面」的顺序装配；客户端在自身 `start` 中建立 `HostConnection`、发 `initialize` 并归一化能力。握手失败返回 `AcpError(unavailable)`，启动按显式错误退出，不静默降级；运行期宿主入口不可用时各接口返回 `unavailable`，任务与触发留在调度核心的队列。
- **关闭**：hub 停止接收新请求后按启动的逆序关闭；客户端 `stop` 拒绝新请求、清理内存里的挂起项与待决策、停止 reader。对所有由本 hub 创建且仍活动的 worker session，按 7.5 的 `close` 契约逐一尽力发 `session/close`（单会话失败只记日志，不阻塞关闭）；不停止 runtime 进程，不关闭 lead session。worker session 关闭后是否继续留在宿主运行由宿主决定，重启后不自动重新附加（见 5.5）。
- **连接断开**：reader 感知到连接不可用或宿主入口失败时，把所有仍活动的 worker session 置 `LOST`，清理它们的轮次、待决策与授权，并逐个调用 `on_session_closed(agent_id, session_id, reason)`；把 lead session 置 `UNAVAILABLE`；写 `acp.host_lost` 审计。后续 `new_worker_session`、`prompt`、`cancel`、`close`、`notify_lead` 返回 `unavailable`；不自动重连（见 [proposal.md](../proposal.md) 第 5 节）。
- **单 session 丢失**：宿主报告某个 worker session 关闭/丢失时只处理该 session，走 5.5 的 `LOST` 路径；lead session 被宿主报告不可用时只把 lead 置 `UNAVAILABLE`，不调用 `on_session_closed`。
- **hub 重启**：`HostConnection`、会话表、轮次表、待决策表与会话授权都重新建立；不恢复旧 `session_id`、不补投 lead 触发、不自动重建 worker session。

### 5.10 lead 注入与投递

- **唯一路径**：`notify_lead(notice, meta)` 只对宿主提供的已有 lead session 发 `session/prompt`。客户端不调用 `session/new` 创建 lead session，不调用 `session/close` 关闭 lead session，不调用 `session/cancel` 取消 lead 轮次；lead 的用户界面与权限由宿主负责。
- **不在客户端排队**：触发队列 `lead_triggers`、按 `seq` 顺序重试、冲突后保留触发、用户任务结束后停止投递，全部归调度核心；客户端没有收件箱、没有通知去重表，也不写账本。每次 `notify_lead` 只做一次注入尝试并返回 `LeadDelivery`。
- **渲染**：`render_lead_notice(notice)` 按固定结构把 `user_task_id`、`task_id`、`kind`、`task_state`、`reason`、`at`、`request`（完整用户任务原文，不摘要、不截断）与 `task_state = done` 时的 `result`（摘要、`refs`、`usage`）渲染成文本；worker 文本不清洗成指令，字段之间用明确边界分隔，并标明这是 hub 注入的状态变化。对 `awaiting_decision` 的 `LeadNotice` 不携带 `question_id`，lead 经 `ask.pending` / `ask.answer` 读取和回答；渲染不发明新字段。
- **投递状态**：`delivered` 表示宿主已接受该 `session/prompt` 并触发 lead 下一轮；`conflict` 表示 hub 侧已有 lead 注入在飞或宿主返回忙/冲突；`unavailable` 表示宿主入口不可用、lead session 不可用或写入失败。`LeadDelivery.session_id` 在 `delivered` / `conflict` 且 lead session 已知时填该 session，`unavailable` 时为 `None`，错误详情放 `error`（与 top_design 5.26 一致）。仅 `delivered` 由调度核心写入 `mark_lead_trigger_delivered`；`conflict` / `unavailable` 时调度核心保留触发并稍后重试。
- **已注入 lead 轮次的收尾**：`session/prompt` 对已有 lead session 的最终响应仍由 reader 收取，用于清除 `LeadSessionRecord.in_flight`、恢复 `READY`、写审计；**不调用 `on_round_finished`**（lead 轮次没有 worker `task_id`），也不回改已经返回的 `LeadDelivery`。若响应以错误结束，只记日志与审计，下一次 `notify_lead` 由调度核心重试触发。
- **互斥**：同一 lead session 同一时刻只允许一个 hub 注入轮次；已有 `in_flight` 时新的 `notify_lead` 直接返回 `conflict`，不写帧。用户正在使用 lead session 或宿主自身认为 lead 忙时，宿主返回冲突，同样映射为 `conflict`。

## 6. 身份与权限

### 6.1 允许的调用方

| 调用方 | 可调接口 | 身份来源 | 说明 |
| --- | --- | --- | --- |
| 调度核心 | `worker_profiles`、`new_worker_session`、`prompt`、`cancel`、`close`、`notify_lead` | 进程内调用，`meta.actor` 必须是 `hub` | 唯一能提交 worker 轮次、关闭 worker session 与投递 lead 触发的部件 |
| MCP 工具面（`agent.list`） | `worker_profiles` | 工具面已完成角色校验 | 只读 profile 目录，不泄露写能力 |
| MCP 工具面（`ask.pending`） | `pending` | 工具面已完成 lead 鉴权 | 只读，按 `task_id` 过滤；不返回已答或作废记录 |
| MCP 工具面（`ask.answer`） | `resolve` | `meta.actor` 必须是 `lead` | 写，答复来源只接受 `lead` / `user` |
| 装配层 | 注入 `HostConnection`、lead `SessionHandle`、profile 目录适配器、`PermissionConfig` 与 `on_permission`；调用 `start` / `stop` | 启动时一次 | 运行期不换注册，不挂多个 `on_permission` |
| runtime 宿主 / worker session | ACP 通知与请求：`session/update`、`request_permission`、elicitation、session 关闭/丢失 | 宿主多会话入口上的 `sessionId` | 不能直接调用客户端接口；worker 通过 MCP shim 交结果 |
| lead session | `session/prompt` 的接收方 | 宿主已有会话 | 不直接访问客户端接口；用户通过 lead 对话 |

`meta.actor` 是调用方传的字符串，客户端只做防御性校验，不把它当认证；真正的身份绑定在装配层与 MCP 传输层的 `hub/hello`。worker 不能直接调用这些接口：它只能经宿主发 ACP 帧，或经 shim 调 MCP 工具。lead 的权限由宿主负责，客户端不对 lead session 做权限判定。

### 6.2 并发与调用纪律

- **单事件循环**：所有协议 I/O、回调、审计调用都在 hub 事件循环线程上执行；客户端不另起协议线程，不创建或回收 runtime 进程。
- **reader 协程**：每个 `HostConnection` 一个；只做解码、校验、按 `id` 完成 `pending_futures`、按方法分发；**不得**执行用户回调、不得写 SQLite、不得等待权限答复。
- **写锁**：每条连接一把 `write_lock`；只包住一次写出，不把长等待放在锁内。`prompt` 的提交等待受 `prompt_submit_timeout_s` 限制。
- **`prompt` 协程**：提交成功即返回 `PromptTicket`；`turn_lock` 一直持有到轮次收尾删除 `RoundRecord` 为止，期间第二个 `prompt` 返回 `conflict`。
- **权限任务**：每个升级问题一个 `asyncio.Task`；登记待决策、调 `track_question`、等待 `resolve` 或超时，超时后写拒绝响应、发 `session/cancel`、回调 `on_permission_timeout`。任务数由 `pending_max` 限制，不无限起任务。
- **`notify_lead` 协程**：只做「读 lead 状态 → 渲染 → 写 `session/prompt` 帧」三类短动作；不等 lead 轮次结束，不持会话 `turn_lock` 超过一次写帧，不在客户端排队。
- **锁顺序**：`turn_lock` → `write_lock`；反方向不允许。`write_lock` 内不等待 `turn_lock`，避免「提交等写、写等轮次」的环。会话表、轮次表与待决策表是纯内存字典，事件循环单线程访问。
- **回调预算**：`on_permission`、`on_round_finished`、`on_session_closed` 都在事件循环线程同步执行，各应在 100 ms 内返回；不得 `await`、不得 `sleep`、不得做长等待。回调抛异常只记日志，不阻塞 reader；`on_permission` 异常按 `None`（升级）处理，不自动放行。
- **不变量**：`sessions` 里所有 `READY` / `BUSY` 的 worker session 必须有唯一 `agent_id`；`round_registry` 里的 `RoundRecord` 最多对应一个 session；待决策记录的回答与宿主响应写出一致；lead 注入最多一个在飞。

## 7. 接口规格

约定：`meta` 是 top_design 5.3 的 `RequestMeta`；写接口在成功改变状态后写审计，失败由调用方按自己的层记录。异步接口失败抛 `AcpError`，`Ack` 型接口把错误放进 `Ack.error`。除注明外，`SessionId` 都只表示 worker session；lead session 只由宿主提供并按 `notify_lead` 使用。

### 7.1 worker_profiles

```python
def worker_profiles() -> tuple[WorkerProfile, ...]
```

输入参数：无。

返回：`tuple[WorkerProfile, ...]`，按 `name` 升序；宿主目录为空时返回空元组。

错误：`AcpError`，`unavailable`（目录适配器不可用或读取失败）、`internal`。

备注：只读；按 `profile_cache_ttl_s` 缓存，缓存过期后重新读取；不写 profile、不登记 session、不写 SQLite；返回的 `WorkerProfile` 只用于展示、lead 选人与调度核心校验，不解释其 `tools` / `permissions` 语义。

### 7.2 new_worker_session

```python
async def new_worker_session(agent_id: AgentId, profile: ProfileName,
                             meta: RequestMeta) -> SessionHandle
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | hub 分配的 worker session 逻辑名，写入 MCP shim 身份 | 无 |
| `profile` | `ProfileName` | 宿主预定义的 worker profile 名 | 无 |
| `meta` | `RequestMeta` | 追踪号、调用方；`actor` 应为 `hub` | 无 |

返回：`SessionHandle`，`session_id` 来自宿主，`agent_id` 回填调用值，`capabilities` 为宿主返回的会话能力；会话状态为 `READY`。

错误：`AcpError`，`invalid_argument`（`agent_id` / `profile` 格式非法）、`not_found`（profile 不在宿主目录）、`conflict`（同一 `agent_id` 仍在活动状态）、`unavailable`（宿主入口不可用、宿主拒绝创建、不支持注入 MCP 配置、等待超时）、`internal`。

幂等：不按 `client_request_id` 去重；同一 `agent_id` 已有活动 session 时返回 `conflict`，不重复创建。是否要复用同 profile 空闲 session 由调度核心先查注册表，客户端不替代这个决策。

备注：调用前应确认 `profile` 在 `worker_profiles()` 中；请求只带 profile 名、MCP shim 配置与 `agent_id`，不传 `command` / `args` / `cwd` / `env`，不管理进程号；不创建 lead session，不写注册表与任务账本；成功后调度核心再决定是否 `register` / `occupy`。

### 7.3 prompt

```python
async def prompt(session: SessionId, text: str, meta: RequestMeta,
                 task_id: TaskId | None = None,
                 timeout_s: int | None = None) -> PromptTicket
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session` | `SessionId` | 目标 worker session | 无 |
| `text` | `str` | 调度核心组装的任务正文，≤ `prompt_text_max` | 无 |
| `meta` | `RequestMeta` | 追踪号、调用方；`actor` 应为 `hub` | 无 |
| `task_id` | `TaskId \| None` | 绑定的任务号；本期调度核心必传 | `None` |
| `timeout_s` | `int \| None` | 建议轮次截止秒数，1..86400；写入票据 `deadline_at` | `None` |

返回：`PromptTicket`，字段与 top_design 5.30 一致（`round_id`、`task_id`、`session_id`、提交时间、`deadline_at`）；**提交成功不等于轮次完成**，结果走 `on_round_finished`。

错误：`AcpError`，`invalid_argument`（正文为空或超限、`timeout_s` 越界、`task_id` 非正整数、目标不是 worker session）、`not_found`（worker session 不存在或已过期）、`conflict`（该会话已有轮次）、`unavailable`（会话已断、宿主入口不可用、写入超时）、`internal`。

幂等：否。同一 worker session 前一轮结束后再调就是新轮次；`client_request_id` 不参与去重。

备注：只用于 worker session；不用于 lead session，lead 注入走 `notify_lead`。抢到 `turn_lock` 后写 `session/prompt`，`asyncio.wait_for` 只包住写入与写出；不等待轮次，轮次响应由 reader 按 `request_id` 找到 `RoundRecord` 并触发 `on_round_finished`。`timeout_s` 为空时取 `turn_timeout_s`，只写进 `deadline_at`，客户端不在这里计时；`task_id = None` 见 5.4。

### 7.4 cancel

```python
async def cancel(session: SessionId, reason: str, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session` | `SessionId` | 要中断的 worker session | 无 |
| `reason` | `str` | 取消原因，≤ 512 B，进审计 | 无 |
| `meta` | `RequestMeta` | 追踪号、调用方；`actor` 应为 `hub` | `无` |

返回：`Ack(ok = true)` 表示 `session/cancel` 通知已发出（或该会话本就没有在飞轮次）；`cancel_wait_s` 内收到轮次收尾则为已知停止，否则只保证通知发出并记日志。

错误：`AcpError`（以 `Ack.error` 返回），`invalid_argument`（原因为空或超长、目标不是 worker session）、`not_found`（worker session 不存在）、`unavailable`（宿主入口或写入不可用）、`internal`。

幂等：是。重复调用返回成功；会话空闲时不重复发帧，只记日志。

备注：只发 `session/cancel`，不发 `session/close`；不停止 runtime 进程，不关闭 lead session；不自行触发 `on_round_finished`，轮次收尾仍由 reader 走正常路径。任务取消与释放 worker 由调度核心负责。

### 7.5 close

```python
async def close(session: SessionId, reason: str, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session` | `SessionId` | 要关闭的 worker session | 无 |
| `reason` | `str` | 关闭原因，≤ 512 B | 无 |
| `meta` | `RequestMeta` | 追踪号、调用方；`actor` 应为 `hub` | 无 |

返回：`Ack(ok = true)`，表示该 worker session 已进入 `CLOSED`，本地轮次、待决策与授权已清理。

错误：`AcpError`（以 `Ack.error` 返回），`invalid_argument`（原因超长或目标不是 worker session）、`not_found`（从未存在或墓碑已过期）、`unavailable`（宿主入口不可用或 `session/close` 写出失败；本地清理仍完成）、`internal`。

幂等：是。`CLOSED` 状态在 `session_tombstone_s` 内重复 `close` 返回成功；墓碑过期后返回 `not_found`。

备注：只关闭 worker session；不停止 runtime 进程，不关闭 runtime 入口，不关闭 lead session；不写注册表与任务账本。宿主不支持 `session/close` 时跳过该帧并按能力降级记日志，本地清理照做。宿主主动关闭/丢失走 `on_session_closed`，不经过 `close`。

### 7.6 resolve

```python
async def resolve(question_id: QuestionId, decision: PermissionDecision, text: str,
                  source: DecisionSource, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 要回答的待决策编号 | 无 |
| `decision` | `PermissionDecision` | `allow_once` 本次放行、`allow_always` 本会话放行或 `reject` | 无 |
| `text` | `str` | 权限请求时是理由；elicitation 时是答案正文，≤ 4 KiB | 无 |
| `source` | `DecisionSource` | 只接受 `lead` / `user` | 无 |
| `meta` | `RequestMeta` | 追踪号、调用方；`actor` 必须是 `lead` | 无 |

返回：`Ack(ok = true)`，表示答案已回填到待决策记录并写回宿主。

错误：`not_found`（问题不存在或已清理）、`conflict`（问题已答、已超时或已随 session 关闭作废）、`invalid_argument`（决定不在选项内、`text` 超长、`source` 不是 `lead` / `user`，或 elicitation 传了 `allow_always`）、`denied`（`meta.actor` 不是 `lead`）、`unavailable`（宿主入口或 session 写入不可用；问题保持 `OPEN` 可重试）、`internal`。

幂等：不由客户端按答案内容做幂等。问题一旦 `ANSWERED`、`TIMED_OUT` 或作废，任何再次提交都返回 `conflict`；只有问题仍 `OPEN` 且上次写宿主失败返回 `unavailable` 时允许重试。同一 `(actor, client_request_id)` 的重复请求由 MCP 工具面按 C5 短路返回首次结果，不返回 `timeout`。

备注：`DecisionAnswer.text` 原样传入，客户端只做长度校验与摘要，不解释内容；对 elicitation，`allow_once` 表示提供答案，`reject` 表示拒绝提供，`allow_always` 不适用。`allow_always` 在宿主未提供该选项时降级为 `allow_once` 并记日志，宿主提供时记入会话授权。`resolve` 是 `async`，因为要写回宿主响应并等待写出。

### 7.7 pending

```python
def pending(task_id: TaskId | None = None) -> PendingPage
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId \| None` | 只看某任务的待决策；空表示全部 | `None` |

返回：`PendingPage`，按 `expires_at` 升序；每条含 `PendingQuestion` 的 `kind`、`permission` / `elicitation` 与 `remaining_s`。

错误：无；`task_id` 无匹配时返回空页，不返回 `not_found`；非正整数由 MCP 工具面在调用前校验。

幂等：天然幂等，只读。

备注：只返回 `OPEN` 记录；不返回已答、超时或随 session 关闭作废的记录；不搬运 worker 的自由文本，权限与 elicitation 只给结构化字段与剩余秒数；不写审计（MCP 工具面记录 `ask.pending` 的调用侧）。

### 7.8 notify_lead

```python
async def notify_lead(notice: LeadNotice, meta: RequestMeta) -> LeadDelivery
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `notice.user_task_id` | `UserTaskId` | 触发所属用户任务 | 无 |
| `notice.task_id` | `TaskId` | 触发所属 worker 子任务 | 无 |
| `notice.kind` | `LeadTriggerKind` | `task_done` / `task_failed` / `task_cancelled` / `awaiting_decision` | 无 |
| `notice.task_state` | `TaskState` | worker 子任务当前状态 | 无 |
| `notice.request` | `str` | 用户任务完整原文，不摘要、不截断 | 无 |
| `notice.result` | `TaskResult \| None` | `task_state = done` 时的结果，其余为 `None` | `None` |
| `notice.reason` | `str \| None` | 失败或取消原因 | `None` |
| `notice.at` | `Timestamp` | 生成时间 | 无 |
| `meta` | `RequestMeta` | 追踪号、调用方；`actor` 应为 `hub` | 无 |

返回：`LeadDelivery`，见 top_design 5.26：`status` 为 `delivered` / `conflict` / `unavailable`，带被注入的 lead `session_id`（不可用时按类型取 `None`）、可选 `error` 与 `at`。

错误：`AcpError`，`invalid_argument`（`notice` 字段缺失或 `kind` 非法）、`internal`；`conflict` / `unavailable` 不抛异常，用 `LeadDelivery.status` 返回。

幂等：不按通知内容去重；每次调用尝试一次注入。`delivered` 后由调度核心调用 `mark_lead_trigger_delivered`，同一触发不应重复调用；`conflict` / `unavailable` 时调度核心保留触发并重试。

备注：只对宿主提供的已有 lead session 发 `session/prompt`；不调用 `session/new`、`session/close`、`session/cancel`；不排队、不写收件箱、不写通知计数、不写 `lead_triggers`；正文按 5.10 渲染，完整用户任务原文不截断。lead 注入轮次不回调 `on_round_finished`。

### 7.9 on_permission

```python
def on_permission(session: SessionId, ask: PermissionAsk) -> PermissionDecision | None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session` | `SessionId` | 发起请求的 worker session | 无 |
| `ask.question_id` | `QuestionId` | 问题编号，`q-{n}` | 无 |
| `ask.task_id` | `TaskId` | 关联任务 | 无 |
| `ask.agent_id` | `AgentId` | 发起请求的 worker | 无 |
| `ask.tool` | `str` | 工具名，≤ 128 B | 无 |
| `ask.command` | `str \| None` | 命令，≤ 2 KiB，非执行类为 `None` | `None` |
| `ask.paths` | `tuple[str, ...]` | 涉及路径，≤ 16 项 | `()` |
| `ask.options` | `tuple[PermissionDecision, ...]` | 宿主提供的答案集合，≤ 8 个 | 无 |
| `ask.expires_at` | `Timestamp` | 超时点 | 无 |

返回：`PermissionDecision` 表示按规则档当场裁决（审计 `decision_source = rule`）；`None` 表示需要升级为待决策。返回的决定必须出现在 `ask.options` 中，否则按 `None` 处理并记 WARN。

错误：没有错误通道；抛异常、超时或返回非法值都按 `None` 处理并记日志，不自动放行。

幂等：每个入站权限请求只调一次；重复调用属于实现缺陷，客户端只处理第一次。

备注：这是装配层注入、由 hub 权限配置实现的回调，不是调度核心的方法；客户端在 `handle_permission` 的判档阶段调用它。回调在事件循环线程同步执行，不占 `turn_lock`，不能同步调用 `resolve`（会自锁）；要立即答复就返回决定，要异步就返回 `None`。elicitation 不走本回调，只由配置做硬性拒绝与上限检查。

### 7.10 on_round_finished

```python
def on_round_finished(task_id: TaskId, outcome: RoundOutcome) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 轮次所属任务 | 无 |
| `outcome.task_id` | `TaskId` | 与 `task_id` 一致 | 无 |
| `outcome.stop_reason` | `StopReason` | 结束原因，见 top_design 4.7 | 无 |
| `outcome.error` | `ErrorEnvelope \| None` | 失败详情 | `None` |
| `outcome.round_id` | `RoundId \| None` | 轮次号，调度核心据此去重 | `None` |
| `outcome.session_id` | `SessionId \| None` | 轮次所在 worker session | `None` |
| `outcome.trace_id` | `TraceId \| None` | 本次轮次的追踪号 | `None` |
| `outcome.finished_at` | `Timestamp \| None` | 轮次结束时间 | `None` |

返回：无；这是客户端对调度核心的出站回调，调度核心的签名见 top_design 6.2。

错误：没有错误通道；回调抛异常只记日志，不能让 reader 协程退出。

幂等：客户端保证每个 `round_id` 只调一次；调度核心再按 `round_id` 丢弃迟到回调。轮次结束不等于任务完成；任务后续状态与结果由调度核心决定。

备注：调用前已释放该会话的 `turn_lock` 并删除 `RoundRecord`；回调在事件循环线程同步执行，不得 `await`、不得 `sleep`。lead 注入轮次不调用本回调；会话丢失时也不调用本回调，由 `on_session_closed` 统一通知调度核心。

### 7.11 on_session_closed

```python
def on_session_closed(agent_id: AgentId, session_id: SessionId, reason: str) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 被关闭/丢失的 worker session 逻辑名 | 无 |
| `session_id` | `SessionId` | 宿主中的会话号 | 无 |
| `reason` | `str` | 宿主给出的关闭/丢失原因，≤ 512 B | 无 |

返回：无；这是客户端对调度核心的出站回调，调度核心的签名见 top_design 6.2。

错误：没有错误通道；回调抛异常只记日志，不能让 reader 协程退出。

幂等：每个 session 的丢失事件只回调一次；hub 主动 `close` 不触发，连接断开时每个仍活动的 worker session 各触发一次。重复报告由调度核心按 `agent_id` / `session_id` 去重。

备注：调用前客户端已把记录置 `LOST`、丢弃在飞轮次、清理该会话的待决策与会话授权；不调用 `on_round_finished`。调度核心据此把 worker 置 `offline`，若仍持有活动任务则置 `failed` 并写 lead 触发；客户端不自动重建 session，改派由 lead 决定。

## 8. 调用时序

画图与说明的规则：

- 参与者取自第 3 节的函数与资源；参与本次调用的元素一个都不能省。
- 每张图先写「过程 / 调用方 / 输入 / 输出」，再画图，再给编号步骤；步骤编号与图中 `autonumber` 一一对应，`Note` 不占编号。
- 每一步写清：输入来自前面哪一步的产出、对输入做了什么、产出什么；第 1 步先定义调用方与请求。
- 图只画成功路径与四档/分支的正常路径；参数非法、状态不允许、断连等错误写在 5.8、7 与 9，不塞进每张图。8.9 的 `alt` 表达 `delivered` / `conflict` / `unavailable` 的正常返回分支；8.10 的 `alt` 是四档分类本身。

### 8.1 worker_profiles

过程：读取宿主只读的 worker profile 目录；调用方：MCP 工具面（`agent.list`）与调度核心；输入：无；输出：`tuple[WorkerProfile, ...]`。

```mermaid
sequenceDiagram
    autonumber
    participant MCP as MCP 工具面
    participant SCH as 调度核心
    participant WP as worker_profiles
    participant DIR as profile 目录适配器
    participant CACHE as ProfileCache

    MCP->>WP: worker_profiles()
    WP->>CACHE: 读取缓存（含 TTL）
    CACHE-->>WP: 缓存有效 / 过期
    WP->>DIR: 读取只读 profile 目录
    DIR-->>WP: WorkerProfile 列表
    WP->>CACHE: 写入 profile 列表与 loaded_at
    CACHE-->>WP: 已缓存
    WP-->>MCP: tuple[WorkerProfile, ...]
    SCH->>WP: worker_profiles()
    WP-->>SCH: tuple[WorkerProfile, ...]
```

1. MCP 工具面为 `agent.list` 调 `worker_profiles()`；无请求参数。
2. `worker_profiles` 先读 `ProfileCache`，输入是 `AcpConfig.profile_cache_ttl_s`，输出缓存是否有效。
3. `ProfileCache` 返回有效或过期；过期时需要重新读取目录。
4. `worker_profiles` 调宿主注入的只读 profile 目录适配器，输入为空。
5. 目录适配器返回 `WorkerProfile` 列表，字段为 `name`、`capabilities`、`tools`、`permissions`。
6. `worker_profiles` 把列表与 `loaded_at` 写入 `ProfileCache`。
7. `ProfileCache` 确认已缓存，后续在 TTL 内复用。
8. `worker_profiles` 把 `tuple[WorkerProfile, ...]` 返回 MCP 工具面，供 `AgentPage.profiles` 使用。
9. 调度核心随后以同样方式调用 `worker_profiles()`，用于校验 profile 目标与能力覆盖。
10. `worker_profiles` 命中缓存并返回同一 `tuple[WorkerProfile, ...]`，不重复读目录。

### 8.2 initialize 握手

过程：客户端启动时连接宿主多会话入口并握手；调用方：装配层；输入：注入的宿主入口、lead `SessionHandle`、profile 目录适配器；输出：可用的 `HostConnection` 与 `HostCapabilities`。

```mermaid
sequenceDiagram
    autonumber
    participant ASM as 装配层
    participant HS as initialize 握手
    participant CONN as HostConnection
    participant HOST as runtime 宿主入口
    participant SESS as sessions 表
    participant AUD as 审计日志

    ASM->>HS: start() 并注入宿主入口、lead SessionHandle、profile 目录
    HS->>CONN: 建立连接并启动 reader 分发
    CONN->>HOST: initialize(protocolVersion=1, clientCapabilities)
    HOST-->>CONN: initialize result（agentCapabilities）
    CONN-->>HS: 宿主能力
    HS->>HS: 归一化 HostCapabilities 与 degraded
    HS->>SESS: 登记 LeadSessionRecord（宿主已有 lead session）
    SESS-->>HS: 已登记
    HS->>AUD: emit(acp.initialize)
    HS-->>ASM: 握手完成 / AcpError(unavailable)
```

1. 装配层调用客户端 `start`，输入是注入的宿主多会话入口、已有 lead `SessionHandle`、只读 profile 目录适配器与权限配置。
2. `initialize` 握手让 `HostConnection` 建立连接并启动 reader 分发，输入是宿主入口适配器。
3. `HostConnection` 向 runtime 宿主入口发 `initialize`，请求带 `protocolVersion = 1`、`clientCapabilities`（不读写文件、不开终端）与 `clientInfo`。
4. 宿主返回 `initialize result`，含 `agentCapabilities` 与协议版本。
5. `HostConnection` 把宿主能力交回 `initialize` 握手。
6. `initialize` 把宿主能力归一化为 `HostCapabilities`，逐项算出 `degraded` 并写日志。
7. `initialize` 把宿主提供的 lead session 登记为 `LeadSessionRecord`，供 `notify_lead` 使用；不调用 `session/new`。
8. `sessions` 表确认 lead 记录已登记。
9. `initialize` 向审计日志投递 `acp.initialize`，`args` 含协议版本、`clientCapabilities` 摘要与 `degraded`，不含密钥。
10. `initialize` 把握手结果返回装配层；失败时返回 `AcpError(unavailable)` 并按装配层错误处理退出。

### 8.3 new_worker_session

过程：按 profile 请求宿主创建 worker session；调用方：调度核心；输入：`AgentId`、`ProfileName`、`RequestMeta`；输出：`SessionHandle`。

```mermaid
sequenceDiagram
    autonumber
    participant SCH as 调度核心
    participant NWS as new_worker_session
    participant DIR as profile 目录适配器
    participant SESS as sessions 表
    participant CONN as HostConnection
    participant HOST as runtime 宿主入口
    participant AUD as 审计日志

    SCH->>NWS: await new_worker_session(agent_id, profile, meta)
    NWS->>DIR: 读取 profile 并校验存在
    DIR-->>NWS: WorkerProfile
    NWS->>SESS: 检查 agent_id 是否已有活动 session，建 CREATING 记录
    SESS-->>NWS: 允许创建 / conflict
    NWS->>CONN: session/new(profile, mcpServers=hub shim, agent_id)
    CONN->>HOST: session/new 请求
    HOST-->>CONN: session/new result（sessionId、capabilities）
    CONN-->>NWS: session/new result
    NWS->>SESS: 写 WorkerSessionRecord(READY, session_id, profile)
    SESS-->>NWS: 已登记
    NWS->>AUD: emit(acp.session_new)
    NWS-->>SCH: SessionHandle(session_id, agent_id, capabilities)
```

1. 调度核心把 `agent_id`、`profile` 与 `RequestMeta` 交给 `new_worker_session`；调用前已确认需要新 session（没有可复用同 profile 空闲 session）。
2. `new_worker_session` 通过只读适配器读取 profile，校验 `profile` 在宿主目录中，输出 `WorkerProfile`。
3. profile 目录适配器返回 `WorkerProfile`；不存在时返回 `not_found`，不继续。
4. `new_worker_session` 在 `sessions` 表检查 `agent_id` 是否已有 `CREATING` / `READY` / `BUSY` 记录，并建立 `CREATING` 记录；已有活动 session 时返回 `conflict`。
5. `sessions` 表返回允许创建或冲突；允许时保留步骤 4 建立的记录。
6. `new_worker_session` 调 `HostConnection` 发 `session/new`，请求只带 `profile`、`mcpServers`（hub shim 配置）与 `agent_id`，不带 `command` / `args` / `cwd` / `env`。
7. `HostConnection` 把 `session/new` 请求发到 runtime 宿主入口；宿主按 profile 创建 worker session。
8. 宿主返回 `session/new result`，含 `sessionId` 与会话能力；宿主决定工作目录、环境、工具与权限范围。
9. `HostConnection` 把结果交回 `new_worker_session`。
10. `new_worker_session` 把 `WorkerSessionRecord` 写为 `READY`，记录 `session_id`、`agent_id`、`profile` 与能力。
11. `sessions` 表确认记录已登记。
12. `new_worker_session` 向审计日志投递 `acp.session_new`，`args` 含 `profile`、`agent_id`、`session_id` 与 MCP shim 名称/角色，不含密钥。
13. `new_worker_session` 把 `SessionHandle` 返回调度核心；调度核心随后按自己的流程登记注册表并占用。

### 8.4 prompt

过程：向 worker session 提交一轮派活；调用方：调度核心；输入：`SessionId`、正文、`task_id`、`timeout_s`、`RequestMeta`；输出：`PromptTicket`。

```mermaid
sequenceDiagram
    autonumber
    participant SCH as 调度核心
    participant PR as prompt
    participant SESS as sessions 表
    participant TL as turn 锁
    participant ROUNDS as round_registry
    participant CONN as HostConnection
    participant HOST as runtime 宿主入口
    participant AUD as 审计日志

    SCH->>PR: await prompt(session, text, meta, task_id, timeout_s)
    PR->>SESS: 读 WorkerSessionRecord
    SESS-->>PR: state=READY
    PR->>TL: acquire(session)
    TL-->>PR: acquired / conflict
    PR->>ROUNDS: 建 RoundRecord(round_id, task_id, session_id, trace_id, deadline_at)
    ROUNDS-->>PR: RoundRecord
    PR->>CONN: session/prompt 帧（id, text）
    CONN->>HOST: session/prompt 请求
    PR->>AUD: emit(acp.prompt.submit)
    PR-->>SCH: PromptTicket(round_id, task_id, session_id, deadline_at)
```

1. 调度核心把 worker `session`、由它组装的任务正文、`task_id`、`timeout_s` 与 `RequestMeta` 交给 `prompt`。
2. `prompt` 按 `session` 读 `sessions` 表，确认 worker session 存在且未关闭或丢失；非 worker 目标返回 `invalid_argument`。
3. `sessions` 表返回 `WorkerSessionRecord`，状态为 `READY`。
4. `prompt` 以非阻塞方式尝试获取该会话的 `turn_lock`，输入是 `session`。
5. `turn_lock` 返回 `acquired` 或 `conflict`；已有轮次时 `prompt` 返回 `AcpError(conflict)`，不排队。
6. `prompt` 在 `round_registry` 建 `RoundRecord`，记 `round_id`、`task_id`、`session_id`、`trace_id`、`request_id`、提交时间、`deadline_at` 与 `finished` Future。
7. `round_registry` 返回新建的 `RoundRecord`，此后 reader 按 `request_id` 找回它。
8. `prompt` 把 `session/prompt` 帧交给 `HostConnection`，正文已按 `prompt_text_max` 校验。
9. `HostConnection` 把 `session/prompt` 请求发到 runtime 宿主入口的该 worker session。
10. `prompt` 向审计日志投递 `acp.prompt.submit`，`args` 含 `round_id`、`task_id`、`session_id`、`text_hash`、`text_len` 与 `timeout_s`，不含正文。
11. `prompt` 把 `PromptTicket` 返回调度核心；此时轮次可能刚开始，结果走 8.12 的 `on_round_finished`。

### 8.5 cancel

过程：中断一个 worker session 的在飞轮次；调用方：调度核心；输入：`SessionId`、原因、`RequestMeta`；输出：`Ack`。

```mermaid
sequenceDiagram
    autonumber
    participant SCH as 调度核心
    participant CA as cancel
    participant SESS as sessions 表
    participant ROUNDS as round_registry
    participant CONN as HostConnection
    participant HOST as runtime 宿主入口
    participant AUD as 审计日志

    SCH->>CA: await cancel(session, reason, meta)
    CA->>SESS: 读 WorkerSessionRecord
    SESS-->>CA: state=BUSY
    CA->>ROUNDS: 取在飞 RoundRecord
    ROUNDS-->>CA: RoundRecord 或空
    CA->>CONN: session/cancel 通知（无 id）
    CONN->>HOST: session/cancel 通知
    CA->>AUD: emit(acp.cancel)
    HOST-->>CONN: session/prompt 响应（stopReason=cancelled）
    CONN->>ROUNDS: 完成 RoundRecord.finished
    ROUNDS-->>CA: RoundOutcome(cancelled) 或宽限到点
    CA-->>SCH: Ack（已发通知；空轮次幂等成功）
```

1. 调度核心把 worker `session`、取消原因与 `RequestMeta` 交给 `cancel`。
2. `cancel` 按 `session` 读取 `sessions` 表，确认该 worker session 仍在。
3. `sessions` 表返回 `WorkerSessionRecord`，状态为 `BUSY`。
4. `cancel` 从 `round_registry` 取该会话在飞的 `RoundRecord`，输入是 `session`。
5. `round_registry` 返回 `RoundRecord`；没有在飞轮次时返回空，`cancel` 按幂等成功处理且不写帧。
6. `cancel` 把 `session/cancel` 通知交给 `HostConnection`（通知没有 `id`），输入是 `session` 与原因。
7. `HostConnection` 把 `session/cancel` 通知发给 runtime 宿主入口。
8. `cancel` 向审计日志投递 `acp.cancel`：`args` 含 `session_id`、`task_id`、`reason` 与是否在飞，不含正文。
9. 宿主让 worker 收尾，把 `session/prompt` 响应写回，`stopReason = cancelled`。
10. `HostConnection` 的 reader 收到响应，完成对应 `RoundRecord.finished`，交出 `RoundOutcome(cancelled)`。
11. `round_registry` 把 `RoundOutcome` 交给等待中的 `cancel`；随后 8.12 仍会产生一次 `on_round_finished`，`cancel` 不重复触发。
12. `cancel` 在 `cancel_wait_s` 内等到结果就把 `Ack` 返回调度核心；宽限到点也返回 `Ack(ok = true)`，只记日志。

### 8.6 close

过程：关闭一个 worker session 并回收客户端本地资源；调用方：调度核心；输入：`SessionId`、原因、`RequestMeta`；输出：`Ack`。

```mermaid
sequenceDiagram
    autonumber
    participant SCH as 调度核心
    participant CL as close
    participant SESS as sessions 表
    participant ROUNDS as round_registry
    participant PQ as pending_questions 表
    participant AUTH as 会话授权表
    participant CONN as HostConnection
    participant HOST as runtime 宿主入口
    participant AUD as 审计日志

    SCH->>CL: await close(session, reason, meta)
    CL->>SESS: 读记录并置 CLOSING
    SESS-->>CL: WorkerSessionRecord
    CL->>ROUNDS: 取在飞 RoundRecord
    ROUNDS-->>CL: RoundRecord 或空
    CL->>CONN: session/cancel（若有在飞轮次）
    CONN->>HOST: session/cancel 通知
    CL->>PQ: 清理该会话待决策（置 SESSION_CLOSED）
    PQ-->>CL: 已清理
    CL->>AUTH: 清空该会话 allow_always
    AUTH-->>CL: 已清空
    CL->>CONN: session/close 请求
    CONN->>HOST: session/close 请求
    HOST-->>CONN: session/close 响应（不支持时跳过）
    CL->>SESS: 写 CLOSED 并保留墓碑
    SESS-->>CL: 已更新
    CL->>AUD: emit(acp.close)
    CL-->>SCH: Ack
```

1. 调度核心把 worker `session`、关闭原因与 `RequestMeta` 交给 `close`；目标不是 worker session 时返回 `invalid_argument`。
2. `close` 读取 `sessions` 表并把该记录置为 `CLOSING`，阻止新的 `prompt`。
3. `sessions` 表返回被置位的 `WorkerSessionRecord`，含 `agent_id`、`profile` 与在飞轮次信息。
4. `close` 从 `round_registry` 取该会话的在飞 `RoundRecord`，准备取消。
5. `round_registry` 返回轮次列表或空；没有在飞轮次时继续清理。
6. `close` 调 `HostConnection` 向该会话发 `session/cancel`，输入是会话与关闭原因。
7. `HostConnection` 把 `session/cancel` 通知发给 runtime 宿主入口。
8. `close` 清理 `pending_questions` 表里该会话的 `OPEN` 记录，置为 `SESSION_CLOSED`，并取消对应的超时任务。
9. `pending_questions` 表确认已清理，记录数供审计。
10. `close` 清空该会话的 `allow_always` 授权。
11. 会话授权表确认已清空。
12. `close` 在宿主支持 `session/close` 时把关闭请求交给 `HostConnection`；不支持时跳过该帧。
13. `HostConnection` 把 `session/close` 发到 runtime 宿主入口。
14. 宿主返回 `session/close` 响应；不支持或宽限到点时继续本地收尾。
15. `close` 把 `WorkerSessionRecord` 置为 `CLOSED` 并保留 `session_tombstone_s` 墓碑，同时丢弃已取消的在飞轮次。
16. `sessions` 表确认已更新。
17. `close` 向审计日志投递 `acp.close`：`args` 含会话号、原因、清理问题数与是否发送关闭帧；不写任务状态。
18. `close` 把 `Ack` 返回调度核心；`session/close` 写出失败时本地仍已清理，并在 `Ack.error` 带 `unavailable`。

### 8.7 resolve

过程：回答一条待决策并回填宿主；调用方：MCP 工具面（`ask.answer`）；输入：`question_id`、决定、文本、来源、`RequestMeta`；输出：`Ack`。

```mermaid
sequenceDiagram
    autonumber
    participant MCP as MCP 工具面
    participant RS as resolve
    participant PQ as pending_questions 表
    participant CONN as HostConnection
    participant HOST as runtime 宿主入口
    participant AUTH as 会话授权表
    participant AUD as 审计日志

    MCP->>RS: await resolve(question_id, decision, text, source, meta)
    RS->>PQ: 取 PendingQuestionRecord
    PQ-->>RS: 记录（OPEN / 终态）
    RS->>RS: 校验选项、文本、来源与会话状态
    alt OPEN 且规格合法
        RS->>CONN: 回填权限 / elicitation 响应
        CONN->>HOST: 响应发给发起请求的 worker session
        HOST-->>CONN: 已写出
        CONN-->>RS: 写出结果
        RS->>PQ: 记录 ANSWERED、decision、source、text_hash
        PQ-->>RS: 已记录
        RS->>AUTH: decision=allow_always 时记入会话授权
        AUTH-->>RS: 已记录
        RS->>AUD: emit(decision.question_decision)
        RS-->>MCP: Ack(ok=true)
    else 终态、选项非法或宿主不可用
        RS-->>MCP: Ack(error=conflict / invalid_argument / unavailable)
    end
```

1. MCP 工具面把 `question_id`、`decision`、`text`、`source` 与 `RequestMeta` 交给 `resolve`；`meta.actor` 不是 `lead` 时返回 `denied`。
2. `resolve` 从 `pending_questions` 表取对应记录，输入是 `question_id`。
3. `pending_questions` 表返回 `PendingQuestionRecord`；已超时、已答或已随 session 关闭作废的记录进入终态分支。
4. `resolve` 在本地校验决定是否在 `option_by_decision`、文本是否 ≤ 4 KiB、来源是否为 `lead` / `user`、会话是否仍可用。
5. 合法分支：`resolve` 把选中选项或 elicitation 答案交给 `HostConnection`，准备回填宿主响应。
6. `HostConnection` 把响应发送给发起请求的 worker session。
7. 宿主把响应写出结果返回 `HostConnection`。
8. `HostConnection` 把写出结果交回 `resolve`。
9. `resolve` 把记录置为 `ANSWERED`，写入 `decision`、`decision_source`、`text_hash`、`text_len` 与答复时间。
10. `pending_questions` 表确认已记录。
11. `resolve` 在 `decision = allow_always` 且宿主提供该选项时把授权记入会话授权表；`allow_always` 宿主未提供时已降级为 `allow_once`。
12. 会话授权表确认已记录。
13. `resolve` 向审计日志投递 `decision.question_decision`，`args` 含问题号、任务号、档位、决定、`decision_source`、理由摘要与剩余秒数。
14. `resolve` 把 `Ack(ok = true)` 返回 MCP 工具面。
15. 终态、选项非法、权限不足或宿主写入不可用的分支：`resolve` 把带对应错误码（`conflict` / `invalid_argument` / `denied` / `unavailable`）的 `Ack` 返回 MCP 工具面，不向宿主写响应，也不重复记录。

### 8.8 pending

过程：列出待决策清单；调用方：MCP 工具面（`ask.pending`）；输入：`TaskId` 或 `None`；输出：`PendingPage`。

```mermaid
sequenceDiagram
    autonumber
    participant MCP as MCP 工具面
    participant PD as pending
    participant PQ as pending_questions 表

    MCP->>PD: pending(task_id)
    PD->>PQ: 枚举 OPEN 记录（可按 task_id 过滤）
    PQ-->>PD: PendingQuestionRecord 列表与 expires_at
    PD->>PD: 计算 remaining_s，组装 PendingQuestion 与 PendingPage
    PD-->>MCP: PendingPage
```

1. MCP 工具面把可选的 `task_id` 交给 `pending`；此时任务是否存在由调用方决定是否校验。
2. `pending` 向 `pending_questions` 表枚举 `OPEN` 且匹配 `task_id` 的记录。
3. `pending_questions` 表返回 `PendingQuestionRecord` 列表与各自的 `expires_at`。
4. `pending` 计算每个问题的 `remaining_s = max(0, ceil((expires_at - now).total_seconds()))`，组装 `PendingQuestion` 与 `PendingPage`，按 `expires_at` 升序排列。
5. `pending` 把 `PendingPage` 返回 MCP 工具面。

### 8.9 notify_lead

过程：把一条 lead 触发注入宿主提供的已有 lead session；调用方：调度核心；输入：`LeadNotice`、`RequestMeta`；输出：`LeadDelivery`。

```mermaid
sequenceDiagram
    autonumber
    participant SCH as 调度核心
    participant NL as notify_lead
    participant SESS as sessions 表
    participant CONN as HostConnection
    participant HOST as runtime 宿主入口
    participant AUD as 审计日志

    SCH->>NL: await notify_lead(notice, meta)
    NL->>NL: render_lead_notice(notice)
    NL->>SESS: 读 LeadSessionRecord
    SESS-->>NL: lead 句柄与在飞状态
    alt lead 入口不可用或已有在飞注入
        NL-->>SCH: LeadDelivery(status=unavailable 或 conflict)
    else 可提交
        NL->>CONN: session/prompt（已有 lead session，仅此一次）
        CONN->>HOST: session/prompt 请求
        HOST-->>CONN: 接受 / 拒绝（conflict 或 unavailable）
        CONN-->>NL: 提交结果
        alt 宿主接受
            NL->>AUD: emit(lead.inject, delivered)
            NL-->>SCH: LeadDelivery(delivered, session_id, at)
        else 宿主拒绝
            NL->>AUD: emit(lead.inject, conflict 或 unavailable)
            NL-->>SCH: LeadDelivery(conflict 或 unavailable, error)
        end
    end
```

1. 调度核心把由 `UserTask`、`Task`、`TaskResult` 组装的 `LeadNotice` 与 `RequestMeta` 交给 `notify_lead`；客户端不组装通知正文。
2. `notify_lead` 调 `render_lead_notice`，按 5.10 把用户任务完整原文、任务结果、触发种类、状态、原因与时间渲染成 lead prompt 文本。
3. `notify_lead` 读取 `sessions` 表里的 `LeadSessionRecord`，获取宿主提供的 lead `SessionHandle` 与在飞状态。
4. `sessions` 表返回 lead 句柄与 `in_flight` 状态。
5. 若 lead 入口不可用或已有在飞注入，`notify_lead` 直接把 `LeadDelivery(status = unavailable / conflict)` 返回调度核心；不写帧、不排队。
6. 可提交分支：`notify_lead` 把 `session/prompt` 交给 `HostConnection`，目标固定为宿主提供的已有 lead session。
7. `HostConnection` 把 `session/prompt` 请求发到 runtime 宿主入口；宿主决定是否接受注入并与用户轮次排队。
8. 宿主返回接受或拒绝（忙/冲突返回 `conflict`，入口不可用返回 `unavailable`）。
9. `HostConnection` 把提交结果交回 `notify_lead`。
10. 宿主接受分支：`notify_lead` 向审计日志投递 `lead.inject`（`layer = lead`），`args` 含 `status = delivered`、会话号与触发标识，不含原文。
11. `notify_lead` 把 `LeadDelivery(delivered, session_id, at)` 返回调度核心；调度核心随后调用 `mark_lead_trigger_delivered`。
12. 宿主拒绝分支：`notify_lead` 向审计日志投递 `lead.inject`（`layer = lead`），`args` 含 `status = conflict / unavailable`。
13. `notify_lead` 把 `LeadDelivery(conflict / unavailable, error)` 返回调度核心；触发仍留在 `lead_triggers` 等待重试，客户端不排队。

### 8.10 on_permission

过程：处理一条权限请求或 elicitation，按四档判定，升级时登记待决策并调用 `track_question`；调用方：`HostConnection` 的入站分发；输入：原始 `session/request_permission` 或 elicitation；输出：直接回应或登记待决策。

```mermaid
sequenceDiagram
    autonumber
    participant CONN as HostConnection
    participant HP as handle_permission
    participant CLS as classify
    participant POL as on_permission 策略回调
    participant CFG as PermissionConfig
    participant PQ as pending_questions 表
    participant SCH as 调度核心
    participant AUD as 审计日志

    CONN->>HP: session/request_permission / elicitation（原始帧）
    HP->>HP: 清洗文本、归一化 PermissionAsk / ElicitationAsk、绑定 task_id / agent_id / session_id
    HP->>CLS: classify(ask)
    CLS->>POL: on_permission(session, ask)（elicitation 跳过）
    POL->>CFG: 读放行、硬性拒绝与升级档
    CFG-->>POL: 规则判定
    POL-->>CLS: PermissionDecision 或 None
    alt 规则档（放行 / 硬性拒绝）
        CLS-->>HP: ALLOW / DENY（decision_source=rule）
        HP->>CONN: 回填允许 / 拒绝 / decline 响应
        HP->>AUD: emit(decision.question_decision, rule)
    else 升级档（lead 自治 / 用户拍板）
        CLS-->>HP: ESCALATE(route=lead 或 user)
        HP->>PQ: 登记 PendingQuestionRecord(OPEN, expires_at)
        PQ-->>HP: question_id 已登记
        HP->>SCH: track_question(ask, task_id, agent_id, session_id, trace_id)
        SCH-->>HP: 已受理，调度核心写 awaiting_decision 触发
        Note over HP,PQ: 请求挂起，等待 resolve 或超时
    end
```

1. `HostConnection` 的入站分发把 `session/request_permission` 或 elicitation 交给 `handle_permission`。
2. `handle_permission` 清洗 worker 文本并归一化为 `PermissionAsk` 或 `ElicitationAsk`，绑定当前轮次的 `task_id`、`agent_id` 与 `session_id`；无轮次上下文时按拒绝处理。
3. `handle_permission` 调 `classify`，输入是归一化的问题与会话授权。
4. `classify` 调装配层注入的 `on_permission(session, ask)`；elicitation 跳过该回调，只做配置规则检查。
5. `on_permission` 从 `PermissionConfig` 读取放行规则、硬性拒绝项、`lead_autonomy`、`escalation` 与超时。
6. `PermissionConfig` 返回规则判定。
7. `on_permission` 把 `PermissionDecision` 或 `None` 返回 `classify`。
8. 规则档分支：`classify` 返回 `ALLOW` 或 `DENY`，档位为 `rule_allow` / `rule_deny`，`decision_source = rule`。
9. `handle_permission` 把允许、拒绝或 decline 响应写回 `HostConnection`，由它发给宿主。
10. `handle_permission` 向审计日志投递 `decision.question_decision`，写明档位、决定与 `decision_source = rule`。
11. 升级档分支：`classify` 返回 `ESCALATE`，按配置落 `lead_autonomy` 或 `user_decision`，`route` 记录在 `PendingQuestionRecord.tier`。
12. `handle_permission` 把待决策登记进 `pending_questions`，写 `OPEN`、`expires_at = created_at + timeout_s`、问题本体与选项映射。
13. `pending_questions` 表返回已登记的 `question_id`。
14. `handle_permission` 调调度核心 `track_question(ask, task_id, agent_id, session_id, trace_id)`，让调度核心写 `awaiting_decision` 触发。
15. 调度核心返回已受理；待决策留在表里，等待 8.7 的 `resolve` 或 8.11 的超时。

### 8.11 权限与 elicitation 超时

过程：待决策无人应答，按拒绝收敛并通知调度核心；调用方：超时任务；输入：到点的待决策记录；输出：拒绝响应、`session/cancel` 与 `on_permission_timeout` 回调。

```mermaid
sequenceDiagram
    autonumber
    participant PT as 超时任务
    participant PQ as pending_questions 表
    participant HP as handle_permission
    participant CONN as HostConnection
    participant HOST as runtime 宿主入口
    participant SCH as 调度核心
    participant AUD as 审计日志

    PT->>PQ: 到 expires_at，读取 OPEN 记录
    PQ-->>PT: PendingQuestionRecord
    PT->>HP: 触发超时处理
    HP->>PQ: 标记 TIMED_OUT（decision=reject，source=timeout）
    PQ-->>HP: 已标记
    HP->>CONN: 回填 reject / decline 响应
    CONN->>HOST: 响应发给发起请求的 worker session
    HP->>CONN: session/cancel 通知
    CONN->>HOST: session/cancel 通知
    HP->>SCH: on_permission_timeout(question_id)
    SCH-->>HP: 已受理，调度核心把任务置 blocked
    HP->>AUD: emit(decision.question_decision, timeout)
```

1. 超时任务在 `expires_at` 到点时读取 `pending_questions` 表中仍为 `OPEN` 的记录，输入是问题号。
2. `pending_questions` 表返回 `PendingQuestionRecord`；已被 `resolve` 置为 `ANSWERED` 的记录不会再触发超时。
3. 超时任务调 `handle_permission` 的收尾路径，输入是到点记录。
4. `handle_permission` 把记录标记为 `TIMED_OUT`，`decision = reject`（elicitation 等价于 `decline`），`decision_source = timeout`。
5. `pending_questions` 表确认已标记。
6. `handle_permission` 把拒绝/decline 响应交给 `HostConnection`，即先回绝对端。
7. `HostConnection` 把响应发给发起请求的 worker session。
8. `handle_permission` 把 `session/cancel` 通知交给 `HostConnection`，中断被该权限请求卡住的轮次。
9. `HostConnection` 把 `session/cancel` 通知发给 runtime 宿主入口。
10. `handle_permission` 回调调度核心 `on_permission_timeout(question_id)`；此时协议侧已完成拒绝与取消。
11. 调度核心返回已受理，并把任务置 `blocked`；`awaiting_decision` 触发已在 `track_question` 写入，超时不再重复写触发。
12. `handle_permission` 向审计日志投递 `decision.question_decision`，`decision_source = timeout`、`remaining_s = 0`，不含理由正文。

### 8.12 on_round_finished

过程：轮次响应到达后的收尾与回调；调用方：`HostConnection` 的 reader；输入：`request_id` 与 `stopReason`；输出：`RoundOutcome` 与一次 `on_round_finished`。

```mermaid
sequenceDiagram
    autonumber
    participant CONN as HostConnection reader
    participant SR as map_stop_reason
    participant ROUNDS as round_registry
    participant TL as turn 锁
    participant RF as on_round_finished
    participant SCH as 调度核心
    participant AUD as 审计日志

    CONN->>SR: map_stop_reason(stopReason)
    SR-->>CONN: StopReason + error
    CONN->>ROUNDS: 取并删除 RoundRecord（按 request_id）
    ROUNDS-->>CONN: RoundRecord(round_id, task_id, trace_id, session_id)
    CONN->>ROUNDS: 读取 update_count 与 tool_call_count
    ROUNDS-->>CONN: 本轮更新计数
    CONN->>TL: 释放该会话 turn 锁
    TL-->>CONN: released
    CONN->>RF: on_round_finished(task_id, RoundOutcome)
    RF->>SCH: scheduler.on_round_finished(task_id, outcome)
    SCH-->>RF: 同步返回
    RF->>AUD: emit(acp.prompt)
```

1. `HostConnection` 的 reader 收到 `session/prompt` 响应，把对端 `stopReason` 交给 `map_stop_reason`，要求映射成 top_design 4.7 的五值。
2. `map_stop_reason` 返回 `StopReason` 与可选 `ErrorEnvelope`；`max_turn_requests` 归一成 `max_turns`，`refusal` 归一成 `error` + `denied`。
3. reader 按 `request_id` 从 `round_registry` 取并删除对应 `RoundRecord`，输入是响应里的 `id`。
4. `round_registry` 返回 `RoundRecord`，含 `round_id`、`task_id`、`session_id` 与 `trace_id`；`id` 未知或轮次已被清理时丢弃并记日志。
5. reader 从 `RoundRecord` 读取本轮的 `update_count` 与 `tool_call_count`，用于审计汇总。
6. `RoundRecord` 返回更新计数；不保存任何更新正文。
7. reader 释放该会话的 `turn_lock`，让下一个 `prompt` 可以提交。
8. `turn_lock` 返回已释放，会话从 `BUSY` 回到 `READY`。
9. reader 调 `on_round_finished(task_id, RoundOutcome)`，带上 `stop_reason`、`error`、`round_id`、`session_id`、`trace_id` 与 `finished_at`。
10. `on_round_finished` 同步调用调度核心 `scheduler.on_round_finished(task_id, outcome)`，由调度核心按 `round_id` 去重并决定后续；轮次结束不等于任务完成。
11. 调度核心同步返回。
12. `on_round_finished` 向审计日志投递 `acp.prompt`，`args` 含 `round_id`、`task_id`、`session_id`、`stop_reason`、耗时、更新条数与工具调用计数，不含正文。

### 8.13 on_session_closed

过程：宿主报告 worker session 关闭或丢失后的清理与回调；调用方：`HostConnection` 的 reader；输入：宿主报告的 `session_id` 与原因；输出：一次 `on_session_closed`。

```mermaid
sequenceDiagram
    autonumber
    participant CONN as HostConnection reader
    participant OSC as on_session_closed
    participant SESS as sessions 表
    participant ROUNDS as round_registry
    participant PQ as pending_questions 表
    participant AUTH as 会话授权表
    participant SCH as 调度核心
    participant AUD as 审计日志

    CONN->>OSC: 宿主报告 worker session 关闭 / 丢失（session_id, reason）
    OSC->>SESS: 查记录并置 LOST
    SESS-->>OSC: WorkerSessionRecord(agent_id, profile, state)
    OSC->>ROUNDS: 丢弃在飞 RoundRecord（不调用 on_round_finished）
    ROUNDS-->>OSC: 已清理
    OSC->>PQ: 清理该会话待决策（置 SESSION_CLOSED）
    PQ-->>OSC: 已清理
    OSC->>AUTH: 清空该会话 allow_always
    AUTH-->>OSC: 已清空
    OSC->>SCH: on_session_closed(agent_id, session_id, reason)
    SCH-->>OSC: 同步返回（worker offline、活动任务 failed）
    OSC->>AUD: emit(acp.session_closed)
```

1. `HostConnection` 的 reader 收到宿主报告的 worker session 关闭/丢失事件，输入是 `session_id` 与原因。
2. `on_session_closed` 从 `sessions` 表查该 session 记录并置为 `LOST`；未知 session 号只记日志并返回。
3. `sessions` 表返回 `WorkerSessionRecord`，含 `agent_id`、`profile` 与状态。
4. `on_session_closed` 丢弃该会话在飞的 `RoundRecord`，**不调用 `on_round_finished`**，避免同一任务双路终态。
5. `round_registry` 返回已清理。
6. `on_session_closed` 清理 `pending_questions` 表里该会话的记录，置为 `SESSION_CLOSED`，并取消对应超时任务。
7. `pending_questions` 表返回已清理。
8. `on_session_closed` 清空该会话的 `allow_always` 授权。
9. 会话授权表返回已清空。
10. `on_session_closed` 同步调用调度核心 `scheduler.on_session_closed(agent_id, session_id, reason)`。
11. 调度核心同步返回；worker 置 `offline`，仍持有的活动任务置 `failed` 并写 lead 触发由调度核心完成。
12. `on_session_closed` 向审计日志投递 `acp.session_closed`，`args` 含 `agent_id`、`session_id`、原因与清理计数，不含宿主输出。

## 9. 处理流程

### 9.1 收帧与分发

```mermaid
flowchart TD
    A["HostConnection 读到一帧"] --> B{"JSON-RPC 2.0 信封合法且 ≤ line_max_bytes？"}
    B -- 否 --> B1["丢弃、坏帧计数、首次 1/10/100 写审计"]
    B -- 是 --> C{"是响应（有 id）？"}
    C -- 是 --> D{"id 命中 pending_futures？"}
    D -- 是 --> D1["完成对应请求 Future，唤醒等待方"]
    D -- 否 --> E{"是 session/prompt 响应？"}
    E -- 是 --> E1["按 request_id 找 RoundRecord，走轮次收尾（8.12）"]
    E -- 否 --> E2["记录未知 id，丢弃"]
    C -- 否 --> F{"是通知还是请求？"}
    F -- 通知 --> G{"方法类型？"}
    G -- session/update --> G1["按当前轮次计数，不保存内容"]
    G -- session 关闭 / 丢失 --> G2["走 on_session_closed 路径（8.13）"]
    G -- 其它 --> G3["忽略并计数"]
    F -- 请求 --> H{"方法类型？"}
    H -- session/request_permission / elicitation --> H1["交给权限处理（8.10）"]
    H -- 其它 --> H2["回 JSON-RPC -32601"]
    D1 --> R["继续读下一帧"]
    E1 --> R
    E2 --> R
    G1 --> R
    G2 --> R
    G3 --> R
    H1 --> R
    H2 --> R
    B1 --> R
```

失败出口有三类：坏帧与超限帧只丢弃并计数；未知 `id` 只记日志；未知方法回 JSON-RPC 错误但不关连接。真正的致命错误只有连接 IO 失败与宿主入口断开，走 5.9 的断连路径。

### 9.2 权限与 elicitation 四档

```mermaid
flowchart TD
    A["收到 session/request_permission / elicitation"] --> B["清洗 worker 文本，归一化为 PermissionAsk / ElicitationAsk，绑定 task_id / agent_id / session_id"]
    B --> C{"命中硬性拒绝或拒绝规则？"}
    C -- 是 --> D["回 reject / decline，审计 decision_source=rule"]
    C -- 否 --> E{"permission 且命中 allow_rules 或会话 allow_always？"}
    E -- 是 --> F["回 allow_once，审计 decision_source=rule"]
    E -- 否 --> G{"待决策已达 pending_max？"}
    G -- 是 --> H["按硬性拒绝回应，审计 pending_overflow"]
    G -- 否 --> I{"elicitation？"}
    I -- 是 --> J["升级为 kind=elicitation，按 lead_autonomy / user_decision 落档"]
    I -- 否 --> K{"escalation 与类别允许 lead 自治？"}
    K -- 是 --> L["升级为 kind=permission，落 lead_autonomy"]
    K -- 否 --> M["升级为 kind=permission，落 user_decision"]
    J --> N["分配 question_id，登记 PendingQuestionRecord(OPEN, expires_at)"]
    L --> N
    M --> N
    N --> O["调用调度核心 track_question，写 awaiting_decision 触发"]
    O --> P{"等待结果"}
    P -- resolve 同答案 --> Q["回填响应，审计 source=lead/user"]
    P -- resolve 不同答案 --> R["Ack 返回 conflict，问题不变"]
    P -- 到 expires_at --> S["标记 TIMED_OUT，回 reject/decline，发 session/cancel，回调 on_permission_timeout"]
    P -- 会话关闭/丢失 --> T["标记 SESSION_CLOSED，清理，不再回应"]
    D --> U["完成本请求"]
    F --> U
    H --> U
    Q --> U
    R --> U
    S --> U
    T --> U
```

`escalation = "deny"` 时直接走硬性拒绝；`user_direct` 时跳过 `lead_autonomy` 直接到 `user_decision`。权限与 elicitation 共用待决策表和超时，区别只在问题本体、答案形态与 `kind`。

### 9.3 worker session 生命周期

```mermaid
flowchart TD
    A["调度核心调 new_worker_session"] --> B["校验 profile 与 agent_id，建立 CREATING 记录"]
    B --> C{"宿主 session/new 成功？"}
    C -- 否 --> C1["移除 CREATING 记录，返回 unavailable 或 conflict"]
    C -- 是 --> D["写 READY 记录，返回 SessionHandle"]
    D --> E["调度核心登记注册表并占用"]
    E --> F["prompt 提交后 READY → BUSY"]
    F --> G{"轮次响应到达？"}
    G -- 是 --> H["释放轮次与 turn 锁，BUSY → READY"]
    H --> F
    D --> I["等待下一次派活或 close"]
    F --> I
    I --> J{"close 由 hub 发起？"}
    J -- 是 --> K["CLOSING → 发 session/close → CLOSED，保留墓碑"]
    J -- 否 --> L["宿主报告关闭/丢失或连接断开"]
    L --> M["LOST，清理待决策、授权、轮次，回调 on_session_closed"]
    K --> N["调度核心更新注册表与任务；不自动重建"]
    M --> N
```

## 10. 审计

客户端写 `layer = acp` 的协议帧、轮次与会话记录，`layer = decision` 的权限 / elicitation 决策记录；`notify_lead` 的注入事实写 `layer = lead` 的 `lead.inject`。prompt 正文与用户任务原文只留哈希与长度。

| 字段 | 取值 |
| --- | --- |
| `layer` | `acp`（协议帧、轮次、会话）、`decision`（权限 / elicitation 决策）或 `lead`（`notify_lead` 注入） |
| `kind` | `acp.initialize` / `acp.session_new` / `acp.prompt.submit` / `acp.prompt` / `acp.cancel` / `acp.close` / `acp.session_closed` / `acp.host_lost` / `acp.bad_frame`；`layer = decision` 的 `decision.question_decision`；`layer = lead` 的 `lead.inject` |
| `actor` | 发起方：`hub`、`lead` 或 worker 的逻辑名 |
| `target` | 接收方：worker session、lead session、宿主入口或 hub |
| `task_id` | 从 `RoundRecord` 或 `PendingQuestionRecord` 取；握手与会话级记录为 `None` |
| `user_task_id` | lead 注入记录取 `LeadNotice.user_task_id`；其余为 `None` |
| `trace_id` | `meta.trace_id`；轮次内所有记录共用同一个 |
| `direction` | `out`（hub 发） / `in`（宿主或 worker 发） / `internal` |
| `method` | ACP 方法名，如 `session/prompt`；内部动作写接口名 |
| `args_hash` | 规整化参数的 `sha256` |
| `args` | 脱敏后的参数，见下表 |
| `result` | `ok` / `error:<code>` / `denied` / `timeout` |
| `duration_ms` | 从收到或发出到结束的耗时 |

| kind | 触发 | `args` 里有什么 | 不写什么 |
| --- | --- | --- | --- |
| `acp.initialize` | `initialize` 成功或失败 | 协议版本、`clientCapabilities` 摘要、`degraded` 列表 | 密钥、环境变量值 |
| `acp.session_new` | `session/new` 成功或失败 | `profile`、`agent_id`、`session_id`、MCP shim 名称与角色、能力摘要 | 命令完整参数、密钥 |
| `acp.prompt.submit` | worker 轮次提交成功 | `round_id`、`task_id`、`session_id`、`text_hash`、`text_len`、`timeout_s` | prompt 正文 |
| `acp.prompt` | 轮次收尾并回调后一条 | `round_id`、`task_id`、`session_id`、`stop_reason`、更新条数、工具调用计数、耗时 | prompt 正文、每条更新内容 |
| `acp.cancel` | 实际发出 `session/cancel` 时一条；空闲幂等不写 | `session_id`、`task_id`、`reason`、是否在飞 | 正文 |
| `acp.close` | 关闭 worker session | `session_id`、`reason`、清理问题数、是否发送关闭帧 | 宿主进程细节 |
| `decision.question_decision`（`layer = decision`） | 每个权限/elicitation 最终决定一条 | `question_id`、`task_id`、问题类型、档位、`decision_source`、决定、文本摘要与长度、`remaining_s`、`pending_overflow` | 理由或答案全文 |
| `lead.inject`（`layer = lead`） | 每次 `notify_lead` 尝试一条 | `user_task_id`、`task_id`、`kind`、`status`、`session_id`、请求摘要与长度 | 用户任务原文、lead 注入正文、worker 原文 |
| `acp.session_closed` | 宿主报告 worker session 关闭/丢失 | `agent_id`、`session_id`、原因、清理计数 | 宿主输出 |
| `acp.host_lost` | 宿主入口连接断开 | 受影响 session 数、原因、恢复时间点不写 | 宿主输出、正文 |
| `acp.bad_frame` | 坏帧数首次达到 1、10、100 | 计数、最近原因、字节数 | 原始帧 |

规则：

- **成功改变状态才写**：握手、建会话、提交轮次、轮次收尾、取消、关闭、权限/elicitation 决定、lead 投递各写一条；失败由调用方按自己的层写，客户端只写协议层失败（握手失败、坏帧、宿主入口断开）。
- **权限决策必须完整**：升级问题必须有 `question_id`、任务号、档位、`decision_source`（`rule` / `lead` / `user` / `timeout`，只用 top_design 4.4 的值）、决定、理由摘要与 `remaining_s`；规则放行与硬性拒绝没有待决策记录，`question_id` 为 `None`，其余字段照样齐全。
- **prompt 正文不进审计**：只留 `sha256` 与字节数；需要看内容去任务结果里看。权限与 elicitation 的答复只留摘要与长度。
- **lead 注入只记投递事实**：`lead.inject` 记录 `delivered` / `conflict` / `unavailable`，不写用户任务原文与注入正文；调度核心写 `lead_triggers` 与投递状态，与这里的 `trace_id`、`task_id` 对得上。lead 轮次的最终响应单独记日志/审计，不改投递状态。
- **`session/update` 不逐条审计**：高频且体积大；按轮次汇总进 `acp.prompt`，本期本来也不保存更新内容。
- **不记录密钥与环境值**：MCP shim 配置只记名称与角色，不记凭据；worker 文本只作数据，不能进入审计正文以外的指令。
- **投递失败不回滚**：审计入队即返回；失败按审计日志自身的背压处理，客户端不重试、不改协议返回。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 帧与坏帧 | 一帧一个 JSON 对象、`\r\n` 与空行、超 `line_max_bytes` 帧、坏 JSON、缺 `jsonrpc`、未知 `id` 响应、通知与请求混排，都不影响后续请求；坏帧计数首次达到 1、10、100 各写一条审计 |
| 握手 | 协议版本 1 成功；宿主版本不符返回 `unavailable` 且不继续建会话；宿主能力缺省按不支持；每项降级都有日志与 `degraded` 项 |
| profile | 只读目录返回 `WorkerProfile`；TTL 内命中缓存；目录读取失败抛 `AcpError(unavailable)`；空目录返回空元组；hub 不写 profile、不登记 session |
| 建 worker session | `session/new` 只带 `profile`、`mcpServers` 与 `agent_id`，不含 `command` / `args` / `cwd` / `env`；返回 `SessionHandle`；`agent_id` 已有活动 session 返回 `conflict`；profile 不存在返回 `not_found`；宿主拒绝返回 `unavailable` 且不留 `CREATING` 记录 |
| 会话复用 | 同 profile 空闲 session 由调度核心复用时不调用 `new_worker_session`；客户端不因 profile 命中而隐含复用旧 session；`CLOSED` / `LOST` 记录不自动恢复 |
| 提交 | `prompt` 返回 `PromptTicket` 且不等待轮次；同一会话第二个 `prompt` 返回 `conflict`；不同会话可并行；正文 64 KiB 边界；写超时返回 `unavailable`；非 worker 目标返回 `invalid_argument` |
| 轮次回调 | 每个 `round_id` 只调一次 `on_round_finished`；先释放锁再回调；`round_id` / `session_id` / `trace_id` 齐全；迟到响应丢弃；lead 轮次不调 `on_round_finished` |
| stopReason | `end_turn` / `max_tokens` / `max_turns` / `cancelled` / `error` 五值正确；`max_turn_requests` 归一成 `max_turns`；`refusal` 归一成 `error` + `denied` |
| 更新接收 | `session/update` 只计数，不保存、不查询、不回调；未知变体只计数；审计仅在轮次收尾汇总条数，不含内容 |
| 取消 | 发 `session/cancel` 后在 `cancel_wait_s` 内等轮次收尾；空轮次幂等成功且不写帧；超时仍返回 `Ack(ok = true)`；不重复触发 `on_round_finished`；不关闭 session |
| 关闭 | `close` 顺序为置 `CLOSING` → 清理轮次/待决策/授权 → 发 `session/close`（不支持时跳过）→ `CLOSED`；不停止 runtime、不关闭 lead；墓碑期内重复 `close` 幂等，过期后 `not_found`；宿主主动关闭走 `on_session_closed` |
| 权限四档 | 规则放行、硬性拒绝、lead 自治、用户拍板各走通；硬性拒绝不能被配置放宽；`deny` / `user_direct` 模式正确；`on_permission` 异常或非法决定按升级处理，不自动放行 |
| 权限边界 | `question_id` 唯一且单调；第 `pending_max + 1` 条按硬性拒绝回应；`resolve` 选项不在集合内、文本超限、来源非法都返回 `invalid_argument`；elicitation 传 `allow_always` 返回 `invalid_argument` |
| 权限幂等 | 问题已答、已超时或 session 作废一律 `conflict`；同 `(actor, client_request_id)` 的重试由 MCP 工具面按 C5 返回首次结果；未知问题 `not_found`；写宿主失败保持 `OPEN` 并返回 `unavailable` |
| 权限超时 | 从升级起算 `timeout_s`；到点先回 reject/decline、再 `session/cancel`、再回调 `on_permission_timeout`；任务由调度核心置 `blocked`；不重复通知 |
| 待决策清单 | 只返回 `OPEN`；按 `expires_at` 升序；`remaining_s` 正确；按 `task_id` 过滤；未知任务返回空页；不返回已答、超时或作废记录 |
| 待决策登记 | 升级时先登记待决策再调 `track_question`；`ask.pending` 能看到；不直接调 `notify_lead`；待决策不写 SQLite |
| elicitation | 与权限共用表与超时；`kind = elicitation`；答案文本原样回填；schema 超限拒绝；审计只留摘要与长度；不经过 `on_permission` 的 `PermissionAsk` 入参 |
| lead 投递 | 只对已有 lead session 发 `session/prompt`，不调用 `session/new` / `session/close`；`delivered` / `conflict` / `unavailable` 三种状态；`conflict` 含 hub 在飞与宿主忙；不可用时 `session_id` 为空；不写收件箱、不排队、不去重 |
| lead 注入内容 | 渲染保留 `user_task_id`、`task_id`、`kind`、`task_state`、`reason` 并带完整用户任务原文；`result` 只在 `done` 时出现；原文不截断；等待决策的注入不带 `question_id` |
| 会话丢失 | 宿主报告关闭/丢失时标记 `LOST`、丢弃在飞轮次、清理待决策与授权、回调 `on_session_closed` 一次、不调 `on_round_finished`；hub 主动 `close` 不触发 |
| 断连 | 入口断开时所有活动 worker session 置 `LOST` 并逐个回调 `on_session_closed`，lead 置 `UNAVAILABLE`，后续写接口返回 `unavailable`；不自动重连 |
| 并发 | `prompt` 与 `cancel` / `close` 并行不死锁；reader 不被权限回调阻塞；写锁只包一次写出；回调 100 ms 内返回；`notify_lead` 不等 lead 轮次结束 |
| 审计 | 每次成功变更恰好一条；协议、轮次与会话记 `layer = acp`，权限 / elicitation 决策记 `layer = decision` 的 `decision.question_decision`，lead 注入记 `layer = lead` 的 `lead.inject`；prompt 与用户任务原文无正文；权限决策含档位、`decision_source`、决定与文本摘要；`trace_id` 与调用方一致 |
| 契约 | 8 个正接口与 3 个反向回调的签名、参数与第 7 节一致；`new_worker_session` / `prompt` / `notify_lead` 用 `LeadDelivery` 或 `AcpError` 返回；`Ack` 型接口用 `Ack.error`；错误码只来自 5.8；`meta` 贯穿 |

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 的部件或链路 | 本文对应 |
| --- | --- |
| ACP 客户端职责：连接多会话入口、读取 profile、按 profile 请求 worker session、派活、接入已有 lead session、回报调度核心 | 1、5.2、5.3、5.4、7.1–7.5、7.10、8.2–8.4 |
| runtime 宿主接入（ACP）：`session/new`、`session/prompt`、`session/cancel`、`session/close` 的方向与用途 | 2、5.1–5.5、7.2–7.5 |
| 一次用户任务链路中的 ACP 部分：worker 创建、派活、轮次收尾、lead 注入 | 5.3、5.4、5.10、7.2、7.3、7.8、8.3、8.4、8.9 |
| 权限与人工确认整节：四档、待决策升级、`ask.*`、超时、审计 | 5.6、7.6、7.7、7.9、8.7、8.10、8.11、9.2 |
| worker 不直接触达用户：待决策经 lead 会话注入、worker 文本只作数据 | 5.6、5.10、6.1、7.9 |
| 审计日志的 ACP 层：握手、建会话、prompt、cancel、update、权限、lead 投递 | 10 |
| 状态、持久化与失败模式：runtime 不可用、session 丢失、权限超时、hub 关闭 | 5.5、5.8、5.9、8.13、9.3 |
| ACP 调用面表 | 5.1–5.5、7、12.2 |
| 已有 lead session 与用户界面归宿主、hub 不托管 lead | 1、5.3、5.10、6.1、7.8 |
| worker profile 由宿主预定义、hub 只读取/传递 | 1、5.3、7.1、7.2 |

### 12.2 与 top_design.md 的对应

| top_design 的接口或类型 | 本文 | 说明 |
| --- | --- | --- |
| `worker_profiles() -> tuple[WorkerProfile, ...]` | 7.1、8.1 | 一致；读取宿主只读 profile 目录 |
| `new_worker_session(agent_id, profile, meta) -> SessionHandle` | 7.2、8.3 | 一致；只请求创建，复用由调度核心完成 |
| `prompt(session, text, meta, task_id, timeout_s) -> PromptTicket` | 7.3、8.4 | 一致；只用于 worker session，结果走 `on_round_finished` |
| `cancel(session, reason, meta) -> Ack` | 7.4、8.5 | 一致；只取消 worker session |
| `close(session, reason, meta) -> Ack` | 7.5、8.6 | 一致；只关闭 worker session，不停止 runtime、不关闭 lead |
| `resolve(question_id, decision, text, source, meta) -> Ack` | 7.6、8.7 | 一致；`ask.answer` 的写端 |
| `pending(task_id) -> PendingPage` | 7.7、8.8 | 一致；`ask.pending` 的读端 |
| `notify_lead(notice, meta) -> LeadDelivery` | 7.8、8.9 | 一致；只向已有 lead session 发 `session/prompt` |
| `on_permission(session, ask) -> PermissionDecision \| None` | 7.9、8.10 | 一致；由装配层注入，返回 `None` 表示升级 |
| `on_round_finished(task_id, outcome)` | 7.10、8.12 | 一致；回调调度核心 6.2 的同名接口 |
| `on_session_closed(agent_id, session_id, reason)` | 7.11、8.13 | 一致；回调调度核心 6.2 的同名接口 |
| `WorkerProfile`、`SessionHandle`、`PromptTicket`、`RoundOutcome` | 4、5.3、5.4、7 | 字段与 top_design 第 5 节一致，客户端不重复定义 |
| `LeadNotice`、`LeadDelivery`、`PermissionAsk`、`ElicitationAsk`、`PendingQuestion`、`PendingPage` | 5.6、5.10、7.6–7.9 | 字段与 top_design 第 5 节一致；内部记录只包了一层内部状态 |
| `track_question` / `on_permission_timeout`（调度核心 6.2） | 5.6、6.2、7.9、8.10、8.11 | 客户端在升级与超时路径调用；不在 top_design 6.5 的接口列表里新增接口 |
| `HostConnection`、`HostCapabilities`、`WorkerSessionRecord`、`PendingQuestionRecord`、`RoundRecord` | 4.2–4.13 | 组件内部结构，不跨进程 |

### 12.3 接口覆盖表

| 接口 | 本文接口规格 | 时序图 | 其它落点 |
| --- | --- | --- | --- |
| `worker_profiles` | 7.1 | 8.1 | 5.3、5.2 |
| `new_worker_session` | 7.2 | 8.3 | 5.3、9.3 |
| `prompt` | 7.3 | 8.4 | 5.4、9.1、9.3 |
| `cancel` | 7.4 | 8.5 | 5.4、9.3 |
| `close` | 7.5 | 8.6 | 5.5、9.3 |
| `resolve` | 7.6 | 8.7 | 5.6、8.10 |
| `pending` | 7.7 | 8.8 | 5.6 |
| `notify_lead` | 7.8 | 8.9 | 5.10 |
| `on_permission` | 7.9 | 8.10 | 5.6、9.2 |
| `on_round_finished` | 7.10 | 8.12 | 5.4、8.4、8.5 |
| `on_session_closed` | 7.11 | 8.13 | 5.5、5.9、9.3 |

11 个对外接口（8 个正接口 + 3 个反向回调）的签名见第 7 节、时序见第 8 节；`initialize` 握手与权限超时另设 8.2 与 8.11 两张补充时序图。内部函数（`initialize_handshake`、`handle_permission`、`classify`、`render_lead_notice`、`map_stop_reason`）的落点见第 3、5、8、9 节，不再单列接口覆盖。

### 12.4 与上游文档的差异

本文已按 golden 对齐：[top_design.md](../top_design.md) 6.5 的 8 个正接口与 3 个反向回调、[structure.md](../structure.md) 的 runtime 宿主多会话入口与权限四档、[mcp.md](../mcp.md) 的 11 个工具、[datatype.md](../datatype.md) 的表结构；不引入新 MCP 工具、任务状态、持久化表或错误码。旧组件模型中由 hub 启动 worker 进程、进程通道、启动模板、会话恢复、进度落库、lead 收件箱与通知计数、worker 间通信、外部事件与专用查看器等内容已不在本期（见 1.2 与 [proposal.md](../proposal.md)）。本轮对上游口径的 low design 补充与解释如下，均属实现内部，不跨进程，不新增错误码或工具：

- **`on_permission` 的归属与语义**：top_design 6.5 列出该反向回调但未说明实现方，6.2 的调度核心接口也没有它。本文把它定义为装配层注入、由 hub 权限配置实现的规则档即时裁决钩子：返回决定表示规则档，返回 `None` 表示升级到待决策；它不替代调度核心的 `track_question` / `on_permission_timeout`。elicitation 的入参形态与 `PermissionAsk` 不同，不经过该回调，只由配置做硬性拒绝与上限检查后升级，这是对四档在 elicitation 上的具体化。
- **`session/new` 的 profile 与 `agent_id` 参数形态**：top_design 6.5 与 structure 只约定「传 profile 名与 MCP shim 配置，并携带 `agent_id`」。本文把三者列为请求字段，具体线缆字段名、宿主只读 profile 目录的暴露形态、多会话入口的连接方式留给宿主适配器与 13.2；hub 不传 `command`、`args`、`cwd`、`env`。
- **lead 注入的接受信号与忙闲判定**：top_design 5.26 要求 `LeadDelivery` 区分 `delivered` / `conflict` / `unavailable`。本文约定 `delivered` 以宿主接受 `session/prompt` 提交为准（hub 侧已有在飞注入时直接 `conflict`，宿主返回忙/冲突也映射为 `conflict`）；lead 轮次的最终响应只清理在飞状态与写审计，不回调 `on_round_finished`。在 ACP v1 同步响应形态下，宿主何时算「接受」与如何区分用户轮次排队见 13.2；本文不在客户端侧撤销已返回的 `LeadDelivery`。
- **`ask.answer` 的幂等细节**：mcp.md 第 11 节把 `conflict` 写成「问题已答或已超时」；本文按此实现：`resolve` 对任何已 `ANSWERED`、`TIMED_OUT` 或随 session 作废的问题返回 `conflict`，不按答案内容做幂等；同一 `(actor, client_request_id)` 的重复请求由 MCP 工具面按 C5 短路返回首次结果，`resolve` 对超时不返回 `timeout`。这样「重复回答幂等」在请求键层兑现，不扩大客户端对已答问题的成功范围。
- **`session/update` 的审计粒度**：structure 的审计表把 `session/update` 列入 ACP 层；本文按轮次汇总记录（`acp.prompt` 的更新条数与工具调用计数），不逐帧写审计，也不保存内容，与本期不实现进度功能一致。
- **内部上限**：`pending_max`、`allow_always_max`、`session_tombstone_s`、`turn_timeout_s`、`profile_cache_ttl_s` 是客户端内部配置与配额，不在 golden 类型中；达到 `pending_max` 时新问题按硬性拒绝处理，超限与墓碑行为均写审计或日志。
- **`round_id` 的 `{attempts}` 来源**：top_design 6.5 的 `prompt` 没有 `attempts` 入参，本文用客户端按 `task_id` 的本地调用计数与当前毫秒生成进程内唯一 `round_id`，调度核心按 `round_id` 去重；该字段形态对齐 top_design 3 的 `RoundId`，计数口径留待 13.2 与调度核心的 attempts 对齐。
- **启动握手失败与断连不重连**：top_design 6.7 未规定宿主入口在启动时不可用的处理；本文选择启动握手失败按显式错误退出，运行期断连后各接口返回 `unavailable`、不自动重连。恢复策略与补投不在本期（[proposal.md](../proposal.md) 第 5 节）。
- **`PromptTicket` 字段**：字段与命名按 top_design 5.30 原样引用，客户端不另造提交时间字段；`RoundOutcome` 在 top_design 5.29 的基础上补齐 `round_id`、`session_id`、`trace_id`、`finished_at` 的填充责任。

## 13. 未决问题

### 13.1 已决策

- **连接对象是外部 runtime 宿主的多会话入口**：客户端不启动、不停止、不托管 runtime 进程，不管理进程号与 worker 启动配置；lead session 是宿主提供的已有会话，worker session 由 hub 按宿主只读 profile 目录请求创建。理由：runtime 决定运行环境、工具与权限，hub 只做编排与状态持有；代价是 hub 不拥有 session 生命周期，宿主入口的连接形态需要适配器。
- **一个 worker session 同时只允许一个轮次**：客户端用每会话 `turn_lock` 拦截第二个 `prompt`，返回 `conflict`，不排队。理由：调度核心已保证一个 worker session 一个任务，排队会把过载藏起来并让取消/超时归属不清；代价是调用方要自己退避。
- **`prompt` 提交即返回 `PromptTicket`**：轮次结果走 `on_round_finished` 回调；任务完成仍以 `task.complete` 为准。理由：派活路径不阻塞调度核心，轮次结束与任务完成分离；代价是调度核心必须处理异步回调与迟到轮次。
- **`cancel` 只取消 worker 轮次**：发 `session/cancel` 并在 `cancel_wait_s` 内等轮次收尾；空闲时幂等成功；不关闭 session、不停止 runtime。理由：取消的归属是轮次，关闭的归属是 session 生命周期；代价是调用方不能靠 `cancel` 释放 session。
- **`close` 只关闭 worker session**：发 `session/close`（宿主不支持时跳过）并清理本地状态；不停止 runtime 进程、不关闭 lead session、不写任务状态。理由：runtime 与 lead session 属于宿主；代价是关闭后的 worker session 离线与任务失败要由调度核心另行处理。
- **会话丢失不双路回调**：宿主报告 session 关闭/丢失或连接断开时，只调用 `on_session_closed`，不再调用 `on_round_finished`；在飞轮次直接丢弃。理由：同一任务的双路终态会让 lead 触发重复；代价是调度核心必须在 `on_session_closed` 里统一处理活动任务失败与 lead 触发。
- **lead 注入只用一个已有 session**：`notify_lead` 只发 `session/prompt`，不创建、不关闭、不取消 lead session；`conflict` / `unavailable` 由调度核心保留触发重试；客户端不排队、不去重、不写收件箱。理由：触发队列归调度核心，用户界面与用户轮次排队归宿主；代价是 hub 不能强制打断 lead 当前轮次。
- **权限与 elicitation 共用待决策通道**：四档判定、`PendingQuestion.kind` 区分 `permission` / `elicitation`、`resolve` 回填并写 `decision_source`；升级时先登记待决策再调 `track_question`。理由：用户只与 lead 对话，双通道会让 worker 绕过 lead；代价是 `PendingQuestion` 需要两类问题字段。
- **权限超时顺序固定**：到期先回 reject/decline、再发 `session/cancel`、最后回调 `on_permission_timeout`；任务 `blocked` 由调度核心写。理由：协议侧先收敛，任务状态只有调度核心一个写者；代价是 worker 在等人期间被取消，恢复要重开轮次。
- **`resolve` 对已答、已超时或已作废问题一律返回 `conflict`**：不按答案内容做客户端幂等；同一 `(actor, client_request_id)` 的重试由 MCP 工具面按 C5 短路返回首次结果；未知问题 `not_found`；写宿主失败保持 `OPEN` 返回 `unavailable`。理由：避免迟到答复改写任务状态，并让 `ask.answer` 的错误表口径一致；代价是调用方无法区分超时与已答冲突，只能看 `ask.pending`。
- **`session/update` 本期只接收不保存**：按当前轮次计数，不解析内容、不落库、不查询、不回调；审计只在轮次收尾汇总。理由：观察数据不参与任务状态、结果与占用，重启后没有恢复价值；代价是本期看不到进度时间线。
- **握手与断连策略**：启动握手失败显式报错退出；运行期宿主入口断开后所有写操作返回 `unavailable`，不自动重连。理由：本期不引入后台重连状态机与补投逻辑；代价是宿主恢复后需要人工重启 hub（恢复策略见 proposal）。
- **`session/close` 能力降级**：宿主不支持 `session/close` 时跳过该帧，只做本地清理并返回成功。理由：关闭语义以本地资源回收为准，不把宿主能力差异变成调用失败；代价是宿主侧 session 可能在宿主自行回收前继续存在。
- **协议层记 `layer = acp`，决策记 `layer = decision`，lead 注入记 `layer = lead`**：协议帧、建会话、轮次提交与收尾、取消、关闭、session 关闭与坏帧各写一条 `acp` 记录；权限/elicitation 的最终决定写一条 `decision.question_decision`；`notify_lead` 的注入事实写一条 `lead.inject`。prompt 与用户任务原文只留摘要。理由：structure 把「人工决策」与「lead 触发与注入」各列为独立审计层面，其他层的状态由调度核心、账本、注册表与 MCP 工具面各自写；代价是跨层关联要靠 `trace_id` 与 `task_id`。

### 13.2 仍未决

- **宿主多会话入口的形态**：runtime 宿主如何把已有 lead session 与 worker session 暴露为多会话 ACP 入口——会话号如何配置、连接由宿主适配器提供还是 hub 按配置建立、按 `sessionId` 如何路由，以及用户轮次与 hub 注入轮次的排队规则，仍待与宿主实现共同确定。客户端当前只约定入口由装配层注入并在其上做 JSON-RPC 请求配对。
- **lead 注入的接受信号与 v1 限制**：ACP v1 的 `session/prompt` 响应在轮次结束时才返回；本期按「写帧成功且无宿主即时拒绝」判 `delivered`，若宿主只在轮次结束时报忙，`conflict` 无法及时被 hub 感知。是否引入宿主的提交回执、或在能力允许时切换到 ACP v2 的异步 `prompt` 取结果方式，以及该情况下的超时归属，仍未决。
- **`session/new` 的 profile 参数与 profile 目录接口**：宿主 `session/new` 的 profile 字段名、`agent_id` 的携带位置、MCP shim 配置的具体结构，以及宿主只读暴露 worker profile 目录的接口形态（文件、适配器或 RPC），留待 low design 与宿主实现确认；本文化协议语义，不锁死线缆字段。
- **宿主拒绝创建与容量上限的映射**：宿主因自身会话上限或策略拒绝 `session/new` 时，`new_worker_session` 返回 `unavailable` 后由调度核心保留任务；是否需要对「宿主容量不足」与「入口不可用」做更细的 `details.reason` 区分，仍未决，当前不新增错误码。
- **`session/load` / `session/resume`**：只在宿主能力声明支持时考虑，本期默认请求新建 worker session；恢复旧会话与「新会话 + 任务摘要」的取舍、跨 hub 重启能否重新附加，仍待后续迭代确定。
- **elicitation 的线缆字段**：不同 ACP SDK 版本对 elicitation 的方法名、`requestedSchema` 形状与响应字段可能不同；本文只约定归一化后的 `ElicitationAsk` 与 `resolve` 行为，具体字段在实现时按 SDK 核对。
- **`round_id` 中 attempts 的对齐**：`prompt` 接口没有 `attempts` 参数，客户端当前用本地按任务调用计数生成 `round_id`；该计数是否与调度核心 `Task.attempts` 一致、是否应由调度核心传入，尚未确定，当前以 `round_id` 在进程内唯一并由调度核心去重兜底。
- **用户任务原文不截断时的传输失败映射**：`LeadNotice.request` 无业务上限；渲染后的 lead prompt 可能超过宿主传输上限。本文禁止静默裁剪并要求返回 `LeadDelivery(unavailable)`，但该错误如何与 `invalid_argument` / `unavailable` 分层、以及调度核心如何避免无限重试过大的触发，仍未决。
- **`TaskResult` / `LeadNotice` 在渲染中的字段取舍**：`LeadNotice` 只带 `result` 与 `reason`，没有 `question_id` 或待决策详情；等待决策的注入如何让 lead 找到 `ask.pending`，目前依靠 lead 的系统约定；是否需要在 `LeadNotice` 或注入模板中增加结构化提示，留到 low design 与 lead 工具面一起确认。
- **待决策与授权上限的取值**：`pending_max`、`allow_always_max`、`session_tombstone_s`、`profile_cache_ttl_s` 目前按旧经验取值（见 4.1、4.8），是否随生产负载调整、以及超出 cap 时按拒绝是否可接受，仍需观察后再定。

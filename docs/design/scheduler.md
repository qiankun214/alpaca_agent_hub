# design spec：调度核心

> 组件级设计：把 [top_design.md](../top_design.md) 6.2 的八个接口细化到「一条队列项有哪些字段、派发分几步、占用后失败回滚什么、超时置哪个状态、回调在哪个线程执行、lead 触发如何投递」。
> 上游依据：数据类型见 [top_design.md](../top_design.md) 第 3–5 节；部件职责与一次用户任务链路见 [structure.md](../structure.md)；MCP 工具契约见 [mcp.md](../mcp.md)；持久化字段与约束见 [datatype.md](../datatype.md)；非本期边界见 [proposal.md](../proposal.md)。
> 本文只写调度契约与行为边界，不含 Python 实现、SQL 与性能优化。
> 术语：ACP（Agent Client Protocol，智能体客户端协议）、MCP（Model Context Protocol，模型上下文协议）、EDF（Earliest Deadline First，最早截止时间优先）、session（会话，一个 Agent 的 ACP 对话句柄）、profile（runtime 宿主预定义的只读 worker profile）、lead 触发（lead trigger，worker 终态或待决策写入队列、经 ACP 注入 lead session 的状态变化）。

## 1. 职责与边界

调度核心是 hub 里唯一决定「把哪个已入队任务交给 lead 点名的哪个 worker」的部件。它把任务账本里的 `queued` 任务变成一次真实轮次：校验目标可用、占用 worker session、向 runtime 宿主请求创建或复用 session、发 `prompt`、把任务推进到 `running`；轮次结束后按结果收尾，超时则取消并置失败；任务进入终态或出现待决策时写 lead 触发，再按 `lead_triggers.seq` 组装并投递 `LeadNotice`。

本期的事实前提（与 [structure.md](../structure.md) 一致）：

- worker 是 runtime 宿主中的 session，不是 hub 启动的子进程；hub 不启动、不停止、不回收 worker 进程，也不持有 `command` / `args` / `cwd` / `env`。
- lead 通过 `task.assign` 点名的 `worker` 可以是在册 worker session 名，也可以是 runtime 宿主的 worker profile 名；调度核心不替 lead 选人、不自动换人、不自动改派。
- 任务以 `task.complete` 为完成，轮次结束只表示 worker 停下；一个 worker session 同时只持有一个 `running` 或 `blocked` 任务。
- lead session 是宿主提供的已有会话；调度核心只把 `LeadNotice` 交给 ACP 客户端，由 ACP 客户端向该会话发 `session/prompt`。

负责：

- **接单入队**：输入 MCP 工具面已经建好的 `Task` 与 `RequestMeta`，输出 `TaskReceipt` 和一条按 `(deadline, task_id)` 排序的队列项；它不重复建任务，也不改账本状态。
- **派发**：输入 `TaskId`，输出 `DispatchOutcome`。它做「在册（或 profile 可用）、空闲、能力覆盖、一个 worker session 一个任务」四项校验；点名在册 session 时走 `occupy → prompt → transition(running)`；点名 profile 时先 `page(AgentQuery(profile=...))` 找同 profile 空闲 session，找到就复用，否则通过 ACP 客户端 `new_worker_session(agent_id, profile, meta)` 请求 runtime 宿主创建 session，拿到 `SessionHandle` 后 `register(AgentDescriptor, meta)` 与 `occupy`。任一步失败按 9.1 的补偿表回滚。
- **轮次收尾**：输入 ACP 客户端回调的 `RoundOutcome`，按 `stop_reason` 决定「保持 `running` 等 `task.complete`」或「置 `failed` 并写 lead 触发」。任务是否完成只以 `task.complete` 为准。
- **会话关闭**：输入 ACP 客户端的 `on_session_closed` 回调，把 worker 置 `offline`；若仍持有活动任务，任务置 `failed` 并写 lead 触发，不自动重建或改派。
- **待决策登记与权限超时**：`track_question` 登记问题镜像并写一条 `awaiting_decision` 触发；`on_permission_timeout` 把 `running` 任务置 `blocked`，保留占用，不重复写新的触发。
- **终态通知**：任何进入终态的任务，只要用户任务仍 `open`，写一条 `lead_triggers`（`task_done` / `task_failed` / `task_cancelled`）；随后按 `seq` 取未投递项，从 `user_tasks.request`、`Task` 与 `TaskResult` 组装 `LeadNotice`，经 ACP 客户端 `notify_lead` 投递，只有返回 `delivered` 才调用 `mark_lead_trigger_delivered`。
- **撤回**：输入 `TaskId` 与 `reason`，输出 `Ack`；取消当前轮次、置 `cancelled`、释放 worker session、写 lead 触发。
- **释放**：输入 `AgentId`，处理 `task.complete` 之后由 MCP 工具面触发的占用释放；`attach_result` 已经把任务写成 `done`，调度核心读结果、写触发、投递、唤醒等待者、释放占用。
- **计时**：任务截止时间、轮次超时、派发退避与 lead 投递退避共用一套定时器。
- **唤醒**：任务进入终态后调用 MCP 工具面的 `wake_task(task_id, TaskView)` 回调，让 `task.wait` 的等待者醒来。
- **调度审计**：成功改变调度状态后写 `layer = sched` 的摘要记录；lead 触发写入的审计记 `layer = lead` 的 `lead.trigger.write`。

不负责：

- **不选人**：派给谁由 lead 在 `task.assign` 里点名；调度核心不比较候选、不打分、不推荐，也不因为目标忙就自行换一个 worker。换人只能是 lead 重新 `task.assign`。
- **不建任务、不写结果**：任务由 MCP 工具面调用任务账本 `create_task` 建立，结果由 worker 调 `task.complete` 经账本 `attach_result` 写入。调度核心只接收已存在的 `Task`，不构造 `TaskSpec`，也不直接保存 `TaskResult`。
- **不判定状态迁移合法性**：调度核心决定「该做什么动作」，`transition` 的允许边、`attempts` 自增、C1/C2 由任务账本校验。遇到账本返回 `conflict` 时调度核心回滚自己的动作并记录，不绕过账本改状态。
- **不拥有待决策问题**：`ask.pending` 的数据源是 ACP 客户端的挂起表；调度核心只保留 `question_id → task_id` 的镜像用于权限超时收尾，不回答、不删除 ACP 侧的问题。
- **不管理 worker 进程**：worker session 的创建、复用与关闭通过 ACP 客户端向 runtime 宿主请求；调度核心不启动、不停止、不回收 runtime 进程，也不管理 lead session。
- **不裁决权限**：权限四档、`session/request_permission` 的应答、`session/cancel` 的具体协议动作都在 ACP 客户端；调度核心只处理「权限超时后任务怎么办」。
- **不持久化**：队列、在飞表、轮次观察、问题镜像、投递泵状态都在内存；调度核心不写 SQLite、不写文件。
- **不写业务审计正文**：只写 `layer = sched`（或 lead 触发写入时的 `layer = lead`）的摘要；任务目标、验收标准、用户任务原文、结果摘要与 prompt 正文不进调度审计。

硬约束：**调度核心只做调度决策，不重判账本状态机；任何一次占用都必须有配对的释放，任何一次 `running` 都必须至少有一个能把它带出 `running` 的定时器或回调。**

### 1.1 本期范围

| 能力 / 机制 | 对应章节或接口 | 本期说明 |
| --- | --- | --- |
| `submit` 接单入队 | 7.1、8.1 | lead 经 `task.assign` 建任务后的唯一入队入口：校验 `state = queued`、`worker`、队列容量，写 `QueueEntry`、arm `DEADLINE`、排一次队列推进；按 `task_id` 幂等。 |
| `dispatch` 派发 | 7.2、8.2、8.3、8.4、9.1 | 在册 session 与 profile 两条路径：在册 session 直接四项校验后占用；profile 先找同 profile 空闲 session，没有才 `new_worker_session`。校验失败、目标忙、宿主不可用都不在 `task.assign` 同步报错，而是留在队列按退避重试，重试耗尽或不可重试时置 `failed` 并写 `task_failed` 触发。 |
| `on_round_finished` 轮次收尾 | 7.3、8.5、9.3 | 轮次结束不改任务状态；`end_turn` 保持 `running` 等 `task.complete`；`error` / `cancelled` / `max_tokens` / `max_turns` 按失败收尾；按 `round_id` 去重，迟到回调丢弃。 |
| `on_session_closed` 会话关闭 | 7.4、8.6、9.3 | worker 置 `offline`；仍持有活动任务时任务置 `failed` 并写 `task_failed` 触发；不自动重建 session，改派由 lead 决定。 |
| `track_question` 与问题镜像 | 7.5、8.7、4.5 | 记录 `question_id → QuestionWatch`，写一条 `awaiting_decision` 触发（同一 `question_id` 至多一条）；是 `on_permission_timeout` 反查任务号的前置。 |
| `on_permission_timeout` 权限超时 | 7.6、8.8 | ACP 已经按拒绝处理并 `session/cancel`；调度核心把 `running` 任务置 `blocked`，保留占用，不重复写触发；任务在 `blocked` 下继续受截止时间约束。 |
| `cancel` 撤回 | 7.7、8.9 | lead 撤回的唯一入口；按 `queued` / `running` / `blocked` 清理队列项、取消轮次、置 `cancelled`、释放 worker session、写 `task_cancelled` 触发。 |
| `release_agent` 释放 | 7.8、8.10 | `task.complete` 之后由 MCP 工具面调用；`attach_result` 已把任务写成 `done`，调度核心读结果、组 `LeadNotice(task_done)` 投递、唤醒 `task.wait` 等待者、释放占用。 |
| lead 触发投递 | 5.8、9.4 | 从 `lead_triggers` 按 `seq` 取未投递项，从 `user_tasks.request`、`Task` 与 `TaskResult` 组装 `LeadNotice`（不落库），调 ACP 客户端 `notify_lead`；仅 `delivered` 时调 `mark_lead_trigger_delivered`，`conflict` / `unavailable` 留队列稍后重试；只在用户任务仍 `open` 时投递。 |
| 队列、在飞表、轮次观察与定时器 | 4.2–4.6、5.2 | 全局按 `(deadline, task_id)` 排序的队列、`inflight_table` 防同一任务重复派发、`agent_reserve` 防同一 session 并发、`round_watch` 承载超时与去重；`DEADLINE` / `ROUND_TIMEOUT` / `DISPATCH_RETRY` / `LEAD_RETRY` 共用一个定时器服务。 |
| 调度相位与失败补偿 | 5.3、9.1 | 内部相位表与补偿规则；「`occupy` 成功后的失败必 `release`」「一 worker session 一任务」「不卡在 `running`」都在这一节。 |
| 配额、错误映射与审计 | 5.5、5.6、10 | 队列容量、派发重试次数、退避、轮次超时、问题镜像上限；错误码只取 `top_design` 第 8 节的七种；审计只写成功动作。 |
| 线程纪律与调用顺序 | 6.2 | 所有调度决策在 hub 事件循环线程；定时器线程只报到期；回调整体同步短处理；跨线程先入队。 |

### 1.2 非本期与提案

以下能力不属于调度核心本期功能，见 [proposal.md](../proposal.md)：

- hub 启动独立 ACP 子进程 worker 模式，包括 hub 侧的启动配置、工件名实例规则、进程生命周期、全局进程上限与孤儿清理；本期 worker 是 runtime 宿主中的 session，hub 只传 profile 与 MCP 连接配置。
- worker session 丢失后的自动重建、重启后从任务账本恢复队列与未完成任务、自动补投未投递的 lead 触发、`blocked` 任务跨重启重新入队、会话断连后的自动收敛；本期失败后由 lead 取消、改派或重新建任务。
- 外部事件输入、任务进度、专用查看界面（含只读导出页面）、worker 之间通信、可选传输与部署形态、运维管理（备份 / 恢复 / schema 迁移 / 保留期清理 / 审计轮转与查询）、容灾与自动恢复。
- `blocked` 任务的自动存活期清理：本期不设独立的 `blocked` 存活定时器，`blocked` 任务只受自身 `deadline`（置 `failed`）、`cancel`（置 `cancelled`）或 session 关闭影响；自动清理与恢复属于提案的容灾范围。

调度核心启动时内存表为空，不读取账本中上一轮留下的 `queued` / `running` / `blocked` 任务，也不自动重派或补投；旧任务是否继续由 lead 用 `task.status` / `task.list` 观察后重新派发或撤回。运行期记录不删除，worker session 状态由注册表按自身启动规则复位。

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| MCP 工具面（`task.assign`） | `submit(task, meta)` | `async`（立即返回） | 任务已由工具面 `create_task` 建好；`submit` 只入队，立即返回 `TaskReceipt` |
| MCP 工具面（`task.cancel`） | `cancel(task_id, reason, meta)` | `async`（等待结果） | 撤回并释放；任务置 `cancelled` |
| MCP 工具面（`task.complete` 之后） | `release_agent(agent_id, meta)` | 通知 | 任务已是 `done`，读结果、写触发、投递、唤醒并释放占用 |
| 调度核心 → MCP 工具面 | `wake_task(task_id, view)` | 回调（通知） | 任务进入终态后唤醒 `task.wait` 等待者；工具面注册的进程内回调，不是 MCP 工具 |
| ACP 客户端 | `on_round_finished(task_id, outcome)` | 回调 | 轮次结束；在事件循环线程同步处理，只做短调用 |
| ACP 客户端 | `on_session_closed(agent_id, session_id, reason)` | 回调 | worker session 关闭或丢失；在事件循环线程同步处理 |
| ACP 客户端 | `track_question(ask, task_id, agent_id, session_id, trace_id)` | 回调 | 升级权限 / elicitation 时登记问题镜像并写待决策触发 |
| ACP 客户端 | `on_permission_timeout(question_id)` | 回调 | 权限 / elicitation 超时后交接任务侧收尾 |
| 调度核心 → 任务账本 | `task`、`events`、`user_task`、`transition`、`result`、`append_lead_trigger`、`pending_lead_triggers`、`mark_lead_trigger_delivered` | 同步 | 读任务 / 用户任务 / 结果 / 事件；推进状态；写与投递 lead 触发；不调用 `create_task` 与 `attach_result` |
| 调度核心 → 注册表 | `get`、`page`、`register`、`occupy`、`release`、`mark_offline` | 同步 | 四项校验、查同 profile 空闲 session、登记新 session、占用 / 释放 / 置离线；调用短 |
| 调度核心 → ACP 客户端 | `worker_profiles()`、`new_worker_session(agent_id, profile, meta)`、`prompt(session, text, meta, task_id, timeout_s)`、`cancel(session, reason, meta)`、`close(session, reason, meta)`、`notify_lead(notice, meta)` | 异步 / 提交即返回 | 读取宿主 profile 目录；按 profile 请求创建 worker session；发轮次与取消轮次；`notify_lead` 返回 `LeadDelivery`；`close` 只用于新 session 已创建但任务在登记前已被取消 / 终态的清理（见 9.1） |
| 调度核心 → 审计日志 | `emit(AuditRecord)` | 单向投递 | 成功改变调度状态后一条；入队即返回，失败不回滚 |
| 定时器线程 → hub 事件循环 | `call_soon_threadsafe(on_timer, TimerEntry)` | 单向投递 | 定时器线程只报到期，不做业务判断 |

调度核心自身只依赖 `domain` 里的纯数据类型、`errors` 的错误类型、启动时注入的配置、注入的任务账本 / 注册表 / ACP 客户端端口，以及审计日志端口。它**不** import `agent_hub.acp`、`agent_hub.mcp_server`、`agent_hub.gui` 或具体 SQLite 实现，避免与「`hub/` 不得 import `acp` / `mcp_server`」的分层规则冲突；具体实现在装配层注入。它不反向调用 MCP 工具面：需要 lead 知道的通知一律经 ACP 客户端的 `notify_lead` 投递；唯一反向调用是 `wake_task`，那是工具面注册给调度核心的单向回调，不是 MCP 工具。

## 3. 设计结构

图中的箭头表示数据流，标注的是流过去的数据；返回数据沿原边反向流动、只画一次。分区按调度核心的接口划分——`submit`、`dispatch`、`on_round_finished`、`on_session_closed`、`track_question`、`on_permission_timeout`、`cancel`、`release_agent` 各一个执行区；**公共流水线与共享资源不分区**：四项校验 `admit_dispatch`、失败补偿 `compensate_dispatch`、终态收尾 `finalize_terminal`、lead 投递泵 `lead_delivery_pump`、队列推进 `queue_pump`、截止 / 轮次超时 `expire_task`、定时器 `timer_service` 与到期路由 `on_timer`、触发去重 `trigger_guard`、队列、在飞 / 轮次 / 问题表、配置、注册表、任务账本、ACP 客户端、MCP 工具面与审计日志都画在区外。

```mermaid
flowchart TB
    MCP["MCP 工具面<br/>task.assign / task.cancel / wake_task"]
    ACP["ACP 客户端<br/>profile 目录 / new_worker_session / prompt / cancel / notify_lead"]
    REG["注册表<br/>get / page / register / occupy / release / mark_offline"]
    LED["任务账本<br/>任务、用户任务、结果、lead_triggers"]
    AUD["审计日志<br/>layer = sched / lead"]

    subgraph Z_SUB["submit 执行区"]
        SUB["submit<br/>校验并入队"]
    end
    subgraph Z_DIS["dispatch 执行区"]
        DISP["dispatch<br/>四项校验、占用、下轮次、进入 running"]
    end
    subgraph Z_ROUND["on_round_finished 执行区"]
        ORF["on_round_finished<br/>按 stop_reason 收尾"]
    end
    subgraph Z_CLOSE["on_session_closed 执行区"]
        OSC["on_session_closed<br/>置离线与失败收尾"]
    end
    subgraph Z_QUES["track_question 执行区"]
        TQ["track_question<br/>登记待决策并写触发"]
    end
    subgraph Z_PTIM["on_permission_timeout 执行区"]
        OPT["on_permission_timeout<br/>置 blocked"]
    end
    subgraph Z_CAN["cancel 执行区"]
        CAN["cancel<br/>撤回、取消轮次并释放"]
    end
    subgraph Z_REL["release_agent 执行区"]
        REL["release_agent<br/>读结果、释放、触发与唤醒"]
    end

    ADM["admit_dispatch<br/>在册或 profile / 空闲 / 能力覆盖 / 一 session 一任务"]
    COMP["compensate_dispatch<br/>按已走步骤回滚"]
    FIN["finalize_terminal<br/>写触发、释放、唤醒、清表"]
    QP["queue_pump<br/>按 deadline 推进队列"]
    EXP["expire_task<br/>截止与轮次超时收尾"]
    PUMP["lead_delivery_pump<br/>按 seq 投递 LeadNotice"]
    QINDEX["queue_index<br/>按 (deadline, task_id) 排序"]
    INF["inflight_table / round_watch / question_index"]
    TERM["trigger_guard<br/>终态与待决策去重"]
    TIMER["timer_service<br/>DEADLINE / ROUND_TIMEOUT / DISPATCH_RETRY / LEAD_RETRY"]
    ONT["on_timer<br/>按 TimerKind 路由"]
    CFG["SchedulerConfig<br/>超时、重试、配额"]

    MCP --"Task + RequestMeta"--> SUB
    MCP --"TaskId + reason + RequestMeta"--> CAN
    MCP --"AgentId + RequestMeta"--> REL
    MCP --"Task / TaskView"--> TERM
    ACP --"RoundOutcome"--> ORF
    ACP --"session 关闭"--> OSC
    ACP --"升级中的 ask"--> TQ
    ACP --"QuestionId"--> OPT
    ACP --"SessionHandle / PromptTicket / LeadDelivery"--> DISP
    ACP --"Ack"--> CAN
    ACP --"Ack"--> PUMP
    ACP --"WorkerProfile 目录"--> ADM
    ADM --"核对 profile 与能力"--> ACP
    REG --"AgentDescriptor / AgentPage"--> ADM
    ADM --"四项校验结果"--> DISP
    LED --"Task / UserTask / TaskResult / LeadTrigger"--> DISP
    LED --"TaskEvent / TaskView"--> REL
    LED --"pending_lead_triggers / 任务与用户任务快照"--> PUMP
    LED --"Task / UserTask / Event"--> ORF
    LED --"Task / UserTask / Event"--> OSC
    LED --"Task / UserTask"--> TQ
    LED --"Task / UserTask"--> OPT
    LED --"Task / UserTask"--> CAN
    LED --"Task / UserTask"--> FIN

    CFG --"校验与超时参数"--> SUB
    CFG --"配额与退避参数"--> DISP
    CFG --"配额与退避参数"--> QP
    CFG --"超时参数"--> TIMER
    CFG --"投递退避参数"--> PUMP

    SUB --"QueueEntry"--> QINDEX
    SUB --"arm(DEADLINE)"--> TIMER
    SUB --"排 queue_pump"--> QP
    SUB --"AuditRecord(sched.submit)"--> AUD

    QINDEX --"到期 QueueEntry"--> QP
    QP --"dispatch(task_id, meta)"--> DISP
    QP --"arm(DISPATCH_RETRY)"--> TIMER
    QP --"AuditRecord(sched.submit / sched.requeue)"--> AUD

    DISP --> ADM
    DISP --"occupy / register / get / page"--> REG
    DISP --"new_worker_session / prompt / cancel / close"--> ACP
    DISP --"task / transition / events"--> LED
    DISP --"DispatchRecord / phase"--> INF
    DISP --"arm(DEADLINE / ROUND_TIMEOUT)"--> TIMER
    DISP --"失败步骤 + 原因"--> COMP
    DISP --"AuditRecord(sched.dispatch)"--> AUD

    COMP --"release"--> REG
    COMP --"requeue(QueueEntry)"--> QINDEX
    COMP --"DispatchFailure"--> LED
    COMP --"不可重试或耗尽"--> FIN
    COMP --"AuditRecord(sched.requeue)"--> AUD

    ORF --"RoundOutcome"--> INF
    ORF --"transition / task / user_task"--> LED
    ORF --"失败路径"--> FIN
    ORF --"disarm / 保留定时器"--> TIMER
    ORF --"AuditRecord(sched.round / sched.fail)"--> AUD

    OSC --"get / mark_offline"--> REG
    OSC --"task / transition / user_task"--> LED
    OSC --"活动任务失败"--> FIN
    OSC --"清理问题与轮次"--> INF
    OSC --"AuditRecord(sched.fail / sched.offline)"--> AUD

    TQ --"QuestionWatch"--> INF
    TQ --"task / user_task / append_lead_trigger"--> LED
    TQ --"检查并登记待决策去重"--> TERM
    TQ --"排 lead 投递泵"--> PUMP
    TQ --"AuditRecord(sched.question)"--> AUD

    OPT --"take / close QuestionWatch"--> INF
    OPT --"task / transition"--> LED
    OPT --"保留 DEADLINE，disarm ROUND_TIMEOUT"--> TIMER
    OPT --"AuditRecord(sched.block)"--> AUD

    CAN --"remove(QueueEntry)"--> QINDEX
    CAN --"task / transition / user_task / append_lead_trigger"--> LED
    CAN --"cancel(session, reason, meta)"--> ACP
    CAN --"release"--> REG
    CAN --"清理 DispatchRecord / RoundWatch / QuestionWatch"--> INF
    CAN --"disarm"--> TIMER
    CAN --"终态收尾"--> FIN
    CAN --"AuditRecord(sched.cancel)"--> AUD

    REL --"get / release"--> REG
    REL --"task / result / user_task"--> LED
    REL --"终态收尾"--> FIN
    REL --"AuditRecord(sched.release)"--> AUD

    FIN --"release / mark_offline 后的占用清理"--> REG
    FIN --"append_lead_trigger / task / events"--> LED
    FIN --"检查终态触发去重"--> TERM
    FIN --"清理表与 disarm"--> INF
    FIN --"disarm"--> TIMER
    FIN --"唤醒 task.wait"--> MCP
    FIN --"排 lead 投递泵"--> PUMP
    FIN --"AuditRecord(sched.fail / sched.cancel / sched.release)"--> AUD

    PUMP --"pending_lead_triggers / user_task / task / result / events / mark_lead_trigger_delivered"--> LED
    PUMP --"notify_lead(LeadNotice, meta)"--> ACP
    PUMP --"arm(LEAD_RETRY)"--> TIMER
    TERM --"去重查询结果"--> FIN
    TERM --"去重查询结果"--> TQ

    TIMER --"TimerEntry"--> ONT
    ONT --"DEADLINE / ROUND_TIMEOUT"--> EXP
    ONT --"DISPATCH_RETRY"--> QP
    ONT --"LEAD_RETRY"--> PUMP
    EXP --"task / transition / user_task"--> LED
    EXP --"cancel(session, reason, meta)"--> ACP
    EXP --"终态收尾"--> FIN
    EXP --"AuditRecord(sched.timeout)"--> AUD
```

函数清单：

| 函数 / 元素 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `submit` | 校验已建任务并放进队列，排一次队列推进 | `Task`、`RequestMeta` | `TaskReceipt` |
| `dispatch` | 取队、四项校验、占用、请求创建或复用 session、发轮次、进入 `running` | `TaskId`、`RequestMeta` | `DispatchOutcome` |
| `admit_dispatch` | 四项校验与拒绝原因；profile 目标核对 profile 与能力 | `TaskSpec`、`AgentDescriptor` 或 `WorkerProfile` | 通过或 `DispatchFailure` |
| `compensate_dispatch` | 按已走步骤释放占用、回队、写退避或触发终态收尾 | `DispatchRecord`、`DispatchFailure` | 队列项或终态 |
| `on_round_finished` | 轮次结束后的去留判定 | `TaskId`、`RoundOutcome` | 无（同步处理） |
| `on_session_closed` | worker 置离线，活动任务置失败并触发 lead | `AgentId`、`SessionId`、`reason` | 无（同步处理） |
| `track_question` | 登记问题镜像，写一条 `awaiting_decision` 触发 | `PermissionAsk` 或 `ElicitationAsk`、`TaskId`、`AgentId`、`SessionId`、`TraceId` | 无 |
| `on_permission_timeout` | 权限超时后把任务置 `blocked` | `QuestionId` | 无（同步处理） |
| `cancel` | 撤回任务并清队列、轮次、占用、定时器与问题镜像 | `TaskId`、`reason`、`RequestMeta` | `Ack` |
| `release_agent` | `task.complete` 后读结果、释放、写触发、投递与唤醒 | `AgentId`、`RequestMeta` 或 `None` | 无（同步处理） |
| `finalize_terminal` | 终态后统一收尾：释放占用、写 lead 触发、排投递、清表、`wake_task`、审计 | `TaskId`、`LeadTriggerKind`、`cause`、`RequestMeta` | 无 |
| `queue_pump` | 按 `(deadline, task_id)` 扫描到期条目并排 `dispatch` | 无 | 无 |
| `expire_task` | 截止时间与轮次超时的统一收尾 | `TaskId` 或 `RoundWatch` | 状态迁移 |
| `lead_delivery_pump` | 按 `seq` 取未投递 lead 触发并调 ACP 客户端投递 | 无 | 无 |
| `on_timer` | 按 `TimerKind` 路由到期动作，校验代次 | `TimerEntry` | 无 |
| `trigger_guard` | 终态与待决策触发的去重检查 | `TaskId` 或 `QuestionId` | 是否已写 |
| `queue_index` | 全局按 `(deadline, task_id)` 排序的队列 | `QueueEntry` | 队首或移除结果 |
| `inflight_table` / `round_watch` / `question_index` | 在飞派发、运行轮次与问题镜像 | `TaskId` / `QuestionId` | `DispatchRecord` / `RoundWatch` / `QuestionWatch` |
| `timer_service` | 单定时器线程 + 堆 + 条件变量 | 到期时刻、`TimerKind` | `TimerEntry` |
| `SchedulerConfig` | 超时、重试、配额 | 配置与默认值 | 只读配置 |
| `AgentId 分配器` | 为新 worker session 分配在册名 | `ProfileName` | 在册的 `AgentId` |

调用规则（设计约束）：

- **所有状态变更只走本图节点**：`queue_index`、`inflight_table`、`round_watch`、`question_index`、`trigger_guard` 不得被绕过函数直接改写；`timer_service` 的堆只由 `arm` / `disarm` 改。
- **公共流水线不跳过**：`dispatch` 的两条路径都先经 `admit_dispatch` 四项校验，再 `occupy`；不允许「先占再校验」，也不允许只依赖 `occupy` 返回值代替四项校验。
- **失败补偿只有一个出口**：任何在 `occupy` 之后失败的步骤都必须经 `compensate_dispatch`，由它统一决定「释放到什么程度、任务回 `queued` 还是终态收尾」。
- **账本状态只在三个动作里写**：派发成功写 `transition(running)`，收尾写 `transition(failed / blocked / cancelled)`，完成由 MCP 工具面 `attach_result` 写。调度核心不直接改 `Task.state`。
- **定时器线程不碰业务状态**：它只维护堆与条件变量，到点用 `call_soon_threadsafe` 把 `TimerEntry` 交回事件循环；`on_timer` 在事件循环线程执行。
- **回调在事件循环线程同步处理**：`on_round_finished`、`on_session_closed`、`track_question`、`on_permission_timeout` 由 ACP 客户端在 hub 事件循环里调用，函数体只做去重、账本 / 注册表 / 定时器短调用，不 `await`、不 `sleep`；如果调用者不是事件循环线程，先把回调闭包用 `call_soon_threadsafe` 排回事件循环，不在原线程写账本。

## 4. 运行时的数据结构

本节的数据结构均为调度核心内部结构，不跨进程、不持久化；对外类型与枚举沿用 [top_design.md](../top_design.md) 第 3–5 节。

### 4.1 SchedulerConfig

调度核心的只读配置，来自 hub 配置与默认值；运行期不重载。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `queue_capacity` | `int` | 队列项总数上限 | `1024` |
| `max_dispatch_tries` | `int` | 同一任务进入 `running` 前的派发重试上限 | `5` |
| `backoff_base_s` | `int` | 派发退避基数秒 | `1` |
| `backoff_max_s` | `int` | 派发退避封顶秒 | `30` |
| `prompt_timeout_s` | `int` | 提交单次 `prompt` 的等待上限 | `10` |
| `round_timeout_s` | `int` | 单轮次最长执行时间，传给 ACP 客户端作为轮次截止建议 | `3600` |
| `max_inflight_dispatch` | `int` | 同时在飞的派发上限 | `64` |
| `max_question_watches` | `int` | 未关闭问题镜像的告警阈值；超过只记日志，不拒绝登记 | `256` |
| `lead_retry_base_s` | `int` | lead 投递冲突退避基数秒 | `1` |
| `lead_retry_max_s` | `int` | lead 投递冲突退避封顶秒 | `30` |
| `shutdown_drain_s` | `int` | hub 关闭时等在飞派发收尾的秒数 | `5` |

### 4.2 QueueEntry

队列里的一条，代表任务账本里一个 `queued` 任务在调度核心侧的索引；它不复制任务正文。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 任务号，队列主键 | 无 |
| `worker` | `str` | lead 点名的在册 session 名或 worker profile 名，保留原样 | 无 |
| `deadline` | `Timestamp` | 任务截止时间，排序第一关键字 | 无 |
| `enqueued_at` | `Timestamp` | 进队时间，排障用 | 无 |
| `dispatch_tries` | `int` | 已经自动重派的次数，只在内存 | `0` |
| `next_attempt_at` | `Timestamp \| None` | 退避后的最早再试时间 | `None` |
| `last_error` | `ErrorEnvelope \| None` | 最近一次派发失败原因 | `None` |

### 4.3 InflightRecord

一次在飞派发的阶段记录，从 `dispatch` 出队到进入 `running`（或回滚）之间存在。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 本次派发的任务 | 无 |
| `agent_id` | `AgentId \| None` | 目标 worker session；profile 新建路径在分配后填 | `None` |
| `session_id` | `SessionId \| None` | 目标会话号；在册路径取描述符，新建路径取 `SessionHandle` | `None` |
| `phase` | `str` | `admitted` / `session_ready` / `occupied` / `prompted` / `running` | 无 |
| `newly_created` | `bool` | 本次是否新请求创建了 session | `False` |
| `dispatch_tries` | `int` | 本次出队前的重试次数，回滚时写回 | `0` |
| `trace_id` | `TraceId` | 本次派发的追踪号 | 无 |
| `admitted_at` | `Timestamp` | 开始派发的时间 | 无 |
| `cancel_requested` | `bool` | 外部撤回时置位，步骤间检查 | `False` |

### 4.4 RoundWatch

一个已经进入 `running` 的轮次的观察记录，负责超时与去重。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 所属任务 | 无 |
| `agent_id` | `AgentId` | 正在跑的 worker session | 无 |
| `session_id` | `SessionId` | 轮次所在会话 | 无 |
| `round_id` | `RoundId` | 轮次号，回调去重用 | 无 |
| `trace_id` | `TraceId` | 本次轮次的追踪号 | 无 |
| `prompt_at` | `Timestamp` | 发出 `prompt` 的时间 | 无 |
| `deadline_at` | `Timestamp` | 任务截止时间 | 无 |
| `round_deadline_at` | `Timestamp` | 本轮次截止时间，取 `PromptTicket.deadline_at` | 无 |
| `cancel_requested` | `bool` | 调度核心已发起取消时置位，用于区分取消来源 | `False` |
| `last_stop_reason` | `StopReason \| None` | 最近一次轮次结束原因 | `None` |

### 4.5 QuestionWatch

`question_id` 到任务的镜像，只用于权限超时收尾与待决策触发去重；`ask.pending` 的真正数据源仍是 ACP 客户端。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 问题号 | 无 |
| `task_id` | `TaskId` | 关联任务 | 无 |
| `agent_id` | `AgentId` | 发起请求的 worker | 无 |
| `session_id` | `SessionId` | 会话，超时后由 ACP 客户端取消 | 无 |
| `ask` | `PermissionAsk \| ElicitationAsk` | 问题快照，组待决策触发时取摘要 | 无 |
| `expires_at` | `Timestamp` | 问题到期时间，由 ACP 客户端判定并回调 | 无 |
| `trace_id` | `TraceId` | 升级时的追踪号 | 无 |
| `trigger_seq` | `Seq \| None` | 已写的 `awaiting_decision` 触发序号；`None` 表示尚未写 | `None` |
| `closed_at` | `Timestamp \| None` | 关闭时间；`None` 表示未关闭 | `None` |
| `outcome` | `str \| None` | `timeout` / `cancelled` / `terminal`；`None` 表示未关闭 | `None` |

### 4.6 TimerEntry 与 TimerKind

定时器堆里的一项。`due_at` 用单调时钟，避免系统时间跳变把超时提前或推后。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `due_at` | `float` | 到期的单调时钟秒 | 无 |
| `seq` | `int` | 同一时刻的决胜序号，按 arm 顺序 | 无 |
| `kind` | `str` | 见下方 `TimerKind` | 无 |
| `task_id` | `TaskId \| None` | 关联任务 | `None` |
| `question_id` | `QuestionId \| None` | 问题镜像清理用 | `None` |
| `round_id` | `RoundId \| None` | 轮次超时用 | `None` |
| `generation` | `int` | 代次，重新 arm 后旧项作废 | `0` |
| `active` | `bool` | 是否仍有效；懒删除用 | `True` |

`TimerKind` 取值：

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `DEADLINE` | `str` | 任务截止时间到期 | `"deadline"` |
| `ROUND_TIMEOUT` | `str` | 轮次执行超时 | `"round_timeout"` |
| `DISPATCH_RETRY` | `str` | 派发失败后的退避到点 | `"dispatch_retry"` |
| `LEAD_RETRY` | `str` | lead 投递冲突 / 不可用后的退避到点 | `"lead_retry"` |

### 4.7 TriggerGuard

本进程内对 lead 触发写入的去重标记；只在调度核心的单个运行期内有效，随进程消失。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `terminal_triggered` | `set[TaskId]` | 已写终态 lead 触发的任务号 | 空集 |
| `question_triggered` | `set[QuestionId]` | 已写 `awaiting_decision` 触发的问题号 | 空集 |

### 4.8 LeadDeliveryState

lead 投递泵的运行状态；只记投递进度与退避，不保存消息副本。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `running` | `bool` | 投递泵是否正在运行，保证单飞 | `False` |
| `need_again` | `bool` | 运行期间又有新触发，本轮结束后再跑一次 | `False` |
| `current_seq` | `Seq \| None` | 当前正在投递的触发序号 | `None` |
| `attempts` | `int` | 当前触发连续冲突 / 不可用次数 | `0` |
| `next_retry_at` | `Timestamp \| None` | 下次可重试时间 | `None` |
| `run_started_at` | `Timestamp` | 本次运行启动时间；投递泵跳过 `at` 早于它的上一轮遗留触发，不自动补投 | 无 |

### 4.9 AgentId 分配器

为通过 `new_worker_session` 新建的 worker session 分配在册名；不按 profile 名生成实例名，也不使用实例规则。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `next_seq` | `int` | 进程内单调递增序号 | `1` |
| `prefix` | `str` | 在册名前缀，默认 `w-` | `"w-"` |
| `reserved` | `set[AgentId]` | 已分配但尚未完成登记的名字，避免并发重名 | 空集 |

## 5. 存储/状态/协议契约

### 5.1 内存形态与生命周期

- **形态**：调度核心只有内存状态——`queue_index`（按 `(deadline, task_id)` 排序的队列）、`inflight_table`（`task_id → InflightRecord`）、`agent_reserve`（`AgentId → TaskId`）、`round_watch`（`task_id → RoundWatch`）、`question_index`（`question_id → QuestionWatch`）、`trigger_guard`、`lead_delivery_state`、`timer_service` 的堆，以及只读的 `SchedulerConfig`。没有 SQLite、没有文件、没有缓存副本。
- **为什么不在账本里**：队列位置、重试次数、轮次号与定时器都是进程内的调度事实；进程一死，它们要么失效（轮次号），要么可丢弃（队列与队列推进）。任务账本只存任务的权威状态，调度核心只存「怎么把它送到 worker 手里」。
- **生命周期**：hub 启动 → 读配置 → 建空表 → 运行期 `submit` / `dispatch` / 回调 / 定时器 → 关闭时停止定时器线程并清空内存。没有单独的 `close()` 接口，关闭由装配层协调。
- **条目的生灭**：`queue_index` 条目在 `submit` 时创建，在出队进入 `running`、取消、终态或放弃时删除；`InflightRecord` 从出队到进入 `running` 存在，失败回滚或成功后转为 `RoundWatch`；`RoundWatch` 在进入 `running` 时创建，在 `done` / `failed` / `cancelled` / `blocked` 时删除；`QuestionWatch` 在 `track_question` 时创建，在应答、超时、取消、会话关闭时关闭；`TimerEntry` 懒删除，`generation` 不匹配即作废。
- **启动语义**：新进程里所有内存表为空；调度核心不读任务账本的未完成任务，不重建队列、不恢复 `running` / `blocked`、不补投未投递的 lead 触发。账本里的旧任务与旧触发保持原样，由 lead 用 `task.status` / `task.list` 观察后重新派发、取消或按新任务处理。

### 5.2 队列、在飞表与定时器表

`queue_index` 的逻辑结构：

| 结构 | 键 | 值 | 一致性规则 |
| --- | --- | --- | --- |
| `entries` | `TaskId` | `QueueEntry` | 每个 `TaskId` 至多一条；只收录账本 `queued` 的任务 |
| `deadline_heap` | `(deadline, task_id)` | 无 | 全局按 `(deadline, task_id)` 升序；同一截止时间按 `task_id` 升序（FIFO）；不按 worker 分桶 |
| `by_worker`（排障视图） | `str` | `tuple[TaskId, ...]` | 仅用于测试与排障只读视图，不参与取队顺序 |

队列不区分「在册 session 名」与「profile 名」：`QueueEntry.worker` 保留 lead 点名原值，派发时先查注册表判断在不在册，未在册再按 profile 解释；同名既是在册 session 名又是 profile 名时以在册为准，不回落 profile。

`inflight_table`、`agent_reserve` 与 `round_watch`：

| 结构 | 键 | 值 | 一致性规则 |
| --- | --- | --- | --- |
| `inflight_table` | `TaskId` | `InflightRecord` | 一个任务至多一条在飞记录；`phase` 进入 `occupied` 前必须已设置 `agent_reserve`；进入 `running` 后转 `RoundWatch` 并删除 |
| `agent_reserve` | `AgentId` | `TaskId` | 同一 worker session 同时只有一个派发在飞；释放占用或回滚时清 |
| `round_watch` | `TaskId` | `RoundWatch` | 只对账本 `running` 的任务存在；`done` / `failed` / `cancelled` / `blocked` 时删除 |
| `question_index` | `QuestionId` | `QuestionWatch` | 同一 `question_id` 重复登记按首次内容处理；关闭后保留到清理条件触发 |

`timer_service`：

| 结构 | 键 | 值 | 一致性规则 |
| --- | --- | --- | --- |
| `heap` | `(due_at, seq)` | `TimerEntry` | 只有定时器线程弹出；`generation` 变化后旧项跳过 |
| `armed` | `(kind, task_id, round_id, question_id)` | `generation` | 同一逻辑定时器重复 arm 时递增代次，旧项作废 |
| `cv` | — | 条件变量 | `arm` / `disarm` / `close` 都要 `notify`，让线程重算等待时长 |

三张表之间的硬约束：

- **队列与账本**：`queue_index.entries` 里的每个任务，账本状态必须是 `queued`；进入 `running`、终态或取消后队列项必须删除。两者不一致时以账本为准，调度核心不做后台巡检修复。
- **在飞与占用**：`inflight_table` 的记录在 `phase` 进入 `occupied` 前必须已设置 `agent_reserve`；释放占用或回滚时两者一起清。
- **运行与定时器**：每个 `round_watch` 至少有一个有效定时器（`ROUND_TIMEOUT` 或 `DEADLINE`）；每个 `queued` 条目有一个 `DEADLINE`（以及有退避时的 `DISPATCH_RETRY`）；每个 `blocked` 任务有一个 `DEADLINE`。

### 5.3 调度相位与硬约束

调度核心内部用「相位」描述一次派发走到哪，它**不是** `TaskState`，只是补偿与并发的依据；对外状态仍以任务账本为准。

| 相位 | 持有的资源 | 允许的下一相位 | 触发者 | 对应账本状态 |
| --- | --- | --- | --- | --- |
| `QUEUED` | 队列项、`DEADLINE` 定时器 | `ADMITTED`、`CANCELLED`、`FAILED` | `submit` / `dispatch` / `cancel` / 截止到期 | `queued` |
| `ADMITTED` | 队列项已出队、`agent_reserve`、派发记录 | `OCCUPIED`（在册或复用 session）、`SESSION_READY`（新建 session）、`QUEUED`、`FAILED` | 四项校验通过 / 失败 | `queued` |
| `SESSION_READY` | 新 session 句柄、已登记或待登记的注册表行 | `OCCUPIED`、`QUEUED`、`FAILED` | `register` 成功或失败 | `queued` |
| `OCCUPIED` | 注册表占用 | `PROMPTED`、`QUEUED`、`FAILED` | `prompt` 成功或失败 | `queued` |
| `PROMPTED` | 已发出轮次 | `RUNNING`、`QUEUED`、`FAILED` | `transition(running)` 成功或失败 | `queued` |
| `RUNNING` | `RoundWatch`、`ROUND_TIMEOUT`、`DEADLINE` | `BLOCKED`、`DONE`、`FAILED`、`CANCELLED` | 轮次结束 / 权限超时 / 截止与轮次超时 / 撤回 / `task.complete` | `running` |
| `BLOCKED` | 注册表占用、`DEADLINE` | `DONE`、`FAILED`、`CANCELLED` | 权限超时后等待 / 截止到期 / 会话关闭 / 撤回 | `blocked` |
| 终态 | 无 | — | — | `done` / `failed` / `cancelled` |

两条派发路径的相位序列：在册或复用 session 为 `ADMITTED → OCCUPIED → PROMPTED → RUNNING`；新建 session 为 `ADMITTED → SESSION_READY → OCCUPIED → PROMPTED → RUNNING`。相位只用于补偿定位与并发判定，取值不要求单调。

硬约束：

- **C1 的落点**：调度核心不判断终态；它调用 `transition`，由任务账本拒绝「终态到任何状态」。调度核心看到 `conflict` 就停止补偿并记录，不重试同一迁移。
- **C2 的落点**：`agent_reserve` 防本地并发，注册表 `occupy` 防跨部件竞争，任务账本 `ux_tasks_active_assignee` 兜最后一道。三者都通过，才算占用成功。
- **不允许半占用**：`occupy` 成功之后的任何失败路径都必须调 `release`；`occupy` 失败则不调 `release`（避免误清别人刚拿到的占用），但必须清掉自己的 `agent_reserve`。`InflightRecord.phase` 是补偿的唯一依据。
- **不允许卡在 `running`**：进入 `running` 时同时 arm `ROUND_TIMEOUT` 与 `DEADLINE`；轮次结束 `end_turn` 不解除定时器；任务 `blocked` 时保留 `DEADLINE`。任何 `running` / `blocked` 任务至少有一个有效定时器或一个待处理回调。
- **一个任务一个在飞**：`inflight_table` 的 `task_id` 唯一；重复 `dispatch` 返回 `queued`（`reason = inflight`），不重复发 `prompt`。
- **一个 worker session 一个任务**：`agent_reserve` 与注册表 `occupy` 同时守住；profile 新建路径在 `register` 后、`prompt` 前完成 `occupy`。
- **新建 session 未被使用时的清理**：`new_worker_session` 返回后、`register` 之前，如果任务已经终态或撤回，调度核心调 ACP 客户端 `close(session, reason, meta)` 清理新会话，不写注册表、不进入占用；已经登记且处于空闲的 session 不因派发失败而关闭，可被后续同 profile 任务复用。
- **终态触发唯一**：终态收尾经 `trigger_guard.terminal_triggered` 去重，同一任务在一次运行期只写一条终态 lead 触发；`awaiting_decision` 按 `question_id` 去重，同一问题只写一条。

### 5.4 时间、标识与重试口径

- **两套时钟**：任务截止时间用墙钟（ISO 8601 UTC 毫秒字符串，来自 `TaskSpec.deadline`）；定时器堆用单调时钟（`time.monotonic()`）。arm 时把「截止时间 − 当前 UTC」换算成单调时长；系统时间跳变不会提前或推后已 arm 的超时。
- **排序键**：`(deadline, task_id)`。`deadline` 是固定格式的 UTC 字符串，字典序即时间序；同一截止时间按 `task_id` 升序，等价于按创建顺序 FIFO。不引入优先级字段，lead 的紧急程度用截止时间表达；队列是全局单队列，不按 worker 分桶。
- **标识**：`round_id` 由 ACP 客户端在 `PromptTicket` 中返回，格式与生成归 ACP 客户端；调度核心按原值比对，迟到回调靠它丢弃。`TimerEntry.seq` 是调度核心内单调递增整数；`trace_id` 由调用方传入，回调缺失时由调度核心按入口生成仅用于本次审计的值。
- **重试计数**：`QueueEntry.dispatch_tries` 是派发重试计数，只在内存，不写任务账本 `attempts`；进入 `running` 前的每次可重试失败加一，成功进入 `running` 后随队列项删除。`Task.attempts` 是任务账本里「进入 `running` 的次数」，调度核心不改写它。
- **退避**：同一任务第 n 次可重试失败后的等待为 `min(backoff_base_s × 2^(n-1), backoff_max_s)`；退避期间 `QueueEntry.next_attempt_at` 生效，队列推进跳过未到期条目；到期由 `DISPATCH_RETRY` 唤醒。lead 投递冲突 / 不可用的退避使用 `lead_retry_base_s` 到 `lead_retry_max_s`，同样按连续失败次数增长。
- **幂等键**：`submit` 按 `task_id` 幂等；`release_agent` 按 `agent_id` 幂等；`on_round_finished` 按 `round_id` 去重；`track_question` / `on_permission_timeout` 按 `question_id` 去重；`cancel` 对已终态返回 `conflict`，由 MCP 工具面的 `client_request_id` 覆盖请求重试。
- **启动不恢复**：内存重试计数、退避时间、轮次号与投递进度都不持久化；新进程从空表开始，不自动重派库里旧任务，也不补投旧触发。
- **启动水位**：调度核心在初始化时记录 `run_started_at`；投递泵只投递 `LeadTrigger.at >= run_started_at` 的触发。上一轮遗留的未投递触发（`at < run_started_at`）即使被 `pending_lead_triggers` 返回也跳过，不调用 `mark_lead_trigger_delivered`，从而兑现「重启不自动补投触发」。

### 5.5 配额与边界

| 项 | 上限 | 超限行为 |
| --- | --- | --- |
| 队列项 | `queue_capacity`（1024） | `submit` 返回 `TaskReceipt(accepted=false, error=unavailable)`，不入队；账本任务仍 `queued`，由 lead 取消或稍后重试 |
| 同时在飞派发 | `max_inflight_dispatch`（64） | 新的队列推进暂缓排入；已在上限的任务等待释放或失败退避 |
| 自动重派次数 | `max_dispatch_tries`（5） | 超过后 `transition(queued→failed, dispatch_exhausted)`，写 `task_failed` 触发并 `wake_task` |
| 问题镜像告警阈值 | `max_question_watches`（256） | 超过只记告警日志；`track_question` 仍登记最小映射，保证 `on_permission_timeout` 能把任务置 `blocked` |
| 派活 prompt | 由 `TaskSpec` 字段上限决定（goal 8 KiB、acceptance 2 KiB） | 不额外截断；拼接文本不超过字段之和加固定头尾 |
| `transition.cause` | 512 B（top_design 9） | 调度核心构造的 cause 截断到 512 B，保留前缀与任务号 |
| 任务截止时间 | 引用 `TaskSpec.deadline` | 到期按 9.3 置 `failed` |
| 派发退避 | `backoff_base_s` 到 `backoff_max_s` | 指数退避后封顶，不无限增长 |
| lead 投递退避 | `lead_retry_base_s` 到 `lead_retry_max_s` | 冲突 / 不可用期间不丢弃触发，退避后重试 |
| 会话关闭回调去重 | 按 `session_id` | 与当前登记不一致的迟到关闭回调忽略 |

### 5.6 错误映射与派发结果

调度核心只返回 [top_design.md](../top_design.md) 第 8 节已定义的错误码，不发明新码；`DispatchOutcome.error` 用 `ErrorEnvelope` 承载。

| 错误码 | 触发点 | 调用方该怎么做 |
| --- | --- | --- |
| `invalid_argument` | `task_id` 非正整数、`Task` 不在 `queued`、`worker` 为空、`reason` 超长、目标能力不覆盖任务要求 | 修参数或重新建任务；不要同参数循环重试 |
| `not_found` | `task_id` 不在账本、`agent_id` 不在册、目标既不在册也不是宿主 profile | 用 `task.status` / `agent.list` 刷新；确认 lead 点名 |
| `conflict` | 任务已终态、已在飞、账本迁移不合法、问题已答或已超时、worker 忙 | 刷新状态；不要循环重试 |
| `unavailable` | 队列满、账本 / 注册表写失败、runtime 宿主 ACP 入口不可用、worker session 不可用、hub 正在关闭 | 退避重试；lead 可改派 |
| `timeout` | `prompt` 或 `new_worker_session` 超过配置超时 | 按失败补偿；不要把超时当成功 |
| `denied` | 调度核心不产生；权限拒绝由 ACP 客户端处理 | — |
| `internal` | 未预期异常 | 带 `trace_id` 报给 lead，查 hub 日志 |

`DispatchOutcome.status` 的三种回答与 `reason` 的关系：

- `dispatched`：成功发轮次并进入 `running`，带 `agent_id`，不带错误与 `reason`。
- `queued`：任务仍在队列等待，带 `retry_at`（若已安排下次尝试）；`reason` 取 `busy`（目标 session 或任务占用忙）、`offline`（目标 session 离线或宿主入口 / 创建 session 不可用）、`backoff`（仍在退避窗口内）、`inflight`（同一任务已有在飞派发）。这些错误一般对应 `conflict` 或 `unavailable`。
- `rejected`：本次不派发且不等待自动重试；`reason` 取 `not_registered`（worker 名字既不在册也不是宿主 profile）、`capability`（目标能力不覆盖）、`terminal`（任务已终态）、`inflight`（任务已进入 `running` / `blocked`，不再重复派发）。这些结果会由调度核心按 9.1 转成终态 `failed` 并写 `task_failed` 触发，或在调用方重试时返回冲突。

失败补偿后进入终态时，任务置 `failed` 的 cause 取对应短句：`dispatch_exhausted`、`worker_not_registered`、`capability_mismatch`、`deadline_exceeded`、`round_error`、`round_limit`、`round_cancelled`、`round_timeout`、`session_closed`。任务账本写入失败（`unavailable` / `conflict`）时调度核心停止当前补偿并记日志，不绕过账本改状态。

### 5.7 启动、重启与关闭

**启动**：

1. 装配层先打开任务账本与注册表；注册表按自身规则把上一运行留下的行置 `offline` 并清空占用与 `session_id`。
2. 调度核心读配置，建空表，启动 `timer_service` 线程；不读任务账本的未完成任务，不重建队列与问题镜像。
3. 启动完成后才开放 `submit` / `dispatch` / `cancel` 与回调入口。

**重启语义**：

- 调度核心不自动恢复：库里仍有 `queued` / `running` / `blocked` 任务时，新进程不自动派发、不自动置失败、不自动补投 lead 触发、不自动重建 worker session。
- 未投递的 `lead_triggers` 仍在账本里；`pending_lead_triggers` 只返回未投递且用户任务仍 `open` 的行，调度核心的投递泵在运行期被新触发或定时器唤醒时按它读取，并由 `trigger_guard` 与账本投递状态共同避免本次运行内重复写终态触发。已结束用户任务的未投递触发保留在表中但不返回、不投递。
- worker session 重建、队列恢复、自动补充投递、跨重启的幂等去重属于 [proposal.md](../proposal.md) 的容灾范围。

**关闭**：

- 装配层先停止接收新的 MCP 调用，再调停止流程；调度核心停止接受 `submit` / `dispatch` / `cancel`（返回 `unavailable`）。
- 停止 `timer_service` 线程（`close` 后 `join`），不再触发到期动作。
- 等在飞派发最多 `shutdown_drain_s`；未完成的派发按 9.1 回滚到 `queued` 或终态收尾，不把任务留在 `prompted`。
- 不主动把账本里的 `running` 改成 `failed`，也不把 `blocked` 改成其他状态；这些任务留给 lead 观察、取消或重新派发。关闭不写额外的调度审计。

### 5.8 lead 触发投递契约

- **触发写入**：终态（`done` / `failed` / `cancelled`）由 `finalize_terminal` 写一条 `task_done` / `task_failed` / `task_cancelled`；待决策由 `track_question` 写一条 `awaiting_decision`。两者都先调账本 `append_lead_trigger(user_task_id, task_id, kind, at, meta)`，由账本校验用户任务仍 `open`；调度核心不直接写表。
- **顺序与来源**：投递泵按 `lead_triggers.seq` 升序调用 `pending_lead_triggers(limit=50)`，一次只处理队首一条；账本已过滤掉用户任务非 `open` 的行。`at < run_started_at` 的上一轮遗留触发跳过且不标记，其余按顺序处理。`LeadNotice` 由调度核心从 `user_tasks.request`、`Task`、`TaskResult` 与 `TaskEvent` 组装，不落库、不另存消息副本，也不维护通知计数。
- **消息字段**：`kind` 与触发种类一致；`task_state` 取组装时的 `Task.state`；`request` 取 `UserTask.request` 完整原文，不摘要、不截断；`result` 仅 `task_state = done` 时取 `TaskResult`；`reason` 在 `failed` / `cancelled` 时取最近一条 `TaskEvent.cause`，`done` 与 `awaiting_decision` 为 `None`（待决策详情由 lead 调 `ask.pending(task_id)` 读取）；`at` 取触发记录的生成时间。
- **投递**：调用 ACP 客户端 `notify_lead(notice, meta)`；`LeadDelivery.status = delivered` 时调用 `mark_lead_trigger_delivered(seq, delivery.at, meta)`，然后继续下一条；`conflict` / `unavailable` 时触发留在 `lead_triggers`，记录退避并 arm `LEAD_RETRY`，不跳过当前 `seq` 去投后续触发，也不改变已定任务状态。
- **与用户任务结束的关系**：用户任务结束后未投递的触发不再投递（`pending_lead_triggers` 不再返回）；`append_lead_trigger` 本身不再生成新触发。账本不删除这些行，记录到 13.2。
- **单飞与重入**：`lead_delivery_pump` 在任一时刻只有一个在跑；运行期间新增触发只置 `need_again`，本轮结束后再跑。投递不阻塞任务状态迁移与 `release_agent` / `on_round_finished` 同步返回。
- **与 `wake_task` 的关系**：任务终态后调度核心调用 `wake_task(task_id, TaskView)` 唤醒 `task.wait` 等待者；`wake_task` 不依赖 lead 投递是否成功，也不代表 lead 已收到触发。投递失败不回滚终态，也不重复唤醒。

## 6. 身份与权限

调度核心不认证、不鉴权，只信任进程内固定调用方；它靠调用路径与状态判定守住数据约束，不替代 MCP 工具面的权限矩阵。

### 6.1 允许的调用方

| 调用方 | 可调接口 | 身份来源 | 说明 |
| --- | --- | --- | --- |
| MCP 工具面 `task.assign` | `submit` | MCP 连接绑定的 `lead` 角色；`meta.actor` 透传 | 只有 lead 能派活；worker 不能 `task.assign` |
| MCP 工具面 `task.cancel` | `cancel` | 同上 | 只有 lead 能撤回 |
| MCP 工具面 `task.complete` 之后 | `release_agent` | 任务账本 `assignee` 已 `done` | 释放占用；工具面不直接改注册表 |
| 调度核心自身 / 队列推进 | `dispatch` | 进程内调用；`meta.actor` 记 `hub` | 正常派发由 `submit` 与队列推进触发；不对 MCP / Agent 暴露 |
| ACP 客户端 | `on_round_finished`、`on_session_closed`、`on_permission_timeout`、`track_question` | 回调注册；`round_id` / `session_id` / `question_id` 反查 | 只有 ACP 客户端知道轮次、会话关闭与问题 |
| 装配层 | 注册 `wake_task` 回调、注入宿主 profile 入口 | 进程内组合 | 装配层把 ACP 回调与 MCP 工具面接到调度核心 |
| 定时器 | 内部到期函数 | 进程内；只投递 `TimerEntry` | 到期动作在事件循环线程执行，不直接改状态 |

参数里的 `meta.actor` **不可信**，只用于审计；真正的授权来自「哪个对象持有调度核心引用」与 MCP 工具面的角色矩阵。调度核心不暴露成 MCP 工具、不开网络端口、不接受 Agent 直接调用；worker 不能通过任何参数把任务派给自己或别人。

回调参数不含 `RequestMeta` 时，调度核心按入口构造 `RequestMeta(trace_id=..., actor="hub", client_request_id=None)`：`on_round_finished` 优先取 `RoundOutcome.trace_id`，`track_question` 取入参 `trace_id`，其余按任务号或会话号生成仅用于本次审计的追踪号；不把外部参数里的身份字段作为授权依据。

### 6.2 线程与调用纪律

- **调度线程只有一个**：所有调度决策、任务账本 / 注册表调用、ACP 调用与状态改写都在 hub 事件循环线程上执行；`sched_lock`（`asyncio.Lock`）只保护「纯内存的多步判定」，临界区里不 `await`、不调任务账本、不调 ACP。
- **定时器线程只有一个**：`timer_service` 用一条独立线程维护 `heapq` 与 `threading.Condition`；它只计算下一个到期时刻，到点用 `loop.call_soon_threadsafe(on_timer, entry)` 把控制权交回事件循环。它不读 `queue_index`、不调任务账本 / 注册表、不改任务状态。
- **回调整体在事件循环线程同步执行**：`on_round_finished` / `on_session_closed` / `track_question` / `on_permission_timeout` 由 ACP 客户端在 hub 事件循环里调用，函数体做去重与短调用（任务账本读 / 写、定时器 arm），不 `await`、不 `sleep`；如果调用者不是事件循环线程，先把回调闭包用 `loop.call_soon_threadsafe` 排回事件循环。
- **通知投递不阻塞入口**：`notify_lead` 是 `async`，而 `release_agent` 与回调入口是同步的。这些入口把 `lead_delivery_pump` 包成事件循环上的任务提交，不 `await`、不阻塞；`LeadDelivery` 到达后由投递泵更新触发投递状态并记审计。投递失败不回滚已经提交的状态迁移。
- **`release_agent` 是同步处理入口**：它读注册表、任务账本与结果，写触发并排投递泵，必须在事件循环线程执行；如果调用线程不是事件循环线程，先 `call_soon_threadsafe` 排回事件循环。
- **同步调用的阻塞边界**：任务账本 `task` / `transition` / `result` / `events` / `user_task` 与注册表 `get` / `page` / `occupy` / `release` / `mark_offline` 都是同步调用，单次有界（任务账本受自身 busy 超时约束）；不得在持有 `sched_lock` 时调用，也不得在定时器线程调用。ACP 的 `new_worker_session` / `prompt` / `cancel` / `close` 是 `await`，受配置超时约束，调用期间不持有 `sched_lock`。
- **可以同时向多个 worker 派发**：不同任务的 `dispatch` 是事件循环上的独立任务，`new_worker_session` / `prompt` 的等待可以重叠；`sched_lock` 只保证「取队 + 预留 session + 登记在飞」这一段串行。同一个 session 由 `agent_reserve` 与注册表 `occupy` 双重串行，不会同时拿到两个任务。
- **不重入**：`dispatch` 内部不再调用 `queue_pump`；`compensate_dispatch` 只做回滚，不再发起新的派发。需要重试时由 `compensate_dispatch` 放回队列并 arm `DISPATCH_RETRY`，由 `on_timer` → `queue_pump` 重新触发。
- **锁顺序**：`sched_lock` → `timer_service.cv` 是唯一允许的嵌套顺序；不得反过来，也不得在持有 `timer_service.cv` 时调调度核心函数。
- **日志**：只记 `task_id`、`agent_id`、`question_id`、`seq`、相位、错误码与耗时；不记 `goal`、`acceptance`、用户任务原文、结果摘要与 prompt 正文。

## 7. 接口规格

约定：`meta` 是 [top_design.md](../top_design.md) 5.3 的 `RequestMeta`；调度核心用 `trace_id` 与 `actor` 写审计，`client_request_id` 不参与调度去重（写操作按任务号与状态幂等）。`submit` / `dispatch` / `cancel` 是 `async`，由事件循环上的调用方 `await`；`on_round_finished`、`on_session_closed`、`track_question`、`on_permission_timeout` 与 `release_agent` 是同步入口，在事件循环线程执行并返回。

### 7.1 submit

```python
async submit(task: Task, meta: RequestMeta) -> TaskReceipt
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task` | `Task` | 任务账本已建好、状态为 `queued` 的任务 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

- 返回：`TaskReceipt(task_id, state = queued, accepted = true)`；队列满、关闭或任务不在 `queued` 时 `accepted = false` 并在 `error` 里给原因。
- 错误：`invalid_argument`（`task.state` 不是 `queued`、`worker` 为空）、`conflict`（同一 `task_id` 已是终态或已进入 `running` / `blocked`）、`unavailable`（队列满、hub 关闭、任务账本不可用）、`internal`。
- 幂等：**按 `task_id` 幂等**。同一任务重复 `submit` 返回同一 `TaskReceipt`，不产生第二条队列项，也不重复 arm 截止定时器；不同 `Task` 用同一 `task_id` 属于调用方 bug，返回 `conflict`。
- 备注：`task` 由 MCP 工具面先调任务账本 `create_task` 得到；`submit` 不建任务、不改账本状态。`QueueEntry.worker` 直接取 `task.spec.worker`，入队时不做存在性判断——目标是否存在由 `dispatch` 的 `admit_dispatch` 判。`submit` 成功后排一次 `queue_pump`（不等待结果）；返回的 `queued` 只表示「已纳入调度」，不表示「已派发」。`meta.trace_id` 会写进 `sched.submit` 与后续 `dispatch` 的审计，MCP 的 `tools/call` 记录可以用同一个值串起来。

### 7.2 dispatch

```python
async dispatch(task_id: TaskId, meta: RequestMeta) -> DispatchOutcome
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要派发的任务 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

- 返回：`DispatchOutcome`。成功进入 `running` 时 `status = dispatched` 并带 `agent_id`；可重试或需排队时 `status = queued` 并带 `reason` / `retry_at`；终态、参数非法、目标不存在或能力不覆盖时 `status = rejected` 并带 `error`。第 5.6 节给出 `status` / `reason` / 错误码的完整对应。
- 错误：`invalid_argument`、`not_found`、`conflict`、`unavailable`、`timeout`、`internal` 均放在 `DispatchOutcome.error`；预期内失败不向调用方抛异常。
- 幂等：**不重复派发**。同一任务已有 `InflightRecord` 时返回 `queued`（`reason = inflight`），不再 `occupy`、不再 `prompt`；同一任务已 `running` / `blocked` 时返回 `rejected`（`reason = inflight`），已终态时返回 `rejected`（`reason = terminal`）。
- 备注：`dispatch` 读取账本 `Task` 为准；`QueueEntry` 缺失时可在本次调用内按任务重建条目，但不启动后台恢复流程。正常路径由 `queue_pump` 调用，不对 MCP / Agent 暴露。点名在册 session 的路径先四项校验，再 `occupy → prompt → transition(running)`；点名 profile 的路径先 `worker_profiles()` 确认 profile 与能力，再 `page(AgentQuery(profile=name))` 找同 profile 空闲且能力覆盖的 session：找到就复用（走已登记路径），没有才 `new_worker_session(agent_id, profile, meta) → register → occupy → prompt → transition(running)`。`agent_id` 由调度核心分配，profile 名由 lead 点名原样传入；不传也不持有 `command` / `args` / `cwd` / `env`。任一步失败按 9.1 的补偿表回滚；`transition(running)` 失败时先 `cancel(session, reason, meta)` 再 `release`，不允许留下「worker 在跑、账本还是 `queued`」的半状态。`QueueEntry.dispatch_tries` 在可重试失败时递增并写退避；达到 `max_dispatch_tries` 时任务置 `failed(dispatch_exhausted)` 并写 `task_failed`；`capability` 与 `not_registered` 属不可重试，立即置 `failed` 并写触发。

### 7.3 on_round_finished

```python
def on_round_finished(task_id: TaskId, outcome: RoundOutcome) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 轮次所属任务 | 无 |
| `outcome` | `RoundOutcome` | 停止原因、错误、轮次号、会话、追踪号与结束时间 | 无 |

- 返回：`None`；处理在本调用内同步完成。
- 错误：无；未知任务、过期 `round_id`、任务已终态、`round_watch` 对不上的一律忽略并记应用日志，不抛给 ACP 客户端。
- 幂等：**按 `round_id` 幂等**。同一 `round_id` 重复回调只处理第一次；没有 `round_id` 时按 `(task_id, session_id, stop_reason, finished_at)` 去重；对不上当前 `RoundWatch` 的旧回调直接丢弃。
- 备注：轮次结束**不等于任务完成**。`task.complete` 已经让账本 `done` 时，回调只清自己的 `RoundWatch` 与定时器；仍是 `running` 时：`stop_reason = end_turn` 保持 `running`，保留 `DEADLINE` 与 `ROUND_TIMEOUT`，等待 `task.complete`、截止或轮次超时；`max_tokens` / `max_turns` 按 `round_limit` 置 `failed`；`error` 按 `round_error` 置 `failed`；`cancelled` 时先看 `RoundWatch.cancel_requested`：调度核心自己撤的忽略，worker 自己取消的按 `round_cancelled` 置 `failed`。除 `end_turn` 外，失败路径都在迁移后写 `task_failed` 触发、排投递、调用 `wake_task` 并释放占用。本回调不带 `meta`：`trace_id` 从 `RoundOutcome.trace_id` 取，缺失时按 `task_id` 生成一个仅用于本次审计的值。

### 7.4 on_session_closed

```python
def on_session_closed(agent_id: AgentId, session_id: SessionId, reason: str) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 关闭的 worker session 在册名 | 无 |
| `session_id` | `SessionId` | 关闭的 ACP 会话号 | 无 |
| `reason` | `str` | 宿主报告关闭 / 丢失的原因，写审计 | 无 |

- 返回：`None`；处理在本调用内同步完成。
- 错误：无；`agent_id` 不在册、`session_id` 与该 `agent_id` 当前登记不一致、worker 已 `offline` 时忽略并记日志，不抛给 ACP 客户端。
- 幂等：**按 `(agent_id, session_id)` 幂等**。同一个关闭事件重复回调时，第一次已经 `mark_offline` 并清空 `session_id`，后续按已离线忽略。
- 备注：调度核心先用注册表 `get(agent_id)` 取当前描述符与 `current_task`，再用注册表 `mark_offline(agent_id, reason, meta)` 把 worker 置 `offline`（注册表会清空 `current_task` 与 `session_id`）。若 `current_task` 仍为活动任务（`running` / `blocked`），调度核心在 `mark_offline` 前或后按任务仍非终态判定，把任务 `transition(failed, cause=session_closed)`，再走终态收尾：写 `task_failed` 触发、排投递、清理轮次 / 问题镜像与定时器、调用 `wake_task`；不自动重建 session，不自动改派。若 `current_task` 对应的任务已是 `done` 但 `release_agent` 尚未处理（`task.complete` 与关闭回调竞态），调度核心用同一终态收尾函数补写 `task_done` 触发并唤醒，避免触发丢失。若没有活动任务，只置离线并写审计。worker session 被关闭后不自动重新创建，lead 需重新点名 profile 或创建新任务。

### 7.5 track_question

```python
def track_question(ask: PermissionAsk | ElicitationAsk, task_id: TaskId,
                   agent_id: AgentId, session_id: SessionId, trace_id: TraceId) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ask` | `PermissionAsk \| ElicitationAsk` | 升级中的问题快照，取 `question_id` 与 `expires_at` | 无 |
| `task_id` | `TaskId` | 问题所属任务 | 无 |
| `agent_id` | `AgentId` | 发起请求的 worker | 无 |
| `session_id` | `SessionId` | 会话，超时后由 ACP 客户端取消 | 无 |
| `trace_id` | `TraceId` | 升级时的追踪号 | 无 |

- 返回：`None`。
- 错误：无错误通道；问题缺失 `question_id`、任务已不在 `running` 时不登记镜像、只记日志；超过告警阈值只记日志，不拒绝登记，不抛给 ACP 客户端。
- 幂等：**按 `question_id` 幂等**。同一问题重复登记按首次内容处理，不覆盖 `task_id` / `session_id`，也不刷新 `expires_at`；已经写过 `awaiting_decision` 的问题不再写第二条触发。
- 备注：这是同步内部接口，由 ACP 客户端在升级权限 / elicitation 时调用，只写 `question_index` 与一条 `awaiting_decision` 触发，不写任务账本状态、不 arm 定时器；超时由 ACP 客户端负责，到期再调 `on_permission_timeout`。写触发前先读 `user_task`，只在用户任务仍 `open` 时调用账本 `append_lead_trigger`；写成功后登记 `trigger_guard.question_triggered` 并排 lead 投递泵。它不对 Agent 暴露，也不在 MCP 工具面登记。

### 7.6 on_permission_timeout

```python
def on_permission_timeout(question_id: QuestionId) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 已超时的待决策编号 | 无 |

- 返回：`None`；任务侧收尾在本调用内同步完成。
- 错误：无；找不到镜像、镜像已关闭、任务已不在 `running`、任务已终态时忽略并记日志，不抛给 ACP 客户端。
- 幂等：**按 `question_id` 幂等**。`QuestionWatch.closed_at` 非空后重复回调直接丢弃；`ask.answer` 与超时同时到达时以先关闭的一方为准，另一方由 ACP 侧记 `conflict`。
- 备注：前置条件是 ACP 客户端在升级时调过 `track_question`（见 7.5）；ACP 客户端在超时时**先**把问题从 `ask.pending` 的挂起表移除、给 worker `reject_once` 并 `session/cancel`，**再**调本接口。调度核心不重新裁决权限、不再次调用 `session/cancel`，只做三件事：把 `running` 任务 `transition(blocked, cause=permission_timeout)`、保留 `assignee` 与注册表占用、关闭自己的问题镜像并删除自己的 `RoundWatch`；`DEADLINE` 保留，`ROUND_TIMEOUT` 解除。**不重复写 lead 触发**：待决策触发已由 `track_question` 写入，C7 要求同一待决策至多一条；`blocked` 不是终态，不调用 `wake_task`。`blocked` 任务继续占着 worker session，直到 lead 取消、`deadline` 到期置 `failed` 或 session 关闭置 `failed`。本期没有 `blocked` 恢复排队的 MCP 工具：lead 补信息后用新的 `task.assign` 在同一 `user_task_id` 下建新子任务，旧 `blocked` 任务用 `task.cancel` 撤回或等 `deadline` 失败；相关取舍见 13.2。本回调不带 `meta`：`trace_id` 从 `QuestionWatch.trace_id` 取，缺失时按 `question_id` 生成一个仅用于本次审计的值。

### 7.7 cancel

```python
async cancel(task_id: TaskId, reason: str, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要撤回的任务 | 无 |
| `reason` | `str` | 撤回原因，≤ 512 B，进 `transition.cause` | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方（lead 侧工具面） | 无 |

- 返回：`Ack(ok = true)`，任务置 `cancelled`。
- 错误：`not_found`（账本无此任务）、`conflict`（任务已终态）、`invalid_argument`（原因超长、`task_id` 非法）、`unavailable`（任务账本 / 注册表不可用、hub 关闭）、`internal`。
- 幂等：**不幂等为成功**。重复撤回返回 `conflict`（已终态）；MCP 工具面的 `client_request_id` 去重覆盖请求重试。
- 备注：按当前状态分支：`queued` 只删队列项、disarm 截止与退避定时器、`transition(queued → cancelled)`；`running` 先 `cancel(session, reason, meta)`（失败也继续），再 `transition(running → cancelled)`，再 `release`，清 `RoundWatch` 与所有定时器；`blocked` 不调 ACP `cancel`（权限超时时 ACP 已取消），`transition(blocked → cancelled)`，再 `release`、disarm `DEADLINE`，关闭问题镜像。释放后触发队列推进，让等待同 session 的其它任务有机会派发；不在取消路径里直接递归调用 `dispatch`。会话取消失败（`unavailable`）不回滚账本取消：任务已经不可能被接收结果，worker 若继续跑，它的 `task.complete` 会被任务账本以 `conflict` 拒绝。任务置 `cancelled` 后按 C7 写一条 `task_cancelled` lead 触发（用户任务仍 `open` 时），排投递并 `wake_task`；用户任务已结束则不投递。

### 7.8 release_agent

```python
def release_agent(agent_id: AgentId, meta: RequestMeta | None = None) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 要释放的 worker | 无 |
| `meta` | `RequestMeta \| None` | 追踪号与发起方；缺省时调度核心按 `hub` 补一个仅用于审计的 `RequestMeta` | `None` |

- 返回：`None`；读结果、写触发、释放与唤醒在本调用内同步完成；lead 投递泵按 6.2 排入事件循环，不阻塞返回。
- 错误：无；`agent_id` 不在册、任务账本不可用、注册表 `release` 返回 `not_found` 都只记日志，不抛给 MCP 工具面。
- 幂等：**幂等**。同一 `agent_id` 重复调用，第二次查到 `current_task = None`，直接返回；不重复写账本、不重复写审计、不重复写触发（`trigger_guard.terminal_triggered` 兜底）。
- 备注：它服务 `task.complete` 之后的主路径：MCP 工具面已经用任务账本 `attach_result` 把任务置 `done` 并写入结果，然后调用本接口。调度核心按注册表描述符取 `current_task`，读任务账本 `task` 与 `result`；任务状态 `done` 时先按 `user_task` 是否仍 `open` 读用户任务，再调 `append_lead_trigger(user_task_id, task_id, TASK_DONE, at, meta)`，经 `trigger_guard` 去重后写触发、排 lead 投递泵；随后调用 `release(agent_id, meta)` 清空占用（保留 `session_id`），清理该任务的轮次 / 问题镜像 / 定时器，最后调用 `wake_task(task_id, TaskView)`。若读到任务已是 `failed` / `cancelled`，只释放与清理，不重新迁移、不重复通知；若任务仍是 `running` / `blocked`（与 `task.complete` 的前置校验冲突，属于异常调用），只释放占用并记日志，不替它改状态。

## 8. 调用时序

画图与说明的规则：

- 参与者取自第 7 节列出的接口与第 3 节的设计结构；**参与本次调用的元素一个都不能省**。四项校验折叠在 `admit_dispatch` 一个参与者里，但文字步骤必须把「在册或 profile 可用」「空闲」「能力覆盖」「一 session 一任务」拆成独立编号。
- 每张图先写「过程 / 调用方 / 输入 / 输出」，再画图，再给编号步骤；**步骤条数与图中 `autonumber` 的消息条数相等**（`Note` 不占编号）。
- 每一步写清：① 输入来自前面哪一步的产出；② 对输入做了什么；③ 产出什么。第 1 步先把调用方与请求对象定义清楚。
- 图只画成功路径；失败分支、回滚与幂等命中的处理写在 7 的接口规格、9.1 与 9.2，不塞进每张图。lead 投递泵在 8.10 中按一次投递展开，投递是异步任务，不阻塞 `release_agent` 返回；其余终态入口复用同一投递泵。

### 8.1 submit

过程：一次入队；调用方：MCP `task.assign` 处理器；输入：已由任务账本建好的 `Task` 与 `RequestMeta`；输出：`TaskReceipt`，并排一次不等待结果的队列推进。

```mermaid
sequenceDiagram
    autonumber
    participant M as MCP 工具面
    participant S as submit
    participant Q as queue_index
    participant T as timer_service
    participant A as 审计日志

    M->>S: submit(task, meta)
    S->>S: 校验 state=queued、worker 非空、容量
    S->>Q: enqueue(QueueEntry)
    Q-->>S: 已入队或既有条目
    S->>T: arm(DEADLINE, task_id, deadline)
    T-->>S: TimerToken
    S->>S: 排一次 queue_pump（不等待）
    S->>A: emit(AuditRecord(sched.submit))
    S-->>M: TaskReceipt(task_id, queued, accepted=true)
```

1. MCP `task_assign` 处理器把任务账本 `create_task` 返回的 `Task`（含 `task_id`、`spec`、`state = queued`）与本次请求的 `RequestMeta` 交给 `submit`。
2. `submit` 按 7.1 校验：`task.state == queued`、`spec.worker` 非空、队列未满；输入是第 1 步的 `Task` 与配置，输出「通过」或 `invalid_argument` / `unavailable`。
3. 校验通过后，`submit` 用 `task.spec.worker` 作 `QueueEntry.worker`、`task.spec.deadline` 作排序第一关键字，构造 `QueueEntry` 并交给 `queue_index` 的 `enqueue`。
4. `queue_index` 在 `entries` 中按 `task_id` 查重，把 `(deadline, task_id)` 放入排序结构；已存在同一 `task_id` 时返回既有条目（幂等），否则返回「已入队」。
5. `submit` 向 `timer_service` arm 一个 `DEADLINE` 定时器，输入 `task_id` 与 `deadline − now` 的单调时长，输出 `TimerToken`。
6. `timer_service` 把 `TimerEntry(DEADLINE, task_id, due_at, generation)` 压入堆，`notify` 条件变量让定时器线程重算等待时长，返回 `TimerToken`。
7. `submit` 排一次 `queue_pump`，不等待其结果；此时任务可能还没被真正派发，也可能在下一个事件循环轮次就派出去。
8. `submit` 在内存写入成功后向审计日志投递 `AuditRecord(layer=sched, kind=sched.submit)`，参数只含 `task_id`、`worker`、`deadline`，不含任务正文。
9. `submit` 把 `TaskReceipt(task_id, state=queued, accepted=true)` 返回给 `task_assign`；队列满、关闭或任务状态不符时 `accepted=false` 并在 `error` 里带原因。

### 8.2 dispatch（点名在册 session）

过程：一次在册 session 目标派发；调用方：`queue_pump`；输入：`TaskId` 与 `RequestMeta`；输出：`DispatchOutcome(dispatched, agent_id)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as queue_pump / 调用方
    participant D as dispatch
    participant Q as queue_index
    participant I as inflight_table
    participant R as 注册表
    participant P as ACP 客户端
    participant K as 任务账本
    participant T as timer_service
    participant A as 审计日志

    C->>D: dispatch(task_id, meta)
    D->>Q: claim(task_id)
    Q-->>D: QueueEntry(worker, deadline, dispatch_tries)
    D->>K: task(task_id)
    K-->>D: Task(queued, spec)
    D->>I: put(DispatchRecord(admitted, agent_id))
    I-->>D: DispatchRecord
    D->>R: get(worker)
    R-->>D: AgentDescriptor(idle, capabilities)
    D->>D: 四项校验：在册、空闲、能力覆盖、一 session 一任务
    D->>R: occupy(agent_id, task_id, meta)
    R-->>D: true
    D->>I: phase=occupied
    D->>P: prompt(session_id, text, meta, task_id, timeout_s)
    P-->>D: PromptTicket(round_id)
    D->>I: phase=prompted
    D->>K: transition(task_id, running, cause, at, meta, assignee)
    K-->>D: TaskEvent(running)
    D->>I: phase=running，建 RoundWatch
    D->>T: arm(DEADLINE, ROUND_TIMEOUT)
    T-->>D: TimerToken[]
    D->>A: emit(AuditRecord(sched.dispatch))
    D-->>C: DispatchOutcome(dispatched, agent_id)
```

1. `queue_pump` 把 `task_id` 与 `RequestMeta` 交给 `dispatch`；`meta` 里带本次派发的 `trace_id`，第 1 步输出本次派发的调用的起点。
2. `dispatch` 向 `queue_index` 调 `claim(task_id)`，输入是任务号；`claim` 是原子操作：找到条目则出队并返回，找不到或已出队则返回空。
3. `queue_index` 返回 `QueueEntry(worker, deadline, dispatch_tries)`；返回空时 `dispatch` 以任务账本为准继续，仍 `queued` 则按任务重建条目，否则按 5.6 返回。
4. `dispatch` 向任务账本 `task(task_id)` 读取任务，输入是第 3 步确认的任务号。
5. 任务账本返回 `Task(queued, spec)`；`dispatch` 确认任务仍是 `queued`，否则按终态或 `running` / `blocked` 返回 `rejected`。
6. `dispatch` 向 `inflight_table` 写入 `DispatchRecord(phase=admitted, agent_id)`，输入是第 3 步的条目与第 5 步的任务；这一步是本地并发的闸门。
7. `inflight_table` 返回已登记的 `DispatchRecord`；同一 `task_id` 已有记录时 `dispatch` 直接返回 `queued(reason=inflight)`，不重复走后续步骤。
8. `dispatch` 向注册表 `get(worker)`，输入是 `QueueEntry.worker`，输出该名字的 `AgentDescriptor` 或 `None`。
9. 注册表返回 `AgentDescriptor(idle, capabilities)`；返回 `None` 且名字是 profile 时转入 8.3 / 8.4；名字既不在册也不是 profile 时按 `not_registered` 失败。
10. `dispatch` 对第 9 步的描述符执行四项校验：在册（或 profile 可用）、空闲（`state=idle` 且 `current_task=None`）、能力覆盖（`TaskSpec.capabilities` 是描述符能力的子集）、一 session 一任务（任务无在飞记录且目标无活动任务）；全部通过输出「通过」。
11. `dispatch` 调注册表 `occupy(agent_id, task_id, meta)`，输入是第 9 步的 `agent_id` 与任务号；`occupy` 成功才继续。
12. 注册表返回 `true`；返回 `false` 时 `dispatch` 按 `busy` 或 `conflict` 回滚，不调 `release`、清 `agent_reserve`。
13. `dispatch` 更新 `DispatchRecord.phase=occupied`，表示已持有注册表占用。
14. `dispatch` 调 ACP 客户端 `prompt(session_id, text, meta, task_id, timeout_s)`，输入是第 12 步占用的会话、第 5 步任务构造的派活 prompt、`task_id` 与配置的轮次超时。
15. ACP 客户端返回 `PromptTicket(round_id)`；提交成功不等于轮次完成，`round_id` 来自该回执。
16. `dispatch` 更新 `DispatchRecord.phase=prompted`，暂存 `round_id`。
17. `dispatch` 调任务账本 `transition(task_id, running, cause, at, meta, assignee=agent_id)`，输入是第 15 步回执确认后的任务号与目标；迁移失败先 `cancel(session)` 再 `release`，按 9.1 回滚。
18. 任务账本返回 `TaskEvent(running)`；这是任务账本里第一次承认该任务在跑。
19. `dispatch` 把 `InflightRecord.phase` 置为 `running`，创建 `RoundWatch`（含 `round_id`、`session_id`、`prompt_at`、`deadline_at`、`round_deadline_at`），删除在飞记录。
20. `dispatch` 向 `timer_service` arm `DEADLINE` 与 `ROUND_TIMEOUT`，输入是第 5 步任务的截止时间与第 15 步回执的轮次截止时间。
21. `timer_service` 返回 `TimerToken[]`；这些定时器保证 `running` 任务至少有一个出口。
22. `dispatch` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.dispatch)`，参数含 `task_id`、`agent_id`、`profile`、相位与 `round_id`，不含任务正文。
23. `dispatch` 把 `DispatchOutcome(dispatched, agent_id)` 返回给 `queue_pump`；提交成功后轮次在后台执行，结果经 `on_round_finished` 或 `task.complete` 回来。

### 8.3 dispatch（点名 profile，复用空闲 session）

过程：一次 profile 目标派发，在 registry 中找到同 profile 空闲 session；调用方：`queue_pump`；输入：`TaskId` 与 `RequestMeta`；输出：`DispatchOutcome(dispatched, agent_id)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as queue_pump / 调用方
    participant D as dispatch
    participant Q as queue_index
    participant I as inflight_table
    participant R as 注册表
    participant P as ACP 客户端
    participant K as 任务账本
    participant T as timer_service
    participant A as 审计日志

    C->>D: dispatch(task_id, meta)
    D->>Q: claim(task_id)
    Q-->>D: QueueEntry(worker, deadline, dispatch_tries)
    D->>K: task(task_id)
    K-->>D: Task(queued, spec)
    D->>R: get(worker)
    R-->>D: None（未在册）
    D->>P: worker_profiles()
    P-->>D: tuple[WorkerProfile, ...]
    D->>D: 匹配 profile，校验能力覆盖
    D->>R: page(AgentQuery(profile=name))
    R-->>D: AgentPage(agents)
    D->>D: 选一个 idle 且能力覆盖的同 profile session
    D->>I: put(DispatchRecord(admitted, agent_id))
    I-->>D: DispatchRecord
    D->>R: occupy(agent_id, task_id, meta)
    R-->>D: true
    D->>I: phase=occupied
    D->>P: prompt(session_id, text, meta, task_id, timeout_s)
    P-->>D: PromptTicket(round_id)
    D->>I: phase=prompted
    D->>K: transition(task_id, running, cause, at, meta, assignee)
    K-->>D: TaskEvent(running)
    D->>I: phase=running，建 RoundWatch
    D->>T: arm(DEADLINE, ROUND_TIMEOUT)
    T-->>D: TimerToken[]
    D->>A: emit(AuditRecord(sched.dispatch))
    D-->>C: DispatchOutcome(dispatched, agent_id)
```

1. `queue_pump` 把 `task_id` 与 `RequestMeta` 交给 `dispatch`，输入是到期队列项对应的任务与本次请求的追踪号。
2. `dispatch` 向 `queue_index` 调 `claim(task_id)`，输入是任务号；`claim` 出队并返回条目或空。
3. `queue_index` 返回 `QueueEntry(worker, deadline, dispatch_tries)`；空时以任务账本为准重建条目后继续。
4. `dispatch` 向任务账本 `task(task_id)` 读取任务，输入是第 3 步确认的任务号。
5. 任务账本返回 `Task(queued, spec)`；`dispatch` 确认任务仍是 `queued`。
6. `dispatch` 向注册表 `get(worker)`，输入是 `QueueEntry.worker`，判断该名字是否已有在册 session。
7. 注册表返回 `None`（未在册），说明需要按 runtime 宿主 profile 解释；若描述符存在则走 8.2。
8. `dispatch` 调 ACP 客户端 `worker_profiles()`，输入是本次派发的追踪号，读取 runtime 宿主预定义的只读 worker profile 目录。
9. ACP 客户端返回 `tuple[WorkerProfile, ...]`；读取失败或不可用时按 `offline` 排队退避，不把任务派给猜测的目标。
10. `dispatch` 在返回的 profile 列表中匹配 `QueueEntry.worker` 名字并校验 `TaskSpec.capabilities` 被 profile 的 `capabilities` 覆盖；不匹配或能力不足时按 5.6 失败处理。
11. `dispatch` 调注册表 `page(AgentQuery(profile=name))`，输入是第 10 步匹配到的 profile 名；`AgentQuery` 只有 `profile` 与 `capability` 字段，空闲判定由调度核心在本步之后过滤。
12. 注册表返回 `AgentPage(agents)`，含该 profile 的当前 worker session 快照。
13. `dispatch` 从第 12 步的 `agents` 中过滤 `state=idle`、`current_task=None`、能力覆盖 `TaskSpec.capabilities` 的 session，按 `agent_id` 升序取第一个；找不到时转入 8.4。
14. `dispatch` 向 `inflight_table` 写入 `DispatchRecord(phase=admitted, agent_id)`，输入是第 13 步选中的 `agent_id`；已有同一 `task_id` 在飞记录时返回 `inflight`。
15. `inflight_table` 返回 `DispatchRecord`。
16. `dispatch` 调注册表 `occupy(agent_id, task_id, meta)`，输入是第 13 步选中的 session 与任务号；占用失败时按 `busy` 回滚，不调 `release`、清 `agent_reserve`。
17. 注册表返回 `true`，本次复用成功，不请求宿主新建 session。
18. `dispatch` 更新 `DispatchRecord.phase=occupied`。
19. `dispatch` 调 ACP 客户端 `prompt(session_id, text, meta, task_id, timeout_s)`，输入是第 17 步占用的会话、第 5 步任务构造的派活 prompt、`task_id` 与配置的轮次超时。
20. ACP 客户端返回 `PromptTicket(round_id)`。
21. `dispatch` 更新 `DispatchRecord.phase=prompted`。
22. `dispatch` 调任务账本 `transition(task_id, running, cause, at, meta, assignee=agent_id)`，输入是第 20 步确认后的任务号与目标。
23. 任务账本返回 `TaskEvent(running)`。
24. `dispatch` 把 `InflightRecord.phase` 置为 `running`，创建 `RoundWatch`，删除在飞记录。
25. `dispatch` 向 `timer_service` arm `DEADLINE` 与 `ROUND_TIMEOUT`，输入是第 5 步任务的截止时间与第 20 步回执的轮次截止时间。
26. `timer_service` 返回 `TimerToken[]`。
27. `dispatch` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.dispatch)`，参数含 `task_id`、`agent_id`、`profile`、`reused=true` 与 `round_id`，不含任务正文。
28. `dispatch` 把 `DispatchOutcome(dispatched, agent_id)` 返回给 `queue_pump`。

### 8.4 dispatch（点名 profile，新建 session）

过程：一次 profile 目标派发，没有同 profile 空闲 session，通过 ACP 请求 runtime 宿主创建；调用方：`queue_pump`；输入：`TaskId` 与 `RequestMeta`；输出：`DispatchOutcome(dispatched, agent_id)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as queue_pump / 调用方
    participant D as dispatch
    participant Q as queue_index
    participant I as inflight_table
    participant R as 注册表
    participant P as ACP 客户端
    participant H as runtime 宿主
    participant K as 任务账本
    participant T as timer_service
    participant A as 审计日志

    C->>D: dispatch(task_id, meta)
    D->>Q: claim(task_id)
    Q-->>D: QueueEntry(worker, deadline, dispatch_tries)
    D->>K: task(task_id)
    K-->>D: Task(queued, spec)
    D->>R: get(worker)
    R-->>D: None（未在册）
    D->>P: worker_profiles()
    P-->>D: tuple[WorkerProfile, ...]
    D->>D: 匹配 profile，校验能力覆盖，确认无空闲 session
    D->>I: put(DispatchRecord(admitted, agent_id=allocate()))
    I-->>D: DispatchRecord
    D->>P: new_worker_session(agent_id, profile, meta)
    P->>H: session/new(profile, mcpServers=hub shim)
    H-->>P: SessionHandle(session_id, agent_id, capabilities)
    P-->>D: SessionHandle
    D->>I: phase=session_ready
    D->>R: register(AgentDescriptor, meta)
    R-->>D: Ack
    D->>R: occupy(agent_id, task_id, meta)
    R-->>D: true
    D->>I: phase=occupied
    D->>P: prompt(session_id, text, meta, task_id, timeout_s)
    P-->>D: PromptTicket(round_id)
    D->>I: phase=prompted
    D->>K: transition(task_id, running, cause, at, meta, assignee)
    K-->>D: TaskEvent(running)
    D->>I: phase=running，建 RoundWatch
    D->>T: arm(DEADLINE, ROUND_TIMEOUT)
    T-->>D: TimerToken[]
    D->>A: emit(AuditRecord(sched.dispatch))
    D-->>C: DispatchOutcome(dispatched, agent_id)
```

1. `queue_pump` 把 `task_id` 与 `RequestMeta` 交给 `dispatch`，输入是到期队列项对应的任务与本次请求的追踪号。
2. `dispatch` 向 `queue_index` 调 `claim(task_id)`，输入是任务号；`claim` 出队并返回条目或空。
3. `queue_index` 返回 `QueueEntry(worker, deadline, dispatch_tries)`；空时以任务账本为准重建条目后继续。
4. `dispatch` 向任务账本 `task(task_id)` 读取任务，输入是第 3 步确认的任务号。
5. 任务账本返回 `Task(queued, spec)`；`dispatch` 确认任务仍是 `queued`。
6. `dispatch` 向注册表 `get(worker)`，输入是 `QueueEntry.worker`，判断该名字是否已有在册 session。
7. 注册表返回 `None`（未在册），说明需要按 runtime 宿主 profile 解释；若描述符存在则走 8.2。
8. `dispatch` 调 ACP 客户端 `worker_profiles()`，读取 runtime 宿主预定义的只读 worker profile 目录。
9. ACP 客户端返回 `tuple[WorkerProfile, ...]`；读取失败或不可用时按 `offline` 排队退避。
10. `dispatch` 匹配 `QueueEntry.worker` 对应的 profile、校验能力覆盖，并确认第 13 步的同 profile 空闲 session 查询没有可用项（复用路径见 8.3）；`AgentQuery` 只有 `profile` 与 `capability` 字段，空闲判定由调度核心过滤。
11. `dispatch` 用 `AgentId 分配器` 分配新的 `agent_id`，向 `inflight_table` 写入 `DispatchRecord(phase=admitted, agent_id)`；同一任务已有在飞记录时返回 `inflight`。
12. `inflight_table` 返回 `DispatchRecord`。
13. `dispatch` 调 ACP 客户端 `new_worker_session(agent_id, profile, meta)`，输入是第 11 步分配的 `agent_id`、第 10 步匹配的 profile 名与本次 `meta`；不传 `command` / `args` / `cwd` / `env`。
14. ACP 客户端向 runtime 宿主发 `session/new(profile, mcpServers=hub shim)`，请求在同一 runtime 中创建 worker session。
15. runtime 宿主创建 worker session，返回 `SessionHandle(session_id, agent_id, capabilities)`。
16. ACP 客户端把 `SessionHandle` 返回给 `dispatch`；创建失败、超时或宿主拒绝时按 `offline` 排队退避，不注册半成品。
17. `dispatch` 更新 `DispatchRecord.phase=session_ready`，记录 `session_id` 与 `newly_created=true`。
18. `dispatch` 调注册表 `register(AgentDescriptor, meta)`，输入是第 16 步 `SessionHandle` 与第 10 步 profile 能力构造的描述符（`role=worker`、`state=idle`、`current_task=None`）。
19. 注册表返回 `Ack`；登记失败时按 9.1 清理新 session 并按 `offline` 回退。
20. `dispatch` 调注册表 `occupy(agent_id, task_id, meta)`，输入是第 18 步登记的 `agent_id` 与任务号。
21. 注册表返回 `true`；占用失败时按 `busy` 回滚，不调 `release`、清 `agent_reserve`。
22. `dispatch` 更新 `DispatchRecord.phase=occupied`。
23. `dispatch` 调 ACP 客户端 `prompt(session_id, text, meta, task_id, timeout_s)`，输入是第 16 步获得的会话、第 5 步任务构造的派活 prompt、`task_id` 与配置的轮次超时。
24. ACP 客户端返回 `PromptTicket(round_id)`。
25. `dispatch` 更新 `DispatchRecord.phase=prompted`。
26. `dispatch` 调任务账本 `transition(task_id, running, cause, at, meta, assignee=agent_id)`，输入是第 24 步确认后的任务号与目标。
27. 任务账本返回 `TaskEvent(running)`。
28. `dispatch` 把 `InflightRecord.phase` 置为 `running`，创建 `RoundWatch`，删除在飞记录。
29. `dispatch` 向 `timer_service` arm `DEADLINE` 与 `ROUND_TIMEOUT`，输入是第 5 步任务的截止时间与第 24 步回执的轮次截止时间。
30. `timer_service` 返回 `TimerToken[]`。
31. `dispatch` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.dispatch)`，参数含 `task_id`、`agent_id`、`profile`、`created_session=true` 与 `round_id`，不含任务正文。
32. `dispatch` 把 `DispatchOutcome(dispatched, agent_id)` 返回给 `queue_pump`。

### 8.5 on_round_finished

过程：一次轮次结束回调；调用方：ACP 客户端；输入：`TaskId` 与 `RoundOutcome`；输出：无（同步处理并排后续动作）。

```mermaid
sequenceDiagram
    autonumber
    participant P as ACP 客户端
    participant S as on_round_finished
    participant W as round_watch
    participant K as 任务账本
    participant R as 注册表
    participant T as timer_service
    participant M as MCP 工具面
    participant A as 审计日志

    P->>S: on_round_finished(task_id, outcome)
    S->>W: lookup(task_id, round_id)
    W-->>S: RoundWatch 或空
    S->>K: task(task_id)
    K-->>S: Task(state)
    alt stop_reason=end_turn 且任务仍 running
        S->>T: 保留 DEADLINE、ROUND_TIMEOUT
        T-->>S: 定时器保留
        S->>A: emit(AuditRecord(sched.round))
    else stop_reason 为 error/cancelled/max_tokens/max_turns 且任务仍 running
        S->>K: transition(task_id, failed, cause, at, meta)
        K-->>S: TaskEvent(failed)
        S->>K: user_task(user_task_id)
        K-->>S: UserTask(state)
        S->>K: append_lead_trigger(user_task_id, task_id, TASK_FAILED, at, meta)
        K-->>S: LeadTrigger
        S->>S: 排入 lead 投递泵（单飞）
        S->>R: release(agent_id, meta)
        R-->>S: Ack
        S->>W: 清理 RoundWatch
        S->>T: disarm(ROUND_TIMEOUT)
        S->>M: wake_task(task_id, TaskView)
        S->>A: emit(AuditRecord(sched.fail))
    end
```

1. ACP 客户端把轮次所属 `task_id` 与本次 `RoundOutcome`（含 `stop_reason`、`error`、`round_id`、`session_id`、`trace_id`、`finished_at`）交给 `on_round_finished`。
2. `on_round_finished` 用第 1 步的 `task_id` 与 `outcome.round_id` 向 `round_watch` 查询当前轮次观察记录。
3. `round_watch` 返回匹配的 `RoundWatch` 或空；空、轮次号不匹配或任务已终态时忽略并记日志（幂等分支见 7.3）。
4. `on_round_finished` 调任务账本 `task(task_id)`，输入是第 1 步的任务号，确认任务当前状态。
5. 任务账本返回 `Task(state)`；只有仍为 `running` 的任务需要收尾，其余状态只清理内存后返回。
6. 若第 5 步状态为 `running` 且 `stop_reason = end_turn`，`on_round_finished` 保持任务 `running`，通知 `timer_service` 保留第 3 步观察记录对应的 `DEADLINE` 与 `ROUND_TIMEOUT`。
7. `timer_service` 接受保留，后续仍会在截止或轮次超时到期时触发；任务要等 `task.complete`、`cancel` 或超时离开 `running`。
8. `on_round_finished` 对 `end_turn` 分支向审计日志投递 `AuditRecord(layer=sched, kind=sched.round)`，记 `task_id`、`round_id` 与 `stop_reason`。
9. 若第 5 步状态为 `running` 且 `stop_reason` 属于 `error` / `cancelled`（非调度核心发起）/ `max_tokens` / `max_turns`，`on_round_finished` 调任务账本 `transition(task_id, failed, cause, at, meta)`，输入是第 1 步任务号与按原因选择的 cause。
10. 任务账本返回 `TaskEvent(failed)`，任务进入终态。
11. `on_round_finished` 调任务账本 `user_task(user_task_id)`，输入是第 5 步任务所属用户任务。
12. 任务账本返回 `UserTask(state)`；只有仍为 `open` 时后续写触发。
13. `on_round_finished` 调任务账本 `append_lead_trigger(user_task_id, task_id, TASK_FAILED, at, meta)`，输入是第 11 步的用户任务与第 1 步的任务号。
14. 任务账本返回 `LeadTrigger`；用户任务非 `open` 时账本不生成，写入被跳过。
15. `on_round_finished` 把第 14 步的触发排入 `lead_delivery_pump`（单飞），不等待投递结果。
16. `on_round_finished` 调注册表 `release(agent_id, meta)`，输入是第 3 步 `RoundWatch.agent_id`，清空占用、保留 `session_id`。
17. 注册表返回 `Ack`；释放失败只记日志，不改变已定终态。
18. `on_round_finished` 从 `round_watch` 删除该任务的轮次观察记录。
19. `on_round_finished` 通知 `timer_service` 解除 `ROUND_TIMEOUT`（`DEADLINE` 随终态收尾清理）。
20. `on_round_finished` 调 MCP 工具面 `wake_task(task_id, TaskView)`，输入是第 9 步后的任务快照与事件，唤醒 `task.wait` 等待者。
21. `on_round_finished` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.fail)`，参数含 `task_id`、`agent_id`、`cause` 与 `round_id`。

### 8.6 on_session_closed

过程：一次 worker session 关闭 / 丢失回调；调用方：ACP 客户端；输入：`AgentId`、`SessionId` 与原因；输出：无（同步处理）。

```mermaid
sequenceDiagram
    autonumber
    participant P as ACP 客户端
    participant S as on_session_closed
    participant R as 注册表
    participant K as 任务账本
    participant W as inflight / round / question 表
    participant T as timer_service
    participant M as MCP 工具面
    participant A as 审计日志

    P->>S: on_session_closed(agent_id, session_id, reason)
    S->>R: get(agent_id)
    R-->>S: AgentDescriptor(current_task, session_id)
    S->>K: task(current_task)
    K-->>S: Task(state)
    S->>R: mark_offline(agent_id, reason, meta)
    R-->>S: Ack
    alt 任务仍为 running 或 blocked
        S->>K: transition(task_id, failed, cause=session_closed, at, meta)
        K-->>S: TaskEvent(failed)
        S->>K: user_task(user_task_id)
        K-->>S: UserTask(state)
        S->>K: append_lead_trigger(user_task_id, task_id, TASK_FAILED, at, meta)
        K-->>S: LeadTrigger
        S->>S: 排入 lead 投递泵（单飞）
        S->>W: 清理 RoundWatch / QuestionWatch
        S->>T: disarm(DEADLINE, ROUND_TIMEOUT)
        S->>M: wake_task(task_id, TaskView)
        S->>A: emit(AuditRecord(sched.fail))
    else 无活动任务
        S->>A: emit(AuditRecord(sched.offline))
    end
```

1. ACP 客户端把关闭事件的 `agent_id`、`session_id` 与 `reason` 交给 `on_session_closed`。
2. `on_session_closed` 调注册表 `get(agent_id)`，输入是第 1 步的 `agent_id`，输出当前 worker session 描述符。
3. 注册表返回 `AgentDescriptor(current_task, session_id)`；不在册、已离线或 `session_id` 与第 1 步不一致时忽略（迟到关闭事件见 7.4）。
4. `on_session_closed` 用第 3 步的 `current_task` 调任务账本 `task(task_id)`；无活动任务时跳过此步。
5. 任务账本返回 `Task(state)`，供后续判断任务是否仍在执行或等人。
6. `on_session_closed` 调注册表 `mark_offline(agent_id, reason, meta)`，输入是第 1 步的 `agent_id` 与原因；注册表置 `offline` 并清空 `current_task` 与 `session_id`。
7. 注册表返回 `Ack`；这一步在取到第 3、5 步信息之后执行，避免清空 `current_task` 后丢任务快照。
8. 若第 5 步任务状态为 `running` 或 `blocked`，`on_session_closed` 调任务账本 `transition(task_id, failed, cause=session_closed, at, meta)`。
9. 任务账本返回 `TaskEvent(failed)`，任务进入终态。
10. `on_session_closed` 调任务账本 `user_task(user_task_id)`，输入是第 5 步任务所属用户任务。
11. 任务账本返回 `UserTask(state)`；只有仍为 `open` 时后续写触发。
12. `on_session_closed` 调任务账本 `append_lead_trigger(user_task_id, task_id, TASK_FAILED, at, meta)`，输入是第 10 步的用户任务与第 5 步的任务号。
13. 任务账本返回 `LeadTrigger`；用户任务非 `open` 时账本不生成。
14. `on_session_closed` 把第 13 步的触发排入 `lead_delivery_pump`（单飞），不等待投递结果。
15. `on_session_closed` 清理该任务在 `inflight / round / question` 表中的记录（轮次观察、问题镜像）；不自动重建 session。
16. `on_session_closed` 通知 `timer_service` 解除该任务的 `DEADLINE` 与 `ROUND_TIMEOUT`。
17. `on_session_closed` 调 MCP 工具面 `wake_task(task_id, TaskView)`，输入是第 9 步后的任务快照与事件。
18. `on_session_closed` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.fail)`，参数含 `task_id`、`agent_id`、`reason`。
19. 若第 5 步没有活动任务，`on_session_closed` 只向审计日志投递 `AuditRecord(layer=sched, kind=sched.offline)`，参数含 `agent_id`、`reason`。

### 8.7 track_question

过程：一次权限 / elicitation 升级登记；调用方：ACP 客户端；输入：`ask`、`task_id`、`agent_id`、`session_id`、`trace_id`；输出：无（同步处理）。

```mermaid
sequenceDiagram
    autonumber
    participant P as ACP 客户端
    participant S as track_question
    participant Q as question_index
    participant K as 任务账本
    participant A as 审计日志

    P->>S: track_question(ask, task_id, agent_id, session_id, trace_id)
    S->>K: task(task_id)
    K-->>S: Task(state)
    S->>S: 任务仍 running、question_id 未登记、容量足够
    S->>Q: put(QuestionWatch)
    Q-->>S: QuestionWatch
    S->>K: user_task(user_task_id)
    K-->>S: UserTask(state)
    S->>K: append_lead_trigger(user_task_id, task_id, AWAITING_DECISION, at, meta)
    K-->>S: LeadTrigger
    S->>S: 排入 lead 投递泵（单飞）
    S->>A: emit(AuditRecord(sched.question))
    S-->>P: None
```

1. ACP 客户端把升级中的 `ask`、所属 `task_id`、`agent_id`、`session_id` 与升级 `trace_id` 交给 `track_question`。
2. `track_question` 调任务账本 `task(task_id)`，输入是第 1 步的 `task_id`，确认任务仍是活动任务。
3. 任务账本返回 `Task(state)`；任务已终态、已 `blocked` 或已不在 `running` 时忽略并记日志。
4. `track_question` 检查第 1 步 `ask.question_id` 未登记且任务仍 `running`；重复问题按 7.5 处理，超过告警阈值只记日志、不拒绝登记。
5. `track_question` 向 `question_index` 写入 `QuestionWatch(question_id, task_id, agent_id, session_id, ask, expires_at, trace_id)`，输入是第 1 步参数与第 3 步任务。
6. `question_index` 返回 `QuestionWatch`；之后由 ACP 客户端负责问题到期判定与 `session/cancel`。
7. `track_question` 调任务账本 `user_task(user_task_id)`，输入是第 3 步任务所属用户任务，判断是否仍 `open`。
8. 任务账本返回 `UserTask(state)`。
9. `track_question` 调任务账本 `append_lead_trigger(user_task_id, task_id, AWAITING_DECISION, at, meta)`，输入是第 7 步的用户任务、第 1 步的任务号与生成时间；同一 `question_id` 至多一条触发。
10. 任务账本返回 `LeadTrigger`；用户任务非 `open` 时账本不生成，注册 `trigger_guard.question_triggered` 前先确认写入成功。
11. `track_question` 把第 10 步的触发排入 `lead_delivery_pump`（单飞），不等待投递结果。
12. `track_question` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.question)`，参数含 `task_id`、`agent_id`、`question_id` 与 `trigger_seq`，不含问题正文。
13. `track_question` 返回 `None` 给 ACP 客户端；权限 / elicitation 的应答仍由 ACP 客户端与 `ask.*` 处理。

### 8.8 on_permission_timeout

过程：一次权限 / elicitation 超时交接；调用方：ACP 客户端；输入：`QuestionId`；输出：无（同步处理）。

```mermaid
sequenceDiagram
    autonumber
    participant P as ACP 客户端
    participant S as on_permission_timeout
    participant Q as question_index
    participant K as 任务账本
    participant W as round_watch
    participant T as timer_service
    participant A as 审计日志

    P->>S: on_permission_timeout(question_id)
    S->>Q: take(question_id)
    Q-->>S: QuestionWatch 或空
    S->>K: task(task_id)
    K-->>S: Task(state)
    S->>K: transition(task_id, blocked, cause=permission_timeout, at, meta)
    K-->>S: TaskEvent(blocked)
    S->>W: 删除 RoundWatch，保留注册表占用
    S->>T: disarm(ROUND_TIMEOUT)，保留 DEADLINE
    S->>Q: close(question_id, outcome=timeout)
    S->>A: emit(AuditRecord(sched.block))
    S-->>P: None
```

1. ACP 客户端已经按拒绝处理并 `session/cancel` 后，把超时的 `question_id` 交给 `on_permission_timeout`。
2. `on_permission_timeout` 向 `question_index` 取第 1 步的 `QuestionWatch`，输入是 `question_id`。
3. `question_index` 返回匹配的 `QuestionWatch` 或空；空、已关闭或找不到任务时忽略（幂等分支见 7.6）。
4. `on_permission_timeout` 调任务账本 `task(task_id)`，输入是第 3 步镜像的 `task_id`。
5. 任务账本返回 `Task(state)`；任务不在 `running` 或已终态时忽略并记日志，不做第二次迁移。
6. `on_permission_timeout` 调任务账本 `transition(task_id, blocked, cause=permission_timeout, at, meta)`，输入是第 5 步任务号与超时原因；保留 `assignee` 与占用。
7. 任务账本返回 `TaskEvent(blocked)`；任务进入等人状态，仍占用 worker session。
8. `on_permission_timeout` 从 `round_watch` 删除第 3 步任务对应的轮次观察记录；不调注册表 `release`，占用继续由一个活动任务持有。
9. `on_permission_timeout` 通知 `timer_service` 解除 `ROUND_TIMEOUT`，保留 `DEADLINE`；轮到截止时间仍按 9.3 置 `failed`。
10. `on_permission_timeout` 向 `question_index` 关闭第 3 步的问题镜像，写入 `closed_at` 与 `outcome=timeout`。
11. `on_permission_timeout` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.block)`，参数含 `task_id`、`agent_id`、`question_id` 与 `cause=permission_timeout`。
12. `on_permission_timeout` 返回 `None` 给 ACP 客户端；不重复写 `awaiting_decision`（第 8.7 节已经写过），也不调用 `wake_task`。

### 8.9 cancel

过程：一次 lead 撤回；调用方：MCP 工具面 `task.cancel` 处理器；输入：`task_id`、`reason` 与 `RequestMeta`；输出：`Ack`。

```mermaid
sequenceDiagram
    autonumber
    participant M as MCP 工具面
    participant S as cancel
    participant K as 任务账本
    participant Q as queue_index
    participant P as ACP 客户端
    participant R as 注册表
    participant W as inflight / round / question 表
    participant T as timer_service
    participant A as 审计日志

    M->>S: cancel(task_id, reason, meta)
    S->>K: task(task_id)
    K-->>S: Task(state)
    S->>Q: remove(task_id)
    Q-->>S: 已移除或本来没有
    alt 状态为 running
        S->>P: cancel(session_id, reason, meta)
        P-->>S: Ack
    end
    S->>K: transition(task_id, cancelled, cause, at, meta)
    K-->>S: TaskEvent(cancelled)
    S->>R: release(agent_id, meta)
    R-->>S: Ack
    S->>W: 清理 DispatchRecord / RoundWatch / QuestionWatch
    S->>T: disarm(DEADLINE, ROUND_TIMEOUT, DISPATCH_RETRY)
    S->>K: user_task(user_task_id)
    K-->>S: UserTask(state)
    S->>K: append_lead_trigger(user_task_id, task_id, TASK_CANCELLED, at, meta)
    K-->>S: LeadTrigger
    S->>S: 排入 lead 投递泵（单飞）
    S->>M: wake_task(task_id, TaskView)
    S->>A: emit(AuditRecord(sched.cancel))
    S-->>M: Ack(ok=true)
```

1. MCP `task_cancel` 处理器把 `task_id`、`reason` 与 `RequestMeta` 交给 `cancel`。
2. `cancel` 调任务账本 `task(task_id)`，输入是第 1 步的任务号，确认任务当前状态。
3. 任务账本返回 `Task(state)`；任务已终态时按 7.7 返回 `conflict`，不进入后续步骤。
4. `cancel` 向 `queue_index` 调 `remove(task_id)`，输入是第 1 步的任务号，删除可能存在的队列项。
5. `queue_index` 返回「已移除或本来没有」；这一步对 `running` / `blocked` 任务是空操作。
6. 若第 3 步状态为 `running`，`cancel` 调 ACP 客户端 `cancel(session_id, reason, meta)`，输入是第 1 步的原因与第 3 步任务的当前 `assignee` 会话。
7. ACP 客户端返回 `Ack`；取消失败（`unavailable`）也继续账本取消，不把状态留在 `running`。
8. `cancel` 调任务账本 `transition(task_id, cancelled, cause, at, meta)`，输入是第 1 步任务号与原因。
9. 任务账本返回 `TaskEvent(cancelled)`，任务进入终态。
10. `cancel` 调注册表 `release(agent_id, meta)`，输入是第 3 步任务 `assignee`；队列任务没有占用时跳过此步。
11. 注册表返回 `Ack`；释放失败只记日志。
12. `cancel` 清理该任务的 `DispatchRecord`、`RoundWatch` 与 `QuestionWatch`，并清 `agent_reserve`。
13. `cancel` 通知 `timer_service` 解除该任务的 `DEADLINE`、`ROUND_TIMEOUT` 与 `DISPATCH_RETRY`。
14. `cancel` 调任务账本 `user_task(user_task_id)`，输入是第 3 步任务所属用户任务。
15. 任务账本返回 `UserTask(state)`；只有仍为 `open` 时后续写触发。
16. `cancel` 调任务账本 `append_lead_trigger(user_task_id, task_id, TASK_CANCELLED, at, meta)`，输入是第 14 步的用户任务与第 1 步任务号。
17. 任务账本返回 `LeadTrigger`；用户任务非 `open` 时账本不生成。
18. `cancel` 把第 17 步触发排入 `lead_delivery_pump`（单飞），不等待投递结果。
19. `cancel` 调 MCP 工具面 `wake_task(task_id, TaskView)`，输入是第 9 步后的任务快照与事件。
20. `cancel` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.cancel)`，参数含 `task_id`、`agent_id` 与 `reason`。
21. `cancel` 把 `Ack(ok=true)` 返回给 MCP 工具面；释放后由 `queue_pump` 视情况推进等待同 session 的任务。

### 8.10 release_agent

过程：一次 `task.complete` 之后的释放与终态通知；调用方：MCP 工具面 `task.complete` 处理器；输入：`agent_id` 与 `RequestMeta`；输出：无（同步返回，投递异步）。

```mermaid
sequenceDiagram
    autonumber
    participant M as MCP 工具面
    participant S as release_agent
    participant R as 注册表
    participant K as 任务账本
    participant P as ACP 客户端
    participant T as timer_service
    participant W as MCP wake_task
    participant A as 审计日志

    M->>S: release_agent(agent_id, meta)
    S->>R: get(agent_id)
    R-->>S: AgentDescriptor(current_task)
    S->>K: task(task_id)
    K-->>S: Task(state=done, user_task_id)
    S->>K: result(task_id)
    K-->>S: TaskResult
    S->>R: release(agent_id, meta)
    R-->>S: Ack
    S->>K: user_task(user_task_id)
    K-->>S: UserTask(state)
    S->>K: append_lead_trigger(user_task_id, task_id, TASK_DONE, at, meta)
    K-->>S: LeadTrigger(seq)
    S->>S: 启动 lead 投递泵（单飞）
    S->>P: notify_lead(LeadNotice, meta)
    P-->>S: LeadDelivery(status)
    alt status=delivered
        S->>K: mark_lead_trigger_delivered(seq, at, meta)
        K-->>S: Ack
    else conflict / unavailable
        S->>T: arm(LEAD_RETRY, backoff)
    end
    S->>W: wake_task(task_id, TaskView)
    S->>A: emit(AuditRecord(sched.release))
    S-->>M: None
```

1. MCP `task_complete` 处理器在任务账本 `attach_result` 已写入 `done` 之后，把 `agent_id` 与 `RequestMeta` 交给 `release_agent`。
2. `release_agent` 调注册表 `get(agent_id)`，输入是第 1 步的 `agent_id`，取当前占用与 `current_task`。
3. 注册表返回 `AgentDescriptor(current_task)`；`current_task` 为空、不在册或已离线时直接返回（幂等分支见 7.8）。
4. `release_agent` 调任务账本 `task(task_id)`，输入是第 3 步的 `current_task`，确认任务状态与所属用户任务。
5. 任务账本返回 `Task(state=done, user_task_id)`；任务不是 `done` 时按 7.8 只释放并记日志。
6. `release_agent` 调任务账本 `result(task_id)`，输入是第 4 步的任务号，读已写入的结果。
7. 任务账本返回 `TaskResult`；结果只用于组装 `LeadNotice`，不复制到调度核心内存。
8. `release_agent` 调注册表 `release(agent_id, meta)`，输入是第 1 步的 `agent_id`，清空占用并保留 `session_id`。
9. 注册表返回 `Ack`；释放失败只记日志。
10. `release_agent` 调任务账本 `user_task(user_task_id)`，输入是第 5 步任务的所属用户任务。
11. 任务账本返回 `UserTask(state)`；只有仍为 `open` 时后续写触发。
12. `release_agent` 调任务账本 `append_lead_trigger(user_task_id, task_id, TASK_DONE, at, meta)`，输入是第 10 步用户任务与第 4 步任务号。
13. 任务账本返回 `LeadTrigger(seq)`；用户任务非 `open` 时账本不生成。
14. `release_agent` 把第 13 步的触发交给 `lead_delivery_pump`，由其启动一次单飞投递；本调用不等待投递完成。
15. `lead_delivery_pump` 从任务账本与第 7 步结果组装 `LeadNotice(task_done)`，调 ACP 客户端 `notify_lead(LeadNotice, meta)`；`meta` 的 `trace_id` 由调度核心为本次投递生成。
16. ACP 客户端返回 `LeadDelivery(status)`；`delivered` 表示已对宿主提供的已有 lead session 发起 `session/prompt` 并取得接受。
17. 若第 16 步 `status=delivered`，投递泵调任务账本 `mark_lead_trigger_delivered(seq, delivery.at, meta)`，输入是第 13 步的序号与返回时间。
18. 任务账本返回 `Ack`；投递泵随后可继续处理下一条待投递触发。
19. 若第 16 步 `status=conflict` 或 `unavailable`，投递泵通知 `timer_service` arm 一个 `LEAD_RETRY` 退避定时器；触发留在 `lead_triggers`，不改任务状态。
20. `release_agent` 调 MCP 工具面 `wake_task(task_id, TaskView)`，输入是第 4 步任务快照与事件，唤醒 `task.wait` 等待者；这一步不依赖第 16–19 步的投递结果。
21. `release_agent` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.release)`，参数含 `task_id`、`agent_id` 与 `trigger_seq`。
22. `release_agent` 返回 `None` 给 MCP 工具面；投递泵在事件循环上继续执行，冲突时按 `LEAD_RETRY` 重试。

## 9. 处理流程

### 9.1 一次派发的步骤与补偿

```mermaid
flowchart TD
    A["dispatch(task_id, meta)"] --> B{"队列或账本状态可派发？"}
    B -- 否 --> Z["按 terminal / inflight / backoff / rejected 返回 DispatchOutcome"]
    B -- 是 --> C{"worker 是已登记 session？"}
    C -- 是 --> D{"四项校验通过？"}
    D -- 否 --> E["按 reason 记 queued 或 rejected；不可重试则终态收尾"]
    D -- 是 --> F["occupy(session)"]
    C -- 否 --> G{"宿主 profile 存在且能力覆盖？"}
    G -- 否 --> E
    G -- 是 --> H{"同 profile 有空闲 session？"}
    H -- 是 --> I["occupy(复用 session)"]
    H -- 否 --> J["allocate agent_id，new_worker_session"]
    J -- 失败 --> E
    J -- 成功 --> K["register(AgentDescriptor)，occupy"]
    K -- 失败 --> M["release；回队或终态收尾"]
    F --> L["prompt(session, text, task_id)"]
    I --> L
    K -- 成功 --> L
    L -- 失败 --> M
    L -- 成功 --> N["transition(task_id, running, assignee)"]
    N -- 失败 --> M
    N -- 成功 --> O["建 RoundWatch，arm DEADLINE/ROUND_TIMEOUT，写 sched.dispatch"]
    O --> Y["DispatchOutcome(dispatched, agent_id)"]
    M --> X["回队（可重试）或终态收尾（耗尽/不可重试）"]
    E --> X
    Z --> Y
```

派发失败按 `InflightRecord.phase` 决定回滚深度：

| 失败步骤 | 已持有的资源 | 回滚动作 | 任务去向 |
| --- | --- | --- | --- |
| `admit`（四项校验 / profile 检查） | 队列项已出队、无占用 | 队列项放回；可重试写退避，不可重试置终态 | 仍 `queued` 或 `failed` |
| `new_worker_session` | 无占用、无注册表行；可能有宿主句柄 | 创建失败不注册；若在等待返回期间任务已终态，返回后调 `close(session)` 清理 | 仍 `queued` 或 `failed` |
| `register` / `occupy` | 可能有新 session；`occupy` 返回 `false` 时无占用 | `occupy` 失败不调 `release`，清 `agent_reserve`；新建 session 未登记则 `close`，已登记则保留空闲置于注册表 | 仍 `queued` |
| `prompt` | 已占用、有会话、可能已开轮次 | `cancel(session, reason, meta)`（防御性）→ `release(agent_id, meta)` → 清 `agent_reserve` → 队列项放回或终态 | 仍 `queued` 或 `failed` |
| `transition(running)` | 已占用、有会话、轮次已开 | `cancel(session, reason, meta)` → `release(agent_id, meta)` → 清 `agent_reserve` → 队列项放回或终态 | 仍 `queued` 或 `failed` |
| `submit` 入队前校验 | 无 | 不入队、不占用 | 账本仍 `queued`，由 lead 取消或稍后重试 |

三条硬规则：

- `occupy` 返回 `false` 时**不**调 `release`：此时没有拿到占用，`release` 会误清别人可能刚拿到的占用；必须清掉自己的 `agent_reserve`，否则该 session 会被自己的预留永久挡住。
- `occupy` 返回 `true` 之后的每条失败路径都必须释放；释放失败只记日志，不吞掉原始错误。
- `transition(running)` 成功之前，任务在账本里始终是 `queued`；成功之后才进入 `running`。不存在「账本 `running` 但没发 prompt」或「prompt 已发但账本仍 `queued` 且无人处理」的稳定状态。

可重试失败（`busy`、`offline`、`backoff`、宿主入口或创建 session `unavailable` / `timeout`、`prompt` 或迁移前的 `unavailable` / `timeout`）只退避重排，不通知 lead；只有不可重试（`capability`、`not_registered`、`deadline` 已过）或重试耗尽才置 `failed`、写 `task_failed` 触发并按终态唤醒。队列项的重试计数与退避见 5.4；派发成功进入 `running` 后的失败不再由派发重试覆盖，而是走 9.3 的收尾。

### 9.2 队列推进与重试退避

```mermaid
flowchart TD
    A["submit / release / cancel / DISPATCH_RETRY 到期"] --> B["queue_pump 单飞"]
    B --> C["按 (deadline, task_id) 扫描队列"]
    C --> D{"存在到期条目且无在飞记录？"}
    D -- 否 --> E["结束本轮"]
    D -- 是 --> F{"账本仍 queued？"}
    F -- 否 --> G["删除条目并结束对该任务的处理"]
    F -- 是 --> H["排一次 dispatch（不等待）"]
    H --> I{"DispatchOutcome"}
    I -- dispatched --> E
    I -- rejected --> E
    I -- queued --> J{"可重试且未到 max_dispatch_tries？"}
    J -- 是 --> K["dispatch_tries+1；写 next_attempt_at；arm DISPATCH_RETRY"]
    J -- 否 --> L["transition(queued→failed, dispatch_exhausted)；终态收尾"]
    K --> E
    L --> E
    G --> E
```

队列推进不按 worker 分桶：扫描以 `(deadline, task_id)` 为序，遇到仍在退避窗口内的条目跳过，让后面不同目标、已到期的任务可以先派；同一任务因有 `inflight_table` 记录不会被重复排派发。派发任务在事件循环上异步执行，`queue_pump` 不等待单个 `dispatch` 完成；同时在飞的派发受 `max_inflight_dispatch` 约束，达到上限时新的推进暂缓到下一次释放或定时器唤醒。`dispatch` 的 `queued` 结果会把条目的 `next_attempt_at` 与 `DISPATCH_RETRY` 定时器写好，到点再次唤醒推进。重试耗尽或不可重试时 `dispatch` 自己走终态收尾并写 `task_failed` 触发，队列项删除。

### 9.3 终态、超时与会话关闭分支

```mermaid
flowchart TD
    A["DEADLINE / ROUND_TIMEOUT / on_round_finished / on_session_closed / cancel"] --> B{"任务当前状态"}
    B -- queued --> C["transition(queued→failed)；终态收尾"]
    B -- running --> D{"事件来源"}
    D -- DEADLINE --> E["cancel(session) → transition(failed) → 终态收尾"]
    D -- ROUND_TIMEOUT --> E
    D -- "stop_reason=error/cancelled/max_tokens/max_turns" --> F["transition(failed) → 终态收尾"]
    D -- "stop_reason=end_turn" --> G["保持 running；保留 DEADLINE 与 ROUND_TIMEOUT"]
    D -- on_session_closed --> H["mark_offline；transition(failed) → 终态收尾"]
    D -- cancel --> I["cancel(session) → transition(cancelled) → 终态收尾"]
    B -- blocked --> J{"事件来源"}
    J -- DEADLINE --> K["transition(blocked→failed)；终态收尾"]
    J -- on_session_closed --> H
    J -- cancel --> I
    B -- 终态 --> L["忽略迟到回调或只清理内存"]
    C --> M["终态收尾：释放占用、写/不写触发、排投递、wake_task、清表与定时器"]
    E --> M
    F --> M
    H --> M
    I --> M
```

超时与关闭状态取舍：

| 事件 | 任务置什么 | 理由 | 谁取消轮次 |
| --- | --- | --- | --- |
| `DEADLINE`，`queued` | `failed` | 截止是 lead 定的交付契约，过期再派发没有意义；`datatype.md` 1.1 明确到期由调度核心置 `failed` | 无轮次，不需取消 |
| `DEADLINE`，`running` | `failed` | 同上；先 `session/cancel` 再迁移，避免 worker 继续跑一个已过期任务 | 调度核心 `expire_task` |
| `DEADLINE`，`blocked` | `failed` | 截止是任务级契约；`blocked` 等人也不能无限占用 worker session | 无轮次，不需取消 |
| `ROUND_TIMEOUT` | `failed` | worker 卡住或轮次失控，结果不可信；`blocked` 只表示等人，不表示执行卡住 | 调度核心 `on_timer` → `expire_task` |
| `stop_reason=end_turn` | 仍 `running` | 结构上「完成只以 `task.complete` 为准」，轮次结束只说明 worker 停下 | 不取消，等 `task.complete` 或超时 |
| `stop_reason=error/cancelled/max_tokens/max_turns` | `failed` | 轮次以失败结束，没有可接收的结果；调度核心自己取消导致的 `cancelled` 以任务已终态忽略 | 不取消，轮次已结束 |
| `on_session_closed`，`running` / `blocked` | `failed` | session 已不存在，任务不可能继续；不自动重建，改派由 lead 决定 | 宿主已关闭，无需取消 |
| 权限超时 | `blocked` | 缺的是人的决定，不是执行失败；structure 与账本口径都明确置 `blocked` | ACP 客户端 `session/cancel` |

终态收尾的顺序固定为：任务 `transition` 成功后（`done` 由 `attach_result` 先写入）→ 按需释放 worker session → 在用户任务仍 `open` 时写一条对应 kind 的 lead 触发（`trigger_guard` 去重）→ 排 lead 投递泵 → 清理该任务的 `InflightRecord` / `RoundWatch` / `QuestionWatch` 与定时器 → 调用 `wake_task` → 写调度审计。lead 投递失败不回滚终态；`wake_task` 只看任务终态，不等待 lead 投递成功。`awaiting_decision` 的写入由 `track_question` 完成，权限超时只把任务置 `blocked`，不额外写触发。

### 9.4 lead 触发投递

```mermaid
flowchart TD
    A["终态或待决策写入 lead_triggers"] --> B["排入 lead_delivery_pump（单飞）"]
    B --> C["pending_lead_triggers(limit=50)，按 seq 升序（仅未投递且用户任务仍 open）"]
    C --> D{"有未投递项？"}
    D -- 否 --> E["结束本轮投递"]
    D -- 是 --> F{"触发 at >= run_started_at？"}
    F -- 否 --> G["上一轮遗留：跳过，不标记 delivered，继续下一项"]
    F -- 是 --> I["读 task / result / events，组装 LeadNotice（不落库）"]
    I --> J["notify_lead(notice, meta) → LeadDelivery"]
    J --> K{"LeadDelivery.status"}
    K -- delivered --> L["mark_lead_trigger_delivered(seq, at, meta)；继续下一项"]
    K -- conflict/unavailable --> M["保留在 lead_triggers；arm LEAD_RETRY（指数退避）"]
    L --> D
    G --> D
    M --> E
```

投递泵只从账本读引用并组装 `LeadNotice`，不保存消息副本或通知计数。用户任务结束后未投递的触发不再由 `pending_lead_triggers` 返回，也不投递；`at < run_started_at` 的上一轮遗留触发跳过且不标记，不自动补投；账本保留这些行而不提供丢弃接口，相关取舍记在 13.2。

## 10. 审计

调度核心只在**成功改变调度状态**后投递一条 `AuditRecord`；失败由调用方按自己的层记录，只读调用不写，回调入队本身不写。

| 字段 | 取值 |
| --- | --- |
| `layer` | `sched`；lead 触发写入记 `lead`（`lead.trigger.write`） |
| `kind` | `sched.submit` / `sched.dispatch` / `sched.requeue` / `sched.release` / `sched.cancel` / `sched.fail` / `sched.block` / `sched.timeout` / `sched.round` / `sched.question` / `sched.offline`；另写 `layer = lead` 的 `lead.trigger.write` |
| `actor` | 调用方：`lead`（`task.assign` / `task.cancel`）、`acp`（轮次、会话关闭与权限回调）、`scheduler`（队列推进、定时器与投递泵） |
| `target` | 被影响的 `agent_id`；无 worker 时为 `ledger` 或 `lead` |
| `task_id` | 本次动作的任务号；`submit` 与恢复动作必填 |
| `user_task_id` | 涉及用户任务时填写 |
| `trace_id` | `meta.trace_id`；回调没有 `meta` 时取 `RoundOutcome.trace_id`、`QuestionWatch.trace_id` 或按入口生成的追踪号 |
| `direction` | `internal` |
| `method` | 产生动作的函数名：`submit`、`dispatch`、`compensate_dispatch`、`cancel`、`release_agent`、`finalize_terminal`、`expire_task`、`on_round_finished`、`on_session_closed`、`track_question`、`on_permission_timeout`、`lead_delivery_pump` |
| `args` | 摘要：`{task_id, user_task_id, agent_id, profile, from_state, to_state, phase, round_id, question_id, trigger_seq, delivery_status, reason, cause, dispatch_tries, reused, created_session}`；不含 `goal`、`acceptance`、用户任务原文、结果摘要与通知正文 |
| `result` | `ok`；失败不写 |
| `duration_ms` | 从函数入口到账本提交或内存写入完成 |

`kind` 的判定：

| kind | 何时写 | 例子 |
| --- | --- | --- |
| `sched.submit` | 任务成功纳入队列 | `submit` 返回 `accepted = true` |
| `sched.dispatch` | 派发成功进入 `running` | `transition(running)` 提交后 |
| `sched.requeue` | 派发失败回队列或写退避 | `compensate_dispatch` 放回条目并 arm `DISPATCH_RETRY` |
| `sched.release` | `release_agent` 实际清掉一个占用 | 任务 `done` 后释放占用 |
| `sched.cancel` | 任务置 `cancelled` | `cancel` 撤回 |
| `sched.block` | 权限超时把任务置 `blocked` | `on_permission_timeout` |
| `sched.fail` | 任务置 `failed` | 轮次错误、截止 / 轮次超时、会话关闭、重试耗尽 |
| `sched.timeout` | 调度核心定时器到期并产生动作 | `DEADLINE`、`ROUND_TIMEOUT` |
| `sched.round` | 轮次结束但任务仍 `running` | `on_round_finished` 的 `end_turn` 分支 |
| `sched.question` | 待决策问题登记并写触发 | `track_question` |
| `lead.trigger.write`（`layer = lead`） | 成功写入一条 lead 触发 | `append_lead_trigger` 返回后 |
| `sched.offline` | worker 置 `offline` 且无活动任务 | `on_session_closed` 的空闲分支 |

规则：

- **成功才写**：`DispatchFailure`、`conflict`、`not_found`、`timeout` 等失败不写调度审计；MCP 工具面按 `tools/call` 写一条带错误码的记录，注册表按自己的层写 `occupy` / `release` 失败日志。一次失败不允许出现两条互补的调度记录。
- **提交后写**：涉及账本迁移的动作在 `transition` 成功后投递；投递失败不回滚账本，也不把返回改成失败。lead 触发写入成功写 `lead.trigger.write`；`notify_lead` 的注入事实由 ACP 客户端写 `layer = lead` 的 `lead.inject`，调度核心不重复记投递审计；`mark_lead_trigger_delivered` 的写入由任务账本写 `layer = ledger` 的记录。
- **一条动作一条**：`dispatch` 成功只写 `sched.dispatch`，不额外写 `sched.submit`；`cancel` 只写 `sched.cancel`，释放动作合并在同一条的 `args` 里，不单独再写 `sched.release`。
- **与账本审计互补**：任务账本写自己的状态迁移审计，调度核心写 `layer = sched` 的决策记录，lead 触发写入写 `layer = lead`；它们用同一个 `trace_id` 串起来，视角不同，不互相替代。
- **不含正文**：只记任务号、worker、用户任务号、状态、原因摘要、计数与触发序号；不记 `goal`、`acceptance`、用户任务原文、结果摘要、prompt 与 worker 输出。`cause` 截断到 512 B。
- **幂等命中不写**：同一 `task_id` 重复 `submit`、同一 `round_id` 重复回调、已关闭 `question_id` 的迟到回调、`release_agent` 的第二次调用、重复的会话关闭回调，都不写审计。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 入队 | `submit` 对 `queued` 任务返回 `accepted=true`；同一 `task_id` 重复提交不产生第二条；`worker` 为空、队列满、任务不在 `queued` 分别返回正确错误；队列按 `(deadline, task_id)` 升序，同一截止时间按 `task_id` 升序 |
| 在册 session 派发 | 不在册、`offline`、忙、能力缺项、任务已在飞各返回对应 `reason`；校验失败不 `occupy`、不 `prompt`；成功顺序为四项校验 → `occupy` → `prompt` → `transition(running)` |
| profile 复用 | 点名 profile 时先 `worker_profiles()` 校验 profile 与能力；`page(AgentQuery(profile=name))` 只按 profile 过滤，调度核心自己选 `state=idle` 且能力覆盖的 session；有多个时按 `agent_id` 升序取第一个；`occupy` 失败不留占用 |
| profile 新建 | profile 存在、无空闲 session 时调 `new_worker_session(agent_id, profile, meta)`；`agent_id` 由调度核心分配且不与既有冲突；`SessionHandle` 返回后 `register` 再 `occupy`；不传 `command` / `args` / `cwd` / `env`；创建失败按 `offline` 退避且不登记空行 |
| 新建后未使用 | `new_worker_session` 返回期间任务被取消 / 终态时调用 `close(session)` 清理，不写注册表；已登记空闲的 session 不被关闭，可被后续复用 |
| 派发各步补偿 | `occupy` 失败不 `release`；`register` 成功、`occupy` 失败不 `release` 并清 `agent_reserve`；`prompt` 失败 `cancel` + `release` 并回队；`transition` 失败 `cancel` + `release` + 回队；每条路径都不留半占用 |
| 重试与耗尽 | `busy` / `offline` / 宿主不可用按指数退避写 `next_attempt_at`；超过 `max_dispatch_tries` 后任务置 `failed(dispatch_exhausted)` 并写 `task_failed` 触发；`capability` 与 `not_registered` 立即置 `failed` 并写触发；重试计数不写任务账本 `attempts` |
| 队列推进 | 有退避的条目被跳过、不同目标到期条目可先派；同一任务有在飞记录时不被重复排派发；`release` / `cancel` / `DISPATCH_RETRY` 都会唤醒推进 |
| 轮次结束 | `end_turn` 保持 `running` 并保留定时器；`error` / `cancelled` / `max_tokens` / `max_turns` 置 `failed` 并写 `task_failed` 触发；调度核心自己取消导致的 `cancelled` 忽略；`task.complete` 先到则回调只清理；重复 `round_id` 只处理一次 |
| 超时 | `DEADLINE` 在 `queued` / `running` / `blocked` 三种状态都置 `failed`；`running` 先 `cancel(session)` 再迁移；`ROUND_TIMEOUT` 先 `cancel(session)` 再 `failed`；`end_turn` 不解除超时 |
| 会话关闭 | 在册 session 关闭后置 `offline` 并清空 `current_task` / `session_id`；持有 `running` 或 `blocked` 任务时任务置 `failed` 并写 `task_failed` 触发；不自动重建 session、不自动改派；迟到或 `session_id` 不一致的关闭回调忽略；`done` 后与 `release_agent` 竞态不丢触发、不重复触发 |
| 待决策登记 | `track_question` 写入 `QuestionWatch` 并写一条 `awaiting_decision` 触发；同一 `question_id` 重复调用不再写第二条；用户任务非 `open` 时不写触发；超过告警阈值只记日志，不拒绝登记 |
| 权限超时 | `on_permission_timeout` 把 `running` 置 `blocked`、保留占用、不释放、不写第二条 `awaiting_decision`、不调 `wake_task`；删除轮次观察并解除轮次超时、保留截止；`blocked` 在截止到期时置 `failed` 并写 `task_failed` |
| 撤回 | `queued` 只删队列项；`running` 先 `cancel(session)` 再 `cancelled`；`blocked` 不再次 `cancel`、直接 `cancelled` 并释放；重复撤回返回 `conflict`；会话取消失败仍完成账本取消；用户任务仍 `open` 时写 `task_cancelled` 触发 |
| 释放 | `release_agent` 读到 `done` 后先 `result` 再写 `task_done` 触发并 `wake_task`；`release` 清占用保留 `session_id`；重复调用无副作用；任务已是 `failed` / `cancelled` 时只释放不重复通知；通知冲突 / 不可用不改已定状态 |
| lead 投递 | 投递泵按 `seq` 顺序取 `pending_lead_triggers`（账本只返回未投递且用户任务仍 `open` 的行）；`at < run_started_at` 的上一轮遗留触发跳过且不标记；`delivered` 才调 `mark_lead_trigger_delivered`；`conflict` / `unavailable` 留在队列并 arm `LEAD_RETRY`；`LeadNotice.request` 取完整原文、`result` 仅在 `done` 时带；不另存消息副本 |
| 唤醒 | 终态迁移后调用 `wake_task(task_id, TaskView)`；`blocked` 不唤醒；用户任务结束或 lead 投递失败不影响 `wake_task` |
| 幂等与并发 | 重复 `dispatch` 返回 `queued(inflight)` 或 `rejected(inflight)`；两个 `dispatch` 同时抢同一 session 只有一个 `occupy` 成功；两个 profile 任务并发时不会分配同一个 `agent_id`；重复 `release_agent` 无副作用 |
| 锁与线程 | `sched_lock` 临界区内没有 `await`；定时器线程不调任务账本 / 注册表；回调在事件循环线程同步处理，跨线程先 `call_soon_threadsafe` 排回；慢账本不阻塞定时器线程 |
| 启动与关闭 | 新进程内存表为空、不自动派发库中 `queued` / `running` / `blocked`、不自动补投旧触发；关闭时停止定时器、等在飞派发收尾、不主动改账本里的 `running` / `blocked` |
| 审计 | 每个成功动作恰好一条记录：调度动作 `layer=sched`，lead 触发写入 `layer=lead` 的 `lead.trigger.write`；`trace_id` 与调用方一致；失败、幂等命中、只读不写；`args` 不含用户任务原文、结果摘要与任务正文 |
| 契约 | 八个接口的返回类型与第 7 节一致；`track_question` 返回 `None`；`on_session_closed` 返回 `None`；`DispatchOutcome.status` 只取三种、`reason` 只取 5.6 的七种；错误码只来自 `top_design` 第 8 节；`release_agent` 返回 `None` 不抛异常 |

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 的部件或链路 | 本文对应 |
| --- | --- |
| 调度核心职责：校验在册、空闲、能力与一个 worker session 一个任务，点名 profile 时复用或请求创建 session，下发、超时取消、写 lead 触发 | 1、7.2–7.4、9.1–9.3 |
| 一次用户任务链路：`task.assign` → `submit` → 派发 → `task.complete` → `release_agent` → 触发投递 → `wake_task` | 8.1–8.4、8.10、9.4 |
| runtime 宿主接入：worker 是 session，hub 不启动、不停止 worker 进程，只传 profile 与 MCP 连接配置 | 1、1.2、2、7.2、8.4 |
| 每个框在做什么（调度核心） | 1、3、5.3 |
| 状态、持久化与失败模式：worker session 丢失、目标忙或不可用、超时、不自动恢复 | 5.1、5.7、7.3、7.4、7.6、9.2、9.3 |
| 权限与人工确认：权限超时按拒绝并 `session/cancel`、任务置 `blocked`、lead 补信息后重新派发 | 7.5、7.6、8.7、8.8、9.3、13.2 |
| lead 状态变化注入与评审触发：`lead_triggers` 写入、按 `seq` 投递、`LeadNotice` 组装、`delivered` 标记 | 5.8、7.8、9.4 |
| 审计日志：调度内部（入队、复用 / 创建 session、占用、下发、超时、lead 触发写入与注入） | 10 |
| 注册与占用分工：调度核心 `register` / `occupy` / `release` / `mark_offline`，ACP 客户端回调轮次、会话关闭与权限 | 2、7.2–7.8、8.2–8.8、9.1 |
| 失败模式「同一会话串行」：一个 worker session 同时只持有一个活动任务 | 5.3、6.2、7.2、7.6 |
| 不在本期：独立 ACP 子进程 worker、重启恢复、自动重建、进度 / 外部事件 / 专用查看界面 / worker 间通信 | 1.2、5.7 |

### 12.2 与 top_design.md 的对应

| top_design 6.2 的接口 | 本文 | 说明 |
| --- | --- | --- |
| `async submit(task: Task, meta) -> TaskReceipt` | 7.1 | 一致；`submit` 只入队，不建任务 |
| `async dispatch(task_id, meta) -> DispatchOutcome` | 7.2 | 一致；类型用 top_design 5.28 的 `DispatchOutcome`，字段与 `reason` 集合按 top_design 与本文 5.6 |
| `on_round_finished(task_id, outcome)` | 7.3 | 一致；`RoundOutcome` 用 top_design 5.29 |
| `on_session_closed(agent_id, session_id, reason)` | 7.4 | 一致；worker 置 `offline`、活动任务置 `failed`、不自动重建 |
| `track_question(ask, task_id, agent_id, session_id, trace_id)` | 7.5 | 一致；返回 `None`，写 `awaiting_decision` 触发 |
| `on_permission_timeout(question_id)` | 7.6 | 一致；置 `blocked` 且不重复写触发 |
| `async cancel(task_id, reason, meta) -> Ack` | 7.7 | 一致；`reason` 上限 512 B |
| `release_agent(agent_id, meta=None)` | 7.8 | 一致；`task.complete` 之后的释放、读结果、写触发、投递与唤醒入口 |
| 未列于 6.2：内部 `queue_pump` / `expire_task` / `finalize_terminal` / `on_timer` / `lead_delivery_pump` | 3、9.1–9.4 | 内部函数，不对 Agent 暴露，不新增 MCP 工具 |
| 未列于 6.2：`notify_lead(notice, meta) -> LeadDelivery` | 5.8、7.8、8.10、9.4 | ACP 客户端 6.5 的接口，由调度核心组装 `LeadNotice` 后调用 |
| 未列于 6.2：`worker_profiles()` / `new_worker_session` / `prompt` / `cancel` / `close` | 2、7.2、8.3、8.4、9.1 | ACP 客户端 6.5 的接口；`close` 只用于新建后未使用的 session 清理 |
| 未列于 6.2：任务账本 `result` / `user_task` / `events` / `append_lead_trigger` / `pending_lead_triggers` / `mark_lead_trigger_delivered` | 5.8、7.4–7.8、8.10、9.4 | 任务账本 6.4 的只读与触发接口 |
| 未列于 6.2：注册表 `mark_offline` / `get` / `page` / `register` / `occupy` / `release` | 2、7.2、7.4、8.2–8.6、8.10 | 注册表 6.3 的接口，`mark_offline` 由 `on_session_closed` 调用 |
| 未列于 6.2：`wake_task(task_id, TaskView)` | 1、7.3、7.4、7.7、8.5、8.6、8.9、8.10 | MCP 工具面 6.1 的单向回调，不是 MCP 工具 |
| 未列于 6.2：`DispatchOutcome` / `RoundOutcome` / `LeadNotice` / `LeadDelivery` / `TaskView` | 4、5.6、5.8、7、8 | 沿用 top_design 5.25–5.29 与 5.15，不新增对外类型 |

### 12.3 函数覆盖表

接口与图的对应（`submit`、`dispatch` 在册、`dispatch` profile 复用、`dispatch` profile 新建、`on_round_finished`、`on_session_closed`、`track_question`、`on_permission_timeout`、`cancel`、`release_agent`，共 10 张时序图）：

| 接口 / 路径 | 出现的图 |
| --- | --- |
| `submit` | 8.1 |
| `dispatch`（点名在册 session） | 8.2 |
| `dispatch`（点名 profile，复用空闲 session） | 8.3 |
| `dispatch`（点名 profile，新建 session） | 8.4 |
| `on_round_finished` | 8.5 |
| `on_session_closed` | 8.6 |
| `track_question` | 8.7 |
| `on_permission_timeout` | 8.8 |
| `cancel` | 8.9 |
| `release_agent` | 8.10 |

全部函数与元素：

| 函数 / 元素 | 出现的图或流程 |
| --- | --- |
| `submit` | 8.1、9.2 |
| `dispatch` | 8.2、8.3、8.4、9.1、9.2 |
| `admit_dispatch` | 3、8.2、8.3、8.4、9.1 |
| `compensate_dispatch` | 3、9.1（失败分支与补偿表） |
| `on_round_finished` | 8.5、9.3 |
| `on_session_closed` | 8.6、9.3 |
| `track_question` | 8.7、9.3、5.8 |
| `on_permission_timeout` | 8.8、9.3 |
| `cancel` | 8.9、9.3 |
| `release_agent` | 8.10、9.3 |
| `finalize_terminal` | 3、8.5、8.6、8.9、8.10、9.3、5.8 |
| `queue_pump` | 3、8.1、9.2 |
| `expire_task` | 3、9.3 |
| `lead_delivery_pump` | 3、8.10、9.4 |
| `on_timer` | 3、9.2、9.3、9.4 |
| `trigger_guard` | 3、5.3、5.8、7.5、7.6 |
| `queue_index` | 8.1–8.4、8.9、9.2、5.2 |
| `inflight_table` / `round_watch` / `question_index` | 8.2–8.10、9.2、9.3、5.2 |
| `timer_service` | 8.1–8.10、9.2–9.4 |
| `SchedulerConfig` / `AgentId 分配器` | 3、4.1、4.9、8.3、8.4、5.5 |
| 审计日志 | 8.1–8.10、10 |
| 注册表 | 8.2–8.6、8.9、8.10、9.1 |
| 任务账本 | 8.2–8.10、9.1–9.4、5.8 |
| ACP 客户端 | 8.2–8.4、8.8、8.10、9.1、9.4 |
| runtime 宿主 | 8.4、1.2 |
| MCP 工具面（`wake_task`） | 8.5、8.6、8.9、8.10 |

### 12.4 与上游文档的差异与 low design 说明

已按 golden 对齐（[structure.md](../structure.md)、[top_design.md](../top_design.md)、[mcp.md](../mcp.md)、[datatype.md](../datatype.md)、[proposal.md](../proposal.md)）：worker 是 runtime 宿主中的 session；调度核心不启动、不停止、不回收 worker 进程，不持有 `command` / `args` / `cwd` / `env`；接口严格取 top_design 6.2 的八个；任务状态、错误码、持久化表与 lead 触发种类均不新增。以下是本文的 low design 补充与剩余问题：

- **worker 模型替换**：删除进程管理、模板新建、会话准备步骤与进程相关字段；调度核心改为通过 `new_worker_session(agent_id, profile, meta)` 请求创建或复用同 profile 空闲 session。`wake_task` 仍由 MCP 工具面回调，不是 MCP 工具。
- **`AgentQuery` 没有 `state` 字段**：structure 的时序图写作 `page(AgentQuery(profile, state=idle))`，但 top_design 5.6 的 `AgentQuery` 只有 `capability` 与 `profile`。本文按类型实际字段 `page(AgentQuery(profile=name))` 查询，由调度核心在结果中过滤 `state=idle`、`current_task=None` 与能力覆盖，并按 `agent_id` 升序取第一个；不修改 golden 类型。
- **队列排序**：`datatype.md` 1.1 只要求按 `deadline` 排序；本文把它细化为全局单队列按 `(deadline, task_id)` 排序，不按 worker 分桶。这样不同目标的任务不会相互头部阻塞，同时保留同截止时间的 FIFO；这是 low design 细化，未新增字段。
- **`blocked` 的后续**：structure 写「lead 补完信息后可重新排队」，但本期 11 个 MCP 工具没有重新排队 / 恢复接口。本文不发明工具或新状态：`blocked` 任务由 lead 用新 `task.assign` 在同一 `user_task_id` 下重新派发，旧任务用 `task.cancel` 撤回或等 `deadline` 置 `failed`；任务账本保留 `blocked → queued` 允许边供未来恢复入口，但本期调度核心不调用该迁移。该差异记入 13.2。
- **`on_permission_timeout` 不重复写触发**：`track_question` 已写 `awaiting_decision`，C7 要求同一待决策至多一条；因此权限超时只置 `blocked`，不再次写触发、不 `wake_task`。这与旧模型「超时后再发一条 `awaiting_decision`」不同，按 golden 的 C7 收紧。
- **超时状态**：`DEADLINE` 在 `queued` / `running` / `blocked` 都置 `failed`，服从 `datatype.md` 1.1；`ROUND_TIMEOUT` 先 `session/cancel` 再置 `failed`。本期不设 `blocked` 自动存活期定时器、不做轮次结束后的催办；`end_turn` 只保持 `running` 等待 `task.complete` 或超时。
- **触发去重与账本接口**：`trigger_guard` 是仅内存的 low design 防重；任务账本 `append_lead_trigger` 没有幂等键，`pending_lead_triggers` 没有游标或丢弃接口。调度核心按 `seq` 顺序投递；`pending_lead_triggers` 只返回未投递且用户任务仍 `open` 的行，所以已结束用户任务的未投递触发不会占用读取窗口，但仍保留在表中需要后续运维清理（13.2）。
- **投递与账本标记之间的失败**：`notify_lead` 返回 `delivered` 后若 `mark_lead_trigger_delivered` 失败，账本仍显示未投递；本文让投递泵记录失败并在本次运行内防重复注入，跨重启的去重属于提案的容灾范围。任务账本或注册表可用性错误不伪造状态、不绕过账本。
- **`close` 的使用边界**：top_design 7 把 `close` 列在调度核心 → ACP 客户端；本期它只用于「新 session 已返回但任务在登记前已被取消 / 终态」的清理，不用于任务完成后的回收（空闲 session 复用）、不用于关闭 runtime 进程或 lead session。worker session 丢失由宿主经 `on_session_closed` 报告。
- **成功与失败的幂等边界**：`submit` 按 `task_id` 幂等、`release_agent` 按 `agent_id` 幂等、`on_round_finished` 按 `round_id` 去重、问题回调按 `question_id` 去重；`cancel` 重复调用返回 `conflict`，由 MCP 的 `client_request_id` 覆盖；这些口径与 `mcp.md` 一致。
- **重启不恢复**：调度核心启动不读任务账本未完成任务、不重建队列；投递泵记录 `run_started_at` 并跳过更早的遗留触发，不自动补投标记，与 structure「重启后不自动重派在飞任务，也不自动补投触发或重建 runtime 会话」一致；自动恢复、会话收敛与跨重启幂等属于 [proposal.md](../proposal.md)。

## 13. 未决问题

### 13.1 已决策

- **worker 是 session**：调度核心不启动、不停止、不回收 worker 进程，不持有 `command` / `args` / `cwd` / `env`；通过 ACP 客户端按 profile 请求创建或复用 session，把 worker 生命周期留给 runtime 宿主。理由：golden 明确 hub 只做常驻中枢，worker 与 lead 都在同一 runtime；旧进程管理模型移入 proposal。
- **点名 profile 的复用顺序**：先 `worker_profiles()` 确认 profile 与能力，再 `page(AgentQuery(profile=name))` 过滤同 profile 空闲且能力覆盖的 session，按 `agent_id` 升序取第一个复用；没有才 `new_worker_session(agent_id, profile, meta)` 并分配新的 `agent_id`。理由：不替 lead 选人，但同一 profile 的既有空闲 session 可复用；按 `agent_id` 排序保证测试确定性。
- **四项校验与不换人**：在册（或 profile 可用）、空闲、能力覆盖、一个 worker session 一个任务；校验失败不自动换人、不自动改派，忙或宿主不可用时留在队列按退避重试，重试耗尽或不可重试时任务置 `failed` 并写 `task_failed` 触发通知 lead。理由：选人归 lead，通知只能经 lead 触发链路；不新增工具或触发种类。
- **队列排序与推进**：全局单队列按 `(deadline, task_id)` 排序，退避条目跳过，`queue_pump` 单飞、`dispatch` 独立异步；理由：EDF 与同截止时间 FIFO，兼顾不同目标不头部阻塞。
- **终态触发唯一**：每个任务终态（`done` / `failed` / `cancelled`）在用户任务仍 `open` 时至多写一条对应 kind 的 lead 触发；`trigger_guard` 防重复；用户任务结束后的触发不投递。理由：C7 与 C8；不维护通知计数或消息副本。
- **轮次结束不等于完成**：`end_turn` 保持 `running` 等 `task.complete`；`error` / `cancelled` / `max_tokens` / `max_turns` 置 `failed` 并触发；调度核心自己取消导致的 `cancelled` 忽略。理由：完成只以 `task.complete` 为准，不引入新状态。
- **超时与关闭**：`DEADLINE`（含 `blocked`）与 `ROUND_TIMEOUT` 置 `failed`；`on_session_closed` 把 worker 置 `offline`、活动任务置 `failed` 并写触发，不自动重建或改派。理由：datatype 1.1 与 structure 的失败模式；配合 lead 重新派发。
- **权限超时不重复触发**：`track_question` 写 `awaiting_decision`，`on_permission_timeout` 只把 `running` 置 `blocked`、保留占用，不再写第二条；`blocked` 仍受 `DEADLINE` 约束。理由：C7 同一待决策至多一条 trigger，避免 lead 被重复唤醒。
- **lead 投递泵**：按 `lead_triggers.seq` 取未投递项，按 `user_tasks.request` / `Task` / `TaskResult` / `TaskEvent` 组装 `LeadNotice`，不落库；只在用户任务仍 `open` 时投递；`delivered` 才 `mark_lead_trigger_delivered`，`conflict` / `unavailable` 留队列按指数退避重试；单飞、不阻塞状态迁移。理由：golden 的 lead 触发链路与 C7/C8；不新建消息表或查询表。
- **释放顺序**：`task.complete` 之后 `release_agent` 读结果、写触发并排投递、释放占用、`wake_task`；投递失败不回滚终态，也不阻止释放与唤醒。理由：状态事实与通知投递分离；lead 可用 `task.wait` 重读终态结果。

### 13.2 仍未决

- **`blocked` 任务如何补信息后重新排队**：本期没有恢复 / 重新排队工具，lead 只能新 `task.assign` 一个子任务，旧 `blocked` 任务由 `task.cancel` 或 `deadline` 结束。任务账本已保留 `blocked → queued` 的允许边，但本期没有 MCP 工具与调度路径触发它；是否增加一个由 lead 点名原任务的重新派发入口，还是坚持新建任务，需要 lead 侧实际使用后再定；当前按不新增工具处理。
- **已结束用户任务未投递触发的账本保留**：`append_lead_trigger` 只在用户任务 `open` 时生成，但任务可能在该触发投递前结束；`pending_lead_triggers` 已过滤掉用户任务非 `open` 的行，不影响后续 `open` 用户任务的投递，但账本没有删除或标记这些行的接口，行会持续保留。是否在任务账本增加丢弃接口或由运维清理，留待后续决定。
- **启动水位与遗留触发窗口**：上一轮遗留且用户任务仍 `open` 的未投递触发会在 `pending_lead_triggers` 中排在前面；投递泵按 5.8 的 `run_started_at` 跳过它们但不标记，若遗留触发数量达到 `limit`（50，账本上限 200），本轮新触发可能被窗口挡住而暂读不到。后续需要账本提供游标 / 丢弃或更大窗口，本期先记录为 low design 限制。
- **`append_lead_trigger` 与 `mark_lead_trigger_delivered` 的幂等与失败补偿**：任务账本接口没有幂等键，投递后标记失败或账本重试可能造成重复触发 / 重复注入；本期以内存 `trigger_guard` 与 ACP 侧审计减轻，跨重启去重仍依赖提案的容灾能力。是否让任务账本对 `(task_id, kind)` / `seq` 提供幂等写入，留到任务账本设计后续确认。
- **`new_worker_session` 的参数形态与宿主能力核对**：top_design 留到 low design 的「profile 参数形态、`SessionHandle.capabilities` 与 profile 能力是否一致、宿主会话上限错误如何映射」仍未定；本文按 profile 能力做四项校验、按 `capabilities` 仅作 ACP 会话能力记录，若宿主返回的 session 能力与 profile 不一致时的选择规则需要与 ACP 客户端、runtime 宿主适配一起确定。

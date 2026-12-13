# design spec：任务调度器

> 组件级设计：把 [top_design.md](../top_design.md) 第 6.2 节的七个接口细化到「一条队列项有哪些字段、派发分几步、每步失败回滚什么、超时置哪个状态、回调在哪个线程执行」。
> 上游依赖：数据类型见 [top_design.md](../top_design.md) 第 3–5 节；部件职责与派活链路见 [structure.md](../structure.md)；任务状态机与存储约束见 [design/task_ledger.md](task_ledger.md)；占用与在册规则见注册表 design（`docs/design/registry.md`）。
> 本文只写调度契约与行为边界，不含 Python 实现、SQL 与性能优化。
> 术语：ACP（Agent Client Protocol，智能体客户端协议）、MCP（Model Context Protocol，模型上下文协议）、EDF（Earliest Deadline First，最早截止时间优先）、TTL（Time To Live，存活期）。

## 1. 职责与边界

任务调度器（下称「调度器」）是 hub 里唯一决定「现在把哪个已入队任务交给 lead 点名的哪个 worker」的部件。它把账本里的 `queued` 任务变成一次真实轮次：校验目标可用、占用 worker、准备会话、发 `session/prompt`、把任务推进到 `running`；轮次结束后按结果收尾，超时则中断并回报。派给谁由 lead 决定，调度器只执行与守护，不比较、不推荐、不自行换人。

负责：

- **接单入队**：输入 MCP 工具面已经建好的 `Task` 与 `RequestMeta`，输出 `TaskReceipt` 和一条按 lead 点名目标分桶的队列项；它不重复建任务，只把账本里的 `queued` 任务纳入调度索引。
- **派发**：输入 `TaskId`，输出 `DispatchOutcome`（`dispatched` / `queued` / `rejected`）。它做「在册、空闲、能力覆盖、一 worker 一个任务」四项校验；在册目标按 `occupy → channel → ensure_session → prompt → transition(running)`，模板目标按 `spawn（内部 register）→ channel → ensure_session → occupy → prompt → transition(running)`，任一步失败都按 9.1 的补偿表回滚。
- **模板新建**：输入 lead 点名的 `TemplateName` 与 `TaskSpec`，输出新 worker 的一次完整派发。它用 `asyncio.to_thread` 调进程管理 `spawn`（同步阻塞到 `Popen` 与 `register` 都完成、返回 `ProcessInfo(state=ready)`），再取 `channel`、建会话、占用、派发；没有「等注册」轮询。失败时停掉半成品进程，不留下无人认领的 worker。
- **轮次收尾**：输入 ACP 客户端回调的 `RoundOutcome`，输出「继续等结果」「催办」「判失败并释放」三种动作之一。任务是否完成只以 `task.complete` 为准，轮次结束本身不改变任务状态。
- **权限超时交接**：输入 ACP 客户端回调的 `QuestionId`，输出「任务置 `blocked`、占用保留、经 ACP 投递 `awaiting_decision`」；它不裁决权限，只承担超时后的任务侧收尾。
- **终态通知**：输入进入终态的任务号，最终得到一次 `LeadDelivery`。`done` 时用账本 `result` 读结果组 `LeadNotice(task_done)`，`failed` / `cancelled` 同理带原因；统一调 ACP 客户端 `notify_lead`——P0 由 ACP 写 lead 收件箱，P1 托管 lead 且会话空闲时才推送。通知发完后调 MCP 工具面 `wake_task`，让 `task.wait` 的等待者醒。
- **撤回**：输入 `TaskId` 与 `reason`，输出 `Ack`。它按任务当前状态分别处理队列项、轮次、占用与定时器，任务置 `cancelled` 后不再参与调度。
- **释放**：输入 `AgentId`，输出一次幂等的占用释放与任务处置。它同时是进程管理 `on_exit` 的接收端和 `task.complete` 之后的释放入口；按账本状态决定「只释放」「判失败」「回队列」还是「取消」。
- **计时**：输入截止时间、轮次开始时间、宽限期与重试退避，输出一次到点动作。截止时间、轮次超时、宽限、`blocked` 存活期、派发退避共用一套定时器。
- **重启重建**：输入账本 `unfinished()` 的未完成任务列表，输出重建后的队列、在飞表与需要补做的状态迁移。

不负责：

- **不选人**：派给谁由 lead 在 `task.assign` 里点名；调度器不比较候选、不打分、不推荐，也不因为目标忙就自行换一个 worker。换人只能是 lead 重新 `task.assign`。
- **不建任务、不写结果**：任务由 MCP 工具面调账本 `create_task` 建立，结果由 worker 调 `task.complete` 经账本 `attach_result` 写入。调度器只接收已存在的 `Task`，不构造 `TaskSpec`，也不碰 `TaskResult`。
- **不判定状态迁移合法性**：调度器决定「该做什么动作」，`transition` 的允许边、`attempts` 自增、C1/C2 由账本校验。遇到账本返回 `conflict` 时调度器回滚自己的动作并记录，不绕过账本改状态。
- **不拥有待决策问题**：`ask.pending` 的数据源是 ACP 客户端的挂起表；调度器只保留 `question_id → task_id` 的镜像用于超时收尾（见 4.8），不回答、不删除 ACP 侧的问题。
- **不管理进程与会话**：拉起、停止是进程管理的职责，建会话、发轮次、取消轮次是 ACP 客户端的职责；调度器只发指令并处理结果。
- **不裁决权限**：权限四档、`session/request_permission` 的应答、`session/cancel` 的具体协议动作都在 ACP 客户端；调度器只处理「超时后任务怎么办」。
- **不持久化**：队列、在飞表、问题镜像、定时器都在内存；重启以账本 `unfinished()` 为准重建，调度器不写 SQLite、不写文件。
- **不写业务审计正文**：只在成功改变调度状态后投递一条 `layer = sched` 的摘要，失败由调用方按自己的层记录；任务目标、验收标准、prompt 正文不进调度审计。

硬约束：**调度器只做调度决策，不重判账本状态机；任何一次占用都必须有配对的释放，任何一次 `running` 都必须至少有一个能把它带出 `running` 的定时器或回调。**

### 1.1 P0 部分：核心闭环

分级口径见 [p0_p1.md](p0_p1.md)：P0 是正常运行时完成「lead 派活 → worker 执行 → 交结果 → lead 汇总」闭环所必需的功能，并包含看板与审计；P1 是只在异常恢复、运维、升级或可选形态下才用到的功能。P0 不得依赖任何 P1 能力。

| 能力 / 机制 | 对应章节或接口 | P0 说明 |
| --- | --- | --- |
| `submit` 接单入队 | 7.1、8.1 | lead 经 `task.assign` 建任务后的唯一入队入口：校验 `state = queued`、`deadline`、`worker`、队列容量与 brief 长度，写 `QueueEntry`、arm `DEADLINE`、排一次不等待结果的 `dispatch`；按 `task_id` 幂等。没有它，账本里的 `queued` 任务永远进不了调度索引。 |
| `dispatch`：在册目标与模板新建两条派发路径 | 7.2、8.2、8.3、9.1 | 在册目标四项校验后按 `occupy → channel → ensure_session → prompt → transition(running)` 下发（8.2）；模板目标先 `page(AgentQuery(template = name))` 复用同模板空闲实例，无空闲才 `spawn（阻塞到 ready 且已 register）→ channel → ensure_session → occupy → prompt`（8.3）。同一接口两条路径都要实现：它是「lead 派活 → worker 执行」的唯一通道，去掉即闭环断点；`max_spawn_per_template = 1` 串行 spawn、实例数受全局进程上限约束（4.4、5.5），多实例复用是 P0 的派发形态而非增强项。它同时是 7.2 备注里的修复入口（队列丢失、重启后手工重试）。 |
| `on_round_finished` | 7.3、8.4、9.2 | 轮次结束的收尾判定：`end_turn` 保持 `running` 并 arm `ROUND_GRACE`；`cancelled`、限额、`error` 判 `failed` 并通知；按 `round_id` 幂等，迟到回调丢弃。没有它，进入 `running` 的任务只能等超时。 |
| `track_question` 与问题镜像 | 7.7、4.8、5.2 | `question_id → QuestionWatch` 的进程内镜像，是 `on_permission_timeout` 反查任务号的唯一来源，属 7.4 的前置，不能拆到 P1。 |
| `on_permission_timeout` | 7.4、8.5 | 权限超时把任务置 `blocked`、保留占用、投递 `awaiting_decision`、arm `BLOCKED_TTL`；缺它则权限超时后任务卡在 `running`，与 5.3「不允许卡在 `running`」直接冲突。 |
| `cancel` | 7.5、8.6 | lead 撤回的唯一入口；按 `queued`、`running`、`blocked` 分别清队列项、轮次、问题镜像、占用与全部定时器。 |
| `release_agent`：`task.complete` 之后的释放与进程退出 `on_exit` | 7.6、8.7、9.2 | `done` 分支先 `result` 读结果、组 `LeadNotice(task_done)` 投递，再 `wake_task`，最后 `release` 并清定时器（8.7）；没有它 `task.wait` 永不返回、worker 无法复用，闭环断在最后一步。进程退出时按账本状态判 `running → failed`、`blocked → queued`（未过截止且 `attempts < max_attempts`）或 `blocked → cancelled`，`blocked → queued` 是 5.3 `BLOCKED` 相位的唯一出口。两种场景共用一个幂等入口，所以整条分支都属 P0。 |
| 队列 `queue_index`、在飞表与轮次观察 | 5.2、4.5、4.6、4.7 | 桶内按 `(deadline, task_id)` 排序的 `claim`、`put`、`remove`；`inflight_table` 防同一任务重复派发，`agent_reserve` 防同一 worker 并发，`round_watch` 承载超时、宽限与去重。 |
| 调度相位与硬约束 | 5.3 | `QUEUED → ADMITTED → OCCUPIED / SESSION_READY → PROMPTED → RUNNING → AWAITING_RESULT / BLOCKED` 的相位表；「`occupy` 成功后的失败必 `release`」「一 worker 一任务」「不卡在 `running`」都在这一节，补偿定位依赖它。 |
| 定时器与到期路由 | 4.9、5.2、9.2 | 单线程 + 堆 + 代次的 `timer_service`、按 kind 路由的 `on_timer`、统一到期出口 `expire_task`；`DEADLINE`、`ROUND_TIMEOUT`、`ROUND_GRACE`、`BLOCKED_TTL` 四类到期动作全部生效。`DISPATCH_BACKOFF` 作为队列唤醒机制归 P0（7.6 释放后 arm 0 秒），作为失败退避策略归 1.2。 |
| 派发失败补偿 `compensate_dispatch` | 9.1、4.11 | P0 保留「按 `DispatchRecord.phase` 决定回滚深度、不留半占用、任务回 `queued`、不可重试时通知」；只回滚与回队，不做自动退避重排（归 1.2）。 |
| 终态通知与唤醒 | 4.10、8.5、8.7 | `LeadNotice` 四种 kind 与 `state`、`summary`、`reason`、`refs` 口径；固定「先迁移 → 再提交投递 → 再 `wake_task` → 最后释放」；只有 `done`、`failed`、`cancelled` 迁移后唤醒，`blocked` 不唤醒（13.1）。 |
| 配额、边界与错误映射 | 5.5、5.6 | `queue_capacity`、`max_inflight_dispatch`、`max_question_watches`、`brief_max_b`、`notice_body_max_b`、`cause_max_b`、`max_attempts` 及其超限行为；错误码只取 top_design 8 的七种，`dispatch` 三种 status 与错误码的关系在 5.6。`max_dispatch_tries` 与退避时长归 1.2。 |
| 时间与标识口径 | 5.4、4.12 | 截止时间用墙钟、定时器用单调时钟；排序键 `(deadline, task_id)`；`round_id`、`TimerToken`、`message_id` 只在进程内有效，跨重启靠 `question_id`、`round_id` 与账本状态判断。恢复顺序与重试计数归 1.2。 |
| 调用方、线程纪律与锁顺序 | 6.1、6.2 | 调度只有一个事件循环线程、定时器线程只报到期、回调同步短处理、跨线程先 `call_soon_threadsafe`、`sched_lock` 与 `timer_service.cv` 是唯一允许的嵌套顺序；违反即与账本、注册表的线程约束冲突。 |
| 调度审计 | 10 | `layer = sched` 的九种 kind（`reconcile` 独有的 `sched.fail`、`sched.requeue`、`sched.cancel` 记录除外）、成功才写、一条动作一条、不含正文；审计按统一口径整体属 P0。 |
| 内存形态、启动与关闭 | 5.1、5.7 | 队列、在飞、轮次、问题镜像、定时器全在内存，不落盘、不写文件；启动建空表并起定时器线程，关闭停表、等在飞最多 `shutdown_drain_s`、按 9.1 回滚在飞派发、不主动改 `running` 与 `blocked`。P0 启动不调 `reconcile`，见 1.2。 |

只实现 P0 时本模块的形态：入队 → 派发（在册与模板新建）→ 轮次收尾与权限超时交接 → 终态通知与唤醒 → 释放这条闭环完整，四类定时器到期动作、5.3 的相位与硬约束、10 的调度审计都不变。队列只有 `submit` 与 7.2 的显式 `dispatch` 两个创建来源：启动时不调 `reconcile`、不读 `task_ledger.unfinished()`，内存表全空。重启后账本里未完成的任务保持原状——`queued` 没有队列项、`running` 与 `blocked` 无人收尾——由 lead 或运维用 7.2 显式 `dispatch` 补建条目重派、用 7.5 `cancel` 撤回，hub 不自动收敛。派发失败一律回滚到 `queued` 并（不可重试时）通知，不 arm 退避、不做自动重排，`max_dispatch_tries` 与 `dispatch_exhausted` 不会出现。其余配额（`queue_capacity`、`max_inflight_dispatch`、`max_attempts`、`max_question_watches`）不变，`blocked → queued` 仍由 7.6 的进程退出分支驱动。

P0 跨模块依赖：`task_ledger.task/events/transition/result`、`registry.get/page/occupy/release`、`acp_client.ensure_session/prompt/cancel/close/notify_lead`、`process_manager.spawn/stop/channel`、`mcp_tool_surface.wake_task`、`audit_log.emit`。其中 `acp_client.close` 只出现在 8.3 第 26 步的模板占用失败回滚，`registry.page` 只用于同模板空闲实例复用（7.2、8.3），两者都是 P0 路径必需。`task_ledger.unfinished` 不在 P0 依赖内，它只被 `reconcile` 调用（见 1.2）；调度器也不调 `task_ledger.create_task` 与 `attach_result`，任务由 MCP 工具面建、结果由 worker 交（见 1「不负责」）。

P0 为 P1 预留的边界：`QueueEntry` 的 `dispatch_tries`、`next_attempt_at`、`last_error`（4.5）在 P0 就填好，P0 只把 `next_attempt_at` 用于 7.6 的 0 秒唤醒，P1 用它做退避最早再试时间。`TimerKind.DISPATCH_BACKOFF`（4.9）在 P0 只用「0 秒唤醒」这一种用法，P1 用同一 kind 装指数退避，枚举不增项。`SchedulerConfig` 的 `max_dispatch_tries`、`backoff_base_s`、`backoff_max_s`（4.4）在 P0 读出但不生效，P1 直接接管，配置键不变。`DispatchFailure.retryable`（4.11）在 P0 只决定「失败后是否通知」，P1 用它决定「是否重排」，字段不增不改。`DispatchOutcome.reason`（4.2）的取值集合不变，P0 会出现 `busy`、`offline`、`not_registered`、`capability`、`inflight`、`terminal`，`backoff` 留给 P1。`task_ledger.unfinished()`（2、5.7、9.3）与 `reconcile(tuple[Task, ...])`（3 函数清单）的签名在 P0 就定好，P1 接上时不改账本接口。10 的 `sched.fail`、`sched.requeue`、`sched.cancel` 三种 kind 与 `cause = hub_restarted` 口径保留给恢复动作。5.7 的启动顺序在 P0 简化为「建空表即开放 `submit` 与 `dispatch`」，P1 只在这条序列里插入 `reconcile` 一步，装配层调用不变。

### 1.2 P1 部分：非核心功能

| 能力 / 机制 | 对应章节或接口 | 延后理由与 P0 降级 |
| --- | --- | --- |
| `reconcile`：启动重建与 `unfinished()` 恢复 | 9.3、5.7、5.1、5.4 | 只在进程重启后跑一次，正常一次运行用不到；P0 下启动只建空表并直接开放 `submit` 与 `dispatch`，账本里 `queued` 虽仍是 `queued` 但没有队列项，`running` 与 `blocked` 也没有人收尾，全部由 lead 经 7.2 显式 `dispatch` 或 7.5 `cancel` 人工收敛。 |
| 重启后的重试计数与队列账本一致性修复 | 5.4、5.2、13.1 | `dispatch_tries` 与 `next_attempt_at` 不持久化、重启归零，以及「账本 `queued` 无条目」的一致性修复都只在 `reconcile` 里做；P0 让不一致继续存在，只保证 `dispatch` 的 `claim` 落空时按 8.2 第 3 步从账本补建条目再派发。 |
| 派发失败的自动重试与指数退避 | 9.1、5.5、4.4、13.1 | `DISPATCH_BACKOFF` 指数退避（`backoff_base_s` 到 `backoff_max_s`）、`dispatch_tries` 计数、到 `max_dispatch_tries` 判 `failed(dispatch_exhausted)`；P0 只保证失败后不留半占用、任务回 `queued` 一次，不自动重排——按 9.1 口径可重试失败不通知 lead，所以在 P0 下这类任务要等 lead 重新 `task.assign` 或运维显式 `dispatch`。 |
| 重试耗尽的通知分支 | 5.5、4.10 | `dispatch_exhausted` 的 `notify_lead(task_failed)` 与 `wake_task`；P0 没有自动重试，就没有「重试耗尽」这条终态路径，也不会产生这条通知。 |
| `blocked` 任务的重启重排 | 5.7、9.3、4.5 | 恢复时把 `blocked` 按截止与 `attempts` 重新入队依赖 `unfinished()` 与 `resume_from_blocked` 标记；P0 下 `blocked` 只能由 7.4 的 `BLOCKED_TTL` 到期转 `cancelled`，或由 lead 7.5 撤回，不存在「重启后自动回队」。P0 只保证进程退出当场的那一次 `blocked → queued`（7.6），P1 才保证跨重启的重新入队。 |
| 关闭后重启的自动收尾 | 5.7 关闭、9.3 | 5.7 的关闭刻意不主动把 `running` 改成 `failed`、不把 `blocked` 改成 `queued`，把收尾留给下一次启动的 `reconcile`；P0 下这些任务重启后保持原状，需人工处置。P0 只保证「退出得快且不写多余状态」，P1 才保证重启后自动对齐账本。 |
| 恢复动作的审计与 `cause = hub_restarted` | 10、9.3 | `reconcile` 写的 `sched.fail`、`sched.requeue`、`sched.cancel`（`cause = hub_restarted`）只在恢复时出现；P0 不产生这类记录，人工处置留下的记录走 7.5 与 7.6 的正常 kind。 |

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| MCP 工具面（`task.assign`） | `submit(task, meta)` | `async`（立即返回） | 任务已由工具面 `create_task` 建好；`submit` 只入队，立即返回 `TaskReceipt` |
| MCP 工具面（`task.cancel`） | `cancel(task_id, reason, meta)` | `async`（等待结果） | 撤回并释放；任务置 `cancelled` |
| MCP 工具面（`task.complete` 之后） | `release_agent(agent_id, meta)` | 通知 | 任务已是 `done`，释放占用；与进程退出共用同一入口 |
| MCP 工具面 / 运维（显式重试） | `dispatch(task_id, meta)` | 异步等待结果 | 修复入口；正常派发由 `submit` 自己排的调度任务触发，工具面不阻塞等它 |
| ACP 客户端 | `on_round_finished(task_id, outcome)` | 回调 | 轮次结束；在事件循环线程同步处理，只做短调用 |
| ACP 客户端 | `on_permission_timeout(question_id)` | 回调 | 权限升级超时；在事件循环线程同步处理 |
| ACP 客户端 | `track_question(ask, task_id, agent_id, session_id, trace_id)` | 通知 | 升级时登记问题镜像，供超时收尾查 `task_id` |
| 进程管理 | `release_agent(agent_id, meta)` | 通知（`on_exit` 适配） | 进程退出后释放占用并按账本状态处置任务；必须先于同名重新 `register` |
| 调度器 → 任务账本 | `task`、`events`、`transition`、`result`、`unfinished` | 同步 | `task` / `events` / `unfinished` / `result` 读；`transition` 推进状态；终态后读 `result` 组通知，`task` + `events` 组 `TaskView` 供 `wake_task` |
| 调度器 → 注册表 | `get`、`page`、`occupy`、`release` | 同步 | 四项校验、取模板、找同模板空闲实例、占用与释放；注册表纯内存，调用短 |
| 调度器 → ACP 客户端 | `ensure_session`、`prompt`、`cancel`、`close`、`notify_lead` | 异步 | 建会话、发轮次、投递 lead 通知；`notify_lead` 返回 `LeadDelivery` |
| 调度器 → MCP 工具面 | `wake_task(task_id, TaskView)` | 通知（回调） | 任务进入终态后唤醒 `task.wait` 等待者；工具面注册的进程内回调，不是 MCP 工具 |
| 调度器 → 进程管理 | `spawn`、`stop`、`channel` | `spawn` 用 `asyncio.to_thread` 包同步调用；`stop` 异步；`channel` 同步只读 | 只有模板路径用 `spawn`；`spawn` 阻塞到 `Popen` 与 `register` 完成并返回 `ProcessInfo(state=ready)`；两条路径都经 `channel` 取 stdio 通道 |
| 调度器 → 审计日志 | `emit(AuditRecord)` | 单向投递 | 成功改变调度状态后一条；入队即返回，失败不回滚 |
| 定时器线程 → hub 事件循环 | `call_soon_threadsafe(on_timer, TimerEntry)` | 单向投递 | 定时器线程只报到期，不做业务判断 |
| 看板 / CLI | 经账本与注册表读取 | 旁路 | 调度器不提供查询接口，也不被看板直接调用 |

调度器自身只依赖五样东西：`domain` 里的纯数据类型、`errors` 的错误类型、启动时注入的配置、注入的账本/注册表/ACP/进程管理端口，以及审计日志端口。它**不** import `agent_hub.acp`、`agent_hub.mcp_server`、`agent_hub.gui` 或具体的 SQLite 实现，避免与「`hub/` 不得 import `acp` / `mcp_server`」的分层规则冲突；具体实现在装配层注入，端口协议定义在 `hub/` 内。它也不反向调用 MCP 工具面：需要 lead 知道的通知一律经 ACP 客户端的 `notify_lead` 投递；唯一反向调用是 `wake_task`，那是工具面注册给调度器的单向回调（与事件入口的 `wake(event)` 同类），不是 MCP 工具。

## 3. 设计结构

图中的箭头表示数据流，标注的是流过去的数据；返回数据沿原边反向流动、只画一次。分区按调度器的接口划分——`submit`、`dispatch`、`on_round_finished`、`on_permission_timeout`（含 `track_question`）、`cancel`、`release_agent` 各一个执行区；**公共流水线与共享资源不分区**：四项校验 `admit_dispatch`、失败补偿 `compensate_dispatch`、通知 `notify_lead`、终态唤醒 `wake_task`、定时器 `timer_service`、到期路由 `on_timer`、截止时间到期 `expire_task`、启动重建 `reconcile`、配置 `SchedulerConfig` 画在区外，被各执行区共用；队列、模板目录、在飞表、问题镜像与账本/注册表/ACP/进程管理/审计也画在区外。

```mermaid
flowchart TB
    MCP["MCP 工具面<br/>task.assign / task.cancel"]
    ACP["ACP 客户端<br/>轮次结束、权限超时、会话动作"]
    PM["进程管理<br/>spawn / stop / on_exit"]
    REG["注册表<br/>在册、占用与模板"]
    LED["任务账本<br/>任务、状态事件、收件箱"]
    AUD["审计日志<br/>layer = sched"]

    subgraph Z_SUB["submit 执行区"]
        SUB["submit<br/>校验已建任务并入队"]
    end
    subgraph Z_DIS["dispatch 执行区"]
        DISP["dispatch<br/>取队并执行派发各步"]
        TPL["dispatch_template<br/>拉起新 worker 后派发"]
    end
    subgraph Z_ROUND["on_round_finished 执行区"]
        ORF["on_round_finished<br/>判定轮次结束后的去留"]
        OTIME["on_round_timeout<br/>轮次与宽限期超时"]
    end
    subgraph Z_PERM["on_permission_timeout 执行区"]
        TRACK["track_question<br/>登记问题镜像"]
        OPT["on_permission_timeout<br/>交接为 blocked"]
    end
    subgraph Z_CAN["cancel 执行区"]
        CAN["cancel<br/>撤回并释放"]
    end
    subgraph Z_REL["release_agent 执行区"]
        REL["release_agent<br/>按任务状态释放或改判"]
    end

    QIDX["queue_index<br/>worker 分桶、桶内截止时间优先"]
    JOB["调度任务<br/>submit 排出的 dispatch 调用方"]
    TCAT["模板目录<br/>启动时装载的 AgentTemplate"]
    INF["inflight_table / round_watch<br/>在飞派发与运行轮次"]
    QW["question_index<br/>question_id → 任务镜像"]
    ADM["admit_dispatch<br/>在册 / 空闲 / 能力覆盖 / 一 worker 一任务"]
    COMP["compensate_dispatch<br/>按已走步骤回滚"]
    NOTIFY["notify_lead<br/>经 ACP 投递 lead 通知"]
    WAKE["wake_task<br/>唤醒 task.wait 等待者"]
    TIMER["timer_service<br/>单定时器线程 + heapq + 条件变量"]
    ONT["on_timer<br/>按 kind 路由到期"]
    EXPIRE["expire_task<br/>截止时间到期"]
    RECON["reconcile<br/>从账本 unfinished 重建"]
    CFG["SchedulerConfig<br/>超时、重试、配额"]

    MCP --"Task + RequestMeta"--> SUB
    MCP --"TaskId + reason + RequestMeta"--> CAN
    MCP --"AgentId + RequestMeta（task.complete 之后）"--> REL
    ACP --"RoundOutcome(task_id, stop_reason, round_id)"--> ORF
    ACP --"PermissionAsk（升级时）"--> TRACK
    ACP --"QuestionId（到期）"--> OPT
    ACP --"SessionHandle / PromptTicket"--> DISP
    ACP --"Ack"--> CAN
    ACP --"Ack"--> OPT
    PM --"ProcessInfo(agent_id, state)"--> TPL
    PM --"AgentId + exit_code（on_exit）"--> REL
    PM --"register(descriptor)"--> REG

    CFG --"超时与重试参数"--> SUB
    CFG --"配额与超时"--> DISP
    CFG --"定时参数"--> TIMER
    CFG --"恢复策略"--> RECON

    SUB --"QueueEntry"--> QIDX
    SUB --"TaskSpec.deadline"--> TIMER
    SUB --"DispatchJob(task_id, meta)"--> JOB
    JOB --"dispatch(task_id, meta)"--> DISP
    DISP --"lookup(worker_key)"--> TCAT
    TCAT --"AgentTemplate"--> DISP
    CFG --"模板定义"--> TCAT
    SUB --"AuditRecord(sched.submit)"--> AUD

    QIDX --"QueueEntry（出队）"--> DISP
    DISP --"claim(task_id)"--> QIDX
    DISP --"TaskSpec + AgentDescriptor"--> ADM
    ADM --"通过 / 拒绝原因"--> DISP
    ADM --"get / page(templates)"--> REG
    REG --"AgentDescriptor / AgentPage"--> ADM
    DISP --"occupy(agent_id, task_id, meta)"--> REG
    REG --"true / false"--> DISP
    DISP --"channel(agent_id)"--> PM
    PM --"AgentChannel"--> DISP
    DISP --"ensure_session(agent, channel, meta) / prompt(...)"--> ACP
    ACP --"SessionHandle / PromptTicket"--> DISP
    DISP --"transition(task_id, running, assignee)"--> LED
    LED --"TaskEvent(running)"--> DISP
    DISP --"DispatchRecord(phase)"--> INF
    DISP --"arm(DEADLINE / ROUND_TIMEOUT)"--> TIMER
    DISP --"失败步骤 + 原因"--> COMP
    DISP --"LeadNotice（不可重试）"--> NOTIFY
    DISP --"AgentTemplate + TaskSpec"--> TPL
    DISP --"AuditRecord(sched.dispatch)"--> AUD

    TPL --"spawn(template, reason, meta) / stop(agent_id)"--> PM
    PM --"ProcessInfo(ready)"--> TPL
    TPL --"get(agent_id)"--> REG
    REG --"AgentDescriptor"--> TPL
    TPL --"TaskSpec + AgentDescriptor"--> ADM
    TPL --"channel(agent_id)"--> PM
    PM --"AgentChannel"--> TPL
    TPL --"ensure_session(agent, channel, meta) / prompt(...)"--> ACP
    ACP --"SessionHandle / PromptTicket"--> TPL
    TPL --"occupy(agent_id, task_id, meta)"--> REG
    REG --"true / false"--> TPL
    TPL --"DispatchRecord(phase)"--> INF
    TPL --"失败步骤 + 原因"--> COMP
    TPL --"LeadNotice（拉起或握手失败）"--> NOTIFY
    TPL --"AuditRecord(sched.dispatch)"--> AUD

    COMP --"release(agent_id, meta)"--> REG
    COMP --"queued→queued / blocked→queued"--> LED
    COMP --"put(QueueEntry, next_attempt_at)"--> QIDX
    COMP --"LeadNotice"--> NOTIFY
    COMP --"AuditRecord(sched.requeue)"--> AUD
    COMP --"终态迁移后"--> WAKE

    NOTIFY --"LeadNotice + RequestMeta"--> ACP
    ACP --"LeadDelivery"--> NOTIFY
    WAKE --"wake_task(task_id, TaskView)"--> MCP

    ORF --"task(task_id)"--> LED
    LED --"Task(state)"--> ORF
    ORF --"phase + grace 计数"--> INF
    ORF --"arm(ROUND_GRACE) / disarm(ROUND_TIMEOUT)"--> TIMER
    ORF --"LeadNotice（轮次错误）"--> NOTIFY
    ORF --"AuditRecord(sched.round / sched.fail)"--> AUD
    ORF --"判 failed 后"--> WAKE

    OTIME --"transition(running→failed)"--> LED
    OTIME --"cancel(session, reason, meta)"--> ACP
    OTIME --"nudge prompt（一次）"--> ACP
    OTIME --"phase 清理"--> INF
    OTIME --"disarm / arm"--> TIMER
    OTIME --"LeadNotice"--> NOTIFY
    OTIME --"AuditRecord(sched.timeout)"--> AUD
    OTIME --"终态迁移后"--> WAKE

    TRACK --"QuestionWatch"--> QW
    OPT --"lookup(question_id)"--> QW
    QW --"QuestionWatch"--> OPT
    OPT --"close(question_id)"--> QW
    OPT --"task(task_id)"--> LED
    LED --"Task(state)"--> OPT
    OPT --"transition(running→blocked)"--> LED
    OPT --"cancel(session, reason, meta)"--> ACP
    OPT --"phase=blocked"--> INF
    OPT --"arm(BLOCKED_TTL)"--> TIMER
    OPT --"LeadNotice"--> NOTIFY
    OPT --"AuditRecord(sched.block)"--> AUD

    CAN --"task(task_id)"--> LED
    LED --"Task(state)"--> CAN
    CAN --"remove(task_id)"--> QIDX
    CAN --"cancel(session, reason, meta)"--> ACP
    CAN --"transition(cancelled)"--> LED
    CAN --"release(assignee, meta)"--> REG
    CAN --"clear(record/watch)"--> INF
    CAN --"disarm(所有定时器)"--> TIMER
    CAN --"close(question_id)"--> QW
    CAN --"AuditRecord(sched.cancel)"--> AUD
    CAN --"终态迁移后"--> WAKE

    REL --"get(agent_id)"--> REG
    REG --"AgentDescriptor(current_task)"--> REL
    REL --"task(task_id)"--> LED
    LED --"Task(state)"--> REL
    REL --"transition(failed / queued / cancelled)"--> LED
    REL --"release(agent_id, meta)"--> REG
    REL --"put / remove(QueueEntry)"--> QIDX
    REL --"clear(record/watch)"--> INF
    REL --"disarm(所有定时器)"--> TIMER
    REL --"LeadNotice"--> NOTIFY
    REL --"AuditRecord(sched.release)"--> AUD
    REL --"终态迁移后"--> WAKE

    TIMER --"TimerEntry(kind, task_id, generation)"--> ONT
    ONT --"DEADLINE"--> EXPIRE
    ONT --"ROUND_TIMEOUT / ROUND_GRACE"--> OTIME
    ONT --"BLOCKED_TTL"--> EXPIRE
    ONT --"DISPATCH_BACKOFF"--> DISP
    ONT --"读 generation"--> INF
    INF --"active / stale"--> ONT

    EXPIRE --"task(task_id)"--> LED
    LED --"Task(state)"--> EXPIRE
    EXPIRE --"cancel(session, reason, meta)"--> ACP
    EXPIRE --"transition(failed)"--> LED
    EXPIRE --"release(assignee, meta)"--> REG
    EXPIRE --"remove / put(QueueEntry)"--> QIDX
    EXPIRE --"clear(record/watch)"--> INF
    EXPIRE --"disarm / arm"--> TIMER
    EXPIRE --"LeadNotice"--> NOTIFY
    EXPIRE --"AuditRecord(sched.timeout)"--> AUD
    EXPIRE --"终态迁移后"--> WAKE

    LED --"unfinished()"--> RECON
    RECON --"put(QueueEntry)"--> QIDX
    RECON --"transition(failed / queued / cancelled)"--> LED
    RECON --"arm(DEADLINE)"--> TIMER
    RECON --"LeadNotice"--> NOTIFY
    RECON --"clear / rebuild(record)"--> INF
    RECON --"AuditRecord(sched.fail / sched.requeue)"--> AUD
    RECON --"终态迁移后"--> WAKE
```

函数清单：

| 函数 / 元素 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `submit` | 校验已建任务并放进队列，排一次派发 | `Task`、`RequestMeta` | `TaskReceipt` |
| `dispatch` | 取队、四项校验、派发各步（含 `channel`） | `TaskId`、`RequestMeta` | `DispatchOutcome` |
| `dispatch_template` | 拉起模板（阻塞到 ready）、取通道、建会话、占用与派发 | `TaskSpec`、`AgentTemplate`、`RequestMeta` | `DispatchOutcome` |
| `admit_dispatch` | 四项校验与拒绝原因 | `TaskSpec`、`AgentDescriptor` | 通过 / `DispatchFailure` |
| `compensate_dispatch` | 按已走步骤释放、改状态、重排、通知 | `DispatchRecord`、`DispatchFailure` | 队列项 / 终态 |
| `on_round_finished` | 轮次结束后的去留判定 | `TaskId`、`RoundOutcome` | 无（入队后处理） |
| `on_round_timeout` | 轮次超时与宽限期到点的处理 | `TaskId`、`RoundWatch`、`TimerKind` | 状态迁移 |
| `on_permission_timeout` | 权限超时后把任务置 `blocked` 并通知 | `QuestionId` | 无 |
| `track_question` | 登记问题镜像，供超时查任务 | `PermissionAsk \| ElicitationAsk`、`TaskId`、`AgentId`、`SessionId`、`TraceId` | `QuestionWatch` |
| `cancel` | 撤回任务并清队列、轮次、占用、定时器 | `TaskId`、`reason`、`RequestMeta` | `Ack` |
| `release_agent` | 按账本状态释放占用或改判任务 | `AgentId`、`RequestMeta` | 无 |
| `on_timer` | 按 `TimerKind` 路由到期动作，校验代次 | `TimerEntry` | 无 |
| `expire_task` | 截止时间到期的统一出口 | `TaskId` | 状态迁移 |
| `notify_lead` | 组装 `LeadNotice` 并调 ACP 客户端投递（P0 收件箱，P1 才推送） | `TaskId`、`LeadNotice.kind`、`state`、`summary`、`reason`、`refs`、`RequestMeta` | `LeadDelivery` |
| `wake_task` | 终态迁移后唤醒 `task.wait` 等待者 | `TaskId`、`TaskView` | 无（工具面内部回调） |
| `reconcile` | 启动时按账本未完成任务重建内存 | `tuple[Task, ...]` | 重建结果 |
| `queue_index` | 按 lead 点名目标分桶的队列 | `QueueEntry` | 队首 / 移除结果 |
| `inflight_table` / `round_watch` | 在飞派发阶段与运行轮次 | `TaskId` / `RoundId` | `DispatchRecord` / `RoundWatch` |
| `question_index` | `question_id → QuestionWatch` 镜像 | `QuestionId` | `QuestionWatch \| None` |
| `timer_service` | 单定时器线程 + `heapq` + 条件变量 | 到期时刻、`TimerKind` | `TimerEntry` |
| `SchedulerConfig` | 超时、重试、配额 | 配置文件与默认值 | 只读配置 |
| `模板目录` | 启动时装载的模板快照 | `TemplateName` | `AgentTemplate` |
| `调度任务` | `submit` 排出的异步 `dispatch` 调用方 | `TaskId`、`RequestMeta` | 无 |

调用规则（设计约束）：

- **所有状态变更只走本图节点**：`queue_index`、`inflight_table`、`round_watch`、`question_index` 不得被绕过函数直接改写；`timer_service` 的堆只由 `arm` / `disarm` 改。
- **公共流水线不跳过**：`dispatch` 与 `dispatch_template` 都必须先经 `admit_dispatch` 的四项校验，再 `occupy`；不允许「先占再校验」，也不允许只依赖 `occupy` 的返回值代替四项校验。
- **失败补偿只有一个出口**：任何一个在 `occupy` 之后失败的步骤都必须经 `compensate_dispatch`，由它统一决定「释放到什么程度、任务回 `queued` 还是判 `failed`、要不要通知 lead」。
- **账本状态只在三个动作里写**：派发成功写 `transition(running)`，收尾写 `transition(failed / blocked / cancelled / queued)`，完成由工具面 `attach_result` 写。调度器不直接改 `Task.state`。
- **定时器线程不碰业务状态**：它只维护堆与条件变量，到点用 `call_soon_threadsafe` 把 `TimerEntry` 交回事件循环；`on_timer` 在事件循环线程执行。
- **回调在事件循环线程同步处理**：`on_round_finished`、`on_permission_timeout` 由 ACP 客户端在 hub 事件循环里调用，函数体只做去重、账本/注册表/定时器的短调用，不 `await`、不 `sleep`、不做长等待；如果调用者不是事件循环线程（例如将来有跨线程适配），先把回调闭包用 `call_soon_threadsafe` 排回事件循环，不在原线程写账本。

## 4. 运行时的数据结构

### 4.1 DispatchStatus

`DispatchOutcome.status` 的取值；也是调度器对一次 `dispatch` 的三种回答。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `DISPATCHED` | `str` | 已占用并进入 `running` | `"dispatched"` |
| `QUEUED` | `str` | 仍在队列，稍后自动重试 | `"queued"` |
| `REJECTED` | `str` | 本次不派发，需要 lead 处理 | `"rejected"` |

### 4.2 DispatchOutcome

`dispatch` 的返回，展开 top_design 6.2 用行内写法给出的 `{status, task_id, agent_id?, error?}`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `status` | `DispatchStatus` | 三种回答之一 | 无 |
| `task_id` | `TaskId` | 本次派发的任务 | 无 |
| `agent_id` | `AgentId \| None` | 成功派发或已占用时的 worker | `None` |
| `error` | `ErrorEnvelope \| None` | `rejected` / `queued` 的原因 | `None` |
| `reason` | `str \| None` | 机器可读短原因：`busy`、`offline`、`not_registered`、`capability`、`backoff`、`inflight`、`terminal` | `None` |
| `retry_at` | `Timestamp \| None` | `queued` 且带退避时的下次尝试时间 | `None` |

### 4.3 RoundOutcome

`on_round_finished` 的入参，展开 top_design 6.2 的 `{task_id, stop_reason, error?}`；多出的 `round_id` 用于丢弃迟到的旧轮次回调。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 哪个任务的轮次 | 无 |
| `stop_reason` | `str` | ACP 的停止原因：`end_turn`、`cancelled`、`max_tokens`、`max_turns`、`error` | 无 |
| `error` | `ErrorEnvelope \| None` | 轮次以错误结束时带上 | `None` |
| `round_id` | `RoundId \| None` | 调度器发 prompt 时拿到的轮次号，用于去重 | `None` |
| `session_id` | `SessionId \| None` | 轮次所在会话 | `None` |
| `trace_id` | `TraceId \| None` | 本次轮次的追踪号 | `None` |
| `finished_at` | `Timestamp \| None` | 轮次结束时间 | `None` |

### 4.4 SchedulerConfig

调度器的只读配置，来自 `configs/agents.toml` 的 `[scheduler]` 与默认值；运行期不重载。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `queue_capacity` | `int` | 队列项总数上限 | `1024` |
| `max_dispatch_tries` | `int` | 进入 `running` 前同一任务的自动重派上限 | `5` |
| `max_attempts` | `int` | 账本 `attempts` 的超限值，`blocked` 任务回队列时用 | `3` |
| `backoff_base_s` | `int` | 派发退避基数秒 | `1` |
| `backoff_max_s` | `int` | 派发退避封顶秒 | `30` |
| `session_timeout_s` | `int` | `ensure_session` 的握手超时 | `60` |
| `prompt_timeout_s` | `int` | `prompt` 提交的超时 | `10` |
| `round_timeout_s` | `int` | 单轮次最长执行时间 | `3600` |
| `round_grace_s` | `int` | 轮次结束但未交结果的宽限期 | `300` |
| `round_nudge_limit` | `int` | 宽限期内允许催办的次数 | `1` |
| `blocked_ttl_s` | `int` | `blocked` 任务无人处理的存活期 | `1800` |
| `max_inflight_dispatch` | `int` | 同时在飞的派发上限 | `64` |
| `max_spawn_per_template` | `int` | 同一模板同时在飞的 spawn 数 | `1` |
| `max_question_watches` | `int` | 未关闭问题镜像上限 | `256` |
| `notice_body_max_b` | `int` | 进 lead 通知的 `summary` 上限，与 top_design 9 一致 | `2048` |
| `cause_max_b` | `int` | `transition.cause` 上限 | `512` |
| `brief_max_b` | `int` | 派活 prompt 的上限 | `16384` |
| `shutdown_drain_s` | `int` | 关闭时等在飞派发收尾的秒数 | `5` |

### 4.5 QueueEntry

队列里的一条，代表账本里一个 `queued` 任务在调度器侧的索引；它不复制任务正文。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 任务号，队列主键 | 无 |
| `worker_key` | `str` | lead 点名的在册名或模板名，分桶键 | 无 |
| `deadline` | `Timestamp` | 任务截止时间，桶内排序第一关键字 | 无 |
| `enqueued_at` | `Timestamp` | 进队时间，排障用；同一截止时间按 `task_id` 兜底 | 无 |
| `dispatch_tries` | `int` | 已经自动重派的次数，只在内存 | `0` |
| `next_attempt_at` | `Timestamp \| None` | 退避后的最早再试时间 | `None` |
| `last_error` | `str \| None` | 最近一次派发失败原因，截断到 512 B | `None` |
| `resume_from_blocked` | `bool` | 是否由 `blocked` 回队列（进程退出恢复） | `False` |

### 4.6 DispatchRecord

一次在飞派发的阶段记录，从出队到进入 `running`（或回滚）之间存在。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 本次派发的任务 | 无 |
| `agent_id` | `AgentId \| None` | 目标 worker；模板路径在 `spawn` 后填 | `None` |
| `phase` | `str` | `admitted` / `occupied` / `session_ready` / `prompted` / `running` | 无 |
| `session_id` | `SessionId \| None` | 已建立的会话 | `None` |
| `round_id` | `RoundId \| None` | 已发出的轮次号 | `None` |
| `spawned` | `bool` | 是否由本任务拉起的新 worker | `False` |
| `dispatch_tries` | `int` | 本次出队前的重试次数，回滚时写回 | `0` |
| `trace_id` | `TraceId` | 本次派发的追踪号 | 无 |
| `started_at` | `Timestamp` | 开始派发的时间 | 无 |
| `cancel_requested` | `bool` | 外部撤回或进程退出时置位，步骤间检查 | `False` |

### 4.7 RoundWatch

一个已经进入 `running` 的轮次的观察记录，负责超时、宽限与去重。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 所属任务 | 无 |
| `agent_id` | `AgentId` | 正在跑的 worker | 无 |
| `session_id` | `SessionId` | 轮次所在会话 | 无 |
| `round_id` | `RoundId` | 轮次号，回调去重用 | 无 |
| `phase` | `str` | `prompted` / `running` / `awaiting_result` | `"prompted"` |
| `prompt_at` | `Timestamp` | 发出 prompt 的时间 | 无 |
| `nudges` | `int` | 已催办次数 | `0` |
| `cancel_requested` | `bool` | 调度器已发起撤回时置位，用于区分「谁取消的轮次」 | `False` |
| `last_stop_reason` | `str \| None` | 最近一次轮次结束原因 | `None` |
| `deadline_at` | `Timestamp` | 任务截止时间，超时比较用 | 无 |

### 4.8 QuestionWatch

`question_id` 到任务的镜像，只用于权限超时收尾；`ask.pending` 的真正数据源仍是 ACP 客户端。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 问题号 | 无 |
| `task_id` | `TaskId` | 关联任务 | 无 |
| `agent_id` | `AgentId` | 发起请求的 worker | 无 |
| `session_id` | `SessionId` | 会话，超时取消用 | 无 |
| `ask` | `PermissionAsk \| ElicitationAsk` | 问题快照，组 `awaiting_decision` 通知时取摘要 | 无 |
| `expires_at` | `Timestamp` | 问题到期时间 | 无 |
| `trace_id` | `TraceId` | 升级时的追踪号 | 无 |
| `closed_at` | `Timestamp \| None` | 关闭时间；`None` 表示未关闭 | `None` |
| `outcome` | `str \| None` | `answered` / `timeout` / `cancelled` | `None` |

### 4.9 TimerEntry

定时器堆里的一项。`due_at` 用单调时钟，避免系统时间跳变把超时提前或推后。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `due_at` | `float` | 到期的单调时钟秒 | 无 |
| `seq` | `int` | 同一时刻的决胜序号，按 arm 顺序 | 无 |
| `kind` | `str` | 见下方 `TimerKind` | 无 |
| `task_id` | `TaskId \| None` | 关联任务 | `None` |
| `agent_id` | `AgentId \| None` | 模板路径的派发与定时器关联 | `None` |
| `question_id` | `QuestionId \| None` | `BLOCKED_TTL` 用 | `None` |
| `round_id` | `RoundId \| None` | 轮次超时用 | `None` |
| `generation` | `int` | 代次，重新 arm 后旧项作废 | `0` |
| `active` | `bool` | 是否仍有效；懒删除用 | `True` |

`TimerKind` 取值：

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `DEADLINE` | `str` | 任务截止时间到期 | `"deadline"` |
| `ROUND_TIMEOUT` | `str` | 轮次执行超时 | `"round_timeout"` |
| `ROUND_GRACE` | `str` | 轮次结束未交结果的宽限 | `"round_grace"` |
| `BLOCKED_TTL` | `str` | `blocked` 任务存活期 | `"blocked_ttl"` |
| `DISPATCH_BACKOFF` | `str` | 派发失败后的退避 | `"dispatch_backoff"` |

### 4.10 LeadNotice

沿用 top_design 5.32 的 `LeadNotice`，调度器只负责填字段并交给 ACP 客户端；`LeadDelivery` 也沿用 5.33，调度器只记日志不解释。各字段的取值口径：

- `task_id`：本次通知的任务号；`refs` 至少含 `task:<id>`。
- `kind`：只有四种取值，与通知触发的状态严格对应——`task_done`（`release_agent` 的 `done` 分支）、`task_failed`（轮次失败、截止/轮次超时、进程退出且 `running`、重试耗尽、恢复 `running`）、`task_cancelled`（`blocked` 存活期到期或 `attempts` 用尽、恢复 `blocked` 超界）、`awaiting_decision`（权限超时置 `blocked`）。可重试的派发失败不通知，自动重试。
- `state`：迁移**之后**的状态，`task_done` / `task_failed` / `task_cancelled` 分别是 `done` / `failed` / `cancelled`；`awaiting_decision` 是 `blocked`。
- `summary`：按固定模板拼「任务 #<id> <状态>：<goal 前 512 B>；结果：<TaskResult.summary 前 2 KiB>；来源：worker-<名>」，总长不超过 `notice_body_max_b`（2048）。没有结果时省略「结果」段。worker 原文原样保留并标明「以下为 worker 原文」，不改写。
- `reason`：`transition.cause` 的同一句话（≤ 512 B），`task_done` 时为 `None`。
- `refs`：`task:<id>`、`worker:<name>`，加上 `TaskResult.refs` 的前 8 项；不重复、不超 8 项。
- `at`：通知生成时间，取本次迁移的 `at`。

### 4.11 DispatchFailure

一次派发失败的结构化结果，交给 `compensate_dispatch` 决定回滚深度。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `step` | `str` | `check` / `spawn` / `channel` / `occupy` / `session` / `prompt` / `transition` | 无 |
| `code` | `ErrorCode` | top_design 8 的错误码 | 无 |
| `message` | `str` | 一句话原因 | 无 |
| `retryable` | `bool` | 是否允许自动重排 | 无 |
| `notify` | `bool` | 是否在本次失败后通知 lead（终态才投递） | 无 |
| `cause` | `str` | 写进 `transition.cause` 的短句 | 无 |

### 4.12 标识与令牌

两个只在本模块内部流转的标量，不跨进程、不跨重启。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `RoundId` | `str` | 轮次标识，形如 `r-{task_id}-{attempts}-{单调毫秒}`，由 ACP 客户端在 `PromptTicket` 里返回 | 无 |
| `TimerToken` | `str` | `arm` 定时器返回的凭据，形如 `tm-{generation}-{seq}`；只用于 `disarm` 与迟到的到期判定，不跨重启 | 无 |

`RoundId` 的生成与唯一性由 ACP 客户端负责（见 `docs/design/acp_client.md` 4.15），调度器只按原值比对，迟到回调靠它丢弃。

## 5. 契约

### 5.1 内存形态与生命周期

- **形态**：调度器只有内存状态——`queue_index`（按 `worker_key` 分桶的堆）、`inflight_table`（`task_id → DispatchRecord`）、`round_watch`（`task_id → RoundWatch`）、`question_index`（`question_id → QuestionWatch`）、`timer_service` 的堆，以及只读的 `SchedulerConfig`。没有 SQLite、没有文件、没有缓存。
- **为什么不在账本里**：队列位置、重试次数、轮次号与定时器都是进程内的调度事实；进程一死，它们要么失效（轮次号），要么可从账本重建（`queued` 任务）。账本只存任务的权威状态，调度器只存「怎么把它送到 worker 手里」。
- **生命周期**：hub 启动 → 读配置 → 建空表 → `reconcile` 从账本重建 → 运行期 `submit` / `dispatch` / 回调 / 定时器 → 关闭时停止定时器线程并清空内存。没有单独的 `close()` 接口，关闭由装配层协调。
- **条目的生灭**：`queue_index` 条目在 `submit` 或 `reconcile` 时创建，在出队、取消、判失败时删除；`DispatchRecord` 从出队到进入 `running` 存在，失败回滚或成功后转成 `RoundWatch`；`RoundWatch` 在进入 `running` 时创建，在 `done` / `failed` / `cancelled` / `blocked` 时删除或转交；`QuestionWatch` 在 `track_question` 时创建，在应答、超时、取消、会话关闭时关闭；`TimerEntry` 懒删除，`generation` 不匹配即作废。
- **重启语义**：新进程里所有内存表为空；`reconcile` 读 `unfinished()`，按 5.7 处理 `queued` / `running` / `blocked`。注册表也是空的，`release` 返回 `not_found` 按已释放处理。`dispatch_tries` 与 `next_attempt_at` 不恢复，从 0 / 立即开始；这是已知代价，由截止时间兜底（见 13.1）。

### 5.2 队列、在飞表与定时器表

`queue_index` 的逻辑结构：

| 结构 | 键 | 值 | 一致性规则 |
| --- | --- | --- | --- |
| `entries` | `TaskId` | `QueueEntry` | 每个 `TaskId` 至多一条；与账本 `queued` 一一对应 |
| `by_worker` | `worker_key` | 最小堆 `(deadline, task_id)` | 桶内按截止时间升序；同一截止时间按 `task_id` 升序（FIFO） |
| `deadline_heap` | `(deadline, task_id)` | 无 | 只用于统计与到期扫描；真正的到期由 `timer_service` 驱动 |

`worker_key` 既可能是在册名，也可能是模板名；调度器先 `get` 判断在不在册，未在册才按模板解释，队列本身不区分。同名既是 Agent 又是模板时以在册为准，不做模板新建。

`inflight_table` 与 `round_watch`：

| 结构 | 键 | 值 | 一致性规则 |
| --- | --- | --- | --- |
| `inflight_table` | `TaskId` | `DispatchRecord` | 一个任务至多一条在飞记录；`phase` 为 `OCCUPIED` / `SESSION_READY` / `PROMPTED` / `RUNNING` 时必须已设置 `agent_reserve`；`phase = running` 后转 `RoundWatch` 并删除 |
| `agent_reserve` | `AgentId` | `TaskId` | 同一 Agent 同时只有一个派发在飞；模板路径在 `spawn` 返回后登记 |
| `round_watch` | `TaskId` | `RoundWatch` | 只对账本 `running` 的任务存在；`done` / `failed` / `cancelled` / `blocked` 时删除 |
| `question_index` | `QuestionId` | `QuestionWatch` | 只增不覆盖；同一 `question_id` 重复登记按首次内容处理 |

`timer_service`：

| 结构 | 键 | 值 | 一致性规则 |
| --- | --- | --- | --- |
| `heap` | `(due_at, seq)` | `TimerEntry` | 只有定时器线程弹出；`generation` 变化后旧项跳过 |
| `armed` | `(kind, task_id, round_id)` | `generation` | 同一逻辑定时器重复 arm 时递增代次，旧项作废 |
| `cv` | — | 条件变量 | `arm` / `disarm` / `close` 都要 `notify`，让线程重算等待时长 |

三张表之间的硬约束：

- **队列与账本**：`queue_index.entries` 里的每个任务，账本状态必须是 `queued`；账本 `queued` 且未终态的任务，必须有队列项。两者不一致时以账本为准，`reconcile` 修复。
- **在飞与占用**：`inflight_table` 的记录在 `phase` 进入 `OCCUPIED` 前必须已设置 `agent_reserve`（`ADMITTED` 阶段先登记记录、后写预留）；释放占用或回滚时两者一起清。
- **运行与定时器**：每个 `round_watch` 至少有一个有效定时器（`ROUND_TIMEOUT` 或 `ROUND_GRACE`）；每个 `queued` 条目有一个 `DEADLINE`；每个 `blocked` 任务有一个 `BLOCKED_TTL`。

### 5.3 调度状态机与硬约束

调度器内部用「相位」描述一次派发走到哪，它**不是** `TaskState`，只是补偿与并发的依据；对外状态仍以账本为准。

| 相位 | 持有的资源 | 允许的下一相位 | 触发者 | 对应账本状态 |
| --- | --- | --- | --- | --- |
| `QUEUED` | 队列项、`DEADLINE` 定时器 | `ADMITTED`、`CANCELLED`、`FAILED` | `submit` / `dispatch` / `cancel` / 截止到期 | `queued` |
| `ADMITTED` | 队列项已出队、`agent_reserve`、派发记录 | `OCCUPIED`（在册先占用）、`SESSION_READY`（模板先建会话）、`QUEUED`、`FAILED` | 四项校验通过 / 失败 | `queued` |
| `OCCUPIED` | 注册表占用 | `SESSION_READY`（在册）、`PROMPTED`（模板的会话已建）、`QUEUED`、`FAILED` | `channel` / `ensure_session` 成功或失败 | `queued` |
| `SESSION_READY` | 会话句柄 | `PROMPTED`（在册）、`OCCUPIED`（模板先建会话）、`QUEUED`、`FAILED` | `prompt` 成功 / 失败；模板在 `session_ready` 后补占用相位 | `queued` |
| `PROMPTED` | 已发出轮次 | `RUNNING`、`QUEUED`、`FAILED` | `transition(running)` 成功 / 失败 | `queued` |
| `RUNNING` | `RoundWatch`、`ROUND_TIMEOUT`、`DEADLINE` | `AWAITING_RESULT`、`BLOCKED`、`FAILED`、`CANCELLED` | 轮次结束 / 权限超时 / 超时 / 撤回 | `running` |
| `AWAITING_RESULT` | `RoundWatch`、`ROUND_GRACE` | `RUNNING`、`FAILED`、`CANCELLED` | 催办 / 宽限到期 / 撤回 | `running` |
| `BLOCKED` | 注册表占用、`BLOCKED_TTL` | `QUEUED`、`CANCELLED` | 进程退出（回 `QUEUED`）；存活期到期或撤回（到 `CANCELLED`） | `blocked` |
| 终态 | 无 | — | — | `done` / `failed` / `cancelled` |

两条路径的相位序列：在册 `ADMITTED → OCCUPIED → SESSION_READY → PROMPTED`；模板 `ADMITTED → SESSION_READY → OCCUPIED → PROMPTED`。相位只用于补偿定位与并发判定，取值不要求单调。

硬约束：

- **C1 的落点**：调度器不判断终态；它调用 `transition`，由账本拒绝「终态到任何状态」。调度器看到 `conflict` 就停止补偿并记录，不重试同一迁移。
- **C2 的落点**：`agent_reserve` 防本地并发，注册表 `occupy` 防跨部件竞争，账本 `ux_tasks_active_assignee` 兜最后一道。三者都通过，才算占用成功。
- **不允许半占用**：`occupy` 成功之后的任何失败路径都必须调 `release`；`occupy` 失败则不调 `release`（避免误清别人刚拿到的占用），但必须清掉自己的 `agent_reserve`。`DispatchRecord.phase` 是补偿的唯一依据。
- **不允许卡在 `running`**：进入 `running` 时同时 arm `ROUND_TIMEOUT` 与 `DEADLINE`；轮次结束进入 `AWAITING_RESULT` 时 arm `ROUND_GRACE`。任何 `running` 任务至少有一个有效定时器或一个待处理回调；两者都没有时，`reconcile` 或 `release_agent` 必须把它带出 `running`。
- **一个任务一个在飞**：`inflight_table` 的 `task_id` 唯一；重复 `dispatch` 返回 `queued`（`reason = inflight`），不重复发 prompt。
- **一个 worker 一个任务**：`agent_reserve` 与注册表 `occupy` 同时守住；模板路径在 `spawn` 返回后、`channel` / `ensure_session` 前登记 `agent_reserve`。
- **通道失败按步补偿**：`channel` 返回 `None`（进程未就绪或已退出）按 `DispatchFailure(step=channel)` 回滚——在册路径已占用，先 `release` 再回队列；模板路径尚未占用，`stop(agent_id)` 后回队列。

### 5.4 时间、标识与恢复口径

- **两套时钟**：任务截止时间用墙钟（ISO 8601 UTC 毫秒字符串，来自 `TaskSpec.deadline`）；定时器堆用单调时钟（`time.monotonic()`）。arm 时把「截止时间 − 当前 UTC」换算成单调时长；系统时间跳变不会提前或推后已 arm 的超时。重启后按账本里的 `deadline` 重新换算。
- **排序键**：`(deadline, task_id)`。`deadline` 是固定格式的 UTC 字符串，字典序即时间序；同一截止时间按 `task_id` 升序，等价于按创建顺序 FIFO。不引入优先级字段，lead 的紧急程度用截止时间表达。
- **标识**：`round_id = r-{task_id}-{attempts}-{单调毫秒}`；`TimerEntry.seq` 是调度器内单调递增整数；`LeadNotice` 的 `message_id = sched-{task_id}-{code}-{进程内计数}`。这些标识都不跨重启保证唯一；跨重启的去重由 `question_id`、`round_id` 与账本状态判断。
- **恢复顺序**：账本先打开，注册表为空，调度器再 `reconcile`；`reconcile` 完成前不接受 `submit` / `dispatch`（装配层保证启动顺序）。恢复只读账本、写状态迁移，不重放审计。
- **恢复的重试计数**：`dispatch_tries` 不持久化，重启后归零；`attempts` 从账本读。两者语义不同：`dispatch_tries` 才是派发重试计数（进 `running` 前的失败重排），`attempts` 是账本里「进入 `running` 的次数」，只用于 `blocked` 回队列的上限（见 5.5 与 13.1）。

### 5.5 配额与边界

| 项 | 上限 | 超限行为 |
| --- | --- | --- |
| 队列项 | `queue_capacity`（1024） | `submit` 返回 `TaskReceipt(accepted=false, error=unavailable)`，不入队；账本任务仍 `queued`，由 lead 取消或稍后重试 |
| 同时在飞派发 | `max_inflight_dispatch`（64） | 新的 `dispatch` 返回 `queued`（`reason=inflight`），下个事件循环轮次再试 |
| 同一模板在飞 spawn | `max_spawn_per_template`（1） | 其余模板任务留在桶里，等前一个 `spawn` 返回或失败 |
| 自动重派次数 | `max_dispatch_tries`（5） | 超过后 `failed`（`dispatch_exhausted`），迁移后 `notify_lead(task_failed)` 并 `wake_task` |
| `blocked` 回队列次数 | `max_attempts`（3，读账本 `attempts`） | 超过后 `blocked → cancelled`，`notify_lead(task_cancelled)`、`wake_task` 并释放 |
| 问题镜像 | `max_question_watches`（256） | 超出时拒绝新 `track_question`，记日志；已有问题不受影响 |
| `transition.cause` | 512 B | 截断到 512 B，保留前缀与任务号 |
| 派活 prompt | `brief_max_b`（16 KiB） | 超出时 `submit` 返回 `invalid_argument`，不入队；账本任务仍 `queued`，由工具面/lead 取消 |
| lead 通知正文 | `notice_body_max_b`（2048 B，即 `LeadNotice.summary`） | 截断结果段再到目标段，保留 `task_id`、kind、状态与 `refs` 前 8 项 |
| 退避时长 | `backoff_base_s` 到 `backoff_max_s`（1–30 s） | 指数退避后封顶，不无限增长 |

### 5.6 错误映射

调度器只返回 top_design 8 已定义的错误码，不发明新码；`DispatchOutcome.error` 用 `ErrorEnvelope` 承载。

| 错误码 | 触发点 | 调用方该怎么做 |
| --- | --- | --- |
| `invalid_argument` | `Task` 不在 `queued`、`worker_key` 为空、`deadline` 已过、`brief` 超长、`cause` 超长 | 修参数或重新建任务；不要同参数循环重试 |
| `not_found` | `task_id` 不在账本、`agent_id` 不在册、模板名不存在、`question_id` 无镜像 | 拉 `task.status` / `agent.list` 刷新；启动对齐阶段按已释放处理 |
| `conflict` | 任务已终态、已在飞、账本迁移不合法、问题已答或已超时 | 刷新状态；不要循环重试 |
| `unavailable` | 队列满、账本/注册表写失败、会话不可用、hub 正在关闭 | 退避重试；lead 可改派 |
| `timeout` | `ensure_session` / `prompt` 超过配置超时（`spawn` 自身可能阻塞到进程管理的登记超时并返回 `unavailable`） | 按失败补偿；不要把超时当成功 |
| `denied` | 调度器不产生；权限拒绝由 ACP 客户端处理 | — |
| `internal` | 未预期异常 | 带 `trace_id` 报给 lead，查 hub 日志 |

`dispatch` 的三种 `status` 与错误码的关系：`rejected` 一般带 `conflict` / `not_found` / `invalid_argument`；`queued` 一般带 `unavailable` / `timeout` / `conflict`（`inflight`）；`dispatched` 不带错误。

### 5.7 启动、重启与关闭

**启动**：

1. 装配层先打开账本与注册表，注册表为空、模板目录已装载；
2. 调度器读配置，建空表，启动 `timer_service` 线程；
3. 调 `task_ledger.unfinished()`，得到 `queued` / `running` / `blocked` 三类任务；
4. 对每个任务按 9.3 处理，全部处理完才允许新的 `submit` / `dispatch`。

**重启恢复**：

| 账本状态 | 恢复动作 | 理由 |
| --- | --- | --- |
| `queued`，未过截止 | 建 `QueueEntry`，arm `DEADLINE`，排一次 `dispatch` | 任务从没跑过，重新排队是安全的 |
| `queued`，已过截止 | `transition(queued → failed)` → `notify_lead(task_failed)` → `wake_task` | 截止已过，再派发违反契约 |
| `running` | `transition(running → failed)` → `notify_lead(task_failed)` → `wake_task` | hub 退出会带走子进程，没有轮次还在跑；账本没有 `running → queued` 边，自动重跑可能重复副作用 |
| `blocked`，未过截止且 `attempts < max_attempts` | `transition(blocked → queued)`（清 `assignee`），入队，不通知不唤醒 | 问题镜像与 ACP 挂起表都已随进程消失，旧问题不再成立；重新派发会重新提问 |
| `blocked`，已过截止或 `attempts` 用尽 | `transition(blocked → cancelled)` → `notify_lead(task_cancelled)` → `wake_task` | 无法在截止前补齐信息，按取消收尾 |

恢复时注册表为空，对 `assignee` 调 `release` 会得到 `not_found`，按已释放处理，不写审计。恢复动作写 `sched.fail` / `sched.requeue` / `sched.cancel`，`cause = hub_restarted`。

**关闭**：

- 装配层先停止接收新的 MCP 调用，调 `shutdown` 入队；调度器停止接受 `submit` / `dispatch` / `cancel`（返回 `unavailable`）。
- 停止 `timer_service` 线程（`close` 后 `join`），不再触发到期动作。
- 等在飞派发最多 `shutdown_drain_s`；未完成的派发按 `compensate_dispatch` 回滚到 `queued` 或 `failed`，不把任务留在 `prompted`。
- 不主动把 `running` 改成 `failed`，也不把 `blocked` 改成 `queued`：子进程随 stdio 关闭退出，下一次启动由 `reconcile` 统一处理；关闭写得越少，退出越快。
- 不写关闭审计；下一次启动的恢复记录会说明状态为什么变了。

## 6. 身份与权限

调度器不认证、不鉴权，只信任进程内固定调用方；它靠调用路径与状态判定守住数据约束，不替代 MCP 工具面的权限矩阵。

### 6.1 允许的调用方

| 调用方 | 可调接口 | 身份来源 | 说明 |
| --- | --- | --- | --- |
| MCP 工具面 `task.assign` | `submit` | MCP 连接绑定的 `lead` 角色；`meta.actor` 透传 | 只有 lead 能派活；worker 不能 `task.assign` |
| MCP 工具面 `task.cancel` | `cancel` | 同上 | 只有 lead 能撤回 |
| MCP 工具面 `task.complete` 之后 | `release_agent` | 账本 `assignee` 已 `done` | 释放占用；工具面不直接改注册表 |
| MCP 工具面 / 运维修复 | `dispatch` | 进程内调用；`meta.actor` 记 `scheduler` 或 `lead` | 正常派发由 `submit` 自己触发；显式 `dispatch` 只做修复与重试 |
| ACP 客户端 | `on_round_finished`、`on_permission_timeout`、`track_question` | 回调注册；`question_id` / `round_id` 反查 | 只有 ACP 客户端知道轮次与问题 |
| 进程管理 | `release_agent`（作为 `on_exit` 适配） | 回调注册；`agent_id` 来自退出事件 | 必须在同名重新 `register` 之前调用，否则注册表会因残留占用返回 `conflict` |
| 调度器自身 / 定时器 | 全部内部函数 | 进程内；`meta.actor = scheduler` | 定时器只投递 `TimerEntry`，由事件循环里的 `on_timer` 处理 |

参数里的 `meta.actor` **不可信**，只用于审计；真正的授权来自「哪个对象持有调度器引用」与 MCP 工具面的角色矩阵。调度器不暴露成 MCP 工具、不开 HTTP、不接受 Agent 直接调用；worker 不能通过任何参数把任务派给自己或别人。

### 6.2 线程与调用纪律

- **调度线程只有一个**：所有调度决策、账本/注册表调用、ACP 调用与状态改写都在 hub 事件循环线程上执行；`sched_lock`（`asyncio.Lock`）只保护「纯内存的多步判定」，临界区里不 `await`、不调账本、不调 ACP。
- **定时器线程只有一个**：`timer_service` 用一条独立线程维护 `heapq` 与 `threading.Condition`；它只计算下一个到期时刻，到点用 `loop.call_soon_threadsafe(on_timer, entry)` 把控制权交回事件循环。它不读 `queue_index`、不调账本/注册表、不改任务状态。
- **回调整体在事件循环线程同步执行**：`on_round_finished` / `on_permission_timeout` 由 ACP 客户端在 hub 事件循环里调用，函数体做去重与短调用（账本读/写、定时器 arm），不 `await`、不 `sleep`；如果调用者不是事件循环线程，先把回调闭包用 `loop.call_soon_threadsafe` 排回事件循环。
- **通知投递不阻塞入口**：`notify_lead` 是 `async`，但 `on_permission_timeout` / `release_agent` 是同步入口（回调与进程管理适配都要求同步返回）。这两个入口把 `notify_lead(...)` 包成事件循环上的任务提交，**不 `await`、不阻塞**；`LeadDelivery` 到达后只记应用日志；投递事实由 ACP 的 `acp.lead_notice` 审计留痕，调度审计只标 `notice_submitted=true`。投递失败不回滚已经提交的状态迁移，也不改变入口返回的 `None`。
- **`release_agent` 是同步处理入口**：它只做释放与账本状态判定，调账本/注册表各一次，必须在事件循环线程执行；如果进程管理的 `on_exit` 在别的线程，先 `call_soon_threadsafe` 排回事件循环，不在进程管理的回调线程里直接写账本。
- **同步调用的阻塞边界**：账本 `task` / `transition` / `result` / `unfinished` 与注册表 `get` / `page` / `occupy` / `release` 都是同步调用，单次有界（账本受 `busy_timeout` 5 秒约束，注册表是字典操作）；不得在持有 `sched_lock` 时调用，也不得在定时器线程调用。进程管理 `spawn` 是同步阻塞调用（`Popen` + 登记），必须用 `await asyncio.to_thread(...)` 包起来，不在事件循环上直接阻塞；`channel` 是纯内存只读，同步调用，单次有界。ACP 的 `ensure_session` / `prompt` / `cancel` / `close` 是 `await`，分别受 `session_timeout_s` / `prompt_timeout_s` 约束，调用期间不持有 `sched_lock`。
- **可以同时向多个 worker 派发**：不同 `agent_id` 的 `dispatch` 是事件循环上的独立任务，`ensure_session` / `prompt` 的等待可以重叠；`sched_lock` 只保证「取队 + 预留 Agent + 登记在飞」这一段串行。同一个 worker 由 `agent_reserve` 与注册表 `occupy` 双重串行，不会同时拿到两个任务。
- **不重入**：`dispatch` 内部不再调用 `dispatch`；`compensate_dispatch` 只做回滚，不再发起新的派发。需要重试时由 `compensate_dispatch` 放回队列并 arm `DISPATCH_BACKOFF`，由 `on_timer` 重新触发。
- **锁顺序**：`sched_lock` → `timer_service.cv` 是唯一允许的嵌套顺序；不得反过来，也不得在持有 `timer_service.cv` 时调调度器函数。
- **日志**：只记 `task_id`、`agent_id`、`question_id`、相位、错误码与耗时；不记 `goal`、`acceptance`、prompt 正文。

## 7. 接口规格

约定：`meta` 是 top_design 5.3 的 `RequestMeta`；调度器用 `trace_id` 与 `actor` 写审计，`client_request_id` 不参与调度去重（写操作按任务号与状态幂等）。`submit` / `dispatch` / `cancel` 是 `async`，由事件循环上的调用方 `await`；`on_round_finished`、`on_permission_timeout`、`track_question` 与 `release_agent` 是同步入口，在事件循环线程执行并返回。

### 7.1 submit

```python
async submit(task: Task, meta: RequestMeta) -> TaskReceipt
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task` | `Task` | 账本已建好、状态为 `queued` 的任务 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

- 返回：`TaskReceipt(task_id, state = queued, accepted = true)`；队列满或关闭时 `accepted = false` 并在 `error` 里给 `unavailable`。
- 错误：`invalid_argument`（`task.state` 不是 `queued`、`deadline` 已过、`worker` 为空、`brief` 超长）、`conflict`（同一 `task_id` 已在队列且参数不同）、`unavailable`（队列满、hub 关闭）、`internal`。
- 幂等：**按 `task_id` 幂等**。同一任务重复 `submit` 返回同一 `TaskReceipt`，不产生第二条队列项，也不重复 arm 截止定时器；不同 `Task` 用同一 `task_id` 属于调用方 bug，返回 `conflict`。
- 备注：`task` 由 MCP 工具面先调账本 `create_task` 得到；`submit` 不建任务、不改状态。`worker_key` 直接取 `task.spec.worker`，它可能是在册名，也可能是模板名，入队时不做存在性判断——目标不存在由 `dispatch` 的 `admit_dispatch` 判。`submit` 成功后排一次 `dispatch`（`asyncio.create_task`），不等待结果；返回的 `queued` 只表示「已纳入调度」，不表示「已派发」。
- 备注：`meta.trace_id` 会写进 `sched.submit` 与后续 `dispatch` 的审计，MCP 的 `tools/call` 记录可以用同一个值串起来。

### 7.2 dispatch

```python
async dispatch(task_id: TaskId, meta: RequestMeta) -> DispatchOutcome
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要派发的任务 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

- 返回：`DispatchOutcome`。成功进入 `running` 时 `status = dispatched` 并带 `agent_id`；可重试或需排队时 `status = queued` 并带 `reason` / `retry_at`；终态、参数非法或目标不存在时 `status = rejected` 并带 `error`。
- 错误：`invalid_argument`（`task_id` 非正整数）、`not_found`（账本无此任务、目标既不在册也不是模板）、`conflict`（任务已终态、已在飞、账本迁移被拒）、`unavailable`（队列/账本/注册表/会话不可用、hub 关闭）、`timeout`（`ensure_session`、`prompt` 超时）、`internal`。
- 幂等：**不重复派发**。同一任务已有 `DispatchRecord` 时返回 `queued`（`reason = inflight`），不再 occupy、不再 prompt；同一任务已 `running` 时返回 `rejected`（`conflict`）。重复调用可能消耗一次退避计数，但不会产生第二个轮次。
- 备注：模板目标先查同模板空闲实例，找到就复用，不重复拉起；正常路径由 `submit` 排的调度任务调用，MCP 工具面不阻塞等它；`dispatch` 也是修复入口（队列丢失、重启后手工重试）。它先按 7.2 的规格做四项校验；在册目标走 `occupy → channel → ensure_session → prompt → transition(running)`，模板目标先 `page(AgentQuery(template=name))` 找空闲实例：找到就复用（走 8.2 在册路径），没有才走 8.3 的 `spawn（阻塞到 ready 且已 register）→ channel → ensure_session → occupy → prompt → transition(running)`。任一步失败按 9.1 的补偿表回滚；`transition` 失败时先 `session/cancel` 再 `release`，不允许留下「worker 在跑、账本还是 queued」的半状态。

### 7.3 on_round_finished

```python
def on_round_finished(task_id: TaskId, outcome: RoundOutcome) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 轮次所属任务 | 无 |
| `outcome` | `RoundOutcome` | 停止原因、错误、轮次号与会话 | 无 |

- 返回：`None`；处理在本调用内同步完成。
- 错误：无；未知任务、过期 `round_id`、任务已终态一律忽略并记应用日志，不抛给 ACP 客户端。
- 幂等：**按 `round_id` 幂等**。同一 `round_id` 重复回调只处理第一次；没有 `round_id` 时按 `(task_id, session_id, stop_reason, finished_at)` 去重；对不上当前 `RoundWatch` 的旧回调直接丢弃。
- 备注：轮次结束**不等于任务完成**。`task.complete` 已经让账本 `done` 时，回调只清自己的 `RoundWatch` 与定时器，释放由 `release_agent` 做；仍是 `running` 且 `stop_reason = end_turn` 时保持 `running`，arm `ROUND_GRACE`，宽限内允许一次催办（同一会话再发一条 prompt），再到期由 `on_round_timeout` 取消并判 `failed`。`stop_reason = cancelled` 时先看 `RoundWatch.cancel_requested`：调度器自己撤的就忽略，worker 自己取消的按 `round_cancelled` 判 `failed`；`max_tokens` / `max_turns` 按 `round_limit` 判 `failed`；`error` 按 `round_error` 判 `failed`。除 `end_turn` 外，失败路径都在迁移后经 `notify_lead` 投递 `task_failed` 并调 `wake_task`（见 4.10 与 13.1 的 lead 通知口径）。本回调不带 `meta`：`trace_id` 从 `RoundOutcome.trace_id` 取，缺失时按 `task_id` 生成一个仅用于本次审计的值。

### 7.4 on_permission_timeout

```python
def on_permission_timeout(question_id: QuestionId) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 已超时的待决策编号 | 无 |

- 返回：`None`；任务侧收尾在本调用内同步完成。
- 错误：无；找不到镜像、镜像已关闭、任务已不在 `running` 时忽略并记日志，不抛给 ACP 客户端。
- 幂等：**按 `question_id` 幂等**。`QuestionWatch.closed_at` 非空后重复回调直接丢弃；`ask.answer` 与超时同时到达时以先关闭的一方为准，另一方记 `conflict`（ACP 侧返回）。
- 备注：前置条件是 ACP 客户端在升级时调过 `track_question`（见 4.8 与 7.7）；ACP 客户端在超时时**先**把问题从 `ask.pending` 的挂起表移除、给 worker `reject_once` 并 `session/cancel`，**再**调本接口。调度器不重新裁决权限，只做三件事：防御性 `cancel(session, reason, meta)`（幂等）、把任务从 `running` 置 `blocked`、调 `notify_lead` 投递 `awaiting_decision`（`state=blocked`，`reason` 带 `permission_timeout:<question_id>`）；随后 arm `BLOCKED_TTL`。**顺序固定为「迁移 → 投递」**：通知正文里的 `state` 必须是迁移后的状态，账本对 `hub → lead` 的终态/阻塞通知不再以「任务已终态」拒绝（见任务账本 7.9）。`blocked` 保留 `assignee`（C2 覆盖 `blocked`），所以 worker 在等人期间不能接新任务；到期无人处理由 `expire_task` 按 `blocked_ttl` 转 `cancelled`、`notify_lead(task_cancelled)`、`wake_task` 并释放。`ask.pending` 的残留由 ACP 客户端负责清除，调度器只关闭自己的镜像，不提供删除 `ask.pending` 的接口。本回调不带 `meta`：`trace_id` 从 `QuestionWatch.trace_id` 取，缺失时按 `question_id` 生成一个仅用于本次审计的值。

### 7.5 cancel

```python
async cancel(task_id: TaskId, reason: str, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要撤回的任务 | 无 |
| `reason` | `str` | 撤回原因，≤ 512 B，进 `transition.cause` | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方（lead 侧工具面） | 无 |

- 返回：`Ack(ok = true)`，任务置 `cancelled`。
- 错误：`not_found`（账本无此任务）、`conflict`（任务已终态）、`invalid_argument`（原因超长、`task_id` 非法）、`unavailable`（账本/注册表不可用、hub 关闭）、`internal`。
- 幂等：**不幂等为成功**。重复撤回返回 `conflict`（已终态）；MCP 工具面的 `client_request_id` 去重覆盖重试。
- 备注：按当前状态分支：`queued` 只删队列项、disarm 截止定时器、`transition(queued → cancelled)`；`running` / `awaiting_result` 先 `cancel(session, reason, meta)`（失败也继续），再 `transition(running → cancelled)`，再 `release`，清 `RoundWatch` 与所有定时器；`blocked` 先关闭问题镜像、`transition(blocked → cancelled)`，再 `release`、disarm `BLOCKED_TTL`。释放后的队列唤醒按 7.6 的口径处理。会话取消失败（`unavailable`）不回滚账本取消：任务已经不可能被接收结果，worker 若继续跑，它的 `task.complete` 会被账本以 `conflict` 拒绝。lead 主动撤回不写 lead 通知，只写 `sched.cancel` 审计。

### 7.6 release_agent

```python
def release_agent(agent_id: AgentId, meta: RequestMeta | None = None) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 要释放的 worker | 无 |
| `meta` | `RequestMeta \| None` | 追踪号与发起方；进程管理 `on_exit` 可不传，调度器按 `scheduler` 补 | `None` |

- 返回：`None`；释放与任务处置在调用线程完成；调用方不是事件循环线程时，先用 `call_soon_threadsafe` 排回事件循环再执行。
- 错误：无；不在册、账本不可用、注册表 `release` 返回 `not_found` 都只记日志，不抛给进程管理。
- 幂等：**幂等**。同一 `agent_id` 重复调用，第二次查到 `current_task = None` 且无在飞记录，直接返回；不重复写账本、不重复写审计。
- 备注：它同时服务两个场景，靠账本状态区分，并且**永远先迁移、再提交投递、最后唤醒与释放**：
  - **`task.complete` 之后**：账本 `done`，先按 `current_task` 调 `result(task_id)` 读结果，组 `LeadNotice(task_done)` 调 `notify_lead`，再 `wake_task`，然后 `release`、清 `RoundWatch` / 定时器、写 `sched.release`；
  - **进程退出，账本 `running`**：先 `transition(running → failed, cause = worker_exited)`，再 `notify_lead(task_failed)`、`wake_task`，然后 `release`、清记录；
  - **进程退出，账本 `blocked`**：若未过截止且 `attempts < max_attempts`，`transition(blocked → queued)` 并放回队列，这是非终态，**不投递也不唤醒**；否则 `transition(blocked → cancelled)`，再 `notify_lead(task_cancelled)`、`wake_task`，然后 `release`；
  - **进程退出，账本 `queued`**：只 `release`，队列项保留。
  任务已终态（`failed` / `cancelled`）时只释放，不重新迁移、不重复通知；通知失败只记日志，不改变已经定下的状态。
  释放或取消后，按任务 `TaskSpec.worker` 对应的桶（模板任务回到模板桶，实例任务回到实例桶）找等待项；有则把最早一条的 `next_attempt_at` 提前到当前时间并 arm 0 秒 `DISPATCH_BACKOFF`，由 `on_timer` 统一触发下一次 `dispatch`；不在释放路径里直接调 `dispatch`，避免重入。空闲实例由下一次 `dispatch` 的 `page(template)` 复用。
  进程退出时 `session/cancel` 不保证送达（进程可能已死），调度器不依赖它；它只保证账本状态与占用一起清掉。若账本此刻 `unavailable`，先 `release`（进程已不在，占用必须清），任务处置留到下一次 `reconcile`，并记一条错误日志；这是「宁可丢一次调度信息，不留半占用」的取舍。
  调用顺序要求：进程管理要先调 `release_agent`，再让同名 worker `register`；否则注册表会因 `current_task` 非空返回 `conflict`（注册表 design 7.1）。

### 7.7 track_question

```python
def track_question(ask: PermissionAsk | ElicitationAsk, task_id: TaskId, agent_id: AgentId,
                   session_id: SessionId, trace_id: TraceId) -> QuestionWatch
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ask` | `PermissionAsk \| ElicitationAsk` | 升级中的问题快照，取 `question_id` 与 `expires_at` | 无 |
| `task_id` | `TaskId` | 问题所属任务 | 无 |
| `agent_id` | `AgentId` | 发起请求的 worker | 无 |
| `session_id` | `SessionId` | 会话，超时取消用 | 无 |
| `trace_id` | `TraceId` | 升级时的追踪号 | 无 |

- 返回：`QuestionWatch`（见 4.8），`expires_at` 取 `ask.expires_at`，`closed_at = None`、`outcome = None`。
- 错误：无错误通道；`ask.question_id` 为空或镜像已满时不登记、记日志，并返回一个 `closed_at` 已填、`outcome = rejected` 的镜像，调用方不需要为容量分支写差异化逻辑。
- 幂等：**按 `question_id` 幂等**。同一问题重复登记按首次内容处理，不覆盖 `task_id` / `session_id`，也不刷新 `expires_at`。
- 备注：这是同步内部接口，由 ACP 客户端在升级时调用（见 8.5 第 1 步）；只写 `question_index`，不写账本、不 arm 定时器——超时由 ACP 客户端负责，到期再调 `on_permission_timeout`。问题镜像达到 `max_question_watches`（见 5.5）时拒绝新登记，已有镜像不受影响。它不对 Agent 暴露，也不在 MCP 工具面登记。

## 8. 调用时序

画图与说明的规则：

- 参与者取自 3 的设计结构：接口函数、公共流水线、共享资源与依赖部件；**参与本次调用的元素一个都不能省**。四项校验折叠在 `admit_dispatch` 一个参与者里，但文字步骤必须把 `check_registered`、`check_idle`、`check_capability`、`check_task_free` 拆成独立编号。
- 每张图先写「过程 / 调用方 / 输入 / 输出」，再画图，再给编号步骤；**步骤条数与图中 `autonumber` 的消息条数相等**（`Note` 不占编号）。
- 每一步写清：① 输入来自前面哪一步的产出；② 对输入做了什么；③ 产出什么。第 1 步先把调用方与请求对象定义清楚。
- 图只画成功路径；失败分支、回滚与幂等命中的处理写在 7 的接口规格、9.1 与 9.2，不塞进每张图。

### 8.1 submit

过程：一次入队；调用方：MCP `task.assign` 处理器；输入：已由账本建好的 `Task` 与 `RequestMeta`；输出：`TaskReceipt`，并排一次不等待结果的派发。

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP task_assign
    participant S as submit
    participant Q as queue_index
    participant T as timer_service
    participant J as 调度任务
    participant L as 审计日志

    C->>S: submit(task, meta)
    S->>S: 校验 state=queued、deadline、worker、容量
    S->>Q: upsert(QueueEntry)
    Q-->>S: 已入桶（或冲突）
    S->>T: arm(DEADLINE, task_id, deadline)
    T-->>S: TimerToken
    S->>J: 排 dispatch 任务（task_id, meta）
    J-->>S: 调度任务已受理（不等待结果）
    S->>L: emit(sched.submit)
    S-->>C: TaskReceipt(task_id, queued, accepted=true)
```

1. MCP `task_assign` 处理器把账本 `create_task` 返回的 `Task`（含 `task_id`、`spec`、`state = queued`）与本次请求的 `RequestMeta` 交给 `submit`。
2. `submit` 按 7.1 校验：`task.state == queued`、`spec.deadline` 晚于当前时间、`spec.worker` 非空、队列未满、`brief` 不超 16 KiB；输入是第 1 步的 `Task` 与配置，输出「通过」或 `invalid_argument` / `unavailable`。
3. 校验通过后，`submit` 用 `task.spec.worker` 作 `worker_key`、`task.spec.deadline` 作排序键，构造 `QueueEntry` 并交给 `queue_index` 的 `upsert`。
4. `queue_index` 按 `worker_key` 找桶、把 `(deadline, task_id)` 压入桶内最小堆；已存在同一 `task_id` 时返回既有条目（幂等），否则返回「已入桶」。
5. `submit` 向 `timer_service` arm 一个 `DEADLINE` 定时器，输入 `task_id` 与 `deadline − now` 的单调时长，输出 `TimerToken`。
6. `timer_service` 把 `TimerEntry(DEADLINE, task_id, due_at, generation)` 压入堆，`notify` 条件变量让定时器线程重算等待时长，返回 `TimerToken`。
7. `submit` 用 `asyncio.create_task` 排一个 `dispatch(task_id, meta)` 调度任务；它不等待这个任务完成，只把「已受理」交回。
8. 调度任务已排入事件循环，`submit` 收到「已受理」标记；此时任务可能还没被真正派发，也可能在下一个事件循环轮次就派出去。
9. `submit` 在内存写入成功后向审计日志投递 `AuditRecord(layer=sched, kind=sched.submit)`，参数只含 `task_id`、`worker_key`、`deadline`，不含任务正文。
10. `submit` 把 `TaskReceipt(task_id, state=queued, accepted=true)` 返回给 `task_assign`；队列满或关闭时 `accepted=false` 并在 `error` 里带 `unavailable`。

### 8.2 dispatch（在册 worker）

过程：一次在册目标派发；调用方：`submit` 排的调度任务或显式修复入口；输入：`TaskId` 与 `RequestMeta`；输出：`DispatchOutcome(dispatched, agent_id)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as 调度任务
    participant D as dispatch
    participant Q as queue_index
    participant I as inflight_table / round_watch
    participant A as admit_dispatch
    participant G as 注册表
    participant M as 进程管理
    participant P as ACP 客户端
    participant K as 任务账本
    participant T as timer_service
    participant L as 审计日志

    C->>D: dispatch(task_id, meta)
    D->>Q: claim(task_id)
    Q-->>D: QueueEntry(deadline, worker_key, dispatch_tries)
    D->>I: put(DispatchRecord(phase=admitted))
    I-->>D: DispatchRecord
    D->>G: get(worker_key)
    G-->>D: AgentDescriptor(state, capabilities, current_task)
    D->>A: admit(TaskSpec, AgentDescriptor)
    A->>A: check_registered → 在册
    A->>A: check_idle → idle 且 current_task=None
    A->>A: check_capability → 能力覆盖
    A->>A: check_task_free → 任务未被占用
    A-->>D: 四项通过
    D->>G: occupy(agent_id, task_id, meta)
    G-->>D: true
    D->>I: phase=occupied
    D->>M: channel(agent_id)
    M-->>D: AgentChannel(stdin, stdout, generation, workdir) 或 None
    D->>P: ensure_session(agent, channel, meta)
    P-->>D: SessionHandle(session_id, agent_id, capabilities)
    D->>I: phase=session_ready
    D->>P: prompt(session_id, brief, meta, task_id, timeout_s)
    P-->>D: PromptTicket(round_id)
    D->>I: phase=prompted
    D->>K: transition(task_id, running, cause, at, meta, assignee)
    K-->>D: TaskEvent(running)
    D->>I: phase=running（转 RoundWatch）
    D->>T: arm(DEADLINE) + arm(ROUND_TIMEOUT)
    T-->>D: TimerToken[]
    D->>L: emit(AuditRecord(sched.dispatch))
    D-->>C: DispatchOutcome(dispatched, agent_id)
```

1. 调度任务（由 `submit` 排的 `dispatch` 或显式修复入口）把 `task_id` 与 `RequestMeta` 交给 `dispatch`；`meta` 里带本次派发的 `trace_id`。
2. `dispatch` 向 `queue_index` 调 `claim(task_id)`，输入是任务号；`claim` 是原子操作：找到桶里条目则出队并返回，找不到或已出队则返回空。
3. `queue_index` 返回 `QueueEntry(deadline, worker_key, dispatch_tries)`；返回空时 `dispatch` 先查账本，已 `running` 返回 `rejected(conflict)`，仍 `queued` 则重建条目再继续。
4. `dispatch` 向 `inflight_table` 写入 `DispatchRecord(phase=admitted, dispatch_tries)`，输入是第 3 步的条目与目标；这一步是本地并发的闸门。
5. `inflight_table` 返回已登记的 `DispatchRecord`；同一 `task_id` 已有记录时 `dispatch` 直接返回 `queued(reason=inflight)`，不重复走后续步骤。
6. `dispatch` 向注册表 `get(worker_key)`，输入是 `QueueEntry.worker_key`，输出该名字的 `AgentDescriptor` 或 `None`。
7. 注册表返回 `AgentDescriptor(state, capabilities, current_task)`；返回 `None` 且名字在模板目录里时，先 `page(AgentQuery(template=name))` 找空闲实例——找到就把该描述符代入第 8 步继续（按在册路径占用/建会话），没有才转入 8.3 的 spawn 路径；名字既不在册也不是模板时按 `not_registered` 失败。
8. `dispatch` 把 `TaskSpec` 与第 7 步的 `AgentDescriptor` 交给 `admit_dispatch`，开始四项校验。
9. `check_registered`：输入 `AgentDescriptor`，检查名字在册且状态不是 `offline`；通过时输出「在册且在线」，否则输出 `not_found` / `unavailable`。
10. `check_idle`：输入 `AgentDescriptor.state` 与 `current_task`，检查 `state = idle` 且 `current_task = None`；忙碌或已持有任务时输出 `busy`。
11. `check_capability`：输入 `TaskSpec.capabilities` 与 `AgentDescriptor.capabilities`，逐项做包含判断；缺项时输出 `capability` 与缺失标签。
12. `check_task_free`：输入 `task_id` 与 `agent_reserve`，检查任务没有在飞记录、该 Agent 没有预留；重复派发时输出 `inflight`。
13. `admit_dispatch` 把四项结果合成「通过」交回 `dispatch`；任一失败时带 `DispatchFailure(step=check, retryable, notify, cause)`，由 9.1 的补偿处理。
14. `dispatch` 先写 `agent_reserve[agent_id] = task_id`，再向注册表 `occupy(agent_id, task_id, meta)`，输入是第 7 步的 `agent_id` 与任务号；`agent_reserve` 防本地并发，`occupy` 是跨部件占用的唯一写入口。
15. 注册表返回 `true`（占用成功）或 `false`（不在册/离线/忙/任务被抢）；`false` 时 `dispatch` 先清掉第 14 步写的 `agent_reserve`，再重新 `get` 一次，把当时状态写进 `DispatchFailure`。
16. 占用成功后，`dispatch` 把 `inflight_table` 的记录推进到 `phase=occupied`，输入是 `task_id` 与占用结果，输出更新后的记录。
17. `dispatch` 向进程管理 `channel(agent_id)`，输入第 7 步的 `agent_id`，输出该代次的 `AgentChannel`（原始 `stdin` / `stdout`、`generation`、`workdir`）或 `None`。
18. 进程管理返回 `AgentChannel`；返回 `None` 说明进程未就绪或已退出，`dispatch` 按 `DispatchFailure(step=channel)` 回滚：`release` 占用、清在飞记录、队列项放回。
19. `dispatch` 向 ACP 客户端 `ensure_session(agent, channel, meta)`，输入第 7 步的描述符与第 18 步的通道；握手超时取 `session_timeout_s`。
20. ACP 客户端返回 `SessionHandle(session_id, agent_id, capabilities)`；失败时按 `DispatchFailure(step=session)` 回滚，释放占用并回队列。
21. `dispatch` 把记录推进到 `phase=session_ready`，输入是第 20 步的会话句柄，输出带 `session_id` 的记录。
22. `dispatch` 向 ACP 客户端 `prompt(session_id, brief, meta, task_id, timeout_s)`，`brief` 由 `task_id`、`goal`、`acceptance`、`deadline` 拼成；提交超时取 `prompt_timeout_s`。
23. ACP 客户端返回 `PromptTicket(round_id)`，表示轮次已开；失败时按 `DispatchFailure(step=prompt)` 回滚，先 `cancel` 再释放并回队列。
24. `dispatch` 把记录推进到 `phase=prompted`，输入是第 23 步的 `round_id`，输出带轮次号的记录。
25. `dispatch` 调账本 `transition(task_id, running, cause, at, meta, assignee=agent_id)`，输入是任务号、目标状态、原因与占用者。
26. 账本按 5.7 的迁移表与 C2 校验后返回 `TaskEvent(running)`；返回 `conflict` 时执行 9.1 的 `transition` 失败补偿，不允许停在 `prompted`。
27. `dispatch` 把 `inflight_table` 记录转成 `RoundWatch(phase=running, round_id, prompt_at, deadline_at)`，输入是第 26 步的 `TaskEvent` 与第 23 步的轮次号。
28. `dispatch` 向 `timer_service` arm 两个定时器：`DEADLINE` 用 `task.spec.deadline`，`ROUND_TIMEOUT` 用 `prompt_at + round_timeout_s`；输入任务号与到期时长。
29. `timer_service` 返回两个 `TimerToken`；旧代次的同名定时器在这两步里被作废，不会在之后误触发。
30. `dispatch` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.dispatch)`，参数含 `task_id`、`agent_id`、`round_id`、`attempts`、`spawned=false`，不含任务正文。
31. `dispatch` 把 `DispatchOutcome(status=dispatched, task_id, agent_id)` 返回给调度任务；调用方从这里开始只等回调与定时器，不再持有派发中的记录。

### 8.3 dispatch（模板新建，仅无空闲实例）

过程：一次模板目标派发，且 8.2 的 `page` 未找到同模板空闲实例；调用方：`submit` 排的调度任务或显式修复入口；输入：`TaskId`、`RequestMeta` 与 lead 点名的模板名；输出：`DispatchOutcome(dispatched, 新 agent_id)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as 调度任务
    participant D as dispatch
    participant Q as queue_index
    participant G as 注册表
    participant CAT as 模板目录
    participant M as 进程管理
    participant I as inflight_table / round_watch
    participant A as admit_dispatch
    participant P as ACP 客户端
    participant K as 任务账本
    participant T as timer_service
    participant L as 审计日志

    C->>D: dispatch(task_id, meta)
    D->>Q: claim(task_id)
    Q-->>D: QueueEntry(worker_key=模板名)
    D->>G: get(模板名)
    G-->>D: None（模板名不在册）
    D->>CAT: lookup(模板名)
    CAT-->>D: AgentTemplate
    D->>M: await spawn(template, reason, meta)（asyncio.to_thread）
    M-->>D: ProcessInfo(agent_id, ready)
    Note over M,G: spawn 内部已完成 Popen 与 register，返回即 ready
    D->>G: get(agent_id)
    G-->>D: AgentDescriptor(idle, capabilities)
    D->>I: put(DispatchRecord(phase=admitted, spawned=true)) + agent_reserve
    I-->>D: DispatchRecord
    D->>A: admit(TaskSpec, AgentDescriptor)
    A->>A: check_registered → 在册
    A->>A: check_idle → idle
    A->>A: check_capability → 能力覆盖
    A->>A: check_task_free → 任务未被占用
    A-->>D: 四项通过
    D->>M: channel(agent_id)
    M-->>D: AgentChannel
    D->>P: ensure_session(agent, channel, meta)
    P-->>D: SessionHandle(session_id, agent_id, capabilities)
    D->>I: phase=session_ready
    D->>G: occupy(agent_id, task_id, meta)
    G-->>D: true
    D->>I: phase=occupied
    D->>P: prompt(session_id, brief, meta, task_id, timeout_s)
    P-->>D: PromptTicket(round_id)
    D->>K: transition(task_id, running, cause, at, meta, assignee)
    K-->>D: TaskEvent(running)
    D->>I: phase=running（转 RoundWatch）
    D->>T: arm(DEADLINE) + arm(ROUND_TIMEOUT)
    T-->>D: TimerToken[]
    D->>L: emit(AuditRecord(sched.dispatch, spawned=true))
    D-->>C: DispatchOutcome(dispatched, agent_id)
```

1. 调度任务把 `task_id` 与 `RequestMeta` 交给 `dispatch`；`dispatch` 已按 8.2 的说明用 `page(AgentQuery(template=name))` 确认没有空闲实例，第 2–3 步同 8.2，从 `queue_index` claim 出 `QueueEntry(worker_key=模板名)`。
2. `dispatch` 向 `queue_index` 调 `claim(task_id)`，出队并返回条目；条目里的 `worker_key` 是 lead 点名的模板名，不是已在册的 Agent 名。
3. `queue_index` 返回 `QueueEntry`；`dispatch` 从这里开始走模板分支，不再假设目标已在册。
4. `dispatch` 先向注册表 `get(模板名)`，确认这个名字当前不是在册 Agent；输入是模板名，输出 `AgentDescriptor` 或 `None`。
5. 注册表返回 `None`，说明它是模板而不是在册名；若返回了描述符，则回到 8.2 的在册路径。
6. `dispatch` 向模板目录 `lookup(模板名)`，输入是 `worker_key`，输出 `AgentTemplate`；目录为空或没有该名字时按 `not_found` 失败，不再 spawn。
7. 模板目录返回 `AgentTemplate(name, command, args, workdir, env_keys)`；这是随后 `spawn` 的输入。
8. `dispatch` 用 `await asyncio.to_thread(pm.spawn, template, reason, meta)` 调进程管理，`reason` 含 `task_id` 与「模板新建」；`spawn` 自身同步阻塞，所以放到线程里，避免堵住事件循环。
9. 进程管理返回 `ProcessInfo(agent_id, state=ready)`：`Popen` 已完成、`register` 已成功；没有 `starting` 返回、没有 30 秒等注册轮询。
10. `dispatch` 向注册表 `get(agent_id)`，输入第 9 步的 `agent_id`，取 `spawn` 已登记的描述符。
11. 注册表返回 `AgentDescriptor(state=idle, capabilities)`；`spawn` 已保证在册，返回 `None` 说明登记被并发清理，按 `not_found` 失败并 `stop(agent_id)`。
12. `dispatch` 向 `inflight_table` 写入 `DispatchRecord(phase=admitted, spawned=true)`，同时写 `agent_reserve[agent_id] = task_id`；输入新 `agent_id` 与任务号，这是模板路径的本地并发闸门。
13. `inflight_table` 返回已登记的 `DispatchRecord`；同一 `task_id` 已有记录时返回 `queued(inflight)`，不再重复 spawn。
14. `dispatch` 把 `TaskSpec` 与第 11 步的 `AgentDescriptor` 交给 `admit_dispatch`；模板路径同样要过四项校验，不因为「新拉起的」就跳过。
15. `check_registered`：输入描述符，检查在册且非 `offline`；通过时输出「在册」，否则按 `not_registered` 失败并停进程。
16. `check_idle`：输入 `state` 与 `current_task`，检查 `idle` 且无持有；`spawn` 登记时一律写 `idle`，正常通过。
17. `check_capability`：输入 `TaskSpec.capabilities` 与描述符能力，检查覆盖；模板声明缺能力时输出 `capability`，不把任务派给不匹配的 worker。
18. `check_task_free`：输入任务号与 `agent_reserve`，检查任务与该 Agent 都没有别的在飞；通过后进入取通道。
19. `admit_dispatch` 返回「四项通过」；任一失败时 `dispatch` 走 9.1 的模板补偿：`stop(agent_id)` 后回队列，不留下半成品。
20. `dispatch` 向进程管理 `channel(agent_id)`，输入第 9 步的 `agent_id`，输出 `AgentChannel`（原始 `stdin` / `stdout`、`generation`、`workdir`）。
21. 进程管理返回 `AgentChannel`；返回 `None` 说明进程刚退出，按 `DispatchFailure(step=channel)` 回滚：`stop(agent_id)`、清 `agent_reserve`、队列项放回。
22. `dispatch` 向 ACP 客户端 `ensure_session(agent, channel, meta)`，输入第 11 步的描述符与第 21 步的通道；模板路径的会话是新建的，握手超时取 `session_timeout_s`。
23. ACP 客户端返回 `SessionHandle(session_id, agent_id, capabilities)`；失败时停进程、清预留、回队列，不在注册表里留下无人使用的 `idle` worker。
24. `dispatch` 把记录推进到 `phase=session_ready`，输入第 23 步的会话句柄，输出带 `session_id` 的记录。
25. `dispatch` 向注册表 `occupy(agent_id, task_id, meta)`；模板路径的顺序是先建会话再占用，避免占了一个还没握手的进程。
26. 注册表返回 `true`；返回 `false` 时（极少见，说明有人在 `ensure_session` 期间抢了它）先清 `agent_reserve`；若该 Agent 仍空闲或仍归本任务，再 `close(session)`、`stop(agent_id)` 后回队列，若已被别的任务占用则只清预留与队列，不动别人的会话。
27. `dispatch` 把记录推进到 `phase=occupied`，输入第 26 步的占用结果，输出带 `agent_id` 的记录。
28. `dispatch` 向 ACP 客户端 `prompt(session_id, brief, meta, task_id, timeout_s)`，输入会话与派活文本；`brief` 与在册路径同构。
29. ACP 客户端返回 `PromptTicket(round_id)`；失败时按 9.1 的模板补偿：先 `cancel(session, reason, meta)`，再 `release(agent_id, meta)`，再 `stop(agent_id)`，最后回队列。
30. `dispatch` 调账本 `transition(task_id, running, cause, at, meta, assignee=agent_id)`，输入任务号、目标状态、原因与新 `agent_id`。
31. 账本返回 `TaskEvent(running)`；`conflict` 时执行 `transition` 失败补偿：先 `cancel(session, reason, meta)`，再 `release`，再 `stop(agent_id)`，最后回队列，不允许卡在 `prompted`。
32. `dispatch` 把 `DispatchRecord` 转成 `RoundWatch(phase=running, round_id, prompt_at, deadline_at)`，输入第 31 步的事件与第 29 步的轮次号。
33. `dispatch` 向 `timer_service` arm `DEADLINE` 与 `ROUND_TIMEOUT`，输入任务截止时间与 `prompt_at + round_timeout_s`。
34. `timer_service` 返回两个 `TimerToken`；模板路径与在册路径从这一步起完全同构，后续只看回调与定时器。
35. `dispatch` 向审计日志投递 `AuditRecord(sched.dispatch)`，参数含 `task_id`、新 `agent_id`、`round_id`、`spawned=true`。
36. `dispatch` 把 `DispatchOutcome(dispatched, task_id, agent_id)` 返回给调度任务；新 worker 从此刻起与在册 worker 一样被调度器管理。

### 8.4 on_round_finished

过程：一次轮次结束回调；调用方：ACP 客户端；输入：`TaskId` 与 `RoundOutcome(stop_reason=end_turn, round_id)`；输出：`None`，任务保持 `running` 并 arm 宽限期。

```mermaid
sequenceDiagram
    autonumber
    participant C as ACP 客户端
    participant R as on_round_finished
    participant I as inflight_table / round_watch
    participant K as 任务账本
    participant T as timer_service
    participant L as 审计日志

    C->>R: on_round_finished(task_id, RoundOutcome)
    R->>I: lookup(task_id)
    I-->>R: RoundWatch(phase=running, nudges=0)
    R->>K: task(task_id)
    K-->>R: Task(running, assignee)
    R->>R: 判定 stop_reason=end_turn 且未收到 task.complete
    R->>I: phase=awaiting_result
    R->>T: disarm(ROUND_TIMEOUT) + arm(ROUND_GRACE)
    T-->>R: TimerToken
    R->>L: emit(AuditRecord(sched.round))
    R-->>C: None
```

1. ACP 客户端在轮次结束时把 `task_id` 与 `RoundOutcome(stop_reason=end_turn, round_id, session_id, trace_id)` 交给 `on_round_finished`；这是回调线程的入口。
2. `on_round_finished` 用 `task_id` 向 `inflight_table / round_watch` 查当前轮次记录，输入任务号，输出 `RoundWatch` 或空；再用 `outcome.round_id` 与记录里的 `round_id` 比对，不一致说明是迟到的旧回调。
3. `inflight_table` 返回 `RoundWatch(phase=running, nudges=0)`；为空说明是迟到的旧回调或任务已收尾，直接丢弃。
4. `on_round_finished` 调账本 `task(task_id)`，输入任务号，确认任务此刻仍是 `running` 而不是已经被 `task.complete` 置 `done`。
5. 账本返回 `Task(running, assignee)`；如果返回 `done`，回调只做释放与清理，不再 arm 宽限。
6. `on_round_finished` 判定 `stop_reason = end_turn` 且本回调之前没有 `task.complete`；这一步只做判定，不写账本。
7. `on_round_finished` 把 `RoundWatch` 推进到 `phase=awaiting_result`，输入第 6 步的判定，输出带「等结果」阶段的记录；任务账本状态仍是 `running`。
8. `on_round_finished` 向 `timer_service` `disarm(ROUND_TIMEOUT)` 并 arm `ROUND_GRACE`，输入任务号与 `round_grace_s`；宽限内允许一次催办。
9. `timer_service` 返回新的 `TimerToken`；旧的轮次超时作废，宽限定时器开始计时。
10. `on_round_finished` 向审计日志投递 `AuditRecord(sched.round)`，参数含 `task_id`、`round_id`、`stop_reason=end_turn`、`nudges=0`，不写轮次正文。
11. `on_round_finished` 返回 `None` 给 ACP 客户端；真正的催办或失败由 `on_round_timeout` 在宽限到期后处理。

### 8.5 on_permission_timeout

过程：一次权限升级超时交接；调用方：ACP 客户端；输入：`QuestionId`；输出：`None`，任务置 `blocked` 并经 ACP 投递 `awaiting_decision`。

```mermaid
sequenceDiagram
    autonumber
    participant A as ACP 客户端
    participant R as on_permission_timeout
    participant W as question_index
    participant K as 任务账本
    participant T as timer_service
    participant N as notify_lead
    participant C as ACP 客户端
    participant I as inflight_table / round_watch
    participant L as 审计日志

    Note over A,W: 前置：升级权限请求时已登记镜像，下面只是超时交接
    A->>W: track_question(ask, task_id, agent_id, session_id, trace_id)
    W-->>A: QuestionWatch
    A->>R: on_permission_timeout(question_id)
    R->>W: lookup(question_id)
    W-->>R: QuestionWatch(task_id, agent_id, expires_at)
    R->>R: 校验未答、已到期、任务 running
    R->>K: task(task_id)
    K-->>R: Task(running, assignee)
    R->>A: cancel(session_id, reason, meta)
    A-->>R: Ack
    R->>K: transition(running→blocked, cause)
    K-->>R: TaskEvent(blocked)
    Note over R,N: 以下为异步投递：notify_lead 提交为事件循环任务，不阻塞本回调
    R->>N: notify_lead(LeadNotice(awaiting_decision), meta)
    N->>C: ACP notify_lead(LeadNotice, meta)
    C-->>N: LeadDelivery(delivered / inboxed)
    R->>I: clear(round_watch)；关闭 QuestionWatch
    R->>T: disarm(ROUND_*) + arm(BLOCKED_TTL)
    T-->>R: TimerToken
    R->>W: close(question_id, outcome=timeout)
    W-->>R: ok
    R->>L: emit(AuditRecord(sched.block))
    R-->>A: None
```

1. ACP 客户端在升级权限请求时，先调 `track_question(ask, task_id, agent_id, session_id, trace_id)`，输入问题详情与所属任务，输出一个 `QuestionWatch` 镜像；这一步发生在超时之前。
2. `question_index` 保存 `question_id → QuestionWatch`，返回镜像；同一 `question_id` 重复登记按首次内容处理，不覆盖任务号。
3. 超时到点，ACP 客户端先把问题从 `ask.pending` 挂起表移除、给 worker `reject_once` 并 `session/cancel`，再调 `on_permission_timeout(question_id)`；输入只有问题号。
4. `on_permission_timeout` 用 `question_id` 向 `question_index` 查镜像，输入问题号，输出 `QuestionWatch` 或空。
5. `question_index` 返回 `QuestionWatch(task_id, agent_id, session_id, expires_at, trace_id)`；为空说明问题已答或从未登记，直接丢弃。
6. `on_permission_timeout` 校验：`closed_at` 为空、`expires_at` 已到、镜像里的任务号存在；不满足时按幂等忽略，不重复置 `blocked`。
7. `on_permission_timeout` 调账本 `task(task_id)`，输入第 5 步的 `task_id`，确认任务仍在 `running` 且持有者就是镜像里的 `agent_id`。
8. 账本返回 `Task(running, assignee)`；如果已是 `done` / `cancelled` / `failed`，说明超时与完成竞态，按「完成优先」忽略本次交接。
9. `on_permission_timeout` 向 ACP 客户端发一次防御性 `cancel(session_id, reason, meta)`，输入第 5 步的会话号与 `permission_timeout:<question_id>` 原因；ACP 已经发过取消时，这一步是幂等的。
10. ACP 客户端返回 `Ack`；取消失败（会话已断）不阻止后续账本置 `blocked`，因为任务侧的核心事实是「缺人的决定」。
11. `on_permission_timeout` 调账本 `transition(task_id, blocked, cause=permission_timeout:<question_id>, at, meta)`，输入任务号、目标状态与原因；`assignee` 沿用当前值。
12. 账本返回 `TaskEvent(running → blocked)`；`conflict`（例如任务已被 lead 取消）时停止后续清理，只关闭镜像。
13. `on_permission_timeout` 把 `notify_lead(LeadNotice(task_id, kind=awaiting_decision, state=blocked, summary, reason, refs), meta)` 提交为事件循环任务，输入是第 12 步迁移后的状态与原因；这是异步投递，本回调不等待，任务已经是 `blocked`，通知正文里的状态就是迁移后的状态。
14. `notify_lead` 调 ACP 客户端 `notify_lead(LeadNotice, meta)`，由它按 lead 忙闲决定推送还是收件箱。
15. ACP 客户端返回 `LeadDelivery`：`delivered` 表示已开通知轮次，`inboxed` 表示已写 lead 收件箱；投递失败（抛 `unavailable`）只记日志，不改变已定的 `blocked`。
16. `on_permission_timeout` 删除 `round_watch` 记录（清 `inflight_table` 的派发记录），并在第 5 步的镜像上记「待关闭」；任务仍占用 worker（C2 覆盖 `blocked`），但不再有轮次观察。
17. `on_permission_timeout` 向 `timer_service` `disarm(ROUND_TIMEOUT / ROUND_GRACE)` 并 arm `BLOCKED_TTL`，输入任务号与 `blocked_ttl_s`。
18. `timer_service` 返回 `TimerToken`；轮次超时不再生效，存活期定时器负责「无人处理就取消」。
19. `on_permission_timeout` 向 `question_index` `close(question_id, outcome=timeout)`，输入问题号与结果，输出关闭后的镜像。
20. `question_index` 返回 `ok`；镜像 `closed_at` 被填上，之后同一 `question_id` 的迟到回调与迟到 `ask.answer` 都不会再改任务状态。
21. `on_permission_timeout` 向审计日志投递 `AuditRecord(sched.block)`，参数含 `task_id`、`question_id`、`agent_id`、`cause=permission_timeout`、`blocked_ttl_s`。
22. `on_permission_timeout` 返回 `None` 给 ACP 客户端；`ask.pending` 的残留已由 ACP 客户端在第 3 步之前清除，调度器只关闭自己的镜像。

### 8.6 cancel

过程：一次撤回；调用方：MCP `task.cancel` 处理器；输入：`TaskId`、`reason`、`RequestMeta`；输出：`Ack`，任务置 `cancelled` 并释放占用。

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP task_cancel
    participant X as cancel
    participant K as 任务账本
    participant Q as queue_index
    participant A as ACP 客户端
    participant G as 注册表
    participant I as inflight_table / round_watch
    participant T as timer_service
    participant L as 审计日志

    C->>X: cancel(task_id, reason, meta)
    X->>K: task(task_id)
    K-->>X: Task(running, assignee)
    X->>Q: remove(task_id)
    Q-->>X: ok（队列无此项）
    X->>A: cancel(session_id, reason, meta)
    A-->>X: Ack
    X->>K: transition(cancelled, cause, at, meta)
    K-->>X: TaskEvent(cancelled)
    X->>G: release(assignee, meta)
    G-->>X: Ack
    X->>I: clear(DispatchRecord / RoundWatch)
    I-->>X: ok
    X->>T: disarm(所有定时器)
    T-->>X: ok
    X->>L: emit(AuditRecord(sched.cancel))
    X-->>C: Ack(ok=true)
```

1. MCP `task_cancel` 处理器把 `task_id`、`reason` 与 `RequestMeta` 交给 `cancel`；`reason` 已由工具面校验到 512 B 以内。
2. `cancel` 调账本 `task(task_id)`，输入任务号，取当前状态与占用者；不存在时返回 `not_found`。
3. 账本返回 `Task(running, assignee)`；已是终态时 `cancel` 返回 `conflict`，不重复迁移。
4. `cancel` 向 `queue_index` `remove(task_id)`，输入任务号；对 `running` / `blocked` 任务这里通常没有条目，返回「无此项」。
5. `queue_index` 返回 `ok`；如果任务其实还在 `queued`，这一步会删掉队列项，后续步骤跳过 ACP 与注册表。
6. `cancel` 向 ACP 客户端 `cancel(session_id, reason, meta)`，输入第 3 步记录里的会话号、撤回原因与 `meta`；`queued` 任务没有会话，`blocked` 任务没有在飞轮次，这两种情况都跳过。
7. ACP 客户端返回 `Ack`；取消失败（会话已断）只记日志，不阻止账本置 `cancelled`，因为任务结果已经不可能被接收。
8. `cancel` 调账本 `transition(task_id, cancelled, cause=reason, at, meta)`，输入任务号、目标状态与原因。
9. 账本返回 `TaskEvent(running → cancelled)`；`conflict`（例如并发完成）时以账本结果为准，不再改判任务状态，但仍继续清占用。
10. `cancel` 调注册表 `release(assignee, meta)`，输入第 3 步的占用者；`queued` 任务没有 `assignee`，跳过。
11. 注册表返回 `Ack`；`not_found` 按已释放处理，`offline` 只清占用、保持离线。
12. `cancel` 清 `inflight_table` 里的 `DispatchRecord` / `RoundWatch`，输入任务号，输出清理结果；同时关闭该任务的问题镜像。
13. `inflight_table` 返回 `ok`；同一任务之后不会再有派发或轮次收尾能改状态。
14. `cancel` 向 `timer_service` disarm 该任务的所有定时器（`DEADLINE` / `ROUND_TIMEOUT` / `ROUND_GRACE` / `BLOCKED_TTL` / `DISPATCH_BACKOFF`）。
15. `timer_service` 返回 `ok`；旧 `TimerEntry` 依靠代次失效，不会在取消后再触发一次 `expire_task`。
16. `cancel` 向审计日志投递 `AuditRecord(sched.cancel)`，参数含 `task_id`、`from_state`、`assignee`、`reason`，不含任务正文。
17. `cancel` 把 `Ack(ok=true)` 返回给 `task_cancel`；lead 主动撤回不写 lead 通知，任务以 `cancelled` 留在账本供复盘。

### 8.7 release_agent（done 分支）

过程：一次 `done` 任务的占用释放、结果通知与等待者唤醒；调用方：MCP 工具面在 `task.complete` 之后；输入：`AgentId` 与可选 `RequestMeta`；输出：`None`。

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP task_complete 之后
    participant R as release_agent
    participant G as 注册表
    participant K as 任务账本
    participant N as notify_lead
    participant A as ACP 客户端
    participant I as inflight_table / round_watch
    participant T as timer_service
    participant Q as queue_index
    participant WD as wake_task（MCP 工具面）
    participant L as 审计日志

    C->>R: release_agent(agent_id, meta)
    R->>G: get(agent_id)
    G-->>R: AgentDescriptor(current_task)
    R->>K: task(task_id)
    K-->>R: Task(done, assignee)
    R->>K: result(task_id)
    K-->>R: TaskResult
    Note over R,N: 以下两跳在独立任务里执行：release 只提交投递任务，不等待 LeadDelivery
    R->>N: notify_lead(LeadNotice(task_done), meta)
    N->>A: ACP notify_lead(LeadNotice, meta)
    A-->>N: LeadDelivery(delivered / inboxed)
    R->>I: clear(DispatchRecord / RoundWatch)
    I-->>R: ok
    R->>T: disarm(所有定时器)
    T-->>R: ok
    R->>Q: remove(task_id)
    Q-->>R: ok
    R->>WD: wake_task(task_id, TaskView)
    WD-->>R: 已唤醒 n 个等待者
    R->>G: release(agent_id, meta)
    G-->>R: Ack
    R->>L: emit(AuditRecord(sched.release))
    R-->>C: None
```

1. MCP 工具面在 `attach_result` 成功、任务已 `done` 之后，把 `agent_id` 与 `meta`（带 `tools/call` 的追踪号）交给 `release_agent`。
2. `release_agent` 调注册表 `get(agent_id)`，输入 worker 名，取当前描述符；不在册时返回 `None`，后续按无占用处理。
3. 注册表返回 `AgentDescriptor(current_task)`；`current_task` 是离线时保留的任务号，`release_agent` 用它找任务，不靠内存里的在飞表猜。
4. `release_agent` 调账本 `task(task_id)`，输入第 3 步的任务号；没有 `current_task` 时跳过账本，只做释放。
5. 账本返回 `Task(done, assignee)`；`failed` / `cancelled` 走同一入口但走各自分支（见 7.6），`blocked` 走 9.2 的回队列或取消分支。
6. `done` 分支：`release_agent` 调账本新增的只读 `result(task_id)`，输入任务号，取 worker 交的结果摘要与证据。
7. 账本返回 `TaskResult`（`summary`、`refs`、`usage`）；结果缺失属于账本不一致，按 7.6 记错误日志，通知里省略结果段。
8. `release_agent` 组 `LeadNotice(task_id, kind=task_done, state=done, summary, reason=None, refs, at)`，把 `notify_lead` 提交为事件循环任务；summary 按 4.10 的口径拼，worker 原文标明来源。
9. 独立任务里，`notify_lead` 调 ACP 客户端 `notify_lead(LeadNotice, meta)`，由它判 lead 忙闲并选择推送或收件箱。
10. ACP 客户端返回 `LeadDelivery`：`delivered` 表示已开通知轮次，`inboxed` 表示已写 lead 收件箱；调度器不等待这个返回，投递结果只进 ACP 日志与审计，失败不改变已经定下的 `done`。
11. 提交投递任务后，`release_agent` 继续清 `inflight_table` 里的 `DispatchRecord` / `RoundWatch`，输入 `agent_id`，输出清理结果；同时关闭该任务的问题镜像。
12. `inflight_table` 返回 `ok`；该 worker 不再有调度器侧的记录，下一次同名 `register` 不会被残留占用挡住。
13. `release_agent` 向 `timer_service` disarm 该 `task_id` 与 `agent_id` 关联的所有定时器（`DEADLINE` / `ROUND_TIMEOUT` / `ROUND_GRACE` / `BLOCKED_TTL`）。
14. `timer_service` 返回 `ok`；旧定时器依靠代次失效，不会在释放后再把任务带回 `failed` 或 `blocked`。
15. `release_agent` 向 `queue_index` `remove(task_id)`，输入任务号；`done` / `failed` 分支只删条目，只有 `blocked` 回队列分支才 `put`。
16. `queue_index` 返回 `ok`。
17. `release_agent` 调 MCP 工具面注册的回调 `wake_task(task_id, TaskView)`，输入任务号与终态快照，让 `task.wait` 的等待者醒；`TaskView` 由第 4 步的 `task()` 与本步补调的 `events(task_id)` 组装（`task` + 最近状态变化）。这是 `task.complete` 路径的唤醒点，取消、超时、恢复路径在各自迁移后调用同一回调。
18. `wake_task` 按 `task_id` 找到等待项、完成 future，返回被唤醒的等待者数量；没有等待者时返回 0，不算失败。
19. `release_agent` 调注册表 `release(agent_id, meta)`，输入 worker 名；即使前面的通知或唤醒失败也必须释放，避免同名重新登记被 `conflict` 挡住。
20. 注册表返回 `Ack`；`not_found` 按已释放处理，`offline` 只清占用。
21. `release_agent` 向审计日志投递 `AuditRecord(sched.release)`，参数含 `agent_id`、`task_id`、`from_state=done`、`to_state=done`、`notice_submitted=true`；投递结果以 ACP 的 `acp.lead_notice` 为准，调度审计不重复记；通知正文不进审计。
22. `release_agent` 返回 `None` 给调用方；进程管理可以安全地让同名 worker 重新 `register`，MCP 工具面也可以继续处理下一个任务。

## 9. 处理流程

### 9.1 一次派发的步骤与补偿

```mermaid
flowchart TD
    A["dispatch(task_id)"] --> B{"队列有项且不在飞？"}
    B -- 否 --> E1["账本仍 queued？补建条目再派发；否则 queued / rejected 附原因"]
    B -- 是 --> D{"目标是模板？"}
    D -- 在册 --> C{"admit_dispatch 四项校验通过？"}
    C -- 否 --> R1["compensate：回队列/判 failed + 退避"]
    C -- 是 --> O["occupy(agent_id, task_id, meta)"]
    O -- false --> R1
    O -- true --> U["channel → ensure_session"]
    D -- 模板 --> F{"同模板有空闲实例？"}
    F -- 是 --> C
    F -- 否 --> S1["spawn（阻塞到 ready，内部 register）→ get(agent_id)"]
    S1 -- 拉起/登记失败 --> R2["stop(agent_id) + 回队列/判 failed + 退避"]
    S1 -- 成功 --> C4{"admit_dispatch 四项校验通过？"}
    C4 -- 否 --> R2
    C4 -- 是 --> S2["channel → ensure_session"]
    S2 -- 通道/握手失败 --> R2
    S2 -- 成功 --> O2["occupy(agent_id, task_id, meta)"]
    O2 -- false --> R1
    O2 -- true --> P["prompt"]
    U -- 失败 --> C1["release + 回队列 + 退避"]
    U -- 成功 --> P
    P -- 失败 --> C2["cancel + release + 回队列"]
    P -- 成功 --> T["transition(running)"]
    T -- conflict/unavailable --> C3["cancel + release + 回队列"]
    T -- 成功 --> K["arm 定时器 + 写 sched.dispatch"]
    K --> Z["dispatched"]
    R1 --> Z1["queued"]
    R2 --> Z1
    C1 --> Z1
    C2 --> Z1
    C3 --> Z1
```

模板目标先 `page(AgentQuery(template=name))` 找 `idle` 且 `current_task = None` 的实例；找到就转 8.2 在册路径复用，不 spawn；没有空闲实例才走 `S1` 的 spawn（受 `max_processes` 全局上限约束）。

可重试失败（`busy` / `offline` / `not_registered` / 通道或会话 `unavailable` / 等注册与握手 `timeout`）只退避重排，不通知 lead；只有不可重试（`capability`、名字既不在册也不是模板、截止已过、`brief` 超长）或重试耗尽才 `notify_lead(task_failed)` 并按终态唤醒。

补偿链按 `DispatchRecord.phase` 决定回滚到哪：

| 失败步骤 | 已持有的资源 | 回滚动作 | 任务去向 |
| --- | --- | --- | --- |
| `check`（四项校验） | 队列项已出队、无占用 | 队列项放回、arm 退避 | 仍 `queued`，写 `queued → queued` 原因 |
| `spawn`（含内部 `register`） | 可能已拉起进程、无占用 | `stop(agent_id)`，队列项放回 | 仍 `queued`，退避后重试 |
| `channel` | 在册路径已占用但无会话；模板路径未占用 | 在册：`release(agent_id, meta)`；模板：`stop(agent_id)` + 清 `agent_reserve`；队列项放回 | 仍 `queued`，退避后重试 |
| `occupy` | 无占用（`occupy` 返回 `false`） | 清 `agent_reserve`；不调 `release`，只重排 | 仍 `queued`，按原因决定是否通知 |
| `session` | 已占用、无会话 | `release(agent_id, meta)`，队列项放回 | 仍 `queued`，退避后重试 |
| `prompt` | 已占用、有会话、轮次未开或已开 | `cancel(session, reason, meta)` + `release`，队列项放回 | 仍 `queued`，清 `RoundWatch` 草稿 |
| `transition` | 已占用、有会话、轮次已开 | `cancel(session, reason, meta)` + `release`，队列项放回 | 仍 `queued`，写 `queued → queued` 原因 |

模板路径的回滚差异：`spawn`（含 `register`）/ `channel` / `ensure_session` 失败发生在 `occupy` 之前，`stop(agent_id)` 后回队列、不调 `release`；`occupy` / `prompt` / `transition` 失败在占用之后，先 `stop(agent_id)` 再清 `agent_reserve`，`release` 只在 `occupy` 成功时调。在册路径的 `channel` / `session` / `prompt` / `transition` 失败都在 `occupy` 之后，只 `release`、不停进程。

三条硬规则：

- `occupy` 返回 `false` 时**不**调 `release`：此时没有拿到占用，`release` 会误清别人可能刚拿到的占用；必须清掉自己的 `agent_reserve`，否则该 Agent 会被自己的预留永久挡住。
- `occupy` 返回 `true` 之后的每条失败路径都必须释放；释放失败只记日志，不吞掉原始错误。
- `transition(running)` 成功之前，任务在账本里始终是 `queued`；成功之后才进入 `running`。不存在「账本 `running` 但没发 prompt」或「prompt 已发但账本仍 `queued` 且无人处理」的稳定状态。

### 9.2 计时器、轮次与进程退出的分支

```mermaid
flowchart TD
    A["on_timer / on_round_finished / release_agent"] --> B{"事件类型"}
    B -- "DEADLINE，queued" --> Q1["transition(queued→failed) → notify_lead → wake_task"]
    B -- "DEADLINE，running" --> R1["cancel(session, reason, meta) → transition(running→failed) → notify_lead → wake_task"]
    B -- "DEADLINE，blocked" --> B1["transition(blocked→cancelled) → notify_lead → wake_task → release"]
    B -- "ROUND_TIMEOUT" --> R2["cancel(session, reason, meta) → transition(running→failed) → notify_lead → wake_task"]
    B -- "ROUND_GRACE，未催办" --> G1["发一次 nudge prompt，重新 arm ROUND_GRACE"]
    B -- "ROUND_GRACE，已催办" --> G2["cancel(session, reason, meta) → transition(running→failed) → notify_lead → wake_task"]
    B -- "BLOCKED_TTL" --> B2["transition(blocked→cancelled) → notify_lead → wake_task → release"]
    B -- "轮次结束 end_turn" --> W1["保持 running，arm ROUND_GRACE"]
    B -- "轮次结束 error/cancelled/limit" --> F1["transition(running→failed) → notify_lead → wake_task → release"]
    B -- "进程退出，running" --> P1["transition(running→failed) → notify_lead → wake_task → release"]
    B -- "进程退出，blocked" --> P2{"未过截止且 attempts < max_attempts？"}
    P2 -- 是 --> P3["transition(blocked→queued) → release → 入队（非终态，不通知不唤醒）"]
    P2 -- 否 --> P4["transition(blocked→cancelled) → notify_lead → wake_task → release"]
    Q1 --> C["写 sched.timeout / sched.fail / sched.release"]
    R1 --> C
    B1 --> C
    R2 --> C
    G1 --> C
    G2 --> C
    B2 --> C
    W1 --> C
    F1 --> C
    P1 --> C
    P3 --> C
    P4 --> C
```

超时状态的取舍：

| 事件 | 任务置什么 | 理由 | 谁 cancel |
| --- | --- | --- | --- |
| `DEADLINE`，`queued` | `failed` | 截止是 lead 定的交付契约，过期再派发没有意义；`blocked` 是等人，不适用 | 无轮次，不需 cancel |
| `DEADLINE`，`running` | `failed` | 同上；先 `session/cancel` 再迁移，避免 worker 继续跑一个已过期任务 | 调度器 `expire_task` |
| `DEADLINE`，`blocked` | `cancelled` | 账本没有 `blocked → failed` 边；等人等到截止，按「无法补齐信息」撤回 | 无轮次 |
| `ROUND_TIMEOUT` | `failed` | worker 卡住或轮次失控，结果不可信；`blocked` 只表示等人，不表示执行卡住 | 调度器 `on_round_timeout` |
| `ROUND_GRACE`，未催办 | 仍 `running` | 轮次正常结束但没交结果，先给一次催办机会；结构上「以 `task.complete` 为准」 | 不 cancel |
| `ROUND_GRACE`，已催办 | `failed` | 催办后仍不交结果，占用 worker 没有意义 | 调度器 `on_round_timeout` |
| `BLOCKED_TTL` | `cancelled` | 问题已按拒绝处理，长期无人补信息；取消比永久占用 worker 更合理 | 调度器 `expire_task` |
| `权限超时` | `blocked` | 缺的是人的决定，不是执行失败；structure.md 的权限章与账本 5.7 都明确置 `blocked` | ACP 客户端 `session/cancel`，调度器防御性再 cancel |
| 进程退出，`running` | `failed` | 轮次随进程消失，结果不可信；账本没有 `running → queued` 边，自动重跑可能重复副作用 | 进程已死，无需 cancel |
| 进程退出，`blocked` | `queued` 或 `cancelled` | `blocked` 没有在飞轮次，重排是安全的；`attempts` 用尽则取消 | 进程已死，无需 cancel |

### 9.3 启动恢复

```mermaid
flowchart TD
    A["hub 启动"] --> B["账本打开、注册表为空、模板已装载"]
    B --> C["reconcile：unfinished()"]
    C --> D{"逐个任务"}
    D -- "queued，未过截止" --> E["建 QueueEntry、arm DEADLINE、排 dispatch"]
    D -- "queued，已过截止" --> F["transition(queued→failed) → notify_lead → wake_task"]
    D -- "running" --> G["transition(running→failed) → notify_lead → wake_task"]
    D -- "blocked，未过截止且 attempts < max" --> H["transition(blocked→queued) → 入队（非终态，不通知不唤醒）"]
    D -- "blocked，已过截止或 attempts 用尽" --> I["transition(blocked→cancelled) → notify_lead → wake_task"]
    E --> J["写 sched.submit / sched.requeue 审计"]
    F --> K["写 sched.fail 审计"]
    G --> K
    H --> J
    I --> L["写 sched.cancel 审计"]
    J --> M["开放 submit / dispatch"]
    K --> M
    L --> M
```

恢复只做「把内存与账本对齐」，不重放审计、不重建历史、不重新拉起进程；`running` 任务按失败处理，是因为 hub 退出会带走所有子进程，旧轮次不可能还活着。恢复完成前装配层不接收新的 MCP 调用，避免 `submit` 与恢复并发写同一任务。

## 10. 审计

调度器只在**成功改变调度状态**后投递一条 `AuditRecord`；失败由调用方按自己的层记录，只读调用不写，回调入队本身不写。

| 字段 | 取值 |
| --- | --- |
| `layer` | `sched` |
| `kind` | `sched.submit` / `sched.dispatch` / `sched.requeue` / `sched.release` / `sched.cancel` / `sched.block` / `sched.fail` / `sched.timeout` / `sched.round` |
| `actor` | 调用方：`lead`（`task.assign` / `task.cancel`）、`acp`（轮次与权限回调）、`proc`（进程退出）、`scheduler`（定时器与恢复） |
| `target` | 被影响的 `agent_id`；无 worker 时为 `ledger` |
| `task_id` | 本次动作的任务号；`submit` 与恢复动作必填 |
| `trace_id` | `meta.trace_id`；回调没有 `meta` 时取 `RoundOutcome.trace_id` 或 `QuestionWatch.trace_id` |
| `direction` | `internal` |
| `method` | 产生动作的函数名：`submit`、`dispatch`、`compensate_dispatch`、`cancel`、`release_agent`、`expire_task`、`on_round_timeout`、`on_permission_timeout`、`reconcile` |
| `args` | 摘要：`{task_id, agent_id, from_state, to_state, phase, round_id, question_id, cause, attempts, dispatch_tries, spawned, notice_submitted}`；不含 `goal`、`acceptance`、prompt 正文与通知正文 |
| `result` | `ok`；失败不写 |
| `duration_ms` | 从函数入口到账本提交或内存写入完成 |

`kind` 的判定：

| kind | 何时写 | 例子 |
| --- | --- | --- |
| `sched.submit` | 任务成功纳入队列 | `submit` 返回 `accepted = true` |
| `sched.dispatch` | 派发成功进入 `running` | `transition(running)` 提交后 |
| `sched.requeue` | 派发失败回队列，或 `blocked` 回队列 | `compensate_dispatch` 放回条目 |
| `sched.release` | 实际清掉一个占用 | `release_agent` 清 `busy` / `offline` 的 `current_task` |
| `sched.cancel` | 任务置 `cancelled` | `cancel` 或 `blocked_ttl` / 恢复取消 |
| `sched.block` | 任务置 `blocked` | 权限超时交接 |
| `sched.fail` | 任务置 `failed` | 轮次错误、进程退出、重试耗尽、恢复 `running` |
| `sched.timeout` | 调度器自己的定时器到期并产生动作 | `DEADLINE`、`ROUND_TIMEOUT`、`ROUND_GRACE`、`BLOCKED_TTL` |
| `sched.round` | 轮次结束但任务仍 `running` | `on_round_finished` 的 `end_turn` 分支 |

规则：

- **成功才写**：`DispatchFailure`、`conflict`、`not_found`、`timeout` 等失败不写调度审计；MCP 工具面按 `tools/call` 写一条带错误码的记录，注册表按自己的层写 `occupy` 失败日志。一次失败不允许出现两条互补的调度记录。
- **提交后写**：涉及账本迁移的动作在 `transition` 成功后投递；投递失败不回滚账本，也不把返回改成失败。
- **一条动作一条**：`dispatch` 成功只写 `sched.dispatch`，不额外写 `sched.submit`；`cancel` 只写 `sched.cancel`，释放动作合并在同一条的 `args` 里，不单独再写 `sched.release`。
- **与账本审计互补**：账本写 `layer = hub` 的 `ledger.transition`，调度器写 `layer = sched` 的决策记录，两者用同一个 `trace_id` 串起来；视角不同，不互相替代。
- **不含正文**：只记任务号、worker、状态、原因摘要与计数；不记 `goal`、`acceptance`、prompt、worker 输出。`cause` 截断到 512 B。
- **`spawned` 标记保留**：`sched.dispatch` 的 `args.spawned` 仍然必填——模板路径为 `true`（本次新拉起并登记），在册路径为 `false`；用于区分「复用已在册 worker」与「拉起新 worker」，不因删掉等注册轮询而取消。
- **通知不写账本消息**：调度器不再为通知调账本 `append_message`；它只把 `LeadNotice` 交给 ACP 客户端，投递审计由 ACP 写 `acp.lead_notice`。调度器仍写自己的状态迁移审计（`sched.fail` / `sched.cancel` / `sched.block` / `sched.release`），`args` 里只标 `notice_submitted=true`；投递结果看 ACP 的 `acp.lead_notice`，两边用同一个 `trace_id` 与 `task_id` 对上。
- **幂等命中不写**：同一 `task_id` 重复 `submit`、同一 `round_id` 重复回调、已关闭 `question_id` 的迟到回调、`release_agent` 的第二次调用，都不写审计。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 入队 | `submit` 对 `queued` 任务返回 `accepted=true`；同一 `task_id` 重复提交不产生第二条；`deadline` 已过、`worker` 为空、队列满分别返回正确错误 |
| 排序 | 同一 `worker_key` 桶内按 `deadline` 升序；同一截止时间按 `task_id` 升序；跨桶互不影响 |
| 四项校验 | 不在册、`offline`、忙、能力缺项、任务已在飞各返回对应 `DispatchFailure`；校验失败不 occupy、不 prompt |
| 派发各步 | `occupy` 失败不 release；`channel` 为 `None` 时 release 且回队列；`session` 失败 release 且回队列；`prompt` 失败 cancel + release；`transition` 失败 cancel + release + 回队列；每条路径都不留半占用 |
| 模板路径 | `spawn` 失败不残留进程；`spawn` 返回非 `ready` 或 `channel` 为 `None` 时 `stop` 并回队列；`ensure_session` 失败 `stop`；`occupy` 失败 `close` + `stop`；成功路径顺序为 spawn（内部 register）→ channel → session → occupy |
| 超时 | `DEADLINE` 在 `queued` / `running` / `blocked` 三种状态分别落到 `failed` / `failed` / `cancelled`；`ROUND_TIMEOUT` 先 cancel 再 failed；宽限期只催办一次 |
| 轮次结束 | `end_turn` 保持 `running` 并 arm 宽限；`error` / `cancelled` / `max_tokens` / `max_turns` 判 `failed`；`task.complete` 先到则回调只释放 |
| 进程退出 | `running` → `failed` 并释放；`blocked` 且 `attempts < 3` → `queued` 并释放；`attempts` 用尽 → `cancelled`；同名重新 `register` 不被残留占用挡住 |
| 权限超时 | 先置 `blocked` 再经 ACP `notify_lead` 投递 `awaiting_decision`（`state=blocked`）；`ask.pending` 不再列出该问题；迟到 `ask.answer` 返回 `conflict`；`blocked_ttl` 到期转 `cancelled`、投递 `task_cancelled`、`wake_task` 并释放 |
| 撤回 | `queued` 只删队列项；`running` 先 cancel 再迁移；`blocked` 关闭问题镜像；重复撤回返回 `conflict`；会话取消失败仍完成账本取消 |
| 幂等 | 重复 `dispatch` 返回 `queued(inflight)`；重复 `round_id` 回调只处理一次；重复 `release_agent` 无副作用；重复 `submit` 返回同一 receipt |
| 并发 | 两个 `dispatch` 同时抢同一 Agent，只有一个 occupy 成功；两个任务点名同一模板时 spawn 串行；不同 Agent 的 `ensure_session` 可以重叠 |
| 锁与线程 | `sched_lock` 临界区内没有 `await`；定时器线程不调账本/注册表；回调在事件循环线程同步处理，跨线程先用 `call_soon_threadsafe` 排回；慢账本不阻塞定时器线程 |
| 恢复 | 含 `queued` / `running` / `blocked` 的库启动后，`queued` 入队、`running` 判 `failed`、`blocked` 按 `attempts` 回队列或取消；恢复完成前不接受新 `submit` |
| 终态通知 | `done` 分支先 `result` 读结果再 `notify_lead(task_done)`，`failed` / `cancelled` 带原因投递；投递失败不改已定状态；通知后再 `wake_task`，等待者拿到终态快照 |
| 通知口径 | 只在三种终态与 `blocked` 时通知；可重试的派发失败不通知；`blocked → queued`（进程退出恢复）不通知也不唤醒；同一任务只投一条终态通知 |
| 配额 | 1024 条队列、64 个在飞、16 KiB brief、512 B cause、2048 B 通知的边界；超限行为与 5.5 一致 |
| 审计 | 每个成功动作恰好一条 `layer=sched`；`trace_id` 与调用方一致；失败、幂等命中、只读不写；`args` 不含正文 |
| 契约 | 七个接口（含 `track_question`）的返回类型与 7 一致；`DispatchOutcome.status` 只取三种；错误码只来自 top_design 8；`release_agent` 返回 `None` 不抛异常 |

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 的部件或链路 | 本文对应 |
| --- | --- |
| 任务调度器职责：校验在册、空闲、能力与一个 worker 一个任务，下发，超时 cancel，退回队列 | 1、7.2、9.1 |
| 一次派活：取队列、校验、占用、模板拉起、prompt、释放 | 7.1–7.6、8.1–8.7 |
| 每个框在做什么（任务调度器） | 1、3、5.3 |
| 状态、持久化与失败模式：进程退出、超时、重启恢复 | 5.7、7.3、7.6、9.2、9.3 |
| 权限与人工确认：超时按拒绝、任务置 `blocked`、lead 补信息 | 7.4、8.5、9.2 |
| 审计日志：调度内部（建任务、入队、占用、下发、超时、重排、完成） | 10 |
| 注册与占用分工：进程管理登记、调度器 occupy | 7.2、8.2、8.3、7.6 |
| 失败模式「抢话」：同一会话串行 | 5.3、6.2、7.2 |

### 12.2 与 top_design.md 的对应

| top_design 6.2 的接口 | 本文 | 说明 |
| --- | --- | --- |
| `async submit(task: Task, meta) -> TaskReceipt` | 7.1 | 一致；`submit` 只入队，不建任务 |
| `async dispatch(task_id, meta) -> DispatchOutcome` | 7.2 | 一致；`DispatchOutcome` 增加 `reason` / `retry_at`（见 4.2） |
| `on_round_finished(task_id, outcome)` | 7.3 | 一致；`RoundOutcome` 增加 `round_id` / `session_id` / `trace_id` / `finished_at`（见 4.3） |
| `track_question(ask, task_id, agent_id, session_id, trace_id) -> QuestionWatch` | 7.7 | 一致；top_design 6.2 已列 |
| `on_permission_timeout(question_id)` | 7.4 | 一致；`ask.pending` 仍归 ACP 客户端 |
| `async cancel(task_id, reason, meta) -> Ack` | 7.5 | 一致；`reason` 上限 512 B |
| `release_agent(agent_id, meta=None)` | 7.6 | 一致；兼任进程管理 `on_exit` 的接收端 |
| 未列：`on_timer` / `expire_task` / `reconcile` | 3、9.1–9.3 | 内部函数，不对 Agent 暴露 |
| 未列：`notify_lead(notice, meta) -> LeadDelivery` | 7.3、7.4、7.6、8.5、8.7 | ACP 客户端 6.5 的接口；由 ACP 决定推送还是收件箱 |
| 未列：`result(task_id) -> TaskResult \| None` | 7.6 | `top_design` 6.4 的只读接口；`release_agent` 的 `done` 分支用它组通知 |
| 未列：`wake_task(task_id, TaskView)` | 8.7、9.2 | MCP 工具面注册的进程内回调，终态后唤醒 `task.wait` 等待者，不是 MCP 工具 |
| 未列：进程管理 `spawn` / `channel` | 2、7.2、8.2、8.3 | `spawn` 阻塞到 ready（进程管理 design 7.1），`channel` 取原始 stdio 通道（进程管理 design 7.5）；`top_design` 6.6 已列 |

### 12.3 函数覆盖表

接口与图的对应（`submit`、`dispatch` 在册、`dispatch` 模板、`on_round_finished`、`on_permission_timeout`（含 `track_question`）、`cancel`、`release_agent`，共 7 张）：

| 接口 / 路径 | 出现的图 |
| --- | --- |
| `submit` | 8.1 |
| `dispatch`（在册 worker） | 8.2 |
| `dispatch`（模板新建） | 8.3 |
| `on_round_finished` | 8.4 |
| `on_permission_timeout` | 8.5 |
| `cancel` | 8.6 |
| `release_agent` | 8.7 |

全部函数与元素：

| 函数 / 元素 | 出现的图或流程 |
| --- | --- |
| `submit` | 8.1、9.3 |
| `dispatch` | 8.2、8.3、9.1 |
| `dispatch_template` | 8.3、9.1 |
| `admit_dispatch` | 8.2、8.3、9.1 |
| `compensate_dispatch` | 9.1（失败分支与补偿表） |
| `on_round_finished` | 8.4、9.2 |
| `on_round_timeout` | 9.2 |
| `on_permission_timeout` | 8.5、9.2 |
| `track_question` | 8.5、7.7 |
| `cancel` | 8.6、9.2 |
| `release_agent` | 8.7、9.2 |
| `on_timer` | 3、9.2 |
| `expire_task` | 3、9.2 |
| `notify_lead` | 8.5、8.7、9.1、9.2、9.3 |
| `result` | 8.7 |
| `events` | 8.7（组 `TaskView` 用） |
| `wake_task` | 8.7、9.1、9.2、9.3 |
| `reconcile` | 5.7、9.3 |
| `queue_index` | 8.1、8.2、8.3、8.6、8.7、9.1 |
| `inflight_table` / `round_watch` | 8.2、8.3、8.4、8.5、8.6、8.7、9.1 |
| `question_index` | 8.5、7.7 |
| `timer_service` | 8.1、8.2、8.3、8.4、8.5、8.6、8.7、9.2 |
| `SchedulerConfig` / `模板目录` / `调度任务` | 3、4.4、5.5、8.1–8.3 |
| 审计日志 | 8.1–8.7、10 |
| 注册表 | 8.2、8.3、8.6、8.7 |
| 任务账本 | 8.2–8.7、9.2、9.3 |
| ACP 客户端 | 8.2–8.7 |
| 进程管理 | 8.2、8.3 |
| 进程管理 `channel` | 8.2、8.3、9.1 |

### 12.4 与上游文档的差异

以下几处是本文与上游的差异；其中标注「已同步」的条目，本轮改动已写进 `top_design` 或对应组件设计，其余待后续 MR。本文以调度器的职责边界为准：

- **【已同步】`submit` 的签名**：`top_design` 6.2 已改为 `async submit(task: Task, meta: RequestMeta) -> TaskReceipt`；`mcp_tool_surface` 3.2 也改为先 `create_task` 再 `submit(Task, meta)`，`submit` 不建任务。
- **【已同步】`dispatch` 的同步性**：`top_design` 6.2 已标 `async`，7 的接口总表把「MCP 工具面 → 任务调度器」的 `submit` / `cancel` 标为异步；`task.assign` 仍立即返回。
- **【已同步】`prompt` 的返回类型**：`top_design` 6.5 已改为 `async prompt(...) -> PromptTicket`，轮次结束走 `on_round_finished`；ACP 客户端 design（`docs/design/acp_client.md` 7.2）已采用同一口径。
- **【已同步】`on_permission_timeout` 与 `track_question`**：`top_design` 6.2 已列出 `track_question(ask, task_id, agent_id, session_id, trace_id) -> QuestionWatch`，本文 7.7 给出完整规格。
- **【已同步】`release_agent` 与进程退出**：`top_design` 6.2 已写 `release_agent(agent_id, meta=None)`，7 的接口总表补了「进程管理 → 任务调度器 回调 `release_agent`」；进程管理先调它、再 `register` 同名 worker。
- **【已同步】`DispatchOutcome` / `RoundOutcome` 的结构**：`top_design` 5.35 / 5.36 已补成正式字段表，含 `reason`、`retry_at`、`round_id` 等；本文 4.2 / 4.3 与之一致。
- **【已同步】`release_agent` 在 `task.complete` 路径的接线**：`mcp_tool_surface` 3.5 与 8.5 本轮已改为「`attach_result` 成功后工具面调 `scheduler.release_agent(agent_id, meta)`」，删除「调度器直接调注册表 `release`」的画法。
- **【已同步】模板拉起不再等注册**：`top_design` 6.6 已写 `spawn` 同步阻塞到登记完成并返回 `ProcessInfo(state=ready)`，进程管理 design（`docs/design/process_manager.md` 7.1）同口径；本文删除了 `SPAWN_REGISTER` 定时器、`spawn_timeout_s`、`spawn_poll_ms`。
- **【已同步】`channel` 的接线**：`top_design` 6.5 / 6.6 与装配层 6.10 已列 `AgentChannel` 与 `channel(agent_id)`；本文两条派发路径都经 `channel` 取通道，再 `ensure_session`。
- **【已同步】通知出口**：`structure.md`、`top_design` 6.5 与 7 的接口总表都统一为「调度器组 `LeadNotice` → ACP 客户端 `notify_lead` → 推送或收件箱」，不再由调度器写账本收件箱。
- **【已同步】迁移与投递的先后**：`top_design` 6.4 已给 `hub → lead` 的 `inform` 系统通知开终态例外；本文按「先迁移、再提交投递、再唤醒、最后释放」执行。
- **【已同步】`wake_task` 的归属**：`top_design` 6.1 已注明它是工具面暴露给调度器的进程内回调，不是 MCP 工具，工具数仍是 15。
- **【已同步】`attempts` 的语义**：`top_design` 5.8 已改为「进入 `running` 的次数，派发重试由调度器 `dispatch_tries` 记」；`task_ledger` 5.7 与本文 5.4 用同一口径。
- **【已同步】`running` 任务的重启处置**：`top_design` 6.4 已记「重启恢复时账本不自动迁移，调度器把 `running` 置 `failed`，`blocked` 置 `queued` 或 `cancelled`」；本文按同一口径执行。

## 13. 未决问题

### 13.1 已决策

- **队列权威与重建（2026-12-13）**：账本是队列的权威，`queue_index` 只是按 `worker_key` 分桶的派生索引；启动时 `reconcile` 用 `unfinished()` 重建，运行期发现账本 `queued` 而没有条目时补建。理由：队列位置是进程内调度事实，账本状态才是权威；只存内存不会在重启后留下过期条目。代价：`dispatch_tries` 与 `next_attempt_at` 不持久化，重启后重试计数归零；由截止时间兜底，避免无限重试。
- **队内排序（2026-12-13）**：同一 `worker_key` 桶内按 `deadline` 升序，同一截止时间按 `task_id` 升序（FIFO）；跨桶不比较。理由：lead 用截止时间表达紧急程度，EDF 比纯 FIFO 更少误期；`task_id` 兜底保证顺序稳定可测。代价：不支持显式优先级，lead 要插队只能改截止时间或新建任务。
- **派发各步与补偿（2026-12-13）**：在册路径固定 `occupy → channel → ensure_session → prompt → transition(running)`；`occupy` 失败不 release，其后每步（含 `channel` 返回 `None`）失败都 `release` 并把任务回 `queued`；`transition` 失败先 `cancel(session, reason, meta)` 再 `release` 再回队列。理由：账本只在 `transition` 成功后才承认 `running`，先占后派可以把「占用」与「轮次」两个事实分开补偿；不允许半占用、不允许卡在 `running`。代价：`prompt` 成功而 `transition` 失败时，已经产生一次轮次，`cancel` 存在短暂窗口；这是账本不可用时的最小代价。
- **模板路径顺序（2026-12-13）**：先找同模板空闲实例，找到就复用；没有才 `spawn（阻塞到 ready，内部 register）→ channel → ensure_session → occupy → prompt → transition`；拉起/登记失败、通道为空、握手失败、`occupy` 失败都 `stop(agent_id)` 后回队列，不留半成品 worker。理由：模板任务在 `spawn` 前没有 `agent_id`，无法先占用；`spawn` 已同步登记，可以立刻取通道建会话；先建会话再占用可以避免占到一个还没握手的进程。代价：与在册路径顺序不同，实现要两条分支；同一模板的并发 `spawn` 串行（`max_spawn_per_template = 1`，这是并发闸门，不是实例上限）；实例总数只受全局 `max_processes` 约束，满员后任务排队。
- **模板拉起同步返回（2026-12-13）**：删除 `SPAWN_REGISTER` 定时器、`spawn_timeout_s` 与 `spawn_poll_ms`；`spawn` 同步阻塞到 `Popen` 与 `register` 完成并返回 `ProcessInfo(state=ready)`，调度器用 `await asyncio.to_thread(pm.spawn, ...)` 包它，失败直接按 `DispatchFailure(step=spawn)` 补偿。理由：进程管理已经能在一次调用里完成登记，调度器再轮询只会多一个定时器类型与一套代次管理。代价：模板拉起占用一个工作线程；工作线程池要能容纳同时在飞的模板 spawn。
- **定时器排法（2026-12-13）**：一个定时器线程 + `heapq` + `threading.Condition`；`DEADLINE` / `ROUND_TIMEOUT` / `ROUND_GRACE` / `BLOCKED_TTL` / `DISPATCH_BACKOFF` 共用一个堆；到点用 `call_soon_threadsafe(on_timer)` 回 hub 事件循环，`generation` 让旧项作废。理由：单线程排序成本低，条件变量避免忙等，业务判断仍留在事件循环，符合注册表「只能在事件循环线程调用」的纪律。代价：多一个线程与一套代次管理；`disarm` 是懒删除，堆里会短暂留无效项。
- **超时的任务状态（2026-12-13）**：截止时间与轮次超时置 `failed`；权限超时置 `blocked`；`blocked` 存活期到期置 `cancelled`。理由：`blocked` 的语义是「等人决策或补信息」，不是「执行失败」；截止/轮次超时是执行或契约失败，置 `failed` 才能让 lead 明确改派；权限超时缺的是人的决定，structure.md 与账本 5.7 都要求 `blocked`。代价：截止一到就 `cancel`，可能差一点完成；lead 需要重新建任务。
- **轮次结束但未交结果（2026-12-13）**：任务保持 `running`，arm `ROUND_GRACE`（默认 300 s）；宽限内允许一次 nudge prompt（同一会话再发一条催办）；再到期由调度器 `cancel` 并置 `failed`。理由：结构上「完成只以 `task.complete` 为准」，轮次结束只说明 worker 停了；直接置 `blocked` 会把「没有人在等」误判成「等人」，直接置 `failed` 又不给 worker 交结果的机会。代价：worker 最多被占用两个宽限期（默认 10 分钟）。
- **进程退出的任务处置（2026-12-13）**：structure 说的「按策略改派」由 lead 决定，不是 hub 自动重跑；`running` → `failed`（不自动重排）；`blocked` 且未过截止、`attempts < max_attempts` → `queued` 并重排，否则 → `cancelled`；终态分支统一「迁移 → `notify_lead` → `wake_task` → `release` → 清定时器」，`blocked → queued` 是非终态，不通知也不唤醒。理由：账本没有 `running → queued` 边，且轮次结果未知，自动重跑可能重复副作用；`blocked` 没有在飞轮次，重排是安全的。代价：`running` 失败只能由 lead 新建任务改派；`blocked` 重排会重新触发权限提问。
- **重试与 `attempts`（2026-12-13）**：只有进入 `running` 前的派发错误自动重排（`busy`、`offline`、`not_registered`、`channel` 为空、会话 `unavailable`、握手/`prompt` `timeout`）；`capability` 缺项、名字既不在册也不是模板、截止已过、`brief` 超长直接 `failed`；`dispatch_tries` 上限 5，指数退避 1–30 s。`attempts` 本身是账本里进入 `running` 的次数，调度器只在 `blocked` 回队列时用它做上限（默认 3）；派发重试记在 `dispatch_tries`，不写 `attempts`。理由：失败发生在占用之前时没有副作用，重试安全；进入 `running` 后结果未知，自动重试不安全；两个计数器语义不同，混用会让 `attempts` 失真。代价：队列满/名字错误等情况需要 lead 看到通知后手动处理。
- **lead 结果投递的唯一触发者（2026-12-13）**：调度器是终态通知的唯一触发者——`release_agent` 的 `done` 分支先用账本新增的只读 `result` 读结果，再组 `LeadNotice(task_done)` 调 ACP 客户端 `notify_lead`；`failed` / `cancelled` 同理带原因；`blocked`（权限超时）由 `on_permission_timeout` 发 `awaiting_decision`。投递后统一调 MCP 工具面 `wake_task(task_id, TaskView)`，再释放。理由：任务状态机只有一个写入口（账本），终态通知也只能有一个触发者，否则 `task.complete`、进程退出、超时三条路径会各发一次；读 `result` 才能把结果摘要带进通知，避免 lead 再拉一次。代价：调度器多依赖一个只读接口与一个回调；通知失败只能记日志，不改变已定状态。
- **通知的迁移与投递顺序（2026-12-13）**：统一「先迁移、再提交投递、再唤醒、最后释放」。理由：通知正文里的 `state` 必须是迁移后的状态；账本对 `hub → lead` 的 `inform` 通知已开终态例外（任务账本 7.9），不再需要靠「先写消息」绕开终态拒收。代价：投递失败时任务已进入终态，无法回滚；这是有意的——状态与投递是两件事，投递失败只影响提醒，不影响任务事实。
- **`wake_task` 只在终态触发（2026-12-13）**：只有 `done` / `failed` / `cancelled` 迁移后调 `wake_task`；`blocked` 不唤醒，让 `task.wait` 的等待者继续等到终态或超时。理由：`task.wait` 的语义是「等到终态」，`blocked` 只是暂停，提前唤醒会让 lead 误以为任务结束。代价：权限超时后等待者要等到 `blocked_ttl` 到期或下一轮等待才能看到变化。
- **并发模型（2026-12-13）**：调度决策只有一个执行上下文（hub 事件循环线程）；不同 `agent_id` 的 `dispatch` 可以并行等待 `ensure_session` / `prompt`，同一 worker 由 `agent_reserve` + 注册表 `occupy` 串行；`sched_lock` 只保护纯内存决策段，不跨 `await`、不包账本/注册表调用；定时器线程只做堆，回调在事件循环线程同步处理、跨线程先入队。理由：与仓库「异步统一用 `asyncio`」和注册表「只在事件循环线程调用」的纪律一致；把慢 I/O 移出临界区，避免一个模板握手拖住所有派发。代价：并发正确性依赖「预留 + occupy + 账本唯一索引」三层，测试要覆盖竞态。
- **权限超时交接（2026-12-13）**：ACP 客户端拥有 `ask.pending` 挂起表，超时时先移除问题、`reject_once` + `session/cancel`，再调 `on_permission_timeout`；调度器只保留 `QuestionWatch` 镜像，置 `blocked`、保留占用、经 `notify_lead` 投递 `awaiting_decision`、arm `BLOCKED_TTL`。理由：问题表只有一个所有者，避免两套删除逻辑；`blocked` 保留占用符合账本 C2 的「`blocked` 也算持有」。代价：超时后不能补答，lead 只能取消并改派；`blocked` 期间 worker 不能接新任务。
- **不重复判定账本状态机（2026-12-13）**：调度器只决定动作与内部相位，所有 `TaskState` 变更都调 `transition`；遇到 `conflict` 以账本为准回滚，不自己判断「这条边应该允许」。理由：账本已经用迁移表与唯一索引守住 C1/C2，调度器再判一遍会出现两套规则；内部相位只用于补偿，不对外。代价：调度器要处理更多 `conflict` 分支，代码路径更长。
- **接口适配（2026-12-13）**：`submit` 改为接收 `Task`，`dispatch` 定义为 `async`，`release_agent` 兼任进程退出入口，`on_permission_timeout` 依赖 `track_question` 镜像，模板拉起靠 `spawn` 同步返回 ready、`channel` 单独取通道。理由：调度器拿不到 `task_id`、无法同步 `await` 握手、无法从 `question_id` 反查任务，按原签名无法实现。这些已在 12.4 标为「已同步」：top_design 6.2 / 6.5 / 6.6 与 MCP 工具面 3.2 / 3.5 已按同一口径改过。代价：签名变更跨多份文档同步，后续改动要一起对齐。
- **审计范围（2026-12-13）**：`layer = sched` 的九种 kind（10）；只写成功改变调度状态的动作，失败由调用方写；一条动作一条，不拆成多条互补记录。理由：与账本/注册表的审计分工一致，避免一次失败出现多条互相矛盾的记录；`trace_id` 与调用方对齐，便于串联。代价：失败排障要看调用方层与应用日志，调度层只留成功轨迹。

### 13.2 仍未决

- **`blocked_ttl_s` 的默认值**：1800 s 是拍的；长任务等权限可能更久，短任务等 30 分钟又太久。要不要按任务类型或 lead 的 `deadline` 推导？当前固定值，后续看实际案例。
- **通知的可操作性**：`LeadNotice` 只有四种 kind，投递只负责「让 lead 知道」，不建待办、不要求 lead 回应。失败与取消其实需要 lead 处理，要不要在通知里加「必须改派」的标记并进待办？当前不加，避免给 lead 造必须闭环的待办；等 lead 侧实际使用后再定。

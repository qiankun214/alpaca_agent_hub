# design spec：调度核心

> 组件级设计：把 [top_design.md](../top_design.md) 6.2 的调度核心接口细化到「一条队列项有哪些字段、派发分几步、占用后失败回滚什么、任务完成后怎么回收与休眠、恢复失败怎么收尾、超时置哪个状态、回调在哪个线程执行、lead 触发如何投递」。
> 上游依据：数据类型见 [top_design.md](../top_design.md) 第 3–5 节；部件职责与一次用户任务链路见 [structure.md](../structure.md)；MCP 工具契约见 [mcp.md](../mcp.md)；持久化字段与约束见 [datatype.md](../datatype.md)；非本期边界见 [proposal.md](../proposal.md)。
> 本文只写调度契约与行为边界，不含 Python 实现、SQL 与性能优化。worker 适配器的 SDK 调用、profile / workspace 映射与事件翻译见 [runtime_adapters.md](runtime_adapters.md)；worker runtime 的进程、SDK 会话存储、启动 / 恢复 / 结束与孤儿清理等低层细节见 [process_manager.md](process_manager.md)；任务与触发的持久化细节见 [task_ledger.md](task_ledger.md)；注册表行的读写契约见 [registry.md](registry.md)。
> 术语：SDK（本项目中指 `deepseek-harness-sdk` 与 `claude-agent-sdk`，hub 用它们启动 / 恢复 / 结束 worker 运行时）、MCP（Model Context Protocol，模型上下文协议）、worker session（worker 会话，hub 拉起并登记、绑定 worker profile 与 workspace 的会话）、worker runtime（worker 运行时，承载一个 worker session 的 DSH 或 Claude Code 进程）、worker profile（hub 配置定义的 worker 画像）、hibernated worker（休眠 worker，runtime 进程已结束但会话仍可恢复的 worker）、lead trigger（lead 触发，worker 终态或待决策写入 `lead_triggers`、经 lead 注入插件写进 lead session 的状态变化）、worker 适配器（hub 内对接 DSH / Claude SDK 的适配层）、lead 注入适配器（hub 内向对应插件推送 `LeadNotice` 的适配层）、待决策（权限请求或原生提问等待 lead / 用户回答的状态）。

## 1. 职责与边界

调度核心是 hub 里唯一决定「把哪个已入队任务交给 lead 点名的哪个 worker、何时拉起 / 恢复 / 结束 worker 运行时」的部件。它管理任务队列、worker 会话生命周期、休眠 / 恢复 / 回收与待决策镜像：把任务账本里的 `queued` 任务变成一次真实轮次——校验目标、占用 worker session、在需要时通过 worker 适配器拉起或恢复 runtime、提交 `prompt`、把任务推进到 `running`；轮次结束后按结果收尾，超时则结束 runtime 并按规则置 `failed` / `blocked`；任务进入终态或出现待决策时写 lead 触发，再按 `lead_triggers.seq` 组装 `LeadNotice` 并交给 lead 注入适配器投递。

本期的事实前提（与 [structure.md](../structure.md) 一致）：

- worker 运行时由 hub 通过 DSH / Claude 原生 SDK 启动、恢复与结束，每个活跃 worker 一个进程；worker profile 由 hub 配置定义，含运行时类型、能力、工具、权限与 SDK 选项映射。调度核心不直接调用 SDK，只通过 worker 适配器完成。
- worker session 绑定 worker profile 与 workspace，可跨 `user_task` 复用；换 workspace 必须新建 worker。`task.assign` 必带 `workspace`，其允许根目录校验由 MCP 工具面按 hub 配置完成，调度核心在派发时再校验绑定一致性与允许根目录。
- lead session 是用户已有的 DSH 或 Claude Code 会话，由用户自己的运行时承载；调度核心只把 `LeadNotice` 交给 lead 注入适配器，由对应插件写进 lead session，不创建、不关闭、不托管 lead session。
- 任务以 `task.complete` 为完成，轮次结束只表示 worker 停下；一个 worker session 同时只持有一个 `running` 或 `blocked` 任务。
- 待决策（权限请求与原生提问）由 worker 适配器共享的待决策层接收、归一化并回答；调度核心只保留 `question_id → task` 的镜像、写 `awaiting_decision` 触发，并在超时回调后置 `blocked`。

负责：

- **接单入队**：输入 MCP 工具面已经建好的 `Task` 与 `RequestMeta`，输出 `TaskReceipt` 和一条按 `(deadline, task_id)` 排序的队列项；它不重复建任务，也不改账本状态。
- **派发**：输入 `TaskId`，输出 `DispatchOutcome`。它做「在册或 profile 可用、空闲（含休眠）、能力覆盖、一个 worker session 一个任务、workspace 与绑定一致」校验；点名在册 worker 时走「校验 → 休眠则恢复 → 占用 → prompt → transition(running)」，点名 profile 时先用注册表 `page` 找同 profile、同 workspace 的空闲 / 休眠 worker，找到就复用或恢复，没有才通过 worker 适配器 `open_worker` 拉起新 worker、`register` 后占用。任一步失败按 9.1 的补偿表回滚。
- **轮次收尾**：输入 worker 适配器回调的 `RoundOutcome`，按 `stop_reason` 决定「保持 `running` 等 `task.complete`」或「置 `failed` 并写 lead 触发」。任务是否完成只以 `task.complete` 为准；`end_turn` 不算完成，保留 `DEADLINE`。
- **回收与休眠**：输入 worker 适配器的 `on_worker_idle(agent_id, idle_at)` 与内部宽限定时器，在 worker 空闲、runtime 仍在运行、没有新任务且宽限期到达时，通过 worker 适配器 `stop_worker(handle, "hibernate", meta)` 结束进程，成功后调用注册表 `mark_hibernated`，保留会话供之后恢复；回收期间被新任务占用则取消回收。
- **恢复**：命中休眠 worker 时先让 worker 适配器 `resume_worker(agent_id, session_id, profile, workspace, meta)` 拉起 runtime 并恢复同一会话，成功后占用并派活；恢复失败（会话缺失、损坏、版本不兼容或运行时不可用）时把 worker 置 `offline`、任务置 `failed` 并写 lead 触发。
- **worker 丢失**：输入 worker 适配器的 `on_worker_lost(agent_id, reason, recoverable)`；仍持有活动任务时任务置 `failed` 并写 lead 触发；会话仍可恢复时把 worker 置为 `idle` + `hibernated`，否则置 `offline`；不自动重启或改派。
- **待决策登记与超时**：`track_question` 登记问题镜像并写一条 `awaiting_decision` 触发（权限与原生提问共用）；`on_question_timeout` 按拒绝处理、请求 worker 适配器结束 worker runtime，并把 `running` 任务置 `blocked`，保留占用。
- **终态通知**：任何进入终态的任务，只要用户任务仍 `open`，写一条 `lead_triggers`（`task_done` / `task_failed` / `task_cancelled`）；随后按 `seq` 取未投递项，从 `user_tasks.request`、`Task` 与 `TaskResult` 组装 `LeadNotice`，经 lead 注入适配器 `notify_lead` 投递，只有返回 `accepted` 才调用 `mark_lead_trigger_delivered`。
- **撤回**：输入 `TaskId` 与 `reason`，输出 `Ack`；结束当前 worker runtime、置 `cancelled`、释放 worker session、写 lead 触发，保留会话。
- **释放**：输入 `AgentId`，处理 `task.complete` 之后由 MCP 工具面触发的占用释放；`attach_result` 已经把任务写成 `done`，调度核心读结果、写触发、投递、唤醒等待者、释放占用，并按回收宽限决定何时结束 runtime。
- **启动恢复**：hub 重启后对上一运行仍在 `running` / `blocked` 的任务逐条置 `failed` 并写 `task_failed` 触发；`queued` 任务保持但不自动派发；有 `session_id` 的 worker 由注册表置 `idle` + `hibernated`；未投递的 lead 触发保留并在插件可用后继续投递；不自动恢复或重建 worker runtime。
- **计时**：任务截止时间、轮次超时、派发退避、回收宽限 / 重试、停止重试与 lead 投递退避共用一套定时器。
- **唤醒**：任务进入终态后调用 MCP 工具面的 `wake_task(task_id, TaskView)` 回调，让 `task.wait` 的等待者醒来。
- **调度审计**：成功改变调度状态后写 `layer = sched` 的摘要记录；lead 触发写入的审计记 `layer = lead` 的 `lead.trigger.write`。

不负责：

- **不选人**：派给谁由 lead 在 `task.assign` 里点名；调度核心不比较候选、不打分、不推荐，也不因为目标忙就自行换一个 worker。换人只能是 lead 重新 `task.assign`。
- **不建任务、不写结果**：任务由 MCP 工具面调用任务账本 `create_task` 建立，结果由 worker 调 `task.complete` 经账本 `attach_result` 写入。调度核心只接收已存在的 `Task`，不构造 `TaskSpec`，也不直接保存 `TaskResult`。
- **不判定状态迁移合法性**：调度核心决定「该做什么动作」，`transition` 的允许边、`attempts` 自增、C1/C2 由任务账本校验。遇到账本返回 `conflict` 时调度核心回滚自己的动作并记录，不绕过账本改状态。
- **不拥有待决策问题**：`ask.pending` 与 `ask.answer` 的数据源是 worker 适配器共享的待决策层；待决策的答案映射、四档规则、`allow_always` 记录都由 worker 适配器负责。调度核心只保留 `question_id → task_id` 的镜像用于待决策触发去重与阻塞收尾，不回答、不删除适配器侧的问题。
- **不直接调用 SDK、不管理进程细节**：worker runtime 的启动、恢复、prompt、结束、会话存储、超时与孤儿清理都在 worker 适配器与进程管理（见 [process_manager.md](process_manager.md)）；调度核心只持有适配器返回的 `SessionHandle` 并发出请求。
- **不裁决权限、不处理提问内容**：权限四档、`allow_always` 记录、DSH `approval/request` 与 `session.event` 的 `tool/call` 补参、Claude `can_use_tool`、原生提问的 `ask.pending` / `ask.answer` 都由 worker 适配器与 MCP 工具面处理；调度核心只处理「待决策超时后任务怎么办」。
- **不管理 lead session**：lead session 由用户现有的 DSH 或 Claude Code 运行时承载；调度核心不创建、不关闭、不恢复它，只向 lead 注入适配器提交 `LeadNotice`。
- **不持久化**：队列、在飞表、轮次观察、问题镜像、回收状态与投递泵状态都在内存；调度核心不写 SQLite、不写文件。任务与 worker 状态分别由账本与注册表持久化。
- **不写业务审计正文**：只写 `layer = sched`（或 lead 触发写入时的 `layer = lead`）的摘要；任务目标、验收标准、用户任务原文、结果摘要与 prompt 正文不进调度审计。
- **不自动改派、不自动重启、不自动恢复**：目标忙或离线时留在队列按退避重试；恢复或启动失败后由 lead 决定重新 `task.assign`、换目标或取消；本期没有自动重建 runtime 进程或队列的机制。

硬约束：**调度核心只做调度决策，不重判账本状态机；任何一次占用都必须有配对的释放；任何一次 `running` / `blocked` 都必须至少有一个能把它带出该状态的定时器或回调；任何一次 `stop_worker` 成功后的 worker 都必须落到可恢复的休眠状态；worker 会话始终绑定 profile 与 workspace。**

### 1.1 本期范围

| 能力 / 机制 | 对应章节或接口 | 本期说明 |
| --- | --- | --- |
| `submit` 接单入队 | 7.1、8.1 | lead 经 `task.assign` 建任务后的唯一入队入口：校验 `state = queued`、`worker`、`workspace`、队列容量，写 `QueueEntry`、arm `DEADLINE`、排一次队列推进；按 `task_id` 幂等。 |
| `dispatch` 派发 | 7.2、8.2–8.4、9.1 | 在册 worker 与 profile 两条路径；校验在册或 profile、空闲（含休眠）、能力、workspace 一致与一个 worker 一个任务；命中休眠先恢复，没有同 profile、同 workspace 空闲 / 休眠 worker 才 `open_worker` 新建；目标不可用留在队列按退避重试，失败重试耗尽或不可重试时置 `failed` 并写触发。 |
| `on_round_finished` 轮次收尾 | 7.3、8.5 | 轮次结束不改任务状态；`end_turn` 保持 `running` 等 `task.complete`；`error` / `cancelled` / `max_tokens` / `max_turns` 按失败收尾；按 `round_id` 去重，迟到回调丢弃。 |
| `on_worker_idle` 空闲与回收 | 7.4、8.6、8.12 | 记录空闲时间；没有新任务且回收宽限到达时通过 worker 适配器结束 runtime 并 `mark_hibernated`；回收期间被新任务占用则取消回收。 |
| `on_worker_lost` 会话丢失 | 7.5、8.7 | 会话可恢复时置 `idle` + `hibernated`，否则 `offline`；仍持有活动任务时任务置 `failed` 并写 `task_failed` 触发；不自动重启。 |
| `track_question` 待决策登记 | 7.6、8.8、4.5 | 记录 `question_id → QuestionWatch`，写一条 `awaiting_decision` 触发（同一 `question_id` 至多一条）；权限与原生提问共用。 |
| `on_question_timeout` 待决策超时 | 7.7、8.9 | worker 适配器已按拒绝处理；调度核心把 `running` 任务置 `blocked`，保留占用，请求适配器结束 worker 并 `mark_hibernated`；不重复写触发。 |
| `cancel` 撤回 | 7.8、8.10 | lead 撤回的唯一入口；按 `queued` / `running` / `blocked` 清理队列项、结束 runtime、置 `cancelled`、释放 worker、写 `task_cancelled` 触发。 |
| `release_agent` 释放 | 7.9、8.11 | `task.complete` 之后由 MCP 工具面调用；`attach_result` 已把任务写成 `done`，调度核心读结果、组 `LeadNotice(task_done)` 投递、唤醒 `task.wait` 等待者、释放占用并进入回收评估。 |
| lead 触发投递 | 5.8、8.13、9.4 | 从 `lead_triggers` 按 `seq` 取未投递项，从 `user_tasks.request`、`Task` 与 `TaskResult` 组装 `LeadNotice`（不落库），调 lead 注入适配器 `notify_lead`；仅 `accepted` 时调 `mark_lead_trigger_delivered`，`unavailable` 留队列退避重试；只在用户任务仍 `open` 时投递。 |
| 启动恢复 | 5.7、7.10、8.14 | 上一运行 `running` / `blocked` 任务置 `failed` 并写触发；`queued` 不自动派发；休眠 worker 保留由注册表复位；未投递触发保留并在插件可用后继续投递；不自动恢复 runtime。 |
| 队列、在飞表、轮次观察、回收与定时器 | 4.2–4.9、5.2 | 全局按 `(deadline, task_id)` 排序的队列、`inflight_table` 防同一任务重复派发、`agent_reserve` 防同一 worker 并发与回收碰撞、`round_watch` 承载超时与去重、`runtime_table` 保存 handle 与空闲信息；`DEADLINE` / `ROUND_TIMEOUT` / `DISPATCH_RETRY` / `RECLAIM` / `STOP_RETRY` / `LEAD_RETRY` 共用一个定时器服务。 |
| 调度相位与失败补偿 | 5.3、9.1 | 内部相位表与补偿规则；「`occupy` 成功后的失败必 `release`」「一 worker 一任务」「不卡在 `running` / `blocked`」都在这一节。 |
| 配额、错误映射与审计 | 5.5、5.6、10 | 队列容量、派发重试次数、退避、轮次超时、回收宽限、问题镜像上限；错误码只取 [top_design.md](../top_design.md) 第 8 节的七种；审计只写成功动作。 |
| 线程纪律与调用顺序 | 6.2 | 所有调度决策在 hub 事件循环线程；定时器线程只报到期；回调整体同步短处理；跨线程先入队。 |

### 1.2 非本期与提案

以下能力不属于调度核心本期功能，见 [proposal.md](../proposal.md)：

- worker runtime 的进程号、启动模板、实例命名、全局进程上限、孤儿进程清理、hub 进程崩溃后遗留 worker 进程的处理等进程管理细节；这些由 worker 适配器按 [process_manager.md](process_manager.md) 负责，调度核心只发 `open_worker` / `resume_worker` / `stop_worker` 请求。
- hub 重启后自动重建队列、自动派发 `queued` 任务、自动 resume worker、自动补投未投递的 lead 触发、`blocked` 任务跨重启恢复；本期的启动恢复只把活动任务置失败并保留待恢复对象，后续由 lead 点名。
- 外部事件输入、任务进度、专用查看界面（含只读导出页面）、worker 之间通信、可选传输与部署形态、运维管理（备份 / 恢复 / schema 迁移 / 保留期清理 / 审计轮转与查询）、容灾与自动恢复。
- `blocked` 任务的自动存活期清理：本期不设独立的 `blocked` 存活定时器，`blocked` 任务只受自身 `deadline`（置 `failed`）、`cancel`（置 `cancelled`）或 worker 丢失影响；自动清理与恢复属于提案的容灾范围。
- 通用 elicitation、图片输入、Worker 之间的消息与外部事件收件箱；本项目只保留 DSH `user-question/ask` 与 Claude `AskUserQuestion` 两种原生提问。
- 旧版 ACP（Agent Client Protocol，智能体客户端协议）/ runtime 宿主多会话模型下的「由宿主创建 worker session、hub 不管理 runtime 进程」不适用；本期 hub 通过原生 SDK 启动并回收每个 worker runtime。

调度核心启动时内存表为空，不重建上一轮的队列与轮次观察；启动恢复只读取上一轮 `running` / `blocked` 任务并按 5.7 / 7.10 置失败，`queued` 任务不自动派发；旧任务由 lead 用 `task.status` / `task.list` 观察后重新派发或撤回。运行期记录不删除，worker 会话状态由注册表按自身启动规则复位。

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| MCP 工具面（`task.assign`） | `submit(task, meta)` | `async`（立即返回） | 任务已由工具面 `create_task` 建好；`submit` 只入队，立即返回 `TaskReceipt` |
| MCP 工具面（`task.cancel`） | `cancel(task_id, reason, meta)` | `async`（等待结果） | 撤回并结束 runtime、释放 worker；任务置 `cancelled` |
| MCP 工具面（`task.complete` 之后） | `release_agent(agent_id, meta)` | 通知 | 任务已是 `done`，读结果、写触发、投递、唤醒并释放占用 |
| 调度核心 → MCP 工具面 | `wake_task(task_id, view)` | 回调（通知） | 任务进入终态后唤醒 `task.wait` 等待者；工具面注册的进程内回调，不是 MCP 工具 |
| worker 适配器 | `on_round_finished(outcome)` | 回调 | 轮次结束；在事件循环线程同步处理，只做短调用 |
| worker 适配器 | `on_worker_idle(agent_id, idle_at)` | 回调 | 轮次结束、会话空闲；在事件循环线程同步处理 |
| worker 适配器 | `on_worker_lost(agent_id, reason, recoverable)` | 回调 | runtime 进程消失或会话丢失；报告是否仍可恢复 |
| worker 适配器 | `track_question(ask, task_id, agent_id, session_id, trace_id)` | 回调 | 权限 / 原生提问升级到 lead 或用户时登记镜像并写待决策触发 |
| worker 适配器 | `on_question_timeout(question_id)` | 回调 | 权限 / 原生提问超时后交接任务侧收尾 |
| 调度核心 → 任务账本 | `task`、`events`、`user_task`、`page`、`transition`、`result`、`append_lead_trigger`、`pending_lead_triggers`、`mark_lead_trigger_delivered` | 同步 | 读任务 / 用户任务 / 结果 / 事件；推进状态；写与投递 lead 触发；不调用 `create_task` 与 `attach_result` |
| 调度核心 → 注册表 | `get`、`page`、`register`、`occupy`、`release`、`mark_hibernated`、`mark_offline` | 同步 | 校验在册与 workspace、找同 profile / workspace 的空闲或休眠 worker、登记新 worker、占用 / 释放 / 置休眠 / 置离线；调用短 |
| 调度核心 → worker 适配器 | `open_worker(agent_id, profile, workspace, meta)`、`resume_worker(agent_id, session_id, profile, workspace, meta)`、`prompt(handle, text, meta, task_id, timeout_s)`、`stop_worker(handle, reason, meta)` | 异步 / 提交即返回 | 拉起、恢复、派活与结束 worker runtime；返回 `SessionHandle` / `PromptTicket` / `Ack`；调度核心不调用 `resolve` 与 `pending` |
| 调度核心 → lead 注入适配器 | `notify_lead(notice, meta)` | 异步等待回执 | 返回 `LeadDelivery`；`accepted` / `unavailable`，无忙碌冲突与处理确认 |
| 调度核心 → hub 配置 | `profiles()`、允许根目录、回收宽限 / 超时 / 重试参数 | 只读 | worker profile 由 hub 配置定义；调度核心不调用适配器读取 profile 目录 |
| 调度核心 → 审计日志 | `emit(AuditRecord)` | 单向投递 | 成功改变调度状态后一条；入队即返回，失败不回滚 |
| 定时器线程 → hub 事件循环 | `call_soon_threadsafe(on_timer, TimerEntry)` | 单向投递 | 定时器线程只报到期，不做业务判断 |

调度核心自身只依赖 `domain` 里的纯数据类型、`errors` 的错误类型、启动时注入的配置、注入的任务账本 / 注册表 / worker 适配器 / lead 注入适配器端口，以及审计日志端口。它**不** import `agent_hub.runtime`、`agent_hub.lead`、`agent_hub.mcp_server` 或具体 SQLite 实现，避免与「`hub/` 不得 import `runtime` / `lead` / `mcp_server`」的分层规则冲突；具体实现在装配层注入。它不反向调用 MCP 工具面：需要 lead 知道的通知一律经 lead 注入适配器的 `notify_lead` 投递；唯一反向调用是 `wake_task`，那是工具面注册给调度核心的单向回调，不是 MCP 工具。

## 3. 设计结构

图中的箭头表示数据流，标注的是流过去的数据；返回数据沿原边反向流动、只画一次。分区按调度核心的接口划分——`submit`、`dispatch`、`on_round_finished`、`on_worker_idle`、`on_worker_lost`、`track_question`、`on_question_timeout`、`cancel`、`release_agent` 各一个执行区；**公共流水线与共享资源不分区**：校验 `admit_dispatch`、失败补偿 `compensate_dispatch`、终态收尾 `finalize_terminal`、回收 `reclaim_worker`、启动恢复 `recover_on_startup`、lead 投递泵 `lead_delivery_pump`、队列推进 `queue_pump`、截止 / 轮次超时 `expire_task`、定时器 `timer_service` 与到期路由 `on_timer`、停止重试 `retry_stop`、触发去重 `trigger_guard`、队列 / 在飞 / 轮次 / 问题 / runtime 表、配置、注册表、任务账本、worker 适配器、lead 注入适配器、MCP 工具面与审计日志都画在区外。

```mermaid
flowchart TB
    MCP["MCP 工具面<br/>task.assign / task.cancel / task.complete 后 / wake_task"]
    WA["worker 适配器<br/>open_worker / resume_worker / prompt / stop_worker / 回调"]
    LI["lead 注入适配器<br/>notify_lead"]
    REG["注册表<br/>get / page / register / occupy / release / mark_hibernated / mark_offline"]
    LED["任务账本<br/>任务、用户任务、结果、lead_triggers"]
    CFG["hub 配置 + SchedulerConfig<br/>worker profiles / 允许根目录 / 超时与重试"]
    AUD["审计日志<br/>layer = sched / lead"]

    subgraph Z_SUB["submit 执行区"]
        SUB["submit<br/>校验并入队"]
    end
    subgraph Z_DIS["dispatch 执行区"]
        DISP["dispatch<br/>校验、占用或恢复、派发"]
    end
    subgraph Z_ORF["on_round_finished 执行区"]
        ORF["on_round_finished<br/>按 RoundOutcome 收尾"]
    end
    subgraph Z_IDLE["on_worker_idle 执行区"]
        IDLE["on_worker_idle<br/>记录空闲并评估回收"]
    end
    subgraph Z_LOST["on_worker_lost 执行区"]
        LOST["on_worker_lost<br/>休眠或离线并收尾任务"]
    end
    subgraph Z_TQ["track_question 执行区"]
        TQ["track_question<br/>登记待决策镜像"]
    end
    subgraph Z_QTO["on_question_timeout 执行区"]
        QTO["on_question_timeout<br/>置 blocked 并结束 runtime"]
    end
    subgraph Z_CAN["cancel 执行区"]
        CAN["cancel<br/>撤回、结束 runtime 并释放"]
    end
    subgraph Z_REL["release_agent 执行区"]
        REL["release_agent<br/>终态触发、释放与唤醒"]
    end

    ADM["admit_dispatch<br/>在册或 profile / 空闲 / 能力 / 一 worker 一任务 / workspace"]
    COMP["compensate_dispatch<br/>按已走步骤回滚"]
    FIN["finalize_terminal<br/>写触发、清理、唤醒、审计"]
    RECLAIM["reclaim_worker<br/>宽限到达且无新任务时停进程置休眠"]
    STOP["retry_stop<br/>重试结束被 blocked 任务占用的 runtime"]
    START["recover_on_startup<br/>启动恢复"]
    QP["queue_pump<br/>按 deadline 推进队列"]
    EXP["expire_task<br/>截止与轮次超时收尾"]
    PUMP["lead_delivery_pump<br/>按 seq 投递 LeadNotice"]
    QINDEX["queue_index<br/>按 (deadline, task_id) 排序"]
    INF["inflight_table / round_watch / question_index / runtime_table<br/>含 handle 与回收预留"]
    TERM["trigger_guard<br/>终态与待决策去重"]
    TIMER["timer_service<br/>DEADLINE / ROUND_TIMEOUT / DISPATCH_RETRY / RECLAIM / STOP_RETRY / LEAD_RETRY"]
    ONT["on_timer<br/>按 TimerKind 路由"]

    MCP --"Task + RequestMeta"--> SUB
    MCP --"TaskId + reason + RequestMeta"--> CAN
    MCP --"AgentId + RequestMeta"--> REL
    WA --"RoundOutcome"--> ORF
    WA --"AgentId + idle_at"--> IDLE
    WA --"AgentId + reason + recoverable"--> LOST
    WA --"ask + task_id + agent_id + session_id + trace_id"--> TQ
    WA --"QuestionId"--> QTO
    WA --"SessionHandle / PromptTicket / Ack"--> DISP
    WA --"Ack"--> QTO
    WA --"Ack"--> STOP
    WA --"Ack"--> CAN
    WA --"Ack"--> RECLAIM
    LI --"LeadDelivery"--> PUMP
    REG --"AgentDescriptor / AgentPage / Ack / bool"--> ADM
    REG --"AgentDescriptor / AgentPage / Ack"--> DISP
    REG --"AgentDescriptor / Ack"--> IDLE
    REG --"AgentDescriptor / Ack"--> LOST
    REG --"AgentDescriptor / Ack"--> CAN
    REG --"AgentDescriptor / Ack"--> REL
    REG --"AgentDescriptor / Ack"--> RECLAIM
    REG --"AgentDescriptor / Ack"--> QTO
    REG --"AgentDescriptor / Ack"--> STOP
    LED --"Task / UserTask / TaskResult / TaskEvent / LeadTrigger"--> DISP
    LED --"Task / UserTask / TaskResult"--> REL
    LED --"Task / UserTask / TaskEvent"--> ORF
    LED --"Task / UserTask"--> LOST
    LED --"Task / UserTask"--> TQ
    LED --"Task / UserTask"--> QTO
    LED --"Task / UserTask"--> CAN
    LED --"Task / UserTask / TaskResult / TaskEvent / LeadTrigger"--> FIN
    LED --"Task / UserTask / TaskResult / LeadTrigger"--> PUMP
    LED --"Task / UserTask"--> START
    CFG --"profiles / 允许根目录"--> ADM
    CFG --"超时、重试、配额"--> SUB
    CFG --"超时、重试、配额"--> DISP
    CFG --"超时、重试、配额"--> QP
    CFG --"超时、重试、配额"--> TIMER
    CFG --"回收宽限与退避"--> RECLAIM
    CFG --"停止退避"--> STOP
    CFG --"投递退避"--> PUMP

    SUB --"QueueEntry"--> QINDEX
    SUB --"arm(DEADLINE)"--> TIMER
    SUB --"排 queue_pump"--> QP
    SUB --"AuditRecord(sched.submit)"--> AUD

    QINDEX --"到期 QueueEntry"--> QP
    QP --"dispatch(task_id, meta)"--> DISP
    QP --"arm(DISPATCH_RETRY)"--> TIMER
    QP --"AuditRecord(sched.requeue)"--> AUD

    DISP --> ADM
    DISP --"get / page / register / occupy"--> REG
    DISP --"open_worker / resume_worker / prompt / stop_worker"--> WA
    DISP --"task / transition / events"--> LED
    DISP --"InflightRecord / phase / handle"--> INF
    DISP --"arm(DEADLINE / ROUND_TIMEOUT / RECLAIM)"--> TIMER
    DISP --"失败步骤 + 原因"--> COMP
    DISP --"AuditRecord(sched.dispatch)"--> AUD

    COMP --"release / mark_hibernated"--> REG
    COMP --"stop_worker"--> WA
    COMP --"requeue(QueueEntry)"--> QINDEX
    COMP --"不可重试或耗尽"--> FIN
    COMP --"AuditRecord(sched.requeue)"--> AUD

    ORF --"RoundOutcome"--> INF
    ORF --"transition / task"--> LED
    ORF --"release"--> REG
    ORF --"arm(RECLAIM) / disarm"--> TIMER
    ORF --"失败路径"--> FIN
    ORF --"AuditRecord(sched.round)"--> AUD

    IDLE --"get / 记录 idle"--> REG
    IDLE --"idle_at / ReclaimWatch"--> INF
    IDLE --"arm(RECLAIM)"--> TIMER
    IDLE --"无新任务且宽限到达"--> RECLAIM
    IDLE --"AuditRecord(sched.idle)"--> AUD

    RECLAIM --"get / mark_hibernated"--> REG
    RECLAIM --"stop_worker(handle, hibernate)"--> WA
    RECLAIM --"runtime_table / 回收预留"--> INF
    RECLAIM --"arm(RECLAIM 重试)"--> TIMER
    RECLAIM --"AuditRecord(sched.hibernate)"--> AUD

    STOP --"get / mark_hibernated"--> REG
    STOP --"stop_worker(handle, permission_timeout)"--> WA
    STOP --"arm(STOP_RETRY 重试)"--> TIMER
    STOP --"AuditRecord(sched.hibernate)"--> AUD

    LOST --"get / mark_hibernated / mark_offline / release"--> REG
    LOST --"task / transition"--> LED
    LOST --"清理轮次 / 问题 / handle"--> INF
    LOST --"清理回收状态 / disarm"--> TIMER
    LOST --"活动任务失败"--> FIN
    LOST --"AuditRecord(sched.offline / sched.hibernate)"--> AUD

    TQ --"QuestionWatch"--> INF
    TQ --"task / user_task / append_lead_trigger"--> LED
    TQ --"检查待决策去重"--> TERM
    TQ --"排 lead 投递泵"--> PUMP
    TQ --"AuditRecord(sched.question)"--> AUD

    QTO --"take / close QuestionWatch"--> INF
    QTO --"task / transition"--> LED
    QTO --"stop_worker(handle, permission_timeout)"--> WA
    QTO --"mark_hibernated / 保留占用"--> REG
    QTO --"arm(STOP_RETRY) / disarm(ROUND_TIMEOUT)"--> TIMER
    QTO --"AuditRecord(sched.block)"--> AUD

    CAN --"remove(QueueEntry)"--> QINDEX
    CAN --"task / transition"--> LED
    CAN --"stop_worker(handle, cancel)"--> WA
    CAN --"release / mark_hibernated"--> REG
    CAN --"清理轮次 / 问题 / handle / 回收预留"--> INF
    CAN --"arm(RECLAIM) / disarm"--> TIMER
    CAN --"终态收尾"--> FIN

    REL --"get / release / mark_hibernated"--> REG
    REL --"task / result"--> LED
    REL --"arm(RECLAIM)"--> TIMER
    REL --"清理轮次 / 问题"--> INF
    REL --"终态收尾"--> FIN

    FIN --"append_lead_trigger / user_task / task / events"--> LED
    FIN --"检查终态触发去重"--> TERM
    FIN --"清理表与 disarm"--> INF
    FIN --"disarm"--> TIMER
    FIN --"唤醒 task.wait"--> MCP
    FIN --"排 lead 投递泵"--> PUMP
    FIN --"AuditRecord(sched.fail / sched.cancel / sched.release)"--> AUD

    PUMP --"pending_lead_triggers / user_task / task / result / events / mark_lead_trigger_delivered"--> LED
    PUMP --"notify_lead(LeadNotice, meta)"--> LI
    PUMP --"arm(LEAD_RETRY)"--> TIMER
    PUMP --"AuditRecord(layer=lead, lead.trigger.write)"--> AUD

    START --"page(running / blocked) / transition / append_lead_trigger"--> LED
    START --"排 lead 投递泵"--> PUMP
    START --"AuditRecord(sched.recover)"--> AUD

    TIMER --"TimerEntry"--> ONT
    ONT --"DEADLINE / ROUND_TIMEOUT"--> EXP
    ONT --"DISPATCH_RETRY"--> QP
    ONT --"RECLAIM"--> RECLAIM
    ONT --"STOP_RETRY"--> STOP
    ONT --"LEAD_RETRY"--> PUMP
    EXP --"task / transition"--> LED
    EXP --"stop_worker(handle, timeout)"--> WA
    EXP --"release / mark_hibernated"--> REG
    EXP --"终态收尾"--> FIN
    EXP --"清理轮次 / 问题 / handle"--> INF
    EXP --"AuditRecord(sched.timeout)"--> AUD
```

函数清单：

| 函数 / 元素 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `submit` | 校验已建任务并放进队列，排一次队列推进 | `Task`、`RequestMeta` | `TaskReceipt` |
| `dispatch` | 取队、校验、占用、按需恢复或新建 worker、发轮次、进入 `running` | `TaskId`、`RequestMeta` | `DispatchOutcome` |
| `admit_dispatch` | 在册或 profile、空闲、能力、一个 worker 一个任务、workspace 校验与拒绝原因 | `TaskSpec`、`AgentDescriptor` 或 `WorkerProfile`、配置 | 通过或 `DispatchFailure` |
| `compensate_dispatch` | 按已走步骤结束新 runtime、释放占用、回队、写退避或触发终态收尾 | `InflightRecord`、`DispatchFailure` | 队列项或终态 |
| `on_round_finished` | 轮次结束后的去留判定 | `RoundOutcome` | 无（同步处理） |
| `on_worker_idle` | 记录空闲并评估回收宽限 | `AgentId`、`Timestamp` | 无（同步处理） |
| `on_worker_lost` | worker 置休眠或离线，活动任务置失败并触发 lead | `AgentId`、`reason`、`recoverable` | 无（同步处理） |
| `track_question` | 登记问题镜像，写一条 `awaiting_decision` 触发 | `PermissionAsk` 或 `QuestionAsk`、`TaskId`、`AgentId`、`SessionId`、`TraceId` | 无 |
| `on_question_timeout` | 待决策超时后把任务置 `blocked` 并请求结束 worker | `QuestionId` | 无（同步处理） |
| `cancel` | 撤回任务并清队列、轮次、占用、定时器与问题镜像 | `TaskId`、`reason`、`RequestMeta` | `Ack` |
| `release_agent` | `task.complete` 后读结果、释放、写触发、投递与唤醒 | `AgentId`、`RequestMeta` 或 `None` | 无（同步处理） |
| `finalize_terminal` | 终态后统一收尾：写 lead 触发、排投递、清表、`wake_task`、审计 | `TaskId`、`LeadTriggerKind`、`cause`、`RequestMeta` | 无 |
| `reclaim_worker` | 宽限到达且无新任务时停进程并 `mark_hibernated` | `AgentId` | 无（异步收尾） |
| `retry_stop` | 重试结束被 `blocked` 任务占用的 runtime | `AgentId`、`QuestionId` 或任务号 | 无（异步收尾） |
| `recover_on_startup` | 启动时把活动任务置失败并保留待投递触发 | `RequestMeta` 或 `None` | `StartupReport` |
| `queue_pump` | 按 `(deadline, task_id)` 扫描到期条目并排 `dispatch` | 无 | 无 |
| `expire_task` | 截止时间与轮次超时的统一收尾 | `TaskId` 或 `RoundWatch` | 状态迁移 |
| `lead_delivery_pump` | 按 `seq` 取未投递 lead 触发并调 lead 注入适配器投递 | 无 | 无 |
| `on_timer` | 按 `TimerKind` 路由到期动作，校验代次 | `TimerEntry` | 无 |
| `trigger_guard` | 终态与待决策触发的去重检查 | `TaskId` 或 `QuestionId` | 是否已写 |
| `queue_index` | 全局按 `(deadline, task_id)` 排序的队列 | `QueueEntry` | 队首或移除结果 |
| `inflight_table` / `round_watch` / `question_index` / `runtime_table` | 在飞派发、运行轮次、问题镜像、handle 与回收预留 | `TaskId` / `QuestionId` / `AgentId` | 对应内部记录 |
| `timer_service` | 单定时器线程 + 堆 + 条件变量 | 到期时刻、`TimerKind` | `TimerEntry` |
| `SchedulerConfig` | 超时、重试、配额与回收宽限 | 配置与默认值 | 只读配置 |
| `AgentId 分配器` | 为新 worker 分配未占用的在册名 | 注册表既有名字 | 新的 `AgentId` |

调用规则（设计约束）：

- **所有状态变更只走本图节点**：`queue_index`、`inflight_table`、`round_watch`、`question_index`、`runtime_table`、`agent_reserve`、`trigger_guard` 不得被绕过函数直接改写；`timer_service` 的堆只由 `arm` / `disarm` 改。
- **公共流水线不跳过**：`dispatch` 的两条路径都先经 `admit_dispatch` 校验，再 `occupy`；不允许「先占再校验」，也不允许只依赖 `occupy` 返回值代替校验。
- **失败补偿只有一个出口**：任何在 `open_worker` / `resume_worker` / `occupy` 之后失败的步骤都必须经 `compensate_dispatch`，由它统一决定「结束新 runtime、释放到什么程度、任务回 `queued` 还是终态收尾」。
- **回收前先预留**：`reclaim_worker` 在调用 `stop_worker` 前给 `agent_reserve` 写回收预留，派发与 profile 选择必须跳过被预留的 worker；回收成功后清预留并 `mark_hibernated`，停止失败则清预留并按退避重试。
- **账本状态只在三个动作里写**：派发成功写 `transition(running)`，收尾写 `transition(failed / blocked / cancelled)`，完成由 MCP 工具面 `attach_result` 写。调度核心不直接改 `Task.state`。
- **定时器线程不碰业务状态**：它只维护堆与条件变量，到点用 `call_soon_threadsafe` 把 `TimerEntry` 交回事件循环；`on_timer` 在事件循环线程执行。
- **回调在事件循环线程同步处理**：`on_round_finished`、`on_worker_idle`、`on_worker_lost`、`track_question`、`on_question_timeout` 由 worker 适配器在 hub 事件循环里调用，函数体只做去重、账本 / 注册表 / 定时器短调用，不 `await`、不 `sleep`；需要异步 `stop_worker` 时先同步完成可立即决定的状态迁移，再把异步收尾作为事件循环任务提交；如果调用者不是事件循环线程，先把回调闭包用 `call_soon_threadsafe` 排回事件循环，不在原线程写账本。
- **`submit` / `dispatch` / `cancel` 是异步入口**：由事件循环上的调用方 `await`；`release_agent` 是同步入口，必须在事件循环线程执行。

## 4. 运行时的数据结构

本节的数据结构均为调度核心内部结构，不跨进程、不持久化；对外类型与枚举沿用 [top_design.md](../top_design.md) 第 3–5 节。

### 4.1 SchedulerConfig

调度核心的只读配置，来自 hub 配置与默认值；运行期不重载。worker profile 目录与允许根目录也由 hub 配置注入。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `queue_capacity` | `int` | 队列项总数上限 | `1024` |
| `max_dispatch_tries` | `int` | 同一任务进入 `running` 前的派发重试上限 | `5` |
| `backoff_base_s` | `int` | 派发 / 停止重试退避基数秒 | `1` |
| `backoff_max_s` | `int` | 派发 / 停止重试退避封顶秒 | `30` |
| `prompt_submit_timeout_s` | `int` | 等待 worker 适配器受理单次 `prompt` 的上限（与适配器同名配置一致） | `10` |
| `stop_timeout_s` | `int` | 等待 `stop_worker` 回执的上限（与适配器 / 进程管理同名配置一致） | `5` |
| `turn_timeout_s` | `int` | 单轮次最长执行时间，作为 `prompt` 的轮次超时建议（与适配器同名配置一致） | `1800` |
| `hibernate_grace_s` | `int` | 任务释放后到回收 worker runtime 的休眠宽限秒数 | `30` |
| `max_inflight_dispatch` | `int` | 同时在飞的派发上限 | `64` |
| `max_question_watches` | `int` | 未关闭问题镜像的告警阈值；超过只记日志，不拒绝登记 | `256` |
| `lead_retry_base_s` | `int` | lead 投递 `unavailable` 退避基数秒 | `1` |
| `lead_retry_max_s` | `int` | lead 投递 `unavailable` 退避封顶秒 | `30` |
| `shutdown_drain_s` | `int` | hub 关闭时等在飞派发收尾的秒数 | `5` |

### 4.2 QueueEntry

队列里的一条，代表任务账本里一个 `queued` 任务在调度核心侧的索引；它不复制任务正文。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 任务号，队列主键 | 无 |
| `worker` | `str` | lead 点名的在册 worker 名或 hub 配置的 worker profile 名，保留原样 | 无 |
| `workspace` | `WorkspacePath` | 任务 workspace，用于派发时校验允许根目录与会话绑定 | 无 |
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
| `agent_id` | `AgentId \| None` | 目标 worker；profile 新建路径在分配后填 | `None` |
| `session_id` | `SessionId \| None` | 目标会话号；在册路径取描述符，恢复 / 新建路径取 `SessionHandle` | `None` |
| `target_kind` | `str` | `worker` / `profile`，用于补偿与审计 | 无 |
| `phase` | `str` | `admitted` / `session_ready` / `occupied` / `prompted` / `running` | 无 |
| `newly_created` | `bool` | 本次是否通过 `open_worker` 新建了 runtime | `False` |
| `newly_registered` | `bool` | 本次是否新登记了注册表行 | `False` |
| `resumed` | `bool` | 本次是否通过 `resume_worker` 恢复了休眠会话 | `False` |
| `dispatch_tries` | `int` | 本次出队前的重试次数，回滚时写回 | `0` |
| `trace_id` | `TraceId` | 本次派发的追踪号 | 无 |
| `admitted_at` | `Timestamp` | 开始派发的时间 | 无 |
| `cancel_requested` | `bool` | 外部撤回时置位，步骤间检查 | `False` |

### 4.4 RoundWatch

一个已经进入 `running` 的轮次的观察记录，负责超时与去重。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 所属任务 | 无 |
| `agent_id` | `AgentId` | 正在跑的 worker | 无 |
| `session_id` | `SessionId` | 轮次所在会话 | 无 |
| `round_id` | `RoundId` | 轮次号，回调去重用 | 无 |
| `trace_id` | `TraceId` | 本次轮次的追踪号 | 无 |
| `prompt_at` | `Timestamp` | 发出 `prompt` 的时间 | 无 |
| `deadline_at` | `Timestamp` | 任务截止时间 | 无 |
| `round_deadline_at` | `Timestamp` | 本轮次截止时间，取 `PromptTicket.deadline_at` | 无 |
| `cancel_requested` | `bool` | 调度核心已发起结束 runtime 时置位，用于区分取消来源 | `False` |
| `last_stop_reason` | `StopReason \| None` | 最近一次轮次结束原因 | `None` |

### 4.5 QuestionWatch

`question_id` 到任务的镜像，只用于待决策触发去重与超时后任务置 `blocked`；`ask.pending` 与 `ask.answer` 的真正数据源是 worker 适配器共享的待决策层。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 问题号 | 无 |
| `task_id` | `TaskId` | 关联任务 | 无 |
| `agent_id` | `AgentId` | 发起请求的 worker | 无 |
| `session_id` | `SessionId` | 会话，超时后由调度核心请求 adapter 结束 runtime | 无 |
| `ask` | `PermissionAsk \| QuestionAsk` | 问题快照，组待决策触发时取摘要 | 无 |
| `expires_at` | `Timestamp` | 问题到期时间，由 worker 适配器待决策层判定并回调 | 无 |
| `trace_id` | `TraceId` | 升级时的追踪号 | 无 |
| `trigger_seq` | `Seq \| None` | 已写的 `awaiting_decision` 触发序号；`None` 表示尚未写 | `None` |
| `closed_at` | `Timestamp \| None` | 关闭时间；`None` 表示未关闭 | `None` |
| `outcome` | `str \| None` | `timeout` / `cancelled` / `terminal`；`None` 表示未关闭 | `None` |

### 4.6 WorkerRuntimeState

调度核心为每个在当前进程运行过 runtime 的 worker 保存的句柄与回收状态；键为 `AgentId`，随进程消失。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 所属 worker | 无 |
| `handle` | `SessionHandle \| None` | 当前 runtime 的适配器句柄；进程结束或丢失后清空 | `None` |
| `idle_at` | `Timestamp \| None` | 最近一次 `on_worker_idle` 报告的空闲时间 | `None` |
| `reclaim_grace_at` | `Timestamp \| None` | 回收宽限到期时间；没有待回收时为空 | `None` |
| `reclaim_attempts` | `int` | 回收 `stop_worker` 连续失败次数，用于退避 | `0` |
| `stop_attempts` | `int` | 被 `blocked` 任务占用时停止重试次数 | `0` |

回收预留不放在本表，统一由 `agent_reserve` 的 `"reclaim"` 哨兵表达；派发与 profile 选择都跳过被预留的 worker。

### 4.7 TimerEntry 与 TimerKind

定时器堆里的一项。`due_at` 用单调时钟，避免系统时间跳变把超时提前或推后。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `due_at` | `float` | 到期的单调时钟秒 | 无 |
| `seq` | `int` | 同一时刻的决胜序号，按 arm 顺序 | 无 |
| `kind` | `str` | 见下方 `TimerKind` | 无 |
| `task_id` | `TaskId \| None` | 关联任务 | `None` |
| `agent_id` | `AgentId \| None` | 关联 worker（回收 / 停止重试） | `None` |
| `question_id` | `QuestionId \| None` | 停止重试用 | `None` |
| `round_id` | `RoundId \| None` | 轮次超时用 | `None` |
| `generation` | `int` | 代次，重新 arm 后旧项作废 | `0` |
| `active` | `bool` | 是否仍有效；懒删除用 | `True` |

`TimerKind` 取值：

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `DEADLINE` | `str` | 任务截止时间到期 | `"deadline"` |
| `ROUND_TIMEOUT` | `str` | 轮次执行超时 | `"round_timeout"` |
| `DISPATCH_RETRY` | `str` | 派发失败后的退避到点 | `"dispatch_retry"` |
| `RECLAIM` | `str` | worker 回收宽限到点或回收失败后的重试 | `"reclaim"` |
| `STOP_RETRY` | `str` | 被 `blocked` 任务占用的 worker 结束 runtime 失败后的重试 | `"stop_retry"` |
| `LEAD_RETRY` | `str` | lead 投递 `unavailable` 后的退避到点 | `"lead_retry"` |

### 4.8 TriggerGuard

本进程内对 lead 触发写入的去重标记；只在调度核心的单个运行期内有效，随进程消失。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `terminal_triggered` | `set[TaskId]` | 已写终态 lead 触发的任务号 | 空集 |
| `question_triggered` | `set[QuestionId]` | 已写 `awaiting_decision` 触发的问题号 | 空集 |

### 4.9 LeadDeliveryState

lead 投递泵的运行状态；只记投递进度与退避，不保存消息副本。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `running` | `bool` | 投递泵是否正在运行，保证单飞 | `False` |
| `need_again` | `bool` | 运行期间又有新触发，本轮结束后再跑一次 | `False` |
| `current_seq` | `Seq \| None` | 当前正在投递的触发序号 | `None` |
| `attempts` | `int` | 当前触发连续 `unavailable` 次数 | `0` |
| `next_retry_at` | `Timestamp \| None` | 下次可重试时间 | `None` |

### 4.10 AgentId 分配器

为 `open_worker` 新建的 worker 分配在册名；不按 profile 名生成实例名，也不使用实例规则。分配前查注册表，跳过任何既有 `agent_id`（含 `offline` 行），避免覆盖历史行。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `next_seq` | `int` | 进程内单调递增序号 | `1` |
| `prefix` | `str` | 在册名前缀，默认 `w-` | `"w-"` |
| `reserved` | `set[AgentId]` | 已分配但尚未完成登记的名单，避免并发重名 | 空集 |

## 5. 存储/状态/协议契约

### 5.1 内存形态与生命周期

- **形态**：调度核心只有内存状态——`queue_index`（按 `(deadline, task_id)` 排序的队列）、`inflight_table`（`task_id → InflightRecord`）、`agent_reserve`（`AgentId → TaskId` 或 `"reclaim"` 哨兵）、`round_watch`（`task_id → RoundWatch`）、`question_index`（`question_id → QuestionWatch`）、`runtime_table`（`AgentId → WorkerRuntimeState`）、`trigger_guard`、`lead_delivery_state`、`timer_service` 的堆，以及只读的 `SchedulerConfig`。没有 SQLite、没有文件、没有缓存副本。
- **为什么不在账本里**：队列位置、重试次数、轮次号、handle 与定时器都是进程内的调度事实；进程一死，它们要么失效（handle、轮次号），要么可丢弃（队列与队列推进）。任务账本只存任务的权威状态，注册表只存 worker 当前快照，调度核心只存「怎么把它送到 worker 手里」。
- **生命周期**：hub 启动 → 读配置 → 建空表 → 启动恢复 → 运行期 `submit` / `dispatch` / 回调 / 定时器 → 关闭时停止定时器线程并清空内存。没有单独的 `close()` 接口，关闭由装配层协调。
- **条目的生灭**：`queue_index` 条目在 `submit` 时创建，在出队进入 `running`、取消、终态或放弃时删除；`InflightRecord` 从出队到进入 `running` 存在，失败回滚或成功后转为 `RoundWatch`；`RoundWatch` 在进入 `running` 时创建，在 `done` / `failed` / `cancelled` / `blocked` 时删除；`QuestionWatch` 在 `track_question` 时创建，在应答超时回调、取消、任务终态或 worker 丢失时关闭；`WorkerRuntimeState.handle` 在 `open_worker` / `resume_worker` 成功后写入，在 `stop_worker` 成功或 `on_worker_lost` 后清空；`TimerEntry` 懒删除，`generation` 不匹配即作废。
- **启动语义**：新进程里所有内存表为空；不重建上一轮的队列与轮次观察，不自动派发 `queued` 任务，不自动恢复或重新附加 runtime 进程；启动恢复只通过任务账本既有接口把 `running` / `blocked` 任务置失败，并等待插件可用后继续投递未投递触发。注册表把有 `session_id` 的 worker 复位为 `idle` + `hibernated`。

### 5.2 队列、在飞表与定时器表

`queue_index` 的逻辑结构：

| 结构 | 键 | 值 | 一致性规则 |
| --- | --- | --- | --- |
| `entries` | `TaskId` | `QueueEntry` | 每个 `TaskId` 至多一条；只收录账本 `queued` 的任务 |
| `deadline_heap` | `(deadline, task_id)` | 无 | 全局按 `(deadline, task_id)` 升序；同一截止时间按 `task_id` 升序（FIFO）；不按 worker 分桶 |
| `by_worker`（排障视图） | `str` | `tuple[TaskId, ...]` | 仅用于测试与排障只读视图，不参与取队顺序 |

队列不区分「在册 worker 名」与「profile 名」：`QueueEntry.worker` 保留 lead 点名原值，派发时先查注册表判断在不在册，未在册再按 hub 配置的 worker profile 解释；同名既是在册 worker 名又是 profile 名时以在册为准，不回落 profile。

`inflight_table`、`agent_reserve`、`round_watch`、`question_index` 与 `runtime_table`：

| 结构 | 键 | 值 | 一致性规则 |
| --- | --- | --- | --- |
| `inflight_table` | `TaskId` | `InflightRecord` | 一个任务至多一条在飞记录；`phase` 进入 `occupied` 前必须已设置 `agent_reserve`；进入 `running` 后转 `RoundWatch` 并删除 |
| `agent_reserve` | `AgentId` | `TaskId` 或 `"reclaim"` | 同一 worker 同时只有一个派发在飞或一次回收在途；占用被释放或回滚时清 |
| `round_watch` | `TaskId` | `RoundWatch` | 只对账本 `running` 的任务存在；`done` / `failed` / `cancelled` / `blocked` 时删除 |
| `question_index` | `QuestionId` | `QuestionWatch` | 同一 `question_id` 重复登记按首次内容处理；关闭后保留到完成清理 |
| `runtime_table` | `AgentId` | `WorkerRuntimeState` | handle 只对当前进程内已启动 / 恢复且未结束的 runtime 存在；`hibernated=true` 或 `offline` 的行不应有 handle |

`timer_service`：

| 结构 | 键 | 值 | 一致性规则 |
| --- | --- | --- | --- |
| `heap` | `(due_at, seq)` | `TimerEntry` | 只有定时器线程弹出；`generation` 变化后旧项跳过 |
| `armed` | `(kind, task_id, agent_id, round_id, question_id)` | `generation` | 同一逻辑定时器重复 arm 时递增代次，旧项作废 |
| `cv` | — | 条件变量 | `arm` / `disarm` / `close` 都要 `notify`，让线程重算等待时长 |

几张表之间的硬约束：

- **队列与账本**：`queue_index.entries` 里的每个任务，账本状态必须是 `queued`；进入 `running`、终态或取消后队列项必须删除。两者不一致时以账本为准，调度核心不做后台巡检修复。
- **在飞与占用**：`inflight_table` 的记录在 `phase` 进入 `occupied` 前必须已设置 `agent_reserve`；释放占用或回滚时两者一起清。
- **运行与定时器**：每个 `round_watch` 至少有一个有效定时器（`ROUND_TIMEOUT` 或 `DEADLINE`）；每个 `queued` 条目有一个 `DEADLINE`（以及有退避时的 `DISPATCH_RETRY`）；每个 `blocked` 任务有一个 `DEADLINE`。
- **休眠与 handle**：`hibernated=true` 的 worker 行表示 runtime 已结束；当前进程的 `runtime_table` 不应保留其 handle。`handle` 存在时 worker 行通常是 `idle` / `busy` 且 `hibernated=false`；`blocked` 任务结束 runtime 后允许 `busy` + `hibernated=true` 且没有 handle。
- **回收与占用**：`agent_reserve` 出现 `"reclaim"` 时，注册表行仍是 `idle`、`hibernated=false`；派发校验与 profile 选择都必须跳过它，直到回收成功或失败清理预留。

### 5.3 调度相位与硬约束

调度核心内部用「相位」描述一次派发走到哪，它**不是** `TaskState`，只是补偿与并发的依据；对外状态仍以任务账本为准。

| 相位 | 持有的资源 | 允许的下一相位 | 触发者 | 对应账本状态 |
| --- | --- | --- | --- | --- |
| `QUEUED` | 队列项、`DEADLINE` 定时器 | `ADMITTED`、`CANCELLED`、`FAILED` | `submit` / `dispatch` / `cancel` / 截止到期 | `queued` |
| `ADMITTED` | 队列项已出队、`agent_reserve`、派发记录 | `SESSION_READY`（需要恢复或新建）、`OCCUPIED`（在册且运行中）、`QUEUED`、`FAILED` | 校验通过 / 失败 | `queued` |
| `SESSION_READY` | 新 runtime handle（或已登记的新行） | `OCCUPIED`、`QUEUED`、`FAILED` | `open_worker` / `resume_worker` 成功，或失败回滚 | `queued` |
| `OCCUPIED` | 注册表占用、handle | `PROMPTED`、`QUEUED`、`FAILED` | `prompt` 成功或失败 | `queued` |
| `PROMPTED` | 已发出轮次 | `RUNNING`、`QUEUED`、`FAILED` | `transition(running)` 成功或失败 | `queued` |
| `RUNNING` | `RoundWatch`、`ROUND_TIMEOUT`、`DEADLINE` | `BLOCKED`、`DONE`、`FAILED`、`CANCELLED` | 轮次结束 / 待决策超时 / 截止与轮次超时 / 撤回 / `task.complete` | `running` |
| `BLOCKED` | 注册表占用、`DEADLINE`，runtime 通常已结束并 `hibernated=true` | `DONE`、`FAILED`、`CANCELLED` | 待决策超时后等待 / 截止到期 / worker 丢失 / 撤回 | `blocked` |
| 终态 | 无 | — | — | `done` / `failed` / `cancelled` |

派发路径的相位序列：在册且运行中的 worker 为 `ADMITTED → OCCUPIED → PROMPTED → RUNNING`；命中休眠 worker 为 `ADMITTED → SESSION_READY → OCCUPIED → PROMPTED → RUNNING`；profile 新建 worker 为 `ADMITTED → SESSION_READY → OCCUPIED → PROMPTED → RUNNING`。相位只用于补偿定位与并发判定，取值不要求单调。

硬约束：

- **C1 的落点**：调度核心不判断终态；它调用 `transition`，由任务账本拒绝「终态到任何状态」。调度核心看到 `conflict` 就停止补偿并记录，不重试同一迁移。
- **C2 的落点**：`agent_reserve` 防本地并发与回收碰撞，注册表 `occupy` 防跨部件竞争，任务账本 `ux_tasks_active_assignee` 兜最后一道。三者都通过，才算占用成功。
- **不允许半占用**：`occupy` 成功之后的任何失败路径都必须调 `release`；`occupy` 失败则不调 `release`（避免误清别人刚拿到的占用），但必须清掉自己的 `agent_reserve`。`InflightRecord.phase` 是补偿的唯一依据。
- **不允许卡在 `running` / `blocked`**：进入 `running` 时同时 arm `ROUND_TIMEOUT` 与 `DEADLINE`；`end_turn` 解除 `ROUND_TIMEOUT`、保留 `DEADLINE`；`blocked` 保留 `DEADLINE`。任何 `running` / `blocked` 任务至少有一个有效定时器或一个待处理回调。
- **一个任务一个在飞**：`inflight_table` 的 `task_id` 唯一；重复 `dispatch` 返回 `queued`（`reason = inflight`），不重复发 `prompt`。
- **一个 worker 一个任务**：`agent_reserve` 与注册表 `occupy` 同时守住；profile 新建路径在 `register` 后、`prompt` 前完成 `occupy`。
- **workspace 绑定**：点名的在册 worker 必须与任务的 `workspace` 相同；profile 只复用同 profile、同 workspace 的空闲 / 休眠 worker；不同 workspace 必须新建 worker。
- **新建 runtime 未被使用时的清理**：`open_worker` 返回后、`register` 之前如果任务已经终态或撤回，调度核心调 worker 适配器 `stop_worker` 清理新 runtime，不写注册表；已经登记且处于空闲的 worker 不因派发失败而删除，按回收策略置休眠，可被后续同 profile、同 workspace 任务复用。
- **回收占用**：`reclaim_worker` 调用 `stop_worker` 前必须写入 `"reclaim"` 预留；回收成功后才 `mark_hibernated` 并清预留；失败清预留并按退避重试；新任务占用该 worker 时回收取消。
- **终态触发唯一**：终态收尾经 `trigger_guard.terminal_triggered` 去重，同一任务在一次运行期只写一条终态 lead 触发；`awaiting_decision` 按 `question_id` 去重，同一问题只写一条。

### 5.4 时间、标识与重试口径

- **两套时钟**：任务截止时间用墙钟（ISO 8601 UTC 毫秒字符串，来自 `TaskSpec.deadline`）；定时器堆用单调时钟（`time.monotonic()`）。arm 时把「截止时间 − 当前 UTC」换算成单调时长；系统时间跳变不会提前或推后已 arm 的超时。
- **排序键**：`(deadline, task_id)`。`deadline` 是固定格式的 UTC 字符串，字典序即时间序；同一截止时间按 `task_id` 升序，等价于按创建顺序 FIFO。不引入优先级字段，lead 的紧急程度用截止时间表达；队列是全局单队列，不按 worker 分桶。
- **标识**：`round_id` 由 worker 适配器在 `PromptTicket` 中返回，格式与生成归适配器；调度核心按原值比对，迟到回调靠它丢弃。`TimerEntry.seq` 是调度核心内单调递增整数；`trace_id` 由调用方传入，回调缺失时由调度核心按入口生成仅用于本次审计的值。
- **重试计数**：`QueueEntry.dispatch_tries` 是派发重试计数，只在内存，不写任务账本 `attempts`；进入 `running` 前的每次可重试失败加一，成功进入 `running` 后随队列项删除。`Task.attempts` 是任务账本里「进入 `running` 的次数」，调度核心不改写它。
- **退避**：同一任务第 n 次可重试失败后的等待为 `min(backoff_base_s × 2^(n-1), backoff_max_s)`；退避期间 `QueueEntry.next_attempt_at` 生效，队列推进跳过未到期条目；到期由 `DISPATCH_RETRY` 唤醒。回收 `stop_worker` 失败与 `blocked` 任务 `stop_worker` 失败使用同一退避基数与封顶；lead 投递 `unavailable` 使用 `lead_retry_base_s` 到 `lead_retry_max_s`，同样按连续失败次数增长。
- **回收宽限**：worker 被释放（任务完成 / 失败 / 撤回后没有新任务）且 runtime 仍在运行时，调度核心开始计算 `hibernate_grace_s` 宽限；宽限到达且没有新任务占用时调用 `stop_worker(handle, "hibernate", meta)`，成功后 `mark_hibernated`。回收宽限从占用释放时开始，`on_worker_idle` 只确认 SDK 轮次已空闲；宽限先到也会回收（宽限超时语义）。新任务占用后回收取消。
- **幂等键**：`submit` 按 `task_id` 幂等；`release_agent` 按 `agent_id` 幂等；`on_round_finished` 按 `round_id` 去重；`track_question` / `on_question_timeout` 按 `question_id` 去重；`cancel` 对已终态返回 `conflict`，由 MCP 工具面的 `client_request_id` 覆盖请求重试。
- **启动不恢复内存**：内存重试计数、退避时间、轮次号、handle 与投递进度都不持久化；新进程从空表开始，不自动重派库里旧 `queued` 任务，不自动 resume worker。
- **未投递触发继续投递**：上一运行留下的未投递 `lead_triggers` 保持原样，插件可用后按 `seq` 继续投递；不再使用「跳过启动前触发」的水位规则。重复投递由插件按 `trigger_seq` 去重兜底，跨重启的边界见 13.2。

### 5.5 配额与边界

| 项 | 上限 | 超限行为 |
| --- | --- | --- |
| 队列项 | `queue_capacity`（1024） | `submit` 返回 `TaskReceipt(accepted=false, error=unavailable)`，不入队；账本任务仍 `queued`，由 lead 取消或稍后重试 |
| 同时在飞派发 | `max_inflight_dispatch`（64） | 新的队列推进暂缓排入；已在上限的任务等待释放或失败退避 |
| 自动重派次数 | `max_dispatch_tries`（5） | 超过后 `transition(queued→failed, dispatch_exhausted)`，写 `task_failed` 触发并 `wake_task` |
| 问题镜像告警阈值 | `max_question_watches`（256） | 超过只记告警日志；`track_question` 仍登记最小映射，保证 `on_question_timeout` 能把任务置 `blocked` |
| 派活 prompt | 由 `TaskSpec` 字段上限决定（goal 8 KiB、acceptance 2 KiB） | 不额外截断；拼接文本不超过字段之和加固定头尾 |
| `transition.cause` | 512 B（top_design 9） | 调度核心构造的 cause 截断到 512 B，保留前缀与任务号 |
| 任务截止时间 | 引用 `TaskSpec.deadline` | 到期按 9.3 置 `failed` |
| 回收宽限 | `hibernate_grace_s` | 宽限到达且无新任务时回收；宽限内被占用则取消 |
| 派发退避 | `backoff_base_s` 到 `backoff_max_s` | 指数退避后封顶，不无限增长 |
| 停止重试 | `backoff_base_s` 到 `backoff_max_s` | 回收或 `blocked` 任务运行时结束失败时退避重试；不丢任务状态 |
| lead 投递退避 | `lead_retry_base_s` 到 `lead_retry_max_s` | `unavailable` 期间不丢弃触发，退避后重试 |
| worker 丢失回调去重 | 按 `(agent_id, session_id)` 或当前描述符 | 与当前登记不一致的迟到回调忽略 |
| workspace | 4096 B（top_design 9）；必须为绝对路径且位于允许根目录 | 用 `task.status` 等查看；坏 workspace 由工具面 `invalid_argument` 拦截，调度核心防御性拒绝 |

### 5.6 错误映射与派发结果

调度核心只返回 [top_design.md](../top_design.md) 第 8 节已定义的错误码，不发明新码；`DispatchOutcome.error` 用 `ErrorEnvelope` 承载。

| 错误码 | 触发点 | 调用方该怎么做 |
| --- | --- | --- |
| `invalid_argument` | `task_id` 非正整数、`Task` 不在 `queued`、`worker` 为空、`reason` 超长、`workspace` 不在允许根目录内 | 修参数或重新建任务；不要同参数循环重试 |
| `not_found` | `task_id` 不在账本、`agent_id` 不在册、目标既不在册也不是 hub 配置的 profile、`question_id` 不存在 | 用 `task.status` / `agent.list` 刷新；确认 lead 点名 |
| `conflict` | 任务已终态、已在飞、账本迁移不合法、问题已答或已超时、worker 忙、显式 worker 与 workspace 不匹配 | 刷新状态；不要循环重试 |
| `unavailable` | 队列满、账本 / 注册表写失败、worker runtime 启动 / 恢复失败、worker session 不可用、lead 注入适配器不可用、hub 正在关闭 | 退避重试；lead 可改派 |
| `timeout` | 等待 `prompt` / `open_worker` / `resume_worker` / `stop_worker` 超过配置上限 | 按失败补偿；不要把超时当成功 |
| `denied` | 调度核心不产生；权限拒绝由 worker 适配器待决策层处理 | — |
| `internal` | 未预期异常 | 带 `trace_id` 报给 lead，查 hub 日志 |

`DispatchOutcome.status` 的三种回答与 `reason` 的关系（`reason` 只取 [top_design.md](../top_design.md) 5.28 的集合：`busy`、`offline`、`not_registered`、`capability`、`workspace`、`resume_failed`、`backoff`、`inflight`、`terminal`）：

- `dispatched`：成功发轮次并进入 `running`，带 `agent_id`，不带错误与 `reason`。
- `queued`：任务仍在队列等待，带 `retry_at`（若已安排下次尝试）；`reason` 取 `busy`（目标 worker 忙或被回收预留）、`offline`（目标 worker 离线，或 runtime 启动 / 恢复暂时不可用）、`backoff`（仍在退避窗口内）、`inflight`（同一任务已有在飞派发）。这些一般对应 `conflict` 或 `unavailable`，调度核心按指数退避重排，不通知 lead，直到重试耗尽或不可重试。
- `rejected`：本次不派发且不等待自动重试；`reason` 取 `not_registered`（worker 名既不在册也不是 profile）、`capability`（目标能力不覆盖）、`workspace`（显式 worker 的 workspace 与任务不同，或 workspace 不在允许根目录）、`resume_failed`（休眠 worker 恢复失败）、`terminal`（任务已终态）、`inflight`（任务已进入 `running` / `blocked`，不再重复派发）。`not_registered`、`capability`、`workspace` 与 `resume_failed` 由调度核心按 9.1 转成终态 `failed` 并写 `task_failed` 触发；`resume_failed` 还会把 worker 置 `offline`；`terminal` / 已运行 `inflight` 只返回不迁移。

失败补偿后进入终态时，任务置 `failed` 的 cause 取对应短句：`dispatch_exhausted`、`worker_not_registered`、`capability_mismatch`、`workspace_mismatch`、`resume_failed`、`deadline_exceeded`、`round_error`、`round_limit`、`round_cancelled`、`round_timeout`、`worker_lost`、`hub_restart`。`blocked` 的 cause 取 `question_timeout`。任务账本写入失败（`unavailable` / `conflict`）时调度核心停止当前补偿并记日志，不绕过账本改状态。

### 5.7 启动、重启与关闭

**启动**：

1. 装配层按「审计 → 任务账本 → 注册表 → worker 适配器与 lead 注入适配器 → 调度核心 → MCP 工具面与 lead 桥接服务」启动（见 [top_design.md](../top_design.md) 6.8）。任务账本与注册表共用 `state/hub.db`；注册表初始化时对上一运行的行做启动复位：有 `session_id` 的行置 `idle` + `hibernated=true`、清空 `current_task`，`offline` 行保持，不自动恢复或重新附加 runtime 进程。
2. 装配层构造 worker 适配器与 lead 注入适配器、注入配置并构造调度核心；调度核心读配置、建空表、启动 `timer_service` 线程。
3. 装配层在开放 MCP 调用前调用 `recover_on_startup`（见 7.10）：对上一运行仍在 `running` / `blocked` 的任务逐条 `transition(failed)` 并 `append_lead_trigger(task_failed)`；`queued` 任务保持且不进入队列；不自动 resume worker；不删除未投递触发。
4. 启动恢复后开放 `submit` / `dispatch` / `cancel` 与回调入口；lead 注入适配器连接插件后，投递泵按 `seq` 继续投递待投递触发（连接前 `notify_lead` 返回 `unavailable` 时退避重试）。

**重启语义**：

- 上一运行仍在 `running` / `blocked` 的任务置 `failed` 并写 `task_failed` 触发；`queued` 任务保持但不自动派发；有 `session_id` 的 worker 由注册表置 `idle` + `hibernated=true`，`offline` 保持；不自动恢复、重建或重新附加 runtime 进程。
- 未投递的 `lead_triggers` 仍在账本里；`pending_lead_triggers` 只返回未投递且用户任务仍 `open` 的行，投递泵在运行期被新触发、启动唤醒或 `LEAD_RETRY` 定时器唤醒时按它读取；不再跳过启动前的触发。已结束用户任务的未投递触发保留在表中但不返回、不投递。
- worker runtime 重建、队列恢复、自动补投、跨重启幂等去重属于 [proposal.md](../proposal.md) 的容灾范围。

**关闭**：

- 装配层先停止接收新的 MCP 调用，再调停止流程；调度核心停止接受 `submit` / `dispatch` / `cancel`（返回 `unavailable`）。
- 停止 `timer_service` 线程（`close` 后 `join`），不再触发到期动作；停止投递泵并取消未完成的异步收尾。
- 等在飞派发最多 `shutdown_drain_s`；未完成的派发按 9.1 回滚到 `queued` 或终态收尾，不把任务留在 `prompted`。
- 不主动把账本里的 `running` / `blocked` 改成其他状态；这些任务留给下一次启动恢复或 lead 观察。不批量改写注册表行；worker runtime 的关闭流程由装配层与 worker 适配器协调（见 [process_manager.md](process_manager.md)）。关闭不写额外的调度审计。

### 5.8 lead 触发投递契约

- **触发写入**：终态（`done` / `failed` / `cancelled`）由 `finalize_terminal` 写一条 `task_done` / `task_failed` / `task_cancelled`；待决策由 `track_question` 写一条 `awaiting_decision`。两者都先调账本 `append_lead_trigger(user_task_id, task_id, kind, at, meta)`，由账本校验用户任务仍 `open`；调度核心不直接写表。
- **顺序与来源**：投递泵按 `lead_triggers.seq` 升序调用 `pending_lead_triggers(limit=50)`，一次只处理队首一条；账本已过滤掉用户任务非 `open` 的行。启动前遗留的未投递触发也会被返回并继续投递。`LeadNotice` 由调度核心从 `user_tasks.request`、`Task`、`TaskResult` 与 `TaskEvent` 组装，不落库、不另存消息副本，也不维护通知计数。
- **消息字段**：`trigger_seq` 取触发记录的 `seq`；`kind` 与触发种类一致；`task_state` 取组装时的 `Task.state`；`request` 取 `UserTask.request` 完整原文，不摘要、不截断；`result` 仅 `task_state = done` 时取 `TaskResult`；`reason` 在 `failed` / `cancelled` 时取最近一条 `TaskEvent.cause`，`done` 与 `awaiting_decision` 为 `None`（待决策详情由 lead 调 `ask.pending(task_id)` 读取）；`at` 取触发记录的生成时间。
- **投递**：调用 lead 注入适配器 `notify_lead(notice, meta)`；`LeadDelivery.status = accepted` 时调用 `mark_lead_trigger_delivered(seq, delivery.at, meta)`，然后继续下一条；`unavailable`（插件未连接、握手不匹配或写入失败）时触发留在 `lead_triggers`，记录退避并 arm `LEAD_RETRY`，不跳过当前 `seq` 去投后续触发，也不改变已定任务状态。没有 `conflict` 状态，也没有处理确认。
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
| 调度核心自身 / 队列推进 / 定时器 | `dispatch`、`expire_task`、`reclaim_worker`、`retry_stop`、`lead_delivery_pump` | 进程内调用；`meta.actor` 记 `hub` | 正常派发由 `submit` 与队列推进触发；不对 MCP / Agent 暴露 |
| worker 适配器 | `on_round_finished`、`on_worker_idle`、`on_worker_lost`、`track_question`、`on_question_timeout` | 回调注册；`round_id` / `session_id` / `question_id` 反查 | 只有 worker 适配器知道轮次、空闲、丢失、待决策与超时 |
| 装配层 | 注册 `wake_task` 回调、注入配置与适配器、调用 `recover_on_startup` | 进程内组合 | 装配层把 worker 适配器回调、MCP 工具面与 lead 注入适配器接到调度核心 |
| hub 配置 | 只读读取 `profiles()`、允许根目录与超时参数 | 装配层注入 | worker profile 由 hub 配置定义，不通过适配器查询 |

参数里的 `meta.actor` **不可信**，只用于审计；真正的授权来自「哪个对象持有调度核心引用」与 MCP 工具面的角色矩阵。调度核心不暴露成 MCP 工具、不开网络端口、不接受 Agent 直接调用；worker 不能通过任何参数把任务派给自己或别人。worker 适配器回调参数不含 `RequestMeta` 时，调度核心按入口构造 `RequestMeta(trace_id=..., actor="hub", client_request_id=None)`；`on_round_finished` 优先取 `RoundOutcome.trace_id`，`track_question` 取入参 `trace_id`，其余按任务号、会话号或问题号生成仅用于本次审计的追踪号；不把外部参数里的身份字段作为授权依据。

### 6.2 线程与调用纪律

- **调度线程只有一个**：所有调度决策、任务账本 / 注册表调用与状态改写都在 hub 事件循环线程上执行；`sched_lock`（`asyncio.Lock`）只保护「纯内存的多步判定」，临界区里不 `await`、不调任务账本、不调注册表、不调适配器。
- **定时器线程只有一个**：`timer_service` 用一条独立线程维护 `heapq` 与 `threading.Condition`；它只计算下一个到期时刻，到点用 `loop.call_soon_threadsafe(on_timer, entry)` 把控制权交回事件循环。它不读 `queue_index`、不调任务账本 / 注册表、不改任务状态。
- **回调整体在事件循环线程同步执行**：`on_round_finished` / `on_worker_idle` / `on_worker_lost` / `track_question` / `on_question_timeout` 由 worker 适配器在 hub 事件循环里调用，函数体做去重与短调用（任务账本读 / 写、初始化调改、定时器 arm），不 `await`、不 `sleep`；需要 `stop_worker` 等异步动作时，先同步完成可立即决定的状态迁移，再把异步收尾作为事件循环任务提交；如果调用者不是事件循环线程，先把回调闭包用 `loop.call_soon_threadsafe` 排回事件循环。
- **通知投递不阻塞入口**：`notify_lead` 是 `async`，而 `release_agent` 与回调入口是同步的。这些入口把 `lead_delivery_pump` 包成事件循环上的任务提交，不 `await`、不阻塞；`LeadDelivery` 到达后由投递泵更新触发投递状态并记审计。投递失败不回滚已经提交的状态迁移。
- **`release_agent` 是同步处理入口**：它读注册表、任务账本与结果，写触发并排投递泵，必须在事件循环线程执行；如果调用线程不是事件循环线程，先 `call_soon_threadsafe` 排回事件循环。
- **同步调用的阻塞边界**：任务账本 `task` / `transition` / `result` / `events` / `user_task` / `page` 与注册表 `get` / `page` / `occupy` / `release` / `mark_hibernated` / `mark_offline` 都是同步调用，单次有界（任务账本受自身 busy 超时约束）；不得在持有 `sched_lock` 时调用，也不得在定时器线程调用。worker 适配器 `open_worker` / `resume_worker` / `prompt` / `stop_worker` 是 `await`，受配置超时约束，调用期间不持有 `sched_lock`。
- **可以同时向多个 worker 派发**：不同任务的 `dispatch` 是事件循环上的独立任务，`open_worker` / `resume_worker` / `prompt` 的等待可以重叠；`sched_lock` 只保证「取队 + 预留 worker + 登记在飞」这一段串行。同一个 worker 由 `agent_reserve` 与注册表 `occupy`、回收预留多重串行，不会同时拿到两个任务或一边回收一边派活。
- **不重入**：`dispatch` 内部不再调用 `queue_pump`；`compensate_dispatch` 只做回滚，不再发起新的派发。需要重试时由 `compensate_dispatch` 放回队列并 arm `DISPATCH_RETRY`，由 `on_timer` → `queue_pump` 重新触发。
- **锁顺序**：`sched_lock` → `timer_service.cv` 是唯一允许的嵌套顺序；不得反过来，也不得在持有 `timer_service.cv` 时调调度核心函数。
- **日志**：只记 `task_id`、`agent_id`、`question_id`、`seq`、相位、错误码与耗时；不记 `goal`、`acceptance`、用户任务原文、结果摘要与 prompt 正文。

## 7. 接口规格

约定：`meta` 是 [top_design.md](../top_design.md) 5.3 的 `RequestMeta`；调度核心用 `trace_id` 与 `actor` 写审计，`client_request_id` 不参与调度去重（写操作按任务号与状态幂等）。`submit` / `dispatch` / `cancel` 是 `async`，由事件循环上的调用方 `await`；`on_round_finished`、`on_worker_idle`、`on_worker_lost`、`track_question`、`on_question_timeout` 与 `release_agent` 是同步入口，在事件循环线程执行并返回。接口签名以 [top_design.md](../top_design.md) 6.2 为准，本文不新增接口。

### 7.1 submit

```python
async submit(task: Task, meta: RequestMeta) -> TaskReceipt
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task` | `Task` | 任务账本已建好、状态为 `queued` 的任务 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

- 返回：`TaskReceipt(task_id, state = queued, accepted = true)`；队列满、关闭、任务不在 `queued` 或 workspace 非法时 `accepted = false` 并在 `error` 里给原因。
- 错误：`invalid_argument`（`task.state` 不是 `queued`、`worker` 为空、`spec.workspace` 为空 / 非绝对路径 / 不在允许根目录内）、`conflict`（同一 `task_id` 已是终态或已进入 `running` / `blocked`，或同一 `task_id` 的 `Task` 内容不同）、`unavailable`（队列满、hub 关闭、任务账本不可用）、`internal`。
- 幂等：**按 `task_id` 幂等**。同一任务重复 `submit` 返回同一 `TaskReceipt`，不产生第二条队列项，也不重复 arm 截止定时器；不同 `Task` 用同一 `task_id` 属于调用方 bug，返回 `conflict`。
- 备注：`task` 由 MCP 工具面先调任务账本 `create_task` 得到；`submit` 不建任务、不改账本状态。`QueueEntry.worker` 取 `task.spec.worker`，`workspace` 取 `task.spec.workspace`；入队时不做目标存在性判断——目标是否存在、是否同 workspace 由 `dispatch` 的 `admit_dispatch` 判。workspace 的允许根目录校验在工具面已做一次，这里按配置再做一次防御性校验。`submit` 成功后排一次 `queue_pump`（不等待结果）；返回的 `queued` 只表示「已纳入调度」，不表示「已派发」。`meta.trace_id` 会写进 `sched.submit` 与后续 `dispatch` 的审计，MCP 的 `tools/call` 记录可以用同一个值串起来。

### 7.2 dispatch

```python
async dispatch(task_id: TaskId, meta: RequestMeta) -> DispatchOutcome
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要派发的任务 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

- 返回：`DispatchOutcome`。成功进入 `running` 时 `status = dispatched` 并带 `agent_id`；可重试或需排队时 `status = queued` 并带 `reason` / `retry_at`；终态、参数非法、目标不存在、能力不覆盖、workspace 不匹配或恢复失败时 `status = rejected` 并带 `error`。第 5.6 节给出 `status` / `reason` / 错误码的完整对应。
- 错误：`invalid_argument`、`not_found`、`conflict`、`unavailable`、`timeout`、`internal` 均放在 `DispatchOutcome.error`；预期内失败不向调用方抛异常。
- 幂等：**不重复派发**。同一任务已有 `InflightRecord` 时返回 `queued`（`reason = inflight`），不再 `occupy`、不再 `prompt`；同一任务已 `running` / `blocked` 时返回 `rejected`（`reason = inflight`），已终态时返回 `rejected`（`reason = terminal`）。
- 备注：`dispatch` 读取账本 `Task` 为准；`QueueEntry` 缺失时可在本次调用内按任务重建条目，但不启动后台恢复流程。正常路径由 `queue_pump` 调用，不对 MCP / Agent 暴露。点名在册 worker 的路径先校验在册、空闲（含休眠）、能力、workspace 相同与一个 worker 一个任务：运行中的 worker 直接 `occupy`；休眠 worker 先 `resume_worker`、成功后 `occupy`；恢复失败按 `resume_failed` 路径把 worker `mark_offline`、任务置 `failed` 并写 lead 触发。点名 profile 的路径先从 hub 配置确认 profile 与能力覆盖，再 `page(AgentQuery(profile=name, workspace=task.workspace, state=idle))` 找同 profile、同 workspace 的空闲 / 休眠 worker（过滤能力覆盖、跳过回收预留，按 `agent_id` 升序取第一个）：找到就复用或恢复（走已登记路径），没有才分配新的 `agent_id`，调 worker 适配器 `open_worker(agent_id, profile, workspace, meta)`，拿到 `SessionHandle` 后 `register(AgentDescriptor)`、`occupy`、`prompt`、`transition(running)`。`agent_id` 由调度核心分配，profile 名由 lead 点名原样传入；调度核心不拼装 SDK 启动参数，也不持有 `command` / `args` / `cwd` / `env`。任一步失败按 9.1 的补偿表回滚；`prompt` 失败或 `transition(running)` 失败时先 `stop_worker` 再 `release`，不允许留下「worker 在跑、账本还是 `queued`」的半状态。`QueueEntry.dispatch_tries` 在可重试失败时递增并写退避；达到 `max_dispatch_tries` 时任务置 `failed(dispatch_exhausted)` 并写 `task_failed`；`not_registered`、`capability`、`workspace`、`resume_failed` 属不可重试，按 5.6 立即置 `failed` 并写触发（`resume_failed` 另把 worker 置 `offline`）。新 worker 的 `open_worker` 失败属可重试（`offline`），按退避重排，不登记半成品。

### 7.3 on_round_finished

```python
def on_round_finished(outcome: RoundOutcome) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `outcome` | `RoundOutcome` | 轮次所属任务与 worker、停止原因、错误、轮次号、会话、追踪号与结束时间 | 无 |

- 返回：`None`；处理在本调用内同步完成。
- 错误：无；未知任务、过期 `round_id`、任务已终态、`round_watch` 对不上的一律忽略并记应用日志，不抛给 worker 适配器。
- 幂等：**按 `round_id` 幂等**。同一 `round_id` 重复回调只处理第一次；没有 `round_id` 时按 `(task_id, session_id, stop_reason, finished_at)` 去重；对不上当前 `RoundWatch` 的旧回调直接丢弃。
- 备注：轮次结束**不等于任务完成**。`task.complete` 已经让账本 `done` 时，回调只清自己的 `RoundWatch` 与 `ROUND_TIMEOUT`；仍是 `running` 时：`stop_reason = end_turn` 保持 `running`、解除 `ROUND_TIMEOUT`、保留 `DEADLINE`，等待 `task.complete`、截止或撤回；`max_tokens` / `max_turns` 按 `round_limit` 置 `failed`；`error` 按 `round_error` 置 `failed`；`cancelled` 时先看 `RoundWatch.cancel_requested`：调度核心自己发起结束的忽略，worker 自己取消的按 `round_cancelled` 置 `failed`。除 `end_turn` 外，失败路径都在迁移后释放占用（runtime 仍运行则建立回收宽限）、经 `finalize_terminal` 写 `task_failed` 触发、排投递、清理轮次 / 问题镜像并解除定时器、调用 `wake_task`。`RoundOutcome` 自带 `trace_id` 与 `agent_id`，缺失时按 `task_id` 生成仅用于本次审计的值。

### 7.4 on_worker_idle

```python
def on_worker_idle(agent_id: AgentId, idle_at: Timestamp) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 报告的 worker | 无 |
| `idle_at` | `Timestamp` | worker 轮次结束、会话空闲的时间 | 无 |

- 返回：`None`；处理在本调用内同步完成。
- 错误：无；`agent_id` 不在册、已 `offline`、已 `hibernated`、或报告与当前描述符不一致时忽略并记日志，不抛给 worker 适配器。
- 幂等：**按 `agent_id` 与 `idle_at` 幂等**。重复回调只刷新 `WorkerRuntimeState.idle_at`；若宽限已到且没有新任务，同一 worker 同时只允许一次回收在途（`"reclaim"` 预留保证不重复 `stop_worker`）。
- 备注：本回调只记录空闲时间并评估回收，不改变任务状态。worker 仍持有 `current_task`（例如 `task.complete` 已到但 `release_agent` 尚未执行，或任务仍在 `running` / `blocked`）时不回收，只记下 `idle_at`，等占用释放后由 `release_agent` 起算回收宽限。worker 空闲、runtime 仍在运行且没有占用时，若尚未建立回收宽限则建立并 arm `RECLAIM`；若宽限已经到达则立即触发回收（与 8.12 共用 `reclaim_worker`）。`hibernated=true` 的 worker 已没有 runtime，忽略迟到的空闲回调。

### 7.5 on_worker_lost

```python
def on_worker_lost(agent_id: AgentId, reason: str, recoverable: bool) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 丢失的 worker | 无 |
| `reason` | `str` | 适配器报告的丢失原因，写审计 | 无 |
| `recoverable` | `bool` | 会话是否仍可恢复（`session_id` 与会话历史可用） | 无 |

- 返回：`None`；处理在本调用内同步完成。
- 错误：无；`agent_id` 不在册、已 `offline` 时忽略并记日志，不抛给 worker 适配器。
- 幂等：**按 `agent_id` 幂等**。第一次已把 worker 置休眠或离线并清空占用 / `session_id` 后，重复回调按当前状态忽略；`current_task` 对应的任务已终态时不重复写触发。
- 备注：先用注册表 `get(agent_id)` 取当前描述符与 `current_task`，再用任务账本 `task(current_task)` 判断任务状态（无活动任务时跳过）。`recoverable = true` 时：先 `mark_hibernated(agent_id, meta)`（若仍持有任务则行变为 `busy` + `hibernated=true`），任务仍为 `running` / `blocked` 时 `transition(failed, cause=worker_lost)`、`release(agent_id, meta)` 清空占用（行变为 `idle` + `hibernated=true`），再经 `finalize_terminal` 写 `task_failed` 触发、唤醒、清理轮次 / 问题镜像与定时器；`recoverable = false` 时：先 `mark_offline(agent_id, reason, meta)`（清空 `current_task`、`session_id` 与 `hibernated`），任务仍为活动状态时同样 `transition(failed, cause=worker_lost)` 并经 `finalize_terminal` 收尾；没有活动任务时只改 worker 状态并记审计。两种路径都清空 `runtime_table` 的 handle、回收预留与回收定时器。`current_task` 对应任务已是 `done` 但 `release_agent` 尚未处理的竞态，先补一次终态收尾（写 `task_done` 触发、唤醒、清表），再按 `recoverable` 置休眠或离线，避免触发丢失；后续 `release_agent` 幂等返回。不自动重启 runtime、不自动改派。worker 会话可恢复时保留 `session_id`，等待 lead 点名后恢复。

### 7.6 track_question

```python
def track_question(ask: PermissionAsk | QuestionAsk, task_id: TaskId,
                   agent_id: AgentId, session_id: SessionId, trace_id: TraceId) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ask` | `PermissionAsk \| QuestionAsk` | 升级中的问题快照，取 `question_id` 与 `expires_at` | 无 |
| `task_id` | `TaskId` | 问题所属任务 | 无 |
| `agent_id` | `AgentId` | 发起请求的 worker | 无 |
| `session_id` | `SessionId` | 会话，超时后由调度核心请求适配器结束 runtime | 无 |
| `trace_id` | `TraceId` | 升级时的追踪号 | 无 |

- 返回：`None`。
- 错误：无错误通道；问题缺失 `question_id`、任务已不在 `running` 时不登记镜像、只记日志；超过告警阈值只记日志，不拒绝登记，不抛给 worker 适配器。
- 幂等：**按 `question_id` 幂等**。同一问题重复登记按首次内容处理，不覆盖 `task_id` / `session_id`，也不刷新 `expires_at`；已经写过 `awaiting_decision` 的问题不再写第二条触发。
- 备注：这是同步内部接口，由 worker 适配器在权限或原生提问升级给 lead / 用户时调用（规则放行与硬性拒绝在适配器侧已处理，不会到这里）。它只写 `question_index` 与一条 `awaiting_decision` 触发，不写任务账本状态、不 arm 定时器；超时由 worker 适配器共享待决策层判定，到期再调 `on_question_timeout`。写触发前先读 `user_task`，只在用户任务仍 `open` 时调用账本 `append_lead_trigger`；写成功后登记 `trigger_guard.question_triggered` 并排 lead 投递泵。`ask.pending` 的数据源仍是 worker 适配器侧待决策层，调度核心的问题镜像只用于超时收尾与触发去重；`ask.answer` 由 MCP 工具面直接交给 worker 适配器，不经过调度核心。它不对 Agent 暴露，也不在 MCP 工具面登记。

### 7.7 on_question_timeout

```python
def on_question_timeout(question_id: QuestionId) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 已超时的待决策编号 | 无 |

- 返回：`None`；任务侧收尾在本调用内同步完成，`stop_worker` 的异步收尾排入事件循环。
- 错误：无；找不到镜像、镜像已关闭、任务已不在 `running`、任务已终态时忽略并记日志，不抛给 worker 适配器。
- 幂等：**按 `question_id` 幂等**。`QuestionWatch.closed_at` 非空后重复回调直接丢弃；`ask.answer` 与超时同时到达时以先关闭的一方为准，另一方由适配器侧记 `conflict`。
- 备注：前置条件是 worker 适配器在升级时调过 `track_question`（见 7.6）；worker 适配器共享待决策层在超时时**先**按拒绝处理（移除挂起项、给 worker 拒绝 / 取消并结束或取消当前请求），**再**调本接口。调度核心不重新裁决权限、不调用适配器 `resolve`，只做四件事：把 `running` 任务 `transition(blocked, cause=question_timeout)`、保留 `assignee` 与注册表占用；删除自己的 `RoundWatch`；关闭问题镜像并解除 `ROUND_TIMEOUT`、保留 `DEADLINE`；请求 worker 适配器 `stop_worker(handle, "permission_timeout", meta)`（与进程管理的停止原因表一致），成功后 `mark_hibernated(agent_id, meta)`（行保持 `busy` + `hibernated=true`，表示 `blocked` 任务占着会话但 runtime 已停止）。`stop_worker` 失败时保持 `busy`、不伪造休眠，按退避 arm `STOP_RETRY` 重试结束 runtime；任务仍为 `blocked`。**不重复写 lead 触发**：待决策触发已由 `track_question` 写入，C7 要求同一待决策至多一条；`blocked` 不是终态，不调用 `wake_task`。`blocked` 任务继续占着 worker，直到 lead 取消、`deadline` 到期置 `failed` 或 worker 丢失置 `failed`。本期没有 `blocked` 恢复排队的 MCP 工具：lead 补信息后用新的 `task.assign` 在同一 `user_task_id` 下建新子任务，旧 `blocked` 任务用 `task.cancel` 撤回或等 `deadline` 失败；相关取舍见 13.2。本回调不带 `meta`：`trace_id` 从 `QuestionWatch.trace_id` 取，缺失时按 `question_id` 生成一个仅用于本次审计的值。

### 7.8 cancel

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
- 备注：按当前状态分支：`queued` 只删队列项、解除截止与退避定时器、`transition(queued → cancelled)`；`running` 先 `transition(running → cancelled)`（避免撤回等待期间被 `task.complete` 抢先），再通过 worker 适配器 `stop_worker(handle, "cancel", meta)` 结束 runtime 并保留会话，然后 `release(agent_id, meta)` 清空占用，停止成功时 `mark_hibernated`（行 `idle` + `hibernated=true`），停止失败时行保持 `idle` 并建立回收宽限重试结束 runtime；`blocked` 若 session 已 `hibernated` 则直接 `transition(blocked → cancelled)` 后 `release`（行 `idle` + `hibernated=true`），若未休眠则先按运行中路径请求结束 runtime 再释放。关闭该任务的问题镜像，清理轮次与定时器。任务置 `cancelled` 后经 `finalize_terminal` 写一条 `task_cancelled` lead 触发（用户任务仍 `open` 时）、排投递并 `wake_task`；用户任务已结束则不投递。释放后触发队列推进，让等待同 worker 的其它任务有机会派发；不在取消路径里直接递归调用 `dispatch`。runtime 结束失败不回滚账本取消：任务已经不可能被接收结果，worker 若继续跑，它的 `task.complete` 会被任务账本以 `conflict` 拒绝。

### 7.9 release_agent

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
- 备注：它服务 `task.complete` 之后的主路径：MCP 工具面已经用任务账本 `attach_result` 把任务置 `done` 并写入结果，然后调用本接口。调度核心按注册表描述符取 `current_task`，读任务账本 `task` 与 `result`；任务状态 `done` 时先调 `release(agent_id, meta)` 清空占用（保留 `session_id` 与 `hibernated`），随后经 `finalize_terminal` 在用户任务仍 `open` 时按 `trigger_guard` 去重写 `TASK_DONE` 触发、排 lead 投递泵、清理该任务的轮次 / 问题镜像、解除定时器、调用 `wake_task(task_id, TaskView)` 并写审计。释放后 worker 没有占用、runtime 仍在运行时建立回收宽限（arm `RECLAIM`）；runtime 已休眠则不建宽限。若读到任务已是 `failed` / `cancelled`，只释放与清理，不重新迁移、不重复通知；若任务仍是 `running` / `blocked`（与 `task.complete` 的前置校验冲突，属于异常调用），只记日志，不替它改状态，也不释放仍被活动任务占用的 worker。

### 7.10 启动恢复（内部）

```python
def recover_on_startup(meta: RequestMeta | None = None) -> StartupReport
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `meta` | `RequestMeta \| None` | 启动追踪号与 `actor = hub`；缺省时由调度核心生成 | `None` |

- 返回：`StartupReport`（仅本次启动内部使用）：`running_failed`、`blocked_failed`、`queued_left`、`pending_triggers` 计数；不落库、不对外暴露。
- 错误：无错误通道；单条任务迁移失败（`conflict` / `unavailable`）记日志并继续其余任务，不阻断启动；若任务账本不可用则启动失败，由装配层拒绝启动。
- 幂等：**按启动一次**。同一进程中只调用一次；重复调用不会重复写已终态任务的触发（`transition(failed)` 返回 `conflict` 被忽略，`trigger_guard` 去重）。
- 备注：由装配层在打开账本、完成注册表启动复位、构造调度核心后、开放 MCP 调用前调用。它分页读取账本中 `state = running` 与 `state = blocked` 的任务（`page(TaskFilter(state=..., limit=200))` 翻页），逐条保留原 `assignee` 调用 `transition(task_id, failed, cause="hub_restart", at, meta, assignee=task.assignee)`，随后尝试 `append_lead_trigger(user_task_id, task_id, TASK_FAILED, at, meta)`；用户任务已非 `open` 时账本返回 `conflict`，调度核心记录并跳过，不生成触发。`queued` 任务不读取、不入队、不自动派发；不 resume 任何 worker、不创建队列项、不重建 `RuntimeState`。未投递的 lead 触发保持原样，后续由投递泵在插件可用后按 `seq` 继续投递（包括本次启动恢复新写入的 `task_failed` 触发）。整个过程写 `sched.recover` 摘要审计与每条任务的 `sched.fail`；不调用 `wake_task`（重启后没有等待者）。

## 8. 调用时序

画图与说明的规则：

- 参与者取自第 7 节列出的接口与第 3 节的设计结构；**参与本次调用的元素一个都不能省**。校验、补偿等内部函数在图中用调度核心节点承载，但文字步骤必须把「在册或 profile 可用」「空闲（含休眠）」「能力覆盖」「一个 worker 一个任务」「workspace 相同」拆开说明。
- 每张图先写「过程 / 调用方 / 输入 / 输出」，再画图，再给编号步骤；**步骤条数与图中 `autonumber` 的消息条数相等**（`Note` 不占编号）。有 `alt` 的图把各分支的消息都计入编号步骤。
- 每一步写清：① 输入来自前面哪一步的产出；② 对输入做了什么；③ 产出什么。第 1 步先把调用方与请求对象定义清楚。
- 参数非法、补偿回滚、幂等命中、恢复失败与 `stop_worker` 失败等异常分支写在 7 的接口规格、9.1 与 9.3，不在每张图里重复展开；图只画主路径与需要区分的正常分支。lead 投递泵在 8.13 中按一次投递展开，投递是异步任务，不阻塞 `release_agent` 返回；其余终态入口复用同一投递泵。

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
    S->>S: 校验 state=queued、worker、workspace、容量
    S->>Q: enqueue(QueueEntry)
    Q-->>S: 已入队或既有条目
    S->>T: arm(DEADLINE, task_id, deadline)
    T-->>S: TimerEntry
    S->>S: 排一次 queue_pump（不等待）
    S->>A: emit(AuditRecord(sched.submit))
    S-->>M: TaskReceipt(task_id, queued, accepted=true)
```

1. MCP `task_assign` 处理器把任务账本 `create_task` 返回的 `Task`（含 `task_id`、`spec`、`state = queued`）与本次请求的 `RequestMeta` 交给 `submit`。
2. `submit` 按 7.1 校验：`task.state == queued`、`spec.worker` 非空、`spec.workspace` 为绝对路径且位于允许根目录内、队列未满；输入是第 1 步的 `Task` 与配置，输出「通过」或 `invalid_argument` / `unavailable`。
3. 校验通过后，`submit` 用 `task.spec.worker` 作 `QueueEntry.worker`、`task.spec.workspace` 作 `QueueEntry.workspace`、`task.spec.deadline` 作排序第一关键字，构造 `QueueEntry` 并交给 `queue_index` 的 `enqueue`。
4. `queue_index` 在 `entries` 中按 `task_id` 查重，把 `(deadline, task_id)` 放入排序结构；已存在同一 `task_id` 时返回既有条目（幂等），否则返回「已入队」。
5. `submit` 向 `timer_service` arm 一个 `DEADLINE` 定时器，输入 `task_id` 与 `deadline − now` 的单调时长，输出 `TimerEntry`。
6. `timer_service` 把 `TimerEntry(DEADLINE, task_id, due_at, generation)` 压入堆，`notify` 条件变量让定时器线程重算等待时长，返回该定时项。
7. `submit` 排一次 `queue_pump`，不等待其结果；此时任务可能还没被真正派发，也可能在下一个事件循环轮次就派出去。
8. `submit` 在内存写入成功后向审计日志投递 `AuditRecord(layer=sched, kind=sched.submit)`，参数只含 `task_id`、`worker`、`workspace`、`deadline`，不含任务正文。
9. `submit` 把 `TaskReceipt(task_id, state=queued, accepted=true)` 返回给 `task_assign`；队列满、关闭或任务状态不符时 `accepted=false` 并在 `error` 里带原因。

### 8.2 dispatch（点名在册空闲 worker）

过程：一次在册 worker 目标派发，worker 正在运行且空闲；调用方：`queue_pump`；输入：`TaskId` 与 `RequestMeta`；输出：`DispatchOutcome(dispatched, agent_id)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as queue_pump / 调用方
    participant D as dispatch
    participant Q as queue_index
    participant I as inflight_table / runtime_table
    participant R as 注册表
    participant WA as worker 适配器
    participant K as 任务账本
    participant T as timer_service
    participant A as 审计日志

    C->>D: dispatch(task_id, meta)
    D->>Q: claim(task_id)
    Q-->>D: QueueEntry(worker, workspace, deadline, dispatch_tries)
    D->>K: task(task_id)
    K-->>D: Task(queued, spec)
    D->>I: put(InflightRecord(admitted))
    I-->>D: InflightRecord
    D->>R: get(worker)
    R-->>D: AgentDescriptor(idle, hibernated=false, workspace, capabilities)
    D->>D: 校验在册、空闲、能力覆盖、一 worker 一任务、workspace 相同
    D->>I: 取 handle，phase=admitted 预留 worker
    I-->>D: SessionHandle
    D->>R: occupy(agent_id, task_id, meta)
    R-->>D: true
    D->>I: phase=occupied
    D->>WA: prompt(handle, brief, meta, task_id, timeout_s)
    WA-->>D: PromptTicket(round_id, deadline_at)
    D->>I: phase=prompted
    D->>K: transition(task_id, running, cause, at, meta, assignee)
    K-->>D: TaskEvent(running)
    D->>I: phase=running，建 RoundWatch
    D->>T: arm(ROUND_TIMEOUT)，保留 DEADLINE
    T-->>D: TimerEntry
    D->>A: emit(AuditRecord(sched.dispatch))
    D-->>C: DispatchOutcome(dispatched, agent_id)
```

1. `queue_pump` 把 `task_id` 与 `RequestMeta` 交给 `dispatch`；`meta` 里带本次派发的 `trace_id`，这是本次调用的起点。
2. `dispatch` 向 `queue_index` 调 `claim(task_id)`，输入是任务号；`claim` 是原子操作：找到条目则出队并返回，找不到或已出队则返回空。
3. `queue_index` 返回 `QueueEntry(worker, workspace, deadline, dispatch_tries)`；返回空时 `dispatch` 以任务账本为准继续，仍 `queued` 则按任务重建条目，否则按 5.6 返回。
4. `dispatch` 向任务账本 `task(task_id)` 读取任务，输入是第 3 步确认的任务号。
5. 任务账本返回 `Task(queued, spec)`；`dispatch` 确认任务仍是 `queued`，否则按终态或 `running` / `blocked` 返回 `rejected`。
6. `dispatch` 向 `inflight_table` 写入 `InflightRecord(phase=admitted, target_kind=worker)`，输入是第 3 步的条目与第 5 步的任务；这一步是本地并发的闸门。
7. `inflight_table` 返回已登记的 `InflightRecord`；同一 `task_id` 已有记录时 `dispatch` 直接返回 `queued(reason=inflight)`，不重复走后续步骤。
8. `dispatch` 向注册表 `get(QueueEntry.worker)`，输入是第 3 步的 worker 名，输出该名字的 `AgentDescriptor` 或 `None`。
9. 注册表返回 `AgentDescriptor(idle, hibernated=false, workspace, capabilities)`；返回 `None` 且名字是 hub 配置的 profile 时转入 8.3 / 8.4；名字既不在册也不是 profile 时按 `not_registered` 失败。
10. `dispatch` 对第 9 步的描述符执行校验：在册、`state=idle` 且 `current_task=None`（休眠也算空闲，本图是未休眠分支）、能力覆盖（`TaskSpec.capabilities` 是描述符能力的子集）、一个 worker 一个任务（任务无在飞记录且目标无活动任务或被回收预留）、`descriptor.workspace == task.spec.workspace`；全部通过输出「通过」。
11. `dispatch` 向 `runtime_table` 取该 worker 的 `SessionHandle` 并在第 6 步的 `InflightRecord` 上标记 worker 预留与 `phase=admitted`；输入是第 9 步的 `agent_id`，输出运行时句柄与预留确认。
12. `runtime_table` 返回 `SessionHandle`；若句柄缺失（进程已不在当前 hub 运行期）按 `offline` 回滚，不伪造句柄。
13. `dispatch` 调注册表 `occupy(agent_id, task_id, meta)`，输入是第 9 步的 `agent_id` 与任务号；`occupy` 成功才继续。
14. 注册表返回 `true`；返回 `false` 时 `dispatch` 按 `busy` 或 `conflict` 回滚，不调 `release`、清 `agent_reserve`。
15. `dispatch` 更新 `InflightRecord.phase=occupied`，表示已持有注册表占用与 handle。
16. `dispatch` 调 worker 适配器 `prompt(handle, brief, meta, task_id, timeout_s)`，输入是第 12 步的句柄、第 5 步任务构造的派活 brief、`task_id` 与配置的轮次超时建议。
17. worker 适配器返回 `PromptTicket(round_id, deadline_at)`；提交成功不等于轮次完成，`round_id` 与轮次截止时间来自该回执。
18. `dispatch` 更新 `InflightRecord.phase=prompted`，暂存 `round_id`。
19. `dispatch` 调任务账本 `transition(task_id, running, cause, at, meta, assignee=agent_id)`，输入是第 17 步回执确认后的任务号与目标；迁移失败先 `stop_worker` 再 `release`，按 9.1 回滚。
20. 任务账本返回 `TaskEvent(running)`；这是任务账本里第一次承认该任务在跑。
21. `dispatch` 把 `InflightRecord.phase` 置为 `running`，创建 `RoundWatch`（含 `round_id`、`session_id`、`prompt_at`、`deadline_at`、`round_deadline_at`），删除在飞记录。
22. `dispatch` 向 `timer_service` arm `ROUND_TIMEOUT`（`DEADLINE` 在 `submit` 时已 arm，此处确认保留），输入是第 5 步任务的截止时间与第 17 步回执的轮次截止时间。
23. `timer_service` 返回 `TimerEntry`；该轮次超时与保留的截止定时器保证 `running` 任务至少有一个出口。
24. `dispatch` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.dispatch)`，参数含 `task_id`、`agent_id`、`profile`、`workspace`、相位与 `round_id`，不含任务正文。
25. `dispatch` 把 `DispatchOutcome(dispatched, agent_id)` 返回给 `queue_pump`；提交成功后轮次在后台执行，结果经 `on_round_finished` 或 `task.complete` 回来。

### 8.3 dispatch（命中休眠 worker 并恢复）

过程：一次派发命中同 profile、同 workspace 的休眠 worker（或点名的在册休眠 worker）；调用方：`queue_pump`；输入：`TaskId` 与 `RequestMeta`；输出：`DispatchOutcome(dispatched, agent_id)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as queue_pump / 调用方
    participant D as dispatch
    participant Q as queue_index
    participant I as inflight_table / runtime_table
    participant R as 注册表
    participant WA as worker 适配器
    participant K as 任务账本
    participant T as timer_service
    participant A as 审计日志

    C->>D: dispatch(task_id, meta)
    D->>Q: claim(task_id)
    Q-->>D: QueueEntry(worker, workspace, deadline, dispatch_tries)
    D->>K: task(task_id)
    K-->>D: Task(queued, spec)
    D->>I: put(InflightRecord(admitted))
    I-->>D: InflightRecord
    D->>R: get(worker) / page(AgentQuery(profile, workspace, state=idle))
    R-->>D: AgentDescriptor(idle, hibernated=true, session_id, workspace)
    D->>D: 校验在册或 profile、空闲、能力覆盖、workspace 相同
    D->>WA: resume_worker(agent_id, session_id, profile, workspace, meta)
    WA-->>D: SessionHandle(session_id, runtime, workspace)
    D->>I: 保存 handle，phase=session_ready
    D->>R: occupy(agent_id, task_id, meta)
    R-->>D: true（busy、hibernated=false）
    D->>I: phase=occupied
    D->>WA: prompt(handle, brief, meta, task_id, timeout_s)
    WA-->>D: PromptTicket(round_id, deadline_at)
    D->>I: phase=prompted
    D->>K: transition(task_id, running, cause, at, meta, assignee)
    K-->>D: TaskEvent(running)
    D->>I: phase=running，建 RoundWatch
    D->>T: arm(ROUND_TIMEOUT)，保留 DEADLINE
    T-->>D: TimerEntry
    D->>A: emit(AuditRecord(sched.dispatch))
    D-->>C: DispatchOutcome(dispatched, agent_id)
```

1. `queue_pump` 把 `task_id` 与 `RequestMeta` 交给 `dispatch`，输入是到期队列项对应的任务与本次请求的追踪号。
2. `dispatch` 向 `queue_index` 调 `claim(task_id)`，输入是任务号；`claim` 出队并返回条目或空。
3. `queue_index` 返回 `QueueEntry(worker, workspace, deadline, dispatch_tries)`；空时以任务账本为准重建条目后继续。
4. `dispatch` 向任务账本 `task(task_id)` 读取任务，输入是第 3 步确认的任务号。
5. 任务账本返回 `Task(queued, spec)`；`dispatch` 确认任务仍是 `queued`。
6. `dispatch` 向 `inflight_table` 写入 `InflightRecord(phase=admitted)`，输入是第 3 步条目与第 5 步任务。
7. `inflight_table` 返回 `InflightRecord`；同一任务已有在飞记录时返回 `inflight` 不再继续。
8. `dispatch` 解析目标：在册路径用 `get(worker)`，profile 路径用 hub 配置匹配 profile 并用 `page(AgentQuery(profile=name, workspace=task.workspace, state=idle))` 找同 profile、同 workspace 的空闲 / 休眠 worker；输入是第 3 步的 worker 名与第 5 步的 workspace。
9. 注册表返回 `AgentDescriptor(idle, hibernated=true, session_id, workspace)`（在册路径的 `get` 或 profile 路径 `page` 过滤后的首选行）；`state=busy` / `offline`、能力不覆盖或 workspace 不同时按 5.6 分别排队或拒绝，不进入后续步骤。
10. `dispatch` 对第 9 步描述符执行校验：在册（或 profile 由 hub 配置确认且能力覆盖）、`state=idle` 且 `current_task=None`（休眠与运行中都属于空闲）、能力覆盖、一个 worker 一个任务、`descriptor.workspace == task.spec.workspace`；全部通过输出「通过」。
11. `dispatch` 调 worker 适配器 `resume_worker(agent_id, session_id, profile, workspace, meta)`，输入是第 9 步的 `agent_id`、`session_id`、`profile`、`workspace` 与本次 `meta`；恢复同一会话。
12. worker 适配器返回 `SessionHandle(session_id, runtime, workspace)`；成功表示 runtime 已重新拉起并可接收 prompt。恢复失败（会话缺失、损坏、版本不兼容或运行时不可用）不画在此图，按 7.2 / 9.3 置 worker `offline`、任务 `failed` 并写触发。
13. `dispatch` 把 handle 写入 `runtime_table` 并把 `InflightRecord.phase` 置为 `session_ready`，输入是第 12 步的句柄。
14. `dispatch` 调注册表 `occupy(agent_id, task_id, meta)`，输入是第 9 步的 `agent_id` 与任务号；注册表把行写成 `busy`、`current_task=task_id`、`hibernated=false`。
15. 注册表返回 `true`；`occupy` 失败按 `busy` 回滚并清理回收 / 派发预留。
16. `dispatch` 更新 `InflightRecord.phase=occupied`。
17. `dispatch` 调 worker 适配器 `prompt(handle, brief, meta, task_id, timeout_s)`，输入是第 12 步的句柄、第 5 步任务构造的派活 brief、`task_id` 与配置的轮次超时建议。
18. worker 适配器返回 `PromptTicket(round_id, deadline_at)`。
19. `dispatch` 更新 `InflightRecord.phase=prompted`。
20. `dispatch` 调任务账本 `transition(task_id, running, cause, at, meta, assignee=agent_id)`，输入是第 18 步确认后的任务号与目标。
21. 任务账本返回 `TaskEvent(running)`。
22. `dispatch` 把 `InflightRecord.phase` 置为 `running`，创建 `RoundWatch`，删除在飞记录。
23. `dispatch` 向 `timer_service` arm `ROUND_TIMEOUT`，输入是第 5 步任务的截止时间与第 18 步回执的轮次截止时间。
24. `timer_service` 返回 `TimerEntry`。
25. `dispatch` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.dispatch)`，参数含 `task_id`、`agent_id`、`profile`、`workspace`、`resumed=true` 与 `round_id`，不含任务正文。
26. `dispatch` 把 `DispatchOutcome(dispatched, agent_id)` 返回给 `queue_pump`。

### 8.4 dispatch（点名 profile 新建 worker）

过程：一次 profile 目标派发，同 profile、同 workspace 没有空闲或休眠 worker，通过 worker 适配器拉起新 runtime；调用方：`queue_pump`；输入：`TaskId` 与 `RequestMeta`；输出：`DispatchOutcome(dispatched, agent_id)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as queue_pump / 调用方
    participant D as dispatch
    participant Q as queue_index
    participant I as inflight_table / runtime_table
    participant R as 注册表
    participant CFG as hub 配置
    participant WA as worker 适配器
    participant K as 任务账本
    participant T as timer_service
    participant A as 审计日志

    C->>D: dispatch(task_id, meta)
    D->>Q: claim(task_id)
    Q-->>D: QueueEntry(worker, workspace, deadline, dispatch_tries)
    D->>K: task(task_id)
    K-->>D: Task(queued, spec)
    D->>I: put(InflightRecord(admitted))
    I-->>D: InflightRecord
    D->>R: get(worker)
    R-->>D: None（未在册）
    D->>CFG: 查 worker profile(worker) 与允许根目录
    CFG-->>D: WorkerProfile(runtime, capabilities) 或不存在
    D->>R: page(AgentQuery(profile, workspace, state=idle))
    R-->>D: AgentPage（无同 profile、同 workspace 的可用 worker）
    D->>I: 分配 agent_id，记录 phase=admitted
    I-->>D: agent_id 与预留
    D->>WA: open_worker(agent_id, profile, workspace, meta)
    WA-->>D: SessionHandle(session_id, runtime, workspace)
    D->>I: 保存 handle，phase=session_ready
    D->>R: register(AgentDescriptor, meta)
    R-->>D: Ack（idle、hibernated=false）
    D->>R: occupy(agent_id, task_id, meta)
    R-->>D: true
    D->>I: phase=occupied
    D->>WA: prompt(handle, brief, meta, task_id, timeout_s)
    WA-->>D: PromptTicket(round_id, deadline_at)
    D->>I: phase=prompted
    D->>K: transition(task_id, running, cause, at, meta, assignee)
    K-->>D: TaskEvent(running)
    D->>I: phase=running，建 RoundWatch
    D->>T: arm(ROUND_TIMEOUT)，保留 DEADLINE
    T-->>D: TimerEntry
    D->>A: emit(AuditRecord(sched.dispatch))
    D-->>C: DispatchOutcome(dispatched, agent_id)
```

1. `queue_pump` 把 `task_id` 与 `RequestMeta` 交给 `dispatch`，输入是到期队列项对应的任务与本次请求的追踪号。
2. `dispatch` 向 `queue_index` 调 `claim(task_id)`，输入是任务号；`claim` 出队并返回条目或空。
3. `queue_index` 返回 `QueueEntry(worker, workspace, deadline, dispatch_tries)`；空时以任务账本为准重建条目后继续。
4. `dispatch` 向任务账本 `task(task_id)` 读取任务，输入是第 3 步确认的任务号。
5. 任务账本返回 `Task(queued, spec)`；`dispatch` 确认任务仍是 `queued`。
6. `dispatch` 向 `inflight_table` 写入 `InflightRecord(phase=admitted)`，输入是第 3 步条目与第 5 步任务。
7. `inflight_table` 返回 `InflightRecord`；同一任务已有在飞记录时返回 `inflight` 不再继续。
8. `dispatch` 向注册表 `get(worker)`，输入是 `QueueEntry.worker`，判断该名字是否已有在册 worker。
9. 注册表返回 `None`（未在册），说明需要按 hub 配置的 worker profile 解释；若描述符存在则走 8.2 / 8.3。
10. `dispatch` 读 hub 配置的 worker profile 与允许根目录，输入是第 8 步的名字与第 5 步的 workspace，输出匹配的 `WorkerProfile`（含 `runtime` 与能力）或不存在。
11. hub 配置返回 `WorkerProfile(runtime, capabilities)` 或不存在；profile 不存在按 `not_registered` 拒绝，能力不覆盖按 `capability` 拒绝，workspace 不在允许根目录按 `workspace` 拒绝。
12. `dispatch` 调注册表 `page(AgentQuery(profile=name, workspace=task.workspace, state=idle))`，输入是第 11 步的 profile 名与第 5 步 workspace，查询同 profile、同 workspace 的空闲 / 休眠 worker。
13. 注册表返回 `AgentPage`；调度核心过滤掉能力覆盖不足与被回收预留的 worker 后没有可用项，确认需要新建 worker（有可用项则走 8.2 / 8.3 的复用或恢复路径）。
14. `dispatch` 调 `AgentId 分配器` 分配一个未占用的 `agent_id`，向 `inflight_table` 写入第 14 步前的 `InflightRecord(phase=admitted, agent_id, target_kind=profile)`。
15. `inflight_table` 返回 `agent_id` 与预留确认。
16. `dispatch` 调 worker 适配器 `open_worker(agent_id, profile, workspace, meta)`，输入是第 14 步的 `agent_id`、第 11 步的 profile、第 5 步的 workspace 与本次 `meta`；不传 SDK 启动参数，由适配器按 profile 映射拉起。
17. worker 适配器返回 `SessionHandle(session_id, runtime, workspace)`；启动失败按 `offline` 退避重试，不注册半成品。
18. `dispatch` 把 handle 写入 `runtime_table` 并把 `InflightRecord.phase` 置为 `session_ready`，同时标记 `newly_created=true`。
19. `dispatch` 调注册表 `register(AgentDescriptor, meta)`，输入是第 17 步 `SessionHandle` 与第 11 步 profile 构造的描述符（`profile`、`runtime`、`workspace`、`capabilities`、`role=worker`、`session_id`；注册表固定写 `idle`、`hibernated=false`、`current_task=None`）。
20. 注册表返回 `Ack`；登记失败时按 9.1 结束新 runtime 并按 `offline` 或终态处理。
21. `dispatch` 调注册表 `occupy(agent_id, task_id, meta)`，输入是第 19 步登记的 `agent_id` 与任务号。
22. 注册表返回 `true`；占用失败按 `busy` 回滚，不调 `release`，并清理预留。
23. `dispatch` 更新 `InflightRecord.phase=occupied`。
24. `dispatch` 调 worker 适配器 `prompt(handle, brief, meta, task_id, timeout_s)`，输入是第 17 步的句柄、第 5 步任务构造的派活 brief、`task_id` 与配置的轮次超时建议。
25. worker 适配器返回 `PromptTicket(round_id, deadline_at)`。
26. `dispatch` 更新 `InflightRecord.phase=prompted`。
27. `dispatch` 调任务账本 `transition(task_id, running, cause, at, meta, assignee=agent_id)`，输入是第 25 步确认后的任务号与目标。
28. 任务账本返回 `TaskEvent(running)`。
29. `dispatch` 把 `InflightRecord.phase` 置为 `running`，创建 `RoundWatch`，删除在飞记录。
30. `dispatch` 向 `timer_service` arm `ROUND_TIMEOUT`，输入是第 5 步任务的截止时间与第 25 步回执的轮次截止时间。
31. `timer_service` 返回 `TimerEntry`。
32. `dispatch` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.dispatch)`，参数含 `task_id`、`agent_id`、`profile`、`workspace`、`created_runtime=true` 与 `round_id`，不含任务正文。
33. `dispatch` 把 `DispatchOutcome(dispatched, agent_id)` 返回给 `queue_pump`。

### 8.5 on_round_finished

过程：一次轮次结束回调；调用方：worker 适配器；输入：`RoundOutcome`；输出：无（同步处理并排后续动作）。

```mermaid
sequenceDiagram
    autonumber
    participant WA as worker 适配器
    participant S as on_round_finished
    participant W as round_watch
    participant K as 任务账本
    participant R as 注册表
    participant T as timer_service
    participant M as MCP 工具面
    participant A as 审计日志

    WA->>S: on_round_finished(outcome)
    S->>W: lookup(outcome.task_id, outcome.round_id)
    W-->>S: RoundWatch 或空
    S->>K: task(outcome.task_id)
    K-->>S: Task(state)
    alt stop_reason=end_turn 且任务仍 running
        S->>T: disarm(ROUND_TIMEOUT)，保留 DEADLINE
        T-->>S: 定时器已解除
        S->>A: emit(AuditRecord(sched.round))
    else 轮次以失败结束且任务仍 running
        S->>K: transition(task_id, failed, cause, at, meta)
        K-->>S: TaskEvent(failed)
        S->>R: release(agent_id, meta)
        R-->>S: Ack
        S->>S: 清 RoundWatch；runtime 仍运行则建立回收宽限
        S->>T: arm(RECLAIM, grace_at)
        T-->>S: TimerEntry
        S->>K: append_lead_trigger(user_task_id, task_id, TASK_FAILED, at, meta)
        K-->>S: LeadTrigger
        S->>S: 排 lead 投递泵（单飞）
        S->>M: wake_task(task_id, TaskView)
        S->>A: emit(AuditRecord(sched.fail))
    end
```

1. worker 适配器把本次 `RoundOutcome`（含 `task_id`、`agent_id`、`session_id`、`stop_reason`、`error`、`round_id`、`trace_id`、`finished_at`）交给 `on_round_finished`。
2. `on_round_finished` 用第 1 步的 `outcome.task_id` 与 `outcome.round_id` 向 `round_watch` 查询当前轮次观察记录。
3. `round_watch` 返回匹配的 `RoundWatch` 或空；空、轮次号不匹配或任务已终态时忽略并记日志（幂等分支见 7.3）。
4. `on_round_finished` 调任务账本 `task(outcome.task_id)`，输入是第 1 步的任务号，确认任务当前状态。
5. 任务账本返回 `Task(state)`；只有仍为 `running` 的任务需要收尾，其余状态只清理内存后返回。
6. 若第 5 步状态为 `running` 且 `outcome.stop_reason = end_turn`，轮次正常结束：任务保持 `running` 等待 `task.complete`，`on_round_finished` 通知 `timer_service` 解除第 3 步观察记录对应的 `ROUND_TIMEOUT` 并保留 `DEADLINE`。
7. `timer_service` 接受解除；后续仍会在截止到期时触发；任务要等 `task.complete`、`cancel` 或超时离开 `running`。
8. `on_round_finished` 对 `end_turn` 分支向审计日志投递 `AuditRecord(layer=sched, kind=sched.round)`，记 `task_id`、`round_id` 与 `stop_reason`。
9. 若第 5 步状态为 `running` 且 `outcome.stop_reason` 属于 `error` / `cancelled`（非调度核心发起）/ `max_tokens` / `max_turns`，`on_round_finished` 调任务账本 `transition(task_id, failed, cause, at, meta)`，输入是第 1 步任务号与按原因选择的 cause（`round_error` / `round_cancelled` / `round_limit`）。
10. 任务账本返回 `TaskEvent(failed)`，任务进入终态。
11. `on_round_finished` 调注册表 `release(agent_id, meta)`，输入是第 3 步 `RoundWatch.agent_id`，清空占用、保留 `session_id` 与 `hibernated`（此时 runtime 仍运行，行回到 `idle` + `hibernated=false`）。
12. 注册表返回 `Ack`；释放失败只记日志，不改变已定终态。
13. `on_round_finished` 从 `round_watch` 删除该任务的轮次观察记录；worker runtime 仍在运行时为 `runtime_table` 建立回收宽限，随后把回收宽限交给第 14 步。
14. `on_round_finished` 向 `timer_service` arm 一个 `RECLAIM` 定时器，输入是第 11 步释放的 `agent_id` 与宽限到期时间。
15. `timer_service` 返回 `TimerEntry`；宽限到达且没有新任务时由 8.12 结束 runtime 并置休眠。
16. `on_round_finished` 调任务账本 `append_lead_trigger(user_task_id, task_id, TASK_FAILED, at, meta)`，输入是第 5 步任务所属用户任务与第 1 步任务号（用户任务仍 `open` 时账本才生成）。
17. 任务账本返回 `LeadTrigger`；用户任务非 `open` 时账本不生成，写入被跳过。
18. `on_round_finished` 把第 17 步的触发排入 `lead_delivery_pump`（单飞），不等待投递结果。
19. `on_round_finished` 调 MCP 工具面 `wake_task(task_id, TaskView)`，输入是第 9 步后的任务快照与事件，唤醒 `task.wait` 等待者。
20. `on_round_finished` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.fail)`，参数含 `task_id`、`agent_id`、`cause` 与 `round_id`。

### 8.6 on_worker_idle

过程：一次 worker 空闲回调；调用方：worker 适配器；输入：`AgentId` 与 `idle_at`；输出：无（同步处理，记录空闲并评估回收宽限）。

```mermaid
sequenceDiagram
    autonumber
    participant WA as worker 适配器
    participant S as on_worker_idle
    participant R as 注册表
    participant I as runtime_table / 回收状态
    participant T as timer_service

    WA->>S: on_worker_idle(agent_id, idle_at)
    S->>R: get(agent_id)
    R-->>S: AgentDescriptor(state, hibernated, current_task)
    S->>I: 记录 idle_at；查询回收状态与预留
    I-->>S: WorkerRuntimeState 或空
    S->>S: 无占用、runtime 运行且未休眠时建立或复用回收宽限
    S->>T: arm(RECLAIM, grace_at)（若尚未到期）
    T-->>S: TimerEntry
    S->>I: 宽限已到达且无新任务时移交 reclaim_worker
    I-->>S: 已移交或等待定时器
    S-->>WA: None
```

1. worker 适配器把空闲 worker 的 `agent_id` 与空闲时间 `idle_at` 交给 `on_worker_idle`。
2. `on_worker_idle` 调注册表 `get(agent_id)`，输入是第 1 步的 `agent_id`，取当前 `state`、`hibernated` 与 `current_task`。
3. 注册表返回 `AgentDescriptor(state, hibernated, current_task)`；不在册、`offline`、`hibernated=true` 或报告与当前描述符不一致时忽略并记日志。
4. `on_worker_idle` 在 `runtime_table` 记录第 1 步的 `idle_at` 并查询该 worker 的回收状态与 `agent_reserve` 预留，输出 `WorkerRuntimeState` 或空。
5. `runtime_table` 返回 `WorkerRuntimeState` 或空；仍持有 `current_task` 时只保留 `idle_at`，不建立回收宽限。
6. `on_worker_idle` 按第 3、5 步判断：没有占用、runtime 仍在运行（`hibernated=false` 且有 handle）、没有回收预留时，建立或复用回收宽限；否则只记录空闲时间。
7. `on_worker_idle` 向 `timer_service` arm 一个 `RECLAIM` 定时器（已有未到期宽限时不重复 arm），输入是 `agent_id` 与第 6 步得到的宽限到期时间。
8. `timer_service` 返回 `TimerEntry`；宽限到达且没有新任务时由 8.12 结束 runtime 并置休眠。
9. 若第 6 步发现宽限已到达且没有新任务，`on_worker_idle` 把该 worker 移交 `reclaim_worker`（同一 `"reclaim"` 预留保证只回收一次），然后返回；否则只等待定时器。
10. `runtime_table` 返回移交确认或等待定时器的结果；已移交时由 8.12 的异步收尾结束 runtime 并置休眠。
11. `on_worker_idle` 向 worker 适配器返回 `None`；任务状态不变，回收结果由 8.12 的异步收尾体现。

### 8.7 on_worker_lost

过程：一次 worker runtime 丢失回调，worker 仍持有活动任务；调用方：worker 适配器；输入：`AgentId`、原因与 `recoverable`；输出：无（同步处理）。

```mermaid
sequenceDiagram
    autonumber
    participant WA as worker 适配器
    participant S as on_worker_lost
    participant R as 注册表
    participant K as 任务账本
    participant I as 轮次 / 问题 / runtime 表
    participant M as MCP 工具面
    participant A as 审计日志

    WA->>S: on_worker_lost(agent_id, reason, recoverable)
    S->>R: get(agent_id)
    R-->>S: AgentDescriptor(state, hibernated, current_task)
    S->>K: task(current_task)
    K-->>S: Task(state, user_task_id)
    alt recoverable=true 且任务为 running 或 blocked
        S->>R: mark_hibernated(agent_id, meta)
        R-->>S: Ack
        S->>K: transition(task_id, failed, cause=worker_lost, at, meta, assignee)
        K-->>S: TaskEvent(failed)
        S->>R: release(agent_id, meta)
        R-->>S: Ack
        S->>I: 清 RoundWatch / QuestionWatch / handle / 回收预留
        S->>K: append_lead_trigger(user_task_id, task_id, TASK_FAILED, at, meta)
        K-->>S: LeadTrigger
        S->>S: 排 lead 投递泵（单飞）
        S->>M: wake_task(task_id, TaskView)
        S->>A: emit(AuditRecord(sched.fail))
    else recoverable=false 且任务为 running 或 blocked
        S->>R: mark_offline(agent_id, reason, meta)
        R-->>S: Ack
        S->>K: transition(task_id, failed, cause=worker_lost, at, meta, assignee)
        K-->>S: TaskEvent(failed)
        S->>I: 清 RoundWatch / QuestionWatch / handle / 回收预留
        S->>K: append_lead_trigger(user_task_id, task_id, TASK_FAILED, at, meta)
        K-->>S: LeadTrigger
        S->>S: 排 lead 投递泵（单飞）
        S->>M: wake_task(task_id, TaskView)
        S->>A: emit(AuditRecord(sched.fail))
    end
```

1. worker 适配器把丢失 worker 的 `agent_id`、`reason` 与 `recoverable` 交给 `on_worker_lost`。
2. `on_worker_lost` 调注册表 `get(agent_id)`，输入是第 1 步的 `agent_id`，输出当前 worker 描述符。
3. 注册表返回 `AgentDescriptor(state, hibernated, current_task)`；不在册或已 `offline` 时忽略；本图假设 `current_task` 非空，无活动任务分支见 7.5。
4. `on_worker_lost` 用第 3 步的 `current_task` 调任务账本 `task(task_id)`，输出任务当前状态与所属用户任务。
5. 任务账本返回 `Task(state, user_task_id)`；任务已终态时不再迁移，只改 worker 状态并清表（`done` 竞态见 7.5）。
6. `recoverable=true` 时，`on_worker_lost` 调注册表 `mark_hibernated(agent_id, meta)`，输入是第 1 步的 `agent_id` 与任务收尾用的 `meta`；行保持 `busy` 并置 `hibernated=true`。
7. 注册表返回 `Ack`；之后的任务失败与释放会把它带到 `idle` + `hibernated=true`。
8. `on_worker_lost` 调任务账本 `transition(task_id, failed, cause=worker_lost, at, meta, assignee=agent_id)`，输入是第 3 步任务号与第 1 步 worker。
9. 任务账本返回 `TaskEvent(failed)`，任务进入终态。
10. `on_worker_lost` 调注册表 `release(agent_id, meta)`，清空 `current_task` 并把行置为 `idle`；因第 6 步已置休眠，行保持 `idle` + `hibernated=true`，`session_id` 保留供恢复。
11. 注册表返回 `Ack`；释放失败只记日志。
12. `on_worker_lost` 清理第 3 步任务的 `RoundWatch`、`QuestionWatch`、该 worker 的回收定时器与预留，并清空 `runtime_table` 的 handle。
13. `on_worker_lost` 调任务账本 `append_lead_trigger(user_task_id, task_id, TASK_FAILED, at, meta)`，输入是第 5 步用户任务与第 3 步任务号。
14. 任务账本返回 `LeadTrigger`；用户任务非 `open` 时账本不生成，写入被跳过。
15. `on_worker_lost` 把第 14 步的触发排入 `lead_delivery_pump`（单飞），不等待投递结果。
16. `on_worker_lost` 调 MCP 工具面 `wake_task(task_id, TaskView)`，输入是第 8 步后的任务快照与事件，唤醒 `task.wait` 等待者。
17. `on_worker_lost` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.fail)`，参数含 `task_id`、`agent_id`、`reason` 与 `cause=worker_lost`。
18. `recoverable=false` 时，`on_worker_lost` 改为调注册表 `mark_offline(agent_id, reason, meta)`，输入是第 1 步的 `agent_id` 与原因；注册表清空 `current_task`、`session_id` 与 `hibernated`，保留 `profile` / `runtime` / `workspace`。
19. 注册表返回 `Ack`；此时占用已被清空，后续不再调用 `release`。
20. `on_worker_lost` 调任务账本 `transition(task_id, failed, cause=worker_lost, at, meta, assignee=agent_id)`，输入是第 3 步任务号与第 1 步 worker。
21. 任务账本返回 `TaskEvent(failed)`，任务进入终态。
22. `on_worker_lost` 清理第 3 步任务的 `RoundWatch`、`QuestionWatch`、该 worker 的回收定时器与预留，并清空 `runtime_table` 的 handle。
23. `on_worker_lost` 调任务账本 `append_lead_trigger(user_task_id, task_id, TASK_FAILED, at, meta)`，输入是第 5 步用户任务与第 3 步任务号。
24. 任务账本返回 `LeadTrigger`；用户任务非 `open` 时账本不生成。
25. `on_worker_lost` 把第 24 步的触发排入 `lead_delivery_pump`（单飞）。
26. `on_worker_lost` 调 MCP 工具面 `wake_task(task_id, TaskView)`，输入是第 20 步后的任务快照与事件。
27. `on_worker_lost` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.fail)`，参数含 `task_id`、`agent_id`、`reason` 与 `cause=worker_lost`；`recoverable=false` 的离线事实另由 `sched.offline`（无活动任务时）或本次失败记录体现。

### 8.8 track_question

过程：一次权限 / 原生提问升级登记；调用方：worker 适配器；输入：`ask`、`task_id`、`agent_id`、`session_id`、`trace_id`；输出：无（同步处理）。

```mermaid
sequenceDiagram
    autonumber
    participant WA as worker 适配器
    participant S as track_question
    participant Q as question_index
    participant K as 任务账本
    participant A as 审计日志

    WA->>S: track_question(ask, task_id, agent_id, session_id, trace_id)
    S->>K: task(task_id)
    K-->>S: Task(state)
    S->>S: 任务仍 running、question_id 未登记、容量足够
    S->>Q: put(QuestionWatch)
    Q-->>S: QuestionWatch
    S->>K: user_task(user_task_id)
    K-->>S: UserTask(state)
    S->>K: append_lead_trigger(user_task_id, task_id, AWAITING_DECISION, at, meta)
    K-->>S: LeadTrigger
    S->>S: 排 lead 投递泵（单飞）
    S->>A: emit(AuditRecord(sched.question))
    S-->>WA: None
```

1. worker 适配器把升级中的 `ask`、所属 `task_id`、`agent_id`、`session_id` 与升级 `trace_id` 交给 `track_question`。
2. `track_question` 调任务账本 `task(task_id)`，输入是第 1 步的 `task_id`，确认任务仍是活动任务。
3. 任务账本返回 `Task(state)`；任务已终态、已 `blocked` 或已不在 `running` 时忽略并记日志。
4. `track_question` 检查第 1 步 `ask.question_id` 未登记且任务仍 `running`；重复问题按 7.6 处理，超过告警阈值只记日志、不拒绝登记。
5. `track_question` 向 `question_index` 写入 `QuestionWatch(question_id, task_id, agent_id, session_id, ask, expires_at, trace_id)`，输入是第 1 步参数与第 3 步任务。
6. `question_index` 返回 `QuestionWatch`；之后由 worker 适配器共享待决策层负责到期判定并在超时时回调 `on_question_timeout`。
7. `track_question` 调任务账本 `user_task(user_task_id)`，输入是第 3 步任务所属用户任务，判断是否仍 `open`。
8. 任务账本返回 `UserTask(state)`。
9. `track_question` 调任务账本 `append_lead_trigger(user_task_id, task_id, AWAITING_DECISION, at, meta)`，输入是第 7 步的用户任务、第 1 步的任务号与生成时间；同一 `question_id` 至多一条触发。
10. 任务账本返回 `LeadTrigger`；用户任务非 `open` 时账本不生成，登记 `trigger_guard.question_triggered` 前先确认写入成功。
11. `track_question` 把第 10 步的触发排入 `lead_delivery_pump`（单飞），不等待投递结果。
12. `track_question` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.question)`，参数含 `task_id`、`agent_id`、`question_id` 与 `trigger_seq`，不含问题正文。
13. `track_question` 返回 `None` 给 worker 适配器；权限 / 原生提问的应答仍由 worker 适配器待决策层与 MCP 工具面 `ask.*` 处理。

### 8.9 on_question_timeout

过程：一次权限 / 原生提问超时交接；调用方：worker 适配器；输入：`QuestionId`；输出：无（同步处理，异步停止 runtime）。

```mermaid
sequenceDiagram
    autonumber
    participant WA as worker 适配器
    participant S as on_question_timeout
    participant Q as question_index
    participant K as 任务账本
    participant R as 注册表
    participant A as 审计日志

    WA->>S: on_question_timeout(question_id)
    S->>Q: take(question_id)
    Q-->>S: QuestionWatch 或空
    S->>K: task(task_id)
    K-->>S: Task(state)
    S->>K: transition(task_id, blocked, cause=question_timeout, at, meta)
    K-->>S: TaskEvent(blocked)
    S->>S: 关闭 QuestionWatch，删除 RoundWatch，解除 ROUND_TIMEOUT、保留 DEADLINE
    S->>WA: 异步 stop_worker(handle, "permission_timeout", meta)
    WA-->>S: Ack
    S->>R: mark_hibernated(agent_id, meta)
    R-->>S: Ack
    S->>A: emit(AuditRecord(sched.block))
    S-->>WA: None
```

1. worker 适配器共享待决策层已经按拒绝处理并取消当前请求后，把超时的 `question_id` 交给 `on_question_timeout`。
2. `on_question_timeout` 向 `question_index` 取第 1 步的 `QuestionWatch`，输入是 `question_id`。
3. `question_index` 返回匹配的 `QuestionWatch` 或空；空、已关闭或找不到任务时忽略（幂等分支见 7.7）。
4. `on_question_timeout` 调任务账本 `task(task_id)`，输入是第 3 步镜像的 `task_id`。
5. 任务账本返回 `Task(state)`；任务不在 `running` 或已终态时忽略并记日志，不做第二次迁移。
6. `on_question_timeout` 调任务账本 `transition(task_id, blocked, cause=question_timeout, at, meta)`，输入是第 5 步任务号与超时原因；保留 `assignee` 与占用。
7. 任务账本返回 `TaskEvent(blocked)`；任务进入等人状态，仍占用 worker。
8. `on_question_timeout` 关闭第 3 步问题镜像（`outcome=timeout`），删除 `round_watch` 记录，解除 `ROUND_TIMEOUT`、保留 `DEADLINE`；不调注册表 `release`，占用继续由一个活动任务持有。
9. `on_question_timeout` 向事件循环提交异步收尾：调用 worker 适配器 `stop_worker(handle, "permission_timeout", meta)`，输入是第 3 步的 `agent_id` 与 `session_id` 对应的句柄。
10. worker 适配器返回 `Ack`；失败时保持 `busy` 并按退避 arm `STOP_RETRY`，不伪造休眠。
11. `on_question_timeout` 收到成功回执后调注册表 `mark_hibernated(agent_id, meta)`，输入是第 3 步的 `agent_id`；行保持 `busy` 并置 `hibernated=true`。
12. 注册表返回 `Ack`；worker 保留会话供恢复，任务继续占用该 worker。
13. `on_question_timeout` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.block)`，参数含 `task_id`、`agent_id`、`question_id` 与 `cause=question_timeout`。
14. `on_question_timeout` 返回 `None` 给 worker 适配器；不重复写 `awaiting_decision`（第 8.8 节已经写过），也不调用 `wake_task`。

### 8.10 cancel

过程：一次 lead 撤回（任务 `running` 的路径）；调用方：MCP 工具面 `task.cancel` 处理器；输入：`task_id`、`reason` 与 `RequestMeta`；输出：`Ack`。

```mermaid
sequenceDiagram
    autonumber
    participant M as MCP 工具面
    participant S as cancel
    participant K as 任务账本
    participant Q as queue_index
    participant WA as worker 适配器
    participant R as 注册表
    participant I as 轮次 / 问题 / runtime 表
    participant M2 as MCP wake_task
    participant A as 审计日志

    M->>S: cancel(task_id, reason, meta)
    S->>K: task(task_id)
    K-->>S: Task(state=running, assignee)
    S->>Q: remove(task_id)
    Q-->>S: 已移除或本来没有
    S->>K: transition(task_id, cancelled, cause, at, meta)
    K-->>S: TaskEvent(cancelled)
    S->>WA: stop_worker(handle, "cancel", meta)
    WA-->>S: Ack
    S->>R: release(agent_id, meta)
    R-->>S: Ack
    S->>R: mark_hibernated(agent_id, meta)
    R-->>S: Ack
    S->>I: 清理 RoundWatch / QuestionWatch / 定时器 / 回收预留
    S->>K: user_task(user_task_id)
    K-->>S: UserTask(state)
    S->>K: append_lead_trigger(user_task_id, task_id, TASK_CANCELLED, at, meta)
    K-->>S: LeadTrigger
    S->>S: 排 lead 投递泵（单飞）
    S->>M2: wake_task(task_id, TaskView)
    S->>A: emit(AuditRecord(sched.cancel))
    S-->>M: Ack(ok=true)
```

1. MCP `task_cancel` 处理器把 `task_id`、`reason` 与 `RequestMeta` 交给 `cancel`。
2. `cancel` 调任务账本 `task(task_id)`，输入是第 1 步的任务号，确认任务当前状态。
3. 任务账本返回 `Task(state=running, assignee)`；任务已终态时按 7.8 返回 `conflict`，不进入后续步骤；`queued` / `blocked` 分支见 7.8。
4. `cancel` 向 `queue_index` 调 `remove(task_id)`，输入是第 1 步的任务号，删除可能存在的队列项。
5. `queue_index` 返回「已移除或本来没有」；这一步对 `running` / `blocked` 任务是空操作。
6. `cancel` 调任务账本 `transition(task_id, cancelled, cause, at, meta)`，输入是第 1 步任务号与原因；先迁移可避免等待停止期间被 `task.complete` 抢先。
7. 任务账本返回 `TaskEvent(cancelled)`，任务进入终态。
8. `cancel` 调 worker 适配器 `stop_worker(handle, "cancel", meta)`，输入是第 3 步任务当前 `assignee` 对应 worker 的句柄与第 1 步原因；结束 runtime、保留会话。
9. worker 适配器返回 `Ack`；失败（`unavailable` / `timeout`）也继续释放与账本取消，不把状态留在 `running`，并在释放后建立回收宽限重试结束 runtime。
10. `cancel` 调注册表 `release(agent_id, meta)`，输入是第 3 步任务的 `assignee`；清空占用并把 `busy` 回到 `idle`，保留 `session_id` 与 `hibernated`；队列任务没有占用时跳过此步。
11. 注册表返回 `Ack`；释放失败只记日志。
12. `cancel` 调注册表 `mark_hibernated(agent_id, meta)`，输入是第 3 步的 `assignee`；只有第 9 步 `stop_worker` 成功（runtime 已结束）时才调用，行变为 `idle` + `hibernated=true`；`blocked` 已休眠或停止失败路径按 7.8 处理。
13. 注册表返回 `Ack`；之后 worker 可在 `agent.list` 显示为空闲可恢复。
14. `cancel` 清理该任务的 `RoundWatch`、`QuestionWatch`、定时器与 `runtime_table` 中的回收状态 / 预留；保留句柄直到 runtime 确认结束，结束后按第 9 步结果清空。
15. `cancel` 调任务账本 `user_task(user_task_id)`，输入是第 3 步任务所属用户任务。
16. 任务账本返回 `UserTask(state)`；只有仍为 `open` 时后续写触发。
17. `cancel` 调任务账本 `append_lead_trigger(user_task_id, task_id, TASK_CANCELLED, at, meta)`，输入是第 15 步的用户任务与第 1 步任务号。
18. 任务账本返回 `LeadTrigger`；用户任务非 `open` 时账本不生成。
19. `cancel` 把第 18 步触发排入 `lead_delivery_pump`（单飞），不等待投递结果。
20. `cancel` 调 MCP 工具面 `wake_task(task_id, TaskView)`，输入是第 7 步后的任务快照与事件。
21. `cancel` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.cancel)`，参数含 `task_id`、`agent_id` 与 `reason`。
22. `cancel` 把 `Ack(ok=true)` 返回给 MCP 工具面；释放后由 `queue_pump` 视情况推进等待同 worker 的任务。

### 8.11 release_agent

过程：一次 `task.complete` 之后的释放与终态通知；调用方：MCP 工具面 `task.complete` 处理器；输入：`agent_id` 与 `RequestMeta`；输出：无（同步返回，投递异步）。

```mermaid
sequenceDiagram
    autonumber
    participant M as MCP 工具面
    participant S as release_agent
    participant R as 注册表
    participant K as 任务账本
    participant I as 轮次 / 问题 / runtime 表
    participant T as timer_service
    participant M2 as MCP wake_task
    participant A as 审计日志

    M->>S: release_agent(agent_id, meta)
    S->>R: get(agent_id)
    R-->>S: AgentDescriptor(current_task, hibernated)
    S->>K: task(current_task)
    K-->>S: Task(state=done, user_task_id)
    S->>K: result(task_id)
    K-->>S: TaskResult
    S->>R: release(agent_id, meta)
    R-->>S: Ack
    S->>K: user_task(user_task_id)
    K-->>S: UserTask(state)
    S->>K: append_lead_trigger(user_task_id, task_id, TASK_DONE, at, meta)
    K-->>S: LeadTrigger(seq)
    S->>S: 排 lead 投递泵（单飞）
    S->>I: 清理 RoundWatch / QuestionWatch / 定时器
    S->>T: arm(RECLAIM, grace_at)（runtime 仍运行时）
    T-->>S: TimerEntry
    S->>M2: wake_task(task_id, TaskView)
    S->>A: emit(AuditRecord(sched.release))
    S-->>M: None
```

1. MCP `task_complete` 处理器在任务账本 `attach_result` 已写入 `done` 之后，把 `agent_id` 与 `RequestMeta` 交给 `release_agent`。
2. `release_agent` 调注册表 `get(agent_id)`，输入是第 1 步的 `agent_id`，取当前 `current_task` 与 `hibernated`。
3. 注册表返回 `AgentDescriptor(current_task, hibernated)`；`current_task` 为空、不在册或已离线时直接返回（幂等分支见 7.9）。
4. `release_agent` 调任务账本 `task(task_id)`，输入是第 3 步的 `current_task`，确认任务状态与所属用户任务。
5. 任务账本返回 `Task(state=done, user_task_id)`；任务不是 `done` 时按 7.9 只释放并记日志或只记录异常。
6. `release_agent` 调任务账本 `result(task_id)`，输入是第 4 步的任务号，读已写入的结果。
7. 任务账本返回 `TaskResult`；结果只用于组装 `LeadNotice`，不复制到调度核心内存。
8. `release_agent` 调注册表 `release(agent_id, meta)`，输入是第 1 步的 `agent_id`，清空占用并保留 `session_id` 与 `hibernated`。
9. 注册表返回 `Ack`；释放失败只记日志。
10. `release_agent` 调任务账本 `user_task(user_task_id)`，输入是第 5 步任务的所属用户任务。
11. 任务账本返回 `UserTask(state)`；只有仍为 `open` 时后续写触发。
12. `release_agent` 调任务账本 `append_lead_trigger(user_task_id, task_id, TASK_DONE, at, meta)`，输入是第 10 步用户任务与第 4 步任务号。
13. 任务账本返回 `LeadTrigger(seq)`；用户任务非 `open` 时账本不生成。
14. `release_agent` 把第 13 步的触发排入 `lead_delivery_pump`（单飞），不等待投递结果。
15. `release_agent` 清理该任务的 `RoundWatch`、`QuestionWatch` 与定时器，并清空 `runtime_table` 中该任务相关的回收状态 / 预留。
16. 若第 3 步 `hibernated=false` 且 worker runtime 仍在运行，`release_agent` 向 `timer_service` arm `RECLAIM` 宽限，输入是第 1 步 `agent_id` 与宽限到期时间。
17. `timer_service` 返回 `TimerEntry`；宽限到达且没有新任务时由 8.12 结束 runtime 并置休眠；`hibernated=true` 时不建宽限。
18. `release_agent` 调 MCP 工具面 `wake_task(task_id, TaskView)`，输入是第 4 步任务快照与事件，唤醒 `task.wait` 等待者；这一步不依赖投递结果。
19. `release_agent` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.release)`，参数含 `task_id`、`agent_id` 与 `trigger_seq`。
20. `release_agent` 返回 `None` 给 MCP 工具面；投递泵与回收定时器在事件循环上继续执行。

### 8.12 回收与休眠（内部 RECLAIM）

过程：一条回收宽限到期的定时器事件，没有新任务占用；调用方：`on_timer`（由 `timer_service` 交回事件循环）；输入：`AgentId` 与宽限到期；输出：无（异步结束 runtime 并 `mark_hibernated`）。

```mermaid
sequenceDiagram
    autonumber
    participant T as timer_service
    participant S as on_timer / reclaim_worker
    participant R as 注册表
    participant I as runtime_table / agent_reserve
    participant WA as worker 适配器
    participant A as 审计日志

    T->>S: on_timer(RECLAIM, agent_id)
    S->>R: get(agent_id)
    R-->>S: AgentDescriptor(state=idle, hibernated=false, current_task=None)
    S->>I: 加回收预留 "reclaim" 并取 handle
    I-->>S: SessionHandle
    S->>WA: stop_worker(handle, "hibernate", meta)
    WA-->>S: Ack
    S->>R: mark_hibernated(agent_id, meta)
    R-->>S: Ack
    S->>I: 清 handle、宽限与回收预留
    S->>A: emit(AuditRecord(sched.hibernate))
    S-->>T: None
```

1. `timer_service` 到期后把 `TimerEntry(RECLAIM, agent_id)` 交回事件循环的 `on_timer`，由 `on_timer` 交给 `reclaim_worker`。
2. `reclaim_worker` 调注册表 `get(agent_id)`，输入是第 1 步的 `agent_id`，确认 worker 当前状态。
3. 注册表返回 `AgentDescriptor(state=idle, hibernated=false, current_task=None)`；已被新任务占用、已休眠、离线或状态不一致时放弃本次回收并清理定时器（新任务占用时回收取消）。
4. `reclaim_worker` 在 `runtime_table` 与 `agent_reserve` 写入 `"reclaim"` 预留并取该 worker 的 `SessionHandle`，输入是第 3 步的 `agent_id`；这一步阻止并发派发选中该 worker。
5. `runtime_table` 返回 `SessionHandle`；句柄缺失时只清预留并记录异常，不伪造结束成功。
6. `reclaim_worker` 调 worker 适配器 `stop_worker(handle, "hibernate", meta)`，输入是第 5 步句柄与回收原因 `hibernate`。
7. worker 适配器返回 `Ack`；结束后会话历史由 SDK 持久化存储保留；失败时清预留、保留 `idle` + `hibernated=false`，按退避重新 arm `RECLAIM`。
8. `reclaim_worker` 调注册表 `mark_hibernated(agent_id, meta)`，输入是第 3 步的 `agent_id`；行保持 `idle` 并置 `hibernated=true`，`session_id` 保留。
9. 注册表返回 `Ack`；之后 worker 在 `agent.list` 显示为空闲且可恢复。
10. `reclaim_worker` 清空 `runtime_table` 的 handle、宽限与 `reclaim_attempts`，并清除 `agent_reserve` 的 `"reclaim"` 预留。
11. `reclaim_worker` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.hibernate)`，参数含 `agent_id`、`profile`、`workspace` 与 `reason=hibernate`。
12. `reclaim_worker` 返回 `None`；worker 等待 lead 点名后由 8.3 恢复，或保持休眠供外部查看。

### 8.13 lead 触发投递（内部）

过程：投递泵按 `seq` 取一条未投递触发并交给 lead 注入适配器；调用方：任何写入触发后的调度入口或 `LEAD_RETRY` 定时器；输入：无（从账本读取）；输出：无（单飞异步）。

```mermaid
sequenceDiagram
    autonumber
    participant S as lead_delivery_pump
    participant K as 任务账本
    participant LI as lead 注入适配器
    participant T as timer_service
    participant A as 审计日志

    S->>K: pending_lead_triggers(limit=50)
    K-->>S: 未投递且用户任务 open 的 LeadTrigger 列表
    S->>K: task / user_task / result / events
    K-->>S: 任务、用户任务、结果与状态
    S->>S: 组装 LeadNotice（不落库）
    S->>LI: notify_lead(LeadNotice, meta)
    LI-->>S: LeadDelivery(status=accepted)
    alt status=accepted
        S->>K: mark_lead_trigger_delivered(seq, delivery.at, meta)
        K-->>S: Ack
        S->>A: emit(AuditRecord(layer=lead, kind=lead.trigger.write))
    else status=unavailable
        S->>S: 保留触发，继续按 seq 等待重试
        S->>T: arm(LEAD_RETRY, backoff)
        T-->>S: TimerEntry
    end
```

1. 终态入口、待决策入口、启动唤醒或 `LEAD_RETRY` 到点把触发排入 `lead_delivery_pump`（单飞）后，投递泵调任务账本 `pending_lead_triggers(limit=50)`，输入是 limit，输出按 `seq` 升序、未投递且用户任务仍 `open` 的触发列表。
2. 任务账本返回列表；空列表结束本轮，非空取队首一条（本图继续）。
3. 投递泵调任务账本 `task` / `user_task` / `result` / `events`，输入是第 2 步队首触发的 `task_id` 与 `user_task_id`，读取组装消息所需的当前快照。
4. 任务账本返回任务、用户任务、结果与最近事件；结果只在任务 `done` 时参与组装。
5. 投递泵在内存组装 `LeadNotice`（`user_task_id`、`task_id`、`trigger_seq`、`kind`、`task_state`、完整 `request`、`result`、`reason`、`at`），输入是第 4 步快照，不落库、不保存消息副本。
6. 投递泵调 lead 注入适配器 `notify_lead(LeadNotice, meta)`，输入是第 5 步的 `LeadNotice` 与本次投递 `meta`；适配器把 `LeadNotice` 渲染成 `LeadInjection` 并推给对应插件。
7. lead 注入适配器返回 `LeadDelivery(status=accepted)`；`accepted` 表示 DSH 插件已把消息排入 lead session 下一轮队列，或 Claude Code channel 插件已把通知写入传输层，不表示模型已处理；`unavailable` 表示插件未连接、握手不匹配或写入失败。
8. `status=accepted` 时，投递泵调任务账本 `mark_lead_trigger_delivered(seq, delivery.at, meta)`，输入是第 2 步触发的 `seq` 与第 7 步的接受时间。
9. 任务账本返回 `Ack`；`accepted` 后不再重试，投递泵继续按 `seq` 取下一条。
10. `accepted` 分支下，投递泵向审计日志投递 `AuditRecord(layer=lead, kind=lead.trigger.write)`，记录 `seq`、`user_task_id`、`task_id`、`kind`、`status` 与耗时，正文只记哈希与长度。
11. `status=unavailable` 时，投递泵不标记 `delivered_at`，触发留在 `lead_triggers`，本轮不跳过当前 `seq` 去投后续触发。
12. `unavailable` 分支下，投递泵向 `timer_service` arm 一个 `LEAD_RETRY` 退避定时器，输入是连续失败次数与退避上限，输出 `TimerEntry`。
13. `timer_service` 返回 `TimerEntry`；到点后由 `on_timer` 重新唤醒投递泵，插件连接后即可继续投递。

### 8.14 启动恢复（内部）

过程：hub 启动时把上一运行的活动任务置失败并保留待投递触发；调用方：装配层；输入：启动 `RequestMeta`；输出：`StartupReport`。

```mermaid
sequenceDiagram
    autonumber
    participant ASM as 装配层
    participant S as recover_on_startup
    participant K as 任务账本
    participant A as 审计日志

    ASM->>S: recover_on_startup(meta)
    S->>K: page(TaskFilter(state=running))
    K-->>S: running 任务列表
    S->>K: page(TaskFilter(state=blocked))
    K-->>S: blocked 任务列表
    S->>K: transition(task_id, failed, cause=hub_restart, at, meta, assignee)
    K-->>S: TaskEvent(failed)
    S->>K: user_task(user_task_id)
    K-->>S: UserTask(state)
    S->>K: append_lead_trigger(user_task_id, task_id, TASK_FAILED, at, meta)
    K-->>S: LeadTrigger
    S->>S: 排 lead 投递泵（单飞）
    S->>A: emit(AuditRecord(sched.fail / sched.recover))
    S-->>ASM: StartupReport
```

1. 装配层在打开任务账本与注册表、完成注册表启动复位、构造调度核心后，把启动 `RequestMeta`（`actor = hub`）交给 `recover_on_startup`。
2. `recover_on_startup` 分页调任务账本 `page(TaskFilter(state=running))`，输入是上一运行留下的 `running` 状态过滤，输出这些任务的列表。
3. 任务账本返回 `running` 任务列表；不进入队列，不重建调度内存。
4. `recover_on_startup` 分页调任务账本 `page(TaskFilter(state=blocked))`，输入是上一运行留下的 `blocked` 状态过滤，输出这些任务的列表。
5. 任务账本返回 `blocked` 任务列表；`queued` 任务不被读取或自动派发。
6. 对第 3、5 步的每个任务，`recover_on_startup` 调任务账本 `transition(task_id, failed, cause=hub_restart, at, meta, assignee=task.assignee)`，输入是任务号与保留的原 `assignee`。
7. 任务账本返回 `TaskEvent(failed)`；任务进入终态，保留执行者归因。
8. `recover_on_startup` 调任务账本 `user_task(user_task_id)`，输入是第 6 步任务的所属用户任务，判断是否仍 `open`。
9. 任务账本返回 `UserTask(state)`；只有仍 `open` 时后续写触发，已结束的用户任务跳过。
10. `recover_on_startup` 调任务账本 `append_lead_trigger(user_task_id, task_id, TASK_FAILED, at, meta)`，输入是第 8 步的用户任务与第 6 步任务号。
11. 任务账本返回 `LeadTrigger`；用户任务已结束时返回 `conflict`，调度核心记录并继续下一条任务。
12. `recover_on_startup` 把新写入的触发排入 `lead_delivery_pump`（单飞），同时账本里原有未投递触发保持原样；投递泵在 lead 注入插件连接后按 `seq` 继续投递。
13. `recover_on_startup` 向审计日志投递 `AuditRecord(layer=sched, kind=sched.fail)`（每条失败任务）与一条 `kind=sched.recover` 的启动摘要，记录 `running_failed`、`blocked_failed`、`queued_left` 与 `pending_triggers` 计数，不记任务正文。
14. `recover_on_startup` 把 `StartupReport` 返回给装配层；不自动 resume worker、不创建队列项、不修改注册表行（注册表复位已完成）。

## 9. 处理流程

### 9.1 一次派发的步骤与补偿

```mermaid
flowchart TD
    A["dispatch(task_id, meta)"] --> B{"队列或账本状态可派发？"}
    B -- 否 --> Z["按 terminal / inflight / backoff / rejected 返回 DispatchOutcome"]
    B -- 是 --> C{"worker 是已登记 worker？"}
    C -- 是 --> D{"校验通过？"}
    D -- 否 --> E["按 reason 记 queued 或 rejected；不可重试则终态收尾"]
    D -- 是 --> F{"目标休眠？"}
    F -- 否 --> G["occupy(worker)"]
    F -- 是 --> H["resume_worker；成功则 occupy"]
    H -- 恢复失败 --> I["mark_offline；task failed；写触发"]
    C -- 否 --> J{"hub profile 存在且能力覆盖？"}
    J -- 否 --> E
    J -- 是 --> K{"同 profile、同 workspace 有空闲 / 休眠 worker？"}
    K -- 是 --> F
    K -- 否 --> L["allocate agent_id，open_worker"]
    L -- 失败 --> E
    L -- 成功 --> M["register(AgentDescriptor)；occupy"]
    M -- 失败 --> N["stop_worker；回队或终态收尾"]
    G -- 失败 --> N
    H -- 占用失败 --> N
    G -- 成功 --> O["prompt(handle, brief, task_id)"]
    H -- 成功 --> O
    M -- 成功 --> O
    O -- 失败 --> P["stop_worker；release；回队或终态收尾"]
    O -- 成功 --> Q["transition(task_id, running, assignee)"]
    Q -- 失败 --> P
    Q -- 成功 --> R["建 RoundWatch，arm ROUND_TIMEOUT / 保留 DEADLINE，写 sched.dispatch"]
    R --> Y["DispatchOutcome(dispatched, agent_id)"]
    N --> X["按 reason 回队（可重试）或终态收尾（不可重试 / 耗尽）"]
    E --> X
    I --> X
    Z --> Y
```

派发失败按 `InflightRecord.phase` 与已走步骤决定回滚深度：

| 失败步骤 | 已持有的资源 | 回滚动作 | 任务去向 |
| --- | --- | --- | --- |
| `admit`（校验 / profile / workspace 检查） | 队列项已出队、无占用 | 队列项放回；可重试写退避，不可重试置终态 | 仍 `queued` 或 `failed` |
| `resume_worker` | 无占用、无 handle；worker 行仍 `idle` + `hibernated=true` | 恢复失败调 `mark_offline`；不调 `release` | `failed`（`resume_failed`） |
| `open_worker` | 无占用、无注册表行；可能有半成品 runtime | 启动失败不注册；若已有返回的 handle 且后续步骤失败则 `stop_worker` | 仍 `queued` 或 `failed` |
| `register` / `occupy` | 可能已有新 runtime handle；`occupy` 返回 `false` 时无占用 | `occupy` 失败不调 `release`，清 `agent_reserve`；已登记行保持空闲（`hibernated=false`）并按回收策略结束 runtime 或后续复用；未登记则 `stop_worker` | 仍 `queued` 或 `failed` |
| `prompt` | 已占用、有 handle、可能已开轮次 | `stop_worker(handle, "rollback", meta)`（防御性）→ `release(agent_id, meta)` → 停止成功则 `mark_hibernated`，否则建立回收宽限 → 清 `agent_reserve` → 队列项放回或终态 | 仍 `queued` 或 `failed` |
| `transition(running)` | 已占用、有 handle、轮次已开 | `stop_worker(handle, "rollback", meta)` → `release(agent_id, meta)` → 停止成功则 `mark_hibernated`，否则建立回收宽限 → 清 `agent_reserve` → 队列项放回或终态 | 仍 `queued` 或 `failed` |
| `submit` 入队前校验 | 无 | 不入队、不占用 | 账本仍 `queued`，由 lead 取消或稍后重试 |

三条硬规则：

- `occupy` 返回 `false` 时**不**调 `release`：此时没有拿到占用，`release` 会误清别人可能刚拿到的占用；必须清掉自己的 `agent_reserve`，否则该 worker 会被自己的预留永久挡住。
- `occupy` 返回 `true` 之后的每条失败路径都必须释放；释放失败只记日志，不吞掉原始错误。
- `transition(running)` 成功之前，任务在账本里始终是 `queued`；成功之后才进入 `running`。不存在「账本 `running` 但没发 prompt」或「prompt 已发但账本仍 `queued` 且无人处理」的稳定状态。
- 任何 `stop_worker` 成功但任务未进入 `running` 的路径都必须把 worker 落到 `idle` + `hibernated=true`（保留会话）；停止失败时至少清空占用并建立回收宽限，不留下永久 `busy`。

可重试失败（`busy`、`offline`、`backoff`、runtime 启动 / 恢复暂时不可用、`prompt` 或迁移前的 `unavailable` / `timeout`）只退避重排，不通知 lead；只有不可重试（`not_registered`、`capability`、`workspace`、`resume_failed`、`deadline` 已过）或重试耗尽才置 `failed`、写 `task_failed` 触发并按终态唤醒（`resume_failed` 另把 worker 置 `offline`）。队列项的重试计数与退避见 5.4；派发成功进入 `running` 后的失败不再由派发重试覆盖，而是走 9.3 的收尾。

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

### 9.3 终态、超时、丢失与回收分支

```mermaid
flowchart TD
    A["DEADLINE / ROUND_TIMEOUT / on_round_finished / on_worker_lost / on_question_timeout / reclaim / cancel"] --> B{"任务当前状态"}
    B -- queued --> C["transition(queued→failed)；终态收尾"]
    B -- running --> D{"事件来源"}
    D -- DEADLINE --> E["stop_worker → transition(failed) → release → mark_hibernated → 终态收尾"]
    D -- ROUND_TIMEOUT --> E
    D -- "stop_reason=error/cancelled/max_tokens/max_turns" --> F["transition(failed) → release → 建立回收宽限 → 终态收尾"]
    D -- "stop_reason=end_turn" --> G["保持 running；解除 ROUND_TIMEOUT、保留 DEADLINE"]
    D -- on_worker_lost --> H["mark_hibernated / mark_offline → transition(failed) → 按恢复性 release → 终态收尾"]
    D -- on_question_timeout --> I["transition(blocked) → stop_worker → mark_hibernated；保留占用"]
    D -- cancel --> J["transition(cancelled) → stop_worker → release → mark_hibernated → 终态收尾"]
    B -- blocked --> K{"事件来源"}
    K -- DEADLINE --> L["transition(blocked→failed)；终态收尾"]
    K -- on_worker_lost --> H
    K -- cancel --> J
    B -- 终态 --> M["忽略迟到回调或只清理内存"]
    B -- "on_worker_idle / RECLAIM（worker 空闲且无任务）" --> N["reclaim_worker → mark_hibernated；不改变任务状态"]
    C --> O["终态收尾：写/不写触发、排投递、清表与定时器、wake_task 与审计"]
    E --> O
    F --> O
    H --> O
    J --> O
    L --> O
```

超时、丢失与回收的状态取舍：

| 事件 | 任务置什么 | 理由 | 谁结束 / 停止 worker |
| --- | --- | --- | --- |
| `DEADLINE`，`queued` | `failed` | 截止是 lead 定的交付契约，过期再派发没有意义；`datatype.md` 1.1 明确到期由调度核心置 `failed` | 无 runtime，不需停止 |
| `DEADLINE`，`running` | `failed` | 同上；先请求 `stop_worker` 再迁移，避免 worker 继续跑一个已过期任务 | 调度核心 `expire_task` 调 worker 适配器 |
| `DEADLINE`，`blocked` | `failed` | 截止是任务级契约；`blocked` 等人也不能无限占用 worker | 任务占用的 runtime 若未休眠，调度核心请求结束并释放 |
| `ROUND_TIMEOUT` | `failed` | worker 卡住或轮次失控，结果不可信；`blocked` 只表示等人，不表示执行卡住 | 调度核心 `expire_task` 调 worker 适配器 |
| `stop_reason=end_turn` | 仍 `running` | 结构上「完成只以 `task.complete` 为准」，轮次结束只说明 worker 停下 | 不停止，等 `task.complete`、截止或撤回 |
| `stop_reason=error/cancelled/max_tokens/max_turns` | `failed` | 轮次以失败结束，没有可接收的结果；调度核心自己结束 runtime 导致的 `cancelled` 以任务已终态忽略 | 轮次已结束；runtime 仍运行则建立回收宽限 |
| `on_worker_lost`，`running` / `blocked` | `failed` | 会话 / runtime 已丢失，任务不可能继续；不自动重启，改派由 lead 决定 | 进程已消失，只需改注册表与收尾 |
| 权限 / 原生提问超时 | `blocked` | 缺的是人的决定，不是执行失败；structure 与账本口径都明确置 `blocked` | worker 适配器已按拒绝处理，调度核心请求 `stop_worker` 并 `mark_hibernated` |
| 任务完成释放后回收 | 任务不变（`done`） | 会话保留，进程结束；新任务可恢复 | 调度核心 `reclaim_worker` 调 `stop_worker("hibernate")` → `mark_hibernated` |
| 回收 / 停止失败 | 任务不变；`blocked` 任务保持 | 不能把失败进程假报休眠；保留状态并退避重试 | 回收失败重新 arm `RECLAIM`；`blocked` 停止失败 arm `STOP_RETRY` |

终态收尾由 `finalize_terminal` 统一执行，顺序固定为：任务 `transition` 成功后（`done` 由 `attach_result` 先写入）→ 由各入口完成释放占用 / 置休眠后 → 在用户任务仍 `open` 时写一条对应 kind 的 lead 触发（`trigger_guard` 去重）→ 排 lead 投递泵 → 清理该任务的 `InflightRecord` / `RoundWatch` / `QuestionWatch` 与定时器 → 调用 `wake_task` → 写调度审计。`finalize_terminal` 不负责 `release`、`mark_hibernated` 或 `stop_worker`，这些由各入口按 9.1 / 9.3 的路径先完成，避免把运行时生命周期塞进共享收尾。lead 投递失败不回滚终态；`wake_task` 只看任务终态，不等待 lead 投递成功。`awaiting_decision` 的写入由 `track_question` 完成，待决策超时只把任务置 `blocked`，不额外写触发；`blocked` 不是终态，不调用 `finalize_terminal` 或 `wake_task`。

### 9.4 lead 触发投递

```mermaid
flowchart TD
    A["终态或待决策写入 lead_triggers"] --> B["排入 lead_delivery_pump（单飞）"]
    B --> C["pending_lead_triggers(limit=50)，按 seq 升序（仅未投递且用户任务仍 open）"]
    C --> D{"有未投递项？"}
    D -- 否 --> E["结束本轮投递"]
    D -- 是 --> F["读 task / user_task / result / events，组装 LeadNotice（不落库）"]
    F --> G["notify_lead(notice, meta) → LeadDelivery"]
    G --> H{"LeadDelivery.status"}
    H -- accepted --> I["mark_lead_trigger_delivered(seq, delivery.at, meta)；继续下一项"]
    H -- unavailable --> J["保留在 lead_triggers；arm LEAD_RETRY（指数退避）"]
    I --> D
    J --> E
```

投递泵只从账本读引用并组装 `LeadNotice`，不保存消息副本或通知计数。启动前遗留且用户任务仍 `open` 的未投递触发也会被返回并继续投递；`unavailable` 时触发保留并按 `LEAD_RETRY` 退避重试，`accepted` 后不再重试；插件按 `trigger_seq` 去重兜底重复投递。用户任务结束后未投递的触发不再由 `pending_lead_triggers` 返回，也不投递；账本保留这些行而不提供丢弃接口，相关取舍记在 13.2。没有 `conflict` 状态，也不等待模型处理确认；Claude Code channel 未启用 / 被策略阻止时可能被静默丢弃，hub 按 `accepted` 记录，这是该路径已接受的风险。

## 10. 审计

调度核心只在**成功改变调度状态**后投递一条 `AuditRecord`；失败由调用方按自己的层记录，只读调用不写，回调入队本身不写。

| 字段 | 取值 |
| --- | --- |
| `layer` | `sched`；lead 触发写入记 `lead`（`lead.trigger.write`） |
| `kind` | `sched.submit` / `sched.dispatch` / `sched.requeue` / `sched.release` / `sched.cancel` / `sched.fail` / `sched.block` / `sched.timeout` / `sched.round` / `sched.question` / `sched.offline` / `sched.idle` / `sched.hibernate` / `sched.recover`；另写 `layer = lead` 的 `lead.trigger.write` |
| `actor` | 调用方：`lead`（`task.assign` / `task.cancel`）、`worker_adapter`（轮次、空闲、丢失、待决策与超时回调）、`scheduler`（队列推进、定时器、回收、投递泵与启动恢复） |
| `target` | 被影响的 `agent_id`；无 worker 时为 `ledger` 或 `lead` |
| `task_id` | 本次动作的任务号；`submit` 与恢复动作必填 |
| `user_task_id` | 涉及用户任务时填写 |
| `trace_id` | `meta.trace_id`；回调没有 `meta` 时取 `RoundOutcome.trace_id`、`QuestionWatch.trace_id` 或按入口生成的追踪号 |
| `direction` | `internal` |
| `method` | 产生动作的函数名：`submit`、`dispatch`、`compensate_dispatch`、`cancel`、`release_agent`、`finalize_terminal`、`expire_task`、`reclaim_worker`、`retry_stop`、`recover_on_startup`、`on_round_finished`、`on_worker_idle`、`on_worker_lost`、`track_question`、`on_question_timeout`、`lead_delivery_pump` |
| `args` | 摘要：`{task_id, user_task_id, agent_id, profile, workspace, from_state, to_state, phase, round_id, question_id, trigger_seq, delivery_status, reason, cause, dispatch_tries, reused, resumed, created_runtime, hibernated, profile_count, queued_left}`；不含 `goal`、`acceptance`、用户任务原文、结果摘要与通知正文 |
| `result` | `ok`；失败不写 |
| `duration_ms` | 从函数入口到账本提交或内存写入完成 |

`kind` 的判定：

| kind | 何时写 | 例子 |
| --- | --- | --- |
| `sched.submit` | 任务成功纳入队列 | `submit` 返回 `accepted = true` |
| `sched.dispatch` | 派发成功进入 `running` | `transition(running)` 提交后 |
| `sched.requeue` | 派发失败回队列或写退避 | `compensate_dispatch` 放回条目并 arm `DISPATCH_RETRY` |
| `sched.release` | 任务 `done` 后的终态收尾 | `release_agent` 完成释放与触发写入 |
| `sched.cancel` | 任务置 `cancelled` | `cancel` 撤回 |
| `sched.block` | 待决策超时把任务置 `blocked` | `on_question_timeout` |
| `sched.fail` | 任务置 `failed` | 轮次错误、截止 / 轮次超时、worker 丢失、恢复失败、重试耗尽、启动恢复 |
| `sched.timeout` | 调度核心定时器到期并产生动作 | `DEADLINE`、`ROUND_TIMEOUT` |
| `sched.round` | 轮次结束但任务仍 `running` | `on_round_finished` 的 `end_turn` 分支 |
| `sched.question` | 待决策问题登记并写触发 | `track_question` |
| `sched.idle` | worker 报告空闲并记录 / 评估回收 | `on_worker_idle` |
| `sched.hibernate` | worker runtime 结束并标记休眠 | `reclaim_worker`、`cancel` / `expire_task` 停止成功后、worker 丢失可恢复 |
| `sched.offline` | worker 置 `offline` | `resume_worker` 失败、`on_worker_lost(recoverable=false)` |
| `sched.recover` | 启动恢复完成 | `recover_on_startup` 汇总 |
| `lead.trigger.write`（`layer = lead`） | 成功写入一条 lead 触发或标记投递 | `append_lead_trigger` 返回后、`mark_lead_trigger_delivered` 成功后 |

规则：

- **成功才写**：`DispatchFailure`、`conflict`、`not_found`、`timeout` 等失败不写调度审计；MCP 工具面按 `tools/call` 写一条带错误码的记录，注册表按自己的层写 `occupy` / `release` / `mark_hibernated` 失败日志。一次失败不允许出现两条互补的调度记录。
- **提交后写**：涉及账本迁移的动作在 `transition` 成功后投递；投递失败不回滚账本，也不把返回改成失败。lead 触发写入成功写 `lead.trigger.write`；`notify_lead` 的注入事实由 lead 注入适配器写 `layer = lead` 的 `lead.inject`，调度核心不重复记投递审计；`mark_lead_trigger_delivered` 的写入由任务账本写 `layer = ledger` 的记录。
- **一条动作一条**：`dispatch` 成功只写 `sched.dispatch`，不额外写 `sched.submit`；`cancel` 只写 `sched.cancel`，释放与停止动作合并在同一条的 `args` 里；`release_agent` 只写 `sched.release`；`reclaim_worker` 只写 `sched.hibernate`。
- **与账本审计互补**：任务账本写自己的状态迁移审计，调度核心写 `layer = sched` 的决策记录，lead 触发写入写 `layer = lead`；它们用同一个 `trace_id` 串起来，视角不同，不互相替代。
- **不含正文**：只记任务号、worker、用户任务号、状态、原因摘要、计数、workspace 与触发序号；不记 `goal`、`acceptance`、用户任务原文、结果摘要、prompt 与 worker 输出。`cause` 截断到 512 B。
- **幂等命中不写**：同一 `task_id` 重复 `submit`、同一 `round_id` 重复回调、已关闭 `question_id` 的迟到回调、`release_agent` 的第二次调用、重复的 worker 丢失回调，都不写审计。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 入队 | `submit` 对 `queued` 任务返回 `accepted=true`；同一 `task_id` 重复提交不产生第二条；`worker` 为空、workspace 为空 / 非绝对路径 / 不在允许根目录、队列满、任务不在 `queued` 分别返回正确错误；队列按 `(deadline, task_id)` 升序，同一截止时间按 `task_id` 升序 |
| 在册 worker 派发 | 不在册、`offline`、忙、能力缺项、workspace 不同、任务已在飞各返回对应 `reason`；校验失败不 `occupy`、不 `prompt`；成功顺序为校验 → `occupy` → `prompt` → `transition(running)`；运行中空闲 worker 直接用已有 handle |
| workspace 校验 | `submit` / 工具面拒绝不在允许根目录的 workspace；显式 worker 与任务 workspace 不同返回 `rejected(workspace)` 并置 `failed(workspace_mismatch)`；profile 只复用同 workspace 的 worker；换 workspace 时新建 worker 而不是改已有行 |
| profile 复用 | 点名 profile 时从 hub 配置校验 profile 与能力；`page(AgentQuery(profile=name, workspace=task.workspace, state=idle))` 只取同 profile、同 workspace 的空闲 / 休眠 worker；过滤能力覆盖与回收预留；有多个时按 `agent_id` 升序取第一个；`occupy` 失败不留占用 |
| 休眠恢复 | 命中 `idle` + `hibernated=true` 的 worker 时调 `resume_worker(agent_id, session_id, profile, workspace, meta)`；成功后 `occupy`（行变为 `busy`、`hibernated=false`）再 `prompt`；恢复失败时 `mark_offline`、任务 `failed(resume_failed)` 并写触发，不自动新建 |
| profile 新建 | profile 存在、无同 profile 同 workspace 可用 worker 时调 `open_worker(agent_id, profile, workspace, meta)`；`agent_id` 由调度核心分配且不与既有行冲突；`SessionHandle` 返回后 `register` 再 `occupy`；不拼装 SDK 启动参数；创建失败按 `offline` 退避且不登记空行 |
| 新建后未使用 | `open_worker` 返回期间任务被取消 / 终态时调用 `stop_worker` 清理，不写注册表；已登记空闲的 worker 不被删除，按回收策略置休眠，可被后续同 profile、同 workspace 任务复用 |
| 派发各步补偿 | `occupy` 失败不 `release`；`register` 成功、`occupy` 失败不 `release` 并清 `agent_reserve`；`prompt` 失败 `stop_worker` + `release` 并回队；`transition` 失败 `stop_worker` + `release` + 回队；停止成功的 worker 落到 `idle` + `hibernated`，停止失败建立回收宽限；每条路径都不留半占用或永久 `busy` |
| 重试与耗尽 | `busy` / `offline` / `backoff` 按指数退避写 `next_attempt_at`；超过 `max_dispatch_tries` 后任务置 `failed(dispatch_exhausted)` 并写 `task_failed` 触发；`capability`、`workspace`、`not_registered`、`resume_failed` 立即置 `failed` 并写触发；重试计数不写任务账本 `attempts` |
| 队列推进 | 有退避的条目被跳过、不同目标到期条目可先派；同一任务有在飞记录时不被重复排派发；`release` / `cancel` / `DISPATCH_RETRY` 都会唤醒推进 |
| 轮次结束 | `end_turn` 保持 `running`、解除 `ROUND_TIMEOUT`、保留 `DEADLINE`；`error` / `cancelled` / `max_tokens` / `max_turns` 置 `failed` 并写 `task_failed` 触发；调度核心自己请求结束导致的 `cancelled` 忽略；`task.complete` 先到则回调只清理；重复 `round_id` 只处理一次 |
| 超时 | `DEADLINE` 在 `queued` / `running` / `blocked` 三种状态都置 `failed`；`running` 先 `stop_worker` 再迁移；`ROUND_TIMEOUT` 先 `stop_worker` 再 `failed`；`end_turn` 不解除 `DEADLINE`；`stop_worker` 失败时按 `RECLAIM` 重试 |
| 空闲与回收 | `on_worker_idle` 记录 `idle_at`；worker 空闲、runtime 运行、无新任务且宽限到达时 `stop_worker("hibernate")` → `mark_hibernated`，行变为 `idle` + `hibernated=true`；宽限内被新任务占用则取消回收；回收中 `"reclaim"` 预留阻止派发选中该 worker；回收 / 停止失败退避重试且不伪造休眠 |
| worker 丢失 | 可恢复时 `mark_hibernated`、任务 `failed`、`release` 后行 `idle` + `hibernated=true`、`session_id` 保留；不可恢复时 `mark_offline` 清空 `current_task` / `session_id` / `hibernated`；不自动重启或改派；重复或迟到回调忽略；`done` 后与 `release_agent` 竞态不丢触发、不重复触发 |
| 待决策登记 | `track_question` 写入 `QuestionWatch` 并写一条 `awaiting_decision` 触发；同一 `question_id` 重复调用不再写第二条；权限与原生提问共用；用户任务非 `open` 时不写触发；超过告警阈值只记日志，不拒绝登记；不调用适配器 `resolve` |
| 待决策超时 | `on_question_timeout` 把 `running` 置 `blocked`、保留占用、请求 `stop_worker("permission_timeout")`，成功 `mark_hibernated` 得 `busy` + `hibernated=true`、失败按 `STOP_RETRY` 重试；不释放、不写第二条 `awaiting_decision`、不调 `wake_task`；删除轮次观察并解除轮次超时、保留截止；`blocked` 在截止到期时置 `failed` 并写 `task_failed` |
| 撤回 | `queued` 只删队列项；`running` 先置 `cancelled` 再 `stop_worker`，成功后 `release` + `mark_hibernated`；停止失败仍完成取消并建立回收宽限；`blocked` 已休眠直接取消释放，未休眠先停止；重复撤回返回 `conflict`；用户任务仍 `open` 时写 `task_cancelled` 触发 |
| 释放 | `release_agent` 读到 `done` 后先 `result` 再释放，写 `task_done` 触发并 `wake_task`；`release` 清占用保留 `session_id` / `hibernated`；重复调用无副作用；任务已是 `failed` / `cancelled` 时只释放不重复通知；通知 `unavailable` 不改已定状态；runtime 仍运行时建立回收宽限 |
| lead 投递 | 投递泵按 `seq` 顺序取 `pending_lead_triggers`（账本只返回未投递且用户任务仍 `open` 的行）；启动前遗留的未投递触发继续投递，不跳过；`accepted` 才调 `mark_lead_trigger_delivered`；`unavailable` 留在队列并 arm `LEAD_RETRY`；没有 `conflict` 状态与处理确认；`LeadNotice.request` 取完整原文、`result` 仅在 `done` 时带；不另存消息副本 |
| 唤醒 | 终态迁移后调用 `wake_task(task_id, TaskView)`；`blocked` 不唤醒；用户任务结束或 lead 投递失败不影响 `wake_task` |
| 幂等与并发 | 重复 `dispatch` 返回 `queued(inflight)` 或 `rejected(inflight)`；两个 `dispatch` 同时抢同一 worker 只有一个 `occupy` 成功；回收预留期间派发不选中该 worker；两个 profile 任务并发时不会分配同一个 `agent_id`；重复 `release_agent` 无副作用 |
| 启动恢复 | 预置 `running` / `blocked` / `queued` 任务与未投递触发；启动后活动任务置 `failed`（保留 `assignee`）、写 `task_failed` 触发；`queued` 保持且不自动派发；有 `session_id` 的 worker 行由注册表置 `idle` + `hibernated`，`offline` 保持；不自动 resume runtime；未投递触发保留并在插件连接后按 `seq` 投递；用户任务已结束时跳过触发 |
| 锁与线程 | `sched_lock` 临界区内没有 `await`；定时器线程不调任务账本 / 注册表 / 适配器；回调在事件循环线程同步处理，跨线程先 `call_soon_threadsafe` 排回；`stop_worker` 等异步动作不阻塞回调返回；慢账本不阻塞定时器线程 |
| 关闭 | 关闭时停止定时器与投递泵、等在飞派发收尾、不主动改账本里的 `running` / `blocked`；不批量改写注册表行 |
| 审计 | 每个成功动作恰好一条记录：调度动作 `layer=sched`，lead 触发写入 / 投递 `layer=lead`；`trace_id` 与调用方一致；失败、幂等命中、只读不写；`args` 不含用户任务原文、结果摘要与任务正文 |
| 契约 | 九个接口的签名、同步性与第 7 节一致；`submit` / `dispatch` / `cancel` 返回 `async`，回调与 `release_agent` 返回 `None`；`DispatchOutcome.status` 只取三种、`reason` 只取 5.6 的九种；错误码只来自 `top_design` 第 8 节；`release_agent` 不抛异常；不新增 MCP 工具、任务状态、持久化表或错误码 |

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 的部件或链路 | 本文对应 |
| --- | --- |
| 调度核心职责：管理任务队列、worker 会话生命周期、回收与待决策；校验在册、空闲、能力、workspace 与一个 worker 一个任务，点名 profile 时复用同 profile 同 workspace 空闲 / 休眠 worker，没有才拉起新 worker，完成后等空闲 / 宽限结束进程并标记休眠 | 1、7.2–7.4、7.7–7.9、9.1–9.3 |
| 一次用户任务链路：`task.assign` → `submit` → 派发 → `task.complete` → `release_agent` → 触发投递 → `wake_task` | 8.1–8.4、8.11、8.13、9.4 |
| worker 休眠与恢复：任务完成后释放、空闲 / 宽限后 `stop_worker` 并 `mark_hibernated`；再次点名恢复同一会话；恢复失败 `offline` / 任务 `failed` / 写触发 | 1、7.2、7.4、7.5、8.3、8.12、9.3 |
| worker 运行时：每个活跃 worker 一个 SDK 进程；hub 通过 worker 适配器启动 / 恢复 / 结束；调度核心不直接调 SDK、不拼运行时配置 | 1、1.2、2、7.2、8.3、8.4；低层见 [process_manager.md](process_manager.md) |
| 每个框在做什么（调度核心） | 1、3、5.3 |
| 状态、持久化与失败模式：worker runtime 启动 / 恢复失败、任务超时、权限 / 提问超时、runtime 崩溃、hub 重启 | 5.7、7.3–7.7、9.2、9.3、7.10 |
| 权限与人工确认：权限 / 原生提问共用待决策层、四档由 worker 适配器处理；超时按拒绝并结束 runtime、任务置 `blocked`、lead 补信息后重新派发 | 1、7.6、7.7、8.8、8.9、9.3、13.2 |
| lead 状态变化注入与评审触发：`lead_triggers` 写入、按 `seq` 投递、`LeadNotice` 组装、`accepted` 标记、`unavailable` 保留、无处理确认 | 5.8、7.9、8.13、9.4 |
| 审计日志：调度内部（入队、复用 / 恢复 / 创建 worker、占用、下发、回收、休眠、超时、lead 触发写入与投递） | 10 |
| 注册与占用分工：调度核心 `register` / `occupy` / `release` / `mark_hibernated` / `mark_offline`，worker 适配器回调轮次、空闲、丢失、待决策与超时 | 2、7.2–7.9、8.2–8.12、9.1 |
| 失败模式「同一 worker 串行」：一个 worker session 同时只持有一个活动任务；回收预留不与派发并发 | 5.3、6.2、7.2、7.4 |
| 不在本期：自动重建 runtime、重启恢复队列、自动改派、进度 / 外部事件 / 专用查看界面 / worker 间通信 | 1.2、5.7 |

### 12.2 与 top_design.md 的对应

| top_design 6.2 的接口 | 本文 | 说明 |
| --- | --- | --- |
| `async submit(task: Task, meta) -> TaskReceipt` | 7.1 | 一致；`submit` 只入队，不建任务；校验 workspace 允许根目录 |
| `async dispatch(task_id, meta) -> DispatchOutcome` | 7.2 | 一致；类型用 top_design 5.28 的 `DispatchOutcome`，字段与 `reason` 集合按 top_design 与本文 5.6 |
| `on_round_finished(outcome)` | 7.3 | 一致；`RoundOutcome` 用 top_design 5.29，`task_id` / `agent_id` 在 `RoundOutcome` 内 |
| `on_worker_idle(agent_id, idle_at)` | 7.4 | 一致；记录空闲并评估回收宽限 |
| `on_worker_lost(agent_id, reason, recoverable)` | 7.5 | 一致；可恢复置 `idle` + `hibernated`，否则 `offline`；活动任务置 `failed`、写触发 |
| `track_question(ask, task_id, agent_id, session_id, trace_id)` | 7.6 | 一致；`ask` 为 `PermissionAsk \| QuestionAsk`，写 `awaiting_decision` 触发 |
| `on_question_timeout(question_id)` | 7.7 | 一致；置 `blocked`、请求结束 worker、不重复写触发 |
| `async cancel(task_id, reason, meta) -> Ack` | 7.8 | 一致；`reason` 上限 512 B；结束 runtime、保留会话、释放占用 |
| `release_agent(agent_id, meta=None)` | 7.9 | 一致；`task.complete` 之后的释放、读结果、写触发、投递与唤醒入口 |
| 未列于 6.2：内部 `queue_pump` / `expire_task` / `finalize_terminal` / `reclaim_worker` / `retry_stop` / `on_timer` / `lead_delivery_pump` / `recover_on_startup` | 3、9.1–9.4、7.10 | 内部函数，不对 Agent 暴露，不新增 MCP 工具 |
| 未列于 6.2：`notify_lead(notice, meta) -> LeadDelivery` | 5.8、8.13、9.4 | lead 注入适配器 6.6 的接口，由调度核心组装 `LeadNotice` 后调用 |
| 未列于 6.2：`open_worker` / `resume_worker` / `prompt` / `stop_worker` | 2、7.2、8.2–8.4、8.10–8.12、9.1 | worker 适配器 6.5 的接口；调度核心不调用 `resolve` / `pending` |
| 未列于 6.2：任务账本 `result` / `user_task` / `events` / `page` / `append_lead_trigger` / `pending_lead_triggers` / `mark_lead_trigger_delivered` | 5.8、7.3–7.10、8.5–8.14、9.4 | 任务账本 6.4 的只读与触发接口 |
| 未列于 6.2：注册表 `register` / `occupy` / `release` / `mark_hibernated` / `mark_offline` / `get` / `page` | 2、7.2–7.5、8.2–8.12 | 注册表 6.3 的接口，`mark_hibernated` / `mark_offline` 由回收、丢失、恢复失败与取消路径调用 |
| 未列于 6.2：`wake_task(task_id, TaskView)` | 1、7.3、7.5、7.9、8.5、8.7、8.10、8.11 | MCP 工具面 6.1 的单向回调，不是 MCP 工具 |
| 未列于 6.2：`DispatchOutcome` / `RoundOutcome` / `LeadNotice` / `LeadDelivery` / `TaskView` / `SessionHandle` / `PromptTicket` | 4、5.6、5.8、7、8 | 沿用 top_design 5.15、5.25–5.31，不新增对外类型 |

### 12.3 函数覆盖表

接口与图的对应（`submit`、dispatch 三条路径、`on_round_finished`、`on_worker_idle`、`on_worker_lost`、`track_question`、`on_question_timeout`、`cancel`、`release_agent`，共 11 张接口时序图；另 3 张内部时序图）：

| 接口 / 路径 | 出现的图 |
| --- | --- |
| `submit` | 8.1 |
| `dispatch`（点名在册空闲 worker） | 8.2 |
| `dispatch`（命中休眠 worker 并恢复） | 8.3 |
| `dispatch`（点名 profile 新建 worker） | 8.4 |
| `on_round_finished` | 8.5 |
| `on_worker_idle` | 8.6 |
| `on_worker_lost` | 8.7 |
| `track_question` | 8.8 |
| `on_question_timeout` | 8.9 |
| `cancel` | 8.10 |
| `release_agent` | 8.11 |
| 内部：回收与休眠 | 8.12 |
| 内部：lead 触发投递 | 8.13 |
| 内部：启动恢复 | 8.14 |

全部函数与元素：

| 函数 / 元素 | 出现的图或流程 |
| --- | --- |
| `submit` | 8.1、9.2 |
| `dispatch` | 8.2、8.3、8.4、9.1、9.2 |
| `admit_dispatch` | 3、8.2、8.3、8.4、9.1 |
| `compensate_dispatch` | 3、9.1（失败分支与补偿表） |
| `on_round_finished` | 8.5、9.3 |
| `on_worker_idle` | 8.6、8.12、9.3 |
| `on_worker_lost` | 8.7、9.3 |
| `track_question` | 8.8、5.8 |
| `on_question_timeout` | 8.9、9.3 |
| `cancel` | 8.10、9.3 |
| `release_agent` | 8.11、9.3 |
| `finalize_terminal` | 3、8.5、8.7、8.10、8.11、8.14、9.3、5.8 |
| `reclaim_worker` | 3、8.6、8.12、9.3 |
| `retry_stop` | 3、8.9、9.3 |
| `recover_on_startup` | 3、7.10、8.14 |
| `queue_pump` | 3、8.1、9.2 |
| `expire_task` | 3、9.3 |
| `lead_delivery_pump` | 3、8.13、9.4 |
| `on_timer` | 3、8.12、9.2–9.4 |
| `trigger_guard` | 3、5.3、5.8、7.6、7.7 |
| `queue_index` | 8.1–8.4、8.10、9.2、5.2 |
| `inflight_table` / `round_watch` / `question_index` / `runtime_table` | 8.2–8.12、9.2、9.3、5.2 |
| `timer_service` | 8.1–8.11、8.12、8.13、8.14、9.2–9.4 |
| `SchedulerConfig` / `AgentId 分配器` | 3、4.1、4.10、8.3、8.4、5.5 |
| 审计日志 | 8.1–8.14、10 |
| 注册表 | 8.2–8.12、9.1、9.3 |
| 任务账本 | 8.2–8.14、9.1–9.4、5.8 |
| worker 适配器 | 8.2–8.4、8.5、8.7、8.9–8.12、9.1、9.3 |
| lead 注入适配器 | 8.13、5.8、9.4 |
| 集成配置（hub 配置） | 3、4.1、5.5、8.4 |
| MCP 工具面（`wake_task`） | 8.5、8.7、8.10、8.11 |

### 12.4 与上游文档的差异与 low design 说明

已按 golden 对齐（[structure.md](../structure.md)、[top_design.md](../top_design.md)、[mcp.md](../mcp.md)、[datatype.md](../datatype.md)、[proposal.md](../proposal.md)）：worker runtime 由 hub 通过原生 SDK 启动、恢复与结束；调度核心不直接调用 SDK，也不拼装运行时配置；接口严格取 top_design 6.2 的九个；任务状态、错误码、持久化表与 lead 触发种类均不新增。以下是本文的 low design 补充与剩余问题：

- **旧模型替换**：删除「worker 是 runtime 宿主 session、hub 不管理进程」的 ACP 模型；调度核心改为通过 worker 适配器 `open_worker` / `resume_worker` / `prompt` / `stop_worker` 管理每个活跃 worker 一个进程，worker profile 从 hub 配置读取。`wake_task` 仍由 MCP 工具面回调，不是 MCP 工具。
- **休眠与回收**：worker 行有 `hibernated` 字段与 `state` 正交；调度核心在任务释放后建立回收宽限，宽限到达且无新任务时 `stop_worker("hibernate")` 后 `mark_hibernated`；回收期间用 `"reclaim"` 预留防止并发派发。任务完成 / 失败 / 撤回后的 worker 运行时结束但保留 `session_id` 与会话历史，等待点名恢复。
- **`occupy` 与休眠状态**：注册表 `occupy` 在 runtime 已启动（或已恢复）后写 `busy` / `current_task` 并把 `hibernated` 置回 `false`（见 [registry.md](registry.md)）；`blocked` 任务超时后运行时停止由 `mark_hibernated` 在 `busy` 状态下置 `hibernated=true`，释放后保持 `idle` + `hibernated=true`。
- **workspace**：允许根目录校验由 MCP 工具面按 hub 配置完成，调度核心在 `submit` 与 `admit_dispatch` 再防御性校验；显式 worker 必须与任务 workspace 相同，profile 只复用同 profile、同 workspace 的 `idle`（含休眠）worker，换 workspace 新建 worker。
- **`AgentQuery` 过滤**：按 top_design 5.6 的 `AgentQuery` 使用 `profile`、`workspace`、`state`、`hibernated` 与 `capability` 过滤；profile 复用查询 `page(AgentQuery(profile=name, workspace=task.workspace, state=idle))` 后再过滤能力覆盖、跳过回收预留，按 `agent_id` 升序取第一个。
- **队列排序**：`datatype.md` 1.1 只要求按 `deadline` 排序；本文把它细化为全局单队列按 `(deadline, task_id)` 排序，不按 worker 分桶。这样不同目标的任务不会相互头部阻塞，同时保留同截止时间的 FIFO；这是 low design 细化，未新增字段。
- **`blocked` 的后续**：本期没有同任务恢复排队 / 重新派发的 MCP 工具，`blocked` 任务由 lead 用新的 `task.assign` 在同一 `user_task_id` 下重新派发，旧任务用 `task.cancel` 撤回或等 `deadline` 置 `failed`；任务账本保留 `blocked → queued` 允许边供未来恢复入口，但本期调度核心不调用该迁移。该差异记入 13.2。
- **待决策超时不重复写触发**：`track_question` 已写 `awaiting_decision`，C7 要求同一待决策至多一条；因此 `on_question_timeout` 只置 `blocked`、请求结束 runtime，不再次写触发、不 `wake_task`。权限四档、`allow_always` 记录、DSH `approval/request` 的 `tool/call` 补参与 Claude `can_use_tool` 都在 worker 适配器共享待决策层，调度核心的问题镜像只用于触发去重与超时收尾。
- **`stop_worker` 失败处理**：任务终态路径上 `stop_worker` 失败不伪造休眠，释放后建立回收宽限重试结束 runtime；`blocked` 任务占用 worker 时 `stop_worker` 失败 arm `STOP_RETRY` 退避重试，任务仍保持 `blocked` 与占用，不把 `running` 留在半等待状态。
- **启动恢复**：装配层 / 调度核心在账本与注册表打开后对上一运行活动任务逐条 `transition(failed)` + `append_lead_trigger(task_failed)`，`queued` 不自动派发；注册表把有 `session_id` 的行置 `idle` + `hibernated=true`；未投递触发保留并在插件可用后继续投递，不再使用启动水位跳过旧触发。该行为与 [task_ledger.md](task_ledger.md) 5.1 / 5.7 一致。
- **lead 触发投递语义**：`LeadDelivery.status` 只取 `accepted` / `unavailable`，没有 `conflict` 与处理确认；`accepted` 后写 `delivered_at` 不重试，`unavailable` 保留并按指数退避重试；插件按 `trigger_seq` 去重。Claude Code channel 未启用 / 策略阻止时可能被静默丢弃，按 accepted 记录，这是已接受的风险。
- **触发去重与账本接口**：`trigger_guard` 是仅内存的 low design 防重；任务账本 `append_lead_trigger` 没有幂等键，`pending_lead_triggers` 没有游标或丢弃接口。调度核心按 `seq` 顺序投递；`pending_lead_triggers` 只返回未投递且用户任务仍 `open` 的行，所以已结束用户任务的未投递触发不会占用读取窗口，但仍保留在表中需要后续运维清理（13.2）。
- **投递与账本标记之间的失败**：`notify_lead` 返回 `accepted` 后若 `mark_lead_trigger_delivered` 失败，账本仍显示未投递；本文让投递泵记录失败并在本次运行内按插件 `trigger_seq` 去重避免重复注入，跨重启的去重边界见 13.2。任务账本或注册表可用性错误不伪造状态、不绕过账本。
- **runtime 低层细节**：SDK 调用、profile / workspace 映射、SDK 事件与权限 / 提问翻译见 [runtime_adapters.md](runtime_adapters.md)；worker 进程的启动参数、SDK 会话存储布局、进程上限、启动 / 恢复 / 结束超时、孤儿进程清理与 hub 崩溃遗留进程处理见 [process_manager.md](process_manager.md) 与 [top_design.md](../top_design.md) 第 12 节。调度核心只依赖适配器接口与配置中的超时 / 回收宽限。
- **成功与失败的幂等边界**：`submit` 按 `task_id` 幂等、`release_agent` 按 `agent_id` 幂等、`on_round_finished` 按 `round_id` 去重、问题回调按 `question_id` 去重；`cancel` 重复调用返回 `conflict`，由 MCP 的 `client_request_id` 覆盖；这些口径与 `mcp.md` 一致。

## 13. 未决问题

### 13.1 已决策

- **worker runtime 由 hub 通过 SDK 管理**：调度核心不直接调用 SDK、不拼运行时配置，只通过 worker 适配器 `open_worker` / `resume_worker` / `prompt` / `stop_worker` 管理每个活跃 worker 一个进程；worker profile 由 hub 配置定义。理由：golden 明确 hub 用原生 SDK 启动 / 恢复 / 结束 worker runtime，低层进程细节归适配器与进程管理。
- **复用与恢复规则**：同 profile、同 workspace 的 `idle` / `hibernated` worker 可复用，休眠先恢复；换 workspace 新建 worker；显式 worker 必须 workspace 相同；恢复失败 worker `offline`、任务 `failed`、写 lead 触发，不自动新建。理由：C11 / C12 与 structure；恢复失败由 lead 决定新建或改派。
- **校验与不换人**：在册或 profile 可用、空闲（含休眠）、能力覆盖、一个 worker 一个任务、workspace 相同；校验失败不自动换人、不自动改派，忙或暂时不可用时留在队列按退避重试，重试耗尽或不可重试时任务置 `failed` 并写 `task_failed` 触发通知 lead。理由：选人归 lead，通知只能经 lead 触发链路；不新增工具或触发种类。
- **任务完成与回收**：任务以 `task.complete` 为完成，轮次结束不算；释放后等空闲 / 宽限结束 runtime 并置 `hibernated`，会话保留；新任务在回收前占用则取消回收；取消、超时、权限 / 提问超时、runtime 崩溃也保留可恢复会话。理由：structure / spec 的休眠与恢复口径；会话存储不删除。
- **待决策超时**：`track_question` 写 `awaiting_decision`，`on_question_timeout` 只把 `running` 置 `blocked`、请求结束 runtime 并 `mark_hibernated`，保留占用，不重复写触发；`blocked` 仍受 `DEADLINE` 约束。理由：C7 同一待决策至多一条 trigger；缺的是人的决定，不是执行失败。
- **回收宽限从释放起算**：`hibernate_grace_s` 从任务释放占用后开始计时，`on_worker_idle` 只更新 `idle_at` / 确认 SDK 轮次空闲，宽限到达且无新任务即可回收（与 [process_manager.md](process_manager.md) 5.4 的「任务已释放但轮次迟迟不空闲时宽限后仍停止」一致）；新任务占用则取消回收。理由：给 lead 短窗口复用热进程，又保证不因轮次不空闲而永久占用进程。
- **worker 丢失**：可恢复置 `idle` + `hibernated`，否则 `offline`；活动任务置 `failed` 并写触发；不自动重启。理由：structure / spec 失败模式；恢复由 lead 点名。
- **队列排序与推进**：全局单队列按 `(deadline, task_id)` 排序，退避条目跳过，`queue_pump` 单飞、`dispatch` 独立异步。理由：截止优先与同截止时间 FIFO，兼顾不同目标不头部阻塞。
- **终态触发唯一**：每个任务终态（`done` / `failed` / `cancelled`）在用户任务仍 `open` 时至多写一条对应 kind 的 lead 触发；`trigger_guard` 防重复；用户任务结束后的触发不投递。理由：C7 与 C8；不维护通知计数或消息副本。
- **lead 投递泵**：按 `lead_triggers.seq` 取未投递项，按 `user_tasks.request` / `Task` / `TaskResult` / `TaskEvent` 组装 `LeadNotice`，不落库；只在用户任务仍 `open` 时投递；`accepted` 才 `mark_lead_trigger_delivered`，`unavailable` 留队列按指数退避重试；单飞、不阻塞状态迁移。理由：golden 的 lead 触发链路；不新建消息表或查询表。
- **启动恢复**：上一运行 `running` / `blocked` 任务置 `failed` 并写 `task_failed` 触发，保留 `assignee` 归因；`queued` 不自动派发；休眠 worker 与未投递触发保留，插件连接后按 `seq` 继续投递；不自动 resume / 重建 runtime。理由：structure / spec / datatype 的重启口径。
- **释放顺序**：`task.complete` 之后 `release_agent` 读结果、释放占用、写触发并排投递、`wake_task`；投递失败不回滚终态，也不阻止释放与唤醒。理由：状态事实与通知投递分离；lead 可用 `task.wait` 重读终态结果。

### 13.2 仍未决

- **`blocked` 任务如何补信息后重新排队**：本期没有恢复 / 重新排队工具，lead 只能新 `task.assign` 一个子任务，旧 `blocked` 任务由 `task.cancel` 或 `deadline` 结束。任务账本已保留 `blocked → queued` 的允许边，但本期没有 MCP 工具与调度路径触发它；是否增加一个由 lead 点名原任务的重新派发入口，还是坚持新建任务，需要 lead 侧实际使用后再定；当前按不新增工具处理。
- **已结束用户任务未投递触发的账本保留**：`append_lead_trigger` 只在用户任务 `open` 时生成，但任务可能在该触发投递前结束；`pending_lead_triggers` 已过滤掉用户任务非 `open` 的行，不影响后续 `open` 用户任务的投递，但账本没有删除或标记这些行的接口，行会持续保留。是否在任务账本增加丢弃接口或由运维清理，留待后续决定。
- **启动后未投递触发的重复投递边界**：上一运行遗留的未投递触发在启动后继续投递；若上一运行已 accepted 但 `mark_lead_trigger_delivered` 失败或崩溃前未落账，重启会再次投递同一 `trigger_seq`。插件按 `trigger_seq` 在进程内去重，但插件重启后窗口丢失；是否让账本提供幂等标记或让插件持久化去重窗口，留待插件与账本设计后续确认。
- **`append_lead_trigger` 与 `mark_lead_trigger_delivered` 的幂等与失败补偿**：任务账本接口没有幂等键，投递后标记失败或账本重试可能造成重复触发 / 重复注入；本期以内存 `trigger_guard` 与插件侧去重减轻，跨重启去重仍依赖后续能力。是否让任务账本对 `(task_id, kind)` / `seq` 提供幂等写入，留到任务账本设计后续确认。
- **回收宽限与停止重试的配置与并发**：`hibernate_grace_s`、`stop_timeout_s`、`STOP_RETRY` 的重试上限以及多 worker 同时回收的上限未在 golden 固定，本文给出默认值与方法，是否暴露到 hub 配置、如何防止大量 worker 同时 `stop_worker` 压垮 SDK 进程回收，需要与 [process_manager.md](process_manager.md) 一起确认。
- **回收时 `stop_worker` 与派发竞态**：本文用内存 `"reclaim"` 预留阻止并发派发选中回收中的 worker；但回收预留不落注册表，若实现把 `search` / `page` 与其他写入分线程执行，需要保证预留与注册表查询在同一调度线程或加锁；并发实现细节留给 low design。
- **`resume_worker` 失败边界与 `session_id` 复用**：恢复失败后 worker 置 `offline`，任务 `failed`；若 `session_id` 损坏 / 被运行时版本淘汰 / 被 SDK 存储复用，如何区分「会话可恢复但暂时不可用」与「永久不可恢复」、`offline` 行是否保留 `session_id`，需要 worker 适配器与注册表联合确认（注册表 `mark_offline` 会清空 `session_id`）。
- **启动恢复与注册表复位的顺序**：装配层 / 调度核心在注册表复位（把有 `session_id` 的行置 `idle` + `hibernated`）后做任务失败收尾；两步分别写 `agents` 与 `tasks`，不在同一事务。若启动中途崩溃，可能出现「任务已失败、worker 尚未复位」或反序的中间状态；下次启动会再次按启动复位覆盖，是否需要一次事务化启动恢复留给 low design。
- **`workspace` 路径规范化**：任务与 worker 都以 `WorkspacePath` 原样保存 / 比较；是否取真实路径、解析符号链接、处理尾斜杠与大小写差异，需要与 MCP 工具面、注册表及任务账本统一；当前按绝对路径字符串相等比较，不做擅自改写。
- **`AgentId` 分配与注册表覆盖**：本文分配器查注册表跳过既有 `agent_id`（含 `offline` 行），注册表 `register` 对既有 `idle` / `busy` 同名行返回 `conflict`、仅允许覆盖 `offline` 行；重启后如何复用旧 `offline` 名字、是否允许 lead 点名旧名字新建会话，需要在注册表与调度核心之间再确认。

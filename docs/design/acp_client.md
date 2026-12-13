# design spec：ACP 客户端

> 组件级设计：把 [top_design.md](../top_design.md) 6.5 的 ACP 接口细化到「一条帧怎么编解码、会话怎么建与复用、轮次怎么提交与收尾、权限怎么等、断了怎么清理」。
> 上游依赖：数据类型见 [top_design.md](../top_design.md) 3–5；部件职责与权限四档见 [structure.md](../structure.md)「权限与人工确认」与「ACP 调用面」；`ask.*` 的参数校验见 [design/mcp_tool_surface.md](mcp_tool_surface.md)；轮次与任务的衔接见 `docs/design/scheduler.md`（调度器 design，评审后合并）；进度落库口径见 [design/task_ledger.md](task_ledger.md)。
> 本文只写协议契约与行为边界，不含 Python 实现。

## 1. 职责与边界

ACP 客户端（下称「客户端」）是 hub 与 Agent 子进程之间的协议端点：它把调度器的派活指令翻译成 ACP（Agent Client Protocol，智能体客户端协议）的 JSON-RPC 2.0（基于 JSON 的远程过程调用协议）帧，通过标准输入输出（stdio，standard input/output）写到 worker，再把 worker 的流式更新、权限请求与轮次结果翻译回 hub 能消费的数据。协议 I/O 全部跑在 hub 的 asyncio 事件循环上，不额外起协议线程。

负责：

- **连接与握手**：从进程管理取当前代 `AgentChannel`（原始二进制管道），在事件循环里用 `loop.connect_read_pipe` / `loop.connect_write_pipe` 包装成 `StreamReader` / `StreamWriter`，发 `initialize` 协商协议版本与能力，把对端声明归一化成 `CapabilityProfile`，输出可用的连接。
- **建会话与复用**：发 `session/new`，注入 hub 的 MCP（Model Context Protocol，模型上下文协议）工具面、工作目录与系统提示，缓存 `session_id` 与能力；一个 Agent 一条常驻会话。
- **派活与收流**：`prompt` 只提交轮次并返回 `PromptTicket`；reader 协程读 `session/update`，归一化成 `ProgressDraft` 并经进度队列落账；轮次响应到达后映射 `stopReason`，触发 `on_round_finished` 回调。
- **取消与关闭**：发 `session/cancel` 并等 `cancelled` 响应；`close` 回收会话、挂起 Future、待决策与内存白名单。
- **权限与 elicitation（Agent 向客户端索取信息的请求）**：把 `session/request_permission` 与 elicitation 归一化成待决策，按四档裁决；超时拒绝并 `cancel`；用 `resolve` 回填 lead 或用户的答复。
- **结果与待决策投递**：`notify_lead(notice, meta)` 是 lead 通知的唯一投递口——P0 的 lead 是外部 Agent，hub 不建 lead 会话，通知按 `(task_id, kind, summary 哈希)` 在内存去重 24 小时后渲染并写账本 lead 收件箱；P1 hub 托管 lead 时，lead 会话空闲才在同一会话开新 turn 推送，忙、没有会话或推送失败时仍写收件箱。同一条通知只走一条路。
- **协议诊断**：坏帧、超限行、未知 `id`、断连的识别、计数与日志，保证一行坏数据不影响后续请求。

不负责：

- **不拉起、不杀死进程**：子进程由进程管理负责；客户端只消费 `AgentChannel` 的原始管道，`close` 不发 `stop`、也不关闭底层 fd。这样进程生命周期只有一个归属，避免两边都杀。
- **不选人、不派单、不推任务状态机**：派给谁由 lead 决定，四项校验在调度器；客户端只提交轮次、回调轮次结束与权限超时，`blocked` / `failed` 由调度器写账本。
- **不决定权限**：规则清单与硬性拒绝清单在 `acp/permissions.py`，配置只能加严；升级路径的最终答复来自 lead 或用户，客户端只搬运。
- **不生成通知正文、不判断任务结果**：`LeadNotice` 由调度器组装（待决策的 `awaiting_decision` 由客户端在 `handle_permission` 里组装），客户端只做渲染、2 KiB 截断与投递；`task_done` 的结果摘要来自调度器读到的 `TaskResult`。
- **不解释、不改写 worker 文本**：只做控制字符清洗与长度截断；权限与 elicitation 的说明由 lead 重新组织后给用户。
- **不实现 MCP 工具面**：`ask.pending` / `ask.answer` 在 MCP 工具面；客户端只提供 `pending` 与 `resolve` 两个被调接口。
- **不做重连与进程重启**：断连一律以 `unavailable` 失败，重建由进程管理拉起新进程、调度器重新 `ensure_session`。

本模块守住的硬约束：**一个会话同一时刻至多一个轮次；reader 协程不直接写账本、不等待权限答复；所有回调都在 hub 事件循环线程上执行；同一条 lead 通知只能推送或进收件箱一次。**

### 1.1 P0 部分：核心闭环

分级口径见 [p0_p1.md](p0_p1.md)：P0 是正常运行时完成「lead 派活 → worker 执行 → 交结果 → lead 汇总」闭环所必需的功能，并包含看板与审计；P1 是只在异常恢复、运维、升级或可选形态下才用到的功能。P0 不得依赖任何 P1 能力。

| 能力 / 机制 | 对应章节或接口 | P0 说明 |
| --- | --- | --- |
| `ensure_session`：`initialize` 握手、`session/new` 建会话、会话缓存与代际复用 | 5.1、5.2、5.3、7.1 | 派活前的必经步骤。只发 `protocolVersion = 1` 且 `clientCapabilities` 不读写文件、不开终端；版本不符或握手失败返回 `unavailable`，不猜字段。一个 Agent 一条常驻会话，按 `(agent_id, generation)` 复用，终态或代际变化后重建。stdio 是唯一的 P0 传输，身份只走 `mcp_env_keys` 指定的环境变量。 |
| `prompt`：`session/prompt` 提交轮次、`turn_lock`、返回 `PromptTicket` | 5.4、7.2 | 闭环的起点。只抢锁、写帧、建 `TurnRecord` 并返回，不等待轮次结束；同一会话第二个提交返回 `conflict`，不排队。轮次本身由 reader 收尾并经出站回调交回调度器。 |
| `cancel`：`session/cancel` 通知、等 `cancelled` 响应、幂等 | 5.4、7.3 | 调度器超时、改派与关闭路径的唯一中断通道。`cancel_wait_s` 内收到响应按已停止处理，收不到仍返回成功并记日志，任务侧不依赖它。 |
| `close`：`session/close` 帧、失败挂起项、清待决策与白名单、墓碑 | 5.2、7.4 | 正常结束与 hub 退出时的回收路径。顺序固定为置 closing、取消在飞轮次与权限任务、失败挂起 Future、清 `allow_always`、发关闭帧、等 reader 退出；对端不支持 `session/close` 时跳过，本地清理照做。不杀进程、不关原始 fd。 |
| `on_update` 与 `session/update`：归一化、合并、落账、唤醒读取方 | 5.4、7.5、9.1 | reader 只把 update 放进 `progress_queue`，`progress_worker` 按 250 ms / 2 KiB 合并后调 `append_progress`，再回调唤醒 `task.progress` 与看板。工具与状态类不丢，思考与回显类只计数。 |
| `on_permission`：权限与 elicitation 的清洗、四档判定、`track_question` 镜像、超时 | 5.5、7.6、9.2 | 安全边界与人工确认的主路径。规则放行、硬性拒绝、lead 自治、用户拍板四档；硬性拒绝清单不能被配置放宽。登记前先调调度器 `track_question`，超时按 `reject_once` 加 `session/cancel` 收敛并触发调度器的权限超时回调。 |
| `resolve`：答复回填（选项校验、幂等、`allow_always` 降级为 `allow_once`） | 7.6 | `ask.answer` 的写端。同一 `(question_id, decision, text_hash, source)` 重复提交返回首次 `Ack`；决定不在选项里、文本超 4 KiB、来源不是 `lead` / `user` 都返回明确错误码。 |
| `pending`：待决策清单（按 `expires_at` 升序，带 `remaining_s` 与 `kind`） | 7.6 | `ask.pending` 的读端。只给结构化字段与剩余秒数，不搬 worker 自由文本；任务不存在返回空页而不是 `not_found`。 |
| `on_round_finished`：轮次收尾回调（先 flush 进度、每 `round_id` 一次、`stopReason` 五值映射） | 5.4、7.7 | 交结果的关键路径。回调前先 `flush()`，保证调度器看到的结果不早于最后一条进度；调度器靠 `round_id` 去重，并按 `stop_reason` 决定等结果、催办或判失败。 |
| `notify_lead`：投递去重、渲染与 2 KiB 截断、worker 文本清洗、写 lead 收件箱 | 5.9、7.8 | lead 汇总的唯一投递口。P0 的 lead 是外部 Agent，hub 不 spawn、不建 lead 会话，去重未命中即渲染正文并写账本收件箱，返回 `LeadDelivery(status = inboxed)`；推送（`delivered`）是 P1，见 1.2。正文不组装、原文不改写、截断与审计口径固定。 |
| 权限白名单 `allow_always`：会话内存、32 条上限、关闭或断连时清空 | 5.5、5.6 | 只影响当前会话；hub 重启即失效，长期放行只能改配置并重启对应 Agent。对端没提供 `allow_always` 时降级为 `allow_once`。 |
| stdio 传输、JSON-RPC 2.0 分帧、单行 1 MiB 上限、坏帧与未知方法处理 | 5.1、9.1 | 一行坏数据只丢弃、计数并写 WARN，不关闭连接、不影响后续请求；坏帧数首次达到 1、10、100 各写一条审计摘要；未知方法回 `-32601`，不重试。 |
| 背压与进度缓冲：`progress_queue` / `permission_queue` 有界，队列满丢最旧文本草稿 | 5.1、5.4 | 工具与状态类进度不丢；权限队列满按拒绝回应对端并记日志；写侧由 `drain()` 施加背压，提交写超时返回 `unavailable`。 |
| 序列化、配额与超时：ISO 8601 UTC 毫秒、字段上限、`pending_max`、三个 `asyncio.wait_for` | 5.6 | 派活正文 64 KiB、进度摘要 2 KiB、待决策 8 条、白名单 32 条、通知去重表 1024 条；超限按 5.6 截断或拒绝，越界一律 `invalid_argument`。 |
| 错误映射与错误通道：`AcpError` 与 `Ack.error`，只用 top_design 8 的错误码 | 5.7 | 调用方靠 `invalid_argument` / `not_found` / `conflict` / `unavailable` / `timeout` / `denied` / `internal` 决定重试、改派或报错；不发明新码，更细原因写 `details` 与日志。 |
| 能力降级矩阵的 P0 项：系统提示注入位置、权限请求未声明、elicitation 未声明、终端与文件系统请求 | 5.3 | 每关掉一项必须有一条日志并进 `CapabilityProfile.degraded`；缺省按不支持处理，不静默失败；对端请求 `fs/*`、`terminal/*` 一律回 `-32601`，worker 用自己的工具链。 |
| 启动与关闭对齐：不主动建会话、关闭顺序固定、不杀进程、不关闭原始 fd | 5.8 | 启动由调度器在进程 `ready` 后取通道再调本模块；关闭顺序反了会留下「会话还在、进程已死」的半截记录；进程与管道回收归进程管理。 |
| 身份与协程纪律：`meta.actor` 防御性校验、单事件循环、reader 不调回调不写账本、`turn_lock` 先于 `write_lock` | 6.1、6.2 | 只有调度器能提交轮次、关会话与投递通知；工具面只能读待决策清单与回填答复；回调各在 100 ms 内同步返回，不 `await`、不 `sleep`。 |
| 审计输出：`layer = acp` 的握手、建会话、提交、收尾、取消、关闭、工具终态、权限决定、通知投递 | 10 | 看板与事后归因依赖它。prompt 正文只留哈希与长度，权限决策五项齐全，通知不记正文，投递失败不回滚协议状态。 |

只实现 P0 时本模块的形态：客户端在单次 hub 生命周期内以 stdio 为唯一传输，只为每个 worker 维持一条常驻会话（lead 是外部 Agent，hub 不 spawn、不建 lead 会话，也不维护 lead 的 `SessionRecord`），握手、建会话、提交轮次、收 update、四档权限与 elicitation、取消、关闭、轮次回调、`notify_lead` 写收件箱与审计全部可用；进度经账本供 `task.progress` 与看板读取，不需要 ACP 的额外接口。不存在的路径是 `session/load` / `session/resume`、图片输入、MCP HTTP / SSE 传输、异常断连的即时判死与跨重启的通知去重；这些能力在能力画像里按「不支持」记录并写日志，配置强开只会走 5.3 的降级或返回 `unavailable`。进程异常退出时，P0 的 reader 只记日志并退出循环，不失败挂起项、不触发出站轮次回调，挂起项由 `session_open_timeout_s` 与调度器的轮次超时、随后的取消与关闭收敛，`acp.session_lost` 不产生。hub 重启后 `sessions`、`turn_registry` 与待决策表为空，客户端不恢复旧 `session_id`，跨重启的任务恢复不在本模块 P0 内。

P0 跨模块依赖：`process_manager.channel`（调度器取到 `AgentChannel` 后转交）、`task_ledger.append_progress`（经注入的 `progress_sink`）、`task_ledger.append_message`（经注入的 `inbox_sink`，P0 一律写 lead 收件箱）、`scheduler.on_round_finished`、`scheduler.on_permission_timeout`、`scheduler.track_question`、`audit_log.emit`。`mcp_tool_surface` 的 `ask.pending` / `ask.answer` 是反向调用本模块的 `pending` / `resolve`，不计入本模块的出向依赖；`on_update` / `on_permission` 由装配层注册，进度经 `progress_sink` 写账本、由看板旁路读取，客户端不直接调看板，也不 import 工具面。

P0 为 P1 预留的边界：`CapabilityProfile` 的 `load_session` / `resume_session` / `image_input` / `mcp_http` / `mcp_sse` 字段与 `degraded` 元组已在 4.5、5.3 定义，P0 照常填真实值并记日志，只是不启用使用分支；`SessionState.DEAD`（4.3）与审计 kind `acp.session_lost`（10）已登记，P1 的断连收敛直接填充，不改状态机与审计枚举；`AgentChannel.generation` / `SessionRecord.generation` 已是缓存失效键（5.2），P1 的重建复用同一代际判定，不改建会话接口的签名；lead 通知的去重键 `(task_id, kind, sha256(summary))`（5.9、8.8）保持不变，P1 的跨重启持久化只换存储介质；P1 的 hub 托管 lead 与推送也复用同一 `sessions` 表、`LeadRoute` 与通知轮次，不改 `notify_lead` 的签名。

### 1.2 P1 部分：非核心功能

| 能力 / 机制 | 对应章节或接口 | 延后理由与 P0 降级 |
| --- | --- | --- |
| 推送 lead 通知轮次（仅 hub 托管 lead） | 5.9、7.8、8.8 | 形态延后：P0 的 lead 是外部 Agent，hub 不 spawn、不建 lead 会话，`notify_lead` 一律写收件箱，`LeadDelivery.status` 只可能是 `inboxed`；P1 只有同时满足 `role = "lead"`、`spawn = true` 且 `sessions` 表里有 lead 会话时才启用空闲判定、通知轮次推送与推送失败回退收件箱，签名与去重键不变。 |
| `session/load` / `session/resume` 会话恢复 | 5.2、5.3、13.2 | 可选能力：P0 一律不调，重建用「新会话 + 任务摘要上下文」；`CapabilityProfile.load_session` / `resume_session` 字段已在 4.5 保留，P0 恒按不支持处理并记日志。 |
| 图片输入（`promptCapabilities.image`） | 5.3 | 可选能力：P0 的 prompt 只发文本，图片类内容明确拒绝、不静默丢；`image_input` 字段已在 4.5 保留，P0 恒 `False`。 |
| MCP HTTP / SSE 传输 | 5.3、13.2 | 可选部署形态：P0 只注入一条 stdio `mcpServers`；配置要求 HTTP 而对端不支持时按 5.3 返回 `unavailable`，本模块 P0 不实现 HTTP / SSE 客户端，`mcp_http` / `mcp_sse` 仅用于能力判定。 |
| 异常断连的即时收敛：会话置 `DEAD`、失败挂起项、在飞轮次 `error`、清待决策、`acp.session_lost` 审计 | 9.3、5.2、10 | 容灾：P0 只保证正常关闭与 hub 退出时的回收；进程异常退出时 P0 的 reader 只记日志并退出循环，不失败挂起项、不回调，靠 `session_open_timeout_s` 与调度器轮次超时、随后的取消与关闭收敛，`acp.session_lost` 不产生。P1 才在 EOF 时立即把会话判死并触发出站轮次回调。 |
| 重启对齐：hub 重启后 `sessions` / `turn_registry` / 待决策为空、不跨重启复用 `session_id`、按新代际重新握手 | 5.2、5.8 | 容灾：P0 只覆盖单次 hub 生命周期；跨重启的会话恢复本模块永不实现，任务恢复由调度器 P1 的启动重建承担，ACP 侧 P0 不依赖它，重启后以新代际重新握手。 |
| 跨进程 / 跨重启的通知去重持久化 | 5.9、13.1 | 恢复增强：P0 只保证进程内 24 小时去重（`notice_dedup` 表）；重启后去重表清空、同一条通知可能再投递一次，P1 才考虑持久化，键 `(task_id, kind, sha256(summary))` 不变。 |

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| 任务调度器 | `ensure_session`、`prompt`、`cancel`、`close`、`notify_lead` | `await` 异步调用 | `prompt` 提交成功即返回 `PromptTicket`，不阻塞等轮次结束；`notify_lead` 返回 `LeadDelivery`；P0 只返回 `inboxed`，P1 才推送与收件箱二选一 |
| 进程管理（经调度器转交） | `channel(agent_id)` 返回的 `AgentChannel` | 只读同步 | 调度器在 `spawn` 返回后取当前代通道并交给 `ensure_session`；客户端只包装原始管道，不创建、不关闭 |
| MCP 工具面 | `pending`、`resolve` | 同步 / `await` | `ask.pending` / `ask.answer` 的读写端 |
| hub 装配层 | 注册 `on_update`、`on_permission`、`on_round_finished` | 初始化 | 全局各注册一次，运行期不换 |
| 客户端 → 任务账本 | `append_progress`（经注入的 `progress_sink`） | 同步调用 | 只写进度，不改任务状态 |
| 客户端 → 任务账本 | `append_message`（经注入的 `inbox_sink`） | 同步调用 | P0 一律把通知写进 lead 收件箱（P1 忙或无会话时才落这里），返回 `Seq` |
| 客户端 → 调度器 | `on_round_finished`、`on_permission_timeout`、`track_question` | 回调 / 通知 | 轮次结果、权限超时与问题镜像，均在事件循环线程执行 |
| 客户端 → 审计日志 | `emit(AuditRecord)` | 单向投递 | 入队即返回，失败不回滚协议状态 |

客户端自身只依赖四样东西：当前代 `AgentChannel` 的原始管道、进程内会话表与问题表、注入的进度汇、审计投递；再加一个注入的收件箱汇（`inbox_sink`），P0 的通知全部经它写 lead 收件箱。它**不** import `mcp_server`（`ask.*` 由工具面反向调它），不 import 注册表、调度器或任务账本的实现，只依赖窄接口；它不监听任何端口，也不读写仓库文件。

## 3. 设计结构

图中的箭头表示数据流，标注的是流过去的数据；返回数据沿原边反向流动，只画一次。分区按 6.5 的接口加两个回调/投递执行区划分——`ensure_session`、`prompt`、`cancel`、`close`、`on_update`、`on_permission`、`on_round_finished`、`notify_lead` 各一个执行区。`on_permission` 执行区里把入站处理 `handle_permission` 与 hub 注册的回调 `on_permission` 分开画，并同时画 `resolve` 与 `pending` 两个配套入口；它们共用同一张待决策表，拆开会让共享资源没有归属。`on_round_finished` 是客户端调调度器的出站回调，单独一个区，避免把「提交轮次」和「轮次收尾」混在 `prompt` 里。`notify_lead` 是调度器调客户端的入站投递入口，与三个回调分开：P0 它只做去重、渲染正文与写收件箱；P1 的 hub 托管 lead 才读会话、判忙闲并在推送与收件箱之间选择。**reader 协程、写锁、`pending_futures`、进度队列、权限队列、`sessions` 表、轮次表、配置、超时任务、白名单、坏帧计数、通知去重表、收件箱汇、审计与任务账本不分区**，画在区外，被各执行区共用。

```mermaid
flowchart TB
    SCH["任务调度器<br/>派活、取消、关闭"]
    PM["进程管理<br/>channel() 与 AgentChannel"]
    MCP["MCP 工具面<br/>ask.pending / ask.answer"]
    W["worker<br/>session/update / request_permission"]

    subgraph Z_ENSURE["ensure_session 执行区"]
        ES["ensure_session(agent, channel, meta)<br/>握手、建会话并缓存"]
        HS["handshake<br/>initialize 与能力协商"]
        SC["capability_profile<br/>降级矩阵与日志"]
        SN["new_session<br/>session/new 注入 mcpServers 与 cwd"]
    end
    subgraph Z_PROMPT["prompt 执行区"]
        PR["prompt(session, text, task_id, timeout_s, meta)<br/>提交轮次并返回 PromptTicket"]
        TL["turn_lock<br/>每会话一把 asyncio.Lock"]
        SR["stop_reason_map<br/>stopReason → RoundOutcome"]
    end
    subgraph Z_CANCEL["cancel 执行区"]
        CA["cancel(session, reason, meta)<br/>发 session/cancel 等响应"]
    end
    subgraph Z_CLOSE["close 执行区"]
        CL["close(session, reason, meta)<br/>关会话、回收挂起"]
    end
    subgraph Z_UPDATE["on_update 执行区"]
        NU["normalize_update<br/>update 变体 → kind/summary"]
        PB["progress_worker<br/>合并、落账、回调"]
        OU["on_update(session, update)<br/>进度回调"]
    end
    subgraph Z_PERM["on_permission 执行区"]
        HP["handle_permission(session, raw)<br/>清洗、判档、登记与等待"]
        OP["on_permission(session, ask)<br/>hub 注册的回调"]
        CLS["classify<br/>四档判定"]
        PQ["pending_questions<br/>挂起问题表"]
        RS["resolve(question_id, decision, text, source, meta)<br/>回填答案"]
        PD["pending(task_id)<br/>列待决策"]
    end
    subgraph Z_ROUND["on_round_finished 执行区"]
        RF["on_round_finished(task_id, outcome)<br/>轮次结束回调"]
    end
    subgraph Z_NOTICE["notify_lead 执行区"]
        NL["notify_lead(notice, meta)<br/>去重、判忙闲、投递"]
        RT["route_notice(session)<br/>空闲判定"]
        RND["render_notice(notice)<br/>正文渲染与 2 KiB 截断"]
    end

    RD["reader 协程<br/>从包装后的 StreamReader 逐行解码、按 id 与方法分发"]
    WR["write_lock + StreamWriter<br/>由 channel.stdin 包装，逐帧写入并 drain"]
    REQID["request_id 计数器<br/>每连接从 1 单调递增"]
    PF["pending_futures 表<br/>request_id → Future"]
    PBQ["progress_queue<br/>有界 asyncio.Queue"]
    PQQ["permission_queue<br/>有界 asyncio.Queue"]
    SESS["sessions 表<br/>会话、代际与能力缓存"]
    TURNS["turn_registry<br/>request_id / round_id → TurnRecord"]
    CFG["PermissionConfig<br/>放行、硬拒、自治、超时"]
    PT["权限超时任务<br/>每问题一个 asyncio.Task"]
    AUTH["会话白名单<br/>allow_always 内存"]
    QS["question_id 生成器<br/>q-编号 单调递增"]
    BAD["坏帧计数<br/>丢弃、日志、告警"]
    SMP["调度器回调<br/>on_round_finished / on_permission_timeout / track_question"]
    OUS["progress_sink<br/>装配注入的窄接口"]
    NMAP["notice_dedup 表<br/>(task_id, kind, summary_hash) → LeadDelivery"]
    INB["inbox_sink<br/>append_message 写 lead 收件箱"]
    LED["任务账本 append_progress<br/>进度落库"]
    AUD["审计日志<br/>layer=acp"]

    SCH -- "AgentDescriptor + AgentChannel + RequestMeta" --> ES
    SCH -- "text + task_id + timeout_s + RequestMeta" --> PR
    SCH -- "reason + RequestMeta" --> CA
    SCH -- "reason + RequestMeta" --> CL
    SCH -- "LeadNotice + RequestMeta" --> NL
    SCH -- "agent_id" --> PM
    PM -- "AgentChannel 或 None" --> SCH
    PM -- "EOF / 退出" --> RD
    MCP -- "DecisionAnswer + RequestMeta" --> RS
    MCP -- "TaskId 或 None" --> PD
    W -- "stdout 行（JSON-RPC）" --> RD

    RD -- "响应帧" --> PF
    RD -- "session/update 通知" --> PBQ
    RD -- "request_permission / elicitation" --> PQQ
    RD -- "无法解析的行" --> BAD
    BAD -- "坏帧摘要" --> AUD

    ES -- "initialize 请求" --> HS
    HS -- "initialize 帧" --> WR
    HS -- "agentCapabilities" --> SC
    SC -- "CapabilityProfile + 降级项" --> HS
    HS -- "能力画像" --> ES
    ES -- "cwd + mcpServers + _meta" --> SN
    SN -- "session/new 帧" --> WR
    SN -- "sessionId" --> ES
    ES -- "SessionRecord + reader_task" --> SESS
    SESS -- "已登记" --> ES
    ES -- "SessionHandle" --> SCH
    ES -- "acp.initialize / acp.session_new" --> AUD

    PR -- "抢 turn_lock" --> TL
    TL -- "acquired / conflict" --> PR
    PR -- "读会话" --> SESS
    SESS -- "SessionRecord" --> PR
    PR -- "建 TurnRecord" --> TURNS
    TURNS -- "TurnRecord" --> PR
    PR -- "session/prompt 帧" --> WR
    PR -- "PromptTicket" --> SCH
    PR -- "acp.prompt.submit" --> AUD

    CA -- "读会话" --> SESS
    SESS -- "SessionRecord" --> CA
    CA -- "取在飞轮次" --> TURNS
    TURNS -- "TurnRecord" --> CA
    CA -- "标记 cancel_requested" --> TL
    TL -- "在飞轮次" --> CA
    CA -- "session/cancel 帧" --> WR
    CA -- "Ack" --> SCH
    CA -- "acp.cancel" --> AUD

    CL -- "置 closing" --> SESS
    SESS -- "SessionRecord" --> CL
    CL -- "取在飞轮次" --> TURNS
    TURNS -- "轮次列表" --> CL
    CL -- "取消在飞轮次" --> CA
    CA -- "已取消或空闲" --> CL
    CL -- "失败挂起 Future" --> PF
    CL -- "清理待决策" --> PQ
    CL -- "session/close 帧" --> WR
    CL -- "删除或写墓碑" --> SESS
    CL -- "Ack" --> SCH
    CL -- "acp.close" --> AUD

    PBQ -- "raw update" --> PB
    PB -- "normalize_update" --> NU
    NU -- "ProgressDraft" --> PB
    PB -- "append_progress(task_id, kind, summary, at)" --> OUS
    OUS -- "写进度" --> LED
    LED -- "Ack" --> OUS
    PB -- "ProgressDraft" --> OU
    OU -- "唤醒 task.progress 等待" --> MCP

    PQQ -- "raw permission" --> HP
    HP -- "tool + command + paths" --> CLS
    CFG -- "放行、硬拒、自治、超时" --> CLS
    CFG -- "timeout_s" --> HP
    CLS -- "ALLOW / DENY / ESCALATE" --> HP
    AUTH -- "白名单命中" --> CLS
    HP -- "allow_always 记住" --> AUTH
    HP -- "请求编号" --> QS
    QS -- "question_id" --> HP
    HP -- "track_question" --> SMP
    HP -- "登记 AskRecord" --> PQ
    PQ -- "已登记" --> HP
    HP -- "on_permission(ask)" --> OP
    OP -- "PermissionDecision 或 None" --> HP
    HP -- "安排超时" --> PT
    PT -- "到点" --> HP
    HP -- "超时拒绝并 cancel" --> CA
    HP -- "on_permission_timeout" --> SMP
    HP -- "权限响应帧" --> WR
    RS -- "读并删除 AskRecord" --> PQ
    PQ -- "AskRecord" --> RS
    RS -- "decision + source" --> HP
    RS -- "Ack" --> MCP
    PQ -- "未决记录" --> PD
    PD -- "PendingPage" --> MCP
    HP -- "acp.permission_decision" --> AUD
    RS -- "acp.permission_decision" --> AUD

    NL -- "(task_id, kind, summary_hash)" --> NMAP
    NMAP -- "首次 LeadDelivery" --> NL
    NL -- "route_notice" --> RT
    RT -- "读 lead 会话" --> SESS
    SESS -- "SessionRecord(state, turn_lock)" --> RT
    RT -- "PUSH / INBOX" --> NL
    NL -- "render_notice" --> RND
    RND -- "正文 ≤ 2 KiB" --> NL
    NL -- "session/prompt 帧（notice 轮次）" --> WR
    NL -- "PeerMessage(hub→lead)" --> INB
    INB -- "append_message" --> LED
    LED -- "Seq" --> INB
    INB -- "message_id" --> NL
    NL -- "登记首次投递" --> NMAP
    NL -- "LeadDelivery" --> SCH

    RD -- "prompt 响应 + request_id" --> RF
    RF -- "flush()" --> PB
    PB -- "flush 完成" --> RF
    RF -- "stopReason" --> SR
    SR -- "stop_reason + error" --> RF
    RD -- "完成 turn.done" --> TURNS
    TURNS -- "RoundOutcome" --> RD
    RF -- "取并删除 TurnRecord" --> TURNS
    TURNS -- "TurnRecord" --> RF
    RF -- "release turn_lock" --> TL
    TL -- "released" --> RF
    RF -- "RoundOutcome" --> SMP
    RF -- "acp.prompt" --> AUD

    WR -- "取下一个 id" --> REQID
    REQID -- "id" --> WR
    WR -- "JSON-RPC 行（drain）" --> W
    PF -- "initialize result" --> HS
    PF -- "session/new result" --> SN
    PF -- "close result" --> CL
    RD -- "close 响应 / EOF" --> CL
```

上图的读法：左侧三个调用方与 worker 是输入来源，箭头带的是请求数据；`reader` 是唯一的读入口，`write_lock + StreamWriter` 是唯一的写入口，`pending_futures` 把响应按 `id` 交回等待方；八个执行区各自只做一件事，跨区共享的只有表、队列、配置与投递接口。`QS`（`question_id` 生成器）只服务权限区，为了不打断阅读放在区外，它出现在 8.6。`notify_lead` 区只服务调度器的投递请求，它出现在 8.8：P0 走去重 → 渲染 → `inbox_sink`，`route_notice`、读 `sessions` 表与推送帧是 P1。

函数清单：

| 函数 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `ensure_session` | 握手、建会话并缓存 | `AgentDescriptor`、`AgentChannel`、`RequestMeta` | `SessionHandle` |
| `handshake` | 发 `initialize` 并归一化能力 | `AgentChannel` | `CapabilityProfile` |
| `capability_profile` | 能力降级与应用日志 | 对端 `agentCapabilities` | `CapabilityProfile` |
| `new_session` | 发 `session/new` 并返回 `session_id` | `cwd`、`mcpServers`、系统提示 | `SessionId` |
| `prompt` | 提交轮次并返回票据 | `SessionId`、正文、`task_id`、`timeout_s` | `PromptTicket` |
| `cancel` | 中断当前轮次并等响应 | `SessionId`、原因 | `Ack` |
| `close` | 回收会话与挂起项 | `SessionId`、原因 | `Ack` |
| `on_update` | 接收归一化进度 | `SessionId`、`ProgressDraft` | 无 |
| `normalize_update` | 把 update 变体归一化 | 原始 update | `ProgressDraft` 或忽略 |
| `progress_worker` | 合并文本增量、落账并回调 | `ProgressDraft` | `ProgressDraft` |
| `handle_permission` | 清洗、判档、登记并等待答复 | `SessionId`、原始权限请求 | `PermissionDecision` 或转交回调 |
| `on_permission` | hub 注册的回调，接收待决策 | `SessionId`、`PermissionAsk` | `PermissionDecision \| None` |
| `on_round_finished` | 轮次结束回调 | `TaskId`、`RoundOutcome` | 无 |
| `classify` | 四档判定 | 工具、命令、路径 | `PermissionRoute` |
| `resolve` | 回填 lead 或用户的答复 | `QuestionId`、决定、文本、来源 | `Ack` |
| `pending` | 列某任务的待决策 | `TaskId \| None` | `PendingPage` |
| `notify_lead` | 去重、渲染并投递一条 lead 通知（P0 写收件箱，P1 判忙闲推送） | `LeadNotice`、`RequestMeta` | `LeadDelivery` |
| `route_notice` | P1：按 lead 会话状态决定 push 还是 inbox | `LeadNotice` | `LeadRoute` |
| `render_notice` | 把通知渲染成正文并按 2 KiB 截断 | `LeadNotice` | `str` |

## 4. 运行时的数据结构

### 4.1 AcpConfig

客户端的启动配置，来自 `configs/agents.toml` 与默认值；密钥不在其中。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `protocol_version` | `int` | 只接受的 ACP 版本 | `1` |
| `session_open_timeout_s` | `int` | 握手与 `session/new` 的等待上限 | `30` |
| `prompt_submit_timeout_s` | `int` | 提交 `session/prompt` 的写入与 drain 上限 | `10` |
| `turn_timeout_s` | `int` | `timeout_s` 为空时写进票据的建议轮次上限 | `1800` |
| `cancel_wait_s` | `int` | 发出 `session/cancel` 后等 `cancelled` 响应的宽限 | `5` |
| `close_wait_s` | `int` | 关闭时等 reader 退出的宽限 | `5` |
| `line_max_bytes` | `int` | 单行上限，超限丢弃 | `1048576` |
| `prompt_text_max` | `int` | 单次 prompt 正文字节上限 | `65536` |
| `progress_coalesce_ms` | `int` | 文本增量合并窗口 | `250` |
| `progress_summary_max` | `int` | 单条进度摘要字节上限 | `2048` |
| `progress_queue_max` | `int` | 进度队列长度 | `4096` |
| `permission_timeout_s` | `int` | 从升级起算的默认超时 | `180` |
| `notice_autonomy` | `tuple[str, ...]` | 通知轮次（`task_id = None`）允许自动放行的类别 | `("read_paths",)` |
| `pending_max` | `int` | 每会话挂起问题上限 | `8` |
| `allow_always_max` | `int` | 会话白名单条目上限 | `32` |
| `session_tombstone_s` | `int` | `close` 后保留墓碑的秒数 | `300` |
| `mcp_command` | `str` | hub 工具面 stdio shim 的启动命令 | `"alpaca_agent_hub"` |
| `mcp_args` | `tuple[str, ...]` | 启动参数；默认起 `mcp --stdio` shim | `("mcp", "--stdio")` |
| `mcp_socket` | `str` | hub MCP 的 Unix socket 路径，写进 shim 的 `ALPACA_AGENT_HUB_SOCKET` | `"state/run/mcp.sock"` |
| `mcp_env_keys` | `tuple[str, ...]` | stdio shim 的身份环境变量键名，只存键 | `("ALPACA_AGENT_HUB_SOCKET", "ALPACA_AGENT_HUB_AGENT_ID", "ALPACA_AGENT_HUB_ROLE")` |

### 4.2 AgentChannel

进程管理构造并持有的当前代通道；调度器从进程管理 `channel(agent_id)` 取到后转交，客户端只消费，不负责创建与关闭。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 通道属于哪个 Agent | 无 |
| `stdin` | `BinaryIO` | 子进程标准输入的原始二进制写端，句柄归进程管理 | 无 |
| `stdout` | `BinaryIO` | 子进程标准输出的原始二进制读端，句柄归进程管理 | 无 |
| `generation` | `str` | 代际标识，建议 `{pid}-{started_at}`；变化即会话失效 | 无 |
| `workdir` | `str` | 该 Agent 的工作目录，进 `session/new` 的 `cwd` | 无 |
| `started_at` | `Timestamp` | 进程启动时间 | 无 |

- `stdin` / `stdout` 不是 `asyncio.subprocess.Process`，也不是现成的 `StreamWriter` / `StreamReader`；客户端在 `ensure_session` 里用 `loop.connect_write_pipe` / `loop.connect_read_pipe` 包装，见 5.1。
- 原始 fd 归进程管理所有：客户端 `close` 只释放自己包装出的流与缓冲，不关闭底层管道；退出或回滚后的回收由进程管理 `cleanup` 负责。

### 4.3 SessionState

会话状态。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `NEW` | `str` | 已受理，尚未开始握手 | `"new"` |
| `HANDSHAKING` | `str` | 正在 `initialize` 或 `session/new` | `"handshaking"` |
| `READY` | `str` | 会话可用，可接轮次 | `"ready"` |
| `BUSY` | `str` | 有轮次在飞 | `"busy"` |
| `CLOSING` | `str` | 正在关闭 | `"closing"` |
| `CLOSED` | `str` | 已关闭，保留墓碑 | `"closed"` |
| `DEAD` | `str` | 进程退出或连接断开 | `"dead"` |

### 4.4 SessionRecord

客户端内部的一条会话记录，不直接交给调用方。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session_id` | `SessionId` | 对端返回的会话号 | 无 |
| `agent_id` | `AgentId` | 所属 Agent | 无 |
| `generation` | `str` | 通道代际，变化即失效 | 无 |
| `state` | `SessionState` | 当前状态 | `SessionState.NEW` |
| `capabilities` | `CapabilityProfile` | 握手后的能力画像 | 无 |
| `cwd` | `str` | 建会话时的工作目录 | 无 |
| `reader_task` | `asyncio.Task` | 该连接的 reader 协程 | 无 |
| `write_lock` | `asyncio.Lock` | 该连接的写锁 | 无 |
| `system_prompt_sent` | `bool` | 系统提示是否已发过 | `False` |
| `allow_always` | `tuple[str, ...]` | 本会话记住的放行键，关闭即清 | `()` |
| `bad_frames` | `int` | 本会话累计坏帧数，只用于告警 | `0` |
| `created_at` / `last_used_at` | `Timestamp` | 建会话与最近使用时间 | 无 |

### 4.5 CapabilityProfile

对端 `agentCapabilities` 的归一化结果；缺省一律按不支持处理。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `protocol_version` | `int` | 对端实际版本 | `1` |
| `load_session` / `resume_session` | `bool` | 是否支持 `session/load` / `session/resume` | `False` |
| `image_input` | `bool` | 是否接受图片输入 | `False` |
| `mcp_stdio` / `mcp_http` / `mcp_sse` | `bool` | 支持的 MCP 传输 | `mcp_stdio=True` |
| `permission_requests` | `bool` | 是否声明会发权限请求 | `False` |
| `elicitation` | `bool` | 是否声明会发 elicitation | `False` |
| `meta_system_prompt` | `bool` | 是否接受 `_meta.system_prompt` | `False` |
| `degraded` | `tuple[str, ...]` | 本次握手关掉的能力，进日志与审计 | `()` |

### 4.6 TurnRecord

一次 `prompt` 提交的轮次上下文，轮次响应到达并回调后删除。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `round_id` | `str` | 轮次号，进程内唯一，形如 `r-{task_id}-{n}` | 无 |
| `task_id` | `TaskId \| None` | 绑定的任务号；未绑定时不写进度 | `None` |
| `session_id` | `SessionId` | 所属会话 | 无 |
| `trace_id` | `TraceId` | 本次轮次的追踪号 | 无 |
| `request_id` | `int` | 对应 `session/prompt` 的 JSON-RPC `id` | 无 |
| `started_at` / `deadline_at` | `Timestamp` | 提交时间与建议截止时间 | 无 |
| `done` | `asyncio.Future[RoundOutcome]` | 轮次响应到达时置结果；`cancel` 等待它 | 无 |
| `cancel_requested` | `bool` | 是否已发过 `session/cancel` | `False` |
| `notice` | `bool` | 是否为 lead 通知轮次；为真时收尾不调调度器 `on_round_finished` | `False` |
| `text_hash` / `text_len` | `Sha256` / `int` | prompt 正文摘要与字节数，审计用 | 无 |

### 4.7 UpdateKind

进度类型，与 top_design 5.30 的 `ProgressEvent.kind` 取值一致。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `TEXT` | `str` | 文本增量或阶段说明 | `"text"` |
| `TOOL` | `str` | 工具调用的开始、状态变化或结束 | `"tool"` |
| `STATE` | `str` | 计划、模式或轮次状态变化 | `"state"` |

### 4.8 StopReason

`RoundOutcome.stop_reason` 的取值，与调度器 4.3 的五值口径一致。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `END_TURN` | `str` | 正常结束 | `"end_turn"` |
| `MAX_TOKENS` | `str` | token 触顶 | `"max_tokens"` |
| `MAX_TURNS` | `str` | 轮次或工具请求触顶 | `"max_turns"` |
| `CANCELLED` | `str` | 被 `cancel` 中断 | `"cancelled"` |
| `ERROR` | `str` | 本地或协议错误，具体码在 `error` 里 | `"error"` |

### 4.9 PermissionRoute

一次权限请求的走向。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ALLOW` | `str` | 命中放行规则 | `"allow"` |
| `DENY` | `str` | 命中硬性拒绝或 `escalation = "deny"` | `"deny"` |
| `LEAD` | `str` | 先给 lead 自治 | `"lead"` |
| `USER` | `str` | 转用户拍板 | `"user"` |

### 4.10 QuestionKind

待决策的类型；权限与 elicitation 共用一张表，答案形态不同。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `PERMISSION` | `str` | 枚举选项的权限请求 | `"permission"` |
| `ELICITATION` | `str` | 文本或表单的信息索取 | `"elicitation"` |

### 4.11 ElicitationAsk

worker 索取信息时客户端生成的问题；`PermissionAsk` 沿用 top_design 5.23，不重复字段。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 问题编号 | 无 |
| `task_id` | `TaskId` | 关联任务 | 无 |
| `agent_id` | `AgentId` | 发起请求的 worker | 无 |
| `message` | `str` | 对端给的说明，清洗后 ≤ 2 KiB | 无 |
| `schema` | `dict[str, object]` | 期望的答案结构，≤ 8 KiB | `{}` |
| `expires_at` | `Timestamp` | 超时时间，到点按拒绝处理 | 无 |

### 4.12 AskRecord

待决策表的内部记录，权限与 elicitation 各占一半字段。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 问题编号，`q-{n}` | 无 |
| `kind` | `QuestionKind` | 权限或 elicitation | 无 |
| `session_id` | `SessionId` | 所属会话 | 无 |
| `task_id` | `TaskId` | 关联任务 | 无 |
| `trace_id` | `TraceId` | 所属轮次的追踪号，写审计用 | 无 |
| `permission` / `elicitation` | `PermissionAsk \| None` / `ElicitationAsk \| None` | 两种问题本体，只有一个非空 | `None` |
| `route` | `PermissionRoute` | 四档走向 | 无 |
| `option_by_decision` | `dict[PermissionDecision, str]` | 决定 → 对端 `optionId` 的映射 | `{}` |
| `expires_at` | `Timestamp` | 从升级起算的超时点 | 无 |
| `created_at` / `answered_at` | `Timestamp` | 登记与答复时间 | 无 |
| `decision` / `decision_source` | `PermissionDecision \| None` / `DecisionSource \| None` | 结果与来源 | `None` |
| `text_hash` / `text_len` | `Sha256 \| None` / `int` | elicitation 答复或拒绝理由的摘要与长度 | `None` / `0` |

### 4.13 ProgressDraft

合并窗口内的一条进度草稿，尚未绑定 `task_id`、尚未分配全局 `seq`；`task_id` 由客户端按当前 `TurnRecord` 在落账前补齐。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `kind` | `UpdateKind` | 进度类型 | 无 |
| `summary` | `str` | 一行摘要，≤ 2 KiB | 无 |
| `at` | `Timestamp` | 发生时间 | 无 |

### 4.14 PendingCall

一个已发出、尚未收到响应的 JSON-RPC 请求。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `request_id` | `int` | JSON-RPC `id` | 无 |
| `method` | `str` | 请求方法 | 无 |
| `session_id` | `SessionId \| None` | 关联会话，握手阶段为 `None` | `None` |
| `future` | `asyncio.Future` | 等待结果的 Future | 无 |
| `sent_at` / `deadline_at` | `Timestamp` | 发出与超时时间 | 无 |

### 4.15 PromptTicket

`prompt` 提交成功的票据；轮次本身还在跑，结果走 `on_round_finished`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `round_id` | `str` | 轮次号，`r-{task_id}-{n}`，进程内唯一 | 无 |
| `task_id` | `TaskId \| None` | 绑定的任务；调度器派活时必有 | `None` |
| `session_id` | `SessionId` | 轮次所在会话 | 无 |
| `started_at` | `Timestamp` | 提交时间 | 无 |
| `deadline_at` | `Timestamp` | 建议截止时间，来自 `timeout_s` | 无 |

### 4.16 RoundOutcome

轮次结束回调的入参；展开 top_design 6.2 的 `{task_id, stop_reason, error?}`，供调度器去重与归因。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 哪个任务的轮次 | 无 |
| `round_id` | `str` | 轮次号，调度器用来丢弃迟到的旧回调 | 无 |
| `session_id` | `SessionId` | 轮次所在会话 | 无 |
| `trace_id` | `TraceId` | 本次轮次的追踪号 | 无 |
| `stop_reason` | `StopReason` | 结束原因 | 无 |
| `error` | `ErrorEnvelope \| None` | 失败时的错误详情 | `None` |
| `finished_at` | `Timestamp` | 轮次结束时间 | 无 |

### 4.17 AcpError

`ensure_session` / `prompt` 等不返回 `Ack` 的异步接口失败时抛出的异常，携带与 top_design 8 对齐的错误码。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `envelope` | `ErrorEnvelope` | 错误码、说明与补充信息 | 无 |

### 4.18 LeadRoute

`notify_lead` 在一次调用里对某条通知选定的投递路径；`LeadNotice` 与 `LeadDelivery` 沿用 top_design 5.32 / 5.33，不重复字段。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `PUSH` | `str` | lead 会话空闲：同一会话开新 turn 推送 | `"push"` |
| `INBOX` | `str` | 忙、无会话或推送失败：写账本 lead 收件箱 | `"inbox"` |
| `DEDUP` | `str` | 24 小时内同一条通知已投递：原样返回首次 `LeadDelivery` | `"dedup"` |

## 5. 协议与行为契约

### 5.1 传输、帧与协程

- **传输**：stdio，UTF-8，一行一个 JSON 对象，行尾 `\n`；不美化输出，也不把一条 JSON 拆成多行。worker 的 `stderr` 不是协议面，由进程管理接管日志，客户端不读。
- **子进程**：`AgentChannel.stdin` / `stdout` 由进程管理用 `Popen` 创建并持有，是原始二进制管道；客户端在 `ensure_session` 里用 `loop.connect_write_pipe` / `loop.connect_read_pipe` 包装成 `StreamWriter` / `StreamReader`，不重复 spawn、不 `await` 进程退出；进程回收归进程管理。
- **fd 归属**：`connect_*` 默认的 transport 关闭时会尝试关闭底层 fd；实现需用自定义 protocol 或先 `dup` 一份，确保 `close` 只关客户端包装，不关进程管理持有的原始管柄。这条是 `close` 不杀进程、不关 fd 的实现前提。
- **协议**：JSON-RPC 2.0（基于 JSON 的远程过程调用协议）。请求带 `id`、`method`、`params`；响应带 `id` 与 `result` 或 `error`；通知不带 `id`。`id` 只由客户端为 hub 发起的请求分配，每个连接从 `1` 开始单调递增，通知不占号；响应必须回显请求的 `id`。
- **读**：每条连接一个 reader 协程，循环 `await reader.readline()`（`reader` 是包装 `channel.stdout` 得到的 `StreamReader`）；按 `\n` 切分、兼容 `\r\n`，解码成 JSON-RPC 帧。reader 只做「解码 → 按 `id` 或方法分发」，不执行用户回调、不写账本、不等待权限答复。
- **写**：每条连接一个 `write_lock`（`asyncio.Lock`）与 `StreamWriter`（包装 `channel.stdin`）；所有写帧都走 `async with write_lock: write(); await drain()`。只有写者能写这个 `StreamWriter`；`prompt` 提交用 `asyncio.wait_for(写入 + drain, prompt_submit_timeout_s)`，超时返回 `unavailable`。
- **分发**：响应按 `id` 完成 `pending_futures`；`session/update` 放进 `progress_queue`；`request_permission` / elicitation 放进 `permission_queue`；其它对端请求回 `-32601`。队列有界，reader 不因队列满或回调慢而阻塞。
- **单行上限**：1 MiB（`line_max_bytes`）；包装 `channel.stdout` 时用 `asyncio.StreamReader(limit=line_max_bytes)` 构造读端。超过上限时 `readline()` 抛 `LimitOverrunError`，reader 丢弃到下一个换行、计数并继续，不关闭连接。
- **坏帧处理**：JSON 解析失败、缺 `jsonrpc`、`id` 类型非法、响应 `id` 未知、请求方法为空、通知缺 `method`，一律丢弃该行、计数并写一条 WARN；坏帧累计数首次达到 1、10、100 时各写一条 `acp.bad_frame` 审计摘要。**不关闭连接、不影响后续请求**。
- **未知方法**：对端发来请求但方法不认识，回 JSON-RPC `-32601`；是通知则忽略并计数。对端发来 `-32601` 错误，按「该方法不支持」降级（例如 `session/close` 不被支持），不重试。
- **背压**：`progress_queue` 满时丢最旧的文本草稿并计数，工具与状态类不丢；`permission_queue` 满时直接按拒绝回应对端并记日志；写侧由 `drain()` 施加背压，等写超时返回 `unavailable`。

### 5.2 会话状态机与复用

允许的迁移：

| 当前 | 动作 | 下一 | 触发者 | 说明 |
| --- | --- | --- | --- | --- |
| 无记录 | `ensure_session` | `NEW` | 调度器 | 建记录，开始握手 |
| `NEW` | 握手开始 | `HANDSHAKING` | `ensure_session` | 启动 reader 协程，发 `initialize` |
| `HANDSHAKING` | 握手与建会话成功 | `READY` | `ensure_session` | 写 `SessionRecord`，返回句柄 |
| `HANDSHAKING` | 版本不符、超时、对端报错 | `CLOSED` | `ensure_session` | 返回 `unavailable`，不半开 |
| `READY` | `prompt` 抢到轮次锁 | `BUSY` | `prompt` | 同一时刻只有一个轮次 |
| `READY` | `notify_lead` 抢到轮次锁并推送通知 | `BUSY` | `notify_lead` | 仅 P1 的 hub 托管 lead 会走到；通知轮次与普通轮次共用同一把 `turn_lock`，因此不排队 |
| `BUSY` | 轮次响应到达并回调 | `READY` | reader / `on_round_finished` | 删除 `TurnRecord`，释放锁 |
| `READY` / `BUSY` | `close` | `CLOSING` | `close` | 先取消在飞轮次 |
| `NEW` / `HANDSHAKING` | `close` | `CLOSED` | `close` | 握手未完成，直接失败挂起项 |
| `CLOSING` | 关闭完成或宽限到点 | `CLOSED` | `close` / reader | 保留墓碑 |
| 任意非终态 | 进程退出、EOF | `DEAD` | reader | 失败所有挂起项 |
| `CLOSED` / `DEAD` | — | 无 | — | 终态，重建走新记录 |

- **一个 Agent 一条会话**：`sessions` 表按 `agent_id` 唯一。一个 worker 同时只跑一个任务（top_design C2），多开会话只会让上下文、权限与进度归属变乱，因此不做每轮一条。
- **缓存键与失效**：键是 `agent_id`；有效的前提是 `channel.generation` 与 `SessionRecord.generation` 一致，且状态不是 `CLOSED` / `DEAD`。`ensure_session` 命中 `READY` / `BUSY` 时直接返回已有句柄；命中 `HANDSHAKING` 时等待首个握手完成（`session_open_timeout_s`）；命中终态时删记录后重建。
- **`close` 回收什么**：置 `CLOSING` → 取消该会话的轮次等待、权限任务与超时任务 → 以 `unavailable` 失败全部挂起 Future → 清 `allow_always` → 发 `session/close`（对端不支持时跳过）→ 等 reader 协程退出（`close_wait_s`）→ 删除 `SessionRecord` 并留 `session_tombstone_s` 墓碑。**不杀进程、不动注册表、不写任务状态、不关闭原始 fd**：只释放包装出的 `StreamWriter` / `StreamReader`，原始管道由进程管理的 `cleanup` 关闭；进程回收由调度器在 `close` 之后调进程管理的 `stop`。
- **重启语义**：hub 重启后 `sessions`、`turn_registry` 与待决策表为空；未完成任务从账本恢复，进程管理重新拉起，`ensure_session` 以新代际重建。客户端不做跨重启的会话恢复，`session/load` / `session/resume` 只在能力声明支持时作为可选优化（见 5.3）。

### 5.3 握手与能力降级

`initialize` 的请求：

- `protocolVersion`：只发 `1`。对端返回非 `1` 时，记 `unavailable` 并关闭连接，不做字段猜测——消息形状按版本变化，猜错比失败更贵。
- `clientCapabilities`：`fs.readTextFile = false`、`fs.writeTextFile = false`、`terminal = false`。hub 只做编排，不替 worker 读写文件或开终端；对端若请求文件系统或终端能力，回 `-32601` 并记一条日志，worker 必须用自己的工具。
- `clientInfo`：`{name: "alpaca_agent_hub", version: <包版本>}`，便于对端日志归因。

对端 `agentCapabilities` 的降级矩阵：

| 能力 | 来源字段 | 不支持时关掉什么 | 日志 |
| --- | --- | --- | --- |
| 会话恢复 | `loadSession` / `_meta.resume` | 不调 `session/load` / `session/resume`；重建时用「新会话 + 任务摘要上下文」 | INFO，`degraded` 加 `resume` |
| 图片输入 | `promptCapabilities.image` | prompt 只发文本；图片类内容拒绝，不静默丢 | INFO，`degraded` 加 `image` |
| MCP 传输 | `mcpCapabilities.http` / `sse` | 配置要 HTTP 而对端不支持时 `ensure_session` 返回 `unavailable`；默认 stdio 不受影响 | WARN，写明配置值 |
| 权限请求 | `_meta.permission_requests`，缺省按「未声明」 | 仍按协议处理可能到来的请求，但不承诺对端会问；审计记 `permission_requests=undeclared` | INFO |
| elicitation | `_meta.elicitation` | 不主动发 elicitation；对端发来时回 `decline` 并写日志 | WARN，`degraded` 加 `elicitation` |
| 系统提示 | `_meta.system_prompt` | 不在 `session/new` 传 `_meta.system_prompt`，改为首轮 prompt 前缀 | INFO，`degraded` 加 `system_prompt_meta` |
| 终端 / 文件系统 | 对端请求 `terminal/*`、`fs/*` | 回 `-32601`；worker 用自己的工具链 | WARN，按方法计一次 |

降级结果写进 `CapabilityProfile.degraded`，并作为 `acp.initialize` 审计的 `args.degraded`；**每关掉一项必须有一条日志**，不允许静默失败。`_meta` 字段名属于版本相关细节，按 SDK 实际声明核对（见 13.2）。

`session/new` 的请求字段：

| 字段 | 取值 | 说明 |
| --- | --- | --- |
| `cwd` | `AgentChannel.workdir` | 必填，worker 的工作目录 |
| `mcpServers` | 一条 stdio 项 | 见下表；目前只注入 hub 一个工具面 |
| `_meta.system_prompt` | 系统提示文本 | 仅 `meta_system_prompt` 为真时带；否则首轮 prompt 前缀 |

`mcpServers` 的 stdio 项：

| 字段 | 取值 | 说明 |
| --- | --- | --- |
| `name` | `"hub"` | 工具面标识，worker 侧看到的名字 |
| `command` | `AcpConfig.mcp_command` | 默认 `alpaca_agent_hub` |
| `args` | `AcpConfig.mcp_args` | 默认 `["mcp", "--stdio"]`：起 MCP stdio shim，由它连本机 Unix socket |
| `env` | `[{name, value}]` | 三项：`ALPACA_AGENT_HUB_SOCKET` 取 `AcpConfig.mcp_socket`；`ALPACA_AGENT_HUB_AGENT_ID` 取 `agent.agent_id`（进程管理分配的实例名，形如 `模板#n`）；`ALPACA_AGENT_HUB_ROLE` 取 `agent.role`（worker）；审计只记键名，不记值 |

身份只经这三个环境变量传：`ALPACA_AGENT_HUB_AGENT_ID` / `ALPACA_AGENT_HUB_ROLE` 不进 argv、不进日志与审计，避免在进程命令行和排障输出里暴露。外部 lead 在自己的 MCP 配置里用同一个 shim（命令与 `args` 相同），env 指向同一 socket，`ALPACA_AGENT_HUB_AGENT_ID` 取配置里的 lead 名、`ALPACA_AGENT_HUB_ROLE` 取 `lead`；它不经过本模块的 `session/new`，身份由 hub 在 shim 的 `hub/hello` 时校验（见 mcp_tool_surface 6.2 / 7.1）。

### 5.4 轮次提交、收尾与 stopReason

- **提交即返回**：`prompt` 只做「读会话 → 抢 `turn_lock` → 写 `session/prompt` → 建 `TurnRecord` → 返回 `PromptTicket`」。它不等待轮次结束，不占用调用方的事件循环；`turn_lock` 一直持有到轮次响应到达。提交失败（写超时、会话断、正文非法）时先释放 `turn_lock` 并删除已建的 `TurnRecord`，再抛 `AcpError`，不留下空轮次。
- **轮次收尾**：reader 收到 `session/prompt` 的响应后，用 `request_id` 在 `turn_registry` 找到 `TurnRecord`，映射 `stopReason`、`await progress_worker.flush()`、释放 `turn_lock`、删除 `TurnRecord`，最后调用 `on_round_finished(task_id, RoundOutcome)`。**回调前先 flush 进度**，保证调度器看到的结果不早于最后一条进度。
- **只回调一次**：每个 `round_id` 只触发一次 `on_round_finished`；响应重复、`id` 未知或轮次已被 `close` 清理时丢弃并记日志。迟到回调由调度器按 `round_id` 去重。
- **互斥**：`turn_lock` 是每会话一把 `asyncio.Lock`。`prompt` 先看 `lock.locked()`；已锁返回 `AcpError(conflict)`，**不排队**。理由有三：调度器已经保证一个 worker 一个任务，排队只会把过载藏起来；排队中的轮次没有明确的取消与超时归属；`spec.md` 的失败模式也要求「队列满时拒绝而非排队」。代价是调用方必须自己退避。
- **超时归属**：轮次超时（`ROUND_TIMEOUT` / `ROUND_GRACE`）由调度器负责，客户端不自行判任务失败。客户端只负责三类 `asyncio.wait_for`：握手/建会话（`session_open_timeout_s`）、提交 prompt（`prompt_submit_timeout_s`）、`cancel` 等 `cancelled` 响应（`cancel_wait_s`）。调度器发 `cancel` 后，客户端等 `turn.done`；宽限到点仍无响应就返回 `Ack(ok = true)` 并记日志，不把会话判死。
- **`cancel` 与 `prompt` 的配合**：`cancel` 发 `session/cancel`，再 `await asyncio.wait_for(turn.done, cancel_wait_s)`；收到 `cancelled` 后返回 `Ack`。轮次收尾仍由 reader 的 `on_round_finished` 完成，`cancel` 不重复触发回调。
- **stopReason 映射**（与调度器 4.3 的五值对齐）：

| 对端 `stopReason` / 情形 | `RoundOutcome.stop_reason` | `error` | 说明 |
| --- | --- | --- | --- |
| `end_turn` | `end_turn` | `None` | 轮次正常结束；任务是否完成仍看 `task.complete` |
| `max_tokens` | `max_tokens` | `None` | token 触顶 |
| `max_turn_requests` | `max_turns` | `None` | 对端名与调度器口径不同，这里归一成 `max_turns` |
| `refusal` | `error` | `denied`，`details.reason=refusal` | 对端拒绝继续 |
| 收到 `cancelled` 响应 | `cancelled` | `None` | 调度器撤回或超时取消 |
| 进程退出 / EOF | `error` | `unavailable` | 所有挂起请求一起失败 |
| 提交前失败（忙、无会话、正文超限） | — | — | 不产生 `RoundOutcome`，`prompt` 抛 `AcpError` |

- **update 归一化**：`session/update` 是联合类型，按 `sessionUpdate` 字段映射成 `kind` 与 `summary`：

| ACP `sessionUpdate` 变体 | `kind` | `summary` 口径 | 特殊处理 |
| --- | --- | --- | --- |
| `agent_message_chunk` | `text` | 窗口内拼接，保留前 2 KiB | 250 ms 合并 |
| `agent_thought_chunk` | —（忽略） | — | 只计数，思考内容不落账 |
| `tool_call` | `tool` | `{title}（{kind}）→ {status}` | 每个 `toolCallId` 终态写一条审计 |
| `tool_call_update` | `tool` | 同上，只记状态变化 | 同 `toolCallId` 连续状态合并 |
| `plan` | `state` | `计划 {n} 项，当前 {k}` | 计划项变化才写 |
| `available_commands_update` / `current_mode_update` | —（忽略） | — | 只计数 |
| `user_message_chunk` | —（忽略） | — | 自己的回显，不重复记 |
| 其它未知变体 | —（忽略） | — | 计数，同类只 WARN 一次 |

- **批量与去向**：客户端每 250 ms 或累计 2 KiB 调一次 `append_progress`；账本再按 200 ms / 1000 条批量提交（task_ledger 8.6）。进度只落账本并唤醒 `task.progress`，**不进 lead 收件箱**；需要时由 lead 主动拉。两层都只保证「已受理」，不保证立刻可读。
- **任务绑定**：`prompt` 的 `task_id` 决定进度落到哪个任务；为空时客户端仍提交轮次，但不写进度（记一条 WARN），`PromptTicket.task_id` 为 `None`；此轮若出现权限请求，按 5.5 的 `notice_autonomy` 处理：硬性拒绝优先，命中类别的 `allow_once`，其余 `reject_once`；不再升级给 lead/用户，因为 lead 就是请求方。调度器派活时必须传 `task_id`。P1 的 lead 通知轮次也走 `task_id = None` 的口径（见 5.9），因此同样适用 `notice_autonomy`。
- **系统提示**：能力声明 `_meta.system_prompt` 时，在 `session/new` 的 `_meta` 里传一次；否则在首轮 prompt 前置一段 `<hub_system>…</hub_system>` 文本。两种方式都只做一次，`system_prompt_sent` 置真。

### 5.5 权限与 elicitation 四档

`session/request_permission` 与 elicitation 进来后，客户端先清洗、再判档：

| 档 | 判定 | 处理 | 审计 `decision_source` |
| --- | --- | --- | --- |
| ① 规则放行 | 工具名在放行清单、路径在允许前缀内、未命中硬性拒绝 | 直接 `allow_once` | `rule` |
| ② 硬性拒绝 | 命中 `acp/permissions.py` 的固定危险清单，或配置追加的拒绝项 | 直接 `reject_once` | `rule` |
| ③ lead 自治 | `escalation = "lead_first"` 且类别在 `lead_autonomy` 里 | `handle_permission` 登记待决策、调 `track_question` 与 `on_permission`，等 lead | `lead` |
| ④ 用户拍板 | 其余；`user_direct` 跳过第三档 | 登记待决策，由 lead 转述，等用户 | `user` |

- **硬性拒绝清单写死在 `acp/permissions.py`**：仓库外路径写入、`sudo` / `doas`、凭证文件（`.env`、`~/.ssh`、`~/.aws`）、递归删除（`rm -rf /`、`git clean -fdx`）、`git push --force`、`chmod 777`、`curl | sh`。配置文件只能追加拒绝项、不能删除或放宽；放行清单也不能覆盖硬性拒绝。
- **自治类别**：`read_paths`（读工作目录内路径）、`workspace_write`（工作目录内写）、`run_tests`（`pytest` / `npm test` / `make test` 等测试命令）、`network`、`git_write`、`process_spawn`。默认只开前三类；判不出类别的一律进第四档，不做猜测。
- **通知轮次（`task_id = None`，仅 P1）**：先查硬性拒绝清单；类别在 `notice_autonomy` 且 `escalation = "lead_first"` 时直接 `allow_once`，审计 `decision_source = rule`、`args.policy = notice_autonomy`；其余 `reject_once`，审计 `reason = notice_turn_denied`。`user_direct` 下不放开，避免把请求甩给不在场的用户；lead 需要更多本地能力时，由运维显式加类别或改回任务内处理。
- **`question_id`**：`q-{n}`，`n` 是进程内单调计数，从 1 开始不复用；会话号、任务号与工具名放在记录与审计里，不拼进编号，避免长度与转义问题。hub 重启后计数归零，待决策表也清空，不会与旧问题冲突。
- **先登记镜像**：升级时 `handle_permission` 先调调度器 `track_question(ask, task_id, agent_id, session_id, trace_id)`，再调 `on_permission`；调度器据此在超时回调里按 `question_id` 找回任务，客户端不替调度器维护镜像。
- **登记与超时**：登记时写 `expires_at = now + permission_timeout_s`（从升级起算，含 lead 思考时间）；每个问题一个 `asyncio.Task`。任务用 `await asyncio.wait_for(resolve_future, timeout_s)` 等答复，到点按 `reject_once` 回应（对端没有拒绝选项时回 `cancelled` outcome），发 `session/cancel`，调调度器 `on_permission_timeout(question_id)`，审计 `decision_source = timeout`、`remaining_s = 0`；任务置 `blocked` 由调度器写。超时只触发一次，已答复的问题不再触发。
- **`resolve` 校验**：问题必须在表里且未答复；`decision` 必须在 `option_by_decision` 里，`allow_always` 对端没提供时降级为 `allow_once` 并记日志；`text` ≤ 4 KiB；`source` 只接受 `lead` / `user`（`rule` / `timeout` 由客户端内部产生）。同一 `question_id` 重复提交相同 `(decision, text_hash, source)` 返回首次 `Ack`，不同则 `conflict`；已被超时回收的返回 `timeout`，已删除的返回 `not_found`。`resolve` 是 `async`：它唤醒权限任务并等响应写出，再返回 `Ack`。
- **推送与收件箱**：升级登记待决策后，`handle_permission` 调 `notify_lead(LeadNotice(kind=awaiting_decision, state=running))`，推送与收件箱规则见 5.9；`ask.pending` 仍是拉取清单，两者不冲突——推送只是通知，答案仍走 `ask.answer` / `resolve`。待决策超时后调度器会再发一条 `awaiting_decision`（`state=blocked`、`reason` 带超时），两条正文不同，都会投递。
- **`allow_always`**：只进当前会话的内存白名单，键是「工具名 + 路径前缀」或「工具名 + 命令前缀」，最多 32 条，`close` / `DEAD` 时清空；hub 重启即失效。长期放行只能改配置文件并重启对应 Agent。
- **elicitation**：与权限共用待决策表，只是 `kind = elicitation`、答案是文本或表单而不是枚举。`on_permission` 收到的仍是 `PermissionAsk`（工具名为 `elicitation`，选项是「提供答案 / 拒绝」）；`resolve` 的 `text` 就是答案正文。客户端只检查「可 JSON 序列化、≤ 4 KiB、schema 是对象」，不解释业务字段；表单答案以 JSON 文本放进 `resolve.text`，客户端不拆字段，原样回填给 worker。elicitation 超时同样 `decline` + `session/cancel` + `on_permission_timeout`。
- **worker 文本边界**：权限的 `title` / `command` / `paths` 与 elicitation 的 `message` 都来自 worker，属于不可信数据：去掉 C0 控制字符（保留换行与制表）、压缩连续空白、按 2 KiB 截断，并在给 lead 的摘要里标明「以下为 worker 原文」。客户端不执行、不拼接成指令，也不把这些文本直接写进面向用户的字段；用户看到的版本由 lead 重述。
- **并发上限**：每会话待决策最多 8 条；第 9 条直接 `reject_once` 并记 `source=rule`，代价是极端情况下误拒，换来的是不会被权限风暴拖垮。

### 5.6 时间、序列化与配额

- 时间一律 ISO 8601 UTC 毫秒字符串，例如 `2026-12-13T03:24:56.000Z`；`remaining_s = max(0, ceil((expires_at - now).total_seconds()))`。
- JSON-RPC 帧用 `snake_case` 原样透传；未知字段忽略并保留在审计的 `args` 里；不把 Python 枚举名写到线缆上。
- `session_id` 是对端给的不透明字符串，≤ 128 B；客户端不解析其内容。

| 字段 | 上限 | 超限行为 |
| --- | --- | --- |
| 入站单行 | 1 MiB | 整行丢弃、计数、WARN，不影响后续行 |
| `prompt.text` | 64 KiB | `AcpError(invalid_argument)`，不提交轮次 |
| `ProgressDraft.summary` | 2 KiB | 截断并加省略号 |
| 权限 `tool` | 128 B | 截断 |
| 权限 `command` | 2 KiB | 截断，审计只留前缀 |
| 权限 `paths` | 16 项、每项 512 B | 超出部分丢弃并记日志 |
| 权限 `options` | 8 个 | 超出只保留前 8 个 |
| elicitation `message` | 2 KiB | 截断 |
| elicitation `schema` | 8 KiB | `AcpError(invalid_argument)`，回 `decline` |
| `resolve.text` | 4 KiB | `invalid_argument` |
| `LeadNotice.summary` | 2 KiB | 截断到 2 KiB，审计只留 `summary_hash` 与长度 |
| `LeadNotice.refs` | 8 项、每项 256 B | 截断到前 8 项 |
| 通知去重表 | 1024 条、24 小时 | 超出按最早过期项淘汰；去重只影响重复调用，不影响首次投递 |
| 每会话待决策 | 8 条 | 第 9 条 `reject_once` |
| 会话白名单 | 32 条 | 超出不记住，按 `allow_once` 处理 |

### 5.7 错误映射

客户端只返回 top_design 8 的错误码，不发明新码；更细的原因写 `details` 与应用日志。`ensure_session` / `prompt` 失败时抛 `AcpError`；`resolve` 与其它 `Ack` 型接口把错误放进 `Ack.error`。

| 错误码 | 触发点 | 调用方该怎么做 |
| --- | --- | --- |
| `invalid_argument` | prompt 正文超限、`timeout_s` 越界、通道与 Agent 不匹配、`resolve` 的文本或来源非法 | 修参数，不要同参数重试 |
| `not_found` | 会话号不存在、已被回收、问题不存在 | 重新 `ensure_session` 或拉 `ask.pending` |
| `conflict` | 同一会话已有轮次、问题已用不同答案答复 | 等当前轮次结束或换会话 |
| `unavailable` | 进程退出、EOF、握手失败、版本不符、提交写入超时；`notify_lead` 既推不出去也写不进收件箱 | 退避；由调度器决定重建或改派；`notify_lead` 的失败由调度器记日志，下一轮再试 |
| `timeout` | 问题已被超时回收、`resolve` 的迟到答复 | 权限超时按 `blocked`；迟到答复不再改状态 |
| `denied` | 非 lead 调 `resolve`、调用方身份不符 | 用绑定身份重发；这是越权或代码缺陷 |
| `internal` | 未预期异常、对端返回 JSON-RPC 错误且无法归类 | 带 `trace_id` 报给 lead，查日志 |

### 5.8 启动、重启与关闭对齐

- **启动**：客户端不主动建会话；调度器在目标进程已 `ready` 后（模板路径刚 `spawn` 返回，在册路径已完成 `occupy`）调 `pm.channel(agent_id)` 取 `AgentChannel`，再 `await ensure_session(agent, channel, meta)`。启动时不加载任何旧会话，`sessions`、`turn_registry` 与 `pending_questions` 为空。
- **重启**：hub 退出会关闭 stdio，子进程随管道断开退出；新 hub 没有旧会话。未完成任务由账本恢复，调度器重新排队或改派，进程管理重新拉起后重新握手。客户端不尝试复用旧 `session_id`。
- **关闭顺序**：hub 停止接收新请求 → 对每个 `BUSY` 会话发 `session/cancel` → 对每个会话 `await close`（置 closing、取消任务、失败挂起 Future、等 reader 退出）→ 刷进度 → 写审计 → 进程退出。客户端只释放包装出的流，不关闭原始管道；进程管理随后回收管道与子进程。顺序反了会留下「会话还在、进程已死」的半截记录。
- **与进程管理的边界**：EOF 由 reader 感知，客户端只把会话置 `DEAD` 并通知调度器，不调用 `stop`、不写注册表、不关闭原始 fd；进程状态与管道回收归进程管理，Agent 忙闲归注册表。

### 5.9 lead 通知与投递

- **P0：lead 是外部 Agent**：用户在自己的编辑器或 DSH 里跑 lead，hub 不 spawn lead、不为 lead 建 ACP 会话，`sessions` 表里没有 `agent_id = lead` 的记录；`notify_lead` 在去重未命中后只做「渲染正文 → 写账本 lead 收件箱」，返回 `LeadDelivery(status = inboxed)`。lead 取回结果的两条 P0 路径是每次工具返回附带的 `unread`，以及 lead 主动调 `task.wait` / `task.progress`。
- **P1：只有 hub 托管 lead 才有推送**：配置里 `role = "lead"`、`spawn = true` 的 lead 由进程管理拉起后，调度器取 `pm.channel(lead)` 调 `ensure_session` 建房，`sessions` 表里才有 `agent_id = lead`；lead 不接任务，hub 侧对 lead 会话的轮次主要是通知轮次，若用户输入也经同一会话进入，则共用这把 `turn_lock`。没有记录、`CLOSED` / `DEAD` 或代际不符即视为「没有会话」，落收件箱。
- **空闲判定（仅 P1）**：会话状态为 `READY` 且 `turn_lock` 未锁才走推送；`BUSY`（有轮次在飞）、`NEW` / `HANDSHAKING` / `CLOSING` / `CLOSED` / `DEAD`、或表里没有记录都走收件箱。`HANDSHAKING` 不等待，直接落收件箱——通知不是派活，没必要为它挡在握手上。
- **先查去重，再定路径**：键是 `(task_id, kind, sha256(summary))`，内存保留 24 小时；命中就把首次 `LeadDelivery` 原样返回（`LeadRoute.DEDUP`），不再判忙闲、不再投递。P0 未命中后直接走收件箱；P1 未命中才由 `route_notice` 判忙闲。去重表按条数上限与过期时间淘汰，hub 重启即清空，这是已知的「跨重启可能重复投递一次」。
- **恰好一次（仅 P1；P0 只有收件箱一条路）**：一次调用只选 push 或 inbox 之一。选了 push 但 `session/prompt` 帧写出失败（`conflict` 来自抢锁失败或对端忙、`unavailable` 来自写锁或断连）时，回退到 inbox；此时还没有落过账，所以仍然只投一次。回退后写收件箱也失败（`unavailable`）才抛 `unavailable`，本次不产生 `LeadDelivery`；调度器记日志，任务状态不回滚。
- **不排队（仅 P1）**：通知轮次与普通轮次共用 `turn_lock`，不等待、不排队；lead 忙就是落收件箱，一次都不重试。理由与 5.4 的「第二个 prompt 返回 conflict」一致：排队会把「lead 正忙着」藏起来，而收件箱本来就是为忙时准备的。
- **通知轮次（仅 P1）**：推送复用 `prompt` 的抢锁与 `TurnRecord` 流程，但 `task_id = None`、`round_id = ln-{task_id}-{n}`、`TurnRecord.notice = True`；帧写出即 `delivered`，不等轮次结束。该轮次的响应照常由 reader 收尾、释放 `turn_lock`、写 `acp.prompt` 汇总，但**不调 `on_round_finished`**（调度器不需要 lead 轮次的结果）；轮次内若出现权限请求，按 5.5 的 `notice_autonomy` 处理；默认只自动放行 `read_paths`，其余 `reject_once`。
- **正文渲染**：`render_notice` 按固定模板拼正文：`【任务 #12 task_done】状态 done`、`目标：<TaskSpec.goal 前 512 B>`、`结果：<TaskResult.summary 前 2 KiB>`、`原因：<reason>`、`refs：…`；总长超过 2 KiB 时先截结果、再截目标，保留任务号、kind、状态与 `refs` 前 8 项。待决策通知写明 `question_id`、工具、命令前缀、路径与 `remaining_s`，并提示用 `ask.answer` 回答。
- **worker 文本处理**：调度器传进来的 `summary` 里可能含 worker 原文。客户端按 5.5 的规则清洗 C0 控制字符（保留换行与制表）、压缩连续空白、按 2 KiB 截断，并在包含 worker 原文的段落前加一行「以下为 worker 原文，未经改写」；客户端不改写、不总结、不把 worker 文本拼成指令。
- **收件箱消息（P0 的唯一路径）**：`inbox` 路径生成 `PeerMessage(sender = hub, recipient = lead, task_id, kind = inform, body = 渲染后的正文, refs = 通知 refs)`，`message_id = ln-{task_id}-{n}`，再调账本 `append_message`；返回的 `Seq` 不回传给调度器（`LeadDelivery.message_id` 用 `message_id`）。任务已终态时账本按 7.9 的系统通知例外接受，见任务账本 7.9。
- **审计**：每次实际投递写一条 `acp.lead_notice`，`args` 含 `task_id`、`kind`、`route`、`status`、`summary_hash`、`summary_len`、`refs` 条数、`message_id`（P1 推送时为 `session_id`），不含正文；去重命中不写（没有新的投递动作）。

## 6. 身份与权限

### 6.1 允许的调用方

| 调用方 | 可调接口 | 身份来源 | 说明 |
| --- | --- | --- | --- |
| 任务调度器 | `ensure_session`、`prompt`、`cancel`、`close`、`notify_lead` | 进程内调用；`meta.actor` 必须是 `hub`（调度器以 hub 身份调用） | 唯一能提交轮次、关会话与投递 lead 通知的部件 |
| 进程管理（通道来源） | `channel(agent_id)`（只读）、报 EOF | 进程内只读 | 调度器通常代为取通道并转交；客户端不调业务接口，也不关闭原始 fd |
| MCP 工具面（`ask.pending`） | `pending` | 工具面已完成 lead 鉴权；客户端只按 `task_id` 过滤 | 只读，不泄露别的 worker 的问题 |
| MCP 工具面（`ask.answer`） | `resolve` | `meta.actor` 必须是 `lead` | 写，答复来源只接受 `lead` / `user` |
| hub 装配层 | 注册 `on_update`、`on_permission`、`on_round_finished` | 启动时一次 | 运行期不换注册 |

`meta.actor` 是调用方传的字符串，客户端只做防御性校验，不把它当认证；真正的身份绑定在 MCP 传输层与进程内装配。worker 不能直接调这些接口：它只能通过 ACP 帧发 `session/update`、`request_permission` 与 elicitation。

### 6.2 协程与调用纪律

- **单事件循环**：所有协议 I/O、回调、账本调用都在 hub 事件循环线程上执行；客户端不另起协议线程。原始子进程由进程管理用 `Popen` 创建、由它的监督线程 `waitpid`；客户端不创建子进程、不 `await` 进程退出，只在事件循环线程把 `channel.stdout` / `channel.stdin` 用 `loop.connect_read_pipe` / `loop.connect_write_pipe` 包成 `StreamReader` / `StreamWriter`，此后读写与回调都回事件循环。
- **reader 协程**：每连接一个；只做解码、完成 `id → Future`、把 update 放 `progress_queue`、把权限请求放 `permission_queue`。**不得**直接执行 `on_update` / `on_permission` / `on_round_finished`，不得写账本，不得等待权限答复。
- **写锁**：每条连接一把 `write_lock`；只包住 `write()` 与 `await drain()`，不把长等待放在锁内。`prompt` 的提交等待由 `asyncio.wait_for` 限时，超时返回 `unavailable`。
- **`prompt` 协程**：提交成功即返回 `PromptTicket`；`turn_lock` 一直持有到 `on_round_finished` 删除轮次为止，期间第二个 `prompt` 直接返回 `conflict`。
- **进度任务**：每连接一个 `progress_worker` 任务；从 `progress_queue` 取草稿，合并、调 `progress_sink`、调 `on_update`。队列满时丢最旧的文本草稿，不阻塞 reader；工具与状态类不丢。
- **权限任务**：每个升级问题一个 `asyncio.Task`；调 `track_question`、`on_permission`、`notify_lead(awaiting_decision)`，`await asyncio.wait_for(resolve_future, timeout_s)`，答复或超时后写响应。任务数由 `pending_max` 与 `asyncio.Semaphore` 限制，不无限起任务。
- **`notify_lead` 协程**：`async`，P0 只做「查去重 → 渲染 → 写一条收件箱消息」三类短动作；P1 的 hub 托管 lead 才先判忙闲、再决定写一帧或写一条消息。推送时写帧受 `prompt_submit_timeout_s` 限制，收件箱写入受账本 `busy_timeout` 限制。它不等待 lead 轮次结束，也不持 `turn_lock` 超过一次写帧。
- **锁顺序**：`turn_lock` → `write_lock`；反方向不允许。`write_lock` 内不等待 `turn_lock`，避免「提交等写、写等轮次」的环。会话表与问题表是纯内存字典，事件循环单线程访问，不需要额外锁。
- **回调预算**：`on_update`、`on_permission`、`on_round_finished` 都在事件循环线程同步执行，各应在 100 ms 内返回；不得 `await`、不得 `sleep`、不得做长等待。超时或抛异常只记日志，不阻塞 reader。

## 7. 接口规格

约定：`meta` 是 top_design 5.3 的 `RequestMeta`；写接口在成功改变状态后写审计，失败由调用方按自己的层记录。异步接口失败抛 `AcpError`，`Ack` 型接口把错误放进 `Ack.error`。

### 7.1 ensure_session

```python
async def ensure_session(agent: AgentDescriptor, channel: AgentChannel,
                         meta: RequestMeta) -> SessionHandle
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent.agent_id` | `AgentId` | 要建会话的 Agent | 无 |
| `agent.template` | `TemplateName` | 来源模板，写审计 | 无 |
| `agent.role` | `str` | 写进 shim env 的 role，P0 恒为 worker | `"worker"` |
| `agent.capabilities` | `tuple[Capability, ...]` | 能力标签，用于校验与日志 | `()` |
| `channel` | `AgentChannel` | 进程管理构造、调度器从 `pm.channel(agent_id)` 取来转交的当前代通道，见 4.2 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

- 返回：`SessionHandle`，`session_id` 来自对端，`agent_id` 回填，`capabilities` 是 `CapabilityProfile`。
- 错误：`AcpError`，码为 `invalid_argument`（通道的 `agent_id` 与 `agent.agent_id` 不一致、`workdir` 为空、`channel.stdin` / `stdout` 已被进程管理关闭）、`unavailable`（握手或建会话失败、版本不符、`asyncio.wait_for` 超时）、`internal`。
- 幂等：同一 `(agent_id, generation)` 重复调用返回同一句柄，不重复握手；`HANDSHAKING` 时等待首个调用完成；代际变化视为新会话。
- 备注：不 spawn 进程、不创建也不关闭原始管道；在事件循环里用 `loop.connect_read_pipe` 包装 `channel.stdout`、用 `loop.connect_write_pipe` 包装 `channel.stdin`，得到 `StreamReader` / `StreamWriter`。不校验能力覆盖（调度器的事），不写任务状态；`session/new` 的 `mcpServers` 默认是 stdio shim（`alpaca_agent_hub mcp --stdio`），身份只通过 `mcp_env_keys` 的三项环境变量传：socket 路径、实例名与 `role = worker`，一律不写进 argv、日志与审计。外部 lead 由运维在自己的 MCP 配置里挂同一个 shim，不经过本方法。

### 7.2 prompt

```python
async def prompt(session: SessionId, text: str, meta: RequestMeta,
                 task_id: TaskId | None = None,
                 timeout_s: int | None = None) -> PromptTicket
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session` | `SessionId` | 目标会话 | 无 |
| `text` | `str` | 派活正文，≤ 64 KiB；首轮可能带系统提示前缀 | 无 |
| `task_id` | `TaskId \| None` | 绑定任务，决定进度与回调归属 | `None` |
| `timeout_s` | `int \| None` | 建议轮次截止，1..86400；写进 `deadline_at` | `None` |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

- 返回：`PromptTicket`，见 4.15；**提交成功不等于轮次完成**，结果走 `on_round_finished`。
- 错误：抛 `AcpError`，码为 `not_found`（会话不存在/已回收）、`conflict`（已有轮次）、`invalid_argument`（正文或超时越界）、`unavailable`（会话已断、写入超时）、`internal`。
- 幂等：**否**。同一会话前一轮结束后再调就是新轮次；`client_request_id` 不参与去重，重复提交会真的跑两次。
- 备注：抢到 `turn_lock` 后写 `session/prompt`，`asyncio.wait_for` 只包住「写入 + `drain`」，不等待轮次；轮次响应由 reader 按 `request_id` 找到 `TurnRecord` 并触发 7.7。`timeout_s` 为空时取 `turn_timeout_s`，只写进票据的 `deadline_at`，不在这里 `sleep` 等待。

### 7.3 cancel

```python
async def cancel(session: SessionId, reason: str, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session` | `SessionId` | 要中断的会话 | 无 |
| `reason` | `str` | 取消原因，≤ 512 B，进审计 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

- 返回：`Ack(ok = true)` 表示取消通知已写出；若 `cancel_wait_s` 内收到 `cancelled` 响应则已知对端停止，否则只保证通知已发出。
- 错误：`not_found`（会话不存在或已回收）、`invalid_argument`（原因为空或超长）、`unavailable`（写锁/写入失败）、`internal`。
- 幂等：**是**。重复调用返回成功；已空闲时只写一条「无在飞轮次」的日志，不重复发帧。
- 备注：`session/cancel` 是通知，没有响应；`cancel` 用 `await asyncio.wait_for(turn.done, cancel_wait_s)` 等 `cancelled`。权限超时也走这里，但由 `handle_permission` 的超时分支触发，不经调用方。

### 7.4 close

```python
async def close(session: SessionId, reason: str, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session` | `SessionId` | 要关闭的会话 | 无 |
| `reason` | `str` | 关闭原因，≤ 512 B | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

- 返回：`Ack(ok = true)`，表示会话已进入 `CLOSED`、挂起项已清理。
- 错误：`not_found`（从未存在或墓碑已过期）、`internal`；`session/close` 写不出去只记 WARN，本地清理已经完成，仍返回成功。
- 幂等：**是**。`CLOSED` 状态在 `session_tombstone_s`（默认 300 秒）内重复 `close` 返回成功；墓碑过期后返回 `not_found`。
- 备注：顺序固定为「置 closing → 取消在飞轮次等待 / 权限任务 / 超时任务 → 以 `unavailable` 失败挂起 Future → 清 `allow_always` → 发 `session/close`（对端不支持时跳过）→ 等 reader 退出」。**不杀进程**，进程由调度器随后调 `stop`；不写任务状态、不动任务账本的状态行。

### 7.5 on_update

```python
def on_update(session: SessionId, update: ProgressDraft) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session` | `SessionId` | 产生进度的会话 | 无 |
| `update.kind` | `str` | `text` / `tool` / `state` | 无 |
| `update.summary` | `str` | 一行摘要，≤ 2 KiB | 无 |
| `update.at` | `Timestamp` | 发生时间 | 无 |

- 返回：无；回调不向协议层回传结果。
- 错误：没有错误通道；回调抛异常或超时只记日志并继续，不能中断轮次。
- 幂等：不保证；重复投递同一条摘要只会在账本多一行，不影响任务状态。
- 备注：入参是 4.13 的 `ProgressDraft`，尚未绑定 `task_id`、尚未分配全局 `seq`；它不是账本的 `ProgressEvent`（后者带 `seq` 与 `task_id`，见 12.2）。由 `progress_worker` 在事件循环线程调用，**不在 reader 协程里直接调用**；调用前进度已经按当前 `TurnRecord` 绑定 `task_id` 并经 `progress_sink` 写入账本，`on_update` 只负责唤醒 `task.progress` 长轮询与看板。工具类 update 的审计由客户端自己写（见 10），不在回调里写。

### 7.6 on_permission

```python
def on_permission(session: SessionId, ask: PermissionAsk) -> PermissionDecision | None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session` | `SessionId` | 发起请求的会话 | 无 |
| `ask.question_id` | `QuestionId` | 问题编号，`q-{n}` | 无 |
| `ask.task_id` | `TaskId` | 关联任务 | 无 |
| `ask.agent_id` | `AgentId` | 发起请求的 worker | 无 |
| `ask.tool` | `str` | 工具名，≤ 128 B | 无 |
| `ask.command` | `str \| None` | 命令，≤ 2 KiB，非执行类为 `None` | `None` |
| `ask.paths` | `tuple[str, ...]` | 涉及路径，≤ 16 项 | `()` |
| `ask.options` | `tuple[PermissionDecision, ...]` | 对端提供的答案，≤ 8 个 | 无 |
| `ask.expires_at` | `Timestamp` | 超时点 | 无 |

- 返回：`PermissionDecision` 表示 hub 当场裁决（审计记 `lead`）；`None` 表示「已登记，继续等 `resolve` 或超时」。这是对 top_design 6.5 返回类型的扩展，理由见 12.4。
- 错误：没有错误通道；抛异常、返回非法选项或超过 100 ms 都按 `None` 处理并记 WARN。
- 幂等：每个升级问题只调一次；重复调用属于实现缺陷，客户端只处理第一次。
- 备注：这是 hub 注册的回调；客户端内部的入站处理是 `handle_permission`，它做清洗、判档、登记、调 `track_question`，再调本回调。回调在权限任务里同步执行，不占轮次锁，也不能在回调里同步调 `resolve`（会自锁）；要立即答复就返回决定，要异步就返回 `None`。

#### resolve

```python
async def resolve(question_id: QuestionId, decision: PermissionDecision, text: str,
                  source: DecisionSource, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 要回答的问题 | 无 |
| `decision` | `PermissionDecision` | 放行一次、本会话放行或拒绝 | 无 |
| `text` | `str` | 权限时是理由，elicitation 时是答案，≤ 4 KiB | 无 |
| `source` | `DecisionSource` | 只接受 `lead` / `user` | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方（必须是 lead） | 无 |

- 返回：`Ack(ok = true)`，表示答案已回填、对端已收到选中选项。
- 错误：`not_found`（问题不存在或墓碑已过期）、`conflict`（已用不同答案答复）、`timeout`（已被超时回收）、`invalid_argument`（决定不在选项里、文本超限、来源非法）、`denied`（`meta.actor` 不是 `lead`）、`unavailable`（会话已断，答案送不到）。
- 幂等：**是**。同一 `(question_id, decision, text_hash, source)` 重复提交返回首次 `Ack`；不同则 `conflict`。
- 备注：这是 top_design 6.5 未列的新增接口，MCP 工具面的 `ask.answer` `await` 它；`DecisionAnswer.text` 原样传入，客户端只做长度校验与摘要，不解释内容。`resolve` 是 `async`，因为它要唤醒权限任务并等响应写出。

#### pending

```python
def pending(task_id: TaskId | None = None) -> PendingPage
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId \| None` | 只看某任务的问题；空表示全部 | `None` |

- 返回：`PendingPage`，按 `expires_at` 升序；每条含 `PermissionAsk` / `ElicitationAsk`、`remaining_s` 与 `kind`。
- 错误：没有；任务不存在返回空页，不报 `not_found`。
- 幂等：天然幂等，只读。
- 备注：配套 `resolve` 新增，供 `ask.pending` 读取；不搬 worker 的自由文本，只给结构化字段与剩余秒数。

### 7.7 on_round_finished

```python
def on_round_finished(task_id: TaskId, outcome: RoundOutcome) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 轮次所属任务 | 无 |
| `outcome.round_id` | `str` | 轮次号，调度器据此去重 | 无 |
| `outcome.session_id` | `SessionId` | 轮次所在会话 | 无 |
| `outcome.trace_id` | `TraceId` | 本次轮次的追踪号 | 无 |
| `outcome.stop_reason` | `StopReason` | 结束原因，见 4.8 | 无 |
| `outcome.error` | `ErrorEnvelope \| None` | 失败详情 | `None` |
| `outcome.finished_at` | `Timestamp` | 结束时间 | 无 |

- 返回：无；这是客户端调调度器的出站回调，调度器的 `on_round_finished` 签名见调度器 7.3。
- 错误：没有错误通道；回调抛异常只记日志，不能让 reader 协程退出。
- 幂等：客户端保证每个 `round_id` 只调一次；调度器再按 `round_id` 丢弃迟到的旧回调。
- 备注：调用前已 `await progress_worker.flush()`，并释放 `turn_lock`；回调必须在事件循环线程同步执行，不得 `await`、不得 `sleep`。触发点见 8.7。通知轮次（`TurnRecord.notice = True`）不调本回调：调度器不需要 lead 轮次的结果，收尾只释放锁并写 `acp.prompt` 汇总。

### 7.8 notify_lead

```python
async def notify_lead(notice: LeadNotice, meta: RequestMeta) -> LeadDelivery
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `notice.task_id` | `TaskId` | 通知对应哪个任务，同时是去重键的一部分 | 无 |
| `notice.kind` | `str` | `task_done` / `task_failed` / `task_cancelled` / `awaiting_decision` | 无 |
| `notice.state` | `TaskState \| None` | 生成通知时的任务状态 | `None` |
| `notice.summary` | `str` | 通知摘要，≤ 2 KiB；超过按 5.9 截断 | 无 |
| `notice.reason` | `str \| None` | 失败或取消原因 | `None` |
| `notice.refs` | `tuple[str, ...]` | 证据线索，≤ 8 项 | `()` |
| `notice.at` | `Timestamp` | 通知生成时间 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方（调度器，`actor = hub`） | 无 |

- 返回：`LeadDelivery`，见 top_design 5.33。P0 的 `status` 只可能是 `inboxed`（`message_id` 有值、`session_id` 为 `None`）；`delivered` 是 P1 的 hub 托管 lead 路径（`session_id` 有值、`message_id` 为 `None`）。两条路径在 P1 互斥，P0 只有收件箱一条，见 5.9。
- 错误：抛 `AcpError`，码为 `invalid_argument`（`kind` 不在四值内、`task_id` 非正整数）、`unavailable`（P0 写收件箱失败或 hub 正在关闭；P1 为推送与收件箱都失败）、`internal`；**不因 lead 忙返回错误**（P1 才有忙闲分支），忙是正常分支，落收件箱。
- 幂等：**按通知键幂等 24 小时**。`(task_id, kind, sha256(summary))` 相同，重复调用返回首次 `LeadDelivery`，不重复推送、不重复写收件箱（P0 只可能重复写收件箱，去重挡住）；键不同就是另一条通知。hub 重启后去重表清空，此时重复调用可能再投递一次，这是已知限制。
- 备注：这是 top_design 6.5 新增的接口，也是调度器终态通知的唯一出口；客户端不组装 `task_*` 通知正文，只组装 `awaiting_decision`（在 `handle_permission` 里）。P0 只写收件箱；P1 的推送走通知轮次（`task_id = None`、`TurnRecord.notice = True`），轮次内的权限请求按 `notice_autonomy` 处理；正文渲染与 worker 文本处理见 5.9。

## 8. 调用时序

画图与说明的规则：

- 参与者取自第 3 节的函数与资源；参与本次调用的元素一个都不能省。
- 每张图先写「过程 / 调用方 / 输入 / 输出」，再画图，再给编号步骤；步骤编号与图中 `autonumber` 一一对应，`Note` 不占编号。
- 每一步写清：输入来自前面哪一步的产出、对输入做了什么、产出什么；第 1 步先定义调用方与请求。
- 图只画成功路径；参数非法、状态不允许、断连等分支写在 5.7、7 与 9，不塞进每张图。8.6 的 `alt` 是四档分类本身，不是错误分支。

### 8.1 ensure_session

过程：为一个刚拉起的 Agent 建会话；调用方：任务调度器；输入：`AgentDescriptor`、`AgentChannel`、`RequestMeta`（`AgentChannel` 由调度器从进程管理 `channel(agent_id)` 取得）；输出：`SessionHandle`。

```mermaid
sequenceDiagram
    autonumber
    participant SCH as 任务调度器
    participant ES as ensure_session
    participant PM as 进程管理
    participant HS as handshake
    participant SC as capability_profile
    participant SN as new_session
    participant WR as write_lock
    participant W as worker
    participant RD as reader 协程
    participant PF as pending_futures
    participant SESS as sessions 表
    participant AUD as 审计日志

    SCH->>PM: channel(agent.agent_id)
    PM-->>SCH: AgentChannel 或 None
    SCH->>ES: await ensure_session(agent, channel, meta)
    ES->>ES: loop.connect_read_pipe / connect_write_pipe 包装 channel.stdout / stdin
    ES->>RD: create_task(reader(StreamReader))
    RD-->>ES: reader_task
    ES->>HS: await handshake(...)
    HS->>WR: initialize 帧（id=1）
    WR->>W: JSON-RPC 行（drain）
    W-->>RD: initialize 响应行
    RD->>PF: 完成 request_id=1
    PF-->>HS: initialize result
    HS->>SC: 归一化 agentCapabilities
    SC-->>HS: CapabilityProfile + degraded
    HS-->>ES: 能力画像
    ES->>SN: await new_session(...)
    SN->>WR: session/new 帧（id=2）
    WR->>W: JSON-RPC 行（drain）
    W-->>RD: session/new 响应行
    RD->>PF: 完成 request_id=2
    PF-->>SN: sessionId
    SN-->>ES: session_id
    ES->>SESS: 写 SessionRecord(ready) + reader_task
    SESS-->>ES: 已登记
    ES-->>SCH: SessionHandle
    ES->>AUD: emit(acp.initialize, acp.session_new)
```

1. 调度器在目标进程已 `ready` 后（模板路径刚 `spawn` 返回，在册路径已完成 `occupy`），用 `agent.agent_id` 调进程管理 `channel(agent_id)`；输入是在册名，输出期望是这一代的原始通道。
2. 进程管理返回 `AgentChannel`（`stdin` / `stdout` 原始二进制管道、`generation`、`workdir`、`started_at`）或 `None`；`None` 表示记录不存在或未 `ready`，`ensure_session` 不进入，调度器按自己的失败补偿处理（通常映射为 `unavailable`）。
3. 调度器把 `AgentDescriptor`、上一步的 `AgentChannel` 与本次派发的 `RequestMeta` 交给 `ensure_session`；`channel.agent_id` 必须与 `agent.agent_id` 一致，否则 `invalid_argument`。
4. `ensure_session` 在事件循环里用 `loop.connect_read_pipe` 包装 `channel.stdout`、用 `loop.connect_write_pipe` 包装 `channel.stdin`，得到 `StreamReader` / `StreamWriter`；`StreamReader` 的 `limit` 取 `line_max_bytes`。原始 fd 仍归进程管理，这里只建传输对象。
5. `ensure_session` 用第 4 步的 `StreamReader` 启动 reader 协程，输入是包装后的读端，输出一个 `reader_task`。
6. reader 协程返回已启动的任务句柄；此后所有响应都由它按 `id` 分发给 `pending_futures`。
7. `ensure_session` 调 `handshake`，发 `protocol_version=1` 与 `clientCapabilities`（不读文件、不开终端）。
8. `handshake` 把 `initialize` 帧交给 `write_lock`，`id=1`。
9. `write_lock` 持有锁，把帧序列化成一行 JSON-RPC，写包装 `channel.stdin` 得到的 `StreamWriter` 并 `await drain()`。
10. worker 处理握手，把 `initialize` 响应写回标准输出。
11. `reader 协程` 读到响应行，按 `id=1` 找到 `pending_futures` 表项并填入结果。
12. `pending_futures` 唤醒等待的 `handshake`，交出 `initialize result`。
13. `handshake` 把对端 `agentCapabilities` 交给 `capability_profile`，要求归一化并算出降级项。
14. `capability_profile` 返回 `CapabilityProfile`：会话恢复、图片、MCP 传输、权限、elicitation、系统提示逐项判定，不支持的写进 `degraded` 并记日志。
15. `handshake` 把能力画像交回 `ensure_session`。
16. `ensure_session` 调 `new_session`，输入是 `cwd`、stdio 形态的 `mcpServers` 与可选 `_meta.system_prompt`。
17. `new_session` 把 `session/new` 帧交给 `write_lock`，`id=2`。
18. `write_lock` 写帧并 `drain()`，等待子进程接收。
19. worker 建会话，把 `sessionId` 写回标准输出。
20. `reader 协程` 读到响应行，按 `id=2` 完成对应 Future。
21. `pending_futures` 把 `sessionId` 交回 `new_session`。
22. `new_session` 把 `session_id` 交回 `ensure_session`。
23. `ensure_session` 向 `sessions 表` 写 `SessionRecord`：状态 `ready`、代际、能力缓存、`cwd`、`reader_task`、`write_lock`，`allow_always` 为空。
24. `sessions 表` 确认登记，返回已写入的记录。
25. `ensure_session` 把 `SessionHandle` 返回给调度器，后续 `prompt` 用它。
26. `ensure_session` 向审计日志投递 `acp.initialize` 与 `acp.session_new` 两条记录（`args` 含版本、`degraded`、`mcpServers` 名称，不含环境变量值）。

### 8.2 prompt（提交轮次）

过程：一次轮次提交；调用方：任务调度器；输入：`SessionId`、正文、`task_id`、`timeout_s`、`RequestMeta`；输出：`PromptTicket`。

```mermaid
sequenceDiagram
    autonumber
    participant SCH as 任务调度器
    participant PR as prompt
    participant SESS as sessions 表
    participant TURNS as turn_registry
    participant TL as turn_lock
    participant WR as write_lock
    participant W as worker
    participant AUD as 审计日志

    SCH->>PR: await prompt(session, text, meta, task_id, timeout_s)
    PR->>SESS: 读 SessionRecord
    SESS-->>PR: state=ready
    PR->>TL: acquire()
    TL-->>PR: acquired / conflict
    PR->>TURNS: 建 TurnRecord(round_id, done, deadline_at)
    TURNS-->>PR: TurnRecord
    PR->>WR: session/prompt 帧（id=3）
    WR->>W: JSON-RPC 行（drain）
    PR->>AUD: emit(acp.prompt.submit)
    PR-->>SCH: PromptTicket(round_id, task_id, session_id, started_at, deadline_at)
```

1. 任务调度器把 `session`、派活正文、`task_id`、`timeout_s` 与 `RequestMeta` 交给 `prompt`；这是本轮唯一的提交入口。
2. `prompt` 按 `session` 读 `sessions 表`，确认会话存在且代际未变。
3. `sessions 表` 返回 `SessionRecord`，状态为 `ready`，能力与 `cwd` 一并带回。
4. `prompt` 以非阻塞方式调 `turn_lock.acquire()`；如果 `locked()` 为真，直接返回 `AcpError(conflict)`。
5. `turn_lock` 返回 `acquired`；锁一直持有到 8.7 的轮次收尾，不在这里释放。
6. `prompt` 在 `turn_registry` 建 `TurnRecord`：`round_id = r-{task_id}-{n}`、`task_id`、`session_id`、`trace_id`、`request_id=3`、`started_at`、`deadline_at`、`done` Future。
7. `turn_registry` 返回新建的 `TurnRecord`；此后 reader 用 `request_id` 找回它。
8. `prompt` 把 `session/prompt` 帧交给 `write_lock`，正文已按 64 KiB 校验并带首轮系统提示前缀。
9. `write_lock` 写帧并 `drain()`；`asyncio.wait_for` 只包住这一步，超时返回 `unavailable`。
10. `prompt` 向审计日志投递 `acp.prompt.submit`，参数含 `round_id`、`task_id`、`text_hash`、`text_len`，不含正文。
11. `prompt` 把 `PromptTicket(round_id, task_id, session_id, started_at, deadline_at)` 返回给调度器；此时轮次可能刚开始，结果走 8.7。

### 8.3 cancel

过程：中断一个在飞轮次并等响应；调用方：任务调度器；输入：`SessionId`、原因、`RequestMeta`；输出：`Ack`。

```mermaid
sequenceDiagram
    autonumber
    participant SCH as 任务调度器
    participant CA as cancel
    participant SESS as sessions 表
    participant TURNS as turn_registry
    participant TL as turn_lock
    participant WR as write_lock
    participant W as worker
    participant RD as reader 协程
    participant AUD as 审计日志

    SCH->>CA: await cancel(session, reason, meta)
    CA->>SESS: 读 SessionRecord
    SESS-->>CA: state=busy
    CA->>TURNS: 取在飞 TurnRecord
    TURNS-->>CA: TurnRecord(done)
    CA->>TL: mark_cancel_requested()
    TL-->>CA: 在飞轮次
    CA->>WR: session/cancel 通知
    WR->>W: JSON-RPC 行（drain）
    CA->>AUD: emit(acp.cancel)
    W-->>RD: session/prompt 响应（cancelled）
    RD->>TURNS: 完成 turn.done(RoundOutcome)
    TURNS-->>CA: RoundOutcome(cancelled)
    CA-->>SCH: Ack（已取消）
```

1. 任务调度器把 `session`、取消原因与 `RequestMeta` 交给 `cancel`。
2. `cancel` 按 `session` 读 `sessions 表`，确认会话仍在。
3. `sessions 表` 返回 `SessionRecord`，状态为 `busy`。
4. `cancel` 从 `turn_registry` 取该会话在飞的 `TurnRecord`，输入会话号，输出带 `done` Future 的记录。
5. `turn_registry` 返回 `TurnRecord(done)`；没有在飞轮次时 `cancel` 按幂等成功处理。
6. `cancel` 调 `turn_lock.mark_cancel_requested()`，把「已请求取消」记在轮次上。
7. `turn_lock` 返回在飞轮次的标识。
8. `cancel` 把 `session/cancel` 通知交给 `write_lock`（通知没有 `id`）。
9. `write_lock` 写通知并 `drain()`，写入 worker 的标准输入。
10. `cancel` 向审计日志投递 `acp.cancel`：`args` 含 `session_id`、`task_id`、`reason`，不含正文。
11. worker 收尾后把 `session/prompt` 响应写回，`stopReason = cancelled`。
12. `reader 协程` 读到响应，完成 `TurnRecord.done`，交出 `RoundOutcome(cancelled)`；随后由 8.7 触发 `on_round_finished`。
13. `turn_registry` 把 `RoundOutcome` 交给正在 `await turn.done` 的 `cancel`。
14. `cancel` 把 `Ack` 返回给调度器；`cancel_wait_s` 内没等到响应也返回成功，只记日志，任务侧不依赖它。

### 8.4 close

过程：关闭一个会话并回收资源；调用方：任务调度器；输入：`SessionId`、原因、`RequestMeta`；输出：`Ack`。

```mermaid
sequenceDiagram
    autonumber
    participant SCH as 任务调度器
    participant CL as close
    participant SESS as sessions 表
    participant TURNS as turn_registry
    participant CA as cancel
    participant PF as pending_futures
    participant PQ as pending_questions
    participant WR as write_lock
    participant W as worker
    participant RD as reader 协程
    participant AUD as 审计日志

    SCH->>CL: await close(session, reason, meta)
    CL->>SESS: 置 closing
    SESS-->>CL: SessionRecord
    CL->>TURNS: 取在飞轮次
    TURNS-->>CL: 轮次列表
    CL->>CA: cancel(session, "close", meta)
    CA-->>CL: Ack
    CL->>PF: 失败所有 pending_futures(unavailable)
    PF-->>CL: 已清空
    CL->>PQ: 清理待决策并取消权限任务
    PQ-->>CL: 已清理
    CL->>WR: session/close 帧
    WR->>W: JSON-RPC 行（drain）
    W-->>RD: close 响应或 EOF
    RD-->>CL: reader 退出
    CL->>SESS: 删除或写墓碑
    CL-->>SCH: Ack
    CL->>AUD: emit(acp.close)
```

1. 任务调度器把 `session`、关闭原因与 `RequestMeta` 交给 `close`。
2. `close` 把会话状态置 `closing`，阻止新的 `prompt`。
3. `sessions 表` 返回被置位的记录，含 `agent_id`、代际、`reader_task` 与在飞轮次信息。
4. `close` 从 `turn_registry` 取该会话所有在飞 `TurnRecord`，准备取消。
5. `turn_registry` 返回轮次列表；没有在飞轮次时返回空列表。
6. `close` 调 `cancel`，要求中断仍在跑的轮次；`cancel` 发 `session/cancel` 并等 `cancelled`。
7. `cancel` 返回 `Ack`；`close` 不因取消失败而中止，继续本地清理。
8. `close` 调 `pending_futures`，把该会话所有未完成的握手/提交请求以 `unavailable` 失败，避免等待方永久挂住。
9. `pending_futures` 返回已清空的表项数。
10. `close` 调 `pending_questions`，把该会话的待决策全部按拒绝清理，并取消对应的权限任务与超时任务。
11. `pending_questions` 返回清理条数；等待中的权限任务被唤醒并收到「会话已关」。
12. `close` 把 `session/close` 帧交给 `write_lock`；对端不支持时跳过并记 INFO。
13. `write_lock` 写帧并 `drain()`，写入 worker 的标准输入。
14. worker 回 `session/close` 响应，或直接关闭标准输出让 reader 读到 EOF。
15. `reader 协程` 退出，把「已关闭」交回 `close`；`close_wait_s` 到点仍未退也按已关闭处理。
16. `close` 把会话状态置 `closed` 并写 `session_tombstone_s` 墓碑，供重复 `close` 幂等。
17. `close` 把 `Ack` 返回给调度器。
18. `close` 向审计日志投递 `acp.close`：`args` 含会话号、原因、挂起请求数、清理问题数；进程回收不在这里。

### 8.5 on_update

过程：把一条 `session/update` 归一化、落账并唤醒读取方；调用方：reader 协程；输入：原始 update；输出：`ProgressDraft` 与一条进度行。

```mermaid
sequenceDiagram
    autonumber
    participant W as worker
    participant RD as reader 协程
    participant PBQ as progress_queue
    participant NU as normalize_update
    participant PB as progress_worker
    participant OUS as progress_sink
    participant LED as 任务账本
    participant OU as on_update
    participant MCP as MCP 工具面

    W-->>RD: session/update 通知
    RD->>PBQ: put_nowait(raw update)
    PB->>PBQ: get()
    PBQ-->>PB: raw update
    PB->>NU: normalize_update(raw update)
    NU-->>PB: ProgressDraft(kind, summary, at)
    PB->>PB: 合并同窗口的文本增量
    PB->>OUS: append_progress(task_id, kind, summary, at)
    OUS->>LED: 写入进度
    LED-->>OUS: Ack（已受理，可能未落盘）
    PB->>OU: ProgressDraft(kind, summary, at)
    OU->>MCP: 唤醒 task.progress 等待
```

1. worker 把一条 `session/update` 通知写到标准输出。
2. `reader 协程` 读到原始行，把解析后的 update `put_nowait` 进 `progress_queue`；它不归一化、不写账本。
3. `progress_worker` 从 `progress_queue` 取一批，输入是队列里的原始 update。
4. `progress_queue` 返回本批 raw update；队列满时 reader 侧丢最旧的文本草稿并计数。
5. `progress_worker` 调 `normalize_update`，要求判定变体并归一化。
6. `normalize_update` 返回 `ProgressDraft`（`kind`、`summary`、`at`），此时还没有 `task_id` 与 `seq`；未知变体返回忽略标记。
7. `progress_worker` 合并同窗口的文本增量：250 ms 窗口内拼接、按 2 KiB 截断；同一 `toolCallId` 的连续状态只保留最后一条。
8. `progress_worker` 按当前 `TurnRecord.task_id` 绑定任务号，再把一批草稿交给 `progress_sink`；`progress_sink` 是装配层注入的窄接口，背后是账本。
9. `progress_sink` 调任务账本 `append_progress`，写入 `task_id`、`kind`、`summary`、`at`。
10. 账本返回 `Ack`，表示「已受理进缓冲」，不表示已经落盘；批量刷写口径见 task_ledger 8.6。
11. `progress_worker` 把 4.13 的 `ProgressDraft` 交给 `on_update`，只含 `kind`、`summary`、`at`；此时尚未绑定 `task_id`、尚未分配全局 `seq`。
12. `on_update` 唤醒 MCP 工具面的 `task.progress` 长轮询与看板；回调不写账本、不改任务状态。

### 8.6 on_permission

过程：一次权限请求的判档、升级、答复与超时；调用方：worker 经 reader 协程；输入：工具、命令、路径、选项；输出：选中的 `optionId` 或拒绝。

```mermaid
sequenceDiagram
    autonumber
    participant RD as reader 协程
    participant PQQ as permission_queue
    participant HP as handle_permission
    participant CLS as classify
    participant CFG as PermissionConfig
    participant AUTH as 会话白名单
    participant QS as question_id 生成器
    participant SMP as 调度器回调
    participant PQ as pending_questions
    participant OP as on_permission（hub 回调）
    participant NL as notify_lead
    participant PT as 权限超时任务
    participant CA as cancel
    participant WR as write_lock
    participant AUD as 审计日志
    participant RS as resolve
    participant MCP as MCP 工具面

    RD->>PQQ: put_nowait(request_permission)
    HP->>PQQ: get()
    PQQ-->>HP: raw permission
    HP->>CLS: classify(tool, command, paths)
    CLS->>CFG: 读放行、硬拒、自治、超时
    CFG-->>CLS: allow / deny / autonomy / timeout_s
    CLS->>AUTH: 查会话白名单
    AUTH-->>CLS: 未命中
    alt 命中放行清单
        CLS-->>HP: ALLOW(rule)
        HP->>WR: allow_once 响应
        HP->>AUD: emit(acp.permission_decision, rule)
    else 命中硬性拒绝清单
        CLS-->>HP: DENY(rule)
        HP->>WR: reject_once 响应
        HP->>AUD: emit(acp.permission_decision, rule)
    else 需要升级
        CLS-->>HP: ESCALATE(lead/user)
        HP->>QS: next_question_id()
        QS-->>HP: q-{n}
        HP->>SMP: track_question(ask, task_id, agent_id, session_id, trace_id)
        HP->>PQ: 登记 AskRecord(expires_at)
        PQ-->>HP: 已登记
        HP->>OP: on_permission(PermissionAsk)
        OP-->>HP: None（等待答复）
        HP->>NL: notify_lead(LeadNotice(kind=awaiting_decision), meta)
        NL-->>HP: LeadDelivery(delivered / inboxed)
        Note over HP,NL: on_permission 的实现在 hub：只做当场裁决；投递由第 23 步的 notify_lead 完成
        HP->>PT: 启动超时任务(timeout_s)
        alt 超时无人应答
            PT-->>HP: 到点
            HP->>CA: 超时：reject + cancel
            CA->>WR: session/cancel 通知
            HP->>SMP: on_permission_timeout(question_id)
            HP->>AUD: emit(acp.permission_decision, timeout)
        else lead 或用户答复
            MCP->>RS: await resolve(q-{n}, decision, text, source, meta)
            RS->>PQ: 取并删除 AskRecord
            PQ-->>RS: AskRecord
            RS-->>HP: decision + source
            HP->>WR: 选中 option 的响应
            HP->>AUD: emit(acp.permission_decision, source)
            RS-->>MCP: Ack
        end
    end
```

1. `reader 协程` 收到 `session/request_permission`，把解析后的请求 `put_nowait` 进 `permission_queue`；它不判档、不等待答复。
2. `handle_permission` 从 `permission_queue` 取请求；它由权限任务执行，不在 reader 协程里。
3. `permission_queue` 返回本批 raw permission。
4. `handle_permission` 调 `classify`，要求按工具、命令与路径判档。
5. `classify` 从 `PermissionConfig` 读取放行清单、硬性拒绝清单、`escalation`、`lead_autonomy` 与超时值。
6. `PermissionConfig` 返回配置：放行项、拒绝项、自治类别与 `timeout_s`。
7. `classify` 查 `会话白名单`，看这个工具与路径是否已被 `allow_always` 记住。
8. `会话白名单` 返回未命中；命中时直接按放行处理，不再往下判。
9. `classify` 判定命中放行清单，返回 `ALLOW(rule)`。
10. `handle_permission` 把 `allow_once` 响应交给 `write_lock`，由后者写给 worker。
11. `handle_permission` 向审计日志投递 `acp.permission_decision`：`decision_source=rule`、决定为 `allow_once`、剩余秒数。
12. 另一个请求命中硬性拒绝清单，`classify` 返回 `DENY(rule)`。
13. `handle_permission` 把 `reject_once` 响应交给 `write_lock`。
14. `handle_permission` 写 `acp.permission_decision`：`decision_source=rule`、决定为 `reject`、拒绝原因前缀。
15. 第三个请求判不出，`classify` 返回 `ESCALATE`，走向按 `lead_first` / `user_direct` 落 `lead` 或 `user`。
16. `handle_permission` 调 `question_id 生成器`，取一个进程内唯一编号。
17. 生成器返回 `q-{n}`；编号单调递增、不复用。
18. `handle_permission` 调调度器 `track_question(ask, task_id, agent_id, session_id, trace_id)`，先登记问题镜像。
19. `handle_permission` 在 `pending_questions` 登记 `AskRecord`：问题本体、档位、选项映射、`trace_id`（取当前轮次）、`expires_at = now + timeout_s`。
20. `pending_questions` 确认登记；此后 `ask.pending` 能看到这条。
21. `handle_permission` 调 hub 注册的回调 `on_permission(PermissionAsk)`，把结构化问题交给 hub，由它决定是否当场裁决。
22. hub 回调返回 `None`，表示「已登记、继续等」；若返回决定，则不调 `notify_lead`、不启动超时任务，删除刚登记的 `AskRecord` 后直接做第 35–36 步（写响应与审计），第 37 步只属于 `resolve` 分支。
23. `handle_permission` 调 `notify_lead(LeadNotice(task_id, kind=awaiting_decision, state=running, summary, refs), meta)`，把待决策摘要交给投递器；正文与 `question_id` 由客户端组装。
24. `notify_lead` 查去重后投递，返回 `LeadDelivery`；P0 只可能 `inboxed`（已写 lead 收件箱），P1 才会 `delivered`（已开通知轮次推送）（见 5.9 与 8.8）。
25. `handle_permission` 启动权限超时任务，安排 `timeout_s`（默认 180 秒，从本次升级起算）。
26. 无人应答，超时任务到点，把超时事件交回 `handle_permission`。
27. `handle_permission` 按超时处理：决定改为 `reject_once`，删除 `AskRecord`，并调 `cancel` 要求中断当前轮次。
28. `cancel` 把 `session/cancel` 通知交给 `write_lock`，由后者写给 worker。
29. `handle_permission` 调调度器 `on_permission_timeout(question_id)`，由调度器把任务置 `blocked` 并经 `notify_lead` 再发一条 `awaiting_decision`（`state=blocked`）说明超时。
30. `handle_permission` 写 `acp.permission_decision`：`decision_source=timeout`、`remaining_s=0`、决定为 `reject`；这条与第 11、14 条不会同时出现。
31. lead 或用户给出答复，MCP 工具面 `await resolve`，带问题号、决定、文本、来源与 `RequestMeta`。
32. `resolve` 从 `pending_questions` 取记录并删除；已超时或已删除时返回 `timeout` / `not_found`。
33. `pending_questions` 返回 `AskRecord`，含对端 `optionId` 映射与原始档位。
34. `resolve` 唤醒等待中的 `handle_permission`，交回 `decision` 与 `source`（`lead` 或 `user`）。
35. `handle_permission` 按映射把选中的 `optionId` 响应交给 `write_lock`，由后者写给 worker。
36. `handle_permission` 写 `acp.permission_decision`：`decision_source=source`、决定、理由摘要、答复时的剩余秒数。
37. `resolve` 等响应写出后把 `Ack` 返回给 MCP 工具面，`ask.answer` 的调用方收到「已回填」。

### 8.7 on_round_finished

过程：轮次响应到达后的收尾与回调；调用方：reader 协程；输入：`request_id` 与 `stopReason`；输出：`RoundOutcome` 与一次 `on_round_finished`。

```mermaid
sequenceDiagram
    autonumber
    participant RD as reader 协程
    participant SR as stop_reason_map
    participant TURNS as turn_registry
    participant PB as progress_worker
    participant TL as turn_lock
    participant RF as on_round_finished
    participant AUD as 审计日志

    RD->>SR: map_stop_reason(stopReason)
    SR-->>RD: stop_reason + error
    RD->>TURNS: 完成 turn.done(RoundOutcome)
    TURNS-->>RD: done
    RD->>PB: flush()（等待进度落账）
    PB-->>RD: 已刷新
    RD->>TURNS: 取并删除 TurnRecord
    TURNS-->>RD: TurnRecord(round_id, task_id, trace_id)
    RD->>TL: release()
    TL-->>RD: released
    RD->>RF: on_round_finished(task_id, RoundOutcome)
    RF-->>RD: None
    RD->>AUD: emit(acp.prompt)
```

1. `reader 协程` 收到 `session/prompt` 的响应，把对端 `stopReason` 交给 `stop_reason_map`，要求映射成 4.8 的五值。
2. `stop_reason_map` 返回 `stop_reason` 与可选的 `error`；`max_turn_requests` 归一成 `max_turns`，`refusal` 归一成 `error` + `denied`。
3. `reader 协程` 用 `request_id` 找到 `TurnRecord`，先完成 `turn.done(RoundOutcome)`；`cancel` 正 `await` 这个 Future。
4. `turn_registry` 返回 `done`，`cancel` 被唤醒；此时轮次结果已确定，但回调与审计还没做。
5. `reader 协程` 要求 `progress_worker` 刷进度；输入是 `request_id` 与该轮次剩余的进度队列。
6. `progress_worker` 把队列里剩余草稿全部落账，返回「已刷新」；此时账本已受理该轮最后一批进度。
7. `reader 协程` 从 `turn_registry` 取并删除 `TurnRecord`，输入请求号，输出轮次上下文。
8. `turn_registry` 返回 `TurnRecord`，含 `round_id`、`task_id`、`session_id`、`trace_id`。
9. `reader 协程` 释放该会话的 `turn_lock`，让下一个 `prompt` 可以提交。
10. `turn_lock` 返回 `released`；会话从 `BUSY` 回到 `READY`。
11. `reader 协程` 调 `on_round_finished(task_id, RoundOutcome)`，带上 `round_id`、`session_id`、`trace_id`、`stop_reason`、`error`、`finished_at`。
12. `on_round_finished` 同步处理并返回 `None`；调度器按 `round_id` 去重，按 `stop_reason` 决定「等结果 / 催办 / 判失败」。
13. `reader 协程` 向审计日志投递 `acp.prompt`：`args` 含 `round_id`、`task_id`、`text_hash`、`text_len`、`stop_reason`、进度条数与工具调用数，没有正文。通知轮次走同一段收尾，但第 11 步跳过 `on_round_finished`，审计仍写一条 `acp.prompt`。

### 8.8 notify_lead

过程：一次 lead 通知投递；调用方：任务调度器（终态通知）或 `handle_permission`（待决策）；输入：`LeadNotice` 与 `RequestMeta`；输出：`LeadDelivery`；P0 只有收件箱一条路（`inboxed`），推送（`delivered`）是 P1。

```mermaid
sequenceDiagram
    autonumber
    participant SCH as 任务调度器 / handle_permission
    participant NL as notify_lead
    participant DED as notice_dedup
    participant RT as route_notice
    participant SESS as sessions 表
    participant RND as render_notice
    participant WR as write_lock
    participant L as lead 会话
    participant INB as inbox_sink
    participant K as 任务账本
    participant AUD as 审计日志

    SCH->>NL: await notify_lead(notice, meta)
    NL->>DED: lookup(task_id, kind, summary_hash)
    alt 命中（24 小时内同一通知）
        DED-->>NL: 首次 LeadDelivery
        NL-->>SCH: LeadDelivery（原样返回）
    else 未命中
        NL->>RT: route_notice(notice)
        RT->>SESS: 读 lead 会话
        SESS-->>RT: SessionRecord(state, turn_lock)
        alt lead 会话空闲
            RT-->>NL: PUSH
            NL->>RND: render_notice(notice)
            RND-->>NL: 正文（≤ 2 KiB）
            NL->>WR: session/prompt 帧（notice 轮次，task_id=None）
            WR->>L: JSON-RPC 行（drain）
            NL->>DED: 记入 LeadDelivery(delivered)
            DED-->>NL: 已登记
            NL->>AUD: emit(acp.lead_notice, delivered)
            NL-->>SCH: LeadDelivery(delivered, session_id, at)
        else 忙、无会话或推送失败
            RT-->>NL: INBOX
            NL->>RND: render_notice(notice)
            RND-->>NL: 正文（≤ 2 KiB）
            NL->>INB: append_message(PeerMessage(hub→lead))
            INB->>K: 写 lead 收件箱
            K-->>INB: Seq
            INB-->>NL: message_id
            NL->>DED: 记入 LeadDelivery(inboxed)
            DED-->>NL: 已登记
            NL->>AUD: emit(acp.lead_notice, inboxed)
            NL-->>SCH: LeadDelivery(inboxed, message_id, at)
        end
    end
```

1. 调用方（调度器在释放/超时/取消路径，或 `handle_permission` 在升级后）把 `LeadNotice` 与 `RequestMeta` 交给 `notify_lead`；这是 lead 通知的唯一投递入口。P0 的 lead 是外部 Agent，hub 不建 lead 会话，所以 push 分支（第 5–16 步）只属于 P1；P0 从第 17 步的收件箱分支继续。
2. `notify_lead` 用 `(task_id, kind, sha256(summary))` 查通知去重表，输入是通知键，输出首次 `LeadDelivery` 或未命中。
3. 命中分支：去重表返回首次投递的 `LeadDelivery`。
4. `notify_lead` 把首次 `LeadDelivery` 原样返回给调用方；不判忙闲、不渲染、不再投递。
5. 未命中分支（P1）：`notify_lead` 调 `route_notice(notice)`，要求按 lead 会话状态决定路径；P0 不调它，直接到第 17 步。
6. `route_notice` 读 `sessions` 表里 `agent_id = lead` 的记录，输入是 lead 的身份，输出会话记录或空。
7. `sessions` 表返回 `SessionRecord(state, turn_lock)`；没有记录、`CLOSED` / `DEAD` 或代际不符时按「没有会话」处理。P0 根本没有 lead 会话记录，因此恒按「没有会话」处理。
8. 空闲分支（P1）：`route_notice` 返回 `PUSH`（状态 `READY` 且 `turn_lock` 未锁）；P0 不会走到这里。
9. `notify_lead` 调 `render_notice(notice)`，输入通知字段，要求渲染成正文并截断到 2 KiB。
10. `render_notice` 返回正文；worker 原文按 5.9 清洗并标注来源，任务号、kind、状态与 `refs` 必须保留。
11. `notify_lead` 把 `session/prompt` 帧交给 `write_lock`，`task_id = None`、`TurnRecord.notice = True`，正文是第 10 步的结果。
12. `write_lock` 写帧并 `drain()`，把通知送进 lead 的标准输入；帧写出即算推送成功，不等轮次结束。
13. `notify_lead` 把 `LeadDelivery(status=delivered, session_id, at)` 记进去重表，供 24 小时内的重复调用复用。
14. 去重表确认登记。
15. `notify_lead` 向审计日志投递 `acp.lead_notice`：`route=push`、`status=delivered`、`summary_hash`、`summary_len`、`refs` 条数，不含正文。
16. `notify_lead` 把 `LeadDelivery(delivered)` 返回给调用方。
17. 收件箱分支：P0 恒走这里，`notify_lead` 不判忙闲；P1 由 `route_notice` 返回 `INBOX`（`BUSY`、`NEW`、`HANDSHAKING`、`CLOSING`、`CLOSED`、`DEAD`、无记录，或第 11 步写帧返回 `conflict` / `unavailable`）。
18. `notify_lead` 调 `render_notice(notice)`，输入与第 9 步相同。
19. `render_notice` 返回正文，规则与第 10 步相同。
20. `notify_lead` 把 `PeerMessage(sender=hub, recipient=lead, task_id, kind=inform, body, refs)` 交给 `inbox_sink`，`message_id = ln-{task_id}-{n}`。
21. `inbox_sink` 调账本 `append_message`，输入消息本体与 `RequestMeta`，写入 lead 收件箱。
22. 账本返回新消息的 `Seq`；任务已终态时按系统通知例外接受（任务账本 7.9）。
23. `inbox_sink` 把 `message_id` 交回 `notify_lead`。
24. `notify_lead` 把 `LeadDelivery(status=inboxed, message_id, at)` 记进去重表。
25. 去重表确认登记。
26. `notify_lead` 向审计日志投递 `acp.lead_notice`：`route=inbox`、`status=inboxed`、`message_id`、`summary_hash`、`summary_len`、`refs` 条数。
27. `notify_lead` 把 `LeadDelivery(inboxed)` 返回给调用方；P0 只走这一条，P1 的两条分支互斥，同一条通知不会既推送又进收件箱。

## 9. 处理流程

### 9.1 收帧与分发

```mermaid
flowchart TD
    A["reader 协程读到一行"] --> B{"行 ≤ 1 MiB？"}
    B -- 否 --> E1["丢弃到换行，计数，WARN"]
    B -- 是 --> C{"JSON 解析与 jsonrpc 字段合法？"}
    C -- 否 --> E1
    C -- 是 --> D{"有 id？"}
    D -- 是 --> E{"是响应？"}
    E -- 是 --> F{"pending_futures 命中？"}
    F -- 是 --> G["完成 Future，唤醒等待方"]
    F -- 否 --> H{"turn_registry 命中 request_id？"}
    H -- 是 --> I["完成 turn.done，走 8.7 轮次收尾"]
    H -- 否 --> E2["丢弃，记未知 id"]
    E -- 否 --> J{"方法存在？"}
    J -- 否 --> K["回 -32601（请求）或忽略（通知）"]
    J -- 是 --> L{"request_permission / elicitation？"}
    L -- 是 --> M["投给 permission_queue"]
    L -- 否 --> N["投给对应处理器"]
    D -- 否 --> O{"是 session/update？"}
    O -- 是 --> P["投给 progress_queue"]
    O -- 否 --> Q["忽略并计数"]
    G --> R["继续读下一行"]
    I --> R
    E1 --> R
    E2 --> R
    K --> R
    M --> R
    N --> R
    P --> R
    Q --> R
```

失败出口有三类：坏帧与超限行只丢弃并计数；未知 `id` 只记日志；未知方法回 JSON-RPC 错误但不关连接。真正的致命错误只有 IO 失败与 EOF，走 9.3。

### 9.2 权限问题生命周期

```mermaid
flowchart TD
    A["permission_queue 取到 request_permission / elicitation"] --> B["清洗 worker 文本并截断"]
    B --> C{"命中放行清单？"}
    C -- 是 --> D["allow_once，审计 rule"]
    C -- 否 --> E{"命中硬性拒绝？"}
    E -- 是 --> F["reject_once，审计 rule"]
    E -- 否 --> R{"task_id 为空（通知轮次）？"}
    R -- 是 --> S{"类别在 notice_autonomy 且 escalation = lead_first？"}
    S -- 是 --> T["allow_once，审计 rule（policy=notice_autonomy）"]
    S -- 否 --> U["reject_once，审计 rule（notice_turn_denied）"]
    R -- 否 --> G{"escalation 与类别允许 lead 自治？"}
    G -- 是 --> H["track_question + 登记待决策，route=lead"]
    G -- 否 --> I["track_question + 登记待决策，route=user"]
    H --> J["on_permission 回调"]
    I --> J
    J --> K{"回调当场给决定？"}
    K -- 是 --> L["回填响应，审计 lead"]
    K -- 否 --> M{"resolve 或超时？"}
    M -- resolve --> N["按 source 响应，审计 lead/user"]
    M -- 超时 --> O["reject_once + session/cancel + on_permission_timeout，审计 timeout"]
    L --> P["删除 AskRecord"]
    N --> P
    O --> P
    D --> Q["写响应帧"]
    F --> Q
    L --> Q
    P --> Q
    T --> Q
    U --> Q
```

`task_id` 为空的通知轮次先走 `notice_autonomy` 分支：命中类别直接 `allow_once`，否则 `reject_once`；不再进 `G`（lead 就是请求方，无法升级）。`escalation = "deny"` 时，`G` 直接走 `F`；`user_direct` 时跳过 `H` 直接到 `I`。权限与 elicitation 共用这条流程，区别只在答案形态与 `AskRecord.kind`。

### 9.3 断连与清理

```mermaid
flowchart TD
    A["reader 读到 EOF 或 IO 失败"] --> B["会话置 DEAD"]
    B --> C["失败所有 pending_futures（unavailable）"]
    C --> D["在飞轮次完成 turn.done，stop_reason=error"]
    D --> E["删除待决策，取消权限任务与超时任务"]
    E --> F["调 on_round_finished(task_id, RoundOutcome(error))"]
    F --> G["调度器据此改派或停进程；客户端不自动重连"]
    G --> H["清 allow_always，保留 DEAD 记录供排障"]
    H --> I["写 acp.session_lost 审计"]
    I --> J["reader 协程退出，连接回收"]
```

清理前先让 `progress_worker.flush()` 把该轮剩余进度落账，再完成 `turn.done` 与回调。轮次提交或建会话在 `asyncio.wait_for` 内失败也走类似清理，区别只是审计记在 `acp.prompt.submit` 或 `acp.session_new` 上。断连不尝试重连：重连可能让同一个任务被两个半死的会话同时跑，恢复交给进程管理重新拉起与调度器重新派活；代价是调用方要处理 `error` / `unavailable`，收益是状态永远只有一个真相。

## 10. 审计

客户端只写 `layer = acp` 的记录；工具调用与权限决策各一条，prompt 正文只留哈希与长度。

| 字段 | 取值 |
| --- | --- |
| `layer` | `acp` |
| `kind` | `acp.initialize` / `acp.session_new` / `acp.prompt.submit` / `acp.prompt` / `acp.cancel` / `acp.close` / `acp.tool_call` / `acp.permission_decision` / `acp.lead_notice` / `acp.session_lost` / `acp.bad_frame` |
| `actor` | 发起方：`hub` 或 `worker-<名>` |
| `target` | 接收方：`worker-<名>` 或 `hub` |
| `task_id` | 从 `TurnRecord` 或 `AskRecord` 取；握手与会话级记录为 `None` |
| `trace_id` | `meta.trace_id`；轮次内所有记录共用同一个 |
| `direction` | `out`（hub 发） / `in`（worker 发） / `internal` |
| `method` | ACP 方法名，如 `session/prompt`；内部动作写接口名 |
| `args_hash` | 规整化参数的 `sha256` |
| `args` | 脱敏后的参数，见下表 |
| `result` | `ok` / `error:<code>` / `denied` / `timeout` |
| `duration_ms` | 从收到或发出到结束的耗时 |

| kind | 触发 | `args` 里有什么 | 不写什么 |
| --- | --- | --- | --- |
| `acp.initialize` | `initialize` 成功或失败 | 协议版本、`clientCapabilities` 摘要、`degraded` 列表 | 环境变量值、令牌 |
| `acp.session_new` | `session/new` 成功或失败 | `cwd`、`mcpServers` 名称、能力摘要 | 命令完整参数、密钥 |
| `acp.prompt.submit` | `prompt` 提交成功 | `round_id`、`task_id`、`text_hash`、`text_len`、`timeout_s` | prompt 正文 |
| `acp.prompt` | 轮次收尾回调后一条 | `round_id`、`task_id`、`stop_reason`、进度条数、工具调用数、耗时 | prompt 正文、每条文本增量 |
| `acp.cancel` | 实际发出 `session/cancel` 时一条；空闲幂等不写 | `session_id`、`task_id`、`reason`、是否在飞 | 正文 |
| `acp.close` | 关闭会话 | `session_id`、`reason`、挂起请求数、清理问题数 | 进程退出细节 |
| `acp.tool_call` | 每个 `toolCallId` 终态各一条 | 工具名、状态、`args_hash`、耗时 | 工具参数全文 |
| `acp.permission_decision` | 每个问题一条 | `question_id`、`task_id`、档位、`decision_source`、决定、理由摘要、`remaining_s` | 理由全文（只留哈希与长度） |
| `acp.lead_notice` | 每次实际投递一条（去重命中不写） | `task_id`、`kind`、`route`、`status`、`summary_hash`、`summary_len`、`refs` 条数、`session_id` 或 `message_id` | 通知正文、worker 原文 |
| `acp.session_lost` | EOF / IO 失败 | `session_id`、在飞轮次数、挂起请求数、原因 | 进程输出 |
| `acp.bad_frame` | 坏帧数首次达到 1、10、100 | 行数、最近原因、字节数 | 原始行 |

规则：

- **成功改变状态才写**：握手、建会话、提交轮次、轮次收尾、取消、关闭、工具终态、权限决定各写一条；失败由调用方按自己的层写，客户端只写协议层失败（握手失败、坏帧、断连）。
- **权限决策必须完整**：升级问题必须有 `question_id`、档位、`decision_source`（`rule` / `lead` / `user` / `timeout`，只用 top_design 4.6 的值）、理由摘要、`remaining_s` 五项；规则放行与硬性拒绝没有待决策表项，`question_id` 为 `None`，其余四项齐全。事后能逐条回看「谁在剩几秒时放行了什么」。
- **通知只记投递事实**：`acp.lead_notice` 每次实际推送或落收件箱写一条，去重命中不写；`args` 里没有正文，只有摘要哈希、长度、`route` 与 `status`。调度器的状态迁移审计由调度器自己写（`layer=sched`），两边的 `trace_id` 与 `task_id` 能对上。
- **prompt 正文不进审计**：只留 `sha256` 与字节数；需要看内容去任务结果里看。
- **elicitation 答案只留摘要**：用户填的文本可能含敏感信息，审计只留 `text_hash` 与长度，正文由账本或用户侧保存。
- **进度不逐条审计**：`session/update` 高频且体积大，逐条写会把审计撑爆；每轮一条 `acp.prompt` 汇总，加每个工具调用一条，兼顾可回溯与成本。
- **投递失败不回滚**：审计入队即返回；失败按审计日志自己的背压与兜底策略处理，客户端不重试、不改协议返回。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 传输 | 一行一帧、`\r\n`、空行、超 1 MiB 行、坏 JSON、缺 `jsonrpc`、未知 `id` 响应、通知与方法请求混排，都不影响下一行 |
| 子进程 | `AgentChannel` 的 `stdin` / `stdout` 是进程管理的原始二进制管道；`ensure_session` 用 `loop.connect_read_pipe` / `connect_write_pipe` 包装；客户端不 `create_subprocess`、不读 stderr；`close` 后原始 fd 仍由进程管理关闭 |
| 编号 | `id` 从 1 单调递增，通知不占号，响应必须回显；重连后新连接重新从 1 开始 |
| 握手 | 版本 1 成功；版本 2 返回 `unavailable` 且不建会话；能力缺省按不支持；每一项降级都有日志与 `degraded` 项 |
| 建会话 | `cwd`、`mcpServers`、`_meta.system_prompt` 按能力传；不支持 `_meta` 时首轮前缀只发一次；`session_id` 缓存命中不重复握手 |
| 复用 | 同 `(agent_id, generation)` 返回同一句柄；代际变化重建；`close` 后 `session_tombstone_s` 内幂等、之后 `not_found` |
| 提交 | `prompt` 返回 `PromptTicket` 且不等待轮次；同一会话第二个 `prompt` 返回 `conflict`；不同会话可并行；正文 64 KiB 边界 |
| 轮次回调 | 每个 `round_id` 只调一次 `on_round_finished`；先 flush 再回调；`round_id` / `session_id` / `trace_id` 齐全；迟到响应丢弃 |
| stopReason | `end_turn` / `max_tokens` / `max_turns` / `cancelled` / `error` 五值正确；`max_turn_requests` 归一成 `max_turns`；`refusal` 归一成 `error` + `denied` |
| 取消 | 发 `session/cancel` 后等 `cancelled`；`cancel_wait_s` 内收到按响应返回，收不到返回成功并记日志；不重复触发回调 |
| 进度 | reader 只入队；worker 合并到 2 KiB、250 ms；工具 `toolCallId` 去重；未知变体丢弃；账本失败只记日志不阻断；`on_update` 不在 reader 协程 |
| 权限 | 四档各走通；硬性拒绝不能被配置放宽；`lead_autonomy` 类别外进用户档；`deny` / `user_direct` 模式正确 |
| 权限边界 | `question_id` 唯一且单调；第 9 条待决策被拒；`resolve` 选项不在集合内、文本超限、来源非法都返回 `invalid_argument` |
| 权限幂等 | 同一 `(question_id, decision, text_hash, source)` 返回首次 `Ack`；不同答案 `conflict`；超时后 `timeout`；删除后 `not_found` |
| 权限超时 | 180 秒从升级起算；超时 `reject_once` + `session/cancel` + `on_permission_timeout`；任务由调度器置 `blocked`；不重复通知 |
| 通知投递 | P0 恒返回 `inboxed` 并带 `message_id`、收件箱多一条；P1 lead 空闲时 `delivered` 并带 `session_id`、收件箱无新消息，lead `BUSY`、无会话、推送 `conflict` / `unavailable` 时 `inboxed`；同一条通知不会双发 |
| 通知去重 | 同一 `(task_id, kind, sha256(summary))` 24 小时内重复调用返回首次 `LeadDelivery`，不重复推送、不重复写收件箱；`summary` 变化即视为新通知 |
| 通知正文 | 渲染保留任务号、kind、状态与 `refs` 前 8 项；超过 2 KiB 先截结果再截目标；worker 原文标注来源、清洗控制字符、不改写 |
| 通知轮次 | P1 推送开 `notice` 轮次且 `task_id=None`；帧写出即返回；该轮不调 `on_round_finished`；轮次内权限请求按 `notice_autonomy` 处理 |
| 通知审计 | 每次实际投递一条 `acp.lead_notice`；去重命中不写；`args` 无正文，只有 `summary_hash`、长度、`route`、`status` |
| 镜像 | 升级时先 `track_question` 再 `on_permission`；超时回调能按 `question_id` 找回任务；重复登记不覆盖任务号 |
| 白名单 | `allow_always` 只在本会话生效；32 条上限；`close` / `DEAD` 清空；对端没提供 `allow_always` 时降级为 `allow_once` |
| elicitation | 与权限共用表；答案是文本/表单；schema 超限拒绝；超时 `decline` + cancel；审计只留哈希 |
| 断连 | EOF 时挂起 Future 全部 `unavailable`、待决策清空、在飞轮次完成 `error`、`on_round_finished` 各一次 |
| 关闭 | `close` 顺序：置 closing → 取消任务 → 失败挂起 → 清理问题 → `session/close` → 等 reader 退出；不杀进程；重复 `close` 幂等 |
| 并发 | `prompt` 与 `cancel` / `close` 并行不死锁；reader 不被权限回调阻塞；写锁只包 `write+drain`；回调 100 ms 内返回 |
| 审计 | 每次成功变更恰好一条；`layer=acp`；prompt 无正文；权限五项齐全（规则命中 `question_id` 为 `None`）；`trace_id` 与调用方一致 |
| 契约 | 十个接口的签名、返回类型与第 7 节一致；`ensure_session` / `prompt` / `notify_lead` 异步失败抛 `AcpError`，`Ack` 型接口用 `Ack.error`；错误码只来自 5.7；`meta` 贯穿 |

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 的部件或链路 | 本文对应 |
| --- | --- |
| ACP 客户端职责：建会话、发 prompt、收 update、报轮次异常、推进度 | 1、5.2、7.1–7.5、7.7 |
| 结果与待决策投回 lead：P0 一律写收件箱，P1 空闲推送、忙落收件箱 | 1、5.9、7.8、8.8 |
| 一次派活：`initialize`、`session/new`、`session/prompt`、`session/update` | 7.1、7.2、7.5、8.1、8.2、8.5、8.7 |
| 权限与人工确认整节：四档、超时、audit、elicitation | 5.5、7.6、8.6、9.2 |
| worker 不直接触达用户：自由文本边界 | 5.5、7.6 |
| 审计日志的 ACP 下行 | 10 |
| 状态、失败模式：进程异常退出、默认拒绝 | 5.2、5.7、9.3 |
| ACP 调用面表 | 7、12.2 |
| 看板导出：进度与任务状态 | 7.5（唤醒 `task.progress`），快照归看板 |

### 12.2 与 top_design 6.5 的对应

| top_design 6.5 的接口 | 本文 | 说明 |
| --- | --- | --- |
| `ensure_session(agent, channel, meta) -> SessionHandle` | 7.1 | 一致；`channel` 是进程管理 `channel(agent_id)` 返回的 `AgentChannel`，`SessionHandle.capabilities` 是 `CapabilityProfile` |
| `prompt(session, text, meta, task_id, timeout_s) -> PromptTicket` | 7.2 | 一致；轮次结果走 7.7 的 `on_round_finished` |
| `cancel(session, reason, meta) -> Ack` | 7.3 | 一致；等 `cancelled` 响应 |
| `close(session, reason, meta) -> Ack` | 7.4 | 一致；不回收进程、不关闭原始 fd |
| `on_update(session, update: ProgressDraft) -> None` | 7.5 | 一致；回调在事件循环线程，由 `progress_worker` 调用 |
| `on_permission(session, ask) -> PermissionDecision \| None` | 7.6 | 一致；`None` 表示等待 `resolve` |
| `notify_lead(notice, meta) -> LeadDelivery` | 7.8 | 一致；增加 `async`、24 小时去重与推送失败回退收件箱的规则 |
| 未列：`on_round_finished(task_id, outcome)` | 7.7 | 新增出站回调，对齐调度器 7.3 |
| 未列：`resolve(...)` | 7.6 | 新增，供 `ask.answer` 回填；改为 `async` |
| 未列：`pending(...)` | 7.6 | 新增，供 `ask.pending` 读取 |

`PromptTicket`、`RoundOutcome` 与 `ProgressDraft` 的字段见 4.15、4.16 与 4.13。`on_update` 的入参是 `ProgressDraft`：客户端绑定 `task_id` 后交给 `append_progress`，此时还没有全局 `seq`；账本的 `ProgressEvent`（top_design 5.30）是落库后的行，带 `seq` 与 `task_id`，用于 `task.progress` 增量拉取。两者不要混用。

### 12.3 接口覆盖表

| 接口 | 本文 | 时序 | 其他落点 |
| --- | --- | --- | --- |
| `ensure_session` | 7.1 | 8.1 | 9.1、9.3 |
| `prompt` | 7.2 | 8.2 | 9.1、9.3 |
| `cancel` | 7.3 | 8.3 | 9.2 |
| `close` | 7.4 | 8.4 | 9.3 |
| `on_update` | 7.5 | 8.5 | 9.1 |
| `on_permission` | 7.6 | 8.6 | 9.2 |
| `resolve` | 7.6 | 8.6 | 5.5、9.2 |
| `pending` | 7.6 | 8.6（同表） | 5.5 |
| `on_round_finished` | 7.7 | 8.7 | 8.2、8.3、9.3 |
| `notify_lead` | 7.8 | 8.8 | 5.9、8.6（待决策） |

十个接口的签名见第 7 节、时序见第 8 节；`resolve` 与 `pending` 共用 8.6 的待决策表，`pending` 没有独立时序图。内部函数（`handshake`、`capability_profile`、`new_session`、`normalize_update`、`progress_worker`、`handle_permission`、`classify`、`route_notice`、`render_notice`）的落点见 8.1–8.8 与 9，不再单列。

### 12.4 与上游文档的差异

以下几处是本文与上游的差异；本次已在上游同步的条目直接注明「已同步」，其余待后续 MR。本文以 ACP 客户端的职责边界与调度器已定稿的提交模型为准：

- **P0 的 lead 外部、推送归 P1（已同步）**：P0 的 lead 在用户自己的编辑器或 DSH 里运行，hub 不 spawn、不建 lead 会话，`notify_lead` 只写账本收件箱，`LeadDelivery.status` 只可能是 `inboxed`；hub 托管 lead（`spawn = true`）与推送降为 P1。top_design 6.5、structure.md 的「lead 接入与 MCP 传输」与 spec.md 的投递模型/里程碑已同步，上游改动落定前以本文与 p0_p1.md 的 D1 为准。
- **`prompt` 的模型（已同步）**：top_design 6.5 已改为 `async prompt(...) -> PromptTicket`，第 7 节也已注明异步；轮次结果走 `on_round_finished`，与调度器 7.2 / 8.2 一致。
- **`prompt` 的任务绑定（已同步）**：top_design 6.5 已有可选 `task_id` 与 `timeout_s`；调度器 8.2 也按 `prompt(session_id, brief, meta, task_id, timeout_s)` 调用，进度与回调可归因。
- **`PromptTicket` / `RoundOutcome` 字段（已同步）**：top_design 5.36 / 5.37 已补 `round_id`、`session_id`、`trace_id`、`finished_at` 与 `PromptTicket`；调度器 4.3 使用同一组字段。
- **`stop_reason` 口径（已同步）**：top_design 4.9 已列五值（`end_turn` / `max_tokens` / `max_turns` / `cancelled` / `error`），本文 4.8 与调度器 4.3 一致；对端 `max_turn_requests` 归一成 `max_turns`，`refusal` 归一成 `error`。
- **`ensure_session` 的签名（已同步）**：top_design 6.5 已收 `AgentDescriptor`、`AgentChannel`、`RequestMeta`，`AgentChannel` 见 top_design 5.39；`channel` 来自进程管理的 `channel(agent_id)`，由调度器在 `spawn` 后取得并转交。
- **子进程的创建方式（已同步）**：现口径统一为进程管理保持 `Popen` + `StdioPair` + 监督线程；客户端不要求 PM 改用 `asyncio.create_subprocess_exec`，也不要求它交出 `proc`，而是在 `ensure_session` 里用 `loop.connect_read_pipe` / `loop.connect_write_pipe` 包装 `AgentChannel.stdout` / `stdin`。原始 fd 由进程管理持有与关闭，客户端 `close` 不关闭它。
- **`on_update` 的入参（已同步）**：top_design 5.30 已写明回调传 `ProgressDraft`，不是账本的 `ProgressEvent`；本文 7.5 与 8.5 已按此修正。`ProgressDraft` 由客户端绑定 `task_id` 后交给 `append_progress`，尚未分配 `seq`；`ProgressEvent` 是账本落库后的行，带 `seq` 与 `task_id`。
- **`meta` 参数（已同步）**：top_design 6.5 的四个状态变更接口已补 `meta`；理由同任务账本与注册表——C3 要求 `trace_id`，审计要能串起来。
- **`on_permission` 的返回类型（已同步）**：top_design 6.5 已写 `-> PermissionDecision \| None`，`None` 表示「已登记、等 `resolve`」。
- **`on_round_finished`（已同步）**：top_design 6.5 已补这个出站回调，调度器 6.2 / 7.3 已把它作为轮次收尾入口；本文 7.7 与之一致。
- **`resolve` 与 `pending`（已同步）**：top_design 6.5 已补这两个接口；`resolve` 为 `async`，mcp_tool_surface 3.11 已按 `await resolve(question_id, decision, text, source, meta)` 调用。
- **`track_question`（已同步）**：top_design 6.2 已补 `track_question(ask, task_id, agent_id, session_id, trace_id)`，调度器 2 / 8.5 与本文 5.5 / 8.6 的调用点一致。
- **异步错误通道（已同步）**：top_design 第 1 节已约定异步接口失败抛带 `ErrorEnvelope` 的异常（如 `AcpError`）；本文的 `ensure_session` / `prompt` / `resolve` 按此实现。
- **elicitation 的待决策形态（已同步）**：top_design 5.23.1 / 5.24 已有 `ElicitationAsk` 与带 `kind`、`elicitation` 的 `PendingQuestion`，`ask.pending` 可展示两类问题。
- **系统提示的注入位置（已同步）**：structure.md「ACP 调用面」已改为「系统提示优先 `_meta.system_prompt`，对端不支持时放首轮 prompt 前缀」，与本文 5.3 / 5.4 一致。
- **进度不进 lead 收件箱，结果与待决策才进**：structure.md 一次派活的时序图原来写「进度摘要进收件箱（lead 空闲时 ACP 推送）」，与 top_design 5.30 及 MCP 工具面的 `task.progress` 拉取模型冲突。本文只把进度落账本并唤醒 `task.progress`；终态结果与待决策走 `notify_lead` 投递（见 5.9）。本次已同步 structure.md 的时序图，把「进度」与「结果/待决策」分开描述，理由见 13.1。
- **忙闲与去重口径**：structure.md 只写「lead 空闲时 ACP 推送、忙则收件箱」，没有定义什么叫空闲、也没有去重。本文在 5.9 定义空闲 = `READY` 且 `turn_lock` 未锁，`HANDSHAKING` 也算忙；同一条通知按 `(task_id, kind, sha256(summary))` 去重 24 小时；推送失败回退收件箱但只投一次。本次已在 structure.md 的投递规则与 top_design 5.32 / 5.33、C7 中同步。
- **通知轮次的权限归属（已决策）**：新增 `notice_autonomy`，默认 `("read_paths",)`；通知轮次（`task_id = None`）按它判档，命中类别 `allow_once`，其余 `reject_once`，不再升级给 lead/用户。理由与代价见 13.1。
- **终态任务上的收件箱消息**：忙时落收件箱要求账本允许 `hub → lead` 的 `inform` 通知挂到终态任务上；本文按任务账本 7.9 的例外设计，本次已在 top_design 6.4 的接口说明里补上这一条。
- **`close` 与进程回收（已同步）**：structure.md 与 spec.md 都已改为「进程由调度器随后调进程管理 `stop`，不由 ACP 杀」；本文 7.4 / 8.4 与之一致。
- **审计粒度（已同步）**：structure.md 的审计表已改为「进度每轮汇总一条，不逐条记增量」；本文 10 的 `acp.prompt` 汇总加每个工具调用一条与之一致。
- **旧代码模型**：现有 `src/agent_hub/acp/client.py` 的 `WorkerHandle` 与 `open_worker`、`events.py` 的 `EventKind`、`permissions.py` 的 `PermissionPolicy`，都与本文不一致；实现时按本文与 top_design 重写，不沿用原型字段。另外 `cli.py` 目前只有 `run` 与 `version`，`mcpServers` 依赖的 `mcp --stdio` 子命令需要一并补上。这不涉及上游文档改动。
- **旧规格**：`spec.md` 里的房间、待办与 `waiting_reply` 已被 `structure.md` 的 `peer.*` 与六态状态机取代；本文只对齐 `structure.md` / `top_design.md`，不实现房间模型（与任务账本 design 的处理一致）。

## 13. 未决问题

### 13.1 已决策

- **通知轮次权限（2026-12-13）**：新增 `notice_autonomy` 配置，默认 `("read_paths",)`。通知轮次（`task_id = None`）先查硬性拒绝清单；类别在 `notice_autonomy` 且 `escalation = "lead_first"` 时直接 `allow_once`（`decision_source = rule`、`args.policy = notice_autonomy`），其余 `reject_once`（`reason = notice_turn_denied`）；`user_direct` 下不放开。理由：lead 就是请求方，通知轮次无法再升级给 lead/用户；默认只读路径既让 lead 能核验结果，又不扩大写权限。代价：写/命令仍需用户确认或改在任务内执行。
- **asyncio 传输（2026-12-13）**：进程管理保持 `Popen` + 原始 `stdin` / `stdout` 管道，客户端在事件循环里用 `loop.connect_read_pipe` / `loop.connect_write_pipe` 包装 `AgentChannel.stdout` / `stdin`，每会话一个 reader 协程、`id → asyncio.Future` 表、写侧 `StreamWriter + write_lock`；协议 I/O 全在事件循环，不另起协议线程。理由：调度器与 MCP 工具面都跑在事件循环上，线程模型会让 `await` 与回调跨线程；`connect_*` 包装能把读写、超时与取消统一到同一时钟，同时保留进程管理对子进程与 fd 的所有权。代价是客户端多一层管道包装，包装出的流不拥有 fd，`close` 不能关闭原始管道（由进程管理的 `cleanup` 负责）。
- **`prompt` 提交即返回（2026-12-13）**：`prompt` 只抢 `turn_lock`、写 `session/prompt`、建 `TurnRecord`，返回 `PromptTicket(round_id, task_id, session_id, started_at, deadline_at)`；轮次结束由 reader 触发 `on_round_finished(task_id, RoundOutcome)`。理由：调度器 7.2 / 8.2 已按这个模型实现，阻塞式 `prompt` 会占住事件循环；回调模型还能让调度器按 `round_id` 去重。代价是调度器必须处理异步回调与迟到轮次。
- **轮次超时归调度器（2026-12-13）**：客户端不自行判轮次超时；`ROUND_TIMEOUT` / `ROUND_GRACE` 由调度器 arm，超时后调 `cancel`。客户端只负责 `session_open_timeout_s`、`prompt_submit_timeout_s` 与 `cancel_wait_s` 三个 `asyncio.wait_for`。理由：任务状态与超时后果归调度器，客户端只做协议动作；代价是调度器要同时维护轮次定时器与回调。
- **stopReason 五值（2026-12-13）**：按调度器 4.3 归一到 `end_turn` / `max_tokens` / `max_turns` / `cancelled` / `error`；断连进 `error` 并带错误码，提交超时和预检失败抛 `AcpError`。理由：跨文档只保留一套值，避免调度器同时认两套；代价是 `refusal` 等对端语义被压进 `error.details`。
- **`session/new` 的注入（2026-12-13）**：`mcpServers` 用配置的 stdio 命令启动 hub 工具面，身份只走环境变量、不写命令行；`cwd` 取 `AgentChannel.workdir`；系统提示优先 `_meta.system_prompt`，对端不支持时放首轮 prompt 前缀。理由：ACP 稳定版没有标准 `systemPrompt` 字段，两条路都能让 worker 拿到同一份约束；代价是首轮 prompt 多一段前缀，且要靠能力判定选路。
- **一个 Agent 一条常驻会话（2026-12-13）**：缓存键 `agent_id`，按 `generation` 失效；`close` 只回收会话资源，不杀进程，进程由调度器随后 `stop`。理由：一个 worker 同时只跑一个任务（C2），多会话只会让上下文与权限归属变乱；代价是会话上下文会跨任务累积，需要靠任务摘要而不是新会话隔离。
- **同一会话第二个 prompt 返回 `conflict`（2026-12-13）**：不排队。理由：调度器已保证一个 worker 一个任务，排队会把过载藏起来、让取消与超时归属不清；spec.md 的失败模式也要求拒绝而非排队。代价是调用方要自己退避，不能靠 hub 缓冲。
- **进度只落账本、不进 lead 收件箱（2026-12-13）**：reader 只把 update 放进 `progress_queue`，`progress_worker` 合并、调 `append_progress`、再调 `on_update`；文本增量按 250 ms / 2 KiB 合并，账本再按 200 ms / 1000 条批量提交。理由：进度高频，推进收件箱会淹没真正要 lead 处理的消息；拉取模型已有 `task.progress` 接口。代价是 lead 不主动看就看不到进度。
- **权限四档与 `resolve`（2026-12-13）**：规则放行 / 硬性拒绝 / lead 自治 / 用户拍板；硬性拒绝清单写死在 `acp/permissions.py`，配置只能追加；`question_id` 用 `q-{n}`；升级时先 `track_question` 再 `on_permission`，异步答复走 `await resolve(question_id, decision, text, source, meta)`，`pending(task_id)` 供 `ask.pending` 读取。理由：安全清单不能被配置放宽，异步答复必须有回填口，调度器超时收尾需要问题镜像；代价是接口比 top_design 6.5 多出 `on_round_finished`、`resolve`、`pending` 与 `track_question`，见 12.4。
- **权限超时（2026-12-13）**：从升级起算 180 秒（可配），到点 `reject_once` + `session/cancel` + 调度器 `on_permission_timeout`，任务 `blocked`。理由：缺的是人的决定，不是执行失败；`blocked` 允许补信息后回队列。代价是 worker 在等人期间被取消，恢复要重开轮次。
- **elicitation 与权限同通道（2026-12-13）**：同一张待决策表、同一超时与审计，答案形态是文本/表单；`resolve.text` 原样回填，客户端只校验大小与可序列化；审计只留哈希与长度。理由：用户只与 lead 对话，双通道会让 worker 绕过 lead；代价是 `PendingQuestion` 需要扩展 `kind`。
- **断连不自动重连（2026-12-13）**：EOF / IO 失败时挂起 Future 全部 `unavailable`，在飞轮次完成 `error`，会话 `DEAD`，待决策清空，通知调度器；恢复交给进程管理重新拉起、调度器重新派活。理由：自动重连可能让同一任务被两个半死会话同时跑；代价是调用方要处理 `error` / `unavailable`。
- **审计粒度（2026-12-13）**：`layer = acp`，握手/建会话/提交轮次/轮次收尾/取消/关闭/断连各一条，每个工具调用一条，每个权限决定一条；prompt 只留哈希与长度，进度每轮一条 `acp.prompt` 汇总。理由：逐条 update 审计成本不可控，工具与决策才是事后归因的关键；代价是文本级回放要靠任务结果。
- **事件循环并发模型（2026-12-13）**：reader 只解码分发，写侧 `StreamWriter + write_lock`，`pending_futures` 按 `id` 配对，`turn_lock` 每会话一把；回调在事件循环线程，reader 不直接调回调、不写账本；`close` 先置 closing、再取消任务、再失败挂起、最后等 reader 退出。理由：单事件循环避免线程间状态共享与死锁，回调出 reader 避免卡流；代价是所有回调都必须短小，不能 `await`。
- **lead 通知的唯一投递口（2026-12-13）**：新增 `notify_lead(notice, meta) -> LeadDelivery`；调度器是终态通知的唯一触发者，ACP 在 `handle_permission` 里发 `awaiting_decision`。lead 会话空闲（`READY` 且 `turn_lock` 未锁）时在同一会话开通知轮次推送，忙、无会话或推送失败时写账本 lead 收件箱；同一条通知只走一条路，按 `(task_id, kind, sha256(summary))` 去重 24 小时。理由：结果与待决策必须有推送口，但 lead 忙时不能打断它，收件箱是现成的补充通道；去重保证调度器重试与任务完成竞态下不刷屏。代价：hub 重启后去重表清空，可能重复投递一次；lead 忙时只能下次调工具才看到。P0 只启用收件箱这一条路（lead 外部、无 lead 会话），推送与忙闲判定在 P1 启用。
- **通知轮次复用轮次机制、不排队（2026-12-13）**：`notify_lead` 的推送走 `prompt` 的抢锁与 `TurnRecord` 流程，`task_id = None`、`round_id = ln-{task_id}-{n}`、`TurnRecord.notice = True`；帧写出即 `delivered`，不等轮次结束；该轮不调 `on_round_finished`，轮次内权限请求按 `notice_autonomy` 处理。理由：协议上「同会话开新 turn」只有这一条路，复用能保证写锁、编号、审计与收尾不出现第二套实现；不排队是因为通知不是派活，不该把 lead 的忙藏起来。代价是通知轮次默认只能读路径，写/命令仍拒绝。

### 13.2 仍未决

- **ACP v2 与异步 prompt**：spec.md 把 v2 的「提交即返回、结果另取」列为观察项。本文的 `PromptTicket + on_round_finished` 已经接近 v2 的形状，但 v2 正式落地后 `prompt` 的取结果方式与超时归属仍要重定。当前倾向先锁 v1 + 回调。
- **elicitation 的线缆字段**：不同 ACP SDK 版本对 elicitation 的方法名与 `requestedSchema` 形状可能不同。当前只约定归一化后的 `ElicitationAsk` 与 `resolve` 行为，具体字段在实现时按 SDK 核对，不在本文锁死。
- **`session/load` / `session/resume` 的使用**：能力声明支持时，是否值得用「恢复旧会话」替代「新会话 + 摘要」？当前倾向只在能力明确支持且任务需要连续上下文时使用，默认仍新建；理由是恢复失败的回退路径更难测。
- **一个 worker 多会话**：当前一个 Agent 一条会话。若将来允许一个 worker 并行两个任务（与 C2 冲突），需要重新设计会话键、权限归属与进度绑定；当前不预留。
- **`PromptTicket.deadline_at` 的用途**：调度器已有自己的 `ROUND_TIMEOUT`，票据里的 `deadline_at` 目前只是建议值。是让调度器完全忽略它，还是用它做二次校验？当前倾向忽略，等出现「票据截止与调度器定时器不一致」的真实案例再定。
- **进度摘要的截断策略**：文本增量当前取合并后的前 2 KiB；如果读者更关心结尾（最新输出），改成保留尾部会更有用，但会让「一行摘要」失去开头语境。当前保留开头，等实际看板反馈再定。
- **HTTP 形态的 MCP 工具面**：能力矩阵里 Claude 支持 stdio / HTTP，本项目默认 stdio；若将来为了远程 worker 切 HTTP，`mcpServers` 的写法、令牌注入与能力降级都要另定，本文只覆盖 stdio。

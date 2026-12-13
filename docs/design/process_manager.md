# design spec：进程管理

> 组件级设计：把 [top_design.md](../top_design.md) 6.6 的四个接口细化到「一次拉起展开成什么 argv、进程组怎么建、退出码怎么归一、重启与停止各自改变哪条记录、错了返回哪种错误」。
> 上游依赖：数据类型见 [top_design.md](../top_design.md) 3–5（`AgentTemplate` / `ProcessInfo` / `ProcessState` / `RequestMeta`）；部件职责见 [structure.md](../structure.md)；任务如何处置见 [design/task_ledger.md](task_ledger.md)；登记与离线口径对齐注册表 design（`docs/design/registry.md`）。
> 本文只写进程契约与行为边界，不含 Python 实现。
>
> 说明：本文中的「子进程」指 hub 用 ACP（Agent Client Protocol，智能体客户端协议）拉起的一个 Agent 进程；「一代」指从一次 `spawn` 到一个进程退出之间的生命周期，重启会开启新一代并复用同一个 `agent_id`。

## 1. 职责与边界

进程管理是 hub 里唯一直接创建和回收操作系统进程的部件：它把配置里的模板展开成可执行的 argv 与环境变量，用独立进程组拉起子进程，把标准输入输出装配成可按代际取用的 `AgentChannel`、把标准错误写进日志，并在进程退出、被停止或需要重启时把事实报给注册表、调度器与审计。

负责：

- **模板展开与校验**：输入 `AgentTemplate` 与本次原因，输出 `LaunchPlan`（argv、只含所需键的环境变量、工作目录、日志路径）；先确认模板 `role = worker && spawn = true`，再把模板里的 `role` 与 `capabilities` 带进 `AgentDescriptor`；凭据只从宿主环境按 `env_keys` 取值，缺失即失败，不落盘、不进命令行。
- **拉起**：按 `LaunchPlan` 建独立进程组与管道，输出 `Popen` 的 pid 与 pgid；写 pid 文件、启动监督线程，再向注册表 `register`，成功后输出 `ProcessInfo(state = ready)`。
- **管道与日志装配**：输入子进程的三个标准流，输出三件东西——`StdioPair`（stdin 写端、stdout 读端）、由它连同模板 `workdir` 与本代 `generation` 构造的 `AgentChannel`、交给监督线程的 stderr 管道；`AgentChannel` 由 `channel(agent_id)` 只读暴露给 ACP 客户端，而 stderr 逐字节落到 `state/logs/<agent_id>.log` 并按大小轮转。
- **监督与回收**：监督线程等待 `waitpid`、排空 stderr，把退出码归一化后调 `on_exit`；`on_exit` 关闭管道、删除 pid 文件、调注册表 `mark_offline`、调调度器 `release_agent` 处置任务，再决定是否重启。
- **停止**：接收任务调度器或关闭流程的 `stop`，对进程组发 `SIGTERM`，宽限期后升级 `SIGKILL`，等进程真正被回收后返回。
- **重启**：只对「没有主动 stop 的异常退出」按退避重启，次数有上限，复用 `agent_id`、刷新 pid 与进程组、重新登记；不恢复 ACP 会话与任务。
- **状态查询**：按 `agent_id` 返回不可变的 `ProcessInfo` 快照，供调度器与看板读取 pid、启动时间、退出码、重启次数。
- **通道暴露**：按 `agent_id` 只读返回当前代的 `AgentChannel`（原始二进制 stdin/stdout、`generation`、`workdir`、`started_at`），供调度器转交 ACP 客户端建会话；记录不存在或未 `ready` 返回 `None`，句柄始终归进程管理所有，调用方不得关闭。
- **孤儿清理**：hub 启动时扫自己写的 pid 文件，用 boot_id、pid、pgid、进程启动时间与 argv 摘要五重校验后，只回收确属上一代 hub 的进程组；校验不过只删陈旧文件，不杀进程。
- **审计**：成功改变进程状态时写 `layer = proc` 的 `proc.spawn` / `proc.exit` / `proc.stop` / `proc.restart`，记模板名、工作目录、环境变量键名（不记值）、退出码与原因。

不负责：

- **不监听端口**：hub 与子进程之间只用标准输入输出；不 bind、不 connect、不探测端口。端口只在显式启用 MCP（Model Context Protocol，模型上下文协议）HTTP 传输时由别的部件负责，见 [spec.md](../spec.md) 的「进程与端口」。
- **不解析 ACP 消息**：不读 stdout 的 JSON-RPC 帧、不发 `initialize` / `session/new` / `session/prompt`、不做协议版本与能力协商；这些是 ACP 客户端的职责。进程管理只保证字节管道存在且不抢占读取。
- **不判定任务状态**：不知道任务号、目标、截止时间与验收标准，也不把退出码翻译成 `failed` / `queued`；任务回队列还是判失败由调度器按 [task_ledger.md](task_ledger.md) 的迁移表决定。
- **不选人、不占用**：拉起谁由调度器按 lead 点名的模板决定；`busy` / `current_task` 只由调度器的 `occupy` 写，进程管理只写「在线 / 离线」。
- **不托管 lead**：P0 的 lead 是用户自己的编辑器 / DSH 里的外部 Agent，hub 不拉起、不为它建进程记录；`role = lead` 或 `spawn = false` 的模板装配层不传、启动装载也不索引，即使被传入 `spawn` 也一律 `invalid_argument`。
- **不做业务重试**：只做进程级重启，不重放轮次、不重发 prompt、不重建会话；任务级重试属于调度器。
- **不管理会话**：不持有 `SessionId`、不调 `session/close`、不判断轮次是否结束；ACP 客户端关闭会话只回收会话，不触发进程回收，进程由调度器按任务处置后或关闭流程来 `stop`。
- **不长期持有凭据**：环境变量值只在 `LaunchPlan` 与 `Popen` 调用期间存在于内存，拉起完成即丢弃；不写记录、不写 pid 文件、不写日志。
- **不清理注册表与账本**：不删注册表记录、不改任务行、不做保留期维护。

本模块守住的四条硬约束：

1. **一个 `agent_id` 同时最多一个存活进程组**；同名再拉起返回 `conflict`，不做「复用已有进程」。
2. **hub 退出时不主动留下存活进程组**；正常退出同步回收，崩溃后由下次启动的孤儿清理兜底，确实无法回收的（例如不可中断睡眠）只记日志，不无限等待。
3. **密钥不出现在 argv、日志、审计、`ProcessInfo.command` 与 pid 文件里**；argv 只能来自模板配置，凭据一律走环境变量。
4. **一次退出只处理一次**：同一个 pid 的退出通知幂等，重复到达不重复重启、不重复写审计。

### 1.1 P0 部分：核心闭环

分级口径见 [p0_p1.md](p0_p1.md)：P0 是正常运行时完成「lead 派活 → worker 执行 → 交结果 → lead 汇总」闭环所必需的功能，并包含看板与审计；P1 是只在异常恢复、运维、升级或可选形态下才用到的功能。P0 不得依赖任何 P1 能力。

| 能力 / 机制 | 对应章节或接口 | P0 说明 |
| --- | --- | --- |
| 启动装载与模板索引 | 5.9 启动步骤 1–2、4、4.6 | 读配置、校验模板名唯一与必填字段（含 `role` / `spawn` 取值），建立 `state/run/agents` 与 `state/logs` 后进入运行期；只把 `spawn = true` 的模板放进索引，`spawn = false` 的 lead 模板装配层不传、本模块也不索引；P0 跳过步骤 3 的 pid 扫描，孤儿清理见 1.2。 |
| 模板展开与凭据 | 5.4、4.3、4.6 | 按 `AgentTemplate` 展开 argv、workdir 与只含所需键的环境；`${VAR}` 只从宿主环境取值，缺键即 `invalid_argument`；凭据只存在于内存，不落记录、日志、审计与 pid 文件。 |
| 角色与可拉起性 | 5.4、7.1、9.1 | 只接受 `role = worker && spawn = true` 的模板；`role = lead` 或 `spawn = false`（P0 的 lead）一律 `invalid_argument`，不占位、不拉起；`AgentDescriptor` 的 `role` 与 `capabilities` 从模板带出，角色一律 `worker`。 |
| `spawn` 拉起、占位与登记 | 7.1、8.1、9.1 | 锁内先占位防并发 `fork`，以独立进程组拉起，`registry.register` 成功后返回 `ProcessInfo(ready)`；任何失败都回滚进程组、管道与占位记录。 |
| `stop` 停止与回收 | 7.2、8.2 | 置 `stop_requested` 后对进程组发 `SIGTERM`，超过 `stop_grace_s` 升级 `SIGKILL`，同步等到回收与两次退出上报；重复 `stop` 共享同一次终止过程。 |
| `status` 单条快照 | 7.3、8.3 | 只读 `records` 返回不可变 `ProcessInfo`，不存在返回 `None`；看板与 CLI 用它读 pid、启动时间、退出码与重启次数。 |
| `on_exit` 退出收尾 | 7.4、8.4、9.2 | 唯一退出写入口；归一化退出码并置 `exited` / `failed`，按 `cleanup → mark_offline → release_agent` 收尾，每代只处理一次；P0 的重启判定恒为「不重启」。 |
| `channel` 通道暴露 | 7.5、4.7 | 只读返回当前代 `AgentChannel`（原始二进制 stdin/stdout、generation、workdir、started_at）；未 `ready` 或不存在返回 `None`，句柄仍归本模块。 |
| `list_status` 全量快照 | 7.6 | 一次返回全部 `ProcessInfo`，按 `agent_id` 升序；与 `status` 共用 `state_lock`，供看板避免逐条查询。 |
| 进程内记录与生命周期 | 5.1 | 一张 `records` 字典、模板索引与每存活进程一个 stderr 日志；`exited` / `failed` 记录保留到 hub 退出供看板查看；不使用数据库，新 hub 进程的 `records` 为空。 |
| 进程组与信号 | 5.5、5.9、4.1 | `start_new_session=True` 使 `pgid = pid`；停止与关闭一律对进程组 `killpg`，子进程拉起的孙进程随组回收，不用 shell、不按名字杀。 |
| stdio 装配与 stderr 日志 | 5.5、4.4、4.7 | stdin/stdout 保持原始二进制管道并只经 `channel` 交给 ACP；stderr 由监督线程逐字节写入 `state/logs/<agent_id>.log`（目录 `0700`、文件 `0600`），不并进 stdout、不继承 hub 的 stderr。 |
| 登记与离线 | 2、5.3、6.2 | 拉起成功后 `registry.register`，退出或停止后 `registry.mark_offline`；两次调用经事件循环网关，失败只记日志、不改变已落定的进程状态。 |
| 退出释放与正常关闭回收 | 5.3、5.9、6.1 | 退出顺序固定为 `cleanup → mark_offline → release_agent`；`shutdown_all` 对全部存活组先 `SIGTERM` 后 `SIGKILL`，关闭期间不重启、不上报离线、不调 `release_agent`。 |
| 状态机、占位与幂等 | 5.3、6.2 | 所有记录变更在 `state_lock` 内完成；`exit_reported` 保证一次退出只处理一次；停止期间同名 `spawn` 返回 `conflict`。 |
| `spawn` 失败回滚（`abandoned`） | 8.1、5.3 | 登记失败或拉起后遇到 `stop_requested` / `shutting_down` 时标 `abandoned`，杀组、`cleanup`、删占位；回滚退出不写审计、不上报、不重启。 |
| 容量与入参上限 | 5.6、5.8 | `max_processes` 满员返回 `unavailable`，command/args/env_keys/workdir/reason 体积超限返回 `invalid_argument`；这两类判定是 P0 `spawn` 的既有契约（top_design 6.6），随 P0 实现。 |
| 退出码归一化与时间戳 | 5.7 | 信号终止取 `128 + N`，`ProcessInfo.exit_code` 只放归一化值；时间统一 ISO 8601 UTC 毫秒，`updated_at` 单调不减。 |
| 成功变更审计 | 10、5.8 | 成功 `spawn` / 退出 / `stop` 写 `proc.spawn` / `proc.exit` / `proc.stop`，只记 `env_keys` 键名、打码命令与归一化结果；失败由调用方按自己的层写。 |
| 错误映射 | 5.8 | 只用 `invalid_argument`、`not_found`、`conflict`、`unavailable`、`internal`；`stop` 等待超时映射成 `unavailable`，不发明新码。 |
| 线程与网关纪律 | 6.2 | `records` 读写全在 `state_lock`；注册表与调度器调用经 `call_soon_threadsafe` 排回事件循环；锁内不做 `Popen` / `killpg` / 等待 / 写盘。 |

只实现 P0 时本模块的形态：P0 可用模板展开与凭据注入、`spawn`、`stop`、`status`、`list_status`、`channel`、独立进程组与 stdio 装配、stderr 写入当前代日志、`register` / `mark_offline`、成功变更的 `proc.*` 审计与 `shutdown_all` 正常关闭回收，看板经 `status` / `list_status` 读进程表。P0 的 lead 是用户自己的编辑器 / DSH 里的外部 Agent：hub 不拉起、不建会话、不登记，`spawn = false` 的 lead 模板由装配层跳过，进程管理只拉起 `role = worker && spawn = true` 的模板。P0 下异常退出不自动重启：`on_exit` 把记录置 `failed`，`cleanup` 后依次 `mark_offline`、`scheduler.release_agent`，任务由调度器按账本判失败、回队列或改派，不写 pid 文件、不做启动孤儿清理，启动前由运维确保没有上一代残留进程组。P0 的 stderr 只保证写当前代 `<agent_id>.log` 且不混入 stdout，不做按大小轮转、`.1` / `.2` 保留与按代平移，磁盘占用由运维或外部日志收集约束。P0 保留 `max_processes` 与入参体积校验；pid 文件、日志轮转、重启次数与重启登记重试等配额和保留策略只在 P1 生效。

P0 跨模块依赖：`registry.register`、`registry.mark_offline`、`scheduler.release_agent`、`audit_log.emit`（前三个经事件循环网关；`release_agent` 失败只记日志，不阻塞回收）。P0 也依赖调度器以 `spawn` / `stop` / `channel` 的调用方身份驱动本模块，但这是入站调用，不列为出站依赖。

P0 为 P1 预留的边界：`ProcessRecord` 保留 `generation`、`restarts`、`abandoned`、`shutting_down`、`exit_event`，`ManagerConfig` 保留 `max_restarts`、`restart_backoff_s`、`register_retry_max` / `register_retry_s`、`stderr_log_max_bytes` / `stderr_log_keep`，P0 取默认值但不触发；`start_generation`、`open_stdio`、`cleanup` 保留 pid 文件与日志轮转的挂点（`state/run/agents`、`stderr_path`），P0 只让删除分支空转、不写不转；`schedule_restart`、`proc.restart` 事件名、`proc.stop.source = orphan_sweep` 与 `PidStamp` 的 `boot_id` / `argv_hash` 字段在文档与类型里保留，P0 不产生也不消费，P1 填充时不改第 7 节签名与 `ProcessInfo` 字段。

### 1.2 P1 部分：非核心功能

| 能力 / 机制 | 对应章节或接口 | 延后理由与 P0 降级 |
| --- | --- | --- |
| hub 托管 lead（`role = lead && spawn = true`） | 1、5.4、7.1、13.1 | 理由：P0 的 lead 在用户自己的编辑器 / DSH 里运行，hub 不拉起、不建 ACP 会话、不登记；只有 P1 决定托管 lead 并新增用户入口后，才允许 `role = lead && spawn = true` 的模板走 `spawn`。降级：P0 只 spawn worker；装配层过滤 `spawn = false` 的模板，进程管理收到 lead 模板也一律 `invalid_argument`。 |
| 异常退出自动重启与退避 | 5.3、5.9、9.2、4.1、13.1 | 自动重启只在异常恢复时用，只对非主动 `stop`、非关闭、非回滚的退出按 1/2/4 秒退避重启，`max_restarts` 默认 3；P0 不自动重启，`on_exit` 把记录置 `failed` 后经 `release_agent` 交调度器判失败、回队列或改派，P0 只保证进程退出被如实上报，P1 才保证异常退出后的进程级自愈。 |
| 重启后的登记重试与 `proc.restart` 审计 | 4.1、8.4 第 34–38 步、10 | 只在重启路径用：`register_retry_max` / `register_retry_s` 处理重启撞上旧占用的情况，成功后写 `proc.restart`；P0 没有重启路径，这两个配置与事件名只预留不触发，登记只发生一次。 |
| 重启不恢复会话与任务 | 5.3、13.1 | 只在重启路径用：重启只换进程与 `generation`，旧 `SessionId` 作废、任务命运由调度器决定；P0 不重启，不存在「换代后重建会话」的路径。 |
| pid 文件与 `PidStamp` | 5.2、4.5、5.7、8.1 第 20–23 步 | 只在崩溃兜底时用：原子写 `state/run/agents/<agent_id>.pid`（boot_id、pid、pgid、启动时间、argv 摘要）供下次启动校验；P0 不写 pid 文件，`cleanup` 的删除分支为空操作，`spawn` 也没有「pid 文件写失败回滚」的 `unavailable` 分支。 |
| 启动孤儿清理与 pid 五重校验 | 5.9 启动步骤 3、9.3、4.5、10 | 只在崩溃恢复与运维时用：启动时扫 pid 文件，boot_id、pid、pgid、启动时间、argv 摘要全匹配才 `killpg`，并写 `proc.stop(source = orphan_sweep)`；P0 不扫 `state/run/agents`、不杀残留进程组，启动前由运维确保没有上一代进程，P0 只保证正常关闭时同步回收，P1 才保证崩溃后的孤儿清理兜底。 |
| stderr 日志按大小轮转与按代保留 | 5.2、5.5 日志轮转、4.1、5.6、13.2 | 只在日志运维时用：按 `stderr_log_max_bytes`（默认 10 MiB）轮转、保留 `stderr_log_keep`（默认 2）份，每次 `spawn` / 重启把旧日志平移为 `.1` / `.2`；P0 只保证当前代 stderr 写入 `<agent_id>.log` 且不混入 stdout，不做阈值轮转与旧代保留，P0 只保证当前代现场可读，P1 才保证历史现场与磁盘上限。 |
| 资源配额与保留上限 | 4.1、5.6 | 只在运维或重启路径用：`max_restarts`、`register_retry_max`、`stderr_log_max_bytes` / `stderr_log_keep`、pid 文件 4 KiB 这些配额与 P1 机制绑定；P0 只保留 `max_processes` 与入参体积校验（见 1.1），pid、日志、重启相关上限不生效。 |

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| 任务调度器 | `spawn`、`stop`、`channel` | 同步调用 | 点名模板时拉起；取消、改派、任务失败后回收；`spawn` 返回后取通道交给 ACP 建会话。调度器在事件循环上必须用 `asyncio.to_thread` 包一层 `spawn` / `stop`，`stop` 最长阻塞一个宽限期；`channel` 只读，直接在事件循环调用 |
| hub 关闭流程 | `shutdown_all`（内部方法，语义同 `stop`） | 同步调用 | 停机时按记录逐个终止进程组，关闭重启与离线上报 |
| 看板导出 / CLI | `status` | 同步只读 | 进程表要 pid、命令行、启动时间、退出码、重启次数 |
| 监督线程 | `on_exit` | 回调 | 唯一退出入口；`waitpid` 返回后先把退出码归一化再回调 |
| 进程管理 → 注册表 | `register`、`mark_offline` | 单向依赖 | 拉起成功后登记；退出或停止后置离线；这两次调用经装配层注入的线程安全网关排回事件循环执行 |
| 进程管理 → 任务调度器 | `release_agent(agent_id)` | 单向通知 | 退出清理完成后、重启登记前调用，经事件循环线程安全网关；失败只记日志，不阻塞回收 |
| 进程管理 ← ACP 客户端（经调度器转交） | `channel(agent_id)` | 同步只读 | ACP 客户端通过它取得当前代 `AgentChannel`；调度器在 `spawn` 返回后调用并把结果交给 `ensure_session`，`spawn` 的返回值仍只有 `ProcessInfo` |
| 进程管理 → 审计日志 | `emit(AuditRecord)` | 单向投递 | 只在成功变更后投递；入队即返回，失败不回滚 |
| 装配层 → 进程管理 | 启动时传入模板元组与 `ManagerConfig` | 初始化 | 只传 `spawn = true` 的模板（`spawn = false` 的 lead 模板由装配层跳过）；模板运行期不重载；改配置要重启 hub |
| 操作系统 | `fork` / `exec`、管道、信号、`/proc`、文件系统 | 单向 | 进程组与孤儿校验依赖 Linux 的 `/proc` 与进程组语义 |

进程管理自身只依赖六样东西：`domain` 里的纯数据类型、`errors` 的异常类型、注入的注册表网关、注入的调度器网关、注入的审计投递接口、状态目录的文件系统。它**不** import `acp`、`mcp_server`、任务账本或调度器实现，避免形成环；它不认识任务、会话与协议帧，也不知道 Agent 的推理内容。

ACP 客户端不是 `stop` 的调用方：`session/close` 只回收会话，进程由调度器按任务处置后或关闭流程回收；进程管理只通过 `channel(agent_id)` 暴露当前代的 `AgentChannel`，原始管道句柄仍归进程管理，由 `cleanup` 在退出后统一关闭。

## 3. 设计结构

图中的箭头表示数据流，标注的是流过去的数据；返回数据沿原边反向流动，只画一次。分区按 6.6 的四个接口划分——`spawn`、`stop`、`status`、`on_exit` 各一个执行区；**公共的模板展开、管道装配、通道生成、进程拉起、pid 文件、监督线程、信号升级、清理、快照生成与状态锁不分区**，画在区外，被各执行区共用；`templates` 索引、`records` 表、pid 文件与 stderr 日志作为资源也画在区外。

```mermaid
flowchart TB
    SCH["任务调度器<br/>派活 spawn、取消 stop、退出接 release_agent"]
    SHUT["hub 关闭流程<br/>回收全部子进程"]
    VIEW["看板导出 / CLI<br/>读进程快照"]
    ACP["ACP 客户端<br/>取 AgentChannel、写 stdin、读 stdout"]
    SUP["监督线程<br/>waitpid 与 stderr 转发"]
    REG["注册表<br/>register / mark_offline"]
    AUD["审计日志<br/>proc 层留痕"]

    subgraph Z_SPAWN["spawn 执行区"]
        SP["spawn(template, reason, meta)<br/>校验、占位并登记"]
    end
    subgraph Z_STOP["stop 执行区"]
        ST["stop(agent_id, reason, meta)<br/>标记、发信号并等待回收"]
    end
    subgraph Z_STATUS["status 执行区"]
        STAT["status(agent_id)<br/>取进程快照"]
    end
    subgraph Z_EXIT["on_exit 执行区"]
        EX["on_exit(agent_id, exit_code)<br/>归一化、清场、上报离线"]
        RS["schedule_restart(record)<br/>退避后重启"]
    end

    PREP["expand_template(template)<br/>argv、env、workdir 校验"]
    PIPE["open_stdio(agent_id)<br/>管道与 stderr 日志装配"]
    CH["channel(agent_id)<br/>取当前代 AgentChannel"]
    LAUNCH["launch(plan, stdio)<br/>Popen 拉起子进程"]
    STAMP["write_pid_stamp(record)<br/>写 pid、pgid、boot_id、argv 摘要"]
    SG["start_generation(record, plan)<br/>装配并拉起一代进程"]
    TERM["terminate_group(record, signal)<br/>SIGTERM → 宽限 → SIGKILL"]
    WT["wait_reaped(record, timeout)<br/>等 on_exit 置位"]
    CLEAN["cleanup(record)<br/>关管道、删 pid 文件"]
    INFO["to_process_info(record)<br/>生成不可变快照"]
    LOCK["state_lock<br/>记录表串行"]

    TPL["templates 索引<br/>启动时装载"]
    REC["records 表<br/>agent_id → ProcessRecord"]
    RUN["state/run/agents/*.pid"]
    LOGS["state/logs/*.log"]

    SCH -- "AgentTemplate + reason + RequestMeta" --> SP
    SCH -- "AgentId + reason + RequestMeta" --> ST
    SHUT -- "存活 agent_id 列表" --> ST
    SHUT -- "读存活记录" --> REC
    VIEW -- "AgentId" --> STAT
    STAT -- "ProcessInfo 或 None" --> VIEW
    SG -- "StdioPair + workdir + generation" --> CH
    ACP -- "agent_id" --> CH
    CH -- "AgentChannel 或 None" --> ACP
    CH -- "按 agent_id 加锁" --> LOCK
    LOCK -- "记录或 None" --> CH
    SUP -- "退出通知（agent_id + exit_code）" --> EX

    SP -- "template 名" --> TPL
    TPL -- "AgentTemplate 或 None" --> SP
    SP -- "占位记录或更新" --> REC
    REC -- "ProcessRecord" --> SP
    SP -- "按 agent_id 加锁" --> LOCK
    LOCK -- "读同名记录与存活数" --> REC
    LOCK -- "允许 / conflict / unavailable" --> SP
    SP -- "template" --> PREP
    PREP -- "LaunchPlan(argv, env, workdir)" --> SP
    SP -- "record + plan" --> SG
    SG -- "agent_id" --> PIPE
    PIPE -- "StdioPair" --> SG
    SG -- "plan + stdio" --> LAUNCH
    LAUNCH -- "Popen(pid, pgid)" --> SG
    SG -- "record" --> STAMP
    STAMP -- "PidStamp" --> RUN
    STAMP -- "pid 文件路径" --> SG
    SG -- "record" --> SUP
    SUP -- "stderr 字节" --> LOGS
    SG -- "ProcessInfo(STARTING)" --> SP
    SP -- "AgentDescriptor" --> REG
    REG -- "Ack 或 conflict" --> SP
    SP -- "proc.spawn" --> AUD
    SP -- "record" --> CLEAN
    CLEAN -- "清理完成" --> SP
    SP -- "record + 信号" --> TERM
    TERM -- "进程组已回收" --> SP
    SP -- "ProcessInfo(READY)" --> SCH

    ST -- "按 agent_id 加锁" --> LOCK
    LOCK -- "记录或 not_found" --> ST
    ST -- "record 与信号" --> TERM
    TERM -- "已发信号 / 已回收" --> ST
    ST -- "record" --> WT
    WT -- "已回收或超时" --> ST
    ST -- "proc.stop" --> AUD
    ST -- "Ack" --> SCH
    ST -- "Ack" --> SHUT

    STAT -- "按 agent_id 加锁" --> LOCK
    LOCK -- "读记录" --> REC
    REC -- "ProcessRecord 或 None" --> LOCK
    LOCK -- "记录或 None" --> STAT
    STAT -- "record" --> INFO
    INFO -- "ProcessInfo" --> STAT

    EX -- "更新退出状态" --> REC
    REC -- "更新后的记录" --> EX
    EX -- "record" --> CLEAN
    EX -- "agent_id + reason" --> REG
    REG -- "Ack" --> EX
    EX -- "release_agent(agent_id)" --> SCH
    EX -- "proc.exit" --> AUD
    EX -- "record" --> RS
    RS -- "template" --> PREP
    PREP -- "LaunchPlan" --> RS
    RS -- "record + plan" --> SG
    SG -- "ProcessInfo(STARTING)" --> RS
    RS -- "AgentDescriptor" --> REG
    REG -- "Ack 或 conflict" --> RS
    RS -- "proc.restart" --> AUD
    CLEAN -- "删除 pid 文件" --> RUN
    PIPE -- "轮转旧日志" --> LOGS
```

说明：`wait_reaped` 等的是 `on_exit` 在退出路径上置位的 `exit_event`，两者之间是「等待」而不是数据传递，所以结构图不画 `WT` 与 `EX` 的连线；这条等待关系在 8.2 与 8.4 的时序里体现。

函数清单：

| 函数 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `spawn` | 校验模板与容量，占位、拉起、登记并返回快照 | `AgentTemplate`、`reason`、`RequestMeta` | `ProcessInfo` |
| `stop` | 标记停止、发信号、等回收并审计 | `AgentId`、`reason`、`RequestMeta` | `Ack` |
| `status` | 按名字取不可变快照 | `AgentId` | `ProcessInfo \| None` |
| `channel` | 按名字取当前代通道（只读，不产生副作用） | `AgentId` | `AgentChannel \| None` |
| `on_exit` | 归一化退出、清场、上报离线并决策重启 | `AgentId`、`exit_code` | `None` |
| `expand_template` | 把模板展开成 argv、环境与工作目录 | `AgentTemplate` | `LaunchPlan` |
| `open_stdio` | 建 stdin/stdout 管道与 stderr 日志文件 | `AgentId` | `StdioPair` |
| `launch` | 用 `Popen` 在独立进程组里启动子进程 | `LaunchPlan`、`StdioPair` | `Popen` |
| `write_pid_stamp` | 原子写 pid 文件 | `ProcessRecord`（已填 pid/pgid）、`Popen` | pid 文件路径 |
| `start_generation` | 组合 `open_stdio` / `launch` / `write_pid_stamp` / 监督线程 | `ProcessRecord`、`LaunchPlan` | `ProcessInfo(STARTING)` |
| `terminate_group` | 对进程组发信号并按宽限升级 | `ProcessRecord`、信号、宽限秒数 | 已发信号 / 已回收 |
| `wait_reaped` | 等 `on_exit` 把回收事件置位 | `ProcessRecord`、超时秒数 | 已回收 / 超时 |
| `cleanup` | 关管道、删 pid 文件、释放进程组句柄 | `ProcessRecord` | 清理完成 |
| `to_process_info` | 内部记录转对外快照 | `ProcessRecord` | `ProcessInfo` |
| `schedule_restart` | 判定条件、退避、重新拉起并登记 | `ProcessRecord` | 已重启 / 不重启 |
| `LOCK` | 保护 `records` 表与并发占位 | — | — |

调用规则（设计约束）：

- **所有改变记录的操作都在 `state_lock` 内完成**，但锁内只做内存读写，不 `fork`、不等待进程、不调注册表、不写磁盘日志；阻塞动作一律在锁外做。
- **占位唯一**：`spawn` 先在锁内确认同名无存活记录并写入 `STARTING` 占位，第二个并发 `spawn` 看到占位就返回 `conflict`，不会重复 `fork`。
- **`start_generation` 只拉起、不登记**：它负责管道、进程、pid 文件与监督线程；`register` 由 `spawn` 与 `schedule_restart` 在拉起成功后调用，这样两处共用同一段装配代码，又各自决定登记失败怎么回滚。
- **`cleanup` 幂等**：允许 `on_exit` 与 `spawn` 回滚同时调用；已关闭的管道与已删除的 pid 文件不报错。
- **`channel` 只读**：只读 `records` 并返回已经构造好的 `AgentChannel`；不创建、不关闭、不登记、不写审计，也不改 `updated_at`。记录不存在或未 `ready` 返回 `None`，调用方不得关闭 `stdin` / `stdout`。
- **`on_exit` 是退出状态的唯一写入口**，`stop` 只写 `stop_requested`，不把记录改成 `exited`；进程真的被回收并由监督线程回调后才改状态。
- **审计只报成功变更**：`spawn` 在登记成功后写 `proc.spawn`，退出在状态落定后写 `proc.exit`，`stop` 在进程被回收后写 `proc.stop`，重启在登记成功后写 `proc.restart`；失败由调用方按自己的层写。

## 4. 运行时的数据结构

### 4.1 ManagerConfig

进程管理的配置与默认值；来自 `configs/agents.toml` 新增的 `[process]` 段（缺口见 12.4），未配置时取默认值。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `max_processes` | `int` | 同时存活进程数上限 | `32` |
| `max_restarts` | `int` | 单代自动重启次数上限 | `3` |
| `restart_backoff_s` | `tuple[int, ...]` | 每次重启前的等待秒数，取第 n 次 | `(1, 2, 4)` |
| `stop_grace_s` | `int` | `SIGTERM` 后等待自行退出的秒数 | `5` |
| `kill_wait_s` | `int` | `SIGKILL` 后等待回收的秒数 | `2` |
| `register_retry_max` | `int` | 重启后 `register` 冲突的重试次数 | `5` |
| `register_retry_s` | `int` | 登记重试间隔秒数 | `1` |
| `stderr_log_max_bytes` | `int` | 单个 stderr 日志轮转阈值 | `10485760` |
| `stderr_log_keep` | `int` | 保留的轮转文件个数 | `2` |
| `shutdown_grace_s` | `int` | 关闭流程对整组进程的宽限秒数 | `2` |
| `env_base_keys` | `tuple[str, ...]` | 无条件透传的宿主环境键 | `("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME")` |

### 4.2 ProcessRecord

进程管理内部的一行，可变，按 `agent_id` 唯一；对外只通过 `to_process_info` 露出快照。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 主键，实例名，格式 `模板名#n` | 无 |
| `template` | `AgentTemplate` | 拉起它的模板，重启时直接复用它 | 无 |
| `state` | `ProcessState` | `starting` / `ready` / `exited` / `failed` | `ProcessState.STARTING` |
| `generation` | `int` | 第几代进程，从 1 开始，重启加一 | `1` |
| `channel` | `AgentChannel \| None` | 当前代通道；`start_generation` 构造，`cleanup` 后置 `None` | `None` |
| `pid` | `int \| None` | 当前代进程号；未拉起或已回收为 `None` | `None` |
| `pgid` | `int \| None` | 当前代进程组号，等于 `pid` | `None` |
| `started_at` | `Timestamp \| None` | 当前代进程启动时间 | `None` |
| `exit_code` | `int \| None` | 最近一代归一化后的退出码 | `None` |
| `restarts` | `int` | 本代生命周期内的自动重启次数 | `0` |
| `stop_requested` | `bool` | 是否收到主动停止，阻止重启 | `False` |
| `abandoned` | `bool` | 拉起后登记失败、正在回滚，退出时不写审计与离线 | `False` |
| `shutting_down` | `bool` | hub 正在关闭，退出时不重启、不上报离线 | `False` |
| `stop_reason` | `str \| None` | 停止原因，进审计 | `None` |
| `stop_trace` | `TraceId \| None` | 最近一次主动停止的追踪号，退出审计沿用它 | `None` |
| `exit_reported` | `bool` | 本代 `on_exit` 是否已处理，防止重复 | `False` |
| `spawn_trace` | `TraceId` | 本代拉起的追踪号，退出审计沿用；重启时换成新号 | 无 |
| `exit_event` | `threading.Event` | `on_exit` 处理完置位，`stop` 等它 | `Event()` |
| `last_reason` | `str \| None` | 最近一次退出或停止原因，只进日志与审计 | `None` |
| `updated_at` | `Timestamp` | 最近一次变更时间 | 无 |

### 4.3 LaunchPlan

模板展开后的启动计划；`env` 含凭据值，只存在于内存，`launch` 返回后即丢弃。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 目标在册名，等于模板名 | 无 |
| `argv` | `tuple[str, ...]` | `(command, *args)`，不经 shell | 无 |
| `env` | `dict[str, str]` | 实际传给子进程的环境，含基础键与 `env_keys` 的值 | `{}` |
| `env_keys` | `tuple[str, ...]` | 注入的键名，写审计与日志用 | `()` |
| `workdir` | `str` | 已解析成绝对路径的工作目录 | 无 |
| `command_display` | `str` | 打码后的命令行，进 `ProcessInfo.command` 与日志 | 无 |
| `stderr_path` | `str` | 本代 stderr 日志路径 | 无 |

### 4.4 StdioPair

子进程三个标准流的装配结果；进程管理只持有、不消费 stdin/stdout。`stdin` / `stdout` 是构造 `AgentChannel` 的原料，不直接对外。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `stdin` | `IO[bytes]` | 子进程标准输入写端，构造进 `AgentChannel.stdin` | 无 |
| `stdout` | `IO[bytes]` | 子进程标准输出读端，构造进 `AgentChannel.stdout` | 无 |
| `stderr` | `IO[bytes]` | 子进程标准错误读端，只交给监督线程 | 无 |
| `stderr_path` | `str` | 日志文件路径 | 无 |

### 4.5 PidStamp

pid 文件的内容，用于崩溃后只回收自己的进程组。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 记录名 | 无 |
| `pid` | `int` | 子进程号 | 无 |
| `pgid` | `int` | 进程组号，应等于 `pid` | 无 |
| `boot_id` | `str` | 宿主本次启动的 UUID，来自 `/proc/sys/kernel/random/boot_id` | 无 |
| `started_at` | `Timestamp` | 进程启动时间 | 无 |
| `argv_hash` | `Sha256` | `/proc/<pid>/cmdline` 规范化后的摘要，校验身份用 | 无 |
| `workdir` | `str` | 工作目录，排障用 | 无 |

### 4.6 TemplateIndex

启动时装载的模板索引，运行期只读。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `by_name` | `dict[TemplateName, AgentTemplate]` | 只收 `role = worker && spawn = true` 的模板，按模板名查；`spawn` 校验模板存在性与可拉起性用 | `{}` |

装配层不传 `spawn = false` 的 lead 模板，本模块启动装载也只把 `role = worker && spawn = true` 的模板放进 `by_name`，两条路结果一致；注册表侧的目录保留 lead 模板是为了给 `register` 一个明确的拒绝理由（见 [registry.md](registry.md) 4.3）。`AgentTemplate` 的 `role` / `spawn` / `capabilities` 字段见 top_design 5.4，`capabilities` 不参与 argv 展开，只随 `AgentDescriptor` 登记。

### 4.7 AgentChannel

当前代进程的通道，由进程管理构造并持有，只通过 `channel(agent_id)` 交给调用方；这不是 `ProcessInfo` 的字段，也不随 `spawn` 返回。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 通道属于哪个 Agent | 无 |
| `stdin` | `BinaryIO` | 子进程标准输入的原始二进制写端；ACP 用 `loop.connect_write_pipe` 包装成 `StreamWriter` | 无 |
| `stdout` | `BinaryIO` | 子进程标准输出的原始二进制读端；ACP 用 `loop.connect_read_pipe` 包装成 `StreamReader` | 无 |
| `generation` | `str` | 代际标识，建议 `{pid}-{started_at}`，由本代 pid 与启动时间派生；与 `ProcessRecord.generation`（第几代）对应，重启即换代 | 无 |
| `workdir` | `str` | 本代工作目录，来自 `LaunchPlan.workdir` | 无 |
| `started_at` | `Timestamp` | 本代进程启动时间 | 无 |

- **构造**：`start_generation` 用 `StdioPair` 的 `stdin` / `stdout`、`LaunchPlan.workdir` 与本代 `generation` 标识（建议 `{pid}-{started_at}`）构造，存进 `ProcessRecord.channel`；新一代覆盖旧通道，`cleanup` 后置 `None`。
- **所有权**：`stdin` / `stdout` 是 `Popen` 的原始管道，句柄归进程管理所有；调用方只读、只包装，不得 `close`，回收由 `cleanup` 统一做。
- **生命周期**：随记录，`generation` 变化即失效；只有记录处于 `ready` 时 `channel()` 才返回它，`starting` / 退出 / 回滚都返回 `None`。

### 4.8 对外类型

`AgentTemplate`、`ProcessInfo`、`ProcessState`、`RequestMeta` 沿用 [top_design.md](../top_design.md) 3–5，不重复字段。本组件只负责三条生成规则：

- `ProcessInfo.command` 是打码后的 `command_display`：`argv` 里形如 `--token=…`、`--api-key=…`、`*_KEY=…` 的参数替换成 `<redacted>`，其余原样；不做 shell 引号还原。
- `ProcessInfo.state` 只在 `starting` / `ready` / `exited` / `failed` 里取；主动停止成功后为 `exited`，未 stop 的退出为 `failed`。
- `ProcessInfo.restarts` 是本代计数，显式 `spawn` 从 0 开始，自动重启加一；`exit_code` 在未退出时为 `None`，退出后为归一化值。
- `AgentDescriptor` 由 `spawn` 在登记前构造：`role` 与 `capabilities` 取自模板（`role` 一律 `worker`），`template` 写模板名，`state = idle`、`current_task = None`，`pid` / `started_at` 取当前代；注册表侧 `role` 必须是 `worker`（见 8.1 第 27 步）。

## 5. 契约

### 5.1 存储形态与生命周期

- **形态**：进程内一张 `records` 字典（`agent_id → ProcessRecord`）、一个模板索引、每个存活进程一个 pid 文件与一个 stderr 日志文件。没有 SQLite、没有数据库表。
- **为什么不落库**：pid、管道与进程组都是「进程活着才成立」的事实，落库只会在重启后留下过期行；需要留痕的启停事实由审计日志负责。
- **生命周期**：hub 启动 → 装载模板、扫 pid 文件做孤儿清理 → 运行期 `spawn` / `stop` / `on_exit` / `status` / `channel` → hub 关闭时 `shutdown_all` 回收全部进程组 → 记录随进程消失。
- **记录不删除**：`exited` / `failed` 记录保留到 hub 退出，让看板能看到「最后怎么退的」；显式 `spawn` 同名时替换记录并开启新一代，不新增第二行。只有 `spawn` 回滚会删除占位记录，因为那一代从未成功对外可见。
- **重启语义**：新 hub 进程里 `records` 为空。旧进程组若还活着，由 5.9 的孤儿清理回收；任务从账本恢复，注册表重新登记，Agent 由调度器重新 `spawn`。

### 5.2 目录、文件与权限

| 路径 | 内容 | 权限 | 说明 |
| --- | --- | --- | --- |
| `state/run/agents/<agent_id>.pid` | `PidStamp` 的 JSON，一行 | 文件 `0600`、目录 `0700` | 拉起成功后原子写；正常退出删除；崩溃后由启动清理消费 |
| `state/logs/<agent_id>.log` | 当前代 stderr 原始字节 | 文件 `0600`、目录 `0700` | 不解析、不改编码、不加 hub 日志前缀 |
| `state/logs/<agent_id>.log.1` … `.2` | 轮转后的上一代日志 | 同上 | 最多保留 `stderr_log_keep` 份，更旧的删除 |

- 状态目录默认在仓库外（与看板一致），由装配层传入；文件不进仓库，`.gitignore` 的 `logs/` 已覆盖日志目录。
- pid 文件用「写临时文件 + `rename`」原子替换，避免崩溃留下半行 JSON；读侧遇到解析失败按陈旧文件处理，不杀进程。
- 日志含 Agent 的工具输出与错误栈，按敏感数据处理：不进审计、不进任务正文、不打印到 hub 的标准错误。

### 5.3 状态机与硬约束

允许的迁移：

| 当前 | 动作 | 下一 | 触发者 | 说明 |
| --- | --- | --- | --- | --- |
| 无记录 | `spawn` 占位 | `starting` | 任务调度器 | 写占位并记录 `spawn_trace`，`pid = None` |
| `starting` | 拉起并登记成功 | `ready` | `spawn` | 写 pid、pgid、`started_at`，`restarts = 0` |
| `starting` | 拉起或登记失败 | `failed` | `spawn` | 正常情况回滚并删占位；若进程无法回收则保留 `failed` 记录 |
| `starting` | `stop` 请求 | `starting`（带 `stop_requested`） | 调度器 / 关闭流程 | 等 pid 出来后按 5.5 终止 |
| `ready` | 主动 `stop` 后退出 | `exited` | `stop` + `on_exit` | 记 `exit_code`，不重启 |
| `ready` | 未 `stop` 退出 | `failed` | `on_exit` | 即使退出码为 0 也按异常处理，进入重启判定 |
| `ready` | 自动重启开始 | `starting` | `schedule_restart` | `generation + 1`、`restarts + 1`，旧 pid 清空 |
| `exited` / `failed` | 显式 `spawn` | `starting` | 任务调度器 | 新一代，`restarts` 清零 |
| `starting` / `ready` | `stop` 期间新的 `spawn` | 拒绝 `conflict` | — | 等停止完成或改用别的 `agent_id` |

硬约束：

- **一个 `agent_id` 一个存活进程组**：同名记录处于 `starting` 或 `ready` 时，`spawn` 一律 `conflict`；`failed` 但 `pid` 非空（上次没能回收）也按仍有进程处理，先 `stop` 再重建。同一 `(agent_id, meta.trace_id)` 的并发重试也返回 `conflict` 而不是「返回已有进程」，因为第一次拉起的就绪与否调用方无法从这次返回里判断。
- **只有 `on_exit` 能把记录改成 `exited` / `failed`**：`stop` 只写标记；拉起失败由 `spawn` 写 `failed` 或删占位。
- **重启不复活会话**：重启只换进程，`generation` 加一；旧 `SessionId` 作废，ACP 客户端要在新进程上重新建会话，任务是否回队列由调度器决定。
- **停止期间拒绝拉起**：`stop_requested` 或 `shutting_down` 为真时，`spawn` 返回 `conflict` / `unavailable`，避免「刚停一半又拉起」。
- **退出只处理一次**：`exit_reported` 置位后重复的 `on_exit` 直接返回，不重复清理、不重复重启。

**退出与重启的调用顺序**（设计约束）：

1. `cleanup`：关闭管道、删除 pid 文件；
2. `registry.mark_offline`：把 Agent 置离线，保留它当时的任务占用；
3. `scheduler.release_agent`：由调度器释放占用并按账本状态处置任务（回队列、判失败或取消）；
4. 重启判定；
5. 若需要重启，`register` 新一代，再置 `ready`。

顺序不能交换：`release_agent` 必须先于同名 `register`，否则注册表会因残留的 `current_task` 返回 `conflict`。`release_agent` 是调度器的同步入口，必须在事件循环线程执行；`on_exit` 在监督线程上，经装配层注入的线程安全网关用 `call_soon_threadsafe` 投递，进程管理不在监督线程里写账本。调用失败只记应用日志、不重试、不阻塞回收，也不改变已经落定的进程状态。`abandoned`（从未登记）与 `shutting_down` 两条路径跳过第 2–3 步。

### 5.4 模板展开与凭据

`expand_template` 只接受 `role = worker && spawn = true` 的模板：`role = lead` 或 `spawn = false`（P0 的 lead）由装配层跳过、不会调用到这里；即使被传入也返回 `invalid_argument`，不分配 `agent_id`、不展开 argv、不占位。模板的 `capabilities` 不参与 argv 展开，原样带进 `AgentDescriptor`（见 8.1 第 27 步），上限见 5.6。

一次 `expand_template` 做五件事：

1. **分配 `agent_id`**：调用方传入则用传入值；为空时依次尝试 `template.name#1`、`#2`……直到找到没有存活实例的名字。一个模板可以有多个实例，实例共享模板配置。
2. **展开 argv**：`argv = (template.command, *template.args)`，不经过 shell，不做变量替换、通配符展开与引号解析。`command` 必须是 PATH 里可解析的程序名或绝对路径，拉起前用宿主 PATH 校验可执行；`args` 逐项原样传入。含 `\0`、`\n`、`\r` 的参数返回 `invalid_argument`，防止日志与审计被换行注入。
3. **解析工作目录**：相对路径按 hub 启动目录解析成绝对路径；必须是已存在的目录，不自动创建；不存在或不可进入返回 `invalid_argument`。
4. **装配环境**：从 `ManagerConfig.env_base_keys` 取宿主环境的基础键，再逐个取 `template.env_keys`。键名必须匹配 `^[A-Za-z_][A-Za-z0-9_]*$`，重复键去重；值若是 `${VAR}` 形式就从宿主环境取，宿主没有该变量就返回 `invalid_argument` 并点名；P0 只接受 `${VAR}`，字面值在装配层 `build` 时拒绝（P1 再支持固定环境值）。空字符串是合法值，与「不存在」区分。
5. **生成打码命令行**：`command_display` 由 `argv` 拼接，对疑似凭据的参数打码；`LaunchPlan.env` 的值不进入任何字符串表示。

凭据规则：

- 值只在 `LaunchPlan.env` 与 `Popen(env=...)` 之间存在；`launch` 返回后进程管理不再持有 `LaunchPlan`。
- 不写 `records`、不写 pid 文件、不写 stderr 日志、不写审计、不写 `ProcessInfo.command`。
- 日志与审计只出现 `env_keys` 的**键名**，这样能看出「用了哪份凭据」但看不出值。
- 配置里 `env = { KEY = "${KEY}" }` 的写法由装配层映射成 `env_keys = ("KEY",)`；P0 只接受 `${VAR}`，字面值（如 `DSH_ACP_LOG_LEVEL = "info"`）在装配层 `build` 时拒绝，P1 才支持固定环境值；审计与日志只记键名、不记值。凭据类变量必须用 `${VAR}` 从宿主环境取，不允许在配置里写明文。

### 5.5 进程组、stdio 与日志

**进程组**：

- `Popen(start_new_session=True)` 让子进程在 `fork` 后调用 `setsid`，成为新会话首进程，进程组号 `pgid = pid`；hub 不在这个组里。
- 停止与清理一律对**进程组**发信号（`killpg`），不只杀 `pid`，这样 Agent 自己拉起的工具进程随组回收，对应 [spec.md](../spec.md) 的「孤儿进程：进程组管理，退出时统一回收」。
- 不使用 shell、不把 hub 放进同一进程组、不对 `-1` 或按名字 `pkill`，避免误伤。

**stdio 分配**：

| 流 | 去向 | 规则 |
| --- | --- | --- |
| stdin | `AgentChannel.stdin` | 原始二进制写端；ACP 客户端用 `loop.connect_write_pipe` 包装后写，进程管理不写，避免抢写 |
| stdout | `AgentChannel.stdout` | 原始二进制读端；ACP 客户端用 `loop.connect_read_pipe` 包装后读，一行一条 JSON-RPC 帧；进程管理不读、不解析、不落日志，避免拆坏帧 |
| stderr | 监督线程 → `state/logs/<agent_id>.log` | 原始字节；不继承 hub 的 stderr，不并进 stdout |

- stderr 不并进 stdout 的原因：stdout 是 ACP 的 JSON-RPC 通道，混入人类可读日志会让 ACP 客户端解析失败。
- stderr 不继承 hub 的原因：hub 的 stderr 是运维日志，混入 Agent 输出会污染告警与审计兜底文件。
- 管道是阻塞的：ACP 客户端读得慢时子进程会阻塞在写 stdout，这是协议层背压，不在进程管理里加缓冲或丢弃。
- 原始管道句柄归进程管理所有：ACP 客户端的 `close` 只释放自己包装出的 `StreamReader` / `StreamWriter`，不关闭底层 fd；`cleanup` 在退出或回滚时统一关闭，重复关闭不报错。

**日志轮转**：

- 每次 `spawn` / 重启开启新一代日志：当前文件非空时把 `.1` 挪到 `.2`、当前文件挪到 `.1`，再打开新的 `state/logs/<agent_id>.log`；保留 `stderr_log_keep` 份。
- 运行中由监督线程按累计字节数轮转：达到 `stderr_log_max_bytes`（默认 10 MiB）就关闭、平移、重新打开；轮转在监督线程内完成，不阻塞事件循环。
- 不做按日切分、不做压缩、不解析行；一个进程持续刷日志时最多占 `(keep + 1) × max_bytes`，超出部分由保留策略丢弃最旧文件。

### 5.6 配额与边界

| 字段 / 资源 | 上限 | 超限行为 |
| --- | --- | --- |
| 同时存活进程数 | `max_processes`（默认 32） | `spawn` 返回 `unavailable`，不排等待队列 |
| `command` | 4096 B | `invalid_argument` |
| 单个 `args` 元素 | 4 KiB | `invalid_argument` |
| `args` 数量 | 32 | `invalid_argument` |
| `env_keys` 数量 | 32；每个键名 128 B | `invalid_argument` |
| 模板 `capabilities` | 16 个标签，每个 1..32 字符（与注册表 5.5 的 Agent 能力上限对齐） | `invalid_argument` |
| `workdir` | 4096 B | `invalid_argument` |
| `reason` | 512 B | `invalid_argument` |
| pid 文件 | 4 KiB | 写失败按 `unavailable` 回滚 |
| 单代 stderr 日志 | 10 MiB 轮转，保留 2 份 | 轮转，最旧文件删除 |
| 自动重启次数 | `max_restarts`（默认 3） | 停止重启，记录置 `failed` |
| 进程回收等待 | `stop_grace_s + kill_wait_s`（默认 7 秒） | 返回 `unavailable`，记录保留，等下次 stop 或启动清理 |
| `mark_offline` / `release_agent` 网关 | 各 2 秒 | 超时只记日志，不影响 `stop` 的 Ack 与回收结果 |

`role` / `spawn` 的取值由装配层装载时校验（`lead` / `worker`、布尔），非法配置不会进入 `TemplateIndex`；本模块对 `role = lead` 或 `spawn = false` 的模板按 5.4 返回 `invalid_argument`。

### 5.7 时间与序列化

- 时间一律 ISO 8601 UTC 毫秒字符串，形如 `2026-12-13T03:24:56.000Z`；`started_at` 取子进程拉起成功后的当前时间，`updated_at` 单调不减。
- `exit_code` 归一化：正常返回码 `C` 取 `C`；被信号 `N` 终止取 `128 + N`（与 shell 惯例一致）；因此 `SIGTERM` 是 `143`、`SIGKILL` 是 `137`。审计里另记原始 `signal` 字段，`ProcessInfo.exit_code` 只放归一化值。
- pid 文件的 JSON 用「键排序、无多余空格、`ensure_ascii=False`」的规范形式；`argv_hash` 基于 `/proc/<pid>/cmdline` 以 `\0` 切分后的 JSON 数组算 `sha256:<hex>`，保证同一命令得到同一摘要。
- 不序列化 `LaunchPlan.env`；`ProcessRecord` 不进文件；`ProcessInfo` 按 top_design 的字段类型直接构造，不额外加字段。

### 5.8 错误映射

进程管理只返回 top_design 第 8 节已定义的错误码，不发明新码。

| 错误码 | 触发点 | 调用方该怎么做 |
| --- | --- | --- |
| `invalid_argument` | 模板字段非法、模板不在目录、`workdir` 不存在、`env_keys` 缺失、argv 含控制字符、配额超限、`reason` 超长 | 修配置或宿主环境后重试；不要用同参数循环重试 |
| `not_found` | `stop` 的 `agent_id` 没有记录 | 拉 `agent.list` 或看板刷新；不要重试同一个名字 |
| `conflict` | 同名进程存活或 `starting`；停止进行中又 `spawn`；拉起后 `register` 冲突 | 等对方退出或改派；不要循环重试 |
| `unavailable` | 存活数达上限；`fork` / 管道 / pid 文件写失败；`SIGKILL` 后仍未回收；hub 正在关闭 | 退避后再试，或改派；关闭期间不重试 |
| `internal` | 未预期异常 | 带 `trace_id` 报给 lead，查 hub 日志 |

没有 `timeout` 与 `denied`：`stop` 的等待超时映射成 `unavailable`，因为它意味着进程可能还活着；进程管理不认证、不鉴权，调用方是进程内固定部件，越权调用属于代码缺陷（见 6.1）。

### 5.9 启动、关闭与孤儿清理

**启动顺序**：

1. 读配置、校验模板（名字唯一、数量 ≤ 64、必填字段非空、`role` 与 `spawn` 取值合法）；重复或超限直接报错退出，不带着半套模板服务；只把 `role = worker && spawn = true` 的模板放进索引，`spawn = false` 的 lead 模板由装配层跳过。
2. 建 `state/run/agents` 与 `state/logs`，权限 `0700`。
3. **扫孤儿**：遍历 `state/run/agents/*.pid`，按下表校验；只对确属自己的进程组发信号，处理完删除 pid 文件。
4. 建空 `records`，进入运行期，开始接受 `spawn`；此时注册表还是空的，由后续 `spawn` 逐个登记。lead 不 spawn、不建记录，也不会被调度器点名拉起。

| 校验项 | 不匹配时 |
| --- | --- |
| 文件能解析成 `PidStamp` | 删除文件，不杀 |
| `boot_id` 等于当前 `/proc/sys/kernel/random/boot_id` | 跨重启的陈旧文件，删除，不杀 |
| `/proc/<pid>` 存在，且其 `pgid` 等于记录值 | 进程已不在或组号不符，删除，不杀 |
| `/proc/<pid>/stat` 的启动时间与记录一致 | pid 已被复用，删除，不杀 |
| `/proc/<pid>/cmdline` 的摘要等于 `argv_hash` | 同名不同命令，删除，不杀 |
| 以上全部匹配 | 判定为上一代 hub 的进程组：`killpg(SIGTERM)`，`shutdown_grace_s` 后 `killpg(SIGKILL)`，写一条 `proc.stop(source=orphan_sweep)` |

- **为什么用 pid 文件而不是扫全进程**：只处理自己写过的记录，范围确定；五重校验（boot_id、pid、pgid、启动时间、argv 摘要）把 pid 复用与「别的 hub 实例」挡在外面。
- **为什么不按名字杀**：`npx`、`node` 这类进程名在机器上很常见，按名字匹配会误杀；pid 文件里没有记录的一律不碰。
- **崩溃恢复**：hub 崩溃时子进程的 stdio 关闭，通常自行退出；少数卡住的进程组由下次启动清理。清理发生在接受新 `spawn` 之前，避免同一 `agent_id` 出现两个进程组。

**关闭顺序**：

1. 置全局 `shutting_down`，之后的 `spawn` 一律 `unavailable`。
2. 对全部存活记录置 `shutting_down`、`stop_requested`，并发对进程组发 `SIGTERM`；等 `shutdown_grace_s`。
3. 未退出的升级 `SIGKILL`，等 `kill_wait_s`；仍未回收的只记日志，不无限等待。
4. 监督线程的 `on_exit` 在关闭期间只做 `cleanup` 与状态落定，**不重启、不调 `mark_offline`、不调 `release_agent`**（注册表与调度器随 hub 一起消失，写离线与释放都没有意义，口径与注册表 design 的关闭节一致）；`proc.stop` 审计尽力投递，投递失败不阻塞退出。
5. 进程管理不 flush 审计；审计的 flush 由 hub 入口在进程管理关闭之后统一做。

## 6. 身份与权限

### 6.1 允许的调用方

进程管理不认证、不鉴权，只信任进程内调用方；它靠调用方向表与状态判定守住数据约束，不暴露成 MCP 工具、不开 HTTP、不接受 Agent 直接调用。

| 调用方 | 可调接口 | 说明 |
| --- | --- | --- |
| 任务调度器 | `spawn`、`stop`、`channel` | 只有它能决定「按哪个模板新建」与「何时回收」；`spawn` 返回后取通道交给 ACP 建会话；派活前的四项校验在它 |
| hub 关闭流程 | `shutdown_all` | 停机回收，不经过调度器 |
| 看板导出 / CLI | `status` | 只读快照，不写 |
| ACP 客户端 | `channel` | 只在事件循环线程取当前代通道（只读内存），不调 `stop`、不改记录 |
| 监督线程 | `on_exit` | 唯一退出入口，由本模块自己的线程调用 |
| 注册表 / 调度器 / 审计 | 被调方 | 进程管理只调它们的 `register` / `mark_offline` / `release_agent` / `emit`，它们不反向调进程管理 |

ACP 客户端在上表里只有 `channel` 一项：它不调 `stop`，`session/close` 只回收会话；进程回收由调度器在任务处置后调 `stop`，或由关闭流程统一处理。`channel` 返回的句柄归本模块所有，客户端只读、只包装。

`meta.actor` 只用于写审计，不参与授权；参数里的 `agent_id` 也不可信到可以越过状态判定——所有检查以 `records` 与注册表的实际状态为准。

### 6.2 线程与调用纪律

- **接口可被任意线程调用**：`spawn` / `stop` 常由调度器在工作线程里调，`status` 由看板线程调，`on_exit` 由监督线程调；`channel` 由调度器或 ACP 客户端在事件循环线程调；`records` 的读写全部在 `state_lock`（`threading.RLock`）内完成。
- **`channel` 只读**：内部只持 `state_lock` 读一行并返回已经构造好的 `AgentChannel`，不 `Popen`、不 `waitpid`、不关句柄、不写审计；记录不存在或未 `ready` 返回 `None`，不抛业务错误。返回的 `stdin` / `stdout` 归进程管理所有，调用方只包装、不关闭。
- **锁内不做阻塞动作**：不在持锁时 `Popen`、`waitpid`、`killpg`、写日志，或调注册表与调度器；先占位/改标记，释放锁，再做阻塞动作，最后回锁更新。这样 `status` 不会被一次 `stop` 卡住 7 秒。
- **阻塞边界**：`spawn` 阻塞到 `Popen` 返回与 `register` 结果返回（网关超时 2 秒）；`stop` 最长阻塞 `stop_grace_s + kill_wait_s`，再加 `mark_offline` 与 `release_agent` 的网关等待（各上限 2 秒）；`status` 只读内存，毫秒级；`on_exit` 不阻塞在任务上，但重启路径会按退避 `sleep`，只占用监督线程。
- **重入**：`on_exit` 内部不再调 `stop` / `spawn` 的公开入口，重启走内部 `start_generation`，避免在退出处理里再等一次退出；`cleanup` 与 `terminate_group` 幂等，允许回滚路径与退出路径重复调用。
- **注册表与调度器调用必须回事件循环**：两者都要求只在事件循环线程上执行（见注册表 design 6.2 与调度器 design 7.6），进程管理经装配层注入的网关用 `loop.call_soon_threadsafe` 投递并等待结果，等待期间不持 `state_lock`；`release_agent` 的网关超时或异常只记日志，进程照常回收，调度器侧的任务处置由它自己按账本补偿。
- **审计投递不阻塞**：`emit` 入队即返回；队列满时按审计自己的背压策略阻塞生产者，进程管理接受这一点，但不因审计失败回滚状态。
- **不 sleep 在锁内、不在事件循环上 sleep**：退避与宽限等待都发生在监督线程或调用线程，事件循环只被 `asyncio.to_thread` 的包装短暂占用。

## 7. 接口规格

约定：`meta` 是 top_design 5.3 的 `RequestMeta`；`spawn` 与 `stop` 用它写审计，`status` 只读不加 `meta`。`agent_id` 是实例名：实例名统一为 `template.name#n`（`#1`、`#2`…）；`spawn` 可由调用方显式指定，为空时进程管理分配。

### 7.1 spawn

```python
spawn(template: AgentTemplate, reason: str, meta: RequestMeta,
      agent_id: AgentId | None = None) -> ProcessInfo
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `template` | `AgentTemplate` | 要拉起的模板，字段见 top_design 5.4；`name` 是预设名；必须 `role = worker && spawn = true` | 无 |
| `agent_id` | `AgentId \| None` | 实例名，格式 `template.name#n`；空时由进程管理分配 | `None` |
| `reason` | `str` | 为什么拉起，≤ 512 B，进审计与 `last_reason` | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方；`actor` 通常是 `scheduler` | 无 |

- 返回：`ProcessInfo`，`state = ready`、`pid` / `started_at` 已填、`restarts = 0`、`exit_code = None`；`command` 是打码后的命令行。返回发生在内部完成 `register` 之后：调用方拿到 `ready` 时，同一次调用链里紧接着就能用 `channel(agent_id)` 取到 `AgentChannel` 去建会话，没有 `starting` 返回值，也没有等注册的轮询。
- 错误：`invalid_argument`（模板字段非法、模板不在目录、模板 `role = lead` 或 `spawn = false`、`workdir` 不存在、`env_keys` 缺失、argv 含控制字符、配额超限、`reason` 超长）、`conflict`（同名存活、`starting`、停止进行中、登记冲突）、`unavailable`（存活数上限、`fork`/管道/pid 文件失败、hub 关闭、登记网关超时）、`internal`。
- 幂等：**不幂等**。同名进程存活时重复调用返回 `conflict`，不复用、不返回已有快照；调用方要拿现状用 `status`。`spawn` 不按 `client_request_id` 去重，重放会得到 `conflict`，这比悄悄返回一个「可能还没就绪」的进程更安全。
- 备注：先校验模板可拉起性（`role = worker && spawn = true`），不满足直接 `invalid_argument`，不占位；`role = lead` / `spawn = false` 的模板由装配层过滤，不会由调度器发起，但本模块仍要拒绝以防调用方绕过。随后先占位再阻塞；拉起或登记失败会回滚——杀进程组、关管道、删 pid 文件、删占位记录，不留半个进程。登记网关超时也回滚，因为不能让一个未登记的进程继续跑。拉起成功、登记之前如果记录被另一个线程标了 `stop_requested` 或 `shutting_down`，`spawn` 不再登记，直接按回滚处理并返回 `conflict` / `unavailable`。`reason` 是自由文本，调度器可写 `task 42` 之类的线索，但任务号不进结构化字段，进程管理不认识任务。

### 7.2 stop

```python
stop(agent_id: AgentId, reason: str, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 要停止的 Agent，即模板名 | 无 |
| `reason` | `str` | 停止原因，≤ 512 B，进审计与 `last_reason` | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方（任务调度器 / 关闭流程） | 无 |

- 返回：`Ack(ok = true)`，表示进程组已被回收；`forced = true` 的细节写在审计与日志里，不进 `Ack`。`stop` 会等 `on_exit` 完成 `mark_offline` 与 `release_agent` 两次上报后返回，正常情况下是毫秒级，网关异常时各多等一个超时上限（2 秒）。
- 错误：`not_found`（没有记录）、`invalid_argument`（`reason` 为空或超长）、`unavailable`（`SIGKILL` 后仍未回收、hub 关闭中拒绝新的停止）、`internal`。
- 幂等：**是**。记录已是 `exited`，或 `failed` 且 `pid = None` 时返回成功且不写审计、不发信号；`failed` 但 `pid` 非空说明上一代还没回收，仍按存活进程终止。同一时间多个 `stop` 共享同一次终止过程，第二个调用等同一个 `exit_event`，不重复发 `SIGTERM` / `SIGKILL`。
- 备注：`stop` 只写 `stop_requested`、`stop_reason` 与 `stop_trace`，不直接把状态改成 `exited`；状态由 `on_exit` 落定。`starting` 中也能 `stop`：先置标记，等 `spawn` 把 pid 交出来后按同一流程终止；`spawn` 在登记前看到标记会走回滚。若 `spawn` 在回滚里删掉了记录，`wait_reaped` 超时后 `stop` 重读 `records`，记录不存在即按「进程组已被回滚回收」返回成功。`stop` 期间同名 `spawn` 返回 `conflict`。`mark_offline` 由 `on_exit` 调，失败不影响 `stop` 的成功——进程已经死了，返回失败没有补救价值，只记日志与审计参数。

### 7.3 status

```python
status(agent_id: AgentId) -> ProcessInfo | None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 要查的 Agent | 无 |

- 返回：当前记录的快照；不存在返回 `None`，由调用方决定映射成「没有这个 Agent」。
- 错误：`internal`；不因不存在报错。
- 幂等：天然幂等，只读。
- 备注：只读内存，不触碰 `/proc`、不发信号、不读日志；`pid` / `exit_code` 是记录里的值，进程刚好退出时可能略旧，调用方需要精确判断时看返回的 `state`。`stopping` 没有独立状态：停止进行中仍返回 `ready`（或 `starting`），因为 `ProcessState` 没有 `stopping`；调用方要用 `stop` 的返回或看板上的「最近事件」判断（见 12.4）。

### 7.4 on_exit

```python
on_exit(agent_id: AgentId, exit_code: int) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 退出的进程属于哪个 Agent | 无 |
| `exit_code` | `int` | 已归一化的退出码：正常返回码或 `128 + signal` | 无 |

- 返回：`None`；所有失败只进日志与审计参数，不向监督线程抛异常。
- 错误：无；记录不存在（已被回滚删除）时只做一次幂等清理并返回。
- 幂等：**是**。同一代只处理一次：`exit_reported` 已置位、或记录已处于 `exited` / `failed` 时直接返回；重复通知不重复清理、不重复重启、不重复审计。
- 备注：这是监督线程与进程管理之间的回调，不是给调度器的接口；它在监督线程上执行，调注册表与调度器时经网关排回事件循环，不占事件循环。处理顺序固定：读记录并校验 → 归一化并置 `failed`（有 `stop_requested` 时 `exited`）→ 清理 → `mark_offline` → `scheduler.release_agent` → `proc.exit` 审计 → 重启判定。`abandoned`（拉起回滚）与 `shutting_down` 两条路径只清理，不写审计、不上报离线、不调 `release_agent`、不重启。重启失败（拉起失败或登记重试耗尽）在同一次回调里把记录置 `failed`，不再排下一次重试。无论走哪条分支，`exit_event` 都在 `finally` 里置位，`stop` 不会因此等到超时。

### 7.5 channel

```python
channel(agent_id: AgentId) -> AgentChannel | None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 要取通道的 Agent，即模板名 | 无 |

- 返回：当前代的 `AgentChannel`（见 4.7），含 `agent_id`、原始二进制 `stdin` / `stdout`、`generation`、`workdir`、`started_at`；记录不存在，或 `state` 不是 `ready`（`starting` / `exited` / `failed`），返回 `None`。
- 错误：没有业务错误通道；`internal` 只可能来自未预期异常，不存在或未就绪一律返回 `None`。
- 幂等：天然幂等，只读；不改记录、不写审计、不动 `updated_at`。
- 备注：只读内存，最多短暂持 `state_lock`，不触碰 `/proc`、不发信号、不读日志。**不得关闭 `stdin` / `stdout`**：原始句柄归进程管理，由 `cleanup` 统一关闭，调用方只做 `loop.connect_read_pipe` / `loop.connect_write_pipe` 包装。调用方是任务调度器（`spawn` 返回后立即取，转交 `ensure_session`）或 ACP 客户端，两者都在事件循环线程调用；`AgentChannel` 不放进 `ProcessInfo`，避免看板快照携带句柄。

### 7.6 list_status

```python
list_status() -> tuple[ProcessInfo, ...]
```

- 返回：全部 `records` 的 `ProcessInfo` 快照，按 `agent_id` 升序；没有记录时返回空元组。
- 错误：`internal`；不存在不报错。
- 幂等：天然幂等，只读；不改记录、不写审计。
- 备注：给看板一次取全量进程表用，避免对 256 个 Agent 逐个调 `status`；与 `status` 同一把 `state_lock`，快照内一致，跨调用不保证。看板仍可只用 `status`，两者字段完全相同。

## 8. 调用时序

画图与说明的规则：

- 参与者取自「设计结构」里的函数、公共流水线与资源；**参与本次调用的元素一个都不能省**，公共流水线按实际出现画成独立参与者。
- 每张图先写「过程 / 调用方 / 输入 / 输出」，再给有序列表；列表编号与图中 `autonumber` 的编号一一对应，`Note` 不占编号。
- 每一步写清：① 输入来自前面哪一步的产出；② 对输入做了什么；③ 产出什么。第 1 步先把调用方与请求定义清楚。
- 图以成功路径为主；参数非法、同名冲突、停止超时等分支写在 7 与 9，只有任务要求的分支（`spawn` 的登记失败回滚、`stop` 的 `SIGKILL` 升级、`on_exit` 的重启判定）画在图中。

### 8.1 spawn

过程：一次按模板拉起并登记；调用方：任务调度器；输入：`AgentTemplate`、`reason`、`RequestMeta`；输出：`ProcessInfo(ready)`，失败时回滚并返回错误。

```mermaid
sequenceDiagram
    autonumber
    participant SCH as 任务调度器
    participant SP as spawn
    participant TPL as templates 索引
    participant LOCK as state_lock
    participant REC as records 表
    participant PREP as expand_template
    participant SG as start_generation
    participant PIPE as open_stdio
    participant LOGS as state/logs
    participant LAUNCH as launch
    participant STAMP as write_pid_stamp
    participant RUN as state/run
    participant SUP as 监督线程
    participant REG as 注册表
    participant TERM as terminate_group
    participant CLEAN as cleanup
    participant AUD as 审计日志

    SCH->>SP: spawn(template, reason, meta)
    SP->>TPL: 按 template.name 查模板
    TPL-->>SP: AgentTemplate 或 None
    SP->>LOCK: acquire()
    LOCK->>REC: 读同名记录与存活进程数
    REC-->>LOCK: ProcessRecord 或 None、存活数
    LOCK-->>SP: 允许占位 / conflict / unavailable
    SP->>REC: 写 STARTING 占位（generation + 1）
    REC-->>SP: 占位记录
    SP->>PREP: expand_template(template)
    PREP->>PREP: 校验 command/args/workdir、解析 env_keys
    PREP-->>SP: LaunchPlan 或 invalid_argument
    SP->>SG: start_generation(record, plan)
    SG->>PIPE: open_stdio(agent_id)
    PIPE->>LOGS: 轮转旧日志并打开新一代
    LOGS-->>PIPE: stderr 文件句柄
    PIPE-->>SG: StdioPair
    SG->>LAUNCH: launch(plan, stdio)
    LAUNCH-->>SG: Popen(pid, pgid)
    SG->>STAMP: write_pid_stamp(record)
    STAMP->>RUN: 原子写 <agent_id>.pid
    RUN-->>STAMP: 已写入
    STAMP-->>SG: pid 文件路径
    SG->>SUP: start_supervisor(record)
    SUP-->>SG: 线程已启动
    SG-->>SP: ProcessInfo(STARTING)
    SP->>REG: register(AgentDescriptor, meta)
    REG-->>SP: Ack 或 conflict
    alt 登记失败
        SP->>REC: 标记 abandoned
        REC-->>SP: 已标记
        SP->>TERM: terminate_group(record, SIGTERM)
        TERM->>TERM: killpg(pgid, SIGTERM)，超时后 SIGKILL
        TERM-->>SP: 进程组已回收
        SP->>CLEAN: cleanup(record)
        CLEAN->>RUN: 删除 <agent_id>.pid
        RUN-->>CLEAN: 已删除
        CLEAN-->>SP: 管道已关闭
        SP->>REC: 删除占位记录
        REC-->>SP: 已删除
        SP-->>SCH: conflict / unavailable
    else 登记成功
        SP->>REC: 置 READY、写 pid、started_at、restarts = 0
        REC-->>SP: 已更新
        SP->>AUD: emit(proc.spawn)
        SP-->>SCH: ProcessInfo(READY)
    end
```

本图不展开建会话：`spawn` 返回后，调度器在同一次调用链里用 `channel(agent_id)` 取 `AgentChannel`（见 7.5），再交给 ACP 客户端的 `ensure_session`；`AgentChannel` 不随 `spawn` 的返回值传递，也不进 `ProcessInfo`。

1. 任务调度器在 lead 点名模板、且确认没有同模板空闲实例后，把该模板的 `AgentTemplate`（要求 `role = worker && spawn = true`）、原因 `reason`、本次派发的 `RequestMeta` 与可选 `agent_id` 交给 `spawn`；输入是模板对象与调用信息，输出进入模板校验。
2. `spawn` 用 `template.name` 查 `templates` 索引，确认这个模板确实由装配层装载过且可拉起（`role = worker && spawn = true`），而不是调用方随手构造的对象。
3. `templates` 索引返回命中的 `AgentTemplate`，或 `None`；`None` 时 `spawn` 返回 `invalid_argument`，不进入占位；命中的模板 `role = lead` 或 `spawn = false` 时同样返回 `invalid_argument`。
4. `spawn` 调 `state_lock.acquire()`，准备在锁内完成「查重 + 占位」这一原子动作。
5. `state_lock` 在持锁状态下读 `records`：同名记录的 `state`、`stop_requested`，同模板存活实例名与当前全局存活记录数。
6. `records` 返回同名 `ProcessRecord`（或 `None`）、同模板存活实例名与全局存活进程数，供锁内判定。
7. `state_lock` 判定：显式 `agent_id` 已有存活记录或正在停止 → 返回 `conflict`；未指定时按 `template.name#1`、`#2`……选第一个没有存活实例的名字；全局存活数达到 `max_processes` → 返回 `unavailable`；否则允许占位。
8. `spawn` 在锁内用选定的 `agent_id` 写占位记录：`state = starting`、`generation = 旧代 + 1`、`pid = None`、`restarts = 0`、`spawn_trace = meta.trace_id`，清 `stop_requested` / `stop_trace` / `abandoned` / `shutting_down` / `exit_reported`，并释放锁。
9. `records` 确认占位记录已写入，返回这条记录；从这一刻起并发的第二个 `spawn` 会看到它并得到 `conflict`。
10. `spawn` 调 `expand_template`，输入第 3 步确认过的模板，要求输出可直接执行的启动计划。
11. `expand_template` 校验 `command` 可解析、`args` 不含控制字符、`workdir` 是已存在目录；对 `${VAR}` 形式的 `env_keys` 从宿主环境取值，P0 不接受字面值（装配层已拒绝），全部组装进 `LaunchPlan`。
12. `expand_template` 返回 `LaunchPlan`；`command` 不可执行、`workdir` 不存在或任一 `${VAR}` 键在宿主环境缺失时返回 `invalid_argument`（`details` 点名键），`spawn` 删除第 8 步的占位并返回错误。
13. `spawn` 调 `start_generation`，把第 9 步的占位记录与第 12 步的 `LaunchPlan` 交给它，由它完成这一代的管道、进程、pid 文件与监督线程。
14. `start_generation` 调 `open_stdio`，输入 `agent_id`，要求建立三个标准流并准备本代日志文件。
15. `open_stdio` 让 `state/logs` 轮转旧日志（`.1` → `.2`、当前 → `.1`）并打开新的 `<agent_id>.log`，避免新一代覆盖上一代现场。
16. `state/logs` 返回打开的 stderr 文件句柄，供监督线程写入。
17. `open_stdio` 建好 stdin/stdout 管道，返回 `StdioPair`（`stdin`、`stdout`、`stderr`、`stderr_path`）。
18. `start_generation` 调 `launch`，把第 12 步的 `LaunchPlan` 与第 17 步的 `StdioPair` 交给它，要求以独立进程组启动子进程。
19. `launch` 调 `Popen(argv, cwd, env, stdin, stdout, stderr, start_new_session=True)`，返回 `Popen` 句柄；`pid` 与 `pgid` 相等。
20. `start_generation` 先把第 19 步的 pid、pgid 与启动时间写进第 9 步的记录，再调 `write_pid_stamp`，要求写一份可校验的 pid 文件。
21. `write_pid_stamp` 组装 `PidStamp`（含当前 boot_id、启动时间、`/proc/<pid>/cmdline` 的摘要），向 `state/run` 原子写 `<agent_id>.pid`。
22. `state/run` 确认文件已落盘；写失败时这一代按拉起失败回滚。
23. `write_pid_stamp` 把 pid 文件路径交回 `start_generation`，供日志与排障引用。
24. `start_generation` 启动监督线程，输入记录与第 17 步的 stderr，要求它负责 `waitpid`、日志转发与最终退出回调。
25. 监督线程确认已启动并持有第 17 步的 stderr 句柄；它此后独立运行，直到进程退出。
26. `start_generation` 把 `ProcessInfo(state = starting, pid, started_at)` 返回给 `spawn`，此时进程已拉起但尚未登记。
27. `spawn` 调注册表 `register(agent_descriptor, meta)`，输入由模板（`role = worker`、`capabilities`）、第 19 步 pid 与实例名组成的 `AgentDescriptor` 与本次 `RequestMeta`，把新 Agent 登记为 `idle`。
28. 注册表返回 `Ack`、`conflict`、`invalid_argument` 或网关超时 `unavailable`；`conflict` 说明同名记录还带着旧占用（调度器尚未 `release`），`invalid_argument` 说明模板在注册表侧不合法。
29. 登记失败时，`spawn` 把第 9 步的记录标记为 `abandoned`，让随后到达的 `on_exit` 只做清理、不写审计也不重启。
30. `records` 确认 `abandoned` 已置位，回滚路径正式生效。
31. `spawn` 调 `terminate_group`，输入第 9 步的记录与 `SIGTERM`，要求先礼后兵地回收整个进程组。
32. `terminate_group` 对 `pgid` 发 `SIGTERM`，等 `stop_grace_s` 后仍未退出就发 `SIGKILL`，并等进程被回收；这一代进程组不会留给孤儿清理。
33. `terminate_group` 返回「进程组已回收」，回滚可以继续清理资源。
34. `spawn` 调 `cleanup`，输入第 9 步的记录，要求关闭管道并删除 pid 文件。
35. `cleanup` 删除 `state/run` 里的 `<agent_id>.pid`，避免下次启动把已回滚的进程当成孤儿。
36. `state/run` 确认文件已删除。
37. `cleanup` 返回「管道已关闭」，此时 stdin/stdout/stderr 句柄全部释放。
38. `spawn` 删除第 8 步的占位记录，让这个 `agent_id` 回到「没有记录」。
39. `records` 确认记录已删除；随后到达的 `on_exit` 看到记录不存在，只做幂等清理。
40. `spawn` 把 `conflict`、`unavailable` 或 `invalid_argument` 返回给调度器；本次调用没有产生可用的进程，失败审计由调度器按 `layer = sched` 写。
41. 登记成功时，`spawn` 更新第 9 步的记录：`state = ready`、`restarts = 0`、`updated_at = now`；`pid` / `pgid` / `started_at` 已在第 20 步写入。
42. `records` 确认记录已更新，`status` 从此可以读到 `ready` 与 pid。
43. `spawn` 向审计日志投递 `AuditRecord(layer = proc, kind = proc.spawn)`，记模板名、工作目录、`env_keys` 键名、打码命令与原因。
44. `spawn` 把 `ProcessInfo(READY)` 返回给调度器；这一代已经拉起并登记，调度器在同一次调用里通过 `channel(agent_id)` 就能取得 `AgentChannel`（见 7.5），再交给 ACP 客户端的 `ensure_session` 建会话；`spawn` 的返回值仍只有 `ProcessInfo`。

### 8.2 stop

过程：一次主动停止，含 `SIGKILL` 升级；调用方：任务调度器（关闭流程走同一条路径）；输入：`AgentId`、`reason`、`RequestMeta`；输出：`Ack`，表示进程组已被回收。

```mermaid
sequenceDiagram
    autonumber
    participant SCH as 任务调度器
    participant ST as stop
    participant LOCK as state_lock
    participant REC as records 表
    participant TERM as terminate_group
    participant WT as wait_reaped
    participant AUD as 审计日志

    SCH->>ST: stop(agent_id, reason, meta)
    ST->>LOCK: acquire()
    LOCK->>REC: 读记录
    REC-->>LOCK: ProcessRecord 或 None
    LOCK-->>ST: 记录 / not_found
    ST->>REC: 置 stop_requested、stop_reason、stop_trace
    REC-->>ST: 已置位
    ST->>TERM: terminate_group(record, SIGTERM, stop_grace_s)
    TERM->>TERM: killpg(pgid, SIGTERM)
    ST->>WT: wait_reaped(record, stop_grace_s)
    Note over ST,WT: on_exit 在退出路径上清场并置位，见 8.4
    WT-->>ST: 已回收或超时
    alt 宽限内退出
        Note over ST: forced = false
    else 宽限超时
        ST->>TERM: terminate_group(record, SIGKILL, kill_wait_s)
        TERM->>TERM: killpg(pgid, SIGKILL)
        ST->>WT: wait_reaped(record, kill_wait_s)
        WT-->>ST: 已回收
        Note over ST: forced = true
    end
    ST->>AUD: emit(proc.stop, forced)
    ST-->>SCH: Ack(ok)
```

1. 调度器在任务取消、改派或 Agent 需要重建时，把 `agent_id`、原因 `reason` 与本次操作的 `RequestMeta` 交给 `stop`；输入是要停止的在册名与调用信息，输出期望是进程组已消失。
2. `stop` 调 `state_lock.acquire()`，准备一次性读出记录并写停止标记。
3. `state_lock` 在锁内按 `agent_id` 读 `records`，确认这个 Agent 是否有记录、当前是否已经退出。
4. `records` 返回 `ProcessRecord` 或 `None`；记录已退出时也一并返回状态，供第 5 步判定是否还需要终止。
5. `state_lock` 返回记录或 `not_found`：没有记录 → `not_found`；`exited`，或 `failed` 且 `pid = None` → 直接成功、不写审计；其余（含 `failed` 但 pid 未清）→ 继续终止。
6. `stop` 在锁内写 `stop_requested = true`、`stop_reason = reason`、`stop_trace = meta.trace_id`，让 `on_exit` 知道这次退出是主动的、也让新的 `spawn` 被拒绝。
7. `records` 确认标记已写入；从这一刻起，重启判定会把这次退出当作正常停止。
8. `stop` 调 `terminate_group`，输入第 4 步的记录与 `SIGTERM`，要求对整个进程组先发温和信号。
9. `terminate_group` 对 `pgid` 发 `SIGTERM`；子进程可能捕获并做收尾，也可能直接退出。
10. `stop` 调 `wait_reaped`，输入第 4 步的记录与 `stop_grace_s`，等 `on_exit` 把 `exit_event` 置位。
11. `wait_reaped` 返回「已回收」或「超时」：已回收说明进程在宽限内正常退出，`forced = false`，直接进入第 16 步；超时说明进程组没有自行退出，需要升级。
12. 宽限超时时，`stop` 调 `terminate_group`，输入同一条记录与 `SIGKILL`，要求强制回收。
13. `terminate_group` 对 `pgid` 发 `SIGKILL`；该信号不可捕获，正常进程会立即退出。
14. `stop` 再调 `wait_reaped`，输入记录与 `kill_wait_s`，等强制回收后的退出回调。
15. `wait_reaped` 返回「已回收」，此时 `forced = true`；`SIGKILL` 后仍未回收的极小概率（不可中断睡眠）在 7.2 里映射成 `unavailable`，本图不展开。
16. `stop` 向审计日志投递 `AuditRecord(layer = proc, kind = proc.stop)`，记 `agent_id`、`reason`、`forced`、从发信号到回收的耗时。
17. `stop` 把 `Ack(ok = true)` 返回给调度器；此时 `on_exit` 已完成状态落定、`mark_offline` 与 `release_agent`，进程的记录是 `exited`，由 8.4 落定，本图不重复画。

### 8.3 status

过程：一次单条进程查询；调用方：看板导出或 CLI；输入：`AgentId`；输出：`ProcessInfo` 或 `None`。

```mermaid
sequenceDiagram
    autonumber
    participant VIEW as 看板导出 / CLI
    participant STAT as status
    participant LOCK as state_lock
    participant REC as records 表
    participant INFO as to_process_info

    VIEW->>STAT: status(agent_id)
    STAT->>LOCK: acquire()
    LOCK->>REC: 按 agent_id 读记录
    REC-->>LOCK: ProcessRecord 或 None
    LOCK-->>STAT: 记录或 None
    STAT->>INFO: to_process_info(record)
    INFO-->>STAT: ProcessInfo
    STAT-->>VIEW: ProcessInfo 或 None
```

1. 看板导出（或 CLI）把要查的 `agent_id` 交给 `status`；输入是在册名，输出期望是当前进程快照。
2. `status` 调 `state_lock.acquire()`，用一次短临界区拿到一致的一行。
3. `state_lock` 在锁内按 `agent_id` 读 `records`，只取内存里的一行，不触碰 `/proc`。
4. `records` 返回 `ProcessRecord` 或 `None`，没有记录时第 6–7 步跳过。
5. `state_lock` 把记录或 `None` 交回 `status` 并释放锁；读路径不等待进程、不发信号。
6. `status` 把第 5 步的记录交给 `to_process_info`，要求生成不可变快照。
7. `to_process_info` 按 4.8 的规则构造 `ProcessInfo`：状态、pid、打码命令、启动时间、退出码、重启次数，返回给 `status`。
8. `status` 把 `ProcessInfo` 或 `None` 返回给调用方；只读调用不写审计。

### 8.4 on_exit

过程：一次进程退出的收尾与重启判定；调用方：监督线程；输入：`agent_id` 与归一化后的 `exit_code`；输出：`None`，退出已落定，清理、离线、释放占用与重启判定都已完成。

```mermaid
sequenceDiagram
    autonumber
    participant SUP as 监督线程
    participant EX as on_exit
    participant REC as records 表
    participant CLEAN as cleanup
    participant RUN as state/run
    participant REG as 注册表
    participant SCH as 任务调度器
    participant AUD as 审计日志
    participant RS as schedule_restart
    participant PREP as expand_template
    participant SG as start_generation
    participant PIPE as open_stdio
    participant LOGS as state/logs
    participant LAUNCH as launch
    participant STAMP as write_pid_stamp

    SUP->>EX: on_exit(agent_id, exit_code)（监督线程）
    EX->>REC: 读记录并校验未报告过退出
    REC-->>EX: ProcessRecord
    EX->>REC: 归一化 exit_code，置 FAILED 或 EXITED
    REC-->>EX: 已更新
    EX->>CLEAN: cleanup(record)
    CLEAN->>RUN: 删除 <agent_id>.pid
    RUN-->>CLEAN: 已删除
    CLEAN-->>EX: 管道已关闭
    Note over EX,RS: abandoned / shutting_down 在此置 exit_event 后返回，不执行后续上报与重启
    EX->>REG: mark_offline(agent_id, reason)
    REG-->>EX: Ack
    EX->>SCH: release_agent(agent_id)（经事件循环网关）
    EX->>AUD: emit(proc.exit)
    EX->>RS: schedule_restart(record)
    RS->>RS: 判定条件：非 stop、非关闭、未超次数
    alt 不重启
        RS-->>EX: 不重启（EXITED 或 FAILED）
    else 重启
        RS->>RS: 等待 backoff
        RS->>PREP: expand_template(record.template)
        PREP-->>RS: LaunchPlan
        RS->>SG: start_generation(record, plan)
        SG->>PIPE: open_stdio(agent_id)
        PIPE->>LOGS: 打开新一代日志
        LOGS-->>PIPE: stderr 文件句柄
        PIPE-->>SG: StdioPair
        SG->>LAUNCH: launch(plan, stdio)
        LAUNCH-->>SG: Popen(pid, pgid)
        SG->>STAMP: write_pid_stamp(record)
        STAMP->>RUN: 写 <agent_id>.pid
        RUN-->>STAMP: 已写入
        STAMP-->>SG: pid 文件路径
        SG->>SUP: start_supervisor(record)
        SUP-->>SG: 线程已启动
        SG-->>RS: ProcessInfo(STARTING)
        RS->>REG: register(AgentDescriptor, meta)
        REG-->>RS: Ack（冲突按 4.1 退避重试）
        RS->>REC: 置 READY、restarts + 1、更新 pid
        REC-->>RS: 已更新
        RS->>AUD: emit(proc.restart)
        RS-->>EX: 已重启
    end
```

1. 监督线程等到 `waitpid` 返回，把子进程的原始返回码归一化成 `exit_code`（信号终止取 `128 + N`），在监督线程上把 `agent_id` 与 `exit_code` 交给 `on_exit`；状态处理与注册表、调度器调用经各自的线程安全通道交接。
2. `on_exit` 在锁内按 `agent_id` 读记录，校验 `exit_reported` 未置位、记录仍处于 `starting` / `ready`；重复通知在这里被挡掉。
3. `records` 返回当前 `ProcessRecord`，含 `stop_requested`、`abandoned`、`shutting_down`、`generation` 与旧 pid。
4. `on_exit` 归一化并落状态：有 `stop_requested` 或 `shutting_down` → `exited`；否则即使 `exit_code = 0` 也置 `failed`；同时写 `exit_code`、`exit_reported = true`、清 `pid` / `pgid`。
5. `records` 确认状态已更新，`status` 从此返回终态。
6. `on_exit` 调 `cleanup`，输入第 3 步的记录，要求关闭仍在手里的管道、删除 pid 文件。
7. `cleanup` 删除 `state/run` 里的 `<agent_id>.pid`，防止下一次启动把已正常退出的组当成孤儿。
8. `state/run` 确认文件已删除。
9. `cleanup` 返回「管道已关闭」，stderr 已由监督线程在回调前排空并关闭；若记录是 `abandoned` 或 `shutting_down`，`on_exit` 在此置 `exit_event` 后直接返回，不执行第 10–14 步。
10. 正常退出路径下，`on_exit` 调注册表 `mark_offline`，输入 `agent_id` 与含退出码、停止原因的一句话，把 Agent 置离线并保留它当时的任务占用。
11. 注册表返回 `Ack`；失败时只记日志与审计参数，不改变已经完成的进程回收。
12. `on_exit` 调任务调度器 `release_agent(agent_id)`，输入第 3 步记录里的在册名，要求调度器释放占用并按账本状态处置任务；`meta` 可空，进程管理带上 `trace_id`（`stop_trace` 或本代 `spawn_trace`）与 `actor = hub`，便于和 `proc.exit` 对齐。调用经事件循环线程安全网关投递，失败只记日志、不重试、不阻塞回收，也不在监督线程里写账本。
13. `on_exit` 向审计日志投递 `AuditRecord(layer = proc, kind = proc.exit)`，记退出码、信号、`stop_requested` 与是否重启；它排在 `release_agent` 之后，与调度器的 `sched.release` 共用 `trace_id`。
14. `on_exit` 调 `schedule_restart`，把第 3 步的记录交给它，要求判定这一代要不要重启。
15. `schedule_restart` 检查条件：`stop_requested`、`shutting_down` 为假（`abandoned` 已在第 9 步短路），且 `restarts < max_restarts`；任一不满足就进入「不重启」。
16. 不重启时，`schedule_restart` 把「不重启」交回 `on_exit`；记录保持第 4 步的终态，`on_exit` 返回。
17. 需要重启时，`schedule_restart` 先取本次（第 `restarts + 1` 次）的退避秒数，再把 `restarts + 1`、`generation + 1`、`state = starting` 写回记录，然后按该秒数 `sleep`；退避只在监督线程里发生，不占事件循环。
18. 退避结束，`schedule_restart` 调 `expand_template`，用记录里的模板重新展开；配置在运行期可能已被改坏，因此每次重启都重新校验。
19. `expand_template` 返回新的 `LaunchPlan`（含当期宿主环境的凭据值）；失败时记录置 `failed`，不再重试。
20. `schedule_restart` 调 `start_generation`，输入同一条记录与新计划，开始新一代的装配。
21. `start_generation` 调 `open_stdio`，输入 `agent_id`，建立新一代的三条流。
22. `open_stdio` 让 `state/logs` 轮转旧日志并打开新的 `<agent_id>.log`，上一代现场留在 `.1`。
23. `state/logs` 返回新的 stderr 文件句柄。
24. `open_stdio` 返回新的 `StdioPair`，上一代的句柄已在第 6 步关闭。
25. `start_generation` 调 `launch`，用新计划与新 stdio 拉起子进程。
26. `launch` 返回新的 `Popen`，`pid` / `pgid` 都换成了新一代。
27. `start_generation` 先把第 26 步的 pid/pgid 与启动时间写进记录，再调 `write_pid_stamp`，用新 pid 覆盖 `<agent_id>.pid`。
28. `write_pid_stamp` 向 `state/run` 原子写文件。
29. `state/run` 确认写入。
30. `write_pid_stamp` 把路径交回 `start_generation`。
31. `start_generation` 为新进程启动监督线程。
32. 监督线程确认启动，接管新一代的 stderr 与 `waitpid`。
33. `start_generation` 把 `ProcessInfo(STARTING)` 返回给 `schedule_restart`。
34. `schedule_restart` 调注册表 `register(agent_descriptor, meta)`，把新 pid 的 `AgentDescriptor` 与本次重启的 `RequestMeta` 重新登记；此时 `release_agent` 已在第 12 步释放旧占用，登记不应再撞 `current_task`。
35. 注册表返回 `Ack`；返回 `conflict` 说明调度器还没释放旧占用，按 4.1 的 `register_retry_s` 与 `register_retry_max` 退避重试，仍冲突则终止新进程并把记录置 `failed`。
36. `schedule_restart` 更新记录：`state = ready`、`spawn_trace` 换成重启的新追踪号、清 `stop_requested` / `stop_trace` / `abandoned`，写新 `started_at`。
37. `records` 确认更新，`status` 与看板看到的是新一代。
38. `schedule_restart` 投递 `AuditRecord(layer = proc, kind = proc.restart)`，记代数、重启次数、退避秒数与新 pid。
39. `schedule_restart` 把「已重启」交回 `on_exit`；`on_exit` 返回 `None`，监督线程结束。

## 9. 处理流程

### 9.1 一次 spawn 的处理流程

```mermaid
flowchart TD
    A["spawn(template, reason, meta)"] --> B{"模板在目录且可拉起（worker 且 spawn=true）？"}
    B -- 否 --> E1["invalid_argument，占位未建"]
    B -- 是 --> C{"同名存活 / 正在停止？"}
    C -- 是 --> E2["conflict"]
    C -- 否 --> D{"存活数达上限？"}
    D -- 是 --> E3["unavailable"]
    D -- 否 --> F["锁内写 STARTING 占位"]
    F --> G["expand_template：argv、workdir、env_keys"]
    G --> H{"全部合法？"}
    H -- 否 --> E4["删占位，invalid_argument"]
    H -- 是 --> I["open_stdio + launch + pid 文件 + 监督线程"]
    I --> J{"进程已拉起？"}
    J -- 否 --> E5["删占位与半成品，unavailable"]
    J -- 是 --> J2{"stop_requested / shutting_down？"}
    J2 -- 是 --> M["标记 abandoned、杀组、cleanup、删占位，conflict / unavailable"]
    J2 -- 否 --> K["register(AgentDescriptor, meta)"]
    K --> L{"登记成功？"}
    L -- 否 --> M
    L -- 是 --> N["置 READY，emit proc.spawn"]
    N --> O["返回 ProcessInfo(READY)"]
```

`spawn` 的每个失败出口都保证「要么没有进程，要么进程组已被回收」；不存在「登记失败但进程还在跑」的中间态。`role = lead` 或 `spawn = false` 的模板在模板校验处直接 `invalid_argument`，不占位、不 `fork`。

### 9.2 退出与重启决策

```mermaid
flowchart TD
    A["监督线程 waitpid 返回"] --> B["归一化 exit_code，调 on_exit"]
    B --> C{"exit_reported 或记录不存在？"}
    C -- 是 --> X["忽略重复通知"]
    C -- 否 --> D["cleanup：关管道、删 pid 文件"]
    D --> E{"abandoned / shutting_down？"}
    E -- 是 --> F["置清理态，置 exit_event，不写审计、不上报（含 release_agent）、不重启"]
    E -- 否 --> G["mark_offline（失败只记日志）"]
    G --> G2["scheduler.release_agent（失败只记日志）"]
    G2 --> H["emit proc.exit"]
    H --> I{"stop_requested？"}
    I -- 是 --> J["保持 EXITED，不重启"]
    I -- 否 --> K{"restarts < max_restarts？"}
    K -- 否 --> L["置 FAILED，重启次数耗尽"]
    K -- 是 --> M["restarts + 1、generation + 1、置 STARTING，按 backoff 等待"]
    M --> N["start_generation"]
    N --> O{"拉起成功？"}
    O -- 否 --> L
    O -- 是 --> P["register，冲突则退避重试"]
    P --> Q{"最终登记成功？"}
    Q -- 否 --> R["杀新进程组、cleanup、置 FAILED"]
    Q -- 是 --> S["置 READY，emit proc.restart"]
```

「重启次数耗尽」不再单独写审计：`proc.exit` 记下退出码与 `stop_requested`，记录置 `failed` 且没有后续的 `proc.restart`，看板据此看出这一代没有下一代。

### 9.3 启动时的孤儿清理

```mermaid
flowchart TD
    A["hub 启动，进入运行期之前"] --> B["扫 state/run/agents/*.pid"]
    B --> C{"还有 pid 文件？"}
    C -- 否 --> Z["进入运行期"]
    C -- 是 --> D["解析 PidStamp"]
    D --> E{"格式合法且 boot_id 相同？"}
    E -- 否 --> F["删除陈旧文件，不杀进程"]
    F --> C
    E -- 是 --> G{"/proc/<pid> 存在且 pgid、启动时间、argv 摘要都匹配？"}
    G -- 否 --> F
    G -- 是 --> H["killpg(SIGTERM)，等 shutdown_grace_s"]
    H --> I{"已退出？"}
    I -- 否 --> J["killpg(SIGKILL)，等 kill_wait_s"]
    I -- 是 --> K["删除 pid 文件"]
    J --> K
    K --> L["emit proc.stop(source = orphan_sweep)"]
    L --> C
```

清理只碰 pid 文件里记录过的进程组；任何一项校验不过都按「不是我的」处理，宁可留下一个手工处理的现场，也不误杀别的 Agent 或宿主进程。

## 10. 审计

进程管理只对**成功改变进程状态**的调用写审计；失败的 `spawn` / `stop`、无操作的幂等命中与只读的 `status` 都不写。成功时在状态落定之后投递；投递失败不回滚状态。

| 字段 | `proc.spawn` | `proc.exit` | `proc.stop` | `proc.restart` |
| --- | --- | --- | --- | --- |
| `layer` | `proc` | `proc` | `proc` | `proc` |
| `kind` | `proc.spawn` | `proc.exit` | `proc.stop` | `proc.restart` |
| `actor` | `meta.actor`（调度器） | `hub` | `meta.actor`（调度器 / 关闭流程） | `hub` |
| `target` | `agent_id` | `agent_id` | `agent_id` | `agent_id` |
| `task_id` | `None` | `None` | `None` | `None` |
| `trace_id` | `meta.trace_id` | `stop_trace`（主动停止时）或本代 `spawn_trace` | `meta.trace_id` | 重启时新生成的追踪号，写入记录成为新一代 `spawn_trace` |
| `direction` | `internal` | `internal` | `internal` | `internal` |
| `method` | `spawn` | `on_exit` | `stop` | `schedule_restart` |
| `args` | `template`、`workdir`、`env_keys`（仅键名）、`command`（打码）、`reason`、`pid` | `exit_code`、`signal`、`stop_requested`、`generation` | `reason`、`forced`、`pid`、`source`（caller / orphan_sweep / shutdown） | `generation`、`restarts`、`backoff_s`、`pid` |
| `result` | `ok` | `ok` | `ok` | `ok` |
| `duration_ms` | 从占位到返回就绪 | `None` | 从发信号到回收 | 从退避开始到登记成功 |

规则：

- **失败由调用方写**：模板非法、凭据缺失、同名冲突、登记失败、停止超时都不在这里写；调度器按 `layer = sched`、关闭流程按 `layer = hub` 各记一条，避免一次失败出现两条进程记录。
- **不记值**：`args` 只出现 `env_keys` 键名，不出现环境变量的值；`command` 已按 5.4 打码；stderr 内容不进审计。
- **退出与停止是两条记录**：`proc.exit` 记生命周期（退出码、信号、是否重启），`proc.stop` 记调用方意图与强制程度；两者共享 `agent_id`，主动停止时 `trace_id` 相同（`stop_trace`），便于串起来看；自动退出的 `proc.exit` 沿用本代 `spawn_trace`。
- **重启不再重复 `proc.spawn`**：自动重启写 `proc.restart`，不冒充一次调用方发起的 `spawn`；`proc.spawn` 只对应 `spawn` 接口的成功返回。
- **孤儿清理写 `proc.stop`**：`source = orphan_sweep`，因为它是「停止且回收」这一事实；不额外造 `proc.orphan` 事件名。
- **`task_id` 恒为 `None`**：进程管理不认识任务；要按任务归因，用同一 `trace_id` 去查调度器与账本的记录。
- **`release_agent` 的审计由调度器写**：进程管理只发起通知（带本代 `trace_id`），不替调度器写 `sched.release`；`proc.exit` 在 `release_agent` 返回后投递，用同一 `trace_id` 与它对照。`release_agent` 调用本身失败只进应用日志，不改变 `proc.exit` 的 `result`，也不阻塞回收。
- **关闭与回滚例外**：`abandoned`（拉起回滚）与 `shutting_down` 的退出只落状态与清理，不写 `proc.exit`；关闭路径的 `proc.stop` 尽力写，审计队列已经关闭时不再补写。理由见 5.9 与 7.4：这两种退出没有对外可见的 Agent 状态变化。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 模板展开 | `command` 不在 PATH、`workdir` 不存在、`env_keys` 缺键分别返回 `invalid_argument` 并点名；`args` 含 `\0` / 换行被拒；正常模板得到 `(command, *args)` 与绝对路径 |
| 凭据 | 宿主环境有值时子进程能读到；值不出现在 `ProcessInfo.command`、日志、pid 文件与审计；缺键时进程未被拉起 |
| 并发 | 两个线程同时 `spawn` 同一模板，一个成功一个 `conflict`，只 `fork` 一次；`stop` 与 `spawn` 并发时 `spawn` 被拒 |
| 进程组 | 子进程拉起的孙进程随组回收；`SIGTERM` 被忽略时升级 `SIGKILL`；只杀自己的 `pgid`，不影响同机其它进程 |
| stdio | stdout 字节原样到达 ACP 客户端；stderr 只进日志不混入 stdout；进程管理不消费 stdout；大输出不丢字节、可背压 |
| 通道 | `spawn` 返回后 `channel(agent_id)` 立即返回 `ready` 通道，字段与记录一致；`starting` / `exited` / 不存在返回 `None`；取通道不改记录、不写审计、不关句柄；ACP 包装后的 `close` 不关闭原始 fd |
| 日志 | 单代超过阈值时轮转、保留份数正确；重启开新一代日志；旧文件按策略删除 |
| 退出码 | 正常返回码、`SIGTERM`（143）、`SIGKILL`（137）都归一化正确；审计里的 `signal` 与 `exit_code` 对得上 |
| 退出幂等 | 同一 pid 的 `on_exit` 重复送达只处理一次；`cleanup` 重复调用不报错；记录不存在时只清理 |
| 停止 | 宽限内退出 `forced = false`；超时后 `SIGKILL` 且 `forced = true`；重复 `stop` 不重复发信号；终态上 `stop` 返回成功且不写审计 |
| 重启 | 非 stop 异常退出按 1/2/4 秒退避重启；`restarts` 到 3 后置 `failed`；主动 stop 不重启；关闭中不重启；拉起的会话不被复用 |
| 登记冲突 | 重启后旧占用未释放时 `register` 冲突，按间隔重试；重试耗尽时新进程组被回收、记录 `failed` |
| 角色与可拉起性 | `role = lead` 或 `spawn = false` 的模板 `spawn` 返回 `invalid_argument` 且不建占位；`role = worker && spawn = true` 的模板正常拉起；登记时 `AgentDescriptor.role` 为 `worker`、`capabilities` 与模板一致 |
| 退出释放 | 进程退出时按 `cleanup → mark_offline → release_agent → 重启判定` 执行；`release_agent` 在 `register` 之前；网关失败只记日志、不阻塞回收；关闭与回滚路径不调用 |
| 回滚 | 登记失败时进程组被回收、pid 文件删除、记录删除；没有残留进程与文件 |
| 孤儿清理 | 伪造 pid 文件：boot_id 不符、pid 不存在、pgid 不符、启动时间不符、argv 摘要不符都不杀；全部匹配时整组回收并写 `proc.stop` |
| 关闭 | `shutdown_all` 并发回收全部进程组；关闭期间 `spawn` 返回 `unavailable`；不写 `mark_offline`、不调 `release_agent`、不重启 |
| 状态 | `status` 不存在返回 `None`；快照是只读副本，改它不影响记录；`stopping` 期间状态不越级 |
| 审计 | `spawn`、`proc.exit`、`proc.restart` 各一条；一次成功 `stop` 产生 `proc.stop` 与 `proc.exit` 两条；`trace_id` 与调用方一致；`args` 不含凭据值；失败与幂等命中不写 |
| 契约 | 六个接口的签名与 top_design 6.6 一致（`meta`、`channel`、`list_status` 见 12.2）；错误码只来自 5.8 的集合 |

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 的部件或链路 | 本文对应 |
| --- | --- |
| 进程管理职责：按配置与模板拉起、监管退出、报在线状态、暴露 `AgentChannel` | 1、5、7.1、7.5、8.1 |
| 进程退出：报离线、通知调度器释放占用 | 5.3、8.4、9.2 |
| 一次派活：点名模板时「拉起 → 登记 → 取通道」 | 7.1、7.5、8.1、9.1 |
| 会话生命周期：拉起、握手、建会话、收尾、关闭 | 5.4、5.5、7.1、7.5（握手与建会话在 ACP 客户端，本文只暴露通道） |
| 进程与端口：stdio 传输、不监听端口 | 1、5.5、7.1 |
| 状态、持久化与失败模式：孤儿进程、进程异常退出 | 5.9、9.2、9.3 |
| 审计日志：进程管理的拉起、退出、重启 | 10 |
| 看板进程表：pid、命令行、启动时间、退出码、重启次数 | 4.8、7.3、8.3 |
| lead 外部：hub 不拉起、不建进程记录 | 1、7.1、13.1 |

### 12.2 与 top_design.md 的对应

| top_design 6.6 的接口 | 本文 | 说明 |
| --- | --- | --- |
| `spawn(template, reason, meta, agent_id=None) -> ProcessInfo` | 7.1 | 一致；同步阻塞到内部 `register` 完成再返回 `ready`；`agent_id` 为空时由进程管理分配，`template.name#1`、`#2`…；失败回滚不留进程 |
| `stop(agent_id, reason, meta) -> Ack` | 7.2 | 一致；明确同步阻塞到回收，最长 `stop_grace_s + kill_wait_s`，外加 `mark_offline` / `release_agent` 的网关等待 |
| `status(agent_id) -> ProcessInfo \| None` | 7.3 | 一致；只读不加 `meta`，不写审计 |
| `on_exit(agent_id, exit_code) -> None` | 7.4 | 一致；明确 `exit_code` 已归一化、每代只处理一次、重启也走这条回调 |
| `channel(agent_id) -> AgentChannel \| None` | 7.5 | 一致；只读、按代返回原始 `stdin` / `stdout`，调度器在 `spawn` 后取，转交 ACP 的 `ensure_session` |
| `list_status() -> tuple[ProcessInfo, ...]` | 7.6 | 一致；只读，给看板一次取全量进程表 |

- `ProcessInfo` / `AgentTemplate` / `AgentDescriptor` 沿用 top_design 5.28 / 5.4 / 5.5，不重复定义；`ProcessState` 沿用 4.3。P0 的 `AgentDescriptor.role` 恒为 `worker`、`capabilities` 来自模板。
- `release_agent` 是 top_design 6.2 的调度器接口，不在 6.6；进程管理作为 `on_exit` 的调用方，见 2 的依赖表、5.3 的退出顺序与 8.4。
- 新增的内部类型：`ManagerConfig`、`ProcessRecord`、`LaunchPlan`、`StdioPair`、`AgentChannel`、`PidStamp`、`TemplateIndex`，均在 4 节定义；与上游签名或语义相关的变化见 12.4。

### 12.3 函数覆盖表

| 函数 / 元素 | 出现的图或流程 |
| --- | --- |
| `spawn` | 8.1、9.1 |
| `stop` | 8.2 |
| `status` | 8.3 |
| `channel` | 3（结构图）、7.5、8.1（第 44 步说明） |
| `list_status` | 7.6、附：看板 5.4（一次取全量进程表） |
| `on_exit` | 8.4、9.2 |
| `expand_template` | 8.1、8.4、9.1 |
| `open_stdio` | 8.1、8.4、9.1、9.2 |
| `launch` | 8.1、8.4、9.1、9.2 |
| `write_pid_stamp` | 8.1、8.4、9.1、9.3 |
| `start_generation` | 8.1、8.4、9.1、9.2 |
| `terminate_group` | 8.1（回滚）、8.2、9.3 |
| `wait_reaped` | 8.2 |
| `cleanup` | 8.1（回滚）、8.4、9.1、9.2 |
| `to_process_info` | 8.3 |
| `schedule_restart` | 8.4、9.2 |
| `state_lock` | 8.1、8.2、8.3、9.1 |
| `records` 表 | 8.1–8.4、9.1、9.2 |
| `templates` 索引 | 8.1、9.1 |
| pid 文件（`state/run`） | 8.1、8.4、9.3 |
| stderr 日志（`state/logs`） | 8.1、8.4 |
| 注册表 | 8.1、8.4、9.2 |
| 任务调度器（`release_agent`） | 8.4、9.2 |
| 审计日志 | 8.1、8.2、8.4、10 |
| 看板导出 / CLI | 2、8.3（复用 `status`） |

### 12.4 与上游文档的差异

以下几处是本文与上游的差异；已在上游同步的条目直接注明「已同步」，其余待后续 MR。本文以进程管理的职责边界为准：

- **`spawn` 的入参（已同步）**：`top_design` 6.6 与 `mcp_tool_surface` 3.2 均已改为 `spawn(template, reason, meta, agent_id?)`，并写明「内部 `register` 完成后返回 `ready`、没有等注册轮询」；`agent_id` 为空时由进程管理分配实例名，调度器只拿返回的 `ProcessInfo.agent_id`。
- **`meta` 扩展（已同步）**：`top_design` 6.6 的 `spawn` / `stop` 已补 `meta`；理由与注册表、账本一致——C3 要求跨部件请求带 `trace_id`，进程管理成功变更要写审计。`on_exit` 是内部回调，不加 `meta`，沿用 `spawn_trace`。
- **`ProcessState.READY` 的含义（已同步）**：`top_design` 4.3 已改为「已拉起并登记，可建会话；不表示 ACP 握手完成」，与本文的 `ready` 定义一致；握手由 ACP 客户端的 `ensure_session` 完成。
- **已决策：不增加 `STOPPING` 状态**：`ProcessState` 保持四态。`stop` 同步阻塞到进程组回收，期间不会给该 worker 派新任务，状态仍是 `ready` / `starting` 不影响正确性；看板看不出「正在停」是接受的盲区。理由与代价见 13.1。
- **`agent_id` 的派生规则（已同步）**：top_design 5.4 已改为「模板是预设，一个模板可拉起多个实例；实例名统一为 `template.name#n`」；本文按同一规则分配。
- **`role` / `spawn` / `capabilities`（已同步）**：top_design 5.4 的 `AgentTemplate` 已新增 `role`（默认 `worker`）、`spawn`（默认 `true`）、`capabilities`（默认 `()`），5.5 的 `AgentDescriptor` 已新增 `role`（默认 `worker`）。本文 5.4 只接受 `role = worker && spawn = true` 的模板，8.1 第 27 步按模板写入 `role` 与 `capabilities`，5.6 的模板能力上限与注册表 5.5 的 16 个对齐；`spawn = false` 的 lead 模板由装配层过滤、启动装载也不索引，本模块不 spawn、不建记录、不登记。
- **已对齐：配置形态**：`configs/agents.example.toml` 的 `env` 键值对直接映射为 `AgentTemplate.env_keys`（只取键名，`${VAR}` 从宿主环境取值，字面值是 P1 能力、P0 由装配层拒绝，审计只记键名）；`AgentSpec` 没有 `workdir` 时 `AgentTemplate.workdir` 默认 `.`（hub 工作目录），必须已存在；`[process]` 段缺失时用 `ManagerConfig` 默认值。除新增的 `role` / `spawn` / `capabilities` 外，其余与现有配置/领域模型一致。
- **孤儿清理（已同步）**：`structure.md` 的失败模式已补「hub 崩溃时子进程随 stdio 关闭退出，启动时再按 pid 文件做五重校验的孤儿清理兜底」；本文的 5.9 与 9.3 与它一致，清理限制在五重校验内，不碰没有 pid 文件的进程。
- **`stdio` 的交接方式（已同步）**：`top_design` 6.6 的 `spawn` 只返回 `ProcessInfo`，没有交出 `stdin` / `stdout` 的句柄，但 `structure.md` 要求「输出可供 ACP 客户端使用的标准输入输出连接」；`top_design` 6.6 已补 `channel(agent_id)`。现口径已统一：进程管理在 `channel(agent_id)` 暴露 `AgentChannel`（原始二进制 `stdin` / `stdout`、`generation`、`workdir`、`started_at`），调度器在 `spawn` 后取通道并交给 ACP 的 `ensure_session`，ACP 在事件循环里用 `loop.connect_read_pipe` / `loop.connect_write_pipe` 包装；`spawn` 仍只返回 `ProcessInfo`，句柄不塞进 `ProcessInfo`。
- **子进程创建方式（已同步）**：ACP 客户端 design 曾建议进程管理改用 `asyncio.create_subprocess_exec` 并交出 `proc`；现口径已统一为：进程管理保持 `Popen` + `StdioPair` + 监督线程，`AgentChannel` 里没有 `asyncio.subprocess.Process`，ACP 用 `connect_*` 包装进程管理交出的原始管道。`spawn` 同步阻塞到 `register` 完成，返回 `ready`，没有等注册轮询。
- **`release_agent` 退出通知（已同步）**：调度器 design 7.6 把 `release_agent(agent_id, meta?)` 设计成进程管理 `on_exit` 的接收端，并要求先 `release_agent` 再同名 `register`；`top_design` 7 的接口总表已补「进程管理 → 调度器 `release_agent(agent_id, meta?)`」一行，`meta` 可省略。
- **旧代码**：`src/agent_hub/acp/client.py` 的 `WorkerHandle` 与 `open_worker` 是早期骨架，把「拉起进程」写在 ACP 客户端里，且 `AgentSpec.env` 存键值对；实现时应把拉起与监督移到进程管理，ACP 客户端只通过 `channel(agent_id)` 取得 `AgentChannel`，不沿用 `WorkerHandle` 的字段。

## 13. 未决问题

### 13.1 已决策

- **同模板多实例（2026-12-13）**：模板是预设，不是实例；一个模板可拉起多个实例，`agent_id` 形如 `template.name#1`、`#2`……。调度器在派模板任务前先找同模板空闲实例，找到就复用；没有才 `spawn`。不设每模板实例上限，只受全局 `max_processes`（32）约束；全局满时任务留在队列。理由：同类任务可以并行在多个 worker 上跑，token 总量不因并行变化，但进程/内存/API 并发需要全局边界。代价：一个模板可能占用较多全局进程，满员时其它模板也要等；需要隔离时用独立 hub 或调小全局上限。
- **P0 不托管 lead（2026-12-13）**：lead 是用户自己的编辑器 / DSH 里的外部 Agent，hub 不拉起、不建 ACP 会话、不写进程记录，也不存在「lead 退出重启」；配置里的 lead 模板固定 `spawn = false`，由装配层跳过，进程管理只 spawn `role = worker && spawn = true` 的模板。P1 若改为托管 lead（`spawn = true`），才需要按普通 Agent 的退避策略重启，并接受「重启后是新会话、用户上下文丢失」的代价。
- **不加 `STOPPING` 状态（2026-12-13）**：`ProcessState` 保持 `starting` / `ready` / `exited` / `failed` 四态；`stop` 期间只置内部 `stop_requested`，`status` 仍返回 `ready` / `starting`。理由：`stop` 同步阻塞到进程组回收，调度器不会在此期间给该 worker 派新任务，状态不影响正确性；加枚举或布尔只会为看板多一个展示字段，却带来 wire 类型与状态机改动。代价：看板在最长约 7 秒的停止窗口里显示 `ready`，只能靠 `stop` 返回、审计 `proc.stop` 或最近事件判断「正在停」。
- **模板展开（2026-12-13）**：`argv = (command, *args)` 不经 shell；环境只透传基础键与 `env_keys`；`${VAR}` 从宿主环境取，缺键即 `invalid_argument`；P0 不接受字面值，P1 再支持固定环境值；工作目录必须已存在；凭据只存在于内存，不写记录、日志、审计与 pid 文件。理由：最小权限、失败早、可复核；代价是新增环境依赖时要显式加键或改基础列表，且模板不能用 shell 语法拼命令。
- **进程组与管道（2026-12-13）**：`start_new_session=True` 让子进程自成会话与进程组，回收一律 `killpg`；stdout 经 `AgentChannel` 只对 ACP 客户端可见并保持原始二进制管道，stderr 只由监督线程写入 `state/logs/<agent_id>.log` 并按 10 MiB × 2 份轮转。理由：整组回收解决孤儿进程，stdout 不被日志污染，stderr 不污染 ACP 帧；代价是 stdout 的消费速度成为背压，且日志占磁盘需要保留策略。
- **监督与回收（2026-12-13）**：每个进程一个监督线程（`waitpid` + stderr 排空），不用全局 `waitpid(-1)` reaper；退出码按 `128 + signal` 归一化；`on_exit` 是唯一退出写入口，顺序为 `cleanup` → `mark_offline` → `scheduler.release_agent` → 重启判定，`mark_offline` 由进程管理直接调，`release_agent` 经线程安全网关在事件循环执行、失败只记日志；清理、离线、释放、审计、重启判定都在这里。理由：`waitpid(-1)` 会抢别的子进程，每线程状态自洽，进程数上限 32 可控；`release_agent` 先于 `register` 才能清掉旧占用。代价是每进程一个线程与一个 stderr 管道，退出路径多一次跨线程调用。
- **重启策略（2026-12-13）**：只对「非主动 stop、非关闭、非回滚、次数未满」的退出自动重启；退避 1/2/4 秒，上限 3 次，复用 `agent_id` 但开启新一代，重启后重新 `register`（冲突按 1 秒 × 5 次重试）；`register` 之前必须先由 `release_agent` 清占用。不恢复会话与任务：任务由调度器在 `release_agent` 里按账本状态处置（回队列、判失败或取消），进程管理不判定。理由：进程崩溃值得一次自动拉起，但会话已丢、任务上下文已断，进程管理无权替调度器决定任务命运；代价是崩溃后任务有一段「无主」窗口，且重启可能撞上调度器尚未释放的占用。
- **`spawn` 幂等与实例分配（2026-12-13）**：`agent_id` 为空时分配未占用的实例名，`template.name#1`、`#2`…；显式传入的 `agent_id` 若有存活实例则 `conflict`。按 `agent_id` 加锁占位，并发只有一个能 `fork`；模板不存在 `invalid_argument`，全局存活数达到 `max_processes` 时 `unavailable`。理由：模板是预设，同一预设可并行多个实例；实例名稳定、重启复用同一个名字，冲突比猜测诚实。代价是实例数受全局进程上限约束，满员时任务只能排队。
- **`stop` 语义（2026-12-13）**：先 `SIGTERM` 到进程组，`stop_grace_s`（5 秒）后 `SIGKILL`，再等 `kill_wait_s`（2 秒）；同步阻塞到回收及退出上报（`mark_offline`、`release_agent`）；重复 `stop` 共享同一次终止过程、不重复发信号；停止期间同名 `spawn` 返回 `conflict`。理由：给 Agent 收尾机会，同时保证 hub 能确定进程已死且旧占用已清；代价是一次 `stop` 最长阻塞约 7 秒加网关等待，调用方必须放在工作线程。
- **孤儿清理（2026-12-13）**：启动时扫 `state/run/agents/*.pid`，用 boot_id、pid、pgid、进程启动时间、argv 摘要五重校验；全匹配才 `killpg`，否则只删文件不杀进程；不做全进程扫描、不按名字杀。理由：崩溃后必须能回收自己的进程组，又不能误杀 pid 复用或别的 hub；代价是 pid 文件写失败时失去兜底，启动清理也只能处理到「文件还在」的情况。
- **不做的事（2026-12-13）**：不监听端口、不解析 ACP 消息、不判定任务状态、不做业务重试、不管理会话、不长期持有凭据、不清理注册表与账本。理由：每一条都有明确归属，混进来会让进程管理依赖协议与业务，形成环；代价是调度器与 ACP 客户端要在自己的层补上对应判断。
- **审计口径（2026-12-13）**：`layer = proc`，成功变更写 `proc.spawn` / `proc.exit` / `proc.stop` / `proc.restart` 各一条；记模板名、工作目录、`env_keys` 键名、打码命令、退出码、原因与强制标记；失败、幂等命中与 `status` 不写，失败由调用方按 `sched` / `hub` 层写。理由：与账本、注册表的「成功才写、失败调用方写」一致，避免一次动作多条记录；代价是排查失败时要跨层看调用方记录。

### 13.2 仍未决

- **重启与任务回队列的衔接**：进程退出时 `release_agent` 会让调度器释放占用并按账本状态处置任务；但重启成功后调度器如何知道「可以把任务再派给同一个 `agent_id`」？现在靠调度器在 `release_agent` 后的重排与注册表 `ready` 状态自然重试，重启完成没有单独通知。要不要由进程管理在 `register` 成功后发一条事件（或让调度器轮询 `status`）？当前倾向不新增事件，靠调度器在 `release` 后重新入队时自然重试。
- **退避是否加抖动**：固定 1/2/4 秒便于测试，但多个进程同时崩溃会同时重启；要不要加 ±20% 抖动？当前固定。
- **手动 `spawn` 是否轮转日志**：现在每次 `spawn` / 重启都把当前日志挪到 `.1`，保留了现场但会让「上次运行」与「这次运行」分开；如果调用方希望连续追加，需要改成按日或按大小，而不按代。当前按代。
- **pid 文件写失败**：`write_pid_stamp` 失败会回滚整个 `spawn`。是否值得为「崩溃后少一个兜底」而拒绝拉起？当前拒绝，保持「没有 pid 文件就没有进程」的一致性。
- **孤儿清理的启动时机**：现在在进入运行期前同步扫完；如果 pid 文件很多（上限 32）影响启动时间可忽略。跨机器共享状态目录时 boot_id 与 `/proc` 校验未必成立，当前只支持单机。

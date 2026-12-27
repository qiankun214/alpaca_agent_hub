# design spec：独立 ACP 子进程 worker（非本期提案设计）

> **状态：非本期提案设计，不是本期已实现或已承诺能力。** 本文对应 [proposal.md](../proposal.md) 第 6 节「独立 ACP 子进程 worker」。本期 worker 是 runtime 宿主中的 worker session：hub 不启动、不停止、不管理 runtime 进程，不持有 `command` / `args` / `cwd` / `env`，也不保存 worker 启动模板。当前替代方案见 [proposal.md](../proposal.md) 第 6 节与 [structure.md](../structure.md)。
> 本文除对本期事实的转述外，所有进程、启动模板、进程生命周期、进程号、重启、日志与孤儿清理内容都是**未来设计/拟新增**，不构成当前实现、配置或接口契约。
> 恢复独立子进程模式前，必须先改 [structure.md](../structure.md)、[top_design.md](../top_design.md)、[datatype.md](../datatype.md)、[mcp.md](../mcp.md)，再同步 [scheduler.md](scheduler.md)、[acp_client.md](acp_client.md)、[assembly.md](assembly.md)、[registry.md](registry.md) 等组件设计文档；本文不反向修改 golden 文档。

## 1. 定位与非本期声明

### 1.1 本文要回答的问题

本文只处理 [proposal.md](../proposal.md) 第 6 节：如果将来把 worker 从 runtime 宿主中的 session 扩展为 hub 自己拉起的独立 ACP 子进程，hub 侧需要哪些启动配置、字段、进程生命周期、通道、日志、配额与测试。它不是本期实现说明，也不把任何未来对象写入本期的配置、MCP 返回或 SQLite 结构。

本期事实是：worker session 由 runtime 宿主承载，hub 只通过 ACP 客户端连接宿主的多会话入口，按宿主预定义的只读 worker profile 请求创建或复用 worker session；hub 不启动、不停止、不管理 runtime 进程，也不保存 worker 启动模板。本期的完整口径见 [structure.md](../structure.md)、[top_design.md](../top_design.md)、[datatype.md](../datatype.md)、[mcp.md](../mcp.md) 与 [proposal.md](../proposal.md)。

### 1.2 本期事实与未来模式的对照

| 维度 | 本期 golden 口径（当前事实） | 未来独立子进程模式（拟新增，非本期） |
| --- | --- | --- |
| worker 归属 | worker session 在 runtime 宿主中；hub 不启动、不停止、不管理 runtime 进程 | hub 按启动模板拉起独立 ACP 子进程，并持有其进程生命周期 |
| 启动信息 | hub 只传 worker profile 名与 MCP 连接配置；不持有 `command` / `args` / `cwd` / `env`，不保存 worker 启动模板 | hub 配置保存启动模板，模板含 `command` / `args` / `cwd` / `env` / `role` / `spawn` |
| 会话来源 | 全部来自 runtime 宿主多会话 ACP 入口的 `session/new(profile)` | 来自宿主，或来自 hub 拉起的独立 ACP 子进程（未来新增） |
| worker 命名 | `agent_id` 由 hub 分配逻辑名，如 `worker-A` | 拟按启动模板生成实例名 `模板名#n`，模板名不得含 `#` |
| `agents` 字段 | `agent_id` / `profile` / `role` / `capabilities` / `state` / `current_task` / `session_id` / `updated_at` | 拟新增 `source` / `template` / `pid` / `started_at` 等扩展列，见 4.2 |
| 默认模式 | 宿主 worker session 是唯一模式 | 与本期宿主 session 模式并存；默认仍是宿主 session 模式，显式启用后才使用受管子进程 |
| 失败语义 | worker session 丢失或关闭时任务置 `failed` 并写 lead 触发；不自动重建 session、不自动重派 | ACP 会话断开仍走同一回调与任务语义；进程级重启只恢复进程，不恢复会话或任务、不自动重派，见 5.8 与 9.2 |

未来模式与本期模式的关系是**并存、可选、默认宿主模式**；它不是对本期宿主 worker session 模式的替代。是否允许同一个 hub 同时混用两种模式、按全局配置还是按模板选择，见 9.2。

### 1.3 本文术语

- **受管 worker 进程**：未来模式中由 hub 按启动模板拉起的独立 ACP 子进程；进程内部承载一个 ACP 会话，但「进程」与「worker session」是两个层次。
- **启动模板 `AgentTemplate`**：未来 hub 侧配置，记录 `command` / `args` / `cwd` / `env` / `role` / `spawn` 等；它不是本期 runtime 宿主提供的只读 `WorkerProfile`，两者关系见 9.2。
- **进程管理**：未来 hub 内新增的部件，只负责进程生命周期、stdio 通道、pid 文件与 stderr 日志，不解析 ACP、不判定任务、不管理会话。

## 2. 本期替代与边界

### 2.1 当前替代方案

本期 worker 是 runtime 宿主中的 worker session。hub 通过 ACP 客户端连接宿主多会话入口：lead session 由宿主提供；worker session 由 hub 按宿主预定义的只读 worker profile 请求 `session/new(profile, mcpServers=hub shim)` 创建或复用；hub 只传 profile 名与 MCP 连接配置，不传也不持有 `command` / `args` / `cwd` / `env`，不管理 runtime 进程。`agent.list` 同时返回在册 worker session 与宿主 worker profile；`task.assign` 的 `worker` 只能点名在册 worker session 名或宿主 profile 名。权威口径见 [structure.md](../structure.md)、[top_design.md](../top_design.md)、[mcp.md](../mcp.md) 与 [datatype.md](../datatype.md)。

### 2.2 恢复后仍保持不变的本期契约

| 契约 | 未来模式下的保持方式 |
| --- | --- |
| MCP 工具面 | 仍由同一个 MCP 工具面提供本期 11 个工具：`agent.list`、`user_task.open`、`task.assign`、`task.status`、`task.list`、`task.complete`、`task.cancel`、`task.wait`、`user_task.finish`、`ask.pending`、`ask.answer`；不新增工具、不改变工具名。若未来模式要暴露模板或进程字段，只能作为现有工具的可选字段或取值扩展，且先改 [mcp.md](../mcp.md)。 |
| 任务与用户任务 | worker 子任务六态、用户任务三态、`task.complete` 为唯一完成入口、`user_task.finish` 的约束、一个 worker 同时至多持有一个活动任务等不变。 |
| lead 触发与任务账本 | `lead_triggers` 四种 kind、按 `seq` 顺序投递、`delivered_at` 语义、用户任务结束后未投递触发不再投递等不变；账本仍是 `user_tasks` / `tasks` / `task_events` / `lead_triggers` 四张任务相关表，不新增任务表。 |
| 注册表 | `register` / `occupy` / `release` / `mark_offline` / `get` / `page` 的当前语义不变，只按 4.2 扩展字段；hub 启动仍把旧行置 `offline` 并清空占用与 `session_id`；worker session 仍只能在 ACP 会话建立后登记。 |
| 审计 | JSON Lines、`prev_hash` / `hash` 哈希链、脱敏、成功变更才写、写入不参与业务判定等基本语义不变；未来进程事件只扩展 `layer` / `kind`，见 4.5 与 7.1。 |
| lead session 与权限 | lead session 仍由宿主提供，hub 不创建、不关闭、不托管；权限四档、`ask.pending` / `ask.answer`、权限或 elicitation 无人应答时按拒绝并 `session/cancel`、任务置 `blocked` 的语义不变；受管子进程的权限与 elicitation 仍由 hub 的 ACP 客户端按同一套流程处理。 |
| ACP 客户端 | 保留连接宿主多会话入口及 `new_worker_session` / `prompt` / `cancel` / `close` 的当前路径；未来只增加「连接 hub 自己拉起的独立 ACP 子进程」的路径。`close` 仍只关闭 worker session，不停止进程；进程回收由进程管理按约定执行。 |
| 传输与持久化 | MCP 仍走本机 Unix socket 与 `alpaca_agent_hub mcp --stdio` shim；SQLite 仍只有 `user_tasks` / `tasks` / `task_events` / `lead_triggers` / `agents` 五张表；未来进程管理运行期记录用内存与文件（pid 文件、stderr 日志），不新增 SQLite 表。 |
| 错误码 | 仍只用 `invalid_argument` / `not_found` / `conflict` / `unavailable` / `timeout` / `denied` / `internal`；进程管理不新增错误码，停止等待超时映射为 `unavailable`。 |
| 默认行为 | 未显式启用独立子进程模式时，hub 行为与本期的宿主 worker session 模式完全一致。 |

### 2.3 本文不覆盖的非本期项

外部事件输入、进度、专用查看器与导出、审计轮转 / 保留 / 查询、除独立子进程进程重启与孤儿清理外的其他容灾恢复、可选传输与部署形态分别属于 [proposal.md](../proposal.md) 的其他条目；worker 之间通信不在本项目范围；hub 托管 lead 与用户入口不在本期边界（lead session 由宿主提供）。本文不展开这些内容，也不把它们写成本期能力；本文只处理 proposal 第 6 节的独立 ACP 子进程 worker。

## 3. 未来范围（非本期）

### 3.1 未来模式包含的能力

| 能力 | 未来设计要点 |
| --- | --- |
| hub 侧启动模板 | hub 配置保存每类 worker 的启动模板，至少含 `command` / `args` / `cwd` / `env` / `role` / `spawn` / `capabilities`；模板不来自 runtime 宿主。 |
| 模板展开与凭据 | 将模板展开成可执行 argv、工作目录与环境；凭据只从 hub 宿主环境读取，配置只出现键名，值不落配置、日志、审计、pid 文件或打码前的命令行。 |
| 拉起与实例命名 | hub 按模板拉起独立 ACP 子进程；实例名拟为 `模板名#n`，模板名不得含 `#`；同一模板可有多个实例。 |
| 每进程独立 stdio 与生命周期 | 每个受管进程有自己的 stdin/stdout 通道、进程组、监督与退出收尾；一个 `agent_id` 同时最多一个存活进程组。 |
| 进程组与回收 | 独立进程组，停止与清理对进程组发 `SIGTERM`，宽限后升级 `SIGKILL`；子进程的孙进程随组回收。 |
| stderr 日志 | stderr 写入 `state/logs/<agent_id>.log`，不进入 ACP 的 stdout，也不继承 hub 的标准错误；未来支持按大小轮转与保留份数。 |
| 全局进程上限与配额 | 全局同时存活进程数上限，默认 32；模板字段、环境键名、日志、重启次数与停止等待都有上限，超限映射到现有错误码。 |
| 异常退出与重启 | 仅对非主动停止、非关闭、非回滚的异常退出按退避重启，次数有上限；重启只换进程，不恢复 ACP 会话与任务。 |
| 启动 pid 文件扫描与孤儿清理 | hub 启动时扫描自己的 pid 文件，用 boot_id、pid、pgid、进程启动时间、argv 摘要五重校验后，只回收确属上一代 hub 的进程组。 |
| 模板热重载 | 可选的未来能力：配置变更后重新校验模板；在飞进程继续使用旧模板，新拉起使用新模板；非法重载保留上一套模板。 |
| 测试口径 | 覆盖模板、凭据、并发、进程组、stdio、日志、退出码、幂等、停止、重启、孤儿清理、关闭、审计以及本期契约不变的回归测试。 |

### 3.2 恢复前置

1. 先改 [structure.md](../structure.md)：补进程管理部件、受管子进程的通道与生命周期、失败模式与审计层。
2. 再改 [top_design.md](../top_design.md)：补启动模板、扩展后的 `AgentDescriptor`、进程管理与 ACP 客户端的新接口、审计层与新增错误使用方式。
3. 再改 [datatype.md](../datatype.md)：补 `agents` 表扩展列及其约束、启动复位与离线时的清理；是否新增表或迁移按运维提案决定。
4. 再改 [mcp.md](../mcp.md)：11 个工具名称与任务语义不变，补 `agent.list` 的可选字段、`task.assign` 对启动模板的扩展取值。
5. 最后同步 [scheduler.md](scheduler.md)、[acp_client.md](acp_client.md)、[assembly.md](assembly.md)、[registry.md](registry.md) 等组件设计，再进入实现。

以上五步之前，本文内容不进入代码、配置或数据库 schema。

### 3.3 未来模式仍不做的事

- **不托管 lead session**：lead session 仍由 runtime 宿主提供；`role = lead` 与 `spawn = false` 的模板不由此模式拉起，hub 托管 lead 不在本期与本文范围。
- **不判定任务状态**：进程管理不读 `tasks`、不改任务状态、不写 lead 触发；ACP 会话断开后仍由 ACP 客户端回调调度核心，按本期语义把 worker 置 offline、活动任务置 failed 并写 lead 触发。
- **不自动重派、不恢复会话**：进程级重启不重建 ACP 会话、不重放轮次、不重发 prompt、不把失败任务重新入队；是否重试仍由 lead 决定。
- **不新增工具、状态、错误码或表**：不新增 MCP 工具、任务状态、错误码；不新增 SQLite 表，启动模板不落库，运行期进程记录不落库。
- **不做其他提案**：外部事件、进度、专用查看器、审计运维、其他容灾恢复、可选传输、worker 间通信均不在本文范围；hub 托管 lead 与用户入口不在本期边界。

## 4. 对 golden 的扩展点（非本期）

### 4.1 配置与启动模板

本期 hub 配置只给 lead 身份、权限规则、runtime host ACP 入口与 hub 自身设置；worker profile 由宿主预定义，hub 只读取与传递。未来恢复独立子进程模式时，拟先扩展 hub 配置：

- **启动模板列表**：每项是未来 `AgentTemplate`（字段见 5.1）；只接受 `role = worker && spawn = true` 的模板作为可拉起模板；`role = lead` 或 `spawn = false` 的模板不得拉起。lead session 仍由宿主提供，hub 托管 lead 不在此列。
- **进程配置**：`max_processes`、`stop_grace_s`、`kill_wait_s`、重启退避与次数、stderr 日志轮转阈值与保留份数；默认值见 5.9。
- **模板环境用引用**：模板 `env` 把变量名映射到 `"${宿主变量名}"` 形式的引用（如 `API_KEY = "${ANTHROPIC_API_KEY}"`），实际值在启动时从 hub 进程的宿主环境读取；非敏感常量可写字面值，凭据值必须走引用，不能写进配置。缺引用变量即启动失败，不静默降级；日志与审计只记键名。
- **模板的存放**：启动模板仍由 hub 配置装载，不把启动模板作为新的 SQLite 表；未来是否落库或是否允许运行期重载见 5.10 与 9.2。

### 4.2 `AgentDescriptor` 与 `agents` 表的扩展点

| 字段 | 当前 golden | 未来拟修改/新增 | 说明 |
| --- | --- | --- | --- |
| `source` | 无 | 新增 `WorkerSource`：`host_session` / `managed_process`，默认 `host_session` | 区分会话来源；旧行按 `host_session` 读取。当前 `AgentDescriptor` 没有该字段。 |
| `template` | 无 | 新增模板名，可空 | 仅 `managed_process` 填写；`host_session` 为 `None`。模板名规则见 5.3。 |
| `pid` | 无 | 新增整数，可空 | 受管进程当前进程号；`host_session` 为 `None`；未来启动复位与 `mark_offline` 时清空；自动重启后由谁更新见 9.2。 |
| `started_at` | 无 | 新增 `Timestamp`，可空 | 受管进程当前代启动时间，与 `pid` 同生命周期。 |
| `profile` | 必填，宿主 worker profile 名 | 保留；受管进程是否必须有对应 profile 待定 | `host_session` 仍必填；受管模式若模板不对应宿主 profile，可能需要允许为空或增加映射规则；见 9.2。 |
| `session_id` | 宿主 worker session 的 ACP 会话号 | 语义扩展为「worker session 的 ACP 会话号」，来源由 `source` 区分 | 仍要求 `idle` / `busy` 时非空、`offline` 可空；受管进程先建立 ACP 会话，再登记。 |

**`WorkerSource`（未来拟新增的枚举）**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `HOST_SESSION` | `str` | worker session 来自 runtime 宿主的多会话 ACP 入口 | `"host_session"` |
| `MANAGED_PROCESS` | `str` | worker session 来自 hub 按启动模板拉起的独立 ACP 子进程 | `"managed_process"` |

- 新增列必须有默认值或可空，使旧行能按 `host_session` 读取；先改 [datatype.md](../datatype.md) 4.5 / 4.6 与 [top_design.md](../top_design.md) 5.5，再改 [registry.md](registry.md) 与 [mcp.md](../mcp.md)。本期 datatype 不做 schema 迁移；恢复时的迁移按运维提案处理。
- 注册表接口不因未来模式而改变：`register` 仍由调度核心在 ACP 会话建立后调用；进程管理不直接写 `agents`。启动复位与 `mark_offline` 在清空 `current_task`、`session_id` 之外，未来一并清空 `pid` / `started_at`。

### 4.3 会话来源、目标点名与工具面

- 未来新增 `WorkerSource`（`host_session` / `managed_process`），作为 `agents` 与 `AgentDescriptor` 的字段；当前本期只有宿主 worker session 一种来源。
- 不新增 MCP 工具；本期 11 个工具名称与任务语义不变。`agent.list` 返回的在册 worker 快照按 4.2 增加可选字段；若要展示启动模板供 lead 点名，需在未来给 `AgentPage` 增加可选的模板列表字段，并先改 [mcp.md](../mcp.md) 与 [top_design.md](../top_design.md)。
- `task.assign.worker` 当前只接受在册 worker session 名或宿主 worker profile 名。未来扩展拟允许点名启动模板名作为第三类目标，由未来调度核心在「同模板空闲受管实例」与「新拉起一个受管进程」之间选择；这需要先改 [mcp.md](../mcp.md)、[top_design.md](../top_design.md) 与 [scheduler.md](scheduler.md)。
- 模板名、宿主 profile 名与在册 agent 逻辑名可能重名；未来需定义命名空间与优先级，见 9.2。

### 4.4 进程生命周期接口与装配

- 未来在 hub 新增进程管理部件与接口（见 5.4）；[top_design.md](../top_design.md) 需新增对应接口节，[structure.md](../structure.md) 需新增部件与通道，[assembly.md](assembly.md) 需初始化并在关闭时调用 `shutdown_all`。
- 调度核心未来增加「点名启动模板」的派发路径：拉起受管进程（`spawn`）→ 通过 ACP 客户端连接该进程并建立 worker session → 用扩展后的 `AgentDescriptor` 调 `register` → `occupy` → `prompt`；任一步失败时停止半成品进程，不留下没有会话的孤立进程。当前 golden 的登记时机不变：先有 ACP 会话，再登记 worker。
- ACP 客户端未来增加连接 hub 自拉子进程的路径：从进程管理取 `AgentChannel`，包装 stdin/stdout，发 `initialize` 与 `session/new`（继续使用 hub 的 MCP shim）；现有宿主多会话入口路径保留。
- 装配顺序拟在审计 → 任务账本 → 注册表之后、ACP 客户端与调度核心之前初始化进程管理，并保持 MCP 工具面最后启动；关闭时在调度核心停止接受新任务后调用 `shutdown_all`，再关闭 ACP 客户端与存储。具体顺序与接线以恢复时 [assembly.md](assembly.md) 与 [top_design.md](../top_design.md) 的修订为准。
- CLI 仍只保留 `run` 与 `mcp --stdio`；不新增用户入口或查询命令。

### 4.5 审计层

本期 `AuditRecord.layer` 只允许 `acp` / `mcp` / `sched` / `ledger` / `lead` / `decision` / `hub`，没有进程层。未来进程管理要记录成功变更，拟新增 `proc` 层与 `proc.spawn` / `proc.exit` / `proc.stop` / `proc.restart` 事件；这会先改 [top_design.md](../top_design.md) 5.23 与 [structure.md](../structure.md) 的审计表。替代方案是复用 `hub` 层，但会与 hub 层事件混在一起；倾向新增 `proc` 层，最终选择见 9.2。无论选哪种，审计 JSON Lines、哈希链、脱敏与成功才写的基本语义不变。

### 4.6 与 golden 的对应

**已按 golden 对齐**：当前稿与 [structure.md](../structure.md)、[top_design.md](../top_design.md)、[datatype.md](../datatype.md)、[mcp.md](../mcp.md)、[proposal.md](../proposal.md) 一致，不把任何未来字段、模板或进程管理写成当前事实。4.1–4.5 是启用未来模式所需的最小扩展清单；未完成这些 golden 修订前，本文内容不进入实现，也不出现在当前配置、MCP 返回或 SQLite schema 中。

## 5. 设计方向（非本期未来设计）

以下类型、接口、状态机、文件与日志都是未来设计，不是当前 golden 的数据类型或接口。它们不跨 MCP / ACP 线缆传输，恢复时随 golden 修订再定稿。

### 5.1 未来内部类型

**`AgentTemplate`（未来 hub 侧启动模板）**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `name` | `str` | 模板名，唯一，不得含 `#`；用于实例命名与目标点名 | 无 |
| `command` | `str` | 可执行程序名或绝对路径，不经 shell | 无 |
| `args` | `tuple[str, ...]` | 传给 `command` 的参数，逐项原样传入 | `()` |
| `cwd` | `str` | 工作目录；启动时解析成绝对路径且必须已存在 | 无 |
| `env` | `dict[str, str]` | 模板声明的环境变量；值用 `${宿主变量名}` 引用 hub 进程宿主环境或写非敏感常量，凭据值不写进配置 | `{}` |
| `role` | `str` | 仅 `worker` 可由本模式拉起；`lead` 仍由宿主提供 | `"worker"` |
| `spawn` | `bool` | 是否允许由 hub 拉起；`role = worker` 时必须为 `true`，`role = lead` 时必须为 `false` | `True` |
| `capabilities` | `tuple[Capability, ...]` | 能力标签，供 lead 选人与调度校验；登记时带入 `AgentDescriptor` | `()` |

只有 `role = worker && spawn = true` 的模板进入可拉起索引；`spawn = false` 的模板不拉起、不生成实例、不分配 `agent_id`。

**`ProcessState`（进程管理内部状态，不是任务状态）**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `STARTING` | `str` | 已占位，正在拉起或等待登记前检查 | `"starting"` |
| `READY` | `str` | 进程已拉起、通道可用；不表示 ACP 会话已建立或已登记 | `"ready"` |
| `EXITED` | `str` | 被主动停止且进程组已回收 | `"exited"` |
| `FAILED` | `str` | 拉起失败或异常退出、未继续运行时 | `"failed"` |

**`ProcessRecord`（进程管理内部记录，不落 SQLite）**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 实例名，格式 `模板名#n` | 无 |
| `template` | `AgentTemplate` | 拉起它的启动模板，重启时复用 | 无 |
| `state` | `ProcessState` | 当前代进程状态 | `ProcessState.STARTING` |
| `generation` | `int` | 第几代受管进程，重启加一 | `1` |
| `channel` | `AgentChannel \| None` | 当前代 stdio 通道；`cleanup` 后置 `None` | `None` |
| `pid` | `int \| None` | 当前代进程号 | `None` |
| `pgid` | `int \| None` | 当前代进程组号，等于 `pid` | `None` |
| `started_at` | `Timestamp \| None` | 当前代进程启动时间 | `None` |
| `exit_code` | `int \| None` | 最近一代归一化后的退出码 | `None` |
| `restarts` | `int` | 本代生命周期的自动重启次数 | `0` |
| `stop_requested` | `bool` | 是否收到主动停止，阻止重启 | `False` |
| `abandoned` | `bool` | 拉起失败正在回滚，退出时不写审计与上报 | `False` |
| `shutting_down` | `bool` | hub 正在关闭，退出时不重启、不上报 | `False` |
| `exit_reported` | `bool` | 本代退出是否已处理，保证幂等 | `False` |
| `updated_at` | `Timestamp` | 最近一次变更时间 | 无 |

**`ProcessInfo`（进程管理对外的只读快照）**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 实例名 | 无 |
| `template` | `str` | 启动模板名 | 无 |
| `state` | `ProcessState` | 当前进程代状态 | 无 |
| `pid` | `int \| None` | 当前进程号；未拉起或已回收为 `None` | `None` |
| `started_at` | `Timestamp \| None` | 当前代启动时间 | `None` |
| `exit_code` | `int \| None` | 最近归一化退出码 | `None` |
| `restarts` | `int` | 自动重启次数 | `0` |
| `command` | `str` | 打码后的命令行，用于排障 | 无 |

`ProcessInfo` 只用于 hub 内部与未来可能的只读查看入口，不新增 MCP 工具；是否把其中的 `pid` / `started_at` 暴露到 `agent.list`，见 9.2。

**`LaunchPlan`（未来内部启动计划）**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 目标实例名 | 无 |
| `argv` | `tuple[str, ...]` | `(command, *args)`，不经 shell | 无 |
| `env` | `dict[str, str]` | 实际传给子进程的环境，含基础键与解析后的模板 `env` 值；只存在于内存 | `{}` |
| `env_key_names` | `tuple[str, ...]` | 注入的环境变量键名，写审计与日志用 | `()` |
| `cwd` | `str` | 已解析成绝对路径的工作目录 | 无 |
| `command_display` | `str` | 打码后的命令行，进 `ProcessInfo.command` 与日志 | 无 |
| `stderr_path` | `str` | 本代 stderr 日志路径 | 无 |

**`AgentChannel`（未来进程管理与 ACP 客户端之间的通道句柄）**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 通道属于哪个实例 | 无 |
| `stdin` | `BinaryIO` | 子进程标准输入的原始二进制写端 | 无 |
| `stdout` | `BinaryIO` | 子进程标准输出的原始二进制读端 | 无 |
| `generation` | `str` | 代际标识，建议 `{pid}-{started_at}` | 无 |
| `cwd` | `str` | 当前代工作目录 | 无 |
| `started_at` | `Timestamp` | 当前代启动时间 | 无 |

`AgentChannel` 只在记录处于 `ready` 时由 `channel(agent_id)` 返回；原始管道句柄归进程管理所有，调用方只包装、不关闭，由 `cleanup` 统一关闭。

**`PidStamp`（pid 文件内容）**

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 记录名 | 无 |
| `pid` | `int` | 子进程号 | 无 |
| `pgid` | `int` | 进程组号，应等于 `pid` | 无 |
| `boot_id` | `str` | 宿主本次启动的 UUID，来自 `/proc/sys/kernel/random/boot_id` | 无 |
| `started_at` | `Timestamp` | 进程启动时间 | 无 |
| `argv_hash` | `Sha256` | `/proc/<pid>/cmdline` 规范化后的摘要 | 无 |
| `cwd` | `str` | 工作目录，排障用 | 无 |

`PidStamp` 用原子写落盘；读取时解析失败按陈旧文件处理，不杀进程。

### 5.2 模板展开与凭据

一次拉起前，进程管理按下列顺序展开模板：

1. **确认模板可拉起**：模板必须来自启动时装载的索引，且 `role = worker && spawn = true`；否则返回 `invalid_argument`，不占位、不拉起、不分配实例名。
2. **分配实例名**：调用方传入 `agent_id` 则使用传入值；为空时依次尝试 `模板名#1`、`模板名#2`……直到没有存活实例。模板名不得含 `#`；同一模板可有多个实例，共享模板配置；实例名同时充当进程管理的记录键。
3. **展开 argv**：`argv = (template.command, *template.args)`，不经过 shell，不做变量替换、通配符展开与引号解析；`command` 必须是 PATH 可解析的程序名或绝对路径；参数含 `\0`、`\n`、`\r` 时返回 `invalid_argument`，防止日志与审计被换行注入。
4. **解析工作目录**：相对路径按 hub 启动目录解析成绝对路径；必须是已存在的目录，不自动创建；不存在或不可进入返回 `invalid_argument`。
5. **装配环境与凭据**：从 hub 宿主环境取固定基础键（PATH、HOME、USER、LOGNAME、LANG、LC_ALL、LC_CTYPE、TZ、TMPDIR、XDG_CONFIG_HOME、XDG_CACHE_HOME），再按模板 `env` 逐项解析 `${宿主变量名}` 引用或取非敏感常量；键名必须匹配 `^[A-Za-z_][A-Za-z0-9_]*$`，重复去重；宿主缺少被引用的变量时返回 `invalid_argument` 并点名，不静默降级；空字符串是合法值，与「不存在」区分。
6. **生成打码命令行**：由 `argv` 拼出对外展示的 `command`，对疑似凭据的参数打码；`env` 的值不进入任何字符串表示。

凭据规则：

- 模板 `env` 里凭据只出现宿主环境引用（`${VAR}`），绝不出现凭据字面值；值只在 hub 启动子进程时从宿主环境读取，存在于内存与子进程环境中。
- 值不写 `records`、不写 pid 文件、不写 stderr 日志、不写审计、不写 `ProcessInfo.command`，也不进 pid 文件；日志与审计只出现键名，这样能看出「用了哪份凭据」但看不出值。
- 疑似凭据的 argv 参数（如 `--token=…`、`--api-key=…`、`*_KEY=…`）在 `ProcessInfo.command` 中替换为 `<redacted>`；不做 shell 引号还原。

### 5.3 实例命名与模板索引

- **模板索引**：启动时从 hub 配置装载，按模板名查；运行期只读（热重载见 5.10）。只收 `role = worker && spawn = true` 的模板；模板名重复、数量超限、必填字段为空或 `role` / `spawn` 取值非法时直接报错退出，不带着半套模板服务。
- **实例命名**：统一为 `模板名#n`；模板名不得含 `#`；`agent_id` 可显式传入，也可由进程管理分配。一个 `agent_id` 同时最多一个存活进程组；同名再拉起返回 `conflict`，不复用已有进程。
- **多实例与上限**：一个模板可拉起多个实例；默认不设每模板实例上限，只受全局 `max_processes` 约束；是否增加每模板上限见 9.2。
- **存放**：启动模板仍从 hub 配置装载，不新建 SQLite 模板表；是否未来落库见 9.2。
- **目标点名**：未来若按模板点名，调度核心先找同模板的空闲受管实例，没有才调用 `spawn`；这是未来调度核心的扩展，进程管理只负责按模板拉起和按实例名回收（见 4.3）。

### 5.4 未来接口

以下均为非本期未来接口；恢复时先补进 [top_design.md](../top_design.md)，再让 [scheduler.md](scheduler.md)、[acp_client.md](acp_client.md)、[assembly.md](assembly.md) 按新接口接线。代码块只列签名。

```python
spawn(template: AgentTemplate, reason: str, meta: RequestMeta,
      agent_id: AgentId | None = None) -> ProcessInfo
stop(agent_id: AgentId, reason: str, meta: RequestMeta) -> Ack
status(agent_id: AgentId) -> ProcessInfo | None
channel(agent_id: AgentId) -> AgentChannel | None
on_exit(agent_id: AgentId, exit_code: int) -> None  # 监督线程内部回调
shutdown_all() -> Ack  # hub 关闭流程内部入口
```

| 接口 | 调用方 | 行为与返回 | 错误与约束 |
| --- | --- | --- | --- |
| `spawn` | 未来扩展的调度核心 | 校验模板与容量、分配实例名、拉起进程组并装配 stdio、写 pid 文件、启动监督线程，返回 `ProcessInfo(ready)`；不创建 ACP 会话、不登记 worker | `invalid_argument` / `conflict` / `unavailable` / `internal`；失败回滚进程、管道、pid 文件与占位记录 |
| `stop` | 未来扩展的调度核心、hub 关闭流程 | 置停止标记，对进程组发 `SIGTERM`，宽限后升级 `SIGKILL`，等进程被回收后返回 `Ack`；不关闭 ACP 会话、不改注册表或任务 | `not_found` / `invalid_argument`（`reason` 过长）/ `unavailable`（回收超时或 hub 正在关闭）/ `internal`；重复调用共享同一终止过程 |
| `status` | hub 内部、未来只读查看入口 | 返回当前记录的只读快照；无记录返回 `None`；不触碰 `/proc`、不发信号、不写审计 | 无业务错误；未预期异常为 `internal` |
| `channel` | 未来扩展的 ACP 客户端 | 记录为 `ready` 时返回当前代 `AgentChannel`；否则返回 `None`；只读，不创建、不关闭、不改记录 | 原始 stdout/stdin 归进程管理所有，调用方不得关闭；不解析 ACP 消息 |
| `on_exit` | 监督线程 | 归一化退出码，做资源清理、写退出审计、按策略判定重启；每代只处理一次 | 监督线程内部回调，不是外部接口；重复通知幂等 |
| `shutdown_all` | hub 关闭流程 | 回收全部存活进程组：先 `SIGTERM`，再 `SIGKILL`；不重启、不写注册表或调度核心 | 内部入口；关闭期间 `spawn` 返回 `unavailable`；不能回收的只记日志，不无限等待 |

`spawn` 的 `ready` 只表示进程已拉起、通道可用、pid 文件已写；不表示 ACP `initialize`、`session/new`、`register` 或 `occupy` 完成。这些后续步骤由未来的调度核心与 ACP 客户端完成（见 4.4 与 5.12 的时序）。当前本期没有这些接口。

### 5.5 进程生命周期与状态机

允许的未来迁移：

| 当前 | 动作 | 下一 | 触发者 | 说明 |
| --- | --- | --- | --- | --- |
| 无记录 | `spawn` 占位 | `starting` | 调度核心 | 写占位记录，`pid = None`，记本代追踪号 |
| `starting` | 拉起成功、通道可用 | `ready` | `spawn` | 写 pid、pgid、`started_at`，`restarts = 0` |
| `starting` | 拉起或写 pid 文件失败 | `failed` | `spawn` | 回滚并删除占位；进程无法回收时保留 `failed` 记录 |
| `starting` | 收到 `stop` | `starting`（带 `stop_requested`） | 调度核心 / 关闭流程 | 等 pid 出来后按 5.6 与 5.8 终止 |
| `ready` | 主动 `stop` 后退出 | `exited` | `stop` + `on_exit` | 记 `exit_code`，不重启 |
| `ready` | 未 `stop` 的异常退出 | `failed` | `on_exit` | 即使退出码为 0 也按异常处理，进入重启判定 |
| `ready` | 自动重启开始 | `starting` | `on_exit` | `generation + 1`、`restarts + 1`，旧 pid 清空 |
| `exited` / `failed` | 显式 `spawn` | `starting` | 调度核心 | 新一代，`restarts` 清零 |
| `starting` / `ready` | 停止期间新的 `spawn` | 拒绝 `conflict` | — | 等停止完成或改用别的 `agent_id` |

硬约束与边界：

- **一个 `agent_id` 同时只有一个存活进程组**：同名记录处于 `starting` 或 `ready` 时 `spawn` 一律 `conflict`；`failed` 但 `pid` 非空（上次没能回收）也按仍有进程处理，先 `stop` 再重建。
- **只有 `on_exit` 能把记录改为 `exited` / `failed`**；`stop` 只写 `stop_requested`，拉起失败由 `spawn` 写 `failed` 或删除占位。
- **退出只处理一次**：`exit_reported` 置位后重复的 `on_exit` 直接返回，不重复清理、不重复重启、不重复审计。
- **停止期间拒绝拉起**：`stop_requested` 或 `shutting_down` 为真时，`spawn` 返回 `conflict` / `unavailable`，避免「刚停一半又拉起」。
- **重启不复活会话**：重启只换进程与 `generation`；旧 ACP 会话作废，不重建 worker session、不重放轮次、不重新登记；后续是否需要新会话见 9.2。
- **进程管理不写注册表、任务账本或调用调度核心**：受管进程退出导致 ACP 会话断开时，由 ACP 客户端调用 `on_session_closed`，调度核心按本期语义把 worker 置 offline、活动任务置 failed 并写 lead 触发。进程管理只负责进程资源、pid 文件、日志与进程级重启。
- **不解析 ACP**：进程管理不读 stdout 的 JSON-RPC 帧，不发 `initialize` / `session/new` / `session/prompt`，不做协议版本与能力协商；这些是 ACP 客户端的职责。
- **不判定任务**：不知道任务号、目标、截止时间与验收标准，也不把退出码翻译成任务状态；任务命运只由调度核心按本期账本语义决定。
- **不管理会话**：不持有 `SessionId`、不调 `session/close`、不判断轮次是否结束；`session/close` 只回收会话，进程回收由调度核心或关闭流程调用 `stop`。
- **不托管 lead**：不拉起 lead session；`role = lead` 或 `spawn = false` 的模板不进入可拉起索引，即使被传入 `spawn` 也返回 `invalid_argument`。
- **不长期持有凭据**：环境变量值只在展开与拉起期间存在于内存与子进程环境，随后丢弃；不写记录、不写 pid 文件、不写日志、不写审计。

`spawn` 失败时固定回滚：杀进程组、关闭管道、删除 pid 文件、删除占位记录，返回调用方对应的错误；不留下「进程还在但没人持有」的中间态。回滚退出不写审计、不重启。

### 5.6 stdio、进程组与日志

**进程组**：

- 拉起时使用 `Popen(start_new_session=True)`（等价于让子进程 `setsid`），使子进程成为新会话首进程，进程组号 `pgid = pid`；hub 不在这个组里。
- 停止与清理一律对进程组发信号（`killpg`），不只杀 `pid`，这样 Agent 自己拉起的工具进程随组回收；不使用 shell，不把 hub 放进同一进程组，不对 `-1` 或按名字 `pkill`。
- 管道是阻塞的：ACP 客户端读得慢时子进程会阻塞在写 stdout，这是协议层背压；进程管理不额外加缓冲、不丢弃字节。

**stdio 分配**：

| 流 | 去向 | 规则 |
| --- | --- | --- |
| stdin | `AgentChannel.stdin` | 原始二进制写端；ACP 客户端包装后写，进程管理不写，避免抢写 |
| stdout | `AgentChannel.stdout` | 原始二进制读端；ACP 客户端包装后读，一行一条 JSON-RPC 帧；进程管理不读、不解析、不落日志，避免拆坏帧 |
| stderr | 监督线程 → `state/logs/<agent_id>.log` | 原始字节；不继承 hub 的 stderr，不并进 stdout |

- stderr 不并进 stdout：stdout 是 ACP 的 JSON-RPC 通道，混入人类可读日志会让 ACP 客户端解析失败。
- stderr 不继承 hub：hub 的 stderr 是运维日志，混入 Agent 输出会污染告警与审计兜底文件。
- 原始管道句柄归进程管理所有：ACP 客户端的 `close` 只释放自己包装出的 `StreamReader` / `StreamWriter`，不关闭底层 fd；`cleanup` 在退出或回滚时统一关闭，重复关闭不报错。

**日志（未来设计）**：

| 路径 | 内容 | 权限 | 说明 |
| --- | --- | --- | --- |
| `state/logs/<agent_id>.log` | 当前代 stderr 原始字节 | 文件 `0600`、目录 `0700` | 不解析、不改编码、不加 hub 日志前缀 |
| `state/logs/<agent_id>.log.1` … `.2` | 轮转后的旧代日志 | 同上 | 最多保留 `stderr_log_keep` 份，更旧的删除 |

- 每次 `spawn` / 重启开启新一代日志：当前文件非空时把 `.1` 挪到 `.2`、当前文件挪到 `.1`，再打开新的 `state/logs/<agent_id>.log`；保留份数达到上限时删除最旧文件。
- 运行中由监督线程按累计字节数轮转：达到 `stderr_log_max_bytes` 就关闭、平移、重新打开；轮转在监督线程内完成，不阻塞事件循环。
- 不做按日切分、不做压缩、不解析行；日志含 Agent 的工具输出与错误栈，按敏感数据处理：不进审计、不进任务正文、不打印到 hub 的标准错误。
- stderr 日志的价值在排障，不是业务状态；日志丢失或轮转失败不回滚进程状态，只记应用日志。

### 5.7 pid 文件、启动扫描与孤儿清理

**pid 文件（未来设计）**：

- 路径 `state/run/agents/<agent_id>.pid`；目录 `0700`、文件 `0600`；内容为一行 `PidStamp` 的规范 JSON。
- 用「写临时文件 + `rename`」原子替换，避免崩溃留下半行 JSON；读侧遇到解析失败按陈旧文件处理，不杀进程。
- 拉起成功后原子写；正常退出或停止时删除；崩溃后由启动扫描消费。

**启动扫描（未来设计）**：

hub 启动时，在接受新 `spawn` 之前遍历 `state/run/agents/*.pid`，按下列校验处理；全部匹配才判定为上一代 hub 的进程组：

| 校验项 | 不匹配时 |
| --- | --- |
| 文件能解析成 `PidStamp` | 删除文件，不杀 |
| `boot_id` 等于当前 `/proc/sys/kernel/random/boot_id` | 跨重启的陈旧文件，删除，不杀 |
| `/proc/<pid>` 存在，且其 `pgid` 等于记录值 | 进程已不在或组号不符，删除，不杀 |
| `/proc/<pid>/stat` 的启动时间与记录一致 | pid 已被复用，删除，不杀 |
| `/proc/<pid>/cmdline` 的摘要等于 `argv_hash` | 同名不同命令，删除，不杀 |
| 以上全部匹配 | 对进程组 `killpg(SIGTERM)`，等 `shutdown_grace_s` 后 `killpg(SIGKILL)`，删除 pid 文件，写 `proc.stop(source = orphan_sweep)` |

- 为什么用 pid 文件而不是扫全进程：只处理自己写过的记录，范围确定；五重校验把 pid 复用与「别的 hub 实例」挡在外面。
- 为什么不按名字杀：进程名在机器上很常见，按名字匹配会误杀；pid 文件里没有记录的一律不碰。
- 为什么在启动时清理：清理发生在接受新 `spawn` 之前，避免同一 `agent_id` 出现两个进程组；hub 崩溃时子进程的 stdio 关闭，通常自行退出，少数卡住的进程组由下次启动清理。
- 只支持单机：`boot_id` 与 `/proc` 校验在跨机器共享状态目录时不成立；跨机器部署不在此设计范围。

**关闭顺序（未来设计）**：

1. 置全局 `shutting_down`，之后的 `spawn` 一律 `unavailable`。
2. 对全部存活记录置 `shutting_down`、`stop_requested`，并发对进程组发 `SIGTERM`；等 `shutdown_grace_s`。
3. 未退出的升级 `SIGKILL`，等 `kill_wait_s`；仍未回收的只记日志，不无限等待。
4. 监督线程的 `on_exit` 在关闭期间只做清理与状态落定，**不重启、不写注册表、不调调度核心**（这两者随后随 hub 关闭；启动复位会把旧行置 offline）。
5. 删除 pid 文件；`proc.stop` 审计尽力投递，投递失败不阻塞退出；进程管理不 flush 审计，审计 flush 由 hub 入口在进程管理关闭之后统一做。

### 5.8 异常退出与重启

- **退出码归一化**：正常返回码 `C` 取 `C`；被信号 `N` 终止取 `128 + N`（与 shell 惯例一致）；因此 `SIGTERM` 是 `143`、`SIGKILL` 是 `137`。审计里可另记原始 `signal` 字段，`ProcessInfo.exit_code` 只放归一化值。
- **退出处理顺序**：监督线程 `waitpid` 返回后，先排空 stderr、归一化退出码并调 `on_exit`；`on_exit` 校验幂等 → 落 `exited` / `failed` → `cleanup`（关闭管道、删除 pid 文件）→ 写 `proc.exit` 审计 → 重启判定。进程管理不在此路径调用注册表、任务账本或调度核心。
- **重启条件**：只对「没有主动 `stop`、没有处于 `shutting_down`、不是回滚、次数未满」的异常退出重启；主动停止、关闭与回滚都不重启。
- **退避与次数**：默认按 1 / 2 / 4 秒退避，单代自动重启次数上限为 3（配置见 5.9）；`restarts` 到上限后停止重启，记录保持 `failed`。
- **换代**：重启只换进程与 `generation`，复用同一个 `agent_id`；新的进程组、pid 文件、stdio 与 stderr 日志都换代，旧 `AgentChannel` 失效。
- **不恢复会话与任务**：重启不重建 ACP 会话、不重放轮次、不重发 prompt、不重新登记 worker、不重派任务；旧会话断开后的 worker 离线、活动任务失败与 lead 触发，仍由 ACP 客户端回调与调度核心按本期 golden 语义处理。重启后的新进程何时被重新接入会话与登记，见 9.2。
- **启动时恢复口径**：hub 启动时 `agents` 旧行按本期规则置 `offline`、清空占用与会话号；未来一并清空 `pid` / `started_at`。不自动重新附加 runtime 宿主中的旧 session，也不自动重新创建受管进程的 ACP 会话；需要时由调度核心重新拉起或请求创建。

### 5.9 进程配置、配额与错误映射

| 字段 / 资源 | 未来默认 / 上限 | 超限 / 失败行为 |
| --- | --- | --- |
| `max_processes` | 同时存活进程数上限，默认 `32` | 达到上限时 `spawn` 返回 `unavailable`，不排等待队列 |
| `command` | 4096 B | `invalid_argument` |
| 单个 `args` 元素 | 4 KiB | `invalid_argument` |
| `args` 数量 | 32 | `invalid_argument` |
| `env` 条目数 | 32；每个键名 128 B，引用值 512 B | `invalid_argument` |
| 模板 `capabilities` | 16 个标签，每个 1..64 字符（与注册表能力上限对齐） | `invalid_argument` |
| `cwd` | 4096 B，且必须已存在 | `invalid_argument` |
| `reason` | 512 B | `invalid_argument` |
| 启动模板数量 | 64；模板名唯一且不含 `#` | 配置校验失败，启动报错退出 |
| pid 文件 | 4 KiB | 写失败按拉起失败回滚；`spawn` 返回 `unavailable` |
| 单代 stderr 日志 | 10 MiB 轮转，保留 2 份 | 轮转并删除最旧文件 |
| 自动重启次数 | `max_restarts`，默认 `3` | 停止重启，记录置 `failed` |
| 停止宽限 | `stop_grace_s` 默认 `5` 秒，`kill_wait_s` 默认 `2` 秒 | 回收超时映射为 `unavailable`，记录保留，等下次 `stop` 或启动清理 |
| 关闭宽限 | `shutdown_grace_s` 默认 `2` 秒 | 未回收的只记日志，不无限等待 |

错误映射（只使用本期已有的错误码，不新增）：

| 错误码 | 触发点（未来进程管理） |
| --- | --- |
| `invalid_argument` | 模板字段非法、模板不在索引、`role` / `spawn` 不满足可拉起条件、`cwd` 不存在、`env` 引用缺失、argv 含控制字符、配额超限、`reason` 超长 |
| `not_found` | `stop` 的 `agent_id` 没有记录 |
| `conflict` | 同名进程存活或正在停止；停止进行中再次 `spawn` |
| `unavailable` | 存活数达上限；`fork` / 管道 / pid 文件失败；`SIGKILL` 后仍未回收；hub 正在关闭 |
| `internal` | 未预期异常 |

进程管理不使用 `timeout` 与 `denied`：`stop` 的等待超时映射成 `unavailable`，因为它意味着进程可能还活着；进程管理不认证、不鉴权，调用方是进程内固定部件。`timeout` / `denied` 仍由 ACP 与权限层使用，不因本部件改变。

### 5.10 模板热重载（未来可选）

- 热重载是未来模式的可选增强，不是本期能力，也不是独立子进程模式落地的必要条件；是否实现与语义见 9.2。
- 拟由装配层监听配置变更，重新读取并校验模板；只有全部校验通过才替换索引。校验失败时保留上一套模板，记录错误并暴露给人，不把半套模板投入使用。
- 在飞进程继续使用拉起时的模板；重启仍按记录里保存的模板重新展开（5.8），但重新展开会按当前配置再次校验。新拉起使用新模板。
- 模板名不可重载为同名的不同角色或不可拉起状态；删除仍被存活实例引用的模板需要明确策略（允许已存在实例继续运行还是拒绝删除），留给 9.2。
- 热重载不经过 MCP，不新增工具、不写 SQLite 模板表；配置中的凭据仍只写键名。

### 5.11 设计结构（非本期）

图 1 是未来独立子进程模式的边界与数据流；图中标注「未来」「非本期」的部件与字段在恢复前都不存在。箭头表示数据流，返回数据沿对应请求返回。

```mermaid
flowchart LR
    SCH["调度核心（未来扩展）<br/>点名启动模板，调用 spawn / stop / status"]
    SHUT["hub 关闭流程（未来扩展）<br/>shutdown_all"]
    TPL["启动模板索引（非本期新增）<br/>来自 hub 配置"]
    PM["进程管理（非本期新增部件）<br/>模板展开、进程组、stdio、pid 文件、监督"]
    ACPC["ACP 客户端（未来扩展）<br/>连接宿主多会话入口与受管子进程"]
    PROC["受管 ACP 子进程（非本期新增）<br/>每进程独立 stdio 与进程组"]
    REG["注册表（未来字段扩展）<br/>source / template / pid / started_at"]
    AUD["审计日志（未来扩展 proc 层）"]

    SCH -->|"spawn / stop / status"| PM
    PM -->|"ProcessInfo / Ack"| SCH
    SHUT -->|"shutdown_all"| PM
    PM -->|"Ack"| SHUT
    TPL -->|"AgentTemplate"| PM
    PM -->|"按模板名查询"| TPL
    PM -->|"启动 / 回收进程组"| PROC
    PROC -->|"退出通知（waitpid）"| PM
    ACPC -->|"initialize / session/new / session/prompt"| PROC
    PROC -->|"session/update / request_permission"| ACPC
    SCH -->|"请求接入受管 worker"| ACPC
    ACPC -->|"SessionHandle"| SCH
    ACPC -->|"channel(agent_id)"| PM
    PM -->|"AgentChannel(stdin/stdout)"| ACPC
    SCH -->|"register / occupy"| REG
    REG -->|"Ack"| SCH
    PM -->|"emit(proc.*)"| AUD
    REG -->|"emit(registry.*)"| AUD
```

### 5.12 时序：受管 worker 的拉起与接入（非本期）

过程：未来模式下一次按启动模板拉起受管进程、接入 ACP 会话并登记；调用方：未来扩展的调度核心；输入：启动模板、原因、`RequestMeta`；输出：`ProcessInfo(ready)`、`SessionHandle` 与登记后的 `AgentDescriptor`。以下步骤均为非本期未来设计。

```mermaid
sequenceDiagram
    autonumber
    participant S as 调度核心（未来扩展）
    participant P as 进程管理（非本期）
    participant T as 启动模板索引
    participant A as 审计日志
    participant I as ACP 客户端（未来扩展）
    participant C as 受管 ACP 子进程
    participant R as 注册表（字段扩展）

    S->>P: spawn(template, reason, meta)
    P->>T: 按模板名查找启动模板
    T-->>P: AgentTemplate
    P->>P: 展开 argv / cwd / env，分配实例名
    P->>P: 装配独立 stdio 与进程组，拉起子进程
    P->>P: 写 pid 文件并启动监督线程
    P->>A: emit(proc.spawn)
    P-->>S: ProcessInfo(ready)
    S->>I: 请求接入该受管 worker
    I->>P: channel(agent_id)
    P-->>I: AgentChannel(stdin/stdout, generation)
    I->>C: initialize / session/new（带 MCP shim）
    C-->>I: SessionHandle(session_id)
    I-->>S: SessionHandle
    S->>R: register(AgentDescriptor，含 source / template / pid / started_at / session_id)
    R-->>S: Ack
    S->>R: occupy(agent_id, task_id, meta)
    R-->>S: true / false
    S->>I: prompt(session, brief, meta, task_id)
    I->>C: session/prompt(text)
```

1. 调度核心在 lead 点名启动模板、且确认没有同模板空闲受管实例后，把该模板、原因 `reason`、本次 `RequestMeta` 与可选 `agent_id` 交给 `spawn`；输入是模板对象与调用信息，输出进入模板校验。
2. `spawn` 用模板名查启动模板索引，确认模板确实由装配层装载且可拉起（`role = worker && spawn = true`），而不是调用方随手构造的对象。
3. 索引返回命中的 `AgentTemplate`，或 `None`；`None` 时 `spawn` 返回 `invalid_argument`，不进入占位、不拉起；命中模板的 `role` / `spawn` 不满足时已在第 2 步被拒绝。
4. `spawn` 展开模板：按 5.2 组装 argv、解析 `cwd`、解析模板 `env` 的宿主环境引用；`agent_id` 为空时按 `模板名#n` 分配未占用实例名；输出 `LaunchPlan` 与实例名。
5. `spawn` 装配本代独立 stdin/stdout/stderr 管道与进程组，拉起子进程；输出 `Popen` 的 pid、pgid 与 stdio；拉起失败则回滚并返回错误。
6. `spawn` 写入 pid 文件并启动监督线程，输出本代进程的 pid、启动时间与监督句柄；pid 文件写失败按拉起失败回滚。
7. `spawn` 向审计日志投递 `proc.spawn`（未来 `proc` 层），记模板名、实例名、pid、工作目录、`env_key_names` 键名、打码命令行与原因；投递入队即返回。
8. `spawn` 把 `ProcessInfo(ready)` 返回给调度核心；此时进程、通道与 pid 文件已就绪，但尚未建立 ACP 会话、尚未登记。
9. 调度核心请求未来扩展的 ACP 客户端接入这个受管 worker，携带实例名与本次 `RequestMeta`；这一步不创建 ACP 会话，只触发连接。
10. ACP 客户端向进程管理调用 `channel(agent_id)`，取当前代的通道句柄。
11. 进程管理在记录为 `ready` 时返回 `AgentChannel`（原始二进制 stdin/stdout、`generation`、`cwd`、`started_at`）；否则返回 `None`，由 ACP 客户端使本次接入失败。
12. ACP 客户端用事件循环包装原始管道，经子进程自己的 stdio 发送 `initialize` 与 `session/new`（继续携带指向 hub 的 MCP shim）；输出到子进程的协议帧。
13. 受管子进程完成握手并创建内部 ACP 会话，返回 `SessionHandle(session_id)`；这一步发生在子进程自身，不经过 runtime 宿主多会话入口。
14. ACP 客户端把 `SessionHandle` 交回调度核心，供登记使用。
15. 调度核心以第 8 步的进程信息、第 13 步的 `session_id` 与第 3 步的模板能力，构造扩展后的 `AgentDescriptor`（`source = managed_process`、`template`、`pid`、`started_at` 等字段），调用注册表 `register`；输出持久化的 `agents` 行。
16. 注册表返回 `Ack`；若返回 `conflict` / `invalid_argument`，由调度核心按未来派发补偿处理（必要时调用 `stop` 回收该进程），进程管理不在此处重试登记。
17. 调度核心在登记成功后调用 `occupy(agent_id, task_id, meta)`，准备把任务占用写进注册表。
18. 注册表返回 `true` 或 `false`；`false` 表示已被占用或已离线，由调度核心按未来派发规则处理，不在进程管理里判定。
19. 调度核心调用 ACP 客户端 `prompt(session, brief, meta, task_id)`，把任务交给受管 worker，并进入任务状态迁移与等待（任务状态机与本期一致）。
20. ACP 客户端经第 11 步的通道向子进程发送 `session/prompt(text)`；子进程开始执行，后续结果仍由 worker 通过 `task.complete` 走本期任务语义。

### 5.13 时序：退出、收尾与重启判定（非本期）

过程：未来模式下一次受管进程异常退出后的两端收尾与进程级重启判定；调用方：监督线程（进入进程管理）与 ACP 客户端（观察会话断开）；输入：退出码与进程记录；输出：进程资源回收、审计、可选的下一代进程。以下步骤均为非本期未来设计；进程管理与 ACP 客户端对同一次退出各自收尾，顺序不作强约束。

```mermaid
sequenceDiagram
    autonumber
    participant C as 受管 ACP 子进程
    participant P as 进程管理.on_exit（监督线程）
    participant A as 审计日志
    participant I as ACP 客户端（未来扩展）
    participant S as 调度核心（未来扩展）
    participant R as 注册表（字段扩展）
    participant T as 启动模板索引

    C-->>P: 进程退出（waitpid 返回 exit_code）
    P->>P: 归一化 exit_code，置 exited / failed，exit_reported 幂等
    P->>P: cleanup：关闭管道、删除 pid 文件
    I->>S: on_session_closed(agent_id, session_id, reason)
    S->>R: mark_offline(agent_id, reason, meta)
    R-->>S: Ack
    S->>S: 若仍持活动任务：置 failed 并写 lead 触发；不自动重建 session、不自动重派
    P->>A: emit(proc.exit)
    P->>P: 判定是否重启（stop_requested / shutting_down / abandoned / 次数）
    alt 需要重启
        P->>T: 重新展开记录中的启动模板
        T-->>P: LaunchPlan
        P->>P: 按退避等待，generation + 1、restarts + 1，拉起新进程组
        P->>A: emit(proc.restart)
    else 不重启
        Note over P: 保持 exited / failed；不恢复 ACP 会话与任务
    end
```

1. 受管子进程退出，监督线程的 `waitpid` 返回原始退出状态；输入是进程走完的退出码与信号，输出进入归一化与幂等校验。
2. 进程管理把退出码归一化为 `exit_code`（正常返回码或 `128 + signal`），在锁内读 `ProcessRecord` 并校验 `exit_reported`；置 `exited`（有 `stop_requested` 或关闭中）或 `failed`（其他异常退出），重复通知在这里被挡掉。
3. 进程管理执行 `cleanup`：关闭当前代 stdin/stdout/stderr 管道，删除 `state/run/agents/<agent_id>.pid`，释放进程组句柄；输出本代资源已回收；此路径不写注册表、不改任务。
4. 同一子进程退出使 ACP 客户端读到 stdio EOF，ACP 客户端按本期 golden 回调调度核心 `on_session_closed(agent_id, session_id, reason)`；输入是它持有的会话号与断开原因，输出是会话关闭通知。
5. 调度核心收到会话关闭，按本期语义调用注册表 `mark_offline(agent_id, reason, meta)`；若未来接入了 `pid` / `started_at` 扩展列，此调用一并清空它们。
6. 注册表返回 `Ack`；失败只记日志，不改变已经发生的进程回收。
7. 调度核心按本期 golden 处理任务与占用：若该 worker 仍持活动任务，将任务置 `failed` 并写 lead 触发；不自动重建 session、不自动重派，改派由 lead 决定。
8. 进程管理向审计日志投递 `proc.exit`（未来 `proc` 层），记 `agent_id`、归一化退出码、信号、`stop_requested`、`generation` 与是否重启；输入是第 2 步的记录。
9. 进程管理判定是否重启：检查 `stop_requested`、`shutting_down`、`abandoned` 与 `restarts < max_restarts`；任一不满足即进入「不重启」，否则进入「需要重启」。
10. 需要重启时，进程管理用记录里的模板名重新从当前模板索引展开，输入是启动模板，输出进入重新校验；模板缺失、字段非法或凭据缺失时记录置 `failed`，不再重试。
11. 模板索引返回新的 `LaunchPlan`，含当期宿主环境的凭据值（仅内存）与重新解析的 argv、`cwd`、`env_key_names`。
12. 进程管理按退避秒数等待，`generation + 1`、`restarts + 1`，以新进程组、新 stdio、新 pid 文件拉起新一代并启动监督线程；输出新的 `pid` / `started_at` / `AgentChannel`，但不创建 ACP 会话、不登记注册表。
13. 进程管理向审计日志投递 `proc.restart`（未来 `proc` 层），记 `agent_id`、`generation`、`restarts`、退避秒数与新 pid；新进程此后由未来的调度核心在需要时重新接入并建立新的 worker session（见 9.2），不自动恢复旧会话与任务。

图中第 4–7 步（ACP 客户端与调度核心的会话/任务收尾）与第 8–13 步（进程管理的进程收尾与重启）是同一退出触发的两条独立收尾线；进程管理不直接调用注册表、任务账本或调度核心，避免与 ACP 客户端回调重复处理同一次退出。

## 6. 依赖与调用方向（非本期）

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| 未来扩展的调度核心 → 进程管理 | `spawn` / `stop` / `status` | 同步调用 | 点名启动模板时拉起受管进程；回收资源时停止；读取进程快照。`spawn` 返回 `ready` 不等于会话已建；调度核心随后通过 ACP 客户端建会话并调注册表登记。 |
| ACP 客户端（未来扩展）→ 进程管理 | `channel(agent_id)` | 同步只读 | 取当前代 `AgentChannel` 包装受管子进程的 stdin/stdout；只读、不得关闭底层句柄；`close` 只关闭会话，不停止进程。 |
| hub 关闭流程 → 进程管理 | `shutdown_all()` | 同步 | 回收全部存活进程组；不重启、不写注册表或调度核心。 |
| ACP 客户端 → 调度核心 | `on_session_closed` | 回调（本期已有） | 受管进程退出导致 ACP 会话断开时，按本期链路把 worker 置 offline、活动任务置 failed、写 lead 触发；进程管理不直接改任务或会话。 |
| 进程管理 → 审计日志 | `emit(AuditRecord)` | 单向投递 | 只在成功变更后投递 `proc.*`（未来新增层，见 4.5）；失败不回滚进程状态。 |
| 装配层 → 进程管理 | 启动时传入启动模板与进程配置，注册关闭流程 | 初始化 / 关闭 | 模板来自 hub 配置；运行期热重载见 5.10；权限规则、任务与网络入口仍由 ACP 客户端与调度核心处理。 |
| 进程管理 → 操作系统 / 文件系统 | `fork` / `exec`、进程组、信号、`/proc`、pid 文件与日志 | 单向 | 依赖 Linux 的进程组与 `/proc`；单机语义，跨机器共享状态目录不成立。 |
| 进程管理 → 注册表 / 任务账本 / 会话 | 无直接调用 | — | 不写 `agents`，不改 `tasks`，不直接调 `release_agent`、`mark_offline` 或 `session/close`；会话关闭后的语义由 ACP 客户端回调与调度核心完成。 |

进程管理只依赖领域纯类型、错误类型、注入的审计投递、配置与操作系统；它**不** import ACP、MCP、调度核心、任务账本或注册表实现，避免形成环。它不认识任务、会话与协议帧，也不知道 Agent 的推理内容；它只保证进程与字节管道存在且不抢占读取。

ACP 客户端不是 `stop` 的调用方：`session/close` 只回收会话，进程由调度核心在任务处置后或关闭流程回收；进程管理只通过 `channel(agent_id)` 暴露当前代的 `AgentChannel`，原始管道句柄仍归进程管理，由 `cleanup` 在退出后统一关闭。lead session 不在此依赖图中，因为它始终由 runtime 宿主承载。

## 7. 审计与失败处理（非本期）

### 7.1 审计（未来扩展）

进程管理只对**成功改变进程状态**的调用写审计；失败的 `spawn` / `stop`、无操作的幂等命中与只读的 `status` 都不写。成功时在状态落定之后投递；投递失败不回滚状态。

| 字段 | `proc.spawn` | `proc.exit` | `proc.stop` | `proc.restart` |
| --- | --- | --- | --- | --- |
| `layer` | `proc` | `proc` | `proc` | `proc` |
| `actor` | `meta.actor`（调度核心） | `hub` | `meta.actor`（调度核心 / 关闭流程） | `hub` |
| `target` | `agent_id` | `agent_id` | `agent_id` | `agent_id` |
| `task_id` | `None` | `None` | `None` | `None` |
| `direction` | `internal` | `internal` | `internal` | `internal` |
| `method` | `spawn` | `on_exit` | `stop` | `on_exit` |
| `args` | `template`、`cwd`、`env_key_names`（仅键名）、打码命令行、`reason`、`pid` | `exit_code`、`signal`、`stop_requested`、`generation` | `reason`、`forced`、`pid`、`source`（caller / orphan_sweep / shutdown） | `generation`、`restarts`、`backoff_s`、新 `pid` |
| `result` | `ok` | `ok` | `ok` | `ok` |
| `duration_ms` | 从占位到返回就绪 | `None` | 从发信号到回收 | 从退避开始到新进程拉起 |

规则：

- **失败由调用方写**：模板非法、凭据缺失、同名冲突、拉起失败、停止超时都不在这里写；由调度核心或关闭流程按自己的层记录，避免一次失败出现两条进程记录。
- **不记值**：`args` 只出现 `env_key_names` 键名，不出现环境变量的值；命令行已打码；stderr 内容不进审计。
- **退出与停止是两条记录**：`proc.exit` 记生命周期（退出码、信号、是否重启），`proc.stop` 记调用方意图与强制程度；两者共享 `agent_id`，主动停止时 `trace_id` 相同，便于串起来看；自动退出的 `proc.exit` 沿用本代拉起的追踪号。
- **重启不再重复 `proc.spawn`**：自动重启写 `proc.restart`，不冒充一次调用方发起的 `spawn`；`proc.spawn` 只对应 `spawn` 接口的成功返回。
- **孤儿清理写 `proc.stop`**：`source = orphan_sweep`，因为它是「停止且回收」这一事实；不额外造 `proc.orphan` 事件名。
- **`task_id` 恒为 `None`**：进程管理不认识任务；要按任务归因，用同一 `trace_id` 去查调度核心与账本的记录。
- **`proc` 层是未来扩展**：本期审计层只有 `acp` / `mcp` / `sched` / `ledger` / `lead` / `decision` / `hub`；恢复本模式前先按 4.5 改 golden，或决定复用 `hub` 层（见 9.2）。
- **审计不开放新入口**：不新增 MCP 查询、不提供查询命令、不做轮转或保留期；写盘失败的最低要求仍沿用本期「显式暴露、不静默丢失」。

### 7.2 失败处理

| 情况 | 未来行为 |
| --- | --- |
| 模板非法 / 不在索引 / `role` 或 `spawn` 不满足 / 配额超限 / `cwd` 不存在 / 凭据缺键 | `spawn` 返回 `invalid_argument`，不占位、不拉起、不写审计 |
| 同名存活或正在停止，或停止进行中再次 `spawn` | 返回 `conflict`，不复用已有进程 |
| 存活数达上限 / `fork` 或管道失败 / pid 文件写失败 / hub 正在关闭 | 返回 `unavailable`；已经部分拉起的进程按回滚处理 |
| 拉起失败或占位后收到停止请求 | 杀进程组、关闭管道、删除 pid 文件、删除占位记录；回滚退出不写审计、不上报、不重启 |
| `stop` 的 `agent_id` 没有记录 | 返回 `not_found` |
| `SIGKILL` 后仍未回收 | `stop` 返回 `unavailable`；记录保留，等下次 `stop` 或启动时的孤儿清理 |
| 重复的退出通知 | `exit_reported` 已置位或记录已终结时直接返回，不重复清理、不重复重启、不重复审计 |
| ACP `initialize` / `session/new` / `prompt` 失败 | 不是进程管理的返回；由未来调度核心/ACP 客户端按未来派发补偿处理，必要时调用 `stop` 回收半成品进程；仍使用现有错误码，不新增 |
| 进程退出时仍持活动任务 | ACP 客户端回调 `on_session_closed` → 调度核心按本期语义置 worker offline、任务 failed、写 lead 触发；不自动重建 session、不自动重派；进程级重启不改变这条语义 |
| 重启时模板重新校验失败 | 记录置 `failed`，不再重试；不留下新进程 |
| 审计投递失败 | 不回滚已落定的进程状态；显式记录失败，不静默丢失 |
| 孤儿清理校验不通过 | 只删除陈旧 pid 文件，不杀进程；宁可留下手工处理现场，也不误杀 |

### 7.3 关闭与回滚

- **关闭顺序**：见 5.7 的关闭顺序；关闭期间不重启、不写注册表、不调调度核心；注册表与调度核心随后由装配层关闭，启动复位会把旧行置 offline。
- **回滚**：`spawn` 在任何失败出口都保证「要么没有进程，要么进程组已被回收」；不存在「登记失败但进程还在跑」的中间态。回滚不写审计、不上报、不重启。
- **与本期失败模式的关系**：受管进程退出属于未来模式下的 worker 会话丢失/关闭，仍按本期「worker session 丢失或关闭：活动任务置 `failed`，写 lead 触发，不自动重建 session」处理；进程级重启只是进程资源的恢复，不改变这个任务语义。
- **不做的事**：进程管理不管理 runtime 宿主的进程、不托管 lead session、不连接端口、不解析 ACP、不清理注册表或账本、不做业务重试。

## 8. 测试与验收要点（非本期）

未来启用本模式时，测试至少覆盖下列层次；当前本期没有任何一项依赖这些测试。

| 层次 | 用例 |
| --- | --- |
| 模板展开 | `command` 不在 PATH、`cwd` 不存在、`env` 引用缺键分别返回 `invalid_argument` 并点名；`args` 含 `\0` / 换行被拒；正常模板得到 `(command, *args)` 与实际绝对路径 |
| 凭据 | 宿主环境有值时子进程能读到；值不出现在配置、`ProcessInfo.command`、日志、pid 文件与审计；缺键时进程未被拉起 |
| 角色与可拉起性 | `role = lead`、`spawn = false` 或不满足 `role = worker && spawn = true` 的模板 `spawn` 返回 `invalid_argument` 且不建占位；正常模板登记时 `AgentDescriptor.role = worker`、能力与模板一致 |
| 实例与并发 | 两个线程同时 `spawn` 同一模板，一个成功、一个 `conflict`，只拉起一个进程；`stop` 与 `spawn` 并发时 `spawn` 被拒；实例名为 `模板名#n` 且模板名不允许含 `#` |
| 进程组 | 子进程拉起的孙进程随组回收；`SIGTERM` 被忽略时升级 `SIGKILL`；只杀自己的 `pgid`，不影响同机其它进程 |
| stdio 与通道 | stdout 字节原样到达 ACP 客户端；stderr 只进日志不混入 stdout；进程管理不消费 stdout；`spawn` 返回后 `channel(agent_id)` 对 `ready` 返回通道，`starting` / `exited` / 不存在返回 `None`；调用方不关闭原始 fd |
| 日志 | 单代超过阈值时轮转、保留份数正确；重启开启新一代日志；旧文件按策略删除；日志不写入审计与任务正文 |
| 退出码与幂等 | 正常返回码、`SIGTERM`（143）、`SIGKILL`（137）归一化正确；同一 pid 的 `on_exit` 重复送达只处理一次；记录不存在时只清理 |
| 停止 | 宽限内退出 `forced = false`；超时后 `SIGKILL` 且 `forced = true`；重复 `stop` 不重复发信号；终态上 `stop` 返回成功且不写审计 |
| 重启 | 非 `stop` 异常退出按退避重启；次数耗尽后置 `failed`；主动停止、关闭与回滚不重启；重启不恢复 ACP 会话、不登记、不重派任务 |
| 与本期语义衔接 | 受管进程退出时 ACP 客户端调用 `on_session_closed`；调度核心把 worker 置 offline、活动任务置 failed、写 lead 触发，不自动重建 session |
| 回滚 | 拉起或写 pid 文件失败时进程组、管道、pid 文件、占位记录全部清理；没有残留进程与文件 |
| 孤儿清理 | 伪造 pid 文件：`boot_id` 不符、pid 不存在、`pgid` 不符、启动时间不符、argv 摘要不符都不杀；全部匹配时整组回收并写 `proc.stop` |
| 关闭 | `shutdown_all` 并发回收全部进程组；关闭期间 `spawn` 返回 `unavailable`；不重启、不写注册表或调度核心 |
| 状态与审计 | `status` 不存在返回 `None`；快照只读；成功 `spawn` / `exit` / `stop` / `restart` 各一条审计；`args` 不含凭据值；失败与幂等命中不写 |
| 本期契约回归 | 未启用未来模式时，11 个 MCP 工具、SQLite 五张表、`agents` 当前八列、宿主 worker session 路径、权限四档与审计哈希链与本期一致；启用扩展后旧行仍按 `host_session` 读取 |
| 装配与启用 | 默认宿主模式不受影响；显式启用受管模式后才加载启动模板与进程配置；配置校验失败启动报错；模板热重载（若实现）在飞进程与旧配置行为符合 5.10 |

验收口径：

- 先完成 [structure.md](../structure.md)、[top_design.md](../top_design.md)、[datatype.md](../datatype.md)、[mcp.md](../mcp.md) 的修订，再同步 [scheduler.md](scheduler.md)、[acp_client.md](acp_client.md)、[assembly.md](assembly.md)、[registry.md](registry.md) 等组件设计；本文与实现不得领先于 golden。
- 默认仍是宿主 worker session 模式；不启用独立子进程模式时，行为、工具、表结构与本期完全一致。
- 不新增 MCP 工具、任务状态与错误码；`agents` 扩展列可空或有默认值，旧行按 `host_session` 读取；进程管理不直接写注册表或任务账本。
- 受管进程退出仍由 ACP 客户端回调调度核心，按本期语义置 offline / failed / lead 触发；不自动恢复会话、不自动重派任务。
- 凭据值不泄漏到配置、命令行展示、日志、审计或 pid 文件；停止与关闭不留下未回收进程组；pid 文件校验不误杀。

## 9. 未决问题（非本期）

### 9.1 提案内的倾向性选择

以下选择只在未来模式内部倾向成立，尚未进入 golden；恢复时以 golden 修订为准：

- **并存与默认**：独立子进程模式作为可选模式并存，默认仍是宿主 worker session 模式。
- **进程与会话分层**：进程管理只管进程、stdio、日志、pid 与进程级重启；会话创建与关闭由 ACP 客户端负责，worker 登记/离线与任务语义由调度核心按本期 golden 负责；进程管理不直接调用注册表、任务账本或调度核心。
- **`spawn` 的 `ready`**：表示进程已拉起、通道可用、pid 文件已写，不表示 ACP 会话已建立或已登记；登记时机仍是「先有 ACP 会话，再登记」。
- **工具与数据**：不新增 MCP 工具、任务状态或错误码；启动模板仍来自 hub 配置，不新建 SQLite 模板表；`agents` 只扩充 4.2 的列。
- **只拉起 worker**：只允许 `role = worker && spawn = true` 的模板被拉起；lead session 继续由宿主提供，hub 托管 lead 不在本文。
- **安全边界**：模板环境用宿主环境引用，凭据值不写进配置；独立进程使用独立进程组与 stdio；物理资源限制、权限与凭据隔离按 9.2 继续收紧。

### 9.2 仍未决

- **与宿主 session 模式的共存方式**：是否允许同一个 hub 同时运行宿主 worker session 与受管子进程；按全局配置还是按模板/任务选择模式；`agent.list` 如何同时呈现宿主 profile 与启动模板；模板名、profile 名、agent 逻辑名重名时的命名空间与优先级。
- **模板与 worker profile 的关系**：启动模板是否必须映射到 runtime 宿主的 `WorkerProfile`，还是独立定义能力/工具/权限；`agents.profile` 在受管模式下是否可空或保存模板名；`session/new` 在受管进程内的 profile 参数形态；这直接影响 `task.assign` 如何同时支持 profile 名与模板名。
- **并发与容量上限**：全局 `max_processes` 之外是否需要每模板上限；空闲受管进程是否长期保留并计入上限；达到上限时任务排队与回收策略；高并发下 fork/pipe/日志的背压与失败补偿。
- **跨重启与状态归属**：`agents.pid` / `started_at` 由谁在自动重启后更新；是否应只放在进程管理快照而不进 `agents`；hub 重启后旧进程组的清理与旧 worker 行的复位如何配合；未来模式是否要求 schema 迁移（运维提案）以及迁移失败时的降级。
- **自动重启后的再接入**：进程级重启只恢复进程，不恢复 ACP 会话、不登记注册表；新进程何时/如何被重新建立 worker session 并登记；重启是否默认开启；若旧任务已因会话关闭被判失败，重启是否仍应继续；如何避免同一 `agent_id` 出现重复登记或「进程活着但无会话」的长时间空转。
- **权限与凭据隔离**：受管子进程的权限与工具范围由模板、子进程自身还是宿主 profile 决定；hub 的权限四档是否完整适用于子进程发起的权限与 elicitation；模板可写 `command` / `cwd` / `env` 后，如何限制可信模板、工作目录与宿主环境读取范围；是否需要在未来收紧基础环境键与文件权限。
- **审计层选择**：新增 `proc` 层还是复用 `hub` 层；事件名、`args` 字段与打码规则的最终形态；何时把 `proc` 层写入 [top_design.md](../top_design.md) 与 [structure.md](../structure.md)。
- **模板热重载语义**：是否实现；删除仍被存活实例引用的模板时允许已存在实例继续运行还是拒绝删除；重载失败如何暴露；在飞进程重启用旧模板还是新模板；热重载与凭据变更的边界。
- **孤儿清理与部署范围**：是否只支持单机；跨机器共享状态目录时 pid 文件与 `/proc` 校验如何处理；`shutdown_grace_s` / `kill_wait_s` 与自动重启次数是否需要按部署调整。
- **工具面扩展形态**：若未来支持按模板点名，`agent.list` 增加可选模板列表字段，`task.assign.worker` 接受第三类目标，是否保持字段兼容；是否允许按模板名直接过滤 `agent.list`；这些都需要先改 [mcp.md](../mcp.md) 与 [top_design.md](../top_design.md)。

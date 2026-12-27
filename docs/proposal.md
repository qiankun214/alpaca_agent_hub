# proposal：暂缓与后续提案

> 用途：收纳按奥卡姆剃刀从 [structure.md](structure.md) 移出的能力。本期结构不依赖这里的任何一项；恢复其中一项时，先改 [structure.md](structure.md)、[top_design.md](top_design.md)、[mcp.md](mcp.md) 与 [datatype.md](datatype.md) 等 golden，再同步对应的 `docs/design/` 文档。
> 这里不重复本期必需内容：审计日志、用户任务、任务账本、注册表、调度核心、worker 运行时与休眠恢复（[runtime_adapters.md](design/runtime_adapters.md)、[process_manager.md](design/process_manager.md)）、lead 注入（[dsh_lead_plugin.md](design/dsh_lead_plugin.md)、[claude_channel_plugin.md](design/claude_channel_plugin.md)）与 MCP 传输仍在 structure.md。
> worker 之间的通信已整体移出本项目，后续由独立的信息模块处理；本项目只保留 hub 对已有 lead session 的状态变化注入。

## 1. 外部事件输入

- **包含**：事件入口（本机 Unix socket、`alpaca_agent_hub event` 命令行、定时器、文件监视）、归一化与去重、`event.inbox` / `event.list` 长轮询与过滤、`external_events` 与 `agent_event_cursors`、事件归档与归档文件清理（`external_events` 的行级保留期清理归第 4 节运维管理）、审计中的 `event` 层。
- **为什么先不做**：本期闭环只需要 lead 派活和 worker 交结果；事件入口要新增输入源、游标、归档和投递规则，不影响这条闭环，却增加一整块运行期接口。
- **当前替代**：外部世界有变化时，由用户或 lead 把它转成一次 `task.assign`；worker 之间的协作由其他信息模块负责。
- **以后从哪里接**：[event_entry.md](design/event_entry.md)（非本期提案设计）；恢复时先按 golden 补齐事件入口、事件表与游标、`event.*` 工具和事件层审计，再实现。

## 2. 任务进度

- **包含**：worker SDK 的流式 / 轮次事件归一化、进度缓冲与批量写入、`progress_events` 表、`task.progress` 工具、看板上的进度时间线。
- **为什么先不做**：进度是观察数据，不参与任务状态、结果或 worker 占用；重启后没有恢复价值。本期保留 `task.status`、lead 触发与最终结果摘要，已经能完成派活与验收。
- **当前替代**：worker 在 `task.complete` 里交 `summary` 与 `refs`；hub 在子任务终态时触发 lead 评审，lead 用 `task.status` 看当前状态。worker 适配器接收 SDK 的轮次、空闲、权限与提问事件，但不落进度表、不提供查询。
- **以后从哪里接**：[runtime_adapters.md](design/runtime_adapters.md) 与 [task_ledger.md](design/task_ledger.md) 的非本期说明（本期两处都不落进度数据）；恢复时先改 golden，加回 `progress_events` 表、`task.progress` 工具与 worker SDK 进度事件接收 / 查询，再实现。

## 3. 专用看板与查看器

- **包含**：看板导出（`state.json`、`state.js`、`events.jsonl`、`index.html`）、浏览器 `file://` 页面、桌面 Tkinter 窗口、`dashboard --text` 与任务时间线。进程表依赖 hub 持有的 worker runtime 进程状态（进程生命周期本身在本期，但不提供导出）；审计检索页依赖第 4 节审计运维；看板写操作（暂停、重派、重启）不在只读看板基线，若恢复须先改 golden 并另立设计。
- **为什么先不做**：当前 worker 状态已经在 SQLite 的 `agents` 表，任务在 `tasks` 表；任意 SQLite 只读客户端都能直接查看，不需要在 hub 内再维护一份导出快照和文件协议。
- **当前替代**：只读打开 `state/hub.db`，查 `agents` 与 `tasks`；worker runtime 的进程状态不导出；审计日志直接读 `state/audit/` 下的 JSON Lines。需要更丰富的视图时再引入专用看板。
- **以后从哪里接**：[dashboard_export.md](design/dashboard_export.md)（非本期提案设计）；届时优先只读消费 SQLite，避免再维护进程管理状态；进程表、审计检索页与写操作按上面列出的依赖先改 golden。

## 4. 运维管理

- **账本数据生命周期**：备份与恢复（`VACUUM INTO`）、schema 迁移（`user_version`）、保留期清理（进度、外部事件等拟恢复表）、完整性检查、WAL 检查点与运维配额。
- **审计运维**：保留期、按日 / 按大小轮转、`tombstone`、完整性校验、只读查询 CLI 的过滤与格式化、`audit.payload = "full"`、跨重启补写与失败兜底。
- **worker 运行时运维**：stderr 日志轮转、进程 / 日志配额与配置热重载；worker runtime 的启动、恢复、回收与休眠在本期（见 [process_manager.md](design/process_manager.md) 与 [runtime_adapters.md](design/runtime_adapters.md)），这里只列长期运行与运维所需的能力。
- **为什么先不做**：正常派活与交结果不依赖这些能力；它们主要为长期运行、磁盘增长和升级服务。本期可以停机手工复制 `state/hub.db` 做备份，审计文件按文件系统方式查看。
- **当前替代**：备份 = 停 hub 后复制库文件；迁移 = 本期只认当前 schema，不自动迁移；保留期 = 人工清理或接受文件增长；审计校验 = 不做自动校验，靠文件读取；worker runtime 日志与配置变更靠人工处理。
- **以后从哪里接**：[task_ledger.md](design/task_ledger.md)、[audit_log.md](design/audit_log.md)、[scheduler.md](design/scheduler.md)、[assembly.md](design/assembly.md)、[process_manager.md](design/process_manager.md) 的非本期说明。

## 5. 容灾与自动恢复

- **包含**：worker 会话丢失或恢复失败后的自动重建与退避、hub 重启后从账本重建队列并恢复未完成任务与 `queued` 任务、自动重派、自动 resume worker 或重新附加 runtime、lead 注入的自动重试与后台巡检（当前只保留待投递触发、在插件连接后继续按序投递）、MCP shim 断线重连、审计跨重启补写、看板崩溃续号。
- **为什么先不做**：当前失败后由 lead 取消、改派或重新建任务即可；本期不自动恢复在飞任务，也不引入后台巡检和复杂重试状态。
- **当前替代**：worker runtime 丢失时，持有活动任务则任务置 `failed` 并写 lead 触发，会话可恢复则 worker 置 `idle` + `hibernated`，否则置 `offline`；恢复失败时 worker 置 `offline`、任务置 `failed` 并写 lead 触发，由 lead 决定改派。hub 重启时 `running` / `blocked` 任务置 `failed` 并写 lead 触发，`queued` 不自动派发，休眠 worker 与未投递触发保留，但不自动重建或重新附加 runtime，也不自动启动休眠 worker；hub 只负责启动、恢复与结束 worker runtime，lead session 始终由用户运行时承载。
- **以后从哪里接**：[scheduler.md](design/scheduler.md)、[runtime_adapters.md](design/runtime_adapters.md)、[process_manager.md](design/process_manager.md)、[assembly.md](design/assembly.md) 的非本期说明。

## 6. 可选传输与远程 / 多机部署

- **包含**：MCP 的 `Streamable HTTP` 传输、令牌鉴权、多连接与远程接入；hub、lead 注入插件与 worker runtime 跨机器部署、远程 lead 会话与云端 channel 形态。
- **为什么先不做**：当前设计采用「用户已有的 DSH / Claude Code lead session + 本机 lead 注入插件 + `mcp --stdio` shim + hub 管理的本机 worker runtime」；这些形态增加鉴权、网络暴露和部署配置，不影响任务闭环。
- **当前替代**：hub 只开 `state/run/mcp.sock` 与 `state/run/lead.sock` 两个本机 Unix socket，不开 TCP；lead 注入插件与 worker runtime 都在同一台机器或同一容器内；本机同 uid 加 socket 权限（目录 `0700`、文件 `0600`）就是信任边界。
- **以后从哪里接**：[assembly.md](design/assembly.md)、[mcp_tool_surface.md](design/mcp_tool_surface.md)、[runtime_adapters.md](design/runtime_adapters.md)、[claude_channel_plugin.md](design/claude_channel_plugin.md) 的非本期说明。

## 7. 通用 elicitation

- **包含**：DSH `user-question/ask` 与 Claude Code `AskUserQuestion` 之外的通用 elicitation 请求、结构化表单 / 多轮表单、与权限和待决策模型统一映射的 `QuestionAsk` 扩展。
- **为什么先不做**：本期只保留两种运行时的原生提问，已能覆盖 worker 向人澄清的主要场景；通用 elicitation 会增加协议适配面与待决策形态，需要同步改 MCP 工具与待决策模型。
- **当前替代**：worker 需要澄清时使用原生提问；hub 将 DSH `user-question/ask` 与 Claude `AskUserQuestion` 归一化为 `QuestionAsk`，与权限共用待决策、`awaiting_decision` 触发、`ask.pending` / `ask.answer`；超时按拒绝处理。
- **以后从哪里接**：[runtime_adapters.md](design/runtime_adapters.md)、[mcp_tool_surface.md](design/mcp_tool_surface.md) 的非本期说明；恢复时先按 golden 补齐 `QuestionAsk` 与 `ask.*` 的字段和校验，再实现。

## 8. 图片输入

- **包含**：在 worker prompt、任务描述或结果中传递图片 / 附件，对应的 MCP 字段、传输与存储配额、审计脱敏与渲染。
- **为什么先不做**：当前 `request`、`goal`、`acceptance` 与结果摘要都是文本；图片输入需要新增传输、存储、配额与运行时侧渲染，且依赖模型对多模态输入的支持。
- **当前替代**：图片以文件路径或引用文本的形式写在 `goal`、`acceptance` 或 `task.complete` 的 `refs` 里，由 worker 自行读取；hub 不传输或保存二进制内容。
- **以后从哪里接**：[runtime_adapters.md](design/runtime_adapters.md)、[mcp_tool_surface.md](design/mcp_tool_surface.md) 的非本期说明；恢复时先改 golden 的输入 / 结果类型、配额与审计字段，再实现。

## 9. Claude Code channel 权限中继与双向回复

- **包含**：`claude/channel/permission` 权限中继、reply tool 与双向回复、lead 权限提示转发，以及相关的 allowlist / 策略、Remote Control 与云端 channel 形态。
- **为什么先不做**：本期 Claude Code channel 插件只做单向 lead 注入，不声明权限中继、不注册回复工具；lead 的权限与输出由 Claude Code 自己处理。权限中继与双向回复会增加安全边界与协议面，需要单独评审。
- **当前替代**：worker 的权限与原生提问由 hub 的 worker 适配器接收、归一化并进入 `ask.pending` / `ask.answer` 待决策链路；lead 自身的权限提示仍由 Claude Code 处理；lead 触发写入后没有逐条处理确认。
- **以后从哪里接**：[claude_channel_plugin.md](design/claude_channel_plugin.md)、[mcp_tool_surface.md](design/mcp_tool_surface.md) 的非本期说明。

## 不在本项目范围

worker 之间的通信（点对点消息、房间 / 群聊、收件箱等）不由 hub 承担，后续由其他信息模块处理；本项目只保留 hub 经 lead 注入插件对已有 lead session 的状态变化注入。

## 建议推进顺序

1. **容灾与运维**：先补备份、恢复、迁移和重启后的自动恢复，让系统能长期运行；worker 运行时日志与配额随运维一起补齐。
2. **进度与看板**：再补进度采集和只读查看器，增强可观测性。
3. **外部事件输入**：在任务闭环稳定后接入外部事件源。
4. **扩展形态**：最后再扩展可选传输、远程 / 多机部署、通用 elicitation、图片输入，以及 Claude Code channel 的权限中继与双向回复。

这个顺序只是建议；每项都必须先改 [structure.md](structure.md)、[top_design.md](top_design.md)、[mcp.md](mcp.md)、[datatype.md](datatype.md) 等 golden 和对应的 `docs/design/` 文档，再进入实现。

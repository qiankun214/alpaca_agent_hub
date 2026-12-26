# proposal：暂缓与后续提案

> 用途：收纳按奥卡姆剃刀从 [structure.md](structure.md) 移出的能力。本期结构不依赖这里的任何一项；恢复其中一项时，先改 [structure.md](structure.md)，再同步对应的 `docs/design/` 文档。
> 这里不重复本期必需内容：审计日志、用户任务、任务账本、注册表、调度核心、ACP lead session 注入与 MCP 传输仍在 structure.md。
> worker 之间的通信已整体移出本项目，后续由独立的信息模块处理；本项目只保留 hub 通过 ACP 对 lead session 的状态变化注入。

## 1. 外部事件输入

- **包含**：事件入口（本机 Unix socket、`alpaca_agent_hub event` 命令行、定时器、文件监视）、归一化与去重、`event.inbox` / `event.list` 长轮询与过滤、`external_events` 与 `agent_event_cursors`、事件归档与清理、审计中的 `event` 层。
- **为什么先不做**：本期闭环只需要 lead 派活和 worker 交结果；事件入口要新增输入源、游标、归档和投递规则，不影响这条闭环，却增加一整块运行期接口。
- **当前替代**：外部世界有变化时，由用户或 lead 把它转成一次 `task.assign`；worker 之间的协作由其他信息模块负责。
- **以后从哪里接**：[event_entry.md](design/event_entry.md)、[task_ledger.md](design/task_ledger.md) 的事件部分、[mcp_tool_surface.md](design/mcp_tool_surface.md) 的 `event.*`。

## 2. 任务进度

- **包含**：ACP `session/update` 的进度归一化、进度缓冲与批量写入、`progress_events` 表、`task.progress` 工具、看板上的进度时间线。
- **为什么先不做**：进度是观察数据，不参与任务状态、结果或 worker 占用；重启后没有恢复价值。本期保留 `task.status`、lead 触发与最终结果摘要，已经能完成派活与验收。
- **当前替代**：worker 在 `task.complete` 里交 `summary` 与 `refs`；hub 在子任务终态时触发 lead 评审，lead 用 `task.status` 看当前状态。ACP 的 `session/update` 仍按协议接收，但不落进度表、不提供查询。
- **以后从哪里接**：[task_ledger.md](design/task_ledger.md) 的进度与缓冲部分、[mcp_tool_surface.md](design/mcp_tool_surface.md) 的 `task.progress`；如果恢复持久化，再在 [datatype.md](datatype.md) 中加回 `progress_events`。

## 3. 专用看板与查看器

- **包含**：看板导出（`state.json`、`state.js`、`events.jsonl`、`index.html`）、浏览器 `file://` 页面、桌面 Tkinter 窗口、`dashboard --text`、进程表、任务时间线、看板写操作（暂停、重派、重启）与审计检索页。
- **为什么先不做**：当前 worker 状态已经在 SQLite 的 `agents` 表，任务在 `tasks` 表；任意 SQLite 只读客户端都能直接查看，不需要在 hub 内再维护一份导出快照和文件协议。
- **当前替代**：只读打开 `state/hub.db`，查 `agents` 与 `tasks`；审计日志直接读 `state/audit/` 下的 JSON Lines。需要更丰富的视图时再引入专用看板。
- **以后从哪里接**：[dashboard_export.md](design/dashboard_export.md)；届时优先只读消费 SQLite，避免再维护进程管理状态。

## 4. 运维管理

- **账本数据生命周期**：备份与恢复（`VACUUM INTO`）、schema 迁移（`user_version`）、保留期清理（进度、已读消息、外部事件）、完整性检查、WAL 检查点与运维配额。
- **审计运维**：保留期、按日/按大小轮转、`tombstone`、完整性校验、只读查询 CLI 的过滤与格式化、`audit.payload = "full"`、跨重启补写与失败兜底。
- **进程与日志**：stderr 日志轮转、进程 pid 文件、进程 / 日志配额、模板热重载。
- **为什么先不做**：正常派活与交结果不依赖这些能力；它们主要为长期运行、磁盘增长和升级服务。本期可以停机手工复制 `state/hub.db` 做备份，审计文件按文件系统方式查看。
- **当前替代**：备份 = 停 hub 后复制库文件；迁移 = 本期只认当前 schema，不自动迁移；保留期 = 人工清理或接受文件增长；审计校验 = 不做自动校验，靠文件读取。
- **以后从哪里接**：[task_ledger.md](design/task_ledger.md) 的备份、恢复、迁移与维护，[audit_log.md](design/audit_log.md) 的轮转、保留与校验，[process_manager.md](design/process_manager.md) 的日志与 pid 约定。

## 5. 容灾与自动恢复

- **包含**：worker 进程异常退出后的自动重启与退避、ACP lead session 注入的失败重试与断线补投、启动时 pid 文件扫描与孤儿进程清理、调度核心重启后从账本重建队列、恢复未完成任务与未投递 lead 触发、MCP shim 断线重连、ACP 断连后的会话收敛、审计跨重启补写、看板崩溃续号。
- **为什么先不做**：当前失败后由 lead 取消、改派或重新建任务即可；本期不自动恢复在飞任务，也不引入后台巡检和复杂重试状态。
- **当前替代**：worker 异常退出时任务置 `failed`，写入 lead 触发，由 lead 决定改派；ACP prompt 失败或冲突时触发留在 `lead_triggers` 等宿主恢复；hub 重启后旧任务、用户任务和 worker 记录仍在 SQLite 中，但不自动重派；进程随 stdio 断开退出，同名重登记时覆盖旧 worker 状态。
- **以后从哪里接**：[scheduler.md](design/scheduler.md) 的 `reconcile` / `unfinished`、[process_manager.md](design/process_manager.md) 的重启与孤儿清理、[assembly.md](design/assembly.md) 的 shim 重连与启动顺序。

## 6. 可选传输与部署形态

- **MCP HTTP 传输**：`Streamable HTTP`、令牌鉴权、多连接与部署配置。
- **ACP 可选能力**：`session/load`、`session/resume`、图片输入与其它能力降级。
- **为什么先不做**：当前已用「外部 lead session + ACP `session/prompt` 注入 + `mcp --stdio` + 本机 Unix socket」跑通；这些形态增加鉴权、会话恢复和部署配置，不影响任务闭环。
- **当前替代**：lead session 在用户所在宿主中运行；hub 只通过 ACP 对宿主提供的已有 lead session 发 `session/prompt` 写状态变化并触发 lead；worker 由 hub 拉起并经同一个 shim 接入；同 uid + socket 权限就是信任边界。
- **以后从哪里接**：[assembly.md](design/assembly.md)、[acp_client.md](design/acp_client.md)、[mcp_tool_surface.md](design/mcp_tool_surface.md)。

## 7. AI 聊天室与群聊

- **包含**：房间、群聊、广播、@ 待办与超时提醒、历史消息拼装上下文、`room.*` 工具。
- **为什么先不做**：worker 之间的通信已移出本项目，后续由其他信息模块承担；本项目不承担多 Agent 房间的调度与上下文预算。
- **当前替代**：跨任务沟通通过 `task.assign` 交给调度核心；worker 间沟通由其他信息模块负责。
- **以后从哪里接**：单独设计，不沿用旧的 room 模型。

## 8. 建议推进顺序

1. **容灾与运维**：先补备份、恢复、迁移、孤儿清理和重启恢复，让系统能长期运行。
2. **进度与看板**：再补进度采集和只读查看器，增强可观测性。
3. **外部事件输入**：在任务闭环稳定后接入外部事件源。
4. **可选传输与聊天室**：最后再扩展部署形态和群聊能力。

这个顺序只是建议；每项都必须先改 [structure.md](structure.md) 和对应的 `docs/design/` 文档，再进入实现。

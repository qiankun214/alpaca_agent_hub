# design spec：MCP 工具面

> 组件级设计：把 [top_design.md](../top_design.md) 第 6.1 节的接口细化到「参数怎么校验、返回什么、谁有权调、错了算哪种错」。
> 上游依赖：数据类型见 [top_design.md](../top_design.md) 第 3–5 节；部件职责见 [structure.md](../structure.md)。
> 本文不含代码实现，只写行为与边界。

## 1. 职责与边界

MCP 工具面（下称「工具面」）是 Agent 访问 hub 的唯一入口，负责：

- 把 MCP `tools/call` 翻译成对注册表、任务账本、任务调度器的调用；
- 校验调用者身份、参数、配额，并把结果包装成统一结构；
- 给每个返回附上未读计数，让 Agent 顺手收信；
- 为每次调用写一条审计记录。

不负责：

- **不选人**：派给谁由 lead 在 `task.assign` 里点名，工具面只做在册与占用校验；
- **不裁决权限**：`session/request_permission` 的应答在 ACP 客户端，工具面只承载 `ask.*` 的读写；
- **不推进任务状态机**：状态变化只有调度器与账本两个写入口；
- **不做业务重试**：失败原样返回错误码，由调用方决定重试或改派。

## 2. 依赖与调用方向

| 依赖 | 用途 | 方向 |
| --- | --- | --- |
| 注册表 | 查在册 Agent、能力、忙闲；占用与释放 | 同步调用 |
| 任务账本 | 建任务、写状态变化、查任务与事件 | 同步调用 |
| 任务调度器 | 提交派活、取消、查询在飞 | 同步调用 |
| 审计日志 | 每次调用写一条记录 | 入队即返回 |
| 事件订阅表 | `event.inbox` 的挂起与唤醒 | 回调注册 |
| 收件箱索引 | `peer.inbox` 的未读与游标 | 回调注册 |

工具面自身不持有业务状态，只持有两类运行时结构：**挂起的长轮询**与**幂等去重表**。

## 3. 运行时结构

### 3.1 ToolContext

每次 `tools/call` 由传输层构造，贯穿一次调用；**不来自请求参数**，防止伪造身份。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 由 MCP 连接绑定的调用者，建会话时写入 | 无 |
| `role` | `AgentRole` | `lead` 或 `worker`，决定可用工具集 | 无 |
| `session_id` | `SessionId` | 当前 ACP 会话，审计与排障用 | 无 |
| `trace_id` | `TraceId` | 本次调用的追踪号，缺省时由工具面生成 | `None` |
| `client_request_id` | `str \| None` | 调用方给的幂等键 | `None` |
| `received_at` | `Timestamp` | 收到请求的时间，用于耗时统计 | 无 |

### 3.2 AgentRole

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `LEAD` | `str` | 主 Agent，可派活、取消、答复待决策 | `"lead"` |
| `WORKER` | `str` | 执行 Agent，只能交结果、收发同侪消息、读事件 | `"worker"` |

### 3.3 ToolResultEnvelope

所有工具的返回都包在这一层里，MCP 侧放在 `structuredContent`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 业务是否成功 | 无 |
| `data` | `object \| None` | 成功时的结果对象，类型由工具决定 | `None` |
| `error` | `ErrorEnvelope \| None` | 失败时的错误码与说明 | `None` |
| `unread_peer` | `int` | 调用者收件箱未读数 | `0` |
| `unread_event` | `int` | 调用者未取走的外部事件数 | `0` |
| `hint` | `str \| None` | 给 Agent 的提示，如「暂无新消息，建议先做本地工作」 | `None` |

### 3.4 PendingPoll

长轮询挂起表的一行。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `poll_id` | `str` | 挂起编号，取消时定位 | 无 |
| `agent_id` | `AgentId` | 谁在等 | 无 |
| `kind` | `str` | `peer` 或 `event`，两类分开唤醒 | 无 |
| `filter` | `dict[str, object]` | 任务号、类型、来源等过滤条件 | `{}` |
| `since_seq` | `Seq` | 游标，只返回更大的序号 | `0` |
| `deadline` | `Timestamp` | 到点返回空结果 | 无 |
| `future` | `object` | 内部等待句柄，唤醒时填充 | 无 |

### 3.5 IdempotencyKey

去重表的一行，保留 24 小时。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `actor` | `AgentId` | 调用者 | 无 |
| `tool` | `str` | 工具名 | 无 |
| `client_request_id` | `str` | 调用方给的键 | 无 |
| `result_hash` | `Sha256` | 首次结果的摘要，用于确认返回同一结果 | 无 |
| `result` | `ToolResultEnvelope` | 首次结果，重复调用直接返回 | 无 |
| `expires_at` | `Timestamp` | 过期时间，默认 24 小时后 | 无 |

## 4. 协议层约定

### 4.1 MCP 方法

| 方法 | 用途 | 本组件的处理 |
| --- | --- | --- |
| `initialize` | 握手与能力协商 | 返回工具清单版本与服务名，不做业务 |
| `tools/list` | 列工具 | 按 `ToolContext.role` 过滤，worker 看不到 `task.assign` 等 |
| `tools/call` | 调用工具 | 身份 → 权限 → 校验 → 幂等 → 执行 → 写审计 |
| `notifications/cancelled` | 取消长轮询 | 按 `poll_id` 唤醒并返回 `timeout` |

### 4.2 传输

- 默认 stdio：每个 Agent 子进程一条连接，身份在建会话时绑定，连接断开即视为 Agent 离线。
- 可选 Streamable HTTP：只绑 `127.0.0.1`，令牌从请求头取，映射到已注册的 Agent。
- 同一 Agent 允许多条连接，但长轮询并发上限 2；超出返回 `unavailable` 并提示先取消旧请求。

### 4.3 错误分层

| 层 | 表现 | 例子 |
| --- | --- | --- |
| JSON-RPC 协议错 | `error.code` 为负数 | `-32601` 方法不存在、`-32602` JSON 结构不合法 |
| 业务错 | `result.structuredContent.ok = false` + `error.code` | `conflict` 任务已终态、`denied` 越权 |
| 参数语义错 | 业务错里的 `invalid_argument` | 字段超长、`deadline` 已过 |

规则：**结构不合法**才用 JSON-RPC 错；参数结构正确但业务不成立，一律走业务错，保证 Agent 能读到错误码。

## 5. 身份与权限

### 5.1 身份来源

- 连接建立时由传输层绑定 `agent_id` 与 `role`，写入 `ToolContext`。
- 请求参数里出现的 `actor`、`agent_id` 字段一律忽略并记审计（可能是伪造尝试）。
- `trace_id` 可由调用方提供，缺省由工具面生成；写审计时两者都用同一个值。

### 5.2 权限矩阵

| 工具 | lead | worker | 说明 |
| --- | --- | --- | --- |
| `agent.list` | ✅ | ✅ | worker 需要它找同侪 |
| `task.assign` | ✅ | ❌ | 派活是 lead 的职责 |
| `task.status` | ✅ | ✅ | worker 只能查自己的任务 |
| `task.list` | ✅ | ✅ | worker 只能看到自己的任务 |
| `task.complete` | ❌ | ✅ | lead 不交结果 |
| `task.cancel` | ✅ | ❌ | 撤回属于 lead |
| `peer.send` | ✅ | ✅ | — |
| `peer.inbox` | ✅ | ✅ | — |
| `peer.reply` | ✅ | ✅ | — |
| `ask.pending` | ✅ | ❌ | 只看 lead |
| `ask.answer` | ✅ | ❌ | 只看 lead |
| `event.inbox` | ✅ | ✅ | — |
| `event.list` | ✅ | ✅ | — |

越权一律返回 `denied`，并在审计里标 `result=denied` 与目标工具名。

## 6. 工具规格

每个工具给「参数表（名称/类型/功能/默认值）+ 返回 + 错误 + 幂等」。参数表沿用 top design 的字段表格式。

### 6.1 agent.list

列在册 Agent 与可拉起模板，供 lead 选人、worker 寻址。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `capability` | `Capability \| None` | 只返回具备该能力的 Agent | `None` |

- 返回：`AgentPage`（`agents` + `templates`）。
- 错误：`invalid_argument`（能力标签非字符串）。
- 幂等：天然幂等，不入去重表。
- 备注：结果不做缓存，注册表变化要立即可见。

### 6.2 task.assign

lead 点名派活。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `goal` | `str` | 任务目标，≤ 8 KiB | 无 |
| `acceptance` | `str` | 验收标准，≤ 2 KiB | 无 |
| `deadline` | `Timestamp` | 截止时间，必须晚于当前时间 | 无 |
| `worker` | `str` | 在册名或模板名，lead 点名 | 无 |
| `capabilities` | `tuple[Capability, ...]` | 要求的能力标签 | `()` |

- 返回：`TaskReceipt`（`task_id` + `queued`），**不等待执行**。
- 错误：`invalid_argument`（超长、`deadline` 已过、`worker` 为空）、`conflict`（同 `client_request_id` 但参数不同）、`unavailable`（账本或调度器不可用）。
- 幂等：按 `client_request_id` 去重；重复提交返回首次的 `TaskReceipt`。
- 备注：`worker` 不在册不在这里报错——那是调度器派发时的 `not_found`/`conflict`，工具面只校验非空。

### 6.3 task.status

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要查的任务 | 无 |

- 返回：`TaskView`（任务 + 最近事件）。
- 错误：`not_found`（任务不存在或不属于该 worker）。
- 幂等：天然幂等。

### 6.4 task.list

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `state` | `TaskState \| None` | 只看某状态 | `None` |
| `worker` | `AgentId \| None` | 只看某 worker；worker 调用时被强制为自己的 id | `None` |
| `limit` | `int` | 返回上限，1..200 | `50` |

- 返回：`TaskListPage`。
- 错误：`invalid_argument`（`limit` 超界、状态值非法）。
- 备注：worker 传别人的 `worker` 不报错，直接忽略并改成自己，审计里记一次 `args_changed`。

### 6.5 task.complete

worker 交结果。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 所属任务 | 无 |
| `summary` | `str` | 结果摘要，≤ 16 KiB | 无 |
| `refs` | `tuple[str, ...]` | 证据引用，≤ 32 项 | `()` |
| `usage` | `dict[str, int] \| None` | token 或调用次数 | `None` |

- 返回：`Ack`。
- 错误：`not_found`、`conflict`（任务非 `running`，或不是该 worker 持有）、`invalid_argument`（超长）。
- 幂等：同一 `task_id` 重复提交返回首次结果，不重复推进状态机。
- 备注：这是唯一的完成判定入口，轮次结束不触发。

### 6.6 task.cancel

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要取消的任务 | 无 |
| `reason` | `str` | 取消原因，≤ 512 B，进审计 | 无 |

- 返回：`Ack`。
- 错误：`not_found`、`conflict`（已终态）。
- 备注：取消会同时释放 worker 占用；正在执行的轮次由 ACP 客户端 `session/cancel` 中断，工具面不直接触达 worker。

### 6.7 peer.send

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 消息所属任务 | 无 |
| `recipient` | `AgentId` | 单播接收方 | 无 |
| `kind` | `PeerKind` | `inform` / `request` / `reply` | `PeerKind.INFORM` |
| `body` | `str` | 正文，≤ 4 KiB | 无 |
| `refs` | `tuple[str, ...]` | 引用 | `()` |

- 返回：`PeerDelivery`（`delivered` / `queued` / `undeliverable`）。
- 错误：`invalid_argument`（正文超长）、`not_found`（收件人不在册）、`conflict`（收件人不在该任务）。
- 备注：`undeliverable` 是**业务结果而不是错误**，发送方据此决定转 lead 改派。

### 6.8 peer.inbox

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId \| None` | 只取某任务的消息 | `None` |
| `since_seq` | `Seq \| None` | 游标，只返回更大的序号 | `None` |
| `timeout_s` | `int` | 长轮询秒数，1..60 | `30` |

- 返回：`InboxPage`（消息 + `next_seq` + `remaining`）。
- 错误：`timeout` 由返回值表达（`events` 为空），不走错误码；`invalid_argument`（`timeout_s` 越界被夹到边界并写审计）。
- 备注：挂起期间收到 `notifications/cancelled` 立即返回空页；连续空轮询超过 5 次时 `hint` 提示先做本地工作。

### 6.9 peer.reply

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `message_id` | `MessageId` | 要回复的消息 | 无 |
| `body` | `str` | 回复正文，≤ 4 KiB | 无 |

- 返回：`Ack`。
- 错误：`not_found`、`conflict`（该消息不是 `request` 或已被回复）。
- 幂等：同一 `(message_id, body)` 重复调用返回成功，不重复投递。

### 6.10 ask.pending

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId \| None` | 只看某任务的待决策 | `None` |

- 返回：`PendingPage`（含 `remaining_s`）。
- 错误：`invalid_argument`。

### 6.11 ask.answer

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 回答哪个问题 | 无 |
| `decision` | `PermissionDecision` | 放行一次 / 本会话放行 / 拒绝 | 无 |
| `text` | `str` | 权限时是理由、elicitation 时是答案，≤ 4 KiB | 无 |

- 返回：`Ack`。
- 错误：`not_found`、`conflict`（已答或已超时）、`invalid_argument`。
- 幂等：同一 `question_id` 重复调用返回首次结果。
- 备注：工具面只把答复交给 ACP 客户端的等待方，不自行翻译成 ACP 选项（那是 ACP 客户端的职责）。

### 6.12 event.inbox

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `types` | `tuple[EventType, ...]` | 只取这些类型，空表示全部 | `()` |
| `task_id` | `TaskId \| None` | 只取某任务相关事件 | `None` |
| `since_seq` | `Seq \| None` | 游标 | `None` |
| `timeout_s` | `int` | 长轮询秒数，0 表示只取当前 | `30` |

- 返回：`EventPage`。
- 错误：`invalid_argument`（类型值非法）。
- 备注：与 `peer.inbox` 共用挂起表但 `kind` 不同，唤醒时按类型过滤。

### 6.13 event.list

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `types` | `tuple[EventType, ...]` | 过滤类型 | `()` |
| `task_id` | `TaskId \| None` | 过滤任务 | `None` |
| `since_seq` | `Seq \| None` | 游标 | `None` |
| `limit` | `int` | 返回上限，1..200 | `50` |

- 返回：`EventPage`。
- 备注：`event.list` 不等待，`event.inbox` 才长轮询。

## 7. 调用处理流程

```mermaid
flowchart TD
    A["收到 tools/call"] --> B{"方法与工具名存在？"}
    B -- 否 --> E1["JSON-RPC -32601"]
    B -- 是 --> C{"JSON 结构合法？"}
    C -- 否 --> E2["JSON-RPC -32602"]
    C -- 是 --> D["构造 ToolContext（绑定身份）"]
    D --> F{"角色有权调用？"}
    F -- 否 --> E3["业务错 denied + 审计"]
    F -- 是 --> G{"client_request_id 命中去重表？"}
    G -- 是 --> H["返回首次结果"]
    G -- 否 --> I["参数校验（类型/长度/边界）"]
    I -- 失败 --> E4["业务错 invalid_argument"]
    I -- 通过 --> J["调用依赖：账本/注册表/调度器"]
    J --> K{"等待型工具？"}
    K -- 是 --> L["登记 PendingPoll，等唤醒或超时"]
    K -- 否 --> M["立即返回"]
    L --> N["组装 ToolResultEnvelope + 未读计数"]
    M --> N
    N --> O["写审计（layer=mcp, 耗时, result）"]
    O --> P["返回 structuredContent"]
```

## 8. 未读计数与长轮询

- 每个返回都读一次收件箱索引与事件游标，填入 `unread_peer` / `unread_event`；读的是计数，不搬消息体。
- 长轮询登记 `PendingPoll` 后挂起，直到：匹配的新消息/事件到达、收到 `notifications/cancelled`、或 `deadline` 到点。
- 唤醒只投递一次；返回后挂起项删除，调用方用 `next_seq` 续接。
- 同一 Agent 挂起数上限 2，超限返回 `unavailable`；hub 重启时挂起表清空，调用方会收到传输层错误，需重连重发。

## 9. 审计

每次 `tools/call` 写一条 `AuditRecord`：

| 字段 | 取值 |
| --- | --- |
| `layer` | `mcp` |
| `kind` | `tools/call` |
| `actor` | 连接绑定的 `agent_id` |
| `target` | `hub` |
| `task_id` | 从参数或结果推断，无法确定时为 `None` |
| `trace_id` | `ToolContext.trace_id` |
| `method` | 工具名，如 `task.complete` |
| `args_hash` | 规整化参数的 `sha256` |
| `args` | 脱敏后的参数：正文只留哈希与长度，`refs` 原样保留 |
| `result` | `ok` / `error:<code>` / `denied` |
| `duration_ms` | 从 `received_at` 到返回 |

审计写失败不阻塞调用，但会把看板标红并落 stderr 兜底文件（与 top design 的审计约束一致）。

## 10. 测试要点

| 层次 | 用例 |
| --- | --- |
| 单元 | 参数校验边界（8 KiB、200 条、timeout 上下界）；错误码映射；去重表命中 |
| 契约 | 每个工具的返回结构符合 `ToolResultEnvelope`；`unread_*` 恒存在；worker 越权一律 `denied` |
| 集成 | `task.assign` → 调度器派发 → `task.complete` 全链路；`peer.send` → `peer.inbox` 唤醒；`event.ingest` → `event.inbox` 唤醒 |
| 异常 | 依赖不可用时返回 `unavailable` 而不是抛异常；hub 重启后长轮询返回传输层错误 |
| 审计 | 每次调用恰好一条记录；`trace_id` 与内部调用一致；正文不出现在 `args` 里 |

## 11. 未决问题

- `task.list` 对 worker 的强制过滤：忽略参数并在审计记 `args_changed`，还是直接 `denied`？当前取前者。
- 幂等去重表的落点：内存（重启丢失）还是账本表（多一次写）？当前默认内存 + 24 小时过期。
- 长轮询唤醒的公平性：多个挂起项同时匹配时按先来先得，是否需要按任务优先级？
- `tools/list` 是否按角色返回不同清单：当前按角色过滤，隐藏而非拒绝；隐藏后越权调用仍返回 `denied`。
- 审计 `args` 里 `refs` 是否要打成哈希：当前保留明文以支持定位，若涉及敏感路径需再议。

# design spec：MCP 工具面

> 组件级设计：把 [top_design.md](../top_design.md) 第 6.1 节的接口细化到「参数怎么校验、返回什么、谁有权调、错了算哪种错」。
> 上游依赖：数据类型见 [top_design.md](../top_design.md) 第 3–5 节；部件职责见 [structure.md](../structure.md)。
> 本文不含代码实现，只写行为与边界。

## 1. 职责与边界

MCP 工具面（下称「工具面」）是 Agent 访问 hub 的唯一入口，负责：

- 把 MCP `tools/call` 翻译成对注册表、任务账本、任务调度器的调用；
- 校验调用者身份、参数、配额，并把结果包装成统一结构；
- 给每个返回附上未读计数，让 Agent 顺手收信；
- 为 `task.wait` 提供同一 turn 内的长轮询：等任务到终态，或到点返回当前快照；
- 为每次调用写一条审计记录。

不负责：

- **不选人**：派给谁由 lead 在 `task.assign` 里点名，工具面只做在册与占用校验；
- **不裁决权限**：`session/request_permission` 的应答在 ACP 客户端，工具面只承载 `ask.*` 的读写；
- **不推进任务状态机**：状态变化只有调度器与账本两个写入口；
- **不投递 lead 通知**：终态结果与待决策到 lead 的推送/收件箱由 ACP 客户端负责；工具面只提供 `task.wait` 的等待与未读计数，并暴露 `wake_task` 给调度器唤醒等待者；
- **不做业务重试**：失败原样返回错误码，由调用方决定重试或改派。

## 2. 设计结构

数据从 MCP 连接进来：Agent（lead 或 worker）经 stdio 或本机 HTTP 发来 `tools/*` 请求。**图中的箭头表示数据流，标注的是流过去的数据**；返回数据沿原边反向流动，只画一次。分区按 MCP 接口划分——每个接口一个执行区（协议方法一个区，十五个工具各一个区）；**公共流水线与持久化资源不分区**，它们被所有接口共用，画在区外。

```mermaid
flowchart TB
    AGENT["Agent（lead / worker）<br/>发起调用并接收响应"]
    TRANS["MCP 传输层<br/>stdio / HTTP 127.0.0.1"]

    subgraph PROTO["协议方法区：initialize / tools/list / tools/call / cancelled"]
        RECV["receive_call(conn)<br/>收包与解析"]
        INIT["initialize_handler()<br/>握手与能力声明"]
        LIST["list_tools(ctx)<br/>按角色列工具"]
        CALL["handle_tools_call(ctx, name, args)<br/>一次调用的总入口"]
        CANCEL["handle_cancel(poll_id)<br/>取消挂起"]
    end

    subgraph Z1["agent.list 执行区"]
        T1["agent_list<br/>列在册与模板"]
    end
    subgraph Z2["task.assign 执行区"]
        T2["task_assign<br/>建任务入队"]
    end
    subgraph Z3["task.status 执行区"]
        T3["task_status<br/>查任务状态"]
    end
    subgraph Z4["task.list 执行区"]
        T4["task_list<br/>列任务"]
    end
    subgraph Z5["task.complete 执行区"]
        T5["task_complete<br/>交结果"]
    end
    subgraph Z6["task.cancel 执行区"]
        T6["task_cancel<br/>撤回任务"]
    end
    subgraph Z7["peer.send 执行区"]
        T7["peer_send<br/>发同侪消息"]
    end
    subgraph Z8["peer.inbox 执行区"]
        T8["peer_inbox<br/>收同侪消息"]
    end
    subgraph Z9["peer.reply 执行区"]
        T9["peer_reply<br/>回复消息"]
    end
    subgraph Z10["ask.pending 执行区"]
        T10["ask_pending<br/>看待决策"]
    end
    subgraph Z11["ask.answer 执行区"]
        T11["ask_answer<br/>答复待决策"]
    end
    subgraph Z12["event.inbox 执行区"]
        T12["event_inbox<br/>收外部事件"]
    end
    subgraph Z13["event.list 执行区"]
        T13["event_list<br/>列外部事件"]
    end
    subgraph Z14["task.progress 执行区"]
        T14["task_progress<br/>查执行进度"]
    end
    subgraph Z15["task.wait 执行区"]
        T15["task_wait<br/>等任务到终态"]
    end

    BIND["bind_context(conn)<br/>绑定身份与角色"]
    ROLE["check_role(ctx, tool)<br/>权限判定"]
    DEDUP["dedup_lookup(ctx, tool)<br/>幂等查重"]
    VALID["validate_args(tool, args)<br/>参数与边界校验"]
    DISPATCH["dispatch_tool(name)<br/>按名称选处理器"]
    UNREAD["inject_unread(result, ctx)<br/>填未读计数"]
    AUDIT["emit_audit(ctx, tool, ms)<br/>写审计记录"]
    P1["poll_register(poll)<br/>登记挂起"]
    P2["poll_wake(kind, seq)<br/>唤醒等待者"]
    P3["poll_cancel(poll_id)<br/>取消等待"]
    WAIT["wait_registry<br/>task_id → TaskWaitEntry"]
    WAKE["wake_task(task_id, view)<br/>终态后唤醒等待者"]

    SPECS["工具清单（数据）<br/>名称 → 处理器与角色"]
    REG["注册表<br/>在册与占用"]
    LED["任务账本<br/>任务、结果与事件"]
    SCH["任务调度器<br/>派发、取消与终态通知"]
    ACPC["ACP 客户端<br/>待决策挂起"]
    IDX["收件箱索引<br/>未读与游标"]
    ADLOG["审计日志<br/>记录留痕"]
    CLI["CLI 审计查询<br/>只读检索"]

    AGENT --"tools/* 请求报文"--> TRANS
    TRANS --"字节流"--> RECV
    RECV --"InitializeRequest"--> INIT
    RECV --"原始请求 + 连接"--> CALL
    RECV --"poll_id"--> CANCEL
    SPECS --"清单版本"--> INIT
    INIT --"InitializeResult"--> AGENT
    SPECS --"工具清单"--> LIST
    LIST --"工具清单"--> AGENT

    CALL --"连接 + 请求"--> BIND
    BIND --"ToolContext"--> LIST
    BIND --"ToolContext"--> ROLE
    ROLE --"放行标记"--> DEDUP
    DEDUP --"未命中，转校验"--> VALID
    VALID --"规范化参数"--> DISPATCH
    SPECS --"处理器引用"--> DISPATCH
    DISPATCH --"分派"--> T1
    DISPATCH --"分派"--> T2
    DISPATCH --"分派"--> T3
    DISPATCH --"分派"--> T4
    DISPATCH --"分派"--> T5
    DISPATCH --"分派"--> T6
    DISPATCH --"分派"--> T7
    DISPATCH --"分派"--> T8
    DISPATCH --"分派"--> T9
    DISPATCH --"分派"--> T10
    DISPATCH --"分派"--> T11
    DISPATCH --"分派"--> T12
    DISPATCH --"分派"--> T13
    DISPATCH --"分派"--> T14
    DISPATCH --"分派"--> T15

    T1 --"AgentQuery"--> REG
    REG --"AgentPage"--> T1
    T2 --"TaskSpec"--> LED
    T2 --"TaskSpec"--> SCH
    T3 --"TaskId"--> LED
    T4 --"TaskFilter"--> LED
    T5 --"TaskResult"--> LED
    T6 --"TaskId + reason"--> SCH
    T7 --"recipient"--> REG
    T7 --"PeerMessage"--> LED
    T9 --"message_id"--> REG
    T9 --"回复正文"--> LED
    T10 --"TaskId"--> ACPC
    ACPC --"PendingPage"--> T10
    T11 --"DecisionAnswer"--> ACPC
    T8 --"InboxQuery"--> LED
    T8 --"PendingPoll"--> P1
    T12 --"EventQuery"--> LED
    T12 --"PendingPoll"--> P1
    T13 --"EventQuery"--> LED
    T14 --"since_seq"--> LED
    LED --"TaskProgressPage"--> T14
    T15 --"task / events / result(TaskId)"--> LED
    LED --"TaskView / TaskResult"--> T15
    T15 --"登记 TaskWaitEntry"--> WAIT
    WAIT --"TaskWaitEntry(future)"--> T15
    SCH --"wake_task(TaskId, TaskView)"--> WAKE
    WAKE --"完成等待项"--> WAIT
    WAIT --"TaskView"--> T15

    T1 --"结果"--> UNREAD
    T2 --"结果"--> UNREAD
    T3 --"结果"--> UNREAD
    T4 --"结果"--> UNREAD
    T5 --"结果"--> UNREAD
    T6 --"结果"--> UNREAD
    T7 --"结果"--> UNREAD
    T9 --"结果"--> UNREAD
    T10 --"结果"--> UNREAD
    T11 --"结果"--> UNREAD
    T13 --"结果"--> UNREAD
    T14 --"结果"--> UNREAD
    T15 --"结果"--> UNREAD
    P1 --"挂起项"--> P2
    CANCEL --"poll_id"--> P3
    P3 --"取消信号"--> P2
    P2 --"InboxPage / EventPage"--> UNREAD
    UNREAD --"未读查询"--> IDX
    IDX --"未读计数"--> UNREAD
    UNREAD --"ToolResultEnvelope"--> AUDIT
    AUDIT --"AuditRecord"--> ADLOG
    ADLOG --"审计行"--> CLI
    CLI --"查询参数"--> ADLOG
    UNREAD --"响应报文"--> AGENT
```

函数清单：

| 函数 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `receive_call(conn)` | 从 MCP 连接收包、解析 JSON-RPC 并路由到四个入口 | 连接与原始报文 | 解析后的请求 |
| `initialize_handler(req)` | 返回服务名、工具清单版本与能力声明 | `InitializeRequest` | `InitializeResult` |
| `list_tools(ctx)` | 按角色过滤工具清单 | `ToolContext` | `ToolSpec[]` |
| `handle_tools_call(ctx, name, args)` | 一次调用的总入口：解包、走流水线、分派到处理器 | 工具名 + 原始 JSON | `ToolResultEnvelope` |
| `handle_cancel(poll_id)` | 处理 `notifications/cancelled` | `poll_id` | `Ack` |
| `bind_context(conn)` | 建连接时绑定身份与角色，得到 `ToolContext` | MCP 连接 | `ToolContext` |
| `check_role(ctx, tool)` | 按权限矩阵判定能否调用 | `ToolContext`、工具名 | `Ack`（越权为 `denied`） |
| `dedup_lookup(ctx, tool)` | 查幂等去重表，命中即短路 | `ToolContext`、工具名 | 首次结果或 `None` |
| `validate_args(tool, args)` | 结构、长度、边界、游标校验 | 工具名、原始参数 | 规范化参数，或 `invalid_argument` |
| `dispatch_tool(name)` | 工具名到处理器的映射 | 工具名 | 处理器函数 |
| `inject_unread(result, ctx)` | 填 `unread_peer` / `unread_event` 两个计数 | 结果、`ToolContext` | 补齐计数后的结果 |
| `emit_audit(ctx, tool, ms)` | 写一条 `AuditRecord`（`layer=mcp`） | `ToolContext`、工具名、耗时 | 无（入队即返回） |
| `poll_register(poll)` | 登记一个长轮询挂起项 | `PendingPoll` | `poll_id` |
| `poll_wake(kind, seq)` | 新消息或新事件到达时唤醒匹配项 | 类型、序号 | 被唤醒的 `poll_id` 列表 |
| `poll_cancel(poll_id)` | 取消挂起并让其返回空结果 | `poll_id` | `Ack` |
| `task_wait(task_id, timeout_s)` | 等任务到终态；已终态立即返回，否则登记等待 | `TaskId`、`timeout_s` | `TaskWaitResult` |
| `wake_task(task_id, view)` | 调度器在终态迁移后唤醒等待者 | `TaskId`、`TaskView` | 被唤醒的等待项数 |
| 十五个工具处理器 | 见第 8 节的工具规格 | 见各工具参数表 | `ToolResultEnvelope` |

调用规则（设计约束）：

- 处理器**只能**经注册表、任务账本、任务调度器、ACP 客户端改状态；不得互相调用，也不得直接读写数据库。
- 所有返回必须经过 `inject_unread` 与 `emit_audit`，没有例外——包括失败与越权。
- 处理器的参数只从 `validate_args` 的返回值取，禁止再读原始 JSON。
- 长轮询处理器（`peer_inbox`、`event_inbox`）必须走 `poll_register`，不得自行 `sleep` 轮询；`task_wait` 走 `wait_registry`，只由 `wake_task` 或到点唤醒，同样不得自行轮询。
- 所有请求必须先经 `receive_call`，不允许任何函数绕过传输层直接调用处理器；`dispatch_tool` 只能从 `SPECS` 表取处理器，不在代码里写分支。

### 幂等去重（dedup_lookup）解决什么

- **场景**：Agent 或 MCP 客户端遇到超时、断线、上层重试时，会重发同一个 `tools/call`。写类工具照单执行会出问题——重复建任务、重复交结果、重复发消息、重复答复决策。
- **做法**：调用方在请求头带 `client_request_id`；`dedup_lookup` 用 `(actor, tool, client_request_id)` 查 24 小时去重表。命中就把首次的 `ToolResultEnvelope` 原样返回，不再进处理器、不重复改状态。
- **范围**：只对写类工具有意义（`task.assign`、`task.complete`、`task.cancel`、`peer.send`、`peer.reply`、`ask.answer`）；`agent.list`、`task.status`、`task.list`、`task.progress`、`task.wait`、`event.*` 天然可重复调用，命中也不短路。
- **不带键**：按「不去重」处理，重复执行；调用方要幂等就自己带键。
- **代价**：去重表放内存会随重启丢失，放账本则每次调用多一次写；落点见第 12 节未决问题。

## 3. 各工具的调用时序

画图与说明的规则：

- 参与者取自整体架构与设计结构：`receive_call`、公共流水线、各工具处理器、注册表、任务账本、任务调度器、进程管理、ACP 客户端、事件入口、挂起表、等待表、审计日志，以及发起调用的 lead / worker。
- **除公共流水线（`bind_context` / `check_role` / `dedup_lookup` / `validate_args` / `inject_unread` / `emit_audit`，每张图都一样）折叠为一个参与者外，参与本次调用的元素一个都不能省**；箭头标注数据类型与数据。
- 每张图先说明「这是什么过程、谁调用、输入什么、输出什么」，再给有序列表；**列表编号与图中 `autonumber` 的编号一一对应**（`Note` 不占编号）。
- 每一步都必须：① 输入来自前面某步明确产出的东西（第 1 步先把 `conn` 与请求定义清楚）；② 写明对输入做了什么处理；③ 写明产出什么。公共流水线拆成 `check_role`、`dedup_lookup`、`validate_args` 三条独立步骤，各占一个编号。
- 所有架构元素在各图中的出现位置见 3.16 的覆盖表，不出现「没有任何图用到」的函数。

### 3.1 agent.list

过程：一次 `agent.list` 调用；调用方：lead 或 worker；输入：`AgentQuery`；输出：`ToolResultEnvelope(AgentPage)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead / worker
    participant R as receive_call
    participant P as 公共流水线
    participant T as agent_list
    participant G as 注册表
    participant L as 审计日志

    C->>R: tools/call agent.list + AgentQuery
    R->>P: bind_context(conn) → ToolContext
    P->>P: check_role(ToolContext, tool) → 放行
    P->>P: dedup_lookup(actor, tool, request_id) → 未命中
    P->>P: validate_args(tool, raw) → AgentQuery
    P->>T: dispatch_tool → agent_list(AgentQuery)
    T->>G: page(AgentQuery)
    G-->>T: AgentPage
    T-->>P: AgentPage
    P->>L: emit_audit(AuditRecord)
    P-->>C: ToolResultEnvelope(AgentPage, unread_peer, unread_event)
```

1. MCP 传输层把已建立的 stdio 连接 `conn`（建会话时绑定 `agent_id`、`role`、`session_id`）连同 `agent.list` 请求与原始参数（`AgentQuery`）交给 `receive_call`。
2. `receive_call` 调 `bind_context(conn)`：从 `conn` 读出绑定的 `agent_id`、`role`、`session_id` 与请求头里的 `trace_id`，组装成 `ToolContext`；输入 `conn`，输出 `ToolContext`。
3. `check_role(ctx, tool)`：输入 `ToolContext.role` 与工具名，查权限矩阵，输出「放行」；不匹配时返回 `denied`（错误分支见第 9 节）。
4. `dedup_lookup(ctx, tool)`：输入 `actor` + `tool` + `client_request_id`，查 24 小时去重表，输出「未命中」；命中则短路返回首次结果。
5. `validate_args(tool, raw)`：输入工具名与原始 JSON，按该工具的参数表校验类型、长度、边界并补默认值，输出规范化后的 `AgentQuery`。
6. `dispatch_tool(name)`：按工具名在工具清单里取处理器引用，输出 `handler`，并调用 `agent_list(AgentQuery)`。
7. `agent_list(AgentQuery)` 调注册表 `page(AgentQuery)`，输入能力过滤条件。
8. 注册表返回 `AgentPage`（在册 Agent 与可拉起模板）。
9. `agent_list` 把 `AgentPage` 交回公共流水线。
10. `emit_audit(ctx, tool, ms)`：组装 `AuditRecord(layer=mcp, method=agent.list)` 投递审计队列。
11. `inject_unread(result, ctx)`：读收件箱索引与事件游标，补齐 `unread_peer`/`unread_event` 后返回 `ToolResultEnvelope(AgentPage)`。

### 3.2 task.assign

过程：一次 `task.assign` 调用及其异步派发；调用方：lead；输入：`TaskSpec`；输出：`ToolResultEnvelope(TaskReceipt)`，随后异步继续派活。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead
    participant R as receive_call
    participant P as 公共流水线
    participant T as task_assign
    participant K as 任务账本
    participant S as 任务调度器
    participant G as 注册表
    participant M as 进程管理
    participant A as ACP 客户端
    participant W as worker
    participant L as 审计日志

    C->>R: tools/call task.assign + TaskSpec
    R->>P: bind_context(conn) → ToolContext
    P->>P: check_role(ToolContext, tool) → 放行
    P->>P: dedup_lookup(actor, tool, request_id) → 未命中
    P->>P: validate_args(tool, raw) → TaskSpec
    P->>T: dispatch_tool → task_assign(TaskSpec)
    T->>K: create_task(TaskSpec)
    K-->>T: Task(queued)
    T->>S: submit(TaskSpec)
    S-->>T: TaskReceipt
    T-->>P: TaskReceipt
    P->>L: emit_audit(AuditRecord)
    P-->>C: ToolResultEnvelope(TaskReceipt)
    Note over S,W: 以下为异步继续，不在本次工具返回内
    S->>G: get(assignee) → AgentDescriptor
    S->>G: occupy(agent_id, task_id) → true
    alt 点名模板
        S->>M: spawn(AgentTemplate) → ProcessInfo
        M->>G: register(AgentDescriptor)
    end
    S->>A: prompt(SessionId, TaskSpec)
    A->>W: session/prompt(TaskSpec)
```

1. MCP 传输层把已建立的 stdio 连接 `conn`（建会话时绑定 `agent_id`、`role`、`session_id`）连同 `task.assign` 请求与原始参数（`TaskSpec`）交给 `receive_call`。
2. `receive_call` 调 `bind_context(conn)`：从 `conn` 读出绑定的 `agent_id`、`role`、`session_id` 与请求头里的 `trace_id`，组装成 `ToolContext`；输入 `conn`，输出 `ToolContext`。
3. `check_role(ctx, tool)`：输入 `ToolContext.role` 与工具名，查权限矩阵，输出「放行」；不匹配时返回 `denied`（错误分支见第 9 节）。
4. `dedup_lookup(ctx, tool)`：输入 `actor` + `tool` + `client_request_id`，查 24 小时去重表，输出「未命中」；命中则短路返回首次结果。
5. `validate_args(tool, raw)`：输入工具名与原始 JSON，按该工具的参数表校验类型、长度、边界并补默认值，输出规范化后的 `TaskSpec`。
6. `dispatch_tool(name)`：按工具名在工具清单里取处理器引用，输出 `handler`，并调用 `task_assign(TaskSpec)`。
7. `task_assign(TaskSpec)` 调账本 `create_task(TaskSpec)`，把任务写库。
8. 账本返回 `Task(task_id, queued)`。
9. `task_assign` 调调度器 `submit(TaskSpec)`，把任务交给调度队列。
10. 调度器返回 `TaskReceipt`（受理结果）。
11. `task_assign` 把 `TaskReceipt` 交回公共流水线。
12. `emit_audit` 写 `AuditRecord(method=task.assign)`。
13. `inject_unread` 后返回 `ToolResultEnvelope(TaskReceipt)`，工具调用到此结束。
14. 异步继续：调度器调注册表 `get(assignee)`，输入 lead 点名的 agent_id，输出 `AgentDescriptor`。
15. 调度器调注册表 `occupy(agent_id, task_id)`，把该 Agent 标记为占用，输出 `true`。
16. 点名模板时，调度器调进程管理 `spawn(AgentTemplate)`，输入模板与任务号，输出 `ProcessInfo`。
17. 进程管理调注册表 `register(AgentDescriptor)`，把新 Agent 的身份、能力、忙闲登记进去。
18. 调度器调 ACP 客户端 `prompt(SessionId, TaskSpec)`，把任务交给会话。
19. ACP 客户端向 worker 发 `session/prompt(TaskSpec)`，worker 开始执行并流式回 `session/update`。

### 3.3 task.status

过程：一次 `task.status` 调用；调用方：lead 或 worker；输入：`TaskId`；输出：`ToolResultEnvelope(TaskView)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead / worker
    participant R as receive_call
    participant P as 公共流水线
    participant T as task_status
    participant K as 任务账本
    participant L as 审计日志

    C->>R: tools/call task.status + TaskId
    R->>P: bind_context(conn) → ToolContext
    P->>P: check_role(ToolContext, tool) → 放行
    P->>P: dedup_lookup(actor, tool, request_id) → 未命中
    P->>P: validate_args(tool, raw) → TaskId
    P->>T: dispatch_tool → task_status(TaskId)
    T->>K: task(TaskId) + events(TaskId)
    K-->>T: TaskView
    T-->>P: TaskView
    P->>L: emit_audit(AuditRecord)
    P-->>C: ToolResultEnvelope(TaskView)
```

1. MCP 传输层把已建立的 stdio 连接 `conn`（建会话时绑定 `agent_id`、`role`、`session_id`）连同 `task.status` 请求与原始参数（`TaskId`）交给 `receive_call`。
2. `receive_call` 调 `bind_context(conn)`：从 `conn` 读出绑定的 `agent_id`、`role`、`session_id` 与请求头里的 `trace_id`，组装成 `ToolContext`；输入 `conn`，输出 `ToolContext`。
3. `check_role(ctx, tool)`：输入 `ToolContext.role` 与工具名，查权限矩阵，输出「放行」；不匹配时返回 `denied`（错误分支见第 9 节）。
4. `dedup_lookup(ctx, tool)`：输入 `actor` + `tool` + `client_request_id`，查 24 小时去重表，输出「未命中」；命中则短路返回首次结果。
5. `validate_args(tool, raw)`：输入工具名与原始 JSON，按该工具的参数表校验类型、长度、边界并补默认值，输出规范化后的 `TaskId`。
6. `dispatch_tool(name)`：按工具名在工具清单里取处理器引用，输出 `handler`，并调用 `task_status(TaskId)`。
7. `task_status(TaskId)` 调账本 `task(TaskId)` 取任务快照，再调 `events(TaskId)` 取最近状态变化。
8. 账本返回 `TaskView`（任务 + 状态事件）。
9. `task_status` 把 `TaskView` 交回公共流水线。
10. `emit_audit` 写 `AuditRecord(method=task.status)`。
11. `inject_unread` 后返回 `ToolResultEnvelope(TaskView)`。

### 3.4 task.list

过程：一次 `task.list` 调用；调用方：lead 或 worker；输入：`TaskFilter`；输出：`ToolResultEnvelope(TaskListPage)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead / worker
    participant R as receive_call
    participant P as 公共流水线
    participant T as task_list
    participant K as 任务账本
    participant L as 审计日志

    C->>R: tools/call task.list + TaskFilter
    R->>P: bind_context(conn) → ToolContext
    P->>P: check_role(ToolContext, tool) → 放行
    P->>P: dedup_lookup(actor, tool, request_id) → 未命中
    P->>P: validate_args(tool, raw) → TaskFilter
    P->>T: dispatch_tool → task_list(TaskFilter)
    T->>K: page(TaskFilter)
    K-->>T: TaskListPage
    T-->>P: TaskListPage
    P->>L: emit_audit(AuditRecord)
    P-->>C: ToolResultEnvelope(TaskListPage)
```

1. MCP 传输层把已建立的 stdio 连接 `conn`（建会话时绑定 `agent_id`、`role`、`session_id`）连同 `task.list` 请求与原始参数（`TaskFilter`）交给 `receive_call`。
2. `receive_call` 调 `bind_context(conn)`：从 `conn` 读出绑定的 `agent_id`、`role`、`session_id` 与请求头里的 `trace_id`，组装成 `ToolContext`；输入 `conn`，输出 `ToolContext`。
3. `check_role(ctx, tool)`：输入 `ToolContext.role` 与工具名，查权限矩阵，输出「放行」；不匹配时返回 `denied`（错误分支见第 9 节）。
4. `dedup_lookup(ctx, tool)`：输入 `actor` + `tool` + `client_request_id`，查 24 小时去重表，输出「未命中」；命中则短路返回首次结果。
5. `validate_args(tool, raw)`：输入工具名与原始 JSON，按该工具的参数表校验类型、长度、边界并补默认值，输出规范化后的 `TaskFilter`。
6. `dispatch_tool(name)`：按工具名在工具清单里取处理器引用，输出 `handler`，并调用 `task_list(TaskFilter)`。
7. `task_list(TaskFilter)` 调账本 `page(TaskFilter)`；worker 调用时把过滤器里的 `worker` 强制改成自己。
8. 账本返回 `TaskListPage`（任务列表与下一页游标）。
9. `task_list` 把 `TaskListPage` 交回公共流水线。
10. `emit_audit` 写 `AuditRecord(method=task.list)`。
11. `inject_unread` 后返回 `ToolResultEnvelope(TaskListPage)`。

### 3.5 task.complete

过程：一次 `task.complete` 调用及异步释放；调用方：worker；输入：`TaskResult`；输出：`ToolResultEnvelope(Ack)`；结果通知由调度器异步投递，不在本次返回内。

```mermaid
sequenceDiagram
    autonumber
    participant C as worker
    participant R as receive_call
    participant P as 公共流水线
    participant T as task_complete
    participant K as 任务账本
    participant S as 任务调度器
    participant G as 注册表
    participant L as 审计日志

    C->>R: tools/call task.complete + TaskResult
    R->>P: bind_context(conn) → ToolContext
    P->>P: check_role(ToolContext, tool) → 放行
    P->>P: dedup_lookup(actor, tool, request_id) → 未命中
    P->>P: validate_args(tool, raw) → TaskResult
    P->>T: dispatch_tool → task_complete(TaskResult)
    T->>K: attach_result(TaskResult)
    K-->>T: TaskEvent(running → done)
    T-->>P: Ack
    P->>L: emit_audit(AuditRecord)
    P-->>C: ToolResultEnvelope(Ack)
    Note over S,G: 异步收尾
    S->>G: release(agent_id) → Ack
    Note over S,K: 结果由调度器读 result 后经 ACP notify_lead 投递，并 wake_task 唤醒 task.wait 等待者；本图不展开
```

1. MCP 传输层把已建立的 stdio 连接 `conn`（建会话时绑定 `agent_id`、`role`、`session_id`）连同 `task.complete` 请求与原始参数（`TaskResult`）交给 `receive_call`。
2. `receive_call` 调 `bind_context(conn)`：从 `conn` 读出绑定的 `agent_id`、`role`、`session_id` 与请求头里的 `trace_id`，组装成 `ToolContext`；输入 `conn`，输出 `ToolContext`。
3. `check_role(ctx, tool)`：输入 `ToolContext.role` 与工具名，查权限矩阵，输出「放行」；不匹配时返回 `denied`（错误分支见第 9 节）。
4. `dedup_lookup(ctx, tool)`：输入 `actor` + `tool` + `client_request_id`，查 24 小时去重表，输出「未命中」；命中则短路返回首次结果。
5. `validate_args(tool, raw)`：输入工具名与原始 JSON，按该工具的参数表校验类型、长度、边界并补默认值，输出规范化后的 `TaskResult`。
6. `dispatch_tool(name)`：按工具名在工具清单里取处理器引用，输出 `handler`，并调用 `task_complete(TaskResult)`。
7. `task_complete(TaskResult)` 调账本 `attach_result(TaskResult)`，把结果与证据写进任务。
8. 账本返回 `TaskEvent(running → done)`，任务进入终态。
9. `task_complete` 把 `Ack` 交回公共流水线。
10. `emit_audit` 写 `AuditRecord(method=task.complete)`。
11. `inject_unread` 后返回 `ToolResultEnvelope(Ack)`。
12. 异步收尾：调度器调注册表 `release(agent_id)`，释放该 Agent 的占用。

### 3.6 task.cancel

过程：一次 `task.cancel` 调用，含中断轮次与释放占用；调用方：lead；输入：`TaskId` 与 `reason`；输出：`ToolResultEnvelope(Ack)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead
    participant R as receive_call
    participant P as 公共流水线
    participant T as task_cancel
    participant S as 任务调度器
    participant A as ACP 客户端
    participant W as worker
    participant K as 任务账本
    participant G as 注册表
    participant L as 审计日志

    C->>R: tools/call task.cancel + TaskId + reason
    R->>P: bind_context(conn) → ToolContext
    P->>P: check_role(ToolContext, tool) → 放行
    P->>P: dedup_lookup(actor, tool, request_id) → 未命中
    P->>P: validate_args(tool, raw) → TaskId
    P->>T: dispatch_tool → task_cancel(TaskId, reason)
    T->>S: cancel(TaskId, reason)
    S->>A: session/cancel(SessionId)
    A->>W: 取消通知
    A-->>S: Ack
    S-->>T: Ack
    T->>K: transition(TaskId, cancelled)
    K-->>T: TaskEvent(running → cancelled)
    T-->>P: Ack
    S->>G: release(agent_id) → Ack
    P->>L: emit_audit(AuditRecord)
    P-->>C: ToolResultEnvelope(Ack)
```

1. MCP 传输层把已建立的 stdio 连接 `conn`（建会话时绑定 `agent_id`、`role`、`session_id`）连同 `task.cancel` 请求与原始参数（`TaskId` 与 `reason`）交给 `receive_call`。
2. `receive_call` 调 `bind_context(conn)`：从 `conn` 读出绑定的 `agent_id`、`role`、`session_id` 与请求头里的 `trace_id`，组装成 `ToolContext`；输入 `conn`，输出 `ToolContext`。
3. `check_role(ctx, tool)`：输入 `ToolContext.role` 与工具名，查权限矩阵，输出「放行」；不匹配时返回 `denied`（错误分支见第 9 节）。
4. `dedup_lookup(ctx, tool)`：输入 `actor` + `tool` + `client_request_id`，查 24 小时去重表，输出「未命中」；命中则短路返回首次结果。
5. `validate_args(tool, raw)`：输入工具名与原始 JSON，按该工具的参数表校验类型、长度、边界并补默认值，输出规范化后的 `TaskId` 与 `reason`。
6. `dispatch_tool(name)`：按工具名在工具清单里取处理器引用，输出 `handler`，并调用 `task_cancel(TaskId, reason)`。
7. `task_cancel(TaskId, reason)` 调调度器 `cancel(TaskId, reason)`。
8. 调度器调 ACP 客户端 `session/cancel(SessionId)`，要求中断当前轮次。
9. ACP 客户端把取消通知发给 worker。
10. ACP 客户端向调度器回 `Ack`。
11. 调度器向 `task_cancel` 回 `Ack`。
12. `task_cancel` 调账本 `transition(TaskId, cancelled)`，把任务置为终态。
13. 账本返回 `TaskEvent(running → cancelled)`。
14. `task_cancel` 把 `Ack` 交回公共流水线。
15. 调度器调注册表 `release(agent_id)`，释放占用。
16. `emit_audit` 写 `AuditRecord(method=task.cancel)`。
17. `inject_unread` 后返回 `ToolResultEnvelope(Ack)`。

### 3.7 peer.send

过程：一次 `peer.send` 调用；调用方：lead 或 worker；输入：`PeerMessage`；输出：`ToolResultEnvelope(PeerDelivery)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead / worker
    participant R as receive_call
    participant P as 公共流水线
    participant T as peer_send
    participant G as 注册表
    participant K as 任务账本
    participant L as 审计日志

    C->>R: tools/call peer.send + PeerMessage
    R->>P: bind_context(conn) → ToolContext
    P->>P: check_role(ToolContext, tool) → 放行
    P->>P: dedup_lookup(actor, tool, request_id) → 未命中
    P->>P: validate_args(tool, raw) → PeerMessage
    P->>T: dispatch_tool → peer_send(PeerMessage)
    T->>G: get(recipient) → AgentDescriptor
    T->>K: 写入收件箱(PeerMessage)
    K-->>T: PeerDelivery
    T-->>P: PeerDelivery
    P->>L: emit_audit(AuditRecord)
    P-->>C: ToolResultEnvelope(PeerDelivery)
```

1. MCP 传输层把已建立的 stdio 连接 `conn`（建会话时绑定 `agent_id`、`role`、`session_id`）连同 `peer.send` 请求与原始参数（`PeerMessage`）交给 `receive_call`。
2. `receive_call` 调 `bind_context(conn)`：从 `conn` 读出绑定的 `agent_id`、`role`、`session_id` 与请求头里的 `trace_id`，组装成 `ToolContext`；输入 `conn`，输出 `ToolContext`。
3. `check_role(ctx, tool)`：输入 `ToolContext.role` 与工具名，查权限矩阵，输出「放行」；不匹配时返回 `denied`（错误分支见第 9 节）。
4. `dedup_lookup(ctx, tool)`：输入 `actor` + `tool` + `client_request_id`，查 24 小时去重表，输出「未命中」；命中则短路返回首次结果。
5. `validate_args(tool, raw)`：输入工具名与原始 JSON，按该工具的参数表校验类型、长度、边界并补默认值，输出规范化后的 `PeerMessage`。
6. `dispatch_tool(name)`：按工具名在工具清单里取处理器引用，输出 `handler`，并调用 `peer_send(PeerMessage)`。
7. `peer_send(PeerMessage)` 调注册表 `get(recipient)`，确认接收方在册与忙闲。
8. `peer_send` 调账本写入收件箱，输入 `PeerMessage`（发送方、接收方、任务号、正文）。
9. 账本返回 `PeerDelivery`：`delivered` 已入箱、`queued` 等对方来取、`undeliverable` 不可达。
10. `peer_send` 把 `PeerDelivery` 交回公共流水线。
11. `emit_audit` 写 `AuditRecord(method=peer.send)`。
12. `inject_unread` 后返回 `ToolResultEnvelope(PeerDelivery)`。

### 3.8 peer.inbox

过程：一次 `peer.inbox` 调用，含无消息时的挂起等待；调用方：worker；输入：`InboxQuery`；输出：`ToolResultEnvelope(InboxPage)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as worker
    participant R as receive_call
    participant P as 公共流水线
    participant T as peer_inbox
    participant K as 任务账本
    participant Q as 挂起表
    participant L as 审计日志

    C->>R: tools/call peer.inbox + InboxQuery
    R->>P: bind_context(conn) → ToolContext
    P->>P: check_role(ToolContext, tool) → 放行
    P->>P: dedup_lookup(actor, tool, request_id) → 未命中
    P->>P: validate_args(tool, raw) → InboxQuery
    P->>T: dispatch_tool → peer_inbox(InboxQuery)
    T->>K: 未读(recipient, since_seq)
    K-->>T: 消息列表或空
    alt 有消息
        T-->>P: InboxPage
    else 无消息且 timeout_s > 0
        T->>Q: poll_register(PendingPoll) → poll_id
        Q-->>T: poll_wake(InboxPage) 或超时
        T-->>P: InboxPage
    end
    P->>L: emit_audit(AuditRecord)
    P-->>C: ToolResultEnvelope(InboxPage)
```

1. MCP 传输层把已建立的 stdio 连接 `conn`（建会话时绑定 `agent_id`、`role`、`session_id`）连同 `peer.inbox` 请求与原始参数（`InboxQuery`）交给 `receive_call`。
2. `receive_call` 调 `bind_context(conn)`：从 `conn` 读出绑定的 `agent_id`、`role`、`session_id` 与请求头里的 `trace_id`，组装成 `ToolContext`；输入 `conn`，输出 `ToolContext`。
3. `check_role(ctx, tool)`：输入 `ToolContext.role` 与工具名，查权限矩阵，输出「放行」；不匹配时返回 `denied`（错误分支见第 9 节）。
4. `dedup_lookup(ctx, tool)`：输入 `actor` + `tool` + `client_request_id`，查 24 小时去重表，输出「未命中」；命中则短路返回首次结果。
5. `validate_args(tool, raw)`：输入工具名与原始 JSON，按该工具的参数表校验类型、长度、边界并补默认值，输出规范化后的 `InboxQuery`。
6. `dispatch_tool(name)`：按工具名在工具清单里取处理器引用，输出 `handler`，并调用 `peer_inbox(InboxQuery)`。
7. `peer_inbox(InboxQuery)` 调账本查未读：按 `recipient` 与 `since_seq` 过滤。
8. 账本返回消息列表或空。
9. 有消息分支：`peer_inbox` 直接把 `InboxPage` 交回公共流水线。
10. 无消息且 `timeout_s > 0` 分支：调挂起表 `poll_register(PendingPoll)`，登记接收方、游标与截止时间，输出 `poll_id`。
11. 挂起表在匹配消息到达时 `poll_wake(InboxPage)` 返回结果，或到点超时返回空页。
12. `peer_inbox` 把 `InboxPage` 交回公共流水线。
13. `emit_audit` 写 `AuditRecord(method=peer.inbox)`。
14. `inject_unread` 后返回 `ToolResultEnvelope(InboxPage)`。

### 3.9 peer.reply

过程：一次 `peer.reply` 调用；调用方：worker；输入：`MessageId` 与回复正文；输出：`ToolResultEnvelope(Ack)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as worker
    participant R as receive_call
    participant P as 公共流水线
    participant T as peer_reply
    participant K as 任务账本
    participant L as 审计日志

    C->>R: tools/call peer.reply + MessageId + body
    R->>P: bind_context(conn) → ToolContext
    P->>P: check_role(ToolContext, tool) → 放行
    P->>P: dedup_lookup(actor, tool, request_id) → 未命中
    P->>P: validate_args(tool, raw) → MessageId
    P->>T: dispatch_tool → peer_reply(MessageId, body)
    T->>K: 校验原消息类型并标记已回复
    K-->>T: Ack
    T-->>P: Ack
    P->>L: emit_audit(AuditRecord)
    P-->>C: ToolResultEnvelope(Ack)
```

1. MCP 传输层把已建立的 stdio 连接 `conn`（建会话时绑定 `agent_id`、`role`、`session_id`）连同 `peer.reply` 请求与原始参数（`MessageId` 与正文）交给 `receive_call`。
2. `receive_call` 调 `bind_context(conn)`：从 `conn` 读出绑定的 `agent_id`、`role`、`session_id` 与请求头里的 `trace_id`，组装成 `ToolContext`；输入 `conn`，输出 `ToolContext`。
3. `check_role(ctx, tool)`：输入 `ToolContext.role` 与工具名，查权限矩阵，输出「放行」；不匹配时返回 `denied`（错误分支见第 9 节）。
4. `dedup_lookup(ctx, tool)`：输入 `actor` + `tool` + `client_request_id`，查 24 小时去重表，输出「未命中」；命中则短路返回首次结果。
5. `validate_args(tool, raw)`：输入工具名与原始 JSON，按该工具的参数表校验类型、长度、边界并补默认值，输出规范化后的 `MessageId` 与正文。
6. `dispatch_tool(name)`：按工具名在工具清单里取处理器引用，输出 `handler`，并调用 `peer_reply(MessageId, body)`。
7. `peer_reply(MessageId, body)` 调账本：取原消息，校验它是 `request` 且未被回复，然后标记已回复。
8. 账本返回 `Ack`。
9. `peer_reply` 把 `Ack` 交回公共流水线。
10. `emit_audit` 写 `AuditRecord(method=peer.reply)`。
11. `inject_unread` 后返回 `ToolResultEnvelope(Ack)`。

### 3.10 ask.pending

过程：一次 `ask.pending` 调用；调用方：lead；输入：可选 `TaskId`；输出：`ToolResultEnvelope(PendingPage)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead
    participant R as receive_call
    participant P as 公共流水线
    participant T as ask_pending
    participant A as ACP 客户端
    participant L as 审计日志

    C->>R: tools/call ask.pending + TaskId
    R->>P: bind_context(conn) → ToolContext
    P->>P: check_role(ToolContext, tool) → 放行
    P->>P: dedup_lookup(actor, tool, request_id) → 未命中
    P->>P: validate_args(tool, raw) → TaskId
    P->>T: dispatch_tool → ask_pending(TaskId)
    T->>A: 列待决策(PendingQuery)
    A-->>T: PendingPage
    T-->>P: PendingPage
    P->>L: emit_audit(AuditRecord)
    P-->>C: ToolResultEnvelope(PendingPage)
```

1. MCP 传输层把已建立的 stdio 连接 `conn`（建会话时绑定 `agent_id`、`role`、`session_id`）连同 `ask.pending` 请求与原始参数（可选 `TaskId`）交给 `receive_call`。
2. `receive_call` 调 `bind_context(conn)`：从 `conn` 读出绑定的 `agent_id`、`role`、`session_id` 与请求头里的 `trace_id`，组装成 `ToolContext`；输入 `conn`，输出 `ToolContext`。
3. `check_role(ctx, tool)`：输入 `ToolContext.role` 与工具名，查权限矩阵，输出「放行」；不匹配时返回 `denied`（错误分支见第 9 节）。
4. `dedup_lookup(ctx, tool)`：输入 `actor` + `tool` + `client_request_id`，查 24 小时去重表，输出「未命中」；命中则短路返回首次结果。
5. `validate_args(tool, raw)`：输入工具名与原始 JSON，按该工具的参数表校验类型、长度、边界并补默认值，输出规范化后的 可选 `TaskId`。
6. `dispatch_tool(name)`：按工具名在工具清单里取处理器引用，输出 `handler`，并调用 `ask_pending(TaskId)`。
7. `ask_pending(TaskId)` 调 ACP 客户端列待决策，输入过滤条件。
8. ACP 客户端返回 `PendingPage`（每条含 `PermissionAsk` 与 `remaining_s`）。
9. `ask_pending` 把 `PendingPage` 交回公共流水线。
10. `emit_audit` 写 `AuditRecord(method=ask.pending)`。
11. `inject_unread` 后返回 `ToolResultEnvelope(PendingPage)`。

### 3.11 ask.answer

过程：一次 `ask.answer` 调用；调用方：lead；输入：`DecisionAnswer`；输出：`ToolResultEnvelope(Ack)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead
    participant R as receive_call
    participant P as 公共流水线
    participant T as ask_answer
    participant A as ACP 客户端
    participant L as 审计日志

    C->>R: tools/call ask.answer + DecisionAnswer
    R->>P: bind_context(conn) → ToolContext
    P->>P: check_role(ToolContext, tool) → 放行
    P->>P: dedup_lookup(actor, tool, request_id) → 未命中
    P->>P: validate_args(tool, raw) → DecisionAnswer
    P->>T: dispatch_tool → ask_answer(DecisionAnswer)
    T->>A: resolve(QuestionId, PermissionDecision)
    A-->>T: Ack
    T-->>P: Ack
    P->>L: emit_audit(AuditRecord)
    P-->>C: ToolResultEnvelope(Ack)
```

1. MCP 传输层把已建立的 stdio 连接 `conn`（建会话时绑定 `agent_id`、`role`、`session_id`）连同 `ask.answer` 请求与原始参数（`DecisionAnswer`）交给 `receive_call`。
2. `receive_call` 调 `bind_context(conn)`：从 `conn` 读出绑定的 `agent_id`、`role`、`session_id` 与请求头里的 `trace_id`，组装成 `ToolContext`；输入 `conn`，输出 `ToolContext`。
3. `check_role(ctx, tool)`：输入 `ToolContext.role` 与工具名，查权限矩阵，输出「放行」；不匹配时返回 `denied`（错误分支见第 9 节）。
4. `dedup_lookup(ctx, tool)`：输入 `actor` + `tool` + `client_request_id`，查 24 小时去重表，输出「未命中」；命中则短路返回首次结果。
5. `validate_args(tool, raw)`：输入工具名与原始 JSON，按该工具的参数表校验类型、长度、边界并补默认值，输出规范化后的 `DecisionAnswer`。
6. `dispatch_tool(name)`：按工具名在工具清单里取处理器引用，输出 `handler`，并调用 `ask_answer(DecisionAnswer)`。
7. `ask_answer(DecisionAnswer)` 调 ACP 客户端 `resolve(question_id, decision)`，把答复交给等待中的会话。
8. ACP 客户端返回 `Ack`（已回填给 worker）。
9. `ask_answer` 把 `Ack` 交回公共流水线。
10. `emit_audit` 写 `AuditRecord(method=ask.answer)`。
11. `inject_unread` 后返回 `ToolResultEnvelope(Ack)`。

### 3.12 event.inbox

过程：一次 `event.inbox` 调用，含挂起等待与外部事件写入；调用方：worker；输入：`EventQuery`；输出：`ToolResultEnvelope(EventPage)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as worker
    participant R as receive_call
    participant P as 公共流水线
    participant T as event_inbox
    participant E as 事件入口
    participant K as 任务账本
    participant Q as 挂起表
    participant L as 审计日志

    C->>R: tools/call event.inbox + EventQuery
    R->>P: bind_context(conn) → ToolContext
    P->>P: check_role(ToolContext, tool) → 放行
    P->>P: dedup_lookup(actor, tool, request_id) → 未命中
    P->>P: validate_args(tool, raw) → EventQuery
    P->>T: dispatch_tool → event_inbox(EventQuery)
    T->>K: 取事件(since_seq, types)
    K-->>T: 事件列表或空
    alt 有事件
        T-->>P: EventPage
    else 无事件且 timeout_s > 0
        T->>Q: poll_register(PendingPoll) → poll_id
        Note over E,K: 外部事件到达时 事件入口 ingest(RawEvent) 写账本
        E->>K: 写 ExternalEvent(seq)
        Q-->>T: poll_wake(EventPage) 或超时
        T-->>P: EventPage
    end
    P->>L: emit_audit(AuditRecord)
    P-->>C: ToolResultEnvelope(EventPage)
```

1. MCP 传输层把已建立的 stdio 连接 `conn`（建会话时绑定 `agent_id`、`role`、`session_id`）连同 `event.inbox` 请求与原始参数（`EventQuery`）交给 `receive_call`。
2. `receive_call` 调 `bind_context(conn)`：从 `conn` 读出绑定的 `agent_id`、`role`、`session_id` 与请求头里的 `trace_id`，组装成 `ToolContext`；输入 `conn`，输出 `ToolContext`。
3. `check_role(ctx, tool)`：输入 `ToolContext.role` 与工具名，查权限矩阵，输出「放行」；不匹配时返回 `denied`（错误分支见第 9 节）。
4. `dedup_lookup(ctx, tool)`：输入 `actor` + `tool` + `client_request_id`，查 24 小时去重表，输出「未命中」；命中则短路返回首次结果。
5. `validate_args(tool, raw)`：输入工具名与原始 JSON，按该工具的参数表校验类型、长度、边界并补默认值，输出规范化后的 `EventQuery`。
6. `dispatch_tool(name)`：按工具名在工具清单里取处理器引用，输出 `handler`，并调用 `event_inbox(EventQuery)`。
7. `event_inbox(EventQuery)` 调账本取事件：按 `since_seq`、`types` 过滤。
8. 账本返回事件列表或空。
9. 有事件分支：`event_inbox` 把 `EventPage` 交回公共流水线。
10. 无事件且 `timeout_s > 0` 分支：调挂起表 `poll_register(PendingPoll)`，输出 `poll_id`。
11. 外部事件到达时，事件入口调账本写入 `ExternalEvent(seq)`（校验来源并归一化后落库）。
12. 挂起表被 `poll_wake(EventPage)` 唤醒返回结果，或到点超时返回空页。
13. `event_inbox` 把 `EventPage` 交回公共流水线。
14. `emit_audit` 写 `AuditRecord(method=event.inbox)`。
15. `inject_unread` 后返回 `ToolResultEnvelope(EventPage)`。

### 3.13 event.list

过程：一次 `event.list` 调用；调用方：worker；输入：`EventQuery`；输出：`ToolResultEnvelope(EventPage)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as worker
    participant R as receive_call
    participant P as 公共流水线
    participant T as event_list
    participant K as 任务账本
    participant L as 审计日志

    C->>R: tools/call event.list + EventQuery
    R->>P: bind_context(conn) → ToolContext
    P->>P: check_role(ToolContext, tool) → 放行
    P->>P: dedup_lookup(actor, tool, request_id) → 未命中
    P->>P: validate_args(tool, raw) → EventQuery
    P->>T: dispatch_tool → event_list(EventQuery)
    T->>K: 查事件(since_seq, limit)
    K-->>T: EventPage
    T-->>P: EventPage
    P->>L: emit_audit(AuditRecord)
    P-->>C: ToolResultEnvelope(EventPage)
```

1. MCP 传输层把已建立的 stdio 连接 `conn`（建会话时绑定 `agent_id`、`role`、`session_id`）连同 `event.list` 请求与原始参数（`EventQuery`）交给 `receive_call`。
2. `receive_call` 调 `bind_context(conn)`：从 `conn` 读出绑定的 `agent_id`、`role`、`session_id` 与请求头里的 `trace_id`，组装成 `ToolContext`；输入 `conn`，输出 `ToolContext`。
3. `check_role(ctx, tool)`：输入 `ToolContext.role` 与工具名，查权限矩阵，输出「放行」；不匹配时返回 `denied`（错误分支见第 9 节）。
4. `dedup_lookup(ctx, tool)`：输入 `actor` + `tool` + `client_request_id`，查 24 小时去重表，输出「未命中」；命中则短路返回首次结果。
5. `validate_args(tool, raw)`：输入工具名与原始 JSON，按该工具的参数表校验类型、长度、边界并补默认值，输出规范化后的 `EventQuery`。
6. `dispatch_tool(name)`：按工具名在工具清单里取处理器引用，输出 `handler`，并调用 `event_list(EventQuery)`。
7. `event_list(EventQuery)` 调账本按 `since_seq` 与 `limit` 查事件。
8. 账本返回 `EventPage`。
9. `event_list` 把 `EventPage` 交回公共流水线。
10. `emit_audit` 写 `AuditRecord(method=event.list)`。
11. `inject_unread` 后返回 `ToolResultEnvelope(EventPage)`。

### 3.14 task.progress

过程：一次 `task.progress` 调用；调用方：lead；输入：`TaskId` 与 `since_seq`；输出：`ToolResultEnvelope(TaskProgressPage)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead
    participant R as receive_call
    participant P as 公共流水线
    participant T as task_progress
    participant K as 任务账本
    participant L as 审计日志

    C->>R: tools/call task.progress + TaskId + since_seq
    R->>P: bind_context(conn) → ToolContext
    P->>P: check_role(ToolContext, tool) → 放行
    P->>P: dedup_lookup(actor, tool, request_id) → 未命中
    P->>P: validate_args(tool, raw) → TaskId, since_seq
    P->>T: dispatch_tool → task_progress(TaskId, since_seq, limit)
    T->>K: progress(TaskId, since_seq, limit)
    K-->>T: TaskProgressPage
    T-->>P: TaskProgressPage
    P->>L: emit_audit(AuditRecord)
    P-->>C: ToolResultEnvelope(TaskProgressPage)
```

1. MCP 传输层把已建立的 stdio 连接 `conn`（建会话时绑定 `agent_id`、`role`、`session_id`）连同 `task.progress` 请求与原始参数（`TaskId` 与 `since_seq`）交给 `receive_call`。
2. `receive_call` 调 `bind_context(conn)`：从 `conn` 读出绑定的 `agent_id`、`role`、`session_id` 与请求头里的 `trace_id`，组装成 `ToolContext`；输入 `conn`，输出 `ToolContext`。
3. `check_role(ctx, tool)`：输入 `ToolContext.role` 与工具名，查权限矩阵，输出「放行」；不匹配时返回 `denied`（错误分支见第 9 节）。
4. `dedup_lookup(ctx, tool)`：输入 `actor` + `tool` + `client_request_id`，查 24 小时去重表，输出「未命中」；命中则短路返回首次结果。
5. `validate_args(tool, raw)`：输入工具名与原始 JSON，按该工具的参数表校验类型、长度、边界并补默认值，输出规范化后的 `TaskId` 与 `since_seq`。
6. `dispatch_tool(name)`：按工具名在工具清单里取处理器引用，输出 `handler`，并调用 `task_progress(TaskId, since_seq, limit)`。
7. `task_progress(TaskId, since_seq, limit)` 调账本 `progress(...)` 取增量进度行。
8. 账本返回 `TaskProgressPage`（事件 + `next_seq` + 当前 `task_state`）。
9. `task_progress` 把 `TaskProgressPage` 交回公共流水线。
10. `emit_audit` 写 `AuditRecord(method=task.progress)`。
11. `inject_unread` 后返回 `ToolResultEnvelope(TaskProgressPage)`。

### 3.15 task.wait

过程：一次 `task.wait` 长轮询；调用方：lead；输入：`TaskId` 与 `timeout_s`；输出：`ToolResultEnvelope(TaskWaitResult)`，到点返回当前快照并置 `timed_out`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead
    participant R as receive_call
    participant P as 公共流水线
    participant T as task_wait
    participant K as 任务账本
    participant Q as 等待表
    participant S as 任务调度器
    participant L as 审计日志

    C->>R: tools/call task.wait + TaskId + timeout_s
    R->>P: bind_context(conn) → ToolContext
    P->>P: check_role(ToolContext, tool) → 放行（仅 lead）
    P->>P: dedup_lookup(actor, tool, request_id) → 未命中
    P->>P: validate_args(tool, raw) → TaskId, timeout_s
    P->>T: dispatch_tool → task_wait(TaskId, timeout_s)
    T->>K: task(TaskId) + events(TaskId)
    K-->>T: TaskView(task, last_events)
    alt 任务已终态
        T->>K: result(TaskId)
        K-->>T: TaskResult 或 None
        T-->>P: TaskWaitResult(task, result, timed_out=false)
    else 未终态
        T->>Q: wait_register(TaskId, deadline)
        Q-->>T: TaskWaitEntry(future)
        Note over S,Q: 以下为异步：任务进入终态后由调度器唤醒
        alt 被 wake_task 唤醒
            S->>Q: wake_task(TaskId, TaskView)
            Q-->>T: TaskView
            T->>K: result(TaskId)
            K-->>T: TaskResult 或 None
            T-->>P: TaskWaitResult(task, result, timed_out=false)
        else 到点超时
            Q-->>T: 超时信号
            T->>K: task(TaskId) + events(TaskId)
            K-->>T: TaskView(task, last_events)
            T-->>P: TaskWaitResult(task, None, timed_out=true)
        end
        T->>Q: wait_clear(TaskId)
    end
    P->>L: emit_audit(AuditRecord)
    P-->>C: ToolResultEnvelope(TaskWaitResult)
```

1. lead 在同一个 turn 内把 `task_id`、`timeout_s`（默认 30，允许 1..60）与请求交给 `receive_call`；这是本工具唯一的入口。
2. `receive_call` 调 `bind_context(conn)`：从 `conn` 读出绑定的 `agent_id`、`role`、`session_id` 与请求头里的 `trace_id`，组装成 `ToolContext`。
3. `check_role(ctx, tool)`：查权限矩阵，只有 lead 可调；worker 调用返回 `denied`（见 7.2）；通过时输出「放行」。
4. `dedup_lookup(ctx, tool)`：`task.wait` 是只读工具，不在去重表里短路；输出「未命中」。
5. `validate_args(tool, raw)`：校验 `task_id` 为正整数、`timeout_s` 为整数并夹到 1..60，输出规范化后的 `TaskId` 与 `timeout_s`。
6. `dispatch_tool(name)`：按工具名取处理器引用，输出 `handler`，并调用 `task_wait(TaskId, timeout_s)`。
7. `task_wait(TaskId, timeout_s)` 调账本 `task(TaskId)` 与 `events(TaskId)`，取任务当前快照与最近状态变化，组装 `TaskView`；任务不存在时第 8 步返回空，按 8.15 的错误映射返回 `not_found`，不登记等待。
8. 账本返回 `TaskView(task, last_events)`，供第 9 步判定是否已在终态。
9. 已终态分支：`task_wait` 调账本 `result(TaskId)` 取结果；只有 `done` 有结果，`failed` / `cancelled` 得到 `None`。
10. 账本返回 `TaskResult` 或 `None`。
11. `task_wait` 组装 `TaskWaitResult(task, result, timed_out=false)` 交回公共流水线，立即返回，不登记等待。
12. 未终态分支：`task_wait` 调等待表 `wait_register(TaskId, deadline)`，登记截止时间与内部 future；同一任务已有等待项时返回 `conflict`（见 8.15）。
13. 等待表返回 `TaskWaitEntry(future)`，此后 `task_wait` 只在 future 上等待，不轮询账本。
14. 异步等待：调度器在任务进入终态后调 `wake_task(TaskId, TaskView)`（调用点见调度器 design 8.7）。
15. 等待表按 `task_id` 找到等待项，用 `TaskView` 完成 future，把快照交回等待中的 `task_wait`。
16. 被唤醒分支：`task_wait` 调账本 `result(TaskId)` 取结果。
17. 账本返回 `TaskResult` 或 `None`；`done` 时带结果，`failed` / `cancelled` 为 `None`。
18. `task_wait` 组装 `TaskWaitResult(task, result, timed_out=false)` 交回公共流水线。
19. 到点分支：等待表在 `deadline` 到点时交回超时信号，`task_wait` 结束等待。
20. `task_wait` 重新调 `task(TaskId)` 与 `events(TaskId)` 取当前快照与最近状态变化，避免返回第 7 步登记前的旧状态。
21. 账本返回 `TaskView(task, last_events)`。
22. `task_wait` 返回 `TaskWaitResult(task, None, timed_out=true)`；超时是正常返回值，不设错误码。
23. 两个分支都在返回前调等待表 `wait_clear(TaskId)`，注销等待项，避免 `wake_task` 写到已经结束的等待。
24. `emit_audit` 写 `AuditRecord(method=task.wait)`：`result` 记 `ok` 或 `timeout`，`args` 只含 `task_id` 与 `timeout_s`。
25. `inject_unread` 后返回 `ToolResultEnvelope(TaskWaitResult)`；`timed_out` 放在 `data` 里，调用方据此决定是继续等还是先做别的。

### 3.16 架构元素覆盖表

每个架构元素至少在一张时序图里出现；不直接参与 MCP 调用的元素也标出它出现在哪条链路，避免「图里没有、以为没用」。

| 架构元素 | 出现在 | 说明 |
| --- | --- | --- |
| 用户 | structure.md 一次派活 | 只与 lead 对话，不进 MCP 调用 |
| lead | 3.1–3.7、3.10、3.11、3.14、3.15 | 作为调用方或异步接收方 |
| worker | 3.2、3.5、3.6、3.8、3.9、3.12 | 作为调用方或被 ACP 客户端下发 |
| receive_call | 全部 15 张 | 每个请求的入口 |
| 公共流水线 | 全部 15 张（折叠） | 六个函数在每张图中相同 |
| agent_list / task_assign / … / task_wait | 3.1–3.15 各一张 | 一一对应 |
| 注册表 | 3.1、3.2、3.5、3.6、3.7 | 查询在册、占用与释放 |
| 任务账本 | 3.2–3.9、3.12–3.15 | 任务、消息、事件、进度、结果 |
| 任务调度器 | 3.2、3.5、3.6、3.15 | 提交、取消、释放、`wake_task` 唤醒 |
| 进程管理 | 3.2（点名模板分支） | 拉起新 worker |
| ACP 客户端 | 3.2、3.6、3.10、3.11 | 会话下发、取消、待决策 |
| 事件入口 | 3.12 | 外部事件归一化并落账本 |
| 挂起表 | 3.8、3.12 | 长轮询登记与唤醒 |
| 等待表 | 3.15 | `task.wait` 的登记、唤醒与注销 |
| 审计日志 | 全部 15 张 | 每次调用一条记录 |
| 看板导出 / 浏览器页 / 桌面窗口 | structure.md 看板一节 | 旁路读 `state/`，不调 MCP 工具面 |
| 外部事件源 | structure.md 订阅一节、3.12 | 只经事件入口进入 |

## 4. 依赖与调用方向

| 依赖 | 用途 | 方向 |
| --- | --- | --- |
| 注册表 | 查在册 Agent、能力、忙闲；占用与释放 | 同步调用 |
| 任务账本 | 建任务、写状态变化、查任务与事件 | 同步调用 |
| 任务调度器 | 提交派活、取消、查询在飞 | 同步调用 |
| 审计日志 | 每次调用写一条记录 | 入队即返回 |
| 事件订阅表 | `event.inbox` 的挂起与唤醒 | 回调注册 |
| 收件箱索引 | `peer.inbox` 的未读与游标 | 回调注册 |
| ACP 客户端 | `ask.*` 的待决策挂起与答复回填 | 回调注册 |

工具面自身不持有业务状态，只持有三类运行时结构：**挂起的长轮询**、**幂等去重表**与**`task.wait` 的等待登记**。

## 5. 运行时结构

### 5.1 ToolContext

每次 `tools/call` 由传输层构造，贯穿一次调用；**不来自请求参数**，防止伪造身份。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 由 MCP 连接绑定的调用者，建会话时写入 | 无 |
| `role` | `AgentRole` | `lead` 或 `worker`，决定可用工具集 | 无 |
| `session_id` | `SessionId` | 当前 ACP 会话，审计与排障用 | 无 |
| `trace_id` | `TraceId` | 本次调用的追踪号，缺省时由工具面生成 | `None` |
| `client_request_id` | `str \| None` | 调用方给的幂等键 | `None` |
| `received_at` | `Timestamp` | 收到请求的时间，用于耗时统计 | 无 |

### 5.2 AgentRole

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `LEAD` | `str` | 主 Agent，可派活、取消、答复待决策 | `"lead"` |
| `WORKER` | `str` | 执行 Agent，只能交结果、收发同侪消息、读事件 | `"worker"` |

### 5.3 ToolResultEnvelope

所有工具的返回都包在这一层里，MCP 侧放在 `structuredContent`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 业务是否成功 | 无 |
| `data` | `object \| None` | 成功时的结果对象，类型由工具决定 | `None` |
| `error` | `ErrorEnvelope \| None` | 失败时的错误码与说明 | `None` |
| `unread_peer` | `int` | 调用者收件箱未读数 | `0` |
| `unread_event` | `int` | 调用者未取走的外部事件数 | `0` |
| `hint` | `str \| None` | 给 Agent 的提示，如「暂无新消息，建议先做本地工作」 | `None` |

### 5.4 PendingPoll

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

### 5.5 IdempotencyKey

去重表的一行，保留 24 小时。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `actor` | `AgentId` | 调用者 | 无 |
| `tool` | `str` | 工具名 | 无 |
| `client_request_id` | `str` | 调用方给的键 | 无 |
| `result_hash` | `Sha256` | 首次结果的摘要，用于确认返回同一结果 | 无 |
| `result` | `ToolResultEnvelope` | 首次结果，重复调用直接返回 | 无 |
| `expires_at` | `Timestamp` | 过期时间，默认 24 小时后 | 无 |

### 5.6 TaskWaitEntry

`task.wait` 等待表的一行，登记在内存，返回或断开即删；与 `PendingPoll` 分开，因为它的唤醒者是调度器而不是账本写入者。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 在等哪个任务，等待表的主键 | 无 |
| `deadline` | `Timestamp` | 到点返回当前快照的截止时间 | 无 |
| `future` | `object` | 内部等待句柄，`wake_task` 用 `TaskView` 填充 | 无 |
| `registered_at` | `Timestamp` | 登记时间，排障与去重用 | 无 |

## 6. 协议层约定

### 6.1 MCP 方法

| 方法 | 用途 | 本组件的处理 |
| --- | --- | --- |
| `initialize` | 握手与能力协商 | 返回工具清单版本与服务名，不做业务 |
| `tools/list` | 列工具 | 按 `ToolContext.role` 过滤，worker 看不到 `task.assign` 等 |
| `tools/call` | 调用工具 | 身份 → 权限 → 校验 → 幂等 → 执行 → 写审计 |
| `notifications/cancelled` | 取消长轮询 | 按 `poll_id` 或 `task_id` 唤醒并返回 `timeout` |

### 6.2 传输

- 默认 stdio：每个 Agent 子进程一条连接，身份在建会话时绑定，连接断开即视为 Agent 离线。
- 可选 Streamable HTTP：只绑 `127.0.0.1`，令牌从请求头取，映射到已注册的 Agent。
- 同一 Agent 允许多条连接，但长轮询并发上限 2；超出返回 `unavailable` 并提示先取消旧请求。`task.wait` 与它们分开计数：同一任务同时只允许一个等待项，第二个 `task.wait` 返回 `conflict`（lead 在同一 turn 里等一次就够）。

### 6.3 错误分层

| 层 | 表现 | 例子 |
| --- | --- | --- |
| JSON-RPC 协议错 | `error.code` 为负数 | `-32601` 方法不存在、`-32602` JSON 结构不合法 |
| 业务错 | `result.structuredContent.ok = false` + `error.code` | `conflict` 任务已终态、`denied` 越权 |
| 参数语义错 | 业务错里的 `invalid_argument` | 字段超长、`deadline` 已过 |

规则：**结构不合法**才用 JSON-RPC 错；参数结构正确但业务不成立，一律走业务错，保证 Agent 能读到错误码。

## 7. 身份与权限

### 7.1 身份来源

- 连接建立时由传输层绑定 `agent_id` 与 `role`，写入 `ToolContext`。
- 请求参数里出现的 `actor`、`agent_id` 字段一律忽略并记审计（可能是伪造尝试）。
- `trace_id` 可由调用方提供，缺省由工具面生成；写审计时两者都用同一个值。

### 7.2 权限矩阵

| 工具 | lead | worker | 说明 |
| --- | --- | --- | --- |
| `agent.list` | ✅ | ✅ | worker 需要它找同侪 |
| `task.assign` | ✅ | ❌ | 派活是 lead 的职责 |
| `task.status` | ✅ | ✅ | worker 只能查自己的任务 |
| `task.list` | ✅ | ✅ | worker 只能看到自己的任务 |
| `task.complete` | ❌ | ✅ | lead 不交结果 |
| `task.cancel` | ✅ | ❌ | 撤回属于 lead |
| `task.progress` | ✅ | ✅ | worker 只能查自己任务的进度 |
| `task.wait` | ✅ | ❌ | 同一 turn 内等结果只属 lead；worker 调用返回 `denied` |
| `peer.send` | ✅ | ✅ | — |
| `peer.inbox` | ✅ | ✅ | — |
| `peer.reply` | ✅ | ✅ | — |
| `ask.pending` | ✅ | ❌ | 只看 lead |
| `ask.answer` | ✅ | ❌ | 只看 lead |
| `event.inbox` | ✅ | ✅ | — |
| `event.list` | ✅ | ✅ | — |

越权一律返回 `denied`，并在审计里标 `result=denied` 与目标工具名。

## 8. 工具规格

每个工具给「参数表（名称/类型/功能/默认值）+ 返回 + 错误 + 幂等」。参数表沿用 top design 的字段表格式。

### 8.1 agent.list

列在册 Agent 与可拉起模板，供 lead 选人、worker 寻址。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `capability` | `Capability \| None` | 只返回具备该能力的 Agent | `None` |

- 返回：`AgentPage`（`agents` + `templates`）。
- 错误：`invalid_argument`（能力标签非字符串）。
- 幂等：天然幂等，不入去重表。
- 备注：结果不做缓存，注册表变化要立即可见。

### 8.2 task.assign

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

### 8.3 task.status

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要查的任务 | 无 |
| `since_seq` | `Seq` | 进度增量游标，只返回更大的序号 | `0` |
| `limit` | `int` | 进度条数上限，1..200 | `50` |

- 返回：`TaskView`（任务 + 最近状态变化 + 增量进度 + `next_seq`）。
- 错误：`not_found`（任务不存在或不属于该 worker）。
- 幂等：天然幂等。
- 备注：状态与进度一次取回；进度只读不改状态，数据来自 ACP 客户端归一化 `session/update` 后写入的进度行。

### 8.4 task.list

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `state` | `TaskState \| None` | 只看某状态 | `None` |
| `worker` | `AgentId \| None` | 只看某 worker；worker 调用时被强制为自己的 id | `None` |
| `limit` | `int` | 返回上限，1..200 | `50` |

- 返回：`TaskListPage`。
- 错误：`invalid_argument`（`limit` 超界、状态值非法）。
- 备注：worker 传别人的 `worker` 不报错，直接忽略并改成自己，审计里记一次 `args_changed`。

### 8.5 task.complete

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

### 8.6 task.cancel

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要取消的任务 | 无 |
| `reason` | `str` | 取消原因，≤ 512 B，进审计 | 无 |

- 返回：`Ack`。
- 错误：`not_found`、`conflict`（已终态）。
- 备注：取消会同时释放 worker 占用；正在执行的轮次由 ACP 客户端 `session/cancel` 中断，工具面不直接触达 worker。

### 8.7 peer.send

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

### 8.8 peer.inbox

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId \| None` | 只取某任务的消息 | `None` |
| `since_seq` | `Seq \| None` | 游标，只返回更大的序号 | `None` |
| `timeout_s` | `int` | 长轮询秒数，1..60 | `30` |

- 返回：`InboxPage`（消息 + `next_seq` + `remaining`）。
- 错误：`timeout` 由返回值表达（`events` 为空），不走错误码；`invalid_argument`（`timeout_s` 越界被夹到边界并写审计）。
- 备注：挂起期间收到 `notifications/cancelled` 立即返回空页；连续空轮询超过 5 次时 `hint` 提示先做本地工作。

### 8.9 peer.reply

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `message_id` | `MessageId` | 要回复的消息 | 无 |
| `body` | `str` | 回复正文，≤ 4 KiB | 无 |

- 返回：`Ack`。
- 错误：`not_found`、`conflict`（该消息不是 `request` 或已被回复）。
- 幂等：同一 `(message_id, body)` 重复调用返回成功，不重复投递。

### 8.10 ask.pending

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId \| None` | 只看某任务的待决策 | `None` |

- 返回：`PendingPage`（含 `remaining_s`）。
- 错误：`invalid_argument`。

### 8.11 ask.answer

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 回答哪个问题 | 无 |
| `decision` | `PermissionDecision` | 放行一次 / 本会话放行 / 拒绝 | 无 |
| `text` | `str` | 权限时是理由、elicitation 时是答案，≤ 4 KiB | 无 |

- 返回：`Ack`。
- 错误：`not_found`、`conflict`（已答或已超时）、`invalid_argument`。
- 幂等：同一 `question_id` 重复调用返回首次结果。
- 备注：工具面只把答复交给 ACP 客户端的等待方，不自行翻译成 ACP 选项（那是 ACP 客户端的职责）。

### 8.12 event.inbox

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `types` | `tuple[EventType, ...]` | 只取这些类型，空表示全部 | `()` |
| `task_id` | `TaskId \| None` | 只取某任务相关事件 | `None` |
| `since_seq` | `Seq \| None` | 游标 | `None` |
| `timeout_s` | `int` | 长轮询秒数，0 表示只取当前 | `30` |

- 返回：`EventPage`。
- 错误：`invalid_argument`（类型值非法）。
- 备注：与 `peer.inbox` 共用挂起表但 `kind` 不同，唤醒时按类型过滤。

### 8.13 event.list

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `types` | `tuple[EventType, ...]` | 过滤类型 | `()` |
| `task_id` | `TaskId \| None` | 过滤任务 | `None` |
| `since_seq` | `Seq \| None` | 游标 | `None` |
| `limit` | `int` | 返回上限，1..200 | `50` |

- 返回：`EventPage`。
- 备注：`event.list` 不等待，`event.inbox` 才长轮询。

### 8.14 task.progress

lead 查看某个 worker 执行到哪一步。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要看的任务 | 无 |
| `since_seq` | `Seq` | 增量游标，只返回更大的序号 | `0` |
| `limit` | `int` | 返回条数上限，1..200 | `50` |

- 返回：`TaskProgressPage`（进度事件 + `next_seq` + 当前 `task_state`）。
- 错误：`not_found`（任务不存在或不属于该 worker）。
- 幂等：天然幂等。
- 备注：进度只读，不改变状态；数据来自 ACP 客户端把 `session/update` 归一化后写入账本的进度行。

### 8.15 task.wait

lead 在同一个 turn 内等任务到终态；已终态立即返回，未终态最多等 60 秒。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要等的任务 | 无 |
| `timeout_s` | `int` | 等待秒数，1..60；到点返回当前快照 | `30` |

- 返回：`TaskWaitResult`（`task: TaskView`、`result: TaskResult | None`、`timed_out: bool`）。
- 错误：`not_found`（任务不存在）、`invalid_argument`（`task_id` 非正整数）、`conflict`（同一任务已有等待项）、`denied`（worker 调用）、`unavailable`（账本不可用、hub 正在关闭）、`internal`。**到点不是错误**：`timed_out = true` 放在返回值里，不映射成 `timeout` 错误码。
- 幂等：只读，不写账本、不改任务状态、不入去重表；同一任务已有等待项时返回 `conflict`，上一次等待结束（返回、取消或超时）后可重新登记。
- 备注：`timeout_s` 夹到 1..60；只等终态（`done` / `failed` / `cancelled`），任务进入 `blocked` 不唤醒等待者，由 `task.progress` 或下一次 `task.wait` 观察。等待登记在内存，hub 重启即失效，调用方会收到传输层错误，需要重连重发。`task.wait` 与 `task.status` 的区别是「等」：前者最多挂 60 秒，只读，不写状态与业务数据；后者立即返回。

### 8.16 lead 的观察与打断路径

| 想知道 / 想做什么 | 调什么 | 结果 |
| --- | --- | --- |
| 现在谁在线、谁忙、在做什么任务 | `agent.list` | 每个 Agent 的忙闲、当前 task_id、进程号 |
| 某个任务在哪个阶段 | `task.status` | 状态机当前值 + 最近状态变化 |
| 某个任务具体做到哪一步 | `task.progress` | 文本、工具调用、状态变化三类进度 |
| 在同一个 turn 内等结果 | `task.wait` | 终态返回快照与结果；到点返回快照并置 `timed_out` |
| 盘点在飞与积压 | `task.list` | 按状态或 worker 过滤的任务清单 |
| 紧急制止一个任务 | `task.cancel` | 取消轮次并把任务置 `cancelled`，worker 释放 |
| 追加要求但不打断 | `peer.send`（`request` / `inform`） | 进 worker 收件箱，它下次调工具时取到 |
| 换人重派 | `task.cancel` 后 `task.assign`，`refs` 指回旧任务 | 新任务、旧历史保留 |

两条边界：

- **打断是终态的**：`task.cancel` 之后任务不能续跑，lead 只能重派新任务并用 `refs` 指回。没有「暂停再恢复」。
- **不能插话进运行中的轮次**：`peer.send` 只是投递，hub 不会把消息塞进 worker 正在进行的轮次；要立刻停下只有 `task.cancel`。

## 9. 调用处理流程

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
    K -- 是 --> L["已终态立即返回；否则登记等待（PendingPoll / TaskWaitEntry），等唤醒或超时"]
    K -- 否 --> M["立即返回"]
    L --> N["组装 ToolResultEnvelope + 未读计数"]
    M --> N
    N --> O["写审计（layer=mcp, 耗时, result）"]
    O --> P["返回 structuredContent"]
```

## 10. 未读计数与长轮询

- 每个返回都读一次收件箱索引与事件游标，填入 `unread_peer` / `unread_event`；读的是计数，不搬消息体。
- 长轮询登记 `PendingPoll` 后挂起，直到：匹配的新消息/事件到达、收到 `notifications/cancelled`、或 `deadline` 到点。
- 唤醒只投递一次；返回后挂起项删除，调用方用 `next_seq` 续接。
- 同一 Agent 挂起数上限 2，超限返回 `unavailable`；hub 重启时挂起表清空，调用方会收到传输层错误，需重连重发。
- **`task.wait` 用独立的等待表**：登记 `TaskWaitEntry`，只由调度器的 `wake_task(TaskId, TaskView)` 或 `deadline` 唤醒；唤醒后重新读账本 `result` 组装 `TaskWaitResult`，到点则重读 `task` 返回当前快照并置 `timed_out`。它只读账本与等待表，**不写业务状态、不写账本**；审计只有第 11 节的 `tools/call` 一条；同一任务只允许一个等待项。任务进入 `blocked` 不唤醒，避免把「等人」误当成「终态」。

## 11. 审计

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
| `result` | `ok` / `error:<code>` / `denied` / `timeout`；`task.wait` 到点记 `timeout` |
| `duration_ms` | 从 `received_at` 到返回；`task.wait` 含等待时长 |

审计写失败不阻塞调用，但会把看板标红并落 stderr 兜底文件（与 top design 的审计约束一致）。

`task.wait` 是只读调用：它只写这一条 `tools/call` 记录，不改账本、不写业务状态；到点用 `result=timeout` 表示，不额外写一条审计。

## 12. 测试要点

| 层次 | 用例 |
| --- | --- |
| 单元 | 参数校验边界（8 KiB、200 条、timeout 上下界）；错误码映射；去重表命中 |
| 契约 | 每个工具的返回结构符合 `ToolResultEnvelope`；`unread_*` 恒存在；worker 越权一律 `denied` |
| 集成 | `task.assign` → 调度器派发 → `task.complete` 全链路；`peer.send` → `peer.inbox` 唤醒；`event.ingest` → `event.inbox` 唤醒 |
| 等待 | `task.wait` 对已终态任务立即返回（`done` 带结果）；未终态登记等待，`wake_task` 后返回终态快照与结果；`timeout_s` 到点返回当前快照并置 `timed_out=true`；超时不改任务状态 |
| 等待边界 | 任务不存在返回 `not_found`；worker 调用返回 `denied`；同一任务第二个等待者返回 `conflict`；`timeout_s` 夹到 1..60；hub 重启后等待项消失 |
| 异常 | 依赖不可用时返回 `unavailable` 而不是抛异常；hub 重启后长轮询返回传输层错误 |
| 审计 | 每次调用恰好一条记录；`trace_id` 与内部调用一致；正文不出现在 `args` 里 |

## 13. 未决问题

- `task.list` 对 worker 的强制过滤：忽略参数并在审计记 `args_changed`，还是直接 `denied`？当前取前者。
- 幂等去重表的落点：内存（重启丢失）还是账本表（多一次写）？当前默认内存 + 24 小时过期。
- 长轮询唤醒的公平性：多个挂起项同时匹配时按先来先得，是否需要按任务优先级？
- `tools/list` 是否按角色返回不同清单：当前按角色过滤，隐藏而非拒绝；隐藏后越权调用仍返回 `denied`。
- 审计 `args` 里 `refs` 是否要打成哈希：当前保留明文以支持定位，若涉及敏感路径需再议。
- `wake_task` 不是 MCP 工具，而是工具面注册给调度器的进程内回调（top_design 7 只把它记为「调度器 → MCP 工具面 回调」）；如果将来要把它也做成工具，需要先决定身份与权限，当前不做。
- `task.wait` 与 `task.status` 的边界：当前 `task.wait` 只等终态，`blocked` 不唤醒；如果 lead 需要在等人期间就被叫醒，要另加「等任意状态变化」的语义，当前倾向让 lead 拉 `task.progress`。这一条与 top_design 5.34 的 `TaskWaitResult` 口径一致，暂不改。

# design spec：MCP 工具面

> 组件级设计：把 [top_design.md](../top_design.md) 6.1 节的工具面接口与 [mcp.md](../mcp.md) 的 11 个工具契约，细化到「参数怎么校验、返回什么、谁有权调、错了算哪种错」。
> 上游依据：部件职责见 [structure.md](../structure.md)，类型与接口见 [top_design.md](../top_design.md)，工具逐项契约见 [mcp.md](../mcp.md)，持久化见 [datatype.md](../datatype.md)，非本期边界见 [proposal.md](../proposal.md)。
> 本文只写行为与边界，不写代码实现。

## 1. 职责与边界

MCP 工具面（下称「工具面」）是 lead session 与 worker session 调用 hub 的唯一 MCP 入口，负责：

- 接收 MCP 请求，在装配层已绑定身份的连接上构造 `ToolContext`；
- 执行公共流水线：收包、确认身份已绑定、角色权限、参数校验、幂等、分派、审计；
- 把本期 11 个工具翻译成对任务账本、注册表、调度核心、worker 适配器与 hub 配置的调用，并把结果包装成统一返回；
- 为 `task.wait` 维护同一 turn 内等待终态的等待表，并接收调度核心的 `wake_task` 回调；
- 在 `agent.list` 中合并注册表的在册 worker session 快照与 hub 配置的 worker profile；profile 由 hub 配置定义，不落 SQLite。

不负责：

- **不建立传输、不校验 `hub/hello`**：MCP 的 Unix socket、stdio shim 与 `hub/hello` 身份绑定由装配层提供（见 [structure.md](../structure.md) 的 MCP 传输与身份一节、[top_design.md](../top_design.md) 6.7）；工具面只消费已绑定身份的连接。
- **不选人、不调度**：`task.assign` 只校验用户任务存在且为 `open`、写账本建任务，再交调度核心 `submit`；worker 目标校验、复用或创建 worker session、占用与退避重试都在调度核心。
- **不裁决权限**：权限请求（DSH `approval/request`、Claude `can_use_tool`）与原生提问（DSH `user-question/ask`、Claude `AskUserQuestion`）的四档规则判定、待决策保存、`allow_always` 记录与应答回填都在 worker 适配器共享的待决策层；工具面只承载 `ask.pending` / `ask.answer` 的读写。不回填通用 elicitation。
- **不推进任务状态机**：任务状态迁移与结果写入只在任务账本和调度核心；`task.cancel` 也只调调度核心 `cancel`。
- **不投递 lead 通知**：worker 进入终态或出现待决策时，调度核心写 `lead_triggers` 并交 lead 注入适配器推给对应 DSH / Claude Code 插件；插件 accepted / 写入即记 `delivered_at`，无处理确认、无忙冲突。工具返回不带通知计数，也不消费触发。
- **不落新表**：工具面不直接读写 SQLite；持久化只经任务账本与注册表，本期只用 [datatype.md](../datatype.md) 的 5 张表。
- **不管理 worker profile**：worker profile 由 hub 配置定义（运行时类型、能力、工具、权限、模型 / preset / SDK 选项与凭据环境变量引用），工具面只经装配层注入的配置读取并转交，不提供新增 / 修改接口。
- **不做业务重试**：失败原样返回错误码，由调用方决定重试或改派。

### 1.1 本期范围

本期共 11 个工具，不多不少，调用方与 [mcp.md](../mcp.md) 一致：

| 工具 | 调用方 | 用途 |
| --- | --- | --- |
| `agent.list` | lead / worker | 合并返回在册 worker session（含 `hibernated`、`workspace`、`runtime`）与 hub 配置的 worker profile |
| `user_task.open` | lead | 保存用户任务完整原文，返回 `user_task_id`；不触发 lead |
| `task.assign` | lead | 在指定用户任务下建子任务并入队 |
| `task.status` | lead / worker | 查任务快照与最近状态变化；worker 只能查自己持有的任务 |
| `task.list` | lead | 按状态、worker、用户任务分页盘点任务 |
| `task.complete` | worker | 交付任务结果并释放占用，置 `done` |
| `task.cancel` | lead | 取消任务并释放占用 |
| `task.wait` | lead | 同一 turn 内等待任务终态，或重读终态结果 |
| `user_task.finish` | lead | 以 `done` / `cancelled` 结束用户任务 |
| `ask.pending` | lead | 查看等待回答的权限请求与原生提问 |
| `ask.answer` | lead | 回答待决策并写回发起请求的 worker |

成功返回 `ok = true`；失败返回 `ok = false` 与 `error`（`ErrorEnvelope`）。`task.complete`、`task.cancel`、`user_task.finish`、`ask.answer` 只返回受理回执，不另带业务 `data`；`user_task.open` 返回 `user_task_id` 与 `state`，`task.assign` 返回 `TaskReceipt`，其余工具按 [mcp.md](../mcp.md) 的字段返回。所有工具都可能返回 `internal`，遇到时带 `trace_id` 报给 lead 并查审计，下面各接口的错误表不再重复列出。

### 1.2 非本期与提案

本期不实现 [proposal.md](../proposal.md) 列出的能力：外部事件输入、任务进度、专用查看器与导出、运维管理（备份 / 恢复 / schema 迁移 / 保留期清理 / 审计轮转与查询）、容灾与自动恢复、可选传输与部署形态，以及 worker 间通信。worker runtime 由 hub 的 worker 适配器通过 DSH / Claude SDK 启动、恢复与结束，这属于本期范围；工具面不启动 runtime、不创建或托管 lead session。**不提供通用 elicitation 的回填**，只支持两种运行时的原生提问。工具面不提供用户入口，用户只与外部 lead session 对话。

MCP 传输只开本机 Unix socket `state/run/mcp.sock`（目录 `0700`、socket 文件 `0600`），不开 TCP；lead 与 worker 都经 `alpaca_agent_hub mcp --stdio` shim 接入。可选 HTTP 传输不属于本期。

## 2. 依赖与调用方向

| 依赖 | 用途 | 调用方向与接口 |
| --- | --- | --- |
| 装配层传输 | 提供已绑定 `hub/hello` 的连接、socket 与 stdio shim；工具面只拿已绑定连接 | 装配层 → 工具面（连接与帧）；工具面不回调 hello |
| 注册表 | `agent.list` 取在册 worker session：`page(AgentQuery) -> AgentPage` | 工具面 → 注册表；同步只读 |
| 任务账本 | 用户任务与子任务：`open_user_task` / `finish_user_task` / `user_task` / `create_task` / `task` / `events` / `result` / `attach_result` / `page` | 工具面 → 任务账本；同步 |
| 调度核心 | `task.assign` 调 `submit`，`task.complete` 调 `release_agent`，`task.cancel` 调 `cancel`；调度核心向工具面回调 `wake_task` | 工具面 → 调度核心（异步 / 通知）；调度核心 → 工具面 `wake_task` |
| worker 适配器 | `ask.pending` 调 `pending(TaskId?) -> PendingPage`，`ask.answer` 调 `resolve(question_id, answer, meta) -> Ack`；`task.complete` / `task.cancel` 不直接调适配器，由调度核心完成 runtime 回收与结束 | 工具面 → worker 适配器（只读写待决策）；同步 / 异步 |
| hub 配置 | `agent.list` 调 `profiles() -> tuple[WorkerProfile, ...]`；`task.assign` 读取允许的 workspace 根目录校验 `workspace` | 工具面 → hub 配置；同步只读 |
| 审计日志 | 每个 `tools/list`、`tools/call` 调 `emit(AuditRecord)` | 工具面 → 审计日志；入队即返回 |

工具面自身不持有持久化业务状态，只在内存持有两类运行时结构：幂等缓存与 `task.wait` 等待表。任务、用户任务、结果与 worker session 状态分别以任务账本、注册表和 SQLite 为准；worker profile 与允许根目录来自装配层注入的 hub 配置，不在请求时读写 SQLite，不做缓存副本。

## 3. 设计结构

数据从 MCP 连接进来：lead 或 worker 经装配层提供的连接发来 MCP 请求。**图中的箭头表示数据流，标注的是流过去的数据**；返回数据沿原边反向描述时另画箭头。分区按 MCP 接口划分：协议方法一个区、11 个工具各一个执行区；**公共流水线与共享资源不按接口分区**，画在工具执行区之外。`agent.list` 的 `agents` 来自注册表 `page`、`profiles` 来自 hub 配置 `profiles()`，合并后返回；`task.assign` 从 hub 配置读取允许根目录校验 `workspace`；`ask.pending` / `ask.answer` 读写 worker 适配器共享的待决策层。

```mermaid
flowchart TB
    AGENT["lead session / worker session<br/>MCP 客户端"]
    TRANS["装配层传输<br/>mcp.sock + mcp --stdio shim<br/>hub/hello 绑定身份"]

    subgraph PROTO["协议方法区"]
        RECV["receive_call<br/>收包与路由"]
        INIT["initialize_handler<br/>握手与能力声明"]
        LIST["list_tools<br/>返回 11 个工具与 schema"]
        CALL["handle_tools_call<br/>一次调用入口"]
        CANCEL["handle_cancel<br/>取消挂起请求"]
    end

    subgraph PIPE["公共流水线"]
        CTX["context_from_connection<br/>构造 ToolContext"]
        ROLE["check_role<br/>角色权限"]
        VALID["validate_args<br/>参数校验"]
        IDEM["idempotency_lookup<br/>C5 幂等"]
        DISPATCH["dispatch_tool<br/>按名称分派"]
        RESULT["wrap_result<br/>封装 ok/data/error"]
        AUDIT["emit_audit<br/>写审计"]
    end

    subgraph Z1["agent.list 执行区"]
        T1["agent_list<br/>查在册 session 与 profile"]
    end
    subgraph Z2["user_task.open 执行区"]
        T2["user_task_open<br/>保存用户任务原文"]
    end
    subgraph Z3["task.assign 执行区"]
        T3["task_assign<br/>建子任务并入队"]
    end
    subgraph Z4["task.status 执行区"]
        T4["task_status<br/>查任务快照"]
    end
    subgraph Z5["task.list 执行区"]
        T5["task_list<br/>分页盘点任务"]
    end
    subgraph Z6["task.complete 执行区"]
        T6["task_complete<br/>交结果并释放占用"]
    end
    subgraph Z7["task.cancel 执行区"]
        T7["task_cancel<br/>取消任务"]
    end
    subgraph Z8["task.wait 执行区"]
        T8["task_wait<br/>等待终态或重读结果"]
    end
    subgraph Z9["user_task.finish 执行区"]
        T9["user_task_finish<br/>结束用户任务"]
    end
    subgraph Z10["ask.pending 执行区"]
        T10["ask_pending<br/>列待决策"]
    end
    subgraph Z11["ask.answer 执行区"]
        T11["ask_answer<br/>回答待决策"]
    end

    subgraph RES["共享资源与接口"]
        SPECS["工具清单<br/>名称、角色、schema"]
        REG["注册表<br/>page(AgentQuery)"]
        LEDGER["任务账本"]
        SCHED["调度核心"]
        WAD["worker 适配器<br/>pending / resolve"]
        CFG["hub 配置<br/>worker profiles / 允许根目录"]
        IDTBL["幂等缓存（内存）"]
        WAIT["task.wait 等待表"]
        WAKE["wake_task<br/>调度核心回调"]
    end

    AGENT -->|"tools/* 请求帧"| TRANS
    TRANS -->|"响应帧"| AGENT
    TRANS -->|"已绑定连接与帧"| RECV
    RECV -->|"initialize"| INIT
    INIT -->|"InitializeResult"| TRANS
    RECV -->|"tools/list"| LIST
    LIST -->|"工具清单与 schema"| TRANS
    RECV -->|"tools/call"| CALL
    RECV -->|"notifications/cancelled"| CANCEL
    SPECS -->|"工具清单版本"| INIT
    LIST -->|"读工具定义"| SPECS
    SPECS -->|"工具定义"| LIST
    SPECS -->|"处理器引用"| DISPATCH
    CALL -->|"连接与原始请求"| CTX
    CTX -->|"ToolContext"| ROLE
    ROLE -->|"放行"| VALID
    VALID -->|"规范化参数"| IDEM
    IDEM -->|"未命中"| DISPATCH
    IDEM -->|"查 (actor, client_request_id)"| IDTBL
    IDTBL -->|"首个结果或未命中"| IDEM
    DISPATCH -->|"handler 调用"| T1
    DISPATCH -->|"handler 调用"| T2
    DISPATCH -->|"handler 调用"| T3
    DISPATCH -->|"handler 调用"| T4
    DISPATCH -->|"handler 调用"| T5
    DISPATCH -->|"handler 调用"| T6
    DISPATCH -->|"handler 调用"| T7
    DISPATCH -->|"handler 调用"| T8
    DISPATCH -->|"handler 调用"| T9
    DISPATCH -->|"handler 调用"| T10
    DISPATCH -->|"handler 调用"| T11
    T1 -->|"AgentQuery"| REG
    REG -->|"AgentPage 的 agents"| T1
    T1 -->|"profiles()"| CFG
    CFG -->|"tuple[WorkerProfile, ...]"| T1
    T2 -->|"open_user_task(request, meta)"| LEDGER
    LEDGER -->|"UserTask"| T2
    T3 -->|"user_task / create_task"| LEDGER
    LEDGER -->|"UserTask / Task"| T3
    T3 -->|"读取允许根目录校验 workspace"| CFG
    CFG -->|"允许 / 不在允许根目录"| T3
    T3 -->|"submit(task, meta)"| SCHED
    SCHED -->|"TaskReceipt"| T3
    T4 -->|"task / events"| LEDGER
    LEDGER -->|"Task / TaskEvent[]"| T4
    T5 -->|"page(TaskFilter)"| LEDGER
    LEDGER -->|"TaskListPage"| T5
    T6 -->|"task / attach_result"| LEDGER
    LEDGER -->|"Task / TaskEvent"| T6
    T6 -->|"release_agent(agent_id, meta)"| SCHED
    T7 -->|"cancel(task_id, reason, meta)"| SCHED
    SCHED -->|"Ack"| T7
    T8 -->|"task / events / result"| LEDGER
    LEDGER -->|"TaskView / TaskResult"| T8
    T8 -->|"wait_register"| WAIT
    WAIT -->|"TaskWaitEntry"| T8
    WAIT -->|"TaskView 或超时信号"| T8
    T9 -->|"user_task / finish_user_task"| LEDGER
    LEDGER -->|"UserTask / Ack"| T9
    T10 -->|"pending(task_id)"| WAD
    WAD -->|"PendingPage"| T10
    T11 -->|"resolve(question_id, answer, meta)"| WAD
    WAD -->|"Ack"| T11
    SCHED -->|"wake_task(task_id, TaskView)"| WAKE
    WAKE -->|"完成等待项"| WAIT
    CANCEL -->|"清等待项"| WAIT
    T1 -->|"结果"| RESULT
    T2 -->|"结果"| RESULT
    T3 -->|"结果"| RESULT
    T4 -->|"结果"| RESULT
    T5 -->|"结果"| RESULT
    T6 -->|"结果"| RESULT
    T7 -->|"结果"| RESULT
    T8 -->|"结果"| RESULT
    T9 -->|"结果"| RESULT
    T10 -->|"结果"| RESULT
    T11 -->|"结果"| RESULT
    RESULT -->|"响应"| CALL
    RESULT -->|"结果与耗时"| AUDIT
    RESULT -->|"首次结果"| IDTBL
    LIST -->|"role 与工具数"| AUDIT
    CALL -->|"响应"| TRANS
```

函数清单：

| 函数 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `receive_call(conn, request)` | 收包、解析 MCP 帧并按方法路由到协议入口 | 已绑定连接、原始请求 | 解析后的请求或协议错误 |
| `initialize_handler(req)` | 握手并返回服务名、版本与能力声明 | `initialize` 请求 | `InitializeResult` |
| `list_tools()` | 返回本期 11 个工具及各自 schema | 无 | 工具清单与 schema |
| `handle_tools_call(conn, request)` | 一次工具调用的总入口，走完公共流水线 | 已绑定连接、`tools/call` 帧 | `ToolResultEnvelope` |
| `handle_cancel(request_id)` | 按 JSON-RPC 请求号取消仍挂起的工具请求 | 请求号 | `Ack` |
| `context_from_connection(conn, request)` | 从连接已绑定的 `agent_id` / `role` 与请求元信息构造 `ToolContext` | 连接、请求 | `ToolContext` |
| `check_role(ctx, tool)` | 按权限矩阵判定调用方能否调用 | `ToolContext`、工具名 | 放行或 `denied` |
| `validate_args(tool, raw)` | 类型、长度、边界与枚举校验，补默认值 | 工具名、原始参数 | 规范化参数或 `invalid_argument` |
| `idempotency_lookup(ctx, tool, args)` | 对 C5 工具查首结果缓存 | `ToolContext`、工具名、参数 | 首次结果或 `None` |
| `dispatch_tool(name)` | 工具名到处理器的映射 | 工具名 | 处理器引用 |
| `wrap_result(data, error)` | 封装 `ok` / `data` / `error` | 业务数据、错误 | `ToolResultEnvelope` |
| `emit_audit(ctx, result, ms)` | 写一条 `layer = mcp` 的审计记录 | `ToolContext`、结果、耗时 | 无（入队即返回） |
| `wait_register(task_id, entry)` | 登记一个 `task.wait` 等待项 | 任务号、等待项 | 等待句柄或 `conflict` |
| `wake_task(task_id, view)` | 调度核心回调，完成匹配等待项 | 任务号、`TaskView` | 无；无等待项时忽略 |
| `wait_clear(task_id)` | 响应、取消或超时后注销等待项 | 任务号 | 无 |
| 11 个工具处理器 | 见第 7 节各工具规格 | 各工具规范化参数与 `meta` | `ToolResultEnvelope` |

调用规则（设计约束）：

- 处理器**只能**经任务账本、注册表、调度核心、worker 适配器与等待表读写状态；hub 配置只读；处理器之间不得互相调用，也不得直接读写 SQLite。
- 所有返回都必须经过 `wrap_result` 与 `emit_audit`，包括失败与越权；JSON-RPC 协议错除外（见 5.5）。
- 处理器的业务参数只从 `validate_args` 的返回值取，禁止再读原始 JSON；`meta` 只从 `ToolContext` 构造，不读参数里的身份字段。
- `task.wait` 必须走等待表，由 `wake_task` 或截止时间唤醒，不得自行轮询账本；其余工具不得阻塞等待。
- 所有请求必须先经 `receive_call`，不允许绕过传输层直接调用处理器；`dispatch_tool` 只从工具清单取处理器，不在代码中另写分支。

## 4. 运行时的数据结构

本节结构均为工具面内部对象，只在进程内存在，不跨进程、不落 SQLite。

### 4.1 ToolContext

每次 `tools/call` 由连接绑定身份后构造，贯穿一次调用；身份**不来自请求参数**，防止伪造。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 连接在 `hub/hello` 时绑定的调用者；lead 或 worker session 名 | 无 |
| `role` | `AgentRole` | `lead` 或 `worker`，决定可用工具集 | 无 |
| `trace_id` | `TraceId` | 本次调用的追踪号；调用方可携带，缺省由工具面生成 | 无 |
| `client_request_id` | `str \| None` | 调用方给的幂等键；C5 工具使用 | `None` |
| `request_id` | `str \| int` | 当前 `tools/call` 的 JSON-RPC 请求号，取消时定位等待项 | 无 |
| `received_at` | `Timestamp` | 收到请求的时间，用于耗时统计 | 无 |

### 4.2 AgentRole

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `LEAD` | `str` | 主 Agent / 用户接口，派活、取消、结束用户任务、回答待决策 | `"lead"` |
| `WORKER` | `str` | 执行 session，交结果、查自己持有的任务、查在册与 profile | `"worker"` |

### 4.3 ToolCallRequest

一次 `tools/call` 解析后的内部请求结构。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `tool` | `str` | 工具名，如 `task.status` | 无 |
| `args` | `dict[str, object]` | 原始业务参数，尚未校验 | 无 |
| `trace_id` | `TraceId \| None` | 请求元信息里的追踪号；缺省时生成 | `None` |
| `client_request_id` | `str \| None` | 请求元信息里的幂等键 | `None` |
| `request_id` | `str \| int` | JSON-RPC 请求号 | 无 |

### 4.4 ToolResultEnvelope

所有工具的返回都包在这一层；不带通知计数，也不带额外提示字段。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 调用是否成功 | 无 |
| `data` | `object \| None` | 成功时的业务结果；受理类工具为 `None` | `None` |
| `error` | `ErrorEnvelope \| None` | 失败原因 | `None` |

### 4.5 IdempotencyEntry

C5 幂等缓存的一行，仅驻内存；只对 `user_task.open`、`task.assign`、`task.complete`、`user_task.finish`、`ask.answer` 生效。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `actor` | `str` | 调用方身份，来自 `ToolContext.agent_id` | 无 |
| `client_request_id` | `str` | 调用方给的幂等键 | 无 |
| `tool` | `str` | 首次调用的工具名 | 无 |
| `args_fingerprint` | `Sha256` | 规范化参数摘要；用于发现同键不同参 | 无 |
| `result` | `ToolResultEnvelope` | 首次调用返回的完整结果 | 无 |
| `created_at` | `Timestamp` | 首次调用时间 | 无 |
| `expires_at` | `Timestamp` | 可命中的截止时间；默认 24 小时后（low design） | 无 |

### 4.6 TaskWaitEntry

`task.wait` 等待表的一行；同一 `task_id` 同时只允许一个等待项。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 在等哪个任务，等待表主键 | 无 |
| `request_id` | `str \| int` | 发起等待的 JSON-RPC 请求号，取消时定位 | 无 |
| `deadline` | `Timestamp` | 到点返回当前快照的截止时间 | 无 |
| `future` | `object` | 内部等待句柄，由 `wake_task` 或到点填充 | 无 |
| `trace_id` | `TraceId` | 本次等待的追踪号 | 无 |
| `registered_at` | `Timestamp` | 登记时间 | 无 |

### 4.7 ToolSpec

工具清单的一行，供 `initialize`、`tools/list` 与 `dispatch_tool` 读取。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `name` | `str` | 工具名，如 `agent.list` | 无 |
| `roles` | `tuple[AgentRole, ...]` | 允许调用的角色 | 无 |
| `params_schema` | `dict[str, object]` | 该工具对外公布的参数 schema | `{}` |
| `handler` | `object` | 处理器引用，只在进程内使用 | 无 |

## 5. 存储、状态与协议契约

### 5.1 持久化与内存边界

- 工具面**不新增 SQLite 表**，也不直接写 SQLite；用户任务、任务、状态事件、结果、lead 触发与 worker session 状态分别由任务账本、注册表写到 [datatype.md](../datatype.md) 规定的 5 张表。
- 工具面的运行时内存只有两类：`IdempotencyEntry` 表与 `TaskWaitEntry` 表。hub 关闭或重启时两者清空，不跨重启恢复在途等待与幂等结果。
- 工具面只在内存保留幂等缓存与等待表，不缓存任务快照、用户任务或 worker profile；`agent.list` 不缓存注册表结果与 profile 列表；worker profile 与允许根目录来自启动时注入的 hub 配置。

### 5.2 传输与连接契约

- hub 在 `state/run/mcp.sock` 监听本机 Unix 域套接字（目录 `0700`、socket 文件 `0600`），不开 TCP。lead 与 worker 都经 `alpaca_agent_hub mcp --stdio` shim 接入；worker session 的 shim 由 worker 适配器在启动 / 恢复 worker runtime 时按 profile 注入，指向同一 hub。
- 连接先发 `hub/hello`（`agent_id` + `role`）绑定身份：lead 必须匹配配置里的 lead；worker 必须在注册表里。绑定校验、连接建立与失败重试由装配层完成（见 [top_design.md](../top_design.md) 6.8）；工具面收到的连接已经绑定身份。
- 工具面的 `receive_call` 只消费已绑定连接；每次 `tools/call` 由该连接绑定的 `agent_id` 与 `role` 构造 `ToolContext`。请求参数里出现的身份字段一律忽略，不参与判定。
- 本机同 uid 与 socket 文件权限是本期信任边界；MCP 方法只用 `initialize`、`tools/list`、`tools/call`、`notifications/cancelled`。

### 5.3 MCP 方法契约

| 方法 | 行为 |
| --- | --- |
| `initialize` | 握手，协商协议版本与能力，返回服务名与版本；不做业务，不改状态，不单独写工具调用审计 |
| `tools/list` | 返回本期 11 个工具及各自 schema；写一条 `layer = mcp`、`kind = tools/list` 的审计 |
| `tools/call` | 调用一个工具；请求元信息可带 `client_request_id` 与 `trace_id`；走完公共流水线并返回 `ToolResultEnvelope` |
| `notifications/cancelled` | 取消一个仍挂起的工具请求；按 JSON-RPC 请求号找到等待项并清掉，只有 `task.wait` 可能挂起 |

`notifications/cancelled` 只结束当前挂起的 `task.wait`，不迁移任务状态、不写 `task_events`、不触发 lead；该次 `tools/call` 的审计记 `result = timeout`。其他工具都同步返回，不存在可取消的挂起项。

### 5.4 请求元信息与幂等

- 每次 `tools/call` 可带请求元信息 `client_request_id`（幂等键）与 `trace_id`；缺省 `trace_id` 由工具面生成。内部调用带 `RequestMeta` 时，`actor` 取 `ToolContext.agent_id`，`trace_id` 取 `ToolContext.trace_id`，`client_request_id` 取 `ToolContext.client_request_id`；没有 `meta` 参数的账本只读接口不强行传。
- 按设计约束 C5，`user_task.open`、`task.assign`、`task.complete`、`user_task.finish`、`ask.answer` 对同一 `(actor, client_request_id)` 的重复调用返回同一结果。工具面在参数校验通过、分派处理器之前查 `IdempotencyEntry`：键为 `(actor, client_request_id)`，同时记下 `tool` 与 `args_fingerprint`；命中且工具名与参数摘要一致时直接返回 `result`，不再进处理器、不重复改状态。
- 命中同一键但工具名或参数摘要不同，按 [top_design.md](../top_design.md) 第 8 节的通用语义返回 `conflict`；[mcp.md](../mcp.md) 只在 `task.assign` 的错误表里显式列出这一条，其余四个 C5 工具沿用同一判定（属 low design 补充，见 12.4）。
- 不带 `client_request_id` 时不去重，按普通调用执行。其余 6 个工具不是 C5 工具：可接收 `client_request_id` 并透传到 `meta` 与审计，但不短路、不写缓存，不新增去重语义。
- 幂等缓存只在内存、默认保留 24 小时；hub 重启后缓存清空，跨重启的重复请求无法被缓存拦截。跨重启是否需要在账本落唯一键留到 13.2。

### 5.5 错误分层

| 层 | 表现 | 例子 |
| --- | --- | --- |
| JSON-RPC 协议错 | `error.code` 为负数 | `-32601` 方法不存在、`-32602` JSON 结构或帧不合法 |
| 业务错 | `result.structuredContent.ok = false` 并带 `ErrorEnvelope` | `conflict` 任务已终态、`denied` 越权 |
| 参数语义错 | 业务错里的 `invalid_argument` | 字段超长、`deadline` 已过、`outcome` 非法 |

规则：**结构不合法**才用 JSON-RPC 错；JSON 结构正确但参数语义或业务不成立，一律走业务错，保证 Agent 能读到错误码。`task.wait` 到点不是错误，用 `timed_out = true` 表示；`unavailable` 只在账本、调度核心或 worker 适配器不可用及 hub 正在关闭时使用。所有业务错也走 `emit_audit`，`result` 记为 `error:<code>` 或 `denied`。

### 5.6 task.wait 等待表与 wake_task

- 等待表按 `task_id` 索引，同一任务同时只允许一个等待项；第二个 `task.wait` 在登记时返回 `conflict`。等待项登记前必须先读账本确认任务存在且未终态。
- 只有任务进入终态（`done` / `failed` / `cancelled`）才完成等待；`blocked` 不是终态，不唤醒等待者。任务进入终态后，调度核心在完成占用释放与触发处理时调用工具面的 `wake_task(task_id, view)`。
- `wake_task` 是进程内回调，不是 MCP 工具；它按 `task_id` 找到等待项并填入 `TaskView`，没有等待项时安静忽略。等待者被唤醒后按需再读账本 `result(task_id)`，`done` 才带结果。
- 等待项到截止时间仍未终态时，重新读账本当前 `task` / `events` / `result`，返回当前快照并置 `timed_out = true`。等待项在响应、取消或超时后立即注销，避免 `wake_task` 写到已经结束的等待。
- 等待表不写任务状态、不写 `task_events`、不消费 lead 触发；hub 关闭时清空等待表，进行中的等待以 `unavailable` 结束（见 7.8）。

### 5.7 配额与参数校验

工具面按 [mcp.md](../mcp.md) 与 [top_design.md](../top_design.md) 9 在调用内部接口前校验并补默认值；超限返回 `invalid_argument`，不静默截断。校验通过的规范化参数进入处理器，账本与 worker 适配器仍做各自的防御性校验。

| 工具 | 字段 | 上限 / 约束 | 超限或非法时 |
| --- | --- | --- | --- |
| `user_task.open` | `request` | 不设业务上限，不摘要、不截断 | 缺失、非字符串或为空返回 `invalid_argument`；传输 / SQLite 失败返回 `unavailable` |
| `task.assign` | `goal` / `acceptance` / `workspace` | 8 KiB / 2 KiB / 4096 B；`workspace` 必须是存在的绝对路径且位于 hub 配置的允许根目录内；`deadline` 必须晚于当前时间 | `invalid_argument` |
| `task.assign` | `worker` / `capabilities` | `worker` 非空字符串（在册 worker 名或 hub 配置的 profile 名）；`capabilities` 为能力标签元组 | `invalid_argument` |
| `task.complete` | `summary` / `refs` / `usage` | 16 KiB；32 项、每项 256 B；`usage` 值为非负整数 | `invalid_argument` |
| `task.cancel` | `reason` | 512 B | `invalid_argument` |
| `task.wait` | `timeout_s` | 1..60，越界夹到边界（非整数返回 `invalid_argument`） | 夹取 / `invalid_argument` |
| `task.list` | `limit` / `cursor` | `limit` 1..200、`cursor` 为上一页返回的字符串；越界 `limit` 由工具面返回 `invalid_argument` | `invalid_argument` |
| `ask.answer` | `decision` / `answers` / `text` / `source` | `decision` 取 `allow_once` / `allow_always` / `reject`；`answers` 为 `QuestionAnswer` 元组（`id` / `selected` / `custom`，`custom` ≤ 2 KiB）；`text` ≤ 4 KiB；`source` 只取 `lead` / `user` | `invalid_argument` |

权限请求与原生提问的答案分开校验：走 `decision` 时不能同时给 `answers`；走 `answers` 时必须逐项对应当前待决策的 `QuestionItem.id`，`selected` 必须是该问题选项标签（多选按运行时要求给出），自由文本放进 `custom` 或 `text`。问题是否存在、是否已答或已超时由 worker 适配器的待决策层判定，分别映射 `not_found` / `conflict`；答案是否满足运行时选项由该层按待决策记录校验并以 `invalid_argument` 返回。工具面不解释 SDK 的权限或提问选项映射。

## 6. 身份与权限

### 6.1 身份来源

- 连接建立时由 shim 发 `hub/hello`（`agent_id` + `role`），装配层校验后绑定连接；工具面只从连接读取绑定的 `agent_id` 与 `role`，不重新校验 hello。
- `role = lead` 的 `agent_id` 必须等于配置中的 lead；lead 不登记、不进入注册表，也不出现在 `agent.list` 的 `agents` 中。`role = worker` 的 `agent_id` 必须在注册表中，对应一个在册 worker session；worker profile 名不是身份，不能冒充 worker。
- 请求参数与请求元信息里的 `actor` / `role` / `agent_id` 不参与身份判定，按未知字段忽略并保留在审计的原始参数中。
- `trace_id` 可由调用方提供，缺省由工具面生成；一次调用内的账本、调度核心与 worker 适配器调用使用同一个 `trace_id`。审计用 `agent_id` + `trace_id` 串联，不依赖 worker 会话号。

### 6.2 权限矩阵

| 工具 | lead | worker | 说明 |
| --- | --- | --- | --- |
| `agent.list` | ✅ | ✅ | worker 也需要查看在册 worker session 与可用 profile |
| `user_task.open` | ✅ | ❌ | 用户任务由 lead 登记 |
| `task.assign` | ✅ | ❌ | 派活是 lead 的职责 |
| `task.status` | ✅ | ✅ | worker 只能查自己持有的任务，见 6.3 |
| `task.list` | ✅ | ❌ | 盘点任务只属 lead；worker 调用返回 `denied` |
| `task.complete` | ❌ | ✅ | worker 交付结果；lead 调用返回 `denied` |
| `task.cancel` | ✅ | ❌ | 撤回属于 lead |
| `task.wait` | ✅ | ❌ | 同一 turn 内等待结果只属 lead |
| `user_task.finish` | ✅ | ❌ | 结束用户任务只属 lead |
| `ask.pending` | ✅ | ❌ | 查看待决策只属 lead |
| `ask.answer` | ✅ | ❌ | 回答待决策只属 lead |

矩阵与 [structure.md](../structure.md) 的工具表、[mcp.md](../mcp.md) 的调用方列一致；`tools/list` 返回全部 11 个工具，角色限制在 `tools/call` 的 `check_role` 处执行（见 12.4）。

### 6.3 越权与归属校验

- 角色不匹配一律返回 `denied`，并在审计里标 `result = denied` 与目标工具名。
- `task.status` 对 worker 额外做归属校验：读取任务快照后，若任务不存在或 `assignee` 不是调用方 worker，按 [mcp.md](../mcp.md) 返回 `not_found`，不泄露其他 worker 的任务。
- `task.complete` 由 worker 调用时，任务必须存在、由该 worker 持有且状态允许；校验规则见 7.6。
- `ask.answer` 的 `source` 只接受 `lead` 或 `user`；`rule` 与 `timeout` 不是 MCP 调用方可填的来源，填入时返回 `invalid_argument`。
- `ask.answer` 按待决策类型校验回答：权限请求必须给 `decision`，原生提问必须给与 `QuestionItem` 对齐的 `answers`；类型不匹配或缺项返回 `invalid_argument`。`decision_source = rule` 的自动放行由 hub 在 worker 会话内记录 `allow_always` 后产生，不由 MCP 调用方传入。
- `task.assign` 的 `workspace` 由 lead 传入，工具面校验其存在且位于 hub 配置的允许根目录内；worker 会话绑定 `workspace`，目标在册 worker 的绑定必须与任务一致，换 workspace 只能新建 worker。
- lead 不登记、worker profile 不登记；工具面不提供用户入口，也不把 lead 放进 `agent.list` 的候选。

## 7. 接口规格

每个工具给出调用方、参数表、返回、错误与备注。所有处理器的 `meta` 都从 `ToolContext` 构造（`trace_id`、`actor`、`client_request_id`），不来自业务参数；调用任务账本、调度核心与 worker 适配器时按各自的 `meta` 参数传下去。参数表沿用「名称 / 类型 / 功能 / 默认值」四列。

### 7.1 agent.list

调用方：lead / worker。幂等：只读，不属于 C5，不短路。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `capability` | `Capability \| None` | 只返回具备该能力标签的 worker session；profile 目录不按此过滤 | `None` |

- 返回：`ok`；`data.agents`（`tuple[AgentDescriptor, ...]`，来自注册表 `page(AgentQuery)`，默认 `()`；含 `profile`、`runtime`、`workspace`、`state`、`hibernated`、`current_task`、`session_id`）；`data.profiles`（`tuple[WorkerProfile, ...]`，来自 hub 配置 `profiles()`，默认 `()`）；`error`。
- 错误：

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `invalid_argument` | `capability` 不是字符串 | 修正参数后重试 |

- 备注：工具面先以 `AgentQuery(capability=...)` 调注册表 `page` 取在册 worker session，再读取 hub 配置的 worker profile，最后合并为 `AgentPage` 返回。`capability` 只过滤 `agents`，不过滤 `profiles`；结果不缓存。`agents` 的 `profile` / `runtime` / `workspace` / `state` / `hibernated` / `current_task` / `session_id` 以 `AgentDescriptor` 原样返回：`state = idle` 且 `hibernated = true` 表示 runtime 进程已结束、会话可恢复，lead 点名它时由调度核心先恢复同一会话。worker profile 由 hub 配置定义，工具面不提供新增 / 修改工具。

### 7.2 user_task.open

调用方：lead。幂等：C5；同一 `(actor, client_request_id)` 重复调用返回同一结果。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `request` | `str` | 用户任务完整原文；不摘要、不截断 | 无 |

- 返回：`ok`；`data.user_task_id`（`UserTaskId`）；`data.state`（`UserTaskState`，通常为 `open`）；`error`。
- 错误：

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `invalid_argument` | `request` 缺失、不是字符串或为空 | 补齐完整用户任务后重试 |
| `denied` | worker 调用 | 由 lead 登记 |
| `unavailable` | 任务账本不可用 | 退避重试 |

- 备注：处理器调账本 `open_user_task(request, meta)` 保存完整原文，把返回的 `UserTask` 映射为 `UserTaskReceipt(user_task_id, state)`；不摘要、不截断。登记本身不触发 lead，也不生成 `lead_triggers`。用户任务原文的长度不受业务上限限制，传输或 SQLite 失败时按错误返回，禁止静默裁剪。

### 7.3 task.assign

调用方：lead。幂等：C5；同一 `(actor, client_request_id)` 重复调用返回同一 `TaskReceipt`，不重复建任务。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `user_task_id` | `UserTaskId` | 子任务所属用户任务 | 无 |
| `goal` | `str` | 任务目标，UTF-8 不超过 8 KiB | 无 |
| `acceptance` | `str` | 验收标准，UTF-8 不超过 2 KiB | 无 |
| `deadline` | `Timestamp` | 截止时间，必须晚于当前时间 | 无 |
| `workspace` | `str` | 绝对工作目录；必须存在且在 hub 配置的允许根目录内；UTF-8 不超过 4096 B | 无 |
| `worker` | `str` | lead 点名的在册 worker 名或 hub 配置的 worker profile 名 | 无 |
| `capabilities` | `tuple[Capability, ...]` | 要求的能力标签，供调度校验覆盖 | `()` |

- 返回：`ok`；`data.task_id`（`TaskId`）；`data.state`（`TaskState`，通常为 `queued`）；`data.accepted`（`bool`）；`data.error`（`ErrorEnvelope \| None`，不受理的原因）；`error`。
- 错误：

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `invalid_argument` | 缺参、字段超长、`deadline` 已过、`user_task_id` 不是正整数、`workspace` 不是绝对路径 / 不存在 / 不在允许根目录内、`worker` 为空 | 修正参数后重试 |
| `not_found` | `user_task_id` 对应的用户任务不存在 | 先 `user_task.open`，或使用正确编号 |
| `conflict` | 用户任务已 `done` / `cancelled`，或同一 `client_request_id` 的重试参数不同 | 换用户任务 / 请求键，或按首次结果处理 |
| `unavailable` | 账本或调度核心不可用 | 退避重试 |
| `denied` | worker 调用 | 交给 lead |

- 备注：处理器校验 `workspace` 存在且位于 hub 配置的允许根目录内（参数形态在 `validate_args` 校验，目录存在性与根目录匹配在处理器内、建任务前完成），随后调账本 `user_task(user_task_id)` 校验用户任务存在且为 `open`（不存在映射 `not_found`，非 `open` 映射 `conflict`），再调账本 `create_task(user_task_id, spec, meta)` 得到 `Task`（`TaskSpec.workspace` 随任务落库），最后调调度核心 `submit(task, meta)` 取得 `TaskReceipt` 并放入 `data`。`submit` 返回的 `accepted = false` 属业务结果：外层仍 `ok = true`，由 `data.error` 说明不受理原因；账本或调度核心本身不可用时外层返回 `unavailable`。派发在返回后异步进行：点名的在册 worker 必须存在、与任务同 workspace 才会被占用；点名 profile 时调度核心按同 profile、同 workspace 复用空闲或休眠 worker，没有才通过 worker 适配器拉起新 runtime；目标不在册、profile 无法创建、正忙、workspace 不匹配或恢复失败在调度阶段处理，重试耗尽或不可重试时经 lead 触发链路通知 lead。worker 会话绑定 `workspace`，可跨 `user_task` 复用，换 workspace 必须新建 worker。

### 7.4 task.status

调用方：lead / worker。幂等：只读，不属于 C5。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要查的任务 | 无 |

- 返回：`ok`；`data.task`（`Task`，含 `user_task_id`、`spec.workspace` 与当前占用者）；`data.last_events`（`tuple[TaskEvent, ...]`，默认 `()`）；`error`。
- 错误：

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `not_found` | 任务不存在，或任务不属于该 worker | 用 `task.list` 或 `agent.list` 刷新后再试 |
| `invalid_argument` | `task_id` 不是正整数 | 修正参数后重试 |

- 备注：处理器调账本 `task(task_id)` 取任务快照，再调 `events(task_id)` 取最近状态变化，组装成 `TaskView`。任务不存在返回 `not_found`；worker 调用时再校验任务归属，非该 worker 持有也按 `not_found` 返回。`last_events` 只取最近若干条，截取规则属实现细节，不改变账本事件。

### 7.5 task.list

调用方：lead。幂等：只读。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `state` | `TaskState \| None` | 只看某个状态 | `None` |
| `worker` | `AgentId \| None` | 只看某个 worker 的任务 | `None` |
| `user_task_id` | `UserTaskId \| None` | 只看某个用户任务下的子任务 | `None` |
| `limit` | `int` | 每页条数，1..200 | `50` |
| `cursor` | `str \| None` | 上一页返回的 `next_cursor`，首页为 `None` | `None` |

- 返回：`ok`；`data.tasks`（`tuple[Task, ...]`，默认 `()`）；`data.next_cursor`（`str \| None`）；`error`。
- 错误：

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `invalid_argument` | 状态值非法、`limit` 越界、`user_task_id` 非法 | 修正参数后重试 |
| `denied` | worker 调用 | 交给 lead |

- 备注：处理器把参数组装成 `TaskFilter` 后调账本 `page(filter)`，`cursor` 原样下传，返回 `TaskListPage`；每条 `Task` 带 `spec.workspace` 与当前占用者。`limit` 越界按 [mcp.md](../mcp.md) 返回 `invalid_argument`，不在 MCP 层夹到边界；账本若对 `TaskFilter.limit` 再做夹边界处理，只作为内部防御，不改写对外错误码（见 12.4）。

### 7.6 task.complete

调用方：worker。幂等：C5；同一 `(actor, client_request_id)` 重复调用返回同一结果。同一 worker 对已 `done` 任务的重复提交也按幂等成功处理。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要交付的任务 | 无 |
| `summary` | `str` | 结果摘要，UTF-8 不超过 16 KiB | 无 |
| `refs` | `tuple[str, ...]` | 证据：提交、文件、产物路径，最多 32 项、每项 256 B | `()` |
| `usage` | `dict[str, int] \| None` | token 或调用次数等用量 | `None` |

- 返回：`ok`；`error`（受理类工具无业务 `data`）。
- 错误：

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `not_found` | 任务不存在 | 检查 `task_id` |
| `conflict` | 任务不是 `running`（同一 worker 对已完成任务的重复提交按幂等成功处理），或当前不由该 worker 持有 | 不重试；确认任务归属 |
| `invalid_argument` | `summary` 或 `refs` 超限 | 截短后重试 |
| `denied` | lead 调用 | 由 worker 交付结果 |

- 备注：处理器先读账本 `task(task_id)` 校验存在、归属与状态：不存在返回 `not_found`；任务已 `done` 且由同一 worker 持有，按幂等成功返回 `Ack`，此时不读取或比较结果内容，也不调用 `attach_result`；账本 `attach_result` 的等价结果判定只在直接内部调用时生效，不改变这里的幂等成功口径。其他非 `running` 或非该 worker 持有返回 `conflict`。通过后调账本 `attach_result(result, meta, at)` 把结果写进任务并转为 `done`，再调调度核心 `release_agent(agent_id, meta)` 释放占用。任务进入终态后，只要用户任务仍 `open`，调度核心会写 `lead_triggers` 并经 lead 注入适配器交给对应 DSH / Claude Code 插件；该通知不在本工具返回中，也不通过通知计数传给 lead。`release_agent` 只释放占用并触发回收评估：调度核心等该 worker 轮次空闲或宽限到达且没有新任务时，才让 worker 适配器结束 runtime 进程并置 `hibernated = true`，会话保留、可恢复。轮次结束不触发完成，`task.complete` 是 worker 子任务完成的唯一入口。

### 7.7 task.cancel

调用方：lead。幂等：不属于 C5；同一 `task_id` 重复取消在任务已终态时返回 `conflict`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要取消的任务 | 无 |
| `reason` | `str` | 取消原因，不超过 512 B，写审计 | 无 |

- 返回：`ok`；`error`。
- 错误：

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `not_found` | 任务不存在 | 检查 `task_id` |
| `conflict` | 任务已终态 | 刷新任务状态，不重复取消 |
| `invalid_argument` | `reason` 超长 | 截短后重试 |
| `denied` | worker 调用 | 交给 lead |

- 备注：处理器只调调度核心 `cancel(task_id, reason, meta)` 一次并把 `Ack` 返回；对正在执行或 `blocked` 的任务，调度核心通过 worker 适配器结束占用的 worker runtime 进程但保留会话，再完成状态迁移、释放占用与 lead 触发；之后 worker 可显示为空闲 + 休眠并可恢复。工具面不直接调账本 `transition`，也不直接调 worker 适配器。被取消任务没有暂停后续跑。

### 7.8 task.wait

调用方：lead。幂等：只读，不属于 C5；同一任务已有等待项时返回 `conflict`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 要等的任务 | 无 |
| `timeout_s` | `int` | 等待秒数，1..60，越界夹到边界 | `30` |

- 返回：`ok`；`data.task`（`TaskView`，当前任务快照与最近状态变化）；`data.result`（`TaskResult \| None`，任务为 `done` 时的结果，其余状态为 `None`）；`data.timed_out`（`bool`，到点返回为 `True`，终态返回为 `False`）；`error`。
- 错误：

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `not_found` | 任务不存在 | 检查 `task_id` |
| `invalid_argument` | `task_id` 不是正整数 | 修正参数后重试 |
| `conflict` | 同一任务已有等待者 | 等上一次等待结束或取消后再等 |
| `denied` | worker 调用 | 交给 lead |
| `unavailable` | 账本不可用或 hub 正在关闭 | 稍后重试 |

- 备注：`timeout_s` 越界夹到 1..60；`task_id` 必须是正整数。处理器先读账本 `task(task_id)` 与 `events(task_id)` 组装 `TaskView`：已终态立即返回，`done` 时再读 `result(task_id)` 填 `data.result`，`failed` / `cancelled` 的结果为 `None`。未终态则在等待表登记 `TaskWaitEntry`，由调度核心 `wake_task(task_id, view)` 或截止时间唤醒；唤醒后按需要读 `result(task_id)`。到点返回当前快照并置 `timed_out = true`。等待表同一时间同一任务只允许一个等待项；`notifications/cancelled` 可按请求号清掉等待项。`task.wait` 只读，不写任务状态、不写 `task_events`、不消费 lead 触发，也不代替 lead 触发队列。

### 7.9 user_task.finish

调用方：lead。幂等：C5；同一 `(actor, client_request_id)` 重复调用返回同一结果；同一 `outcome` 对已结束用户任务的重复提交按幂等成功处理。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `user_task_id` | `UserTaskId` | 要结束的用户任务 | 无 |
| `outcome` | `str` | `done` 或 `cancelled` | 无 |

- 返回：`ok`；`error`。
- 错误：

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `not_found` | 用户任务不存在 | 检查 `user_task_id` |
| `conflict` | 仍有活动子任务；或用户任务已以另一个 `outcome` 结束 | 先处理或取消活动子任务；同一 `outcome` 的重复提交按幂等成功处理 |
| `invalid_argument` | `outcome` 不是 `done` / `cancelled`，或 `user_task_id` 非法 | 修正参数后重试 |
| `denied` | worker 调用 | 交给 lead |

- 备注：处理器先校验 `outcome` 只取 `done` / `cancelled`，再读账本 `user_task(user_task_id)` 判定不存在、已以同一 `outcome` 结束（幂等成功）或已以另一 `outcome` 结束（`conflict`）。随后调账本 `finish_user_task(user_task_id, outcome, meta)`；账本仍校验没有 `queued` / `running` / `blocked` 子任务，有则返回 `conflict`。成功后不再接受新的 `task.assign`，该用户任务未投递的 lead 触发不再投递；这些约束由任务账本与调度核心执行，工具面只返回 `Ack`。

### 7.10 ask.pending

调用方：lead。幂等：只读，不属于 C5。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId \| None` | 只看某个任务的待决策 | `None` |

- 返回：`ok`；`data.questions`（`tuple[PendingQuestion, ...]`，默认 `()`，每条含类型、详情与剩余秒数）；`error`。
- 错误：

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `invalid_argument` | `task_id` 不是正整数 | 修正参数后重试 |
| `denied` | worker 调用 | 交给 lead |

- 备注：处理器调 worker 适配器 `pending(task_id)` 取 `PendingPage`，把 `questions` 原样返回；`PendingQuestion.kind` 为 `permission` 或 `question`，`permission`（`PermissionAsk`：工具、命令、路径、选项）与 `question`（`QuestionAsk`：逐项 `QuestionItem` 与选项）二选一填入，`remaining_s` 为剩余秒数；数据形态以 [top_design.md](../top_design.md) 5.18 至 5.21 为准。只保留两种运行时的原生提问，不存在 elicitation 类型；工具面只读，不删除问题、不修改待决策。

### 7.11 ask.answer

调用方：lead。幂等：C5；同一 `(actor, client_request_id)` 重复调用返回同一结果；不同请求号对已答或已超时问题再次回答返回 `conflict`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 要回答的问题 | 无 |
| `decision` | `PermissionDecision \| None` | 权限请求的答案：`allow_once` 本次放行、`allow_always` 本会话放行或 `reject`；原生提问不传 | `None` |
| `answers` | `tuple[QuestionAnswer, ...]` | 原生提问的逐项答案：`QuestionAnswer(id, selected, custom)`，`custom` 不超过 2 KiB；权限请求为空 | `()` |
| `text` | `str` | 权限请求时是理由；原生提问时是补充自由文本，不超过 4 KiB | `""` |
| `source` | `DecisionSource` | 决策来源，只接受 `lead` 或 `user` | 无 |

- 返回：`ok`；`error`。
- 错误：

| 错误码 | 触发条件 | 处理 |
| --- | --- | --- |
| `not_found` | 问题不存在 | 用 `ask.pending` 刷新 |
| `conflict` | 问题已答或已超时 | 刷新待决策列表，不重复回答 |
| `invalid_argument` | 权限请求缺 `decision` 或不在允许选项内；原生提问缺 `answers`、漏问题、问题 id 重复或选项标签无效；`custom` / `text` 超长；`source` 不是 `lead` / `user`；权限与提问答案混填 | 修正参数后重试 |
| `denied` | worker 调用 | 交给 lead |

- 备注：处理器先校验基本形状：`decision` 取 `allow_once` / `allow_always` / `reject`、`answers` 每项为 `QuestionAnswer`、`text` 不超过 4 KiB、`custom` 不超过 2 KiB、`source` 只取 `lead` / `user`；随后调 worker 适配器 `resolve(question_id, answer, meta)` 并返回 `Ack`。权限请求用 `decision`，原生提问用逐项 `answers`，两类答案不混填；`text` 在权限请求时是理由、原生提问时是补充自由文本。问题是否存在、是否已答或已超时由待决策层按 `not_found` / `conflict` 返回；缺项、重复 id 或无效选项标签由待决策层按 `invalid_argument` 返回，工具面不解释运行时选项映射。`allow_always` 由 hub 记录在该 worker 会话内，后续同类权限请求自动放行并记 `decision_source = rule`。`source` 供审计区分 lead 自治与用户拍板；待决策被答、超时或问题不存在时按上表映射，不在工具面改任务状态。

## 8. 调用时序

画图与说明的规则：

- 参与者取自 [structure.md](../structure.md) 的部件与工具面内部结构；公共流水线（收包、身份、角色、校验、幂等、分派、审计）在每张图中折叠为 `公共流水线` 一个参与者，各阶段以自调用消息标出。
- 每张图先说明「这是什么过程、谁调用、输入什么、输出什么」，再给编号步骤；**列表编号与图中 `autonumber` 的编号一一对应**，`Note` 不占编号。
- 每一步写明输入来自哪一步、做了什么处理、产出什么。`meta` 不来自业务参数；`trace_id` 与 `client_request_id` 由 `ToolContext` 带入后续调用。

### 8.1 agent.list

过程：一次 `agent.list` 调用；调用方：lead 或 worker；输入：`AgentQuery`；输出：`ToolResultEnvelope(AgentPage)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead / worker
    participant T as 公共流水线
    participant H as agent_list
    participant G as 注册表
    participant CFG as hub 配置

    C->>T: tools/call agent.list + capability
    T->>T: 收包并按已绑定连接构造 ToolContext
    T->>T: check_role → 放行（lead / worker）
    T->>T: validate_args → AgentQuery
    T->>T: idempotency_lookup → 不适用（非 C5）
    T->>H: dispatch_tool → agent_list(AgentQuery, meta)
    H->>G: page(AgentQuery) -> AgentPage
    G-->>H: AgentPage(agents)
    H->>CFG: profiles() -> tuple[WorkerProfile, ...]
    CFG-->>H: profiles
    H->>H: 合并 agents 与 profiles → AgentPage
    H-->>T: AgentPage
    T->>T: emit_audit(AuditRecord) → 入队
    T-->>C: ToolResultEnvelope(ok=true, data=AgentPage)
```

1. lead 或 worker 把 `agent.list` 请求与 `capability` 交给公共流水线 `receive_call`。
2. `receive_call` 用连接已绑定的 `agent_id` / `role` 与请求元信息构造 `ToolContext`。
3. `check_role(ctx, agent.list)` 查权限矩阵，输出放行；lead 与 worker 都允许。
4. `validate_args` 校验 `capability` 是字符串或 `None`，输出 `AgentQuery`。
5. `idempotency_lookup` 判定 `agent.list` 不属于 C5，不查缓存，输出不适用。
6. `dispatch_tool` 按清单取处理器，调用 `agent_list(AgentQuery, meta)`。
7. `agent_list` 调注册表 `page(AgentQuery)`，取在册 worker session 的 `agents`。
8. 注册表返回 `AgentPage` 的 `agents` 部分；`profiles` 不由注册表填写。
9. `agent_list` 调 hub 配置 `profiles()`，取 hub 配置定义的只读 worker profile。
10. hub 配置返回 `tuple[WorkerProfile, ...]`。
11. `agent_list` 把 `agents` 与原样取得的 `profiles` 合并成完整 `AgentPage`。
12. `agent_list` 把合并后的 `AgentPage` 交回公共流水线。
13. 公共流水线调用 `emit_audit`，按 `ToolContext` 写一条 `layer = mcp` 的调用记录。
14. 公共流水线用 `ok = true` 与 `data = AgentPage` 组装 `ToolResultEnvelope` 返回调用方。

### 8.2 user_task.open

过程：一次 `user_task.open` 调用；调用方：lead；输入：`request`；输出：`ToolResultEnvelope(UserTaskReceipt)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead
    participant T as 公共流水线
    participant H as user_task_open
    participant K as 任务账本

    C->>T: tools/call user_task.open + request
    T->>T: 收包并按已绑定连接构造 ToolContext
    T->>T: check_role → 放行（仅 lead）
    T->>T: validate_args → request
    T->>T: idempotency_lookup → 未命中（C5）
    T->>H: dispatch_tool → user_task_open(request, meta)
    H->>K: open_user_task(request, meta) -> UserTask
    K-->>H: UserTask(user_task_id, state=open)
    H-->>T: UserTaskReceipt
    T->>T: 记录幂等结果（若带 client_request_id）
    T->>T: emit_audit(AuditRecord) → 入队
    T-->>C: ToolResultEnvelope(ok=true, data=UserTaskReceipt)
```

1. lead 把 `user_task.open` 请求与 `request` 交给公共流水线。
2. 公共流水线按连接绑定构造 `ToolContext`，并记录请求元信息。
3. `check_role` 确认调用方是 lead；worker 调用会转 `denied`。
4. `validate_args` 校验 `request` 存在、是字符串且非空，输出原文。
5. `idempotency_lookup` 以 `(actor, client_request_id)` 查 C5 缓存，输出未命中。
6. `dispatch_tool` 调用 `user_task_open(request, meta)`。
7. 处理器调任务账本 `open_user_task(request, meta)`，把完整原文写入用户任务根记录。
8. 账本返回 `UserTask`，含新 `user_task_id` 与 `state = open`。
9. 处理器把 `UserTask` 映射成 `UserTaskReceipt(user_task_id, state)` 交回公共流水线；不触发 lead。
10. 公共流水线按需把首次结果写入幂等缓存，键为 `(actor, client_request_id)`。
11. 公共流水线调用 `emit_audit`，记录调用方、工具名、脱敏参数、返回状态与耗时。
12. 公共流水线返回 `ToolResultEnvelope(ok = true, data = UserTaskReceipt)`。

### 8.3 task.assign

过程：一次 `task.assign` 调用及其异步派发；调用方：lead；输入：`user_task_id` 与 `TaskSpec`；输出：`ToolResultEnvelope(TaskReceipt)`，派发在返回后异步继续。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead
    participant T as 公共流水线
    participant H as task_assign
    participant K as 任务账本
    participant S as 调度核心
    participant CFG as hub 配置

    C->>T: tools/call task.assign + user_task_id + TaskSpec
    T->>T: 收包并按已绑定连接构造 ToolContext
    T->>T: check_role → 放行（仅 lead）
    T->>T: validate_args → user_task_id + TaskSpec（含 workspace 形态与长度）
    T->>T: idempotency_lookup → 未命中（C5）
    T->>H: dispatch_tool → task_assign(user_task_id, spec, meta)
    H->>K: user_task(user_task_id) -> UserTask | None
    K-->>H: UserTask | None
    H->>H: 校验用户任务存在且 open
    H->>CFG: 校验 workspace 存在且在允许根目录内
    CFG-->>H: 允许 / invalid_argument
    H->>K: create_task(user_task_id, spec, meta) -> Task
    K-->>H: Task(task_id, queued, workspace)
    H->>S: submit(task, meta) -> TaskReceipt
    S-->>H: TaskReceipt
    H-->>T: TaskReceipt
    T->>T: 记录幂等结果（若带 client_request_id）
    T->>T: emit_audit(AuditRecord) → 入队
    T-->>C: ToolResultEnvelope(ok=true, data=TaskReceipt)
    Note over S: 派发、目标与 workspace 绑定校验、复用 / 恢复 / 创建 worker 与重试在调度核心异步进行，不占编号
```

1. lead 把 `task.assign` 请求、`user_task_id` 与任务字段交给公共流水线。
2. 公共流水线按连接绑定构造 `ToolContext`。
3. `check_role` 确认调用方是 lead；worker 调用转 `denied`。
4. `validate_args` 校验 `user_task_id` 为正整数、必填字段类型、长度上限、`workspace` 为绝对路径且不超过 4096 B、`deadline` 晚于当前时间与 `capabilities`，输出规范化参数。
5. `idempotency_lookup` 查 C5 缓存，输出未命中。
6. `dispatch_tool` 调用 `task_assign(user_task_id, spec, meta)`。
7. 处理器调账本 `user_task(user_task_id)` 查用户任务。
8. 账本返回 `UserTask` 或 `None`。
9. 处理器校验用户任务存在且 `state = open`：不存在按 `not_found`，已 `done` / `cancelled` 按 `conflict`；通过后继续。
10. 处理器以第 1 步的 `spec.workspace` 调 hub 配置校验存在性与允许根目录匹配。
11. hub 配置返回允许，或返回 `invalid_argument`（不存在 / 不在允许根目录内）。
12. 处理器调账本 `create_task(user_task_id, spec, meta)` 建任务记录。
13. 账本返回 `Task(task_id, state = queued, workspace)`。
14. 处理器调调度核心 `submit(task, meta)` 交任务入队。
15. 调度核心返回 `TaskReceipt`；`accepted = false` 时由 `data.error` 说明不受理原因。
16. 处理器把 `TaskReceipt` 交回公共流水线。
17. 公共流水线按需把首次结果写入幂等缓存。
18. 公共流水线调用 `emit_audit` 写一条 `tools/call` 记录。
19. 公共流水线返回 `ToolResultEnvelope(ok = true, data = TaskReceipt)`；异步派发不在本次返回内。

### 8.4 task.status

过程：一次 `task.status` 调用；调用方：lead 或 worker；输入：`task_id`；输出：`ToolResultEnvelope(TaskView)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead / worker
    participant T as 公共流水线
    participant H as task_status
    participant K as 任务账本

    C->>T: tools/call task.status + task_id
    T->>T: 收包并按已绑定连接构造 ToolContext
    T->>T: check_role → 放行（lead / worker）
    T->>T: validate_args → task_id
    T->>T: idempotency_lookup → 不适用（非 C5）
    T->>H: dispatch_tool → task_status(task_id, meta)
    H->>K: task(task_id) -> Task | None
    K-->>H: Task | None
    H->>H: 校验存在与 worker 归属
    H->>K: events(task_id) -> tuple[TaskEvent, ...]
    K-->>H: TaskEvent[]
    H-->>T: TaskView(task, last_events)
    T->>T: emit_audit(AuditRecord) → 入队
    T-->>C: ToolResultEnvelope(ok=true, data=TaskView)
```

1. lead 或 worker 把 `task.status` 请求与 `task_id` 交给公共流水线。
2. 公共流水线按连接绑定构造 `ToolContext`。
3. `check_role` 允许 lead 与 worker 调用。
4. `validate_args` 校验 `task_id` 是正整数，输出 `TaskId`。
5. `idempotency_lookup` 判定该工具不属 C5，不短路。
6. `dispatch_tool` 调用 `task_status(task_id, meta)`。
7. 处理器调账本 `task(task_id)` 取任务快照。
8. 账本返回 `Task` 或 `None`；`None` 映射为 `not_found`。
9. 处理器校验任务存在；worker 调用时再校验 `assignee` 等于调用方 worker，否则按 `not_found`。
10. 处理器调账本 `events(task_id)` 取该任务最近状态变化。
11. 账本返回 `tuple[TaskEvent, ...]`。
12. 处理器把任务与事件组装成 `TaskView` 交回公共流水线。
13. 公共流水线调用 `emit_audit` 记录本次查询。
14. 公共流水线返回 `ToolResultEnvelope(ok = true, data = TaskView)`。

### 8.5 task.list

过程：一次 `task.list` 调用；调用方：lead；输入：`TaskFilter`；输出：`ToolResultEnvelope(TaskListPage)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead
    participant T as 公共流水线
    participant H as task_list
    participant K as 任务账本

    C->>T: tools/call task.list + TaskFilter
    T->>T: 收包并按已绑定连接构造 ToolContext
    T->>T: check_role → 放行（仅 lead）
    T->>T: validate_args → TaskFilter
    T->>T: idempotency_lookup → 不适用（非 C5）
    T->>H: dispatch_tool → task_list(filter, meta)
    H->>K: page(filter) -> TaskListPage
    K-->>H: TaskListPage
    H-->>T: TaskListPage
    T->>T: emit_audit(AuditRecord) → 入队
    T-->>C: ToolResultEnvelope(ok=true, data=TaskListPage)
```

1. lead 把 `task.list` 请求与过滤条件交给公共流水线。
2. 公共流水线按连接绑定构造 `ToolContext`。
3. `check_role` 只允许 lead 调用；worker 调用返回 `denied`。
4. `validate_args` 校验状态值、`limit` 1..200、`user_task_id` 与 `cursor`，输出 `TaskFilter`。
5. `idempotency_lookup` 判定该工具不属 C5。
6. `dispatch_tool` 调用 `task_list(filter, meta)`。
7. 处理器调账本 `page(filter)` 分页查询任务。
8. 账本返回 `TaskListPage(tasks, next_cursor)`。
9. 处理器把 `TaskListPage` 交回公共流水线。
10. 公共流水线调用 `emit_audit` 记录一次查询。
11. 公共流水线返回 `ToolResultEnvelope(ok = true, data = TaskListPage)`。

### 8.6 task.complete

过程：一次 `task.complete` 调用；调用方：worker；输入：`TaskResult`；输出：`ToolResultEnvelope(Ack)`；终态触发由调度核心异步完成，不在本次返回内。

```mermaid
sequenceDiagram
    autonumber
    participant C as worker
    participant T as 公共流水线
    participant H as task_complete
    participant K as 任务账本
    participant S as 调度核心

    C->>T: tools/call task.complete + TaskResult
    T->>T: 收包并按已绑定连接构造 ToolContext
    T->>T: check_role → 放行（仅 worker）
    T->>T: validate_args → TaskResult
    T->>T: idempotency_lookup → 未命中（C5）
    T->>H: dispatch_tool → task_complete(result, meta)
    H->>K: task(task_id) -> Task | None
    K-->>H: Task | None
    H->>H: 校验存在、worker 持有与状态
    H->>K: attach_result(result, meta, at) -> TaskEvent
    K-->>H: TaskEvent(running → done)
    H->>S: release_agent(agent_id, meta)
    S-->>H: None（触发与唤醒异步继续）
    H-->>T: Ack
    T->>T: 记录幂等结果（若带 client_request_id）
    T->>T: emit_audit(AuditRecord) → 入队
    T-->>C: ToolResultEnvelope(ok=true)
    Note over S,K: 调度核心随后读结果、写 lead_triggers 并交 lead 注入适配器与对应插件，同时 wake_task；轮次空闲 / 宽限后回收 runtime 保留会话，本图不展开
```

1. worker 把 `task.complete` 请求与结果字段交给公共流水线。
2. 公共流水线按连接绑定构造 `ToolContext`。
3. `check_role` 只允许 worker 调用；lead 调用返回 `denied`。
4. `validate_args` 校验 `task_id`、`summary` 16 KiB、`refs` 32 项与每项 256 B、`usage` 类型，输出 `TaskResult`。
5. `idempotency_lookup` 查 C5 缓存，输出未命中。
6. `dispatch_tool` 调用 `task_complete(result, meta)`。
7. 处理器调账本 `task(task_id)` 取任务快照，校验存在、归属与状态。
8. 账本返回 `Task` 或 `None`；不存在映射 `not_found`，非该 worker 持有或其他非 `running` 状态映射 `conflict`。
9. 处理器校验该任务存在；已 `done` 且由同一 worker 持有按幂等成功处理，其余按第 8 步映射错误。
10. 处理器调账本 `attach_result(result, meta, at)` 写结果并把任务推进到 `done`。
11. 账本返回 `TaskEvent(running → done)`。
12. 处理器调调度核心 `release_agent(agent_id, meta)` 释放该 worker 占用。
13. 调度核心返回 `None`；占用释放、lead 触发写入与等待者唤醒在回调内异步继续。
14. 处理器把 `Ack` 交回公共流水线。
15. 公共流水线按需把首次结果写入幂等缓存。
16. 公共流水线调用 `emit_audit`；调度核心自己的释放与触发审计由调度核心写。
17. 公共流水线返回 `ToolResultEnvelope(ok = true)`。

### 8.7 task.cancel

过程：一次 `task.cancel` 调用；调用方：lead；输入：`task_id` 与 `reason`；输出：`ToolResultEnvelope(Ack)`；结束 worker runtime、迁移与释放占用都在调度核心内部完成。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead
    participant T as 公共流水线
    participant H as task_cancel
    participant S as 调度核心

    C->>T: tools/call task.cancel + task_id + reason
    T->>T: 收包并按已绑定连接构造 ToolContext
    T->>T: check_role → 放行（仅 lead）
    T->>T: validate_args → task_id + reason
    T->>T: idempotency_lookup → 不适用（非 C5）
    T->>H: dispatch_tool → task_cancel(task_id, reason, meta)
    H->>S: cancel(task_id, reason, meta) -> Ack
    S-->>H: Ack
    H-->>T: Ack
    T->>T: emit_audit(AuditRecord) → 入队
    T-->>C: ToolResultEnvelope(ok=true)
```

1. lead 把 `task.cancel` 请求、`task_id` 与 `reason` 交给公共流水线。
2. 公共流水线按连接绑定构造 `ToolContext`。
3. `check_role` 只允许 lead；worker 调用返回 `denied`。
4. `validate_args` 校验 `task_id` 为正整数、`reason` 不超过 512 B，输出规范参数。
5. `idempotency_lookup` 判定该工具不属 C5，不短路。
6. `dispatch_tool` 调用 `task_cancel(task_id, reason, meta)`。
7. 处理器调调度核心 `cancel(task_id, reason, meta)`；任务不存在、已终态分别由调度核心映射为 `not_found` / `conflict`。
8. 调度核心返回 `Ack`；结束占用的 worker runtime（保留会话）、状态迁移、释放占用与 lead 触发都在其内部完成。
9. 处理器把 `Ack` 交回公共流水线。
10. 公共流水线调用 `emit_audit` 记录本次取消。
11. 公共流水线返回 `ToolResultEnvelope(ok = true)`。

### 8.8 task.wait

过程：一次 `task.wait` 等待；调用方：lead；输入：`task_id` 与 `timeout_s`；输出：`ToolResultEnvelope(TaskWaitResult)`，到点返回当前快照并置 `timed_out = true`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead
    participant T as 公共流水线
    participant H as task_wait
    participant K as 任务账本
    participant Q as 等待表
    participant S as 调度核心
    participant W as wake_task 回调

    C->>T: tools/call task.wait + task_id + timeout_s
    T->>T: 收包并按已绑定连接构造 ToolContext
    T->>T: check_role → 放行（仅 lead）
    T->>T: validate_args → task_id, timeout_s（夹到 1..60）
    T->>T: idempotency_lookup → 不适用（非 C5）
    T->>H: dispatch_tool → task_wait(task_id, timeout_s, meta)
    H->>K: task(task_id) / events(task_id)
    K-->>H: Task + TaskEvent[]
    H->>H: 组装 TaskView 并判定终态
    alt 已终态
        H->>K: result(task_id)
        K-->>H: TaskResult | None
        H-->>T: TaskWaitResult(task, result, timed_out=false)
    else 未终态
        H->>Q: wait_register(task_id, deadline) -> TaskWaitEntry
        Q-->>H: TaskWaitEntry(future)
        alt 被 wake_task 唤醒
            S->>W: wake_task(task_id, TaskView)
            W->>Q: 完成等待项
            Q-->>H: TaskView
            H->>K: result(task_id)
            K-->>H: TaskResult | None
            H-->>T: TaskWaitResult(task, result, timed_out=false)
        else 到点
            Q-->>H: 超时信号
            H->>K: task(task_id) / events(task_id) / result(task_id)
            K-->>H: 当前 Task + TaskEvent[] + TaskResult | None
            H-->>T: TaskWaitResult(task, result, timed_out=true)
        end
        H->>Q: wait_clear(task_id)
    end
    T->>T: emit_audit(AuditRecord) → 入队
    T-->>C: ToolResultEnvelope(ok=true, data=TaskWaitResult)
```

1. lead 在同一个 turn 内把 `task.wait` 请求、`task_id` 与 `timeout_s` 交给公共流水线。
2. 公共流水线按连接绑定构造 `ToolContext`。
3. `check_role` 只允许 lead；worker 调用返回 `denied`。
4. `validate_args` 校验 `task_id` 为正整数、`timeout_s` 为整数并夹到 1..60，输出规范参数。
5. `idempotency_lookup` 判定该工具不属 C5，不短路。
6. `dispatch_tool` 调用 `task_wait(task_id, timeout_s, meta)`。
7. 处理器调账本 `task(task_id)` 与 `events(task_id)` 取当前快照与最近状态变化。
8. 账本返回 `Task` 与 `TaskEvent[]`；任务不存在映射 `not_found`。
9. 处理器组装 `TaskView` 并判定是否已终态（`done` / `failed` / `cancelled`）。
10. 已终态分支：处理器调账本 `result(task_id)` 取结果。
11. 账本返回 `TaskResult` 或 `None`；只有 `done` 有结果。
12. 处理器返回 `TaskWaitResult(task, result, timed_out = false)`，不登记等待。
13. 未终态分支：处理器调等待表 `wait_register(task_id, deadline)` 登记等待项；同一任务已有等待者时返回 `conflict`。
14. 等待表返回 `TaskWaitEntry(future)`，处理器此后只等待该句柄，不轮询账本。
15. 任务进入终态后，调度核心调用工具面的 `wake_task(task_id, TaskView)`。
16. `wake_task` 把 `TaskView` 填入对应等待项，完成等待。
17. 等待表把 `TaskView` 交回等待中的处理器。
18. 被唤醒分支：处理器调账本 `result(task_id)` 取终态结果。
19. 账本返回 `TaskResult` 或 `None`。
20. 处理器返回 `TaskWaitResult(task, result, timed_out = false)`。
21. 到点分支：等待表在截止时间返回超时信号。
22. 处理器重读账本 `task(task_id)`、`events(task_id)` 与 `result(task_id)`，取当前快照。
23. 账本返回当前 `Task`、最近 `TaskEvent[]` 与 `TaskResult` 或 `None`。
24. 处理器返回 `TaskWaitResult(task, result, timed_out = true)`；到点不是错误。
25. 两个未终态分支都在返回前调等待表 `wait_clear(task_id)` 注销等待项。
26. 公共流水线调用 `emit_audit`；`task.wait` 到点或取消时 `result` 记 `timeout`。
27. 公共流水线返回 `ToolResultEnvelope(ok = true, data = TaskWaitResult)`；`timed_out` 放在 `data` 中。

### 8.9 user_task.finish

过程：一次 `user_task.finish` 调用；调用方：lead；输入：`user_task_id` 与 `outcome`；输出：`ToolResultEnvelope(Ack)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead
    participant T as 公共流水线
    participant H as user_task_finish
    participant K as 任务账本

    C->>T: tools/call user_task.finish + user_task_id + outcome
    T->>T: 收包并按已绑定连接构造 ToolContext
    T->>T: check_role → 放行（仅 lead）
    T->>T: validate_args → user_task_id + outcome
    T->>T: idempotency_lookup → 未命中（C5）
    T->>H: dispatch_tool → user_task_finish(user_task_id, outcome, meta)
    H->>K: user_task(user_task_id) -> UserTask | None
    K-->>H: UserTask | None
    H->>H: 校验存在与状态（同 outcome 幂等成功）
    H->>K: finish_user_task(user_task_id, outcome, meta) -> Ack
    K-->>H: Ack
    H-->>T: Ack
    T->>T: 记录幂等结果（若带 client_request_id）
    T->>T: emit_audit(AuditRecord) → 入队
    T-->>C: ToolResultEnvelope(ok=true)
```

1. lead 把 `user_task.finish` 请求、`user_task_id` 与 `outcome` 交给公共流水线。
2. 公共流水线按连接绑定构造 `ToolContext`。
3. `check_role` 只允许 lead；worker 调用返回 `denied`。
4. `validate_args` 校验 `outcome` 只取 `done` / `cancelled`、`user_task_id` 非法时返回 `invalid_argument`。
5. `idempotency_lookup` 查 C5 缓存，输出未命中。
6. `dispatch_tool` 调用 `user_task_finish(user_task_id, outcome, meta)`。
7. 处理器调账本 `user_task(user_task_id)` 检查用户任务是否存在。
8. 账本返回 `UserTask` 或 `None`；`None` 映射 `not_found`。
9. 处理器校验状态：已以同一 `outcome` 结束时按幂等成功返回，已以另一 `outcome` 结束时映射 `conflict`；成功路径继续。
10. 处理器调账本 `finish_user_task(user_task_id, outcome, meta)`。
11. 账本校验没有活动子任务并返回 `Ack`；仍有 `queued` / `running` / `blocked` 子任务时返回 `conflict`。
12. 处理器把 `Ack` 交回公共流水线。
13. 公共流水线按需把首次结果写入幂等缓存。
14. 公共流水线调用 `emit_audit` 记录本次调用。
15. 公共流水线返回 `ToolResultEnvelope(ok = true)`。

### 8.10 ask.pending

过程：一次 `ask.pending` 调用；调用方：lead；输入：可选 `task_id`；输出：`ToolResultEnvelope(PendingPage)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead
    participant T as 公共流水线
    participant H as ask_pending
    participant A as worker 适配器

    C->>T: tools/call ask.pending + task_id?
    T->>T: 收包并按已绑定连接构造 ToolContext
    T->>T: check_role → 放行（仅 lead）
    T->>T: validate_args → task_id?
    T->>T: idempotency_lookup → 不适用（非 C5）
    T->>H: dispatch_tool → ask_pending(task_id, meta)
    H->>A: pending(task_id) -> PendingPage
    A-->>H: PendingPage
    H-->>T: PendingPage
    T->>T: emit_audit(AuditRecord) → 入队
    T-->>C: ToolResultEnvelope(ok=true, data=PendingPage)
```

1. lead 把 `ask.pending` 请求与可选 `task_id` 交给公共流水线。
2. 公共流水线按连接绑定构造 `ToolContext`。
3. `check_role` 只允许 lead；worker 调用返回 `denied`。
4. `validate_args` 校验 `task_id` 为 `None` 或正整数，输出规范参数。
5. `idempotency_lookup` 判定该工具不属 C5。
6. `dispatch_tool` 调用 `ask_pending(task_id, meta)`。
7. 处理器调 worker 适配器 `pending(task_id)` 读取待决策。
8. worker 适配器返回 `PendingPage`：每条含 `kind`、`PermissionAsk` 或 `QuestionAsk` 与 `remaining_s`；只含权限与原生提问两类。
9. 处理器把 `PendingPage` 交回公共流水线。
10. 公共流水线调用 `emit_audit` 记录本次查询；工具面不删除待决策。
11. 公共流水线返回 `ToolResultEnvelope(ok = true, data = PendingPage)`。

### 8.11 ask.answer

过程：一次 `ask.answer` 调用；调用方：lead；输入：`DecisionAnswer`；输出：`ToolResultEnvelope(Ack)`。

```mermaid
sequenceDiagram
    autonumber
    participant C as lead
    participant T as 公共流水线
    participant H as ask_answer
    participant A as worker 适配器

    C->>T: tools/call ask.answer + DecisionAnswer
    T->>T: 收包并按已绑定连接构造 ToolContext
    T->>T: check_role → 放行（仅 lead）
    T->>T: validate_args → DecisionAnswer（decision / answers / text / source 基本形状）
    T->>T: idempotency_lookup → 未命中（C5）
    T->>H: dispatch_tool → ask_answer(answer, meta)
    H->>A: resolve(question_id, answer, meta) -> Ack
    A-->>H: Ack
    H-->>T: Ack
    T->>T: 记录幂等结果（若带 client_request_id）
    T->>T: emit_audit(AuditRecord) → 入队
    T-->>C: ToolResultEnvelope(ok=true)
```

1. lead 把 `ask.answer` 请求与 `DecisionAnswer` 交给公共流水线。
2. 公共流水线按连接绑定构造 `ToolContext`。
3. `check_role` 只允许 lead；worker 调用返回 `denied`。
4. `validate_args` 校验 `question_id`、`decision` 允许选项、`answers` 每项为 `QuestionAnswer` 且 `custom` 不超过 2 KiB、`text` 不超过 4 KiB、`source` 只取 `lead` / `user`，输出 `DecisionAnswer`。
5. `idempotency_lookup` 查 C5 缓存，输出未命中。
6. `dispatch_tool` 调用 `ask_answer(answer, meta)`。
7. 处理器调 worker 适配器 `resolve(question_id, answer, meta)`；把 `DecisionAnswer` 交给待决策层。
8. worker 适配器返回 `Ack`；问题不存在、已答或已超时，以及原生提问缺项 / id 重复 / 选项标签无效由待决策层按错误返回。
9. 处理器把 `Ack` 交回公共流水线。
10. 公共流水线按需把首次结果写入幂等缓存。
11. 公共流水线调用 `emit_audit` 记录本次调用。
12. 公共流水线返回 `ToolResultEnvelope(ok = true)`。

### 8.12 架构元素覆盖

| 架构元素 | 出现在 | 说明 |
| --- | --- | --- |
| lead session | 8.1–8.11 | 调用方或仅 lead 工具 |
| worker session | 8.1、8.4、8.6 | `agent.list`、`task.status`、`task.complete` 的调用方 |
| 公共流水线 | 8.1–8.11 | 每次调用固定走收包、身份、角色、校验、幂等、分派、审计 |
| agent_list | 8.1 | 合并注册表 `agents` 与 hub 配置 `profiles` |
| user_task_open | 8.2 | 保存用户任务原文 |
| task_assign | 8.3 | 校验用户任务与 `workspace` 允许根目录、建任务、交调度核心入队 |
| task_status | 8.4 | 账本任务快照与状态事件 |
| task_list | 8.5 | 账本分页 |
| task_complete | 8.6 | `attach_result` 后 `release_agent` |
| task_cancel | 8.7 | 只调调度核心 `cancel` |
| task_wait | 8.8 | 等待表、`wake_task` 与到点快照 |
| user_task_finish | 8.9 | 账本结束用户任务 |
| ask_pending | 8.10 | worker 适配器 `pending` |
| ask_answer | 8.11 | worker 适配器 `resolve` |
| 注册表 | 8.1 | `page(AgentQuery)` 取 `agents` |
| 任务账本 | 8.2–8.6、8.8、8.9 | 用户任务、任务、事件、结果 |
| 调度核心 | 8.3、8.6、8.7、8.8 | `submit`、`release_agent`、`cancel`、`wake_task` |
| worker 适配器 | 8.10、8.11 | `pending`、`resolve` |
| hub 配置 | 8.1、8.3 | `profiles`、允许根目录校验 |
| 审计日志 | 8.1–8.11 | 每次 `tools/call` 一条记录 |

## 9. 处理流程

```mermaid
flowchart TD
    A["收到 tools/call"] --> B{"方法名与工具名存在？"}
    B -- 否 --> PROTO_ERR1["返回 JSON-RPC 错 -32601"]
    B -- 是 --> C{"帧与 JSON 结构合法？"}
    C -- 否 --> PROTO_ERR2["返回 JSON-RPC 错 -32602"]
    C -- 是 --> D["receive_call 收包"]
    D --> E["context_from_connection → ToolContext"]
    E --> F{"check_role 通过？"}
    F -- 否 --> E1["业务错 denied"]
    F -- 是 --> G{"validate_args 通过？"}
    G -- 否 --> E2["业务错 invalid_argument"]
    G -- 是 --> H{"C5 工具且 (actor, client_request_id) 命中？"}
    H -- 是 --> H1{"工具名与参数摘要一致？"}
    H1 -- 是 --> H2["返回缓存结果"]
    H1 -- 否 --> H3["业务错 conflict"]
    H -- 否 --> I["dispatch_tool → 工具处理器"]
    I --> J{"依赖可用？"}
    J -- 否 --> E3["业务错 unavailable"]
    J -- 是 --> K{"task.wait 且任务未终态？"}
    K -- 是 --> L["wait_register；等 wake_task 或 deadline"]
    K -- 否 --> M["立即组装结果"]
    L --> M
    M --> N{"C5 工具且带 client_request_id？"}
    N -- 是 --> O["写入幂等缓存"]
    N -- 否 --> Q["wrap_result"]
    O --> Q
    Q --> R["emit_audit(AuditRecord)"]
    R --> S["返回 ToolResultEnvelope"]
    E1 --> R
    E2 --> R
    H2 --> R
    H3 --> R
    E3 --> R
```

`initialize` 与 `tools/list` 不走上面的业务分派：`initialize` 只握手返回；`tools/list` 读工具清单、返回 11 个工具与 schema，并写一条 `tools/list` 审计。

## 10. 审计

每次 `tools/call` 写一条 `AuditRecord`；`tools/list` 也写一条 `layer = mcp` 的记录，用于核对调用方与越权尝试。`AuditRecord` 字段见 [top_design.md](../top_design.md) 5.23。

| 字段 | 取值 |
| --- | --- |
| `layer` | `mcp` |
| `kind` | `tools/call` 或 `tools/list` |
| `actor` | 连接绑定的 `agent_id` |
| `target` | `hub` |
| `task_id` | 从参数或结果推断；无法确定时为 `None` |
| `user_task_id` | 从参数或结果推断；无法确定时为 `None` |
| `trace_id` | `ToolContext.trace_id` |
| `direction` | `in`（收到的工具调用） |
| `method` | 工具名，如 `task.complete`；`tools/list` 时为 `tools/list` |
| `args_hash` | 审计按脱敏后参数重算的 `sha256`；工具面不自行计算 |
| `args` | 脱敏后的参数：`request` / `goal` / `acceptance` / `summary` 等正文只留哈希与长度，`refs` 与 `task.assign` 的 `workspace` 原样保留用于追溯，`tools/list` 只含 `role` 与工具数 |
| `result` | `ok` / `error:<code>` / `denied` / `timeout`；`task.wait` 到点或取消记 `timeout` |
| `duration_ms` | 从 `received_at` 到返回；`task.wait` 含等待时长 |

规则：

- **哈希口径统一在审计侧**：工具面交业务参数与根据审计脱敏口径处理后的 `args`，脱敏、收缩与 `sha256` 都由审计层按同一顺序做；生产者自算哈希会与审计口径分叉。
- **`tools/list` 也留痕**：按当前连接绑定的角色返回工具清单后写一条 `layer = mcp`、`kind = tools/list`；只记角色、工具数与耗时，不记工具清单正文。
- **`task.wait` 只写一条**：它只读账本与等待表，不改账本、不写业务状态；到点或取消时用 `result = timeout` 表示，不额外写一条审计。
- **身份字段不入业务参数**：请求里出现的 `actor` / `role` 只作为未知参数保留在审计中，不作为身份来源。
- **工作目录与目标可追溯**：`task.assign` 的 `workspace` 与 `worker`（在册 worker 名或 profile 名）保留在 `args` 中，便于把任务与后续调度记录关联；`ask.answer` 的 `source` 与回答摘要（`decision` 或无正文的 `answers` 数量）也记入 `args`，完整 `answers` 正文只记哈希与长度。
- **写盘失败不归工具面处理**：工具面只调用 `emit`，入队即返回；写盘失败不得静默丢失记录，由审计层显式报错或记录，具体降级方式见 [proposal.md](../proposal.md) 的运维管理部分。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 单元 | 参数边界：`goal` 8 KiB、`acceptance` 2 KiB、`workspace` 4096 B、`summary` 16 KiB、`refs` 32 项与每项 256 B、`reason` 512 B、`text` 4 KiB、答案 `custom` 2 KiB、`limit` 1..200、`timeout_s` 夹到 1..60；枚举与正整数校验；`decision` / `answers` 不混填；错误码映射 |
| 契约 | 每个工具的返回字段与 [mcp.md](../mcp.md) 一致；受理类工具无业务 `data`；`ok` / `error` 结构稳定；`task.wait` 到点用 `timed_out` 而非错误；`agent.list` 的 `agents` 含 `workspace` / `runtime` / `hibernated`，`profiles` 来自 hub 配置；`ask.pending` 只给 `permission` / `question` 两类 |
| 权限 | worker 调用 lead 工具返回 `denied`；lead 调用 `task.complete` 返回 `denied`；worker `task.status` 查非自己任务返回 `not_found`；请求参数里的身份字段不改变身份；worker profile 名不是 worker 身份，不能在注册表之外凭 profile 名调用工具 |
| 幂等 | C5 五个工具同一 `(actor, client_request_id)` 重复调用返回同一结果且不重复改状态；同键不同工具或参数返回 `conflict`；无 `client_request_id` 不去重；其余工具不短路；重启后缓存清空 |
| 合并 | `agent.list` 的 `agents` 来自注册表 `page`，`profiles` 来自 hub 配置 `profiles()`；`capability` 只过滤 `agents`；`hibernated = true` 的 idle worker 可被 lead 点名后恢复 |
| workspace | `task.assign` 缺 `workspace`、相对路径、不存在或不在允许根目录内返回 `invalid_argument` 且不建任务；允许根目录内的路径原样写入 `TaskSpec.workspace`；worker 会话与任务 workspace 不同由调度核心在下发阶段拒绝 / 重试，工具面不自动改写 |
| 生命周期 | `task.complete` 只交结果并释放占用，调度核心在轮次空闲 / 宽限后回收 runtime、保留会话并置 `hibernated`；`task.cancel` 结束占用的 worker runtime 但保留会话、释放占用；二者都在用户任务仍 `open` 时由调度核心写 lead 触发，工具返回不带通知 |
| 等待 | 已终态立即返回，`done` 带结果；未终态登记等待；`wake_task` 后返回终态快照与结果；到点返回当前快照并置 `timed_out = true`；`blocked` 不唤醒；同一任务第二个等待者返回 `conflict`；取消清掉等待项 |
| 集成 | `user_task.open` → `task.assign`（带 `workspace`、校验允许根目录）→ 账本建任务 → 调度核心 `submit`（异步复用 / 恢复 / 创建 worker）；`task.complete` → `attach_result` → `release_agent`；`task.cancel` 经调度核心完成；`user_task.finish` 在活动子任务存在时 `conflict`；`ask.pending` / `ask.answer` 经 worker 适配器待决策层；lead 触发由调度核心写并经 lead 注入适配器交插件，不通过工具返回 |
| 原生提问 | `ask.pending` 返回 `kind = question` 的 `QuestionAsk`（逐项 `QuestionItem`）；`ask.answer` 用 `answers` 按 `id`/`selected`/`custom` 回填；权限用 `decision`；缺项 / 重复 id / 无效选项标签返回 `invalid_argument`；`allow_always` 由 hub 在 worker 会话内记录并在后续同类请求自动放行（`decision_source = rule`） |
| 异常 | 账本、调度核心或 worker 适配器不可用返回 `unavailable`；`internal` 带 `trace_id`；JSON-RPC 结构错误与业务错分层；`task.wait` 超时不是错误；hub 重启后工具面不自动重派旧任务（由调度核心启动恢复置活动任务为 `failed`） |
| 审计 | 每次 `tools/call` 与 `tools/list` 恰好一条记录；`trace_id` 与内部调用一致；`args_hash` 由审计按脱敏后参数重算；正文不出现在 `args` 中，`workspace` / `worker` / `source` 可追溯；`task.wait` 含等待时长且只写一条 |

## 12. 覆盖与对应

### 12.1 structure.md 对应

| structure.md 内容 | 本文对应 |
| --- | --- |
| MCP 工具面与传输、身份（`hub/hello` 绑定） | 1、5.2、6.1 |
| 本期 11 个工具与调用方 | 1.1、6.2、7.1–7.11 |
| 公共流水线、分派与错误分层 | 3、5.5、9 |
| 用户任务登记与结束 | 7.2、7.9 |
| 派活、交付、取消与等待 | 7.3、7.6、7.7、7.8 |
| worker 状态、休眠恢复与 profile 查看 | 7.1、7.3、7.6、7.7 |
| workspace 与允许根目录校验 | 5.7、6.3、7.3 |
| 权限与人工确认（权限与原生提问） | 6、7.10、7.11；待决策与 `allow_always` 由 worker 适配器共享待决策层负责 |
| lead 触发与注入（不经工具返回） | 1、7.6、7.7、7.9、10 |
| MCP 层审计 | 10 |
| 对任务账本、注册表、调度核心、worker 适配器与 hub 配置的调用 | 2、7、8 |

### 12.2 top_design.md 对应

| top_design.md 内容 | 本文对应 |
| --- | --- |
| 1 范围与设计约束（尤其 C5、C8、C10–C13） | 1、5.4、7.2、7.3、7.6、7.9、7.11 |
| 5 数据结构（`ToolContext` 相关领域类型） | 4、7 |
| 6.1 MCP 工具面接口 | 7.1–7.11 |
| 6.2 调度核心接口 | 7.3、7.6、7.7、5.6 |
| 6.3 注册表接口 | 7.1 |
| 6.4 任务账本接口 | 7.2–7.6、7.8、7.9 |
| 6.5 worker 适配器接口（`pending` / `resolve`） | 7.10、7.11；`task.complete` / `task.cancel` 的 runtime 回收与结束由调度核心完成，工具面不直接调用 |
| 6.6 lead 注入适配器 | 1、7.6、7.7、7.9（触发投递不由工具面调用，只经调度核心） |
| 6.7 审计日志接口 | 10 |
| 6.8 装配、CLI 与 hub 配置 | 2、5.2、7.1、7.3、8.1、8.3 |
| 8 错误码语义 | 5.5、7.1–7.11 |
| 9 数据量与配额 | 5.7、7.2–7.9、7.11 |
| 10 接口与时序图 | 3、8 |

### 12.3 函数覆盖表

| 函数 | 作用 | 输入 | 输出 | 对应章节 |
| --- | --- | --- | --- | --- |
| `receive_call` | 收包与路由 | 已绑定连接、请求帧 | 解析后的请求 | 3、5.2、9 |
| `initialize_handler` | 握手 | `initialize` 请求 | `InitializeResult` | 3、5.3 |
| `list_tools` | 返回 11 个工具与 schema | 无 | 工具清单 | 3、5.3、12.4 |
| `handle_tools_call` | 一次调用入口 | 连接、`tools/call` 帧 | `ToolResultEnvelope` | 3、9 |
| `handle_cancel` | 取消挂起请求 | 请求号 | `Ack` | 3、5.3、5.6 |
| `context_from_connection` | 构造 `ToolContext` | 连接、请求 | `ToolContext` | 4.1、6.1 |
| `check_role` | 角色权限 | `ToolContext`、工具名 | 放行或 `denied` | 6.2、6.3 |
| `validate_args` | 参数校验（含 `workspace` 形态与长度、`ask.answer` 形状） | 工具名、原始参数 | 规范化参数或 `invalid_argument` | 5.7、7.1–7.11 |
| `idempotency_lookup` | C5 幂等查重 | `ToolContext`、工具名、参数 | 首次结果或 `None` | 5.4、7.2、7.3、7.6、7.9、7.11 |
| `dispatch_tool` | 工具分派 | 工具名 | 处理器引用 | 3、7 |
| `wrap_result` | 封装返回 | 数据、错误 | `ToolResultEnvelope` | 3、4.4 |
| `emit_audit` | 写审计 | `ToolContext`、结果、耗时 | 无 | 10 |
| `wait_register` | 登记等待项 | 任务号、等待项 | 等待句柄或 `conflict` | 5.6、7.8 |
| `wake_task` | 调度核心回调 | 任务号、`TaskView` | 无 | 5.6、7.8 |
| `wait_clear` | 注销等待项 | 任务号 | 无 | 5.6、7.8 |
| 11 个工具处理器 | 各工具的账本 / 注册表 / 调度核心 / worker 适配器 / hub 配置调用 | 规范化参数、`meta` | 工具结果 | 7.1–7.11、8.1–8.11 |

### 12.4 与上游文档的差异与 low design 补充

已按 golden 对齐：本文的部件职责与工具面边界以 [structure.md](../structure.md) 为准，类型与接口以 [top_design.md](../top_design.md) 为准，11 个工具的参数、返回与错误以 [mcp.md](../mcp.md) 为准，表与字段以 [datatype.md](../datatype.md) 为准，非本期边界以 [proposal.md](../proposal.md) 为准。已按新的 worker SDK 与 lead 插件架构移除 ACP / runtime 宿主语义：worker 由 hub 的 worker 适配器通过 DSH / Claude SDK 启动与恢复，worker profile 来自 hub 配置，lead 触发经 lead 注入适配器交插件；通知计数、收件箱式长轮询、事件唤醒、worker 间通信、管理端导出与查询、可选 HTTP 传输、通用 elicitation 与旧分级口径均已移除，不再作为本期功能描述。

low design 补充与剩余问题：

1. **C5 幂等缓存落内存**：`IdempotencyEntry` 只驻内存，键为 `(actor, client_request_id)`，另存工具名与参数摘要；默认 24 小时后过期。hub 重启缓存清空，跨重启重复调用可能再次执行。datatype 没有幂等表，因此本期不落库；是否需要账本唯一键留到 13.2。
2. **同键不同参的冲突**：[mcp.md](../mcp.md) 只在 `task.assign` 的错误表显式列出「同一 `client_request_id` 的重试参数不同」，其余四个 C5 工具沿用 [top_design.md](../top_design.md) 第 8 节的通用 `conflict` 语义；本文按同一规则处理。
3. **`tools/list` 的角色可见性**：本期按 [mcp.md](../mcp.md)「返回本期 11 个工具及各自 schema」对 lead 与 worker 统一返回 11 个工具，角色限制在 `tools/call` 的 `check_role` 处执行；不按角色隐藏工具。
4. **任务清单的 `limit`**：[top_design.md](../top_design.md) 第 9 节写 `TaskFilter.limit` 越界夹到边界，[mcp.md](../mcp.md) 的 `task.list` 错误表写 `limit` 越界返回 `invalid_argument`。本文按逐项契约优先，MCP 层越界返回 `invalid_argument`，账本内部若再夹边界只作为防御。
5. **`agent.list` 的 profile 来源**：`profiles` 来自启动时注入的 hub 配置，不再存在 runtime 宿主 `worker_profiles()` 调用；配置校验失败会让 hub 启动失败，工具面不再单独映射 profile 读取错误。profile 配置修改后的生效时机（是否要求重启 hub）留 13.2。
6. **`notifications/cancelled`**：按 JSON-RPC 请求号定位等待表中的 `task.wait`，清掉等待项并结束该请求，不迁移任务状态、不写 `task_events`；该次调用审计记 `result = timeout`。取消后是否再向客户端返回快照属实现细节，记在 13.2。
7. **`task.wait` 的并发与竞态**：同一任务只允许一个等待项；到点与 `wake_task` 同时发生时以先完成等待项的一路为准；到点路径重读当前快照，若此时任务已终态，仍以返回的 `task` 状态与 `timed_out` 表示本次结果。
8. **审计范围**：`tools/call` 与 `tools/list` 各写一条；`initialize` 不单独写业务审计；`tools/list` 只记角色与工具数；`notifications/cancelled` 不另写独立审计，只影响对应 `tools/call` 的 `result`。
9. **剩余的 low design 问题**：C5 跨重启语义、取消后响应形态、`tools/list` 的 schema 生成细节、shim 背压 / 断线重连 / 连接上限、传输与 SQLite 失败到 `invalid_argument` / `unavailable` 的映射，见 13.2。
10. **workspace 校验分工**：`validate_args` 校验 `workspace` 类型、绝对路径与长度；处理器在 `create_task` 前读取 hub 配置的允许根目录校验存在性与根目录匹配；调度核心再校验任务 workspace 与目标 worker 会话绑定一致。工具面不自动解析符号链接或改写路径，也不把失败的 `task.assign` 建出任务行（校验在建任务前完成）。
11. **`ask.answer` 校验分工**：`validate_args` 校验字段形状、枚举、`custom` / `text` 长度与 `decision` / `answers` 不混填；问题是否存在、类型（权限还是原生提问）、是否已答或已超时，以及 `answers` 是否逐项对应 `QuestionItem.id` / 选项标签，由 worker 适配器共享待决策层按待决策记录校验。工具面不翻译 DSH 或 Claude 的权限 / 提问选项；只保留原生提问，未提供通用 elicitation 回填。`allow_always` 记录在 worker 会话内，后续同类请求自动放行并记 `decision_source = rule`。
12. **生命周期归调度核心与 worker 适配器**：`task.complete` 后 `release_agent` 只释放占用并触发回收评估；任务完成后等 worker 轮次空闲或宽限到达且没有新任务，才由 worker 适配器结束 runtime、保留会话并 `mark_hibernated`；`task.cancel` 对活动或 `blocked` 任务结束占用的 runtime 但保留会话。异常结束（取消、超时、权限 / 提问超时、runtime 崩溃）同样保留会话；恢复失败置 worker `offline`、任务 `failed` 并写 lead 触发。工具面不直接结束 runtime、不直接恢复 worker。
13. **不新增契约**：工具面不新增 MCP 工具、任务状态、持久化表或错误码；`agent.list` 的 profiles 与允许根目录只读，`ask.pending` / `ask.answer` 只负责两种原生提问与权限请求，不引入通用 elicitation 类型。

## 13. 未决问题

### 13.1 已决策

- **C5 幂等范围**：只对 `user_task.open`、`task.assign`、`task.complete`、`user_task.finish`、`ask.answer` 短路；键为 `(actor, client_request_id)`，同键同参返回首次结果，同键不同工具或参数返回 `conflict`；其余工具不新增去重语义。
- **幂等缓存落点**：驻内存，不落 SQLite 新表；默认 24 小时过期；指标与淘汰策略属于实现细节，但不得静默重建业务状态。
- **`task.wait` 等待表**：按 `task_id` 只允许一个等待项；只等待终态；`blocked` 不唤醒；`wake_task` 是进程内回调，不是 MCP 工具；到点不是错误，用 `timed_out` 表示。
- **`tools/list` 返回口径**：统一返回 11 个工具与 schema，角色限制在 `tools/call` 校验。
- **错误分层**：JSON 结构错误归 JSON-RPC 协议错，参数语义与业务不成立归业务错；`internal` 带 `trace_id` 并写审计。
- **`agent.list` 合并口径**：`agents` 来自注册表 `page(AgentQuery)`（含 `workspace`、`runtime`、`hibernated`），`profiles` 来自 hub 配置 `profiles()`；`capability` 只过滤 `agents`。
- **workspace 校验**：`task.assign` 必带 `workspace`；工具面校验它存在且位于 hub 配置的允许根目录内，允许根目录外 / 不存在返回 `invalid_argument`；`TaskSpec.workspace` 随任务落库，调度核心再校验目标 worker 的 workspace 绑定。
- **原生提问与权限**：只支持 DSH `user-question/ask` 与 Claude `AskUserQuestion` 两种原生提问；权限用 `decision`、原生提问用 `answers`（`QuestionAnswer` 逐项 `id`/`selected`/`custom`）；`allow_always` 由 hub 在 worker 会话内记录；不回填通用 elicitation。
- **生命周期与配置**：worker profile 与允许根目录来自 hub 配置；worker 由 hub 的 worker 适配器启动 / 恢复 / 结束，任务完成或取消后的 runtime 回收、休眠与恢复由调度核心与 worker 适配器完成，工具面不直接操作 worker runtime。
- **`task.list` 的 `limit` 口径**：MCP 层越界返回 `invalid_argument`，账本内部夹边界只作防御。
- **审计落点**：`tools/call` 与 `tools/list` 各一条 `layer = mcp` 记录，脱敏与哈希由审计层统一做；工具面不处理写盘失败。

### 13.2 仍未决

- **C5 跨 hub 重启的语义**：本期幂等缓存只驻内存，重启后清空；是否需要在账本落唯一键以覆盖重启后的重复请求，以及缓存 TTL 与容量策略，留待后续决定。
- **`notifications/cancelled` 的响应形态**：服务端清掉等待项后是返回当前快照，还是按 MCP 取消语义不再发送响应，以及对应 `tools/call` 的审计结果如何固定，需按 MCP 客户端实现确认。
- **`task.wait` 到点与 `wake_task` 竞态**：两者同时到达时以先完成等待项为准；若到点路径重读时任务已终态，`timed_out` 是否应保持调用方预期还需确认。
- **`task.complete` 的重复提交**：同一 worker 对已 `done` 任务用不同 `client_request_id` 再提交时，工具面直接按幂等成功返回且不覆盖首次结果（与 mcp.md 一致），不调用账本 `attach_result`；账本 `attach_result` 的等价结果判定只在直接内部调用时生效，两者不冲突。
- **`agent.list` 的 profile 刷新时机**：hub 配置中的 worker profile 与允许根目录是否要求重启 hub 生效，以及配置修改后 `agent.list` 是否立即反映，留待实现与配置重载策略确认；工具面不做运行期目录刷新。
- **workspace 路径规范化**：工具面已在 `create_task` 前校验并原样保存路径，调度核心再校验 worker 会话绑定；是否存在符号链接、`..` 或大小写导致的允许根目录边界歧义（匹配前是否取真实路径），需按实现确认。
- **原生提问答案的细节**：多选答案的 `selected` 顺序 / 数量、自由文本放 `custom` 还是 `text`、`answers` 与 `QuestionItem` 的校验失败如何映射为 `invalid_argument`，需按两种 SDK 的实际回调字段在 low design 定稿。
- **`task.wait` 取消与等待表并发**：取消通知到达与 `wake_task` 同时发生时的线程安全与清理顺序，需在实现层定稿。
- **MCP 协议细节**：`tools/list` 的 schema 生成方式、`initialize` 的能力声明、stdio shim 的背压、断线重连与每 Agent 连接数上限，仍需按 [top_design.md](../top_design.md) 12 的剩余问题在 low design 阶段确认。
- **错误映射边界**：`user_task.open` 的完整原文在传输或 SQLite 层失败时，如何映射为 `invalid_argument` / `unavailable` 且不静默裁剪，需结合实际存储层确认。

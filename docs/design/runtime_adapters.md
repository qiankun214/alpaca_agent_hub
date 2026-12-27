# design spec：worker 与 lead 注入适配器

> 组件级设计：把 [top_design.md](../top_design.md) 6.5 的 worker 运行时适配与 6.6 的 lead 注入适配器，细化到 hub 侧的三个适配器：DSH worker 适配器、Claude Code worker 适配器与 hub 侧 lead 注入适配器。
> 上游依据：[structure.md](../structure.md) 的「运行时适配面」「lead 注入：两种运行时」「权限与人工确认」；类型与接口见 [top_design.md](../top_design.md) 3–6、5.25–5.26、5.29–5.36、6.5–6.6；工具契约见 [mcp.md](../mcp.md)；持久化见 [datatype.md](../datatype.md)；非本期范围见 [proposal.md](../proposal.md)。
> 插件侧的 DSH lead 插件与 Claude Code channel 插件契约见 [dsh_lead_plugin.md](dsh_lead_plugin.md) 与 [claude_channel_plugin.md](claude_channel_plugin.md)；worker 进程回收、休眠与恢复的低层进程细节见 [process_manager.md](process_manager.md)。
> 本文只写 hub 侧适配器的接口、协议与行为边界，不含 SDK 内部实现与运行时侧插件实现；内部结构只在本组件内有效。

## 1. 职责与边界

本文覆盖 hub 内两类、共三个适配器。

- **DSH worker 适配器**（`DshWorkerAdapter`）：用 `deepseek-harness-sdk`（DSH 的 Python SDK）为每个活跃 worker 启动一个 DSH runtime，以 per-launch patch 设置 worker profile 的 preset、模型 / 权限与 hub MCP shim，提交 prompt，接收轮次、空闲、丢失、`approval/request` 与 `user-question/ask` 事件，结束进程与按 `session/resume` 恢复同一会话。
- **Claude Code worker 适配器**（`ClaudeWorkerAdapter`）：用 `claude-agent-sdk` 为每个活跃 worker 启动一个 `claude` 子进程，按会话传入 `mcp_servers`、`can_use_tool` 权限回调、agent 定义、模型、权限与凭据环境变量引用，处理 `AskUserQuestion`，结束进程与恢复同一会话。
- **worker 适配器入口**（`WorkerAdapterRouter`）：对调度核心与 MCP 工具面实现 top_design 6.5 的单一接口，按 `RuntimeKind` 路由到上述两个适配器；`pending` / `resolve` 共享待决策层。
- **待决策层**（`PendingDecisionLayer`）：两个 worker 适配器共享的权限与原生提问处理：归一化 `PermissionAsk` / `QuestionAsk`、四档分类、`allow_always` 记录、超时与 `ask.pending` / `ask.answer` 对接。
- **lead 注入适配器**（`LeadInjector`）：在本机 `state/run/lead.sock` 上提供 JSON-RPC 服务，接收 DSH lead 插件或 Claude Code channel 插件的 `LeadHello` 握手，保持唯一 lead 连接，把调度核心交来的 `LeadNotice` 渲染成 `LeadInjection` 并推送，按插件回执返回 `LeadDelivery`。

负责：

- **启动、恢复与结束 worker 运行时**：`open_worker`、`resume_worker`、`prompt`、`stop_worker`；每个活跃 worker 一个运行时进程；worker 会话绑定 `agent_id`、`profile`、`runtime`、`workspace` 与 SDK `session_id`，进程结束后会话仍按可恢复处理。
- **profile 与 workspace 的运行时解释**：按 `ProfileName` 从装配层注入的 `WorkerRuntimeConfig` 取模型、preset / SDK 选项、工具与权限设置、凭据环境变量引用；把 `task.assign` 传入并经 hub 校验的 `workspace` 作为 SDK 工作目录与会话绑定值。适配器不另选 profile、不另选 workspace、不解释 lead 点名的对象。
- **MCP shim 注入**：为每个 worker 生成指向同一 hub MCP socket、带 `agent_id` 与 `role = worker` 的 shim 配置；DSH 写进 per-launch patch，Claude 写进按会话的 `mcp_servers`。
- **轮次与事件归一化**：把 SDK 的轮次结束、空闲、进程 / 会话丢失归一成 `RoundOutcome`、`on_worker_idle`、`on_worker_lost`；不把轮次结束当成任务完成。
- **权限与原生提问适配**：DSH `approval/request` 按 `callId` 关联 `session.event` 的 `tool/call` 补齐工具入参；DSH `user-question/ask` 与 Claude `AskUserQuestion` 归一成 `QuestionAsk`；Claude `can_use_tool` 归一成 `PermissionAsk` 或 `QuestionAsk`；四档处理、`allow_always` 由 hub 记录、超时按拒绝并回调调度核心。
- **lead 注入**：`lead.sock` 服务、`LeadHello` 校验与唯一连接、`LeadNotice` 渲染、`lead/inject` 请求与 `LeadDelivery` 回执；`accepted` 即视为已写入，不等待模型处理、没有处理确认、没有 conflict 状态。

不负责：

- **不选人、不派单、不推进任务状态机**：不选 worker session 或 profile、不判断能力覆盖与 workspace 是否允许、不维护占用、不写任务账本或注册表、不决定任务是否完成；这些归调度核心、MCP 工具面、注册表与任务账本。
- **不组装派活正文与 `LeadNotice`**：`prompt.text` 与 `LeadNotice` 由调度核心组装；适配器只负责既定渲染、校验、传输与运行时映射。
- **不实现触发队列**：`lead_triggers` 的写入、排序、重试与 `delivered_at` 归调度核心与任务账本；适配器不保存待投递触发，不实现收件箱或跨调用去重。插件的 `trigger_seq` 去重属于插件侧。
- **不创建、关闭、恢复或托管 lead session**：hub 不启动 lead、不提供用户入口；lead 注入插件只把内容写入已有 lead session，插件内部契约分别见 [dsh_lead_plugin.md](dsh_lead_plugin.md) 与 [claude_channel_plugin.md](claude_channel_plugin.md)。
- **不处理 lead 的权限、模型、工具与输出**：不转发 lead 权限、不声明 permission relay、不新增回复工具；lead 运行时自身的权限与界面由其自己处理。
- **不处理通用 elicitation、进度、外部事件与 worker 间通信**：不实现通用信息索取、进度查询、图片输入、看板或 worker 之间的消息。
- **不持久化运行期状态**：待决策、`allow_always`、live 句柄、轮次记录与 lead 连接都只在内存，随进程结束清空；不新增 SQLite 表、不写 `state/hub.db`。
- **不管理 worker 进程的低层回收细节**：空闲回收宽限期、进程上限、孤儿进程清理等由调度核心与 [process_manager.md](process_manager.md) 负责；本文只约定适配器接口、会话身份与回调语义。

硬约束：

- **一个活跃 worker 一个运行时进程**：`agent_id` 在适配器内存中至多对应一个 live `LiveWorker`；不得为一个 worker 同时启动两个 runtime。
- **一个 worker 同一时刻至多一个在飞轮次**：`prompt` 检查在飞轮次，已占用时不排队、不并发执行；并发提交返回 `conflict`。
- **回调不阻塞事件循环**：SDK 事件在 hub 事件循环线程上处理，`on_round_finished`、`on_worker_idle`、`on_worker_lost`、`track_question`、`on_question_timeout` 同步返回；适配器不在回调里执行长等待或持久化。
- **凭据只来自环境变量**：profile 只带环境变量名引用，值在启动时从 hub 环境或 `.env` 读取，不落配置文件、审计、日志、任务描述或 SQLite。
- **lead 注入不阻塞、不确认处理**：`lead/inject` 等待插件写入回执，不等模型输出；`accepted` 后不再重试，`unavailable` 时触发仍留在 `lead_triggers`。

### 1.1 本期范围

| 能力 / 机制 | 对应落点 | 本期说明 | 不包含 |
| --- | --- | --- | --- |
| DSH worker 启动 / 恢复与 per-launch patch | 5.2、7.1、7.2、8.1、8.2 | profile 的 preset、模型 / 权限、MCP shim 与 workspace 在每次启动 / 恢复时应用 | 不按 session 注入 MCP 或选择 preset |
| DSH worker 轮次、空闲、丢失与 `approval/request` | 5.2、5.5、7.3、7.4、7.9、8.1 | `approval/request` 按 `callId` 关联 `tool/call`；结束进程实现停止 | 不处理通用 elicitation |
| DSH 原生提问 `user-question/ask` | 5.2、5.4、7.6、8.3 | 归一化为 `QuestionAsk` | 不做提问以外的信息索取 |
| Claude worker 启动 / 恢复与 `mcp_servers` | 5.3、5.5、7.1、7.2、8.2 | 按会话传 `mcp_servers`、`can_use_tool`、agent 定义与 SDK 选项 | 不把 Claude Code 当 lead |
| Claude worker 权限与 `AskUserQuestion` | 5.3、5.4、7.3、7.4、7.9、8.3 | `can_use_tool` 入参完整；原生提问归入 `QuestionAsk` | 不改变 Claude Code 自身权限规则 |
| 两个适配器共享的待决策与 `allow_always` | 5.4、5.8、7.5、7.6、8.3 | `pending` / `resolve` 与四档、超时、`allow_always` 内存记录 | 待决策不落 SQLite |
| `lead.sock` 服务与唯一 lead 连接 | 5.6、7.7、8.4 | 握手校验 `runtime`、`lead_id`、协议版本与单连接 | 不开 TCP、不创建 lead |
| `LeadNotice` 渲染与 `lead/inject` | 5.7、7.8、8.4 | 原始用户任务与任务结果不截断；accepted / unavailable | 不等待模型处理，没有冲突语义 |
| 回调、失败映射与审计 | 5.5、7.9、10 | `on_round_finished` / `on_worker_idle` / `on_worker_lost` / `track_question` / `on_question_timeout` | 不写任务账本、不判定完成 |
| 测试口径 | 11 | 用假 SDK 与假插件入口验证接口与事件映射 | 单元测试不启动真实运行时 |

### 1.2 非本期与提案

- **上下文与轮次进度**：不保存、不查询、不提供进度回调；进度、外部事件输入与专用看板见 [proposal.md](../proposal.md)。
- **可选传输与部署**：只在同机同容器使用本地 socket 与子进程，不开 TCP，不做多机、远程、图片输入或跨机令牌。
- **通用 elicitation 与 Claude Code channel 的权限中继 / 双向回复**：不属于本期；lead 插件不转发 lead 权限。
- **lead 的创建、恢复与管理**：lead session 由用户已有的 DSH 或 Claude Code 运行时承载，hub 与适配器都不创建、不恢复、不托管；相关能力见 [structure.md](../structure.md) 与 [proposal.md](../proposal.md)。
- **worker 进程生命周期与故障恢复的低层策略**：启动失败退避、进程上限、空闲回收宽限期、孤儿进程回收、休眠与恢复的进程细节由调度核心与 [process_manager.md](process_manager.md) 负责；本文不重复，也不把进程策略写进适配器接口。
- **审计运维**：保留期、轮转、完整性校验、只读查询与写盘失败兜底见 [proposal.md](../proposal.md)。
## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| 调度核心 | `open_worker(handle?)` 等：`open_worker`、`resume_worker`、`prompt`、`stop_worker`、`resolve` | 调度核心 → 适配器 | 提交启停、轮次与应答；`prompt` 提交成功即返回 `PromptTicket`，不等待轮次结束 |
| MCP 工具面 | `pending(task_id)`、`resolve(question_id, answer, meta)` | MCP 工具面 → 适配器 | `ask.pending` / `ask.answer` 的读写端；`agent.list` 的 profile 列表不经过适配器 |
| `WorkerAdapterRouter` | 路由到 `DshWorkerAdapter` / `ClaudeWorkerAdapter` | 适配器内部 | 按 `profile.runtime` 或 `SessionHandle.runtime` 选择实现；共享 `PendingDecisionLayer` |
| 装配层 | 注入 `WorkerAdapterConfig`、`PermissionConfig`、回调与 MCP shim 配置；调用启动 / 关闭 | 装配层 → 适配器 | 运行期不换 profile 映射、不换权限规则；`start` / `stop` 只负责准备与清理监听 |
| 装配层 | 注入 `LeadInjectorConfig`；启动 / 关闭 `LeadSocketServer` | 装配层 → lead 注入适配器 | 监听 `state/run/lead.sock`；不注入任何 lead session |
| worker 适配器 | `on_round_finished(outcome)`、`on_worker_idle(agent_id, idle_at)`、`on_worker_lost(agent_id, reason, recoverable)`、`track_question(...)`、`on_question_timeout(question_id)` | 适配器 → 调度核心 | 同步回调；适配器不写注册表与任务账本 |
| 调度核心 | `notify_lead(notice, meta)` | 调度核心 → lead 注入适配器 | 按 `lead_triggers.seq` 顺序串行调用；返回 `LeadDelivery` |
| lead 注入适配器 / 插件 | `lead/hello(LeadHello) -> Ack`、`lead/inject(LeadInjection) -> LeadDelivery` | 双向，走 `lead.sock` | 插件发起连接与握手，hub 向同一连接推注入并等回执 |
| worker 适配器 | 启动 / 恢复 / 结束 runtime、提交 prompt、接收 SDK 事件 / 权限 / 提问、`interrupt`（Claude） | 适配器 ↔ DSH / Claude SDK | 轮次级异步；`interrupt` 仅是停止辅助，最终以结束进程实现候选停止 |
| 适配器 → 审计日志 | `emit(AuditRecord)` | 单向投递 | 入队即返回；失败不改变协议与业务状态 |

适配器只依赖 `domain` 的跨部件类型、`errors` 的错误类型、装配层注入的配置与回调、两个 SDK，以及本地 socket。适配器不 import 调度核心、注册表、任务账本或 MCP 工具面的实现，也不直接读写 SQLite；`hub/` 不 import `runtime/` 与 `lead/`。适配器不监听 TCP，不创建 lead session，不调用 MCP 工具面。

## 3. 设计结构

图中的箭头表示数据流，标注的是流过去的数据；返回数据沿原边反向流动，只画一次。分区按接口划分：worker 适配器入口区、DSH worker 适配器区、Claude Code worker 适配器区、待决策区与 lead 注入适配器区；公共资源与配置画在区外。节点写功能名与一句话职责，细节在函数清单与第 5–7 节。

```mermaid
flowchart TB
    S["调度核心<br/>派活、恢复、结束、回答"]
    M["MCP 工具面<br/>ask.pending / ask.answer"]
    R1["DSH worker runtime<br/>DSH SDK 子进程"]
    R2["Claude Code worker runtime<br/>Claude Agent SDK 子进程"]
    P["lead 注入插件<br/>DSH 或 Claude Code"]
    AUD["审计日志"]

    subgraph Z1["worker 适配器入口区"]
        ROUTE["WorkerAdapterRouter<br/>open_worker / resume_worker / prompt / stop_worker / pending / resolve"]
    end

    subgraph Z2["DSH worker 适配器区"]
        DO["DshWorkerAdapter<br/>open_worker / resume_worker：per-launch patch"]
        DT["prompt / stop_worker<br/>提交轮次、结束进程"]
        DE["SDK 事件处理<br/>轮次、空闲、丢失"]
        DA["handle_approval<br/>approval/request 按 callId 补工具入参"]
        DQ["handle_user_question<br/>user-question/ask 归一化"]
    end

    subgraph Z3["Claude Code worker 适配器区"]
        CO["ClaudeWorkerAdapter<br/>open_worker / resume_worker：按会话 mcp_servers 与选项"]
        CT["prompt / stop_worker<br/>提交轮次、interrupt 后结束进程"]
        CE["SDK 消息处理<br/>轮次、空闲、丢失"]
        CP["handle_can_use_tool<br/>权限与 AskUserQuestion 归一化"]
    end

    subgraph Z4["待决策区"]
        PD["PendingDecisionLayer<br/>pending / resolve / 四档 / 超时"]
        AL["allow_always 记录<br/>按 worker 会话的内存表"]
    end

    subgraph Z5["lead 注入适配器区"]
        LS["LeadSocketServer<br/>监听 lead.sock、帧解析与连接管理"]
        BI["bind_plugin<br/>校验 LeadHello 与唯一连接"]
        NL["notify_lead<br/>单连接串行下发"]
        RD["render_injection<br/>LeadNotice 渲染为 LeadInjection"]
        SI["send_inject<br/>lead/inject 等待 LeadDelivery"]
    end

    subgraph RES["共享资源与配置"]
        CFG["WorkerAdapterConfig / LeadInjectorConfig<br/>profile 选项、MCP shim、权限规则、lead 绑定"]
        LW["live worker 表<br/>agent_id 到 LiveWorker"]
        PQ["pending_questions 表<br/>待决策记录，仅内存"]
        LC["LeadConnection<br/>唯一 lead 连接与在飞状态"]
        CB["调度核心回调<br/>轮次、空闲、丢失、待决策、超时"]
    end

    S -->|"open_worker / resume_worker / prompt / stop_worker / resolve"| ROUTE
    M -->|"pending / resolve"| ROUTE
    ROUTE -->|"runtime=dsh 的 open / resume"| DO
    ROUTE -->|"prompt / stop（DSH handle）"| DT
    ROUTE -->|"runtime=claude 的 open / resume"| CO
    ROUTE -->|"prompt / stop（Claude handle）"| CT
    ROUTE -->|"pending / resolve"| PD

    DO -->|"启动或 resume 请求"| R1
    DO -->|"写 LiveWorker"| LW
    DT -->|"提交 prompt / 结束进程"| R1
    R1 -->|"轮次、空闲、丢失、tool/call 事件"| DE
    R1 -->|"approval/request"| DA
    R1 -->|"user-question/ask"| DQ
    DE -->|"RoundOutcome / idle / lost"| CB
    DA -->|"PermissionAsk"| PD
    DQ -->|"QuestionAsk"| PD

    CO -->|"启动或 resume 请求"| R2
    CO -->|"写 LiveWorker"| LW
    CT -->|"提交 prompt / interrupt 与结束进程"| R2
    R2 -->|"SDK 消息与事件"| CE
    R2 -->|"can_use_tool 回调"| CP
    CE -->|"RoundOutcome / idle / lost"| CB
    CP -->|"PermissionAsk / QuestionAsk"| PD

    PD -->|"查 / 记同类授权"| AL
    PD -->|"读写待决策"| PQ
    PD -->|"track_question / on_question_timeout"| CB
    PD -->|"原生答案回填"| DA
    PD -->|"原生答案回填"| CP
    PD -->|"pending / resolve 结果"| ROUTE

    S -->|"notify_lead(LeadNotice, meta)"| NL
    NL -->|"LeadNotice"| RD
    RD -->|"LeadInjection"| SI
    SI -->|"lead/inject"| P
    P -->|"LeadDelivery"| SI
    SI -->|"查阅连接与在飞状态"| LC
    NL -->|"LeadDelivery"| S

    P -->|"连接 lead.sock 并发送 LeadHello"| LS
    LS -->|"LeadHello"| BI
    BI -->|"校验并登记连接"| LC
    LS -->|"Ack 或握手错误"| P

    CFG -->|"WorkerAdapterConfig"| ROUTE
    CFG -->|"LeadInjectorConfig"| LS

    DE -.->|"worker 审计"| AUD
    CE -.->|"worker 审计"| AUD
    PD -.->|"decision 审计"| AUD
    BI -.->|"lead 握手审计"| AUD
    SI -.->|"lead 注入审计"| AUD
```

函数清单：

| 函数 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `open_worker` | 按 profile 与 workspace 启动一个 worker runtime 并登记 live 句柄 | `AgentId`、`ProfileName`、`WorkspacePath`、`RequestMeta` | `SessionHandle` |
| `resume_worker` | 用同一 `session_id` 与 workspace 恢复 worker runtime | `AgentId`、`SessionId`、`ProfileName`、`WorkspacePath`、`RequestMeta` | `SessionHandle` |
| `prompt` | 为一次任务轮次提交一条 prompt，返回票据 | `SessionHandle`、`str`、`RequestMeta`、`TaskId?`、`int?` | `PromptTicket` |
| `stop_worker` | 结束当前 runtime 进程，保留会话并清理 live 句柄 | `SessionHandle`、`str`、`RequestMeta` | `Ack` |
| `pending` | 列出仍开放的权限与原生提问 | `TaskId?` | `PendingPage` |
| `resolve` | 把一条 `DecisionAnswer` 回填给运行时并推进待决策状态 | `QuestionId`、`DecisionAnswer`、`RequestMeta` | `Ack` |
| `handle_round` | 把 SDK 轮次结束映射为 `RoundOutcome` 并回调 | SDK 结束事件、`RoundRecord` | 无 |
| `handle_idle` | 把会话空闲事件回调给调度核心 | `AgentId`、`Timestamp` | 无 |
| `handle_lost` | 清理丢失 worker 的在飞轮次与待决策并回调 | SDK 丢失原因 | 无 |
| `handle_approval` | DSH `approval/request` 关联 `tool/call` 参数后归一化 | approval 请求、参数缓存 | `PermissionAsk` |
| `handle_user_question` | DSH `user-question/ask` 归一化为 `QuestionAsk` | 原生提问事件 | `QuestionAsk` |
| `handle_can_use_tool` | Claude 权限回调与 `AskUserQuestion` 归一化 | 工具名、工具入参、回调上下文 | 允许 / 拒绝或待决策 |
| `classify` | 四档判定与升级路由 | `PermissionAsk` 或 `QuestionAsk`、会话授权 | 档位与自动决定 / 升级 |
| `render_injection` | 把 `LeadNotice` 渲染成 `LeadInjection` | `LeadNotice`、触发序号、`RequestMeta` | `LeadInjection` |
| `bind_plugin` | 校验 `LeadHello` 并登记唯一 lead 连接 | `LeadHello` | `Ack` |
| `notify_lead` | 串行下发一条注入并等待 `LeadDelivery` | `LeadNotice`、`RequestMeta` | `LeadDelivery` |

调用规则（设计约束）：

- 调度核心只调用 `WorkerAdapterRouter` 的 worker 接口；适配器内部实现不暴露给其它部件，`pending` / `resolve` 由 MCP 工具面调用同一个入口。
- 适配器返回的 `SessionHandle` 只用于后续调用；它不写注册表、不写任务账本，也不修改 `AgentDescriptor`。
- 所有回调只从适配器的事件循环线程发出；回调实现不得反向阻塞 SDK 读取，也不得在回调里等待任务终态。
- 权限与提问的自动裁决必须经过 `PendingDecisionLayer`；两个适配器的原生事件不能绕过四档与硬性拒绝。
- `LeadInjector` 不读 `lead_triggers`、不写 `delivered_at`、不做重试；它只做一次注入尝试并返回回执。唯一 lead 连接的校验只经 `LeadSocketServer` → `bind_plugin`。

## 4. 运行时数据结构

跨部件类型沿用 [top_design.md](../top_design.md) 第 5 节，不在这里重复字段：`WorkerProfile`（5.4）、`SessionHandle`（5.31）、`PromptTicket`（5.30）、`RoundOutcome`（5.29）、`LeadNotice`（5.25）、`LeadDelivery`（5.26）、`LeadHello`（5.35）、`LeadInjection`（5.36）、`PermissionAsk`（5.18）、`QuestionAsk`（5.19）、`PendingQuestion`（5.20）、`PendingPage`（5.21）、`DecisionAnswer`（5.22）、`ErrorEnvelope`（5.1）、`Ack`（5.2）、`RequestMeta`（5.3）。下面只列适配器内部结构，均不跨进程、不落 SQLite。

### 4.1 WorkerRuntimeConfig

装配层按 profile 注入的运行时配置映射，键为 `profile`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `profile` | `ProfileName` | hub 配置中的 worker profile 名；映射键 | 无 |
| `runtime` | `RuntimeKind` | 该 profile 唯一运行时类型；`open_worker` / `resume_worker` 据此选实现 | 无 |
| `dsh` | `DshOptions \| None` | `runtime = dsh` 时的 DSH 启动选项 | `None` |
| `claude` | `ClaudeOptions \| None` | `runtime = claude` 时的 Claude SDK 选项 | `None` |
| `env_refs` | `tuple[str, ...]` | 凭据环境变量名；值从 hub 环境或 `.env` 读取，不落配置 | `()` |

### 4.2 DshOptions

DSH worker 的 profile 运行时选项；由适配器与 MCP shim、会话号一起组装进 per-launch patch，workspace 作为 SDK 启动的 cwd 单独传入。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `preset` | `str \| None` | DSH preset 名；`None` 表示使用 SDK 默认 | `None` |
| `model` | `str \| None` | 模型标识；`None` 表示使用 profile / SDK 默认 | `None` |
| `tools` | `tuple[str, ...]` | profile 声明的工具名；映射到 DSH preset / 权限选项 | `()` |
| `permissions` | `tuple[str, ...]` | profile 的权限标签；与 hub 权限规则共同执行 | `()` |
| `options` | `dict[str, object] \| None` | 目标 DSH SDK 版本上的其余启动选项 | `None` |

### 4.3 ClaudeOptions

Claude Code worker 的 profile 运行时选项；每次启动或恢复时传入 Claude Agent SDK 的会话选项。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_definition` | `dict[str, object] \| None` | agent 定义（名称、描述、系统提示、工具范围等），字段按目标 SDK 版本 | `None` |
| `model` | `str \| None` | 模型标识 | `None` |
| `tools` | `tuple[str, ...]` | profile 声明的工具名；映射到 SDK 选项 | `()` |
| `permissions` | `tuple[str, ...]` | profile 的权限标签；不代替 hub 的 `can_use_tool` 裁决 | `()` |
| `sdk_options` | `dict[str, object] \| None` | 其余 Claude Agent SDK 会话选项 | `None` |

### 4.4 McpShimConfig

装配层注入的 shim 模板；适配器为每个 worker 补上 `agent_id` 与 `role = worker` 后注入运行时。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `socket_path` | `str` | hub MCP 的绝对 Unix socket 路径，默认 `state/run/mcp.sock` | 无 |
| `argv_prefix` | `tuple[str, ...]` | `alpaca_agent_hub mcp --stdio` 对应的可执行启动前缀；不含 per-worker 参数 | 无 |

### 4.5 WorkerAdapterConfig

`WorkerAdapterRouter` 的启动配置；不含密钥值。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `profiles` | `Mapping[ProfileName, WorkerRuntimeConfig]` | 按 profile 查运行时配置 | 无 |
| `mcp_shim` | `McpShimConfig` | worker 的 MCP shim 注入模板 | 无 |
| `permissions` | `PermissionConfig` | worker 权限的四档规则 | 无 |
| `start_timeout_s` | `int` | 启动 SDK runtime 并拿到 session id 的等待上限 | `30` |
| `resume_timeout_s` | `int` | 恢复同一会话的等待上限 | `30` |
| `stop_timeout_s` | `int` | 等 runtime 进程退出与会话落盘的上限 | `5` |
| `prompt_submit_timeout_s` | `int` | SDK 接受一次 prompt 提交的等待上限 | `10` |
| `turn_timeout_s` | `int` | `prompt` 未传 `timeout_s` 时写进票据的建议截止时间；适配器不自行判定超时 | `1800` |

### 4.6 PermissionConfig

hub 配置中的 worker 权限规则；固定硬性拒绝清单由适配器代码维护，配置只能追加强制拒绝项。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `allow_rules` | `tuple[str, ...]` | 规则放行的工具、路径前缀或命令前缀 | `()` |
| `deny_rules` | `tuple[str, ...]` | 配置追加的硬性拒绝项；不能删除或放宽固定清单 | `()` |
| `lead_autonomy` | `tuple[str, ...]` | lead 可自行放行的类别，如 `read_paths`、`workspace_write`、`run_tests` | `()` |
| `timeout_s` | `int` | 从升级为待决策起算的超时，到点按拒绝处理 | `180` |
| `pending_max` | `int` | 每个 worker 同时挂起的待决策上限 | `8` |
| `allow_always_max` | `int` | 每个 worker 会话记录的 `allow_always` 条数上限 | `32` |

### 4.7 QuestionState

待决策记录的内部状态；不写到线缆上，也不新增跨部件枚举。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `OPEN` | `str` | 等待 lead 或用户回答 | `"open"` |
| `ANSWERED` | `str` | 已由 `resolve` 回答并回填运行时 | `"answered"` |
| `TIMED_OUT` | `str` | 已到超时，按拒绝处理 | `"timed_out"` |
| `SESSION_CLOSED` | `str` | 所属 worker 已停止或丢失，问题作废 | `"session_closed"` |

### 4.8 PermissionTier

一次权限或原生提问的档位，用于路由、审计与 `allow_always` 判定；不跨进程。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `RULE_ALLOW` | `str` | 命中放行规则或会话 `allow_always` 授权 | `"rule_allow"` |
| `RULE_DENY` | `str` | 命中固定硬性拒绝清单或配置追加项 | `"rule_deny"` |
| `LEAD_AUTONOMY` | `str` | 落在 lead 可自行判断的类别，进入待决策 | `"lead_autonomy"` |
| `USER_DECISION` | `str` | 超出 lead 自治，进入待决策并由 lead 转述给用户 | `"user_decision"` |

### 4.9 LiveWorker

适配器内一条活跃 worker runtime 记录；进程结束后删除，但会话可由 `resume_worker` 恢复。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | hub 分配的 worker 逻辑名 | 无 |
| `session_id` | `SessionId` | 当前 runtime 的会话号 | 无 |
| `runtime` | `RuntimeKind` | 所属运行时 | 无 |
| `profile` | `ProfileName` | 启动时使用的 worker profile | 无 |
| `workspace` | `WorkspacePath` | 会话绑定的 workspace | 无 |
| `handle` | `object` | 当前运行时的 SDK 句柄（DSH runtime 或 Claude SDK 客户端），只在进程内 | 无 |
| `round` | `RoundRecord \| None` | 当前在飞轮次 | `None` |
| `stopping` | `bool` | 已请求停止；置位后抑制在飞轮次的回调 | `False` |
| `updated_at` | `Timestamp` | 最近一次变更时间 | 无 |

### 4.10 RoundRecord

一次 worker 轮次提交的内部上下文；结束时删除。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `round_id` | `RoundId` | 轮次号，形如 `r-{task_id}-{attempts}-{毫秒}`；调度核心按它去重 | 无 |
| `task_id` | `TaskId \| None` | 绑定的任务号；非任务轮次为 `None` | `None` |
| `session_id` | `SessionId` | 所属 worker 会话 | 无 |
| `trace_id` | `TraceId` | 本次轮次的追踪号 | 无 |
| `submitted_at` | `Timestamp` | 提交时间 | 无 |
| `deadline_at` | `Timestamp` | 票据中的建议截止时间 | 无 |
| `submitted` | `bool` | SDK 是否已接受本轮提交 | `False` |
| `done` | `object` | 内部完成句柄（例如 future），仅供等待收尾与去重 | 无 |

### 4.11 CallArgumentCacheEntry

DSH `tool/call` 事件的短期参数缓存，用于给 `approval/request` 补入参；随轮次或会话清理。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `session_id` | `SessionId` | 事件所属会话 | 无 |
| `call_id` | `str` | `callId`；与 `approval/request` 关联的键 | 无 |
| `tool` | `str \| None` | 工具名 | `None` |
| `arguments` | `dict[str, object] \| None` | `tool/call` 携带的工具入参；缺失时为 `None` | `None` |
| `observed_at` | `Timestamp` | 观察到该事件的时间 | 无 |

### 4.12 PendingQuestionRecord

待决策表的内部记录；权限与原生提问共用一条记录，二者只填一个字段。只在内存。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | `q-{n}`，进程内单调递增且不复用 | 无 |
| `kind` | `QuestionKind` | `permission` 或 `question` | 无 |
| `agent_id` | `AgentId` | 发起请求的 worker | 无 |
| `task_id` | `TaskId` | 关联任务 | 无 |
| `session_id` | `SessionId` | 所属 worker 会话 | 无 |
| `trace_id` | `TraceId` | 所属轮次的追踪号 | 无 |
| `permission` | `PermissionAsk \| None` | 权限问题本体 | `None` |
| `question` | `QuestionAsk \| None` | 原生提问本体 | `None` |
| `tier` | `PermissionTier \| None` | 权限请求的判定档位；原生提问不判档，为 `None` | `None` |
| `native_ref` | `object` | 运行时侧的应答句柄或请求上下文；只在进程内 | 无 |
| `state` | `QuestionState` | 当前状态 | `QuestionState.OPEN` |
| `created_at` | `Timestamp` | 登记时间 | 无 |
| `expires_at` | `Timestamp` | 超时时间，到点按拒绝处理 | 无 |
| `answered_at` | `Timestamp \| None` | 答复时间 | `None` |
| `decision` | `PermissionDecision \| None` | 权限请求的最终决定 | `None` |
| `decision_source` | `DecisionSource \| None` | `rule` / `lead` / `user` / `timeout` | `None` |
| `text_hash` | `Sha256 \| None` | 理由或补充文本的摘要 | `None` |
| `text_len` | `int` | 理由或补充文本的长度，字节 | `0` |

### 4.13 AllowAlwaysEntry

`allow_always` 在 hub 内存中的授权记录；不交给 SDK，也不落 SQLite。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 授权所属 worker | 无 |
| `session_id` | `SessionId` | 授权所属 worker 会话；休眠恢复沿用 | 无 |
| `key` | `str` | 同类权限请求的规范化键，含工具名与规范化入参；规范化口径见 13.2 | 无 |
| `recorded_at` | `Timestamp` | 记录时间 | 无 |

### 4.14 LeadInjectorConfig

hub 侧 lead 注入适配器的启动配置；来自 hub 配置，不含密钥。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `socket_path` | `str` | `lead.sock` 的绝对路径，默认 `state/run/lead.sock` | 无 |
| `lead_runtime` | `RuntimeKind` | 配置选择的 lead 运行时；只接受匹配的 `LeadHello.runtime` | 无 |
| `lead_id` | `str` | 配置的唯一逻辑 lead 身份 | 无 |
| `protocol_version` | `int` | 本适配器接受的 lead 桥接协议版本 | `1` |
| `inject_timeout_s` | `int` | 等待插件返回 `LeadDelivery` 的上限 | `10` |
| `line_max_bytes` | `int` | 单行 JSON 帧的字节上限；超限丢弃并记错误 | `1048576` |

### 4.15 LeadConnection

`LeadInjector` 内部对唯一 lead 连接的状态记录；连接断开即清除。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `state` | `str` | `unbound` / `bound` / `injecting` / `closing` | `"unbound"` |
| `runtime` | `RuntimeKind \| None` | 握手报告的 lead 运行时 | `None` |
| `lead_id` | `str \| None` | 握手报告的逻辑 lead 身份 | `None` |
| `session_id` | `SessionId \| None` | 插件报告的 lead session 号；Claude 插件通常为空 | `None` |
| `protocol_version` | `int \| None` | 握手成功的协议版本 | `None` |
| `connected_at` | `Timestamp \| None` | 绑定成功时间 | `None` |
| `in_flight` | `bool` | 当前是否有未完成的 `lead/inject` | `False` |
| `last_error` | `str \| None` | 最近一次握手或注入错误摘要 | `None` |

## 5. 协议与行为契约

### 5.1 会话身份、启动、恢复与回收

- **profile 决定运行时配置，不决定身份**：`open_worker` 按 `profile` 在 `WorkerAdapterConfig.profiles` 中查出 `WorkerRuntimeConfig`，由其中的 `runtime` 选适配器；同一个 profile 可对应多个 `agent_id`。适配器不回查注册表，也不为 profile 选择或创建别的 worker。
- **会话身份**：每个 `agent_id` 在适配器内一个 `LiveWorker`，包含 `session_id`、`runtime`、`profile`、`workspace` 与 SDK 句柄。`SessionHandle` 由成功启动 / 恢复后返回，字段以 top_design 5.31 为准；hub 随后由调度核心登记注册表并占用。
- **workspace 绑定**：`workspace` 由 `task.assign` 传入并经 hub 校验落在允许根目录内；适配器把它作为 SDK 的工作目录，不在启动时改写、推断或另选。恢复时传入同一 `workspace`；若与已有会话 / live 句柄绑定不一致，拒绝并返回 `conflict`，不切换 workspace。换 workspace 必须由调度核心新建 worker。
- **每个活跃 worker 一个 runtime**：`open_worker` 发现 `agent_id` 已有 live 句柄时返回 `conflict`；`resume_worker` 发现同一 `agent_id` 已绑定同一会话的 live 句柄时返回该句柄，不启动第二个进程；若绑定不同会话或 workspace 则返回 `conflict`。
- **启动 / 恢复的事件顺序**：先解析 profile 配置与凭据环境变量引用，再启动 / 恢复 SDK runtime，拿到 SDK `session_id` 后记录 `LiveWorker`，最后返回 `SessionHandle`。任一步失败都不留下 live 句柄，由调度核心按失败路径处理。
- **会话保留**：`stop_worker` 结束 runtime 进程，不清除会话历史；取消、轮次超时、权限 / 提问超时与 runtime 崩溃路径同样保留可恢复会话，不把进程结束当作会话删除。DSH / Claude 的会话存储路径与隔离方式由 SDK / 运行时管理，hub 只保存 `session_id`、`profile`、`runtime`、`workspace` 与休眠标记。恢复沿用同一 `session_id`；恢复失败（会话缺失、损坏、版本不兼容或运行时不可用）由适配器抛 `WorkerAdapterError`，错误码 `unavailable`。
- **休眠与回收**：适配器不自行等待宽限期；收到 `on_worker_idle` 后由调度核心决定何时调用 `stop_worker`。`stop_worker` 成功返回只表示当前 runtime 进程已结束、会话仍可恢复；`mark_hibernated` 由调度核心在成功后调用。进程的低层回收、休眠 / 恢复策略与孤儿清理见 [process_manager.md](process_manager.md)。
- **运行时没有自动重启**：进程异常结束时只通过 `on_worker_lost` 报告；适配器不自动重建进程、不自动重放轮次、不自动重新派发任务。是否恢复由 lead 点名、由调度核心调用 `resume_worker`。
- **hub 重启**：适配器的 live 句柄表、待决策表、`allow_always` 与 lead 连接状态全部丢失；不自动重新连接旧 runtime、不自动 resume worker。上一运行仍在 `running` / `blocked` 的任务由启动恢复置 `failed` 并写 lead 触发，`queued` 任务不自动派发；注册表中保留的休眠 worker 与未投递 lead 触发继续保留，由调度核心在后续按需恢复 / 重试。这些恢复动作由调度核心与账本执行，适配器不自动重派任务；注册表与账本的重启恢复由 [structure.md](../structure.md) 与 [datatype.md](../datatype.md) 规定，不在适配器内执行。

### 5.2 DSH worker 适配器

- **一 worker 一 DSH runtime**：DSH SDK 不支持在同一个 runtime 中按 session 注入 MCP 或选择 preset，也不提供 `session/cancel` 与 `session/close`；适配器为每个活跃 worker 启动一个独立 DSH runtime 进程，用 per-launch patch 应用 profile 配置，用结束进程实现取消 / 关闭 / 超时，用 `session/resume` 恢复会话。
- **per-launch patch**：每次 `open_worker` 与 `resume_worker` 都从当前 `WorkerRuntimeConfig.dsh` 重新构造 patch，内容至少包含 profile 的 preset 与模型、工具 / 权限选项、指向 hub 的 MCP shim；`workspace` 作为 SDK 启动时的 cwd 单独传入，不写进 patch 的 profile 字段。`resume_worker` 还要带同一 `session_id` 走 `session/resume`。patch 只在启动 / 恢复时应用，不在每次 `prompt` 时重写。
- **MCP shim 身份**：适配器为当前 worker 生成 `--socket <mcp_socket>`、`--agent-id <agent_id>`、`--role worker` 的 shim 配置，写入 DSH patch；连接回到 hub 后经 `hub/hello` 绑定同一 `agent_id`。适配器不得复用其它 worker 的 `agent_id`，也不得把 lead 身份注入 worker。
- **approval/request**：启动 / 恢复时显式开启 SDK 的 `approval/request` 回调；请求只带工具名、`callId` 与可选原因。适配器并行订阅 `session.event`，把 `tool/call` 按 `callId` 存入 `CallArgumentCacheEntry`；收到 approval 时按 `callId` 补齐 `arguments`，进而填 `PermissionAsk` 的工具名、命令与路径。补不到时 `command = None`、`paths = ()`，不伪造参数；`tool/call` 与 approval 的到达顺序、`callId` 缺失或入参过大等细节见 13.2。
- **原生提问**：只处理 SDK 的 `user-question/ask`，归一化成 `QuestionAsk`（`QuestionItem` 字段以 top_design 5.32 为准）；清洗与截断 `text` / `detail` 时记审计。不处理通用 elicitation。
- **轮次与事件**：SDK 的轮次结束映射为 `RoundOutcome`（`stop_reason` 取 `StopReason`，错误码放 `error`）；空闲事件触发 `on_worker_idle`；进程 / 会话丢失触发 `on_worker_lost`，并清理该 worker 的在飞轮次与待决策。
- **停止与恢复**：`stop_worker` 直接结束 DSH runtime 进程并等待会话落盘；DSH 没有可用的 session cancel / close，适配器不得假装调用它们。恢复时用同一个 `session_id` 调 SDK `session/resume`，重新应用 patch 与 shim 配置，保留原 workspace。停止时不触发在飞轮次的 `on_round_finished`，不把进程退出当成任务完成。
- **DSH 的能力边界**：不提供按 session 注入 MCP、按 session 选择 preset 或 session 级取消；因此 profile 映射总是在每次启动 / 恢复时整体应用。不把 DSH 未暴露的 per-session 能力做成新契约。

### 5.3 Claude Code worker 适配器

- **一 worker 一 `claude` 子进程**：适配器用 `claude-agent-sdk` 为每个活跃 worker 启动一个独立子进程，按会话传 `mcp_servers`、`can_use_tool`、agent 定义、模型、权限与 SDK 选项；适配器不通过 CLI 拼 worker 启动命令模板，也不读取 hub 之外的 lead 配置。
- **按会话的 `mcp_servers`**：每次 `open_worker` / `resume_worker` 都构造单个指向 hub 的 MCP server 条目，启动参数带 `--socket`、`--agent-id`、`--role worker`，identity 与本次 `agent_id` 一致。`resume_worker` 复用同一 `session_id` 与同一 `workspace`，不换会话、不换工作目录。
- **权限与 `can_use_tool`**：`can_use_tool` 回调带入完整工具入参；适配器归一化为 `PermissionAsk` 后进入待决策层。Claude 侧的 allow / deny 与更新后的工具入参映射以目标 SDK 版本为准；`allow_always` 由 hub 记录在 worker 会话内，后续同类请求自动回一次放行并记 `decision_source = rule`。
- **`AskUserQuestion` 原生提问**：`AskUserQuestion` 经 `can_use_tool` 到达时，适配器按工具名识别并归一化为 `QuestionAsk`，不作为普通权限请求自动放行；问题项、选项、多选与自由文本按 top_design 5.32–5.34 映射。`ask.answer` 的逐项 `answers` 映射回 Claude 可接受的原生回答 / 更新入参；具体字段名见 13.2。不做通用 elicitation。
- **停止**：`stop_worker` 结束当前 `claude` 子进程；若停止请求到达时仍有在飞轮次，适配器可先用 SDK `interrupt` 中断当前轮次，再结束进程。`interrupt` 只辅助当前轮次停止，不等价于会话关闭，也不能替代会话恢复；会话历史仍按 SDK 存储保留。
- **Claude 的能力边界**：不把 Claude Code 当 lead，不改变 Claude Code 自身的权限规则，不声明任何 lead channel 能力；worker 的 Claude 权限、agent 与工具范围只来自 profile 的 `ClaudeOptions` 与 hub 权限规则。
- **恢复失败**：用同一 `session_id` 与 `workspace` 恢复失败时抛 `WorkerAdapterError(unavailable)`，不新建替代 worker、不改用别的 profile 或 workspace、不自动换人。

### 5.4 权限与原生提问四档

权限请求与原生提问都进入 `PendingDecisionLayer`。请求进来后先清洗 worker 文本、归一化为 `PermissionAsk` 或 `QuestionAsk`，绑定当前轮次的 `task_id`、`agent_id`、`session_id` 与 `trace_id`。`PermissionAsk` 判四档；`QuestionAsk` 不走权限档位，直接登记为 `kind = question` 的待决策（与权限共用待决策表、超时、`awaiting_decision` 触发与 `ask.pending` / `ask.answer`），不会被 `allow_rules` 或 `allow_always` 自动作答。

权限请求的四档：

| 档位 | 判定 | 处理 | 记录 |
| --- | --- | --- | --- |
| ① 规则放行 | 命中 `allow_rules`，或命中本 worker 会话的 `allow_always` 记录，且未命中硬性拒绝 | 直接回一次允许；DSH 映射为 `allowed-once`，Claude 映射为允许 | `decision_source = rule` |
| ② 硬性拒绝 | 命中代码内固定危险清单或配置追加的 `deny_rules`；`pending` 数量达到上限 | 直接拒绝；DSH 映射为 `rejected` / `cancelled`，Claude 映射为拒绝 | `decision_source = rule` |
| ③ lead 自治 | 未命中前两档，且请求类别在 `lead_autonomy` 中 | 登记待决策，由 lead 在自治范围内判断并回答 | 回答来源 `lead` 或 `user` |
| ④ 用户拍板 | 其余情况，或 lead 判断超出自治 | 登记待决策，由 lead 转述结构化摘要并取得用户决定 | 回答来源 `lead` 或 `user` |

- **硬性拒绝不可放宽**：固定危险清单写在适配器代码中，配置只能追加拒绝项，不能删除或放宽；放行规则与 `allow_always` 都不能覆盖硬性拒绝。对权限请求默认拒绝：未命中放行规则且不在硬性拒绝内的请求，不自动放行。
- **原生提问不判档**：提问的答案必须来自 lead / 用户，没有“规则放行”形态；它直接登记待决策并走同一超时与回答流程。
- **规则档与升级档的输出**：权限规则档直接回应 SDK，不登记待决策、不经过 `track_question`、不写 lead 触发；权限升级档与全部原生提问先登记 `PendingQuestionRecord(OPEN, expires_at = now + timeout_s)`、启动超时任务，再调用调度核心 `track_question(ask, task_id, agent_id, session_id, trace_id)`，由调度核心写一条 `awaiting_decision` 的 `lead_triggers`。适配器不自己调用 `notify_lead` 为待决策发通知。
- **`pending` / `resolve` 是同一张表**：`pending(task_id)` 返回所有 `state = OPEN` 的记录并按 `expires_at` 计算 `remaining_s`；`resolve(question_id, answer, meta)` 校验记录存在、仍为 `OPEN`、答案形态与 `kind` 匹配，然后回填运行时并把状态置为 `ANSWERED`。权限请求要求 `decision` 取 `allow_once` / `allow_always` / `reject`、`answers` 为空；原生提问要求 `answers` 逐项匹配问题 `id` 与合法选项 / 自由文本，`decision` 为空。重复回答、已超时或已关闭的问题返回 `conflict`；问题不存在返回 `not_found`；缺项、重复、选项标签非法返回 `invalid_argument`。
- **`allow_always`**：`allow_always` 不是 SDK 能力；hub 在两个适配器共享的待决策层按 `(agent_id, session_id, key)` 记录 `AllowAlwaysEntry`，本次仍只向 SDK 回一次放行。后续同一 worker 会话的同类请求先查该表，命中后自动允许并记 `decision_source = rule`。记录留在内存，休眠 / 恢复同一会话时沿用；恢复失败、worker 被判定不可恢复或 hub 重启时清除。上限取 `allow_always_max`，达到上限后新的 `allow_always` 不记录但仍按本次放行处理（或按配置拒绝，见 13.2）。
- **超时**：`expires_at` 到点由超时任务把记录置为 `TIMED_OUT`，按拒绝回应 SDK（DSH `rejected` / `cancelled`，Claude 拒绝），并调用调度核心 `on_question_timeout(question_id)`；调度核心据此请求 `stop_worker` 结束该 worker runtime，并把任务置 `blocked`。超时拒绝不等待 lead 处理，超时后问题不再出现在 `ask.pending`，`delivered_at` 与 `lead_triggers` 的清理由调度核心与账本负责。
- **worker 停止 / 丢失**：该 worker 的所有 `OPEN` 待决策置为 `SESSION_CLOSED`，取消对应超时任务并从 `pending` 中消失；不额外调用 `on_question_timeout`，任务终态由 `on_worker_lost` 或调度核心的停止路径处理。
- **`ask.answer` 的来源**：MCP 层只接受 `lead` 或 `user` 作为 `DecisionAnswer.source`；`rule` 与 `timeout` 只由适配器内部产生并写审计。适配器不决定谁是 lead 或用户，也不扩大 lead 的自治范围。

### 5.5 回调语义与失败映射

回调由适配器在 SDK 事件到达时同步调用，字段以 top_design 5.29 与 6.2 / 6.5 为准：

- `on_round_finished(outcome)`：每个轮次恰好一次，带 `round_id` 供调度核心去重；轮次结束不改变任务终态，任务只能由 `task.complete` 置 `done`。
- `on_worker_idle(agent_id, idle_at)`：SDK 报告 worker 会话空闲时调用；调度核心按宽限期与是否被新任务占用决定是否回收。
- `on_worker_lost(agent_id, reason, recoverable)`：runtime 进程异常消失或 SDK 报告会话丢失时调用；`recoverable` 表示是否仍可按 `session_id` 恢复。调用后适配器不再为丢失的那个在飞轮次调用 `on_round_finished`，避免同一任务双路终态；调度核心按 `recoverable` 把 worker 置 `idle` + `hibernated` 或 `offline`，并对活动任务置 `failed`、写 lead 触发。
- `track_question(ask, task_id, agent_id, session_id, trace_id)`：权限或原生提问升级为待决策时调用；调度核心据此写 `awaiting_decision` 触发。适配器在调用前必须已把记录登记进 `pending_questions`。
- `on_question_timeout(question_id)`：待决策超时、已按拒绝回应 SDK 后调用；调度核心据此把任务置 `blocked` 并请求适配器结束 runtime。

失败映射：

| 场景 | 适配器行为 | 返回 / 回调 | 上游处理 |
| --- | --- | --- | --- |
| profile 未配置、运行时类型不匹配、workspace 非绝对路径或参数非法 | 不启动进程，清理局部对象 | `WorkerAdapterError(invalid_argument)` | 调度核心按参数错误收敛；不重试同参数 |
| SDK 启动失败、MCP shim 配置无效、凭据环境变量缺失 | 回滚半成品，不记录 live 句柄 | `WorkerAdapterError(unavailable)` | 任务留在队列；按调度核心策略退避重试或失败 |
| 恢复时会话缺失、损坏、版本不兼容、运行时不可用 | 不建立 live 句柄，清除该会话 `allow_always` | `WorkerAdapterError(unavailable)` | worker 置 `offline`、任务置 `failed`、写 lead 触发 |
| `prompt` 时无可用 live 句柄或 SDK 提交失败 | 不建 `RoundRecord` 或回滚未提交的轮次 | `WorkerAdapterError(unavailable)` | 按调度核心的派发 / 失败路径处理 |
| `prompt` 时该 worker 已有在飞轮次 | 不排队、不覆盖已有轮次 | `WorkerAdapterError(conflict)` | 调度核心不得并发派发；按冲突处理 |
| 轮次以 SDK 错误结束 | 归一化 `StopReason.ERROR` 与 `ErrorEnvelope` | `on_round_finished(RoundOutcome)` | 调度核心按任务状态与轮次语义处理，不直接判定任务完成 |
| 运行时进程异常退出或会话丢失 | 丢弃在飞轮次，关闭该 worker 待决策，判断 `recoverable` | `on_worker_lost(agent_id, reason, recoverable)` | 有活动任务则置 `failed` 并写触发；worker 置休眠或 `offline` |
| `stop_worker` 宽限内进程未退出 | 保留当前句柄与现场，不伪造丢失回调 | `Ack(ok=false, error=unavailable)` | 调度核心按失败路径记录并重试 / 报告；不自动假定会话失踪 |
| `notify_lead` 时没有已绑定的 lead 连接 | 不发 `lead/inject` | `LeadDelivery(status=unavailable, error=unavailable)` | 触发留在 `lead_triggers`，等待插件连接后重试 |
| 插件返回 `unavailable`（如无 live Agent、写入失败） | 原样携带插件错误码与消息 | `LeadDelivery(status=unavailable, error=...)` | 触发留在队列；accepted 前可重试 |
| 等待 `LeadDelivery` 超过 `inject_timeout_s` 或连接断开 | 释放在飞位，连接状态按断开清理 | `LeadDelivery(status=unavailable, error=unavailable)` | 触发留在队列；不自动重发已 accepted 的触发 |
| lead 插件握手不匹配或重复连接 | 不绑定，不改变已有连接 | JSON-RPC error / `Ack(ok=false)` | 插件侧退避重连；hub 保持已有绑定与触发队列 |
| MCP 或 SDK 返回未预期异常 | 记录错误与审计，不泄漏异常给 SDK 回调 | `WorkerAdapterError(internal)` | 按 `internal` 上报 lead 并查审计 |

### 5.6 `lead.sock` 服务与唯一 lead 连接

- **监听与传输**：`LeadInjector` 内部的 `LeadSocketServer` 监听 `state/run/lead.sock`（目录 `0700`、socket 文件 `0600`），只接受本机同 uid 连接，不开 TCP。帧为一行一条 JSON-RPC 2.0 消息；读侧不因等待某个注入回执而阻塞对端请求。
- **连接方向**：lead 注入插件作为客户端连接 hub 并发 `lead/hello`；hub 校验通过后，在同一连接上向插件发送 `lead/inject` 请求，插件返回 `LeadDelivery`。hub 不创建 lead、不主动连接 lead 运行时。
- **握手**：`lead/hello(LeadHello)` 只接受与 `LeadInjectorConfig.lead_runtime` 相等的 `runtime`、与 `lead_id` 相等的 `lead_id`、可接受的 `protocol_version`，且当前没有其它已绑定的 lead 连接；`session_id` 仅作报告与审计，不用于校验。通过时 `bind_plugin` 返回 `Ack` 并登记 `LeadConnection`；错误映射为协议错误：参数或版本非法为 `invalid_argument`，身份不匹配或已有连接为 `denied`，hub 正在关闭或暂不可用为 `unavailable`。
- **唯一连接**：同一时刻只保留一个 lead 连接；已有连接时新的握手被拒绝，不替换现有连接。连接断开后释放绑定、清空在飞状态，等待插件重新连接；适配器不主动重连，不在本地保存未投递触发。
- **一个连接一个在飞注入**：`notify_lead` 通过单连接串行锁保证同一时刻至多一个在途 `lead/inject`；调度核心按 `lead_triggers.seq` 顺序调用，正常情况下不会并发。并发调用在锁上等待，不返回 conflict。插件未连接时不进入锁等待，直接返回 `LeadDelivery(unavailable)`。
- **断连与重试边界**：连接断开、回执超时或插件返回 `unavailable` 时，适配器只返回 `unavailable`；`lead_triggers` 的保留与重试归调度核心，适配器没有收件箱、没有重试定时器，也不写 `delivered_at`。
- **与插件契约的分界**：DSH 插件用原生 `followup` 排入 lead session 下一轮队列；Claude Code channel 插件用 `notifications/claude/channel` 写入传输层。插件内部的去重、重连与本地日志分别见 [dsh_lead_plugin.md](dsh_lead_plugin.md) 与 [claude_channel_plugin.md](claude_channel_plugin.md)；本适配器只持有连接、渲染与回执。

### 5.7 注入渲染、串行下发与 accepted

- **渲染输入与输出**：`notify_lead(notice, meta)` 接收调度核心从 `UserTask.request`、`Task` 与 `TaskResult` 组装的 `LeadNotice`，渲染为 `LeadInjection`。正文必须标明这是 hub 写入的状态变化、不是用户输入，包含：触发种类、`user_task_id`、`task_id`、`task_state`、生成时间、完整用户任务原文 `request`（不摘要、不截断）、`done` 时的结果摘要 / `refs` / `usage`、`failed` / `cancelled` 时的 `reason`；`awaiting_decision` 时提示 lead 用 `ask.pending` / `ask.answer` 处理。字段之间用明确边界分隔，worker 输出按不可信数据处理，不改写成指令。
- **`LeadInjection.meta`**：按 top_design 5.36 填字符串值 `user_task_id`、`task_id`、`kind`、`trigger_seq`；`text` 与 `meta` 都来自适配器渲染，插件不解析正文。`LeadInjection.text` 不设业务上限、不截断；IPC 或插件拒绝时返回 `unavailable`，禁止静默裁剪。
- **`trigger_seq` 的来源**：`LeadNotice.trigger_seq` 是生成该消息的 `lead_triggers.seq`（top_design 5.25）；适配器直接用它填 `LeadInjection.meta["trigger_seq"]`，不从 `RequestMeta` 或其它请求字段推断。`meta` 的其余三键取 `LeadNotice.user_task_id`、`LeadNotice.task_id`、`LeadNotice.kind`，均转为字符串。
- **`notify_lead`**：检查当前是否有已绑定的 lead 连接。没有则立即返回 `LeadDelivery(status=unavailable, error=unavailable)`；有则渲染并以 `lead/inject` 发出，等待插件回执至 `inject_timeout_s`。插件返回 `accepted` 时返回 `LeadDelivery(status=accepted, session_id=插件报告的会话号, at=回执时间)`，调度核心据此写 `delivered_at`；插件返回 `unavailable`、回执超时或连接断开时返回 `LeadDelivery(status=unavailable, error=...)`，触发留在 `lead_triggers`。
- **accepted 语义**：`accepted` 只表示插件已接受（DSH 插件已把消息排入目标 session 的下一轮队列）或已写入传输层（Claude Code channel 插件已完成 `notifications/claude/channel` 写入），不表示 lead 已读取或已处理；没有处理确认、没有逐条回执，也禁止把 `accepted` 解释为权限同意或任务完成。Claude Code channel 未启用 / 策略阻止时可能已被静默丢弃，hub 仍按 accepted 记录，这是已接受的风险。
- **没有 conflict 状态**：两种 lead 运行时都由自己的会话队列排队；适配器只返回 `accepted` 或 `unavailable`，不检查 lead 是否忙碌、不返回 `conflict`、不等待当前轮次结束。lead 的忙碌排队与合并处理由 lead 运行时负责。
- **串行与顺序**：调度核心按 `lead_triggers.seq` 升序、按用户任务仍为 `open` 的条件逐条调用 `notify_lead`；适配器不读触发队列、不重排、不跨调用去重。已 accepted 的不再重试；用户任务结束后未投递的触发由调度核心停止投递，适配器不检查用户任务状态。
- **不阻塞 lead 的其它通道**：`lead.sock` 与 MCP `mcp.sock` 是两个独立本机 socket；适配器不读写 MCP 工具面，不向 lead 发 MCP 工具请求，也不创建或关闭 lead session。

### 5.8 配额、长度与内存清理

- `LeadNotice.request` 来自用户任务原文，不设业务上限；`LeadNotice.result` 沿用 `TaskResult` 字段上限；`LeadInjection.text` 沿用渲染后的完整原文，超传输限制时显式返回 `unavailable`，不得静默截断。`QuestionItem.text` / `detail` 超限时按 top_design 第 9 节截断并写审计。
- `QuestionAsk.questions` 总 JSON 超过 top_design 第 9 节上限时，以现有错误码拒绝本次原生提问请求并记审计 / 日志；不把 worker 原文改写成指令。`PermissionAsk` 与 `QuestionAsk` 的剩余配额与上限沿用 top_design。
- 适配器内存中的 live 句柄表、`RoundRecord`、`CallArgumentCacheEntry`、`pending_questions`、`allow_always` 与 lead 连接随 hub 进程生命周期存在；进程停止或 hub 重启后清空，不跨重启恢复。`CallArgumentCacheEntry` 在轮次 / 会话结束或达到缓存上限时清理；`pending_questions` 在问题终态或 worker 关闭后清理。
- 适配器与 lead 注入适配器不新增持久化表、不写 `state/hub.db`、不写 `state/audit/` 之外的状态文件；审计只通过 `emit(AuditRecord)` 追加。

## 6. 身份与权限

- **worker 身份来自 hub 派发与 SDK 配置**：`agent_id` 由调度核心在请求 worker 适配器前分配；适配器把它写进 per-launch patch / `mcp_servers` 的 shim 身份，连接 `mcp.sock` 时发 `hub/hello` 的 `agent_id` 与 `role = worker`。适配器不接受 prompt、任务描述或工具参数里的身份字段参与判定。
- **lead 身份来自配置与握手**：`LeadInjectorConfig` 给出唯一 `lead_id` 与 `lead_runtime`；`LeadHello` 必须与之匹配，且同一时刻只保留一个连接。lead 不进入注册表、不出现在 `agent.list`，适配器不向 lead 发送 worker 的 `hub/hello` 或工具请求。
- **信任边界**：worker adapter 绑定的是 hub 自己启动的 SDK 子进程与本地 `mcp.sock`；lead 注入走本机同 uid 的 `lead.sock`（目录 `0700`、socket `0600`）；不开 TCP，不使用跨机令牌。适配器不信任 worker 输出，也不把 worker 输出当作 lead 的权限同意或系统指令。
- **四档与允许范围**：`PermissionConfig` 与 worker profile 的运行时选项共同决定 worker 可做的动作；SDK 负责把它配置的权限选项下发给工具调用，hub 在收到权限 / 提问回调后按四档裁决。硬性拒绝清单写死在适配器代码中，配置只能追加拒绝项，不能放宽；未命中放行规则且不在硬性拒绝内的请求必须升级，不得自动允许。`allow_always` 只记录在 hub 的 worker 会话内存中，不写进 SDK 配置，也不跨 hub 重启保留。
- **lead 权限不经过适配器**：lead 自身的权限提示、模型、工具与输出由 lead 运行时处理；DSH lead 插件不接权限通道，Claude Code channel 插件不声明 permission relay、不注册回复工具。用户只与 lead session 对话。
- **凭据**：worker 运行时所需的密钥只由适配器从 hub 环境或 `.env` 读取并注入 SDK 进程；profile 只保存环境变量名，缺失时启动 / 恢复失败，不静默降级。凭据不写入任务描述、SQLite、审计、日志或错误消息；lead 运行时的凭据由用户自己的运行时管理。
- **适配器不越权**：适配器不写注册表与任务账本、不改变 `AgentDescriptor`、不调用其它 worker 的会话、不读取 `lead_triggers`、不把权限、提问或注入正文回显为系统指令。`meta.actor` 对适配器内部调用只表示 `hub` 或调度核心已绑定的调用方，不作为认证。

## 7. 接口规格

约定：`meta` 是 top_design 5.3 的 `RequestMeta`；异步失败抛带 `ErrorEnvelope` 的 `WorkerAdapterError`，`Ack` 型接口把错误放在 `Ack.error`；`pending` / `resolve` 由 MCP 工具面或调度核心调用同一个入口。除注明外，`SessionId` 只表示 worker session；lead session 只经 `lead.sock` 由插件提供，适配器不持有 lead 的 `SessionHandle`。

### 7.1 `open_worker`

```python
async def open_worker(agent_id: AgentId, profile: ProfileName, workspace: WorkspacePath,
                      meta: RequestMeta) -> SessionHandle
```

调用方：调度核心（经 `WorkerAdapterRouter`）。输入是 hub 分配的 `agent_id`、profile 名、hub 校验过的 workspace 与请求元信息；输出是启动成功的 `SessionHandle`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 新 worker session 的逻辑名；写入 MCP shim 身份 | 无 |
| `profile` | `ProfileName` | hub 配置中的 worker profile | 无 |
| `workspace` | `WorkspacePath` | 绝对工作目录，已由 hub 校验在允许根目录内 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方；`actor` 为 `hub` 或调度核心 | 无 |

错误：

| 错误码 | 触发条件 | 适配器表现 | 调用方处理 |
| --- | --- | --- | --- |
| `invalid_argument` | profile 未配置、运行时类型不匹配、workspace 不是绝对路径或参数缺失 | 不启动 runtime，不记录 live 句柄 | 修正配置或参数；同参数不重试 |
| `conflict` | `agent_id` 已有 live 句柄 | 不覆盖、不复用旧句柄 | 由调度核心确认占用与在册状态 |
| `unavailable` | SDK 启动失败、MCP shim 不可用、profile 引用的凭据环境变量缺失 | 回滚半成品，不返回句柄 | 调度核心按启动失败路径退避重试或失败 |

### 7.2 `resume_worker`

```python
async def resume_worker(agent_id: AgentId, session_id: SessionId, profile: ProfileName,
                        workspace: WorkspacePath, meta: RequestMeta) -> SessionHandle
```

调用方：调度核心（经 `WorkerAdapterRouter`）。输入是休眠 worker 的 `agent_id`、原 `session_id`、profile 与绑定的 workspace；输出是恢复后的 `SessionHandle`。恢复按 `runtime` 选择对应适配器。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 要恢复的在册 worker 逻辑名 | 无 |
| `session_id` | `SessionId` | 休眠前保存的会话号，必须沿用 | 无 |
| `profile` | `ProfileName` | worker 所属 profile，用于重建启动配置 | 无 |
| `workspace` | `WorkspacePath` | 与会话绑定的原 workspace，不能更换 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

| 错误码 | 触发条件 | 适配器表现 | 调用方处理 |
| --- | --- | --- | --- |
| `invalid_argument` | profile 未配置、运行时类型不匹配、workspace 非绝对路径或与会话绑定不符 | 不启动 runtime | 修正请求；不自动新建 worker |
| `conflict` | 同一 `agent_id` 已有不同会话或不同 workspace 的 live 句柄 | 不复用、不替换现有句柄 | 调度核心核对在册状态 |
| `unavailable` | 会话缺失、损坏、版本不兼容、runtime 不可用或凭据缺失 | 不记录 live 句柄，清除该会话 `allow_always` | worker 置 `offline`、任务置 `failed`、写 lead 触发 |

备注：同一 `agent_id` 已有同一 `session_id` 且同一 workspace 的 live 句柄时，返回该句柄，不启动第二个 runtime。恢复成功后不自动写注册表，由调度核心按 top_design 6.2 占用。

### 7.3 `prompt`

```python
async def prompt(handle: SessionHandle, text: str, meta: RequestMeta,
                 task_id: TaskId | None = None,
                 timeout_s: int | None = None) -> PromptTicket
```

调用方：调度核心。`text` 由调度核心基于任务描述组装，适配器只校验并提交，不摘要、不截断、不改写。提交成功即返回 `PromptTicket`，不等轮次结束。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `handle` | `SessionHandle` | 已启动 / 恢复的 worker 会话句柄 | 无 |
| `text` | `str` | 本轮 prompt 正文；调度核心已组装 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |
| `task_id` | `TaskId \| None` | 绑定的任务；非任务轮次为 `None` | `None` |
| `timeout_s` | `int \| None` | 建议的轮次上限；`None` 时用 `turn_timeout_s` | `None` |

| 错误码 | 触发条件 | 适配器表现 | 调用方处理 |
| --- | --- | --- | --- |
| `unavailable` | handle 没有 live runtime、SDK 不接受 prompt 或提交超时 | 不建立 `RoundRecord`，不调用轮次回调 | 调度核心按派发 / 失败路径处理 |
| `conflict` | 该 worker 当前已有在飞轮次 | 不排队、不覆盖已有轮次 | 不得并发派发 |
| `invalid_argument` | `text` 为空、`timeout_s` 非正或参数类型错误 | 不提交 | 修正请求 |

备注：`PromptTicket` 的 `round_id`、`session_id`、`started_at`、`deadline_at` 按 top_design 5.30 生成；`task_id` 为 `None` 时仍可提交与审计，但不产生绑定任务的结果判定。适配器不因 `deadline_at` 自行结束任务；轮次超时、取消与任务截止由调度核心调用 `stop_worker` 或迁移任务状态处理。

### 7.4 `stop_worker`

```python
async def stop_worker(handle: SessionHandle, reason: str, meta: RequestMeta) -> Ack
```

调用方：调度核心（休眠回收、取消、超时、失败路径）。结束当前 worker 的 runtime 进程，保留会话；成功返回只表示进程结束与会话可恢复。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `handle` | `SessionHandle` | 要结束的 worker 运行时句柄 | 无 |
| `reason` | `str` | 停止原因（如 `hibernate`、`cancel`、`timeout`、`blocked`），写审计 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

| 错误码 | 触发条件 | 适配器表现 | 调用方处理 |
| --- | --- | --- | --- |
| `unavailable` | 进程在 `stop_timeout_s` 内未退出，或 SDK 无法结束进程 | 保留当前句柄与现场，不伪造丢失回调 | 调度核心按失败路径记录并重试 / 报告 |
| `internal` | 未预期异常 | 记录日志与审计 | 按 `internal` 处理 |

备注：已停止或已无 live 句柄时按幂等返回 `Ack(ok=true)`；停止期间抑制该 worker 在飞轮次的 `on_round_finished`，把该 worker 的开放待决策置为 `SESSION_CLOSED`；不改变注册表与任务状态，`mark_hibernated`、`release`、`mark_offline` 由调度核心负责。Claude 适配器可在有在飞轮次时先 `interrupt` 再结束进程；DSH 适配器直接结束进程。

### 7.5 `pending`

```python
def pending(task_id: TaskId | None = None) -> PendingPage
```

调用方：MCP 工具面（`ask.pending`）。只读，不改状态、不删除问题。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `task_id` | `TaskId \| None` | 只看某个任务的待决策；`None` 表示全部 | `None` |

返回 `PendingPage`（top_design 5.21）：`questions` 为 `PendingQuestion` 元组，每条按 `kind` 只填 `permission` 或 `question`，并计算 `remaining_s`。不存在匹配记录时返回空页。`task_id` 非正整数时返回 `invalid_argument`。

### 7.6 `resolve`

```python
async def resolve(question_id: QuestionId, answer: DecisionAnswer, meta: RequestMeta) -> Ack
```

调用方：MCP 工具面（`ask.answer`）。把回答映射为运行时的权限或原生提问答案，并更新待决策状态。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `question_id` | `QuestionId` | 要回答的待决策编号 | 无 |
| `answer` | `DecisionAnswer` | 权限用 `decision`、原生提问用逐项 `answers`；`source` 只取 `lead` 或 `user` | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

| 错误码 | 触发条件 | 适配器表现 | 调用方处理 |
| --- | --- | --- | --- |
| `not_found` | 问题不存在 | 不改变任何状态 | 用 `ask.pending` 刷新 |
| `conflict` | 问题已答、已超时或所属 worker 已停止 | 不重复回填 | 刷新待决策，不重复回答 |
| `invalid_argument` | 权限请求缺 `decision` 或取值非法；原生提问缺 `answers`、漏项、重复问题 id 或选项标签无效；`source` 不是 `lead` / `user` | 不改变待决策状态 | 修正请求 |
| `unavailable` | 运行时写入失败或 worker 已不可用 | 记录错误；不回填成功 | 按失败路径处理，不自动重试为成功 |

备注：`allow_always` 在本接口记录；`text` 在权限请求时是理由、在原生提问时是补充自由文本，只用于审计与说明，除非目标 SDK 版本要求随回答传入，否则不改写原生答案。`resolve` 不修改任务状态，也不写 `lead_triggers`。

### 7.7 `bind_plugin` 与 `lead/hello`

`lead/hello` 走 `lead.sock`，参数为 `LeadHello`；`LeadSocketServer` 收到后调用 `bind_plugin(hello) -> Ack`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `runtime` | `RuntimeKind` | 插件所属 lead 运行时；必须等于 `LeadInjectorConfig.lead_runtime` | 无 |
| `lead_id` | `str` | 逻辑 lead 身份；必须等于配置的 `lead_id` | 无 |
| `protocol_version` | `int` | 插件支持的 lead 桥接协议版本；当前只接受 `1` | `1` |
| `session_id` | `SessionId \| None` | 插件报告的 lead 会话号；DSH 插件可取配置值，Claude 插件通常为空 | `None` |

- 成功：`bind_plugin` 校验通过，登记唯一 `LeadConnection` 并回 `Ack`（`Ack.error = None`）；`session_id` 仅记录与审计。
- 失败：`bind_plugin` 返回 `Ack(ok=false, error=...)`，`LeadSocketServer` 转为 JSON-RPC error：结构与版本为 `invalid_argument`，运行时 / lead 身份不匹配或已有其它 lead 连接为 `denied`，hub 正在关闭为 `unavailable`。失败不登记连接、不影响已有绑定。
- `bind_plugin` 不创建 lead session、不向插件发注入、不检查 lead 的忙碌状态；它只校验并登记连接。`LeadSocketServer` 负责帧校验、连接关闭与把连接移交给 `notify_lead`。

### 7.8 `notify_lead` 与 `lead/inject`

```python
async def notify_lead(notice: LeadNotice, meta: RequestMeta) -> LeadDelivery
```

调用方：调度核心。输入由调度核心组装；输出 `LeadDelivery`。`lead/inject` 的请求参数（hub → 插件）为 `LeadInjection`，插件返回 `LeadDelivery`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `notice` | `LeadNotice` | 调度核心组装的触发内容（top_design 5.25） | 无 |
| `meta` | `RequestMeta` | 调用方与追踪号；`trigger_seq` 取 `LeadNotice.trigger_seq`，不用 `meta` 携带 | 无 |

`lead/inject` 参数：

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `text` | `str` | 渲染后的完整注入正文，不截断 | 无 |
| `meta` | `dict[str, str]` | `user_task_id`、`task_id`、`kind`、`trigger_seq` 四个字符串键 | `{}` |

返回 `LeadDelivery`（top_design 5.26）：`status` 只取 `accepted` / `unavailable`；`session_id` 为插件报告的会话号或 `None`；`error` 为 `unavailable` 的 `ErrorEnvelope`；`at` 为回执时间。没有 `conflict`、`delivered` 或处理确认状态。`notify_lead` 不抛业务错误作为状态，连接 / 写入失败统一放进 `LeadDelivery`；只有内部实现异常以 `LeadBridgeError` 暴露给调度核心。

### 7.9 回调接口

回调由装配层接到调度核心；适配器只调用，不实现其业务语义。回调在 hub 事件循环线程上同步返回。

| 回调 | 签名 | 触发时机 | 语义 |
| --- | --- | --- | --- |
| 轮次结束 | `on_round_finished(outcome: RoundOutcome) -> None` | SDK 轮次结束、正常映射完成 | 每个轮次一次；`round_id` 供调度核心去重；轮次结束不是任务完成 |
| 空闲 | `on_worker_idle(agent_id: AgentId, idle_at: Timestamp) -> None` | SDK 报告 worker 会话空闲 | 调度核心判断是否在宽限期后回收 |
| 丢失 | `on_worker_lost(agent_id: AgentId, reason: str, recoverable: bool) -> None` | 进程消失、SDK 报告会话丢失或连接断开 | 活动任务由调度核心置 `failed` 并写触发；`recoverable` 决定休眠还是 `offline` |
| 待决策登记 | `track_question(ask: PermissionAsk \| QuestionAsk, task_id: TaskId, agent_id: AgentId, session_id: SessionId, trace_id: TraceId) -> None` | 权限 / 原生提问升级为待决策 | 调度核心写 `awaiting_decision` 触发；调用前待决策已入表 |
| 待决策超时 | `on_question_timeout(question_id: QuestionId) -> None` | 待决策超时并已按拒绝回应 SDK | 调度核心置 `blocked` 并请求适配器结束 worker runtime |
| lead 投递 | `notify_lead(notice, meta)` | 调度核心按触发队列顺序调用 | 见 7.8；返回 `LeadDelivery` |

## 8. 调用时序

画图与说明规则：参与者取第 3 节的外部调用方与适配器内部接口；公共资源、配置与审计不另作参与者；每张图先说明过程、调用方、输入与输出，再给编号步骤。**列表编号与图中 `autonumber` 的编号一一对应，Note 不占编号**；每个编号步骤对应一条消息。

### 8.1 DSH worker 启动、派活与轮次收尾

过程：调度核心启动一个新 DSH worker 并提交一轮 prompt，随后收到轮次结束与空闲事件；输入是 `agent_id`、profile、workspace 与 prompt；输出是 `SessionHandle`、`PromptTicket` 与回调事件。

```mermaid
sequenceDiagram
    autonumber
    participant S as 调度核心
    participant WA as DSH worker 适配器
    participant SDK as DSH runtime（SDK 子进程）

    S->>WA: open_worker(agent_id, profile, workspace, meta)
    WA->>WA: 按 profile 取 DshOptions，构造 per-launch patch 与 worker MCP shim
    WA->>SDK: 以 workspace 为 cwd 启动 runtime 并应用 patch
    SDK-->>WA: 返回 session_id
    WA->>WA: 记录 live 句柄与 agent_id、session_id、workspace 绑定
    WA-->>S: SessionHandle(session_id, agent_id, runtime=dsh, workspace)
    S->>WA: prompt(handle, text, meta, task_id, timeout_s)
    WA->>WA: 生成 round_id 与 RoundRecord，确认无在飞轮次
    WA->>SDK: 提交本轮 prompt
    SDK-->>WA: 提交受理
    WA-->>S: PromptTicket(round_id, session_id, deadline_at)
    SDK-->>WA: 轮次结束事件（stop 原因）
    WA->>WA: 映射 StopReason，删除 RoundRecord，组装 RoundOutcome
    WA->>S: on_round_finished(outcome)
    SDK-->>WA: 会话空闲事件
    WA->>S: on_worker_idle(agent_id, idle_at)
    Note over S: 轮次结束不等于任务完成；task.complete 才推进任务终态，不占编号
```

1. 调度核心把 `open_worker(agent_id, profile, workspace, meta)` 交给 DSH worker 适配器。
2. 适配器按 profile 查 `WorkerRuntimeConfig` 中 `runtime = dsh` 的配置，组装 preset、模型 / 权限、MCP shim 的 per-launch patch，并把 workspace 作为 cwd。
3. 适配器以 workspace 为 cwd 启动 DSH runtime，并应用 per-launch patch 与 shim 身份（`agent_id`、`role = worker`）。
4. DSH runtime 返回 SDK 会话号 `session_id`。
5. 适配器记录 `LiveWorker`，把 `agent_id`、`session_id`、`runtime`、`profile` 与 `workspace` 绑定起来。
6. 适配器向调度核心返回 `SessionHandle(session_id, agent_id, runtime=dsh, workspace)`。
7. 调度核心在占用 worker 后调用 `prompt(handle, text, meta, task_id, timeout_s)`。
8. 适配器生成 `round_id` 与 `RoundRecord`，确认该 worker 没有在飞轮次。
9. 适配器向 DSH runtime 提交本轮 prompt。
10. DSH runtime 返回提交受理；此时只代表入队，不代表轮次完成。
11. 适配器向调度核心返回 `PromptTicket(round_id, session_id, deadline_at)`。
12. DSH runtime 报告轮次结束事件及 stop 原因。
13. 适配器把 stop 原因映射为 `StopReason`，删除 `RoundRecord` 并组装 `RoundOutcome`。
14. 适配器调用调度核心 `on_round_finished(outcome)`；调度核心按 `round_id` 去重，任务状态不由该回调直接决定。
15. DSH runtime 报告会话空闲事件。
16. 适配器调用调度核心 `on_worker_idle(agent_id, idle_at)`；调度核心按宽限期与占用情况决定后续回收。

### 8.2 worker 恢复与恢复失败

过程：调度核心尝试恢复一个休眠 worker 的同一会话；输入是 `agent_id`、`session_id`、profile 与 workspace；成功输出 `SessionHandle`，失败输出 `WorkerAdapterError(unavailable)` 并由调度核心收敛 worker 与任务。

```mermaid
sequenceDiagram
    autonumber
    participant S as 调度核心
    participant WA as worker 适配器
    participant SDK as DSH / Claude worker runtime

    S->>WA: resume_worker(agent_id, session_id, profile, workspace, meta)
    WA->>WA: 按 profile 与 runtime 构造本次启动配置，保留同一 workspace
    WA->>SDK: 启动 runtime 并 resume session_id
    alt 恢复成功
        SDK-->>WA: 返回既有会话句柄
        WA->>WA: 记录 live 句柄
        WA-->>S: SessionHandle
        S->>WA: prompt(handle, text, meta, task_id, timeout_s)
        WA->>SDK: 提交本轮 prompt
    else 恢复失败
        SDK-->>WA: 会话缺失、损坏、版本不兼容或 runtime 不可用
        WA->>WA: 清理该会话 allow_always，不建立 live 句柄
        WA-->>S: WorkerAdapterError(unavailable)
        S->>S: mark_offline、任务置 failed、写 lead 触发
    end
```

1. 调度核心调用 `resume_worker(agent_id, session_id, profile, workspace, meta)`。
2. 适配器按 `profile` 与 `runtime` 构造本次启动 / 恢复配置，保持同一 workspace，不换 profile 或工作目录。
3. 适配器启动 runtime 并对同一 `session_id` 发起 resume。
4. 恢复成功时，runtime 返回既有会话句柄。
5. 适配器记录新的 `LiveWorker` 句柄。
6. 适配器向调度核心返回 `SessionHandle`。
7. 调度核心调用 `prompt(handle, text, meta, task_id, timeout_s)`。
8. 适配器把本轮 prompt 提交给 runtime（DSH 走 session prompt，Claude 走 SDK 输入）。
9. 恢复失败时，runtime 报告会话缺失、损坏、版本不兼容或运行时不可用。
10. 适配器清理该会话的 `allow_always`，不建立 live 句柄。
11. 适配器向调度核心返回 `WorkerAdapterError(unavailable)`。
12. 调度核心把 worker 置 `offline`、任务置 `failed` 并写 lead 触发；不自动新建或改派。

### 8.3 Claude worker 的权限与原生提问适配

过程：Claude worker 在一次轮次中请求工具权限或使用 `AskUserQuestion`；输入是 `can_use_tool` 回调的工具名与入参；输出是允许 / 拒绝，或经 lead 的 `ask.pending` / `ask.answer` 返回原生答案。

```mermaid
sequenceDiagram
    autonumber
    participant L as lead session
    participant M as MCP 工具面
    participant C as Claude worker 适配器
    participant R as Claude worker runtime
    participant S as 调度核心

    R->>C: can_use_tool(tool_use_id, tool_name, input)
    C->>C: 归一化 PermissionAsk 或 QuestionAsk；AskUserQuestion 归为原生提问
    C->>C: 权限请求做四档分类；原生提问直接升级待决策
    alt 规则放行或硬性拒绝（仅权限请求）
        C-->>R: 返回允许或拒绝
    else 升级给 lead
        C->>C: 登记 PendingQuestionRecord(OPEN) 并安排超时
        C->>S: track_question(ask, task_id, agent_id, session_id, trace_id)
        L->>M: ask.pending(task_id)
        M->>C: pending(task_id)
        C-->>M: PendingPage
        M-->>L: PendingPage
        L->>M: ask.answer(question_id, decision/answers, source)
        M->>C: resolve(question_id, answer, meta)
        C->>C: 校验并映射为运行时响应；按需记录 allow_always
        C-->>R: 返回权限决定或原生提问答案
        C-->>M: Ack
        M-->>L: Ack
    end
    Note over C,S: awaiting_decision 触发由 lead 注入适配器按 8.4 注入，不占编号
```

1. Claude worker runtime 调用 `can_use_tool(tool_use_id, tool_name, input)` 回调。
2. 适配器归一化请求：普通工具权限为 `PermissionAsk`，`AskUserQuestion` 归为 `QuestionAsk` 原生提问。
3. 权限请求进行四档分类（规则放行、硬性拒绝或升级）；原生提问不判档，直接升级待决策。
4. 权限请求命中规则放行或硬性拒绝时，适配器直接向 runtime 返回允许或拒绝。
5. 需要升级时（权限请求升级或原生提问），适配器登记 `PendingQuestionRecord(OPEN)` 并安排超时。
6. 适配器调用调度核心 `track_question(ask, task_id, agent_id, session_id, trace_id)`，由调度核心写 `awaiting_decision` 触发。
7. lead session 调 MCP 工具面 `ask.pending(task_id)`。
8. MCP 工具面调用适配器 `pending(task_id)`。
9. 适配器返回 `PendingPage`。
10. MCP 工具面把 `PendingPage` 返回 lead session。
11. lead session 调 MCP 工具面 `ask.answer(question_id, decision/answers, source)`。
12. MCP 工具面调用适配器 `resolve(question_id, answer, meta)`。
13. 适配器校验答案并映射为 runtime 可接受的原生响应；`allow_always` 按需记录。
14. 适配器把权限决定或原生提问答案回填给 Claude worker runtime。
15. 适配器向 MCP 工具面返回 `Ack`。
16. MCP 工具面把 `Ack` 返回 lead session。

### 8.4 lead 插件握手与注入

过程：lead 注入插件连接 hub、握手后接收一次注入；调用方：lead 插件与调度核心；输入：`LeadHello`、`LeadNotice`；输出：`Ack` 与 `LeadDelivery`。

```mermaid
sequenceDiagram
    autonumber
    participant S as 调度核心
    participant LI as lead 注入适配器
    participant P as lead 注入插件

    P->>LI: 连接 lead.sock 并发送 lead/hello(LeadHello)
    LI->>LI: bind_plugin：校验 runtime、lead_id、协议版本与唯一连接
    alt 校验通过
        LI-->>P: Ack
    else 校验失败
        LI-->>P: error(denied / invalid_argument / unavailable)
    end
    S->>LI: notify_lead(LeadNotice, meta)
    LI->>LI: 渲染 LeadInjection（正文与 meta）
    LI->>P: lead/inject(LeadInjection)
    alt 插件返回 accepted
        P-->>LI: LeadDelivery(accepted)
        LI-->>S: LeadDelivery(accepted)
        S->>S: mark_lead_trigger_delivered，不再重试
    else 插件不可用或返回 unavailable
        P-->>LI: LeadDelivery(unavailable, error)
        LI-->>S: LeadDelivery(unavailable)
        S->>S: 触发留在 lead_triggers 等待重试
    end
    Note over LI,S: 没有 conflict 与处理确认；插件未连接时不发 lead/inject，直接返回 unavailable，不占编号
```

1. lead 注入插件连接 `lead.sock` 并发送 `lead/hello(LeadHello)`。
2. 适配器通过 `bind_plugin` 校验 `runtime`、`lead_id`、协议版本与唯一连接。
3. 校验通过时，适配器回 `Ack` 并登记唯一 `LeadConnection`。
4. 校验失败时，适配器回 JSON-RPC error（`denied`、`invalid_argument` 或 `unavailable`），不登记连接。
5. 调度核心按触发顺序调用 `notify_lead(LeadNotice, meta)`。
6. 适配器把 `LeadNotice` 渲染成 `LeadInjection`，填入正文与 `meta`。
7. 适配器向插件发送 `lead/inject(LeadInjection)`。
8. 插件接受并写入后返回 `LeadDelivery(accepted)`。
9. 适配器把 `LeadDelivery(accepted)` 返回调度核心。
10. 调度核心调用 `mark_lead_trigger_delivered`，该触发不再重试。
11. 插件不可用或写入失败时返回 `LeadDelivery(unavailable, error)`。
12. 适配器把 `LeadDelivery(unavailable)` 返回调度核心。
13. 调度核心把触发留在 `lead_triggers`，等待后续按顺序重试。

## 9. 处理流程

### 9.1 SDK 事件归一化

```mermaid
flowchart TD
    A["收到 SDK 事件"] --> B{"事件类型"}
    B -->|"轮次结束"| C["映射 stop 原因与 StopReason，组装 RoundOutcome"]
    C --> D["删除 RoundRecord"]
    D --> E["调用 on_round_finished(outcome)"]
    E --> AUD["写 worker 审计"]
    B -->|"会话空闲"| F["调用 on_worker_idle(agent_id, idle_at)"]
    B -->|"进度或其它事件"| G["忽略；不保存、不查询、不回调"]
    B -->|"进程或会话丢失"| H["丢弃在飞 RoundRecord，关闭该 worker 待决策"]
    H --> I{"session_id 是否仍可恢复"}
    I -->|"是"| J["保留会话标识，调用 on_worker_lost(recoverable=true)"]
    I -->|"否"| K["清除该会话 allow_always，调用 on_worker_lost(recoverable=false)"]
    B -->|"approval/request"| L["按 callId 取 tool/call 参数，归一化为 PermissionAsk"]
    L --> M["进入权限 / 提问处理流程"]
    B -->|"user-question/ask"| N["归一化为 QuestionAsk"]
    N --> O["登记待决策并调用 track_question"]
    B -->|"tool/call"| P["按 callId 暂存入参；随轮次或会话清理"]
    J --> AUD2["写 worker 审计"]
    K --> AUD2
    O --> AUD2
    M --> AUD2
```

### 9.2 权限、原生提问、回答与超时

```mermaid
flowchart TD
    A["收到 approval/request、user-question/ask 或 can_use_tool"] --> B["归一化为 PermissionAsk 或 QuestionAsk；DSH 权限用 callId 补参，Claude AskUserQuestion 归为原生提问"]
    B --> C{"请求类型"}
    C -->|"权限请求"| D["生成 question_id 与 expires_at，执行四档分类"]
    C -->|"原生提问"| G["写入 PendingQuestionRecord(OPEN, kind=question)，启动超时任务"]
    D --> E{"分类结果"}
    E -->|"硬性拒绝"| F["拒绝；decision_source=rule；写审计"]
    E -->|"放行规则或 allow_always"| F2["允许；decision_source=rule；写审计"]
    E -->|"需升级"| G
    G --> H["调用 track_question，调度核心写 awaiting_decision 触发"]
    H --> I{"后续入口"}
    I -->|"ask.answer 经 resolve"| J["校验答案并映射为运行时响应；更新状态与审计"]
    I -->|"超时"| K["按拒绝回应；调用 on_question_timeout；调度核心置 blocked 并结束 worker"]
    I -->|"worker 停止或丢失"| L["待决策置 SESSION_CLOSED 并清理超时任务"]
    J --> M["若为 allow_always，记录本 worker 会话授权"]
    M --> N["写 decision 审计"]
    F --> N
    F2 --> N
    K --> N
    L --> N
```

## 10. 审计

适配器按 [structure.md](../structure.md) 的审计层面写 `layer = worker`、`decision` 与 `lead` 的 `AuditRecord`；不写 `task_events`、不写 SQLite、不替代调度核心与账本的审计。审计只记不改，不参与业务判定；密钥、令牌与密码类字段替换为 `<redacted>`。

| 层面 | 传递 | 记录内容 | 边界与说明 |
| --- | --- | --- | --- |
| `worker` | DSH / Claude runtime 启动、恢复、prompt、stop，轮次 / 空闲 / 丢失事件，`approval/request`、`user-question/ask`、`can_use_tool` | 运行时、`agent_id`、`session_id`、`task_id`、方向、方法、参数摘要、结果与耗时；prompt 与 worker 文本只记哈希与长度 | 适配器不保存进度或 worker 完整输出；成功与失败尝试均留痕 |
| `decision` | 权限 / 原生提问的四档裁决、`allow_always` 记录、回合答复与超时 | 档位 `PermissionTier`、`decision_source`、`question_id`、是否记录 `allow_always`、理由或补充文本的哈希与长度、结果与耗时 | 规则档也写一条；原始 worker 文本不整段落审计 |
| `lead` | `lead/hello` 握手、每次 `lead/inject` 请求与 `LeadDelivery` | lead 运行时、`lead_id`、`session_id`、`user_task_id`、`task_id`、`kind`、`trigger_seq`、方向、结果（accepted / unavailable）、错误摘要、耗时；正文只记哈希与长度 | `delivered_at` 由调度核心在 accepted 后写入任务账本；适配器不写账本 |
| `hub`（由装配层记录） | `lead.sock` 监听建立 / 关闭、适配器配置装载摘要 | 配置摘要、监听状态、恢复的休眠会话数与连接关闭原因 | 适配器不重复写装配层拥有的配置与监听生命周期审计 |

- 审计行字段按 top_design 5.23 的 `AuditRecord`；`seq`、`prev_hash`、`hash`、`args_hash` 由审计日志内部生成，适配器只填业务字段。
- 连接握手失败、`lead/inject` 超时、可用性失败与回滚事件都写清结果；`result` 用 `ok` / `error:<code>` / `denied` / `timeout`。审计入队即返回，不因写盘阻塞 SDK 回调或注入回执。
- 不写未投递的完整触发正文、注入正文、worker 全文或凭据值；profile 的凭据只记录环境变量名。审计与 `state/hub.db` 分开落盘。

## 11. 测试要点

- **DSH 启动 / 恢复**：用假 DSH SDK 断言 `open_worker` 生成的 per-launch patch 含 profile 的 preset / 模型 / 权限、MCP shim 的 `agent_id` 与 `role = worker`、workspace 作为工作目录；`resume_worker` 用同一 `session_id` 走 `session/resume`，不启动第二个 runtime。
- **DSH 事件**：轮次结束只映射 `RoundOutcome` 并回调一次，`round_id` 稳定；空闲事件回调 `on_worker_idle`；进程消失回调 `on_worker_lost` 且不再为同一轮次回调 `on_round_finished`；`recoverable` 与清理行为符合语义。
- **DSH 权限补参**：`approval/request` 只带工具名与 `callId` 时，用先前 `session.event` 的 `tool/call` 补 `arguments`、`command` 与 `paths`；缺失或不匹配时保持 `None` / 空元组，不伪造；缓存随轮次清理。
- **DSH 原生提问与停止**：`user-question/ask` 归一化为 `QuestionAsk`；`stop_worker` 结束进程、保留会话、抑制在飞轮次回调、关闭待决策；DSH 适配器不调用不存在的 session cancel / close。
- **Claude 启动 / 恢复**：断言每次 open / resume 的 `mcp_servers` 条目包含 hub socket 与当前 `agent_id`、`role = worker`；profile 的 agent 定义、模型与 SDK 选项被传入；恢复沿用同一 `session_id` 与 workspace。
- **Claude 权限与提问**：`can_use_tool` 完整入参归一化为 `PermissionAsk`；`AskUserQuestion` 被识别为 `QuestionAsk` 而非普通权限；允许 / 拒绝 / updated input 映射正确；`interrupt` 只在有在飞轮次时辅助停止；不改变 Claude Code 的其它权限规则。
- **四档与硬性拒绝**：放行规则命中直接允许、硬性拒绝优先且配置只能追加、lead 自治与用户拍板均进入待决策；`allow_always` 只在同一 worker 会话内命中并自动放行、记录 `decision_source = rule`；休眠恢复沿用、恢复失败与 hub 重启清除。
- **待决策接口**：`pending` 只返回 `OPEN` 记录并计算 `remaining_s`；`resolve` 对权限用 `decision`、对原生提问用逐项 `answers`；重复回答、已超时、已关闭返回 `conflict`；问题不存在返回 `not_found`；非法选项 / 缺项返回 `invalid_argument`。`track_question` 前记录已入表。
- **超时**：待决策超时按拒绝回应 SDK，调用 `on_question_timeout`；调度核心随后结束 worker、任务置 `blocked`；超时问题不再出现在 `pending`；worker 停止 / 丢失时开放待决策置 `SESSION_CLOSED` 且不重复超时回调。
- **失败映射**：启动失败、恢复失败、无句柄提交、并发提交、停止超时、轮次错误、进程丢失各自返回约定错误或回调，不新增错误码；失败后不留下 live 句柄或半登记轮次。
- **lead 握手**：合法 `LeadHello` 返回 `Ack` 并登记唯一连接；`runtime` / `lead_id` 不匹配或已有连接返回 `denied`；协议版本 / 结构非法返回 `invalid_argument`；失败不替换已有连接。
- **lead 注入**：`LeadInjection.text` 含完整原始用户任务与结果、不截断，`meta` 四个键为字符串；无连接时直接返回 `unavailable`；插件返回 `accepted` 时返回同状态且不等待处理；插件返回 `unavailable`、超时或断连时返回 `unavailable`；连续 `notify_lead` 按顺序一个一个发出，不出现 `conflict`。
- **边界**：适配器不创建 / 关闭 lead session、不转发 lead 权限、不写 SQLite / 任务账本 / 注册表、不读 `lead_triggers`、不写 `delivered_at`；不新增 MCP 工具、任务状态、持久化表或错误码；审计不含凭据与完整正文。

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 部件 / 机制 | 本文内容 | 对应章节 | 说明 |
| --- | --- | --- | --- |
| worker 运行时 / worker session | 启动、恢复、结束、会话身份与 workspace 绑定 | 1、5.1、7.1–7.4、8.1、8.2 | 每个活跃 worker 一个进程；会话可休眠恢复 |
| worker 适配器（DSH / Claude Code） | 两个实现、共享待决策层与统一入口 | 1、3、5.2–5.5、7.1–7.6、7.9 | 不选人、不写账本、不判定完成 |
| lead 注入适配器 | `lead.sock` 服务、握手、唯一连接、渲染与回执 | 1、5.6–5.7、7.7–7.8、8.4 | 不创建 / 关闭 lead；不转发权限 |
| lead 注入插件（DSH / Claude Code） | 只定义 hub 侧连接、回执与插件契约边界 | 5.6、5.7、7.7、7.8 | 插件内部实现见两个插件设计 |
| 权限与人工确认 | 四档、DSH 参数补齐、Claude `can_use_tool`、原生提问与超时 | 5.2–5.4、6、7.5–7.6、8.3、9.2 | 硬性拒绝不可放宽；待决策不落库 |
| worker 休眠 / 恢复与重启 | 适配器接口边界与内存清理；低层进程策略指向 process_manager | 5.1、5.8、7.4、8.2 | 不自动重启、不自动 resume |
| 审计日志 | `worker` / `decision` / `lead` 层记录 | 10 | `delivered_at` 由调度核心写账本 |

### 12.2 与 top_design.md 的对应

| top_design.md 接口 / 类型 | 本文对应 | 对应章节 | 说明 |
| --- | --- | --- | --- |
| 6.5 worker 运行时适配（`open_worker` / `resume_worker` / `prompt` / `stop_worker` / `resolve` / `pending`） | 适配器接口与实现分工 | 5.1–5.5、7.1–7.6、7.9 | 两个运行时实现经 `WorkerAdapterRouter` 统一 |
| 6.6 lead 注入适配器（`bind_plugin` / `notify_lead`） | `lead.sock` 服务、握手、渲染与串行下发 | 5.6–5.7、7.7–7.8、8.4 | 没有 conflict，accepted 即写入 |
| 5.25 `LeadNotice` / 5.26 `LeadDelivery` | 渲染输入与投递结果 | 5.7、7.8、8.4 | 正文含完整用户任务与结果；不截断 |
| 5.35 `LeadHello` / 5.36 `LeadInjection` | 握手参数与注入参数 | 4.14、5.6、7.7、7.8 | `meta` 四键固定；`trigger_seq` 取自 `LeadNotice.trigger_seq` |
| 5.29 `RoundOutcome` / 5.30 `PromptTicket` / 5.31 `SessionHandle` | 轮次、票据与句柄 | 4.9、4.10、5.1、5.4、7.1–7.3、7.9 | 提交不等于完成；回调带 `round_id` |
| 5.18 `PermissionAsk` / 5.19 `QuestionAsk` | 归一化后的权限与原生提问 | 5.2–5.4、7.5、7.6、9.2 | DSH `tool/call` 补参；Claude `can_use_tool` |
| 5.20 `PendingQuestion` / 5.21 `PendingPage` / 5.22 `DecisionAnswer` | 待决策读写与回答映射 | 5.4、7.5、7.6、8.3 | `decision` 与 `answers` 按 kind 分流 |
| 4.4 `DecisionSource` / 4.5 `PermissionDecision` / 4.7 `StopReason` | 决策来源、权限答案与轮次停止原因 | 5.2–5.4、5.9、7.6 | 不新增枚举或错误码 |
| 5.4 `WorkerProfile` | 配置视图与 profile 运行时映射 | 4.1–4.3、5.1 | profile 不落 SQLite；运行配置由装配层注入 |
| 第 8 节错误码 | 适配器失败映射 | 5.5、7.1–7.8 | 只使用已有错误码 |

### 12.3 接口覆盖

| 接口 | 本文位置 | 方向 | 覆盖要点 |
| --- | --- | --- | --- |
| `open_worker` | 5.1、5.2、5.3、7.1、8.1 | 调度核心 → 适配器 | 每个活跃 worker 一个 runtime，按 profile 与 workspace 启动 |
| `resume_worker` | 5.1、5.2、5.3、7.2、8.2 | 调度核心 → 适配器 | 同一 `session_id` 与 workspace 恢复；失败 `unavailable` |
| `prompt` | 5.1、5.5、7.3、8.1 | 调度核心 → 适配器 | 提交一轮返回 `PromptTicket`；单 worker 单在飞轮次 |
| `stop_worker` | 5.1、5.2、5.3、7.4、8.2 | 调度核心 → 适配器 | 结束进程、保留会话、抑制在飞回调 |
| `pending` | 5.4、7.5 | MCP 工具面 → 适配器 | 只列 `OPEN` 待决策与剩余秒数 |
| `resolve` | 5.4、7.6、8.3 | MCP 工具面 → 适配器 | 权限 `decision` / 原生提问 `answers`；幂等与冲突 |
| 回调 `on_round_finished` / `on_worker_idle` / `on_worker_lost` / `track_question` / `on_question_timeout` | 5.5、7.9 | 适配器 → 调度核心 | 轮次、空闲、丢失、待决策与超时语义 |
| `bind_plugin` / `lead/hello` | 5.6、7.7、8.4 | 插件 ↔ lead 注入适配器 | 唯一连接、运行时 / 身份 / 版本校验 |
| `notify_lead` / `lead/inject` | 5.7、7.8、8.4 | 调度核心 → 适配器 → 插件 | 渲染、串行下发、accepted / unavailable、无处理确认 |

### 12.4 与上游文档的差异

- 本设计取代旧组件设计中由外部运行时多会话入口承载 worker session、并对已有 lead session 直接注入轮次的做法；旧文档中的建会话 / 注入方法与 `delivered` / `conflict` 语义不再适用。新边界是：hub 用两个原生 SDK 启动 / 恢复 worker，lead 注入走 `lead.sock` 与插件，lead 注入没有冲突状态。
- 旧设计中由外部运行时提供只读 worker profile；本设计改由 hub 配置定义 worker profile，装配层把 `WorkerRuntimeConfig` 注入适配器，profile 不落 SQLite，适配器也不提供新增或修改 profile 的界面。
- 旧设计中 lead 注入存在 `conflict` / 忙碌冲突；本设计改为 lead 运行时自己排队，hub 只返回 `accepted` 或 `unavailable`，`accepted` 后不再重试。Claude Code channel 未启用时可能静默丢弃，这是已接受的路径风险。
- 旧设计中通用 elicitation 与 `ask.answer` 的单一形态不再适用；本设计只处理 DSH `user-question/ask` 与 Claude `AskUserQuestion`，`ask.answer` 对权限用 `decision`、对原生提问用 `answers`。
- 旧设计中的运行时会话关闭 / 丢失回调改为 `on_worker_lost(agent_id, reason, recoverable)`；停止、取消、超时都统一经 `stop_worker` 结束进程并保留会话，恢复失败由调度核心置 `offline`。进程级回收与休眠策略以 [process_manager.md](process_manager.md) 为准，本文只定义适配器接口与失败映射。

## 13. 未决问题

### 13.1 已决策

- worker 由 hub 用 DSH / Claude 原生 SDK 启动与恢复，每个活跃 worker 一个 runtime 进程；DSH 用 per-launch patch，Claude 用 per-session `mcp_servers` 与 `can_use_tool`。
- worker 会话绑定 `profile`、`runtime` 与 `workspace`；workspace 来自 `task.assign` 并经 hub 校验，适配器把它作为 SDK 工作目录；换 workspace 必须新建 worker。
- 任务完成后由调度核心在轮次空闲 / 宽限期后调用 `stop_worker` 结束进程并保留会话；取消、超时、权限 / 提问超时与崩溃也保留可恢复会话；恢复用同一 `session_id`，失败置 `offline`、任务 `failed`、写 lead 触发。
- DSH 停止 / 取消 / 超时通过结束进程实现；Claude 可先 `interrupt` 再结束进程；适配器不自动重启、不重放轮次。
- 权限请求按四档处理；DSH `approval/request` 用 `session.event` 的 `tool/call` 按 `callId` 补参，补不到不伪造；Claude 使用 `can_use_tool` 完整入参；`allow_always` 在 hub 的 worker 会话内存中记录并只回一次放行。
- 只保留 DSH `user-question/ask` 与 Claude `AskUserQuestion`；`QuestionAsk` 与权限共用待决策、超时与 `ask.pending` / `ask.answer`；超时按拒绝并回调调度核心。
- `lead.sock` 服务由 hub 侧 lead 注入适配器持有；同一时刻只保留一个与配置 `runtime` / `lead_id` 匹配的连接；`notify_lead` 只按调用返回 `accepted` / `unavailable`，调度核心按 `seq` 串行调用，没有 conflict 与处理确认。
- hub 重启不自动 resume worker；适配器内存全部清空；休眠 worker 与未投递触发由注册表 / 账本保留；低层进程回收与休眠 / 恢复策略归 [process_manager.md](process_manager.md)。
- 按环境变量名注入凭据，`open_worker` / `resume_worker` 时从 hub 环境解析；缺失即失败，不静默降级。

### 13.2 仍未决

- DSH SDK 目标版本的具体签名：per-launch patch 字段名、显式开启 `approval/request` 的方式、`session.event` 与 `tool/call` 事件的字段、`user-question/ask` 的结构、`session/resume` 的错误表示。
- DSH `approval/request` 与 `tool/call` 的到达顺序、`callId` 缺失、入参过大或多事件并发的补齐策略。
- Claude Agent SDK 目标版本中 `mcp_servers` 的配置形状、agent 定义 / SDK 选项字段名、`can_use_tool` 的返回结构与 `AskUserQuestion` 的回答 / 更新入参映射、`interrupt` 与恢复的错误表示。
- worker profile 配置修改后，休眠会话恢复时采用旧配置快照还是最新 profile；旧会话与新选项不兼容时的处理（与 top_design 第 12 节一致）。
- `allow_always` 的键规范化（按工具名与路径 / 命令前缀到什么粒度）、`allow_always_max` 达到上限后的行为（忽略新记录还是拒绝本次请求）、休眠恢复与丢失后的保留边界。
- Claude Code channels 研究预览的版本、channel 注册不可探测时的运行提示、拒绝 `notifications/claude/channel` 时的处理；DSH / Claude lead 插件协议版本协商。
- 待决策上限、`inject_timeout_s`、`line_max_bytes`、适配器缓存上限与重试退避的具体数值；`PendingQuestion.remaining_s` 的显示精度。
- 原生提问的校验细节：多选、选项标签、自由文本 `custom`、DSH 与 Claude 字段一一映射及超时拒绝的具体响应。
- 进程级策略：worker runtime 的启动失败退避、进程上限、空闲回收宽限期、孤儿进程回收、`stop_worker` 超时后的进程处置与 hub 崩溃后的遗留进程处理；均由 [process_manager.md](process_manager.md) 细化。
- 审计写盘失败时的显式报错 / 降级接口，以及适配器与插件日志的脱敏审计边界；审计范围与轮转见 [proposal.md](../proposal.md)。
- `LeadInjection` 渲染模板的固定格式、是否需要在注入正文中附加 `ask.pending` / `ask.answer` 的更强提示、以及是否把待决策 `question_id` 呈现给 lead（当前 `LeadNotice` 不带 `question_id`）。

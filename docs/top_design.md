# top design：组件之间的数据类型与接口

> 目的：把 [structure.md](structure.md) 里的部件拆到「可以对着写代码」的粒度——先只到**组件边界**：每个跨部件传递的消息用什么类型、走哪个接口、多大、什么时候算成功或失败。函数内部实现与类成员留到 low design。
> 本文只规定接口与数据，不规定算法实现。

## 1. 范围与不变量

- 覆盖范围：structure.md 里的九个部件——用户与 lead、MCP 工具面、任务调度器、注册表、ACP 客户端、进程管理、任务账本、事件入口、审计日志、看板导出，以及 worker 与外部事件源。
- 不在本文：函数内部逻辑、SQL 语句、mermaid 之外的伪代码、性能优化。
- 全篇遵守的不变量：

| 编号 | 不变量 |
| --- | --- |
| I1 | 一个 `task_id` 只能有一个终态（`done` / `failed` / `cancelled`），状态迁移只走白名单 |
| I2 | 一个 `agent_id` 同时最多持有 1 个 `running` 任务 |
| I3 | 所有跨部件请求都带 `trace_id`，审计行里必须出现同一个 `trace_id` |
| I4 | 所有带 `since_seq` 的查询返回 `seq > since_seq`，`next_seq` 单调不回退 |
| I5 | `task.assign`、`task.complete`、`ask.answer` 对同一 `(actor, client_request_id)` 幂等 |
| I6 | 审计行首尾相接（`prev_hash` / `hash`），任何删改都会在下一行暴露 |

## 2. 类型约定

- 语言侧：Python 3.12 的 `@dataclass(frozen=True, slots=True)`；不可变值对象，跨线程传递安全。
- 线缆侧：MCP 与 ACP 都用 JSON-RPC 2.0 + JSON，字段名 `snake_case` 原样透传；时间一律 ISO 8601 UTC 毫秒字符串，例如 `2026-12-12T10:21:33.512Z`。
- 未知字段：接收方**忽略并保留**（写审计时原样存 `args`），保证加字段不破坏旧实现。
- 版本：审计行带 `schema_version: int`；工具参数变更走「加可选字段」，破坏性变更换工具名（如 `task.assign_v2`）。
- 错误：所有接口返回 `Ack` 或带 `error` 的结果，错误码见第 7 节；异常不跨进程边界。

## 3. 标量与枚举

```python
TaskId = int
AgentId = str          # 在册名，如 "worker-A"
TemplateName = str     # 可拉起模板名，如 "claude-worker"
SessionId = str
QuestionId = str
MessageId = str
EventId = str
TraceId = str
Seq = int              # 单调递增
Timestamp = str        # ISO 8601 UTC 毫秒
Sha256 = str           # "sha256:<hex>"
Capability = str       # 能力标签，如 "python"、"docs"

class TaskState(StrEnum):
    QUEUED = "queued"; RUNNING = "running"; BLOCKED = "blocked"
    DONE = "done"; FAILED = "failed"; CANCELLED = "cancelled"

class AgentState(StrEnum):
    IDLE = "idle"; BUSY = "busy"; OFFLINE = "offline"

class ProcessState(StrEnum):
    STARTING = "starting"; READY = "ready"; EXITED = "exited"; FAILED = "failed"

class PeerKind(StrEnum):
    INFORM = "inform"; REQUEST = "request"; REPLY = "reply"

class EventType(StrEnum):
    CI_STATUS = "ci_status"; GIT_PUSH = "git_push"
    TIMER = "timer"; FILE_CHANGED = "file_changed"; EXTERNAL = "external"

class DecisionSource(StrEnum):
    RULE = "rule"; LEAD = "lead"; USER = "user"; TIMEOUT = "timeout"

class PermissionDecision(StrEnum):
    ALLOW_ONCE = "allow_once"; ALLOW_ALWAYS = "allow_always"; REJECT = "reject"

class ErrorCode(StrEnum):
    INVALID_ARGUMENT = "invalid_argument"; NOT_FOUND = "not_found"
    CONFLICT = "conflict"; UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"; DENIED = "denied"; INTERNAL = "internal"
```

## 4. 数据结构

### 4.1 公共信封

```python
@dataclass(frozen=True, slots=True)
class ErrorEnvelope:
    code: ErrorCode
    message: str
    details: dict[str, str] | None = None

@dataclass(frozen=True, slots=True)
class Ack:
    ok: bool
    error: ErrorEnvelope | None = None

@dataclass(frozen=True, slots=True)
class RequestMeta:
    trace_id: TraceId
    actor: AgentId | str        # lead / worker-A / hub / external:<来源>
    client_request_id: str | None = None   # 幂等键（I5）
```

### 4.2 角色、模板与任务

```python
@dataclass(frozen=True, slots=True)
class AgentTemplate:
    name: TemplateName
    adapter: str                 # claude / codex / dsh / gemini
    command: str
    args: tuple[str, ...]
    workdir: str
    env_keys: tuple[str, ...]    # 只存键名，值从宿主环境注入

@dataclass(frozen=True, slots=True)
class AgentDescriptor:
    agent_id: AgentId
    template: TemplateName
    capabilities: tuple[Capability, ...]
    state: AgentState
    current_task: TaskId | None
    pid: int | None
    started_at: Timestamp | None

@dataclass(frozen=True, slots=True)
class AgentPage:
    agents: tuple[AgentDescriptor, ...]
    templates: tuple[AgentTemplate, ...]

@dataclass(frozen=True, slots=True)
class TaskSpec:
    goal: str                      # ≤ 8 KiB
    acceptance: str                # ≤ 2 KiB
    deadline: Timestamp            # 必须晚于当前时间
    worker: AgentId | TemplateName # lead 点名（I2 由 hub 校验）
    capabilities: tuple[Capability, ...] = ()

@dataclass(frozen=True, slots=True)
class Task:
    task_id: TaskId
    spec: TaskSpec
    state: TaskState
    assignee: AgentId | None
    attempts: int
    created_at: Timestamp
    updated_at: Timestamp
    refs: tuple[str, ...] = ()     # 指回旧任务号、提交、文件

@dataclass(frozen=True, slots=True)
class TaskReceipt:
    task_id: TaskId
    state: TaskState
    accepted: bool
    error: ErrorEnvelope | None = None

@dataclass(frozen=True, slots=True)
class TaskEvent:
    seq: Seq
    task_id: TaskId
    from_state: TaskState | None
    to_state: TaskState
    cause: str                     # 触发原因，人可读
    at: Timestamp

@dataclass(frozen=True, slots=True)
class TaskResult:
    task_id: TaskId
    summary: str                   # ≤ 16 KiB
    refs: tuple[str, ...] = ()     # ≤ 32 项，每项 ≤ 256 B
    usage: dict[str, int] | None = None

@dataclass(frozen=True, slots=True)
class TaskView:
    task: Task
    last_events: tuple[TaskEvent, ...]

@dataclass(frozen=True, slots=True)
class TaskFilter:
    state: TaskState | None = None
    worker: AgentId | None = None
    limit: int = 50                # ≤ 200

@dataclass(frozen=True, slots=True)
class TaskListPage:
    tasks: tuple[Task, ...]
    next_cursor: str | None = None
```

### 4.3 同侪消息

```python
@dataclass(frozen=True, slots=True)
class PeerMessage:
    message_id: MessageId
    task_id: TaskId
    sender: AgentId
    recipient: AgentId
    kind: PeerKind
    body: str                      # ≤ 4 KiB
    refs: tuple[str, ...] = ()
    created_at: Timestamp

@dataclass(frozen=True, slots=True)
class PeerDelivery:
    status: Literal["delivered", "queued", "undeliverable"]
    message_id: MessageId
    reason: str | None = None

@dataclass(frozen=True, slots=True)
class InboxQuery:
    recipient: AgentId
    task_id: TaskId | None = None
    since_seq: Seq | None = None
    timeout_s: int = 30            # 1..60

@dataclass(frozen=True, slots=True)
class InboxPage:
    messages: tuple[PeerMessage, ...]
    next_seq: Seq
    remaining: int
```

### 4.4 外部事件

```python
@dataclass(frozen=True, slots=True)
class RawEvent:
    type: EventType
    source: str                    # gitea / ci / timer / fs / 外部脚本名
    payload: dict[str, object] | None   # ≤ 16 KiB，超出只留哈希
    task_id: TaskId | None = None

@dataclass(frozen=True, slots=True)
class ExternalEvent:
    event_id: EventId
    seq: Seq
    type: EventType
    source: str
    task_id: TaskId | None
    payload_hash: Sha256
    payload: dict[str, object] | None
    occurred_at: Timestamp

@dataclass(frozen=True, slots=True)
class EventQuery:
    types: tuple[EventType, ...] = ()
    task_id: TaskId | None = None
    since_seq: Seq | None = None
    timeout_s: int = 30            # 1..60；0 表示只取当前

@dataclass(frozen=True, slots=True)
class EventPage:
    events: tuple[ExternalEvent, ...]
    next_seq: Seq
    remaining: int
```

### 4.5 人工决策

```python
@dataclass(frozen=True, slots=True)
class PermissionAsk:
    question_id: QuestionId
    task_id: TaskId
    agent_id: AgentId
    tool: str
    command: str | None
    paths: tuple[str, ...]
    options: tuple[PermissionDecision, ...]
    expires_at: Timestamp

@dataclass(frozen=True, slots=True)
class PendingQuestion:
    ask: PermissionAsk
    remaining_s: int

@dataclass(frozen=True, slots=True)
class PendingPage:
    questions: tuple[PendingQuestion, ...]

@dataclass(frozen=True, slots=True)
class DecisionAnswer:
    question_id: QuestionId
    decision: PermissionDecision
    text: str                      # 权限：理由；elicitation：答案正文；≤ 4 KiB
    source: DecisionSource         # rule / lead / user
```

### 4.6 审计与看板

```python
@dataclass(frozen=True, slots=True)
class AuditRecord:
    ts: Timestamp
    seq: Seq
    schema_version: int            # 当前 1
    layer: Literal["acp", "mcp", "sched", "proc", "event", "decision", "hub"]
    kind: str                      # 如 "tools/call"、"session/prompt"
    actor: str
    target: str
    task_id: TaskId | None
    trace_id: TraceId | None
    direction: Literal["in", "out", "internal"]
    method: str | None
    args_hash: Sha256 | None
    args: dict[str, object] | None # 已脱敏
    result: str                    # ok / error:<code> / denied / timeout
    duration_ms: int | None
    prev_hash: Sha256
    hash: Sha256

@dataclass(frozen=True, slots=True)
class ProcessInfo:
    agent_id: AgentId
    state: ProcessState
    pid: int | None
    command: str
    started_at: Timestamp | None
    exit_code: int | None
    restarts: int

@dataclass(frozen=True, slots=True)
class Snapshot:
    generated_at: Timestamp
    agents: tuple[AgentDescriptor, ...]
    tasks: tuple[Task, ...]
    processes: tuple[ProcessInfo, ...]
    counters: dict[str, int]
```

## 5. 组件接口

约定：`→` 表示请求到响应（同步 RPC 或函数调用），`⇢` 表示只发通知不回执（异步/流式）。

### 5.1 MCP 工具面（Agent 侧入口）

```python
# 任务
agent.list(AgentQuery) -> AgentPage
task.assign(TaskSpec, RequestMeta) -> TaskReceipt
task.status(TaskId) -> TaskView
task.list(TaskFilter) -> TaskListPage
task.complete(TaskResult, RequestMeta) -> Ack
task.cancel(TaskId, reason: str, RequestMeta) -> Ack
# 同侪
peer.send(PeerMessage, RequestMeta) -> PeerDelivery
peer.inbox(InboxQuery) -> InboxPage
peer.reply(message_id: MessageId, body: str, RequestMeta) -> Ack
# 人工决策
ask.pending(TaskId | None) -> PendingPage
ask.answer(DecisionAnswer, RequestMeta) -> Ack
# 外部事件
event.inbox(EventQuery) -> EventPage
event.list(EventQuery) -> EventPage
```

`AgentQuery = {capability: Capability | None}`。所有工具的返回都附 `unread_peer: int` 与 `unread_event: int` 两个计数（见 structure.md 的「所有工具返回都带未读数」）。

### 5.2 任务调度器

```python
submit(spec: TaskSpec) -> TaskReceipt
dispatch(task_id: TaskId) -> DispatchOutcome        # dispatched / queued / rejected
on_round_finished(task_id: TaskId, outcome: RoundOutcome) -> None
on_permission_timeout(question_id: QuestionId) -> None
cancel(task_id: TaskId, reason: str) -> Ack
release_agent(agent_id: AgentId) -> None
```

`DispatchOutcome = {status, task_id, agent_id?, error?}`；`RoundOutcome = {task_id, stop_reason: str, error?}`。

### 5.3 注册表

```python
register(descriptor: AgentDescriptor) -> Ack
occupy(agent_id: AgentId, task_id: TaskId) -> bool   # False = 已被占用/离线
release(agent_id: AgentId) -> Ack
mark_offline(agent_id: AgentId, reason: str) -> Ack
get(agent_id: AgentId) -> AgentDescriptor | None
page(query: AgentQuery) -> AgentPage
```

### 5.4 任务账本

```python
create_task(spec: TaskSpec) -> Task
transition(task_id: TaskId, to: TaskState, cause: str, at: Timestamp) -> TaskEvent
attach_result(result: TaskResult) -> Ack
task(task_id: TaskId) -> Task | None
events(task_id: TaskId, since_seq: Seq = 0) -> tuple[TaskEvent, ...]
page(filter: TaskFilter) -> TaskListPage
rebuild_from_audit(audit_dir: str) -> Ack            # 灾备：从审计重放
```

### 5.5 ACP 客户端

```python
ensure_session(agent: AgentDescriptor) -> SessionHandle
prompt(session: SessionId, text: str) -> RoundOutcome
cancel(session: SessionId) -> Ack
close(session: SessionId) -> Ack
# 回调（由 hub 注册，方向相反）
on_update(session: SessionId, update: ProgressEvent) -> None
on_permission(session: SessionId, ask: PermissionAsk) -> PermissionDecision
```

`ProgressEvent = {kind: str, summary: str, at: Timestamp}`；`SessionHandle = {session_id, agent_id, capabilities: dict[str, bool]}`。

### 5.6 进程管理

```python
spawn(template: AgentTemplate, reason: str) -> ProcessInfo
stop(agent_id: AgentId, reason: str) -> Ack
status(agent_id: AgentId) -> ProcessInfo | None
on_exit(agent_id: AgentId, exit_code: int) -> None
```

### 5.7 事件入口

```python
ingest(raw: RawEvent) -> ExternalEvent      # 校验、归一化、落库、唤醒
wake(event: ExternalEvent) -> None          # 唤醒匹配的挂起订阅
```

### 5.8 审计日志

```python
emit(record: AuditRecord) -> None           # 入队；队列满则阻塞生产者
flush() -> Ack                              # 测试与退出前强制落盘
last_hash() -> Sha256                       # 供下一行接链
```

### 5.9 看板导出

```python
export(snapshot: Snapshot) -> str           # 返回状态目录路径
schedule(interval_s: int = 2) -> None
```

## 6. 接口总表

| 从 | 到 | 通道 | 接口（请求 → 响应） | 同步性 |
| --- | --- | --- | --- | --- |
| lead | MCP 工具面 | MCP `tools/call` | `agent.list` / `task.assign` / `ask.answer` | 同步 |
| worker | MCP 工具面 | MCP `tools/call` | `task.complete(complete)`、`peer.*`、`event.inbox` | 同步（长轮询） |
| MCP 工具面 | 注册表 | 函数调用 | `page` / `occupy` / `release` | 同步 |
| MCP 工具面 | 任务账本 | 函数调用 | `create_task` / `page` / `exchange` | 同步 |
| MCP 工具面 | 任务调度器 | 函数调用 | `submit` / `dispatch` / `cancel` | 同步 |
| 任务调度器 | 注册表 | 函数调用 | `occupy` / `release` / `get` | 同步 |
| 任务调度器 | ACP 客户端 | 函数调用 | `ensure_session` / `prompt` | 异步（开轮次即返回控制权） |
| 任务调度器 | 任务账本 | 函数调用 | `transition` / `attach_result` | 同步 |
| 任务调度器 | 进程管理 | 函数调用 | `spawn` / `stop` | 异步（spawn 返回即算提交） |
| ACP 客户端 | worker | ACP `session/prompt` | `prompt(text)` → `RoundOutcome` | 轮次级异步 |
| worker | ACP 客户端 | ACP 通知/请求 | `session/update`、`request_permission` | 流式 |
| ACP 客户端 | 任务调度器 | 回调 | `on_round_finished` | 通知 |
| 外部系统 | 事件入口 | Unix socket / CLI | `ingest(RawEvent)` → `ExternalEvent` | 同步回执 |
| 事件入口 | 任务账本 | 函数调用 | 写事件行（`seq` 分配） | 同步 |
| 事件入口 | MCP 工具面 | 回调 | `wake(event)` | 通知 |
| 所有部件 | 审计日志 | 函数调用 | `emit(AuditRecord)` | 入队即返回 |

## 7. 错误码与语义

| 错误码 | 触发点 | 调用方该怎么做 |
| --- | --- | --- |
| `invalid_argument` | 参数缺失、字段超长、`deadline` 已过 | 修参数重试，不重试同参数 |
| `not_found` | `task_id` / `agent_id` / `question_id` 不存在 | 拉 `task.list` 或 `agent.list` 刷新 |
| `conflict` | worker 忙、任务终态、`question_id` 已答 | 换目标或等终态释放，不循环重试 |
| `unavailable` | 进程不在、会话失效、hub 正在关闭 | 退避重试；lead 可改派 |
| `timeout` | 长轮询到点、轮次超时 | 带 `since_seq` 继续；超时不是失败 |
| `denied` | 权限被硬性规则或决策拒绝 | 换方案，不重复请求同一命令 |
| `internal` | 未预期异常 | 带 `trace_id` 报给 lead，写审计 |

## 8. 数据量与配额

| 字段 | 上限 | 超限行为 |
| --- | --- | --- |
| `TaskSpec.goal` | 8 KiB | `invalid_argument` |
| `TaskSpec.acceptance` | 2 KiB | `invalid_argument` |
| `TaskResult.summary` | 16 KiB | 截断并在 `refs` 留全文路径，同时写审计 |
| `TaskResult.refs` | 32 项、每项 256 B | `invalid_argument` |
| `PeerMessage.body` | 4 KiB | `invalid_argument` |
| `RawEvent.payload` | 16 KiB | 只存 `payload_hash` 与截断摘要，原始载荷落盘留档 |
| `DecisionAnswer.text` | 4 KiB | `invalid_argument` |
| 审计单行 | 8 KiB | 参数超限只留哈希与键名 |
| `timeout_s` | 1..60（`event.inbox` 允许 0） | 夹到边界并写事件 |
| `TaskFilter.limit` | 1..200 | 夹到边界 |

## 9. 用接口重画的流程图

### 9.1 接口视角：谁调用谁、带什么类型

```mermaid
flowchart LR
    subgraph EXT["外部"]
        SRC["外部事件源"]
        USR["用户"]
    end
    subgraph HUB["hub 进程"]
        MCP["MCP 工具面"]
        SCH["任务调度器"]
        REG["注册表"]
        ACPC["ACP 客户端"]
        PMGR["进程管理"]
        K["任务账本"]
        ENT["事件入口"]
        AUD["审计日志"]
    end
    LEAD["lead"]
    W["worker"]

    USR -->|"自然语言"| LEAD
    LEAD -->|"agent.list / task.assign（类型见 5.1）"| MCP
    MCP -->|"submit(TaskSpec)->TaskReceipt"| SCH
    MCP -->|"page(AgentQuery)"| REG
    SCH -->|"occupy(AgentId,TaskId)->bool"| REG
    SCH -->|"ensure_session / prompt"| ACPC
    SCH -->|"transition(TaskId,TaskState)"| K
    SCH -->|"spawn(AgentTemplate)->ProcessInfo"| PMGR
    ACPC -->|"session/prompt(text)"| W
    W -->|"session/update(ProgressEvent)"| ACPC
    W -->|"task.complete(TaskResult)->Ack"| MCP
    SRC -->|"ingest(RawEvent)->ExternalEvent"| ENT
    ENT -->|"append(ExternalEvent)"| K
    ENT -->|"wake(ExternalEvent)"| MCP
    MCP -->|"emit(AuditRecord)"| AUD
    ACPC -->|"emit(AuditRecord)"| AUD
    SCH -->|"emit(AuditRecord)"| AUD
    PMGR -->|"emit(AuditRecord)"| AUD
```

边上的 `方法(请求类型)->响应类型` 就是实现时要照着写的签名；长度相近的调用已合并标注，完整清单见第 6 节。

### 9.2 一次派活：接口与类型逐跳

```mermaid
sequenceDiagram
    autonumber
    participant L as lead
    participant M as MCP 工具面
    participant K as 任务账本
    participant S as 任务调度器
    participant R as 注册表
    participant A as ACP 客户端
    participant P as 进程管理
    participant W as worker

    L->>M: agent.list(AgentQuery) -> AgentPage
    M->>R: page(AgentQuery) -> AgentPage
    M-->>L: AgentPage（含 templates）
    L->>M: task.assign(TaskSpec) -> TaskReceipt
    M->>K: create_task(TaskSpec) -> Task(queued)
    M-->>L: TaskReceipt(task_id, queued)（立即返回）
    S->>K: task(task_id) / events(task_id)
    S->>R: get(assignee) -> AgentDescriptor
    alt 在册且 idle
        S->>R: occupy(agent_id, task_id) -> true
    else 点名模板
        S->>P: spawn(AgentTemplate) -> ProcessInfo
        P->>R: register(AgentDescriptor) -> Ack
        S->>R: occupy(agent_id, task_id) -> true
    else 不可用
        S-->>K: transition(task_id, queued, cause) -> TaskEvent
        S->>M: on_task_requeued(TaskId, reason) ⇢ 通知 lead
    end
    S->>A: prompt(session_id, text) -> RoundOutcome
    A->>W: session/prompt(text)
    W-->>A: session/update(ProgressEvent) ⇢
    A->>K: emit / attach progress
    W->>M: task.complete(TaskResult) -> Ack
    M->>K: attach_result(TaskResult) -> Ack
    M-->>L: TaskView(done) ⇢ 进收件箱
    A->>W: 轮次结束
```

### 9.3 权限与人工决策：类型怎么流动

```mermaid
sequenceDiagram
    autonumber
    participant W as worker
    participant A as ACP 客户端
    participant K as 任务账本
    participant M as MCP 工具面
    participant L as lead
    participant U as 用户

    W->>A: request_permission(tool, command, paths, options)
    A->>A: 规则判定（白名单 / 硬性拒绝 / 自治类别）
    alt 规则命中
        A-->>W: PermissionDecision(allow_once | reject)
    else 升级
        A->>M: PermissionAsk(question_id, task_id, tool, paths, options, expires_at)
        M-->>L: PendingQuestion（ask.pending 可取）
        L->>U: 转述（工具、命令、路径、建议）
        U-->>L: 允许一次 / 拒绝 / 记住此路径
        L->>M: ask.answer(DecisionAnswer) -> Ack
        M-->>A: DecisionAnswer
        A-->>W: PermissionDecision
        A->>K: emit(AuditRecord: decision_source)
    end
```

## 10. 与 structure.md 的对应

| structure.md 部件 | 本文接口 | 数据结构 |
| --- | --- | --- |
| MCP 工具面 | 5.1、第 6 节 | TaskSpec / TaskReceipt / InboxPage / EventPage / PendingPage |
| 任务调度器 | 5.2 | DispatchOutcome / RoundOutcome |
| 注册表 | 5.3 | AgentDescriptor / AgentPage |
| ACP 客户端 | 5.5 | SessionHandle / ProgressEvent / PermissionAsk |
| 进程管理 | 5.6 | ProcessInfo / AgentTemplate |
| 任务账本 | 5.4 | Task / TaskEvent / TaskResult |
| 事件入口 | 5.7 | RawEvent / ExternalEvent |
| 审计日志 | 5.8 | AuditRecord |
| 看板导出 | 5.9 | Snapshot / ProcessInfo |

## 11. 留给 low design 的问题

- 每个 dataclass 的序列化/反序列化函数放在哪一层：`domain/serde.py` 还是各包内部？
- `on_permission` 回调的超时与取消：超时后由 ACP 客户端还是调度器发起 `cancel`？
- 注册表的 `page` 是否需要分页游标（当前直接全量返回）。
- `rebuild_from_audit` 的重放边界：只重建任务与事件，还是也重建审计自身的索引。
- 看板 `Snapshot` 的字段裁剪策略：任务超过 500 条时是否只导出最近 N 条。
- MCP 工具面的 `unread_peer` / `unread_event` 是每次实时算，还是随收件箱维护计数。

These are all 需要再过一轮接口评审才能定下来的点，不在 top design 里拍板。

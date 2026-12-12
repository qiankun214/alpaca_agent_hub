# alpaca_agent_hub 架构设计

> 一句话：hub 是常驻中枢进程，向下用 ACP（Agent Client Protocol，智能体客户端协议）拉起并驱动 Agent 子进程，向上用 MCP（Model Context Protocol，模型上下文协议）给它们提供任务工具；全程标准输入输出，不监听端口。
> 完整规格见 [spec.md](spec.md)，速查见 [../AGENTS.md](../AGENTS.md)。本文是架构视图：整体结构、每个部件的职责、输入输出与处理、两条协议面的方法清单。

## 角色与边界

| 角色 | 是什么 | 硬约束 |
| --- | --- | --- |
| lead | 唯一面向用户的 Agent | 理解需求、拆解、派发、验收、汇总，是唯一出口 |
| worker | 被 hub 拉起的执行 Agent | 一个会话一次只跑一个任务，不并发 |
| hub | 中枢进程 | 同时是 ACP 客户端、MCP 服务器、调度者、状态持有者 |

hub 只做三件事：**派活**（按能力与忙闲分配任务）、**记账**（任务状态机与审计）、**收流**（进程与会话管理、事件归一）。它不替 Agent 思考，也不替用户拍板。

本阶段只做任务编排，不做 AI 聊天室：没有房间、群聊、@ 待办，Agent 之间不直接对话（推迟项见文末）。

## 整体架构

```mermaid
flowchart LR
    U["用户<br/>提需求 · 定验收<br/>看进度 · 收结果"]
    L["lead 主 Agent<br/>理解与拆解需求<br/>定验收标准与优先级<br/>调 task.* 派发与跟踪<br/>验收产出并汇总"]

    subgraph HUB["hub 进程（alpaca_agent_hub）"]
        direction TB
        MCP["MCP 任务工具面<br/>参数与身份校验<br/>task.assign / status / complete / cancel"]
        SCH["任务调度器<br/>队列 · 选人 · 超时<br/>重试 · 改派 · 状态机推进"]
        REG["注册表<br/>身份 · 能力标签<br/>忙闲 · 心跳"]
        ACPC["ACP 客户端<br/>拉起进程 · 建会话<br/>prompt 派活 · update 归并<br/>cancel · 权限应答"]
        STORE["存储与审计<br/>SQLite：任务 · 事件 · 结果"]
    end

    W1["worker A<br/>执行工具链（读写文件、跑命令）<br/>流式汇报进度<br/>task.complete 交结果"]
    W2["worker B<br/>同 A，独立子进程与工作目录"]

    U -->|"自然语言"| L
    L -->|"MCP 工具调用"| MCP
    MCP --> SCH
    SCH <--> REG
    SCH --> ACPC
    SCH --> STORE
    ACPC -->|"ACP session/prompt"| W1
    ACPC -->|"ACP session/prompt"| W2
    W1 -->|"ACP session/update"| ACPC
    W1 -->|"MCP task.complete"| MCP
    ACPC -->|"结果与进度推送"| L
    L -->|"答复"| U
```

### 每个框内部做什么

| 框 | 输入 | 内部功能 | 输出 |
| --- | --- | --- | --- |
| 用户 | — | 提出需求与验收标准、查看进度、确认结果 | 自然语言需求与反馈 |
| lead | 用户需求、hub 推送的进度与结果 | 需求理解与拆解、定验收标准、选人依据判断、必要时改派、验收与汇总 | `task.assign` 等工具调用、最终答复 |
| MCP 任务工具面 | Agent 的工具调用（JSON-RPC） | 身份与参数校验、幂等、把调用翻译成调度动作、统一返回任务状态 | 工具结果（受理与否、任务快照） |
| 任务调度器 | 新任务、完成事件、超时与异常事件 | 排队、按能力与忙闲选人、并发控制、超时重试、改派、推进状态机 | 派活指令（交 ACP 客户端）、调度审计 |
| 注册表 | 进程启动与退出、心跳、任务占用 | 维护 Agent 身份、能力标签、忙闲、健康状况，是选人的唯一依据 | 可查询的 Agent 快照 |
| ACP 客户端 | 派活指令、Agent 的 JSON-RPC 响应与通知 | 拉起子进程、`initialize` 握手、建会话、发 `prompt`、归并 `session/update`、应答权限请求、`cancel`、回收进程 | `session/prompt` 等请求、归一化后的进度事件 |
| 存储与审计 | 任务与事件 | SQLite 事务、状态快照、审计留痕，重启恢复的依据 | 可重放的历史 |
| worker | `session/prompt` 下发的任务、自身工具链 | 在自己的工作目录里执行（读写文件、跑命令、调本地工具）、流式汇报、交结果 | `session/update` 进度、`task.complete` 结果 |

## 输入、处理、输出

| 层 | 输入 | 处理 | 输出 |
| --- | --- | --- | --- |
| 人机面 | 用户自然语言 | 由 lead 自己的宿主客户端负责，hub 不介入 | 进度与验收答复 |
| 上行 MCP | lead / worker 的工具调用 | 身份与参数校验 → 建/改任务 → 触发调度 → 落库 | 工具结果（任务状态快照） |
| 下行 ACP | JSON-RPC 响应、`session/update` 通知、`session/request_permission` 请求 | 事件归一化 → 更新任务进度与 Agent 忙闲 → 审计 | `session/prompt`、`session/cancel`、权限应答 |
| 持久层 | 任务、事件 | 事务、序号、快照 | 可恢复的历史 |

一句话概括：**MCP 收单、调度决策、ACP 派活、SQLite 记账**。任何任务先落库再派发，派发失败退回队列而不是丢弃。

## 一次派活

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant L as lead（Agent）
    participant H as hub
    participant W as worker（Agent）

    U->>L: 需求与验收标准
    L->>H: MCP task.assign(goal, acceptance, deadline)
    H->>H: 选 worker、建任务、入队、落库
    H->>W: ACP session/prompt
    W-->>H: ACP session/update（进度）
    H-->>L: ACP 推送进度
    W->>H: MCP task.complete(task_id, summary, refs)
    H->>H: 任务置 done、写审计
    H-->>L: ACP 推送结果
    L-->>U: 验收与汇总答复
```

关键判定：**任务是否完成以 `task.complete` 为准，不以轮次结束为准**。轮次结束只说明 worker 停下来等指令，任务仍是 `running`；超时则由调度器 `cancel` 后改派。

## 任务状态机与调度

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running: 调度器选中 worker 并 prompt
    queued --> cancelled: lead 撤回
    running --> done: task.complete
    running --> failed: 进程异常退出或超时耗尽重试
    running --> cancelled: lead 撤回或改派
    done --> [*]
    failed --> [*]
    cancelled --> [*]
```

调度规则：

- 选人顺序：能力标签匹配 → 空闲优先 → 负载更低者；没有匹配就排队等，不硬塞。
- 每个 worker 同一时刻只持有一个任务；占用信息由注册表维护，任务结束才释放。
- 超时与重试：达到截止时间先 `cancel`，按策略重试一次；仍失败则任务置 `failed` 并通知 lead 改派。
- 改派保留原任务的全部事件，新任务通过 `refs` 指回旧任务号，不覆盖历史。

## MCP 工具面

协议层只用 MCP 标准方法，不自定义：`initialize`（握手与能力协商）、`tools/list`（列工具）、`tools/call`（调用）、`notifications/cancelled`（取消调用）。自定义的是工具目录：

| 工具 | 调用方 | 参数 | 返回与副作用 |
| --- | --- | --- | --- |
| `agent.list` | lead | `capability`（可选） | 在册 Agent 的能力、忙闲、当前任务号，供选人 |
| `task.assign` | lead | `goal`、`acceptance`、`deadline`、`worker`（可选） | 建任务入队；不给 `worker` 时由调度器选人；返回任务号与状态 |
| `task.status` | lead / worker | `task_id` | 任务状态机当前值、最近事件、占用者 |
| `task.list` | lead | `state`、`worker`、`limit` | 任务清单，用于盘点在飞与积压 |
| `task.complete` | worker | `task_id`、`summary`、`refs` | 任务置 `done`，结果推给 lead，写审计；重复调用幂等 |
| `task.cancel` | lead | `task_id`、`reason` | 取消或改派前置动作，释放 worker |

工具面默认 stdio；启用 HTTP 传输时只绑 `127.0.0.1`。所有工具返回都带任务状态快照，worker 不需要额外的查询接口来判断自己该不该继续。

## ACP 调用面

| 方向 | 方法 | 用途 |
| --- | --- | --- |
| hub 发起 | `initialize` | 握手，拿对端能力声明 |
| hub 发起 | `session/new` | 建会话，注入 `mcpServers`、工作目录与系统提示 |
| hub 发起 | `session/prompt` | 派活，开一个轮次 |
| hub 发起 | `session/cancel` | 中断当前轮次（超时、改派、lead 撤回） |
| hub 发起 | `session/close` | 回收会话与进程 |
| hub 接收 | `session/update` | 流式进度：文本增量、工具调用、计划 |
| hub 接收 | `session/request_permission` | 权限协商，默认拒绝，按工具名与路径前缀白名单放行 |
| 可选 | `session/load`、`session/resume` | 仅当握手声明支持时使用，否则退化为「新轮次 + 任务摘要上下文」 |

## 状态、持久化与失败模式

- 内存：注册表（身份、能力、忙闲）、每个 worker 的当前任务与轮次句柄。
- 持久：SQLite 存任务、事件、结果；重启以库为准，内存重建。
- 凭据缺失启动即报错，不静默降级；进程异常退出把任务置 `failed` 并按策略改派；hub 崩溃时子进程随 stdio 关闭退出，重启后从库里恢复未完成任务并重投；权限请求默认拒绝；Agent 输出只当数据，绝不进系统指令。

## 当前实现

已实现：配置加载、领域模型、日志。占位：注册表、调度器、任务状态机、MCP 工具面、ACP 客户端、SQLite 存储、运行时装配与 `run` 命令。工具与方法的签名以上表为准，实现时不得私自改名。

## 推迟项

AI 聊天室相关的需求暂缓，不在本阶段架构内：房间与群聊、@ 待办与 `room.*` 工具、push/pull 双通道混合投递、历史消息拼装上下文。等任务编排稳定后单独设计；当前 Agent 间不直接通信，上下文通过 `task.assign` 参数与 `task.complete` 摘要传递。

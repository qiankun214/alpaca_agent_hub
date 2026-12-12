# alpaca_agent_hub 架构设计

> 一句话：hub 是常驻中枢进程，向下用 ACP（Agent Client Protocol，智能体客户端协议）拉起并驱动 Agent 子进程，向上用 MCP（Model Context Protocol，模型上下文协议）给这些 Agent 提供协作工具；全程标准输入输出，不监听端口。
> 完整规格见 [spec.md](spec.md)，速查见 [../AGENTS.md](../AGENTS.md)。本文是架构视图：整体结构、输入输出与处理、两条协议面的方法清单。

## 角色与边界

| 角色 | 是什么 | 硬约束 |
| --- | --- | --- |
| lead | 唯一面向用户的 Agent | 接任务、拆解、派活、汇总，是唯一出口 |
| worker | 被 hub 拉起的执行 Agent | 一个会话一次只跑一个 turn，不并发 |
| hub | 中枢进程 | 同时是 ACP 客户端、MCP 服务器、房间状态持有者 |

hub 只做三件事：**传话**（消息与事件转发）、**记账**（任务与待办状态）、**裁决**（权限与投递时机）。它不替 Agent 思考，也不替用户拍板。

## 整体架构

```mermaid
flowchart LR
    User["用户"] -->|"任务 / 追问"| Lead["lead 主 Agent<br/>唯一面向用户"]

    subgraph HUB["hub 进程（alpaca_agent_hub）"]
        MCP["MCP 服务端<br/>mcp_server/"]
        ACPC["ACP 客户端<br/>acp/"]
        REG["注册表<br/>在线 · 忙闲 · 能力"]
        ROOM["房间与待办<br/>hub/rooms.py"]
        DELIV["投递决策<br/>hub/delivery.py"]
        STORE["SQLite 存储<br/>hub/store.py"]
        MCP --> ROOM
        ROOM --> DELIV
        REG --> DELIV
        DELIV --> STORE
        DELIV --> ACPC
    end

    Lead -->|"MCP 工具调用<br/>task.assign · room.send"| MCP
    ACPC -->|"ACP session/prompt<br/>session/cancel"| W1["worker A"]
    ACPC -->|"ACP session/prompt"| W2["worker B"]
    W1 -->|"MCP room.reply<br/>task.complete"| MCP
    W2 -->|"MCP room.next<br/>room.send"| MCP
```

两条通道方向相反、职责不重叠：

- **下行 ACP**：hub 是客户端，Agent 是它拉起的子进程。建会话、派活、收流式进度、要权限、取消，都走 `session/*` 方法。
- **上行 MCP**：hub 是工具服务器，Agent 是客户端。发消息、拉未读、领任务、交结果、查状态，都走工具调用。
- 分两条而不是复用一条，是因为「谁主动」不同：派活天然由编排方发起（ACP 的模型），Agent 主动找人天然是工具调用（MCP 的模型）。Agent 进程只看得见自己的 stdio 与工具面，看不见房间，消息必须经 hub 中转。

## 输入、处理、输出

| 层 | 输入 | 处理 | 输出 |
| --- | --- | --- | --- |
| 人机面 | 用户的自然语言 | 由 lead 自己的宿主客户端负责，hub 不介入 | 自然语言答复与进度 |
| 上行 MCP | lead / worker 的工具调用 | 身份与权限校验 → 消息入库分配 `seq` → 生成或闭环待办 → 更新任务状态 → 计算未读快照 | 工具结果（统一带 `unread` 字段） |
| 下行 ACP | JSON-RPC 响应、`session/update` 通知、`session/request_permission` 请求 | 事件归一化 → 更新注册表忙闲 → 推进任务状态机 → 转发订阅者 | `session/prompt`、`session/cancel`、权限应答 |
| 持久层 | 配置、消息、任务 | SQLite 事务、序号分配、审计留痕 | 可重放的历史与恢复依据 |

数据流的一句话概括：**MCP 进、ACP 出、SQLite 兜底**。任何一条进来的消息先落库再决定投递，任何一次投递失败都退回队列而不是丢弃。

## 一次派活

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant L as lead（Agent）
    participant H as hub
    participant W as worker（Agent）

    U->>L: 下达任务
    L->>H: MCP task.assign(goal, deadline)
    H->>H: 按忙闲与能力选 worker，建任务并入队
    H->>W: ACP session/prompt
    W->>H: MCP room.next → 拿未读与上下文
    W->>H: MCP room.send(进展, @lead)
    H-->>L: ACP session/prompt（推送未读）
    W->>H: MCP task.complete(task_id, summary)
    H->>H: 任务置 done，写审计
    H-->>L: ACP 推送结果
    L-->>U: 汇总答复
```

关键判定：**任务是否完成以 `task.complete` 为准，不以轮次结束为准**。轮次结束只说明 worker 停下来等指令，任务仍是 `running`。

## 投递决策

```mermaid
flowchart TD
    M["新消息 / 待办"] --> S{"目标 Agent 状态"}
    S -->|"idle 空闲"| P["push：ACP session/prompt 开新轮次"]
    S -->|"running 运行中"| Q["入队，等下次 MCP 工具调用随结果附带"]
    S -->|"queued 排队"| Q
    S -->|"exited 已退出"| X["待办标超时，交回 lead 改派"]
    P --> OK["落库：seq 递增，清空未读"]
    Q --> OK
```

配套规则：每 Agent 一条串行队列一把锁；空闲推送合并同房间短时消息避免连开轮次；推送失败退回队列并计数，超阈值改派或报错；Agent 自己发的消息不回投自己。

## MCP 工具面

协议层只用 MCP 标准方法，不自定义：`initialize`（握手与能力协商）、`tools/list`（列工具）、`tools/call`（调用）、`notifications/cancelled`（取消长轮询）。自定义的是工具目录：

| 工具 | 调用方 | 参数 | 返回与副作用 |
| --- | --- | --- | --- |
| `room.send` | lead / worker | `room`、`recipients`、`kind`、`text`、`requires_reply`、`refs` | 消息入库并分配 `seq`；`requires_reply` 为真时为每个收件人生成待办 |
| `room.next` | worker | `timeout_s` | 长轮询取未读；超时返回空快照，不阻塞轮次结束 |
| `room.history` | lead / worker | `room`、`since_seq`、`limit`、`summary` | 增量消息或摘要视图，用于拼装上下文 |
| `room.reply` | worker | `mention_id`、`text` | 待办置 `replied`，同时作为一条 `reply` 消息广播 |
| `room.members` | lead | 无 | 成员列表与忙闲、能力标签，供选人 |
| `task.assign` | lead | `goal`、`deadline`、`worker`（可选） | 建任务入队；不给 `worker` 时由 hub 选人 |
| `task.complete` | worker | `task_id`、`summary`、`refs` | 任务置 `done`，结果推给 lead，写审计 |
| `task.status` | lead | `task_id` | 任务状态机当前值与最近事件 |

所有工具返回都带 `unread` 快照，这是「运行中的 Agent 顺带收信」的实现手段。工具面默认 stdio；启用 HTTP 传输时只绑 `127.0.0.1`。

## ACP 调用面

| 方向 | 方法 | 用途 |
| --- | --- | --- |
| hub 发起 | `initialize` | 握手，拿对端能力声明 |
| hub 发起 | `session/new` | 建会话，注入 `mcpServers`、工作目录与系统提示 |
| hub 发起 | `session/prompt` | 派活或推送消息，开一个轮次 |
| hub 发起 | `session/cancel` | 中断当前轮次（超时、改派、用户撤回） |
| hub 发起 | `session/close` | 回收会话与进程 |
| hub 接收 | `session/update` | 流式进度：文本增量、工具调用、计划 |
| hub 接收 | `session/request_permission` | 权限协商，默认拒绝，按工具名与路径前缀白名单放行 |
| 可选 | `session/load`、`session/resume` | 仅当握手声明支持时使用，否则退化为「新轮次 + 摘要上下文」 |

## 状态、持久化与失败模式

- 内存：注册表（在线、忙闲、能力）、每 Agent 的串行队列、进行中的轮次句柄。
- 持久：SQLite 存消息、任务、待办、审计；重启以库为准，内存重建。
- 凭据缺失启动即报错，不静默降级；`session` 失效标 `offline` 并重投未完成待办；hub 崩溃时子进程随 stdio 关闭退出，库里留待办供恢复；权限请求默认拒绝；Agent 输出只当数据，绝不进系统指令。

## 当前实现

已实现：配置加载、领域模型、房间与 @ 待办、投递决策、日志。占位：ACP 客户端、MCP 服务端与上表全部工具、SQLite 存储、运行时装配与 `run` 命令。工具与方法的签名以上表为准，实现时不得私自改名。

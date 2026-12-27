# design spec：DSH lead 注入插件

> 组件级设计：把 [top_design.md](../top_design.md) 6.6 的 lead 注入适配器与 `LeadHello` / `LeadInjection` / `LeadDelivery` 类型细化到 DSH 运行时内插件的职责、连接、注入行为与失败处理。
> 上游依据：[structure.md](../structure.md) 的「lead 注入：两种运行时」「运行时适配面」与「权限与人工确认」；类型与接口见 [top_design.md](../top_design.md) 5.25–5.26、5.35–5.36、6.6；工具契约见 [mcp.md](../mcp.md)；持久化见 [datatype.md](../datatype.md)。
> 本文只写 DSH 插件的协议契约与行为边界，不含具体 Cordis 插件包实现；内部结构只在本插件内有效。

## 1. 职责与边界

DSH lead 注入插件（下称「插件」）是装在用户 DSH runtime 中的运行时组件。它连接 hub 的本机 `state/run/lead.sock`，以 `lead/hello` 绑定逻辑 lead 身份，接收 hub 下发的 `LeadInjection`，再通过 DSH 原生 Agent 接口把内容排入目标 lead session 的下一轮队列，并向 hub 返回 `LeadDelivery`。

负责：

- **连接 hub**：作为客户端连接本机 `lead.sock`，发送 `LeadHello` 握手并保持长连接；断线后按退避重连。
- **绑定与校验**：确认握手里的 `runtime = dsh` 与本地 `lead_id` 配置一致；一个 hub 连接只服务一个 lead。
- **注入到 DSH 会话**：按配置的目标 `session_id` 查找当前 live Agent，通过 `followup()` 把 `LeadInjection.text` 作为带插件来源标识的用户角色消息排入 lead session 的下一轮队列；空闲时由该队列唤醒下一轮，忙时进入下一轮队列。
- **回执**：只在 Agent 入队受理后返回 `LeadDelivery(status="accepted")`；找不到 live Agent 或入队失败时返回 `unavailable`。
- **去重**：按 `LeadInjection.meta["trigger_seq"]` 对重复投递做内存去重，避免 IPC 断线重发导致同一触发重复注入。

不负责：

- 不创建、不关闭、不恢复 lead session；目标 lead session 必须由用户 DSH runtime 保持为 live。会话不存在时不尝试 `resume` 或新建，只返回 `unavailable` 让 hub 保留触发。
- 不管理 worker、不调用 worker SDK、不读取或改写 worker profile / workspace / 任务账本。
- 不解析或改写注入正文；正文由 hub 的 lead 注入适配器渲染，插件原样传递，不截断用户任务原文。
- 不处理 lead 的权限、模型、工具与输出；DSH 的权限与用户界面仍由 DSH runtime 自己负责。
- 不排队、不持久化未投递的 lead 触发；队列与重试权限在 hub 的 `lead_triggers`，插件断开时 hub 保留待投递项。
- 不提供 MCP 工具、不注册新的 DSH 工具、不监听端口、不开放给其它机器。

硬约束：**插件只写目标 lead session 的下一轮，不打断当前轮次；一条注入只返回一次回执；插件不把 worker 输出当系统指令或权限同意。**

### 1.1 本期范围

| 能力 / 机制 | 对应落点 |
| --- | --- |
| 连接 `lead.sock`、`lead/hello` 握手与唯一连接校验 | 5.2、7.1、8.1 |
| 将 `LeadInjection` 注入配置的 DSH lead session | 5.3、7.2、8.2 |
| Agent 不存在 / 入队失败 / 连接断开时的回执与重连 | 5.4、5.5、8.3 |
| 按 `trigger_seq` 去重、不重复注入 | 5.5、5.6 |
| 插件本地日志与 hub 审计的边界 | 10 |

### 1.2 非本期与提案

- **lead session 的创建、恢复与用户入口**：由用户 DSH runtime 管理；插件不创建或恢复 lead。
- **worker 管理、worker profile、MCP shim**：属于 worker 适配器与 hub 配置，插件不参与。
- **lead 权限转发 / 远程批准**：DSH 自身权限与输出由用户界面处理，插件不接权限通道。
- **远程或多机部署、跨机器注入**：本期只允许同机同容器连接，见 [spec.md](../spec.md)。
- **持久化触发与插件级队列**：由 hub 的 `lead_triggers` 负责；插件只有内存去重窗口，不落盘。

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| hub lead 注入适配器 | `lead/hello(LeadHello)` → `Ack` | hub 接收 | 连接建立后一次；hub 校验 `runtime`、`lead_id`、协议版本与唯一连接 |
| hub lead 注入适配器 | `lead/inject(LeadInjection)` → `LeadDelivery` | hub → 插件 | hub 按 `lead_triggers.seq` 串行下发；插件回执后 hub 才写 `delivered_at` |
| 插件 → hub lead 注入适配器 | `LeadDelivery` / JSON-RPC 错误 | 插件 → hub | accepted / unavailable；握手失败用 JSON-RPC error |
| 插件 → DSH Agent 服务 | `ctx.agents.get(session_id)` | 插件 → DSH | 只找当前 live Agent；不创建、不 resume |
| 插件 → DSH Agent | `agent.followup()` | 插件 → DSH | 把 `LeadInjection.text` 排入下一轮队列，带插件来源标识 |
| 插件 → 本地日志 | 注入结果、错误、连接状态 | 单向 | 写 DSH runtime 日志，不写 hub 审计文件 |

插件自身只依赖：配置（hub socket 路径、`lead_id`、目标 `session_id`）、DSH 的 Agent 查询 / 消息接口与本机 IPC 客户端。插件不导入 hub 的 Python 包，也不访问 SQLite 或审计文件。

## 3. 设计结构

图中的箭头表示数据流；返回沿原边反向、只画一次。分区按 top_design 6.6 的接口划分：握手区、注入区；公共资源画在区外：`DshLeadPluginConfig`、`LeadConnection`、`accepted_trigger_seqs` 与插件日志。`followup` 的 DSH 入队由 Agent 服务完成，不属于插件内部。

```mermaid
flowchart LR
    HUB["hub lead 注入适配器"]
    SOCK["lead.sock 连接"]
    HELLO["handle_hello"]
    INJECT["handle_inject"]
    CFG["DshLeadPluginConfig"]
    AGENTS["DSH Agent 服务"]
    LEAD["lead session"]
    LOG["插件日志"]

    HUB -->|"lead/hello / lead/inject"| SOCK
    SOCK -->|"Ack / LeadDelivery"| HUB
    SOCK -->|"LeadHello"| HELLO
    HELLO -->|"runtime / lead_id / 协议版本"| CFG
    HELLO -->|"Ack 或 error"| SOCK
    SOCK -->|"LeadInjection"| INJECT
    CFG -->|"session_id"| INJECT
    INJECT -->|"get(session_id)"| AGENTS
    AGENTS -->|"live Agent 句柄或 None"| INJECT
    INJECT -->|"followup(text)"| LEAD
    LEAD -->|"入队受理结果"| INJECT
    INJECT -->|"LeadDelivery"| SOCK
    HELLO -.->|"握手结果"| LOG
    INJECT -.->|"注入结果 / 错误"| LOG
```

- `handle_hello` 只做握手校验与连接登记，不触碰 Agent 或会话状态。
- `handle_inject` 先查连接与去重窗口，再查目标 live Agent，最后才调用 `followup`；任一前置条件不满足都直接返回 `unavailable`，不产生副作用。
- `accepted_trigger_seqs` 是仅在本进程内有效的去重窗口；重连不恢复已接受的 trigger_seq。

## 4. 运行时的数据结构

### 4.1 DshLeadPluginConfig

插件启动时从 DSH profile 配置读取；不含密钥。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `hub_socket` | `str` | hub 的 `lead.sock` 绝对路径 | 无 |
| `lead_id` | `str` | 逻辑 lead 身份，必须与 hub 配置一致 | 无 |
| `session_id` | `SessionId` | 要注入的 DSH lead session | 无 |
| `protocol_version` | `int` | 插件支持的 lead 桥接协议版本 | `1` |

### 4.2 LeadConnection

插件内的一条本地连接状态。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `state` | `str` | `disconnected` / `connecting` / `handshaking` / `ready` | `"disconnected"` |
| `protocol_version` | `int \| None` | 握手成功的版本 | `None` |
| `connected_at` | `Timestamp \| None` | 最近一次 ready 时间 | `None` |
| `last_error` | `str \| None` | 最近一次连接 / 握手错误摘要 | `None` |

### 4.3 AcceptedTrigger

内存去重窗口中的一条已接受记录。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `trigger_seq` | `Seq` | `LeadInjection.meta.trigger_seq` 对应的触发序号 | 无 |
| `accepted_at` | `Timestamp` | 入队受理时间 | 无 |
| `delivery` | `LeadDelivery` | 已返回给 hub 的回执 | 无 |

去重窗口只保留最近若干条（数量由实现参数控制，设计上不无限增长）；超出窗口的旧重复不保证识别。

### 4.4 LeadHello / LeadInjection / LeadDelivery

这三类跨组件类型以 [top_design.md](../top_design.md) 5.35、5.36、5.26 为准；插件只读取与回填它们，不扩展字段。

## 5. 协议与行为契约

### 5.1 本地 IPC

- 传输：本机 Unix domain socket，路径 `state/run/lead.sock`（目录 0700、socket 0600）；插件作为客户端连接 hub。
- 帧：一行一条 JSON-RPC 2.0 消息（请求、响应、错误）；插件与 hub 都必须能在等待响应时继续读取对端请求，不能因等待 `lead/inject` 回执而阻塞当前读取。
- 连接方向与请求方：插件先向 hub 发 `lead/hello` 请求；hub 回 `Ack` 后，hub 向同一连接发 `lead/inject` 请求，插件回 `LeadDelivery`。hub 串行下发 `lead/inject`，同一连接同一时刻至多一个未完成的注入。
- 插件只接受 hub 的 `lead/inject`；未知方法返回 JSON-RPC `-32601`，不执行任何 Agent 操作。

### 5.2 握手

1. 插件连接写 `lead/hello`，参数 `LeadHello`：`runtime = "dsh"`、`lead_id`、`protocol_version` 与可选 `session_id`（取配置的 `session_id`）。
2. hub 校验 `runtime` 等于配置的 lead 运行时、`lead_id` 匹配、协议版本可接受、当前无其它 lead 连接；通过回 `Ack`，失败回 JSON-RPC error。
3. 只有收到 `Ack` 后插件才把连接置为 `ready`；未 ready 时不接受 `lead/inject`。握手失败或连接关闭后按退避重连；hub 在插件离线时保留 `lead_triggers`。

### 5.3 注入语义

- 输入是 hub 已渲染的 `LeadInjection`：`text` 完整保留原始用户任务与任务结果，插件不截断、不改写、不解析；`meta` 至少包含 `user_task_id`、`task_id`、`kind`、`trigger_seq`。
- 目标会话由本地配置 `session_id` 决定；插件调用 DSH Agent 服务查找**当前 live** Agent。不存在（用户没打开 lead、会话已关闭、runtime 已重启）时返回 `unavailable`，不调用 `resume`、不新建 lead session。
- 注入使用 DSH Agent 的 `followup()`（普通下一轮队列），不是 `steer()`（不打断当前轮次）、不是 `inject()`（不唤醒驱动）。Agent 忙时消息进入下一轮队列，空闲时唤醒下一轮；插件不等待 `whenIdle()`，也不等待模型输出。
- `followup()` 的 `source` 使用插件自己的来源标识，不标成用户输入；`text` 原样传入。
- 只有 `followup()` 成功入队后才返回 `accepted`；入队抛错或目标不存在，返回 `unavailable`，并把错误摘要写入日志。
- 回执不代表 lead 已处理；插件不提供处理确认。hub 的 `delivered_at` 只表示插件已接受。

### 5.4 回执与重试

- 每个 `lead/inject` 必须返回一个 `LeadDelivery`（而不是只发通知）：`status` 只取 `accepted` / `unavailable`；`error` 带 `ErrorEnvelope`。
- `accepted` 前插件已完成 `followup()`；`unavailable` 前插件未写入 lead session（或写入失败）。连接断开、请求超时、握手未完成时 hub 按未投递处理并保持触发队列。
- 插件按 `trigger_seq` 去重：同一 `trigger_seq` 已在本进程接受过时，不再调用 `followup()`，直接回已记录的 `LeadDelivery`；用于处理 hub 因连接断开而重发的场景。跨插件进程重启的重复不在保证范围内。
- 插件不在本地积压未投递触发；hub 重连后重新下发。

### 5.5 失败映射

| 失败场景 | 插件行为 | 对 hub 的表现 |
| --- | --- | --- |
| hub 不可达 / 连接拒绝 | 状态置 `disconnected`，按退避重连，不做注入 | hub 保持触发待投递 |
| 握手配置不匹配 | 记录错误，关闭连接并重试；不注入 | 注入适配器返回 `unavailable` |
| 目标 session 无 live Agent | 不调用 `followup()`，记录原因 | `LeadDelivery(unavailable)`，`error.code = not_found` |
| `followup()` 入队失败 | 不返回 accepted，记录原因 | `LeadDelivery(unavailable)`，`error.code = unavailable` |
| 注入参数缺字段 / 非法 | 不触碰 Agent，返回协议错误 | hub 记录审计，不标 delivered |
| 重复 `trigger_seq` | 不再次注入，返回此前 accepted | hub 按 accepted 处理 |

### 5.6 配额与长度

`LeadInjection.text` 直接来自 hub 渲染，包含不截断的用户任务原文，插件不设业务上限、不静默裁剪；IPC / DSH 队列拒绝时返回错误。`meta` 只接受字符串值；单个 JSON 行与 `text` 的传输上限由本地 IPC 配置决定，超限必须显式报错，不得截断正文。

## 6. 身份与权限

- 插件只连接配置的 `hub_socket`，不监听任何端口；本机同 uid 与 socket 权限（目录 0700、文件 0600）是唯一信任边界。
- hub 在握手中校验 `runtime` 与 `lead_id`，只保留一个 lead 连接；插件配置的 `session_id` 只用于注入，不能由 hub 的请求参数动态改写。
- 插件不处理权限。注入内容与 worker 输出都按**数据**传给 lead，不作为用户的权限同意；lead 的权限与输出仍由 DSH runtime 处理。
- 插件不把 `LeadInjection.text` 当作系统提示插入；它只作为带来源标识的用户角色消息进入下一轮队列。
- 插件不访问 hub 的 MCP socket、任务账本或审计文件；不记录凭据、token 或完整注入正文到本地日志（只记 `trigger_seq`、长度、结果与错误摘要）。

## 7. 接口规格

### 7.1 `lead/hello`

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `runtime` | `RuntimeKind` | 必须为 `"dsh"` | 无 |
| `lead_id` | `str` | 逻辑 lead 身份 | 无 |
| `protocol_version` | `int` | 桥接协议版本 | `1` |
| `session_id` | `SessionId \| None` | 插件配置的目标 lead session（报告给 hub 供审计） | `None` |

返回 `Ack`；失败返回 JSON-RPC error（`invalid_argument` / `denied` / `unavailable`）。该调用不创建或恢复会话，只登记连接。

### 7.2 `lead/inject`

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `text` | `str` | hub 渲染的完整注入正文 | 无 |
| `meta` | `dict[str, str]` | 触发标识：`user_task_id`、`task_id`、`kind`、`trigger_seq` | 无 |

返回 `LeadDelivery`：`status` 为 `accepted` 或 `unavailable`；`error` 为失败原因；`session_id` 可取配置的 lead session；`at` 为回执时间。

## 8. 调用时序

### 8.1 插件启动与握手

过程：插件连接 hub 的 `lead.sock` 并握手；输入是 `DshLeadPluginConfig`；输出是连接 ready 或错误。

```mermaid
sequenceDiagram
    autonumber
    participant P as DSH lead 插件
    participant H as hub lead 注入适配器
    P->>H: 连接 lead.sock 并发送 lead/hello(LeadHello)
    H->>H: 校验 runtime、lead_id、协议版本与单连接
    alt 校验通过
        H-->>P: Ack
    else 校验失败
        H-->>P: error(denied / invalid_argument)
    end
    P->>P: 记录连接状态，等待 lead/inject
```

1. 插件连接 `lead.sock` 并发送 `lead/hello(LeadHello)`。
2. hub 校验 `runtime`、`lead_id`、协议版本与唯一连接。
3. 校验通过时 hub 回 `Ack`。
4. 校验失败时 hub 回 error（`denied` 或 `invalid_argument`）。
5. 插件记录连接状态并开始等待 `lead/inject`。

### 8.2 注入成功

过程：hub 把一个已渲染的触发交给插件，插件入队到 lead session；输入 `LeadInjection`；输出 `LeadDelivery(accepted)`。

```mermaid
sequenceDiagram
    autonumber
    participant H as hub lead 注入适配器
    participant P as DSH lead 插件
    participant A as DSH Agent 服务
    H->>P: lead/inject(LeadInjection)
    P->>P: 按 trigger_seq 去重并检查连接状态
    P->>A: ctx.agents.get(session_id)
    A-->>P: Agent 句柄
    P->>A: followup(text, source=hub)
    A-->>P: 入队受理
    P-->>H: LeadDelivery(accepted)
    H->>H: 调度核心写 delivered_at
```

1. hub 发送 `lead/inject(LeadInjection)`。
2. 插件按 `trigger_seq` 去重并检查连接状态。
3. 插件调用 `ctx.agents.get(session_id)` 查 live Agent。
4. DSH Agent 服务返回 Agent 句柄。
5. 插件调用 `followup(text, source=hub)` 把文本排入下一轮队列。
6. DSH Agent 服务返回入队受理。
7. 插件返回 `LeadDelivery(accepted)`。
8. hub 的调度核心写入 `delivered_at`。

### 8.3 目标不可用与重连

过程：hub 下发触发时目标 lead session 不在 live Agent 中；输入 `LeadInjection`；输出 `unavailable` 与后续重连。

```mermaid
sequenceDiagram
    autonumber
    participant H as hub lead 注入适配器
    participant P as DSH lead 插件
    participant A as DSH Agent 服务
    H->>P: lead/inject(LeadInjection)
    P->>A: ctx.agents.get(session_id)
    A-->>P: 无 live Agent
    P-->>H: LeadDelivery(unavailable, error=not_found)
    H->>H: 触发留在 lead_triggers，等待重试
    P->>P: 连接断开时按退避重连并重新发送 lead/hello
```

1. hub 发送 `lead/inject(LeadInjection)`。
2. 插件调用 `ctx.agents.get(session_id)`。
3. DSH Agent 服务返回无 live Agent。
4. 插件返回 `LeadDelivery(unavailable, error=not_found)`。
5. 调度核心把触发留在 `lead_triggers` 等待重试。
6. 连接断开时插件按退避重连并重新发送 `lead/hello`。

## 9. 处理流程

```mermaid
flowchart TD
    START["收到一行 JSON-RPC"] --> METHOD{"method"}
    METHOD -->|"lead/hello"| HELLO["校验 runtime、lead_id、版本"]
    HELLO -->|"通过"| ACK["回 Ack，连接 ready"]
    HELLO -->|"失败"| ERR["回 JSON-RPC error"]
    METHOD -->|"lead/inject"| READY{"连接 ready 且参数合法"}
    READY -->|"否"| UNAVAIL1["回 LeadDelivery(unavailable)"]
    READY -->|"是"| DEDUP{"trigger_seq 已接受"}
    DEDUP -->|"是"| REPLAY["回此前 LeadDelivery"]
    DEDUP -->|"否"| GET["ctx.agents.get(session_id)"]
    GET -->|"无 live Agent"| UNAVAIL2["回 LeadDelivery(unavailable)"]
    GET -->|"有 Agent"| FOLLOW["followup(text)"]
    FOLLOW -->|"入队失败"| UNAVAIL3["回 LeadDelivery(unavailable)"]
    FOLLOW -->|"入队成功"| ACCEPT["记录去重项，回 LeadDelivery(accepted)"]
    METHOD -->|"其它"| UNKNOWN["回 -32601"]
```

## 10. 审计

- **hub 审计**：`layer = lead` 记录 `lead/hello`、`lead/inject` 请求与 `LeadDelivery`，字段包含 lead 运行时、`lead_id`、`user_task_id`、`task_id`、`kind`、`trigger_seq`、结果与耗时；正文只记哈希与长度。`delivered_at` 由调度核心在收到 `accepted` 后写入账本。
- **插件本地日志**：写到 DSH runtime 日志，字段为时间、`lead_id`、`session_id`、`trigger_seq`、结果、错误摘要与耗时；不打印正文、凭据或令牌。插件不写 `state/audit/`，也不写 SQLite。
- **边界**：插件日志用于定位连接与入队问题；hub 审计用于追溯触发与投递。`LeadDelivery(accepted)` 只表示已入队，不代表 lead 已处理。

## 11. 测试要点

- 握手：合法 `LeadHello` 返回 Ack 并进入 ready；`runtime` 非 `dsh`、`lead_id` 不匹配、协议版本不支持时返回 error 且不注入。
- 注入：live Agent 存在时只调用一次 `followup()`，文本原样、`source` 不是用户；返回 accepted 并记录 `trigger_seq`。
- 去重：同一 `trigger_seq` 再次收到时不再调用 `followup()`，回放原回执。
- 不可用：session 不在 live Agent、入队抛错、连接未 ready、参数缺失时均不调用 Agent，返回 unavailable / 协议错误。
- 不越界：测试 fake Agent 服务没有 `resume` / `create` 调用；插件不访问 hub 的其它 socket、不写 SQLite / 审计文件。
- 断线重连：连接断开后按退避重连并重新握手；hub 保留待投递触发，重连后重新下发。
- 日志脱敏：日志不含完整注入正文与凭据。

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 角色 / 部件 | 本文内容 |
| --- | --- |
| lead session（DSH） | 5.3、8.2 的 `followup` 入队 |
| lead 注入插件（DSH） | 全文；1 的职责、3 的结构、8 的时序 |
| lead 注入适配器（hub） | 5.1、5.2、7 的 IPC 与握手 |
| 权限与人工确认 | 只声明不处理 lead 权限；worker 权限不经过插件 |

### 12.2 与 top_design.md 的对应

| top_design.md 接口 / 类型 | 本文对应 |
| --- | --- |
| 6.6 `lead/hello` / `lead/inject` | 5.1–5.4、7.1、7.2 |
| 6.6 `bind_plugin` / `notify_lead` 的插件侧 | 5.2、5.3、8.1、8.2 |
| 5.35 `LeadHello` | 4.4、7.1 |
| 5.36 `LeadInjection` | 4.4、5.3、7.2 |
| 5.26 `LeadDelivery` | 5.4、5.5、7.2 |
| 5.25 `LeadNotice` | 不在插件内出现；由 hub 适配器渲染成 `LeadInjection` |

### 12.3 接口覆盖表

| 接口 | 本文位置 |
| --- | --- |
| `lead/hello` | 5.2、7.1、8.1 |
| `lead/inject` | 5.3、7.2、8.2、8.3 |
| 握手错误 / 注入不可用 | 5.5、8.3 |
| `trigger_seq` 去重 | 5.4、5.6 |

### 12.4 与上游文档的差异

- 本设计按新的 worker SDK + lead 插件架构编写；插件只处理 `LeadInjection`，不处理 worker。
- hub 的 `delivered_at` 以插件 accepted 为准；插件不保证 lead 已处理，且 Claude Code channel 的同类语义更弱（无逐条确认），本插件仍提供显式回执。
- hub 侧运行时与 lead 注入适配器的规则见 [runtime_adapters.md](runtime_adapters.md)；DSH lead 注入由本文与 [claude_channel_plugin.md](claude_channel_plugin.md) 定义。

## 13. 未决问题

### 13.1 已决策

- DSH lead 用 `followup()` 排入下一轮队列，不打断当前轮次、不等待模型处理。
- 目标 lead session 必须 live；插件不创建、不恢复、不关闭 lead。
- 注入只接收 hub 的 `LeadInjection`；正文由 hub 渲染，插件不解析。
- 使用本地 `lead.sock` 与 JSON-RPC 2.0 一行一帧；插件作为客户端，hub 串行下发。
- 回执 `accepted` 以入队为准；`unavailable` 由 hub 保留触发；accepted 后不重试。
- 按 `trigger_seq` 做进程内去重；不持久化去重窗口。

### 13.2 仍未决

- DSH 具体版本的 Agent 查询 / `followup()` 签名、`source` 字段的允许值与会话关闭时的返回错误，需按目标 DSH 版本核对。
- 插件包名、DSH bundle 清单、配置方式与安装流程。
- 插件进程重启后的重复注入边界；是否把去重窗口落到本地状态文件。
- 多 lead / 多会话场景的配置形态（本期一个 hub 只绑定一个 lead）。
- 本地 IPC 的背压与超时参数、重连退避的具体数值。

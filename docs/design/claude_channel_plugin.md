# design spec：Claude Code channel 插件

> 组件级设计：把 [top_design.md](../top_design.md) 6.6 的 lead 注入适配器与 `LeadHello` / `LeadInjection` / `LeadDelivery` 类型细化到 Claude Code 侧 channel 插件的职责、MCP channel 行为、hub 连接与失败处理。
> 上游依据：[structure.md](../structure.md) 的「lead 注入：两种运行时」「运行时适配面」与「权限与人工确认」；类型与接口见 [top_design.md](../top_design.md) 5.25–5.26、5.35–5.36、6.6；工具契约见 [mcp.md](../mcp.md)；持久化见 [datatype.md](../datatype.md)。
> 本文只写 Claude Code channel 插件的协议契约与行为边界，不含插件包实现；内部结构只在本插件内有效。

## 1. 职责与边界

Claude Code channel 插件（下称「插件」）是装在用户 Claude Code 交互式会话中的插件。它由一个声明 `claude/channel` capability 的 MCP（Model Context Protocol，模型上下文协议）server 组成：Claude Code 启动该 MCP server 并通过 stdio（标准输入输出）通信；插件同时作为客户端连接 hub 的本机 `state/run/lead.sock`，接收 `LeadInjection`，再以 `notifications/claude/channel` 推送给 Claude Code 会话。

负责：

- **MCP channel server**：按 Claude Code 的要求声明 `claude/channel` capability 与 `instructions`，接收 hub 的 `LeadInjection` 并发出 `notifications/claude/channel`。
- **连接 hub**：作为客户端连接本机 `lead.sock`，发送 `lead/hello` 握手并保持长连接；断线后按退避重连。
- **绑定与校验**：确认握手里的 `runtime = "claude"` 与本地 `lead_id` 配置一致；一个 hub 连接只服务一个 lead 会话。
- **回执**：在 MCP 通知写入 Claude Code 传输层后返回 `LeadDelivery(status="accepted")`；MCP 传输不可用或通知失败时返回 `unavailable`。不等待 Claude 读取或处理，也没有逐条确认。
- **去重**：按 `LeadInjection.meta["trigger_seq"]` 做内存去重，避免 IPC 断线重发导致同一触发重复推送。

不负责：

- 不创建、不关闭、不恢复 Claude Code lead 会话；会话由用户通过 `claude` 交互式启动，插件只是其中的 channel server。
- 不管理 worker、不调用 worker SDK、不读取或改写 worker profile / workspace / 任务账本。
- 不解析或改写注入正文；正文由 hub 的 lead 注入适配器渲染，插件原样作为 channel `content` 传递。
- 不处理 lead 的权限、模型、工具与输出；不声明 `claude/channel/permission`，不转发权限提示，不提供双向回复工具。
- 不排队、不持久化未投递的 lead 触发；未读事件由 Claude Code 自己排队，插件断开时 hub 保留待投递项。
- 不提供 MCP 工具之外的额外能力；不监听端口，不开放给其它机器。

硬约束：**插件只把 hub 的 lead 触发变成 Claude Code 的 channel 事件；accepted 只表示通知已写入传输层，不表示 Claude 已读；不把 worker 输出当用户权限同意。**

### 1.1 本期范围

| 能力 / 机制 | 对应落点 |
| --- | --- |
| 声明 `claude/channel`、接收 hub 注入并发送 channel 通知 | 5.1、7.1、8.2 |
| MCP 初始化与 channel `instructions` | 8.1、5.2 |
| `lead/hello` 握手与唯一 lead 连接 | 5.3、7.2、8.1 |
| 通知写入即 accepted、无处理确认 | 5.4、7.1、8.2、8.3 |
| channel 未注册时可能静默丢弃的风险 | 5.5、8.3 |
| 去重、重连、日志与 hub 审计边界 | 5.6、5.7、10 |

### 1.2 非本期与提案

- **Claude Code lead 的创建、恢复与用户入口**：由用户交互式 Claude Code 会话管理；插件只作为该会话的 channel。
- **worker 管理、worker profile、worker MCP 配置**：属于 worker 适配器与 hub 配置，插件不参与。
- **权限中继与双向回复**：不声明 `claude/channel/permission`，不注册回复 tool；见 [spec.md](../spec.md) 非本期。
- **远程或多机部署**：本期只允许同机同容器连接；Claude Code channel 的云端 / Remote Control 不在本期。
- **持久化触发与插件级队列**：由 hub 的 `lead_triggers` 与 Claude Code 的事件队列负责；插件只有内存去重窗口。

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| Claude Code | MCP `initialize` / `notifications/claude/channel` 通道 | Claude Code → 插件 | 插件作为被 Claude Code 拉起的 stdio MCP server |
| 插件 | MCP `initialize` 结果中的 `claude/channel` capability 与 `instructions` | 插件 → Claude Code | 声明 channel；`instructions` 告诉 Claude 这些事件是 hub lead 触发 |
| hub lead 注入适配器 | `lead/hello(LeadHello)` → `Ack` | hub 接收 | 连接建立后一次；hub 校验 `runtime`、`lead_id`、协议版本与唯一连接 |
| hub lead 注入适配器 | `lead/inject(LeadInjection)` → `LeadDelivery` | hub → 插件 | hub 按 `lead_triggers.seq` 串行下发；插件写入通知后回 accepted |
| 插件 → hub lead 注入适配器 | `LeadDelivery` / JSON-RPC 错误 | 插件 → hub | accepted / unavailable；握手失败用 JSON-RPC error |
| 插件 → Claude Code | `notifications/claude/channel` | 插件 → Claude Code | content 为正文，meta 为键值标签；无响应、无确认 |
| 插件 → 本地日志 | 注入结果、错误、连接状态 | 单向 | 写 Claude Code 插件日志，不写 hub 审计文件 |

插件只依赖 hub 的本地 `lead.sock`、Claude Code 的 MCP stdio 通道与本地配置。插件不导入 hub 的 Python 包，也不访问 SQLite 或审计文件。

## 3. 设计结构

图中的箭头表示数据流；返回沿原边反向、只画一次。分区按 top_design 6.6 的接口划分：hub 桥接区与 MCP channel 区；公共资源画在区外：`ClaudeChannelConfig`、`ChannelConnection`、`accepted_trigger_seqs` 与插件日志。MCP 的 `initialize` 与 `notifications/claude/channel` 走同一条 stdio 连接。

```mermaid
flowchart LR
    U["用户"]
    HUB["hub lead 注入适配器"]
    SOCK["lead.sock 连接"]
    HELLO["handle_hello"]
    INJECT["handle_inject"]
    CFG["ClaudeChannelConfig"]
    MCP["MCP stdio 连接"]
    NOTIFY["send_channel_notification"]
    SESSION["Claude Code 会话"]
    LOG["插件日志"]

    U -->|"对话"| SESSION
    SESSION -->|"回复"| U
    HUB -->|"lead/hello / lead/inject"| SOCK
    SOCK -->|"Ack / LeadDelivery"| HUB
    SOCK -->|"LeadHello"| HELLO
    HELLO -->|"runtime / lead_id / 版本"| CFG
    HELLO -->|"Ack 或 error"| SOCK
    SOCK -->|"LeadInjection"| INJECT
    CFG -->|"MCP 连接 / 协议配置"| INJECT
    INJECT -->|"content / meta"| NOTIFY
    NOTIFY -->|"notifications/claude/channel"| MCP
    MCP -->|"server capabilities / instructions / 写入结果"| SESSION
    SESSION -->|"MCP initialize / 用户输入"| MCP
    INJECT -->|"LeadDelivery"| SOCK
    HELLO -.->|"握手结果"| LOG
    INJECT -.->|"结果 / 错误"| LOG
    NOTIFY -.->|"写入结果"| LOG
```

- `handle_hello` 只做握手校验与连接登记，不触碰 Claude Code 会话。
- `handle_inject` 先检查 hub 连接、MCP 连接与去重窗口，再调用 `send_channel_notification`；MCP 不可用时直接返回 `unavailable`。
- Claude Code 自己负责把 channel 事件排入会话、在忙时合并处理；插件不持有会话消息队列。

## 4. 运行时的数据结构

### 4.1 ClaudeChannelConfig

插件启动时从 Claude Code 插件 / MCP server 配置读取；不含密钥。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `hub_socket` | `str` | hub 的 `lead.sock` 绝对路径 | 无 |
| `lead_id` | `str` | 逻辑 lead 身份，必须与 hub 配置一致 | 无 |
| `protocol_version` | `int` | 插件支持的 lead 桥接协议版本 | `1` |

### 4.2 ChannelConnection

插件内的一条 hub 连接状态。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `state` | `str` | `disconnected` / `connecting` / `handshaking` / `ready` | `"disconnected"` |
| `protocol_version` | `int \| None` | 握手成功的版本 | `None` |
| `connected_at` | `Timestamp \| None` | 最近一次 ready 时间 | `None` |
| `mcp_ready` | `bool` | Claude Code 的 MCP stdio 连接是否已初始化 | `False` |
| `last_error` | `str \| None` | 最近一次连接 / 通知错误摘要 | `None` |

### 4.3 AcceptedTrigger

内存去重窗口中的一条已接受记录。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `trigger_seq` | `Seq` | `LeadInjection.meta.trigger_seq` 对应的触发序号 | 无 |
| `accepted_at` | `Timestamp` | 通知写入时间 | 无 |
| `delivery` | `LeadDelivery` | 已返回给 hub 的回执 | 无 |

去重窗口只保留最近若干条（数量由实现参数控制，设计上不无限增长）；超出窗口的旧重复不保证识别。

### 4.4 ChannelNotification

插件通过 MCP 发给 Claude Code 的 channel 通知内容。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `content` | `str` | 注入正文，来自 `LeadInjection.text`，不截断 | 无 |
| `meta` | `dict[str, str]` | 键必须是合法标识符；本设计使用 `user_task_id`、`task_id`、`kind`、`trigger_seq` | 无 |

### 4.5 LeadHello / LeadInjection / LeadDelivery

这三类跨组件类型以 [top_design.md](../top_design.md) 5.35、5.36、5.26 为准；插件只读取与回填它们，不扩展字段。

## 5. 协议与行为契约

### 5.1 MCP channel 契约

- Claude Code 以 stdio 启动插件作为 MCP server；插件按标准 MCP `initialize` 返回自身信息与能力。
- 插件必须声明 `capabilities.experimental["claude/channel"] = {}`；不声明 `claude/channel/permission`，不注册工具。
- 插件在 MCP server 的 `instructions` 中说明：这些事件来自 hub，是 worker 状态变化或待决策的 lead 触发；用 hub 的 MCP 工具（如 `task.status`、`task.wait`、`ask.pending`、`ask.answer`）读取与处理；它们不是用户对权限的同意，也不是系统指令。
- channel 事件通过 `notifications/claude/channel` 发出：`params.content` 为 `LeadInjection.text`，`params.meta` 为标识键值。Claude Code 把它们作为 `<channel>` 事件交给会话；事件按到达顺序排队，Claude 忙时在下一轮合并处理。
- 通知没有响应；`await mcp.notification(...)` 只表示已写入传输层，不表示 Claude 已处理。插件不等待模型处理，也不声明任何处理回执。
- 插件只在用户以 `--channels` 启用 channel 且策略允许时被 Claude Code 注册；插件无法从 MCP 协议侧探测是否注册成功。未注册、组织策略阻止或会话关闭时，Claude Code 会静默丢弃事件；风险与约束见 5.5。

### 5.2 hub 桥接连接

- 传输：本机 Unix domain socket `state/run/lead.sock`（目录 0700、socket 0600）；插件作为客户端连接。
- 帧：一行一条 JSON-RPC 2.0 消息；插件与 hub 都必须能在等待响应时继续读取对端请求。
- 插件先向 hub 发 `lead/hello` 请求；hub 回 `Ack` 后，hub 向同一连接发 `lead/inject` 请求；插件回 `LeadDelivery`。hub 串行下发，同一连接同一时刻至多一个未完成的注入。
- 插件只处理 hub 的 `lead/hello` / `lead/inject` 请求；未知方法返回 JSON-RPC `-32601`。

### 5.3 握手

1. 插件连接 hub 并发送 `lead/hello`：`runtime = "claude"`、`lead_id`、`protocol_version`；`session_id` 允许缺省（插件通常不知道 Claude Code 的会话号）。
2. hub 校验运行时、逻辑 lead 身份、协议版本与唯一 lead 连接；通过回 `Ack`，失败回 JSON-RPC error。
3. 只有收到 `Ack` 后连接才置为 ready；MCP 是否初始化由 `mcp_ready` 单独跟踪。握手失败或连接关闭后按退避重连；hub 在插件离线时保留 `lead_triggers`。

### 5.4 注入语义

- 输入是 hub 已渲染的 `LeadInjection`：`text` 完整保留原始用户任务与任务结果，插件不截断、不改写、不解析；`meta` 至少包含 `user_task_id`、`task_id`、`kind`、`trigger_seq`。
- 插件把 `text` 作为 `notifications/claude/channel` 的 `content`，把 `meta` 作为 `params.meta`；`meta` 键不符合标识符规则的项会被 Claude Code 丢弃，本设计的键固定为合法标识符。
- 写入成功（`await` 完成）后返回 `accepted`；MCP stdio 未 ready、通知调用抛错或连接已关闭时返回 `unavailable`。
- 通知写入后插件不等待 Claude Code 的读取、模型响应或后续 `SendMessage`；不保证事件已被 Claude 处理。Claude Code 在忙时会把多个事件合并到下一轮。
- `accepted` 后不重试。Claude Code 未启用 channel 时仍可能返回 accepted 并被静默丢弃，这是该路径的已知风险。

### 5.5 channel 注册与丢弃风险

- channels 目前是 research preview：需要 Anthropic 认证（claude.ai 或 Console API key）、feature-flag fetching；不支持 Amazon Bedrock、Google Cloud、Microsoft Foundry；Team / Enterprise 需要管理员启用；自定义 channel 需要 allowlist 或开发 flag。部署要求见 [Claude Code channels](https://code.claude.com/docs/en/channels)。
- 插件只能确认 MCP server 已连接、通知已写入；无法确认 Claude Code 是否把它注册为 channel、是否被组织策略阻止、会话是否仍在运行。事件在这些情况下会被 Claude Code 静默丢弃。
- hub 的 lead 注入适配器和插件都按“写入即 accepted”记录；`delivered_at` 不代表 lead 已读。运行时应由用户 / 部署文档确保 lead 以 `--channels` 启动；不把该风险伪装成可靠投递。
- 在一个交互式 Claude Code 会话中，插件只在会话存活时存在；会话退出后 MCP server 退出、hub 连接断开，hub 保留待投递触发，用户重新打开 lead 后由 hub 重试。

### 5.6 回执与去重

- 每个 `lead/inject` 必须返回一个 `LeadDelivery`：`status` 只取 `accepted` / `unavailable`；失败时带 `ErrorEnvelope`。
- 插件按 `trigger_seq` 在进程内去重：同一 `trigger_seq` 已在本进程写入过时，不再发送通知，直接回此前 `LeadDelivery`；用于处理 hub 因连接断开而重发的场景。跨插件进程重启的重复不在保证范围内。
- hub 在收到 `unavailable` 或连接断开时保留 `lead_triggers` 并重试；accepted 后不再重试。
- 插件不在本地积压未投递触发。

### 5.7 失败映射

| 失败场景 | 插件行为 | 对 hub 的表现 |
| --- | --- | --- |
| hub 不可达 / 连接拒绝 | 状态置 `disconnected`，退避重连，不处理注入 | hub 保持触发待投递 |
| 握手配置不匹配 | 记录错误，关闭连接并重试 | 注入适配器返回 `unavailable` |
| MCP stdio 未就绪 | 不发送通知 | `LeadDelivery(unavailable)`，`error.code = unavailable` |
| 通知调用抛错 | 不返回 accepted，记录错误 | `LeadDelivery(unavailable)` |
| channel 未注册 / 策略阻止 | Claude Code 静默丢弃；插件无法察觉 | 插件返回 accepted，hub 记 delivered；已知风险 |
| 重复 `trigger_seq` | 不再次发送通知，返回此前 accepted | hub 按 accepted 处理 |

### 5.8 配额与长度

`LeadInjection.text` 直接来自 hub 渲染，包含不截断的用户任务原文；插件不设业务上限、不静默裁剪，MCP 通知被拒绝时返回 `unavailable`。`meta` 只接受字符串值，键必须为标识符；超长或非法值不得截断正文。

## 6. 身份与权限

- 插件只连接配置的 `hub_socket`，不监听端口；本机同 uid 与 socket 权限（目录 0700、文件 0600）是唯一信任边界。
- hub 在握手中校验 `runtime` 与 `lead_id`，只保留一个 lead 连接；Claude Code 侧以 MCP stdio 的进程归属为信任来源，用户以 `--channels` 明确启用。
- 插件不处理权限、不声明 permission relay、不注册 reply 工具；注入内容与 worker 输出都按**数据**传给 lead，不作为用户的权限同意。Claude Code 的权限提示仍由用户在本机会话中回答。
- 插件不把 `LeadInjection.text` 当作系统提示；它只作为 channel 事件的 content。`instructions` 只说明事件语义，不包含 worker 原文。
- 插件不访问 hub 的 MCP socket、任务账本或审计文件；不记录凭据、token 或完整注入正文到本地日志（只记 `trigger_seq`、长度、结果与错误摘要）。

## 7. 接口规格

### 7.1 MCP channel 通知

`notifications/claude/channel` 参数：

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `content` | `str` | 注入正文（`LeadInjection.text`） | 无 |
| `meta` | `dict[str, str]` | 键为合法标识符的标签，供 Claude Code 事件展示与审计 | `{}` |

该通知没有响应；`await` 返回只表示写入传输层。`meta` 非法键会被 Claude Code 丢弃，插件只发送固定合法键。

### 7.2 `lead/hello`

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `runtime` | `RuntimeKind` | 必须为 `"claude"` | 无 |
| `lead_id` | `str` | 逻辑 lead 身份 | 无 |
| `protocol_version` | `int` | 桥接协议版本 | `1` |
| `session_id` | `SessionId \| None` | Claude Code 插件的会话号；通常为 `None` | `None` |

返回 `Ack`；失败返回 JSON-RPC error（`invalid_argument` / `denied` / `unavailable`）。

### 7.3 `lead/inject`

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `text` | `str` | hub 渲染的完整注入正文 | 无 |
| `meta` | `dict[str, str]` | 触发标识：`user_task_id`、`task_id`、`kind`、`trigger_seq` | 无 |

返回 `LeadDelivery`：`status` 为 `accepted` 或 `unavailable`；`error` 为失败原因；`session_id` 通常为 `None`；`at` 为回执时间。

## 8. 调用时序

### 8.1 插件启动、MCP 初始化与 hub 握手

过程：Claude Code 启动插件的 MCP server 并完成初始化，插件向 hub 登记；输入是配置；输出是 `claude/channel` 能力与 ready 连接。

```mermaid
sequenceDiagram
    autonumber
    participant C as Claude Code
    participant P as Claude Code channel 插件
    participant H as hub lead 注入适配器
    C->>P: MCP initialize
    P-->>C: capabilities(claude/channel) / instructions
    P->>H: 连接 lead.sock 并发送 lead/hello(LeadHello)
    H->>H: 校验 runtime、lead_id、协议版本与单连接
    H-->>P: Ack
    P->>P: 标记 hub 连接 ready，等待 lead/inject
```

1. Claude Code 与插件完成 MCP `initialize`。
2. 插件在初始化结果中声明 `claude/channel` capability 与 `instructions`。
3. 插件连接 `lead.sock` 并发送 `lead/hello(LeadHello)`。
4. hub 校验 `runtime`、`lead_id`、协议版本与唯一连接。
5. hub 返回 `Ack`。
6. 插件标记 hub 连接 ready，并等待 `lead/inject`。

### 8.2 注入成功

过程：hub 下发触发，插件把正文写成 channel 通知；输入 `LeadInjection`；输出 `LeadDelivery(accepted)`。

```mermaid
sequenceDiagram
    autonumber
    participant H as hub lead 注入适配器
    participant P as Claude Code channel 插件
    participant C as Claude Code
    H->>P: lead/inject(LeadInjection)
    P->>P: 检查 hub / MCP 连接与 trigger_seq 去重
    P->>C: notifications/claude/channel(content, meta)
    P->>P: await 返回（已写入传输层）
    P-->>H: LeadDelivery(accepted)
    H->>H: 调度核心写 delivered_at
```

1. hub 发送 `lead/inject(LeadInjection)`。
2. 插件检查 hub / MCP 连接与 `trigger_seq` 去重。
3. 插件向 Claude Code 发出 `notifications/claude/channel(content, meta)`。
4. `await` 返回，表示已写入传输层。
5. 插件向 hub 返回 `LeadDelivery(accepted)`。
6. hub 的调度核心写入 `delivered_at`。

### 8.3 channel 未注册 / 无处理确认

过程：MCP 通知已写入但 Claude Code 可能丢弃；输入 `LeadInjection`；输出 accepted 与本地不可确认日志。

```mermaid
sequenceDiagram
    autonumber
    participant H as hub lead 注入适配器
    participant P as Claude Code channel 插件
    participant C as Claude Code
    H->>P: lead/inject(LeadInjection)
    P->>P: 检查连接与 trigger_seq 去重
    P->>C: notifications/claude/channel(content, meta)
    P->>P: await 返回，不等待处理
    P-->>H: LeadDelivery(accepted)
    H->>H: 写 delivered_at，不重试
    P->>P: 本地日志标记 channel 是否注册不可确认
```

1. hub 发送 `lead/inject(LeadInjection)`。
2. 插件检查连接与 `trigger_seq` 去重。
3. 插件向 Claude Code 发出 channel 通知。
4. `await` 返回，插件不等待 Claude 处理。
5. 插件返回 `LeadDelivery(accepted)`。
6. hub 写入 `delivered_at`，之后不重试。
7. 插件在本地日志标记 channel 注册状态不可确认。

## 9. 处理流程

```mermaid
flowchart TD
    START["收到一行 JSON-RPC"] --> METHOD{"method"}
    METHOD -->|"lead/hello"| HELLO["校验 runtime、lead_id、版本"]
    HELLO -->|"通过"| ACK["回 Ack，连接 ready"]
    HELLO -->|"失败"| ERR["回 JSON-RPC error"]
    METHOD -->|"lead/inject"| READY{"hub ready 且参数合法"}
    READY -->|"否"| UNAVAIL1["回 LeadDelivery(unavailable)"]
    READY -->|"是"| DEDUP{"trigger_seq 已接受"}
    DEDUP -->|"是"| REPLAY["回此前 LeadDelivery"]
    DEDUP -->|"否"| MCP{"MCP stdio 已初始化"}
    MCP -->|"否"| UNAVAIL2["回 LeadDelivery(unavailable)"]
    MCP -->|"是"| SEND["发送 notifications/claude/channel"]
    SEND -->|"写入失败"| UNAVAIL3["回 LeadDelivery(unavailable)"]
    SEND -->|"写入成功"| ACCEPT["记录去重项，回 LeadDelivery(accepted)"]
    METHOD -->|"其它"| UNKNOWN["回 -32601"]
```

## 10. 审计

- **hub 审计**：`layer = lead` 记录 `lead/hello`、`lead/inject` 请求与 `LeadDelivery`，字段包含 lead 运行时、`lead_id`、`user_task_id`、`task_id`、`kind`、`trigger_seq`、结果与耗时；正文只记哈希与长度。`delivered_at` 由调度核心在收到 accepted 后写入账本。
- **插件本地日志**：写到 Claude Code 插件 / MCP server 日志，字段为时间、`lead_id`、`trigger_seq`、结果、错误摘要与耗时；不打印正文、凭据或令牌。插件不写 `state/audit/`，也不写 SQLite。
- **边界**：插件本地日志用于定位连接与写入问题；hub 审计用于追溯触发与投递。`accepted` 只表示通知已写入，不表示 Claude Code 已读取或已处理。

## 11. 测试要点

- MCP 初始化：插件声明 `claude/channel`、不声明 permission relay、不带 reply tool；`instructions` 包含“hub 事件 / 非用户权限同意”的语义。
- 握手：合法 `LeadHello` 返回 Ack；`runtime` 非 `claude`、`lead_id` 不匹配、协议版本不支持时返回 error 且不注入。
- 注入：MCP 已初始化时 `notifications/claude/channel` 的 content 为注入正文、meta 键为固定标识符；写入后返回 accepted。
- 无确认：不等待 Claude Code 的响应；重复 `trigger_seq` 不再次发送通知。
- 不可用：MCP 未初始化、通知抛错、连接未 ready、参数非法时不发送通知，返回 unavailable / 协议错误。
- 不越界：插件不注册工具、不声明 permission relay、不访问 hub MCP socket / SQLite / 审计文件。
- 断线重连：连接断开后按退避重连并重新握手；hub 保留待投递触发，重连后重新下发。
- 日志脱敏：日志不含完整注入正文与凭据。

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 角色 / 部件 | 本文内容 |
| --- | --- |
| lead session（Claude Code） | 5.1、8.2 的 channel 事件投递 |
| lead 注入插件（Claude Code） | 全文；1 的职责、3 的结构、7 的 MCP / hub 接口 |
| lead 注入适配器（hub） | 5.2、5.3、7.2、7.3 的 IPC 与握手 |
| 权限与人工确认 | 只声明不处理 lead 权限；不声明 permission relay |

### 12.2 与 top_design.md 的对应

| top_design.md 接口 / 类型 | 本文对应 |
| --- | --- |
| 6.6 `lead/hello` / `lead/inject` | 5.2–5.4、7.2、7.3 |
| 6.6 `bind_plugin` / `notify_lead` 的插件侧 | 5.2、5.3、8.1、8.2 |
| 5.35 `LeadHello` | 4.5、7.2 |
| 5.36 `LeadInjection` | 4.5、5.4、7.3 |
| 5.26 `LeadDelivery` | 5.4、5.6、7.3 |
| 5.25 `LeadNotice` | 不在插件内出现；由 hub 适配器渲染成 `LeadInjection` |

### 12.3 接口覆盖表

| 接口 | 本文位置 |
| --- | --- |
| MCP `initialize` / `claude/channel` capability | 5.1、8.1 |
| `notifications/claude/channel` | 5.1、7.1、8.2、8.3 |
| `lead/hello` | 5.3、7.2、8.1 |
| `lead/inject` | 5.4、7.3、8.2、8.3 |
| 无确认 / channel 未注册风险 | 5.5、8.3 |

### 12.4 与上游文档的差异

- 本设计按新的 worker SDK + lead 插件架构编写；Claude Code lead 的注入走 channel 事件。
- Claude Code channel 的通知无处理确认；`delivered_at` 只表示写入传输层。hub 保留“已接受后不重试”的语义，但无法保证 lead 已读；DSH lead 插件另有显式 accepted 回执。
- hub 侧运行时与 lead 注入适配器的规则见 [runtime_adapters.md](runtime_adapters.md)；Claude Code lead 注入由本文与 [dsh_lead_plugin.md](dsh_lead_plugin.md) 定义。

## 13. 未决问题

### 13.1 已决策

- 插件以 `claude/channel` MCP server 形式装在用户启动的交互式 Claude Code 会话中；用户用 `--channels` 启用。
- 注入只接收 hub 的 `LeadInjection`；正文由 hub 渲染，插件原样作为 channel content。
- 使用本地 `lead.sock` 与 JSON-RPC 2.0 一行一帧；插件作为客户端，hub 串行下发。
- `accepted` 以通知写入传输层为准；没有逐条处理确认；channel 未注册时静默丢弃的风险由该路径接受。
- 不声明 permission relay、不注册 reply tool、不处理 lead 权限。
- 按 `trigger_seq` 做进程内去重；不持久化去重窗口。

### 13.2 仍未决

- Claude Code channels research preview 的协议 / 版本变化、allowlist / 开发 flag 的发布方式与插件打包清单。
- 在 Claude Code 侧无法探测 channel 注册状态时，是否需要在插件启动时输出更醒目的提示或额外探测。
- 插件进程重启后的重复注入边界；是否把去重窗口落到本地状态文件。
- 多 lead / 多会话场景的绑定形态（本期一个 hub 只绑定一个 lead）。
- 本地 IPC 的背压与超时参数、重连退避的具体数值。

# alpaca_agent_hub 架构设计

> 一句话：hub 是常驻中枢进程，向下用 ACP（Agent Client Protocol，智能体客户端协议）拉起并驱动 Agent 子进程，向上用 MCP（Model Context Protocol，模型上下文协议）给这些 Agent 提供协作工具；全程标准输入输出，不监听端口。
> 完整规格见 [spec.md](spec.md)，速查见 [../AGENTS.md](../AGENTS.md)。

## 三个角色

| 角色 | 是什么 | 硬约束 |
| --- | --- | --- |
| lead | 唯一面向用户的 Agent | 接任务、拆解、派活、汇总，是唯一出口 |
| worker | 被 hub 拉起的执行 Agent | 一个会话一次只跑一个 turn，不并发 |
| hub | 中枢进程 | 同时是 ACP 客户端、MCP 服务器、房间状态持有者 |

## 两条通道

下行是 hub → Agent，ACP 走 stdio 的 JSON-RPC：`session/new` 建会话，`session/prompt` 派活，`session/update` 收流式进度，`session/request_permission` 要授权，`session/cancel` 中断。

上行是 Agent → hub，走 MCP 工具：发消息、拉未读、把 @ 认领或闭环、交任务结果。

之所以分两条而不是复用一条：派活天然由客户端发起（ACP 的模型），而 Agent 主动找人天然是工具调用（MCP 的模型）。Agent 进程只看得到自己的 stdio 与工具面，看不见房间，所以消息必须经 hub 中转。

## 进程、端口与生命周期

一个 Agent 一个子进程，stdio 换行分隔 JSON，没有端口也就没有网络暴露面；MCP 工具面默认 stdio，可选 HTTP 传输时只绑 `127.0.0.1`。会话随进程生灭：拉起 → `initialize` → `session/new` → 轮次循环 → `session/close`，进程退出即会话失效。

## 一次派活

lead 交任务 → hub 按忙闲与能力选 worker → ACP `prompt` 下发 → worker 执行中每次调工具顺带收到未读、进度经 `session/update` 回流 → worker 调工具交结果 → hub 落库并通知 lead → lead 汇总回用户。hub 只传话与记账，不替 Agent 思考。

## 投递模型

双通道投递：Agent 空闲就 `prompt` 推送；Agent 运行中不打断，等它下次调工具时把未读附在工具结果里；无未读则不动。每个 Agent 一条串行队列，保证单会话不并发。

## 任务模型

@ 不是通知而是待办：`mention(id, from, to, deadline, status)`。被 @ 的一方必须 `room.reply` 闭环，超时由 lead 改派或降级。这样「谁答应了、谁没做」在库里可查，而不是散在对话里。

## 状态与失败模式

内存里有注册表（在线、忙闲、能力）与串行队列；持久化用 SQLite（消息、待办、审计），重启以库为准、内存重建。凭据缺失启动即报错不降级；session 失效标 offline 并重投未完成待办；hub 崩溃时子进程随 stdio 关闭退出，库里留待办供恢复；权限请求默认拒绝、按工具名加路径前缀白名单；Agent 输出只当数据，绝不进系统指令。

## 当前实现

已实现：配置加载、领域模型、房间与 @ 待办、投递决策、日志。占位：ACP 客户端、MCP 服务端工具、SQLite、运行时装配与 `run` 命令。

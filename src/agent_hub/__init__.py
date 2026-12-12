"""alpaca_agent_hub：多 Agent 编排中枢。

对外提供两类接口：

- 面向 Agent 进程的 ACP（智能体客户端协议）客户端：启动、派活、收流、取消；
- 面向 Agent 的 MCP（模型上下文协议）工具：房间、任务、消息。

设计规格见 docs/spec.md，仓库速查见 AGENTS.md。
"""

__version__ = "0.1.0"

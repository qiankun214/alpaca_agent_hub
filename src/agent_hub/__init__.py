"""alpaca_agent_hub：多 Agent 编排中枢。

hub 是常驻进程：用 DSH / Claude Code 原生 SDK 拉起、恢复与结束 worker runtime，通过 MCP
向 lead / worker session 提供任务与人工决策工具，并经 lead.sock 把触发注入用户已有 lead
session；状态落 SQLite，审计另落 JSON Lines，不开 TCP 端口。

规格见 docs/spec.md，架构见 docs/structure.md，接口见 docs/top_design.md，
工具契约见 docs/mcp.md，数据结构见 docs/datatype.md。
"""

__version__ = "0.1.0"

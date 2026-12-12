"""编排核心：注册表、房间、调度与投递。

依赖方向：本包只依赖 ``agent_hub.domain`` 与 ``agent_hub.errors``，
不 import ``acp`` 或 ``mcp_server``，避免循环依赖。
"""

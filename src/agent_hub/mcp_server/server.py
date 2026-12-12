"""MCP 服务器装配。

传输方式：stdio（每个 Agent 子进程各连一份）与 Streamable HTTP（共享一份，需端口）。
两者共用同一套工具实现，工具本身无状态，状态放在 hub 里。
"""

from __future__ import annotations


def create_server(hub) -> object:  # type: ignore[no-untyped-def]
    """按 hub 实例构造 MCP server；实现随里程碑补齐。"""
    raise NotImplementedError("MCP server 尚未实现")

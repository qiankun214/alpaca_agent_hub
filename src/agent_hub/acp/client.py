"""ACP 客户端封装：拉起 Agent 子进程、建立会话、收发消息。

对外契约（尚未实现，签名是先定下来的接口）：

- ``open_worker(spec) -> WorkerHandle``：spawn 子进程，initialize，协商能力；
- ``handle.prompt(text) -> PromptResult``：派活，流式回调 on_update；
- ``handle.cancel()``：中断当前轮次；
- ``handle.close()``：关闭会话并回收进程。

注意：stdio 传输由 SDK 启动子进程，hub 不监听端口；若改用 HTTP 传输才需要端口。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agent_hub.domain import AgentSpec


@dataclass(slots=True)
class WorkerHandle:
    """一个已建立的 ACP 会话句柄。"""

    spec: AgentSpec
    session_id: str
    capabilities: dict[str, Any] = field(default_factory=dict)
    closed: bool = False

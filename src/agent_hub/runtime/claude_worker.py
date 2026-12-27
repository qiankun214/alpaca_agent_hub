"""兼容入口：``ClaudeWorkerAdapter`` 从 ``agent_hub.runtime.claude`` 再导出。"""

from __future__ import annotations

from .claude import ClaudeWorkerAdapter

__all__ = ["ClaudeWorkerAdapter"]

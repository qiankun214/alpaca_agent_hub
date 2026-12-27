"""兼容入口：``WorkerAdapterRouter`` 从 ``agent_hub.runtime.router`` 再导出。"""

from __future__ import annotations

from .router import WorkerAdapterRouter

__all__ = ["WorkerAdapterRouter"]

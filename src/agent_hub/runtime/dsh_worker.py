"""兼容入口：``DshWorkerAdapter`` 从 ``agent_hub.runtime.dsh`` 再导出。"""

from __future__ import annotations

from .dsh import DshWorkerAdapter, build_dsh_patch_text

__all__ = ["DshWorkerAdapter", "build_dsh_patch_text"]

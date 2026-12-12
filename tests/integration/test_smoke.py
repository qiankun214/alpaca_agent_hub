"""端到端冒烟测试：需要真实 Agent 进程（默认跳过）。

跑法：``uv run pytest -m integration``，且环境变量里备好对应 Agent 的凭据。
"""

from __future__ import annotations

import pytest


@pytest.mark.integration
@pytest.mark.skip(reason="P0 里程碑未完成：等待 hub.runtime 与 MCP 工具落地")
def test_worker_roundtrip() -> None:
    """拉起一个 worker，派一个只读任务，断言能收到文本增量与停止原因。"""

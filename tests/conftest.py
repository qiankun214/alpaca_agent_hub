"""pytest 共享夹具。

单元测试不依赖网络、不拉起子进程；需要真实 Agent 的用例打 ``integration`` 标记。
"""

from __future__ import annotations

import pytest

from agent_hub.domain import AgentSpec


@pytest.fixture
def worker_spec() -> AgentSpec:
    """一个最小的 worker 描述，供各测试复用。"""
    return AgentSpec(name="worker-a", adapter="claude", command="claude-acp")

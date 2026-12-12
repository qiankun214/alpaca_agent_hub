"""投递决策测试：空闲推送、运行中拉取、无未读不动。"""

from __future__ import annotations

from agent_hub.domain import AgentState
from agent_hub.hub.delivery import Channel, choose


def test_idle_with_pending_pushes() -> None:
    assert choose(AgentState.IDLE, pending=1) is Channel.PUSH


def test_running_with_pending_pulls() -> None:
    assert choose(AgentState.RUNNING, pending=3) is Channel.PULL


def test_no_pending_does_nothing() -> None:
    assert choose(AgentState.IDLE, pending=0) is Channel.NONE


def test_exited_agent_gets_nothing() -> None:
    assert choose(AgentState.EXITED, pending=5) is Channel.NONE

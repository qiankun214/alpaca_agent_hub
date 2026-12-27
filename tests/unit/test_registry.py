"""注册表契约测试。"""

from __future__ import annotations

from agent_hub.domain import (
    AgentDescriptor,
    AgentQuery,
    AgentState,
    RequestMeta,
    TaskSpec,
    add_seconds_ts,
    utc_now_ts,
)


def _descriptor(agent_id: str = "worker-A", session_id: str = "session-1") -> AgentDescriptor:
    return AgentDescriptor(
        agent_id=agent_id,
        profile="claude-worker",
        capabilities=("b", "a", "a"),
        session_id=session_id,
    )


def test_register_occupy_release_offline(ledger_stack, meta: RequestMeta) -> None:
    ledger, registry = ledger_stack
    assert registry.register(_descriptor(), meta).ok
    record = registry.get("worker-A")
    assert record is not None
    assert record.capabilities == ("a", "b")
    assert record.state is AgentState.IDLE

    assert registry.occupy("worker-A", 100, meta) is False  # 任务不存在，外键失败
    user_task = ledger.open_user_task("x", meta)
    task = ledger.create_task(
        user_task.user_task_id,
        TaskSpec("g", "a", add_seconds_ts(utc_now_ts(), 60), "worker-A"),
        meta,
    )
    assert registry.occupy("worker-A", task.task_id, meta) is True
    assert registry.occupy("worker-A", task.task_id, meta) is True
    assert registry.get("worker-A").state is AgentState.BUSY
    assert registry.register(_descriptor("worker-A", "session-2"), meta).ok is False
    assert registry.release("worker-A", meta).ok
    assert registry.get("worker-A").state is AgentState.IDLE
    assert registry.get("worker-A").session_id == "session-1"

    assert registry.mark_offline("worker-A", "lost", meta).ok
    offline = registry.get("worker-A")
    assert offline.state is AgentState.OFFLINE
    assert offline.session_id is None and offline.current_task is None
    assert registry.occupy("worker-A", task.task_id, meta) is False
    assert registry.release("worker-A", meta).ok
    assert registry.mark_offline("worker-A", "lost", meta).ok


def test_duplicate_session_and_filters(ledger_stack, meta: RequestMeta) -> None:
    _ledger, registry = ledger_stack
    assert registry.register(_descriptor("worker-A", "s1"), meta).ok
    dup = registry.register(_descriptor("worker-B", "s1"), meta)
    assert dup.ok is False and dup.error is not None
    assert registry.register(_descriptor("worker-B", "s2"), meta).ok
    page = registry.page(AgentQuery(capability="a"))
    assert [item.agent_id for item in page.agents] == ["worker-A", "worker-B"]
    assert page.profiles == ()
    page = registry.page(AgentQuery(profile="none"))
    assert page.agents == ()
    assert registry.get("missing") is None


def test_startup_reset(ledger_stack, meta: RequestMeta) -> None:
    ledger, registry = ledger_stack
    registry.register(_descriptor("worker-A", "s1"), meta)
    user_task = ledger.open_user_task("x", meta)
    task = ledger.create_task(
        user_task.user_task_id,
        TaskSpec("g", "a", add_seconds_ts(utc_now_ts(), 60), "worker-A"),
        meta,
    )
    assert registry.occupy("worker-A", task.task_id, meta)
    count = registry.reset_stale_sessions()
    assert count == 1
    record = registry.get("worker-A")
    assert record.state is AgentState.OFFLINE
    assert record.current_task is None and record.session_id is None

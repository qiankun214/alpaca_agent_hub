"""注册表契约测试。"""

from __future__ import annotations

from agent_hub.domain import (
    AgentDescriptor,
    AgentQuery,
    AgentState,
    ErrorCode,
    RequestMeta,
    RuntimeKind,
    TaskSpec,
    add_seconds_ts,
    utc_now_ts,
)

_WORKSPACE = "/work/project"


def _descriptor(
    agent_id: str = "worker-A",
    session_id: str | None = "session-1",
    *,
    profile: str = "claude-worker",
    runtime: RuntimeKind = RuntimeKind.CLAUDE,
    workspace: str = _WORKSPACE,
    capabilities: tuple[str, ...] = ("b", "a", "a"),
) -> AgentDescriptor:
    return AgentDescriptor(
        agent_id=agent_id,
        profile=profile,
        runtime=runtime,
        workspace=workspace,
        updated_at=utc_now_ts(),
        capabilities=capabilities,
        session_id=session_id,
    )


def _create_task(ledger, meta: RequestMeta, *, workspace: str = _WORKSPACE, worker: str = "worker-A"):
    user_task = ledger.open_user_task("x", meta)
    return ledger.create_task(
        user_task.user_task_id,
        TaskSpec(
            goal="g",
            acceptance="a",
            deadline=add_seconds_ts(utc_now_ts(), 60),
            workspace=workspace,
            worker=worker,
        ),
        meta,
    )


def test_register_occupy_release_offline(ledger_stack, meta: RequestMeta) -> None:
    ledger, registry = ledger_stack
    assert registry.register(_descriptor(), meta).ok
    record = registry.get("worker-A")
    assert record is not None
    assert record.profile == "claude-worker"
    assert record.runtime is RuntimeKind.CLAUDE
    assert record.workspace == _WORKSPACE
    assert record.capabilities == ("a", "b")
    assert record.state is AgentState.IDLE
    assert record.hibernated is False
    assert record.current_task is None
    assert record.session_id == "session-1"

    assert registry.occupy("worker-A", 100, meta) is False  # 任务不存在，外键失败
    task = _create_task(ledger, meta)
    assert registry.occupy("worker-A", task.task_id, meta) is True
    assert registry.occupy("worker-A", task.task_id, meta) is True
    busy = registry.get("worker-A")
    assert busy is not None
    assert busy.state is AgentState.BUSY
    assert busy.current_task == task.task_id
    assert busy.hibernated is False
    assert registry.register(_descriptor("worker-A", "session-2"), meta).ok is False
    assert registry.release("worker-A", meta).ok
    idle = registry.get("worker-A")
    assert idle is not None
    assert idle.state is AgentState.IDLE
    assert idle.current_task is None
    assert idle.session_id == "session-1"
    assert idle.hibernated is False

    assert registry.mark_offline("worker-A", "lost", meta).ok
    offline = registry.get("worker-A")
    assert offline is not None
    assert offline.state is AgentState.OFFLINE
    assert offline.session_id is None and offline.current_task is None
    assert offline.hibernated is False
    assert offline.profile == "claude-worker"
    assert offline.runtime is RuntimeKind.CLAUDE
    assert offline.workspace == _WORKSPACE
    assert registry.occupy("worker-A", task.task_id, meta) is False
    assert registry.release("worker-A", meta).ok
    assert registry.mark_offline("worker-A", "lost", meta).ok


def test_register_only_overwrites_offline(ledger_stack, meta: RequestMeta) -> None:
    _ledger, registry = ledger_stack
    assert registry.register(_descriptor("worker-A", "s1"), meta).ok
    conflict = registry.register(_descriptor("worker-A", "s2"), meta)
    assert conflict.ok is False and conflict.error is not None
    assert conflict.error.code is ErrorCode.CONFLICT
    current = registry.get("worker-A")
    assert current is not None and current.session_id == "s1"

    assert registry.mark_offline("worker-A", "replaced", meta).ok
    replacement = _descriptor(
        "worker-A",
        "s3",
        profile="dsh-worker",
        runtime=RuntimeKind.DSH,
        workspace="/work/other",
        capabilities=("c",),
    )
    assert registry.register(replacement, meta).ok
    record = registry.get("worker-A")
    assert record is not None
    assert record.profile == "dsh-worker"
    assert record.runtime is RuntimeKind.DSH
    assert record.workspace == "/work/other"
    assert record.capabilities == ("c",)
    assert record.session_id == "s3"
    assert record.state is AgentState.IDLE
    assert record.hibernated is False
    assert record.current_task is None


def test_hibernate_occupy_and_release(ledger_stack, meta: RequestMeta) -> None:
    ledger, registry = ledger_stack
    assert registry.register(_descriptor("worker-A", "s1"), meta).ok

    assert registry.mark_hibernated("worker-A", meta).ok
    hibernated = registry.get("worker-A")
    assert hibernated is not None
    assert hibernated.state is AgentState.IDLE
    assert hibernated.hibernated is True
    assert hibernated.session_id == "s1"
    assert hibernated.current_task is None
    assert registry.mark_hibernated("worker-A", meta).ok  # 幂等

    conflict = registry.register(_descriptor("worker-A", "s2"), meta)
    assert conflict.ok is False and conflict.error is not None
    assert conflict.error.code is ErrorCode.CONFLICT

    task = _create_task(ledger, meta)
    assert registry.occupy("worker-A", task.task_id, meta) is True
    busy = registry.get("worker-A")
    assert busy is not None
    assert busy.state is AgentState.BUSY
    assert busy.hibernated is False  # occupy 清休眠
    assert busy.current_task == task.task_id
    assert busy.session_id == "s1"

    assert registry.mark_hibernated("worker-A", meta).ok
    busy_hibernated = registry.get("worker-A")
    assert busy_hibernated is not None
    assert busy_hibernated.state is AgentState.BUSY
    assert busy_hibernated.hibernated is True
    assert busy_hibernated.current_task == task.task_id

    assert registry.release("worker-A", meta).ok
    released = registry.get("worker-A")
    assert released is not None
    assert released.state is AgentState.IDLE
    assert released.hibernated is True  # release 保留休眠
    assert released.current_task is None
    assert released.session_id == "s1"

    assert registry.mark_offline("worker-A", "unrecoverable", meta).ok
    offline = registry.get("worker-A")
    assert offline is not None
    assert offline.state is AgentState.OFFLINE
    assert offline.hibernated is False
    assert offline.session_id is None
    assert offline.current_task is None


def test_hibernate_and_offline_errors(ledger_stack, meta: RequestMeta) -> None:
    _ledger, registry = ledger_stack
    missing_hibernate = registry.mark_hibernated("missing", meta)
    assert missing_hibernate.ok is False and missing_hibernate.error is not None
    assert missing_hibernate.error.code is ErrorCode.NOT_FOUND
    missing_offline = registry.mark_offline("missing", "lost", meta)
    assert missing_offline.ok is False and missing_offline.error is not None
    assert missing_offline.error.code is ErrorCode.NOT_FOUND

    assert registry.register(_descriptor("worker-A", "s1"), meta).ok
    assert registry.mark_offline("worker-A", "lost", meta).ok
    offline_hibernate = registry.mark_hibernated("worker-A", meta)
    assert offline_hibernate.ok is False and offline_hibernate.error is not None
    assert offline_hibernate.error.code is ErrorCode.CONFLICT

    # session_id 必填、workspace 必须是绝对路径。
    no_session = registry.register(_descriptor("worker-B", None), meta)
    assert no_session.ok is False and no_session.error is not None
    assert no_session.error.code is ErrorCode.INVALID_ARGUMENT
    relative_workspace = registry.register(
        _descriptor("worker-C", "s3", workspace="relative/path"),
        meta,
    )
    assert relative_workspace.ok is False and relative_workspace.error is not None
    assert relative_workspace.error.code is ErrorCode.INVALID_ARGUMENT


def test_duplicate_session_and_filters(ledger_stack, meta: RequestMeta) -> None:
    _ledger, registry = ledger_stack
    assert registry.register(
        _descriptor(
            "worker-A",
            "s1",
            profile="claude-worker",
            runtime=RuntimeKind.CLAUDE,
            workspace="/work/a",
            capabilities=("a", "b"),
        ),
        meta,
    ).ok
    dup = registry.register(
        _descriptor(
            "worker-B",
            "s1",
            profile="dsh-worker",
            runtime=RuntimeKind.DSH,
            workspace="/work/b",
            capabilities=("a",),
        ),
        meta,
    )
    assert dup.ok is False and dup.error is not None
    assert registry.register(
        _descriptor(
            "worker-B",
            "s2",
            profile="dsh-worker",
            runtime=RuntimeKind.DSH,
            workspace="/work/b",
            capabilities=("a",),
        ),
        meta,
    ).ok

    page = registry.page(AgentQuery(capability="a"))
    assert [item.agent_id for item in page.agents] == ["worker-A", "worker-B"]
    assert page.profiles == ()
    assert [item.agent_id for item in registry.page(AgentQuery(capability="b")).agents] == ["worker-A"]
    assert [item.agent_id for item in registry.page(AgentQuery(profile="claude-worker")).agents] == ["worker-A"]
    assert registry.page(AgentQuery(profile="none")).agents == ()
    assert [item.agent_id for item in registry.page(AgentQuery(workspace="/work/b")).agents] == ["worker-B"]
    assert [item.agent_id for item in registry.page(AgentQuery(state=AgentState.IDLE)).agents] == [
        "worker-A",
        "worker-B",
    ]
    assert registry.page(AgentQuery(state=AgentState.OFFLINE)).agents == ()

    assert registry.mark_hibernated("worker-A", meta).ok
    assert [item.agent_id for item in registry.page(AgentQuery(hibernated=True)).agents] == ["worker-A"]
    assert [item.agent_id for item in registry.page(AgentQuery(hibernated=False)).agents] == ["worker-B"]
    assert [
        item.agent_id
        for item in registry.page(AgentQuery(workspace="/work/a", state=AgentState.IDLE, hibernated=True)).agents
    ] == ["worker-A"]
    assert registry.get("missing") is None


def test_startup_reset_keeps_session(ledger_stack, meta: RequestMeta) -> None:
    ledger, registry = ledger_stack
    assert registry.register(_descriptor("worker-A", "s1"), meta).ok
    assert registry.register(_descriptor("worker-B", "s2"), meta).ok
    assert registry.register(_descriptor("worker-C", "s3"), meta).ok
    task = _create_task(ledger, meta)
    assert registry.occupy("worker-A", task.task_id, meta) is True
    assert registry.mark_hibernated("worker-B", meta).ok
    assert registry.mark_offline("worker-C", "lost", meta).ok

    count = registry.reset_startup_sessions()
    assert count == 1
    reset = registry.get("worker-A")
    assert reset is not None
    assert reset.state is AgentState.IDLE
    assert reset.hibernated is True
    assert reset.current_task is None
    assert reset.session_id == "s1"
    assert reset.profile == "claude-worker"
    assert reset.runtime is RuntimeKind.CLAUDE
    assert reset.workspace == _WORKSPACE

    already = registry.get("worker-B")
    assert already is not None
    assert already.state is AgentState.IDLE
    assert already.hibernated is True
    assert already.session_id == "s2"
    offline = registry.get("worker-C")
    assert offline is not None
    assert offline.state is AgentState.OFFLINE
    assert offline.hibernated is False
    assert offline.session_id is None
    assert offline.current_task is None

    assert registry.reset_startup_sessions() == 0
    assert registry.reset_stale_sessions() == 0

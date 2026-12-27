"""调度核心契约测试：使用真实任务账本 / 注册表 / 审计日志与进程内适配器替身。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from agent_hub.domain import (
    AgentDescriptor,
    AgentState,
    ErrorCode,
    LeadTriggerKind,
    PermissionAsk,
    PermissionDecision,
    RequestMeta,
    RoundOutcome,
    RuntimeKind,
    StopReason,
    Task,
    TaskResult,
    TaskSpec,
    TaskState,
    add_seconds_ts,
    utc_now_ts,
)


def _create_task(
    ledger,
    meta: RequestMeta,
    workspace: str | Path,
    *,
    worker: str = "worker-profile",
    capabilities: tuple[str, ...] = ("python",),
    deadline: str | None = None,
    request: str = "完整用户任务",
) -> tuple[object, Task]:
    user_task = ledger.open_user_task(request, meta)
    task = ledger.create_task(
        user_task.user_task_id,
        TaskSpec(
            goal="实现功能",
            acceptance="测试通过",
            deadline=deadline or add_seconds_ts(utc_now_ts(), 60),
            workspace=str(workspace),
            worker=worker,
            capabilities=capabilities,
        ),
        meta,
    )
    return user_task, task


async def _wait_until(predicate, limit_s: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + limit_s
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("条件等待超时")


def _round_id(scheduler, task_id: int) -> str:
    return scheduler._rounds[task_id].round_id


def _complete_and_release(ledger, scheduler, task_id: int, agent_id: str, meta: RequestMeta) -> TaskResult:
    result = TaskResult(task_id, "完成", refs=("commit:1",), usage={"tokens": 2})
    ledger.attach_result(result, RequestMeta(trace_id="worker-complete", actor=agent_id), utc_now_ts())
    scheduler.release_agent(agent_id, meta)
    return result


async def test_submit_idempotent_and_pump_dispatches(scheduler_stack, meta, work_root):
    ledger, _registry, scheduler, fake_worker, _fake_lead, _woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root)

    receipt = await scheduler.submit(task, meta)
    assert receipt.accepted
    assert receipt.state is TaskState.QUEUED
    assert (await scheduler.submit(task, meta)).accepted

    other = replace(task, spec=replace(task.spec, worker="another-worker"))
    conflict = await scheduler.submit(other, meta)
    assert not conflict.accepted
    assert conflict.error is not None and conflict.error.code is ErrorCode.CONFLICT

    await _wait_until(lambda: ledger.task(task.task_id).state is TaskState.RUNNING)
    assert len(fake_worker.prompts) == 1
    assert scheduler._entries == {}


async def test_submit_queues_by_deadline(scheduler_stack, meta, work_root):
    ledger, _registry, scheduler, fake_worker, _fake_lead, _woken = scheduler_stack
    _, late_task = _create_task(ledger, meta, work_root, deadline=add_seconds_ts(utc_now_ts(), 120))
    _, early_task = _create_task(ledger, meta, work_root, deadline=add_seconds_ts(utc_now_ts(), 60))

    assert (await scheduler.submit(late_task, meta)).accepted
    assert (await scheduler.submit(early_task, meta)).accepted
    await _wait_until(
        lambda: (
            ledger.task(late_task.task_id).state is TaskState.RUNNING
            and ledger.task(early_task.task_id).state is TaskState.RUNNING
        )
    )
    assert [prompt[2] for prompt in fake_worker.prompts] == [early_task.task_id, late_task.task_id]


async def test_submit_rejects_workspace_outside_allowed_roots(scheduler_stack, meta, work_root):
    ledger, _registry, scheduler, _fake_worker, _fake_lead, _woken = scheduler_stack
    outside = work_root.parent / "outside"
    outside.mkdir()
    _, task = _create_task(ledger, meta, outside)

    receipt = await scheduler.submit(task, meta)
    assert not receipt.accepted
    assert receipt.error is not None and receipt.error.code is ErrorCode.INVALID_ARGUMENT
    await asyncio.sleep(0.05)
    assert ledger.task(task.task_id).state is TaskState.QUEUED


async def test_dispatch_creates_worker_for_profile(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, fake_worker, _fake_lead, woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root)

    outcome = await scheduler.dispatch(task.task_id, meta)
    assert outcome.status == "dispatched"
    assert outcome.agent_id is not None
    agent_id = outcome.agent_id
    assert fake_worker.sessions == [(agent_id, "worker-profile", str(work_root))]
    assert len(fake_worker.prompts) == 1
    assert fake_worker.prompts[0][2] == task.task_id

    descriptor = registry.get(agent_id)
    assert descriptor is not None
    assert descriptor.state is AgentState.BUSY
    assert descriptor.current_task == task.task_id
    assert descriptor.workspace == str(work_root)
    assert descriptor.hibernated is False
    stored = ledger.task(task.task_id)
    assert stored is not None
    assert stored.state is TaskState.RUNNING
    assert stored.assignee == agent_id
    assert woken == []


async def test_dispatch_reuses_idle_profile_worker(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, fake_worker, _fake_lead, _woken = scheduler_stack
    _user_task, first = _create_task(ledger, meta, work_root)
    outcome = await scheduler.dispatch(first.task_id, meta)
    agent_id = outcome.agent_id
    assert agent_id is not None
    _complete_and_release(ledger, scheduler, first.task_id, agent_id, meta)
    assert registry.get(agent_id).state is AgentState.IDLE

    _user_task2, second = _create_task(ledger, meta, work_root)
    reused = await scheduler.dispatch(second.task_id, meta)
    assert reused.status == "dispatched"
    assert reused.agent_id == agent_id
    assert len(fake_worker.sessions) == 1
    assert fake_worker.resumed == []
    assert [prompt[2] for prompt in fake_worker.prompts] == [first.task_id, second.task_id]
    assert registry.get(agent_id).current_task == second.task_id


async def test_dispatch_reuses_named_registered_worker(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, fake_worker, _fake_lead, _woken = scheduler_stack
    _user_task, first = _create_task(ledger, meta, work_root)
    outcome = await scheduler.dispatch(first.task_id, meta)
    agent_id = outcome.agent_id
    assert agent_id is not None
    _complete_and_release(ledger, scheduler, first.task_id, agent_id, meta)
    assert registry.get(agent_id).state is AgentState.IDLE

    _user_task2, second = _create_task(ledger, meta, work_root, worker=agent_id)
    reused = await scheduler.dispatch(second.task_id, meta)
    assert reused.status == "dispatched"
    assert reused.agent_id == agent_id
    assert len(fake_worker.sessions) == 1
    assert fake_worker.resumed == []
    assert fake_worker.prompts[-1][2] == second.task_id


async def test_dispatch_resumes_hibernated_worker(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, fake_worker, _fake_lead, _woken = scheduler_stack
    _user_task, first = _create_task(ledger, meta, work_root)
    outcome = await scheduler.dispatch(first.task_id, meta)
    agent_id = outcome.agent_id
    assert agent_id is not None
    _complete_and_release(ledger, scheduler, first.task_id, agent_id, meta)
    session_id = registry.get(agent_id).session_id
    scheduler.on_worker_idle(agent_id, utc_now_ts())
    await _wait_until(lambda: registry.get(agent_id).hibernated)
    assert fake_worker.stops[-1][1] == "hibernate"

    _user_task2, second = _create_task(ledger, meta, work_root)
    resumed = await scheduler.dispatch(second.task_id, meta)
    assert resumed.status == "dispatched"
    assert resumed.agent_id == agent_id
    assert fake_worker.resumed == [(agent_id, session_id, "worker-profile", str(work_root))]
    assert len(fake_worker.sessions) == 1
    descriptor = registry.get(agent_id)
    assert descriptor is not None
    assert descriptor.state is AgentState.BUSY
    assert descriptor.hibernated is False
    assert descriptor.current_task == second.task_id


async def test_dispatch_workspace_mismatch_is_terminal(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, fake_worker, fake_lead, woken = scheduler_stack
    dir_a = work_root / "a"
    dir_b = work_root / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    descriptor = AgentDescriptor(
        agent_id="w-fixed",
        profile="worker-profile",
        runtime=RuntimeKind.DSH,
        workspace=str(dir_a),
        updated_at=utc_now_ts(),
        role="worker",
        capabilities=("python",),
        state=AgentState.IDLE,
        hibernated=False,
        current_task=None,
        session_id="s-fixed",
    )
    assert registry.register(descriptor, meta).ok
    _user_task, task = _create_task(ledger, meta, dir_b, worker="w-fixed")

    outcome = await scheduler.dispatch(task.task_id, meta)
    assert outcome.status == "rejected"
    assert outcome.reason == "workspace"
    assert outcome.error is not None and outcome.error.code is ErrorCode.INVALID_ARGUMENT
    stored = ledger.task(task.task_id)
    assert stored is not None and stored.state is TaskState.FAILED
    assert ledger.events(task.task_id)[-1].cause == "workspace_mismatch"
    assert fake_worker.prompts == []
    assert registry.get("w-fixed").state is AgentState.IDLE
    await _wait_until(lambda: any(n.kind is LeadTriggerKind.TASK_FAILED for n in fake_lead.notices))
    assert [item[0] for item in woken] == [task.task_id]


async def test_dispatch_workspace_outside_roots_is_terminal(scheduler_stack, meta, work_root):
    ledger, _registry, scheduler, fake_worker, fake_lead, _woken = scheduler_stack
    outside = work_root.parent / "outside"
    outside.mkdir()
    _user_task, task = _create_task(ledger, meta, outside)

    outcome = await scheduler.dispatch(task.task_id, meta)
    assert outcome.status == "rejected"
    assert outcome.reason == "workspace"
    stored = ledger.task(task.task_id)
    assert stored is not None and stored.state is TaskState.FAILED
    assert ledger.events(task.task_id)[-1].cause == "workspace_mismatch"
    assert fake_worker.sessions == []
    await _wait_until(lambda: any(n.kind is LeadTriggerKind.TASK_FAILED for n in fake_lead.notices))


async def test_dispatch_capability_mismatch_is_terminal(scheduler_stack, meta, work_root):
    ledger, _registry, scheduler, fake_worker, fake_lead, _woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root, capabilities=("rust",))

    outcome = await scheduler.dispatch(task.task_id, meta)
    assert outcome.status == "rejected"
    assert outcome.reason == "capability"
    assert outcome.error is not None and outcome.error.code is ErrorCode.INVALID_ARGUMENT
    stored = ledger.task(task.task_id)
    assert stored is not None and stored.state is TaskState.FAILED
    assert ledger.events(task.task_id)[-1].cause == "capability_mismatch"
    assert fake_worker.sessions == []
    assert fake_worker.prompts == []
    await _wait_until(lambda: any(n.kind is LeadTriggerKind.TASK_FAILED for n in fake_lead.notices))


async def test_dispatch_unknown_worker_is_not_registered(scheduler_stack, meta, work_root):
    ledger, _registry, scheduler, fake_worker, fake_lead, _woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root, worker="not-a-worker")

    outcome = await scheduler.dispatch(task.task_id, meta)
    assert outcome.status == "rejected"
    assert outcome.reason == "not_registered"
    assert outcome.error is not None and outcome.error.code is ErrorCode.NOT_FOUND
    stored = ledger.task(task.task_id)
    assert stored is not None and stored.state is TaskState.FAILED
    assert ledger.events(task.task_id)[-1].cause == "worker_not_registered"
    assert fake_worker.sessions == []
    await _wait_until(lambda: any(n.kind is LeadTriggerKind.TASK_FAILED for n in fake_lead.notices))


async def test_dispatch_resume_failure_marks_offline_and_fails(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, fake_worker, fake_lead, _woken = scheduler_stack
    descriptor = AgentDescriptor(
        agent_id="w-resume",
        profile="worker-profile",
        runtime=RuntimeKind.DSH,
        workspace=str(work_root),
        updated_at=utc_now_ts(),
        role="worker",
        capabilities=("python",),
        state=AgentState.IDLE,
        hibernated=False,
        current_task=None,
        session_id="s-resume",
    )
    assert registry.register(descriptor, meta).ok
    assert registry.mark_hibernated("w-resume", meta).ok
    fake_worker.raise_resume = fake_worker.fail()
    _user_task, task = _create_task(ledger, meta, work_root)

    outcome = await scheduler.dispatch(task.task_id, meta)
    assert outcome.status == "rejected"
    assert outcome.reason == "resume_failed"
    stored = ledger.task(task.task_id)
    assert stored is not None and stored.state is TaskState.FAILED
    assert ledger.events(task.task_id)[-1].cause == "resume_failed"
    row = registry.get("w-resume")
    assert row is not None
    assert row.state is AgentState.OFFLINE
    assert row.current_task is None
    assert row.session_id is None
    assert row.hibernated is False
    assert fake_worker.sessions == []
    assert fake_worker.resumed == []
    await _wait_until(lambda: any(n.kind is LeadTriggerKind.TASK_FAILED for n in fake_lead.notices))


async def test_dispatch_open_worker_retry_then_success(scheduler_stack, meta, work_root):
    ledger, _registry, scheduler, fake_worker, _fake_lead, _woken = scheduler_stack
    original_open = fake_worker.open_worker
    calls = 0

    async def flaky_open(agent_id, profile, workspace, meta_arg):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise fake_worker.fail()
        return await original_open(agent_id, profile, workspace, meta_arg)

    fake_worker.open_worker = flaky_open  # type: ignore[method-assign]
    _user_task, task = _create_task(ledger, meta, work_root)

    outcome = await scheduler.dispatch(task.task_id, meta)
    assert outcome.status == "queued"
    assert outcome.reason == "offline"
    await _wait_until(lambda: ledger.task(task.task_id).state is TaskState.RUNNING)
    assert calls == 2
    assert len(fake_worker.sessions) == 1
    assert len(fake_worker.prompts) == 1


async def test_dispatch_open_worker_exhausts_retries(scheduler_stack, meta, work_root):
    ledger, _registry, scheduler, fake_worker, fake_lead, _woken = scheduler_stack
    fake_worker.raise_open = fake_worker.fail()
    _user_task, task = _create_task(ledger, meta, work_root)

    outcome = await scheduler.dispatch(task.task_id, meta)
    assert outcome.status == "queued"
    await _wait_until(lambda: ledger.task(task.task_id).state is TaskState.FAILED)
    stored = ledger.task(task.task_id)
    assert stored is not None and stored.assignee is None
    assert ledger.events(task.task_id)[-1].cause == "dispatch_exhausted"
    assert fake_worker.sessions == []
    assert fake_worker.prompts == []
    await _wait_until(lambda: any(n.kind is LeadTriggerKind.TASK_FAILED for n in fake_lead.notices))


async def test_round_end_turn_keeps_running_and_dedups(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, fake_worker, fake_lead, woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root)
    outcome = await scheduler.dispatch(task.task_id, meta)
    agent_id = outcome.agent_id
    assert agent_id is not None
    round_id = _round_id(scheduler, task.task_id)
    round_outcome = RoundOutcome(
        agent_id=agent_id,
        task_id=task.task_id,
        stop_reason=StopReason.END_TURN,
        round_id=round_id,
    )
    scheduler.on_round_finished(round_outcome)
    scheduler.on_round_finished(round_outcome)

    stored = ledger.task(task.task_id)
    assert stored is not None and stored.state is TaskState.RUNNING
    assert registry.get(agent_id).state is AgentState.BUSY
    assert fake_worker.stops == []
    assert fake_lead.notices == []
    assert woken == []


@pytest.mark.parametrize(
    ("stop_reason", "cause"),
    [
        (StopReason.MAX_TOKENS, "round_limit"),
        (StopReason.MAX_TURNS, "round_limit"),
        (StopReason.ERROR, "round_error"),
        (StopReason.CANCELLED, "round_cancelled"),
    ],
)
async def test_round_failure_reasons(scheduler_stack, meta, work_root, stop_reason, cause):
    ledger, registry, scheduler, fake_worker, fake_lead, woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root)
    outcome = await scheduler.dispatch(task.task_id, meta)
    agent_id = outcome.agent_id
    assert agent_id is not None
    round_id = _round_id(scheduler, task.task_id)

    scheduler.on_round_finished(
        RoundOutcome(
            agent_id=agent_id,
            task_id=task.task_id,
            stop_reason=stop_reason,
            round_id=round_id,
        )
    )
    stored = ledger.task(task.task_id)
    assert stored is not None and stored.state is TaskState.FAILED
    assert ledger.events(task.task_id)[-1].cause == cause
    assert registry.get(agent_id).state is AgentState.IDLE
    assert fake_worker.stops == []
    assert task.task_id in [item[0] for item in woken]
    await _wait_until(lambda: any(n.kind is LeadTriggerKind.TASK_FAILED for n in fake_lead.notices))


async def test_round_cancelled_by_scheduler_is_ignored(scheduler_stack, meta, work_root):
    ledger, _registry, scheduler, _fake_worker, fake_lead, woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root)
    outcome = await scheduler.dispatch(task.task_id, meta)
    agent_id = outcome.agent_id
    assert agent_id is not None
    scheduler._rounds[task.task_id].cancel_requested = True
    scheduler.on_round_finished(
        RoundOutcome(
            agent_id=agent_id,
            task_id=task.task_id,
            stop_reason=StopReason.CANCELLED,
            round_id=_round_id(scheduler, task.task_id),
        )
    )
    stored = ledger.task(task.task_id)
    assert stored is not None and stored.state is TaskState.RUNNING
    assert fake_lead.notices == []
    assert woken == []


async def test_release_agent_notifies_lead_and_wakes(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, fake_worker, fake_lead, woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root)
    outcome = await scheduler.dispatch(task.task_id, meta)
    agent_id = outcome.agent_id
    assert agent_id is not None
    session_id = registry.get(agent_id).session_id

    result = _complete_and_release(ledger, scheduler, task.task_id, agent_id, meta)
    assert [item[0] for item in woken] == [task.task_id]
    await _wait_until(lambda: len(fake_lead.notices) == 1 and ledger.pending_lead_triggers() == ())
    notice = fake_lead.notices[0]
    assert notice.kind is LeadTriggerKind.TASK_DONE
    assert notice.task_id == task.task_id
    assert notice.request == "完整用户任务"
    assert notice.result == result
    assert notice.reason is None
    assert notice.trigger_seq > 0
    assert ledger.result(task.task_id) == result
    row = registry.get(agent_id)
    assert row is not None
    assert row.state is AgentState.IDLE
    assert row.current_task is None
    assert row.session_id == session_id

    scheduler.release_agent(agent_id, meta)
    await asyncio.sleep(0.05)
    assert len(fake_lead.notices) == 1
    assert [item[0] for item in woken].count(task.task_id) == 1
    assert fake_worker.stops == []


async def test_on_worker_idle_hibernates_idle_worker(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, fake_worker, _fake_lead, _woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root)
    outcome = await scheduler.dispatch(task.task_id, meta)
    agent_id = outcome.agent_id
    assert agent_id is not None
    _complete_and_release(ledger, scheduler, task.task_id, agent_id, meta)
    session_id = registry.get(agent_id).session_id

    scheduler.on_worker_idle(agent_id, utc_now_ts())
    await _wait_until(lambda: registry.get(agent_id).hibernated)
    row = registry.get(agent_id)
    assert row is not None
    assert row.state is AgentState.IDLE
    assert row.hibernated is True
    assert row.session_id == session_id
    assert fake_worker.stops[-1][1] == "hibernate"


async def test_on_worker_idle_waits_while_task_held(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, fake_worker, _fake_lead, _woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root)
    outcome = await scheduler.dispatch(task.task_id, meta)
    agent_id = outcome.agent_id
    assert agent_id is not None

    scheduler.on_worker_idle(agent_id, utc_now_ts())
    await asyncio.sleep(0.05)
    assert fake_worker.stops == []
    row = registry.get(agent_id)
    assert row is not None
    assert row.state is AgentState.BUSY
    assert row.hibernated is False

    _complete_and_release(ledger, scheduler, task.task_id, agent_id, meta)
    await _wait_until(lambda: registry.get(agent_id).hibernated)
    assert fake_worker.stops[-1][1] == "hibernate"


async def test_on_worker_lost_recoverable_hibernates(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, fake_worker, fake_lead, woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root)
    outcome = await scheduler.dispatch(task.task_id, meta)
    agent_id = outcome.agent_id
    assert agent_id is not None
    session_id = registry.get(agent_id).session_id

    scheduler.on_worker_lost(agent_id, "crash", True)
    stored = ledger.task(task.task_id)
    assert stored is not None
    assert stored.state is TaskState.FAILED
    assert stored.assignee == agent_id
    assert ledger.events(task.task_id)[-1].cause == "worker_lost"
    row = registry.get(agent_id)
    assert row is not None
    assert row.state is AgentState.IDLE
    assert row.hibernated is True
    assert row.current_task is None
    assert row.session_id == session_id
    assert fake_worker.stops == []
    assert [item[0] for item in woken] == [task.task_id]

    notices = len(fake_lead.notices)
    scheduler.on_worker_lost(agent_id, "crash", True)
    await asyncio.sleep(0.05)
    assert len(fake_lead.notices) == max(notices, 1)
    assert [item[0] for item in woken] == [task.task_id]


async def test_on_worker_lost_unrecoverable_offline(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, fake_worker, fake_lead, woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root)
    outcome = await scheduler.dispatch(task.task_id, meta)
    agent_id = outcome.agent_id
    assert agent_id is not None

    scheduler.on_worker_lost(agent_id, "crash", False)
    stored = ledger.task(task.task_id)
    assert stored is not None and stored.state is TaskState.FAILED
    assert ledger.events(task.task_id)[-1].cause == "worker_lost"
    row = registry.get(agent_id)
    assert row is not None
    assert row.state is AgentState.OFFLINE
    assert row.current_task is None
    assert row.session_id is None
    assert row.hibernated is False
    assert fake_worker.stops == []
    assert [item[0] for item in woken] == [task.task_id]
    await _wait_until(lambda: any(n.kind is LeadTriggerKind.TASK_FAILED for n in fake_lead.notices))


async def test_track_question_and_question_timeout_blocks(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, fake_worker, fake_lead, woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root)
    outcome = await scheduler.dispatch(task.task_id, meta)
    agent_id = outcome.agent_id
    assert agent_id is not None
    session_id = registry.get(agent_id).session_id
    ask = PermissionAsk(
        question_id="q-1",
        task_id=task.task_id,
        agent_id=agent_id,
        tool="bash",
        options=(PermissionDecision.ALLOW_ONCE, PermissionDecision.REJECT),
        expires_at=add_seconds_ts(utc_now_ts(), 30),
    )
    scheduler.track_question(ask, task.task_id, agent_id, session_id, "trace-q")
    await _wait_until(
        lambda: (
            any(n.kind is LeadTriggerKind.AWAITING_DECISION for n in fake_lead.notices)
            and ledger.pending_lead_triggers() == ()
        )
    )

    scheduler.track_question(ask, task.task_id, agent_id, session_id, "trace-q")
    await asyncio.sleep(0.05)
    assert sum(1 for n in fake_lead.notices if n.kind is LeadTriggerKind.AWAITING_DECISION) == 1

    scheduler.on_question_timeout("q-1")
    stored = ledger.task(task.task_id)
    assert stored is not None
    assert stored.state is TaskState.BLOCKED
    assert stored.assignee == agent_id
    assert ledger.events(task.task_id)[-1].cause == "question_timeout"
    await _wait_until(lambda: registry.get(agent_id).hibernated)
    row = registry.get(agent_id)
    assert row is not None
    assert row.state is AgentState.BUSY
    assert row.current_task == task.task_id
    assert row.session_id == session_id
    assert fake_worker.stops[-1][1] == "permission_timeout"
    await asyncio.sleep(0.05)
    assert sum(1 for n in fake_lead.notices if n.kind is LeadTriggerKind.AWAITING_DECISION) == 1
    assert woken == []


async def test_cancel_running_task(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, fake_worker, fake_lead, woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root)
    outcome = await scheduler.dispatch(task.task_id, meta)
    agent_id = outcome.agent_id
    assert agent_id is not None

    ack = await scheduler.cancel(task.task_id, "不需要了", meta)
    assert ack.ok
    stored = ledger.task(task.task_id)
    assert stored is not None and stored.state is TaskState.CANCELLED
    assert ledger.events(task.task_id)[-1].cause == "不需要了"
    assert fake_worker.stops[-1][1] == "cancel"
    row = registry.get(agent_id)
    assert row is not None
    assert row.state is AgentState.IDLE
    assert row.hibernated is True
    assert row.current_task is None
    assert [item[0] for item in woken] == [task.task_id]
    await _wait_until(lambda: any(n.kind is LeadTriggerKind.TASK_CANCELLED for n in fake_lead.notices))


async def test_cancel_queued_task(scheduler_stack, meta, work_root):
    ledger, _registry, scheduler, fake_worker, fake_lead, woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root)

    ack = await scheduler.cancel(task.task_id, "撤回", meta)
    assert ack.ok
    stored = ledger.task(task.task_id)
    assert stored is not None and stored.state is TaskState.CANCELLED
    assert fake_worker.stops == []
    assert [item[0] for item in woken] == [task.task_id]
    await _wait_until(lambda: any(n.kind is LeadTriggerKind.TASK_CANCELLED for n in fake_lead.notices))


async def test_cancel_blocked_task_after_question_timeout(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, fake_worker, fake_lead, woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root)
    outcome = await scheduler.dispatch(task.task_id, meta)
    agent_id = outcome.agent_id
    assert agent_id is not None
    session_id = registry.get(agent_id).session_id
    ask = PermissionAsk(
        question_id="q-blocked",
        task_id=task.task_id,
        agent_id=agent_id,
        tool="bash",
        options=(PermissionDecision.REJECT,),
        expires_at=add_seconds_ts(utc_now_ts(), 30),
    )
    scheduler.track_question(ask, task.task_id, agent_id, session_id, "trace-q")
    scheduler.on_question_timeout("q-blocked")
    await _wait_until(lambda: registry.get(agent_id).hibernated)
    stops_before = len(fake_worker.stops)

    ack = await scheduler.cancel(task.task_id, "结束", meta)
    assert ack.ok
    stored = ledger.task(task.task_id)
    assert stored is not None and stored.state is TaskState.CANCELLED
    assert len(fake_worker.stops) == stops_before
    row = registry.get(agent_id)
    assert row is not None
    assert row.state is AgentState.IDLE
    assert row.hibernated is True
    assert row.current_task is None
    assert [item[0] for item in woken] == [task.task_id]
    await _wait_until(lambda: any(n.kind is LeadTriggerKind.TASK_CANCELLED for n in fake_lead.notices))


async def test_recover_on_startup_fails_active_tasks_only(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, _fake_worker, fake_lead, woken = scheduler_stack
    descriptor = AgentDescriptor(
        agent_id="w-keep",
        profile="worker-profile",
        runtime=RuntimeKind.DSH,
        workspace=str(work_root),
        updated_at=utc_now_ts(),
        role="worker",
        capabilities=("python",),
        state=AgentState.IDLE,
        hibernated=False,
        current_task=None,
        session_id="s-keep",
    )
    assert registry.register(descriptor, meta).ok
    before = registry.get("w-keep")

    _, running_task = _create_task(ledger, meta, work_root, request="运行中")
    ledger.transition(running_task.task_id, TaskState.RUNNING, "dispatched", utc_now_ts(), meta, "w-ghost-1")
    _, blocked_task = _create_task(ledger, meta, work_root, request="阻塞中")
    ledger.transition(blocked_task.task_id, TaskState.RUNNING, "dispatched", utc_now_ts(), meta, "w-ghost-2")
    ledger.transition(blocked_task.task_id, TaskState.BLOCKED, "question_timeout", utc_now_ts(), meta)
    _, queued_task = _create_task(ledger, meta, work_root, request="排队中")
    queued_id = queued_task.task_id

    report = scheduler.recover_on_startup(meta)
    assert report.running_failed == 1
    assert report.blocked_failed == 1
    assert report.queued_left == 1
    assert report.pending_triggers == 2

    running_now = ledger.task(running_task.task_id)
    assert running_now is not None
    assert running_now.state is TaskState.FAILED
    assert running_now.assignee == "w-ghost-1"
    assert ledger.events(running_task.task_id)[-1].cause == "hub_restart"
    blocked_now = ledger.task(blocked_task.task_id)
    assert blocked_now is not None
    assert blocked_now.state is TaskState.FAILED
    assert blocked_now.assignee == "w-ghost-2"
    assert ledger.events(blocked_task.task_id)[-1].cause == "hub_restart"

    await asyncio.sleep(0.05)
    queued_now = ledger.task(queued_id)
    assert queued_now is not None and queued_now.state is TaskState.QUEUED
    assert registry.get("w-keep") == before
    assert woken == []
    await _wait_until(lambda: sum(1 for n in fake_lead.notices if n.kind is LeadTriggerKind.TASK_FAILED) == 2)


async def test_lead_unavailable_retries_until_accepted(scheduler_stack, meta, work_root):
    ledger, registry, scheduler, fake_worker, fake_lead, woken = scheduler_stack
    _user_task, task = _create_task(ledger, meta, work_root)
    outcome = await scheduler.dispatch(task.task_id, meta)
    agent_id = outcome.agent_id
    assert agent_id is not None
    fake_lead.status = "unavailable"
    _complete_and_release(ledger, scheduler, task.task_id, agent_id, meta)

    await _wait_until(lambda: len(fake_lead.notices) >= 1 and len(ledger.pending_lead_triggers()) == 1)
    assert fake_lead.notices[0].kind is LeadTriggerKind.TASK_DONE
    assert fake_lead.notices[0].trigger_seq > 0
    assert ledger.pending_lead_triggers()[0].delivered_at is None
    assert registry.get(agent_id).state is AgentState.IDLE
    assert fake_worker.stops == []

    fake_lead.status = "accepted"
    await _wait_until(lambda: ledger.pending_lead_triggers() == () and len(fake_lead.notices) >= 2)
    assert [item[0] for item in woken] == [task.task_id]
    assert all(notice.kind is LeadTriggerKind.TASK_DONE for notice in fake_lead.notices)

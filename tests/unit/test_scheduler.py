"""调度核心契约测试。"""

from __future__ import annotations

import asyncio

from agent_hub.domain import (
    ErrorCode,
    LeadTriggerKind,
    RequestMeta,
    RoundOutcome,
    StopReason,
    TaskResult,
    TaskSpec,
    TaskState,
    add_seconds_ts,
    utc_now_ts,
)
from agent_hub.errors import AcpError


def _spec(
    deadline: str | None = None, worker: str = "worker-profile", capabilities: tuple[str, ...] = ("python",)
) -> TaskSpec:
    return TaskSpec(
        goal="实现功能",
        acceptance="测试通过",
        deadline=deadline or add_seconds_ts(utc_now_ts(), 60),
        worker=worker,
        capabilities=capabilities,
    )


async def _create(ledger, meta: RequestMeta, **kwargs):
    user_task = ledger.open_user_task("用户任务", meta)
    task = ledger.create_task(user_task.user_task_id, _spec(**kwargs), meta)
    return user_task, task


async def _wait_until(predicate, limit_s: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + limit_s
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("条件等待超时")


async def test_dispatch_profile_creates_session_and_complete_notifies_lead(scheduler_stack, meta):
    ledger, registry, scheduler, fake_acp, woken = scheduler_stack
    _user_task, task = await _create(ledger, meta)
    outcome = await scheduler.dispatch(task.task_id, meta)
    assert outcome.status == "dispatched"
    assert outcome.agent_id is not None
    agent_id = outcome.agent_id
    assert registry.get(agent_id).state.value == "busy"
    assert ledger.task(task.task_id).state is TaskState.RUNNING
    assert fake_acp.prompts and fake_acp.prompts[0][2] == task.task_id

    result = TaskResult(task.task_id, "完成", refs=("commit:1",), usage={"tokens": 2})
    ledger.attach_result(result, RequestMeta(trace_id="worker", actor=agent_id), utc_now_ts())
    scheduler.release_agent(agent_id, meta)
    await _wait_until(lambda: ledger.task(task.task_id).state is TaskState.DONE and fake_acp.notices != [])
    await _wait_until(lambda: registry.get(agent_id).state.value == "idle")
    assert ledger.result(task.task_id) == result
    assert len(fake_acp.notices) == 1
    notice = fake_acp.notices[0]
    assert notice.kind is LeadTriggerKind.TASK_DONE
    assert notice.request == "用户任务"
    assert notice.result == result
    assert ledger.pending_lead_triggers() == ()
    assert any(item[0] == task.task_id for item in woken)


async def test_capability_mismatch_is_terminal(scheduler_stack, meta):
    ledger, _registry, scheduler, _fake_acp, _woken = scheduler_stack
    _user_task, task = await _create(ledger, meta, capabilities=("rust",))
    outcome = await scheduler.dispatch(task.task_id, meta)
    assert outcome.status == "rejected"
    assert outcome.reason == "capability"
    assert ledger.task(task.task_id).state is TaskState.FAILED
    await _wait_until(lambda: ledger.pending_lead_triggers() == ())


async def test_round_end_turn_keeps_running(scheduler_stack, meta):
    ledger, _registry, scheduler, _fake_acp, _woken = scheduler_stack
    _user_task, task = await _create(ledger, meta)
    outcome = await scheduler.dispatch(task.task_id, meta)
    assert outcome.agent_id is not None
    scheduler.on_round_finished(
        task.task_id,
        RoundOutcome(
            task_id=task.task_id,
            stop_reason=StopReason.END_TURN,
            round_id=f"r-{task.task_id}-1-1",
        ),
    )
    assert ledger.task(task.task_id).state is TaskState.RUNNING
    # 重复的 round_id 只处理一次，不影响任务状态。
    scheduler.on_round_finished(
        task.task_id,
        RoundOutcome(
            task_id=task.task_id,
            stop_reason=StopReason.END_TURN,
            round_id=f"r-{task.task_id}-1-1",
        ),
    )
    assert ledger.task(task.task_id).state is TaskState.RUNNING


async def test_round_error_fails(scheduler_stack, meta):
    ledger, registry, scheduler, _fake_acp, _woken = scheduler_stack
    _user_task, task = await _create(ledger, meta)
    outcome = await scheduler.dispatch(task.task_id, meta)
    assert outcome.agent_id is not None
    scheduler.on_round_finished(
        task.task_id,
        RoundOutcome(
            task_id=task.task_id,
            stop_reason=StopReason.ERROR,
            round_id=f"r-{task.task_id}-1-1",
        ),
    )
    await _wait_until(lambda: ledger.task(task.task_id).state is TaskState.FAILED)
    await _wait_until(lambda: registry.get(outcome.agent_id).state.value == "idle")


async def test_cancel_running_task(scheduler_stack, meta):
    ledger, registry, scheduler, fake_acp, _woken = scheduler_stack
    _user_task, task = await _create(ledger, meta)
    outcome = await scheduler.dispatch(task.task_id, meta)
    assert outcome.agent_id is not None
    ack = await scheduler.cancel(task.task_id, "不需要了", meta)
    assert ack.ok
    assert ledger.task(task.task_id).state is TaskState.CANCELLED
    assert fake_acp.cancels
    await _wait_until(lambda: registry.get(outcome.agent_id).state.value == "idle")
    await _wait_until(lambda: len(fake_acp.notices) == 1)
    assert fake_acp.notices[0].kind is LeadTriggerKind.TASK_CANCELLED


async def test_session_closed_fails_active_task(scheduler_stack, meta):
    ledger, registry, scheduler, _fake_acp, _woken = scheduler_stack
    _user_task, task = await _create(ledger, meta)
    outcome = await scheduler.dispatch(task.task_id, meta)
    assert outcome.agent_id is not None
    descriptor = registry.get(outcome.agent_id)
    scheduler.on_session_closed(outcome.agent_id, descriptor.session_id, "host_lost")
    assert ledger.task(task.task_id).state is TaskState.FAILED
    assert registry.get(outcome.agent_id).state.value == "offline"
    await _wait_until(lambda: len(_fake_acp.notices) == 1)
    assert _fake_acp.notices[0].kind is LeadTriggerKind.TASK_FAILED


async def test_deadline_expires_running_task(scheduler_stack, meta):
    ledger, _registry, scheduler, _fake_acp, _woken = scheduler_stack
    _user_task, task = await _create(ledger, meta, deadline=add_seconds_ts(utc_now_ts(), 0.2))
    outcome = await scheduler.dispatch(task.task_id, meta)
    assert outcome.status == "dispatched"
    await asyncio.sleep(0.5)
    assert ledger.task(task.task_id).state is TaskState.FAILED
    events = ledger.events(task.task_id)
    assert any(event.cause == "deadline_exceeded" for event in events)


async def test_submit_idempotent_and_pump_dispatches(scheduler_stack, meta):
    ledger, _registry, scheduler, fake_acp, _woken = scheduler_stack
    _user_task, task = await _create(ledger, meta)
    receipt = await scheduler.submit(task, meta)
    assert receipt.accepted
    receipt2 = await scheduler.submit(task, meta)
    assert receipt2.accepted
    await _wait_until(lambda: ledger.task(task.task_id).state is TaskState.RUNNING)
    assert len(fake_acp.prompts) == 1


async def test_dispatch_retryable_host_error(scheduler_stack, meta):
    ledger, _registry, scheduler, fake_acp, _woken = scheduler_stack
    _user_task, task = await _create(ledger, meta)
    fake_acp.raise_new_session = AcpError(ErrorCode.UNAVAILABLE, "host down")
    outcome = await scheduler.dispatch(task.task_id, meta)
    assert outcome.status == "queued"
    assert outcome.reason == "offline"
    assert ledger.task(task.task_id).state is TaskState.QUEUED
    assert fake_acp.prompts == []

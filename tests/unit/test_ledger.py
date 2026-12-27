"""任务账本契约测试。"""

from __future__ import annotations

from datetime import timedelta

import pytest

from agent_hub.domain import (
    ErrorCode,
    LeadTriggerKind,
    RequestMeta,
    TaskFilter,
    TaskResult,
    TaskSpec,
    TaskState,
    UserTaskState,
    add_seconds_ts,
    utc_now,
    utc_now_ts,
)
from agent_hub.errors import LedgerError
from agent_hub.hub.ledger import TaskLedger

_WORKSPACE = "/work/project"


def _spec(
    deadline: str,
    worker: str = "w1",
    capabilities: tuple[str, ...] = (),
    workspace: str = _WORKSPACE,
) -> TaskSpec:
    return TaskSpec(
        goal="目标",
        acceptance="验收",
        deadline=deadline,
        workspace=workspace,
        worker=worker,
        capabilities=capabilities,
    )


def test_user_task_and_task_lifecycle(ledger_stack, meta: RequestMeta) -> None:
    ledger: TaskLedger
    ledger, _registry = ledger_stack
    user_task = ledger.open_user_task("完整原文" * 100, meta)
    assert user_task.state is UserTaskState.OPEN
    assert ledger.user_task(user_task.user_task_id).request == "完整原文" * 100
    deadline = add_seconds_ts(utc_now_ts(), 60)
    task = ledger.create_task(
        user_task.user_task_id,
        _spec(deadline, capabilities=("python",)),
        meta,
    )
    assert task.state is TaskState.QUEUED
    assert task.attempts == 0
    assert task.spec.workspace == _WORKSPACE
    events = ledger.events(task.task_id)
    assert len(events) == 1 and events[0].from_state is None and events[0].to_state is TaskState.QUEUED
    assert ledger.task(task.task_id).spec == task.spec

    running = ledger.transition(task.task_id, TaskState.RUNNING, "dispatched", utc_now_ts(), meta, "a1")
    assert running.to_state is TaskState.RUNNING
    assert ledger.task(task.task_id).attempts == 1
    assert ledger.task(task.task_id).assignee == "a1"

    result = TaskResult(task_id=task.task_id, summary="完成了", refs=("commit:1",), usage={"tokens": 3})
    done_event = ledger.attach_result(result, RequestMeta(trace_id="t", actor="a1"), add_seconds_ts(running.at, 1))
    assert done_event.to_state is TaskState.DONE
    stored = ledger.result(task.task_id)
    assert stored == result

    finished = ledger.finish_user_task(user_task.user_task_id, UserTaskState.DONE, meta)
    assert finished.ok is True
    assert ledger.user_task(user_task.user_task_id).state is UserTaskState.DONE
    assert ledger.finish_user_task(user_task.user_task_id, UserTaskState.DONE, meta).ok is True
    assert ledger.finish_user_task(user_task.user_task_id, UserTaskState.CANCELLED, meta).ok is False


def test_finish_conflicts_with_active_tasks(ledger_stack, meta: RequestMeta) -> None:
    ledger, _registry = ledger_stack
    user_task = ledger.open_user_task("x", meta)
    ledger.create_task(user_task.user_task_id, _spec(add_seconds_ts(utc_now_ts(), 60)), meta)
    ack = ledger.finish_user_task(user_task.user_task_id, UserTaskState.DONE, meta)
    assert ack.ok is False and ack.error is not None
    assert ack.error.code is ErrorCode.CONFLICT
    assert ledger.finish_user_task(999, UserTaskState.DONE, meta).error.code is ErrorCode.NOT_FOUND


def test_transition_rules_and_attach_result_errors(ledger_stack, meta: RequestMeta) -> None:
    ledger, _registry = ledger_stack
    user_task = ledger.open_user_task("x", meta)
    task = ledger.create_task(user_task.user_task_id, _spec(add_seconds_ts(utc_now_ts(), 60)), meta)
    with pytest.raises(LedgerError) as exc:
        ledger.transition(task.task_id, TaskState.DONE, "bad", utc_now_ts(), meta, None)
    assert exc.value.code is ErrorCode.CONFLICT
    with pytest.raises(LedgerError) as exc:
        ledger.transition(task.task_id, TaskState.QUEUED, "same", utc_now_ts(), meta, None)
    assert exc.value.code is ErrorCode.CONFLICT
    ledger.transition(task.task_id, TaskState.RUNNING, "go", utc_now_ts(), meta, "w1")
    with pytest.raises(LedgerError) as exc:
        ledger.attach_result(
            TaskResult(task.task_id, "by-other"),
            RequestMeta(trace_id="t", actor="w2"),
            utc_now_ts(),
        )
    assert exc.value.code is ErrorCode.CONFLICT

    # 第二个 running 任务撞 assignee 唯一索引。
    task2 = ledger.create_task(user_task.user_task_id, _spec(add_seconds_ts(utc_now_ts(), 60)), meta)
    with pytest.raises(LedgerError) as exc:
        ledger.transition(task2.task_id, TaskState.RUNNING, "go", utc_now_ts(), meta, "w1")
    assert exc.value.code is ErrorCode.CONFLICT


def test_result_idempotency(ledger_stack, meta: RequestMeta) -> None:
    ledger, _registry = ledger_stack
    user_task = ledger.open_user_task("x", meta)
    task = ledger.create_task(user_task.user_task_id, _spec(add_seconds_ts(utc_now_ts(), 60)), meta)
    ledger.transition(task.task_id, TaskState.RUNNING, "go", utc_now_ts(), meta, "w1")
    worker_meta = RequestMeta(trace_id="t", actor="w1")
    result = TaskResult(task.task_id, "done", refs=("a",), usage={"n": 1})
    first = ledger.attach_result(result, worker_meta, utc_now_ts())
    second = ledger.attach_result(result, worker_meta, add_seconds_ts(utc_now_ts(), 5))
    assert first.seq == second.seq
    assert len(ledger.events(task.task_id)) == 3
    with pytest.raises(LedgerError) as exc:
        ledger.attach_result(TaskResult(task.task_id, "different"), worker_meta, utc_now_ts())
    assert exc.value.code is ErrorCode.CONFLICT


def test_lead_triggers_and_pagination(ledger_stack, meta: RequestMeta) -> None:
    ledger, _registry = ledger_stack
    user_task = ledger.open_user_task("x", meta)
    task = ledger.create_task(user_task.user_task_id, _spec(add_seconds_ts(utc_now_ts(), 60)), meta)
    trigger = ledger.append_lead_trigger(
        user_task.user_task_id, task.task_id, LeadTriggerKind.TASK_DONE, utc_now_ts(), meta
    )
    assert ledger.pending_lead_triggers()[0].seq == trigger.seq
    ack = ledger.mark_lead_trigger_delivered(trigger.seq, utc_now_ts(), meta)
    assert ack.ok and ledger.pending_lead_triggers() == ()
    assert ledger.mark_lead_trigger_delivered(trigger.seq, utc_now_ts(), meta).ok
    ledger.transition(task.task_id, TaskState.CANCELLED, "cancel", utc_now_ts(), meta)
    assert ledger.finish_user_task(user_task.user_task_id, UserTaskState.CANCELLED, meta).ok
    with pytest.raises(LedgerError) as exc:
        ledger.create_task(user_task.user_task_id, _spec(add_seconds_ts(utc_now_ts(), 60)), meta)
    assert exc.value.code is ErrorCode.CONFLICT
    with pytest.raises(LedgerError) as exc:
        ledger.append_lead_trigger(user_task.user_task_id, task.task_id, LeadTriggerKind.TASK_DONE, utc_now_ts(), meta)
    assert exc.value.code is ErrorCode.CONFLICT

    # 分页：新建多个任务并翻页。
    user2 = ledger.open_user_task("y", meta)
    created = [ledger.create_task(user2.user_task_id, _spec(add_seconds_ts(utc_now_ts(), 60)), meta) for _ in range(5)]
    page1 = ledger.page(TaskFilter(user_task_id=user2.user_task_id, limit=2))
    assert len(page1.tasks) == 2 and page1.next_cursor is not None
    page2 = ledger.page(TaskFilter(user_task_id=user2.user_task_id, limit=2, cursor=page1.next_cursor))
    assert len(page2.tasks) == 2
    assert all(item.spec.workspace == _WORKSPACE for item in page1.tasks + page2.tasks)
    seen = {task.task_id for task in page1.tasks + page2.tasks}
    assert seen.issubset({task.task_id for task in created})


def test_quota_validation(ledger_stack, meta: RequestMeta) -> None:
    ledger, _registry = ledger_stack
    user_task = ledger.open_user_task("x", meta)
    with pytest.raises(LedgerError) as exc:
        ledger.create_task(
            user_task.user_task_id,
            TaskSpec(
                goal="g" * (8 * 1024 + 1),
                acceptance="a",
                deadline=add_seconds_ts(utc_now_ts(), 60),
                workspace=_WORKSPACE,
                worker="w",
            ),
            meta,
        )
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(LedgerError) as exc:
        ledger.create_task(
            user_task.user_task_id,
            TaskSpec(
                goal="g",
                acceptance="a",
                deadline=(utc_now() - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                workspace=_WORKSPACE,
                worker="w",
            ),
            meta,
        )
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


@pytest.mark.parametrize(
    "workspace",
    [
        "",
        "relative/path",
        "/" + "a" * 4096,
    ],
)
def test_workspace_validation(ledger_stack, meta: RequestMeta, workspace: str) -> None:
    ledger, _registry = ledger_stack
    user_task = ledger.open_user_task("x", meta)
    with pytest.raises(LedgerError) as exc:
        ledger.create_task(
            user_task.user_task_id,
            _spec(add_seconds_ts(utc_now_ts(), 60), workspace=workspace),
            meta,
        )
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT

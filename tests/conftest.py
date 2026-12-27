"""pytest 共享夹具与进程内假实现。"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_hub.acp.client import AcpClient
from agent_hub.audit import AuditConfig, AuditLog
from agent_hub.domain import (
    Ack,
    LeadDelivery,
    LeadNotice,
    PendingPage,
    PromptTicket,
    RequestMeta,
    SessionHandle,
    TaskState,
    TaskView,
    TaskWaitResult,
    WorkerProfile,
    add_seconds_ts,
    utc_now_ts,
)
from agent_hub.errors import AcpError
from agent_hub.hub.ledger import TaskLedger
from agent_hub.hub.registry import Registry


@pytest.fixture
def meta() -> RequestMeta:
    return RequestMeta(trace_id="trace-test", actor="lead")


@pytest.fixture
def audit_log(tmp_path: Path) -> AuditLog:
    log = AuditLog(AuditConfig(dir=str(tmp_path / "audit")))
    log.open()
    yield log
    log.close()


@pytest.fixture
def ledger_stack(tmp_path: Path, audit_log: AuditLog) -> tuple[TaskLedger, Registry]:
    ledger = TaskLedger(str(tmp_path / "hub.db"), audit_log)
    ledger.open()
    registry = Registry(audit_log)
    registry.attach(ledger.storage)
    registry.reset_stale_sessions()
    yield ledger, registry
    ledger.close()


class FakeAcp:
    """供调度核心与工具面测试使用的进程内 ACP 替身。"""

    def __init__(self) -> None:
        self.profiles: tuple[WorkerProfile, ...] = (WorkerProfile(name="worker-profile", capabilities=("python",)),)
        self.notices: list[LeadNotice] = []
        self.prompts: list[tuple[str, str, int | None]] = []
        self.cancels: list[str] = []
        self.closed: list[str] = []
        self.deliver_status = "delivered"
        self.pending_page = PendingPage()
        self.resolve_ack = Ack(ok=True)
        self.resolves: list[tuple[str, object, str, object]] = []
        self.session_seq = 0
        self.round_seq = 0
        self.raise_profiles: AcpError | None = None
        self.raise_new_session: AcpError | None = None
        self.raise_prompt: AcpError | None = None

    def worker_profiles(self) -> tuple[WorkerProfile, ...]:
        if self.raise_profiles is not None:
            raise self.raise_profiles
        return self.profiles

    async def new_worker_session(self, agent_id: str, profile: str, meta: RequestMeta) -> SessionHandle:
        if self.raise_new_session is not None:
            raise self.raise_new_session
        self.session_seq += 1
        return SessionHandle(session_id=f"s-{self.session_seq}", agent_id=agent_id, capabilities=("python",))

    async def prompt(
        self,
        session: str,
        text: str,
        meta: RequestMeta,
        task_id: int | None = None,
        timeout_s: int | None = None,
    ) -> PromptTicket:
        if self.raise_prompt is not None:
            raise self.raise_prompt
        self.round_seq += 1
        now = utc_now_ts()
        self.prompts.append((session, text, task_id))
        return PromptTicket(
            round_id=f"r-{task_id}-{self.round_seq}-1",
            task_id=task_id,
            session_id=session,
            started_at=now,
            deadline_at=add_seconds_ts(now, timeout_s or 3600),
        )

    async def cancel(self, session: str, reason: str, meta: RequestMeta) -> Ack:
        self.cancels.append(session)
        return Ack(ok=True)

    async def close(self, session: str, reason: str, meta: RequestMeta) -> Ack:
        self.closed.append(session)
        return Ack(ok=True)

    async def notify_lead(self, notice: LeadNotice, meta: RequestMeta) -> LeadDelivery:
        self.notices.append(notice)
        session_id = "lead-session" if self.deliver_status != "unavailable" else None
        return LeadDelivery(status=self.deliver_status, session_id=session_id, at=utc_now_ts())

    def pending(self, task_id: int | None = None) -> PendingPage:
        return self.pending_page

    async def resolve(
        self,
        question_id: str,
        decision: object,
        text: str,
        source: object,
        meta: RequestMeta,
    ) -> Ack:
        self.resolves.append((question_id, decision, text, source))
        return self.resolve_ack

    def make_wait_result(self, view: TaskView, timed_out: bool = False) -> TaskWaitResult:
        return TaskWaitResult(task=view, timed_out=timed_out)


@pytest.fixture
def fake_acp() -> FakeAcp:
    return FakeAcp()


@pytest.fixture
async def scheduler_stack(ledger_stack: tuple[TaskLedger, Registry], audit_log: AuditLog, fake_acp: FakeAcp):
    from agent_hub.hub.scheduler import Scheduler, SchedulerConfig

    ledger, registry = ledger_stack
    woken: list[tuple[int, TaskView]] = []

    def wake(task_id: int, view: TaskView) -> None:
        woken.append((task_id, view))

    scheduler = Scheduler(
        ledger,
        registry,
        fake_acp,  # type: ignore[arg-type]
        audit_log,
        SchedulerConfig(
            max_dispatch_tries=2,
            backoff_base_s=0,
            backoff_max_s=0,
            lead_retry_base_s=0,
            lead_retry_max_s=0,
        ),
        wake_task=wake,
    )
    await scheduler.start()
    yield ledger, registry, scheduler, fake_acp, woken
    await scheduler.stop()


def make_task(ledger: TaskLedger, meta: RequestMeta, deadline: str | None = None):
    from agent_hub.domain import TaskSpec

    user_task = ledger.open_user_task("完整用户任务", meta)
    task = ledger.create_task(
        user_task.user_task_id,
        TaskSpec(
            goal="实现功能",
            acceptance="测试通过",
            deadline=deadline or add_seconds_ts(utc_now_ts(), 60),
            worker="worker-profile",
            capabilities=("python",),
        ),
        meta,
    )
    return user_task, task


__all__ = ["AcpClient", "FakeAcp", "TaskState", "make_task"]

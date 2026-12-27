"""pytest 共享夹具与进程内假实现。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agent_hub.audit import AuditConfig, AuditLog
from agent_hub.domain import (
    Ack,
    ErrorCode,
    ErrorEnvelope,
    LeadDelivery,
    LeadNotice,
    PendingPage,
    PromptTicket,
    RequestMeta,
    RuntimeKind,
    SessionHandle,
    TaskView,
    WorkerProfile,
    add_seconds_ts,
    utc_now_ts,
)
from agent_hub.errors import WorkerAdapterError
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
    registry.reset_startup_sessions()
    yield ledger, registry
    ledger.close()


@pytest.fixture
def work_root(tmp_path: Path) -> Path:
    root = tmp_path / "work"
    root.mkdir()
    return root


@pytest.fixture
def profiles() -> tuple[WorkerProfile, ...]:
    return (
        WorkerProfile(
            name="worker-profile",
            runtime=RuntimeKind.DSH,
            capabilities=("python",),
        ),
        WorkerProfile(
            name="claude-profile",
            runtime=RuntimeKind.CLAUDE,
            capabilities=("review",),
        ),
    )


class FakeWorkerAdapter:
    """供调度核心与工具面测试使用的 worker 适配器替身。"""

    def __init__(self, profiles: tuple[WorkerProfile, ...] = ()) -> None:
        self.profile_runtimes = {item.name: item.runtime for item in profiles}
        self.sessions: list[tuple[str, str, str]] = []
        self.resumed: list[tuple[str, str, str, str]] = []
        self.prompts: list[tuple[SessionHandle, str, int | None]] = []
        self.stops: list[tuple[SessionHandle, str]] = []
        self.pending_page = PendingPage()
        self.resolve_ack = Ack(ok=True)
        self.resolves: list[tuple[str, Any]] = []
        self.raise_open: BaseException | None = None
        self.raise_resume: BaseException | None = None
        self.raise_prompt: BaseException | None = None
        self.raise_stop: BaseException | None = None
        self.session_seq = 0
        self.round_seq = 0

    def _handle(self, agent_id: str, session_id: str, profile: str, workspace: str) -> SessionHandle:
        return SessionHandle(
            session_id=session_id,
            agent_id=agent_id,
            runtime=self.profile_runtimes.get(profile, RuntimeKind.DSH),
            workspace=workspace,
        )

    async def open_worker(
        self,
        agent_id: str,
        profile: str,
        workspace: str,
        meta: RequestMeta,
    ) -> SessionHandle:
        if self.raise_open is not None:
            raise self.raise_open
        self.session_seq += 1
        session_id = f"s-{self.session_seq}"
        self.sessions.append((agent_id, profile, workspace))
        return self._handle(agent_id, session_id, profile, workspace)

    async def resume_worker(
        self,
        agent_id: str,
        session_id: str,
        profile: str,
        workspace: str,
        meta: RequestMeta,
    ) -> SessionHandle:
        if self.raise_resume is not None:
            raise self.raise_resume
        self.resumed.append((agent_id, session_id, profile, workspace))
        return self._handle(agent_id, session_id, profile, workspace)

    async def prompt(
        self,
        handle: SessionHandle,
        text: str,
        meta: RequestMeta,
        task_id: int | None = None,
        timeout_s: int | None = None,
    ) -> PromptTicket:
        if self.raise_prompt is not None:
            raise self.raise_prompt
        self.round_seq += 1
        now = utc_now_ts()
        self.prompts.append((handle, text, task_id))
        return PromptTicket(
            round_id=f"r-{task_id}-{self.round_seq}-1",
            task_id=task_id,
            session_id=handle.session_id,
            started_at=now,
            deadline_at=add_seconds_ts(now, timeout_s or 3600),
        )

    async def stop_worker(self, handle: SessionHandle, reason: str, meta: RequestMeta) -> Ack:
        if self.raise_stop is not None:
            raise self.raise_stop
        self.stops.append((handle, reason))
        return Ack(ok=True)

    def pending(self, task_id: int | None = None) -> PendingPage:
        return self.pending_page

    async def resolve(self, question_id: str, answer: Any, meta: RequestMeta) -> Ack:
        self.resolves.append((question_id, answer))
        return self.resolve_ack

    def fail(self, code: ErrorCode = ErrorCode.UNAVAILABLE, message: str = "fake failure") -> WorkerAdapterError:
        return WorkerAdapterError(code, message)


class FakeLeadInjector:
    """lead 注入适配器替身。"""

    def __init__(self) -> None:
        self.notices: list[LeadNotice] = []
        self.status = "accepted"
        self.error: ErrorEnvelope | None = None

    async def notify_lead(self, notice: LeadNotice, meta: RequestMeta) -> LeadDelivery:
        self.notices.append(notice)
        if self.status == "accepted":
            return LeadDelivery(status="accepted", at=utc_now_ts(), session_id="lead-session")
        return LeadDelivery(
            status="unavailable",
            at=utc_now_ts(),
            error=self.error or ErrorEnvelope(ErrorCode.UNAVAILABLE, "lead unavailable"),
        )


@pytest.fixture
def fake_worker(profiles: tuple[WorkerProfile, ...]) -> FakeWorkerAdapter:
    return FakeWorkerAdapter(profiles)


@pytest.fixture
def fake_lead() -> FakeLeadInjector:
    return FakeLeadInjector()


@pytest.fixture
async def scheduler_stack(
    ledger_stack: tuple[TaskLedger, Registry],
    audit_log: AuditLog,
    fake_worker: FakeWorkerAdapter,
    fake_lead: FakeLeadInjector,
    profiles: tuple[WorkerProfile, ...],
    work_root: Path,
):
    from agent_hub.hub.scheduler import Scheduler, SchedulerConfig

    ledger, registry = ledger_stack
    woken: list[tuple[int, TaskView]] = []

    def wake(task_id: int, view: TaskView) -> None:
        woken.append((task_id, view))

    scheduler = Scheduler(
        ledger,
        registry,
        fake_worker,
        fake_lead,
        audit_log,
        config=SchedulerConfig(
            max_dispatch_tries=2,
            backoff_base_s=0,
            backoff_max_s=0,
            lead_retry_base_s=0,
            lead_retry_max_s=0,
        ),
        wake_task=wake,
        profiles=profiles,
        allowed_workspace_roots=(str(work_root),),
    )
    await scheduler.start()
    yield ledger, registry, scheduler, fake_worker, fake_lead, woken
    await scheduler.stop()


def make_task(
    ledger: TaskLedger,
    meta: RequestMeta,
    workspace: Path,
    *,
    worker: str = "worker-profile",
    capabilities: tuple[str, ...] = ("python",),
    deadline: str | None = None,
):
    from agent_hub.domain import TaskSpec

    user_task = ledger.open_user_task("完整用户任务", meta)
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


__all__ = ["FakeLeadInjector", "FakeWorkerAdapter", "make_task"]

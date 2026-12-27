"""调度核心：任务队列、worker session 占用、轮次收尾、超时与 lead 触发投递。"""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass
from typing import Any

from agent_hub.acp.client import AcpClient
from agent_hub.audit import AuditLog
from agent_hub.domain import (
    TERMINAL_TASK_STATES,
    Ack,
    AgentDescriptor,
    AgentPage,
    AgentQuery,
    AgentState,
    AuditRecord,
    DispatchOutcome,
    ElicitationAsk,
    ErrorCode,
    ErrorEnvelope,
    LeadNotice,
    LeadTriggerKind,
    PermissionAsk,
    RequestMeta,
    RoundOutcome,
    StopReason,
    Task,
    TaskReceipt,
    TaskState,
    TaskView,
    UserTaskState,
    add_seconds_ts,
    seconds_between,
    utc_now_ts,
)
from agent_hub.errors import AcpError, AuditError, HubError, LedgerError
from agent_hub.hub.ledger import TaskLedger
from agent_hub.hub.registry import Registry
from agent_hub.observability import get_logger
from agent_hub.serde import utf8_size

_LOG = get_logger("scheduler")


@dataclass(frozen=True, slots=True)
class SchedulerConfig:
    """调度核心只读配置。"""

    queue_capacity: int = 1024
    max_dispatch_tries: int = 5
    backoff_base_s: int = 1
    backoff_max_s: int = 30
    prompt_timeout_s: int = 10
    round_timeout_s: int = 3600
    max_inflight_dispatch: int = 64
    max_question_watches: int = 256
    lead_retry_base_s: int = 1
    lead_retry_max_s: int = 30
    shutdown_drain_s: int = 5


@dataclass(slots=True)
class QueueEntry:
    task_id: int
    worker: str
    deadline: str
    enqueued_at: str
    dispatch_tries: int = 0
    next_attempt_at: str | None = None
    last_error: ErrorEnvelope | None = None


@dataclass(slots=True)
class InflightRecord:
    task_id: int
    trace_id: str
    admitted_at: str
    phase: str = "admitted"
    agent_id: str | None = None
    session_id: str | None = None
    newly_created: bool = False
    dispatch_tries: int = 0
    reused: bool = False
    cancel_requested: bool = False


@dataclass(slots=True)
class RoundWatch:
    task_id: int
    agent_id: str
    session_id: str
    round_id: str
    trace_id: str
    prompt_at: str
    deadline_at: str
    round_deadline_at: str
    cancel_requested: bool = False
    last_stop_reason: StopReason | None = None


@dataclass(slots=True)
class QuestionWatch:
    question_id: str
    task_id: int
    agent_id: str
    session_id: str
    ask: PermissionAsk | ElicitationAsk
    expires_at: str
    trace_id: str
    trigger_seq: int | None = None
    closed_at: str | None = None
    outcome: str | None = None


class _DispatchFailure(Exception):
    def __init__(
        self,
        *,
        reason: str,
        code: ErrorCode,
        message: str,
        retryable: bool,
        cause: str | None = None,
        already_terminal: bool = False,
    ) -> None:
        self.reason = reason
        self.code = code
        self.message = message
        self.retryable = retryable
        self.cause = cause or reason
        self.already_terminal = already_terminal
        super().__init__(message)

    @property
    def envelope(self) -> ErrorEnvelope:
        return ErrorEnvelope(self.code, self.message)

    def outcome(self, task_id: int) -> DispatchOutcome:
        status = "queued" if self.retryable else "rejected"
        return DispatchOutcome(status=status, task_id=task_id, error=self.envelope, reason=self.reason)


class Scheduler:
    """调度核心组件。"""

    def __init__(
        self,
        ledger: TaskLedger,
        registry: Registry,
        acp: AcpClient,
        audit: AuditLog,
        config: SchedulerConfig | None = None,
        wake_task: Any = None,
    ) -> None:
        self._ledger = ledger
        self._registry = registry
        self._acp = acp
        self._audit = audit
        self.config = config or SchedulerConfig()
        self._wake_task = wake_task
        self._entries: dict[int, QueueEntry] = {}
        self._inflight: dict[int, InflightRecord] = {}
        self._dispatching: set[int] = set()
        self._reserved: dict[str, int] = {}
        self._rounds: dict[int, RoundWatch] = {}
        self._questions: dict[str, QuestionWatch] = {}
        self._terminal_triggered: set[int] = set()
        self._question_triggered: set[str] = set()
        self._processed_round_ids: set[str] = set()
        self._processed_round_keys: set[tuple[object, ...]] = set()
        self._timers: dict[tuple[str, int], asyncio.TimerHandle] = {}
        self._pump_task: asyncio.Task[None] | None = None
        self._pump_again = False
        self._lead_task: asyncio.Task[None] | None = None
        self._lead_need_again = False
        self._lead_failures = 0
        self._dispatch_tasks: set[asyncio.Task[Any]] = set()
        self._expire_tasks: set[asyncio.Task[Any]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._agent_seq = 0
        self._run_started_at = utc_now_ts()
        self._started = False
        self._closing = False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """启动调度核心；不恢复旧队列与旧触发。"""
        if self._started:
            return
        self._loop = asyncio.get_running_loop()
        self._run_started_at = utc_now_ts()
        self._started = True
        self._closing = False

    async def stop(self) -> None:
        """停止定时器与后台任务，不主动改写账本里的 running / blocked。"""
        self._closing = True
        for handle in list(self._timers.values()):
            handle.cancel()
        self._timers.clear()
        tasks: list[asyncio.Task[Any]] = []
        for task in [self._pump_task, self._lead_task, *self._dispatch_tasks, *self._expire_tasks]:
            if task is not None and not task.done():
                task.cancel()
                tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._pump_task = None
        self._lead_task = None
        self._dispatch_tasks.clear()
        self._expire_tasks.clear()
        self._started = False

    def set_wake_task(self, callback: Any) -> None:
        """注入 MCP 工具面的 wake_task 回调。"""
        self._wake_task = callback

    # ------------------------------------------------------------------
    # submit / dispatch
    # ------------------------------------------------------------------
    async def submit(self, task: Task, meta: RequestMeta) -> TaskReceipt:
        """把一个已建好的 queued 任务纳入队列。"""
        if not self._started or self._closing:
            return TaskReceipt(
                task_id=task.task_id,
                state=TaskState.QUEUED,
                accepted=False,
                error=ErrorEnvelope(ErrorCode.UNAVAILABLE, "调度核心不可用"),
            )
        try:
            self._validate_meta(meta)
            if not isinstance(task, Task) or task.state is not TaskState.QUEUED:
                raise _invalid("submit 只接受 queued 任务")
            if not task.spec.worker:
                raise _invalid("worker 不能为空")
        except HubError as exc:
            return TaskReceipt(
                task_id=getattr(task, "task_id", 0),
                state=TaskState.QUEUED,
                accepted=False,
                error=exc.envelope,
            )
        existing = self._entries.get(task.task_id)
        if existing is not None:
            if existing.worker != task.spec.worker or existing.deadline != task.spec.deadline:
                return TaskReceipt(
                    task_id=task.task_id,
                    state=TaskState.QUEUED,
                    accepted=False,
                    error=ErrorEnvelope(ErrorCode.CONFLICT, "同一 task_id 的 submit 参数不同"),
                )
            return TaskReceipt(task_id=task.task_id, state=TaskState.QUEUED, accepted=True)
        if task.task_id in self._inflight or task.task_id in self._rounds:
            return TaskReceipt(
                task_id=task.task_id,
                state=TaskState.QUEUED,
                accepted=False,
                error=ErrorEnvelope(ErrorCode.CONFLICT, "任务已在调度中"),
            )
        if len(self._entries) >= self.config.queue_capacity:
            return TaskReceipt(
                task_id=task.task_id,
                state=TaskState.QUEUED,
                accepted=False,
                error=ErrorEnvelope(ErrorCode.UNAVAILABLE, "调度队列已满"),
            )
        now = utc_now_ts()
        self._entries[task.task_id] = QueueEntry(
            task_id=task.task_id,
            worker=task.spec.worker,
            deadline=task.spec.deadline,
            enqueued_at=now,
        )
        self._arm_deadline(task.task_id, task.spec.deadline)
        self._emit(
            layer="sched",
            kind="sched.submit",
            actor=meta.actor,
            target=task.spec.worker,
            task_id=task.task_id,
            user_task_id=task.user_task_id,
            trace_id=meta.trace_id,
            method="submit",
            args={"task_id": task.task_id, "worker": task.spec.worker, "deadline": task.spec.deadline},
        )
        self._schedule_pump()
        return TaskReceipt(task_id=task.task_id, state=TaskState.QUEUED, accepted=True)

    async def dispatch(self, task_id: int, meta: RequestMeta) -> DispatchOutcome:
        """尝试把队列里的任务真正派给 worker session。"""
        if not self._started or self._closing:
            return DispatchOutcome(
                status="queued",
                task_id=task_id,
                reason="offline",
                error=ErrorEnvelope(ErrorCode.UNAVAILABLE, "调度核心不可用"),
            )
        try:
            self._validate_meta(meta)
            if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
                raise _invalid("task_id 必须是正整数")
        except HubError as exc:
            return DispatchOutcome(status="rejected", task_id=task_id, error=exc.envelope, reason="terminal")
        task = self._ledger.task(task_id)
        if task is None:
            return DispatchOutcome(
                status="rejected",
                task_id=task_id,
                reason="not_registered",
                error=ErrorEnvelope(ErrorCode.NOT_FOUND, "任务不存在"),
            )
        if task.state in TERMINAL_TASK_STATES:
            return self._terminal_outcome(task)
        if task.state in {TaskState.RUNNING, TaskState.BLOCKED} or task_id in self._rounds:
            return DispatchOutcome(status="rejected", task_id=task_id, reason="inflight")
        if not task.spec.worker:
            return DispatchOutcome(
                status="rejected",
                task_id=task_id,
                reason="not_registered",
                error=ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "worker 不能为空"),
            )
        if task_id in self._inflight:
            return DispatchOutcome(status="queued", task_id=task_id, reason="inflight")
        entry = self._entries.get(task_id)
        if entry is None:
            entry = QueueEntry(
                task_id=task_id,
                worker=task.spec.worker,
                deadline=task.spec.deadline,
                enqueued_at=utc_now_ts(),
            )
            self._entries[task_id] = entry
            self._arm_deadline(task_id, task.spec.deadline)
        now = utc_now_ts()
        if entry.next_attempt_at is not None and entry.next_attempt_at > now:
            return DispatchOutcome(status="queued", task_id=task_id, reason="backoff", retry_at=entry.next_attempt_at)
        if task.spec.deadline <= now:
            return await self._dispatch_terminal_failure(
                task,
                entry,
                _DispatchFailure(
                    reason="offline",
                    code=ErrorCode.UNAVAILABLE,
                    message="任务已超过截止时间",
                    retryable=False,
                    cause="deadline_exceeded",
                ),
                meta,
            )
        record = InflightRecord(
            task_id=task_id,
            trace_id=meta.trace_id,
            admitted_at=now,
            dispatch_tries=entry.dispatch_tries,
        )
        self._inflight[task_id] = record
        meta_hub = RequestMeta(trace_id=meta.trace_id, actor="hub")
        agent_id: str | None = None
        session_id: str | None = None
        occupied = False
        handle_obtained = False
        registered_new = False
        try:
            descriptor, profile_name, newly_created, reused = await self._admit(task, record, meta)
            agent_id = descriptor.agent_id
            session_id = descriptor.session_id
            record.agent_id = agent_id
            record.session_id = session_id
            record.newly_created = newly_created
            record.reused = reused
            if agent_id in self._reserved:
                raise _DispatchFailure(
                    reason="busy",
                    code=ErrorCode.CONFLICT,
                    message="worker 已有在飞预留",
                    retryable=True,
                )
            if newly_created:
                handle_obtained = True
                registered_new = True
            if session_id is None:
                raise _DispatchFailure(
                    reason="offline",
                    code=ErrorCode.UNAVAILABLE,
                    message="worker session 不可用",
                    retryable=True,
                    cause="dispatch_exhausted",
                )
            # 占用前再次确认任务仍可派发，避免新建 session 期间被取消。
            fresh = self._ledger.task(task_id)
            if fresh is None or fresh.state is not TaskState.QUEUED:
                if newly_created:
                    await self._safe_close(session_id, "task_terminal_before_register", meta_hub)
                self._inflight.pop(task_id, None)
                return (
                    self._terminal_outcome(fresh)
                    if fresh is not None
                    else DispatchOutcome(
                        status="rejected",
                        task_id=task_id,
                        reason="terminal",
                        error=ErrorEnvelope(ErrorCode.NOT_FOUND, "任务不存在"),
                    )
                )
            if not self._registry.occupy(agent_id, task_id, meta):
                raise _DispatchFailure(
                    reason="busy",
                    code=ErrorCode.CONFLICT,
                    message="worker session 占用失败",
                    retryable=True,
                )
            occupied = True
            self._reserved[agent_id] = task_id
            record.phase = "occupied"
            prompt_text = self._build_prompt_text(task)
            try:
                ticket = await self._acp.prompt(
                    session_id,
                    prompt_text,
                    meta_hub,
                    task_id=task_id,
                    timeout_s=self.config.round_timeout_s,
                )
            except AcpError as exc:
                retryable = exc.code in {ErrorCode.UNAVAILABLE, ErrorCode.TIMEOUT, ErrorCode.CONFLICT}
                raise _DispatchFailure(
                    reason="offline" if retryable else "terminal",
                    code=ErrorCode.UNAVAILABLE if retryable else exc.code,
                    message=exc.message,
                    retryable=retryable,
                    cause="dispatch_exhausted",
                ) from exc
            record.phase = "prompted"
            try:
                self._ledger.transition(task_id, TaskState.RUNNING, "dispatched", utc_now_ts(), meta, agent_id)
            except LedgerError as exc:
                if exc.code is ErrorCode.CONFLICT:
                    fresh = self._ledger.task(task_id)
                    if fresh is not None and fresh.state in TERMINAL_TASK_STATES:
                        await self._safe_cancel(session_id, "task_terminal", meta_hub)
                        self._safe_release(agent_id, meta)
                        self._reserved.pop(agent_id, None)
                        self._inflight.pop(task_id, None)
                        self._entries.pop(task_id, None)
                        return self._terminal_outcome(fresh)
                raise _DispatchFailure(
                    reason="offline",
                    code=ErrorCode.UNAVAILABLE,
                    message=exc.message,
                    retryable=True,
                    cause="dispatch_exhausted",
                ) from exc
            self._inflight.pop(task_id, None)
            self._entries.pop(task_id, None)
            self._reserved.pop(agent_id, None)
            self._rounds[task_id] = RoundWatch(
                task_id=task_id,
                agent_id=agent_id,
                session_id=session_id,
                round_id=ticket.round_id,
                trace_id=meta.trace_id,
                prompt_at=ticket.started_at,
                deadline_at=task.spec.deadline,
                round_deadline_at=ticket.deadline_at,
            )
            self._arm_deadline(task_id, task.spec.deadline)
            self._arm_round_timeout(task_id, ticket.deadline_at)
            self._emit(
                layer="sched",
                kind="sched.dispatch",
                actor=meta.actor,
                target=agent_id,
                task_id=task_id,
                user_task_id=task.user_task_id,
                trace_id=meta.trace_id,
                method="dispatch",
                args={
                    "task_id": task_id,
                    "agent_id": agent_id,
                    "profile": profile_name,
                    "from_state": "queued",
                    "to_state": "running",
                    "round_id": ticket.round_id,
                    "reused": reused,
                    "created_session": newly_created,
                    "dispatch_tries": entry.dispatch_tries,
                },
            )
            self._schedule_pump()
            return DispatchOutcome(status="dispatched", task_id=task_id, agent_id=agent_id)
        except _DispatchFailure as failure:
            self._inflight.pop(task_id, None)
            if occupied and agent_id is not None:
                await self._safe_cancel(session_id or "", failure.cause, meta_hub)
                self._safe_release(agent_id, meta)
                self._reserved.pop(agent_id, None)
            elif agent_id is not None:
                self._reserved.pop(agent_id, None)
            if handle_obtained and not registered_new and session_id is not None:
                await self._safe_close(session_id, failure.cause, meta_hub)
            if failure.already_terminal:
                fresh = self._ledger.task(task_id)
                if fresh is not None:
                    return self._terminal_outcome(fresh)
            return await self._compensate(task, entry, failure, meta)
        except Exception as exc:
            self._inflight.pop(task_id, None)
            if occupied and agent_id is not None:
                await self._safe_cancel(session_id or "", "internal_error", meta_hub)
                self._safe_release(agent_id, meta)
            if agent_id is not None:
                self._reserved.pop(agent_id, None)
            if handle_obtained and not registered_new and session_id is not None:
                await self._safe_close(session_id, "internal_error", meta_hub)
            failure = _DispatchFailure(
                reason="terminal",
                code=ErrorCode.INTERNAL,
                message=str(exc),
                retryable=False,
                cause="dispatch_exhausted",
            )
            _LOG.exception("dispatch 非预期异常：task=%s", task_id)
            return await self._compensate(task, entry, failure, meta)

    async def _admit(
        self, task: Task, record: InflightRecord, meta: RequestMeta
    ) -> tuple[AgentDescriptor, str, bool, bool]:
        """四项校验与 profile / 在册 session 选择。"""
        worker = task.spec.worker
        descriptor = self._registry.get(worker)
        if descriptor is not None:
            self._check_capability(task, descriptor.capabilities)
            if descriptor.state is AgentState.OFFLINE:
                raise _DispatchFailure(
                    reason="offline",
                    code=ErrorCode.UNAVAILABLE,
                    message="worker session 已离线",
                    retryable=True,
                    cause="dispatch_exhausted",
                )
            if descriptor.state is AgentState.BUSY:
                raise _DispatchFailure(
                    reason="busy",
                    code=ErrorCode.CONFLICT,
                    message="worker session 正忙",
                    retryable=True,
                    cause="dispatch_exhausted",
                )
            if descriptor.session_id is None:
                raise _DispatchFailure(
                    reason="offline",
                    code=ErrorCode.UNAVAILABLE,
                    message="worker session 没有会话号",
                    retryable=True,
                    cause="dispatch_exhausted",
                )
            return descriptor, descriptor.profile, False, True
        try:
            profiles = self._acp.worker_profiles()
        except AcpError as exc:
            raise _DispatchFailure(
                reason="offline",
                code=ErrorCode.UNAVAILABLE,
                message=exc.message,
                retryable=True,
                cause="dispatch_exhausted",
            ) from exc
        profile = next((item for item in profiles if item.name == worker), None)
        if profile is None:
            raise _DispatchFailure(
                reason="not_registered",
                code=ErrorCode.NOT_FOUND,
                message=f"worker 既不在册也不是宿主 profile：{worker}",
                retryable=False,
                cause="worker_not_registered",
            )
        self._check_capability(task, profile.capabilities)
        page: AgentPage = self._registry.page(AgentQuery(profile=worker))
        candidates = [
            item
            for item in page.agents
            if item.state is AgentState.IDLE
            and item.session_id is not None
            and set(task.spec.capabilities).issubset(set(item.capabilities))
            and item.agent_id not in self._reserved
        ]
        candidates.sort(key=lambda item: item.agent_id)
        if candidates:
            candidate = candidates[0]
            return candidate, worker, False, True
        agent_id = self._allocate_agent_id()
        try:
            handle = await self._acp.new_worker_session(agent_id, worker, meta)
        except AcpError as exc:
            raise _DispatchFailure(
                reason="offline",
                code=ErrorCode.UNAVAILABLE,
                message=exc.message,
                retryable=True,
                cause="dispatch_exhausted",
            ) from exc
        fresh = self._ledger.task(task.task_id)
        if fresh is None or fresh.state is not TaskState.QUEUED:
            await self._safe_close(handle.session_id, "task_terminal_before_register", meta)
            raise _DispatchFailure(
                reason="terminal",
                code=ErrorCode.CONFLICT,
                message="任务在创建 worker session 期间已终态",
                retryable=False,
                cause="dispatch_exhausted",
                already_terminal=True,
            )
        descriptor = AgentDescriptor(
            agent_id=agent_id,
            profile=worker,
            role="worker",
            capabilities=profile.capabilities,
            state=AgentState.IDLE,
            current_task=None,
            session_id=handle.session_id,
            updated_at=utc_now_ts(),
        )
        ack = self._registry.register(descriptor, meta)
        if not ack.ok:
            await self._safe_close(handle.session_id, "register_failed", meta)
            raise _DispatchFailure(
                reason="offline",
                code=ErrorCode.UNAVAILABLE,
                message="新 worker session 登记失败",
                retryable=True,
                cause="dispatch_exhausted",
            )
        record.newly_created = True
        return (
            AgentDescriptor(
                agent_id=agent_id,
                profile=worker,
                role="worker",
                capabilities=profile.capabilities,
                state=AgentState.IDLE,
                current_task=None,
                session_id=handle.session_id,
                updated_at=utc_now_ts(),
            ),
            worker,
            True,
            False,
        )

    @staticmethod
    def _check_capability(task: Task, available: tuple[str, ...]) -> None:
        missing = set(task.spec.capabilities) - set(available)
        if missing:
            raise _DispatchFailure(
                reason="capability",
                code=ErrorCode.INVALID_ARGUMENT,
                message=f"worker 能力不覆盖：{', '.join(sorted(missing))}",
                retryable=False,
                cause="capability_mismatch",
            )

    async def _compensate(
        self,
        task: Task,
        entry: QueueEntry,
        failure: _DispatchFailure,
        meta: RequestMeta,
    ) -> DispatchOutcome:
        if not failure.retryable:
            return await self._dispatch_terminal_failure(task, entry, failure, meta)
        if entry.next_attempt_at is not None and entry.next_attempt_at > utc_now_ts():
            return DispatchOutcome(
                status="queued", task_id=task.task_id, reason="backoff", retry_at=entry.next_attempt_at
            )
        entry.dispatch_tries += 1
        if entry.dispatch_tries >= self.config.max_dispatch_tries:
            exhausted = _DispatchFailure(
                reason="terminal",
                code=ErrorCode.UNAVAILABLE,
                message="派发重试耗尽",
                retryable=False,
                cause="dispatch_exhausted",
            )
            return await self._dispatch_terminal_failure(task, entry, exhausted, meta)
        retry_at = self._retry_at(entry.dispatch_tries)
        entry.next_attempt_at = retry_at
        entry.last_error = failure.envelope
        self._arm_dispatch_retry(task.task_id, retry_at)
        self._emit(
            layer="sched",
            kind="sched.requeue",
            actor="scheduler",
            target=task.spec.worker,
            task_id=task.task_id,
            user_task_id=task.user_task_id,
            trace_id=meta.trace_id,
            method="compensate_dispatch",
            args={
                "task_id": task.task_id,
                "reason": failure.reason,
                "cause": failure.cause,
                "dispatch_tries": entry.dispatch_tries,
                "retry_at": retry_at,
            },
        )
        self._schedule_pump()
        return DispatchOutcome(
            status="queued",
            task_id=task.task_id,
            reason=failure.reason if failure.reason in {"busy", "offline"} else "backoff",
            error=failure.envelope,
            retry_at=retry_at,
        )

    async def _dispatch_terminal_failure(
        self,
        task: Task,
        entry: QueueEntry,
        failure: _DispatchFailure,
        meta: RequestMeta,
    ) -> DispatchOutcome:
        self._entries.pop(task.task_id, None)
        fresh = self._ledger.task(task.task_id)
        if fresh is not None and fresh.state is TaskState.QUEUED:
            try:
                self._ledger.transition(
                    task.task_id,
                    TaskState.FAILED,
                    failure.cause[:512],
                    utc_now_ts(),
                    meta,
                )
            except LedgerError as exc:
                _LOG.info("任务置 failed 失败：task=%s 错误=%s", task.task_id, exc.code.value)
        self._finalize_terminal(
            task.task_id,
            LeadTriggerKind.TASK_FAILED,
            failure.cause,
            meta,
            audit_kind="sched.fail",
        )
        return DispatchOutcome(
            status="rejected",
            task_id=task.task_id,
            reason=failure.reason if failure.reason in {"capability", "not_registered"} else "terminal",
            error=failure.envelope,
        )

    def _terminal_outcome(self, task: Task) -> DispatchOutcome:
        return DispatchOutcome(
            status="rejected",
            task_id=task.task_id,
            reason="terminal",
            error=ErrorEnvelope(ErrorCode.CONFLICT, f"任务已处于 {task.state.value}"),
        )

    @staticmethod
    def _build_prompt_text(task: Task) -> str:
        return (
            "hub 任务派发\n"
            f"task_id: {task.task_id}\n"
            f"user_task_id: {task.user_task_id}\n"
            f"deadline: {task.spec.deadline}\n"
            "--- goal ---\n"
            f"{task.spec.goal}\n"
            "--- acceptance ---\n"
            f"{task.spec.acceptance}\n"
            "请通过 MCP 工具 task.complete 交付结果；轮次结束不等于任务完成。"
        )

    # ------------------------------------------------------------------
    # 回调
    # ------------------------------------------------------------------
    def on_round_finished(self, task_id: int, outcome: RoundOutcome) -> None:
        """ACP 轮次结束回调；轮次结束不改变任务完成状态。"""
        if not self._started or self._closing:
            return
        watch = self._rounds.get(task_id)
        if watch is None:
            return
        if outcome.round_id is not None and outcome.round_id != watch.round_id:
            return
        if outcome.round_id is not None and outcome.round_id in self._processed_round_ids:
            return
        if outcome.round_id is None:
            key = (
                task_id,
                outcome.session_id,
                outcome.stop_reason.value,
                outcome.finished_at,
            )
            if key in self._processed_round_keys:
                return
            self._processed_round_keys.add(key)
        task = self._ledger.task(task_id)
        if task is None:
            self._cleanup_task(task_id)
            return
        if outcome.round_id is not None:
            self._processed_round_ids.add(outcome.round_id)
        if task.state is not TaskState.RUNNING:
            if task.state in TERMINAL_TASK_STATES:
                self._cleanup_task(task_id)
            return
        trace = outcome.trace_id or f"round-{task_id}-{utc_now_ts()}"
        meta = RequestMeta(trace_id=trace, actor="acp")
        watch.last_stop_reason = outcome.stop_reason
        if outcome.stop_reason is StopReason.END_TURN:
            self._emit(
                layer="sched",
                kind="sched.round",
                actor="acp",
                target=watch.agent_id,
                task_id=task_id,
                user_task_id=task.user_task_id,
                trace_id=trace,
                method="on_round_finished",
                args={
                    "task_id": task_id,
                    "agent_id": watch.agent_id,
                    "round_id": watch.round_id,
                    "stop_reason": outcome.stop_reason.value,
                },
            )
            return
        if outcome.stop_reason is StopReason.CANCELLED and watch.cancel_requested:
            return
        if outcome.stop_reason is StopReason.MAX_TOKENS or outcome.stop_reason is StopReason.MAX_TURNS:
            cause = "round_limit"
        elif outcome.stop_reason is StopReason.CANCELLED:
            cause = "round_cancelled"
        else:
            cause = "round_error"
        try:
            self._ledger.transition(task_id, TaskState.FAILED, cause, utc_now_ts(), meta)
        except LedgerError as exc:
            _LOG.info("轮次失败迁移冲突：task=%s 错误=%s", task_id, exc.code.value)
            self._cleanup_task(task_id)
            return
        self._finalize_terminal(task_id, LeadTriggerKind.TASK_FAILED, cause, meta, audit_kind="sched.fail")

    def on_session_closed(self, agent_id: str, session_id: str, reason: str) -> None:
        """worker session 关闭或丢失：置离线，活动任务置 failed。"""
        if not self._started or self._closing:
            return
        descriptor = self._registry.get(agent_id)
        if descriptor is None or descriptor.state is AgentState.OFFLINE:
            return
        if descriptor.session_id != session_id:
            return
        current_task = descriptor.current_task
        task = self._ledger.task(current_task) if current_task is not None else None
        trace = f"close-{agent_id}-{utc_now_ts()}"
        meta = RequestMeta(trace_id=trace, actor="acp")
        ack = self._registry.mark_offline(agent_id, reason, meta)
        if not ack.ok:
            return
        self._reserved.pop(agent_id, None)
        if task is None:
            self._emit(
                layer="sched",
                kind="sched.offline",
                actor="acp",
                target=agent_id,
                trace_id=trace,
                method="on_session_closed",
                args={"agent_id": agent_id, "reason": reason},
            )
            return
        if task.state in {TaskState.RUNNING, TaskState.BLOCKED}:
            try:
                self._ledger.transition(task.task_id, TaskState.FAILED, "session_closed", utc_now_ts(), meta)
            except LedgerError as exc:
                _LOG.info("会话关闭任务迁移冲突：task=%s 错误=%s", task.task_id, exc.code.value)
            self._finalize_terminal(
                task.task_id,
                LeadTriggerKind.TASK_FAILED,
                "session_closed",
                meta,
                audit_kind="sched.fail",
            )
        elif task.state is TaskState.DONE:
            self._finalize_terminal(
                task.task_id,
                LeadTriggerKind.TASK_DONE,
                "task_complete",
                meta,
                audit_kind="sched.fail",
            )
        else:
            self._cleanup_task(task.task_id)

    def track_question(
        self,
        ask: PermissionAsk | ElicitationAsk,
        task_id: int,
        agent_id: str,
        session_id: str,
        trace_id: str,
    ) -> None:
        """登记待决策镜像并写一条 awaiting_decision 触发。"""
        if not self._started or self._closing:
            return
        question_id = getattr(ask, "question_id", None)
        if not isinstance(question_id, str) or not question_id:
            return
        if question_id in self._questions or question_id in self._question_triggered:
            return
        task = self._ledger.task(task_id)
        if task is None or task.state is not TaskState.RUNNING:
            return
        if len(self._questions) >= self.config.max_question_watches:
            _LOG.warning("问题镜像数量超过阈值：%d", len(self._questions))
        watch = QuestionWatch(
            question_id=question_id,
            task_id=task_id,
            agent_id=agent_id,
            session_id=session_id,
            ask=ask,
            expires_at=ask.expires_at,
            trace_id=trace_id,
        )
        self._questions[question_id] = watch
        meta = RequestMeta(trace_id=trace_id, actor="acp")
        if task.user_task_id is not None:
            user_task = self._ledger.user_task(task.user_task_id)
            if user_task is not None and user_task.state is UserTaskState.OPEN:
                try:
                    trigger = self._ledger.append_lead_trigger(
                        task.user_task_id,
                        task_id,
                        LeadTriggerKind.AWAITING_DECISION,
                        utc_now_ts(),
                        meta,
                    )
                except LedgerError:
                    trigger = None
                if trigger is not None:
                    watch.trigger_seq = trigger.seq
                    self._question_triggered.add(question_id)
                    self._emit(
                        layer="lead",
                        kind="lead.trigger.write",
                        actor="acp",
                        target="lead",
                        task_id=task_id,
                        user_task_id=task.user_task_id,
                        trace_id=trace_id,
                        method="track_question",
                        args={
                            "task_id": task_id,
                            "user_task_id": task.user_task_id,
                            "kind": LeadTriggerKind.AWAITING_DECISION.value,
                            "trigger_seq": trigger.seq,
                            "question_id": question_id,
                        },
                    )
                    self._schedule_lead_pump()
        self._emit(
            layer="sched",
            kind="sched.question",
            actor="acp",
            target=agent_id,
            task_id=task_id,
            user_task_id=task.user_task_id,
            trace_id=trace_id,
            method="track_question",
            args={
                "task_id": task_id,
                "agent_id": agent_id,
                "question_id": question_id,
                "trigger_seq": watch.trigger_seq,
            },
        )

    def on_permission_timeout(self, question_id: str) -> None:
        """权限或 elicitation 超时：任务置 blocked，保留占用与 deadline。"""
        if not self._started or self._closing:
            return
        watch = self._questions.get(question_id)
        if watch is None or watch.closed_at is not None:
            return
        task = self._ledger.task(watch.task_id)
        meta = RequestMeta(trace_id=watch.trace_id, actor="acp")
        if task is None or task.state is not TaskState.RUNNING:
            watch.closed_at = utc_now_ts()
            watch.outcome = "terminal"
            return
        try:
            self._ledger.transition(
                watch.task_id,
                TaskState.BLOCKED,
                "permission_timeout",
                utc_now_ts(),
                meta,
            )
        except LedgerError as exc:
            _LOG.info("权限超时置 blocked 失败：task=%s 错误=%s", watch.task_id, exc.code.value)
            watch.closed_at = utc_now_ts()
            watch.outcome = "cancelled"
            return
        self._rounds.pop(watch.task_id, None)
        self._disarm_timer("round_timeout", watch.task_id)
        watch.closed_at = utc_now_ts()
        watch.outcome = "timeout"
        self._emit(
            layer="sched",
            kind="sched.block",
            actor="acp",
            target=watch.agent_id,
            task_id=watch.task_id,
            user_task_id=task.user_task_id,
            trace_id=watch.trace_id,
            method="on_permission_timeout",
            args={
                "task_id": watch.task_id,
                "agent_id": watch.agent_id,
                "question_id": question_id,
                "cause": "permission_timeout",
            },
        )

    async def cancel(self, task_id: int, reason: str, meta: RequestMeta) -> Ack:
        """lead 撤回任务：取消轮次、置 cancelled、释放占用。"""
        if not self._started or self._closing:
            return Ack(ok=False, error=ErrorEnvelope(ErrorCode.UNAVAILABLE, "调度核心不可用"))
        try:
            self._validate_meta(meta)
            if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
                raise _invalid("task_id 必须是正整数")
            if not isinstance(reason, str) or not reason or utf8_size(reason) > 512:
                raise _invalid("reason 必须是 1..512 字节")
        except HubError as exc:
            return Ack(ok=False, error=exc.envelope)
        task = self._ledger.task(task_id)
        if task is None:
            return Ack(ok=False, error=ErrorEnvelope(ErrorCode.NOT_FOUND, "任务不存在"))
        if task.state in TERMINAL_TASK_STATES:
            return Ack(ok=False, error=ErrorEnvelope(ErrorCode.CONFLICT, "任务已终态"))
        self._entries.pop(task_id, None)
        self._disarm_timer("dispatch_retry", task_id)
        if task.state is TaskState.RUNNING:
            session_id = None
            watch = self._rounds.get(task_id)
            if watch is not None:
                watch.cancel_requested = True
                session_id = watch.session_id
            if session_id is None and task.assignee is not None:
                descriptor = self._registry.get(task.assignee)
                if descriptor is not None:
                    session_id = descriptor.session_id
            if session_id is not None:
                try:
                    await self._acp.cancel(session_id, reason, RequestMeta(trace_id=meta.trace_id, actor="hub"))
                except AcpError:
                    _LOG.info("取消 worker 轮次失败：task=%s", task_id)
        try:
            self._ledger.transition(task_id, TaskState.CANCELLED, reason[:512], utc_now_ts(), meta)
        except LedgerError as exc:
            return Ack(ok=False, error=exc.envelope)
        if task.assignee is not None:
            self._safe_release(task.assignee, meta)
            self._reserved.pop(task.assignee, None)
        self._cleanup_task(task_id, keep_deadline=False)
        self._finalize_terminal(
            task_id,
            LeadTriggerKind.TASK_CANCELLED,
            reason,
            meta,
            audit_kind="sched.cancel",
        )
        self._schedule_pump()
        return Ack(ok=True)

    def release_agent(self, agent_id: str, meta: RequestMeta | None = None) -> None:
        """task.complete 之后读取结果、写触发、唤醒并释放占用。"""
        if not self._started or self._closing:
            return
        if meta is None:
            meta = RequestMeta(trace_id=f"release-{agent_id}-{utc_now_ts()}", actor="hub")
        descriptor = self._registry.get(agent_id)
        if descriptor is None or descriptor.current_task is None:
            return
        task_id = descriptor.current_task
        task = self._ledger.task(task_id)
        if task is None:
            self._safe_release(agent_id, meta)
            return
        if task.state is TaskState.DONE:
            self._finalize_terminal(
                task_id,
                LeadTriggerKind.TASK_DONE,
                "task_complete",
                meta,
                audit_kind="sched.release",
            )
        elif task.state in {TaskState.FAILED, TaskState.CANCELLED}:
            self._safe_release(agent_id, meta)
            self._cleanup_task(task_id)
        else:
            self._safe_release(agent_id, meta)
            _LOG.info("release_agent 遇到非终态任务：task=%s state=%s", task_id, task.state.value)

    # ------------------------------------------------------------------
    # 队列与定时器
    # ------------------------------------------------------------------
    def _schedule_pump(self) -> None:
        if not self._started or self._closing or self._loop is None:
            return
        if self._pump_task is not None and not self._pump_task.done():
            self._pump_again = True
            return
        self._pump_task = self._loop.create_task(self._queue_pump())

    async def _queue_pump(self) -> None:
        self._pump_again = False
        try:
            while self._started and not self._closing:
                entries = sorted(self._entries.values(), key=lambda item: (item.deadline, item.task_id))
                scheduled = False
                now = utc_now_ts()
                for entry in entries:
                    if len(self._inflight) >= self.config.max_inflight_dispatch:
                        break
                    task_id = entry.task_id
                    if task_id in self._inflight or task_id in self._dispatching or task_id in self._rounds:
                        continue
                    if entry.next_attempt_at is not None and entry.next_attempt_at > now:
                        continue
                    task = self._ledger.task(task_id)
                    if task is None or task.state is not TaskState.QUEUED:
                        self._entries.pop(task_id, None)
                        continue
                    self._dispatching.add(task_id)
                    meta = RequestMeta(trace_id=f"pump-{task_id}-{int(time.time() * 1000)}", actor="scheduler")
                    task_obj = self._loop.create_task(self._dispatch_from_pump(task_id, meta))
                    self._dispatch_tasks.add(task_obj)
                    task_obj.add_done_callback(lambda fut, tid=task_id: self._dispatch_done(tid, fut))
                    scheduled = True
                if not scheduled or not self._pump_again:
                    break
        finally:
            self._pump_task = None
            if self._pump_again and not self._closing:
                self._pump_again = False
                self._schedule_pump()

    async def _dispatch_from_pump(self, task_id: int, meta: RequestMeta) -> None:
        try:
            await self.dispatch(task_id, meta)
        except Exception:
            _LOG.exception("队列推进调用 dispatch 异常：task=%s", task_id)

    def _dispatch_done(self, task_id: int, _future: asyncio.Task[Any]) -> None:
        self._dispatching.discard(task_id)
        self._dispatch_tasks.discard(_future)  # type: ignore[arg-type]
        self._schedule_pump()

    def _arm_deadline(self, task_id: int, deadline: str) -> None:
        self._arm_timer("deadline", task_id, deadline, "deadline_exceeded")

    def _arm_round_timeout(self, task_id: int, deadline: str) -> None:
        self._arm_timer("round_timeout", task_id, deadline, "round_timeout")

    def _arm_dispatch_retry(self, task_id: int, retry_at: str) -> None:
        self._arm_timer("dispatch_retry", task_id, retry_at, None)

    def _arm_timer(self, kind: str, task_id: int, when: str, cause: str | None) -> None:
        if self._loop is None or self._closing:
            return
        self._disarm_timer(kind, task_id)
        try:
            delay = max(0.0, seconds_between(utc_now_ts(), when))
        except ValueError:
            delay = 0.0
        key = (kind, task_id)
        handle = self._loop.call_later(delay, self._on_timer, kind, task_id, cause)
        self._timers[key] = handle

    def _disarm_timer(self, kind: str, task_id: int) -> None:
        handle = self._timers.pop((kind, task_id), None)
        if handle is not None:
            handle.cancel()

    def _on_timer(self, kind: str, task_id: int, cause: str | None) -> None:
        self._timers.pop((kind, task_id), None)
        if not self._started or self._closing:
            return
        if kind == "dispatch_retry":
            self._schedule_pump()
            return
        if kind == "lead_retry":
            self._schedule_lead_pump()
            return
        if cause is not None:
            self._run_soon(self._expire_task(task_id, cause))

    async def _expire_task(self, task_id: int, cause: str) -> None:
        task = self._ledger.task(task_id)
        if task is None or task.state in TERMINAL_TASK_STATES:
            return
        trace = f"timer-{task_id}-{utc_now_ts()}"
        meta = RequestMeta(trace_id=trace, actor="scheduler")
        if task.state is TaskState.QUEUED:
            self._entries.pop(task_id, None)
        if task.state is TaskState.RUNNING:
            watch = self._rounds.get(task_id)
            if watch is not None:
                watch.cancel_requested = True
                session_id = watch.session_id
            else:
                descriptor = self._registry.get(task.assignee) if task.assignee else None
                session_id = descriptor.session_id if descriptor is not None else None
            if session_id is not None:
                with contextlib.suppress(AcpError):
                    await self._acp.cancel(session_id, cause, RequestMeta(trace_id=trace, actor="hub"))
        try:
            self._ledger.transition(task_id, TaskState.FAILED, cause, utc_now_ts(), meta)
        except LedgerError as exc:
            _LOG.info("超时置 failed 失败：task=%s 错误=%s", task_id, exc.code.value)
            return
        self._emit(
            layer="sched",
            kind="sched.timeout",
            actor="scheduler",
            target=task.assignee or "ledger",
            task_id=task_id,
            user_task_id=task.user_task_id,
            trace_id=trace,
            method="expire_task",
            args={"task_id": task_id, "cause": cause},
        )
        self._finalize_terminal(task_id, LeadTriggerKind.TASK_FAILED, cause, meta, audit_kind=None)

    # ------------------------------------------------------------------
    # 终态收尾与 lead 投递
    # ------------------------------------------------------------------
    def _finalize_terminal(
        self,
        task_id: int,
        trigger_kind: LeadTriggerKind,
        cause: str,
        meta: RequestMeta,
        *,
        audit_kind: str | None = None,
    ) -> None:
        task = self._ledger.task(task_id)
        if task is None:
            self._cleanup_task(task_id)
            return
        if task.assignee is not None:
            descriptor = self._registry.get(task.assignee)
            if descriptor is not None and descriptor.current_task == task_id:
                self._safe_release(task.assignee, meta)
            self._reserved.pop(task.assignee, None)
        if task_id not in self._terminal_triggered:
            user_task = self._ledger.user_task(task.user_task_id)
            if user_task is not None and user_task.state is UserTaskState.OPEN:
                try:
                    trigger = self._ledger.append_lead_trigger(
                        task.user_task_id, task_id, trigger_kind, utc_now_ts(), meta
                    )
                except LedgerError:
                    trigger = None
                if trigger is not None:
                    self._terminal_triggered.add(task_id)
                    self._emit(
                        layer="lead",
                        kind="lead.trigger.write",
                        actor=meta.actor,
                        target="lead",
                        task_id=task_id,
                        user_task_id=task.user_task_id,
                        trace_id=meta.trace_id,
                        method="finalize_terminal",
                        args={
                            "task_id": task_id,
                            "user_task_id": task.user_task_id,
                            "kind": trigger_kind.value,
                            "trigger_seq": trigger.seq,
                        },
                    )
                    self._schedule_lead_pump()
        self._cleanup_task(task_id, keep_deadline=False)
        if audit_kind is not None:
            self._emit(
                layer="sched",
                kind=audit_kind,
                actor=meta.actor,
                target=task.assignee or "ledger",
                task_id=task_id,
                user_task_id=task.user_task_id,
                trace_id=meta.trace_id,
                method="finalize_terminal",
                args={
                    "task_id": task_id,
                    "agent_id": task.assignee,
                    "cause": cause,
                    "trigger_kind": trigger_kind.value,
                },
            )
        self._wake_task_view(task_id)

    def _schedule_lead_pump(self) -> None:
        if not self._started or self._closing or self._loop is None:
            return
        if self._lead_task is not None and not self._lead_task.done():
            self._lead_need_again = True
            return
        self._lead_task = self._loop.create_task(self._lead_delivery_pump())

    async def _lead_delivery_pump(self) -> None:
        self._lead_need_again = False
        try:
            while self._started and not self._closing:
                triggers = self._ledger.pending_lead_triggers(50)
                if not triggers:
                    break
                progressed = False
                for trigger in triggers:
                    if trigger.at < self._run_started_at:
                        continue
                    task = self._ledger.task(trigger.task_id)
                    user_task = self._ledger.user_task(trigger.user_task_id)
                    if task is None or user_task is None:
                        continue
                    if user_task.state is not UserTaskState.OPEN:
                        continue
                    result = self._ledger.result(trigger.task_id) if task.state is TaskState.DONE else None
                    reason = None
                    if trigger.kind in {LeadTriggerKind.TASK_FAILED, LeadTriggerKind.TASK_CANCELLED}:
                        events = self._ledger.events(trigger.task_id)
                        reason = events[-1].cause if events else None
                    notice = LeadNotice(
                        user_task_id=trigger.user_task_id,
                        task_id=trigger.task_id,
                        kind=trigger.kind,
                        task_state=task.state,
                        request=user_task.request,
                        result=result,
                        reason=reason,
                        at=trigger.at,
                    )
                    meta = RequestMeta(
                        trace_id=f"lead-{trigger.seq}-{int(time.time() * 1000)}",
                        actor="scheduler",
                    )
                    try:
                        delivery = await self._acp.notify_lead(notice, meta)
                    except AcpError:
                        delivery = None
                    if delivery is not None and delivery.status == "delivered":
                        self._ledger.mark_lead_trigger_delivered(trigger.seq, delivery.at, meta)
                        self._lead_failures = 0
                        progressed = True
                        continue
                    self._lead_failures += 1
                    delay = min(
                        self.config.lead_retry_base_s * (2 ** (self._lead_failures - 1)),
                        self.config.lead_retry_max_s,
                    )
                    self._arm_timer("lead_retry", 0, add_seconds_ts(utc_now_ts(), delay), None)
                    break
                if not progressed:
                    break
                if not self._lead_need_again:
                    # 继续循环读取下一批未投递触发
                    continue
        finally:
            self._lead_task = None
            if self._lead_need_again and not self._closing:
                self._lead_need_again = False
                self._schedule_lead_pump()

    # ------------------------------------------------------------------
    # 辅助
    # ------------------------------------------------------------------
    def _cleanup_task(self, task_id: int, *, keep_deadline: bool = False) -> None:
        self._entries.pop(task_id, None)
        self._inflight.pop(task_id, None)
        watch = self._rounds.pop(task_id, None)
        if watch is not None:
            self._reserved.pop(watch.agent_id, None)
        self._disarm_timer("round_timeout", task_id)
        self._disarm_timer("dispatch_retry", task_id)
        if not keep_deadline:
            self._disarm_timer("deadline", task_id)
        for question_id, question in list(self._questions.items()):
            if question.task_id == task_id and question.closed_at is None:
                question.closed_at = utc_now_ts()
                question.outcome = "terminal"
                if question_id not in self._question_triggered:
                    self._question_triggered.add(question_id)

    def _wake_task_view(self, task_id: int) -> None:
        if self._wake_task is None:
            return
        task = self._ledger.task(task_id)
        if task is None:
            return
        events = self._ledger.events(task_id)
        view = TaskView(task=task, last_events=events[-20:])
        try:
            self._wake_task(task_id, view)
        except Exception:
            _LOG.exception("wake_task 回调异常：task=%s", task_id)

    def _safe_release(self, agent_id: str, meta: RequestMeta) -> None:
        try:
            self._registry.release(agent_id, meta)
        except HubError:
            _LOG.info("释放 worker 失败：agent=%s", agent_id)

    async def _safe_cancel(self, session_id: str, reason: str, meta: RequestMeta) -> None:
        if not session_id:
            return
        with contextlib.suppress(AcpError):
            await self._acp.cancel(session_id, reason, meta)

    async def _safe_close(self, session_id: str, reason: str, meta: RequestMeta) -> None:
        if not session_id:
            return
        with contextlib.suppress(AcpError):
            await self._acp.close(session_id, reason, meta)

    def _retry_at(self, tries: int) -> str:
        delay = min(self.config.backoff_base_s * (2 ** max(0, tries - 1)), self.config.backoff_max_s)
        return add_seconds_ts(utc_now_ts(), delay)

    def _allocate_agent_id(self) -> str:
        while True:
            self._agent_seq += 1
            candidate = f"w-{self._agent_seq}"
            if candidate not in self._reserved and self._registry.get(candidate) is None:
                return candidate

    def _run_soon(self, coro: Any) -> None:
        if self._loop is None:
            return
        task = self._loop.create_task(coro)
        self._expire_tasks.add(task)
        task.add_done_callback(self._expire_tasks.discard)

    def _emit(
        self,
        *,
        layer: str,
        kind: str,
        actor: str,
        target: str,
        direction: str = "internal",
        result: str = "ok",
        task_id: int | None = None,
        user_task_id: int | None = None,
        trace_id: str | None = None,
        method: str | None = None,
        args: dict[str, object] | None = None,
    ) -> None:
        record = AuditRecord(
            ts=utc_now_ts(),
            layer=layer,
            kind=kind,
            actor=actor,
            target=target,
            direction=direction,
            result=result,
            task_id=task_id,
            user_task_id=user_task_id,
            trace_id=trace_id,
            method=method,
            args=args,
        )
        try:
            self._audit.emit(record)
        except AuditError as exc:
            _LOG.warning("调度审计投递失败：kind=%s 错误=%s", kind, exc.code.value)

    @staticmethod
    def _validate_meta(meta: RequestMeta) -> None:
        if not isinstance(meta, RequestMeta) or not meta.trace_id or not meta.actor:
            raise _invalid("meta 非法")


def _invalid(message: str) -> HubError:
    return HubError(message, code=ErrorCode.INVALID_ARGUMENT)


__all__ = ["Scheduler", "SchedulerConfig"]

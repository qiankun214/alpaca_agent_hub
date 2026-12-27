"""调度核心：任务队列、worker session 生命周期、休眠回收、待决策镜像与 lead 投递。"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from dataclasses import dataclass
from typing import Any

from agent_hub.audit import AuditLog
from agent_hub.domain import (
    TERMINAL_TASK_STATES,
    Ack,
    AgentDescriptor,
    AgentQuery,
    AgentState,
    AuditRecord,
    DispatchOutcome,
    ErrorCode,
    ErrorEnvelope,
    LeadNotice,
    LeadTriggerKind,
    PermissionAsk,
    QuestionAsk,
    RequestMeta,
    RoundOutcome,
    SessionHandle,
    StopReason,
    Task,
    TaskFilter,
    TaskReceipt,
    TaskState,
    TaskView,
    UserTaskState,
    WorkerProfile,
    add_seconds_ts,
    seconds_between,
    utc_now_ts,
)
from agent_hub.errors import AuditError, HubError, LedgerError
from agent_hub.hub.ledger import TaskLedger
from agent_hub.hub.registry import Registry
from agent_hub.observability import get_logger
from agent_hub.serde import utf8_size

_LOG = get_logger("scheduler")


@dataclass(frozen=True, slots=True)
class SchedulerConfig:
    """调度核心只读配置，字段与默认值对应设计文档 4.1。"""

    queue_capacity: int = 1024
    max_dispatch_tries: int = 5
    backoff_base_s: int = 1
    backoff_max_s: int = 30
    prompt_submit_timeout_s: int = 10
    stop_timeout_s: int = 5
    turn_timeout_s: int = 1800
    max_inflight_dispatch: int = 64
    max_question_watches: int = 256
    lead_retry_base_s: int = 1
    lead_retry_max_s: int = 30
    shutdown_drain_s: int = 5


@dataclass(frozen=True, slots=True)
class StartupReport:
    """启动恢复的本地计数；不落库、不对外暴露。"""

    running_failed: int = 0
    blocked_failed: int = 0
    queued_left: int = 0
    pending_triggers: int = 0


@dataclass(slots=True)
class QueueEntry:
    task_id: int
    worker: str
    workspace: str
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
    target_kind: str = "worker"
    phase: str = "admitted"
    agent_id: str | None = None
    session_id: str | None = None
    profile_name: str | None = None
    newly_created: bool = False
    newly_registered: bool = False
    resumed: bool = False
    dispatch_tries: int = 0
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
    ask: PermissionAsk | QuestionAsk
    expires_at: str
    trace_id: str
    trigger_seq: int | None = None
    closed_at: str | None = None
    outcome: str | None = None


@dataclass(slots=True)
class WorkerRuntimeState:
    agent_id: str
    handle: SessionHandle | None = None
    idle_at: str | None = None
    stop_attempts: int = 0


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
    """调度核心组件。

    只依赖注入的任务账本、注册表、worker 适配器、lead 注入适配器与审计日志；
    不 import ``agent_hub.runtime``、``agent_hub.lead`` 或 ``agent_hub.mcp_server``。
    """

    def __init__(
        self,
        ledger: TaskLedger,
        registry: Registry,
        worker_adapter: Any,
        lead_injector: Any,
        audit: AuditLog,
        config: SchedulerConfig | None = None,
        wake_task: Any = None,
        profiles: tuple[WorkerProfile, ...] = (),
        allowed_workspace_roots: tuple[str, ...] = (),
    ) -> None:
        self._ledger = ledger
        self._registry = registry
        self._worker_adapter = worker_adapter
        self._lead_injector = lead_injector
        self._audit = audit
        self.config = config or SchedulerConfig()
        self._wake_task = wake_task
        self._profiles = tuple(profiles)
        self._allowed_roots = tuple(allowed_workspace_roots)
        self._entries: dict[int, QueueEntry] = {}
        self._inflight: dict[int, InflightRecord] = {}
        self._dispatching: set[int] = set()
        self._agent_reserve: dict[str, int | str] = {}
        self._rounds: dict[int, RoundWatch] = {}
        self._questions: dict[str, QuestionWatch] = {}
        self._runtime: dict[str, WorkerRuntimeState] = {}
        self._terminal_triggered: set[int] = set()
        self._question_triggered: set[str] = set()
        self._processed_round_ids: set[str] = set()
        self._processed_round_keys: set[tuple[object, ...]] = set()
        self._woken: set[int] = set()
        self._timers: dict[tuple[str, object], asyncio.TimerHandle] = {}
        self._pump_task: asyncio.Task[None] | None = None
        self._pump_again = False
        self._lead_task: asyncio.Task[None] | None = None
        self._lead_need_again = False
        self._lead_pump_requested = False
        self._lead_failures = 0
        self._dispatch_tasks: set[asyncio.Task[Any]] = set()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._agent_seq = 0
        self._started = False
        self._closing = False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """启动调度核心；不恢复旧队列、不自动派发。"""
        if self._started:
            return
        self._loop = asyncio.get_running_loop()
        self._started = True
        self._closing = False
        # 启动后按 seq 继续投递未投递的 lead 触发（包括上次运行遗留的）。
        self._schedule_lead_pump()

    async def stop(self) -> None:
        """停止定时器与后台任务；不主动改写账本里的 running / blocked。"""
        self._closing = True
        for handle in list(self._timers.values()):
            handle.cancel()
        self._timers.clear()
        drain_tasks = [task for task in list(self._dispatch_tasks) if not task.done()]
        if drain_tasks:
            _done, pending = await asyncio.wait(drain_tasks, timeout=self.config.shutdown_drain_s)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        pending_tasks: list[asyncio.Task[Any]] = []
        for task in [self._pump_task, self._lead_task]:
            if task is not None and not task.done():
                task.cancel()
                pending_tasks.append(task)
        background = [task for task in list(self._bg_tasks) if not task.done()]
        for task in background:
            task.cancel()
        if background:
            await asyncio.gather(*background, return_exceptions=True)
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        self._pump_task = None
        self._lead_task = None
        self._dispatch_tasks.clear()
        self._bg_tasks.clear()
        self._dispatching.clear()
        self._entries.clear()
        self._inflight.clear()
        self._agent_reserve.clear()
        self._rounds.clear()
        self._questions.clear()
        self._runtime.clear()
        self._lead_pump_requested = False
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
                task_id=getattr(task, "task_id", 0),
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
            if not self._workspace_valid(task.spec.workspace):
                raise _invalid("workspace 必须是位于允许根目录内的绝对路径")
        except HubError as exc:
            return TaskReceipt(
                task_id=getattr(task, "task_id", 0),
                state=TaskState.QUEUED,
                accepted=False,
                error=exc.envelope,
            )
        existing = self._entries.get(task.task_id)
        if existing is not None:
            same = (
                existing.worker == task.spec.worker
                and existing.deadline == task.spec.deadline
                and existing.workspace == task.spec.workspace
            )
            if not same:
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
            workspace=task.spec.workspace,
            deadline=task.spec.deadline,
            enqueued_at=now,
        )
        self._arm_timer_at("deadline", task.task_id, task.spec.deadline)
        self._emit(
            layer="sched",
            kind="sched.submit",
            actor=meta.actor,
            target=task.spec.worker,
            task_id=task.task_id,
            user_task_id=task.user_task_id,
            trace_id=meta.trace_id,
            method="submit",
            args={
                "task_id": task.task_id,
                "worker": task.spec.worker,
                "workspace": task.spec.workspace,
                "deadline": task.spec.deadline,
            },
        )
        self._schedule_pump()
        return TaskReceipt(task_id=task.task_id, state=TaskState.QUEUED, accepted=True)

    async def dispatch(self, task_id: int, meta: RequestMeta) -> DispatchOutcome:
        """尝试把队列里的任务派给匹配的 worker session。"""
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
        try:
            task = self._ledger.task(task_id)
        except HubError:
            return DispatchOutcome(
                status="queued",
                task_id=task_id,
                reason="offline",
                error=ErrorEnvelope(ErrorCode.UNAVAILABLE, "任务账本不可用"),
            )
        if task is None:
            return DispatchOutcome(
                status="rejected",
                task_id=task_id,
                reason="terminal",
                error=ErrorEnvelope(ErrorCode.NOT_FOUND, "任务不存在"),
            )
        if task.state in TERMINAL_TASK_STATES:
            return self._terminal_outcome(task)
        if task.state in {TaskState.RUNNING, TaskState.BLOCKED}:
            return DispatchOutcome(
                status="rejected",
                task_id=task_id,
                reason="inflight",
                error=ErrorEnvelope(ErrorCode.CONFLICT, f"任务已处于 {task.state.value}"),
            )
        if task.state is not TaskState.QUEUED:
            return self._terminal_outcome(task)
        if not task.spec.worker:
            return DispatchOutcome(
                status="rejected",
                task_id=task_id,
                reason="not_registered",
                error=ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "worker 不能为空"),
            )
        if task_id in self._inflight:
            return DispatchOutcome(status="queued", task_id=task_id, reason="inflight")
        try:
            entry = self._entries.get(task_id)
            if entry is None:
                entry = QueueEntry(
                    task_id=task_id,
                    worker=task.spec.worker,
                    workspace=task.spec.workspace,
                    deadline=task.spec.deadline,
                    enqueued_at=utc_now_ts(),
                )
                self._entries[task_id] = entry
                self._arm_timer_at("deadline", task_id, task.spec.deadline)
            now = utc_now_ts()
            if entry.next_attempt_at is not None and entry.next_attempt_at > now:
                return DispatchOutcome(
                    status="queued",
                    task_id=task_id,
                    reason="backoff",
                    retry_at=entry.next_attempt_at,
                )
            if task.spec.deadline <= now:
                return self._dispatch_terminal_failure(
                    task,
                    entry,
                    _DispatchFailure(
                        reason="terminal",
                        code=ErrorCode.UNAVAILABLE,
                        message="任务已超过截止时间",
                        retryable=False,
                        cause="deadline_exceeded",
                    ),
                    meta,
                )
            if not self._workspace_ready(task.spec.workspace):
                return self._dispatch_terminal_failure(
                    task,
                    entry,
                    _DispatchFailure(
                        reason="workspace",
                        code=ErrorCode.INVALID_ARGUMENT,
                        message="任务 workspace 不在允许根目录内或不存在",
                        retryable=False,
                        cause="workspace_mismatch",
                    ),
                    meta,
                )
            record = InflightRecord(
                task_id=task_id,
                trace_id=meta.trace_id,
                admitted_at=now,
                target_kind="worker",
                dispatch_tries=entry.dispatch_tries,
            )
            self._inflight[task_id] = record
            meta_hub = RequestMeta(trace_id=meta.trace_id, actor="hub")
            try:
                handle = await self._resolve_and_open(task, record, meta_hub)
                if record.agent_id is None or handle is None:
                    raise _DispatchFailure(
                        reason="offline",
                        code=ErrorCode.UNAVAILABLE,
                        message="worker session 不可用",
                        retryable=True,
                        cause="dispatch_exhausted",
                    )
                fresh = self._ledger.task(task_id)
                if fresh is None or fresh.state is not TaskState.QUEUED:
                    raise _DispatchFailure(
                        reason="terminal",
                        code=ErrorCode.CONFLICT,
                        message="任务在派发期间已离开 queued",
                        retryable=False,
                        cause="dispatch_exhausted",
                        already_terminal=True,
                    )
                try:
                    occupied = self._registry.occupy(record.agent_id, task_id, meta)
                except HubError as exc:
                    raise _DispatchFailure(
                        reason="offline",
                        code=ErrorCode.UNAVAILABLE,
                        message=exc.message,
                        retryable=True,
                        cause="dispatch_exhausted",
                    ) from exc
                if not occupied:
                    raise _DispatchFailure(
                        reason="busy",
                        code=ErrorCode.CONFLICT,
                        message="worker session 占用失败",
                        retryable=True,
                        cause="dispatch_exhausted",
                    )
                record.phase = "occupied"
                runtime = self._get_runtime(record.agent_id)
                runtime.idle_at = None
                prompt_text = self._build_prompt_text(task)
                try:
                    ticket = await asyncio.wait_for(
                        self._worker_adapter.prompt(
                            handle,
                            prompt_text,
                            meta_hub,
                            task_id=task_id,
                            timeout_s=self.config.turn_timeout_s,
                        ),
                        timeout=self.config.prompt_submit_timeout_s,
                    )
                except TimeoutError as exc:
                    raise _DispatchFailure(
                        reason="offline",
                        code=ErrorCode.TIMEOUT,
                        message="prompt 提交超时",
                        retryable=True,
                        cause="dispatch_exhausted",
                    ) from exc
                except HubError as exc:
                    retryable = exc.code in {ErrorCode.UNAVAILABLE, ErrorCode.TIMEOUT, ErrorCode.CONFLICT}
                    raise _DispatchFailure(
                        reason="offline" if retryable else "terminal",
                        code=exc.code,
                        message=exc.message,
                        retryable=retryable,
                        cause="dispatch_exhausted",
                    ) from exc
                except Exception as exc:
                    raise _DispatchFailure(
                        reason="offline",
                        code=ErrorCode.UNAVAILABLE,
                        message=_exception_message(exc),
                        retryable=True,
                        cause="dispatch_exhausted",
                    ) from exc
                record.phase = "prompted"
                fresh = self._ledger.task(task_id)
                if fresh is None or fresh.state is not TaskState.QUEUED:
                    raise _DispatchFailure(
                        reason="terminal",
                        code=ErrorCode.CONFLICT,
                        message="任务在 prompt 期间已离开 queued",
                        retryable=False,
                        cause="dispatch_exhausted",
                        already_terminal=True,
                    )
                try:
                    self._ledger.transition(
                        task_id,
                        TaskState.RUNNING,
                        "dispatched",
                        utc_now_ts(),
                        meta,
                        record.agent_id,
                    )
                except LedgerError as exc:
                    fresh = self._ledger.task(task_id)
                    if fresh is not None and fresh.state is not TaskState.QUEUED:
                        raise _DispatchFailure(
                            reason="terminal",
                            code=ErrorCode.CONFLICT,
                            message=exc.message,
                            retryable=False,
                            cause="dispatch_exhausted",
                            already_terminal=True,
                        ) from exc
                    retryable = exc.code in {ErrorCode.UNAVAILABLE, ErrorCode.CONFLICT}
                    raise _DispatchFailure(
                        reason="offline" if retryable else "terminal",
                        code=exc.code,
                        message=exc.message,
                        retryable=retryable,
                        cause="dispatch_exhausted",
                    ) from exc
                self._inflight.pop(task_id, None)
                self._entries.pop(task_id, None)
                self._clear_reserve(record.agent_id, task_id)
                self._rounds[task_id] = RoundWatch(
                    task_id=task_id,
                    agent_id=record.agent_id,
                    session_id=handle.session_id or record.session_id or "",
                    round_id=ticket.round_id,
                    trace_id=meta.trace_id,
                    prompt_at=ticket.started_at,
                    deadline_at=task.spec.deadline,
                    round_deadline_at=ticket.deadline_at,
                )
                self._arm_timer_at("deadline", task_id, task.spec.deadline)
                self._arm_timer_at("round_timeout", task_id, ticket.deadline_at)
                self._emit(
                    layer="sched",
                    kind="sched.dispatch",
                    actor=meta.actor,
                    target=record.agent_id,
                    task_id=task_id,
                    user_task_id=task.user_task_id,
                    trace_id=meta.trace_id,
                    method="dispatch",
                    args={
                        "task_id": task_id,
                        "agent_id": record.agent_id,
                        "profile": record.profile_name,
                        "workspace": task.spec.workspace,
                        "from_state": "queued",
                        "to_state": "running",
                        "round_id": ticket.round_id,
                        "reused": not record.newly_created,
                        "resumed": record.resumed,
                        "created_runtime": record.newly_created,
                        "dispatch_tries": entry.dispatch_tries,
                    },
                )
                self._schedule_pump()
                return DispatchOutcome(status="dispatched", task_id=task_id, agent_id=record.agent_id)
            except _DispatchFailure as failure:
                return await self._compensate_dispatch(task, entry, record, failure, meta, meta_hub)
            except Exception:
                _LOG.exception("dispatch 非预期异常：task=%s", task_id)
                failure = _DispatchFailure(
                    reason="terminal",
                    code=ErrorCode.INTERNAL,
                    message="内部错误",
                    retryable=False,
                    cause="dispatch_exhausted",
                )
                return await self._compensate_dispatch(task, entry, record, failure, meta, meta_hub)
        except HubError as exc:
            self._inflight.pop(task_id, None)
            return DispatchOutcome(
                status="queued",
                task_id=task_id,
                reason="offline",
                error=ErrorEnvelope(ErrorCode.UNAVAILABLE, exc.message),
            )

    async def _resolve_and_open(self, task: Task, record: InflightRecord, meta_hub: RequestMeta) -> SessionHandle:
        """解析目标：在册 worker 直接复用 / 恢复，profile 先找同 profile 同 workspace 的 worker，否则新建。"""
        worker_name = task.spec.worker
        try:
            descriptor = self._registry.get(worker_name)
        except HubError as exc:
            raise _DispatchFailure(
                reason="offline",
                code=ErrorCode.UNAVAILABLE,
                message=exc.message,
                retryable=True,
                cause="dispatch_exhausted",
            ) from exc
        if descriptor is not None:
            record.target_kind = "worker"
            return await self._use_registered(task, record, descriptor, meta_hub)
        profile = self._profile_by_name(worker_name)
        if profile is None:
            raise _DispatchFailure(
                reason="not_registered",
                code=ErrorCode.NOT_FOUND,
                message=f"worker 既不在册也不是 hub profile：{worker_name}",
                retryable=False,
                cause="worker_not_registered",
            )
        self._require_capabilities(task, profile.capabilities)
        record.target_kind = "profile"
        try:
            page = self._registry.page(
                AgentQuery(profile=worker_name, workspace=task.spec.workspace, state=AgentState.IDLE)
            )
        except HubError as exc:
            raise _DispatchFailure(
                reason="offline",
                code=ErrorCode.UNAVAILABLE,
                message=exc.message,
                retryable=True,
                cause="dispatch_exhausted",
            ) from exc
        candidates = [
            item
            for item in page.agents
            if item.state is AgentState.IDLE
            and item.current_task is None
            and item.workspace == task.spec.workspace
            and item.session_id is not None
            and item.agent_id not in self._agent_reserve
            and self._covers(task, item.capabilities)
        ]
        candidates.sort(key=lambda item: item.agent_id)
        if candidates:
            return await self._use_registered(task, record, candidates[0], meta_hub)
        return await self._open_new(task, record, profile, meta_hub)

    async def _use_registered(
        self,
        task: Task,
        record: InflightRecord,
        descriptor: AgentDescriptor,
        meta_hub: RequestMeta,
    ) -> SessionHandle:
        agent_id = descriptor.agent_id
        record.agent_id = agent_id
        record.profile_name = descriptor.profile
        if descriptor.workspace != task.spec.workspace:
            raise _DispatchFailure(
                reason="workspace",
                code=ErrorCode.INVALID_ARGUMENT,
                message="worker workspace 与任务不一致",
                retryable=False,
                cause="workspace_mismatch",
            )
        self._require_capabilities(task, descriptor.capabilities)
        if descriptor.state is AgentState.OFFLINE:
            raise _DispatchFailure(
                reason="offline",
                code=ErrorCode.UNAVAILABLE,
                message="worker session 已离线",
                retryable=True,
                cause="dispatch_exhausted",
            )
        if descriptor.state is not AgentState.IDLE or descriptor.current_task is not None:
            raise _DispatchFailure(
                reason="busy",
                code=ErrorCode.CONFLICT,
                message="worker session 正忙",
                retryable=True,
                cause="dispatch_exhausted",
            )
        if agent_id in self._agent_reserve:
            raise _DispatchFailure(
                reason="busy",
                code=ErrorCode.CONFLICT,
                message="worker 正在派发或休眠回收",
                retryable=True,
                cause="dispatch_exhausted",
            )
        session_id = descriptor.session_id
        if not session_id:
            raise _DispatchFailure(
                reason="offline",
                code=ErrorCode.UNAVAILABLE,
                message="worker session 没有会话号",
                retryable=True,
                cause="dispatch_exhausted",
            )
        if descriptor.hibernated:
            self._agent_reserve[agent_id] = task.task_id
            try:
                handle = await self._worker_adapter.resume_worker(
                    agent_id,
                    session_id,
                    descriptor.profile,
                    task.spec.workspace,
                    meta_hub,
                )
            except TimeoutError as exc:
                self._mark_offline_for_resume(task, agent_id, "resume_timeout", meta_hub)
                self._clear_reserve(agent_id, task.task_id)
                raise _DispatchFailure(
                    reason="resume_failed",
                    code=ErrorCode.TIMEOUT,
                    message="恢复 worker 超时",
                    retryable=False,
                    cause="resume_failed",
                ) from exc
            except Exception as exc:
                message = _exception_message(exc) or "恢复 worker 失败"
                self._mark_offline_for_resume(task, agent_id, message, meta_hub)
                self._clear_reserve(agent_id, task.task_id)
                raise _DispatchFailure(
                    reason="resume_failed",
                    code=ErrorCode.UNAVAILABLE,
                    message=message,
                    retryable=False,
                    cause="resume_failed",
                ) from exc
            if not isinstance(handle, SessionHandle):
                self._mark_offline_for_resume(task, agent_id, "resume_failed", meta_hub)
                self._clear_reserve(agent_id, task.task_id)
                raise _DispatchFailure(
                    reason="resume_failed",
                    code=ErrorCode.UNAVAILABLE,
                    message="恢复 worker 返回非法句柄",
                    retryable=False,
                    cause="resume_failed",
                )
            record.resumed = True
            record.session_id = handle.session_id
            runtime = self._get_runtime(agent_id)
            runtime.handle = handle
            runtime.stop_attempts = 0
            record.phase = "session_ready"
            return handle
        runtime = self._runtime.get(agent_id)
        handle = runtime.handle if runtime is not None else None
        if handle is None:
            raise _DispatchFailure(
                reason="offline",
                code=ErrorCode.UNAVAILABLE,
                message="worker 当前运行期没有会话句柄",
                retryable=True,
                cause="dispatch_exhausted",
            )
        record.session_id = handle.session_id
        record.phase = "session_ready"
        self._agent_reserve[agent_id] = task.task_id
        return handle

    async def _open_new(
        self,
        task: Task,
        record: InflightRecord,
        profile: WorkerProfile,
        meta_hub: RequestMeta,
    ) -> SessionHandle:
        agent_id = self._allocate_agent_id()
        self._agent_reserve[agent_id] = task.task_id
        record.agent_id = agent_id
        record.profile_name = profile.name
        try:
            handle = await self._worker_adapter.open_worker(
                agent_id,
                profile.name,
                task.spec.workspace,
                meta_hub,
            )
        except TimeoutError as exc:
            self._clear_reserve(agent_id, task.task_id)
            raise _DispatchFailure(
                reason="offline",
                code=ErrorCode.TIMEOUT,
                message="启动 worker 超时",
                retryable=True,
                cause="dispatch_exhausted",
            ) from exc
        except Exception as exc:
            code = exc.code if isinstance(exc, HubError) else ErrorCode.UNAVAILABLE
            message = _exception_message(exc) or "启动 worker 失败"
            self._clear_reserve(agent_id, task.task_id)
            raise _DispatchFailure(
                reason="offline",
                code=code,
                message=message,
                retryable=True,
                cause="dispatch_exhausted",
            ) from exc
        if not isinstance(handle, SessionHandle):
            self._clear_reserve(agent_id, task.task_id)
            raise _DispatchFailure(
                reason="offline",
                code=ErrorCode.UNAVAILABLE,
                message="启动 worker 返回非法句柄",
                retryable=True,
                cause="dispatch_exhausted",
            )
        record.newly_created = True
        record.session_id = handle.session_id
        runtime = self._get_runtime(agent_id)
        runtime.handle = handle
        runtime.stop_attempts = 0
        record.phase = "session_ready"
        fresh = self._ledger.task(task.task_id)
        if fresh is None or fresh.state is not TaskState.QUEUED:
            await self._stop_handle(handle, "task_terminal_before_register", meta_hub)
            if runtime.handle is handle:
                runtime.handle = None
            raise _DispatchFailure(
                reason="terminal",
                code=ErrorCode.CONFLICT,
                message="任务在创建 worker 期间已离开 queued",
                retryable=False,
                cause="dispatch_exhausted",
                already_terminal=True,
            )
        descriptor = AgentDescriptor(
            agent_id=agent_id,
            profile=profile.name,
            runtime=profile.runtime,
            workspace=task.spec.workspace,
            updated_at=utc_now_ts(),
            role="worker",
            capabilities=profile.capabilities,
            state=AgentState.IDLE,
            hibernated=False,
            current_task=None,
            session_id=handle.session_id,
        )
        try:
            ack = self._registry.register(descriptor, meta_hub)
        except HubError as exc:
            await self._stop_handle(handle, "register_failed", meta_hub)
            if runtime.handle is handle:
                runtime.handle = None
            self._clear_reserve(agent_id, task.task_id)
            raise _DispatchFailure(
                reason="offline",
                code=ErrorCode.UNAVAILABLE,
                message=exc.message,
                retryable=True,
                cause="dispatch_exhausted",
            ) from exc
        if not ack.ok:
            await self._stop_handle(handle, "register_failed", meta_hub)
            if runtime.handle is handle:
                runtime.handle = None
            self._clear_reserve(agent_id, task.task_id)
            message = ack.error.message if ack.error is not None else "登记 worker 失败"
            raise _DispatchFailure(
                reason="offline",
                code=ErrorCode.UNAVAILABLE,
                message=message,
                retryable=True,
                cause="dispatch_exhausted",
            )
        record.newly_registered = True
        return handle

    def _mark_offline_for_resume(self, task: Task, agent_id: str, reason: str, meta: RequestMeta) -> None:
        runtime = self._runtime.get(agent_id)
        if runtime is not None:
            runtime.handle = None
            runtime.stop_attempts = 0
        if self._mark_offline(agent_id, reason, meta):
            self._emit(
                layer="sched",
                kind="sched.offline",
                actor=meta.actor,
                target=agent_id,
                task_id=task.task_id,
                user_task_id=task.user_task_id,
                trace_id=meta.trace_id,
                method="dispatch",
                args={
                    "agent_id": agent_id,
                    "task_id": task.task_id,
                    "reason": _truncate_utf8(reason or "resume_failed", 512),
                    "cause": "resume_failed",
                },
            )

    def _require_capabilities(self, task: Task, available: tuple[str, ...]) -> None:
        missing = set(task.spec.capabilities) - set(available)
        if missing:
            raise _DispatchFailure(
                reason="capability",
                code=ErrorCode.INVALID_ARGUMENT,
                message=f"worker 能力不覆盖：{', '.join(sorted(missing))}",
                retryable=False,
                cause="capability_mismatch",
            )

    @staticmethod
    def _covers(task: Task, available: tuple[str, ...]) -> bool:
        return set(task.spec.capabilities).issubset(set(available))

    async def _compensate_dispatch(
        self,
        task: Task,
        entry: QueueEntry,
        record: InflightRecord,
        failure: _DispatchFailure,
        meta: RequestMeta,
        meta_hub: RequestMeta,
    ) -> DispatchOutcome:
        self._inflight.pop(task.task_id, None)
        try:
            await self._rollback_resources(record, meta_hub)
        except Exception:
            _LOG.exception("派发回滚异常：task=%s", task.task_id)
        if record.agent_id is not None:
            self._clear_reserve(record.agent_id, task.task_id)
        if failure.already_terminal:
            try:
                fresh = self._ledger.task(task.task_id)
            except HubError:
                fresh = None
            if fresh is not None:
                return self._terminal_outcome(fresh)
            return DispatchOutcome(
                status="rejected",
                task_id=task.task_id,
                reason="terminal",
                error=ErrorEnvelope(ErrorCode.NOT_FOUND, "任务不存在"),
            )
        if not failure.retryable:
            return self._dispatch_terminal_failure(task, entry, failure, meta)
        now = utc_now_ts()
        if entry.next_attempt_at is not None and entry.next_attempt_at > now:
            return DispatchOutcome(
                status="queued",
                task_id=task.task_id,
                reason="backoff",
                retry_at=entry.next_attempt_at,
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
            return self._dispatch_terminal_failure(task, entry, exhausted, meta)
        retry_at = self._retry_at(entry.dispatch_tries)
        entry.next_attempt_at = retry_at
        entry.last_error = failure.envelope
        self._arm_timer_at("dispatch_retry", task.task_id, retry_at)
        self._emit(
            layer="sched",
            kind="sched.requeue",
            actor=meta.actor,
            target=task.spec.worker,
            task_id=task.task_id,
            user_task_id=task.user_task_id,
            trace_id=meta.trace_id,
            method="compensate_dispatch",
            args={
                "task_id": task.task_id,
                "agent_id": record.agent_id,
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

    async def _rollback_resources(self, record: InflightRecord, meta_hub: RequestMeta) -> None:
        agent_id = record.agent_id
        if agent_id is None:
            return
        runtime = self._runtime.get(agent_id)
        handle = runtime.handle if runtime is not None else None
        if record.phase in {"occupied", "prompted"}:
            stop_ok = False
            if handle is not None:
                stop_ok = await self._stop_handle(handle, "rollback", meta_hub)
                if stop_ok and runtime is not None and runtime.handle is handle:
                    runtime.handle = None
                    runtime.stop_attempts = 0
            self._safe_release(agent_id, meta_hub)
            if stop_ok:
                self._mark_hibernated(agent_id, meta_hub)
            elif handle is not None and runtime is not None and runtime.handle is handle:
                self._schedule_stop_retry(agent_id)
            return
        if record.phase == "session_ready":
            if record.newly_registered:
                descriptor = self._safe_get(agent_id)
                if (
                    descriptor is not None
                    and descriptor.state is AgentState.IDLE
                    and descriptor.current_task is None
                    and not descriptor.hibernated
                ):
                    stop_ok = False
                    if handle is not None:
                        stop_ok = await self._stop_handle(handle, "rollback", meta_hub)
                        if stop_ok and runtime is not None and runtime.handle is handle:
                            runtime.handle = None
                            runtime.stop_attempts = 0
                    if stop_ok:
                        self._mark_hibernated(agent_id, meta_hub)
                    elif handle is not None and runtime is not None and runtime.handle is handle:
                        self._schedule_stop_retry(agent_id)
            elif record.resumed:
                descriptor = self._safe_get(agent_id)
                if (
                    descriptor is not None
                    and descriptor.state is AgentState.IDLE
                    and descriptor.hibernated
                    and handle is not None
                ):
                    stop_ok = await self._stop_handle(handle, "rollback", meta_hub)
                    if stop_ok and runtime is not None and runtime.handle is handle:
                        runtime.handle = None
                        runtime.stop_attempts = 0
                    elif runtime is not None and runtime.handle is handle:
                        self._schedule_stop_retry(agent_id)
            elif record.newly_created and handle is not None:
                await self._stop_handle(handle, "rollback", meta_hub)
                if runtime is not None and runtime.handle is handle:
                    runtime.handle = None
                    runtime.stop_attempts = 0
            return

    def _dispatch_terminal_failure(
        self,
        task: Task,
        entry: QueueEntry,
        failure: _DispatchFailure,
        meta: RequestMeta,
    ) -> DispatchOutcome:
        task_id = task.task_id
        self._entries.pop(task_id, None)
        self._disarm_timer("dispatch_retry", task_id)
        try:
            fresh = self._ledger.task(task_id)
        except HubError as exc:
            return DispatchOutcome(
                status="queued",
                task_id=task_id,
                reason="offline",
                error=ErrorEnvelope(ErrorCode.UNAVAILABLE, exc.message),
            )
        if fresh is None:
            return DispatchOutcome(
                status="rejected",
                task_id=task_id,
                reason="terminal",
                error=ErrorEnvelope(ErrorCode.NOT_FOUND, "任务不存在"),
            )
        if fresh.state in TERMINAL_TASK_STATES:
            self._cleanup_task(task_id)
            return self._terminal_outcome(fresh)
        if fresh.state is not TaskState.QUEUED:
            return DispatchOutcome(
                status="rejected",
                task_id=task_id,
                reason="inflight",
                error=ErrorEnvelope(ErrorCode.CONFLICT, f"任务已处于 {fresh.state.value}"),
            )
        cause = _truncate_utf8(failure.cause, 512)
        try:
            self._ledger.transition(task_id, TaskState.FAILED, cause, utc_now_ts(), meta)
        except LedgerError as exc:
            _LOG.info("派发失败置 failed 冲突：task=%s 错误=%s", task_id, exc.code.value)
            fresh = self._ledger.task(task_id)
            if fresh is not None and fresh.state in TERMINAL_TASK_STATES:
                self._cleanup_task(task_id)
                return self._terminal_outcome(fresh)
            return DispatchOutcome(status="rejected", task_id=task_id, reason="terminal", error=exc.envelope)
        self._finalize_terminal(
            task_id,
            LeadTriggerKind.TASK_FAILED,
            cause,
            meta,
            audit_kind="sched.fail",
            method="dispatch",
        )
        self._schedule_pump()
        reason = (
            failure.reason
            if failure.reason in {"capability", "workspace", "not_registered", "resume_failed"}
            else "terminal"
        )
        return DispatchOutcome(status="rejected", task_id=task_id, reason=reason, error=failure.envelope)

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
            f"workspace: {task.spec.workspace}\n"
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
    def on_round_finished(self, outcome: RoundOutcome) -> None:
        """worker 轮次结束回调；轮次结束不改变任务完成状态，按 stop_reason 收尾。"""
        if not self._started or self._closing:
            return
        if not isinstance(outcome, RoundOutcome):
            _LOG.info("on_round_finished 参数非法")
            return
        task_id = outcome.task_id
        watch = self._rounds.get(task_id)
        if watch is None:
            _LOG.info("on_round_finished 未找到轮次观察：task=%s", task_id)
            return
        if outcome.agent_id != watch.agent_id:
            _LOG.info("on_round_finished agent 与观察不一致：task=%s", task_id)
            return
        if outcome.session_id is not None and outcome.session_id != watch.session_id:
            _LOG.info("on_round_finished session 与观察不一致：task=%s", task_id)
            return
        round_id = outcome.round_id
        if round_id is not None:
            if round_id != watch.round_id:
                _LOG.info("on_round_finished round_id 不匹配：task=%s", task_id)
                return
            if round_id in self._processed_round_ids:
                return
            self._processed_round_ids.add(round_id)
        else:
            key = (task_id, outcome.session_id, outcome.stop_reason.value, outcome.finished_at)
            if key in self._processed_round_keys:
                return
            self._processed_round_keys.add(key)
        watch.last_stop_reason = outcome.stop_reason
        try:
            task = self._ledger.task(task_id)
        except HubError as exc:
            _LOG.info("on_round_finished 读取任务失败：task=%s 错误=%s", task_id, exc.code.value)
            return
        if task is None:
            self._cleanup_task(task_id)
            return
        trace = outcome.trace_id or f"round-{task_id}-{utc_now_ts()}"
        meta = RequestMeta(trace_id=trace, actor="hub")
        if task.state is not TaskState.RUNNING:
            if task.state in TERMINAL_TASK_STATES:
                if task.state is TaskState.DONE:
                    self._clear_round(task_id)
                else:
                    self._cleanup_task(task_id)
            else:
                self._clear_round(task_id)
            return
        if outcome.stop_reason is StopReason.END_TURN:
            self._disarm_timer("round_timeout", task_id)
            self._emit(
                layer="sched",
                kind="sched.round",
                actor=meta.actor,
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
        if outcome.stop_reason in {StopReason.MAX_TOKENS, StopReason.MAX_TURNS}:
            cause = "round_limit"
        elif outcome.stop_reason is StopReason.CANCELLED:
            cause = "round_cancelled"
        else:
            cause = "round_error"
        try:
            self._ledger.transition(task_id, TaskState.FAILED, cause, utc_now_ts(), meta)
        except LedgerError as exc:
            _LOG.info("round 失败迁移冲突：task=%s 错误=%s", task_id, exc.code.value)
            self._clear_round(task_id)
            return
        agent_id = watch.agent_id
        self._safe_release(agent_id, meta)
        self._finalize_terminal(
            task_id,
            LeadTriggerKind.TASK_FAILED,
            cause,
            meta,
            audit_kind="sched.fail",
            method="on_round_finished",
        )
        self._maybe_start_reclaim(agent_id)
        self._schedule_pump()

    def on_worker_idle(self, agent_id: str, idle_at: str) -> None:
        """worker 轮次空闲回调：记录空闲时间，无占用时触发休眠回收。"""
        if not self._started or self._closing:
            return
        descriptor = self._safe_get(agent_id)
        if descriptor is None or descriptor.state is AgentState.OFFLINE:
            _LOG.info("on_worker_idle 忽略：agent=%s 不在册或离线", agent_id)
            return
        if descriptor.hibernated:
            _LOG.info("on_worker_idle 忽略：agent=%s 已休眠", agent_id)
            return
        runtime = self._get_runtime(agent_id)
        if runtime.idle_at == idle_at:
            return
        runtime.idle_at = idle_at
        trace = f"idle-{agent_id}-{idle_at}"
        self._emit(
            layer="sched",
            kind="sched.idle",
            actor="hub",
            target=agent_id,
            task_id=descriptor.current_task,
            trace_id=trace,
            method="on_worker_idle",
            args={
                "agent_id": agent_id,
                "profile": descriptor.profile,
                "workspace": descriptor.workspace,
                "idle_at": idle_at,
                "hibernated": False,
            },
        )
        if descriptor.current_task is not None:
            return
        if descriptor.state is not AgentState.IDLE:
            return
        self._maybe_start_reclaim(agent_id)

    def on_worker_lost(self, agent_id: str, reason: str, recoverable: bool) -> None:
        """worker runtime 丢失或会话不可恢复：置休眠或离线，活动任务置 failed 并写触发。"""
        if not self._started or self._closing:
            return
        descriptor = self._safe_get(agent_id)
        if descriptor is None or descriptor.state is AgentState.OFFLINE:
            _LOG.info("on_worker_lost 忽略：agent=%s 不在册或离线", agent_id)
            return
        if descriptor.hibernated and descriptor.current_task is None:
            _LOG.info("on_worker_lost 重复或迟到：agent=%s", agent_id)
            return
        meta = RequestMeta(trace_id=f"lost-{agent_id}-{utc_now_ts()}", actor="hub")
        current_task = descriptor.current_task
        task: Task | None = None
        if current_task is not None:
            try:
                task = self._ledger.task(current_task)
            except HubError as exc:
                _LOG.info("on_worker_lost 读取任务失败：task=%s 错误=%s", current_task, exc.code.value)
                task = None
        if task is not None and task.state is TaskState.DONE:
            self._finalize_terminal(
                task.task_id,
                LeadTriggerKind.TASK_DONE,
                "task_complete",
                meta,
                audit_kind="sched.release",
                method="on_worker_lost",
            )
        active = task is not None and task.state in {TaskState.RUNNING, TaskState.BLOCKED}
        if recoverable:
            if self._mark_hibernated(agent_id, meta) and not descriptor.hibernated:
                self._emit(
                    layer="sched",
                    kind="sched.hibernate",
                    actor=meta.actor,
                    target=agent_id,
                    task_id=current_task,
                    user_task_id=task.user_task_id if task is not None else None,
                    trace_id=meta.trace_id,
                    method="on_worker_lost",
                    args={
                        "agent_id": agent_id,
                        "task_id": current_task,
                        "reason": _truncate_utf8(reason or "worker_lost", 512),
                        "cause": "worker_lost",
                        "hibernated": True,
                    },
                )
            if active and task is not None:
                transitioned = False
                try:
                    self._ledger.transition(task.task_id, TaskState.FAILED, "worker_lost", utc_now_ts(), meta)
                    transitioned = True
                except LedgerError as exc:
                    _LOG.info("worker 丢失任务迁移冲突：task=%s 错误=%s", task.task_id, exc.code.value)
                self._safe_release(agent_id, meta)
                if transitioned:
                    self._finalize_terminal(
                        task.task_id,
                        LeadTriggerKind.TASK_FAILED,
                        "worker_lost",
                        meta,
                        audit_kind="sched.fail",
                        method="on_worker_lost",
                    )
                else:
                    self._cleanup_task(task.task_id)
            elif descriptor.state is AgentState.BUSY or current_task is not None:
                self._safe_release(agent_id, meta)
        else:
            if self._mark_offline(agent_id, reason or "worker_lost", meta):
                self._emit(
                    layer="sched",
                    kind="sched.offline",
                    actor=meta.actor,
                    target=agent_id,
                    task_id=current_task,
                    user_task_id=task.user_task_id if task is not None else None,
                    trace_id=meta.trace_id,
                    method="on_worker_lost",
                    args={
                        "agent_id": agent_id,
                        "task_id": current_task,
                        "reason": _truncate_utf8(reason or "worker_lost", 512),
                        "cause": "worker_lost",
                    },
                )
            if active and task is not None:
                try:
                    self._ledger.transition(task.task_id, TaskState.FAILED, "worker_lost", utc_now_ts(), meta)
                except LedgerError as exc:
                    _LOG.info("worker 丢失任务迁移冲突：task=%s 错误=%s", task.task_id, exc.code.value)
                    self._cleanup_task(task.task_id)
                else:
                    self._finalize_terminal(
                        task.task_id,
                        LeadTriggerKind.TASK_FAILED,
                        "worker_lost",
                        meta,
                        audit_kind="sched.fail",
                        method="on_worker_lost",
                    )
        runtime = self._runtime.get(agent_id)
        if runtime is not None:
            runtime.handle = None
            runtime.stop_attempts = 0
            runtime.idle_at = None
        self._agent_reserve.pop(agent_id, None)
        self._disarm_timer("stop_retry", agent_id)
        if current_task is not None:
            try:
                fresh = self._ledger.task(current_task)
            except HubError:
                fresh = None
            if fresh is not None and fresh.state in TERMINAL_TASK_STATES:
                self._cleanup_task(current_task)
        self._schedule_pump()

    def track_question(
        self,
        ask: PermissionAsk | QuestionAsk,
        task_id: int,
        agent_id: str,
        session_id: str,
        trace_id: str,
    ) -> None:
        """登记待决策镜像并在用户任务仍 open 时写一条 awaiting_decision 触发。"""
        if not self._started or self._closing:
            return
        question_id = getattr(ask, "question_id", None)
        if not isinstance(question_id, str) or not question_id:
            _LOG.info("track_question 缺少 question_id：task=%s", task_id)
            return
        if question_id in self._questions or question_id in self._question_triggered:
            return
        try:
            task = self._ledger.task(task_id)
        except HubError as exc:
            _LOG.info("track_question 读取任务失败：task=%s 错误=%s", task_id, exc.code.value)
            return
        if task is None or task.state is not TaskState.RUNNING:
            _LOG.info("track_question 任务不在 running：task=%s", task_id)
            return
        if len(self._questions) >= self.config.max_question_watches:
            _LOG.warning("问题镜像数量超过阈值：%d", len(self._questions))
        now = utc_now_ts()
        meta = RequestMeta(trace_id=trace_id or f"question-{question_id}-{now}", actor="hub")
        watch = QuestionWatch(
            question_id=question_id,
            task_id=task_id,
            agent_id=agent_id,
            session_id=session_id,
            ask=ask,
            expires_at=ask.expires_at,
            trace_id=trace_id or meta.trace_id,
        )
        self._questions[question_id] = watch
        if task.user_task_id is not None:
            try:
                user_task = self._ledger.user_task(task.user_task_id)
            except HubError:
                user_task = None
            if user_task is not None and user_task.state is UserTaskState.OPEN:
                try:
                    trigger = self._ledger.append_lead_trigger(
                        task.user_task_id,
                        task_id,
                        LeadTriggerKind.AWAITING_DECISION,
                        now,
                        meta,
                    )
                except LedgerError as exc:
                    _LOG.info("待决策触发写入失败：task=%s 错误=%s", task_id, exc.code.value)
                    trigger = None
                if trigger is not None:
                    watch.trigger_seq = trigger.seq
                    self._question_triggered.add(question_id)
                    self._emit(
                        layer="lead",
                        kind="lead.trigger.write",
                        actor=meta.actor,
                        target="lead",
                        task_id=task_id,
                        user_task_id=task.user_task_id,
                        trace_id=meta.trace_id,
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
            actor=meta.actor,
            target=agent_id,
            task_id=task_id,
            user_task_id=task.user_task_id,
            trace_id=meta.trace_id,
            method="track_question",
            args={
                "task_id": task_id,
                "agent_id": agent_id,
                "question_id": question_id,
                "trigger_seq": watch.trigger_seq,
            },
        )

    def on_question_timeout(self, question_id: str) -> None:
        """待决策超时：任务置 blocked、保留占用、请求结束 worker 并标记休眠。"""
        if not self._started or self._closing:
            return
        watch = self._questions.get(question_id)
        if watch is None or watch.closed_at is not None:
            _LOG.info("on_question_timeout 忽略：question=%s 未登记或已关闭", question_id)
            return
        meta = RequestMeta(
            trace_id=watch.trace_id or f"question-timeout-{question_id}-{utc_now_ts()}",
            actor="hub",
        )
        try:
            task = self._ledger.task(watch.task_id)
        except HubError as exc:
            _LOG.info("on_question_timeout 读取任务失败：task=%s 错误=%s", watch.task_id, exc.code.value)
            return
        if task is None or task.state is not TaskState.RUNNING:
            now = utc_now_ts()
            watch.closed_at = now
            watch.outcome = "terminal"
            return
        try:
            self._ledger.transition(
                watch.task_id,
                TaskState.BLOCKED,
                "question_timeout",
                utc_now_ts(),
                meta,
            )
        except LedgerError as exc:
            _LOG.info("待决策超时置 blocked 失败：task=%s 错误=%s", watch.task_id, exc.code.value)
            watch.closed_at = utc_now_ts()
            watch.outcome = "cancelled"
            return
        now = utc_now_ts()
        watch.closed_at = now
        watch.outcome = "timeout"
        self._rounds.pop(watch.task_id, None)
        self._disarm_timer("round_timeout", watch.task_id)
        self._emit(
            layer="sched",
            kind="sched.block",
            actor=meta.actor,
            target=watch.agent_id,
            task_id=watch.task_id,
            user_task_id=task.user_task_id,
            trace_id=meta.trace_id,
            method="on_question_timeout",
            args={
                "task_id": watch.task_id,
                "agent_id": watch.agent_id,
                "question_id": question_id,
                "cause": "question_timeout",
                "trigger_seq": watch.trigger_seq,
            },
        )
        runtime = self._runtime.get(watch.agent_id)
        handle = runtime.handle if runtime is not None else None
        if handle is None:
            _LOG.info("on_question_timeout 无 runtime 句柄：agent=%s", watch.agent_id)
            return
        self._run_bg(
            self._stop_for_question_timeout(
                watch.agent_id,
                handle,
                watch.task_id,
                question_id,
                meta,
            )
        )

    async def _stop_for_question_timeout(
        self,
        agent_id: str,
        handle: SessionHandle,
        task_id: int,
        question_id: str,
        meta: RequestMeta,
    ) -> None:
        if not self._started or self._closing:
            return
        runtime = self._runtime.get(agent_id)
        if runtime is None or runtime.handle is not handle:
            return
        stop_ok = await self._stop_handle(handle, "permission_timeout", meta)
        if not self._started or self._closing:
            return
        runtime = self._runtime.get(agent_id)
        if runtime is None or runtime.handle is not handle:
            return
        if stop_ok:
            runtime.handle = None
            runtime.stop_attempts = 0
            runtime.idle_at = None
            self._mark_hibernated(agent_id, meta)
        else:
            self._schedule_stop_retry(agent_id)

    def release_agent(self, agent_id: str, meta: RequestMeta | None = None) -> None:
        """task.complete 之后读取结果、释放占用、写触发、投递与唤醒。"""
        if not self._started or self._closing:
            return
        if meta is None:
            meta = RequestMeta(trace_id=f"release-{agent_id}-{utc_now_ts()}", actor="hub")
        descriptor = self._safe_get(agent_id)
        if descriptor is None or descriptor.state is AgentState.OFFLINE or descriptor.current_task is None:
            return
        task_id = descriptor.current_task
        try:
            task = self._ledger.task(task_id)
        except HubError as exc:
            _LOG.info("release_agent 读取任务失败：task=%s 错误=%s", task_id, exc.code.value)
            return
        if task is None:
            self._safe_release(agent_id, meta)
            self._cleanup_task(task_id)
            self._schedule_pump()
            return
        if task.state is TaskState.DONE:
            with contextlib.suppress(HubError):
                self._ledger.result(task_id)
            self._safe_release(agent_id, meta)
            self._finalize_terminal(
                task_id,
                LeadTriggerKind.TASK_DONE,
                "task_complete",
                meta,
                audit_kind="sched.release",
                method="release_agent",
            )
            self._maybe_start_reclaim(agent_id)
            self._schedule_pump()
            return
        if task.state in {TaskState.FAILED, TaskState.CANCELLED}:
            self._safe_release(agent_id, meta)
            self._cleanup_task(task_id)
            self._maybe_start_reclaim(agent_id)
            self._schedule_pump()
            return
        _LOG.info("release_agent 遇到非终态任务：task=%s state=%s", task_id, task.state.value)

    # ------------------------------------------------------------------
    # cancel
    # ------------------------------------------------------------------
    async def cancel(self, task_id: int, reason: str, meta: RequestMeta) -> Ack:
        """lead 撤回任务：清队列、结束 runtime、置 cancelled、释放并写触发。"""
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
        try:
            task = self._ledger.task(task_id)
        except HubError as exc:
            return Ack(ok=False, error=exc.envelope)
        if task is None:
            return Ack(ok=False, error=ErrorEnvelope(ErrorCode.NOT_FOUND, "任务不存在"))
        if task.state in TERMINAL_TASK_STATES:
            return Ack(ok=False, error=ErrorEnvelope(ErrorCode.CONFLICT, "任务已终态"))
        meta_hub = RequestMeta(trace_id=meta.trace_id, actor="hub")
        cause = _truncate_utf8(reason, 512)
        self._entries.pop(task_id, None)
        self._disarm_timer("dispatch_retry", task_id)
        inflight = self._inflight.get(task_id)
        if inflight is not None:
            inflight.cancel_requested = True
        agent_id = task.assignee
        if task.state is TaskState.QUEUED:
            try:
                self._ledger.transition(task_id, TaskState.CANCELLED, cause, utc_now_ts(), meta)
            except LedgerError as exc:
                return Ack(ok=False, error=exc.envelope)
            self._finalize_terminal(
                task_id,
                LeadTriggerKind.TASK_CANCELLED,
                cause,
                meta,
                audit_kind="sched.cancel",
                method="cancel",
            )
            self._schedule_pump()
            return Ack(ok=True)
        if task.state is TaskState.RUNNING:
            watch = self._rounds.get(task_id)
            if watch is not None:
                watch.cancel_requested = True
                agent_id = agent_id or watch.agent_id
            runtime = self._runtime.get(agent_id) if agent_id is not None else None
            handle = runtime.handle if runtime is not None else None
            try:
                self._ledger.transition(task_id, TaskState.CANCELLED, cause, utc_now_ts(), meta)
            except LedgerError as exc:
                return Ack(ok=False, error=exc.envelope)
            if agent_id is not None:
                stop_ok = False
                if handle is not None:
                    stop_ok = await self._stop_handle(handle, "cancel", meta_hub)
                    if stop_ok and runtime is not None and runtime.handle is handle:
                        runtime.handle = None
                        runtime.stop_attempts = 0
                self._safe_release(agent_id, meta_hub)
                if stop_ok:
                    self._mark_hibernated(agent_id, meta_hub)
                elif handle is not None and runtime is not None and runtime.handle is handle:
                    self._schedule_stop_retry(agent_id)
            self._finalize_terminal(
                task_id,
                LeadTriggerKind.TASK_CANCELLED,
                cause,
                meta,
                audit_kind="sched.cancel",
                method="cancel",
            )
            self._schedule_pump()
            return Ack(ok=True)
        # blocked
        if agent_id is None:
            try:
                self._ledger.transition(task_id, TaskState.CANCELLED, cause, utc_now_ts(), meta)
            except LedgerError as exc:
                return Ack(ok=False, error=exc.envelope)
            self._finalize_terminal(
                task_id,
                LeadTriggerKind.TASK_CANCELLED,
                cause,
                meta,
                audit_kind="sched.cancel",
                method="cancel",
            )
            self._schedule_pump()
            return Ack(ok=True)
        descriptor = self._safe_get(agent_id)
        runtime = self._runtime.get(agent_id)
        handle = runtime.handle if runtime is not None else None
        if descriptor is not None and descriptor.hibernated:
            try:
                self._ledger.transition(task_id, TaskState.CANCELLED, cause, utc_now_ts(), meta)
            except LedgerError as exc:
                return Ack(ok=False, error=exc.envelope)
            self._safe_release(agent_id, meta_hub)
        else:
            stop_ok = False
            if handle is not None:
                stop_ok = await self._stop_handle(handle, "cancel", meta_hub)
                if stop_ok and runtime is not None and runtime.handle is handle:
                    runtime.handle = None
                    runtime.stop_attempts = 0
            try:
                self._ledger.transition(task_id, TaskState.CANCELLED, cause, utc_now_ts(), meta)
            except LedgerError as exc:
                return Ack(ok=False, error=exc.envelope)
            self._safe_release(agent_id, meta_hub)
            if stop_ok:
                self._mark_hibernated(agent_id, meta_hub)
            elif handle is not None and runtime is not None and runtime.handle is handle:
                self._schedule_stop_retry(agent_id)
        self._finalize_terminal(
            task_id,
            LeadTriggerKind.TASK_CANCELLED,
            cause,
            meta,
            audit_kind="sched.cancel",
            method="cancel",
        )
        self._schedule_pump()
        return Ack(ok=True)

    # ------------------------------------------------------------------
    # 启动恢复
    # ------------------------------------------------------------------
    def recover_on_startup(self, meta: RequestMeta | None = None) -> StartupReport:
        """只把账本里的 running / blocked 任务置 failed 并写 task_failed 触发。"""
        if meta is None:
            meta = RequestMeta(trace_id=f"recover-{utc_now_ts()}", actor="hub")
        running_failed = 0
        blocked_failed = 0
        for state in (TaskState.RUNNING, TaskState.BLOCKED):
            for task in self._collect_tasks(state):
                try:
                    self._ledger.transition(task.task_id, TaskState.FAILED, "hub_restart", utc_now_ts(), meta)
                except LedgerError as exc:
                    _LOG.info("启动恢复迁移失败：task=%s 错误=%s", task.task_id, exc.code.value)
                    continue
                if state is TaskState.RUNNING:
                    running_failed += 1
                else:
                    blocked_failed += 1
                self._emit(
                    layer="sched",
                    kind="sched.fail",
                    actor=meta.actor,
                    target=task.assignee or "ledger",
                    task_id=task.task_id,
                    user_task_id=task.user_task_id,
                    trace_id=meta.trace_id,
                    method="recover_on_startup",
                    args={
                        "task_id": task.task_id,
                        "user_task_id": task.user_task_id,
                        "agent_id": task.assignee,
                        "from_state": state.value,
                        "to_state": TaskState.FAILED.value,
                        "cause": "hub_restart",
                    },
                )
                self._append_terminal_trigger(task, LeadTriggerKind.TASK_FAILED, meta, "recover_on_startup")
        queued_left = len(self._collect_tasks(TaskState.QUEUED))
        try:
            pending_triggers = len(self._ledger.pending_lead_triggers(200))
        except HubError:
            pending_triggers = 0
        report = StartupReport(
            running_failed=running_failed,
            blocked_failed=blocked_failed,
            queued_left=queued_left,
            pending_triggers=pending_triggers,
        )
        self._emit(
            layer="sched",
            kind="sched.recover",
            actor=meta.actor,
            target="ledger",
            trace_id=meta.trace_id,
            method="recover_on_startup",
            args={
                "running_failed": running_failed,
                "blocked_failed": blocked_failed,
                "queued_left": queued_left,
                "pending_triggers": pending_triggers,
            },
        )
        self._schedule_lead_pump()
        return report

    def _collect_tasks(self, state: TaskState) -> list[Task]:
        collected: list[Task] = []
        cursor: str | None = None
        while True:
            try:
                page = self._ledger.page(TaskFilter(state=state, limit=200, cursor=cursor))
            except HubError as exc:
                _LOG.info("读取任务分页失败：state=%s 错误=%s", state.value, exc.code.value)
                break
            collected.extend(page.tasks)
            cursor = page.next_cursor
            if cursor is None:
                break
        return collected

    # ------------------------------------------------------------------
    # 休眠回收与停止重试
    # ------------------------------------------------------------------
    def _maybe_start_reclaim(self, agent_id: str) -> None:
        if not self._started or self._closing or self._loop is None:
            return
        if agent_id in self._agent_reserve:
            return
        if ("stop_retry", agent_id) in self._timers:
            return
        descriptor = self._safe_get(agent_id)
        if (
            descriptor is None
            or descriptor.state is not AgentState.IDLE
            or descriptor.hibernated
            or descriptor.current_task is not None
        ):
            return
        runtime = self._runtime.get(agent_id)
        if runtime is None or runtime.handle is None or runtime.idle_at is None:
            return
        self._agent_reserve[agent_id] = "reclaim"
        self._run_bg(self._reclaim_worker(agent_id))

    async def _reclaim_worker(self, agent_id: str) -> None:
        if not self._started or self._closing:
            if self._agent_reserve.get(agent_id) == "reclaim":
                self._agent_reserve.pop(agent_id, None)
            return
        descriptor = self._safe_get(agent_id)
        runtime = self._runtime.get(agent_id)
        if (
            descriptor is None
            or descriptor.state is not AgentState.IDLE
            or descriptor.hibernated
            or descriptor.current_task is not None
            or runtime is None
            or runtime.handle is None
        ):
            if self._agent_reserve.get(agent_id) == "reclaim":
                self._agent_reserve.pop(agent_id, None)
            return
        handle = runtime.handle
        meta = RequestMeta(trace_id=f"hibernate-{agent_id}-{utc_now_ts()}", actor="scheduler")
        stop_ok = await self._stop_handle(handle, "hibernate", meta)
        if not self._started or self._closing:
            if self._agent_reserve.get(agent_id) == "reclaim":
                self._agent_reserve.pop(agent_id, None)
            return
        current = self._runtime.get(agent_id)
        if current is None or current.handle is not handle:
            if self._agent_reserve.get(agent_id) == "reclaim":
                self._agent_reserve.pop(agent_id, None)
            return
        if stop_ok:
            current.handle = None
            current.stop_attempts = 0
            current.idle_at = None
            self._mark_hibernated(agent_id, meta)
            if self._agent_reserve.get(agent_id) == "reclaim":
                self._agent_reserve.pop(agent_id, None)
            self._emit(
                layer="sched",
                kind="sched.hibernate",
                actor="scheduler",
                target=agent_id,
                trace_id=meta.trace_id,
                method="reclaim_worker",
                args={
                    "agent_id": agent_id,
                    "profile": descriptor.profile,
                    "workspace": descriptor.workspace,
                    "reason": "hibernate",
                    "hibernated": True,
                },
            )
            self._schedule_pump()
        else:
            if self._agent_reserve.get(agent_id) == "reclaim":
                self._agent_reserve.pop(agent_id, None)
            self._schedule_stop_retry(agent_id)

    def _schedule_stop_retry(self, agent_id: str) -> None:
        runtime = self._runtime.get(agent_id)
        if runtime is None:
            return
        runtime.stop_attempts += 1
        delay = min(
            self.config.backoff_base_s * (2 ** max(0, runtime.stop_attempts - 1)),
            self.config.backoff_max_s,
        )
        delay = max(float(delay), 0.01)
        self._arm_timer_delay("stop_retry", agent_id, delay)

    async def _retry_stop(self, agent_id: str) -> None:
        if not self._started or self._closing:
            return
        descriptor = self._safe_get(agent_id)
        runtime = self._runtime.get(agent_id)
        if descriptor is None or descriptor.state is AgentState.OFFLINE:
            if runtime is not None:
                runtime.handle = None
                runtime.stop_attempts = 0
                runtime.idle_at = None
            if self._agent_reserve.get(agent_id) == "reclaim":
                self._agent_reserve.pop(agent_id, None)
            return
        if runtime is None or runtime.handle is None:
            if self._agent_reserve.get(agent_id) == "reclaim":
                self._agent_reserve.pop(agent_id, None)
            return
        if descriptor.current_task is not None:
            try:
                task = self._ledger.task(descriptor.current_task)
            except HubError:
                task = None
            if task is None or task.state is not TaskState.BLOCKED:
                # worker 已被新任务复用或任务已终态，停止重试作废。
                return
        handle = runtime.handle
        reason = "permission_timeout" if descriptor.current_task is not None else "hibernate"
        meta = RequestMeta(trace_id=f"stop-retry-{agent_id}-{utc_now_ts()}", actor="scheduler")
        stop_ok = await self._stop_handle(handle, reason, meta)
        if not self._started or self._closing:
            return
        current = self._runtime.get(agent_id)
        if current is None or current.handle is not handle:
            return
        if stop_ok:
            current.handle = None
            current.stop_attempts = 0
            current.idle_at = None
            self._mark_hibernated(agent_id, meta)
            if self._agent_reserve.get(agent_id) == "reclaim":
                self._agent_reserve.pop(agent_id, None)
            self._emit(
                layer="sched",
                kind="sched.hibernate",
                actor="scheduler",
                target=agent_id,
                trace_id=meta.trace_id,
                method="retry_stop",
                args={
                    "agent_id": agent_id,
                    "profile": descriptor.profile,
                    "workspace": descriptor.workspace,
                    "task_id": descriptor.current_task,
                    "reason": reason,
                    "hibernated": True,
                },
            )
            self._schedule_pump()
        else:
            self._schedule_stop_retry(agent_id)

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
                    if len(self._inflight) + len(self._dispatching) >= self.config.max_inflight_dispatch:
                        break
                    task_id = entry.task_id
                    if task_id in self._inflight or task_id in self._dispatching or task_id in self._rounds:
                        continue
                    if entry.next_attempt_at is not None and entry.next_attempt_at > now:
                        continue
                    try:
                        task = self._ledger.task(task_id)
                    except HubError:
                        continue
                    if task is None or task.state is not TaskState.QUEUED:
                        self._entries.pop(task_id, None)
                        self._disarm_timer("dispatch_retry", task_id)
                        if task is None or task.state in TERMINAL_TASK_STATES:
                            self._disarm_timer("deadline", task_id)
                        continue
                    self._dispatching.add(task_id)
                    meta = RequestMeta(
                        trace_id=f"pump-{task_id}-{int(time.time() * 1000)}",
                        actor="scheduler",
                    )
                    if self._loop is None:
                        break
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
        self._dispatch_tasks.discard(_future)
        self._schedule_pump()

    def _arm_timer_at(self, kind: str, key: object, when: str) -> None:
        try:
            delay = max(0.0, seconds_between(utc_now_ts(), when))
        except ValueError:
            delay = 0.0
        self._arm_timer_delay(kind, key, delay)

    def _arm_timer_delay(self, kind: str, key: object, delay: float) -> None:
        if self._loop is None or self._closing or not self._started:
            return
        self._disarm_timer(kind, key)
        handle = self._loop.call_later(max(0.0, float(delay)), self._on_timer, kind, key)
        self._timers[(kind, key)] = handle

    def _disarm_timer(self, kind: str, key: object) -> None:
        handle = self._timers.pop((kind, key), None)
        if handle is not None:
            handle.cancel()

    def _on_timer(self, kind: str, key: object) -> None:
        self._timers.pop((kind, key), None)
        if not self._started or self._closing:
            return
        if kind == "dispatch_retry":
            self._schedule_pump()
            return
        if kind == "lead_retry":
            self._schedule_lead_pump()
            return
        if kind in {"deadline", "round_timeout"}:
            if isinstance(key, int) and not isinstance(key, bool):
                self._run_bg(self._expire_task(key, kind))
            return
        if kind == "stop_retry" and isinstance(key, str):
            self._run_bg(self._retry_stop(key))

    async def _expire_task(self, task_id: int, kind: str) -> None:
        if not self._started or self._closing:
            return
        try:
            task = self._ledger.task(task_id)
        except HubError:
            return
        if task is None or task.state in TERMINAL_TASK_STATES:
            return
        if kind == "round_timeout" and task.state is not TaskState.RUNNING:
            self._disarm_timer("round_timeout", task_id)
            return
        meta = RequestMeta(trace_id=f"timer-{kind}-{task_id}-{utc_now_ts()}", actor="scheduler")
        cause = "round_timeout" if kind == "round_timeout" else "deadline_exceeded"
        if task.state is TaskState.QUEUED:
            self._entries.pop(task_id, None)
            self._disarm_timer("dispatch_retry", task_id)
            inflight = self._inflight.get(task_id)
            if inflight is not None:
                inflight.cancel_requested = True
            try:
                self._ledger.transition(task_id, TaskState.FAILED, cause, utc_now_ts(), meta)
            except LedgerError as exc:
                _LOG.info("超时置 failed 冲突：task=%s 错误=%s", task_id, exc.code.value)
                return
            self._emit(
                layer="sched",
                kind="sched.timeout",
                actor=meta.actor,
                target="ledger",
                task_id=task_id,
                user_task_id=task.user_task_id,
                trace_id=meta.trace_id,
                method="expire_task",
                args={"task_id": task_id, "cause": cause, "kind": kind},
            )
            self._finalize_terminal(task_id, LeadTriggerKind.TASK_FAILED, cause, meta, audit_kind=None)
            return
        agent_id = task.assignee
        watch = self._rounds.get(task_id)
        if watch is not None:
            watch.cancel_requested = True
            agent_id = agent_id or watch.agent_id
        had_runtime = False
        stop_ok = True
        runtime = self._runtime.get(agent_id) if agent_id is not None else None
        handle = runtime.handle if runtime is not None else None
        if handle is not None:
            had_runtime = True
            stop_ok = await self._stop_handle(handle, "timeout", meta)
            if stop_ok and runtime is not None and runtime.handle is handle:
                runtime.handle = None
                runtime.stop_attempts = 0
        try:
            self._ledger.transition(task_id, TaskState.FAILED, cause, utc_now_ts(), meta)
        except LedgerError as exc:
            _LOG.info("超时置 failed 冲突：task=%s 错误=%s", task_id, exc.code.value)
            self._cleanup_task(task_id)
            return
        if agent_id is not None:
            self._safe_release(agent_id, meta)
            if had_runtime and stop_ok:
                self._mark_hibernated(agent_id, meta)
            elif had_runtime and not stop_ok and runtime is not None and runtime.handle is handle:
                self._schedule_stop_retry(agent_id)
        self._emit(
            layer="sched",
            kind="sched.timeout",
            actor=meta.actor,
            target=agent_id or "ledger",
            task_id=task_id,
            user_task_id=task.user_task_id,
            trace_id=meta.trace_id,
            method="expire_task",
            args={"task_id": task_id, "agent_id": agent_id, "cause": cause, "kind": kind},
        )
        self._finalize_terminal(task_id, LeadTriggerKind.TASK_FAILED, cause, meta, audit_kind=None)
        self._schedule_pump()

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
        method: str = "finalize_terminal",
    ) -> None:
        try:
            task = self._ledger.task(task_id)
        except HubError:
            task = None
        if task is None:
            self._cleanup_task(task_id)
            return
        trigger = self._append_terminal_trigger(task, trigger_kind, meta, method)
        self._cleanup_task(task_id)
        self._wake_task_view(task_id)
        if audit_kind is not None:
            self._emit(
                layer="sched",
                kind=audit_kind,
                actor=meta.actor,
                target=task.assignee or "ledger",
                task_id=task_id,
                user_task_id=task.user_task_id,
                trace_id=meta.trace_id,
                method=method,
                args={
                    "task_id": task_id,
                    "user_task_id": task.user_task_id,
                    "agent_id": task.assignee,
                    "cause": _truncate_utf8(cause, 512),
                    "trigger_kind": trigger_kind.value,
                    "trigger_seq": trigger.seq if trigger is not None else None,
                },
            )

    def _append_terminal_trigger(
        self,
        task: Task,
        trigger_kind: LeadTriggerKind,
        meta: RequestMeta,
        method: str,
    ) -> Any:
        if task.task_id in self._terminal_triggered:
            return None
        if task.user_task_id is None:
            return None
        try:
            user_task = self._ledger.user_task(task.user_task_id)
        except HubError:
            user_task = None
        if user_task is None or user_task.state is not UserTaskState.OPEN:
            return None
        try:
            trigger = self._ledger.append_lead_trigger(
                task.user_task_id,
                task.task_id,
                trigger_kind,
                utc_now_ts(),
                meta,
            )
        except LedgerError as exc:
            _LOG.info("终态触发写入失败：task=%s 错误=%s", task.task_id, exc.code.value)
            return None
        self._terminal_triggered.add(task.task_id)
        self._emit(
            layer="lead",
            kind="lead.trigger.write",
            actor=meta.actor,
            target="lead",
            task_id=task.task_id,
            user_task_id=task.user_task_id,
            trace_id=meta.trace_id,
            method=method,
            args={
                "task_id": task.task_id,
                "user_task_id": task.user_task_id,
                "kind": trigger_kind.value,
                "trigger_seq": trigger.seq,
            },
        )
        self._schedule_lead_pump()
        return trigger

    def _schedule_lead_pump(self) -> None:
        if self._closing:
            return
        if self._loop is None or not self._started:
            self._lead_pump_requested = True
            return
        if self._lead_task is not None and not self._lead_task.done():
            self._lead_need_again = True
            return
        self._lead_pump_requested = False
        self._lead_task = self._loop.create_task(self._lead_delivery_pump())

    async def _lead_delivery_pump(self) -> None:
        self._lead_need_again = False
        try:
            while self._started and not self._closing:
                try:
                    triggers = self._ledger.pending_lead_triggers(50)
                except HubError as exc:
                    _LOG.info("读取待投递触发失败：错误=%s", exc.code.value)
                    break
                if not triggers:
                    break
                trigger = triggers[0]
                outcome = await self._deliver_trigger(trigger)
                if outcome == "accepted":
                    continue
                break
        finally:
            self._lead_task = None
            if self._lead_need_again and not self._closing:
                self._lead_need_again = False
                self._schedule_lead_pump()

    async def _deliver_trigger(self, trigger: Any) -> str:
        try:
            task = self._ledger.task(trigger.task_id)
        except HubError:
            return "skip"
        if task is None:
            return "skip"
        try:
            user_task = self._ledger.user_task(trigger.user_task_id)
        except HubError:
            return "skip"
        if user_task is None or user_task.state is not UserTaskState.OPEN:
            return "skip"
        result = None
        if task.state is TaskState.DONE:
            try:
                result = self._ledger.result(trigger.task_id)
            except HubError:
                result = None
        reason = None
        if trigger.kind in {LeadTriggerKind.TASK_FAILED, LeadTriggerKind.TASK_CANCELLED}:
            try:
                events = self._ledger.events(trigger.task_id)
            except HubError:
                events = ()
            if events:
                reason = events[-1].cause
        notice = LeadNotice(
            user_task_id=trigger.user_task_id,
            task_id=trigger.task_id,
            trigger_seq=trigger.seq,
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
            delivery = await self._lead_injector.notify_lead(notice, meta)
        except Exception as exc:
            _LOG.info("lead 投递异常：seq=%s 类型=%s", trigger.seq, type(exc).__name__)
            delivery = None
        status = getattr(delivery, "status", None) if delivery is not None else None
        if status == "accepted":
            try:
                ack = self._ledger.mark_lead_trigger_delivered(trigger.seq, delivery.at, meta)
            except HubError as exc:
                _LOG.info("标记触发已投递失败：seq=%s 错误=%s", trigger.seq, exc.code.value)
                ack = None
            if ack is not None and ack.ok:
                self._lead_failures = 0
                self._emit(
                    layer="lead",
                    kind="lead.trigger.write",
                    actor=meta.actor,
                    target="lead",
                    task_id=trigger.task_id,
                    user_task_id=trigger.user_task_id,
                    trace_id=meta.trace_id,
                    method="lead_delivery_pump",
                    args={
                        "trigger_seq": trigger.seq,
                        "seq": trigger.seq,
                        "user_task_id": trigger.user_task_id,
                        "task_id": trigger.task_id,
                        "kind": trigger.kind.value,
                        "delivery_status": "accepted",
                    },
                )
                return "accepted"
        self._lead_failures += 1
        delay = min(
            self.config.lead_retry_base_s * (2 ** (self._lead_failures - 1)),
            self.config.lead_retry_max_s,
        )
        self._arm_timer_delay("lead_retry", "lead", max(float(delay), 0.01))
        return "unavailable"

    # ------------------------------------------------------------------
    # 辅助
    # ------------------------------------------------------------------
    def _cleanup_task(self, task_id: int) -> None:
        self._entries.pop(task_id, None)
        inflight = self._inflight.pop(task_id, None)
        self._rounds.pop(task_id, None)
        self._disarm_timer("round_timeout", task_id)
        self._disarm_timer("dispatch_retry", task_id)
        self._disarm_timer("deadline", task_id)
        now = utc_now_ts()
        for question_id, question in list(self._questions.items()):
            if question.task_id == task_id and question.closed_at is None:
                question.closed_at = now
                question.outcome = "terminal"
                self._question_triggered.add(question_id)
        if inflight is None:
            for agent_id, value in list(self._agent_reserve.items()):
                if value == task_id:
                    self._agent_reserve.pop(agent_id, None)

    def _clear_round(self, task_id: int) -> None:
        self._rounds.pop(task_id, None)
        self._disarm_timer("round_timeout", task_id)

    def _wake_task_view(self, task_id: int) -> None:
        if self._wake_task is None:
            return
        try:
            task = self._ledger.task(task_id)
        except HubError:
            return
        if task is None:
            return
        if task_id in self._woken:
            return
        try:
            events = self._ledger.events(task_id)
        except HubError:
            events = ()
        self._woken.add(task_id)
        view = TaskView(task=task, last_events=tuple(events[-20:]))
        try:
            self._wake_task(task_id, view)
        except Exception:
            _LOG.exception("wake_task 回调异常：task=%s", task_id)

    def _safe_release(self, agent_id: str, meta: RequestMeta) -> None:
        if not agent_id:
            return
        try:
            self._registry.release(agent_id, meta)
        except HubError as exc:
            _LOG.info("释放 worker 失败：agent=%s 错误=%s", agent_id, exc.code.value)

    def _mark_hibernated(self, agent_id: str, meta: RequestMeta) -> bool:
        try:
            ack = self._registry.mark_hibernated(agent_id, meta)
        except HubError as exc:
            _LOG.info("标记休眠失败：agent=%s 错误=%s", agent_id, exc.code.value)
            return False
        if not ack.ok:
            _LOG.info("标记休眠被拒：agent=%s", agent_id)
            return False
        return True

    def _mark_offline(self, agent_id: str, reason: str, meta: RequestMeta) -> bool:
        reason_text = _truncate_utf8(reason or "worker_lost", 512)
        try:
            ack = self._registry.mark_offline(agent_id, reason_text, meta)
        except HubError as exc:
            _LOG.info("标记离线失败：agent=%s 错误=%s", agent_id, exc.code.value)
            return False
        return ack.ok

    async def _stop_handle(self, handle: SessionHandle, reason: str, meta: RequestMeta) -> bool:
        if handle is None:
            return False
        try:
            ack = await asyncio.wait_for(
                self._worker_adapter.stop_worker(handle, reason, meta),
                timeout=self.config.stop_timeout_s,
            )
        except TimeoutError:
            _LOG.info("停止 worker 超时：agent=%s", getattr(handle, "agent_id", "?"))
            return False
        except HubError as exc:
            _LOG.info("停止 worker 失败：agent=%s 错误=%s", getattr(handle, "agent_id", "?"), exc.code.value)
            return False
        except Exception as exc:
            _LOG.info("停止 worker 异常：agent=%s 类型=%s", getattr(handle, "agent_id", "?"), type(exc).__name__)
            return False
        if ack is None or not getattr(ack, "ok", False):
            _LOG.info("停止 worker 未成功：agent=%s", getattr(handle, "agent_id", "?"))
            return False
        return True

    def _safe_get(self, agent_id: str) -> AgentDescriptor | None:
        try:
            return self._registry.get(agent_id)
        except HubError as exc:
            _LOG.info("读取注册表失败：agent=%s 错误=%s", agent_id, exc.code.value)
            return None

    def _get_runtime(self, agent_id: str) -> WorkerRuntimeState:
        runtime = self._runtime.get(agent_id)
        if runtime is None:
            runtime = WorkerRuntimeState(agent_id=agent_id)
            self._runtime[agent_id] = runtime
        return runtime

    def _clear_reserve(self, agent_id: str | None, task_id: int) -> None:
        if agent_id is not None and self._agent_reserve.get(agent_id) == task_id:
            self._agent_reserve.pop(agent_id, None)

    def _profile_by_name(self, name: str) -> WorkerProfile | None:
        for profile in self._profiles:
            if profile.name == name:
                return profile
        return None

    def _workspace_valid(self, workspace: object) -> bool:
        if not isinstance(workspace, str) or not workspace:
            return False
        if "\x00" in workspace or any(ord(char) < 32 for char in workspace):
            return False
        if not os.path.isabs(workspace) or utf8_size(workspace) > 4096:
            return False
        if not self._allowed_roots:
            return True
        normalized = os.path.normpath(workspace)
        for root in self._allowed_roots:
            root_normalized = os.path.normpath(root)
            if normalized == root_normalized:
                return True
            prefix = root_normalized.rstrip(os.sep) + os.sep
            if normalized.startswith(prefix):
                return True
        return False

    def _workspace_ready(self, workspace: str) -> bool:
        return self._workspace_valid(workspace) and os.path.isdir(workspace)

    def _retry_at(self, tries: int) -> str:
        delay = min(self.config.backoff_base_s * (2 ** max(0, tries - 1)), self.config.backoff_max_s)
        return add_seconds_ts(utc_now_ts(), delay)

    def _allocate_agent_id(self) -> str:
        while True:
            self._agent_seq += 1
            candidate = f"w-{self._agent_seq}"
            if candidate in self._agent_reserve:
                continue
            try:
                if self._registry.get(candidate) is None:
                    return candidate
            except HubError as exc:
                raise _DispatchFailure(
                    reason="offline",
                    code=ErrorCode.UNAVAILABLE,
                    message=exc.message,
                    retryable=True,
                    cause="dispatch_exhausted",
                ) from exc

    def _run_bg(self, coro: Any) -> None:
        if self._loop is None or self._closing or not self._started:
            close = getattr(coro, "close", None)
            if callable(close):
                close()
            return
        task = self._loop.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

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


def _exception_message(exc: BaseException) -> str:
    if isinstance(exc, HubError):
        return exc.message
    return str(exc) or type(exc).__name__


def _truncate_utf8(value: str, limit: int) -> str:
    if not isinstance(value, str) or not value:
        return ""
    if utf8_size(value) <= limit:
        return value
    decoded = value.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
    return decoded or value[:limit]


def _invalid(message: str) -> HubError:
    return HubError(message, code=ErrorCode.INVALID_ARGUMENT)


__all__ = ["Scheduler", "SchedulerConfig", "StartupReport"]

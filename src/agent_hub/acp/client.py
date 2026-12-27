"""ACP 客户端：连接 runtime 宿主多会话入口，管理 worker session、权限与 lead 注入。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from agent_hub.acp.host import HostAdapter
from agent_hub.acp.permissions import (
    PermissionConfig,
    PermissionTier,
    classify_permission,
    decision_for_rule,
)
from agent_hub.audit import AuditLog
from agent_hub.domain import (
    Ack,
    AuditRecord,
    DecisionSource,
    ElicitationAsk,
    ErrorCode,
    ErrorEnvelope,
    LeadDelivery,
    LeadNotice,
    LeadTriggerKind,
    PendingPage,
    PendingQuestion,
    PermissionAsk,
    PermissionDecision,
    PromptTicket,
    QuestionKind,
    RequestMeta,
    RoundOutcome,
    SessionHandle,
    StopReason,
    WorkerProfile,
    add_seconds_ts,
    remaining_seconds,
    utc_after_seconds,
    utc_now_ts,
)
from agent_hub.errors import AcpError, AuditError, HubError
from agent_hub.observability import get_logger
from agent_hub.serde import canonical_json, sha256_text, utf8_size

_LOG = get_logger("acp")

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_DEFAULT_LINE_MAX = 1024 * 1024


def _string_tuple(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item) for item in value if isinstance(item, str))


@dataclass(frozen=True, slots=True)
class AcpConfig:
    """ACP 客户端启动配置。"""

    protocol_version: int = 1
    session_open_timeout_s: int = 30
    prompt_submit_timeout_s: int = 10
    turn_timeout_s: int = 1800
    cancel_wait_s: int = 5
    close_wait_s: int = 5
    line_max_bytes: int = _DEFAULT_LINE_MAX
    prompt_text_max: int = 65536
    session_tombstone_s: int = 300
    mcp_socket: str = "state/run/mcp.sock"
    profile_cache_ttl_s: int = 5
    lead_agent_id: str = "main"


@dataclass(frozen=True, slots=True)
class HostCapabilities:
    """宿主 initialize 能力的归一化结果。"""

    protocol_version: int = 1
    load_session: bool = False
    resume_session: bool = False
    image_input: bool = False
    mcp_stdio: bool = True
    mcp_http: bool = False
    mcp_sse: bool = False
    session_close: bool = False
    permission_requests: bool = False
    elicitation: bool = False
    degraded: tuple[str, ...] = ()


class SessionState(StrEnum):
    """worker session 状态。"""

    CREATING = "creating"
    READY = "ready"
    BUSY = "busy"
    CLOSING = "closing"
    CLOSED = "closed"
    LOST = "lost"


class LeadSessionState(StrEnum):
    """lead session 可用性。"""

    READY = "ready"
    BUSY = "busy"
    UNAVAILABLE = "unavailable"


class QuestionState(StrEnum):
    """待决策记录状态。"""

    OPEN = "open"
    ANSWERED = "answered"
    TIMED_OUT = "timed_out"
    SESSION_CLOSED = "session_closed"


@dataclass(slots=True)
class RoundRecord:
    round_id: str
    task_id: int | None
    session_id: str
    trace_id: str
    request_id: int
    submitted_at: str
    deadline_at: str
    finished: asyncio.Future[RoundOutcome | None]
    cancel_requested: bool = False
    update_count: int = 0
    tool_call_count: int = 0
    text_hash: str = ""
    text_len: int = 0


@dataclass(slots=True)
class WorkerSessionRecord:
    session_id: str
    agent_id: str
    profile: str
    state: SessionState = SessionState.CREATING
    capabilities: tuple[str, ...] = ()
    current_round: RoundRecord | None = None
    allow_always: set[str] = field(default_factory=set)
    created_at: str = ""
    closed_at: str | None = None


@dataclass(slots=True)
class LeadSessionRecord:
    session_id: str
    agent_id: str
    capabilities: tuple[str, ...] = ()
    state: LeadSessionState = LeadSessionState.READY
    in_flight: LeadPromptRecord | None = None


@dataclass(slots=True)
class LeadPromptRecord:
    session_id: str
    request_id: int
    user_task_id: int
    task_id: int
    kind: LeadTriggerKind
    trace_id: str
    submitted_at: str
    text_hash: str
    text_len: int


@dataclass(slots=True)
class PendingQuestionRecord:
    question_id: str
    kind: QuestionKind
    session_id: str
    agent_id: str
    task_id: int
    trace_id: str
    tier: PermissionTier
    host_request_id: int
    permission: PermissionAsk | None = None
    elicitation: ElicitationAsk | None = None
    option_by_decision: dict[PermissionDecision, str] = field(default_factory=dict)
    state: QuestionState = QuestionState.OPEN
    created_at: str = ""
    expires_at: str = ""
    answered_at: str | None = None
    decision: PermissionDecision | None = None
    decision_source: DecisionSource | None = None
    text_hash: str | None = None
    text_len: int = 0
    last_error: ErrorEnvelope | None = None


@dataclass(slots=True)
class AcpCallbacks:
    """调度核心与装配层注入的回调。"""

    on_round_finished: Callable[[int, RoundOutcome], None] | None = None
    on_session_closed: Callable[[str, str, str], None] | None = None
    track_question: Callable[[Any, int, str, str, str], None] | None = None
    on_permission_timeout: Callable[[str], None] | None = None
    on_permission: Callable[[str, PermissionAsk], PermissionDecision | None] | None = None


class AcpClient:
    """ACP 客户端组件。"""

    def __init__(
        self,
        config: AcpConfig,
        permissions: PermissionConfig,
        host: HostAdapter,
        audit: AuditLog,
        callbacks: AcpCallbacks | None = None,
    ) -> None:
        self.config = config
        self.permissions = permissions
        self._host = host
        self._audit = audit
        self._callbacks = callbacks or AcpCallbacks()
        self.capabilities = HostCapabilities()
        self._sessions: dict[str, WorkerSessionRecord] = {}
        self._agent_sessions: dict[str, str] = {}
        self._creating_agents: set[str] = set()
        self._rounds_by_request: dict[int, RoundRecord] = {}
        self._rounds_by_id: dict[str, RoundRecord] = {}
        self._round_attempts: dict[int, int] = {}
        self._pending_requests: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._questions: dict[str, PendingQuestionRecord] = {}
        self._question_handles: dict[str, asyncio.TimerHandle] = {}
        self._lead: LeadSessionRecord | None = None
        self._profiles: tuple[WorkerProfile, ...] = ()
        self._profiles_loaded_at = 0.0
        self._request_id = 0
        self._question_seq = 0
        self._reader_task: asyncio.Task[None] | None = None
        self._started = False
        self._closing = False
        self._host_lost = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._bad_frames = 0
        self._processed_round_ids: set[str] = set()
        self._tombstone_handles: set[asyncio.TimerHandle] = set()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def set_callbacks(self, callbacks: AcpCallbacks) -> None:
        """注入调度核心回调。"""
        self._callbacks = callbacks

    async def start(self) -> None:
        """连接宿主、发送 initialize、读取绑定与 worker profile。"""
        if self._started:
            return
        self._loop = asyncio.get_running_loop()
        await self._host.open()
        self._reader_task = asyncio.create_task(self._reader_loop())
        init_params = {
            "protocolVersion": self.config.protocol_version,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False},
                "terminal": False,
            },
            "clientInfo": {"name": "alpaca_agent_hub", "version": "0.1.0"},
        }
        try:
            result = await self._request("initialize", init_params, wait_s=self.config.session_open_timeout_s)
            self.capabilities = self._normalize_capabilities(result)
            binding = await self._resolve_binding(result)
            self._lead = binding[0]
            self._profiles = binding[1]
            self._profiles_loaded_at = time.monotonic()
            self._started = True
        except BaseException:
            if self._reader_task is not None:
                self._reader_task.cancel()
                self._reader_task = None
            await self._host.close()
            raise
        self._emit(
            layer="acp",
            kind="acp.initialize",
            actor="hub",
            target="host",
            direction="out",
            method="initialize",
            args={
                "protocol_version": self.capabilities.protocol_version,
                "degraded": list(self.capabilities.degraded),
                "lead_agent_id": self._lead.agent_id,
                "profile_count": len(self._profiles),
            },
        )

    async def stop(self) -> None:
        """关闭 worker session、清理内存并释放宿主连接。"""
        if self._closing:
            return
        self._closing = True
        meta = RequestMeta(trace_id=f"stop-{utc_now_ts()}", actor="hub")
        active = [
            record.session_id
            for record in self._sessions.values()
            if record.state in {SessionState.READY, SessionState.BUSY, SessionState.CREATING}
        ]
        for session_id in active:
            try:
                await self.close(session_id, "hub_stopping", meta)
            except HubError:
                _LOG.warning("关闭 worker session 失败：session=%s", session_id)
        for handle in list(self._question_handles.values()):
            handle.cancel()
        self._question_handles.clear()
        for handle in list(self._tombstone_handles):
            handle.cancel()
        self._tombstone_handles.clear()
        if self._reader_task is not None:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader_task
            self._reader_task = None
        await self._host.close()
        self._started = False
        self._closed_cleanup()

    def _closed_cleanup(self) -> None:
        for future in self._pending_requests.values():
            if not future.done():
                future.set_exception(AcpError(ErrorCode.UNAVAILABLE, "ACP 客户端已关闭"))
        self._pending_requests.clear()
        for record in self._questions.values():
            if record.state is QuestionState.OPEN:
                record.state = QuestionState.SESSION_CLOSED
        self._questions.clear()
        for record in self._sessions.values():
            if record.current_round is not None and not record.current_round.finished.done():
                record.current_round.finished.set_result(None)
            record.current_round = None
        self._rounds_by_request.clear()
        self._rounds_by_id.clear()
        self._agent_sessions.clear()

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def worker_profiles(self) -> tuple[WorkerProfile, ...]:
        """返回宿主提供的只读 worker profile，按 name 升序。"""
        if not self._started:
            raise AcpError(ErrorCode.UNAVAILABLE, "ACP 客户端尚未启动")
        if self._host_lost:
            raise AcpError(ErrorCode.UNAVAILABLE, "宿主连接已断开")
        if (
            (
                self.config.profile_cache_ttl_s <= 0
                or time.monotonic() - self._profiles_loaded_at >= self.config.profile_cache_ttl_s
            )
            and self._loop is not None
            and not self._closing
        ):
            self._loop.create_task(self._refresh_profiles())
        return self._profiles

    async def new_worker_session(self, agent_id: str, profile: str, meta: RequestMeta) -> SessionHandle:
        """按 worker profile 请求宿主创建 worker session。"""
        self._require_ready()
        self._validate_meta(meta)
        if not isinstance(agent_id, str) or not _NAME_RE.match(agent_id) or len(agent_id) > 64:
            raise AcpError(ErrorCode.INVALID_ARGUMENT, "agent_id 格式非法")
        if not isinstance(profile, str) or not _NAME_RE.match(profile) or len(profile) > 64:
            raise AcpError(ErrorCode.INVALID_ARGUMENT, "profile 格式非法")
        profiles = {item.name for item in self.worker_profiles()}
        if profile not in profiles:
            raise AcpError(ErrorCode.NOT_FOUND, f"profile 不在宿主目录：{profile}")
        if agent_id in self._creating_agents or agent_id in self._agent_sessions:
            raise AcpError(ErrorCode.CONFLICT, f"agent_id 已有活动 session：{agent_id}")
        self._creating_agents.add(agent_id)
        params = {
            "profile": profile,
            "agent_id": agent_id,
            "mcpServers": [
                {
                    "name": "alpaca_agent_hub",
                    "transport": "unix",
                    "socket": self.config.mcp_socket,
                    "agent_id": agent_id,
                    "role": "worker",
                }
            ],
        }
        try:
            result = await self._request("session/new", params, wait_s=self.config.session_open_timeout_s)
        except AcpError as exc:
            raise AcpError(
                ErrorCode.UNAVAILABLE,
                f"宿主拒绝创建 worker session：{exc.message}",
                details=exc.details,
            ) from exc
        finally:
            self._creating_agents.discard(agent_id)
        session_id = result.get("sessionId") or result.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise AcpError(ErrorCode.UNAVAILABLE, "宿主返回的 session/new 缺少 sessionId")
        raw_caps = result.get("capabilities") or (result.get("_meta") or {}).get("capabilities") or []
        capabilities = tuple(str(item) for item in raw_caps if isinstance(item, str))
        record = WorkerSessionRecord(
            session_id=session_id,
            agent_id=agent_id,
            profile=profile,
            state=SessionState.READY,
            capabilities=capabilities,
            created_at=utc_now_ts(),
        )
        self._sessions[session_id] = record
        self._agent_sessions[agent_id] = session_id
        self._emit(
            layer="acp",
            kind="acp.session_new",
            actor="hub",
            target=session_id,
            direction="out",
            method="session/new",
            args={
                "profile": profile,
                "agent_id": agent_id,
                "session_id": session_id,
                "capabilities": list(capabilities),
                "mcp_servers": ["alpaca_agent_hub"],
            },
        )
        return SessionHandle(session_id=session_id, agent_id=agent_id, capabilities=capabilities)

    async def prompt(
        self,
        session: str,
        text: str,
        meta: RequestMeta,
        task_id: int | None = None,
        timeout_s: int | None = None,
    ) -> PromptTicket:
        """向 worker session 提交一个轮次并立即返回票据。"""
        self._require_ready()
        self._validate_meta(meta)
        if not isinstance(text, str) or not text:
            raise AcpError(ErrorCode.INVALID_ARGUMENT, "prompt 正文不能为空")
        if utf8_size(text) > self.config.prompt_text_max:
            raise AcpError(ErrorCode.INVALID_ARGUMENT, "prompt 正文超过上限")
        if task_id is not None and (isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0):
            raise AcpError(ErrorCode.INVALID_ARGUMENT, "task_id 必须是正整数")
        if timeout_s is not None and (
            isinstance(timeout_s, bool) or not isinstance(timeout_s, int) or not (1 <= timeout_s <= 86400)
        ):
            raise AcpError(ErrorCode.INVALID_ARGUMENT, "timeout_s 必须在 1..86400")
        record = self._sessions.get(session)
        if record is None:
            raise AcpError(ErrorCode.NOT_FOUND, "worker session 不存在")
        if record.state in {SessionState.CLOSED, SessionState.LOST}:
            raise AcpError(ErrorCode.NOT_FOUND, "worker session 已关闭或丢失")
        if record.state is SessionState.CREATING:
            raise AcpError(ErrorCode.UNAVAILABLE, "worker session 正在创建")
        if record.state is SessionState.CLOSING:
            raise AcpError(ErrorCode.CONFLICT, "worker session 正在关闭")
        if record.state is SessionState.BUSY or record.current_round is not None:
            raise AcpError(ErrorCode.CONFLICT, "worker session 已有在飞轮次")
        started_at = utc_now_ts()
        effective_timeout = timeout_s or self.config.turn_timeout_s
        deadline_at = add_seconds_ts(started_at, effective_timeout)
        attempts = 0
        if task_id is not None:
            attempts = self._round_attempts.get(task_id, 0) + 1
            self._round_attempts[task_id] = attempts
        millis = int(time.time() * 1000)
        round_id = f"r-{task_id if task_id is not None else 'none'}-{attempts}-{millis}"
        request_id = self._next_request_id()
        assert self._loop is not None
        future: asyncio.Future[RoundOutcome | None] = self._loop.create_future()
        round_record = RoundRecord(
            round_id=round_id,
            task_id=task_id,
            session_id=session,
            trace_id=meta.trace_id,
            request_id=request_id,
            submitted_at=started_at,
            deadline_at=deadline_at,
            finished=future,
            text_hash=sha256_text(text),
            text_len=utf8_size(text),
        )
        record.current_round = round_record
        record.state = SessionState.BUSY
        self._rounds_by_request[request_id] = round_record
        self._rounds_by_id[round_id] = round_record
        frame = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "session/prompt",
            "params": {
                "sessionId": session,
                "prompt": [{"type": "text", "text": text}],
                "_meta": {
                    "taskId": task_id,
                    "roundId": round_id,
                    "traceId": meta.trace_id,
                },
            },
        }
        try:
            await asyncio.wait_for(self._write_frame(frame), timeout=self.config.prompt_submit_timeout_s)
        except (TimeoutError, OSError, AcpError) as exc:
            record.current_round = None
            record.state = SessionState.READY
            self._rounds_by_request.pop(request_id, None)
            self._rounds_by_id.pop(round_id, None)
            if not future.done():
                future.set_result(None)
            raise AcpError(ErrorCode.UNAVAILABLE, "提交 session/prompt 失败") from exc
        self._emit(
            layer="acp",
            kind="acp.prompt.submit",
            actor="hub",
            target=session,
            direction="out",
            method="session/prompt",
            task_id=task_id,
            trace_id=meta.trace_id,
            args={
                "round_id": round_id,
                "task_id": task_id,
                "session_id": session,
                "text_hash": round_record.text_hash,
                "text_len": round_record.text_len,
                "timeout_s": effective_timeout,
            },
        )
        return PromptTicket(
            round_id=round_id,
            task_id=task_id,
            session_id=session,
            started_at=started_at,
            deadline_at=deadline_at,
        )

    async def cancel(self, session: str, reason: str, meta: RequestMeta) -> Ack:
        """取消 worker session 当前轮次。"""
        try:
            self._require_ready()
            self._validate_meta(meta)
            if not isinstance(reason, str) or not reason or utf8_size(reason) > 512:
                raise AcpError(ErrorCode.INVALID_ARGUMENT, "reason 必须是 1..512 字节")
        except AcpError as exc:
            return Ack(ok=False, error=exc.envelope)
        record = self._sessions.get(session)
        if record is None:
            return Ack(ok=False, error=ErrorEnvelope(ErrorCode.NOT_FOUND, "worker session 不存在"))
        if record.state in {SessionState.CLOSED, SessionState.LOST}:
            return Ack(ok=True)
        current = record.current_round
        if current is None:
            return Ack(ok=True)
        current.cancel_requested = True
        try:
            await self._notify("session/cancel", {"sessionId": session})
        except AcpError as exc:
            current.cancel_requested = False
            return Ack(ok=False, error=exc.envelope)
        self._emit(
            layer="acp",
            kind="acp.cancel",
            actor="hub",
            target=session,
            direction="out",
            method="session/cancel",
            task_id=current.task_id,
            trace_id=meta.trace_id,
            args={"session_id": session, "task_id": current.task_id, "reason": reason, "inflight": True},
        )
        try:
            await asyncio.wait_for(asyncio.shield(current.finished), timeout=self.config.cancel_wait_s)
        except TimeoutError:
            _LOG.info("取消后等待轮次收尾超时：session=%s", session)
        return Ack(ok=True)

    async def close(self, session: str, reason: str, meta: RequestMeta) -> Ack:
        """关闭 worker session 并清理本地资源；不停止 runtime。"""
        try:
            if not self._started or self._host_lost:
                raise AcpError(ErrorCode.UNAVAILABLE, "ACP 客户端不可用")
            self._validate_meta(meta)
            if not isinstance(reason, str) or not reason or utf8_size(reason) > 512:
                raise AcpError(ErrorCode.INVALID_ARGUMENT, "reason 必须是 1..512 字节")
        except AcpError as exc:
            return Ack(ok=False, error=exc.envelope)
        record = self._sessions.get(session)
        if record is None:
            return Ack(ok=False, error=ErrorEnvelope(ErrorCode.NOT_FOUND, "worker session 不存在"))
        if record.state is SessionState.CLOSED:
            return Ack(ok=True)
        if record.state is SessionState.LOST:
            return Ack(ok=True)
        record.state = SessionState.CLOSING
        cleaned_questions = 0
        current = record.current_round
        if current is not None:
            current.cancel_requested = True
            with contextlib.suppress(AcpError):
                await self._notify("session/cancel", {"sessionId": session})
            self._remove_round(current)
            record.current_round = None
            if not current.finished.done():
                current.finished.set_result(None)
        for question in self._questions.values():
            if question.session_id == session and question.state is QuestionState.OPEN:
                question.state = QuestionState.SESSION_CLOSED
                cleaned_questions += 1
                handle = self._question_handles.pop(question.question_id, None)
                if handle is not None:
                    handle.cancel()
        record.allow_always.clear()
        sent_close = False
        if self.capabilities.session_close and not self._host_lost:
            sent_close = True
            try:
                await self._request("session/close", {"sessionId": session}, wait_s=self.config.close_wait_s)
            except AcpError as exc:
                _LOG.info("session/close 未成功：session=%s 错误=%s", session, exc.code.value)
        record.state = SessionState.CLOSED
        record.closed_at = utc_now_ts()
        self._agent_sessions.pop(record.agent_id, None)
        if self.config.session_tombstone_s > 0 and self._loop is not None:
            handle = self._loop.call_later(self.config.session_tombstone_s, self._purge_tombstone, session)
            self._tombstone_handles.add(handle)
        self._emit(
            layer="acp",
            kind="acp.close",
            actor="hub",
            target=session,
            direction="out",
            method="session/close",
            args={
                "session_id": session,
                "reason": reason,
                "cleaned_questions": cleaned_questions,
                "sent_close_frame": sent_close,
            },
        )
        return Ack(ok=True)

    async def resolve(
        self,
        question_id: str,
        decision: PermissionDecision,
        text: str,
        source: DecisionSource,
        meta: RequestMeta,
    ) -> Ack:
        """回答一条待决策并写回宿主。"""
        try:
            self._require_ready()
            self._validate_meta(meta)
            if meta.actor != "lead":
                raise AcpError(ErrorCode.DENIED, "只有 lead 可以回答待决策")
            if source not in {DecisionSource.LEAD, DecisionSource.USER}:
                raise AcpError(ErrorCode.INVALID_ARGUMENT, "source 只接受 lead 或 user")
            if not isinstance(decision, PermissionDecision):
                try:
                    decision = PermissionDecision(decision)
                except ValueError as exc:
                    raise AcpError(ErrorCode.INVALID_ARGUMENT, "decision 非法") from exc
            if not isinstance(text, str) or utf8_size(text) > 4096:
                raise AcpError(ErrorCode.INVALID_ARGUMENT, "text 超过 4 KiB")
        except AcpError as exc:
            return Ack(ok=False, error=exc.envelope)
        record = self._questions.get(question_id)
        if record is None:
            return Ack(ok=False, error=ErrorEnvelope(ErrorCode.NOT_FOUND, "问题不存在"))
        if record.state is not QuestionState.OPEN:
            return Ack(ok=False, error=ErrorEnvelope(ErrorCode.CONFLICT, "问题已答、已超时或已作废"))
        if record.kind is QuestionKind.ELICITATION and decision is PermissionDecision.ALLOW_ALWAYS:
            return Ack(ok=False, error=ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "elicitation 不接受 allow_always"))
        if (
            record.kind is QuestionKind.PERMISSION
            and decision is not PermissionDecision.REJECT
            and decision is not PermissionDecision.ALLOW_ALWAYS
            and decision not in record.option_by_decision
        ):
            return Ack(ok=False, error=ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "decision 不在允许选项内"))
        result = self._decision_result(record, decision, text)
        try:
            await self._respond(record.host_request_id, result)
        except AcpError as exc:
            record.last_error = exc.envelope
            return Ack(ok=False, error=exc.envelope)
        record.state = QuestionState.ANSWERED
        record.answered_at = utc_now_ts()
        record.decision = decision
        record.decision_source = source
        record.text_hash = sha256_text(text)
        record.text_len = utf8_size(text)
        handle = self._question_handles.pop(question_id, None)
        if handle is not None:
            handle.cancel()
        if (
            record.kind is QuestionKind.PERMISSION
            and decision is PermissionDecision.ALLOW_ALWAYS
            and record.permission is not None
        ):
            session = self._sessions.get(record.session_id)
            if session is not None and len(session.allow_always) < self.permissions.allow_always_max:
                session.allow_always.add(self._permission_key(record.permission))
        self._emit_decision(record, decision, source, text)
        return Ack(ok=True)

    def pending(self, task_id: int | None = None) -> PendingPage:
        """列出仍处于 OPEN 的待决策。"""
        questions: list[PendingQuestion] = []
        for record in self._questions.values():
            if record.state is not QuestionState.OPEN:
                continue
            if task_id is not None and record.task_id != task_id:
                continue
            questions.append(
                PendingQuestion(
                    kind=record.kind,
                    permission=record.permission,
                    elicitation=record.elicitation,
                    remaining_s=remaining_seconds(record.expires_at),
                )
            )
        questions.sort(key=lambda item: (item.permission or item.elicitation).expires_at)  # type: ignore[union-attr]
        return PendingPage(questions=tuple(questions))

    async def notify_lead(self, notice: LeadNotice, meta: RequestMeta) -> LeadDelivery:
        """只对宿主提供的已有 lead session 注入一条状态变化。"""
        try:
            self._require_ready()
            self._validate_meta(meta)
            if not isinstance(notice, LeadNotice):
                raise AcpError(ErrorCode.INVALID_ARGUMENT, "notice 类型非法")
            if not isinstance(notice.user_task_id, int) or notice.user_task_id <= 0:
                raise AcpError(ErrorCode.INVALID_ARGUMENT, "user_task_id 非法")
            if not isinstance(notice.task_id, int) or notice.task_id <= 0:
                raise AcpError(ErrorCode.INVALID_ARGUMENT, "task_id 非法")
            if not isinstance(notice.kind, LeadTriggerKind):
                notice = LeadNotice(
                    user_task_id=notice.user_task_id,
                    task_id=notice.task_id,
                    kind=LeadTriggerKind(notice.kind),
                    task_state=notice.task_state,
                    request=notice.request,
                    result=notice.result,
                    reason=notice.reason,
                    at=notice.at,
                )
            if not isinstance(notice.request, str):
                raise AcpError(ErrorCode.INVALID_ARGUMENT, "notice.request 非法")
            now = utc_now_ts()
        except (AcpError, ValueError) as exc:
            if isinstance(exc, AcpError):
                raise
            raise AcpError(ErrorCode.INVALID_ARGUMENT, str(exc)) from exc
        if self._lead is None or self._lead.state is LeadSessionState.UNAVAILABLE:
            delivery = LeadDelivery(
                status="unavailable",
                session_id=None,
                error=ErrorEnvelope(ErrorCode.UNAVAILABLE, "lead session 不可用"),
                at=now,
            )
            self._emit_lead_inject(notice, delivery, meta)
            return delivery
        if self._lead.in_flight is not None or self._lead.state is LeadSessionState.BUSY:
            delivery = LeadDelivery(
                status="conflict",
                session_id=self._lead.session_id,
                error=ErrorEnvelope(ErrorCode.CONFLICT, "lead session 正忙"),
                at=now,
            )
            self._emit_lead_inject(notice, delivery, meta)
            return delivery
        text = self.render_lead_notice(notice)
        request_id = self._next_request_id()
        record = LeadPromptRecord(
            session_id=self._lead.session_id,
            request_id=request_id,
            user_task_id=notice.user_task_id,
            task_id=notice.task_id,
            kind=notice.kind,
            trace_id=meta.trace_id,
            submitted_at=now,
            text_hash=sha256_text(text),
            text_len=utf8_size(text),
        )
        frame = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "session/prompt",
            "params": {
                "sessionId": self._lead.session_id,
                "prompt": [{"type": "text", "text": text}],
                "_meta": {
                    "userTaskId": notice.user_task_id,
                    "taskId": notice.task_id,
                    "kind": notice.kind.value,
                    "leadTrigger": True,
                },
            },
        }
        try:
            await self._write_frame(frame)
        except AcpError as exc:
            delivery = LeadDelivery(
                status="unavailable",
                session_id=None,
                error=ErrorEnvelope(ErrorCode.UNAVAILABLE, exc.message),
                at=now,
            )
            self._emit_lead_inject(notice, delivery, meta)
            return delivery
        self._lead.in_flight = record
        self._lead.state = LeadSessionState.BUSY
        delivery = LeadDelivery(status="delivered", session_id=self._lead.session_id, at=now)
        self._emit_lead_inject(notice, delivery, meta)
        return delivery

    def on_permission(self, session: str, ask: PermissionAsk) -> PermissionDecision | None:
        """权限规则回调：返回直接决定，或 None 表示升级。"""
        callback = self._callbacks.on_permission
        if callback is not None:
            try:
                decision = callback(session, ask)
            except Exception:
                _LOG.exception("on_permission 回调异常，按升级处理")
                return None
            if decision is None:
                return None
            if decision in ask.options:
                return decision
            _LOG.warning("on_permission 返回了不在选项内的决定：%s", decision)
            return None
        tier = classify_permission(self.permissions, ask)
        return decision_for_rule(tier, ask)

    # ------------------------------------------------------------------
    # 入站帧
    # ------------------------------------------------------------------
    async def _reader_loop(self) -> None:
        assert self._loop is not None
        reason = "host_closed"
        try:
            while True:
                frame = await self._host.receive()
                if frame is None:
                    break
                await self._dispatch_frame(frame)
        except asyncio.CancelledError:
            raise
        except AcpError as exc:
            reason = exc.code.value
            _LOG.warning("宿主连接读取失败：%s", exc.message)
        except Exception:
            reason = "reader_error"
            _LOG.exception("ACP reader 异常")
        finally:
            if not self._closing:
                await self._handle_host_lost(reason)

    async def _dispatch_frame(self, frame: dict[str, Any]) -> None:
        if frame.get("jsonrpc") != "2.0":
            self._bad_frame("missing_jsonrpc", 0)
            return
        method = frame.get("method")
        request_id = frame.get("id")
        if method is not None:
            if not isinstance(method, str) or not method:
                self._bad_frame("invalid_method", 0)
                return
            if request_id is None:
                await self._handle_notification(method, frame.get("params") or {})
            else:
                await self._handle_host_request(request_id, method, frame.get("params") or {})
            return
        if "id" not in frame or not isinstance(request_id, int):
            self._bad_frame("invalid_response_id", 0)
            return
        if request_id in self._pending_requests:
            future = self._pending_requests.pop(request_id)
            if future.done():
                return
            if "error" in frame and frame["error"] is not None:
                future.set_exception(self._rpc_error(frame["error"]))
            else:
                result = frame.get("result")
                future.set_result(result if isinstance(result, dict) else {})
            return
        if request_id in self._rounds_by_request:
            self._handle_round_response(frame)
            return
        if (
            self._lead is not None
            and self._lead.in_flight is not None
            and self._lead.in_flight.request_id == request_id
        ):
            self._handle_lead_response(frame)
            return
        self._bad_frame("unknown_response_id", 0)

    async def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        if method == "session/update":
            session_id = params.get("sessionId") or params.get("session_id")
            record = self._sessions.get(session_id) if isinstance(session_id, str) else None
            if record is not None and record.current_round is not None:
                current = record.current_round
                current.update_count += 1
                update = params.get("update") or {}
                update_kind = update.get("sessionUpdate") if isinstance(update, dict) else None
                if isinstance(update_kind, str) and update_kind.startswith("tool_call"):
                    current.tool_call_count += 1
            return
        if method in {"session/closed", "session/lost", "hub/session_closed"}:
            session_id = params.get("sessionId") or params.get("session_id")
            reason = params.get("reason") or "host_reported_closed"
            if isinstance(session_id, str):
                self._mark_session_lost(session_id, str(reason))
            return
        if method in {"elicitation/complete", "session/cancel"}:
            return
        _LOG.debug("忽略未知 ACP 通知：%s", method)

    async def _handle_host_request(self, request_id: Any, method: str, params: dict[str, Any]) -> None:
        if method == "session/request_permission":
            await self._handle_permission_request(request_id, params)
            return
        if method == "elicitation/create":
            await self._handle_elicitation_request(request_id, params)
            return
        await self._respond_error(request_id, -32601, f"method not found: {method}")

    async def _handle_permission_request(self, request_id: Any, params: dict[str, Any]) -> None:
        session_id = params.get("sessionId") or params.get("session_id")
        record = self._sessions.get(session_id) if isinstance(session_id, str) else None
        if record is None or record.state is not SessionState.BUSY or record.current_round is None:
            await self._respond(request_id, {"outcome": {"outcome": "cancelled"}})
            return
        round_record = record.current_round
        if round_record.task_id is None:
            await self._respond(request_id, {"outcome": {"outcome": "cancelled"}})
            return
        tool_call = params.get("toolCall") or {}
        raw_options = params.get("options") or []
        option_map: dict[PermissionDecision, str] = {}
        decisions: list[PermissionDecision] = []
        for option in raw_options[:8]:
            if not isinstance(option, dict):
                continue
            option_id = option.get("optionId") or option.get("option_id")
            kind = option.get("kind")
            if not isinstance(option_id, str) or not isinstance(kind, str):
                continue
            if kind == "allow_once":
                decision = PermissionDecision.ALLOW_ONCE
            elif kind == "allow_always":
                decision = PermissionDecision.ALLOW_ALWAYS
            elif kind.startswith("reject"):
                decision = PermissionDecision.REJECT
            else:
                continue
            if decision not in option_map:
                option_map[decision] = option_id
                decisions.append(decision)
        if PermissionDecision.REJECT not in decisions:
            decisions.append(PermissionDecision.REJECT)
        paths = self._extract_paths(tool_call)
        command = self._extract_command(tool_call)
        tool = tool_call.get("name") or tool_call.get("title") or "unknown"
        question_id = self._next_question_id()
        expires_at = utc_after_seconds(self.permissions.timeout_s)
        ask = PermissionAsk(
            question_id=question_id,
            task_id=round_record.task_id,
            agent_id=record.agent_id,
            tool=self._clean_text(str(tool), 128),
            command=(self._clean_text(command, 2048) if command else None),
            paths=paths,
            options=tuple(decisions),
            expires_at=expires_at,
        )
        tier = classify_permission(self.permissions, ask)
        direct = self._direct_permission_decision(record, ask, tier)
        if direct is not None:
            await self._respond_permission(request_id, record, option_map, direct)
            self._emit_decision_only(
                task_id=ask.task_id,
                question_id=None,
                kind=QuestionKind.PERMISSION,
                tier=tier.value,
                decision=direct,
                source=DecisionSource.RULE,
                text="",
                remaining_s=self.permissions.timeout_s,
                session_id=record.agent_id,
            )
            return
        if self._pending_count(session_id) >= self.permissions.pending_max:
            await self._respond_permission(request_id, record, option_map, PermissionDecision.REJECT)
            self._emit_decision_only(
                task_id=ask.task_id,
                question_id=None,
                kind=QuestionKind.PERMISSION,
                tier=tier.value,
                decision=PermissionDecision.REJECT,
                source=DecisionSource.RULE,
                text="",
                remaining_s=self.permissions.timeout_s,
                session_id=record.agent_id,
                overflow=True,
            )
            return
        pending = PendingQuestionRecord(
            question_id=question_id,
            kind=QuestionKind.PERMISSION,
            session_id=session_id,
            agent_id=record.agent_id,
            task_id=round_record.task_id,
            trace_id=round_record.trace_id,
            tier=tier,
            host_request_id=int(request_id) if isinstance(request_id, int) else 0,
            permission=ask,
            option_by_decision=option_map,
            created_at=utc_now_ts(),
            expires_at=expires_at,
        )
        self._register_question(pending)
        self._notify_track_question(ask, pending)
        _LOG.info(
            "权限请求升级：question=%s task=%s tier=%s",
            pending.question_id,
            pending.task_id,
            tier.value,
        )

    async def _handle_elicitation_request(self, request_id: Any, params: dict[str, Any]) -> None:
        session_id = params.get("sessionId") or params.get("session_id")
        record = self._sessions.get(session_id) if isinstance(session_id, str) else None
        if record is None or record.state is not SessionState.BUSY or record.current_round is None:
            await self._respond(request_id, {"action": "decline"})
            return
        round_record = record.current_round
        if round_record.task_id is None:
            await self._respond(request_id, {"action": "decline"})
            return
        message = params.get("message") or ""
        schema = params.get("requestedSchema") or params.get("requested_schema") or {}
        if not isinstance(message, str):
            message = str(message)
        clean_message = self._clean_text(message, 2048)
        schema_dict = schema if isinstance(schema, dict) else {}
        if utf8_size(canonical_json(schema_dict)) > 8 * 1024:
            await self._respond(request_id, {"action": "decline"})
            return
        if self._pending_count(session_id) >= self.permissions.pending_max:
            await self._respond(request_id, {"action": "decline"})
            self._emit_decision_only(
                task_id=round_record.task_id,
                question_id=None,
                kind=QuestionKind.ELICITATION,
                tier=PermissionTier.USER_DECISION.value,
                decision=PermissionDecision.REJECT,
                source=DecisionSource.RULE,
                text="",
                remaining_s=self.permissions.timeout_s,
                session_id=record.agent_id,
                overflow=True,
            )
            return
        question_id = self._next_question_id()
        expires_at = utc_after_seconds(self.permissions.timeout_s)
        ask = ElicitationAsk(
            question_id=question_id,
            task_id=round_record.task_id,
            agent_id=record.agent_id,
            message=clean_message,
            schema=schema_dict,
            expires_at=expires_at,
        )
        pending = PendingQuestionRecord(
            question_id=question_id,
            kind=QuestionKind.ELICITATION,
            session_id=session_id,
            agent_id=record.agent_id,
            task_id=round_record.task_id,
            trace_id=round_record.trace_id,
            tier=PermissionTier.USER_DECISION,
            host_request_id=int(request_id) if isinstance(request_id, int) else 0,
            elicitation=ask,
            created_at=utc_now_ts(),
            expires_at=expires_at,
        )
        self._register_question(pending)
        self._notify_track_question(ask, pending)

    # ------------------------------------------------------------------
    # 待决策与权限辅助
    # ------------------------------------------------------------------
    def _register_question(self, pending: PendingQuestionRecord) -> None:
        self._questions[pending.question_id] = pending
        if self._loop is not None:
            handle = self._loop.call_later(self.permissions.timeout_s, self._on_question_timeout, pending.question_id)
            self._question_handles[pending.question_id] = handle

    def _pending_count(self, session_id: str) -> int:
        return sum(
            1 for item in self._questions.values() if item.session_id == session_id and item.state is QuestionState.OPEN
        )

    def _notify_track_question(self, ask: PermissionAsk | ElicitationAsk, pending: PendingQuestionRecord) -> None:
        callback = self._callbacks.track_question
        if callback is None:
            return
        try:
            callback(ask, pending.task_id, pending.agent_id, pending.session_id, pending.trace_id)
        except Exception:
            _LOG.exception("track_question 回调异常")

    def _direct_permission_decision(
        self, record: WorkerSessionRecord, ask: PermissionAsk, tier: PermissionTier
    ) -> PermissionDecision | None:
        if tier is PermissionTier.RULE_DENY:
            return PermissionDecision.REJECT
        key = self._permission_key(ask)
        if key in record.allow_always:
            return PermissionDecision.ALLOW_ONCE
        decision = self.on_permission(record.session_id, ask)
        if decision is not None and decision in ask.options:
            return decision
        if decision is not None:
            return None
        if tier is PermissionTier.RULE_DENY:
            return PermissionDecision.REJECT
        if tier is PermissionTier.RULE_ALLOW:
            return decision_for_rule(tier, ask)
        return None

    @staticmethod
    def _permission_key(ask: PermissionAsk) -> str:
        return f"{ask.tool}|{ask.command or ''}|{'|'.join(ask.paths)}"

    @staticmethod
    def _clean_text(value: str, limit: int) -> str:
        cleaned = "".join(char if (char in "\n\t" or ord(char) >= 32) else " " for char in value)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        encoded = cleaned.encode("utf-8")
        if len(encoded) <= limit:
            return cleaned
        return encoded[:limit].decode("utf-8", errors="ignore")

    def _extract_command(self, tool_call: dict[str, Any]) -> str | None:
        raw_input = tool_call.get("rawInput") or tool_call.get("raw_input")
        if isinstance(raw_input, dict):
            for key in ("command", "cmd", "shell"):
                value = raw_input.get(key)
                if isinstance(value, str) and value:
                    return value
        if isinstance(raw_input, str) and raw_input:
            return raw_input
        return None

    def _extract_paths(self, tool_call: dict[str, Any]) -> tuple[str, ...]:
        values: list[str] = []
        raw_input = tool_call.get("rawInput") or tool_call.get("raw_input")
        if isinstance(raw_input, dict):
            for key in ("path", "paths", "file", "files", "cwd"):
                value = raw_input.get(key)
                if isinstance(value, str):
                    values.append(value)
                elif isinstance(value, list):
                    values.extend(item for item in value if isinstance(item, str))
        locations = tool_call.get("locations") or []
        if isinstance(locations, list):
            for location in locations:
                if isinstance(location, dict):
                    path = location.get("path")
                    if isinstance(path, str):
                        values.append(path)
        result: list[str] = []
        seen: set[str] = set()
        for value in values:
            cleaned = self._clean_text(value, 512)
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
            if len(result) >= 16:
                break
        return tuple(result)

    async def _respond_permission(
        self,
        request_id: Any,
        record: WorkerSessionRecord,
        option_map: dict[PermissionDecision, str],
        decision: PermissionDecision,
    ) -> None:
        result = self._permission_response(option_map, decision)
        await self._respond(request_id, result)

    @staticmethod
    def _permission_response(option_map: dict[PermissionDecision, str], decision: PermissionDecision) -> dict[str, Any]:
        if decision is PermissionDecision.REJECT:
            option_id = option_map.get(PermissionDecision.REJECT)
            if option_id:
                return {"outcome": {"outcome": "selected", "optionId": option_id}}
            return {"outcome": {"outcome": "cancelled"}}
        if decision is PermissionDecision.ALLOW_ALWAYS and PermissionDecision.ALLOW_ALWAYS not in option_map:
            decision = PermissionDecision.ALLOW_ONCE
        option_id = option_map.get(decision)
        if not option_id:
            return {"outcome": {"outcome": "cancelled"}}
        return {"outcome": {"outcome": "selected", "optionId": option_id}}

    def _decision_result(
        self, record: PendingQuestionRecord, decision: PermissionDecision, text: str
    ) -> dict[str, Any]:
        if record.kind is QuestionKind.PERMISSION:
            return self._permission_response(record.option_by_decision, decision)
        if decision is PermissionDecision.REJECT:
            return {"action": "decline"}
        content: dict[str, Any]
        try:
            parsed = json.loads(text)
            content = parsed if isinstance(parsed, dict) else {"text": text}
        except json.JSONDecodeError:
            content = {"text": text}
        return {"action": "accept", "content": content}

    def _on_question_timeout(self, question_id: str) -> None:
        record = self._questions.get(question_id)
        if record is None or record.state is not QuestionState.OPEN:
            return
        record.state = QuestionState.TIMED_OUT
        record.decision = PermissionDecision.REJECT
        record.decision_source = DecisionSource.TIMEOUT
        record.answered_at = utc_now_ts()
        self._question_handles.pop(question_id, None)
        result = (
            self._permission_response(record.option_by_decision, PermissionDecision.REJECT)
            if record.kind is QuestionKind.PERMISSION
            else {"action": "decline"}
        )
        if self._loop is not None:
            self._loop.create_task(self._timeout_side_effects(record, result))

    async def _timeout_side_effects(self, record: PendingQuestionRecord, result: dict[str, Any]) -> None:
        try:
            await self._respond(record.host_request_id, result)
        except AcpError:
            _LOG.info("回填超时拒绝失败：question=%s", record.question_id)
        session = self._sessions.get(record.session_id)
        if session is not None and session.current_round is not None:
            session.current_round.cancel_requested = True
        try:
            await self._notify("session/cancel", {"sessionId": record.session_id})
        except AcpError:
            _LOG.info("超时取消 worker 轮次失败：session=%s", record.session_id)
        callback = self._callbacks.on_permission_timeout
        if callback is not None:
            try:
                callback(record.question_id)
            except Exception:
                _LOG.exception("on_permission_timeout 回调异常")
        self._emit_decision(record, PermissionDecision.REJECT, DecisionSource.TIMEOUT, "")

    def _remove_question_for_session(self, session_id: str, state: QuestionState) -> int:
        count = 0
        for question in self._questions.values():
            if question.session_id == session_id and question.state is QuestionState.OPEN:
                question.state = state
                count += 1
                handle = self._question_handles.pop(question.question_id, None)
                if handle is not None:
                    handle.cancel()
        return count

    # ------------------------------------------------------------------
    # 轮次与 lead 响应
    # ------------------------------------------------------------------
    def _handle_round_response(self, frame: dict[str, Any]) -> None:
        request_id = frame.get("id")
        if not isinstance(request_id, int):
            return
        round_record = self._rounds_by_request.pop(request_id, None)
        if round_record is None:
            return
        self._rounds_by_id.pop(round_record.round_id, None)
        session = self._sessions.get(round_record.session_id)
        if session is not None and session.current_round is round_record:
            session.current_round = None
            if session.state is SessionState.BUSY:
                session.state = SessionState.READY
        outcome = self._round_outcome(round_record, frame)
        if not round_record.finished.done():
            round_record.finished.set_result(outcome)
        self._emit(
            layer="acp",
            kind="acp.prompt",
            actor="hub",
            target=round_record.session_id,
            direction="in",
            method="session/prompt",
            task_id=round_record.task_id,
            trace_id=round_record.trace_id,
            args={
                "round_id": round_record.round_id,
                "task_id": round_record.task_id,
                "session_id": round_record.session_id,
                "stop_reason": outcome.stop_reason.value,
                "update_count": round_record.update_count,
                "tool_call_count": round_record.tool_call_count,
            },
            result="ok" if outcome.stop_reason is not StopReason.ERROR else "error:internal",
        )
        if round_record.task_id is not None:
            self._call_round_finished(round_record.task_id, outcome)
        self._processed_round_ids.add(round_record.round_id)

    def _round_outcome(self, round_record: RoundRecord, frame: dict[str, Any]) -> RoundOutcome:
        error = frame.get("error")
        if error is not None:
            mapped = self._rpc_error(error)
            return RoundOutcome(
                task_id=round_record.task_id or 0,
                stop_reason=StopReason.ERROR,
                error=mapped.envelope,
                round_id=round_record.round_id,
                session_id=round_record.session_id,
                trace_id=round_record.trace_id,
                finished_at=utc_now_ts(),
            )
        result = frame.get("result")
        raw = result.get("stopReason") if isinstance(result, dict) else None
        stop_reason, error_envelope = self.map_stop_reason(raw)
        return RoundOutcome(
            task_id=round_record.task_id or 0,
            stop_reason=stop_reason,
            error=error_envelope,
            round_id=round_record.round_id,
            session_id=round_record.session_id,
            trace_id=round_record.trace_id,
            finished_at=utc_now_ts(),
        )

    @staticmethod
    def map_stop_reason(raw: object) -> tuple[StopReason, ErrorEnvelope | None]:
        """把宿主 stopReason 归一成 StopReason。"""
        if raw == "end_turn":
            return StopReason.END_TURN, None
        if raw == "max_tokens":
            return StopReason.MAX_TOKENS, None
        if raw == "max_turn_requests" or raw == "max_turns":
            return StopReason.MAX_TURNS, None
        if raw == "cancelled":
            return StopReason.CANCELLED, None
        if raw == "refusal":
            return StopReason.ERROR, ErrorEnvelope(ErrorCode.DENIED, "worker 拒绝继续", {"reason": "refusal"})
        return StopReason.ERROR, ErrorEnvelope(
            ErrorCode.INTERNAL, f"未知 stopReason：{raw!r}", {"reason": "unknown_stop_reason"}
        )

    def _call_round_finished(self, task_id: int, outcome: RoundOutcome) -> None:
        callback = self._callbacks.on_round_finished
        if callback is None:
            return
        try:
            callback(task_id, outcome)
        except Exception:
            _LOG.exception("on_round_finished 回调异常：task=%s", task_id)

    def _handle_lead_response(self, frame: dict[str, Any]) -> None:
        assert self._lead is not None
        record = self._lead.in_flight
        if record is None:
            return
        self._lead.in_flight = None
        if self._lead.state is LeadSessionState.BUSY:
            self._lead.state = LeadSessionState.READY
        if frame.get("error") is not None:
            _LOG.warning("lead 注入轮次以错误结束：task=%s", record.task_id)
        else:
            result = frame.get("result")
            _LOG.debug("lead 注入轮次结束：task=%s result=%s", record.task_id, result)

    # ------------------------------------------------------------------
    # 会话丢失与宿主断开
    # ------------------------------------------------------------------
    def _mark_session_lost(self, session_id: str, reason: str) -> None:
        record = self._sessions.get(session_id)
        if record is None or record.state in {SessionState.CLOSED, SessionState.LOST, SessionState.CLOSING}:
            return
        record.state = SessionState.LOST
        record.closed_at = utc_now_ts()
        current = record.current_round
        if current is not None:
            self._remove_round(current)
            record.current_round = None
            if not current.finished.done():
                current.finished.set_result(None)
        cleaned = self._remove_question_for_session(session_id, QuestionState.SESSION_CLOSED)
        record.allow_always.clear()
        self._agent_sessions.pop(record.agent_id, None)
        self._emit(
            layer="acp",
            kind="acp.session_closed",
            actor=record.agent_id,
            target="hub",
            direction="in",
            method="session/closed",
            args={
                "agent_id": record.agent_id,
                "session_id": session_id,
                "reason": reason,
                "cleaned_questions": cleaned,
            },
        )
        callback = self._callbacks.on_session_closed
        if callback is not None:
            try:
                callback(record.agent_id, session_id, reason)
            except Exception:
                _LOG.exception("on_session_closed 回调异常：agent=%s", record.agent_id)

    async def _handle_host_lost(self, reason: str) -> None:
        if self._host_lost:
            return
        self._host_lost = True
        if self._lead is not None:
            self._lead.state = LeadSessionState.UNAVAILABLE
        active = [
            session_id
            for session_id, record in self._sessions.items()
            if record.state in {SessionState.READY, SessionState.BUSY, SessionState.CREATING}
        ]
        for session_id in active:
            self._mark_session_lost(session_id, reason)
        for future in self._pending_requests.values():
            if not future.done():
                future.set_exception(AcpError(ErrorCode.UNAVAILABLE, "宿主连接已断开"))
        self._pending_requests.clear()
        self._emit(
            layer="acp",
            kind="acp.host_lost",
            actor="host",
            target="hub",
            direction="in",
            method="host/connection",
            result="error:unavailable",
            args={"affected_sessions": len(active), "reason": reason},
        )

    # ------------------------------------------------------------------
    # 帧写入与请求配对
    # ------------------------------------------------------------------
    def _require_ready(self) -> None:
        if not self._started or self._closing or self._host_lost:
            raise AcpError(ErrorCode.UNAVAILABLE, "ACP 客户端不可用")

    @staticmethod
    def _validate_meta(meta: RequestMeta) -> None:
        if not isinstance(meta, RequestMeta) or not meta.trace_id or not meta.actor:
            raise AcpError(ErrorCode.INVALID_ARGUMENT, "meta 非法")

    def _next_request_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _next_question_id(self) -> str:
        self._question_seq += 1
        return f"q-{self._question_seq}"

    async def _write_frame(self, frame: dict[str, object]) -> None:
        try:
            await self._host.send(frame)
        except AcpError:
            raise
        except (TimeoutError, OSError) as exc:
            raise AcpError(ErrorCode.UNAVAILABLE, "写 ACP 帧失败") from exc

    async def _request(self, method: str, params: dict[str, Any], *, wait_s: float) -> dict[str, Any]:
        if not self._started and method != "initialize" and method != "host/binding":
            raise AcpError(ErrorCode.UNAVAILABLE, "ACP 客户端尚未启动")
        request_id = self._next_request_id()
        assert self._loop is not None
        future: asyncio.Future[dict[str, Any]] = self._loop.create_future()
        self._pending_requests[request_id] = future
        frame = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        try:
            await asyncio.wait_for(self._write_frame(frame), timeout=wait_s)
            return await asyncio.wait_for(future, timeout=wait_s)
        except TimeoutError as exc:
            self._pending_requests.pop(request_id, None)
            raise AcpError(ErrorCode.UNAVAILABLE, f"等待 {method} 响应超时") from exc
        except AcpError:
            self._pending_requests.pop(request_id, None)
            raise

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        await self._write_frame({"jsonrpc": "2.0", "method": method, "params": params})

    async def _respond(self, request_id: Any, result: dict[str, Any]) -> None:
        await self._write_frame({"jsonrpc": "2.0", "id": request_id, "result": result})

    async def _respond_error(
        self, request_id: Any, code: int, message: str, data: dict[str, Any] | None = None
    ) -> None:
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        await self._write_frame({"jsonrpc": "2.0", "id": request_id, "error": error})

    @staticmethod
    def _rpc_error(error: object) -> AcpError:
        if not isinstance(error, dict):
            return AcpError(ErrorCode.INTERNAL, "未知 JSON-RPC 错误")
        code = error.get("code")
        message = str(error.get("message") or "JSON-RPC 错误")
        data = error.get("data") or {}
        if isinstance(data, dict) and isinstance(data.get("code"), str):
            try:
                return AcpError(ErrorCode(data["code"]), message, details=None)
            except ValueError:
                pass
        if code == -32601:
            return AcpError(ErrorCode.NOT_FOUND, message)
        if code == -32602:
            return AcpError(ErrorCode.INVALID_ARGUMENT, message)
        if code == -32000:
            return AcpError(ErrorCode.UNAVAILABLE, message)
        return AcpError(ErrorCode.INTERNAL, message)

    # ------------------------------------------------------------------
    # 启动握手与配置
    # ------------------------------------------------------------------
    def _normalize_capabilities(self, result: dict[str, Any]) -> HostCapabilities:
        version = result.get("protocolVersion")
        if version != self.config.protocol_version:
            raise AcpError(ErrorCode.UNAVAILABLE, f"宿主 ACP 协议版本不受支持：{version!r}")
        caps = result.get("agentCapabilities") or {}
        if not isinstance(caps, dict):
            caps = {}
        prompt_caps = caps.get("promptCapabilities") or {}
        mcp_caps = caps.get("mcpCapabilities") or {}
        session_caps = caps.get("sessionCapabilities") or {}
        meta = caps.get("_meta") if isinstance(caps.get("_meta"), dict) else {}
        if not meta and isinstance(result.get("_meta"), dict):
            meta = result["_meta"]
        image_input = bool(prompt_caps.get("image")) if isinstance(prompt_caps, dict) else False
        mcp_http = bool(mcp_caps.get("http")) if isinstance(mcp_caps, dict) else False
        mcp_sse = bool(mcp_caps.get("sse")) if isinstance(mcp_caps, dict) else False
        session_close = "close" in session_caps if isinstance(session_caps, dict) else False
        resume = bool(caps.get("loadSession")) or bool(meta.get("resume"))
        permission_requests = bool(meta.get("permission_requests"))
        elicitation = bool(meta.get("elicitation"))
        degraded: list[str] = []
        if not resume:
            degraded.append("resume")
        if not image_input:
            degraded.append("image")
        if not session_close:
            degraded.append("session_close")
        if not elicitation:
            degraded.append("elicitation")
        for item in degraded:
            _LOG.info("ACP 能力降级：%s", item)
        return HostCapabilities(
            protocol_version=self.config.protocol_version,
            load_session=bool(caps.get("loadSession")),
            resume_session=resume,
            image_input=image_input,
            mcp_stdio=True,
            mcp_http=mcp_http,
            mcp_sse=mcp_sse,
            session_close=session_close,
            permission_requests=permission_requests,
            elicitation=elicitation,
            degraded=tuple(degraded),
        )

    async def _resolve_binding(
        self, init_result: dict[str, Any]
    ) -> tuple[LeadSessionRecord, tuple[WorkerProfile, ...]]:
        binding: dict[str, Any] | None = None
        try:
            binding = await self._request(
                "host/binding",
                {"lead_agent_id": self.config.lead_agent_id},
                wait_s=self.config.session_open_timeout_s,
            )
        except AcpError:
            meta = init_result.get("_meta") if isinstance(init_result.get("_meta"), dict) else {}
            if isinstance(meta.get("binding"), dict):
                binding = meta["binding"]
            elif "lead_session" in meta or "leadSession" in meta:
                binding = meta
        if binding is None:
            raise AcpError(ErrorCode.UNAVAILABLE, "宿主未提供 lead session 与 worker profile 绑定")
        lead_raw = binding.get("lead_session") or binding.get("leadSession")
        profiles_raw = binding.get("worker_profiles") or binding.get("workerProfiles") or []
        lead = self._parse_lead_session(lead_raw)
        profiles = self._parse_worker_profiles(profiles_raw)
        return lead, profiles

    def _parse_lead_session(self, raw: object) -> LeadSessionRecord:
        if not isinstance(raw, dict):
            raise AcpError(ErrorCode.UNAVAILABLE, "宿主未提供 lead session")
        session_id = raw.get("session_id") or raw.get("sessionId")
        agent_id = raw.get("agent_id") or raw.get("agentId") or self.config.lead_agent_id
        capabilities = raw.get("capabilities") or []
        if not isinstance(session_id, str) or not session_id:
            raise AcpError(ErrorCode.UNAVAILABLE, "lead session 缺少 session_id")
        if agent_id != self.config.lead_agent_id:
            raise AcpError(ErrorCode.DENIED, "lead session 身份与配置不匹配")
        return LeadSessionRecord(
            session_id=session_id,
            agent_id=agent_id,
            capabilities=tuple(str(item) for item in capabilities if isinstance(item, str)),
        )

    @staticmethod
    def _parse_worker_profiles(raw: object) -> tuple[WorkerProfile, ...]:
        if not isinstance(raw, list):
            raise AcpError(ErrorCode.UNAVAILABLE, "worker profile 目录格式非法")
        profiles: list[WorkerProfile] = []
        for item in raw:
            if not isinstance(item, dict):
                raise AcpError(ErrorCode.UNAVAILABLE, "worker profile 格式非法")
            name = item.get("name")
            if not isinstance(name, str) or not name:
                raise AcpError(ErrorCode.UNAVAILABLE, "worker profile 缺少 name")
            profiles.append(
                WorkerProfile(
                    name=name,
                    capabilities=_string_tuple(item.get("capabilities")),
                    tools=_string_tuple(item.get("tools")),
                    permissions=_string_tuple(item.get("permissions")),
                )
            )
        profiles.sort(key=lambda item: item.name)
        return tuple(profiles)

    async def _refresh_profiles(self) -> None:
        if self._closing or self._host_lost:
            return
        try:
            binding = await self._request(
                "host/binding",
                {"lead_agent_id": self.config.lead_agent_id},
                wait_s=self.config.session_open_timeout_s,
            )
            profiles_raw = binding.get("worker_profiles") or binding.get("workerProfiles") or []
            self._profiles = self._parse_worker_profiles(profiles_raw)
            self._profiles_loaded_at = time.monotonic()
        except AcpError:
            _LOG.info("刷新 worker profile 目录失败")

    # ------------------------------------------------------------------
    # 审计与内部工具
    # ------------------------------------------------------------------
    def _emit(
        self,
        *,
        layer: str,
        kind: str,
        actor: str,
        target: str,
        direction: str,
        result: str = "ok",
        task_id: int | None = None,
        trace_id: str | None = None,
        user_task_id: int | None = None,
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
            _LOG.warning("ACP 审计投递失败：kind=%s 错误=%s", kind, exc.code.value)

    def _emit_lead_inject(self, notice: LeadNotice, delivery: LeadDelivery, meta: RequestMeta) -> None:
        self._emit(
            layer="lead",
            kind="lead.inject",
            actor="hub",
            target=delivery.session_id or "lead",
            direction="out",
            method="session/prompt",
            task_id=notice.task_id,
            user_task_id=notice.user_task_id,
            trace_id=meta.trace_id,
            result="ok" if delivery.status == "delivered" else f"error:{delivery.status}",
            args={
                "user_task_id": notice.user_task_id,
                "task_id": notice.task_id,
                "kind": notice.kind.value,
                "status": delivery.status,
                "session_id": delivery.session_id,
                "text_hash": sha256_text(self.render_lead_notice(notice)),
                "text_len": utf8_size(self.render_lead_notice(notice)),
            },
        )

    def _emit_decision(
        self,
        record: PendingQuestionRecord,
        decision: PermissionDecision,
        source: DecisionSource,
        text: str,
    ) -> None:
        self._emit_decision_only(
            task_id=record.task_id,
            question_id=record.question_id,
            kind=record.kind,
            tier=record.tier.value,
            decision=decision,
            source=source,
            text=text,
            remaining_s=remaining_seconds(record.expires_at),
            session_id=record.agent_id,
        )

    def _emit_decision_only(
        self,
        *,
        task_id: int,
        question_id: str | None,
        kind: QuestionKind,
        tier: str,
        decision: PermissionDecision,
        source: DecisionSource,
        text: str,
        remaining_s: int,
        session_id: str,
        overflow: bool = False,
    ) -> None:
        self._emit(
            layer="decision",
            kind="decision.question_decision",
            actor="lead" if source in {DecisionSource.LEAD, DecisionSource.USER} else "hub",
            target=session_id,
            direction="internal",
            method=kind.value,
            task_id=task_id,
            result="ok" if decision is not PermissionDecision.REJECT else "denied",
            args={
                "question_id": question_id,
                "task_id": task_id,
                "kind": kind.value,
                "tier": tier,
                "decision_source": source.value,
                "decision": decision.value,
                "text_hash": sha256_text(text) if text else None,
                "text_len": utf8_size(text),
                "remaining_s": remaining_s,
                "pending_overflow": overflow,
            },
        )

    @staticmethod
    def render_lead_notice(notice: LeadNotice) -> str:
        """把 LeadNotice 渲染成注入 lead session 的文本。"""
        lines = [
            "[hub 状态变化]",
            f"user_task_id: {notice.user_task_id}",
            f"task_id: {notice.task_id}",
            f"kind: {notice.kind.value}",
            f"task_state: {notice.task_state.value}",
            f"reason: {notice.reason if notice.reason is not None else ''}",
            f"at: {notice.at}",
            "--- 用户任务原文 ---",
            notice.request,
        ]
        if notice.result is not None:
            lines.extend(
                [
                    "--- 任务结果 ---",
                    f"summary: {notice.result.summary}",
                    f"refs: {canonical_json(notice.result.refs)}",
                    f"usage: {canonical_json(notice.result.usage) if notice.result.usage is not None else 'null'}",
                ]
            )
        return "\n".join(lines)

    def _remove_round(self, round_record: RoundRecord) -> None:
        self._rounds_by_request.pop(round_record.request_id, None)
        self._rounds_by_id.pop(round_record.round_id, None)

    def _purge_tombstone(self, session_id: str) -> None:
        record = self._sessions.get(session_id)
        if record is not None and record.state is SessionState.CLOSED:
            self._sessions.pop(session_id, None)
        self._tombstone_handles = {handle for handle in self._tombstone_handles if not handle.cancelled()}

    def _bad_frame(self, reason: str, size: int) -> None:
        self._bad_frames += 1
        _LOG.warning("收到坏帧：%s count=%d", reason, self._bad_frames)
        if self._bad_frames in {1, 10, 100}:
            self._emit(
                layer="acp",
                kind="acp.bad_frame",
                actor="host",
                target="hub",
                direction="in",
                result="error:internal",
                args={"count": self._bad_frames, "reason": reason, "bytes": size},
            )


__all__ = [
    "AcpCallbacks",
    "AcpClient",
    "AcpConfig",
    "HostCapabilities",
    "QuestionState",
    "SessionState",
]

"""两个 worker 适配器共享的待决策层。

负责权限四档分类、硬性拒绝清单、原生提问登记、``allow_always`` 内存记录、
超时、``pending`` / ``resolve`` 读写与 ``decision`` 层审计。两个 SDK 适配器只负责
把原生事件归一化成本层接受的 ``PermissionAsk`` / ``QuestionAsk``，并等待登记时
返回的 future。
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import re
from collections.abc import Sequence
from typing import Any

from agent_hub.audit import AuditLog
from agent_hub.config import PermissionConfig
from agent_hub.domain import (
    Ack,
    AuditRecord,
    DecisionAnswer,
    DecisionSource,
    ErrorCode,
    ErrorEnvelope,
    PendingPage,
    PendingQuestion,
    PermissionAsk,
    PermissionDecision,
    QuestionAnswer,
    QuestionAsk,
    QuestionKind,
    remaining_seconds,
    seconds_between,
    utc_now_ts,
)
from agent_hub.errors import WorkerAdapterError
from agent_hub.observability import get_logger

from .callbacks import CallbackHub
from .models import (
    AllowAlwaysEntry,
    PendingQuestionRecord,
    PendingResolution,
    PermissionSubmission,
    PermissionTier,
    QuestionState,
    QuestionSubmission,
)
from .util import hash_text, text_len

_LOG = get_logger("runtime.pending")

_COMMAND_HARD_DENY: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(^|[;&|]\s*)(sudo|doas)\b"),
    re.compile(r"(?i)\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+/(?:\s|$)"),
    re.compile(r"(?i)\bgit\s+clean\s+-fdx\b"),
    re.compile(r"(?i)\bgit\s+push\s+--force\b"),
    re.compile(r"(?i)\bchmod\s+777\b"),
    re.compile(r"(?i)(curl|wget)[^\n|]*\|\s*(sh|bash)\b"),
)
_SENSITIVE_PATH_PARTS = (
    "/.env",
    ".env",
    ".ssh",
    ".aws",
    ".config/gcloud",
    "id_rsa",
    "id_ed25519",
)
PERMISSION_OPTIONS: tuple[PermissionDecision, ...] = (
    PermissionDecision.ALLOW_ONCE,
    PermissionDecision.ALLOW_ALWAYS,
    PermissionDecision.REJECT,
)
_MAX_TEXT_BYTES = 4096
_MAX_CUSTOM_BYTES = 2048


def _matches(rule: str, ask: PermissionAsk) -> bool:
    """把规则解释为工具名、命令/路径前缀或子串匹配。"""
    value = rule.strip()
    if not value:
        return False
    if value == "*":
        return True
    lowered = value.lower()
    if lowered.startswith("tool:"):
        return ask.tool == value.split(":", 1)[1]
    if lowered.startswith("path:"):
        prefix = value.split(":", 1)[1]
        return any(path.startswith(prefix) for path in ask.paths)
    if lowered.startswith("cmd:"):
        prefix = value.split(":", 1)[1]
        command = ask.command or ""
        return command.startswith(prefix)
    if value == ask.tool:
        return True
    if ask.command and (value in ask.command or ask.command.startswith(value)):
        return True
    return any(path == value or path.startswith(value) for path in ask.paths)


def _category_matches(category: str, ask: PermissionAsk) -> bool:
    lowered = category.strip().lower()
    tool = ask.tool.lower()
    command = (ask.command or "").lower()
    tokens = command.split()
    if lowered == "read_paths":
        return any(token in tool for token in ("read", "list", "glob", "grep", "search")) or (
            bool(tokens) and tokens[0] in {"cat", "ls", "rg", "grep", "find", "head", "tail"}
        )
    if lowered == "workspace_write":
        return any(token in tool for token in ("edit", "write", "patch", "create", "delete")) or (
            bool(tokens) and tokens[0] in {"touch", "mkdir", "mv", "cp", "rm"}
        )
    if lowered == "run_tests":
        return "test" in tool or any(token in command for token in ("pytest", "npm test", "pnpm test", "make test"))
    return _matches(category, ask)


def hard_deny_reason(ask: PermissionAsk, config: PermissionConfig | None = None) -> str | None:
    """命中固定危险清单或配置追加的拒绝规则时返回原因。"""
    command = ask.command or ""
    for pattern in _COMMAND_HARD_DENY:
        if pattern.search(command):
            return "dangerous_command"
    for path in ask.paths:
        lowered = path.lower()
        if any(part in lowered for part in _SENSITIVE_PATH_PARTS):
            return "sensitive_path"
    if config is not None and any(_matches(rule, ask) for rule in config.deny_rules):
        return "configured_deny"
    return None


def classify_permission(
    config: PermissionConfig,
    ask: PermissionAsk,
    *,
    allow_always: bool = False,
) -> PermissionTier:
    """按配置把权限请求分成四档；硬性拒绝优先且不可放宽。"""
    if hard_deny_reason(ask, config) is not None:
        return PermissionTier.RULE_DENY
    if allow_always or any(_matches(rule, ask) for rule in config.allow_rules):
        return PermissionTier.RULE_ALLOW
    if any(_category_matches(category, ask) for category in config.lead_autonomy):
        return PermissionTier.LEAD_AUTONOMY
    return PermissionTier.USER_DECISION


def decision_for_rule(tier: PermissionTier, ask: PermissionAsk) -> PermissionDecision | None:
    """规则档直接返回决定；需要升级时返回 None。"""
    if tier is PermissionTier.RULE_ALLOW:
        if PermissionDecision.ALLOW_ONCE in ask.options:
            return PermissionDecision.ALLOW_ONCE
        if PermissionDecision.ALLOW_ALWAYS in ask.options:
            return PermissionDecision.ALLOW_ALWAYS
        return PermissionDecision.ALLOW_ONCE
    if tier is PermissionTier.RULE_DENY:
        return PermissionDecision.REJECT
    return None


def permission_key(ask: PermissionAsk) -> str:
    """规范化一条权限请求，用于 ``allow_always`` 的同请求匹配。"""
    paths = ",".join(sorted(set(ask.paths)))
    command = ask.command or ""
    return f"tool={ask.tool};command={command};paths={paths}"


class PendingDecisionLayer:
    """共享待决策层；所有记录与 ``allow_always`` 都只在内存。"""

    def __init__(
        self,
        permissions: PermissionConfig | None = None,
        audit: AuditLog | None = None,
        *,
        config: PermissionConfig | None = None,
        callbacks: CallbackHub | object | None = None,
    ) -> None:
        resolved = permissions if permissions is not None else config
        if resolved is None or audit is None:
            raise TypeError("PendingDecisionLayer 需要 PermissionConfig 与 AuditLog")
        self.permissions = resolved
        self.audit = audit
        self._callbacks = callbacks if isinstance(callbacks, CallbackHub) else CallbackHub(callbacks)
        self._records: dict[str, PendingQuestionRecord] = {}
        self._allow_always: dict[tuple[str, str, str], AllowAlwaysEntry] = {}
        self._counter = 0

    @property
    def callbacks(self) -> CallbackHub:
        return self._callbacks

    def set_callbacks(self, callbacks: object | None = None, **kwargs: Any) -> None:
        """替换待决策层使用到的回调（track_question / on_question_timeout）。"""
        self._callbacks.set(callbacks, **kwargs)

    # ------------------------------------------------------------------
    # 标识与查询
    # ------------------------------------------------------------------
    def next_question_id(self) -> str:
        """分配进程内单调递增的问题编号。"""
        self._counter += 1
        return f"q-{self._counter}"

    def classify(self, ask: PermissionAsk, *, allow_always: bool = False) -> PermissionTier:
        """用本层配置判一条权限请求的档位。"""
        return classify_permission(self.permissions, ask, allow_always=allow_always)

    def hard_deny(self, ask: PermissionAsk) -> str | None:
        """用本层配置判断一条权限请求是否命中硬性拒绝。"""
        return hard_deny_reason(ask, self.permissions)

    def pending(self, task_id: int | None = None) -> PendingPage:
        """列出仍开放的待决策，并按 ``expires_at`` 计算剩余秒数。"""
        if task_id is not None and (isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0):
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "task_id 必须是正整数或省略")
        questions: list[PendingQuestion] = []
        for record in self._records.values():
            if record.state is not QuestionState.OPEN:
                continue
            if task_id is not None and record.task_id != task_id:
                continue
            remaining = remaining_seconds(record.expires_at)
            if record.kind is QuestionKind.PERMISSION:
                if record.permission is None:
                    continue
                questions.append(
                    PendingQuestion(
                        kind=QuestionKind.PERMISSION,
                        remaining_s=remaining,
                        permission=record.permission,
                    )
                )
            else:
                if record.question is None:
                    continue
                questions.append(
                    PendingQuestion(
                        kind=QuestionKind.QUESTION,
                        remaining_s=remaining,
                        question=record.question,
                    )
                )
        return PendingPage(questions=tuple(questions))

    # ------------------------------------------------------------------
    # 适配器提交入口
    # ------------------------------------------------------------------
    def submit_permission(
        self,
        ask: PermissionAsk,
        *,
        session_id: str,
        trace_id: str,
    ) -> PermissionSubmission:
        """分类并提交一条权限请求；升级时登记待决策并返回 future。"""
        if not ask.question_id:
            ask = dataclasses.replace(ask, question_id=self.next_question_id())
        allow_always_hit = self._is_allow_always(ask, session_id)
        tier = classify_permission(self.permissions, ask, allow_always=allow_always_hit)
        if tier is PermissionTier.RULE_DENY:
            decision = PermissionDecision.REJECT
            self._audit_rule(ask, tier, decision, session_id, trace_id, reason="hard_deny")
            return PermissionSubmission(
                question_id=ask.question_id,
                tier=tier,
                decision=decision,
                source=DecisionSource.RULE,
            )
        if tier is PermissionTier.RULE_ALLOW:
            decision = decision_for_rule(tier, ask) or PermissionDecision.ALLOW_ONCE
            self._audit_rule(
                ask,
                tier,
                decision,
                session_id,
                trace_id,
                reason="allow_always" if allow_always_hit else "allow_rule",
            )
            return PermissionSubmission(
                question_id=ask.question_id,
                tier=tier,
                decision=decision,
                source=DecisionSource.RULE,
            )
        if self._open_count(ask.agent_id) >= self.permissions.pending_max:
            decision = PermissionDecision.REJECT
            self._audit_rule(ask, PermissionTier.RULE_DENY, decision, session_id, trace_id, reason="pending_max")
            return PermissionSubmission(
                question_id=ask.question_id,
                tier=PermissionTier.RULE_DENY,
                decision=decision,
                source=DecisionSource.RULE,
            )
        record = self._register(
            question_id=ask.question_id,
            kind=QuestionKind.PERMISSION,
            agent_id=ask.agent_id,
            task_id=ask.task_id,
            session_id=session_id,
            trace_id=trace_id,
            expires_at=ask.expires_at,
            tier=tier,
            permission=ask,
        )
        self._audit_record(record, kind="decision.permission", result="ok", extra={"escalated": True})
        self._callbacks.track_question(ask, ask.task_id, ask.agent_id, session_id, trace_id)
        return PermissionSubmission(
            question_id=ask.question_id,
            tier=tier,
            future=record.future,
            pending=True,
        )

    def submit_question(
        self,
        ask: QuestionAsk,
        *,
        session_id: str,
        trace_id: str,
    ) -> QuestionSubmission:
        """登记一条原生提问；原生提问不判权限档位。"""
        if not ask.question_id:
            ask = dataclasses.replace(ask, question_id=self.next_question_id())
        record = self._register(
            question_id=ask.question_id,
            kind=QuestionKind.QUESTION,
            agent_id=ask.agent_id,
            task_id=ask.task_id,
            session_id=session_id,
            trace_id=trace_id,
            expires_at=ask.expires_at,
            tier=None,
            question=ask,
        )
        self._audit_record(record, kind="decision.question", result="ok", extra={"escalated": True})
        self._callbacks.track_question(ask, ask.task_id, ask.agent_id, session_id, trace_id)
        future = record.future
        if future is None:
            raise WorkerAdapterError(ErrorCode.INTERNAL, "待决策未建立 future")
        return QuestionSubmission(question_id=ask.question_id, future=future)

    # ------------------------------------------------------------------
    # ask.answer
    # ------------------------------------------------------------------
    async def resolve(self, question_id: str, answer: DecisionAnswer, meta: Any) -> Ack:
        """校验并回填一条待决策。"""
        actor = getattr(meta, "actor", None) or "hub"
        source, error = _coerce_source(answer.source)
        if error is not None:
            return _invalid(error)
        assert source is not None
        if source not in (DecisionSource.LEAD, DecisionSource.USER):
            return _invalid("source 只接受 lead 或 user")
        if answer.question_id and answer.question_id != question_id:
            return _invalid("answer.question_id 与待回答的问题不一致")
        record = self._records.get(question_id)
        if record is None:
            return Ack(ok=False, error=ErrorEnvelope(ErrorCode.NOT_FOUND, "待决策不存在"))
        if record.state is not QuestionState.OPEN:
            return Ack(ok=False, error=ErrorEnvelope(ErrorCode.CONFLICT, "待决策已结束"))
        text = answer.text
        if not isinstance(text, str):
            return _invalid("text 必须是字符串")
        if text_len(text) > _MAX_TEXT_BYTES:
            return _invalid("text 超过 4 KiB")
        decision: PermissionDecision | None = None
        answers: tuple[QuestionAnswer, ...] = ()
        if record.kind is QuestionKind.PERMISSION:
            if answer.answers:
                return _invalid("权限请求不接受 answers")
            decision, error = _coerce_decision(answer.decision)
            if error is not None:
                return _invalid(error)
            assert decision is not None
            permission = record.permission
            if permission is not None and permission.options and decision not in permission.options:
                return _invalid("decision 不在可选项内")
        else:
            if answer.decision is not None:
                return _invalid("原生提问不接受 decision")
            answers, error = _validate_question_answers(record, answer.answers)
            if error is not None:
                return _invalid(error)
        future = record.future
        if future is None or future.cancelled():
            return Ack(ok=False, error=ErrorEnvelope(ErrorCode.UNAVAILABLE, "运行时句柄不可用"))
        now = utc_now_ts()
        record.state = QuestionState.ANSWERED
        cancel_timer(record)
        record.answered_at = now
        record.decision = decision
        record.decision_source = source
        record.text_hash = hash_text(text) if text else None
        record.text_len = text_len(text)
        allow_always_recorded = False
        if record.kind is QuestionKind.PERMISSION and decision is PermissionDecision.ALLOW_ALWAYS:
            allow_always_recorded = self._record_allow_always(record)
        resolution = PendingResolution(
            decision=decision,
            answers=answers,
            source=source,
            timed_out=False,
            cancelled=False,
        )
        _set_future(future, resolution)
        self._audit_record(
            record,
            kind="decision.resolve",
            result="ok",
            actor=actor,
            direction="in",
            extra={"allow_always_recorded": allow_always_recorded},
        )
        return Ack(ok=True)

    # ------------------------------------------------------------------
    # 关闭与清理
    # ------------------------------------------------------------------
    def close_worker(self, agent_id: str, session_id: str | None = None) -> int:
        """把某 worker（或该 worker 的某会话）的开放待决策置为 SESSION_CLOSED。"""
        closed = 0
        for record in self._records.values():
            if record.state is not QuestionState.OPEN:
                continue
            if record.agent_id != agent_id:
                continue
            if session_id is not None and record.session_id != session_id:
                continue
            if self._close_record(record, reason="worker_closed"):
                closed += 1
        return closed

    def close_question(self, question_id: str) -> bool:
        """关闭单条待决策（例如 SDK 取消原生提问）。"""
        record = self._records.get(question_id)
        if record is None or record.state is not QuestionState.OPEN:
            return False
        return self._close_record(record, reason="question_cancelled")

    def close_all(self) -> int:
        """关闭所有开放待决策；用于适配器整体停止。"""
        closed = 0
        for record in self._records.values():
            if record.state is QuestionState.OPEN and self._close_record(record, reason="shutdown"):
                closed += 1
        return closed

    def clear_allow_always(self, agent_id: str, session_id: str | None = None) -> int:
        """清除指定 worker / 会话的 ``allow_always`` 记录。"""
        keys = [
            key for key in self._allow_always if key[0] == agent_id and (session_id is None or key[1] == session_id)
        ]
        for key in keys:
            self._allow_always.pop(key, None)
        return len(keys)

    # ------------------------------------------------------------------
    # 内部登记、超时与审计
    # ------------------------------------------------------------------
    def _register(
        self,
        *,
        question_id: str,
        kind: QuestionKind,
        agent_id: str,
        task_id: int,
        session_id: str,
        trace_id: str,
        expires_at: str,
        tier: PermissionTier | None,
        permission: PermissionAsk | None = None,
        question: QuestionAsk | None = None,
    ) -> PendingQuestionRecord:
        now = utc_now_ts()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[PendingResolution] = loop.create_future()
        record = PendingQuestionRecord(
            question_id=question_id,
            kind=kind,
            agent_id=agent_id,
            task_id=task_id,
            session_id=session_id,
            trace_id=trace_id,
            permission=permission,
            question=question,
            tier=tier,
            native_ref=future,
            state=QuestionState.OPEN,
            created_at=now,
            expires_at=expires_at,
            future=future,
        )
        self._records[question_id] = record
        try:
            delay = max(0.0, seconds_between(now, expires_at))
        except ValueError:
            delay = float(self.permissions.timeout_s)
        record.timer = loop.call_later(delay, self._on_timeout, question_id)
        return record

    def _on_timeout(self, question_id: str) -> None:
        record = self._records.get(question_id)
        if record is None or record.state is not QuestionState.OPEN:
            return
        now = utc_now_ts()
        record.state = QuestionState.TIMED_OUT
        record.timer = None
        record.answered_at = now
        record.decision_source = DecisionSource.TIMEOUT
        if record.kind is QuestionKind.PERMISSION:
            record.decision = PermissionDecision.REJECT
            resolution = PendingResolution(
                decision=PermissionDecision.REJECT,
                source=DecisionSource.TIMEOUT,
                timed_out=True,
            )
        else:
            resolution = PendingResolution(
                source=DecisionSource.TIMEOUT,
                timed_out=True,
                cancelled=True,
            )
        if record.future is not None:
            _set_future(record.future, resolution)
        self._audit_record(record, kind="decision.timeout", result="timeout")
        self._callbacks.question_timeout(question_id)

    def _close_record(self, record: PendingQuestionRecord, *, reason: str) -> bool:
        record.state = QuestionState.SESSION_CLOSED
        cancel_timer(record)
        resolution = PendingResolution(cancelled=True)
        if record.future is not None and not record.future.done():
            _set_future(record.future, resolution)
        self._audit_record(record, kind="decision.closed", result="ok", extra={"reason": reason})
        return True

    def _open_count(self, agent_id: str) -> int:
        return sum(
            1 for record in self._records.values() if record.state is QuestionState.OPEN and record.agent_id == agent_id
        )

    def _is_allow_always(self, ask: PermissionAsk, session_id: str) -> bool:
        key = permission_key(ask)
        return (ask.agent_id, session_id, key) in self._allow_always

    def _record_allow_always(self, record: PendingQuestionRecord) -> bool:
        permission = record.permission
        if permission is None:
            return False
        key = permission_key(permission)
        table_key = (record.agent_id, record.session_id, key)
        if table_key in self._allow_always:
            return True
        count = sum(
            1
            for entry_key in self._allow_always
            if entry_key[0] == record.agent_id and entry_key[1] == record.session_id
        )
        if count >= self.permissions.allow_always_max:
            return False
        self._allow_always[table_key] = AllowAlwaysEntry(
            agent_id=record.agent_id,
            session_id=record.session_id,
            key=key,
            recorded_at=utc_now_ts(),
        )
        return True

    def _audit_rule(
        self,
        ask: PermissionAsk,
        tier: PermissionTier,
        decision: PermissionDecision,
        session_id: str,
        trace_id: str,
        *,
        reason: str,
    ) -> None:
        args: dict[str, object] = {
            "question_id": ask.question_id,
            "kind": QuestionKind.PERMISSION.value,
            "agent_id": ask.agent_id,
            "session_id": session_id,
            "task_id": ask.task_id,
            "tool": ask.tool,
            "tier": tier.value,
            "decision": decision.value,
            "decision_source": DecisionSource.RULE.value,
            "reason": reason,
        }
        self._emit(
            kind="decision.permission",
            result="denied" if decision is PermissionDecision.REJECT else "ok",
            actor="hub",
            target=ask.agent_id,
            direction="internal",
            task_id=ask.task_id,
            trace_id=trace_id,
            args=args,
        )

    def _audit_record(
        self,
        record: PendingQuestionRecord,
        *,
        kind: str,
        result: str,
        actor: str = "hub",
        direction: str = "internal",
        extra: dict[str, object] | None = None,
    ) -> None:
        args: dict[str, object] = {
            "question_id": record.question_id,
            "kind": record.kind.value,
            "agent_id": record.agent_id,
            "session_id": record.session_id,
            "task_id": record.task_id,
            "tier": record.tier.value if record.tier is not None else None,
            "decision": record.decision.value if record.decision is not None else None,
            "decision_source": (
                record.decision_source.value
                if isinstance(record.decision_source, DecisionSource)
                else record.decision_source
            ),
            "allow_always_recorded": False,
            "text_hash": record.text_hash,
            "text_len": record.text_len,
        }
        if record.permission is not None:
            args["tool"] = record.permission.tool
        if record.question is not None:
            args["question_count"] = len(record.question.questions)
        if extra:
            args.update(extra)
        self._emit(
            kind=kind,
            result=result,
            actor=actor,
            target=record.agent_id,
            direction=direction,
            task_id=record.task_id,
            trace_id=record.trace_id,
            args=args,
        )

    def _emit(
        self,
        *,
        kind: str,
        result: str,
        actor: str,
        target: str,
        direction: str,
        task_id: int | None,
        trace_id: str | None,
        args: dict[str, object],
    ) -> None:
        audit_task_id = task_id if isinstance(task_id, int) and not isinstance(task_id, bool) and task_id > 0 else None
        record = AuditRecord(
            ts=utc_now_ts(),
            layer="decision",
            kind=kind,
            actor=actor,
            target=target,
            direction=direction,
            result=result,
            task_id=audit_task_id,
            trace_id=trace_id or None,
            args=args,
        )
        try:
            self.audit.emit(record)
        except Exception as exc:
            _LOG.warning("decision 审计投递失败：kind=%s 错误=%s", kind, type(exc).__name__)


def cancel_timer(record: PendingQuestionRecord) -> None:
    """取消记录关联的超时定时器。"""
    timer = record.timer
    record.timer = None
    cancel = getattr(timer, "cancel", None)
    if callable(cancel):
        with contextlib.suppress(Exception):
            cancel()


def _set_future(future: asyncio.Future[PendingResolution], resolution: PendingResolution) -> None:
    if future.done():
        return
    with contextlib.suppress(RuntimeError, asyncio.InvalidStateError):
        future.set_result(resolution)


def _invalid(message: str) -> Ack:
    return Ack(ok=False, error=ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, message))


def _coerce_source(value: object) -> tuple[DecisionSource | None, str | None]:
    if isinstance(value, DecisionSource):
        return value, None
    try:
        return DecisionSource(value), None  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None, "source 非法"


def _coerce_decision(value: object) -> tuple[PermissionDecision | None, str | None]:
    if value is None:
        return None, "权限请求缺少 decision"
    if isinstance(value, PermissionDecision):
        return value, None
    try:
        return PermissionDecision(value), None  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None, "decision 非法"


def _validate_question_answers(
    record: PendingQuestionRecord,
    raw_answers: Sequence[QuestionAnswer],
) -> tuple[tuple[QuestionAnswer, ...], str | None]:
    question = record.question
    if question is None:
        return (), "待决策缺少问题定义"
    items = {item.id: item for item in question.questions}
    if not isinstance(raw_answers, (tuple, list)):
        return (), "answers 必须是数组"
    seen: set[str] = set()
    normalized: list[QuestionAnswer] = []
    for raw in raw_answers:
        answer = raw if isinstance(raw, QuestionAnswer) else None
        if answer is None:
            return (), "answers 元素非法"
        if not isinstance(answer.id, str) or answer.id not in items:
            return (), "answers 引用了未知问题 id"
        if answer.id in seen:
            return (), "answers 中问题 id 重复"
        seen.add(answer.id)
        item = items[answer.id]
        selected = answer.selected
        if not isinstance(selected, (tuple, list)) or any(not isinstance(label, str) for label in selected):
            return (), "selected 必须是字符串数组"
        labels = {option.label for option in item.options}
        if len(set(selected)) != len(selected):
            return (), "selected 中存在重复选项"
        if any(label not in labels for label in selected):
            return (), "selected 包含非法选项标签"
        if not item.multi_select and len(selected) > 1:
            return (), "单选题不能选择多个选项"
        custom = answer.custom
        if custom is not None:
            if not isinstance(custom, str):
                return (), "custom 必须是字符串"
            if text_len(custom) > _MAX_CUSTOM_BYTES:
                return (), "custom 超过 2 KiB"
        normalized.append(QuestionAnswer(id=answer.id, selected=tuple(selected), custom=custom))
    if seen != set(items):
        return (), "answers 缺少问题项"
    return tuple(normalized), None


__all__ = [
    "PERMISSION_OPTIONS",
    "PendingDecisionLayer",
    "PermissionTier",
    "QuestionState",
    "classify_permission",
    "decision_for_rule",
    "hard_deny_reason",
    "permission_key",
]

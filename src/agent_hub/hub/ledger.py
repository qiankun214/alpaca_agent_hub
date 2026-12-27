"""任务账本：用户任务、worker 子任务、状态事件、结果与 lead 触发队列。"""

from __future__ import annotations

import base64
import binascii
import json
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager

from agent_hub.audit import AuditLog
from agent_hub.domain import (
    TERMINAL_TASK_STATES,
    Ack,
    ErrorCode,
    ErrorEnvelope,
    LeadTrigger,
    LeadTriggerKind,
    RequestMeta,
    Task,
    TaskEvent,
    TaskFilter,
    TaskListPage,
    TaskResult,
    TaskSpec,
    TaskState,
    UserTask,
    UserTaskState,
    is_valid_ts,
    utc_now_ts,
)
from agent_hub.errors import AuditError, LedgerError, StorageError
from agent_hub.observability import get_logger
from agent_hub.serde import canonical_json, utf8_size
from agent_hub.storage import SCHEMA_VERSION, StorageConfig, StorageHandle, open_storage

_LOG = get_logger("ledger")

_ALLOWED_TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.QUEUED: frozenset({TaskState.RUNNING, TaskState.FAILED, TaskState.CANCELLED}),
    TaskState.RUNNING: frozenset({TaskState.BLOCKED, TaskState.FAILED, TaskState.CANCELLED}),
    TaskState.BLOCKED: frozenset({TaskState.QUEUED, TaskState.FAILED, TaskState.CANCELLED}),
}
_GOAL_LIMIT = 8 * 1024
_ACCEPTANCE_LIMIT = 2 * 1024
_WORKSPACE_LIMIT = 4096
_CAUSE_LIMIT = 512
_SUMMARY_LIMIT = 16 * 1024
_REFS_MAX = 32
_REF_LIMIT = 256


def _invalid(message: str, interface: str) -> LedgerError:
    return LedgerError(ErrorCode.INVALID_ARGUMENT, message, interface=interface)


def _not_found(message: str, interface: str) -> LedgerError:
    return LedgerError(ErrorCode.NOT_FOUND, message, interface=interface)


def _conflict(message: str, interface: str) -> LedgerError:
    return LedgerError(ErrorCode.CONFLICT, message, interface=interface)


def _unavailable(message: str, interface: str, exc: BaseException | None = None) -> LedgerError:
    if exc is not None:
        return LedgerError(ErrorCode.UNAVAILABLE, message, interface=interface)
    return LedgerError(ErrorCode.UNAVAILABLE, message, interface=interface)


def _positive_int(value: object, name: str, interface: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _invalid(f"{name} 必须是正整数", interface)
    return value


def _require_meta(meta: RequestMeta, interface: str) -> None:
    if not isinstance(meta, RequestMeta):
        raise _invalid("meta 类型非法", interface)
    if not isinstance(meta.trace_id, str) or not meta.trace_id:
        raise _invalid("meta.trace_id 不能为空", interface)
    if not isinstance(meta.actor, str) or not meta.actor:
        raise _invalid("meta.actor 不能为空", interface)


def _require_ts(value: object, name: str, interface: str) -> str:
    if not is_valid_ts(value):
        raise _invalid(f"{name} 必须是 ISO 8601 UTC 毫秒时间", interface)
    return str(value)


def _check_text(value: object, name: str, limit: int | None, interface: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        raise _invalid(f"{name} 必须是非空字符串", interface)
    if limit is not None and utf8_size(value) > limit:
        raise _invalid(f"{name} 超过 {limit} 字节上限", interface)
    return value


def _check_workspace(value: object, interface: str) -> str:
    if not isinstance(value, str) or not value:
        raise _invalid("workspace 必须是非空绝对路径", interface)
    if utf8_size(value) > _WORKSPACE_LIMIT:
        raise _invalid(f"workspace 超过 {_WORKSPACE_LIMIT} 字节上限", interface)
    if not os.path.isabs(value) or any(char == "\x00" or ord(char) < 32 for char in value):
        raise _invalid("workspace 必须是绝对路径且不含控制字符", interface)
    return value


def _decode_json_list(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:  # pragma: no cover - 库内写入的规范 JSON
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(str(item) for item in parsed)


def _decode_json_usage(value: str | None) -> dict[str, int] | None:
    if value is None:
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:  # pragma: no cover
        return None
    if not isinstance(parsed, dict):
        return None
    return {str(key): int(item) for key, item in parsed.items()}


def _encode_cursor(updated_at: str, task_id: int) -> str:
    payload = json.dumps({"updated_at": updated_at, "task_id": task_id}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _decode_cursor(cursor: str, interface: str) -> tuple[str, int]:
    if not isinstance(cursor, str) or not cursor:
        raise _invalid("cursor 无法解码", interface)
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode())
        parsed = json.loads(raw)
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _invalid("cursor 无法解码", interface) from exc
    if not isinstance(parsed, dict):
        raise _invalid("cursor 无法解码", interface)
    updated_at = parsed.get("updated_at")
    task_id = parsed.get("task_id")
    if not is_valid_ts(updated_at) or isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
        raise _invalid("cursor 无法解码", interface)
    return str(updated_at), task_id


class TaskLedger:
    """任务账本组件。"""

    def __init__(
        self,
        db_path: str,
        audit: AuditLog,
        *,
        busy_timeout_ms: int = 5000,
        read_pool_size: int = 4,
    ) -> None:
        self._db_path = str(db_path)
        self._audit = audit
        self._busy_timeout_ms = busy_timeout_ms
        self._read_pool_size = read_pool_size
        self._storage: StorageHandle | None = None

    @property
    def storage(self) -> StorageHandle:
        """当前共享存储句柄；未打开时抛 unavailable。"""
        if self._storage is None or self._storage.closed:
            raise LedgerError(ErrorCode.UNAVAILABLE, "任务账本尚未打开或已关闭", interface="storage")
        return self._storage

    def open(self) -> None:
        """打开共享 SQLite 并校验 schema。"""
        if self._storage is not None and not self._storage.closed:
            return
        try:
            self._storage = open_storage(
                StorageConfig(
                    db_path=self._db_path,
                    busy_timeout_ms=self._busy_timeout_ms,
                    read_pool_size=self._read_pool_size,
                    schema_version=SCHEMA_VERSION,
                )
            )
        except StorageError as exc:
            raise LedgerError(exc.code, exc.message, interface="open", details=exc.details) from exc

    def close(self) -> None:
        """关闭共享存储。"""
        if self._storage is not None:
            self._storage.close()
            self._storage = None

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------
    def _emit(
        self,
        meta: RequestMeta,
        kind: str,
        *,
        task_id: int | None = None,
        user_task_id: int | None = None,
        args: dict[str, object] | None = None,
        duration_ms: int | None = None,
    ) -> None:
        from agent_hub.domain import AuditRecord

        record = AuditRecord(
            ts=utc_now_ts(),
            layer="ledger",
            kind=kind,
            actor=meta.actor,
            target="ledger",
            direction="internal",
            result="ok",
            task_id=task_id,
            user_task_id=user_task_id,
            trace_id=meta.trace_id,
            args=args,
            duration_ms=duration_ms,
        )
        try:
            self._audit.emit(record)
        except AuditError as exc:
            _LOG.warning("账本审计投递失败：kind=%s 错误=%s", kind, exc.code.value)

    @contextmanager
    def _write(self, interface: str) -> Iterator[sqlite3.Connection]:
        try:
            with self.storage.write_transaction() as conn:
                yield conn
        except StorageError as exc:
            raise LedgerError(exc.code, exc.message, interface=interface, details=exc.details) from exc
        except sqlite3.IntegrityError:
            raise
        except sqlite3.Error as exc:
            raise LedgerError(ErrorCode.INTERNAL, str(exc), interface=interface) from exc

    @contextmanager
    def _read(self, interface: str) -> Iterator[sqlite3.Connection]:
        try:
            with self.storage.read_transaction() as conn:
                yield conn
        except StorageError as exc:
            raise LedgerError(exc.code, exc.message, interface=interface, details=exc.details) from exc
        except sqlite3.Error as exc:
            raise LedgerError(ErrorCode.INTERNAL, str(exc), interface=interface) from exc

    @staticmethod
    def _row_to_user_task(row: sqlite3.Row) -> UserTask:
        return UserTask(
            user_task_id=int(row["user_task_id"]),
            request=str(row["request"]),
            state=UserTaskState(row["state"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> Task:
        spec = TaskSpec(
            goal=str(row["goal"]),
            acceptance=str(row["acceptance"]),
            deadline=str(row["deadline"]),
            workspace=str(row["workspace"]),
            worker=str(row["worker"]),
            capabilities=_decode_json_list(row["capabilities"]),
        )
        return Task(
            task_id=int(row["task_id"]),
            user_task_id=int(row["user_task_id"]),
            spec=spec,
            state=TaskState(row["state"]),
            assignee=row["assignee"],
            attempts=int(row["attempts"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> TaskEvent:
        from_state = row["from_state"]
        return TaskEvent(
            seq=int(row["seq"]),
            task_id=int(row["task_id"]),
            from_state=TaskState(from_state) if from_state is not None else None,
            to_state=TaskState(row["to_state"]),
            cause=str(row["cause"]),
            at=str(row["at"]),
        )

    @staticmethod
    def _row_to_trigger(row: sqlite3.Row) -> LeadTrigger:
        return LeadTrigger(
            seq=int(row["seq"]),
            user_task_id=int(row["user_task_id"]),
            task_id=int(row["task_id"]),
            kind=LeadTriggerKind(row["kind"]),
            at=str(row["at"]),
            delivered_at=row["delivered_at"],
        )

    # ------------------------------------------------------------------
    # 用户任务
    # ------------------------------------------------------------------
    def open_user_task(self, request: str, meta: RequestMeta) -> UserTask:
        interface = "open_user_task"
        start = time.perf_counter()
        _require_meta(meta, interface)
        request = _check_text(request, "request", None, interface)
        now = utc_now_ts()
        try:
            with self._write(interface) as conn:
                cursor = conn.execute(
                    "INSERT INTO user_tasks(request, state, created_at, updated_at) VALUES (?, 'open', ?, ?)",
                    (request, now, now),
                )
                user_task_id = int(cursor.lastrowid)
        except sqlite3.IntegrityError as exc:
            raise LedgerError(ErrorCode.INTERNAL, str(exc), interface=interface) from exc
        task = UserTask(
            user_task_id=user_task_id,
            request=request,
            state=UserTaskState.OPEN,
            created_at=now,
            updated_at=now,
        )
        self._emit(
            meta,
            interface,
            user_task_id=user_task_id,
            args={"state": "open", "request_bytes": utf8_size(request)},
            duration_ms=int((time.perf_counter() - start) * 1000),
        )
        return task

    def finish_user_task(self, user_task_id: int, outcome: UserTaskState, meta: RequestMeta) -> Ack:
        interface = "finish_user_task"
        try:
            _require_meta(meta, interface)
            user_task_id = _positive_int(user_task_id, "user_task_id", interface)
            if not isinstance(outcome, UserTaskState) or outcome not in (UserTaskState.DONE, UserTaskState.CANCELLED):
                raise _invalid("outcome 只能是 done 或 cancelled", interface)
        except LedgerError as exc:
            return Ack(ok=False, error=exc.envelope)
        now = utc_now_ts()
        try:
            with self._write(interface) as conn:
                row = conn.execute("SELECT state FROM user_tasks WHERE user_task_id = ?", (user_task_id,)).fetchone()
                if row is None:
                    return Ack(ok=False, error=ErrorEnvelope(ErrorCode.NOT_FOUND, "用户任务不存在"))
                current = UserTaskState(row["state"])
                if current is outcome:
                    return Ack(ok=True)
                if current is not UserTaskState.OPEN:
                    return Ack(
                        ok=False,
                        error=ErrorEnvelope(ErrorCode.CONFLICT, "用户任务已以另一个终态结束"),
                    )
                active = conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE user_task_id = ? AND state IN ('queued', 'running', 'blocked')",
                    (user_task_id,),
                ).fetchone()[0]
                if active:
                    return Ack(
                        ok=False,
                        error=ErrorEnvelope(ErrorCode.CONFLICT, "用户任务仍有活动子任务"),
                    )
                conn.execute(
                    "UPDATE user_tasks SET state = ?, updated_at = ? WHERE user_task_id = ?",
                    (outcome.value, now, user_task_id),
                )
        except LedgerError as exc:
            return Ack(ok=False, error=exc.envelope)
        self._emit(
            meta,
            interface,
            user_task_id=user_task_id,
            args={"from_state": "open", "to_state": outcome.value},
            duration_ms=0,
        )
        return Ack(ok=True)

    def user_task(self, user_task_id: int) -> UserTask | None:
        interface = "user_task"
        user_task_id = _positive_int(user_task_id, "user_task_id", interface)
        with self._read(interface) as conn:
            row = conn.execute("SELECT * FROM user_tasks WHERE user_task_id = ?", (user_task_id,)).fetchone()
        return self._row_to_user_task(row) if row is not None else None

    # ------------------------------------------------------------------
    # 任务写入
    # ------------------------------------------------------------------
    def create_task(
        self,
        user_task_id: int,
        spec: TaskSpec,
        meta: RequestMeta,
        at: str | None = None,
    ) -> Task:
        interface = "create_task"
        _require_meta(meta, interface)
        user_task_id = _positive_int(user_task_id, "user_task_id", interface)
        if not isinstance(spec, TaskSpec):
            raise _invalid("spec 类型非法", interface)
        goal = _check_text(spec.goal, "goal", _GOAL_LIMIT, interface)
        acceptance = _check_text(spec.acceptance, "acceptance", _ACCEPTANCE_LIMIT, interface)
        workspace = _check_workspace(spec.workspace, interface)
        worker = _check_text(spec.worker, "worker", None, interface)
        capabilities = self._validate_capabilities(spec.capabilities, interface)
        created_at = utc_now_ts() if at is None else _require_ts(at, "at", interface)
        deadline = _require_ts(spec.deadline, "deadline", interface)
        if deadline <= created_at:
            raise _invalid("deadline 必须晚于创建时间", interface)
        capabilities_json = canonical_json(capabilities)
        try:
            with self._write(interface) as conn:
                row = conn.execute("SELECT state FROM user_tasks WHERE user_task_id = ?", (user_task_id,)).fetchone()
                if row is None:
                    raise _not_found("用户任务不存在", interface)
                if UserTaskState(row["state"]) is not UserTaskState.OPEN:
                    raise _conflict("用户任务不是 open", interface)
                cursor = conn.execute(
                    """
                    INSERT INTO tasks(
                        user_task_id, goal, acceptance, deadline, workspace, worker, capabilities, state,
                        assignee, attempts, result_summary, result_refs, result_usage, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', NULL, 0, NULL, NULL, NULL, ?, ?)
                    """,
                    (
                        user_task_id,
                        goal,
                        acceptance,
                        deadline,
                        workspace,
                        worker,
                        capabilities_json,
                        created_at,
                        created_at,
                    ),
                )
                task_id = int(cursor.lastrowid)
                event_cursor = conn.execute(
                    "INSERT INTO task_events(task_id, from_state, to_state, cause, at) "
                    "VALUES (?, NULL, 'queued', 'created', ?)",
                    (task_id, created_at),
                )
                seq = int(event_cursor.lastrowid)
        except sqlite3.IntegrityError as exc:  # pragma: no cover - 已在外层校验
            raise LedgerError(ErrorCode.INTERNAL, str(exc), interface=interface) from exc
        task = Task(
            task_id=task_id,
            user_task_id=user_task_id,
            spec=TaskSpec(
                goal=goal,
                acceptance=acceptance,
                deadline=deadline,
                workspace=workspace,
                worker=worker,
                capabilities=tuple(capabilities),
            ),
            state=TaskState.QUEUED,
            assignee=None,
            attempts=0,
            created_at=created_at,
            updated_at=created_at,
        )
        self._emit(
            meta,
            interface,
            task_id=task_id,
            user_task_id=user_task_id,
            args={"state": "queued", "task_events.seq": seq},
            duration_ms=0,
        )
        return task

    @staticmethod
    def _validate_capabilities(capabilities: object, interface: str) -> list[str]:
        if isinstance(capabilities, (str, bytes)) or not isinstance(capabilities, (tuple, list)):
            raise _invalid("capabilities 必须是字符串元组", interface)
        result: list[str] = []
        for item in capabilities:
            if not isinstance(item, str) or not item or len(item) > 64:
                raise _invalid("capability 非法", interface)
            result.append(item)
        return result

    def transition(
        self,
        task_id: int,
        to_state: TaskState,
        cause: str,
        at: str,
        meta: RequestMeta,
        assignee: str | None = None,
    ) -> TaskEvent:
        interface = "transition"
        _require_meta(meta, interface)
        task_id = _positive_int(task_id, "task_id", interface)
        if not isinstance(to_state, TaskState):
            try:
                to_state = TaskState(to_state)
            except ValueError as exc:
                raise _invalid("to_state 非法", interface) from exc
        cause = _check_text(cause, "cause", _CAUSE_LIMIT, interface)
        at = _require_ts(at, "at", interface)
        if to_state is TaskState.DONE:
            raise _conflict("transition 不能把任务置为 done", interface)
        if to_state is TaskState.RUNNING:
            if not isinstance(assignee, str) or not assignee:
                raise _invalid("进入 running 必须带 assignee", interface)
        elif assignee is not None:
            raise _invalid("只有进入 running 才能带 assignee", interface)
        try:
            with self._write(interface) as conn:
                row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                if row is None:
                    raise _not_found("任务不存在", interface)
                current = TaskState(row["state"])
                if current in TERMINAL_TASK_STATES or current is to_state:
                    raise _conflict("当前状态不允许该迁移", interface)
                if to_state not in _ALLOWED_TRANSITIONS.get(current, frozenset()):
                    raise _conflict(f"不允许从 {current.value} 迁移到 {to_state.value}", interface)
                if at < row["updated_at"]:
                    raise _invalid("at 不得早于任务当前 updated_at", interface)
                new_assignee = row["assignee"]
                attempts = int(row["attempts"])
                if to_state is TaskState.RUNNING:
                    new_assignee = assignee
                    attempts += 1
                elif to_state is TaskState.QUEUED or current is TaskState.QUEUED:
                    new_assignee = None
                conn.execute(
                    "UPDATE tasks SET state = ?, assignee = ?, attempts = ?, updated_at = ? WHERE task_id = ?",
                    (to_state.value, new_assignee, attempts, at, task_id),
                )
                cursor = conn.execute(
                    "INSERT INTO task_events(task_id, from_state, to_state, cause, at) VALUES (?, ?, ?, ?, ?)",
                    (task_id, current.value, to_state.value, cause, at),
                )
                seq = int(cursor.lastrowid)
                user_task_id = int(row["user_task_id"])
        except sqlite3.IntegrityError as exc:
            raise _conflict("占用约束冲突", interface) from exc
        event = TaskEvent(seq=seq, task_id=task_id, from_state=current, to_state=to_state, cause=cause, at=at)
        self._emit(
            meta,
            interface,
            task_id=task_id,
            user_task_id=user_task_id,
            args={
                "from_state": current.value,
                "to_state": to_state.value,
                "cause": cause,
                "task_events.seq": seq,
            },
            duration_ms=0,
        )
        return event

    def attach_result(self, result: TaskResult, meta: RequestMeta, at: str) -> TaskEvent:
        interface = "attach_result"
        _require_meta(meta, interface)
        if not isinstance(result, TaskResult):
            raise _invalid("result 类型非法", interface)
        task_id = _positive_int(result.task_id, "task_id", interface)
        summary = _check_text(result.summary, "summary", _SUMMARY_LIMIT, interface)
        refs = self._validate_refs(result.refs, interface)
        usage = self._validate_usage(result.usage, interface)
        at = _require_ts(at, "at", interface)
        refs_json = canonical_json(refs)
        usage_json = canonical_json(usage) if usage is not None else None
        try:
            with self._write(interface) as conn:
                row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                if row is None:
                    raise _not_found("任务不存在", interface)
                state = TaskState(row["state"])
                if meta.actor != row["assignee"]:
                    raise _conflict("只有当前持有者可以交结果", interface)
                if state is TaskState.DONE:
                    stored_refs = _decode_json_list(row["result_refs"])
                    stored_usage = _decode_json_usage(row["result_usage"])
                    if row["result_summary"] == summary and stored_refs == refs and stored_usage == usage:
                        event_row = conn.execute(
                            "SELECT * FROM task_events WHERE task_id = ? AND to_state = 'done' ORDER BY seq LIMIT 1",
                            (task_id,),
                        ).fetchone()
                        if event_row is None:  # pragma: no cover
                            raise LedgerError(ErrorCode.INTERNAL, "done 事件缺失", interface=interface)
                        return self._row_to_event(event_row)
                    raise _conflict("任务已完成且结果不同", interface)
                if state is not TaskState.RUNNING:
                    raise _conflict("只有 running 任务可以交结果", interface)
                if at < row["updated_at"]:
                    raise _invalid("at 不得早于任务当前 updated_at", interface)
                conn.execute(
                    """
                    UPDATE tasks
                    SET state = 'done', result_summary = ?, result_refs = ?, result_usage = ?, updated_at = ?
                    WHERE task_id = ?
                    """,
                    (summary, refs_json, usage_json, at, task_id),
                )
                cursor = conn.execute(
                    "INSERT INTO task_events(task_id, from_state, to_state, cause, at) "
                    "VALUES (?, 'running', 'done', 'result_attached', ?)",
                    (task_id, at),
                )
                seq = int(cursor.lastrowid)
                user_task_id = int(row["user_task_id"])
        except sqlite3.IntegrityError as exc:
            raise _conflict("结果约束冲突", interface) from exc
        event = TaskEvent(
            seq=seq,
            task_id=task_id,
            from_state=TaskState.RUNNING,
            to_state=TaskState.DONE,
            cause="result_attached",
            at=at,
        )
        self._emit(
            meta,
            interface,
            task_id=task_id,
            user_task_id=user_task_id,
            args={
                "from_state": "running",
                "to_state": "done",
                "summary_bytes": utf8_size(summary),
                "refs_count": len(refs),
                "usage_key_count": 0 if usage is None else len(usage),
                "task_events.seq": seq,
            },
            duration_ms=0,
        )
        return event

    @staticmethod
    def _validate_refs(refs: object, interface: str) -> tuple[str, ...]:
        if isinstance(refs, (str, bytes)) or not isinstance(refs, (tuple, list)):
            raise _invalid("refs 必须是字符串元组", interface)
        if len(refs) > _REFS_MAX:
            raise _invalid("refs 超过 32 项", interface)
        result: list[str] = []
        for item in refs:
            if not isinstance(item, str) or utf8_size(item) > _REF_LIMIT:
                raise _invalid("ref 非法或超长", interface)
            result.append(item)
        return tuple(result)

    @staticmethod
    def _validate_usage(usage: object, interface: str) -> dict[str, int] | None:
        if usage is None:
            return None
        if not isinstance(usage, dict):
            raise _invalid("usage 必须是对象或 None", interface)
        result: dict[str, int] = {}
        for key, value in usage.items():
            if not isinstance(key, str):
                raise _invalid("usage 键必须是字符串", interface)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise _invalid("usage 值必须是非负整数", interface)
            result[key] = value
        return result

    # ------------------------------------------------------------------
    # 任务读取
    # ------------------------------------------------------------------
    def task(self, task_id: int) -> Task | None:
        interface = "task"
        task_id = _positive_int(task_id, "task_id", interface)
        with self._read(interface) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return self._row_to_task(row) if row is not None else None

    def result(self, task_id: int) -> TaskResult | None:
        interface = "result"
        task_id = _positive_int(task_id, "task_id", interface)
        with self._read(interface) as conn:
            row = conn.execute(
                "SELECT state, result_summary, result_refs, result_usage FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        if row is None or row["state"] != "done" or row["result_summary"] is None:
            return None
        return TaskResult(
            task_id=task_id,
            summary=str(row["result_summary"]),
            refs=_decode_json_list(row["result_refs"]),
            usage=_decode_json_usage(row["result_usage"]),
        )

    def events(self, task_id: int, since_seq: int = 0) -> tuple[TaskEvent, ...]:
        interface = "events"
        task_id = _positive_int(task_id, "task_id", interface)
        if isinstance(since_seq, bool) or not isinstance(since_seq, int) or since_seq < 0:
            raise _invalid("since_seq 必须是非负整数", interface)
        with self._read(interface) as conn:
            rows = conn.execute(
                "SELECT * FROM task_events WHERE task_id = ? AND seq > ? ORDER BY seq",
                (task_id, since_seq),
            ).fetchall()
        return tuple(self._row_to_event(row) for row in rows)

    def page(self, filter: TaskFilter) -> TaskListPage:
        interface = "page"
        if not isinstance(filter, TaskFilter):
            raise _invalid("filter 类型非法", interface)
        state: TaskState | None = None
        if filter.state is not None:
            try:
                state = filter.state if isinstance(filter.state, TaskState) else TaskState(filter.state)
            except ValueError as exc:
                raise _invalid("state 非法", interface) from exc
        worker = filter.worker
        if worker is not None and (not isinstance(worker, str) or not worker):
            raise _invalid("worker 非法", interface)
        user_task_id = filter.user_task_id
        if user_task_id is not None:
            user_task_id = _positive_int(user_task_id, "user_task_id", interface)
        if isinstance(filter.limit, bool) or not isinstance(filter.limit, int):
            raise _invalid("limit 必须是整数", interface)
        limit = max(1, min(200, filter.limit))
        cursor = _decode_cursor(filter.cursor, interface) if filter.cursor is not None else None
        clauses: list[str] = []
        params: list[object] = []
        if state is not None:
            clauses.append("state = ?")
            params.append(state.value)
        if worker is not None:
            clauses.append("assignee = ?")
            params.append(worker)
        if user_task_id is not None:
            clauses.append("user_task_id = ?")
            params.append(user_task_id)
        if cursor is not None:
            clauses.append("(updated_at < ? OR (updated_at = ? AND task_id < ?))")
            params.extend([cursor[0], cursor[0], cursor[1]])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM tasks {where} ORDER BY updated_at DESC, task_id DESC LIMIT ?"
        params.append(limit + 1)
        with self._read(interface) as conn:
            rows = conn.execute(sql, params).fetchall()
        more = len(rows) > limit
        kept = rows[:limit]
        tasks = tuple(self._row_to_task(row) for row in kept)
        next_cursor = None
        if more and kept:
            last = kept[-1]
            next_cursor = _encode_cursor(str(last["updated_at"]), int(last["task_id"]))
        return TaskListPage(tasks=tasks, next_cursor=next_cursor)

    # ------------------------------------------------------------------
    # lead 触发
    # ------------------------------------------------------------------
    def append_lead_trigger(
        self,
        user_task_id: int,
        task_id: int,
        kind: LeadTriggerKind,
        at: str,
        meta: RequestMeta,
    ) -> LeadTrigger:
        interface = "append_lead_trigger"
        _require_meta(meta, interface)
        user_task_id = _positive_int(user_task_id, "user_task_id", interface)
        task_id = _positive_int(task_id, "task_id", interface)
        try:
            kind = kind if isinstance(kind, LeadTriggerKind) else LeadTriggerKind(kind)
        except ValueError as exc:
            raise _invalid("kind 非法", interface) from exc
        at = _require_ts(at, "at", interface)
        try:
            with self._write(interface) as conn:
                user_row = conn.execute(
                    "SELECT state FROM user_tasks WHERE user_task_id = ?", (user_task_id,)
                ).fetchone()
                if user_row is None:
                    raise _not_found("用户任务不存在", interface)
                if UserTaskState(user_row["state"]) is not UserTaskState.OPEN:
                    raise _conflict("用户任务不是 open", interface)
                task_row = conn.execute("SELECT user_task_id FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                if task_row is None:
                    raise _not_found("任务不存在", interface)
                if int(task_row["user_task_id"]) != user_task_id:
                    raise _invalid("任务不属于该用户任务", interface)
                cursor = conn.execute(
                    "INSERT INTO lead_triggers(user_task_id, task_id, kind, at, delivered_at) "
                    "VALUES (?, ?, ?, ?, NULL)",
                    (user_task_id, task_id, kind.value, at),
                )
                seq = int(cursor.lastrowid)
        except sqlite3.IntegrityError as exc:  # pragma: no cover - 已校验外键
            raise LedgerError(ErrorCode.INTERNAL, str(exc), interface=interface) from exc
        trigger = LeadTrigger(seq=seq, user_task_id=user_task_id, task_id=task_id, kind=kind, at=at)
        self._emit(
            meta,
            interface,
            task_id=task_id,
            user_task_id=user_task_id,
            args={"kind": kind.value, "lead_triggers.seq": seq},
            duration_ms=0,
        )
        return trigger

    def pending_lead_triggers(self, limit: int = 50) -> tuple[LeadTrigger, ...]:
        interface = "pending_lead_triggers"
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise _invalid("limit 必须是整数", interface)
        effective = max(1, min(200, limit))
        with self._read(interface) as conn:
            rows = conn.execute(
                """
                SELECT l.* FROM lead_triggers AS l
                JOIN user_tasks AS u ON l.user_task_id = u.user_task_id
                WHERE l.delivered_at IS NULL AND u.state = 'open'
                ORDER BY l.seq ASC LIMIT ?
                """,
                (effective,),
            ).fetchall()
        return tuple(self._row_to_trigger(row) for row in rows)

    def mark_lead_trigger_delivered(self, seq: int, at: str, meta: RequestMeta) -> Ack:
        interface = "mark_lead_trigger_delivered"
        try:
            _require_meta(meta, interface)
            seq = _positive_int(seq, "seq", interface)
            at = _require_ts(at, "at", interface)
        except LedgerError as exc:
            return Ack(ok=False, error=exc.envelope)
        try:
            with self._write(interface) as conn:
                row = conn.execute(
                    "SELECT delivered_at, task_id, user_task_id FROM lead_triggers WHERE seq = ?",
                    (seq,),
                ).fetchone()
                if row is None:
                    return Ack(ok=False, error=ErrorEnvelope(ErrorCode.NOT_FOUND, "触发不存在"))
                if row["delivered_at"] is not None:
                    return Ack(ok=True)
                conn.execute(
                    "UPDATE lead_triggers SET delivered_at = ? WHERE seq = ? AND delivered_at IS NULL",
                    (at, seq),
                )
                task_id = int(row["task_id"])
                user_task_id = int(row["user_task_id"])
        except LedgerError as exc:
            return Ack(ok=False, error=exc.envelope)
        self._emit(
            meta,
            interface,
            task_id=task_id,
            user_task_id=user_task_id,
            args={"seq": seq, "delivered_at": at},
            duration_ms=0,
        )
        return Ack(ok=True)


__all__ = ["TaskLedger"]

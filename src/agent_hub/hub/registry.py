"""注册表：当前 worker session 的持久快照，落在共享 SQLite 的 ``agents`` 表。"""

from __future__ import annotations

import re
import sqlite3

from agent_hub.audit import AuditLog
from agent_hub.domain import (
    Ack,
    AgentDescriptor,
    AgentPage,
    AgentQuery,
    AgentState,
    AuditRecord,
    ErrorCode,
    ErrorEnvelope,
    RequestMeta,
    utc_now_ts,
)
from agent_hub.errors import AuditError, RegistryError, StorageError
from agent_hub.observability import get_logger
from agent_hub.serde import canonical_json, utf8_size
from agent_hub.storage import StorageHandle

_LOG = get_logger("registry")

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _invalid(message: str) -> RegistryError:
    return RegistryError(message, code=ErrorCode.INVALID_ARGUMENT)


def _validate_meta(meta: RequestMeta) -> None:
    if not isinstance(meta, RequestMeta):
        raise _invalid("meta 类型非法")
    if not isinstance(meta.trace_id, str) or not meta.trace_id:
        raise _invalid("meta.trace_id 不能为空")
    if not isinstance(meta.actor, str) or not meta.actor:
        raise _invalid("meta.actor 不能为空")


def _valid_name(value: object, name: str) -> str:
    if not isinstance(value, str) or not (1 <= len(value) <= 64) or not _NAME_RE.match(value):
        raise _invalid(f"{name} 格式非法")
    return value


def _valid_session_id(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise _invalid("session_id 非法")
    if any(char.isspace() or ord(char) < 32 for char in value):
        raise _invalid("session_id 含有空白或控制字符")
    return value


def _normalize_capabilities(value: object) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list)):
        raise _invalid("capabilities 必须是字符串元组")
    if len(value) > 16:
        raise _invalid("capabilities 最多 16 项")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not (1 <= len(item) <= 64):
            raise _invalid("capability 非法")
        if any(char.isspace() or ord(char) < 32 for char in item):
            raise _invalid("capability 含有空白或控制字符")
        result.append(item)
    return tuple(sorted(set(result)))


class Registry:
    """worker session 注册表。"""

    def __init__(self, audit: AuditLog, storage: StorageHandle | None = None) -> None:
        self._audit = audit
        self._storage = storage

    def attach(self, storage: StorageHandle) -> None:
        """挂载账本打开的共享存储句柄。"""
        self._storage = storage

    @property
    def storage(self) -> StorageHandle:
        if self._storage is None or self._storage.closed:
            raise RegistryError("注册表存储不可用", code=ErrorCode.UNAVAILABLE)
        return self._storage

    def _emit(
        self,
        meta: RequestMeta,
        kind: str,
        *,
        task_id: int | None,
        target: str,
        args: dict[str, object],
        method: str,
    ) -> None:
        record = AuditRecord(
            ts=utc_now_ts(),
            layer="hub",
            kind=kind,
            actor=meta.actor,
            target=target,
            direction="internal",
            result="ok",
            task_id=task_id,
            trace_id=meta.trace_id,
            method=method,
            args=args,
        )
        try:
            self._audit.emit(record)
        except AuditError as exc:
            _LOG.warning("注册表审计投递失败：kind=%s 错误=%s", kind, exc.code.value)

    @staticmethod
    def _row_to_descriptor(row: sqlite3.Row) -> AgentDescriptor:
        capabilities = ()
        raw = row["capabilities"]
        if raw:
            import json

            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    capabilities = tuple(str(item) for item in parsed)
            except json.JSONDecodeError:  # pragma: no cover
                pass
        return AgentDescriptor(
            agent_id=str(row["agent_id"]),
            profile=str(row["profile"]),
            role=str(row["role"]),
            capabilities=capabilities,
            state=AgentState(row["state"]),
            current_task=int(row["current_task"]) if row["current_task"] is not None else None,
            session_id=row["session_id"],
            updated_at=str(row["updated_at"]),
        )

    def register(self, descriptor: AgentDescriptor, meta: RequestMeta) -> Ack:
        """登记或同名覆盖 worker session；一律写 idle。"""
        try:
            _validate_meta(meta)
            if not isinstance(descriptor, AgentDescriptor):
                raise _invalid("descriptor 类型非法")
            agent_id = _valid_name(descriptor.agent_id, "agent_id")
            profile = _valid_name(descriptor.profile, "profile")
            if descriptor.role != "worker":
                raise _invalid("注册表只接受 role = worker")
            session_id = _valid_session_id(descriptor.session_id)
            capabilities = _normalize_capabilities(descriptor.capabilities)
        except RegistryError as exc:
            return Ack(ok=False, error=exc.envelope)
        now = utc_now_ts()
        capabilities_json = canonical_json(capabilities)
        try:
            with self.storage.write_transaction() as conn:
                existing = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
                if existing is not None and existing["state"] == AgentState.BUSY.value:
                    return Ack(ok=False, error=ErrorEnvelope(ErrorCode.CONFLICT, "worker 正忙，不能覆盖登记"))
                duplicate = conn.execute(
                    "SELECT agent_id FROM agents WHERE session_id = ? AND agent_id <> ?",
                    (session_id, agent_id),
                ).fetchone()
                if duplicate is not None:
                    return Ack(
                        ok=False,
                        error=ErrorEnvelope(ErrorCode.CONFLICT, "session_id 已被另一行登记"),
                    )
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO agents(
                            agent_id, profile, role, capabilities, state, current_task, session_id, updated_at
                        )
                        VALUES (?, ?, 'worker', ?, 'idle', NULL, ?, ?)
                        """,
                        (agent_id, profile, capabilities_json, session_id, now),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE agents
                        SET profile = ?, role = 'worker', capabilities = ?, state = 'idle',
                            current_task = NULL, session_id = ?, updated_at = ?
                        WHERE agent_id = ?
                        """,
                        (profile, capabilities_json, session_id, now, agent_id),
                    )
        except sqlite3.IntegrityError:
            return Ack(ok=False, error=ErrorEnvelope(ErrorCode.CONFLICT, "session_id 已被另一行登记"))
        except StorageError as exc:
            return Ack(ok=False, error=exc.envelope)
        self._emit(
            meta,
            "registry.register",
            task_id=None,
            target=agent_id,
            args={
                "agent_id": agent_id,
                "profile": profile,
                "role": "worker",
                "capability_count": len(capabilities),
                "has_session_id": True,
            },
            method="register",
        )
        return Ack(ok=True)

    def occupy(self, agent_id: str, task_id: int, meta: RequestMeta) -> bool:
        """把空闲 worker 占用给一个任务；失败返回 False，不改行。"""
        _validate_meta(meta)
        agent_id = _valid_name(agent_id, "agent_id")
        if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
            raise _invalid("task_id 必须是正整数")
        now = utc_now_ts()
        try:
            with self.storage.write_transaction() as conn:
                row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
                if row is None or row["state"] == AgentState.OFFLINE.value:
                    return False
                if row["state"] == AgentState.BUSY.value:
                    return row["current_task"] == task_id
                conn.execute(
                    "UPDATE agents SET state = 'busy', current_task = ?, updated_at = ? WHERE agent_id = ?",
                    (task_id, now, agent_id),
                )
        except sqlite3.IntegrityError:
            return False
        except StorageError:
            raise
        self._emit(
            meta,
            "registry.occupy",
            task_id=task_id,
            target=agent_id,
            args={"agent_id": agent_id, "task_id": task_id},
            method="occupy",
        )
        return True

    def release(self, agent_id: str, meta: RequestMeta) -> Ack:
        """清空当前任务，保留 session；离线保持离线。"""
        try:
            _validate_meta(meta)
            agent_id = _valid_name(agent_id, "agent_id")
        except RegistryError as exc:
            return Ack(ok=False, error=exc.envelope)
        now = utc_now_ts()
        old_task: int | None = None
        changed = False
        try:
            with self.storage.write_transaction() as conn:
                row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
                if row is None:
                    return Ack(ok=False, error=ErrorEnvelope(ErrorCode.NOT_FOUND, "worker 不在册"))
                if row["state"] == AgentState.BUSY.value:
                    old_task = int(row["current_task"]) if row["current_task"] is not None else None
                    conn.execute(
                        "UPDATE agents SET state = 'idle', current_task = NULL, updated_at = ? WHERE agent_id = ?",
                        (now, agent_id),
                    )
                    changed = True
        except StorageError as exc:
            return Ack(ok=False, error=exc.envelope)
        if changed:
            self._emit(
                meta,
                "registry.release",
                task_id=old_task,
                target=agent_id,
                args={"agent_id": agent_id, "task_id": old_task},
                method="release",
            )
        return Ack(ok=True)

    def mark_offline(self, agent_id: str, reason: str, meta: RequestMeta) -> Ack:
        """标记离线，清空占用与 session。"""
        try:
            _validate_meta(meta)
            agent_id = _valid_name(agent_id, "agent_id")
            if not isinstance(reason, str) or not reason or utf8_size(reason) > 512:
                raise _invalid("reason 必须是 1..512 字节的非空字符串")
        except RegistryError as exc:
            return Ack(ok=False, error=exc.envelope)
        now = utc_now_ts()
        old_task: int | None = None
        old_session: str | None = None
        changed = False
        try:
            with self.storage.write_transaction() as conn:
                row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
                if row is None:
                    return Ack(ok=False, error=ErrorEnvelope(ErrorCode.NOT_FOUND, "worker 不在册"))
                old_task = int(row["current_task"]) if row["current_task"] is not None else None
                old_session = row["session_id"]
                if row["state"] == AgentState.OFFLINE.value and old_task is None and old_session is None:
                    return Ack(ok=True)
                conn.execute(
                    """
                    UPDATE agents
                    SET state = 'offline', current_task = NULL, session_id = NULL, updated_at = ?
                    WHERE agent_id = ?
                    """,
                    (now, agent_id),
                )
                changed = True
        except StorageError as exc:
            return Ack(ok=False, error=exc.envelope)
        if changed:
            self._emit(
                meta,
                "registry.offline",
                task_id=old_task,
                target=agent_id,
                args={
                    "agent_id": agent_id,
                    "reason": reason,
                    "task_id": old_task,
                    "session_id": old_session,
                },
                method="mark_offline",
            )
        return Ack(ok=True)

    def get(self, agent_id: str) -> AgentDescriptor | None:
        """按名字取快照，不存在返回 None。"""
        if not isinstance(agent_id, str) or not agent_id:
            return None
        with self.storage.read_transaction() as conn:
            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
        return self._row_to_descriptor(row) if row is not None else None

    def page(self, query: AgentQuery) -> AgentPage:
        """按能力与 profile 过滤列出全部在册 worker，按 agent_id 升序。"""
        if not isinstance(query, AgentQuery):
            raise _invalid("query 类型非法")
        if query.capability is not None and not isinstance(query.capability, str):
            raise _invalid("capability 非法")
        if query.profile is not None and not isinstance(query.profile, str):
            raise _invalid("profile 非法")
        with self.storage.read_transaction() as conn:
            rows = conn.execute("SELECT * FROM agents ORDER BY agent_id ASC").fetchall()
        descriptors = [self._row_to_descriptor(row) for row in rows]
        if query.capability:
            descriptors = [item for item in descriptors if query.capability in item.capabilities]
        if query.profile:
            descriptors = [item for item in descriptors if item.profile == query.profile]
        return AgentPage(agents=tuple(descriptors), profiles=())

    def reset_stale_sessions(self) -> int:
        """启动复位：所有旧行置 offline，清占用与会话。"""
        now = utc_now_ts()
        old_rows: list[sqlite3.Row] = []
        with self.storage.write_transaction() as conn:
            old_rows = conn.execute("SELECT * FROM agents").fetchall()
            if not old_rows:
                return 0
            conn.execute(
                "UPDATE agents SET state = 'offline', current_task = NULL, session_id = NULL, updated_at = ?",
                (now,),
            )
        meta = RequestMeta(trace_id=f"startup-reset-{now}", actor="hub")
        for row in old_rows:
            old_task = int(row["current_task"]) if row["current_task"] is not None else None
            self._emit(
                meta,
                "registry.offline",
                task_id=old_task,
                target=str(row["agent_id"]),
                args={
                    "agent_id": str(row["agent_id"]),
                    "reason": "startup_reset",
                    "task_id": old_task,
                    "session_id": row["session_id"],
                },
                method="reset_stale_sessions",
            )
        return len(old_rows)


__all__ = ["Registry"]

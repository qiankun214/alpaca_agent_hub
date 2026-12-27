"""共享 SQLite 存储：任务账本与注册表共用同一个库、写连接与写锁。

建表、打开校验与事务隔离在这里统一实现；业务表读写由任务账本与注册表各自负责。
"""

from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from agent_hub.errors import StorageError

SCHEMA_VERSION = 1

TABLE_NAMES: frozenset[str] = frozenset({"user_tasks", "tasks", "task_events", "lead_triggers", "agents"})
INDEX_NAMES: frozenset[str] = frozenset(
    {
        "ux_tasks_active_assignee",
        "ix_tasks_user_task",
        "ix_tasks_state_updated",
        "ix_tasks_updated",
        "ix_tasks_assignee_state",
        "ix_task_events_task_seq",
        "ix_lead_triggers_pending",
        "ux_agents_current_task",
        "ux_agents_session_id",
        "ix_agents_profile_workspace_state",
    }
)

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE user_tasks (
        user_task_id INTEGER PRIMARY KEY AUTOINCREMENT,
        request TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'done', 'cancelled')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE tasks (
        task_id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_task_id INTEGER NOT NULL REFERENCES user_tasks(user_task_id),
        goal TEXT NOT NULL,
        acceptance TEXT NOT NULL,
        deadline TEXT NOT NULL,
        workspace TEXT NOT NULL CHECK (workspace <> ''),
        worker TEXT NOT NULL,
        capabilities TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'blocked', 'done', 'failed', 'cancelled')),
        assignee TEXT,
        attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
        result_summary TEXT,
        result_refs TEXT,
        result_usage TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        CHECK (state NOT IN ('running', 'blocked') OR assignee IS NOT NULL),
        CHECK (state <> 'done' OR (result_summary IS NOT NULL AND result_refs IS NOT NULL)),
        CHECK (state = 'done' OR (result_summary IS NULL AND result_refs IS NULL AND result_usage IS NULL)),
        CHECK (deadline > created_at)
    )
    """,
    """
    CREATE TABLE task_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER NOT NULL REFERENCES tasks(task_id),
        from_state TEXT CHECK (from_state IS NULL OR from_state IN
            ('queued', 'running', 'blocked', 'done', 'failed', 'cancelled')),
        to_state TEXT NOT NULL CHECK (to_state IN
            ('queued', 'running', 'blocked', 'done', 'failed', 'cancelled')),
        cause TEXT NOT NULL,
        at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE lead_triggers (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        user_task_id INTEGER NOT NULL REFERENCES user_tasks(user_task_id),
        task_id INTEGER NOT NULL REFERENCES tasks(task_id),
        kind TEXT NOT NULL CHECK (kind IN ('task_done', 'task_failed', 'task_cancelled', 'awaiting_decision')),
        at TEXT NOT NULL,
        delivered_at TEXT
    )
    """,
    """
    CREATE TABLE agents (
        agent_id TEXT PRIMARY KEY NOT NULL,
        profile TEXT NOT NULL,
        runtime TEXT NOT NULL CHECK (runtime IN ('dsh', 'claude')),
        role TEXT NOT NULL DEFAULT 'worker' CHECK (role = 'worker'),
        capabilities TEXT NOT NULL,
        workspace TEXT NOT NULL CHECK (workspace <> ''),
        state TEXT NOT NULL DEFAULT 'idle' CHECK (state IN ('idle', 'busy', 'offline')),
        hibernated INTEGER NOT NULL DEFAULT 0 CHECK (hibernated IN (0, 1)),
        current_task INTEGER REFERENCES tasks(task_id),
        session_id TEXT,
        updated_at TEXT NOT NULL,
        CHECK (state <> 'busy' OR (current_task IS NOT NULL AND session_id IS NOT NULL)),
        CHECK (state <> 'idle' OR (current_task IS NULL AND session_id IS NOT NULL)),
        CHECK (state <> 'offline' OR (current_task IS NULL AND hibernated = 0)),
        CHECK (hibernated = 0 OR (state IN ('idle', 'busy') AND session_id IS NOT NULL))
    )
    """,
    "CREATE UNIQUE INDEX ux_tasks_active_assignee ON tasks(assignee) WHERE state IN ('running', 'blocked')",
    "CREATE INDEX ix_tasks_user_task ON tasks(user_task_id, updated_at DESC, task_id DESC)",
    "CREATE INDEX ix_tasks_state_updated ON tasks(state, updated_at DESC, task_id DESC)",
    "CREATE INDEX ix_tasks_updated ON tasks(updated_at DESC, task_id DESC)",
    "CREATE INDEX ix_tasks_assignee_state ON tasks(assignee, state)",
    "CREATE INDEX ix_task_events_task_seq ON task_events(task_id, seq)",
    "CREATE INDEX ix_lead_triggers_pending ON lead_triggers(seq) WHERE delivered_at IS NULL",
    "CREATE UNIQUE INDEX ux_agents_current_task ON agents(current_task) WHERE current_task IS NOT NULL",
    "CREATE UNIQUE INDEX ux_agents_session_id ON agents(session_id) WHERE session_id IS NOT NULL",
    "CREATE INDEX ix_agents_profile_workspace_state ON agents(profile, workspace, state, hibernated)",
)

_EXPECTED_COLUMNS: dict[str, tuple[str, ...]] = {
    "user_tasks": ("user_task_id", "request", "state", "created_at", "updated_at"),
    "tasks": (
        "task_id",
        "user_task_id",
        "goal",
        "acceptance",
        "deadline",
        "workspace",
        "worker",
        "capabilities",
        "state",
        "assignee",
        "attempts",
        "result_summary",
        "result_refs",
        "result_usage",
        "created_at",
        "updated_at",
    ),
    "task_events": ("seq", "task_id", "from_state", "to_state", "cause", "at"),
    "lead_triggers": ("seq", "user_task_id", "task_id", "kind", "at", "delivered_at"),
    "agents": (
        "agent_id",
        "profile",
        "runtime",
        "role",
        "capabilities",
        "workspace",
        "state",
        "hibernated",
        "current_task",
        "session_id",
        "updated_at",
    ),
}

_PRIMARY_KEYS: dict[str, str] = {
    "user_tasks": "user_task_id",
    "tasks": "task_id",
    "task_events": "seq",
    "lead_triggers": "seq",
    "agents": "agent_id",
}

_OBJECT_RE = re.compile(r"^create\s+(table|unique\s+index|index)\s+([a-z0-9_]+)")


def _normalize_sql(statement: str) -> str:
    return " ".join(statement.split()).lower()


def _build_expected_objects() -> dict[str, tuple[str, str]]:
    objects: dict[str, tuple[str, str]] = {}
    for statement in _SCHEMA_STATEMENTS:
        normalized = _normalize_sql(statement)
        match = _OBJECT_RE.match(normalized)
        if match is None:  # pragma: no cover - 代码常量
            raise RuntimeError("schema 语句无法解析")
        kind = "table" if match.group(1) == "table" else "index"
        objects[match.group(2)] = (kind, normalized)
    return objects


_SCHEMA_OBJECTS = _build_expected_objects()


@dataclass(frozen=True, slots=True)
class StorageConfig:
    """共享存储打开配置。"""

    db_path: str
    busy_timeout_ms: int = 5000
    read_pool_size: int = 4
    schema_version: int = SCHEMA_VERSION


@dataclass(slots=True)
class StorageHandle:
    """账本与注册表共用的存储句柄。"""

    config: StorageConfig
    write_conn: sqlite3.Connection
    write_lock: threading.RLock = field(default_factory=threading.RLock)
    read_pool: list[sqlite3.Connection] = field(default_factory=list)
    read_pool_lock: threading.Lock = field(default_factory=threading.Lock)
    closed: bool = False

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        """单个写事务：共享写锁内 BEGIN IMMEDIATE，失败整体回滚。"""
        with self.write_lock:
            if self.closed:
                raise StorageError("共享存储已关闭")
            try:
                self.write_conn.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise _storage_error(exc) from exc
            try:
                yield self.write_conn
                self.write_conn.execute("COMMIT")
            except sqlite3.IntegrityError:
                self._rollback_write()
                raise
            except sqlite3.Error as exc:
                self._rollback_write()
                raise _storage_error(exc) from exc
            except BaseException:
                self._rollback_write()
                raise

    def _rollback_write(self) -> None:
        with contextlib.suppress(sqlite3.Error):
            self.write_conn.execute("ROLLBACK")

    @contextmanager
    def read_transaction(self) -> Iterator[sqlite3.Connection]:
        """只读快照。"""
        if self.closed:
            raise StorageError("共享存储已关闭")
        conn = self._borrow_read()
        try:
            conn.execute("BEGIN")
            yield conn
            conn.execute("ROLLBACK")
        except sqlite3.Error as exc:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise _storage_error(exc) from exc
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise
        finally:
            self._return_read(conn)

    def _borrow_read(self) -> sqlite3.Connection:
        with self.read_pool_lock:
            if self.read_pool:
                return self.read_pool.pop()
        try:
            conn = sqlite3.connect(
                f"file:{self.config.db_path}?mode=ro",
                uri=True,
                timeout=self.config.busy_timeout_ms / 1000,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(f"PRAGMA busy_timeout = {int(self.config.busy_timeout_ms)}")
            conn.execute("PRAGMA query_only = ON")
            return conn
        except sqlite3.Error as exc:
            raise _storage_error(exc) from exc

    def _return_read(self, conn: sqlite3.Connection) -> None:
        with self.read_pool_lock:
            if self.closed or len(self.read_pool) >= self.config.read_pool_size:
                conn.close()
            else:
                self.read_pool.append(conn)

    def close(self) -> None:
        """关闭写连接与只读连接池。"""
        with self.write_lock:
            if self.closed:
                return
            self.closed = True
        with self.read_pool_lock:
            for conn in self.read_pool:
                with contextlib.suppress(sqlite3.Error):
                    conn.close()
            self.read_pool.clear()
        with contextlib.suppress(sqlite3.Error):
            self.write_conn.close()


def _storage_error(exc: sqlite3.Error) -> StorageError:
    text = str(exc)
    lowered = text.lower()
    if "full" in lowered or "disk" in lowered:
        reason = "disk_full"
    elif "locked" in lowered or "busy" in lowered:
        reason = "locked"
    elif "readonly" in lowered or "read-only" in lowered:
        reason = "readonly"
    elif "too big" in lowered:
        reason = "too_big"
    elif "malformed" in lowered or "corrupt" in lowered or "not a database" in lowered:
        reason = "corrupt"
    else:
        reason = "io"
    return StorageError(f"共享存储不可用：{text}", details={"reason": reason})


def _apply_pragmas(conn: sqlite3.Connection, busy_timeout_ms: int) -> None:
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = FULL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")


def _validate_existing_schema(conn: sqlite3.Connection) -> None:
    """校验现有库的列、主键与建表/索引定义，拒绝旧架构的半可用库。"""
    for table_name, expected_columns in _EXPECTED_COLUMNS.items():
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        actual_columns = tuple(str(row[1]) for row in rows)
        if actual_columns != expected_columns:
            raise StorageError(
                f"数据库表 {table_name} 的列与当前 schema 不一致",
                details={"reason": "schema", "table": table_name},
            )
        primary_key = tuple(str(row[1]) for row in rows if int(row[5]) > 0)
        if primary_key != (_PRIMARY_KEYS[table_name],):
            raise StorageError(
                f"数据库表 {table_name} 的主键与当前 schema 不一致",
                details={"reason": "schema", "table": table_name},
            )
    for name, (kind, expected_sql) in _SCHEMA_OBJECTS.items():
        object_type = "table" if kind == "table" else "index"
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = ? AND name = ?",
            (object_type, name),
        ).fetchone()
        if row is None or row[0] is None:
            raise StorageError(
                f"数据库缺少 {object_type}：{name}",
                details={"reason": "schema"},
            )
        if _normalize_sql(str(row[0])) != expected_sql:
            raise StorageError(
                f"数据库 {object_type} {name} 的定义与当前 schema 不一致",
                details={"reason": "schema"},
            )


def _ensure_schema(conn: sqlite3.Connection) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
    }
    indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    if version == 0:
        if tables:
            raise StorageError("数据库已有业务表但 user_version 为 0，拒绝启动")
        try:
            conn.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA_STATEMENTS:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise _storage_error(exc) from exc
        return
    if version != SCHEMA_VERSION:
        raise StorageError(f"数据库 schema 版本不受支持：{version}")
    if not TABLE_NAMES.issubset(tables):
        missing = sorted(TABLE_NAMES - tables)
        raise StorageError(f"数据库缺少表：{', '.join(missing)}")
    if not INDEX_NAMES.issubset(indexes):
        missing = sorted(INDEX_NAMES - indexes)
        raise StorageError(f"数据库缺少索引：{', '.join(missing)}")
    _validate_existing_schema(conn)


def open_storage(config: StorageConfig) -> StorageHandle:
    """打开共享库、校验完整性并按需建表；失败明确抛 StorageError。"""
    if config.schema_version != SCHEMA_VERSION:
        raise StorageError(f"不支持的 schema 版本：{config.schema_version}")
    path = Path(config.db_path)
    if not path.is_absolute():
        path = Path.cwd() / path
    directory = path.parent
    try:
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
    except OSError as exc:
        raise StorageError(f"无法创建状态目录：{directory}", details={"reason": "os"}) from exc
    try:
        conn = sqlite3.connect(
            str(path),
            timeout=config.busy_timeout_ms / 1000,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        raise _storage_error(exc) from exc
    try:
        _apply_pragmas(conn, config.busy_timeout_ms)
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)
        check = conn.execute("PRAGMA quick_check").fetchone()
        if not check or check[0] != "ok":
            raise StorageError("数据库完整性检查失败", details={"reason": "quick_check"})
        _ensure_schema(conn)
    except StorageError:
        conn.close()
        raise
    except sqlite3.Error as exc:
        conn.close()
        raise _storage_error(exc) from exc
    except Exception:
        conn.close()
        raise
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(path) + suffix)
        if candidate.exists():
            with contextlib.suppress(OSError):
                os.chmod(candidate, 0o600)
    return StorageHandle(config=config, write_conn=conn)


__all__ = [
    "INDEX_NAMES",
    "SCHEMA_VERSION",
    "TABLE_NAMES",
    "StorageConfig",
    "StorageHandle",
    "open_storage",
]

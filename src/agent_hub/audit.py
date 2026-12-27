"""审计日志：只追加 JSON Lines、哈希链、脱敏与单写线程。

对外接口严格为 ``emit`` / ``flush`` / ``last_hash``；``open`` 与 ``close`` 由装配层调用。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_hub.domain import (
    AUDIT_DIRECTIONS,
    AUDIT_LAYERS,
    Ack,
    AuditRecord,
    ErrorCode,
    ErrorEnvelope,
    is_valid_ts,
    utc_now_ts,
)
from agent_hub.errors import AuditError
from agent_hub.observability import get_logger
from agent_hub.serde import canonical_json, json_bytes, sha256_text, utf8_size

try:  # pragma: no cover - 非 Linux 平台没有 fcntl
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

GENESIS = "sha256:" + "0" * 64
DEFAULT_FILENAME = "audit.jsonl"
DEFAULT_LOCK_FILENAME = "writer.lock"
DEFAULT_LINE_BUDGET = 8192
DEFAULT_QUEUE_CAPACITY = 1024

_LOG = get_logger("audit")

_SENSITIVE_KEY_PARTS = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "authorization",
    "cookie",
    "credential",
    "api_key",
    "apikey",
    "private_key",
    "client_secret",
    "access_key",
)
_BODY_KEYS = frozenset({"prompt", "text", "body", "content", "request"})

_TEXT_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?i)\b(token|secret|password|passwd|api[_-]?key|access[_-]?token|refresh[_-]?token)"
            r"(\s*[=:]\s*)\S+"
        ),
        r"\1\2<redacted>",
    ),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer <redacted>"),
    (re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1<redacted>@"),
    (re.compile(r"ghp_[A-Za-z0-9]{20,}"), "<redacted>"),
    (re.compile(r"sk-[A-Za-z0-9]{16,}"), "<redacted>"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "<redacted>"),
    (re.compile(r"(?i)(--password|--token)(\s+|=)\S+"), r"\1\2<redacted>"),
)


@dataclass(frozen=True, slots=True)
class AuditConfig:
    """审计的启动配置。"""

    dir: str
    filename: str = DEFAULT_FILENAME
    line_budget_bytes: int = DEFAULT_LINE_BUDGET
    lock_filename: str = DEFAULT_LOCK_FILENAME
    queue_capacity: int = DEFAULT_QUEUE_CAPACITY


@dataclass(slots=True)
class _QueuedRecord:
    seq: int
    line: bytes


@dataclass(slots=True)
class _FlushBarrier:
    event: threading.Event = field(default_factory=threading.Event)
    error: ErrorEnvelope | None = None


@dataclass(slots=True)
class AuditFault:
    """写盘失败的锁存信息。"""

    code: ErrorCode = ErrorCode.UNAVAILABLE
    message: str = "审计写盘失败"
    first_seq: int | None = None
    at: str = ""
    cause: str | None = None


def _redact_text(value: str) -> str:
    result = value
    for pattern, replacement in _TEXT_REDACTIONS:
        result = pattern.sub(replacement, result)
    return result


def _summary(value: Any) -> dict[str, object]:
    text = canonical_json(value)
    return {"sha256": sha256_text(text), "bytes": utf8_size(text)}


def redact(value: Any) -> Any:
    """递归脱敏参数；正文类字段只保留摘要与长度。"""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            lowered = key_text.lower()
            if any(part in lowered for part in _SENSITIVE_KEY_PARTS):
                result[key_text] = "<redacted>"
            elif lowered in _BODY_KEYS:
                if isinstance(item, str):
                    result[key_text] = {"sha256": sha256_text(item), "bytes": utf8_size(item)}
                else:
                    result[key_text] = _summary(item)
            else:
                result[key_text] = redact(item)
        return result
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, tuple):
        return [redact(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    return value


def _replace_long_strings(value: Any, *, limit: int = 64) -> Any:
    if isinstance(value, dict):
        return {str(key): _replace_long_strings(item, limit=limit) for key, item in value.items()}
    if isinstance(value, list):
        return [_replace_long_strings(item, limit=limit) for item in value]
    if isinstance(value, str) and utf8_size(value) > limit:
        return _summary(value)
    return value


class AuditLog:
    """只追加 JSON Lines 审计日志。"""

    def __init__(self, config: AuditConfig | str | Path) -> None:
        if not isinstance(config, AuditConfig):
            config = AuditConfig(dir=str(config))
        self.config = config
        self.dir = Path(config.dir)
        self.path = self.dir / config.filename
        self.lock_path = self.dir / config.lock_filename
        self._cond = threading.Condition(threading.Lock())
        self._queue: deque[_QueuedRecord | _FlushBarrier] = deque()
        self._last_seq = 0
        self._chain_tail = GENESIS
        self._closed = False
        self._opened = False
        self._fault: AuditFault | None = None
        self._file: Any = None
        self._lock_fd: int | None = None
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def open(self) -> None:
        """建目录、取单写者锁、恢复链尾并启动写线程。"""
        if self._opened:
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        self._acquire_lock()
        try:
            self._file = self.path.open("a+b")
            os.chmod(self.path, 0o600)
            self._load_chain()
        except Exception:
            if self._file is not None:
                self._file.close()
                self._file = None
            self._release_lock()
            raise
        self._opened = True
        self._thread = threading.Thread(target=self._write_loop, name="agent-hub-audit", daemon=True)
        self._thread.start()

    def close(self) -> None:
        """停止写线程并释放文件锁；调用方应先 flush。"""
        if not self._opened:
            return
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=10)
        if self._file is not None:
            try:
                self._file.flush()
                os.fsync(self._file.fileno())
            except OSError:  # pragma: no cover
                _LOG.exception("关闭审计文件时刷盘失败")
            with contextlib.suppress(OSError):
                self._file.close()
            self._file = None
        self._release_lock()
        self._opened = False

    @property
    def opened(self) -> bool:
        """审计日志当前是否已打开。"""
        return self._opened

    def _acquire_lock(self) -> None:
        self._lock_fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.chmod(self.lock_path, 0o600)
        if fcntl is None:  # pragma: no cover
            return
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(self._lock_fd)
            self._lock_fd = None
            raise AuditError(ErrorCode.CONFLICT, f"审计文件已被另一个 hub 占用：{self.lock_path}") from exc

    def _release_lock(self) -> None:
        if self._lock_fd is None:
            return
        if fcntl is not None:  # pragma: no branch
            with contextlib.suppress(OSError):
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
        os.close(self._lock_fd)
        self._lock_fd = None

    def _load_chain(self) -> None:
        """定位最后一条完整行，恢复 seq 与链尾；损坏尾部按契约处理。"""
        self._file.seek(0, os.SEEK_END)
        size = self._file.tell()
        if size == 0:
            self._last_seq = 0
            self._chain_tail = GENESIS
            return
        self._file.seek(0)
        data = self._file.read()
        lines = data.split(b"\n")
        if lines and lines[-1] != b"":
            # 崩溃留下的半行：截到最后一条完整行。
            valid = data[: size - len(lines[-1])]
            _LOG.warning("审计文件尾部存在不完整行，已截断 %d 字节", len(lines[-1]))
            self._file.seek(len(valid))
            self._file.truncate()
            self._file.flush()
            os.fsync(self._file.fileno())
            lines = valid.split(b"\n")
        complete = [line for line in lines if line]
        if not complete:
            self._last_seq = 0
            self._chain_tail = GENESIS
            return
        parsed: list[dict[str, Any]] = []
        for raw in complete[-2:]:
            try:
                item = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise AuditError(ErrorCode.UNAVAILABLE, "审计文件尾部不是合法 JSON，拒绝启动") from exc
            if not isinstance(item, dict) or "hash" not in item or "prev_hash" not in item:
                raise AuditError(ErrorCode.UNAVAILABLE, "审计文件尾部字段缺失，拒绝启动")
            parsed.append(item)
        if len(parsed) == 2:
            previous, last = parsed
            if last.get("prev_hash") != previous.get("hash") or last.get("seq") != previous.get("seq", 0) + 1:
                raise AuditError(ErrorCode.UNAVAILABLE, "审计文件尾部链不连续，拒绝启动")
        last = parsed[-1]
        seq = last.get("seq")
        if not isinstance(seq, int) or seq <= 0:
            raise AuditError(ErrorCode.UNAVAILABLE, "审计文件尾部序号非法，拒绝启动")
        body = {key: value for key, value in last.items() if key != "hash"}
        expected = self._hash(prev_hash=str(body.get("prev_hash", "")), body=body)
        if expected != last.get("hash"):
            raise AuditError(ErrorCode.UNAVAILABLE, "审计文件尾部哈希不匹配，拒绝启动")
        self._last_seq = seq
        self._chain_tail = str(last["hash"])

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def emit(self, record: AuditRecord) -> None:
        """校验、脱敏、取号接链并入队；返回只表示已入队。"""
        if not self._opened:
            raise AuditError(ErrorCode.UNAVAILABLE, "审计日志尚未打开")
        self._validate(record)
        redacted = redact(record.args) if record.args is not None else None
        args_hash = sha256_text(canonical_json(redacted)) if redacted is not None else None
        shrunk = self._shrink_to_fit(record, redacted, args_hash)
        with self._cond:
            while len(self._queue) >= self.config.queue_capacity:
                if self._closed:
                    raise AuditError(ErrorCode.UNAVAILABLE, "审计日志正在关闭")
                if self._fault is not None:
                    raise AuditError(ErrorCode.UNAVAILABLE, self._fault.message)
                self._cond.wait(timeout=0.5)
            if self._closed:
                raise AuditError(ErrorCode.UNAVAILABLE, "审计日志正在关闭")
            if self._fault is not None:
                raise AuditError(ErrorCode.UNAVAILABLE, self._fault.message)
            seq = self._last_seq + 1
            prev = self._chain_tail
            args = shrunk
            line, digest = self._line(record, seq, prev, args, args_hash)
            if len(line) > self.config.line_budget_bytes:
                args = self._shrink_whole(args, args_hash)
                line, digest = self._line(record, seq, prev, args, args_hash)
                if len(line) > self.config.line_budget_bytes:
                    raise AuditError(ErrorCode.INVALID_ARGUMENT, "审计单行超过 8 KiB 配额")
            self._last_seq = seq
            self._chain_tail = digest
            self._queue.append(_QueuedRecord(seq=seq, line=line.encode("utf-8") + b"\n"))
            self._cond.notify_all()

    def flush(self) -> Ack:
        """等待屏障之前的记录写入并 fsync。"""
        if not self._opened:
            return Ack(ok=False, error=ErrorEnvelope(ErrorCode.UNAVAILABLE, "审计日志尚未打开"))
        barrier = _FlushBarrier()
        with self._cond:
            if self._closed:
                return Ack(
                    ok=False,
                    error=ErrorEnvelope(ErrorCode.UNAVAILABLE, "审计日志正在关闭"),
                )
            if self._fault is not None:
                return Ack(ok=False, error=self._fault_envelope())
            self._queue.append(barrier)
            self._cond.notify_all()
        barrier.event.wait()
        if barrier.error is not None:
            return Ack(ok=False, error=barrier.error)
        return Ack(ok=True)

    def last_hash(self) -> str:
        """当前逻辑链尾，不保证已落盘。"""
        with self._cond:
            return self._chain_tail

    # ------------------------------------------------------------------
    # 写线程
    # ------------------------------------------------------------------
    def _write_loop(self) -> None:
        while True:
            with self._cond:
                while not self._queue and not self._closed:
                    self._cond.wait()
                if not self._queue:
                    if self._closed:
                        return
                    continue
                item = self._queue[0]
                if isinstance(item, _FlushBarrier):
                    self._queue.popleft()
                    if self._fault is not None:
                        item.error = self._fault_envelope()
                    item.event.set()
                    self._cond.notify_all()
                    continue
                if self._fault is not None:
                    # 失败批保留在内存，等待关闭或人工处理。
                    if self._closed:
                        return
                    self._cond.wait(timeout=0.2)
                    continue
                record = item
            try:
                assert self._file is not None
                self._file.write(record.line)
                self._file.flush()
                os.fsync(self._file.fileno())
            except OSError as exc:
                with self._cond:
                    self._fault = AuditFault(
                        first_seq=record.seq,
                        at=utc_now_ts(),
                        cause=type(exc).__name__,
                        message=f"审计写盘失败：{type(exc).__name__}",
                    )
                    _LOG.error("审计写盘失败：seq=%d 错误=%s", record.seq, type(exc).__name__)
                    self._fail_barriers_locked()
                    self._cond.notify_all()
                continue
            with self._cond:
                if self._queue and self._queue[0] is record:
                    self._queue.popleft()
                self._cond.notify_all()

    def _fail_barriers_locked(self) -> None:
        envelope = self._fault_envelope()
        for queued in self._queue:
            if isinstance(queued, _FlushBarrier):
                queued.error = envelope
                queued.event.set()

    def _fault_envelope(self) -> ErrorEnvelope:
        fault = self._fault
        if fault is None:
            return ErrorEnvelope(ErrorCode.UNAVAILABLE, "审计日志不可用")
        details: dict[str, str] = {"reason": "write_failed"}
        if fault.first_seq is not None:
            details["first_seq"] = str(fault.first_seq)
        return ErrorEnvelope(ErrorCode.UNAVAILABLE, fault.message, details)

    # ------------------------------------------------------------------
    # 校验、脱敏与规范化
    # ------------------------------------------------------------------
    @staticmethod
    def _validate(record: AuditRecord) -> None:
        def fail(message: str) -> None:
            raise AuditError(ErrorCode.INVALID_ARGUMENT, message)

        if not isinstance(record, AuditRecord):
            fail("审计记录类型非法")
        if not is_valid_ts(record.ts):
            fail("ts 必须是 ISO 8601 UTC 毫秒字符串")
        if record.schema_version != 1:
            fail("schema_version 必须为 1")
        if record.layer not in AUDIT_LAYERS:
            fail("layer 非法")
        if not isinstance(record.kind, str) or not record.kind or utf8_size(record.kind) > 128:
            fail("kind 非空且不超过 128 字节")
        if not isinstance(record.actor, str) or not record.actor or utf8_size(record.actor) > 256:
            fail("actor 非空且不超过 256 字节")
        if not isinstance(record.target, str) or not record.target or utf8_size(record.target) > 256:
            fail("target 非空且不超过 256 字节")
        if record.direction not in AUDIT_DIRECTIONS:
            fail("direction 非法")
        if record.task_id is not None and (
            isinstance(record.task_id, bool) or not isinstance(record.task_id, int) or record.task_id <= 0
        ):
            fail("task_id 必须是正整数或 None")
        if record.user_task_id is not None and (
            isinstance(record.user_task_id, bool)
            or not isinstance(record.user_task_id, int)
            or record.user_task_id <= 0
        ):
            fail("user_task_id 必须是正整数或 None")
        if record.trace_id is not None and (
            not isinstance(record.trace_id, str) or not record.trace_id or utf8_size(record.trace_id) > 256
        ):
            fail("trace_id 非法")
        if record.method is not None and (not isinstance(record.method, str) or utf8_size(record.method) > 256):
            fail("method 非法")
        if record.duration_ms is not None and (
            isinstance(record.duration_ms, bool) or not isinstance(record.duration_ms, int) or record.duration_ms < 0
        ):
            fail("duration_ms 必须是非负整数")
        result = record.result
        if result not in {"ok", "denied", "timeout"}:
            if not isinstance(result, str) or not result.startswith("error:"):
                fail("result 非法")
            code = result.partition(":")[2]
            if code not in {item.value for item in ErrorCode}:
                fail("result 错误码非法")
        if record.args is not None and not isinstance(record.args, dict):
            fail("args 必须是对象或 None")

    @staticmethod
    def _hash(prev_hash: str, body: dict[str, Any]) -> str:
        payload = prev_hash.encode("utf-8") + b"\n" + canonical_json(body).encode("utf-8")
        import hashlib

        return "sha256:" + hashlib.sha256(payload).hexdigest()

    def _body(
        self,
        record: AuditRecord,
        seq: int,
        prev_hash: str,
        args: dict[str, object] | None,
        args_hash: str | None,
    ) -> dict[str, Any]:
        return {
            "ts": record.ts,
            "seq": seq,
            "schema_version": record.schema_version,
            "layer": record.layer,
            "kind": record.kind,
            "actor": record.actor,
            "target": record.target,
            "task_id": record.task_id,
            "user_task_id": record.user_task_id,
            "trace_id": record.trace_id,
            "direction": record.direction,
            "method": record.method,
            "args_hash": args_hash,
            "args": args,
            "result": record.result,
            "duration_ms": record.duration_ms,
            "prev_hash": prev_hash,
        }

    def _line(
        self,
        record: AuditRecord,
        seq: int,
        prev_hash: str,
        args: dict[str, object] | None,
        args_hash: str | None,
    ) -> tuple[str, str]:
        body = self._body(record, seq, prev_hash, args, args_hash)
        digest = self._hash(prev_hash, body)
        final = {**body, "hash": digest}
        return canonical_json(final), digest

    def _shrink_to_fit(
        self,
        record: AuditRecord,
        args: dict[str, object] | None,
        args_hash: str | None,
    ) -> dict[str, object] | None:
        if args is None:
            return None
        if len(self._line(record, 10**18, GENESIS, args, args_hash)[0]) <= self.config.line_budget_bytes:
            return args
        shrunk = _replace_long_strings(args)
        shrunk["_truncated"] = True
        if len(self._line(record, 10**18, GENESIS, shrunk, args_hash)[0]) <= self.config.line_budget_bytes:
            return shrunk
        working = dict(shrunk)
        for key in sorted(working):
            if key == "_truncated":
                continue
            working[key] = _summary(working[key])
            if len(self._line(record, 10**18, GENESIS, working, args_hash)[0]) <= self.config.line_budget_bytes:
                return working
        return self._shrink_whole(working, args_hash)

    @staticmethod
    def _shrink_whole(args: dict[str, object] | None, args_hash: str | None) -> dict[str, object]:
        if args is None:
            return {}
        text = canonical_json(args)
        return {
            "_sha256": args_hash or sha256_text(text),
            "_bytes": json_bytes(args),
            "_keys": sorted(args.keys()),
            "_truncated": True,
        }


__all__ = ["GENESIS", "AuditConfig", "AuditFault", "AuditLog", "redact"]

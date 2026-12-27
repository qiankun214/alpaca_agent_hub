"""审计日志契约测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_hub.audit import GENESIS, AuditConfig, AuditLog
from agent_hub.domain import AuditRecord, ErrorCode
from agent_hub.errors import AuditError
from agent_hub.serde import canonical_json, sha256_text


def _record(**kwargs: object) -> AuditRecord:
    base: dict[str, object] = {
        "ts": "2026-12-27T10:00:00.000Z",
        "layer": "mcp",
        "kind": "tools/call",
        "actor": "lead",
        "target": "hub",
        "direction": "in",
        "result": "ok",
    }
    base.update(kwargs)
    return AuditRecord(**base)  # type: ignore[arg-type]


def _read_lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_emit_redacts_and_builds_hash_chain(tmp_path: Path) -> None:
    log = AuditLog(AuditConfig(dir=str(tmp_path / "audit")))
    log.open()
    try:
        log.emit(
            _record(
                args={
                    "token": "super-secret",
                    "request": "完整用户任务",
                    "command": "TOKEN=abc123 curl example",
                },
                trace_id="trace-1",
            )
        )
        log.emit(_record(kind="tools/list", trace_id="trace-2"))
        assert log.flush().ok is True
        lines = _read_lines(log.path)
        assert [line["seq"] for line in lines] == [1, 2]
        first, second = lines
        assert first["prev_hash"] == GENESIS
        assert first["args"]["token"] == "<redacted>"
        assert first["args"]["request"]["bytes"] == len("完整用户任务".encode())
        assert "完整用户任务" not in log.path.read_text(encoding="utf-8")
        assert "abc123" not in first["args"]["command"]
        assert first["args_hash"] == sha256_text(canonical_json(first["args"]))
        assert second["prev_hash"] == first["hash"]
        assert log.last_hash() == second["hash"]
    finally:
        log.close()


def test_reopen_continues_chain_and_truncates_partial_tail(tmp_path: Path) -> None:
    directory = tmp_path / "audit"
    log = AuditLog(AuditConfig(dir=str(directory)))
    log.open()
    log.emit(_record(trace_id="trace-1"))
    assert log.flush().ok is True
    first_hash = log.last_hash()
    log.close()
    with log.path.open("ab") as handle:
        handle.write(b'{"partial":')
    reopened = AuditLog(AuditConfig(dir=str(directory)))
    reopened.open()
    try:
        assert reopened.last_hash() == first_hash
        reopened.emit(_record(trace_id="trace-2"))
        assert reopened.flush().ok is True
        lines = _read_lines(reopened.path)
        assert len(lines) == 2
        assert lines[1]["seq"] == 2
        assert lines[1]["prev_hash"] == first_hash
    finally:
        reopened.close()


def test_rejects_invalid_record(tmp_path: Path) -> None:
    log = AuditLog(AuditConfig(dir=str(tmp_path / "audit")))
    log.open()
    try:
        with pytest.raises(AuditError) as exc:
            log.emit(_record(layer="unknown"))
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    finally:
        log.close()


def test_lock_conflict(tmp_path: Path) -> None:
    directory = tmp_path / "audit"
    first = AuditLog(AuditConfig(dir=str(directory)))
    first.open()
    second = AuditLog(AuditConfig(dir=str(directory)))
    with pytest.raises(AuditError) as exc:
        second.open()
    assert exc.value.code is ErrorCode.CONFLICT
    first.close()


def test_closed_emit_raises_unavailable(tmp_path: Path) -> None:
    log = AuditLog(AuditConfig(dir=str(tmp_path / "audit")))
    log.open()
    log.close()
    with pytest.raises(AuditError) as exc:
        log.emit(_record())
    assert exc.value.code is ErrorCode.UNAVAILABLE

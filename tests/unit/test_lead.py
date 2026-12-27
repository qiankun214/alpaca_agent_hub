"""lead 注入适配器：真实临时 Unix socket 的协议、连接与渲染测试。"""

from __future__ import annotations

import asyncio
import json
import socket
import stat
from pathlib import Path

import pytest

from agent_hub.audit import AuditLog
from agent_hub.config import LeadInjectorConfig
from agent_hub.domain import (
    ErrorCode,
    LeadNotice,
    LeadTriggerKind,
    RequestMeta,
    RuntimeKind,
    TaskResult,
    TaskState,
    utc_now_ts,
)
from agent_hub.errors import StartupError
from agent_hub.lead import LeadInjector, render_injection

HELLO_PARAMS = {
    "runtime": "dsh",
    "lead_id": "lead-main",
    "protocol_version": 1,
}


def _config(tmp_path: Path, **overrides: object) -> LeadInjectorConfig:
    values: dict[str, object] = {
        "socket_path": str(tmp_path / "run" / "lead.sock"),
        "lead_runtime": RuntimeKind.DSH,
        "lead_id": "lead-main",
        "protocol_version": 1,
        "inject_timeout_s": 5,
    }
    values.update(overrides)
    return LeadInjectorConfig(**values)  # type: ignore[arg-type]


async def _start(
    tmp_path: Path,
    audit_log: AuditLog,
    **overrides: object,
) -> tuple[LeadInjector, LeadInjectorConfig]:
    config = _config(tmp_path, **overrides)
    injector = LeadInjector(config, audit_log)
    await injector.start()
    return injector, config


async def _send_frame(writer: asyncio.StreamWriter, frame: dict) -> None:
    writer.write((json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8"))
    await writer.drain()


async def _read_frame(reader: asyncio.StreamReader, wait_s: float = 2.0) -> dict:
    raw = await asyncio.wait_for(reader.readline(), timeout=wait_s)
    assert raw, "连接提前关闭"
    return json.loads(raw.decode("utf-8"))


async def _handshake(
    path: str,
    *,
    params: dict | None = None,
    request_id: int = 1,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, dict]:
    reader, writer = await asyncio.open_unix_connection(path)
    hello = {"jsonrpc": "2.0", "id": request_id, "method": "lead/hello", "params": params or dict(HELLO_PARAMS)}
    await _send_frame(writer, hello)
    reply = await _read_frame(reader)
    return reader, writer, reply


async def _wait_until(predicate, wait_s: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_s
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("条件在限定时间内未满足")
        await asyncio.sleep(0.01)


def _exists(path: Path) -> bool:
    return path.exists()


def _file_mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _notice(
    *,
    trigger_seq: int = 3,
    kind: LeadTriggerKind = LeadTriggerKind.TASK_DONE,
    state: TaskState = TaskState.DONE,
    request: str = "完整用户任务",
    result: TaskResult | None = None,
    reason: str | None = None,
) -> LeadNotice:
    return LeadNotice(
        user_task_id=7,
        task_id=12,
        trigger_seq=trigger_seq,
        kind=kind,
        task_state=state,
        request=request,
        at=utc_now_ts(),
        result=result,
        reason=reason,
    )


async def test_socket_permissions_stale_cleanup_and_plain_file(tmp_path: Path, audit_log: AuditLog) -> None:
    path = tmp_path / "run" / "lead.sock"
    path.parent.mkdir(parents=True)
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(path))
    stale.close()
    assert path.exists()

    injector, config = await _start(tmp_path, audit_log)
    try:
        assert await asyncio.to_thread(_exists, Path(config.socket_path))
        assert await asyncio.to_thread(_file_mode, Path(config.socket_path)) == 0o600
        assert await asyncio.to_thread(_file_mode, Path(config.socket_path).parent) == 0o700
    finally:
        await injector.stop()
    assert not path.exists()
    await injector.stop()  # 重复 stop 无操作

    # 普通文件不会被当作残留 socket 清理，也不会被删除。
    path.write_text("not a socket", encoding="utf-8")
    plain = LeadInjector(_config(tmp_path), audit_log)
    with pytest.raises(StartupError) as exc:
        await plain.start()
    assert exc.value.code is ErrorCode.CONFLICT
    assert path.read_text(encoding="utf-8") == "not a socket"


async def test_hello_error_mapping_and_unique_connection(tmp_path: Path, audit_log: AuditLog) -> None:
    injector, config = await _start(tmp_path, audit_log)
    try:
        cases = [
            ({**HELLO_PARAMS, "runtime": "claude"}, "denied"),
            ({**HELLO_PARAMS, "lead_id": "other-lead"}, "denied"),
            ({**HELLO_PARAMS, "protocol_version": 2}, "invalid_argument"),
            ({"runtime": "dsh", "protocol_version": 1}, "invalid_argument"),
        ]
        for params, expected_code in cases:
            reader, writer, reply = await _handshake(config.socket_path, params=params)
            assert "result" not in reply
            assert reply["error"]["data"]["code"] == expected_code
            writer.close()
            await writer.wait_closed()

        reader, writer, ack = await _handshake(
            config.socket_path,
            params={**HELLO_PARAMS, "session_id": "lead-session-1"},
        )
        assert ack["result"]["ok"] is True

        # 已有唯一连接时，第二个合法连接被拒绝，且不替换已有连接。
        _reader2, writer2, denied = await _handshake(config.socket_path, request_id=2)
        assert denied["error"]["data"]["code"] == "denied"
        writer2.close()
        await writer2.wait_closed()

        # 已有连接上重复 hello 也被拒绝；原连接仍可继续收帧。
        await _send_frame(
            writer,
            {"jsonrpc": "2.0", "id": 3, "method": "lead/hello", "params": dict(HELLO_PARAMS)},
        )
        duplicate = await _read_frame(reader)
        assert duplicate["error"]["data"]["code"] == "denied"
        await _send_frame(writer, {"jsonrpc": "2.0", "id": 4, "method": "still/unknown"})
        unknown = await _read_frame(reader)
        assert unknown["error"]["code"] == -32601

        writer.close()
        await writer.wait_closed()
    finally:
        await injector.stop()


async def test_unknown_method_and_notify_requires_handshake(tmp_path: Path, audit_log: AuditLog) -> None:
    injector, config = await _start(tmp_path, audit_log)
    reader, writer = await asyncio.open_unix_connection(config.socket_path)
    try:
        # 已连接但未握手：notify_lead 直接 unavailable，不发送 lead/inject。
        delivery = await injector.notify_lead(_notice(), RequestMeta(trace_id="t", actor="sched"))
        assert delivery.status == "unavailable"
        assert delivery.error is not None and delivery.error.code is ErrorCode.UNAVAILABLE

        # 握手前未知方法返回 -32601，且同一连接仍可完成握手。
        await _send_frame(writer, {"jsonrpc": "2.0", "id": 10, "method": "lead/inject", "params": {}})
        unknown_before = await _read_frame(reader)
        assert unknown_before["error"]["code"] == -32601

        await _send_frame(
            writer,
            {"jsonrpc": "2.0", "id": 11, "method": "lead/hello", "params": dict(HELLO_PARAMS)},
        )
        ack = await _read_frame(reader)
        assert ack["id"] == 11 and ack["result"]["ok"] is True

        # 握手后的未知方法同样返回 -32601。
        await _send_frame(writer, {"jsonrpc": "2.0", "id": 12, "method": "foo/bar"})
        unknown_after = await _read_frame(reader)
        assert unknown_after["error"]["code"] == -32601
    finally:
        writer.close()
        await writer.wait_closed()
        await injector.stop()


async def test_inject_accepted_plugin_unavailable_and_reader_progress(tmp_path: Path, audit_log: AuditLog) -> None:
    injector, config = await _start(tmp_path, audit_log)
    reader, writer, ack = await _handshake(
        config.socket_path,
        params={**HELLO_PARAMS, "session_id": "lead-session-1"},
    )
    assert ack["result"]["ok"] is True
    try:
        notice = _notice(
            trigger_seq=31,
            request="完整用户任务\n第二行",
            result=TaskResult(task_id=12, summary="完成摘要", refs=("a.txt",), usage={"tokens": 7}),
        )
        meta = RequestMeta(trace_id="trace-1", actor="sched")
        task = asyncio.create_task(injector.notify_lead(notice, meta))
        inject = await _read_frame(reader)
        assert inject["method"] == "lead/inject"
        assert inject["params"]["meta"] == {
            "user_task_id": "7",
            "task_id": "12",
            "kind": "task_done",
            "trigger_seq": "31",
        }
        assert notice.request in inject["params"]["text"]
        assert "summary: 完成摘要" in inject["params"]["text"]

        # hub 等待注入回执期间仍继续读取插件请求并响应。
        await _send_frame(writer, {"jsonrpc": "2.0", "id": 500, "method": "other/method"})
        extra = await _read_frame(reader)
        assert extra["error"]["code"] == -32601

        accepted_at = utc_now_ts()
        await _send_frame(
            writer,
            {
                "jsonrpc": "2.0",
                "id": inject["id"],
                "result": {"status": "accepted", "session_id": "lead-session-plugin", "at": accepted_at},
            },
        )
        delivery = await task
        assert delivery.status == "accepted"
        assert delivery.session_id == "lead-session-plugin"
        assert delivery.at == accepted_at
        assert delivery.error is None

        # 插件返回 unavailable 时原样带回错误码与消息。
        unavailable_notice = _notice(trigger_seq=32)
        task2 = asyncio.create_task(injector.notify_lead(unavailable_notice, meta))
        inject2 = await _read_frame(reader)
        await _send_frame(
            writer,
            {
                "jsonrpc": "2.0",
                "id": inject2["id"],
                "result": {
                    "status": "unavailable",
                    "at": utc_now_ts(),
                    "error": {"code": "not_found", "message": "no live Agent"},
                },
            },
        )
        delivery2 = await task2
        assert delivery2.status == "unavailable"
        assert delivery2.error is not None
        assert delivery2.error.code is ErrorCode.NOT_FOUND
        assert delivery2.error.message == "no live Agent"
    finally:
        writer.close()
        await writer.wait_closed()
        await injector.stop()


async def test_notify_timeout_late_response_and_disconnect(tmp_path: Path, audit_log: AuditLog) -> None:
    injector, config = await _start(tmp_path, audit_log, inject_timeout_s=1)
    try:
        # 无连接立即 unavailable。
        no_conn = await injector.notify_lead(_notice(), RequestMeta(trace_id="t", actor="sched"))
        assert no_conn.status == "unavailable"

        reader, writer, ack = await _handshake(config.socket_path)
        assert ack["result"]["ok"] is True
        meta = RequestMeta(trace_id="t", actor="sched")

        # 插件不返回回执：超时后 unavailable，连接仍保留。
        task = asyncio.create_task(injector.notify_lead(_notice(trigger_seq=41), meta))
        frame = await _read_frame(reader)
        timed_out = await task
        assert timed_out.status == "unavailable"
        assert timed_out.error is not None and timed_out.error.details == {"reason": "timeout"}

        # 迟到的旧回执按 id 丢弃；下一次注入使用新 id 并可成功。
        await _send_frame(
            writer,
            {
                "jsonrpc": "2.0",
                "id": frame["id"],
                "result": {"status": "accepted", "session_id": "late", "at": utc_now_ts()},
            },
        )
        task2 = asyncio.create_task(injector.notify_lead(_notice(trigger_seq=42), meta))
        frame2 = await _read_frame(reader)
        assert frame2["id"] != frame["id"]
        accepted_at = utc_now_ts()
        await _send_frame(
            writer,
            {
                "jsonrpc": "2.0",
                "id": frame2["id"],
                "result": {"status": "accepted", "session_id": "lead-session-1", "at": accepted_at},
            },
        )
        delivery2 = await task2
        assert delivery2.status == "accepted"

        # 等待回执期间插件断开：立即 unavailable，释放绑定并允许重连握手。
        task3 = asyncio.create_task(injector.notify_lead(_notice(trigger_seq=43), meta))
        await _read_frame(reader)
        writer.close()
        await writer.wait_closed()
        delivery3 = await asyncio.wait_for(task3, timeout=2.0)
        assert delivery3.status == "unavailable"
        assert delivery3.error is not None and delivery3.error.details == {"reason": "disconnected"}
        await _wait_until(lambda: not injector.lead_socket.has_usable_connection())

        _reader2, writer2, ack2 = await _handshake(config.socket_path, request_id=7)
        assert ack2["result"]["ok"] is True
        writer2.close()
        await writer2.wait_closed()
        await _wait_until(lambda: not injector.lead_socket.has_usable_connection())
    finally:
        await injector.stop()


async def test_notify_concurrent_calls_are_serialized(tmp_path: Path, audit_log: AuditLog) -> None:
    injector, config = await _start(tmp_path, audit_log, inject_timeout_s=5)
    reader, writer, ack = await _handshake(config.socket_path)
    assert ack["result"]["ok"] is True
    meta = RequestMeta(trace_id="trace-concurrent", actor="sched")
    try:
        first = asyncio.create_task(injector.notify_lead(_notice(trigger_seq=51), meta))
        frame1 = await _read_frame(reader)
        assert frame1["params"]["meta"]["trigger_seq"] == "51"

        second = asyncio.create_task(injector.notify_lead(_notice(trigger_seq=52), meta))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(reader.readline(), timeout=0.2)
        assert not second.done()

        await _send_frame(
            writer,
            {
                "jsonrpc": "2.0",
                "id": frame1["id"],
                "result": {"status": "accepted", "session_id": "lead-session-1", "at": utc_now_ts()},
            },
        )
        delivery1 = await first
        assert delivery1.status == "accepted"

        frame2 = await _read_frame(reader)
        assert frame2["params"]["meta"]["trigger_seq"] == "52"
        await _send_frame(
            writer,
            {
                "jsonrpc": "2.0",
                "id": frame2["id"],
                "result": {"status": "accepted", "session_id": "lead-session-1", "at": utc_now_ts()},
            },
        )
        delivery2 = await second
        assert delivery2.status == "accepted"
    finally:
        writer.close()
        await writer.wait_closed()
        await injector.stop()


def test_render_injection_done_failed_cancelled_and_awaiting_decision() -> None:
    at = utc_now_ts()
    meta = RequestMeta(trace_id="trace-render", actor="sched")
    request = "完整用户任务\n" + ("长原文" * 1500) + "\n结束"
    result = TaskResult(
        task_id=12,
        summary="完成摘要",
        refs=("a.txt", "b.txt"),
        usage={"tokens": 7, "input": 3},
    )
    notice = LeadNotice(
        user_task_id=7,
        task_id=12,
        trigger_seq=42,
        kind=LeadTriggerKind.TASK_DONE,
        task_state=TaskState.DONE,
        request=request,
        at=at,
        result=result,
    )
    injection = render_injection(notice, meta)
    assert set(injection.meta) == {"user_task_id", "task_id", "kind", "trigger_seq"}
    assert injection.meta == {
        "user_task_id": "7",
        "task_id": "12",
        "kind": "task_done",
        "trigger_seq": "42",
    }
    text = injection.text
    for marker in [
        "user_task_id: 7",
        "task_id: 12",
        "kind: task_done",
        "task_state: done",
        f"at: {at}",
        request,
        "summary: 完成摘要",
        "a.txt",
        "b.txt",
        '"input":3',
        '"tokens":7',
    ]:
        assert marker in text
    # 不截断：完整原文（含末尾）必须出现，meta 不混入 RequestMeta.trace_id。
    assert request.endswith("\n结束") and "长原文" * 1500 in text
    assert "trace-render" not in injection.meta

    failed = LeadNotice(
        user_task_id=7,
        task_id=12,
        trigger_seq=43,
        kind=LeadTriggerKind.TASK_FAILED,
        task_state=TaskState.FAILED,
        request="失败任务原文",
        at=at,
        reason="worker 崩溃",
    )
    failed_text = render_injection(failed, meta).text
    assert "失败任务原文" in failed_text
    assert "reason: worker 崩溃" in failed_text

    cancelled = LeadNotice(
        user_task_id=7,
        task_id=12,
        trigger_seq=44,
        kind=LeadTriggerKind.TASK_CANCELLED,
        task_state=TaskState.CANCELLED,
        request="取消任务原文",
        at=at,
        reason="用户取消",
    )
    cancelled_text = render_injection(cancelled, meta).text
    assert "reason: 用户取消" in cancelled_text

    awaiting = LeadNotice(
        user_task_id=7,
        task_id=12,
        trigger_seq=45,
        kind=LeadTriggerKind.AWAITING_DECISION,
        task_state=TaskState.BLOCKED,
        request="待决策任务原文",
        at=at,
    )
    awaiting_text = render_injection(awaiting, meta).text
    assert "ask.pending" in awaiting_text
    assert "ask.answer" in awaiting_text
    assert "待决策任务原文" in awaiting_text


async def test_audit_records_lead_layer_without_full_request(tmp_path: Path, audit_log: AuditLog) -> None:
    injector, config = await _start(tmp_path, audit_log)
    reader, writer, ack = await _handshake(config.socket_path)
    assert ack["result"]["ok"] is True
    meta = RequestMeta(trace_id="trace-audit", actor="sched")
    secret_request = "绝不应写入审计的完整请求正文-AUDIT-SECRET-0123456789"
    try:
        task = asyncio.create_task(injector.notify_lead(_notice(trigger_seq=61, request=secret_request), meta))
        frame = await _read_frame(reader)
        await _send_frame(
            writer,
            {
                "jsonrpc": "2.0",
                "id": frame["id"],
                "result": {"status": "accepted", "session_id": "lead-session-1", "at": utc_now_ts()},
            },
        )
        delivery = await task
        assert delivery.status == "accepted"
    finally:
        writer.close()
        await writer.wait_closed()
        await injector.stop()

    assert audit_log.flush().ok is True
    lines = [json.loads(line) for line in audit_log.path.read_text(encoding="utf-8").splitlines()]
    lead_lines = [line for line in lines if line["layer"] == "lead"]
    kinds = {line["kind"] for line in lead_lines}
    assert {"lead/hello", "lead/inject", "lead/delivery"} <= kinds

    inject_line = next(line for line in lead_lines if line["kind"] == "lead/inject")
    assert inject_line["task_id"] == 12
    assert inject_line["user_task_id"] == 7
    assert "text_hash" in inject_line["args"] and "text_len" in inject_line["args"]
    assert "request_hash" in inject_line["args"] and "request_len" in inject_line["args"]
    delivery_line = next(line for line in lead_lines if line["kind"] == "lead/delivery")
    assert delivery_line["result"] == "ok"
    assert delivery_line["args"]["status"] == "accepted"
    assert secret_request not in audit_log.path.read_text(encoding="utf-8")

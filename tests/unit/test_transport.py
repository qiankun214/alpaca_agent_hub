"""MCP Unix socket 传输与 hub/hello 绑定测试。"""

from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path

from agent_hub.errors import StartupError
from agent_hub.mcp_server.transport import McpSocketServer


async def _read_frame(reader: asyncio.StreamReader) -> dict:
    raw = await asyncio.wait_for(reader.readline(), timeout=2)
    return json.loads(raw.decode())


async def _send_frame(writer: asyncio.StreamWriter, frame: dict) -> None:
    writer.write((json.dumps(frame) + "\n").encode())
    await writer.drain()


async def test_hello_and_frames(tmp_path: Path, audit_log) -> None:
    path = tmp_path / "run" / "mcp.sock"
    registered: set[str] = set()
    seen: list[tuple[str, str, str]] = []

    async def handler(actor: str, role, frame: dict):
        seen.append((actor, role.value, str(frame.get("method"))))
        return {"jsonrpc": "2.0", "id": frame.get("id"), "result": {"ok": True}}

    server = McpSocketServer(
        str(path),
        "lead-main",
        lambda agent_id: agent_id in registered,
        handler,
        None,
        audit_log,
    )
    await server.start()
    try:
        assert path.exists()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

        reader, writer = await asyncio.open_unix_connection(str(path))
        await _send_frame(
            writer,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "hub/hello",
                "params": {"agent_id": "lead-main", "role": "lead"},
            },
        )
        hello = await _read_frame(reader)
        assert hello["result"]["ok"] is True and hello["result"]["role"] == "lead"
        await _send_frame(
            writer,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
        )
        response = await _read_frame(reader)
        assert response["id"] == 2 and response["result"]["ok"] is True
        assert seen[-1] == ("lead-main", "lead", "initialize")
        writer.close()
        await writer.wait_closed()

        # worker 未注册：可重试 unavailable；登记后同一连接可重试成功。
        reader, writer = await asyncio.open_unix_connection(str(path))
        await _send_frame(
            writer,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "hub/hello",
                "params": {"agent_id": "worker-A", "role": "worker"},
            },
        )
        first = await _read_frame(reader)
        assert first["error"]["data"]["code"] == "unavailable"
        assert first["error"]["data"]["retryable"] is True
        registered.add("worker-A")
        await _send_frame(
            writer,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "hub/hello",
                "params": {"agent_id": "worker-A", "role": "worker"},
            },
        )
        second = await _read_frame(reader)
        assert second["result"]["ok"] is True
        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()
    assert not path.exists()


async def test_denied_role_and_plain_file_conflict(tmp_path: Path, audit_log) -> None:
    path = tmp_path / "run" / "mcp.sock"
    path.parent.mkdir(parents=True)
    path.write_text("not a socket", encoding="utf-8")
    server = McpSocketServer(
        str(path),
        "lead-main",
        lambda _agent_id: False,
        lambda *args: None,  # type: ignore[arg-type]
        None,
        audit_log,
    )
    try:
        await server.start()
    except StartupError as exc:
        assert exc.code.value == "conflict"
    else:  # pragma: no cover
        raise AssertionError("普通文件路径不应被当 socket 清理")

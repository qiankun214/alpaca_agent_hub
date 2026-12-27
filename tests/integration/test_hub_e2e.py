"""端到端装配测试：真实 hub 进程内启动 + MCP stdio shim 子进程（假 runtime 宿主）。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_hub.assembly import build, start, stop

CONFIG = """
[hub]
state_dir = "{state_dir}"
log_level = "warning"

[lead]
agent_id = "lead-main"

[runtime_host]
acp_entry = "unix:/tmp/alpaca-hub-fake-host.sock"
"""


class FakeHostAdapter:
    """只实现 initialize / host/binding 的宿主入口。"""

    def __init__(self) -> None:
        self.incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.opened = False
        self.closed = False

    async def open(self) -> None:
        self.opened = True

    async def close(self) -> None:
        self.closed = True
        self.incoming.put_nowait({"jsonrpc": "2.0", "method": "host/closed"})

    async def receive(self) -> dict[str, Any] | None:
        frame = await self.incoming.get()
        if frame.get("method") == "host/closed":
            return None
        return frame

    async def send(self, frame: dict[str, Any]) -> None:
        self.sent.append(frame)
        method = frame.get("method")
        request_id = frame.get("id")
        if method == "initialize":
            self.incoming.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "protocolVersion": 1,
                        "agentCapabilities": {
                            "sessionCapabilities": {"close": {}},
                            "_meta": {"permission_requests": True, "elicitation": True},
                        },
                    },
                }
            )
        elif method == "host/binding":
            self.incoming.put_nowait(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "lead_session": {
                            "session_id": "lead-session",
                            "agent_id": "lead-main",
                            "capabilities": [],
                        },
                        "worker_profiles": [],
                    },
                }
            )


async def _read_json(reader: asyncio.StreamReader) -> dict[str, Any]:
    raw = await asyncio.wait_for(reader.readline(), timeout=5)
    assert raw, "stdout 提前关闭"
    return json.loads(raw.decode())


def _write_json(writer: asyncio.StreamWriter, frame: dict[str, Any]) -> None:
    writer.write((json.dumps(frame, ensure_ascii=False) + "\n").encode())
    writer.drain()


async def _rpc(proc: asyncio.subprocess.Process, frame: dict[str, Any]) -> dict[str, Any]:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write((json.dumps(frame, ensure_ascii=False) + "\n").encode())
    await proc.stdin.drain()
    return await _read_json(proc.stdout)


@pytest.mark.integration
async def test_hub_start_shim_and_stop(tmp_path: Path) -> None:
    config_path = tmp_path / "hub.toml"
    config_path.write_text(CONFIG.format(state_dir=tmp_path / "state"), encoding="utf-8")
    host = FakeHostAdapter()
    hub = build(str(config_path), host_adapter=host)
    await start(hub)
    assert hub.state == "running"
    assert Path(hub.config.mcp_socket).exists()  # noqa: ASYNC240
    assert host.opened

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "agent_hub",
        "mcp",
        "--stdio",
        "--socket",
        hub.config.mcp_socket,
        "--agent-id",
        "lead-main",
        "--role",
        "lead",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        init = await _rpc(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
        )
        assert init["result"]["serverInfo"]["name"] == "alpaca_agent_hub"
        listed = await _rpc(
            proc,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert len(listed["result"]["tools"]) == 11
        opened = await _rpc(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "user_task.open", "arguments": {"request": "完整任务原文"}},
            },
        )
        assert opened["result"]["structuredContent"]["ok"] is True
        user_task_id = opened["result"]["structuredContent"]["data"]["user_task_id"]
        finished = await _rpc(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "user_task.finish",
                    "arguments": {"user_task_id": user_task_id, "outcome": "done"},
                },
            },
        )
        assert finished["result"]["structuredContent"]["ok"] is True
        assert proc.stdin is not None
        proc.stdin.close()
        await asyncio.wait_for(proc.wait(), timeout=5)
        assert proc.returncode == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()

    await stop(hub)
    assert hub.state == "stopped"
    assert host.closed
    assert not Path(hub.config.mcp_socket).exists()  # noqa: ASYNC240

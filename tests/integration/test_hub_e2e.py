"""端到端装配测试：真实 hub 进程内启动 + MCP stdio shim 子进程（不启动真实 SDK / worker）。"""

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
mcp_socket = "{mcp_socket}"
lead_socket = "{lead_socket}"
log_level = "warning"

[lead]
runtime = "dsh"
lead_id = "lead-main"

[workspace]
allowed_roots = ["{work_root}"]

[[worker_profiles]]
name = "dsh-worker"
runtime = "dsh"
capabilities = ["python"]
tools = []
permissions = []

[worker_profiles.dsh]
preset = "worker"
model = "deepseek-chat"
tools = []
permissions = []
"""


async def _read_json(reader: asyncio.StreamReader) -> dict[str, Any]:
    raw = await asyncio.wait_for(reader.readline(), timeout=5)
    assert raw, "stdout 提前关闭"
    return json.loads(raw.decode())


async def _rpc(proc: asyncio.subprocess.Process, frame: dict[str, Any]) -> dict[str, Any]:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write((json.dumps(frame, ensure_ascii=False) + "\n").encode())
    await proc.stdin.drain()
    return await _read_json(proc.stdout)


@pytest.mark.integration
async def test_hub_start_shim_and_stop(tmp_path: Path) -> None:
    config_path = tmp_path / "hub.toml"
    config_path.write_text(
        CONFIG.format(
            state_dir=tmp_path / "s",
            mcp_socket=tmp_path / "m.sock",
            lead_socket=tmp_path / "l.sock",
            work_root=tmp_path,
        ),
        encoding="utf-8",
    )
    hub = build(str(config_path))
    await start(hub)
    proc: asyncio.subprocess.Process | None = None
    try:
        assert hub.state == "running"
        assert Path(hub.config.mcp_socket).exists()  # noqa: ASYNC240
        assert Path(hub.config.lead_socket).exists()  # noqa: ASYNC240
        assert hub.worker_adapter_router.live_count() == 0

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

        agents = await _rpc(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "agent.list", "arguments": {}},
            },
        )
        agent_page = agents["result"]["structuredContent"]
        assert agent_page["ok"] is True
        assert agent_page["data"]["agents"] == []
        assert [profile["name"] for profile in agent_page["data"]["profiles"]] == ["dsh-worker"]

        opened = await _rpc(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 4,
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
                "id": 5,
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
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        await stop(hub)
    assert hub.state == "stopped"
    assert hub.audit.opened is False
    assert hub.shutdown_failures == ()
    assert not Path(hub.config.mcp_socket).exists()  # noqa: ASYNC240
    assert not Path(hub.config.lead_socket).exists()  # noqa: ASYNC240

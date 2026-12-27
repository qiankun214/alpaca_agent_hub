"""装配层与命令行入口测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_hub.assembly import Hub, build, main, start, stop
from agent_hub.config import DEFAULT_MCP_ARGV_PREFIX, load_config
from agent_hub.errors import ConfigError, StartupError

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


def _write_config(tmp_path: Path) -> Path:
    path = tmp_path / "hub.toml"
    path.write_text(
        CONFIG.format(
            state_dir=tmp_path / "s",
            mcp_socket=tmp_path / "m.sock",
            lead_socket=tmp_path / "l.sock",
            work_root=tmp_path,
        ),
        encoding="utf-8",
    )
    return path


def test_build_does_not_open_resources(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path)
    hub = build(str(config_path))
    assert isinstance(hub, Hub)
    assert hub.state == "building"
    assert hub.audit.opened is False
    assert hub.recovery is None
    assert not Path(hub.config.state_dir).exists()
    assert not Path(hub.config.mcp_socket).exists()
    assert not Path(hub.config.lead_socket).exists()

    router = hub.worker_adapter_router
    assert router.config.mcp_shim.socket_path == hub.config.mcp_socket
    assert router.config.mcp_shim.argv_prefix == DEFAULT_MCP_ARGV_PREFIX
    assert router.config.permissions == hub.config.permissions
    assert router.config.start_timeout_s == hub.config.startup_timeout_s
    assert router.config.resume_timeout_s == hub.config.startup_timeout_s
    assert set(router.config.profiles) == {"dsh-worker"}
    assert router.live_count() == 0
    assert hub.lead_injector.config == hub.config.lead
    assert hub.scheduler.config.prompt_submit_timeout_s == 10
    assert hub.mcp_transport.lead_identity == hub.config.lead.lead_id


def test_build_rejects_invalid_config(tmp_path: Path) -> None:
    path = tmp_path / "bad.toml"
    state_dir = tmp_path / "s"
    path.write_text(
        f'[hub]\nstate_dir = "{state_dir}"\n[lead]\nruntime = "dsh"\nlead_id = "lead-main"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        build(str(path))
    assert not state_dir.exists()


async def test_start_stop_creates_and_cleans_sockets(tmp_path: Path) -> None:
    hub = build(str(_write_config(tmp_path)))
    await start(hub)
    try:
        assert hub.state == "running"
        assert hub.audit.opened is True
        assert hub.recovery is not None
        assert Path(hub.config.mcp_socket).exists()  # noqa: ASYNC240
        assert Path(hub.config.lead_socket).exists()  # noqa: ASYNC240
        assert hub.worker_adapter_router.live_count() == 0
        with pytest.raises(StartupError):
            await start(hub)
    finally:
        await stop(hub)
    assert hub.state == "stopped"
    assert hub.audit.opened is False
    assert not Path(hub.config.mcp_socket).exists()  # noqa: ASYNC240
    assert not Path(hub.config.lead_socket).exists()  # noqa: ASYNC240
    assert hub.shutdown_failures == ()
    await stop(hub)
    assert hub.state == "stopped"


async def test_start_failure_rolls_back_sockets_and_audit(tmp_path: Path) -> None:
    hub = build(str(_write_config(tmp_path)))
    lead_socket = Path(hub.config.lead_socket)
    lead_socket.write_text("occupied", encoding="utf-8")  # noqa: ASYNC240
    with pytest.raises(StartupError) as excinfo:
        await start(hub)
    assert excinfo.value.component == "lead_injector"
    assert excinfo.value.rollback_ok is True
    assert hub.state == "failed"
    assert hub.audit.opened is False
    assert not Path(hub.config.mcp_socket).exists()  # noqa: ASYNC240
    assert lead_socket.exists()  # noqa: ASYNC240
    assert lead_socket.read_text(encoding="utf-8") == "occupied"  # noqa: ASYNC240
    await stop(hub)
    assert hub.state == "stopped"


def test_main_version_and_missing_shim_config(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    assert main(["version"]) == 0
    assert "0.1.0" in capsys.readouterr().out
    monkeypatch.delenv("ALPACA_AGENT_HUB_SOCKET", raising=False)
    monkeypatch.delenv("ALPACA_AGENT_HUB_AGENT_ID", raising=False)
    monkeypatch.delenv("ALPACA_AGENT_HUB_ROLE", raising=False)
    assert main(["mcp", "--stdio"]) == 2
    assert "参数错误" in capsys.readouterr().err
    assert main(["mcp"]) == 2
    assert "mcp 需要 --stdio" in capsys.readouterr().err


def test_main_config_error(tmp_path: Path, capsys) -> None:
    missing = tmp_path / "missing.toml"
    assert main(["run", "--config", str(missing)]) == 2
    assert "配置错误" in capsys.readouterr().err
    bad = tmp_path / "bad.toml"
    bad.write_text("[hub]\nstate_dir = 'x'\n", encoding="utf-8")
    assert main(["run", "--config", str(bad)]) == 2
    assert "配置错误" in capsys.readouterr().err
    # load_config 独立调用也应报错。
    with pytest.raises(ConfigError):
        load_config(bad)

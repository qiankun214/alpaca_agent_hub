"""装配层与命令行入口测试。"""

from __future__ import annotations

from pathlib import Path

from agent_hub.assembly import build, main
from agent_hub.config import load_config

CONFIG = """
[hub]
state_dir = "{state_dir}"

[lead]
agent_id = "lead-main"

[runtime_host]
acp_entry = "unix:/tmp/alpaca-hub-test-host.sock"
"""


def _write_config(tmp_path: Path) -> Path:
    path = tmp_path / "hub.toml"
    path.write_text(CONFIG.format(state_dir=tmp_path / "state"), encoding="utf-8")
    return path


def test_build_does_not_open_resources(tmp_path: Path) -> None:
    config_path = _write_config(tmp_path)
    hub = build(str(config_path))
    assert hub.state == "building"
    assert not Path(hub.config.state_dir).exists()
    assert not Path(hub.config.mcp_socket).exists()
    assert hub.audit.opened is False


def test_main_version_and_missing_shim_config(tmp_path: Path, monkeypatch, capsys) -> None:
    assert main(["version"]) == 0
    assert "0.1.0" in capsys.readouterr().out
    monkeypatch.delenv("ALPACA_AGENT_HUB_SOCKET", raising=False)
    monkeypatch.delenv("ALPACA_AGENT_HUB_AGENT_ID", raising=False)
    monkeypatch.delenv("ALPACA_AGENT_HUB_ROLE", raising=False)
    assert main(["mcp", "--stdio"]) == 2


def test_main_config_error(tmp_path: Path, capsys) -> None:
    missing = tmp_path / "missing.toml"
    assert main(["run", "--config", str(missing)]) == 2
    assert "配置错误" in capsys.readouterr().err
    bad = tmp_path / "bad.toml"
    bad.write_text("[hub]\nstate_dir = 'x'\n", encoding="utf-8")
    assert main(["run", "--config", str(bad)]) == 2
    # load_config 独立调用也应报错。
    try:
        load_config(bad)
    except Exception as exc:
        assert exc.__class__.__name__ == "ConfigError"
    else:  # pragma: no cover
        raise AssertionError("无效配置应抛 ConfigError")

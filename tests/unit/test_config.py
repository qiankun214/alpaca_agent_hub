"""配置解析与校验测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_hub.config import load_config
from agent_hub.errors import ConfigError

SAMPLE = """
[hub]
state_dir = "state"
log_level = "debug"
shutdown_grace_s = 5
start_timeout_s = 10
question_timeout_s = 60

[lead]
agent_id = "lead-main"

[runtime_host]
acp_entry = "unix:/tmp/host.sock"

[permissions]
allow = ["tool:read"]
deny = ["cmd:sudo"]
lead_autonomous = ["read_paths"]
"""


def test_parse_sample(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "hub.toml"
    path.write_text(SAMPLE, encoding="utf-8")
    config = load_config(path)
    assert config.state_dir == str((tmp_path / "state").resolve())
    assert config.hub_db_path == str((tmp_path / "state" / "hub.db").resolve())
    assert config.mcp_socket == str((tmp_path / "state" / "run" / "mcp.sock").resolve())
    assert config.log_level == "debug"
    assert config.lead_identity == "lead-main"
    assert config.runtime_host.acp_entry == "unix:/tmp/host.sock"
    assert config.permissions.allow == ("tool:read",)
    assert config.permissions.deny == ("cmd:sudo",)


def test_rejects_unknown_and_worker_keys(tmp_path: Path) -> None:
    path = tmp_path / "hub.toml"
    path.write_text(
        '[hub]\nstate_dir = "state"\n[lead]\nagent_id = "lead"\n'
        '[runtime_host]\nacp_entry = "unix:/tmp/x"\n[agents.worker]\ncommand = "x"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(path)
    path.write_text(
        '[hub]\nstate_dir = "state"\ntransport = "http"\n[lead]\nagent_id = "lead"\n'
        '[runtime_host]\nacp_entry = "unix:/tmp/x"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_config(path)


def test_requires_lead_and_host(tmp_path: Path) -> None:
    path = tmp_path / "hub.toml"
    path.write_text('[hub]\nstate_dir = "state"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)
    with pytest.raises(ConfigError):
        load_config(tmp_path / "missing.toml")

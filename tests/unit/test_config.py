"""配置解析测试：字段映射、缺省值、错误路径。"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_hub.config import load_config
from agent_hub.errors import ConfigError

SAMPLE = """
[hub]
host = "127.0.0.1"
mcp_port = 7341

[agents.main]
adapter = "dsh"
command = "dsh-acp"
role = "lead"
args = ["--verbose"]

[agents.worker]
adapter = "claude"
command = "claude-acp"
env = { FOO = "bar" }
"""


def test_parse_sample(tmp_path: Path) -> None:
    path = tmp_path / "agents.toml"
    path.write_text(SAMPLE, encoding="utf-8")
    config = load_config(path)
    assert config.mcp_port == 7341
    assert config.lead.name == "main"
    assert config.agent("worker").env == (("FOO", "bar"),)
    assert config.agent("main").args == ("--verbose",)


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(tmp_path / "nope.toml")


def test_requires_exactly_one_lead(tmp_path: Path) -> None:
    path = tmp_path / "agents.toml"
    path.write_text('[agents.a]\ncommand = "x"\n', encoding="utf-8")
    config = load_config(path)
    with pytest.raises(ConfigError):
        _ = config.lead

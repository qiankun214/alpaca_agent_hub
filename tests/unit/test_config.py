"""配置加载、校验与凭据引用解析测试（原生 SDK 配置 schema）。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from agent_hub.config import (
    DEFAULT_MCP_ARGV_PREFIX,
    ClaudeOptions,
    DshOptions,
    LeadInjectorConfig,
    McpShimConfig,
    PermissionConfig,
    WorkerAdapterConfig,
    load_config,
    resolve_worker_configs,
    validate_config,
)
from agent_hub.domain import RuntimeKind, WorkerProfile
from agent_hub.errors import ConfigError


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _toml(
    root: Path,
    *,
    hub: str = 'state_dir = "s"\nmcp_socket = "m"\nlead_socket = "l"',
    lead: str = 'runtime = "dsh"\nlead_id = "main"',
    permissions: str = "",
    workspace: str | None = None,
    extra: str = "",
) -> str:
    roots = workspace if workspace is not None else f'allowed_roots = ["{root}"]'
    return f"""
[hub]
{hub}

[lead]
{lead}

[permissions]
{permissions}

[workspace]
{roots}
{extra}
"""


def _load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, name: str = "hub.toml") -> Path:
    monkeypatch.chdir(tmp_path)
    path = _write(tmp_path / name, text)
    return path


def test_parse_full_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_DSH_KEY", "dsh-secret")
    monkeypatch.setenv("TEST_CLAUDE_KEY", "claude-secret")
    root_b = tmp_path / "b"
    root_a = tmp_path / "a"
    hub_text = """state_dir = "s"
mcp_socket = "s/run/mcp.sock"
lead_socket = "s/run/lead.sock"
log_level = "debug"
shutdown_grace_s = 5
startup_timeout_s = 10"""
    permissions_text = """allow_rules = ["tool:read", "tool:read"]
deny_rules = ["cmd:sudo"]
lead_autonomy = ["read_paths"]
timeout_s = 60
pending_max = 4
allow_always_max = 16"""
    workspace_text = f'allowed_roots = ["{root_b}", "{root_a}/", "{root_b}"]'
    profiles_text = """
[[worker_profiles]]
name = "dsh-worker"
runtime = "dsh"
capabilities = ["python", "docs", "python"]
tools = ["b", "a", "a"]
permissions = ["p2", "p1"]
env_refs = ["TEST_DSH_KEY"]

[worker_profiles.dsh]
preset = "worker"
model = "deepseek-chat"
tools = ["read"]
permissions = ["write"]
options = { temperature = 0.2 }

[[worker_profiles]]
name = "claude-worker"
runtime = "claude"
capabilities = ["review"]
env_refs = ["TEST_CLAUDE_KEY"]

[worker_profiles.claude]
agent = "reviewer"
agent_definition = { description = "code review", prompt = "Review." }
model = "claude-sonnet-4"
tools = ["read"]
permissions = ["write"]
sdk_options = { max_turns = 4 }
"""
    text = _toml(
        tmp_path,
        hub=hub_text,
        permissions=permissions_text,
        workspace=workspace_text,
        extra=profiles_text,
    )
    path = _load(tmp_path, monkeypatch, text)
    config = load_config(path)

    assert config.config_path == str(path.resolve())
    assert config.state_dir == str((tmp_path / "s").resolve())
    assert config.hub_db_path == str((tmp_path / "s" / "hub.db").resolve())
    assert config.audit_dir == str((tmp_path / "s" / "audit").resolve())
    assert config.log_dir == str((tmp_path / "s" / "logs").resolve())
    assert config.mcp_socket == str((tmp_path / "s" / "run" / "mcp.sock").resolve())
    assert config.lead_socket == str((tmp_path / "s" / "run" / "lead.sock").resolve())
    assert config.log_level == "debug"
    assert config.shutdown_grace_s == 5
    assert config.startup_timeout_s == 10

    assert config.lead == LeadInjectorConfig(
        socket_path=config.lead_socket,
        lead_runtime=RuntimeKind.DSH,
        lead_id="main",
    )
    assert config.lead.protocol_version == 1
    assert config.lead.inject_timeout_s == 10
    assert config.lead.line_max_bytes == 1048576

    assert config.permissions == PermissionConfig(
        allow_rules=("tool:read",),
        deny_rules=("cmd:sudo",),
        lead_autonomy=("read_paths",),
        timeout_s=60,
        pending_max=4,
        allow_always_max=16,
    )
    assert config.allowed_workspace_roots == (
        str(root_b.resolve()),
        str(root_a.resolve()),
    )

    dsh_profile, claude_profile = config.worker_profiles
    assert dsh_profile.name == "dsh-worker"
    assert dsh_profile.runtime is RuntimeKind.DSH
    assert dsh_profile.capabilities == ("docs", "python")
    assert dsh_profile.tools == ("a", "b")
    assert dsh_profile.permissions == ("p1", "p2")
    assert dsh_profile.dsh == DshOptions(
        preset="worker",
        model="deepseek-chat",
        tools=("read",),
        permissions=("write",),
        options={"temperature": 0.2},
    )
    assert dsh_profile.claude is None
    assert dsh_profile.env_refs == ("TEST_DSH_KEY",)
    assert dsh_profile.env == (("TEST_DSH_KEY", "dsh-secret"),)

    assert claude_profile.name == "claude-worker"
    assert claude_profile.runtime is RuntimeKind.CLAUDE
    assert claude_profile.dsh is None
    assert claude_profile.claude == ClaudeOptions(
        agent_definition={"description": "code review", "prompt": "Review.", "name": "reviewer"},
        model="claude-sonnet-4",
        tools=("read",),
        permissions=("write",),
        sdk_options={"max_turns": 4},
    )
    assert claude_profile.env == (("TEST_CLAUDE_KEY", "claude-secret"),)

    assert config.profiles() == (
        WorkerProfile(
            name="dsh-worker",
            runtime=RuntimeKind.DSH,
            capabilities=("docs", "python"),
            tools=("a", "b"),
            permissions=("p1", "p2"),
        ),
        WorkerProfile(
            name="claude-worker",
            runtime=RuntimeKind.CLAUDE,
            capabilities=("review",),
        ),
    )
    assert not hasattr(config.profiles()[0], "dsh")

    runtime_configs = resolve_worker_configs(config)
    assert set(runtime_configs) == {"dsh-worker", "claude-worker"}
    runtime_dsh = runtime_configs["dsh-worker"]
    assert runtime_dsh.profile == "dsh-worker"
    assert runtime_dsh.runtime is RuntimeKind.DSH
    assert runtime_dsh.dsh == dsh_profile.dsh
    assert runtime_dsh.claude is None
    assert runtime_dsh.env_refs == ("TEST_DSH_KEY",)
    assert runtime_dsh.env == (("TEST_DSH_KEY", "dsh-secret"),)

    assert "dsh-secret" not in repr(config)
    assert "claude-secret" not in repr(config)
    assert "dsh-secret" not in repr(dsh_profile)
    assert "dsh-secret" not in repr(runtime_dsh)
    assert not (tmp_path / "s").exists()


def test_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    text = f"""
[lead]
runtime = "claude"
lead_id = "lead-1"

[workspace]
allowed_roots = ["{tmp_path / "work"}"]
"""
    path = _load(tmp_path, monkeypatch, text)
    config = load_config(path)
    state_dir = tmp_path / "state"

    assert config.state_dir == str(state_dir.resolve())
    assert config.hub_db_path == str((state_dir / "hub.db").resolve())
    assert config.audit_dir == str((state_dir / "audit").resolve())
    assert config.log_dir == str((state_dir / "logs").resolve())
    assert config.mcp_socket == str((state_dir / "run" / "mcp.sock").resolve())
    assert config.lead_socket == str((state_dir / "run" / "lead.sock").resolve())
    assert config.log_level == "info"
    assert config.shutdown_grace_s == 10
    assert config.startup_timeout_s == 30
    assert config.lead == LeadInjectorConfig(
        socket_path=config.lead_socket,
        lead_runtime=RuntimeKind.CLAUDE,
        lead_id="lead-1",
    )
    assert config.permissions == PermissionConfig()
    assert config.worker_profiles == ()
    assert config.profiles() == ()
    assert config.allowed_workspace_roots == (str((tmp_path / "work").resolve()),)
    assert not state_dir.exists()


def test_default_config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "configs").mkdir()
    text = f"""
[lead]
runtime = "dsh"
lead_id = "main"

[workspace]
allowed_roots = ["{tmp_path}"]
"""
    _write(tmp_path / "configs" / "hub.toml", text)
    monkeypatch.chdir(tmp_path)
    config = load_config()
    assert config.config_path == str((tmp_path / "configs" / "hub.toml").resolve())


def test_env_refs_from_dotenv_and_environment_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_DOTENV_KEY", raising=False)
    _write(tmp_path / ".env", "# comment\nTEST_DOTENV_KEY=from-dotenv\nexport OTHER=1\n")
    profiles = """
[[worker_profiles]]
name = "w"
runtime = "dsh"
env_refs = ["TEST_DOTENV_KEY"]

[worker_profiles.dsh]
preset = "worker"
"""
    path = _load(tmp_path, monkeypatch, _toml(tmp_path, extra=profiles))
    config = load_config(path)
    assert config.worker_profiles[0].env == (("TEST_DOTENV_KEY", "from-dotenv"),)

    monkeypatch.setenv("TEST_DOTENV_KEY", "from-env")
    config = load_config(path)
    assert config.worker_profiles[0].env == (("TEST_DOTENV_KEY", "from-env"),)


def test_env_refs_fall_back_to_config_dir_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_CONF_KEY", raising=False)
    conf = tmp_path / "conf"
    conf.mkdir()
    _write(conf / ".env", "TEST_CONF_KEY=from-conf\n")
    profiles = """
[[worker_profiles]]
name = "w"
runtime = "dsh"
env_refs = ["TEST_CONF_KEY"]

[worker_profiles.dsh]
preset = "worker"
"""
    text = _toml(
        tmp_path,
        hub='state_dir = "s"\nmcp_socket = "m"\nlead_socket = "l"',
        extra=profiles,
    )
    _write(conf / "hub.toml", text)
    monkeypatch.chdir(tmp_path)
    config = load_config(conf / "hub.toml")
    assert config.worker_profiles[0].env == (("TEST_CONF_KEY", "from-conf"),)


def test_env_refs_missing_or_empty_is_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_MISSING_KEY", raising=False)
    profile_template = """
[[worker_profiles]]
name = "w"
runtime = "dsh"
env_refs = ["{key}"]

[worker_profiles.dsh]
preset = "worker"
"""
    path = _load(tmp_path, monkeypatch, _toml(tmp_path, extra=profile_template.format(key="TEST_MISSING_KEY")))
    with pytest.raises(ConfigError, match="TEST_MISSING_KEY"):
        load_config(path)

    monkeypatch.setenv("TEST_MISSING_KEY", "")
    with pytest.raises(ConfigError, match="TEST_MISSING_KEY"):
        load_config(path)


def _unknown_key_cases() -> list[pytest.ParameterSet]:
    return [
        pytest.param(
            lambda root: _toml(root, extra='[runtime_host]\nacp_entry = "unix:/tmp/host.sock"'),
            id="top-level runtime_host",
        ),
        pytest.param(
            lambda root: _toml(root, extra='[[agents.worker]]\ncommand = "x"'),
            id="top-level agents",
        ),
        pytest.param(
            lambda root: _toml(root, hub='state_dir = "s"\nmcp_socket = "m"\nlead_socket = "l"\nstart_timeout_s = 10'),
            id="legacy hub start_timeout_s",
        ),
        pytest.param(
            lambda root: _toml(root, hub='state_dir = "s"\nmcp_socket = "m"\nlead_socket = "l"\ntransport = "http"'),
            id="unknown hub key",
        ),
        pytest.param(lambda root: _toml(root, lead='agent_id = "lead-main"'), id="legacy lead agent_id"),
        pytest.param(
            lambda root: _toml(
                root,
                permissions='allow = ["tool:read"]\ndeny = ["cmd:sudo"]\nlead_autonomous = ["read_paths"]',
            ),
            id="legacy permissions keys",
        ),
        pytest.param(
            lambda root: _toml(root, workspace=f'allowed_roots = ["{root}"]\nunknown = 1'),
            id="unknown workspace key",
        ),
        pytest.param(
            lambda root: _toml(
                root,
                extra="""
[[worker_profiles]]
name = "w"
runtime = "dsh"
api_key = "sk-secret"

[worker_profiles.dsh]
preset = "worker"
""",
            ),
            id="secret literal profile key",
        ),
        pytest.param(
            lambda root: _toml(
                root,
                extra="""
[[worker_profiles]]
name = "w"
runtime = "dsh"

[worker_profiles.dsh]
preset = "worker"
unknown = 1
""",
            ),
            id="unknown dsh key",
        ),
        pytest.param(
            lambda root: _toml(
                root,
                extra="""
[[worker_profiles]]
name = "w"
runtime = "claude"

[worker_profiles.claude]
agent = "reviewer"
sdk_unknown = 1
""",
            ),
            id="unknown claude key",
        ),
    ]


@pytest.mark.parametrize("builder", _unknown_key_cases())
def test_rejects_unknown_and_legacy_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, builder: Callable[[Path], str]
) -> None:
    text = builder(tmp_path)
    with pytest.raises(ConfigError):
        load_config(_load(tmp_path, monkeypatch, text))


def _invalid_value_cases() -> list[pytest.ParameterSet]:
    return [
        pytest.param(lambda root: _toml(root, lead='lead_id = "main"'), id="missing lead runtime"),
        pytest.param(lambda root: _toml(root, lead='runtime = "dsh"'), id="missing lead_id"),
        pytest.param(lambda root: _toml(root, lead='runtime = "openai"\nlead_id = "main"'), id="invalid lead runtime"),
        pytest.param(lambda root: _toml(root, workspace=""), id="missing workspace roots"),
        pytest.param(
            lambda root: _toml(root, workspace="allowed_roots = []"),
            id="empty workspace roots",
        ),
        pytest.param(
            lambda root: _toml(root, workspace='allowed_roots = ["work"]'),
            id="relative workspace root",
        ),
        pytest.param(
            lambda root: _toml(root, workspace='allowed_roots = "not-a-list"'),
            id="workspace roots not list",
        ),
        pytest.param(
            lambda root: _toml(
                root,
                hub='state_dir = "s"\nmcp_socket = "same.sock"\nlead_socket = "same.sock"',
            ),
            id="same sockets",
        ),
        pytest.param(
            lambda root: _toml(
                root,
                hub='state_dir = "s"\nmcp_socket = "m"\nlead_socket = "l"\nhub_db_path = "s/audit"\n'
                'audit_dir = "s/audit"',
            ),
            id="hub db equals audit dir",
        ),
        pytest.param(
            lambda root: _toml(
                root,
                hub='state_dir = "s"\nmcp_socket = "m"\nlead_socket = "l"\nshutdown_grace_s = 0',
            ),
            id="shutdown grace zero",
        ),
        pytest.param(
            lambda root: _toml(
                root,
                hub='state_dir = "s"\nmcp_socket = "m"\nlead_socket = "l"\nstartup_timeout_s = 0',
            ),
            id="startup timeout zero",
        ),
        pytest.param(
            lambda root: _toml(root, permissions="timeout_s = 0"),
            id="permission timeout zero",
        ),
        pytest.param(
            lambda root: _toml(root, permissions="pending_max = -1"),
            id="negative pending max",
        ),
        pytest.param(
            lambda root: _toml(root, permissions="allow_always_max = -1"),
            id="negative allow_always max",
        ),
        pytest.param(
            lambda root: _toml(root, permissions='allow_rules = "tool:read"'),
            id="permission rules wrong type",
        ),
    ]


@pytest.mark.parametrize("builder", _invalid_value_cases())
def test_rejects_invalid_config_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, builder: Callable[[Path], str]
) -> None:
    text = builder(tmp_path)
    with pytest.raises(ConfigError):
        load_config(_load(tmp_path, monkeypatch, text))


def _invalid_profile_cases() -> list[pytest.ParameterSet]:
    return [
        pytest.param(
            lambda root: _toml(
                root,
                extra="""
[[worker_profiles]]
name = "w"
runtime = "openai"

[worker_profiles.dsh]
preset = "worker"
""",
            ),
            id="invalid profile runtime",
        ),
        pytest.param(
            lambda root: _toml(root, extra='[[worker_profiles]]\nruntime = "dsh"'),
            id="missing profile name",
        ),
        pytest.param(
            lambda root: _toml(
                root,
                extra='[[worker_profiles]]\nname = "w"',
            ),
            id="missing profile runtime",
        ),
        pytest.param(
            lambda root: _toml(
                root,
                extra="""
[[worker_profiles]]
name = "w"
runtime = "dsh"
""",
            ),
            id="dsh profile missing dsh table",
        ),
        pytest.param(
            lambda root: _toml(
                root,
                extra="""
[[worker_profiles]]
name = "w"
runtime = "claude"
""",
            ),
            id="claude profile missing claude table",
        ),
        pytest.param(
            lambda root: _toml(
                root,
                extra="""
[[worker_profiles]]
name = "w"
runtime = "dsh"

[worker_profiles.dsh]
preset = "worker"

[worker_profiles.claude]
agent = "reviewer"
""",
            ),
            id="dsh profile with claude table",
        ),
        pytest.param(
            lambda root: _toml(
                root,
                extra="""
[[worker_profiles]]
name = "w"
runtime = "claude"

[worker_profiles.dsh]
preset = "worker"

[worker_profiles.claude]
agent = "reviewer"
""",
            ),
            id="claude profile with dsh table",
        ),
        pytest.param(
            lambda root: _toml(
                root,
                extra="""
[[worker_profiles]]
name = "w"
runtime = "dsh"
env_refs = ["bad-name"]

[worker_profiles.dsh]
preset = "worker"
""",
            ),
            id="invalid env ref name",
        ),
        pytest.param(
            lambda root: _toml(
                root,
                extra="""
[[worker_profiles]]
name = "w"
runtime = "dsh"
env_refs = [{ target = "K", source = "V" }]

[worker_profiles.dsh]
preset = "worker"
""",
            ),
            id="env refs object literal",
        ),
        pytest.param(
            lambda root: _toml(
                root,
                extra="""
[[worker_profiles]]
name = "w"
runtime = "claude"

[worker_profiles.claude]
agent = "a"
agent_definition = { name = "b", description = "d", prompt = "p" }
""",
            ),
            id="claude agent name conflict",
        ),
    ]


@pytest.mark.parametrize("builder", _invalid_profile_cases())
def test_rejects_invalid_worker_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, builder: Callable[[Path], str]
) -> None:
    text = builder(tmp_path)
    with pytest.raises(ConfigError):
        load_config(_load(tmp_path, monkeypatch, text))


def test_rejects_duplicate_profile_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profiles = """
[[worker_profiles]]
name = "w"
runtime = "dsh"

[worker_profiles.dsh]
preset = "worker"

[[worker_profiles]]
name = "w"
runtime = "dsh"

[worker_profiles.dsh]
preset = "worker"
"""
    with pytest.raises(ConfigError, match="w"):
        load_config(_load(tmp_path, monkeypatch, _toml(tmp_path, extra=profiles)))


def test_rejects_socket_longer_than_100_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    long_socket = "x" * 120 + ".sock"
    hub_text = f'state_dir = "s"\nmcp_socket = "{long_socket}"\nlead_socket = "l"'
    with pytest.raises(ConfigError, match="100"):
        load_config(_load(tmp_path, monkeypatch, _toml(tmp_path, hub=hub_text)))


def test_rejects_state_dir_that_is_a_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(tmp_path / "blocked", "x")
    hub_text = 'state_dir = "blocked"\nmcp_socket = "m"\nlead_socket = "l"'
    with pytest.raises(ConfigError):
        load_config(_load(tmp_path, monkeypatch, _toml(tmp_path, hub=hub_text)))


def test_rejects_missing_file_and_invalid_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigError):
        load_config(tmp_path / "missing.toml")
    path = _write(tmp_path / "broken.toml", "[hub\nstate_dir = ")
    with pytest.raises(ConfigError):
        load_config(path)


@pytest.mark.parametrize(
    ("claude_body", "expected"),
    [
        pytest.param('agent = "reviewer"', {"name": "reviewer"}, id="agent only"),
        pytest.param(
            'agent_definition = { description = "d", prompt = "p" }',
            {"description": "d", "prompt": "p"},
            id="definition only",
        ),
        pytest.param(
            'agent = "reviewer"\nagent_definition = { name = "reviewer", description = "d", prompt = "p" }',
            {"name": "reviewer", "description": "d", "prompt": "p"},
            id="agent and definition",
        ),
    ],
)
def test_claude_agent_definition_variants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    claude_body: str,
    expected: dict[str, object],
) -> None:
    profiles = f"""
[[worker_profiles]]
name = "w"
runtime = "claude"

[worker_profiles.claude]
{claude_body}
"""
    config = load_config(_load(tmp_path, monkeypatch, _toml(tmp_path, extra=profiles)))
    options = config.worker_profiles[0].claude
    assert options is not None
    assert options.agent_definition == expected


def test_validate_config_accepts_raw_dict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    raw = {
        "lead": {"runtime": "dsh", "lead_id": "main"},
        "workspace": {"allowed_roots": [str(tmp_path / "work")]},
        "hub": {"state_dir": "s", "mcp_socket": "m", "lead_socket": "l"},
    }
    config = validate_config(raw)
    assert config.config_path == ""
    assert config.state_dir == str((tmp_path / "s").resolve())
    assert config.lead.lead_id == "main"


def test_worker_adapter_config_defaults() -> None:
    shim = McpShimConfig(socket_path="/tmp/mcp.sock", argv_prefix=DEFAULT_MCP_ARGV_PREFIX)
    adapter = WorkerAdapterConfig(profiles={}, mcp_shim=shim, permissions=PermissionConfig())
    assert DEFAULT_MCP_ARGV_PREFIX == ("alpaca_agent_hub", "mcp", "--stdio")
    assert adapter.start_timeout_s == 30
    assert adapter.resume_timeout_s == 30
    assert adapter.stop_timeout_s == 5
    assert adapter.prompt_submit_timeout_s == 10
    assert adapter.turn_timeout_s == 1800

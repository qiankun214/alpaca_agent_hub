"""配置加载与校验：读取 TOML，编译 worker profile 与凭据环境变量引用。

公开契约：
- ``load_config(path)``：读取配置文件、应用默认值、校验并解析凭据引用，返回只读 ``HubConfig``。
- ``validate_config(raw, config_path=...)``：校验已解析的 TOML 字典，返回 ``HubConfig``。
- ``resolve_worker_configs(config)``：把 worker profile 编译为按 profile 名索引的
  ``WorkerRuntimeConfig`` 映射，供装配层注入 ``WorkerAdapterRouter``。

全部错误抛 ``ConfigError``；校验阶段不创建目录、不打开 socket。
凭据值只保存在内存（``env`` 字段，``repr=False``），不写日志、不进入错误信息。
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from agent_hub.domain import RuntimeKind, WorkerProfile
from agent_hub.errors import ConfigError

DEFAULT_CONFIG_PATH = "configs/hub.toml"
DEFAULT_MCP_ARGV_PREFIX: tuple[str, ...] = ("alpaca_agent_hub", "mcp", "--stdio")

_DEFAULT_STATE_DIR = "state"
_DEFAULT_LOG_LEVEL = "info"
_DEFAULT_SHUTDOWN_GRACE_S = 10
_DEFAULT_STARTUP_TIMEOUT_S = 30
_DEFAULT_LEAD_PROTOCOL_VERSION = 1
_DEFAULT_INJECT_TIMEOUT_S = 10
_DEFAULT_LINE_MAX_BYTES = 1048576
_SOCKET_MAX_BYTES = 100

_ALLOWED_TOP = {"hub", "lead", "permissions", "workspace", "worker_profiles"}
_ALLOWED_HUB = {
    "state_dir",
    "hub_db_path",
    "audit_dir",
    "mcp_socket",
    "lead_socket",
    "log_dir",
    "log_level",
    "shutdown_grace_s",
    "startup_timeout_s",
}
_ALLOWED_LEAD = {"runtime", "lead_id"}
_ALLOWED_PERMISSIONS = {
    "allow_rules",
    "deny_rules",
    "lead_autonomy",
    "timeout_s",
    "pending_max",
    "allow_always_max",
}
_ALLOWED_WORKSPACE = {"allowed_roots"}
_ALLOWED_PROFILE = {
    "name",
    "runtime",
    "capabilities",
    "tools",
    "permissions",
    "dsh",
    "claude",
    "env_refs",
}
_ALLOWED_DSH = {"preset", "model", "tools", "permissions", "options"}
_ALLOWED_CLAUDE = {"agent", "agent_definition", "model", "tools", "permissions", "sdk_options"}

_LOG_LEVELS = {"debug", "info", "warning", "error", "critical"}
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


# ---------------------------------------------------------------------------
# 配置数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PermissionConfig:
    """从 hub 配置归一化出的权限规则。"""

    allow_rules: tuple[str, ...] = ()
    deny_rules: tuple[str, ...] = ()
    lead_autonomy: tuple[str, ...] = ()
    timeout_s: int = 180
    pending_max: int = 8
    allow_always_max: int = 32


@dataclass(frozen=True, slots=True)
class LeadInjectorConfig:
    """lead 注入适配器（lead.sock 服务）的启动配置。"""

    socket_path: str
    lead_runtime: RuntimeKind
    lead_id: str
    protocol_version: int = _DEFAULT_LEAD_PROTOCOL_VERSION
    inject_timeout_s: int = _DEFAULT_INJECT_TIMEOUT_S
    line_max_bytes: int = _DEFAULT_LINE_MAX_BYTES


@dataclass(frozen=True, slots=True)
class DshOptions:
    """DSH worker 的 profile 运行时选项。"""

    preset: str | None = None
    model: str | None = None
    tools: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    options: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class ClaudeOptions:
    """Claude Code worker 的 profile 运行时选项。"""

    agent_definition: dict[str, object] | None = None
    model: str | None = None
    tools: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    sdk_options: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class WorkerProfileConfig:
    """worker profile 的完整配置：金标视图加运行时配置与凭据引用。"""

    name: str
    runtime: RuntimeKind
    capabilities: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    dsh: DshOptions | None = None
    claude: ClaudeOptions | None = None
    env_refs: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = field(default=(), repr=False)


@dataclass(frozen=True, slots=True)
class WorkerRuntimeConfig:
    """按 profile 注入 worker 适配器的运行时配置；不含明文凭据。"""

    profile: str
    runtime: RuntimeKind
    dsh: DshOptions | None = None
    claude: ClaudeOptions | None = None
    env_refs: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = field(default=(), repr=False)


@dataclass(frozen=True, slots=True)
class McpShimConfig:
    """worker 适配器注入运行时的 MCP shim 模板。"""

    socket_path: str
    argv_prefix: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class WorkerAdapterConfig:
    """WorkerAdapterRouter 的启动配置；不含密钥值。"""

    profiles: Mapping[str, WorkerRuntimeConfig]
    mcp_shim: McpShimConfig
    permissions: PermissionConfig
    start_timeout_s: int = 30
    resume_timeout_s: int = 30
    stop_timeout_s: int = 5
    prompt_submit_timeout_s: int = 10
    turn_timeout_s: int = 1800


@dataclass(frozen=True, slots=True)
class HubConfig:
    """装配层的配置快照；运行期只读。"""

    config_path: str
    state_dir: str
    hub_db_path: str
    audit_dir: str
    mcp_socket: str
    lead_socket: str
    log_dir: str
    log_level: str
    shutdown_grace_s: int
    startup_timeout_s: int
    lead: LeadInjectorConfig
    worker_profiles: tuple[WorkerProfileConfig, ...]
    allowed_workspace_roots: tuple[str, ...]
    permissions: PermissionConfig

    def profiles(self) -> tuple[WorkerProfile, ...]:
        """返回供 ``agent.list`` 展示的 worker profile 金标视图。"""
        return tuple(
            WorkerProfile(
                name=profile.name,
                runtime=profile.runtime,
                capabilities=profile.capabilities,
                tools=profile.tools,
                permissions=profile.permissions,
            )
            for profile in self.worker_profiles
        )


# ---------------------------------------------------------------------------
# 基础校验工具
# ---------------------------------------------------------------------------


def _fail(message: str) -> ConfigError:
    return ConfigError(message)


def _table(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise _fail(f"{name} 必须是表")
    return value


def _require_str(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _fail(f"{name} 必须是非空字符串")
    return value


def _optional_str(value: object, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _fail(f"{name} 必须是非空字符串或省略")
    return value


def _positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise _fail(f"{name} 必须是正整数")
    return value


def _non_negative_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _fail(f"{name} 必须是非负整数")
    return value


def _string_tuple(value: object, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise _fail(f"{name} 必须是字符串数组")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise _fail(f"{name} 的元素必须是非空字符串")
        items.append(item)
    return tuple(sorted(set(items)))


def _env_refs(value: object, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise _fail(f"{name} 必须是环境变量名数组")
    refs: list[str] = []
    for item in value:
        if not isinstance(item, str) or not _ENV_NAME_RE.match(item):
            raise _fail(f"{name} 的元素必须是合法环境变量名，不能写密钥字面量")
        if item not in refs:
            refs.append(item)
    return tuple(refs)


def _optional_table(value: object, name: str) -> dict[str, object] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise _fail(f"{name} 必须是表")
    return dict(value)


def _runtime_kind(value: object, name: str) -> RuntimeKind:
    if not isinstance(value, str):
        raise _fail(f"{name} 必须是 dsh 或 claude")
    try:
        return RuntimeKind(value)
    except ValueError as exc:
        raise _fail(f"{name} 非法：{value}") from exc


def _check_unknown(section: Mapping[str, object], allowed: set[str], name: str) -> None:
    unknown = set(section) - allowed
    if unknown:
        raise _fail(f"{name} 存在未知字段：{', '.join(sorted(unknown))}")


def _resolve_path(base: Path, value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = base / path
    return path.resolve()


# ---------------------------------------------------------------------------
# .env 与凭据解析
# ---------------------------------------------------------------------------


def _parse_dotenv(text: str) -> dict[str, str]:
    """解析 .env 文本为键值对；只做保守的常见语法处理，不执行任何代码。"""
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if not _ENV_NAME_RE.match(key):
            continue
        value = raw_value.strip()
        if value.startswith(('"', "'")):
            quote = value[0]
            end = value.find(quote, 1)
            while quote == '"' and end != -1 and value[end - 1] == "\\":
                end = value.find(quote, end + 1)
            if end != -1:
                inner = value[1:end]
                if quote == '"':
                    inner = inner.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"').replace("\\\\", "\\")
                values[key] = inner
                continue
        comment_at = value.find(" #")
        if comment_at != -1:
            value = value[:comment_at].rstrip()
        values[key] = value
    return values


def _load_dotenv_files(config_dir: Path | None) -> dict[str, str]:
    """读取 cwd 与配置目录下的 .env；不覆盖 os.environ，不记录任何值。"""
    candidates = [Path.cwd() / ".env"]
    if config_dir is not None:
        candidate = config_dir / ".env"
        if candidate != candidates[0]:
            candidates.append(candidate)
    values: dict[str, str] = {}
    for path in candidates:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise _fail(f"无法读取环境文件：{path}") from exc
        for key, value in _parse_dotenv(text).items():
            values.setdefault(key, value)
    return values


def _resolve_env_refs(refs: tuple[str, ...], *, dotenv: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    """把环境变量名解析为内存中的值；缺失或为空时报 ConfigError，不暴露值。"""
    resolved: list[tuple[str, str]] = []
    missing: list[str] = []
    for name in refs:
        if name in os.environ:
            value = os.environ[name]
        elif name in dotenv:
            value = dotenv[name]
        else:
            missing.append(name)
            continue
        if not value:
            missing.append(name)
            continue
        resolved.append((name, value))
    if missing:
        raise _fail(f"引用的环境变量缺失或为空：{', '.join(missing)}")
    return tuple(resolved)


def _env_covers(refs: tuple[str, ...], env: tuple[tuple[str, str], ...]) -> bool:
    values = dict(env)
    return all(bool(values.get(name)) for name in refs)


# ---------------------------------------------------------------------------
# TOML 子结构
# ---------------------------------------------------------------------------


def _parse_dsh_options(section: Mapping[str, object], name: str) -> DshOptions:
    _check_unknown(section, _ALLOWED_DSH, name)
    return DshOptions(
        preset=_optional_str(section.get("preset"), f"{name}.preset"),
        model=_optional_str(section.get("model"), f"{name}.model"),
        tools=_string_tuple(section.get("tools"), f"{name}.tools"),
        permissions=_string_tuple(section.get("permissions"), f"{name}.permissions"),
        options=_optional_table(section.get("options"), f"{name}.options"),
    )


def _parse_claude_options(section: Mapping[str, object], name: str) -> ClaudeOptions:
    _check_unknown(section, _ALLOWED_CLAUDE, name)
    agent = _optional_str(section.get("agent"), f"{name}.agent")
    raw_definition = section.get("agent_definition")
    if raw_definition is not None and not isinstance(raw_definition, Mapping):
        raise _fail(f"{name}.agent_definition 必须是表")
    definition: dict[str, object] | None = None if raw_definition is None else dict(raw_definition)
    if agent is not None:
        if definition is None:
            definition = {}
        existing = definition.get("name")
        if existing is not None and existing != agent:
            raise _fail(f"{name}.agent 与 {name}.agent_definition.name 不一致")
        definition["name"] = agent
    return ClaudeOptions(
        agent_definition=definition,
        model=_optional_str(section.get("model"), f"{name}.model"),
        tools=_string_tuple(section.get("tools"), f"{name}.tools"),
        permissions=_string_tuple(section.get("permissions"), f"{name}.permissions"),
        sdk_options=_optional_table(section.get("sdk_options"), f"{name}.sdk_options"),
    )


def _parse_worker_profile(
    item: object,
    index: int,
    *,
    dotenv: Mapping[str, str],
) -> WorkerProfileConfig:
    name_prefix = f"worker_profiles[{index}]"
    section = _table(item, name_prefix)
    _check_unknown(section, _ALLOWED_PROFILE, name_prefix)
    name = _require_str(section.get("name"), f"{name_prefix}.name")
    runtime = _runtime_kind(section.get("runtime"), f"{name_prefix}.runtime")
    capabilities = _string_tuple(section.get("capabilities"), f"worker profile {name} capabilities")
    tools = _string_tuple(section.get("tools"), f"worker profile {name} tools")
    permissions = _string_tuple(section.get("permissions"), f"worker profile {name} permissions")
    env_refs = _env_refs(section.get("env_refs"), f"worker profile {name} env_refs")

    has_dsh = "dsh" in section
    has_claude = "claude" in section
    if runtime is RuntimeKind.DSH:
        if not has_dsh:
            raise _fail(f"worker profile {name}（runtime=dsh）缺少 [worker_profiles.dsh]")
        if has_claude:
            raise _fail(f"worker profile {name}（runtime=dsh）不能同时配置 [worker_profiles.claude]")
        dsh: DshOptions | None = _parse_dsh_options(
            _table(section.get("dsh"), f"worker profile {name} dsh"),
            f"worker profile {name} dsh",
        )
        claude: ClaudeOptions | None = None
    else:
        if not has_claude:
            raise _fail(f"worker profile {name}（runtime=claude）缺少 [worker_profiles.claude]")
        if has_dsh:
            raise _fail(f"worker profile {name}（runtime=claude）不能同时配置 [worker_profiles.dsh]")
        dsh = None
        claude = _parse_claude_options(
            _table(section.get("claude"), f"worker profile {name} claude"),
            f"worker profile {name} claude",
        )

    env = _resolve_env_refs(env_refs, dotenv=dotenv)
    return WorkerProfileConfig(
        name=name,
        runtime=runtime,
        capabilities=capabilities,
        tools=tools,
        permissions=permissions,
        dsh=dsh,
        claude=claude,
        env_refs=env_refs,
        env=env,
    )


# ---------------------------------------------------------------------------
# 校验与加载
# ---------------------------------------------------------------------------


def validate_config(raw: Mapping[str, object], *, config_path: str = "") -> HubConfig:
    """校验已解析的 TOML 字典，返回 HubConfig；不创建目录、不打开 socket。"""
    if not isinstance(raw, Mapping):
        raise _fail("配置文件顶层必须是表")
    _check_unknown(raw, _ALLOWED_TOP, "顶层配置")

    hub_raw = _table(raw.get("hub", {}), "[hub]")
    lead_raw = _table(raw.get("lead", {}), "[lead]")
    permissions_raw = _table(raw.get("permissions", {}), "[permissions]")
    workspace_raw = _table(raw.get("workspace", {}), "[workspace]")
    _check_unknown(hub_raw, _ALLOWED_HUB, "[hub]")
    _check_unknown(lead_raw, _ALLOWED_LEAD, "[lead]")
    _check_unknown(permissions_raw, _ALLOWED_PERMISSIONS, "[permissions]")
    _check_unknown(workspace_raw, _ALLOWED_WORKSPACE, "[workspace]")

    cwd = Path.cwd()
    config_dir = Path(config_path).parent if config_path else None
    dotenv = _load_dotenv_files(config_dir)

    state_dir = _resolve_path(cwd, _require_str(hub_raw.get("state_dir", _DEFAULT_STATE_DIR), "hub.state_dir"))
    hub_db_path = _resolve_path(
        cwd,
        _require_str(hub_raw.get("hub_db_path", str(state_dir / "hub.db")), "hub.hub_db_path"),
    )
    audit_dir = _resolve_path(
        cwd,
        _require_str(hub_raw.get("audit_dir", str(state_dir / "audit")), "hub.audit_dir"),
    )
    log_dir = _resolve_path(
        cwd,
        _require_str(hub_raw.get("log_dir", str(state_dir / "logs")), "hub.log_dir"),
    )
    mcp_socket = _resolve_path(
        cwd,
        _require_str(hub_raw.get("mcp_socket", str(state_dir / "run" / "mcp.sock")), "hub.mcp_socket"),
    )
    lead_socket = _resolve_path(
        cwd,
        _require_str(hub_raw.get("lead_socket", str(state_dir / "run" / "lead.sock")), "hub.lead_socket"),
    )

    if len(str(mcp_socket).encode("utf-8")) > _SOCKET_MAX_BYTES:
        raise _fail("hub.mcp_socket 路径超过 100 字节")
    if len(str(lead_socket).encode("utf-8")) > _SOCKET_MAX_BYTES:
        raise _fail("hub.lead_socket 路径超过 100 字节")
    if mcp_socket == lead_socket:
        raise _fail("hub.mcp_socket 与 hub.lead_socket 不能相同")
    if hub_db_path == audit_dir:
        raise _fail("hub.hub_db_path 与 hub.audit_dir 不能相同")
    if state_dir.exists():
        if not state_dir.is_dir():
            raise _fail("state_dir 不是目录")
        probe = state_dir
    else:
        probe = state_dir.parent
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
    if not probe.is_dir() or not os.access(probe, os.W_OK):
        raise _fail("state_dir 不可创建或不可写")

    log_level = _require_str(hub_raw.get("log_level", _DEFAULT_LOG_LEVEL), "hub.log_level").lower()
    if log_level not in _LOG_LEVELS:
        raise _fail(f"hub.log_level 非法：{log_level}")
    shutdown_grace_s = _positive_int(
        hub_raw.get("shutdown_grace_s", _DEFAULT_SHUTDOWN_GRACE_S),
        "hub.shutdown_grace_s",
    )
    startup_timeout_s = _positive_int(
        hub_raw.get("startup_timeout_s", _DEFAULT_STARTUP_TIMEOUT_S),
        "hub.startup_timeout_s",
    )

    lead_runtime = _runtime_kind(lead_raw.get("runtime"), "lead.runtime")
    lead_id = _require_str(lead_raw.get("lead_id"), "lead.lead_id")
    lead_config = LeadInjectorConfig(
        socket_path=str(lead_socket),
        lead_runtime=lead_runtime,
        lead_id=lead_id,
    )

    permissions = PermissionConfig(
        allow_rules=_string_tuple(permissions_raw.get("allow_rules"), "permissions.allow_rules"),
        deny_rules=_string_tuple(permissions_raw.get("deny_rules"), "permissions.deny_rules"),
        lead_autonomy=_string_tuple(permissions_raw.get("lead_autonomy"), "permissions.lead_autonomy"),
        timeout_s=_positive_int(permissions_raw.get("timeout_s", 180), "permissions.timeout_s"),
        pending_max=_non_negative_int(permissions_raw.get("pending_max", 8), "permissions.pending_max"),
        allow_always_max=_non_negative_int(
            permissions_raw.get("allow_always_max", 32),
            "permissions.allow_always_max",
        ),
    )

    roots_raw = workspace_raw.get("allowed_roots")
    if not isinstance(roots_raw, list) or not roots_raw:
        raise _fail("workspace.allowed_roots 至少需要一项绝对路径")
    roots: list[str] = []
    seen_roots: set[str] = set()
    for index, item in enumerate(roots_raw):
        if not isinstance(item, str) or not item.strip():
            raise _fail(f"workspace.allowed_roots[{index}] 必须是非空字符串")
        path = Path(item)
        if not path.is_absolute():
            raise _fail(f"workspace.allowed_roots[{index}] 必须是绝对路径")
        resolved_root = str(path.resolve())
        if resolved_root in seen_roots:
            continue
        seen_roots.add(resolved_root)
        roots.append(resolved_root)
    allowed_roots = tuple(roots)

    profiles_raw = raw.get("worker_profiles", [])
    if profiles_raw is None:
        profiles_raw = []
    if not isinstance(profiles_raw, list):
        raise _fail("worker_profiles 必须是表数组（[[worker_profiles]]）")
    profiles: list[WorkerProfileConfig] = []
    seen_names: set[str] = set()
    for index, item in enumerate(profiles_raw):
        profile = _parse_worker_profile(item, index, dotenv=dotenv)
        if profile.name in seen_names:
            raise _fail(f"worker profile 名称重复：{profile.name}")
        seen_names.add(profile.name)
        profiles.append(profile)

    return HubConfig(
        config_path=config_path,
        state_dir=str(state_dir),
        hub_db_path=str(hub_db_path),
        audit_dir=str(audit_dir),
        mcp_socket=str(mcp_socket),
        lead_socket=str(lead_socket),
        log_dir=str(log_dir),
        log_level=log_level,
        shutdown_grace_s=shutdown_grace_s,
        startup_timeout_s=startup_timeout_s,
        lead=lead_config,
        worker_profiles=tuple(profiles),
        allowed_workspace_roots=allowed_roots,
        permissions=permissions,
    )


def load_config(path: str | Path | None = None) -> HubConfig:
    """读取并校验 hub 配置；默认读取 ``configs/hub.toml``。"""
    target = Path(path) if path else Path(DEFAULT_CONFIG_PATH)
    if not target.is_file():
        raise _fail(f"配置文件不存在：{target}")
    try:
        with target.open("rb") as handle:
            raw = tomllib.load(handle)
    except OSError as exc:
        raise _fail(f"无法读取配置文件：{target}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise _fail(f"配置文件不是合法 TOML：{exc}") from exc
    if not isinstance(raw, Mapping):
        raise _fail("配置文件顶层必须是表")
    return validate_config(raw, config_path=str(target.resolve()))


def resolve_worker_configs(config: HubConfig) -> dict[str, WorkerRuntimeConfig]:
    """编译 worker profile 运行时配置；必要时重新解析凭据环境变量引用。"""
    dotenv: dict[str, str] | None = None
    resolved: dict[str, WorkerRuntimeConfig] = {}
    for profile in config.worker_profiles:
        if profile.name in resolved:
            raise _fail(f"worker profile 名称重复：{profile.name}")
        env = profile.env
        if profile.env_refs and not _env_covers(profile.env_refs, env):
            if dotenv is None:
                config_dir = Path(config.config_path).parent if config.config_path else None
                dotenv = _load_dotenv_files(config_dir)
            env = _resolve_env_refs(profile.env_refs, dotenv=dotenv)
        resolved[profile.name] = WorkerRuntimeConfig(
            profile=profile.name,
            runtime=profile.runtime,
            dsh=profile.dsh,
            claude=profile.claude,
            env_refs=profile.env_refs,
            env=env,
        )
    return resolved


__all__ = [
    "DEFAULT_CONFIG_PATH",
    "DEFAULT_MCP_ARGV_PREFIX",
    "ClaudeOptions",
    "DshOptions",
    "HubConfig",
    "LeadInjectorConfig",
    "McpShimConfig",
    "PermissionConfig",
    "WorkerAdapterConfig",
    "WorkerProfileConfig",
    "WorkerRuntimeConfig",
    "load_config",
    "resolve_worker_configs",
    "validate_config",
]

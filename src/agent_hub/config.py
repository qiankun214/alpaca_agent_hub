"""配置加载与校验：读取 TOML，拒绝 worker 启动参数与未知字段。"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from agent_hub.errors import ConfigError

DEFAULT_CONFIG_PATH = "configs/hub.toml"
_DEFAULT_STATE_DIR = "state"
_DEFAULT_LOG_LEVEL = "info"
_ALLOWED_TOP = {"hub", "lead", "runtime_host", "permissions"}
_ALLOWED_HUB = {
    "state_dir",
    "mcp_socket",
    "hub_db_path",
    "audit_dir",
    "log_dir",
    "log_level",
    "shutdown_grace_s",
    "start_timeout_s",
    "question_timeout_s",
}
_ALLOWED_LEAD = {"agent_id"}
_ALLOWED_HOST = {"acp_entry"}
_ALLOWED_PERMISSIONS = {"allow", "deny", "lead_autonomous"}
_LOG_LEVELS = {"debug", "info", "warning", "error", "critical"}


@dataclass(frozen=True, slots=True)
class PermissionPolicy:
    """从 hub 配置归一化出的权限规则。"""

    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    lead_autonomous: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RuntimeHostConfig:
    """runtime 宿主 ACP 入口配置。"""

    acp_entry: str


@dataclass(frozen=True, slots=True)
class HubConfig:
    """装配层的配置快照。"""

    config_path: str
    state_dir: str
    hub_db_path: str
    audit_dir: str
    mcp_socket: str
    log_dir: str
    log_level: str
    shutdown_grace_s: int
    start_timeout_s: int
    lead_identity: str
    runtime_host: RuntimeHostConfig
    permissions: PermissionPolicy
    question_timeout_s: int


def _fail(message: str) -> ConfigError:
    return ConfigError(message)


def _require_str(value: object, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise _fail(f"{name} 必须是非空字符串")
    return value


def _positive_int(value: object, name: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise _fail(f"{name} 必须是 >= {minimum} 的整数")
    return value


def _string_tuple(value: object, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise _fail(f"{name} 必须是非空字符串数组")
    return tuple(sorted(set(value)))


def _check_unknown(section: dict[str, object], allowed: set[str], name: str) -> None:
    unknown = set(section) - allowed
    if unknown:
        raise _fail(f"{name} 存在未知字段：{', '.join(sorted(unknown))}")


def _resolve_path(base: Path, value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def _resolve_socket(base: Path, value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def load_config(path: str | Path | None = None) -> HubConfig:
    """读取并校验 hub 配置；未知字段与 worker 启动配置直接报错。"""
    target = Path(path) if path else Path(DEFAULT_CONFIG_PATH)
    if not target.is_file():
        raise _fail(f"配置文件不存在：{target}")
    try:
        with target.open("rb") as handle:
            raw = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise _fail(f"配置文件不是合法 TOML：{exc}") from exc
    if not isinstance(raw, dict):
        raise _fail("配置文件顶层必须是表")
    _check_unknown(raw, _ALLOWED_TOP, "顶层配置")
    for forbidden in ("agents", "workers", "templates"):
        if forbidden in raw:
            raise _fail(f"hub 配置不接受 worker 启动配置段：{forbidden}")

    hub_raw = raw.get("hub") or {}
    lead_raw = raw.get("lead") or {}
    host_raw = raw.get("runtime_host") or {}
    perm_raw = raw.get("permissions") or {}
    if not isinstance(hub_raw, dict) or not isinstance(lead_raw, dict):
        raise _fail("hub / lead 必须是表")
    if not isinstance(host_raw, dict) or not isinstance(perm_raw, dict):
        raise _fail("runtime_host / permissions 必须是表")
    _check_unknown(hub_raw, _ALLOWED_HUB, "[hub]")
    _check_unknown(lead_raw, _ALLOWED_LEAD, "[lead]")
    _check_unknown(host_raw, _ALLOWED_HOST, "[runtime_host]")
    _check_unknown(perm_raw, _ALLOWED_PERMISSIONS, "[permissions]")

    cwd = Path.cwd()
    state_dir_raw = _require_str(hub_raw.get("state_dir", _DEFAULT_STATE_DIR), "hub.state_dir")
    state_dir = _resolve_path(cwd, state_dir_raw)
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
    socket_raw = hub_raw.get("mcp_socket", str(state_dir / "run" / "mcp.sock"))
    mcp_socket = _resolve_socket(cwd, _require_str(socket_raw, "hub.mcp_socket"))
    if len(str(mcp_socket).encode("utf-8")) > 100:
        raise _fail("mcp_socket 路径超过 100 字节")
    if str(hub_db_path) == str(audit_dir):
        raise _fail("hub_db_path 与 audit_dir 不能相同")
    if state_dir.exists() and not state_dir.is_dir():
        raise _fail("state_dir 不是目录")
    probe = state_dir
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    if not probe.is_dir() or not os.access(probe, os.W_OK):
        raise _fail("state_dir 不可创建或不可写")

    log_level = _require_str(hub_raw.get("log_level", _DEFAULT_LOG_LEVEL), "hub.log_level").lower()
    if log_level not in _LOG_LEVELS:
        raise _fail(f"hub.log_level 非法：{log_level}")
    shutdown_grace_s = _positive_int(hub_raw.get("shutdown_grace_s", 10), "hub.shutdown_grace_s", minimum=0)
    start_timeout_s = _positive_int(hub_raw.get("start_timeout_s", 30), "hub.start_timeout_s")
    question_timeout_s = _positive_int(hub_raw.get("question_timeout_s", 180), "hub.question_timeout_s")

    lead_identity = _require_str(lead_raw.get("agent_id"), "lead.agent_id")
    acp_entry = _require_str(host_raw.get("acp_entry"), "runtime_host.acp_entry")

    permissions = PermissionPolicy(
        allow=_string_tuple(perm_raw.get("allow"), "permissions.allow"),
        deny=_string_tuple(perm_raw.get("deny"), "permissions.deny"),
        lead_autonomous=_string_tuple(perm_raw.get("lead_autonomous"), "permissions.lead_autonomous"),
    )

    return HubConfig(
        config_path=str(target.resolve()),
        state_dir=str(state_dir),
        hub_db_path=str(hub_db_path),
        audit_dir=str(audit_dir),
        mcp_socket=str(mcp_socket),
        log_dir=str(log_dir),
        log_level=log_level,
        shutdown_grace_s=shutdown_grace_s,
        start_timeout_s=start_timeout_s,
        lead_identity=lead_identity,
        runtime_host=RuntimeHostConfig(acp_entry=acp_entry),
        permissions=permissions,
        question_timeout_s=question_timeout_s,
    )


__all__ = ["DEFAULT_CONFIG_PATH", "HubConfig", "PermissionPolicy", "RuntimeHostConfig", "load_config"]

"""ACP 权限与 elicitation 四档策略。

硬性拒绝清单写死在这里，配置只能追加强制拒绝项，不能删除或放宽。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from agent_hub.domain import PermissionAsk, PermissionDecision


class PermissionTier(StrEnum):
    """一次权限或 elicitation 请求的档位。"""

    RULE_ALLOW = "rule_allow"
    RULE_DENY = "rule_deny"
    LEAD_AUTONOMY = "lead_autonomy"
    USER_DECISION = "user_decision"


@dataclass(frozen=True, slots=True)
class PermissionConfig:
    """权限规则与配额。"""

    allow_rules: tuple[str, ...] = ()
    deny_rules: tuple[str, ...] = ()
    lead_autonomy: tuple[str, ...] = ()
    escalation: str = "lead_first"
    timeout_s: int = 180
    pending_max: int = 8
    allow_always_max: int = 32

    @classmethod
    def from_policy(
        cls,
        policy: object,
        *,
        timeout_s: int = 180,
        escalation: str = "lead_first",
    ) -> PermissionConfig:
        """从 config.PermissionPolicy 构造。"""
        return cls(
            allow_rules=tuple(getattr(policy, "allow", ()) or ()),
            deny_rules=tuple(getattr(policy, "deny", ()) or ()),
            lead_autonomy=tuple(getattr(policy, "lead_autonomous", ()) or ()),
            escalation=escalation,
            timeout_s=timeout_s,
        )


_COMMAND_HARD_DENY: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(^|[;&|]\s*)(sudo|doas)\b"),
    re.compile(r"(?i)\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+/(?:\s|$)"),
    re.compile(r"(?i)\bgit\s+clean\s+-fdx\b"),
    re.compile(r"(?i)\bgit\s+push\s+--force\b"),
    re.compile(r"(?i)\bchmod\s+777\b"),
    re.compile(r"(?i)(curl|wget)[^\n|]*\|\s*(sh|bash)\b"),
)
_SENSITIVE_PATH_PARTS = (
    "/.env",
    "\\.env",
    ".ssh",
    ".aws",
    ".config/gcloud",
    "id_rsa",
    "id_ed25519",
)


def hard_deny_reason(ask: PermissionAsk) -> str | None:
    """命中固定危险清单时返回原因。"""
    command = ask.command or ""
    for pattern in _COMMAND_HARD_DENY:
        if pattern.search(command):
            return "dangerous_command"
    for path in ask.paths:
        lowered = path.lower()
        if any(part in lowered for part in _SENSITIVE_PATH_PARTS):
            return "sensitive_path"
    return None


def _matches(rule: str, ask: PermissionAsk) -> bool:
    """把规则解释为工具名、命令/路径前缀或子串匹配。"""
    value = rule.strip()
    if not value:
        return False
    if value == "*":
        return True
    lowered = value.lower()
    if lowered.startswith("tool:"):
        return ask.tool == value.split(":", 1)[1]
    if lowered.startswith("path:"):
        prefix = value.split(":", 1)[1]
        return any(path.startswith(prefix) for path in ask.paths)
    if lowered.startswith("cmd:"):
        prefix = value.split(":", 1)[1]
        command = ask.command or ""
        return command.startswith(prefix)
    if value == ask.tool:
        return True
    if ask.command and (value in ask.command or ask.command.startswith(value)):
        return True
    return any(path == value or path.startswith(value) for path in ask.paths)


def _category_matches(category: str, ask: PermissionAsk) -> bool:
    lowered = category.strip().lower()
    tool = ask.tool.lower()
    command = (ask.command or "").lower()
    if lowered == "read_paths":
        return any(token in tool for token in ("read", "list", "glob", "grep", "search")) or (
            command.split()[0] in {"cat", "ls", "rg", "grep", "find", "head", "tail"} if command.split() else False
        )
    if lowered == "workspace_write":
        return any(token in tool for token in ("edit", "write", "patch", "create", "delete")) or (
            bool(command.split()) and command.split()[0] in {"touch", "mkdir", "mv", "cp", "rm"}
        )
    if lowered == "run_tests":
        return "test" in tool or any(token in command for token in ("pytest", "npm test", "pnpm test", "make test"))
    return _matches(category, ask)


def classify_permission(config: PermissionConfig, ask: PermissionAsk) -> PermissionTier:
    """按配置把权限请求分成四档。"""
    if hard_deny_reason(ask) is not None:
        return PermissionTier.RULE_DENY
    if any(_matches(rule, ask) for rule in config.deny_rules):
        return PermissionTier.RULE_DENY
    if any(_matches(rule, ask) for rule in config.allow_rules):
        return PermissionTier.RULE_ALLOW
    if config.escalation == "deny":
        return PermissionTier.RULE_DENY
    if any(_category_matches(category, ask) for category in config.lead_autonomy):
        return PermissionTier.LEAD_AUTONOMY
    return PermissionTier.USER_DECISION


def decision_for_rule(tier: PermissionTier, ask: PermissionAsk) -> PermissionDecision | None:
    """规则档直接返回决定；需要升级时返回 None。"""
    if tier is PermissionTier.RULE_ALLOW:
        if PermissionDecision.ALLOW_ONCE in ask.options:
            return PermissionDecision.ALLOW_ONCE
        if PermissionDecision.ALLOW_ALWAYS in ask.options:
            return PermissionDecision.ALLOW_ALWAYS
        return PermissionDecision.ALLOW_ONCE
    if tier is PermissionTier.RULE_DENY:
        return PermissionDecision.REJECT
    return None


def option_kind(decision: PermissionDecision) -> str:
    """把 hub 决定映射到宿主 PermissionOption.kind 前缀。"""
    if decision is PermissionDecision.ALLOW_ONCE:
        return "allow_once"
    if decision is PermissionDecision.ALLOW_ALWAYS:
        return "allow_always"
    return "reject"


__all__ = [
    "PermissionConfig",
    "PermissionTier",
    "classify_permission",
    "decision_for_rule",
    "hard_deny_reason",
    "option_kind",
]

"""权限策略：决定 ACP 的 ``session/request_permission`` 如何应答。

默认拒绝。放行规则按「工具名 + 路径前缀」白名单配置，见 docs/spec.md 的安全章节。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class PermissionPolicy:
    """最小权限策略。"""

    allowed_tools: frozenset[str] = field(default_factory=frozenset)
    allowed_paths: tuple[str, ...] = ()

    def allows(self, tool: str, path: str | None = None) -> bool:
        """判断一次调用是否放行；未配置的调用一律拒绝。"""
        if tool not in self.allowed_tools:
            return False
        if path is None:
            return True
        return any(path.startswith(prefix) for prefix in self.allowed_paths)

"""把 ``session/update`` 归一化成 hub 内部事件。

ACP 的 update 是联合类型（文本增量、工具调用、计划、权限请求等），
不同 Agent 的实现细节差异很大；本模块负责降级，保证上层只看到稳定结构。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class EventKind(StrEnum):
    """hub 关心的更新类型。"""

    TEXT = "text"
    TOOL = "tool"
    PLAN = "plan"
    PERMISSION = "permission"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class HubEvent:
    """归一化后的事件。"""

    kind: EventKind
    session_id: str
    payload: dict[str, Any]

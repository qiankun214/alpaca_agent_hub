"""领域模型：与协议无关的纯数据。

本模块不 import 项目内其他模块，也不 import 第三方库，保证可以被任何一层安全引用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum


class AgentState(StrEnum):
    """Agent 的忙闲状态，决定消息走推送还是拉取（见 docs/spec.md 的投递模型）。"""

    IDLE = "idle"
    RUNNING = "running"
    QUEUED = "queued"
    EXITED = "exited"


class MessageKind(StrEnum):
    """消息意图：告知、请求、回复。只有 request 需要闭环。"""

    INFORM = "inform"
    REQUEST = "request"
    REPLY = "reply"


class MentionStatus(StrEnum):
    """被 @ 的任务状态。"""

    OPEN = "open"
    ANSWERED = "answered"
    EXPIRED = "expired"


def utc_now() -> datetime:
    """当前 UTC 时间，统一带时区。"""
    return datetime.now(tz=UTC)


@dataclass(frozen=True, slots=True)
class Message:
    """房间内的一条消息。

    ``recipients`` 为空表示广播；``requires_reply`` 为真时 hub 会为每个收件人
    创建一条 Mention 记录并跟踪是否被回应。
    """

    seq: int
    room: str
    sender: str
    text: str
    recipients: tuple[str, ...] = ()
    kind: MessageKind = MessageKind.INFORM
    requires_reply: bool = False
    refs: tuple[str, ...] = ()
    ts: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if self.seq < 0:
            raise ValueError("seq 不能为负数")
        if not self.text.strip():
            raise ValueError("消息正文不能为空")
        if self.requires_reply and self.kind is not MessageKind.REQUEST:
            raise ValueError("只有 request 消息可以要求回复")

    @property
    def is_broadcast(self) -> bool:
        """收件人为空即广播。"""
        return not self.recipients


@dataclass(frozen=True, slots=True)
class Mention:
    """一次 @：它是一条待办，而不是一条通知。"""

    mention_id: str
    room: str
    sender: str
    target: str
    message_seq: int
    deadline: datetime
    status: MentionStatus = MentionStatus.OPEN

    def is_overdue(self, now: datetime | None = None) -> bool:
        """是否已超过应回复时间。"""
        return (now or utc_now()) > self.deadline


@dataclass(frozen=True, slots=True)
class AgentSpec:
    """一个 Agent 的启动描述，对应 configs/agents.toml 里的一项。"""

    name: str
    adapter: str
    command: str
    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    role: str = "worker"

    @property
    def is_lead(self) -> bool:
        """主 Agent 只有一个，由角色字段标记。"""
        return self.role == "lead"


@dataclass(frozen=True, slots=True)
class Room:
    """房间：hub 自己实现的消息空间。"""

    room_id: str
    name: str
    members: tuple[str, ...] = ()

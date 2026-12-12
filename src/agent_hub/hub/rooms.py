"""房间与消息：hub 自己实现的消息空间，@ 会转成待办（Mention）。"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from agent_hub.domain import Mention, MentionStatus, Message, Room, utc_now
from agent_hub.errors import HubError

DEFAULT_MENTION_TIMEOUT = timedelta(minutes=30)


@dataclass(slots=True)
class RoomService:
    """房间的内存视图；消息与待办落库由 store 负责。"""

    _rooms: dict[str, Room] = field(default_factory=dict)
    _messages: dict[str, list[Message]] = field(default_factory=dict)
    _mentions: dict[str, list[Mention]] = field(default_factory=dict)
    _next_seq: dict[str, int] = field(default_factory=dict)

    def create(self, name: str, members: tuple[str, ...] = ()) -> Room:
        """新建房间，编号用短随机串。"""
        room = Room(room_id=uuid.uuid4().hex[:12], name=name, members=members)
        self._rooms[room.room_id] = room
        self._messages[room.room_id] = []
        self._mentions[room.room_id] = []
        self._next_seq[room.room_id] = 0
        return room

    def post(
        self,
        room_id: str,
        sender: str,
        text: str,
        recipients: tuple[str, ...] = (),
        requires_reply: bool = False,
    ) -> Message:
        """追加一条消息；发给不存在的收件人直接报错，避免消息黑洞。"""
        room = self._require_room(room_id)
        unknown = [name for name in recipients if name not in room.members]
        if unknown:
            raise HubError(f"房间 {room_id} 里没有这些成员：{', '.join(unknown)}")

        seq = self._next_seq[room_id]
        self._next_seq[room_id] = seq + 1
        message = Message(
            seq=seq,
            room=room_id,
            sender=sender,
            text=text,
            recipients=recipients,
            requires_reply=requires_reply,
        )
        self._messages[room_id].append(message)
        return message

    def history(self, room_id: str, since_seq: int = 0, limit: int = 50) -> tuple[Message, ...]:
        """按 ``since_seq`` 增量拉取，避免把整个房间塞进上下文。"""
        self._require_room(room_id)
        return tuple(msg for msg in self._messages[room_id] if msg.seq >= since_seq)[:limit]

    def make_mention(self, message: Message, target: str, timeout: timedelta | None = None) -> Mention:
        """由一条要求回复的消息派生待办，并记账。"""
        room = self._require_room(message.room)
        if not message.requires_reply:
            raise HubError("只有要求回复的消息才能派生 @ 待办")
        if target not in room.members:
            raise HubError(f"房间 {room.room_id} 里没有成员：{target}")
        mention = Mention(
            mention_id=uuid.uuid4().hex[:12],
            room=message.room,
            sender=message.sender,
            target=target,
            message_seq=message.seq,
            deadline=utc_now() + (timeout or DEFAULT_MENTION_TIMEOUT),
        )
        self._mentions[room.room_id].append(mention)
        return mention

    def open_mentions(self, room_id: str, target: str) -> tuple[Mention, ...]:
        """某人在某房间里尚未回应的 @。"""
        self._require_room(room_id)
        return tuple(
            mention
            for mention in self._mentions[room_id]
            if mention.target == target and mention.status is MentionStatus.OPEN
        )

    def answer_mention(self, room_id: str, mention_id: str) -> Mention:
        """闭环一条待办，返回置为 answered 之后的副本。"""
        self._require_room(room_id)
        for mention in self._mentions[room_id]:
            if mention.mention_id == mention_id:
                answered = Mention(
                    mention_id=mention.mention_id,
                    room=mention.room,
                    sender=mention.sender,
                    target=mention.target,
                    message_seq=mention.message_seq,
                    deadline=mention.deadline,
                    status=MentionStatus.ANSWERED,
                )
                self._mentions[room_id][self._mentions[room_id].index(mention)] = answered
                return answered
        raise HubError(f"待办不存在：{mention_id}")

    def _require_room(self, room_id: str) -> Room:
        """取房间，不存在时报错。"""
        try:
            return self._rooms[room_id]
        except KeyError:
            raise HubError(f"房间不存在：{room_id}") from None

"""房间服务测试：消息追加、增量拉取、@ 待办闭环。"""

from __future__ import annotations

import pytest

from agent_hub.errors import HubError
from agent_hub.hub.rooms import RoomService


@pytest.fixture
def rooms() -> RoomService:
    service = RoomService()
    service.create("dev", members=("lead", "w1"))
    return service


def test_post_and_history(rooms: RoomService) -> None:
    room = next(iter(rooms._rooms.values()))
    rooms.post(room.room_id, "lead", "第一条")
    rooms.post(room.room_id, "w1", "第二条")
    assert [msg.seq for msg in rooms.history(room.room_id)] == [0, 1]
    assert [msg.text for msg in rooms.history(room.room_id, since_seq=1)] == ["第二条"]


def test_unknown_recipient_is_rejected(rooms: RoomService) -> None:
    room = next(iter(rooms._rooms.values()))
    with pytest.raises(HubError):
        rooms.post(room.room_id, "lead", "x", recipients=("ghost",))


def test_mention_lifecycle(rooms: RoomService) -> None:
    room = next(iter(rooms._rooms.values()))
    message = rooms.post(room.room_id, "lead", "帮我看下", recipients=("w1",), requires_reply=True)
    mention = rooms.make_mention(message, "w1")
    assert rooms.open_mentions(room.room_id, "w1") == (mention,)

    rooms.answer_mention(room.room_id, mention.mention_id)
    assert rooms.open_mentions(room.room_id, "w1") == ()


def test_mention_requires_reply_flag(rooms: RoomService) -> None:
    room = next(iter(rooms._rooms.values()))
    message = rooms.post(room.room_id, "lead", "知会一下")
    with pytest.raises(HubError):
        rooms.make_mention(message, "w1")

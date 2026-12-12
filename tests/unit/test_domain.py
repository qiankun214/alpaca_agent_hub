"""领域模型的黑盒契约测试，依据 docs/spec.md 与 README 的约定编写。"""

from __future__ import annotations

from datetime import timedelta

import pytest

from agent_hub.domain import AgentSpec, AgentState, Mention, MentionStatus, Message, MessageKind, utc_now


def test_broadcast_when_no_recipients() -> None:
    message = Message(seq=1, room="r1", sender="lead", text="大家好")
    assert message.is_broadcast is True


def test_directed_message_is_not_broadcast() -> None:
    message = Message(seq=1, room="r1", sender="lead", text="给你", recipients=("w1",))
    assert message.is_broadcast is False


def test_empty_text_is_rejected() -> None:
    with pytest.raises(ValueError):
        Message(seq=1, room="r1", sender="lead", text="   ")


def test_negative_seq_is_rejected() -> None:
    with pytest.raises(ValueError):
        Message(seq=-1, room="r1", sender="lead", text="x")


def test_requires_reply_only_on_request() -> None:
    with pytest.raises(ValueError):
        Message(seq=1, room="r1", sender="lead", text="x", requires_reply=True)

    message = Message(
        seq=1,
        room="r1",
        sender="lead",
        text="x",
        kind=MessageKind.REQUEST,
        requires_reply=True,
    )
    assert message.kind is MessageKind.REQUEST


def test_mention_is_overdue_after_deadline() -> None:
    mention = Mention(
        mention_id="m1",
        room="r1",
        sender="lead",
        target="w1",
        message_seq=0,
        deadline=utc_now() - timedelta(seconds=1),
    )
    assert mention.status is MentionStatus.OPEN
    assert mention.is_overdue() is True


def test_lead_flag_follows_role() -> None:
    assert AgentSpec(name="main", adapter="dsh", command="dsh-acp", role="lead").is_lead is True
    assert AgentSpec(name="w", adapter="claude", command="claude-acp").is_lead is False


def test_agent_state_values_are_stable() -> None:
    assert {state.value for state in AgentState} == {"idle", "running", "queued", "exited"}

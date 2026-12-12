"""投递决策：空闲推送、运行中拉取。

ACP 没有「向运行中的 Agent 注入消息」的原语，因此运行中的 Agent 只能在下一次
调用 MCP 工具时把未读取走（工具结果里附带）。本模块只做决策，不做 IO。
"""

from __future__ import annotations

from enum import StrEnum

from agent_hub.domain import AgentState


class Channel(StrEnum):
    """投递通道。"""

    PUSH = "push"
    PULL = "pull"
    NONE = "none"


def choose(state: AgentState, pending: int) -> Channel:
    """根据忙闲与未读数选择通道。

    - 空闲且有未读：推送（触发一个新轮次）；
    - 运行中：拉取（挂在工具结果上）；
    - 没有未读：什么都不做，避免空轮次回声。
    """
    if pending <= 0:
        return Channel.NONE
    if state is AgentState.RUNNING:
        return Channel.PULL
    if state is AgentState.IDLE:
        return Channel.PUSH
    return Channel.NONE

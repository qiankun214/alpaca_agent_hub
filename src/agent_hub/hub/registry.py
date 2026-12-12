"""Agent 注册表：记录在线 Agent 及其忙闲状态。"""

from __future__ import annotations

from dataclasses import dataclass, field

from agent_hub.domain import AgentSpec, AgentState
from agent_hub.errors import HubError


@dataclass(slots=True)
class AgentRecord:
    """注册表里的一行。"""

    spec: AgentSpec
    state: AgentState = AgentState.IDLE
    session_id: str | None = None


@dataclass(slots=True)
class Registry:
    """内存注册表；持久化落到 store，重启后由 store 回填。"""

    _records: dict[str, AgentRecord] = field(default_factory=dict)

    def add(self, spec: AgentSpec) -> AgentRecord:
        """登记一个 Agent，重名报错。"""
        if spec.name in self._records:
            raise HubError(f"Agent 重名：{spec.name}")
        record = AgentRecord(spec=spec)
        self._records[spec.name] = record
        return record

    def get(self, name: str) -> AgentRecord:
        """按名字取记录。"""
        try:
            return self._records[name]
        except KeyError:
            raise HubError(f"未登记的 Agent：{name}") from None

    def set_state(self, name: str, state: AgentState) -> None:
        """更新忙闲状态，投递模块据此选择推送或拉取。"""
        self.get(name).state = state

    def all(self) -> tuple[AgentRecord, ...]:
        """快照，避免调用方改动内部字典。"""
        return tuple(self._records.values())

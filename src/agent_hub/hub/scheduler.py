"""单会话串行调度：一个 Agent 同时只跑一个轮次，其余排队。

ACP 会话不允许并发 prompt，hub 在应用层守住这条约束，超时与重试也在这里处理。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field


@dataclass(slots=True)
class AgentQueue:
    """每个 Agent 一条队列 + 一个锁。"""

    name: str
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _pending: int = 0

    @property
    def pending(self) -> int:
        """排队中的任务数。"""
        return self._pending

    async def run(self, coro_factory):  # type: ignore[no-untyped-def]
        """串行执行一个协程工厂，等待期间计数加一。"""
        self._pending += 1
        try:
            async with self._lock:
                return await coro_factory()
        finally:
            self._pending -= 1

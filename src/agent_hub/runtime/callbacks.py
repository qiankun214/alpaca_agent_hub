"""适配器回调与对调度核心回调的线程安全调用入口。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from agent_hub.observability import get_logger

CALLBACK_NAMES: tuple[str, ...] = (
    "on_round_finished",
    "on_worker_idle",
    "on_worker_lost",
    "track_question",
    "on_question_timeout",
)

Callback = Callable[..., None]

_LOG = get_logger("runtime")


@dataclass(frozen=True, slots=True)
class WorkerCallbacks:
    """调度核心注入的五个同步回调；缺省项为空操作。"""

    on_round_finished: Callback | None = None
    on_worker_idle: Callback | None = None
    on_worker_lost: Callback | None = None
    track_question: Callback | None = None
    on_question_timeout: Callback | None = None


def _extract(callbacks: object, name: str) -> Callback | None:
    if callbacks is None:
        return None
    value = callbacks.get(name) if isinstance(callbacks, Mapping) else getattr(callbacks, name, None)
    return value if callable(value) else None


class CallbackHub:
    """保存最新回调集合；``set_callbacks`` 可在运行期替换。"""

    def __init__(self, callbacks: object | None = None, **kwargs: Any) -> None:
        self._callbacks = WorkerCallbacks()
        self.set(callbacks, **kwargs)

    def set(self, callbacks: object | None = None, **kwargs: Any) -> None:
        values: dict[str, Callback | None] = {}
        for name in CALLBACK_NAMES:
            if name in kwargs:
                value = kwargs[name]
                values[name] = value if callable(value) else None
            else:
                values[name] = _extract(callbacks, name)
        self._callbacks = WorkerCallbacks(**values)

    @property
    def callbacks(self) -> WorkerCallbacks:
        return self._callbacks

    def set_callbacks(self, callbacks: object | None = None, **kwargs: Any) -> None:
        """``set_callbacks`` 的同义入口，供装配层直接使用。"""
        self.set(callbacks, **kwargs)

    def _invoke(self, name: str, *args: Any) -> None:
        callback = getattr(self._callbacks, name)
        if callback is None:
            return
        try:
            callback(*args)
        except Exception as exc:
            _LOG.warning("worker 回调 %s 执行失败：%s", name, type(exc).__name__)

    def round_finished(self, outcome: object) -> None:
        self._invoke("on_round_finished", outcome)

    def worker_idle(self, agent_id: str, idle_at: str) -> None:
        self._invoke("on_worker_idle", agent_id, idle_at)

    def worker_lost(self, agent_id: str, reason: str, recoverable: bool) -> None:
        self._invoke("on_worker_lost", agent_id, reason, recoverable)

    def track_question(
        self,
        ask: object,
        task_id: int,
        agent_id: str,
        session_id: str,
        trace_id: str,
    ) -> None:
        self._invoke("track_question", ask, task_id, agent_id, session_id, trace_id)

    def question_timeout(self, question_id: str) -> None:
        self._invoke("on_question_timeout", question_id)

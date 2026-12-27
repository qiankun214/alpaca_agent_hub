"""两个 worker 适配器共享的基类：配置解析、live 表、轮次与丢失处理。

本模块只负责适配器内部公共逻辑，不实现 DSH / Claude 的进程与 SDK 细节。
所有公开方法都在 hub 事件循环线程调用；SDK 线程通过 ``call_soon_threadsafe``
回到这里。
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from typing import Any

from agent_hub.audit import AuditLog
from agent_hub.config import (
    ClaudeOptions,
    DshOptions,
    McpShimConfig,
    WorkerAdapterConfig,
    WorkerRuntimeConfig,
)
from agent_hub.domain import (
    Ack,
    AuditRecord,
    ErrorCode,
    ErrorEnvelope,
    RequestMeta,
    RoundOutcome,
    RuntimeKind,
    SessionHandle,
    StopReason,
    add_seconds_ts,
    utc_now_ts,
)
from agent_hub.errors import WorkerAdapterError
from agent_hub.observability import get_logger

from .callbacks import CallbackHub
from .models import LiveWorker, RoundRecord
from .pending import PendingDecisionLayer
from .util import safe_error_text

_LOG = get_logger("runtime")


class WorkerAdapterBase:
    """DSH / Claude worker 适配器共享的运行时状态与辅助方法。"""

    runtime: RuntimeKind

    def __init__(
        self,
        config: WorkerAdapterConfig,
        audit: AuditLog,
        *,
        pending: PendingDecisionLayer | None = None,
        live: dict[str, LiveWorker] | None = None,
        callbacks: CallbackHub | object | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self.config = config
        self.audit = audit
        if callbacks is None and pending is not None:
            callbacks = pending.callbacks
        self._callbacks = callbacks if isinstance(callbacks, CallbackHub) else CallbackHub(callbacks)
        self.pending = (
            pending
            if pending is not None
            else PendingDecisionLayer(config.permissions, audit, callbacks=self._callbacks)
        )
        self._live: dict[str, LiveWorker] = live if live is not None else {}
        self._loop = loop
        self._started = False
        self._stopped = False

    # ------------------------------------------------------------------
    # 生命周期与回调
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """捕获 hub 事件循环；本方法不启动任何 SDK 进程。"""
        if self._started:
            return
        self._loop = asyncio.get_running_loop()
        self._started = True
        self._stopped = False

    def set_callbacks(self, callbacks: object | None = None, **kwargs: Any) -> None:
        """替换调度核心回调；可在运行期调用。"""
        self._callbacks.set(callbacks, **kwargs)

    def _ensure_loop(self) -> asyncio.AbstractEventLoop | None:
        if self._loop is None:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                return None
        return self._loop

    def _call_on_loop(self, func: Any, *args: Any) -> None:
        """从 SDK 线程把回调排到 hub 事件循环。"""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(func, *args)
        except RuntimeError:
            return

    def _emit(
        self,
        kind: str,
        *,
        actor: str,
        target: str,
        direction: str,
        result: str = "ok",
        task_id: int | None = None,
        trace_id: str | None = None,
        method: str | None = None,
        args: dict[str, object] | None = None,
        duration_ms: int | None = None,
    ) -> None:
        audit_task_id = task_id if isinstance(task_id, int) and not isinstance(task_id, bool) and task_id > 0 else None
        record = AuditRecord(
            ts=utc_now_ts(),
            layer="worker",
            kind=kind,
            actor=actor,
            target=target,
            direction=direction,
            result=result,
            task_id=audit_task_id,
            trace_id=trace_id or None,
            method=method,
            args=args,
            duration_ms=duration_ms,
        )
        try:
            self.audit.emit(record)
        except Exception as exc:
            _LOG.warning("worker 审计投递失败：kind=%s 错误=%s", kind, type(exc).__name__)

    # ------------------------------------------------------------------
    # 配置与参数校验
    # ------------------------------------------------------------------
    def _require_workspace(self, workspace: object) -> str:
        if not isinstance(workspace, str) or not workspace or not Path(workspace).is_absolute():
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "workspace 必须是绝对路径")
        return workspace

    def _resolve_profile(
        self,
        profile: object,
        runtime: RuntimeKind,
        workspace: object,
    ) -> WorkerRuntimeConfig:
        if not isinstance(profile, str) or not profile.strip():
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "profile 必须是非空字符串")
        self._require_workspace(workspace)
        config = self.config.profiles.get(profile)
        if config is None:
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, f"worker profile 未配置：{profile}")
        if config.runtime is not runtime:
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, f"profile {profile} 的运行时类型不匹配")
        if runtime is RuntimeKind.DSH and config.dsh is None:
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, f"profile {profile} 缺少 DSH 运行时配置")
        if runtime is RuntimeKind.CLAUDE and config.claude is None:
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, f"profile {profile} 缺少 Claude 运行时配置")
        return config

    def _resolved_env(self, config: WorkerRuntimeConfig) -> dict[str, str]:
        env = {name: value for name, value in config.env if isinstance(name, str) and isinstance(value, str)}
        missing: list[str] = []
        for name in config.env_refs:
            if env.get(name):
                continue
            fallback = os.environ.get(name)
            if fallback:
                env[name] = fallback
            else:
                missing.append(name)
        if missing:
            raise WorkerAdapterError(ErrorCode.UNAVAILABLE, f"凭据环境变量缺失：{', '.join(missing)}")
        return env

    def _require_shim(self) -> McpShimConfig:
        shim = self.config.mcp_shim
        if not isinstance(shim.socket_path, str) or not shim.socket_path:
            raise WorkerAdapterError(ErrorCode.UNAVAILABLE, "MCP shim socket 路径无效")
        prefix = shim.argv_prefix
        if not prefix or not all(isinstance(item, str) and item for item in prefix):
            raise WorkerAdapterError(ErrorCode.UNAVAILABLE, "MCP shim 启动前缀无效")
        return shim

    @staticmethod
    def _dsh_options(config: WorkerRuntimeConfig) -> DshOptions:
        if config.dsh is None:
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "profile 缺少 DSH 运行时配置")
        return config.dsh

    @staticmethod
    def _claude_options(config: WorkerRuntimeConfig) -> ClaudeOptions:
        if config.claude is None:
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "profile 缺少 Claude 运行时配置")
        return config.claude

    def _shim_args(self, agent_id: str) -> list[str]:
        shim = self._require_shim()
        return [
            *shim.argv_prefix[1:],
            "--socket",
            shim.socket_path,
            "--agent-id",
            agent_id,
            "--role",
            "worker",
        ]

    # ------------------------------------------------------------------
    # live 表与 session handle
    # ------------------------------------------------------------------
    @staticmethod
    def _handle(worker: LiveWorker) -> SessionHandle:
        return SessionHandle(
            session_id=worker.session_id,
            agent_id=worker.agent_id,
            runtime=worker.runtime,  # type: ignore[arg-type]
            workspace=worker.workspace,
        )

    def _require_no_live(self, agent_id: object) -> str:
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "agent_id 必须是非空字符串")
        if agent_id in self._live:
            raise WorkerAdapterError(ErrorCode.CONFLICT, f"worker {agent_id} 已有 live 句柄")
        return agent_id

    def _existing_resume_handle(
        self,
        agent_id: str,
        session_id: str,
        profile: str,
        workspace: str,
        runtime: RuntimeKind,
    ) -> SessionHandle | None:
        existing = self._live.get(agent_id)
        if existing is None:
            return None
        if (
            existing.session_id == session_id
            and existing.workspace == workspace
            and existing.profile == profile
            and existing.runtime is runtime
        ):
            return self._handle(existing)
        raise WorkerAdapterError(ErrorCode.CONFLICT, f"worker {agent_id} 已绑定其它会话或 workspace")

    def _find_live(self, handle: SessionHandle, runtime: RuntimeKind) -> LiveWorker | None:
        if not isinstance(handle, SessionHandle):
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "handle 类型非法")
        if handle.runtime is not runtime:
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "handle 的运行时类型不匹配")
        live = self._live.get(handle.agent_id)
        if live is None:
            return None
        if live.runtime is not runtime or live.session_id != handle.session_id or live.workspace != handle.workspace:
            return None
        return live

    def _require_live(self, handle: SessionHandle, runtime: RuntimeKind) -> LiveWorker:
        live = self._find_live(handle, runtime)
        if live is None:
            raise WorkerAdapterError(ErrorCode.UNAVAILABLE, "worker 没有可用的 live runtime")
        if live.stopping:
            raise WorkerAdapterError(ErrorCode.UNAVAILABLE, "worker 正在停止")
        return live

    def _remove_live(self, worker: LiveWorker) -> None:
        if self._live.get(worker.agent_id) is worker:
            self._live.pop(worker.agent_id, None)

    # ------------------------------------------------------------------
    # 轮次
    # ------------------------------------------------------------------
    def _make_round(
        self,
        worker: LiveWorker,
        task_id: int | None,
        trace_id: str,
        timeout_s: int | None,
    ) -> RoundRecord:
        worker.round_seq += 1
        now = utc_now_ts()
        deadline = add_seconds_ts(
            now,
            timeout_s if timeout_s is not None else self.config.turn_timeout_s,
        )
        round_id = f"r-{task_id if task_id is not None else 0}-{worker.round_seq}-{int(time.time() * 1000)}"
        record = RoundRecord(
            round_id=round_id,
            session_id=worker.session_id,
            trace_id=trace_id,
            submitted_at=now,
            deadline_at=deadline,
            task_id=task_id,
            submitted=False,
            done=threading.Event(),
        )
        worker.round = record
        worker.updated_at = now
        return record

    def _finish_round(
        self,
        worker: LiveWorker,
        stop_reason: StopReason,
        error: ErrorEnvelope | None = None,
        *,
        finished_at: str | None = None,
    ) -> RoundOutcome | None:
        record = worker.round
        if record is None:
            return None
        worker.round = None
        worker.updated_at = utc_now_ts()
        self._on_round_cleared(worker)
        if worker.stopping or self._live.get(worker.agent_id) is not worker:
            return None
        outcome = RoundOutcome(
            agent_id=worker.agent_id,
            task_id=record.task_id if record.task_id is not None else 0,
            stop_reason=stop_reason,
            error=error,
            round_id=record.round_id,
            session_id=worker.session_id,
            trace_id=record.trace_id,
            finished_at=finished_at or utc_now_ts(),
        )
        result = "ok" if error is None else f"error:{error.code.value}"
        self._emit(
            "worker.round",
            actor=worker.agent_id,
            target="hub",
            direction="in",
            result=result,
            task_id=record.task_id,
            trace_id=record.trace_id,
            args={
                "round_id": record.round_id,
                "session_id": worker.session_id,
                "stop_reason": stop_reason.value,
            },
        )
        self._callbacks.round_finished(outcome)
        return outcome

    def _drop_round(self, worker: LiveWorker) -> None:
        if worker.round is not None:
            worker.round = None
            self._on_round_cleared(worker)
            worker.updated_at = utc_now_ts()

    def _emit_worker_idle(self, worker: LiveWorker, idle_at: str | None = None) -> None:
        if worker.stopping or self._live.get(worker.agent_id) is not worker:
            return
        now = idle_at or utc_now_ts()
        self._emit(
            "worker.idle",
            actor=worker.agent_id,
            target="hub",
            direction="in",
            args={"session_id": worker.session_id},
        )
        self._callbacks.worker_idle(worker.agent_id, now)

    def _on_round_cleared(self, worker: LiveWorker) -> None:
        """子类可在轮次清理时清理自己的缓存（如 DSH tool/call 参数）。"""

    # ------------------------------------------------------------------
    # 丢失
    # ------------------------------------------------------------------
    def _handle_lost(self, worker: LiveWorker, reason: str, recoverable: bool) -> None:
        if worker.stopping:
            return
        if self._live.get(worker.agent_id) is not worker:
            return
        self._live.pop(worker.agent_id, None)
        self._drop_round(worker)
        self.pending.close_worker(worker.agent_id, worker.session_id)
        if not recoverable:
            self.pending.clear_allow_always(worker.agent_id, worker.session_id)
        self._emit(
            "worker.lost",
            actor=worker.agent_id,
            target="hub",
            direction="in",
            args={
                "reason": reason,
                "recoverable": recoverable,
                "session_id": worker.session_id,
            },
        )
        self._callbacks.worker_lost(worker.agent_id, reason, recoverable)
        self._on_lost_cleanup(worker, recoverable)

    def _on_lost_cleanup(self, worker: LiveWorker, recoverable: bool) -> None:
        """子类在 worker 丢失后释放 SDK 进程 / 资源。"""

    # ------------------------------------------------------------------
    # 校验辅助
    # ------------------------------------------------------------------
    @staticmethod
    def _validate_prompt_args(text: object, task_id: object, timeout_s: object) -> tuple[str, int | None, int | None]:
        if not isinstance(text, str) or not text.strip():
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "prompt 文本不能为空")
        if task_id is not None and (isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0):
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "task_id 必须是正整数或省略")
        if timeout_s is not None and (isinstance(timeout_s, bool) or not isinstance(timeout_s, int) or timeout_s <= 0):
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "timeout_s 必须是正整数或省略")
        return text, task_id if isinstance(task_id, int) else None, timeout_s if isinstance(timeout_s, int) else None

    @staticmethod
    def _error_ack(code: ErrorCode, message: str) -> Ack:
        return Ack(ok=False, error=ErrorEnvelope(code, message))

    @staticmethod
    def _safe_reason(exc: BaseException, limit: int = 200) -> str:
        return safe_error_text(exc, limit=limit)

    @staticmethod
    def _meta_trace(meta: RequestMeta | None) -> str:
        return meta.trace_id if isinstance(meta, RequestMeta) else ""

"""worker 适配器统一入口。

对调度核心与 MCP 工具面稳定暴露 ``open_worker`` / ``resume_worker`` / ``prompt`` /
``stop_worker`` / ``pending`` / ``resolve``，按 ``RuntimeKind`` 路由到 DSH / Claude
适配器，并让两者共享同一个待决策层与 live 表。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from agent_hub.audit import AuditLog
from agent_hub.config import WorkerAdapterConfig, WorkerRuntimeConfig
from agent_hub.domain import (
    Ack,
    DecisionAnswer,
    ErrorCode,
    PendingPage,
    PromptTicket,
    RequestMeta,
    RuntimeKind,
    SessionHandle,
)
from agent_hub.errors import WorkerAdapterError

from .base import WorkerAdapterBase
from .callbacks import CallbackHub
from .claude import ClaudeWorkerAdapter
from .dsh import DshWorkerAdapter
from .models import LiveWorker
from .pending import PendingDecisionLayer


class WorkerAdapterRouter:
    """按 ``profile.runtime`` 路由 worker 接口；共享待决策层与 live 表。"""

    def __init__(
        self,
        config: WorkerAdapterConfig,
        audit: AuditLog,
        *,
        dsh_factory: Any = None,
        claude_factory: Any = None,
        callbacks: object | None = None,
    ) -> None:
        self.config = config
        self.audit = audit
        self._callbacks = CallbackHub(callbacks)
        self._live: dict[str, LiveWorker] = {}
        self.pending_layer = PendingDecisionLayer(config.permissions, audit, callbacks=self._callbacks)
        self.dsh = DshWorkerAdapter(
            config,
            audit,
            pending=self.pending_layer,
            live=self._live,
            callbacks=self._callbacks,
            dsh_factory=dsh_factory,
        )
        self.claude = ClaudeWorkerAdapter(
            config,
            audit,
            pending=self.pending_layer,
            live=self._live,
            callbacks=self._callbacks,
            claude_factory=claude_factory,
        )
        self.dsh_adapter = self.dsh
        self.claude_adapter = self.claude
        self._started = False
        self._stopped = False
        self._loop: asyncio.AbstractEventLoop | None = None

    # ------------------------------------------------------------------
    # 生命周期与回调
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """捕获事件循环并准备两个适配器；不拉起任何 worker runtime。"""
        if self._started:
            return
        self._loop = asyncio.get_running_loop()
        await self.dsh.start()
        await self.claude.start()
        self._started = True
        self._stopped = False

    async def stop(self) -> None:
        """关闭两个适配器与共享待决策层；不触发调度核心回调。"""
        try:
            await self.dsh.stop()
        finally:
            try:
                await self.claude.stop()
            finally:
                self.pending_layer.close_all()
                self._started = False
                self._stopped = True

    async def _ensure_started(self) -> None:
        if not self._started:
            await self.start()

    def set_callbacks(self, callbacks: object | None = None, **kwargs: Any) -> None:
        """替换调度核心回调；对象 / dataclass / 映射均可，也支持关键字。"""
        self._callbacks.set(callbacks, **kwargs)

    # ------------------------------------------------------------------
    # 路由与配置
    # ------------------------------------------------------------------
    def _profile_config(self, profile: object) -> WorkerRuntimeConfig:
        if not isinstance(profile, str) or not profile.strip():
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "profile 必须是非空字符串")
        config = self.config.profiles.get(profile)
        if config is None:
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, f"worker profile 未配置：{profile}")
        return config

    def _adapter(self, runtime: RuntimeKind) -> WorkerAdapterBase:
        if runtime is RuntimeKind.DSH:
            return self.dsh
        if runtime is RuntimeKind.CLAUDE:
            return self.claude
        raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "未知的运行时类型")

    @staticmethod
    def _require_workspace(workspace: object) -> str:
        if not isinstance(workspace, str) or not workspace or not Path(workspace).is_absolute():
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "workspace 必须是绝对路径")
        return workspace

    @staticmethod
    def _require_agent_id(agent_id: object) -> str:
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "agent_id 必须是非空字符串")
        return agent_id

    # ------------------------------------------------------------------
    # worker 接口
    # ------------------------------------------------------------------
    async def open_worker(
        self,
        agent_id: str,
        profile: str,
        workspace: str,
        meta: RequestMeta,
    ) -> SessionHandle:
        """按 profile 与 workspace 启动一个 worker runtime。"""
        await self._ensure_started()
        self._require_agent_id(agent_id)
        self._require_workspace(workspace)
        config = self._profile_config(profile)
        return await self._adapter(config.runtime).open_worker(agent_id, profile, workspace, meta)

    async def resume_worker(
        self,
        agent_id: str,
        session_id: str,
        profile: str,
        workspace: str,
        meta: RequestMeta,
    ) -> SessionHandle:
        """用同一 ``session_id`` 与 workspace 恢复 worker runtime。"""
        await self._ensure_started()
        self._require_agent_id(agent_id)
        self._require_workspace(workspace)
        if not isinstance(session_id, str) or not session_id.strip():
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "session_id 必须是非空字符串")
        config = self._profile_config(profile)
        existing = self._live.get(agent_id)
        if existing is not None:
            if (
                existing.session_id == session_id
                and existing.workspace == workspace
                and existing.profile == profile
                and existing.runtime is config.runtime
            ):
                return SessionHandle(
                    session_id=existing.session_id,
                    agent_id=existing.agent_id,
                    runtime=config.runtime,
                    workspace=existing.workspace,
                )
            raise WorkerAdapterError(ErrorCode.CONFLICT, f"worker {agent_id} 已绑定其它会话或 workspace")
        return await self._adapter(config.runtime).resume_worker(agent_id, session_id, profile, workspace, meta)

    async def prompt(
        self,
        handle: SessionHandle,
        text: str,
        meta: RequestMeta,
        task_id: int | None = None,
        timeout_s: int | None = None,
    ) -> PromptTicket:
        """为一次任务轮次提交 prompt；提交成功即返回票据。"""
        await self._ensure_started()
        if not isinstance(handle, SessionHandle):
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "handle 类型非法")
        return await self._adapter(handle.runtime).prompt(handle, text, meta, task_id, timeout_s)

    async def stop_worker(self, handle: SessionHandle, reason: str, meta: RequestMeta) -> Ack:
        """结束当前 worker runtime 进程并保留会话；幂等。"""
        await self._ensure_started()
        if not isinstance(handle, SessionHandle):
            return Ack(
                ok=False,
                error=WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "handle 类型非法").envelope,
            )
        return await self._adapter(handle.runtime).stop_worker(handle, reason, meta)

    def pending(self, task_id: int | None = None) -> PendingPage:
        """只读列出开放的权限与原生提问。"""
        return self.pending_layer.pending(task_id)

    async def resolve(self, question_id: str, answer: DecisionAnswer, meta: RequestMeta) -> Ack:
        """把一条 DecisionAnswer 回填给运行时并推进待决策状态。"""
        return await self.pending_layer.resolve(question_id, answer, meta)

    # ------------------------------------------------------------------
    # 内部只读视图（装配层 / 测试可用）
    # ------------------------------------------------------------------
    @property
    def live_workers(self) -> dict[str, LiveWorker]:
        return dict(self._live)

    def live_count(self) -> int:
        return len(self._live)


__all__ = ["WorkerAdapterRouter"]

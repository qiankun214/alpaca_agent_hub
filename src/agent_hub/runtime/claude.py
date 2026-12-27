"""Claude Code worker 适配器。

用 ``claude_agent_sdk.ClaudeSDKClient`` 为每个活跃 worker 启动一个 ``claude``
子进程：

- 每次 open / resume 重建 ``ClaudeAgentOptions``，按会话传 ``mcp_servers``、
  ``can_use_tool``、agent 定义、模型与 profile ``sdk_options``；
- 新会话用 ``session_id=UUID``，恢复用 ``resume=session_id`` 与同一 workspace；
- 权限与 ``AskUserQuestion`` 都经共享待决策层；``AskUserQuestion`` 的回答写进
  ``updated_input.answers``（Claude SDK 0.2.99 的 tool input 形状）；
- 设置 ``CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS=1`` 以接收
  ``system/session_state_changed`` 空闲事件。
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from claude_agent_sdk import (
    AgentDefinition,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    SystemMessage,
)

from agent_hub.audit import AuditLog
from agent_hub.config import ClaudeOptions, WorkerAdapterConfig, WorkerRuntimeConfig
from agent_hub.domain import (
    Ack,
    ErrorCode,
    ErrorEnvelope,
    PermissionAsk,
    PermissionDecision,
    PromptTicket,
    QuestionAnswer,
    QuestionAsk,
    QuestionItem,
    QuestionOption,
    RequestMeta,
    RuntimeKind,
    SessionHandle,
    StopReason,
    utc_after_seconds,
    utc_now_ts,
)
from agent_hub.errors import WorkerAdapterError

from .base import WorkerAdapterBase
from .models import LiveWorker, PendingResolution
from .pending import PERMISSION_OPTIONS, PendingDecisionLayer
from .util import (
    extract_command,
    extract_paths,
    hash_text,
    safe_error_text,
    sanitize_text,
    text_len,
    truncate_utf8,
)

_MAX_QUESTION_TEXT_BYTES = 2048
_MAX_QUESTION_DETAIL_BYTES = 4096
_MAX_QUESTIONS_JSON_BYTES = 16 * 1024
_VALID_PROFILE_PERMISSION_MODES = frozenset({"default", "acceptEdits", "plan", "dontAsk"})
_PROTECTED_OPTIONS = frozenset(
    {
        "cwd",
        "mcp_servers",
        "can_use_tool",
        "resume",
        "session_id",
        "continue_conversation",
        "fork_session",
        "agents",
        "env",
        "permission_prompt_tool_name",
    }
)
_AGENT_DEFINITION_FIELDS = {
    "description": "description",
    "prompt": "prompt",
    "tools": "tools",
    "disallowed_tools": "disallowedTools",
    "disallowedTools": "disallowedTools",
    "model": "model",
    "skills": "skills",
    "memory": "memory",
    "mcp_servers": "mcpServers",
    "mcpServers": "mcpServers",
    "initial_prompt": "initialPrompt",
    "initialPrompt": "initialPrompt",
    "max_turns": "maxTurns",
    "maxTurns": "maxTurns",
    "background": "background",
    "effort": "effort",
    "permission_mode": "permissionMode",
    "permissionMode": "permissionMode",
}


def _default_claude_factory(options: ClaudeAgentOptions) -> ClaudeSDKClient:
    return ClaudeSDKClient(options)


def _field(value: object, *names: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        for name in names:
            if name in value:
                return value[name]
        return default
    for name in names:
        if hasattr(value, name):
            return getattr(value, name)
    return default


@dataclass(slots=True)
class _ClaudeState:
    client: object
    options: object
    reader_task: asyncio.Task[None] | None = None


class ClaudeWorkerAdapter(WorkerAdapterBase):
    """Claude Code 运行时适配器。

    ``claude_factory`` 签名为 ``f(options: ClaudeAgentOptions) -> client``，默认构造
    ``ClaudeSDKClient(options)``；connect / disconnect 由适配器调用。
    """

    runtime = RuntimeKind.CLAUDE

    def __init__(
        self,
        config: WorkerAdapterConfig,
        audit: AuditLog,
        *,
        pending: PendingDecisionLayer | None = None,
        live: dict[str, LiveWorker] | None = None,
        callbacks: object | None = None,
        claude_factory: Any = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        super().__init__(config, audit, pending=pending, live=live, callbacks=callbacks, loop=loop)
        self._claude_factory = claude_factory if claude_factory is not None else _default_claude_factory
        self._states: dict[str, _ClaudeState] = {}

    # ------------------------------------------------------------------
    # open / resume
    # ------------------------------------------------------------------
    async def open_worker(
        self,
        agent_id: str,
        profile: str,
        workspace: str,
        meta: RequestMeta,
    ) -> SessionHandle:
        """启动一个新的 Claude worker 子进程。"""
        started = time.monotonic()
        try:
            config = self._resolve_profile(profile, RuntimeKind.CLAUDE, workspace)
            claude = self._claude_options(config)
            self._require_shim()
            agent = self._require_no_live(agent_id)
            env = self._resolved_env(config)
            self._ensure_loop()
            worker = LiveWorker(
                agent_id=agent,
                session_id=str(uuid.uuid4()),
                runtime=RuntimeKind.CLAUDE,
                profile=profile,
                workspace=workspace,
                handle=None,
                updated_at=utc_now_ts(),
            )
            await self._launch(
                worker,
                config,
                claude,
                env,
                resume=False,
                timeout_s=self.config.start_timeout_s,
            )
            handle = self._handle(worker)
            self._emit(
                "worker.open",
                actor="hub",
                target=agent,
                direction="out",
                method="initialize",
                trace_id=meta.trace_id,
                duration_ms=int((time.monotonic() - started) * 1000),
                args={"profile": profile, "session_id": worker.session_id, "workspace": workspace},
            )
            return handle
        except WorkerAdapterError as exc:
            self._emit(
                "worker.open",
                actor="hub",
                target=agent_id if isinstance(agent_id, str) else "",
                direction="out",
                method="initialize",
                result=f"error:{exc.code.value}",
                trace_id=meta.trace_id if isinstance(meta, RequestMeta) else None,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        except Exception as exc:
            self._emit(
                "worker.open",
                actor="hub",
                target=agent_id if isinstance(agent_id, str) else "",
                direction="out",
                method="initialize",
                result="error:internal",
                trace_id=meta.trace_id if isinstance(meta, RequestMeta) else None,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            raise WorkerAdapterError(
                ErrorCode.INTERNAL,
                f"Claude worker 启动异常：{safe_error_text(exc)}",
            ) from exc

    async def resume_worker(
        self,
        agent_id: str,
        session_id: str,
        profile: str,
        workspace: str,
        meta: RequestMeta,
    ) -> SessionHandle:
        """用同一 ``session_id`` 与 workspace 恢复 Claude worker 子进程。"""
        started = time.monotonic()
        try:
            if not isinstance(session_id, str) or not session_id.strip():
                raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "session_id 必须是非空字符串")
            config = self._resolve_profile(profile, RuntimeKind.CLAUDE, workspace)
            claude = self._claude_options(config)
            self._require_shim()
            if not isinstance(agent_id, str) or not agent_id.strip():
                raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "agent_id 必须是非空字符串")
            existing = self._existing_resume_handle(
                agent_id,
                session_id,
                profile,
                workspace,
                RuntimeKind.CLAUDE,
            )
            if existing is not None:
                self._emit(
                    "worker.resume",
                    actor="hub",
                    target=agent_id,
                    direction="out",
                    method="resume",
                    trace_id=meta.trace_id,
                    args={"profile": profile, "session_id": session_id, "existing": True},
                )
                return existing
            env = self._resolved_env(config)
            self._ensure_loop()
            worker = LiveWorker(
                agent_id=agent_id,
                session_id=session_id,
                runtime=RuntimeKind.CLAUDE,
                profile=profile,
                workspace=workspace,
                handle=None,
                updated_at=utc_now_ts(),
            )
            await self._launch(
                worker,
                config,
                claude,
                env,
                resume=True,
                timeout_s=self.config.resume_timeout_s,
            )
            handle = self._handle(worker)
            self._emit(
                "worker.resume",
                actor="hub",
                target=agent_id,
                direction="out",
                method="resume",
                trace_id=meta.trace_id,
                duration_ms=int((time.monotonic() - started) * 1000),
                args={"profile": profile, "session_id": session_id, "existing": False},
            )
            return handle
        except WorkerAdapterError as exc:
            if exc.code is ErrorCode.UNAVAILABLE and isinstance(agent_id, str) and isinstance(session_id, str):
                self.pending.clear_allow_always(agent_id, session_id)
            self._emit(
                "worker.resume",
                actor="hub",
                target=agent_id if isinstance(agent_id, str) else "",
                direction="out",
                method="resume",
                result=f"error:{exc.code.value}",
                trace_id=meta.trace_id if isinstance(meta, RequestMeta) else None,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        except Exception as exc:
            self._emit(
                "worker.resume",
                actor="hub",
                target=agent_id if isinstance(agent_id, str) else "",
                direction="out",
                method="resume",
                result="error:internal",
                trace_id=meta.trace_id if isinstance(meta, RequestMeta) else None,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            raise WorkerAdapterError(
                ErrorCode.INTERNAL,
                f"Claude worker 恢复异常：{safe_error_text(exc)}",
            ) from exc

    async def _launch(
        self,
        worker: LiveWorker,
        config: WorkerRuntimeConfig,
        claude: ClaudeOptions,
        env: dict[str, str],
        *,
        resume: bool,
        timeout_s: int,
    ) -> _ClaudeState:
        options = self._build_options(worker, config, claude, env, resume=resume)
        client: object | None = None
        state: _ClaudeState | None = None
        try:
            client = self._claude_factory(options)
            await asyncio.wait_for(client.connect(), timeout=timeout_s)
            state = _ClaudeState(client=client, options=options)
            worker.handle = client
            worker.updated_at = utc_now_ts()
            self._states[worker.agent_id] = state
            self._live[worker.agent_id] = worker
            try:
                state.reader_task = asyncio.create_task(self._read_messages(worker, state))
            except Exception:
                self._states.pop(worker.agent_id, None)
                self._live.pop(worker.agent_id, None)
                raise
            self._emit(
                "worker.process_start",
                actor="hub",
                target=worker.agent_id,
                direction="out",
                args={
                    "profile": worker.profile,
                    "session_id": worker.session_id,
                    "runtime": "claude",
                    "resumed": resume,
                },
            )
            return state
        except BaseException as exc:
            self._states.pop(worker.agent_id, None)
            self._live.pop(worker.agent_id, None)
            worker.handle = None
            if client is not None:
                with contextlib.suppress(BaseException):
                    await client.disconnect()
            if resume and isinstance(worker.agent_id, str) and isinstance(worker.session_id, str):
                self.pending.clear_allow_always(worker.agent_id, worker.session_id)
            if isinstance(exc, WorkerAdapterError):
                raise
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise WorkerAdapterError(
                ErrorCode.UNAVAILABLE,
                f"Claude runtime 启动/恢复失败：{safe_error_text(exc)}",
            ) from exc

    # ------------------------------------------------------------------
    # ClaudeAgentOptions 组装
    # ------------------------------------------------------------------
    def _build_options(
        self,
        worker: LiveWorker,
        config: WorkerRuntimeConfig,
        claude: ClaudeOptions,
        env: dict[str, str],
        *,
        resume: bool,
    ) -> ClaudeAgentOptions:
        sdk_options = self._sdk_options(claude)
        merged_env: dict[str, str] = {}
        raw_env = sdk_options.get("env")
        if raw_env is not None:
            if not isinstance(raw_env, Mapping):
                raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "claude.sdk_options.env 必须是映射")
            merged_env.update({str(key): str(value) for key, value in raw_env.items()})
        merged_env.update(env)
        merged_env["CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS"] = "1"
        shim = self._require_shim()
        mcp_config: dict[str, object] = {
            "type": "stdio",
            "command": shim.argv_prefix[0],
            "args": self._shim_args(worker.agent_id),
            "env": {},
        }
        kwargs: dict[str, object] = {
            "cwd": worker.workspace,
            "env": merged_env,
            "mcp_servers": {"alpaca_agent_hub": mcp_config},
            "can_use_tool": self._make_can_use_tool(worker),
        }
        if isinstance(claude.model, str) and claude.model.strip():
            kwargs["model"] = claude.model
        if claude.tools:
            kwargs["tools"] = list(claude.tools)
        agents = self._build_agents(worker, claude)
        if agents is not None:
            kwargs["agents"] = agents
        mode = self._profile_permission_mode(claude)
        if mode is not None:
            kwargs["permission_mode"] = mode
        valid_fields = {field.name for field in dataclasses.fields(ClaudeAgentOptions)}
        for key, value in sdk_options.items():
            if key in _PROTECTED_OPTIONS or key == "env" or key not in valid_fields:
                continue
            if key == "permission_mode" and value == "bypassPermissions":
                # hub 的硬性拒绝与四档不能被 bypassPermissions 绕过。
                continue
            kwargs[key] = value
        if resume:
            kwargs["resume"] = worker.session_id
        else:
            kwargs["session_id"] = worker.session_id
        try:
            return ClaudeAgentOptions(**kwargs)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, f"Claude SDK 选项非法：{exc}") from exc

    @staticmethod
    def _sdk_options(claude: ClaudeOptions) -> dict[str, object]:
        if claude.sdk_options is None:
            return {}
        if not isinstance(claude.sdk_options, Mapping):
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "claude.sdk_options 必须是映射")
        return {str(key): value for key, value in claude.sdk_options.items()}

    @staticmethod
    def _profile_permission_mode(claude: ClaudeOptions) -> str | None:
        for label in claude.permissions:
            if label in _VALID_PROFILE_PERMISSION_MODES:
                return label
        return None

    @staticmethod
    def _build_agents(
        worker: LiveWorker,
        claude: ClaudeOptions,
    ) -> dict[str, AgentDefinition] | None:
        definition = claude.agent_definition
        if definition is None:
            return None
        if not isinstance(definition, Mapping):
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "claude.agent_definition 必须是映射")
        name_raw = definition.get("name")
        name = name_raw if isinstance(name_raw, str) and name_raw.strip() else worker.profile
        kwargs: dict[str, object] = {}
        for source_key, value in definition.items():
            target = _AGENT_DEFINITION_FIELDS.get(str(source_key))
            if target is not None:
                kwargs[target] = value
        description = kwargs.get("description", "")
        prompt = kwargs.get("prompt", "")
        if not isinstance(description, str):
            description = str(description)
        if not isinstance(prompt, str):
            prompt = str(prompt)
        kwargs["description"] = description
        kwargs["prompt"] = prompt
        try:
            return {name: AgentDefinition(**kwargs)}  # type: ignore[arg-type]
        except TypeError as exc:
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, f"claude.agent_definition 非法：{exc}") from exc

    def _make_can_use_tool(self, worker: LiveWorker) -> Any:
        async def can_use_tool(
            tool_name: str,
            tool_input: dict[str, Any],
            context: object,
        ) -> PermissionResultAllow | PermissionResultDeny:
            return await self._handle_can_use_tool(worker, tool_name, tool_input, context)

        return can_use_tool

    # ------------------------------------------------------------------
    # prompt / stop
    # ------------------------------------------------------------------
    async def prompt(
        self,
        handle: SessionHandle,
        text: str,
        meta: RequestMeta,
        task_id: int | None = None,
        timeout_s: int | None = None,
    ) -> PromptTicket:
        """提交一轮 prompt，提交成功即返回票据，不等待轮次结束。"""
        live = self._require_live(handle, RuntimeKind.CLAUDE)
        checked_text, checked_task, checked_timeout = self._validate_prompt_args(text, task_id, timeout_s)
        if live.round is not None:
            raise WorkerAdapterError(ErrorCode.CONFLICT, "该 worker 已有在飞轮次")
        state = self._states.get(live.agent_id)
        if state is None:
            raise WorkerAdapterError(ErrorCode.UNAVAILABLE, "worker 没有可用的 Claude runtime")
        record = self._make_round(live, checked_task, meta.trace_id, checked_timeout)
        try:
            await asyncio.wait_for(state.client.query(checked_text), timeout=self.config.prompt_submit_timeout_s)
        except asyncio.CancelledError:
            if live.round is record:
                live.round = None
            raise
        except Exception as exc:
            if live.round is record:
                live.round = None
            self._emit(
                "worker.prompt",
                actor="hub",
                target=live.agent_id,
                direction="in",
                method="query",
                result="error:unavailable",
                task_id=checked_task,
                trace_id=meta.trace_id,
                args={"round_id": record.round_id, "session_id": live.session_id},
            )
            raise WorkerAdapterError(
                ErrorCode.UNAVAILABLE,
                f"Claude runtime 未接受 prompt 提交：{safe_error_text(exc)}",
            ) from exc
        if live.round is record:
            record.submitted = True
        if self._live.get(live.agent_id) is not live:
            raise WorkerAdapterError(ErrorCode.UNAVAILABLE, "worker 在 prompt 提交期间丢失")
        self._emit(
            "worker.prompt",
            actor="hub",
            target=live.agent_id,
            direction="in",
            method="query",
            task_id=checked_task,
            trace_id=meta.trace_id,
            args={
                "round_id": record.round_id,
                "session_id": live.session_id,
                "prompt_sha256": hash_text(checked_text),
                "prompt_bytes": text_len(checked_text),
            },
        )
        return PromptTicket(
            round_id=record.round_id,
            task_id=checked_task,
            session_id=live.session_id,
            started_at=record.submitted_at,
            deadline_at=record.deadline_at,
        )

    async def stop_worker(self, handle: SessionHandle, reason: str, meta: RequestMeta) -> Ack:
        """结束当前 ``claude`` 子进程；有在飞轮次时先尝试 interrupt。"""
        started = time.monotonic()
        try:
            live = self._find_live(handle, RuntimeKind.CLAUDE)
            if live is None:
                self._emit(
                    "worker.stop",
                    actor="hub",
                    target=handle.agent_id if isinstance(handle, SessionHandle) else "",
                    direction="out",
                    method="disconnect",
                    trace_id=meta.trace_id if isinstance(meta, RequestMeta) else None,
                    args={"reason": reason, "already_stopped": True},
                )
                return Ack(ok=True)
            live.stopping = True
            had_round = live.round is not None
            self._drop_round(live)
            self.pending.close_worker(live.agent_id, live.session_id)
            state = self._states.get(live.agent_id)
            if state is None:
                self._remove_live(live)
                return Ack(ok=True)
            if had_round and hasattr(state.client, "interrupt"):
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        state.client.interrupt(),
                        timeout=min(1.0, float(self.config.stop_timeout_s)),
                    )
            failure: str | None = None
            try:
                await asyncio.wait_for(
                    state.client.disconnect(),
                    timeout=self.config.stop_timeout_s,
                )
            except TimeoutError:
                failure = "Claude runtime 停止超时"
            except Exception as exc:
                failure = f"Claude runtime 停止失败：{safe_error_text(exc)}"
            if failure is not None:
                live.stopping = False
                self._emit(
                    "worker.stop",
                    actor="hub",
                    target=live.agent_id,
                    direction="out",
                    method="disconnect",
                    result="error:unavailable",
                    trace_id=meta.trace_id,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    args={"reason": reason, "session_id": live.session_id},
                )
                return self._error_ack(ErrorCode.UNAVAILABLE, failure)
            self._remove_live(live)
            self._states.pop(live.agent_id, None)
            self._cancel_reader(state)
            self._emit(
                "worker.stop",
                actor="hub",
                target=live.agent_id,
                direction="out",
                method="disconnect",
                trace_id=meta.trace_id,
                duration_ms=int((time.monotonic() - started) * 1000),
                args={"reason": reason, "session_id": live.session_id},
            )
            self._emit(
                "worker.process_exit",
                actor="hub",
                target=live.agent_id,
                direction="out",
                args={"reason": reason, "session_id": live.session_id, "runtime": "claude"},
            )
            return Ack(ok=True)
        except WorkerAdapterError as exc:
            return Ack(ok=False, error=exc.envelope)
        except Exception as exc:
            self._emit(
                "worker.stop",
                actor="hub",
                target=handle.agent_id if isinstance(handle, SessionHandle) else "",
                direction="out",
                method="disconnect",
                result="error:internal",
                trace_id=meta.trace_id if isinstance(meta, RequestMeta) else None,
                args={"reason": reason},
            )
            return self._error_ack(ErrorCode.INTERNAL, f"Claude worker 停止异常：{safe_error_text(exc)}")

    async def stop(self) -> None:
        """适配器关闭：结束所有 Claude 子进程，不触发调度核心回调。"""
        workers = [worker for worker in list(self._live.values()) if worker.runtime is RuntimeKind.CLAUDE]
        for worker in workers:
            worker.stopping = True
            self._remove_live(worker)
            self._drop_round(worker)
            self.pending.close_worker(worker.agent_id, worker.session_id)
            state = self._states.pop(worker.agent_id, None)
            if state is not None:
                self._cancel_reader(state)
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(
                        state.client.disconnect(),
                        timeout=self.config.stop_timeout_s,
                    )
                self._emit(
                    "worker.process_exit",
                    actor="hub",
                    target=worker.agent_id,
                    direction="out",
                    args={"reason": "shutdown", "session_id": worker.session_id, "runtime": "claude"},
                )
        self._started = False
        self._stopped = True

    # ------------------------------------------------------------------
    # SDK 消息读取与事件归一化
    # ------------------------------------------------------------------
    async def _read_messages(self, worker: LiveWorker, state: _ClaudeState) -> None:
        try:
            async for message in state.client.receive_messages():
                if worker.stopping or self._live.get(worker.agent_id) is not worker:
                    return
                self._handle_message(worker, message)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            if not worker.stopping and self._live.get(worker.agent_id) is worker:
                self._handle_lost(worker, f"claude_stream_error:{type(exc).__name__}", True)
            return
        if not worker.stopping and self._live.get(worker.agent_id) is worker:
            self._handle_lost(worker, "claude_stream_closed", True)

    def _handle_message(self, worker: LiveWorker, message: object) -> None:
        class_name = type(message).__name__
        if isinstance(message, ResultMessage) or class_name == "ResultMessage":
            stop_reason, error = _map_claude_result(message)
            self._finish_round(worker, stop_reason, error)
            return
        if isinstance(message, SystemMessage) or class_name == "SystemMessage":
            subtype = getattr(message, "subtype", None)
            if subtype == "session_state_changed":
                data = getattr(message, "data", None)
                state_value = None
                if isinstance(data, Mapping):
                    for key in ("state", "session_state", "status"):
                        if key in data:
                            state_value = data[key]
                            break
                if state_value in (None, "idle"):
                    self._emit(
                        "worker.sdk_event",
                        actor=worker.agent_id,
                        target="hub",
                        direction="in",
                        method="session_state_changed",
                        args={"session_id": worker.session_id, "state": "idle"},
                    )
                    self._emit_worker_idle(worker)
            return

    # ------------------------------------------------------------------
    # 权限与原生提问
    # ------------------------------------------------------------------
    async def _handle_can_use_tool(
        self,
        worker: LiveWorker,
        tool_name: str,
        tool_input: object,
        context: object,
    ) -> PermissionResultAllow | PermissionResultDeny:
        if worker.stopping or self._live.get(worker.agent_id) is not worker:
            return PermissionResultDeny(message="worker unavailable")
        inputs = dict(tool_input) if isinstance(tool_input, Mapping) else {}
        if tool_name == "AskUserQuestion":
            return await self._handle_ask_user_question(worker, inputs)
        record = worker.round
        task_id = record.task_id if record is not None and record.task_id is not None else 0
        trace_id = record.trace_id if record is not None else ""
        extra_paths: list[str] = []
        blocked_path = getattr(context, "blocked_path", None)
        if isinstance(blocked_path, str) and blocked_path:
            extra_paths.append(blocked_path)
        ask = PermissionAsk(
            question_id=self.pending.next_question_id(),
            task_id=task_id,
            agent_id=worker.agent_id,
            tool=tool_name,
            command=extract_command(inputs),
            paths=extract_paths(inputs, extra_paths),
            options=PERMISSION_OPTIONS,
            expires_at=utc_after_seconds(self.config.permissions.timeout_s),
        )
        submission = self.pending.submit_permission(ask, session_id=worker.session_id, trace_id=trace_id)
        if submission.future is None:
            resolution = PendingResolution(decision=submission.decision, source=submission.source)
        else:
            try:
                resolution = await submission.future
            except asyncio.CancelledError:
                self.pending.close_question(ask.question_id)
                resolution = PendingResolution(cancelled=True)
        allowed = (
            resolution.decision
            in (
                PermissionDecision.ALLOW_ONCE,
                PermissionDecision.ALLOW_ALWAYS,
            )
            and not resolution.cancelled
        )
        self._emit(
            "worker.permission",
            actor=worker.agent_id,
            target="hub",
            direction="in",
            method="can_use_tool",
            task_id=task_id or None,
            trace_id=trace_id or None,
            result="ok" if allowed else "denied",
            args={
                "session_id": worker.session_id,
                "question_id": ask.question_id,
                "tier": submission.tier.value,
                "tool": tool_name,
                "has_arguments": bool(inputs),
                "decision": resolution.decision.value if resolution.decision is not None else None,
            },
        )
        if allowed:
            return PermissionResultAllow(updated_input=inputs)
        if resolution.timed_out:
            message = "permission request timed out"
        elif resolution.cancelled:
            message = "worker stopped"
        else:
            message = "permission denied by hub"
        return PermissionResultDeny(message=message, interrupt=False)

    async def _handle_ask_user_question(
        self,
        worker: LiveWorker,
        inputs: dict[str, Any],
    ) -> PermissionResultAllow | PermissionResultDeny:
        raw_questions = inputs.get("questions")
        if not isinstance(raw_questions, Sequence) or isinstance(raw_questions, str):
            return PermissionResultDeny(message="invalid AskUserQuestion input")
        items, truncated = _normalize_claude_questions(raw_questions)
        if not items or _questions_json_size(items) > _MAX_QUESTIONS_JSON_BYTES:
            self._emit(
                "worker.question",
                actor=worker.agent_id,
                target="hub",
                direction="in",
                method="can_use_tool",
                result="denied",
                args={"session_id": worker.session_id, "tool": "AskUserQuestion", "valid": False},
            )
            return PermissionResultDeny(message="invalid AskUserQuestion input")
        record = worker.round
        task_id = record.task_id if record is not None and record.task_id is not None else 0
        trace_id = record.trace_id if record is not None else ""
        ask = QuestionAsk(
            question_id=self.pending.next_question_id(),
            task_id=task_id,
            agent_id=worker.agent_id,
            questions=tuple(items),
            expires_at=utc_after_seconds(self.config.permissions.timeout_s),
        )
        submission = self.pending.submit_question(ask, session_id=worker.session_id, trace_id=trace_id)
        self._emit(
            "worker.question",
            actor=worker.agent_id,
            target="hub",
            direction="in",
            method="can_use_tool",
            task_id=task_id or None,
            trace_id=trace_id or None,
            args={
                "session_id": worker.session_id,
                "question_id": ask.question_id,
                "tool": "AskUserQuestion",
                "question_count": len(items),
                "truncated": truncated,
            },
        )
        if truncated:
            self._emit(
                "worker.question.truncated",
                actor="hub",
                target=worker.agent_id,
                direction="internal",
                args={"question_id": ask.question_id, "question_count": len(items)},
            )
        try:
            resolution = await submission.future
        except asyncio.CancelledError:
            self.pending.close_question(submission.question_id)
            return PermissionResultDeny(message="worker stopped", interrupt=False)
        if resolution.cancelled or resolution.timed_out:
            message = "question timed out" if resolution.timed_out else "worker stopped"
            return PermissionResultDeny(message=message, interrupt=False)
        answers_map: dict[str, str] = {}
        item_by_id = {item.id: (index, item) for index, item in enumerate(items)}
        for answer in resolution.answers:
            found = item_by_id.get(answer.id)
            if found is None:
                continue
            index, item = found
            raw = raw_questions[index] if index < len(raw_questions) else None
            key = raw.get("question") if isinstance(raw, Mapping) else None
            if not isinstance(key, str) or not key:
                key = item.text
            answers_map[key] = _claude_answer_value(item, answer)
        updated = dict(inputs)
        updated["answers"] = answers_map
        return PermissionResultAllow(updated_input=updated)

    # ------------------------------------------------------------------
    # 丢失清理
    # ------------------------------------------------------------------
    def _on_lost_cleanup(self, worker: LiveWorker, recoverable: bool) -> None:
        state = self._states.pop(worker.agent_id, None)
        if state is None:
            return
        current = asyncio.current_task()
        if state.reader_task is not None and state.reader_task is not current:
            state.reader_task.cancel()

        async def _disconnect() -> None:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(
                    state.client.disconnect(),
                    timeout=self.config.stop_timeout_s,
                )
            self._emit(
                "worker.process_exit",
                actor="hub",
                target=worker.agent_id,
                direction="out",
                args={"reason": "lost", "session_id": worker.session_id, "runtime": "claude"},
            )

        loop = self._loop
        if loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.create_task(_disconnect())

    @staticmethod
    def _cancel_reader(state: _ClaudeState) -> None:
        task = state.reader_task
        state.reader_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()


def _map_claude_result(message: object) -> tuple[StopReason, ErrorEnvelope | None]:
    is_error = bool(getattr(message, "is_error", False))
    subtype = getattr(message, "subtype", "") or ""
    if is_error:
        detail = getattr(message, "result", None)
        if not detail:
            errors = getattr(message, "errors", None)
            if isinstance(errors, Sequence) and not isinstance(errors, str) and errors:
                detail = "; ".join(str(item) for item in errors)
        message_text = safe_error_text(detail or subtype or "claude error")
        status = getattr(message, "api_error_status", None)
        code = ErrorCode.UNAVAILABLE if isinstance(status, int) and status >= 429 else ErrorCode.INTERNAL
        error = ErrorEnvelope(code, message_text or "claude error")
        if subtype == "error_max_turns":
            return StopReason.MAX_TURNS, error
        return StopReason.ERROR, error
    stop = getattr(message, "stop_reason", None) or ""
    if stop == "max_tokens":
        return StopReason.MAX_TOKENS, None
    if stop == "max_turns":
        return StopReason.MAX_TURNS, None
    if stop in ("end_turn", "stop_sequence", "tool_use", ""):
        return StopReason.END_TURN, None
    return StopReason.END_TURN, None


def _normalize_claude_questions(raw_questions: Sequence[object]) -> tuple[list[QuestionItem], bool]:
    items: list[QuestionItem] = []
    truncated = False
    seen_ids: set[str] = set()
    for index, raw in enumerate(raw_questions):
        if not isinstance(raw, Mapping):
            return [], False
        raw_id = raw.get("id")
        question_id = raw_id if isinstance(raw_id, str) and raw_id else f"q{index}"
        if question_id in seen_ids:
            return [], False
        seen_ids.add(question_id)
        text_raw = raw.get("question")
        if not isinstance(text_raw, str) or not text_raw.strip():
            return [], False
        text_clean, cut = truncate_utf8(sanitize_text(text_raw), _MAX_QUESTION_TEXT_BYTES)
        truncated = truncated or cut
        detail_raw = raw.get("detail")
        detail: str | None = None
        if isinstance(detail_raw, str) and detail_raw.strip():
            detail, cut = truncate_utf8(sanitize_text(detail_raw), _MAX_QUESTION_DETAIL_BYTES)
            truncated = truncated or cut
        header_raw = raw.get("header")
        header = sanitize_text(header_raw) if isinstance(header_raw, str) and header_raw.strip() else None
        options: list[QuestionOption] = []
        raw_options = raw.get("options")
        if isinstance(raw_options, Sequence) and not isinstance(raw_options, str):
            for raw_option in raw_options:
                if not isinstance(raw_option, Mapping):
                    continue
                label = raw_option.get("label")
                if not isinstance(label, str) or not label.strip():
                    continue
                description = raw_option.get("description")
                preview = raw_option.get("preview")
                options.append(
                    QuestionOption(
                        label=sanitize_text(label),
                        description=(
                            sanitize_text(description) if isinstance(description, str) and description.strip() else None
                        ),
                        preview=sanitize_text(preview) if isinstance(preview, str) and preview.strip() else None,
                    )
                )
        multi = bool(raw.get("multiSelect") or raw.get("multi_select") or False)
        items.append(
            QuestionItem(
                id=question_id,
                text=text_clean,
                header=header,
                options=tuple(options),
                multi_select=multi,
                detail=detail,
            )
        )
    return items, truncated


def _claude_answer_value(item: QuestionItem, answer: QuestionAnswer) -> str:
    selected = list(answer.selected)
    custom = answer.custom
    if item.multi_select:
        parts = list(selected)
        if custom:
            parts.append(custom)
        return ", ".join(parts)
    if custom:
        return custom
    return selected[0] if selected else ""


def _questions_json_size(items: Sequence[QuestionItem]) -> int:
    payload = [
        {
            "id": item.id,
            "text": item.text,
            "header": item.header,
            "options": [
                {"label": option.label, "description": option.description, "preview": option.preview}
                for option in item.options
            ],
            "multi_select": item.multi_select,
            "detail": item.detail,
        }
        for item in items
    ]
    return text_len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


__all__ = ["ClaudeWorkerAdapter"]

"""DSH worker 适配器。

用 ``deepseek_harness.DeepSeekHarness`` 为每个活跃 worker 启动一个 DSH runtime：

- 每次 open / resume 重新生成 per-launch patch（profile preset、模型 / 权限、
  hub MCP shim），并用 SDK 的 ``profile`` / ``patches`` / ``session/resume``；
- 同步 SDK 调用全部用 ``asyncio.to_thread``，SDK 线程通过
  ``loop.call_soon_threadsafe`` 把事件投回 hub 事件循环；
- ``approval/request`` 与 ``tool/call`` 按 ``callId`` 关联，``user-question/ask``
  经共享待决策层归一化。

SDK 版本：deepseek-harness-sdk 0.3.0rc2。字段按 ``.venv`` 源码与 DSH 文档：
``DeepSeekHarnessConfig`` 用 ``profile`` 选择 DSH profile（本适配器的
``DshOptions.preset`` 在不是已知 agent preset 时按 DSH profile 处理；已知 agent
preset 则使用 ``sdk-preset`` profile 并在 patch 中设置
``agent-preset-registry.config.default``）；DSH patch 是 YAML 行列表，按 row id
覆盖整份 config，这里不依赖 PyYAML，直接生成可读 YAML 字符串。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import inspect
import json
import os
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from deepseek_harness import DeepSeekHarness, DeepSeekHarnessConfig

from agent_hub.audit import AuditLog
from agent_hub.config import DshOptions, McpShimConfig, WorkerAdapterConfig, WorkerRuntimeConfig
from agent_hub.domain import (
    Ack,
    ErrorCode,
    ErrorEnvelope,
    PermissionAsk,
    PermissionDecision,
    PromptTicket,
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
from .models import (
    CallArgumentCacheEntry,
    LiveWorker,
    PendingResolution,
)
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

_AGENT_PRESET_NAMES = frozenset({"standard", "minimal", "ptc", "cordis", "chat"})
_PERMISSION_PRESET_ALIASES = {
    "read-only": "read-only",
    "read_only": "read-only",
    "readonly": "read-only",
    "workspace-write": "workspace-write",
    "workspace_write": "workspace-write",
    "workspaceWrite": "workspace-write",
    "danger-full-access": "danger-full-access",
    "danger_full_access": "danger-full-access",
    "dangerFullAccess": "danger-full-access",
}
_MAX_CALL_ARGS = 256
_MAX_ARGUMENT_BYTES = 256 * 1024
_MAX_QUESTION_TEXT_BYTES = 2048
_MAX_QUESTION_DETAIL_BYTES = 4096
_MAX_QUESTIONS_JSON_BYTES = 16 * 1024


async def _run_sdk(func: object, *args: object) -> object:
    """在线程里执行同步 SDK 调用；兼容返回 awaitable 的假 SDK。"""
    result = await asyncio.to_thread(func, *args)  # type: ignore[arg-type]
    if inspect.isawaitable(result):
        return await result
    return result


def _yaml_scalar(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def _yaml_list(values: Sequence[str]) -> str:
    return json.dumps(list(values), ensure_ascii=False)


def build_dsh_patch_text(
    *,
    agent_id: str,
    workspace: str,
    profile_name: str,
    options: DshOptions,
    shim: McpShimConfig,
    model: str | None,
    provider: str,
    dsh_profile: str,
    enable_agent_preset: bool,
) -> str:
    """生成 DSH per-launch patch 文本；不写文件、不依赖 PyYAML。"""
    lines: list[str] = [
        "# alpaca_agent_hub per-launch patch",
        f"# worker profile: {profile_name}",
        f"# dsh profile: {dsh_profile}",
    ]
    if options.preset:
        lines.append(f"# preset: {options.preset}")
    if options.tools:
        lines.append(f"# tools: {json.dumps(list(options.tools), ensure_ascii=False)}")
    if options.permissions:
        lines.append(f"# permissions: {json.dumps(list(options.permissions), ensure_ascii=False)}")
    args = [
        *shim.argv_prefix[1:],
        "--socket",
        shim.socket_path,
        "--agent-id",
        agent_id,
        "--role",
        "worker",
    ]
    # hub 的四档裁决依赖 approval/request；不能因 DSH 默认 env 把 policy 设为 never。
    lines.extend(
        [
            "- id: approval",
            "  config:",
            '    policy: "ask"',
        ]
    )
    if options.permissions:
        selected = "workspace-write"
        for label in options.permissions:
            mapped = _PERMISSION_PRESET_ALIASES.get(label)
            if mapped is not None:
                selected = mapped
                break
        lines.extend(
            [
                "- id: permission",
                "  config:",
                "    presets:",
                "      read-only:",
                '        sandbox: "read-only"',
                '        approval: "ask"',
                "      workspace-write:",
                '        sandbox: "workspace-write"',
                '        approval: "ask"',
                "      danger-full-access:",
                '        sandbox: "danger-full-access"',
                '        approval: "ask"',
                f"    defaultPreset: {_yaml_scalar(selected)}",
            ]
        )
    if options.tools:
        lines.extend(
            [
                "- id: tool-registry-native",
                "  config:",
                f"    allow: {_yaml_list(options.tools)}",
            ]
        )
    if model:
        lines.extend(
            [
                "- id: agent-default-model",
                "  config:",
                f"    provider: {_yaml_scalar(provider)}",
                f"    model: {_yaml_scalar(model)}",
            ]
        )
    if options.preset:
        lines.append("- id: agent-preset-registry")
        if enable_agent_preset:
            lines.append("  disabled: false")
        lines.extend(["  config:", f"    default: {_yaml_scalar(options.preset)}"])
    # patch 按 row id 替换整份 config；mcp-manager 的 servers 只列 hub shim。
    lines.extend(
        [
            "- id: mcp-manager",
            "  config:",
            "    servers:",
            "      alpaca_agent_hub:",
            '        transport: "stdio"',
            f"        command: {_yaml_scalar(shim.argv_prefix[0])}",
            f"        args: {_yaml_list(args)}",
            f"        cwd: {_yaml_scalar(workspace)}",
            "        env: {}",
            "        enabled: true",
            "        startupTimeoutMs: 30000",
            '        toolLoading: "eager"',
        ]
    )
    return "\n".join(lines) + "\n"


def _write_patch_file(text: str) -> tuple[str, str]:
    directory = tempfile.mkdtemp(prefix="alpaca-agent-hub-dsh-")
    os.chmod(directory, 0o700)
    path = os.path.join(directory, "worker.patch.yml")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(path, 0o600)
    return path, directory


def _remove_patch(patch_path: str | None, patch_dir: str | None) -> None:
    if patch_path:
        with contextlib.suppress(OSError):
            os.unlink(patch_path)
    if patch_dir:
        with contextlib.suppress(OSError):
            os.rmdir(patch_dir)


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


def _parse_arguments(raw: object) -> dict[str, object] | None:
    if isinstance(raw, Mapping):
        data: object = dict(raw)
    elif isinstance(raw, str):
        if len(raw.encode("utf-8", errors="ignore")) > _MAX_ARGUMENT_BYTES:
            return None
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return None
    else:
        return None
    if not isinstance(data, Mapping):
        return None
    return {str(key): value for key, value in data.items()}


@dataclass(slots=True)
class _DshState:
    harness: object
    session: object | None
    client: object | None
    subscription: object | None = None
    reader_thread: threading.Thread | None = None
    request_thread: threading.Thread | None = None
    patch_path: str | None = None
    patch_dir: str | None = None


class DshWorkerAdapter(WorkerAdapterBase):
    """DSH 运行时适配器。

    ``dsh_factory`` 签名为 ``f(cfg: DeepSeekHarnessConfig) -> harness``，默认构造
    ``DeepSeekHarness(cfg)``；单测可用它注入不启动真实进程的假 runtime。
    """

    runtime = RuntimeKind.DSH

    def __init__(
        self,
        config: WorkerAdapterConfig,
        audit: AuditLog,
        *,
        pending: PendingDecisionLayer | None = None,
        live: dict[str, LiveWorker] | None = None,
        callbacks: object | None = None,
        dsh_factory: Any = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        super().__init__(config, audit, pending=pending, live=live, callbacks=callbacks, loop=loop)
        self._dsh_factory = dsh_factory
        self._states: dict[str, _DshState] = {}
        self._call_args: dict[tuple[str, str], CallArgumentCacheEntry] = {}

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
        """启动一个新的 DSH worker runtime。"""
        started = time.monotonic()
        try:
            config = self._resolve_profile(profile, RuntimeKind.DSH, workspace)
            dsh = self._dsh_options(config)
            self._require_shim()
            agent = self._require_no_live(agent_id)
            env = self._resolved_env(config)
            self._ensure_loop()
            worker = LiveWorker(
                agent_id=agent,
                session_id=f"session-{uuid.uuid4().hex}",
                runtime=RuntimeKind.DSH,
                profile=profile,
                workspace=workspace,
                handle=None,
                updated_at=utc_now_ts(),
            )
            await self._launch(
                worker,
                config,
                dsh,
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
                method="session/start",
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
                method="session/start",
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
                method="session/start",
                result="error:internal",
                trace_id=meta.trace_id if isinstance(meta, RequestMeta) else None,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            raise WorkerAdapterError(
                ErrorCode.INTERNAL,
                f"DSH worker 启动异常：{safe_error_text(exc)}",
            ) from exc

    async def resume_worker(
        self,
        agent_id: str,
        session_id: str,
        profile: str,
        workspace: str,
        meta: RequestMeta,
    ) -> SessionHandle:
        """用同一 ``session_id`` 与 workspace 恢复 DSH worker runtime。"""
        started = time.monotonic()
        try:
            if not isinstance(session_id, str) or not session_id.strip():
                raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "session_id 必须是非空字符串")
            config = self._resolve_profile(profile, RuntimeKind.DSH, workspace)
            dsh = self._dsh_options(config)
            self._require_shim()
            if not isinstance(agent_id, str) or not agent_id.strip():
                raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "agent_id 必须是非空字符串")
            existing = self._existing_resume_handle(
                agent_id,
                session_id,
                profile,
                workspace,
                RuntimeKind.DSH,
            )
            if existing is not None:
                self._emit(
                    "worker.resume",
                    actor="hub",
                    target=agent_id,
                    direction="out",
                    method="session/resume",
                    trace_id=meta.trace_id,
                    args={"profile": profile, "session_id": session_id, "existing": True},
                )
                return existing
            env = self._resolved_env(config)
            self._ensure_loop()
            worker = LiveWorker(
                agent_id=agent_id,
                session_id=session_id,
                runtime=RuntimeKind.DSH,
                profile=profile,
                workspace=workspace,
                handle=None,
                updated_at=utc_now_ts(),
            )
            await self._launch(
                worker,
                config,
                dsh,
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
                method="session/resume",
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
                method="session/resume",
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
                method="session/resume",
                result="error:internal",
                trace_id=meta.trace_id if isinstance(meta, RequestMeta) else None,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            raise WorkerAdapterError(
                ErrorCode.INTERNAL,
                f"DSH worker 恢复异常：{safe_error_text(exc)}",
            ) from exc

    async def _launch(
        self,
        worker: LiveWorker,
        config: WorkerRuntimeConfig,
        dsh: DshOptions,
        env: dict[str, str],
        *,
        resume: bool,
        timeout_s: int,
    ) -> _DshState:
        patch_path: str | None = None
        patch_dir: str | None = None
        harness: object | None = None
        state: _DshState | None = None
        try:
            options = self._options_dict(dsh)
            dsh_profile, enable_agent_preset, provider, model = self._profile_plan(dsh, options)
            patch_text = build_dsh_patch_text(
                agent_id=worker.agent_id,
                workspace=worker.workspace,
                profile_name=worker.profile,
                options=dsh,
                shim=self.config.mcp_shim,
                model=model,
                provider=provider,
                dsh_profile=dsh_profile,
                enable_agent_preset=enable_agent_preset,
            )
            patch_path, patch_dir = _write_patch_file(patch_text)
            harness_config = self._build_harness_config(
                worker,
                dsh,
                env,
                options,
                patch_path=patch_path,
                dsh_profile=dsh_profile,
                provider=provider,
                model=model,
                timeout_s=timeout_s,
            )
            factory = self._dsh_factory if self._dsh_factory is not None else DeepSeekHarness
            harness = factory(harness_config)
            await asyncio.wait_for(_run_sdk(harness.start), timeout=timeout_s)
            client = getattr(harness, "client", None)
            subscription = None
            if client is not None and hasattr(client, "subscribe_session_notifications"):
                try:
                    subscription = client.subscribe_session_notifications(worker.session_id)
                except Exception:
                    subscription = None
            if resume:
                session = await asyncio.wait_for(
                    _run_sdk(harness.resume_session, worker.session_id),
                    timeout=timeout_s,
                )
            else:
                session = await asyncio.wait_for(
                    _run_sdk(harness.start_session, worker.session_id),
                    timeout=timeout_s,
                )
            state = _DshState(
                harness=harness,
                session=session,
                client=client,
                subscription=subscription,
                patch_path=patch_path,
                patch_dir=patch_dir,
            )
            worker.handle = harness
            worker.updated_at = utc_now_ts()
            self._states[worker.agent_id] = state
            self._live[worker.agent_id] = worker
            try:
                self._start_threads(worker, state)
            except Exception:
                self._live.pop(worker.agent_id, None)
                self._states.pop(worker.agent_id, None)
                raise
            self._emit(
                "worker.process_start",
                actor="hub",
                target=worker.agent_id,
                direction="out",
                args={
                    "profile": worker.profile,
                    "session_id": worker.session_id,
                    "runtime": "dsh",
                    "resumed": resume,
                },
            )
            return state
        except BaseException as exc:
            self._live.pop(worker.agent_id, None)
            self._states.pop(worker.agent_id, None)
            worker.handle = None
            if state is not None:
                self._close_subscription(state.subscription)
            if harness is not None:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(
                        _run_sdk(harness.close),
                        timeout=self.config.stop_timeout_s,
                    )
            _remove_patch(patch_path, patch_dir)
            if isinstance(exc, WorkerAdapterError):
                raise
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise WorkerAdapterError(
                ErrorCode.UNAVAILABLE,
                f"DSH runtime 启动/恢复失败：{safe_error_text(exc)}",
            ) from exc

    # ------------------------------------------------------------------
    # 启动配置与 patch
    # ------------------------------------------------------------------
    @staticmethod
    def _options_dict(dsh: DshOptions) -> dict[str, object]:
        if dsh.options is None:
            return {}
        if not isinstance(dsh.options, Mapping):
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "dsh.options 必须是映射")
        return {str(key): value for key, value in dsh.options.items()}

    @staticmethod
    def _profile_plan(
        dsh: DshOptions,
        options: Mapping[str, object],
    ) -> tuple[str, bool, str, str | None]:
        preset = dsh.preset if isinstance(dsh.preset, str) and dsh.preset.strip() else None
        explicit_profile = options.get("profile")
        if isinstance(explicit_profile, str) and explicit_profile.strip():
            dsh_profile = explicit_profile.strip()
            enable_agent_preset = dsh_profile == "sdk-preset" and preset is not None
        elif preset in _AGENT_PRESET_NAMES:
            dsh_profile = "sdk-preset"
            enable_agent_preset = True
        elif preset:
            dsh_profile = preset
            enable_agent_preset = False
        else:
            dsh_profile = "sdk"
            enable_agent_preset = False
        provider_raw = options.get("provider")
        provider = provider_raw if isinstance(provider_raw, str) and provider_raw.strip() else "deepseek-official"
        model_raw = options.get("model", dsh.model)
        model = model_raw if isinstance(model_raw, str) and model_raw.strip() else None
        return dsh_profile, enable_agent_preset, provider, model

    @staticmethod
    def _extra_patches(value: object) -> tuple[str, ...]:
        if value is None:
            return ()
        if isinstance(value, str):
            return (value,) if value.strip() else ()
        if isinstance(value, (list, tuple)) and all(isinstance(item, str) and item.strip() for item in value):
            return tuple(value)
        raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, "dsh.options.patches 必须是字符串数组")

    def _build_harness_config(
        self,
        worker: LiveWorker,
        dsh: DshOptions,
        env: dict[str, str],
        options: Mapping[str, object],
        *,
        patch_path: str,
        dsh_profile: str,
        provider: str,
        model: str | None,
        timeout_s: int,
    ) -> DeepSeekHarnessConfig:
        merged_env: dict[str, str] = {}
        raw_env = options.get("env")
        if isinstance(raw_env, Mapping):
            merged_env.update({str(key): str(value) for key, value in raw_env.items()})
        merged_env.update(env)
        dsh_home_raw = options.get("dsh_home")
        dsh_home = (
            dsh_home_raw
            if isinstance(dsh_home_raw, str) and dsh_home_raw.strip()
            else merged_env.get("DSH_HOME") or os.environ.get("DSH_HOME") or str(Path.home() / ".dsh")
        )
        extra_patches = self._extra_patches(options.get("patches"))
        kwargs: dict[str, object] = {
            "provider": provider,
            "cwd": worker.workspace,
            "profile": dsh_profile,
            "patches": (*extra_patches, patch_path),
            "dsh_home": dsh_home,
            "env": merged_env,
            "on_user_question": lambda request, cancelled: self._user_question_sync(worker, request, cancelled),
            "approval_requests": True,
            "initialize_timeout_seconds": float(timeout_s),
        }
        if model is not None:
            kwargs["model"] = model
        for key in (
            "reasoning_effort",
            "max_tokens",
            "runtime_cwd",
            "dsh_bin",
            "request_timeout_seconds",
            "shutdown_timeout_seconds",
            "base_url",
        ):
            if key in options:
                kwargs[key] = options[key]
        if "initialize_timeout_seconds" in options:
            kwargs["initialize_timeout_seconds"] = options["initialize_timeout_seconds"]
        try:
            return DeepSeekHarnessConfig(**kwargs)  # type: ignore[arg-type]
        except TypeError as exc:
            raise WorkerAdapterError(ErrorCode.INVALID_ARGUMENT, f"dsh.options 非法：{exc}") from exc

    def _start_threads(self, worker: LiveWorker, state: _DshState) -> None:
        if state.subscription is not None:
            reader = threading.Thread(
                target=self._notification_loop,
                args=(worker, state),
                name=f"dsh-reader-{worker.agent_id}",
                daemon=True,
            )
            state.reader_thread = reader
            reader.start()
        if state.client is not None and hasattr(state.client, "next_request") and hasattr(state.client, "respond"):
            request_thread = threading.Thread(
                target=self._request_loop,
                args=(worker, state),
                name=f"dsh-requests-{worker.agent_id}",
                daemon=True,
            )
            state.request_thread = request_thread
            request_thread.start()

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
        live = self._require_live(handle, RuntimeKind.DSH)
        checked_text, checked_task, checked_timeout = self._validate_prompt_args(text, task_id, timeout_s)
        if live.round is not None:
            raise WorkerAdapterError(ErrorCode.CONFLICT, "该 worker 已有在飞轮次")
        state = self._states.get(live.agent_id)
        client = state.client if isinstance(state, _DshState) else None
        if client is None or not hasattr(client, "session_prompt"):
            raise WorkerAdapterError(ErrorCode.UNAVAILABLE, "worker 没有可用的 DSH runtime")
        record = self._make_round(live, checked_task, meta.trace_id, checked_timeout)
        self._clear_call_args(live.session_id)
        try:
            await asyncio.wait_for(
                _run_sdk(
                    client.session_prompt,
                    live.session_id,
                    [{"type": "text", "text": checked_text}],
                ),
                timeout=self.config.prompt_submit_timeout_s,
            )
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
                direction="out",
                method="session/prompt",
                result="error:unavailable",
                task_id=checked_task,
                trace_id=meta.trace_id,
                args={"round_id": record.round_id, "session_id": live.session_id},
            )
            raise WorkerAdapterError(
                ErrorCode.UNAVAILABLE,
                f"DSH runtime 未接受 prompt 提交：{safe_error_text(exc)}",
            ) from exc
        if live.round is record:
            record.submitted = True
        if self._live.get(live.agent_id) is not live:
            raise WorkerAdapterError(ErrorCode.UNAVAILABLE, "worker 在 prompt 提交期间丢失")
        self._emit(
            "worker.prompt",
            actor="hub",
            target=live.agent_id,
            direction="out",
            method="session/prompt",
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
        """结束当前 DSH runtime 进程并保留会话；停止成功不触发丢失回调。"""
        started = time.monotonic()
        try:
            live = self._find_live(handle, RuntimeKind.DSH)
            if live is None:
                self._emit(
                    "worker.stop",
                    actor="hub",
                    target=handle.agent_id if isinstance(handle, SessionHandle) else "",
                    direction="out",
                    method="shutdown",
                    trace_id=meta.trace_id if isinstance(meta, RequestMeta) else None,
                    args={"reason": reason, "already_stopped": True},
                )
                return Ack(ok=True)
            live.stopping = True
            self._drop_round(live)
            self._clear_call_args(live.session_id)
            self.pending.close_worker(live.agent_id, live.session_id)
            state = self._states.get(live.agent_id)
            if state is None:
                self._remove_live(live)
                return Ack(ok=True)
            failure: str | None = None
            try:
                await asyncio.wait_for(
                    _run_sdk(state.harness.close),
                    timeout=self.config.stop_timeout_s,
                )
            except TimeoutError:
                failure = "DSH runtime 停止超时"
            except Exception as exc:
                failure = f"DSH runtime 停止失败：{safe_error_text(exc)}"
            if failure is not None:
                live.stopping = False
                self._emit(
                    "worker.stop",
                    actor="hub",
                    target=live.agent_id,
                    direction="out",
                    method="shutdown",
                    result="error:unavailable",
                    trace_id=meta.trace_id,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    args={"reason": reason, "session_id": live.session_id},
                )
                return self._error_ack(ErrorCode.UNAVAILABLE, failure)
            self._remove_live(live)
            self._states.pop(live.agent_id, None)
            self._close_subscription(state.subscription)
            _remove_patch(state.patch_path, state.patch_dir)
            self._emit(
                "worker.stop",
                actor="hub",
                target=live.agent_id,
                direction="out",
                method="shutdown",
                trace_id=meta.trace_id,
                duration_ms=int((time.monotonic() - started) * 1000),
                args={"reason": reason, "session_id": live.session_id},
            )
            self._emit(
                "worker.process_exit",
                actor="hub",
                target=live.agent_id,
                direction="out",
                args={"reason": reason, "session_id": live.session_id, "runtime": "dsh"},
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
                method="shutdown",
                result="error:internal",
                trace_id=meta.trace_id if isinstance(meta, RequestMeta) else None,
                args={"reason": reason},
            )
            return self._error_ack(ErrorCode.INTERNAL, f"DSH worker 停止异常：{safe_error_text(exc)}")

    async def stop(self) -> None:
        """适配器关闭：结束所有 DSH runtime，不触发调度核心回调。"""
        workers = [worker for worker in list(self._live.values()) if worker.runtime is RuntimeKind.DSH]
        for worker in workers:
            worker.stopping = True
            self._remove_live(worker)
            self._drop_round(worker)
            self._clear_call_args(worker.session_id)
            self.pending.close_worker(worker.agent_id, worker.session_id)
            state = self._states.pop(worker.agent_id, None)
            if state is not None:
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(
                        _run_sdk(state.harness.close),
                        timeout=self.config.stop_timeout_s,
                    )
                self._close_subscription(state.subscription)
                _remove_patch(state.patch_path, state.patch_dir)
                self._emit(
                    "worker.process_exit",
                    actor="hub",
                    target=worker.agent_id,
                    direction="out",
                    args={"reason": "shutdown", "session_id": worker.session_id, "runtime": "dsh"},
                )
        self._started = False
        self._stopped = True

    # ------------------------------------------------------------------
    # DSH SDK 线程循环
    # ------------------------------------------------------------------
    def _notification_loop(self, worker: LiveWorker, state: _DshState) -> None:
        subscription = state.subscription
        if subscription is None:
            return
        while True:
            try:
                notification = subscription.next()
            except BaseException as exc:
                if not worker.stopping and self._live.get(worker.agent_id) is worker:
                    reason = f"dsh_stream_closed:{type(exc).__name__}"
                    self._call_on_loop(self._handle_lost, worker, reason, True)
                return
            self._call_on_loop(self._on_dsh_notification, worker, notification)

    def _request_loop(self, worker: LiveWorker, state: _DshState) -> None:
        client = state.client
        if client is None:
            return
        while True:
            try:
                request = client.next_request()
            except BaseException as exc:
                if not worker.stopping and self._live.get(worker.agent_id) is worker:
                    reason = f"dsh_request_closed:{type(exc).__name__}"
                    self._call_on_loop(self._handle_lost, worker, reason, True)
                return
            if request is None:
                return
            method = _field(request, "method")
            if method == "approval/request":
                bridge = threading.Thread(
                    target=self._approval_bridge,
                    args=(worker, state, request),
                    name=f"dsh-approval-{worker.agent_id}",
                    daemon=True,
                )
                bridge.start()
            else:
                request_id = _field(request, "id")
                if request_id is not None and hasattr(client, "respond_error"):
                    with contextlib.suppress(Exception):
                        client.respond_error(request_id, code=-32601, message="unsupported agent_hub request")

    def _approval_bridge(self, worker: LiveWorker, state: _DshState, request: object) -> None:
        loop = self._loop
        request_id = _field(request, "id")
        if request_id is None:
            return
        outcome = "cancelled"
        if loop is not None and not loop.is_closed():
            future = asyncio.run_coroutine_threadsafe(self._handle_approval(worker, request), loop)
            try:
                outcome = future.result(timeout=self.config.permissions.timeout_s + 30)
            except concurrent.futures.TimeoutError:
                future.cancel()
                outcome = "cancelled"
            except Exception:
                outcome = "cancelled"
        with contextlib.suppress(Exception):
            state.client.respond(request_id, {"outcome": outcome})

    # ------------------------------------------------------------------
    # SDK 事件处理（hub 事件循环线程）
    # ------------------------------------------------------------------
    def _on_dsh_notification(self, worker: LiveWorker, notification: object) -> None:
        if worker.stopping or self._live.get(worker.agent_id) is not worker:
            return
        method = _field(notification, "method")
        payload = _field(notification, "payload", default={})
        if not isinstance(payload, Mapping):
            return
        if method == "session.event":
            session_id = payload.get("sessionId")
            if isinstance(session_id, str) and session_id != worker.session_id:
                return
            event = payload.get("event")
            if not isinstance(event, Mapping):
                return
            event_type = event.get("type")
            data = event.get("data")
            data = data if isinstance(data, Mapping) else {}
            if event_type == "tool/call":
                self._remember_tool_call(worker, data)
            elif event_type == "tool/result":
                self._forget_tool_call(worker, data)
            elif event_type == "turn/end":
                reason = data.get("reason")
                reason = reason if isinstance(reason, Mapping) else {}
                stop_reason, error = _map_dsh_turn_reason(reason)
                self._finish_round(worker, stop_reason, error)
        elif method == "session.status":
            session_id = payload.get("sessionId")
            if isinstance(session_id, str) and session_id != worker.session_id:
                return
            if payload.get("status") == "idle":
                self._emit(
                    "worker.sdk_event",
                    actor=worker.agent_id,
                    target="hub",
                    direction="in",
                    method="session.status",
                    args={"session_id": worker.session_id, "status": "idle"},
                )
                self._emit_worker_idle(worker)

    def _remember_tool_call(self, worker: LiveWorker, data: Mapping[str, object]) -> None:
        call_id = data.get("callId")
        if not isinstance(call_id, str) or not call_id:
            return
        name = data.get("name")
        arguments = _parse_arguments(data.get("arguments"))
        if len(self._call_args) >= _MAX_CALL_ARGS:
            oldest_key = min(self._call_args, key=lambda key: self._call_args[key].observed_at)
            self._call_args.pop(oldest_key, None)
        self._call_args[(worker.session_id, call_id)] = CallArgumentCacheEntry(
            session_id=worker.session_id,
            call_id=call_id,
            tool=name if isinstance(name, str) else None,
            arguments=arguments,
            observed_at=utc_now_ts(),
        )
        self._emit(
            "worker.sdk_event",
            actor=worker.agent_id,
            target="hub",
            direction="in",
            method="session.event",
            args={
                "event": "tool/call",
                "call_id": call_id,
                "tool": name if isinstance(name, str) else None,
                "has_arguments": arguments is not None,
            },
        )

    def _forget_tool_call(self, worker: LiveWorker, data: Mapping[str, object]) -> None:
        message = data.get("message")
        if isinstance(message, Mapping):
            call_id = message.get("toolCallId")
            if isinstance(call_id, str):
                self._call_args.pop((worker.session_id, call_id), None)

    def _clear_call_args(self, session_id: str) -> None:
        for key in [key for key in self._call_args if key[0] == session_id]:
            self._call_args.pop(key, None)

    def _on_round_cleared(self, worker: LiveWorker) -> None:
        self._clear_call_args(worker.session_id)

    # ------------------------------------------------------------------
    # 权限与原生提问
    # ------------------------------------------------------------------
    async def _handle_approval(self, worker: LiveWorker, request: object) -> str:
        payload = _field(request, "payload", default={})
        payload = payload if isinstance(payload, Mapping) else {}
        session_id = payload.get("sessionId")
        session_id = session_id if isinstance(session_id, str) and session_id else worker.session_id
        tool = payload.get("toolName")
        tool = tool if isinstance(tool, str) and tool else "unknown"
        call_id = payload.get("callId")
        call_id = call_id if isinstance(call_id, str) and call_id else None
        arguments: dict[str, object] | None = None
        if call_id is not None:
            entry = self._call_args.get((worker.session_id, call_id))
            if entry is None:
                entry = self._call_args.get((session_id, call_id))
            if entry is not None:
                arguments = entry.arguments
        command = extract_command(arguments)
        paths = extract_paths(arguments)
        record = worker.round
        task_id = record.task_id if record is not None and record.task_id is not None else 0
        trace_id = record.trace_id if record is not None else ""
        ask = PermissionAsk(
            question_id=self.pending.next_question_id(),
            task_id=task_id,
            agent_id=worker.agent_id,
            tool=tool,
            command=command,
            paths=paths,
            options=PERMISSION_OPTIONS,
            expires_at=utc_after_seconds(self.config.permissions.timeout_s),
        )
        submission = self.pending.submit_permission(ask, session_id=session_id, trace_id=trace_id)
        if submission.future is None:
            decision = submission.decision
            resolution = PendingResolution(decision=decision, source=submission.source)
        else:
            try:
                resolution = await submission.future
            except asyncio.CancelledError:
                self.pending.close_question(ask.question_id)
                resolution = PendingResolution(cancelled=True)
        outcome = _permission_outcome(resolution)
        self._emit(
            "worker.approval",
            actor=worker.agent_id,
            target="hub",
            direction="in",
            method="approval/request",
            task_id=task_id or None,
            trace_id=trace_id or None,
            result="ok" if outcome == "allowed-once" else "denied",
            args={
                "session_id": session_id,
                "question_id": ask.question_id,
                "tier": submission.tier.value,
                "tool": tool,
                "call_id": call_id,
                "has_arguments": arguments is not None,
                "outcome": outcome,
            },
        )
        return outcome

    def _user_question_sync(self, worker: LiveWorker, request: object, cancelled: threading.Event) -> object:
        loop = self._loop
        if loop is None or loop.is_closed() or worker.stopping:
            return {"cancelled": True}
        future = asyncio.run_coroutine_threadsafe(self._handle_question(worker, request), loop)
        while True:
            try:
                return future.result(timeout=0.1)
            except concurrent.futures.TimeoutError:
                if cancelled.is_set() or worker.stopping or loop.is_closed():
                    future.cancel()
                    return {"cancelled": True}
            except Exception:
                return {"cancelled": True}

    async def _handle_question(self, worker: LiveWorker, request: object) -> object:
        request_id = _field(request, "request_id", "requestId")
        session_id = _field(request, "session_id", "sessionId")
        session_id = session_id if isinstance(session_id, str) and session_id else worker.session_id
        raw_questions = _field(request, "questions", default=[])
        raw_questions = (
            raw_questions if isinstance(raw_questions, Sequence) and not isinstance(raw_questions, str) else []
        )
        items, truncated = _normalize_dsh_questions(raw_questions)
        if not items or _questions_json_size(items) > _MAX_QUESTIONS_JSON_BYTES:
            self._emit(
                "worker.question",
                actor=worker.agent_id,
                target="hub",
                direction="in",
                method="user-question/ask",
                result="denied",
                args={"session_id": session_id, "valid": False},
            )
            return {"cancelled": True}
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
        submission = self.pending.submit_question(ask, session_id=session_id, trace_id=trace_id)
        self._emit(
            "worker.question",
            actor=worker.agent_id,
            target="hub",
            direction="in",
            method="user-question/ask",
            task_id=task_id or None,
            trace_id=trace_id or None,
            args={
                "session_id": session_id,
                "request_id": request_id if isinstance(request_id, str) else None,
                "question_id": ask.question_id,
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
            return {"cancelled": True}
        if resolution.cancelled or resolution.timed_out:
            return {"cancelled": True}
        answers = [
            {
                "id": answer.id,
                "selected": list(answer.selected),
                **({"custom": answer.custom} if answer.custom else {}),
            }
            for answer in resolution.answers
        ]
        return {"answers": answers}

    # ------------------------------------------------------------------
    # 丢失清理与资源释放
    # ------------------------------------------------------------------
    def _on_lost_cleanup(self, worker: LiveWorker, recoverable: bool) -> None:
        state = self._states.pop(worker.agent_id, None)
        self._clear_call_args(worker.session_id)
        if state is None:
            return

        async def _close() -> None:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(
                    _run_sdk(state.harness.close),
                    timeout=self.config.stop_timeout_s,
                )
            self._close_subscription(state.subscription)
            _remove_patch(state.patch_path, state.patch_dir)
            self._emit(
                "worker.process_exit",
                actor="hub",
                target=worker.agent_id,
                direction="out",
                args={"reason": "lost", "session_id": worker.session_id, "runtime": "dsh"},
            )

        loop = self._loop
        if loop is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.create_task(_close())

    @staticmethod
    def _close_subscription(subscription: object | None) -> None:
        if subscription is None:
            return
        close = getattr(subscription, "close", None)
        if callable(close):
            with contextlib.suppress(Exception):
                close()


def _permission_outcome(resolution: PendingResolution) -> str:
    if resolution.cancelled:
        return "cancelled"
    if resolution.decision in (PermissionDecision.ALLOW_ONCE, PermissionDecision.ALLOW_ALWAYS):
        return "allowed-once"
    return "rejected"


def _map_dsh_turn_reason(reason: Mapping[str, object]) -> tuple[StopReason, ErrorEnvelope | None]:
    kind = reason.get("kind")
    if kind == "completed" or kind == "end_turn":
        return StopReason.END_TURN, None
    if kind == "max-tokens" or kind == "max_tokens":
        return StopReason.MAX_TOKENS, None
    if kind == "max_turns":
        return StopReason.MAX_TURNS, None
    if kind in ("aborted", "interrupted", "cancelled"):
        return StopReason.CANCELLED, None
    if kind in ("error", "blocked"):
        detail = reason.get("error")
        message = sanitize_text(str(detail)) if detail is not None else str(kind)
        message = safe_error_text(message, limit=300)
        return StopReason.ERROR, ErrorEnvelope(ErrorCode.INTERNAL, message or "turn error")
    if kind == "forked":
        return StopReason.END_TURN, None
    return StopReason.ERROR, ErrorEnvelope(ErrorCode.INTERNAL, f"未知 turn 结束原因：{kind}")


def _normalize_dsh_questions(raw_questions: Sequence[object]) -> tuple[list[QuestionItem], bool]:
    items: list[QuestionItem] = []
    truncated = False
    seen_ids: set[str] = set()
    for index, raw in enumerate(raw_questions):
        if not isinstance(raw, Mapping):
            return [], False
        question_id = raw.get("id")
        if not isinstance(question_id, str) or not question_id:
            question_id = f"q{index}"
        if question_id in seen_ids:
            return [], False
        seen_ids.add(question_id)
        text_raw = raw.get("question")
        if not isinstance(text_raw, str) or not text_raw.strip():
            return [], False
        text_clean = sanitize_text(text_raw)
        text_clean, cut = truncate_utf8(text_clean, _MAX_QUESTION_TEXT_BYTES)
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


__all__ = ["DshWorkerAdapter", "build_dsh_patch_text"]

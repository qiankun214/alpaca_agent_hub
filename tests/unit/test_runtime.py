"""runtime 包单测：待决策层、DSH / Claude 适配器与路由。

全部使用进程内假 SDK：DSH 用假 ``DeepSeekHarness``，Claude 用假
``ClaudeSDKClient``，不启动真实运行时子进程。
"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from claude_agent_sdk import (
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    SystemMessage,
)

from agent_hub.config import (
    ClaudeOptions,
    DshOptions,
    McpShimConfig,
    PermissionConfig,
    WorkerAdapterConfig,
    WorkerRuntimeConfig,
)
from agent_hub.domain import (
    DecisionAnswer,
    DecisionSource,
    ErrorCode,
    PendingPage,
    PermissionAsk,
    PermissionDecision,
    QuestionAnswer,
    QuestionAsk,
    QuestionItem,
    QuestionOption,
    RequestMeta,
    RuntimeKind,
    StopReason,
    utc_after_seconds,
)
from agent_hub.errors import WorkerAdapterError
from agent_hub.runtime import (
    PERMISSION_OPTIONS,
    ClaudeWorkerAdapter,
    DshWorkerAdapter,
    PendingDecisionLayer,
    PermissionTier,
    WorkerAdapterRouter,
)

# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------


def _meta(actor: str = "hub", trace_id: str = "trace-test") -> RequestMeta:
    return RequestMeta(trace_id=trace_id, actor=actor)


def _read_text(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


async def _wait_until(predicate, *, timeout_s: float = 2.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("条件等待超时")


class CallbacksRecorder:
    """收集调度核心五个回调；也作为 ``callbacks`` 对象直接注入。"""

    def __init__(self) -> None:
        self.rounds: list = []
        self.idles: list[tuple[str, str]] = []
        self.lost: list[tuple[str, str, bool]] = []
        self.questions: list[tuple] = []
        self.timeouts: list[str] = []

    def on_round_finished(self, outcome) -> None:
        self.rounds.append(outcome)

    def on_worker_idle(self, agent_id: str, idle_at: str) -> None:
        self.idles.append((agent_id, idle_at))

    def on_worker_lost(self, agent_id: str, reason: str, recoverable: bool) -> None:
        self.lost.append((agent_id, reason, recoverable))

    def track_question(self, ask, task_id, agent_id, session_id, trace_id) -> None:
        self.questions.append((ask, task_id, agent_id, session_id, trace_id))

    def on_question_timeout(self, question_id: str) -> None:
        self.timeouts.append(question_id)


class _TrackingCallbacks(CallbacksRecorder):
    """在 track_question 回调发生时记录待决策表里是否已有该问题。"""

    def __init__(self) -> None:
        super().__init__()
        self.pending_layer: PendingDecisionLayer | None = None
        self.visible: list[bool] = []

    def track_question(self, ask, task_id, agent_id, session_id, trace_id) -> None:
        if self.pending_layer is not None:
            page = self.pending_layer.pending()
            ids = {
                question.permission.question_id for question in page.questions if question.permission is not None
            } | {question.question.question_id for question in page.questions if question.question is not None}
            self.visible.append(ask.question_id in ids)
        super().track_question(ask, task_id, agent_id, session_id, trace_id)


def _shim(tmp_path) -> McpShimConfig:
    return McpShimConfig(
        socket_path=str(tmp_path / "run" / "mcp.sock"),
        argv_prefix=("alpaca_agent_hub", "mcp", "--stdio"),
    )


def _permission_config(
    *,
    allow_rules: tuple[str, ...] = (),
    deny_rules: tuple[str, ...] = (),
    lead_autonomy: tuple[str, ...] = (),
    timeout_s: int = 5,
    pending_max: int = 8,
    allow_always_max: int = 32,
) -> PermissionConfig:
    return PermissionConfig(
        allow_rules=allow_rules,
        deny_rules=deny_rules,
        lead_autonomy=lead_autonomy,
        timeout_s=timeout_s,
        pending_max=pending_max,
        allow_always_max=allow_always_max,
    )


def _dsh_runtime_config(
    *,
    preset: str = "worker",
    model: str = "deepseek-chat",
    tools: tuple[str, ...] = ("bash", "read"),
    permissions: tuple[str, ...] = ("workspace_write",),
    env_refs: tuple[str, ...] = ("DEEPSEEK_API_KEY",),
    env: tuple[tuple[str, str], ...] = (("DEEPSEEK_API_KEY", "secret-value"),),
) -> WorkerRuntimeConfig:
    return WorkerRuntimeConfig(
        profile="dsh-worker",
        runtime=RuntimeKind.DSH,
        dsh=DshOptions(preset=preset, model=model, tools=tools, permissions=permissions),
        env_refs=env_refs,
        env=env,
    )


def _claude_runtime_config(
    *,
    model: str = "claude-sonnet-4",
    tools: tuple[str, ...] = ("Bash", "Read"),
    permissions: tuple[str, ...] = ("acceptEdits",),
    sdk_options: dict[str, object] | None = None,
    env_refs: tuple[str, ...] = ("ANTHROPIC_API_KEY",),
    env: tuple[tuple[str, str], ...] = (("ANTHROPIC_API_KEY", "sk-test-secret"),),
) -> WorkerRuntimeConfig:
    return WorkerRuntimeConfig(
        profile="claude-worker",
        runtime=RuntimeKind.CLAUDE,
        claude=ClaudeOptions(
            agent_definition={
                "name": "reviewer",
                "description": "review agent",
                "prompt": "review the change",
                "tools": ["Read"],
            },
            model=model,
            tools=tools,
            permissions=permissions,
            sdk_options=sdk_options if sdk_options is not None else {"max_turns": 5},
        ),
        env_refs=env_refs,
        env=env,
    )


def _dsh_config(tmp_path, *, permissions: PermissionConfig | None = None, **kwargs) -> WorkerAdapterConfig:
    return WorkerAdapterConfig(
        profiles={"dsh-worker": _dsh_runtime_config(**kwargs)},
        mcp_shim=_shim(tmp_path),
        permissions=permissions if permissions is not None else _permission_config(),
    )


def _claude_config(tmp_path, *, permissions: PermissionConfig | None = None, **kwargs) -> WorkerAdapterConfig:
    return WorkerAdapterConfig(
        profiles={"claude-worker": _claude_runtime_config(**kwargs)},
        mcp_shim=_shim(tmp_path),
        permissions=permissions if permissions is not None else _permission_config(),
    )


def _mixed_config(tmp_path, *, permissions: PermissionConfig | None = None) -> WorkerAdapterConfig:
    return WorkerAdapterConfig(
        profiles={
            "dsh-worker": _dsh_runtime_config(),
            "claude-worker": _claude_runtime_config(),
        },
        mcp_shim=_shim(tmp_path),
        permissions=permissions if permissions is not None else _permission_config(),
    )


def _permission_ask(
    question_id: str,
    *,
    agent_id: str = "worker-1",
    task_id: int = 1,
    tool: str = "bash",
    command: str | None = "echo hi",
    paths: tuple[str, ...] = (),
    expires_in_s: int = 5,
) -> PermissionAsk:
    return PermissionAsk(
        question_id=question_id,
        task_id=task_id,
        agent_id=agent_id,
        tool=tool,
        command=command,
        paths=paths,
        options=PERMISSION_OPTIONS,
        expires_at=utc_after_seconds(expires_in_s),
    )


def _question_ask(
    question_id: str,
    *,
    agent_id: str = "worker-1",
    task_id: int = 1,
    expires_in_s: int = 5,
) -> QuestionAsk:
    return QuestionAsk(
        question_id=question_id,
        task_id=task_id,
        agent_id=agent_id,
        questions=(
            QuestionItem(
                id="q1",
                text="Choose one",
                header="Choice",
                options=(QuestionOption(label="A"), QuestionOption(label="B")),
                multi_select=False,
            ),
        ),
        expires_at=utc_after_seconds(expires_in_s),
    )


# ---------------------------------------------------------------------------
# PendingDecisionLayer
# ---------------------------------------------------------------------------


async def test_pending_four_tiers_and_hard_deny(audit_log) -> None:
    config = _permission_config(
        allow_rules=("tool:read",),
        deny_rules=("cmd:git push --force",),
        lead_autonomy=("read_paths",),
        timeout_s=5,
        pending_max=4,
    )
    recorder = CallbacksRecorder()
    layer = PendingDecisionLayer(config, audit_log, callbacks=recorder)

    allow = layer.submit_permission(
        _permission_ask("q-read", tool="read", command="echo hi"),
        session_id="sess-1",
        trace_id="trace-1",
    )
    assert allow.tier is PermissionTier.RULE_ALLOW
    assert allow.decision is PermissionDecision.ALLOW_ONCE
    assert allow.future is None

    fixed_deny = layer.submit_permission(
        _permission_ask("q-sudo", command="sudo ls"),
        session_id="sess-1",
        trace_id="trace-1",
    )
    assert fixed_deny.tier is PermissionTier.RULE_DENY
    assert fixed_deny.decision is PermissionDecision.REJECT
    assert fixed_deny.future is None

    configured_deny = layer.submit_permission(
        _permission_ask("q-force", command="git push --force origin main"),
        session_id="sess-1",
        trace_id="trace-1",
    )
    assert configured_deny.tier is PermissionTier.RULE_DENY
    assert configured_deny.decision is PermissionDecision.REJECT

    autonomy = layer.submit_permission(
        _permission_ask("q-cat", command="cat /tmp/x", paths=("/tmp/x",)),
        session_id="sess-1",
        trace_id="trace-1",
    )
    assert autonomy.tier is PermissionTier.LEAD_AUTONOMY
    assert autonomy.future is not None

    user = layer.submit_permission(
        _permission_ask("q-make", command="make"),
        session_id="sess-1",
        trace_id="trace-1",
    )
    assert user.tier is PermissionTier.USER_DECISION
    assert user.future is not None

    assert layer.hard_deny(_permission_ask("q-check", command="rm -rf /")) == "dangerous_command"
    page = layer.pending()
    assert {q.permission.question_id for q in page.questions if q.permission is not None} == {
        "q-cat",
        "q-make",
    }
    layer.close_all()


async def test_pending_track_question_sees_registered_record(audit_log) -> None:
    recorder = _TrackingCallbacks()
    layer = PendingDecisionLayer(_permission_config(), audit_log, callbacks=recorder)
    recorder.pending_layer = layer
    submission = layer.submit_permission(
        _permission_ask("q-visible"),
        session_id="sess-1",
        trace_id="trace-visible",
    )
    assert submission.future is not None
    assert recorder.visible == [True]
    assert len(recorder.questions) == 1
    assert recorder.questions[0][0].question_id == "q-visible"
    layer.close_all()


async def test_pending_allow_always_same_session_and_limit(audit_log) -> None:
    layer = PendingDecisionLayer(
        _permission_config(timeout_s=5, pending_max=4, allow_always_max=1),
        audit_log,
        callbacks=CallbacksRecorder(),
    )
    lead = _meta("lead")

    first = layer.submit_permission(_permission_ask("q-1", command="echo one"), session_id="s1", trace_id="t")
    assert first.future is not None
    ack = await layer.resolve(
        "q-1",
        DecisionAnswer(
            question_id="q-1",
            decision=PermissionDecision.ALLOW_ALWAYS,
            source=DecisionSource.LEAD,
        ),
        lead,
    )
    assert ack.ok
    assert (await first.future).decision is PermissionDecision.ALLOW_ALWAYS

    same_session = layer.submit_permission(
        _permission_ask("q-2", command="echo one"),
        session_id="s1",
        trace_id="t",
    )
    assert same_session.decision is PermissionDecision.ALLOW_ONCE
    assert same_session.future is None

    other_session = layer.submit_permission(
        _permission_ask("q-3", command="echo one"),
        session_id="s2",
        trace_id="t",
    )
    assert other_session.future is not None

    different_command = layer.submit_permission(
        _permission_ask("q-4", command="echo two"),
        session_id="s1",
        trace_id="t",
    )
    assert different_command.future is not None
    ack2 = await layer.resolve(
        "q-4",
        DecisionAnswer(
            question_id="q-4",
            decision=PermissionDecision.ALLOW_ALWAYS,
            source=DecisionSource.LEAD,
        ),
        lead,
    )
    assert ack2.ok
    assert (await different_command.future).decision is PermissionDecision.ALLOW_ALWAYS

    # allow_always_max=1：第二条不记录，后续同类请求仍需升级。
    repeat_second = layer.submit_permission(
        _permission_ask("q-5", command="echo two"),
        session_id="s1",
        trace_id="t",
    )
    assert repeat_second.future is not None

    assert layer.clear_allow_always("worker-1", "s1") == 1
    repeat_first = layer.submit_permission(
        _permission_ask("q-6", command="echo one"),
        session_id="s1",
        trace_id="t",
    )
    assert repeat_first.future is not None
    layer.close_all()


async def test_pending_resolve_validation_and_pending_view(audit_log) -> None:
    recorder = CallbacksRecorder()
    layer = PendingDecisionLayer(_permission_config(timeout_s=5, pending_max=4), audit_log, callbacks=recorder)
    lead = _meta("lead")
    user = _meta("user")

    permission_submission = layer.submit_permission(
        _permission_ask("q-perm", task_id=11, agent_id="worker-a"),
        session_id="sess-a",
        trace_id="trace-a",
    )
    question_submission = layer.submit_question(
        _question_ask("q-quest", task_id=22, agent_id="worker-b"),
        session_id="sess-b",
        trace_id="trace-b",
    )
    assert permission_submission.future is not None

    page = layer.pending()
    assert {q.permission.question_id for q in page.questions if q.permission is not None} == {"q-perm"}
    assert {q.question.question_id for q in page.questions if q.question is not None} == {"q-quest"}
    assert all(0 <= question.remaining_s <= 5 for question in page.questions)
    assert layer.pending(11).questions[0].permission.question_id == "q-perm"
    assert layer.pending(22).questions[0].question.question_id == "q-quest"
    with pytest.raises(WorkerAdapterError) as invalid_task:
        layer.pending(0)
    assert invalid_task.value.code is ErrorCode.INVALID_ARGUMENT

    invalid_source = await layer.resolve(
        "q-perm",
        DecisionAnswer(
            question_id="q-perm",
            decision=PermissionDecision.ALLOW_ONCE,
            source=DecisionSource.RULE,
        ),
        lead,
    )
    assert invalid_source.error is not None and invalid_source.error.code is ErrorCode.INVALID_ARGUMENT

    missing_decision = await layer.resolve(
        "q-perm",
        DecisionAnswer(question_id="q-perm", source=DecisionSource.LEAD),
        lead,
    )
    assert missing_decision.error is not None and missing_decision.error.code is ErrorCode.INVALID_ARGUMENT

    extra_answers = await layer.resolve(
        "q-perm",
        DecisionAnswer(
            question_id="q-perm",
            decision=PermissionDecision.ALLOW_ONCE,
            answers=(QuestionAnswer(id="q1", selected=("A",)),),
            source=DecisionSource.LEAD,
        ),
        lead,
    )
    assert extra_answers.error is not None and extra_answers.error.code is ErrorCode.INVALID_ARGUMENT

    resolved = await layer.resolve(
        "q-perm",
        DecisionAnswer(
            question_id="q-perm",
            decision=PermissionDecision.ALLOW_ONCE,
            source=DecisionSource.LEAD,
        ),
        lead,
    )
    assert resolved.ok
    assert (await permission_submission.future).decision is PermissionDecision.ALLOW_ONCE
    assert layer.pending(11).questions == ()

    repeat = await layer.resolve(
        "q-perm",
        DecisionAnswer(
            question_id="q-perm",
            decision=PermissionDecision.REJECT,
            source=DecisionSource.LEAD,
        ),
        lead,
    )
    assert repeat.error is not None and repeat.error.code is ErrorCode.CONFLICT

    not_found = await layer.resolve(
        "missing",
        DecisionAnswer(
            question_id="missing",
            decision=PermissionDecision.REJECT,
            source=DecisionSource.LEAD,
        ),
        lead,
    )
    assert not_found.error is not None and not_found.error.code is ErrorCode.NOT_FOUND

    mismatch = await layer.resolve(
        "q-quest",
        DecisionAnswer(
            question_id="other",
            answers=(QuestionAnswer(id="q1", selected=("A",)),),
            source=DecisionSource.USER,
        ),
        user,
    )
    assert mismatch.error is not None and mismatch.error.code is ErrorCode.INVALID_ARGUMENT

    missing_answers = await layer.resolve(
        "q-quest",
        DecisionAnswer(question_id="q-quest", source=DecisionSource.USER),
        user,
    )
    assert missing_answers.error is not None and missing_answers.error.code is ErrorCode.INVALID_ARGUMENT

    invalid_label = await layer.resolve(
        "q-quest",
        DecisionAnswer(
            question_id="q-quest",
            answers=(QuestionAnswer(id="q1", selected=("Z",)),),
            source=DecisionSource.USER,
        ),
        user,
    )
    assert invalid_label.error is not None and invalid_label.error.code is ErrorCode.INVALID_ARGUMENT

    duplicate_id = await layer.resolve(
        "q-quest",
        DecisionAnswer(
            question_id="q-quest",
            answers=(
                QuestionAnswer(id="q1", selected=("A",)),
                QuestionAnswer(id="q1", selected=("B",)),
            ),
            source=DecisionSource.USER,
        ),
        user,
    )
    assert duplicate_id.error is not None and duplicate_id.error.code is ErrorCode.INVALID_ARGUMENT

    decision_for_question = await layer.resolve(
        "q-quest",
        DecisionAnswer(
            question_id="q-quest",
            decision=PermissionDecision.ALLOW_ONCE,
            answers=(QuestionAnswer(id="q1", selected=("A",)),),
            source=DecisionSource.USER,
        ),
        user,
    )
    assert decision_for_question.error is not None and decision_for_question.error.code is ErrorCode.INVALID_ARGUMENT

    answered = await layer.resolve(
        "q-quest",
        DecisionAnswer(
            question_id="q-quest",
            answers=(QuestionAnswer(id="q1", selected=("B",)),),
            source=DecisionSource.USER,
        ),
        user,
    )
    assert answered.ok
    question_result = await question_submission.future
    assert question_result.answers[0].id == "q1"
    assert question_result.answers[0].selected == ("B",)
    assert layer.pending().questions == ()
    layer.close_all()


async def test_pending_timeout_and_session_closed(audit_log) -> None:
    recorder = CallbacksRecorder()
    layer = PendingDecisionLayer(_permission_config(timeout_s=5, pending_max=4), audit_log, callbacks=recorder)
    user = _meta("user")

    permission = layer.submit_permission(
        _permission_ask("q-timeout-perm", expires_in_s=0),
        session_id="sess-1",
        trace_id="t",
    )
    question = layer.submit_question(
        _question_ask("q-timeout-question", expires_in_s=0),
        session_id="sess-1",
        trace_id="t",
    )
    await _wait_until(lambda: {"q-timeout-perm", "q-timeout-question"} <= set(recorder.timeouts))
    permission_result = await permission.future
    question_result = await question.future
    assert permission_result.timed_out
    assert permission_result.decision is PermissionDecision.REJECT
    assert permission_result.source is DecisionSource.TIMEOUT
    assert question_result.timed_out and question_result.cancelled
    assert recorder.timeouts.count("q-timeout-perm") == 1
    assert recorder.timeouts.count("q-timeout-question") == 1
    assert layer.pending() == PendingPage()

    after_timeout = await layer.resolve(
        "q-timeout-perm",
        DecisionAnswer(
            question_id="q-timeout-perm",
            decision=PermissionDecision.REJECT,
            source=DecisionSource.LEAD,
        ),
        user,
    )
    assert after_timeout.error is not None and after_timeout.error.code is ErrorCode.CONFLICT

    before = len(recorder.timeouts)
    closed_question = layer.submit_question(
        _question_ask("q-closed-question", expires_in_s=30),
        session_id="sess-1",
        trace_id="t",
    )
    closed_permission = layer.submit_permission(
        _permission_ask("q-closed-perm", expires_in_s=30),
        session_id="sess-1",
        trace_id="t",
    )
    assert layer.close_worker("worker-1", "sess-1") == 2
    assert (await closed_question.future).cancelled
    assert (await closed_permission.future).cancelled
    assert len(recorder.timeouts) == before
    assert layer.pending().questions == ()

    after_close = await layer.resolve(
        "q-closed-question",
        DecisionAnswer(
            question_id="q-closed-question",
            answers=(QuestionAnswer(id="q1", selected=("A",)),),
            source=DecisionSource.USER,
        ),
        user,
    )
    assert after_close.error is not None and after_close.error.code is ErrorCode.CONFLICT
    layer.close_all()


async def test_pending_pending_max_rejects_extra_permission(audit_log) -> None:
    layer = PendingDecisionLayer(
        _permission_config(timeout_s=5, pending_max=1),
        audit_log,
        callbacks=CallbacksRecorder(),
    )
    first = layer.submit_permission(
        _permission_ask("q-1", command="echo one"),
        session_id="sess-1",
        trace_id="t",
    )
    assert first.future is not None
    second = layer.submit_permission(
        _permission_ask("q-2", command="echo two"),
        session_id="sess-1",
        trace_id="t",
    )
    assert second.tier is PermissionTier.RULE_DENY
    assert second.decision is PermissionDecision.REJECT
    assert second.future is None
    layer.close_all()


# ---------------------------------------------------------------------------
# DSH 假 SDK
# ---------------------------------------------------------------------------


class _StreamClosed(Exception):
    pass


class FakeDshSubscription:
    def __init__(self) -> None:
        self._items: queue.Queue = queue.Queue()

    def push(self, item) -> None:
        self._items.put(item)

    def fail(self, exc: BaseException) -> None:
        self._items.put(exc)

    def next(self):
        item = self._items.get()
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        return None


class FakeDshClient:
    def __init__(self) -> None:
        self.subscription = FakeDshSubscription()
        self.requests: queue.Queue = queue.Queue()
        self.prompted: list[tuple[str, list]] = []
        self.responses: list[tuple[object, object]] = []
        self.subscribed_session_id: str | None = None
        self.prompt_error: Exception | None = None

    def subscribe_session_notifications(self, session_id: str):
        self.subscribed_session_id = session_id
        return self.subscription

    def session_prompt(self, session_id: str, blocks: list):
        if self.prompt_error is not None:
            raise self.prompt_error
        self.prompted.append((session_id, blocks))
        return "message-1"

    def next_request(self):
        item = self.requests.get()
        if isinstance(item, BaseException):
            raise item
        return item

    def respond(self, request_id: object, result: object) -> None:
        self.responses.append((request_id, result))

    def respond_error(self, request_id: object, *, code: int, message: str, data=None) -> None:
        self.responses.append((request_id, {"error": {"code": code, "message": message}}))


class FakeDshHarness:
    def __init__(
        self,
        config,
        *,
        fail_start: bool = False,
        fail_resume: bool = False,
    ) -> None:
        self.config = config
        self.client = FakeDshClient()
        self.fail_start = fail_start
        self.fail_resume = fail_resume
        self.started = False
        self.closed = False
        self.close_calls = 0
        self.session_ids: list[str | None] = []
        self.resumed_session_ids: list[str] = []

    def start(self) -> None:
        if self.fail_start:
            raise RuntimeError("start failed")
        self.started = True

    def start_session(self, session_id: str | None = None):
        self.session_ids.append(session_id)
        return SimpleNamespace(id=session_id)

    def resume_session(self, session_id: str):
        if self.fail_resume:
            raise RuntimeError("resume failed")
        self.resumed_session_ids.append(session_id)
        return SimpleNamespace(id=session_id)

    def close(self) -> None:
        self.close_calls += 1
        self.closed = True
        self.client.subscription.fail(_StreamClosed())
        self.client.requests.put(_StreamClosed())


def _dsh_factory(harnesses: list[FakeDshHarness], flags: dict | None = None):
    if flags is None:
        flags = {}

    def factory(config):
        harness = FakeDshHarness(
            config,
            fail_start=bool(flags.get("fail_start", False)),
            fail_resume=bool(flags.get("fail_resume", False)),
        )
        harnesses.append(harness)
        return harness

    return factory


async def test_dsh_open_prompt_round_and_idle_and_stop(tmp_path, audit_log) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    harnesses: list[FakeDshHarness] = []
    recorder = CallbacksRecorder()
    adapter = DshWorkerAdapter(
        _dsh_config(tmp_path),
        audit_log,
        dsh_factory=_dsh_factory(harnesses),
        callbacks=recorder,
    )
    await adapter.start()
    try:
        meta = _meta()
        handle = await adapter.open_worker("w1", "dsh-worker", str(workspace), meta)
        assert handle.runtime is RuntimeKind.DSH
        assert handle.agent_id == "w1"
        assert handle.workspace == str(workspace)
        assert len(harnesses) == 1
        harness = harnesses[0]
        config = harness.config
        assert config.cwd == str(workspace)
        assert config.profile == "worker"
        assert config.model == "deepseek-chat"
        assert config.approval_requests is True
        assert config.on_user_question is not None
        assert config.env["DEEPSEEK_API_KEY"] == "secret-value"
        assert harness.started
        assert harness.client.subscribed_session_id == handle.session_id
        assert harness.session_ids == [handle.session_id]

        patch_path = config.patches[-1]
        patch_text = _read_text(patch_path)
        assert "mcp-manager" in patch_text
        assert "--agent-id" in patch_text and "w1" in patch_text
        assert "--role" in patch_text and "worker" in patch_text
        assert "deepseek-chat" in patch_text
        assert "workspace-write" in patch_text
        assert "secret-value" not in patch_text
        assert "preset: worker" in patch_text

        ticket = await adapter.prompt(handle, "hello runtime", meta, task_id=7)
        assert ticket.session_id == handle.session_id
        assert ticket.task_id == 7
        assert harness.client.prompted
        assert harness.client.prompted[0][1] == [{"type": "text", "text": "hello runtime"}]

        harness.client.subscription.push(
            SimpleNamespace(
                method="session.event",
                payload={
                    "sessionId": handle.session_id,
                    "event": {
                        "type": "turn/end",
                        "data": {"turn": 1, "reason": {"kind": "completed"}},
                    },
                },
            )
        )
        harness.client.subscription.push(
            SimpleNamespace(
                method="session.status",
                payload={"sessionId": handle.session_id, "status": "idle"},
            )
        )
        await _wait_until(lambda: recorder.rounds and recorder.idles)
        outcome = recorder.rounds[0]
        assert outcome.agent_id == "w1"
        assert outcome.task_id == 7
        assert outcome.round_id == ticket.round_id
        assert outcome.stop_reason is StopReason.END_TURN
        assert outcome.error is None
        assert recorder.idles[0][0] == "w1"
        assert len(recorder.rounds) == 1

        ack = await adapter.stop_worker(handle, "hibernate", meta)
        assert ack.ok
        assert harness.closed
        assert adapter._live == {}
        assert await adapter.stop_worker(handle, "hibernate", meta) == ack
    finally:
        await adapter.stop()


async def test_dsh_open_conflict_and_resume_same_or_conflict(tmp_path, audit_log) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    harnesses: list[FakeDshHarness] = []
    adapter = DshWorkerAdapter(
        _dsh_config(tmp_path),
        audit_log,
        dsh_factory=_dsh_factory(harnesses),
    )
    await adapter.start()
    try:
        meta = _meta()
        handle = await adapter.open_worker("w1", "dsh-worker", str(workspace), meta)
        assert len(harnesses) == 1

        with pytest.raises(WorkerAdapterError) as conflict:
            await adapter.open_worker("w1", "dsh-worker", str(workspace), meta)
        assert conflict.value.code is ErrorCode.CONFLICT

        same = await adapter.resume_worker("w1", handle.session_id, "dsh-worker", str(workspace), meta)
        assert same == handle
        assert len(harnesses) == 1

        with pytest.raises(WorkerAdapterError) as different_session:
            await adapter.resume_worker("w1", "another-session", "dsh-worker", str(workspace), meta)
        assert different_session.value.code is ErrorCode.CONFLICT

        with pytest.raises(WorkerAdapterError) as different_workspace:
            await adapter.resume_worker(
                "w1",
                handle.session_id,
                "dsh-worker",
                str(tmp_path / "other"),
                meta,
            )
        assert different_workspace.value.code is ErrorCode.CONFLICT

        assert (await adapter.stop_worker(handle, "hibernate", meta)).ok
        resumed = await adapter.resume_worker("w1", handle.session_id, "dsh-worker", str(workspace), meta)
        assert resumed.session_id == handle.session_id
        assert len(harnesses) == 2
        assert harnesses[-1].resumed_session_ids == [handle.session_id]
        assert (await adapter.stop_worker(resumed, "hibernate", meta)).ok
    finally:
        await adapter.stop()


async def test_dsh_resume_failure_and_allow_always_clear(tmp_path, audit_log) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    harnesses: list[FakeDshHarness] = []
    flags: dict = {}
    adapter = DshWorkerAdapter(
        _dsh_config(tmp_path),
        audit_log,
        dsh_factory=_dsh_factory(harnesses, flags),
        callbacks=CallbacksRecorder(),
    )
    await adapter.start()
    try:
        meta = _meta()
        session_id = "sess-resume-fail"
        ask = _permission_ask("q-allow", agent_id="w1")
        submission = adapter.pending.submit_permission(ask, session_id=session_id, trace_id="t")
        assert submission.future is not None
        ack = await adapter.pending.resolve(
            "q-allow",
            DecisionAnswer(
                question_id="q-allow",
                decision=PermissionDecision.ALLOW_ALWAYS,
                source=DecisionSource.LEAD,
            ),
            _meta("lead"),
        )
        assert ack.ok
        assert adapter.pending._allow_always

        flags["fail_resume"] = True
        with pytest.raises(WorkerAdapterError) as failed:
            await adapter.resume_worker("w1", session_id, "dsh-worker", str(workspace), meta)
        assert failed.value.code is ErrorCode.UNAVAILABLE
        assert adapter._live == {}
        assert not adapter.pending._allow_always
        assert harnesses[-1].closed
    finally:
        await adapter.stop()


async def test_dsh_approval_uses_tool_call_cache_and_allow_always(tmp_path, audit_log) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    harnesses: list[FakeDshHarness] = []
    adapter = DshWorkerAdapter(
        _dsh_config(tmp_path),
        audit_log,
        dsh_factory=_dsh_factory(harnesses),
        callbacks=CallbacksRecorder(),
    )
    await adapter.start()
    try:
        meta = _meta()
        handle = await adapter.open_worker("w1", "dsh-worker", str(workspace), meta)
        harness = harnesses[0]
        await adapter.prompt(handle, "run ls", meta, task_id=7)
        harness.client.subscription.push(
            SimpleNamespace(
                method="session.event",
                payload={
                    "sessionId": handle.session_id,
                    "event": {
                        "type": "tool/call",
                        "data": {
                            "turn": 1,
                            "step": 1,
                            "callId": "call-1",
                            "name": "bash",
                            "arguments": '{"command":"ls -la","file_path":"/tmp/a"}',
                        },
                    },
                },
            )
        )
        await _wait_until(lambda: (handle.session_id, "call-1") in adapter._call_args)

        harness.client.requests.put(
            SimpleNamespace(
                id="request-1",
                method="approval/request",
                payload={
                    "sessionId": handle.session_id,
                    "toolName": "bash",
                    "callId": "call-1",
                },
            )
        )
        await _wait_until(lambda: any(q.permission is not None for q in adapter.pending.pending().questions))
        pending = adapter.pending.pending().questions[0].permission
        assert pending is not None
        assert pending.tool == "bash"
        assert pending.command == "ls -la"
        assert pending.paths == ("/tmp/a",)
        assert pending.task_id == 7
        assert pending.agent_id == "w1"

        ack = await adapter.pending.resolve(
            pending.question_id,
            DecisionAnswer(
                question_id=pending.question_id,
                decision=PermissionDecision.ALLOW_ALWAYS,
                source=DecisionSource.LEAD,
            ),
            meta,
        )
        assert ack.ok
        await _wait_until(lambda: harness.client.responses)
        assert harness.client.responses[-1] == ("request-1", {"outcome": "allowed-once"})

        # 同一 worker 会话、同一规范化请求命中 allow_always，不再登记待决策。
        harness.client.requests.put(
            SimpleNamespace(
                id="request-2",
                method="approval/request",
                payload={
                    "sessionId": handle.session_id,
                    "toolName": "bash",
                    "callId": "call-1",
                },
            )
        )
        await _wait_until(lambda: len(harness.client.responses) >= 2)
        assert harness.client.responses[-1] == ("request-2", {"outcome": "allowed-once"})
        assert adapter.pending.pending().questions == ()

        # 补不到 tool/call 参数时不伪造 command / paths；硬性拒绝仍直接拒绝。
        harness.client.subscription.push(
            SimpleNamespace(
                method="session.event",
                payload={
                    "sessionId": handle.session_id,
                    "event": {
                        "type": "tool/call",
                        "data": {
                            "turn": 1,
                            "step": 1,
                            "callId": "call-2",
                            "name": "bash",
                            "arguments": '{"command":"rm -rf /"}',
                        },
                    },
                },
            )
        )
        await _wait_until(lambda: (handle.session_id, "call-2") in adapter._call_args)
        harness.client.requests.put(
            SimpleNamespace(
                id="request-3",
                method="approval/request",
                payload={
                    "sessionId": handle.session_id,
                    "toolName": "bash",
                    "callId": "call-2",
                },
            )
        )
        await _wait_until(lambda: len(harness.client.responses) >= 3)
        assert harness.client.responses[-1] == ("request-3", {"outcome": "rejected"})
        assert adapter.pending.pending().questions == ()

        harness.client.requests.put(
            SimpleNamespace(
                id="request-4",
                method="approval/request",
                payload={
                    "sessionId": handle.session_id,
                    "toolName": "bash",
                    "callId": "missing-call",
                },
            )
        )
        await _wait_until(lambda: any(q.permission is not None for q in adapter.pending.pending().questions))
        missing = adapter.pending.pending().questions[0].permission
        assert missing is not None
        assert missing.command is None
        assert missing.paths == ()
        rejected = await adapter.pending.resolve(
            missing.question_id,
            DecisionAnswer(
                question_id=missing.question_id,
                decision=PermissionDecision.REJECT,
                source=DecisionSource.LEAD,
            ),
            meta,
        )
        assert rejected.ok
        await _wait_until(lambda: len(harness.client.responses) >= 4)
        assert harness.client.responses[-1] == ("request-4", {"outcome": "rejected"})
        assert (await adapter.stop_worker(handle, "hibernate", meta)).ok
    finally:
        await adapter.stop()


async def test_dsh_native_question_answer_and_invalid_request(tmp_path, audit_log) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    harnesses: list[FakeDshHarness] = []
    adapter = DshWorkerAdapter(
        _dsh_config(tmp_path),
        audit_log,
        dsh_factory=_dsh_factory(harnesses),
        callbacks=CallbacksRecorder(),
    )
    await adapter.start()
    try:
        meta = _meta()
        handle = await adapter.open_worker("w1", "dsh-worker", str(workspace), meta)
        harness = harnesses[0]
        await adapter.prompt(handle, "ask me", meta, task_id=5)
        request = SimpleNamespace(
            request_id="uq-1",
            session_id=handle.session_id,
            questions=[
                {
                    "id": "a1",
                    "question": "Which?",
                    "header": "Pick",
                    "options": [
                        {"label": "A", "description": "option A"},
                        {"label": "B"},
                    ],
                    "multiSelect": False,
                }
            ],
        )
        answer_task = asyncio.create_task(
            asyncio.to_thread(harness.config.on_user_question, request, threading.Event())
        )
        await _wait_until(lambda: any(q.question is not None for q in adapter.pending.pending().questions))
        question = next(q.question for q in adapter.pending.pending().questions if q.question is not None)
        assert question is not None
        item = question.questions[0]
        assert item.id == "a1"
        assert item.text == "Which?"
        assert item.header == "Pick"
        assert item.multi_select is False
        assert [option.label for option in item.options] == ["A", "B"]
        assert item.options[0].description == "option A"

        ack = await adapter.pending.resolve(
            question.question_id,
            DecisionAnswer(
                question_id=question.question_id,
                answers=(QuestionAnswer(id="a1", selected=("A",)),),
                source=DecisionSource.USER,
            ),
            meta,
        )
        assert ack.ok
        result = await asyncio.wait_for(answer_task, timeout=2)
        assert result == {"answers": [{"id": "a1", "selected": ["A"]}]}

        invalid_request = SimpleNamespace(request_id="uq-2", session_id=handle.session_id, questions=[])
        invalid_result = await asyncio.wait_for(
            asyncio.to_thread(harness.config.on_user_question, invalid_request, threading.Event()),
            timeout=2,
        )
        assert invalid_result == {"cancelled": True}
        assert (await adapter.stop_worker(handle, "hibernate", meta)).ok
    finally:
        await adapter.stop()


async def test_dsh_lost_on_stream_close(tmp_path, audit_log) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    harnesses: list[FakeDshHarness] = []
    recorder = CallbacksRecorder()
    adapter = DshWorkerAdapter(
        _dsh_config(tmp_path),
        audit_log,
        dsh_factory=_dsh_factory(harnesses),
        callbacks=recorder,
    )
    await adapter.start()
    try:
        meta = _meta()
        handle = await adapter.open_worker("w1", "dsh-worker", str(workspace), meta)
        harness = harnesses[0]
        await adapter.prompt(handle, "will be lost", meta, task_id=9)
        harness.client.subscription.fail(_StreamClosed())
        await _wait_until(lambda: recorder.lost)
        assert recorder.rounds == []
        assert recorder.lost[0][0] == "w1"
        assert recorder.lost[0][2] is True
        assert adapter._live == {}
        await _wait_until(lambda: harness.closed)
        assert (await adapter.stop_worker(handle, "lost", meta)).ok
    finally:
        await adapter.stop()


async def test_dsh_open_failures(tmp_path, audit_log) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    harnesses: list[FakeDshHarness] = []
    flags: dict = {"fail_start": True}
    adapter = DshWorkerAdapter(
        _dsh_config(tmp_path),
        audit_log,
        dsh_factory=_dsh_factory(harnesses, flags),
    )
    await adapter.start()
    try:
        meta = _meta()
        with pytest.raises(WorkerAdapterError) as start_failed:
            await adapter.open_worker("w1", "dsh-worker", str(workspace), meta)
        assert start_failed.value.code is ErrorCode.UNAVAILABLE
        assert adapter._live == {}
        assert harnesses[-1].closed

        with pytest.raises(WorkerAdapterError) as bad_profile:
            await adapter.open_worker("w1", "missing", str(workspace), meta)
        assert bad_profile.value.code is ErrorCode.INVALID_ARGUMENT

        with pytest.raises(WorkerAdapterError) as relative_workspace:
            await adapter.open_worker("w1", "dsh-worker", "relative/ws", meta)
        assert relative_workspace.value.code is ErrorCode.INVALID_ARGUMENT

        missing_env = DshWorkerAdapter(
            _dsh_config(
                tmp_path,
                env_refs=("MISSING_DSH_TOKEN",),
                env=(),
            ),
            audit_log,
            dsh_factory=_dsh_factory([]),
        )
        with pytest.raises(WorkerAdapterError) as env_failed:
            await missing_env.open_worker("w2", "dsh-worker", str(workspace), meta)
        assert env_failed.value.code is ErrorCode.UNAVAILABLE
        assert missing_env._live == {}
    finally:
        await adapter.stop()


# ---------------------------------------------------------------------------
# Claude 假 SDK
# ---------------------------------------------------------------------------


class FakeClaudeClient:
    def __init__(self, options, *, fail_connect: bool = False) -> None:
        self.options = options
        self._messages: asyncio.Queue = asyncio.Queue()
        self.fail_connect = fail_connect
        self.connected = False
        self.closed = False
        self.queries: list[str] = []
        self.interrupted = False
        self.disconnect_calls = 0
        self.query_error: Exception | None = None

    async def connect(self) -> None:
        if self.fail_connect:
            raise RuntimeError("connect failed")
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        self.closed = True
        await self._messages.put(None)

    async def query(self, text: str) -> None:
        if self.query_error is not None:
            raise self.query_error
        self.queries.append(text)

    async def interrupt(self) -> None:
        self.interrupted = True

    async def receive_messages(self):
        while True:
            item = await self._messages.get()
            if item is None:
                return
            yield item

    async def push(self, message: object) -> None:
        await self._messages.put(message)

    def close_stream(self) -> None:
        self._messages.put_nowait(None)


def _claude_factory(clients: list[FakeClaudeClient], flags: dict | None = None):
    if flags is None:
        flags = {}

    def factory(options):
        client = FakeClaudeClient(options, fail_connect=bool(flags.get("fail_connect", False)))
        clients.append(client)
        return client

    return factory


async def test_claude_open_prompt_result_idle_stop(tmp_path, audit_log) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    clients: list[FakeClaudeClient] = []
    recorder = CallbacksRecorder()
    adapter = ClaudeWorkerAdapter(
        _claude_config(tmp_path),
        audit_log,
        claude_factory=_claude_factory(clients),
        callbacks=recorder,
    )
    await adapter.start()
    try:
        meta = _meta()
        handle = await adapter.open_worker("c1", "claude-worker", str(workspace), meta)
        assert handle.runtime is RuntimeKind.CLAUDE
        assert uuid.UUID(handle.session_id)
        assert len(clients) == 1
        client = clients[0]
        options = client.options
        assert client.connected
        assert options.cwd == str(workspace)
        assert options.model == "claude-sonnet-4"
        assert options.max_turns == 5
        assert options.permission_mode == "acceptEdits"
        assert options.env["ANTHROPIC_API_KEY"] == "sk-test-secret"
        assert options.env["CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS"] == "1"
        assert options.session_id == handle.session_id
        mcp = options.mcp_servers["alpaca_agent_hub"]
        assert mcp["command"] == "alpaca_agent_hub"
        assert "--socket" in mcp["args"]
        assert str(tmp_path / "run" / "mcp.sock") in mcp["args"]
        assert "c1" in mcp["args"]
        assert "--agent-id" in mcp["args"]
        assert "--role" in mcp["args"] and "worker" in mcp["args"]
        assert "reviewer" in options.agents
        assert options.agents["reviewer"].description == "review agent"
        assert options.tools == ["Bash", "Read"]

        ticket = await adapter.prompt(handle, "hello claude", meta, task_id=3)
        assert client.queries == ["hello claude"]
        assert ticket.session_id == handle.session_id
        assert ticket.task_id == 3

        await client.push(
            ResultMessage(
                subtype="success",
                duration_ms=1,
                duration_api_ms=1,
                is_error=False,
                num_turns=1,
                session_id=handle.session_id,
                stop_reason="end_turn",
            )
        )
        await client.push(SystemMessage(subtype="session_state_changed", data={"state": "idle"}))
        await _wait_until(lambda: recorder.rounds and recorder.idles)
        outcome = recorder.rounds[0]
        assert outcome.agent_id == "c1"
        assert outcome.task_id == 3
        assert outcome.round_id == ticket.round_id
        assert outcome.stop_reason is StopReason.END_TURN
        assert outcome.error is None
        assert recorder.idles[0][0] == "c1"

        second_ticket = await adapter.prompt(handle, "fail please", meta, task_id=4)
        await client.push(
            ResultMessage(
                subtype="error_during_execution",
                duration_ms=1,
                duration_api_ms=1,
                is_error=True,
                num_turns=1,
                session_id=handle.session_id,
                result="boom",
            )
        )
        await _wait_until(lambda: len(recorder.rounds) == 2)
        failed = recorder.rounds[1]
        assert failed.round_id == second_ticket.round_id
        assert failed.stop_reason is StopReason.ERROR
        assert failed.error is not None and failed.error.code is ErrorCode.INTERNAL

        ack = await adapter.stop_worker(handle, "hibernate", meta)
        assert ack.ok
        assert client.closed
        assert adapter._live == {}
        assert await adapter.stop_worker(handle, "hibernate", meta) == ack
    finally:
        await adapter.stop()


async def test_claude_resume_uses_resume_and_conflict(tmp_path, audit_log) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    clients: list[FakeClaudeClient] = []
    flags: dict = {}
    adapter = ClaudeWorkerAdapter(
        _claude_config(tmp_path),
        audit_log,
        claude_factory=_claude_factory(clients, flags),
        callbacks=CallbacksRecorder(),
    )
    await adapter.start()
    try:
        meta = _meta()
        handle = await adapter.open_worker("c1", "claude-worker", str(workspace), meta)

        with pytest.raises(WorkerAdapterError) as conflict:
            await adapter.open_worker("c1", "claude-worker", str(workspace), meta)
        assert conflict.value.code is ErrorCode.CONFLICT

        same = await adapter.resume_worker("c1", handle.session_id, "claude-worker", str(workspace), meta)
        assert same == handle
        assert len(clients) == 1

        with pytest.raises(WorkerAdapterError) as different_session:
            await adapter.resume_worker("c1", "other-session", "claude-worker", str(workspace), meta)
        assert different_session.value.code is ErrorCode.CONFLICT

        assert (await adapter.stop_worker(handle, "hibernate", meta)).ok
        resumed = await adapter.resume_worker(
            "c1",
            handle.session_id,
            "claude-worker",
            str(workspace),
            meta,
        )
        assert resumed.session_id == handle.session_id
        assert len(clients) == 2
        resumed_options = clients[-1].options
        assert resumed_options.resume == handle.session_id
        assert resumed_options.session_id is None
        assert resumed_options.cwd == str(workspace)
        assert (await adapter.stop_worker(resumed, "hibernate", meta)).ok

        flags["fail_connect"] = True
        with pytest.raises(WorkerAdapterError) as failed:
            await adapter.resume_worker(
                "c1",
                handle.session_id,
                "claude-worker",
                str(workspace),
                meta,
            )
        assert failed.value.code is ErrorCode.UNAVAILABLE
        assert adapter._live == {}
    finally:
        await adapter.stop()


async def test_claude_can_use_tool_and_ask_user_question(tmp_path, audit_log) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    clients: list[FakeClaudeClient] = []
    adapter = ClaudeWorkerAdapter(
        _claude_config(tmp_path),
        audit_log,
        claude_factory=_claude_factory(clients),
        callbacks=CallbacksRecorder(),
    )
    await adapter.start()
    try:
        meta = _meta()
        handle = await adapter.open_worker("c1", "claude-worker", str(workspace), meta)
        client = clients[0]
        options = client.options
        await adapter.prompt(handle, "do work", meta, task_id=6)

        allow_task = asyncio.create_task(
            options.can_use_tool("Bash", {"command": "ls"}, SimpleNamespace(blocked_path=None))
        )
        await _wait_until(lambda: any(q.permission is not None for q in adapter.pending.pending().questions))
        permission = next(q.permission for q in adapter.pending.pending().questions if q.permission is not None)
        assert permission is not None
        assert permission.tool == "Bash"
        assert permission.command == "ls"
        assert permission.task_id == 6
        assert permission.agent_id == "c1"
        ack = await adapter.pending.resolve(
            permission.question_id,
            DecisionAnswer(
                question_id=permission.question_id,
                decision=PermissionDecision.ALLOW_ONCE,
                source=DecisionSource.LEAD,
            ),
            meta,
        )
        assert ack.ok
        allow_result = await asyncio.wait_for(allow_task, timeout=2)
        assert isinstance(allow_result, PermissionResultAllow)
        assert allow_result.updated_input == {"command": "ls"}

        deny_result = await asyncio.wait_for(
            options.can_use_tool("Bash", {"command": "rm -rf /"}, SimpleNamespace(blocked_path=None)),
            timeout=2,
        )
        assert isinstance(deny_result, PermissionResultDeny)
        assert adapter.pending.pending().questions == ()

        question_task = asyncio.create_task(
            options.can_use_tool(
                "AskUserQuestion",
                {
                    "questions": [
                        {
                            "question": "Pick one",
                            "header": "Pick",
                            "options": [{"label": "X", "description": "xx"}, {"label": "Y"}],
                            "multiSelect": False,
                        },
                        {
                            "question": "Extra",
                            "header": "More",
                            "options": [{"label": "A"}, {"label": "B"}],
                            "multiSelect": True,
                        },
                    ]
                },
                SimpleNamespace(blocked_path=None),
            )
        )
        await _wait_until(lambda: any(q.question is not None for q in adapter.pending.pending().questions))
        question = next(q.question for q in adapter.pending.pending().questions if q.question is not None)
        assert question is not None
        assert [item.id for item in question.questions] == ["q0", "q1"]
        assert question.questions[0].text == "Pick one"
        assert question.questions[0].header == "Pick"
        assert question.questions[0].options[0].label == "X"
        assert question.questions[0].options[0].description == "xx"
        assert question.questions[0].multi_select is False
        assert question.questions[1].multi_select is True
        assert question.task_id == 6
        answered = await adapter.pending.resolve(
            question.question_id,
            DecisionAnswer(
                question_id=question.question_id,
                answers=(
                    QuestionAnswer(id="q0", selected=("X",)),
                    QuestionAnswer(id="q1", selected=("A",), custom="note"),
                ),
                source=DecisionSource.USER,
            ),
            meta,
        )
        assert answered.ok
        question_result = await asyncio.wait_for(question_task, timeout=2)
        assert isinstance(question_result, PermissionResultAllow)
        assert question_result.updated_input["answers"] == {
            "Pick one": "X",
            "Extra": "A, note",
        }
        assert (await adapter.stop_worker(handle, "hibernate", meta)).ok
    finally:
        await adapter.stop()


async def test_claude_stop_interrupts_inflight_round_and_lost_on_stream_close(tmp_path, audit_log) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    clients: list[FakeClaudeClient] = []
    recorder = CallbacksRecorder()
    adapter = ClaudeWorkerAdapter(
        _claude_config(tmp_path),
        audit_log,
        claude_factory=_claude_factory(clients),
        callbacks=recorder,
    )
    await adapter.start()
    try:
        meta = _meta()
        handle = await adapter.open_worker("c1", "claude-worker", str(workspace), meta)
        client = clients[0]
        await adapter.prompt(handle, "in flight", meta, task_id=1)
        ack = await adapter.stop_worker(handle, "cancel", meta)
        assert ack.ok
        assert client.interrupted is True
        assert client.closed is True
        assert recorder.rounds == []
        assert recorder.lost == []

        # 重新打开后模拟进程/流异常结束：触发 lost、丢弃在飞轮次。
        handle2 = await adapter.open_worker("c1", "claude-worker", str(workspace), meta)
        client2 = clients[1]
        await adapter.prompt(handle2, "stream dies", meta, task_id=2)
        client2.close_stream()
        await _wait_until(lambda: recorder.lost)
        assert recorder.rounds == []
        assert recorder.lost[0][0] == "c1"
        assert recorder.lost[0][2] is True
        assert adapter._live == {}
        await _wait_until(lambda: client2.closed)
    finally:
        await adapter.stop()


# ---------------------------------------------------------------------------
# WorkerAdapterRouter
# ---------------------------------------------------------------------------


async def test_router_routes_conflicts_and_resume(tmp_path, audit_log) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    harnesses: list[FakeDshHarness] = []
    clients: list[FakeClaudeClient] = []
    dsh_factory = _dsh_factory(harnesses)
    claude_factory = _claude_factory(clients)
    router = WorkerAdapterRouter(
        _mixed_config(tmp_path),
        audit_log,
        dsh_factory=dsh_factory,
        claude_factory=claude_factory,
        callbacks=CallbacksRecorder(),
    )
    await router.start()
    assert harnesses == [] and clients == []
    try:
        meta = _meta()
        dsh_handle = await router.open_worker("w-dsh", "dsh-worker", str(workspace), meta)
        claude_handle = await router.open_worker("w-claude", "claude-worker", str(workspace), meta)
        assert dsh_handle.runtime is RuntimeKind.DSH
        assert claude_handle.runtime is RuntimeKind.CLAUDE
        assert len(harnesses) == 1 and len(clients) == 1

        with pytest.raises(WorkerAdapterError) as dsh_conflict:
            await router.open_worker("w-dsh", "dsh-worker", str(workspace), meta)
        assert dsh_conflict.value.code is ErrorCode.CONFLICT
        with pytest.raises(WorkerAdapterError) as claude_conflict:
            await router.open_worker("w-claude", "claude-worker", str(workspace), meta)
        assert claude_conflict.value.code is ErrorCode.CONFLICT

        dsh_same = await router.resume_worker(
            "w-dsh",
            dsh_handle.session_id,
            "dsh-worker",
            str(workspace),
            meta,
        )
        assert dsh_same == dsh_handle
        assert len(harnesses) == 1
        claude_same = await router.resume_worker(
            "w-claude",
            claude_handle.session_id,
            "claude-worker",
            str(workspace),
            meta,
        )
        assert claude_same == claude_handle
        assert len(clients) == 1

        with pytest.raises(WorkerAdapterError) as dsh_conflict_resume:
            await router.resume_worker("w-dsh", "other", "dsh-worker", str(workspace), meta)
        assert dsh_conflict_resume.value.code is ErrorCode.CONFLICT
        with pytest.raises(WorkerAdapterError) as claude_conflict_resume:
            await router.resume_worker("w-claude", "other", "claude-worker", str(workspace), meta)
        assert claude_conflict_resume.value.code is ErrorCode.CONFLICT

        with pytest.raises(WorkerAdapterError) as unknown_profile:
            await router.open_worker("w-x", "missing-profile", str(workspace), meta)
        assert unknown_profile.value.code is ErrorCode.INVALID_ARGUMENT
        with pytest.raises(WorkerAdapterError) as relative_workspace:
            await router.open_worker("w-x", "dsh-worker", "relative", meta)
        assert relative_workspace.value.code is ErrorCode.INVALID_ARGUMENT
        with pytest.raises(WorkerAdapterError) as bad_task_filter:
            router.pending(-1)
        assert bad_task_filter.value.code is ErrorCode.INVALID_ARGUMENT

        await router.prompt(dsh_handle, "dsh prompt", meta, task_id=1)
        await router.prompt(claude_handle, "claude prompt", meta, task_id=2)
        assert harnesses[0].client.prompted
        assert clients[0].queries == ["claude prompt"]

        assert (await router.stop_worker(dsh_handle, "hibernate", meta)).ok
        assert (await router.stop_worker(claude_handle, "hibernate", meta)).ok
        assert harnesses[0].closed and clients[0].closed
        assert router.live_count() == 0

        resumed = await router.resume_worker(
            "w-dsh",
            dsh_handle.session_id,
            "dsh-worker",
            str(workspace),
            meta,
        )
        assert resumed.session_id == dsh_handle.session_id
        assert len(harnesses) == 2
        assert harnesses[-1].resumed_session_ids == [dsh_handle.session_id]
        assert (await router.stop_worker(resumed, "hibernate", meta)).ok
    finally:
        await router.stop()


async def test_router_shared_pending_and_set_callbacks_after_construction(tmp_path, audit_log) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    harnesses: list[FakeDshHarness] = []
    clients: list[FakeClaudeClient] = []
    recorder = CallbacksRecorder()
    router = WorkerAdapterRouter(
        _mixed_config(tmp_path),
        audit_log,
        dsh_factory=_dsh_factory(harnesses),
        claude_factory=_claude_factory(clients),
    )
    await router.start()
    try:
        meta = _meta()
        dsh_handle = await router.open_worker("w-dsh", "dsh-worker", str(workspace), meta)
        claude_handle = await router.open_worker("w-claude", "claude-worker", str(workspace), meta)
        router.set_callbacks(recorder)

        dsh_harness = harnesses[0]
        claude_client = clients[0]
        await router.prompt(dsh_handle, "dsh task", meta, task_id=11)
        await router.prompt(claude_handle, "claude task", meta, task_id=22)

        dsh_harness.client.subscription.push(
            SimpleNamespace(
                method="session.event",
                payload={
                    "sessionId": dsh_handle.session_id,
                    "event": {
                        "type": "tool/call",
                        "data": {
                            "turn": 1,
                            "step": 1,
                            "callId": "call-1",
                            "name": "bash",
                            "arguments": '{"command":"ls"}',
                        },
                    },
                },
            )
        )
        await _wait_until(lambda: (dsh_handle.session_id, "call-1") in router.dsh._call_args)
        dsh_harness.client.requests.put(
            SimpleNamespace(
                id="request-1",
                method="approval/request",
                payload={
                    "sessionId": dsh_handle.session_id,
                    "toolName": "bash",
                    "callId": "call-1",
                },
            )
        )
        claude_task = asyncio.create_task(
            claude_client.options.can_use_tool(
                "Bash",
                {"command": "ls"},
                SimpleNamespace(blocked_path=None),
            )
        )
        await _wait_until(lambda: len(router.pending().questions) == 2)
        assert len(router.pending(11).questions) == 1
        assert len(router.pending(22).questions) == 1
        permission_ids = {
            question.permission.question_id
            for question in router.pending().questions
            if question.permission is not None
        }
        dsh_question = router.pending(11).questions[0].permission
        claude_question = router.pending(22).questions[0].permission
        assert dsh_question is not None and claude_question is not None
        assert permission_ids == {dsh_question.question_id, claude_question.question_id}
        assert len(recorder.questions) == 2

        dsh_ack = await router.resolve(
            dsh_question.question_id,
            DecisionAnswer(
                question_id=dsh_question.question_id,
                decision=PermissionDecision.ALLOW_ONCE,
                source=DecisionSource.LEAD,
            ),
            meta,
        )
        claude_ack = await router.resolve(
            claude_question.question_id,
            DecisionAnswer(
                question_id=claude_question.question_id,
                decision=PermissionDecision.REJECT,
                source=DecisionSource.USER,
            ),
            meta,
        )
        assert dsh_ack.ok and claude_ack.ok
        await _wait_until(lambda: dsh_harness.client.responses)
        assert dsh_harness.client.responses[-1] == ("request-1", {"outcome": "allowed-once"})
        claude_result = await asyncio.wait_for(claude_task, timeout=2)
        assert isinstance(claude_result, PermissionResultDeny)

        dsh_harness.client.subscription.push(
            SimpleNamespace(
                method="session.event",
                payload={
                    "sessionId": dsh_handle.session_id,
                    "event": {
                        "type": "turn/end",
                        "data": {"turn": 1, "reason": {"kind": "completed"}},
                    },
                },
            )
        )
        dsh_harness.client.subscription.push(
            SimpleNamespace(
                method="session.status",
                payload={"sessionId": dsh_handle.session_id, "status": "idle"},
            )
        )
        await claude_client.push(
            ResultMessage(
                subtype="success",
                duration_ms=1,
                duration_api_ms=1,
                is_error=False,
                num_turns=1,
                session_id=claude_handle.session_id,
                stop_reason="end_turn",
            )
        )
        await claude_client.push(SystemMessage(subtype="session_state_changed", data={"state": "idle"}))
        await _wait_until(lambda: len(recorder.rounds) == 2 and len(recorder.idles) == 2)
        assert {outcome.agent_id for outcome in recorder.rounds} == {"w-dsh", "w-claude"}
        assert {agent_id for agent_id, _ in recorder.idles} == {"w-dsh", "w-claude"}
        assert router.live_count() == 2
    finally:
        await router.stop()

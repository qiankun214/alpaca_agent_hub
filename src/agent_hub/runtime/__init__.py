"""worker 运行时适配包。

对外入口：``WorkerAdapterRouter``、``DshWorkerAdapter``、``ClaudeWorkerAdapter`` 与
共享的 ``PendingDecisionLayer``。内部类型与辅助函数也在这里导出，便于装配层与单测
直接构造假 SDK 工厂。
"""

from agent_hub.config import (
    ClaudeOptions,
    DshOptions,
    McpShimConfig,
    PermissionConfig,
    WorkerAdapterConfig,
    WorkerRuntimeConfig,
)

from .base import WorkerAdapterBase
from .callbacks import CALLBACK_NAMES, CallbackHub, WorkerCallbacks
from .claude import ClaudeWorkerAdapter
from .dsh import DshWorkerAdapter, build_dsh_patch_text
from .models import (
    AllowAlwaysEntry,
    CallArgumentCacheEntry,
    LiveWorker,
    PendingQuestionRecord,
    PendingResolution,
    PermissionSubmission,
    PermissionTier,
    QuestionState,
    QuestionSubmission,
    RoundRecord,
)
from .pending import (
    PERMISSION_OPTIONS,
    PendingDecisionLayer,
    classify_permission,
    decision_for_rule,
    hard_deny_reason,
    permission_key,
)
from .router import WorkerAdapterRouter

__all__ = [
    "CALLBACK_NAMES",
    "PERMISSION_OPTIONS",
    "AllowAlwaysEntry",
    "CallArgumentCacheEntry",
    "CallbackHub",
    "ClaudeOptions",
    "ClaudeWorkerAdapter",
    "DshOptions",
    "DshWorkerAdapter",
    "LiveWorker",
    "McpShimConfig",
    "PendingDecisionLayer",
    "PendingQuestionRecord",
    "PendingResolution",
    "PermissionConfig",
    "PermissionSubmission",
    "PermissionTier",
    "QuestionState",
    "QuestionSubmission",
    "RoundRecord",
    "WorkerAdapterBase",
    "WorkerAdapterConfig",
    "WorkerAdapterRouter",
    "WorkerCallbacks",
    "WorkerRuntimeConfig",
    "build_dsh_patch_text",
    "classify_permission",
    "decision_for_rule",
    "hard_deny_reason",
    "permission_key",
]

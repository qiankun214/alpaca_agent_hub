"""统一异常类型。

所有对外抛出的业务异常都携带 ``domain.ErrorEnvelope``，避免把第三方库异常泄漏给调用方。
"""

from __future__ import annotations

from agent_hub.domain import ErrorCode, ErrorEnvelope


class HubError(Exception):
    """所有 alpaca_agent_hub 异常的基类。"""

    def __init__(
        self,
        message: str = "",
        *,
        code: ErrorCode = ErrorCode.INTERNAL,
        details: dict[str, str] | None = None,
    ) -> None:
        self.message = message or code.value
        self.code = code
        self.details = details
        super().__init__(self.message)

    @property
    def envelope(self) -> ErrorEnvelope:
        """生成可跨接口携带的错误详情。"""
        return ErrorEnvelope(code=self.code, message=self.message, details=self.details)

    def ack(self) -> Ack:  # noqa: F821 - 延迟导入，避免模块加载顺序问题
        """把异常转成失败回执。"""
        from agent_hub.domain import Ack

        return Ack(ok=False, error=self.envelope)


class ConfigError(HubError):
    """配置文件缺失、字段非法或引用了未知配置项。"""

    def __init__(self, message: str, *, details: dict[str, str] | None = None) -> None:
        super().__init__(message, code=ErrorCode.INVALID_ARGUMENT, details=details)


class StartupError(HubError):
    """启动阶段失败；只在进程内传递，不跨进程。"""

    def __init__(
        self,
        component: str,
        cause: BaseException | str,
        *,
        started: tuple[str, ...] = (),
        rollback_ok: bool = True,
        code: ErrorCode | None = None,
    ) -> None:
        self.component = component
        self.cause = cause
        self.started = tuple(started)
        self.rollback_ok = rollback_ok
        cause_text = str(cause)
        resolved_code = code
        if resolved_code is None:
            if isinstance(cause, HubError):
                resolved_code = cause.code
            elif "conflict" in cause_text.lower():
                resolved_code = ErrorCode.CONFLICT
            else:
                resolved_code = ErrorCode.UNAVAILABLE
        super().__init__(
            f"启动失败（{component}）：{cause_text}",
            code=resolved_code,
            details={"component": component},
        )


class ProtocolError(HubError):
    """对端返回了不符合协议约定的消息。"""

    def __init__(self, message: str, *, details: dict[str, str] | None = None) -> None:
        super().__init__(message, code=ErrorCode.INTERNAL, details=details)


class StorageError(HubError):
    """共享 SQLite 存储不可用或数据不变量被破坏。"""

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode = ErrorCode.UNAVAILABLE,
        details: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class LedgerError(HubError):
    """任务账本的领域异常，携带 ErrorEnvelope。"""

    def __init__(
        self,
        code: ErrorCode | ErrorEnvelope,
        message: str = "",
        *,
        interface: str = "",
        details: dict[str, str] | None = None,
    ) -> None:
        if isinstance(code, ErrorEnvelope):
            envelope = code
            self.interface = interface
            self.message = envelope.message
            self.code = envelope.code
            self.details = envelope.details
            Exception.__init__(self, envelope.message)
        else:
            self.interface = interface
            super().__init__(message or code.value, code=code, details=details)

    @property
    def envelope(self) -> ErrorEnvelope:
        """账本错误详情。"""
        return ErrorEnvelope(code=self.code, message=self.message, details=self.details)


class RegistryError(HubError):
    """注册表的领域异常。"""


class _EnvelopeError(HubError):
    """同时支持 ``(code, message)``、``(ErrorEnvelope)`` 与 HubError 风格关键字构造。"""

    def __init__(
        self,
        error: ErrorCode | ErrorEnvelope | str = ErrorCode.INTERNAL,
        message: str = "",
        *,
        code: ErrorCode | None = None,
        details: dict[str, str] | None = None,
    ) -> None:
        if isinstance(error, ErrorEnvelope):
            resolved_code = error.code if code is None else code
            resolved_message = message or error.message
            resolved_details = error.details if details is None else details
        elif isinstance(error, ErrorCode):
            resolved_code = error if code is None else code
            resolved_message = message or resolved_code.value
            resolved_details = details
        elif isinstance(error, str):
            resolved_code = code if code is not None else ErrorCode.INTERNAL
            resolved_message = message or error or resolved_code.value
            resolved_details = details
        else:
            raise TypeError(f"不支持的错误参数类型：{type(error).__name__}")
        super().__init__(resolved_message, code=resolved_code, details=resolved_details)


class WorkerAdapterError(_EnvelopeError):
    """worker 运行时适配器（DSH / Claude Code SDK）错误，携带 ErrorEnvelope。"""


class LeadBridgeError(_EnvelopeError):
    """lead 注入桥接（lead.sock）错误，携带 ErrorEnvelope。"""


class AuditError(HubError):
    """审计日志错误。"""

    def __init__(
        self,
        code: ErrorCode | ErrorEnvelope,
        message: str = "",
        *,
        details: dict[str, str] | None = None,
    ) -> None:
        if isinstance(code, ErrorEnvelope):
            envelope = code
            Exception.__init__(self, envelope.message)
            self.message = envelope.message
            self.code = envelope.code
            self.details = envelope.details
        else:
            super().__init__(message or code.value, code=code, details=details)


class PermissionDenied(HubError):
    """权限策略拒绝执行某项工具调用。"""

    def __init__(self, message: str = "permission denied") -> None:
        super().__init__(message, code=ErrorCode.DENIED)


__all__ = [
    "AuditError",
    "ConfigError",
    "HubError",
    "LeadBridgeError",
    "LedgerError",
    "PermissionDenied",
    "ProtocolError",
    "RegistryError",
    "StartupError",
    "StorageError",
    "WorkerAdapterError",
]

"""lead 注入适配器：监听 ``lead.sock``、绑定唯一 lead 插件、串行下发 ``lead/inject``。

协议为一一行一条 JSON-RPC 2.0：插件先发 ``lead/hello``，hub 回 ``Ack``；此后 hub 在
同一连接上发 ``lead/inject(LeadInjection)``，插件回 ``LeadDelivery``。适配器只持有连接、
渲染与回执；不读触发队列、不写账本、不创建或关闭 lead session。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import stat
import struct
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_hub.audit import AuditLog
from agent_hub.config import LeadInjectorConfig
from agent_hub.domain import (
    Ack,
    AuditRecord,
    ErrorCode,
    ErrorEnvelope,
    LeadDelivery,
    LeadHello,
    LeadInjection,
    LeadNotice,
    LeadTriggerKind,
    RequestMeta,
    RuntimeKind,
    is_valid_ts,
    utc_now_ts,
)
from agent_hub.errors import AuditError, StartupError
from agent_hub.lead.render import render_injection
from agent_hub.observability import get_logger
from agent_hub.serde import sha256_text, utf8_size

_LOG = get_logger("lead.injector")

_SOCKET_MAX_BYTES = 100
DEFAULT_HELLO_TIMEOUT_S = 5.0

ServerFactory = Callable[..., Awaitable[asyncio.AbstractServer]]


class _ConnectionClosed(Exception):
    """内部信号：lead 插件连接已关闭。"""


class _RequestTimeout(Exception):
    """内部信号：等待 ``LeadDelivery`` 超过 ``inject_timeout_s``。"""


@dataclass(slots=True)
class LeadConnection:
    """一条 lead 插件连接的状态记录；不登记进注册表，不参与 ``agent.list``。"""

    conn_id: str = ""
    peer_uid: int | None = None
    runtime: RuntimeKind | None = None
    lead_id: str | None = None
    session_id: str | None = None
    protocol_version: int | None = None
    connected_at: str | None = None
    state: str = "unbound"
    in_flight: bool = False
    last_error: str | None = None


@dataclass(slots=True, eq=False)
class _ClientConnection:
    """连接记录与它的异步传输状态。"""

    record: LeadConnection
    reader: asyncio.StreamReader | None
    writer: asyncio.StreamWriter | None
    pending: dict[Any, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    inject_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    next_request_id: int = 0
    closed: bool = False
    detached: bool = False
    task: asyncio.Task[Any] | None = None

    @property
    def usable(self) -> bool:
        """连接是否仍可用于下发 ``lead/inject``。"""
        if self.closed or self.detached or self.writer is None:
            return False
        with contextlib.suppress(Exception):
            if self.writer.is_closing():
                return False
        return True

    def allocate_request_id(self) -> int:
        self.next_request_id += 1
        return self.next_request_id

    def mark_closed(self, reason: str | None = None) -> None:
        """标记连接已关闭、清理在飞状态并唤醒所有等待回执的 future。"""
        if reason:
            self.record.last_error = reason
        if self.closed:
            return
        self.closed = True
        self.record.in_flight = False
        if self.record.state != "closed":
            self.record.state = "closed"
        if self.writer is not None:
            with contextlib.suppress(Exception):
                self.writer.close()
        error = _ConnectionClosed("lead 插件连接已断开")
        for future in list(self.pending.values()):
            if not future.done():
                future.set_exception(error)

    async def send(self, frame: dict[str, Any]) -> None:
        """写出一行 JSON 帧；写失败时关闭连接并抛出内部信号。"""
        writer = self.writer
        if self.closed or writer is None:
            raise _ConnectionClosed("lead 连接已关闭")
        payload = (json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        async with self.write_lock:
            if self.closed or self.writer is None:
                raise _ConnectionClosed("lead 连接已关闭")
            try:
                writer.write(payload)
                await writer.drain()
            except (OSError, ConnectionError, RuntimeError) as exc:
                self.mark_closed(f"写入 lead 连接失败：{type(exc).__name__}")
                raise _ConnectionClosed("写入 lead 连接失败") from exc

    async def request_inject(self, injection: LeadInjection, timeout_s: float) -> dict[str, Any]:
        """发送一个 ``lead/inject`` 请求并等待对应响应帧。"""
        if not self.usable:
            raise _ConnectionClosed("lead 连接已关闭")
        request_id = self.allocate_request_id()
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self.pending[request_id] = future
        frame = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "lead/inject",
            "params": {"text": injection.text, "meta": dict(injection.meta)},
        }
        try:
            await self.send(frame)
            try:
                return await asyncio.wait_for(future, timeout=timeout_s)
            except TimeoutError as exc:
                raise _RequestTimeout("等待 lead 插件回执超时") from exc
        finally:
            self.pending.pop(request_id, None)
            if future.done() and not future.cancelled():
                future.exception()
            elif not future.done():
                future.cancel()


def _emit_audit(audit: AuditLog, record: AuditRecord) -> None:
    try:
        audit.emit(record)
    except AuditError as exc:
        _LOG.warning("lead 审计投递失败：kind=%s 错误=%s", record.kind, exc.code.value)


def _safe_positive(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _safe_text(value: object, default: str) -> str:
    if isinstance(value, str) and value:
        return value
    return default


def _audit_result_for_error(error: ErrorEnvelope | None) -> str:
    if error is None:
        return "ok"
    if error.code is ErrorCode.DENIED:
        return "denied"
    return f"error:{error.code.value}"


def _ack_payload(ack: Ack) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": ack.ok, "error": None}
    if ack.error is not None:
        payload["error"] = {"code": ack.error.code.value, "message": ack.error.message}
        if ack.error.details:
            payload["error"]["details"] = dict(ack.error.details)
    return payload


def _parse_lead_hello(params: object) -> tuple[LeadHello | None, ErrorEnvelope | None]:
    if not isinstance(params, dict):
        return None, ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "lead/hello 缺少 params 对象")
    runtime_value = params.get("runtime")
    if not isinstance(runtime_value, str):
        return None, ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "lead/hello 缺少 runtime")
    try:
        runtime = RuntimeKind(runtime_value)
    except ValueError:
        return None, ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, f"lead/hello 的 runtime 非法：{runtime_value}")
    lead_id = params.get("lead_id")
    if not isinstance(lead_id, str) or not lead_id:
        return None, ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "lead/hello 缺少 lead_id")
    protocol_version = params.get("protocol_version", 1)
    if isinstance(protocol_version, bool) or not isinstance(protocol_version, int):
        return None, ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "lead/hello 的 protocol_version 非法")
    session_id = params.get("session_id")
    if session_id is not None and not isinstance(session_id, str):
        return None, ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "lead/hello 的 session_id 非法")
    return (
        LeadHello(
            runtime=runtime,
            lead_id=lead_id,
            protocol_version=protocol_version,
            session_id=session_id,
        ),
        None,
    )


def _parse_delivery_payload(payload: object, fallback_session_id: str | None) -> LeadDelivery:
    """把插件返回的 ``LeadDelivery`` 对象解析为领域类型。"""
    now = utc_now_ts()
    if not isinstance(payload, dict):
        return LeadDelivery(
            status="unavailable",
            at=now,
            error=ErrorEnvelope(ErrorCode.UNAVAILABLE, "插件返回的 LeadDelivery 非法"),
        )
    status = payload.get("status")
    if status not in {"accepted", "unavailable"}:
        return LeadDelivery(
            status="unavailable",
            at=now,
            error=ErrorEnvelope(ErrorCode.UNAVAILABLE, "插件返回的 LeadDelivery.status 非法"),
        )
    session_id = payload.get("session_id")
    if session_id is not None and not isinstance(session_id, str):
        return LeadDelivery(
            status="unavailable",
            at=now,
            error=ErrorEnvelope(ErrorCode.UNAVAILABLE, "插件返回的 LeadDelivery.session_id 非法"),
        )
    at = payload.get("at")
    if not is_valid_ts(at):
        at = now
    error: ErrorEnvelope | None = None
    raw_error = payload.get("error")
    if isinstance(raw_error, dict):
        raw_code = raw_error.get("code")
        try:
            code = ErrorCode(raw_code) if isinstance(raw_code, str) else ErrorCode.UNAVAILABLE
        except ValueError:
            code = ErrorCode.UNAVAILABLE
        message = raw_error.get("message")
        if not isinstance(message, str) or not message:
            message = "插件返回 unavailable"
        details = raw_error.get("details")
        clean_details = {str(key): str(value) for key, value in details.items()} if isinstance(details, dict) else None
        error = ErrorEnvelope(code=code, message=message, details=clean_details)
    if status == "accepted":
        return LeadDelivery(status="accepted", session_id=session_id or fallback_session_id, at=at, error=None)
    if error is None:
        error = ErrorEnvelope(ErrorCode.UNAVAILABLE, "插件返回 unavailable")
    return LeadDelivery(status="unavailable", session_id=session_id, at=at, error=error)


def _unavailable_delivery(message: str, reason: str) -> LeadDelivery:
    return LeadDelivery(
        status="unavailable",
        at=utc_now_ts(),
        session_id=None,
        error=ErrorEnvelope(ErrorCode.UNAVAILABLE, message, {"reason": reason}),
    )


class LeadSocketServer:
    """监听 ``lead.sock``、校验 ``lead/hello`` 并管理唯一 lead 插件连接。"""

    def __init__(
        self,
        config: LeadInjectorConfig,
        audit: AuditLog,
        *,
        hello_timeout_s: float = DEFAULT_HELLO_TIMEOUT_S,
        server_factory: ServerFactory | None = None,
    ) -> None:
        self.config = config
        self.audit = audit
        self.hello_timeout_s = hello_timeout_s
        self._server_factory = server_factory
        self._server: asyncio.AbstractServer | None = None
        self._closing = False
        self._started = False
        self._created_socket = False
        self._uid_warning_logged = False
        self._bound: _ClientConnection | None = None
        self._connections: dict[str, _ClientConnection] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._conn_seq = 0

    # ------------------------------------------------------------------
    # 生命周期与路径处理
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """准备目录与 socket、处理残留并开始监听。"""
        if self._started or self._server is not None:
            raise StartupError("lead_socket", "lead.sock 已启动", code=ErrorCode.CONFLICT)
        path_text = str(Path(self.config.socket_path))
        if len(path_text.encode("utf-8")) > _SOCKET_MAX_BYTES:
            raise StartupError(
                "lead_socket",
                f"lead.sock 路径超过 {_SOCKET_MAX_BYTES} 字节：{path_text}",
                code=ErrorCode.INVALID_ARGUMENT,
            )
        if self._bound is not None and self._bound.detached:
            self._bound = None
        self._closing = False
        parent = Path(path_text).parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
            os.chmod(parent, 0o700)
        except OSError as exc:
            raise StartupError("lead_socket", f"无法创建 socket 目录：{parent}", code=ErrorCode.UNAVAILABLE) from exc
        await asyncio.to_thread(self._prepare_path)
        factory: ServerFactory = self._server_factory or asyncio.start_unix_server
        try:
            server = await factory(
                self._handle_client,
                path=self.config.socket_path,
                limit=self.config.line_max_bytes,
            )
        except OSError as exc:
            raise StartupError("lead_socket", f"无法监听 lead socket：{exc}", code=ErrorCode.UNAVAILABLE) from exc
        self._server = server
        try:
            if await asyncio.to_thread(os.path.lexists, self.config.socket_path):
                await asyncio.to_thread(os.chmod, self.config.socket_path, 0o600)
        except OSError as exc:
            with contextlib.suppress(Exception):
                server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(server.wait_closed(), timeout=1.0)
            self._server = None
            self._unlink_socket()
            raise StartupError("lead_socket", f"无法设置 lead socket 权限：{exc}", code=ErrorCode.UNAVAILABLE) from exc
        self._created_socket = await asyncio.to_thread(os.path.lexists, self.config.socket_path)
        self._started = True

    def _prepare_path(self) -> None:
        path = Path(self.config.socket_path)
        if not os.path.lexists(path):
            return
        try:
            info = os.lstat(path)
        except OSError as exc:
            raise StartupError("lead_socket", f"无法检查 lead socket 路径：{exc}") from exc
        if not stat.S_ISSOCK(info.st_mode):
            raise StartupError(
                "lead_socket",
                f"lead socket 路径被普通文件占用：{path}",
                code=ErrorCode.CONFLICT,
            )
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.2)
        try:
            probe.connect(str(path))
        except OSError:
            probe.close()
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            return
        probe.close()
        raise StartupError("lead_socket", f"已有 hub 监听 lead socket：{path}", code=ErrorCode.CONFLICT)

    async def stop(self) -> None:
        """关闭监听、断开全部连接并清理本进程创建的 socket；重复调用无操作。"""
        self._closing = True
        self._bound = None
        self._started = False
        server = self._server
        self._server = None
        if server is not None:
            with contextlib.suppress(Exception):
                server.close()
        clients = list(self._connections.values())
        for client in clients:
            client.mark_closed("lead socket 服务关闭")
        for client in clients:
            await self._close_writer(client)
        tasks = [task for task in self._tasks if not task.done()]
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=1.0)
            del done
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()
        self._connections.clear()
        if server is not None:
            with contextlib.suppress(TimeoutError, Exception):
                await asyncio.wait_for(server.wait_closed(), timeout=1.0)
        if self._created_socket:
            self._unlink_socket()
            self._created_socket = False

    def _unlink_socket(self) -> None:
        try:
            Path(self.config.socket_path).unlink()
        except FileNotFoundError:
            pass
        except OSError:  # pragma: no cover
            _LOG.warning("清理 lead socket 失败：%s", self.config.socket_path)

    @staticmethod
    async def _close_writer(client: _ClientConnection) -> None:
        writer = client.writer
        if writer is None:
            return
        with contextlib.suppress(Exception):
            writer.close()
        with contextlib.suppress(TimeoutError, OSError, Exception):
            await asyncio.wait_for(writer.wait_closed(), timeout=1.0)

    # ------------------------------------------------------------------
    # 对外状态与绑定
    # ------------------------------------------------------------------
    @property
    def closing(self) -> bool:
        """是否正在关闭。"""
        return self._closing

    @property
    def bound_record(self) -> LeadConnection | None:
        """当前已绑定 lead 连接的状态记录。"""
        return self._bound.record if self._bound is not None else None

    def has_usable_connection(self) -> bool:
        """是否存在可下发注入的已绑定连接。"""
        return not self._closing and self._bound is not None and self._bound.usable

    def bind_plugin(self, hello: LeadHello, *, connection: _ClientConnection | None = None) -> Ack:
        """校验 ``LeadHello`` 并绑定唯一 lead 连接；失败返回带错误码的 ``Ack``。"""
        conn_id = connection.record.conn_id if connection is not None else "detached"
        peer_uid = connection.record.peer_uid if connection is not None else None

        def reject(code: ErrorCode, message: str) -> Ack:
            self._audit_hello(conn_id, peer_uid, hello if isinstance(hello, LeadHello) else None, code, message)
            return Ack(ok=False, error=ErrorEnvelope(code, message))

        if self._closing:
            return reject(ErrorCode.UNAVAILABLE, "lead 注入器正在关闭")
        if not isinstance(hello, LeadHello):
            return reject(ErrorCode.INVALID_ARGUMENT, "lead/hello 参数类型非法")
        if not isinstance(hello.lead_id, str) or not hello.lead_id:
            return reject(ErrorCode.INVALID_ARGUMENT, "lead/hello 缺少 lead_id")
        if isinstance(hello.protocol_version, bool) or not isinstance(hello.protocol_version, int):
            return reject(ErrorCode.INVALID_ARGUMENT, "lead/hello 的 protocol_version 非法")
        if hello.session_id is not None and not isinstance(hello.session_id, str):
            return reject(ErrorCode.INVALID_ARGUMENT, "lead/hello 的 session_id 非法")
        try:
            runtime = RuntimeKind(hello.runtime)
        except (ValueError, TypeError):
            return reject(ErrorCode.INVALID_ARGUMENT, f"lead/hello 的 runtime 非法：{hello.runtime!r}")
        if hello.protocol_version != self.config.protocol_version:
            return reject(
                ErrorCode.INVALID_ARGUMENT,
                f"不支持的 lead 桥接协议版本：{hello.protocol_version}",
            )
        if runtime != self.config.lead_runtime:
            return reject(ErrorCode.DENIED, f"lead 运行时与配置不匹配：{runtime.value}")
        if hello.lead_id != self.config.lead_id:
            return reject(ErrorCode.DENIED, "lead_id 与配置不匹配")
        if self._bound is not None:
            return reject(ErrorCode.DENIED, "已有 lead 插件连接")

        if connection is None:
            record = LeadConnection(conn_id="detached")
            connection = _ClientConnection(record=record, reader=None, writer=None, detached=True)
        record = connection.record
        record.runtime = runtime
        record.lead_id = hello.lead_id
        record.session_id = hello.session_id
        record.protocol_version = hello.protocol_version
        record.connected_at = utc_now_ts()
        record.state = "bound"
        record.in_flight = False
        record.last_error = None
        self._bound = connection
        self._audit_hello(connection.record.conn_id, connection.record.peer_uid, hello, None, "ok")
        return Ack(ok=True)

    # ------------------------------------------------------------------
    # 注入下发
    # ------------------------------------------------------------------
    async def request_inject(self, injection: LeadInjection) -> LeadDelivery:
        """在已绑定连接上串行发送 ``lead/inject`` 并等待 ``LeadDelivery``。"""
        if self._closing:
            return _unavailable_delivery("lead 注入器正在关闭", "closing")
        client = self._bound
        if client is None or not client.usable:
            return _unavailable_delivery("lead 注入插件未连接", "no_connection")
        async with client.inject_lock:
            if self._closing:
                return _unavailable_delivery("lead 注入器正在关闭", "closing")
            if self._bound is not client or not client.usable:
                return _unavailable_delivery("lead 插件连接已断开", "disconnected")
            client.record.state = "injecting"
            client.record.in_flight = True
            try:
                response = await client.request_inject(injection, float(self.config.inject_timeout_s))
            except _RequestTimeout:
                client.record.last_error = "等待 lead/inject 回执超时"
                return _unavailable_delivery("等待 lead 插件回执超时", "timeout")
            except _ConnectionClosed:
                client.record.last_error = "lead 插件连接断开"
                return _unavailable_delivery("lead 插件连接断开", "disconnected")
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOG.exception("lead/inject 请求异常：conn=%s", client.record.conn_id)
                client.record.last_error = "lead/inject 内部异常"
                return _unavailable_delivery("lead/inject 内部异常", "internal")
            finally:
                client.record.in_flight = False
                if not client.closed and client.record.state == "injecting":
                    client.record.state = "bound"
            return self._parse_delivery_frame(response, client)

    def _parse_delivery_frame(self, frame: dict[str, Any], client: _ClientConnection) -> LeadDelivery:
        if "error" in frame:
            raw_error = frame.get("error")
            message = "插件返回了 JSON-RPC 错误"
            if isinstance(raw_error, dict):
                raw_message = raw_error.get("message")
                if isinstance(raw_message, str) and raw_message:
                    message = raw_message
            return LeadDelivery(
                status="unavailable",
                at=utc_now_ts(),
                session_id=None,
                error=ErrorEnvelope(ErrorCode.UNAVAILABLE, message, {"reason": "plugin_error"}),
            )
        return _parse_delivery_payload(frame.get("result"), client.record.session_id)

    # ------------------------------------------------------------------
    # 连接处理
    # ------------------------------------------------------------------
    @staticmethod
    def _peer_uid(writer: asyncio.StreamWriter) -> int | None:
        sock = writer.get_extra_info("socket")
        if sock is None:
            return None
        so_peercred = getattr(socket, "SO_PEERCRED", None)
        if so_peercred is None:
            return None
        try:
            raw = sock.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("3i"))
            _pid, uid, _gid = struct.unpack("3i", raw)
            return int(uid)
        except OSError:  # pragma: no cover - 非 Linux 平台
            return None

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer_uid = self._peer_uid(writer)
        expected_uid = os.getuid()
        if peer_uid is not None and peer_uid != expected_uid:
            self._audit_event(
                "lead/denied",
                actor=str(peer_uid),
                direction="in",
                result="denied",
                args={"reason": "peer_uid_mismatch", "peer_uid": peer_uid, "expected_uid": expected_uid},
            )
            _LOG.warning("拒绝非本机同 uid 的 lead 连接：peer_uid=%s expected_uid=%s", peer_uid, expected_uid)
            with contextlib.suppress(Exception):
                writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            return
        if peer_uid is None and not self._uid_warning_logged:
            self._uid_warning_logged = True
            _LOG.warning("无法通过 SO_PEERCRED 校验 lead 连接对端 uid，退回 socket 文件权限限制")

        self._conn_seq += 1
        conn_id = f"lead-{self._conn_seq}"
        record = LeadConnection(conn_id=conn_id, peer_uid=peer_uid, state="hello_pending")
        client = _ClientConnection(record=record, reader=reader, writer=writer, task=asyncio.current_task())
        self._connections[conn_id] = client
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        self._audit_event(
            "lead/connect",
            actor=str(peer_uid) if peer_uid is not None else "peer",
            direction="in",
            result="ok",
            args={"conn_id": conn_id, "peer_uid": peer_uid},
        )
        try:
            if not await self._perform_hello(client):
                return
            await self._read_loop(client)
        except (ConnectionError, _ConnectionClosed, asyncio.CancelledError):
            pass
        except Exception:
            _LOG.exception("lead 连接处理异常：conn=%s", conn_id)
        finally:
            self._connections.pop(conn_id, None)
            if self._bound is client:
                self._bound = None
            was_bound = record.state in {"bound", "injecting"}
            if record.state != "closed":
                record.state = "closed"
            record.in_flight = False
            client.mark_closed("lead 连接已关闭")
            if task is not None:
                self._tasks.discard(task)
            self._audit_event(
                "lead/disconnect",
                actor=record.lead_id or "peer",
                direction="in",
                result="ok",
                args={
                    "conn_id": conn_id,
                    "runtime": record.runtime.value if record.runtime is not None else None,
                    "lead_id": record.lead_id,
                    "session_id": record.session_id,
                    "peer_uid": peer_uid,
                    "was_bound": was_bound,
                },
            )
            await self._close_writer(client)

    async def _perform_hello(self, client: _ClientConnection) -> bool:
        reader = client.reader
        if reader is None:
            return False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.hello_timeout_s
        while not client.closed:
            remaining = deadline - loop.time()
            if remaining <= 0:
                self._audit_hello_failure(
                    client.record.conn_id,
                    client.record.peer_uid,
                    ErrorEnvelope(ErrorCode.UNAVAILABLE, "等待 lead/hello 超时"),
                )
                _LOG.warning("等待 lead/hello 超时：conn=%s", client.record.conn_id)
                return False
            try:
                raw = await asyncio.wait_for(reader.readline(), timeout=remaining)
            except TimeoutError:
                self._audit_hello_failure(
                    client.record.conn_id,
                    client.record.peer_uid,
                    ErrorEnvelope(ErrorCode.UNAVAILABLE, "等待 lead/hello 超时"),
                )
                _LOG.warning("等待 lead/hello 超时：conn=%s", client.record.conn_id)
                return False
            except (ValueError, asyncio.LimitOverrunError):
                self._audit_hello_failure(
                    client.record.conn_id,
                    client.record.peer_uid,
                    ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "lead/hello 行超过上限"),
                )
                await self._safe_send_error(client, None, -32602, "line too large")
                return False
            except (ConnectionError, OSError):
                return False
            if not raw:
                return False
            if len(raw) > self.config.line_max_bytes:
                self._audit_hello_failure(
                    client.record.conn_id,
                    client.record.peer_uid,
                    ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "lead/hello 行超过上限"),
                )
                await self._safe_send_error(client, None, -32602, "line too large")
                return False
            try:
                value = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._audit_hello_failure(
                    client.record.conn_id,
                    client.record.peer_uid,
                    ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "lead/hello 不是合法 JSON"),
                )
                await self._safe_send_error(client, None, -32700, "parse error")
                return False
            if not isinstance(value, dict):
                self._audit_hello_failure(
                    client.record.conn_id,
                    client.record.peer_uid,
                    ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "lead/hello 不是 JSON 对象"),
                )
                await self._safe_send_error(client, None, -32600, "invalid request")
                return False
            frame: dict[str, Any] = value
            if frame.get("jsonrpc") != "2.0":
                self._audit_hello_failure(
                    client.record.conn_id,
                    client.record.peer_uid,
                    ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "lead/hello 的 jsonrpc 非法"),
                )
                await self._safe_send_error(client, frame.get("id"), -32600, "invalid jsonrpc")
                return False
            method = frame.get("method")
            if method == "lead/hello":
                if "id" not in frame:
                    self._audit_hello_failure(
                        client.record.conn_id,
                        client.record.peer_uid,
                        ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "lead/hello 必须是带 id 的请求"),
                    )
                    await self._safe_send_error(client, None, -32600, "lead/hello 必须是带 id 的请求")
                    return False
                hello, error = _parse_lead_hello(frame.get("params"))
                if error is not None or hello is None:
                    envelope = error or ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "lead/hello 参数非法")
                    self._audit_hello_failure(client.record.conn_id, client.record.peer_uid, envelope)
                    await self._safe_send_error_data(
                        client,
                        frame.get("id"),
                        -32000,
                        envelope.message,
                        {"code": envelope.code.value},
                    )
                    return False
                ack = self.bind_plugin(hello, connection=client)
                if not ack.ok:
                    envelope = ack.error or ErrorEnvelope(ErrorCode.UNAVAILABLE, "lead/hello 被拒绝")
                    data: dict[str, Any] = {"code": envelope.code.value}
                    if envelope.details:
                        data["details"] = dict(envelope.details)
                    await self._safe_send_error_data(client, frame.get("id"), -32000, envelope.message, data)
                    return False
                await self._safe_send_result(client, frame.get("id"), _ack_payload(ack))
                return True
            if isinstance(method, str):
                if "id" in frame:
                    await self._safe_send_error(client, frame.get("id"), -32601, "method not found")
                continue
            if "id" in frame:
                await self._safe_send_error(client, frame.get("id"), -32600, "invalid request")
            else:
                await self._safe_send_error(client, None, -32600, "invalid request")
        return False

    async def _read_loop(self, client: _ClientConnection) -> None:
        reader = client.reader
        if reader is None:
            return
        while not client.closed:
            try:
                raw = await reader.readline()
            except (ValueError, asyncio.LimitOverrunError):
                await self._safe_send_error(client, None, -32602, "line too large")
                return
            except (ConnectionError, OSError):
                return
            if not raw:
                return
            if len(raw) > self.config.line_max_bytes:
                await self._safe_send_error(client, None, -32602, "line too large")
                return
            try:
                value = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                await self._safe_send_error(client, None, -32700, "parse error")
                continue
            if not isinstance(value, dict):
                await self._safe_send_error(client, None, -32600, "invalid request")
                continue
            frame: dict[str, Any] = value
            if frame.get("jsonrpc") != "2.0":
                await self._safe_send_error(client, frame.get("id"), -32600, "invalid jsonrpc")
                continue
            if "method" in frame:
                method = frame.get("method")
                if method == "lead/hello":
                    data = {"code": ErrorCode.DENIED.value}
                    if "id" in frame:
                        await self._safe_send_error_data(client, frame.get("id"), -32000, "连接已绑定 lead", data)
                    continue
                if isinstance(method, str):
                    if "id" in frame:
                        await self._safe_send_error(client, frame.get("id"), -32601, "method not found")
                    continue
                await self._safe_send_error(client, frame.get("id"), -32600, "invalid method")
                continue
            if "id" in frame:
                request_id = frame.get("id")
                future = client.pending.get(request_id)
                if future is not None and not future.done():
                    future.set_result(frame)
                continue
            await self._safe_send_error(client, None, -32600, "invalid request")

    # ------------------------------------------------------------------
    # 帧写出与审计
    # ------------------------------------------------------------------
    async def _safe_send(self, client: _ClientConnection, frame: dict[str, Any]) -> None:
        try:
            await client.send(frame)
        except (_ConnectionClosed, OSError, ConnectionError):
            client.mark_closed("发送 lead 帧失败")

    async def _safe_send_result(self, client: _ClientConnection, request_id: Any, result: Any) -> None:
        await self._safe_send(client, {"jsonrpc": "2.0", "id": request_id, "result": result})

    async def _safe_send_error(
        self,
        client: _ClientConnection,
        request_id: Any,
        code: int,
        message: str,
    ) -> None:
        await self._safe_send(client, {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})

    async def _safe_send_error_data(
        self,
        client: _ClientConnection,
        request_id: Any,
        code: int,
        message: str,
        data: dict[str, Any],
    ) -> None:
        await self._safe_send(
            client,
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": code, "message": message, "data": data},
            },
        )

    def _audit_event(
        self,
        kind: str,
        *,
        actor: str,
        direction: str,
        result: str,
        args: dict[str, object] | None = None,
    ) -> None:
        record = AuditRecord(
            ts=utc_now_ts(),
            layer="lead",
            kind=kind,
            actor=actor,
            target="hub",
            direction=direction,
            result=result,
            args=args,
        )
        _emit_audit(self.audit, record)

    def _audit_hello(
        self,
        conn_id: str,
        peer_uid: int | None,
        hello: LeadHello | None,
        error_code: ErrorCode | None,
        message: str | None,
    ) -> None:
        actor = "peer"
        args: dict[str, object] = {"conn_id": conn_id, "peer_uid": peer_uid}
        if hello is not None:
            if isinstance(hello.lead_id, str) and hello.lead_id:
                actor = hello.lead_id
            runtime_value = hello.runtime.value if isinstance(hello.runtime, RuntimeKind) else str(hello.runtime)
            args.update(
                {
                    "runtime": runtime_value,
                    "lead_id": hello.lead_id,
                    "session_id": hello.session_id,
                    "protocol_version": hello.protocol_version,
                }
            )
        if message:
            args["reason"] = message
        result = "ok" if error_code is None else _audit_result_for_error(ErrorEnvelope(error_code, message or ""))
        record = AuditRecord(
            ts=utc_now_ts(),
            layer="lead",
            kind="lead/hello",
            actor=actor,
            target="hub",
            direction="in",
            result=result,
            method="lead/hello",
            args=args,
        )
        _emit_audit(self.audit, record)

    def _audit_hello_failure(self, conn_id: str, peer_uid: int | None, error: ErrorEnvelope) -> None:
        self._audit_hello(conn_id, peer_uid, None, error.code, error.message)


class LeadInjector:
    """hub 侧 lead 注入适配器。"""

    def __init__(
        self,
        config: LeadInjectorConfig,
        audit: AuditLog,
        *,
        hello_timeout_s: float = DEFAULT_HELLO_TIMEOUT_S,
        server_factory: ServerFactory | None = None,
    ) -> None:
        self.config = config
        self.audit = audit
        self.hello_timeout_s = hello_timeout_s
        self.lead_socket = LeadSocketServer(
            config,
            audit,
            hello_timeout_s=hello_timeout_s,
            server_factory=server_factory,
        )

    async def start(self) -> None:
        """启动 ``lead.sock`` 服务。"""
        await self.lead_socket.start()

    async def stop(self) -> None:
        """停止 ``lead.sock`` 服务并断开插件连接。"""
        await self.lead_socket.stop()

    def bind_plugin(self, hello: LeadHello) -> Ack:
        """校验并绑定唯一 lead 插件；由 ``lead.sock`` 的握手路径复用同一校验。"""
        return self.lead_socket.bind_plugin(hello)

    async def notify_lead(self, notice: LeadNotice, meta: RequestMeta) -> LeadDelivery:
        """渲染 ``LeadNotice`` 并经唯一连接下发 ``lead/inject``、等待 ``LeadDelivery``。"""
        if not self.lead_socket.has_usable_connection():
            closing = self.lead_socket.closing
            delivery = _unavailable_delivery(
                "lead 注入器正在关闭" if closing else "lead 注入插件未连接",
                "closing" if closing else "no_connection",
            )
            self._audit_delivery(notice, meta, delivery, duration_ms=0)
            return delivery
        injection = render_injection(notice, meta)
        self._audit_inject_request(notice, meta, injection)
        started = time.monotonic()
        delivery = await self.lead_socket.request_inject(injection)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        self._audit_delivery(notice, meta, delivery, duration_ms=elapsed_ms)
        return delivery

    # ------------------------------------------------------------------
    # 审计
    # ------------------------------------------------------------------
    def _audit_inject_request(self, notice: LeadNotice, meta: RequestMeta, injection: LeadInjection) -> None:
        args: dict[str, object] = {
            "lead_runtime": self.config.lead_runtime.value,
            "lead_id": self.config.lead_id,
            "user_task_id": notice.user_task_id,
            "task_id": notice.task_id,
            "kind": notice.kind.value if isinstance(notice.kind, LeadTriggerKind) else str(notice.kind),
            "trigger_seq": notice.trigger_seq,
            "session_id": (
                self.lead_socket.bound_record.session_id if self.lead_socket.bound_record is not None else None
            ),
            "text_hash": sha256_text(injection.text),
            "text_len": utf8_size(injection.text),
            "request_hash": sha256_text(notice.request),
            "request_len": utf8_size(notice.request),
        }
        record = AuditRecord(
            ts=utc_now_ts(),
            layer="lead",
            kind="lead/inject",
            actor=_safe_text(meta.actor, "hub"),
            target=self.config.lead_id,
            direction="out",
            result="ok",
            task_id=_safe_positive(notice.task_id),
            user_task_id=_safe_positive(notice.user_task_id),
            trace_id=_safe_text(meta.trace_id, "") or None,
            method="lead/inject",
            args=args,
        )
        _emit_audit(self.audit, record)

    def _audit_delivery(
        self,
        notice: LeadNotice,
        meta: RequestMeta,
        delivery: LeadDelivery,
        *,
        duration_ms: int,
    ) -> None:
        error = delivery.error
        reason: str | None = None
        if error is not None and error.details is not None:
            reason = error.details.get("reason")
        if delivery.status == "accepted":
            result = "ok"
        elif reason == "timeout":
            result = "timeout"
        else:
            result = _audit_result_for_error(error or ErrorEnvelope(ErrorCode.UNAVAILABLE, "lead 注入不可用"))
        args: dict[str, object] = {
            "lead_runtime": self.config.lead_runtime.value,
            "lead_id": self.config.lead_id,
            "user_task_id": notice.user_task_id,
            "task_id": notice.task_id,
            "kind": notice.kind.value if isinstance(notice.kind, LeadTriggerKind) else str(notice.kind),
            "trigger_seq": notice.trigger_seq,
            "status": delivery.status,
            "session_id": delivery.session_id,
            "reason": reason,
            "error_code": error.code.value if error is not None else None,
            "error_message": error.message if error is not None else None,
        }
        record = AuditRecord(
            ts=utc_now_ts(),
            layer="lead",
            kind="lead/delivery",
            actor=_safe_text(meta.actor, "hub"),
            target=self.config.lead_id,
            direction="out",
            result=result,
            task_id=_safe_positive(notice.task_id),
            user_task_id=_safe_positive(notice.user_task_id),
            trace_id=_safe_text(meta.trace_id, "") or None,
            method="lead/inject",
            duration_ms=max(0, int(duration_ms)),
            args=args,
        )
        _emit_audit(self.audit, record)


__all__ = [
    "DEFAULT_HELLO_TIMEOUT_S",
    "LeadConnection",
    "LeadInjector",
    "LeadSocketServer",
    "render_injection",
]

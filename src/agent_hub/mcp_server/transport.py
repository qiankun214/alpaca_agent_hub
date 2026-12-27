"""MCP 本机 Unix 域套接字传输与 hub/hello 身份绑定。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import stat
import struct
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_hub.audit import AuditLog
from agent_hub.domain import AgentRole, AuditRecord, ErrorCode, ErrorEnvelope, utc_now_ts
from agent_hub.errors import AuditError, StartupError
from agent_hub.observability import get_logger

_LOG = get_logger("mcp.transport")

DEFAULT_LINE_MAX = 1024 * 1024
DEFAULT_HELLO_TIMEOUT_S = 5


@dataclass(frozen=True, slots=True)
class McpHello:
    """shim 在绑定连接时发送的第一条请求参数。"""

    agent_id: str
    role: str
    client: str = ""


@dataclass(frozen=True, slots=True)
class HelloReply:
    """handle_hello 的返回。"""

    ok: bool
    agent_id: str | None = None
    role: str | None = None
    error: ErrorEnvelope | None = None
    retry_after_ms: int | None = None
    retryable: bool = False


@dataclass(slots=True)
class ConnectionRecord:
    """一条 MCP 连接的内部记录。"""

    conn_id: str
    peer_uid: int | None = None
    agent_id: str | None = None
    role: str | None = None
    state: str = "connected"
    hello_deadline: str = ""
    bound_at: str | None = None


@dataclass(frozen=True, slots=True)
class ConnectionContext:
    """交给工具面的已绑定身份。"""

    conn_id: str
    agent_id: str
    role: AgentRole
    peer_uid: int | None = None


FrameHandler = Callable[[str, AgentRole, dict[str, Any]], Awaitable[dict[str, Any] | None]]
DisconnectHandler = Callable[[ConnectionContext], None]


class McpSocketServer:
    """监听本机 Unix socket，校验 hub/hello 并把已绑定连接交给工具面。"""

    def __init__(
        self,
        path: str,
        lead_identity: str,
        lookup_worker: Callable[[str], bool],
        frame_handler: FrameHandler,
        on_disconnect: DisconnectHandler | None,
        audit: AuditLog,
        *,
        line_max_bytes: int = DEFAULT_LINE_MAX,
        hello_timeout_s: float = DEFAULT_HELLO_TIMEOUT_S,
        on_connection: Callable[[ConnectionRecord], None] | None = None,
    ) -> None:
        self.path = str(Path(path))
        self.lead_identity = lead_identity
        self._lookup_worker = lookup_worker
        self._frame_handler = frame_handler
        self._on_disconnect = on_disconnect
        self._on_connection = on_connection
        self._audit = audit
        self.line_max_bytes = line_max_bytes
        self.hello_timeout_s = hello_timeout_s
        self._server: asyncio.AbstractServer | None = None
        self._writers: set[asyncio.StreamWriter] = set()
        self._records: dict[str, ConnectionRecord] = {}
        self._conn_seq = 0
        self._created_socket = False
        self._stopped = False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """处理残留 socket、bind、chmod 0600 并 listen。"""
        if self._server is not None:
            raise StartupError("mcp_transport", "MCP socket 已启动", code=ErrorCode.CONFLICT)
        self._stopped = False
        parent = Path(self.path).parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
            os.chmod(parent, 0o700)
        except OSError as exc:
            raise StartupError("mcp_transport", f"无法创建 socket 目录：{parent}") from exc
        await asyncio.to_thread(self._prepare_path)
        try:
            self._server = await asyncio.start_unix_server(
                self._handle_client, path=self.path, limit=self.line_max_bytes
            )
        except OSError as exc:
            raise StartupError("mcp_transport", f"无法监听 MCP socket：{exc}") from exc
        try:
            os.chmod(self.path, 0o600)
        except OSError as exc:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
            self._unlink_socket()
            raise StartupError("mcp_transport", f"无法设置 socket 权限：{exc}") from exc
        self._created_socket = True

    def _prepare_path(self) -> None:
        path = Path(self.path)
        if not os.path.lexists(path):
            return
        try:
            info = os.lstat(path)
        except OSError as exc:
            raise StartupError("mcp_transport", f"无法检查 socket 路径：{exc}") from exc
        if not stat.S_ISSOCK(info.st_mode):
            raise StartupError("mcp_transport", f"MCP socket 路径被普通文件占用：{path}", code=ErrorCode.CONFLICT)
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.2)
        try:
            probe.connect(self.path)
        except OSError:
            probe.close()
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            return
        probe.close()
        raise StartupError("mcp_transport", f"已有 hub 监听 MCP socket：{path}", code=ErrorCode.CONFLICT)

    async def stop(self) -> None:
        """关闭 listener 与全部连接，并清理本进程创建的 socket。"""
        if self._stopped:
            return
        self._stopped = True
        if self._server is not None:
            self._server.close()
        for writer in list(self._writers):
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except (TimeoutError, OSError):
                pass
        self._writers.clear()
        self._records.clear()
        if self._server is not None:
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=1.0)
            except (TimeoutError, Exception):
                _LOG.exception("关闭 MCP listener 异常")
            self._server = None
        if self._created_socket:
            self._unlink_socket()
            self._created_socket = False

    def _unlink_socket(self) -> None:
        try:
            Path(self.path).unlink()
        except FileNotFoundError:
            pass
        except OSError:  # pragma: no cover
            _LOG.warning("清理 MCP socket 失败：%s", self.path)

    # ------------------------------------------------------------------
    # hello 校验
    # ------------------------------------------------------------------
    def handle_hello(self, record: ConnectionRecord, hello: McpHello) -> HelloReply:
        """校验 lead / worker 身份与角色。"""
        if not isinstance(hello, McpHello) or not isinstance(hello.agent_id, str) or not hello.agent_id:
            return HelloReply(ok=False, error=ErrorEnvelope(ErrorCode.INVALID_ARGUMENT, "hello 缺少 agent_id"))
        if hello.role == "lead":
            if hello.agent_id != self.lead_identity:
                return HelloReply(ok=False, error=ErrorEnvelope(ErrorCode.DENIED, "lead 身份不匹配"))
            record.agent_id = hello.agent_id
            record.role = "lead"
            return HelloReply(ok=True, agent_id=hello.agent_id, role="lead")
        if hello.role == "worker":
            if self._lookup_worker(hello.agent_id):
                record.agent_id = hello.agent_id
                record.role = "worker"
                return HelloReply(ok=True, agent_id=hello.agent_id, role="worker")
            return HelloReply(
                ok=False,
                error=ErrorEnvelope(ErrorCode.UNAVAILABLE, "worker 尚未登记"),
                retry_after_ms=50,
                retryable=True,
            )
        return HelloReply(ok=False, error=ErrorEnvelope(ErrorCode.DENIED, f"未知角色：{hello.role}"))

    def bind_connection(self, record: ConnectionRecord) -> None:
        """标记连接已绑定并通知外部。"""
        record.state = "bound"
        record.bound_at = utc_now_ts()
        if self._on_connection is not None:
            self._on_connection(record)

    # ------------------------------------------------------------------
    # 连接处理
    # ------------------------------------------------------------------
    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer_uid = self._peer_uid(writer)
        if peer_uid is not None and peer_uid != os.getuid():
            self._audit_event(
                "mcp.denied",
                actor=str(peer_uid),
                target="hub",
                result="denied",
                args={"reason": "peer_uid_mismatch", "peer_uid": peer_uid, "uid": os.getuid()},
            )
            writer.close()
            return
        self._conn_seq += 1
        conn_id = f"c-{self._conn_seq}"
        record = ConnectionRecord(conn_id=conn_id, peer_uid=peer_uid)
        self._records[conn_id] = record
        self._writers.add(writer)
        self._audit_event(
            "mcp.connect",
            actor="peer",
            target="hub",
            direction="in",
            args={"conn_id": conn_id, "peer_uid": peer_uid},
        )
        ctx: ConnectionContext | None = None
        try:
            ctx = await self._perform_hello(reader, writer, record)
            if ctx is None:
                return
            await self._frame_loop(reader, writer, ctx)
        except (ConnectionError, asyncio.CancelledError):
            pass
        except Exception:
            _LOG.exception("MCP 连接处理异常：conn=%s", conn_id)
        finally:
            self._records.pop(conn_id, None)
            self._writers.discard(writer)
            if ctx is not None and self._on_disconnect is not None:
                try:
                    self._on_disconnect(ctx)
                except Exception:
                    _LOG.exception("MCP 断开回调异常：conn=%s", conn_id)
            self._audit_event(
                "mcp.disconnect",
                actor=record.agent_id or "peer",
                target="hub",
                direction="in",
                args={"conn_id": conn_id, "agent_id": record.agent_id, "role": record.role},
            )
            try:
                writer.close()
                await writer.wait_closed()
            except (TimeoutError, OSError):
                pass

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

    async def _perform_hello(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        record: ConnectionRecord,
    ) -> ConnectionContext | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.hello_timeout_s
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return None
            try:
                raw = await asyncio.wait_for(reader.readline(), timeout=remaining)
            except TimeoutError:
                return None
            if not raw:
                return None
            if len(raw) > self.line_max_bytes:
                await self._send_rpc_error(writer, None, -32602, "line too large")
                return None
            frame = self._parse_frame(raw)
            if frame is None:
                await self._send_rpc_error(writer, None, -32700, "parse error")
                return None
            if frame.get("method") != "hub/hello" or "id" not in frame:
                await self._send_rpc_error(writer, frame.get("id"), -32602, "first frame must be hub/hello")
                return None
            params = frame.get("params")
            if not isinstance(params, dict):
                await self._send_rpc_error(writer, frame.get("id"), -32602, "hello params must be object")
                return None
            agent_id = params.get("agent_id")
            role = params.get("role")
            client = params.get("client", "")
            if (
                not isinstance(agent_id, str)
                or not agent_id
                or role not in {"lead", "worker"}
                or not isinstance(client, str)
            ):
                await self._send_rpc_error(writer, frame.get("id"), -32602, "invalid hello params")
                return None
            hello = McpHello(agent_id=agent_id, role=role, client=client)
            reply = self.handle_hello(record, hello)
            if reply.ok:
                self.bind_connection(record)
                result = {"ok": True, "agent_id": reply.agent_id, "role": reply.role}
                await self._send_result(writer, frame.get("id"), result)
                self._audit_event(
                    "mcp.hello",
                    actor=hello.agent_id,
                    target="hub",
                    direction="in",
                    args={
                        "conn_id": record.conn_id,
                        "agent_id": hello.agent_id,
                        "role": hello.role,
                        "client": hello.client,
                    },
                )
                return ConnectionContext(
                    conn_id=record.conn_id,
                    agent_id=hello.agent_id,
                    role=AgentRole.LEAD if hello.role == "lead" else AgentRole.WORKER,
                    peer_uid=record.peer_uid,
                )
            retryable = reply.retryable and loop.time() < deadline
            data: dict[str, Any] = {
                "code": reply.error.code.value if reply.error else "denied",
                "retryable": retryable,
            }
            if reply.retry_after_ms is not None:
                data["retry_after_ms"] = reply.retry_after_ms
            await self._send_rpc_error(
                writer,
                frame.get("id"),
                -32000,
                reply.error.message if reply.error else "hello rejected",
                data,
            )
            self._audit_event(
                "mcp.denied" if not retryable else "mcp.hello",
                actor=hello.agent_id,
                target="hub",
                direction="in",
                result="denied" if not retryable else "error:unavailable",
                args={
                    "conn_id": record.conn_id,
                    "agent_id": hello.agent_id,
                    "role": hello.role,
                    "reason": reply.error.message if reply.error else "rejected",
                    "retryable": retryable,
                },
            )
            if not retryable:
                return None

    async def _frame_loop(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        ctx: ConnectionContext,
    ) -> None:
        while True:
            raw = await reader.readline()
            if not raw:
                return
            if len(raw) > self.line_max_bytes:
                await self._send_rpc_error(writer, None, -32602, "line too large")
                return
            frame = self._parse_frame(raw)
            if frame is None:
                await self._send_rpc_error(writer, None, -32700, "parse error")
                continue
            if not isinstance(frame.get("jsonrpc"), str) or frame.get("jsonrpc") != "2.0":
                await self._send_rpc_error(writer, frame.get("id"), -32600, "invalid jsonrpc")
                continue
            if frame.get("method") == "hub/hello":
                await self._send_rpc_error(writer, frame.get("id"), -32602, "duplicate hub/hello")
                return
            try:
                response = await self._frame_handler(ctx.agent_id, ctx.role, frame)
            except Exception as exc:
                _LOG.exception("MCP 帧处理异常：conn=%s", ctx.conn_id)
                response = {
                    "jsonrpc": "2.0",
                    "id": frame.get("id"),
                    "error": {"code": -32603, "message": f"internal error: {type(exc).__name__}"},
                }
            if response is not None:
                await self._write_json(writer, response)

    def _parse_frame(self, raw: bytes) -> dict[str, Any] | None:
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return value if isinstance(value, dict) else None

    async def _send_result(self, writer: asyncio.StreamWriter, request_id: Any, result: Any) -> None:
        await self._write_json(writer, {"jsonrpc": "2.0", "id": request_id, "result": result})

    async def _send_rpc_error(
        self,
        writer: asyncio.StreamWriter,
        request_id: Any,
        code: int,
        message: str,
        data: dict[str, Any] | None = None,
    ) -> None:
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        await self._write_json(writer, {"jsonrpc": "2.0", "id": request_id, "error": error})

    async def _write_json(self, writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
        try:
            writer.write((json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
            await writer.drain()
        except (OSError, ConnectionError):
            pass

    def _audit_event(
        self,
        kind: str,
        *,
        actor: str,
        target: str,
        direction: str = "in",
        result: str = "ok",
        args: dict[str, object] | None = None,
    ) -> None:
        record = AuditRecord(
            ts=utc_now_ts(),
            layer="mcp",
            kind=kind,
            actor=actor,
            target=target,
            direction=direction,
            result=result,
            trace_id=f"mcp-{uuid4_short()}",
            args=args,
        )
        try:
            self._audit.emit(record)
        except AuditError as exc:
            _LOG.warning("MCP 传输审计投递失败：kind=%s 错误=%s", kind, exc.code.value)


def uuid4_short() -> str:
    """短随机串，用于传输层审计追踪号。"""
    import uuid

    return uuid.uuid4().hex[:12]


__all__ = [
    "ConnectionContext",
    "ConnectionRecord",
    "HelloReply",
    "McpHello",
    "McpSocketServer",
]

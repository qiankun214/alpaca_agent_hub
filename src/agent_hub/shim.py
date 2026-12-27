"""``alpaca_agent_hub mcp --stdio``：把 MCP stdio 帧桥接到本机 Unix socket。

shim 不读取 hub 配置文件、不查询注册表、不解析 tools/call、不写审计。stdout 只输出协议帧。
"""

from __future__ import annotations

import contextlib
import json
import os
import selectors
import socket
import sys
import time
from dataclasses import dataclass

from agent_hub.domain import ErrorCode


@dataclass(frozen=True, slots=True)
class ShimConfig:
    """shim 启动配置。"""

    socket_path: str
    agent_id: str
    role: str
    client: str
    connect_timeout_s: float = 1.0
    hello_retry_max_s: float = 2.0
    hello_retry_ms: int = 50
    line_max_bytes: int = 1048576


class _ShimExit(Exception):
    def __init__(self, code: int, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


class ShimProxy:
    """stdio 与 Unix socket 之间的逐行转发器。"""

    def __init__(self, config: ShimConfig) -> None:
        self.config = config
        self._hello_id = 0
        self._hello_buffer = b""
        self._pump_initial = b""

    def run(self) -> int:
        """连接、hello、双向转发并返回退出码。"""
        if not self.config.socket_path or not self.config.agent_id or self.config.role not in {"lead", "worker"}:
            print("shim 配置缺少 socket_path / agent_id / role", file=sys.stderr)
            return 2
        sock: socket.socket | None = None
        try:
            sock = self.connect()
            self.hello(sock)
            return self._pump(sock)
        except _ShimExit as exc:
            if exc.message:
                print(exc.message, file=sys.stderr)
            return exc.code
        except OSError as exc:
            print(f"shim 连接失败：{type(exc).__name__}", file=sys.stderr)
            return 3
        finally:
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.close()

    def connect(self) -> socket.socket:
        """连接 socket，按预算重试 ENOENT / ECONNREFUSED。"""
        deadline = time.monotonic() + self.config.hello_retry_max_s
        last_error: OSError | None = None
        while True:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(self.config.connect_timeout_s)
            try:
                sock.connect(self.config.socket_path)
                sock.settimeout(None)
                return sock
            except OSError as exc:
                last_error = exc
                sock.close()
                if time.monotonic() >= deadline:
                    raise _ShimExit(3, f"无法连接 hub socket：{self.config.socket_path}") from last_error
                time.sleep(self.config.hello_retry_ms / 1000)

    def hello(self, sock: socket.socket) -> None:
        """发送 hub/hello，按 retry_after_ms 重试。"""
        deadline = time.monotonic() + self.config.hello_retry_max_s
        self._hello_id += 1
        request_id = self._hello_id
        while True:
            frame = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "hub/hello",
                "params": {
                    "agent_id": self.config.agent_id,
                    "role": self.config.role,
                    "client": self.config.client,
                },
            }
            try:
                sock.sendall((json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n").encode())
                raw = self._read_line(sock, deadline)
            except TimeoutError as exc:
                raise _ShimExit(5, "等待 hub 回执超时") from exc
            except OSError as exc:
                raise _ShimExit(3, f"写 hello 或读回执失败：{type(exc).__name__}") from exc
            try:
                response = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise _ShimExit(6, "hello 回执不是合法 JSON") from exc
            if not isinstance(response, dict):
                raise _ShimExit(6, "hello 回执不是对象")
            if "error" in response and response["error"] is not None:
                error = response["error"]
                data = error.get("data") if isinstance(error, dict) else None
                code = data.get("code") if isinstance(data, dict) else None
                if code == "denied" or code == ErrorCode.DENIED.value:
                    raise _ShimExit(4, "hub 拒绝连接身份")
                if code == "unavailable" and isinstance(data, dict) and data.get("retryable"):
                    if time.monotonic() >= deadline:
                        raise _ShimExit(3, "worker 身份未在 hub 登记")
                    delay_ms = data.get("retry_after_ms", self.config.hello_retry_ms)
                    if not isinstance(delay_ms, int) or delay_ms < 0:
                        delay_ms = self.config.hello_retry_ms
                    time.sleep(delay_ms / 1000)
                    request_id += 1
                    continue
                raise _ShimExit(6, f"hub 拒绝 hello：{code or 'protocol_error'}")
            result = response.get("result")
            if not isinstance(result, dict) or not result.get("ok"):
                raise _ShimExit(6, "hello 回执缺少 ok")
            return

    def _read_line(self, sock: socket.socket, deadline: float) -> bytes:
        try:
            while b"\n" not in self._hello_buffer:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("hello 响应超时")
                sock.settimeout(remaining)
                data = sock.recv(self.config.line_max_bytes + 1)
                if not data:
                    raise _ShimExit(3, "hub 在 hello 回执前断开")
                self._hello_buffer += data
                if len(self._hello_buffer) > self.config.line_max_bytes:
                    raise _ShimExit(6, "hello 回执超过单行上限")
        finally:
            sock.settimeout(None)
        line, rest = self._hello_buffer.split(b"\n", 1)
        self._pump_initial = rest
        self._hello_buffer = b""
        return line

    def _pump(self, sock: socket.socket) -> int:
        selector = selectors.DefaultSelector()
        stdin_fd = sys.stdin.fileno()
        sock_fd = sock.fileno()
        selector.register(stdin_fd, selectors.EVENT_READ, "stdin")
        selector.register(sock_fd, selectors.EVENT_READ, "socket")
        try:
            stdin_buffer = b""
            socket_buffer = getattr(self, "_pump_initial", b"")
            stdin_eof = False
            if socket_buffer:
                self._write_stdout_frames(socket_buffer)
                socket_buffer = socket_buffer[socket_buffer.rfind(b"\n") + 1 :]
            while True:
                if stdin_eof and not socket_buffer:
                    # 继续等待 socket 断连；此时无需再监听 stdin。
                    pass
                events = selector.select(timeout=1.0)
                for key, _mask in events:
                    if key.data == "stdin":
                        chunk = os.read(stdin_fd, 65536)
                        if not chunk:
                            stdin_eof = True
                            selector.unregister(stdin_fd)
                            if stdin_buffer:
                                if len(stdin_buffer) + 1 > self.config.line_max_bytes:
                                    raise _ShimExit(6, "stdin 帧超过单行上限")
                                sock.sendall(stdin_buffer + b"\n")
                                stdin_buffer = b""
                            with contextlib.suppress(OSError):
                                sock.shutdown(socket.SHUT_WR)
                            continue
                        stdin_buffer += chunk
                        while b"\n" in stdin_buffer:
                            line, stdin_buffer = stdin_buffer.split(b"\n", 1)
                            if len(line) + 1 > self.config.line_max_bytes:
                                raise _ShimExit(6, "stdin 帧超过单行上限")
                            sock.sendall(line + b"\n")
                        if len(stdin_buffer) + 1 > self.config.line_max_bytes:
                            raise _ShimExit(6, "stdin 帧超过单行上限")
                    else:
                        chunk = sock.recv(65536)
                        if not chunk:
                            if stdin_eof:
                                return 0
                            return 3
                        socket_buffer += chunk
                        if len(socket_buffer) > self.config.line_max_bytes and b"\n" not in socket_buffer:
                            raise _ShimExit(6, "socket 帧超过单行上限")
                        while b"\n" in socket_buffer:
                            line, socket_buffer = socket_buffer.split(b"\n", 1)
                            if len(line) + 1 > self.config.line_max_bytes:
                                raise _ShimExit(6, "socket 帧超过单行上限")
                            self._write_stdout(line + b"\n")
        finally:
            selector.close()

    def _write_stdout_frames(self, data: bytes) -> None:
        for line in data.splitlines(keepends=True):
            if line.endswith(b"\n"):
                self._write_stdout(line)

    @staticmethod
    def _write_stdout(data: bytes) -> None:
        try:
            view = memoryview(data)
            while view:
                written = os.write(1, view)
                view = view[written:]
        except OSError as exc:
            raise _ShimExit(6, "stdout 写失败") from exc


__all__ = ["ShimConfig", "ShimProxy"]

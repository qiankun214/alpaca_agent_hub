"""runtime 宿主多会话 ACP 入口适配器。

默认适配器连接本机 Unix 域套接字，按一行一个 JSON-RPC 对象收发帧。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Protocol

from agent_hub.domain import ErrorCode
from agent_hub.errors import AcpError

DEFAULT_LINE_MAX = 1024 * 1024


@dataclass(frozen=True, slots=True)
class HostBinding:
    """宿主在握手后提供的 lead 会话句柄与只读 worker profile 目录。"""

    lead_session: SessionHandleLike
    worker_profiles: tuple[WorkerProfileLike, ...]


class SessionHandleLike(Protocol):
    """用于类型标注的最小会话句柄形状。"""

    session_id: str
    agent_id: str
    capabilities: tuple[str, ...]


class WorkerProfileLike(Protocol):
    """用于类型标注的最小 worker profile 形状。"""

    name: str
    capabilities: tuple[str, ...]
    tools: tuple[str, ...]
    permissions: tuple[str, ...]


class HostAdapter(Protocol):
    """装配层注入的宿主入口适配器。"""

    async def open(self) -> None: ...

    async def close(self) -> None: ...

    async def send(self, frame: dict[str, object]) -> None: ...

    async def receive(self) -> dict[str, object] | None: ...


def parse_unix_entry(acp_entry: str) -> str:
    """解析 ``acp_entry``：支持 ``unix:`` / ``unix://`` / 普通路径。"""
    value = acp_entry.strip()
    if not value:
        raise AcpError(ErrorCode.INVALID_ARGUMENT, "runtime_host.acp_entry 不能为空")
    if value.startswith("unix://"):
        return value[len("unix://") :]
    if value.startswith("unix:"):
        return value[len("unix:") :]
    if "://" in value:
        raise AcpError(ErrorCode.INVALID_ARGUMENT, f"不支持的 ACP 入口：{value}")
    return value


class UnixSocketHostAdapter:
    """通过本机 Unix 域套接字连接宿主多会话入口。"""

    def __init__(self, acp_entry: str, *, line_max_bytes: int = DEFAULT_LINE_MAX) -> None:
        self.acp_entry = acp_entry
        self.socket_path = parse_unix_entry(acp_entry)
        self.line_max_bytes = line_max_bytes
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()

    async def open(self) -> None:
        try:
            self._reader, self._writer = await asyncio.open_unix_connection(self.socket_path, limit=self.line_max_bytes)
        except (TimeoutError, OSError) as exc:
            raise AcpError(
                ErrorCode.UNAVAILABLE,
                f"无法连接 runtime 宿主 ACP 入口：{self.socket_path}",
                details={"reason": type(exc).__name__},
            ) from exc

    async def close(self) -> None:
        if self._writer is not None:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except (TimeoutError, OSError):  # pragma: no cover
                pass
            self._writer = None
            self._reader = None

    async def send(self, frame: dict[str, object]) -> None:
        if self._writer is None:
            raise AcpError(ErrorCode.UNAVAILABLE, "宿主连接未建立")
        data = json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n"
        async with self._write_lock:
            try:
                self._writer.write(data.encode("utf-8"))
                await self._writer.drain()
            except (TimeoutError, OSError) as exc:
                raise AcpError(
                    ErrorCode.UNAVAILABLE,
                    "写宿主 ACP 帧失败",
                    details={"reason": type(exc).__name__},
                ) from exc

    async def receive(self) -> dict[str, object] | None:
        if self._reader is None:
            raise AcpError(ErrorCode.UNAVAILABLE, "宿主连接未建立")
        try:
            raw = await self._reader.readline()
        except (TimeoutError, OSError, asyncio.LimitOverrunError) as exc:
            raise AcpError(
                ErrorCode.UNAVAILABLE,
                "读宿主 ACP 帧失败",
                details={"reason": type(exc).__name__},
            ) from exc
        if not raw:
            return None
        if len(raw) > self.line_max_bytes:
            raise AcpError(ErrorCode.UNAVAILABLE, "宿主 ACP 帧超过上限")
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AcpError(ErrorCode.INTERNAL, "宿主 ACP 帧不是合法 JSON") from exc
        if not isinstance(value, dict):
            raise AcpError(ErrorCode.INTERNAL, "宿主 ACP 帧必须是对象")
        return value


__all__ = ["HostAdapter", "HostBinding", "UnixSocketHostAdapter", "parse_unix_entry"]

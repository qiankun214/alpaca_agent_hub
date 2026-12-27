"""装配层与命令行入口：配置、构造、接线、启停与 MCP stdio 桥。"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import signal
import sys
from dataclasses import dataclass, field
from typing import Any

from agent_hub import __version__
from agent_hub.acp.client import AcpCallbacks, AcpClient, AcpConfig
from agent_hub.acp.host import HostAdapter, UnixSocketHostAdapter
from agent_hub.acp.permissions import PermissionConfig
from agent_hub.audit import AuditConfig, AuditLog
from agent_hub.config import DEFAULT_CONFIG_PATH, HubConfig, load_config
from agent_hub.domain import ErrorCode, SessionHandle, utc_now_ts
from agent_hub.errors import ConfigError, HubError, StartupError
from agent_hub.hub.ledger import TaskLedger
from agent_hub.hub.registry import Registry
from agent_hub.hub.scheduler import Scheduler, SchedulerConfig
from agent_hub.mcp_server.tools import McpToolSurface
from agent_hub.mcp_server.transport import (
    ConnectionRecord,
    HelloReply,
    McpHello,
    McpSocketServer,
)
from agent_hub.observability import configure, get_logger
from agent_hub.shim import ShimConfig, ShimProxy

_LOG = get_logger("assembly")

DEFAULT_SHIM_SOCKET_ENV = "ALPACA_AGENT_HUB_SOCKET"
DEFAULT_SHIM_AGENT_ENV = "ALPACA_AGENT_HUB_AGENT_ID"
DEFAULT_SHIM_ROLE_ENV = "ALPACA_AGENT_HUB_ROLE"
DEFAULT_SHIM_CLIENT_ENV = "ALPACA_AGENT_HUB_CLIENT"


@dataclass(frozen=True, slots=True)
class RuntimeHostBinding:
    """宿主提供的运行时绑定。"""

    acp_entry: str
    lead_session: SessionHandle | None = None
    worker_profile_dir: str | None = None


@dataclass
class Hub:
    """组合根；只持有引用与生命周期状态。"""

    config: HubConfig
    audit: AuditLog
    ledger: TaskLedger
    registry: Registry
    acp_client: AcpClient
    scheduler: Scheduler
    mcp_tool_surface: McpToolSurface
    mcp_transport: McpSocketServer
    host_binding: RuntimeHostBinding
    state: str = "building"
    shutdown_reason: str | None = None
    shutdown_failures: tuple[str, ...] = ()
    _stop_started: bool = False
    _stop_done: asyncio.Event = field(default_factory=asyncio.Event)


def resolve_host_binding(config: HubConfig) -> RuntimeHostBinding:
    """解析宿主入口；lead 句柄与 profile 目录由 AcpClient 在 start 时向宿主取得。"""
    if not config.runtime_host.acp_entry:
        raise ConfigError("runtime_host.acp_entry 不能为空")
    return RuntimeHostBinding(acp_entry=config.runtime_host.acp_entry)


def setup_logging(config: HubConfig, level: str | None = None) -> None:
    """按配置装配应用日志（stderr + state/logs/hub.log）。"""
    configure(level or config.log_level, log_dir=config.log_dir)


def build(config_path: str, *, host_adapter: HostAdapter | None = None) -> Hub:
    """读取配置、构造部件与传输并接线；不打开资源、不启动线程。"""
    config = load_config(config_path)
    binding = resolve_host_binding(config)
    audit = AuditLog(AuditConfig(dir=config.audit_dir))
    ledger = TaskLedger(
        config.hub_db_path,
        audit,
        busy_timeout_ms=5000,
        read_pool_size=4,
    )
    registry = Registry(audit)
    permissions = PermissionConfig.from_policy(config.permissions, timeout_s=config.question_timeout_s)
    acp_config = AcpConfig(
        session_open_timeout_s=config.start_timeout_s,
        prompt_submit_timeout_s=10,
        turn_timeout_s=1800,
        mcp_socket=config.mcp_socket,
        lead_agent_id=config.lead_identity,
    )
    adapter = host_adapter or UnixSocketHostAdapter(config.runtime_host.acp_entry)
    acp_client = AcpClient(acp_config, permissions, adapter, audit)
    scheduler = Scheduler(
        ledger,
        registry,
        acp_client,
        audit,
        SchedulerConfig(prompt_timeout_s=10, round_timeout_s=3600),
    )
    tool_surface = McpToolSurface(ledger, registry, scheduler, acp_client, audit)
    scheduler.set_wake_task(tool_surface.wake_task)
    acp_client.set_callbacks(
        AcpCallbacks(
            on_round_finished=scheduler.on_round_finished,
            on_session_closed=scheduler.on_session_closed,
            track_question=scheduler.track_question,
            on_permission_timeout=scheduler.on_permission_timeout,
        )
    )
    transport = McpSocketServer(
        config.mcp_socket,
        config.lead_identity,
        lookup_worker=lambda agent_id: registry.get(agent_id) is not None,
        frame_handler=tool_surface.handle_frame,
        on_disconnect=tool_surface.connection_closed,
        audit=audit,
    )
    return Hub(
        config=config,
        audit=audit,
        ledger=ledger,
        registry=registry,
        acp_client=acp_client,
        scheduler=scheduler,
        mcp_tool_surface=tool_surface,
        mcp_transport=transport,
        host_binding=binding,
    )


def _safe_audit(hub: Hub, *, kind: str, actor: str, target: str, args: dict[str, object] | None = None) -> None:
    record = AuditRecordFactory.build(kind=kind, actor=actor, target=target, args=args)
    try:
        hub.audit.emit(record)
    except HubError as exc:
        _LOG.warning("装配审计投递失败：kind=%s 错误=%s", kind, exc.code.value)


class AuditRecordFactory:
    """为装配层生成最小的 hub 审计记录。"""

    @staticmethod
    def build(*, kind: str, actor: str, target: str, args: dict[str, object] | None = None) -> Any:
        from agent_hub.domain import AuditRecord

        return AuditRecord(
            ts=utc_now_ts(),
            layer="hub",
            kind=kind,
            actor=actor,
            target=target,
            direction="internal",
            result="ok",
            trace_id=f"hub-{kind}-{utc_now_ts()}",
            args=args,
        )


async def start(hub: Hub) -> None:
    """按固定顺序启动；任一步失败按已启动逆序回滚。"""
    if hub.state != "building":
        raise StartupError("hub", "hub 状态不是 building，不能重复启动", code=ErrorCode.CONFLICT)
    started: list[str] = []
    component = "audit"
    try:
        hub.audit.open()
        started.append("audit")
        component = "ledger"
        hub.ledger.open()
        started.append("ledger")
        component = "registry"
        hub.registry.attach(hub.ledger.storage)
        hub.registry.reset_stale_sessions()
        started.append("registry")
        component = "acp_client"
        await hub.acp_client.start()
        started.append("acp_client")
        component = "scheduler"
        await hub.scheduler.start()
        started.append("scheduler")
        component = "mcp"
        hub.mcp_tool_surface.set_closing(False)
        await hub.mcp_transport.start()
        started.append("mcp")
    except BaseException as exc:
        rollback_ok = await _rollback(hub, started)
        hub.state = "failed"
        raise StartupError(
            component,
            exc,
            started=tuple(started),
            rollback_ok=rollback_ok,
        ) from exc
    _safe_audit(
        hub,
        kind="hub.start",
        actor="hub",
        target="hub",
        args={
            "config": hub.config.config_path,
            "mcp_socket": hub.config.mcp_socket,
            "state_dir": hub.config.state_dir,
        },
    )
    hub.state = "running"


async def _rollback(hub: Hub, started: list[str]) -> bool:
    ok = True
    for name in reversed(started):
        try:
            if name == "mcp":
                hub.mcp_tool_surface.set_closing(True)
                await hub.mcp_transport.stop()
            elif name == "scheduler":
                await hub.scheduler.stop()
            elif name == "acp_client":
                await hub.acp_client.stop()
            elif name == "ledger":
                hub.ledger.close()
            elif name == "audit":
                try:
                    _safe_audit(hub, kind="hub.start_failed", actor="hub", target="hub")
                except Exception:
                    ok = False
                ack = hub.audit.flush()
                if not ack.ok:
                    ok = False
                hub.audit.close()
        except Exception:
            _LOG.exception("启动回滚步骤失败：%s", name)
            ok = False
    return ok


async def stop(hub: Hub) -> None:
    """反向关闭；幂等，不抛业务异常，失败记入 shutdown_failures。"""
    if hub.state == "stopped":
        return
    if hub.state == "stopping":
        await hub._stop_done.wait()
        return
    if hub.state == "failed":
        hub.state = "stopped"
        hub._stop_done.set()
        return
    if hub.state == "building":
        hub.state = "stopped"
        hub._stop_done.set()
        return
    hub.state = "stopping"
    hub._stop_done.clear()
    failures: list[str] = []

    def record(message: str) -> None:
        failures.append(message)
        _LOG.error("关闭失败：%s", message)

    hub.mcp_tool_surface.set_closing(True)
    try:
        await hub.mcp_transport.stop()
    except Exception as exc:
        record(f"mcp_transport: {type(exc).__name__}")
    try:
        await hub.mcp_tool_surface.stop()
    except Exception as exc:
        record(f"mcp_tool_surface: {type(exc).__name__}")
    try:
        await hub.scheduler.stop()
    except Exception as exc:
        record(f"scheduler: {type(exc).__name__}")
    try:
        await hub.acp_client.stop()
    except Exception as exc:
        record(f"acp_client: {type(exc).__name__}")
    try:
        hub.ledger.close()
    except Exception as exc:
        record(f"ledger: {type(exc).__name__}")
    if hub.audit.opened:
        try:
            _safe_audit(
                hub,
                kind="hub.stop",
                actor="hub",
                target="hub",
                args={"reason": hub.shutdown_reason or "unknown", "failures": len(failures)},
            )
        except Exception as exc:
            record(f"audit.emit: {type(exc).__name__}")
        try:
            ack = hub.audit.flush()
            if not ack.ok:
                record(f"audit.flush: {ack.error.code.value if ack.error else 'failed'}")
        except Exception as exc:
            record(f"audit.flush: {type(exc).__name__}")
        try:
            hub.audit.close()
        except Exception as exc:
            record(f"audit.close: {type(exc).__name__}")
    hub.shutdown_failures = tuple(failures)
    hub.state = "stopped"
    hub._stop_done.set()


async def _run_hub(hub: Hub) -> int:
    try:
        await start(hub)
    except StartupError as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"启动失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 6
    loop = asyncio.get_running_loop()
    event = asyncio.Event()
    signal_count = {"n": 0}

    def on_signal(signum: int) -> None:
        signal_count["n"] += 1
        if signal_count["n"] == 1:
            hub.shutdown_reason = "signal"
            event.set()
        else:
            hub.shutdown_reason = "signal"
            if not hub._stop_started:
                event.set()

    installed: list[int] = []
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(signum, on_signal, signum)
            installed.append(signum)
        except (NotImplementedError, RuntimeError):  # pragma: no cover - 非 Unix
            pass
    try:
        await event.wait()
    except asyncio.CancelledError:
        hub.shutdown_reason = "signal"
    finally:
        for signum in installed:
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.remove_signal_handler(signum)
        hub._stop_started = True
        await stop(hub)
    return 6 if hub.shutdown_failures else 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="alpaca_agent_hub", description="多 Agent 编排中枢")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="前台启动 hub")
    run.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="配置文件路径")
    run.add_argument("--log-level", default=None, help="日志级别，覆盖配置与环境变量")
    mcp = sub.add_parser("mcp", help="MCP stdio 接入桥")
    mcp.add_argument("--stdio", action="store_true", help="使用 stdio 转发到本机 Unix socket")
    mcp.add_argument("--socket", default=None)
    mcp.add_argument("--agent-id", default=None)
    mcp.add_argument("--role", default=None, choices=["lead", "worker"])
    mcp.add_argument("--client", default=None)
    version = sub.add_parser("version", help="打印版本号")
    version.set_defaults(command="version")
    return parser


def _shim_from_args(args: argparse.Namespace) -> ShimConfig:
    socket_path = args.socket or os.environ.get(DEFAULT_SHIM_SOCKET_ENV)
    agent_id = args.agent_id or os.environ.get(DEFAULT_SHIM_AGENT_ENV)
    role = args.role or os.environ.get(DEFAULT_SHIM_ROLE_ENV)
    client = args.client or os.environ.get(DEFAULT_SHIM_CLIENT_ENV) or f"alpaca_agent_hub/{__version__}"
    if not socket_path or not agent_id or role not in {"lead", "worker"}:
        raise ConfigError(
            "shim 需要 --socket、--agent-id、--role，或对应环境变量 "
            f"{DEFAULT_SHIM_SOCKET_ENV} / {DEFAULT_SHIM_AGENT_ENV} / {DEFAULT_SHIM_ROLE_ENV}"
        )
    return ShimConfig(socket_path=socket_path, agent_id=agent_id, role=role, client=client)


def main(argv: list[str] | None = None) -> int:
    """命令行入口，只做参数解析、装配调用与退出码映射。"""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    if args.command == "version":
        print(__version__)
        return 0
    if args.command == "mcp":
        if not args.stdio:
            print("mcp 需要 --stdio", file=sys.stderr)
            return 2
        try:
            config = _shim_from_args(args)
        except ConfigError as exc:
            print(f"参数错误：{exc}", file=sys.stderr)
            return 2
        return ShimProxy(config).run()
    if args.command != "run":
        return 2
    configure(args.log_level)
    try:
        loaded = load_config(args.config)
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    level = args.log_level or os.environ.get("AGENT_HUB_LOG_LEVEL") or loaded.log_level
    configure(level, log_dir=loaded.log_dir)
    try:
        hub = build(args.config)
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"构造失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 6
    hub.shutdown_reason = "operator"
    try:
        return asyncio.run(_run_hub(hub))
    except KeyboardInterrupt:
        return 6
    except Exception as exc:
        print(f"运行失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 6


__all__ = [
    "ConnectionRecord",
    "HelloReply",
    "Hub",
    "McpHello",
    "RuntimeHostBinding",
    "build",
    "main",
    "resolve_host_binding",
    "setup_logging",
    "start",
    "stop",
]

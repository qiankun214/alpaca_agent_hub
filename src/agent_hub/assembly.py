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
from agent_hub.audit import AuditConfig, AuditLog
from agent_hub.config import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_MCP_ARGV_PREFIX,
    HubConfig,
    McpShimConfig,
    WorkerAdapterConfig,
    load_config,
    resolve_worker_configs,
)
from agent_hub.domain import ErrorCode, utc_now_ts
from agent_hub.errors import ConfigError, HubError, StartupError
from agent_hub.hub.ledger import TaskLedger
from agent_hub.hub.registry import Registry
from agent_hub.hub.scheduler import Scheduler, SchedulerConfig, StartupReport
from agent_hub.lead import LeadInjector
from agent_hub.mcp_server.tools import McpToolSurface
from agent_hub.mcp_server.transport import (
    ConnectionRecord,
    HelloReply,
    McpHello,
    McpSocketServer,
)
from agent_hub.observability import configure, get_logger
from agent_hub.runtime import WorkerAdapterRouter
from agent_hub.shim import ShimConfig, ShimProxy

_LOG = get_logger("assembly")

DEFAULT_SHIM_SOCKET_ENV = "ALPACA_AGENT_HUB_SOCKET"
DEFAULT_SHIM_AGENT_ENV = "ALPACA_AGENT_HUB_AGENT_ID"
DEFAULT_SHIM_ROLE_ENV = "ALPACA_AGENT_HUB_ROLE"
DEFAULT_SHIM_CLIENT_ENV = "ALPACA_AGENT_HUB_CLIENT"


@dataclass
class Hub:
    """组合根；只持有引用与生命周期状态。"""

    config: HubConfig
    audit: AuditLog
    ledger: TaskLedger
    registry: Registry
    worker_adapter_router: WorkerAdapterRouter
    lead_injector: LeadInjector
    scheduler: Scheduler
    mcp_tool_surface: McpToolSurface
    mcp_transport: McpSocketServer
    state: str = "building"
    shutdown_reason: str | None = None
    shutdown_failures: tuple[str, ...] = ()
    _stop_started: bool = False
    _stop_done: asyncio.Event = field(default_factory=asyncio.Event)
    recovery: StartupReport | None = None


def setup_logging(config: HubConfig, level: str | None = None) -> None:
    """按配置装配应用日志（stderr + state/logs/hub.log）。"""
    configure(level or config.log_level, log_dir=config.log_dir)


def build(config_path: str) -> Hub:
    """读取配置、构造部件与传输并接线；不打开资源、不启动线程。"""
    config = load_config(config_path)
    audit = AuditLog(AuditConfig(dir=config.audit_dir))
    ledger = TaskLedger(
        config.hub_db_path,
        audit,
        busy_timeout_ms=5000,
        read_pool_size=4,
    )
    registry = Registry(audit)
    runtime_configs = resolve_worker_configs(config)
    # argv_prefix 由适配器在 open / resume 时补上 --socket / --agent-id / --role worker；
    # 默认前缀依赖 PATH 中已安装的 alpaca_agent_hub 控制台脚本（随本包安装）。
    shim_config = McpShimConfig(socket_path=config.mcp_socket, argv_prefix=DEFAULT_MCP_ARGV_PREFIX)
    adapter_config = WorkerAdapterConfig(
        profiles=runtime_configs,
        mcp_shim=shim_config,
        permissions=config.permissions,
        # 启动 / 恢复沿用 hub 的启动等待上限；stop / prompt / turn 上限用适配器默认值。
        start_timeout_s=config.startup_timeout_s,
        resume_timeout_s=config.startup_timeout_s,
    )
    router = WorkerAdapterRouter(adapter_config, audit)
    lead_injector = LeadInjector(config.lead, audit)
    # 调度核心的队列、重试与等待上限全部沿用 docs/design/assembly.md 的默认值。
    scheduler = Scheduler(
        ledger,
        registry,
        router,
        lead_injector,
        audit,
        config=SchedulerConfig(),
        profiles=config.profiles(),
        allowed_workspace_roots=config.allowed_workspace_roots,
    )
    tool_surface = McpToolSurface(
        ledger,
        registry,
        scheduler,
        router,
        audit,
        profiles_provider=config.profiles,
        allowed_workspace_roots=config.allowed_workspace_roots,
    )
    scheduler.set_wake_task(tool_surface.wake_task)
    transport = McpSocketServer(
        config.mcp_socket,
        config.lead.lead_id,
        lookup_worker=lambda agent_id: registry.get(agent_id) is not None,
        frame_handler=tool_surface.handle_frame,
        on_disconnect=tool_surface.connection_closed,
        audit=audit,
    )
    # worker 适配器的轮次 / 空闲 / 丢失 / 待决策事件回调调度核心。
    router.set_callbacks(
        on_round_finished=scheduler.on_round_finished,
        on_worker_idle=scheduler.on_worker_idle,
        on_worker_lost=scheduler.on_worker_lost,
        track_question=scheduler.track_question,
        on_question_timeout=scheduler.on_question_timeout,
    )
    return Hub(
        config=config,
        audit=audit,
        ledger=ledger,
        registry=registry,
        worker_adapter_router=router,
        lead_injector=lead_injector,
        scheduler=scheduler,
        mcp_tool_surface=tool_surface,
        mcp_transport=transport,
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


def recover_on_start(hub: Hub) -> StartupReport:
    """启动恢复：先把有会话 worker 复位为休眠，再把活动任务置 failed。

    只调用账本与注册表的公开接口；不自动派发 queued、不恢复 worker runtime。
    """
    hub.registry.reset_startup_sessions()
    return hub.scheduler.recover_on_startup()


async def start(hub: Hub) -> None:
    """按固定顺序启动；任一步失败按已启动逆序回滚。"""
    if hub.state != "building":
        raise StartupError("hub", "hub 状态不是 building，不能重复启动", code=ErrorCode.CONFLICT)
    started: list[str] = []
    component = "audit"
    recovery: StartupReport | None = None
    try:
        hub.audit.open()
        started.append("audit")
        component = "ledger"
        hub.ledger.open()
        started.append("ledger")
        component = "registry"
        hub.registry.attach(hub.ledger.storage)
        started.append("registry")
        component = "worker_adapter_router"
        await hub.worker_adapter_router.start()
        started.append("worker_adapter_router")
        component = "scheduler"
        await hub.scheduler.start()
        started.append("scheduler")
        component = "recover"
        recovery = recover_on_start(hub)
        started.append("recover")
        component = "mcp_tool_surface"
        hub.mcp_tool_surface.set_closing(False)
        started.append("mcp_tool_surface")
        component = "mcp_transport"
        await hub.mcp_transport.start()
        started.append("mcp_transport")
        component = "lead_injector"
        await hub.lead_injector.start()
        started.append("lead_injector")
    except BaseException as exc:
        hub.state = "failed"
        rollback_ok = await _rollback(hub, started)
        raise StartupError(
            component,
            exc,
            started=tuple(started),
            rollback_ok=rollback_ok,
        ) from exc
    hub.recovery = recovery
    if recovery is not None:
        _safe_audit(
            hub,
            kind="hub.recover",
            actor="hub",
            target="hub",
            args={
                "running_failed": recovery.running_failed,
                "blocked_failed": recovery.blocked_failed,
                "queued_left": recovery.queued_left,
                "pending_triggers": recovery.pending_triggers,
            },
        )
    _safe_audit(
        hub,
        kind="hub.start",
        actor="hub",
        target="hub",
        args={
            "config": hub.config.config_path,
            "state_dir": hub.config.state_dir,
            "mcp_socket": hub.config.mcp_socket,
            "lead_socket": hub.config.lead_socket,
            "component_order": list(started),
        },
    )
    hub.state = "running"


async def _rollback(hub: Hub, started: list[str]) -> bool:
    ok = True
    for name in reversed(started):
        try:
            if name == "lead_injector":
                await hub.lead_injector.stop()
            elif name == "mcp_transport":
                await hub.mcp_transport.stop()
            elif name == "mcp_tool_surface":
                hub.mcp_tool_surface.set_closing(True)
            elif name == "recover":
                # 启动恢复只经公开接口改写账本与注册表状态，没有需要撤销的资源。
                continue
            elif name == "scheduler":
                await hub.scheduler.stop()
            elif name == "worker_adapter_router":
                await hub.worker_adapter_router.stop()
            elif name == "registry":
                # 注册表与账本共享存储，随 ledger.close 一起释放。
                continue
            elif name == "ledger":
                hub.ledger.close()
            elif name == "audit":
                try:
                    _safe_audit(hub, kind="hub.start_failed", actor="hub", target="hub")
                except Exception:
                    ok = False
                try:
                    ack = hub.audit.flush()
                    if not ack.ok:
                        ok = False
                except Exception:
                    _LOG.exception("启动回滚刷写审计失败")
                    ok = False
                try:
                    hub.audit.close()
                except Exception:
                    _LOG.exception("启动回滚关闭审计失败")
                    ok = False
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
        await hub.lead_injector.stop()
    except Exception as exc:
        record(f"lead_injector: {type(exc).__name__}")
    try:
        await hub.scheduler.stop()
    except Exception as exc:
        record(f"scheduler: {type(exc).__name__}")
    try:
        await hub.worker_adapter_router.stop()
    except Exception as exc:
        record(f"worker_adapter_router: {type(exc).__name__}")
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
    "build",
    "main",
    "recover_on_start",
    "setup_logging",
    "start",
    "stop",
]

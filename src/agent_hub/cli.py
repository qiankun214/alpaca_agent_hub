"""命令行入口：``alpaca_agent_hub run`` / ``alpaca_agent_hub version``。

入口只做参数解析与装配，业务逻辑放在 hub 包里，便于测试时不启动进程。
"""

from __future__ import annotations

import argparse

from agent_hub import __version__
from agent_hub.observability import configure, get_logger


def build_parser() -> argparse.ArgumentParser:
    """构造参数解析器。"""
    parser = argparse.ArgumentParser(prog="alpaca_agent_hub", description="多 Agent 编排中枢")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("version", help="打印版本号")

    run = sub.add_parser("run", help="启动 hub：拉起 Agent 进程并监听 MCP")
    run.add_argument("--config", default=None, help="配置文件路径，默认 configs/agents.toml")
    return parser


def main(argv: list[str] | None = None) -> int:
    """进程入口，返回退出码。"""
    args = build_parser().parse_args(argv)
    if args.command == "version":
        print(__version__)
        return 0

    configure()
    get_logger("cli").info("run 子命令尚未实现：先完成 hub.runtime 再接入")
    return 2

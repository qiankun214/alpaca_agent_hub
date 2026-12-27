"""命令行入口：只做参数解析，业务逻辑交给装配层。"""

from __future__ import annotations

import argparse

from agent_hub.assembly import _build_parser
from agent_hub.assembly import main as _main


def build_parser() -> argparse.ArgumentParser:
    """构造参数解析器。"""
    return _build_parser()


def main(argv: list[str] | None = None) -> int:
    """进程入口，返回退出码。"""
    return _main(argv)


__all__ = ["build_parser", "main"]

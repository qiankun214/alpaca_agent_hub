"""日志与事件观测。

约定：库代码只调用 ``get_logger``，不配置 handler；handler 由 CLI 入口装配。
"""

from __future__ import annotations

import logging
import os

_LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s | %(message)s"


def get_logger(name: str) -> logging.Logger:
    """取得带统一前缀的 logger。"""
    return logging.getLogger(f"agent_hub.{name}")


def configure(level: str | None = None) -> None:
    """在进程入口装配一次日志。级别取 ``AGENT_HUB_LOG_LEVEL``，默认 INFO。"""
    resolved = (level or os.environ.get("AGENT_HUB_LOG_LEVEL") or "INFO").upper()
    logging.basicConfig(level=resolved, format=_LOG_FORMAT)

"""日志配置。

约定：库代码只调用 ``get_logger``，不配置 handler；handler 由 CLI 入口装配。
"""

from __future__ import annotations

import contextlib
import logging
import os
from pathlib import Path

_LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s | %(message)s"


def get_logger(name: str) -> logging.Logger:
    """取得带统一前缀的 logger。"""
    return logging.getLogger(f"agent_hub.{name}")


def configure(level: str | None = None, *, log_dir: str | None = None) -> None:
    """在进程入口装配日志：stderr 加可选的文件 handler。

    级别取参数、``AGENT_HUB_LOG_LEVEL`` 或 INFO。文件为 ``<log_dir>/hub.log``，
    目录 0700、文件 0600。
    """
    resolved = (level or os.environ.get("AGENT_HUB_LOG_LEVEL") or "INFO").upper()
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_dir:
        directory = Path(log_dir)
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        log_path = directory / "hub.log"
        file_handler = logging.FileHandler(log_path, encoding="utf-8")
        with contextlib.suppress(OSError):
            os.chmod(log_path, 0o600)
        file_handler.setFormatter(logging.Formatter(_LOG_FORMAT))
        handlers.append(file_handler)
    logging.basicConfig(level=resolved, format=_LOG_FORMAT, handlers=handlers, force=True)
    get_logger("cli").debug("日志已配置，级别 %s", resolved)


def setup_logging(level: str | None = None, *, log_dir: str | None = None) -> None:
    """装配层使用的别名。"""
    configure(level, log_dir=log_dir)


__all__ = ["configure", "get_logger", "setup_logging"]

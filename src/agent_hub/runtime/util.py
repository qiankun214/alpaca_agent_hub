"""运行期适配器共享的小工具：文本摘要、清洗、截断与工具入参提取。

这里不依赖项目内的其它运行期模块，避免 ``base`` / ``pending`` / 两个 SDK 适配器
之间的循环 import；也不依赖第三方库。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from typing import Any

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SECRET_RE = re.compile(
    r"(?i)\b(token|secret|password|passwd|api[_-]?key|access[_-]?token|refresh[_-]?token)"
    r"(\s*[=:]\s*)\S+"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_PATH_KEYS = frozenset(
    {
        "file_path",
        "filePath",
        "path",
        "notebook_path",
        "notebookPath",
        "directory",
        "dir",
        "cwd",
        "working_directory",
        "workingDirectory",
        "target_file",
        "targetFile",
    }
)
_PATH_LIST_KEYS = frozenset({"paths", "files"})
_COMMAND_KEYS = ("command", "cmd", "script")


def hash_text(value: str) -> str:
    """返回带 ``sha256:`` 前缀的文本摘要。"""
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def text_len(value: str) -> int:
    """文本的 UTF-8 字节数。"""
    return len(value.encode("utf-8"))


def sanitize_text(value: str) -> str:
    """去掉运行时文本中的控制字符，保留换行与制表符。"""
    return _CONTROL_RE.sub("", value)


def truncate_utf8(value: str, limit_bytes: int) -> tuple[str, bool]:
    """按 UTF-8 字节上限截断文本，返回 (文本, 是否截断)。"""
    if limit_bytes < 0:
        limit_bytes = 0
    data = value.encode("utf-8")
    if len(data) <= limit_bytes:
        return value, False
    return data[:limit_bytes].decode("utf-8", errors="ignore"), True


def safe_error_text(value: object, *, limit: int = 300) -> str:
    """把异常或运行时文本清洗成可入审计、可入错误消息的短文本。"""
    raw = f"{type(value).__name__}: {value}" if isinstance(value, BaseException) else str(value)
    cleaned = sanitize_text(raw)
    cleaned = _SECRET_RE.sub(r"\1\2<redacted>", cleaned)
    cleaned = _BEARER_RE.sub("Bearer <redacted>", cleaned)
    cleaned = cleaned.replace("\n", " ").strip()
    return cleaned[:limit]


def extract_command(arguments: Mapping[str, Any] | None) -> str | None:
    """从工具入参里取出命令；取不到时保持 None，不伪造。"""
    if not isinstance(arguments, Mapping):
        return None
    for key in _COMMAND_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def extract_paths(arguments: Mapping[str, Any] | None, extra: Sequence[str] = ()) -> tuple[str, ...]:
    """从工具入参里取出路径列表；去重并保持出现顺序。"""
    result: list[str] = []

    def add(value: object) -> None:
        if isinstance(value, str) and value:
            if value not in result:
                result.append(value)
        elif isinstance(value, (list, tuple)):
            for item in value:
                add(item)

    if isinstance(arguments, Mapping):
        for key, value in arguments.items():
            if key in _PATH_KEYS or key in _PATH_LIST_KEYS:
                add(value)
    for item in extra:
        add(item)
    return tuple(result)

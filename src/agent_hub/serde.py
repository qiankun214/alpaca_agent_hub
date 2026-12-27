"""JSON 序列化与规范化辅助。

领域类型不可变；本模块只负责把领域对象转成可写入 JSON 的结构，以及生成规范 JSON。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from enum import Enum
from typing import Any


def to_jsonable(value: Any) -> Any:
    """把 dataclass / 枚举 / 元组递归转成 JSON 可序列化值。"""
    if dataclasses.is_dataclass(value):
        return {field.name: to_jsonable(getattr(value, field.name)) for field in dataclasses.fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, tuple):
        return [to_jsonable(item) for item in value]
    if isinstance(value, list):
        return [to_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): to_jsonable(item) for key, item in value.items()}
    return value


def canonical_json(value: Any) -> str:
    """按键排序、无多余空格的规范 JSON 文本。"""
    return json.dumps(to_jsonable(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(value: str) -> str:
    """文本的 sha256 摘要，带 ``sha256:`` 前缀。"""
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def sha256_bytes(value: bytes) -> str:
    """字节的 sha256 摘要，带 ``sha256:`` 前缀。"""
    return "sha256:" + hashlib.sha256(value).hexdigest()


def utf8_size(value: str) -> int:
    """字符串的 UTF-8 字节数。"""
    return len(value.encode("utf-8"))


def json_bytes(value: Any) -> int:
    """规范化 JSON 的 UTF-8 字节数。"""
    return utf8_size(canonical_json(value))


__all__ = ["canonical_json", "json_bytes", "sha256_bytes", "sha256_text", "to_jsonable", "utf8_size"]

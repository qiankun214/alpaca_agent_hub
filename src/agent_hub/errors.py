"""统一的异常类型。

对外抛错一律用本模块的类型，避免把第三方库的异常泄漏到调用方。
"""

from __future__ import annotations


class HubError(Exception):
    """所有 alpaca_agent_hub 异常的基类。"""


class ConfigError(HubError):
    """配置文件缺失、字段非法或引用了不存在的 Agent。"""


class ProtocolError(HubError):
    """对端 Agent 返回了不符合 ACP 约定的消息。"""


class DeliveryError(HubError):
    """消息投递失败，例如目标会话已退出、队列已关闭。"""


class PermissionDenied(HubError):
    """权限策略拒绝执行某项工具调用。"""

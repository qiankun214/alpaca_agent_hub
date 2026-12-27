"""lead 注入适配器：``lead.sock`` 服务、握手绑定、注入渲染与 ``lead/inject`` 下发。

设计见 ``docs/design/runtime_adapters.md`` 5.6–5.7、7.7–7.8 与两个 lead 注入插件设计。
"""

from __future__ import annotations

from agent_hub.lead.injector import (
    DEFAULT_HELLO_TIMEOUT_S,
    LeadConnection,
    LeadInjector,
    LeadSocketServer,
    render_injection,
)

__all__ = [
    "DEFAULT_HELLO_TIMEOUT_S",
    "LeadConnection",
    "LeadInjector",
    "LeadSocketServer",
    "render_injection",
]

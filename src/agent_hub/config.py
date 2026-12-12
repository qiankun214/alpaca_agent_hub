"""配置加载：读取 TOML 并校验成不可变对象。

配置里只放"怎么启动 Agent"，不放密钥；密钥通过环境变量注入（见 .env.example）。
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

from agent_hub.domain import AgentSpec
from agent_hub.errors import ConfigError

_DEFAULT_CONFIG = Path("configs/agents.toml")


@dataclass(frozen=True, slots=True)
class HubConfig:
    """hub 自身与全部 Agent 的配置。"""

    host: str
    mcp_port: int
    token_env: str
    agents: tuple[AgentSpec, ...]

    def agent(self, name: str) -> AgentSpec:
        """按名字取 Agent，不存在时报错。"""
        for spec in self.agents:
            if spec.name == name:
                return spec
        raise ConfigError(f"配置里没有 Agent：{name}")

    @property
    def lead(self) -> AgentSpec:
        """主 Agent；必须恰好一个。"""
        leads = [spec for spec in self.agents if spec.is_lead]
        if len(leads) != 1:
            raise ConfigError(f"必须恰好一个 role=lead 的 Agent，当前 {len(leads)} 个")
        return leads[0]


def load_config(path: str | Path | None = None) -> HubConfig:
    """读取并解析配置文件，默认取仓库内的 configs/agents.toml。"""
    target = Path(path) if path else _DEFAULT_CONFIG
    if not target.is_file():
        raise ConfigError(f"配置文件不存在：{target}")
    with target.open("rb") as handle:
        raw = tomllib.load(handle)

    hub = raw.get("hub") or {}
    agents_raw = raw.get("agents") or {}
    if not agents_raw:
        raise ConfigError("配置里至少需要一个 [agents.<name>] 段")

    agents: list[AgentSpec] = []
    for name, item in agents_raw.items():
        command = item.get("command")
        if not command:
            raise ConfigError(f"Agent {name} 缺少 command")
        agents.append(
            AgentSpec(
                name=name,
                adapter=item.get("adapter", name),
                command=command,
                args=tuple(item.get("args") or ()),
                env=tuple((item.get("env") or {}).items()),
                role=item.get("role", "worker"),
            )
        )

    return HubConfig(
        host=hub.get("host", "127.0.0.1"),
        mcp_port=int(hub.get("mcp_port", 7341)),
        token_env=hub.get("token_env", "AGENT_HUB_TOKEN"),
        agents=tuple(agents),
    )

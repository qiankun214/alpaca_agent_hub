"""Agent 适配器表：把适配器名映射成启动命令。

支持的适配器（命令需按本机实际安装情况核对，见 docs/spec.md 的能力矩阵）：

- ``claude``：``npx -y @agentclientprotocol/claude-agent-acp``
- ``codex``：``npx -y @agentclientprotocol/codex-acp``
- ``gemini``：``gemini --acp``
- ``dsh``：``npx -y @deepseek-ai/dsh-acp``

新增适配器时同步在这里登记，并在 docs/spec.md 的能力矩阵里补一行。
"""

from __future__ import annotations

from agent_hub.domain import AgentSpec

KNOWN_ADAPTERS: dict[str, tuple[str, ...]] = {
    "claude": ("npx", "-y", "@agentclientprotocol/claude-agent-acp"),
    "codex": ("npx", "-y", "@agentclientprotocol/codex-acp"),
    "gemini": ("gemini", "--acp"),
    "dsh": ("npx", "-y", "@deepseek-ai/dsh-acp"),
}


def default_command(adapter: str) -> tuple[str, ...]:
    """取适配器的默认启动命令；未知适配器返回空元组，由调用方报错。"""
    return KNOWN_ADAPTERS.get(adapter, ())


def resolve(spec: AgentSpec) -> tuple[str, ...]:
    """把配置里的 command/args 组装成最终 argv。"""
    if spec.command:
        return (spec.command, *spec.args)
    return default_command(spec.adapter)

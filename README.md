# alpaca_agent_hub

多 Agent 编排中枢：用 ACP（Agent Client Protocol，智能体客户端协议）拉起并指挥编码 Agent 子进程，用 MCP（Model Context Protocol，模型上下文协议）给这些 Agent 提供房间与任务工具，让一个主 Agent 接活、多个 worker 分工。

完整规格见 [docs/spec.md](docs/spec.md)，仓库速查见 [AGENTS.md](AGENTS.md)，文件级一句话架构见 [docs/structure.md](docs/structure.md)。

## 现在能做什么

骨架已就位，可以直接读代码与跑单元测试：

- 领域模型：消息、待办、Agent 描述（`src/agent_hub/domain.py`）
- 配置加载：TOML → 不可变对象，带校验（`src/agent_hub/config.py`）
- 房间服务：发消息、增量拉取、@ 待办闭环（`src/agent_hub/hub/rooms.py`）
- 投递决策：空闲推送 / 运行中拉取（`src/agent_hub/hub/delivery.py`）

尚未实现（按 docs/spec.md 的里程碑推进）：ACP 客户端、MCP 服务端与工具、SQLite 存储、运行时装配与命令行 `run`。

## 快速开始

需要 Linux 或 macOS，已装 `curl`。不需要 root，工具链会装进仓库内的 `.tools/`。

```bash
bash scripts/bootstrap_env.sh        # 装 uv + Python 3.12，并同步依赖
make check                          # 跑 lint 与单元测试
```

日常命令：

```bash
make test      # 单元测试
make fmt       # 格式化
make run       # 启动 hub（P0 完成后可用）
```

## 配置

复制示例并改成本机实际情况：

```bash
cp configs/agents.example.toml configs/agents.toml
cp .env.example .env
```

- `configs/agents.toml`：每个 Agent 怎么启动（命令、参数、环境变量、角色），不入库。
- `.env`：密钥，不入库。
- `configs/agents.toml` 里必须恰好有一个 `role = "lead"` 的主 Agent。

## 默认不占端口

Agent 子进程走 stdio 传输，hub 的 MCP 也默认走 stdio，全流程不监听任何端口。只有显式启用 Streamable HTTP 传输时才监听 `127.0.0.1:7341`（只绑回环地址，需要令牌）。

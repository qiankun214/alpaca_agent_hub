# alpaca_agent_hub

多 Agent 编排中枢：hub 作为常驻进程，通过 ACP（Agent Client Protocol，智能体客户端协议）接入外部 runtime 宿主的多会话入口，为 worker session 建会话、派活，并把状态变化注入 lead session；同时用 MCP（Model Context Protocol，模型上下文协议）向 lead 与 worker session 提供任务与人工决策工具。状态落 SQLite，审计另落文件，不开 TCP 端口。worker 之间的通信不在本项目范围，后续由其他信息模块处理。

完整规格见 [docs/spec.md](docs/spec.md)，仓库速查见 [AGENTS.md](AGENTS.md)，架构视图见 [docs/structure.md](docs/structure.md)，接口见 [docs/top_design.md](docs/top_design.md) 与 [docs/mcp.md](docs/mcp.md)，数据结构见 [docs/datatype.md](docs/datatype.md)，非本期提案见 [docs/proposal.md](docs/proposal.md)。

## 现在能做什么

仓库目前还是早期骨架，与 `docs/` 中的目标设计尚未对齐；实现以 `docs/spec.md` 与 golden 文档为准。当前代码包含配置加载、领域模型、`hub/rooms.py` 与 `hub/delivery.py` 等早期模块（`domain` 中的 Message/Mention、`mcp_server` 的 room 工具、`acp` 的子进程适配、`configs/agents.example.toml` 的启动模板与 P0/P1 注释），以及 ACP/MCP 包骨架；完整编排闭环尚未实现。这些旧模型模块待按新架构清理。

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
make run       # 启动 hub（按目标设计实现后可用）
```

## 配置

hub 配置给出 lead 身份、权限规则、runtime 宿主 ACP 入口与 hub 自身设置；worker profile 由 runtime 宿主预定义并只读提供，hub 只读取与传递，不在 hub 配置里保存 `command` / `args` / `cwd` / `env`。密钥只放 `.env`，不写进配置文件。仓库里的配置示例仍是早期模板，待按新设计调整。

## 默认不占端口（目标设计）

按 `docs/` 的目标设计，hub 的 MCP 工具面只监听本机 Unix 域套接字 `state/run/mcp.sock`（目录 `0700`、文件 `0600`），lead 与 worker session 都通过 `alpaca_agent_hub mcp --stdio` shim 接入；全流程不开 TCP 端口。当前代码尚未实现该传输（见「现在能做什么」）。

# alpaca_agent_hub

多 Agent 编排中枢：hub 作为常驻进程，用 DSH 与 Claude Code 原生 SDK 启动 / 恢复 / 结束 worker 运行时（每个活跃 worker 一个进程）并派活收流，worker 会话绑定 workspace、任务完成后休眠保留会话并可恢复，再把状态变化经本机 lead 注入插件写回用户已有的 lead session；同时用 MCP（Model Context Protocol，模型上下文协议）向 lead 与 worker session 提供任务与人工决策工具。状态落 SQLite，审计另落文件，只开本机 Unix socket，不开 TCP 端口。worker 之间的通信不在本项目范围，后续由其他信息模块处理。

完整规格见 [docs/spec.md](docs/spec.md)，仓库速查见 [AGENTS.md](AGENTS.md)，架构视图见 [docs/structure.md](docs/structure.md)，接口见 [docs/top_design.md](docs/top_design.md) 与 [docs/mcp.md](docs/mcp.md)，数据结构见 [docs/datatype.md](docs/datatype.md)，非本期提案见 [docs/proposal.md](docs/proposal.md)，组件设计见 [docs/design/](docs/design/)。

## 现在能做什么

仓库目前还是早期骨架，与 `docs/` 中的目标设计尚未对齐；实现以 `docs/spec.md` 与 golden 文档为准。当前代码包含配置加载、领域模型，以及 `hub/rooms.py`、`hub/delivery.py`、`acp/` 等旧模块与 ACP/MCP 包骨架；`configs/agents.example.toml` 仍是旧启动模板（`command` / `args` / `env`），待按新架构（hub 配置定义 worker profile、lead 绑定、workspace roots）重写。新架构的 worker 运行时、lead 注入插件、休眠恢复与 MCP 11 工具都尚未实现。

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
make run       # 启动 hub（按目标设计实现后可用；当前 run 子命令尚未实现）
```

目标设计里的 CLI 只有 `alpaca_agent_hub run`（前台启动 hub）与 `alpaca_agent_hub mcp --stdio`（Agent 接入桥）；当前骨架尚未提供 `mcp --stdio`。

## 配置

hub 配置给出 hub 自身设置、lead 运行时与逻辑 `lead_id` 绑定、权限规则、worker profile、允许的 workspace 根目录、进程上限 / 回收宽限期等运行参数。worker profile 由 hub 配置定义，含运行时类型、能力、工具、权限，以及 DSH preset / 模型 / 权限或 Claude SDK 选项的映射；hub 不在 SQLite 建 profile 表。密钥只走环境变量或 `.env`，不写进配置文件、任务描述、SQLite 或审计；lead 运行时的凭据由用户自己的运行时管理。仓库里的配置示例仍是早期模板，待按新设计调整。

## 本机 IPC，不开 TCP 端口（目标设计）

按 `docs/` 的目标设计，hub 只开两个本机 Unix 域套接字：`state/run/mcp.sock` 给 lead / worker session 经 `alpaca_agent_hub mcp --stdio` shim 接入，`state/run/lead.sock` 给 DSH lead 插件或 Claude Code channel 插件连接；目录权限 `0700`、socket 文件 `0600`，全流程不开 TCP 端口。当前代码尚未实现这些传输（见「现在能做什么」）。

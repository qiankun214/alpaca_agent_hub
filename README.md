# alpaca_agent_hub

多 Agent 编排中枢：hub 作为常驻进程，用 `deepseek-harness-sdk` 与 `claude-agent-sdk` 启动 / 恢复 / 结束 worker 运行时（每个活跃 worker 一个进程），按 hub 配置的 worker profile 与 workspace 派活，任务完成后休眠保留会话；再把状态变化经本机 lead 注入插件写回用户已有的 lead session。工具面用 MCP（Model Context Protocol，模型上下文协议）提供 11 个任务与人工决策工具；状态落 SQLite 5 张表，审计另落 JSON Lines，只开 `mcp.sock` 与 `lead.sock` 两个本机 Unix socket，不开 TCP。

完整规格见 [docs/spec.md](docs/spec.md)，仓库速查见 [AGENTS.md](AGENTS.md)，架构视图见 [docs/structure.md](docs/structure.md)，接口见 [docs/top_design.md](docs/top_design.md) 与 [docs/mcp.md](docs/mcp.md)，数据结构见 [docs/datatype.md](docs/datatype.md)，非本期提案见 [docs/proposal.md](docs/proposal.md)，组件设计见 [docs/design/](docs/design/)。

## 现在能做什么

- worker：DSH / Claude Code 原生 SDK worker 适配器，按 worker profile 启动 / 恢复 / 结束 runtime；每个活跃 worker 一个进程；`task.assign` 必带 workspace 并校验允许根；任务完成后等轮次空闲结束进程并置 `hibernated`，会话可恢复。
- 调度：任务队列、在册 worker / profile 选择、休眠复用、取消、轮次与截止超时、权限 / 原生提问超时、启动恢复。
- 工具：MCP 11 个工具（`agent.list`、`user_task.*`、`task.*`、`ask.*`）；`ask.answer` 对权限用 `decision`，对原生提问用逐项 `answers`。
- lead 注入：hub 侧 `lead.sock` 服务已实现；DSH lead 插件与 Claude Code channel 插件是 lead 运行时侧组件，不在本 Python 包内，需在用户运行时安装 / 配置。
- 持久化与审计：SQLite 5 张表（`user_tasks`、`tasks`、`task_events`、`lead_triggers`、`agents`）、审计哈希链、脱敏与只追加；hub 启动把在途任务置失败、休眠会话置可恢复。
- 已移除旧 ACP 宿主模型；worker 进程治理（容量、pid / 孤儿清理、回收宽限）不在本期，见 [proposal.md](docs/proposal.md)。

## 快速开始

需要 Linux 或 macOS，已装 `curl`。不需要 root，工具链会装进仓库内的 `.tools/`。

```bash
bash scripts/bootstrap_env.sh        # 装 uv + Python 3.12，并同步依赖
cp configs/hub.example.toml configs/hub.toml   # 按本机修改 lead、worker profile、workspace 根与 env_refs
make check                          # lint + 单元测试
make run                            # 启动 hub（默认读 configs/hub.toml）
uv run pytest -m integration        # 集成测试
```

worker profile 的 `env_refs` 只写环境变量名；对应的 `DEEPSEEK_API_KEY` / `ANTHROPIC_API_KEY` 等值从 hub 环境或仓库根 `.env` 读取，不写入配置、SQLite、审计或日志。DSH worker 还需可用的 `DSH_HOME`（可在 profile 的 `dsh.options.dsh_home` 指定）；Claude worker 需要 Claude Code 认证。lead 注入插件由用户自己的 DSH / Claude Code 运行时启动并异步连接 `state/run/lead.sock`。

## 本机 IPC，不开 TCP 端口

hub 只开两个本机 Unix 域套接字：`state/run/mcp.sock` 给 lead / worker session 经 `alpaca_agent_hub mcp --stdio` shim 接入，`state/run/lead.sock` 给 DSH lead 插件或 Claude Code channel 插件连接；目录权限 `0700`、socket 文件 `0600`，全流程不开 TCP 端口。worker 的 MCP shim 由 worker 适配器在启动 / 恢复 runtime 时注入；lead 的 MCP 配置由用户自己按其运行时写入。

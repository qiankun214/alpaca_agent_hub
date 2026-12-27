# alpaca_agent_hub

多 Agent 编排中枢：hub 作为常驻进程，通过 ACP（Agent Client Protocol，智能体客户端协议）接入外部 runtime 宿主的多会话入口，为 worker session 建会话、派活，并把状态变化注入 lead session；同时用 MCP（Model Context Protocol，模型上下文协议）向 lead 与 worker session 提供任务与人工决策工具。状态落 SQLite，审计另落文件，不开 TCP 端口。worker 之间的通信不在本项目范围。

完整规格见 [docs/spec.md](docs/spec.md)，仓库速查见 [AGENTS.md](AGENTS.md)，架构视图见 [docs/structure.md](docs/structure.md)，接口见 [docs/top_design.md](docs/top_design.md) 与 [docs/mcp.md](docs/mcp.md)，数据结构见 [docs/datatype.md](docs/datatype.md)，非本期提案见 [docs/proposal.md](docs/proposal.md)。

## 现在能做什么

本期功能已按 golden 文档实现：

- 用户任务：`user_task.open` / `user_task.finish`，完整原文不截断；
- worker session 调度：`agent.list` 与 6 个 `task.*` 工具，六态任务状态机，在册、空闲、能力覆盖、一个 session 一个任务四项校验；点名 profile 时复用同 profile 空闲 session，没有才请求宿主创建；
- lead 状态变化注入：`lead_triggers` → `LeadNotice` → 已有 lead session 的 ACP `session/prompt`；忙或不可用时留队列；
- 权限与人工确认：四档策略、权限与 elicitation 共用待决策、`ask.pending` / `ask.answer`、超时按拒绝并置 `blocked`；
- MCP 共 11 个工具，SQLite 共 5 张表，审计写 `state/audit/audit.jsonl` 哈希链；
- MCP 只监听本机 Unix 域套接字 `state/run/mcp.sock`（目录 `0700`、文件 `0600`），lead 与 worker 都经 `alpaca_agent_hub mcp --stdio` shim 接入。

仓库不再包含旧骨架中的房间、群聊与消息投递模型。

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
make run       # 启动 hub（默认读 configs/hub.toml）
uv run pytest -m integration       # 集成测试（本地假宿主，不依赖真实模型）
```

`make run` 读取 `--config` 指定的 TOML（默认 `configs/hub.toml`）。从 [configs/hub.example.toml](configs/hub.example.toml) 复制一份并填好 `runtime_host.acp_entry` 与本机 lead 身份。

## 配置与宿主入口

hub 配置只包含自身设置、lead 身份、权限规则与 runtime 宿主 ACP 入口；不接受 `command` / `args` / `cwd` / `env` 或 worker 启动配置。worker profile 由 runtime 宿主只读提供。

默认宿主适配器是 `agent_hub.acp.host.UnixSocketHostAdapter`：`runtime_host.acp_entry` 写 `unix:/path/to/host.sock`（或直接写 socket 路径）。连接后按一行一个 JSON-RPC 2.0 对象通信；除 ACP 的 `initialize` / `session/new` / `session/prompt` / `session/cancel` / `session/close` 外，宿主还需回应：

- `host/binding`：返回 `lead_session`（`session_id`、`agent_id`、可选 `capabilities`）与 `worker_profiles`（每项含 `name`、`capabilities`、`tools`、`permissions`）；
- 宿主主动推送 `session/update`、`session/request_permission`、`elicitation/create` 与 `session/closed` 通知。

运行时宿主负责承载 lead session 与 worker session、决定 worker 的工作目录/环境/工具/权限；hub 不启动、停止或回收 runtime 进程，也不创建或关闭 lead session。

## MCP shim

`alpaca_agent_hub mcp --stdio` 只连 socket、发 `hub/hello`、逐行转发；stdout 只输出协议帧，诊断写 stderr。身份由宿主配置或命令行传入，优先级为命令行 > 环境变量：

```bash
ALPACA_AGENT_HUB_SOCKET=state/run/mcp.sock
ALPACA_AGENT_HUB_AGENT_ID=lead-main
ALPACA_AGENT_HUB_ROLE=lead
ALPACA_AGENT_HUB_CLIENT=alpaca_agent_hub/0.1.0
```

worker shim 的 `agent_id` 由 hub 在 `session/new` 时注入，worker profile 名只用于点名，不能作为身份。`hub/hello` 成功后 shim 不自动重连；hub 重启后需要宿主重新建立连接。

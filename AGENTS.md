# AGENTS.md

alpaca_agent_hub：多 Agent 编排中枢。规格与工程约定见 [docs/spec.md](docs/spec.md)，本文件只做速查。

## 缩写

| 缩写 | 全称 | 含义 |
| --- | --- | --- |
| ACP | Agent Client Protocol | 编辑器指挥 Agent 的 JSON-RPC 协议，hub 当客户端 |
| MCP | Model Context Protocol | Agent 调工具的协议，hub 当工具服务器 |
| hub | — | 本项目进程，同时是 ACP 客户端、MCP 服务器与状态持有者 |
| lead session | — | runtime 宿主中的用户对话会话，唯一用户接口；hub 不托管、不创建它 |
| worker session | — | runtime 宿主中的执行会话，按宿主预定义的 worker profile 创建或复用 |
| session | 会话 | 一个 Agent 的 ACP 对话句柄；lead 与 worker 都是同一 runtime 中的 session |
| turn | 轮次 | 一次 prompt 到返回的全过程 |
| task | 任务 | 一次交付契约：目标、验收标准、截止时间与六态状态机 |
| user task | 用户任务 | lead 通过 `user_task.open` 登记的用户原始任务；子任务通过 `user_task_id` 归属它 |
| lead trigger | lead 触发 | worker 终态或待决策时写入队列、经 ACP `session/prompt` 注入 lead 的状态变化 |
| worker profile | worker 画像 | runtime 宿主预定义的只读画像（名称、能力、工具、权限）；hub 只读取与传递 |

## 架构四句

1. hub 是常驻中枢进程，不启动、不停止、不托管 runtime 进程；它通过 ACP 连接外部 runtime 宿主的**多会话入口**，lead session 由宿主提供，worker session 按宿主 worker profile 请求创建或复用。
2. 下行 ACP 派活收流（`session/new(profile)`、`session/prompt`、`session/cancel`、`session/close`），上行 MCP 工具（本期 11 个：`agent.list`、`user_task.*`、`task.*`、`ask.*`）；状态变化由 hub 写入 `lead_triggers`，再经 ACP `session/prompt` 注入 lead session。
3. 派给谁由 lead 定（先 `agent.list` 看在册 worker session 与宿主 worker profile），调度核心只校验「在册、空闲、能力覆盖、一个 worker session 一个任务」并下发，不替 lead 选人。
4. 任务以 `task.complete` 为完成，不以轮次结束为准；截止或轮次超时、或 session 丢失时任务置 `failed` 并写 lead 触发，权限 / elicitation 超时按拒绝并 `session/cancel` 后置 `blocked`；改派由 lead 决定，worker 之间通信不在本项目范围。

## 文档地图

| 文档 | 写什么 |
| --- | --- |
| [docs/structure.md](docs/structure.md) | 架构视图：部件、通道、一次用户任务链路、权限与审计 |
| [docs/top_design.md](docs/top_design.md) | 组件间数据类型与接口、设计约束、错误码与配额 |
| [docs/mcp.md](docs/mcp.md) | MCP 11 个工具的逐项契约 |
| [docs/datatype.md](docs/datatype.md) | SQLite 表 `user_tasks` / `tasks` / `task_events` / `lead_triggers` / `agents` 与索引 |
| [docs/spec.md](docs/spec.md) | 系统规格与工程约定 |
| [docs/proposal.md](docs/proposal.md) | 非本期提案（外部事件、进度、看板、运维、容灾、独立 ACP 子进程 worker 等） |
| [docs/design/](docs/design/) | 组件级设计 |

## 目录

本期功能已实现；下表的模块职责与 `docs/` 中的目标设计一致，README 给出了启动、宿主入口与 shim 用法。旧的房间、群聊与消息投递模块已移除。

| 路径 | 放什么 |
| --- | --- |
| `src/agent_hub/` | Python 包主体：领域模型、配置、异常、审计、存储、装配与命令行入口 |
| `src/agent_hub/acp/` | ACP 客户端与权限策略：连接 runtime 宿主多会话入口、派活、收流、权限 |
| `src/agent_hub/hub/` | 编排核心：任务账本、注册表、调度核心 |
| `src/agent_hub/mcp_server/` | MCP 工具面、Unix socket 传输与 11 个工具 |
| `tests/unit/` | 纯逻辑测试，不碰网络与子进程 |
| `tests/integration/` | 真实进程测试，打 integration 标记 |
| `configs/` | 本机配置示例：示例入库，实际配置不入库 |
| `scripts/` | 开发脚本（环境引导等） |
| `docs/` | 规格、架构、接口与组件设计文档 |
| `.github/workflows/` | CI：lint 与单测 |

## 命令

```bash
bash scripts/bootstrap_env.sh   # 装 uv + Python 3.12 到 .tools/
make check                      # lint + 单测
make run                        # 启动 hub（默认读 configs/hub.toml）
```

依赖只走 uv，禁 conda；密钥只放 `.env`。

## Git 与分支

- `main` 只放发布版本，`dev` 是集成分支；两者都**禁止直接提交**，也禁止在本地把它们互相合并。
- 新功能从 `dev` 切 `feature/<短描述>` 或 `fix/<短描述>`；每个 Agent 会话单独开 worktree：`git worktree add .worktrees/<分支名> -b <分支名> origin/dev`。
- 任务验收通过（文档定稿、功能过测）才 push 并向 `dev` 提 MR，一个 MR 只装一个任务；中途只在本地提交。
- 提 MR 用 `uv run python scripts/gitea_mr.py create <分支> --base dev`；令牌只放仓库根 `.env` 的 `GITEA_TOKEN`。
- 只有 `dev` 能向 `main` 提 MR 发布，`main` 不接受其它来源的合并。
- 提交信息中文，首行写改了什么、正文补为什么；提交前 `make check` 通过。
- **不 force push**，不改写已推送历史，不删远端分支。
- 助手可自行判断建分支、提交、push 与提 MR；合并一律由维护者在 Gitea 上操作。

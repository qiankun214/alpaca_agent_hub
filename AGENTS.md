# AGENTS.md

alpaca_agent_hub：多 Agent 编排中枢。规格与工程约定见 [docs/spec.md](docs/spec.md)，本文件只做速查。

## 缩写

| 缩写 / 术语 | 全称 | 含义 |
| --- | --- | --- |
| SDK | deepseek-harness-sdk / claude-agent-sdk | 拉起、恢复、结束 worker 运行时 |
| MCP | Model Context Protocol | Agent 调工具的协议，hub 当服务器 |
| hub | — | 本项目进程：管 worker 运行时、任务与触发；MCP 服务器与 lead 注入客户端 |
| lead session | — | 用户已有的 DSH / Claude Code 会话，唯一用户接口；hub 不创建、不托管 |
| lead 注入插件 | — | lead 运行时侧的 DSH 插件或 Claude Code channel 插件，只写 `LeadInjection` |
| worker session | — | hub 用 SDK 拉起并登记，绑定 profile 与 workspace，同时只持一个任务 |
| worker 适配器 | — | hub 内封装 DSH / Claude SDK：进程、prompt、权限与原生提问 |
| hibernated | — | runtime 进程已结束但会话可恢复（`hibernated=true`） |
| task | 任务 | 交付契约：目标、验收、截止、workspace 与六态状态机 |
| user task | 用户任务 | lead 用 `user_task.open` 登记的原始任务；子任务按 `user_task_id` 归属 |
| lead trigger | lead 触发 | worker 终态或待决策时入 `lead_triggers`，经插件写进 lead |
| worker profile | worker 画像 | hub 配置的运行时类型、能力、工具、权限与 SDK 映射；不落库 |

## 架构四句

1. hub 是常驻中枢进程，用 DSH / Claude Code 原生 SDK 启动、恢复与结束 worker 运行时；每个活跃 worker 一个进程，worker profile 由 hub 配置定义；lead session 是用户已有会话，hub 不创建、不托管它。
2. 派活收流走对应 SDK 的 worker 适配器，工具走 MCP（11 个：`agent.list`、`user_task.*`、`task.*`、`ask.*`）；`task.assign` 必带 `workspace` 并校验允许根目录，worker 会话绑定 workspace、可跨 `user_task` 复用；hub 只开 `mcp.sock`、`lead.sock`，不开 TCP。
3. 派给谁由 lead 定（`agent.list` 看在册 worker 与 hub 配置的 profile），调度核心只校验在册、空闲（含休眠）、能力覆盖、一个 worker 一个任务、workspace 相同，不替 lead 选人；点名 profile 时复用同 profile、同 workspace 的空闲 / 休眠 worker，没有才拉起；lead 触发经 DSH lead 插件或 Claude Code channel 插件写进 lead session，accepted / 写入即 delivered，无处理确认与 conflict。
4. 任务以 `task.complete` 为完成，轮次结束不算；完成后等空闲结束进程并置 `hibernated`，会话可恢复；恢复失败 worker `offline`、任务 `failed` 并触发 lead；hub 重启不恢复在途任务（`running` / `blocked` 置 `failed`、`queued` 不自动派发），保留休眠会话与未投递触发；权限 / 原生提问走适配器（DSH `approval/request` + `tool/call`、Claude `can_use_tool`），不做通用 elicitation；改派由 lead 决定，worker 间通信不在本项目范围。

## 文档地图

| 文档 | 写什么 |
| --- | --- |
| [docs/structure.md](docs/structure.md) | 架构视图：部件、通道、用户任务链路、休眠恢复、权限与审计 |
| [docs/top_design.md](docs/top_design.md) | 组件间数据类型与接口、设计约束、错误码与配额 |
| [docs/mcp.md](docs/mcp.md) | MCP 11 个工具的逐项契约 |
| [docs/datatype.md](docs/datatype.md) | SQLite 表 `user_tasks` / `tasks` / `task_events` / `lead_triggers` / `agents` 与索引 |
| [docs/spec.md](docs/spec.md) | 系统规格与工程约定 |
| [docs/proposal.md](docs/proposal.md) | 非本期提案（外部事件、进度、看板、运维 / 容灾、通用 elicitation、图片输入、远程 / 多机、Claude Code channel 权限中继 / 双向回复等） |
| [docs/design/](docs/design/) | 组件设计（`runtime_adapters.md`、两个 lead 注入插件等） |

## 目录

当前 dev 代码仍是旧 ACP 宿主模型的实现，尚未迁移到本分支 `docs/` 的原生 SDK 目标；下表按目标设计列模块（`runtime/`、`lead/` 未实现），实现以 `docs/` 为准。

| 路径 | 放什么 |
| --- | --- |
| `src/agent_hub/` | 包主体：领域模型、配置、异常、日志、命令行入口 |
| `src/agent_hub/runtime/` | 目标设计：worker 适配器（DSH / Claude SDK，启动 / 恢复 / 结束、派活、权限与原生提问） |
| `src/agent_hub/lead/` | 目标设计：lead 注入适配器与 `lead.sock` 桥接 |
| `src/agent_hub/hub/` | 编排核心：注册表、调度、任务账本、存储 |
| `src/agent_hub/mcp_server/` | MCP 服务端与工具目录 |
| `src/agent_hub/acp/` | 当前旧 ACP 宿主接入实现，待按新架构迁移 |
| `tests/unit/` | 纯逻辑测试，不碰网络与真实 SDK / 子进程 |
| `tests/integration/` | 真实进程 / SDK 测试，打 integration 标记 |
| `configs/` | 本机配置示例（目标配置待调整）；实际配置不入库 |
| `scripts/` | 开发脚本（环境引导等） |
| `docs/` | 规格、架构、接口与组件设计文档 |
| `.github/workflows/` | CI：lint 与单测 |

## 命令

```bash
bash scripts/bootstrap_env.sh   # 装 uv + Python 3.12 到 .tools/
make check                      # lint + 单测
make run                        # 启动 hub（默认读 configs/hub.toml；当前为旧 ACP 版本）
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

# AGENTS.md

alpaca_agent_hub：多 Agent 编排中枢。规格与工程约定见 [docs/spec.md](docs/spec.md)，本文件只做速查。

## 缩写

| 缩写 | 全称 | 含义 |
| --- | --- | --- |
| ACP | Agent Client Protocol | 编辑器指挥 Agent 的 JSON-RPC 协议，hub 当客户端 |
| MCP | Model Context Protocol | Agent 调工具的协议，hub 当工具服务器 |
| hub | — | 本项目进程，同时是 ACP 客户端与 MCP 服务器 |
| lead | 主 Agent | 唯一面向用户，拆任务、派活、汇总 |
| worker | 工作 Agent | 执行子任务的独立子进程 |
| session | 会话 | 一个 worker 的 ACP 对话句柄 |
| turn | 轮次 | 一次 prompt 到返回的全过程 |
| room | 房间 | hub 应用层的消息空间 |
| mention | 待办 | 带截止时间的 @，必须 reply 闭环 |

## 架构四句

1. 每个 Agent 是 hub 拉起的子进程，stdio 传输，全流程不监听端口。
2. 下行用 ACP（prompt 派活、update 收进度），上行用 MCP 工具（发消息、领任务、交结果）。
3. 投递双通道：Agent 空闲就推送，运行中则在它下次调工具时随结果附带未读。
4. @ 是待办不是通知，必须 `room.reply` 闭环，过期由 lead 改派。

## 目录

| 路径 | 放什么 |
| --- | --- |
| `src/agent_hub/` | Python 包主体：领域模型、配置、异常、日志、命令行入口 |
| `src/agent_hub/acp/` | ACP 客户端：拉起、派活、收流、权限 |
| `src/agent_hub/hub/` | 编排核心：注册表、房间、投递、调度、存储 |
| `src/agent_hub/mcp_server/` | MCP 服务端与工具目录 |
| `tests/unit/` | 纯逻辑测试，不碰网络与子进程 |
| `tests/integration/` | 真实进程测试，打 integration 标记 |
| `configs/` | Agent 启动配置：示例入库，本机实际配置不入库 |
| `scripts/` | 开发脚本（环境引导等） |
| `docs/` | 规格说明等文档 |
| `.github/workflows/` | CI：lint 与单测 |

## 命令

```bash
bash scripts/bootstrap_env.sh   # 装 uv + Python 3.12 到 .tools/
make check                      # lint + 单测
make run                        # 启动 hub
```

依赖只走 uv，禁 conda；密钥只放 `.env`；提交前看 spec 的检查清单。

## Git 与分支

- `main` 只放发布版本，`dev` 是集成分支；两者都**禁止直接提交**，也禁止在本地把它们互相合并。
- 新功能从 `dev` 切 `feature/<短描述>` 或 `fix/<短描述>`；每个 Agent 会话单独开 worktree：`git worktree add .worktrees/<分支名> -b <分支名> origin/dev`。
- 功能完成后 push 分支，在 Gitea 上向 `dev` 提 MR（Merge Request，合并请求），由维护者审阅合并。
- 提 MR 用 `uv run python scripts/gitea_mr.py create <分支> --base dev`；令牌只放仓库根 `.env` 的 `GITEA_TOKEN`。
- 只有 `dev` 能向 `main` 提 MR 发布，`main` 不接受其它来源的合并。
- 提交信息中文，首行写改了什么、正文补为什么；提交前 `make check` 通过。
- **不 force push**，不改写已推送历史，不删远端分支。
- 助手可自行判断建分支、提交、push 与提 MR；合并一律由维护者在 Gitea 上操作。

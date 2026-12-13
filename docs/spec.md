# alpaca_agent_hub 规格说明（spec）

> 状态：本文是早期完整规格，保留问题背景与工程约定；其中「房间 / 待办 / `waiting_reply`」与「审计落 `events` 表」已被 [structure.md](structure.md)、[top_design.md](top_design.md) 与 [docs/design/](design/) 取代，行为契约以这三者为准。
> 本文件是这套系统的规格：要做什么、为什么这么设计、边界在哪、工程约定是什么。
> 面向实现者与被派进仓库写代码的 AI 助手。仓库速查见 AGENTS.md，怎么跑起来见 README.md。
> 本文分两部分：前半是系统规格（架构与行为契约），末尾一节是工程约定（环境、命令、分层、编码、测试、变更纪律）。

## 一句话

alpaca_agent_hub 是一个多 Agent 编排中枢：它把若干个异构编码 Agent（Claude Code、Codex、Gemini CLI、DeepSeek Harness 等）拉成子进程，由一个主 Agent 接用户任务、拆解后派给 worker，各成员之间通过 hub 中转的消息房间协作。

## 术语

先统一说法，后文不再重复解释。

| 术语 | 含义 |
| --- | --- |
| ACP（Agent Client Protocol，智能体客户端协议） | 编辑器与编码 Agent 之间的 JSON-RPC 2.0 协议。编辑器负责界面与权限，Agent 负责推理与动手。 |
| MCP（Model Context Protocol，模型上下文协议） | Agent 调用外部工具的标准协议。工具由服务器提供，Agent 通过 JSON-RPC 调用。 |
| hub | 本项目。它同时是 ACP 客户端（拉起并指挥 Agent）和 MCP 服务器（给 Agent 提供协作工具）。 |
| 主 Agent（lead） | 唯一一个面向用户的 Agent，负责理解需求、拆解任务、分派与汇总。 |
| worker | 被主 Agent 指派干活的下游 Agent，一个 worker 对应一个独立进程与独立会话。 |
| 会话（session） | ACP 里的对话句柄。一个 worker 进程可以持有多个会话，本项目按「一个 worker 一个常驻会话」使用。 |
| 轮次（turn） | 一次 `session/prompt` 请求到该请求结束的完整过程，期间 Agent 通过通知流式报告进度。 |
| 房间（room） | hub 自己实现的消息空间，成员是 Agent。房间不属于 ACP，是应用层概念。 |
| 待办（mention） | 一条「@ 某人并要求回复」的消息派生出的记录，带截止时间与状态，必须被 `room.reply` 闭环。 |
| 投递（delivery） | hub 把消息送到 Agent 手里的动作，分推送与拉取两种通道。 |

## 这件事要解决什么

单个 Agent 受限于一次会话的上下文与一次只能干一件事：调研、改代码、跑测试、写文档串行做，任何一步长了都会挤爆上下文。可行的分工是：主 Agent 只做规划与验收，具体工作分给多个各管一段的 worker，worker 之间通过 hub 互相递话。

于是 hub 必须回答四个问题：

1. 怎么启动一个 Agent，并让它听话地开始干活？
2. 怎么在它跑着的时候把新消息送到它手里？
3. 多个 Agent 怎么互相说话，而不互相打断？
4. 权限、凭据、上下文怎么隔离，出问题怎么查？

## 不做的事

明确排除，避免范围漂移：

- 不做编辑器插件。hub 是进程级编排器，用户通过 CLI 或主 Agent 的对话界面交互。
- 不自研模型能力。hub 只调度，不推理。
- 不做通用工作流引擎（DAG、条件分支、重试编排）。任务模型只到「派活—回报」这一层。
- 第一阶段不做跨机器集群。所有 Agent 与本机 hub 通信。
- 不做 Agent 之间的自由对话。所有消息经 hub 落库、排序、限流。

## 协议分工

一句话：**下行用 ACP，上行用 MCP**。

| 方向 | 协议 | 用到的原语 | 为什么是它 |
| --- | --- | --- | --- |
| hub → Agent（派活、打断、收进度） | ACP | `initialize`、`session/new`、`session/prompt`、`session/cancel`、`session/update` 通知、`session/request_permission` | ACP 就是为「客户端指挥 Agent」设计的，有会话、有轮次、有流式事件、有取消与权限协商。 |
| Agent → hub（收发消息、领任务、交结果） | MCP | 工具调用 | Agent 侧唯一稳定的「主动动作」是调工具。MCP 已经是所有主流 Agent 的标配，接一次全线可用。 |

两者不可互换，原因是硬性的：

- ACP 没有「Agent 主动给客户端发一条自由消息」的原语。Agent 到客户端只有会话更新、权限请求、文件与终端操作、elicitation 这几类，全部绑定在当前轮次上。
- MCP 没有「派活给另一个 Agent」的原语，它只有工具调用，谁在跑、跑多久、要不要取消都不归它管。

所以 hub 的位置是：对 Agent 是 MCP 服务器，对 Agent 进程是 ACP 客户端，对人（可选）是一个 ACP Agent。

## 进程与端口

- 每个 Agent 是 hub 拉起的一个子进程，默认用 stdio 传输：一行一条 JSON，hub 写它的标准输入、读它的标准输出。**这种情况下不需要任何端口。**
- hub 的 MCP 服务有两种形态：
  - stdio：每个 Agent 子进程各连一份，进程内直连，不需要端口。这是默认形态。
  - Streamable HTTP：hub 起一个 HTTP 服务，多个 Agent 共享连接，需要端口（默认 `127.0.0.1:7341`，只绑回环地址）。
- 结论：**纯 stdio 部署没有端口；只有显式配置 HTTP 传输或让远程 Agent 接入时才需要端口。**

端口相关的约定写在这里，实现时不得擅自扩大监听范围：

- 只绑 `127.0.0.1`，不绑 `0.0.0.0`。
- 请求必须带令牌，令牌从环境变量读取（配置项 `token_env`），不落配置文件。
- 端口被占用时直接报错退出，不自动换端口，避免 Agent 连错地方。

## 会话生命周期

一个 worker 从生到死的过程：

1. **拉起**：按 `configs/agents.toml` 里的 `command`/`args`/`env` 启动子进程，继承 hub 的工作目录与环境。
2. **握手**：发 `initialize`，拿到对端支持的 `agentCapabilities`（会话恢复、图片输入、MCP 传输方式、权限等）。能力不足的项按能力矩阵降级。
3. **建会话**：`session/new`，把 hub 的 MCP 服务地址通过 `mcpServers` 注入，同时注入工作目录与系统提示（若对端支持）。
4. **派活**：`session/prompt` 发出任务；期间对端通过 `session/update` 推送文本增量、工具调用、计划等事件，hub 归一化后落库并发给订阅者。
5. **收尾**：轮次结束，读 `stopReason` 判断是正常完成、被取消、还是触顶（token 或轮次上限）。
6. **复用或关闭**：会话可复用则保持空闲；`session/close` 只回收会话，进程由调度器随后调进程管理 `stop`。异常退出时清理队列与占位，并在注册表里标记。

`session/load` 与 `session/resume` 只在握手声明支持时使用；不支持就退化为「新一轮 + 摘要上下文」，不假设任何 Agent 能记住上次会话。

## 投递模型

这是本项目最容易踩坑的地方。ACP 的约束是：**一个会话同一时刻只有一个进行中的轮次，且运行中无法插入新消息。**

因此 hub 用双通道：

| Agent 状态 | 有未读消息时 | 做法 |
| --- | --- | --- |
| 空闲（idle） | 推送（push） | hub 调 `session/prompt`，把消息渲染成一段新的输入，开一个新轮次。 |
| 运行中（running） | 拉取（pull） | 消息进队列，等该 Agent 下一次调 MCP 工具时，随工具结果附带返回未读快照。 |
| 已退出（exited） | 不投递 | 标记待办超时，交回主 Agent 决定改派。 |

配套规则：

- **单会话串行**：每个 Agent 一条队列一把锁，排队期间状态是 `queued`。
- **工具结果带未读**：所有 MCP 工具返回里都带 `unread` 快照，保证运行中的 Agent 每调一次工具就顺带收一次信。另有 `room.next(timeout)` 做长轮询，让闲着的 Agent 主动等消息。
- **不重复投递**：落地前记账，推送成功后清空未读；推送失败退回队列并计数，超过阈值改派或报错。
- **节流**：空闲推送合并同房间短时间内的多条消息，避免连开多个轮次。

## 任务模型

任务（task）是主 Agent 与 worker 之间的契约，与「消息」不同：消息是对话，任务是要交付结果的工作单。

状态机：

```
queued → running → waiting_reply → done
                 ↘ failed
   ↘ cancelled
```

- `queued`：已创建，尚未开始。
- `running`：worker 正在执行，hub 已建立轮次。
- `waiting_reply`：worker 需要信息，挂起等回复；回复到达后回到 `running`。
- `done` / `failed` / `cancelled`：终态。

判定规则：**任务是否完成以 `task.complete` 工具调用为准，不以「轮次结束」为准。** 轮次结束但没交结果，说明 worker 只是停下来等指令，任务仍然在 `running`。

## 房间与待办

房间是应用层概念，ACP 不提供，全部由 hub 实现。

消息信封字段：

| 字段 | 说明 |
| --- | --- |
| `seq` | 房间内自增序号，单调递增，用作增量拉取的游标 |
| `room` | 房间标识 |
| `sender` | 发送者 Agent 名 |
| `recipients` | 收件人列表，空表示广播 |
| `kind` | `inform`（告知）/ `request`（请求）/ `reply`（回复） |
| `text` | 正文 |
| `requires_reply` | 是否要求回复，只有 `request` 可以为真 |
| `refs` | 引用的任务号、消息号或文件路径 |
| `ts` | 时间戳，统一 UTC |

@ 的语义是**待办，不是通知**：

- 一条 `requires_reply = true` 的定向消息，会为每个收件人生成一条待办，带截止时间。
- 收件人必须用 `room.reply(mention_id, text)` 闭环；过期未回，待办标记 `expired`，主 Agent 可以改派。
- 广播不带 `requires_reply`，避免「对所有人喊话等于没人负责」。

上下文策略：

- Agent 拿到的不是全量历史，而是「摘要 + 自上次游标以来的增量」。增量用 `since_seq` 拉取。
- 摘要由 hub 侧生成或由 `room.history` 的摘要模式提供，不在每条消息里重复推送，避免上下文膨胀。
- **防回声**：Agent 自己发的消息不回投给它自己；同一轮次内不重复注入相同消息。

## 权限与安全

- **默认拒绝**：对 `session/request_permission` 的应答，未配置的一律拒绝。放行规则是「工具名 + 路径前缀」白名单（见 `acp/permissions.py`）。
- **升级给人**：放行规则判不了的（首次出现的工具、越出任务目录的写、`git push`）不硬猜，转给 lead 转述给用户；用户的决定经 `ask.answer` 回填，超时（默认 180 秒，从升级起算）按拒绝处理，任务置 `blocked`。
- **可配置的自治档**：`[permissions] escalation` 取 `lead_first`（lead 先判，判不了再问用户）、`user_direct`（直接问用户）、`deny`（一律拒绝）；`lead_autonomy` 列出允许 lead 自行放行的类别，默认只有读路径、工作目录写、跑测试。硬性危险清单不受配置放宽。
- **决策留痕**：每次权限决定记 `decision_source`（规则 / lead / 用户 / 超时），lead 自治决策须附一句理由。
- **worker 不直接问用户**：elicitation 与权限请求走同一条升级通道，用户只与 lead 对话；worker 的自由文本不得原样呈现给用户。
- **凭据只走环境变量**：密钥写在 `.env` 或宿主环境里，spawn 子进程时按需透传；不出现在配置文件、任务描述、消息正文、日志里。
- **工作目录隔离**：每个 worker 限定在自己的工作目录下，文件写入类工具只放行该目录及其子目录。
- **提示注入**：worker 的输出是不可信数据。主 Agent 把 worker 结论转述给用户或其他 worker 时，要标明来源与可信度，不得把 worker 文本当作指令执行。
- **审计**：每次工具调用、每次权限决策都写审计（独立 JSON Lines 目录，见 [design/audit_log.md](design/audit_log.md)），便于事后归因；不再落 SQLite `events` 表。

## 持久化

SQLite 单文件，表结构见 `hub/store.py` 的模块文档。要点：

- 消息表按 `seq` 自增主键，天然有序；增量查询走 `room + seq` 索引。
- 任务表记录创建者、执行者、状态、结果，是归因的唯一依据。
- 事件表只追加不修改，用于回放与排查。
- 单连接、事务内批量写；读多写少时不引连接池。

## 能力矩阵

不同 Agent 对 ACP 的支持程度不同，实现时按对端声明的能力降级，不做硬编码假设。

| 能力 | Claude 适配器 | Codex 适配器 | Gemini CLI | DSH |
| --- | --- | --- | --- | --- |
| 认证方式 | 订阅登录或 API key | API key 或订阅 | 登录或 API key | API key |
| 会话恢复 | 支持 | 视版本 | 支持 | 待核对 |
| 权限请求 | 支持 | 支持 | 支持 | 待核对 |
| 图片输入 | 支持 | 视模型 | 支持 | 待核对 |
| MCP 传输 | stdio / HTTP | stdio | stdio | stdio |
| 流式更新 | 支持 | 支持 | 支持 | 支持 |

降级原则：能力矩阵里标「待核对」的项，在握手后用实际返回的能力值判定；缺什么就关掉什么功能，并在日志里记一条，不静默失败。

## 里程碑

- **P0 单工人闭环**：配置加载、拉起一个 worker、建会话、派活、收流式文本、结束回收。验收：命令行能派一个只读任务并打印完整回复。
- **P1 多工人与任务台账**：任务表、状态机、结果汇总、失败重试。验收：一个任务派给两个 worker，结果都能回到主 Agent。
- **P2 房间与 @**：房间、消息落库、增量拉取、待办闭环、双通道投递。验收：两个 worker 在一个房间里就同一问题互相递话，不串话不打断。
- **P3 安全与可观测**：权限白名单、审计事件、HTTP 传输与令牌校验、日志脱敏。验收：越权工具调用被拒绝并留痕。

## 失败模式与对策

| 失败模式 | 表现 | 对策 |
| --- | --- | --- |
| 回声 | 消息反复回投给发送者，轮次停不下来 | 发送者排除 + 同轮去重 |
| 死锁 | 两个 worker 互相等对方回复 | 待办带截止时间，超时由主 Agent 裁决 |
| 串话 | 消息串到别的房间或别的会话 | 投递前校验成员关系与游标 |
| 抢话 | 同一会话并发 prompt 导致协议报错 | 应用层串行队列，队列满时拒绝而非排队 |
| 上下文膨胀 | 每条消息都带全量历史 | 摘要 + 增量拉取 |
| 孤儿进程 | hub 退出后子进程还在跑 | 进程组管理，退出时统一回收 |
| 归因丢失 | 出了问题不知道谁干的 | 任务表 + 事件表，工具调用记录发送者 |
| 重复投递 | 同一条消息被推送两次 | 推送前记账，成功后清未读 |

## 代码结构与依赖方向

```
cli / __main__
   ↓
mcp_server（MCP 工具）      acp（ACP 客户端）
   ↓                          ↓
hub（注册表、房间、调度、投递、存储）
   ↓
domain（纯数据） + errors
```

规则：依赖只能向下，`domain` 不 import 任何项目内模块，`hub` 不 import `acp` 与 `mcp_server`。细节见本文末的工程约定。

## 开放问题

- 主 Agent 被打断时（用户插话），正在跑的 worker 是继续跑还是取消？当前倾向前者，取消权交给主 Agent 判断。
- 房间历史摘要由谁生成：hub 侧的小模型、主 Agent、还是按条数截断？P2 前定。
- 是否引入 ACP 的 v2 异步 prompt（提交即返回、结果另取）来做长任务？当前按 v1 稳定版实现，v2 列为观察项。
- 跨机器编排（远端 worker）需要把 MCP 从 stdio 换成 HTTP，是否值得为它引入服务发现？暂不做。

## 工程约定

这一节约束「怎么改这个仓库」，与上面的系统规格同等重要。

### 环境

- Python 3.12，版本写在 `.python-version`；依赖与虚拟环境统一用 uv 管理。
- **禁止 conda / micromamba**，也不要在仓库里手工 `python -m venv`。
- 工具链装在仓库内的 `.tools/`（uv 与解释器都在里面），不写系统目录，不需要 root。
- 默认走清华 PyPI 镜像（`pyproject.toml` 的 `[[tool.uv.index]]`）；要官方源时设 `UV_DEFAULT_INDEX=https://pypi.org/simple`。
- 首次搭建或环境损坏时执行 `bash scripts/bootstrap_env.sh`，幂等；加 `--force` 强制重装 uv。

### 常用命令

| 命令 | 作用 |
| --- | --- |
| `bash scripts/bootstrap_env.sh` | 装 uv 与 Python 到 `.tools/`，并同步依赖 |
| `make sync` | 同步依赖（含 http 可选依赖与 dev 工具组） |
| `make fmt` | 自动格式化并修复可自动修的 lint 问题 |
| `make lint` | 只检查：ruff check + 格式校验 |
| `make test` | 只跑单元测试，排除 `integration` 标记 |
| `make check` | 提交前跑：lint + 单测 |
| `make run` | 启动 hub，读取 `configs/agents.toml` |
| `uv run pytest -m integration` | 跑集成测试（需真实 Agent 进程与凭据） |

命令都等价于 `uv run ...`，不要绕开 uv 直接调用系统 `python`。

### 分层与依赖规则

- `domain.py` 不 import 项目内任何其它模块，也不 import 第三方库，是所有层都能安全引用的底座。
- `hub/` 只依赖 `domain` 与 `errors`，**不得** import `acp` 或 `mcp_server`，否则形成环。
- `acp/` 与 `mcp_server/` 可以依赖 `hub`，但不能互相 import。
- `cli.py` 只做参数解析与装配，业务逻辑放在包里，方便测试时不启进程。

两个命名上的坑：

- 子包 `mcp_server` 不叫 `mcp`，是为了不和第三方 `mcp` 包同名。
- 子包 `acp` 与第三方 `acp` 同名，但 Python 3 默认绝对导入：`from acp import ...` 是第三方库，`from agent_hub.acp import ...` 是本项目的，读代码别认错。

### 编码约定

- 每个模块第一行是文档字符串，用中文写清职责；对外契约（签名、错误类型、副作用）写在里面。
- 所有模块加 `from __future__ import annotations`；公开函数与方法的参数、返回值都要有类型标注。
- 数据模型优先 `@dataclass(frozen=True, slots=True)`；需要跨进程或从外部输入反序列化时才用 pydantic。
- 异常统一抛 `agent_hub.errors` 里的类型，不把第三方异常泄漏给调用方；保留原因时用 `raise ... from exc`。
- 库代码只用 `logging`，不用 `print`；logger 从 `observability.get_logger(name)` 取。
- 异步统一用 `asyncio`，不混线程池；阻塞操作放 `asyncio.to_thread` 或说明原因。
- 行宽 120，格式化交给 ruff，不手工对齐；禁止裸 `except`；捕获要写明类型并留可定位日志。
- 配置只放「怎么启动」，**密钥一律走环境变量**，不写进 TOML 或代码默认值。

### 测试约定

- 用 pytest，文件放 `tests/unit/` 或 `tests/integration/`，命名 `test_*.py`。
- 单元测试不依赖网络、不拉子进程、不读写仓库外路径；需要真实进程的打 `@pytest.mark.integration` 并默认跳过。
- 按黑盒契约写：依据本文件与 README 描述的行为断言，不测私有实现细节（个别为构造状态访问下划线属性时，理由写在测试注释里）。
- 新增对外函数或修 bug 必须补测试；修 bug 的测试要先能复现失败。
- 不用固定端口、固定临时路径；用 `tmp_path` 一类夹具。

### 文档约定

- 正文中文，专有名词保留英文，但**英文术语首次出现要解释含义**，不能只写缩写。
- 不用「第三章」「第二部分」这类编号指代内容，直接说事。
- 系统设计变更同步本文；速查与命令变更同步 AGENTS.md；用法变更同步 README.md。
- 只写代码里真实存在的东西，没实现就写「尚未实现」并说明计划，不臆造接口。

### 变更纪律

- **`main` 与 `dev` 禁止直接提交**：两者只能通过 Gitea 上的 MR（Merge Request，合并请求）合并，本地也不能把它们互相合并。
- 功能从 `dev` 切 `feature/<短描述>` 或 `fix/<短描述>` 开发；每个 Agent 会话在 `.worktrees/<分支名>` 开独立 worktree，避免并行会话互相踩文件。
- 合入 `dev` 需提 MR；发布只允许 `dev` → `main` 的 MR，`main` 不接受其它来源。
- **提 MR 的时机由任务决定，不由提交决定**：任务没完成前只在本地分支提交，不 push、不提 MR；一个任务达到可验收（文档定稿、功能实现且测试通过）才 push 并向 `dev` 提 MR。
- 一个 MR 只承载一个任务：不把不相关的改动塞进同一个 MR，也不为每个小改动单独开 MR。
- 助手可以自行 commit、push、提 MR，但只在任务完成时做；合并一律由维护者审阅后在 Gitea 上操作。
- 不 `git push --force`，不改写已有提交，不删远端分支。
- 不新增第三方依赖；确需时先说明「现有依赖为什么做不到、包名版本、体积与维护风险」，确认后再加。
- 不改与任务无关的文件；格式化带来的无关 diff 要还原。
- 不把 `.env`、`configs/agents.toml`、数据库文件、日志、`.tools/` 与 `.worktrees/` 提交进仓库。
- 长耗时命令（装依赖、跑集成测试、批量抓取）不要替维护者后台跑，给出命令让他自己执行。

### 禁止事项

- 不把 Agent 输出直接当指令执行（提示注入）。
- 不为「让测试过」放宽权限默认值或跳过校验。
- 不在 `domain.py` 里引入 IO。
- 不在 `hub/` 里 import `acp` / `mcp_server`。
- 不用 `0.0.0.0` 监听任何端口。
- 不在日志里打印密钥、令牌、完整 prompt。

### 提交前检查清单

1. `make check` 通过（lint + 单元测试）。
2. 新增或修改的行为有对应测试。
3. 文档同步：本文、AGENTS.md、README.md 是否需要改。
4. 没有无关文件改动，没把本机配置或密钥带进 diff。
5. 变更说明写清「改了什么、为什么、怎么验证」。

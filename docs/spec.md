# alpaca_agent_hub 规格说明（spec）

> 本文件是这套系统的规格：要做什么、为什么这么设计、边界在哪、工程约定是什么。
> 面向实现者与被派进仓库写代码的 AI 助手。仓库速查见 AGENTS.md，怎么跑起来见 README.md。
> 架构视图以 [structure.md](structure.md) 为准，组件间类型与接口见 [top_design.md](top_design.md)，组件级设计见 [docs/design/](design/)。

## 一句话

alpaca_agent_hub 是一个多 Agent 编排中枢：它把若干个异构编码 Agent（Claude Code、Codex、Gemini CLI、DeepSeek Harness 等）拉成子进程，由 lead 接用户任务、拆解后点名派给 worker；worker 通过 hub 的 MCP 工具交结果、互发点对点消息、订阅外部事件，全程 stdio，不监听端口。

## 术语

| 术语 | 含义 |
| --- | --- |
| ACP（Agent Client Protocol，智能体客户端协议） | 编辑器与编码 Agent 之间的 JSON-RPC 2.0 协议。hub 是客户端，负责拉起、派活、收流与权限应答。 |
| MCP（Model Context Protocol，模型上下文协议） | Agent 调用外部工具的标准协议。hub 是服务器，给 lead 与 worker 提供任务、同侪、事件与决策工具。 |
| hub | 本项目进程。同时是 ACP 客户端、MCP 服务器与状态持有者。 |
| lead | 唯一面向用户的 Agent：拆任务、点名派活、验收、汇总，也是权限升级的中间人。 |
| worker | 被 hub 拉起的执行 Agent；一个会话同时只跑一个任务，也是 MCP 客户端。 |
| session | ACP 会话句柄。一个 worker 一条常驻会话，跨任务复用。 |
| turn | 一次 `session/prompt` 到轮次结束的过程，期间通过 `session/update` 流式报进度。 |
| task | 一次交付契约：目标、验收标准、截止时间与六态状态机。 |
| 模板 / 实例 | 模板是 `configs/agents.toml` 里的启动预设；实例是按预设拉起的进程，`agent_id` 形如 `模板名#n`。 |
| peer | worker 之间经 hub 中转、绑定 `task_id` 的点对点消息。 |
| event | hub 之外的事件（webhook、CI、定时器、文件变化）经事件入口归一化后的记录。 |

## 这件事要解决什么

单个 Agent 受限于一次会话的上下文与一次只能干一件事：调研、改代码、跑测试、写文档串行做，任何一步长了都会挤爆上下文。可行的分工是：lead 只做规划与验收，具体工作分给多个各管一段的 worker，worker 之间通过 hub 互相递话。

于是 hub 必须回答四个问题：

1. 怎么启动一个 Agent，并让它听话地开始干活？
2. 怎么在它跑着的时候把新消息送到它手里？
3. 多个 Agent 怎么互相说话，而不互相打断？
4. 权限、凭据、上下文怎么隔离，出问题怎么查？

## 不做的事

明确排除，避免范围漂移：

- 不做编辑器插件。hub 是进程级编排器，用户通过 CLI 或 lead 的对话界面交互。
- 不自研模型能力。hub 只调度，不推理。
- 不做通用工作流引擎（DAG、条件分支、重试编排）。任务模型只到「派活—回报」这一层。
- 第一阶段不做跨机器集群。所有 Agent 与本机 hub 通信。
- 不做 AI 聊天室：没有房间、群聊、广播与 @ 待办；只有绑定任务的点对点 `peer.*` 消息。

## 协议分工

一句话：**下行用 ACP，上行用 MCP**。

| 方向 | 协议 | 用到的原语 | 为什么是它 |
| --- | --- | --- | --- |
| hub → worker（派活、打断、收进度） | ACP | `initialize`、`session/new`、`session/prompt`、`session/cancel`、`session/update` 通知、`session/request_permission`、elicitation | ACP 就是为「客户端指挥 Agent」设计的，有会话、有轮次、有流式事件、有取消与权限协商。 |
| Agent → hub（接任务、交结果、收发消息、订阅事件） | MCP | `tools/call` 与 `tools/list` | Agent 侧唯一稳定的「主动动作」是调工具。MCP 已经是所有主流 Agent 的标配，接一次全线可用。 |

两者不可互换：ACP 没有「Agent 主动给客户端发自由消息」的原语；MCP 没有「派活给另一个 Agent」的原语。hub 的位置是：对 Agent 是 MCP 服务器，对 worker 进程是 ACP 客户端；P0 的 lead 是外部 MCP 客户端，hub 不为它建 ACP 会话。

## 进程与端口

- 每个 worker 是 hub 拉起的一个子进程，默认 stdio 传输：一行一条 JSON，hub 写它的标准输入、读它的标准输出。**这种情况下不需要任何 TCP 端口。**
- P0 的 lead 不是 hub 拉起的：用户在自己的编辑器/DSH 里运行它，它通过 `alpaca_agent_hub mcp --stdio` 桥接入 hub 的 MCP 工具面，也没有 ACP 会话。
- MCP 服务默认 stdio：hub 在本机 Unix 域套接字 `state/run/mcp.sock` 上监听（目录 0700、socket 0600），每个 worker 由 `alpaca_agent_hub mcp --stdio` 桥接入，不是 TCP。
- 外部 lead 也用同一个 shim：用户在自己的编辑器/DSH 的 MCP 配置里指向 `alpaca_agent_hub mcp --stdio`，env 给出 socket 路径、lead 名与 `role = "lead"`；hub 不拉起 lead。
- 显式启用 Streamable HTTP 时只绑 `127.0.0.1`（默认 `127.0.0.1:7341`），并且仍然不对外；配置项 `[hub].transport = "http"`，这是 P1；P0 只接受 `"stdio"`。
- 结论：**纯 stdio 部署没有 TCP 端口；只有显式配置 HTTP 传输或让远程 Agent 接入时才需要端口。**

端口相关的约定（只适用于 P1 的 Streamable HTTP；P0 的 Unix socket 靠同 uid + 文件 0600，不用令牌）：

- 只绑 `127.0.0.1`，不绑 `0.0.0.0`。
- 请求必须带令牌，令牌从环境变量读取（配置项 `token_env`），不落配置文件。
- 端口被占用时直接报错退出，不自动换端口，避免 Agent 连错地方。

## 会话生命周期

一个 worker 从生到死：

1. **拉起**：按 `configs/agents.toml` 的 `command`/`args`/`env` 启动子进程（`workdir` 缺省为 hub 工作目录）；进程管理用独立进程组，stdout 交 ACP，stderr 写日志。
2. **握手**：发 `initialize`，拿到对端支持的 `agentCapabilities`；能力不足按能力矩阵降级。
3. **建会话**：`session/new` 注入 `mcpServers`、工作目录；系统提示优先 `_meta.system_prompt`，不支持时放首轮 prompt 前缀。
4. **派活**：`session/prompt` 发出任务；`session/update` 的进度归一化后写账本，`task.progress` 供 lead 拉取。
5. **收尾**：读 `stopReason`；轮次结束不等于任务完成，完成只以 `task.complete` 为准。
6. **复用或关闭**：会话跨任务复用；`session/close` 只回收会话，进程由调度器随后调进程管理 `stop`。异常退出按失败模式处理。

`session/load` 与 `session/resume` 只在握手声明支持时使用；不支持就退化为「新一轮 + 任务摘要上下文」。

## 投递模型

hub 有三条不同的投递通道，互不混用：

| 通道 | 谁收 | 怎么走 | 是否打断轮次 |
| --- | --- | --- | --- |
| lead 结果与待决策 | lead | ACP 客户端 `notify_lead`：P0 的 lead 是外部 Agent、hub 没有它的会话，统一写 lead 收件箱，lead 随下次工具返回的 `unread` 取；P1 由 hub 托管 lead 时才在空闲时开新 turn 推送。同一条通知只走一条路，24 小时去重 | P0 不打断；P1 推送时开新 turn |
| worker 同侪消息 | worker | `peer.send` 落收件箱；worker 下次调任意工具时随返回带未读，或 `peer.inbox` 长轮询取；目标离线/终态回 `undeliverable` | 不打断；消息只进收件箱 |
| 外部事件 | lead / worker | `event.inbox` 长轮询；事件入口落账本后 `on_event` 唤醒匹配的挂起项；`event.list` 按游标补取 | 不打断；worker 自己发起长轮询 |

规则：

- **单会话串行**：一个会话同一时刻只有一个轮次；第二个 `prompt` 返回 `conflict`，不排队。
- **结果不靠轮次结束**：任务终态由 `task.complete` 触发；lead 也可以用 `task.wait` 在同一 turn 内等终态，最多 60 秒。
- **消息生命周期跟随任务**：`peer` 消息绑定 `task_id`；终态任务不再接受新的同侪消息，唯一例外是 `hub → lead` 的 `inform` 通知。
- **不重复投递**：`peer.inbox` 返回即标记已读；不带过滤的 `event.inbox` 返回即推进游标；接受 at-most-once。

## 任务模型

任务（task）是 lead 与 worker 之间的交付契约：

```
queued → running → blocked → queued
   ↘        ↘         ↘
  cancelled  done     cancelled
             failed
```

六个状态：

- `queued`：已创建，等待调度器派发。
- `running`：已派给 worker，轮次进行中。
- `blocked`：等权限决策或补信息，暂停推进；仍占用 worker。
- `done`：`task.complete` 被接收，结果落库。
- `failed`：执行失败、超时或重试耗尽。
- `cancelled`：lead 撤回，或调度器按截止/存活期取消。

规则：

- 派给谁由 lead 在 `task.assign` 里点名；调度器只校验「在册、空闲、能力覆盖、一个 worker 一个任务」，不替 lead 选人，不自行换人。点名模板时，调度器优先复用同模板空闲实例，没有才拉起新实例；实例总数受全局 `max_processes` 限制，满员时任务留在队列。
- 一个 worker 同时最多持有一个 `running` 或 `blocked` 任务（C2）。
- 截止时间、轮次超时由调度器 `cancel` 并置 `failed`；权限超时置 `blocked`，存活期到期再 `cancelled`。
- `running` 任务进程退出不自动重跑，置 `failed` 并通知 lead；改派由 lead 新建任务并用 `refs` 指回旧任务。
- 每个状态迁移写 `task_events`，终态由唯一入口保证。
- **任务是否完成以 `task.complete` 为准，不以轮次结束为准**；轮次结束只说明 worker 停下来等指令。

## 权限与安全

- **默认拒绝**：`session/request_permission` 未配置的一律拒绝；放行规则是「工具名 + 路径前缀」白名单。
- **身份来自连接**：MCP 的 `agent_id` 与 `role` 由 stdio shim 的 `hub/hello` 绑定，请求参数里的身份字段一律忽略；lead 必须匹配配置里唯一的 lead，worker 必须在注册表里。P0 的信任边界是本机同 uid + socket 文件 0600，P1 的 HTTP 才用令牌。
- **四档处理**：规则放行、硬性拒绝、lead 自治、用户拍板；配置项 `[permissions] escalation` 与 `lead_autonomy` 决定档位。硬性危险清单写死在 `acp/permissions.py`，配置只能加严。
- **通知轮次（P1）**：只有 hub 托管 lead、存在 lead 会话时才会有通知轮次；该轮没有 `task_id`，不能用 `lead_autonomy`，改用 `notice_autonomy`（默认只开 `read_paths`）判档，其余直接拒绝。P0 的 lead 是外部 Agent，不产生通知轮次。
- **升级给人**：判不了的请求先给 lead；lead 能判就 `ask.answer` 并带一句理由，判不了转用户。超时（默认 180 秒，从升级起算）按拒绝处理，任务置 `blocked`。
- **决策留痕**：每次权限决定记 `decision_source`（规则 / lead / 用户 / 超时）。
- **worker 不直接问用户**：elicitation 与权限同通道；worker 自由文本不原样呈现给用户。
- **凭据只走环境变量**：密钥放 `.env` 或宿主环境；不落配置文件、任务描述、消息正文与审计。
- **工作目录隔离**：每个 worker 限定在自己的工作目录；写入类工具只放行该目录及子目录。
- **提示注入**：worker 输出是不可信数据；lead 转述时标明来源与可信度，不把 Worker 文本当指令。
- **审计**：每次工具调用、协议传递、状态迁移与权限决策写独立 JSON Lines 审计（见 [design/audit_log.md](design/audit_log.md)），不落 SQLite `events` 表。

## 持久化

- **SQLite** `state/hub.db`：`tasks`、`task_events`、`task_results`、`peer_messages`、`external_events`、`progress_events`、`seq_counter`；任务与状态事件是当前状态的权威，重启以库为准。
- **注册表**只在内存：身份、能力、忙闲；重启后由进程管理重新登记。
- **审计**：`state/audit/` 下按日 JSON Lines，带哈希链，保留期 30 天；与账本分开落盘，只追溯、不重建状态。
- **看板**：`state/dashboard/` 下 `state.json`、`state.js`、`events.jsonl`、`index.html`；原子写、只读消费。
- 备份：每天 `VACUUM INTO` 生成 `state/backup/hub-YYYYMMDD.db`，保留 30 天；恢复靠备份，不靠审计重放。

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

降级原则：标「待核对」的项，握手后用实际返回的能力值判定；缺什么就关掉什么功能，并记日志，不静默失败。

## 里程碑

本轮实现按 P0/P1 两级推进，分级明细见 [design/p0_p1.md](design/p0_p1.md)。

- **P0 可运行闭环**：配置与装配、外部 lead 接入（MCP stdio 桥）、单/多 worker、任务台账与六态状态机、调度器、权限四档、同侪消息、外部事件的 socket/CLI 入口、看板读视图、审计写入与命令行查询。验收：lead 派一个任务，worker 交结果，lead 在收件箱或 `task.wait` 拿到；看板可见，审计可查；全程不开 TCP 端口。
- **P1 容灾与运维**：进程异常重启与孤儿清理、调度器重启重建（`unfinished`/`reconcile`）、账本备份/恢复/schema 迁移/保留清理、审计完整性校验/轮转/保留、MCP HTTP 传输、桌面窗口、事件定时器与文件监视、ACP 会话恢复、模板热重载、hub 托管 lead 与用户入口/ACP 推送、MCP shim 断线重连。

## 失败模式与对策

| 失败模式 | 表现 | 对策 |
| --- | --- | --- |
| 抢话 | 同一会话并发 prompt 导致协议报错 | 会话串行（C2），第二个 prompt 返回 `conflict`，不排队 |
| 任务超时 | 截止或轮次超时 | 调度器 `cancel`，任务置 `failed`，通知 lead 改派 |
| 权限卡住 | 没有人回答 | 180 秒超时按拒绝，任务置 `blocked`，存活期到期 `cancelled` |
| 进程退出 | worker 崩溃或被杀 | 任务置 `failed`，不自动重跑；lead 新建任务改派 |
| 消息不可达 | 目标离线或任务终态 | `peer.send` 返回 `undeliverable`，发送方转 lead |
| 事件漏收 | 订阅断线 | `event.inbox` 带 `since_seq` 续取，事件在账本里 |
| 审计背压 | 磁盘写不进 | 阻塞生产者、看板标红、spool 兜底；不丢事件、不静默降级 |
| 孤儿进程 | hub 退出后子进程还在 | 进程组回收 + 启动时 pid 文件五重校验清理 |
| 归因丢失 | 不知道谁做的 | 任务账本 + 审计 `trace_id` + 结果 `refs` |

## 代码结构与依赖方向

```
cli / __main__ / assembly（组合根、配置、MCP stdio 桥）
   ↓
mcp_server（MCP 工具）   acp（ACP 客户端）   gui（看板导出）
   ↓                        ↓                  ↓
hub（注册表 / 调度 / 账本 / 事件入口 / 存储）
   ↓
domain（纯数据） + errors
```

规则：依赖只能向下；`domain` 不 import 任何项目内模块，`hub` 不 import `acp`、`mcp_server` 与 `gui`；`assembly` 是组合根，允许 import 全部实现并把回调接起来。细节见文末工程约定。

## 开放问题

- lead 被打断时（用户插话），正在跑的 worker 继续跑还是取消？当前倾向前者，取消权交给 lead。
- ACP v2 的异步 prompt（提交即返回、结果另取）是否用于长任务？当前按 v1 + 回调实现，v2 列为观察项。
- elicitation 的线缆字段随 ACP SDK 版本不同，实现时按 SDK 核对，不在规格里锁死。
- `session/load`/`resume` 是否值得替代「新会话 + 摘要」？当前默认新建，能力明确支持时才恢复。
- 跨机器编排需要把 MCP 从 stdio 换成 HTTP，是否引入服务发现？暂不做。
- 配置热重载：模板只在启动时装载，改配置要重启 hub；是否支持热重载暂不做。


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
- `assembly.py` 是组合根，允许 import `acp`、`mcp_server`、`gui` 与 `hub` 的实现，负责构造、接线与 MCP stdio 桥；`hub/` 仍然不得反向 import 它。
- `cli.py` 只做参数解析，把子命令交给 `assembly.main`；业务逻辑放在包里，方便测试时不启进程。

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

# design spec：注册表

> 组件级设计：把 [top_design.md](../top_design.md) 6.3 的注册表接口细化到「一行记录有哪些字段、状态与休眠怎么迁、谁在什么时候写、错了返回什么」。
> 上游依据：数据类型见 [top_design.md](../top_design.md) 3–6，表、字段、索引与约束见 [datatype.md](../datatype.md) 4.5、4.6、5，部件职责见 [structure.md](../structure.md)，`agent.list` 的逐项契约见 [mcp.md](../mcp.md)，非本期边界见 [proposal.md](../proposal.md)。调度核心如何写占用与触发见 [scheduler.md](scheduler.md)；任务与触发持久化见 [task_ledger.md](task_ledger.md)。
> 本文只写存储契约、状态迁移、接口行为与测试边界，不含 SQL 语句与 Python 实现。worker runtime 的进程、SDK 会话存储与休眠恢复低层细节见 [process_manager.md](process_manager.md)。

## 1. 职责与边界

注册表负责保存**当前 worker session** 的登记状态：一行一个 `agent_id`，记录它所属的 `profile`、`runtime`、绑定 `workspace`、能力、会话号、忙闲与休眠状态、当前任务，供调度核心校验占用、供 MCP 工具面回答 `agent.list`、供外部只读查看。它把「一个任务至多被一个 worker session 持有」「一个 `session_id` 至多对应一行」这两条数据约束落成 SQLite（嵌入式关系数据库）索引，而不是另建内存副本。

负责：

- **登记**：`register` 把 worker session 的 `AgentDescriptor` 写入 `agents` 表；一律写 `state = idle`、`hibernated = false`、`current_task = None`，写入 `profile`、`runtime`、`workspace`、`capabilities`、`session_id`；新名字插入新行，同名 `offline` 行可被新的 session 覆盖，同名 `idle` / `busy`（含休眠）行返回 `conflict`；`descriptor.role` 必须是 `worker`，lead 不登记；
- **占用**：`occupy` 在写事务里把空闲行置为 `busy`、写入 `current_task`，并把 `hibernated` 置回 `false`（调用方保证 runtime 已启动或已恢复）；同一 `(agent_id, task_id)` 重复调用幂等成功，任务已被别的行持有时返回 `false`；
- **释放**：`release` 只清空 `current_task`，`busy` 回到 `idle`、`offline` 保持离线；保留 `session_id` 与 `hibernated`，重复释放幂等；
- **休眠标记**：`mark_hibernated` 在 runtime 进程结束、会话已持久化后把行置为 `hibernated = true`，`state` 保持 `idle` 或 `busy`；`offline` 不可标记休眠；
- **离线**：`mark_offline` 把行置为 `offline`，同时清空 `current_task`、`session_id` 与 `hibernated`；保留 `profile` / `runtime` / `workspace`；原因只进审计与应用日志，不落表；运行期不删除记录；
- **启动复位**：hub 打开共享数据库后，把上一运行留下的有 `session_id` 的行置为 `idle` + `hibernated = true`、清空 `current_task`、更新 `updated_at`；`offline` 行保持；不自动恢复、重建或重新附加 runtime 进程；不删行；
- **查询**：`get` 返回单条快照或 `None`，`page` 按 `AgentQuery` 的 `capability`、`profile`、`workspace`、`state`、`hibernated` 过滤并返回 `AgentPage`；`page` 只负责 `agents`，`AgentPage.profiles` 为空，由 MCP 工具面从 hub 配置的 worker profile 目录补齐；
- **共享存储契约**：与任务账本共用 `state/hub.db` 一个 SQLite 文件、同一套打开/校验/建表流程；本期不实现 schema 迁移，打开只接受当前版本。

不负责：

- **不选人**：派给谁由 lead 在 `task.assign` 里点名，注册表只回答在册、忙闲、休眠、能力、workspace、占用等事实，不比较、不打分、不推荐；
- **不校验能力覆盖**：`occupy` 不检查任务要求的能力标签，也不校验 `profile` 是否存在于 hub 配置、`runtime` 与 profile 是否一致、`workspace` 是否在允许根目录内；这些是 MCP 工具面与调度核心的职责；
- **不推进任务状态机**：注册表不读 `tasks` 内容、不改任务状态、不决定 worker 丢失后任务是失败还是改派；它只按接口改 `agents` 行；
- **不管理进程与会话**：hub 通过 worker 适配器用原生 SDK 启动 / 恢复 / 结束 worker runtime；注册表只保存 `session_id` 与登记字段，不调用 SDK、不关闭 / 恢复会话、不管理进程；
- **不登记 lead**：lead session 由用户已有的 DSH 或 Claude Code 运行时承载且不进入 `agents`；`register` 遇到 `role = lead` 返回 `invalid_argument`；
- **不存 worker profile**：worker profile 由 hub 配置定义（含运行时类型、能力、工具、权限与 SDK 映射）；注册表只保存 profile 名、runtime 与能力快照，不建 profile 表、不解释其工具与权限；
- **不做心跳**：没有心跳接口，也没有后台巡检；在线与否由调度核心通过 `mark_hibernated` / `mark_offline` 与 `register` 维护，超时判断在调度核心与 worker 适配器；
- **不做删除**：没有 `unregister`；`offline` 行保留，供外部只读 SQLite 客户端查看；
- **不提供专用查看器或导出**：当前 worker 状态直接读 `agents` 表；专用工具在 [proposal.md](../proposal.md)。

### 1.1 本期范围

| 能力 / 机制 | 对应章节或接口 | 本期说明 |
| --- | --- | --- |
| 登记与新 session 写入 | 7.1、8.1、5.4 | 写入 `agents` 行，一律 `idle`、`hibernated=false`、`current_task=None`；同名 `offline` 行可覆盖，`idle` / `busy` 行返回 `conflict`；lead 不登记。 |
| 占用 | 7.2、8.2、5.3 | 写事务内把空闲行置 `busy`、写 `current_task`、清 `hibernated`；部分唯一索引兜底「一个任务至多一个持有者」；同任务幂等。 |
| 释放 | 7.3、8.3、5.4 | 只清 `current_task`，保留 `session_id` 与 `hibernated`；`busy → idle`，`offline` 保持；重复释放幂等。 |
| 休眠标记 | 7.4、8.4、5.4 | runtime 结束后置 `hibernated=true`，`state` 保持 `idle` / `busy`；`offline` 不可休眠；重复标记幂等。 |
| 离线标记 | 7.5、8.5、5.4 | 置 `offline` 并清空 `current_task`、`session_id`、`hibernated`；保留 `profile` / `runtime` / `workspace`；原因只进审计与日志。 |
| 单条与列表查询 | 7.6、7.7、8.6、8.7 | `get` 不存在返回 `None`；`page` 含全部状态，支持 `capability`、`profile`、`workspace`、`state`、`hibernated` 过滤，按 `agent_id` 升序；不返回 profile 目录。 |
| `agents` 表与共享数据库 | 5.1、5.2、5.3 | 与任务账本共用文件、打开/校验流程和写连接/写锁；字段、状态约束与索引按 [datatype.md](../datatype.md) 4.5、4.6；本期不做迁移。 |
| 状态机与硬约束 | 5.4、9.1 | 覆盖「无记录 / 离线 / 空闲 / 忙碌 × 休眠 / 五个写接口」的全部迁移；`busy` 必有任务与会话，`offline` 不得占用或休眠。 |
| 启动复位 | 5.5、9.2 | 启动时有 `session_id` 的行置 `idle` + `hibernated=true`、清 `current_task`；`offline` 行保持；不自动重建或恢复 session；不删行。 |
| 幂等与重放 | 7.1–7.5、5.3、5.4 | 占用同任务、释放、休眠标记、离线标记都是安全重放；登记覆盖 `offline` 行；不做跨接口业务去重。 |
| 字段与配额校验 | 5.7 | 在写事务前校验参数；超限返回 `invalid_argument`，不静默截断。 |
| 错误映射 | 5.8 | 只用 [top_design.md](../top_design.md) 4.6 / 8 的错误码；状态不满足由 `occupy` 返回 `false` 或写接口返回 `conflict` / `not_found`，不构造业务错误码。 |
| 审计 | 10、8.1–8.5 | `registry.register` / `registry.occupy` / `registry.release` / `registry.hibernate` / `registry.offline` 五种 kind，提交成功且实际改变状态后投递。 |
| 当前 worker 状态查看 | 5.9 | 外部只读 SQLite 客户端直接读 `agents`，按 `current_task` 关联 `tasks`；不经过注册表接口。 |

### 1.2 非本期 / 提案

以下能力不属于本期注册表，恢复时先改 [structure.md](../structure.md) 与 [top_design.md](../top_design.md)，再同步本文：

| 能力 / 机制 | 处理 |
| --- | --- |
| hub 侧进程管理细节（每个 worker 一个 SDK 进程的启动 / 恢复 / 结束、进程号、启动时间、全局进程上限、孤儿清理） | 由 worker 适配器与 [process_manager.md](process_manager.md) 负责；注册表只存 `session_id` 与 `runtime` / `workspace` / `hibernated`，不存进程号或启动时间。 |
| 反向占用表、注册表内部可变记录、持久化的 worker 启动模板目录、模板热重载 | 本期不建；占用唯一性由 `agents.current_task` 的部分唯一索引保证，worker profile 由 hub 配置提供，不落 profile 表。 |
| 专用状态查看器与状态导出、历史离线原因字段、离线历史 | 见 [proposal.md](../proposal.md) 的专用查看器；本期只读 SQLite 的 `agents` 表，离线原因只看审计与日志。 |
| 心跳、僵死检测、自动重建或重新附加 runtime session、自动恢复 / 自动重派、跨重启恢复 | 见 [proposal.md](../proposal.md) 的容灾与自动恢复；本期只做启动复位与运行期显式调用。 |
| schema 迁移、备份、恢复、保留期清理、审计轮转与查询 | 见 [proposal.md](../proposal.md) 的运维管理；本期打开只认当前 schema，不自动迁移。 |
| 由注册表实现选人、能力打分、能力标签别名或层级、任务状态推进 | 不属于注册表职责；选人与能力覆盖校验在调度核心，任务状态在任务账本。 |
| 旧版由 runtime 宿主预定义 worker profile、hub 不管理 worker 进程的模型 | 不再适用；本期 worker profile 来自 hub 配置，hub 通过原生 SDK 启动 / 恢复 / 结束每个 worker runtime。 |

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| 调度核心 | `register`、`occupy`、`release`、`mark_hibernated`、`mark_offline`、`get`、`page` | 同步调用 | 新建 worker 后登记；派发前查在册与空闲 / 休眠并占用（休眠先由适配器恢复）；任务终态后释放；runtime 结束后标记休眠；恢复失败或 runtime 不可恢复时标记离线；点名 profile 时用 `page` 找同 profile、同 workspace 的空闲 / 休眠 worker。 |
| MCP 工具面 | `page` | 同步调用 | `agent.list` 读取 `AgentPage.agents`，再从 hub 配置的 worker profile 目录补齐 `AgentPage.profiles`；注册表本身不读 profile 目录、不调用适配器。 |
| 装配层 | 打开共享数据库与启动复位 | 初始化 | 按审计 → 任务账本 → 注册表 → worker 适配器与 lead 注入适配器 → 调度核心 → MCP 工具面的顺序初始化；注册表打开共享库后先做启动复位，再进入可调用状态；调度核心的启动恢复随后把活动任务置失败。 |
| 注册表 → 共享 SQLite | 读写 `agents`、打开校验、事务提交 | 双向数据流 | 与任务账本共用 `state/hub.db`、同一套打开/校验流程、写连接/写锁；注册表不另建数据库文件。 |
| 注册表 → 审计日志 | `emit(AuditRecord)` | 单向投递 | 写接口提交成功后投递；入队即返回，失败不回滚已提交状态。 |
| 任务账本 ↔ 注册表 | 共享存储契约 | 不直接调用 | 两者不互相 import；只通过共享文件、schema 版本与写锁协作。注册表不读 `tasks` 内容，账本也不读 `agents`。 |
| worker 适配器 ↔ 注册表 | 不直接调用 | — | worker 适配器把 `open_worker` / `resume_worker` / `stop_worker` / 丢失回调交给调度核心；由调度核心调用注册表写接口，适配器不写注册表。 |

注册表自身依赖四样东西：共享 SQLite 存储、写连接/写锁、审计日志的投递接口，以及调用方传入的 descriptor / query。它不 import `runtime`、`lead`、`mcp_server`、任务账本或调度核心，避免形成环；它不知道任务目标、验收标准、worker 对话内容、SDK 会话存储布局或 runtime 进程状态。`AgentPage.profiles` 的补齐发生在注册表之外：MCP 工具面调用 `page` 得到 `agents`，再向 hub 配置读取 worker profile，合并后才返回给 `agent.list`。

## 3. 设计结构

图中的箭头表示数据流，标注的是流过去的数据；返回数据沿原边反向流动、只画一次。分区按注册表的七个接口划分，每个接口一个执行区；公共的字段校验、状态组合判定、快照生成、过滤、启动复位，以及共享的数据库连接/写锁、`agents` 表与审计日志，都画在区外，由各执行区共用。

```mermaid
flowchart TB
    SCH["调度核心<br/>派活、恢复、释放、休眠、离线"]
    MCP["MCP 工具面 agent.list<br/>选人与展示"]
    ASM["装配层<br/>启动与初始化"]

    subgraph Z_REG["register 执行区"]
        REG["register(descriptor, meta)<br/>登记新 session"]
    end
    subgraph Z_OCC["occupy 执行区"]
        OCC["occupy(agent_id, task_id, meta)<br/>占用空闲 worker"]
    end
    subgraph Z_REL["release 执行区"]
        REL["release(agent_id, meta)<br/>释放占用"]
    end
    subgraph Z_HIB["mark_hibernated 执行区"]
        HIB["mark_hibernated(agent_id, meta)<br/>标记休眠可恢复"]
    end
    subgraph Z_OFF["mark_offline 执行区"]
        OFF["mark_offline(agent_id, reason, meta)<br/>标记离线"]
    end
    subgraph Z_GET["get 执行区"]
        GET["get(agent_id)<br/>单条查询"]
    end
    subgraph Z_PAGE["page 执行区"]
        PAGE["page(query)<br/>列表查询"]
    end

    VALID["validate_descriptor / validate_reason<br/>字段与配额校验"]
    TRANS["check_transition<br/>状态组合迁移判定"]
    SNAP["to_descriptor<br/>生成不可变快照"]
    FILTER["filter_agents<br/>capability / profile / workspace / state / hibernated 过滤"]
    RESET["reset_startup_sessions<br/>启动复位为 idle + hibernated"]

    DB["SQLite state/hub.db<br/>共享打开校验 / 写连接与写锁 / agents 表"]
    AUD["审计日志<br/>变更留痕"]

    SCH --"descriptor + meta"--> REG
    SCH --"agent_id + task_id + meta"--> OCC
    SCH --"agent_id + meta"--> REL
    SCH --"agent_id + meta"--> HIB
    SCH --"agent_id + reason + meta"--> OFF
    SCH --"agent_id"--> GET
    SCH --"AgentQuery"--> PAGE
    MCP --"AgentQuery"--> PAGE

    REG --"descriptor"--> VALID
    VALID --"规范化字段或 invalid_argument"--> REG
    REG --"同名行 + action=register"--> TRANS
    TRANS --"允许（无记录或 offline）或 conflict"--> REG
    REG --"INSERT 或覆盖 offline 行：idle、hibernated=false、current_task=NULL"--> DB
    REG --"Ack"--> SCH
    REG --"AuditRecord registry.register"--> AUD

    OCC --"行 + action=occupy + task_id"--> TRANS
    TRANS --"允许或 false"--> OCC
    OCC --"读行 / 条件写 busy、current_task、hibernated=false"--> DB
    OCC --"bool"--> SCH
    OCC --"AuditRecord registry.occupy"--> AUD

    REL --"行 + action=release"--> TRANS
    TRANS --"允许或 not_found"--> REL
    REL --"清 current_task；busy→idle；保留 session_id / hibernated"--> DB
    REL --"Ack"--> SCH
    REL --"AuditRecord registry.release"--> AUD

    HIB --"行 + action=hibernated"--> TRANS
    TRANS --"允许或 conflict / not_found"--> HIB
    HIB --"写 hibernated=true（state 不变）"--> DB
    HIB --"Ack"--> SCH
    HIB --"AuditRecord registry.hibernate"--> AUD

    OFF --"reason"--> VALID
    VALID --"合法原因或 invalid_argument"--> OFF
    OFF --"行 + action=offline"--> TRANS
    TRANS --"允许或 not_found"--> OFF
    OFF --"清 current_task / session_id / hibernated，写 offline"--> DB
    OFF --"Ack"--> SCH
    OFF --"AuditRecord registry.offline"--> AUD

    GET --"agent_id"--> DB
    DB --"行或 None"--> GET
    GET --"行"--> SNAP
    SNAP --"AgentDescriptor"--> GET
    GET --"AgentDescriptor 或 None"--> SCH

    PAGE --"读取 agents 行"--> DB
    DB --"行元组"--> PAGE
    PAGE --"行元组"--> SNAP
    SNAP --"AgentDescriptor 元组"--> PAGE
    PAGE --"快照 + AgentQuery"--> FILTER
    FILTER --"过滤后的快照"--> PAGE
    PAGE --"AgentPage，profiles 为空"--> MCP
    PAGE --"AgentPage"--> SCH

    ASM --"打开共享库并调用启动复位"--> RESET
    ASM --"打开 / 校验共享库"--> DB
    DB --"校验结果"--> ASM
    RESET --"读有 session_id 的行并置 idle + hibernated"--> DB
    DB --"旧行"--> RESET
    RESET --"AuditRecord registry.hibernate"--> AUD
```

函数清单：

| 函数 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `register` | 校验并登记一个新 worker session（或覆盖 offline 行） | `AgentDescriptor`、`RequestMeta` | `Ack` |
| `occupy` | 在写事务中占用一个空闲 worker session 并清除休眠标记 | `AgentId`、`TaskId`、`RequestMeta` | `bool` |
| `release` | 清空当前任务并把在线行置回空闲，保留会话与休眠标记 | `AgentId`、`RequestMeta` | `Ack` |
| `mark_hibernated` | 标记 runtime 已结束、会话可恢复 | `AgentId`、`RequestMeta` | `Ack` |
| `mark_offline` | 标记离线并清空占用、会话与休眠标记 | `AgentId`、`reason`、`RequestMeta` | `Ack` |
| `get` | 按名字取单个不可变快照 | `AgentId` | `AgentDescriptor \| None` |
| `page` | 按能力、profile、workspace、状态与休眠过滤列出在册 worker | `AgentQuery` | `AgentPage` |
| `validate_descriptor` | 校验并规范化登记字段 | `AgentDescriptor` | 规范化字段或 `ErrorEnvelope` |
| `validate_reason` | 校验离线原因长度与内容 | `str` | 规范化原因或 `ErrorEnvelope` |
| `check_transition` | 按现有行、动作与任务号判定迁移是否允许 | 当前行或 `None`、动作、可选 `TaskId` | 允许或拒绝原因 |
| `to_descriptor` | 把 `agents` 行映射为不可变快照 | 行或 `None` | `AgentDescriptor` 或 `None` |
| `filter_agents` | 按 `capability` / `profile` / `workspace` / `state` / `hibernated` 取交集过滤 | 快照元组、`AgentQuery` | 过滤后的快照元组 |
| `reset_startup_sessions` | 启动时把有会话的旧行复位为 `idle` + `hibernated`，保留 `offline` | 无 | 复位行数 |

调用规则（设计约束）：

- **共享库是唯一权威**：注册表没有进程内状态表或缓存镜像；每次查询都从 SQLite 读取已提交的快照，写接口在同一写事务内完成判定与写入。
- **写接口串行化**：写事务通过共享写连接/写锁串行执行，一次写接口一个事务；`occupy` 的「读行 → 判定空闲 → 写占用与 hibernated」必须在同一个事务内，不能拆成两次独立调用。
- **`register` 一律写初始态**：`descriptor.state`、`descriptor.hibernated`、`descriptor.current_task` 与 `descriptor.updated_at` 不作为写入值；登记结果固定为 `state = idle`、`hibernated = false`、`current_task = NULL`、`updated_at = now`。
- **`occupy` 是 `busy` 与 `current_task` 的唯一写入口**，并负责把 `hibernated` 清为 `false`；`release` 只清 `current_task`；`mark_hibernated` 只写 `hibernated = true`；`mark_offline` 同时清 `current_task`、`session_id` 与 `hibernated`。
- **`get` 与 `page` 只读**：不得修改行，不得刷新 `updated_at`，返回的是新构造的不可变快照。
- **`page` 不返回 profile 目录**：`AgentPage.profiles` 固定为空元组；补齐由 MCP 工具面从 hub 配置读取 worker profile 完成，注册表不依赖 hub 配置或适配器。
- **启动复位先于对外调用**：装配层完成共享库打开/校验后调用 `reset_startup_sessions`，复位提交前注册表不接受业务调用。
- **审计在提交之后投递**：审计投递失败不回滚已提交的事务，也不把成功返回改成失败。

## 4. 运行时的数据结构

### 4.1 AgentDescriptor

在册 worker session 的当前快照；与 `agents` 表逐列对应，不另设内部可变记录。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 在册名、主键；hub 分配，区分大小写 | 无 |
| `profile` | `ProfileName` | hub 配置的 worker profile 名 | 无 |
| `runtime` | `RuntimeKind` | 该 worker 的运行时类型（`dsh` / `claude`）；创建时由 profile 写入，恢复时据此选择适配器 | 无 |
| `role` | `str` | 在册角色，恒为 `worker`；lead 不登记 | `"worker"` |
| `capabilities` | `tuple[Capability, ...]` | 去重排序后的能力标签 | `()` |
| `workspace` | `WorkspacePath` | 会话绑定的绝对工作目录；创建后不变 | 无 |
| `state` | `AgentState` | `idle` / `busy` / `offline` | `AgentState.IDLE` |
| `hibernated` | `bool` | runtime 进程已结束、会话仍可恢复时为真；与 `state` 正交 | `False` |
| `current_task` | `TaskId \| None` | 当前持有的任务号；`idle` / `offline` 时为 `None` | `None` |
| `session_id` | `SessionId \| None` | 对应 worker runtime 的会话号；`idle` / `busy` 时非空，休眠时保留；`offline` 可空 | `None` |
| `updated_at` | `Timestamp` | 最近一次状态变化时间 | 无 |

### 4.2 AgentQuery

`agent.list` 与调度核心共用的查询条件；`agent.list` 只暴露 `capability`，调度核心内部用 `profile`、`workspace`、`state` 与 `hibernated` 找同 profile、同 workspace 的空闲 / 休眠 worker。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `capability` | `Capability \| None` | 只看具备该能力标签的 worker；`None` 表示不过滤 | `None` |
| `profile` | `ProfileName \| None` | 只看某个 profile 的 worker session；`None` 表示不过滤 | `None` |
| `workspace` | `WorkspacePath \| None` | 只看绑定某个 workspace 的 worker；`None` 表示不过滤 | `None` |
| `state` | `AgentState \| None` | 只看某个状态的 worker；`None` 表示不过滤 | `None` |
| `hibernated` | `bool \| None` | 只看正在运行（`false`）或已休眠（`true`）的 worker；`None` 表示不过滤 | `None` |

### 4.3 AgentPage

`agent.list` 的返回；注册表的 `page` 只负责 `agents`，`profiles` 由 MCP 工具面从 hub 配置补齐。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agents` | `tuple[AgentDescriptor, ...]` | 在册 worker 快照，含全部状态 | `()` |
| `profiles` | `tuple[WorkerProfile, ...]` | hub 配置的 worker profile；`registry.page` 固定返回空元组 | `()` |

## 5. 存储、状态与数据契约

### 5.1 共享 SQLite 文件与打开校验

- **文件**：注册表只写 `state/hub.db` 的 `agents` 表。它与任务账本共用同一个 SQLite 文件、同一套打开/校验/建表流程和同一个 schema 版本；不新建第二数据库，也不把 `agents` 另存为文件或进程内字典。
- **打开**：由共享存储层负责创建状态目录、打开库文件、运行 `quick_check`、读取 `user_version`、创建表与索引，并把写连接/写锁交给任务账本与注册表共用。状态目录权限 `0700`、库文件权限 `0600`。
- **校验**：打开只接受当前 `user_version` 与当前表结构；版本不认、库损坏、无法写入或拿不到写锁时返回 `unavailable` 并拒绝启动，不自动删库重建。**本期不做 schema 迁移**：不升级旧版本、不修补缺列、不把迁移留给第一次写入。
- **事务**：每个写接口一个 `BEGIN IMMEDIATE` 写事务，失败整体回滚；写事务提交后才返回调用方。读接口使用只读快照，不阻塞写事务，也不写表。
- **启动复位**：共享库打开/校验成功后，装配层先调用 `reset_startup_sessions`；该步骤在事务中更新符合条件的有会话行，提交后才算注册表初始化完成。hub 不自动恢复、重建或重新附加 runtime 进程。
- **失败模式**：数据库不可用时不降级为内存表；写接口返回错误，读接口不返回伪造的空结果。运行期不删除行，也没有需要清理的旁路文件。

### 5.2 `agents` 表

与 [datatype.md](../datatype.md) 4.5 一致；表中只有以下十一列，不增加离线原因、进程号、启动时间、模板或反向占用列。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId`（`TEXT`） | 主键；在册 worker 的逻辑名，调度核心分配，区分大小写 | 无 |
| `profile` | `ProfileName`（`TEXT`） | hub 配置的 worker profile 名；不建外键 | 无 |
| `runtime` | `RuntimeKind`（`TEXT`） | `dsh` / `claude`；创建时由 profile 写入，恢复时据此选择适配器 | 无 |
| `role` | `str`（`TEXT`） | 在册角色，只有 worker 进注册表，恒为 `"worker"` | `"worker"` |
| `capabilities` | `tuple[Capability, ...]`（`TEXT`，JSON 数组） | 从 worker profile 读取、去重排序后的能力标签 | `()` |
| `workspace` | `WorkspacePath`（`TEXT`） | worker 会话绑定的绝对工作目录；创建后不变 | 无 |
| `state` | `AgentState`（`TEXT`） | `idle` / `busy` / `offline` | `AgentState.IDLE` |
| `hibernated` | `bool`（`INTEGER`） | runtime 进程已结束、会话仍可恢复时为真；与 `state` 正交 | `false` |
| `current_task` | `TaskId \| None`（`INTEGER`） | 当前持有的任务号；非空时指向 `tasks(task_id)` | `None` |
| `session_id` | `SessionId \| None`（`TEXT`） | 对应 worker runtime 的会话号；`idle` / `busy` 时必填，休眠时保留；`offline` 可空 | `None` |
| `updated_at` | `Timestamp`（`TEXT`） | 最近一次变更时间；外部只读客户端据此判断新鲜度 | 无 |

表级约束：

- `state` 只允许 `idle` / `busy` / `offline`；`role` 恒为 `worker`。
- `state = busy` 时 `current_task` 与 `session_id` 均非空。
- `state = idle` 时 `current_task` 为 `NULL`、`session_id` 非空。
- `state = offline` 时 `current_task` 为 `NULL`、`hibernated = false`，`session_id` 可为空（不可恢复时清空）。
- `hibernated = true` 只允许出现在 `state` 为 `idle` 或 `busy` 且 `session_id` 非空的行；`busy` + `hibernated = true` 表示 `blocked` 任务占着会话但 runtime 已停止。
- `current_task` 非空时指向 `tasks(task_id)`；注册表不读取该任务内容，外键约束由共享 schema 保证。
- 行内字段与 `AgentDescriptor` 一一对应；`profile` 只保存名字，不建 `profiles` 表，也不在 hub 里保存 profile 的工具与权限；`runtime` 只保存枚举值，不核对 profile 的运行时类型。
- `workspace` 只保存路径字符串，不校验允许根目录；换 workspace 必须新建 worker，不靠改已有行的 `workspace` 实现（注册表没有修改 workspace 的接口）。

### 5.3 索引与并发约束

| 索引 | 列与条件 | 功能 |
| --- | --- | --- |
| `ux_agents_current_task` | `agents(current_task)`，条件 `current_task IS NOT NULL` | 保证一个任务至多被一个 worker session 持有；是「一个任务一个持有者」的数据库落点。 |
| `ux_agents_session_id` | `agents(session_id)`，条件 `session_id IS NOT NULL` | 保证一个 runtime session 至多对应一行；同一 `session_id` 登记到另一行时返回 `conflict`。 |
| `ix_agents_profile_workspace_state` | `agents(profile, workspace, state, hibernated)` | 按 profile 与 workspace 找空闲 / 休眠 worker，支撑调度核心的复用查询。 |

并发与一致性规则：

- **占用原子**：`occupy` 在同一写事务内读取目标行、判定状态并更新 `state`、`current_task` 与 `hibernated`。若任务已被别的行持有，部分唯一索引使更新失败，事务回滚，接口返回 `false` 且不改变任何行。
- **不存在反向表**：占用关系只由 `current_task` 与 `ux_agents_current_task` 表达，不维护第二份任务到持有者的索引；两处写入不一致的风险因此不存在。
- **写锁共享**：注册表与任务账本共用同一写连接或同一把写锁，写事务串行；读接口读最近一次已提交状态，不看未提交写入。
- **读后仍要判**：`get` 到 `occupy` 之间状态可能被其他调用改掉；调度核心不能只信 `get` 的结果，`occupy` 会在自己的事务里重新判定。
- **唯一约束的语义**：`ux_agents_current_task` 冲突在 `occupy` 内部转为 `false`；`ux_agents_session_id` 冲突在 `register` 内部转为 `Ack(ok = false, error = conflict)`，都不把 SQLite 异常原样暴露给调用方。
- **休眠与占用**：`occupy` 在持有 `agent_id` 与 `task_id` 的同时把 `hibernated` 清为 `false`；`mark_hibernated` 只改 `hibernated`，不碰 `state` / `current_task`；`release` 保留 `hibernated`，因此 `busy` + `hibernated=true` 释放后得到 `idle` + `hibernated=true`。

### 5.4 状态机与迁移表

调度核心只通过 `register` / `occupy` / `release` / `mark_hibernated` / `mark_offline` 五个动作改注册表；表中的组合都满足 [datatype.md](../datatype.md) 4.5 的行约束。

| 当前状态 | 动作 | 结果 | 说明 |
| --- | --- | --- | --- |
| 无记录 | `register` | 新增行：`idle`、`hibernated=false`、`current_task=None` | 首次登记；写入 `agent_id`、`profile`、`runtime`、`role=worker`、`capabilities`、`workspace`、`session_id` 与 `updated_at=now`。 |
| 无记录 | `occupy` | 返回 `false` | 不在册，不能占用；调度核心应先 `get` 或 `register`。 |
| 无记录 | `release` | 返回 `Ack(ok=false, error=not_found)` | 无法释放不存在的行。 |
| 无记录 | `mark_hibernated` | 返回 `Ack(ok=false, error=not_found)` | 无法标记不存在的行。 |
| 无记录 | `mark_offline` | 返回 `Ack(ok=false, error=not_found)` | 无法标记不存在的行。 |
| `offline` | `register` | 覆盖为 `idle`、`hibernated=false`、`current_task=None` | 同名新 session 重新登记：写入新的 `profile`、`runtime`、`capabilities`、`workspace`、`session_id`；`offline` 行按约束已无 `current_task`，无需先 `release`。 |
| `offline` | `occupy` | 返回 `false` | 离线不可占用；先由调度核心通过适配器启动 / 恢复 runtime 并以新 session 登记。 |
| `offline` | `release` | 返回 `Ack(ok=true)`，无变更 | 离线行已无占用，幂等成功；保持 `offline`，不恢复 `session_id`。 |
| `offline` | `mark_hibernated` | 返回 `Ack(ok=false, error=conflict)` | 离线行没有可恢复会话，不能标记休眠；需先 `register` 新会话。 |
| `offline` | `mark_offline` | 返回 `Ack(ok=true)`，无变更（若有残留 `session_id` 则清空） | 已是离线且无占用、会话与休眠标记时幂等成功，不重写 `updated_at`、不写审计；若离线行意外还有 `session_id`，本次清空并视为实际变更。 |
| `idle` + `hibernated=false` | `register` | 返回 `Ack(ok=false, error=conflict)` | 在线行已有可用会话；不允许覆盖，避免丢失旧会话或遗留 runtime；正常路径为新 worker 分配新的 `agent_id`。 |
| `idle` + `hibernated=false` | `occupy` | 成功：`busy`、`current_task=task_id`、`hibernated=false` | 写入任务号并提交；占用成功后 `session_id` 保持不变。 |
| `idle` + `hibernated=false` | `release` | 返回 `Ack(ok=true)`，无变更 | 当前无占用，幂等成功；不更新 `updated_at`、不写审计。 |
| `idle` + `hibernated=false` | `mark_hibernated` | 成功：`hibernated=true`，`state` 仍为 `idle` | 应先由调度核心通过 `stop_worker` 结束 runtime；写入 `updated_at = now`。 |
| `idle` + `hibernated=false` | `mark_offline` | 成功：`offline`，清 `current_task`、`session_id`、`hibernated` | 写入 `updated_at = now`；原因只进审计与日志。 |
| `idle` + `hibernated=true` | `register` | 返回 `Ack(ok=false, error=conflict)` | 休眠行仍有可恢复会话，不能被新 session 覆盖；先 `mark_offline` 或使用新 `agent_id`。 |
| `idle` + `hibernated=true` | `occupy` | 成功：`busy`、`current_task=task_id`、`hibernated=false` | 调用方必须先由 worker 适配器 `resume_worker` 恢复同一会话，再占用；占用把休眠标记清回 `false`。 |
| `idle` + `hibernated=true` | `release` | 返回 `Ack(ok=true)`，无变更 | 已无占用，幂等成功；保持 `idle` + `hibernated=true`。 |
| `idle` + `hibernated=true` | `mark_hibernated` | 返回 `Ack(ok=true)`，无变更 | 已休眠，幂等成功；不刷新 `updated_at`、不写审计。 |
| `idle` + `hibernated=true` | `mark_offline` | 成功：`offline`，清 `session_id`、`hibernated` | 明确放弃恢复时使用；保留 `profile` / `runtime` / `workspace`。 |
| `busy` + `hibernated=false` | `register` | 返回 `Ack(ok=false, error=conflict)` | 行仍持有活动任务；不能靠重登记覆盖占用。 |
| `busy` + `hibernated=false` | `occupy`（同一任务） | 返回 `true`，无变更 | 同一 `(agent_id, task_id)` 幂等成功；不重写 `current_task` / `updated_at`，不写审计。 |
| `busy` + `hibernated=false` | `occupy`（别的任务） | 返回 `false` | 一个 worker 至多持有一个任务；不改变行。 |
| `busy` + `hibernated=false` | `release` | 成功：`idle`，清 `current_task`，保留 `session_id`、`hibernated=false` | 写入 `updated_at`，实际变更时写审计。 |
| `busy` + `hibernated=false` | `mark_hibernated` | 成功：`hibernated=true`，`state` 仍为 `busy` | 表示 `blocked` 任务占着会话但 runtime 已停止；或任务终态前 runtime 已结束的过渡态。 |
| `busy` + `hibernated=false` | `mark_offline` | 成功：`offline`，清 `current_task`、`session_id`、`hibernated` | 任务状态不由注册表推进，由调度核心决定任务失败与 lead 触发。 |
| `busy` + `hibernated=true` | `register` | 返回 `Ack(ok=false, error=conflict)` | 活动任务占用且会话可恢复，不能覆盖。 |
| `busy` + `hibernated=true` | `occupy`（同一任务） | 返回 `true`，无变更 | 同一任务的重复占用幂等成功，保持 `busy` + `hibernated=true`；不写审计。 |
| `busy` + `hibernated=true` | `occupy`（别的任务） | 返回 `false` | 一个 worker 至多持有一个任务。 |
| `busy` + `hibernated=true` | `release` | 成功：`idle`，清 `current_task`，保留 `session_id` 与 `hibernated=true` | `blocked` 任务结束（取消 / 截止 / worker 丢失）后的落点；写 `updated_at` 与审计。 |
| `busy` + `hibernated=true` | `mark_hibernated` | 返回 `Ack(ok=true)`，无变更 | 已休眠，幂等成功；不刷新 `updated_at`、不写审计。 |
| `busy` + `hibernated=true` | `mark_offline` | 成功：`offline`，清 `current_task`、`session_id`、`hibernated` | 控制面明确放弃恢复时使用。 |

硬约束：

- **一个 worker 至多一个任务**：`current_task` 只能为空或指向一个任务；`busy` 必有非空 `current_task`。
- **一个任务至多一个持有者**：`ux_agents_current_task` 在数据库层保证；即使两个调用并发，也只有一个更新能提交。
- **一个 session 至多一行**：`ux_agents_session_id` 保证 `idle` / `busy` 行的 `session_id` 唯一；`offline` 行可以没有 `session_id`。
- **`register` 不写忙闲与休眠**：登记结果固定 `idle`、`hibernated=false`、`current_task=None`；`busy` 只能由 `occupy` 产生，`hibernated` 只能由 `mark_hibernated` 产生。
- **`register` 不覆盖在线行**：仅无记录插入或 `offline` 行覆盖；`idle` / `busy`（含休眠）行返回 `conflict`，不关闭旧 session、不调用适配器。
- **`occupy` 清休眠**：调用方保证 runtime 已启动（或已由适配器恢复）后才调用；`occupy` 写入 `busy` / `current_task` 并置 `hibernated=false`。对 `idle` + `hibernated=true` 不先恢复就占用属于调用方违约，注册表无法探测 runtime 是否真的存在。
- **`release` 不清会话与休眠**：只清 `current_task`；`session_id` 与 `hibernated` 保留；`busy` + `hibernated=true` 释放后得到 `idle` + `hibernated=true`。
- **`mark_hibernated` 只写休眠**：只改 `hibernated=true` 与 `updated_at`；不停止 runtime、不改变 `state` / `current_task`；调用方必须先由 worker 适配器确认 runtime 已结束、会话已持久化。
- **`mark_offline` 清占用、会话与休眠**：按 [datatype.md](../datatype.md) 4.5，`offline` 行的 `current_task`、`session_id` 与 `hibernated` 都清空；离线原因不落表，`profile` / `runtime` / `workspace` 保留供审计。
- **离线与休眠互斥**：`offline` 行不得 `hibernated=true`；`hibernated=true` 只允许 `idle` / `busy` 且 `session_id` 非空。
- **记录不删除**：没有 `unregister`；`offline` 行保留，供外部只读查看器判断做过哪些 worker。同名 `register` 只覆盖 `offline` 行，不新增第二行。
- **启动复位**：hub 启动把有 `session_id` 的行置 `idle` + `hibernated=true`、清 `current_task`、更新 `updated_at`，`offline` 保持；不自动重建或重新附加旧 session。
- **`role` 约束**：只有 `role = worker` 能登记；`lead` 既不登记也不出现在 `AgentPage.agents`。

### 5.5 启动复位与生命周期

生命周期：

1. 装配层按「审计 → 任务账本 → 注册表 → worker 适配器与 lead 注入适配器 → 调度核心 → MCP 工具面」的顺序初始化；注册表复用任务账本打开的共享库并完成启动复位；
2. 运行期由调度核心在 worker 适配器 `open_worker` 返回新会话后调用 `register`，得到 `idle` + `hibernated=false` 行；
3. 派发时由调度核心在 runtime 已运行（或已 `resume_worker` 恢复）后调用 `occupy` 把行置 `busy` 并清 `hibernated`；
4. 任务完成、失败、取消或改派后 `release` 清 `current_task`；runtime 进程结束且会话已持久化后（回收、取消、超时、待决策超时、worker 丢失可恢复）由调度核心调用 `mark_hibernated` 置 `hibernated=true`；恢复失败或 runtime 不可恢复时 `mark_offline` 置 `offline` 并清空占用、会话与休眠；
5. hub 运行期间行只增加和更新，不删除；同名 `register` 只覆盖 `offline` 行；
6. hub 下一次启动时，有 `session_id` 的旧行先被统一复位为 `idle` + `hibernated=true`，`offline` 保持，再开始新的登记与按需恢复。

启动复位规则：

- **范围**：对 `agents` 表中所有 `state != offline` 且 `session_id` 非空的行执行 `state = idle`、`hibernated = true`、`current_task = NULL`、`updated_at = now`；`offline` 行保持原样（仍为 `offline`、`hibernated=false`）。`state` 原本是 `idle` 或 `busy` 都统一归位。
- **不自动恢复 session**：即使旧行仍有 `session_id`、`profile`、`runtime`、`workspace`，启动复位也保留这些字段但不调用 worker 适配器、不向 SDK 重新附加或 resume 会话；后续需要 worker 时由调度核心点名后请求适配器 `resume_worker`（休眠行）或 `open_worker`（无可用会话时）。
- **不删行**：旧行保留，外部只读客户端仍可看到 `idle` + `hibernated=true`（可恢复）或 `offline`（不可恢复）；历史任务状态由任务账本负责，不靠注册表恢复。
- **与活动任务收尾的分工**：注册表复位不修改 `tasks`；上一运行 `running` / `blocked` 的任务由调度核心的启动恢复（见 [scheduler.md](scheduler.md) 7.10）逐条置 `failed` 并写触发。注册表只负责把关联的 `current_task` 清空，外部查看器在调度核心启动恢复完成前可能看到任务仍活动而 worker 已空闲的中间态。
- **失败处理**：复位在一个写事务中执行，失败整体回滚并拒绝启动；不做部分复位后继续服务。
- **审计**：复位时对每个实际改变的行投递 `registry.hibernate` 审计，`actor = hub`，参数含 `reason = startup_reset`、复位前的 `state` / `hibernated` 与任务号；未改变的行不写。详细字段见第 10 节。

关闭：

- hub 正常关闭时关闭共享写连接，不额外把在册行改成 `offline` 或 `hibernated`；下一次启动复位统一处理。没有单独的注册表 `close` 接口，也没有刷新接口。

### 5.6 查询、过滤与排序

- `get` 按 `agent_id` 精确匹配，区分大小写；不存在返回 `None`，不报错。
- `page` 读取全部 `agents` 行，逐行转快照，再按 `query` 过滤：`capability` 按能力标签是否包含匹配，`profile` 按相等匹配，`workspace` 按相等匹配，`state` 按枚举相等匹配，`hibernated` 按布尔相等匹配；多个条件同时存在时取交集。
- `capability` / `profile` / `workspace` 为 `None` 或空串时不过滤对应字段；`state` / `hibernated` 为 `None` 时不过滤。
- **排序固定**：`agents` 按 `agent_id` 字典序升序；同一份状态每次返回同样顺序。
- **全部状态都返回**：`offline` 行不隐藏；调用方拿到 `AgentPage.agents` 后自行按 `state` / `hibernated` 筛选可派活对象。
- **不分页**：`AgentQuery` 只有上述五个过滤字段；`page` 一次返回全部匹配行；本组件不增加游标、`limit` 或排序字段。
- **profile 目录不在返回值里**：`page` 返回的 `AgentPage.profiles` 恒为空元组；`agent.list` 用例中，MCP 工具面在 `page` 之后从 hub 配置读取 worker profile，把结果填入 `profiles` 再返回。该顺序见 [top_design.md](../top_design.md) 6.1 的 `agent.list` 调用链与 [mcp.md](../mcp.md) 1。
- **调度核心用法**：按 [scheduler.md](scheduler.md) 7.2，点名 profile 时用 `page(AgentQuery(profile=name, workspace=task.workspace, state=idle))` 找同 profile、同 workspace 的空闲 / 休眠 worker，再在调度核心过滤能力覆盖与回收预留；`hibernated` 字段可单独用于判断是否需 `resume_worker`。
- **快照隔离**：返回的 `AgentDescriptor` 与 `AgentPage` 都是新对象、字段用元组；调用方修改不会影响数据库或注册表内部。

### 5.7 时间、字段与配额

- **时间**：`updated_at` 一律为 ISO 8601 UTC 毫秒字符串，例如 `2026-12-12T10:21:33.512Z`；每次实际写入由注册表取当前时间，同一毫秒内的多次变更允许相等。
- **写入字段**：`updated_at` 不从调用方接收；`descriptor.updated_at` 即使传入也由注册表覆盖。`capabilities` 写入前去重、按字典序排序，按共享存储层的规范 JSON 形式保存，JSON 使用 `ensure_ascii=False`、无多余空格。
- **内部校验上限**：下表是注册表的实现级校验，不改变 [top_design.md](../top_design.md) 的标量类型；超限返回 `invalid_argument`，不截断。

| 字段 | 上限 | 超限行为 |
| --- | --- | --- |
| `agent_id` | 1..64 字符，匹配 `^[A-Za-z0-9][A-Za-z0-9._-]*$` | `invalid_argument` |
| `profile` | 1..64 字符，匹配 `^[A-Za-z0-9][A-Za-z0-9._-]*$` | `invalid_argument` |
| `runtime` | 必须为 `dsh` / `claude` | `invalid_argument` |
| `workspace` | 1..4096 B，非空绝对路径，不含 NUL / 控制字符 | `invalid_argument` |
| `session_id` | 1..256 字符，不含空白与控制字符 | `invalid_argument`（登记时必填） |
| `capabilities` | 至多 16 个标签，每个 1..64 字符，不含空白与控制字符 | `invalid_argument` |
| `reason` | 1..512 B，非空 | `invalid_argument` |
| `role` | 必须为 `worker` | `invalid_argument` |
| 在册行数 | 不设单独配额，由 worker 进程上限与调度核心控制 | 不因数量拒绝；`page` 一次全量返回 |

`profile` 只做名称格式校验，不校验它是否存在于 hub 配置的 profile 目录、也不校验 `runtime` 是否与 profile 配置一致；这些由调度核心在建 worker 时从 hub 配置读取并传给 `register`。`workspace` 只校验绝对路径格式与长度；是否位于允许根目录、是否已存在由 MCP 工具面与调度核心校验。能力标签只做「去重 + 排序 + 长度校验」，不做词表、别名或层级解释；`python` 与 `python3` 视为两个标签。

### 5.8 错误映射

注册表只使用 [top_design.md](../top_design.md) 4.6 / 8 已定义的错误码；返回 `Ack` 的接口在预期业务错误时给出 `Ack(ok = false, error = ErrorEnvelope)`，`get` / `page` / `occupy` 这类没有错误字段的接口把基础设施故障作为异常携带 `ErrorEnvelope` 上抛。没有新增错误码。

| 接口 | 错误码 | 触发点 | 调用方处理 |
| --- | --- | --- | --- |
| `register` | `invalid_argument` | `role` 不是 `worker`；`runtime` 非枚举值；`agent_id` / `profile` / `session_id` / `workspace` 非法或超限；`capabilities` 非法 | 修正 descriptor 后重试；不要用同参数循环重试。 |
| `register` | `conflict` | 同名行处于 `idle` / `busy`（含休眠）；`session_id` 已被另一行登记 | 不要覆盖在线或休眠会话；为新建 worker 分配新的 `agent_id`，或先处理旧任务 / 显式 `mark_offline`。 |
| `register` | `unavailable` | 共享库打不开、写事务失败、拿不到写锁 | 检查 hub 与数据库状态后重试；不要忽略错误继续服务。 |
| `register` | `internal` | 未预期异常 | 带 `trace_id` 查 hub 日志并报给 lead。 |
| `occupy` | 无业务错误码 | 不在册、离线、已持有别的任务、任务已被别的行持有 | 由 `false` 表达；调度核心按 [top_design.md](../top_design.md) 6.2 的派发结果处理，不能把 `false` 当成已占用。 |
| `occupy` | `unavailable` | 共享库故障、写事务失败 | 调度核心保留任务在队列或按失败处理，不假设已占用。 |
| `occupy` | `internal` | 未预期异常 | 带 `trace_id` 查日志。 |
| `release` | `not_found` | `agent_id` 不在册 | 刷新 `agent.list`；启动复位后仍不存在说明该名字从未登记。 |
| `release` | `unavailable` / `internal` | 共享库故障 / 未预期异常 | 重试或查日志；不要静默认为已释放。 |
| `mark_hibernated` | `invalid_argument` | `agent_id` 非法或超限 | 修正参数后重试。 |
| `mark_hibernated` | `not_found` | `agent_id` 不在册 | 刷新 `agent.list`；不要重复标记同一不存在名字。 |
| `mark_hibernated` | `conflict` | 行处于 `offline`，或 `session_id` 为空（不可恢复） | 不伪造休眠；离线行需先 `register` 新会话，活动行需确认会话号存在。 |
| `mark_hibernated` | `unavailable` / `internal` | 共享库故障 / 未预期异常 | 重试或查日志；不要静默认为已休眠。 |
| `mark_offline` | `invalid_argument` | `reason` 为空或超过 512 B；`agent_id` 非法 | 修正原因或参数后重试。 |
| `mark_offline` | `not_found` | `agent_id` 不在册 | 刷新 `agent.list`；不要重复标记同一不存在名字。 |
| `mark_offline` | `unavailable` / `internal` | 共享库故障 / 未预期异常 | 重试或查日志；不要静默认为已离线。 |
| `get` | 无业务错误码 | 不存在返回 `None` | 调用方按不在册处理；不把 `None` 当成数据库故障。 |
| `get` | `unavailable` / `internal` | 读取失败 / 未预期异常（异常携带 `ErrorEnvelope`） | 查日志后重试；不要用旧快照掩盖读取失败。 |
| `page` | 无业务错误码 | 无匹配行返回空元组 | 调用方自行按状态 / 休眠筛选。 |
| `page` | `unavailable` / `internal` | 读取失败 / 未预期异常（异常携带 `ErrorEnvelope`） | 查日志后重试；MCP 工具面按工具错误返回。 |

补充规则：

- 注册表没有 `timeout`、`denied`：不做长轮询、不等待外部事件，也不认证、不鉴权；越权调用属于进程内调用方缺陷。
- `occupy` 的 `false` 不区分原因；调度核心若需要区分 `not_registered` / `offline` / `busy`，应在调用前读 `get`，或用本组件外部日志辅助排查。
- `mark_hibernated` 的 `conflict` 不区分「离线」与「缺会话号」；调用方按当前描述符处理，注册表日志记录原因。
- `register` 对同名在线 / 休眠行统一返回 `conflict`；`offline` 行可覆盖。`register` 不关闭旧 session、不调用适配器，调用方负责确认没有遗留 runtime。
- 数据库打开/校验失败在启动阶段直接拒绝启动，不进入「空表可写」的降级状态；运行期写失败不投递成功审计。

### 5.9 当前 worker 状态查看

数据源就是 `agents` 表；不新建状态表、视图或缓存表，也不在 hub 内提供专用查看器。外部只读 SQLite 客户端直接打开 `state/hub.db` 读取 `agents`，需要任务详情时用 `current_task = tasks.task_id` 关联 `tasks`。

| 展示项 | 来源 |
| --- | --- |
| Worker 名称 | `agents.agent_id` |
| worker profile | `agents.profile` |
| 运行时 | `agents.runtime` |
| 能力 | `agents.capabilities` |
| workspace | `agents.workspace` |
| 忙闲 / 在线 | `agents.state` |
| 是否休眠可恢复 | `agents.hibernated` |
| 当前任务 | `agents.current_task` |
| 当前会话 | `agents.session_id` |
| 任务目标、状态、截止时间 | `tasks.goal`、`tasks.state`、`tasks.deadline`（按 `current_task` 关联） |
| 最近变更 / 状态新鲜度 | `agents.updated_at` |

外部查看器只读打开库，不写 `agents`、不写任务、不参与写锁竞争；注册表必须在返回前提交事务，所以查看器看到的是最近一次已提交状态。`agents` 只保留当前运行态快照：hub 启动后，上一运行有会话的 worker 被置为空闲并标记休眠，因此打开查看器看到 `idle` + `hibernated = true` 表示会话可在下次点名时恢复，`offline` 行不可恢复；hub 是否在运行、runtime 是否存活不能仅从文件推断，需结合 `updated_at` 与审计日志。worker 状态历史看审计日志，不在本表。专用查看器、导出文件与历史视图属于 [proposal.md](../proposal.md)。

## 6. 身份与权限

注册表不认证、不鉴权，只信任 hub 进程内的固定调用方；它靠调用方向表与数据库约束守住数据一致性，不替代 MCP 工具面的身份矩阵。

### 6.1 允许的调用方

| 调用方 | 可调接口 / 动作 | 说明 |
| --- | --- | --- |
| 调度核心 | `register`、`occupy`、`release`、`mark_hibernated`、`mark_offline`、`get`、`page` | 唯一能写占用、休眠与离线状态的调用方；worker 适配器启动 / 恢复 / 结束 runtime 后由调度核心调用写接口，适配器本身不写注册表。 |
| MCP 工具面 | `page` | `agent.list` 的读取端；它再从 hub 配置读取 worker profile 补齐 `profiles`，并负责身份绑定（`hub/hello`）与工具权限。 |
| 装配层 | 打开共享库、触发启动复位 | 启动阶段一次性执行；复位在对外接受调用前完成。 |
| 外部只读 SQLite 客户端 | 只读 `state/hub.db` | 不属于注册表接口；只读 `agents` 与 `tasks`，不写表、不参与写锁。 |

除上述部件外，任何模块都不得直接访问 `agents` 表；需要数据就走接口。注册表不暴露为 MCP 工具、不开 TCP 端口、不接受任意 Agent 通过 MCP 直接调用。lead session 不登记，`agent.list` 的 `agents` 里只有 worker；MCP 连接绑定的 `lead` 身份只用于工具权限，不会写入注册表。worker 适配器与 lead 注入适配器不直接调用注册表；它们通过调度核心的回调间接影响注册表。

### 6.2 线程与事务纪律

- 所有接口是同步方法，不 `await`、不 sleep；在 hub 的事件循环线程或共享存储层的串行调用下执行。
- 写入必须拿共享写锁并在一个 `BEGIN IMMEDIATE` 事务内完成；读接口只读已提交快照，不能用读取结果做后续写入的依据。
- 注册表不在内存里维护权威状态，也不在事件循环外直接改 `agents`；跨线程调用必须先排回共享存储层的串行执行入口。
- 日志只记 `agent_id`、`task_id`、`profile` 名、`runtime`、状态、休眠、错误码与行数；不记任务正文、用户任务原文、profile 工具/权限内容或数据库完整路径之外的密钥。
- 值全部使用参数绑定，不拼接 SQL 文本；SQLite 的 `NULL` 对应代码侧 `None`，时间统一 ISO 8601 UTC 毫秒。

## 7. 接口规格

约定：`meta` 是 [top_design.md](../top_design.md) 5.3 的 `RequestMeta`；五个写接口必传，用于审计串联，缺失属于调用方实现错误。`get` 与 `page` 不带 `meta`，不写审计。所有接口都在事务提交或读取完成后同步返回，没有异步回调。`Ack` 失败时携带 `ErrorEnvelope`；没有错误字段的接口以异常携带 `ErrorEnvelope`（见 5.8）。

### 7.1 register

```python
register(descriptor: AgentDescriptor, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `descriptor.agent_id` | `AgentId` | 在册名；无记录插入新行，仅同名 `offline` 行可被覆盖 | 无 |
| `descriptor.profile` | `ProfileName` | hub 配置的 worker profile 名 | 无 |
| `descriptor.runtime` | `RuntimeKind` | 该 worker 的运行时类型（`dsh` / `claude`） | 无 |
| `descriptor.role` | `str` | 必须是 `worker`；lead 不登记 | `"worker"` |
| `descriptor.capabilities` | `tuple[Capability, ...]` | 能力标签，去重排序后保存 | `()` |
| `descriptor.workspace` | `WorkspacePath` | 会话绑定的绝对工作目录 | 无 |
| `descriptor.state` | `AgentState` | 不读取；登记结果固定写 `idle` | `AgentState.IDLE` |
| `descriptor.hibernated` | `bool` | 不读取；登记结果固定写 `false` | `False` |
| `descriptor.current_task` | `TaskId \| None` | 不读取；登记结果固定写 `None` | `None` |
| `descriptor.session_id` | `SessionId \| None` | 适配器返回的 worker 会话号；登记时必须非空 | `None` |
| `descriptor.updated_at` | `Timestamp` | 不读取；由注册表写当前时间 | 无 |
| `meta` | `RequestMeta` | `trace_id` 与 `actor`，用于审计串联 | 无 |

- 返回：`Ack(ok = true)`；无记录时插入新行，同名 `offline` 行覆盖同一行，写入 `state = idle`、`hibernated = false`、`current_task = None`、`updated_at = now`，保存 `agent_id`、`profile`、`runtime`、`role = worker`、`capabilities`、`workspace`、`session_id`。
- 错误：`invalid_argument`（`role` 不是 `worker`，`runtime` 非枚举值，`agent_id` / `profile` / `workspace` / `session_id` 非法或超限，`capabilities` 非法）、`conflict`（同名行处于 `idle` / `busy`（含休眠），或 `session_id` 已被另一行登记）、`unavailable`（共享库故障）、`internal`。
- 角色与来源：`descriptor.role` 必须是 `worker`；lead session 不登记，遇到 `role = lead` 返回 `invalid_argument` 且不写行、不写审计。`profile` 与 `runtime` 只按格式与枚举校验，profile 存在性与 runtime 映射由调度核心从 hub 配置确认；注册表不调用适配器。
- 同名覆盖：无记录时插入；已有同 `agent_id` 行处于 `offline` 时用本次 descriptor 覆盖同一行，不产生第二行；处于 `idle` / `busy`（含休眠）时返回 `conflict`，调用方必须先处理旧任务或显式 `mark_offline`，不能靠重登记覆盖占用或休眠会话。覆盖只改注册表行，不关闭旧 session。
- 幂等：相同 `agent_id` 重复登记在行仍 `idle`（无记录时第二次已在线）会返回 `conflict`，不是无副作用幂等键；调用方不能用 `register` 当心跳或探测。只有 `offline` 行可被重复覆盖直到转为在线。
- 备注：`descriptor.state`、`descriptor.hibernated`、`descriptor.current_task`、`descriptor.updated_at` 不作为写入输入；`session_id` 非空来自 `idle` 行的表级约束。写事务提交成功后投递 `registry.register` 审计。

### 7.2 occupy

```python
occupy(agent_id: AgentId, task_id: TaskId, meta: RequestMeta) -> bool
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 要占用的 worker session | 无 |
| `task_id` | `TaskId` | 要派给它的任务，必须已在 `tasks` 表存在 | 无 |
| `meta` | `RequestMeta` | `trace_id` 与 `actor`（调度核心） | 无 |

- 返回：`true` 表示占用成功（行变为 `busy`、`current_task = task_id`、`hibernated = false`）；`false` 表示未占用且行不变。`false` 的可能原因：不在册、离线、已持有别的任务、该任务已被别的行持有。
- 错误：没有业务错误通道；状态不满足一律返回 `false`，不构造 `not_found` / `conflict`。共享库故障以异常携带 `ErrorEnvelope(unavailable)`；未预期异常为 `internal`。
- 幂等：同一 `(agent_id, task_id)` 重复调用返回 `true`，不重写 `current_task` / `hibernated` / `updated_at`，不写审计；同一 Agent 换另一个 `task_id` 返回 `false`。
- 前置条件：调用方保证 worker runtime 已由 worker 适配器启动或已 `resume_worker` 恢复；`occupy` 因此把 `idle` + `hibernated=true`（已恢复的休眠 worker）写为 `busy` + `hibernated=false`。对未恢复的休眠行直接 `occupy` 会清掉休眠标记，属于调用方违约，注册表不能探测 SDK 进程是否真的存在。
- 事务与唯一性：`occupy` 在同一写事务内读行、判定状态并更新；任务已被别行持有时由 `ux_agents_current_task` 导致更新失败，事务回滚并返回 `false`。不依赖调用方先查重。
- 备注：调度核心在调用前应已校验在册、空闲、能力覆盖、workspace 绑定与一个 worker 一个任务；`occupy` 只做注册表侧的一个任务一个持有者检查，不检查任务状态、截止时间、能力标签，也不读 `tasks` 内容。`task_id` 必须已存在于 `tasks`；不满足外键时事务回滚，调用方视为未占用并核查任务。

### 7.3 release

```python
release(agent_id: AgentId, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 要释放的 worker session | 无 |
| `meta` | `RequestMeta` | `trace_id` 与 `actor`（调度核心） | 无 |

- 返回：`Ack(ok = true)`。行有占用时清空 `current_task`、`busy → idle`、保留 `session_id` 与 `hibernated`、更新 `updated_at`；`offline` 行保持 `offline`；`idle` 行无变化。
- 错误：`not_found`（`agent_id` 不在册）、`unavailable`（共享库故障）、`internal`。
- 幂等：重复释放返回成功；已空闲或已离线时无操作，不更新 `updated_at`、不写审计。
- 备注：接口不带 `task_id`，释放的是该行当前持有的任务；调用方必须保证自己释放的就是调度核心以为的那一单。当前一个 worker 同时只持有一个任务，该前提成立；若未来允许一个 worker 排队多个任务，需要给 `release` 增加任务校验（记入 13.2）。`busy` + `hibernated=true`（`blocked` 任务占用、runtime 已停）释放后得到 `idle` + `hibernated=true`，会话仍可恢复。实际清空任务时投递 `registry.release` 审计。

### 7.4 mark_hibernated

```python
mark_hibernated(agent_id: AgentId, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 要标记休眠的 worker session | 无 |
| `meta` | `RequestMeta` | `trace_id` 与 `actor`（调度核心） | 无 |

- 返回：`Ack(ok = true)`；首次或从 `hibernated=false` 调用时写入 `hibernated = true`、`updated_at = now`，`state` 保持 `idle` 或 `busy`；已是休眠时无变更，幂等成功。
- 错误：`invalid_argument`（`agent_id` 非法或超限）、`not_found`（`agent_id` 不在册）、`conflict`（行处于 `offline`，或 `session_id` 为空不可恢复）、`unavailable`、`internal`。
- 幂等：重复标记同一已休眠行返回成功；不刷新 `updated_at`、不写审计。
- 备注：调用方必须先由 worker 适配器 `stop_worker` 确认 runtime 进程已结束、会话由 SDK 持久化存储保存；注册表只记标记，不停止 runtime、不读会话存储、不修改 `current_task` 与 `state`。`busy` + `hibernated=true` 只用于 `blocked` 任务占着会话但 runtime 已停止（或任务终态前 runtime 已结束的过渡态）；`idle` + `hibernated=true` 是正常回收后的可恢复空闲。实际改变时投递 `registry.hibernate` 审计。

### 7.5 mark_offline

```python
mark_offline(agent_id: AgentId, reason: str, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 要标记的 worker session | 无 |
| `reason` | `str` | 离线原因；只进审计与日志，不落表 | 无 |
| `meta` | `RequestMeta` | `trace_id` 与 `actor`（调度核心） | 无 |

- 返回：`Ack(ok = true)`；首次或从在线 / 休眠状态调用时写入 `state = offline`、`current_task = None`、`session_id = None`、`hibernated = false`、`updated_at = now`；已是 `offline` 且无占用、无会话、无休眠标记时无变更，幂等成功。
- 错误：`invalid_argument`（`reason` 为空或超过 512 B、`agent_id` 非法）、`not_found`（`agent_id` 不在册）、`unavailable`、`internal`。
- 幂等：重复标记同一离线行返回成功；已离线行的状态、时间与审计均不重复写。若离线行意外还有 `session_id` 或 `hibernated`，本次调用会清空它们并更新 `updated_at`（视为实际变更）。
- 备注：本接口只改 `agents` 行，不修改 `tasks`、不取消轮次、不产生 lead 触发；任务失败或改派由调度核心根据 `on_worker_lost` / 恢复失败自行推进。离线原因不保存在 `AgentDescriptor` 中，调用方需要查原因时看审计与日志。`mark_offline` 用于恢复失败（worker `offline`）或 worker runtime 不可恢复的丢失；正常回收休眠用 `mark_hibernated`。实际变更时投递 `registry.offline` 审计。

### 7.6 get

```python
get(agent_id: AgentId) -> AgentDescriptor | None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 要查的 worker session | 无 |

- 返回：当前快照；不在册返回 `None`。
- 错误：无业务错误；不存在不报错。共享库读取失败以异常携带 `ErrorEnvelope(unavailable)`，未预期异常为 `internal`。
- 幂等：天然幂等，只读，不写审计、不更新 `updated_at`。
- 备注：调度核心派发前用它看在册、忙闲 / 休眠、能力、workspace、当前任务与会话号；`get` 到 `occupy` 之间状态可能变化，`occupy` 仍会重新判定，不能只信这次读。返回不可变快照，调用方修改不影响数据库。

### 7.7 page

```python
page(query: AgentQuery) -> AgentPage
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `query.capability` | `Capability \| None` | 只看具备该标签的 worker；空或 `None` 不过滤 | `None` |
| `query.profile` | `ProfileName \| None` | 只看该 profile 的 worker session；空或 `None` 不过滤 | `None` |
| `query.workspace` | `WorkspacePath \| None` | 只看绑定该 workspace 的 worker；空或 `None` 不过滤 | `None` |
| `query.state` | `AgentState \| None` | 只看该状态的 worker；`None` 不过滤 | `None` |
| `query.hibernated` | `bool \| None` | 只看正在运行（`false`）或已休眠（`true`）的 worker；`None` 不过滤 | `None` |

- 返回：`AgentPage`；`agents` 含全部状态的快照，按 `agent_id` 升序；`profiles` 固定为空元组（由 MCP 工具面从 hub 配置补齐，见 5.6）。多个过滤条件同时存在时取交集。
- 错误：无业务错误；无匹配返回空元组。共享库读取失败以异常携带 `ErrorEnvelope(unavailable)`，未预期异常为 `internal`。
- 幂等：天然幂等，只读，不写审计、不更新 `updated_at`、不缓存结果。
- 备注：`agent.list` 只把 `query.capability` 暴露给调用方；调度核心内部用 `query.profile`、`query.workspace`、`query.state` 与 `query.hibernated` 找同 profile、同 workspace 的空闲 / 休眠 worker。`page` 不调用适配器、不返回 profile 目录、不分页；每次调用生成新快照。MCP 工具面在拿到 `AgentPage` 后从 hub 配置读取 `WorkerProfile`，填入 `profiles` 再交给 `agent.list`，该补齐不在注册表接口内。

## 8. 调用时序

本节每张图先写过程、调用方、输入与输出，再给编号步骤；编号与图中 `autonumber` 一一对应，`Note` 不占编号。图只画成功路径；参数非法、状态不允许、名字不存在与数据库故障等分支写在 5.4、5.8、7 与 9.1。

### 8.1 register

过程：一次登记或覆盖 `offline` 行；调用方：调度核心；输入：`AgentDescriptor` 与 `RequestMeta`；输出：`Ack`，成功后行为 `idle`、`hibernated=false`。

```mermaid
sequenceDiagram
    autonumber
    participant S as 调度核心
    participant R as register
    participant V as validate_descriptor
    participant C as check_transition
    participant D as SQLite agents 表
    participant A as 审计日志

    S->>R: register(descriptor, meta)
    R->>V: validate_descriptor(descriptor)
    V-->>R: 规范化字段 / invalid_argument
    R->>D: BEGIN IMMEDIATE 读同名行
    D-->>R: 行或 None
    R->>C: check_transition(行, register)
    C-->>R: 允许（无记录或 offline）/ conflict
    R->>D: INSERT 或覆盖 offline 行：idle、hibernated=false、current_task=NULL、updated_at=now
    D-->>R: 提交（或唯一约束冲突）
    R-->>S: Ack(ok=true)
    R->>A: emit(registry.register)
```

1. 调度核心在 worker 适配器 `open_worker` 返回 `SessionHandle` 后，把 `AgentDescriptor`（`agent_id`、`profile`、`runtime`、`workspace`、`role = worker`、`capabilities`、`session_id`）与本次调用的 `RequestMeta` 交给 `register`；输入来自适配器句柄与 hub 配置的 profile。
2. `register` 调 `validate_descriptor`，输入第 1 步的 descriptor，校验 `agent_id`、`profile`、`runtime`、`workspace`、`session_id`、`role` 与能力标签的格式和上限。
3. `validate_descriptor` 返回规范化字段，或短路返回 `invalid_argument`；返回结果进入写事务。
4. `register` 用 `agent_id` 在写事务中读同名行，输入第 1 步的 `agent_id`，输出现有行或 `None`。
5. SQLite 返回现有行或 `None`；`None` 表示首次登记，`offline` 行表示可覆盖，`idle` / `busy`（含休眠）行将返回 `conflict`。
6. `register` 把现有行与 `register` 动作交给 `check_transition`，判定是否允许写入。
7. `check_transition` 返回允许（无记录或 `offline`）或 `conflict`；行仍为 `idle` / `busy` 时返回 `conflict`，不进入写入。
8. 允许时 `register` 写 `agents` 表：无记录 INSERT，同名 `offline` 行 UPDATE；写入 `state = idle`、`hibernated = false`、`current_task = NULL`、`session_id`、`profile`、`runtime`、`workspace`、`capabilities` 与 `updated_at = now`。
9. SQLite 提交事务；若 `session_id` 与另一行冲突，唯一约束失败，事务回滚并返回 `conflict`。
10. `register` 向调度核心返回 `Ack(ok = true)`；失败时返回带 `ErrorEnvelope` 的 `Ack`。
11. 提交成功后 `register` 向审计日志投递 `AuditRecord(registry.register)`；审计投递失败不回滚第 8 步的写入。

### 8.2 occupy

过程：一次派发前的占用；调用方：调度核心；输入：`AgentId`、`TaskId`、`RequestMeta`；输出：`true` / `false`。

```mermaid
sequenceDiagram
    autonumber
    participant S as 调度核心
    participant O as occupy
    participant C as check_transition
    participant D as SQLite agents 表
    participant A as 审计日志

    S->>O: occupy(agent_id, task_id, meta)
    O->>D: BEGIN IMMEDIATE 读同名行
    D-->>O: 行或 None
    O->>C: check_transition(行, occupy, task_id)
    C-->>O: 允许 / false
    O->>D: UPDATE state=busy、current_task=task_id、hibernated=false、updated_at=now
    D-->>O: 提交或唯一约束冲突
    O-->>S: true / false
    O->>A: emit(registry.occupy)
```

1. 调度核心拿到待派任务与 lead 点名的在册 `agent_id`（或 profile 选中的 worker），在 runtime 已启动 / 恢复后调 `occupy(agent_id, task_id, meta)`；输入来自派发上下文与 `RequestMeta`。
2. `occupy` 在写事务中按 `agent_id` 读行，输入第 1 步的 `agent_id`，输出当前行或 `None`。
3. SQLite 返回行或 `None`；`None` 或状态不是可占用时后续返回 `false`。
4. `occupy` 调 `check_transition`，输入现有行、`occupy` 动作与第 1 步的 `task_id`，判定不在册、离线、忙碌与任务已占用等情况。
5. `check_transition` 返回允许或 `false`；若现有行已 `busy` 且 `current_task = task_id`，跳过第 6、7、9 步，直接在第 8 步返回 `true`。
6. 允许且不是重复占用时，`occupy` 更新 `agents` 表：`state = busy`、`current_task = task_id`、`hibernated = false`、`updated_at = now`；输入为第 1 步的 `task_id` 与第 3 步确认的空闲 / 休眠行。
7. SQLite 提交事务；若任务已被别的行持有，`ux_agents_current_task` 使更新失败，事务回滚并返回 `false`。
8. `occupy` 向调度核心返回 `true` 或 `false`；`false` 不区分原因，行保持不变。
9. 只有实际从空闲改为忙碌时才向审计日志投递 `AuditRecord(registry.occupy)`；`false` 与同任务幂等命中不写审计。

### 8.3 release

过程：一次释放；调用方：调度核心；输入：`AgentId`、`RequestMeta`；输出：`Ack`，有占用时清空并回到 `idle`，保留 `session_id` 与 `hibernated`。

```mermaid
sequenceDiagram
    autonumber
    participant S as 调度核心
    participant R as release
    participant C as check_transition
    participant D as SQLite agents 表
    participant A as 审计日志

    S->>R: release(agent_id, meta)
    R->>D: BEGIN IMMEDIATE 读同名行
    D-->>R: 行或 None
    R->>C: check_transition(行, release)
    C-->>R: 允许 / not_found
    R->>D: UPDATE 清 current_task；busy→idle；保留 session_id、hibernated；updated_at=now
    D-->>R: 提交
    R-->>S: Ack(ok=true)
    R->>A: emit(registry.release)
```

1. 调度核心在任务完成、取消、失败或占用会话不再持有任务后调 `release(agent_id, meta)`；输入是待释放的 `agent_id` 与本次 `RequestMeta`。
2. `release` 在写事务中按 `agent_id` 读行，输入第 1 步的 `agent_id`，输出当前行或 `None`。
3. SQLite 返回行或 `None`。
4. `release` 调 `check_transition`，输入现有行与 `release` 动作，判定行是否存在。
5. `check_transition` 返回允许或 `not_found`；行不存在时后续不更新。
6. 有占用时 `release` 更新 `agents` 表：清空 `current_task`、`busy` 改 `idle`、保留 `session_id` 与 `hibernated`、写入 `updated_at = now`；`offline` 保持、`idle` 无操作时跳过第 6、7、9 步，直接在第 8 步返回成功。
7. SQLite 提交事务，确认第 6 步的更新。
8. `release` 向调度核心返回 `Ack(ok = true)`；失败时返回带 `ErrorEnvelope` 的 `Ack`。
9. 实际清空占用时向审计日志投递 `AuditRecord(registry.release)`，`task_id` 填被释放的任务号；空闲或离线无操作不写审计。

### 8.4 mark_hibernated

过程：一次休眠标记；调用方：调度核心（回收、取消、超时或 worker 丢失可恢复之后）；输入：`AgentId`、`RequestMeta`；输出：`Ack`，行变为 `hibernated=true` 且 `state` 不变。

```mermaid
sequenceDiagram
    autonumber
    participant S as 调度核心
    participant H as mark_hibernated
    participant C as check_transition
    participant D as SQLite agents 表
    participant A as 审计日志

    S->>H: mark_hibernated(agent_id, meta)
    H->>D: BEGIN IMMEDIATE 读同名行
    D-->>H: 行或 None
    H->>C: check_transition(行, hibernated)
    C-->>H: 允许 / conflict / not_found
    H->>D: UPDATE hibernated=true、updated_at=now（state 不变）
    D-->>H: 提交
    H-->>S: Ack(ok=true)
    H->>A: emit(registry.hibernate)
```

1. 调度核心在 worker 适配器 `stop_worker` 确认 runtime 已结束（回收 / 取消 / 超时 / `on_question_timeout`），或 `on_worker_lost(recoverable=true)` 报告会话仍可恢复后，调 `mark_hibernated(agent_id, meta)`；输入来自第 1 步的 `agent_id` 与本次 `RequestMeta`。
2. `mark_hibernated` 在写事务中按 `agent_id` 读行，输入第 1 步的 `agent_id`，输出当前行或 `None`。
3. SQLite 返回行或 `None`；`None` 后续返回 `not_found`。
4. `mark_hibernated` 调 `check_transition`，输入现有行与 `hibernated` 动作，判定行是否存在、是否 `offline`、是否有 `session_id`。
5. `check_transition` 返回允许或 `conflict` / `not_found`；`offline` 或缺 `session_id` 返回 `conflict`，不进入写入。
6. 行存在且允许时 `mark_hibernated` 更新 `agents` 表：`hibernated = true`、`updated_at = now`；`state` 保持 `idle` 或 `busy`，`current_task`、`session_id`、`profile`、`runtime`、`workspace` 不变。
7. SQLite 提交事务。
8. `mark_hibernated` 向调度核心返回 `Ack(ok = true)`；失败时返回带 `ErrorEnvelope` 的 `Ack`。
9. 实际从 `hibernated=false` 改为 `true` 时向审计日志投递 `AuditRecord(registry.hibernate)`；幂等命中不写审计。

### 8.5 mark_offline

过程：一次离线标记；调用方：调度核心（恢复失败或 worker 丢失不可恢复时）；输入：`AgentId`、原因与 `RequestMeta`；输出：`Ack`，行变为 `offline` 且清空占用、会话与休眠。

```mermaid
sequenceDiagram
    autonumber
    participant S as 调度核心
    participant O as mark_offline
    participant V as validate_reason
    participant C as check_transition
    participant D as SQLite agents 表
    participant A as 审计日志

    S->>O: mark_offline(agent_id, reason, meta)
    O->>V: validate_reason(reason)
    V-->>O: 合法原因 / invalid_argument
    O->>D: BEGIN IMMEDIATE 读同名行
    D-->>O: 行或 None
    O->>C: check_transition(行, offline)
    C-->>O: 允许 / not_found
    O->>D: UPDATE state=offline、current_task=NULL、session_id=NULL、hibernated=false、updated_at=now
    D-->>O: 提交
    O-->>S: Ack(ok=true)
    O->>A: emit(registry.offline)
```

1. 调度核心收到恢复失败或 `on_worker_lost(recoverable=false)` 等信号后，调 `mark_offline(agent_id, reason, meta)`；输入来自回调中的 `agent_id`、原因与本次 `RequestMeta`。
2. `mark_offline` 调 `validate_reason`，输入第 1 步的 `reason`，校验非空且不超过 512 B。
3. `validate_reason` 返回合法原因，或短路返回 `invalid_argument`；合法原因进入后续步骤。
4. `mark_offline` 在写事务中按 `agent_id` 读行，输入第 1 步的 `agent_id`，输出当前行或 `None`。
5. SQLite 返回行或 `None`。
6. `mark_offline` 调 `check_transition`，输入现有行与 `offline` 动作，判定行是否存在。
7. `check_transition` 返回允许或 `not_found`；行不存在时不更新。
8. 行存在时 `mark_offline` 更新 `agents` 表：`state = offline`、`current_task = NULL`、`session_id = NULL`、`hibernated = false`、`updated_at = now`；已是离线且无占用无会话无休眠时跳过第 8、9、11 步，直接在第 10 步返回成功。
9. SQLite 提交事务，确认第 8 步的更新。
10. `mark_offline` 向调度核心返回 `Ack(ok = true)`。
11. 实际改变状态时向审计日志投递 `AuditRecord(registry.offline)`，`task_id` 填被清空前的任务号；无操作不写审计。

### 8.6 get

过程：一次单条查询；调用方：调度核心；输入：`AgentId`；输出：`AgentDescriptor` 或 `None`。

```mermaid
sequenceDiagram
    autonumber
    participant S as 调度核心
    participant G as get
    participant D as SQLite agents 表
    participant P as to_descriptor

    S->>G: get(agent_id)
    G->>D: SELECT 行 WHERE agent_id=?
    D-->>G: 行或 None
    G->>P: to_descriptor(行)
    P-->>G: AgentDescriptor
    G-->>S: AgentDescriptor 或 None
```

1. 调度核心把要查的 `agent_id` 交给 `get`；输入来自派发前的目标选择、恢复判断或排障上下文。
2. `get` 用 `agent_id` 从只读快照查 `agents` 表，输入第 1 步的 `agent_id`，输出匹配行或 `None`。
3. SQLite 返回行或 `None`；不存在时后续跳过第 4–5 步。
4. 存在时 `get` 调 `to_descriptor`，输入内部行，输出不可变快照。
5. `to_descriptor` 返回 `AgentDescriptor`，字段与 `agents` 行一一对应。
6. `get` 把快照或 `None` 返回给调度核心；不写审计、不更新 `updated_at`。

### 8.7 page

过程：一次在册 worker 列表查询；调用方：MCP 工具面（调度核心走同一接口）；输入：`AgentQuery`；输出：`AgentPage`，其中 `profiles` 为空。

```mermaid
sequenceDiagram
    autonumber
    participant M as MCP agent_list
    participant P as page
    participant D as SQLite agents 表
    participant T as to_descriptor
    participant F as filter_agents

    M->>P: page(query)
    P->>D: SELECT 全部 agents 行 ORDER BY agent_id
    D-->>P: 行元组
    P->>T: to_descriptor(每行)
    T-->>P: AgentDescriptor 元组
    P->>F: filter_agents(descriptors, query)
    F-->>P: 过滤后的元组
    P->>P: 组装 AgentPage，profiles 为空
    P-->>M: AgentPage
```

1. `agent.list` 把 `AgentQuery`（MCP 只填 `capability`，其余字段为 `None`）交给 `page`；输入来自工具参数。
2. `page` 从 SQLite 读取全部 `agents` 行并按 `agent_id` 升序返回，输入为空查询条件，输出行元组。
3. SQLite 返回当前全部行的元组。
4. `page` 逐行调 `to_descriptor`，输入第 3 步的行元组，输出快照元组。
5. `to_descriptor` 返回全部 `AgentDescriptor`（含 `runtime`、`workspace`、`hibernated`）。
6. `page` 调 `filter_agents`，输入第 5 步的快照元组与第 1 步的 `AgentQuery`，按 `capability`、`profile`、`workspace`、`state`、`hibernated` 取交集过滤。
7. `filter_agents` 返回过滤后的快照元组；所有过滤条件都为 `None` 时原样返回。
8. `page` 组装 `AgentPage`：`agents` 为第 7 步的结果，`profiles` 固定为空元组。
9. `page` 把 `AgentPage` 返回给 MCP 工具面；MCP 随后从 hub 配置读取 worker profile 补齐 `profiles`，这不属于注册表调用，也不改变注册表返回。

## 9. 处理流程

### 9.1 写接口统一流程

```mermaid
flowchart TD
    A["收到写接口 register / occupy / release / mark_hibernated / mark_offline"] --> B{"参数与配额合法？"}
    B -- 否 --> E1["invalid_argument 或 false"]
    B -- 是 --> C["BEGIN IMMEDIATE 读同名 agents 行"]
    C --> D{"按 5.4 迁移表判定"}
    D -- 不允许 --> E2["conflict / not_found / false"]
    D -- 允许 --> F{"有实际状态变化？"}
    F -- 否 --> E3["Ack(ok) 或 true，无审计"]
    F -- 是 --> G["INSERT / UPDATE agents 行"]
    G -- 唯一约束冲突 --> E4["回滚：conflict 或 false"]
    G --> H["COMMIT"]
    H --> I["emit AuditRecord"]
    I --> J["返回 Ack / true"]
```

说明：`register` 的参数校验包括 `role`、`agent_id`、`profile`、`runtime`、`workspace`、`session_id` 与能力；`mark_offline` 的参数校验包括 `reason`；`mark_hibernated` 校验 `agent_id`；`occupy` 的状态失败全部走 `false`；`register` 遇到同名在线 / 休眠行走 `conflict`，`release` / `mark_hibernated` / `mark_offline` 不存在走 `not_found`。只有提交成功且实际改变状态的写调用才投递审计；错误与幂等无操作不写审计，按 5.8 返回。

### 9.2 启动、打开与复位

```mermaid
flowchart TD
    A["hub 启动"] --> B["装配层打开 state/hub.db（与任务账本同一套打开与校验）"]
    B --> C{"文件可打开、quick_check 通过且 user_version 为当前版本？"}
    C -- 否 --> E["返回 unavailable，拒绝启动"]
    C -- 是 --> D["BEGIN IMMEDIATE：有 session_id 的行置 idle、hibernated=true、current_task=NULL、updated_at=now；offline 行保持"]
    D --> F["COMMIT 并对实际变更行投递启动复位审计"]
    F --> G{"旧行是否存在？"}
    G -- 是 --> H["保留行：idle+hibernated 可恢复，offline 不可恢复"]
    G -- 否 --> I["agents 表为空"]
    H --> J["进入运行期；不自动恢复或重新附加旧 session"]
    I --> J
    J --> K["调度核心按需请求 worker 适配器 resume_worker 或 open_worker，并以已有或新的 agent_id 登记"]
```

启动复位是注册表唯一在接口之外主动改表的行为；它只把有会话的旧行归位为 `idle` + `hibernated=true`，不删除、不重建 session、不恢复任务。打开校验失败时不进入运行期；本期不做 schema 迁移，不自动删库重建。上一运行 `running` / `blocked` 任务的失败收尾由调度核心的启动恢复另行执行（见 [scheduler.md](scheduler.md) 7.10），`queued` 任务保持且不自动派发。

### 9.3 外部只读查看当前 worker 状态

```mermaid
flowchart LR
    V["外部只读 SQLite 客户端"] --> DB[("state/hub.db")]
    DB --> A["agents 表"]
    DB --> T["tasks 表"]
    A --> J["按 current_task 关联 tasks"]
    T --> J
    J --> O["展示 worker 状态、休眠状态与任务详情"]
```

这是外部查看路径，不是注册表接口；查看器只读、不写表、不参与写锁。`agents` 与 `tasks` 的字段定义分别见 [datatype.md](../datatype.md) 4.5 与 4.2。启动后 `idle` + `hibernated=true` 表示会话可恢复，`offline` 不可恢复。

## 10. 审计

注册表只对**实际改变状态的写调用**和启动复位写审计；失败的写调用、无操作幂等命中与只读调用都不写。成功时在写事务提交后投递；投递失败不回滚状态。

| 接口 / 动作 | `kind` | `task_id` | `args` 摘要 |
| --- | --- | --- | --- |
| `register` | `registry.register` | `None` | `agent_id`、`profile`、`runtime`、`workspace`、`role`、能力个数、`session_id` 是否提供、覆盖前状态；不记完整描述符 |
| `occupy` | `registry.occupy` | 本次 `task_id` | `agent_id`、`task_id`、占用前 `hibernated` |
| `release` | `registry.release` | 被清空前的 `current_task` 或 `None` | `agent_id`、释放前的任务号、保留的 `hibernated` |
| `mark_hibernated` | `registry.hibernate` | 当前 `current_task` 或 `None` | `agent_id`、`state`、`current_task`、`reason`（若有） |
| `mark_offline` | `registry.offline` | 被清空前的 `current_task` 或 `None` | `agent_id`、`reason`、释放前的任务号与 `session_id`、清空前的 `hibernated` |
| 启动复位 | `registry.hibernate` | 被清空前的 `current_task` 或 `None` | `agent_id`、`reason = startup_reset`、复位前的 `state` / `hibernated` 与会话号 |

通用字段：

- `layer = hub`；`actor` 取 `meta.actor`，启动复位取 `hub`；`target = agent_id`；`trace_id` 取 `meta.trace_id`，启动复位使用装配层生成的启动追踪号；`method` 为对应接口名或 `reset_startup_sessions`；`result = ok`。
- 只记摘要：`reason` 原样记录（受 5.7 的 512 B 上限约束）；不记任务正文、用户任务原文、profile 工具/权限内容；`args_hash` 由审计按脱敏后的参数重算，注册表不自行计算。
- 失败不在这里写：所有失败的写调用与 `occupy` 的 `false` 都不写注册表审计；由调用方按自己的层（调度核心记为 `sched`，MCP 工具面记为 `mcp`）记录，避免同一次失败出现多条重复记录。
- 读接口不写：`get` / `page` 不带 `meta`，不投递注册表审计；`agent.list` 的调用记录由 MCP 工具面负责。
- 投递失败不回滚：事务已提交，状态已生效；`emit` 入队即返回，失败按审计层约定记录，不把接口返回改成失败。
- 启动复位逐行投递：仅对实际改变的行投递一条 `registry.hibernate`（`reason = startup_reset`），便于外部按 `agent_id` 追溯哪些 worker 被复位为休眠；没有旧行或旧行已符合目标状态时不投递。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 共享存储与打开校验 | 与任务账本打开同一 `state/hub.db`，不创建第二数据库；`agents` 列与 [datatype.md](../datatype.md) 4.5 完全一致（11 列），无额外表/列；当前版本可打开；损坏、`user_version` 不认或写失败返回 `unavailable` 且拒绝启动，不自动删库重建或迁移。 |
| 启动复位 | 预置 `idle`、`busy`、`offline` 以及 `hibernated=false/true` 的旧行；启动后有 `session_id` 的行成为 `idle` + `hibernated=true`、`current_task=NULL`、`updated_at` 刷新，`offline` 保持；旧 `session_id` 不被重新附加；不删行；仅为实际变更行写 `registry.hibernate` 审计（`reason=startup_reset`）；调度核心对 `running` / `blocked` 任务的失败收尾另行验证。 |
| 登记 | 新 `agent_id` 成功写入 `session_id`、`profile`、`runtime`、`workspace`、`capabilities`、`state=idle`、`hibernated=false`；同名 `offline` 覆盖为一行 `idle` + `hibernated=false`；同名 `idle`（含 `hibernated=true`）或 `busy` 返回 `conflict` 且不覆盖；`role = lead` 返回 `invalid_argument`；`session_id` 与另一行重复返回 `conflict`；能力去重排序。 |
| 登记校验 | `agent_id` / `profile` / `runtime` / `workspace` / `session_id` / `capabilities` 非法或超限返回 `invalid_argument`；`descriptor.state`、`hibernated`、`current_task`、`updated_at` 传入值不进入写入结果；缺 `session_id` 被拒绝；`workspace` 非绝对路径被拒绝。 |
| 占用 | `idle` + `hibernated=false` 占用后为 `busy` + `hibernated=false` 且写入 `current_task`；`idle` + `hibernated=true` 经恢复后占用为 `busy` + `hibernated=false`；同一任务重复占用返回 `true`、不重复更新时间、不写审计；同一 Agent 换任务返回 `false`；`offline` 与不在册返回 `false`；任务已被别行持有返回 `false` 且事务回滚；`busy` + `hibernated=true` 同任务幂等保持休眠标记。 |
| 占用并发 | 两个并发 `occupy` 争同一任务，最多一个返回 `true`，数据库部分唯一索引生效；行状态、任务号与 `hibernated` 一致。 |
| 释放 | `busy` + `hibernated=false` 释放回 `idle` + `hibernated=false`、清 `current_task`、保留 `session_id`；`busy` + `hibernated=true` 释放回 `idle` + `hibernated=true`；`offline` 释放保持离线；`idle` 重复释放成功无变化；不在册返回 `not_found`；实际释放写审计、无操作不写。 |
| 休眠标记 | `idle` → `idle` + `hibernated=true`；`busy` → `busy` + `hibernated=true`；`state`、`current_task`、`session_id` 不变；`offline` 返回 `conflict`；缺 `session_id` 返回 `conflict`；已休眠重复调用幂等、不更新时间与审计；不影响 `tasks` 行。 |
| 标记离线 | `idle` / `busy`（含休眠）调用后为 `offline` 且清空 `current_task`、`session_id`、`hibernated`；保留 `profile` / `runtime` / `workspace`；不影响 `tasks` 行；重复调用幂等；`reason` 为空或超长返回 `invalid_argument`；不在册返回 `not_found`。 |
| 查询 | `get` 不存在返回 `None`；`page` 含 `offline`；按 `agent_id` 升序；`capability`、`profile`、`workspace`、`state`、`hibernated` 单独及组合过滤均正确取交集；`AgentPage.profiles` 为空；修改返回快照不影响后续查询；`get` / `page` 不写审计。 |
| profile 边界 | 注册表不校验 profile 是否存在、不校验 `runtime` 与 profile 是否一致、不校验 workspace 允许根目录；`page` 不调用适配器；MCP 工具面在 `page` 后从 hub 配置读取 worker profile 补齐 `profiles`，且 `capability` 不过滤 profile 列表。 |
| 错误与审计 | 预期的 `invalid_argument` / `conflict` / `not_found` 映射正确；`mark_hibernated` 对离线 / 缺会话返回 `conflict`；`occupy` 的 `false` 不产生错误码与审计；读写失败按 `unavailable` / `internal` 上抛；每个实际变更恰好一条 `layer = hub` 审计，`trace_id` 与 `meta` 一致。 |
| 外部只读查看 | 外部只读连接只看到已提交的 `agents` 行；按 `current_task` 能关联 `tasks`；能看到 `runtime` / `workspace` / `hibernated`；查看器不写表、不影响写事务；启动后 `idle` + `hibernated=true` 与 `offline` 可区分。 |
| 生命周期 | 没有 `unregister` 接口；运行期行不删除；启动复位后仍不存在自动创建、恢复或重新附加 session 的调用；hub 关闭不额外批量改写行；`register` 只覆盖 `offline` 行。 |

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 的部件或链路 | 本文对应 |
| --- | --- |
| 注册表维护当前 worker session 状态：`profile`、`runtime`、`workspace`、`capabilities`、`session_id`、`state`、`hibernated`、占用与 `current_task` | 1、4、5.1–5.4、7.1–7.5 |
| `agent.list` 同时给出在册 worker session 与 hub 配置的 worker profile | 7.7、5.6、8.7；`page` 只返回 `agents`，`profiles` 由 MCP 工具面从 hub 配置补齐 |
| 一次用户任务中的 register / occupy / release / mark_hibernated | 7.1–7.4、8.1–8.4 |
| worker 丢失或恢复失败后置 `offline`、回收 / 取消 / 超时后置 `hibernated` | 7.4、7.5、8.4、8.5；任务失败与 lead 触发由调度核心处理 |
| 状态、持久化与失败模式：`agents` 表持久化、重启保留休眠会话与 `workspace`、不自动重建 session | 5.1、5.5、9.2 |
| 当前 worker 状态可直接查看 | 5.9、9.3 |
| 审计日志记录占用、休眠与离线 | 10、8.1–8.5 |
| worker runtime 由 hub 通过原生 SDK 启动 / 恢复 / 结束、worker profile 由 hub 配置定义 | 1、2、6、7.1；注册表不调用适配器、不管理进程，只保存 session 与恢复标识 |

### 12.2 与 top_design.md 的对应

| top_design 6.3 的接口 | 本文 | 说明 |
| --- | --- | --- |
| `register(descriptor, meta) -> Ack` | 7.1 | 一致；`meta` 必传；一律写 `idle`、`hibernated=false`、`current_task=None`；`role` 必须是 `worker`；仅 `offline` 行可覆盖。 |
| `occupy(agent_id, task_id, meta) -> bool` | 7.2 | 一致；`false` 表示未占用；状态失败不构造错误码；同任务幂等；占用时清 `hibernated`。 |
| `release(agent_id, meta) -> Ack` | 7.3 | 一致；只清 `current_task`，保留 `session_id` 与 `hibernated`；`offline` 保持离线。 |
| `mark_hibernated(agent_id, meta) -> Ack` | 7.4 | 一致；runtime 进程结束、会话已持久化后写 `hibernated=true`，`state` 保持 `idle` / `busy`。 |
| `mark_offline(agent_id, reason, meta) -> Ack` | 7.5 | 一致；置 `offline` 并清 `current_task`、`session_id`、`hibernated`；保留 `profile` / `runtime` / `workspace`；原因不落表。 |
| `get(agent_id) -> AgentDescriptor \| None` | 7.6 | 一致；不存在返回 `None`。 |
| `page(query: AgentQuery) -> AgentPage` | 7.7 | 一致；`AgentQuery` 有 `capability`、`profile`、`workspace`、`state`、`hibernated`；`AgentPage.profiles` 由 MCP 工具面从 hub 配置补齐。 |

- 类型沿用 [top_design.md](../top_design.md) 5.5–5.7 的 `AgentDescriptor` / `AgentQuery` / `AgentPage`；表与字段沿用 [datatype.md](../datatype.md) 4.5、4.6；`AgentQuery` 的五个过滤字段在 4.2 列出。
- 错误码沿用 [top_design.md](../top_design.md) 4.6 / 8；本组件没有 `timeout` / `denied` 业务错误，数据库故障映射为 `unavailable`，未预期异常为 `internal`。
- 启动顺序与 `page` 的补齐顺序沿用 [top_design.md](../top_design.md) 6.1、6.8：装配层先打开审计 → 任务账本 → 注册表 → worker 适配器与 lead 注入适配器 → 调度核心 → MCP 工具面；`agent.list` 先 `page` 再读 hub 配置的 worker profile。

### 12.3 函数覆盖表

| 函数 / 元素 | 出现的图或流程 |
| --- | --- |
| `register` | 8.1、9.1 |
| `occupy` | 8.2、9.1 |
| `release` | 8.3、9.1 |
| `mark_hibernated` | 8.4、9.1 |
| `mark_offline` | 8.5、9.1 |
| `get` | 8.6 |
| `page` | 8.7 |
| `validate_descriptor` | 8.1、9.1 |
| `validate_reason` | 8.5、9.1 |
| `check_transition` | 8.1–8.5、9.1 |
| `to_descriptor` | 8.6、8.7 |
| `filter_agents` | 8.7 |
| `reset_startup_sessions` | 9.2 |
| `agents` 表 | 8.1–8.7、9.1、9.2、9.3 |
| 审计日志 | 8.1–8.5、10 |
| 外部只读查看器 | 5.9、9.3 |

### 12.4 与上游文档的差异

**已按 golden 对齐**：本文与 [structure.md](../structure.md)、[top_design.md](../top_design.md)、[datatype.md](../datatype.md)、[mcp.md](../mcp.md)、[proposal.md](../proposal.md) 的注册表与 worker session 口径一致，不再保留旧一轮的拆分口径。

- **字段与类型**：严格按 [datatype.md](../datatype.md) 4.5 的十一列；相比旧版增加 `runtime`、`workspace`、`hibernated`，没有进程号、启动时间、离线原因、模板或反向占用列。`AgentDescriptor` 增加 `runtime` / `workspace` / `hibernated`，不再保留 `last_reason`。
- **状态与休眠规则**：与 datatype 4.5 完全一致——`busy` 必有 `current_task` 与 `session_id`，`idle` 无 `current_task` 且有 `session_id`，`offline` 无 `current_task`、`hibernated=false`、`session_id` 可空；`hibernated=true` 只出现在 `idle` / `busy` 且 `session_id` 非空；`busy` + `hibernated=true` 表示 `blocked` 任务占着会话而 runtime 已停止。
- **`occupy` 清休眠**：`occupy` 在 runtime 已启动 / 恢复后调用，写 `busy` 与 `current_task` 并把 `hibernated` 清为 `false`；这是本文 low design 对「恢复休眠 worker 时先由适配器恢复、再占用」的落点，未新增接口。
- **`mark_hibernated`**：新增为 top_design 6.3 的写接口；只改 `hibernated` 与 `updated_at`，不改 `state` / `current_task`；`offline` 或缺 `session_id` 返回 `conflict`。
- **启动复位**：由旧版「全部旧行置 `offline`、清空 `session_id`」改为「有 `session_id` 的旧行置 `idle` + `hibernated=true`、清空 `current_task`，`offline` 保持」；保留会话与 `workspace`，不自动恢复或重新附加 runtime。上一运行活动任务的失败收尾由调度核心另行完成，注册表不读 `tasks`。
- **`register` 覆盖规则**：仅无记录插入或同名 `offline` 行覆盖；同名 `idle` / `busy`（含休眠）行返回 `conflict`，避免覆盖在线或可恢复会话；正常新建 worker 由调度核心分配新的 `agent_id`。
- **`page` 的过滤与补齐**：`AgentQuery` 从旧版两个过滤字段扩展到 `capability` / `profile` / `workspace` / `state` / `hibernated`；`page` 仍只返回 `agents`，`AgentPage.profiles` 为空，由 MCP 工具面从 hub 配置的 worker profile 补齐（不再调用 ACP / runtime 宿主）。
- **不落 profile 表**：worker profile 由 hub 配置定义（含运行时类型、能力、工具、权限与 SDK 映射）；注册表只保存 profile 名、runtime 与能力快照，不建 `profiles` / `templates` 表。
- **旧模型清除**：旧版「worker profile 由 runtime 宿主只读提供、hub 不管理 worker 进程、通过 ACP 客户端补齐 profile」不进入本期；注册表只管理当前 worker session 快照，不管理进程、不调用 SDK。
- **内部实现补充（属于本文 low design，不改外部类型）**：
  - `occupy` 的 `false` 原因不向外区分；调度核心用 `get` 或在自身结果中记录 `not_registered` / `offline` / `busy`；`false` 不写审计。
  - `register` 同名在线 / 休眠返回 `conflict`，`offline` 覆盖；`descriptor.state`、`hibernated`、`current_task`、`updated_at` 不作为写入输入；`session_id` 必须非空。
  - `release` / `mark_hibernated` / `mark_offline` 的幂等无操作不更新 `updated_at`、不写审计；`mark_hibernated` 原因不在接口内、`mark_offline` 原因只进审计、不落表；启动复位逐行写 `registry.hibernate` 审计。
  - `page` 的五个过滤条件取交集、按 `agent_id` 升序、不分页、无排序参数；`profiles` 恒为空。
  - 字段上限（`agent_id` 64、`profile` 64、`session_id` 256、`workspace` 4096 B、能力 16×64、`reason` 512 B）是注册表内部校验；`profile` 存在性、`runtime` 与 profile 映射、`workspace` 允许根目录不在注册表校验。
  - 数据库打开/校验/写锁/IO 失败映射为 `unavailable`，未预期异常为 `internal`；`occupy`、`get`、`page` 以异常携带 `ErrorEnvelope`，其余写接口返回带错误的 `Ack`。
- **剩余 low design 问题**见 13.2，集中在启动复位与调度核心启动恢复的顺序、`occupy` 无法探测 runtime 是否真的已启动、`session_id` 复用、共享写连接/锁的实现方式与外部只读连接细节；不影响本文与 golden 的接口与数据口径。

## 13. 未决问题

### 13.1 已决策

- **持久化与共享库**：注册表落 `state/hub.db` 的 `agents` 表，与任务账本共用文件、打开/校验流程、schema 版本与写连接/写锁；本期不做迁移。理由：忙闲、休眠与当前 session 状态需要在 hub 重启后仍可供查看，且与任务状态同库便于外部按 `current_task` 关联。
- **字段与休眠语义（2026-12-27）**：字段严格按 datatype 4.5 的十一列，`AgentDescriptor` 增加 `runtime` / `workspace` / `hibernated`；`hibernated` 与 `state` 正交，`busy` + `hibernated=true` 表示 `blocked` 任务占用但 runtime 已停止。理由：会话可跨进程结束保留并恢复，需要区分在线空闲与休眠空闲。
- **启动保留休眠会话**：hub 启动把有 `session_id` 的行置 `idle` + `hibernated=true`、清 `current_task`，`offline` 保持；不自动恢复、重建或重新附加 runtime 进程。理由：hub 不拥有旧 runtime 进程，会话存储由 SDK 保存；自动附加会制造虚假在线状态，休眠行等待 lead 点名后由适配器恢复。
- **不建反向占用表**：占用唯一性由 `agents.current_task` 的部分唯一索引保证；不再维护任务到持有者的第二份索引。理由：一处写入、一条约束，避免两表同步失败。
- **`register` 语义**：一律写 `idle`、`hibernated=false`、`current_task=None`；仅无记录插入或同名 `offline` 行覆盖，`idle` / `busy`（含休眠）返回 `conflict`；lead 不登记；`profile` 只存名字、`runtime` 只按枚举校验。理由：登记不能绕过调度占用，在线 / 可恢复会话不能被覆盖丢失。
- **`occupy` / `release` / `mark_hibernated` / `mark_offline` 语义**：`occupy` 状态失败返回 `false`、同任务幂等、占用时清 `hibernated`；`release` 只清 `current_task`、保留 `session_id` 与 `hibernated`；`mark_hibernated` 只写休眠标记、`offline` / 缺会话 `conflict`；`mark_offline` 清空 `current_task`、`session_id`、`hibernated`，保留 `profile` / `runtime` / `workspace`。理由：与 [datatype.md](../datatype.md) 4.5 的行约束和 [top_design.md](../top_design.md) 6.3 的接口注释一致。
- **`page` 的 profile 补齐归 MCP**：`page` 返回空 `profiles`，MCP 工具面从 hub 配置读取 worker profile 补齐。理由：注册表不依赖配置 / 适配器，worker profile 由 hub 配置定义；`agent.list` 的链路已经在 [top_design.md](../top_design.md) 6.1 明确。
- **扩展过滤字段**：`AgentQuery` 支持 `workspace`、`state`、`hibernated`，`page` 按交集过滤并按 `agent_id` 升序。理由：调度核心需要按 profile + workspace + 空闲（含休眠）复用 worker，索引 `ix_agents_profile_workspace_state` 支撑该查询。
- **错误映射**：状态失败在 `occupy` 用 `false`，其余预期失败用 `invalid_argument` / `conflict` / `not_found`；数据库故障 `unavailable`；未预期异常 `internal`；不新增错误码。理由：只使用 [top_design.md](../top_design.md) 4.6 / 8 的集合，保持 MCP 工具面可统一转换。
- **非本期边界**：不选人、不校验能力覆盖 / profile 存在性 / workspace 允许根目录、不推进任务状态、不管理进程与会话、不做心跳、不建模板目录、不做专用查看器；这些归属见 [proposal.md](../proposal.md) 与 [structure.md](../structure.md)。理由：本期只做 worker session 注册表与 SQLite 状态持有。

### 13.2 仍未决

- **启动复位与调度核心启动恢复的顺序**：注册表启动复位只改 `agents`，把有会话的行置 `idle` + `hibernated=true`、清空 `current_task`；调度核心随后按 `tasks` 的 `running` / `blocked` 置失败并写触发。两步不在同一事务，启动中途崩溃或外部查看器在中间读取时可能看到「任务仍活动而 worker 已空闲」的中间态；是否需要一次联合恢复事务或明确的启动阶段标记，留给 low design。
- **`occupy` 无法探测 runtime 是否已启动**：`occupy` 在约定前置条件（适配器已启动 / 恢复 runtime）下清 `hibernated`；注册表不能验证 SDK 进程是否真的存在。若调度核心或未来调用方违约，会把未恢复的休眠行标成在线忙碌，直到 `on_worker_lost` 或超时。是否增加显式的 `mark_active` / `resume` 确认接口（会扩展 top_design 6.3），还是坚持由调度核心保证前置条件，需与调度核心 / worker 适配器确认；本期按前置条件保证。
- **`session_id` 是否可能被 SDK 复用**：`ux_agents_session_id` 要求同一 `session_id` 只能对应一行；如果恢复会话或新建会话时 SDK 复用旧 `session_id`，旧的 `offline` 或已覆盖行会与 `register` 冲突。需要确认 DSH / Claude Code 的会话号生命周期；若会复用，要约定先清理 / 覆盖旧行的归属规则（本期不删除行），这是与 worker 适配器 / [process_manager.md](process_manager.md) 相关的 low design。
- **`runtime` 与 profile 的一致性**：注册表只校验 `runtime` 为 `dsh` / `claude`，不核对它与 hub 配置 profile 的运行时类型是否一致；若配置修改或被错误传入，休眠恢复会按行的 `runtime` 选择适配器而 profile 可能已变。是否在 `register` 时核对、或在 profile 修改后的恢复路径上处理，留给调度核心 / 装配层确认。
- **workspace 路径规范化**：注册表按原样保存绝对路径并做格式 / 长度校验；是否取真实路径、解析符号链接、处理尾斜杠与大小写差异，需要与 MCP 工具面、调度核心及任务账本统一，避免同一目录的不同字符串被视为不同 workspace 而多建 worker。
- **共享写连接与锁的具体实现**：注册表与任务账本共用一个写连接串行，还是各持连接加统一写锁；共享打开/校验 helper 放在哪个包、关闭时谁先关；这些实现层问题未在本文固定，但必须保证两部件的写事务互斥、打开校验只有一套流程。
- **外部只读连接参数**：外部 SQLite 客户端是否使用只读模式、`query_only`、忙等待超时，以及 WAL 模式下读到哪一版快照的可见性，需要与 [datatype.md](../datatype.md) 第 5 节及运维说明统一；注册表本身不控制外部连接，但应在实现文档里给出推荐打开方式。
- **全量 `page` 的规模边界**：`page` 不分页、`AgentQuery` 无行数上限；worker 数量如果增长，一次全量快照返回的成本会上升。当前不引入配额与分页；是否在后续给 `page` 加分页或结果上限，取决于实际使用规模，暂不在本期决定。

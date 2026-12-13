# design spec：注册表

> 组件级设计：把 [top_design.md](../top_design.md) 6.3 的接口细化到「一条记录有哪些字段、状态怎么迁、谁在什么时候改、错了返回哪种错」。
> 上游依赖：数据类型见 [top_design.md](../top_design.md) 3–5（`AgentDescriptor` / `AgentPage` / `AgentState` / `AgentTemplate`）；部件职责见 [structure.md](../structure.md)；调用方与参数校验见 [design/mcp_tool_surface.md](mcp_tool_surface.md)；任务状态与占用约束见 [design/task_ledger.md](task_ledger.md)。
> 本文只写状态契约与行为边界，不含 Python 实现。

## 1. 职责与边界

注册表是 hub 的内存状态表：记录每个 Agent 的身份、能力与忙闲，回答「谁在线、谁空闲、谁会什么」，并把「一个 Agent 同时只持有一个任务」这条约束在内存侧落实。

负责：

- **登记**：进程管理拉起子进程后，把 `AgentDescriptor` 写进表；`descriptor.role` 必须是 `worker`，模板必须是 `role = worker` 且 `spawn = true`，lead 不登记；同名重登记按 5.3 的规则替换，不产生第二行；
- **占用**：调度器派活前调 `occupy`，把空闲 Agent 置为 `busy` 并记下 `current_task`；同一 `task_id` 只能被一个 Agent 占用；
- **释放**：任务完成、取消或改派后清空占用，把在线 Agent 置回 `idle`；
- **离线**：进程管理报退出时置 `offline`，保留它当时持有的任务号，供调度器决定改派还是判失败；
- **查询**：按 `agent_id` 取单个快照，或按能力过滤列出全部在册 Agent 与可拉起模板；
- **模板目录**：启动时从配置装载 `AgentTemplate`（含 `role` / `spawn` / `capabilities`），只把 `spawn = true` 的模板交给 `agent.list`，告诉 lead 还能拉起哪些模板；`spawn = false` 的 lead 模板留在目录里供 `register` 拒绝，不对外列出。

不负责：

- **不选人**：派给谁由 lead 在 `task.assign` 里点名；注册表只回答事实，不比较、不打分、不推荐；
- **不校验能力覆盖**：`occupy` 不检查 Agent 是否具备任务要求的能力标签，那是调度器派发前的四项校验之一；注册表只在 `page` 里按标签过滤；
- **不推进任务状态机**：注册表不认识 `TaskState`，不改任务账本，也不决定「进程退出后任务算失败还是回队列」；它只把 `current_task` 留到调度器来 `release`；
- **不裁决权限**：不判断谁能调用哪个接口；调用方是 hub 进程内的固定几个部件，边界见 6；
- **不做持久化**：不写 SQLite、不写文件；hub 重启后注册表为空，任务从账本恢复，Agent 由进程管理重新拉起并重新登记；
- **不管理进程与会话**：只保存进程管理给的 `pid` 与 `started_at` 快照，不 spawn、不 kill、不建 ACP 会话，也不保存 `session_id`；
- **不登记 lead**：P0 的 lead 在用户自己的编辑器 / DSH 里运行，不经过 `register`，也不出现在 `agent.list` 的候选人里；`agents` 表里的记录一律 `role = worker`，lead 的选人与汇总不靠注册表；
- **不做心跳**：没有 `heartbeat` 接口；在线与否以进程管理的退出事件和 MCP 连接断开为准（见 12.4 与 13.1）；
- **不做业务重试**：失败原样返回错误码或 `false`，由调度器决定重试、改派还是报给 lead。

关于「一个 Agent 一个任务」：注册表用 `current_task` 和反向索引 `task_owners` 同时守住两个方向——一个 Agent 至多持有一个任务，一个任务至多被一个 Agent 持有。它不判断任务是否真的在跑，也不判断状态机是否允许完成；那些在账本与调度器。

### 1.1 P0 部分：核心闭环

分级口径见 [p0_p1.md](p0_p1.md)：P0 是正常运行时完成「lead 派活 → worker 执行 → 交结果 → lead 汇总」闭环所必需的功能，并包含看板与审计；P1 是只在异常恢复、运维、升级或可选形态下才用到的功能。P0 不得依赖任何 P1 能力。

| 能力 / 机制 | 对应章节或接口 | P0 说明 |
| --- | --- | --- |
| `register`：登记与重登记 | 7.1、8.1 | 进程管理拉起子进程后写入身份、角色、能力、`pid` 与 `started_at`；`descriptor.role` 必须是 `worker`，引用模板必须 `role = worker` 且 `spawn = true`，lead 模板与 lead 描述一律 `invalid_argument`；登记结果一律 `idle`、`current_task = None`，同名重登记是替换而不是新增行，仍有占用时返回 `conflict`。 |
| `occupy`：占用 | 7.2、8.2 | 调度器派发前原子占用，返回 `true` 才允许开轮次；返回 `false` 表示未占用且状态不变，不区分原因，原因只进应用日志。 |
| `release`：释放 | 7.3、8.3 | 任务完成、取消、改派与进程退出后清 `current_task` 与 `task_owners`；`busy` 回到 `idle`、`offline` 保持离线、已空闲时无操作，重复释放返回成功。 |
| `mark_offline`：标记离线 | 7.4、8.4 | 进程退出或重启时置 `offline` 并保留 `current_task`，让调度器据此决定改派还是判失败；不释放任务、不改账本、不取消轮次。 |
| `get`：单条快照查询 | 7.5、8.5 | 调度器派发前读在册、忙闲与能力；不在册返回 `None` 不报错。`get` 到 `occupy` 之间状态可能被别的任务改掉，`occupy` 自己再判一次。 |
| `page`：候选人与模板列表 | 7.6、8.6 | `agent.list` 与看板共用同一条路径；`agents` 含全部状态（含 `offline`）、按 `agent_id` 升序，`templates` 只含 `spawn = true` 的模板、按 `name` 升序，能力过滤只筛 `agents`；`spawn = false` 的 lead 模板不返回。 |
| `agents` / `templates` / `task_owners` 三张表与一致性规则 | 5.2、4.1、4.3 | 进程内两张字典表加一个反向索引；`current_task = T` 与 `task_owners[T] = agent_id` 必须同时成立，且只在 `occupy` 与 `release` 的同一次同步调用里一起改。 |
| 状态机与硬约束 | 5.3、9.1 | 状态迁移表覆盖四个写接口；一个 Agent 至多一个任务、一个任务至多一个持有者、`busy` 必须有任务、`register` 不写忙闲、`mark_offline` 不清占用、记录不删除，判定统一走 `check_guard`。 |
| 幂等与安全重放 | 7.1、7.2、7.3、7.4、9.1 | 同一 `(agent_id, task_id)` 重复占用返回 `true` 且不重写 `since`；重复释放、同因重复离线都返回成功且不写审计；未占用时重复登记成功并刷新 `pid` 与 `started_at`。 |
| 快照生成、过滤与稳定排序 | 5.4 | 内部 `AgentRecord` 不出门，`get` / `page` 每次新建快照；排序固定，同一状态每次返回同样顺序，看板对比与测试断言都依赖它。 |
| 字段、配额与时间校验 | 5.5 | `agent_id`、能力标签、模板名、`reason` 与 256 个在册上限在写入前校验，超限返回 `invalid_argument` 而不截断；时间统一 ISO 8601 UTC 毫秒。 |
| 错误映射 | 5.6 | 只用 `invalid_argument` / `conflict` / `not_found` / `internal` 四个码，不发明新码；`occupy` 的失败走 `false`，注册表没有 `timeout` / `unavailable` / `denied`。 |
| 模板目录装载与校验 | 4.3、5.7、9.2 | 启动时读 `configs/agents.toml` 建成只读目录，模板重名、超 64 个、必填字段为空（`spawn = true` 的模板还要求 `command` 非空）、`role` 不是 `lead` / `worker` 或 `spawn` 不是布尔即报错退出，不带半套模板进入运行期；`spawn = false` 的 lead 模板进目录但不出现在 `page`。 |
| `role` / `spawn` / `capabilities` 字段 | 4.1、4.3、5.2、5.4、7.1 | `agents` 表加 `role`（在册一律 `worker`）；`templates` 表加 `role` / `spawn` / `capabilities`；`AgentDescriptor` 随快照带 `role` 与 `capabilities`。lead 不登记，`register` 拒绝 lead 模板与 `spawn = false` 的模板，`page` 的 `templates` 不返回不可拉起的模板。 |
| 启动顺序与运行期重新登记 | 5.7、9.2 | 建空注册表 → 进程管理按需拉起并 `register` → 进入运行期；重启后 `agents` 与 `task_owners` 为空，不恢复任何旧记录。 |
| 关闭 | 5.7、9.3 | 没有 `close()` / `flush()`，随进程释放；关闭期间不写 `offline`、不 flush、不做快照。 |
| 变更审计 | 10、8.1、8.2、8.3、8.4 | `registry.register` / `registry.occupy` / `registry.release` / `registry.offline` 四种 kind，只在内存写入之后投递；投递失败不回滚状态，失败与幂等无操作都不写。 |
| 调用方与线程纪律 | 6.1、6.2 | 只有进程管理、调度器、MCP 工具面、看板与 CLI 能走接口；同步方法只在事件循环线程上调用，跨线程必须用 `call_soon_threadsafe` 排回事件循环。 |

只实现 P0 时本模块的形态：六个接口、三张表、状态机、配额、错误映射、审计与模板目录全部可用，进程管理登记、调度器占用与释放、`agent.list` 与看板读快照的整条派活链路不依赖任何 P1 项；P0 的 lead 是外部 Agent，不登记也不 spawn，`agents` 与 `agent.list` 的候选人里只有 worker，`spawn = false` 的 lead 模板只存在于配置与目录、不对外列出；`AgentDescriptor` 不含 `last_reason` 与 `updated_at`（见 4.4、12.4），lead 在 `agent.list` 里只看得到「离线」、看不到原因，查原因要走审计与应用日志；模板只在启动时装载一次，改模板必须重启 hub（见 13.1）；`page` 一次全量返回，规模由 256 个在册上限兜住（见 5.4）；重启后注册表为空且不残留 `busy`，但 9.2 中「调度器从账本取未完成任务再 `get` / `release` 对齐」那一步依赖账本的 `unfinished`，属 P1——P0 只保证新进程重新登记后状态正确，P1 才保证跨重启把残留占用清干净。

P0 跨模块依赖：`audit_log.emit(AuditRecord)`（见 2、10），`register` / `occupy` / `release` / `mark_offline` 每次实际变更各投递一条。除此之外没有出向调用：模板由 hub 装配层在启动时注入（见 2、5.7），方向是装配层 → 注册表，注册表不反向调用配置加载；进程管理、调度器、MCP 工具面与看板都是调用方，注册表不 import `acp`、`mcp_server`、账本或调度器（见 2、6.1）。

P0 为 P1 预留的边界：`AgentRecord.last_reason` 已在 4.1、5.2 存在并写审计，P1 要把原因外露时只需给 `AgentDescriptor` 加可选字段，不动写路径与既有调用方；`release(agent_id, meta)` 的签名按 7.3 备注预留了可选 `task_id` 的位置，P1 加参数时不改现有调用；`TemplateCatalog` 已按 `by_name` / `ordered` 建索引（见 4.3），P1 的热重载只需在装配层换一份目录，接口不动；`AgentQuery` 已是独立结构（见 4.2），P1 加 `state` 过滤或分页游标不影响 `page` 的签名；错误码集合已含 `conflict` 与 `not_found`（见 5.6），P1 的释放校验复用它而不新增码；审计四个 kind 已固定（见 10），P1 的计数器只在内部维护指标，不新增 kind。

### 1.2 P1 部分：非核心功能

| 能力 / 机制 | 对应章节或接口 | 延后理由与 P0 降级 |
| --- | --- | --- |
| hub 托管 lead 与 lead 外露 | 1、4.3、5.4、7.1、13.2 | 理由：P0 的 lead 在用户自己的编辑器 / DSH 里运行，hub 不拉起、不为它建 ACP 会话、不登记，配置里的 lead 模板固定 `spawn = false`；只有 P1 决定托管 lead 并新增用户入口后，lead 才可能 `spawn = true` 并进入 `templates` / `agents`。降级：P0 的 `page` 不返回 `spawn = false` 的模板，`agents` 只含 worker，lead 的选人视图由外部 lead 自己维护。 |
| 离线原因外露（`AgentDescriptor` 加 `last_reason`） | 13.2、12.4、4.4 | 理由：这是 wire 类型变更，还会把进程退出细节带进 lead 的选人视图，而正常闭环只要求「能派活 / 不能派活」。降级：P0 把原因留在内部记录、应用日志与成功离线的那条审计里；lead 想追问为什么离线，只能查审计与 hub 日志（见 10）。 |
| 离线历史（保留最近 N 次原因） | 13.2、5.3 | 理由：同名重登记会覆盖 `last_reason`，保留历史要额外一份环形缓冲与清理规则，只在频繁重启排障时才用得上。降级：P0 只留最后一次原因，`offline` 记录留到进程结束；更早的原因由审计记录留存（见 10）。 |
| 释放时校验任务号（`task_id`） | 7.3、13.2 | 理由：当前一个 Agent 同时只持有一个任务，按 `agent_id` 释放就唯一对应调度器那一单，加参数只在将来允许一个 Agent 排队多个任务时才需要。降级：P0 由调用方（调度器）保证「释放的就是自己那一单」，该前提写在 7.3 备注里；将来放开排队前先补这个校验。 |
| 模板热重载 | 4.3、5.7、13.1、13.2 | 理由：模板变化影响已拉起进程的归属与看板展示，热重载还要处理「已拉起 Agent 的模板被删」与「模板版本变化」两类迁移，成本高于收益。降级：P0 改模板必须重启 hub，重启后注册表为空、Agent 由进程管理重新拉起并重新登记（见 5.7、9.2）。 |
| 分页 | 5.4、7.6、13.1 | 理由：在册上限 256，一次全量返回的成本可控；分页会让 lead 的选人逻辑复杂化，13.1 已按「不分页」结论关闭。降级：P0 的列表查询一次返回全部并保持稳定排序，规模靠 256 上限兜住；新增超过上限时直接返回 `invalid_argument`，不截断（见 5.5）。 |
| 能力标签别名与层级 | 5.5、13.2 | 理由：引入别名或 `lang:python` 这类层级要定义词表与归一规则，会让能力匹配语义变复杂，目前由 lead 与配置自行约定即可。降级：P0 只做字符串相等匹配，`python` 与 `python3` 算两种能力；lead 选人时按约定只写一种写法（见 7.6）。 |
| `AgentQuery` 状态过滤 | 4.2、7.6、13.2 | 理由：加 `state` 会让查询语义变多，而调用方拿到 `AgentPage.agents` 后自己按状态筛只多一行代码。降级：P0 的列表查询只按 `capability` 与 `template` 过滤，lead 与看板自行筛 `idle`（见 5.4、7.6）。 |
| 指标与计数器（在册数、离线数、占用数、占用失败次数） | 13.2、12.1 | 理由：这些数都能从现有调用现算，维持计数器要额外保证与三张表一致，正常闭环不依赖它。降级：P0 的看板对列表结果现算在册与忙闲分布，占用失败只有应用日志可查（见 7.2、10）。 |

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| 进程管理 | `register`、`mark_offline` | 同步调用 | 拉起成功后登记；退出或重启时置离线，保留占用待调度器释放 |
| 任务调度器 | `get`、`occupy`、`release` | 同步调用 | 派发前查在册与忙闲，占用；完成、取消、改派后释放 |
| MCP 工具面（`agent.list`） | `page` | 同步调用 | 按能力过滤列候选人与模板；身份与权限在工具面 |
| 看板导出 | `page` | 同步调用 | 只取 `agents` 生成 Agent 卡片，忽略 `templates`；只读 |
| 注册表 → 审计日志 | `emit(AuditRecord)` | 单向投递 | 实际改变状态时各一条；入队即返回，失败不回滚内存状态 |
| hub 装配层 → 注册表 | 启动时传入模板 | 初始化 | 只读一次，运行期不重载（见 13.2） |

注册表自身只依赖三样东西：进程内的一块内存、启动时传入的模板元组、审计日志的投递接口。它**不** import `acp`、`mcp_server`、任务账本或调度器，避免形成环；它也不知道任务目标、验收标准与 worker 的对话内容。

## 3. 设计结构

图中的箭头表示数据流，标注的是流过去的数据；返回数据沿原边反向流动，只画一次。分区按注册表的接口划分——六个接口各一个执行区；**公共的字段校验、能力规范化、状态判定、快照生成、过滤与排序不分区**，画在区外，被各执行区共用；`agents` / `templates` / `task_owners` 三张表作为内存资源也画在区外，被各执行区共用。

```mermaid
flowchart TB
    PM["进程管理<br/>拉起、退出、重启"]
    SCH["任务调度器<br/>派发、取消、释放"]
    MCP["MCP 工具面 agent_list<br/>按能力选人"]
    EXPORT["看板导出<br/>生成 Agent 卡片"]

    subgraph Z_REG["register 执行区"]
        REG["register(descriptor, meta)<br/>登记或重登记"]
    end
    subgraph Z_OCC["occupy 执行区"]
        OCC["occupy(agent_id, task_id, meta)<br/>占用空闲 Agent"]
    end
    subgraph Z_REL["release 执行区"]
        REL["release(agent_id, meta)<br/>释放占用"]
    end
    subgraph Z_OFF["mark_offline 执行区"]
        OFF["mark_offline(agent_id, reason, meta)<br/>标记离线"]
    end
    subgraph Z_GET["get 执行区"]
        GET["get(agent_id)<br/>取单个快照"]
    end
    subgraph Z_PAGE["page 执行区"]
        PAGE["page(query)<br/>列在册与模板"]
    end

    VALID["validate_descriptor(descriptor)<br/>字段、配额与模板校验"]
    CAP["normalize_capabilities(tags)<br/>去重并排序"]
    GUARD["check_guard(agent_id, action, task_id)<br/>状态机与占用判定"]
    SNAP["to_descriptor(record)<br/>生成不可变快照"]
    MATCH["match_capability(descriptor, capability)<br/>能力标签过滤"]
    SORT["sort_page(agents, templates)<br/>稳定排序"]

    AG["agents 表<br/>每个 Agent 一行"]
    OWN["task_owners 反向索引<br/>任务号 → 持有者"]
    TPL["templates 表<br/>启动时从配置装载"]
    AUD["审计日志<br/>变更留痕"]

    PM --"AgentDescriptor + RequestMeta"--> REG
    REG --"descriptor"--> VALID
    VALID --"template 名"--> TPL
    TPL --"AgentTemplate 或 None"--> VALID
    VALID --"原始 capabilities"--> CAP
    CAP --"去重排序后的标签"--> REG
    VALID --"invalid_argument"--> REG
    REG --"agent_id + 动作"--> GUARD
    GUARD --"读现有记录"--> AG
    AG --"AgentRecord 或 None"--> GUARD
    GUARD --"允许 / conflict"--> REG
    REG --"AgentRecord(idle)"--> AG
    REG --"Ack"--> PM
    REG --"AuditRecord(registry.register)"--> AUD

    SCH --"agent_id"--> GET
    GET --"agent_id"--> AG
    AG --"AgentRecord 或 None"--> GET
    GET --"record"--> SNAP
    SNAP --"AgentDescriptor"--> GET
    GET --"AgentDescriptor 或 None"--> SCH

    SCH --"agent_id + task_id + RequestMeta"--> OCC
    OCC --"agent_id + task_id"--> GUARD
    GUARD --"读记录与反向索引"--> AG
    GUARD --"读任务持有者"--> OWN
    OWN --"AgentId 或 None"--> GUARD
    GUARD --"允许 / false"--> OCC
    OCC --"置 busy 并写 current_task"--> AG
    OCC --"写 task_owners"--> OWN
    OCC --"true / false"--> SCH
    OCC --"AuditRecord(registry.occupy)"--> AUD

    SCH --"agent_id + RequestMeta"--> REL
    REL --"agent_id"--> GUARD
    GUARD --"允许 / not_found"--> REL
    REL --"清 current_task"--> AG
    REL --"删 task_owners"--> OWN
    REL --"Ack"--> SCH
    REL --"AuditRecord(registry.release)"--> AUD

    PM --"agent_id + reason + RequestMeta"--> OFF
    OFF --"agent_id + reason"--> GUARD
    GUARD --"允许 / not_found"--> OFF
    OFF --"置 offline 并记 last_reason"--> AG
    OFF --"Ack"--> PM
    OFF --"AuditRecord(registry.offline)"--> AUD

    MCP --"AgentQuery"--> PAGE
    EXPORT --"AgentQuery"--> PAGE
    PAGE --"取全部记录"--> AG
    AG --"AgentRecord 元组"--> PAGE
    PAGE --"逐条转换"--> SNAP
    SNAP --"AgentDescriptor 元组"--> PAGE
    PAGE --"capability"--> MATCH
    MATCH --"过滤后的快照"--> PAGE
    PAGE --"排序输入"--> SORT
    TPL --"AgentTemplate 元组"--> SORT
    SORT --"AgentPage"--> PAGE
    PAGE --"AgentPage"--> MCP
    PAGE --"AgentPage"--> EXPORT
```

函数清单：

| 函数 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `register` | 校验并登记或重登记一个 Agent | `AgentDescriptor`、`RequestMeta` | `Ack` |
| `occupy` | 原子地把空闲 Agent 置为占用 | `AgentId`、`TaskId`、`RequestMeta` | `bool` |
| `release` | 清空占用并把在线 Agent 置回空闲 | `AgentId`、`RequestMeta` | `Ack` |
| `mark_offline` | 标记离线并保留当时的占用 | `AgentId`、`reason`、`RequestMeta` | `Ack` |
| `get` | 按名字取单个不可变快照 | `AgentId` | `AgentDescriptor \| None` |
| `page` | 按能力过滤列在册 Agent 与模板 | `AgentQuery` | `AgentPage` |
| `validate_descriptor` | 校验字段、配额、时间与模板存在性 | `AgentDescriptor` | 规范化描述或 `ErrorEnvelope` |
| `normalize_capabilities` | 去重、排序并校验能力标签 | `tuple[Capability, ...]` | `tuple[Capability, ...]` |
| `check_guard` | 取现有记录并判定本次动作是否允许 | `AgentId`、动作、可选 `TaskId` | 允许 / 拒绝原因 |
| `to_descriptor` | 内部可变记录转外部不可变快照 | `AgentRecord` | `AgentDescriptor` |
| `match_capability` | 判断快照是否具备某能力标签 | `AgentDescriptor`、`Capability \| None` | `bool` |
| `sort_page` | 按固定顺序组装 `AgentPage` | 快照元组、模板元组 | `AgentPage` |

调用规则（设计约束）：

- **所有变更必须走 `check_guard`**；处理器不得直接改 `agents` 表，也不得绕过状态判定。
- **`register` 只写 `idle`**：登记结果一律 `state = idle`、`current_task = None`，忽略 `descriptor.state`；忙碌只能由 `occupy` 写入。
- **`occupy` 是 `busy` 与 `current_task` 的唯一写入口**，`release` 是唯一清空者，`mark_offline` 只改在线状态、绝不清空占用。
- **查与写在同一次同步调用内完成**：`occupy` 的「读记录 → 判空闲 → 写占用」中间不 `await`，hub 的单事件循环保证不会被别的任务插进来；从非事件循环线程调用时必须先回到事件循环（见 6.2）。
- **`get` 与 `page` 只读**：不得修改记录，不得清 `last_reason`，返回的是新构造的快照，调用方拿到后改不动注册表。
- **审计在内存写入之后投递**：投递失败只记日志与看板告警，不回滚已经生效的状态，也不把成功改成失败。
- **内部记录不出门**：`AgentRecord` 只在注册表内部流转，对外只给 `AgentDescriptor`；调用方不能借快照改内部字段。

## 4. 运行时的数据结构

### 4.1 AgentRecord

注册表内部的一行，可变；对外快照由它生成，但 `last_reason` 不外露。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 主键，进程管理给的在册名 | 无 |
| `template` | `TemplateName` | 由哪个模板拉起，用于看板与排障 | 无 |
| `role` | `str` | `lead` / `worker`；在册记录一律 `worker`，lead 不登记 | `"worker"` |
| `capabilities` | `tuple[Capability, ...]` | 去重排序后的能力标签 | `()` |
| `state` | `AgentState` | 忙闲：`idle` / `busy` / `offline` | `AgentState.IDLE` |
| `current_task` | `TaskId \| None` | 当前持有的任务号；`offline` 时可能保留 | `None` |
| `pid` | `int \| None` | 进程号，进程不在时为 `None` | `None` |
| `started_at` | `Timestamp \| None` | 进程启动时间 | `None` |
| `last_reason` | `str \| None` | 最近一次离线原因，只进审计与日志 | `None` |
| `updated_at` | `Timestamp` | 最近一次变更时间，用于排障与审计 | 无 |

### 4.2 AgentQuery

`agent.list`、看板与调度器共用的查询条件；top_design 6.1 行内写 `{capability, template}`，这里补成正式结构。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `capability` | `Capability \| None` | 只返回具备该标签的 Agent；`None` 或空串表示不过滤 | `None` |
| `template` | `TemplateName \| None` | 只返回由该模板拉起的实例；`None` 表示不过滤 | `None` |

### 4.3 TemplateCatalog

启动时装载的模板索引，运行期只读。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `by_name` | `dict[TemplateName, AgentTemplate]` | 按模板名查，`register` 校验模板存在性与可拉起性用；含 `spawn = false` 的 lead 模板，登记时据此拒绝 | `{}` |
| `ordered` | `tuple[AgentTemplate, ...]` | 只含 `spawn = true` 的模板，按模板名升序，`page` 原样返回给 lead | `()` |

`AgentTemplate` 新增 `role`（`lead` / `worker`）、`spawn`（hub 是否拉起）与 `capabilities`（拉起后写入 `AgentDescriptor.capabilities`），字段定义见 top_design 5.4；`by_name` 与 `ordered` 都持有完整模板对象，区别只在 `ordered` 过滤掉 `spawn = false` 的模板。

### 4.4 对外类型

`AgentDescriptor`、`AgentTemplate`、`AgentPage` 沿用 top_design 5.5、5.4、5.6，不重复字段。本组件只负责三条生成规则：

- `AgentDescriptor` 的 `state` 与 `current_task` 取自当前记录，`capabilities`、模板名与 `role` 取自登记时的值（在册一律 `worker`），`pid` / `started_at` 原样透传；
- `AgentPage.agents` 包含全部状态的 Agent（含 `offline`），不因不可派活而隐藏，且一律 `role = worker`；能力过滤只筛 `agents`，`templates` 不受能力过滤影响但只含 `spawn = true` 的模板；
- 所有快照都是新对象、字段用元组，调用方修改不会影响注册表内部。

## 5. 状态契约

### 5.1 存储形态与生命周期

- **形态**：两张进程内字典表——`agents`（按 `agent_id`）与 `templates`（按 `name`），外加一个反向索引 `task_owners`（按 `task_id`）。没有 SQLite、没有文件、没有缓存层。
- **为什么不在账本里**：忙闲是进程内事实，进程一死就不成立；落库只会留下重启后必然过期的 `busy` 行。任务的权威状态由账本负责，注册表只负责「现在谁空着」。
- **生命周期**：hub 启动 → 读配置、校验模板 → 建空注册表 → 进程管理拉起并 `register` → 运行期 `occupy` / `release` / `mark_offline` → hub 退出时随进程消失。记录只增不删，直到进程结束；没有 `unregister` 接口。
- **重启语义**：新进程里注册表为空。这不是丢失数据：hub 退出时子进程随 stdio 关闭一起退出，旧的在册 Agent 已不存在；任务从账本恢复，由调度器重新排队或改派，Agent 由进程管理重新拉起后重新登记。

### 5.2 表与索引

`agents` 表：

| 列 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 主键，唯一 | 在册名，区分大小写 |
| `template` | `TemplateName` | 必须存在于 `templates` | 拉起它的模板 |
| `role` | `str` | 恒为 `worker`（lead 不登记） | 在册角色 |
| `capabilities` | `tuple[Capability, ...]` | 已去重、已排序 | 能力标签 |
| `state` | `AgentState` | `idle` / `busy` / `offline` | 忙闲 |
| `current_task` | `TaskId \| None` | 非空时必须在 `task_owners` 里指向本 Agent | 当前占用 |
| `pid` | `int \| None` | 正整数或 `None` | 进程号 |
| `started_at` | `Timestamp \| None` | ISO 8601 UTC 毫秒 | 启动时间 |
| `last_reason` | `str \| None` | ≤ 512 B | 最近离线原因 |
| `updated_at` | `Timestamp` | 单调不减 | 最近变更时间 |

`templates` 表：

| 列 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `name` | `TemplateName` | 主键，唯一，≤ 64 字符，不含 `#` | 模板名，lead 点名时用 |
| `role` | `str` | `lead` / `worker`；全配置恰好一个 `lead` | 模板角色，用于拒绝 lead 登记 |
| `spawn` | `bool` | P0 的 lead 模板必须 `false`，worker 模板必须 `true` | hub 是否拉起；`false` 不出现在 `page` |
| `adapter` | `str` | 非空 | `claude` / `codex` / `dsh` / `gemini` 等适配器名 |
| `command` | `str` | `spawn = true` 时非空；`spawn = false` 的 lead 模板可省略 | 启动命令 |
| `args` | `tuple[str, ...]` | 只读 | 命令参数 |
| `workdir` | `str` | 非空 | 工作目录 |
| `env_keys` | `tuple[str, ...]` | 只存键名，不存值 | 需要注入的环境变量键 |
| `capabilities` | `tuple[Capability, ...]` | 已去重、已排序，至多 16 个 | 拉起后写入 `AgentDescriptor.capabilities` |

`task_owners` 反向索引：

| 列 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `task_id` | `TaskId` | 主键，唯一 | 被持有的任务号 |
| `agent_id` | `AgentId` | 必须存在于 `agents` | 持有者 |
| `since` | `Timestamp` | 无 | 占用开始时间，排障用 |

一致性规则：`agents.current_task = T` 与 `task_owners[T] = agent_id` 必须同时成立或同时为空；两者只在 `occupy` 与 `release` 内、同一次同步调用里一起改。启动时 `agents` 为空，索引也为空，不需要重建。

### 5.3 状态机与硬约束

允许的迁移：

| 当前 | 动作 | 下一 | 触发者 | 说明 |
| --- | --- | --- | --- | --- |
| 无记录 | `register` | `idle` | 进程管理 | 首次登记，`current_task = None` |
| `idle` | `register` | `idle` | 进程管理 | 同名重登记，替换 `pid` / `started_at` / 能力，清 `last_reason` |
| `offline`（无占用） | `register` | `idle` | 进程管理 | 重新拉起，替换记录，清 `last_reason` |
| `busy` | `register` | 拒绝 `conflict` | — | 先释放占用再登记 |
| `offline`（有占用） | `register` | 拒绝 `conflict` | — | 先由调度器 `release` 清占用 |
| `idle` | `occupy` | `busy` | 任务调度器 | 写入 `current_task` 与 `task_owners` |
| `busy`（同一任务） | `occupy` | `busy`（无操作） | 任务调度器 | 幂等成功，不重写 `since`、不写审计 |
| `busy`（别的任务） | `occupy` | 拒绝 `false` | — | 一个 Agent 一个任务 |
| `offline` | `occupy` | 拒绝 `false` | — | 离线不可派活 |
| `busy` | `release` | `idle` | 任务调度器 | 清占用 |
| `idle` | `release` | `idle`（无操作） | 任务调度器 | 幂等，返回成功 |
| `offline` | `release` | `offline` | 任务调度器 | 只清占用，不改变离线 |
| `idle` / `busy` / `offline` | `mark_offline` | `offline` | 进程管理 | 保留 `current_task`，记 `last_reason` |
| `offline` | `mark_offline` | `offline`（刷新原因） | 进程管理 | 同因无操作；异因更新原因与时间 |

硬约束：

- **一个 Agent 至多持有一个任务**：`current_task` 指向别的任务时 `occupy` 失败；指向同一任务时按幂等成功处理。这是 top_design C2 在注册表侧的落点。
- **一个任务至多被一个 Agent 持有**：`task_owners` 已有别的持有者时 `occupy` 失败；这是防御性约束，用来在调度器重复派发时早失败，而不是让两个 worker 同时跑一个任务。
- **`busy` 必须有任务**：`state = busy` 推出 `current_task ≠ None`；`idle` 推出 `current_task = None`；`offline` 允许保留任务（进程崩了但调度器还没释放）。
- **`register` 不写忙闲**：登记结果一律 `idle`，`descriptor.state` 只作为调用方意图写进审计参数，不参与写入；`busy` 只能由 `occupy` 产生。
- **`mark_offline` 不清占用**：保留 `current_task` 是为了让调度器知道「死的时候在跑哪个任务」；清理由调度器调 `release` 完成，避免注册表替调度器做决定。
- **记录不删除**：没有 `unregister`；`offline` 记录留到进程结束，让看板能看到「谁掉线了」。同名重新登记是替换，不是新增。
- **快照不共享**：内部 `AgentRecord` 不交给调用方，`get` / `page` 一律新建快照。

### 5.4 快照、排序与过滤

- `get` 按 `agent_id` 精确匹配，区分大小写；不存在返回 `None`，不报错。
- `page` 先取全部记录，逐条 `to_descriptor`，再按 `query.capability` 过滤，最后排序。
- **排序固定**：`agents` 按 `agent_id` 字典序升序；`templates` 按 `name` 升序。同一份状态每次返回同样顺序，便于看板对比与测试断言。
- **过滤只作用于 agents**：`capability` 为空或 `None` 时返回全部；非空时只保留 `capabilities` 里含该标签的 Agent；`templates` 不受能力过滤影响——lead 需要看到「即使现在没人会，也能拉起某个模板」。
- **模板只列可拉起的**：`page` 的 `templates` 只含 `spawn = true` 的模板，按 `name` 升序；`spawn = false` 的 lead 模板不出现在 `AgentPage.templates`，也不会成为 `task.assign` 的 worker 模板。`by_name` 仍保留它，供 `register` 拒绝（见 4.3、7.1）。
- **在册一律 worker**：`agents` 快照带 `role`，P0 恒为 `worker`；lead 不登记，所以 `agent.list` 的候选人里没有 lead，调用方不需要再按 `role` 过滤。
- **不隐藏离线**：`offline` 的 Agent 照样出现在结果里，`agent.list` 的调用方据此判断不可派活；隐藏会让 lead 误以为名字不存在。
- **不分页**：在册 Agent 上限 256（见 5.5），一次全量返回的成本可控；top_design 12 留的分页问题按此结论关闭。新增超过上限时 `register` 返回 `invalid_argument`，不截断。

### 5.5 时间与配额

- **时间**：`started_at`、`updated_at`、`since` 都是 ISO 8601 UTC 毫秒字符串，例如 `2026-12-12T10:21:33.512Z`。`updated_at` 由注册表取当前时间写入，单调不减；同一毫秒内的多次变更允许相等。
- **`started_at` 回填**：进程管理可以不传（`None`），表示未知；传了就必须能解析成上述格式。注册表不因轻微时钟偏差拒绝未来时间，只记录原值。

| 字段 | 上限 | 超限行为 |
| --- | --- | --- |
| `agent_id` | 1..64 字符，匹配 `^[A-Za-z0-9][A-Za-z0-9._#-]*$`（`#` 只用于模板实例序号） | `invalid_argument` |
| `capabilities` | 至多 16 个标签，每个 1..32 字符，不含空白与控制字符 | `invalid_argument` |
| 模板 `capabilities` | 至多 16 个标签，规则同 Agent 能力 | 启动时报错，不进入运行期 |
| `role` / `spawn` | `role` ∈ {`lead`, `worker`}；`spawn` ∈ {`true`, `false`} | 启动时报错，不进入运行期 |
| `template` | 1..64 字符，且必须在模板目录里 | `invalid_argument` |
| `reason` | ≤ 512 B | `invalid_argument` |
| 在册 Agent 数 | 256（仅新增时；替换已有记录不计） | 新增超限返回 `invalid_argument` |
| 模板数 | 64 | 启动时报错，不进入运行期 |

能力标签只做「去重 + 按字典序排序 + 拒绝空白」，不校验词表；新增能力不需要改注册表。`agent_id` 允许大写，因为现有命名是 `worker-A` 这种形式。

### 5.6 错误映射

注册表只返回 top_design 8 已定义的错误码，不发明新码；`occupy` 的失败用 `false` 表达，原因写应用日志、不写审计。

| 错误码 | 触发点 | 调用方该怎么做 |
| --- | --- | --- |
| `invalid_argument` | `agent_id` 非法、能力或原因超配额、模板不存在、模板不可拉起（`spawn = false` 或 `role = lead`）、`descriptor.role` 不是 `worker`、`current_task` 非空、新增时在册数已满、时间格式错 | 修参数后重试；不要用同参数循环重试 |
| `conflict` | 重登记时该 Agent 仍持有任务（`busy` 或带占用的 `offline`） | 先让调度器 `release`，再重登记 |
| `not_found` | `mark_offline` / `release` 的 `agent_id` 不在册 | 拉 `agent.list` 刷新；启动对齐阶段按已释放处理 |
| `internal` | 未预期异常 | 带 `trace_id` 报给 lead，查 hub 日志 |

注册表没有 `timeout`、`unavailable`、`denied`：

- 不做长轮询、不等待外部事件，所以没有 `timeout`；
- 纯内存操作，不依赖磁盘与网络，进程活着就可写，所以没有 `unavailable`；hub 关闭时传输层先停止收请求，注册表不需要自己拒绝；
- 不认证、不鉴权，调用方是进程内固定部件，所以没有 `denied`（越权调用属于代码缺陷，见 6）。

`occupy` 返回 `false` 时不区分原因，调用方按 7.2 的「false 原因」表推断；注册表把内部原因写进应用日志，便于事后定位是离线、忙、任务被抢还是名字不存在。

### 5.7 启动、重启与关闭

**启动顺序**：

1. 读 `configs/agents.toml`，把 `[agents.<name>]` 映射成 `AgentTemplate`（`name`、`role`、`spawn`、`capabilities`、`adapter`、`command`、`args`、`workdir`、`env_keys`）；
2. 校验模板：名字唯一、数量 ≤ 64、必填字段非空（`spawn = true` 的模板要求 `command` 非空）、`role` 与 `spawn` 取值合法；重复或超限直接报错退出，不带着半套模板启动；`by_name` 收全部模板，`ordered` 只收 `spawn = true` 的模板；
3. 用模板建注册表，`agents` 与 `task_owners` 为空；
4. 进程管理按需拉起 worker 并调 `register`；
5. 调度器从账本取未完成任务，对 `assignee` 调 `get` 对齐：不在册或已离线的按「已离线」处理，回队列或判失败，然后调 `release` 清可能残留的占用（此时返回 `not_found`，按已释放处理）。

**重启恢复**：注册表不恢复任何 Agent 记录。hub 退出时子进程随 stdio 关闭退出，旧的 `pid` / `busy` 已无意义；任务状态以账本为准，Agent 以重新登记为准。看板在新 hub 起来后会先看到空 Agent 列表，这是正确状态，不是数据丢失。

**关闭**：没有 `close()` 或 `flush()`；hub 停止接收新请求后进程退出，内存表随之释放。关闭期间不需要把 Agent 标 `offline`——进程都不在了，写这一行没有意义。

## 6. 身份与权限

注册表不认证、不鉴权，只信任进程内调用方；它靠调用方向表与状态判定守住数据约束，不替代 MCP 工具面的权限矩阵。

### 6.1 允许的调用方

| 调用方 | 可调接口 | 说明 |
| --- | --- | --- |
| 进程管理 | `register`、`mark_offline` | 只有它能报「进程起来了 / 进程没了」 |
| 任务调度器 | `get`、`occupy`、`release` | 只有它能写占用；派发前的在册、空闲、能力覆盖校验也在它 |
| MCP 工具面 | `page` | `agent.list` 的读取端；身份与角色由 MCP 连接绑定（`lead` / `worker`），注册表只返回 worker |
| 看板导出 | `page` | 只读快照，忽略 `templates` |
| CLI / 运维 | `get`、`page` | 只读排障 |

除上述部件外，任何模块都不得直接持有注册表；需要数据就走接口。注册表不暴露成 MCP 工具、不开 HTTP、不接受 Agent 直接调用。

### 6.2 线程与调用纪律

- 所有方法都是同步方法，不 `await`、不 sleep；只能在 hub 的事件循环线程上调用。
- 如果将来有线程池或信号处理线程要调注册表，必须用 `loop.call_soon_threadsafe` 把调用排回事件循环，不能直接读写字典。
- `occupy` 的检查与写入必须在同一方法调用内完成；把「查空闲」和「写占用」拆成两个调用会让两个派发在中间插进来，破坏「一个 Agent 一个任务」。
- 日志只记 `agent_id`、`task_id`、状态与错误码；不记模板的 `command`、环境变量值或任务正文。

## 7. 接口规格

约定：`meta` 是 top_design 5.3 的 `RequestMeta`；注册表只用 `trace_id` 与 `actor` 写审计，`client_request_id` 不参与去重（写操作可安全重放，见各接口的幂等说明）。所有接口都在内存写入后立即返回，没有异步回调。四个写接口（`register` / `occupy` / `release` / `mark_offline`）的 `meta` 由调用方**必传**：注册表靠它写 `registry.*` 审计，缺失属于调用方实现错误，不按缺省值补。调用方分工：`register` / `mark_offline` 由进程管理传，`occupy` / `release` 由任务调度器传。

### 7.1 register

```python
register(descriptor: AgentDescriptor, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `descriptor.agent_id` | `AgentId` | 在册名 | 无 |
| `descriptor.template` | `TemplateName` | 由哪个模板拉起，必须存在且 `role = worker`、`spawn = true` | 无 |
| `descriptor.role` | `str` | 必须是 `worker`；`lead` 不登记 | `"worker"` |
| `descriptor.capabilities` | `tuple[Capability, ...]` | 能力标签，去重排序后保存 | `()` |
| `descriptor.state` | `AgentState` | 调用方意图；不参与写入，只记进审计参数 | `AgentState.IDLE` |
| `descriptor.current_task` | `TaskId \| None` | 必须为 `None`；占用只能由 `occupy` 写 | `None` |
| `descriptor.pid` | `int \| None` | 进程号 | `None` |
| `descriptor.started_at` | `Timestamp \| None` | 进程启动时间 | `None` |
| `meta` | `RequestMeta` | 追踪号与调用方 | 无 |

- 返回：`Ack(ok = true)`；登记后记录为 `idle`、`current_task = None`、`last_reason = None`、`role = worker`、`updated_at = now`。
- 错误：`invalid_argument`（`agent_id` 非法、模板不存在、模板 `spawn = false` 或 `role = lead`、`descriptor.role` 不是 `worker`、能力或时间格式不合法、`current_task` 非空、新增时在册数已满）、`conflict`（同名记录仍持有任务）、`internal`。
- 角色与可拉起性：`descriptor.role` 必须是 `worker`，命中的模板必须 `role = worker` 且 `spawn = true`；任一不满足返回 `invalid_argument`，不写记录、不写审计。lead 是外部 Agent，不经过 `register`；配置里的 lead 模板固定 `spawn = false`，只留在 `by_name` 里供这里拒绝，不进入 `agents`。
- 幂等：重复登记同一 Agent 不会产生第二行。**未占用时**返回成功并刷新 `pid` / `started_at` / `updated_at`；**已占用时**返回 `conflict`，说明它已在工作，按已有记录处理，不要循环重试。它不是无操作，调用方不能用 `register` 当心跳。
- 备注：只有进程管理能调，且调用时必须带 `meta`（`trace_id` 与 `actor = 进程管理`），否则写不出 `registry.register` 审计。`descriptor.state` 即使传 `busy` 也被忽略并强制成 `idle`，防止「登记即占用」绕过调度器；不符时审计参数里保留 `requested_state`，便于发现调用方错误。进程崩溃后重新拉起前，调度器要先 `release` 掉旧占用；否则带占用的记录会让 `register` 返回 `conflict`，避免新进程接管一个旧任务却没人改账本。

### 7.2 occupy

```python
occupy(agent_id: AgentId, task_id: TaskId, meta: RequestMeta) -> bool
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 要占用的 Agent | 无 |
| `task_id` | `TaskId` | 要派给它的任务，必须为正整数 | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方（调度器） | 无 |

- 返回：`true` 表示占用成功，记录变为 `busy` 且写入 `task_owners`；`false` 表示未占用，状态不变。
- 错误：没有错误通道；参数与状态问题一律 `false`，内部原因写应用日志，不写审计。
- `false` 的原因：

| 原因 | 判定 | 调用方处理 |
| --- | --- | --- |
| `not_found` | `agent_id` 不在册 | 刷新 `agent.list`，不要重试同一个名字 |
| `offline` | 记录状态是 `offline` | 让进程管理重新拉起并登记，或改派 |
| `busy` | 该 Agent 已持有**别的**任务 | 等释放或改派，不循环重试 |
| `task_owned` | 该 `task_id` 已被别的 Agent 持有 | 先查账本确认任务归属，这是重复派发的信号 |
| `invalid_task` | `task_id` 非正整数 | 调用方 bug，修代码 |

- 幂等：**是**。同一 `(agent_id, task_id)` 重复调用返回 `true`，不再写状态、也不改 `since`，不写审计；同一 Agent 换一个 `task_id` 调用返回 `false`。
- 备注：调度器调用时必须带 `meta`，`trace_id` 用于把 `registry.occupy` 与同一次 `sched.dispatch` 串起来。`occupy` 只检查「在册、非离线、空闲、任务未被别人持有」，**不**检查能力覆盖、截止时间、任务状态；那些是调度器派发前的职责。能力覆盖要看 `get` 返回的 `capabilities`。失败原因只进日志；调度器拿到 `false` 后应重新 `get` 一次，把当时状态写进自己的派发失败记录。

### 7.3 release

```python
release(agent_id: AgentId, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 要释放的 Agent | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方（调度器） | 无 |

- 返回：`Ack(ok = true)`。若有占用，清空 `current_task`、删除 `task_owners` 对应行；`busy` 变 `idle`，`offline` 保持 `offline`，`idle` 无操作。
- 错误：`not_found`（不在册）、`internal`。
- 幂等：**是**。重复释放返回成功；已空闲时不清任何东西——不更新 `updated_at`、不写审计。
- 备注：调用方（调度器）必须带 `meta`。接口不带 `task_id`，注册表释放的是该 Agent 当前持有的任务；调用方必须确信释放的就是自己那一单。当前调度器一个 Agent 只派一个任务，这个前提成立；若将来允许一个 Agent 排队多个任务，需要给 `release` 加 `task_id` 做校验（见 13.2）。

### 7.4 mark_offline

```python
mark_offline(agent_id: AgentId, reason: str, meta: RequestMeta) -> Ack
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 要标记的 Agent | 无 |
| `reason` | `str` | 离线原因，≤ 512 B，进审计与 `last_reason` | 无 |
| `meta` | `RequestMeta` | 追踪号与调用方（进程管理） | 无 |

- 返回：`Ack(ok = true)`；记录 `state = offline`、`last_reason = reason`、`updated_at = now`，**保留 `current_task` 与 `task_owners`**。
- 错误：`not_found`（不在册）、`invalid_argument`（原因为空或超长）、`internal`。
- 幂等：**是**。重复标记且原因相同视为无操作，不写审计；原因不同则刷新 `last_reason` / `updated_at` 并写一条审计；状态始终 `offline`。
- 备注：只有进程管理能调，且调用时必须带 `meta`。它不释放任务、不写账本、不取消轮次；调度器看到 `offline` 后自己决定 `release` 并把任务回队列或判失败。

### 7.5 get

```python
get(agent_id: AgentId) -> AgentDescriptor | None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `agent_id` | `AgentId` | 要查的 Agent | 无 |

- 返回：当前快照；不在册返回 `None`。
- 错误：无；不因不存在报错。
- 幂等：天然幂等，只读。
- 备注：调度器派发前用它看在册、忙闲与能力；`get` 之后到 `occupy` 之间状态可能被别的任务改掉，所以 `occupy` 仍要自己再判一次，不能只信这次读。

### 7.6 page

```python
page(query: AgentQuery) -> AgentPage
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `query.capability` | `Capability \| None` | 只返回具备该标签的 Agent；空表示全部 | `None` |
| `query.template` | `TemplateName \| None` | 只返回由该模板拉起的实例；空表示全部 | `None` |

- 返回：`AgentPage`；`agents` 含全部状态且 `role` 均为 `worker`，按 `agent_id` 升序；`templates` 只含 `spawn = true` 的模板，按 `name` 升序。
- 错误：无；查询对象由进程内调用方构造，类型错误属于代码缺陷。
- 幂等：天然幂等，只读。
- 备注：`page` 不缓存、不分页；每次调用都生成新快照。`capability` 与 `template` 可同时使用，取交集。`spawn = false` 的 lead 模板不返回，因此 `templates` 里出现的模板都能被 `task.assign` 拉起。看板导出与 `agent.list` 共用它，但看板只读 `agents`，不看 `templates`；调度器用 `template` 找同模板空闲实例。

## 8. 调用时序

画图与说明的规则：

- 参与者取自「设计结构」里的函数与资源；**参与本次调用的元素一个都不能省**，公共的 `validate_descriptor` / `normalize_capabilities` / `check_guard` / `to_descriptor` 按实际出现画成独立参与者。
- 每张图先写「过程 / 调用方 / 输入 / 输出」，再给有序列表；列表编号与图中 `autonumber` 的编号一一对应，`Note` 不占编号。
- 每一步写清：① 输入来自前面哪一步的产出；② 对输入做了什么；③ 产出什么。第 1 步先把调用方与请求定义清楚。
- 图只画成功路径；参数非法、状态不允许、名字不存在等分支写在 5.6、7 与 9.1，不塞进每张图。
- 读取类接口按使用场景合并说明：`get` 与 `page` 各一张，但调度器实际是「先 `get` 再 `occupy`」，这两张图在 8.2 里串起来。

### 8.1 register

过程：一次登记或重登记；调用方：进程管理；输入：`AgentDescriptor` 与 `RequestMeta`；输出：`Ack`，登记后记录为 `idle`。

```mermaid
sequenceDiagram
    autonumber
    participant P as 进程管理
    participant R as register
    participant V as validate_descriptor
    participant TPL as templates 表
    participant C as normalize_capabilities
    participant G as check_guard
    participant T as agents 表
    participant A as 审计日志

    P->>R: register(AgentDescriptor, meta)
    R->>V: validate_descriptor(descriptor)
    V->>TPL: 按 descriptor.template 查模板
    TPL-->>V: AgentTemplate 或 None
    V-->>R: 规范化描述或 invalid_argument
    R->>C: normalize_capabilities(descriptor.capabilities)
    C-->>R: 去重排序后的标签
    R->>G: check_guard(agent_id, action=register)
    G->>T: 读现有记录
    T-->>G: AgentRecord 或 None
    G-->>R: 允许或 conflict
    R->>T: 写 AgentRecord(idle, current_task=None, last_reason=None, updated_at=now)
    T-->>R: 已写入记录
    R-->>P: Ack(ok)
    R->>A: emit(AuditRecord registry.register)
```

1. 进程管理拉起子进程后，把 `AgentDescriptor`（`agent_id`、`template`、`role = worker`、`capabilities`、`pid`、`started_at`）与本次调用的 `RequestMeta`（`trace_id`、`actor`）交给 `register`；输入是第 1 步的完整描述，输出进入校验。
2. `register` 调 `validate_descriptor`，输入第 1 步的 `descriptor`，校验 `agent_id` 格式、新增时的在册数上限、`pid` 与 `started_at` 格式、`current_task` 必须为空，并确认 `descriptor.role` 是 `worker`（`lead` 不登记）。
3. `validate_descriptor` 用 `descriptor.template` 查 `templates` 表，输入模板名，输出模板对象或 `None`；`None` 时返回 `invalid_argument`。
4. `templates` 表返回命中的 `AgentTemplate`，或 `None`；模板 `spawn = false` 或 `role = lead` 时同样返回 `invalid_argument`，不进入登记。
5. `validate_descriptor` 把「字段与模板都合法」的规范化描述交回 `register`；不合法时在这里短路成 `invalid_argument`。
6. `register` 调 `normalize_capabilities`，输入第 5 步描述里的原始能力标签，做去重、排序与长度校验。
7. `normalize_capabilities` 返回规范化后的 `tuple[Capability, ...]`，超限时返回 `invalid_argument`。
8. `register` 调 `check_guard(agent_id, action=register)`，输入第 1 步的 `agent_id` 与「登记」这个动作。
9. `check_guard` 从 `agents` 表读同名记录，输入 `agent_id`，输出 `AgentRecord` 或 `None`。
10. `agents` 表返回现有记录或 `None`。
11. `check_guard` 判定：无记录或 `current_task = None` 时允许；已有占用时返回 `conflict`。
12. `register` 在允许时向 `agents` 表写入/替换记录：`state = idle`、`current_task = None`、`last_reason = None`、规范化能力、`updated_at = now`。
13. `agents` 表确认写入，返回已保存的记录。
14. `register` 向进程管理返回 `Ack(ok = true)`。
15. `register` 向审计日志投递 `AuditRecord(layer = hub, kind = registry.register)`；投递失败不回滚第 12 步。

### 8.2 occupy

过程：一次派发前的占用，含调度器先用 `get` 做前置判断；调用方：任务调度器；输入：`AgentId`、`TaskId`、`RequestMeta`；输出：`true` / `false`。

```mermaid
sequenceDiagram
    autonumber
    participant S as 任务调度器
    participant G1 as get
    participant P as to_descriptor
    participant O as occupy
    participant G as check_guard
    participant T as agents 表
    participant W as task_owners
    participant A as 审计日志

    S->>G1: get(agent_id)
    G1->>T: 读记录
    T-->>G1: AgentRecord 或 None
    G1->>P: to_descriptor(record)
    P-->>G1: AgentDescriptor
    G1-->>S: AgentDescriptor 或 None
    S->>S: 判在册、非离线、可占用、能力覆盖
    S->>O: occupy(agent_id, task_id, meta)
    O->>G: check_guard(agent_id, action=occupy, task_id)
    G->>T: 读 agents 记录
    T-->>G: AgentRecord
    G->>W: 读 task_owners[task_id]
    W-->>G: AgentId 或 None
    G->>G: 判定 not_found / offline / busy / task_owned
    G-->>O: 允许或 false
    O->>T: 写 busy、current_task、updated_at
    T-->>O: 已写入
    O->>W: 写 task_owners[task_id] = agent_id
    W-->>O: 已写入
    O-->>S: true
    O->>A: emit(AuditRecord registry.occupy)
```

1. 调度器拿到待派任务与 lead 点名的 `agent_id`，先调 `get(agent_id)`；输入是账本里的 `assignee`，输出期望是当前快照。
2. `get` 用 `agent_id` 读 `agents` 表。
3. `agents` 表返回 `AgentRecord` 或 `None`。
4. `get` 把记录交给 `to_descriptor`，输入内部记录，输出不可变快照；记录为 `None` 时跳过这一步。
5. `to_descriptor` 返回 `AgentDescriptor`（含 `state`、`current_task`、`capabilities`）。
6. `get` 把快照或 `None` 返回给调度器。
7. 调度器在本地判定：在册、非 `offline`、能力覆盖任务要求；若 `current_task = None` 可继续，若 `current_task` 已等于本次 `task_id`，仍调 `occupy` 走幂等确认；若持有别的任务则改派或回队列。
8. 前置判断通过后，调度器调 `occupy(agent_id, task_id, meta)`，输入第 1 步的 `agent_id`、任务号与本次派发的 `meta`。
9. `occupy` 调 `check_guard(agent_id, action=occupy, task_id)`，输入名字、动作与任务号。
10. `check_guard` 按 `agent_id` 读 `agents` 表，输入名字，输出记录。
11. `agents` 表返回当前 `AgentRecord`。
12. `check_guard` 再读 `task_owners[task_id]`，输入任务号，输出当前持有者。
13. `task_owners` 返回持有者 `AgentId` 或 `None`。
14. `check_guard` 判定：名字不存在记 `not_found`、状态 `offline`、`current_task` 指向别的任务、任务已被别的 Agent 持有，任一命中返回 `false`；`current_task` 等于本次 `task_id` 时按幂等允许；其余允许。
15. `check_guard` 把判定结果交回 `occupy`。
16. 允许且不是同一占用时，`occupy` 写 `agents`：`state = busy`、`current_task = task_id`、`updated_at = now`；同一占用时跳过 16–19。
17. `agents` 表确认写入。
18. `occupy` 写 `task_owners[task_id] = agent_id` 与 `since`。
19. `task_owners` 确认写入。
20. `occupy` 向调度器返回 `true`。
21. `occupy` 实际改变状态时（不是同一任务的幂等命中）向审计日志投递 `AuditRecord(layer = hub, kind = registry.occupy)`，`result = ok`；`false` 与幂等命中都不写审计，失败原因只进应用日志。

### 8.3 release

过程：一次释放；调用方：任务调度器；输入：`AgentId` 与 `RequestMeta`；输出：`Ack`，有占用则清空并回到 `idle`。

```mermaid
sequenceDiagram
    autonumber
    participant S as 任务调度器
    participant R as release
    participant G as check_guard
    participant T as agents 表
    participant W as task_owners
    participant A as 审计日志

    S->>R: release(agent_id, meta)
    R->>G: check_guard(agent_id, action=release)
    G->>T: 读记录
    T-->>G: AgentRecord 或 None
    G->>G: 判定 not_found / 空闲 / 离线
    G-->>R: 允许或 not_found
    R->>T: 清 current_task、busy→idle
    T-->>R: 已写入
    R->>W: 删 task_owners 对应行
    W-->>R: 已删除
    R-->>S: Ack(ok)
    R->>A: emit(AuditRecord registry.release)
```

1. 调度器在任务完成、取消、改派或进程退出后调 `release(agent_id, meta)`，输入要释放的 `agent_id` 与本次操作的 `meta`。
2. `release` 调 `check_guard(agent_id, action=release)`。
3. `check_guard` 从 `agents` 表读记录，输入 `agent_id`。
4. `agents` 表返回记录或 `None`。
5. `check_guard` 判定：不存在返回 `not_found`；存在则一律允许，`current_task = None` 时按无操作处理。
6. `check_guard` 把判定结果交回 `release`。
7. 有占用时 `release` 改 `agents`：清空 `current_task`、`busy` 改 `idle`、`offline` 保持、`updated_at = now`；无占用时跳过 7–10。
8. `agents` 表确认写入。
9. `release` 删 `task_owners` 对应行。
10. `task_owners` 确认删除。
11. `release` 向调度器返回 `Ack(ok = true)`。
12. 实际释放时 `release` 向审计日志投递 `AuditRecord(layer = hub, kind = registry.release)`，`task_id` 填被释放的任务号；无占用不写审计。

### 8.4 mark_offline

过程：一次离线标记；调用方：进程管理；输入：`AgentId`、原因与 `RequestMeta`；输出：`Ack`，保留当时的占用。

```mermaid
sequenceDiagram
    autonumber
    participant P as 进程管理
    participant O as mark_offline
    participant G as check_guard
    participant T as agents 表
    participant A as 审计日志

    P->>O: mark_offline(agent_id, reason, meta)
    O->>O: 校验 reason 长度
    O->>G: check_guard(agent_id, action=offline)
    G->>T: 读记录
    T-->>G: AgentRecord 或 None
    G->>G: 判定 not_found / 已离线
    G-->>O: 允许或 not_found
    O->>T: 写 state=offline、last_reason、updated_at
    T-->>O: 已写入
    O-->>P: Ack(ok)
    O->>A: emit(AuditRecord registry.offline)
```

1. 进程管理检测到子进程退出或重启，调 `mark_offline(agent_id, reason, meta)`，输入名字、退出原因与本次操作的 `meta`。
2. `mark_offline` 校验 `reason`：非空、≤ 512 B；超限直接返回 `invalid_argument`，不进入状态判定。
3. `mark_offline` 调 `check_guard(agent_id, action=offline)`。
4. `check_guard` 从 `agents` 表读记录。
5. `agents` 表返回记录或 `None`。
6. `check_guard` 判定：不存在返回 `not_found`；已 `offline` 且原因相同时按无操作处理；已 `offline` 但原因不同、或其余状态，允许变更。
7. `check_guard` 把判定结果交回 `mark_offline`。
8. 允许且需要变更时 `mark_offline` 写 `agents`：`state = offline`、`last_reason = reason`、`updated_at = now`，**不动** `current_task` 与 `task_owners`；同因无操作时跳过。
9. `agents` 表确认写入。
10. `mark_offline` 向进程管理返回 `Ack(ok = true)`。
11. 实际变更时 `mark_offline` 向审计日志投递 `AuditRecord(layer = hub, kind = registry.offline)`，`task_id` 填保留的任务号（没有则为 `None`）；无操作不写审计。

### 8.5 get

过程：一次单条查询；调用方：任务调度器（CLI 排障也走它）；输入：`AgentId`；输出：`AgentDescriptor` 或 `None`。

```mermaid
sequenceDiagram
    autonumber
    participant S as 任务调度器
    participant G as get
    participant T as agents 表
    participant P as to_descriptor

    S->>G: get(agent_id)
    G->>T: 读记录
    T-->>G: AgentRecord 或 None
    G->>P: to_descriptor(record)
    P-->>G: AgentDescriptor
    G-->>S: AgentDescriptor 或 None
```

1. 调度器（或 CLI）把要查的 `agent_id` 交给 `get`。
2. `get` 用 `agent_id` 读 `agents` 表。
3. `agents` 表返回 `AgentRecord` 或 `None`。
4. 记录存在时，`get` 调 `to_descriptor(record)`，输入内部记录，输出快照；记录为 `None` 时跳过这一步。
5. `to_descriptor` 返回 `AgentDescriptor`。
6. `get` 把快照或 `None` 返回给调用方。

### 8.6 page

过程：一次候选人与模板查询；调用方：MCP 工具面 `agent.list`（看板导出走同一条路径）；输入：`AgentQuery`；输出：`AgentPage`。

```mermaid
sequenceDiagram
    autonumber
    participant M as MCP agent_list
    participant P as page
    participant T as agents 表
    participant D as to_descriptor
    participant C as match_capability
    participant L as templates 表
    participant O as sort_page

    M->>P: page(AgentQuery)
    P->>T: 取全部记录
    T-->>P: AgentRecord 元组
    P->>D: to_descriptor(每条记录)
    D-->>P: AgentDescriptor 元组
    P->>C: match_capability(每条, capability)
    C-->>P: 过滤后的快照
    P->>L: 取全部模板
    L-->>P: AgentTemplate 元组
    P->>O: sort_page(agents, templates)
    O-->>P: AgentPage
    P-->>M: AgentPage
```

1. `agent.list` 把 `AgentQuery`（目前只有 `capability`）交给 `page`。
2. `page` 从 `agents` 表取全部记录。
3. `agents` 表返回当前全部 `AgentRecord`。
4. `page` 逐条调 `to_descriptor`，输入内部记录，输出不可变快照。
5. `to_descriptor` 返回全部 `AgentDescriptor`。
6. `page` 调 `match_capability`，输入每条快照与 `query.capability`，逐条判定是否保留。
7. `match_capability` 返回过滤后的快照；`capability` 为空时原样返回。
8. `page` 从 `templates` 表取可拉起模板（`spawn = true`，跳过 lead 模板）。
9. `templates` 表返回 `AgentTemplate` 元组（只含可拉起模板）。
10. `page` 调 `sort_page`，输入过滤后的 Agent 快照与可拉起模板（`spawn = true`），按固定顺序组装。
11. `sort_page` 返回 `AgentPage`（`agents` 按 `agent_id` 升序，`templates` 按 `name` 升序）。
12. `page` 把 `AgentPage` 返回给 `agent.list`；看板导出调用同一接口时只读 `agents`。

## 9. 处理流程

### 9.1 一次变更请求

```mermaid
flowchart TD
    A["收到 register / occupy / release / mark_offline"] --> B{"参数与配额合法？"}
    B -- 否 --> E1["invalid_argument 或 false"]
    B -- 是 --> C{"动作是 register？"}
    C -- 是 --> D{"同名记录存在？"}
    D -- 否 --> F["新建记录：idle，current_task=None"]
    D -- 是 --> G{"该记录有占用？"}
    G -- 是 --> E2["conflict"]
    G -- 否 --> H["替换记录：idle，current_task=None"]
    C -- 否 --> I{"记录存在？"}
    I -- 否 --> E3["not_found 或 false"]
    I -- 是 --> J{"状态机允许该动作？"}
    J -- 否 --> E4["conflict 或 false"]
    J -- 是 --> K["更新记录与 task_owners"]
    F --> K
    H --> K
    K --> L["生成回执或快照"]
    L --> M["emit 审计"]
    M --> N["返回调用方"]
```

说明：`register` 的「参数与配额合法」包括模板存在且 `role = worker`、`spawn = true`、`descriptor.role` 为 `worker`、能力合法、新增时在册数未满；`occupy` 的「状态机允许」包括非离线、无占用或已占用同一任务、任务未被别人持有，已占用同一任务时按幂等直接返回成功、不重写记录；`release` 与 `mark_offline` 只要求记录存在。失败分支直接返回，不写审计；只有实际变更的成功分支才走 `emit 审计`。

### 9.2 启动装载与重启对齐

```mermaid
flowchart TD
    A["hub 启动"] --> B["读 configs/agents.toml"]
    B --> C{"模板合法？"}
    C -- 否 --> E["报错退出，不进入运行期"]
    C -- 是 --> D["建空注册表（agents 与 task_owners 为空）"]
    D --> F["进程管理按需拉起 worker"]
    F --> G["register(AgentDescriptor)"]
    G --> H["调度器从账本取未完成任务"]
    H --> I{"assignee 在册且非离线？"}
    I -- 是 --> J["校验忙闲与能力后正常派发"]
    I -- 否 --> K["按已离线处理：回队列或判失败"]
    K --> L["release(assignee) 清残留占用"]
    L --> M["not_found 视为已释放"]
    J --> N["进入运行期"]
    M --> N
```

启动时注册表为空是预期状态：hub 退出会带走所有子进程，旧记录没有恢复价值；任务从账本恢复，Agent 重新登记。不在册或已离线的 `assignee` 都按已离线处理，释放可能残留的占用后回到运行期。

### 9.3 关闭

没有单独的关闭流程：hub 停止接收新请求后进程退出，`agents` / `templates` / `task_owners` 随进程释放。关闭期间不写 `offline`、不 flush、不做快照——没有消费者，也没有持久化。

## 10. 审计

注册表只对**实际改变状态的写调用**写审计；失败的写调用、无操作的幂等命中与只读调用都不写。成功时在内存写入之后投递；投递失败不回滚状态。

| 字段 | `registry.register` | `registry.occupy` | `registry.release` | `registry.offline` |
| --- | --- | --- | --- | --- |
| `layer` | `hub` | `hub` | `hub` | `hub` |
| `kind` | `registry.register` | `registry.occupy` | `registry.release` | `registry.offline` |
| `actor` | `meta.actor`（进程管理） | `meta.actor`（调度器） | `meta.actor`（调度器） | `meta.actor`（进程管理） |
| `target` | `agent_id` | `agent_id` | `agent_id` | `agent_id` |
| `task_id` | `None` | 本次 `task_id` | 被释放的任务号或 `None` | 保留的任务号或 `None` |
| `trace_id` | `meta.trace_id` | `meta.trace_id` | `meta.trace_id` | `meta.trace_id` |
| `method` | `registry.register` | `registry.occupy` | `registry.release` | `registry.offline` |
| `args` | `agent_id`、`template`、能力个数、`requested_state` | `agent_id`、`task_id` | `agent_id`、释放前的任务号 | `agent_id`、`reason`、释放前的任务号 |
| `result` | `ok` | `ok` | `ok` | `ok` |

规则：

- **同一次实际变更允许两条记录**：调度器写 `layer = sched` 的派发/释放记录，注册表写 `layer = hub` 的「注册表视角」记录；两者用同一个 `trace_id` 串起来，视角不同，不互相替代。
- **失败不在这里写**：所有失败的写调用（`invalid_argument` / `conflict` / `not_found` / `occupy` 的 `false`）都不写注册表审计；由调用方按自己的层记一条（进程管理 `layer = proc`、调度器 `layer = sched`），避免一次失败出现两三条重复记录。`occupy` 的内部原因写应用日志（`agent_id`、`task_id`、`not_found` / `offline` / `busy` / `task_owned` / `invalid_task`），供排障。
- **只记摘要**：`reason` 原样记（≤ 512 B），不记模板的 `command`、环境变量值、任务正文；`args_hash` 由审计按脱敏后的参数重算，注册表不自行计算。
- **读接口不写**：`agent.list` 每次调用已经由 MCP 工具面写一条 `layer = mcp` 的记录；注册表再写会重复，且高频轮询会把审计撑大。`get` / `page` 不带 `meta`，理由同任务账本：读不写审计，`trace_id` 由调用方的记录提供。
- **投递失败不回滚**：内存状态已经生效，审计投递失败只按 top_design 的审计失败策略处理（日志告警、看板标红、stderr 兜底），不把接口返回改成失败。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 登记 | 首次登记得到 `idle`；同名重登记替换 `pid` / `started_at` 且仍为一行；模板不存在、`agent_id` 非法、能力超限、新增时在册数满返回 `invalid_argument` |
| 登记边界 | 已有 `busy` 记录时重登记返回 `conflict`；带占用的 `offline` 记录重登记也返回 `conflict`；无占用的 `offline` 重登记回到 `idle` |
| 角色与可拉起性 | `descriptor.role = lead` 返回 `invalid_argument` 且不写记录；`role = lead` 或 `spawn = false` 的模板登记同样返回 `invalid_argument`；在册快照的 `role` 恒为 `worker`；`page.templates` 不含 `spawn = false` 的模板 |
| 占用 | `idle` 占用成功，`state = busy`、`current_task` 与 `task_owners` 同时写入；重复占用同一任务返回 `true` 且不重复写 |
| 占用失败 | 不在册、`offline`、已持有别的任务、任务已被别的 Agent 持有、`task_id` 非正，全部返回 `false` 且状态不变；应用日志记下对应原因，不写审计 |
| 释放 | `busy` 释放回 `idle`；`idle` 释放返回成功；`offline` 释放只清占用、保持离线；重复释放幂等 |
| 离线 | `mark_offline` 保留 `current_task`；重复标记幂等；原因为空或超长返回 `invalid_argument`；不在册返回 `not_found` |
| 查询 | `get` 不存在返回 `None`；`page` 含 `offline`；能力过滤只筛 Agent、不筛模板；`agents` 与 `templates` 顺序稳定 |
| 快照 | 调用方修改返回的 `AgentDescriptor` 或 `AgentPage` 不影响内部记录；`capabilities` 是元组；`last_reason` 不出现在快照里 |
| 审计 | 每个实际改变状态的写调用恰好一条 `layer = hub` 记录；`trace_id` 与调用方一致；`occupy` 失败与同一任务幂等命中、已空闲的重复释放、同因重复离线都不写；`get` / `page` 不写 |
| 重启 | 新进程注册表为空；调度器对未完成任务按 9.2 对齐；旧 `busy` 不会残留 |
| 契约 | 六个接口的返回类型与 top_design 6.3 一致；`occupy` 只返回 `bool`；错误码只来自 5.6 的集合 |

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 的部件或链路 | 本文对应 |
| --- | --- |
| 注册表职责：维护身份、能力、忙闲，输出选人快照 | 1、5、7.5、7.6 |
| 一次派活：查在册、占用、释放 | 7.2、7.3、8.2、8.3 |
| 注册与占用分工：进程管理登记，调度器写占用 | 1、5.3、7.1、7.2 |
| 看板 Agent 卡片：在线或忙闲、当前任务、进程号 | 4.1、5.4、7.6、8.6 |
| 状态、持久化与失败模式：注册表只在内存，重启重建 | 5.1、5.7、9.2 |
| 审计日志：占用与启停留痕 | 10 |

### 12.2 与 top_design.md 的对应

| top_design 6.3 的接口 | 本文 | 说明 |
| --- | --- | --- |
| `register(descriptor, meta) -> Ack` | 7.1 | 上游 6.3 已同步 `meta`；调用方（进程管理）必传；明确登记后一律 `idle`，`current_task` 必须为空 |
| `occupy(agent_id, task_id, meta) -> bool` | 7.2 | 上游 6.3 已同步 `meta`；调用方（调度器）必传；`false` 不区分原因，内部原因写应用日志、不写审计 |
| `release(agent_id, meta) -> Ack` | 7.3 | 上游 6.3 已同步 `meta`；调用方（调度器）必传；不传 `task_id`，释放当前持有 |
| `mark_offline(agent_id, reason, meta) -> Ack` | 7.4 | 上游 6.3 已同步 `meta`；调用方（进程管理）必传；`reason` 上限 512 B；保留占用 |
| `get(agent_id) -> AgentDescriptor \| None` | 7.5 | 一致 |
| `page(query) -> AgentPage` | 7.6 | 一致；明确不分页、含离线 Agent、`templates` 只含 `spawn = true` 的可拉起模板 |

- `AgentDescriptor` / `AgentTemplate` / `AgentPage` 沿用 top_design 5.5 / 5.4 / 5.6；`AgentQuery` 在 top_design 6.1 只是行内写法，本文在 4.2 补成正式结构。
- 四个写接口的 `meta` 是为了满足 top_design C3（跨部件请求带 `trace_id`）并让注册表自己写审计；top_design 6.3 已同步，调用方（进程管理 / 调度器）必须传，不能由注册表补默认值。

### 12.3 函数覆盖表

| 函数 / 元素 | 出现的图或流程 |
| --- | --- |
| `register` | 8.1、9.1 |
| `occupy` | 8.2、9.1 |
| `release` | 8.3、9.1、9.2 |
| `mark_offline` | 8.4、9.1 |
| `get` | 8.2、8.5、9.2 |
| `page` | 8.6 |
| `validate_descriptor` | 8.1、9.1 |
| `normalize_capabilities` | 8.1、9.1 |
| `check_guard` | 8.1–8.4、9.1 |
| `to_descriptor` | 8.2、8.5、8.6 |
| `match_capability` | 8.6 |
| `sort_page` | 8.6 |
| `agents` 表 | 8.1–8.4、8.6、9.1 |
| `templates` 表 | 8.1、8.6、9.2 |
| `task_owners` 反向索引 | 8.2、8.3、9.1 |
| 审计日志 | 8.1–8.4、10 |
| 看板导出 | 2、8.6（复用 `page`，只读 `agents`） |

### 12.4 与上游文档的差异

以下是本文与上游文档的差异；已同步的标「已同步」，仍需上游 MR 跟进的标「待同步」。

- **已同步：`role` / `spawn` / `capabilities` 字段**：top_design 5.4 的 `AgentTemplate` 已新增 `role`（默认 `worker`）、`spawn`（默认 `true`）、`capabilities`（默认 `()`），5.5 的 `AgentDescriptor` 已新增 `role`（默认 `worker`）；5.4 的说明段也已写明 P0 的 lead 外部、不登记、`spawn = false` 的模板不进 `templates` 列表。本文 4.1、4.3、5.2、5.4、7.1、8.1 与之一致：`agents` 记录一律 `role = worker`，lead 不登记；`register` 拒绝 `descriptor.role = lead` 与 `role = lead` / `spawn = false` 的模板；`page` 的 `templates` 只返回 `spawn = true` 的模板。top_design 6.3 只保留接口签名，登记拒绝与 `page` 过滤的具体口径以本文为准。

- **已同步：心跳没有接口**：structure 的注册表职责已删掉「心跳」，只保留启停与占用；top_design 6.3 也没有 `heartbeat`。本文 1 / 5.3 按「不做心跳」设计，在线判定只靠进程退出、MCP 连接断开与轮次超时；13.1 已决策不做。
- **已同步：「登记即 busy」的措辞**：structure 一次派活的时序图已改成「注册身份与能力，置 idle」，占用由调度器写；本文 5.3 / 7.1 的「登记一律 `idle`」与之一致。
- **已同步：`meta` 参数**：top_design 6.3 的四个写接口已补 `meta`；本文 7.1–7.4 按上游签名执行，且要求调用方（进程管理 / 调度器）必传，注册表不补默认值。
- **已对齐：配置形态**：`AgentTemplate` 的 `workdir` 缺省为 `.`（hub 工作目录），`env_keys` 取现有 `AgentSpec.env` 的键名（值可为 `${VAR}` 或字面值，审计只记键名）；`[process]` 缺失时用默认值。示例与领域模型新增 `role` / `spawn` / `capabilities` 三个字段，装配层按 top_design 5.4 / 6.10 映射。
- **保留的取舍：`release` 缺 `task_id`**：当前签名只按 `agent_id` 释放，注册表无法校验「释放的是不是调度器以为的那一单」。现在一个 Agent 只持有一个任务，风险可控；如果将来允许排队，需要给 `release` 加 `task_id`（见 13.2）。
- **保留的取舍：离线原因不外露**：`AgentDescriptor` 没有 `last_reason` 与 `updated_at`，`agent.list` 看不到「为什么离线」；本文把原因留在内部记录与日志里，成功离线时写一条审计。若 lead 需要在选人时看到原因，得给 `AgentDescriptor` 加可选字段，属于破坏性变更，先在 13.2 记着。
- **已同步：分页问题关闭**：top_design 12 已删掉「`page` 是否需要分页游标」；本文 5.4 / 7.6 的「不分页，用 256 个在册上限兜住」是唯一结论。
- **旧代码模型**：现有 `src/agent_hub/hub/registry.py` 是早期原型，用 `AgentSpec` 与 `AgentState.IDLE/RUNNING/QUEUED/EXITED`，没有 `AgentDescriptor`、`AgentTemplate`、`AgentQuery`，也没有 `occupy` / `release` / `mark_offline`。实现时应按本文与 top_design 重写，不沿用原型字段；这不涉及上游文档改动。
- **旧规格**：`spec.md` 里的房间、待办与 `waiting_reply` 已被 `structure.md` 的 `peer.*` 与六态状态机取代；本文只对齐 `structure.md` / `top_design.md`，不实现房间模型（与任务账本 design 的处理一致）。

## 13. 未决问题

### 13.1 已决策

- **不做心跳与僵死检测（2026-12-13）**：不提供 `heartbeat` 接口；在线判定只用进程退出、MCP 连接断开与轮次超时三种信号。理由：进程级心跳只能证明进程活着，证明不了 Agent 没卡死；真正的卡死由调度器的轮次超时/截止时间 `cancel` 后释放，注册表不重复判定。代价：进程活着但 Agent 卡死时，看板在任务截止或轮次超时前可能一直显示 `busy`，需要看审计与任务状态判断。
- **登记一律 `idle`（2026-12-12）**：`register` 忽略 `descriptor.state`，写 `idle`、`current_task = None`；`busy` 只由 `occupy` 写。理由：占用必须经过调度器的四项校验，不能让进程管理用一次登记绕过。
- **P0 的 lead 外部、不登记（2026-12-13）**：lead 在用户自己的编辑器 / DSH 里运行，hub 不拉起、不为它建 ACP 会话、不写注册表；配置里的 lead 模板固定 `spawn = false`，只留在 `TemplateCatalog.by_name` 里供 `register` 拒绝，不出现在 `page`。理由：P0 没有用户入口，托管 lead 还要额外的推送路径；代价是 `agent.list` 里看不到 lead，lead 是否在线由外部环境保证，`agents` 与在册上限只统计 worker。
- **一个任务至多一个持有者（2026-12-12）**：增加 `task_owners` 反向索引，`occupy` 在任务已被别的 Agent 持有时返回 `false`。理由：调度器重复派发时早失败，避免两个 worker 同跑一个任务；成本只是一次字典查询。
- **不分页（2026-12-12）**：`page` 一次返回全部；在册上限 256，超过时 `register` 报错。理由：候选规模由进程数决定，分页会让 lead 的选人逻辑复杂化，收益不足。
- **不持久化（2026-12-12）**：注册表只在内存，hub 重启为空；任务从账本恢复，Agent 重新登记。理由：忙闲是进程内事实，落库只会留下过期 `busy`。
- **`release` 幂等、未知返回 `not_found`（2026-12-12）**：重复释放成功；不在册返回 `not_found`，启动对齐阶段由调度器按已释放处理。理由：完成、取消、改派可能重复触发释放，幂等让调用方不必区分。
- **`occupy` 幂等（2026-12-12）**：同一 `(agent_id, task_id)` 重复调用返回 `true`，不重写状态与 `since`；同一 Agent 持有别的任务时返回 `false`。理由：调度器可能因超时重试，重复占用同一任务不应变成冲突。
- **审计只写实际变更（2026-12-12）**：四个写接口在真正改变记录时各写一条 `layer = hub`；失败、幂等无操作与 `get` / `page` 都不写，失败由调用方按 `proc` / `sched` 记录。理由：与任务账本一致，避免一次失败出现多条记录；成功记录提供注册表视角的复核。
- **模板运行期不重载（2026-12-12）**：模板只在启动时装载，改配置要重启 hub。理由：模板变化会影响已拉起进程的归属与看板展示，热重载需要额外的版本与迁移规则，当前不值得。

### 13.2 未决问题

- **离线原因是否外露**：`AgentDescriptor` 加 `last_reason` 会让 lead 选人时更清楚，但属于 wire 类型变更，且可能带出进程退出细节。是加可选字段，还是让 lead 查审计？当前只有内部记录、应用日志与成功离线的那条审计。
- **`release` 的任务校验**：要不要给 `release` 加可选 `task_id`，不匹配时返回 `conflict`？当前一个 Agent 一个任务，按 `agent_id` 释放足够；将来支持排队时需要。
- **模板热重载**：不重启 hub 追加或修改模板，需要处理「已拉起 Agent 的模板被删」与「模板版本变化」；当前选择重启。
- **记录删除与名字复用**：`offline` 记录一直留到进程结束，同名重新登记是替换。如果进程管理频繁重启同一个名字，历史离线原因会被覆盖；要不要保留一条最近 N 次的离线历史？当前只留最后一次。
- **能力标签语义**：现在只做字符串匹配，`python` 与 `python3` 算两种能力。要不要引入层级或别名（如 `lang:python`）？当前由 lead 与配置自行约定，注册表不解释。
- **`AgentQuery` 是否加状态过滤**：lead 可能想直接要「只看 idle」，现在得自己过滤 `AgentPage.agents`。加 `state` 字段成本很低，但会让查询语义变多；先看实际使用。
- **可观测性**：注册表没有指标（在册数、离线数、占用数、`occupy` 失败次数）。看板目前从 `page` 现算；要不要在注册表内维护计数器，避免每次全量遍历？

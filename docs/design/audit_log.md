# design spec：审计日志

> 组件级设计：把 [top_design.md](../top_design.md) 6.8 的 `emit` / `flush` / `last_hash` 细化到「一条记录怎么校验、脱敏、取号、接链、批量落盘、失败兜底、轮转与保留」，并补齐只读的命令行查询与完整性校验。
> 上游依赖：数据类型见 [top_design.md](../top_design.md) 3–5（`AuditRecord` / `Ack` / `ErrorEnvelope` / `Sha256`）；部件职责与记录范围见 [structure.md](../structure.md) 的「审计日志」整节；接口与链路分工见 [task_ledger.md](task_ledger.md) 与 [mcp_tool_surface.md](mcp_tool_surface.md)。
> 本文只写行为契约、文件格式与调用时序，不含 Python 实现，也不给性能优化建议。

## 1. 职责与边界

审计日志（下称「审计」）是 hub 的只追加事件流：每次信息传递、状态迁移与人工决策追加一行 JSON，行与行用哈希链首尾相接，按 UTC 日期分卷落盘，供事后离线检索与完整性校验。它只记不改、不参与业务判定，也不持有任何业务状态。

负责：

- **接收与校验**：从协议层、工具面、调度、进程管理、事件入口、任务账本与注册表接收 `AuditRecord`，校验必填字段、枚举、时间格式与字段配额，输出一条可写入的记录或 `invalid_argument`；
- **脱敏**：按字段名与正则替换密钥、令牌、Cookie、`Authorization` 头与命令行内联凭据为 `<redacted>`，输出脱敏副本，键名与命令形态保留；
- **编号与接链**：为每行分配单调递增的 `seq`，以「上一行哈希 + 本行规范化字节」计算 `hash`，输出可直接追加的规范行；
- **批量落盘**：后台写线程按批追加并按批 `fsync`，落盘成功后才认为这批记录完成，输出已提交偏移与链尾哈希；
- **背压与失败兜底**：队列满时阻塞生产者并在 `status.json` 标「审计背压」；写盘失败时把整批写入兜底文件、看板标红、日志告警，恢复后按 `seq` 补写；
- **轮转与保留**：按 UTC 日期与单卷 64 MiB 上限轮转，默认保留 30 天；删除整卷前写 `tombstone`，输出删除凭证；
- **只读查询与校验**：提供 `alpaca_agent_hub audit` 与 `alpaca_agent_hub audit verify` 两个命令行入口，按时间、任务、层与 actor 过滤，或校验哈希链与序号缺口。

不负责：

- **不决定记什么、什么时候记**：记录范围与字段取值由生产者按 [structure.md](../structure.md) 的审计表决定；审计只校验形态，不推断「这次调用值不值得记」；
- **不解析业务语义**：不查任务是否存在、不判断 `task_id` 是否有效、不解释 `result` 的业务含义；这些判断留在账本、调度器与工具面；
- **不裁决权限**：只在进程内被固定部件调用；查询走本机文件权限，不经过 MCP（模型上下文协议），也不给 Agent 提供任何读取入口；
- **不保证实时**：`emit` 入队即返回，落盘最多滞后一个批次（默认 200 ms）；需要确定已落盘时调用 `flush`；
- **不承担灾备重建**：账本损坏只从 SQLite 在线备份恢复（见 [task_ledger.md](task_ledger.md) 的 5.8），审计只做追溯，不重放业务状态；
- **不改写已落盘的行**：没有删除单行、修改行、重排接口；保留期清理只整卷删除并留 `tombstone`；
- **不写自己的审计**：审计的启动、轮转、清理、失败与查询都不产生 `AuditRecord`，避免递归；这些动作只进应用日志与 `status.json`。

本组件守住的硬约束：**一条记录只要被 `emit` 接收（拿到 `seq` 并进入队列），就必须在 `fsync` 成功或进入兜底文件之后才算完成；任何情况下都不丢弃、不静默降级、不改写已落盘的行。**

### 1.1 P0 部分：核心闭环

分级口径见 [p0_p1.md](p0_p1.md)：P0 是正常运行时完成「lead 派活 → worker 执行 → 交结果 → lead 汇总」闭环所必需的功能，并包含看板与审计；P1 是只在异常恢复、运维、升级或可选形态下才用到的功能。P0 不得依赖任何 P1 能力。

| 能力 / 机制 | 对应章节或接口 | P0 说明 |
| --- | --- | --- |
| `emit` 接收、校验、脱敏、取号并入队 | 7.1、4.2、5.7、8.1、9.1 | 生产者在成功改变状态后投递；返回 `None` 只代表入队，落盘保证看 `flush`；`validate_record` / `redact` / `shrink_args` / `next_seq` 都在这条路径上；`seq` / `prev_hash` / `hash` / `args_hash` 由审计覆盖，重复投递不去重。 |
| `flush` 屏障落盘 | 7.2、4.6、8.2、9.5 | 测试断言、关闭流程与备份脚本拷走状态目录前调用；`Ack(ok)` 表示屏障之前的行已 `fsync` 到主卷，或已进兜底并 `fsync`；超时返回 `unavailable` 且 `details.reason = flush_timeout`，记录仍在队列或兜底里，不丢。 |
| `last_hash` 链尾读取 | 7.3、4.5、8.3、8.4、8.6 | 写线程给每批首行接链、测试断言链是否前进；返回逻辑链尾（可能已在兜底里），不能用它判断最后一行是否落盘；空目录返回 `GENESIS`。 |
| `write_batch` 批量规范化、接链、追加与 `fsync` | 7.4、4.3、4.4、5.3、8.4、9.2 | 一批一次 `fsync`；失败先 `ftruncate` 回 `committed_offset` 重试一次，仍失败整批进兜底；同一批不跨卷、不拆行；`drain_loop` 是唯一调用方。 |
| `replay_spool` 兜底补写 | 7.5、4.11、5.9、8.6 | 降级期间新记录继续进兜底，写线程周期性补写，启动时 `open_state` 先补写 `spool/` 再服务；补写成功才删兜底文件，首行链头对不上则停止并报 `unavailable`。P0 的补写覆盖 `spool/`；`spill_path` 的导入属 P1（见 1.2）。 |
| `query` 只读检索 | 7.6、4.7、4.8、5.1、8.5 | `alpaca_agent_hub audit` 按 `ts` / `task_id` / `layer` / `actor` / `kind` 过滤，经 `scan_volumes` 排卷、`format_output` 输出 `text` / `jsonl`；损坏行计 `bad_lines` 且退出码 1；只读、不拿写锁、不判链、不读 `tombstone`。 |
| 哈希链与规范化序列化 | 5.3、5.4、5.10、8.4、13.1 | 键排序、无空白、UTF-8；`hash = sha256(prev_hash + 换行 + canonical(body))`；卷首接上卷末哈希、首卷用 `GENESIS`；链在单条写线程内按批推进，`ts` 不参与排序、顺序由 `seq` 决定。 |
| 脱敏与单行 8 KiB 预算 | 5.3、5.7、8.1 | 字段级与文本正则脱敏、键名保留；默认 `payload = "hash"`，正文只留哈希与长度；`args` 超限由 `shrink_args` 收缩、不拒绝整条记录，只有不可收缩字段超配额才 `invalid_argument`。 |
| 背压：有界队列 8192，满则阻塞 | 4.1、4.5、5.5、9.1、13.1 | `emit` 不超时、不丢弃；`backpressure_since` 与阻塞生产者数由 `publish_status` 写进 `status.json`；关闭时被唤醒并抛 `unavailable`，不会把记录塞进已关闭的队列。 |
| 按日卷 | 5.2、5.6、8.4 | 卷名 `audit-YYYYMMDD.jsonl`，日期取 UTC；跨日后的下一批换当日卷、卷首接上卷末哈希。P0 只保证一天一卷，不做 64 MiB 提前轮转，也不会出现同日 `-NN` 续卷（见 1.2）。 |
| `status.json` 运行状态发布 | 4.12、8.4、8.6、9.2、6.1 | 先写 `status.json.tmp` 再 `rename`；看板只读它取 `mode`、`backpressure`、`queue_depth`、`spool_files`、`last_durable_seq` 等，P0 保证背压与降级对看板可见。 |
| 写盘失败兜底与「不丢事件」 | 1、5.8、8.6、9.2、13.1 | 主卷失败先截断重试，再整批进 `spool/` 并 `fsync`；兜底非空时新记录只进兜底，避免补写插到已写行前面；每个兜底文件都按整行校验，末尾半行丢弃，文件本身不自动删。 |
| 兜底也不可写时的 stderr 溢写 | 4.1、4.5、9.2 | 主卷与 `spool/` 都失败时逐行写带 `AUDIT-SPILL ` 前缀的 stderr、`spilled_lines` 递增并置 `status = fatal`，不假装已落盘；`spill_path` 的导入属 P1（见 1.2）。 |
| 启动尾部检查与 `seq` 恢复 | 5.4、5.5、5.9、9.3、13.1 | 只查末卷尾部 64 KiB：半行 `ftruncate` 到最后一个完整行，完整但哈希或 `seq` 不连续则拒绝启动；`tombstones.jsonl` 不存在按空处理（P0 不产生它），存在则按 5.9 校验；`last_seq` 取主卷末行、兜底最大号与 `tombstone.last_seq` 的最大值 +1，已进主卷或兜底的号不回收。 |
| 关闭顺序 | 5.9、9.5 | 置 `closing` 拒绝新 `emit`、投 `close` 屏障、最后一批落盘或整批进兜底、尝试一次补写、发布最终 `status.json`、释放 `writer.lock` 并 `join` 写线程；超时不再等待，由下次启动的尾部检查接住。 |
| 单写者与权限边界 | 5.1、5.2、6.1、6.2 | 目录 `0700`、文件 `0600`、`writer.lock` 排他锁，第二个 hub 返回 `conflict`；不开放 MCP 或 HTTP 读取入口，Agent 拿不到审计内容；CLI 只读、不拿写锁。 |
| 记录契约与错误映射 | 5.8、10、12.1 | 字段沿用 `AuditRecord` 不增删；成功才写、失败由调用方自己记；正文默认不进审计，路径、命令与 `diff` 摘要保留；错误码只取 `invalid_argument` / `not_found` / `conflict` / `unavailable` / `denied` / `internal`。 |

只实现 P0 时本模块的形态：审计是「运行期与重启后都能继续接链的只追加日志」——六个接口齐备，按 UTC 日分卷，主卷失败进 `spool/` 并在进程内与启动时补写，兜底也失败时写 `AUDIT-SPILL` 到 stderr 并置 `fatal`，背压与降级经 `status.json` 对看板可见，命令行可用 `alpaca_agent_hub audit` 检索。不存在 `audit verify`、按大小轮转、保留期清理与 `tombstone`、`payload = "full"`、`spill_path` 导入；目录只增不减，容量由运维人工控制；单卷不再保证 64 MiB 上限，同一天只有 `audit-YYYYMMDD.jsonl` 一卷。链完整性仍由写入时接链与启动尾部检查守住，但 P0 不提供定位删改断点的工具。

P0 跨模块依赖：审计不反向调用任何业务模块；业务部件对审计是单向投递（成功改变状态后调 `emit`）。P0 只依赖 `domain.AuditRecord` / `domain.Ack` / `domain.ErrorEnvelope` / `domain.Sha256` 等纯数据类型，以及 `observability.get_logger("audit")`；持久化只依赖状态目录文件系统，异常以 `AuditError`（`HubError` 子类，承载 `ErrorEnvelope`）抛出，沿用 5.8 的错误码体系。`dashboard_export` 读 `status.json`、CLI（`main`）调 `query` 都是消费方向，不是审计的依赖；`flush` 由关闭流程与测试调用，同样是被调方向。

P0 为 P1 预留的边界：4.1 的 `volume_max_bytes` / `retention_days` / `payload` / `spill_path`、4.9 的 `Tombstone`、4.10 的 `VerifyReport`、4.12 的 `retention_days`、5.2 的 `audit-YYYYMMDD-NN.jsonl` 文件名、5.6 的 `rotate_if_needed` 按大小分支与 `cleanup_expired`、`replay_spool` 的 `spill_path` 参数、`verify` 与 CLI 退出码 0 / 1 / 2 都已定义，P1 只补实现，不改接口签名、文件格式与错误码集合；P0 对 `payload = "full"` 与非空 `spill_path` 在启动校验时返回 `invalid_argument`，用的仍是第 8 节既有错误码。

### 1.2 P1 部分：非核心功能

| 能力 / 机制 | 对应章节或接口 | 延后理由与 P0 降级 |
| --- | --- | --- |
| `verify` 完整性校验（`gaps` / `breaks` / `noncanonical` / `missing` / `tail_open`） | 7.7、4.7、4.10、5.4、8.7、9.3 | 只在怀疑删改、排查断链或审计交接时由运维显式调用，正常闭环不触发。P0 降级：不提供 `alpaca_agent_hub audit verify`；启动只做末卷尾部检查，发现链不连续就拒绝启动并交人工处理，不保证能定位断点与缺口。注意 5.4 与 9.3 的拒绝提示已按 P0 改为「用备份恢复或找维护者」，P1 补上 `verify` 后再提供断点定位。 |
| 按大小提前轮转与同日 `-NN` 续卷 | 5.2、5.6、8.4（步骤 13–18）、4.1 的 `volume_max_bytes`、`rotate_if_needed` 的按大小分支 | 只用于控制单卷体积，正常闭环不依赖。P0 降级：`rotate_if_needed` 只保留按日换卷分支，不检查 64 MiB，同一天只有 `audit-YYYYMMDD.jsonl` 一卷；`volume_max_bytes` 配置项保留但不生效。P0 只保证按日卷，P1 才保证单卷不超过 64 MiB。 |
| 保留期清理与 `tombstone` | 5.6、9.4、4.9、5.2 的 `tombstones.jsonl`、`cleanup_expired` | 只在长期运行、磁盘容量管理与审计交接时需要。P0 降级：不调用 `cleanup_expired`、不产生 `tombstone`、不删除任何卷，目录只增不减；`status.json.retention_days` 只回显配置值。P0 只保证目录内容完整，P1 才保证按 `retention_days` 自动收敛；P0 期间容量由运维人工归档或扩盘。 |
| `payload = "full"` 全文模式 | 4.1 的 `payload`、5.7、10、13.2 | 只在需要看正文排障时由人改配置并重启，默认的哈希模式已能定位调用。P0 降级：启动校验只接受 `payload = "hash"`，配成 `"full"` 报 `invalid_argument`；正文四类键的哈希处理分支保留，P1 只填全文实现。按任务临时开全文的机制本就未决（13.2），不在 P0 也不在 P1 的已定契约内。 |
| `spill_path` 跨重启导入与补写 | 4.1 的 `spill_path`、5.9 步骤 6、`replay_spool` 的 `spill_path` 参数、9.2 末段、4.5 的 `spilled_lines`、13.2 | 只在主卷与 `spool/` 都写不进（磁盘满、只读挂载）的最后一道兜底之后才有意义，且依赖运维先重定向 stderr。P0 降级：仍逐行写 `AUDIT-SPILL` 到 stderr 并置 `fatal`（行不静默消失），但不扫描、不导入 `spill_path`，这些行停在运维重定向的文件里、不回到链上；P0 启动校验对非空 `spill_path` 报 `invalid_argument`。P0 只保证「行在进程外有人看得见」，P1 才保证「下次启动把它们接回主卷」。 |

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| MCP 工具面、ACP 客户端、任务调度器、进程管理、事件入口、任务账本、注册表 | `emit(AuditRecord)` | 单向投递 | 成功改变状态或完成一次调用后投递；入队即返回，失败不回滚业务 |
| 测试、hub 关闭流程、备份脚本 | `flush()` | 同步调用 | 断言、退出与拷走状态目录前强制落盘 |
| 写盘线程 | `last_hash()` | 同步调用 | 取链尾哈希作为下一行的 `prev_hash` |
| 写盘线程 | `write_batch`、`replay_spool`、`rotate_if_needed`、`cleanup_expired`、`publish_status` | 内部调用 | 只在单条写线程上串行执行 |
| 命令行 / 运维 | `query`、`verify` | 只读调用 | 独立进程打开卷文件，不经过 hub，也不拿写锁 |
| 审计 → 应用日志 | `observability.get_logger("audit")` | 单向输出 | 只记 `seq`、文件名、错误码与计数，不记正文与密钥 |
| 审计 → 文件系统 | `state/audit/` 下的卷、兜底、`tombstone` 与 `status.json` | 持久化 | 唯一的外部依赖；不写 SQLite、不开端口 |

审计自身只依赖三样东西：状态目录的文件系统、`domain` 里的 `AuditRecord` 等纯数据类型、`observability` 的 logger。它**不** import `acp`、`mcp_server`、`hub`、`gui`，也不 import 任何数据库驱动；所有业务部件只单向依赖审计，避免形成环。查询与校验是独立命令行进程，不反向依赖 hub。

## 3. 设计结构

图中的箭头表示数据流，标注的是流过去的数据；返回数据沿原边反向流动，只画一次。分区按对外接口与执行者划分：`emit`、`flush`、`last_hash` 各一个执行区，后台写盘线程（`drain_loop` / `write_batch` / `replay_spool`）一个执行区，轮转与只读查询（`rotate_if_needed` / `cleanup_expired` / `query` / `verify`）一个执行区；**公共的校验、脱敏、压缩、规范化、取号与状态发布不分区**，画在区外，被各执行区共用；队列、写线程状态、卷、兜底文件、`tombstone` 与 `status.json` 作为资源也画在区外。

```mermaid
flowchart TB
    SRC["生产者部件<br/>MCP 工具面 / ACP 客户端 / 调度器 / 进程管理 / 事件入口 / 任务账本 / 注册表"]
    OPS["测试 / 关闭流程 / 备份脚本<br/>调 flush 与 last_hash"]
    CLI["CLI<br/>alpaca_agent_hub audit / audit verify"]

    subgraph Z_EMIT["emit 执行区"]
        EMIT["emit(record)<br/>校验、脱敏、取号并入队"]
    end
    subgraph Z_FLUSH["flush 执行区"]
        FLUSH["flush()<br/>投屏障并等待落盘"]
    end
    subgraph Z_HASH["last_hash 执行区"]
        LH["last_hash()<br/>读链尾哈希"]
    end
    subgraph Z_WRITE["写盘线程执行区"]
        DRAIN["drain_loop()<br/>取批、驱动写盘与补写"]
        WB["write_batch(batch)<br/>追加、fsync、失败转兜底"]
        RS["replay_spool(limit)<br/>按 seq 把兜底行补回主卷"]
    end
    subgraph Z_CLI["轮转与查询执行区"]
        ROT["rotate_if_needed(size)<br/>到 64 MiB 提前换卷"]
        CLEAN["cleanup_expired(now)<br/>按保留期删卷并写 tombstone"]
        QUERY["query(filter)<br/>按条件只读过滤"]
        VERIFY["verify(filter)<br/>校验哈希链与缺口"]
    end

    VAL["validate_record(record)<br/>字段、枚举与配额校验"]
    RED["redact(value)<br/>字段级与正则脱敏"]
    SHRINK["shrink_args(args)<br/>把单行压进 8 KiB"]
    NORM["normalize(record, seq, prev_hash)<br/>规范序列化并算哈希"]
    NEXT["next_seq()<br/>分配审计序号"]
    SCAN["scan_volumes(filter)<br/>列卷并按首 seq 排序"]
    FMT["format_output(page, format)<br/>text / jsonl 输出"]
    PUB["publish_status()<br/>原子写 status.json"]
    OPEN["open_state() / close()<br/>目录、恢复与退出"]
    LOG["应用日志<br/>agent_hub.audit logger"]

    Q["audit_queue<br/>有界队列 8192"]
    WS["writer_state<br/>链尾、偏移、背压与降级标记"]
    VOL["state/audit/audit-YYYYMMDD*.jsonl<br/>按日卷（0600）"]
    SP["state/audit/spool/*.jsonl<br/>写盘失败兜底（0600）"]
    TOM["state/audit/tombstones.jsonl<br/>删除凭证（0600）"]
    STAT["state/audit/status.json<br/>看板读取的运行状态（0600）"]
    BOARD["看板 / 浏览器页<br/>读 status.json 与卷尾部"]

    SRC -- "AuditRecord" --> EMIT
    EMIT -- "入队回执或 invalid_argument" --> SRC
    OPS -- "flush()" --> FLUSH
    FLUSH -- "Ack" --> OPS
    OPS -- "last_hash()" --> LH
    LH -- "Sha256" --> OPS
    CLI -- "AuditQuery" --> QUERY
    QUERY -- "AuditPage 与输出行" --> CLI
    CLI -- "AuditQuery" --> VERIFY
    VERIFY -- "VerifyReport 与退出码" --> CLI

    EMIT -- "record" --> VAL
    VAL -- "通过或 invalid_argument" --> EMIT
    EMIT -- "args" --> RED
    RED -- "脱敏后的 args" --> EMIT
    EMIT -- "args" --> SHRINK
    SHRINK -- "受预算约束的 args" --> EMIT
    EMIT -- "取号" --> NEXT
    NEXT -- "seq" --> EMIT
    NEXT -- "写回 last_seq" --> WS
    EMIT -- "QueuedRecord" --> Q
    EMIT -- "背压标记" --> WS

    Q -- "QueuedRecord[]" --> DRAIN
    FLUSH -- "FlushBarrier" --> Q
    DRAIN -- "屏障结果" --> FLUSH
    DRAIN -- "AuditBatch" --> WB
    WB -- "取链尾" --> LH
    LH -- "prev_hash" --> WB
    WB -- "record + seq + prev_hash" --> NORM
    NORM -- "规范行与 hash" --> WB
    WB -- "规范行" --> VOL
    VOL -- "已写字节或 OSError" --> WB
    WB -- "失败批" --> SP
    SP -- "兜底行" --> RS
    RS -- "补写行" --> VOL
    VOL -- "补写结果" --> RS
    RS -- "已补写文件" --> SP
    RS -- "补写报告" --> DRAIN

    WB -- "链尾、偏移、大小" --> WS
    WS -- "链尾与当前卷" --> LH
    WB -- "当前大小" --> ROT
    ROT -- "新卷路径" --> WB
    ROT -- "旧卷" --> VOL
    VOL -- "新卷句柄" --> ROT
    DRAIN -- "空闲时触发" --> CLEAN
    CLEAN -- "待删卷" --> VOL
    CLEAN -- "删除记录" --> TOM
    CLEAN -- "清理结果" --> WS
    WS -- "内存状态" --> PUB
    PUB -- "status.json" --> STAT
    STAT -- "降级与背压标记" --> BOARD
    WB -- "状态变化时触发" --> PUB
    RS -- "恢复时触发" --> PUB
    VOL -- "最近若干行" --> BOARD
    WB -- "写盘失败告警" --> LOG

    QUERY -- "读取行" --> VOL
    VOL -- "原始行" --> QUERY
    QUERY -- "命中行" --> FMT
    FMT -- "输出行" --> QUERY
    QUERY -- "查询范围" --> SCAN
    SCAN -- "卷路径列表" --> QUERY
    VERIFY -- "卷路径列表请求" --> SCAN
    SCAN -- "有序卷列表" --> VERIFY
    VERIFY -- "读取行" --> VOL
    VOL -- "行流" --> VERIFY
    VERIFY -- "读取删除凭证" --> TOM
    TOM -- "tombstone 行" --> VERIFY

    OPEN -- "启动时恢复链尾" --> VOL
    VOL -- "末行与校验结果" --> OPEN
    OPEN -- "启动时读兜底" --> SP
    OPEN -- "启动时拉起线程" --> DRAIN
    OPEN -- "关闭时先 flush" --> FLUSH
    FLUSH -- "关闭确认" --> OPEN
    OPEN -- "启动与关闭状态" --> WS
    OPEN -- "IO 错误" --> LOG
```

函数清单：

| 函数 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `emit` | 校验、脱敏、压缩、取号并入队 | `AuditRecord` | `None`（入队即返回） |
| `flush` | 投屏障并等待屏障之前的记录落盘 | 无 | `Ack` |
| `last_hash` | 读链尾哈希，供下一行接链 | 无 | `Sha256` |
| `write_batch` | 规范化、接链、追加、`fsync`、按需轮转 | `AuditBatch` | `BatchResult` |
| `replay_spool` | 把兜底文件中的行按 `seq` 补回主卷 | 最多文件数、可选溢出路 | `ReplayReport` |
| `query` | 按条件只读过滤并格式化输出 | `AuditQuery` | `AuditPage` |
| `verify` | 校验卷顺序、链头、逐行哈希与序号连续性 | `AuditQuery` | `VerifyReport` |
| `drain_loop` | 写线程主循环：取批、调 `write_batch`、空闲时轮转清理 | 无 | 无（线程生命周期） |
| `validate_record` | 校验字段、枚举、时间与配额 | `AuditRecord` | 通过 / `ErrorEnvelope` |
| `redact` | 递归替换敏感键值与文本中的内联凭据 | `object` | 脱敏副本 |
| `shrink_args` | 把 `args` 压进单行 8 KiB 预算 | `dict`、预算 | 收缩后的 `args` |
| `normalize` | 键排序、无空白、UTF-8 序列化并按公式算 `hash` | 记录、`seq`、`prev_hash` | 规范行字节与 `hash` |
| `next_seq` | 在链锁内把序号加一 | 无 | `Seq` |
| `rotate_if_needed` | 超过单卷上限时关闭旧卷并开新卷 | 当前偏移 | 新卷路径或「不轮转」 |
| `cleanup_expired` | 删除超过保留期的整卷并写 `tombstone` | 基准时间 | 删除清单 |
| `scan_volumes` | 列卷并按首行 `seq` 排序，供查询与校验共用 | `AuditQuery` | 有序卷路径 |
| `format_output` | 把命中行转成 `text` 或 `jsonl` | 行、格式 | 输出行 |
| `publish_status` | 原子写 `status.json`，供看板读背压与降级 | `WriterState` | 无 |
| `open_state` / `close` | 建目录、恢复链尾、拉起线程；关闭时先 drain | 配置 | 就绪句柄 |

调用规则（设计约束）：

- 只有 `drain_loop` 一条线程写卷与兜底文件；`emit`、`flush`、`last_hash` 可以在别的线程调用，但 `emit` 与 `flush` 禁止在写线程上调用，否则自己等自己。
- `seq` 与入队必须在同一把链锁内完成；`seq` 只由 `next_seq` 分配，调用方自带的 `seq`、`prev_hash`、`hash` 一律被覆盖。
- 哈希在写线程里按批逐行计算，链尾取自 `last_hash`；`emit` 只分配 `seq`、不预计算哈希，避免队列里的预约号与已落盘行争用链尾。
- 只有 `write_batch` 写卷；只有 `replay_spool` 补写；只有 `rotate_if_needed` 换卷；只有 `cleanup_expired` 删卷。任何函数不得直接 `open` 卷做追加。
- 兜底文件非空时，新记录只能继续进兜底文件，**不得**直接写主卷，否则补写顺序会插到已写行前面。
- 查询与校验只读：不创建目录、不写 `status.json`、不拿写锁、不改文件；读到的最后一行若没有换行符，按「正在写」忽略。

## 4. 运行时的数据结构

### 4.1 AuditConfig

审计的启动配置，来自 `configs/agents.toml` 的 `[audit]` 段与默认值。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `dir` | `str` | 审计目录，相对仓库根解析 | `"state/audit"` |
| `queue_capacity` | `int` | 有界队列容量，满则阻塞生产者 | `8192` |
| `batch_max_lines` | `int` | 单批最大行数 | `256` |
| `batch_max_bytes` | `int` | 单批最大字节数，先到者生效 | `1048576` |
| `flush_interval_ms` | `int` | 队列非空时最长等待时间 | `200` |
| `volume_max_bytes` | `int` | 单卷上限，达到或将要超过时提前轮转 | `67108864` |
| `retention_days` | `int` | 卷保留天数 | `30` |
| `payload` | `str` | `"hash"` 只存正文哈希与长度；`"full"` 存全文 | `"hash"` |
| `flush_timeout_ms` | `int` | `flush` 等屏障的上限 | `5000` |
| `close_timeout_ms` | `int` | 关闭时等 drain 的上限 | `10000` |
| `replay_interval_s` | `int` | 降级后重试补写的间隔 | `30` |
| `status_publish_ms` | `int` | `status.json` 最短发布间隔 | `1000` |
| `spill_path` | `str \| None` | 运维把 stderr 兜底重定向到的文件；启动时导入 | `None` |

### 4.2 QueuedRecord

队列里的一项：已取号、已脱敏，尚未规范化与接链。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `seq` | `Seq` | 出队前分配的审计序号 | 无 |
| `record` | `AuditRecord` | 除 `seq` / `prev_hash` / `hash` 外的记录内容 | 无 |
| `enqueued_at` | `Timestamp` | 入队时间，用于诊断背压时长 | 无 |
| `size_hint` | `int` | 估算的规范行字节数，用于取批 | 无 |

### 4.3 AuditBatch

一次从队列取出、交给 `write_batch` 的连续记录。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `records` | `tuple[QueuedRecord, ...]` | 连续的一段记录，`seq` 严格递增 | `()` |
| `first_seq` | `Seq` | 本批首号，用于兜底文件命名与补写校验 | 无 |
| `last_seq` | `Seq` | 本批末号 | 无 |
| `dequeued_at` | `Timestamp` | 出队时间 | 无 |

### 4.4 BatchResult

`write_batch` 的结果；IO 失败不抛异常，由调用方决定降级；批内 `seq` 不连续等内部逻辑错误抛 `internal`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 是否已 `fsync` 到主卷 | 无 |
| `lines` | `int` | 成功写入的行数 | `0` |
| `bytes` | `int` | 成功写入的字节数 | `0` |
| `spooled` | `bool` | 失败时是否已整批写入兜底文件 | `False` |
| `error` | `str \| None` | 失败原因摘要，只进日志与 `status.json` | `None` |

### 4.5 WriterState

写线程与 `emit`、`flush`、看板共享的内存状态；卷文件的元数据以它为准。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `chain_tail` | `Sha256` | 链尾哈希，下一行的 `prev_hash` | `GENESIS` |
| `last_seq` | `Seq` | 最近一次分配（可能尚未落盘）的序号 | `0` |
| `last_durable_seq` | `Seq` | 最近一次 `fsync` 成功的序号 | `0` |
| `current_path` | `str` | 当前正在写的卷路径 | 无 |
| `current_size` | `int` | 当前卷的字节数 | `0` |
| `committed_offset` | `int` | 当前卷已确认落盘的偏移 | `0` |
| `status` | `str` | `ok` / `degraded` / `fatal` | `"ok"` |
| `degraded_since` | `Timestamp \| None` | 最近一次进入降级的时间 | `None` |
| `last_error` | `str \| None` | 最近一次写盘或补写错误摘要 | `None` |
| `backpressure_since` | `Timestamp \| None` | 队列满并被阻塞的起始时间 | `None` |
| `blocked_producers` | `int` | 正在等空位的生产者数 | `0` |
| `spool_pending` | `int` | 尚未补写的兜底文件数 | `0` |
| `spilled_lines` | `int` | 连兜底文件都写不进、落到 stderr 的行数 | `0` |

### 4.6 FlushBarrier

投进队列的屏障项，`flush` 与关闭流程靠它判断「前面的记录是否都已处理」。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `kind` | `str` | `flush` 或 `close` | `"flush"` |
| `enqueued_at` | `Timestamp` | 投屏障时间 | 无 |
| `event` | `object` | 写线程完成后置位的等待对象 | 无 |
| `result` | `BatchResult \| None` | 屏障之前的最后一批结果 | `None` |

### 4.7 AuditQuery

查询与校验共用的过滤条件；命令行参数映射到这里。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `since` | `Timestamp \| None` | 只保留 `ts >= since` 的行 | `None` |
| `until` | `Timestamp \| None` | 只保留 `ts <= until` 的行 | `None` |
| `task_id` | `TaskId \| None` | 只保留该任务号的行 | `None` |
| `layer` | `str \| None` | 只保留该层的行 | `None` |
| `actor` | `str \| None` | 只保留该发起方的行 | `None` |
| `kind` | `str \| None` | 只保留该事件名的行 | `None` |
| `limit` | `int` | 最多返回多少条，1..50000 | `1000` |
| `format` | `str` | `jsonl` 或 `text` | `"jsonl"` |

### 4.8 AuditPage

`query` 的返回；命令行按原样打印 `lines`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `lines` | `tuple[str, ...]` | 已格式化的输出行 | `()` |
| `scanned` | `int` | 读过的完整行数 | `0` |
| `matched` | `int` | 命中过滤条件的行数 | `0` |
| `bad_lines` | `int` | 无法解析的行数 | `0` |
| `truncated` | `bool` | 是否因 `limit` 截断 | `False` |

### 4.9 Tombstone

删除整卷前写入的凭证；它是独立文件里的一行，不是 `AuditRecord`。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `file` | `str` | 被删除的卷文件名，不含目录 | 无 |
| `first_seq` | `Seq` | 该卷首行序号 | 无 |
| `last_seq` | `Seq` | 该卷末行序号 | 无 |
| `last_hash` | `Sha256` | 该卷末行哈希，后面卷的链头要对上它 | 无 |
| `lines` | `int` | 该卷行数 | 无 |
| `deleted_at` | `Timestamp` | 删除时间 | 无 |
| `reason` | `str` | 删除原因，当前固定 `retention` | `"retention"` |
| `hash` | `Sha256` | 上述字段规范化后的自哈希，防止凭证被改 | 无 |

### 4.10 VerifyReport

`verify` 的返回，命令行据此决定退出码。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 链完整、无缺口、无非规范行 | 无 |
| `volumes` | `int` | 参与校验的卷数 | `0` |
| `lines` | `int` | 完整行数 | `0` |
| `first_seq` | `Seq \| None` | 全链首号 | `None` |
| `last_seq` | `Seq \| None` | 全链末号 | `None` |
| `gaps` | `tuple[str, ...]` | 序号缺口描述，如 `100→105` | `()` |
| `breaks` | `tuple[str, ...]` | 哈希断点描述，含文件名与行号 | `()` |
| `noncanonical` | `int` | 能被解析但不是规范字节的行数 | `0` |
| `missing` | `tuple[str, ...]` | 既不在卷列表也无 `tombstone` 的日期段 | `()` |
| `tail_open` | `bool` | 末行没有换行，可能正在写 | `False` |

### 4.11 ReplayReport

`replay_spool` 的结果。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `ok` | `bool` | 是否全部补写成功 | 无 |
| `files` | `int` | 处理的兜底文件数 | `0` |
| `lines` | `int` | 补写的行数 | `0` |
| `bytes` | `int` | 补写的字节数 | `0` |
| `error` | `str \| None` | 失败原因摘要 | `None` |

### 4.12 AuditStatus

`status.json` 的内容，看板只读它，不读审计内部结构。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `generated_at` | `Timestamp` | 发布时间 | 无 |
| `mode` | `str` | `ok` / `degraded` / `fatal` | `"ok"` |
| `last_ok_at` | `Timestamp \| None` | 最近一次 `mode = ok` 的发布时间：`mode = ok` 时为本次 `generated_at`，否则为 `None`；看板直接映射为 `audit_last_ok_at`，`None` 记 `0` | `None` |
| `backpressure` | `bool` | 是否处于审计背压 | `False` |
| `queue_depth` | `int` | 当前队列深度 | `0` |
| `queue_capacity` | `int` | 队列容量 | `8192` |
| `last_seq` | `Seq` | 已分配的最大序号 | `0` |
| `last_durable_seq` | `Seq` | 已落盘的最大序号 | `0` |
| `chain_tail` | `Sha256` | 链尾哈希 | `GENESIS` |
| `current_file` | `str` | 当前卷文件名 | 无 |
| `spool_files` | `int` | 待补写的兜底文件数 | `0` |
| `spilled_lines` | `int` | 落到 stderr 的行数 | `0` |
| `last_error` | `str \| None` | 最近错误摘要，不含正文 | `None` |
| `retention_days` | `int` | 当前保留天数 | `30` |

## 5. 存储与行为契约

### 5.1 存储形态与生命周期

- **形态**：只追加的 JSON Lines（每行一个 JSON 对象）卷文件，没有索引库、没有 SQLite、没有内存历史表。内存里只有队列、写线程状态与计数器；查询与校验每次扫文件，不依赖 hub 进程。
- **为什么不用数据库**：审计要能脱离 hub 被拷走、grep 与离线校验；追加写 + 哈希链的最小依赖是文件系统。代价是查询要扫卷，所以限制默认返回条数，不做复杂聚合。
- **生命周期**：hub 启动 → `open_state` 建目录、恢复链尾、补写兜底 → 拉写线程 → 运行期 `emit` / `flush` / 轮转 / 清理 → 关闭时先 drain 再停线程。进程退出后文件仍在，下一次启动从末行继续接链。
- **权威性**：已 `fsync` 的行是权威记录；队列里的行在进程崩溃后丢失，但从未对调用方承诺完成，`seq` 可从末行恢复后重新使用（见 5.5）。兜底文件里的行在补写完成前也是权威候选，不能被清理掉。
- **单写者**：一个状态目录只允许一个 hub 写。启动时对 `state/audit/writer.lock` 取 `flock(LOCK_EX | LOCK_NB)`，拿不到返回 `conflict` 并拒绝启动；命令行只读，不拿这把锁。这样避免两个进程交叉追加、把链写坏。

### 5.2 文件与目录布局

| 路径 | 内容 | 权限 |
| --- | --- | --- |
| `state/audit/` | 审计目录 | `0700` |
| `state/audit/audit-YYYYMMDD.jsonl` | 当日主卷，UTC 日期 | `0600` |
| `state/audit/audit-YYYYMMDD-NN.jsonl` | 同一天提前轮转出的第 `NN` 卷，`NN` 从 `02` 起补零 | `0600` |
| `state/audit/spool/` | 写盘失败时的兜底目录 | `0700` |
| `state/audit/spool/spool-<first_seq>-<last_seq>.jsonl` | 一整批未进主卷的规范行，按 `seq` 段命名 | `0600` |
| `state/audit/tombstones.jsonl` | 整卷删除凭证，只追加 | `0600` |
| `state/audit/status.json` | 运行状态；先写 `status.json.tmp` 再 `rename` | `0600` |
| `state/audit/writer.lock` | 单写者锁 | `0600` |

- 所有文件创建时用 `O_CREAT | O_EXCL`（或先建临时文件再 `rename`），显式 `chmod 0600`；不依赖 umask。
- 目录不进仓库；`.gitignore` 忽略 `state/`（若状态目录被指到仓库内，启动时给出警告）。
- 卷文件名只用于人读与保留期判断；**校验与查询的卷顺序按首行 `seq` 排序**，不按文件名排序。时钟回拨造成文件名乱序时，`seq` 仍能给出正确顺序。

### 5.3 卷格式与规范化序列化

每行一个对象，行尾一个 `\n`，UTF-8，不带 BOM。字段沿用 `top_design` 5.27 的 `AuditRecord`，不增删字段；未知顶层字段忽略并在 debug 日志里提示，不写进文件。

规范化序列化规则：

- 对象键按 Unicode 码点升序排序，嵌套对象递归排序；数组保持原顺序；
- 分隔符固定为 `,` 与 `:`，**不加任何空白**；
- 文本不转义非 ASCII（`ensure_ascii=False`），斜杠不转义，控制字符按 JSON 标准转义；
- 数字只用整数，布尔用小写 `true` / `false`，空值用 `null`；不写浮点数（`duration_ms` 是整数）；
- `hash` 字段不参与「被哈希的内容」，其余字段全部参与，包括 `prev_hash` 与 `seq`。

计算与写出的关系：

- 设 `body` 为去掉 `hash` 之后的记录对象，`canonical(body)` 为上述规范字节；
- `hash = "sha256:" + sha256(prev_hash.encode("utf-8") + b"\n" + canonical(body)).hexdigest()`；
- 最终行是 `canonical({**body, "hash": hash})`，再补一个 `\n`；
- `prev_hash` 是上一行的 `hash`；每卷第一行用上一卷末行的 `hash`；整个目录的第一行用 `GENESIS = "sha256:" + "0" * 64`；
- `ts` 必须是 `YYYY-MM-DDTHH:MM:SS.mmmZ` 形式；`duration_ms` 必须是非负整数；`seq` 必须是正整数。

单行预算：

- 一整行（不含换行）不超过 8 KiB。`args` 超限时按 `shrink_args` 收缩，**不拒绝整条记录**；
- 收缩顺序：① 长度超过 256 B 的普通字符串值换成 `{"sha256": "...", "bytes": n}`；② 受保护的键（`path`、`paths`、`command`、`cwd`、`method`）保留原值到 2 KiB，超过则留 `{"sha256", "bytes", "head": 前 200 字符}`；③ 仍超限时按排序保留前 64 个键，加 `"_dropped": n`；④ 仍超限时 `args` 整体换成 `{"_sha256": ..., "_bytes": ..., "_keys": [...]}`，即「只留哈希与键名」；
- 一旦收缩，`args` 里加 `"_truncated": true`，`status.json` 不因此标红；**这是契约内的降级，不是静默丢事件**，因为键名、哈希与行本身都还在。

### 5.4 哈希链与完整性校验

链的形状：

| 检测目标 | 机制 | `verify` 的报法 |
| --- | --- | --- |
| 删掉中间一行 | 后一行的 `seq` 跳号，且 `prev_hash` 对不上被删行之后的 `hash` | `gaps` + `breaks` |
| 改一个字节 | 重算 `hash` 与原 `hash` 不同 | `breaks` |
| 调换两行 | 两行的 `hash` 与 `prev_hash` 同时错位 | `breaks` |
| 插入一行 | 插入行的 `hash` 与后一行 `prev_hash` 对不上 | `breaks` |
| 删掉整卷 | 后一卷首行的 `prev_hash` 找不到前驱；有 `tombstone` 时用凭证接链，无凭证才是缺失 | `missing`（仅无凭证时）；有凭证不报缺失 |
| 改了空白或键序 | 该行字节不等于规范化重排后的字节 | `noncanonical` |
| 改了 `tombstone` | `tombstone` 自哈希不匹配 | `breaks`（凭证级） |

`verify` 的顺序：

1. 由 `scan_volumes` 列出卷，按首行 `seq` 升序；读 `tombstones.jsonl`，建立「已删除卷 → 末哈希」表；
2. 第一行要求 `prev_hash` 等于 `GENESIS`，或等于某个 `tombstone.last_hash`（该卷正是被删卷的下一卷）；
3. 逐行解析、重排成规范字节并与原始字节比较（不一致只计数，不中断）；重算 `hash` 与 `prev_hash`；
4. 检查 `seq` 连续：同一卷内后一行 = 前一行 + 1；跨卷时后一卷首号 = 前一卷末号 + 1；对被删除的卷，用 `tombstone.first_seq` / `last_seq` 补上区间；
5. 末行没有换行时只置 `tail_open = true`，不判损坏——hub 正在写是正常情况；
6. 退出码：`0` 完整；`1` 有 `gaps` / `breaks` / `noncanonical`；`2` 目录不存在或读不了。

`verify` 只报告，不修复、不重写、不删除。需要「修复」时由运维从备份恢复整卷，或接受缺口并在报告里留档。`tombstone` 的自哈希也按 5.3 的规范化规则计算：覆盖除 `hash` 外的字段，算法与行哈希相同（`sha256:<hex>`）。

启动时的尾部检查（只查末卷，见 5.9）：

- 末行没有换行或 JSON 不完整 → 视为崩溃时的半行，`ftruncate` 到最后一个完整行末，记应用日志；
- 末行完整但 `hash` 对不上、或 `seq` 不是前一行 + 1 → **不是半行**，拒绝继续追加并拒绝启动，提示用备份恢复或找维护者（P1 才提供 `audit verify`）。理由：这更像删改或错写，静默截断会销毁证据。

### 5.5 `seq` 分配与缺口

- `seq` 是审计流自己的序号，与任务账本的 `task_events.seq`、事件游标、消息序号**没有任何关系**；不要拿两边的号互相推算。
- 分配在 `emit` 的链锁内完成：读 `writer_state.last_seq`，加一，写回，再把 `QueuedRecord` 入队；取号与入队在同一临界区，队列满时阻塞也不释放链锁。因此入队顺序 = `seq` 顺序 = 将来的落盘顺序。脱敏与收缩在锁外完成，先做完的线程先取号；并发 `emit` 的先后由链锁决定，而不是调用瞬间。
- 启动时 `last_seq` 取三者最大值：主卷末行的 `seq`、兜底文件里最大的 `seq`、`tombstone` 里被删卷的 `last_seq`（通常更小，只作兜底）。然后从「最大值 + 1」继续分配。
- 崩溃会丢掉队列里的行：这些 `seq` 从未落盘、也未进兜底，重启后从末行恢复会被重新分配。这是允许的——调用方从未收到「已完成」的确认；**一旦某行进了主卷或兜底文件，它的 `seq` 就不再回收**。
- `flush` 与关闭流程投屏障时也取同一把链锁，保证屏障排在「已经取号」的记录之后；否则屏障可能插到某条低号记录前面，破坏落盘顺序。
- 正常运行时 `seq` 严格连续；出现缺口只有三种可能：执行了删改、卷被外部删除且没有 `tombstone`、写盘与补写顺序被打乱（属于实现 bug）。`verify` 负责把缺口与断点分开报出来。
- `seq` 不写进 MCP 返回值，也不作为查询游标对外暴露；CLI 的 `--task` / `--since` 才是查询条件。

### 5.6 轮转与保留

**轮转**：

- 每批写完后检查：若当前卷剩余空间不足一个满批（`batch_max_bytes`，默认 1 MiB），就关闭旧卷、开新卷，让下一批从新卷开始。因此单卷不会超过 `volume_max_bytes`（默认 64 MiB），一批也不会跨卷拆行。
- 新卷名：当天还没有卷时用 `audit-YYYYMMDD.jsonl`；当天已有主卷且再次轮转时用 `audit-YYYYMMDD-02.jsonl`、`-03`……日期取轮转时的 UTC 日期。
- 新卷首行仍按「上一卷末行 `hash`」接链；因此轮转不需要特殊头行，也不需要改写旧卷。
- 轮转发生在写线程里，与查询无锁冲突：查询读到旧卷就继续读，读到新卷就按首行 `seq` 排序。

**保留**：

- 默认保留 30 天，配置项 `audit.retention_days`；启动时与写线程空闲时各跑一次 `cleanup_expired`。
- 只删除**整卷**，不删单行；不删当前正在写的卷；最早一卷被删后，下一卷的链头由 `tombstone.last_hash` 接上。
- 删除顺序：① 选文件名的日期与文件 mtime 都早于 `now - retention_days` 的卷；② 若兜底文件非空，推迟本轮清理（补写可能还要用旧卷做链头校验）；③ 写一条 `Tombstone` 到 `tombstones.jsonl` 并 `fsync` 该文件与目录；④ `unlink` 卷；⑤ 再 `fsync` 目录。第 ③ 步失败就不删，宁可留着。
- `tombstone` 是删除的**唯一凭证**：它让 `verify` 知道「这里本来有一卷，末哈希是多少」，从而把「按保留期删除」与「被人偷删」区分开。
- 保留期只影响卷，不影响 `tombstones.jsonl` 与 `status.json`；`tombstones.jsonl` 只追加，体量按删除次数增长（每天至多几条），暂不清理（见 13.2）。

### 5.7 脱敏、全文与配额

**字段级脱敏**（在 `args` 上递归执行，键名保留）：

| 规则 | 判定 | 处理 |
| --- | --- | --- |
| 敏感键名 | 键名小写后含 `password` / `passwd` / `pwd` / `secret` / `token` / `authorization` / `cookie` / `credential` / `api_key` / `apikey` / `private_key` / `client_secret` / `access_key` | 值替换为 `<redacted>`，键名原样保留 |
| 嵌套结构 | 字典与列表递归处理 | 只替换命中的值，不改结构 |
| 非字符串值 | 命中敏感键但值是数字、布尔、对象 | 同样整体替换为 `<redacted>`，避免「数字令牌」漏网 |

**文本正则脱敏**（对 `command`、`summary`、错误信息等自由文本执行）：

| 模式 | 例子 | 替换 |
| --- | --- | --- |
| `(?i)(token\|secret\|password\|passwd\|api[_-]?key\|access[_-]?token\|refresh[_-]?token)\s*[=:]\s*\S+` | `TOKEN=abc123` | `TOKEN=<redacted>` |
| `(?i)bearer\s+[A-Za-z0-9._~+/=-]+` | `Bearer eyJ...` | `Bearer <redacted>` |
| `(?i)(https?://)[^/\s:@]+:[^/\s@]+@` | `https://user:pass@host` | `https://<redacted>@host` |
| `ghp_[A-Za-z0-9]{20,}`、`sk-[A-Za-z0-9]{16,}`、`AKIA[0-9A-Z]{16}` | GitHub / OpenAI / AWS 令牌 | `<redacted>` |
| `(?i)(--password\|--token)(\s+\|=)\S+` | `--password hunter2` | `--password <redacted>` |

**正文与全文权限**：

- 默认 `payload = "hash"`：`prompt`、`text`、`body`、`content` 四类键的值替换为 `{"sha256": "...", "bytes": n}`，保留长度与摘要，不存正文；`summary`、`command`、`path`、`diff` 摘要保留明文（命令仍过上面的正则）。
- 配置 `audit.payload = "full"` 时，上述四类键保留全文，但**仍先过字段级与正则脱敏**；只有人能改这个配置，Agent 不能通过任何工具打开它，也没有 MCP 开关。
- 全文模式不改文件权限（始终 `0600`），也不改单行 8 KiB 预算；放不下的正文按 5.3 收缩为哈希。全文模式只影响「存不存正文」，不影响「链怎么算」。
- `args_hash` 按**脱敏后、收缩前**的 `args` 规范化计算；不用原始值算，避免把低熵密钥的摘要写进日志。代价是「只差一个密钥」的两次调用看起来相同，这是有意的取舍（见 13.1）。
- 路径、命令、`diff` 摘要一律保留：审计要靠它们定位问题；只有命令里内联的凭据被正则打码。

**配额**：

| 字段 | 上限 | 超限行为 |
| --- | --- | --- |
| 单行（不含换行） | 8 KiB | `shrink_args` 收缩，不拒绝记录 |
| `kind` | 64 B | `invalid_argument` |
| `actor` / `target` | 128 B | `invalid_argument` |
| `method` | 128 B | `invalid_argument` |
| `trace_id` | 128 B，且匹配 `^[A-Za-z0-9._:-]+$` | `invalid_argument` |
| `args` 键数 | 64（收缩后） | 收缩并计 `_dropped` |
| `task_id` | 正整数或空 | `invalid_argument` |
| `duration_ms` | 0..86400000 | `invalid_argument` |
| `schema_version` | 必须为 `1` | `invalid_argument` |

### 5.8 错误映射

审计只返回 `top_design` 第 8 节已定义的错误码，不自造错误码；更细的原因写应用日志与 `status.json.last_error`。`emit` / `flush` 以 `AuditError`（`HubError` 子类，携带 `ErrorEnvelope`）抛出，CLI 把错误码映射成退出码。

| 错误码 | 触发点 | 调用方该怎么做 |
| --- | --- | --- |
| `invalid_argument` | 记录缺必填字段、`layer` 不在枚举、`direction` 非法、时间格式错、配额超限、CLI 日期或 `limit` 非法 | 修调用方代码或参数；不要用同参数循环重试 |
| `not_found` | CLI 的审计目录或指定卷不存在 | 确认状态目录与 `--dir`，或确认 hub 是否从未启动过 |
| `conflict` | 同一目录已有活跃写者（`writer.lock` 被占） | 停掉旧 hub 或换目录；不要两个 hub 共写 |
| `unavailable` | 磁盘 IO 失败、目录不可写、`flush` 超时、正在关闭、主卷与兜底都写不进、启动时链校验失败 | 看 `status.json` 与日志；修 IO 后等补写；链损坏时从备份恢复 |
| `denied` | CLI 无权读审计目录（`EACCES`） | 用有权限的账号或修文件权限 |
| `internal` | 未预期异常 | 带 `seq` 或文件名报给维护者 |

审计没有 `timeout`：`flush` 等屏障超时归到 `unavailable` 并带 `details.reason = "flush_timeout"`，因为它不是长轮询。

### 5.9 启动、重启与关闭

**启动顺序**：

1. 解析 `[audit]` 配置并校验（容量为正、批大小为正、保留期非负、`payload` 只能是 `hash` / `full`）；
2. 建 `state/audit/` 与 `spool/`（`0700`），对 `writer.lock` 取非阻塞排他锁；拿不到返回 `conflict`；
3. 读 `tombstones.jsonl`，校验每条的自哈希；损坏则拒绝启动；
4. 找末卷：按 mtime 选最新一卷（0 字节的新卷也算当前卷）；若它为空，回退到上一卷取末行；读其尾部最后 64 KiB，定位最后两个完整行；
5. 尾部修复：末行没有换行或 JSON 不完整 → `ftruncate` 到最后完整行末并 `fsync`；末行完整但哈希或 `seq` 不连续 → 拒绝启动（见 5.4）；
6. 恢复 `chain_tail`、`last_seq`、`last_durable_seq`；再扫描兜底目录与 `spill_path`（若配置），取最大 `seq` 校正 `last_seq`；
7. 若兜底非空，先 `replay_spool` 补写；补写失败则进入 `degraded`，仍然拉起写线程——新记录会继续进兜底，只有兜底也不可写时队列才会堆满并出现背压；
8. 拉起写线程，按当前 `writer_state` 发布一次 `status.json`：`mode = ok` 时 `last_ok_at = generated_at`，补写失败进入的 `degraded` 则 `last_ok_at = null`；随后进入就绪。

**重启语义**：

- 队列里的记录丢失（从未承诺完成）；兜底文件里的记录保留，启动时优先补写；
- `seq` 从末行（含兜底）恢复后继续，不回收已进主卷或兜底的号；兜底文件也按整行校验：末尾半行丢弃，文件内 `seq` 不连续或首行 `prev_hash` 对不上时保留文件并报 `unavailable`，不自动删；
- 不做全量 `verify`（大目录会很慢）；只查末卷尾部。全量校验由 P1 的 `audit verify` 提供。

**关闭顺序**：

1. 置 `closing = true`，拒绝新的 `emit`（抛出 `unavailable`），唤醒所有等队列空位的生产者；
2. 投一个 `kind = "close"` 的屏障，等写线程把屏障之前的记录全部处理完；
3. 最后一批 `write_batch` + `fsync`；若失败，整批进兜底并 `fsync`；
4. 尝试一次 `replay_spool`；失败则保留兜底文件，留给下次启动；
5. 发布最终 `status.json`（`mode` 保持 `degraded` 如果仍有兜底；`mode` 不是 `ok` 时 `last_ok_at = null`，`ok` 时取本次 `generated_at`）；
6. 关闭卷与兜底文件句柄，释放 `writer.lock`，`join` 写线程（总时长受 `close_timeout_ms` 限制）；
7. 超时未退出时不再等待，文件系统状态仍可被下次启动的尾部检查接住；进程退出前不 `unlink` 任何卷。

关闭流程本身不写审计（见 10）；它只在应用日志里记一行「audit closed: seq=…, spooled=…」。

### 5.10 时间与顺序

- `ts` 是**生产者给出的事件时间**，不是落盘时间；审计只校验格式与范围，不按 `ts` 重排。链的顺序由 `seq` 决定，`ts` 可以因时钟回拨而倒退。
- `duration_ms` 是生产者测得的耗时，审计只校验非负；跨进程比较耗时时以它为准，不与 `ts` 差值互相校验。
- 查询过滤按 `ts`，保留期按文件日期与 mtime；两者口径不同：一条晚到的事件仍可能写进「今天」的卷，但 `ts` 是昨天。CLI 默认保持文件顺序（即 `seq` 顺序）；要严格时间线，用外部工具按 `ts` 列排序。
- 同一毫秒内允许多行；`seq` 保证先后。`verify` 不检查 `ts` 单调。

## 6. 身份与权限

### 6.1 允许的调用方

| 调用方 | 可调接口 | 身份来源 | 说明 |
| --- | --- | --- | --- |
| MCP 工具面 | `emit` | 连接绑定的 `agent_id` 写入 `record.actor` | 每次 `tools/call` 一条；失败也由工具面自己记，不由账本补写 |
| ACP 客户端 | `emit` | 会话绑定的 Agent 名 | 协议帧、权限决策、elicitation |
| 任务调度器 | `emit` | 调度器自身 | 建任务、占用、下发、超时、重排 |
| 进程管理 | `emit` | 进程管理自身 | 拉起、退出、重启；只记环境变量键名 |
| 事件入口 | `emit` | 外部来源名 | 接收、归一化、落库、唤醒 |
| 任务账本、注册表 | `emit` | 各自 `meta.actor` | 状态迁移成功后的摘要 |
| 测试 | `emit`、`flush`、`last_hash`、`query`、`verify` | 测试进程 | 直接调函数，用临时目录 |
| 命令行 / 运维 | `query`、`verify` | 本机 OS 用户 | 只读；不进入 hub 进程 |
| 写线程 | `last_hash`、`write_batch`、`replay_spool`、`rotate_if_needed`、`cleanup_expired`、`publish_status` | 进程内固定线程 | 唯一能写文件的一方 |

- **`record.actor` 不可信**：它只是被记录的内容，审计不拿它做授权。真正的边界是「只有 hub 进程内的固定部件能调 `emit`」与「只有本机有读权限的用户能跑 CLI」。
- **不暴露给 Agent**：没有 MCP 工具、没有 HTTP 接口、没有 socket；Agent 即使知道路径也读不到 `0600` 文件（同一 OS 用户例外，见 13.2）。
- **CLI 不写**：`query` 与 `verify` 以只读方式打开文件，不创建目录、不写 `status.json`、不拿写锁；它们与被审计的 hub 可以同时运行。
- **看板只读摘要**：看板读 `status.json` 与当前卷尾部若干行，不读 `spool/`、不读 `tombstones.jsonl`、不重建链。

### 6.2 线程与调用纪律

- **`emit`**：可从事件循环线程、进程管理线程、测试线程调用；内部用一把链锁保护 `seq` 与入队。队列满时**阻塞**，直到有空位或关闭。它不允许在写线程上调用（会死锁）。
- **`flush`**：可从事件循环、测试、关闭流程调用；内部投屏障并等待，最多 `flush_timeout_ms`。不允许在写线程上调用。
- **`last_hash`**：只读内存，取状态锁一瞬间；任何线程可调，写线程最常用。
- **写线程**：单条，串行执行 `drain_loop` → `write_batch` →（空闲时）`rotate_if_needed` / `cleanup_expired` / `replay_spool` / `publish_status`；它不再回调 `emit`，避免递归。
- **阻塞边界**：`emit` 阻塞时不得持有任务账本的写事务锁或其他部件的锁——跨文档已约定「提交后再写审计」，账本在 `COMMIT` 之后才调 `emit`。否则队列背压会把数据库事务拖住。
- **重入**：`emit` 不可重入（同一线程递归调用会在队列满时自锁）；`flush` 也不可重入。`last_hash`、`query`、`verify` 可重入。
- **关闭竞态**：`close` 先把 `closing` 置真再投屏障；阻塞中的 `emit` 被唤醒后抛 `unavailable`，不会把记录塞进已关闭的队列。

## 7. 接口规格

约定：本文的 7 个接口里，前 3 个来自 `top_design` 6.8，后 4 个是本文补齐的内部/命令行接口（见 12.2）。审计接口**不带 `meta`**：它不改变业务状态，也不写自己的审计；`trace_id` 已经在 `AuditRecord` 里（见 12.4）。错误以 `AuditError`（携带 `ErrorCode`）抛出，或由返回对象表达。

### 7.1 emit

```python
emit(record: AuditRecord) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `record.ts` | `Timestamp` | 事件时间，ISO 8601 UTC 毫秒 | 无 |
| `record.seq` | `Seq` | 占位，忽略并由本组件覆盖 | 无 |
| `record.schema_version` | `int` | 必须为 `1` | `1` |
| `record.layer` | `str` | `acp` / `mcp` / `sched` / `proc` / `event` / `decision` / `hub` | 无 |
| `record.kind` | `str` | 层内事件名 | 无 |
| `record.actor` / `record.target` | `str` | 发起方与接收方 | 无 |
| `record.task_id` | `TaskId \| None` | 关联任务 | `None` |
| `record.trace_id` | `TraceId \| None` | 追踪号 | `None` |
| `record.direction` | `str` | `in` / `out` / `internal` | 无 |
| `record.method` | `str \| None` | 协议方法或工具名 | `None` |
| `record.args_hash` | `Sha256 \| None` | 占位；由本组件按脱敏后参数重算 | `None` |
| `record.args` | `dict \| None` | 参数，未脱敏 | `None` |
| `record.result` | `str` | `ok` / `denied` / `timeout` / `error:<code>` | 无 |
| `record.duration_ms` | `int \| None` | 处理耗时 | `None` |
| `record.prev_hash` / `record.hash` | `Sha256` | 占位，忽略并由本组件覆盖 | 无 |

- 返回：`None`。返回只表示**已入队**，不表示已落盘；需要落盘保证时调用 `flush`（见 8.1）。
- 错误：`invalid_argument`（字段缺失、枚举非法、时间格式错、配额超限）、`unavailable`（正在关闭）。
- 幂等：**不幂等**。同一内容重复 `emit` 会得到两行、两个 `seq`；需要去重时由生产者按 `(trace_id, method, kind)` 自己判断，审计不猜。
- 备注：`validate_record` 不因 `args` 超过单行预算而拒绝整条记录，`shrink_args` 会把它压进预算；只有 `kind` / `actor` / `target` / `method` 这类不可收缩字段超限才返回 `invalid_argument`。`seq`、`prev_hash`、`hash`、`args_hash` 四个字段由审计覆盖；调用方即使填了也不生效，debug 日志会提示。`args` 原样传入，脱敏在 `emit` 内完成，调用方不需要先打码；但 `actor` / `target` / `method` / `kind` 不参与脱敏，调用方有责任不把密钥放进这些字段。

### 7.2 flush

```python
flush() -> Ack
```

- 参数：无。
- 返回：`Ack(ok = true)` 表示屏障之前的记录都已 `fsync` 到主卷（或已进入兜底文件且兜底 `fsync` 成功）；`ok = false` 时 `error.code` 为 `unavailable`，`details.reason` 为 `flush_timeout` 或 `write_failed`。
- 错误：`unavailable`（写盘持续失败、已关闭、等待超时）。
- 幂等：**是**。重复调用只会多投一个屏障，不改变已有数据。
- 备注：`flush` 不排空屏障之后的记录；它只保证「调用瞬间之前入队的行」已完成。测试断言、关闭流程、备份前必须调用（见 13.1）。写线程上调用会自锁，属于实现错误。

### 7.3 last_hash

```python
last_hash() -> Sha256
```

- 参数：无。
- 返回：当前链尾哈希，即下一行要写进 `prev_hash` 的值；目录为空时返回 `GENESIS`。
- 错误：无；关闭后仍返回最后已知值。
- 幂等：天然幂等，只读。
- 备注：它返回的是**逻辑链尾**，可能已经在兜底文件里、尚未回到主卷；不要拿它判断「最后一行是否已落盘」，那要看 `status.json.last_durable_seq`（见 4.12）。写线程用它给每批首行接链（见 8.4）；测试用它断言链是否前进。

### 7.4 write_batch

```python
write_batch(batch: AuditBatch) -> BatchResult
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `batch.records` | `tuple[QueuedRecord, ...]` | 连续、`seq` 递增的一批 | 无 |
| `batch.first_seq` / `batch.last_seq` | `Seq` | 本批首末号 | 无 |

- 返回：`BatchResult`；`ok = true` 表示整批已 `fsync` 到主卷；`ok = false` 且 `spooled = true` 表示整批已写入兜底并 `fsync`。
- 错误：不抛异常；IO 失败体现在 `BatchResult.error`。内部逻辑错误（批内 `seq` 不连续）抛 `internal`。
- 幂等：**不幂等**。同一批重复调用会重复追加；调用方必须保证每批只调一次，补写走 `replay_spool`。
- 备注：只有写线程能调。它先确认当前卷偏移，再逐行 `normalize` + 接链、整批 `append`、一次 `fsync`；失败时先 `ftruncate` 回 `committed_offset` 再重试一次，仍失败才整批转兜底（见 8.6）。轮转在 `fsync` 之后、返回之前进行，保证一批不跨卷。

### 7.5 replay_spool

```python
replay_spool(limit_files: int = 8, spill_path: str | None = None) -> ReplayReport
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `limit_files` | `int` | 本轮最多补写几个兜底文件 | `8` |
| `spill_path` | `str \| None` | 运维重定向的 stderr 文件，行首带 `AUDIT-SPILL ` | `None` |

- 返回：`ReplayReport`；`ok = true` 表示本轮处理的文件都已追加并 `fsync`，且已删除。
- 错误：不抛异常；失败原因在 `error`。启动时失败把 `status` 置 `degraded`，不阻止 hub 服务。
- 幂等：**按文件幂等**。补写成功后删除兜底文件；重复调用处理剩余文件，不会重复追加已删除的。
- 备注：`spool/` 下的文件按文件名里的首号升序处理；`spill_path` 里的行先剥掉 `AUDIT-SPILL ` 前缀，再按 `seq` 与 spool 文件合并。每个文件的首行 `prev_hash` 必须等于当前 `chain_tail`，不匹配就停止并报 `unavailable`（说明链被外部改过）。只有写线程能调；启动阶段由 `open_state` 调。

### 7.6 query

```python
query(filter: AuditQuery) -> AuditPage
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `filter.since` / `filter.until` | `Timestamp \| None` | 时间范围，含端点 | `None` |
| `filter.task_id` | `TaskId \| None` | 只看该任务 | `None` |
| `filter.layer` | `str \| None` | 只看该层 | `None` |
| `filter.actor` | `str \| None` | 只看该发起方 | `None` |
| `filter.kind` | `str \| None` | 只看该事件名 | `None` |
| `filter.limit` | `int` | 最多返回条数，1..50000 | `1000` |
| `filter.format` | `str` | `jsonl` 或 `text` | `"jsonl"` |

- 返回：`AuditPage`，按 `seq` 顺序输出；`truncated = true` 表示还有命中行没输出。
- 错误：`invalid_argument`（日期无法解析、`layer` 不在枚举、`limit` 越界）、`not_found`（目录或卷不存在）、`denied`（无权读）、`unavailable`（IO 失败）。
- 幂等：天然幂等，只读。
- 备注：默认输出 JSONL（原样行），`--format text` 输出一行人读的摘要。末行没有换行时按「正在写」忽略；解析失败的行计数并在 stderr 警告，退出码为 `1`。不提供 `--follow`：审计不是实时流，需要实时看就看 `status.json` 与看板。

### 7.7 verify

```python
verify(filter: AuditQuery) -> VerifyReport
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `filter.since` / `filter.until` | `Timestamp \| None` | 只限制报告范围，链仍从头对齐 | `None` |

- 返回：`VerifyReport`；命令行按 `ok` 决定退出码（0 / 1 / 2）。
- 错误：`invalid_argument`、`not_found`、`denied`、`unavailable`。
- 幂等：天然幂等，只读。
- 备注：`verify` 忽略 `filter.limit`，总是读完链上的全部行——校验不能因为截断而给出「看似完整」的结论。`verify` 与 `query` 分开：`query` 只过滤、不判完整性，速度快；`verify` 走完整链路校验，慢但能发现删改。两者共用 `scan_volumes` 的卷排序，不共用过滤逻辑。hub 运行时末行可能正在写，`tail_open = true` 不算失败；要严格校验先停 hub 或先 `flush`。

## 8. 调用时序

画图与说明的规则：

- 参与者取自第 3 节结构图中的函数、公共流水线与资源；**参与本次调用的元素一个都不能省**，公共的 `validate_record` / `redact` / `shrink_args` / `normalize` / `scan_volumes` / `format_output` / `publish_status` 按实际出现画成独立参与者。
- 每张图先写「过程 / 调用方 / 输入 / 输出」，再给有序步骤；编号与图中 `autonumber` 一一对应，`Note` 不占编号。
- 每一步写清：① 输入来自前面哪一步的产出；② 对输入做了什么；③ 产出什么。第 1 步先把调用方与请求定义清楚。
- 图只画主路径；`emit` 的队列满分支与 `write_batch` 的失败分支各用 `alt` 表达，其余非法参数、越权、损坏卷等分支写在 5.8、7 与 9 的流程里。

### 8.1 emit

过程：一次记录投递，含队列满时的背压分支；调用方：任一生产者部件；输入：`AuditRecord`；输出：入队完成（`None`）。

```mermaid
sequenceDiagram
    autonumber
    participant SRC as 生产者部件
    participant EMIT as emit
    participant VAL as validate_record
    participant RED as redact
    participant SHRINK as shrink_args
    participant NEXT as next_seq
    participant Q as audit_queue
    participant WS as writer_state

    SRC->>EMIT: emit(record)
    EMIT->>VAL: validate_record(record)
    VAL-->>EMIT: 通过或 invalid_argument
    EMIT->>RED: redact(args)
    RED-->>EMIT: 脱敏后的 args
    EMIT->>SHRINK: shrink_args(args, 8 KiB 预算)
    SHRINK-->>EMIT: 受预算约束的 args
    EMIT->>NEXT: next_seq()
    NEXT-->>EMIT: seq
    EMIT->>Q: put(QueuedRecord)
    alt 队列未满
        Q-->>EMIT: 入队成功
        EMIT-->>SRC: 返回 None
    else 队列已满
        Q-->>EMIT: 队列已满
        EMIT->>WS: 置 backpressure_since
        EMIT->>Q: 阻塞等待空位
        Q-->>EMIT: 入队成功
        EMIT->>WS: 清 backpressure_since
        EMIT-->>SRC: 返回 None
    end
```

1. 生产者（MCP 工具面、ACP 客户端、调度器、进程管理、事件入口、账本或注册表）把一条 `AuditRecord` 交给 `emit`；`record` 里的 `seq` / `prev_hash` / `hash` / `args_hash` 只是占位，后续会被覆盖。
2. `emit` 调 `validate_record(record)`，输入第 1 步的完整记录，校验必填字段、`layer` / `direction` / `result` 形态、时间格式、`schema_version` 与配额。
3. `validate_record` 返回「通过」或带 `invalid_argument` 的错误；不通过时 `emit` 立即抛错，不取号、不入队。
4. `emit` 调 `redact(args)`，输入第 1 步记录里的参数对象，递归替换敏感键值与文本中的内联凭据。
5. `redact` 返回脱敏后的 `args` 副本，键名与命令形态保留。
6. `emit` 先按第 5 步的副本算 `args_hash`（脱敏后、收缩前），再调 `shrink_args` 把 `args` 压进单行 8 KiB 的预算。
7. `shrink_args` 返回可能带 `_truncated` / `_dropped` 的收缩版 `args`，键名与受保护字段的定位信息保留。
8. `emit` 调 `next_seq()` 取号；输入是当前链锁内的 `writer_state.last_seq`，输出新的 `seq`。
9. `next_seq` 返回加一后的 `seq`，并在内存里写回 `last_seq`。
10. `emit` 把 `QueuedRecord(seq, record, enqueued_at, size_hint)` 放进 `audit_queue`；这是唯一可能阻塞的一步。
11. 若队列未满，`audit_queue` 直接接受并返回「入队成功」。
12. `emit` 把 `None` 返回给生产者；此时记录只在内存，尚未落盘。
13. 若队列已满，`audit_queue` 返回「无空位」，`emit` 进入背压分支。
14. `emit` 在 `writer_state` 上置 `backpressure_since`（若尚未置）并把 `blocked_producers` 加一，供写线程发布到 `status.json`。
15. `emit` 再次向 `audit_queue` 投递并在条件变量上阻塞；它不超时、不丢弃，直到有空位或 hub 进入关闭。
16. 队列出现空位后接受这条记录，返回「入队成功」。
17. `emit` 清 `backpressure_since`、把 `blocked_producers` 减一，恢复到正常状态。
18. `emit` 把 `None` 返回给生产者；整段背压过程中生产者的线程被阻塞，业务侧感受到的是延迟而不是丢事件。

### 8.2 flush

过程：一次强制落盘；调用方：测试、关闭流程或备份脚本；输入：无；输出：`Ack`，表示屏障之前的记录已完成。`write_batch` 内部的规范化、追加与轮转见 8.4，本图不重复展开。

```mermaid
sequenceDiagram
    autonumber
    participant OPS as 测试 / 关闭流程 / 备份
    participant FLUSH as flush
    participant Q as audit_queue
    participant DRAIN as drain_loop
    participant WB as write_batch

    OPS->>FLUSH: flush()
    FLUSH->>Q: put(FlushBarrier)
    Q-->>FLUSH: 已入队
    FLUSH->>DRAIN: wake()
    DRAIN->>Q: take_until(barrier)
    Q-->>DRAIN: QueuedRecord[] 与 barrier
    DRAIN->>WB: write_batch(batch)
    WB-->>DRAIN: BatchResult(durable)
    DRAIN->>FLUSH: barrier.set(ok)
    FLUSH-->>OPS: Ack(ok)
    alt flush_timeout_ms 内未完成
        FLUSH-->>OPS: Ack(unavailable, reason=flush_timeout)
    end
```

1. 测试、关闭流程或备份脚本调 `flush()`；调用前它们已经把自己的记录投递完。
2. `flush` 把 `FlushBarrier(kind = "flush", event, enqueued_at)` 放进 `audit_queue`，位置在所有已入队记录之后。
3. `audit_queue` 接受屏障并返回「已入队」。
4. `flush` 唤醒 `drain_loop`，防止写线程正在 `flush_interval_ms` 的等待中空转。
5. `drain_loop` 从队列取到屏障为止的记录，连同屏障一起取出。
6. `audit_queue` 返回本批 `QueuedRecord[]` 与屏障对象。
7. `drain_loop` 把屏障之前的记录按正常批大小交给 `write_batch`，必要时多次调用直到处理到屏障；屏障之前没有记录时直接置屏障，不调 `write_batch`。图中只画一次。
8. `write_batch` 返回 `BatchResult(ok = true, durable)`，表示这批已 `fsync`；失败时先走 8.6 的兜底，屏障仍会被置位并带上失败结果。
9. `drain_loop` 调 `barrier.set(ok)`，唤醒等待者。
10. `flush` 读到结果，把 `Ack(ok)` 返回给调用方。
11. 若 `flush_timeout_ms` 内屏障仍未置位，`flush` 不再等，返回 `Ack(ok = false, error = unavailable, details.reason = "flush_timeout")`；记录仍在队列或兜底里，不会被丢掉。

### 8.3 last_hash

过程：一次链尾读取；调用方：写线程（测试与诊断也可调）；输入：无；输出：链尾 `Sha256`。

```mermaid
sequenceDiagram
    autonumber
    participant WB as write_batch
    participant LH as last_hash
    participant WS as writer_state

    WB->>LH: last_hash()
    LH->>WS: 读 chain_tail
    WS-->>LH: Sha256
    LH-->>WB: Sha256
    WB->>WB: 作为下一行 prev_hash（见 8.4）
```

1. `write_batch` 在为一批记录接链前调 `last_hash()`，输入是当前批的首行上下文。
2. `last_hash` 从 `writer_state` 读 `chain_tail`，不加写锁，只取一次状态锁。
3. `writer_state` 返回当前的 `Sha256`；目录为空时是 `GENESIS`。
4. `last_hash` 把这个值原样返回给 `write_batch`。
5. `write_batch` 用它作为本批第一行的 `prev_hash`，后续行用上一行刚算出的 `hash`；这一步在 8.4 的 `normalize` 里展开。

### 8.4 write_batch

过程：一次批量写盘与按需轮转；调用方：`drain_loop`；输入：`AuditBatch`；输出：`BatchResult` 与更新后的链尾。

```mermaid
sequenceDiagram
    autonumber
    participant DRAIN as drain_loop
    participant WB as write_batch
    participant WS as writer_state
    participant LH as last_hash
    participant NORM as normalize
    participant VOL as 卷文件
    participant ROT as rotate_if_needed
    participant PUB as publish_status
    participant STAT as status.json

    DRAIN->>WB: write_batch(batch)
    WB->>WS: 读 committed_offset 与 current_size
    WS-->>WB: WriterState
    WB->>LH: last_hash()
    LH-->>WB: prev_hash
    WB->>NORM: normalize(record, seq, prev_hash) 逐行
    NORM-->>WB: 规范行与 hash
    WB->>VOL: append(整批字节)
    VOL-->>WB: 写入字节数
    WB->>VOL: flush 与 fsync
    VOL-->>WB: 落盘成功
    WB->>WS: 更新 committed_offset、chain_tail、last_durable_seq
    WB->>ROT: rotate_if_needed(size)
    ROT->>VOL: fsync 与 close（将超 64 MiB 时）
    VOL-->>ROT: 已关闭
    ROT->>VOL: 打开新卷（0600）
    VOL-->>ROT: 新卷句柄
    ROT-->>WB: 轮转结果
    WB->>WS: 更新 current_path 与 current_size
    WB->>PUB: publish_status()
    PUB->>STAT: 原子写 status.json
    STAT-->>PUB: 已替换
    PUB-->>WB: 已发布
    WB-->>DRAIN: BatchResult(ok)
```

1. `drain_loop` 把一批连续记录交给 `write_batch(batch)`；批的边界由 `batch_max_lines`、`batch_max_bytes` 或 `flush_interval_ms` 决定。
2. `write_batch` 从 `writer_state` 读 `committed_offset` 与 `current_size`，确定当前卷还能写多少。
3. `writer_state` 返回这两个值和当前卷路径。
4. `write_batch` 调 `last_hash()`，取本批第一行的 `prev_hash`。
5. `last_hash` 返回链尾哈希（可能来自主卷，也可能来自上一批兜底）。
6. `write_batch` 对每行调 `normalize(record, seq, prev_hash)`，输入是记录、序号与前一行的哈希；第一行用第 5 步的值，之后用上一行的 `hash`。
7. `normalize` 按键排序、无空白、UTF-8 序列化，按 5.3 的公式算 `hash`，返回规范行字节与 `hash`。
8. `write_batch` 把整批规范行（每行带 `\n`）一次追加到当前主卷。
9. 卷文件返回实际写入的字节数。
10. `write_batch` 对卷文件 `flush` 并 `fsync`；一次批提交只做一次 `fsync`。
11. 卷文件返回落盘成功（或 `OSError`，走 8.6）。
12. `write_batch` 更新 `writer_state`：`committed_offset` 前移、`chain_tail` 变为本批末行哈希、`last_durable_seq` 变为本批末号。
13. `write_batch` 调 `rotate_if_needed(current_size)`，判断是否要提前换卷。
14. 若当前卷剩余空间不足一个满批（1 MiB），`rotate_if_needed` 对旧卷 `fsync` 并关闭，下一批落到新卷。
15. 卷文件确认关闭，链尾已经在第 12 步记下，旧卷不再追加。
16. `rotate_if_needed` 以 `0600` 打开新卷（当天第 `NN` 卷），不写特殊头行。
17. 卷文件返回新卷句柄。
18. `rotate_if_needed` 把新卷路径返回给 `write_batch`（不轮转时返回原路径）。
19. `write_batch` 更新 `writer_state.current_path` 与 `current_size`。
20. `write_batch` 调 `publish_status()`，把新的链尾、序号与状态发布出去；成功路径 `mode = ok`，同时把 `last_ok_at` 置为本次 `generated_at`。
21. `publish_status` 先写 `status.json.tmp`，再 `rename` 成 `status.json`。
22. `status.json` 返回替换成功。
23. `publish_status` 返回「已发布」。
24. `write_batch` 把 `BatchResult(ok = true, lines, bytes)` 返回给 `drain_loop`；本轮结束。

### 8.5 query

过程：一次只读查询；调用方：命令行；输入：`AuditQuery`；输出：格式化行与统计。

```mermaid
sequenceDiagram
    autonumber
    participant CLI as CLI
    participant QUERY as query
    participant SCAN as scan_volumes
    participant VOL as 卷文件
    participant FMT as format_output

    CLI->>QUERY: query(AuditQuery)
    QUERY->>QUERY: 校验日期、layer 与 limit
    QUERY->>SCAN: scan_volumes(query)
    SCAN->>VOL: 读每个候选卷首行
    VOL-->>SCAN: 首行 seq
    SCAN-->>QUERY: 卷路径列表（按首 seq）
    QUERY->>VOL: 打开并流式读完整行（O_RDONLY）
    VOL-->>QUERY: 原始行
    QUERY->>QUERY: 解析、过滤并计数
    QUERY->>FMT: format_output(matched, format)
    FMT-->>QUERY: text / jsonl 行
    QUERY-->>CLI: AuditPage（输出与统计）
    alt 遇到损坏行
        QUERY-->>CLI: stderr 警告，退出码 1
    end
```

1. 命令行把 `AuditQuery`（`--since` / `--until` / `--task` / `--layer` / `--actor` / `--kind` / `--limit`）交给 `query`。
2. `query` 校验日期可解析、`layer` 在枚举内、`limit` 在 1..50000；不合法直接返回 `invalid_argument`，不读文件。
3. `query` 调 `scan_volumes(query)`，请求给定范围内的卷列表。
4. `scan_volumes` 以只读方式读每个候选卷的首行，取首行 `seq` 作为排序键；空卷跳过。
5. 卷文件返回首行 `seq`（或空卷标记）。
6. `scan_volumes` 按首行 `seq` 升序返回路径列表；查询不读 `tombstone`，缺口解释只属于 `verify`。
7. `query` 以只读方式打开卷，流式读到最后一个完整行；末尾没有换行的半行不算一行。
8. 卷文件返回一条原始行。
9. `query` 解析该行，按 `ts`、`task_id`、`layer`、`actor`、`kind` 过滤并计数；解析失败的行计入 `bad_lines` 并在 stderr 打一行警告（只报文件名与行号，不打印内容）。
10. `query` 把命中行交给 `format_output(matched, format)`。
11. `format_output` 返回 `text`（人读摘要）或 `jsonl`（原规范行）输出。
12. `query` 把 `AuditPage(lines, scanned, matched, bad_lines, truncated)` 返回给命令行；命令行打印并结束。
13. 若存在损坏行，`query` 在 stderr 给出汇总并返回退出码 `1`；数据仍按命中的部分输出，不中断。

### 8.6 replay_spool

过程：一次写盘失败与恢复补写；调用方：`drain_loop`；输入：失败批、兜底文件；输出：`BatchResult` 与 `ReplayReport`。

```mermaid
sequenceDiagram
    autonumber
    participant DRAIN as drain_loop
    participant WB as write_batch
    participant VOL as 卷文件
    participant SP as 兜底文件
    participant RS as replay_spool
    participant WS as writer_state
    participant PUB as publish_status
    participant LOG as 应用日志

    DRAIN->>WB: write_batch(batch)
    WB->>VOL: append 与 fsync
    VOL-->>WB: OSError
    WB->>VOL: ftruncate(committed_offset) 后重试
    VOL-->>WB: 仍然失败
    WB->>SP: append(整批规范行) 与 fsync
    SP-->>WB: 兜底成功
    WB->>WS: status=degraded、chain_tail 前移、spool 计数
    WB->>PUB: publish_status()
    PUB-->>WB: status.json 已标红
    WB->>LOG: error("audit append failed")
    WB-->>DRAIN: BatchResult(ok=false, spooled=true)
    Note over DRAIN,RS: 每隔 replay_interval_s 或下一轮空闲时
    DRAIN->>RS: replay_spool()
    RS->>SP: 按首 seq 读文件
    SP-->>RS: 文件名与行
    RS->>WS: 读 chain_tail 与 current_path
    WS-->>RS: chain_tail 与 current_path
    RS->>RS: 校验首行 prev_hash 等于 chain_tail
    RS->>VOL: append(spool 行) 与 fsync
    VOL-->>RS: 成功
    RS->>SP: 删除已补写文件
    SP-->>RS: 已删除
    RS->>WS: status=ok、清 last_error
    RS->>PUB: publish_status()
    PUB-->>RS: status.json 已恢复
    RS-->>DRAIN: ReplayReport
```

1. `drain_loop` 把一批记录交给 `write_batch`，与正常路径相同。
2. `write_batch` 向主卷追加并 `fsync`。
3. 卷文件返回 `OSError`（磁盘满、权限、只读挂载等）。
4. `write_batch` 先 `ftruncate` 回 `committed_offset`，再重试一次，确保不会留下半批；这一步不改变 `seq`。
5. 卷文件仍然失败，说明不是瞬时抖动。
6. `write_batch` 把整批已经算好哈希的规范行写入兜底文件并 `fsync`；兜底文件按首末 `seq` 命名，保证后续补写顺序。
7. 兜底文件返回成功。
8. `write_batch` 把 `writer_state` 置为 `degraded`，把 `chain_tail` 前移到本批末行哈希（该批已在兜底文件里），并记录 `last_error`、`degraded_since` 与 `spool_pending`。
9. `write_batch` 调 `publish_status()`，让看板读到降级。
10. `publish_status` 原子替换 `status.json`，`mode = "degraded"`、`last_ok_at = null`，让看板知道当前不是正常态。
11. `write_batch` 通过应用日志打一条 error，只带 `first_seq`、`last_seq`、文件大小与错误类别，不带正文。
12. `write_batch` 把 `BatchResult(ok = false, spooled = true)` 返回给 `drain_loop`；本条记录没有丢，只是不在主卷。
13. 降级期间，新批次继续进兜底文件、不写主卷，保证顺序；`drain_loop` 每隔 `replay_interval_s` 或在空闲时调 `replay_spool()`，请求补写。
14. `replay_spool` 按文件名里的首号升序读兜底文件；一次最多 `limit_files` 个。
15. 兜底文件返回文件名与其中的规范行。
16. `replay_spool` 读 `writer_state.chain_tail` 与 `current_path`，准备接链。
17. `writer_state` 返回当前链尾与主卷路径。
18. `replay_spool` 校验兜底首行的 `prev_hash` 等于 `chain_tail`；不相等就停止并报错，宁可保留文件也不写坏链。
19. `replay_spool` 把该文件的规范行追加到主卷并 `fsync`（若主卷已轮转，先按 8.4 的规则开新卷）。
20. 主卷返回成功。
21. `replay_spool` 删除已补写的兜底文件。
22. 兜底文件确认删除。
23. `replay_spool` 把 `writer_state` 恢复为 `ok`，清 `last_error` 与 `degraded_since`。
24. `replay_spool` 调 `publish_status()`，恢复看板为绿色。
25. `publish_status` 原子替换 `status.json`，`mode = "ok"`，并把 `last_ok_at` 置为本次 `generated_at`。
26. `replay_spool` 把 `ReplayReport` 返回给 `drain_loop`；主卷与兜底重新一致。

### 8.7 verify

过程：一次完整性校验；调用方：命令行；输入：`AuditQuery`；输出：`VerifyReport` 与退出码。

```mermaid
sequenceDiagram
    autonumber
    participant CLI as CLI
    participant VERIFY as verify
    participant SCAN as scan_volumes
    participant VOL as 卷文件
    participant TOM as tombstones.jsonl

    CLI->>VERIFY: verify(AuditQuery)
    VERIFY->>SCAN: scan_volumes(query)
    SCAN->>TOM: 读 tombstones
    TOM-->>SCAN: 已删卷与末哈希
    SCAN->>VOL: 读每个候选卷首行
    VOL-->>SCAN: 首行 seq
    SCAN-->>VERIFY: 有序卷列表与预期链头
    VERIFY->>VOL: 读首行
    VOL-->>VERIFY: 首行
    VERIFY->>VERIFY: 校验首行 prev_hash
    VERIFY->>VOL: 流式读剩余行
    VOL-->>VERIFY: 行流
    VERIFY->>VERIFY: 逐行重算 hash、比对规范字节、检查 seq
    VERIFY->>VERIFY: 汇总 gaps / breaks / noncanonical
    VERIFY-->>CLI: VerifyReport 与退出码
```

1. 命令行把 `AuditQuery` 交给 `verify`；`--since` / `--until` 只限制报告范围，链仍从头对齐。
2. `verify` 调 `scan_volumes(query)`，请求卷列表。
3. `scan_volumes` 读 `tombstones.jsonl`，取已删除卷的文件名、首末号与末哈希。
4. `tombstones.jsonl` 返回这些凭证；自哈希不匹配的凭证在这一步就记入 `breaks`。
5. `scan_volumes` 以只读方式读每个候选卷的首行，取首行 `seq` 作为排序键。
6. 卷文件返回首行 `seq`（或空卷标记）。
7. `scan_volumes` 按首行 `seq` 返回有序卷列表与「第一份卷之前应有的链头」（`GENESIS` 或某个 `tombstone.last_hash`）。
8. `verify` 打开第一份卷，读首行。
9. 卷文件返回首行记录。
10. `verify` 校验首行的 `prev_hash` 等于第 7 步的预期链头；不等就是断链。
11. `verify` 流式读剩余完整行；末行没有换行时记 `tail_open = true` 并停止。
12. 卷文件返回行流。
13. `verify` 逐行重排成规范字节与原文比较（不一致计 `noncanonical`）、重算哈希（不一致记 `breaks`）、检查 `seq` 连续（缺口记 `gaps`）。
14. `verify` 汇总 `Volumes`、`lines`、`first_seq`、`last_seq`、`gaps`、`breaks`、`noncanonical`、`missing`、`tail_open`。
15. `verify` 把 `VerifyReport` 返回给命令行；命令行按 `ok` 输出并给退出码 `0` / `1` / `2`。

## 9. 处理流程

### 9.1 emit 入口与背压

```mermaid
flowchart TD
    A["生产者调 emit(record)"] --> B{"字段、枚举、时间与配额合法？"}
    B -- 否 --> E1["抛 invalid_argument，未取号"]
    B -- 是 --> C["redact(args)"]
    C --> D["shrink_args 到 8 KiB 预算"]
    D --> F{"hub 正在关闭？"}
    F -- 是 --> E2["抛 unavailable"]
    F -- 否 --> G["next_seq() 取号"]
    G --> H{"队列有空位？"}
    H -- 否 --> I["置 backpressure_since、blocked_producers+1"]
    I --> J["阻塞等待空位"]
    J --> H
    H -- 是 --> K["放入 QueuedRecord"]
    K --> L["返回 None（入队完成）"]
```

背压期间 `emit` 不超时、不丢弃；关闭时被唤醒并抛 `unavailable`。写线程持续把队列往主卷或兜底文件搬，队列深度与背压时间由 `publish_status` 写进 `status.json`。

### 9.2 写盘线程一轮

```mermaid
flowchart TD
    A["drain_loop 醒来"] --> B{"队列非空？"}
    B -- 否 --> C["publish_status，睡到 flush_interval_ms 或下一次唤醒"]
    B -- 是 --> D["取一批：≤256 行且 ≤1 MiB"]
    D --> E["last_hash() 取链头"]
    E --> F["逐行 normalize 并接链"]
    F --> G["整批 append 到当前卷"]
    G --> H{"append 与 fsync 成功？"}
    H -- 否 --> I["ftruncate 回 committed_offset，重新 append 并 fsync"]
    I --> J{"重试成功？"}
    J -- 是 --> K["更新 committed_offset 与链尾"]
    J -- 否 --> L["整批写兜底文件并 fsync"]
    L --> M{"兜底成功？"}
    M -- 是 --> N["status=degraded，链尾前移，看板标红、日志告警"]
    M -- 否 --> O["逐行写 stderr（前缀 AUDIT-SPILL），spilled_lines+1"]
    N --> P["下一轮先 replay_spool"]
    O --> P
    P --> Q["返回 BatchResult(ok=false)"]
    H -- 是 --> K
    K --> R{"剩余空间不足一个满批？"}
    R -- 是 --> S["关闭旧卷、开新卷（0600）"]
    R -- 否 --> T["publish_status(ok)"]
    S --> T
    T --> U["返回 BatchResult(ok=true)"]
    C --> V["空闲：cleanup_expired 与 rotate 检查"]
    V --> W["发布 status"]
```

`stderr` 兜底只在主卷与兜底目录都写不进时使用：行首加 `AUDIT-SPILL `，运维把 stderr 重定向到持久文件后，启动时用 `audit.spill_path` 导入并交给 `replay_spool`。这一步会置 `status = fatal` 并要求人工处理，不会假装已落盘。

### 9.3 启动与重启

```mermaid
flowchart TD
    A["open_state()"] --> B["解析并校验 [audit] 配置"]
    B --> C["建目录 0700，取 writer.lock"]
    C --> D{"锁被占？"}
    D -- 是 --> E["返回 conflict，拒绝启动"]
    D -- 否 --> F["读 tombstones 并校验自哈希"]
    F --> G{"凭证损坏？"}
    G -- 是 --> E
    G -- 否 --> H["找最新卷，读尾部 64 KiB"]
    H --> I{"末行完整且 hash/seq 连续？"}
    I -- 半行或截断 --> J["ftruncate 到最后完整行并 fsync"]
    I -- 完整且不连续 --> K["拒绝启动：备份恢复或找维护者"]
    I -- 完整且连续 --> L["恢复 chain_tail、last_seq"]
    J --> L
    L --> M{"兜底或 spill 文件非空？"}
    M -- 是 --> N["replay_spool 补写"]
    M -- 否 --> O["拉起写线程"]
    N --> P{"补写成功？"}
    P -- 是 --> O
    P -- 否 --> Q["status=degraded，仍拉起写线程"]
    Q --> R["先发布 status，再服务"]
    O --> R
```

### 9.4 轮转与保留清理

```mermaid
flowchart TD
    A["写线程空闲或启动完成"] --> B["cleanup_expired(now)"]
    B --> C{"有兜底未补写？"}
    C -- 是 --> D["本轮跳过，避免旧卷被删后无法校验链头"]
    C -- 否 --> E["列卷，按首 seq 排序"]
    E --> F{"卷日期与 mtime 都早于 now - retention_days？"}
    F -- 否 --> G["保留"]
    F -- 是 --> H{"是当前卷？"}
    H -- 是 --> G
    H -- 否 --> I["写 Tombstone 并 fsync 文件与目录"]
    I --> J{"写入成功？"}
    J -- 否 --> K["放弃删除，保留卷与已写凭证"]
    J -- 是 --> L["unlink 卷并 fsync 目录"]
    L --> M["下一卷"]
    G --> M
    K --> M
    M --> N["发布 status（retention_days）"]
```

### 9.5 关闭顺序

| 顺序 | 动作 |
| --- | --- |
| 1 | 置 `closing = true`，拒绝新 `emit`，唤醒所有阻塞的生产者（它们收到 `unavailable`） |
| 2 | 投 `kind = "close"` 的屏障，等写线程把屏障之前的记录处理完 |
| 3 | 最后一批落盘失败时整批进兜底并 `fsync` |
| 4 | 尝试一次 `replay_spool`；失败则保留兜底，下次启动再补 |
| 5 | 发布最终 `status.json` |
| 6 | 关闭文件句柄、释放 `writer.lock`、`join` 写线程，总时长受 `close_timeout_ms` 限制 |
| 7 | 超时不再等待，保留文件原样，由下次启动的尾部检查接住 |

## 10. 审计

本章写的是「本组件生产什么审计记录」的契约。审计自身是落点，**不为自己写审计**：启动、轮转、清理、补写、查询、校验、关闭都只写应用日志与 `status.json`，不调用 `emit`，否则会递归并污染链。

字段表（沿用 `top_design` 5.27，不增删）：

| 字段 | 必填 | 审计的校验与取值 |
| --- | --- | --- |
| `ts` | 是 | 生产者给的事件时间，ISO 8601 UTC 毫秒；不按它排序 |
| `seq` | 是 | 由 `next_seq` 分配，生产者填的值被覆盖 |
| `schema_version` | 是 | 固定 `1`；其他值拒绝 |
| `layer` | 是 | 七层之一：`acp` / `mcp` / `sched` / `proc` / `event` / `decision` / `hub` |
| `kind` | 是 | 层内事件名，如 `tools/call`、`ledger.transition`；≤ 64 B |
| `actor` | 是 | 发起方；来自连接或调用方绑定，审计不拿它授权 |
| `target` | 是 | 接收方 |
| `task_id` | 否 | 关联任务；不知道时为 `null` |
| `trace_id` | 否 | 与调用方同一条链路的值；≤ 128 B |
| `direction` | 是 | `in` / `out` / `internal` |
| `method` | 否 | 协议方法或工具名；≤ 128 B |
| `args_hash` | 否 | 按脱敏后、收缩前的 `args` 规范化计算；生产者填的值被覆盖 |
| `args` | 否 | 脱敏后的参数；超 8 KiB 预算时收缩，键名保留 |
| `result` | 是 | `ok` / `denied` / `timeout` / `error:<code>` |
| `duration_ms` | 否 | 非负整数，上限 86400000 |
| `prev_hash` | 是 | 上一行的 `hash`；卷首用上卷末哈希，首卷用 `GENESIS` |
| `hash` | 是 | 按 5.3 的公式计算 |

各层典型 `kind`（生产者填写，审计只校验形态）：

| `layer` | 生产者 | 典型 `kind` |
| --- | --- | --- |
| `acp` | ACP 客户端 | `initialize`、`session/new`、`session/prompt`、`session/update`、`session/cancel`、`permission`、`elicitation` |
| `mcp` | MCP 工具面 | `tools/list`、`tools/call` |
| `sched` | 任务调度器 | `assign`、`dispatch`、`occupancy`、`timeout`、`requeue` |
| `proc` | 进程管理 | `spawn`、`exit`、`restart` |
| `event` | 事件入口 | `ingest`、`normalize`、`wake` |
| `decision` | ACP 客户端 / 工具面 | `permission`、`elicitation`、`timeout` |
| `hub` | 任务账本 / 注册表 | `ledger.create`、`ledger.transition`、`ledger.complete`、`registry.register`、`registry.occupy`、`registry.release`、`registry.offline` |

规则：

- **成功才写业务记录**：组件只在成功改变状态后投递一条；失败由调用方按自己层记（例如工具面对每次 `tools/call` 记一条带 `error:<code>` 的记录），避免一次失败出现两条视角不同的记录。
- **只读不写**：`task.status`、`agent.list` 这类读取本身不额外写；它们的调用已经由 `mcp` 层的 `tools/call` 记录覆盖。
- **正文默认不进审计**：`prompt` / `text` / `body` / `content` 默认只留哈希与长度；`audit.payload = "full"` 才存全文，且仍先脱敏、仍受 8 KiB 单行预算约束。
- **保留可定位信息**：路径、命令、`diff` 摘要保留；命令里的内联凭据按正则打码；环境变量只记键名，不记值。
- **失败也留痕，但不由审计补写**：`emit` 自身失败（`invalid_argument`）由调用方决定记应用日志；审计不替生产者补一条「审计写入失败」的审计，避免递归。
- **`tombstone` 不是审计行**：它在 `tombstones.jsonl` 里，不参与链；它有自己的自哈希，`verify` 单独校验。
- **不写模型原始输出**：只记哈希、长度与最终 `result`；要看内容去任务结果或收件箱。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 校验 | 缺字段、`layer` 非法、`direction` 非法、时间格式错、`duration_ms` 为负、`schema_version` 非 1 都返回 `invalid_argument`；合法记录全部字段原样落盘（除链字段） |
| 规范化 | 键序不同的同一对象得到同一规范字节与同一 `hash`；非 ASCII 不转义；写出的行能被原样重排后比对相等 |
| 哈希链 | 首行 `prev_hash = GENESIS`；卷首接上卷末哈希；改一字节、删一行、插一行、换两行都被 `verify` 报出；`noncanonical` 能发现空白变化 |
| `seq` | 连续递增；跨卷连续；崩溃后从末行恢复；已进主卷或兜底的号不回收；缺口与断点分开报 |
| 队列与背压 | 容量 8192 打满时 `emit` 阻塞；`status.json` 出现 `backpressure=true` 与起始时间；腾空后恢复；关闭时阻塞者收到 `unavailable` |
| 批量与 `fsync` | 256 行 / 1 MiB / 200 ms 三个边界都能触发提交；`flush` 返回时屏障前的行可被独立进程读到；崩溃丢队列但不丢已提交批 |
| 部分写与恢复 | 注入「写一半就 `OSError`」：`ftruncate` 回到提交偏移，重试；仍失败则整批进兜底；补写后主卷与兜底一致；补写前不得写主卷 |
| 兜底与溢写 | 兜底目录不可写时行带 `AUDIT-SPILL` 去 stderr；`spilled_lines` 增长；`status=fatal`；配置 `spill_path` 后启动能导入并补写 |
| 轮转 | 单卷到 64 MiB 前换卷；同一天第二卷命名 `-02`；一批不跨卷；新卷首行接旧卷末哈希；空卷不出现半行 |
| 保留 | 刚过期、刚进保留期、当前卷、兜底非空四种边界；删除前 `tombstone` 写入成功才 `unlink`；删卷后 `verify` 用凭证接上链 |
| 脱敏 | `password` / `token` / `authorization` / `cookie` 等键值变 `<redacted>` 且键名保留；命令行内联 `TOKEN=`、`Bearer`、URL 带密码、常见令牌前缀被打码；路径与命令保留 |
| 全文 | 默认 `hash` 模式正文只留哈希与长度；`full` 模式存全文但仍脱敏；两种模式都不超 8 KiB；`full` 不改变文件权限 |
| 查询 | `--since` / `--until` / `--task` / `--layer` / `--actor` 组合过滤；`--format text` 与 `jsonl`；损坏行计 `bad_lines` 且退出码 1；只读不写 |
| 校验 | 完整目录退出码 0；删改退出码 1；目录不存在退出码 2；`tail_open` 不误报；`tombstone` 自哈希损坏被报出 |
| 关闭 | 关闭前 `flush` 生效；关闭时 `emit` 收到 `unavailable`；`close_timeout_ms` 到点不悬挂；重启后链连续 |
| 并发 | 多线程同时 `emit` 时 `seq` 唯一且顺序与入队一致；查询与写线程并发不读到半行；两个 hub 同目录第二个拿到 `conflict` |
| 契约 | 七个接口返回类型与 12.2 一致；错误码只来自 5.8；`status.json` 字段与 4.12 一致；审计不写自己的审计 |

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 的部件或链路 | 本文对应 |
| --- | --- |
| 审计职责：每次信息传递留痕、按序追加 JSON Lines、算哈希链 | 1、5.3、5.4、7.1、8.1 |
| 记录范围：ACP / MCP / 调度 / 进程 / 事件 / 人工决策六类 | 1、10 |
| 脱敏与边界：字段替换、正文哈希、路径命令保留 | 5.7、10 |
| 完整性：`prev_hash` / `hash`、卷首接链、`tombstone`、目录与文件权限 | 5.2、5.4、5.6、7.7、8.7 |
| 写入路径：8192 队列、后台批量 `fsync`、队列满阻塞、看板标背压 | 4.1、5.1、5.5、7.1、7.2、8.1、8.2、9.1 |
| 写盘失败：看板标红、日志告警、兜底、按 `seq` 补写 | 5.8、7.4、7.5、8.6、9.2 |
| 查询与保留：CLI 只读、按日卷、64 MiB 提前轮转、30 天、`tombstone` | 5.6、7.6、7.7、8.5、8.7、9.4 |
| 与账本互补：账本记当前状态、审计记发生过什么 | 1、10、13.1 |

### 12.2 与 top_design.md 6.8 的对应

| top_design 6.8 的接口 | 本文 | 说明 |
| --- | --- | --- |
| `emit(record: AuditRecord) -> None` | 7.1 | 一致；明确链字段被覆盖、返回只代表入队；不带 `meta` |
| `flush() -> Ack` | 7.2 | 一致；补充超时与失败时 `details.reason` |
| `last_hash() -> Sha256` | 7.3 | 一致；澄清它是逻辑链尾，不保证已落盘 |
| 未列：批量写盘 | 7.4 | 补齐内部接口 `write_batch`，由写线程调用 |
| 未列：补写 | 7.5 | 补齐内部接口 `replay_spool`，启动与降级恢复时调用 |
| 未列：只读查询 | 7.6 | 补齐命令行接口 `query`，不开放 MCP |
| 未列：完整性校验 | 7.7 | 补齐命令行接口 `verify`，与 `query` 分工 |

审计接口数为 7：其中 3 个来自 6.8，4 个是本文补齐的（2 个内部、2 个命令行）；第 7 节小节数、第 8 节时序图数与此表行数一致。

### 12.3 函数覆盖表

| 函数 / 元素 | 出现的图或流程 |
| --- | --- |
| `emit` / `validate_record` / `redact` / `shrink_args` / `next_seq` / `audit_queue` | 8.1、9.1 |
| `flush` | 8.2、9.5 |
| `last_hash` | 8.3、8.4、8.6 |
| `write_batch` / `drain_loop` / `normalize` / `rotate_if_needed` / `cleanup_expired` / `publish_status` | 8.4、9.2、9.3、9.4 |
| `replay_spool` | 8.6、9.2、9.3 |
| `query` / `scan_volumes` / `format_output` | 8.5、7.6 |
| `verify` | 8.7、9.3 |

### 12.4 与上游文档的差异

以下是本文与上游文档的差异；已同步的标「已同步」，仍需上游 MR 跟进的标「待同步」。

- **已同步：`AuditRecord` 的链字段由谁填**：`top_design` 5.27 已注明 `seq` / `prev_hash` / `hash` / `args_hash` 由审计覆盖，生产者只填业务字段；6.8 的 `emit(record)` 仍收完整记录，但链字段不生效。
- **已同步：`args_hash` 的口径**：工具面已按「脱敏后、收缩前」表述，并明确 `args_hash` 由审计按脱敏后的 `args` 重算；本文 5.7 / 8.1 与之一致，生产者不自行算哈希。
- **已同步：单行 8 KiB 与全文模式**：top_design 9 的「审计单行 8 KiB」与 structure 的 `audit.payload = "full"` 已按「全文模式仍受 8 KiB 预算、放不下就回到哈希」统一；本文 5.3 / 5.7 按此执行。
- **已同步：兜底文件的形态**：structure 已改成「失败期间先落 `state/audit/spool/` 兜底文件，连它都写不进才逐行写 stderr」；本文 5.9 / 8.6 / 9.2 的「spool 优先、stderr 最后一道」与之一致。
- **已同步：账本重放**：structure 的完整性说明已按「账本从 SQLite 备份恢复，审计只做追溯」同步；本文与 `task_ledger` 12.4 的结论一致，不提供重建接口。
- **已同步：审计落点**：`spec.md` 已加「早期规格、房间/待办/审计落 `events` 表已被 structure/top_design/design 取代」的说明，并把审计句改为指向 `design/audit_log.md`；本文的独立 JSON Lines 目录是唯一审计落点。
- **已同步：状态目录口径**：`structure.md` 的审计与看板已统一到 `state/` 根（`state/audit/`、`state/dashboard/`），与本文 4.1 / 5.2 一致，不再出现 `.state/`。
- **已同步：`top_design` 12 的 `rebuild_from_audit` 未决项**：本文与 `task_ledger` 的结论一致——不做重放；该未决项已按「关闭、只走 SQLite 备份」处理。
- **已同步：`top_design` 6.8 的只读查询**：6.8 已补 `query(filter) -> AuditPage` 与 `verify(filter) -> VerifyReport` 两个命令行接口；本文 7.6 / 7.7 与 12.2 的接口数（7 个）不变。
- **已同步：`meta` 口径**：跨文档约定「改变状态的接口加 `meta`」，审计作为基础设施组件已列入例外：`emit` 不改变业务状态，`trace_id` 已在 `AuditRecord` 里；本文 7 的约定与之一致。
- **已同步：文件名不是排序键**：structure 已补「卷顺序按首行 `seq` 排，不按文件名」；本文 5.4 / 5.6 / 7.7 按同一口径处理提前轮转与时钟回拨。

## 13. 未决问题

### 13.1 已决策

- **写入路径与背压（2026-12-13）**：单写线程 + 有界队列 8192；`emit` 分配 `seq` 后入队，队列满则阻塞生产者，不超时、不丢弃、不降级；关闭时唤醒并抛出 `unavailable`。背压由 `emit` 在 `writer_state` 置 `backpressure_since`，由写线程的 `publish_status` 写进 `state/audit/status.json` 的 `backpressure` 字段，看板只读这个文件。理由：阻塞是唯一不丢事件的背压方式；看板是文件驱动，事件循环被阻塞时仍能看到状态。代价：磁盘长时间不可写会拖慢业务线程，这是有意的「慢而不丢」。
- **批量与 `fsync`（2026-12-13）**：单批最多 256 行或 1 MiB，队列非空时最长等 200 ms，一批一次 `fsync`；`fsync` 成功才算这批记录完成。`emit` 返回只代表入队，`flush` 返回才代表屏障之前的记录已完成。理由：200 ms 的可见延迟对事后审计可接受，批量把每行一次 `fsync` 降到每批一次；256 行 / 1 MiB 让单批写失败的重试成本可控。代价：崩溃会丢最后 ≤200 ms 的队列，但它们从未被承诺完成。
- **`seq` 分配（2026-12-13）**：内存计数器，启动时从末卷末行、兜底文件与 `tombstone` 三者取最大值 +1；跨卷连续；缺口由 `verify` 报出；与任务账本、消息、事件游标无关。崩溃丢失的队列序号允许被重新分配，已进主卷或兜底的号不回收。理由：审计序号只服务于本流的顺序与缺口检测，与账本序号解耦能避免两边互相等待；「只回收从未离开内存的号」是唯一能兼顾崩溃恢复与「已确认不重号」的边界。
- **哈希链（2026-12-13）**：键排序、无空白、UTF-8、`ensure_ascii=False`；`hash = sha256(prev_hash + "\n" + canonical(body))`，`body` 是去掉 `hash` 的整条记录；卷首用上卷末哈希，首卷用 `GENESIS`；`verify` 用「重排比对 + 重算哈希 + 序号连续性」三种手段发现删、改、插、换、整卷缺失。理由：规范化让同一内容只有一种字节形态，链才可复算；把 `prev_hash` 纳入哈希能防「只改链头」。代价：任何字段顺序或空白的实现偏差都会让 `verify` 报 `noncanonical`，所以序列化必须只有一处实现。
- **轮转与保留（2026-12-13）**：`state/audit/audit-YYYYMMDD.jsonl`，单卷 64 MiB 提前轮转，同日续卷 `-02`、`-03`；默认保留 30 天（`audit.retention_days`）；清理只删整卷，删前写 `tombstone`（文件名、首末号、末哈希、行数、时间、自哈希）并 `fsync`；目录 `0700`、文件 `0600`。理由：整卷删除是最小可验证的删除单位，`tombstone` 让「保留期删除」与「被偷删」可区分；权限按敏感数据对待。
- **脱敏（2026-12-13）**：字段名命中敏感词的值换 `<redacted>`（键名保留）；自由文本按正则替换内联凭据、`Bearer`、URL 密码与常见令牌前缀；路径、命令、`diff` 摘要保留；默认 `payload = "hash"`，正文只留哈希与长度，`full` 模式存全文但仍脱敏；`args_hash` 按脱敏后参数算。理由：审计要能定位问题，不能把路径与命令也打掉；全文模式必须由人显式打开，Agent 无法自助开启。
- **失败策略（2026-12-13）**：写主卷失败先 `ftruncate` 回提交偏移并重试一次；仍失败则整批进 `spool/` 并 `fsync`；兜底也失败才逐行写 stderr（`AUDIT-SPILL` 前缀）并置 `fatal`；主卷恢复后按 `seq` 补写；期间看板标红、日志告警，不丢事件、不静默降级。理由：整批兜底保证链顺序；先截断再重试避免半批污染；stderr 是最后一道，且必须让人看见。
- **CLI 查询（2026-12-13）**：`alpaca_agent_hub audit --since --task --layer --actor --format text|jsonl` 只读，不开放 MCP 查询；`audit verify` 单独做完整性校验；`query` 不判链，`verify` 不替代查询。理由：全量日志给 Agent 会扩大泄露面；查询与校验的目标不同，混在一起会让「查得快」和「查得准」互相牵制。
- **审计自身不写审计（2026-12-13）**：启动、轮转、清理、补写、查询、校验、关闭都只写应用日志与 `status.json`，不调用 `emit`。必须 `flush` 的时点：测试断言前、hub 关闭流程、备份脚本拷走 `state/audit/` 前；轮转与清理在写线程内天然串行，不需要额外 `flush`。理由：避免递归与链污染；这三个时点是「外部要读一个确定已落盘的目录」的仅有场景。
- **`AuditStatus.last_ok_at`（2026-12-13）**：`status.json` 新增 `last_ok_at`；`mode = ok` 时等于本次 `generated_at`，`degraded` / `fatal` 时为 `null`。看板直接读它，不再由消费方用 `generated_at` 推断。理由：把「最近一次正常」作为发布状态的一部分，消费方不必自己保留历史；代价是降级期间该字段为 `null`，看板只能知道「当前不正常、上次正常时间未知」，算不出已降级时长；需要时长时看应用日志或看板的失败窗口。
- **与账本/看板的边界（2026-12-13）**：账本记「现在是什么状态」，审计记「发生过什么」；账本在 `COMMIT` 之后投递摘要，不等待审计落盘；审计不读账本、不查任务是否存在；看板只读 `status.json` 与卷尾部若干行，不读 `spool/`、`tombstones.jsonl`，也不重建链。理由：两边职责单一，审计故障不影响业务判定，看板的读路径保持廉价。
- **启动尾部处理（2026-12-13）**：末行没有换行或 JSON 不完整视为崩溃半行，`ftruncate` 后继续；末行完整但哈希或 `seq` 不连续则拒绝启动并提示用备份恢复或找维护者（P1 才提供 `audit verify`）。理由：半行是预期故障，截断安全；完整行对不上更像删改，静默截断会销毁证据。
- **`tombstone` 的位置（2026-12-13）**：放在独立的 `tombstones.jsonl`，不是 `AuditRecord`，不参与链，自带自哈希；`verify` 单独校验并把它当作「已删除卷的链头凭证」。理由：审计不写自己，保留动作不能变成审计事件；独立文件也让删除凭证的体量与卷分开。
- **单写者（2026-12-13）**：状态目录用 `writer.lock` 的 `flock` 排他锁，第二个 hub 启动返回 `conflict`；CLI 只读不拿锁。理由：两个写者会交叉追加、把链写坏；代价是同一目录不能热备双写，需要时用不同目录。

### 13.2 仍未决

- **全文模式的审批与期限**：`audit.payload = "full"` 目前只靠配置文件，没有「只对某个任务开 24 小时」的机制。选项：保持全局开关；或加 `audit.full_for_task` 临时白名单。当前倾向保持全局，等真的需要看全文时再改配置并重启。
- **stderr 溢写行的自动导入**：现在需要运维把 stderr 重定向到文件，再用 `audit.spill_path` 在下次启动导入；没有「运行中自动发现」的机制。选项：加文件监听；或维持人工。当前倾向人工，因为 `fatal` 本身就要人介入。
- **兜底与主卷在不同文件系统**：`spool/` 与卷同目录，磁盘满时可能一起写不进。选项：允许配置独立 `spool_dir`；或在磁盘配额上给审计留保留空间。当前倾向同目录，靠监控与保留期控制体量。
- **时钟回拨与文件名**：卷名按轮转时的 UTC 日期，时钟回拨可能生成「更早」的文件名，但 `seq` 仍连续；查询与校验已按首行 `seq` 排序。要不要把文件名改成「首行 `seq` + 日期」？当前不改，保持人读友好。
- **保留期与校验的交互**：删掉的卷只能靠 `tombstone` 接链；如果 `tombstone` 也丢了，`verify` 会报 `missing`。是否需要把 `tombstones.jsonl` 定期备份到别处？当前倾向随状态目录一起备份。
- **审计目录被同机其他进程读取**：文件权限 `0600` 只挡别的 OS 用户；同一用户下的其他进程仍可读。要不要对全文模式加应用层加密？当前不做，靠主机与账号隔离。
- **看板读取卷尾部的范围**：看板目前设想读最近若干行做时间线；读多少行、多久读一次没有定。等看板 design 定，本文只保证 `status.json` 是稳定入口。
- **归档与压缩**：当前保留期到点整卷删除，不压缩冷卷。要不要在删除前压成 `.jsonl.gz` 留更久？当前不做，先看 30 天是否够用。

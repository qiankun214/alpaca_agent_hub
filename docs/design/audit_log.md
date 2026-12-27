# design spec：审计日志

> 组件级设计：把 [top_design.md](../top_design.md) 6.7 的 `emit` / `flush` / `last_hash` 细化到「一条记录怎么校验、脱敏、取号、接链、追加落盘、写盘失败如何显式暴露」，并按 [structure.md](../structure.md)「审计日志」一节的记录范围落地。
> 上游依赖：数据类型见 top_design 3–5（`AuditRecord`、`Ack`、`ErrorEnvelope`、`Sha256`）；记录范围与边界见 structure 的审计表与非本期说明；本期不做的审计运维见 [proposal.md](../proposal.md)。审计不写 SQLite，[datatype.md](../datatype.md) 的持久化表不含审计。
> 本文只写行为契约、文件格式与调用时序，不含 Python 实现。

## 1. 职责与边界

审计日志（下称「审计」）是 hub 的只追加事件流：每次信息传递、状态迁移与人工决策追加一行 JSON，行与行用哈希链首尾相接，落在 `state/audit/` 的 JSON Lines 文件里。它只记不改，不参与业务判定，也不用于重建状态。

### 1.1 本期范围

负责：

- **接收与校验**：从 MCP 工具面、worker 适配器、`LeadInjector`、`WorkerProcessManager`、调度核心、任务账本、注册表与人工决策路径接收 `AuditRecord`，校验必填字段、枚举、时间格式、标量配额与行配额，输出一条可追加的记录或 `invalid_argument`；
- **脱敏与摘要**：按字段名与文本规则把密钥、令牌、密码类内容替换为 `<redacted>`；正文类字段默认只留哈希与长度；按脱敏后的参数重算 `args_hash`；
- **取号与接链**：在链锁内为每行分配 `seq`、覆盖 `prev_hash`、规范化整行并计算 `hash`；`seq` 在本审计文件内递增，缺口可疑；
- **单写者追加**：内存队列交给唯一的写线程，按 `seq` 顺序追加到一份 JSON Lines 文件；写线程是唯一能写这份文件的一方；
- **屏障与链尾**：`emit` 入队即返回；`flush` 投屏障并等到屏障之前的行写入并落盘；`last_hash` 返回逻辑链尾，不承诺已落盘；
- **只读追溯**：记录以文件形式保存，本机只读消费者直接读 JSON Lines；本期不开放 MCP 查询，也不提供查询命令行；
- **失败显式暴露**：写盘失败或内部异常锁存为故障；故障通过应用日志、`flush` 返回的 `Ack(ok = false)` 与后续 `emit` 的 `unavailable` 显式暴露，不静默丢弃记录。

不负责：

- **不决定记什么、什么时候记**：记录范围与字段取值由生产者按 [structure.md](../structure.md) 的审计表决定；审计只校验形态，不判断「这次调用值不值得记」；
- **不解析业务语义**：不查任务是否存在、不检查 `task_id` / `user_task_id` 有效性、不解释 `args` 与 `result` 的业务含义；这些判断留在账本、调度核心与工具面；
- **不裁决权限**：只在进程内被固定部件调用；不经过 MCP（模型上下文协议），也不给 Agent 提供任何读取入口；
- **不保证实时**：`emit` 返回只表示已入队，不表示已写盘；需要确定屏障之前的行已落盘时调用 `flush`；
- **不承担灾备重建**：审计只做追溯，不重放、不重建任务或会话状态；
- **不改写已落盘的行**：没有删除单行、修改行或重排接口；启动时只截掉崩溃留下的尾部半行；
- **不写自己的审计**：审计的启动、尾部修复、写盘失败、关闭都不产生 `AuditRecord`，避免递归；这些动作只进应用日志，或通过 `flush` / `emit` 的错误暴露。

硬约束：**一条记录一旦被 `emit` 接收（取得 `seq` 与 `hash` 并入队），在进程存活期间必须按 `seq` 顺序写盘或由显式故障上报；任何情况下都不静默丢弃、不改写已落盘的行。** 进程崩溃时尚未写盘的内存记录会随进程消失，但调用方从未得到 `flush` 成功或落盘的保证。

### 1.2 非本期与提案

以下能力按 [proposal.md](../proposal.md) 移出本期，本文不作为本期功能：

| 能力 | 本期替代 | 以后从哪里接 |
| --- | --- | --- |
| 按日 / 按大小轮转、保留期清理、`tombstone` | 单文件 `state/audit/audit.jsonl` 只追加；增长由人工处理 | proposal 第 4 节「审计运维」；先改 structure，再由本文写线程在保持 5.2 行格式与链公式的前提下接入 |
| 完整性校验（verify） | 不做全链校验；启动只检查末尾一行能否续链 | proposal 第 4 节；读取现有 JSON Lines，按 5.2 的规范化与链公式复算即可 |
| 只读查询命令行（query） | 直接读 JSON Lines | proposal 第 3、4 节；独立进程只读打开文件，不经过 hub |
| 写盘失败兜底（兜底文件、跨重启补写） | 锁存故障并显式上报；`flush` 返回 `unavailable`；不静默丢弃 | proposal 第 4、5 节；先定降级形态与恢复流程，再由写线程接入 |
| 全文模式（`audit.payload = "full"`） | 正文类字段只记哈希与长度，不提供开关 | proposal 第 4 节；打开全文前先定脱敏与审批 |
| 专用查看器与运行状态导出 | 直接读 JSON Lines | proposal 第 3 节 |
| 外部事件输入及其审计层 | 层枚举不含外部事件来源；外部变化由用户或 lead 转成任务 | proposal 第 1 节 |

因此第 7 节只列 top_design 6.7 的三个接口；旧设计中的写批、写盘失败重放、命令行查询与完整性校验不作为本期对外接口。

## 2. 依赖与调用方向

| 调用方 / 被调方 | 调用 | 方向 | 说明 |
| --- | --- | --- | --- |
| MCP 工具面、worker 适配器、`LeadInjector`、`WorkerProcessManager`、调度核心、任务账本、注册表 | `emit(AuditRecord)` | 单向投递 | 在成功改变状态或完成一次信息传递后调用；入队即返回；审计失败不回滚业务 |
| 装配层、测试、关闭流程 | `flush()` | 同步调用 | 关闭流程、测试断言或需要确认文件内容时调用 |
| 装配层、测试 | `last_hash()` | 同步调用 | 读取逻辑链尾 |
| 写线程 | 文件追加、`fsync` | 内部调用 | 唯一写文件者，只在单条线程上串行执行 |
| 只读文件消费者 | 直接读 JSON Lines | 只读 | 不经过 hub API，不拿写锁，不改文件 |
| 审计 → 应用日志 | `observability.get_logger("audit")` | 单向输出 | 只记 `seq`、错误码与计数，不记正文与密钥 |
| 审计 → 文件系统 | `state/audit/audit.jsonl`、`state/audit/writer.lock` | 持久化 | 唯一的外部依赖；不写 SQLite、不开端口 |

审计只依赖状态目录文件系统、`domain` 里的 `AuditRecord` / `Ack` / `ErrorEnvelope` / `Sha256` 等纯数据类型、`observability` 的 logger。它**不** import `runtime`、`lead`、`mcp_server`、`hub`，也不 import 数据库驱动；业务部件单向依赖审计，避免形成环。

## 3. 设计结构

图中箭头表示数据流；共享资源（文件、写线程、链状态、队列、校验与脱敏函数）画在接口执行区之外。`emit`、`flush`、`last_hash` 各占一个执行区，其余节点是共享函数与资源。

```mermaid
flowchart TB
    SRC["生产者部件<br/>MCP 工具面 / worker 适配器 / LeadInjector / WorkerProcessManager / 调度核心 / 任务账本 / 注册表"]
    OPS["装配层 / 测试 / 关闭流程<br/>调 flush 与 last_hash"]
    READER["只读文件消费者<br/>本机直接读 JSON Lines"]

    subgraph Z_EMIT["emit 执行区"]
        EMIT["emit(record)<br/>校验、脱敏、重算 args_hash、取号接链并入队"]
    end
    subgraph Z_FLUSH["flush 执行区"]
        FLUSH["flush()<br/>投屏障并等待屏障前记录落盘"]
    end
    subgraph Z_HASH["last_hash 执行区"]
        LH["last_hash()<br/>读逻辑链尾"]
    end

    VAL["validate_record(record)<br/>字段、枚举、时间与配额校验"]
    RED["redact(value)<br/>敏感键值与内联凭据脱敏"]
    AHASH["args_hash(redacted)<br/>按脱敏参数算摘要"]
    SHRINK["shrink_args(args)<br/>压进单行 8 KiB"]
    NORM["normalize(record, seq, prev_hash)<br/>规范化并算 hash"]
    WRITER["write_loop<br/>唯一写文件者"]
    Q["record_queue<br/>内存有界队列"]
    WS["chain_state<br/>last_seq / chain_tail / fault"]
    FILE["state/audit/audit.jsonl<br/>JSON Lines（0600）"]
    LOG["应用日志<br/>agent_hub.audit logger"]

    SRC -- "AuditRecord" --> EMIT
    EMIT -- "None 或 AuditError" --> SRC
    EMIT -- "record" --> VAL
    VAL -- "通过 / ErrorEnvelope" --> EMIT
    EMIT -- "args" --> RED
    RED -- "脱敏 args" --> EMIT
    EMIT -- "脱敏 args" --> AHASH
    AHASH -- "args_hash" --> EMIT
    EMIT -- "脱敏 args" --> SHRINK
    SHRINK -- "预算内 args" --> EMIT
    EMIT -- "seq、prev_hash 请求" --> WS
    WS -- "seq、prev_hash" --> EMIT
    EMIT -- "record、seq、prev_hash" --> NORM
    NORM -- "规范行与 hash" --> EMIT
    EMIT -- "写回 seq、hash 并检查 closed/fault" --> WS
    EMIT -- "规范行" --> Q
    Q -- "规范行或 FlushBarrier" --> WRITER
    WRITER -- "追加行" --> FILE
    FILE -- "写入结果或 OSError" --> WRITER
    FLUSH -- "FlushBarrier" --> Q
    WRITER -- "屏障完成 / 屏障错误" --> FLUSH
    OPS -- "flush()" --> FLUSH
    FLUSH -- "Ack" --> OPS
    OPS -- "last_hash()" --> LH
    LH -- "Sha256" --> OPS
    LH -- "读 chain_tail" --> WS
    WS -- "Sha256" --> LH
    WRITER -- "last_durable_seq、fault" --> WS
    FILE -- "完整行" --> READER
    READER -- "只读打开" --> FILE
    WRITER -- "写盘失败摘要" --> LOG
    EMIT -- "invalid_argument 诊断" --> LOG
```

函数清单：

| 函数 | 作用 | 输入 | 输出 |
| --- | --- | --- | --- |
| `emit` | 校验、脱敏、算摘要、取号接链并入队 | `AuditRecord` | `None`（入队即返回） |
| `flush` | 投屏障并等待屏障前的行落盘 | 无 | `Ack` |
| `last_hash` | 读逻辑链尾哈希 | 无 | `Sha256` |
| `validate_record` | 校验字段、枚举、时间与配额 | `AuditRecord` | 通过 / `ErrorEnvelope` |
| `redact` | 递归替换敏感键值与文本中的内联凭据 | `object` | 脱敏副本 |
| `args_hash` | 按脱敏后、收缩前的参数算摘要 | `dict \| None` | `Sha256 \| None` |
| `shrink_args` | 把 `args` 压进单行 8 KiB 预算 | `dict`、预算 | 收缩后的 `args` |
| `normalize` | 键排序、无空白、UTF-8 序列化并算 `hash` | 记录、`seq`、`prev_hash` | 规范行与 `hash` |
| `write_loop` | 写线程主循环：取行、追加、`fsync`、处理屏障与故障 | 无 | 无（线程生命周期） |
| `open_audit` / `close_audit` | 启动建目录、取锁、尾部续链；关闭前 flush 并释放锁 | 配置 | 就绪句柄 |

调用规则（设计约束）：

- 只有 `write_loop` 一条线程写 `state/audit/` 下的日志文件；`emit`、`flush`、`last_hash` 可以在其他线程调用，但 `emit` 与 `flush` 禁止在写线程上调用，否则自己等自己。
- `seq`、`prev_hash`、`hash` 的计算与入队在同一把链锁内完成；生产者自带的 `seq`、`prev_hash`、`hash`、`args_hash` 一律被覆盖。入队顺序 = `seq` 顺序 = 将来的写盘顺序。
- `flush` 投屏障也取同一把链锁，保证屏障排在「已经取号」的记录之后；屏障之后新入队的记录不在本次保证范围。
- 只有 `write_loop` 追加文件；任何函数不得绕过它直接 `open` 日志做追加。审计自身不调用 `emit`。
- 只读消费者直接读文件时不拿写锁；读到末尾没有换行的半行按「正在写」忽略。

## 4. 运行时的数据结构

### 4.1 AuditConfig

审计的启动配置，由装配层从 hub 配置与默认值组装；属于实现内部，不跨进程。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `dir` | `str` | 审计目录，相对状态根解析 | `"state/audit"` |
| `filename` | `str` | 单文件日志名；本期不轮转 | `"audit.jsonl"` |
| `line_budget_bytes` | `int` | 单行（不含换行）预算，取 top_design 9 的 8 KiB | `8192` |
| `lock_filename` | `str` | 单写者锁文件名 | `"writer.lock"` |

### 4.2 QueuedRecord

队列里的一项：已取号、已脱敏、已算 `args_hash` 与 `hash`，可以直接追加的规范行。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `seq` | `Seq` | 已分配的审计序号 | 无 |
| `line` | `str` | 规范化 JSON 行，含行尾换行符 | 无 |
| `size_bytes` | `int` | 规范行字节数（含或对应预算判断） | 无 |
| `enqueued_at` | `Timestamp` | 入队时间，用于诊断 | 无 |

### 4.3 FlushBarrier

投进队列的屏障项；`flush` 靠它判断之前的行是否已经写入并落盘。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `done` | `object` | 写线程完成后置位的等待对象 | 无 |
| `error` | `ErrorEnvelope \| None` | 屏障之前的行写入失败时的错误；成功为 `None` | `None` |
| `enqueued_at` | `Timestamp` | 投屏障时间 | 无 |

### 4.4 ChainState

`emit`、`last_hash`、`flush` 与写线程共享的链状态；由一把链锁保护。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `last_seq` | `Seq` | 最近一次分配给 `emit` 的序号（逻辑链尾） | `0` |
| `chain_tail` | `Sha256` | 逻辑链尾哈希，下一行的 `prev_hash` | `GENESIS` |
| `last_written_seq` | `Seq` | 写线程最近一次追加成功的序号 | `0` |
| `last_durable_seq` | `Seq` | 最近一次 `fsync` 成功的序号（内部诊断用，不在接口暴露） | `0` |
| `closed` | `bool` | 是否已进入关闭流程 | `False` |
| `fault` | `AuditFault \| None` | 锁存的写盘故障；正常为 `None` | `None` |

### 4.5 AuditFault

写盘失败的锁存信息；一旦置位，后续 `emit` 与 `flush` 显式报错，不会假装成功。

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `code` | `ErrorCode` | 固定为 `unavailable` | `"unavailable"` |
| `message` | `str` | 给人看的错误摘要，不含正文与密钥 | 无 |
| `first_seq` | `Seq \| None` | 失败批的首个序号 | `None` |
| `at` | `Timestamp` | 锁存时间 | 无 |
| `cause` | `str \| None` | 底层错误类别摘要，只进日志与 `Ack.error.message` | `None` |

## 5. 存储、状态与协议契约

### 5.1 存储形态、文件布局与单写者

- **形态**：一份只追加的 JSON Lines 文件，每行一个 JSON 对象；没有索引库、没有 SQLite、没有内存历史表。内存里只有队列、链状态与故障信息。
- **布局**：

| 路径 | 内容 | 权限 |
| --- | --- | --- |
| `state/audit/` | 审计目录 | `0700` |
| `state/audit/audit.jsonl` | 唯一的审计日志文件，追加写 | `0600` |
| `state/audit/writer.lock` | 单写者锁 | `0600` |

- 文件创建后显式 `chmod 0600`，不依赖 umask；目录不进仓库，`.gitignore` 忽略 `state/`。
- **单写者**：一个状态目录只允许一个 hub 写审计。启动时对 `state/audit/writer.lock` 取 `flock(LOCK_EX | LOCK_NB)`，拿不到返回 `conflict` 并拒绝启动；只读消费者不拿这把锁。这样避免两个进程交叉追加、把链写坏。
- **只追加**：没有删除单行、修改行、重排接口；不写审计自身运行状态文件，不维护运行快照；本期不做轮转、保留期清理、删除凭证与失败兜底（见 1.2）。
- **崩溃语义**：队列里尚未写盘的行在进程崩溃后丢失，调用方从未收到 `flush` 成功保证；已经写入的完整行在下次启动时作为链的尾继续。写盘失败不是崩溃，按 5.6 显式锁存并上报。

### 5.2 行格式、规范化与哈希链

每行一个对象，行尾一个 `\n`，UTF-8，不带 BOM。字段与 top_design 5.23 的 `AuditRecord` 一致，不增删；未知顶层字段忽略，不写进文件。

规范化序列化规则：

- 对象键按 Unicode 码点升序排序，嵌套对象递归排序；数组保持原顺序；
- 分隔符固定为 `,` 与 `:`，不加任何空白；
- 文本不转义非 ASCII（`ensure_ascii=False`），斜杠不转义，控制字符按 JSON 标准转义；
- 数字只用整数，布尔用小写 `true` / `false`，空值用 `null`；不写浮点数（`duration_ms` 是整数）。

计算与写出的关系：

- 设 `body` 为去掉 `hash` 之后的记录对象，`canonical(body)` 为上述规范字节；
- `hash = "sha256:" + sha256(prev_hash.encode("utf-8") + b"\n" + canonical(body)).hexdigest()`；
- 最终行是 `canonical({**body, "hash": hash})`，再补一个 `\n`；
- `prev_hash` 是上一行的 `hash`；整个文件第一行用 `GENESIS = "sha256:" + "0" * 64`；
- `body` 包含 `prev_hash` 与 `seq`，不含 `hash`；`hash` 字段本身不参与被哈希的内容；
- `args_hash`：`args` 为 `None` 时为 `None`；否则按**脱敏后、收缩前**的 `args` 规范化计算 `sha256:<hex>`（不带 `prev_hash` 前缀）；
- `ts` 必须是 `YYYY-MM-DDTHH:MM:SS.mmmZ` 形式；`duration_ms` 必须是非负整数；`seq` 必须是正整数。

### 5.3 单行 8 KiB 配额与参数收缩

- 一整行（不含换行）不超过 8 KiB；这是 top_design 9 的审计配额。
- `args` 超限时由 `shrink_args` 收缩，**不拒绝整条记录**：① 长字符串值换成 `{"sha256": "...", "bytes": n}`；② 仍超限时按稳定顺序保留键名、丢弃部分值的正文；③ 仍超限时 `args` 整体换成 `{"_sha256": "...", "_bytes": ..., "_keys": [...]}`，即「只留哈希与键名」；一旦收缩，`args` 里加 `"_truncated": true`。
- 只有 `args` 可收缩；`kind`、`actor`、`target`、`method` 这类标量字段如果自身超限（或整行在 `args` 已收缩后仍超预算），`emit` 返回 `invalid_argument`，不写半行。
- 收缩是契约内的降级，不是静默丢事件：键名、哈希、行本身都还在；单行预算不因收缩而改变。

### 5.4 脱敏与正文哈希

**字段级脱敏**（在 `args` 上递归执行，键名保留）：

| 处理对象 | 判定 | 处理 | 说明 |
| --- | --- | --- | --- |
| 敏感键名 | 键名小写后含 `password` / `passwd` / `pwd` / `secret` / `token` / `authorization` / `cookie` / `credential` / `api_key` / `apikey` / `private_key` / `client_secret` / `access_key` | 值替换为 `<redacted>`，键名原样保留 | 值是数字、布尔或对象也整体替换，避免漏网 |
| 嵌套结构 | 字典与列表 | 递归处理 | 只替换命中的值，不改结构 |
| 正文类键 | `prompt`、`text`、`body`、`content`、`request` | 值替换为 `{"sha256": "...", "bytes": n}` | 不存正文；本期没有全文模式，不提供开关 |

**文本正则脱敏**（对 `command`、`summary`、错误信息等自由文本执行）：

| 模式 | 例子 | 替换 |
| --- | --- | --- |
| `(?i)(token\|secret\|password\|passwd\|api[_-]?key\|access[_-]?token\|refresh[_-]?token)\s*[=:]\s*\S+` | `TOKEN=abc123` | `TOKEN=<redacted>` |
| `(?i)bearer\s+[A-Za-z0-9._~+/=-]+` | `Bearer eyJ...` | `Bearer <redacted>` |
| `(?i)(https?://)[^/\s:@]+:[^/\s@]+@` | `https://user:pass@host` | `https://<redacted>@host` |
| `ghp_[A-Za-z0-9]{20,}`、`sk-[A-Za-z0-9]{16,}`、`AKIA[0-9A-Z]{16}` | GitHub / OpenAI / AWS 令牌 | `<redacted>` |
| `(?i)(--password\|--token)(\s+\|=)\S+` | `--password hunter2` | `--password <redacted>` |

- 路径、命令、`diff` 摘要保留：审计要靠它们定位问题；只有命令里内联的凭据被正则打码。
- `args` 在脱敏与收缩后保留；`args_hash` 按脱敏后、收缩前的值计算，避免把原始密钥写进摘要。代价是「只差一个密钥」的两次调用摘要相同，这是有意取舍（见 13.1）。
- `actor`、`target`、`kind`、`method` 不参与脱敏，生产者有责任不把密钥放进这些字段。

### 5.5 seq、时间与顺序

- `seq` 是**本审计文件内**的序号，从 `1` 开始递增；与任务账本的 `task_events.seq`、`tasks.task_id` 等没有任何关系，不跨表比较。
- 分配在 `emit` 的链锁内完成：读 `chain_state.last_seq`，加一，算 `prev_hash` / `hash` 并写回，再把记录入队；取号与入队在同一临界区。因此入队顺序 = `seq` 顺序 = 写盘顺序；并发 `emit` 的先后由链锁决定，而不是调用瞬间。
- 正常运行时 `seq` 严格连续；出现缺口说明有删改、文件被外部改写或实现错误，属于可疑情况。本期不提供独立的缺口报告命令；只读消费者可直接按行检查 `seq`。
- 启动时从文件最后一条完整行恢复 `last_seq` 与 `chain_tail`；文件不存在或为空时从 `GENESIS` 与 `0` 开始。
- `ts` 是**生产者给出的事件时间**，不是落盘时间；审计只校验格式，不按 `ts` 重排。链顺序由 `seq` 决定，`ts` 可以因时钟回拨而倒退。
- `duration_ms` 是生产者测得的耗时，审计只校验非负；不与 `ts` 差值互相校验。

### 5.6 启动、关闭与写盘失败

**启动**（装配顺序见 top_design 6.8：审计 → 任务账本 → 注册表 → 启动恢复 → `WorkerProcessManager`、`WorkerAdapterRouter` 与 `LeadInjector` → 调度核心 → MCP 工具面与 lead 桥接服务）：

1. 解析并校验审计配置；建 `state/audit/`（`0700`）并对 `writer.lock` 取排他锁，拿不到返回 `conflict`；
2. 打开 `state/audit/audit.jsonl`（不存在则创建，`0600`），定位最后一条完整行；
3. 尾部处理：末行没有换行或 JSON 不完整 → 视为崩溃留下的半行，`ftruncate` 到最后一个完整行末并 `fsync`，记应用日志；末行完整但 `hash` 与 `prev_hash` / `seq` 连续性对不上 → 拒绝继续追加并拒绝启动（`unavailable`），交人工处理，理由是本期的尾部检查只用于续链，静默截断会销毁证据；不做全量校验；
4. 恢复 `chain_tail`、`last_seq`，写线程启动；文件为空时 `last_seq = 0`、`chain_tail = GENESIS`；
5. 启动完成后才允许其他部件调用 `emit`；装配层按顺序构造其他部件。

**关闭**（与启动反向，审计最后关闭）：

1. 其他部件先停止产生新的 `emit`；审计置 `closed = true`，拒绝新 `emit`（抛 `unavailable`），唤醒阻塞在队列上的生产者；
2. 投一个屏障并等待写线程把屏障之前的行全部写入并 `fsync`；屏障返回前不返回关闭；
3. 关闭文件句柄、释放 `writer.lock`、等待写线程退出；关闭过程中若写盘失败，按下方故障路径显式上报，不假装成功；
4. 关闭流程本身不写审计，只记应用日志。

**写盘失败与最低行为**：

- 写线程追加或 `fsync` 失败（或线程遇到未预期异常）时，锁存 `AuditFault`（`code = unavailable`、失败首个 `seq`、错误摘要），**不丢弃失败批**：失败批与队列中的后续行保留在内存，不再从队列取新行；
- 写线程把失败摘要写入应用日志（只含 `seq` 范围、字节数与错误类别，不含正文与密钥），并把当前及所有待处理屏障置为 `error = ErrorEnvelope(unavailable, ...)`；
- `flush` 返回 `Ack(ok = false, error = ErrorEnvelope(code = unavailable, ...))`；错误 `details` 可带 `reason = "write_failed"` 与 `first_seq`（十进制字符串），供调用方记录；
- 故障锁存后，新的 `emit` 直接抛 `unavailable`，不再接收；`last_hash` 仍返回逻辑链尾（可能领先于已写盘位置），**不能**用它判断落盘成功；
- 本期不做兜底文件、跨重启补写或自动重试；这些降级方式留给 [proposal.md](../proposal.md) 第 4、5 节，当前最低要求是「失败必须显式暴露、不静默丢弃」。

**失败与业务回滚边界**：审计不参与业务判定，不用于重建状态。生产者成功改变业务状态后才调用 `emit`；`emit` 抛错或 `flush` 返回错误时，业务状态不因审计失败而回滚，生产者也不根据审计结果改判任务状态。审计失败只影响审计本身的可追溯性与调用方对落盘的确认。

### 5.7 只读追溯

- 只读消费者（测试、运维、本机其他只读工具）直接读取 `state/audit/audit.jsonl` 的完整行；不经过 hub，不调用接口，不拿写锁，不写文件。
- 读取时可忽略没有换行的末尾半行（hub 可能正在写）；完整行是权威内容。若需要确认某个时点之前的记录，先调 `flush` 再读。
- 不提供 MCP 查询、不提供查询命令行、不开端口；文件权限 `0600`、目录 `0700` 是 OS 级边界；同一 OS 用户的其他进程仍可读（见 13.2）。
- 链的完整性复核可由只读消费者按 5.2 的规范化与链公式自行计算；本期没有内置的完整性校验命令。

## 6. 身份与权限

### 6.1 允许的调用方

| 调用方 | 可调接口 | 身份来源 | 说明 |
| --- | --- | --- | --- |
| MCP 工具面 | `emit` | 连接绑定的 `agent_id` / role 写入 `record.actor` | 每次 `tools/call` 一条；记录调用方身份、工具名、脱敏参数、返回状态、耗时 |
| worker 适配器 | `emit` | 适配器持有的 worker / session | SDK 事件、进程启动 / prompt / resume / stop、轮次 / 空闲 / 丢失、审批 / 原生提问请求 |
| `LeadInjector` | `emit` | 已绑定的 lead 插件连接与 `lead_id` | lead 插件握手、`lead/inject` 请求与 `LeadDelivery` |
| `WorkerProcessManager` | `emit` | worker 进程管理与 session | 进程启动 / 恢复 / 停止、退出、孤儿回收、空闲 / 丢失事件 |
| 调度核心 | `emit` | 调度核心自身 | session 复用 / 创建、任务入队、下发、超时、lead 触发 |
| 任务账本 | `emit` | 各自 `meta.actor` | 用户任务与子任务状态迁移成功后的摘要 |
| 注册表 | `emit` | 各自 `meta.actor` | 注册、占用、释放、离线 |
| 人工决策路径（worker 适配器 / `PendingDecisionLayer` / MCP 工具面） | `emit` | 回答方身份与 `decision_source` | 权限与原生提问的档位、理由 |
| 装配层、测试 | `emit`、`flush`、`last_hash` | 测试 / 装配进程 | 测试用临时目录；装配层控制启动与关闭 |
| 写线程 | 文件追加、屏障完成 | 进程内固定线程 | 唯一能写文件的一方 |
| 只读文件消费者 | 直接读文件 | 本机 OS 用户 | 不经过 hub 接口 |

- **`record.actor` 不可信**：它只是被记录的内容，审计不拿它做授权。真正的边界是「只有 hub 进程内的固定部件能调 `emit`」与「只有本机有读权限的用户能读文件」。
- **不暴露给 Agent**：没有 MCP 工具、没有 HTTP 接口、没有 socket；Agent 即使知道路径也读不到 `0600` 文件（同一 OS 用户例外，见 13.2）。
- **审计自身不写审计**：启动、尾部修复、写盘失败、关闭都不调用 `emit`，只写应用日志与接口错误。
- **读接口不写**：`flush`、`last_hash`、直接读文件都不产生审计行，也不改变文件内容。

### 6.2 线程与调用纪律

- **`emit`**：可从 MCP 工具面、worker 适配器、`LeadInjector`、`WorkerProcessManager`、调度核心、任务账本、注册表等线程调用；内部用一把链锁保护 `seq`、链尾与入队。队列满时阻塞等待空位；`closed` 或已锁存 `fault` 时抛 `unavailable`。不允许在写线程上调用。
- **`flush`**：可从装配层、测试、关闭流程调用；内部投屏障并等待写线程处理到屏障；不允许在写线程上调用。
- **`last_hash`**：只读链状态，取一次链锁；任何线程可调，测试与诊断常用。
- **写线程**：单条，串行执行取行、追加、`fsync`、处理屏障与故障；它不回调 `emit`，避免递归。
- **阻塞边界**：`emit` 阻塞时不得持有任务账本的写事务锁或其他部件的锁——跨部件已约定「业务提交后再写审计」，账本在 `COMMIT` 之后才调 `emit`。否则队列背压会把数据库事务拖住。
- **重入**：`emit` 不可重入，`flush` 不可重入；`last_hash` 可重入。审计自身不调用任何业务接口。
- **关闭竞态**：关闭先把 `closed` 置真再投屏障；阻塞中的 `emit` 被唤醒后抛 `unavailable`，不会把记录塞进已关闭的队列。

## 7. 接口规格

约定：本期只有 top_design 6.7 的三个接口，全部不带 `meta`：审计不改变业务状态，也不写自己的审计；`trace_id` 已在 `AuditRecord` 里。错误以 `AuditError`（携带 `ErrorEnvelope`）抛出，或由 `Ack` 返回；错误码只取 top_design 第 8 节已定义的集合。

### 7.1 emit

```python
emit(record: AuditRecord) -> None
```

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `record.ts` | `Timestamp` | 发生时间，ISO 8601 UTC 毫秒 | 无 |
| `record.seq` | `Seq` | 占位，忽略并由审计覆盖 | 无 |
| `record.schema_version` | `int` | 日志格式版本，必须为 `1` | `1` |
| `record.layer` | `str` | 所属层：`worker` / `mcp` / `sched` / `ledger` / `lead` / `decision` / `hub` | 无 |
| `record.kind` | `str` | 层内事件名 | 无 |
| `record.actor` | `str` | 发起方 | 无 |
| `record.target` | `str` | 接收方 | 无 |
| `record.task_id` | `TaskId \| None` | 关联任务 | `None` |
| `record.user_task_id` | `UserTaskId \| None` | 关联用户任务 | `None` |
| `record.trace_id` | `TraceId \| None` | 追踪号，同一请求的审计行使用同一个值 | `None` |
| `record.direction` | `str` | `in` / `out` / `internal` | 无 |
| `record.method` | `str \| None` | 协议方法或工具名 | `None` |
| `record.args_hash` | `Sha256 \| None` | 占位，忽略并由审计按脱敏后参数重算 | `None` |
| `record.args` | `dict[str, object] \| None` | 参数，未脱敏，审计内部脱敏 | `None` |
| `record.result` | `str` | `ok` / `error:<code>` / `denied` / `timeout` | 无 |
| `record.duration_ms` | `int \| None` | 处理耗时，非负整数 | `None` |
| `record.prev_hash` | `Sha256` | 占位，忽略并由审计覆盖 | 无 |
| `record.hash` | `Sha256` | 占位，忽略并由审计覆盖 | 无 |

层取值：

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `worker` | `str` | worker 适配器与进程层（SDK 事件、进程、会话、权限 / 提问请求） | `"worker"` |
| `mcp` | `str` | MCP 工具面 | `"mcp"` |
| `sched` | `str` | 调度核心 | `"sched"` |
| `ledger` | `str` | 任务账本 | `"ledger"` |
| `lead` | `str` | lead 触发与注入 | `"lead"` |
| `decision` | `str` | 人工决策（权限与原生提问的四档处理） | `"decision"` |
| `hub` | `str` | hub 内部其他固定部件（注册表、`WorkerProcessManager`、配置与生命周期） | `"hub"` |

方向与结果取值：

| 名称 | 类型 | 功能 | 默认值 |
| --- | --- | --- | --- |
| `in` | `str` | 从外部进入 hub 的传递 | `"in"` |
| `out` | `str` | 从 hub 发出的传递 | `"out"` |
| `internal` | `str` | hub 内部传递 | `"internal"` |
| `ok` | `str` | 成功 | `"ok"` |
| `denied` | `str` | 被规则或决策拒绝 | `"denied"` |
| `timeout` | `str` | 超时 | `"timeout"` |
| `error:<code>` | `str` | 失败，`<code>` 取 top_design 第 8 节的错误码 | 无 |

- 返回：`None`。返回只表示**已入队**，不表示已落盘；需要落盘保证时调用 `flush`（见 8.2）。
- 错误：`invalid_argument`（字段缺失、枚举非法、时间格式错、标量或整行配额超限）、`unavailable`（正在关闭或已锁存写盘故障）。
- 幂等：**不幂等**。同一内容重复 `emit` 会得到两行、两个 `seq`；去重由生产者按自己的幂等键判断，审计不猜。
- 备注：`validate_record` 不因 `args` 超过单行预算而拒绝整条记录，`shrink_args` 会把它压进预算；只有不可收缩字段超限或整行无法压进预算才返回 `invalid_argument`。`seq`、`prev_hash`、`hash`、`args_hash` 由审计覆盖；调用方即使填了也不生效。`args` 原样传入，脱敏在 `emit` 内完成；`actor` / `target` / `method` / `kind` 不参与脱敏，调用方有责任不把密钥放进这些字段。`result` 里不写正文；`args` 中的正文类字段默认只记哈希。

### 7.2 flush

```python
flush() -> Ack
```

- 参数：无。
- 返回：`Ack(ok = true)` 表示屏障之前**已入队**的行都已写入审计文件并 `fsync` 成功；`Ack(ok = false)` 的 `error.code` 为 `unavailable`，表示写盘故障或审计正在关闭，`error.details` 可含 `reason` 与 `first_seq`。
- 错误：不因写盘失败抛异常，统一由 `Ack.error` 表达；未预期的内部错误按实现约定抛 `AuditError`（`internal`），不改变已有文件内容。
- 幂等：**是**。重复调用只会多投一个屏障，不改变已有数据。
- 备注：`flush` 不排空屏障之后新入队的行，只保证「投屏障瞬间之前已取号并入队」的行。写线程上调用会自锁，属于实现错误。关闭流程必须先 `flush` 再释放锁（见 5.6）。

### 7.3 last_hash

```python
last_hash() -> Sha256
```

- 参数：无。
- 返回：当前**逻辑链尾**，即下一个 `emit` 将要写进 `prev_hash` 的值；文件为空或尚未接收任何记录时返回 `GENESIS`。
- 错误：无；关闭后仍返回最后已知的逻辑链尾。
- 幂等：天然幂等，只读。
- 备注：它可能包含仍在队列中、尚未写盘的行，也可能包含写盘故障时保留下来的失败批；**不能**用它判断最后一行是否已落盘，确认落盘要在 `flush` 返回 `ok = true` 后读文件。`last_hash` 不暴露 `last_durable_seq`。链在 `emit` 内接好（见 8.1），写线程只追加已规范化的行；测试用它断言逻辑链是否前进。

## 8. 调用时序

画图规则：参与者取自第 3 节结构图中的函数与资源；每张顺序图先写「过程 / 调用方 / 输入 / 输出」，图后编号步骤数与图中消息数相等；步骤写清输入来自哪一步、处理、输出。

### 8.1 emit

过程：一次记录投递；调用方：任一生产者部件；输入：`AuditRecord`；输出：入队完成（`None`）。

```mermaid
sequenceDiagram
    autonumber
    participant SRC as 生产者部件
    participant EMIT as emit
    participant VAL as validate_record
    participant RED as redact
    participant AHASH as args_hash
    participant SHRINK as shrink_args
    participant WS as chain_state
    participant NORM as normalize
    participant Q as record_queue

    SRC->>EMIT: emit(record)
    EMIT->>VAL: validate_record(record)
    VAL-->>EMIT: 通过或 invalid_argument
    EMIT->>RED: redact(record.args)
    RED-->>EMIT: 脱敏后的 args
    EMIT->>AHASH: args_hash(redacted_args)
    AHASH-->>EMIT: args_hash
    EMIT->>SHRINK: shrink_args(redacted_args)
    SHRINK-->>EMIT: 预算内 args
    EMIT->>WS: 加锁检查 closed/fault 并取 seq、prev_hash
    WS-->>EMIT: seq、prev_hash
    EMIT->>NORM: normalize(record, seq, prev_hash, 脱敏 args)
    NORM-->>EMIT: 规范行与 hash
    EMIT->>WS: 写回 last_seq、chain_tail（仍持锁）
    EMIT->>Q: put(QueuedRecord)
    Q-->>EMIT: 入队成功
    EMIT-->>SRC: 返回 None
    Note over EMIT,Q: 队列满时阻塞；关闭或已锁存 fault 时抛 unavailable，不静默丢弃
```

1. 生产者把一条 `AuditRecord` 交给 `emit`；记录里的 `seq` / `prev_hash` / `hash` / `args_hash` 只是占位，后续被覆盖。
2. `emit` 调 `validate_record(record)`，输入第 1 步的完整记录，校验必填字段、`layer` / `direction` / `result` 取值、时间格式、`schema_version`、`task_id` / `user_task_id` 与配额。
3. `validate_record` 返回「通过」或 `invalid_argument`；不通过时 `emit` 抛 `AuditError(invalid_argument)` 并结束，不取号、不入队。
4. `emit` 调 `redact(record.args)`，输入第 1 步记录里的参数，递归替换敏感键值与文本中的内联凭据。
5. `redact` 返回脱敏后的 `args` 副本，键名与命令形态保留。
6. `emit` 调 `args_hash(redacted_args)`，输入第 5 步的副本，按脱敏后、收缩前的参数计算摘要。
7. `args_hash` 返回 `Sha256`（`args` 为 `None` 时返回 `None`），`emit` 把它写入 `record.args_hash`。
8. `emit` 调 `shrink_args(redacted_args)`，输入第 5 步的副本，按单行 8 KiB 预算收缩。
9. `shrink_args` 返回预算内的 `args`（可能带 `_truncated` 等键），键名与受保护定位信息保留。
10. `emit` 进入链锁，检查 `closed` / `fault`，读取 `chain_state.last_seq` 与 `chain_tail`，得到 `seq = last_seq + 1` 与 `prev_hash = chain_tail`；锁保持到入队。
11. `chain_state` 返回 `seq` 与 `prev_hash`；若已关闭或已锁存故障，`emit` 在这一步转为抛 `unavailable`。
12. `emit` 调 `normalize(record, seq, prev_hash, 脱敏 args)`，输入第 1 步记录、第 10 步的序号与链头、第 9 步的收缩参数，规范化整条记录（不含 `hash`）并计算 `hash`。
13. `normalize` 返回规范行（含 `hash`）与 `hash` 值。
14. `emit` 把 `seq` 与 `hash` 写回 `chain_state`：`last_seq = seq`、`chain_tail = hash`；仍在链锁内。
15. `emit` 把 `QueuedRecord(seq, 规范行, size_bytes, enqueued_at)` 放入 `record_queue`；这是唯一可能阻塞的一步。
16. `record_queue` 返回入队成功；取号与入队在同一临界区，入队顺序就是 `seq` 顺序。
17. `emit` 把 `None` 返回给生产者；此时记录只在内存，尚未落盘。

### 8.2 flush

过程：一次屏障等待；调用方：装配层、测试或关闭流程；输入：无；输出：`Ack`。写盘失败路径见 8.4。

```mermaid
sequenceDiagram
    autonumber
    participant OPS as 装配层 / 测试 / 关闭流程
    participant FLUSH as flush
    participant Q as record_queue
    participant WRITER as write_loop
    participant FILE as 审计文件

    OPS->>FLUSH: flush()
    FLUSH->>Q: put(FlushBarrier)
    Q-->>FLUSH: 屏障已入队
    FLUSH->>WRITER: 唤醒写线程
    WRITER->>Q: 取出屏障之前的行与屏障
    Q-->>WRITER: 行序列与屏障
    WRITER->>FILE: append(行序列) 并 flush/fsync
    FILE-->>WRITER: 落盘成功
    WRITER->>FLUSH: barrier 置 ok
    FLUSH-->>OPS: Ack(ok=true)
```

1. 装配层、测试或关闭流程调 `flush()`；调用前它们已经完成需要覆盖的 `emit`。
2. `flush` 在链锁内把 `FlushBarrier` 投到 `record_queue` 尾部，位置在所有已经取号的记录之后。
3. `record_queue` 接受屏障并返回「已入队」。
4. `flush` 唤醒 `write_loop`，避免写线程空等。
5. `write_loop` 从队列取出屏障之前的规范行与屏障；屏障之前没有行时直接处理屏障。
6. `record_queue` 返回本批行序列与屏障对象。
7. `write_loop` 把行序列追加到审计文件并对文件 `fsync`；批的行数与时机属于内部实现，不构成对外承诺。
8. 审计文件返回落盘成功。
9. `write_loop` 把 `barrier` 置为 `ok = true`，唤醒等待者。
10. `flush` 读到结果，把 `Ack(ok = true)` 返回给调用方；屏障之后新入队的行不在本次保证范围。

### 8.3 last_hash

过程：一次链尾读取；调用方：写线程、测试或诊断；输入：无；输出：逻辑链尾 `Sha256`。

```mermaid
sequenceDiagram
    autonumber
    participant OPS as 调用方
    participant LH as last_hash
    participant WS as chain_state

    OPS->>LH: last_hash()
    LH->>WS: 加锁读 chain_tail
    WS-->>LH: Sha256（空流为 GENESIS）
    LH-->>OPS: Sha256
```

1. 调用方（测试或诊断）调 `last_hash()`，输入是当前链状态。
2. `last_hash` 在链锁内从 `chain_state` 读 `chain_tail`，不加写锁、不改状态。
3. `chain_state` 返回当前 `Sha256`；空流时是 `GENESIS`。
4. `last_hash` 把这个值原样返回给调用方；它可能包含已入队但尚未写盘的行，不能据此判断落盘成功（见 7.3）。

### 8.4 写盘失败

过程：一次追加失败与故障暴露；调用方：写线程内部触发；输入：屏障之前的规范行；输出：`Ack(ok = false)` 与锁存故障。

```mermaid
sequenceDiagram
    autonumber
    participant OPS as 装配层 / 测试 / 关闭流程
    participant FLUSH as flush
    participant WRITER as write_loop
    participant FILE as 审计文件
    participant WS as chain_state
    participant LOG as 应用日志

    WRITER->>FILE: append(屏障前规范行) 并 flush/fsync
    FILE-->>WRITER: OSError
    WRITER->>WS: 锁存 fault（code=unavailable、first_seq、错误摘要）
    WRITER->>LOG: error（seq 范围与错误摘要，不含正文）
    WRITER->>FLUSH: barrier 置 error=unavailable（失败批仍留在内存）
    FLUSH-->>OPS: Ack(ok=false, error.code=unavailable)
    Note over OPS,FLUSH: 之后 emit 抛 unavailable，之后 flush 返回同一错误；兜底与跨重启补写不在本期
```

1. `write_loop` 在正常路径中把屏障之前的规范行追加到审计文件并尝试 `fsync`；输入来自 8.2 的第 5、6 步。
2. 审计文件返回 `OSError`（磁盘满、权限或只读挂载等）。
3. `write_loop` 在 `chain_state` 锁存 `AuditFault`：`code = unavailable`、失败批的首个 `seq`、错误摘要；失败批与队列中的后续行保留在内存，不静默丢弃。
4. `write_loop` 通过应用日志记录一条 error，只带 `seq` 范围、行数与错误类别，不带正文与密钥。
5. `write_loop` 把当前及待处理屏障置为 `error = ErrorEnvelope(unavailable, ...)`，把错误结果交给等待中的 `flush`。
6. `flush` 返回 `Ack(ok = false, error = ErrorEnvelope(unavailable, ...))` 给调用方；之后的 `emit` 抛 `unavailable`，之后的 `flush` 返回同一错误。

## 9. 处理流程

### 9.1 emit 入口

```mermaid
flowchart TD
    A["生产者调 emit(record)"] --> B{"字段、枚举、时间与配额合法？"}
    B -- 否 --> E1["抛 invalid_argument，未取号"]
    B -- 是 --> C["redact(args)"]
    C --> D["args_hash(脱敏 args)"]
    D --> E["shrink_args 到 8 KiB 预算"]
    E --> F{"链锁内：hub 已关闭或已锁存 fault？"}
    F -- 关闭 --> E2["抛 unavailable"]
    F -- 故障 --> E2
    F -- 否 --> G["分配 seq、取 prev_hash、normalize 并算 hash，写回链状态"]
    G --> H{"队列有空位？"}
    H -- 否 --> I["阻塞等待空位；关闭或 fault 时转 unavailable"]
    I --> H
    H -- 是 --> J["放入 QueuedRecord（仍在链锁内）"]
    J --> K["返回 None（入队完成）"]
```

队列满时 `emit` 阻塞而不丢弃；关闭或已锁存故障时抛 `unavailable`。行在进程崩溃时可能只留在内存，调用方未收到 `flush` 成功保证。

### 9.2 写线程一轮与失败

```mermaid
flowchart TD
    A["write_loop 等待队列或屏障"] --> B{"队列有可处理项？"}
    B -- 否 --> A
    B -- 是 --> C["取出屏障之前的规范行与屏障"]
    C --> D["追加到审计文件并 fsync"]
    D --> E{"成功？"}
    E -- 否 --> F["锁存 fault，保留失败批，日志上报，唤醒屏障并置 error"]
    F --> G["停止取新行，等待关闭"]
    E -- 是 --> H["更新 last_written_seq / last_durable_seq，屏障置 ok"]
    H --> I{"收到关闭？"}
    I -- 否 --> A
    I -- 是 --> J["关闭文件、释放锁、线程退出"]
    G --> I
```

失败批与队列中的后续行保留在内存；本期不做兜底文件与跨重启补写，只显式暴露失败（见 5.6 与 8.4）。

### 9.3 启动与关闭

```mermaid
flowchart TD
    A["装配层启动审计"] --> B["解析配置，建 state/audit/（0700），取 writer.lock"]
    B --> C{"锁被占？"}
    C -- 是 --> X["返回 conflict，拒绝启动"]
    C -- 否 --> D{"audit.jsonl 存在？"}
    D -- 否 --> E["空流：last_seq=0，chain_tail=GENESIS"]
    D -- 是 --> F["定位最后一条完整行"]
    F --> G{"尾部状态？"}
    G -- 不完整半行 --> H["ftruncate 到最后完整行并 fsync，记日志"]
    G -- 完整但 hash/seq 不连续 --> Y["拒绝启动：交人工处理"]
    G -- 完整且连续 --> I["恢复 chain_tail、last_seq"]
    E --> J["启动 write_loop"]
    H --> I
    I --> J
    J --> K["装配层按顺序启动其余部件"]
    K --> L["关闭：其余部件先停，审计最后置 closed 并投屏障"]
    L --> M["等待屏障之前的行写入并 fsync"]
    M --> N{"成功？"}
    N -- 是 --> O["关闭文件、释放锁、线程退出"]
    N -- 否 --> P["按 8.4 显式返回错误，仍关闭文件并释放锁"]
    O --> Q["审计关闭完成"]
    P --> Q
```

## 10. 审计

本章写「本组件生产什么审计记录」的契约。审计自身是落点，**不为自己写审计**：启动、尾部修复、写盘失败与关闭都只写应用日志或接口错误，不调用 `emit`，否则会递归并污染链。

字段填写责任（字段沿用 top_design 5.23，不增删）：

| 字段 | 生产者填写 | `emit` 处理 | 说明 |
| --- | --- | --- | --- |
| `ts` | 必填，ISO 8601 UTC 毫秒 | 只校验，不重排 | 事件时间，不是落盘时间 |
| `seq` | 占位 | 覆盖为链锁内分配的序号 | 本审计文件内递增，缺口可疑 |
| `schema_version` | 必填 `1` | 校验必须为 `1` | 其他值拒绝 |
| `layer` | 必填，七层之一 | 校验枚举 | `worker` / `mcp` / `sched` / `ledger` / `lead` / `decision` / `hub` |
| `kind` | 必填，层内事件名 | 校验非空与长度 | 见下方分层表 |
| `actor` | 必填，发起方 | 校验非空与长度 | 记录内容，不用于授权 |
| `target` | 必填，接收方 | 校验非空与长度 | 记录内容 |
| `task_id` | 可选，关联任务号 | 校验正整数或 `None` | 不查任务是否存在 |
| `user_task_id` | 可选，关联用户任务号 | 校验正整数或 `None` | 不查用户任务是否存在 |
| `trace_id` | 可选，追踪号 | 校验格式与长度 | 同一请求的审计行共用 |
| `direction` | 必填，`in` / `out` / `internal` | 校验枚举 | 传递方向 |
| `method` | 可选，方法或工具名 | 校验长度 | 如 `tools/call`、`approval/request`、`lead/inject` |
| `args_hash` | 占位 | 按脱敏后、收缩前的 `args` 重算 | 调用方填值不生效 |
| `args` | 可选，未脱敏参数 | 脱敏、算摘要、按 8 KiB 收缩 | 保留脱敏后的参数 |
| `result` | 必填，`ok` / `error:<code>` / `denied` / `timeout` | 校验形态 | `<code>` 取 top_design 第 8 节的错误码 |
| `duration_ms` | 可选，非负整数 | 校验范围 | 不与 `ts` 差值互校 |
| `prev_hash` | 占位 | 覆盖为链尾哈希 | 首行为 `GENESIS` |
| `hash` | 占位 | 按 5.2 公式计算 | 本行哈希 |

各层典型 `kind` 与记录内容（生产者填写，审计只校验形态）：

| `layer` | 生产部件 | 传递内容 | 典型 `kind` 与记录字段 |
| --- | --- | --- | --- |
| `worker` | worker 适配器、`WorkerProcessManager` | SDK 事件；进程启动 / 恢复 / 结束；轮次 / 空闲 / 丢失；`approval/request`、`user-question/ask` 与 `can_use_tool` | 如 `worker.open`、`worker.resume`、`worker.prompt`、`worker.stop`、`worker.round`、`worker.idle`、`worker.lost`、`worker.approval`、`worker.question`；记运行时、会话、任务、方向、脱敏参数、结果与耗时；prompt 正文默认只记哈希与长度 |
| `mcp` | MCP 工具面 | `tools/list`、`tools/call`（`task.*`、`ask.*`、`agent.list`、`user_task.open`、`user_task.finish`） | `tools/list`、`tools/call`；记调用方身份、工具名、脱敏参数、返回状态、耗时 |
| `sched` | 调度核心 | worker 复用 / 恢复 / 创建请求、任务入队、占用、下发、回收 / 休眠、超时 | 如 `sched.submit`、`sched.dispatch`、`sched.resume`、`sched.reclaim`、`sched.release`、`sched.fail`、`sched.block`、`sched.timeout`、`sched.round`、`sched.lost`；记任务号、`agent_id`、`profile`、workspace、状态、原因 |
| `ledger` | 任务账本 | 用户任务与子任务的状态迁移、结果 | 如 `open_user_task`、`finish_user_task`、`create_task`、`transition`、`attach_result`、`append_lead_trigger`、`mark_lead_trigger_delivered`（kind 取账本接口名）；记 `task_id` / `user_task_id`、前后状态、原因 |
| `lead` | 调度核心、`LeadInjector` | 状态变化触发的写入；lead 插件握手、`lead/inject` 与 `LeadDelivery` | 如 `lead.trigger.write`、`lead.hello`、`lead.inject`、`lead.delivery`；记 lead 运行时、`lead_id`、`user_task_id`、`task_id`、触发 `kind`、`trigger_seq`、accepted / unavailable |
| `decision` | `PendingDecisionLayer`（worker 适配器）、MCP 工具面 | 权限与原生提问的四档处理、`allow_always`、超时 | 如 `decision.permission`、`decision.question`；记任务号、工具、档位、`decision_source`、理由与耗时 |
| `hub` | 注册表、`WorkerProcessManager`、装配层 | 注册、占用、释放、离线；进程启动 / 结束 / 孤儿清理；配置装载、启动恢复与连接关闭 | 如 `registry.register`、`registry.occupy`、`registry.release`、`registry.offline`、`hub.start`、`hub.recover`、`hub.stop`、`hub.process_start`、`hub.process_exit`、`hub.process_sweep`；记 `agent_id`、状态、原因与计数 |

规则：

- **成功才写业务记录**：组件在成功改变状态或完成一次信息传递后投递一条；失败由调用方按自己层记（例如 MCP 工具面对每次 `tools/call` 记一条带 `error:<code>` 的记录），避免同一次失败出现两条视角不同的记录。
- **只读调用不额外写**：`task.status`、`agent.list` 这类读取本身不额外记录；它们的调用已经由 `mcp` 层的 `tools/call` 覆盖。
- **正文默认不进审计**：`prompt`、`text`、`body`、`content`、`request` 等正文类字段只留哈希与长度；本期没有全文模式（见 1.2）。
- **保留可定位信息**：路径、命令、`diff` 摘要保留；命令里的内联凭据按正则打码。
- **失败也留痕，但不由审计补写**：`emit` 自身失败（`invalid_argument`）由调用方决定是否写应用日志；审计不替生产者补一条「审计写入失败」的审计，避免递归。
- **不写模型原始输出**：只记哈希、长度与最终 `result`；要看内容去任务结果或任务账本。
- **层归属**：SDK 事件与进程 / 会话 / 权限 / 提问请求记 `worker` 层；lead 触发写入、插件握手与注入记 `lead` 层；权限 / 原生提问的四档决策（含 `allow_always` 与超时）记 `decision` 层；调度核心其余动作记 `sched` 层；注册表、`WorkerProcessManager` 与 hub 生命周期记 `hub` 层；同一传递只记一条，不重复记（见 13.1）。不再有 ACP 协议帧层。

## 11. 测试要点

| 层次 | 用例 |
| --- | --- |
| 校验 | 缺字段、`layer` 非法、`direction` 非法、时间格式错、`duration_ms` 为负、`schema_version` 非 1、`task_id` / `user_task_id` 非正整数都返回 `invalid_argument` |
| 规范与链 | 键序不同的同一对象得到同一规范字节与同一 `hash`；首行 `prev_hash = GENESIS`；改一字节、删一行、插一行、换两行都会让下一行的 `prev_hash` / 重算 `hash` 对不上；非 ASCII 不转义 |
| 脱敏与摘要 | `password` / `token` / `authorization` / `cookie` 等键值变 `<redacted>` 且键名保留；`Bearer`、URL 带密码、常见令牌前缀、命令行内联 `TOKEN=` 被打码；正文类键只留哈希与长度；`args_hash` 按脱敏后、收缩前的参数计算；路径与命令保留 |
| 单行 8 KiB | 超限 `args` 被收缩而不是拒绝整条记录；收缩后 `args` 仍保留键名与哈希；`_truncated` 出现；不可收缩字段超限返回 `invalid_argument` |
| `seq` | 连续递增；并发 `emit` 时 `seq` 唯一且顺序与入队一致；崩溃后从最后一条完整行恢复；半行在启动时截掉；完整行不连续时拒绝启动 |
| 队列与 `emit` | 入队即返回；队列满时阻塞并在关闭或故障时转 `unavailable`；关闭时阻塞的生产者收到 `unavailable`；故障锁存后 `emit` 抛 `unavailable` |
| `flush` | 返回 `Ack(ok = true)` 时屏障之前的行可被独立只读消费者读到；屏障之后新入队的行不在保证范围；重复调用不重复写；写盘失败返回 `Ack(ok = false, error.code = unavailable)` |
| `last_hash` | 空流返回 `GENESIS`；随 `emit` 前进；包含已入队未写盘的行；写入失败后仍返回逻辑链尾；重启后从末行恢复 |
| 写盘失败 | 注入追加或 `fsync` 失败：锁存故障、失败批保留在内存、应用日志有 `seq` 范围与错误摘要、`flush` 返回错误、后续 `emit` 抛 `unavailable`；不假装成功、不静默丢弃 |
| 启动与关闭 | 装配层按「审计最先启、最后停」验证；关闭时先停生产者再 `flush`；锁被占用返回 `conflict`；关闭后 `emit` 抛 `unavailable` |
| 权限边界 | 只有进程内固定部件能调 `emit`；不开放 MCP 查询、不提供查询命令行、不开端口；文件 `0600`、目录 `0700`；审计不写自己的审计 |
| 分层 | `worker` 记录 SDK 事件、进程启动 / 退出、轮次 / 空闲 / 丢失、`approval/request`、`user-question/ask` 与 `can_use_tool`；`lead` 记录 lead 插件握手、`lead/inject` 与 `LeadDelivery`；`decision` 记录四档决策、`allow_always` 与超时；`hub` 记录注册表与 `WorkerProcessManager` 动作；旧 `acp` 层值被拒绝；不再出现 ACP 协议帧 kind |
| 契约 | 三个接口返回类型与 top_design 6.7 一致；`AuditRecord` 字段与 top_design 5.23 一致；错误码只来自 top_design 第 8 节 |

## 12. 覆盖与对应

### 12.1 与 structure.md 的对应

| structure.md 的部件或链路 | 本文对应 |
| --- | --- |
| 审计原则：每次信息传递留痕、只记不改、不参与业务判定、不用于重建状态 | 1.1、5.6、10 |
| 记录层面：worker（SDK 事件 / 进程 / 会话 / 权限与提问请求）、MCP 工具面、调度核心、任务账本、lead 触发与插件注入、人工决策、hub 生命周期与进程管理 | 5.5、10 |
| 脱敏与边界：密钥 / 令牌 / 密码替换、prompt 与工具参数正文默认只记哈希、直接读 JSON Lines | 5.4、5.7、10 |
| 写入路径：只追加 JSON Lines、每行 `prev_hash` / `hash` 链、与 SQLite 分开 | 5.1、5.2、8.1、8.2 |
| 写盘失败：不静默丢失记录；具体降级方式见 proposal | 1.2、5.6、8.4、13.2 |
| 只读追溯：不开放 MCP 查询；保留期、轮转、校验与兜底见 proposal | 1.2、5.7、7.3、13.2 |
| 启动与关闭顺序：审计最先启动、最后关闭 | 5.6、9.3 |

### 12.2 与 top_design.md 的对应

| top_design 的条目 | 本文 | 说明 |
| --- | --- | --- |
| 6.7 `emit(record: AuditRecord) -> None` | 7.1、8.1 | 一致；明确 `seq` / `prev_hash` / `hash` / `args_hash` 被覆盖、返回只代表入队 |
| 6.7 `flush() -> Ack` | 7.2、8.2 | 一致；补充屏障范围与写盘失败时的 `Ack(ok = false)` |
| 6.7 `last_hash() -> Sha256` | 7.3、8.3 | 一致；澄清是逻辑链尾、不保证落盘 |
| 5.23 `AuditRecord` 字段 | 7.1、10 | 一致；含 `user_task_id`；层取值为 `worker` / `mcp` / `sched` / `ledger` / `lead` / `decision` / `hub` |
| 5.23 内部字段的覆盖责任 | 7.1、8.1 | `emit` 覆盖 `seq` / `prev_hash` / `hash`，并按脱敏参数重算 `args_hash` |
| 9 审计单行 8 KiB、参数超限只留哈希与键名 | 5.3 | 一致；`args` 收缩不拒绝整条记录 |
| 6.7 本期不开放 MCP 查询、不提供查询 CLI、不实现轮转 / 保留期 / 完整性校验 / 写盘失败兜底 | 1.2、5.7、7.3 | 一致；均列为非本期或留给 proposal |

### 12.3 函数覆盖表

| 函数 / 元素 | 出现的图或流程 |
| --- | --- |
| `emit` / `validate_record` / `redact` / `args_hash` / `shrink_args` / `normalize` / `record_queue` | 3、8.1、9.1 |
| `flush` / `write_loop` / 审计文件 | 8.2、8.4、9.2 |
| `last_hash` / `chain_state` | 8.3、9.1、9.2 |
| 启动尾部处理 / 关闭 | 5.6、9.3 |
| 写盘失败与故障暴露 | 5.6、8.4、9.2 |

### 12.4 与上游文档的差异

**已按 golden 对齐**：

- `AuditRecord` 字段与 top_design 5.23 完全一致，包含 `user_task_id`；`layer` 取 `worker` / `mcp` / `sched` / `ledger` / `lead` / `decision` / `hub`，不再包含旧的 `acp` / `proc` / `event` 层；记录内容覆盖 SDK 事件、worker 进程 / 会话、权限与原生提问请求、lead 插件握手与注入，不再有 ACP 协议帧。
- 接口严格按 top_design 6.7，只保留 `emit` / `flush` / `last_hash`；旧设计中的写批、写盘失败重放、查询与完整性校验不作为本期接口，已移到 1.2 的非本期说明。
- 记录范围、脱敏与正文哈希按 structure 的审计表执行；写盘失败的最低行为按「显式暴露、不静默丢弃」写明，兜底方案明确为未定、非本期。
- 重复调用表、任务状态、持久化表与错误码均未新增；审计不写 SQLite，持久化只落在 `state/audit/` 文件。

**low design 补充（golden 未规定、由本文确定）**：

- 单文件命名 `state/audit/audit.jsonl`、单写者锁 `state/audit/writer.lock`、首行 `GENESIS` 常量与链哈希公式、`args_hash` 公式；
- 规范化序列化的细节、脱敏键名与文本正则清单、正文类键清单、`args` 收缩步骤、标量字段长度约束；
- 单写线程加内存有界队列的内部结构、写线程失败时锁存 `AuditFault` 的最小降级行为；
- 内部异常类型 `AuditError` 与 `flush` 失败时通过 `Ack.error` 映射 `unavailable`；
- `lead` 触发写入、lead 插件握手与注入统一记 `lead` 层；SDK 事件与进程 / 会话 / 权限与提问请求记 `worker` 层；调度核心其余动作记 `sched` 层（golden 的分层表与调度职责有交叠，见 13.1）。

**剩余问题**：

- 写盘失败后的兜底与恢复形态尚未确定，见 13.2；本期只有显式错误。
- 审计文件的增长管理、只读查询与完整性校验的后续形态依赖 proposal 的推进，见 13.2。

## 13. 未决问题

### 13.1 已决策

- **接口与字段（按 golden）**：本期只有 `emit` / `flush` / `last_hash`；`AuditRecord` 字段与层取值严格按 top_design 5.23；`seq` / `prev_hash` / `hash` / `args_hash` 由审计覆盖或重算。理由：对外接口以 top_design 6.7 为准，详情在本文，避免设计文档各自扩张接口。
- **在 `emit` 内算链**：`emit` 在链锁内分配 `seq`、算 `prev_hash` 与 `hash`、更新链状态并入队；写线程只追加已规范化的行。这样入队顺序、`seq` 顺序与链顺序一致，`last_hash` 返回的逻辑链尾包含已入队未写盘的行。代价是 `emit` 需要持有链锁做规范化与哈希计算，但换来了 `flush` 屏障与链尾的一致性。
- **单写者与串行追加**：一个写线程、一把链锁、一份文件的只追加模型；启动时取单写者锁，第二个 hub 返回 `conflict`。理由：两个写者交叉追加会破坏链；串行写让每批写入与屏障语义简单。
- **启动尾部处理**：只检查末尾一行能否续链；不完整半行截断后继续；完整行 `hash` 或 `seq` 不连续则拒绝启动并交人工处理。不做全量校验。理由：半行是崩溃的预期残留，完整行不连续更像删改，静默截断会销毁证据。
- **`last_hash` 是逻辑链尾**：不等于已落盘位置；`flush` 成功才代表屏障前的行已 `fsync`。理由：与 `emit` 入队即返回的语义一致，调用方不会把「逻辑前进」误当成「已持久化」。
- **脱敏与正文默认哈希**：敏感键值与内联凭据替换为 `<redacted>`；正文类键只留哈希与长度；`args_hash` 按脱敏后、收缩前的参数计算；路径、命令、摘要保留用于定位。理由：审计要能定位问题，但不能把密钥与正文落进文件。
- **单行 8 KiB 收缩**：`args` 超限时逐级换成哈希与键名，不拒绝整条记录；只有不可收缩字段或整行仍超限才报 `invalid_argument`。理由：拒绝整条记录会丢事件，收缩仍保留可定位信息。
- **写盘失败的最低行为**：锁存故障，失败批与队列保留在内存，应用日志与 `flush` 的 `Ack` 显式报错，后续 `emit` 抛 `unavailable`；不做兜底与自动恢复。理由：本期不能用静默丢弃换取简单；具体降级方式留给 proposal 决定。
- **业务回滚边界**：业务先提交、再投审计；审计失败不回滚业务、不反过来改变任务判定；审计不用于重建状态。理由：审计是观察设施，不是业务真相源。
- **层归属**：SDK 事件与进程 / 会话 / 权限与提问请求记 `worker` 层，lead 触发写入、插件握手与注入记 `lead` 层，权限 / 原生提问决策记 `decision` 层，调度核心其余动作记 `sched` 层，注册表、`WorkerProcessManager` 与 hub 生命周期记 `hub` 层；同一传递只记一条。理由：structure 的分层表把「worker」「人工决策」「lead 触发与注入」「hub」列为独立行，分别记入可避免重复；不再使用 ACP 协议帧层。
- **只读追溯方式**：只通过直接读 `state/audit/audit.jsonl` 追溯；不开放 MCP 查询、不提供命令行、不开放 socket。理由：本期不新增查询面，文件权限作为边界。

### 13.2 仍未决

- **写盘失败兜底方案**：本期只锁存故障并显式上报；后续是在内存重试、落兜底文件、跨重启补写，还是停机等人工介入，尚未确定（proposal 第 4、5 节）。当前行为已满足「不静默丢失」的最低要求，但进程退出后内存中的失败批与队列仍然会消失；如何让这类记录跨重启保留需要先改 structure 与 top_design。
- **审计失败的可见路径**：当前失败通过应用日志、`flush` 的 `Ack.error` 与后续 `emit` 的 `unavailable` 暴露；是否需要把审计失败作为一条 lead 触发或其他显式通知报给 lead / 运行维护者，尚未确定，也涉及「审计不写自己审计」的递归边界。
- **审计文件增长**：本期是单文件只追加，没有轮转与保留期；长期运行的容量控制由人工处理还是由后续 proposal 的按日 / 按大小轮转接管，尚未确定。
- **只读查询与完整性校验的后续形态**：直接读文件之外是否提供命令行、过滤参数、校验报告与保留期，top_design 第 12 节列为 low design 问题；本期明确不做，后续形态未定。
- **全文模式与脱敏清单**：`audit.payload = "full"` 不在本期；未来打开全文时如何审批、如何限定期限、脱敏键名与正则清单是否配置化，尚未确定。
- **同一 OS 用户下的读取**：`0600` 只挡其他 OS 用户；同一用户的其他进程仍可读审计文件。是否需要应用层加密或更强的隔离，本期不做，尚未决定。
- **SDK 事件与 lead 握手的字段映射**：DSH / Claude 各类 SDK 事件的 `method` 与 `args` 字段、`LeadHello` 的协议版本 / 重连记录、`WorkerProcessManager` 进程事件的 kind 与计数口径，尚未与 [runtime_adapters.md](runtime_adapters.md) 和 [process_manager.md](process_manager.md) 逐项对齐；本文只固定层、脱敏与链规则。

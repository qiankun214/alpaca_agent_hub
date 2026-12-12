"""SQLite 持久化。

表结构（先定契约，实现随里程碑补齐）：

- ``agents``：name(PK)、adapter、role、created_at
- ``sessions``：session_id(PK)、agent、state、updated_at
- ``tasks``：task_id(PK)、room、creator、assignee、prompt、status、result、created_at、updated_at
- ``rooms``：room_id(PK)、name、created_at
- ``room_members``：room_id、agent，联合主键
- ``messages``：seq(PK 自增)、room、sender、kind、text、requires_reply、refs、ts
- ``mentions``：mention_id(PK)、room、sender、target、message_seq、deadline、status
- ``events``：event_id(PK 自增)、session_id、kind、payload、ts

写入统一走单个连接并在事务里完成；读多写少，暂不引入连接池。
"""

from __future__ import annotations

SCHEMA_VERSION = 1

"""工具目录：上行通道的全部入口。

第一批工具（签名先定，实现随里程碑补齐）：

- ``room.list()``：列出我所在的房间；
- ``room.history(room, since_seq, limit)``：增量拉取消息；
- ``room.post(room, text, recipients, requires_reply)``：发消息，@ 即创建待办；
- ``room.reply(mention_id, text)``：闭环一条 @；
- ``room.next(timeout_seconds)``：长轮询取未读，运行中 Agent 的拉取入口；
- ``task.create(assignee, prompt, room)``：派活；
- ``task.status(task_id)``、``task.cancel(task_id)``、``task.complete(task_id, result)``。

约定：工具结果里必须带 ``unread`` 快照，保证运行中的 Agent 每次调用都能顺带收信。
"""

from __future__ import annotations

TOOL_NAMES: tuple[str, ...] = (
    "room.list",
    "room.history",
    "room.post",
    "room.reply",
    "room.next",
    "task.create",
    "task.status",
    "task.cancel",
    "task.complete",
)

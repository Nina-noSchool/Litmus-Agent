"""代理自身维护的任务清单（Claude Code 的 TodoWrite 模式）。

对于多步工作，代理一次性写出完整清单，
然后在任务从 pending 推进到 in_progress 再到 done 时重写它。清单
在会话期间存于进程内存；每次重写的结果自带 [system-reminder]
标记——最新状态随工具结果**尾部追加**（ADR-034：system 不再逐轮
重拼清单，保护 prompt 缓存前缀），模型在变化时刻看到最新状态，
而不必从旧的工具结果中重新翻找。

子代理与父代理共享同一份清单：它们拿到的是父代理的工具实例，
但不含 `agent`。Claude Code 会给每个子代理一份自己的清单；
正因共享一份，整套模式才能塞进这么小的文件里。
"""

from typing import ClassVar

from .base import Tool

_VALID_STATUS = ("pending", "in_progress", "done")


# reminder_text: [system-reminder] 渲染（ADR-034，纯函数——直测不经 execute）
def reminder_text(tasks: list[dict]) -> str:
    """任务清单的 [system-reminder] 渲染：最新状态 + 固定尾部说明。

    空清单 = cleared 形态。execute 与测试共用此纯函数（无 execute 相邻
    的形态是扫描器唯一放行的——ADR-033 注记延续）。
    """
    if not tasks:
        return "[system-reminder] task list cleared."
    body = "\n".join(
        f"{i}. [{t['status']}] {t['content']}" for i, t in enumerate(tasks, 1)
    )
    return "[system-reminder] task list updated (the latest state):\n" + body


class TodoWriteTool(Tool):
    name = "todo_write"
    description = (
        "Manage the session task checklist. Pass the complete list every time; it fully "
        "replaces the old one. Use it to plan multi-step work: write the list up front, "
        "keep one task in_progress while you work on it, and mark it done the moment it "
        "finishes. Each update returns the full list as a system reminder; the system "
        "prompt stays stable to protect prompt caching (ADR-034)."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "tasks": {
                "type": "array",
                "description": "The full checklist, in order. Replaces the current list; pass [] to clear it.",
                "items": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "What needs to be done, one line",
                        },
                        "status": {
                            "type": "string",
                            "enum": list(_VALID_STATUS),
                            "description": "pending, in_progress, or done",
                        },
                    },
                    "required": ["content", "status"],
                },
            },
        },
        "required": ["tasks"],
    }

    # __init__: 初始化空任务清单
    def __init__(self):
        self._tasks: list[dict] = []

    # execute: 校验并整体替换任务清单，出错时不改动旧清单
    def execute(self, tasks: list) -> str:
        if not isinstance(tasks, list):
            return "Error: tasks must be a list of {content, status} objects"
        checked = []
        for i, t in enumerate(tasks, 1):
            content = t.get("content") if isinstance(t, dict) else None
            if not isinstance(content, str) or not content.strip():
                return f"Error: task {i} needs a non-empty 'content' string"
            status = t.get("status")
            if status not in _VALID_STATUS:
                return f"Error: task {i} has invalid status {status!r} (use pending, in_progress, or done)"
            checked.append({"content": content.strip(), "status": status})
        # 替换前先校验一切，这样出错时旧清单保持不变
        self._tasks = checked
        return reminder_text(checked)

    # render: 以文本形式呈现清单，经 [system-reminder] 随工具结果尾部追加
    def render(self) -> str:
        """以文本形式呈现清单（ADR-034：尾部追加形态，前缀稳定）。"""
        return "\n".join(f"{i}. [{t['status']}] {t['content']}" for i, t in enumerate(self._tasks, 1))
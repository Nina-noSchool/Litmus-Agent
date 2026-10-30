"""代理自身维护的任务清单（Claude Code 的 TodoWrite 模式）。

对于多步工作，代理一次性写出完整清单，
然后在任务从 pending 推进到 in_progress 再到 done 时重写它。清单
在会话期间存于进程内存，Agent 每轮都会把它重新注入
系统上下文（见 agent._full_messages），因此模型
始终基于当前状态工作，而不必从旧的工具结果中
重新翻找。

子代理与父代理共享同一份清单：它们拿到的是父代理的工具实例，
但不含 `agent`。Claude Code 会给每个子代理一份自己的清单；
正因共享一份，整套模式才能塞进这么小的文件里。
"""

from typing import ClassVar

from .base import Tool

_VALID_STATUS = ("pending", "in_progress", "done")


class TodoWriteTool(Tool):
    name = "todo_write"
    description = (
        "Manage the session task checklist. Pass the complete list every time; it fully "
        "replaces the old one. Use it to plan multi-step work: write the list up front, "
        "keep one task in_progress while you work on it, and mark it done the moment it "
        "finishes. The current list is re-shown in the system context every round."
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
        if not checked:
            return "Task list cleared."
        return "Task list updated:\n" + self.render()

    # render: 以文本形式呈现清单，供注入系统上下文
    def render(self) -> str:
        """以文本形式呈现清单；Agent 会把它注入系统上下文。"""
        return "\n".join(f"{i}. [{t['status']}] {t['content']}" for i, t in enumerate(self._tasks, 1))
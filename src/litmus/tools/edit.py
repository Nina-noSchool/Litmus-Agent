"""基于"精确查找并替换"的文件编辑（Claude Code 的关键创新）。

核心思路：不让模型整体重写文件或提交行号补丁，
而是让其指定要查找的*精确*子串与替换文本。该子串
必须在文件中恰好出现一次，从而消除歧义，让编辑
安全且可审查。
"""

import difflib
from pathlib import Path
from typing import ClassVar

from ..checkpoints import record as _record_checkpoint
from . import mtimetrack
from .base import Tool, resolve_tool_path

# 追踪本次会话被改动的文件，供 /diff 命令使用
_changed_files: set[str] = set()


class EditFileTool(Tool):
    name = "edit_file"
    description = (
        "Edit a file by replacing an exact string match. "
        "old_string must appear exactly once in the file for safety. "
        "Include enough surrounding context to ensure uniqueness."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Path to the file to edit",
            },
            "old_string": {
                "type": "string",
                "description": "Exact text to find (must be unique in file)",
            },
            "new_string": {
                "type": "string",
                "description": "Replacement text",
            },
        },
        "required": ["file_path", "old_string", "new_string"],
    }

    # execute: 精确替换唯一匹配的 old_string，返回统一 diff
    def execute(self, file_path: str, old_string: str, new_string: str) -> str:
        from .base import FILE_MUTATION_LOCK

        try:
            with FILE_MUTATION_LOCK:
                p = resolve_tool_path(file_path)
                if not p.exists():
                    return f"Error: {file_path} not found"

                # 写路径竞态防护（T1.4）：盘上 mtime 与读时基线不符 = 有人动过，拒绝
                blocked = mtimetrack.check(p)
                if blocked:
                    return blocked

                try:
                    content = p.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    return f"Error: {file_path} is not a UTF-8 text file (edit_file only edits text files)"
                occurrences = content.count(old_string)

                if occurrences == 0:
                    preview = content[:500] + ("..." if len(content) > 500 else "")
                    return (
                        f"Error: old_string not found in {file_path}.\n"
                        f"File starts with:\n{preview}"
                    )
                if occurrences > 1:
                    return (
                        f"Error: old_string appears {occurrences} times in {file_path}. "
                        f"Include more surrounding lines to make it unique."
                    )

                new_content = content.replace(old_string, new_string, 1)
                _record_checkpoint(p)
                p.write_text(new_content, encoding="utf-8")
                mtimetrack.refresh(p)  # 自己的写不算"外人动过"，基线推进到新内容
                _changed_files.add(str(p))

            # 生成统一 diff，便于用户/LLM 精确看到改动
            diff = _unified_diff(content, new_content, str(p))
            return f"Edited {file_path}\n{diff}"
        except Exception as e:  # noqa: BLE001
            # 边界：代理收到的是错误字符串而非 traceback
            return f"Error: {e}"


# _unified_diff: 生成新旧内容之间精简的统一 diff，超长截断
def _unified_diff(old: str, new: str, filename: str, context: int = 3) -> str:
    """生成 old 与 new 文件内容之间精简的统一 diff。"""
    old_lines = old.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    diff = difflib.unified_diff(
        old_lines, new_lines,
        fromfile=f"a/{filename}", tofile=f"b/{filename}",
        n=context,
    )
    result = "".join(diff)
    # 截断过大的 diff
    if len(result) > 3000:
        result = result[:2500] + "\n... (diff truncated)\n"
    return result
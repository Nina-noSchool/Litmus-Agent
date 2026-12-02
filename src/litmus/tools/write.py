"""文件创建 / 覆盖。"""

from pathlib import Path
from typing import ClassVar

from ..checkpoints import record as _record_checkpoint
from . import mtimetrack
from .base import Tool, resolve_tool_path
from .edit import _changed_files


class WriteFileTool(Tool):
    name = "write_file"
    description = (
        "Create a new file or completely overwrite an existing one. "
        "For small edits to existing files, prefer edit_file instead."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Path for the file",
            },
            "content": {
                "type": "string",
                "description": "Full file content to write",
            },
        },
        "required": ["file_path", "content"],
    }

    # execute: 加锁写入文件并记录检查点，返回写入行数
    def execute(self, file_path: str, content: str) -> str:
        from .base import FILE_MUTATION_LOCK

        try:
            with FILE_MUTATION_LOCK:
                p = resolve_tool_path(file_path)
                p.parent.mkdir(parents=True, exist_ok=True)
                # 写路径竞态防护（T1.4）：覆盖一个"读过但被外人改过"的文件同样拒绝
                blocked = mtimetrack.check(p)
                if blocked:
                    return blocked
                _record_checkpoint(p)
                p.write_text(content, encoding="utf-8")
                mtimetrack.refresh(p)  # 基线推进到新内容
                _changed_files.add(str(p))
            n_lines = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
            return f"Wrote {n_lines} lines to {file_path}"
        except Exception as e:  # noqa: BLE001
            # 边界：代理收到的是错误字符串而非 traceback
            return f"Error: {e}"
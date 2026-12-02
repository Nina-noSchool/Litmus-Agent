"""文件读取（带行号）。"""

from pathlib import Path
from typing import ClassVar

from ..guards import is_credential_path
from . import mtimetrack
from .base import Tool, resolve_tool_path


class ReadFileTool(Tool):
    name = "read_file"
    description = (
        "Read a file's contents with line numbers. "
        "Always read a file before editing it. "
        "Credential files (.env/keys) are blocked by default."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "description": "Path to the file",
            },
            "offset": {
                "type": "integer",
                "description": "Start line (1-based). Default 1.",
            },
            "limit": {
                "type": "integer",
                "description": "Max lines to read. Default 2000.",
            },
        },
        "required": ["file_path"],
    }

    # _invoke: 读取文件并加行号返回，异常转为错误字符串（契约方法别名挂载，
    # ADR-026 注记延续；入口守卫 ADR-030③）
    def _invoke(self, file_path: str, offset: int = 1, limit: int = 2000) -> str:
        try:
            if is_credential_path(file_path):
                return (
                    "Error: this path looks like a credential store (.env/keys). "
                    "Reads are blocked by default to protect secrets — the user "
                    "can view it directly if needed."
                )
            p = resolve_tool_path(file_path)
            if not p.exists():
                return f"Error: {file_path} not found"
            if not p.is_file():
                return f"Error: {file_path} is a directory, not a file"

            text = p.read_text(encoding="utf-8", errors="replace")
            mtimetrack.record(p)  # 登记基线：此后该文件被外人动过就能查出来（T1.4）
            lines = text.splitlines()
            total = len(lines)

            start = max(0, offset - 1)
            chunk = lines[start : start + limit]
            numbered = [f"{start + i + 1}\t{ln}" for i, ln in enumerate(chunk)]
            result = "\n".join(numbered)

            if total > start + limit:
                result += f"\n... ({total} lines total, showing {start+1}-{start+len(chunk)})"
            return result or "(empty file)"
        except Exception as e:  # noqa: BLE001
            # 边界：代理收到的是错误字符串而非 traceback
            return f"Error: {e}"

    execute = _invoke
"""文件模式匹配。"""

from pathlib import Path
from typing import ClassVar

from .base import Tool, resolve_tool_path
from .gitignore import ignored as gitignore_ignored


class GlobTool(Tool):
    name = "glob"
    description = (
        "Find files matching a glob pattern. "
        "Supports ** for recursive matching (e.g. '**/*.py')."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": "Glob pattern, e.g. '**/*.py' or 'src/**/*.ts'",
            },
            "path": {
                "type": "string",
                "description": "Directory to search in (default: cwd)",
            },
        },
        "required": ["pattern"],
    }

    # execute: 按 glob 模式找文件，按修改时间倒序，最多返回前 100 个
    def execute(self, pattern: str, path: str = ".") -> str:
        try:
            base = resolve_tool_path(path)
            if not base.exists():
                return f"Error: {path} not found"
            if not base.is_dir():
                return f"Error: {path} is not a directory"

            hits = list(base.glob(pattern))
            # N5（ADR-033）：.gitignore 感知——忽略规则命中的结果隐藏
            hits = [h for h in hits if not gitignore_ignored(h, base)]
            # 按修改时间排序，最新在前
            hits.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)

            total = len(hits)
            shown = hits[:100]
            lines = [str(h) for h in shown]
            result = "\n".join(lines)

            if total > 100:
                result += f"\n... ({total} matches, showing first 100)"
            return result or "No files matched."
        except Exception as e:  # noqa: BLE001
            # 边界：代理收到的是错误字符串而非 traceback
            return f"Error: {e}"
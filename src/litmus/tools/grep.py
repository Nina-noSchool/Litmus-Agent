"""内容搜索（正则）。"""

import re
from pathlib import Path
from typing import ClassVar

from .base import Tool, resolve_tool_path
from .gitignore import ignored as gitignore_ignored

# 跳过这些目录，避免噪声
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".tox", "dist", "build"}


class GrepTool(Tool):
    name = "grep"
    description = (
        "Search file contents with regex. "
        "Returns matching lines with file path and line number."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": "Regex pattern to search for",
            },
            "path": {
                "type": "string",
                "description": "File or directory to search (default: cwd)",
            },
            "include": {
                "type": "string",
                "description": "Only search files matching this glob (e.g. '*.py')",
            },
        },
        "required": ["pattern"],
    }

    # execute: 按正则搜索文件内容，返回命中的行，带文件与行号
    def execute(self, pattern: str, path: str = ".", include: str | None = None) -> str:
        try:
            regex = re.compile(pattern)
        except re.error as e:
            return f"Invalid regex: {e}"

        base = resolve_tool_path(path)
        if not base.exists():
            return f"Error: {path} not found"

        if base.is_file():
            files = [base]
            scan_truncated = False
        else:
            files, scan_truncated = self._walk(base, include)

        scan_limit_msg = "... (5000 file scan limit reached; results may be incomplete)"
        matches = []
        for fp in files:
            try:
                text = fp.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                if regex.search(line):
                    matches.append(f"{fp}:{lineno}: {line.rstrip()}")
                    if len(matches) >= 200:
                        matches.append("... (200 match limit reached)")
                        if scan_truncated:
                            matches.append(scan_limit_msg)
                        return "\n".join(matches)

        if matches:
            if scan_truncated:
                matches.append(scan_limit_msg)
            return "\n".join(matches)
        if scan_truncated:
            return f"No matches found in scanned files.\n{scan_limit_msg}"
        return "No matches found."

    # _walk: 遍历目录树，跳过垃圾目录与 .gitignore 命中（N5），最多 5000 个文件
    @staticmethod
    def _walk(root: Path, include: str | None) -> tuple[list[Path], bool]:
        """遍历目录树，跳过垃圾目录。"""
        results = []
        truncated = False
        for item in root.rglob(include or "*"):
            # 只跳过搜索根**内部**的垃圾目录——若直接匹配 item.parts，
            # 会连祖先目录叫 build 的情况一起跳过，把整棵树都藏掉
            if any(part in _SKIP_DIRS for part in item.relative_to(root).parts):
                continue
            if gitignore_ignored(item, root):  # N5：.gitignore 命中的文件/目录整枝跳过
                continue
            if item.is_file():
                results.append(item)
            if len(results) >= 5000:
                truncated = True
                break
        return results, truncated
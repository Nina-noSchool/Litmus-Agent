"""内容搜索（正则）。"""

import re
from pathlib import Path
from typing import ClassVar

from .base import Tool, resolve_tool_path
from .gitignore import ignored as gitignore_ignored

# 跳过这些目录，避免噪声
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".tox", "dist", "build"}

# 上下文窗口上限：再大就该用 read_file 读整段，而不是让 grep 拉爆上下文
_MAX_CONTEXT = 20
# 输出总行上限：带上下文后单条命中最坏 N*2+1 行，不给顶会淹掉对话
_MAX_OUTPUT_LINES = 800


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
            "context": {
                "type": "integer",
                "description": (
                    "Lines of context before and after each match "
                    "(default 0, max 20). Match lines use ':', context lines '-'."
                ),
            },
        },
        "required": ["pattern"],
    }

    # execute: 按正则搜索文件内容，返回命中的行，带文件与行号
    # context > 0 时附带命中行前后各 N 行（命中行用 ':'，上下文行用 '-'，
    # 块间以 '--' 分隔，格式对齐 ripgrep -C）
    def execute(
        self,
        pattern: str,
        path: str = ".",
        include: str | None = None,
        context: int = 0,
    ) -> str:
        try:
            regex = re.compile(pattern)
        except re.error as e:
            return f"Invalid regex: {e}"
        try:
            ctx = max(0, min(int(context or 0), _MAX_CONTEXT))
        except (TypeError, ValueError):
            ctx = 0

        base = resolve_tool_path(path)
        if not base.exists():
            return f"Error: {path} not found"

        if base.is_file():
            files = [base]
            scan_truncated = False
        else:
            files, scan_truncated = self._walk(base, include)

        scan_limit_msg = "... (5000 file scan limit reached; results may be incomplete)"
        matches: list[str] = []
        match_count = 0
        for fp in files:
            try:
                text = fp.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            lines = text.splitlines()
            hits = [i for i, line in enumerate(lines) if regex.search(line)]
            if not hits:
                continue

            if ctx == 0:
                for i in hits:
                    matches.append(f"{fp}:{i + 1}: {lines[i].rstrip()}")
                    match_count += 1
                    if match_count >= 200:
                        matches.append("... (200 match limit reached)")
                        return self._finish(matches, scan_truncated, scan_limit_msg)
                continue

            # 相邻/重叠的窗口合并成块，避免同一行重复输出
            blocks: list[list] = []  # [start, end, {hit_index...}]
            for i in hits:
                start = max(0, i - ctx)
                end = min(len(lines) - 1, i + ctx)
                if blocks and start <= blocks[-1][1] + 1:
                    blocks[-1][1] = max(blocks[-1][1], end)
                    blocks[-1][2].add(i)
                else:
                    blocks.append([start, end, {i}])

            for start, end, hit_set in blocks:
                if match_count >= 200:
                    break
                for i in range(start, end + 1):
                    if i in hit_set:
                        matches.append(f"{fp}:{i + 1}: {lines[i].rstrip()}")
                        match_count += 1
                        if match_count >= 200:
                            matches.append("... (200 match limit reached)")
                            break
                    else:
                        matches.append(f"{fp}-{i + 1}- {lines[i].rstrip()}")
                matches.append("--")
            if match_count >= 200:
                return self._finish(matches, scan_truncated, scan_limit_msg)

        if matches:
            return self._finish(matches, scan_truncated, scan_limit_msg)
        if scan_truncated:
            return f"No matches found in scanned files.\n{scan_limit_msg}"
        return "No matches found."

    # _finish: 统一收尾——去尾部空块分隔、总行截断、扫描上限提示
    @staticmethod
    def _finish(matches: list[str], scan_truncated: bool, scan_limit_msg: str) -> str:
        if matches and matches[-1] == "--":
            matches.pop()  # 末尾块分隔没有后续块，去掉
        if len(matches) > _MAX_OUTPUT_LINES:
            matches = matches[:_MAX_OUTPUT_LINES]
            matches.append(
                f"... (output truncated at {_MAX_OUTPUT_LINES} lines; "
                "narrow the pattern or lower context)"
            )
        if scan_truncated:
            matches.append(scan_limit_msg)
        return "\n".join(matches)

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
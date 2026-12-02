"""工具调用的用户授权，取自 Claude Code 的 permissions 并做蒸馏。

工具分两类。只读类（read_file、glob、grep、todo_write，以及只读探索
子代理 agent——ADR-038 收窄后子代理仅 read/grep/glob，派生即探索）
模型一开口就跑；变更类（edit_file、write_file、bash）先停下来等一个"是"。
"总是允许"按工具记住，REPL 会传 persist_path，所以授权还能跨重启
存活于 ~/.litmus/permissions.json。
粒度是工具而非命令——因为批准过一个 bash 前缀，
对下一条命令本来也说明不了什么。
这一层只决定"要不要问"，不判断命令本身安不安全。

当没人可问时（-p 一次性模式，或没有回调的库嵌入场景），
变更类调用直接拒绝，而不是阻塞在永远到不来的输入上。
拒绝作为普通工具结果回传，循环因此存活，模型可以绕道而行。
注意：拒绝文案是模型可见的字符串，改它等于改行为。
"""

import json
from pathlib import Path

DEFAULT_STORE = Path.home() / ".litmus" / "permissions.json"


class Permission:
    """会话级授权状态。自身不弹提示：CLI 把 `ask` 回调传进来，
    唯一的 I/O 是那个可选的"总是允许"存储。"""

    READ_ONLY = frozenset({
        "read_file", "glob", "grep", "todo_write",
        "agent",  # ADR-038：子代理只读化（read/grep/glob）后派生即探索，免审
        "gh_issue", "gh_ci",  # ADR-028：GitHub 只读工具；gh_pr_create 不在——对外变更需审批
        "load_skill",  # ADR-040：只读加载 skill 正文，headless / plan 模式均可
    })

    # __init__: 初始化授权回调、白名单与持久化存储
    def __init__(self, ask=None, allow_all: bool = False, persist_path: Path | None = None):
        # ask(工具名, 参数) -> "once" | "always" | "deny"
        self.ask = ask
        self.allow_all = allow_all
        self._always: set[str] = set()
        self._persist_path = persist_path
        if persist_path is not None:
            try:
                saved = json.loads(persist_path.read_text(encoding="utf-8"))
                self._always = {t for t in saved.get("always", []) if isinstance(t, str)}
            except (OSError, ValueError, AttributeError):
                pass  # 存储缺失或损坏，只说明还没授予过任何权限

    # check: 裁决一次调用，None 放行，字符串为拒绝理由
    def check(self, tool_name: str, arguments: dict) -> str | None:
        """裁决一次调用。None 表示放行；返回字符串即拒绝理由，
        模型会把它当作工具结果收到。"""
        if tool_name in self.READ_ONLY or self.allow_all or tool_name in self._always:
            return None
        if self.ask is None:
            return (
                f"Permission denied: {tool_name} mutates state and this session is "
                "non-interactive, so nobody can approve it. Rerun with --yes, or "
                "tell the user the exact step so they can run it themselves."
            )
        verdict = self.ask(tool_name, arguments)
        if verdict == "always":
            self._always.add(tool_name)
            self._save()
            return None
        if verdict == "once":
            return None
        return (
            f"Permission denied: the user refused this {tool_name} call. "
            "Do not retry it unchanged; ask what they would prefer instead."
        )

    # _save: 把"总是允许"的工具名写回持久化文件
    def _save(self) -> None:
        if self._persist_path is None:
            return
        try:
            self._persist_path.parent.mkdir(parents=True, exist_ok=True)
            self._persist_path.write_text(
                json.dumps({"always": sorted(self._always)}, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass  # 本次会话内该授权依然有效
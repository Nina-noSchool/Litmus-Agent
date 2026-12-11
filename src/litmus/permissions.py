"""工具调用的用户授权，取自 Claude Code 的 permissions 并做蒸馏。

工具分两类。只读类（read_file、glob、grep、todo_write，以及只读探索
子代理 agent——ADR-038 收窄后子代理仅 read/grep/glob，派生即探索）
模型一开口就跑；变更类（edit_file、write_file、bash）先停下来等一个"是"。
"总是允许"只活在当前会话——工具级授权落盘已于 2026-12-11 移除：
存储单位是工具名，持久化一个 `bash` 等于永久放行这门 shell 语言，
而它的参数恰好是变更类里自由度最大的东西。跨会话只该存"窄授权"，
这个缝留给将来按命令批准的改造。粒度仍是工具而非命令——批准过
一个 bash 前缀，对下一条命令本来也说明不了什么。
这一层只决定"要不要问"，不判断命令本身安不安全。

当没人可问时（-p 一次性模式，或没有回调的库嵌入场景），
变更类调用直接拒绝，而不是阻塞在永远到不来的输入上。
拒绝作为普通工具结果回传，循环因此存活，模型可以绕道而行。
注意：拒绝文案是模型可见的字符串，改它等于改行为。
"""

from pathlib import Path

# 旧版工具级授权的落盘位置（2026-12-11 前写入，内容形如 {"always": ["bash"]}）。
# 现在不再读写——里面的宽授权与"只存窄授权"的原则相抵触。LEGACY_STORE
# 仅作为遗留文件的位置坐标，供 /permissions 检查与清理。
LEGACY_STORE = Path.home() / ".litmus" / "permissions.json"


class Permission:
    """会话级授权状态。自身不弹提示：CLI 把 `ask` 回调传进来，
    没有任何磁盘 I/O——授权活着不出会话。"""

    READ_ONLY = frozenset({
        "read_file", "glob", "grep", "todo_write",
        "agent",  # ADR-038：子代理只读化（read/grep/glob）后派生即探索，免审
        "gh_issue", "gh_ci",  # ADR-028：GitHub 只读工具；gh_pr_create 不在——对外变更需审批
        "load_skill",  # ADR-040：只读加载 skill 正文，headless / plan 模式均可
    })

    # __init__: 初始化授权回调与白名单
    def __init__(self, ask=None, allow_all: bool = False):
        # ask(工具名, 参数) -> "once" | "always" | "deny"
        self.ask = ask
        self.allow_all = allow_all
        self._always: set[str] = set()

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
            return None
        if verdict == "once":
            return None
        return (
            f"Permission denied: the user refused this {tool_name} call. "
            "Do not retry it unchanged; ask what they would prefer instead."
        )

    # granted: 本会话已放行的工具名（排序稳定，供 /permissions 展示）
    @property
    def granted(self) -> list[str]:
        return sorted(self._always)

    # revoke: 撤销本会话内对某工具的"总是允许"，返回是否真的撤掉了
    def revoke(self, tool_name: str) -> bool:
        if tool_name not in self._always:
            return False
        self._always.discard(tool_name)
        return True

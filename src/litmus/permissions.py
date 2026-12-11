"""工具调用的用户授权，取自 Claude Code 的 permissions 并做蒸馏。

工具分两类。只读类（read_file、glob、grep、todo_write，以及只读探索
子代理 agent）模型一开口就跑；变更类（edit_file、write_file、bash）
先停下来等一个"是"。

授权单位有两层。工具级"总是允许"只活在当前会话，绝不落盘——存储
单位是工具名，持久化一个 `bash` 等于跨重启放行整门 shell 语言。
命令级批准（2026-12-11）落盘到 COMMAND_STORE，且只存命令规则：
批准时看到的那条命令成为前缀模板，`pytest -q` 批过之后
`pytest -q <任意参数>` 放行，而 `pytest -qxx` 不行（词边界）。
匹配只收窄不猜：含引号、子 shell、变量、heredoc、换行、续行的命令
直接放弃前缀通道——解析不全的后果是"烦"（多问一次），不是"漏"。

bash 的裁决链（顺序即安全序）：
1. 整条命令精确等于某条已批规则 → 放行（参数定死，夹带不了东西，
   连 deny-scan 都不必过——这是"用户知情批准"的最高形式）；
2. deny-scan 在切分前扫原文，命中危险模式（rm -rf、sudo、curl|sh、
   git push --force、> /etc/…）→ 强制询问。注意是强制询问不是拒绝：
   决定权留给看着屏幕的用户，-p 无人可问时询问才退化成拒绝。它防的是
   "夹带"——切分器可能出错、前缀可能批得太宽、工具级 always 可能是
   在无害命令上按下的；deny-scan 保证危险命令无论从哪条自动通道来
   都过不了静默放行。精确匹配的整条命令除外（参数已定死）。
   唯一不受管的是 --yes（allow_all）：那是启动时显式选择的全放行，
   不是静默通道，CI 无人值守的语义必须保留；
3. 按 && ; | & 切段，每一段都命中前缀规则 → 放行（一段不中全不放）；
4. 都不中 → 询问。
段首是解释器/包装器（bash、python、eval、xargs、env、sudo…）的段
永不走前缀匹配——给它们前缀等于批准一切，只能精确匹配。

当没人可问时（-p 一次性模式，或没有回调的库嵌入场景），
变更类调用直接拒绝，而不是阻塞在永远到不来的输入上。
拒绝作为普通工具结果回传，循环因此存活，模型可以绕道而行。
注意：拒绝文案是模型可见的字符串，改它等于改行为。
"""

import json
from pathlib import Path

# 命令级规则 store。只装"命令前缀"这类窄授权——工具级授权不在这里。
COMMAND_STORE = Path.home() / ".litmus" / "commands.json"

# 旧版工具级授权的落盘位置（2026-12-11 前写入，内容形如 {"always": ["bash"]}）。
# 现在不再读写——里面的宽授权与"只存窄授权"的原则相抵触。LEGACY_STORE
# 仅作为遗留文件的位置坐标，供 /permissions 检查与清理。
LEGACY_STORE = Path.home() / ".litmus" / "permissions.json"

# 段首是这些 token 的段永不走前缀匹配：给解释器/包装器前缀
# 等于批准一切（批过 `bash -c ls` 后 `bash -c <任何脚本>` 也命中）。
# 只能精确匹配（整条一字不差）。
_INTERPRETERS = frozenset({
    "bash", "sh", "zsh", "dash", "python", "python2", "python3",
    "node", "deno", "perl", "ruby", "php", "lua", "awk", "gawk",
    "eval", "exec", "xargs", "env", "sudo", "nohup", "stdbuf",
    "setsid", "strace", "ltrace", "script", "watch",
})

# deny-scan 的危险模式：切分前小写化扫原文。子串匹配，宁可误报
# （误报 = 多问一次），绝不漏报。覆盖：递归删除、提权、放权、
# 管道进解释器执行、写系统目录、毁盘、删远程分支、find -exec。
_DENY_PATTERNS = (
    "rm -r", "sudo", "chmod 777",
    "git push --force", "git push -f", "git push origin :",
    "| sh", "|sh", "| bash", "|bash", "| zsh", "|zsh",
    "| python", "|python", "| node", "|node", "| perl", "|perl",
    "| ruby", "|ruby", "| dash", "|dash",
    "> /etc", ">/etc", ">> /etc", ">>/etc",
    "> /boot", ">/boot", "> /sys", ">/sys", "> /proc", ">/proc",
    "mkfs", "dd if=", "shutdown", "reboot", " -exec ", "--exec",
)

# 这些字符/序列出现即放弃解析（"只收窄不猜"）：引号、命令替换、变量
# 展开、heredoc、续行、换行。它们是注入的经典载体。注意 >& 不在内——
# 2>&1 是无害重定向，管道进解释器的组合由 deny-scan 的 "| sh" 等兜住。
_AMBIGUOUS_CHARS = ('"', "'", "`", "$", "\n", "\\", "<<")


def _deny_scan(command: str) -> str | None:
    """切分前扫原文，返回命中的危险模式（None = 干净）。"""
    low = command.lower()
    for pat in _DENY_PATTERNS:
        if pat in low:
            return pat
    return None


def _split_command(command: str) -> list[str] | None:
    """按 && ; | & 切段。解析不确定（引号/替换/变量/heredoc…）返回 None
    ——调用方必须退回询问，绝不猜。空段同样视为不确定。"""
    for ch in _AMBIGUOUS_CHARS:
        if ch in command:
            return None
    segs = [s.strip() for s in command.replace("&&", ";").replace("|", ";").replace("&", ";").split(";")]
    if not segs or any(not s for s in segs):
        return None
    return segs


def _seg_prefix_hit(seg: str, rules: list[str]) -> bool:
    """单段对规则的词边界前缀匹配：段等于规则，或以"规则 + 空格"开头。
    段首是解释器/包装器的一律 False（只能精确匹配，精确已在上游判定）。"""
    first = seg.split()[0] if seg.split() else ""
    if first in _INTERPRETERS:
        return False
    for rule in rules:
        if seg == rule or seg.startswith(rule + " "):
            return True
    return False


class Permission:
    """两层授权状态：工具级（会话内存，不落盘）+ 命令级（落盘窄规则）。"""

    READ_ONLY = frozenset({
        "read_file", "glob", "grep", "todo_write",
        "agent",  # ADR-038：子代理只读化（read/grep/glob）后派生即探索，免审
        "gh_issue", "gh_ci",  # ADR-028：GitHub 只读工具；gh_pr_create 不在——对外变更需审批
        "load_skill",  # ADR-040：只读加载 skill 正文，headless / plan 模式均可
    })

    def __init__(self, ask=None, allow_all: bool = False, command_store: Path | None = None):
        # ask(工具名, 参数) -> "once" | "always" | "command" | "deny"
        # command_store=None → 用默认 COMMAND_STORE（仍读盘）。
        # 要在纯内存里跑（无盘可写的库嵌入场景）必须显式传一个临时路径。
        self.ask = ask
        self.allow_all = allow_all
        self._always: set[str] = set()
        self._store_path = command_store or COMMAND_STORE
        self._commands: dict[str, list[str]] = {}
        self._load_commands()

    # ---- 命令规则 store：只装窄授权 ----

    def _load_commands(self) -> None:
        try:
            data = json.loads(self._store_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._commands = {
                    tool: [str(r) for r in rules if isinstance(r, str) and r.strip()]
                    for tool, rules in data.items() if isinstance(rules, list)
                }
        except (OSError, ValueError):
            self._commands = {}  # 缺失或损坏的 store 等于零授权，从零开始问

    def _save_commands(self) -> None:
        try:
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            self._store_path.write_text(
                json.dumps(self._commands, ensure_ascii=False, indent=2, sort_keys=True),
                encoding="utf-8",
            )
        except OSError:
            pass  # 写失败不崩——授权回退到"每次问"

    def command_rules(self, tool_name: str) -> list[str]:
        return sorted(self._commands.get(tool_name, []))

    # ---- 裁决 ----

    def _command_granted(self, tool_name: str, arguments: dict) -> bool:
        """bash 命令走已批规则链：精确 → deny-scan → 分段前缀。
        返回 True = 静默放行；False = 交给人（询问），绝不猜。"""
        if tool_name != "bash":
            return False
        command = (arguments or {}).get("command") or ""
        if not command.strip():
            return False
        rules = self._commands.get("bash", [])
        if not rules:
            return False
        if command.strip() in rules:  # 精确：参数定死，连 deny-scan 都不必过
            return True
        if _deny_scan(command):      # 危险模式：取消一切自动通道，强制问
            return False
        segs = _split_command(command)
        if segs is None:             # 解析不确定：不猜，问
            return False
        return all(_seg_prefix_hit(s, rules) for s in segs)

    def check(self, tool_name: str, arguments: dict) -> str | None:
        """裁决一次调用。None 表示放行；返回字符串即拒绝理由，
        模型会把它当作工具结果收到。"""
        if tool_name in self.READ_ONLY or self.allow_all:
            return None
        # 工具级 always 不能越过 deny-scan：用户按 always 时看到的是当时
        # 那条无害命令，不是给整门 shell 语言里的 rm -rf 开的通行证。
        # 危险命令命中后退回询问（决定权仍在用户）；-p 无人可问时下面
        # 的 ask is None 分支自然把它变成拒绝。
        if tool_name in self._always:
            command = ((arguments or {}).get("command") or "") if tool_name == "bash" else ""
            if not command.strip() or not _deny_scan(command):
                return None
        if self._command_granted(tool_name, arguments):
            return None
        if self.ask is None:
            return (
                f"Permission denied: {tool_name} mutates state and this session is "
                "non-interactive, so nobody can approve it. Rerun with --yes, or "
                "tell the user the exact step so they can run it themselves."
            )
        verdict = self.ask(tool_name, arguments)
        if verdict == "always":
            self._always.add(tool_name)  # 工具级只进会话内存，永不落盘
            return None
        if verdict == "command":
            command = ((arguments or {}).get("command") or "").strip()
            if command:
                rules = self._commands.setdefault(tool_name, [])
                if command not in rules:
                    rules.append(command)
                self._save_commands()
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

    # revoke_command: 从落盘规则里撤掉一条命令前缀，返回是否真的撤掉了
    def revoke_command(self, tool_name: str, rule: str) -> bool:
        rules = self._commands.get(tool_name, [])
        if rule not in rules:
            return False
        rules.remove(rule)
        if rules:
            self._commands[tool_name] = rules
        else:
            self._commands.pop(tool_name, None)
        self._save_commands()
        return True

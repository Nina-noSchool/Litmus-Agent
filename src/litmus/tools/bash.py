"""带安全检查的 shell 命令执行。

Claude Code 的 BashTool 有 1,143 行，这是精简版：
- 输出捕获并截断（保留头部与尾部）
- 超时支持
- 危险命令检测
- 工作目录追踪（感知 cd）
"""

import os
import re
import subprocess
import threading
from typing import ClassVar

from ..guards import touches_credentials
from ..shell import posix_shell_missing, run_shell
from .base import Tool

# 跨命令追踪 cwd（Claude Code 也这么做）。线程局部，这样当代理并行执行
# 工具时，两个 bash 调用绝不会在一个共享全局上竞争：
# 每个工作线程各自持有自己的 cwd。见文章 05。
_local = threading.local()


# get_tracked_cwd: 返回本线程当前追踪的 cwd，没有则返回 None
def get_tracked_cwd() -> str | None:
    """本线程当前追踪的 cwd，若有的话。"""
    return getattr(_local, "cwd", None)


# set_tracked_cwd: 设置/清除本线程追踪的 cwd（跨线程池移交会话）
def set_tracked_cwd(path: str | None) -> None:
    """设置本线程追踪的 cwd（在线程池边界处移交会话）。"""
    if path is None:
        if hasattr(_local, "cwd"):
            del _local.cwd
    else:
        _local.cwd = path

# 可能破坏文件系统或泄露机密的危险模式
_DANGEROUS_PATTERNS = [
    # 针对 root/home 的递归删除（force 标志可选）
    (r"\brm\s+(-\w*)?-r\w*\s+(/|~|\$HOME)", "recursive delete on home/root"),
    # 递归（-r/-R）与强制（-f）标志并存，顺序与空格任意
    (r"\brm\b(?=(?:.*\s)?-\w*[rR])(?=(?:.*\s)?-\w*f)", "force recursive delete"),
    # 同上，使用长格式标志的写法
    (r"\brm\b.*--recursive\b.*--force\b|\brm\b.*--force\b.*--recursive\b", "force recursive delete"),
    (r"\bmkfs\b", "format filesystem"),
    (r"\bdd\s+.*of=/dev/", "raw disk write"),
    (r">\s*/dev/sd[a-z]", "overwrite block device"),
    (r"\bchmod\s+(-R\s+)?777\s+/", "chmod 777 on root"),
    (r":\(\)\s*\{.*:\|:.*\}", "fork bomb"),
    (r"\bcurl\b.*\|\s*(sudo\s+)?(ba)?sh\b", "pipe curl to shell"),
    (r"\bwget\b.*\|\s*(sudo\s+)?(ba)?sh\b", "pipe wget to shell"),
]


# 回退到 cmd.exe 时的首行提示：模型按 POSIX 写 `;`、`/c/...`、`$VAR` 会静默失败，
# 而报错是参数级的（`unknown option -- m`），从错误本身看不出换了 shell。
_CMD_SHELL_NOTE = (
    "[shell: cmd.exe — `;` is not a separator, `/c/...` paths are invalid, "
    "`$VAR` and single quotes are not expanded; use `&&` and `C:/...` paths]\n"
)


class BashTool(Tool):
    name = "bash"
    description = (
        "Execute a shell command. Returns stdout, stderr, and exit code. "
        "Use this for running tests, installing packages, git operations, etc."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "The shell command to run",
            },
            "timeout": {
                "type": "integer",
                "description": "Timeout in seconds (default 120)",
            },
        },
        "required": ["command"],
    }

    # _invoke: 带安全检查执行 shell 命令，捕获输出并截断、追踪 cd
    # （契约方法别名挂载，ADR-026 注记延续；入口守卫 ADR-030③）
    def _invoke(self, command: str, timeout: int = 120) -> str:
        # 凭证文件守卫（ADR-030③）：命令触及 .env/密钥类路径即拒——
        # 覆盖 cat/type/cp 等间接读取；.example 豁免，误伤可接受
        if touches_credentials(command):
            return (
                "Error: this command references credential files (.env/keys) and is "
                "blocked by default to protect secrets. Use a more specific command "
                "or ask the user to handle it directly."
            )
        # 安全检查
        warning = _check_dangerous(command)
        if warning:
            return f"⚠ Blocked: {warning}\nCommand: {command}\nIf intentional, modify the command to be more specific."

        # 使用本线程自身追踪的工作目录
        cwd = get_tracked_cwd() or os.getcwd()

        try:
            proc = run_shell(
                command,
                check=False,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                cwd=cwd,
            )

            # 追踪 cd 命令，使下一条命令在正确位置执行
            if proc.returncode == 0:
                _update_cwd(command, cwd)
            out = proc.stdout
            if proc.stderr:
                out += f"\n[stderr]\n{proc.stderr}"
            if proc.returncode != 0:
                out += f"\n[exit code: {proc.returncode}]"
            # 降级路径显式化：否则模型只能把 shell 当黑盒，逐条试语义
            if posix_shell_missing():
                out = _CMD_SHELL_NOTE + out
            # 保留头部与尾部，以保留最有用的信息
            if len(out) > 15_000:
                out = (
                    out[:6000]
                    + f"\n\n... truncated ({len(out)} chars total) ...\n\n"
                    + out[-3000:]
                )
            return out.strip() or "(no output)"
        except subprocess.TimeoutExpired:
            return f"Error: timed out after {timeout}s"
        except Exception as e:  # noqa: BLE001
            # 来自 OS 的其他情况（如派生子进程失败）也以文本形式返回
            return f"Error running command: {e}"

    # Tool 契约方法以别名挂载（ADR-026 注记延续）
    execute = _invoke


# _check_dangerous: 检测破坏性命令，命中则返回警告原因
def _check_dangerous(cmd: str) -> str | None:
    """若命令看似具破坏性则返回警告字符串，否则返回 None。"""
    for pattern, reason in _DANGEROUS_PATTERNS:
        if re.search(pattern, cmd):
            return reason
    return None


# _split_words: 按未加引号的空白拆词并去掉引号
def _split_words(statement: str) -> list[str]:
    """把一条语句按未加引号的空白拆成单词，并去掉引号。
    反斜杠原样保留（Windows 路径不能丢反斜杠，
    因此这里刻意不用 shlex 的 posix 转义处理）。"""
    words: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    for ch in statement:
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                buf.append(ch)
        elif ch in ("'", '"'):
            quote = ch
        elif ch.isspace():
            if buf:
                words.append("".join(buf))
                buf = []
        else:
            buf.append(ch)
    if buf:
        words.append("".join(buf))
    return words


# _split_statements: 在 &&/; 处把命令拆成逐语句的单词列表，尊重引号
def _split_statements(command: str) -> list[list[str]]:
    """在 `&&` 与 `;` 处把一条 shell 命令拆成逐语句的单词列表，
    并尊重引号。单词返回时已去掉引号，所以 `cd "my dir"` 会得到
    ["cd", "my dir"]，引号内的分隔符也绝不会被拆分。"""
    statements: list[str] = []
    quote: str | None = None
    start = 0
    i = 0
    while i < len(command):
        ch = command[i]
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        else:
            is_and = command[i : i + 2] == "&&"
            if ch == ";" or is_and:
                statement = command[start:i]
                if statement.strip():
                    statements.append(statement)
                i += 2 if is_and else 1
                start = i
                continue
        i += 1
    tail = command[start:]
    if tail.strip():
        statements.append(tail)
    return [_split_words(statement) for statement in statements]


# _update_cwd: 按线程追踪 cd 命令引起的目录变化
def _update_cwd(command: str, current_cwd: str):
    """按线程追踪 cd 命令引起的目录变化。"""
    # 遍历 && 或 ; 链中的每个 cd，相对目标按前一个
    # cd 落脚处（而非原始 cwd）解析，所以 `cd a && cd b` 最后停在 a/b。
    # 带括号的组是子 shell——`( cd a )` 从不改变本 shell 的
    # cwd，所以扫描前先剔除它们；单独一个 `cd` 则回到 home。
    scrubbed = re.sub(r"\([^()]*\)", " ", command)
    running = current_cwd
    changed = False
    for words in _split_statements(scrubbed):
        if words and words[0] == "cd":
            target = words[1] if len(words) > 1 else "~"
            new_dir = os.path.normpath(os.path.join(running, os.path.expanduser(target)))
            if os.path.isdir(new_dir):
                running = new_dir
                changed = True
    if changed:
        _local.cwd = running
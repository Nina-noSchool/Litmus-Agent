"""Shell 路由：POSIX 命令需要 POSIX shell。

在 macOS/Linux 上 `shell=True` 已表示 /bin/sh。在 Windows 上它表示
cmd.exe，其中不存在 pwd、ls、cat、sleep 等命令。litmus 中每个 shell
进程都经过这里，因此 Windows 改用 Git Bash。
"""

import os
import re
import shutil
import subprocess
from functools import lru_cache

# 盘符路径区间：从 `C:\Users\...` 一直到 shell 元字符。像 `\n` 这样的转义
# 绝不会跟在盘符之后，因此会原封不动地通过。
_DRIVE_PATH_RE = re.compile(r"([A-Za-z]):((?:\\[^\s;&|<>()'\"]+)+)")


# _posixify_drive_paths: 把盘符反斜杠路径改写为正斜杠，供 git-bash 使用
def _posixify_drive_paths(command: str) -> str:
    """把盘符路径改写成 git-bash 的 ``C:/...`` 形式。

    bash 的词法分析器会吞掉反斜杠，所以未加引号的 ``C:\\Users\\runner`` 钩子
    路径或 ``cd`` 目标会变成 ``C:Usersrunner``，命令静默失败。
    git-bash 原生接受正斜杠形式，而且没有任何
    shell 转义序列长得像盘符。
    """
    return _DRIVE_PATH_RE.sub(lambda m: m.group(1) + ":" + m.group(2).replace("\\", "/"), command)


# _git_bash: 在 Windows 上定位 Git Bash 可执行文件，找不到则返回 None
@lru_cache(maxsize=1)
def _git_bash() -> str | None:
    """在 Windows 上定位 Git Bash；其他平台或缺失时返回 None。

    System32\bash.exe 是 WSL（不同的文件系统与环境，并非用户命令所指向的
    Git 安装），因此绝不会被选中。
    """
    if os.name != "nt":
        return None
    candidates = [
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Git", "bin", "bash.exe")
    ]
    git = shutil.which("git")
    if git:
        # 两种布局：标准安装是 <root>/cmd/git.exe，PortableGit 是
        # <root>/mingw64/bin/git.exe。它们到 <root>/bin/bash.exe 的层级不同，
        # 所以逐层试——靠单次推导会漏掉 PortableGit，然后静默退回 cmd.exe。
        git_dir = os.path.dirname(git)
        candidates.append(os.path.join(os.path.dirname(git_dir), "bin", "bash.exe"))
        candidates.append(
            os.path.join(os.path.dirname(os.path.dirname(git_dir)), "bin", "bash.exe")
        )
    bash = shutil.which("bash")
    if bash:
        candidates.append(bash)
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


# posix_shell_missing: Windows 上找不到 Git Bash，命令将回退到 cmd.exe
def posix_shell_missing() -> bool:
    """Windows 上找不到 Git Bash、只能回退平台默认 shell（cmd.exe）时为 True。"""
    return os.name == "nt" and _git_bash() is None


# run_shell: 执行一条 POSIX 命令；Windows 上有 Git Bash 时经由其执行
def run_shell(command: str, check: bool = False, **kwargs) -> subprocess.CompletedProcess:
    """执行一条 POSIX 命令字符串；在 Windows 上存在 Git Bash 时经由其执行。

    列表形式完全绕过 cmd.exe；没有 Git Bash 时就回退到平台默认
    （Windows 上是 cmd.exe，其他地方是 /bin/sh）。
    """
    bash = _git_bash()
    if bash is not None:
        return subprocess.run([bash, "-c", _posixify_drive_paths(command)], shell=False, check=check, **kwargs)
    return subprocess.run(command, shell=True, check=check, **kwargs)
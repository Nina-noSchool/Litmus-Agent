"""N5（ADR-033）：.gitignore 感知（子集语义）——glob/grep 遍历的噪声过滤。

支持子集（显式入档，不做完整 gitignore）：
- 非空非注释行；`!` 取反（后匹配的否定行覆盖之前的命中）；
- 末尾 `/` 的目录模式（目录内全部路径都算）；
- 含 `/` 的路径模式（相对根匹配）；不含 `/` 的名称模式（任意层级段命中）。
`**` 递归等复杂语义不支持——fnmatch 子集，显式入档。

缓存：lru_cache 按 root 缓存解析结果（遍历中重复调用零成本）；
root 下的 .gitignore 在会话中变更后需清缓存（工具调用是无状态单发，
天然规避）。
"""

import fnmatch
import functools
from pathlib import Path


@functools.lru_cache(maxsize=64)
def _patterns_for(root: str) -> tuple:
    """解析 root 的 .gitignore → ((取反?, 模式), ...)；无文件返回空。"""
    gi = Path(root) / ".gitignore"
    if not gi.is_file():
        return ()
    out = []
    for line in gi.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        neg = line.startswith("!")
        if neg:
            line = line[1:].strip()
        if not line:
            continue
        out.append((neg, line))
    return tuple(out)


def _match(rel: str, pat: str) -> bool:
    """单模式匹配（子集语义）。

    目录模式（末尾 /）：任一段命中即整路径在目录内；
    名称模式（不含 /）：任意层级的段命中即算（gitignore 名称语义）；
    路径模式（含 /）：相对根整路径 fnmatch。
    """
    dir_only = pat.endswith("/")
    if dir_only:
        pat = pat.rstrip("/")
    if "/" in pat:
        return fnmatch.fnmatch(rel, pat)
    return any(fnmatch.fnmatch(seg, pat) for seg in rel.split("/"))


def ignored(path: str, root: str = ".") -> bool:
    """path（绝对或相对）是否被 root 的 .gitignore 忽略（! 取反生效）。

    root 必须 .gitignore 所在目录；path 在 root 之外 → False（不越权判定）。
    """
    root_p = Path(root).resolve()
    try:
        rel = Path(path).resolve().relative_to(root_p).as_posix()
    except (ValueError, OSError):
        return False
    state = False
    for neg, pat in _patterns_for(str(root_p)):
        if _match(rel, pat):
            state = not neg
    return state

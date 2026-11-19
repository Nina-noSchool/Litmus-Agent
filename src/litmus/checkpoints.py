"""文件变更的会话级撤销。

edit_file 与 write_file 在动文件之前记录检查点；/undo 弹出最近一个，
恢复之前的字节（若文件原本不存在则删除它）。撤销栈持久化到
~/.litmus/checkpoints.json，所以重启后 /undo 仍能回溯更早的会话。
边界：Bash 的副作用不被跟踪，只有那两个写文件的工具在保护范围内，
这两条限制正是 T3.1 要升级为 worktree 事务级回滚的动机。
"""

import base64
import json
from pathlib import Path

CHECKPOINTS_FILE = Path.home() / ".litmus" / "checkpoints.json"

# (路径, 变更前的字节；文件原本不存在则为 None)
_stack: list[tuple[str, bytes | None]] = []
_loaded = False


# _ensure_loaded: 首次访问时把检查点文件读入内存栈
def _ensure_loaded() -> None:
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        entries = json.loads(CHECKPOINTS_FILE.read_text(encoding="utf-8"))
        for e in entries:
            prior = e["prior"]
            _stack.append((e["path"], base64.b64decode(prior) if prior is not None else None))
    except (OSError, ValueError, KeyError, TypeError):
        # 栈缺失或损坏，只意味着没有可撤销的东西
        pass


# _save: 把当前撤销栈写回检查点文件（带临时文件替换）
def _save() -> None:
    entries = [
        {"path": path, "prior": base64.b64encode(prior).decode("ascii") if prior is not None else None}
        for path, prior in _stack
    ]
    try:
        CHECKPOINTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CHECKPOINTS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(entries), encoding="utf-8")
        tmp.replace(CHECKPOINTS_FILE)
    except OSError:
        # undo 只是安全网；持久化失败绝不能毁掉正在做的编辑
        pass


# record: 捕获文件变更前状态并入栈，必须在写入前调用
def record(path: Path) -> None:
    """捕获 path 变更前的状态。必须在写入之前调用。"""
    _ensure_loaded()
    _stack.append((str(path), path.read_bytes() if path.exists() else None))
    _save()


# undo: 弹出最近一个检查点并恢复文件，返回操作说明
def undo() -> str:
    """恢复最近一个检查点。"""
    _ensure_loaded()
    if not _stack:
        return "Nothing to undo."
    path_str, prior = _stack.pop()
    p = Path(path_str)
    if prior is None:
        p.unlink(missing_ok=True)
        msg = f"Removed {path_str} (created this session)."
    else:
        # 父目录如今可能已经没了：bash 副作用不被跟踪，
        # 所以重建它，而不是死在 FileNotFoundError 上
        recreated = not p.parent.exists()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(prior)
        msg = f"Restored {path_str}." if not recreated else (
            f"Restored {path_str} (recreated missing parent directories)."
        )
    _save()
    return msg


# pending: 返回栈中剩余可撤销的检查点数量
def pending() -> int:
    _ensure_loaded()
    return len(_stack)


# original: 返回某路径最近一次记录的变更前内容（N6 /diff 用；从未记录返回 None）
def original(path_str: str) -> bytes | None:
    """最近一次记录的前像；路径不在栈中返回 None（按新建文件处理）。"""
    _ensure_loaded()
    prior = None
    for p_str, p_prior in _stack:
        if p_str == path_str:
            prior = p_prior  # 取最后一次记录的变更前状态
    return prior


# clear: 清空撤销栈并删除检查点文件
def clear() -> None:
    global _loaded
    _stack.clear()
    _loaded = True  # 栈已知为空；不要再去重载刚被删掉的文件
    try:
        CHECKPOINTS_FILE.unlink(missing_ok=True)
    except OSError:
        pass
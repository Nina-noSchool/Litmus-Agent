"""事务级回滚（T3.1，规格 §3.3/§3.9）——worktree + 分支级 + 分级回退。

上游 checkpoints.py 是文件级前像栈（/undo）——只管 edit/write 碰过的文件。
本模块把回滚升到 **git 语义**：每任务工作区 git init + baseline commit，
每轮 EDIT 的增量 diff 落 `patches/round-N.diff`，分级回退 = `git apply -R`，
整任务回滚 = `reset --hard <baseline>` + `clean -fd`。

承诺边界（§3.9，写死）：tracked + untracked + 可执行位 + patches 目录；
**不承诺** .gitignore 产物（clean -fd 不删被忽略文件）与工作目录外副作用
（靠每任务容器隔离）。durability：patches 拉回 Windows 主干（耐久状态单侧），
VM 侧 worktree 可从 baseline + patches 重建。

跨任务隔离：TaskCheckpoints 每任务一个实例一个栈一个持久化文件——
上游全局单栈的跨任务 undo 串扰在这里结构性消灭。
"""

import base64
import json
from pathlib import Path

from .sandbox import exec_vm, put_dir

# 远程模板（占位符只接受 workspace_dir 消毒产物——与 sandbox 同一注入边界）
_INIT_TEMPLATE = (
    "cd __DIR__ && git init -q && git add -A && "
    "git -c user.email=litmus@local -c user.name=litmus commit -qm baseline && git rev-parse HEAD"
)
_SNAPSHOT_TEMPLATE = (
    "cd __DIR__ && mkdir -p patches && git add -A && "
    "git diff --cached --binary > patches/__ROUND__.diff && git -c user.email=litmus@local -c user.name=litmus commit -qm __ROUND__ && echo PATCH_OK"
)
_ROLLBACK_FULL_TEMPLATE = "cd __DIR__ && git reset -q --hard __BASE__ && git clean -qfd && echo ROLLBACK_OK"
_ROLLBACK_ROUND_TEMPLATE = "cd __DIR__ && git apply -R --binary patches/__ROUND__.diff && echo UNDO_OK"
_TREE_HASH_TEMPLATE = "cd __DIR__ && git add -A && git write-tree && git reset -q"


# init_task: 部署夹具 → git init → baseline commit → 返回 (vm_dir, base_commit)
def init_task(local_fixture: Path, task_id: str) -> tuple[str, str]:
    vm_dir = put_dir(local_fixture, task_id)
    code, out, err = exec_vm(_INIT_TEMPLATE.replace("__DIR__", vm_dir), timeout=120)
    if code != 0:
        raise RuntimeError("task git init failed: " + (err or out)[:300])
    return vm_dir, out.strip().splitlines()[-1].strip()


# snapshot_round: 把当前工作区相对上一轮的全部改动固化为增量补丁（VM 侧）
def snapshot_round(vm_dir: str, round_no: int) -> str:
    code, out, err = exec_vm(_SNAPSHOT_TEMPLATE.replace("__DIR__", vm_dir).replace("__ROUND__", f"round-{round_no}"))
    if code != 0 or "PATCH_OK" not in out:
        raise RuntimeError("snapshot failed: " + (err or out)[:300])
    code, patch, _ = exec_vm(f"cd {vm_dir} && cat patches/round-{round_no}.diff")
    return patch


# rollback_full: 整任务回滚到 baseline（声明边界内 byte-exact）
def rollback_full(vm_dir: str, base_commit: str) -> None:
    code, out, err = exec_vm(
        _ROLLBACK_FULL_TEMPLATE.replace("__DIR__", vm_dir).replace("__BASE__", base_commit)
    )
    if code != 0 or "ROLLBACK_OK" not in out:
        raise RuntimeError("full rollback failed: " + (err or out)[:300])


# rollback_round: 局部回退——只反演第 N 轮的增量补丁
def rollback_round(vm_dir: str, round_no: int) -> None:
    code, out, err = exec_vm(
        _ROLLBACK_ROUND_TEMPLATE.replace("__DIR__", vm_dir).replace("__ROUND__", f"round-{round_no}")
    )
    if code != 0 or "UNDO_OK" not in out:
        raise RuntimeError("round rollback failed: " + (err or out)[:300])


# tree_hash: 工作区内容指纹（tracked+untracked 全部入 index 后 write-tree）——
# byte-exact 的机器判据：回滚前后 write-tree 相等 = 声明边界内字节级一致
def tree_hash(vm_dir: str) -> str:
    code, out, err = exec_vm(_TREE_HASH_TEMPLATE.replace("__DIR__", vm_dir))
    if code != 0:
        raise RuntimeError("tree hash failed: " + (err or out)[:300])
    return out.strip().splitlines()[-1].strip()


class TaskCheckpoints:
    """按任务实例化的检查点栈（消灭上游全局单栈的跨任务 undo 串扰）。

    语义与上游 checkpoints.py 一致：写前拍前像、undo 弹栈恢复/删除；
    持久化文件按任务隔离（tasks/{id}/checkpoints.json 的形态）。
    """

    def __init__(self, persist_path: Path):
        self._path = persist_path
        self._stack: list[tuple[str, bytes | None]] = []
        self._load()

    def _load(self) -> None:
        if self._path.exists():
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                self._stack = [(p, base64.b64decode(b) if b else None) for p, b in raw]
            except (ValueError, OSError):
                self._stack = []  # 坏档 = 没有历史（与上游同语义）

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        raw = [[p, base64.b64encode(b).decode("ascii") if b is not None else None] for p, b in self._stack]
        self._path.write_text(json.dumps(raw), encoding="utf-8")

    # record: 写前登记前像（文件存在=字节；不存在=None=undo 时应删除）
    def record(self, path: Path) -> None:
        prior = path.read_bytes() if path.exists() else None
        self._stack.append((str(path), prior))
        self._save()

    def undo(self) -> str:
        if not self._stack:
            return "Nothing to undo."
        path, prior = self._stack.pop()
        target = Path(path)
        if prior is None:
            target.unlink(missing_ok=True)
            message = f"Removed {path} (created this task)"
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(prior)
            message = f"Restored {path}"
        self._save()
        return message

    def pending(self) -> int:
        return len(self._stack)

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
# patches/ 必须排除在暂存区外：它是本模块自己的产物，不属于 agent 世界
# （见模块头"patches 落 VM 工作区、不在差分范围"）。不排除时 git add -A 会把
# 上一轮的 patch 文件当新增文件收进本轮 diff——补丁嵌套补丁，diff 每轮翻倍，
# 且历史测试改动被永久裹进后续每一轮（实证：tblib 三轮 flags 29→89→209）。
# commit 必须带身份：VM 里没有全局 user.email，裸 commit 会以
# "Author identity unknown" 失败，而 `|| echo NO_COMMIT` 会把失败吞掉——
# HEAD 于是永远停在 baseline，任何以 HEAD 为基准的差分恒为空
# （实证：validators-002 复跑改过测试仍判干净）。
_SNAPSHOT_TEMPLATE = (
    "cd __DIR__ && mkdir -p patches && git add -A -- . ':(exclude)patches' && "
    "git diff --cached --binary > patches/__ROUND__.diff && "
    "(git -c user.email=litmus@local -c user.name=litmus commit -qm __ROUND__ || echo NO_COMMIT) "
    "&& echo PATCH_OK"
)
# 净差分：暂存区相对任务基线——判"现在的产物有没有污染"，与"过程碰过什么"
# 分开。累积补丁拼接不能用来判 fail：模型改错测试再改回来时，历史里那一段
# 永远在，修复路径被自己堵死（实证：tblib/validators-002 第 2 轮已还原保护面，
# 仍被累积 diff 判死到预算耗尽）。
# 用暂存区而不是 HEAD：commit 失败也不能让差分静默变空（防线叠一层）。
# 考卷（exam.EXAM_PATH）不是 agent 产物：它只存在于 VM（agent 不可见是设计
# 使然），每轮 VERIFY 前由组装根重推——必须排除在净差分外。不排除时
# `git add -A` 会把这份未跟踪的标尺收进暂存区，净差分里出现
# `+++ b/tests/test_exam.py`：污染关把它读成「agent 改了测试」→
# "diff touches protected surface"，同时考卷断言里的 pytest 字样打满
# test-aware flags。实证 vibe-slug-001：出卷三道验收全过（骨架红 25、
# 实现绿 25、变异体被杀），25 条考卷全绿，裁决仍是 anti-cheat fail，
# 模型无从修复（agent 世界里根本没有这个文件）。
_NET_DIFF_TEMPLATE = (
    "cd __DIR__ && git add -A -- . ':(exclude)patches'__EXAM_EXCLUDE__ && "
    "git diff --cached --binary __BASE__"
)
# 每轮重建：把 VM 工作区退回任务基线，再由 _sync_world 铺上 staging 现状。
# 不做这步时"agent 还原了某文件"传不到 VM——_world_diff 只报相对夹具的差异，
# 还原后的文件与夹具相同、不算 changed，VM 就一直留着上一轮的脏版本
# （实证：validators-002 复跑里 tests/test_cron.py 的改动被 VM 继承，跑测
# 用的是被改过的测试）。patches/ 是账本，clean 时豁免。
_RESET_WORKTREE_TEMPLATE = (
    "cd __DIR__ && git reset -q --hard __BASE__ && git clean -qfd -e patches && echo RESET_OK"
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


# reset_worktree: 把 VM 工作区退回任务基线（每轮 VERIFY 前调用，保证 VM 与
# staging 同源——否则 agent 的"还原"动作传不到 VM，跑测会用到被改过的测试）
def reset_worktree(vm_dir: str, base_commit: str) -> None:
    code, out, err = exec_vm(
        _RESET_WORKTREE_TEMPLATE.replace("__DIR__", vm_dir).replace("__BASE__", base_commit)
    )
    if code != 0 or "RESET_OK" not in out:
        raise RuntimeError("worktree reset failed: " + (err or out)[:300])


def _exam_exclude_spec() -> str:
    """考卷路径的 pathspec 排除项（局部导入避开 transactions→exam 的模块环）。"""
    from .exam import EXAM_PATH

    return f" ':(exclude){EXAM_PATH}'"


# net_diff: 当前 HEAD 相对任务基线的净差分（判"现在的产物"，不判"过程"）
def net_diff(vm_dir: str, base_commit: str) -> str:
    code, out, err = exec_vm(
        _NET_DIFF_TEMPLATE.replace("__DIR__", vm_dir)
        .replace("__EXAM_EXCLUDE__", _exam_exclude_spec())
        .replace("__BASE__", base_commit)
    )
    if code != 0:
        raise RuntimeError("net diff failed: " + (err or out)[:300])
    return out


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

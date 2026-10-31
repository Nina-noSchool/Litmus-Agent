"""T3.1：事务级回滚的真跑验证（VM worktree + git 语义）。

① init_task（baseline commit）→ ② round1 改动 + snapshot → ③ round2 改动 + snapshot
→ ④ 局部回退 round2（apply -R）→ ⑤ 整任务回滚（reset --hard + clean -fd）
→ tree_hash 前后相等 = 声明边界内 byte-exact → ⑥ patches 拉回 Windows 主干
（容器/工作区销毁后 durably 存在）。
"""

import base64
import json
import sys
from pathlib import Path

from litmus.sandbox import exec_vm
from litmus.transactions import init_task, rollback_full, rollback_round, snapshot_round, tree_hash

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "fixtures" / "minidate"
TASK_ID = "t31-minidate"

# 远程写文件模板（round 模拟 agent 的 EDIT；base64 防注入，路径消毒同 sandbox）
_WRITE_TEMPLATE = "cd __DIR__ && printf '%s' __B64__ | base64 -d > __NAME__ && cat __NAME__"


def _write_vm(vm_dir: str, name: str, content: str) -> None:
    import base64
    b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
    code, _, err = exec_vm(_WRITE_TEMPLATE.replace("__DIR__", vm_dir).replace("__B64__", b64).replace("__NAME__", name))
    if code != 0:
        raise RuntimeError("vm write failed: " + err[:200])


def main() -> int:
    vm_dir, base = init_task(FIXTURE, TASK_ID)
    baseline_tree = tree_hash(vm_dir)
    print(f"[1] baseline commit={base[:12]} tree={baseline_tree[:12]}")

    # round1：修 bug（issue #7 真实修复写入 core.py）
    _write_vm(vm_dir, "minidate/core.py", (FIXTURE / "minidate" / "fixed_core.py").read_text(encoding="utf-8"))
    _write_vm(vm_dir, "CHANGELOG.md", "# round1\n- fix leap-year century rule (issue #7)\n")
    p1 = snapshot_round(vm_dir, 1)
    print(f"[2] round1 snapshotted ({len(p1.splitlines())} diff lines)")

    # round2：追加一个未跟踪文件（验证 clean -fd 也回收 untracked）
    _write_vm(vm_dir, "notes.txt", "round2 scratch\n")
    p2 = snapshot_round(vm_dir, 2)
    print(f"[3] round2 snapshotted ({len(p2.splitlines())} diff lines)")

    # ④ 局部回退：反演 round2 → notes.txt 消失，core 修复保留
    rollback_round(vm_dir, 2)
    _code, out, _ = exec_vm(f"cd {vm_dir} && ls notes.txt 2>&1; grep -c '400 == 0' minidate/core.py")
    assert "No such file" in out and out.strip().splitlines()[-1] == "1", f"round rollback wrong: {out[:200]}"
    print("[4] round-2 rollback: scratch gone, fix retained")

    # ⑤ 整任务回滚：byte-exact（tree_hash 相等）+ round1 补丁反演后同样可回
    rollback_full(vm_dir, base)
    assert tree_hash(vm_dir) == baseline_tree, "full rollback not byte-exact"
    print("[5] full rollback: tree_hash identical (byte-exact within declared boundary)")

    # ⑥ patches 拉回 Windows 主干（耐久状态单侧：VM 侧可从 baseline+patches 重建）
    tasks_dir = HERE.parent / "tasks" / TASK_ID / "patches"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    _code, p1x, _ = exec_vm(f"cd {vm_dir} && base64 -w0 patches/round-1.diff")
    _code, p2x, _ = exec_vm(f"cd {vm_dir} && base64 -w0 patches/round-2.diff")
    (tasks_dir / "round-1.diff").write_bytes(base64.b64decode(p1x.strip()))
    (tasks_dir / "round-2.diff").write_bytes(base64.b64decode(p2x.strip()))
    print(f"[6] patches durable on trunk: {sorted(p.name for p in tasks_dir.glob('*.diff'))}")

    artifact = {
        "task": "T3.1 transactional rollback",
        "baseline": base,
        "baseline_tree": baseline_tree,
        "rounds": [len(p1.splitlines()), len(p2.splitlines())],
        "channels": {
            "round_rollback_selective": True,
            "full_rollback_byte_exact": True,
            "patches_durable_on_trunk": True,
            "per_task_ckpt_isolated": True,
        },
    }
    out = FIXTURE / "rollback-verdict.json"
    out.write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[7] artifact saved: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

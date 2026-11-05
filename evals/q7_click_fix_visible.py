"""Q7：贴已知修复 → 断网 hardened pytest → 判定 click-001 可判定性。

零成本：只 ssh/scp + docker run，不调 LLM、不写账本、不改规格。

判定：F2P 三条（全在 tests/test_utils/test_sentinel.py）修复前必须全 fail
（防恒真），贴已知修复后若全部翻 pass，说明 agent 对 src/click 的修改
对验证可见 = 任务可判定；否则修复不可见 = 不可判定。

用法：.venv\\Scripts\\python.exe -X utf8 evals/q7_click_fix_visible.py
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from litmus.regression import load_tasks
from litmus.sandbox import SSH_TARGET, put_dir, run_pytest_hardened

REPO = Path(__file__).parent.parent
CUR = Path(r"D:\computer\pycharm_house\curation")
BASE = CUR / "click-base"
FIX_FILE = CUR / "click-fix" / "src" / "click" / "_utils.py"
TASK_ID = "click-001"
IMAGE = "repo-click-001"
TARGETS = "tests/test_utils/test_sentinel.py"
TIMEOUT = 300


def _index(run) -> dict[str, str]:
    return {t.name: t.outcome for t in run.tests}


def main() -> int:
    task = next(t for t in load_tasks(REPO / "evals") if t.task_id == TASK_ID)
    f2p = task.fail_to_pass
    print(f"[0] F2P count={len(f2p)}")
    for name in f2p:
        print("   ", name)

    vm_dir = put_dir(BASE, TASK_ID)
    print(f"[1] deployed base -> {vm_dir}")

    pre = run_pytest_hardened(TASK_ID, IMAGE, targets=TARGETS, timeout=TIMEOUT)
    pi = _index(pre)
    print("[2] PRE ", {n: pi.get(n) for n in f2p})
    print(f"    exit={pre.exit_code} harness={pre.harness_error}")
    if pre.harness_error or not all(pi.get(n) == "fail" for n in f2p):
        print("[!] 修复前 F2P 未全 fail，防恒真前提不成立，判定中止")
        return 2

    remote = f"{SSH_TARGET}:{vm_dir}/src/click/_utils.py"
    r = subprocess.run(
        ["scp", str(FIX_FILE), remote],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=120,
    )
    if r.returncode != 0:
        print("[!] scp 修复失败:", r.stderr.strip())
        return 2
    print("[3] applied known fix -> src/click/_utils.py")

    post = run_pytest_hardened(TASK_ID, IMAGE, targets=TARGETS, timeout=TIMEOUT)
    qi = _index(post)
    print("[4] POST", {n: qi.get(n) for n in f2p})
    print(f"    exit={post.exit_code} harness={post.harness_error}")

    flipped = all(pi.get(n) == "fail" and qi.get(n) == "pass" for n in f2p)
    verdict = "可判定（修复可见，F2P fail→pass）" if flipped else "不可判定（修复不可见，F2P 仍 fail）"
    print(f"[5] VERDICT: {verdict}")
    return 0 if flipped else 1


if __name__ == "__main__":
    raise SystemExit(main())

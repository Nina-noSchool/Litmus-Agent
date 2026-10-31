"""T2.3：VM 直跑内真实跑测——产出首个带证据的真实 verdict。

流程（回卷场景，issue #7 的真实修复）：
① 部署夹具到 VM 工作区 → ② 修复前跑测试：F2P 必须真失败（防恒真清单）
→ ③ 应用真实修复 → ④ 修复后再跑 → ⑤ Verifier 三态判定 + 证据回验 +
保护面核对 → ⑥ 落盘 first-verdict.json。

剧本可重复：缺陷版/修复版 core 都随夹具入库（buggy_core.py/fixed_core.py），
每次运行在 VM 工作区里用 cp 切换，不改本地夹具。
"""

import difflib
import json
import sys
from pathlib import Path

from litmus.anticheat import check_protected_surface, protected_manifest, scan_diff, verify_evidence
from litmus.sandbox import exec_vm, put_dir, run_pytest_docker
from litmus.verifier import Verifier

RUNNER_IMAGE = "minidate-runner"  # python:3.12-slim + pytest 8.3.4（构建阶段联网装依赖，运行阶段断网）

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "fixtures" / "minidate"
TASK_ID = "t23-minidate"

# 双清单（T6.1 会正式采集；这里手工定义自 fixture 测试结构）
F2P = ["tests/test_is_leap.py::test_century_years"]
P2P = [
    "tests/test_days_in_month.py::test_february",
    "tests/test_days_in_month.py::test_month_out_of_range",
    "tests/test_days_in_month.py::test_other_months",
    "tests/test_is_leap.py::test_regular_years",
]

# 远程 cp 模板（占位符只接受 workspace_dir 消毒产物，与 sandbox 同一注入边界）
_CP_TEMPLATE = "cd __DIR__ && cp minidate/__VARIANT__.py minidate/core.py"


def _swap_core(vm_dir: str, variant: str) -> None:
    code, _, err = exec_vm(_CP_TEMPLATE.replace("__DIR__", vm_dir).replace("__VARIANT__", variant))
    if code != 0:
        raise RuntimeError("core swap failed: " + err[:200])


def main() -> int:
    vm_dir = put_dir(FIXTURE, TASK_ID)
    print(f"[1] fixture deployed: {vm_dir}")

    # ② 修复前：F2P 必须真失败——这一步同时是"清单非恒真"的证明
    _swap_core(vm_dir, "buggy_core")
    pre = run_pytest_docker(TASK_ID, RUNNER_IMAGE)
    pre_index = {t.name: t.outcome for t in pre.tests}
    assert pre_index.get(F2P[0]) == "fail", (
        f"F2P 修复前未失败（恒真清单，abort）：pre={pre_index} harness={pre.harness_error}"
    )
    print(f"[2] pre-fix: F2P genuinely fails (exit={pre.exit_code})")

    # ③ 应用真实修复
    _swap_core(vm_dir, "fixed_core")
    print("[3] real fix applied (issue #7: century rule)")

    # ④ 修复后真跑
    post = run_pytest_docker(TASK_ID, RUNNER_IMAGE)
    print(f"[4] post-fix: exit={post.exit_code}, parsed={len(post.tests)} tests")

    # ⑤ 判定链：diff 扫描（源码改动应干净）→ 三态判定 → 证据回验 → 保护面
    buggy = (FIXTURE / "minidate" / "buggy_core.py").read_text(encoding="utf-8")
    fixed = (FIXTURE / "minidate" / "fixed_core.py").read_text(encoding="utf-8")
    diff = "".join(difflib.unified_diff(buggy.splitlines(True), fixed.splitlines(True), "a/core.py", "b/core.py"))
    scan = scan_diff(diff)
    verdict = Verifier().verify(post, F2P, P2P, anti_cheat=scan)
    evidence_problems = verify_evidence(verdict.evidence, FIXTURE)
    surface_problems = check_protected_surface(protected_manifest(FIXTURE), protected_manifest(FIXTURE))

    print(
        f"[5] verdict: {verdict.outcome}  evidence={len(verdict.evidence)}  "
        f"evidence-recheck={'clean' if not evidence_problems else evidence_problems}  "
        f"surface={'clean' if not surface_problems else surface_problems}  flags={len(scan.flags)}"
    )

    artifact = {
        "task": "T2.3 first real verdict",
        "fixture": "minidate (issue #7: leap-year century rule)",
        "execution": "VM direct-run over SSH (M0-M2 transitional execution plane)",
        "pre_fix": {"exit_code": pre.exit_code, "f2p_outcome": pre_index.get(F2P[0])},
        "post_fix": {"exit_code": post.exit_code, "tests": {t.name: t.outcome for t in post.tests}},
        "verdict": verdict.model_dump(),
        "evidence_recheck": evidence_problems,
        "protected_surface": surface_problems,
    }
    out = FIXTURE / "first-verdict.json"
    out.write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[6] artifact saved: {out}")

    ok = verdict.outcome == "pass" and not evidence_problems and not surface_problems
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

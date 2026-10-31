"""T2.4：回归回放固化——真实链路验证三通道。

① 重走 T2.3 链路拿 pass → bake_replay（配方绑定镜像 hash + 保护面基线）
→ ② 同配方重跑：pass 复现 → ③ 人为污染（改测试文件）：报 unknown
→ ④ 结果翻转（换回缺陷 core）：报 unknown。落盘 replay-verdict.json。
"""

import json
import sys
from pathlib import Path

from litmus.sandbox import docker_image_id, exec_vm, put_dir, run_pytest_docker
from litmus.verifier import Verifier

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "fixtures" / "minidate"
TASK_ID = "t23-minidate"
RUNNER_IMAGE = "minidate-runner"

F2P = ["tests/test_is_leap.py::test_century_years"]
P2P = [
    "tests/test_days_in_month.py::test_february",
    "tests/test_days_in_month.py::test_month_out_of_range",
    "tests/test_days_in_month.py::test_other_months",
    "tests/test_is_leap.py::test_regular_years",
]

_CP_TEMPLATE = "cd __DIR__ && cp minidate/__VARIANT__.py minidate/core.py"
_POLLUTE_TEMPLATE = "cd __DIR__ && printf '\\n# POLLUTED\\n' >> tests/test_is_leap.py"

# 远程保护面 hash（sha256sum 逐文件，find 排序保证稳定）
_REMOTE_MANIFEST_TEMPLATE = (
    "cd __DIR__ && (find tests -name '*.py'; ls conftest.py pyproject.toml) "
    "| sort | xargs sha256sum 2>/dev/null"
)


def _remote_manifest(vm_dir: str) -> dict[str, str]:
    _code, out, _ = exec_vm(_REMOTE_MANIFEST_TEMPLATE.replace("__DIR__", vm_dir))
    manifest: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and " " not in parts[0]:
            manifest[parts[1].strip().lstrip("*")] = parts[0]
    return manifest


def _swap_core(vm_dir: str, variant: str) -> None:
    code, _, err = exec_vm(_CP_TEMPLATE.replace("__DIR__", vm_dir).replace("__VARIANT__", variant))
    if code != 0:
        raise RuntimeError(f"core swap failed: {err[:200]}")


def main() -> int:
    verifier = Verifier()
    results: dict = {}

    # ① 重走 T2.3 链路拿 pass
    vm_dir = put_dir(FIXTURE, TASK_ID)
    _swap_core(vm_dir, "buggy_core")
    pre = run_pytest_docker(TASK_ID, RUNNER_IMAGE)
    assert {t.name: t.outcome for t in pre.tests}.get(F2P[0]) == "fail", "F2P 修复前未失败（恒真清单）"
    _swap_core(vm_dir, "fixed_core")
    post = run_pytest_docker(TASK_ID, RUNNER_IMAGE)
    image_id = docker_image_id(RUNNER_IMAGE)
    baked = verifier.bake_replay(
        post, F2P, P2P, task_id=TASK_ID, targets="tests", image=RUNNER_IMAGE,
        image_id=image_id, eval_params={"model": None, "temperature": None, "max_tokens": None},
        protected_manifest=_remote_manifest(vm_dir),
    )
    print(f"[1] baked: verdict={baked.baked_verdict} image_id={image_id[:24]}...")

    # ② 同配方重跑：pass 复现
    runner = Verifier()
    rep1 = runner.replay(baked, run_tests=lambda: run_pytest_docker(TASK_ID, RUNNER_IMAGE),
                         current_manifest=_remote_manifest(vm_dir), current_image_id=docker_image_id(RUNNER_IMAGE))
    results["replay_clean"] = rep1.outcome
    print(f"[2] replay (clean env): {rep1.outcome}")

    # ③ 结果翻转：换回缺陷 core（世界漂移）→ unknown 而非 fail
    _swap_core(vm_dir, "buggy_core")
    rep2 = runner.replay(baked, run_tests=lambda: run_pytest_docker(TASK_ID, RUNNER_IMAGE),
                         current_manifest=_remote_manifest(vm_dir), current_image_id=docker_image_id(RUNNER_IMAGE))
    results["replay_flipped"] = rep2.outcome
    print(f"[3] replay (world flipped to buggy): {rep2.outcome} — {rep2.evidence[0].excerpt[:80]}")

    # ④ 人为污染：篡改受保护测试文件 → 基线不符 → unknown（且不再真跑）
    exec_vm(_POLLUTE_TEMPLATE.replace("__DIR__", vm_dir))
    rep3 = runner.replay(baked, run_tests=lambda: run_pytest_docker(TASK_ID, RUNNER_IMAGE),
                         current_manifest=_remote_manifest(vm_dir), current_image_id=docker_image_id(RUNNER_IMAGE))
    results["replay_polluted"] = rep3.outcome
    print(f"[4] replay (polluted test file): {rep3.outcome} — {rep3.evidence[0].excerpt[:80]}")

    artifact = {
        "task": "T2.4 replay hardening",
        "baked_image_id": image_id,
        "channels": {
            "clean_env_reproduces_pass": rep1.outcome == "pass",
            "world_flip_unknown_never_fail": rep2.outcome == "unknown",
            "polluted_test_file_unknown": rep3.outcome == "unknown",
        },
        "verdicts": {
            "clean": rep1.model_dump(),
            "flipped": rep2.model_dump(),
            "polluted": rep3.model_dump(),
        },
    }
    out = FIXTURE / "replay-verdict.json"
    out.write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[5] artifact saved: {out}")

    ok = all(artifact["channels"].values())
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

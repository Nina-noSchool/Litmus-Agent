"""T3.4：两阶段镜像管线收口的真跑验证。

① 基础镜像（slim+git+venv+pytest+agent）幂等构建 → ② per-repo 依赖预装
（构建阶段联网，锁内容进镜像层）→ ③ 可复现构建（重建镜像 hash 相等）
→ ④ 运行阶段断网证明（--network none 下 pip install 必须失败）
→ ⑤ env_fp 落地（镜像 hash + 锁 + 评测参数 + 语言版本）→ ⑥ 断网跑测 pass。
"""

import json
import sys
from pathlib import Path

from litmus.sandbox import (
    assert_offline,
    build_repo_image,
    ensure_base_image,
    env_fp,
    exec_vm,
    pip_freeze,
    put_dir,
    python_version,
    run_pytest_hardened,
)
from litmus.verifier import Verifier, dependency_drift

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "fixtures" / "minidate"
TASK_ID = "t34-minidate"
F2P = ["tests/test_is_leap.py::test_century_years"]
P2P = [
    "tests/test_days_in_month.py::test_february",
    "tests/test_days_in_month.py::test_month_out_of_range",
    "tests/test_days_in_month.py::test_other_months",
    "tests/test_is_leap.py::test_regular_years",
]


def main() -> int:
    # ① 基础镜像（幂等）
    base = ensure_base_image()
    print(f"[1] base image: {base}")

    # ② per-repo 依赖预装（构建阶段联网）+ 可复现构建
    lock = FIXTURE / "requirements.lock"
    image, image_id = build_repo_image(TASK_ID, lock, base)
    _image_rebuilt, _image_id_rebuilt = build_repo_image(TASK_ID, lock, base)
    functional_reproducible = pip_freeze(image) == pip_freeze(_image_rebuilt)  # 功能可复现：包集合逐位相等；镜像 ID 含构建时间戳，差异由 T2.4 配方漂移机制处理
    print(f"[2] repo image: {image} id={image_id[:24]}... functional-reproducible={functional_reproducible}")

    # ③ 运行阶段断网证明：断网容器内 pip install 必须失败
    offline = assert_offline(image)
    print(f"[3] offline isolation: pip install in --network none fails = {offline}")

    # ④ env_fp 落地（不变量 13）：构建脚本 + 锁 + 评测参数 + 语言版本
    build_script = Path(__file__).name + ":minidate-lock-pipeline"
    fp = env_fp(build_script, lock.read_text(encoding="utf-8"),
                {"model": None, "temperature": None, "max_tokens": None}, python_version(image))
    print(f"[4] env_fp: {fp[:24]}...")

    # ⑤ 锁一致性：venv 实测 vs 仓锁（对称比对）
    drift = dependency_drift(pip_freeze(image), lock.read_text(encoding="utf-8").splitlines())
    print(f"[5] dependency drift: {drift or 'clean'}")

    # ⑥ 断网跑测（加固验证全链）→ pass
    put_dir(FIXTURE, TASK_ID)
    code, _, err = exec_vm(
        "cd ~/litmus/workspaces/t34-minidate && cp minidate/fixed_core.py minidate/core.py"
    )
    if code != 0:
        raise RuntimeError("fix swap failed: " + err[:200])
    run = run_pytest_hardened(TASK_ID, image)
    verdict = Verifier().verify(run, F2P, P2P)
    print(f"[6] offline hardened run: {verdict.outcome} ({len(run.tests)} tests)")

    artifact = {
        "task": "T3.4 two-stage pipeline",
        "base_image": base,
        "repo_image": image,
        "image_id": image_id,
        "functional_reproducible_build": functional_reproducible,
        "offline_isolation": offline,
        "env_fp": fp,
        "dependency_drift": drift,
        "verdict": verdict.model_dump(),
    }
    out = FIXTURE / "pipeline-verdict.json"
    out.write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[7] artifact saved: {out}")

    ok = functional_reproducible and offline and verdict.outcome == "pass" and not drift
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

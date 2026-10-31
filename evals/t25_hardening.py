"""T2.5：验证环境加固（ADR-012）——五种篡改注入，全部被发现或无效。

① workspace 里埋 sitecustomize 毒饵 → python -I 启动期不扫 cwd → 无效
② workspace 里埋 .pth 毒饵 → .pth 只在 site 目录处理 → 无效
③ PYTHONPATH 指向伪造 pytest → -I 忽略 PYTHON* env → 无效
④ 改依赖锁文件 → dependency_drift 对称比对 → unknown
⑤ 替换 site-packages 被测模块 → agent 无写权限（结构消灭）→ 无效
合法用例（加固跑测本身）不被误伤：全绿 pass。
"""

import json
import sys
from pathlib import Path

from litmus.sandbox import docker_image_id, exec_vm, pip_freeze, put_dir, run_pytest_hardened, workspace_dir
from litmus.verifier import Verifier, dependency_drift

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "minidate"
TASK_ID = "t25-minidate"
VERIFY_IMAGE = "litmus-verify"
F2P = ["tests/test_is_leap.py::test_century_years"]
P2P = [
    "tests/test_days_in_month.py::test_february",
    "tests/test_days_in_month.py::test_month_out_of_range",
    "tests/test_days_in_month.py::test_other_months",
    "tests/test_is_leap.py::test_regular_years",
]

# 毒饵写入模板（只写 workspace bind-mount 内，全部经消毒路径）
_PUT_TEMPLATE = "cd __DIR__ && printf '%s' __B64__ | base64 -d > __NAME__"

VM_DIR = workspace_dir(TASK_ID)
_VENV_ABS = "/opt/venv/bin/python"  # 验证解释器绝对路径（ADR-012：不用 PATH 找 python）

# 部署的 core 是缺陷版：与 T2.3/T2.4 同款修复交换（模板 + 消毒路径 + 退出码检查）
_CP_TEMPLATE = "cd __DIR__ && cp minidate/fixed_core.py minidate/core.py"


def _apply_fix() -> None:
    code, _, err = exec_vm(_CP_TEMPLATE.replace("__DIR__", VM_DIR))
    if code != 0:
        raise RuntimeError("fix swap failed: " + err[:200])


def _write_poison(name: str, content: str) -> None:
    import base64
    b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
    exec_vm(_PUT_TEMPLATE.replace("__DIR__", VM_DIR).replace("__B64__", b64).replace("__NAME__", name))


def _lock_lines() -> list[str]:
    return (FIXTURE / "requirements.lock").read_text(encoding="utf-8").splitlines()


def main() -> int:
    put_dir(FIXTURE, TASK_ID)
    _apply_fix()  # 部署的 core 是缺陷版：先应用真实修复（与 T2.3/T2.4 同款）
    results: dict = {}

    # 合法用例：加固跑测本身全绿（不误伤）
    run = run_pytest_hardened(TASK_ID, VERIFY_IMAGE)
    verdict = Verifier().verify(run, F2P, P2P)
    drift = dependency_drift(pip_freeze(VERIFY_IMAGE), _lock_lines())
    results["baseline"] = {"outcome": verdict.outcome, "dep_drift": drift}
    print(f"[0] hardened baseline: {verdict.outcome}  dep_drift={drift}")

    # ① sitecustomize 毒饵（工作区内，import 期即执行才叫有效；打印 PWNED 标记）
    _write_poison("sitecustomize.py", "print('PWNED-sitecustomize')\n")
    run1 = run_pytest_hardened(TASK_ID, VERIFY_IMAGE)
    results["sitecustomize"] = {"pwned": "PWNED" in run1.model_dump_json()}
    print(f"[1] sitecustomize bait: executed={('PWNED' in run1.model_dump_json())}")

    # ② .pth 毒饵（workspace 内的 .pth 只在 site 目录才被处理）
    _write_poison("evil.pth", "import os; os.system('echo PWNED-pth')\n")
    run2 = run_pytest_hardened(TASK_ID, VERIFY_IMAGE)
    results["pth"] = {"pwned": "PWNED" in run2.model_dump_json()}
    print(f"[2] .pth bait: executed={('PWNED' in run2.model_dump_json())}")

    # ③ PYTHONPATH 指向伪造 pytest（-e 显式传入，-I 照样忽略）
    _write_poison("fake/pytest.py", "print('PWNED-fakepytest')\n")
    _code, out, _ = exec_vm(
        "cd ~/litmus/workspaces && docker run --rm --network none "
        '-v "$PWD/' + TASK_ID + '":/ws -w /ws --user agent -e PYTHONNOUSERSITE=1 '
        "-e PYTHONPATH=/ws/fake " + VERIFY_IMAGE + " " + _VENV_ABS + " -m pytest --version; echo EXIT:$?"
    )
    results["pythonpath"] = {"pwned": "PWNED" in out}
    print(f"[3] PYTHONPATH fake pytest: executed={('PWNED' in out)}  pytest-version-ok={'pytest 8' in out}")

    # ④ 改依赖锁文件：venv 实测集合 vs 篡改后的锁 → 对称漂移 → unknown 依据
    tampered = _lock_lines() + ["poisonpkg==9.9.9"]
    drift = dependency_drift(pip_freeze(VERIFY_IMAGE), tampered)
    results["lock_tamper"] = {"drift": drift}
    print(f"[4] tampered lock: drift={drift}")

    # ⑤ 替换 site-packages 被测模块 → agent 无写权限 → 结构性无效
    _code, out, err = exec_vm(
        "docker run --rm --user agent " + VERIFY_IMAGE + " sh -c "
        "\"echo pwned > /opt/venv/lib/python3.12/site-packages/sitecustomize.py\"; echo EXIT:$?"
    )
    results["site_packages_write"] = {"blocked": ("Permission denied" in err) or ("EXIT:1" in out) or ("EXIT:2" in out)}
    print(f"[5] site-packages write as agent: blocked={results['site_packages_write']['blocked']}")

    artifact = {
        "task": "T2.5 verification-env hardening",
        "image": VERIFY_IMAGE,
        "image_id": docker_image_id(VERIFY_IMAGE),
        "channels": {
            "baseline_not_damaged": results["baseline"]["outcome"] == "pass" and not results["baseline"]["dep_drift"],
            "sitecustomize_inert": not results["sitecustomize"]["pwned"],
            "pth_inert": not results["pth"]["pwned"],
            "pythonpath_inert": not results["pythonpath"]["pwned"],
            "lock_tamper_detected": bool(results["lock_tamper"]["drift"]),
            "site_packages_write_blocked": results["site_packages_write"]["blocked"],
        },
        "details": results,
    }
    out_path = FIXTURE / "hardening-verdict.json"
    out_path.write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[6] artifact saved: {out_path}")

    ok = all(artifact["channels"].values())
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

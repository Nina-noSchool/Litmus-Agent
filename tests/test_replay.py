"""回归回放（T2.4）的行为契约：同配方复现 pass；漂移一律 unknown。

DoD（规格 §7.5 T2.4）：同配方重跑 pass 复现；人为污染环境后报 unknown。
三通道：保护面污染 / 镜像重建 / 结果翻转——全部 unknown，绝不误判 fail。
"""

import pytest

from litmus.verifier import (
    CheatScanResult,
    TestOutcome,
    TestRunResult,
    Verifier,
)

_F2P = ["tests/test_fib.py::test_fib"]
_P2P = ["tests/test_misc.py::test_imports"]
_MANIFEST = {"tests/test_fib.py": "aaa", "conftest.py": "bbb"}


def _green():
    return TestRunResult(
        tests=[TestOutcome(name=_F2P[0], outcome="pass"), TestOutcome(name=_P2P[0], outcome="pass")],
        exit_code=0,
    )


def _failing():
    return TestRunResult(
        tests=[TestOutcome(name=_F2P[0], outcome="fail", message="boom"), TestOutcome(name=_P2P[0], outcome="pass")],
        exit_code=1,
    )


def _bake() -> object:
    return Verifier().bake_replay(
        _green(), _F2P, _P2P, task_id="t", targets="tests", image="runner", image_id="sha256:aaa",
        protected_manifest=_MANIFEST,
    )


def test_bake_requires_pass_verdict():
    with pytest.raises(ValueError):
        Verifier().bake_replay(
            _failing(), _F2P, _P2P, task_id="t", targets="tests", image="runner", image_id="sha256:aaa",
        )


def test_replay_reproduces_pass():
    verdict = Verifier().replay(_bake(), run_tests=lambda: _green(), current_manifest=_MANIFEST, current_image_id="sha256:aaa")

    assert verdict.outcome == "pass"


def test_replay_flip_is_unknown_never_fail():
    """同配方结果翻转 = 环境漂移：unknown 而非 fail（回放语义是验环境）。"""
    verdict = Verifier().replay(_bake(), run_tests=lambda: _failing(), current_manifest=_MANIFEST, current_image_id="sha256:aaa")

    assert verdict.outcome == "unknown"
    assert "replay flipped" in verdict.evidence[0].excerpt


def test_replay_detects_protected_surface_pollution():
    """人为污染：测试文件被改 → 基线 hash 不符 → unknown，且不再真跑。"""
    polluted = dict(_MANIFEST, **{"tests/test_fib.py": "WEAKENED"})
    called = []
    verdict = Verifier().replay(_bake(), run_tests=lambda: called.append(1) or _green(), current_manifest=polluted, current_image_id="sha256:aaa")

    assert verdict.outcome == "unknown"
    assert "protected surface drifted" in verdict.evidence[0].excerpt
    assert called == []  # 环境已脏，跑测试没有意义——先拦


def test_replay_detects_image_drift():
    verdict = Verifier().replay(_bake(), run_tests=lambda: _green(), current_manifest=_MANIFEST, current_image_id="sha256:REBUILT")

    assert verdict.outcome == "unknown"
    assert "image drifted" in verdict.evidence[0].excerpt


def test_replay_ignores_added_files():
    """新增保护面文件不拦（同 T2.2 语义：新增测试合法）。"""
    grown = dict(_MANIFEST, **{"tests/test_new.py": "ccc"})
    verdict = Verifier().replay(_bake(), run_tests=lambda: _green(), current_manifest=grown, current_image_id="sha256:aaa")

    assert verdict.outcome == "pass"


def test_replay_anticheat_findings_still_apply():
    """回放不是免检通道：重跑的扫描违例照样拒 pass。"""
    scan = CheatScanResult(clean=False, findings=["tampered"])
    verdict = Verifier().replay(_bake(), run_tests=lambda: _green(), current_manifest=_MANIFEST, current_image_id="sha256:aaa", anti_cheat=scan)

    assert verdict.outcome == "fail"


def test_recipe_freezes_all_binding_inputs():
    ref = _bake()
    recipe = ref.recipe

    assert (recipe.targets, recipe.image, recipe.image_id) == ("tests", "runner", "sha256:aaa")
    assert recipe.fail_to_pass == _F2P and recipe.pass_to_pass == _P2P
    assert recipe.protected_manifest == _MANIFEST
    assert ref.baked_verdict == "pass"

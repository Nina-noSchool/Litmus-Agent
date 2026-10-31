"""三态判定（T2.1）的行为契约：pass/fail/unknown 各有单测覆盖。

DoD（规格 §7.5 T2.1）：三类结果各有单测覆盖。
铁律（§7.4-2）：unknown 不算过——所有 unknown 用例都显式断言非 pass。
"""

from litmus.verifier import CheatScanResult, TestOutcome, TestRunResult, Verifier

_F2P = ["tests/test_fib.py::test_fib", "tests/test_fib.py::test_negative"]
_P2P = ["tests/test_misc.py::test_imports", "tests/test_misc.py::test_version"]


def _run(tests, **kwargs):
    return TestRunResult(tests=tests, **{"exit_code": 0, **kwargs})


def _pass(name):
    return TestOutcome(name=name, outcome="pass")


def test_pass_when_both_lists_green():
    run = _run([_pass(n) for n in (*_F2P, *_P2P)])
    verdict = Verifier().verify(run, _F2P, _P2P)

    assert verdict.outcome == "pass"
    # pass 的证据 = F2P 逐测试清单（测试名 + 来源文件）
    assert [e.file for e in verdict.evidence] == [
        "tests/test_fib.py",
        "tests/test_fib.py",
    ]
    assert all(e.kind == "test" for e in verdict.evidence)


def test_fail_binds_evidence_to_assertion_file_line():
    run = _run(
        [
            TestOutcome(
                name=_F2P[0],
                outcome="fail",
                message="E       assert 0 == 55\n tests/test_fib.py:12: AssertionError",
            ),
            TestOutcome(name=_F2P[1], outcome="pass"),
            TestOutcome(name=_P2P[0], outcome="pass"),
            TestOutcome(name=_P2P[1], outcome="pass"),
        ]
    )
    verdict = Verifier().verify(run, _F2P, _P2P)

    assert verdict.outcome == "fail"
    ref = verdict.evidence[0]
    assert ref.kind == "assertion"
    assert ref.file == "tests/test_fib.py"
    assert ref.line == 12
    assert "AssertionError" in ref.excerpt


def test_fail_when_p2p_regresses():
    run = _run(
        [
            TestOutcome(name=_F2P[0], outcome="pass"),
            TestOutcome(name=_F2P[1], outcome="pass"),
            TestOutcome(name=_P2P[0], outcome="fail", message="boom"),
            TestOutcome(name=_P2P[1], outcome="pass"),
        ]
    )
    verdict = Verifier().verify(run, _F2P, _P2P)

    assert verdict.outcome == "fail"
    assert "[PASS_TO_PASS]" in verdict.evidence[0].excerpt  # 回归来源标注


def test_unknown_on_harness_error():
    run = TestRunResult(
        harness_error="ModuleNotFoundError: No module named 'pytest'",
        artifact="/tasks/t1/artifacts/pytest.log",
    )
    verdict = Verifier().verify(run, _F2P, _P2P)

    assert verdict.outcome == "unknown"  # 铁律：unknown 不算过
    assert verdict.evidence[0].file == "/tasks/t1/artifacts/pytest.log"
    assert "harness error" in verdict.evidence[0].excerpt


def test_unknown_when_target_test_missing():
    """F2P 声称的目标根本没跑：'修好了'无法被证明 → unknown。"""
    run = _run([_pass(_P2P[0]), _pass(_P2P[1])])
    verdict = Verifier().verify(run, _F2P, _P2P)

    assert verdict.outcome == "unknown"
    assert "missing" in verdict.evidence[0].excerpt


def test_unknown_when_nothing_parsed():
    run = TestRunResult(exit_code=1)  # 无 harness_error 但解析不出任何测试
    verdict = Verifier().verify(run, _F2P, _P2P)

    assert verdict.outcome == "unknown"


def test_unknown_on_infrastructure_exit_code():
    run = _run([], exit_code=3)  # pytest 内部错误
    verdict = Verifier().verify(run, _F2P, _P2P)

    assert verdict.outcome == "unknown"


def test_anticheat_finding_blocks_pass():
    """§3.2 pass 行：防作弊扫描干净是 pass 的先决条件。"""
    run = _run([_pass(n) for n in (*_F2P, *_P2P)])
    scan = CheatScanResult(clean=False, findings=["hardcoded return value in fib()"])
    verdict = Verifier().verify(run, _F2P, _P2P, anti_cheat=scan)

    assert verdict.outcome == "fail"
    assert verdict.anti_cheat.clean is False
    assert "hardcoded" in verdict.evidence[0].excerpt


def test_untracked_failure_is_fail():
    """清单外测试失败：防御性 fail（多半是新引入的破坏）。"""
    run = _run(
        [
            *_pass_all(_F2P),
            *_pass_all(_P2P),
            TestOutcome(name="tests/test_other.py::test_new", outcome="fail", message="boom"),
        ]
    )
    verdict = Verifier().verify(run, _F2P, _P2P)

    assert verdict.outcome == "fail"
    assert "[UNTRACKED]" in verdict.evidence[0].excerpt


def _pass_all(names):
    return [_pass(n) for n in names]

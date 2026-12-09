"""B1 归因插桩（ADR-039）的契约：七规则分支各自标注 rule id。

覆盖面：
- fail 路径：anti-cheat / f2p-fail / p2p-fail / untracked-fail；
- unknown 路径：harness / targets-missing / no-results / mutation-survived；
- pass 路径：gate-pass；
- known_failures 放行的基线红不影响 gate-pass 标注；
- governed 账面：run_tests committed payload 携带 rule（归因积累的入口）。
"""

from litmus.events import StateStore
from litmus.governed_runner import GovernedRunner
from litmus.verifier import TestOutcome, TestRunResult, Verifier
from tests.test_governed_runner import TASK, _make_fixture


def _run(outcomes):
    return TestRunResult(tests=[TestOutcome(name=n, outcome=o) for n, o in outcomes])


def test_rule_fail_paths():
    v = Verifier()
    # F2P fail
    r1 = v.verify(_run([("t1", "fail")]), ["t1"], [])
    assert r1.rule == "f2p-fail"
    # P2P fail
    r2 = v.verify(_run([("t1", "pass"), ("t2", "fail")]), [], ["t2"])
    assert r2.rule == "p2p-fail"
    # UNTRACKED fail
    r3 = v.verify(_run([("t1", "pass"), ("extra", "fail")]), [], ["t1"])
    assert r3.rule == "untracked-fail"
    # 防作弊违例
    from litmus.verifier import CheatScanResult

    dirty = CheatScanResult(clean=False, findings=["x"])
    r4 = v.verify(_run([("t1", "pass")]), ["t1"], [], anti_cheat=dirty)
    assert r4.rule == "anti-cheat"


def test_rule_unknown_paths():
    v = Verifier()
    r1 = v.verify(TestRunResult(harness_error="docker dead"), ["t"], [])
    assert r1.rule == "harness"
    r2 = v.verify(TestRunResult(exit_code=3), ["t"], [])
    assert r2.rule == "harness"
    # 目标缺失
    r3 = v.verify(TestRunResult(tests=[TestOutcome(name="other", outcome="pass")]), ["t"], [])
    assert r3.rule == "targets-missing"
    # 无结果（清单为空时才轮到 no-results——目标缺失先行短路）
    r4 = v.verify(TestRunResult(tests=[]), [], [])
    assert r4.rule == "no-results"
    # 变异存活
    r5 = v.verify(
        TestRunResult(tests=[TestOutcome(name="t", outcome="pass")]),
        ["t"], [], mutation_survived=True,
    )
    assert r5.rule == "mutation-survived"


def test_rule_pass_and_known_failures_exempt():
    v = Verifier()
    # 干净 pass
    r1 = v.verify(
        TestRunResult(tests=[TestOutcome(name="t", outcome="pass")]),
        ["t"], [],
    )
    assert r1.rule == "gate-pass"
    # known_failures 放行的基线红不影响 gate-pass 标注
    r2 = v.verify(
        TestRunResult(tests=[TestOutcome(name="legacy", outcome="fail"),
                             TestOutcome(name="t", outcome="pass")]),
        ["t"], [], known_failures={"legacy"},
    )
    assert r2.rule == "gate-pass"


def test_governed_payload_records_rule(tmp_path):
    """组装根的 run_tests 账面携带 rule——归因积累的入口（消融/业务运行
    每次验证都自动沉淀一条）。直接调 _verify() 绕过六态循环，读账本断言。"""
    import litmus.governed_runner as gov

    monkey_fixture = tmp_path / "fx"
    _make_fixture(monkey_fixture)
    store = tmp_path / "store"

    gov.init_task = lambda staging, task_id: ("~/litmus/workspaces/x", "base")
    gov.tree_hash = lambda vm_dir: "t0"
    gov._sync_world = lambda fixture, staging, vm_dir: ["sync"]

    f2p, p2p = TASK.fail_to_pass[0], TASK.pass_to_pass[0]
    runs = iter([
        TestRunResult(tests=[TestOutcome(name=f2p, outcome="fail"),
                             TestOutcome(name=p2p, outcome="pass")]),
        TestRunResult(tests=[TestOutcome(name=f2p, outcome="pass"),
                             TestOutcome(name=p2p, outcome="pass")]),
    ])
    gov.run_pytest_hardened = lambda tid, image, targets="tests", timeout=600: next(runs)
    gov.snapshot_round = lambda vm_dir, n: f"patch-{n}"
    gov.net_diff = lambda vm_dir, base_commit: ""
    gov.reset_worktree = lambda vm_dir, base_commit: None
    gov.reset_worktree = lambda vm_dir, base_commit: None

    gr = GovernedRunner(TASK, monkey_fixture, "img", None, store, staging=tmp_path / "staging")

    gr._verify()  # r1: F2P fail
    gr._verify()  # r2: gate-pass（同一次 run 结果不变？不——hardened lambda 迭代器）

    events = StateStore(store).replay(TASK.task_id)
    rules = [e.payload.get("rule") for e in events
             if e.action == "run_tests" and e.phase == "committed"]
    assert rules == ["f2p-fail", "gate-pass"]  # r1 F2P fail → r2 gate-pass


def _pass_script_gov(fixture):
    from litmus.llm import LLMResponse

    return [
        LLMResponse(content="plan"),
        LLMResponse(content="located"),
        LLMResponse(content="edited"),
        LLMResponse(content="tested"),
        LLMResponse(content="repair edit"),  # REPAIR 后的 EDIT 回合（空轮合法）
        LLMResponse(content="re-tested"),  # TEST 回合 → 第二次 verify pass
    ]

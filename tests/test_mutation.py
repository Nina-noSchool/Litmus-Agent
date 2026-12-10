"""mutation（变异抽检 VM 执行器）的契约测试——全离线，VM 跑测打桩。"""

import tempfile
from pathlib import Path

import litmus.mutation as mut
from litmus.sandbox import TestRunResult


def test_runner_applies_mutant_to_isolated_copy_and_reports_survival(tmp_path, monkeypatch):
    """变异只写副本；全绿 = 存活（测试没抓住行为变化）。"""
    work = tmp_path / "staging"
    (work / "src").mkdir(parents=True)
    (work / "src" / "core.py").write_text("if a > 0:\n    return 1\n", encoding="utf-8")
    (work / "README").write_text("keep", encoding="utf-8")

    seen = {}

    def fake_run(task_id, image, targets="tests", timeout=600):
        seen["id"] = task_id
        return TestRunResult(tests=[], exit_code=0, artifact="fake")

    monkeypatch.setattr(mut, "run_pytest_hardened", fake_run)
    events = []
    runner = mut.make_mutation_runner("t-001", "img:1", work, on_event=events.append)

    survived = runner({"src/core.py": "if a >= 0:\n    return 1\n"})

    assert survived is True
    assert seen["id"] == "t-001-mutation"
    assert (work / "src" / "core.py").read_text(encoding="utf-8") == "if a > 0:\n    return 1\n"  # 原件未变
    assert events[-1]["outcome"] == "survived"

    # 临时目录已清理
    assert not list(Path(tempfile.gettempdir()).glob("litmus-mutation-*"))


def test_runner_reports_killed_on_test_failure(tmp_path, monkeypatch):
    """测试红 = 变异被杀死。"""
    work = tmp_path / "staging"
    work.mkdir()
    (work / "core.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(
        mut,
        "run_pytest_hardened",
        lambda *a, **k: TestRunResult(tests=[], exit_code=1, artifact="fake"),
    )
    runner = mut.make_mutation_runner("t-002", "img:1", work)
    assert runner({"core.py": "x = 2\n"}) is False


def test_runner_treats_harness_error_as_not_survived(tmp_path, monkeypatch):
    """跑测环境坏了 ≠ 变异存活——如实留账，不制造假通过。"""
    work = tmp_path / "staging"
    work.mkdir()
    (work / "core.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(
        mut,
        "run_pytest_hardened",
        lambda *a, **k: TestRunResult(tests=[], exit_code=None, artifact="fake", harness_error="docker missing"),
    )
    events = []
    runner = mut.make_mutation_runner("t-003", "img:1", work, on_event=events.append)
    assert runner({"core.py": "x = 2\n"}) is False
    assert events[-1]["action"] == "mutation-error"


def test_runner_rejects_unsafe_path(tmp_path, monkeypatch):
    """路径穿越进不来——变异不写工作区之外。"""
    work = tmp_path / "staging"
    work.mkdir()
    called = []
    monkeypatch.setattr(mut, "run_pytest_hardened", lambda *a, **k: called.append(1))
    events = []
    runner = mut.make_mutation_runner("t-004", "img:1", work, on_event=events.append)
    assert runner({"../escape.py": "x = 1\n"}) is False
    assert not called
    assert events[-1]["reason"] == "unsafe path"



def test_eval_drivers_wire_mutation_runner():
    """评测驱动必须传 mutation_runner——否则闸门装了端到端仍不跑。

    回归风险：GovernedRunner 侧接线完成，但两个评测脚本仍用旧构造调用，
    端到端跑出来还是"没闸门"的 pass。源码级锁住这个接线。
    """
    evals = Path(__file__).resolve().parents[1] / "evals"
    for name in ("rerun-governed-2026-12-09.py", "repeat-verify-2026-12-09.py"):
        src = (evals / name).read_text(encoding="utf-8")
        # 接线形态：构造期传参 mutation_runner=make_mutation_runner(...)
        # 或构造后回填 gr.mutation_runner = make_mutation_runner(...)——都要真的指向工厂
        assert (
            "mutation_runner=make_mutation_runner(" in src
            or "mutation_runner = make_mutation_runner(" in src
        ), name

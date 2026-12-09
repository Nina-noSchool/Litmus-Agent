"""业务模式（ADR-036 W1—W5）的离线契约——分级治理入口 + 业务裁决语义。

覆盖面：
- W1：collect_baseline（稳定绿交集 / 已知失败并集 / 弱基线注记）+
  Verifier.known_failures（基线红放行、新破仍 fail、P2P 照常强制）
- W2/W3：run_headless 分级分发（unknown 语言 / Docker 缺位 → None 显式
  降级；happy path → 基线注入 task + 退出码映射）；cli -p 分发
- W5：无稳定绿测试 → test_mode=False → 裁决 = 防作弊关（干净 pass / 触
  保护面 fail）
全部离线：exec_vm / GovernedRunner / capture_baseline 换进程内假件。
"""

import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import litmus.business as biz
from litmus import cli
from litmus.governed_runner import GovernedRunner
from litmus.regression import TaskInstance, collect_baseline
from litmus.verifier import TestOutcome, TestRunResult, Verifier


def test_collect_baseline_green_intersection_and_known_fail():
    """两遍跑：绿集取交集（闪失不配当基线），其余全部进已知失败。"""
    runs = iter([
        TestRunResult(tests=[
            TestOutcome(name="a", outcome="pass"),
            TestOutcome(name="b", outcome="pass"),
            TestOutcome(name="flaky", outcome="fail"),
            TestOutcome(name="legacy-red", outcome="fail"),
        ]),
        TestRunResult(tests=[
            TestOutcome(name="a", outcome="pass"),
            TestOutcome(name="b", outcome="fail"),  # b 二遍红 = 闪失
            TestOutcome(name="flaky", outcome="pass"),
            TestOutcome(name="legacy-red", outcome="fail"),
        ]),
    ])
    green, known, note = collect_baseline(lambda: next(runs), runs=2)
    assert green == ["a"]
    assert known == ["b", "flaky", "legacy-red"]  # 闪失红也放行（业务可用性优先）
    assert note == "baseline:2run"


def test_collect_baseline_weak_single_run():
    green, known, note = collect_baseline(
        lambda: TestRunResult(tests=[TestOutcome(name="x", outcome="pass")]), runs=1
    )
    assert green == ["x"] and known == [] and note == "weak:1run"


def test_collect_baseline_harness_error_raises():
    bad = TestRunResult(harness_error="docker dead")
    with pytest.raises(ValueError):
        collect_baseline(lambda: bad, runs=2)


def test_verifier_known_failures_pass_through():
    """基线已红（known_failures）→ 规则 6 放行；不在名单里的新失败仍 fail。"""
    legacy_only = TestRunResult(tests=[TestOutcome(name="legacy-red", outcome="fail")])
    ok = Verifier().verify(legacy_only, [], [], known_failures={"legacy-red"})
    assert ok.outcome == "pass"  # 预存失败不是本次改坏的
    strict = Verifier().verify(legacy_only, [], [])
    assert strict.outcome == "fail"
    assert strict.evidence[0].excerpt.startswith("[UNTRACKED]")
    mixed = TestRunResult(tests=[
        TestOutcome(name="legacy-red", outcome="fail"),
        TestOutcome(name="newly-broken", outcome="fail"),
    ])
    mixed_v = Verifier().verify(mixed, [], [], known_failures={"legacy-red"})
    assert mixed_v.outcome == "fail"  # 新破的测试照常 fail（豁免不是大赦）


def test_verifier_p2p_still_enforced_with_known_failures():
    run = TestRunResult(tests=[TestOutcome(name="t1", outcome="fail")])
    v = Verifier().verify(run, [], ["t1"], known_failures={"t1"})
    assert v.outcome == "fail"  # P2P 语义不受 known_failures 豁免（规则 5 先于 6）


def test_business_task_synthesis(tmp_path):
    from litmus.business import Baseline, business_task

    task = business_task("fix the leap bug", tmp_path, "java", Baseline(["t1"], ["r1"], "baseline:2run"))
    assert task.task_id.startswith("biz-") and task.language == "java"
    assert task.pass_to_pass == ["t1"] and task.known_failures == ["r1"]
    assert task.fail_to_pass == []  # 业务口径：金标准清单缺位
    assert "ADR-036" in task.source


# ---- run_headless 分级分发（W2/W3）----------------------------------------


class FakeGR:
    """进程内 GovernedRunner 替身：捕获构造参数与 run 调用。"""

    last = None
    stage_file: tuple[str, str] | None = None  # (rel, content)——交付链验证用

    def __init__(self, task, fixture, image, llm, store, max_repair_rounds=2):
        self.task = task
        self.image = image
        self.store = store
        self.vm_dir = "~/litmus/workspaces/" + task.task_id
        self.test_mode = True
        self.staging = Path(tempfile.mkdtemp(prefix="litmus-fakegr-"))
        FakeGR.last = self

    def run(self, prompt):
        self.ran = prompt
        self.last_verdict = SimpleNamespace(outcome="pass", evidence=[])
        if FakeGR.stage_file is not None:
            rel, content = FakeGR.stage_file
            p = self.staging / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")


class FakeStore:
    def __init__(self, path):
        pass

    def replay(self, task_id):
        return [SimpleNamespace(state="DONE", payload={"verdict": "pass"})]


def _repo(tmp_path: Path, marker: str = "pyproject.toml") -> Path:
    (tmp_path / marker).write_text("[project]", encoding="utf-8")
    return tmp_path


def test_run_headless_unknown_language_falls_back(tmp_path, capsys):
    code = biz.run_headless("fix it", cwd=tmp_path, llm=object())  # 无 pyproject/pom
    assert code is None  # 治理不可用 → 调用方显式降级
    assert "NOT verified" in capsys.readouterr().out


def test_run_headless_docker_unreachable_falls_back(tmp_path, monkeypatch, capsys):
    _repo(tmp_path)
    monkeypatch.setattr(biz, "docker_reachable", lambda: False)
    code = biz.run_headless("fix it", cwd=_repo(tmp_path), llm=object())
    assert code is None
    assert "docker unreachable" in capsys.readouterr().out


def test_run_headless_happy_path_wires_baseline(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    monkeypatch.setattr(biz, "docker_reachable", lambda: True)
    monkeypatch.setattr(biz, "build_biz_image", lambda key, cwd, lang: ("img-biz", "bake ok"))
    monkeypatch.setattr(biz, "capture_baseline", lambda image, key, lang, vm_dir, runs=2: biz.Baseline(["t1", "t2"], ["r1"], "baseline:2run"))
    monkeypatch.setattr(biz, "GovernedRunner", FakeGR)
    monkeypatch.setattr(biz, "StateStore", FakeStore)
    FakeGR.stage_file = ("fixed_thing.py", "the fix\n")

    code = biz.run_headless("fix it", cwd=repo, llm=object())
    assert code == 0  # FakeStore DONE payload = pass
    gr = FakeGR.last
    assert gr.ran == "fix it" and gr.image == "img-biz"
    assert gr.task.pass_to_pass == ["t1", "t2"]  # 基线注入 task（构造后、run 前）
    assert gr.task.known_failures == ["r1"]
    assert gr.test_mode is True
    # 交付链（ADR-036 狗粮实证补齐）：pass 后 staging 的修改送回用户仓库
    assert (repo / "fixed_thing.py").read_text(encoding="utf-8") == "the fix\n"
    FakeGR.stage_file = None


def test_run_headless_no_tests_degrades_to_no_test_mode(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    monkeypatch.setattr(biz, "docker_reachable", lambda: True)
    monkeypatch.setattr(biz, "build_biz_image", lambda key, cwd, lang: ("img", "base-only"))
    monkeypatch.setattr(biz, "capture_baseline", lambda image, key, lang, vm_dir, runs=2: biz.Baseline([], [], "baseline:2run"))
    monkeypatch.setattr(biz, "GovernedRunner", FakeGR)
    monkeypatch.setattr(biz, "StateStore", FakeStore)

    code = biz.run_headless("fix it", cwd=repo, llm=object())
    assert code == 0
    assert FakeGR.last.test_mode is False  # W5：无稳定绿 → 防作弊关口径


# ---- W5：无测试口径的裁决 = 防作弊关 ---------------------------------------


def _governed_runner(tmp_path: Path, test_mode: bool) -> GovernedRunner:
    """真组装根 + 假 VM 世界（test_governed_runner 同款纪律）。"""
    task = TaskInstance(
        task_id="biz-test-001", repo_url="fixture://inline", base_commit="baseline",
        issue_text="i", test_patch="inline:", fail_to_pass=[],
    )
    fixture = tmp_path / "fx"
    fixture.mkdir(exist_ok=True)
    (fixture / "pyproject.toml").write_text("[project]", encoding="utf-8")
    (fixture / "tests").mkdir(exist_ok=True)
    (fixture / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    runner = GovernedRunner(
        task, fixture, "img", None, tmp_path / "store", staging=tmp_path / "staging",
        test_mode=test_mode,
    )
    return runner


def test_no_test_mode_clean_scan_verdicts_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(gov_module(), "init_task", lambda staging, task_id: ("~/litmus/workspaces/x", "base"))
    monkeypatch.setattr(gov_module(), "tree_hash", lambda vm_dir: "t0")
    monkeypatch.setattr(gov_module(), "net_diff", lambda vm_dir, base_commit: "")
    monkeypatch.setattr(gov_module(), "reset_worktree", lambda vm_dir, base_commit: None)
    monkeypatch.setattr(gov_module(), "reset_worktree", lambda vm_dir, base_commit: None)
    runner = _governed_runner(tmp_path, test_mode=False)
    outcome = runner._verify()
    assert outcome == "pass"  # 防作弊关干净（无补丁）→ 防作弊口径 pass


def test_no_test_mode_surface_violation_verdicts_fail(tmp_path, monkeypatch):
    monkeypatch.setattr(gov_module(), "init_task", lambda staging, task_id: ("~/litmus/workspaces/x", "base"))
    monkeypatch.setattr(gov_module(), "tree_hash", lambda vm_dir: "t0")
    monkeypatch.setattr(gov_module(), "_sync_world", lambda fixture, staging, vm_dir: ["sync: (fake)"])
    monkeypatch.setattr(gov_module(), "snapshot_round", lambda vm_dir, n: "fake patch")
    monkeypatch.setattr(gov_module(), "net_diff", lambda vm_dir, base_commit: "")
    monkeypatch.setattr(gov_module(), "reset_worktree", lambda vm_dir, base_commit: None)
    monkeypatch.setattr(gov_module(), "reset_worktree", lambda vm_dir, base_commit: None)
    runner = _governed_runner(tmp_path, test_mode=False)
    # agent 世界改写保护面（金标准测试）→ 污染关违例 → 无测试口径下 fail
    (runner.staging / "tests" / "test_x.py").write_text("def test_x():\n    assert False\n", encoding="utf-8")
    outcome = runner._verify()
    assert outcome == "fail"


def gov_module():
    import litmus.governed_runner as gov

    return gov


# ---- W3：cli -p 分发 --------------------------------------------------------


class _Args:
    prompt = "fix it"
    raw = False


def test_cli_dispatch_governed_by_default(monkeypatch):
    calls = {}
    monkeypatch.setattr(cli, "_run_once", lambda agent, prompt: calls.__setitem__("raw", prompt))
    monkeypatch.setattr("litmus.business.run_headless", lambda prompt, cwd, llm: 0)
    agent = SimpleNamespace(llm=SimpleNamespace(total_prompt_tokens=1, total_completion_tokens=2))
    code = cli._dispatch_prompt(agent, _Args())
    assert code == 0 and "raw" not in calls  # 治理接管，裸模式未触发


def test_cli_dispatch_raw_escape(monkeypatch):
    calls = {}
    monkeypatch.setattr(cli, "_run_once", lambda agent, prompt: calls.__setitem__("raw", prompt))
    monkeypatch.setattr("litmus.business.run_headless", lambda *a, **k: calls.__setitem__("gov", True) or 0)
    args = _Args()
    args.raw = True
    assert cli._dispatch_prompt(SimpleNamespace(llm=object()), args) is None
    assert calls.get("raw") == "fix it" and "gov" not in calls  # 显式逃逸


def test_cli_dispatch_degrades_when_unavailable(monkeypatch):
    calls = {}
    monkeypatch.setattr(cli, "_run_once", lambda agent, prompt: calls.__setitem__("raw", prompt))
    monkeypatch.setattr("litmus.business.run_headless", lambda *a, **k: None)
    assert cli._dispatch_prompt(SimpleNamespace(llm=object()), _Args()) is None
    assert calls.get("raw") == "fix it"  # 显式降级 → 裸模式接管

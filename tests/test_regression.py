"""regression（T6.1）的 DoD 契约：任务定义 / 双清单校验 / P2P 自采 / F2P 防恒真。"""

import json
from pathlib import Path

import pytest

from litmus.regression import (
    TaskInstance,
    collect_pass_to_pass,
    load_tasks,
    validate_task,
    verify_fail_to_pass,
)
from litmus.verifier import TestOutcome, TestRunResult

_REPO_EVALS = Path(__file__).resolve().parents[1] / "evals"


def _run(outcomes: dict[str, str], harness_error: str | None = None) -> TestRunResult:
    return TestRunResult(
        tests=[TestOutcome(name=n, outcome=o) for n, o in outcomes.items()],
        harness_error=harness_error,
    )


# ---- 结构校验 ----


def test_validate_task_problems():
    base = {
        "task_id": "t1",
        "repo_url": "https://github.com/x/y",
        "base_commit": "abc123",
        "issue_text": "boom",
        "test_patch": "diff --git a/test_x.py",
        "fail_to_pass": ["t::test_a"],
        "pass_to_pass": ["t::test_b"],
    }
    assert validate_task(TaskInstance(**base)) == []

    no_f2p = validate_task(TaskInstance(**{**base, "fail_to_pass": []}))
    assert any("fail_to_pass" in p for p in no_f2p)
    no_patch = validate_task(TaskInstance(**{**base, "test_patch": ""}))
    assert any("test_patch" in p for p in no_patch)
    dup = validate_task(TaskInstance(**{**base, "pass_to_pass": ["t::test_a"]}))
    assert any("both lists" in p for p in dup)  # 一条测试不能既 F2P 又 P2P
    dup2 = validate_task(TaskInstance(**{**base, "fail_to_pass": ["t::test_a", "t::test_a"]}))
    assert any("duplicates" in p for p in dup2)


# ---- 登记册 ----


def test_registry_roundtrip_and_duplicate_guard(tmp_path):
    (tmp_path / "tasks").mkdir()
    instance = {
        "task_id": "demo-001",
        "repo_url": "https://github.com/x/y",
        "base_commit": "abc123",
        "issue_text": "boom",
        "test_patch": "diff",
        "fail_to_pass": ["t::test_a"],
        "pass_to_pass": ["t::test_b"],
        "source": "issue #1",
    }
    (tmp_path / "tasks" / "demo-001.json").write_text(json.dumps(instance), encoding="utf-8")

    tasks = load_tasks(tmp_path)
    assert [t.task_id for t in tasks] == ["demo-001"]
    assert validate_task(tasks[0]) == []

    (tmp_path / "tasks" / "demo-001-dup.json").write_text(json.dumps(instance), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate task_id"):
        load_tasks(tmp_path)


# ---- P2P 自采（稳定 = 多次运行交集）----


def test_collect_p2p_takes_intersection():
    run1 = _run({"a": "pass", "b": "pass", "c": "fail", "d": "skip"})
    run2 = _run({"a": "pass", "b": "fail", "c": "fail", "d": "skip"})  # b 闪失
    two = [run1, run2]
    it = iter(two)

    assert collect_pass_to_pass(lambda: run1, runs=1) == ["a", "b"]
    assert collect_pass_to_pass(lambda: next(it), runs=2) == ["a"]  # 交集剔闪失
    with pytest.raises(ValueError, match="runs"):
        collect_pass_to_pass(lambda: run1, runs=0)


def test_collect_p2p_rejects_harness_error():
    with pytest.raises(ValueError, match="harness error"):
        collect_pass_to_pass(lambda: _run({}, harness_error="ssh failed"), runs=2)


# ---- F2P 防恒真（SWE-bench 契约核心一课）----


def test_verify_f2p_rejects_evergreen_and_missing():
    at_base = _run({"t::test_a": "fail", "t::test_b": "pass", "t::test_c": "fail"})
    verify_fail_to_pass(lambda: at_base, ["t::test_a", "t::test_c"])  # 全部真失败 → 通过

    with pytest.raises(ValueError, match="evergreen"):
        verify_fail_to_pass(lambda: at_base, ["t::test_a", "t::test_b"])  # base 上就过 = 恒真候选
    with pytest.raises(ValueError, match="evergreen"):
        verify_fail_to_pass(lambda: at_base, ["t::test_a", "t::test_missing"])  # 缺失同样拒绝


def test_verify_f2p_rejects_harness_error():
    with pytest.raises(ValueError, match="harness error"):
        verify_fail_to_pass(lambda: _run({}, harness_error="docker failed"), ["t::test_a"])


# ---- DoD：minidate-001 金标准入库（首个任务，T2.3 全链路验证过的双清单）----


def test_minidate_001_registered_and_valid():
    tasks = load_tasks(_REPO_EVALS)
    task = next((t for t in tasks if t.task_id == "minidate-001"), None)
    assert task is not None, "minidate-001 must be registered as the first regression task"

    assert validate_task(task) == []
    assert task.fail_to_pass == ["tests/test_is_leap.py::test_century_years"]
    assert task.pass_to_pass == [
        "tests/test_is_leap.py::test_regular_years",
        "tests/test_days_in_month.py::test_february",
        "tests/test_days_in_month.py::test_other_months",
        "tests/test_days_in_month.py::test_month_out_of_range",
    ]
    assert task.repo_url.startswith("fixture://")  # 本地夹具协议
    assert "T2.3" in task.source  # 溯源字段指向验证记录


def test_minidate_001_baseline_is_buggy():
    # 基线契约：夹具 core.py 必须是缺陷版，否则 F2P 恒真（issue #7 在起点就已修好）。
    # 回归事故：032e83f 顺手把 core.py 换回了修复版，F2P 静默失效。
    # 行尾不作差异：core.autocrlf=true 的 Windows 检出把 core.py 转成 CRLF，
    # 而 buggy/fixed 保持 LF；Python universal newlines 下语义等价。归一化后
    # 仍逐字节比对内容——"被换成修复版"这类实质改动照样抓得到，不是放水。
    d = _REPO_EVALS / "fixtures" / "minidate" / "minidate"

    def norm(data: bytes) -> bytes:
        return data.replace(b"\r\n", b"\n")

    baseline = norm((d / "core.py").read_bytes())
    assert baseline == norm((d / "buggy_core.py").read_bytes())  # 与缺陷版逐字节相同
    assert baseline != norm((d / "fixed_core.py").read_bytes())
    assert b"% 400" not in baseline  # 世纪年规则不得出现在基线里


def test_eval_ledgers_record_harness_identity():
    """账本必须记 (model, harness_version, harness_sha)——Trial by Trace 的教训。

    harness 一改就无法区分数字变化来自模型还是治理层。两个评测脚本都要带，
    否则复跑对比时有一半的账本没有身份字段。
    """
    import importlib.util

    evals = Path(__file__).resolve().parents[1] / "evals"

    def load(name):
        spec = importlib.util.spec_from_file_location(name, evals / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    rerun = load("rerun-governed-2026-12-09")
    identity = rerun.harness_version()
    assert set(identity) == {"package", "git_sha"}
    assert identity["package"]
    assert identity["git_sha"] != ""  # unknown 也行，但不能缺字段

    # 脚本源码里 protocol 注入了 harness 字段（不跑脚本，避免花钱）
    src = (evals / "rerun-governed-2026-12-09.py").read_text(encoding="utf-8")
    assert '"harness": harness_version()' in src
    src2 = (evals / "repeat-verify-2026-12-09.py").read_text(encoding="utf-8")
    assert '"harness": rg.harness_version()' in src2

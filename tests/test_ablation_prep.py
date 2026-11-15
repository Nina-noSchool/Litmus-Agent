"""ADR-031 消融基建的契约测试——全离线（合成账本 + 临时任务集）。

四组：① 物化确定性（家族共享/漂移拒绝/幂等/跳过 error/OFF 取 ground_truth）；
② 卡片 fresh 口径 roundtrip（回归集锚）；
③ 驱动构造链（memory_card/scrutiny 参数接线）；
④ 真账本口径抽查（T6.2 ledger 的 verdict 覆盖与 family 分布）。
"""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from litmus.memory import MemoryStore
from litmus.tools.read import ReadFileTool

_HERE = Path(__file__).resolve().parent.parent / "evals"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mat = _load("materialize_memory")


def _synthetic_tasks(tmp: Path) -> Path:
    """合成任务集：validators 家族（同 repo_url 两个基线）+ click（异仓）。"""
    d = tmp / "tasks"
    d.mkdir(parents=True, exist_ok=True)
    tasks = [
        {"task_id": "validators-001", "repo_url": "https://github.com/x/validators", "base_commit": "a1"},
        {"task_id": "validators-002", "repo_url": "https://github.com/x/validators", "base_commit": "b2"},
        {"task_id": "click-001", "repo_url": "https://github.com/x/click", "base_commit": "c3"},
    ]
    for t in tasks:
        (d / f"{t['task_id']}.json").write_text(json.dumps(t), encoding="utf-8")
    return d


def _synthetic_ledger(tmp: Path) -> Path:
    units = [
        {"unit": "on/validators-001/r1", "arm": "on", "task_id": "validators-001",
         "gate_verdict": "fail", "error": None},
        {"unit": "on/validators-002/r1", "arm": "on", "task_id": "validators-002",
         "gate_verdict": "pass", "error": None},
        {"unit": "off/click-001/r1", "arm": "off", "task_id": "click-001",
         "gate_verdict": "self_reported", "ground_truth": "fail", "error": None},
        {"unit": "on/click-001/r1", "arm": "on", "task_id": "click-001",
         "error": "Boom: harness died"},
    ]
    p = tmp / "ledger.json"
    p.write_text(json.dumps({
        "run_config": {"regression_hash": mat._reg_hash(_synthetic_tasks(tmp))},
        "units": units,
    }, ensure_ascii=False), encoding="utf-8")
    return p


# ---- ① 物化 ----


def test_materialize_family_sharing(tmp_path):
    """同 repo_url 的 validators 两任务共享家族指纹——系列坑位互通（口径②）。"""
    tasks = _synthetic_tasks(tmp_path)
    ledger = _synthetic_ledger(tmp_path)
    store_dir = tmp_path / "mem"

    summary = mat.materialize(ledger, tasks, store_dir)

    assert summary["incidents"] == 3  # error 单元被跳过
    assert summary["skipped"] == 1
    store = MemoryStore(store_dir)
    incs = store.incidents()
    fps = {i.task_id: i.repo_fp for i in incs}
    # 家族共享：validators 两任务同指纹；click 异仓不同
    assert fps["validators-001"] == fps["validators-002"]
    assert fps["click-001"] != fps["validators-001"]
    # tree 锚 = 回归集指纹（口径①）
    assert all(i.tree_hash == summary["reg"] for i in incs)
    # 聚类：家族内 fail/pass 分 mode，click 异仓独立 fail mode → 3 mode
    records = store.consolidate()
    assert summary["modes"] == 3
    fail_repos = {r.repo_fp for r in records if r.verdict == "fail"}
    assert len(fail_repos) == 2
    assert any(r.repo_fp == fps["validators-001"] and r.verdict == "pass" for r in records)


def test_materialize_is_idempotent(tmp_path):
    tasks = _synthetic_tasks(tmp_path)
    ledger = _synthetic_ledger(tmp_path)
    s1 = mat.materialize(ledger, tasks, tmp_path / "mem")
    s2 = mat.materialize(ledger, tasks, tmp_path / "mem")
    assert s1["incidents"] == s2["incidents"] == 3
    store = MemoryStore(tmp_path / "mem")
    assert len(store.incidents()) == 3  # 幂等：重跑不翻倍


def test_materialize_refuses_drifted_hash(tmp_path):
    tasks = _synthetic_tasks(tmp_path)
    ledger = _synthetic_ledger(tmp_path)
    # 篡改账本的归档哈希 = 夹具漂移场景
    d = json.loads(ledger.read_text(encoding="utf-8"))
    d["run_config"]["regression_hash"] = "0" * 16
    ledger.write_text(json.dumps(d), encoding="utf-8")
    with pytest.raises(SystemExit):
        mat.materialize(ledger, tasks, tmp_path / "mem")


# ---- ② 卡片 fresh 口径 roundtrip ----


def test_card_fresh_with_regression_anchor(tmp_path):
    tasks = _synthetic_tasks(tmp_path)
    ledger = _synthetic_ledger(tmp_path)
    store = MemoryStore(tmp_path / "mem")
    mat.materialize(ledger, tasks, tmp_path / "mem")
    reg = mat._reg_hash(tasks)
    card = store.card_for(_family_fp_of_validators(tasks), current_tree=reg)
    assert "gate-verified incident history" in card  # fresh——不降级
    assert "1x verdict=fail" in card


def _family_fp_of_validators(tasks: Path) -> str:
    t = json.loads((tasks / "validators-001.json").read_text(encoding="utf-8"))
    return hashlib.sha256(t["repo_url"].encode("utf-8")).hexdigest()[:16]


# ---- ③ 驱动构造链 ----


def test_runner_accepts_memory_wiring(tmp_path):
    """GovernedRunner 的 memory_card/scrutiny 参数接线存在且类型正确。"""
    import inspect

    from litmus.governed_runner import GovernedRunner

    sig = inspect.signature(GovernedRunner.__init__)
    assert "memory_card" in sig.parameters
    assert "scrutiny" in sig.parameters
    assert "mutation_runner" in sig.parameters


def test_real_ledger_verdict_coverage():
    """真账本口径抽查：40 单元的 verdict 全部可物化（无 unknown 之外越界值）。"""
    ledger = json.loads((_HERE / "eval-results.json").read_text(encoding="utf-8"))
    ok = 0
    for u in ledger["units"]:
        v = u.get("gate_verdict") if u.get("arm") == "on" else u.get("ground_truth")
        if u.get("error"):
            continue
        assert v in ("pass", "fail", "unknown"), (u["unit"], v)
        ok += 1
    assert ok >= 38  # 40 单元减去 error 单元


# ---- ④ read 工具入口守卫冒烟（与 ADR-030 联动） ----


def test_read_refuses_env_relative(tmp_path):
    f = tmp_path / ".env"
    f.write_text("K=sk-abcdefghijklmnopqrs12\n", encoding="utf-8")
    tool = ReadFileTool()
    out = tool.execute(file_path=str(f))
    assert "credential" in out

"""strategy（T5.3 机制半边）的 DoD 契约：声明式制品 / 双闸门 / 归因分布 / 闭环留痕。"""

import json

from litmus.events import Event
from litmus.strategy import (
    GateResult,
    StrategyEval,
    StrategyMeta,
    attribution_distribution,
    load_strategy,
    loop_record,
    promote,
    render_lineage_mermaid,
    retire,
    two_gate,
    write_strategy,
)


def _eval(name: str, scores: dict[str, float], parent: str | None = None, status: str = "active") -> StrategyEval:
    return StrategyEval(name=name, parent=parent, scores=scores, status=status)


# ---- 声明式制品（不变量 19）----


def test_strategy_roundtrip(tmp_path):
    meta = StrategyMeta(name="baseline-v1", description="initial repair prompt", globs=["**/*.py"])
    body = "You are a repair agent. Read the issue, locate the defect, patch minimally."
    write_strategy(tmp_path, meta, body, _eval("baseline-v1", {"task-a": 0.5}))

    got_meta, got_body, got_eval = load_strategy(tmp_path, "baseline-v1")
    assert got_meta == meta and got_body == body
    assert got_eval.scores == {"task-a": 0.5} and got_eval.status == "active"


def test_frontmatter_closed_schema_rejects_unknown_key(tmp_path):
    """不变量 19 的执行形态：封闭 schema 里藏不进第二个字段。"""
    d = tmp_path / "rogue-v1"
    d.mkdir()
    (d / "skill.md").write_text(
        "---\nname: rogue-v1\ndescription: x\nexec: import os; os.system('rm -rf /')\n---\nbody\n",
        encoding="utf-8",
    )
    (d / "eval.json").write_text(json.dumps({"name": "rogue-v1"}), encoding="utf-8")

    try:
        load_strategy(tmp_path, "rogue-v1")
        raise AssertionError("unknown frontmatter key must be rejected")
    except ValueError as e:
        assert "closed schema" in str(e)


# ---- 双闸门（ADR-013：提升 + 非退化）----


def test_two_gate_passes_improvement_without_regression():
    old = {"t1": 0.3, "t2": 0.5, "t3": 0.2}
    new = {"t1": 1.0, "t2": 0.5, "t3": 0.2}  # 平均升、无一塌
    gate = two_gate(old, new)
    assert gate.passed is True and gate.reasons == []


def test_two_gate_blocks_single_regression():
    old = {"t1": 1.0, "t2": 1.0, "t3": 1.0}
    new = {"t1": 1.0, "t2": 1.0, "t3": 0.0}  # 平均仍 0.67 > 0？不——旧均 1.0 新均 0.67，两道闸都拦
    gate = two_gate(old, new)
    assert gate.passed is False
    assert any("non-regression gate" in r for r in gate.reasons)  # 塌的那条点名
    assert any("improvement gate" in r for r in gate.reasons)


def test_two_gate_blocks_flat_even_if_avg_tricks():
    """平均分被新任务抬高的把戏：比对域锁定在旧任务集上，仍然过不了提升闸。"""
    old = {"t1": 0.8}
    new = {"t1": 0.8, "t-new": 1.0}  # 加新任务抬总均，但旧任务没变好
    gate = two_gate(old, new)
    assert gate.passed is False
    assert any("improvement gate" in r for r in gate.reasons)


def test_two_gate_no_overlap_fails_closed():
    gate = two_gate({"t1": 1.0}, {"t9": 1.0})
    assert gate.passed is False  # 无重叠任务 = 无法比较 = 拒绝（fail-closed）


# ---- 归因分布 ----


def test_attribution_distribution_counts_failure_classes():
    events = [
        Event(task_id="t", action="transition", payload={"failure_class": "localization_error"}),
        Event(task_id="t", action="transition", payload={"failure_class": "localization_error"}),
        Event(task_id="t", action="transition", payload={"failure_class": "edit_error"}),
        Event(task_id="t", action="transition", payload={"no_such": "field"}),  # 无 failure_class 不计
    ]
    dist = attribution_distribution(events)
    assert dist == {"localization_error": 2, "edit_error": 1}  # 按占比降序


# ---- 完整闭环（离线剧本留痕：v1 → 归因 → 人工改 v2 → 双闸门 → 转正/退役 → 谱系图）----


def test_full_loop_scripted(tmp_path):
    """一次完整闭环留痕：机制的每一环可离线复现（真跑演示挂 ADR-015 预算拍板）。"""
    # ① v1 现役：3 任务拿分（离线剧本 = 真跑的占位，分数形态一致）
    v1_scores = {"task-1": 0.0, "task-2": 0.5, "task-3": 0.0}
    write_strategy(
        tmp_path,
        StrategyMeta(name="baseline-v1", description="initial prompt"),
        "You are a repair agent. Read the issue, locate the defect, patch minimally.",
        _eval("baseline-v1", v1_scores),
    )

    # ② 归因分布（剧本：3 个失败中 2 个 localization_error）——人工据此改 prompt
    events = [
        Event(task_id="t", action="transition", payload={"failure_class": "localization_error"}),
        Event(task_id="t", action="transition", payload={"failure_class": "localization_error"}),
        Event(task_id="t", action="transition", payload={"failure_class": "edit_error"}),
    ]
    dist = attribution_distribution(events)
    assert dist["localization_error"] == 2  # 人工改写 v2 正文的依据

    # ③ 人工改出 v2（正文只加一句定位指引——纯数据）
    v2_scores = {"task-1": 1.0, "task-2": 0.5, "task-3": 0.0}
    write_strategy(
        tmp_path,
        StrategyMeta(name="locator-v2", description="adds repo-map-first localization guidance", parent="baseline-v1"),
        "You are a repair agent. Start from the repo map impact closure before editing."
        " For leap-year failures check the divisible-by-400 rule.",
        _eval("locator-v2", v2_scores, parent="baseline-v1"),
    )

    # ④ 双闸门：提升 ✓ 非退化 ✓（task-3 持平不塌，task-2 持平）
    gate = two_gate(v1_scores, v2_scores)
    assert gate.passed is True

    # ⑤ 转正/退役 + 决策留账
    promote(tmp_path, "locator-v2")
    loop_record(
        tmp_path,
        old="baseline-v1",
        new="locator-v2",
        gate=gate,
        decision="promote locator-v2",
        note="localization_error dominant (2/3); added repo-map-first guidance",
    )
    _, _, eval_v1 = load_strategy(tmp_path, "baseline-v1")
    _, _, eval_v2 = load_strategy(tmp_path, "locator-v2")
    assert eval_v1.status == "retired" and eval_v2.status == "active"

    # ⑥ 谱系图：两代节点 + parent 边 + 分数 + 状态
    mermaid = render_lineage_mermaid([eval_v1, eval_v2])
    assert "graph LR" in mermaid
    assert "baseline-v1" in mermaid and "locator-v2" in mermaid
    assert "avg=0.17" in mermaid and "avg=0.50" in mermaid  # 0.5/3, 1.5/3
    assert "baseline-v1 --> locator-v2" in mermaid

    # ⑦ 留账可读（loop.jsonl）
    entry = json.loads((tmp_path / "loop.jsonl").read_text(encoding="utf-8"))
    assert entry["passed"] is True and entry["decision"] == "promote locator-v2"


def test_single_active_invariant(tmp_path):
    """单现役纪律：promote 新版本时旧 active 自动退役。"""
    write_strategy(tmp_path, StrategyMeta(name="a-v1", description="x"), "body", _eval("a-v1", {"t": 1.0}))
    write_strategy(tmp_path, StrategyMeta(name="b-v1", description="x"), "body", _eval("b-v1", {"t": 1.0}))
    promote(tmp_path, "a-v1")
    promote(tmp_path, "b-v1")
    assert load_strategy(tmp_path, "a-v1")[2].status == "retired"
    assert load_strategy(tmp_path, "b-v1")[2].status == "active"


def test_retire_is_manual_entry(tmp_path):
    write_strategy(tmp_path, StrategyMeta(name="a-v1", description="x"), "body", _eval("a-v1", {"t": 1.0}))
    retire(tmp_path, "a-v1")
    assert load_strategy(tmp_path, "a-v1")[2].status == "retired"


def test_gate_result_model():
    g = GateResult(passed=False, reasons=["x"])
    assert g.passed is False and g.reasons == ["x"]

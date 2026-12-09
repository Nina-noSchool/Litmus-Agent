"""snapshot（T4.3）的 DoD 契约：token 降幅 / 埋点事实留存 / 禁区逐字保留。

规格 §7.5-T4.3 三条 DoD + §3.9 COMPACT 幂等行 + §7.4-14 压缩禁区。
"""

import json
from pathlib import Path

import pytest

from litmus.context import estimate_tokens
from litmus.snapshot import (
    FactSnapshot,
    SnapshotStore,
    TriedItem,
    _safe_task_dir,
    compact_for_state,
    extract_footprint,
    guarded_maybe_compress,
    is_protected,
    mark_protected,
    protected_kind,
    render_snapshot,
)

# 十条埋点事实（DoD-2：30 轮压缩/续跑后必须 10/10 留存）
FACTS = [f"fact-{i}: leap rule detail {i} — century years need divisibility by 400" for i in range(10)]


def _heavy_messages(n_turns: int = 40) -> list[dict]:
    """重探索性转录本：每轮一个 read 调用 + 大工具输出。"""
    msgs = [{"role": "system", "content": "You are a repair agent."}]
    for i in range(n_turns):
        msgs.append(
            {
                "role": "assistant",
                "content": f"step {i}: investigating",
                "tool_calls": [
                    {"id": f"c{i}", "type": "function", "function": {"name": "read", "arguments": json.dumps({"path": f"src/m{i % 5}.py"})}}
                ],
            }
        )
        msgs.append({"role": "tool", "tool_call_id": f"c{i}", "content": "out " + "x" * 6000})
        msgs.append({"role": "assistant", "content": f"step {i} done"})
    return msgs


def _pairs_intact(msgs: list[dict]) -> bool:
    """不变量 18②：每个 tool 结果都有配对的 tool_calls 存在（压缩不切断对）。"""
    call_ids = {c.get("id") for m in msgs for c in (m.get("tool_calls") or [])}
    return all(m.get("tool_call_id") in call_ids for m in msgs if m.get("role") == "tool")


# ---- 哨兵与足迹 ----


def test_extract_footprint_from_tool_calls():
    msgs = [
        {
            "role": "assistant",
            "tool_calls": [
                {"function": {"name": "read", "arguments": json.dumps({"path": "a.py"})}},
                {"function": {"name": "edit", "arguments": json.dumps({"file_path": "b.py"})}},
            ],
        },
        {"role": "assistant", "tool_calls": [{"function": {"name": "read", "arguments": json.dumps({"path": "a.py"})}}]},
        {"role": "assistant", "tool_calls": [{"function": {"name": "bash", "arguments": json.dumps({"command": "ls"})}}]},
        {"role": "assistant", "tool_calls": [{"function": {"name": "write", "arguments": "not json"}}]},
    ]
    fp = extract_footprint(msgs)
    assert fp.read == ["a.py"]  # 去重
    assert fp.edited == ["b.py"]  # file_path 参数键也认
    assert fp.read != fp.edited  # read 与 edit 分账


def test_sentinel_roundtrip():
    text = mark_protected("EVIDENCE", "e-line")
    assert protected_kind(text) == "EVIDENCE"
    assert is_protected({"content": text})
    assert not is_protected({"content": "plain"})
    assert protected_kind("not a sentinel") is None


def test_safe_task_dir_rejects_escape():
    with pytest.raises(ValueError):
        _safe_task_dir(Path("tasks/../evil"))
    assert _safe_task_dir(Path("tasks/t1")).name == "t1"


# ---- SnapshotStore：两段式 + 恢复窗口 ----


def test_store_two_phase_and_events(tmp_path):
    events: list[tuple[str, dict]] = []
    store = SnapshotStore(tmp_path, emit=lambda k, p: events.append((k, p)))
    snap = FactSnapshot(task_id="t", round=1, facts=["a"])
    store.commit(snap)

    assert [k for k, _ in events] == ["intent", "committed"]  # 先落盘后执行的 两段事件
    assert store.current() == snap  # 指针往返一致


def test_store_recover_windows(tmp_path):
    # 窗口①：空目录 → 重算
    assert SnapshotStore(tmp_path).recover() == (None, "recompute")

    # 窗口②：摘要已落盘、指针未切（崩在中间）→ 补切
    snap = FactSnapshot(task_id="t", round=3, facts=["b"])
    (tmp_path / "snapshots").mkdir()
    (tmp_path / "snapshots" / "round-0003.json").write_text(snap.model_dump_json(), encoding="utf-8")
    got, status = SnapshotStore(tmp_path).recover()
    assert status == "repointed" and got == snap
    assert SnapshotStore(tmp_path).current() == snap  # 补切后 current 可读

    # 窗口③：指针已在 → ok
    got2, status2 = SnapshotStore(tmp_path).recover()
    assert status2 == "ok" and got2 == snap


def test_store_rejects_corrupt_pointer(tmp_path):
    store = SnapshotStore(tmp_path)
    store.dir.mkdir(parents=True)
    store.pointer.write_text(json.dumps({"round": 9, "file": "../../evil.json"}), encoding="utf-8")
    with pytest.raises(ValueError):
        store.current()


# ---- 守卫版压缩：禁区 + L4 ----


def test_protected_survives_three_levels():
    """DoD-3：三级压缩全触发后，禁区消息逐字保留。"""
    evidence = mark_protected("EVIDENCE", "E   assert 366 == 365\ncore/leap.py:88: AssertionError")
    tried = mark_protected("TRIED", "tried approach A -> failed: hardcoded return")
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": evidence},
        {"role": "assistant", "content": "plan A"},
        {
            "role": "assistant",
            "content": "use tool",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "noise " + "z" * 8000},
        {"role": "user", "content": tried},
    ]
    msgs.extend({"role": "user", "content": f"filler {i} " + "q" * 500} for i in range(20))
    before_texts = {m["content"] for m in msgs if is_protected(m)}

    changed = guarded_maybe_compress(msgs, max_tokens=2000)  # 小阈值强压三级

    assert changed
    after_texts = {m.get("content", "") for m in msgs}
    assert before_texts <= after_texts  # 禁区逐字（集合级包含 = 内容未改）
    assert _pairs_intact(msgs)  # 工具对未被切断


def test_l4_fold_expandable(tmp_path):
    """第 4 级：超限工具输出全文落 artifacts 换指针，可按路径展开。"""
    content = "line\n" * 1000 + "TAIL-MARKER"
    msgs = [
        {
            "role": "assistant",
            "content": "run",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": content},
    ]
    guarded_maybe_compress(msgs, artifacts_dir=tmp_path, spill_threshold_tokens=100)

    folded = msgs[1]["content"]
    assert "output spilled" in folded and "TAIL-MARKER" in folded  # 指针 + 首尾预览
    artifact = next((tmp_path / "artifacts").glob("tool-output-*.log"))
    assert artifact.read_text(encoding="utf-8") == content  # 展开 = 读全文


# ---- 状态边界主路径 ----


def test_compact_drops_half_tokens(tmp_path):
    """DoD-1：压缩后 token 下降 ≥50%（数字进决策记录）。"""
    msgs = _heavy_messages()
    before = estimate_tokens(msgs)

    result = compact_for_state(msgs, task_id="t1", task_dir=tmp_path, round_no=1, facts=["f1"])

    ratio = result.tokens_after / before
    assert ratio <= 0.5  # DoD 红线
    assert estimate_tokens(msgs) == result.tokens_after  # 账实一致
    assert _pairs_intact(msgs)
    print(f"[DoD-1] compact tokens: {before} -> {result.tokens_after} ({ratio:.0%})")  # 数字留痕


def test_compact_keeps_tail_dedupes_protected(tmp_path):
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": mark_protected("SNAPSHOT", "OLD-SNAPSHOT-CONTENT")},
        {"role": "user", "content": mark_protected("EVIDENCE", "old-evidence")},
        {"role": "user", "content": mark_protected("EVIDENCE", "new-evidence")},
    ]
    msgs.extend({"role": "user", "content": f"exploration {i} " + "w" * 300} for i in range(20))

    compact_for_state(msgs, task_id="t", task_dir=tmp_path, round_no=2, facts=["f"])

    kinds = [protected_kind(m.get("content", "")) for m in msgs if is_protected(m)]
    assert kinds == ["SNAPSHOT", "EVIDENCE"]  # 快照换代 + 同 kind 留最新
    joined = "\n".join(m.get("content", "") for m in msgs)
    assert "OLD-SNAPSHOT-CONTENT" not in joined
    assert "new-evidence" in joined and "old-evidence" not in joined
    assert "exploration 19" in joined  # 最近轨迹保留
    assert "exploration 0 " not in joined  # 旧轨迹被抛弃


def test_compact_restores_edited_files(tmp_path):
    msgs = [
        {"role": "system", "content": "sys"},
        {
            "role": "assistant",
            "content": "edit",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "edit", "arguments": json.dumps({"path": "src/a.py"})}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {
            "role": "assistant",
            "content": "edit",
            "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "edit", "arguments": json.dumps({"path": "src/b.py"})}}],
        },
        {"role": "tool", "tool_call_id": "c2", "content": "ok"},
    ]
    reader = {"src/a.py": "def a():\n    return 1\n", "src/b.py": None}
    result = compact_for_state(msgs, task_id="t", task_dir=tmp_path, round_no=1, file_reader=reader.get)

    assert result.restored_files == ["src/a.py"]  # 可读的恢复头部
    joined = "\n".join(m.get("content", "") for m in msgs)
    assert "[FILES RESTORED AFTER COMPACT]" in joined
    assert "def a():" in joined
    assert "src/b.py (unreadable" in joined  # 读不到的留重读指针


def test_compact_ten_facts_survive_thirty_rounds(tmp_path):
    """DoD-2：植入 10 条事实 → ≥30 轮压缩/续跑 → 10/10 留存。"""
    msgs: list[dict] = [{"role": "system", "content": "sys"}]
    tried: list[TriedItem] = []
    for r in range(1, 31):
        msgs.append({"role": "user", "content": f"round {r} exploration " + "y" * 2000})
        msgs.append({"role": "assistant", "content": f"attempt {r} failed"})
        tried.append(TriedItem(approach=f"approach-{r}", failure_reason=f"assertion mismatch r{r}", round=r))
        compact_for_state(msgs, task_id="t10", task_dir=tmp_path, round_no=r, facts=FACTS, tried=tried, keep_recent=4)
        if r % 10 == 0:
            # 续跑模拟：崩溃恢复路径读回快照（recover 口径）
            snap, status = SnapshotStore(tmp_path).recover()
            assert status == "ok" and snap is not None and len(snap.tried) == r

    snap = SnapshotStore(tmp_path).current()
    on_disk = render_snapshot(snap)
    in_context = "\n".join(m.get("content", "") for m in msgs)
    assert sum(1 for f in FACTS if f in on_disk) == 10  # 盘上 10/10
    assert sum(1 for f in FACTS if f in in_context) == 10  # 上下文 10/10（保护区注入块）
    assert sum(1 for t in tried if t.approach in on_disk) == len(tried)  # 试错史全量留存（禁区，随轮累积）
    # 逐代去重：同 kind 只剩一个注入块
    assert sum(1 for m in msgs if is_protected(m)) == 1

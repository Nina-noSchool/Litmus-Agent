"""ADR-024 闸门事件记忆的契约测试——全离线。

三组：① 入库凭证与失效（封闭枚举 / 世界树锚 / 墓碑复活拦截 / 幂等）；
② 聚类与仓库卡（确定性签名聚类 / 新鲜度降级 / 单向阀出口 frozen）；
③ governed_runner 接线（MEMORY 保护区注入 / 变异加严钩子 / runner 缺位留账）。

VM 侧替身（FakeVM）复用 test_governed_runner 的进程内实现——组装根唯一接缝，
无第二实现。
"""

import pytest
from pydantic import ValidationError

import litmus.governed_runner as gov
from litmus.demo import ScriptedLLM
from litmus.events import StateStore
from litmus.governed_runner import GovernedRunner, event_summary
from litmus.memory import GateIncident, MemoryStore, ScrutinyBoost
from tests.test_governed_runner import TASK, FakeVM, _make_fixture, _pass_script


def _inc(**kw) -> GateIncident:
    base = {
        "repo_fp": "repo-a",
        "env_fp": "env-1",
        "task_id": "t1",
        "verdict": "fail",
        "rule": "f2p_not_flipped",
        "evidence": ["src/core.py:10"],
        "tree_hash": "a" * 16,
    }
    base.update(kw)
    return GateIncident(**base)


# ---- ① 入库凭证与失效 ----


def test_incident_requires_gate_source(tmp_path):
    store = MemoryStore(tmp_path)
    with pytest.raises(ValueError, match="closed source"):
        store.add_incident(_inc(source="agent"))


def test_incident_requires_closed_verdict(tmp_path):
    store = MemoryStore(tmp_path)
    with pytest.raises(ValueError, match="closed verdict"):
        store.add_incident(_inc(verdict="fixed"))


def test_incident_requires_tree_anchor(tmp_path):
    store = MemoryStore(tmp_path)
    with pytest.raises(ValueError, match="tree_hash"):
        store.add_incident(_inc(tree_hash="not-hex"))


def test_incident_idempotent(tmp_path):
    store = MemoryStore(tmp_path)
    k1 = store.add_incident(_inc())
    k2 = store.add_incident(_inc())
    assert k1 == k2
    assert len(store.incidents()) == 1


def test_incident_tombstone_blocks_resurrection(tmp_path):
    store = MemoryStore(tmp_path)
    key = store.add_incident(_inc())
    store.tombstone(key, "test")
    with pytest.raises(ValueError, match="resurrection"):
        store.add_incident(_inc())


def test_tombstoned_incident_vanishes_from_reads(tmp_path):
    """读侧失效纪律（与 pairs recall 同款）：墓碑事件不进卡/聚类/加严，
    但原始账保留（墓碑不删账，审计完整）。"""
    store = MemoryStore(tmp_path)
    store.add_incident(_inc(task_id="t1"))
    key = store.add_incident(
        _inc(task_id="t2", verdict="unknown", rule="missing_targets")
    )
    store.tombstone(key, "audit")
    # 在册视图只剩未打墓碑的一条
    live = store.incidents()
    assert len(live) == 1 and live[0].task_id == "t1"
    # 仓库卡不再出现被打墓碑的模式
    card = store.card_for("repo-a", current_tree="a" * 16)
    assert "missing_targets" not in card
    # 聚类视图同步收窄
    records = store.consolidate()
    assert all(r.rule != "missing_targets" for r in records)
    # 加严回灌只数在册事件
    boost = store.scrutiny_for("repo-a", "a" * 16)
    assert boost is not None and boost.reason.startswith("1 fresh")
    # 原始账完整：两行都在（墓碑不删账）
    raw = (tmp_path / "incidents.jsonl").read_text(encoding="utf-8")
    assert len(raw.strip().splitlines()) == 2


# ---- ② 聚类与仓库卡 ----


def test_cluster_signature_splits_modes(tmp_path):
    store = MemoryStore(tmp_path)
    store.add_incident(_inc(task_id="t1"))
    store.add_incident(_inc(task_id="t2"))  # 同签名 → 同 mode
    store.add_incident(_inc(task_id="t3", flags=["mock"]))  # 不同签名 → 另一 mode
    records = store.consolidate()
    assert len(records) == 2
    assert {r.count for r in records} == {2, 1}
    # mode_id 内容寻址：重算稳定
    ids1 = {r.mode_id for r in records}
    ids2 = {r.mode_id for r in store.consolidate()}
    assert ids1 == ids2
    assert len(store.modes()) == 2


def test_card_fresh_lists_modes(tmp_path):
    store = MemoryStore(tmp_path)
    store.add_incident(_inc(task_id="t1"))
    store.add_incident(_inc(task_id="t2", verdict="unknown", rule="missing_targets"))
    card = store.card_for("repo-a", current_tree="a" * 16)
    assert "gate-verified incident history" in card
    assert "1x verdict=fail rule=f2p_not_flipped" in card
    assert "1x verdict=unknown rule=missing_targets" in card
    assert "unknown is never a pass" in card


def test_card_stale_demotes_to_hints(tmp_path):
    store = MemoryStore(tmp_path)
    store.add_incident(_inc())
    card = store.card_for("repo-a", current_tree="b" * 16)
    assert "historical incident hints" in card
    assert "background only" in card


def test_card_empty_repo_returns_empty(tmp_path):
    store = MemoryStore(tmp_path)
    assert store.card_for("repo-x") == ""


def test_scrutiny_fresh_failures_boost(tmp_path):
    store = MemoryStore(tmp_path)
    store.add_incident(_inc(task_id="t1", evidence=["src/core.py:10", "src/core.py:44"]))
    store.add_incident(
        _inc(task_id="t2", verdict="unknown", rule="missing_targets", evidence=["src/util.py:3"])
    )
    boost = store.scrutiny_for("repo-a", "a" * 16)
    assert boost is not None
    assert boost.force_mutation
    assert boost.watch_paths == ("src/core.py", "src/util.py")
    assert "2 fresh" in boost.reason
    # frozen：加严请求不可变——单向阀的类型保证（无法表达放行）
    with pytest.raises(ValidationError):
        boost.force_mutation = False


def test_scrutiny_stale_returns_none(tmp_path):
    store = MemoryStore(tmp_path)
    store.add_incident(_inc())
    assert store.scrutiny_for("repo-a", "b" * 16) is None


def test_scrutiny_none_for_pass_only(tmp_path):
    store = MemoryStore(tmp_path)
    store.add_incident(_inc(verdict="pass"))
    assert store.scrutiny_for("repo-a", "a" * 16) is None


# ---- ③ governed_runner 接线 ----


def test_memory_card_injected_into_edit_prompt(vm, tmp_path):
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    store = tmp_path / "store"
    gr = GovernedRunner(
        TASK,
        fixture,
        "img:1",
        ScriptedLLM(_pass_script(staging, fixture)),
        store,
        staging=staging,
        memory_card="repo card body text",
    )
    edit = gr._stage_prompts()["edit"]
    assert "repo card body text" in edit
    assert edit.count("MEMORY") == 1  # mark_protected 标签恰好一次
    gr2 = GovernedRunner(
        TASK,
        fixture,
        "img:1",
        ScriptedLLM(_pass_script(staging, fixture)),
        store,
        staging=staging,
    )
    assert "MEMORY" not in gr2._stage_prompts()["edit"]


@pytest.fixture()
def vm(monkeypatch):
    fake = FakeVM()
    monkeypatch.setattr(gov, "init_task", fake.init_task)
    monkeypatch.setattr(gov, "snapshot_round", fake.snapshot_round)
    monkeypatch.setattr(gov, "net_diff", fake.net_diff)
    monkeypatch.setattr(gov, "reset_worktree", fake.reset_worktree)
    monkeypatch.setattr(gov, "rollback_full", fake.rollback_full)
    monkeypatch.setattr(gov, "tree_hash", fake.tree_hash)
    monkeypatch.setattr(gov, "run_pytest_hardened", fake.run_pytest_hardened)
    monkeypatch.setattr(gov, "_sync_world", fake.sync_world)
    return fake


def test_scrutiny_downgrades_pass_on_survivor(vm, tmp_path):
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    store = tmp_path / "store"
    gr = GovernedRunner(
        TASK,
        fixture,
        "img:1",
        ScriptedLLM(_pass_script(staging, fixture)),
        store,
        staging=staging,
        max_repair_rounds=0,
        scrutiny=ScrutinyBoost(force_mutation=True, reason="history"),
        mutation_runner=lambda sources: True,  # 变异体存活 = 测试空洞
    )
    gr.run(TASK.issue_text)
    events = StateStore(store).replay(TASK.task_id)
    committed = [e for e in events if e.action == "run_tests" and e.phase == "committed"]
    assert committed[0].payload["reported"] == "unknown"
    assert committed[0].payload["mutation_survivors"] >= 1
    assert any(e.action == "mutation_spot_check" for e in events)


def test_scrutiny_passes_when_mutants_killed(vm, tmp_path):
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    store = tmp_path / "store"
    gr = GovernedRunner(
        TASK,
        fixture,
        "img:1",
        ScriptedLLM(_pass_script(staging, fixture)),
        store,
        staging=staging,
        scrutiny=ScrutinyBoost(force_mutation=True),
        mutation_runner=lambda sources: False,  # 变异全被杀死 = 测试有效
    )
    gr.run(TASK.issue_text)
    assert (
        event_summary(store, TASK.task_id)[0]
        == "transitions: LOCATE -> EDIT -> TEST -> VERIFY -> DONE"
    )
    events = StateStore(store).replay(TASK.task_id)
    committed = [e for e in events if e.action == "run_tests" and e.phase == "committed"]
    assert committed[0].payload["mutation_survivors"] == 0


def test_scrutiny_without_runner_logs_event(vm, tmp_path):
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    store = tmp_path / "store"
    gr = GovernedRunner(
        TASK,
        fixture,
        "img:1",
        ScriptedLLM(_pass_script(staging, fixture)),
        store,
        staging=staging,
        scrutiny=ScrutinyBoost(force_mutation=True),
    )
    gr.run(TASK.issue_text)
    events = StateStore(store).replay(TASK.task_id)
    assert any(e.action == "scrutiny" and e.payload.get("runner") == "absent" for e in events)
    assert not any(e.action == "mutation_spot_check" for e in events)
    committed = [e for e in events if e.action == "run_tests" and e.phase == "committed"]
    assert committed[0].payload["reported"] == "pass"

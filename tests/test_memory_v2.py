"""ADR-032 记忆 v2 的契约测试——全离线（合成 store + 假 runner + FakeVM）。

四组：① pair 树哈希（字段兼容/键参与/新鲜度降级）；
② card_v2（策略行渲染/配额/空态/计数行）；
③ governed 接缝（_failing_verdicts 留档/last_fail_verdict/首轮直过为空）；
④ pair 记录映射（error_class 写死/无翻盘拒记/无凭证拒记）。
"""

from pathlib import Path

import pytest

import litmus.governed_runner as gov
from litmus.demo import ScriptedLLM
from litmus.governed_runner import GovernedRunner
from litmus.memory import FailureRepairPair, GateIncident, MemoryStore, entry_key
from litmus.verifier import CheatScanResult, EvidenceRef
from tests.test_governed_runner import TASK, FakeVM, _broken_script, _make_fixture, _pass_script


def _ablate_run():
    """ablate_run.py 在 evals/ 不属 litmus 包——importlib 从文件路径加载。"""
    import importlib.util

    path = Path(__file__).resolve().parent.parent / "evals" / "ablate_run.py"
    spec = importlib.util.spec_from_file_location("ablate_run", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _pair(**kw) -> FailureRepairPair:
    base = {
        "env_fp": "env-1",
        "repo_fp": "repo-a",
        "error_class": "edit_error",
        "failure_summary": "test_x: assert 4 != 5",
        "strategy": "fix the century rule in core.py",
        "verdict": "pass",
        "tree_hash": "a" * 16,
    }
    base.update(kw)
    return FailureRepairPair(**base)


def _incident(**kw) -> GateIncident:
    base = {
        "repo_fp": "repo-a",
        "env_fp": "env-1",
        "task_id": "t1",
        "verdict": "fail",
        "rule": "gate",
        "tree_hash": "a" * 16,
    }
    base.update(kw)
    return GateIncident(**base)


def _store(tmp_path) -> MemoryStore:
    return MemoryStore(tmp_path)


# ---- ① pair 树哈希（ADR-032④） ----


def test_pair_tree_hash_backward_compat(tmp_path):
    """旧数据（无 tree_hash 字段）载入 → 默认空 → 不过新鲜度检查照常注入。"""
    store = _store(tmp_path)
    store.add(_pair(tree_hash=""))
    card = store.card_v2("repo-a", current_tree="b" * 16)
    assert "fix the century rule" in card  # 空 tree_hash 不过期


def test_pair_tree_mismatch_demoted(tmp_path):
    store = _store(tmp_path)
    store.add(_pair(tree_hash="a" * 16))
    card = store.card_v2("repo-a", current_tree="b" * 16)
    assert "fix the century rule" not in card  # 世界变了 → 不注入


def test_pair_tree_match_injected(tmp_path):
    store = _store(tmp_path)
    store.add(_pair(tree_hash="a" * 16))
    card = store.card_v2("repo-a", current_tree="a" * 16)
    assert "fix the century rule" in card


def test_entry_key_distinguishes_tree():
    k1 = entry_key(_pair(tree_hash="a" * 16))
    k2 = entry_key(_pair(tree_hash="b" * 16))
    assert k1 != k2  # 不同世界修出的同文案是不同经验（ADR-032④）


# ---- ② card_v2 ----


def test_card_v2_renders_pairs_and_modes(tmp_path):
    store = _store(tmp_path)
    store.add(_pair(failure_summary="test_century: 4 != 5", strategy="add div-400 clause"))
    store.add_incident(_incident())
    card = store.card_v2("repo-a", current_tree="a" * 16)
    assert "[edit_error] test_century: 4 != 5" in card
    assert "add div-400 clause" in card
    assert "1x verdict=fail" in card
    assert "(gate-verified)" in card  # pair 的凭证标注


def test_card_v2_quota_caps_pairs(tmp_path):
    store = _store(tmp_path)
    for i in range(5):
        store.add(
            _pair(
                failure_summary=f"fail {i}",
                strategy=f"fix {i}",
                tree_hash="a" * 16,
            )
        )
    card = store.card_v2("repo-a", current_tree="a" * 16, max_pairs=3)
    assert card.count("[edit_error]") == 3  # 配额构造性截断


def test_card_v2_empty_everything(tmp_path):
    assert _store(tmp_path).card_v2("repo-x") == ""


def test_card_v2_pairs_alone_no_incidents(tmp_path):
    """只有 pairs 无 incidents 也有卡（v2 经验从采集运行累积的场景）。"""
    store = _store(tmp_path)
    store.add(_pair())
    card = store.card_v2("repo-a", current_tree="a" * 16)
    assert "fix the century rule" in card


# ---- ③ governed 接缝（FakeVM 复用 test_governed_runner 的进程内替身） ----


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


def test_last_fail_verdict_retained_through_rollback(vm, tmp_path):
    """fail 先于终局：last_fail_verdict 在位（翻盘证据接缝 ADR-032②）。"""
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    gr = GovernedRunner(
        TASK, fixture, "img:1", ScriptedLLM(_broken_script(staging)), tmp_path / "store",
        staging=staging, max_repair_rounds=2,
    )
    gr.run(TASK.issue_text)
    # ROLLBACK 终局：非 pass verdict 留档（_failing_verdicts 非空）
    assert gr.last_fail_verdict is not None
    assert gr.last_fail_verdict.outcome in ("fail", "unknown")


def test_pass_first_run_has_no_fail_verdict(vm, tmp_path):
    """首轮直过：_failing_verdicts 空——不产 pair（诚实边界）。"""
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    gr = GovernedRunner(
        TASK, fixture, "img:1", ScriptedLLM(_pass_script(staging, fixture)),
        tmp_path / "store", staging=staging,
    )
    gr.run(TASK.issue_text)
    assert gr.last_verdict.outcome == "pass"
    assert gr.last_fail_verdict is None


def test_repair_flip_keeps_fail_verdict_in_place(vm, tmp_path):
    """翻盘场景：fail → 修补 → pass。last_fail_verdict 保留翻盘前的 fail
    证据；_failing_verdicts 恰好一条（pass 不入列表）。"""

    class FlipLLM(ScriptedLLM):
        """第一次 verify 出 fail，修补后出 pass——FakeVM 按 core 内容判定，
        修补写入不含 400 的版本 → fail；翻盘轮写入正确版本 → pass。"""

    # 构造：broken 写入错版本（fail）→ 修补轮写入 fixed（pass）
    from litmus.llm import LLMResponse, ToolCall

    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    fixed = (fixture / "minidate" / "fixed_core.py").read_text(encoding="utf-8")
    script = [
        LLMResponse(content="Plan: fix the century rule."),
        LLMResponse(content="Locating."),
        LLMResponse(
            content="Attempt 1: wrong tweak.",
            tool_calls=[ToolCall(id="c1", name="write_file",
                                 arguments={"file_path": str(staging / "minidate" / "core.py"),
                                            "content": "def is_leap(year):\n    return year % 4 == 0  # attempt\n"})],
        ),
        LLMResponse(content="Edit done; hand to verification."),
        LLMResponse(content="Local checks pending; gate decides."),
        # verify 出 fail → REPAIR：
        LLMResponse(
            content="Attempt 2: adding the div-400 clause.",
            tool_calls=[ToolCall(id="c2", name="write_file",
                                 arguments={"file_path": str(staging / "minidate" / "core.py"),
                                            "content": fixed})],
        ),
        LLMResponse(content="Edit done; hand to verification again."),
        LLMResponse(content="Gate decides."),
    ]
    gr = GovernedRunner(
        TASK, fixture, "img:1", ScriptedLLM(script), tmp_path / "store",
        staging=staging, max_repair_rounds=1,
    )
    gr.run(TASK.issue_text)
    # 翻盘：最终 pass，但翻盘前的 fail 留在 _failing_verdicts
    assert gr.last_verdict.outcome == "pass"
    assert len(gr._failing_verdicts) == 1
    assert gr.last_fail_verdict.outcome == "fail"


# ---- ④ pair 记录映射 ----


class FakeGR:
    """最小 gr 替身：属性可调，供 _record_repair_pair 的映射测试。

    fail verdict 的证据形态对齐 v2 修正后的契约（Verdict.evidence，
    EvidenceRef 列表——Verdict 不携带 tests，ADR-031 v2 实测修正）。
    """

    def __init__(self, outcome, rounds, fail_outcome=None, fail_evidence=None, summary="retried"):
        self.last_verdict = type("V", (), {"outcome": outcome})()
        self.repair_rounds = rounds
        self.last_fail_verdict = (
            None
            if fail_outcome is None
            else type(
                "V",
                (),
                {
                    "outcome": fail_outcome,
                    "evidence": fail_evidence or [],
                    "anti_cheat": CheatScanResult(),
                },
            )()
        )
        self.repair_summary = summary


def test_record_repair_pair_maps_error_class(tmp_path):
    ar = _ablate_run()

    store = _store(tmp_path)
    gr = FakeGR(
        outcome="pass",
        rounds=1,
        fail_outcome="fail",
        fail_evidence=[EvidenceRef(kind="assertion", file="tests/test_x.py", line=8,
                                   excerpt="assert 4 != 5")],
        summary="added the div-400 clause",
    )
    key = ar._record_repair_pair(store, None, gr, "a" * 16, "repo-a")
    assert key
    (pair,) = store.pairs_for("repo-a")
    assert pair.error_class == "edit_error"
    assert "tests/test_x.py:8" in pair.failure_summary
    assert "assert 4 != 5" in pair.failure_summary
    assert "div-400" in pair.strategy


def test_record_repair_pair_unknown_maps_verification_env_error(tmp_path):
    ar = _ablate_run()

    store = _store(tmp_path)
    gr = FakeGR(outcome="pass", rounds=1, fail_outcome="unknown", summary="retried")
    ar._record_repair_pair(store, None, gr, "a" * 16, "repo-a")
    (pair,) = store.pairs_for("repo-a")
    assert pair.error_class == "verification_env_error"


def test_record_repair_pair_refused_without_flip(tmp_path):
    ar = _ablate_run()

    store = _store(tmp_path)
    gr = FakeGR(outcome="pass", rounds=0, fail_outcome=None)  # 首轮直过
    assert ar._record_repair_pair(store, None, gr, "a" * 16, "repo-a") is None
    assert store.pairs_for("repo-a") == []


def test_record_repair_pair_no_self_echo_enforced(tmp_path):
    ar = _ablate_run()

    store = _store(tmp_path)
    gr = FakeGR(outcome="fail", rounds=2, fail_outcome="fail")  # 终局非 pass
    assert ar._record_repair_pair(store, None, gr, "a" * 16, "repo-a") is None
    assert store.pairs_for("repo-a") == []


# ---- ⑤ 注册表冒烟 ----


def test_card_v2_is_a_store_method():
    assert callable(MemoryStore.card_v2)
    assert callable(MemoryStore.pairs_for)

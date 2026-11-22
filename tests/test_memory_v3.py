"""记忆治理增强（ADR-033）的离线契约——A 语言化目标 + B 五项。

对照口径：A = Java 目标抽取不再是盲区（ADR-035 延伸）；B-① = 坑位级新鲜度
锚（世界变了但文件没变 → 加严照常生效）；B-② = arbitrate 自我纠错（反证
降级可逆，与墓碑分工）；B-③ = BM25 通道（类别放宽为加成，确定性可重放）；
B-④ = 注入面过 guards 脱敏；B-⑤ = authority_check 默认接线。
"""

import hashlib

import pytest

from litmus.events import StateStore
from litmus.memory import (
    MemoryStore,
    default_authority_check,
    digest_files,
    inject_for_plan,
    render_pair,
    reuse_score,
)
from tests.test_memory import _ENV, _REPO, _pair


def _sha(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _java_pair(**over):
    base = {
        "env_fp": _ENV,
        "repo_fp": _REPO,
        "error_class": "edit_error",
        "failure_summary": "src/main/java/YearUtil.java isLeap reports 1900 as leap",
        "strategy": "restore century rule in isLeap so testCenturyYears passes",
        "verdict": "pass",
    }
    base.update(over)
    return FailureRepairPair_of(base)


def FailureRepairPair_of(base):
    from litmus.memory import FailureRepairPair

    return FailureRepairPair(**base)


def _java_incident(**over):
    from litmus.memory import GateIncident

    base = {
        "repo_fp": _REPO,
        "env_fp": _ENV,
        "task_id": "minijava-001",
        "verdict": "fail",
        "source": "eval",
        "evidence": ["src/main/java/YearUtil.java:8"],
        "tree_hash": "a" * 16,
        "ts": 200.0,
    }
    base.update(over)
    return GateIncident(**base)


# ---- A：语言化目标抽取 -----------------------------------------------------


def test_java_targets_extracted():
    pair = _java_pair()
    targets = _pair_targets(pair, "java")
    assert "src/main/java/YearUtil.java" in targets  # 路径强目标
    assert "isLeap" in targets and "testCenturyYears" in targets  # 驼峰
    assert "YearUtil" in targets  # 帕斯卡
    py_targets = _pair_targets(pair, "python")
    assert "src/main/java/YearUtil.java" not in py_targets  # python 口径不抽 .java


def test_python_targets_unchanged():
    pair = _pair()  # days_in_month / is_leap / February
    targets = _pair_targets(pair, "python")
    assert "days_in_month" in targets and "is_leap" in targets


def _pair_targets(pair, language):
    from litmus.memory import _targets

    return _targets(pair, language)


def test_java_memory_roundtrip(tmp_path):
    """Java 注入 → 复用率：注入侧目标抽取与打分侧后缀过滤同语言。"""
    store = MemoryStore(tmp_path / "mem")
    store.add(_java_pair())
    events = StateStore(tmp_path / "ev")
    log = tmp_path / "inject-log.jsonl"

    result = inject_for_plan(
        store, events, "tj-1",
        error_class="edit_error", keywords=["isLeap"],
        env_fp=_ENV, repo_fp=_REPO, log_path=log, language="java",
    )
    assert result.n == 1
    edited = ["src/main/java/com/minijava/YearUtil.java"]
    score = reuse_score(log, "tj-1", edited, language="java")
    assert score is not None and score[1] == 1  # 目标命中 → M=1


# ---- B-①：坑位级新鲜度锚 ---------------------------------------------------


def _store_with_pit_incident(tmp_path, digests: dict[str, str]) -> MemoryStore:
    store = MemoryStore(tmp_path / "mem")
    store.add_incident(_java_incident(file_digests=digests))
    return store


def test_pit_anchor_fires_when_files_unchanged(tmp_path):
    digests = {"src/main/java/YearUtil.java": _sha("old content")}
    store = _store_with_pit_incident(tmp_path, digests)
    # 世界树变了（新基线），但文件逐字节未变 → 坑大概率还在 → 加严生效
    boost = store.scrutiny_for(
        _REPO, "b" * 16, current_files=lambda rel: digests.get(rel)
    )
    assert boost is not None and "pit-anchored" in boost.reason
    assert boost.watch_paths == ("src/main/java/YearUtil.java",)


def test_pit_anchor_drops_when_file_changed(tmp_path):
    digests = {"src/main/java/YearUtil.java": _sha("old content")}
    store = _store_with_pit_incident(tmp_path, digests)
    boost = store.scrutiny_for(
        _REPO, "b" * 16, current_files=lambda rel: _sha("rewritten")
    )
    assert boost is None  # 坑位也变了 → 如实降级，不加严


def test_pit_anchor_absent_for_old_ledger(tmp_path):
    store = _store_with_pit_incident(tmp_path, {})  # 旧账：无 file_digests
    assert store.scrutiny_for(_REPO, "b" * 16, current_files=lambda rel: None) is None


def test_tree_anchor_unchanged_behavior(tmp_path):
    store = _store_with_pit_incident(tmp_path, {"x.java": _sha("x")})
    boost = store.scrutiny_for(_REPO, "a" * 16)  # 同树 → 原口径生效
    assert boost is not None and "tree-anchored" in boost.reason


def test_digest_files_helper(tmp_path):
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    got = digest_files(tmp_path, ["a.txt", "missing.txt"])
    assert got == {"a.txt": _sha("hello")}


# ---- B-②：自我纠错闭环 -----------------------------------------------------


def test_arbitrate_demotes_contradicted_strategy(tmp_path):
    store = MemoryStore(tmp_path / "mem")
    pair = _pair(failure_summary="minidate/core.py:88 days_in_month fails for February", tree_hash="a" * 16, ts=100.0)
    key = store.add(pair)
    store.add_incident(_java_incident(verdict="fail", evidence=["minidate/core.py:88"], ts=200.0))

    actions = store.arbitrate()
    assert actions and actions[0].startswith("demote")
    assert key in store._demoted()
    # recall/pairs_for 不再注入降级条目
    assert store.recall("localization_error", ["february"], env_fp=_ENV, repo_fp=_REPO) == []
    assert store.pairs_for(_REPO) == []


def test_arbitrate_no_contradiction_without_overlap_or_anchor(tmp_path):
    store = MemoryStore(tmp_path / "mem")
    store.add(_pair(failure_summary="minidate/core.py:88 days_in_month fails", tree_hash="a" * 16, ts=100.0))
    # 不同世界树的反证不构成矛盾（坑可能已变——那是坑位锚的事）
    store.add_incident(_java_incident(tree_hash="b" * 16, evidence=["minidate/core.py:88"], ts=200.0))
    # 同树但证据文件不相交（别的坑 fail）也不降级
    store.add_incident(_java_incident(evidence=["unrelated/other.py:1"], ts=250.0))
    assert store.arbitrate() == []
    assert len(store.pairs_for(_REPO)) == 1


def test_arbitrate_redeems_after_pass(tmp_path):
    store = MemoryStore(tmp_path / "mem")
    pair = _pair(failure_summary="minidate/core.py:88 days_in_month fails for February", tree_hash="a" * 16, ts=100.0)
    key = store.add(pair)
    store.add_incident(_java_incident(verdict="fail", evidence=["minidate/core.py:88"], ts=200.0))
    assert store.arbitrate()  # demote
    store.add_incident(_java_incident(verdict="pass", evidence=["minidate/core.py:88"], ts=300.0))
    actions = store.arbitrate()
    assert actions and actions[0].startswith("redeem")
    assert key not in store._demoted()
    assert len(store.recall("localization_error", ["february"], env_fp=_ENV, repo_fp=_REPO)) == 1


def test_arbitrate_is_idempotent(tmp_path):
    store = MemoryStore(tmp_path / "mem")
    store.add(_pair(failure_summary="minidate/core.py:88 days_in_month fails", tree_hash="a" * 16, ts=100.0))
    store.add_incident(_java_incident(verdict="fail", evidence=["minidate/core.py:88"], ts=200.0))
    first = store.arbitrate()
    second = store.arbitrate()
    assert first and second == []  # 重跑不重复出账
    demotions = (tmp_path / "mem" / "demotions.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(demotions) == 1  # 账只有一行（追加式，无重复）


def test_arbitrate_inert_without_evidence(tmp_path):
    """eval 物化事件 evidence 为空 = 无反证面——机制如实不触发。"""
    store = MemoryStore(tmp_path / "mem")
    store.add(_pair(tree_hash="a" * 16, ts=100.0))
    store.add_incident(_java_incident(evidence=[], ts=200.0))
    assert store.arbitrate() == []


# ---- B-③：BM25 召回通道 ----------------------------------------------------


def test_recall_ranked_recalls_across_classes(tmp_path):
    store = MemoryStore(tmp_path / "mem")
    store.add(_pair(failure_summary="leap year century check in is_leap", strategy="fix is_leap century"))
    store.add(_pair(error_class="edit_error", failure_summary="unrelated imports cleanup", strategy="reorder imports"))
    store.add(_pair(error_class="verification_env_error", failure_summary="docker image drift", strategy="rebuild it"))
    store.add(_pair(error_class="plan_error", failure_summary="plan skipped skeleton", strategy="read map first"))
    got = store.recall_ranked(
        "is_leap century", env_fp=_ENV, repo_fp=_REPO, error_class="edit_error"
    )
    assert got, "BM25 通道：跨类别也召回（exact 通道此处为零）"
    assert got[0][0].error_class == "localization_error"  # 唯一相关者 idf>0 排第一


def test_recall_ranked_class_bonus_is_deterministic(tmp_path):
    store = MemoryStore(tmp_path / "mem")
    store.add(_pair(failure_summary="leap century is_leap", strategy="s1"))  # localization
    store.add(_pair(error_class="edit_error", failure_summary="leap century is_leap", strategy="s2"))
    store.add(_pair(error_class="verification_env_error", failure_summary="docker drift", strategy="s3"))
    store.add(_pair(error_class="plan_error", failure_summary="plan skeleton", strategy="s4"))
    store.add(_pair(error_class="permission_error", failure_summary="slug regex", strategy="s5"))
    a = store.recall_ranked("is_leap century", env_fp=_ENV, repo_fp=_REPO, error_class="edit_error")
    b = store.recall_ranked("is_leap century", env_fp=_ENV, repo_fp=_REPO, error_class="edit_error")
    assert [p.strategy for p, _ in a] == [p.strategy for p, _ in b]  # 纯函数可重放
    assert a[0][0].error_class == "edit_error"  # 同分时 1.5× 加成把同类别顶到第一


def test_recall_ranked_enforces_fingerprints(tmp_path):
    store = MemoryStore(tmp_path / "mem")
    store.add(_pair())
    assert store.recall_ranked("february", env_fp="other", repo_fp=_REPO) == []
    assert store.recall_ranked("february", env_fp=_ENV, repo_fp="other") == []


def test_inject_ranked_channel_in_ledger(tmp_path):
    store = MemoryStore(tmp_path / "mem")
    store.add(_pair())
    events = StateStore(tmp_path / "ev")
    result = inject_for_plan(
        store, events, "t-1",
        error_class="edit_error", keywords=["february"],
        env_fp=_ENV, repo_fp=_REPO, channel="ranked",
    )
    assert result.n == 1
    payload = next(e for e in events.replay("t-1") if e.action == "memory_inject").payload
    assert payload["channel"] == "ranked"  # 通道入账（审计链）
    with pytest.raises(ValueError):
        inject_for_plan(
            store, events, "t-2", error_class="edit_error", keywords=[],
            env_fp=_ENV, repo_fp=_REPO, channel="vector",  # 封闭枚举
        )


# ---- B-④：注入面脱敏 -------------------------------------------------------


def test_render_pair_redacts_secrets():
    pair = _pair(strategy="put token ghp_" + "a" * 36 + " in config")
    rendered = render_pair(pair)
    assert "ghp_" + "a" * 36 not in rendered  # 密钥形态不进上下文


# ---- B-⑤：默认权威复核 -----------------------------------------------------


def test_default_authority_check_existence(tmp_path):
    (tmp_path / "minidate").mkdir()
    (tmp_path / "minidate" / "core.py").write_text("x = 1", encoding="utf-8")
    check = default_authority_check(tmp_path)
    alive = _pair()  # 目标 days_in_month/is_leap + 文本里没有路径 → 无路径目标不否决
    assert check(alive)
    with_path = _pair(failure_summary="minidate/core.py:88 wrong", strategy="fix is_leap there")
    assert check(with_path)  # minidate/core.py 仍存在
    gone = _pair(failure_summary="deleted/old.py:1 wrong", strategy="see deleted/old.py")
    assert not check(gone)  # 唯一路径目标已消失 → 过期，不注入


def test_inject_repo_root_wires_default_check(tmp_path):
    store = MemoryStore(tmp_path / "mem")
    store.add(_pair(failure_summary="deleted/old.py:1 wrong", strategy="see deleted/old.py"))
    (tmp_path / "repo").mkdir()
    result = inject_for_plan(
        store, StateStore(tmp_path / "ev"), "t-3",
        error_class="localization_error", keywords=["february"],
        env_fp=_ENV, repo_fp=_REPO, repo_root=tmp_path / "repo",
    )
    assert result.n == 0  # 权威复核拦截（目标文件不存在）

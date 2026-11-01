"""memory（T5.1）的 DoD 契约：no-self-echo / 指纹过滤 / 墓碑复活拦截 / 正负反馈。

规格 §7.5-T5.1 四条 DoD + §3.4 硬边界（封闭分类 / 容量封顶 / JSONL 单一存储）。
"""

from pathlib import Path

import pytest

from litmus.memory import FailureRepairPair, FeedbackEntry, MemoryStore, entry_key, render_pair

_ENV = "envhashA"
_REPO = "repoR1"


def _pair(**over) -> FailureRepairPair:
    base = {
        "env_fp": _ENV,
        "repo_fp": _REPO,
        "error_class": "localization_error",
        "failure_summary": "days_in_month fails for February on leap years",
        "strategy": "check is_leap before returning 29 for February",
        "verdict": "pass",
    }
    base.update(over)
    return FailureRepairPair(**base)


# ---- DoD-1：no-self-echo（无凭证拒收）----


def test_add_requires_pass_credential():
    store = MemoryStore(Path("unused"))  # 拒收发生在任何 IO 之前，不落盘

    with pytest.raises(ValueError, match="no-self-echo"):
        store.add(_pair(verdict="fail"))  # 闸门说了 fail：不是经验，是教训（另案处理）
    with pytest.raises(ValueError, match="no-self-echo"):
        store.add(_pair(verdict="unknown"))
    with pytest.raises(ValueError, match="no-self-echo"):
        store.add(_pair(verdict="I fixed it"))  # agent 自述不算凭证


def test_add_enforces_closed_taxonomy():
    store = MemoryStore(Path("unused"))
    with pytest.raises(ValueError, match="closed taxonomy"):
        store.add(_pair(error_class="model_error"))  # budget/model 由附属统计覆盖，不入库


# ---- DoD-2：指纹不匹配不注入 ----


def test_recall_filters_fingerprint_mismatch(tmp_path):
    store = MemoryStore(tmp_path)
    store.add(_pair())

    # 环境 same、仓库 different：A 仓库的经验不进 B 仓库任务（ADR-013）
    assert store.recall("localization_error", ["february"], env_fp=_ENV, repo_fp="repoR2") == []
    # 仓库 same、环境 different：旧环境的经验不注入（依赖/镜像已变）
    assert store.recall("localization_error", ["february"], env_fp="envhashB", repo_fp=_REPO) == []
    # 双匹配才注入
    got = store.recall("localization_error", ["february"], env_fp=_ENV, repo_fp=_REPO)
    expected = (
        "[localization_error] days_in_month fails for February on leap years"
        " -> check is_leap before returning 29 for February"
    )
    assert [render_pair(p) for p in got] == [expected]


# ---- DoD-3：墓碑拦截（recall 不注入 + 复活拒收）----


def test_tombstone_blocks_recall_and_resurrection(tmp_path):
    store = MemoryStore(tmp_path)
    pair = _pair()
    key = store.add(pair)

    store.tombstone(key, "superseded by corrected entry")
    assert store.recall("localization_error", ["february"], env_fp=_ENV, repo_fp=_REPO) == []

    with pytest.raises(ValueError, match="resurrection blocked"):
        store.add(_pair())  # 同内容条目重新推导出来再入库 = 复活，拦


def test_tombstone_rejects_malformed_key():
    store = MemoryStore(Path("unused"))
    with pytest.raises(ValueError, match="invalid entry key"):
        store.tombstone("../../etc/passwd", "injection attempt")


# ---- DoD-4：正/负反馈均可存取 ----


def test_feedback_positive_and_negative(tmp_path):
    store = MemoryStore(tmp_path)
    store.add_feedback(FeedbackEntry(polarity="negative", subject="logging", text="don't use print, use self.logger"))
    store.add_feedback(FeedbackEntry(polarity="positive", subject="exceptions", text="this exception handling is right, keep it"))

    both = store.recall_feedback()
    assert [f.polarity for f in both] == ["negative", "positive"]  # 按 ts 序
    assert [f.text for f in store.recall_feedback(polarity="negative")] == [
        "don't use print, use self.logger"
    ]
    with pytest.raises(ValueError, match="no-self-echo"):
        store.add_feedback(FeedbackEntry(polarity="positive", subject="x", text="y", verdict="unknown"))
    with pytest.raises(ValueError, match="closed polarity"):
        store.add_feedback(FeedbackEntry(polarity="meh", subject="x", text="y"))


# ---- 封顶淘汰（淘汰即墓碑）+ 权威复核 + 关键词排序 ----


def test_eviction_tombstones_oldest(tmp_path):
    store = MemoryStore(tmp_path, capacity=2)
    k1 = store.add(_pair(failure_summary="first", strategy="s1"))
    store.add(_pair(failure_summary="second", strategy="s2"))
    store.add(_pair(failure_summary="third", strategy="s3"))

    assert store.recall("localization_error", ["first"], env_fp=_ENV, repo_fp=_REPO) == []
    assert "first" not in [p.failure_summary for p in store.recall("localization_error", [], env_fp=_ENV, repo_fp=_REPO)]
    with pytest.raises(ValueError, match="resurrection"):
        store.add(_pair(failure_summary="first", strategy="s1"))  # 被淘汰者复活也拦
    tomb = (tmp_path / "tombstones.jsonl").read_text(encoding="utf-8")
    assert k1 and "evicted: capacity" in tomb  # 账还在盘上（墓碑而非删除）


def test_authority_check_skips_stale_targets(tmp_path):
    store = MemoryStore(tmp_path)
    store.add(_pair())
    # 权威复核：策略指向的文件/符号已不存在 → 本次不注入（不自动墓碑——复核是瞬态的）
    got = store.recall(
        "localization_error",
        ["february"],
        env_fp=_ENV,
        repo_fp=_REPO,
        authority_check=lambda p: False,
    )
    assert got == []
    got2 = store.recall(
        "localization_error",
        ["february"],
        env_fp=_ENV,
        repo_fp=_REPO,
        authority_check=lambda p: True,
    )
    assert len(got2) == 1


def test_keyword_filter_and_ranking(tmp_path):
    store = MemoryStore(tmp_path)
    store.add(_pair(failure_summary="february handling wrong", strategy="fix leap check"))
    store.add(_pair(failure_summary="totally unrelated", strategy="other"))
    got = store.recall("localization_error", ["february", "leap"], env_fp=_ENV, repo_fp=_REPO)
    assert len(got) == 1  # 无关键词命中的条目被过滤（§3.4 过滤语义）


def test_jsonl_persistence_roundtrip(tmp_path):
    store = MemoryStore(tmp_path)
    store.add(_pair())
    store.add_feedback(FeedbackEntry(polarity="positive", subject="style", text="ok"))

    reopened = MemoryStore(tmp_path)  # 新实例从同一目录读回（可 diff 可审计）
    assert len(store.recall("localization_error", [], env_fp=_ENV, repo_fp=_REPO)) == 1
    assert reopened.recall("localization_error", ["february"], env_fp=_ENV, repo_fp=_REPO) == store.recall(
        "localization_error", ["february"], env_fp=_ENV, repo_fp=_REPO
    )
    assert len(reopened.recall_feedback()) == 1
    assert len(entry_key(_pair())) == 16  # key 形态（墓碑锚）

"""bm25search（T4.4）的 DoD 契约：触发/不触发 / 召回含目标 / 回源复核拒绝过期。"""

import json
from pathlib import Path

from litmus.bm25search import BM25Locator, Hit, TriggerPolicy, log_enablement, revalidate
from litmus.repomap import build_repo_map

_FIXTURE = Path(__file__).resolve().parents[1] / "evals" / "fixtures" / "minidate"


def _synthetic_repo(tmp_path: Path) -> Path:
    (tmp_path / "alpha.py").write_text("def alpha_one():\n    return 'apple banana'\n", encoding="utf-8")
    (tmp_path / "beta.py").write_text("def beta_two():\n    return 'cherry'\n", encoding="utf-8")
    return tmp_path


# ---- 触发策略（DoD：触发/不触发各一单测）----


def test_trigger_fires_above_threshold():
    policy = TriggerPolicy()  # 默认关闭
    assert policy.enabled is False
    assert policy.update(0.35) is True  # localization_error 占比 > 30% → 启用
    assert policy.enabled is True


def test_trigger_holds_below_and_on_missing():
    policy = TriggerPolicy(enabled=True)
    assert policy.update(0.2) is False  # 回落到阈值下 → 关闭
    assert policy.update(None) is False  # 样本不足 → 维持现状（防误开/误关）


# ---- 闸门行为 ----


def test_disabled_locator_returns_none():
    """默认关闭：locate 返回 None，不产生任何召回/注入。"""
    locator = BM25Locator(build_repo_map(_FIXTURE), _FIXTURE)  # 无 policy = 默认关
    assert locator.locate("days_in_month is_leap") is None


# ---- 召回质量（DoD：召回列表包含目标文件）----


def test_recall_includes_target_minidate():
    """错误消息关键词 → 目标文件（minidate/core.py）进召回列表。"""
    policy = TriggerPolicy(enabled=True)
    locator = BM25Locator(build_repo_map(_FIXTURE), _FIXTURE, policy=policy)
    hits = locator.locate("days_in_month is_leap assert 366 == 365 february leap year")

    assert hits is not None
    paths = [h.path for h in hits]
    assert "minidate/core.py" in paths  # DoD：目标文件在召回中
    hit = next(h for h in hits if h.path == "minidate/core.py")
    assert hit.anchor_token  # 锚 = 命中本文件的查询词中最稀有者
    assert hit.line is not None and hit.line >= 1  # 行号锚点就位


# ---- 回源复核（DoD：拒绝已删除/改名的召回）----


def test_revalidate_rejects_deleted_and_renamed(tmp_path):
    """索引过期于磁盘：删除/改名的文件被回源复核拒绝（宁缺勿错）。"""
    root = _synthetic_repo(tmp_path)
    locator = BM25Locator(build_repo_map(root), root, policy=TriggerPolicy(enabled=True))
    hits = locator.locate("alpha_one apple")
    assert hits and hits[0].path == "alpha.py"

    # 索引不动，磁盘动：删除 + 改名（模拟召回过期）
    (root / "alpha.py").unlink()
    (root / "beta.py").rename(root / "gamma.py")
    stale_hits = locator.search("alpha_one apple beta_two cherry")  # 原始召回（未复核）
    assert any(h.path == "alpha.py" for h in stale_hits)  # 索引确实是过期的

    survivors = revalidate(stale_hits, root)
    assert all(h.path not in ("alpha.py", "beta.py") for h in survivors)  # 复核拒绝过期召回


def test_revalidate_rejects_escape_and_bad_line(tmp_path):
    root = _synthetic_repo(tmp_path)
    good = Hit(path="alpha.py", score=1.0, anchor_token="apple", line=2)
    escape = Hit(path="../evil.py", score=9.0, anchor_token="x", line=1)
    bad_line = Hit(path="alpha.py", score=0.5, anchor_token="apple", line=9999)
    bad_anchor = Hit(path="alpha.py", score=0.4, anchor_token="ghost", line=1)

    out = revalidate([good, escape, bad_line, bad_anchor], root)
    assert [h.path for h in out] == ["alpha.py"]  # 三查（存在/锚在/行界）+ 逃逸断言


# ---- 启用决策留痕 ----


def test_enablement_log_roundtrip(tmp_path):
    log = tmp_path / "evals" / "bm25-enablement.jsonl"
    log_enablement(log, ratio=None, enabled=False)
    log_enablement(log, ratio=0.35, enabled=True)

    entries = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines()]
    assert len(entries) == 2
    assert entries[0]["enabled"] is False and entries[0]["localization_ratio"] is None
    assert entries[1]["enabled"] is True and entries[1]["localization_ratio"] == 0.35

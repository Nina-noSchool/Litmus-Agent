"""memory 注入面（T5.2）的 DoD 契约：注入进事件流 / 配额裁剪 / 复用率 M/N。

规格 §7.5-T5.2：注入条目出现在事件流（可审计）；策略复用率统计落盘。
"""

import json
from pathlib import Path

from litmus.events import StateStore
from litmus.memory import MemoryStore, inject_for_plan, reuse_score
from tests.test_memory import _pair

_ENV = "envhashA"
_REPO = "repoR1"


def _store_with_pair(tmp_path: Path) -> MemoryStore:
    store = MemoryStore(tmp_path / "mem")
    store.add(
        _pair(
            failure_summary="minidate/core.py:88 is_leap wrong for century years",
            strategy="adjust century check in is_leap before February branch",
        )
    )
    return store


def test_injection_appears_in_event_stream(tmp_path):
    """DoD：注入条目出现在事件流（真 StateStore，重放可审计）。"""
    store = _store_with_pair(tmp_path)
    events = StateStore(tmp_path / "ev")

    result = inject_for_plan(
        store,
        events,
        "task-1",
        error_class="localization_error",
        keywords=["is_leap", "century"],
        env_fp=_ENV,
        repo_fp=_REPO,
    )

    assert result.n == 1 and "is_leap" in result.block
    replayed = events.replay("task-1")
    injects = [e for e in replayed if e.action == "memory_inject"]
    assert len(injects) == 1
    payload = injects[0].payload
    assert payload["injected"] == 1 and payload["recalled"] == 1
    assert payload["keys"] == result.keys  # 账面与注入一致（审计链闭合）
    assert injects[0].state == "PLAN"


def test_quota_caps_block_and_records_dropped(tmp_path):
    store = _store_with_pair(tmp_path)
    for i in range(5):  # 再塞 5 条长经验
        store.add(
            _pair(
                failure_summary=f"extra case {i} " + "detail " * 60,
                strategy=f"strategy {i} " + "step " * 60,
            )
        )
    events = StateStore(tmp_path / "ev")

    result = inject_for_plan(
        store,
        events,
        "task-2",
        error_class="localization_error",
        keywords=[],
        env_fp=_ENV,
        repo_fp=_REPO,
        quota_tokens=200,
    )

    assert result.n < 6 and result.dropped_quota >= 1  # 配额裁剪发生且记账
    replayed = events.replay("task-2")
    payload = next(e for e in replayed if e.action == "memory_inject").payload
    assert payload["injected"] == result.n and payload["dropped_quota"] == result.dropped_quota


def test_empty_memory_still_audits(tmp_path):
    """召回为 0 也记账——'没注入'与'没记账'必须可区分（审计完整性）。"""
    store = MemoryStore(tmp_path / "mem")
    events = StateStore(tmp_path / "ev")

    result = inject_for_plan(
        store,
        events,
        "task-3",
        error_class="edit_error",
        keywords=["anything"],
        env_fp=_ENV,
        repo_fp=_REPO,
    )

    assert result.n == 0 and result.block == ""
    payload = next(e for e in events.replay("task-3") if e.action == "memory_inject").payload
    assert payload["injected"] == 0 and payload["recalled"] == 0


def test_reuse_score_hit_miss_and_ledger(tmp_path):
    """策略复用率：注入 N → 命中 M → M/N 落盘（拒绝同义反复指标）。"""
    store = _store_with_pair(tmp_path)
    events = StateStore(tmp_path / "ev")
    log = tmp_path / "mem" / "injection-log.jsonl"
    inject_for_plan(
        store,
        events,
        "task-4",
        error_class="localization_error",
        keywords=["is_leap"],
        env_fp=_ENV,
        repo_fp=_REPO,
        log_path=log,
    )

    # 命中：改动文件 = 策略指向的 minidate/core.py（路径精确）
    assert reuse_score(log, "task-4", edited_files=["minidate/core.py"]) == (1, 1)
    # 命中：同名文件（不同前缀布局）
    assert reuse_score(log, "task-4", edited_files=["src/minidate/core.py"]) == (1, 1)
    # 命中：标识符出现在改动内容里
    assert reuse_score(
        log, "task-4", edited_files=["other.py"], edited_contents={"other.py": "fix is_leap edge"}
    ) == (1, 1)
    # 未命中：改的是无关文件
    assert reuse_score(log, "task-4", edited_files=["totally/other.py"]) == (1, 0)

    stats = tmp_path / "mem" / "reuse-stats.jsonl"
    reuse_score(log, "task-4", edited_files=["minidate/core.py"], out_path=stats)
    entry = json.loads(stats.read_text(encoding="utf-8").splitlines()[-1])
    assert entry["n"] == 1 and entry["m"] == 1 and entry["ratio"] == 1.0


def test_reuse_score_without_injection_is_none(tmp_path):
    log = tmp_path / "empty-log.jsonl"
    log.write_text("", encoding="utf-8")
    assert reuse_score(log, "task-x", edited_files=["a.py"]) is None

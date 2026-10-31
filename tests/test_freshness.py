"""freshness（T4.5）的 DoD 契约：EDIT 后 stale + 强制重读 / 锚定估算偏差 <20%。

规格 §7.5-T4.5 两条 DoD + 不变量 20（写入即失效）。
"""

import json
import math

from litmus.freshness import FreshnessTracker, UsageAnchoredEstimator


def _read_msg(call_id: str, path: str) -> list[dict]:
    return [
        {
            "role": "assistant",
            "content": "read",
            "tool_calls": [{"id": call_id, "type": "function", "function": {"name": "read", "arguments": json.dumps({"path": path})}}],
        },
        {"role": "tool", "tool_call_id": call_id, "content": f"content of {path}"},
    ]


def _edit_msg(call_id: str, path: str) -> list[dict]:
    return [
        {
            "role": "assistant",
            "content": "edit",
            "tool_calls": [{"id": call_id, "type": "function", "function": {"name": "edit", "arguments": json.dumps({"path": path})}}],
        },
        {"role": "tool", "tool_call_id": call_id, "content": "patched"},
    ]


def test_edit_marks_reference_stale_and_forces_reread():
    """DoD-1：EDIT 改 F 后，F 的旧引用已标 stale 且强制重读被触发。"""
    msgs = [{"role": "system", "content": "sys"}]
    tr = FreshnessTracker()

    msgs.extend(_read_msg("c1", "src/a.py"))
    tr.scan(msgs)
    assert not tr.is_stale("src/a.py")
    assert tr.references("src/a.py") == 1  # 一条引用在册

    msgs.extend(_edit_msg("c2", "src/a.py"))
    tr.scan(msgs)

    assert tr.is_stale("src/a.py")  # 写入即失效
    stale_refs = tr.stale_refs()
    assert [r.path for r in stale_refs] == ["src/a.py"]  # 旧引用（c1 的读）已标 stale

    pending = msgs.copy()
    assert tr.gate(pending) is True  # 强制重读闸门触发
    assert "src/a.py" in pending[-1]["content"]
    assert "[STALE CONTEXT]" in pending[-1]["content"]


def test_reread_refreshes():
    """强制重读落地（新 read 进上下文）→ 恢复 fresh；gate 不再触发。"""
    msgs = [{"role": "system", "content": "sys"}]
    tr = FreshnessTracker()
    msgs.extend(_read_msg("c1", "src/a.py"))
    tr.scan(msgs)
    msgs.extend(_edit_msg("c2", "src/a.py"))
    tr.scan(msgs)
    assert tr.is_stale("src/a.py")

    msgs.extend(_read_msg("c3", "src/a.py"))  # 重读发生
    tr.scan(msgs)
    assert not tr.is_stale("src/a.py")
    assert tr.references("src/a.py") == 2  # 新引用接管（旧引用仍在史册，供审计）

    assert tr.gate(msgs.copy()) is False


def test_mark_refreshed_alias():
    tr = FreshnessTracker()
    tr.note_read("f.py")
    tr.note_edit("f.py")
    assert tr.is_stale("f.py")
    tr.mark_refreshed("f.py")  # Runner 在重读结果落地后调用
    assert not tr.is_stale("f.py")


def test_multi_file_isolation():
    """EDIT 改 a.py 不作废 b.py 的引用——失效按路径精确记账。"""
    msgs = [{"role": "system", "content": "sys"}]
    tr = FreshnessTracker()
    msgs.extend(_read_msg("c1", "src/a.py"))
    msgs.extend(_read_msg("c2", "src/b.py"))
    tr.scan(msgs)
    msgs.extend(_edit_msg("c3", "src/a.py"))
    tr.scan(msgs)

    assert tr.is_stale("src/a.py")
    assert not tr.is_stale("src/b.py")
    assert tr.stale_paths() == ["src/a.py"]


def test_scan_survives_list_shrink():
    """压缩把消息列表缩短后：重扫不炸、已见失效不丢（压缩后由快照足迹续接）。"""
    msgs = [{"role": "system", "content": "sys"}]
    tr = FreshnessTracker()
    msgs.extend(_read_msg("c1", "src/a.py"))
    msgs.extend(_edit_msg("c2", "src/a.py"))
    tr.scan(msgs)
    assert tr.is_stale("src/a.py")

    shrunken = msgs[-3:]  # 模拟 T4.3 压缩（edit 对还在尾部）
    tr.scan(shrunken)
    assert tr.is_stale("src/a.py")  # 重扫重登记，失效语义保持
    assert tr.gate(shrunken.copy()) is True


def test_anchored_estimation_within_20pct():
    """DoD-2：锚定估算与实测偏差 < 20%（对样例会话，模拟 provider 真实 1/3 比例）。"""
    est = UsageAnchoredEstimator()
    samples = [
        "Reading the repository structure to locate the failing module" * 8,
        "def days_in_month(y, m):  # leap-year aware February\n    return 30" * 20,
        "E   assert 366 == 365\nE    +  where 366 = days_in_year(2100)\n" * 15,
    ]
    for s in samples:
        true_tokens = math.ceil(len(s) / 3.0)  # 模拟 provider：真实比例 3.0 字符/token
        est.calibrate(prompt_tokens=true_tokens, text_chars=len(s))

    probe = "x" * 3000
    true_probe = len(probe) / 3.0
    got = est.estimate(len(probe))
    deviation = abs(got - true_probe) / true_probe
    assert deviation < 0.20  # DoD 红线
    print(f"[DoD-2] anchored estimate {got} vs true {true_probe:.0f} (deviation {deviation:.1%})")


def test_anchor_clamped_against_pollution():
    """夹在 [0.1, 2.5]：多模态/超短文本抬不爆，重复文本压不穿。"""
    est = UsageAnchoredEstimator()
    est.calibrate(prompt_tokens=50, text_chars=5)  # 超短文本：比例 10 → 夹到 2.5
    assert est.tokens_per_char == 2.5
    assert est.estimate(4000) == 10000

    est.calibrate(prompt_tokens=1, text_chars=100_000)  # 低密度：比例 1e-5 → 夹到 0.1
    assert est.tokens_per_char == 0.1
    assert est.estimate(4000) == 400


def test_anchor_ignores_invalid_samples():
    est = UsageAnchoredEstimator()
    before = est.tokens_per_char
    assert est.calibrate(prompt_tokens=0, text_chars=100) == before
    assert est.calibrate(prompt_tokens=10, text_chars=0) == before
    assert est.tokens_per_char == before


def test_anchor_estimates_before_calibration():
    """校准前用 1/3.4 先验——不是从零猜。"""
    est = UsageAnchoredEstimator()
    assert est.estimate(3400) == 1000

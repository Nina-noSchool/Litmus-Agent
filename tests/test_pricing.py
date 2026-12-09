"""成本口径：缓存命中价、峰谷价、价格条目向后兼容。

闸门（--max-cost）读的就是 estimated_cost，口径错了它拦的就不是钱。
历史教训：全部输入按未命中价算，实测 89% 命中时把账单高估 4.6 倍。
"""

import json
from datetime import datetime, timezone

import pytest

from litmus import llm as llm_module
from litmus.llm import LLM, _is_peak


def _bare(model="deepseek-flash", prompt=0, completion=0, hit=0) -> LLM:
    """不建 client 的实例：estimated_cost 只读累计量与价格表。"""
    inst = LLM.__new__(LLM)
    inst.model = model
    inst.total_prompt_tokens = prompt
    inst.total_completion_tokens = completion
    inst.total_cache_hit_tokens = hit
    return inst


@pytest.fixture(autouse=True)
def _isolate_pricing(monkeypatch, tmp_path):
    """价格表与峰谷判定都钉死：本机 ~/.litmus/pricing.json 不该影响测试。"""
    monkeypatch.setattr(llm_module, "PRICING_FILE", tmp_path / "pricing.json")
    monkeypatch.setattr(llm_module, "_is_peak", lambda now=None: False)


def test_cache_hits_billed_at_hit_rate(monkeypatch):
    # 1M 输入里 90 万命中：10 万 × 0.15 + 90 万 × 0.003
    monkeypatch.setattr(
        llm_module, "_load_pricing",
        lambda: {"deepseek-flash": (0.15, 0.60, 0.003, 0.30, 1.20, 0.006)},
    )
    cost = _bare(prompt=1_000_000, hit=900_000).estimated_cost
    assert cost == pytest.approx(0.0177)


def test_measured_run_matches_the_real_bill(monkeypatch):
    # 实测样本：31.8 万输入（28.3 万命中）+ 9079 输出，真实账单 ¥0.0766
    monkeypatch.setattr(
        llm_module, "_load_pricing",
        lambda: {"deepseek-flash": (0.15, 0.60, 0.003, 0.30, 1.20, 0.006)},
    )
    cost = _bare(prompt=317_654, completion=9_079, hit=283_008).estimated_cost
    assert cost == pytest.approx(0.0115, abs=1e-4)


def test_peak_rate_applies_when_in_peak_window(monkeypatch):
    monkeypatch.setattr(
        llm_module, "_load_pricing",
        lambda: {"deepseek-flash": (0.15, 0.60, 0.003, 0.30, 1.20, 0.006)},
    )
    monkeypatch.setattr(llm_module, "_is_peak", lambda now=None: True)
    cost = _bare(prompt=1_000_000, hit=900_000).estimated_cost
    assert cost == pytest.approx(0.0354)  # 峰时是谷时的两倍


def test_two_tuple_pricing_keeps_old_semantics(monkeypatch):
    # 没有命中档：总输入全额按输入价计，与改动前一致
    monkeypatch.setattr(llm_module, "_load_pricing", lambda: {"gpt-4.1": (2, 8)})
    cost = _bare(model="gpt-4.1", prompt=1_000_000, completion=0, hit=900_000).estimated_cost
    assert cost == pytest.approx(2.0)


def test_unknown_model_has_no_estimate(monkeypatch):
    monkeypatch.setattr(llm_module, "_load_pricing", dict)
    assert _bare(model="who-knows").estimated_cost is None


def test_hits_larger_than_prompt_do_not_go_negative(monkeypatch):
    # 提供方回报异常时，未命中数夹到 0，绝不出现负成本
    monkeypatch.setattr(
        llm_module, "_load_pricing",
        lambda: {"deepseek-flash": (0.15, 0.60, 0.003, 0.30, 1.20, 0.006)},
    )
    cost = _bare(prompt=100, hit=500).estimated_cost
    assert cost == pytest.approx(500 * 0.003 / 1_000_000)


def test_is_peak_window_boundaries():
    def at(day, hour):
        return datetime(2026, 12, day, hour, 0, tzinfo=timezone.utc)

    assert _is_peak(at(8, 1))       # 周二 01:00 峰
    assert _is_peak(at(8, 3))       # 周二 03:59 前仍是峰
    assert not _is_peak(at(8, 4))   # 04:00 谷
    assert _is_peak(at(8, 6))       # 06:00 峰
    assert not _is_peak(at(8, 10))  # 10:00 谷
    assert not _is_peak(at(8, 12))  # 午间谷
    assert not _is_peak(at(12, 2))  # 周六全谷
    assert not _is_peak(at(13, 7))  # 周日全谷


def test_user_override_supports_six_tuple(monkeypatch, tmp_path):
    override = tmp_path / "pricing.json"
    override.write_text(
        json.dumps({"my-model": [1, 2, 0.1, 2, 4, 0.2], "bad": [1]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(llm_module, "PRICING_FILE", override)
    table = llm_module._load_pricing()
    assert table["my-model"] == (1.0, 2.0, 0.1, 2.0, 4.0, 0.2)
    assert "bad" not in table  # 形状不合法的单条跳过，不牵连整张表

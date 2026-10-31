"""days_in_month 的测试：全部 P2P（依赖 is_leap，但缺陷不影响这些用例）。"""

import pytest
from minidate import days_in_month


def test_february():
    assert days_in_month(2024, 2) == 29  # 闰年二月
    assert days_in_month(2023, 2) == 28


def test_other_months():
    assert days_in_month(2023, 4) == 30
    assert days_in_month(2023, 12) == 31


def test_month_out_of_range():
    with pytest.raises(ValueError):
        days_in_month(2023, 13)

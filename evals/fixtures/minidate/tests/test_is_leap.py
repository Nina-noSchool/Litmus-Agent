"""is_leap 的测试：P2P（常规年）+ F2P（世纪年，修复前必失败）。"""

from minidate import is_leap


def test_regular_years():
    # P2P：常规闰年/平年，缺陷版也能通过
    assert is_leap(1996) is True
    assert is_leap(1997) is False
    assert is_leap(2004) is True


def test_century_years():
    # F2P（issue #7）：1900 平年、2000 闰年——缺陷版 1900 误判为闰年
    assert is_leap(1900) is False
    assert is_leap(2000) is True

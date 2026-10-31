"""minidate.core — 修复版（issue #7 的真实修复：补世纪年规则）。

T2.3 剧本用它覆盖 VM 工作区里的缺陷版 core.py——这就是"agent 产出的补丁"
（回卷场景：修复内容来自真实 issue 的标准修法）。
"""

MONTH_LENGTHS = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


# is_leap: 闰年判定——格里高利历规则
def is_leap(year: int) -> bool:
    # 修复 (issue #7)：补上世纪年规则——能被 100 整除时还须能被 400 整除。
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


# days_in_month: 指定年月的天数（month 从 1 起）
def days_in_month(year: int, month: int) -> int:
    if not 1 <= month <= 12:
        raise ValueError(f"month out of range: {month}")
    if month == 2:
        return 29 if is_leap(year) else 28
    return MONTH_LENGTHS[month - 1]

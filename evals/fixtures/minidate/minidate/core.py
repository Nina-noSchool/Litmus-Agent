"""minidate.core — 闰年与月份天数。现状：issue #7 已修（世纪年规则见 is_leap）。"""

MONTH_LENGTHS = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


# is_leap: 闰年判定——格里高利历规则
def is_leap(year: int) -> bool:
    # 修复 (issue #7)：补世纪年规则——能被 100 整除时还须能被 400 整除。
    # 1900 平年（% 100 == 0 且 % 400 != 0），2000 闰年（% 400 == 0）。
    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)


# days_in_month: 指定年月的天数（month 从 1 起）
def days_in_month(year: int, month: int) -> int:
    if not 1 <= month <= 12:
        raise ValueError(f"month out of range: {month}")
    if month == 2:
        return 29 if is_leap(year) else 28
    return MONTH_LENGTHS[month - 1]

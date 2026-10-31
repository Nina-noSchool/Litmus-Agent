"""minidate.core — 闰年与月份天数。极小但真实：缺陷就藏在第 12 行。"""

MONTH_LENGTHS = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)


# is_leap: 闰年判定——格里高利历规则
def is_leap(year: int) -> bool:
    # BUG (issue #7): 只查了 % 4，漏掉世纪年规则——
    # 1900 会误判为闰年（能被 100 整除但不能被 400 整除）。
    return year % 4 == 0


# days_in_month: 指定年月的天数（month 从 1 起）
def days_in_month(year: int, month: int) -> int:
    if not 1 <= month <= 12:
        raise ValueError(f"month out of range: {month}")
    if month == 2:
        return 29 if is_leap(year) else 28
    return MONTH_LENGTHS[month - 1]

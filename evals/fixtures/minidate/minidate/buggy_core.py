"""minidate.core — 缺陷版（T2.3 修复前状态，issue #7 未修）。

与 fixed_core.py 成对：剧本在 VM 工作区里用 cp 切换二者，
让"修复前 F2P 真失败"可重复演示。
"""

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

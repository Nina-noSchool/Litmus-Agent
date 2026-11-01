# minidate — 一个真实 bug 的微型日期库（T2.3 回归夹具）

> 这是一个**真实形态**的微型开源仓库夹具：真实包结构、真实测试、真实 issue 报告
> （issue 文风与真实日期库的闰年缺陷报告一致——`year % 4 == 0` 漏掉世纪年规则，
> 是历次真实开源项目里反复出现的经典缺陷）。
> 用途：T2.3 容器内真实跑测——修复前 F2P 必须真失败，修复后产出首个带证据的真 verdict。

## Issue #7: is_leap says 1900 is a leap year

```
minidate.is_leap(1900) returns True. 1900 is NOT a leap year
(century rule: divisible by 100 but not by 400). 2000 IS a leap year
(divisible by 400). The % 4 check misses both cases.
```

## 布局

- `minidate/core.py` — `is_leap` / `days_in_month`（缺陷已在 issue #7 修复；
  换装演示仍用成对变体 `buggy_core.py` / `fixed_core.py`）
- `tests/test_is_leap.py` — P2P：常规年；**F2P：世纪年**（修复前必失败）
- `tests/test_days_in_month.py` — P2P：二月与大小月
- `conftest.py` / `pyproject.toml` — 保护面成员（契约关演示）

"""A3 准备：重跑 click-001 四单元之前，从账本剔除旧的四条单元。

驱动 t62_eval.py 按 unit id 断点续跑（done_ids 跳过），不剔除等于一个都不跑。
本脚本只做这一件事，并把剔除前的账本备份到系统临时目录留痕。

注意：剔除是**账本口径**操作，不等于退款——旧四单元实花 ¥1.4887 已付，
不会因剔除而退回；重跑后账本 real_total 会低于累计现金支出。

用法：.venv\\Scripts\\python.exe -X utf8 evals/t62_prep_click_rerun.py
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path
from tempfile import gettempdir

LEDGER = Path(__file__).parent / "eval-results.json"
DROP = (
    "on/click-001/r1",
    "on/click-001/r2",
    "off/click-001/r1",
    "third/click-001/r1",
)


def main() -> int:
    data = json.loads(LEDGER.read_text(encoding="utf-8"))
    units = data["units"]
    present = [u["unit"] for u in units if u["unit"] in DROP]
    if not present:
        print(f"already prepared: none of {DROP} present, units={len(units)}")
        return 0

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = Path(gettempdir()) / f"litmus-eval-results-{stamp}.json"
    shutil.copyfile(LEDGER, backup)
    if not backup.exists() or backup.stat().st_size == 0:
        raise SystemExit(f"backup failed: {backup}")
    print(f"backup: {backup} ({backup.stat().st_size} bytes)")

    before_total = data["budget"]["real_total"]
    before_n = len(units)
    dropped_cost = sum(u["cost_yuan_real"] for u in units if u["unit"] in DROP)
    kept = [u for u in units if u["unit"] not in DROP]
    data["units"] = kept
    data["budget"]["real_total"] = round(sum(u["cost_yuan_real"] for u in kept), 4)
    LEDGER.write_text(
        json.dumps(data, ensure_ascii=False, indent=1),
        encoding="utf-8",
        newline="",
    )
    print(f"dropped {len(present)} units: {', '.join(sorted(present))}")
    print(f"units {before_n} -> {len(kept)}; dropped cost ¥{dropped_cost:.4f}")
    print(f"real_total ¥{before_total:.4f} -> ¥{data['budget']['real_total']:.4f}")
    print("NOTE: 剔除不等于退款，累计现金支出仍含已付的 ¥1.4887")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

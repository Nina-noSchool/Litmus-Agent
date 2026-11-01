"""T6.2 前置第一步（ADR-017/019）：3 任务 dry-run——真 LLM 单任务成本实测。

模型硬锁（用户拍板 2026-11-01）：**只许 deepseek-flash**。.env 提供三变量，
本驱动在跑任何任务前再断言一次——deepseek-v4-pro 没有出现的通道。

谷价口径（2026-11-01 周日 = 全天空闲档）：输入未命中 ¥1/M、缓存命中
¥0.02/M、输出 ¥4/M。成本按**保守上界**计：全部输入按未命中 ¥1/M
（缓存折扣不计）——真实账单只会 ≤ 此数，预算回填不冒进。

三个任务取材（采集时已就位的基底与镜像）：
    minidate-001    evals/fixtures/minidate      + repo-t62-assembly
    tblib-001       curation/tblib-base         + repo-tblib-001
    validators-003  curation/validators3-base   + repo-validators-001

预算数学（回填 EVAL_BUDGET_CAP 的公式）：主评测 12 题 × 3 轮 + OFF 臂 36 +
第三臂 12 = 84 个任务次 → 建议 cap = ceil(单任务成本 × 84)。产出
dryrun-cost.json（只含 token 数与成本，无任何凭证）。
"""

import json
import sys
import tempfile
import time
from pathlib import Path

from litmus.config import Config
from litmus.governed_runner import GovernedRunner
from litmus.llm import LLM
from litmus.regression import load_tasks

HERE = Path(__file__).resolve().parent
CUR = Path(r"D:\computer\pycharm_house\curation")

MODEL_LOCK = "deepseek-flash"  # 硬锁：唯一许可模型（用户拍板，绝对不许换）
PRICE_IN_UNCACHED = 1.0  # ¥/M（谷价输入未命中——上界口径，缓存命中 ¥0.02/M 不计）
PRICE_OUT = 4.0  # ¥/M（谷价输出）
MAX_REPAIR_ROUNDS = 2  # dry-run 成本上界口径：每任务 ≤3 次闸门验证

# (task_id, 本地基底 = base+test_patch 就绪的仓, per-repo 镜像)
PLAN = [
    ("minidate-001", HERE / "fixtures" / "minidate", "repo-t62-assembly"),
    ("tblib-001", CUR / "tblib-base", "repo-tblib-001"),
    ("validators-003", CUR / "validators3-base", "repo-validators-001"),
]


def main() -> int:
    cfg = Config.from_env()
    # 模型硬锁断言：这不是检查，是预算的闸门
    assert cfg.model == MODEL_LOCK, f"MODEL LOCK VIOLATED: {cfg.model!r} != {MODEL_LOCK!r}"
    assert cfg.api_key, ".env missing litmus_API_KEY"
    llm = LLM(cfg.model, cfg.api_key, cfg.base_url)
    tasks = {t.task_id: t for t in load_tasks(HERE)}
    root = Path(tempfile.mkdtemp(prefix="litmus-t62-dryrun-"))
    # argv 过滤：只重跑指定任务（已完成任务的 token 数据从既有 artifact 合并，不重复花钱）
    only = set(sys.argv[1:])
    unknown = only - {p[0] for p in PLAN}
    assert not unknown, f"unknown task ids: {sorted(unknown)}"
    plan = [p for p in PLAN if not only or p[0] in only]
    print(f"[0] model={cfg.model} (locked) base_url={cfg.base_url} out={root} plan={[p[0] for p in plan]}")

    results = []
    for task_id, fixture, image in plan:
        task = tasks[task_id]
        before_pt = llm.total_prompt_tokens
        before_ct = llm.total_completion_tokens
        before_hit = llm.total_cache_hit_tokens
        t0 = time.time()
        gr = GovernedRunner(
            task, fixture, image, llm, root / f"store-{task_id}",
            max_repair_rounds=MAX_REPAIR_ROUNDS,
        )
        try:
            gr.run(task.issue_text)
            verdict = gr.last_verdict.outcome if gr.last_verdict else "no-verdict"
            error = None
        except Exception as exc:  # noqa: BLE001 —— dry-run 的失败也是成本数据
            verdict, error = "runner-error", f"{type(exc).__name__}: {exc}"
        wall = time.time() - t0
        pt = llm.total_prompt_tokens - before_pt
        ct = llm.total_completion_tokens - before_ct
        hit = llm.total_cache_hit_tokens - before_hit
        miss = pt - hit
        # 真实口径：命中 ¥0.02/M + 未命中 ¥1/M + 输出 ¥4/M（谷价全表）
        cost_real = (hit * 0.02 + miss * PRICE_IN_UNCACHED + ct * PRICE_OUT) / 1_000_000
        cost_upper = (pt * PRICE_IN_UNCACHED + ct * PRICE_OUT) / 1_000_000
        results.append(
            {
                "task_id": task_id,
                "verdict": verdict,
                "error": error,
                "wall_seconds": round(wall, 1),
                "prompt_tokens": pt,
                "completion_tokens": ct,
                "cache_hit_tokens": hit,
                "cache_hit_ratio": round(hit / pt, 3) if pt else None,
                "cost_yuan_upper": round(cost_upper, 4),
                "cost_yuan_real": round(cost_real, 4),
                "vm_patches": len(gr.patches),
            }
        )
        print(
            f"[run] {task_id}: verdict={verdict} wall={wall:.0f}s "
            f"tokens={pt}/{ct} hit={hit / pt:.0%} cost≤¥{cost_upper:.3f} real≈¥{cost_real:.3f}"
        )

    # 合并既有结果（同 task_id 以本次为准），均值/预算数学始终按全 3 任务算。
    # 真实口径（缓存命中）只在新采集器跑过的任务上有——旧条目缺字段按上界计
    out = HERE / "dryrun-cost.json"
    prev: dict = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    rerun_ids = {r["task_id"] for r in results}
    merged = [r for r in prev.get("scenarios", []) if r["task_id"] not in rerun_ids] + results
    merged.sort(key=lambda r: [p[0] for p in PLAN].index(r["task_id"]))
    per_task_upper = sum(r["cost_yuan_upper"] for r in merged) / len(merged)
    has_real = [r for r in merged if r.get("cost_yuan_real") is not None]
    per_task_real = sum(r["cost_yuan_real"] for r in has_real) / len(has_real) if has_real else None
    full_upper = per_task_upper * 84  # 12 题 × 3 轮 + OFF 臂 36 + 第三臂 12
    full_real = per_task_real * 84 if per_task_real is not None else None
    if full_real is not None:
        cap, basis = -(-int(full_real * 100) // 100), "real (cache-hit measured)"
    else:
        cap, basis = -(-int(full_upper * 100) // 100), "upper bound (no cache data)"
    report = {
        "model": cfg.model,
        "pricing_note": "upper: all input at uncached ¥1/M; real: hit ¥0.02/M + miss ¥1/M + output ¥4/M",
        "scenarios": merged,
        "per_task_cost_yuan_upper": round(per_task_upper, 4),
        "per_task_cost_yuan_real": round(per_task_real, 4) if per_task_real is not None else None,
        "full_eval_cost_yuan_upper": round(full_upper, 2),
        "full_eval_cost_yuan_real": round(full_real, 2) if full_real is not None else None,
        "suggested_eval_budget_cap_yuan": cap,
        "cap_basis": basis,
    }
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[sum] upper: per-task≤¥{per_task_upper:.3f} × 84 ≈ ¥{full_upper:.2f} | "
        + (f"real: per-task≈¥{per_task_real:.3f} × 84 ≈ ¥{full_real:.2f} | " if full_real is not None else "")
        + f"EVAL_BUDGET_CAP = ¥{cap} ({basis})"
    )
    print(f"[done] {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

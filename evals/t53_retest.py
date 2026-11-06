"""T5.3 半自动·第二步（ADR-021）：策略候选双闸门复测，带每任务硬超时。

主模式：.venv\\Scripts\\python.exe -X utf8 evals\\t53_retest.py
  逐个任务以子进程 + timeout 跑 --one；某任务超时或崩溃只记该任务，
  不拖死整轮。2026-11-06 上午实测：llm.py 的 stream=True 无显式读超时，
  提供方挂起流时主进程 CPU 停滞、零输出 58 分钟，故加子进程隔离。
  STOP_ON_TIMEOUT：出现一次超时即早停（疑似 API 侧阻塞，继续只是烧时间），
  剩余任务如实标「未跑」。
子模式：... evals\\t53_retest.py --one <task_id>
  stdout 只打一行 LEDGER-UPDATE JSON，由主进程解析汇总。

四道止血（对应上午的四处失效点）：
- 子进程 timeout + kill，不让流式挂起拖死整轮；
- 每行 flush=True，进程被杀也不丢已完成任务的结论；
- 每完成一个任务就追加写 OUT（jsonl），外层日志不再是唯一副本；
- 超时早停，剩余任务标「未跑」而非假装在跑。

模型硬锁 deepseek-flash；成本用谷价口径（与 t62_eval 一致）。
局限：超时只 kill 直接子进程，VM 侧残留容器/连接不保证清理，需人工核对。

用法：.venv\\Scripts\\python.exe -X utf8 evals\\t53_retest.py
"""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, "src")

from litmus.config import Config
from litmus.governed_runner import GovernedRunner, restore_base
from litmus.llm import LLM
from litmus.regression import load_tasks
from litmus.strategy import load_strategy

ROOT = "evals/strategies"
CUR = "D:/computer/pycharm_house/curation"
MODEL_LOCK = "deepseek-flash"
CANDIDATE = "strategy-v2-differential-debugging"
OUT = "evals/t53-retest-results.jsonl"
TASK_TIMEOUT = 1800
STOP_ON_TIMEOUT = True
CARRIED_CASH = 13.16  # 交班基线（2026-11-06 晨）；上午被取消复测的增量未核实

FAILED_TASKS = {
    "tblib-001": ("tblib-base", "repo-tblib-001"),
    "dateutil-001": ("dateutil-base", "repo-dateutil-001"),
    "click-001": ("click-base", "repo-click-001"),
}
IMAGES = {
    "tblib-001": "repo-tblib-001",
    "dateutil-001": "repo-dateutil-001",
    "click-001": "repo-click-001",
}


def _safe(base, *parts):
    p = os.path.realpath(os.path.join(base, *parts))
    assert p.startswith(os.path.realpath(base)), "path escape"
    return p


def _real_cost(hit: int, prompt: int, completion: int) -> float:
    miss = max(0, prompt - hit)
    return (hit * 0.02 + miss * 1.0 + completion * 4.0) / 1_000_000


def _row(tid, verdict, error, wall, prompt=0, completion=0, hit=0):
    return {
        "unit": f"{CANDIDATE}/{tid}",
        "candidate": CANDIDATE,
        "task_id": tid,
        "gate_verdict": verdict,
        "error": error,
        "wall_seconds": round(wall, 1),
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cache_hit_tokens": hit,
    }


def _append(row):
    with open(OUT, "a", encoding="utf-8", newline="") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _emit(row):
    print("LEDGER-UPDATE " + json.dumps(row, ensure_ascii=False), flush=True)
    _append(row)


def _run_one(tid: str) -> int:
    """子进程：跑单个任务，只打一行 LEDGER-UPDATE。"""
    cfg = Config.from_env()
    assert cfg.model == MODEL_LOCK, f"MODEL LOCK VIOLATED: {cfg.model!r}"
    llm = LLM(cfg.model, cfg.api_key, cfg.base_url)
    t0 = time.time()
    error = None
    verdict = None
    try:
        tasks = {t.task_id: t for t in load_tasks("evals")}
        _, body, _ = load_strategy(ROOT, CANDIDATE)
        task = tasks[tid]
        base = _safe(CUR, FAILED_TASKS[tid][0])
        restore_base(task, base)
        gr = GovernedRunner(
            task, base, IMAGES[tid], llm, tempfile.mkdtemp(prefix="litmus-t53-"),
            max_repair_rounds=2, strategy_body=body,
        )
        gr.run(task.issue_text)
        verdict = gr.last_verdict.outcome if gr.last_verdict else "no-verdict"
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
    print(
        "LEDGER-UPDATE " + json.dumps(_row(
            tid, verdict, error, time.time() - t0,
            llm.total_prompt_tokens, llm.total_completion_tokens,
            llm.total_cache_hit_tokens,
        ), ensure_ascii=False),
        flush=True,
    )
    return 0


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "--one":
        return _run_one(sys.argv[2])

    cfg = Config.from_env()
    assert cfg.model == MODEL_LOCK, f"MODEL LOCK VIOLATED: {cfg.model!r}"
    rows: list[dict] = []
    stop = False
    for tid in FAILED_TASKS:
        if stop:
            row = _row(tid, None, "未跑：前置任务超时，按早停规则跳过", 0.0)
            _emit(row)
            rows.append(row)
            continue
        t0 = time.time()
        try:
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", "evals/t53_retest.py", "--one", tid],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=TASK_TIMEOUT, check=False,
            )
            line = next(
                (x for x in proc.stdout.splitlines() if x.startswith("LEDGER-UPDATE ")),
                None,
            )
            if line:
                row = json.loads(line[len("LEDGER-UPDATE "):])
            else:
                tail = (proc.stderr or "").strip().splitlines()
                row = _row(
                    tid, None,
                    f"no LEDGER-UPDATE (rc={proc.returncode}): "
                    f"{tail[-1] if tail else 'no stderr'}",
                    time.time() - t0,
                )
        except subprocess.TimeoutExpired:
            row = _row(
                tid, None,
                f"TimeoutExpired after {TASK_TIMEOUT}s（已 kill 直接子进程）",
                time.time() - t0,
            )
            stop = STOP_ON_TIMEOUT
        _emit(row)
        rows.append(row)

    # 累计现金必须从账本全量历史算，不能只用本轮 rows：
    # 2026-11-06 两轮复测各从同一个 CARRIED_CASH 起算，第二轮少报了 ¥1.5617。
    hist = [
        json.loads(line)
        for line in Path(OUT).read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("{")
    ]

    def cost_of(seq):
        return sum(
            _real_cost(r["cache_hit_tokens"], r["prompt_tokens"], r["completion_tokens"])
            for r in seq
        )

    print(
        f"[done] round_rows={len(rows)} round_cost=¥{cost_of(rows):.4f} "
        f"ledger_rows={len(hist)} cumulative_added=¥{cost_of(hist):.4f} "
        f"cash≈¥{CARRIED_CASH + cost_of(hist):.4f} "
        f"(carried={CARRIED_CASH}，上午增量未核实)",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

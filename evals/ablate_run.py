"""ADR-031 消融实验臂驱动：记忆注入 ON 臂 ×10 任务（对照 = T6.2 ON 臂账本）。

复用 t62_eval 的机器（模型锁/夹具表/成本核算/断点续跑/预算闸门）；接线
ADR-024 记忆：每单元前 card_for → memory_card 参数（MEMORY 保护区注入），
scrutiny_for → 加严参数（v1/v2 范围：mutation_runner 留空——触发留账，效果
留档未测）。

- `python evals/ablate_run.py`：v1 口径（单轮 r1，账本 ablation-results.json）；
- `python evals/ablate_run.py --v2`（ADR-031 v2）：双轮 r1/r2 全部在当前代码
  上重跑，独立账本 `ablation-results-v2.json`，与 T6.2 ON 臂**同口径对照**
  （两轮取最优 + 轮间翻转率）——python 过滤的回归哈希保证 minijava（java
  冒烟夹具，ADR-036）不入指纹、不入单元表（python 口径分账）。

前置：`python evals/materialize_memory.py` 先物化（零 token）。
需容器 + API key；按账本断点续跑，--flags 不进前缀过滤。
"""

import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import t62_eval as t62
from t62_eval import CUR, MAX_REPAIR_ROUNDS, MODEL_LOCK, _real_cost, _regression_hash

import litmus.governed_runner as gov
from litmus.config import Config
from litmus.governed_runner import GovernedRunner
from litmus.llm import LLM
from litmus.memory import FailureRepairPair, MemoryStore
from litmus.regression import load_tasks

HERE = Path(__file__).resolve().parent
MEMORY_DIR = HERE / "memory"


def _family_fp(task) -> str:
    """口径②：与 materialize 同款家族指纹（repo_url 派生，同上游仓共享坑位）。"""
    import hashlib

    return hashlib.sha256(str(task.repo_url).encode("utf-8")).hexdigest()[:16]


def _run_on_mem(task, fixture, image, llm, store, memory_card, scrutiny):
    """ON 臂 + 记忆接线：memory_card 进 MEMORY 保护区，scrutiny 进加严钩子。

    返回 (detail dict, gr)——gr 供驱动侧 pair 记录（ADR-032③）。
    """
    gr = GovernedRunner(
        task,
        fixture,
        image,
        llm,
        store,
        max_repair_rounds=MAX_REPAIR_ROUNDS,
        memory_card=memory_card or "",
        scrutiny=scrutiny,
        mutation_runner=None,  # 消融范围：触发留账，效果留档未测（ADR-031⑤）
    )
    gr.run(task.issue_text)
    verdict = gr.last_verdict.outcome if gr.last_verdict else "no-verdict"
    detail = {
        "gate_verdict": verdict,
        "repair_rounds": gr.repair_rounds,
        "vm_patches": len(gr.patches),
        "memory_card_chars": len(memory_card or ""),
        "scrutiny_boost": bool(scrutiny),
    }
    return detail, gr


def _record_repair_pair(store, task, gr, reg: str, family_fp: str) -> str | None:
    """ADR-032③：修补翻盘（pass + repair>0 + 有翻盘前证据）→ 失败-修复对入库。

    error_class 写死：fail 后翻盘 = edit_error；unknown 后恢复 =
    verification_env_error。策略文本自述但挂闸门 pass 凭证（T5.1 同款取舍）。
    resume 后翻盘证据为空 → 返回 None（跨进程翻转不入档，诚实边界）。
    """
    if gr.last_verdict is None or gr.last_verdict.outcome != "pass":
        return None
    if gr.repair_rounds <= 0 or gr.last_fail_verdict is None:
        return None
    fail = gr.last_fail_verdict
    # 翻盘前证据从 Verdict.evidence 取（Verdict 不携带 tests——runner 只留
    # 最后一次 run；v2 消融实测：fail.tests AttributeError，pair 从未入库）
    if fail.evidence:
        ref = fail.evidence[0]
        loc = f"{ref.file}:{ref.line}" if ref.line else (ref.file or "?")
        failure_summary = f"{loc}: {ref.excerpt[:120]}"
    else:
        failure_summary = f"F2P not flipped (flags: {len(fail.anti_cheat.flags)})"
    error_class = "verification_env_error" if fail.outcome == "unknown" else "edit_error"
    pair = FailureRepairPair(
        env_fp=f"eval-{reg}",
        repo_fp=family_fp,
        error_class=error_class,
        failure_summary=failure_summary,
        strategy=gr.repair_summary[:300],
        verdict="pass",
        tree_hash=reg,  # 口径①：回归集指纹作世界锚（与 incidents 同款退化）
    )
    return store.add(pair)


def main() -> int:
    cfg = Config.from_env()
    assert cfg.model == MODEL_LOCK, f"MODEL LOCK VIOLATED: {cfg.model!r}"
    assert cfg.api_key, ".env missing litmus_API_KEY"

    argv = sys.argv[1:]
    v2 = "--v2" in argv
    ledger_path = HERE / ("ablation-results-v2.json" if v2 else "ablation-results.json")
    only = [a for a in argv if not a.startswith("--") and a != "-"]

    store = MemoryStore(MEMORY_DIR)
    assert store.incidents(), "memory store empty — run `python evals/materialize_memory.py` first"

    reg = _regression_hash()
    llm = LLM(cfg.model, cfg.api_key, cfg.base_url)
    tasks: dict[str, tuple] = {}
    for t in load_tasks(HERE):
        for tid, fx, img in t62.TASKS:
            if t.task_id == tid:
                tasks[tid] = (t, fx, img)

    prev = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.exists() else {}
    done_ids = {u["unit"] for u in prev.get("units", [])}
    carried = float(prev.get("budget", {}).get("real_total", 0.0))
    results = list(prev.get("units", []))
    budget = {"real_total": carried}

    rounds = ("r1", "r2") if v2 else ("r1",)
    # 单元 = t62.TASKS（恰好 10 个 python 任务）——load_tasks 会把 java 冒烟
    # 任务（minijava-001）也装进来，而它的镜像/夹具不在消融表里（v2 实测
    # KeyError）；ADR-031 是 python 口径，java 消融另案
    units = [f"mem/{tid}/{r}" for r in rounds for (tid, _, _) in t62.TASKS]

    for unit in units:
        if only and not any(unit.startswith(p) for p in only):
            continue
        if unit in done_ids:
            continue
        tid = unit.split("/")[1]
        rnd = unit.split("/")[2]
        if budget["real_total"] >= cfg.eval_budget_cap:
            print(f"[budget] cap ¥{cfg.eval_budget_cap} reached — ablation stopped")
            break

        task, fixture, image = tasks[tid]
        gov.restore_base(task, fixture, conftest_template=CUR / "tblib-base" / "tests" / "conftest.py")
        store_dir = Path(tempfile.mkdtemp(prefix=f"litmus-ablate-{tid}-"))

        memory_card = store.card_v2(_family_fp(task), current_tree=reg)
        scrutiny = store.scrutiny_for(_family_fp(task), reg)

        before_pt, before_ct = llm.total_prompt_tokens, llm.total_completion_tokens
        before_hit = llm.total_cache_hit_tokens
        t0 = time.time()
        error = None
        gr = None
        try:
            detail, gr = _run_on_mem(task, fixture, image, llm, store_dir, memory_card, scrutiny)
        except Exception as exc:  # noqa: BLE001 —— 失败的任务次也是评测数据
            detail, error = {}, f"{type(exc).__name__}: {exc}"
        wall = time.time() - t0
        # pair 记录（ADR-032③）：修补翻盘（pass + repair>0 + 翻盘前证据在位）
        # → 失败-修复对入库——v2 的经验从采集运行累积（T6.2 历史不可回填）
        pair_key = None
        if gr is not None:
            try:
                pair_key = _record_repair_pair(store, task, gr, reg, _family_fp(task))
            except Exception as exc:  # noqa: BLE001
                print(f"[pair] recording failed: {exc}")
        pt = llm.total_prompt_tokens - before_pt
        ct = llm.total_completion_tokens - before_ct
        hit = llm.total_cache_hit_tokens - before_hit
        cost = _real_cost(hit, pt, ct)
        budget["real_total"] += cost
        entry = {
            "unit": unit, "arm": "mem", "task_id": tid, "round": rnd,
            "error": error, "wall_seconds": round(wall, 1),
            "prompt_tokens": pt, "completion_tokens": ct, "cache_hit_tokens": hit,
            "cost_yuan_real": round(cost, 4), "budget_real_total": round(budget["real_total"], 4),
            "reg": reg,
            "pair_recorded": bool(pair_key),
            **detail,
        }
        results.append(entry)
        ledger_path.write_text(
            json.dumps({"units": results, "budget": budget}, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )
        print(f"[run] {unit}: {json.dumps({k: v for k, v in entry.items() if k in ('gate_verdict', 'error', 'cost_yuan_real', 'memory_card_chars')}, ensure_ascii=False)}", flush=True)

    total_units = len(t62.TASKS) * len(rounds)
    print(f"[done] units={len(results)}/{total_units} budget=¥{budget['real_total']:.3f} ledger={ledger_path.name}", flush=True)
    print("[compare] 对照臂 = T6.2 ON r1/r2（eval-results.json，两轮取最优同口径）——报告由 report 阶段生成", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

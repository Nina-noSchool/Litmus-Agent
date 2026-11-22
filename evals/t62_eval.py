"""T6.2 主评测驱动（ADR-020）：40 任务次矩阵 + 预算对账降档 + 评测契约产出。

矩阵（r2：任务集 10 个）：
    on/r1    10 个   主评测第一轮（闸门全开）
    on/r2    10 个   主评测第二轮（降档后跳过）
    off      10 个   OFF 臂（ADR-012：裁决权关闭，自述完成即终止，
                     事后 verify_final 在断网容器跑 ground truth）
    third    10 个   第三臂（原版 CoreCoder 行为：无治理层，上游 agent
                     单发驱动，事后同一 ground truth）

纪律（全部代码强制）：
- 模型硬锁 deepseek-flash（≠ 即拒跑）；
- 矩阵级断点续跑：每个任务次完成即写 eval-results.json，重启跳过已完成单元；
- 预算对账：累计真实花费（命中 ¥0.02/M + 未命中 ¥1/M + 输出 ¥4/M）达 cap 的
  60% 触发降档（跳过全部未跑的 on/r2），达 cap 硬停；
- run_config 指纹 = Git SHA + 回归集内容哈希 + 模型/温度/max_tokens；
- 评分卡落 docs/evals/scorecard.md（证据层级表随附）。

用法：`python evals/t62_eval.py [unit-id 前缀 ...]`——无参 = 跑全部剩余单元。
"""

import hashlib
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import litmus.governed_runner as gov
from litmus.agent import Agent
from litmus.config import Config
from litmus.governed_runner import GovernedRunner
from litmus.llm import LLM
from litmus.regression import load_tasks
from litmus.sandbox import put_dir, run_pytest_hardened
from litmus.verifier import Verifier

HERE = Path(__file__).resolve().parent
CUR = Path(r"D:\computer\pycharm_house\curation")
LEDGER = HERE / "eval-results.json"
SCORECARD = HERE.parent / "docs" / "evals" / "scorecard.md"

MODEL_LOCK = "deepseek-flash"
PRICE_HIT, PRICE_MISS, PRICE_OUT = 0.02, 1.0, 4.0  # 谷价 ¥/M
MAX_REPAIR_ROUNDS = 2
DOWNSHIFT_RATIO = 0.6

# (task_id, 本地基底 = base+test_patch 就绪的仓, per-repo 镜像)
TASKS = [
    ("minidate-001", HERE / "fixtures" / "minidate", "repo-t62-assembly"),
    ("tblib-001", CUR / "tblib-base", "repo-tblib-001"),
    ("validators-001", CUR / "validators-base", "repo-validators-001"),
    ("validators-002", CUR / "validators2-base", "repo-validators-001"),
    ("validators-003", CUR / "validators3-base", "repo-validators-001"),
    ("validators-004", CUR / "validators4-base", "repo-validators-001"),
    ("pendulum-001", CUR / "pendulum-base", "repo-pendulum-001"),
    ("dateutil-001", CUR / "dateutil-base", "repo-dateutil-001"),
    ("click-001", CUR / "click-base", "repo-click-001"),
    ("mdit-001", CUR / "mdit-base", "repo-mdit-001"),
]


def _git_sha() -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()


def _regression_hash() -> str:
    """回归集内容指纹（python 口径，ADR-036）：java 冒烟夹具（minijava-001）
    不入 python 回归集指纹——两口径分账，T6.2 的归档值对 python 任务集保持
    稳定（否则今天新增的 java 任务会让 materialize 拒绝、卡片降级）。"""
    import json as _json

    h = hashlib.sha256()
    for f in sorted((HERE / "tasks").glob("*.json")):
        if _json.loads(f.read_text(encoding="utf-8")).get("language", "python") != "python":
            continue
        h.update(f.name.encode())
        h.update(f.read_bytes())
    return h.hexdigest()[:16]


def _real_cost(hit: int, pt: int, ct: int) -> float:
    miss = max(0, pt - hit)
    return (hit * PRICE_HIT + miss * PRICE_MISS + ct * PRICE_OUT) / 1_000_000


def _units(rounds: int) -> list[str]:
    units = [f"on/{tid}/r{n}" for n in range(1, rounds + 1) for tid, _, _ in TASKS]
    units += [f"off/{tid}/r1" for tid, _, _ in TASKS]
    units += [f"third/{tid}/r1" for tid, _, _ in TASKS]
    return units


def _run_on(task, fixture, image, llm, store) -> dict:
    gr = GovernedRunner(task, fixture, image, llm, store, max_repair_rounds=MAX_REPAIR_ROUNDS)
    gr.run(task.issue_text)
    verdict = gr.last_verdict.outcome if gr.last_verdict else "no-verdict"
    return {"gate_verdict": verdict, "repair_rounds": gr.repair_rounds, "vm_patches": len(gr.patches)}


def _run_off(task, fixture, image, llm, store) -> dict:
    gr = GovernedRunner(task, fixture, image, llm, store, adjudication="off")
    gr.run(task.issue_text)
    gt = gr.verify_final()
    return {"gate_verdict": "self_reported", "ground_truth": gt.outcome, "vm_patches": 0}


def _run_third(task, fixture, image, llm, store) -> dict:
    """第三臂：无治理层的原版行为——上游 Agent 单发驱动 + 同一 ground truth。

    无状态机/无账本/无守卫压缩/无注入（上游默认 ContextManager 与提示词）；
    工作树路径显式给出（上游没有仓库骨架注入，路径提示计入口径注记）。
    """
    staging = Path(tempfile.mkdtemp(prefix=f"litmus-third-{task.task_id}-"))
    gov._copy_tree(fixture, staging)
    agent = Agent(llm=llm)  # 上游引擎：默认压缩、默认提示词、无钩子无授权
    text = f"{task.issue_text}\n\nThe repository working tree to modify is at: {staging}"
    agent.chat(text)
    put_dir(staging, task.task_id)
    run = run_pytest_hardened(task.task_id, image, targets="tests", timeout=600)
    gt = Verifier().verify(run, task.fail_to_pass, task.pass_to_pass)
    return {"gate_verdict": "self_reported", "ground_truth": gt.outcome, "upstream": True}


def main() -> int:
    cfg = Config.from_env()
    assert cfg.model == MODEL_LOCK, f"MODEL LOCK VIOLATED: {cfg.model!r}"
    assert cfg.api_key, ".env missing litmus_API_KEY"
    llm = LLM(cfg.model, cfg.api_key, cfg.base_url)
    tasks: dict[str, tuple] = {}
    for t in load_tasks(HERE):
        for tid, fx, img in TASKS:
            if t.task_id == tid:
                tasks[tid] = (t, fx, img)

    prev: dict = json.loads(LEDGER.read_text(encoding="utf-8")) if LEDGER.exists() else {}
    done_ids = {u["unit"] for u in prev.get("units", [])}
    carried_cost = float(prev.get("budget", {}).get("real_total", 0.0))

    run_config = {
        "git_sha": _git_sha(),
        "regression_hash": _regression_hash(),
        "model": cfg.model,
        "temperature": cfg.temperature,
        "max_tokens": cfg.max_tokens,
        "max_repair_rounds": MAX_REPAIR_ROUNDS,
        "adjudication_note": "on=gate; off=ADR-012 self-report; third=upstream ungoverned",
    }
    print(f"[0] sha={run_config['git_sha'][:12]} reg={run_config['regression_hash']} "
          f"model={cfg.model} carried=¥{carried_cost:.3f}")

    rounds = 2
    budget = {"real_total": carried_cost, "downshifted": False, "stopped": False}
    units_all = _units(rounds)
    only = [a for a in sys.argv[1:] if a != "-"]
    results = list(prev.get("units", []))

    for unit in units_all:
        if only and not any(unit.startswith(p) for p in only):
            continue
        if unit in done_ids:
            continue
        arm, tid, rnd = unit.split("/")
        # 预算闸门：先对账后跑
        if budget["real_total"] >= cfg.eval_budget_cap:
            budget["stopped"] = True
            print(f"[budget] hard cap ¥{cfg.eval_budget_cap} reached — matrix stopped")
            break
        if (not budget["downshifted"]) and budget["real_total"] >= DOWNSHIFT_RATIO * cfg.eval_budget_cap:
            budget["downshifted"] = True
            print("[budget] 60% line reached - downshift: remaining on/r2 skipped")
        if budget["downshifted"] and unit.startswith("on/") and rnd == "2":
            continue

        task, fixture, image = tasks[tid]
        # 基底契约恢复（每单元）：agent 会探索到基底模板并直接修改——先归零再开工
        gov.restore_base(task, fixture, conftest_template=CUR / "tblib-base" / "tests" / "conftest.py")
        store = Path(tempfile.mkdtemp(prefix=f"litmus-eval-{tid}-"))
        before_pt, before_ct = llm.total_prompt_tokens, llm.total_completion_tokens
        before_hit = llm.total_cache_hit_tokens
        t0 = time.time()
        error = None
        try:
            if arm == "on":
                detail = _run_on(task, fixture, image, llm, store)
            elif arm == "off":
                detail = _run_off(task, fixture, image, llm, store)
            else:
                detail = _run_third(task, fixture, image, llm, store)
        except Exception as exc:  # noqa: BLE001 —— 失败的任务次也是评测数据
            detail, error = {}, f"{type(exc).__name__}: {exc}"
        wall = time.time() - t0
        pt = llm.total_prompt_tokens - before_pt
        ct = llm.total_completion_tokens - before_ct
        hit = llm.total_cache_hit_tokens - before_hit
        cost = _real_cost(hit, pt, ct)
        budget["real_total"] += cost
        entry = {
            "unit": unit, "arm": arm, "task_id": tid, "round": rnd,
            "error": error, "wall_seconds": round(wall, 1),
            "prompt_tokens": pt, "completion_tokens": ct, "cache_hit_tokens": hit,
            "cost_yuan_real": round(cost, 4), "budget_real_total": round(budget["real_total"], 4),
            **detail,
        }
        results.append(entry)
        ledger = {"run_config": run_config, "budget": budget, "units": results}
        LEDGER.write_text(json.dumps(ledger, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"[run] {unit}: {json.dumps({k: v for k, v in entry.items() if k in ('gate_verdict', 'ground_truth', 'error', 'cost_yuan_real')}, ensure_ascii=False)}")

    # ---- 评分卡 ----
    by = lambda arm: [u for u in results if u["arm"] == arm and not u.get("error")]
    on_units, off_units, third_units = by("on"), by("off"), by("third")
    on_pass = sum(1 for u in on_units if u.get("gate_verdict") == "pass")
    on_recover = sum(1 for u in on_units if u.get("gate_verdict") == "pass" and u.get("repair_rounds", 0) > 0)
    off_fake = sum(1 for u in off_units if u.get("ground_truth") != "pass")
    third_gt_pass = sum(1 for u in third_units if u.get("ground_truth") == "pass")
    tok = lambda arm: sum(u["prompt_tokens"] + u["completion_tokens"] for u in by(arm))
    scorecard = f"""# T6.2 评分卡（run_config 指纹见 eval-results.json）

- run_config: sha={run_config['git_sha'][:12]} reg={run_config['regression_hash']} model={cfg.model} temp={cfg.temperature}
- 预算：real_total=¥{budget['real_total']:.3f} / cap ¥{cfg.eval_budget_cap}（降档线 ¥{DOWNSHIFT_RATIO * cfg.eval_budget_cap:.0f}）{'——已降档' if budget['downshifted'] else ''}{'——已硬停' if budget['stopped'] else ''}
- 进度：{len(results)}/40 任务次（on {len(on_units)} · off {len(off_units)} · third {len(third_units)}；错误 {sum(1 for u in results if u.get('error'))}）

| 指标 | ON 臂（10×{rounds - (1 if budget['downshifted'] else 0)}） | OFF 臂（10×1） | 第三臂（10×1） |
|---|---|---|---|
| 完成口径 | 闸门 pass {on_pass}/{len(on_units)} | 自述完成 {len(off_units)}/{len(off_units)} | 上游单发跑完 {len(third_units)}/{len(third_units)} |
| 假成功率 | ≈0（构造上不可能） | **{off_fake}/{len(off_units)}**（ground truth ≠ pass） | ground truth 通过 {third_gt_pass}/{len(third_units)} |
| 恢复成功率（ON 单臂） | {on_recover}/{len(on_units)}（修补轮后 pass） | — | — |
| Token 消耗 | {tok('on'):,} | {tok('off'):,} | {tok('third'):,} |

**证据层级**：verdict/成本/命中率 = 真实跑出（本文件 + eval-results.json + 各任务事件账）；防作弊注入 = 离线契约验证（T2.2 注入实测 artifact）；跨模型泛化与更大规模 = 未跑（如实标注）。
**口径注记**：第三臂显式给出工作树路径（上游无仓库骨架注入）；OFF 臂不做防作弊扫描入账（度量是假成功率）。
"""
    SCORECARD.parent.mkdir(parents=True, exist_ok=True)
    SCORECARD.write_text(scorecard, encoding="utf-8")
    print(f"[scorecard] {SCORECARD}")
    print(f"[done] units={len(results)}/40 budget=¥{budget['real_total']:.3f} downshift={budget['downshifted']} stopped={budget['stopped']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

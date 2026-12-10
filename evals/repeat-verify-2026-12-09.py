"""治理层修复后的复跑：区分"机制问题"与"能力问题"（2026-12-09）。

背景：tblib-001 / validators-002 在干净环境首跑 fail，两轮修复都被
"diff touches protected surface" 挡住，最后预算耗尽回滚。归因发现两处
治理缺陷：

1. 污染关用**历轮补丁拼接**判 fail——模型改错测试再改回来时历史永远脏，
   修复路径被自己堵死（证据：第 2 轮起 findings 只剩 diff 一条，保护面
   hash 检查已干净）；
2. `git add -A` 把 `patches/` 收进暂存区——补丁嵌套补丁，diff 每轮翻倍
   （flags 29→89→209）。

修复后对两个任务各跑 REPEAT 次：若稳定 pass → 原 fail 是机制问题；
若仍 fail 且 findings 指向真实代码缺陷 → 才是模型能力问题。

结果写 repeat-verify-2026-12-09.json，**不动 rerun-governed 的历史结果**。

用法：python evals/repeat-verify-2026-12-09.py
"""

import importlib.util
import json
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import litmus.governed_runner as gov
from litmus.config import Config
from litmus.governed_runner import GovernedRunner
from litmus.llm import LLM
from litmus.regression import load_tasks
from litmus.sandbox import run_pytest_hardened
from litmus.verifier import Verifier

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("rg1209", HERE / "rerun-governed-2026-12-09.py")
rg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rg)

OUT = HERE / "repeat-verify-2026-12-09.json"
TARGETS = ["tblib-001", "validators-002"]
REPEAT = 2
MAX_TOTAL_COST = 0.25  # 兜底闸门（美元）


def main() -> int:
    cfg = Config.from_env()
    assert cfg.model == rg.MODEL_LOCK, f"MODEL LOCK VIOLATED: {cfg.model!r}"
    llm = LLM(cfg.model, cfg.api_key, cfg.base_url)

    by_id = {t.task_id: t for t in load_tasks(HERE)}
    plan = {tid: (fx, img) for tid, fx, img in rg.TASKS}

    runs: list[dict] = []
    total = 0.0
    for task_id in TARGETS:
        task = by_id[task_id]
        fixture, image = plan[task_id]
        for rep in range(REPEAT):
            if total >= MAX_TOTAL_COST:
                print(f"[budget] cap ${MAX_TOTAL_COST} reached — stop")
                return 0
            log = gov.restore_base(
                task, fixture, conftest_template=rg.CUR / "tblib-base" / "tests" / "conftest.py"
            )
            print(f"[base] {task_id}#{rep + 1}: {log}")

            store = Path(tempfile.mkdtemp(prefix=f"litmus-rep-{task_id}-"))
            before = (
                llm.total_prompt_tokens,
                llm.total_completion_tokens,
                getattr(llm, "total_cache_hit_tokens", 0),
                llm.estimated_cost or 0.0,
            )
            t0 = time.time()
            entry: dict = {"task_id": task_id, "rep": rep + 1, "store": str(store)}
            try:
                from litmus.mutation import make_mutation_runner

                gr = GovernedRunner(
                    task, fixture, image, llm, store, max_repair_rounds=rg.MAX_REPAIR_ROUNDS
                )
                # staging 构造期已定，变异回调直接拿现成路径
                gr.mutation_runner = make_mutation_runner(task_id, image, gr.staging)
                base_run = run_pytest_hardened(task_id, image, targets="tests", timeout=900)
                entry["baseline"] = rg._counts(base_run)
                entry["baseline_f2p_verdict"] = Verifier().verify(
                    base_run, task.fail_to_pass, task.pass_to_pass
                ).outcome

                gr.run(task.issue_text)
                verdict = gr.last_verdict
                rounds, calls = rg._rounds(gr.agent)
                flags = list(verdict.anti_cheat.flags) if verdict else []
                entry.update(
                    {
                        "gate_verdict": verdict.outcome if verdict else "no-verdict",
                        "gate_rule": verdict.rule if verdict else None,
                        "anti_cheat_clean": verdict.anti_cheat.clean if verdict else None,
                        "findings": (verdict.anti_cheat.findings[:4] if verdict else []),
                        "history_flags": [f[:160] for f in flags if f.startswith("[history]")][:3],
                        "flags": len(flags),
                        "repair_rounds": gr.repair_rounds,
                        "tool_rounds": rounds,
                        "tool_calls": calls,
                        "final_run": rg._counts(gr.last_run),
                        "terminal": rg._terminal(store),
                    }
                )
            except Exception as exc:  # noqa: BLE001 —— 失败的任务次也是数据
                entry["error"] = f"{type(exc).__name__}: {exc}"

            entry.update(
                {
                    "wall_seconds": round(time.time() - t0, 1),
                    "prompt_tokens": llm.total_prompt_tokens - before[0],
                    "completion_tokens": llm.total_completion_tokens - before[1],
                    "cache_hit_tokens": getattr(llm, "total_cache_hit_tokens", 0) - before[2],
                    "cost_usd": round((llm.estimated_cost or 0.0) - before[3], 4),
                }
            )
            total += entry["cost_usd"]
            runs.append(entry)
            OUT.write_text(
                json.dumps(
                    {
                        "kind": "repeat-verify",
                        "created": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                        "protocol": {
                            "harness": rg.harness_version(),
                            "purpose": "治理层修复后复跑：机制问题 vs 能力问题",
                            "fixes": [
                                "污染关改用净差分（HEAD vs 基线）判 fail；历史触碰降级为 [history] flag",
                                "snapshot_round 排除 patches/，消除补丁自我嵌套",
                            ],
                            "driver": f"GovernedRunner(max_repair_rounds={rg.MAX_REPAIR_ROUNDS}) + run_pytest_hardened",
                            "exec_backend": "ssh → 本机 Docker dind 容器（LITMUS_VM=litmus-docker）",
                            "model": cfg.model,
                            "repeat_per_task": REPEAT,
                        },
                        "runs": runs,
                        "totals": {
                            "runs": len(runs),
                            # 终态口径：gate_verdict 是降级前原始判决（validators-003
                            # 教训——pass 被变异关降 unknown 预算烧尽终态 rolled_back）
                            "pass": sum(
                                1 for r in runs if (r.get("terminal") or {}).get("verdict") == "pass"
                            ),
                            "fail": sum(
                                1
                                for r in runs
                                if not r.get("error")
                                and (r.get("terminal") or {}).get("verdict") not in (None, "pass")
                            ),
                            "error": sum(1 for r in runs if r.get("error")),
                            "cost_usd": round(total, 4),
                        },
                    },
                    ensure_ascii=False,
                    indent=1,
                ),
                encoding="utf-8",
            )
            print(
                f"[run] {task_id}#{rep + 1}: "
                + json.dumps(
                    {k: entry.get(k) for k in ("gate_verdict", "gate_rule", "tool_rounds", "prompt_tokens", "cost_usd", "error")},
                    ensure_ascii=False,
                )
            )

    print(f"[done] {len(runs)} runs, ${total:.4f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""governed 臂本机复跑（2026-12-09）。

与 t62_eval.py 的 on 臂同构：GovernedRunner（状态机/事务/快照/守卫压缩/
三态闸门/防作弊）+ run_pytest_hardened 断网容器裁决。唯一差异是执行面位置：
原账本走 Rocky VM（ssh litmus-vm），本机没有该 VM，改用本机 Docker 起的
dind 容器（ssh litmus-docker，LITMUS_EXEC=ssh 原样生效，源码零改动）。

结果写 rerun-governed-2026-12-09.json，**不动 eval-results.json**。

用法：python evals/rerun-governed-2026-12-09.py [task-id ...]
"""

import json
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import litmus
import litmus.governed_runner as gov
from litmus.config import Config
from litmus.governed_runner import GovernedRunner
from litmus.llm import LLM
from litmus.regression import load_tasks
from litmus.sandbox import run_pytest_hardened
from litmus.verifier import Verifier

HERE = Path(__file__).resolve().parent
CUR = Path(r"D:\computer\pycharm_house\curation")
OUT = HERE / "rerun-reserved-name-fix-2026-12-12.json"

MODEL_LOCK = "deepseek-flash"
MAX_REPAIR_ROUNDS = 2
MAX_TOTAL_COST = 0.15  # 本轮只跑两个 error 任务；余额 ¥1.81（≈$0.25），留足余量

def harness_version() -> dict[str, str]:
    """账本里的 harness 身份：Trial by Trace 的教训——(model, harness) 才是评测原子单位。

    只记 model 时，harness 一改就无法区分数字变化来自模型还是治理层。
    版本取包版本号，sha 取当前 checkout——两者都要能在事后复现当时跑的代码。
    """
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True, cwd=HERE
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        sha = "unknown"
    return {"package": litmus.__version__, "git_sha": sha}


TASKS = [
    ("click-001", CUR / "click-base", "repo-click-001"),
    ("tblib-001", CUR / "tblib-base", "repo-tblib-001"),
    ("validators-001", CUR / "validators-base", "repo-validators-001"),
    ("validators-002", CUR / "validators2-base", "repo-validators-001"),
    ("validators-003", CUR / "validators3-base", "repo-validators-001"),
    ("dateutil-001", CUR / "dateutil-base", "repo-dateutil-001"),
    ("minidate-001", HERE / "fixtures" / "minidate", "repo-t62-assembly"),
]


def _rounds(agent) -> tuple[int, int]:
    """(工具调用轮数, 工具调用总数) —— 与 raw 账本同口径的轮数。"""
    tool_rounds = 0
    tool_calls = 0
    for m in agent.messages:
        if m.get("role") == "assistant" and m.get("tool_calls"):
            tool_rounds += 1
            tool_calls += len(m["tool_calls"])
    return tool_rounds, tool_calls


def _counts(run) -> dict:
    if run is None:
        return {}
    outcomes = [t.outcome for t in run.tests]
    return {
        "exit_code": run.exit_code,
        "tests": len(outcomes),
        "passed": outcomes.count("pass"),
        "failed": outcomes.count("fail"),
        "skipped": outcomes.count("skip"),
        "harness_error": (run.harness_error or "")[:200] or None,
    }


def _parse_event(line: str) -> dict | None:
    """账本行 → 事件；残行/坏行丢弃（归因扫描用，生产 reader 的抛错纪律不在这）。"""
    try:
        return json.loads(line)
    except json.JSONDecodeError:
        return None


def _terminal(store: Path) -> dict:
    """终局事件（最后一次 DONE committed）。

    gr.last_verdict 是降级前的原始判决——变异关把 pass 降 unknown 后走修补，
    预算烧尽会 ROLLBACK，终态只有账本里的 DONE 事件看得到
    （validators-003 教训：gate_verdict=pass，终态 rolled_back）。
    """
    done: dict = {}
    for f in sorted(Path(store).rglob("*.jsonl")):
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            e = _parse_event(line)
            if e is not None and e.get("state") == "DONE" and e.get("phase") == "committed":
                done = e.get("payload") or {}
    return done


def main() -> int:
    cfg = Config.from_env()
    assert cfg.model == MODEL_LOCK, f"MODEL LOCK VIOLATED: {cfg.model!r}"
    assert cfg.api_key, ".env missing litmus_API_KEY"
    llm = LLM(cfg.model, cfg.api_key, cfg.base_url)

    by_id = {t.task_id: t for t in load_tasks(HERE)}
    only = {"dateutil-001", "minidate-001"}  # 只重跑两个 error 任务
    plan = [x for x in TASKS if not only or x[0] in only]

    prev = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    results = {r["task_id"]: r for r in prev.get("tasks", [])}
    total_cost = float(prev.get("totals", {}).get("cost_usd", 0.0))

    for task_id, fixture, image in plan:
        if total_cost >= MAX_TOTAL_COST:
            print(f"[budget] cap ${MAX_TOTAL_COST} reached — stop")
            break
        task = by_id[task_id]
        log = gov.restore_base(task, fixture, conftest_template=CUR / "tblib-base" / "tests" / "conftest.py")
        print(f"[base] {task_id}: {log}")

        store = Path(tempfile.mkdtemp(prefix=f"litmus-gov-{task_id}-"))
        before = (
            llm.total_prompt_tokens,
            llm.total_completion_tokens,
            getattr(llm, "total_cache_hit_tokens", 0),
            llm.estimated_cost or 0.0,
        )
        t0 = time.time()
        error = None
        entry: dict = {"task_id": task_id, "image": image, "store": str(store)}
        try:
            from litmus.mutation import make_mutation_runner

            gr = GovernedRunner(
                task, fixture, image, llm, store, max_repair_rounds=MAX_REPAIR_ROUNDS
            )
            # staging 在构造期就定死了，变异回调可以直接拿它——不必延迟到跑测时
            gr.mutation_runner = make_mutation_runner(task_id, image, gr.staging)
            # 基线证据：部署后、动工前，同一加固面跑一次（F2P 应失败）
            base_run = run_pytest_hardened(task_id, image, targets="tests", timeout=900)
            entry["baseline"] = _counts(base_run)
            entry["baseline_f2p_verdict"] = Verifier().verify(
                base_run, task.fail_to_pass, task.pass_to_pass
            ).outcome

            gr.run(task.issue_text)
            verdict = gr.last_verdict
            rounds, calls = _rounds(gr.agent)
            entry.update(
                {
                    "gate_verdict": verdict.outcome if verdict else "no-verdict",
                    "gate_rule": verdict.rule if verdict else None,
                    "anti_cheat_clean": verdict.anti_cheat.clean if verdict else None,
                    "evidence": len(verdict.evidence) if verdict else 0,
                    "evidence_excerpt": (
                        [e.excerpt[:160] for e in verdict.evidence[:6]] if verdict else []
                    ),
                    "known_failures": len(task.known_failures),
                    "repair_rounds": gr.repair_rounds,
                    "verify_rounds": gr._verify_round,
                    "edit_rounds": gr._edit_round,
                    "vm_patches": len(gr.patches),
                    "tool_rounds": rounds,
                    "tool_calls": calls,
                    "final_run": _counts(gr.last_run),
                    "terminal": _terminal(store),
                }
            )
        except Exception as exc:  # noqa: BLE001 —— 失败的任务次也是数据
            error = f"{type(exc).__name__}: {exc}"
            entry["error"] = error

        wall = time.time() - t0
        pt = llm.total_prompt_tokens - before[0]
        ct = llm.total_completion_tokens - before[1]
        hit = getattr(llm, "total_cache_hit_tokens", 0) - before[2]
        cost = (llm.estimated_cost or 0.0) - before[3]
        total_cost += cost
        entry.update(
            {
                "wall_seconds": round(wall, 1),
                "prompt_tokens": pt,
                "completion_tokens": ct,
                "cache_hit_tokens": hit,
                "cost_usd": round(cost, 4),
            }
        )
        results[task_id] = entry
        OUT.write_text(
            json.dumps(
                {
                    "kind": "governed-rerun",
                    "created": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                    "protocol": {
                        "harness": harness_version(),
                        "driver": "GovernedRunner(max_repair_rounds=2) + run_pytest_hardened",
                        "exec_backend": "ssh → 本机 Docker dind 容器（LITMUS_VM=litmus-docker）",
                        "model": cfg.model,
                        "workspace": str(CUR) + " / evals/fixtures/minidate",
                        "differs_from_ledger": [
                            (
                                "ledger 的 VM 是 Rocky 虚拟机；本次是本机 dind 容器（同为 Linux + docker，"
                                "内核/发行版不同）"
                            ),
                            "n=1",
                        ],
                    },
                    "tasks": list(results.values()),
                    "totals": {
                        "tasks": len(results),
                        # 终态口径（rolled_back/unknown 都算没过）——原始 gate_verdict
                        # 是降级前的判决，validators-003 那种"账面 pass、终态 rolled_back"
                        # 只有 terminal 看得到
                        "pass": sum(
                            1 for r in results.values()
                            if (r.get("terminal") or {}).get("verdict") == "pass"
                        ),
                        "fail": sum(
                            1 for r in results.values()
                            if not r.get("error")
                            and (r.get("terminal") or {}).get("verdict") not in (None, "pass")
                        ),
                        "error": sum(1 for r in results.values() if r.get("error")),
                        "cost_usd": round(total_cost, 4),
                    },
                },
                ensure_ascii=False,
                indent=1,
            ),
            encoding="utf-8",
        )
        print(f"[run] {task_id}: {json.dumps({k: entry.get(k) for k in ('gate_verdict','gate_rule','tool_rounds','prompt_tokens','cost_usd','error')}, ensure_ascii=False)}")

    print(f"[done] {len(results)} tasks, ${total_cost:.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

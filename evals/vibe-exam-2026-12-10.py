"""vibe coding 出卷首验（2026-12-10）：ExamOracle + 三道验收 + 三态裁决端到端。

场景：vibe-slug-001 只有需求文本（spec），没有测试标尺——agent 实现
slugify 后，ExamOracle 从需求文本现场造考卷（骨架红/实现绿/变异死三道
验收，不过带反馈重出 ≤3 次），过关的考卷注入 fail_to_pass 进原有三态
流水线（VERIFY/REPAIR/ROLLBACK 全复用），pass 还要过 finish-gate 变异关。

观察点：
1. 出卷要几次尝试、每道验收的通过情况（exam 事件明细）；
2. 考卷能不能拦住 agent 的真 bug（考卷红 → 修补轮）；
3. (model, harness) 口径记账 + terminal 终态（gate_verdict 是降级前
   原始判决——validators-003 教训）。

成本：出卷 1~3 次调用 + agent 轮次；三道验收/跑测/变异全走容器不花 API。
结果写 vibe-exam-2026-12-10.json。

用法：python evals/vibe-exam-2026-12-10.py
"""

import importlib.util
import json
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from litmus.config import Config
from litmus.exam import ExamOracle
from litmus.governed_runner import GovernedRunner
from litmus.llm import LLM
from litmus.mutation import make_mutation_runner
from litmus.regression import load_tasks

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("rg1209", HERE / "rerun-governed-2026-12-09.py")
rg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rg)

OUT = HERE / "vibe-exam-2026-12-10.json"
TARGETS = ["vibe-slug-001"]
REPEAT = 2
MAX_TOTAL_COST = 0.45  # 兜底闸门（美元），设在余额之下
FIXTURE = HERE / "fixtures" / "vibe-slug"
IMAGE = "repo-t62-assembly"  # 与 minidate 复跑同镜像（python + pytest 同构）


def _exam_summary(store: Path) -> list[dict]:
    """从账本抽出 exam 事件明细（出卷尝试的三道验收账）。"""
    out = []
    for f in sorted(Path(store).rglob("*.jsonl")):
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            e = rg._parse_event(line)
            if e is not None and e.get("action") == "exam":
                out.append(e.get("payload") or {})
    return out


def main() -> int:
    cfg = Config.from_env()
    assert cfg.model == rg.MODEL_LOCK, f"MODEL LOCK VIOLATED: {cfg.model!r}"
    assert cfg.api_key, ".env missing litmus_API_KEY"
    llm = LLM(cfg.model, cfg.api_key, cfg.base_url)

    by_id = {t.task_id: t for t in load_tasks(HERE)}
    runs: list[dict] = []
    total = 0.0
    for task_id in TARGETS:
        base_task = by_id[task_id]
        for rep in range(REPEAT):
            if total >= MAX_TOTAL_COST:
                print(f"[budget] cap ${MAX_TOTAL_COST} reached — stop")
                return 0
            # 每个任务次一份独立 task 快照：task 是注册表里的共用对象，
            # 上一轮的出卷结果若留在它身上，本轮就会跳过出卷缝、拿上一轮
            # 的用例名当标尺（pytest usage error 4 → unknown → 白烧预算）
            task = base_task.model_copy(deep=True)
            store = Path(tempfile.mkdtemp(prefix=f"litmus-vibe-{task_id}-"))
            before = (
                llm.total_prompt_tokens,
                llm.total_completion_tokens,
                getattr(llm, "total_cache_hit_tokens", 0),
                llm.estimated_cost or 0.0,
            )
            t0 = time.time()
            entry: dict = {"task_id": task_id, "rep": rep + 1, "store": str(store)}
            try:
                # 出卷器：真实 VM 执行缝（exam 模块直用 sandbox 真件，不打桩）。
                # staging 由 GovernedRunner 创建，构造期还没有——先占位，run 前回填
                oracle = ExamOracle(
                    llm, task_id, IMAGE, FIXTURE, Path("."),
                    spec=task.issue_text, max_attempts=3, timeout=900,
                )
                gr = GovernedRunner(
                    task, FIXTURE, IMAGE, llm, store, max_repair_rounds=rg.MAX_REPAIR_ROUNDS,
                    exam=oracle,
                )
                oracle.staging = gr.staging
                # 考卷回填变异关：runner 出卷成功后把考卷写进 exam_box，
                # mutation_runner 每次跑测都带上（可变 dict 引用）
                exam_box: dict[str, str] = {}
                gr.on_exam_ready = lambda text, box=exam_box: box.__setitem__("tests/test_exam.py", text)  # 默认参绑定防 B023
                gr.mutation_runner = make_mutation_runner(
                    task_id, IMAGE, gr.staging, targets="tests", timeout=900, exam_files=exam_box,
                )

                gr.run(task.issue_text)
                verdict = gr.last_verdict
                rounds, calls = rg._rounds(gr.agent)
                entry.update(
                    {
                        "gate_verdict": verdict.outcome if verdict else "no-verdict",
                        "gate_rule": verdict.rule if verdict else None,
                        "fail_to_pass_after": gr.active_f2p,
                        "tool_rounds": rounds,
                        "tool_calls": calls,
                        "final_run": rg._counts(gr.last_run),
                        "terminal": rg._terminal(store),
                        "exam": _exam_summary(store),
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
                        "kind": "vibe-exam",
                        "created": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                        "protocol": {
                            "harness": rg.harness_version(),
                            "purpose": "vibe coding 出卷首验：ExamOracle 三道验收 + 三态流水线端到端",
                            "driver": "GovernedRunner(exam=ExamOracle) + make_mutation_runner(exam_files)",
                            "exec_backend": "ssh → 本机 Docker dind 容器（LITMUS_VM=litmus-docker）",
                            "model": cfg.model,
                            "repeat_per_task": REPEAT,
                            "image": IMAGE,
                        },
                        "runs": runs,
                        "totals": {
                            "runs": len(runs),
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

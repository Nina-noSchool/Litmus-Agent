"""T5.3 复测收口：把候选分数写回 eval.json，并正式跑双闸门判定。

输入 evals/t53-retest-results.jsonl —— 复测驱动每完成一个任务就追加一行
JSON（含 candidate / task_id / gate_verdict）。

输出：
- 各候选 eval.json 的 scores 写回；
- evals/t53-gate-results.json —— 双闸门正式结论落盘，避免只留在 stdout
  （2026-11-06 上午的教训：非交互 stdout 缓冲随进程被杀全丢）。

分数口径：gate_verdict == "pass" → 1.0，其余（fail / unknown / no-verdict /
异常）→ 0.0。只写 scores，不做 promote（转正需人工拍板，ADR-021）。

候选 2 的原始复测账本未落盘，用交班文档转述的「3 任务全 fail」代入，
输出明确标为推定、未复验，绝不冒充实测。

用法：.venv\\Scripts\\python.exe -X utf8 evals/t53_finalize.py
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path

from litmus.strategy import two_gate

ROOT = Path("evals/strategies")
SRC = Path("evals/t53-retest-results.jsonl")
OUT = Path("evals/t53-gate-results.json")
CANDIDATES = (
    "strategy-v2-verify-first",
    "strategy-v2-single-hypothesis",
    "strategy-v2-differential-debugging",
)
ASSUMED = "交班文档转述：3 任务全 fail（原始账本缺失，未复验）"
TASKS = ("tblib-001", "dateutil-001", "click-001")


def main() -> int:
    rows = [
        json.loads(line)
        for line in SRC.read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("{")
    ]
    v1 = json.loads((ROOT / "strategy-v1" / "eval.json").read_text(encoding="utf-8"))
    old = v1["scores"]
    print(f"v1 baseline: {len(old)} tasks, avg={sum(old.values()) / len(old):.3f}")
    print(f"input rows: {len(rows)}")

    by_cand: dict[str, list[dict]] = {}
    for row in rows:
        by_cand.setdefault(row["candidate"], []).append(row)

    results_doc = {
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "baseline": {"source": "strategy-v1/eval.json", "scores": old},
        "compare_domain": "two_gate 的交集比对域（v1 与 v2 都跑过的任务）",
        "score_rule": "gate_verdict == pass → 1.0，其余 → 0.0",
        "candidates": [],
    }

    for cand in CANDIDATES:
        measured = by_cand.get(cand, [])
        if measured:
            scores = {
                r["task_id"]: (1.0 if r.get("gate_verdict") == "pass" else 0.0)
                for r in measured
            }
            source = "实测（本次复测）"
        else:
            scores = {t: 0.0 for t in TASKS}
            source = f"推定（{ASSUMED}）"

        path = ROOT / cand / "eval.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        doc["scores"] = scores
        doc["scores_source"] = source
        path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        gate = two_gate(old, scores)
        common = sorted(set(old) & set(scores))
        avg = sum(scores[t] for t in common) / len(common) if common else 0.0
        old_avg = sum(old[t] for t in common) / len(common) if common else 0.0
        verdicts = {t: ("pass" if scores[t] == 1.0 else "fail") for t in sorted(scores)}
        results_doc["candidates"].append({
            "candidate": cand,
            "source": source,
            "scores": scores,
            "comparable_tasks": common,
            "new_avg": avg,
            "old_avg": old_avg,
            "two_gate": {"passed": gate.passed, "reasons": list(gate.reasons)},
        })
        print(f"\n=== {cand} ===")
        print(f"source   : {source}")
        print(f"scores   : {verdicts}")
        print(f"comparable={len(common)} new_avg={avg:.3f} old_avg={old_avg:.3f}")
        print(f"two_gate : passed={gate.passed}")
        for reason in gate.reasons:
            print(f"           - {reason}")

    OUT.write_text(
        json.dumps(results_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"\n[written] {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

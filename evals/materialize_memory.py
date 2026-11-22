"""ADR-031：T6.2 账本 → ADR-024 记忆库物化（确定性，零 token）。

口径（预检 2026-11-15 拍板）：
- **tree_hash 锚 = 回归集内容哈希**——T6.2 的 per-unit 世界树已随临时
  store_dir 销毁，回归集指纹是可得的最强代理（粒度退化入档）；
- **repo_fp = repo_url 家族指纹**（同上游仓共享坑位经验；validators
  四胞胎互通——基线粒度放宽入档）；
- **混合指纹如实标注**：T6.2 账本 36 旧 sha + 4 新 sha，不冒充同一次运行。

预检断言：当前 tasks/*.json 复算哈希 ≠ 账本 run_config.regression_hash
→ 拒绝物化（防夹具漂移导致口径错位）。

用法：`python evals/materialize_memory.py`（幂等：重建 = 清空 incidents/modes
重写；add_incident 幂等键防重复）。
"""

import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from litmus.memory import GateIncident, MemoryStore

HERE = Path(__file__).resolve().parent
LEDGER = HERE / "eval-results.json"
TASKS = HERE / "tasks"
MEMORY_DIR = HERE / "memory"
EXPECTED_REG = "164fc0024f0e4c29"  # T6.2 账本归档值——复算不符即拒绝物化


def _reg_hash(tasks_dir: Path) -> str:
    """与 t62_eval._regression_hash 同算法（python 口径，ADR-036）：排序后的
    python 任务 JSON 名+字节流——java 冒烟夹具不入指纹，T6.2 归档值保持稳定。"""
    h = hashlib.sha256()
    for f in sorted(Path(tasks_dir).glob("*.json")):
        if json.loads(f.read_text(encoding="utf-8")).get("language", "python") != "python":
            continue
        h.update(f.name.encode())
        h.update(f.read_bytes())
    return h.hexdigest()[:16]


def _family_fp(repo_url: str) -> str:
    """口径②：repo_fp = repo_url 家族指纹（同上游仓共享坑位经验）。"""
    return hashlib.sha256(str(repo_url).encode("utf-8")).hexdigest()[:16]


def _unit_verdict(unit: dict) -> str | None:
    """ON 臂取闸门判定（闸门即 GT）；OFF/第三臂取 ground_truth（source=eval）。"""
    if unit.get("arm") == "on":
        v = unit.get("gate_verdict")
        return v if v in ("pass", "fail", "unknown") else None
    return unit.get("ground_truth")


def materialize(ledger_path: Path, tasks_dir: Path, memory_dir: Path) -> dict:
    """确定性物化：清空重写。返回摘要 dict（供测试与打印）。"""
    ledger = json.loads(Path(ledger_path).read_text(encoding="utf-8"))
    reg = _reg_hash(tasks_dir)
    archived = str(ledger.get("run_config", {}).get("regression_hash", ""))
    if reg != archived:
        print(
            f"[abort] regression hash drifted: tasks={reg} ledger={archived} — "
            "fixture set changed since T6.2; refusing to materialize (ADR-031①)"
        )
        sys.exit(2)

    repo_fp_of = {}
    for f in sorted(Path(tasks_dir).glob("*.json")):
        t = json.loads(f.read_text(encoding="utf-8"))
        repo_fp_of[t["task_id"]] = _family_fp(t.get("repo_url", t["task_id"]))

    store = MemoryStore(Path(memory_dir))
    for name in ("incidents.jsonl", "modes.jsonl"):
        p = Path(memory_dir) / name
        if p.exists():
            p.unlink()  # 确定性重建

    n_inc, n_skip = 0, 0
    for u in ledger.get("units", []):
        v = _unit_verdict(u)
        if v is None:
            n_skip += 1
            continue
        inc = GateIncident(
            repo_fp=repo_fp_of.get(u["task_id"], u["task_id"]),
            env_fp=f"eval-{reg}",
            task_id=u["task_id"],
            verdict=v,
            source="eval",
            arm=u.get("arm", ""),
            round=u.get("round", "r1"),
            rule="gate",
            flags=[],
            evidence=[],
            tree_hash=reg,  # 口径①：回归集指纹作为世界锚（粒度退化入档）
        )
        store.add_incident(inc)
        n_inc += 1

    records = store.consolidate()
    per_repo: dict[str, int] = {}
    for r in records:
        per_repo[r.repo_fp] = per_repo.get(r.repo_fp, 0) + r.count

    return {
        "reg": reg,
        "units": len(ledger.get("units", [])),
        "incidents": n_inc,
        "skipped": n_skip,
        "modes": len(records),
        "per_repo": per_repo,
        "mixed_era_note": "T6.2 ledger spans two sha periods (36 old + 4 cdcca01) — "
        "cards mark this as mixed-era history (ADR-031③)",
    }


def main() -> int:
    summary = materialize(LEDGER, TASKS, MEMORY_DIR)
    print(f"[materialize] reg={summary['reg']} incidents={summary['incidents']} "
          f"modes={summary['modes']} skipped={summary['skipped']}")
    for fp, n in sorted(summary["per_repo"].items(), key=lambda kv: -kv[1]):
        print(f"  {fp[:12]}: {n} incidents")
    store = MemoryStore(MEMORY_DIR)
    fps = sorted({i.repo_fp for i in store.incidents()})
    for fp in fps:
        card = store.card_for(fp, current_tree=summary["reg"])
        print(f"--- card {fp[:12]} ---\n{card}\n")
    print(f"[note] {summary['mixed_era_note']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

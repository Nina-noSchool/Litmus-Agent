import json, sys
from pathlib import Path
import litmus.governed_runner as gov
from litmus.regression import load_tasks
from litmus.sandbox import put_dir, run_pytest_hardened

HERE = Path("evals").resolve()
CUR = Path(r"D:/computer/pycharm_house/curation")
TASKS = [
    ("click-001", CUR/"click-base", "repo-click-001"),
    ("tblib-001", CUR/"tblib-base", "repo-tblib-001"),
    ("validators-001", CUR/"validators-base", "repo-validators-001"),
    ("validators-002", CUR/"validators2-base", "repo-validators-001"),
    ("validators-003", CUR/"validators3-base", "repo-validators-001"),
    ("dateutil-001", CUR/"dateutil-base", "repo-dateutil-001"),
    ("minidate-001", HERE/"fixtures"/"minidate", "repo-t62-assembly"),
]
by = {t.task_id: t for t in load_tasks(HERE)}
out = {}
for tid, fx, img in TASKS:
    if len(sys.argv) > 1 and tid not in sys.argv[1:]:
        continue
    task = by[tid]
    gov.restore_base(task, fx, conftest_template=CUR/"tblib-base"/"tests"/"conftest.py")
    put_dir(fx, tid)
    r = run_pytest_hardened(tid, img, targets="tests", timeout=1200)
    targets = set(task.fail_to_pass) | set(task.pass_to_pass)
    fails = [t.name for t in r.tests if t.outcome == "fail"]
    untracked = [n for n in fails if n not in targets]
    f2p_fail = [n for n in fails if n in set(task.fail_to_pass)]
    p2p_fail = [n for n in fails if n in set(task.pass_to_pass)]
    out[tid] = {"exit": r.exit_code, "tests": len(r.tests), "fail": len(fails),
                "f2p_fail": f2p_fail, "p2p_fail": p2p_fail, "untracked": untracked,
                "harness": (r.harness_error or "")[:120]}
    print(tid, json.dumps(out[tid], ensure_ascii=False)[:400], flush=True)
Path("evals/baseline-audit-2026-12-09.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

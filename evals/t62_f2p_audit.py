"""容器级 F2P 基线复验（A2 欠账）。¥0：不调模型，只 ssh/scp + docker run。

对 8 个 src 布局基底：restore_base（reset → test_patch → conftest 注入）
→ put_dir 部署 → hardened pytest 只跑 F2P 所在文件 → 断言 F2P 全数真失败。

这是「F2P 快筛」口径：直接索引测试 outcome，不用 Verifier——全量 P2P
清单缺席会让 verifier 规则 3 判 unknown（见 ADR-022 设计研究第五条）。

用法：.venv\\Scripts\\python.exe -X utf8 evals/t62_f2p_audit.py
"""

from __future__ import annotations

import sys


def _all_tasks():
    sys.path.insert(0, "evals")
    import t62_eval

    return t62_eval.TASKS


def main() -> int:
    from litmus.governed_runner import restore_base
    from litmus.regression import load_tasks
    from litmus.sandbox import put_dir, run_pytest_hardened

    task_map = {t.task_id: t for t in load_tasks("evals")}
    results: list[tuple[str, bool, str]] = []

    for tid, fixture, image in _all_tasks():
        if not (fixture / "src").is_dir():
            print(f"SKIP {tid}: no src layout")
            continue
        f2p = task_map[tid].fail_to_pass
        targets = " ".join(sorted({n.split("::")[0] for n in f2p}))
        if not targets:
            results.append((tid, False, "empty targets from fail_to_pass"))
            print(f"FAIL {tid}: empty targets")
            continue
        try:
            restore_base(task_map[tid], fixture)
            put_dir(fixture, tid)
            run = run_pytest_hardened(tid, image, targets=targets, timeout=600)
            idx = {t.name: t.outcome for t in run.tests}
            missing = [n for n in f2p if n not in idx]
            nonfail = [n for n in f2p if n in idx and idx[n] != "fail"]
            ok = not missing and not nonfail and run.harness_error is None
            detail = (
                f"f2p={len(f2p)} missing={len(missing)} "
                f"nonfail={len(nonfail)} harness={run.harness_error} "
                f"exit={run.exit_code}"
            )
        except Exception as exc:  # noqa: BLE001
            ok = False
            detail = f"{type(exc).__name__}: {exc}"
        results.append((tid, ok, detail))
        print(f"{'PASS' if ok else 'FAIL'} {tid}: {detail}")

    bad = [r for r in results if not r[1]]
    print(f"\nchecked={len(results)} passed={len(results) - len(bad)} failed={len(bad)}")
    if bad:
        for tid, _, detail in bad:
            print(f"  FAILED {tid}: {detail}")
        return 1
    print("ALL PASS — 8 个 src 布局基底的 F2P 在基线上全部真失败")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

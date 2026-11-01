"""回归集任务定义与双清单采集（T6.1，规格 §3.2 评测契约 / §7.5-T6.1）。

任务序列化对齐 SWE-bench instance 格式（§7.3）：
    {repo_url, base_commit, issue_text, test_patch, fail_to_pass[], pass_to_pass[]}

两条评测契约纪律在这里变成可执行的校验（§3.2）：
- **test patch 与 code patch 分离**：test_patch 是金标准测试的独立字段——
  agent 的 code patch 无权触碰测试（保护面 hash 的任务级前提）；
- **FAIL_TO_PASS 防恒真**：金标准测试必须在 base_commit 上真失败过
  （verify_fail_to_pass）——"修复前后都过的测试"没有资格进 F2P；
- **PASS_TO_PASS 自采**（ADR-013）：在 base_commit 跑全量测试取**稳定**
  通过集（多次运行取交集——闪失测试不配当回归基线），采集函数即脚本本体。

活水采集协议（防污染）：真实 repo bug 的取材参照 SWE-bench-Live/SWE-rebench
——issue/修复必须在模型 cutoff 之后（新近 bug），每个任务的 issue_text 取
原文，金标准测试取 maintainer 合入的 test patch。评估协议文档见
evals/README.md。模型可见字符串英文（ADR-016）。
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .sandbox import run_pytest, workspace_dir
from .verifier import TestRunResult

__all__ = [
    "TaskInstance",
    "collect_pass_to_pass",
    "load_tasks",
    "validate_task",
    "verify_fail_to_pass",
]


class TaskInstance(BaseModel):
    """一个回归任务的对齐 SWE-bench 序列化（§7.3）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    task_id: str  # 集内唯一（如 "minidate-001"）
    repo_url: str  # 远端仓库，本地夹具用 "fixture://<repo 内相对路径>"
    base_commit: str  # 缺陷基线（本地夹具用 "baseline"，由 init_task 固化）
    issue_text: str  # issue 原文（不可信数据，PLAN 注入走配额表 ① 档）
    test_patch: str  # 金标准测试 patch（本地夹具 = "inline:tests/"，测试随夹具入库）
    fail_to_pass: list[str] = Field(default_factory=list)
    pass_to_pass: list[str] = Field(default_factory=list)
    source: str = ""  # 取材出处（issue/PR 链接或采集说明——活水协议的溯源字段）


def validate_task(task: TaskInstance) -> list[str]:
    """结构校验（契约硬前提），返回问题清单（空 = 通过）。"""
    problems: list[str] = []
    if not task.fail_to_pass:
        problems.append("fail_to_pass must not be empty (a task without a target is not a task)")
    if not task.test_patch:
        problems.append("test_patch must not be empty (golden tests are the yardstick)")
    dup = set(task.fail_to_pass) & set(task.pass_to_pass)
    if dup:
        problems.append(f"tests cannot be in both lists: {sorted(dup)}")
    if len(set(task.fail_to_pass)) != len(task.fail_to_pass):
        problems.append("fail_to_pass has duplicates")
    return problems


def load_tasks(evals_dir: Path) -> list[TaskInstance]:
    """从 evals/tasks/*.json 装载全部任务（单文件单任务，git diff 友好）。"""
    tasks: list[TaskInstance] = []
    seen: set[str] = set()
    for f in sorted((Path(evals_dir) / "tasks").glob("*.json")):
        task = TaskInstance.model_validate_json(f.read_text(encoding="utf-8"))
        if task.task_id in seen:
            raise ValueError(f"duplicate task_id: {task.task_id}")
        seen.add(task.task_id)
        tasks.append(task)
    return tasks


# ---- 双清单采集（T6.1 DoD 的脚本本体；CLI 接线见 evals/README.md）----


def collect_pass_to_pass(
    run_suite: Callable[[], TestRunResult],
    runs: int = 2,
) -> list[str]:
    """在 base_commit 跑全量测试取**稳定**通过集：多次运行取交集。

    闪失测试（flaky）只通过一次不配当回归基线——两次运行交集是最低门槛，
    评测任务可加跑（runs 参数）。
    """
    if runs < 1:
        raise ValueError("runs must be >= 1")
    stable: set[str] | None = None
    for _ in range(runs):
        result = run_suite()
        if result.harness_error:
            raise ValueError(f"harness error during P2P collection: {result.harness_error[:200]}")
        passing = {t.name for t in result.tests if t.outcome == "pass"}
        stable = passing if stable is None else stable & passing
    return sorted(stable or set())


def verify_fail_to_pass(
    run_at_base: Callable[[], TestRunResult],
    fail_to_pass: list[str],
) -> None:
    """F2P 防恒真验证：金标准测试必须在 base_commit 上**全部真失败**。

    修复前后都过的测试没有资格进 F2P（SWE-bench 契约的核心一课：原版
    Verified 的 59.4% 缺陷测试即此病）。任何一条在 base 上 pass/缺失即抛错。
    """
    result = run_at_base()
    if result.harness_error:
        raise ValueError(f"harness error during F2P verification: {result.harness_error[:200]}")
    index = {t.name: t.outcome for t in result.tests}
    evergreen = [n for n in fail_to_pass if index.get(n) in ("pass", None)]
    if evergreen:
        raise ValueError(
            f"evergreen tests rejected (must fail at base_commit): {evergreen}"
        )


def _main(argv: list[str]) -> None:
    """采集会话 CLI：工作区须已部署 base_commit（真实仓 = clone + checkout；
    金标准 test patch 须先应用）。fixture:// 任务由 init_task 部署。"""
    import argparse

    parser = argparse.ArgumentParser(prog="litmus.regression")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("p2p", "f2p"):
        p = sub.add_parser(name, help="collect stable P2P / verify F2P evergreen guard")
        p.add_argument("task_id")
        p.add_argument("--evals", default="evals")
        p.add_argument("--runs", type=int, default=2)
    args = parser.parse_args(argv)
    task = next((t for t in load_tasks(args.evals) if t.task_id == args.task_id), None)
    if task is None:
        raise SystemExit(f"unknown task: {args.task_id}")
    vm_dir = workspace_dir(args.task_id)

    def suite() -> TestRunResult:
        return run_pytest(vm_dir, targets="tests", timeout=600)

    if args.cmd == "p2p":
        print(json.dumps(collect_pass_to_pass(suite, runs=args.runs), indent=2))
    else:
        verify_fail_to_pass(suite, task.fail_to_pass)
        print("F2P verified: all golden tests fail at baseline")


if __name__ == "__main__":
    _main(sys.argv[1:])

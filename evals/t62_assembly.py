"""T6.2 前置第零步（ADR-019）：组装根端到端真跑——治理层第一次整装运行。

此前治理件各有单测与分件脚本（t23–t35 各管一段），从未同时上链。本脚本
在真实 Docker 管线上把全链接通三次：

    剧本 pass      脚本化 LLM 真修 minidate #7 → 六态 → 加固跑测 F2P 真翻转 → pass
    剧本 rollback  永远修不对 → REPAIR×2 → ROLLBACK → tree_hash 与 baseline 相等
                   （回滚正确性不由 runner 自说自话，脚本独立复核 write-tree）
    剧本 recovery  LOCATE 后崩溃（ScriptedLLM 耗尽即抛）→ 重进（锁 + 对账 +
                   resume）→ 走到 DONE——账面状态与世界（staging 落盘的修复）都活着

全程无 API key（ScriptedLLM 离线驱动；真 LLM 端到端归 T6.2 dry-run）。
落盘 assembly-verdict.json（fixtures/minidate/）。
"""

import json
import sys
import tempfile
from pathlib import Path

from litmus.demo import ScriptedLLM
from litmus.events import StateStore
from litmus.governed_runner import GovernedRunner, event_summary, evidence_lines
from litmus.llm import LLMResponse, ToolCall
from litmus.regression import load_tasks
from litmus.sandbox import build_repo_image, ensure_base_image, pip_freeze
from litmus.transactions import tree_hash
from litmus.verifier import dependency_drift

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "fixtures" / "minidate"
TASK_ID = "minidate-001"


def _pass_script(staging: Path) -> list[LLMResponse]:
    fixed = (FIXTURE / "minidate" / "fixed_core.py").read_text(encoding="utf-8")
    return [
        LLMResponse(content="Plan: fix the century rule in minidate/core.py — a leap year "
                            "needs divisibility by 4, and centuries must divide 400."),
        LLMResponse(content="The repo map points at minidate/core.py; the golden tests pin the behavior."),
        LLMResponse(
            content="Applying the century fix.",
            tool_calls=[
                ToolCall(id="c1", name="write_file",
                         arguments={"file_path": str(staging / "minidate" / "core.py"), "content": fixed})
            ],
        ),
        LLMResponse(content="Fix applied: leap = div by 4 and (not div by 100 or div by 400)."),
        LLMResponse(content="Handing over to the verification gate."),
    ]


def _broken_script(staging: Path) -> list[LLMResponse]:
    """三次都修不对：整模块保留、leap 规则始终缺 400 条款 → F2P 恒 fail → 预算烧尽走 ROLLBACK。"""
    # 基准取缺陷版变体：core.py 已随 issue #7 修好，不能再当"修不好"的原料
    base_core = (FIXTURE / "minidate" / "buggy_core.py").read_text(encoding="utf-8")
    turns = [
        LLMResponse(content="Plan: tweak the leap rule in minidate/core.py."),
        LLMResponse(content="Locating the leap-year implementation."),
    ]
    for i in range(3):
        broken = base_core.replace(
            "def is_leap",
            f"# attempt {i}\ndef is_leap", 1
        )  # 模块其余部分原样保留——只让 F2P（世纪规则）继续失败
        turns.append(
            LLMResponse(
                content=f"Attempt {i}: adjust the leap rule.",
                tool_calls=[
                    ToolCall(id=f"c{i}", name="write_file",
                             arguments={"file_path": str(staging / "minidate" / "core.py"),
                                        "content": broken})
                ],
            )
        )
        turns.append(LLMResponse(content="Edit done; handing over to verification."))
        turns.append(LLMResponse(content="Local checks look inconclusive, but the gate decides."))
    return turns


def _crash_script(staging: Path) -> list[LLMResponse]:
    """PLAN/LOCATE 后带写修复的 EDIT 回合，然后剧本耗尽——进程级崩溃等价物。"""
    fixed = (FIXTURE / "minidate" / "fixed_core.py").read_text(encoding="utf-8")
    return [
        LLMResponse(content="Plan: the century rule is missing in minidate/core.py."),
        LLMResponse(content="Repo map narrows it to minidate/core.py and the two test files."),
        LLMResponse(
            content="Applying the fix before the crash.",
            tool_calls=[
                ToolCall(id="c1", name="write_file",
                         arguments={"file_path": str(staging / "minidate" / "core.py"), "content": fixed})
            ],
        ),
        # 剧本到此耗尽——下一次 chat() 抛 RuntimeError（ScriptedLLM 契约）
    ]


def _resume_script() -> list[LLMResponse]:
    return [
        LLMResponse(content="Fix is on disk already; handing over to verification."),
        LLMResponse(content="Gate decides next."),
    ]


def _scenario_pass(root: Path, task, image: str) -> dict:
    store = root / "store-pass"
    staging = root / "staging-pass"
    gr = GovernedRunner(task, FIXTURE, image, ScriptedLLM(_pass_script(staging)), store, staging=staging)
    gr.run(task.issue_text)
    verdict = gr.last_verdict
    assert verdict is not None and verdict.outcome == "pass", verdict
    return {
        "scenario": "pass",
        "verdict": verdict.model_dump(),
        "evidence": evidence_lines(verdict),
        "events": event_summary(store, task.task_id),
        "snapshots": sorted(p.name for p in (store / task.task_id / "snapshots").glob("*.json")),
        "vm_patches": len(gr.patches),
    }


def _scenario_rollback(root: Path, task, image: str) -> dict:
    store = root / "store-rb"
    staging = root / "staging-rb"
    gr = GovernedRunner(
        task, FIXTURE, image, ScriptedLLM(_broken_script(staging)), store,
        staging=staging, max_repair_rounds=2,
    )
    gr.run(task.issue_text)
    assert gr.last_verdict.outcome == "fail"
    done = [e for e in StateStore(store).replay(task.task_id) if e.state == "DONE"][-1]
    assert done.payload["verdict"] == "rolled_back"
    assert "matches" in done.payload["rollback"], done.payload
    # 独立复核（不由 runner 自说自话）：VM write-tree 与 baseline 相等 + staging 已还原
    assert tree_hash(gr.vm_dir) == gr.base_tree
    assert (staging / "minidate" / "core.py").read_text(encoding="utf-8") == (
        FIXTURE / "minidate" / "core.py"
    ).read_text(encoding="utf-8")
    return {
        "scenario": "rollback",
        "last_verdict": gr.last_verdict.outcome,
        "rollback_report": done.payload["rollback"],
        "events": event_summary(store, task.task_id),
        "repair_rounds": 2,
    }


def _scenario_recovery(root: Path, task, image: str) -> dict:
    store = root / "store-rec"
    staging = root / "staging-rec"
    gr = GovernedRunner(task, FIXTURE, image, ScriptedLLM(_crash_script(staging)), store, staging=staging)
    crashed = False
    try:
        gr.run(task.issue_text)
    except RuntimeError as exc:
        crashed = "ran out of turns" in str(exc)
    assert crashed, "crash scenario did not crash"
    # 重进：两世界从事件流 world 记录恢复（staging 与 VM 工作区都不重置）
    gr2 = GovernedRunner(task, FIXTURE, image, ScriptedLLM(_resume_script()), store, staging=staging)
    _out, lines = gr2.resume(task.issue_text)
    assert gr2.last_verdict.outcome == "pass", gr2.last_verdict
    return {
        "scenario": "recovery",
        "crashed_mid_edit": True,
        "reconcile": lines,
        "verdict": gr2.last_verdict.model_dump(),
        "events": event_summary(store, task.task_id),
    }


def main() -> int:
    task = next(t for t in load_tasks(HERE) if t.task_id == TASK_ID)
    root = Path(tempfile.mkdtemp(prefix="litmus-t62-"))

    base = ensure_base_image()
    image, image_id = build_repo_image("t62-assembly", FIXTURE / "requirements.lock", base)
    drift = dependency_drift(
        pip_freeze(image), (FIXTURE / "requirements.lock").read_text(encoding="utf-8").splitlines()
    )
    assert not drift, f"dependency drift: {drift}"
    print(f"[1] pipeline: base={base} repo-image={image} id={image_id[:24]}... drift=clean")

    print("[2] scenario pass: full governed chain, F2P flips in an offline container")
    r_pass = _scenario_pass(root, task, image)
    print(f"    verdict={r_pass['verdict']['outcome']} states={r_pass['events'][0].split(': ', 1)[1]}")

    print("[3] scenario rollback: budget exhausted, tree_hash byte-exact proof")
    r_rb = _scenario_rollback(root, task, image)
    print(f"    {r_rb['rollback_report']}")

    print("[4] scenario recovery: crash mid-EDIT, reattach + reconcile + resume to DONE")
    r_rec = _scenario_recovery(root, task, image)
    print(f"    verdict={r_rec['verdict']['outcome']} reconcile={r_rec['reconcile'] or 'clean'}")

    artifact = {
        "task": "T6.2 step-zero assembly root (ADR-019)",
        "base_image": base,
        "repo_image": image,
        "image_id": image_id,
        "dependency_drift": drift,
        "scenarios": [r_pass, r_rb, r_rec],
    }
    out = FIXTURE / "assembly-verdict.json"
    out.write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[5] artifact saved: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

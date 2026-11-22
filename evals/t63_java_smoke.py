"""T6.3（ADR-035）：治理层的 Java 端到端真跑——同一套治理件，第二门语言。

t62 证明了组装根在 Python 上整装成立；本脚本在真实 Docker 管线上用 Java
夹具（minijava，minidate #7 的 Java 孪生 bug）把同一条链再接通三次：

    剧本 pass      脚本化 LLM 真修 YearUtil.isLeap 世纪规则 → 六态 →
                   mvn -o 断网容器真跑 → surefire XML → F2P 真翻转 → pass
    剧本 rollback  永远修不对 → REPAIR×2 → ROLLBACK → tree_hash 与 baseline
                   相等（字节级证明，与语言无关）
    剧本 recovery  LOCATE 后崩溃（ScriptedLLM 耗尽即抛）→ 重进（锁 + 对账 +
                   resume）→ 走到 DONE

Java 侧差异全部收在验证世界配方（sandbox.ADR-035）：镜像 = maven 烤层、
运行 = mvn -o + 非 root、解析 = surefire XML 回读。依赖漂移防线是
mvn -o 离线解析本身（pip freeze 对账不适用于坐标锁——诚实边界）。
落盘 t63-verdict.json（fixtures/minijava/）。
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
from litmus.sandbox import build_java_repo_image, ensure_java_base_image
from litmus.transactions import tree_hash

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "fixtures" / "minijava"
TASK_ID = "minijava-001"
YEAR_UTIL = Path("src") / "main" / "java" / "com" / "minijava" / "YearUtil.java"

_BUGGY_ISLEAP = (
    "    // Buggy baseline: century rule missing — 1900 is reported as a leap year.\n"
    "    public static boolean isLeap(int year) {\n"
    "        return year % 4 == 0;\n"
    "    }"
)
_FIXED_ISLEAP = (
    "    // Fixed: century rule restored (issue #7).\n"
    "    public static boolean isLeap(int year) {\n"
    "        return year % 4 == 0 && (year % 100 != 0 || year % 400 == 0);\n"
    "    }"
)


def _fixed_source() -> str:
    src = (FIXTURE / YEAR_UTIL).read_text(encoding="utf-8")
    fixed = src.replace(_BUGGY_ISLEAP, _FIXED_ISLEAP)
    assert fixed != src, "fix replacement did not hit the buggy baseline"
    return fixed


def _pass_script(staging: Path) -> list[LLMResponse]:
    return [
        LLMResponse(content="Plan: fix the century rule in YearUtil.isLeap — leap needs div by 4, "
                            "centuries must divide 400."),
        LLMResponse(content="The repo map points at src/main/java/com/minijava/YearUtil.java; the golden tests pin the behavior."),
        LLMResponse(
            content="Applying the century fix.",
            tool_calls=[
                ToolCall(id="c1", name="write_file",
                         arguments={"file_path": str(staging / YEAR_UTIL), "content": _fixed_source()})
            ],
        ),
        LLMResponse(content="Fix applied: leap = div by 4 and (not div by 100 or div by 400)."),
        LLMResponse(content="Handing over to the verification gate."),
    ]


def _broken_script(staging: Path) -> list[LLMResponse]:
    """三次都修不对：isLeap 始终缺 400 条款 → F2P 恒 fail → 预算烧尽走 ROLLBACK。

    整文件其余部分原样保留（编译干净、测试可跑）——只让 F2P（世纪规则）继续失败。
    """
    base = (FIXTURE / YEAR_UTIL).read_text(encoding="utf-8")
    turns = [
        LLMResponse(content="Plan: tweak the leap rule in YearUtil.java."),
        LLMResponse(content="Locating the leap-year implementation."),
    ]
    for i in range(3):
        broken = base.replace(
            "    // Buggy baseline: century rule missing — 1900 is reported as a leap year.",
            f"    // attempt {i}",
            1,
        )
        turns.append(
            LLMResponse(
                content=f"Attempt {i}: adjust the leap rule.",
                tool_calls=[
                    ToolCall(id=f"c{i}", name="write_file",
                             arguments={"file_path": str(staging / YEAR_UTIL), "content": broken})
                ],
            )
        )
        turns.append(LLMResponse(content="Edit done; handing over to verification."))
        turns.append(LLMResponse(content="Local checks look inconclusive, but the gate decides."))
    return turns


def _crash_script(staging: Path) -> list[LLMResponse]:
    """PLAN/LOCATE 后带写修复的 EDIT 回合，然后剧本耗尽——进程级崩溃等价物。"""
    return [
        LLMResponse(content="Plan: the century rule is missing in YearUtil.isLeap."),
        LLMResponse(content="Repo map narrows it to YearUtil.java and the golden test class."),
        LLMResponse(
            content="Applying the fix before the crash.",
            tool_calls=[
                ToolCall(id="c1", name="write_file",
                         arguments={"file_path": str(staging / YEAR_UTIL), "content": _fixed_source()})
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
    assert (staging / YEAR_UTIL).read_text(encoding="utf-8") == (FIXTURE / YEAR_UTIL).read_text(encoding="utf-8")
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
    assert task.language == "java", "t63 exercises the java recipe"
    root = Path(tempfile.mkdtemp(prefix="litmus-t63-"))

    base = ensure_java_base_image()
    image, image_id = build_java_repo_image("t63-smoke", FIXTURE, base)
    # 依赖漂移防线（Java 侧）= 运行阶段 mvn -o 离线解析：新增依赖在断网容器里
    # 解析失败 → 无 surefire 报告 → unknown 绝不算过。坐标锁没有 freeze 对账。
    print(f"[1] pipeline: base={base} repo-image={image} id={image_id[:24]}... drift-guard=mvn -o")

    print("[2] scenario pass: full governed chain, F2P flips in an offline maven container")
    r_pass = _scenario_pass(root, task, image)
    print(f"    verdict={r_pass['verdict']['outcome']} states={r_pass['events'][0].split(': ', 1)[1]}")
    for line in r_pass["evidence"]:
        print(f"    {line[:150]}")

    print("[3] scenario rollback: budget exhausted, tree_hash byte-exact proof")
    r_rb = _scenario_rollback(root, task, image)
    print(f"    {r_rb['rollback_report']}")

    print("[4] scenario recovery: crash mid-EDIT, reattach + reconcile + resume to DONE")
    r_rec = _scenario_recovery(root, task, image)
    print(f"    verdict={r_rec['verdict']['outcome']} reconcile={r_rec['reconcile'] or 'clean'}")

    artifact = {
        "task": "T6.3 java assembly smoke (ADR-035)",
        "base_image": base,
        "repo_image": image,
        "image_id": image_id,
        "scenarios": [r_pass, r_rb, r_rec],
    }
    out = FIXTURE / "t63-verdict.json"
    out.write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[5] artifact saved: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

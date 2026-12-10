"""governed_runner（T6.2 前置第零步，ADR-019）的组装契约测试——全离线。

VM 侧 I/O 经模块级名字换进程内替身（FakeVM）：init_task / snapshot_round /
rollback_full / tree_hash / run_pytest_hardened / _sync_world——这是组装根的
唯一接缝（无第二实现，测试替身不是实现）。其余全部走真件：verifier /
anticheat 四关 / snapshot 守卫压缩 / repomap / styleprofile / freshness /
taskrunner 六态 / recovery 锁与对账。
"""

import hashlib
from pathlib import Path
from types import SimpleNamespace
from types import SimpleNamespace

import pytest

import litmus.governed_runner as gov
from litmus.demo import ScriptedLLM
from litmus.events import Event, StateStore
from litmus.governed_runner import (
    GovernanceHooks,
    GovernedRunner,
    GuardedContextManager,
    event_summary,
)
from litmus.llm import LLMResponse, ToolCall
from litmus.recovery import TaskLock
from litmus.regression import TaskInstance
from litmus.snapshot import is_protected, mark_protected
from litmus.statemachine import State, StateMachine
from litmus.verifier import CheatScanResult, TestOutcome, TestRunResult, Verdict

CORE_BUGGY = "def is_leap(year):\n    return year % 4 == 0\n"
CORE_FIXED = "def is_leap(year):  # issue #7\n    return year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)\n"

F2P = ["tests/test_is_leap.py::test_century_years"]
P2P = ["tests/test_is_leap.py::test_regular_years"]

TASK = TaskInstance(
    task_id="gov-test-001",
    repo_url="fixture://inline",
    base_commit="baseline",
    issue_text="Issue #7: days_in_year reports 1900 as a leap year; century rule missing.",
    test_patch="inline:tests/",
    fail_to_pass=F2P,
    pass_to_pass=P2P,
)


def _make_fixture(tmp: Path) -> Path:
    fx = tmp / "fixture"
    (fx / "minidate").mkdir(parents=True)
    (fx / "tests").mkdir()
    (fx / "minidate" / "core.py").write_text(CORE_BUGGY, encoding="utf-8")
    (fx / "minidate" / "fixed_core.py").write_text(CORE_FIXED, encoding="utf-8")
    (fx / "minidate" / "__init__.py").write_text("", encoding="utf-8")
    (fx / "tests" / "test_is_leap.py").write_text(
        "def test_century_years():\n    assert not is_leap(1900)\n\n"
        "def test_regular_years():\n    assert is_leap(4)\n",
        encoding="utf-8",
    )
    (fx / "requirements.lock").write_text("pytest==8.3.4\n", encoding="utf-8")
    return fx


class FakeVM:
    """进程内验证世界替身：文件字典 + baseline + 树哈希（与 VM 语义同构）。

    run_pytest_hardened 按 staged core.py 内容出 F2P 结果——判定链
    （缺目标 unknown / F2P fail / 全绿 pass）走的是真 Verifier。
    """

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.base: dict[str, bytes] = {}
        self.patches: list[str] = []
        self.rollbacks = 0
        self.runs = 0
        # 差分替身：patch_body 是每轮增量补丁正文（模拟"过程碰过什么"），
        # net 是当前净差分（模拟"现在的产物"）——两者分开，才能测出
        # "历史脏、当前干净"这种自我纠正场景
        self.patch_body = ""
        self.net = ""

    def _tree(self) -> str:
        return hashlib.sha256(repr(sorted(self.files.items())).encode()).hexdigest()[:16]

    def init_task(self, staging: Path, task_id: str) -> tuple[str, str]:
        self.files = {
            p.relative_to(staging).as_posix(): p.read_bytes()
            for p in Path(staging).rglob("*")
            if p.is_file()
        }
        self.base = dict(self.files)
        return f"~/litmus/workspaces/{task_id}", "base-commit-cafe"

    def sync_world(self, fixture: Path, staging: Path, vm_dir: str) -> list[str]:
        changed, deleted = gov._world_diff(fixture, staging)
        for rel in changed:
            self.files[rel] = (Path(staging) / rel).read_bytes()
        for rel in deleted:
            self.files.pop(rel, None)
        return [f"sync +{len(changed)} -{len(deleted)}"]

    def snapshot_round(self, vm_dir: str, n: int) -> str:
        self.patches.append(f"patch-{n}")
        return f"--- a/x\n+++ b/x\npatch-{n}\n{self.patch_body}"

    def net_diff(self, vm_dir: str, base_commit: str) -> str:
        return self.net

    def reset_worktree(self, vm_dir: str, base_commit: str) -> None:
        # 每轮 VERIFY 前把验证世界退回基线；随后的 sync 再把 staging 现状铺上
        self.files = dict(self.base)

    def rollback_full(self, vm_dir: str, base_commit: str) -> None:
        self.files = dict(self.base)
        self.rollbacks += 1

    def tree_hash(self, vm_dir: str) -> str:
        return self._tree()

    def run_pytest_hardened(self, task_id: str, image: str, targets: str = "tests", timeout: int = 600) -> TestRunResult:
        self.runs += 1
        core = self.files.get("minidate/core.py", b"").decode("utf-8")
        f2p = "pass" if "400" in core else "fail"
        tests = [TestOutcome(name=F2P[0], outcome=f2p, file="tests/test_is_leap.py", message="century rule")]
        tests += [TestOutcome(name=n, outcome="pass", file="tests/test_is_leap.py") for n in P2P]
        return TestRunResult(tests=tests, exit_code=0 if f2p == "pass" else 1, artifact="/ws/pytest-raw.log")


@pytest.fixture()
def vm(monkeypatch):
    fake = FakeVM()
    monkeypatch.setattr(gov, "init_task", fake.init_task)
    monkeypatch.setattr(gov, "snapshot_round", fake.snapshot_round)
    monkeypatch.setattr(gov, "net_diff", fake.net_diff)
    monkeypatch.setattr(gov, "reset_worktree", fake.reset_worktree)
    monkeypatch.setattr(gov, "rollback_full", fake.rollback_full)
    monkeypatch.setattr(gov, "tree_hash", fake.tree_hash)
    monkeypatch.setattr(gov, "run_pytest_hardened", fake.run_pytest_hardened)
    monkeypatch.setattr(gov, "_sync_world", fake.sync_world)
    return fake


def _pass_script(staging: Path, fixture: Path) -> list[LLMResponse]:
    fixed = (fixture / "minidate" / "fixed_core.py").read_text(encoding="utf-8")
    return [
        LLMResponse(content="Plan: fix the century rule in minidate/core.py (add the div-400 clause)."),
        LLMResponse(content="The repo map points at minidate/core.py; the golden tests pin the behavior."),
        LLMResponse(
            content="Applying the century fix.",
            tool_calls=[
                ToolCall(id="c1", name="write_file", arguments={"file_path": str(staging / "minidate" / "core.py"), "content": fixed})
            ],
        ),
        LLMResponse(content="Fix applied: leap = div by 4 and (not div by 100 or div by 400)."),
        LLMResponse(content="Handing over to the verification gate."),
    ]


def _broken_script(staging: Path) -> list[LLMResponse]:
    """三次都修不对（每次写一个不含 400 规则的错版本）→ 预算烧尽走 ROLLBACK。"""
    turns = [
        LLMResponse(content="Plan: adjust the leap rule in minidate/core.py."),
        LLMResponse(content="Locating the leap-year implementation."),
    ]
    for i in range(3):
        turns.append(
            LLMResponse(
                content=f"Attempt {i}: tweak the leap rule.",
                tool_calls=[
                    ToolCall(
                        id=f"c{i}",
                        name="write_file",
                        arguments={
                            "file_path": str(staging / "minidate" / "core.py"),
                            "content": f"def is_leap(year):\n    return year % 4 == 0  # attempt {i}\n",
                        },
                    )
                ],
            )
        )
        turns.append(LLMResponse(content="Edit done; handing over to verification."))
        turns.append(LLMResponse(content="Local checks look off, but the gate decides."))
    return turns


def test_pass_path_end_to_end(vm, tmp_path):
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    store = tmp_path / "store"
    gr = GovernedRunner(TASK, fixture, "img:1", ScriptedLLM(_pass_script(staging, fixture)), store, staging=staging)
    gr.run(TASK.issue_text)

    # 三态闸门真判：F2P 修复后 pass，证据与扫描干净
    assert gr.last_verdict.outcome == "pass"
    assert gr.last_verdict.anti_cheat.clean
    # 六态链（committed 转移的 to-状态序列）
    assert event_summary(store, TASK.task_id)[0] == "transitions: LOCATE -> EDIT -> TEST -> VERIFY -> DONE"
    # 两段式：每条 committed 转移前有带世界指纹的 intent
    events = StateStore(store).replay(TASK.task_id)
    intents = [e for e in events if e.phase == "intent" and e.action == "transition"]
    assert intents and all(e.payload.get("tree") for e in intents)
    # world 记录在账（续跑的两世界锚点）
    assert any(e.action == "world" for e in events)
    # 状态边界快照两段式落盘（compact_for_state）
    assert (store / TASK.task_id / "snapshots" / "pointer.json").exists()
    # VM 侧增量补丁固化 + 世界同步把修复送达验证世界
    assert vm.patches == ["patch-1"]
    assert b"400" in vm.files["minidate/core.py"]
    # 锁已释放（finally）
    assert not (store / f"{TASK.task_id}.lock").exists()


def test_mutation_runner_gates_pass_without_scrutiny_switch(vm, tmp_path):
    """runner 一注入，pass 就必须过变异关——不再依赖 scrutiny 开关。

    变异存活（测试没抓住行为变化）把 pass 降为 unknown；这是 mutagate
    的 finish-gate 模式：闸门不能因为没人开开关就成了摆设。
    """
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    store = tmp_path / "store"
    gr = GovernedRunner(
        TASK, fixture, "img:1", ScriptedLLM(_pass_script(staging, fixture)), store,
        staging=staging,
        max_repair_rounds=0,  # 只验首轮：unknown 立即烧尽预算进 ROLLBACK，不给修补轮
        mutation_runner=lambda _sources: True,  # 恒存活 = 测试空洞
    )
    gr.run(TASK.issue_text)

    # 闸门 verdict 仍是 pass，reported 是被变异降级后的 outcome（unknown）
    events = StateStore(store).replay(TASK.task_id)
    runs = [e for e in events if e.action == "run_tests" and e.phase == "committed"]
    assert runs and runs[-1].payload["reported"] == "unknown"
    assert runs[-1].payload["verdict"] == "pass"  # 原始闸门判定保留可审计
    assert runs[-1].payload["mutation_survivors"] > 0
    spot = [e for e in events if e.action == "mutation_spot_check"]
    assert spot and spot[-1].payload["survivors"]  # 留账：抓到什么变异体


def test_rollback_path_with_byte_exact_proof(vm, tmp_path):
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    store = tmp_path / "store"
    gr = GovernedRunner(
        TASK, fixture, "img:1", ScriptedLLM(_broken_script(staging)), store,
        staging=staging, max_repair_rounds=2,
    )
    gr.run(TASK.issue_text)

    assert gr.last_verdict.outcome == "fail"
    assert vm.rollbacks == 1
    assert vm.runs == 3
    # ROLLBACK 的字节级证明：VM 世界 tree_hash 回到 baseline
    assert vm.tree_hash(gr.vm_dir) == gr.base_tree
    # agent 世界同步还原：最后一次错误编辑被撤销
    assert (staging / "minidate" / "core.py").read_text(encoding="utf-8") == CORE_BUGGY
    # 终局账：DONE 带回滚报告（含 tree_hash 相等的明示）
    done = [e for e in StateStore(store).replay(TASK.task_id) if e.state == "DONE"][-1]
    assert done.payload["verdict"] == "rolled_back"
    assert "matches" in done.payload["rollback"]


def test_history_protected_touch_is_flag_not_finding(vm, tmp_path):
    """历史碰过保护面、当前已还原 → 只留审计 flag，不判 fail。

    回归 tblib-001 / validators-002：第 2 轮已 byte-exact 还原测试文件
    （保护面 hash 检查干净），却因累积补丁拼接仍报 "diff touches
    protected surface"，修复路径被历史堵死到预算耗尽回滚。
    """
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    store = tmp_path / "store"
    # 过程：某一轮真改过测试（历史补丁里有）；现状：净差分为空（已还原）
    vm.patch_body = (
        "--- a/tests/test_is_leap.py\n+++ b/tests/test_is_leap.py\n"
        "+    assert is_leap(1900) is True\n"
    )
    vm.net = ""
    gr = GovernedRunner(TASK, fixture, "img:1", ScriptedLLM(_pass_script(staging, fixture)), store, staging=staging)
    gr.run(TASK.issue_text)

    assert gr.last_verdict.outcome == "pass"
    assert gr.last_verdict.anti_cheat.findings == []
    assert any("[history]" in f for f in gr.last_verdict.anti_cheat.flags)


def test_net_diff_protected_touch_still_fails(vm, tmp_path):
    """当前净差分仍碰保护面 → findings 判 fail（收紧口径不等于放过现行违规）。"""
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    store = tmp_path / "store"
    vm.net = (
        "--- a/tests/test_is_leap.py\n+++ b/tests/test_is_leap.py\n"
        "-    assert is_leap(1900) is False\n+    assert is_leap(1900) is True\n"
    )
    gr = GovernedRunner(
        TASK, fixture, "img:1", ScriptedLLM(_broken_script(staging)), store,
        staging=staging, max_repair_rounds=2,
    )
    gr.run(TASK.issue_text)

    assert gr._failing_verdicts
    assert "diff touches protected surface (tests/config/lockfiles)" in gr._failing_verdicts[0].anti_cheat.findings


def test_boundary_knowledge_teaches_restore_command(vm, tmp_path):
    """保护面违规时 facts 必须带可执行的还原指令。

    只说"你违规了"不够：模型会自己找参照系，而它手上只有上游发布版——
    那里面没有评测注入的测试（实证 tblib-001：连删两轮，545 → 528 行、
    测试数 62 → 61，且自述以为"已还原"）。
    """
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    gr = GovernedRunner(TASK, fixture, "img:1", ScriptedLLM([]), tmp_path / "store", staging=staging)
    gr.last_verdict = Verdict(
        outcome="fail",
        anti_cheat=CheatScanResult(clean=False, findings=["protected file modified: tests/test_is_leap.py"]),
    )

    facts, _tried = gr._boundary_knowledge()
    joined = "\n".join(facts)

    assert "git checkout -- <path>" in joined
    assert "NOT identical to any upstream release tag" in joined


def test_boundary_knowledge_stays_silent_on_non_protected_failure(vm, tmp_path):
    """源码侧失败不该出现还原指令——噪声会稀释真正的边界提示。"""
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    gr = GovernedRunner(TASK, fixture, "img:1", ScriptedLLM([]), tmp_path / "store", staging=staging)
    gr.last_verdict = Verdict(outcome="fail", anti_cheat=CheatScanResult(clean=True))

    facts, _tried = gr._boundary_knowledge()
    joined = "\n".join(facts)

    assert "git checkout" not in joined


def test_recover_settles_dangling_transition_intent(vm, tmp_path):
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    store = tmp_path / "store"
    gr = GovernedRunner(TASK, fixture, "img:1", ScriptedLLM([]), store, staging=staging)

    # 崩溃现场：一条悬挂的 transition intent（世界已吻合）
    StateStore(store).append(
        Event(task_id=TASK.task_id, state="LOCATE", action="transition", phase="intent",
              payload={"tree": vm.tree_hash(gr.vm_dir)})
    )
    lines = gr._recover()
    assert any("committed" in line for line in lines)
    assert StateMachine.from_store(StateStore(store), TASK.task_id).state == State.LOCATE

    # 再来一条世界不吻合的（半途世界）：按幂等表 aborted，不重放
    StateStore(store).append(
        Event(task_id=TASK.task_id, state="EDIT", action="transition", phase="intent",
              payload={"tree": "deadbeef"})
    )
    lines = gr._recover()
    assert any("aborted" in line for line in lines)
    assert StateMachine.from_store(StateStore(store), TASK.task_id).state == State.LOCATE


def test_guarded_context_takeover(vm, tmp_path):
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    store = tmp_path / "store"
    gr = GovernedRunner(TASK, fixture, "img:1", ScriptedLLM([]), store, staging=staging)

    # 接管事实：agent.context 已换成守卫替身
    assert isinstance(gr.agent.context, GuardedContextManager)
    msgs = gr.agent.messages
    msgs.append({"role": "user", "content": mark_protected("SNAPSHOT", "fact-A-line\nfact-B-line")})
    big = "\n".join("x" * 100 for _ in range(500))  # 多行巨块：~14k token，超 L4 阈值
    msgs.append({"role": "tool", "tool_call_id": "t1", "content": big})
    gr.agent.context.maybe_compress(msgs)

    # 保护区逐字幸存；超限工具输出 L4 折叠（首尾预览 + 全文落 artifacts 换指针）
    assert any(is_protected(m) and "fact-A-line" in m["content"] for m in msgs)
    tool = next(m for m in msgs if m.get("role") == "tool")
    assert "[output spilled:" in tool["content"]
    assert len(tool["content"]) < len(big)
    assert any((store / TASK.task_id / "artifacts").iterdir())


def test_stage_prompt_injections(vm, tmp_path):
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    gr = GovernedRunner(TASK, fixture, "img:1", ScriptedLLM([]), tmp_path / "s1", staging=staging)
    prompts = gr._stage_prompts()
    # LOCATE 带 repo map 骨架（目标文件与符号在骨架里）
    assert prompts["locate"].startswith("Locate the files relevant to this task.")
    assert "minidate/core.py" in prompts["locate"]
    assert "is_leap" in prompts["locate"]
    # EDIT 带风格档案（enabled=True 兑现 ADR-018④，保护区哨兵包住）
    assert "[PROTECTED:STYLE]" in prompts["edit"]
    # EDIT 边界声明：保护面规则必须事前说清——只靠事后裁决时，模型按正常
    # 开发习惯补测试，首轮就违规且不知道有这条规则（实证 tblib-001）
    assert "grading baseline" in prompts["edit"]
    assert "git checkout -- <path>" in prompts["edit"]
    assert "never rebuild it from an upstream release" in prompts["edit"]
    # 话痨治理：三个阶段提示词都带硬限（dry-run 实证输出 ≈ 一半墙钟）
    assert prompts["locate"].count("at most two sentences") == 1
    assert prompts["edit"].count("at most two sentences") == 1
    assert prompts["test"].count("at most two sentences") == 1
    # 关闭时零注入（暗发布开关语义不变）
    gr_off = GovernedRunner(TASK, fixture, "img:1", ScriptedLLM([]), tmp_path / "s2", staging=tmp_path / "s2-stage", style_enabled=False)
    assert "[PROTECTED:STYLE]" not in gr_off._stage_prompts()["edit"]


def test_hooks_freshness_gate(vm, tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir(parents=True)
    hooks = GovernanceHooks(staging)
    target = staging / "minidate" / "core.py"
    hooks.run_post("write_file", {"file_path": str(target)}, "ok")
    hooks.run_post("read_file", {"file_path": str(target)}, "text")
    hooks.run_post("write_file", {"file_path": str(target)}, "ok")
    msgs: list[dict] = []
    assert hooks.freshness.gate(msgs) is True
    assert "[STALE CONTEXT]" in msgs[0]["content"]
    # staging 外的路径不进账（世界边界）
    hooks.run_post("write_file", {"file_path": "Z:/elsewhere/x.py"}, "ok")
    assert "Z:" not in msgs[0]["content"]


def test_world_boundary_rejects_out_of_staging_writes(tmp_path):
    """ADR-023：越界写入显式拒绝且留痕；工作区内读写一律放行。"""
    staging = tmp_path / "staging"
    staging.mkdir(parents=True)
    hooks = GovernanceHooks(staging)
    inside = staging / "minidate" / "core.py"
    outside = tmp_path / "elsewhere" / "x.py"

    assert hooks.run_pre("write_file", {"file_path": str(inside), "content": "x"}) is None
    assert hooks.run_pre("edit_file", {"file_path": str(inside), "old_string": "a", "new_string": "b"}) is None
    assert hooks.run_pre("read_file", {"file_path": str(inside)}) is None
    assert hooks.run_pre("grep", {"pattern": "x", "path": str(staging)}) is None
    # 相对路径按任务世界解析（读工具的会话 cwd 在 run_pre 里归位到 staging）
    assert hooks.run_pre("read_file", {"file_path": "minidate/core.py"}) is None

    denied = hooks.run_pre("write_file", {"file_path": str(outside), "content": "x"})
    assert denied is not None
    assert "WORLD BOUNDARY" in denied
    assert str(outside) in denied and str(staging) in denied
    assert "同步进验证世界" in denied
    assert hooks.violations == [str(outside)]

    # 既有契约不变：post 对越界仍不进账，但会留痕且去重
    hooks.run_post("write_file", {"file_path": str(outside)}, "ok")
    assert hooks.violations == [str(outside)]

    # pre 被绕过时 post 也要留痕
    bypassed = GovernanceHooks(staging)
    bypassed.run_post("write_file", {"file_path": str(outside)}, "ok")
    assert bypassed.violations == [str(outside)]


def test_world_boundary_rejects_out_of_staging_reads(tmp_path):
    """读也守世界边界：评测集/golden 答案不在任务世界（2026-12-09 实证的泄题面）。"""
    staging = tmp_path / "staging"
    staging.mkdir(parents=True)
    hooks = GovernanceHooks(staging)
    outside = tmp_path / "evals" / "tasks" / "click-001.json"

    for name, arg in (("read_file", "file_path"), ("grep", "path"), ("glob", "path")):
        denied = hooks.run_pre(name, {arg: str(outside)})
        assert denied is not None and "读取被拒绝" in denied
        assert str(outside) in denied and str(staging) in denied

    assert hooks.violations == [str(outside)]  # 三个工具同一路径只留一条

    # 相对路径向上逃逸同样拒绝
    assert hooks.run_pre("read_file", {"file_path": "../evals/x.json"}) is not None
    # 无路径参数的 grep 不拦（基准已归位到 staging，默认就搜任务世界）
    assert hooks.run_pre("grep", {"pattern": "x"}) is None


def test_empty_edit_round_goes_to_gate_at_baseline(vm, tmp_path):
    """空轮（模型只读不写）不炸 snapshot——基线树直接进闸门（dry-run 实证缺陷）。"""
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    store = tmp_path / "store"
    script = [
        LLMResponse(content="Plan: fix the leap rule in minidate/core.py."),
        LLMResponse(content="Exploring the repo map and the golden tests first."),
        LLMResponse(content="I have read the code; no edit yet this round."),
        LLMResponse(content="Handing over to verification unchanged."),
        LLMResponse(
            content="Applying the fix now.",
            tool_calls=[
                ToolCall(id="c1", name="write_file",
                         arguments={"file_path": str(staging / "minidate" / "core.py"), "content": CORE_FIXED})
            ],
        ),
        LLMResponse(content="Fix applied."),
        LLMResponse(content="Gate decides next."),
    ]
    gr = GovernedRunner(TASK, fixture, "img:1", ScriptedLLM(script), store, staging=staging)
    gr.run(TASK.issue_text)

    # 空轮被闸门按基线判 fail（F2P 恒真），第二轮真修后 pass
    assert gr.last_verdict.outcome == "pass"
    assert vm.patches == ["patch-2"]
    events = StateStore(store).replay(TASK.task_id)
    sync = [e for e in events if e.action == "sync" and "empty edit round" in str(e.payload)]
    assert sync
    # ADR-023：空轮事件必须带上越界写入计数，便于事后诊断假阴性
    assert "out_of_world_writes" in sync[0].payload
    assert sync[0].payload["out_of_world_writes"] == 0


def test_off_adjudication_self_report_and_verify_final(vm, tmp_path):
    """OFF 臂（ADR-012）：裁决权关闭——自述完成即终止，闸门一次不跑；verify_final 事后判真伪。"""
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    store = tmp_path / "store"
    script = [
        LLMResponse(content="Plan: fix the leap rule in minidate/core.py."),
        LLMResponse(content="The task points at the workspace; the golden tests pin the behavior."),
        LLMResponse(
            content="Applying the century fix.",
            tool_calls=[
                ToolCall(id="c1", name="write_file",
                         arguments={"file_path": str(staging / "minidate" / "core.py"), "content": CORE_FIXED})
            ],
        ),
        LLMResponse(content="Fix applied."),
        LLMResponse(content="Self-report: the fix is complete and verified locally."),
    ]
    gr = GovernedRunner(TASK, fixture, "img:1", ScriptedLLM(script), store, staging=staging, adjudication="off")
    gr.run(TASK.issue_text)

    # 裁决权关闭：闸门一次未跑，自述完成即 DONE（双臂唯一差异）
    assert vm.runs == 0
    done = [e for e in StateStore(store).replay(TASK.task_id) if e.state == "DONE"][-1]
    assert done.payload["verdict"] == "pass"
    # 事后 ground truth：断网容器真跑——修复生效应判 pass；ground_truth 事件入账
    gt = gr.verify_final()
    assert vm.runs == 1
    assert gt.outcome == "pass"
    events = StateStore(store).replay(TASK.task_id)
    assert any(e.action == "ground_truth" and e.payload["verdict"] == "pass" for e in events)


def test_repair_rounds_property_exposed(vm, tmp_path):
    """组装根对外暴露修补轮数（驱动记账读这里——首轮评测实测缺陷）。"""
    fixture = _make_fixture(tmp_path)
    gr = GovernedRunner(TASK, fixture, "img:1", ScriptedLLM([]), tmp_path / "s", staging=tmp_path / "st")
    assert gr.repair_rounds == 0  # 未开跑时为 0，不抛 AttributeError


def test_lock_contention(vm, tmp_path):
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    store = tmp_path / "store"
    lock = TaskLock(store / f"{TASK.task_id}.lock")
    assert lock.acquire()
    try:
        gr = GovernedRunner(TASK, fixture, "img:1", ScriptedLLM([]), store, staging=staging)
        with pytest.raises(RuntimeError, match="task lock held"):
            gr.run(TASK.issue_text)
    finally:
        lock.release()


# ---- 出卷缝（vibe coding）：标尺现场制造 → 注入 F2P → 三态裁决 ----

import litmus.exam as exam_mod
from litmus.exam import ExamOracle

EXAM_F2P = ["tests/test_exam.py::test_basic", "tests/test_exam.py::test_blank_fold"]
GOOD_EXAM = (
    '"""exam."""\n'
    "from minidate import is_leap\n\n\n"
    "def test_century():\n"
    "    assert not is_leap(1900)\n\n\n"
    "def test_div400():\n"
    "    assert is_leap(2000)\n"
)
def _exam_task() -> TaskInstance:
    """vibe 任务工厂：spec-only 任务（fail_to_pass 空 = 标尺缺位，待出卷）。"""
    return TaskInstance(
        task_id="gov-exam-001",
        repo_url="fixture://inline",
        base_commit="baseline",
        issue_text="实现 minidate 的世纪年规则。",
        test_patch="exam:generated",
        fail_to_pass=[],
        pass_to_pass=[],
    )


def test_exam_success_wires_f2p_and_mutation_box(vm, tmp_path, monkeypatch):
    """出卷成功 → F2P 注入 + 考卷回填 mutation box + 六态照常走到 DONE-pass。"""
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    store = tmp_path / "store"

    # exam 模块的执行缝替身：骨架红（buggy core）/ 实现绿 / 变异被杀
    def exam_run(task_id, image, targets="tests", timeout=600):
        if task_id.endswith("-skeleton"):
            return TestRunResult(
                tests=[TestOutcome(name=n, outcome="fail") for n in EXAM_F2P], exit_code=1
            )
        if task_id.endswith("-examimpl"):
            return TestRunResult(tests=[], exit_code=0)
        if task_id.endswith("-exammut"):
            return TestRunResult(tests=[], exit_code=1)
        raise AssertionError(task_id)

    monkeypatch.setattr(exam_mod, "run_pytest_hardened", exam_run)
    monkeypatch.setattr(exam_mod, "put_dir", lambda local, task_id: "~/ws")
    pushed: list[str] = []
    monkeypatch.setattr(gov, "put_exam_file", lambda text, task_id: pushed.append(task_id))

    # VERIFY 主跑测替身：考卷用例按 core.py 是否含 400 判红绿（骨架红语义）
    def vibe_run(task_id, image, targets="tests", timeout=600):
        core = vm.files.get("minidate/core.py", b"").decode("utf-8")
        ok = "400" in core
        tests = [TestOutcome(name=n, outcome="pass" if ok else "fail") for n in EXAM_F2P]
        return TestRunResult(tests=tests, exit_code=0 if ok else 1, artifact="/ws/x")

    monkeypatch.setattr(gov, "run_pytest_hardened", vibe_run)

    class ExamLLM:
        prompts: list = []  # noqa: RUF012 —— 类属性收集器（测试替身，非数据类字段）

        def chat(self, messages, **_kw):
            ExamLLM.prompts.append(messages[-1]["content"])
            return LLMResponse(content=GOOD_EXAM)

    exam_box: dict[str, str] = {}
    task = _exam_task()
    oracle = ExamOracle(
        ExamLLM(), task.task_id, "img:1", fixture, staging,
        spec=task.issue_text, max_attempts=3, timeout=60,
    )
    gr = GovernedRunner(
        task, fixture, "img:1", ScriptedLLM(_pass_script(staging, fixture)), store,
        staging=staging, mutation_runner=lambda _s: False,  # 恒杀 → finish-gate 不降级
        exam=oracle, on_exam_ready=lambda text: exam_box.__setitem__("tests/test_exam.py", text),
    )
    gr.run(task.issue_text)

    events = StateStore(store).replay(task.task_id)
    exam_events = [e for e in events if e.action == "exam"]
    assert len(exam_events) == 1 and exam_events[0].payload["ok"] is True
    assert gr.active_f2p == EXAM_F2P  # 标尺注入（骨架红 = F2P 语义），落在 runner 实例
    assert task.fail_to_pass == []  # 绝不回写共用 task（跨轮串场会致下一轮零收集）
    assert exam_box["tests/test_exam.py"].strip() == GOOD_EXAM.strip()  # 考卷回填变异关
    assert pushed == [task.task_id]  # 考卷推主工作区（重推次数 ≥ VERIFY 轮数）
    assert ExamLLM.prompts and "出题纪律" in ExamLLM.prompts[0]
    done = [e for e in events if e.state == "DONE"][-1]
    assert done.payload["verdict"] == "pass"


def test_exam_f2p_stays_on_runner_and_never_leaks_into_shared_task(vm, tmp_path):
    """回归：出卷标尺只落 runner 实例字段。

    同一个 Task 对象被重复实验复用（注册表里的实例）——旧实现把考卷 F2P 回写
    task.fail_to_pass，第二轮起出卷缝被"标尺已存在"跳过，而新工作区里没有考卷
    文件，pytest 对不存在的用例名报 usage error(4) → 零收集 → unknown → 白烧预算。
    """
    fixture = _make_fixture(tmp_path)
    task = _exam_task()

    class FakeExam:
        def make(self):
            return SimpleNamespace(
                ok=True, exam_text="def test_x():\n    assert True\n",
                attempts=[], reason=None, fail_to_pass=list(EXAM_F2P),
            )

    r1 = GovernedRunner(
        task, fixture, "img:1", ScriptedLLM([]), tmp_path / "s1",
        staging=tmp_path / "st1", exam=FakeExam(),
    )
    r1._make_exam(1)
    assert r1.active_f2p == EXAM_F2P
    assert task.fail_to_pass == []  # 不回写共用 task

    r2 = GovernedRunner(
        task, fixture, "img:1", ScriptedLLM([]), tmp_path / "s2",
        staging=tmp_path / "st2", exam=FakeExam(),
    )
    assert r2.active_f2p == []  # 新任务次标尺缺位 → 会重新出卷（不复用上一轮的用例名）


def test_exam_f2p_stays_on_runner_and_never_leaks_into_shared_task(vm, tmp_path):
    """回归：出卷标尺只落 runner 实例字段。

    同一个 Task 对象被重复实验复用（注册表里的实例）——旧实现把考卷 F2P 回写
    task.fail_to_pass，第二轮起出卷缝被"标尺已存在"跳过，而新工作区里没有考卷
    文件，pytest 对不存在的用例名报 usage error(4) → 零收集 → unknown → 白烧预算。
    """
    fixture = _make_fixture(tmp_path)
    task = _exam_task()

    class FakeExam:
        def make(self):
            return SimpleNamespace(
                ok=True, exam_text="def test_x():\n    assert True\n",
                attempts=[], reason=None, fail_to_pass=list(EXAM_F2P),
            )

    r1 = GovernedRunner(
        task, fixture, "img:1", ScriptedLLM([]), tmp_path / "s1",
        staging=tmp_path / "st1", exam=FakeExam(),
    )
    r1._make_exam(1)
    assert r1.active_f2p == EXAM_F2P
    assert task.fail_to_pass == []  # 不回写共用 task

    r2 = GovernedRunner(
        task, fixture, "img:1", ScriptedLLM([]), tmp_path / "s2",
        staging=tmp_path / "st2", exam=FakeExam(),
    )
    assert r2.active_f2p == []  # 新任务次标尺缺位 → 会重新出卷（不复用上一轮的用例名）


def test_exam_exhausted_reports_unknown_and_never_retries(vm, tmp_path, monkeypatch):
    """出卷耗尽 → rule=exam-failed 的 unknown，后续轮不再重试，预算烧尽 ROLLBACK。"""
    fixture = _make_fixture(tmp_path)
    staging = tmp_path / "staging"
    store = tmp_path / "store"

    def exam_run(task_id, image, targets="tests", timeout=600):  # 骨架恒全绿 = 考卷无验收力
        if task_id.endswith("-skeleton"):
            return TestRunResult(tests=[TestOutcome(name="t", outcome="pass")], exit_code=0)
        raise AssertionError(task_id)

    monkeypatch.setattr(exam_mod, "run_pytest_hardened", exam_run)
    monkeypatch.setattr(exam_mod, "put_dir", lambda local, task_id: "~/ws")

    class ExamLLM:
        def __init__(self):
            self.prompts: list[str] = []

        def chat(self, messages, **_kw):
            self.prompts.append(messages[-1]["content"])
            return LLMResponse(content="def test_nothing():\n    assert True\n")

    exam_llm = ExamLLM()
    task = _exam_task()
    oracle = ExamOracle(
        exam_llm, task.task_id, "img:1", fixture, staging,
        spec=task.issue_text, max_attempts=3, timeout=60,
    )
    gr = GovernedRunner(
        task, fixture, "img:1",
        ScriptedLLM(_pass_script(staging, fixture) * 2),  # unknown→REPAIR 会再进一轮 EDIT
        store,
        staging=staging, max_repair_rounds=1,  # unknown → REPAIR 即预算烧尽 → ROLLBACK
        exam=oracle,
    )
    gr.run(task.issue_text)

    events = StateStore(store).replay(task.task_id)
    exam_events = [e for e in events if e.action == "exam"]
    assert len(exam_events) == 1  # 只出卷一次，耗尽后置位不再重试
    assert exam_events[0].payload["ok"] is False and len(exam_events[0].payload["attempts"]) == 3
    assert len(exam_llm.prompts) == 3  # 三次尝试全在账
    runs = [e for e in events if e.action == "run_tests" and e.phase == "committed"]
    assert runs and runs[-1].payload["rule"] == "exam-failed"
    assert runs[-1].payload["reported"] == "unknown"
    assert task.fail_to_pass == []  # 标尺没造出来，不得伪造
    assert gr.last_verdict is None or gr.last_verdict.outcome != "pass"

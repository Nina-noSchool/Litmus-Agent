"""任务执行器（T1.3）的端到端契约：mock LLM 下全状态机走通假任务。

三条路径全部走真事件流 + 真状态机（裁决注入）：
pass 直达 / fail→修补→pass / 预算烧尽→回滚。
DoD（规格 §7.5 T1.3）：端到端测试绿。
"""

from litmus.agent import Agent
from litmus.demo import ScriptedLLM
from litmus.events import StateStore
from litmus.llm import LLMResponse
from litmus.taskrunner import TaskRunner


def _turns(repair_cycles: int) -> list[LLMResponse]:
    """最小剧本：PLAN/LOCATE 各 1 回合（纯文本），每个 EDIT/TEST 循环 2 回合。"""
    turns = [
        LLMResponse(content="Plan: do the thing."),          # PLAN
        LLMResponse(content="Nothing to locate; proceeding."),  # LOCATE
    ]
    for round_no in range(repair_cycles + 1):
        turns.append(LLMResponse(content=f"edit round {round_no} done"))    # EDIT
        turns.append(LLMResponse(content=f"test round {round_no} done"))    # TEST
    return turns


def _runner(tmp_path, script, verify, max_repair_rounds: int = 3) -> tuple[TaskRunner, StateStore]:
    store = StateStore(tmp_path / "events")
    runner = TaskRunner(
        agent=Agent(llm=ScriptedLLM(script)),
        store=store,
        task_id="t1",
        verify=verify,
        max_repair_rounds=max_repair_rounds,
    )
    return runner, store


def _transitions(store, task_id: str) -> list[str]:
    return [
        e.state for e in store.replay(task_id) if e.action == "transition"
    ]


def test_pass_path_walks_the_full_machine(tmp_path):
    runner, store = _runner(tmp_path, _turns(0), verify=lambda: "pass")
    result = runner.run("fake task")

    assert runner.machine.state.value == "DONE"
    assert _transitions(store, "t1") == ["LOCATE", "EDIT", "TEST", "VERIFY", "DONE"]
    assert "edit round 0 done" in result
    # 审计链第一行是任务原文
    first = store.replay("t1")[0]
    assert first.action == "task_created"
    assert first.payload["task"] == "fake task"


def test_fail_then_repair_then_pass(tmp_path):
    verdicts = iter(["fail", "pass"])
    runner, store = _runner(tmp_path, _turns(1), verify=lambda: next(verdicts))
    runner.run("fake task")

    assert _transitions(store, "t1") == [
        "LOCATE", "EDIT", "TEST", "VERIFY",
        "REPAIR", "EDIT", "TEST", "VERIFY",   # 修补一轮后过闸
        "DONE",
    ]
    assert runner.repair_rounds == 1
    assert runner.machine.state.value == "DONE"


def test_budget_exhausted_rolls_back(tmp_path):
    """修补轮数烧尽：ROLLBACK 不是失败，是承诺的一部分（报告即终局）。"""
    runner, store = _runner(
        tmp_path, _turns(1), verify=lambda: "fail", max_repair_rounds=1
    )
    result = runner.run("fake task")

    assert _transitions(store, "t1") == [
        "LOCATE", "EDIT", "TEST", "VERIFY",
        "REPAIR", "EDIT", "TEST", "VERIFY",   # 唯一的一轮修补
        "REPAIR",                              # 第二次 fail：仍须先进 REPAIR（表拒绝 VERIFY→ROLLBACK 直达）
        "ROLLBACK", "DONE",                    # 预算在 REPAIR 态内裁决烧尽
    ]
    assert runner.repair_rounds == 1
    assert runner.machine.state.value == "DONE"
    assert "test round 1 done" in result  # 回滚报告 = 最后一条 TEST 输出


def test_transition_events_carry_state_payloads(tmp_path):
    runner, store = _runner(tmp_path, _turns(0), verify=lambda: "pass")
    runner.run("fake task")

    events = [e for e in store.replay("t1") if e.action == "transition"]
    verify_event = events[3]
    assert verify_event.state == "VERIFY"
    assert "test round 0" in verify_event.payload["test"]
    done_event = events[-1]
    assert done_event.payload["verdict"] == "pass"

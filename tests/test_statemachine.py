"""状态机（T1.2）的行为契约：转移表封闭、每转移必留账、重放可重建。

DoD（规格 §7.5 T1.2）：非法转移被拒（单测）；每转移产生事件（单测）。
"""

import pytest

from litmus.events import StateStore
from litmus.statemachine import IllegalTransition, State, StateMachine


def test_happy_path_writes_one_event_per_transition(tmp_path):
    store = StateStore(tmp_path)
    machine = StateMachine(store, "task-1")

    machine.transition(State.LOCATE)
    machine.transition(State.EDIT)
    machine.transition(State.TEST)
    machine.transition(State.VERIFY)

    events = [e for e in store.replay("task-1") if e.action == StateMachine.TRANSITION_ACTION]
    assert [e.state for e in events] == ["LOCATE", "EDIT", "TEST", "VERIFY"]
    assert all(e.phase == "committed" for e in events)
    assert machine.state == State.VERIFY


def test_illegal_transitions_are_rejected_and_leave_no_trace(tmp_path):
    store = StateStore(tmp_path)
    machine = StateMachine(store, "task-1")

    for illegal in (State.EDIT, State.TEST, State.REPAIR, State.ROLLBACK, State.DONE, State.PLAN):
        with pytest.raises(IllegalTransition):
            machine.transition(illegal)  # 从 PLAN 出发的全部非法目标

    # 拒绝发生在任何写入之前：流上一条事件都没有
    assert store.replay("task-1") == []
    assert machine.state == State.PLAN  # 内存状态也没动


def test_repair_loop_and_done_path(tmp_path):
    """VERIFY fail → REPAIR → EDIT → TEST → VERIFY → DONE：修补循环合法。"""
    store = StateStore(tmp_path)
    machine = StateMachine(store, "task-1")
    machine.transition(State.LOCATE)
    machine.transition(State.EDIT)
    machine.transition(State.TEST)
    machine.transition(State.VERIFY)

    machine.transition(State.REPAIR, payload={"failure_class": "edit_error"})
    machine.transition(State.EDIT)
    machine.transition(State.TEST)
    machine.transition(State.VERIFY, payload={"verdict": "pass"})
    machine.transition(State.DONE)

    assert machine.state == State.DONE
    events = [e for e in store.replay("task-1") if e.action == StateMachine.TRANSITION_ACTION]
    assert [e.state for e in events] == [
        "LOCATE", "EDIT", "TEST", "VERIFY", "REPAIR", "EDIT", "TEST", "VERIFY", "DONE",
    ]


def test_rollback_path_from_repair(tmp_path):
    """预算烧尽：REPAIR → ROLLBACK → DONE（回滚报告产出即终局）。"""
    store = StateStore(tmp_path)
    machine = StateMachine(store, "task-1")
    machine.transition(State.LOCATE)
    machine.transition(State.EDIT)
    machine.transition(State.TEST)
    machine.transition(State.VERIFY)
    machine.transition(State.REPAIR)
    machine.transition(State.ROLLBACK, payload={"reason": "budget_exhausted"})
    machine.transition(State.DONE)

    assert machine.state == State.DONE


def test_done_is_terminal(tmp_path):
    """终态无出口：DONE 之后任何转移都非法。"""
    store = StateStore(tmp_path)
    machine = StateMachine(store, "task-1", initial=State.DONE)
    for target in State:
        with pytest.raises(IllegalTransition):
            machine.transition(target)


def test_verify_cannot_skip_to_edit(tmp_path):
    """闸门裁决权：VERIFY 只能去 DONE 或 REPAIR，跳回 EDIT = 绕过闸门，拒绝。"""
    store = StateStore(tmp_path)
    machine = StateMachine(store, "task-1")
    machine.transition(State.LOCATE)
    machine.transition(State.EDIT)
    machine.transition(State.TEST)
    machine.transition(State.VERIFY)

    with pytest.raises(IllegalTransition):
        machine.transition(State.EDIT)
    assert machine.state == State.VERIFY


def test_replay_reconstructs_state_after_crash(tmp_path):
    """kill -9 接续（T1.1 语义）：重建的状态机从账面状态继续，合法性照常。"""
    store = StateStore(tmp_path)
    first = StateMachine(store, "task-1")
    first.transition(State.LOCATE)
    first.transition(State.EDIT)

    # 进程死了。新进程从事件流重建。
    second = StateMachine.from_store(store, "task-1")
    assert second.state == State.EDIT

    # 从 EDIT 出发的合法性判断与死前一致
    assert second.can(State.TEST)
    assert not second.can(State.DONE)
    second.transition(State.TEST)  # 序号由 store 接续，不重不漏

    third = StateMachine.from_store(store, "task-1")
    assert third.state == State.TEST


def test_non_state_target_is_rejected(tmp_path):
    store = StateStore(tmp_path)
    machine = StateMachine(store, "task-1")
    with pytest.raises(IllegalTransition):
        machine.transition("EDIT")  # type: ignore[arg-type]
    assert store.replay("task-1") == []

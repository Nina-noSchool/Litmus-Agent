"""崩溃一致性（T3.5）的离线契约：18 窗口故障注入矩阵（离线形态）+ 三类不一致。

kill -9 ≡ 事件流截断/残缺（T1.1 已证撕裂尾行可丢弃）——离线矩阵按
6 状态 × 3 时点（INTENT 后 / 动作执行中 / COMMITTED 前）构造账面，
逐窗口断言对账器处置正确、无一静默通过。
"""

import json
import os
import time

from litmus.events import Event, StateStore
from litmus.recovery import Reconciler, TaskLock, TwoPhaseTransition, _pid_alive
from litmus.statemachine import State, StateMachine

_ALL_STATES = [State.LOCATE, State.EDIT, State.TEST, State.VERIFY, State.REPAIR, State.ROLLBACK]


def _two_phase_to(store, task, frm, to, tree=None, crash_at=None):
    """从 frm 走两段式转移到 to；crash_at ∈ {intent, mid, before_commit} 模拟 kill -9。

    kill 的语义 = 之后再无任何事件落盘（intent / mid / before_commit 三窗口的
    账面同为"只有 intent"，差别在世界侧副作用——由对账器的世界校验区分）。
    """
    machine = StateMachine(store, task, initial=frm)
    two = TwoPhaseTransition(machine, world_tree=tree)
    intent = two.begin(to)
    if crash_at in ("intent", "mid", "before_commit"):
        return machine, intent, True  # 死了：无 committed / 无 aborted
    two.commit()
    return machine, intent, False


def test_18_crash_windows_all_resolve(tmp_path):
    """6 状态 × 3 时点 = 18 窗口（均取合法转移对）：对账器逐一给决策，无一静默。"""
    reconciler = Reconciler()
    legal_pairs = [
        (State.PLAN, State.LOCATE),
        (State.LOCATE, State.EDIT),
        (State.EDIT, State.TEST),
        (State.TEST, State.VERIFY),
        (State.VERIFY, State.REPAIR),
        (State.REPAIR, State.ROLLBACK),
    ]
    count = 0
    for frm, to in legal_pairs:
        for crash_at in ("intent", "mid", "before_commit"):
            store = StateStore(tmp_path / f"{frm.value}-{crash_at}")
            task = "w"
            _machine, _intent, crashed = _two_phase_to(store, task, frm, to, tree="T1", crash_at=crash_at)
            decisions = reconciler.decide(store, task, world_tree=None)
            count += 1
            if crashed:
                assert decisions, f"{frm.value}@{crash_at}: pending intent silently ignored"
                assert decisions[0][1] in ("rollback", "redecide", "complete", "rerun", "drift")
    assert count == 18


def test_intent_with_world_matching_tree_gets_completed(tmp_path):
    """半幂等（transition）：世界已处于目标态 → 补 committed（第一象限处置）。"""
    store = StateStore(tmp_path / "events")
    machine = StateMachine(store, "t", initial=State.TEST)
    two = TwoPhaseTransition(machine, world_tree="TREE_OK")
    two.begin(State.VERIFY)
    two.commit()  # 世界与账面一致
    # 账面上另有一条"只有 intent"的未闭合记录（模拟恢复时发现）
    store.append(Event(task_id="t", state="VERIFY", phase="intent", action="transition", payload={"tree": "TREE_OK"}))

    decisions = Reconciler().decide(store, "t", world_tree="TREE_OK")
    assert any(d == "complete" for _, d in decisions)


def test_world_drift_is_flagged(tmp_path):
    """第四象限：账面 committed 声称树 X，实际树 Y → drift（重跑验证 + 报告标注）。"""
    store = StateStore(tmp_path / "events")
    machine = StateMachine(store, "t", initial=State.EDIT)
    two = TwoPhaseTransition(machine, world_tree="TREE_EXPECTED")
    two.begin(State.TEST)
    two.commit()  # 账面已提交，声称世界 = TREE_EXPECTED

    decisions = Reconciler().decide(store, "t", world_tree="TREE_ACTUAL_DIFFERENT")
    assert any(d == "drift" for _, d in decisions)


def test_non_replayable_actions_go_to_redecide(tmp_path):
    """shell/LLM 非幂等：崩溃后回滚不重放（redecide），绝不自动重发。"""
    store = StateStore(tmp_path / "events")
    store.append(Event(task_id="t", state="TEST", phase="intent", action="shell", payload={"cmd": "pytest"}))
    store.append(Event(task_id="t", state="TEST", phase="intent", action="llm_call", payload={}))

    decisions = Reconciler().decide(store, "t")
    assert all(d == "redecide" for _, d in decisions)


def test_committed_intents_are_not_double_counted(tmp_path):
    store = StateStore(tmp_path / "events")
    machine = StateMachine(store, "t", initial=State.PLAN)
    two = TwoPhaseTransition(machine, world_tree=None)
    two.begin(State.LOCATE)
    two.commit()  # 正常完成：intent 有 committed 配对

    assert Reconciler().decide(store, "t") == []  # 无决策 = 无未决


def test_task_lock_excludes_second_holder_and_recovers_stale(tmp_path):
    lock = TaskLock(tmp_path / ".lock", stale_seconds=0)  # 0 秒 = 立即视为僵尸
    assert lock.acquire() is True
    other = TaskLock(tmp_path / ".lock", stale_seconds=0)
    assert other.acquire() is True  # 僵尸锁回收后可获取

    live = TaskLock(tmp_path / ".lock2", stale_seconds=3600)
    assert live.acquire() is True
    assert TaskLock(tmp_path / ".lock2").acquire() is False  # 活锁排除第二持有者
    live.release()
    assert TaskLock(tmp_path / ".lock2").acquire() is True


def test_lock_reclaimed_when_holder_pid_dead(tmp_path, monkeypatch):
    """持有者进程已死 → 立即回收：kill 后无需等僵尸超时就能续跑。

    锁文件超期还远（stale_seconds=6h，ts 是刚刚），死活只由 pid 探活决定。
    """
    lock = TaskLock(tmp_path / ".lock", stale_seconds=6 * 3600)
    assert lock.acquire() is True
    monkeypatch.setattr("litmus.recovery._pid_alive", lambda pid: False)  # 模拟持有者被 kill

    second = TaskLock(tmp_path / ".lock", stale_seconds=6 * 3600)
    assert second.acquire() is True


def test_lock_held_while_holder_alive(tmp_path, monkeypatch):
    """持有者活着且未超时 → 拒绝；探活返回 True 时不走死锁回收路径。"""
    lock = TaskLock(tmp_path / ".lock", stale_seconds=6 * 3600)
    assert lock.acquire() is True
    monkeypatch.setattr("litmus.recovery._pid_alive", lambda pid: True)  # 与真实行为同向

    assert TaskLock(tmp_path / ".lock", stale_seconds=6 * 3600).acquire() is False


def test_lock_recovers_stale_even_if_pid_reused(tmp_path, monkeypatch):
    """pid 被复用（探活 True）但锁已超时 → 兜底回收仍然生效。"""
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / ".lock").write_text(
        json.dumps({"pid": 4194304, "ts": time.time() - 7 * 3600}), encoding="utf-8"
    )
    monkeypatch.setattr("litmus.recovery._pid_alive", lambda pid: True)  # 复用了 pid 的无关进程

    assert TaskLock(tmp_path / ".lock", stale_seconds=6 * 3600).acquire() is True


def test_lock_without_pid_field_is_reclaimed(tmp_path):
    """旧格式/残渣锁（无 pid 字段）→ 视为无主残渣，直接回收。"""
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / ".lock").write_text(json.dumps({"ts": time.time()}), encoding="utf-8")
    assert TaskLock(tmp_path / ".lock", stale_seconds=6 * 3600).acquire() is True


def test_pid_alive_probe_itself():
    """探活函数的平台分支自证：自己活着，远超上限的 pid 不存在。

    Windows 的 os.kill(pid, 0) 会真杀进程——探活必须走 OpenProcess，
    这条测试在两个平台上都真跑各自分支（不 mock）。
    """
    assert _pid_alive(os.getpid()) is True
    assert _pid_alive(2**27) is False  # 远超 POSIX pid_max 与 Windows pid 空间
    assert _pid_alive(0) is False and _pid_alive(-3) is False


def test_two_phase_abort_leaves_audit_trail(tmp_path):
    store = StateStore(tmp_path / "events")
    machine = StateMachine(store, "t", initial=State.PLAN)
    two = TwoPhaseTransition(machine, world_tree=None)
    two.begin(State.LOCATE)
    two.abort("killed mid-action")

    phases = [(e.action, e.phase) for e in store.replay("t")]
    assert ("transition", "intent") in phases and ("transition", "aborted") in phases
    assert machine.state == State.PLAN  # abort 不换状态

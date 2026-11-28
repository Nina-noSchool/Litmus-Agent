"""可执行不变量注册表（ADR-037）的账本契约——合成事件流全覆盖，全离线。

覆盖面（对应注册表规则）：
- seq-monotonic：账面 seq 从 1 起严格连续；
- phase-enum：phase 封闭三态；
- two-phase-pairing：intent→committed/aborted 成对（committed 无 intent /
  重复 open intent 均违例）；单发 committed 动作（world/task_created）豁免；
- pass-needs-gate-run：DONE-pass 必须有闸门 run 支撑（无 run = 自述 pass 违例，
  OFF 臂疾病形态；no-test 口径的防作弊 pass 合法）；
- world-unique：world 记录至多一条；
- pending_intents：悬挂 intent 是信息不是违例；
- event_summary 接线：governed_runner 的人读摘要含不变量输出。
"""

from litmus.events import Event, StateStore
from litmus.governed_runner import event_summary
from litmus.invariants import INVARIANTS, pending_intents, run_checks


def _ev(seq, action, state=None, phase="committed", payload=None):
    return Event(seq=seq, task_id="t", action=action, state=state, phase=phase, payload=payload or {})


def _governed_stream():
    """一条合规范的治理流（六态 + run_tests + world）：全规则应通过。"""
    ev = [_ev(1, "task_created")]
    ev.append(_ev(2, "world", payload={"staging": "/s", "vm_dir": "~/v"}))
    seq = 3
    chain = ["PLAN", "LOCATE", "EDIT", "TEST", "VERIFY", "DONE"]
    for state in chain:
        ev.append(_ev(seq, "transition", state=state, phase="intent"))
        ev.append(_ev(seq + 1, "transition", state=state, phase="committed", payload={"verdict": "pass"} if state == "DONE" else None))
        seq += 2
        if state == "VERIFY":
            ev.append(_ev(seq, "run_tests", state="VERIFY", phase="intent"))
            ev.append(_ev(seq + 1, "run_tests", state="VERIFY", phase="committed",
                          payload={"verdict": "pass", "reported": "pass"}))
            seq += 2
    return ev


def test_clean_governed_stream_has_no_violations():
    ev = _governed_stream()
    assert run_checks(ev) == []
    assert pending_intents(ev) == []


def test_seq_monotonic_catches_gap_and_duplicate():
    ev = [_ev(1, "task_created"), _ev(3, "world"), _ev(3, "transition", state="PLAN", phase="intent")]
    msgs = [v.message for v in run_checks(ev)]
    assert any("expected seq 2" in m for m in msgs)


def test_phase_enum_catches_out_of_enum():
    ev = [_ev(1, "task_created", phase="weird")]
    assert any(v.rule == "phase-enum" for v in run_checks(ev))


def test_two_phase_pairing_violations():
    # committed 无 prior intent
    ev = [_ev(1, "transition", state="PLAN", phase="committed")]
    vs = run_checks(ev)
    assert any(v.rule == "two-phase-pairing" and "without prior intent" in v.message for v in vs)
    # intent 后重复 open
    ev2 = [
        _ev(1, "transition", state="EDIT", phase="intent"),
        _ev(2, "transition", state="EDIT", phase="intent"),
    ]
    vs2 = run_checks(ev2)
    assert any("duplicate intent" in v.message for v in vs2)


def test_pass_needs_gate_run_violations():
    # 自述 pass：DONE-pass 无任何闸门 run（OFF 臂疾病形态）
    ev = [_ev(1, "transition", state="DONE", phase="committed", payload={"verdict": "pass"})]
    vs = run_checks(ev)
    assert any(v.rule == "pass-needs-gate-run" and "self-claimed" in v.message for v in vs)
    # 最后闸门 run 是 fail 却 DONE-pass
    ev2 = [
        _ev(1, "run_tests", state="VERIFY", phase="committed", payload={"verdict": "fail"}),
        _ev(2, "transition", state="DONE", phase="committed", payload={"verdict": "pass"}),
    ]
    assert any("last gate run verdict='fail'" in v.message for v in run_checks(ev2))


def test_pass_needs_gate_run_no_test_mode_exempt():
    ev = [
        _ev(1, "run_tests", state="VERIFY", phase="intent"),
        _ev(2, "run_tests", state="VERIFY", phase="committed",
            payload={"verdict": "pass", "mode": "no-test"}),
        _ev(3, "transition", state="DONE", phase="intent"),
        _ev(4, "transition", state="DONE", phase="committed", payload={"verdict": "pass"}),
    ]
    assert run_checks(ev) == []  # no-test 口径的防作弊 pass 合法


def test_world_unique_violation():
    ev = [
        _ev(1, "world"),
        _ev(2, "world"),
    ]
    vs = run_checks(ev)
    assert any(v.rule == "world-unique" for v in vs)


def test_pending_intents_are_info_not_violation():
    ev = [_ev(1, "transition", state="EDIT", phase="intent")]  # 悬挂 intent（崩溃现场）
    vs = run_checks(ev)
    assert vs == []  # 配对未闭合不算违例——悬挂是对账器辖区，这里只报信息
    assert pending_intents(ev) == [(1, "EDIT", "transition")]


def test_registry_shape_and_determinism():
    assert len(INVARIANTS) >= 5
    ev = _governed_stream()
    a, b = run_checks(ev), run_checks(ev)
    assert a == b  # 纯函数：同一账本同一结果（事件级重放口径）


def test_event_summary_carries_invariant_lines(tmp_path):
    store = StateStore(tmp_path)
    for e in _governed_stream():
        e.task_id = "t-sum"
        store.append(e)
    lines = event_summary(tmp_path, "t-sum")
    assert any("invariants: ok" in l for l in lines)

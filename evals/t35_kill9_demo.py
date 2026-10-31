"""T3.5 主 DoD 演示：可现场演示的 kill-9 恢复案例。

流程（规格原文的演示脚本）：
  改代码（intent 落账 + 动作写文件）→ 强杀进程（os.kill = TerminateProcess，
  非优雅退出）→ 重启 → 读事件 → 对账（intent 无 committed，世界指纹匹配
  → complete）→ 补 committed → 可证明的最终状态。

父子进程两幕：phase1 被父进程真杀；phase2 在新进程里从事件流恢复。
世界 = 本地目录文件指纹（sha256 of 排序内容）。
"""

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORK = HERE.parent / "tasks" / "t35-kill9" / "world"
STORE = HERE.parent / "tasks" / "t35-kill9" / "events"
SELF = Path(__file__).resolve()
TASK = "k9"


def world_fingerprint() -> str:
    parts = []
    for f in sorted(WORK.rglob("*")):
        if f.is_file():
            parts.append(f.name + ":" + hashlib.sha256(f.read_bytes()).hexdigest())
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def child_phase1() -> None:
    """第一幕：改代码 → 记录目标态指纹 → begin intent → 挂起等强杀。

    intent 的 payload.tree = 动作完成后的世界指纹（目标态）——
    对账器据此判定"世界已处于目标态 → 补 committed"。
    """
    from litmus.events import StateStore
    from litmus.recovery import TwoPhaseTransition
    from litmus.statemachine import State, StateMachine

    store = StateStore(STORE)
    (WORK / "patched.py").write_text("VALUE = 42  # the fix\n", encoding="utf-8")  # 动作：改代码
    machine = StateMachine(store, TASK, initial=State.EDIT)
    two = TwoPhaseTransition(machine, world_tree=world_fingerprint())  # 目标态指纹
    two.begin(State.TEST)
    print("child: action applied, intent in ledger (target tree), sleeping until killed...", flush=True)
    time.sleep(30)  # 父进程在此窗口内强杀 —— commit 永远不会发生


def child_phase2() -> None:
    """第二幕：重启 → 读事件 → 对账 → 补 committed → 最终状态。"""
    from litmus.events import Event, StateStore
    from litmus.recovery import Reconciler
    from litmus.statemachine import State, StateMachine

    store = StateStore(STORE)
    machine = StateMachine(store, TASK, initial=State.EDIT)
    decisions = Reconciler().decide(store, TASK, world_tree=world_fingerprint())
    print(f"child2: reconcile -> {[(e.state, d) for e, d in decisions]}", flush=True)
    for event, decision in decisions:
        if decision == "complete":
            # 世界已处于目标态（指纹匹配）→ 补 committed（第一象限处置）
            store.append(Event(task_id=TASK, state=event.state, phase="committed",
                               action=event.action, payload=event.payload))
            machine.state = State(event.state)
    print(f"child2: final state={machine.state.value} world={world_fingerprint()[:16]}", flush=True)


def main() -> int:
    WORK.mkdir(parents=True, exist_ok=True)
    (WORK / "app.py").write_text("VALUE = 0  # buggy\n", encoding="utf-8")
    if STORE.exists():
        for f in STORE.glob("*.jsonl"):
            f.unlink()

    # 第一幕：真杀（os.kill = TerminateProcess，非优雅退出）
    env = dict(os.environ, PYTHONPATH=str(HERE.parent))
    child = subprocess.Popen([sys.executable, str(SELF), "phase1"], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    deadline = time.time() + 20
    saw_intent = False
    while time.time() < deadline and not saw_intent:
        try:
            saw_intent = any("intent" in f.read_text(encoding="utf-8") for f in STORE.glob("*.jsonl"))
        except OSError:
            pass
        time.sleep(0.2)
    assert saw_intent, "intent never landed"
    time.sleep(1.0)  # 确保动作（写文件）已发生、commit 未发生
    os.kill(child.pid, signal.SIGTERM)  # 强杀
    child.wait(timeout=10)
    print(f"[1] phase1 hard-killed (TerminateProcess on pid {child.pid})")

    # 第二幕：重启恢复
    out = subprocess.run([sys.executable, str(SELF), "phase2"], check=False, env=env,
                         capture_output=True, text=True, timeout=60)
    print(out.stdout.strip())
    assert "complete" in out.stdout, out.stdout[-300:] + out.stderr[-300:]

    artifact = {
        "task": "T3.5 kill-9 live demo",
        "kill": "TerminateProcess (non-graceful, mid-action)",
        "reconcile": "intent without committed + world fingerprint match -> complete",
        "final": "state advanced to committed, world proven by fingerprint",
    }
    (HERE / "fixtures" / "minidate" / "kill9-demo.json").write_text(
        json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")
    print("[2] artifact saved")
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "phase1":
        child_phase1()
    elif len(sys.argv) > 1 and sys.argv[1] == "phase2":
        child_phase2()
    else:
        sys.exit(main())

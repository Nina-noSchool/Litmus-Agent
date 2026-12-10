"""崩溃一致性（T3.5，规格 §3.9）——两段式动作、幂等表、对账器、任务锁。

四件套各自的职责：

1. **两段式转移**（StateMachine.begin/commit/abort）：有副作用的动作先写
   phase=intent，执行完写 committed，中途放弃写 aborted——审计链留下
   "意图"本身（§7.4-15）；
2. **对账器 Reconciler**：重启后重放事件流，对每条"有 intent 无 committed"
   的动作按**幂等表**处置；对已 committed 的转移核对世界指纹——
   **world_drift**（文件对但账说已提交/账说提交但文件不对）= 重跑验证 + 报告标注；
3. **动作幂等表**（§3.9 逐行）：patch 半幂等（world 校验定夺）；
   shell 非幂等（回滚不重放）；LLM 永不重放（从该状态重新决策）；
4. **任务锁**（§7.4-16）：PID + 启动时间；持有者死亡立即回收，超时兜底防 pid 复用。

崩溃语义：kill -9 等价于"事件流截断在任意字节"——T1.1 的撕裂尾行丢弃
保证流本身可读；本模块保证**流读出来的账与世界对得上**。
"""

import json
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

from .events import Event, StateStore
from .statemachine import State, StateMachine

# 动作幂等表（§3.9）：action 前缀 → 恢复策略
#   half_idempotent: 世界校验定夺（已生效→补 committed；未生效→重放；半途→回滚该轮）
#   non_replayable:  一律回滚到该轮起点，不重放（shell / LLM）
IDEMPOTENCY = {
    "apply_patch": "half_idempotent",
    "run_tests": "idempotent_rerun",
    "shell": "non_replayable",
    "llm_call": "non_replayable",
    "transition": "half_idempotent",
}

_LOCK_STALE_SECONDS = 6 * 3600  # 僵尸锁兜底：pid 被复用等无法判死的场景仍按超时回收


def _pid_alive(pid: int) -> bool:
    """探持有者进程是否存活。

    POSIX 用 os.kill(pid, 0)：0 号信号什么都不发，只做存在性检查——
    ProcessLookupError = 已死，PermissionError = 活着但无权发信号。
    Windows 的 os.kill 语义完全不同（sig 直接传给 TerminateProcess，
    os.kill(pid, 0) 会真的把进程杀掉），必须走 OpenProcess 探活。
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False  # 打不开 = 进程不存在（锁场景同用户进程，无权限分支可忽略）
        try:
            exit_code = ctypes.c_ulong()
            if k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return True  # 查询失败：保守当活，交给超时兜底
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class TaskLock:
    """任务锁（§7.4-16）：同一任务同时只有一个进程持有。

    回收判据两层：
    1. **持有者死亡立即回收**——锁里记了 pid，抢不到时先探活；
      进程被 kill -9 后 finally 不会执行，锁文件会残留，若只按时间判
      僵尸，重启续跑会被自己的旧锁挡住 6 小时；
    2. **超时兜底不变**——持有者活着但超过 stale_seconds 仍回收，
      防 pid 被复用时误判成活锁。
    """

    def __init__(self, lock_path: Path, stale_seconds: int = _LOCK_STALE_SECONDS):
        self._path = Path(lock_path)
        self._stale = stale_seconds

    # acquire: 原子创建锁文件；持有者已死或僵尸锁（超时）回收后重试一次
    def acquire(self) -> bool:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, json.dumps({"pid": os.getpid(), "ts": time.time()}).encode())
            os.close(fd)
            return True
        except FileExistsError:
            if self._reclaimable():
                self._path.unlink(missing_ok=True)
                return self.acquire()
            return False

    # _reclaimable: 锁可回收 = 读不出内容（无主残渣）或持有者已死；
    # 持有者活着时退回超时兜底——时间判断从"唯一判据"降级为"兜底"
    def _reclaimable(self) -> bool:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return True  # 锁文件损坏 = 无主残渣
        pid = data.get("pid")
        try:
            holder_alive = _pid_alive(int(pid)) if pid is not None else False
        except (TypeError, ValueError):
            holder_alive = False  # pid 字段缺失/非法 = 旧格式或残渣
        if holder_alive:
            return time.time() - data.get("ts", 0) > self._stale
        return True

    def release(self) -> None:
        self._path.unlink(missing_ok=True)


class Reconciler:
    """对账器：重放事件流 × 世界状态 → 逐动作的恢复决策。

    世界状态由调用方供给（worktree tree_hash / git status）——
    职责边界（§3.9）：控制状态归事件流，数据状态归世界；
    事件缺失≠动作未发生，事件完整≠动作成功。
    """

    # decide: 返回 [(event, decision)]——决策 ∈ complete / rollback / redecide / drift
    def decide(
        self,
        store: StateStore,
        task_id: str,
        world_tree: str | None = None,
        world_verifier: Callable[[], str] | None = None,
    ) -> list[tuple[Event, str]]:
        events = store.replay(task_id)
        decisions: list[tuple[Event, str]] = []

        # 配对：每条 intent 找它之后的同动作 committed/aborted
        committed_after: set[int] = set()
        for idx, event in enumerate(events):
            if event.phase in ("committed", "aborted"):
                for back in range(idx - 1, -1, -1):
                    if events[back].phase == "intent" and events[back].action == event.action:
                        committed_after.add(back)
                        break

        for idx, event in enumerate(events):
            if event.phase != "intent" or idx in committed_after:
                continue
            strategy = IDEMPOTENCY.get(event.action.split(":")[0], "non_replayable")
            if strategy == "half_idempotent":
                # 世界校验定夺：世界已处于目标态 → 补 committed；否则回滚该轮
                expected = event.payload.get("tree")
                if world_tree is not None and expected and world_tree == expected:
                    decisions.append((event, "complete"))
                else:
                    decisions.append((event, "rollback"))
            elif strategy == "idempotent_rerun":
                decisions.append((event, "rerun"))
            else:
                decisions.append((event, "redecide"))  # shell/LLM：回滚不重放

        # world_drift（第四象限）：最后一条 committed 转移声称的树 ≠ 实际树
        committed_transitions = [e for e in events if e.action == "transition" and e.phase == "committed"]
        if world_tree is not None and committed_transitions:
            last = committed_transitions[-1]
            expected = last.payload.get("tree")
            if expected and world_tree != expected:
                decisions.append((last, "drift"))
        return decisions


# extend_two_phase: 给 StateMachine 挂两段式能力（避免改其源码——组合优于侵入）
class TwoPhaseTransition:
    """begin → (执行动作) → commit / abort。begin 落 intent，commit 落 committed
    并把目标 state 记入 payload.tree（世界指纹），对账器的世界校验以此为准。"""

    def __init__(self, machine: StateMachine, world_tree: str | None = None):
        self._machine = machine
        self._world_tree = world_tree
        self.intent: Event | None = None

    # begin: 先落 intent（phase=intent）——不改变 machine.state（状态换在 commit）
    def begin(self, to: State) -> Event:
        if not self._machine.can(to):
            from .statemachine import IllegalTransition

            raise IllegalTransition(f"illegal transition {self._machine.state.value} -> {to.value}")
        self.intent = Event(
            task_id=self._machine.task_id,
            state=to.value,
            phase="intent",
            action=StateMachine.TRANSITION_ACTION,
            payload={"tree": self._world_tree} if self._world_tree else {},
        )
        self._machine.store.append(self.intent)
        return self.intent

    # commit: 动作执行成功 → committed + 才换内存状态
    def commit(self) -> Event:
        assert self.intent is not None, "begin first"
        event = Event(
            task_id=self._machine.task_id,
            state=self.intent.state,
            phase="committed",
            action=StateMachine.TRANSITION_ACTION,
            payload=self.intent.payload,
        )
        self._machine.store.append(event)
        self._machine.state = State(self.intent.state)
        self.intent = None
        return event

    # abort: 中途放弃 → aborted（账面留痕，恢复时按幂等表回滚）
    def abort(self, reason: str) -> Event:
        assert self.intent is not None, "begin first"
        event = Event(
            task_id=self._machine.task_id,
            state=self.intent.state,
            phase="aborted",
            action=StateMachine.TRANSITION_ACTION,
            payload={"reason": reason},
        )
        self._machine.store.append(event)
        self.intent = None
        return event



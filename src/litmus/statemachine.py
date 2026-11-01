"""显式状态机（T1.2，规格 §3.1）——六状态转移表 + 转移先落盘。

上游 agent loop 是一个隐式 while 循环：状态散落在函数调用栈里，
进程一死什么都不剩。状态机把"任务进行到哪"变成**显式状态**：

    PLAN → LOCATE → EDIT → TEST → VERIFY
              ↑                ↘ fail/unknown → REPAIR → EDIT（修补循环）
              └── 每条转移先写事件，再更新内存 ←── REPAIR → ROLLBACK → DONE

三条纪律（全部可单测）：

1. **转移表封闭**：只有 §3.1 表里列出的转移合法，其余一律拒绝——
   非法转移不写任何事件（拒绝不留痕，因为什么都没发生）；
2. **先落盘后换状态**：转移事件 fsync 成功才更新内存状态——崩溃在
   两者之间，重放恢复出的是"已落账"的状态，不是内存里的幻影；
3. **重放可重建**：from_store 从事件流重放出当前状态（T1.1 的
   kill -9 恢复语义在这里接续：账面到哪，状态机就从哪继续）。

DONE 是终态（pass 达成或回滚报告产出），没有出口。
REPAIR 的修补轮数/token/墙钟三重预算是运行时（任务执行器）的职责，
转移表只管拓扑合法——预算烧尽该走 REPAIR→ROLLBACK，由调用方决定。
"""

from enum import Enum

from .events import Event, StateStore


class State(str, Enum):
    """六状态 + 终态。值即事件流里 state 字段的取值。"""

    PLAN = "PLAN"        # 读任务，产出修复计划
    LOCATE = "LOCATE"    # 定位候选文件
    EDIT = "EDIT"        # 生成并应用补丁（上游 loop 在此降级为工具执行器）
    TEST = "TEST"        # 跑测试
    VERIFY = "VERIFY"    # 验证闸门（三态裁决，M2 落地）
    REPAIR = "REPAIR"    # fail/unknown 后的定向修补
    ROLLBACK = "ROLLBACK"  # 预算耗尽/不可修复：撤销全部变更
    DONE = "DONE"        # 终态：修复通过，或回滚报告已产出


# 合法转移表：§3.1 的"退出到"列逐行翻译。查表不在表内 = 非法。
_TRANSITIONS: dict[State, frozenset[State]] = {
    State.PLAN: frozenset({State.LOCATE}),
    State.LOCATE: frozenset({State.EDIT}),
    State.EDIT: frozenset({State.TEST}),
    State.TEST: frozenset({State.VERIFY}),
    State.VERIFY: frozenset({State.DONE, State.REPAIR}),  # pass→完成 / fail·unknown→修补
    State.REPAIR: frozenset({State.EDIT, State.ROLLBACK}),  # 定向修补 / 预算烧尽
    State.ROLLBACK: frozenset({State.DONE}),  # 回滚报告产出即终局
    State.DONE: frozenset(),  # 终态无出口
}


class IllegalTransition(ValueError):
    """非法状态转移。流上无痕——拒绝发生在任何写入之前。"""


class StateMachine:
    """包装 StateStore 的任务状态机：转移即事件，事件即真相。"""

    TRANSITION_ACTION = "transition"  # 转移事件在流里的 action 名

    # __init__: 绑定存储与任务流；初始状态默认 PLAN
    def __init__(self, store: StateStore, task_id: str, initial: State = State.PLAN):
        self.store = store
        self.task_id = task_id
        self.state = initial

    # from_store: 重放恢复——从事件流重建当前状态（kill -9 后从这里继续）。
    # 只认 committed：intent/aborted 不是账面状态（T3.5 两段式语义）——崩溃
    # 留在 begin/commit 之间的 intent 先由对账器处置，这里读到的才是真账
    @classmethod
    def from_store(cls, store: StateStore, task_id: str) -> "StateMachine":
        machine = cls(store, task_id)
        transitions = [
            e
            for e in store.replay(task_id)
            if e.action == cls.TRANSITION_ACTION and e.phase == "committed"
        ]
        if transitions:
            machine.state = State(transitions[-1].state)
        return machine

    # can: 查转移表——合法与否的唯一判据
    def can(self, to: State) -> bool:
        return to in _TRANSITIONS[self.state]

    # transition: 校验 → 事件落盘（fsync）→ 才更新内存状态
    def transition(self, to: State, payload: dict | None = None) -> Event:
        """执行一次状态转移。非法转移抛 IllegalTransition，流上无痕。"""
        if not isinstance(to, State):
            raise IllegalTransition(f"target must be a State, got {to!r}")
        if not self.can(to):
            raise IllegalTransition(f"illegal transition {self.state.value} -> {to.value}")

        event = Event(
            task_id=self.task_id,
            state=to.value,
            action=self.TRANSITION_ACTION,
            payload=payload or {},
        )
        self.store.append(event)  # append 内部 fsync：返回即已落盘
        self.state = to  # 落账成功才换状态——崩溃在两者之间，重放见账不见幻影
        return event

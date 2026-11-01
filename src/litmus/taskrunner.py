"""任务执行器（T1.3/T3.2，规格 §7.5）——状态机驱动的任务主干，Litmus 编排层的种子。

上游 agent.chat 是"一条消息跑到底"的隐式循环；本模块把它**按状态切片**：
每个状态驱动一次 chat（上游 loop 降级为状态内的工具执行器），状态间的
转移由状态机记账（先落盘后换状态，T1.2）。流程：

    task_created → PLAN(出计划) → LOCATE(定位) → EDIT(改) → TEST(测)
        → VERIFY(裁决) ─┬─ pass → DONE
                        ├─ fail/unknown → REPAIR → EDIT（修补循环，≤N 轮）
                        └─ 预算烧尽 → ROLLBACK → DONE（回滚报告即终局）

断点续跑（T3.2）：进程死在任何状态，`resume` 从事件流重建状态机
（账面到哪就从哪继续），`run_remaining` 按 stage 跳过已完成的阶段——
修补轮数也从事件流重放计数。**进程死了，账没死。**

裁决函数 `verify` 是注入点：T1.3 用 mock（demo 恒 pass / 测试脚本化），
M2 起换成真正的三态闸门——执行器不关心裁决从哪来，只消费它的结论。
面向模型的提示词（"Apply the fix now." 等）保持英文（ADR-016：模型可见
字符串不译）。
"""

from .agent import Agent
from .events import Event, StateStore
from .statemachine import State, StateMachine


# _clip: 把工具/模型输出截成事件负载里的一行摘要（事件是账目不是垃圾场）
def _clip(text: str, limit: int = 160) -> str:
    flat = " ".join(text.split())
    return flat[:limit]


# 阶段提示词（英文，ADR-016）；stage_prompts 可按阶段覆盖——组装根在此注入
# repo map（LOCATE）与风格档案（EDIT），见 governed_runner.py（T6.2 前置第零步）
_STAGE_PROMPTS = {
    "locate": "Locate the files relevant to this task.",
    "edit": "Apply the fix now.",
    "test": "Run the tests now.",
}


class TaskRunner:
    """一个任务 = 一条事件流 + 一台状态机 + 一个上游 agent。"""

    # __init__: verify 为注入的裁决函数（返回 "pass"/"fail"/"unknown"）
    def __init__(
        self,
        agent: Agent,
        store: StateStore,
        task_id: str,
        verify=None,
        max_repair_rounds: int = 3,
        *,
        stage_prompts: dict[str, str] | None = None,
        on_state=None,
        rollback=None,
    ):
        self.agent = agent
        self.store = store
        self.task_id = task_id
        self.machine = StateMachine(store, task_id)  # 初始即 PLAN
        # verify 三态：callable（注入）/ 常量字符串（"pass" 等）/ None（默认放行）
        self._verify = verify if callable(verify) else (lambda v=verify: v if v is not None else "pass")
        self.max_repair_rounds = max_repair_rounds
        self.repair_rounds = 0
        self._last_edit = "done"
        self._last_test = "rolled back"
        # 组装根接缝（ADR-019）：阶段提示词覆盖 / 状态边界回调 / 回滚执行器——
        # 全部可选，缺省行为与原版逐字一致
        self._prompts = {**_STAGE_PROMPTS, **(stage_prompts or {})}
        self._on_state = on_state
        self._rollback = rollback

    # _transition: 统一转移出口——落账后触发 on_state（组装根在此做状态边界
    # 压缩与 freshness 闸门）；转移本身仍是先落盘后换状态（T1.2 纪律不变）
    def _transition(self, to: State, payload: dict | None = None):
        event = self.machine.transition(to, payload)
        if self._on_state is not None:
            self._on_state(to, payload or {})
        return event

    @property
    def last_edit(self) -> str:
        """最近一轮 EDIT 的产出摘要（组装根取它做 REPAIR 边界的已试方案账）。"""
        return self._last_edit

    # resume: 断点续跑入口（T3.2）——状态机账面到哪，就从哪继续；
    # 修补轮数从事件流重放计数（进程死了，账没死）
    @classmethod
    def resume(
        cls,
        agent: Agent,
        store: StateStore,
        task_id: str,
        verify=None,
        max_repair_rounds: int = 3,
        *,
        stage_prompts: dict[str, str] | None = None,
        on_state=None,
        rollback=None,
    ) -> "TaskRunner":
        runner = cls(
            agent, store, task_id, verify=verify, max_repair_rounds=max_repair_rounds,
            stage_prompts=stage_prompts, on_state=on_state, rollback=rollback,
        )
        runner.machine = StateMachine.from_store(store, task_id)
        # 修补轮数只数 committed：悬挂 intent 不是已发生的修补（对账器先行处置）
        runner.repair_rounds = sum(
            1
            for e in store.replay(task_id)
            if e.action == StateMachine.TRANSITION_ACTION
            and e.phase == "committed"
            and e.state == State.REPAIR.value
        )
        return runner

    # run: 全新任务（PLAN 起）。断点续跑场景用 resume + run_remaining
    def run(self, task: str) -> str:
        # 立户头：任务原文进账，审计链从此有第一行
        self.store.append(Event(task_id=self.task_id, action="task_created", payload={"task": task}))
        return self.run_remaining(task)

    # run_remaining: 按当前账面状态续跑至终局——每个 stage 先查状态再干活，
    # 已完成的阶段（前一个进程留下的）直接跳过
    def run_remaining(self, task: str) -> str:
        if self.machine.state == State.PLAN:
            plan = self.agent.chat(task)
            self._transition(State.LOCATE, payload={"plan": _clip(plan)})

        if self.machine.state == State.LOCATE:
            located = self.agent.chat(self._prompts["locate"])
            self._transition(State.EDIT, payload={"located": _clip(located)})

        # EDIT → TEST → VERIFY：修补循环（可从 EDIT/TEST/VERIFY/REPAIR 任意态进入）
        while True:
            if self.machine.state == State.EDIT:
                self._last_edit = self.agent.chat(self._prompts["edit"])
                self._transition(State.TEST, payload={"edit": _clip(self._last_edit)})

            if self.machine.state == State.TEST:
                self._last_test = self.agent.chat(self._prompts["test"])
                self._transition(State.VERIFY, payload={"test": _clip(self._last_test)})

            verdict = self._verify()
            if verdict == "pass":
                self._transition(
                    State.DONE, payload={"verdict": "pass", "repair_rounds": self.repair_rounds}
                )
                return self._last_edit

            # fail/unknown 一律先进 REPAIR（§3.1：VERIFY 的唯一 fail 出口）；
            # 预算耗尽在 REPAIR 态内裁决——转移表拒绝 VERIFY→ROLLBACK 直达
            self._transition(
                State.REPAIR, payload={"verdict": verdict, "rounds_used": self.repair_rounds}
            )
            if self.repair_rounds >= self.max_repair_rounds:
                # 预算烧尽：回滚不是失败，是承诺的一部分（报告即终局）
                self._transition(
                    State.ROLLBACK,
                    payload={"reason": "budget_exhausted", "last_verdict": verdict},
                )
                report = self._rollback() if self._rollback is not None else "rollback executor not wired"
                self._transition(
                    State.DONE, payload={"verdict": "rolled_back", "rollback": _clip(str(report))}
                )
                return self._last_test

            self._transition(State.EDIT)
            self.repair_rounds += 1

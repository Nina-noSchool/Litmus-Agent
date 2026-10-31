"""断点续跑（T3.2）的离线契约：进程死在任意状态，resume 从账面继续到终局。

崩溃语义建模：外部杀进程时，verify（裁决）永不返回——用注入的 verify
抛 Killed 模拟。事件流是唯一真相：状态、修补轮数全部从账面重建。
"""

from litmus.agent import Agent
from litmus.demo import ScriptedLLM
from litmus.events import StateStore
from litmus.llm import LLMResponse
from litmus.statemachine import State
from litmus.taskrunner import TaskRunner


class Killed(Exception):
    """外部杀进程：裁决永不返回。"""


def _script_for(chats: int) -> list[LLMResponse]:
    """每个 chat 一回合（纯文本即可推进状态机）。"""
    return [LLMResponse(content=f"turn {i}") for i in range(chats)]


def _runner(store, script, verdict=None):
    def _verify():
        if isinstance(verdict, list):
            item = verdict.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return verdict

    return TaskRunner(
        agent=Agent(llm=ScriptedLLM(script)),
        store=store,
        task_id="t",
        verify=_verify,
    )


def _transitions(store):
    return [e.state for e in store.replay("t") if e.action == "transition"]


def test_resume_from_verify_crash_completes_task(tmp_path):
    """死在 VERIFY（裁决夜）：resume 决定裁决并走到 DONE。"""
    store = StateStore(tmp_path / "events")
    first = _runner(store, _script_for(4), [Killed()])  # 第 4 次 chat 后死于裁决
    try:
        first.run("fake task")
    except Killed:
        pass
    assert first.machine.state == State.VERIFY  # 账面停在 VERIFY

    second = TaskRunner.resume(
        Agent(llm=ScriptedLLM([LLMResponse(content="post-resume turn")])),
        store, "t", verify="pass",
    )
    assert second.machine.state == State.VERIFY  # 账面重建
    second.run_remaining("fake task")

    assert second.machine.state == State.DONE
    assert _transitions(store) == ["LOCATE", "EDIT", "TEST", "VERIFY", "DONE"]


def test_resume_mid_repair_preserves_rounds(tmp_path):
    """修补循环中死亡：resume 后轮数从账面延续（不重置、不超发）。"""
    store = StateStore(tmp_path / "events")
    first = _runner(store, _script_for(6), ["fail", Killed()])  # 第 2 次裁决夜死亡
    try:
        first.run("fake task")
    except Killed:
        pass
    assert first.repair_rounds == 1  # 第一轮修补已记账
    assert first.machine.state == State.VERIFY

    second = TaskRunner.resume(
        Agent(llm=ScriptedLLM([LLMResponse(content="resume turn")])),
        store, "t", verify="pass",
    )
    assert second.repair_rounds == 1  # 从账面重放重建
    second.run_remaining("fake task")

    assert second.machine.state == State.DONE
    assert _transitions(store) == [
        "LOCATE", "EDIT", "TEST", "VERIFY",
        "REPAIR", "EDIT", "TEST", "VERIFY",
        "DONE",
    ]


def test_full_run_unchanged_after_refactor(tmp_path):
    """回归保护：refactor 后 run() 的行为与 T1.3 契约完全一致。"""
    store = StateStore(tmp_path / "events")
    runner = _runner(store, _script_for(4), "pass")
    result = runner.run("fake task")

    assert runner.machine.state == State.DONE
    assert _transitions(store) == ["LOCATE", "EDIT", "TEST", "VERIFY", "DONE"]
    assert result == "turn 2"  # EDIT 回合的正文

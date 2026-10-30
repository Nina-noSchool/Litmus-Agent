"""离线脚本化演示：不需要 API key 就能看**状态机驱动**的完整任务（T1.3）。

与上游的差别：不再是"一条消息跑到底"，而是 TaskRunner 按状态切片——
PLAN 出计划 → LOCATE 定位 → EDIT 写码 → TEST 跑测 → VERIFY 裁决 →
DONE，每条转移先落事件流（临时目录里可翻 JSONL 账本）。

适用于演示、截图，以及作为"状态机 + 事件流 + 上游循环"三件套的
端到端冒烟测试。
"""

import tempfile
from pathlib import Path

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table

from .agent import Agent
from .events import StateStore
from .llm import LLMResponse, ToolCall
from .taskrunner import TaskRunner

console = Console()


class ScriptedLLM:
    """用于演示与冒烟测试的确定性离线 LLM。

    按序回放一组 LLMResponse，每次 chat() 消耗一条，并把该轮内容
    通过 on_token 流式吐出去。轮次用尽即报错，而不是静默挂起，
    这样循环一旦坏掉会立刻暴露。
    """

    total_prompt_tokens = 0
    total_completion_tokens = 0
    estimated_cost = None  # REPL 的 /tokens 会从 LLM 上读它

    # __init__: 保存脚本化回合列表与模型名
    def __init__(self, script: list[LLMResponse], model: str = "scripted-demo"):
        self._turns = list(script)
        self.model = model

    # chat: 弹出下一条脚本化响应，并把正文经 on_token 流式吐出
    def chat(self, messages, tools=None, on_token=None, on_reasoning=None) -> LLMResponse:
        if not self._turns:
            raise RuntimeError("ScriptedLLM ran out of turns")
        resp = self._turns.pop(0)
        if on_token and resp.content:
            on_token(resp.content)
        self.total_completion_tokens += len(resp.content.split())
        return resp

_TASK = (
    "Write a Python function `fib(n)` in fib.py returning the nth Fibonacci "
    "number, add a pytest file, then run the tests."
)


# _script: 按状态切片的演示剧本——每个状态一次 chat（带工具的回合后跟纯文本收尾回合）
def _script(workdir: Path) -> list[LLMResponse]:
    fib_py = (
        "def fib(n):\n"
        "    if n < 2:\n"
        "        return n\n"
        "    a, b = 0, 1\n"
        "    for _ in range(2, n + 1):\n"
        "        a, b = b, a + b\n"
        "    return b\n"
    )
    test_py = (
        "from fib import fib\n"
        "\n"
        "def test_fib():\n"
        "    assert fib(0) == 0\n"
        "    assert fib(1) == 1\n"
        "    assert fib(10) == 55\n"
    )
    return [
        # PLAN：纯文本计划（循环唯一正常出口）
        LLMResponse(content="Plan: create fib.py with an iterative implementation, "
                            "add a pytest file covering base cases and fib(10), then run it."),
        # LOCATE：看一眼工作目录（bash 工具）
        LLMResponse(content="Let me look at the working directory first.",
                    tool_calls=[ToolCall(id="c1", name="bash", arguments={"command": f"ls -la {workdir}"})]),
        LLMResponse(content="The directory is empty — nothing to locate; I will create both files."),
        # EDIT：两个写文件调用进并行批（FILE_MUTATION_LOCK 保证互斥）
        LLMResponse(content="Writing fib.py and its tests.",
                    tool_calls=[
                        ToolCall(id="c2", name="write_file", arguments={"file_path": str(workdir / "fib.py"), "content": fib_py}),
                        ToolCall(id="c3", name="write_file", arguments={"file_path": str(workdir / "test_fib.py"), "content": test_py}),
                    ]),
        LLMResponse(content="Both files are in place."),
        # TEST：跑测试
        LLMResponse(content="Running the tests.",
                    tool_calls=[ToolCall(id="c4", name="bash", arguments={"command": f"cd {workdir} && python -m pytest test_fib.py -q"})]),
        LLMResponse(content="All three assertions pass. `fib` is iterative, and the test covers the base cases plus fib(10) == 55."),
    ]


# run_demo: 状态机驱动跑完整个假任务，并打印事件流账本
def run_demo() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="litmus-demo-"))
    agent = Agent(llm=ScriptedLLM(_script(workdir)))
    store = StateStore(workdir / "events")

    console.print(Panel.fit(f"[bold]{_TASK}[/]", title="litmus demo (offline, state-machine driven)"))
    runner = TaskRunner(agent, store, task_id="demo-task")
    result = runner.run(_TASK)

    console.print(Panel.fit(Markdown(result), title="final"))
    table = Table(title="event stream (transitions)", show_lines=False)
    table.add_column("seq", justify="right")
    table.add_column("action")
    table.add_column("state", justify="center")
    for event in store.replay("demo-task"):
        table.add_row(str(event.seq), event.action, event.state or "-")
    console.print(table)
    console.print(f"[dim]workspace kept at {workdir}[/]")
    return 0

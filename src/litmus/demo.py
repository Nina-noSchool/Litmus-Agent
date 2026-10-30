"""离线脚本化演示：不需要 API key 就能看完整 agent 循环。

用 ScriptedLLM 把一个脚本化任务跑过真实的 Agent 循环，于是"思考 ->
工具调用 -> 观察"这一轮会像面对真实模型那样呈现出来。适用于演示、
截图，以及作为循环的冒烟测试。
"""

import tempfile
from pathlib import Path

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel

from .agent import Agent
from .cli import _brief
from .llm import LLMResponse, ToolCall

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


# _script: 编排一段演示用剧本：写文件、加测试、跑测试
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
        LLMResponse(
            content="I'll write fib.py with an iterative implementation.",
            tool_calls=[ToolCall(id="c1", name="write_file", arguments={"file_path": str(workdir / "fib.py"), "content": fib_py})],
        ),
        LLMResponse(
            content="Now the test file covering the base cases and fib(10).",
            tool_calls=[ToolCall(id="c2", name="write_file", arguments={"file_path": str(workdir / "test_fib.py"), "content": test_py})],
        ),
        LLMResponse(
            content="Running the tests.",
            tool_calls=[ToolCall(id="c3", name="bash", arguments={"command": f"cd {workdir} && python -m pytest test_fib.py -q"})],
        ),
        LLMResponse(
            content="All three assertions pass. `fib` is iterative, and the test covers the base cases plus fib(10) == 55."
        ),
    ]


# run_demo: 在临时目录用脚本化 LLM 跑完整 agent 循环并打印结果
def run_demo() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="litmus-demo-"))
    agent = Agent(llm=ScriptedLLM(_script(workdir)))

    console.print(Panel.fit(f"[bold]{_TASK}[/]", title="litmus demo (offline)"))
    result = agent.chat(
        _TASK,
        on_tool=lambda name, args: console.print(f"[cyan]tool:[/] {name} {_brief(args)}"),
    )
    console.print(Panel.fit(Markdown(result), title="final"))
    console.print(f"[dim]workspace kept at {workdir}[/]")
    return 0
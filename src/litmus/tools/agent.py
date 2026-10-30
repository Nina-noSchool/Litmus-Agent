"""派生子代理（受 Claude Code 的 AgentTool 启发，1397 行）。

思路：对于复杂子任务，派生一个拥有独立对话历史和工具访问权限的
代理。这让主代理可以把诸如"去研究这个代码库并汇报"的工作
委托出去，而不污染
它自己的上下文窗口。

子代理运行到结束，返回一段文本摘要。
"""

from typing import ClassVar

from .base import Tool


class AgentTool(Tool):
    name = "agent"
    description = (
        "Spawn a sub-agent to handle a complex sub-task independently. "
        "The sub-agent has its own context and tool access. Use this for: "
        "researching a codebase, implementing a multi-step change in isolation, "
        "or any task that would benefit from a fresh context window."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "task": {
                "type": "string",
                "description": "What the sub-agent should accomplish",
            },
        },
        "required": ["task"],
    }

    # 由 Agent.__init__ 在构造后设置
    _parent_agent = None

    # execute: 派生子代理执行子任务，返回截断的文本摘要
    def execute(self, task: str) -> str:
        if self._parent_agent is None:
            return "Error: agent tool not initialized (no parent agent)"

        # 在方法内 import 以避免循环依赖
        from ..agent import Agent

        parent = self._parent_agent
        sub = Agent(
            llm=parent.llm,
            tools=[t for t in parent.tools if t.name != "agent"],  # 不允许递归代理
            max_context_tokens=parent.context.max_tokens,
            max_rounds=20,
            # 子代理与父代理共用同一同意层与钩子（hooks）
            permission=parent.permission,
            hooks=parent.hooks,
        )

        # 子代理的失败以文本形式返回，绝不上抛给父代理
        # 子代理共享当前线程追踪的工作目录；返回时恢复它，确保
        # 子代理自身的 cd 不会泄漏进父代理的 shell 状态
        from .bash import get_tracked_cwd, set_tracked_cwd

        parent_cwd = get_tracked_cwd()
        try:
            result = sub.chat(task)
            # 截断过长结果，避免撑爆父代理的上下文
            if len(result) > 5000:
                result = result[:4500] + "\n... (sub-agent output truncated)"
            return f"[Sub-agent completed]\n{result}"
        except Exception as e:  # noqa: BLE001
            return f"Sub-agent error: {e}"
        finally:
            if get_tracked_cwd() != parent_cwd:
                set_tracked_cwd(parent_cwd)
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
        "Spawn a read-only exploration sub-agent with its own context window. "
        "It can read, grep and glob the workspace but CANNOT modify files "
        "(the main agent is the only writer). Use this to fan out parallel "
        "hypotheses — one sub-agent per independent assumption — then merge "
        "their findings and implement yourself. Results are truncated; keep "
        "each task focused on a single hypothesis."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "task": {
                "type": "string",
                "description": "One focused hypothesis or question to explore",
            },
        },
        "required": ["task"],
    }

    # 探索子代理的只读工具集（不变量 11，§7.4-11 EDIT 单写者）：并行子代理
    # 永不携带 edit/write/bash——staging 的写入归属链必须唯一，否则回滚
    # 证明的字节级语义被并行写者打断。收窄在子代理组装处完成，子代理
    # 想写也没有那件工具（结构约束，不是提示词请求）。
    READONLY_TOOLS = frozenset({"read_file", "grep", "glob"})

    # 由 Agent.__init__ 在构造后设置
    _parent_agent = None

    # execute: 派生子代理执行子任务，返回截断的文本摘要
    def execute(self, task: str) -> str:
        if self._parent_agent is None:
            return "Error: agent tool not initialized (no parent agent)"

        # 在方法内 import 以避免循环依赖
        from ..agent import Agent

        parent = self._parent_agent
        # 不变量 11（§7.4-11 EDIT 单写者）：子代理 = 只读探索者——工具子集
        # 收窄为 READONLY_TOOLS（read/grep/glob），并行子代理永不携带
        # edit/write/bash，staging 写入归属链保持唯一（收窄在组装处完成，
        # 子代理想写也没有那件工具——结构约束，不是提示词请求）
        sub = Agent(
            llm=parent.llm,
            tools=[t for t in parent.tools if t.name in self.READONLY_TOOLS],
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
"""核心 agent 循环。

这里是 litmus 的心脏。模式很简单：

    用户消息 -> LLM（带工具）-> 有工具调用？-> 执行 -> 回到循环
                            -> 纯文本回复？-> 返回给用户

它会一直循环，直到 LLM 回复纯文本（不带工具调用），
那表示它认为活干完了、可以回报了。
"""

import concurrent.futures
import inspect
import json
import re
import time

from .context import ContextManager, estimate_tokens
from .ctxgov import pytest_note
from .llm import LLM
from .permissions import Permission
from .prompt import PLAN_MODE_PROMPT, system_prompt
from .tools import ALL_TOOLS
from .tools.agent import AgentTool
from .tools.base import Tool
from .tools.todo import TodoWriteTool


class Agent:
    # __init__: 组装工具表、上下文管理器、system 提示等初始状态
    def __init__(
        self,
        llm: LLM,
        tools: list[Tool] | None = None,
        max_context_tokens: int = 128_000,
        max_rounds: int = 50,
        permission=None,
        hooks=None,
        system_extra: str = "",
        skill_index: str = "",
        project_rules: str = "",
        max_time: float | None = None,
        max_cost: float | None = None,
    ):
        self.llm = llm
        self.tools = tools if tools is not None else ALL_TOOLS
        self.permission = permission
        self.hooks = hooks
        self._tool_by_name = {t.name: t for t in self.tools}
        self.messages: list[dict] = []
        self.context = ContextManager(max_tokens=max_context_tokens)
        self.max_rounds = max_rounds
        # 时间与成本预算：None=不限制。按墙钟（会话开始至今）与累计估算费用
        # 封顶，任一超出即停；价格未知（estimated_cost None）时成本不拦。
        self.max_time = max_time
        self.max_cost = max_cost
        self._session_start = time.monotonic()
        self._system = system_prompt(self.tools)
        # ADR-041：项目规则（仓库自带 AGENTS.md，不可信数据）启动时拼一次；
        # 放在 skill 索引之前，让项目约定先于能力清单。同样不随 cd 重扫。
        if project_rules:
            self._system += "\n\n" + project_rules
        # ADR-040：skill 索引启动时算好一次并常驻 system；不随 bash cd 重扫，
        # 否则每轮前缀漂移会击穿 KV 缓存（ADR-034）
        if skill_index:
            self._system += "\n\n" + skill_index
        # N4（ADR-033）：用户追加的常驻指令段——每轮随 system 重注入
        if system_extra:
            self._system += "\n\n# User instructions\n" + system_extra
        self.plan_mode = False  # 由 /plan 切换；开启期间拒绝一切变更类工具

        # 接上子代理能力
        for t in self.tools:
            if isinstance(t, AgentTool):
                t._parent_agent = self

        self._todo = next((t for t in self.tools if isinstance(t, TodoWriteTool)), None)
        # 工具 schema 的 token 开销估算（ADR-030①）：schema 不在 messages 里
        # 但真实计入 prompt_tokens——校准的分母必须含它（一次性缓存）
        try:
            self._schema_tokens = estimate_tokens(
                [{"role": "system", "content": json.dumps(self._tool_schemas())}]
            )
        except (TypeError, ValueError):
            self._schema_tokens = 0

    # _full_messages: 把 system（+规划提示）与历史消息拼成发给模型的完整消息
    def _full_messages(self) -> list[dict]:
        system = self._system
        # plan 开关注入保留（切换罕见——一次 bust 可接受，ADR-034 边界）
        if self.plan_mode:
            system += "\n\n" + PLAN_MODE_PROMPT
        # 任务清单不再进 system（ADR-034：每轮重拼是最大缓存击穿源）——
        # todo 状态改经 todo_write 结果的 [system-reminder] 尾部追加，
        # 前缀自此会话稳定
        return [{"role": "system", "content": system}] + self.messages

    # _tool_schemas: 返回全部工具的函数定义 schema，供 LLM 了解可调用项
    def _tool_schemas(self) -> list[dict]:
        return [t.schema() for t in self.tools]

    # chat: 核心主循环——处理一条用户消息，可能含多轮 LLM/工具往返
    def chat(self, user_input: str, on_token=None, on_tool=None, on_reasoning=None) -> str:
        """处理一条用户消息。可能涉及多轮 LLM/工具往返。"""
        # 把用户消息加入上下文，并按需先压缩一轮以控制 token 量
        self.messages.append({"role": "user", "content": user_input})
        self.context.maybe_compress(self.messages, self.llm)

        # 在最多 max_rounds 轮内循环：LLM 与工具调用交替进行
        for _ in range(self.max_rounds):
            # 请求 LLM：送入完整历史消息与工具 schema，回调实时透传；
            # 上下文超限类错误走分类恢复（ADR-030②：强制折叠 + 单次重试）
            resp = self._chat_with_recovery(on_token, on_reasoning)

            # 校准：provider 回报的真实 prompt tokens 对比本地估算
            # （分母含 schema 开销——校准系数随后修正三层阈值判定）
            self.context.record_usage(
                getattr(resp, "prompt_tokens", 0) or 0,
                estimate_tokens(self._full_messages()) + self._schema_tokens,
            )

            # 没有工具调用 -> LLM 认为干完了，返回文本（唯一正常出口）
            # 任务正常收口时不再检查预算：这一轮已经完成，没必要再打断。
            if not resp.tool_calls:
                self.messages.append(resp.message)
                return resp.content

            # 还有工具调用要执行 -> 检查预算，任一超支即停。
            # 检查点在响应返回之后，此时本轮 token 已计入账；
            # 到顶返回带原因的文本（与普通失败一致，不抛异常、不毒化历史）。
            over = self._budget_exceeded()
            if over is not None:
                return over

            # 有工具调用 -> 执行（多个时并行，类似 Claude Code 的
            # StreamingToolExecutor，它并发执行彼此独立的工具）
            self.messages.append(resp.message)

            try:
                if len(resp.tool_calls) == 1:
                    # 单个工具调用：通知 → 过钩子/授权 → 执行
                    tc = resp.tool_calls[0]
                    if on_tool:
                        on_tool(tc.name, tc.arguments)
                    # 先跑 pre 钩子再裁决：任一返回字符串即否决，不真正执行
                    result = self._pre_hooks(tc) or self._permit(tc)
                    if result is None:
                        # 放行：真正执行工具，并触发 post 钩子
                        result = self._exec_tool(tc)
                        self._post_hooks(tc, result)
                    # 把工具结果存回上下文，供 LLM 下一步看到
                    self.messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result,
                    })
                else:
                    # 多个工具调用走并行执行
                    results = self._exec_tools_parallel(resp.tool_calls, on_tool)
                    for tc, result in zip(resp.tool_calls, results):
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": result,
                        })
            except KeyboardInterrupt:
                # 执行中途 Ctrl+C 会让 assistant 的 tool_calls 缺少配对结果，
                # 从而毒化下一次请求（400）；这里回填补齐
                self._answer_pending_tool_calls(resp.tool_calls)
                raise

            # 工具输出过大时压缩
            self.context.maybe_compress(self.messages, self.llm)

        return "(reached maximum tool-call rounds)"

    # _budget_exceeded: 轮数之外的两道预算闸门——墙钟时长与累计估算费用
    def _budget_exceeded(self) -> str | None:
        """任一预算超支即返回可读原因；未超或不可判定则返回 None。"""
        if self.max_time is not None:
            elapsed = time.monotonic() - self._session_start
            if elapsed >= self.max_time:
                return f"(reached maximum time budget: {elapsed:.1f}s >= {self.max_time:g}s)"
        if self.max_cost is not None:
            cost = self.llm.estimated_cost
            # 价格未知无法计费时不拦，否则接个新模型就跑不动了
            if cost is not None and cost > self.max_cost:
                return f"(reached maximum cost budget: ${cost:.4f} > ${self.max_cost:g})"
        return None

    # _is_context_overflow: 识别上下文超限类错误（报文特征匹配）
    @staticmethod
    def _is_context_overflow(e: Exception) -> bool:
        """报文特征识别：各家 provider 的 context 超限 400 文案归一到一类。"""
        text = str(e).lower()
        return bool(re.search(
            r"context (length|window)|maximum context|prompt is too long"
            r"|too many tokens|reduce the length",
            text,
        ))

    # _chat_with_recovery: 溢出分类恢复（ADR-030②）——强制折叠后重试一次
    def _chat_with_recovery(self, on_token=None, on_reasoning=None):
        """溢出分类恢复：非上下文错误原样上抛；上下文错误强制折叠重试一次，
        仍超限则终止并给出可读归因（单次上限防循环烧钱）。"""
        try:
            return self.llm.chat(
                messages=self._full_messages(),
                tools=self._tool_schemas(),
                on_token=on_token,
                on_reasoning=on_reasoning,
            )
        except Exception as e:
            if not self._is_context_overflow(e):
                raise
            # 可恢复路径：强制 hard_collapse（不等阈值）
            self.context.force_collapse(self.messages, self.llm)
            try:
                return self.llm.chat(
                    messages=self._full_messages(),
                    tools=self._tool_schemas(),
                    on_token=on_token,
                    on_reasoning=on_reasoning,
                )
            except Exception as e2:
                if self._is_context_overflow(e2):
                    # 不可恢复路径：保护区+任务本身超限——重试无意义，明确终止
                    raise RuntimeError(
                        "Context still exceeds the model limit after forced "
                        "compression. Reduce protected content or switch to a "
                        "larger-context model."
                    ) from e2
                raise

    # _pre_hooks: 工具调用前的 PreToolUse 钩子，返回字符串即否决该调用
    def _pre_hooks(self, tc) -> str | None:
        """PreToolUse 钩子，在授权之前触发。返回字符串即否决该调用，
        并成为模型看到的工具结果；返回 None 表示放行。"""
        if self.hooks is None:
            return None
        return self.hooks.run_pre(tc.name, tc.arguments)

    # _post_hooks: 工具调用后的 PostToolUse 钩子，只观察不拦截
    def _post_hooks(self, tc, result: str):
        """PostToolUse 钩子只观察已完成的调用，永不拦截。"""
        if self.hooks is not None:
            self.hooks.run_post(tc.name, tc.arguments, result)

    # _permit: 对一次工具调用做授权裁决，None 放行，字符串为拒绝理由
    def _permit(self, tc) -> str | None:
        """裁决一次调用。None 表示放行；返回字符串即拒绝理由，
        它作为工具结果回给模型，而不是执行。"""
        # plan 模式优先级高于授权，连 --yes 也不行：开启期间不许任何变更
        if self.plan_mode and tc.name not in Permission.READ_ONLY:
            return (
                "Plan mode is on, so this call was refused: plan mode is "
                "read-only. Do not retry it. Keep investigating with the "
                "read-only tools, then present the plan and stop. The user can "
                'approve it by typing "approve", or exit plan mode with /plan.'
            )
        if self.permission is None:
            return None
        return self.permission.check(tc.name, tc.arguments)

    # _exec_tool: 执行单个工具调用，返回结果字符串；异常也转为文本返回
    def _exec_tool(self, tc) -> str:
        """执行单个工具调用，返回结果字符串。"""
        tool = self._tool_by_name.get(tc.name)
        if tool is None:
            return f"Error: unknown tool '{tc.name}'"
        # 先校验参数：这样工具内部抛的 TypeError 不会被误判成
        # 调用方传来的参数错误
        try:
            inspect.signature(tool.execute).bind(**tc.arguments)
        except TypeError as e:
            return f"Error: bad arguments for {tc.name}: {e}"
        # 工具炸了也只以文本回报，永不杀死循环（Never-Throw）
        try:
            out = tool.execute(**tc.arguments)
        except Exception as e:  # noqa: BLE001
            return f"Error executing {tc.name}: {e}"
        # 测试结果在出口补一行结构化注记：模型自己的管道会切掉失败清单，
        # 补在结果末尾它就不必换个过滤条件再跑一遍
        command = (tc.arguments or {}).get("command") or ""
        note = pytest_note(command, out) if tc.name == "bash" else None
        return f"{out}\n{note}" if note else out

    # _exec_tools_parallel: 用线程池并发执行多个工具调用，结果按调用序回填
    def _exec_tools_parallel(self, tool_calls, on_tool=None) -> list[str]:
        """用线程并发执行多个工具调用。

        灵感来自 Claude Code 的 StreamingToolExecutor：它在模型还在生成时
        就开始执行工具。这里简化为：模型一次返回 N 个工具调用就并行跑，
        结果按调用序回填，顺序对模型可见且确定。
        """
        from .tools.bash import get_tracked_cwd, set_tracked_cwd

        for tc in tool_calls:
            if on_tool:
                on_tool(tc.name, tc.arguments)

        # 钩子与授权在主线程先结算完：若在池内 worker 里询问，
        # 多个询问会交错打到同一个终端上
        results = [self._pre_hooks(tc) or self._permit(tc) for tc in tool_calls]
        # 跟踪的 cwd 是线程本地的，池内 worker 否则会从启动目录开跑：
        # 把会话 cwd 递进去，并按调用顺序把任何 cd 合并回来，
        # 让整批行为等价于顺序执行
        session_cwd = get_tracked_cwd()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            # run: 在 worker 内执行单个工具；bash 还会合并会话 cwd 变化
            def run(i, tc, base_cwd):
                is_bash = tc.name == "bash"
                # 所有工具都要会话 cwd：bash 用它执行 cd，文件工具用它
                # 解析相对路径。无条件设置（含 None=清空），避免线程池
                # 复用时把上一次任务的 cwd 泄漏进本次批次。
                set_tracked_cwd(base_cwd)
                out = self._exec_tool(tc)
                if not is_bash:
                    return i, out, None
                cwd_after = get_tracked_cwd()
                # 只有真正移动过目录的 worker 才回报；只继承了基线的
                # 兄弟 worker 必须沉默，否则会把别人的 cd 覆盖回去
                return i, out, cwd_after if cwd_after != base_cwd else None

            futures = {
                i: pool.submit(run, i, tc, session_cwd)
                for i, tc in enumerate(tool_calls)
                if results[i] is None
            }
            for i, future in futures.items():
                i, results[i], worker_cwd = future.result()
                if worker_cwd is not None:
                    session_cwd = worker_cwd
                    set_tracked_cwd(worker_cwd)
        for i in futures:
            self._post_hooks(tool_calls[i], results[i])
        return results

    # _answer_pending_tool_calls: 为被中断的调用补工具回复，保持历史对 API 合法
    def _answer_pending_tool_calls(self, tool_calls):
        """为每个没拿到结果的调用补一条工具回复。

        OpenAI 兼容 API 会拒绝这样的请求：assistant 消息带 tool_calls，
        却没有为每个 id 配对一条 tool 回复。执行被中途打断时，
        这里负责让历史保持合法。
        """
        answered = {m.get("tool_call_id") for m in self.messages if m.get("role") == "tool"}
        for tc in tool_calls:
            if tc.id not in answered:
                self.messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": "[interrupted]",
                })

    # reset: 清空对话历史与任务清单
    def reset(self):
        """清空对话历史。"""
        self.messages.clear()
        # 用户可见的 reset 不能把已死对话的清单泄漏
        # 到下一条系统提示里
        todo = self._tool_by_name.get("todo_write")
        if isinstance(todo, TodoWriteTool):
            todo._tasks = []
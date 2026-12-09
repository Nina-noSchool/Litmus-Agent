"""Agent 三重预算：轮数（内建）、墙钟时长、累计估算费用。

检查点在模型返回工具调用之后、执行之前——任务正常收口（纯文本）时
不再检查，避免把已经完成的回答打断；超限时返回带原因的文本，与全套
"失败即文本"一致，且不把带 tool_calls 的助手消息写进历史。
"""


from litmus import Agent
from litmus.demo import ScriptedLLM
from litmus.llm import LLMResponse, ToolCall


def _tool_call(call_id="c1"):
    return ToolCall(id=call_id, name="bash", arguments={"command": "echo hi"})


def _scripted_agent(script, **kwargs):
    return Agent(llm=ScriptedLLM(script), tools=[], **kwargs)


def test_max_rounds_still_stops_with_plain_text():
    # 原有行为不变：每轮都返回工具调用，50 轮上限到顶返回固定提示串
    script = [LLMResponse(tool_calls=[_tool_call(str(i))]) for i in range(3)]
    agent = _scripted_agent(script, max_rounds=3)
    out = agent.chat("go")
    assert "reached maximum tool-call rounds" in out


def test_time_budget_stops_with_reason():
    script = [LLMResponse(tool_calls=[_tool_call()]), LLMResponse(content="done")]
    agent = _scripted_agent(script, max_time=0.0)
    out = agent.chat("go")
    assert "reached maximum time budget" in out
    assert "done" not in out
    # 超限时那个带 tool_calls 的助手消息没入库：历史对接口保持合法
    assert agent.messages == [{"role": "user", "content": "go"}]


def test_cost_budget_stops_only_when_price_known():
    script = [LLMResponse(tool_calls=[_tool_call()]), LLMResponse(content="done")]
    llm = ScriptedLLM(script)
    llm.estimated_cost = 2.5
    agent = Agent(llm=llm, tools=[], max_cost=1.0)
    out = agent.chat("go")
    assert "reached maximum cost budget" in out
    assert "$2.5000" in out

    # 价格未知（None）时不拦
    llm2 = ScriptedLLM([LLMResponse(tool_calls=[_tool_call()]), LLMResponse(content="done")])
    llm2.estimated_cost = None
    agent2 = Agent(llm=llm2, tools=[], max_cost=1.0)
    assert agent2.chat("go") == "done"


def test_budget_does_not_cut_off_a_finished_answer():
    # 纯文本出口优先：即便时间/成本已超，正常完成的回答照常返回
    llm = ScriptedLLM([LLMResponse(content="all done")])
    llm.estimated_cost = 99.0
    agent = Agent(llm=llm, tools=[], max_time=-1.0, max_cost=0.01)
    assert agent.chat("go") == "all done"


def test_first_limit_reached_wins():
    # 时间与成本同时超，先报时间（检查顺序固定）
    llm = ScriptedLLM([LLMResponse(tool_calls=[_tool_call()])])
    llm.estimated_cost = 99.0
    agent = Agent(llm=llm, tools=[], max_time=0.0, max_cost=0.01)
    assert "time budget" in agent.chat("go")


def test_no_limit_by_default():
    # 默认值保持现有行为：没有预算闸门
    agent = _scripted_agent([LLMResponse(content="ok")])
    assert agent.max_rounds == 50
    assert agent.max_time is None and agent.max_cost is None
    assert agent.chat("go") == "ok"

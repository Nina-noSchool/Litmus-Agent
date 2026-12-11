"""Consent gating for mutating tools: the Permission layer and its wiring."""

from litmus import Agent
from litmus.demo import ScriptedLLM
from litmus.llm import LLMResponse, ToolCall
from litmus.permissions import Permission
from litmus.tools.agent import AgentTool
from litmus.tools.write import WriteFileTool
from tests.conftest import get_tool


def _write_call(call_id, path):
    return ToolCall(id=call_id, name="write_file",
                    arguments={"file_path": str(path), "content": "x\n"})


def _two_writes_then_text(tmp_path):
    return [
        LLMResponse(tool_calls=[_write_call("c1", tmp_path / "a.txt")]),
        LLMResponse(tool_calls=[_write_call("c2", tmp_path / "b.txt")]),
        LLMResponse(content="done"),
    ]


def test_read_only_tools_run_without_consent(tmp_path):
    f = tmp_path / "note.txt"
    f.write_text("hello", encoding="utf-8")
    agent = Agent(
        llm=ScriptedLLM([
            LLMResponse(tool_calls=[ToolCall(id="c1", name="read_file", arguments={"file_path": str(f)})]),
            LLMResponse(content="read it"),
        ]),
        tools=[get_tool("read_file")],
        permission=Permission(),  # nobody to ask, and it doesn't matter
    )

    assert agent.chat("go") == "read it"
    assert "hello" in agent.messages[2]["content"]


def test_allow_once_asks_again_for_the_next_call(tmp_path):
    asked = []
    agent = Agent(
        llm=ScriptedLLM(_two_writes_then_text(tmp_path)),
        tools=[WriteFileTool()],
        permission=Permission(ask=lambda name, args: asked.append(name) or "once"),
    )

    assert agent.chat("go") == "done"
    assert asked == ["write_file", "write_file"]  # every call asks
    assert (tmp_path / "a.txt").exists() and (tmp_path / "b.txt").exists()


def test_always_allow_is_remembered_for_the_session(tmp_path):
    asked = []
    agent = Agent(
        llm=ScriptedLLM(_two_writes_then_text(tmp_path)),
        tools=[WriteFileTool()],
        permission=Permission(ask=lambda name, args: asked.append(name) or "always"),
    )

    assert agent.chat("go") == "done"
    assert asked == ["write_file"]  # the second call went straight through
    assert (tmp_path / "a.txt").exists() and (tmp_path / "b.txt").exists()


def test_deny_skips_execution_and_reports_back(tmp_path):
    agent = Agent(
        llm=ScriptedLLM([
            LLMResponse(tool_calls=[_write_call("c1", tmp_path / "a.txt")]),
            LLMResponse(content="understood"),
        ]),
        tools=[WriteFileTool()],
        permission=Permission(ask=lambda name, args: "deny"),
    )

    assert agent.chat("go") == "understood"  # the loop survived the refusal
    assert not (tmp_path / "a.txt").exists()
    refusal = agent.messages[2]
    assert refusal["role"] == "tool" and refusal["tool_call_id"] == "c1"
    assert "Permission denied" in refusal["content"]


def test_no_callback_means_auto_deny(tmp_path):
    # one-shot -p mode wires Permission() with no ask: refuse, never hang
    agent = Agent(
        llm=ScriptedLLM([
            LLMResponse(tool_calls=[_write_call("c1", tmp_path / "a.txt")]),
            LLMResponse(content="ok"),
        ]),
        tools=[WriteFileTool()],
        permission=Permission(),
    )

    assert agent.chat("go") == "ok"
    assert not (tmp_path / "a.txt").exists()
    assert "non-interactive" in agent.messages[2]["content"]


def test_allow_all_approves_without_any_callback(tmp_path):
    # what --yes wires in
    agent = Agent(
        llm=ScriptedLLM(_two_writes_then_text(tmp_path)),
        tools=[WriteFileTool()],
        permission=Permission(allow_all=True),
    )

    assert agent.chat("go") == "done"
    assert (tmp_path / "a.txt").exists() and (tmp_path / "b.txt").exists()


def test_always_allow_dies_with_the_instance(tmp_path):
    """2026-12-11 起"总是允许"只活在本会话：新实例必须重新问。

    旧实现把工具名落盘（批准 bash = 跨重启放行整门 shell 语言），
    这组断言锁住"授权不出会话"的新语义。"""
    asked = []
    first = Permission(ask=lambda name, args: asked.append(name) or "always")
    assert first.check("bash", {}) is None
    assert first.granted == ["bash"]

    second = Permission()  # a fresh process, nobody to ask
    assert second.check("bash", {}) is not None  # the grant did NOT survive
    assert second.granted == []
    assert asked == ["bash"]


def test_grant_is_never_written_to_disk(monkeypatch):
    """授权过程绝不写盘：任何 Path 写操作都视为回归（2026-12-11 起工具级
    授权只活会话内；将来落盘的只该是③的按命令窄授权，走的是新代码）。"""
    def boom(self, *a, **k):
        raise AssertionError("Permission layer must never write to disk")
    monkeypatch.setattr("pathlib.Path.write_text", boom)

    p = Permission(ask=lambda name, args: "always")
    assert p.check("bash", {}) is None
    assert p.check("write_file", {}) is None
    assert p.granted == ["bash", "write_file"]


def test_revoke_pulls_the_grant_back():
    answers = iter(["always", "deny"])  # 首次批准，重问时拒绝
    p = Permission(ask=lambda name, args: next(answers))

    assert p.check("bash", {}) is None          # granted
    assert p.granted == ["bash"]
    assert p.revoke("bash") is True             # pulled back
    assert p.granted == []
    assert p.check("bash", {}) is not None      # asks again, user says no
    assert p.revoke("bash") is False            # nothing left to revoke


def test_revoke_unknown_tool_returns_false():
    p = Permission(ask=lambda name, args: "always")
    assert p.revoke("bash") is False  # never granted in the first place


def test_parallel_calls_each_get_their_own_decision(tmp_path):
    marker = tmp_path / "touched"
    calls = [
        ToolCall(id="c1", name="bash", arguments={"command": f"touch {marker}"}),
        _write_call("c2", tmp_path / "ok.txt"),
    ]
    agent = Agent(
        llm=ScriptedLLM([LLMResponse(tool_calls=calls), LLMResponse(content="done")]),
        tools=[get_tool("bash"), WriteFileTool()],
        permission=Permission(ask=lambda name, args: "deny" if name == "bash" else "once"),
    )

    assert agent.chat("go") == "done"
    assert not marker.exists()              # the denied bash never ran
    assert (tmp_path / "ok.txt").exists()   # the allowed write did
    results = {m["tool_call_id"]: m["content"] for m in agent.messages if m.get("role") == "tool"}
    assert "Permission denied" in results["c1"]
    assert results["c2"].startswith("Wrote")


def test_sub_agent_spawn_is_readonly_free(tmp_path):
    """ADR-038：agent 移入只读类——派生探索子代理不再询问（子代理仅
    read/grep/glob，无状态变更）。"""
    seen = []

    def ask(name, args):
        seen.append(name)
        return "once"

    agent = Agent(
        llm=ScriptedLLM([
            LLMResponse(tool_calls=[ToolCall(id="c1", name="agent", arguments={"task": "explore"})]),
            LLMResponse(content="explored"),
            LLMResponse(content="parent done"),
        ]),
        tools=[AgentTool()],
        permission=Permission(ask=ask),
    )

    agent.chat("go")
    assert seen == []  # 派生免审（子代理只读化）


def test_sub_agent_inherits_the_permission_layer(tmp_path):
    """子代理继承父代理的授权层：其变更调用仍走审批（并被拒绝时，
    拒绝文案作为工具结果回到子代理循环）。"""
    seen = []

    def ask(name, args):
        seen.append(name)
        return "deny"

    target = tmp_path / "sub.txt"
    agent = Agent(
        llm=ScriptedLLM([
            LLMResponse(tool_calls=[ToolCall(id="c1", name="agent", arguments={"task": "try to write"})]),
            LLMResponse(tool_calls=[_write_call("c2", target)]),  # the sub-agent's move
            LLMResponse(content="write denied inside sub-agent"),  # the sub-agent's reply
            LLMResponse(content="parent done"),
        ]),
        tools=[AgentTool(), WriteFileTool()],
        permission=Permission(ask=ask),
    )

    assert agent.chat("go") == "parent done"
    assert seen == ["write_file"]  # 变更审批跟随进入子代理
    assert not target.exists()


# --- the CLI side of the layer ---

def test_yes_flag_parses(monkeypatch):
    from litmus.cli import _parse_args
    monkeypatch.setattr("sys.argv", ["litmus", "--yes"])
    assert _parse_args().yes


def test_ask_prompt_maps_answers(monkeypatch):
    from litmus import cli
    answers = iter(["y", "a", "n", "garbage"])
    monkeypatch.setattr(cli, "pt_prompt", lambda *a, **k: next(answers))

    assert cli._ask_permission("bash", {"command": "ls"}) == "once"
    assert cli._ask_permission("bash", {}) == "always"
    assert cli._ask_permission("bash", {}) == "deny"
    assert cli._ask_permission("bash", {}) == "deny"  # junk input is a no


def test_ask_prompt_eof_denies(monkeypatch):
    from litmus import cli

    def eof(*a, **k):
        raise EOFError

    monkeypatch.setattr(cli, "pt_prompt", eof)
    assert cli._ask_permission("bash", {}) == "deny"

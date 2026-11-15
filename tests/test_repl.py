"""REPL slash commands: the dispatch loop itself, driven with scripted input."""

from litmus import Agent, checkpoints, cli
from litmus import session as session_module
from litmus.demo import ScriptedLLM
from litmus.llm import LLMResponse
from litmus.tools import edit as edit_module
from tests.conftest import repl_with


def _agent(script=()):
    return Agent(llm=ScriptedLLM(list(script)))


def setup_function():
    # module-global in the edit tool; leftovers must not leak between tests
    edit_module._changed_files.clear()


def teardown_function():
    edit_module._changed_files.clear()


def test_help_prints_commands_and_never_touches_the_model(monkeypatch, capsys):
    agent = _agent()

    repl_with(monkeypatch, agent, ["/help", "quit"])

    out = capsys.readouterr().out
    assert "/undo" in out
    assert agent.messages == []


def test_reset_clears_history(monkeypatch):
    agent = _agent([LLMResponse(content="hi")])
    agent.chat("hello")
    assert len(agent.messages) == 2

    repl_with(monkeypatch, agent, ["/reset", "quit"])

    assert agent.messages == []


def test_tokens_prints_usage(monkeypatch, capsys):
    agent = _agent([LLMResponse(content="two words")])
    agent.chat("hi")

    repl_with(monkeypatch, agent, ["/tokens", "quit"])

    out = capsys.readouterr().out
    assert "Tokens:" in out
    assert "2 completion" in out


def test_model_commands_show_and_switch(monkeypatch, capsys):
    agent = _agent()

    config = repl_with(monkeypatch, agent, ["/model", "/model gpt-5.5-mini", "quit"])

    assert "Current model:" in capsys.readouterr().out
    assert agent.llm.model == "gpt-5.5-mini"
    assert config.model == "gpt-5.5-mini"


def test_compact_on_empty_conversation_is_a_no_op(monkeypatch, capsys):
    agent = _agent()

    repl_with(monkeypatch, agent, ["/compact", "quit"])

    assert "Nothing to compress" in capsys.readouterr().out


def test_save_writes_a_session_file(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(session_module, "SESSIONS_DIR", tmp_path)
    agent = _agent([LLMResponse(content="saved reply")])
    agent.chat("keep this")

    repl_with(monkeypatch, agent, ["/save", "quit"])

    assert len(list(tmp_path.glob("*.json"))) == 1
    assert "Session saved:" in capsys.readouterr().out


def test_sessions_reports_empty_then_lists_saved(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(session_module, "SESSIONS_DIR", tmp_path)
    agent = _agent()

    repl_with(monkeypatch, agent, ["/sessions", "quit"])
    assert "No saved sessions." in capsys.readouterr().out

    session_module.save_session([{"role": "user", "content": "earlier chat"}], "m")
    repl_with(monkeypatch, agent, ["/sessions", "quit"])
    assert "earlier chat" in capsys.readouterr().out


def test_diff_lists_files_modified_this_session(monkeypatch, tmp_path, capsys):
    agent = _agent()

    repl_with(monkeypatch, agent, ["/diff", "quit"])
    assert "No files modified" in capsys.readouterr().out

    edit_module._changed_files.add(str(tmp_path / "a.py"))
    repl_with(monkeypatch, agent, ["/diff", "quit"])
    out = capsys.readouterr().out
    assert "Files modified this session" in out
    assert "a.py" in out


def test_undo_restores_then_reports_empty(monkeypatch, tmp_path, capsys):
    agent = _agent()
    f = tmp_path / "a.py"
    f.write_text("v1\n", encoding="utf-8")
    checkpoints.record(f)
    f.write_text("v2\n", encoding="utf-8")

    repl_with(monkeypatch, agent, ["/undo", "/undo", "quit"])

    out = capsys.readouterr().out
    # the full path wraps in an 80-col console, so check the verb not the line
    assert "Restored" in out
    assert "Nothing to undo." in out
    assert f.read_text(encoding="utf-8") == "v1\n"


def test_unknown_slash_command_is_not_sent_to_the_model(monkeypatch, capsys):
    agent = _agent()

    repl_with(monkeypatch, agent, ["/frobnicate", "quit"])

    assert "Unknown command: /frobnicate" in capsys.readouterr().out
    assert agent.messages == []


def test_plain_input_reaches_the_model(monkeypatch):
    agent = _agent([LLMResponse(content="pong")])

    repl_with(monkeypatch, agent, ["ping", "quit"])

    assert [m["role"] for m in agent.messages] == ["user", "assistant"]


def test_auto_journal_saves_one_stream_and_converges(monkeypatch, tmp_path):
    """ADR-027 补遗：每轮自动存档——同一会话固定一个流，折叠收敛到最后一轮。"""
    monkeypatch.setattr(session_module, "SESSIONS_DIR", tmp_path / "sessions")
    agent = _agent([LLMResponse(content="hi"), LLMResponse(content="ho")])

    repl_with(monkeypatch, agent, ["first", "second", "quit"])

    sessions = session_module.list_sessions()
    assert len(sessions) == 1  # 不每轮爆一个文件：同 sid 幂等收敛
    loaded = session_module.load_session(sessions[0]["id"])
    assert loaded is not None
    messages, model = loaded
    assert sum(1 for m in messages if m.get("role") == "user") == 2
    assert model


def test_auto_journal_state_matches_last_turn(monkeypatch, tmp_path):
    """被杀语义：任一轮结束后进程死掉，load_session 恢复到该轮的完整状态。"""
    monkeypatch.setattr(session_module, "SESSIONS_DIR", tmp_path / "sessions")
    agent = _agent([LLMResponse(content="partial answer")])

    repl_with(monkeypatch, agent, ["only turn", "quit"])

    sessions = session_module.list_sessions()
    messages, _ = session_module.load_session(sessions[0]["id"])
    assert messages[-1]["role"] == "assistant"
    assert messages[-1]["content"] == "partial answer"


def test_auto_journal_failure_does_not_kill_repl(monkeypatch, tmp_path, capsys):
    """磁盘失败降级为一次性提示——REPL 必须活着。"""
    monkeypatch.setattr(session_module, "SESSIONS_DIR", tmp_path / "sessions")

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(cli, "save_session", boom)
    agent = _agent([LLMResponse(content="hi")])

    repl_with(monkeypatch, agent, ["hello", "quit"])

    out = capsys.readouterr().out
    assert "auto-save failed" in out
    assert out.count("auto-save failed") == 1  # 只提醒一次，不刷屏

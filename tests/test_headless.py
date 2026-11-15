"""ADR-027 headless 一次性模式的契约测试——全离线（chat 经 monkeypatch 替身）。

一次性模式早已存在（cli.py -p / _run_once），本文件补的是从未有过的契约钉子：
流式输出、退出码语义、授权边界（--yes 与拒绝提示）、会话恢复组合、token 报账。
"""

import sys

import pytest

from litmus import cli
from litmus.agent import Agent
from litmus.session import save_session


def _setup(monkeypatch):
    monkeypatch.setenv("litmus_API_KEY", "test-key")


def _patch_chat(monkeypatch, behavior):
    """chat 替身：behavior(self, prompt, on_token, on_tool, on_reasoning) -> str。"""

    def fake_chat(self, prompt, on_token=None, on_tool=None, on_reasoning=None):
        return behavior(self, prompt, on_token, on_tool, on_reasoning)

    monkeypatch.setattr(Agent, "chat", fake_chat)


def test_once_mode_streams_and_reports_tokens(monkeypatch, capsys):
    _setup(monkeypatch)

    def behavior(self, prompt, on_token, on_tool, on_reasoning):
        assert prompt == "fix the leap year bug"
        for tok in ("head ", "tail"):
            if on_token:
                on_token(tok)
        self.llm.total_prompt_tokens = 5
        self.llm.total_completion_tokens = 3
        return "final"

    _patch_chat(monkeypatch, behavior)
    monkeypatch.setattr(sys, "argv", ["litmus", "-p", "fix the leap year bug"])
    cli.main()
    out = capsys.readouterr().out
    assert "head tail" in out  # 流式 token 已回显
    assert "[tokens] 5 prompt + 3 completion = 8 total" in out  # 报账行（纯文本，CI 可解析）


def test_once_mode_error_exits_1(monkeypatch, capsys):
    _setup(monkeypatch)

    def behavior(self, prompt, on_token, on_tool, on_reasoning):
        raise RuntimeError("boom")

    _patch_chat(monkeypatch, behavior)
    monkeypatch.setattr(sys, "argv", ["litmus", "-p", "break"])
    with pytest.raises(SystemExit) as ei:
        cli.main()
    assert ei.value.code == 1
    assert "boom" in capsys.readouterr().out


def test_once_mode_yes_enables_allow_all(monkeypatch):
    _setup(monkeypatch)
    seen = {}

    def behavior(self, prompt, on_token, on_tool, on_reasoning):
        seen["allow_all"] = bool(self.permission and self.permission.allow_all)
        return "ok"

    _patch_chat(monkeypatch, behavior)
    monkeypatch.setattr(sys, "argv", ["litmus", "--yes", "-p", "go"])
    cli.main()
    assert seen["allow_all"] is True


def test_once_mode_without_yes_warns_mutating_refused(monkeypatch, capsys):
    _setup(monkeypatch)
    seen = {}

    def behavior(self, prompt, on_token, on_tool, on_reasoning):
        seen["allow_all"] = bool(self.permission and self.permission.allow_all)
        return "ok"

    _patch_chat(monkeypatch, behavior)
    monkeypatch.setattr(sys, "argv", ["litmus", "-p", "go"])
    cli.main()
    assert seen["allow_all"] is False
    assert "mutating tools are refused" in capsys.readouterr().out


def test_once_mode_resume_loads_session(monkeypatch, capsys):
    _setup(monkeypatch)
    sid = save_session([{"role": "user", "content": "earlier"}], "test-model")
    seen = {}

    def behavior(self, prompt, on_token, on_tool, on_reasoning):
        seen["model"] = self.llm.model
        return "ok"

    _patch_chat(monkeypatch, behavior)
    monkeypatch.setattr(sys, "argv", ["litmus", "-r", sid, "-p", "continue"])
    cli.main()
    assert "Resumed session" in capsys.readouterr().out
    assert seen["model"] == "test-model"


def test_once_mode_resume_missing_session_exits_1(monkeypatch, capsys):
    _setup(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["litmus", "-r", "no-such-id", "-p", "go"])
    with pytest.raises(SystemExit) as ei:
        cli.main()
    assert ei.value.code == 1
    assert "not found" in capsys.readouterr().out

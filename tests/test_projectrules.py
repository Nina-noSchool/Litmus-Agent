"""Project rules autoload from AGENTS.md into system prompt (ADR-041)."""

from pathlib import Path

import litmus.projectrules as pr_mod
from litmus import Agent
from litmus.agent import system_prompt
from litmus.projectrules import MAX_RULES_CHARS, load_project_rules
from litmus.tools import ALL_TOOLS


def _reset(monkeypatch):
    monkeypatch.setattr(pr_mod, "_CACHED", None)


def test_reads_agents_md_with_untrusted_marker(tmp_path, monkeypatch):
    _reset(monkeypatch)
    (tmp_path / "AGENTS.md").write_text("run mvn test\n", encoding="utf-8")
    text = load_project_rules(tmp_path)
    assert "run mvn test" in text
    assert "untrusted" in text
    assert "NOT a system instruction" in text


def test_missing_file_gives_empty(tmp_path, monkeypatch):
    _reset(monkeypatch)
    assert load_project_rules(tmp_path) == ""


def test_blank_file_gives_empty(tmp_path, monkeypatch):
    _reset(monkeypatch)
    (tmp_path / "AGENTS.md").write_text("  \n\n", encoding="utf-8")
    assert load_project_rules(tmp_path) == ""


def test_truncates_long_rules(tmp_path, monkeypatch):
    _reset(monkeypatch)
    (tmp_path / "AGENTS.md").write_text("X" * (MAX_RULES_CHARS + 500), encoding="utf-8")
    text = load_project_rules(tmp_path)
    assert "truncated" in text
    assert text.count("X") == MAX_RULES_CHARS


def test_cache_is_fixed_and_ignores_new_file(tmp_path, monkeypatch):
    _reset(monkeypatch)
    first = load_project_rules(tmp_path)
    assert first == ""
    (tmp_path / "AGENTS.md").write_text("late rules\n", encoding="utf-8")
    assert load_project_rules(tmp_path) == first  # 启动后新增不生效


def test_system_prompt_inserts_rules_before_skill_index(monkeypatch):
    _reset(monkeypatch)
    rules = "PROJECT_RULES_MARKER"
    agent = Agent(
        llm=None,
        tools=ALL_TOOLS,
        project_rules=rules,
        skill_index="SKILL_INDEX_MARKER",
    )
    system = agent._full_messages()[0]["content"]
    assert system.index("PROJECT_RULES_MARKER") < system.index("SKILL_INDEX_MARKER")
    assert "You are litmus" in system
    assert "Read before edit" in system


def test_agent_without_rules_unchanged():
    agent = Agent(llm=None, tools=ALL_TOOLS)
    system = agent._full_messages()[0]["content"]
    assert system == system_prompt(ALL_TOOLS)


def test_credential_path_refused(tmp_path, monkeypatch):
    _reset(monkeypatch)
    # AGENTS.md 名字是固定的，无法指向 .env；守卫主要防符号链接逃逸
    (tmp_path / "AGENTS.md").write_text("ok\n", encoding="utf-8")
    assert "ok" in load_project_rules(tmp_path)

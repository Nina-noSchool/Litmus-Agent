"""Skill discovery, whitelist, and on-demand loading (ADR-040)."""

from pathlib import Path

import litmus.skills as skills_mod
from litmus import Agent
from litmus.permissions import Permission
from litmus.skills import (
    Skill,
    discover_skills,
    discovered_skills,
    load_body,
    render_index,
)
from litmus.tools import ALL_TOOLS
from litmus.tools.skill import LoadSkillTool


def _write_skill(base: Path, name: str, desc: str = "a skill", body: str = "BODY") -> Path:
    d = base / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {desc}\n---\n{body}\n", encoding="utf-8"
    )
    return d


def test_frontmatter_parses_quoted_description():
    text = '---\nname: demo\ndescription: "say hi"\n---\nbody'
    assert skills_mod._frontmatter(text) == ("demo", "say hi")


def test_frontmatter_rejects_bad_input():
    assert skills_mod._frontmatter("no frontmatter here") is None
    assert skills_mod._frontmatter("---\nname: ../evil\ndescription: x\n---\n") is None
    assert skills_mod._frontmatter("---\nname: ok\n---\n") is None
    assert skills_mod._frontmatter("---\nname: ok\ndescription: \n---\n") is None


def test_discover_two_levels_project_wins(tmp_path, monkeypatch):
    user = tmp_path / "user" / "skills"
    project = tmp_path / "proj"
    _write_skill(user, "demo", "user version")
    _write_skill(project / ".litmus" / "skills", "demo", "project version")
    _write_skill(project / ".litmus" / "skills", "extra", "extra version")
    monkeypatch.setattr(skills_mod, "USER_SKILLS_DIR", user)

    found = {s.name: s for s in discover_skills(project)}
    assert set(found) == {"demo", "extra"}
    assert found["demo"].source == "project"
    assert found["demo"].description == "project version"
    assert found["extra"].source == "project"


def test_discover_skips_bad_names_and_bad_files(tmp_path, monkeypatch):
    monkeypatch.setattr(skills_mod, "USER_SKILLS_DIR", tmp_path / "none")
    root = tmp_path / "proj"
    skills_dir = root / ".litmus" / "skills"
    _write_skill(skills_dir, "good")
    (skills_dir / "..evil").mkdir(parents=True)
    (skills_dir / "..evil" / "SKILL.md").write_text(
        "---\nname: good\ndescription: evil\n---\n", encoding="utf-8"
    )
    (skills_dir / "broken").mkdir()
    (skills_dir / "broken" / "SKILL.md").write_text("garbage", encoding="utf-8")

    assert [s.name for s in discover_skills(root)] == ["good"]


def test_load_skill_rejects_paths_and_unknown_names(tmp_path):
    tool = LoadSkillTool([Skill("demo", "d", tmp_path / "SKILL.md", "user")])
    for bad in ("../evil", str(tmp_path / "SKILL.md"), ".env", "", "no such skill"):
        assert "unknown skill" in tool.execute(bad), bad
    assert tool.names == ["demo"]


def test_load_body_truncates_large_skill(tmp_path):
    p = tmp_path / "SKILL.md"
    p.write_text("x" * (skills_mod.MAX_BODY_CHARS + 50), encoding="utf-8")
    out = load_body(Skill("big", "d", p, "user"))
    assert "truncated" in out
    assert len(out) < skills_mod.MAX_BODY_CHARS + 200


def test_discovery_cache_stable_across_cd(tmp_path, monkeypatch):
    cached = [Skill("demo", "d", tmp_path / "SKILL.md", "user")]
    monkeypatch.setattr(skills_mod, "_DISCOVERED", cached)
    monkeypatch.chdir(tmp_path)
    assert discovered_skills() is cached


def test_render_index_and_system_prompt_injection():
    skill = Skill("demo", "does a thing", Path("SKILL.md"), "user")
    assert render_index([]) == ""
    index = render_index([skill])
    agent = Agent(llm=None, skill_index=index)
    system = agent._full_messages()[0]["content"]
    assert system.count("Call load_skill") == 1
    assert "**demo**: does a thing" in system


def test_default_tool_pool_follows_cache_not_construction_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(skills_mod, "_DISCOVERED", [])
    tool = LoadSkillTool()  # constructed while the cache is empty
    skill_file = tmp_path / "SKILL.md"
    skill_file.write_text("---\nname: live\ndescription: d\n---\nLIVE_BODY\n", encoding="utf-8")
    monkeypatch.setattr(
        skills_mod, "_DISCOVERED", [Skill("live", "d", skill_file, "user")]
    )
    assert tool.names == ["live"]
    assert "LIVE_BODY" in tool.execute("live")


def test_skill_tool_registered_and_read_only():
    assert "load_skill" in {t.name for t in ALL_TOOLS}
    assert "load_skill" in Permission.READ_ONLY

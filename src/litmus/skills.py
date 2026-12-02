"""Skill 按需加载（ADR-040）：发现、索引、正文限额读取。

两阶段披露：启动时只解析 frontmatter，把名字与简介常驻 system prompt；
正文等模型（或用户）调用 load_skill 时才读进对话。这样几十个 skill 也
不会一次性吃掉上下文。

目录约定（沿用 MCP 的 ~/.litmus 家目录约定，mcp.py:29）：
- 用户级：~/.litmus/skills/<name>/SKILL.md，跨仓库通用
- 项目级：<项目根>/.litmus/skills/<name>/SKILL.md，跟仓库走可提交
同名时项目级覆盖用户级。

容错照 load_mcp_tools()（mcp.py:225-245）：目录不存在即无 skill；
单个 SKILL.md 格式坏了跳过并告警，其余照常加载。
发现结果在启动时固定一次（缓存）——不随 bash cd 重扫，否则会击穿
system prompt 前缀的 KV 缓存（ADR-034）。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from .guards import is_credential_path

log = logging.getLogger(__name__)

USER_SKILLS_DIR = Path.home() / ".litmus" / "skills"
MAX_BODY_CHARS = 32_000  # ≈8k token，对齐 repo map 详情版预算（repomap.py:6-7）
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_FIELD_RE = re.compile(r"^\s*(name|description)\s*:\s*(.*?)\s*$")


# Skill: 一条已发现的 skill 的索引项
@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    path: Path  # 发现时记下的绝对路径，读取时不接受调用方传入的路径
    source: str  # "user" | "project"


# _frontmatter: 极简 YAML 解析——只取 --- 包裹块里的 name/description 两行
def _frontmatter(text: str) -> tuple[str, str] | None:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    fields: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = _FIELD_RE.match(line)
        if m:
            fields[m.group(1)] = m.group(2).strip().strip("'\"")
    name = fields.get("name", "")
    description = fields.get("description", "")
    if not _NAME_RE.fullmatch(name) or not description:
        return None
    return name, description


# discover_skills: 扫两级目录，只读 frontmatter；项目级同名覆盖用户级
def discover_skills(project_root: Path | None = None) -> list[Skill]:
    root = (project_root or Path.cwd()).resolve()
    found: dict[str, Skill] = {}
    bases = (("user", USER_SKILLS_DIR), ("project", root / ".litmus" / "skills"))
    for source, base in bases:
        try:
            entries = sorted(base.iterdir())
        except OSError:
            continue  # 目录不存在或不可读，当没有 skill
        for entry in entries:
            skill_file = entry / "SKILL.md"
            if not entry.is_dir() or not _NAME_RE.fullmatch(entry.name):
                continue  # 名字即白名单：路径穿越与隐藏目录在这里被挡住
            try:
                text = skill_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            parsed = _frontmatter(text)
            if parsed is None:
                log.warning("skill %s skipped: invalid frontmatter", skill_file)
                continue
            name, description = parsed
            # 目录名与 frontmatter 名不一致时以 frontmatter 为准；
            # 项目级后扫，因此天然覆盖同名的用户级。
            found[name] = Skill(name, description, skill_file, source)
    return sorted(found.values(), key=lambda s: s.name)


_DISCOVERED: list[Skill] | None = None


# discovered_skills: 启动时固定一次，后续复用缓存；不随 cd 重扫
def discovered_skills(project_root: Path | None = None) -> list[Skill]:
    global _DISCOVERED
    if _DISCOVERED is None:
        _DISCOVERED = discover_skills(project_root)
    return _DISCOVERED


# render_index: 生成常驻 system prompt 的精简索引（只有名字与简介）
def render_index(skills: list[Skill]) -> str:
    if not skills:
        return ""
    lines = [
        "# Skills",
        "Call load_skill(name) to read full instructions when a skill matches the task.",
        "",
    ]
    lines.extend(f"- **{s.name}**: {s.description}" for s in skills)
    return "\n".join(lines)


# load_body: 白名单命中后读正文；凭证守卫与大小上限都在这里收口
def load_body(skill: Skill) -> str:
    if is_credential_path(skill.path):
        return "Error: credential path refused."
    try:
        text = skill.path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return f"Error: cannot read skill {skill.name}: {e}"
    if len(text) > MAX_BODY_CHARS:
        text = (
            text[:MAX_BODY_CHARS]
            + f"\n...[truncated at {MAX_BODY_CHARS} chars; full file: {skill.path}]"
        )
    return f"[Skill: {skill.name}]\n{text}"

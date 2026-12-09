"""load_skill（ADR-040）：按名字把 skill 正文读进对话。

只读工具：进 Permission.READ_ONLY，因此 headless 会话与 plan 模式都能用。
安全边界是白名单——execute 只接受发现阶段记下的名字，绝不接路径，
所以 ../.env 一类输入天然命中不了；正文读取仍叠一层凭证守卫。
失败一律转可读字符串，不抛异常杀死循环（与 MCP 工具同款降级）。

白名单默认每次读 discovered_skills() 的启动缓存，而不是构造时快照——
保证与 system prompt 里的 skill 索引同源；显式传 skills 仅供测试注入。
"""

from typing import ClassVar

from ..skills import Skill, discovered_skills, load_body
from .base import Tool


class LoadSkillTool(Tool):
    name = "load_skill"
    description = (
        "Load a skill's full instructions by name. Use it when a listed skill "
        "matches the task. Only discovered skill names are accepted."
    )
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Name of the skill to load."},
        },
        "required": ["name"],
        "additionalProperties": False,
    }

    # __init__: 显式传入仅供测试；默认每次读启动缓存，与 system 索引同源
    def __init__(self, skills: list[Skill] | None = None):
        self._explicit = skills

    # _pool: 工具可见的白名单来源
    def _pool(self) -> list[Skill]:
        return self._explicit if self._explicit is not None else discovered_skills()

    # names: 供 REPL 的 /skill 命令列可用名字
    @property
    def names(self) -> list[str]:
        return sorted(s.name for s in self._pool())

    # execute: 白名单命中才读正文；未知名字给列出可用项的提示
    def execute(self, name: str) -> str:
        pool = self._pool()
        skill = (
            next((s for s in pool if s.name == name), None)
            if isinstance(name, str) else None
        )
        if skill is None:
            available = ", ".join(self.names) or "(none)"
            return f"Error: unknown skill {name!r}. Available: {available}"
        return load_body(skill)

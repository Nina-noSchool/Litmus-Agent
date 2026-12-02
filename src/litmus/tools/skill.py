"""load_skill（ADR-040）：按名字把 skill 正文读进对话。

只读工具：进 Permission.READ_ONLY，因此 headless 会话与 plan 模式都能用。
安全边界是白名单——execute 只接受发现阶段记下的名字，绝不接路径，
所以 ../.env 一类输入天然命中不了；正文读取仍叠一层凭证守卫。
失败一律转可读字符串，不抛异常杀死循环（与 MCP 工具同款降级）。
"""

from ..skills import Skill, discovered_skills, load_body
from .base import Tool


class LoadSkillTool(Tool):
    name = "load_skill"
    description = (
        "Load a skill's full instructions by name. Use it when a listed skill "
        "matches the task. Only discovered skill names are accepted."
    )
    parameters = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Name of the skill to load."},
        },
        "required": ["name"],
        "additionalProperties": False,
    }

    # __init__: 默认复用启动时发现并缓存的 skill 索引
    def __init__(self, skills: list[Skill] | None = None):
        self._skills = {
            s.name: s for s in (skills if skills is not None else discovered_skills())
        }

    # names: 供 REPL 的 /skill 命令列可用名字
    @property
    def names(self) -> list[str]:
        return sorted(self._skills)

    # execute: 白名单命中才读正文；未知名字给列出可用项的提示
    def execute(self, name: str) -> str:
        skill = self._skills.get(name) if isinstance(name, str) else None
        if skill is None:
            available = ", ".join(self.names) or "(none)"
            return f"Error: unknown skill {name!r}. Available: {available}"
        return load_body(skill)

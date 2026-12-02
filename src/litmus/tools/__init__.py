"""工具注册表。"""

from .agent import AgentTool
from .bash import BashTool
from .edit import EditFileTool
from .gh import GhCiTool, GhIssueTool, GhPrCreateTool
from .glob_tool import GlobTool
from .grep import GrepTool
from .read import ReadFileTool
from .skill import LoadSkillTool
from .todo import TodoWriteTool
from .web import WebFetchTool, WebSearchTool
from .write import WriteFileTool

ALL_TOOLS = [
    BashTool(),
    ReadFileTool(),
    WriteFileTool(),
    EditFileTool(),
    GlobTool(),
    GrepTool(),
    TodoWriteTool(),
    AgentTool(),
    WebFetchTool(),
    WebSearchTool(),
    GhIssueTool(),
    GhCiTool(),
    GhPrCreateTool(),
    LoadSkillTool(),
]


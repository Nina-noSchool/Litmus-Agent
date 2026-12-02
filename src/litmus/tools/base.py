"""所有工具的基类。"""

import os
import threading
from abc import ABC, abstractmethod
from pathlib import Path

# 会改文件的工具（write_file/edit_file）在此锁上串行执行，这样并行
# 批次不会在同一文件上交错执行"读-改-写"而丢失一次编辑。
FILE_MUTATION_LOCK = threading.Lock()


# resolve_tool_path: 把工具收到的路径解析成绝对路径。相对路径跟随会话
# 追踪的 cwd（bash 的 cd 会更新它），而不是进程启动目录——这样用户说
# "去 D:\xxx 项目改代码"、bash 切过去之后，后续的 read/glob/edit 等
# 工具用相对路径就能落到同一个仓库。绝对路径与 ~ 展开保持原语义。
def resolve_tool_path(path: str) -> Path:
    """Resolve a tool path against the session's tracked cwd.

    Lazy import of bash avoids a module-level cycle (bash imports Tool).
    Falls back to the process cwd when no session cwd has been established.
    """
    from .bash import get_tracked_cwd

    p = Path(path).expanduser()
    if p.is_absolute():
        return p.resolve()
    base = get_tracked_cwd() or os.getcwd()
    return (Path(base) / p).resolve()


class Tool(ABC):
    """最简工具接口。继承它以实现新的能力。"""

    name: str
    description: str
    parameters: dict  # 函数参数的 JSON Schema

    # execute: 抽象方法——运行工具并返回文本结果
    @abstractmethod
    def execute(self, **kwargs) -> str:
        """运行工具并返回文本结果。"""
        ...

    # schema: 生成 OpenAI 函数调用的 schema
    def schema(self) -> dict:
        """OpenAI 函数调用 schema。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }
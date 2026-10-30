"""所有工具的基类。"""

import threading
from abc import ABC, abstractmethod

# 会改文件的工具（write_file/edit_file）在此锁上串行执行，这样并行
# 批次不会在同一文件上交错执行"读-改-写"而丢失一次编辑。
FILE_MUTATION_LOCK = threading.Lock()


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
"""配置——环境变量与默认值。"""

import os
from dataclasses import dataclass
from pathlib import Path


# _load_dotenv: 从当前目录逐级向上加载 .env，直到家目录为止
def _load_dotenv():
    """从当前目录向上逐级查找并加载 .env，直到家目录。"""
    from dotenv import load_dotenv

    # 先找当前目录，再逐级向上找到家目录为止
    env_path = Path(".env")
    if not env_path.exists():
        cur = Path.cwd()
        home = Path.home()
        while cur != home and cur != cur.parent:
            candidate = cur / ".env"
            if candidate.exists():
                env_path = candidate
                break
            cur = cur.parent
    load_dotenv(env_path, override=False)


@dataclass
class Config:
    model: str = "gpt-5.5"
    api_key: str = ""
    base_url: str | None = None
    max_tokens: int = 4096
    temperature: float = 0.0
    max_context_tokens: int = 128_000
    provider: str = "openai"

    # from_env: 从环境变量读取配置，自动识别常见 key 与 provider 变量
    @classmethod
    def from_env(cls) -> "Config":
        # 若存在 .env 就加载（不覆盖已存在的环境变量）
        _load_dotenv()
        # 自动识别常见的环境变量
        api_key = (
            os.getenv("litmus_API_KEY")
            or os.getenv("OPENAI_API_KEY")
            or os.getenv("DEEPSEEK_API_KEY")
            or ""
        )
        return cls(
            model=os.getenv("litmus_MODEL", "gpt-5.5"),
            api_key=api_key,
            base_url=os.getenv("OPENAI_BASE_URL") or os.getenv("litmus_BASE_URL"),
            max_tokens=int(os.getenv("litmus_MAX_TOKENS", "4096")),
            temperature=float(os.getenv("litmus_TEMPERATURE", "0")),
            max_context_tokens=int(os.getenv("litmus_MAX_CONTEXT", "128000")),
            provider=os.getenv("litmus_PROVIDER", "openai"),
        )
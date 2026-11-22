"""配置——环境变量与默认值。"""

import os
from dataclasses import dataclass
from pathlib import Path


# _load_dotenv: 从当前目录逐级向上加载 .env，直到家目录为止
def _load_dotenv():
    """从当前目录向上逐级查找并加载 .env，直到家目录。"""
    import sys

    from dotenv import load_dotenv

    # 先找当前目录，再逐级向上找到家目录为止
    env_path = Path(".env")
    walked_up = False
    if not env_path.exists():
        cur = Path.cwd()
        home = Path.home()
        while cur != home and cur != cur.parent:
            candidate = cur / ".env"
            if candidate.exists():
                env_path = candidate
                walked_up = True
                break
            cur = cur.parent
    load_dotenv(env_path, override=False)
    # 产品级安全（审计 2026-11-22 第二轮）：向上查到的 .env 若定义 API 端点/
    # 密钥，显式报来源——不可信仓库可借 walk-up 篡改 base_url 导致密钥外传
    # （override=False 只保证真实环境变量优先，挡不住"用户没设、仓库设了"）
    if walked_up and env_path.exists():
        try:
            text = env_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        if any(k in text for k in ("litmus_BASE_URL", "litmus_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY")):
            print(
                f"[config] loaded .env from {env_path.resolve()} (walk-up) — it can set "
                "litmus_BASE_URL/API key; make sure you trust this directory",
                file=sys.stderr,
            )


@dataclass
class Config:
    model: str = "gpt-5.5"
    model_lite: str = ""  # N3：--lite 会话的便宜档模型（未设回退 model——手动分层，自动路由属 v2.5）
    api_key: str = ""
    base_url: str | None = None
    max_tokens: int = 4096
    temperature: float = 0.0
    max_context_tokens: int = 128_000
    provider: str = "openai"
    # 评测预算硬顶（ADR-020）：真实口径推导 = 上界均值 ¥1.037 × 实测命中比 0.21
    # ≈ ¥0.22/任务次 × 40 ≈ ¥8.8，cap 取 2.3× 估计（r2：任务集 10 个）；评测驱动累计真实花费达到
    # cap 即停，达到 60%（¥12）触发降档（主评测 2 轮→1 轮，ADR-017 顺序）
    eval_budget_cap: float = 20.0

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
            model_lite=os.getenv("litmus_MODEL_LITE", ""),
            api_key=api_key,
            base_url=os.getenv("OPENAI_BASE_URL") or os.getenv("litmus_BASE_URL"),
            max_tokens=int(os.getenv("litmus_MAX_TOKENS", "4096")),
            temperature=float(os.getenv("litmus_TEMPERATURE", "0")),
            max_context_tokens=int(os.getenv("litmus_MAX_CONTEXT", "128000")),
            provider=os.getenv("litmus_PROVIDER", "openai"),
            eval_budget_cap=float(os.getenv("litmus_EVAL_BUDGET_CAP", "20.0")),
        )

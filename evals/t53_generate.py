"""T5.3 半自动真跑·第一步（ADR-021）：策略 v2 候选生成器。

输入 = 主评测的失败归因（3 个双臂全败任务 + 各自的 issue 摘要 + 修补轮耗尽事实）；
一次 LLM 调用（模型硬锁 deepseek-flash）产出 3 个互斥杠杆的候选策略 body
（声明式提示词片段，≤60 词，英文——ADR-016 模型可见字符串不译）。
候选写入 evals/strategies/（v1 基线 + 3 个 v2 候选，status=candidate）。
**人工挑选后**才进入双闸门复测——模型不自动拍板（ADR-021 半自动决策）。

成本：一次调用 ≈¥0.05。输出：evals/strategies/ + 终端摘要。
"""

import sys

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, r"D:\computer\pycharm_house\Litmus-Agent\src")

from litmus.config import Config
from litmus.llm import LLM
from litmus.strategy import (
    StrategyMeta,
    write_strategy,
)

ROOT = r"D:\computer\pycharm_house\Litmus-Agent\evals\strategies"
MODEL_LOCK = "deepseek-flash"

FAILED = {
    "tblib-001": "Traceback serialization across process boundaries drops optional "
                 "attributes of OSError subclasses like TimeoutError (errno, statements).",
    "dateutil-001": "relativedelta yearday arithmetic mis-handles leap-year offsets "
                    "(yearday=366 resolves to the wrong date in non-leap years).",
    "click-001": "Sentinel member identity breaks under copy/deepcopy/pickle — "
                 "copy.copy(sentinel) no longer returns the singleton.",
}

LEVERS = [
    ("verify-first", "verify-first discipline"),
    ("single-hypothesis", "single root-cause hypothesis discipline"),
    ("differential-debugging", "differential debugging discipline"),
]


def main() -> int:
    cfg = Config.from_env()
    assert cfg.model == MODEL_LOCK, f"MODEL LOCK VIOLATED: {cfg.model!r}"
    assert cfg.api_key, ".env missing litmus_API_KEY"
    llm = LLM(cfg.model, cfg.api_key, cfg.base_url)

    digest = "\n".join(
        f"- {tid}: {desc}\n  (the agent exhausted 2 repair rounds; gate verdict: fail)"
        for tid, desc in FAILED.items()
    )
    prompt = (
        "You are designing strategy prompt fragments for a coding agent. "
        "The agent just failed 3 bug-fix tasks after exhausting its repair budget:\n\n"
        + digest
        + "\n\nWrite 3 candidate strategy fragments that would be injected at the "
        "edit stage of future attempts. Each fragment must take a DIFFERENT lever:\n"
        "1. verify-first discipline\n"
        "2. single root-cause hypothesis discipline\n"
        "3. differential debugging discipline\n\n"
        "Requirements: each fragment ≤60 words, English, imperative voice, "
        "no code inside the fragment (it is declarative data), "
        "and the three must be mutually distinct in mechanism.\n\n"
        "Output format (exactly):\n"
        "---CANDIDATE-1---\n<fragment 1>\n---CANDIDATE-2---\n<fragment 2>\n---CANDIDATE-3---\n<fragment 3>"
    )

    print("[1] 生成中（一次 LLM 调用，模型硬锁 deepseek-flash）…")
    resp = llm.chat(messages=[
        {"role": "system", "content": "You write concise strategy fragments for coding agents."},
        {"role": "user", "content": prompt},
    ])
    raw = resp.content
    cost = (llm.total_prompt_tokens * 1.0 + llm.total_completion_tokens * 4.0) / 1_000_000
    print(f"[2] 生成完成：in={llm.total_prompt_tokens} out={llm.total_completion_tokens} cost≈¥{cost:.3f}")

    parts = {}
    for block in raw.split("---CANDIDATE-")[1:]:
        tag, _, body = block.partition("---")
        parts[tag.strip()] = body.strip()
    assert len(parts) == 3, f"expected 3 candidates, got {len(parts)}"

    # v1 基线制品（历史成绩来自主评测任务口径）
    v1_scores = {
        "tblib-001": 0.0, "dateutil-001": 0.0, "click-001": 0.0,
        "validators-001": 1.0, "validators-002": 1.0, "validators-003": 1.0,
        "validators-004": 1.0, "pendulum-001": 1.0, "mdit-001": 1.0, "minidate-001": 1.0,
    }
    from litmus.strategy import StrategyEval as SE
    write_strategy(ROOT, StrategyMeta(
        name="strategy-v1", description="baseline: no strategy body (v1)",
    ), "", SE(name="strategy-v1", parent=None, scores=v1_scores, status="active"))

    levers = {tag: lever for tag, lever in
              (("1", LEVERS[0][0]), ("2", LEVERS[1][0]), ("3", LEVERS[2][0]))}
    for tag in ("1", "2", "3"):
        name = f"strategy-v2-{levers[tag]}"
        write_strategy(ROOT, StrategyMeta(
            name=name, description=f"candidate: {LEVERS[int(tag) - 1][1]} (auto-generated, T5.3 half-auto)",
        ), parts[tag], SE(name=name, parent="strategy-v1", scores={}, status="candidate"))
        print(f"[3] candidate: {name}")

    print("\n=== 三个候选（人工挑选，半自动核心）===")
    for tag, body in parts.items():
        lever = {"1": "verify-first", "2": "single-hypothesis", "3": "differential-debugging"}[tag]
        print(f"\n--- 候选 {tag}（{lever}）---")
        print(body)
    print("\n挑选后回复 a/b/c，进入双闸门复测。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

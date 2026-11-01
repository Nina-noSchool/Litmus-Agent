"""策略制品与离线闭环的治理件（T5.3，规格 §3.7，ADR-013/015，不变量 19）。

闭环流程（**人工在环**——触发、确认、拍板都是人，不做自动循环）：
收集失败案例 → 归因分布 → **人工**确认策略修改 → 固定回归集过闸门复测 →
**双闸门判定**（提升闸门：平均分变好；非退化闸门：既有任务一个都不许塌）
→ 通过则新策略转正、旧策略退役，否则如实记录 rejected。

四条治理纪律：
- **不变量 19（自进化产物纯声明式）**：策略制品只能是数据——skill.md 的
  frontmatter 字段封闭（封闭 schema 里藏不进可执行代码），body 是提示词
  文本，闭环**永不执行**制品内容、只做插值。加载器拒绝一切未知字段；
- **双闸门**（ADR-013）：新策略变好的同时，既有任务的分数一个都不许塌——
  两道闸各给 reasons，挡下的尝试照实留账（loop.jsonl 的 rejected 记录）；
- **谱系即目录树**：strategies/{name}/ = skill.md + eval.json（分数与
  parent 指针），随 git 治理（commit 即历史，git tag 由人工在转正时打）；
- **措辞边界**（ADR-015）：这是"受治理的进化闭环（人工在环）/ RSI 基础
  设施"——不得说"自进化 Agent"（自动多代在 v3，触发条件未满足）。

模型可见字符串英文（ADR-016）。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .events import Event

__all__ = [
    "GateResult",
    "StrategyEval",
    "StrategyMeta",
    "attribution_distribution",
    "load_strategy",
    "loop_record",
    "promote",
    "render_lineage_mermaid",
    "retire",
    "two_gate",
    "write_strategy",
]

# frontmatter 封闭字段集（不变量 19：schema 之外的字段直接拒绝——
# "策略制品只能是数据"的执行形态是"没有第二个字段能藏东西"）
_META_KEYS = frozenset({"name", "description", "globs", "alwaysApply", "parent"})


class StrategyMeta(BaseModel):
    """skill.md frontmatter：元数据封闭集（描述/作用域/谱系指针）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    name: str
    description: str
    globs: list[str] = Field(default_factory=list)
    alwaysApply: bool = False
    parent: str | None = None


class StrategyEval(BaseModel):
    """eval.json：该版本的回归集分数与谱系状态（转正/退役）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    name: str
    parent: str | None = None
    scores: dict[str, float] = Field(default_factory=dict)  # task_id -> score(0..1)
    status: str = "active"  # active / retired
    ts: float = Field(default_factory=time.time)


class GateResult(BaseModel):
    """双闸门判定结论（两道闸的理由分开列，挡下的尝试照实留账）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    passed: bool
    reasons: list[str] = Field(default_factory=list)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# ---- 策略制品（纯声明式）----


def write_strategy(root: Path, meta: StrategyMeta, body: str, eval_: StrategyEval) -> Path:
    """写 strategies/{name}/：skill.md（frontmatter + 提示词正文）+ eval.json。"""
    if meta.name != eval_.name:
        raise ValueError("meta.name and eval.name must agree")
    lines = ["---", f"name: {meta.name}", f"description: {meta.description}"]
    lines.append("globs: " + json.dumps(meta.globs))
    lines.append(f"alwaysApply: {str(meta.alwaysApply).lower()}")
    lines.append(f"parent: {meta.parent if meta.parent else 'null'}")
    lines.append("---")
    skill = "\n".join(lines) + "\n\n" + body + "\n"
    d = Path(root) / meta.name
    _atomic_write(d / "skill.md", skill)
    _atomic_write(d / "eval.json", json.dumps(eval_.model_dump(), ensure_ascii=False, indent=2) + "\n")
    return d


def load_strategy(root: Path, name: str) -> tuple[StrategyMeta, str, StrategyEval]:
    """读策略：frontmatter 封闭解析（未知字段拒绝），body 是数据不是代码。"""
    d = Path(root) / name
    skill = (d / "skill.md").read_text(encoding="utf-8")
    parts = skill.split("---")
    if len(parts) < 3 or parts[0].strip():
        raise ValueError(f"{name}: skill.md must start with frontmatter block")
    raw_meta: dict = {}
    for line in parts[1].strip().splitlines():
        if not line.strip():
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        if key not in _META_KEYS:
            raise ValueError(f"{name}: unknown frontmatter key {key!r} (closed schema, invariant 19)")
        raw_meta[key] = value.strip()
    if isinstance(raw_meta.get("globs"), str):
        raw_meta["globs"] = json.loads(raw_meta["globs"])
    if raw_meta.get("parent") == "null":
        raw_meta["parent"] = None
    if raw_meta.get("alwaysApply") in ("true", "false"):
        raw_meta["alwaysApply"] = raw_meta["alwaysApply"] == "true"
    meta = StrategyMeta(**raw_meta)
    body = "---".join(parts[2:]).strip("\n")
    eval_ = StrategyEval.model_validate(json.loads((d / "eval.json").read_text(encoding="utf-8")))
    return meta, body, eval_


def promote(root: Path, name: str) -> None:
    """转正（status=active）；同根其它 active 全部退役（单现役纪律）。"""
    for d in sorted(Path(root).iterdir()):
        if not d.is_dir():
            continue
        eval_path = d / "eval.json"
        if not eval_path.exists():
            continue
        eval_ = StrategyEval.model_validate(json.loads(eval_path.read_text(encoding="utf-8")))
        new_status = "active" if d.name == name else "retired"
        if eval_.status == new_status:
            continue
        eval_.status = new_status
        _atomic_write(eval_path, json.dumps(eval_.model_dump(), ensure_ascii=False, indent=2) + "\n")


def retire(root: Path, name: str) -> None:
    """退役（status=retired）——双闸门挡下时回滚到前一现役版的手动入口。"""
    eval_path = Path(root) / name / "eval.json"
    eval_ = StrategyEval.model_validate(json.loads(eval_path.read_text(encoding="utf-8")))
    eval_.status = "retired"
    _atomic_write(eval_path, json.dumps(eval_.model_dump(), ensure_ascii=False, indent=2) + "\n")


# ---- 归因分布（§3.7：调优从"凭感觉改 prompt"变成有优先级的工程操作）----


def attribution_distribution(events: list[Event]) -> dict[str, int]:
    """统计事件流里的 failure_class 分布（VERIFY→REPAIR 边产出，payload 携带）。"""
    dist: dict[str, int] = {}
    for e in events:
        fc = e.payload.get("failure_class")
        if isinstance(fc, str):
            dist[fc] = dist.get(fc, 0) + 1
    return dict(sorted(dist.items(), key=lambda kv: -kv[1]))


# ---- 双闸门（ADR-013）----


def two_gate(
    old_scores: dict[str, float],
    new_scores: dict[str, float],
    *,
    min_gain: float = 0.0,
    max_regression: float = 0.0,
) -> GateResult:
    """提升闸门 + 非退化闸门：新策略平均分必须变好，且既有任务一个都不许塌。

    比对域 = 旧策略跑过的任务集（可比性）；新任务只进平均不参与退化检查。
    """
    reasons: list[str] = []
    common = sorted(set(old_scores) & set(new_scores))
    if not common:
        return GateResult(passed=False, reasons=["no overlapping tasks between old and new scores"])
    old_avg = sum(old_scores[t] for t in common) / len(common)
    new_avg = sum(new_scores[t] for t in common) / len(common)
    if new_avg <= old_avg + min_gain:
        reasons.append(f"improvement gate: avg {old_avg:.3f} -> {new_avg:.3f} (gain <= min_gain {min_gain})")
    for t in common:
        if new_scores[t] < old_scores[t] - max_regression:
            reasons.append(f"non-regression gate: {t} {old_scores[t]:.3f} -> {new_scores[t]:.3f}")
    return GateResult(passed=not reasons, reasons=reasons)


# ---- 谱系渲染（M6 报告消费的 mermaid 形态）----


def render_lineage_mermaid(evals: list[StrategyEval]) -> str:
    """策略谱系图：节点 = 版本（平均分 + 状态），边 = parent 指针。"""
    lines = ["graph LR"]
    for e in sorted(evals, key=lambda x: x.name):
        avg = sum(e.scores.values()) / len(e.scores) if e.scores else 0.0
        label = f"{e.name}\\navg={avg:.2f} ({e.status})"
        lines.append(f'  {e.name}["{label}"]')
    by_name = {e.name: e for e in evals}
    for e in sorted(evals, key=lambda x: x.name):
        if e.parent and e.parent in by_name:
            lines.append(f"  {e.parent} --> {e.name}")
    return "\n".join(lines)


# ---- 闭环留账（what/why/rejected）----


def loop_record(root: Path, *, old: str, new: str, gate: GateResult, decision: str, note: str = "") -> None:
    """一次策略调整的决策留账（通过 = 转正依据；拒绝 = rejected 证据）。"""
    _atomic_write_root = Path(root)
    entry = {
        "ts": time.time(),
        "old": old,
        "new": new,
        "passed": gate.passed,
        "reasons": gate.reasons,
        "decision": decision,
        "note": note,
    }
    path = _atomic_write_root / "loop.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab") as fh:  # events.py 同款追加形态
        fh.write((json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())

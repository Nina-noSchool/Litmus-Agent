"""失败-修复对与 feedback 的记忆存储（T5.1，规格 §3.4 硬边界，ADR-013）。

四条硬边界（全部代码强制，不靠自觉）：
- **no-self-echo**：条目必须带验证闸门的 pass verdict 作为入库凭证——agent
  自己声称的"修好了"不算数。verdict != "pass" 的 add() 当场拒收；
- **指纹过滤**：recall 必须显式给 env_fp + repo_fp，不匹配的条目不注入。
  env_fp 只保证"同环境"不保证"同仓库"（ADR-013：缺仓库维度会把 A 仓库的
  经验注入 B 仓库任务）；repo_fp = repo remote + 基线 commit；
- **墓碑**：失效/淘汰条目打墓碑（tombstones.jsonl）而非删除——盘上账目可
  审计；墓碑在 add 与 recall 两端拦截：recall 不注入，**复活的重新入库也
  拒收**（防失效记忆从旧事件或派生路径被重新推导回来注入——追加式存储
  没有失效机制等于一个会缓慢投毒的记忆）；
- **封闭分类 + JSONL 单一存储**：error_class 限五值枚举（六域归因对齐，
  permission_error 为 v2.5 预留）；存储 = pairs/feedback/tombstones 三个
  JSONL，无 SQLite、无向量检索、无知识图谱——检索 = 错误类别 + 关键词
  过滤（确定性，事件级重放不受影响）；条目封顶 200，超限淘汰最旧（淘汰
  即墓碑：移入 tombstones.jsonl，账不消失）。

feedback 类型（正/负都记）：只记负反馈会让 agent 过度谨慎、偏离已验证的
好方向；同受 no-self-echo 与条目上限约束。模型可见字符串英文（ADR-016）。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "ERROR_CLASSES",
    "FailureRepairPair",
    "FeedbackEntry",
    "MemoryStore",
    "entry_key",
    "render_pair",
]

# 封闭归因分类法（§3.7 四类 + permission_error 预留；budget/model 由附属统计覆盖）
ERROR_CLASSES = frozenset(
    {"plan_error", "localization_error", "edit_error", "verification_env_error", "permission_error"}
)

# 条目 key 的合法形态（墓碑锚与复活拦截共用）
_KEY_RE_REPR = r"[0-9a-f]{16}"


class FailureRepairPair(BaseModel):
    """一条经验：什么环境下、什么仓库、什么错误、怎么修的、闸门怎么说。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    env_fp: str  # 环境指纹（不变量 13：锁 + 镜像 + 评测参数 + 语言版本）
    repo_fp: str  # 仓库指纹 = repo remote + 基线 commit（ADR-013）
    error_class: str  # 六域归因枚举（封闭）
    failure_summary: str
    strategy: str  # 修复策略要点
    verdict: str  # no-self-echo 凭证：必须为 "pass"
    ts: float = Field(default_factory=time.time)


class FeedbackEntry(BaseModel):
    """风格反馈（正/负都记）：针对什么、说了什么、挂在哪条 pass 凭证下。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    polarity: str  # positive / negative（封闭）
    subject: str  # 针对的面（文件/符号/风格域）
    text: str
    verdict: str = "pass"  # no-self-echo 同款凭证
    ts: float = Field(default_factory=time.time)


def entry_key(pair: FailureRepairPair) -> str:
    """条目内容指纹（ts 不参与——重新推导出的同内容条目 = 同一条，复活拦截靠它）。"""
    payload = json.dumps(
        {
            "env_fp": pair.env_fp,
            "repo_fp": pair.repo_fp,
            "error_class": pair.error_class,
            "failure_summary": pair.failure_summary,
            "strategy": pair.strategy,
            "verdict": pair.verdict,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def render_pair(pair: FailureRepairPair) -> str:
    """注入形态（T5.2 消费）：一行经验。"""
    return f"[{pair.error_class}] {pair.failure_summary} -> {pair.strategy}"


def _append_jsonl(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n"
    with open(path, "ab") as fh:  # events.py 同款追加形态（fsync 落盘）
        fh.write(line.encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out: list[dict] = []
    lines = path.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            if i == len(lines) - 1:
                continue  # 撕裂尾行（崩溃残渣）容忍，与 events.py 同口径
            raise  # 中段损坏照实抛错——账目损坏必须响
    return out


class MemoryStore:
    """pairs/feedback/tombstones 三本 JSONL 账。追加式 + 墓碑失效 + 容量封顶。"""

    def __init__(self, memory_dir: Path, capacity: int = 200):
        self.dir = Path(memory_dir)
        self.capacity = capacity
        self._pairs_path = self.dir / "pairs.jsonl"
        self._feedback_path = self.dir / "feedback.jsonl"
        self._tombstones_path = self.dir / "tombstones.jsonl"

    # ---- 读侧 ----

    def _active_pairs(self) -> list[FailureRepairPair]:
        return [FailureRepairPair.model_validate(d) for d in _read_jsonl(self._pairs_path)]

    def _tombstoned(self) -> set[str]:
        keys: set[str] = set()
        for d in _read_jsonl(self._tombstones_path):
            key = d.get("key", "")
            if isinstance(key, str) and len(key) == 16:
                keys.add(key)
        return keys

    # ---- 写侧：失败-修复对 ----

    def add(self, pair: FailureRepairPair) -> str:
        """入库（no-self-echo：无 pass 凭证拒收；墓碑拦截复活；去重；封顶淘汰）。"""
        if pair.verdict != "pass":
            raise ValueError(
                f"no-self-echo: entry requires a gate pass verdict as credential, got {pair.verdict!r}"
            )
        if pair.error_class not in ERROR_CLASSES:
            raise ValueError(f"closed taxonomy: unknown error_class {pair.error_class!r}")
        key = entry_key(pair)
        if key in self._tombstoned():
            raise ValueError(f"tombstoned entry rejected (resurrection blocked): {key}")
        if any(entry_key(p) == key for p in self._active_pairs()):
            return key  # 已在册：幂等
        _append_jsonl(self._pairs_path, pair.model_dump())
        self._evict()
        return key

    def _evict(self) -> None:
        """容量封顶：淘汰最旧（淘汰即墓碑——移入 tombstones.jsonl，账不消失）。"""
        pairs = self._active_pairs()
        if len(pairs) <= self.capacity:
            return
        pairs.sort(key=lambda p: p.ts)
        evicted, kept = pairs[: len(pairs) - self.capacity], pairs[len(pairs) - self.capacity :]
        for p in evicted:
            _append_jsonl(
                self._tombstones_path,
                {"key": entry_key(p), "reason": "evicted: capacity", "ts": time.time()},
            )
        self._rewrite_pairs(kept)

    def _rewrite_pairs(self, pairs: list[FailureRepairPair]) -> None:
        """整账原子重写（tmp + replace，崩溃不留半截账）。"""
        self._pairs_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._pairs_path.with_name(self._pairs_path.name + ".tmp")
        body = "".join(
            json.dumps(p.model_dump(), ensure_ascii=False, sort_keys=True) + "\n" for p in pairs
        ).encode("utf-8")
        with open(tmp, "ab") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._pairs_path)

    # ---- 写侧：feedback ----

    def add_feedback(self, fb: FeedbackEntry) -> None:
        """正/负反馈都收（no-self-echo 同款凭证约束）。"""
        if fb.verdict != "pass":
            raise ValueError(f"no-self-echo: feedback requires a gate pass verdict, got {fb.verdict!r}")
        if fb.polarity not in ("positive", "negative"):
            raise ValueError(f"closed polarity: {fb.polarity!r} (positive/negative only)")
        _append_jsonl(self._feedback_path, fb.model_dump())
        entries = self.recall_feedback()
        if len(entries) > self.capacity:
            entries.sort(key=lambda f: f.ts)
            kept = entries[len(entries) - self.capacity :]
            body = "".join(
                json.dumps(f.model_dump(), ensure_ascii=False, sort_keys=True) + "\n" for f in kept
            ).encode("utf-8")
            tmp = self._feedback_path.with_name(self._feedback_path.name + ".tmp")
            with open(tmp, "ab") as fh:
                fh.write(body)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._feedback_path)

    # ---- 检索 ----

    def recall(
        self,
        error_class: str,
        keywords: list[str],
        *,
        env_fp: str,
        repo_fp: str,
        k: int = 5,
        authority_check: Callable[[FailureRepairPair], bool] | None = None,
    ) -> list[FailureRepairPair]:
        """按错误类别 + 关键词检索 Top-K。

        指纹过滤是强制的（env_fp/repo_fp 必传且必须相等）——这是接口形状
        强制的纪律，调用方想绕过只能在显式意识下改这里。authority_check
        为注入前权威复核（对应仓库/文件/符号仍存在），失败者本次不注入。
        """
        tomb = self._tombstoned()
        kw = [w.lower() for w in keywords if w]
        scored: list[tuple[int, FailureRepairPair]] = []
        for p in self._active_pairs():
            if entry_key(p) in tomb:
                continue  # 墓碑拦截
            if p.env_fp != env_fp or p.repo_fp != repo_fp:
                continue  # 指纹过滤（环境 + 仓库双维度）
            if p.error_class != error_class:
                continue  # 封闭类别精确匹配
            if authority_check is not None and not authority_check(p):
                continue  # 权威复核失败：本次不注入（不自动墓碑——复核是瞬态的）
            text = (p.failure_summary + "\n" + p.strategy).lower()
            score = sum(1 for w in set(kw) if w in text)
            if kw and score == 0:
                continue  # 有关键词就要有命中（过滤语义，§3.4）
            scored.append((score, p))
        scored.sort(key=lambda s: (-s[0], -s[1].ts))
        return [p for _, p in scored[:k]]

    def recall_feedback(self, polarity: str | None = None) -> list[FeedbackEntry]:
        entries = [FeedbackEntry.model_validate(d) for d in _read_jsonl(self._feedback_path)]
        if polarity is not None:
            entries = [f for f in entries if f.polarity == polarity]
        return sorted(entries, key=lambda f: f.ts)

    # ---- 失效 ----

    def tombstone(self, key: str, reason: str) -> None:
        """打墓碑：recall 不再注入、重复入库被拒（key 由 entry_key 生成，16 hex）。"""
        if len(key) != 16 or any(c not in "0123456789abcdef" for c in key):
            raise ValueError(f"invalid entry key: {key!r}")
        _append_jsonl(self._tombstones_path, {"key": key, "reason": reason, "ts": time.time()})

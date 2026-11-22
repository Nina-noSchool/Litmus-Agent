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
  permission_error 为 v2.5 预留）；存储 = pairs/feedback/tombstones/demotions
  四本 JSONL（+ incidents/modes 事件账），无 SQLite、无向量库、无知识图谱。
  检索双通道：**exact**（类别 + 关键词硬过滤）与 **ranked**（BM25 同类别
  加成）——都是账本上的纯函数（确定性可重放，事件级重放不受影响）；
  条目封顶 200，超限淘汰最旧（淘汰即墓碑：移入 tombstones.jsonl，账不消失）。
  对照 Mem0/Letta/Graphiti 的取舍：记忆写入是物化不是抽取（证据本是结构化
  事件），时效用世界树/文件哈希内容寻址而不是时间戳——审计优先的架构裁决
  不是能力缺口（ADR-014）。

feedback 类型（正/负都记）：只记负反馈会让 agent 过度谨慎、偏离已验证的
好方向；同受 no-self-echo 与条目上限约束。模型可见字符串英文（ADR-016）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field
from rank_bm25 import BM25Okapi

from .ctxgov import estimate_tokens
from .events import Event, StateStore
from .guards import redact as _guard_redact

__all__ = [
    "ERROR_CLASSES",
    "FailureRepairPair",
    "FeedbackEntry",
    "GateIncident",
    "InjectedMemory",
    "MemoryStore",
    "ModeRecord",
    "ScrutinyBoost",
    "default_authority_check",
    "digest_files",
    "entry_key",
    "incident_key",
    "inject_for_plan",
    "render_pair",
    "reuse_score",
]

# 封闭归因分类法（§3.7 四类 + permission_error 预留；budget/model 由附属统计覆盖）
ERROR_CLASSES = frozenset(
    {"plan_error", "localization_error", "edit_error", "verification_env_error", "permission_error"}
)

# 条目 key 的合法形态（墓碑锚与复活拦截共用）
_KEY_RE_REPR = r"[0-9a-f]{16}"


class FailureRepairPair(BaseModel):
    """一条经验：什么环境下、什么仓库、什么错误、怎么修的、闸门怎么说。

    tree_hash（ADR-032④）：事件发生时的世界树——空 = 旧数据兼容（不过
    新鲜度检查照常注入）；非空 mismatch 降级，与 incidents 同标准。
    """

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    env_fp: str  # 环境指纹（不变量 13：锁 + 镜像 + 评测参数 + 语言版本）
    repo_fp: str  # 仓库指纹 = repo remote + 基线 commit（ADR-013）
    error_class: str  # 六域归因枚举（封闭）
    failure_summary: str
    strategy: str  # 修复策略要点
    verdict: str  # no-self-echo 凭证：必须为 "pass"
    tree_hash: str = ""  # 世界树锚（空 = 旧数据兼容）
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
    """条目内容指纹（ts 不参与——重新推导出的同内容条目 = 同一条，复活拦截靠它）。

    tree_hash 参与键（ADR-032④）——不同世界修出的同文案是不同经验。
    """
    payload = json.dumps(
        {
            "env_fp": pair.env_fp,
            "repo_fp": pair.repo_fp,
            "error_class": pair.error_class,
            "failure_summary": pair.failure_summary,
            "strategy": pair.strategy,
            "verdict": pair.verdict,
            "tree_hash": pair.tree_hash,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def render_pair(pair: FailureRepairPair) -> str:
    """注入形态（T5.2 消费）：一行经验。注入面过 ADR-030 脱敏（ADR-033④）——
    记忆卡是跨会话的持久注入面，与事件账同防线。"""
    return _guard_redact(f"[{pair.error_class}] {pair.failure_summary} -> {pair.strategy}")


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
        # ADR-024：闸门事件账（情景记忆）与其派生模式账（consolidate 产物）。
        # 与 pairs 共用同一目录与同一 tombstones 账——失效语义全仓一致。
        self._incidents_path = self.dir / "incidents.jsonl"
        self._modes_path = self.dir / "modes.jsonl"
        # ADR-033②：自我纠错账（demote/redeem 追加式）——反证降级可逆，
        # 与 tombstone（不可逆、拦复活）语义分离
        self._demotions_path = self.dir / "demotions.jsonl"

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

    def _demoted(self) -> set[str]:
        """当前降级中的条目键（demotions.jsonl 最新动作 = demote）。"""
        state: dict[str, str] = {}
        for d in _read_jsonl(self._demotions_path):
            key = d.get("key", "")
            action = d.get("action", "")
            if isinstance(key, str) and key:
                state[key] = action
        return {k for k, a in state.items() if a == "demote"}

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
        demoted = self._demoted()
        kw = [w.lower() for w in keywords if w]
        scored: list[tuple[int, FailureRepairPair]] = []
        for p in self._active_pairs():
            if entry_key(p) in tomb:
                continue  # 墓碑拦截
            if entry_key(p) in demoted:
                continue  # 自我纠错降级拦截（arbitrate 反证；可逆，redeem 后恢复）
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

    def recall_ranked(
        self,
        query: str,
        *,
        env_fp: str,
        repo_fp: str,
        k: int = 5,
        error_class: str | None = None,
        authority_check: Callable[[FailureRepairPair], bool] | None = None,
    ) -> list[tuple[FailureRepairPair, float]]:
        """BM25 通道（ADR-033③）：类别从硬过滤放宽为 1.5× 同类别加成。

        动机：本任务是 edit_error、相关经验标的是 localization_error 时，
        exact 通道召回为零——经验的价值不因归因分类法的一个标签而消失。
        纪律不变量保持：指纹/墓碑/降级过滤强制、BM25 是账本上的纯函数
        （同账本同查询必出同结果——事件级重放不受影响）。返回 [(pair, score)]
        按分降序；query 无有效 token 返回空（宁缺不猜）。

        诚实边界：BM25Okapi 的 idf = log((N-n+0.5)/(n+0.5))——词出现在
        ≥N/2 篇时 idf≤0（log(1)=0），**小账本（条目数少）上 BM25 无区分度
        ，ranked 通道退化为时间序**。这是数学属性不是缺陷；exact 通道不受
        影响，规模化的账本（条目 >> 类别数）上 ranked 才有增益。
        """
        tomb = self._tombstoned()
        demoted = self._demoted()
        candidates: list[FailureRepairPair] = []
        for p in self._active_pairs():
            if entry_key(p) in tomb or entry_key(p) in demoted:
                continue
            if p.env_fp != env_fp or p.repo_fp != repo_fp:
                continue
            if authority_check is not None and not authority_check(p):
                continue
            candidates.append(p)
        q_tokens = _bm25_tokens(query)
        if not candidates or not q_tokens:
            return []
        corpus = []
        for p in candidates:
            toks = _bm25_tokens(p.failure_summary + "\n" + p.strategy) or [p.error_class]
            corpus.append(toks)
        bm25 = BM25Okapi(corpus)
        raw = bm25.get_scores(q_tokens)
        scored = [
            (
                float(raw[i]) * (1.5 if (error_class is None or p.error_class == error_class) else 1.0),
                p,
            )
            for i, p in enumerate(candidates)
        ]
        scored.sort(key=lambda s: (-s[0], -s[1].ts))
        return [(p, s) for s, p in scored[:k]]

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

    # ---- pairs_for（ADR-032：按仓库族取在册 pairs，墓碑过滤） ----

    def pairs_for(self, repo_fp: str) -> list[FailureRepairPair]:
        """该仓库家族的在册失败-修复对（墓碑 + 自我纠错降级过滤；供 card_v2 渲染）。"""
        tomb = self._tombstoned()
        demoted = self._demoted()
        return [
            p
            for p in self._active_pairs()
            if p.repo_fp == repo_fp
            and entry_key(p) not in tomb
            and entry_key(p) not in demoted
        ]

    # ---- ADR-032：卡片 v2（incidents 计数 + pairs 策略行，构造性配额） ----

    def card_v2(
        self,
        repo_fp: str,
        current_tree: str | None = None,
        max_pairs: int = 3,
        max_modes: int = 3,
    ) -> str:
        """v2 卡（模型可见，英文，ADR-016）：incident 计数 + 失败-修复策略行。

        配额是构造性的：pairs ≤max_pairs（各 120 字符截断）+ modes ≤max_modes
        ——总卡 ~800 字符上限，不依赖事后截断。pairs 新鲜度：tree_hash 空 =
        旧数据兼容照常注入；非空 mismatch = 降级不注入（与 incidents 同标准）。
        """
        pairs = [
            p
            for p in self.pairs_for(repo_fp)
            if (not p.tree_hash) or (current_tree is not None and p.tree_hash == current_tree)
        ][:max_pairs]
        incidents = self.incidents(repo_fp)
        if not incidents and not pairs:
            return ""

        if incidents:
            latest = max(incidents, key=lambda i: i.ts)
            stale = current_tree is not None and current_tree != latest.tree_hash
        else:
            stale = False
        head = (
            "[MEMORY] historical incident hints for this repo "
            "(world tree changed since last incident; background only, "
            "not grounds for any verdict):"
            if stale
            else "[MEMORY] gate-verified incident history for this repo "
            f"(tree {max(incidents, key=lambda i: i.ts).tree_hash[:12] if incidents else 'n/a'}):"
        )

        lines = [head]
        for m in _cluster(incidents)[:max_modes]:
            lines.append(f"- {m.count}x verdict={m.verdict} rule={m.rule} flags=[{'|'.join(m.flags)}]")
        for p in pairs:
            lines.append(
                f"- [{p.error_class}] {p.failure_summary[:120]} -> {p.strategy[:120]} (gate-verified)"
            )
        lines.append(
            "note: incidents are gate-produced evidence (never agent self-report); "
            "unknown is never a pass."
        )
        return _guard_redact("\n".join(lines))

    # ---- ADR-024：闸门事件（情景记忆）----

    def add_incident(self, inc: GateIncident) -> str:
        """闸门事件入账。凭证 = 封闭来源枚举 + 世界树锚；墓碑拦截复活；幂等。

        agent 侧没有合法入口（source 封闭为 gate/eval）——self-echo 从类型上
        被排除；fail/unknown 由此首次成为可信记忆。
        """
        if inc.source not in _INCIDENT_SOURCES:
            raise ValueError(f"closed source: {inc.source!r} (gate/eval only)")
        if inc.verdict not in _INCIDENT_VERDICTS:
            raise ValueError(f"closed verdict: {inc.verdict!r} (pass/fail/unknown only)")
        if len(inc.tree_hash) < 8 or any(c not in "0123456789abcdef" for c in inc.tree_hash):
            raise ValueError(f"tree_hash must be >=8 hex chars (world anchor), got {inc.tree_hash!r}")
        key = incident_key(inc)
        if key in self._tombstoned():
            raise ValueError(f"tombstoned incident rejected (resurrection blocked): {key}")
        if any(incident_key(i) == key for i in self.incidents()):
            return key  # 已在册：幂等
        _append_jsonl(self._incidents_path, inc.model_dump())
        return key

    def incidents(self, repo_fp: str | None = None) -> list[GateIncident]:
        """在册事件（**墓碑过滤**——与 pairs 的 recall 同一失效纪律）。

        打墓碑的事件不再进仓库卡 / 聚类 / 加严回灌，只留在 incidents.jsonl
        原始账里可供审计（墓碑不删账）。复活拦截在 add_incident 的墓碑检查
        处，先于本方法的幂等去重——过滤不影响复活语义。
        """
        tomb = self._tombstoned()
        out: list[GateIncident] = []
        for d in _read_jsonl(self._incidents_path):
            inc = GateIncident.model_validate(d)
            if incident_key(inc) in tomb:
                continue
            if repo_fp is not None and inc.repo_fp != repo_fp:
                continue
            out.append(inc)
        return out

    def consolidate(self) -> list[ModeRecord]:
        """睡眠期整理：事件 → 签名聚类 → 模式账（整账原子重写，可重复执行）。

        零 LLM、零 token——证据本来就是结构化事件，记忆写入是物化不是抽取。
        """
        records = _cluster(self.incidents())
        _rewrite_jsonl(self._modes_path, [r.model_dump() for r in records])
        return records

    def modes(self, repo_fp: str | None = None) -> list[ModeRecord]:
        out = [ModeRecord.model_validate(d) for d in _read_jsonl(self._modes_path)]
        if repo_fp is not None:
            out = [m for m in out if m.repo_fp == repo_fp]
        return out

    def card_for(self, repo_fp: str, current_tree: str | None = None) -> str:
        """仓库卡：该仓库的闸门事件史（新鲜度降级由 render_incident_card 负责）。"""
        return render_incident_card(self.incidents(repo_fp), current_tree)

    def scrutiny_for(
        self,
        repo_fp: str,
        current_tree: str,
        current_files: Callable[[str], str | None] | None = None,
    ) -> ScrutinyBoost | None:
        """加严回灌（单向阀出口）：两级新鲜度锚，只有加严出口，永远无放行语义。

        - **树级**（原口径）：最新事件与当前世界树一致 → 同树 fail/unknown 全部加严；
        - **坑位级**（ADR-033① 细化）：世界树变了，但事件记录过 file_digests
          且证据文件至今逐字节未变（current_files 供给当前摘要）——世界变了
          但坑大概率还在，加严照常生效（Graphiti 实体级有效期的内容寻址版）；
        - 都不满足 → None（旧世界的坑不约束新世界）；只有 pass → None。

        current_files = 相对路径 → 当前 sha256（缺失返回 None）——digest_files
        是其现成实现。旧账无 file_digests 的坑位锚回退不触发（如实降级）。
        """
        incidents = self.incidents(repo_fp)
        if not incidents:
            return None
        latest = max(incidents, key=lambda i: i.ts)
        if latest.tree_hash == current_tree:
            bad = [
                i
                for i in incidents
                if i.verdict in ("fail", "unknown") and i.tree_hash == current_tree
            ]
            anchor = "tree"
        elif current_files is not None:
            bad = [
                i
                for i in incidents
                if i.verdict in ("fail", "unknown") and _pit_anchored(i, current_files)
            ]
            anchor = "pit"
        else:
            return None
        if not bad:
            return None
        watch = tuple(
            dict.fromkeys(p.split(":")[0] for i in bad for p in i.evidence if p)
        )[:5]
        return ScrutinyBoost(
            force_mutation=True,
            watch_paths=watch,
            reason=f"{len(bad)} fresh gate failure(s)/unknown(s) on this repo ({anchor}-anchored)",
        )

    def arbitrate(self) -> list[str]:
        """睡眠期自我纠错（ADR-033②）：确定性、零 token、幂等可重跑。

        - **反证降级**：pair 有世界树锚（tree_hash 非空），存在同树、晚于
          入册、verdict∈(fail/unknown) 的闸门事件，且事件证据文件与策略目标
          相交（路径/文件名匹配，与 reuse_score 同口径）——策略在该世界已被
          现实反证 → demote（recall/pairs_for/card_v2 不再注入）；
        - **平反解除**：已降级策略的同树同坑 pass 事件 → redeem（恢复注入）。

        与 tombstone 的分工：降级**可逆**（现实是动态的），墓碑不可逆且拦
        复活——demotions.jsonl 追加式留账，裁决链可审计。证据文件为空的事件
        （eval 物化口径）不构成反证面——机制如实不触发，不冒充已裁决。
        """
        actions: list[str] = []
        state: dict[str, str] = {}
        for d in _read_jsonl(self._demotions_path):
            state[d["key"]] = d["action"]
        tomb = self._tombstoned()
        incidents = self.incidents()
        pairs = self._active_pairs()

        for p in pairs:
            key = entry_key(p)
            if not p.tree_hash or key in tomb or state.get(key) == "demote":
                continue
            targets = _targets_all(p)
            if not targets:
                continue
            contra = [
                i
                for i in incidents
                if i.verdict in ("fail", "unknown")
                and i.tree_hash == p.tree_hash
                and i.ts > p.ts
                and _overlaps(i, targets)
            ]
            if contra:
                trigger = max(contra, key=lambda i: i.ts)
                state[key] = "demote"
                _append_jsonl(
                    self._demotions_path,
                    {
                        "key": key,
                        "action": "demote",
                        "reason": f"contradicted by gate {trigger.verdict} on same tree",
                        "incident": incident_key(trigger),
                        "ts": time.time(),
                    },
                )
                actions.append(f"demote {key}: contradicted by {trigger.task_id}/{trigger.verdict}")

        for key, action in list(state.items()):
            if action != "demote":
                continue
            p = next((x for x in pairs if entry_key(x) == key), None)
            if p is None:
                continue
            redeem = [
                i
                for i in incidents
                if i.verdict == "pass"
                and i.tree_hash == p.tree_hash
                and i.ts > p.ts
                and _overlaps(i, _targets_all(p))
            ]
            if redeem:
                trigger = max(redeem, key=lambda i: i.ts)
                state[key] = "redeem"
                _append_jsonl(
                    self._demotions_path,
                    {
                        "key": key,
                        "action": "redeem",
                        "reason": "redeemed by gate pass on same tree",
                        "incident": incident_key(trigger),
                        "ts": time.time(),
                    },
                )
                actions.append(f"redeem {key}: redeemed by {trigger.task_id}/pass")
        return actions


# ---- T5.2：PLAN 注入 + 策略复用率 ----

# 复用率比对目标（语言参数化，ADR-035 延伸）：路径（强目标）+ 标识符（弱目标）。
# python = .py 路径 + 蛇形命名；java = .java 路径 + 驼峰/帕斯卡命名（至少一个
# 内部大写——单帽子词如 "Plan" 不算，控制误报面）。散文词不进目标；
# 不引任何"语义相关性"判定（确定性口径）。
_LANGUAGE_TARGET_RE = {
    "python": (
        re.compile(r"[\w./\\-]+\.py"),
        re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b"),
    ),
    "java": (
        re.compile(r"[\w./\\-]+\.java"),
        re.compile(r"\b(?:[a-z]+(?:[A-Z][a-z0-9]*)+|[A-Z][a-z0-9]*(?:[A-Z][a-z0-9]*)+)\b"),
    ),
}
_LANGUAGE_SUFFIX = {"python": ".py", "java": ".java"}
# 仲裁用语言无关抽取（坑位文件交集不挑语言）：双语言路径 + 双命名法并集
_ALL_PATH_RE = re.compile(r"[\w./\\-]+\.(?:py|java)")
_ALL_IDENT_RE = re.compile(
    r"\b(?:[a-z][a-z0-9]*(?:_[a-z0-9]+)+"
    r"|[a-z]+(?:[A-Z][a-z0-9]*)+"
    r"|[A-Z][a-z0-9]*(?:[A-Z][a-z0-9]*)+)\b"
)


def _targets(pair: FailureRepairPair, language: str = "python") -> list[str]:
    path_re, ident_re = _LANGUAGE_TARGET_RE.get(language, _LANGUAGE_TARGET_RE["python"])
    text = pair.failure_summary + " " + pair.strategy
    return list(dict.fromkeys(path_re.findall(text) + ident_re.findall(text)))


def _targets_all(pair: FailureRepairPair) -> list[str]:
    text = pair.failure_summary + " " + pair.strategy
    return list(dict.fromkeys(_ALL_PATH_RE.findall(text) + _ALL_IDENT_RE.findall(text)))


class InjectedMemory(BaseModel):
    """一次 PLAN 注入的账面（注入块 + 条数 + 墓碑式 key 审计链）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    block: str  # 注入上下文的文本（空 = 无可注入经验）
    n: int  # 实际注入条数（配额裁剪后）
    keys: list[str] = Field(default_factory=list)
    dropped_quota: int = 0  # 超出配额被裁的条数


def inject_for_plan(
    store: MemoryStore,
    events: StateStore,
    task_id: str,
    *,
    error_class: str,
    keywords: list[str],
    env_fp: str,
    repo_fp: str,
    quota_tokens: int = 1500,
    k: int = 5,
    authority_check: Callable[[FailureRepairPair], bool] | None = None,
    log_path: Path | None = None,
    language: str = "python",
    channel: str = "exact",
    repo_root: Path | None = None,
) -> InjectedMemory:
    """PLAN 阶段记忆注入：Top-K 相关条目 → 配额内渲染 → **事件流留账（可审计）**。

    注入本身是只读动作（无两段式），但必须在事件流留 memory_inject 账——
    哪怕召回为 0 也记（审计完整性：'没注入'与'没记账'要可区分）。配额默认
    1500 = 注入配额表 PLAN-③ 档。log_path 给出时登记复用率比对基准（注入
    N 条各自指向什么目标），供任务结束后 reuse_score 计算 M/N。

    - language（ADR-035）：目标抽取与复用率比对的命名法/后缀随任务语言
      （python/java）——Java 任务的记忆目标不再是盲区；
    - channel：exact = 类别+关键词硬过滤（T5.2 原口径）；ranked = BM25 通道
      （类别放宽为 1.5× 加成，查询 = keywords，确定性可重放）。channel 入账；
    - repo_root：authority_check 缺省时的默认权威复核根（default_authority_check）
      ——"文件还在"从可选纪律升为默认行为。
    """
    if language not in _LANGUAGE_TARGET_RE:
        raise ValueError(f"unknown language: {language!r} (recipe table has {sorted(_LANGUAGE_TARGET_RE)})")
    if channel not in ("exact", "ranked"):
        raise ValueError(f"unknown channel: {channel!r} (exact/ranked only)")
    if authority_check is None and repo_root is not None:
        authority_check = default_authority_check(repo_root)
    if channel == "ranked":
        recalled = store.recall_ranked(
            " ".join(keywords) or error_class,
            env_fp=env_fp,
            repo_fp=repo_fp,
            k=k,
            error_class=error_class,
            authority_check=authority_check,
        )
        pairs = [p for p, _ in recalled]
    else:
        pairs = store.recall(
            error_class, keywords, env_fp=env_fp, repo_fp=repo_fp, k=k, authority_check=authority_check
        )
    kept: list[tuple[FailureRepairPair, str]] = []
    dropped = 0
    used = estimate_tokens(f"[MEMORY Top-K] error_class={error_class}")
    for pair in pairs:
        line = render_pair(pair)
        cost = estimate_tokens(line)
        if used + cost > quota_tokens:
            dropped += 1
            continue
        kept.append((pair, line))
        used += cost

    header = f"[MEMORY Top-K] error_class={error_class}"
    block = _guard_redact("\n".join([header, *(line for _, line in kept)])) if kept else ""
    payload = {
        "injected": len(kept),
        "recalled": len(pairs),
        "dropped_quota": dropped,
        "channel": channel,
        "keys": [entry_key(p) for p, _ in kept],
    }
    events.append(Event(task_id=task_id, state="PLAN", action="memory_inject", payload=payload))

    if log_path is not None and kept:
        _append_jsonl(
            log_path,
            {
                "task_id": task_id,
                "n": len(kept),
                "entries": [
                    {"key": entry_key(p), "targets": _targets(p, language)} for p, _ in kept
                ],
            },
        )
    return InjectedMemory(block=block, n=len(kept), keys=payload["keys"], dropped_quota=dropped)


def reuse_score(
    log_path: Path,
    task_id: str,
    edited_files: list[str],
    edited_contents: dict[str, str] | None = None,
    out_path: Path | None = None,
    language: str = "python",
) -> tuple[int, int] | None:
    """策略复用率：注入 N 条 → 修复命中其指向目标 M 条，M/N 落盘（ADR-013）。

    命中判定（确定性）：目标路径精确/同名匹配改动文件，或目标标识符出现在
    改动文件内容中；路径后缀按任务语言过滤（language 参数与注入侧一致）。
    拒绝"召回精度"类同义反复指标——只数"策略指向的目标被实际改动"。
    无注入记录的任务返回 None。
    """
    suffix = _LANGUAGE_SUFFIX.get(language, ".py")
    record = None
    for d in _read_jsonl(Path(log_path)):
        if d.get("task_id") == task_id:
            record = d
    if record is None or not record.get("n"):
        return None
    edited_set = set(edited_files)
    basenames = {Path(p).name for p in edited_files}
    contents = list((edited_contents or {}).values())
    m = 0
    for entry in record.get("entries", []):
        targets = entry.get("targets", [])
        hit = any(
            t in edited_set or Path(t).name in basenames for t in targets if t.endswith(suffix)
        )
        if not hit and contents:
            hit = any(t in content for t in targets for content in contents)
        m += 1 if hit else 0
    n = int(record["n"])
    if out_path is not None:
        _append_jsonl(out_path, {"task_id": task_id, "n": n, "m": m, "ratio": m / n})
    return (n, m)


# ---- ADR-024：闸门事件记忆（情景层）+ 单向阀加严回灌 ----
#
# T5.1 的凭证语义是「agent 自述不算数」——入库必须带闸门 pass verdict。
# 这条纪律保护了记忆不被自述投毒，但把闸门自己产出的失败证据也挡在了门外：
# 闸门的 fail/unknown 判定是确定性代码给出的、带证据链的事实，不是
# self-echo。本节把「闸门事件」升格为一等记忆：
#
# - **凭证语义**：incidents 的入库凭证就是闸门判定本身（三态 verdict +
#   世界树哈希 + 封闭来源枚举）。pass 继续走 T5.1 的失败-修复对路径沉淀
#   可复用策略；fail / unknown 在这里沉淀「这个仓库在哪类判定上栽过」。
# - **树哈希新鲜度（Graphiti 双时钟的内容寻址版）**：每条 incident 锚定
#   其发生时的世界树（任务基线 tree_hash）。注入/加严时与当前世界树比对，
#   不一致即降级为「历史提示」——仓库变了，坑位可能已经不在。Zep 用
#   t_valid/t_invalid 回答「何时失效」，我们用内容寻址直接回答「世界是否
#   还是同一个」：哈希相等即字节级相同，比时间戳更强。
# - **单向阀（对验证侧的唯一出口）**：ScrutinyBoost 是 frozen 模型，字段
#   只含加严项（force_mutation / watch_paths）——类型上不存在「跳过某关、
#   放宽阈值」的表达力。加严的落地在 governed_runner：对 pass 判定追加
#   变异抽检，幸存 = 测试空洞 = pass 降级 unknown（与证据降级同路径）。
#   记忆决定「多跑什么检查」，永远不决定「判定结果」。
# - **聚类（睡眠期整理，零 token）**：consolidate() 按 (verdict, rule,
#   flags) 签名确定性聚类成 mode，聚合成仓库卡。Mem0 一类系统要靠 LLM
#   从对话里抽事实再 ADD/UPDATE/DELETE，我们的证据本来就是结构化事件——
#   记忆写入是物化，不是抽取；Letta 的 sleep-time compute 在这里退化为
#   一次批间纯函数调用。
#
# 两条诚实边界（企业级口径下不冒充已解决，ADR-014 范围裁决内的取舍）：
# - **单写者假设**：本存储无跨进程锁——两进程同时 add/consolidate 可能丢行
#   或丢重写（追加 vs 原子重写无仲裁）。当前唯一写方是评测 driver 与单
#   REPL 进程，纪律上不并发；多写者需要文件锁或 SQLite WAL，属已知边界。
# - **incidents 无容量上限**：pairs 有 200 封顶（淘汰即墓碑），incidents 按
#   「账本」定位只增不删——规模治理留给批次归档，读侧成本 O(N) 全量解析。

# 封闭枚举：来源只允许闸门生产路径（gate = 运行时 verify 落账；eval =
# 评测账本物化）。agent 侧没有任何合法入口——self-echo 从类型上被排除。
_INCIDENT_SOURCES = frozenset({"gate", "eval"})
_INCIDENT_VERDICTS = frozenset({"pass", "fail", "unknown"})


class GateIncident(BaseModel):
    """一条闸门事件：三态判定 + 防作弊签名 + 世界树锚。

    事件粒度 = 任务次（task × arm × round）——同一任务的 on/r1 fail 与
    off GT fail 是两条独立事件（ADR-031④：合并会让卡片计数失真）。
    """

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    repo_fp: str  # 仓库指纹（ADR-013：坑位属于仓库，不属于环境——卡片身份只按仓库）
    env_fp: str
    task_id: str
    verdict: str  # 闸门三态（封闭枚举）——这就是入库凭证
    source: str = "gate"
    arm: str = ""  # 任务次维度（on/off/third/mem）——事件粒度的一部分
    round: str = "r1"  # 轮次维度（r1/r2…）
    rule: str = "gate"  # 判定来源码（verifier 短路规则名 / evidence_problems / mutation survivors）
    flags: list[str] = Field(default_factory=list)  # 防作弊 flag 签名（聚类维度）
    evidence: list[str] = Field(default_factory=list)  # file:line 证据（加严观察路径的来源）
    file_digests: dict[str, str] = Field(default_factory=dict)  # 证据文件 → 当时 sha256（坑位级新鲜度锚，ADR-033①：树哈希全有全无的细化）
    tree_hash: str  # 事件发生时的世界树（≥8 hex；新鲜度锚）
    ts: float = Field(default_factory=time.time)


class ScrutinyBoost(BaseModel):
    """记忆对验证侧的唯一出口（单向阀）：frozen，字段只含加严项。

    消费方在 governed_runner._verify：force_mutation=True 时对 pass 判定
    追加变异抽检（spot_check），幸存者按证据降级同路径把 pass 降为 unknown。
    watch_paths 只用来挑选检查对象（变异目标优先序），不参与判定。
    """

    model_config = ConfigDict(frozen=True)
    __test__ = False

    force_mutation: bool = False
    watch_paths: tuple[str, ...] = ()
    reason: str = ""


class ModeRecord(BaseModel):
    """consolidate() 的聚类产物：同签名闸门事件的模式视图（确定性，无 LLM）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    mode_id: str
    repo_fp: str
    verdict: str
    rule: str
    flags: list[str]
    count: int
    incident_keys: list[str]
    first_ts: float
    last_ts: float


def incident_key(inc: GateIncident) -> str:
    """事件内容指纹（ts 不参与——同内容重放 = 同一条，复活拦截靠它）。

    事件粒度含 arm/round（ADR-031④）：同任务同判定的不同任务次是
    不同事件——合并会让卡片计数失真。file_digests 不入键：摘要是 evidence
    的派生快照，不改变事件身份（旧账无此字段——入键会整体换键、破坏既有
    墓碑锚，与 pairs/language 同一取舍）。
    """
    payload = json.dumps(
        {
            "repo_fp": inc.repo_fp,
            "env_fp": inc.env_fp,
            "task_id": inc.task_id,
            "verdict": inc.verdict,
            "source": inc.source,
            "arm": inc.arm,
            "round": inc.round,
            "rule": inc.rule,
            "flags": sorted(inc.flags),
            "evidence": sorted(inc.evidence),
            "tree_hash": inc.tree_hash,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _cluster(incidents: list[GateIncident]) -> list[ModeRecord]:
    """签名聚类（纯函数）：(repo_fp, verdict, rule, flags) 同签名归一 mode。

    确定性：同输入永远同输出（mode_id 由签名内容寻址，排序按 count 降序
    再按字典序——仓库卡取前 K 条时结果可复现）。
    """
    groups: dict[tuple, list[GateIncident]] = {}
    for inc in incidents:
        sig = (inc.repo_fp, inc.verdict, inc.rule, tuple(sorted(set(inc.flags))))
        groups.setdefault(sig, []).append(inc)
    records: list[ModeRecord] = []
    for (repo_fp, verdict, rule, flags), items in groups.items():
        mid = hashlib.sha256(
            json.dumps(
                {"repo_fp": repo_fp, "verdict": verdict, "rule": rule, "flags": list(flags)},
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()[:16]
        records.append(
            ModeRecord(
                mode_id=mid,
                repo_fp=repo_fp,
                verdict=verdict,
                rule=rule,
                flags=list(flags),
                count=len(items),
                incident_keys=[incident_key(i) for i in items],
                first_ts=min(i.ts for i in items),
                last_ts=max(i.ts for i in items),
            )
        )
    records.sort(key=lambda r: (-r.count, r.verdict, r.rule))
    return records


def _rewrite_jsonl(path: Path, objs: list[dict]) -> None:
    """整账原子重写（tmp + replace，崩溃不留半截账）——派生账共用。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    body = "".join(
        json.dumps(o, ensure_ascii=False, sort_keys=True) + "\n" for o in objs
    ).encode("utf-8")
    with open(tmp, "ab") as fh:
        fh.write(body)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def render_incident_card(incidents: list[GateIncident], current_tree: str | None = None) -> str:
    """仓库卡渲染（模型可见，英文，ADR-016）：注入 STRATEGY 缝的情景记忆。

    current_tree 给出时做新鲜度检查：与最近事件的树哈希不一致 → 整卡降级
    为 historical hints（背景信息，文本里明说「不得作为任何判定的依据」，
    让模型自己也知道边界）。无事件返回空串（注入侧零成本跳过）。
    """
    if not incidents:
        return ""
    latest = max(incidents, key=lambda i: i.ts)
    stale = current_tree is not None and current_tree != latest.tree_hash
    if stale:
        head = (
            "[MEMORY] historical incident hints for this repo "
            "(world tree changed since last incident; background only, "
            "not grounds for any verdict):"
        )
    else:
        head = (
            f"[MEMORY] gate-verified incident history for this repo "
            f"(tree {latest.tree_hash[:12]}):"
        )
    lines = [head]
    for m in _cluster(incidents)[:5]:
        lines.append(f"- {m.count}x verdict={m.verdict} rule={m.rule} flags=[{'|'.join(m.flags)}]")
    lines.append(
        "note: incidents are gate-produced evidence (never agent self-report); "
        "unknown is never a pass."
    )
    return _guard_redact("\n".join(lines))


# ---- ADR-033：记忆治理增强的模块级助手 ----


def _bm25_tokens(text: str) -> list[str]:
    """确定性分词（BM25 通道）：小写字母数字下划线序列——同输入永远同输出。"""
    return re.findall(r"[a-z0-9_]+", text.lower())


def _contained_rel(root: Path, rel: str) -> bool:
    """相对路径逃逸断言（安全审计 2026-11-22）：rel 必须落在 root 内——
    拒绝 ".." 段与绝对路径（evidence/targets 源自 agent 可影响文本，
    与 governed_runner._safe_join 同一纪律：容器断言而非事后清理）。"""
    p = Path(rel)
    if p.is_absolute() or ".." in p.parts:
        return False
    try:
        resolved = (Path(root) / rel).resolve()
        return str(resolved).startswith(str(Path(root).resolve()))
    except OSError:
        return False


def _pit_anchored(inc: GateIncident, current_files: Callable[[str], str | None]) -> bool:
    """坑位级锚（ADR-033①）：事件记录过文件摘要，且这些文件至今逐字节未变
    ——世界变了但坑大概率还在。摘要为空（旧账/eval 物化口径）= 锚不存在，
    如实返回 False，不冒充新鲜。"""
    if not inc.file_digests:
        return False
    return all(current_files(rel) == digest for rel, digest in inc.file_digests.items())


def _overlaps(inc: GateIncident, targets: list[str]) -> bool:
    """事件证据文件与策略目标相交（路径全等或文件名等，reuse_score 同口径）。"""
    inc_files = {e.split(":")[0] for e in inc.evidence if e}
    basenames = {Path(f).name for f in inc_files}
    return any(t in inc_files or Path(t).name in basenames for t in targets)


def digest_files(root: Path, rels: Iterable[str]) -> dict[str, str]:
    """相对路径 → 当前 sha256（缺失/逃逸路径省略——坑位锚的现成 provider）。"""
    root = Path(root)
    out: dict[str, str] = {}
    for rel in rels:
        if not _contained_rel(root, rel):
            continue  # 逃逸面（../、绝对路径）不读——evidence 源自 agent 可影响文本
        p = root / rel
        if p.is_file():
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def default_authority_check(root: Path) -> Callable[[FailureRepairPair], bool]:
    """默认权威复核（ADR-033⑤）：策略的目标文件至少一个仍在仓库内。

    存在性口径（verify_evidence 同语义的最小子集）——语义比对不属机器可判，
    交人工/闸门。无路径目标的条目不否决（无可核面，不猜）；逃逸路径视同
    不存在（安全审计 2026-11-22：targets 源自 agent 可影响文本）。"""
    root = Path(root)

    def check(pair: FailureRepairPair) -> bool:
        path_targets = [t for t in _targets_all(pair) if t.endswith((".py", ".java"))]
        path_targets = [t for t in path_targets if _contained_rel(root, t)]
        if not path_targets:
            return True
        return any(
            (root / t).is_file() or (root / Path(t).name).is_file() for t in path_targets
        )

    return check

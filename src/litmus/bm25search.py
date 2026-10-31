"""BM25 错误定位检索：报错关键词 → 哪个文件（T4.4，ADR-011，§3.5）。

定位：repo map 只有结构信息（有哪些文件/函数），"报错关键词 → 哪个文件"
是空位——rank_bm25 纯本地索引补位。三个铁律（ADR-011）：
- **默认关闭、数据触发**：localization_error 归因占比 > 30%（最近任务窗口）
  才自动启用（TriggerPolicy）；关闭时 locate() 返回 None，不产生任何注入；
- **确定性输出、零 token、不引嵌入模型**：BM25 是纯词法打分（无随机性），
  事件级重放不受影响；
- **召回回源复核**（ADR-013，不变量 20 的召回侧）：候选并入 LOCATE 前验证
  文件仍在、锚符号仍在、行号仍有效——与 stale 互补：stale 管"我改过的"，
  回源复核管"索引可能过期的"。宁缺勿错，被拒的召回只是清单变短。

语料 = repomap 给出的 *.py 文件内容分词（标识符按 snake/camel 拆子词）；
查询 = 错误消息 + 失败测试名 + issue 关键词。启用前后的 localization_error
占比对比在归因统计（M5/M6）接通后落盘（log_enablement 留 JSONL 账）。
模型可见字符串英文（ADR-016）。
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from .repomap import RepoMap

__all__ = ["BM25Locator", "Hit", "TriggerPolicy", "log_enablement", "revalidate"]

_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SUB_RE = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")


class TriggerPolicy:
    """数据触发开关：占比 > 30% 启用；样本缺失（None）维持现状。"""

    THRESHOLD = 0.30

    def __init__(self, enabled: bool = False):
        self.enabled = enabled

    def update(self, localization_ratio: float | None) -> bool:
        """新归因窗口样本到达；None = 数据不足，不做决策（防误开）。"""
        if localization_ratio is not None:
            self.enabled = localization_ratio > self.THRESHOLD
        return self.enabled


class Hit(BaseModel):
    """一条召回：文件 + 打分 + 锚符号 + 首现行（回源复核的对象）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    path: str  # 仓库相对 POSIX 路径
    score: float
    anchor_token: str = ""  # 支撑本条召回的最稀有查询词（复核"符号仍在"的锚）
    line: int | None = None  # 锚符号首现行（复核"行号仍有效"的对象）


def _tokens(text: str) -> list[str]:
    """标识符感知分词：整词 + snake/camel 拆出的子词，全部小写。"""
    out: list[str] = []
    for w in _WORD_RE.findall(text):
        out.append(w.lower())
        for part in re.split(r"_+", w):
            out.extend(m.lower() for m in _SUB_RE.findall(part) if len(m) > 1)
    return out


def _dedup(tokens: list[str]) -> list[str]:
    seen: set[str] = set()
    return [t for t in tokens if not (t in seen or seen.add(t))]


class BM25Locator:
    """文件级 BM25 索引 + 数据触发闸门 + 回源复核的定位器。"""

    def __init__(self, repo: RepoMap, repo_root: Path, policy: TriggerPolicy | None = None):
        self._repo = repo
        self._root = Path(repo_root)
        self._policy = policy if policy is not None else TriggerPolicy(enabled=False)
        self._bm25 = None
        self._paths: list[str] = []
        self._docfreq: dict[str, int] = {}

    # ---- 索引 ----

    def build(self) -> None:
        from rank_bm25 import BM25Okapi

        corpus: list[list[str]] = []
        docfreq: dict[str, int] = {}
        for f in self._repo.files:
            text = (self._root / f.path).read_text(encoding="utf-8", errors="replace")
            toks = _dedup(_tokens(text))
            corpus.append(_tokens(text))
            for t in toks:
                docfreq[t] = docfreq.get(t, 0) + 1
        self._paths = [f.path for f in self._repo.files]
        self._docfreq = docfreq
        self._bm25 = BM25Okapi(corpus) if corpus else None

    # ---- 检索 ----

    def locate(self, query: str, k: int = 5) -> list[Hit] | None:
        """定位入口：闸门关闭返回 None（不产生注入），开启返回回源复核过的候选。"""
        if not self._policy.enabled:
            return None
        if self._bm25 is None:
            self.build()
        return revalidate(self.search(query, k=k), self._root)

    def search(self, query: str, k: int = 5) -> list[Hit]:
        """BM25 top-k（未过回源复核的原始召回）。"""
        if self._bm25 is None:
            self.build()
        q = _dedup(_tokens(query))
        if not q or self._bm25 is None:
            return []
        scores = self._bm25.get_scores(q)
        order = sorted(range(len(scores)), key=lambda i: (-float(scores[i]), self._paths[i]))
        hits: list[Hit] = []
        for i in order[:k]:
            # 注意：小语料下 rank_bm25 的 IDF 可为负（项出现在过半文档），分数
            # 的符号无意义——只取相对名次，绝对阈值交给回源复核与 k 封顶。
            hits.append(self._anchor(int(i), q, float(scores[i])))
        return hits

    def _anchor(self, idx: int, query_tokens: list[str], score: float) -> Hit:
        """锚符号 = 命中本文件的查询词中最稀有的；行号 = 其在文件中的首现行。"""
        path = self._paths[idx]
        try:
            text = (self._root / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return Hit(path=path, score=score)  # 索引过期（文件已删/改名）：无锚，交回源复核处置
        lowered = text.lower()
        present = [t for t in query_tokens if t in lowered]
        if not present:
            return Hit(path=path, score=score)
        anchor = min(present, key=lambda t: self._docfreq.get(t, 0))
        line = next((i + 1 for i, ln in enumerate(text.splitlines()) if anchor in ln.lower()), None)
        return Hit(path=path, score=score, anchor_token=anchor, line=line)


def revalidate(hits: list[Hit], repo_root: Path) -> list[Hit]:
    """回源复核（ADR-013）：文件仍在 + 锚符号仍在 + 行号仍有效，三查全过才进候选。

    附带路径逃逸断言（召回路径虽出自自家索引，复核不信任输入——Mimosa T4.3
    的教训：校验放在使用点，不放在生产点）。
    """
    root = Path(repo_root).resolve()
    out: list[Hit] = []
    for h in hits:
        rel = Path(h.path)
        if ".." in rel.parts:
            continue
        f = (root / rel).resolve()
        if root not in f.parents:
            continue
        if not f.exists():
            continue  # 文件已被删除/改名
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if h.anchor_token and h.anchor_token not in text.lower():
            continue  # 锚符号已不在（符号仍有效检查）
        loc = len(text.splitlines())
        if h.line is not None and not (1 <= h.line <= loc):
            continue  # 行号越界
        out.append(h)
    return out


def log_enablement(path: Path, *, ratio: float | None, enabled: bool) -> None:
    """启用决策留痕（JSONL 追加，fsync）——启用前后的占比对比随 M6 归因统计成文。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = json.dumps({"ts": time.time(), "localization_ratio": ratio, "enabled": enabled})
    with open(path, "ab") as fh:  # events.py 同款追加形态（fsync 落盘）
        fh.write((entry + "\n").encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())

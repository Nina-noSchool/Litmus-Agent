"""快照压缩：EDIT/REPAIR 状态边界的事实快照 + 守卫版压缩 + 两段式原子提交（T4.3）。

规格落点（§3.5 / §3.9 COMPACT 行 / §7.4-14 / §7.5-T4.3）：
- **主路径 = 状态边界压缩**：EDIT/REPAIR 进入前生成"事实快照"——已确认事实/
  约束/当前计划/关键代码位置/**确定性提取的文件足迹**（读/改过哪些文件，从
  tool_calls 提取，非 LLM）/已试方案与失败原因清单——抛弃探索性轨迹。压缩
  发生在"本来就要换脑子"的边界，不损失推理连贯性；
- **禁区（§7.4-14）**：verdict 证据行及其调用栈、已试方案/失败原因清单、关键
  事实快照**逐字保留**——实现为哨兵前缀消息（`[PROTECTED:kind]`），压缩器
  跳过、逐代快照去重（同 kind 只留最新，历史在盘上可查）；
- **兜底 = 百分比阈值**：状态内 token 触顶才走上游三级压缩（守卫版——保护
  消息抽出压缩区，压缩后原样插回）；**L4 折叠可展开**：超限工具输出全文落
  artifacts 换指针（ctxgov.spill_if_large，可展开 = 按路径重读）——上游三级
  的第 4 级；
- **成本分层**：快照由确定性规则免费生成；LLM 摘要只在上游阈值路径里用
  （重写前缀破坏 KV 缓存，不是免费的）；
- **两段式原子提交**（§3.9 COMPACT 行）：摘要落盘（fsync + 原子 replace）→
  切指针（原子 replace）。恢复口径：摘要已落盘无指针 → 补切；两者皆无 →
  重算；旧指针在 → 照常用。

依赖方向：snapshot → ctxgov（spill/估算）、snapshot → 上游 context（三级压缩
与 _safe_split）——单向，无环；上游文件零改动（M1"包裹"教训的延续）。
模型可见字符串英文（ADR-016）。
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .ctxgov import estimate_tokens as _str_tokens
from .ctxgov import spill_if_large

__all__ = [
    "PROTECTED_PREFIX",
    "CompactResult",
    "FactSnapshot",
    "FileFootprint",
    "SnapshotStore",
    "TriedItem",
    "compact_for_state",
    "extract_footprint",
    "guarded_maybe_compress",
    "is_protected",
    "mark_protected",
    "render_snapshot",
]

PROTECTED_PREFIX = "[PROTECTED:"
_KIND_RE = re.compile(r"^\[PROTECTED:([A-Z_]+)\]")
# 指针引用的快照文件名硬校验（pointer.json 内容不可信——反序列化即入口）
_ROUND_FILE_RE = re.compile(r"round-\d{4}\.json")

# 上游三级压缩与防切断切点（复用不重写——上游测试是回归网）
from .context import ContextManager, estimate_tokens

# footprint 提取的路径参数键（上游工具 read/edit/write 的参数名）
_PATH_KEYS = ("path", "file_path", "filename")
_TOOL_NAMES = ("read", "edit", "write")


def _safe_task_dir(task_dir: Path) -> Path:
    """任务目录边界校验（events.py 同款三件套）：resolve 规范化 + 禁 .. +
    逃逸结果断言——清洗是第一道防线，resolve 断言是第二道，后者不信任前者。"""
    raw = Path(task_dir)
    if ".." in raw.parts:
        raise ValueError("task dir must not contain '..'")
    path = raw.resolve()
    if ".." in path.parts:
        raise ValueError("task dir normalization failed")
    return path


class TriedItem(BaseModel):
    """一次已试方案与其失败原因（压缩禁区成员）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    approach: str
    failure_reason: str
    round: int


class FileFootprint(BaseModel):
    """确定性提取的文件足迹（读过/改过哪些文件——来自 tool_calls，非 LLM）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    read: list[str] = Field(default_factory=list)
    edited: list[str] = Field(default_factory=list)


class FactSnapshot(BaseModel):
    """EDIT/REPAIR 边界的事实快照（任务状态的可持久化横截面）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    task_id: str
    round: int
    facts: list[str] = Field(default_factory=list)  # 已确认的事实
    constraints: list[str] = Field(default_factory=list)  # 约束
    plan: str = ""  # 当前计划
    code_locations: list[str] = Field(default_factory=list)  # 关键代码位置
    tried: list[TriedItem] = Field(default_factory=list)  # 已试方案与失败原因（禁区）
    footprint: FileFootprint = Field(default_factory=FileFootprint)
    created_at: float = 0.0


class CompactResult(BaseModel):
    """一次状态边界压缩的账面（token 数字进决策记录与报告）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    tokens_before: int
    tokens_after: int
    snapshot_pointer: str
    folded_outputs: int = 0  # L4 折叠的工具输出数
    restored_files: list[str] = Field(default_factory=list)


# ---- 哨兵与保护区 ----


def mark_protected(kind: str, text: str) -> str:
    """给一段文本打保护区哨兵（注入点调用；哨兵是内容的一部分，provider 无感）。"""
    return f"{PROTECTED_PREFIX}{kind}]\n{text}"


def protected_kind(content: str) -> str | None:
    if content.startswith(PROTECTED_PREFIX):
        m = _KIND_RE.match(content)
        if m is not None:
            return m.group(1)
    return None


def is_protected(msg: dict) -> bool:
    return protected_kind(msg.get("content", "") or "") is not None


# ---- 确定性提取 ----


def extract_footprint(messages: list[dict]) -> FileFootprint:
    """从 tool_calls 提取文件足迹（read → read 集；edit/write → edited 集）。"""
    read: list[str] = []
    edited: list[str] = []
    for m in messages:
        for call in m.get("tool_calls") or []:
            fn = call.get("function", {}) if isinstance(call, dict) else {}
            name = str(fn.get("name", "")).lower()
            if name not in _TOOL_NAMES:
                continue
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except (ValueError, TypeError):
                continue
            path = next((args[k] for k in _PATH_KEYS if isinstance(args.get(k), str)), None)
            if not path:
                continue
            target = read if name == "read" else edited
            if path not in target:
                target.append(path)
    return FileFootprint(read=read, edited=edited)


# ---- 快照渲染与存储 ----


def render_snapshot(snap: FactSnapshot) -> str:
    """快照的系统注入形态（禁区块——压缩器逐字保留，同 kind 逐代去重）。"""
    lines = [f"[FACT SNAPSHOT] task={snap.task_id} round={snap.round}"]
    if snap.plan:
        lines.append(f"plan: {snap.plan}")
    for f in snap.facts:
        lines.append(f"fact: {f}")
    for c in snap.constraints:
        lines.append(f"constraint: {c}")
    for loc in snap.code_locations:
        lines.append(f"code: {loc}")
    if snap.footprint.read:
        lines.append(f"files read: {', '.join(snap.footprint.read)}")
    if snap.footprint.edited:
        lines.append(f"files edited: {', '.join(snap.footprint.edited)}")
    for t in snap.tried:
        lines.append(f"tried (r{t.round}): {t.approach} -> failed: {t.failure_reason}")
    return "\n".join(lines)


class SnapshotStore:
    """事实快照的两段式持久化：摘要落盘（fsync + 原子 replace）→ 切指针（原子）。

    emit 回调（可选）用于把 intent/committed 写进事件流——存储本体不依赖
    StateStore（单一职责），事件发射是调用方的接线。
    """

    def __init__(self, task_dir: Path, emit: Callable[[str, dict], None] | None = None):
        self.dir = _safe_task_dir(task_dir) / "snapshots"
        self.pointer = self.dir / "pointer.json"
        self._emit = emit

    def commit(self, snap: FactSnapshot) -> Path:
        """两段式提交：写 round 文件（fsync + 原子落位）→ 切指针（原子 replace）。"""
        self.dir.mkdir(parents=True, exist_ok=True)
        if self._emit is not None:
            self._emit("intent", {"action": "compact", "task_id": snap.task_id, "round": snap.round})
        round_file = self.dir / f"round-{snap.round:04d}.json"
        _atomic_write(round_file, snap.model_dump_json(), root=self.dir)
        _atomic_write(self.pointer, json.dumps({"round": snap.round, "file": round_file.name}), root=self.dir)
        if self._emit is not None:
            self._emit("committed", {"action": "compact", "task_id": snap.task_id, "round": snap.round, "file": round_file.name})
        return self.pointer

    def current(self) -> FactSnapshot | None:
        """按指针读当前快照（无指针/文件缺失/文件名非法 → None/拒绝）。"""
        if not self.pointer.exists():
            return None
        ref = json.loads(self.pointer.read_text(encoding="utf-8"))
        name = ref.get("file", "")
        if not isinstance(name, str) or not _ROUND_FILE_RE.fullmatch(name):
            raise ValueError("corrupt snapshot pointer: unsafe file reference")
        f = (self.dir / name).resolve()
        if f.parent != self.dir.resolve():
            # 第二道防线：正则清洗之后仍断言落点在 snapshots 目录内
            raise ValueError("snapshot pointer escaped snapshots dir")
        if not f.exists():
            return None
        return FactSnapshot.model_validate_json(f.read_text(encoding="utf-8"))

    def recover(self) -> tuple[FactSnapshot | None, str]:
        """COMPACT 幂等表（§3.9）：摘要已落盘无指针 → 补切；皆无 → 重算。"""
        if self.pointer.exists():
            return self.current(), "ok"
        rounds = sorted(self.dir.glob("round-*.json")) if self.dir.exists() else []
        if not rounds:
            return None, "recompute"
        latest = rounds[-1]
        snap = FactSnapshot.model_validate_json(latest.read_text(encoding="utf-8"))
        _atomic_write(self.pointer, json.dumps({"round": snap.round, "file": latest.name}), root=self.dir)
        return snap, "repointed"


def _atomic_write(path: Path, text: str, root: Path) -> None:
    """本模块唯一写沉淀点：resolve 规范化 + 禁 .. + 落点必须在 snapshots 根内；
    写入 = tmp 追加 + fsync + os.replace 原子落位（崩溃不留半截文件）。"""
    raw = Path(path)
    if ".." in raw.parts:
        raise ValueError("unsafe write path: '..' not allowed")
    target = raw.resolve()
    if target.parent != Path(root).resolve():
        raise ValueError("write escaped snapshots root")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    with open(tmp, "ab") as fh:
        fh.write(text.encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, target)


# ---- 守卫版压缩 ----


def guarded_maybe_compress(
    messages: list[dict],
    *,
    max_tokens: int = 128_000,
    llm=None,
    artifacts_dir: Path | None = None,
    spill_threshold_tokens: int = 2000,
) -> bool:
    """上游三级压缩的守卫版：保护区消息抽出压缩区，压缩后原样插回（逐字）。

    L4 折叠可展开（先于 L1）：超限工具输出全文落 artifacts 换指针——
    上游 L1 的首尾裁剪丢中段，L4 用指针换回完整可读性。工具对完整性与
    切点安全由上游 _safe_split 保证（复用，不重写）。
    """
    # L4：折叠可展开
    if artifacts_dir is not None:
        safe_artifacts = _safe_task_dir(artifacts_dir) / "artifacts"
        for m in messages:
            if m.get("role") != "tool":
                continue
            content = m.get("content", "") or ""
            if _str_tokens(content) <= spill_threshold_tokens:
                continue
            kept, _ = spill_if_large(content, safe_artifacts, "tool-output", threshold_tokens=spill_threshold_tokens)
            m["content"] = kept

    protected = [m for m in messages if is_protected(m)]
    if protected:
        rest = [m for m in messages if not is_protected(m)]
        systems = [m for m in rest if m.get("role") == "system"]
        body = [m for m in rest if m.get("role") != "system"]
        cm = ContextManager(max_tokens=max_tokens)
        changed = cm.maybe_compress(body, llm)
        if changed:
            messages[:] = [*systems, *protected, *body]
            return True
        return False
    cm = ContextManager(max_tokens=max_tokens)
    return cm.maybe_compress(messages, llm)


def _latest_by_kind(protected: list[dict]) -> list[dict]:
    """同 kind 只留最新（历史在盘上——快照文件与 artifacts，不丢只去重）。"""
    latest: dict[str, dict] = {}
    order: list[str] = []
    for m in protected:
        kind = protected_kind(m.get("content", "")) or "?"
        if kind not in latest:
            order.append(kind)
        latest[kind] = m
    return [latest[k] for k in order]


# ---- 状态边界主路径 ----


def compact_for_state(
    messages: list[dict],
    *,
    task_id: str,
    task_dir: Path,
    round_no: int,
    facts: list[str] | None = None,
    constraints: list[str] | None = None,
    plan: str = "",
    code_locations: list[str] | None = None,
    tried: list[TriedItem] | None = None,
    max_tokens: int = 128_000,
    llm=None,
    file_reader: Callable[[str], str | None] | None = None,
    spill_threshold_tokens: int = 2000,
    keep_recent: int = 6,
) -> CompactResult:
    """EDIT/REPAIR 进入前的状态边界压缩（§3.5 主路径，无条件重整）。

    步骤：确定性提取足迹 → 两段式提交快照 → 注入保护区快照块（换代去重）
    → 抛弃探索性轨迹（保留 system/保护区/最近 keep_recent 轮，切点过
    _safe_split）→ L4 折叠超限工具输出 → 自动恢复最近编辑文件（可读头部）。
    """
    before = estimate_tokens(messages)
    footprint = extract_footprint(messages)
    snap = FactSnapshot(
        task_id=task_id,
        round=round_no,
        facts=list(facts or []),
        constraints=list(constraints or []),
        plan=plan,
        code_locations=list(code_locations or []),
        tried=list(tried or []),
        footprint=footprint,
        created_at=time.time(),
    )
    clean_dir = _safe_task_dir(task_dir)
    store = SnapshotStore(clean_dir)
    store.commit(snap)

    # 保护区换代：新快照块取代旧的 SNAPSHOT/TRIED 块（内容已在盘上）；
    # 其余 kind（如 EVIDENCE）同 kind 只留最新
    kept_protected = [
        m
        for m in _latest_by_kind([m for m in messages if is_protected(m)])
        if protected_kind(m.get("content", "")) not in ("SNAPSHOT", "TRIED")
    ]
    block_msg = {
        "role": "user",
        "content": mark_protected("SNAPSHOT", render_snapshot(snap)),
    }

    # 抛弃探索性轨迹：保 system + 最近 keep_recent 轮（切点不切断 tool 对）
    rest = [m for m in messages if not is_protected(m)]
    systems = [m for m in rest if m.get("role") == "system"]
    body = [m for m in rest if m.get("role") != "system"]
    split = ContextManager._safe_split(body, keep_recent)
    tail = body[split:]

    messages[:] = [*systems, block_msg, *kept_protected, *tail]

    # L4 折叠可展开（本轮注入块之外的超限工具输出）
    folded = 0
    artifacts = clean_dir / "artifacts"
    for m in messages:
        if m.get("role") != "tool" or is_protected(m):
            continue
        content = m.get("content", "") or ""
        if _str_tokens(content) <= spill_threshold_tokens:
            continue
        kept, _ = spill_if_large(content, artifacts, "tool-output", threshold_tokens=spill_threshold_tokens)
        m["content"] = kept
        folded += 1

    # 自动恢复最近编辑文件（可读头部；读不到就留指针——真实链路由 Runner 给 reader）
    restored: list[str] = []
    if file_reader is not None:
        restore_lines = ["[FILES RESTORED AFTER COMPACT]"]
        budget = 2000
        for path in footprint.edited[-3:]:
            text = file_reader(path)
            if text is None:
                restore_lines.append(f"{path} (unreadable -> re-read before editing)")
                continue
            head = "\n".join(text.splitlines()[:40])
            block = f"{path} (head):\n{head}"
            used = _str_tokens("\n".join([*restore_lines, block]))
            if used > budget:
                restore_lines.append(f"{path} (head too large -> re-read before editing)")
                continue
            restore_lines.append(block)
            restored.append(path)
        if len(restore_lines) > 1:
            messages.append({"role": "user", "content": "\n".join(restore_lines)})

    after = estimate_tokens(messages)
    return CompactResult(
        tokens_before=before,
        tokens_after=after,
        snapshot_pointer=str(clean_dir / "snapshots" / "pointer.json"),
        folded_outputs=folded,
        restored_files=restored,
    )

"""上下文新鲜度：写入即失效（stale）+ usage 锚定 token 估算（T4.5，ADR-013，不变量 20）。

两件套的分工（与 ccfs mtime 防护互补，决策记录 M4-T4.5 有对照表）：
- **mtime 防护**（tools/mtimetrack.py，T1.4）：**写路径竞态**——edit/write 的
  锁内核对登记基线，防"自己读之后被别人改了还蒙头写"；
- **本模块 stale**：**读路径失效**——EDIT 写 F 之后，上下文里所有引用 F 的
  旧条目作废，下次 LOCATE/EDIT 决策前强制重读（gate 注入提示），防"改完 A
  文件，上下文里还是 A 的旧版本——拿着旧地图找新路"；
- **usage 锚定估算**：token 估算每轮用 provider 返回的真实 `prompt_tokens`
  校准"每字符 token 比例"，夹在 [0.1, 2.5] 防多模态/超短文本污染——自校准，
  优于任何静态启发式（含 CJK 估算与 T4.1 的保守口径）。

不变量 20 的另一半（检索回源复核：BM25/记忆召回进上下文前验证目标仍在）
归 T4.4，不在此模块。模型可见字符串英文（ADR-016）。
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

__all__ = ["FreshnessTracker", "StaleRef", "UsageAnchoredEstimator"]

# ratio = tokens/char 的合法区间（ADR-013：防多模态/超短文本污染比例）
_RATIO_MIN = 0.1
_RATIO_MAX = 2.5


class StaleRef(BaseModel):
    """一条已失效的读引用（登记序号用于区分"旧引用"与"重读后的新引用"）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    path: str
    read_seq: int  # 该引用登记时的单调序号（< 该路径最近 edit 序号 = 旧引用）


class FreshnessTracker:
    """读路径失效账本：单调序号定新旧——stale = 最近一次 edit 晚于最近一次 read。

    scan 从转录本增量提取（read/edit/write 的 tool_calls），Runner 也可在
    工具层之外显式 note_edit/mark_refreshed。列表收缩（压缩后）触发重扫。
    """

    def __init__(self) -> None:
        self._seq = 0
        self._last_read: dict[str, int] = {}
        self._last_edit: dict[str, int] = {}
        self._read_log: list[tuple[str, int]] = []  # (path, seq)——引用条目的登记史
        self._scanned = 0  # 增量扫描游标

    # ---- 登记与失效 ----

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    def scan(self, messages: list[dict]) -> None:
        """增量扫描转录本：read 登记 fresh 引用；edit/write 触发写入即失效。"""
        if len(messages) < self._scanned:
            self._scanned = 0  # 压缩把列表缩短了：从头重扫（序号只增，旧判断不受污染）
        for i in range(self._scanned, len(messages)):
            m = messages[i]
            for call in m.get("tool_calls") or []:
                fn = call.get("function", {}) if isinstance(call, dict) else {}
                name = str(fn.get("name", "")).lower()
                args = _parse_args(fn.get("arguments"))
                path = args.get("path") or args.get("file_path")
                if not isinstance(path, str) or not path:
                    continue
                if name == "read":
                    self.note_read(path)
                elif name in ("edit", "write"):
                    self.note_edit(path)
        self._scanned = len(messages)

    def note_read(self, path: str) -> None:
        """一次读发生（新引用接管，该路径恢复 fresh）。"""
        self._last_read[path] = self._next()
        self._read_log.append((path, self._last_read[path]))

    def note_edit(self, path: str) -> None:
        """写入即失效：该路径的所有旧引用从此作废，直到下一次读。"""
        self._last_edit[path] = self._next()

    def mark_refreshed(self, path: str) -> None:
        """Runner 在强制重读落地后调用（与 note_read 等价，语义别名）。"""
        self.note_read(path)

    # ---- 查询 ----

    def is_stale(self, path: str) -> bool:
        return self._last_edit.get(path, 0) > self._last_read.get(path, 0)

    def stale_paths(self) -> list[str]:
        return sorted(p for p in self._last_edit if self.is_stale(p))

    def stale_refs(self) -> list[StaleRef]:
        """所有已作废的旧引用（登记序号早于该路径最近 edit 的读事件）。"""
        out: list[StaleRef] = []
        for path, seq in self._read_log:
            if seq < self._last_edit.get(path, 0):
                out.append(StaleRef(path=path, read_seq=seq))
        return out

    def references(self, path: str) -> int:
        """该路径在上下文中的引用条目数（诊断用）。"""
        return sum(1 for p, _ in self._read_log if p == path)

    # ---- 强制重读闸门 ----

    def gate(self, messages: list[dict]) -> bool:
        """决策前闸门（LOCATE/EDIT 进入前调用）：有 stale 引用 → 注入强制重读
        提示（新消息，不改写既有条目——截断即定型），返回是否有注入。"""
        stale = self.stale_paths()
        if not stale:
            return False
        messages.append(
            {
                "role": "user",
                "content": "[STALE CONTEXT] files edited since last read — re-read before referencing or editing: "
                + ", ".join(stale),
            }
        )
        return True


def _parse_args(raw) -> dict:
    import json

    if not isinstance(raw, str):
        return {}
    try:
        obj = json.loads(raw)
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


class UsageAnchoredEstimator:
    """每字符 token 比例的自校准估算器（§3.5，约 20 行的规格承诺）。

    每轮用 provider 返回的真实 prompt_tokens / 请求字符数 更新比例，
    夹在 [0.1, 2.5]（tokens/char）防两类污染：多模态/超短文本把比例抬高
    （固定开销 token 占大头），重复文本把比例压低。校准前用 1/3.4 先验。
    """

    def __init__(self, initial_tokens_per_char: float = 1 / 3.4):
        self._tpc = initial_tokens_per_char

    def calibrate(self, *, prompt_tokens: int, text_chars: int) -> float:
        """真实 usage 校准一轮，返回当前比例。"""
        if prompt_tokens <= 0 or text_chars <= 0:
            return self._tpc  # 无效样本不污染校准
        tpc = prompt_tokens / text_chars
        self._tpc = min(_RATIO_MAX, max(_RATIO_MIN, tpc))
        return self._tpc

    def estimate(self, text_chars: int) -> int:
        """按当前比例估算 token 数。"""
        return max(1, round(text_chars * self._tpc))

    @property
    def tokens_per_char(self) -> float:
        return self._tpc

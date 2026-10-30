"""JSONL 事件流——先落盘后执行的存储地基（T1.1，规格 §7.3/§3.9）。

上游 session.py 把整个对话存成一个 JSON 快照：最后一次写盘之前的一切
都活在内存里，进程死掉就全丢。事件流把这笔账换成**逐条追加**的 JSONL：

    {"seq": 1, "v": 1, "task_id": "...", "phase": "committed", ...}
    {"seq": 2, ...}

三条铁律来自规格，在这里落地：

1. **原子追加 + fsync**（§7.4-1 先落盘后执行）：每条事件一次 write、
   flush 后 fsync——write 成功不代表落盘，fsync 成功才代表；
2. **重放丢弃末尾不完整行**（§3.9）：进程死于写入途中时，最后半行
   是崩溃残渣不是账目——重放时丢掉它，账面自动回到上一个一致状态；
   完整行中间的损坏则是真故障，照实抛错（两种失败必须分开对待）；
3. **按 seq 去重**（§3.9 动作幂等表）：恢复后重放可能重复追加同一
   序号，去重保证重放是幂等的。

task_id 的清洗规则与会话 ID 相同（反斜杠归一、非法字符换 "-"、
resolve 后断言不逃出根目录）——路径防线在这里只实现一次，
session.py 复用而不是各写各的。

面向模型的字符串约定（ADR-016）：本模块的异常不进入对话历史，
属存储层内部错误，消息用英文与代码库错误风格保持一致。
"""

import json
import os
import re
import time
import uuid
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

# task_id 会成为文件名：与上游会话 ID 同一套清洗规则
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_ID_LEN = 100  # 让文件名宽度舒适地留在系统上限之内

# seq 的"待分配"哨兵：append 时由 store 赋真正的序号
_SEQ_UNASSIGNED = 0


def normalize_task_id(task_id: str | None) -> str:
    """清洗任务 ID：反斜杠归一、取最后一段、非法字符换 "-"、限长。"""
    if not task_id:
        return new_task_id()

    name = task_id.strip().replace("\\", "/").split("/")[-1]
    name = _SAFE_ID_RE.sub("-", name).strip(".-_")
    if len(name) > _MAX_ID_LEN:
        name = name[:_MAX_ID_LEN].strip(".-_")
    return name or new_task_id()


def new_task_id() -> str:
    """生成一个新 ID：时间戳 + 短 uuid，天然不撞名。"""
    return f"task_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"


class Event(BaseModel):
    """事件流上的一行账。字段集与规格 §7.3 一致，extra="forbid"：

    多余字段直接报错——事件要永久留存，宽进的字段半年后没人认得。
    """

    model_config = ConfigDict(extra="forbid")

    seq: int = _SEQ_UNASSIGNED  # 流内单调递增；0 = 待 store 分配
    v: int = 1  # schema 版本：事件永久留存，没版本号半年后读不懂旧账
    task_id: str
    state: str | None = None  # 状态机状态（T1.2 起填充；会话事件可空）
    phase: str = "committed"  # intent / committed / aborted（两段式，T3.5 用全）
    action: str  # 动作名，如 "session_created" / "history_replaced"
    payload: dict = Field(default_factory=dict)  # 动作附加数据
    ts: float = Field(default_factory=time.time)  # Unix 时间戳
    parent_task_id: str | None = None  # 树形事件流预留（v2.5 并行假设），本版恒空


class StateStore:
    """一条 task 一个 JSONL 文件的追加式事件库。

    root 下文件名 = f"{task_id}{suffix}"；session.py 用 suffix=".json"
    保持上游文件名不变，内容从快照换成了事件流。
    """

    def __init__(self, root: Path, suffix: str = ".jsonl"):
        self.root = root
        self.suffix = suffix

    # _stream_path: task_id → 流文件路径，resolve 后断言不逃出根目录
    def _stream_path(self, task_id: str) -> Path:
        path = (self.root / f"{normalize_task_id(task_id)}{self.suffix}").resolve()
        if path.parent != self.root.resolve():
            # 字符清洗是第一道防线，resolve 断言是第二道——后者不信任前者
            raise ValueError("Invalid task id")
        return path

    # append: 原子追加一条事件（自动分配 seq），flush + fsync 后才返回
    def append(self, event: Event) -> Event:
        """追加一条事件并确保落盘。返回带上了真实 seq 的事件。"""
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._stream_path(event.task_id)

        # 封口撕裂尾行：上次崩溃可能留下无换行符的残渣，直接追加会把
        # 新账拼在残渣后面，一行污染两行——先截断到最后一个完整行末，
        # 让"重放丢弃撕裂尾行"从读取语义变成物理事实
        if path.exists():
            raw = path.read_bytes()
            if raw and not raw.endswith(b"\n"):
                with open(path, "r+b") as f:
                    f.truncate(raw.rfind(b"\n") + 1)
                    f.flush()
                    os.fsync(f.fileno())

        if event.seq == _SEQ_UNASSIGNED:
            event = event.model_copy(update={"seq": self._next_seq(path)})

        # 二进制追加：不做换行符翻译，读写的字节严格对称
        line = json.dumps(event.model_dump(), ensure_ascii=False).encode("utf-8") + b"\n"
        with open(path, "ab") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())  # write 成功 ≠ 落盘；fsync 成功才是（§7.4-1）
        return event

    # _next_seq: 现有最大 seq + 1；空流从 1 起
    def _next_seq(self, path: Path) -> int:
        seqs = [e.seq for e in self._parse_stream(path)]
        return max(seqs, default=0) + 1

    # replay: 重放一条流 → 恢复状态机视图（事件列表）
    def replay(self, task_id: str) -> list[Event]:
        """按 seq 升序返回全部有效事件。

        崩溃语义（§3.9）：末尾**解析不了**的残行丢弃（那是 kill -9 的
        现场残留）；能解析的末行照收（内容完整，只是换行符没落盘）；
        中间行损坏 = 真故障，抛 ValueError——把崩溃残渣当账目、
        把真损坏当残渣，两种都是灾难。
        """
        return self._parse_stream(self._stream_path(task_id))

    # last_state: 流里最后一条事件的 state 字段（无事件则 None）
    def last_state(self, task_id: str) -> str | None:
        events = self.replay(task_id)
        return events[-1].state if events else None

    # _parse_stream: 读文件 → 丢撕裂尾行 → 逐行解析 → 按 seq 去重排序
    def _parse_stream(self, path: Path) -> list[Event]:
        if not path.exists():
            return []

        # 二进制读 + 按 b"\n" 切：末段无换行 = 尾行候选（可能被 kill -9 撕裂）
        raw = path.read_bytes()
        *complete, tail = raw.split(b"\n")

        events: list[Event] = []
        for line in complete:
            event = self._parse_line(line, strict=True)
            if event is not None:
                events.append(event)

        tail_event = self._parse_line(tail, strict=False)
        if tail_event is not None:
            events.append(tail_event)

        # 按 seq 去重（恢复后重复追加同一序号是合法现场），再排序
        seen: set[int] = set()
        unique: list[Event] = []
        for event in sorted(events, key=lambda e: e.seq):
            if event.seq not in seen:
                seen.add(event.seq)
                unique.append(event)
        return unique

    # _parse_line: 单行 → Event；strict=True 用于完整行（损坏即抛错），
    # strict=False 用于尾行（任何解析失败都返回 None = 丢弃）
    def _parse_line(self, line: bytes, strict: bool) -> Event | None:
        if not line.strip():
            return None
        try:
            text = line.rstrip(b"\r").decode("utf-8")
            data = json.loads(text)
            return Event.model_validate(data)
        except (ValueError, UnicodeDecodeError):
            if strict:
                raise ValueError("Corrupt event line in stream") from None
            return None  # 尾行撕裂：kill -9 的残渣，不是账目

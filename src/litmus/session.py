"""会话持久化——保存与恢复对话（T1.1 起后端为 JSONL 事件流）。

上游实现把整个对话存成一个 JSON 快照。T1.1（规格 §7.5）把它**包裹**
为事件流：文件名仍是 `{会话ID}.json`，内容从单个快照换成逐条追加的
Event 行（见 events.py），恢复 = 重放事件流折叠出状态。

对外的函数签名、文件名、ID 清洗规则、损坏处理语义**全部不变**：

- `save_session`  → 追加 `session_created`（新流）+ `history_replaced`；
- `load_session`  → 重放折叠；空流/损坏 → None（坏文件当没有）；
- `list_sessions` → 逐文件折叠，坏的跳过；旧版整体 JSON 快照仍可读
  （迁移兼容：辨认标志是顶层带 "messages" 键）。

配对铁则的原子性由 events.py 保证：fsync 返回前不认为账已落账，
kill -9 撕裂的尾行在重放时自动丢弃。
"""

import json
import re
import time
import uuid
from pathlib import Path

from .events import Event, StateStore
from .guards import redact

SESSIONS_DIR = Path.home() / ".litmus" / "sessions"
_SAFE_SESSION_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_SESSION_ID_LEN = 100  # 让文件名宽度舒适地留在系统上限之内


# _normalize_session_id: 清洗会话 ID，去掉不安全字符并限制长度
def _normalize_session_id(session_id: str | None) -> str:
    if not session_id:
        return _new_session_id()

    name = session_id.strip().replace("\\", "/").split("/")[-1]
    name = _SAFE_SESSION_RE.sub("-", name).strip(".-_")
    if len(name) > _MAX_SESSION_ID_LEN:
        name = name[:_MAX_SESSION_ID_LEN].strip(".-_")
    return name or _new_session_id()


# _new_session_id: 生成一个新的会话 ID（时间戳+短 uuid）
def _new_session_id() -> str:
    return f"session_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"


# _store: 以当前 SESSIONS_DIR 建一个事件库（函数内取值，monkeypatch 才生效）
def _store() -> StateStore:
    return StateStore(SESSIONS_DIR, suffix=".json")


# _fold: 重放事件流折叠出 (messages, model)；没有 model 记录则 None
def _fold(events: list[Event]) -> tuple[list[dict], str] | None:
    messages: list[dict] = []
    model: str | None = None
    for event in events:
        if event.action in ("session_created", "model_set"):
            model = event.payload.get("model", model)
        elif event.action == "history_replaced":
            messages = list(event.payload.get("messages", []))
            model = event.payload.get("model", model)
        elif event.action == "message_appended":
            messages.append(event.payload.get("message", {}))
        # 未知的 action 跳过：旧版本 reader 读新账，宁缺勿错
    if model is None:
        return None
    return messages, model


# _read_legacy_snapshot: 旧版整体 JSON 快照的迁移兼容读取
def _read_legacy_snapshot(path: Path) -> tuple[list[dict], str] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data["messages"], data["model"]
    except (json.JSONDecodeError, UnicodeDecodeError, KeyError, OSError):
        return None


# save_session: 把对话与模型配置以事件流落盘，返回会话 ID
def save_session(messages: list[dict], model: str, session_id: str | None = None) -> str:
    """把对话保存到磁盘，返回会话 ID。

    落盘前做密钥形态脱敏（ADR-030⑤）：存档不再明文携带密钥——
    上下文运行时不脱（入口守卫已截住），账面是最后一道。
    """
    session_id = _normalize_session_id(session_id)
    store = _store()
    store.root.mkdir(parents=True, exist_ok=True)

    safe_messages = [
        {**m, "content": redact(m["content"])}
        if isinstance(m.get("content"), str)
        else m
        for m in messages
    ]

    # 新流先立户头；老流只补一条整体替换——重放折叠总是收敛到这次保存的状态
    if not store.replay(session_id):
        store.append(Event(task_id=session_id, action="session_created", payload={"model": model}))
    store.append(
        Event(
            task_id=session_id,
            action="history_replaced",
            payload={"messages": safe_messages, "model": model},
        )
    )
    return session_id


# load_session: 重放会话事件流，返回 (messages, model)，损坏/缺失则返回 None
def load_session(session_id: str) -> tuple[list[dict], str] | None:
    """载入一个已保存的会话，返回 (messages, model) 或 None。"""
    store = _store()
    try:
        events = store.replay(session_id)
        folded = _fold(events)
    except (ValueError, UnicodeDecodeError, OSError):
        # 中段损坏属于"文件坏了"，与会话不存在同等对待：绝不送半个历史出门
        return None
    if folded is not None:
        return folded

    # 事件流为空：可能是旧版快照（迁移兼容），也可能是真损坏——都按原语义给 None
    path = store._stream_path(session_id)
    return _read_legacy_snapshot(path) if path.exists() else None


# list_sessions: 列出已保存会话，最新的在前，附模型与首条用户预览
def list_sessions() -> list[dict]:
    """列出可用会话，最新的在前。"""
    if not SESSIONS_DIR.exists():
        return []

    store = _store()
    sessions = []
    for f in sorted(SESSIONS_DIR.glob("*.json"), reverse=True):
        try:
            messages: list[dict] | None = None
            model = "?"
            saved_at = "?"
            try:
                events = store.replay(f.stem)
            except (ValueError, UnicodeDecodeError, OSError):
                events = []
            folded = _fold(events) if events else None
            if folded is not None:
                messages, model = folded
                saved_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(events[-1].ts))
            else:
                # 旧版整体快照兜底（含空事件流的损坏文件——按原语义跳过）
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                    messages = data.get("messages")
                    model = data.get("model", "?")
                    saved_at = data.get("saved_at", "?")
                except (json.JSONDecodeError, UnicodeDecodeError, OSError):
                    continue
            if not messages:
                continue
            # 取第一条用户消息作为预览
            preview = ""
            for m in messages:
                if m.get("role") == "user" and m.get("content"):
                    preview = m["content"][:80]
                    break
            sessions.append({
                "id": f.stem,
                "model": model,
                "saved_at": saved_at,
                "preview": preview,
            })
        except (json.JSONDecodeError, UnicodeDecodeError, KeyError):
            continue

    return sessions[:20]  # 最多 20 条

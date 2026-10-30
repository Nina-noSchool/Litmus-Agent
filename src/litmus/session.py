"""会话持久化——保存与恢复对话。

Claude Code 用 QueryEngine（1295 行）维护会话状态。
litmus 把它蒸馏成：messages 的 JSON 快照 + 模型配置。
"""

import json
import re
import time
import uuid
from pathlib import Path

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


# _session_path: 把会话 ID 映射为磁盘上的 JSON 文件路径
def _session_path(session_id: str) -> Path:
    path = (SESSIONS_DIR / f"{_normalize_session_id(session_id)}.json").resolve()
    root = SESSIONS_DIR.resolve()
    if root != path.parent:
        raise ValueError("Invalid session id")
    return path


# save_session: 把对话与模型配置落盘，返回会话 ID
def save_session(messages: list[dict], model: str, session_id: str | None = None) -> str:
    """把对话保存到磁盘，返回会话 ID。"""
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

    session_id = _normalize_session_id(session_id)

    data = {
        "id": session_id,
        "model": model,
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "messages": messages,
    }

    path = _session_path(session_id)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return session_id


# load_session: 读回会话，返回 (messages, model)，损坏/缺失则返回 None
def load_session(session_id: str) -> tuple[list[dict], str] | None:
    """载入一个已保存的会话，返回 (messages, model) 或 None。"""
    path = _session_path(session_id)
    if not path.exists():
        return None

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data["messages"], data["model"]
    except (json.JSONDecodeError, UnicodeDecodeError, KeyError, OSError):
        # 损坏或被截断的会话文件不应让 resume 崩溃
        return None


# list_sessions: 列出已保存会话，最新的在前，附模型与首条用户预览
def list_sessions() -> list[dict]:
    """列出可用会话，最新的在前。"""
    if not SESSIONS_DIR.exists():
        return []

    sessions = []
    for f in sorted(SESSIONS_DIR.glob("*.json"), reverse=True):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            # 取第一条用户消息作为预览
            preview = ""
            for m in data.get("messages", []):
                if m.get("role") == "user" and m.get("content"):
                    preview = m["content"][:80]
                    break
            sessions.append({
                "id": data.get("id", f.stem),
                "model": data.get("model", "?"),
                "saved_at": data.get("saved_at", "?"),
                "preview": preview,
            })
        except (json.JSONDecodeError, UnicodeDecodeError, KeyError):
            continue

    return sessions[:20]  # 最多 20 条
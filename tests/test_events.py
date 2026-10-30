"""事件流（T1.1）的行为契约：原子追加、重放恢复、崩溃语义、会话兼容。

核心 DoD（规格 §7.5 T1.1）：kill -9 模拟后重放恢复到一致状态；
上游功能不回退（由既有 225 测试 + 本文件的旧版快照兼容测试共同保证）。
"""

import json

import pytest
from pydantic import ValidationError

from litmus import session as session_module
from litmus.events import Event, StateStore


def _event(task_id: str = "t", action: str = "noop", **kwargs) -> Event:
    return Event(task_id=task_id, action=action, **kwargs)


def test_append_assigns_monotonic_seq_and_replays(tmp_path):
    store = StateStore(tmp_path)
    first = store.append(_event(action="a"))
    second = store.append(_event(action="b"))
    third = store.append(_event(action="c"))

    assert [first.seq, second.seq, third.seq] == [1, 2, 3]

    stream = store.replay("t")
    assert [e.action for e in stream] == ["a", "b", "c"]
    assert [e.seq for e in stream] == [1, 2, 3]


def test_replay_recovers_after_simulated_kill9(tmp_path):
    """DoD 主测：进程死于写入途中（半个 JSON 没了换行符），重放必须
    恢复到最后一个一致状态；下一次追加从正确序号继续且不再被残渣污染。"""
    store = StateStore(tmp_path)
    for action in ("a", "b", "c"):
        store.append(_event(action=action))

    # 模拟 kill -9：一条事件只写了一半，没有换行符
    stream_path = tmp_path / "t.jsonl"
    with open(stream_path, "ab") as f:
        f.write(b'{"seq": 4, "task_id": "t", "action": "to')
        f.flush()

    # 重放丢弃撕裂尾行，账面回到三个完整事件
    stream = store.replay("t")
    assert [e.action for e in stream] == ["a", "b", "c"]

    # 封口后继续追加：新账不被拼接到残渣后面，序号接得上
    fourth = store.append(_event(action="d"))
    assert fourth.seq == 4
    assert [e.action for e in store.replay("t")] == ["a", "b", "c", "d"]


def test_append_seals_torn_tail_physically(tmp_path):
    """封口是物理动作：追加后文件里不应再有无换行符的残渣。"""
    store = StateStore(tmp_path)
    store.append(_event(action="a"))
    stream_path = tmp_path / "t.jsonl"
    with open(stream_path, "ab") as f:
        f.write(b'{"torn": tru')

    store.append(_event(action="b"))

    raw = stream_path.read_bytes()
    assert raw.endswith(b"\n")
    assert b'{"torn": tru' not in raw  # 残渣已被截断，而不是被拼接


def test_replay_accepts_complete_tail_without_newline(tmp_path):
    """内容完整的末行即使丢了换行符也照收——它不是残渣，是没盖章的完整账。"""
    store = StateStore(tmp_path)
    store.append(_event(action="a"))
    event = _event(action="b")
    line = json.dumps(event.model_copy(update={"seq": 2}).model_dump(), ensure_ascii=False)
    with open(tmp_path / "t.jsonl", "ab") as f:
        f.write(line.encode("utf-8"))  # 无换行符

    stream = store.replay("t")
    assert [e.action for e in stream] == ["a", "b"]


def test_replay_dedupes_by_seq(tmp_path):
    """恢复后重复追加同一序号是合法现场：重放按 seq 去重（幂等）。"""
    store = StateStore(tmp_path)
    store.append(_event(action="a"))
    duplicated = store.append(_event(action="b"))
    raw_line = json.dumps(duplicated.model_dump(), ensure_ascii=False)
    with open(tmp_path / "t.jsonl", "ab") as f:
        f.write(raw_line.encode("utf-8") + b"\n")

    stream = store.replay("t")
    assert [e.action for e in stream] == ["a", "b"]


def test_replay_raises_on_midstream_corruption(tmp_path):
    """完整行中间的损坏是真故障，不是崩溃残渣——必须抛错而不是静默吞掉。"""
    store = StateStore(tmp_path)
    store.append(_event(action="a"))
    store.append(_event(action="c"))
    # 在两条好账中间插一行坏的（有换行符 = "完整行"）
    raw = (tmp_path / "t.jsonl").read_bytes()
    lines = raw.split(b"\n")
    poisoned = lines[0] + b"\n" + b"{corrupt" + b"\n" + lines[1] + b"\n"
    (tmp_path / "t.jsonl").write_bytes(poisoned)

    with pytest.raises(ValueError):
        store.replay("t")


def test_last_state_returns_final_event_state(tmp_path):
    store = StateStore(tmp_path)
    assert store.last_state("t") is None  # 空流

    store.append(_event(action="a", state="PLAN"))
    store.append(_event(action="b", state="EDIT"))
    assert store.last_state("t") == "EDIT"


def test_event_schema_forbids_extra_fields(tmp_path):
    """extra="forbid"：事件永久留存，宽进的字段半年后没人认得。"""
    with pytest.raises(ValidationError):
        Event(task_id="t", action="a", mystery_field=1)


def test_missing_stream_replays_empty(tmp_path):
    store = StateStore(tmp_path)
    assert store.replay("never-existed") == []


def test_legacy_json_snapshot_still_loadable(tmp_path, monkeypatch):
    """上游兼容：T1.1 之前的整体 JSON 快照仍能被 load_session 读回。"""
    monkeypatch.setattr(session_module, "SESSIONS_DIR", tmp_path)
    legacy = {
        "id": "old_way",
        "model": "legacy-model",
        "saved_at": "2026-10-01 00:00:00",
        "messages": [{"role": "user", "content": "老格式会话"}],
    }
    (tmp_path / "old_way.json").write_text(
        json.dumps(legacy, ensure_ascii=False), encoding="utf-8"
    )

    assert session_module.load_session("old_way") == (
        [{"role": "user", "content": "老格式会话"}],
        "legacy-model",
    )
    # 列表也能看到旧会话
    listed = session_module.list_sessions()
    assert [s["id"] for s in listed] == ["old_way"]


def test_save_appends_not_rewrites_stream(tmp_path, monkeypatch):
    """事件流的存档是追加：两次保存同一会话，流里能看到两次历史的账。"""
    monkeypatch.setattr(session_module, "SESSIONS_DIR", tmp_path)

    session_module.save_session([{"role": "user", "content": "v1"}], "m", "s1")
    session_module.save_session([{"role": "user", "content": "v2"}], "m2", "s1")

    stream = StateStore(tmp_path, suffix=".json").replay("s1")
    actions = [e.action for e in stream]
    assert actions == ["session_created", "history_replaced", "history_replaced"]

    # 折叠语义：后一次保存赢——load 拿到的是最新状态
    assert session_module.load_session("s1") == (
        [{"role": "user", "content": "v2"}],
        "m2",
    )

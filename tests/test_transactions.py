"""事务级回滚（T3.1）的离线契约：per-task 栈隔离（跨任务 undo 不可达）。

record 的生命周期与真实 edit/write 一致：变更前登记前像。
"""

from litmus.transactions import TaskCheckpoints


def test_stacks_are_isolated_across_tasks(tmp_path):
    """跨任务 undo 不可达：任务 A 的撤销永远碰不到任务 B 的文件。"""
    a_file = tmp_path / "taskA" / "code.py"
    b_file = tmp_path / "taskB" / "code.py"
    a_file.parent.mkdir()
    b_file.parent.mkdir()
    a_file.write_text("a-v1", encoding="utf-8")
    b_file.write_text("b-v1", encoding="utf-8")

    task_a = TaskCheckpoints(tmp_path / "taskA" / "checkpoints.json")
    task_b = TaskCheckpoints(tmp_path / "taskB" / "checkpoints.json")

    task_a.record(a_file)  # 变更前登记
    task_b.record(b_file)
    a_file.write_text("a-v2", encoding="utf-8")
    b_file.write_text("b-v2", encoding="utf-8")

    # 任务 A 撤销：只回到 a-v1，B 的世界分毫不动
    assert task_a.undo().startswith("Restored")
    assert a_file.read_text(encoding="utf-8") == "a-v1"
    assert b_file.read_text(encoding="utf-8") == "b-v2"
    assert task_b.pending() == 1


def test_undo_created_file_deletes_it(tmp_path):
    target = tmp_path / "new.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    task = TaskCheckpoints(tmp_path / "ck.json")

    task.record(target)  # 登记时文件不存在 → 前像 None
    target.write_text("born this task", encoding="utf-8")

    task.undo()
    assert not target.exists()  # 删除 = 恢复到"不存在"
    assert task.pending() == 0


def test_stack_survives_reload_from_persistence(tmp_path):
    target = tmp_path / "code.py"
    target.write_text("v1", encoding="utf-8")
    persist = tmp_path / "ck.json"

    first = TaskCheckpoints(persist)
    first.record(target)  # 登记前像 v1
    target.write_text("v2", encoding="utf-8")
    assert first.pending() == 1

    # 进程重启：从持久化档恢复栈，undo 语义完整
    second = TaskCheckpoints(persist)
    assert second.pending() == 1
    second.undo()
    assert target.read_text(encoding="utf-8") == "v1"


def test_corrupt_persistence_starts_empty(tmp_path):
    persist = tmp_path / "ck.json"
    persist.write_text("{broken", encoding="utf-8")

    task = TaskCheckpoints(persist)
    assert task.pending() == 0
    assert "Nothing to undo." in task.undo()

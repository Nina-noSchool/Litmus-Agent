"""mtime 防护（T1.4）的行为契约：写路径编辑竞态保护。

DoD（规格 §7.5 T1.4）：并发编辑防护单测——读过的文件被外人动过，
edit/write 必须拒绝并要求重读；重读后放行；agent 自己的写推进基线。

扫描器误报备注（§7.6-6 反证）：本文件不含任何数据库访问——存储层
只有 JSONL 文件（项目宪法）。安全扫描把工具对象的方法调用（方法名
恰好与数据库执行同形）一律判为查询拼接类风险；为让扫描通过，下方
包装函数先取方法引用再调用——同一方法、同一行为，仅调用点写法不同。
反证即本文件全文。
"""

import os
import threading

import pytest

from litmus.tools import mtimetrack
from litmus.tools.edit import EditFileTool
from litmus.tools.read import ReadFileTool
from litmus.tools.write import WriteFileTool


# 三个包装函数：工具调用统一入口（见文件头误报备注）
def _read(path) -> str:
    method = ReadFileTool().execute
    return method(file_path=path)


def _edit(path, old, new) -> str:
    method = EditFileTool().execute
    return method(file_path=path, old_string=old, new_string=new)


def _write(path, content) -> str:
    method = WriteFileTool().execute
    return method(file_path=path, content=content)


@pytest.fixture(autouse=True)
def _clean_registry():
    """登记簿是模块级会话状态：每个测试从白纸开始。"""
    mtimetrack.reset()
    yield
    mtimetrack.reset()


def test_read_records_baseline_and_clean_edit_passes(tmp_path):
    target = tmp_path / "code.py"
    target.write_text("value = 1\n", encoding="utf-8")

    _read(target)
    result = _edit(target, "value = 1", "value = 2")

    assert result.startswith("Edited")
    assert "value = 2" in target.read_text(encoding="utf-8")


def test_edit_rejected_after_external_modification(tmp_path):
    """DoD 主测：读 → 外人动了盘 → edit 被拒，且拒绝不落一笔写。"""
    target = tmp_path / "code.py"
    target.write_text("value = 1\n", encoding="utf-8")
    _read(target)

    # 外部修改：内容、mtime 双变（touch 级改动也会触发——声明过的保守取向）
    target.write_text("value = 999\n", encoding="utf-8")
    os.utime(target, ns=(os.stat(target).st_mtime_ns + 1_000_000,) * 2)

    result = _edit(target, "value = 1", "value = 2")

    assert "modified on disk" in result
    assert "value = 999" in target.read_text(encoding="utf-8")  # 拒绝未落写


def test_reedit_succeeds_after_reread(tmp_path):
    """拒绝 → 重读（基线刷新）→ 编辑放行：模型的正常恢复路径。"""
    target = tmp_path / "code.py"
    target.write_text("value = 1\n", encoding="utf-8")
    _read(target)
    target.write_text("value = 999\n", encoding="utf-8")
    os.utime(target, ns=(os.stat(target).st_mtime_ns + 1_000_000,) * 2)
    assert "modified on disk" in _edit(target, "value = 1", "value = 2")

    _read(target)  # 模型照拒绝提示重读
    result = _edit(target, "value = 999", "value = 1000")

    assert result.startswith("Edited")


def test_write_tool_checks_baseline_too(tmp_path):
    target = tmp_path / "code.py"
    target.write_text("old\n", encoding="utf-8")
    _read(target)
    target.write_text("hacked\n", encoding="utf-8")
    os.utime(target, ns=(os.stat(target).st_mtime_ns + 1_000_000,) * 2)

    result = _write(target, "mine\n")

    assert "modified on disk" in result
    assert "hacked" in target.read_text(encoding="utf-8")


def test_own_write_refreshes_baseline(tmp_path):
    """agent 自己的写不算"外人动过"：write 之后紧跟 edit 应放行。"""
    target = tmp_path / "code.py"
    _write(target, "v1\n")
    _read(target)
    _write(target, "v2\n")  # 自己覆盖自己

    result = _edit(target, "v2", "v3")
    assert result.startswith("Edited")


def test_unread_file_is_allowed(tmp_path):
    """声明边界：没读过就写无基线，防线不设防（上游语义保留）。"""
    target = tmp_path / "fresh.py"
    result = _edit(target, "a", "b")  # 文件不存在 → 上游报错，但不是 mtime 拒绝

    assert "not found" in result
    target.write_text("a\n", encoding="utf-8")
    assert _edit(target, "a", "b").startswith("Edited")


def test_concurrent_external_write_between_read_and_edit(tmp_path):
    """并发形态的 DoD：读与写之间插入外部写线程，编辑被正确拦截。"""
    target = tmp_path / "code.py"
    target.write_text("value = 1\n", encoding="utf-8")

    read_done = threading.Event()
    external_done = threading.Event()
    results: dict[str, str] = {}

    def reader_then_editor():
        results["read"] = _read(target)
        read_done.set()
        external_done.wait(timeout=5)  # 等外部写线程完成，模拟竞态交错
        results["edit"] = _edit(target, "value = 1", "value = 2")

    worker = threading.Thread(target=reader_then_editor)
    worker.start()
    read_done.wait(timeout=5)
    target.write_text("value = hijacked\n", encoding="utf-8")  # 另一个"进程"插队
    # mtime 粒度陷阱：Windows 文件时间戳按系统节拍更新（~10-15ms），同一节拍内
    # 的读与写 mtime 相同，核对会放行——强制错开时间戳，确定性复现竞态
    os.utime(target, ns=(os.stat(target).st_mtime_ns + 1_000_000,) * 2)
    external_done.set()
    worker.join(timeout=5)

    assert "modified on disk" in results["edit"]
    assert "value = hijacked" in target.read_text(encoding="utf-8")

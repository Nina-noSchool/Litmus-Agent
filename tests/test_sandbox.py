"""sandbox（T2.3）的离线契约：解析器正确性 + 注入边界消毒。"""

import pytest

from litmus.sandbox import parse_pytest, run_pytest, workspace_dir

_CANNED = """\
============================= test session starts ==============================
collected 5 items

tests/test_days_in_month.py::test_february PASSED                    [ 20%]
tests/test_is_leap.py::test_century_years FAILED                     [ 40%]
tests/test_is_leap.py::test_regular_years PASSED                     [ 60%]

=================================== FAILURES ===================================
_____________________________ test_century_years ______________________________

    def test_century_years():
>       assert is_leap(1900) is False
E       assert True is False
E        +  where True = is_leap(1900)

minidate/../tests/test_is_leap.py:11: AssertionError
=========================== short test summary info ============================
FAILED tests/test_is_leap.py::test_century_years - assert True is False
"""


def test_parse_pytest_extracts_outcomes():
    tests = {t.name: t.outcome for t in parse_pytest(_CANNED)}

    assert tests == {
        "tests/test_days_in_month.py::test_february": "pass",
        "tests/test_is_leap.py::test_century_years": "fail",
        "tests/test_is_leap.py::test_regular_years": "pass",
    }


def test_parse_pytest_backfills_failure_message_with_file_line():
    (failed,) = [t for t in parse_pytest(_CANNED) if t.outcome == "fail"]

    assert "AssertionError" in failed.message
    assert "test_is_leap.py:11" in failed.message  # 证据 file:line 的来源


def test_workspace_dir_sanitizes_task_id():
    assert workspace_dir("t23-minidate") == "~/litmus/workspaces/t23-minidate"
    # 路径逃逸在 normalize 层就被清洗成普通文件名
    assert workspace_dir("../../etc/passwd") == "~/litmus/workspaces/passwd"


def test_run_pytest_rejects_unsafe_targets():
    with pytest.raises(ValueError):
        run_pytest("~/litmus/workspaces/t1", targets="tests; rm -rf /")

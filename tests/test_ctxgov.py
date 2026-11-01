"""ctxgov（T4.1）的 DoD 契约：大结果落盘留指针 / 结构化表 / 证据保护区。

规格 §7.5-T4.1 三条 DoD：
1. >2000 token 输出被截断留指针（单测）；
2. pytest 输出解析出结构化表（单测）；
3. 证据行在裁剪后仍完整在上下文（单测，§7.4-14 压缩禁区）。
"""

import hashlib

from litmus.ctxgov import (
    estimate_tokens,
    parse_pytest_report,
    pytest_context_block,
    spill_if_large,
    window_failure_block,
)
from litmus.sandbox import parse_pytest
from litmus.verifier import TestOutcome, TestRunResult, Verifier


def _pytest_output(noise_lines: int) -> str:
    """合成 pytest -v 输出：1 失败 + 2 通过 + 长 traceback 源码回显 + Captured 噪声 N 行。"""
    noise = "\n".join(f"checking year {y} details" for y in range(2000, 2000 + noise_lines))
    filler = "\n".join(f"        src-context-line {i}" for i in range(40))  # 长tb源码回显，无锚点
    return (
        "============================= test session starts ==============================\n"
        "collected 3 items\n"
        "\n"
        "tests/test_leap.py::test_regular PASSED                             [ 33%]\n"
        "tests/test_leap.py::test_century FAILED                             [ 66%]\n"
        "tests/test_leap.py::test_quarter PASSED                             [100%]\n"
        "\n"
        "=================================== FAILURES ===================================\n"
        "_________________________________ test_century _________________________________\n"
        "\n"
        "    def test_century():\n"
        "        for y in range(100, 2000, 100):\n"
        ">           assert is_leap(y) == expected(y)\n"
        "E           assert False == True\n"
        "E            +  where False = is_leap(1900)\n"
        "E            +    where expected(1900) = True\n"
        "\n"
        f"{filler}\n"
        "core/leap.py:88: AssertionError\n"
        "------------------------------ Captured stdout call -----------------------------\n"
        f"{noise}\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/test_leap.py::test_century - assert False == True\n"
        "========================= 1 failed, 2 passed in 0.04s =========================\n"
        "\n"
        "============================= slowest 10 durations =============================\n"
        "0.01s call     tests/test_leap.py::test_century\n"
        "0.00s setup    tests/test_leap.py::test_regular\n"
    )


# sandbox 旧契约形状的 canned（帧行带 ../ 前缀，验证路径解析不挑食）
_SB_CANNED = (
    "collected 2 items\n"
    "\n"
    "tests/test_is_leap.py::test_century_years FAILED                     [ 50%]\n"
    "tests/test_is_leap.py::test_regular PASSED                           [100%]\n"
    "\n"
    "=================================== FAILURES ===================================\n"
    "_____________________________ test_century_years ______________________________\n"
    "\n"
    "    def test_century_years():\n"
    ">       assert is_leap(1900) is False\n"
    "E       assert True is False\n"
    "\n"
    "minidate/../tests/test_is_leap.py:11: AssertionError\n"
    "=========================== short test summary info ============================\n"
    "FAILED tests/test_is_leap.py::test_century_years - assert True is False\n"
)


def test_estimate_tokens_deterministic_and_cjk_aware():
    ascii_text = "abcdefgh" * 100  # 800 ASCII ≈ 200 token
    cjk_text = "上下文治理" * 10  # 50 个 CJK 字 ≈ 50 token
    assert estimate_tokens(ascii_text) == 200
    assert estimate_tokens(cjk_text) == 50
    assert estimate_tokens(ascii_text) == estimate_tokens(ascii_text)  # 确定性


def test_small_output_passes_through(tmp_path):
    kept, ref = spill_if_large("tiny output", tmp_path, "tool")
    assert kept == "tiny output"
    assert ref is None


def test_large_output_spilled_with_pointer(tmp_path):
    """DoD-1：>2000 token 全文落盘，上下文只剩指针 + 预览。"""
    body = "start-canary\n" + "filler line\n" * 999 + "mid-canary\n" + "filler line\n" * 999 + "end-canary\n"
    kept, ref = spill_if_large(body, tmp_path, "bash-run", threshold_tokens=2000)

    assert ref is not None and ref.truncated and ref.tokens > 2000
    artifact = tmp_path / "bash-run.log"
    assert artifact.read_text(encoding="utf-8") == body  # 全文落盘，一字不少
    assert ref.sha256 == hashlib.sha256(body.encode("utf-8")).hexdigest()
    assert "output spilled" in kept and ref.artifact in kept
    assert "start-canary" in kept and "end-canary" in kept  # 首尾预览
    assert "mid-canary" not in kept  # 中段只留指针


def test_spill_prefers_structured_summary_over_preview(tmp_path):
    body = "start-canary\n" + "filler line\n" * 1200
    kept, _ = spill_if_large(body, tmp_path, "pytest", summary="[TEST RESULTS] 1 failed, 2 passed")
    assert "[TEST RESULTS] 1 failed, 2 passed" in kept
    assert "start-canary" not in kept  # 给了结构化摘要就不再放原始预览


def test_parse_report_structured_table():
    """DoD-2：pytest 输出 → 结构化表（结果/file:line/耗时/计数）。"""
    report = parse_pytest_report(_pytest_output(50))
    by_name = {t.name: t for t in report.outcomes}

    assert set(by_name) == {
        "tests/test_leap.py::test_regular",
        "tests/test_leap.py::test_century",
        "tests/test_leap.py::test_quarter",
    }
    failed = by_name["tests/test_leap.py::test_century"]
    assert failed.outcome == "fail"
    assert failed.file == "core/leap.py" and failed.line == 88  # 帧行定位
    assert "assert False == True" in failed.message  # E 详情进摘要
    assert ">           assert is_leap(y) == expected(y)" in failed.message  # 断言源行进摘要
    assert report.summary == "1 failed, 2 passed"
    assert report.duration_s == 0.04
    assert report.durations["tests/test_leap.py::test_century"] == 10.0
    assert by_name["tests/test_leap.py::test_regular"].duration_ms == 0.0


def test_parse_report_parametrized_ids_with_spaces():
    """parametrize id 含空格（cron 表达式 `[0 0 * * *]`）——nodeid 不得被首空格截断。

    采集真仓 validators-002 时踩到的缺口：旧解析按第一个空格切 name/outcome，
    带空格的参数 id 让 outcome 词对不上、整行被静默丢弃（26 测试全蒸发）。
    """
    text = (
        "tests/test_cron.py::test_returns_true_on_valid_cron[0 0 * * *] PASSED    [ 11%]\n"
        "tests/test_cron.py::test_returns_true_on_valid_cron[0 12 * * 7] FAILED    [ 22%]\n"
        "tests/test_cron.py::test_returns_failed_validation_on_invalid_cron[0 12 * * 8] PASSED [ 33%]\n"
        "tests/test_leap.py::test_plain PASSED                             [100%]"
    )
    report = parse_pytest_report(text)
    by_name = {t.name: t for t in report.outcomes}
    assert set(by_name) == {
        "tests/test_cron.py::test_returns_true_on_valid_cron[0 0 * * *]",
        "tests/test_cron.py::test_returns_true_on_valid_cron[0 12 * * 7]",
        "tests/test_cron.py::test_returns_failed_validation_on_invalid_cron[0 12 * * 8]",
        "tests/test_leap.py::test_plain",
    }
    assert by_name["tests/test_cron.py::test_returns_true_on_valid_cron[0 12 * * 7]"].outcome == "fail"


def test_sandbox_parse_supplies_structured_file_line():
    """sandbox 旧签名零改动地获得证据级字段（薄委托不破契约）。"""
    (failed,) = [t for t in parse_pytest(_SB_CANNED) if t.outcome == "fail"]
    assert failed.file == "minidate/../tests/test_is_leap.py"
    assert failed.line == 11
    assert "AssertionError" in failed.message


def test_window_protects_evidence_zone():
    """DoD-3（单元）：噪声全裁，锚点（>/E/帧）逐字保留。"""
    report = parse_pytest_report(_pytest_output(200))
    block_lines = report.failures[0].lines
    trimmed = window_failure_block(block_lines, context=4)
    joined = "\n".join(trimmed)

    for anchor in (
        ">           assert is_leap(y) == expected(y)",
        "E           assert False == True",
        "core/leap.py:88: AssertionError",
    ):
        assert anchor in joined  # 保护区原文
    assert "checking year 2050" not in joined  # 噪声被裁
    assert "lines trimmed" in joined  # 空隙留指针
    assert len(trimmed) < len(block_lines) // 5  # 真的裁了


def test_window_returns_small_blocks_untouched():
    lines = ["", "    def t():", ">   assert 1", "E   assert 0", "", "f.py:2: AssertionError"]
    assert window_failure_block(lines) == lines


def test_context_block_spills_when_still_large(tmp_path):
    """组装块本身超阈值（失败极多场景）：整块落盘，上下文只留结果表。"""
    report = parse_pytest_report(_pytest_output(2000))
    block = pytest_context_block(report, "/ws/pytest-raw.log", artifacts_dir=tmp_path, threshold_tokens=100)

    assert "output spilled" in block
    assert "FAIL  tests/test_leap.py::test_century" in block  # 结构化表仍在上下文
    assert "[TRACEBACK]" not in block  # traceback 细节落盘了
    spilled = (tmp_path / "pytest.log").read_text(encoding="utf-8")
    assert "[TRACEBACK] test_century" in spilled and "[RAW LOG] /ws/pytest-raw.log" in spilled


def test_verdict_evidence_survives_trimming(tmp_path):
    """DoD-3（系统级）：verdict 证据行及其调用栈在裁剪后的上下文中逐行俱在。"""
    report = parse_pytest_report(_pytest_output(200))
    run = TestRunResult(tests=report.outcomes, exit_code=1)
    verdict = Verifier().verify(run, ["tests/test_leap.py::test_century"], ["tests/test_leap.py::test_regular"])

    assert verdict.outcome == "fail"
    ref = verdict.evidence[0]
    assert (ref.file, ref.line) == ("core/leap.py", 88)  # 结构化字段直供判定

    block = pytest_context_block(report, "/ws/pytest-raw.log", artifacts_dir=tmp_path)
    assert f"{ref.file}:{ref.line}" in block
    excerpt = ref.excerpt
    if excerpt.startswith("["):  # 判定来源前缀（[FAIL_TO_PASS] 等）不是证据原文
        excerpt = excerpt.split("] ", 1)[1]
    for line in excerpt.splitlines():
        if line.strip():
            assert line in block  # §7.4-14：裁剪永不触碰证据


def test_verifier_prefers_structured_fields_over_regex():
    """结构化 file/line 优先于 message 正则——解析器是证据的第一供给方。"""
    t = TestOutcome(
        name="tests/test_leap.py::test_century",
        outcome="fail",
        file="core/leap.py",
        line=88,
        message="see other.py:99 for details",
    )
    run = TestRunResult(tests=[t], exit_code=1)
    verdict = Verifier().verify(run, ["tests/test_leap.py::test_century"], [])

    assert verdict.outcome == "fail"
    assert verdict.evidence[0].file == "core/leap.py"
    assert verdict.evidence[0].line == 88

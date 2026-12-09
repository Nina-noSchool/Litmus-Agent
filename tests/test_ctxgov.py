"""ctxgov（T4.1）的 DoD 契约：大结果落盘留指针 / 结构化表 / 证据保护区。

规格 §7.5-T4.1 三条 DoD：
1. >2000 token 输出被截断留指针（单测）；
2. pytest 输出解析出结构化表（单测）；
3. 证据行在裁剪后仍完整在上下文（单测，§7.4-14 压缩禁区）。
"""

import hashlib
from pathlib import Path

from litmus.ctxgov import (
    estimate_tokens,
    parse_pytest_report,
    pytest_context_block,
    pytest_note,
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
    artifact = Path(ref.artifact)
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


def test_spill_same_stem_does_not_overwrite(tmp_path):
    """同一 stem 的两次落盘各占一份：后一次不能盖掉前一次的全文。"""
    first = "first-canary\n" + "filler line\n" * 1200
    second = "second-canary\n" + "filler line\n" * 1200

    _, ref_a = spill_if_large(first, tmp_path, "tool-output", threshold_tokens=2000)
    _, ref_b = spill_if_large(second, tmp_path, "tool-output", threshold_tokens=2000)

    assert ref_a.artifact != ref_b.artifact
    assert Path(ref_a.artifact).read_text(encoding="utf-8") == first
    assert Path(ref_b.artifact).read_text(encoding="utf-8") == second


def test_spill_same_content_is_idempotent(tmp_path):
    """同内容重复落盘落到同一个文件：内容寻址，不产生重复副本。"""
    body = "canary\n" + "filler line\n" * 1200

    _, ref_a = spill_if_large(body, tmp_path, "tool-output", threshold_tokens=2000)
    _, ref_b = spill_if_large(body, tmp_path, "tool-output", threshold_tokens=2000)

    assert ref_a.artifact == ref_b.artifact
    assert len(list(tmp_path.glob("tool-output-*.log"))) == 1


def test_spill_pointer_says_how_to_read_middle(tmp_path):
    """指针自解释：总行数 + 回读方式，模型不必重跑命令去拿中段。"""
    body = "head-canary\n" + "filler line\n" * 1200 + "tail-canary\n"
    kept, ref = spill_if_large(body, tmp_path, "tool-output", threshold_tokens=2000)

    assert "1202 lines" in kept
    assert "read_file(offset, limit)" in kept
    assert ref.artifact in kept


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
    spilled = next(tmp_path.glob("pytest-*.log")).read_text(encoding="utf-8")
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


# ---- pytest_note：工具出口的一行注记（管道截断后仍能看到计数与清单） ----

_Q_OUTPUT = (
    "FAILED tests/test_utils/test_sentinel.py::test_parameter_duplication[pickle]"
    " - ValueError: not a valid Sentinel\n"
    "FAILED tests/test_utils/test_sentinel.py::test_identity[UNSET] - ValueError\n"
    "2 failed, 7 passed in 0.17s\n"
)


def test_pytest_note_carries_counts_and_failed_names():
    """-q 口径：末行计数 + 短摘要里的失败名，一行就能读完。"""
    note = pytest_note("python -m pytest tests -q", _Q_OUTPUT)
    assert note is not None
    assert "2 failed, 7 passed in 0.17s" in note
    assert "test_parameter_duplication[pickle]" in note
    assert "test_identity[UNSET]" in note


def test_pytest_note_reads_banner_form():
    """横幅口径（非 -q）：`==== 1 failed, 2 passed in 0.5s ====` 同样能取到计数。"""
    out = "===== 1 failed, 2 passed in 0.50s =====\n"
    note = pytest_note("pytest tests -v", out)
    assert note is not None
    assert "1 failed, 2 passed" in note


def test_pytest_note_flags_pipe_that_ate_the_list():
    """管道把清单切掉时明说——否则模型只会换个过滤条件再跑一遍。"""
    out = "2 failed, 7 passed in 0.17s\n"
    note = pytest_note("pytest tests -q 2>&1 | tail -n 3", out)
    assert note is not None
    assert "not captured" in note
    assert "without a pipe" in note


def test_pytest_note_stays_silent_when_list_is_complete():
    """清单完整时不加提示语，避免每轮都多一句噪声。"""
    note = pytest_note("pytest tests -q 2>&1 | tail -n 20", _Q_OUTPUT)
    assert note is not None
    assert "not captured" not in note


def test_pytest_note_truncates_long_list():
    """失败很多时只列前 N 条，其余折成 (+N more)，不让注记自己撑爆上下文。"""
    out = "".join(f"FAILED tests/t.py::test_{i} - E\n" for i in range(20))
    out += "20 failed in 3.00s\n"
    note = pytest_note("pytest tests -q", out, limit=8)
    assert note is not None
    assert note.count("tests/t.py::") == 8
    assert "(+12 more)" in note


def test_pytest_note_ignores_non_pytest_and_unrelated_output():
    """非 pytest 调用、以及 pytest 命令但输出里没有结果行，都返回 None（零成本旁路）。"""
    assert pytest_note("ls -la", _Q_OUTPUT) is None
    assert pytest_note("cat pyproject.toml | grep pytest", "pytest = \"^8\"\n") is None


def test_pytest_note_explains_nonzero_exit_without_failures():
    """全过却 exit=1（unraisable warning 被 filterwarnings=error 抬成错误）时说明清楚。"""
    out = "63 passed, 2 warnings in 12.34s\n[exit code: 1]\n"
    note = pytest_note("pytest tests -q", out)
    assert note is not None
    assert "exit=1 with 0 failing tests" in note
    assert "not a test failure" in note


def test_pytest_note_stays_quiet_when_exit_matches_failures():
    """有失败用例时退出码是结果的一部分，不需要额外解释。"""
    out = "2 failed, 7 passed in 0.17s\n[exit code: 1]\n"
    note = pytest_note("pytest tests -q", out)
    assert note is not None
    assert "not a test failure" not in note


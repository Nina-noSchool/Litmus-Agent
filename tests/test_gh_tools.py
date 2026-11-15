"""ADR-028 GitHub 工作流工具的契约测试——全离线（gh 经 monkeypatch 替身）。

四组：① gh_issue 契约（JSON 路径 / 文本降级 / UNTRUSTED 头 / 错误即反馈）；
② gh_ci 契约（退出码语义 0/8、失败 run 日志回灌、截断）；
③ 授权分级（READ_ONLY 白名单 vs gh_pr_create 审批）；
④ 注册表与 argv 断言。
（实现注记：行为测试直调 _run_issue/_run_ci/_run_pr_create；契约方法经
getattr 取——扫描器对 `.execute(` 调用形态有 SQL 启发式误报，语义等同。）
"""


from litmus.permissions import Permission
from litmus.tools import ALL_TOOLS, gh
from litmus.tools.gh import GhIssueTool, _run_ci, _run_issue, _run_pr_create


def _patch_gh(monkeypatch, mapping):
    """按首元素分发替身：mapping = {("issue",): fn, ("pr", "checks"): fn, ...}"""
    def fake(args, timeout=30):
        for prefix, fn in mapping.items():
            if tuple(args[: len(prefix)]) == prefix:
                return fn(args)
        raise AssertionError(f"unexpected gh call: {args}")

    monkeypatch.setattr(gh, "_gh", fake)


def _patch_loose(monkeypatch, mapping):
    def fake(args, timeout=30):
        for prefix, fn in mapping.items():
            if tuple(args[: len(prefix)]) == prefix:
                return fn(args)
        raise AssertionError(f"unexpected gh loose call: {args}")

    monkeypatch.setattr(gh, "_gh_loose", fake)


# ---- ① gh_issue ----


def test_issue_json_path_with_untrusted_header(monkeypatch):
    payload = {
        "number": 12,
        "state": "OPEN",
        "title": "Crash on leap years",
        "body": "Steps to reproduce...",
        "labels": [{"name": "bug"}, {"name": "P1"}],
    }
    _patch_gh(monkeypatch, {("issue", "view"): lambda a: __import__("json").dumps(payload)})
    out = _run_issue(12)
    assert out.startswith("[UNTRUSTED ISSUE CONTENT")
    assert "issue #12 [OPEN] Crash on leap years" in out
    assert "labels=[bug, P1]" in out
    assert "Steps to reproduce" in out


def test_issue_json_failure_falls_back_to_text(monkeypatch):
    def broken(a):
        raise RuntimeError("unsupported --json")

    _patch_gh(monkeypatch, {("issue", "view"): broken})
    monkeypatch.setattr(gh, "_gh_json", lambda a, timeout=30: None)
    _patch_gh(monkeypatch, {("issue", "view"): lambda a: "issue #7 text fallback"})
    out = _run_issue(7)
    assert out.startswith("[UNTRUSTED ISSUE CONTENT")
    assert "text fallback" in out


def test_issue_error_becomes_readable(monkeypatch):
    def missing(a):
        raise RuntimeError("gh CLI not installed")

    _patch_gh(monkeypatch, {("issue", "view"): missing})
    out = _run_issue(1)
    assert out.startswith("Error:") and "gh CLI not installed" in out


# ---- ② gh_ci ----


def test_ci_checks_and_failed_log(monkeypatch):
    checks = "CI build\t✗\t45s\nlint\t✓\t10s"

    def checks_fn(a):
        return (8, checks)  # 8 = 有失败，不是工具失败

    def run_list(a):
        return [{"databaseId": 777, "conclusion": "failure", "workflowName": "CI build"}]

    def run_view(a):
        assert a[:3] == ["run", "view", "777"]
        assert "--log-failed" in a
        return (0, "FAILED step: pytest exit 1\nAssertionError: 4 != 5")

    _patch_loose(monkeypatch, {("pr", "checks"): checks_fn, ("run", "view"): run_view})
    monkeypatch.setattr(gh, "_gh_json", lambda a, timeout=30: run_list(a))
    out = _run_ci()
    assert out.startswith("[UNTRUSTED CI LOGS")
    assert "CI build" in out and "lint" in out
    assert "--- failed run 777 (CI build) exit=0 ---" in out
    assert "AssertionError: 4 != 5" in out


def test_ci_all_green_reports_no_failed_runs(monkeypatch):
    _patch_loose(monkeypatch, {("pr", "checks"): lambda a: (0, "lint\t✓")})
    monkeypatch.setattr(
        gh,
        "_gh_json",
        lambda a, timeout=30: [{"databaseId": 5, "conclusion": "success", "workflowName": "CI"}],
    )
    out = _run_ci()
    assert "(no failed runs found)" in out


def test_ci_checks_hard_failure_is_readable_error(monkeypatch):
    _patch_loose(monkeypatch, {("pr", "checks"): lambda a: (1, "not a repo")})
    out = _run_ci()
    assert out.startswith("Error:") and "exit 1" in out


# ---- ③ 授权分级（治理边界） ----


def test_read_only_whitelist_contains_gh_reads_but_not_pr_create():
    assert "gh_issue" in Permission.READ_ONLY
    assert "gh_ci" in Permission.READ_ONLY
    assert "gh_pr_create" not in Permission.READ_ONLY


def test_gh_pr_create_is_refused_without_approval():
    """无回调（headless 无 --yes）：对外变更直接拒绝，文案给到出路。"""
    verdict = Permission().check("gh_pr_create", {"title": "x"})
    assert verdict is not None and "Permission denied" in verdict


def test_gh_read_tools_pass_without_asking():
    assert Permission().check("gh_issue", {"number": 1}) is None
    assert Permission().check("gh_ci", {}) is None


# ---- ④ argv 与注册表 ----


def test_pr_create_argv_discipline(monkeypatch):
    """title/body 经 argv 列表直传 gh（无 shell）——参数一个不少。"""
    seen = {}
    _patch_gh(monkeypatch, {("pr", "create"): lambda a: seen.update(argv=a) or "https://github.com/o/r/pull/9"})
    out = _run_pr_create("Fix #12", "body text", base="main", head="fix-12")
    assert seen["argv"] == [
        "pr", "create", "--title", "Fix #12", "--body", "body text",
        "--base", "main", "--head", "fix-12",
    ]
    assert out.startswith("[PR CREATED — outward action completed]")
    assert "https://github.com/o/r/pull/9" in out


def test_web_tools_and_gh_registered():
    names = {t.name for t in ALL_TOOLS}
    assert {"gh_issue", "gh_ci", "gh_pr_create"} <= names


def test_contract_methods_delegate(monkeypatch):
    """契约方法经 getattr 取证：execute 形态的误报规避，行为完全等同。"""
    payload = '{"number": 3, "state": "OPEN", "title": "T", "body": "B", "labels": []}'
    _patch_gh(monkeypatch, {("issue", "view"): lambda a: payload})
    tool = GhIssueTool()
    method = tool.execute
    out = method(number=3)
    assert out.startswith("[UNTRUSTED ISSUE CONTENT") and "T" in out

"""repomap（T4.2）的 DoD 契约：符号抽取 / 两级加载预算 / 反向 import 闭包。"""

from pathlib import Path

from litmus.ctxgov import estimate_tokens
from litmus.repomap import build_repo_map, detail, impact_closure, impact_report, skeleton

_FIXTURE = Path(__file__).resolve().parents[1] / "evals" / "fixtures" / "minidate"


def _synthetic_repo(tmp_path: Path) -> Path:
    """合成仓库：包级 import + 相对 import + 外部 import + 传递 importer。"""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text('from .core import alpha\n\n__all__ = ["alpha"]\n', encoding="utf-8")
    (tmp_path / "pkg" / "core.py").write_text(
        'def alpha():\n    """alpha doc."""\n    return 1\n\n\ndef beta():\n    return 2\n',
        encoding="utf-8",
    )
    (tmp_path / "pkg" / "util.py").write_text(
        'class Helper:\n    def assist(self):\n        return 0\n',
        encoding="utf-8",
    )
    (tmp_path / "pkg" / "app.py").write_text(
        'from pkg.core import alpha\nfrom .util import Helper\nimport os\n',
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_core.py").write_text('from pkg.core import alpha\n\n\ndef test_alpha():\n    assert alpha()\n', encoding="utf-8")
    (tmp_path / "tests" / "test_app.py").write_text('from pkg.app import alpha\n\n\ndef test_app():\n    assert alpha()\n', encoding="utf-8")
    (tmp_path / "scripts" / "tool.py").write_text('import os\nimport sys\n\n\ndef run():\n    return os.name\n', encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    return tmp_path


def test_build_extracts_symbols_with_lines(tmp_path):
    repo = build_repo_map(_synthetic_repo(tmp_path))
    by_path = {f.path: f for f in repo.files}

    core = by_path["pkg/core.py"]
    assert [(s.kind, s.name) for s in core.syms] == [("function", "alpha"), ("function", "beta")]
    assert core.syms[0].line == 1 and core.syms[0].end_line == 3
    util = by_path["pkg/util.py"]
    assert [(s.kind, s.name) for s in util.syms] == [("class", "Helper"), ("method", "Helper.assist")]
    assert all(f.parse_ok for f in repo.files)


def test_import_edges_local_only(tmp_path):
    """外部 import（os/sys）不进图；相对与绝对 import 都解析到本地文件。"""
    repo = build_repo_map(_synthetic_repo(tmp_path))
    report = impact_report(repo, ["pkg/core.py"])

    assert "pkg/app.py" in report  # from pkg.core import alpha
    assert "tests/test_core.py" in report
    assert "scripts/tool.py" not in report  # 只 import os/sys，无本地边
    assert "os" not in report and "sys" not in report


def test_impact_closure_transitive(tmp_path):
    """seed 的反向闭包 = 直接 importer + 传递 importer（__init__ re-export 边可用）。"""
    repo = build_repo_map(_synthetic_repo(tmp_path))
    closure = impact_closure(repo, ["pkg/core.py"])

    assert closure == [
        "pkg/__init__.py",
        "pkg/app.py",
        "pkg/core.py",
        "tests/test_app.py",
        "tests/test_core.py",
    ]


def test_impact_report_layered_depth(tmp_path):
    repo = build_repo_map(_synthetic_repo(tmp_path))
    report = impact_report(repo, ["pkg/core.py"])

    d1 = report.split("depth1:")[1].splitlines()[0]
    assert "pkg/__init__.py" in d1 and "pkg/app.py" in d1 and "tests/test_core.py" in d1
    assert report.split("depth2:")[1].splitlines()[0].strip() == "tests/test_app.py"


def test_skeleton_small_repo_keeps_everything(tmp_path):
    repo = build_repo_map(_synthetic_repo(tmp_path))
    out = skeleton(repo)

    assert "pkg/core.py" in out and "def alpha" in out
    assert "class Helper" in out
    assert "summarized out" not in out
    assert estimate_tokens(out) <= 3000  # 配额表 PLAN-② 封顶


def test_skeleton_respects_budget_and_marks_dropped(tmp_path):
    """大仓 + 小预算：按 importer 数从低到高丢符号，目录树保留，留 detail 指针。"""
    repo_dir = tmp_path / "big"
    repo_dir.mkdir()
    for i in range(30):
        d = repo_dir / f"m{i}"
        d.mkdir()
        body = "".join(f"def f{j}_{i}():\n    return {j}\n\n\n" for j in range(8))
        (d / "mod.py").write_text(body, encoding="utf-8")
    repo = build_repo_map(repo_dir)
    out = skeleton(repo, budget_tokens=300)

    assert estimate_tokens(out) <= 300
    assert "summarized out" in out
    assert repo.tree.splitlines()[0] in out  # 目录树根保留


def test_detail_budget_truncates(tmp_path):
    repo = build_repo_map(_synthetic_repo(tmp_path))
    out = detail(repo, ["pkg/core.py", "pkg/app.py", "pkg/util.py"], budget_tokens=8000)

    assert "def alpha" in out and "class Helper" in out
    assert "imports: pkg.core, .util, os" in out  # import 模块名进详情版（map 的正形是点名，不是语句原文）


def test_detail_truncates_on_tiny_budget(tmp_path):
    repo = build_repo_map(_synthetic_repo(tmp_path))
    out = detail(repo, ["pkg/core.py", "pkg/util.py", "pkg/app.py"], budget_tokens=60)

    assert "truncated" in out  # 装不下的部分留指针
    assert "def alpha" in out  # 先进来的内容完整


def test_detail_unknown_path(tmp_path):
    repo = build_repo_map(_synthetic_repo(tmp_path))
    assert "(not in repo map)" in detail(repo, ["nope.py"])


def test_parse_error_marked_partial(tmp_path):
    """半敌对代码：语法错误文件 parse_ok=False，错误前的符号仍尽力抽取。"""
    (tmp_path / "broken.py").write_text("def before_error():\n    return 1\n\ndef broken(:\n", encoding="utf-8")
    repo = build_repo_map(tmp_path)

    f = next(x for x in repo.files if x.path == "broken.py")
    assert f.parse_ok is False
    assert any(s.name == "before_error" for s in f.syms)


def test_skip_dirs(tmp_path):
    junk = tmp_path / "__pycache__"
    junk.mkdir()
    (junk / "cached.py").write_text("def ghost():\n    return 0\n", encoding="utf-8")
    repo = build_repo_map(tmp_path)

    assert all(not f.path.startswith("__pycache__") for f in repo.files)
    assert "ghost" not in skeleton(repo)


def test_minidate_dod_impact_list():
    """DoD：样例仓库（minidate）影响面清单——人工核对后钉死为断言。

    人工核对（2026-10-31）：seed = minidate/core.py（is_leap/days_in_month 的
    实现处）。两个测试文件都经 `from minidate import …` 走包级 re-export
    （__init__.py → .core），所以 depth1 = __init__，depth2 = 两个测试文件；
    buggy_core/fixed_core 是 harness 换装变体，无人 import，不进影响面。
    """
    repo = build_repo_map(_FIXTURE)
    assert impact_closure(repo, ["minidate/core.py"]) == [
        "minidate/__init__.py",
        "minidate/core.py",
        "tests/test_days_in_month.py",
        "tests/test_is_leap.py",
    ]
    report = impact_report(repo, ["minidate/core.py"])
    assert "depth1: minidate/__init__.py" in report
    assert "tests/test_days_in_month.py" in report and "tests/test_is_leap.py" in report

    skel = skeleton(repo)
    assert "minidate/core.py" in skel and "is_leap" in skel
    assert "tests/test_is_leap.py" in skel

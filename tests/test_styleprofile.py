"""styleprofile（风格档案，暗发布）的契约：确定性提取 / ≥N 入档 / 配额裁剪 / 默认 off。"""

from pathlib import Path

from litmus.repomap import build_repo_map
from litmus.styleprofile import build_style_profile, inject_style_profile, render_style_profile


def _repo(tmp_path: Path) -> Path:
    """合成仓：logging ×3 模块、DateError 层级、snake/camel 混合、pytest 惯例。"""
    (tmp_path / "core.py").write_text(
        'import logging\n\nlogger = logging.getLogger(__name__)\n\n\nclass DateError(ValueError):\n    """domain error."""\n\n\ndef days_in_year(year):\n    assert year > 0  # 生产代码里的 assert：不计入测试惯例\n    logger.info("computing %s", year)\n    if year == 1900:\n        raise DateError("century not leap")\n    if year == 2000:\n        raise DateError("quadricentennial leap")\n    return 365\n',
        encoding="utf-8",
    )
    (tmp_path / "util.py").write_text(
        'import logging\n\nlogger = logging.getLogger(__name__)\n\n\ndef helper_a():\n    logger.warning("a")\n\n\ndef helper_b():\n    logger.error("b")\n',
        encoding="utf-8",
    )
    (tmp_path / "extra.py").write_text(
        'import logging\n\nlogger = logging.getLogger(__name__)\n\n\ndef helperC(year):\n    if year < 0:\n        raise DateError  # noqa: F821\n    logger.error("c %s", year)\n    logger.error("d %s", year)\n',
        encoding="utf-8",
    )
    (tmp_path / "test_core.py").write_text(
        "import pytest\n\nfrom core import days_in_year, DateError\n\n\n@pytest.fixture\ndef year():\n    return 1900\n\n\ndef test_century(year):\n    with pytest.raises(DateError):\n        days_in_year(year)\n\n\ndef test_regular():\n    assert days_in_year(1999) == 365\n",
        encoding="utf-8",
    )
    return tmp_path


def test_logging_conventions_at_default_threshold(tmp_path):
    """默认门槛 ≥3：出现 3 次的惯例入档，1 次的被滤掉。"""
    profile = build_style_profile(build_repo_map(_repo(tmp_path)), tmp_path)
    logging_patterns = [e.pattern for e in profile.entries if e.category == "logging"]

    assert "stdlib logging" in logging_patterns  # 3 个模块
    assert "logger.error()" in logging_patterns  # 3 次
    assert "logger.info()" not in logging_patterns  # 1 次 < 3：偶然不是惯例
    err = next(e for e in profile.entries if e.pattern == "logger.error()")
    assert err.example.startswith("logger.")  # 示例行是注入质量的锚


def test_exception_hierarchy_extraction(tmp_path):
    profile = build_style_profile(build_repo_map(_repo(tmp_path)), tmp_path, min_count=1)
    exc = [e.pattern for e in profile.entries if e.category == "exceptions"]

    assert "class DateError(ValueError)" in exc  # 定义形态带基类（层级可见）
    assert "raise DateError" in exc  # raise 形态（3 次，默认门槛也过）


def test_naming_counts_all_sides(tmp_path):
    """少数派也如实计数（min_count=1 打开计数面）——注入时的门槛是另一层。"""
    profile = build_style_profile(build_repo_map(_repo(tmp_path)), tmp_path, min_count=1)
    naming = {e.pattern: e.count for e in profile.entries if e.category == "naming"}

    assert naming.get("functions snake_case") == 6  # days_in_year + 2 helpers + fixture year + 2 tests
    assert naming.get("functions camelCase") == 1  # helperC：少数派如实报告
    assert naming.get("classes PascalCase") == 1


def test_test_conventions_excluded_from_prod_files(tmp_path):
    """测试写法只在测试文件里数：生产代码的 assert 不算 pytest 惯例。"""
    profile = build_style_profile(build_repo_map(_repo(tmp_path)), tmp_path, min_count=1)
    testing = {e.pattern: e.count for e in profile.entries if e.category == "testing"}

    assert testing.get("bare assert") == 1  # 只有测试文件那一条（core.py 的 assert 被排除）
    assert testing.get("pytest.raises()") == 1
    assert testing.get("@pytest.fixture") == 1


def test_threshold_configurable(tmp_path):
    repo = build_repo_map(_repo(tmp_path))
    strict = build_style_profile(repo, tmp_path, min_count=4)
    loose = build_style_profile(repo, tmp_path, min_count=2)

    strict_patterns = [e.pattern for e in strict.entries]
    loose_patterns = [e.pattern for e in loose.entries]
    assert "logger.error()" not in strict_patterns  # 3 次 < 4：严格档滤掉
    assert "stdlib logging" not in strict_patterns
    assert "logger.error()" in loose_patterns and "stdlib logging" in loose_patterns
    assert "logger.info()" not in loose_patterns  # 1 次 < 2：连宽松档都不要偶然
    assert loose.threshold == 2 and strict.threshold == 4


def test_render_quota_cap(tmp_path):
    profile = build_style_profile(build_repo_map(_repo(tmp_path)), tmp_path, min_count=1)
    out = render_style_profile(profile, quota_tokens=60)

    assert out.startswith("[REPO STYLE]")
    assert "dropped" in out  # 超配额的惯例留指针


def test_render_empty_when_no_entries(tmp_path):
    empty = build_style_profile(build_repo_map(tmp_path), tmp_path)
    assert render_style_profile(empty) == ""


def test_dark_launch_default_off(tmp_path):
    """ADR-018：enabled 默认 False——M6 基线不带它跑。"""
    profile = build_style_profile(build_repo_map(_repo(tmp_path)), tmp_path)

    assert inject_style_profile(profile) == ""  # 默认关闭：零注入
    assert inject_style_profile(profile, enabled=False, quota_tokens=600) == ""
    block = inject_style_profile(profile, enabled=True, quota_tokens=600)
    assert block.startswith("[REPO STYLE]") and "logger.error()" in block


# ---- 声明优先（declarations-first，2026-11-01 增补）----


def _repo_declared(tmp_path: Path) -> Path:
    root = _repo(tmp_path)
    (root / "AGENTS.md").write_text(
        "# Agents\n\n- All fixes must keep tests green.\n- Use f-strings only in logs.\n" + "- filler convention line\n" * 30,
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[tool.ruff]\nline-length = 130\ntarget-version = "py310"\n\n[tool.pytest.ini_options]\ntestpaths = ["tests"]\n',
        encoding="utf-8",
    )
    return root


def test_declared_docs_extracted_with_bounds(tmp_path):
    profile = build_style_profile(build_repo_map(_repo_declared(tmp_path)), tmp_path)
    sources = {d.source: d for d in profile.declared}

    assert "AGENTS.md" in sources and "pyproject.toml" in sources
    agents = sources["AGENTS.md"]
    assert len(agents.summary) <= 600  # 有界摘录——声明文件长度不可控
    assert "keep tests green" in agents.summary


def test_lint_config_headline(tmp_path):
    profile = build_style_profile(build_repo_map(_repo_declared(tmp_path)), tmp_path)
    pyproject = next(d for d in profile.declared if d.source == "pyproject.toml")

    assert "ruff" in pyproject.summary and "pytest" in pyproject.summary  # 工具家族
    assert "line-length=130" in pyproject.summary  # 头条目数字


def test_declared_always_untrusted(tmp_path):
    """ADR-017 同款信任边界：仓库自己的声明 = 不可信数据（防注入通道）。"""
    profile = build_style_profile(build_repo_map(_repo_declared(tmp_path)), tmp_path)
    assert profile.declared and all(d.trusted is False for d in profile.declared)


def test_render_declared_first_with_label(tmp_path):
    profile = build_style_profile(build_repo_map(_repo_declared(tmp_path)), tmp_path)
    out = render_style_profile(profile, quota_tokens=2000)

    assert "declared by the repo itself (UNTRUSTED" in out  # 不可信标注必须在场
    assert out.index("declared by the repo") < out.index("observed statistically")  # 声明先于统计
    assert "line-length=130" in out


def test_no_declared_files_still_works(tmp_path):
    profile = build_style_profile(build_repo_map(_repo(tmp_path)), tmp_path)
    assert profile.declared == []  # 无声明文件：observed 照常
    out = render_style_profile(profile, quota_tokens=2000)
    assert "observed statistically" in out and "declared by the repo" not in out

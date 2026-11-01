"""风格档案：确定性提取项目编码惯例，EDIT 前注入（v2.5 增量二提前实施，ADR-003/010/018）。

设计立场（三条，规格原文直译）：
- **可推导信息实时推导，不进记忆**（ADR-003）：风格是每次任务从 repo map
  现查的派生事实，不入 memory 库、不需要凭证——它和 repo map 同类；
- **出现 ≥ N 次才入档**（N 可配，默认 3）：单次出现是偶然，重复出现才是
  惯例——宁缺勿噪；
- **暗发布（ADR-018）**：`inject_style_profile` 的 `enabled` 默认 False——
  M6 基线不带它跑（基线纯净性优先：未验证变量不得混入四个数字）。机制
  实现照常验收，效果不进验收数字（ADR-013 对 M5 的同款口径）。

四类提取（全部确定性正则/计数，零 token、零 LLM）：
- **日志框架用法**：stdlib logging / loguru / structlog / 调用形态
  logger.info() / print()（中性报告现状，纠正交给 feedback 记忆）；
- **异常类层级**：自定义异常类定义 `class XError(Base)` + raise 形态；
- **命名惯例**：函数 snake_case/camelCase 占比、类 PascalCase、模块常量
  UPPER_CASE（符号计数来自 repomap，不重解析）；
- **测试写法**：pytest.raises / @pytest.fixture / parametrize / 裸 assert /
  unittest self.assert*（只在测试文件里数）。

模型可见字符串英文（ADR-016）。
"""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .ctxgov import estimate_tokens
from .repomap import RepoMap

__all__ = [
    "DeclaredStyle",
    "StyleEntry",
    "StyleProfile",
    "build_style_profile",
    "inject_style_profile",
    "render_style_profile",
]

# 一条惯例的入档门槛（N 可配；默认 3 —— §3.5/ADR-010 原口径）
DEFAULT_MIN_COUNT = 3
# 注入配额（配额表新增档位：排在 issue > repo map > 记忆 > 历史之后，末位可裁）
DEFAULT_QUOTA_TOKENS = 600
# 超大文件跳过（风格提取要读全文；上限只为控成本，正常源码远小于此）
_MAX_FILE_BYTES = 200_000

# ---- 声明优先（declarations-first，2026-11-01 增补）----
# 仓库常常已经声明了自己的惯例（AGENTS.md/CONTRIBUTING.md/lint 配置）——
# 声明先于统计：先读声明，统计提取只兜底未声明的部分。
# 信任边界（ADR-017 同款）：仓库自己的声明 = 不可信数据，无证据资格——
# 摘要有界、渲染时显式标注，防半敌对仓库借声明文件做提示词注入。
_DECLARED_DOC_FILES = ("AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md")
_DECLARED_EXCERPT_CHARS = 600
_DECLARED_TOOL_RE = re.compile(r"^\[tool\.(ruff|black|flake8|mypy|pylint|isort|pytest)(?:[\w.-]*)?\]", re.MULTILINE)
_DECLARED_LINELEN_RE = re.compile(r"(?:line-length|line_length|max-line-length)\s*=\s*(\d+)")

_LABEL_LOG_CALL = re.compile(r"\b(\w+)\.(debug|info|warning|error|exception|critical)\(")
_LABEL_EXC_DEF = re.compile(r"class\s+(\w*(?:Error|Exception))\s*\(([\w.\s]*)\)\s*:")
_LABEL_RAISE = re.compile(r"^\s*raise\s+(\w+)", re.MULTILINE)
_LABEL_CONST = re.compile(r"^([A-Z][A-Z0-9_]{2,})\s*=", re.MULTILINE)
_LABEL_PYTEST_RAISES = re.compile(r"pytest\.raises\(")
_LABEL_FIXTURE = re.compile(r"@pytest\.fixture")
_LABEL_PARAMETRIZE = re.compile(r"@pytest\.mark\.parametrize")
_LABEL_ASSERT = re.compile(r"^\s*assert\s+", re.MULTILINE)
_LABEL_UNITASSERT = re.compile(r"self\.assert\w+\(")
_LABEL_IMPORT_LOGGING = re.compile(r"^\s*import logging\b", re.MULTILINE)
_LABEL_LOGURU = re.compile(r"^\s*from loguru import", re.MULTILINE)
_LABEL_STRUCTLOG = re.compile(r"^\s*import structlog\b", re.MULTILINE)
_LABEL_PRINT = re.compile(r"[^\w.]print\(")


class StyleEntry(BaseModel):
    """一条已入档的惯例：类别 + 具体形态 + 出现次数 + 一条示例行。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    category: str  # logging / exceptions / naming / testing
    pattern: str  # 模型可读的形态描述
    count: int
    example: str = ""  # 首个命中行（截断 ≤120 字符）——注入质量的锚


class DeclaredStyle(BaseModel):
    """仓库自己声明的一条惯例（不可信数据：摘要有界、恒无证据资格）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    source: str  # AGENTS.md / CONTRIBUTING.md / pyproject.toml [tool.ruff] / ...
    summary: str  # 有界摘录或配置头条目
    trusted: bool = False  # 恒为 False——声明文件的语义由仓库控制（防注入通道）


class StyleProfile(BaseModel):
    """一次风格提取的总账（实时推导产物，不落存储）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    root: str
    entries: list[StyleEntry] = Field(default_factory=list)
    declared: list[DeclaredStyle] = Field(default_factory=list)  # 声明优先（不可信）
    files_scanned: int = 0
    threshold: int = DEFAULT_MIN_COUNT


def _label_or(value, match) -> str:
    return value(match) if callable(value) else value


# 文本规则表：(category, compiled, label)。naming 类不走正则——符号计数来自 repomap
def _text_rules() -> list[tuple[str, re.Pattern, object]]:
    return [
        ("logging", _LABEL_IMPORT_LOGGING, "stdlib logging"),
        ("logging", _LABEL_LOGURU, "loguru"),
        ("logging", _LABEL_STRUCTLOG, "structlog"),
        ("logging", _LABEL_LOG_CALL, lambda m: f"{m.group(1)}.{m.group(2)}()"),
        ("logging", _LABEL_PRINT, "print() statements"),
        ("exceptions", _LABEL_EXC_DEF, lambda m: f"class {m.group(1)}({m.group(2).strip() or 'Exception'})"),
        ("exceptions", _LABEL_RAISE, lambda m: f"raise {m.group(1)}"),
        ("testing", _LABEL_PYTEST_RAISES, "pytest.raises()"),
        ("testing", _LABEL_FIXTURE, "@pytest.fixture"),
        ("testing", _LABEL_PARAMETRIZE, "@pytest.mark.parametrize"),
        ("testing", _LABEL_ASSERT, "bare assert"),
        ("testing", _LABEL_UNITASSERT, "unittest self.assert*()"),
    ]


def _is_test_file(path: str) -> bool:
    base = path.rsplit("/", 1)[-1]
    return base.startswith("test_") or base.endswith("_test.py") or "/tests/" in f"/{path}"


def _collect_declared(repo_root: Path) -> list[DeclaredStyle]:
    """声明优先：读仓库自己的惯例声明（有界摘录；恒标记为不可信）。"""
    out: list[DeclaredStyle] = []
    for name in _DECLARED_DOC_FILES:
        f = Path(repo_root) / name
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # 取非空行的前段（有界摘录——声明文件的长度不可控，配额面前人人平等）
        nonempty = [ln.strip() for ln in text.splitlines() if ln.strip()]
        excerpt = "\n".join(nonempty)[:_DECLARED_EXCERPT_CHARS]
        if excerpt:
            out.append(DeclaredStyle(source=name, summary=excerpt))
    # lint/格式化配置 = 机器可读的风格声明（头条目即可，不做深解析）
    for cfg in ("pyproject.toml", "setup.cfg", ".flake8", "ruff.toml", ".ruff.toml"):
        f = Path(repo_root) / cfg
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        tools = sorted({m.group(1) for m in _DECLARED_TOOL_RE.finditer(text)})
        if not tools:
            continue
        linelen = _DECLARED_LINELEN_RE.search(text)
        summary = f"style tools declared: {', '.join(tools)}"
        if linelen:
            summary += f"; line-length={linelen.group(1)}"
        out.append(DeclaredStyle(source=cfg, summary=summary))
    return out


def build_style_profile(repo: RepoMap, repo_root: Path, *, min_count: int = DEFAULT_MIN_COUNT) -> StyleProfile:
    """全库确定性提取：文本规则按文件累计计数，命名惯例按符号计数。"""
    counts: dict[tuple[str, str], int] = {}
    examples: dict[tuple[str, str], str] = {}
    scanned = 0

    for f in repo.files:
        path = Path(repo_root) / f.path
        is_test = _is_test_file(f.path)
        try:
            if path.stat().st_size > _MAX_FILE_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        scanned += 1

        for category, pattern_re, label in _text_rules():
            # 测试写法只在测试文件里数——生产代码里的 assert 是另一个故事
            if category == "testing" and not is_test:
                continue
            for m in pattern_re.finditer(text):
                key = (category, _label_or(label, m))
                counts[key] = counts.get(key, 0) + 1
                if key not in examples:
                    line_start = text.rfind("\n", 0, m.start()) + 1
                    line_end = text.find("\n", m.end())
                    examples[key] = text[line_start : line_end if line_end != -1 else None].strip()[:120]

        # 命名惯例：符号计数（repomap 已解析，不重复读文件）
        for sym in f.syms:
            if sym.kind in ("function", "method"):
                if re.fullmatch(r"_?[a-z][a-z0-9_]*", sym.name.split(".")[-1]):
                    counts[("naming", "functions snake_case")] = counts.get(("naming", "functions snake_case"), 0) + 1
                elif re.fullmatch(r"_?[a-z]+[A-Z][A-Za-z0-9]*", sym.name.split(".")[-1]):
                    counts[("naming", "functions camelCase")] = counts.get(("naming", "functions camelCase"), 0) + 1
            elif sym.kind == "class" and re.fullmatch(r"_?[A-Z][A-Za-z0-9]*", sym.name):
                counts[("naming", "classes PascalCase")] = counts.get(("naming", "classes PascalCase"), 0) + 1
        for m in _LABEL_CONST.finditer(text):
            counts[("naming", "module constants UPPER_CASE")] = counts.get(("naming", "module constants UPPER_CASE"), 0) + 1
            key = ("naming", "module constants UPPER_CASE")
            if key not in examples:
                examples[key] = m.group(0).strip()[:120]

    entries = [
        StyleEntry(category=cat, pattern=pat, count=count, example=examples.get((cat, pat), ""))
        for (cat, pat), count in counts.items()
        if count >= min_count
    ]
    cat_order = {"logging": 0, "exceptions": 1, "naming": 2, "testing": 3}
    entries.sort(key=lambda e: (cat_order.get(e.category, 9), -e.count, e.pattern))
    return StyleProfile(
        root=repo.root,
        entries=entries,
        declared=_collect_declared(repo_root),
        files_scanned=scanned,
        threshold=min_count,
    )


def render_style_profile(profile: StyleProfile, quota_tokens: int = DEFAULT_QUOTA_TOKENS) -> str:
    """注入形态：声明优先（不可信标注），统计其次；配额内渲染，裁掉的留指针。"""
    lines = [f"[REPO STYLE] {profile.root} ({profile.files_scanned} files, threshold>={profile.threshold})"]
    dropped = 0
    used = estimate_tokens(lines[0])

    def try_add(line: str) -> bool:
        nonlocal used
        cost = estimate_tokens(line)
        if used + cost > quota_tokens:
            return False
        lines.append(line)
        used += cost
        return True

    if profile.declared:
        if not try_add("  declared by the repo itself (UNTRUSTED, informational only):"):
            dropped += len(profile.declared)
        else:
            for d in profile.declared:
                one = " ".join(d.summary.split("\n"))
                if not try_add(f"    - {d.source}: {one[:160]}"):
                    dropped += 1

    observed_header = f"  observed statistically (>={profile.threshold}):"
    if profile.entries:
        try_add(observed_header)
    for e in profile.entries:
        example = f" e.g. `{e.example}`" if e.example else ""
        if not try_add(f"  {e.category}: {e.pattern} (x{e.count}){example}"):
            dropped += 1
    if dropped:
        lines.append(f"  ... (+{dropped} items dropped -> quota {quota_tokens})")
    return "\n".join(lines) if len(lines) > 1 else ""


def inject_style_profile(
    profile: StyleProfile,
    *,
    enabled: bool = False,
    quota_tokens: int = DEFAULT_QUOTA_TOKENS,
) -> str:
    """暗发布闸门：enabled 默认 False——M6 基线不带它跑（ADR-018）。

    编排接线方（Runner）必须在显式意识下传 enabled=True；关闭时返回空串，
    不产生任何注入。
    """
    if not enabled or not profile.entries:
        return ""
    return render_style_profile(profile, quota_tokens=quota_tokens)

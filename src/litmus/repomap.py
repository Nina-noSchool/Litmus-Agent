"""repo map：tree-sitter 仓库骨架 + 反向 import 闭包，两级加载（T4.2，规格 §3.5/§7.5-T4.2）。

两级加载（Aider 同源思路）：
- **骨架版**（`skeleton`）：目录树 + 每文件符号签名，常驻 PLAN/LOCATE，
  预算对齐注入配额表 PLAN-②（≤ 3k）；小仓的天然结果就是几百 token；
- **详情版**（`detail`）：候选文件的全符号表按需进 LOCATE，预算对齐
  LOCATE-①（≤ 8k，≤ 12 文件），超预算逐文件截断留指针。

**反向 import 闭包**（`impact_closure`）：seed 文件的反向 import 传递闭合 =
改动影响面的第一近似（PLAN 影响面预估 / LOCATE 候选清单的支撑）。
解析边界（MVP 口径，决策记录 M4-T4.2）：模块级 import 图——`from minidate
import is_leap` 连到 minidate/__init__.py，符号级归属（is_leap 定义在 core）
靠 __init__ 的 re-export 边传递闭合；名字级追踪留给 BM25/后续增强。
模糊别名（两个文件同占一个模块名）从图中剔除——宁缺边不可错边。

"只记忆不可推导信息"（hccw ch8）不约束本模块：repo map 是每次任务实时
推导的结构视图，不落任何存储（ADR-003 的同款划分：可推导信息归实时推导）。
排序用 importer 数（PageRank 的零依赖近似——ADR-013：不单列引入依赖）。
模型可见字符串英文（ADR-016）。
"""

from __future__ import annotations

import fnmatch
from pathlib import Path

import tree_sitter_python as _tspy
from pydantic import BaseModel, ConfigDict, Field
from tree_sitter import Language, Parser

__all__ = ["FileMap", "RepoMap", "Sym", "build_repo_map", "detail", "impact_closure", "impact_report", "skeleton"]

_PY_LANG = Language(_tspy.language())
_PARSER = Parser(_PY_LANG)

# Java grammar：可选依赖（pyproject extra "java"，ADR-035）。缺位 = .java
# 文件只在目录树里列出、不进符号图——与既有非 .py 文件的降级形态一致，
# 核心依赖集不因 Java 路径变重
try:
    import tree_sitter_java as _tsjava

    _JAVA_PARSER = Parser(Language(_tsjava.language()))
except ImportError:
    _JAVA_PARSER = None

# 走查时跳过的目录（构建产物/依赖/缓存——不是被修仓库的源码面）
_SKIP_DIRS = {
    ".git", ".hg", ".svn", "__pycache__", ".venv", "venv", "env", "node_modules",
    "build", "dist", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".eggs",
    "*.egg-info", "target", ".gradle", ".idea",
}
# 目录树额外展示的顶层文件（仓库自我描述物，PLAN 定向用）
_TREE_TOP_FILES = (
    "README.md", "README.rst", "pyproject.toml", "setup.py", "setup.cfg",
    "LICENSE", "pytest.ini", "tox.ini", "pom.xml", "build.gradle",
)

_DEF_TYPES = ("function_definition", "class_definition")
# Java 声明节点：容器型（类/接口/枚举）与成员型（方法/构造器）
_JAVA_DEF_TYPES = ("class_declaration", "interface_declaration", "enum_declaration")
_JAVA_METHOD_TYPES = ("method_declaration", "constructor_declaration")
# Java 源根：classname 剥根用（src/ 兜底覆盖非标准布局）
_JAVA_SOURCE_ROOTS = ("src/main/java/", "src/test/java/", "src/it/java/", "src/", "java/")


class Sym(BaseModel):
    """一个符号（顶层函数/类，或类方法）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    kind: str  # function / method / class
    name: str
    line: int  # 1-based 定义行
    end_line: int
    sig: str  # 签名首行（多行参数以 " …" 收尾）


class FileMap(BaseModel):
    """单文件的结构切片。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    path: str  # 仓库相对 POSIX 路径
    loc: int
    imports: list[str] = Field(default_factory=list)  # import 的模块名原文（本地+外部）
    syms: list[Sym] = Field(default_factory=list)
    parse_ok: bool = True  # tree-sitter 有语法错 = 半敌对代码的部分解析，符号尽力而为


class RepoMap(BaseModel):
    """全仓结构视图（实时推导产物，不落存储）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    root: str
    files: list[FileMap] = Field(default_factory=list)
    tree: str = ""


# ---- 构建 ----


def build_repo_map(repo_dir: Path) -> RepoMap:
    """走查 *.py（跳过 _SKIP_DIRS）→ tree-sitter 解析符号与 import → RepoMap。"""
    repo_dir = Path(repo_dir)
    files: list[FileMap] = []
    tree_lines = [repo_dir.name + "/"]
    _walk(repo_dir, repo_dir, [], files, tree_lines, is_top=True)
    files.sort(key=lambda f: f.path)
    return RepoMap(root=repo_dir.name, files=files, tree="\n".join(tree_lines))


def _walk(root: Path, cur: Path, prefix: list[str], files: list[FileMap], tree_lines: list[str], *, is_top: bool) -> None:
    entries = sorted(cur.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
    dirs = [p for p in entries if p.is_dir() and not _skip(p.name)]
    shown = dirs + [p for p in entries if p.is_file() and (p.suffix in (".py", ".java") or (is_top and p.name in _TREE_TOP_FILES))]
    for i, p in enumerate(shown):
        last = i == len(shown) - 1
        branch = "└── " if last else "├── "
        rel = p.relative_to(root)
        if p.is_dir():
            tree_lines.append("    " * len(prefix) + branch + p.name + "/")
            _walk(root, p, [*prefix, p.name], files, tree_lines, is_top=False)
        else:
            tree_lines.append("    " * len(prefix) + branch + p.name)
            if p.suffix == ".py" or (p.suffix == ".java" and _JAVA_PARSER is not None):
                files.append(_map_file(root, rel))
    hidden = sum(1 for p in entries if p.is_dir() and _skip(p.name))
    if hidden:
        tree_lines.append("    " * len(prefix) + f"└── … ({hidden} skipped dirs)")


def _skip(name: str) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in _SKIP_DIRS)


def _map_file(root: Path, rel: Path) -> FileMap:
    if rel.suffix == ".java":
        return _map_java_file(root, rel)
    path = root / rel
    try:
        source = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        source = path.read_text(encoding="utf-8", errors="replace")
    src = source.encode("utf-8")
    tree = _PARSER.parse(src)
    syms: list[Sym] = []
    _collect_syms(tree.root_node, class_name=None, out=syms)
    imports = _collect_imports(tree.root_node)
    return FileMap(
        path=rel.as_posix(),
        loc=len(source.splitlines()),
        imports=imports,
        syms=syms,
        parse_ok=not tree.root_node.has_error,
    )


# ---- Java 文件映射（ADR-035）：tree-sitter-java，与 Python 同一 FileMap 形态 ----


def _map_java_file(root: Path, rel: Path) -> FileMap:
    path = root / rel
    try:
        source = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        source = path.read_text(encoding="utf-8", errors="replace")
    src = source.encode("utf-8")
    tree = _JAVA_PARSER.parse(src)
    syms: list[Sym] = []
    _collect_java_syms(tree.root_node, class_name=None, out=syms)
    return FileMap(
        path=rel.as_posix(),
        loc=len(source.splitlines()),
        imports=_collect_java_imports(tree.root_node),
        syms=syms,
        parse_ok=not tree.root_node.has_error,
    )


def _collect_java_syms(node, class_name: str | None, out: list[Sym]) -> None:
    """类/接口/枚举 + 方法/构造器的两级符号（嵌套类随容器递归）。"""
    for child in node.named_children:
        t = child.type
        if t in _JAVA_METHOD_TYPES:
            _emit_sym(child, class_name, out)
        elif t in _JAVA_DEF_TYPES:
            _emit_sym(child, class_name, out)
            name_node = child.child_by_field_name("name")
            body = child.child_by_field_name("body")
            if name_node is not None and body is not None:
                _collect_java_syms(body, name_node.text.decode(), out)
        else:
            _collect_java_syms(child, class_name, out)


def _collect_java_imports(root) -> list[str]:
    """import 声明的限定名（static 导入剥前缀；通配符原样保留、不解析成边）。"""
    mods: list[str] = []

    def visit(node) -> None:
        for child in node.named_children:
            if child.type == "import_declaration":
                text = child.text.decode().strip()
                text = text[len("import") :].strip().rstrip(";").strip()
                if text.startswith("static "):
                    text = text[len("static ") :].strip()
                if text:
                    mods.append(text)
            visit(child)

    visit(root)
    return mods


def _collect_syms(node, class_name: str | None, out: list[Sym]) -> None:
    for child in node.named_children:
        t = child.type
        if t == "decorated_definition":
            for sub in child.named_children:
                if sub.type in _DEF_TYPES:
                    _emit_sym(sub, class_name, out)
                    if sub.type == "class_definition":
                        _collect_syms(sub.child_by_field_name("body"), sub.child_by_field_name("name").text.decode(), out)
            continue
        if t in _DEF_TYPES:
            _emit_sym(child, class_name, out)
            if t == "class_definition":
                _collect_syms(child.child_by_field_name("body"), child.child_by_field_name("name").text.decode(), out)


def _emit_sym(node, class_name: str | None, out: list[Sym]) -> None:
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    kind = "method" if class_name else ("class" if node.type in ("class_definition", *_JAVA_DEF_TYPES) else "function")
    first = node.text.decode("utf-8", errors="replace").splitlines()[0].strip()
    if first.count("(") > first.count(")"):
        first += " …"
    out.append(
        Sym(
            kind=kind,
            name=(class_name + "." if class_name else "") + name_node.text.decode(),
            line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            sig=first,
        )
    )


def _collect_imports(root) -> list[str]:
    mods: list[str] = []

    def visit(node) -> None:
        for child in node.named_children:
            if child.type == "import_statement":
                for item in child.named_children:
                    if item.type == "dotted_name":
                        mods.append(item.text.decode())
                    elif item.type == "aliased_import":
                        inner = item.child_by_field_name("name")
                        if inner is not None:
                            mods.append(inner.text.decode())
            elif child.type == "import_from_statement":
                module = child.child_by_field_name("module_name")
                if module is not None:
                    mods.append(module.text.decode())
            visit(child)

    visit(root)
    return mods


# ---- import 图与影响面 ----


def _file_aliases(rel_posix: str) -> set[str]:
    """文件路径 → 可能的模块点名（src 布局剥根；__init__ 即包名）。"""
    if rel_posix.endswith(".java"):
        return _java_file_aliases(rel_posix)
    parts = [p for p in rel_posix.split("/") if p]
    if parts and parts[0] == "src":
        parts = parts[1:]
    if not parts:
        return set()
    if parts[-1] == "__init__.py":
        return {".".join(parts[:-1])} if len(parts) > 1 else set()
    stem = parts[-1][: -len(".py")]
    return {".".join(parts[:-1] + [stem])}


def _java_file_aliases(rel_posix: str) -> set[str]:
    """Java 文件路径 → 类限定名（源根剥取：src/main/java 等；public 类与
    文件名一一对应是语言规则，同名多类的稀有形态不在此近似内）。"""
    rel = rel_posix
    for root in _JAVA_SOURCE_ROOTS:
        if rel.startswith(root):
            rel = rel[len(root) :]
            break
    if not rel.endswith(".java"):
        return set()
    return {rel[: -len(".java")].replace("/", ".")}


def _resolve(dotted: str, alias_to_file: dict[str, str]) -> str | None:
    return alias_to_file.get(dotted)


def _import_edges(repo: RepoMap) -> dict[str, set[str]]:
    """file → 它 import 到的本地文件集合（相对 import 按 level 解析；模糊别名剔除）。"""
    alias_count: dict[str, int] = {}
    for f in repo.files:
        for a in _file_aliases(f.path):
            alias_count[a] = alias_count.get(a, 0) + 1
    alias_to_file = {a: f.path for f in repo.files for a in _file_aliases(f.path) if alias_count[a] == 1}

    edges: dict[str, set[str]] = {f.path: set() for f in repo.files}
    for f in repo.files:
        parts = f.path.split("/")
        # 相对 import 的基准包 = 文件所在目录（__init__.py 的包就是它自己的目录）
        pkg = parts[:-1]
        for raw in f.imports:
            level = len(raw) - len(raw.lstrip("."))
            dotted = raw.lstrip(".")
            candidates: list[str] = []
            if level == 0:
                candidates.append(dotted)
            else:
                up = level - 1
                if up > len(pkg):
                    continue  # 越出仓库根的相对 import：不解析
                base = pkg[: len(pkg) - up] if up else pkg
                joined = ".".join([*base, dotted]) if dotted else ".".join(base)
                candidates.append(joined)
            targets = {t for c in candidates if (t := _resolve(c, alias_to_file)) is not None}
            edges[f.path].update(t for t in targets if t != f.path)
    return edges


def impact_closure(repo: RepoMap, seeds: list[str]) -> list[str]:
    """seed 文件的反向 import 传递闭合（含 seed 自身，按路径排序）。"""
    edges = _import_edges(repo)
    importers: dict[str, set[str]] = {}
    for src, dsts in edges.items():
        for d in dsts:
            importers.setdefault(d, set()).add(src)
    seen: set[str] = set(seeds)
    frontier = list(seeds)
    while frontier:
        cur = frontier.pop()
        for upstream in importers.get(cur, ()):
            if upstream not in seen:
                seen.add(upstream)
                frontier.append(upstream)
    return sorted(seen)


def impact_report(repo: RepoMap, seeds: list[str]) -> str:
    """影响面的注入形态：按深度分层（depth1 = 直接 importer）。"""
    edges = _import_edges(repo)
    importers: dict[str, set[str]] = {}
    for src, dsts in edges.items():
        for d in dsts:
            importers.setdefault(d, set()).add(src)
    depth: dict[str, int] = {s: 0 for s in seeds}
    frontier = list(seeds)
    while frontier:
        cur = frontier.pop()
        for upstream in importers.get(cur, ()):
            if upstream not in depth:
                depth[upstream] = depth[cur] + 1
                frontier.append(upstream)
    lines = [f"[IMPACT] seeds: {', '.join(seeds)}"]
    max_depth = max(depth.values(), default=0)
    for d in range(1, max_depth + 1):
        layer = sorted(p for p, dep in depth.items() if dep == d)
        lines.append(f"  depth{d}: {', '.join(layer)}")
    if max_depth == 0:
        lines.append("  (no local importers)")
    return "\n".join(lines)


# ---- 两级加载 ----


def _importer_count(repo: RepoMap) -> dict[str, int]:
    edges = _import_edges(repo)
    count: dict[str, int] = {f.path: 0 for f in repo.files}
    for dsts in edges.values():
        for d in dsts:
            count[d] = count.get(d, 0) + 1
    return count


def skeleton(repo: RepoMap, budget_tokens: int = 3000) -> str:
    """常驻骨架：目录树 + 逐文件符号签名；超预算按 importer 数从低到高丢符号。

    预算对齐注入配额表 PLAN-②（≤ 3k）；丢掉的文件留 "+k summarized" 指针，
    详情用 detail(path) 按需取。
    """
    from .ctxgov import estimate_tokens

    importers = _importer_count(repo)
    file_lines: dict[str, list[str]] = {}
    for f in repo.files:
        head = f"  {f.path} ({f.loc} loc"
        if f.imports:
            head += f", imports: {', '.join(f.imports[:4])}" + (" …" if len(f.imports) > 4 else "")
        head += ")"
        rows = [head]
        rows.extend(f"    {s.kind} {s.name}  {s.sig}  (L{s.line})" for s in f.syms)
        file_lines[f.path] = rows

    order = sorted(file_lines, key=lambda p: (importers.get(p, 0), -_loc_of(repo, p)))
    kept: list[str] = []
    dropped: list[str] = []
    kept_text = [repo.tree]

    def total() -> int:
        return estimate_tokens("\n".join([*kept_text, *kept]))

    for path in order:
        candidate = [*kept, *file_lines[path]]
        probe = "\n".join([*kept_text, *candidate])
        if estimate_tokens(probe) <= budget_tokens:
            kept = candidate
        else:
            dropped.append(path)
    if dropped:
        kept.append(f"  + {len(dropped)} files summarized out -> use detail(path): {', '.join(dropped[:5])}" + (" …" if len(dropped) > 5 else ""))
    return "\n".join([*kept_text, *kept])


def _loc_of(repo: RepoMap, path: str) -> int:
    for f in repo.files:
        if f.path == path:
            return f.loc
    return 0


def detail(repo: RepoMap, paths: list[str], budget_tokens: int = 8000) -> str:
    """候选文件详情版：全符号表 + import 全文；超预算逐文件截断留指针。

    预算对齐注入配额表 LOCATE-①（≤ 8k）；LOCATE 候选 ≤ 12 文件由配额表裁剪
    规则保证，本函数只管预算内能装多少。
    """
    from .ctxgov import estimate_tokens

    lines: list[str] = ["[REPO DETAIL]"]
    for path in paths:
        f = next((x for x in repo.files if x.path == path), None)
        if f is None:
            lines.append(f"  {path} (not in repo map)")
            continue
        head = f"  {f.path} ({f.loc} loc, parse {'ok' if f.parse_ok else 'PARTIAL'})"
        if f.imports:
            head += f" imports: {', '.join(f.imports)}"
        block = [head]
        block.extend(f"    {s.kind} {s.name}  {s.sig}  (L{s.line}-{s.end_line})" for s in f.syms)
        probe = "\n".join([*lines, *block])
        if estimate_tokens(probe) > budget_tokens:
            room = budget_tokens - estimate_tokens("\n".join(lines))
            take: list[str] = []
            for row in block:
                if estimate_tokens("\n".join([*lines, *take, row])) > room:
                    break
                take.append(row)
            lines.extend(take)
            lines.append(f"    … ({len(block) - len(take)} rows truncated -> budget {budget_tokens})")
            break
        lines.extend(block)
    return "\n".join(lines)

"""A2 离线复验：src 布局基底的 conftest 注入正确性审计。

纯只读：用 `git show HEAD:tests/conftest.py` 取 reset --hard 后的干净版本，
不写任何基底文件、不连 VM、不调模型、不改账本。

每个基底检查：
- 注入行早于该包任何导入形式（import pkg / from pkg.x import ...）
- 输出 compile() 可过、sys.path.insert 全文件仅一份
- 幂等：第二次调用返回「保留」且文本逐字不变
- 与旧内联逻辑对比：旧逻辑是否把注入错误地追加到文件末尾

注意：这是**注入位置审计**，不等于容器内的 F2P 复验（后者要 VM 跑 pytest）。

用法：.venv\\Scripts\\python.exe -X utf8 evals/t62_conftest_audit.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from litmus.governed_runner import _CONFTEST_INJECT, _is_pkg_import, _src_package, inject_src_path


def _load_tasks():
    sys.path.insert(0, str(Path(__file__).parent))
    import t62_eval

    return t62_eval.TASKS


def _conftest(fixture: Path) -> tuple[str, str]:
    """返回 (文本, 来源)：优先 git HEAD（= reset 后状态），否则工作区 untracked 版本。

    采集期写入的 conftest 有些并未纳入 git（git ls-files 为空），此时 HEAD:
    取不到，必须用工作区版本，否则会误判为缺失。
    """
    r = subprocess.run(
        ["git", "-C", str(fixture), "show", "HEAD:tests/conftest.py"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout, "HEAD"
    cpath = fixture / "tests" / "conftest.py"
    if cpath.exists():
        return cpath.read_text(encoding="utf-8", errors="replace"), "worktree/untracked"
    return "", "missing"


def _legacy_inject(cur: str, pkg: str) -> tuple[str, bool]:
    """复刻旧内联逻辑；返回 (结果文本, 是否落入末尾追加兜底)。"""
    out_lines: list[str] = []
    done = False
    marker = f"import {pkg}"
    for x in cur.splitlines(keepends=True):
        if (not done) and x.startswith(marker):
            out_lines.append(_CONFTEST_INJECT)
            done = True
        out_lines.append(x)
    if not done:
        out_lines.append("\n" + _CONFTEST_INJECT)
    return "".join(out_lines), not done


def _first(lines: list[str], needle: str) -> int | None:
    return next((i for i, line in enumerate(lines) if needle in line), None)


def _package_lines(lines: list[str], pkg: str) -> list[int]:
    return [i for i, line in enumerate(lines) if _is_pkg_import(line, pkg)]


def main() -> int:
    tasks = _load_tasks()
    failures: list[str] = []
    skipped: list[str] = []
    legacy_misplaced = 0
    checked = 0

    print(f"{'task_id':<18} {'pkg':<14} {'action':<14} {'legacy':<16} {'source':<18} verdict")
    print("-" * 100)

    for tid, fixture, _image in tasks:
        if not (fixture / "src").is_dir():
            skipped.append(tid)
            continue
        cur, source = _conftest(fixture)
        if source == "missing":
            failures.append(f"{tid}: conftest.py not found in HEAD or worktree")
            continue
        pkg = _src_package(fixture / "src")
        new, action = inject_src_path(cur, pkg)
        lines = new.splitlines()
        twice, again = inject_src_path(new, pkg)

        inj = _first(lines, "sys.path.insert")
        pkg_lines = _package_lines(lines, pkg)
        checks = {
            "inject-before-import": inj is not None and (not pkg_lines or inj < min(pkg_lines)),
            "single": new.count("sys.path.insert") == 1,
            "idempotent": again == "保留" and twice == new,
            "compile": True,
        }
        try:
            compile(new, "conftest.py", "exec")
        except SyntaxError:
            checks["compile"] = False

        if source == "HEAD":
            legacy_text, appended = _legacy_inject(cur, pkg)
            legacy_inj = _first(legacy_text.splitlines(), "sys.path.insert")
            legacy_pkg = _package_lines(legacy_text.splitlines(), pkg)
            bad = appended or (
                legacy_inj is not None and bool(legacy_pkg) and legacy_inj > min(legacy_pkg)
            )
            legacy_misplaced += int(bad)
            legacy = "末尾追加" if bad else "正确"
        else:
            # untracked conftest 已含注入，旧代码走「保留」分支，不进插入逻辑
            legacy = "n/a(保留分支)"

        checked += 1
        failed = [k for k, v in checks.items() if not v]
        if failed:
            failures.append(f"{tid}: {', '.join(failed)}")
        verdict = "PASS" if not failed else "FAIL " + ",".join(failed)
        print(
            f"{tid:<18} {pkg:<14} {action:<14} {legacy:<16} "
            f"{source:<18} {verdict}"
        )

    print()
    print(
        f"checked={checked} skipped_no_src={len(skipped)} "
        f"legacy_misplaced={legacy_misplaced} failures={len(failures)}"
    )
    if skipped:
        print("skip (no src layout, 注入分支不执行): " + ", ".join(skipped))
    if failures:
        for f in failures:
            print("  FAIL " + f)
        return 1
    print("ALL PASS — 新逻辑对全部 src 布局基底：注入位置正确 / 可编译 / 幂等 / 单份注入")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

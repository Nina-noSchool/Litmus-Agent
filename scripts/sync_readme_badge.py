"""Recompute the README line-count badge from the real source tree.

Keeps tests/test_core.py::test_readme_line_counts_are_current green without
anyone hand-editing numbers: run this after any change to src/litmus/.

Usage:
    uv run python scripts/sync_readme_badge.py
"""
import re
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "litmus"
README = ROOT / "README.md"


def net_lines(path: Path) -> int:
    """Non-empty lines that are not pure # comments (upstream's definition)."""
    return sum(
        1
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    )


engine_files = [PKG / n for n in ("agent.py", "llm.py", "context.py", "session.py")]
engine_files += sorted((PKG / "tools").glob("*.py"))
package_files = sorted(PKG.rglob("*.py"))

engine = sum(net_lines(f) for f in engine_files)
physical = sum(len(f.read_text(encoding="utf-8").splitlines()) for f in package_files)
package_net = sum(net_lines(f) for f in package_files)

badge = f"**engine-{engine}_LoC** · {len(package_files)} files · {physical:,} physical lines · {package_net:,} net"

text = README.read_text(encoding="utf-8")
new_text, count = re.subn(r"(?m)^\*\*engine-\d+_LoC\*\*.*$", badge, text)
if count == 0:
    print("ERROR: badge line not found in README.md (expected a line starting with '**engine-')")
    sys.exit(1)

if new_text == text:
    print(f"unchanged: {badge}")
else:
    README.write_text(new_text, encoding="utf-8", newline="\n")
    print(f"updated: {badge}")

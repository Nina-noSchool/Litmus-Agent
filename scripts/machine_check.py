"""Machine-tier QA v2: regex-based symbol extraction, robust comparison."""
import ast
import re
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(r"D:\computer\pycharm_house\Litmus-Agent")
pkg = ROOT / "src" / "litmus"
doc = (ROOT / "SOURCE_MASTERY.md").read_text(encoding="utf-8")
block = doc.split("<!-- MACHINE_INVENTORY_START")[1].split("MACHINE_INVENTORY_END")[0]

actual = {}
for p in sorted(pkg.rglob("*.py")):
    rel = p.relative_to(pkg).as_posix()
    tree = ast.parse(p.read_text(encoding="utf-8"))
    names = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
    actual[rel] = names

doc_syms = {}
for line in block.splitlines():
    m = re.match(r"\*\*`([^`]+)`\s*\((\d+)\)\*\*\s*:?\s*(.*)", line.strip())
    if not m:
        continue
    rel, rest = m.group(1), m.group(3).strip()
    if rest in ("—", ""):
        doc_syms[rel] = []
        continue
    names = [mm.group(1) for mm in re.finditer(r"\b(?:def|class)\s+(\w+)", rest)]
    doc_syms[rel] = names

errors = []
for rel in sorted(set(actual) | set(doc_syms)):
    if rel not in actual:
        errors.append(f"doc lists non-existent file: {rel}")
        continue
    if rel not in doc_syms:
        errors.append(f"missing file in doc: {rel}")
        continue
    if actual[rel] != doc_syms[rel]:
        errors.append(f"{rel}: doc={doc_syms[rel]} actual={actual[rel]}")

print(f"actual: {sum(len(v) for v in actual.values())} symbols / {len(actual)} files")
print(f"doc:    {sum(len(v) for v in doc_syms.values())} symbols / {len(doc_syms)} files")
if errors:
    print("MISMATCH:")
    for e in errors:
        print(" -", e)
    sys.exit(1)
print("MACHINE-TIER: ZERO MISSING — PASS")

"""src 布局 conftest 注入的插入点契约——全离线（纯文本变换，无 VM）。

首轮实证的漏点（click-001）：注入块只认行首 `import pkg`，而该仓库 conftest
是 `from pkg.testing import ...` → 注入被追加到文件末尾，site-packages 的同名
发行版先导入并被缓存，src 目录再也拿不到句柄，F2P 修复对验证不可见。这里的
断言全部钉在「注入行必须早于该包的任何导入形式」上，另含幂等与 __future__ 边界。
"""

import pytest

from litmus.governed_runner import inject_src_path

CONFTEST = "import pytest\n\nfrom click.testing import CliRunner\n"


def _index_of(text: str, needle: str) -> int:
    return next(i for i, line in enumerate(text.splitlines()) if needle in line)


def test_inject_precedes_from_import():
    new, action = inject_src_path(CONFTEST, "click")
    assert action == "包导入前插入"
    assert _index_of(new, "sys.path.insert") < _index_of(new, "from click.testing")


def test_inject_precedes_plain_import():
    new, action = inject_src_path("import os\n\nimport click\n", "click")
    assert action == "包导入前插入"
    assert _index_of(new, "sys.path.insert") < _index_of(new, "import click")


def test_inject_no_package_import_goes_to_head():
    new, action = inject_src_path("import pytest\n", "click")
    assert action == "文件头插入"
    assert _index_of(new, "sys.path.insert") < _index_of(new, "import pytest")


def test_inject_keeps_future_first():
    new, action = inject_src_path("from __future__ import annotations\n\nimport click\n", "click")
    assert action == "包导入前插入"
    assert new.splitlines()[0] == "from __future__ import annotations"
    assert _index_of(new, "sys.path.insert") < _index_of(new, "import click")


def test_inject_without_imports_respects_future():
    new, action = inject_src_path("from __future__ import annotations\n\nX = 1\n", "click")
    assert action == "文件头插入"
    assert new.splitlines()[0] == "from __future__ import annotations"


def test_inject_similar_prefix_package_not_matched():
    new, action = inject_src_path("import clickhouse\n", "click")
    assert action == "文件头插入"
    assert _index_of(new, "sys.path.insert") < _index_of(new, "import clickhouse")


def test_inject_is_idempotent_when_already_first():
    once, _ = inject_src_path(CONFTEST, "click")
    twice, action = inject_src_path(once, "click")
    assert action == "保留"
    assert twice == once


def test_inject_moves_misplaced_block():
    misplaced = "import pytest\n\nfrom click.testing import CliRunner\nimport sys\nfrom pathlib import Path\n\nsys.path.insert(0, 'src')\n"
    new, action = inject_src_path(misplaced, "click")
    assert action == "前移"
    assert new.count("sys.path.insert") == 1
    assert _index_of(new, "sys.path.insert") < _index_of(new, "from click.testing")
    assert inject_src_path(new, "click")[1] == "保留"


@pytest.mark.parametrize("pkg", ["click", "dateutil", "packaging"])
def test_inject_parseable_and_ordered(pkg):
    text = f'"""doc"""\n\nimport pytest\n\nfrom {pkg}.x import y\n'
    new, _ = inject_src_path(text, pkg)
    compile(new, "conftest.py", "exec")
    assert _index_of(new, "sys.path.insert") < _index_of(new, f"from {pkg}.x import y")


def test_indented_import_is_not_an_insertion_anchor():
    """回归：函数体内的缩进导入不能当锚点，否则顶格注入块插进缩进块 → 语法错。

    dateutil-base 的 conftest 在 @pytest.fixture 函数体内有 `from dateutil import tz`；
    顶层没有该包导入，此时应走「文件头插入」，注入块早于任何行且可编译。
    """
    text = (
        "import pytest\n"
        "\n"
        "@pytest.fixture\n"
        "def block():\n"
        "    from dateutil import tz\n"
        "    return tz\n"
    )
    new, action = inject_src_path(text, "dateutil")
    assert action == "文件头插入"
    compile(new, "conftest.py", "exec")
    assert _index_of(new, "sys.path.insert") < _index_of(new, "from dateutil import tz")

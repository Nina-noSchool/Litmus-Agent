"""mutation（变异抽检 VM 执行器）的契约测试——全离线，VM 跑测打桩。"""

import tempfile
from pathlib import Path

import pytest

import litmus.mutation as mut
from litmus.sandbox import TestRunResult


@pytest.fixture(autouse=True)
def vm_put(monkeypatch):
    """所有用例都不碰执行后端：put_dir 打桩并记录推了什么。

    变异体必须真的送到远端工作区——只在本地拷一份再调跑测，远端挂的是空
    目录，pytest 报 "no tests ran"，会被记成 harness 故障，闸门永远不降级
    （2026-12-10 踩过的真洞）。这个 fixture 让"推了没有、推的是什么"可断言。
    """
    records: list[dict] = []

    def fake_put(local: Path, task_id: str) -> str:
        files = {
            p.relative_to(local).as_posix(): p.read_text(encoding="utf-8")
            for p in Path(local).rglob("*.py")
        }
        records.append({"task_id": task_id, "files": files})
        return "ws"

    monkeypatch.setattr(mut, "put_dir", fake_put)
    return records


def test_runner_pushes_mutated_copy_to_vm(tmp_path, monkeypatch, vm_put):
    """变异后的源码必须真的推进 VM 工作区，且任务号带固定后缀。"""
    work = tmp_path / "staging"
    (work / "src").mkdir(parents=True)
    (work / "src" / "core.py").write_text("if a > 0:\n    return 1\n", encoding="utf-8")

    monkeypatch.setattr(
        mut,
        "run_pytest_hardened",
        lambda *a, **k: TestRunResult(tests=[], exit_code=0, artifact="fake"),
    )
    runner = mut.make_mutation_runner("t-005", "img:1", work)
    assert runner({"src/core.py": "if a >= 0:\n    return 1\n"}) is True

    assert len(vm_put) == 1
    assert vm_put[0]["task_id"] == "t-005-mutation"
    # 推上去的是变异后的版本，不是原件
    assert vm_put[0]["files"]["src/core.py"] == "if a >= 0:\n    return 1\n"


def test_runner_reports_error_when_push_fails(tmp_path, monkeypatch, vm_put):
    """推送失败 ≠ 变异被杀死——如实留账，不调跑测，不制造假结论。"""
    work = tmp_path / "staging"
    work.mkdir()
    (work / "core.py").write_text("x = 1\n", encoding="utf-8")

    def boom(local, task_id):
        raise RuntimeError("scp failed: no route to host")

    monkeypatch.setattr(mut, "put_dir", boom)
    called = []
    monkeypatch.setattr(mut, "run_pytest_hardened", lambda *a, **k: called.append(1))
    events = []
    runner = mut.make_mutation_runner("t-006", "img:1", work, on_event=events.append)
    assert runner({"core.py": "x = 2\n"}) is False
    assert not called  # 没推上去就不该跑测
    assert events[-1]["action"] == "mutation-error"
    assert "put_dir failed" in events[-1]["reason"]


def test_runner_applies_mutant_to_isolated_copy_and_reports_survival(tmp_path, monkeypatch):
    """变异只写副本；全绿 = 存活（测试没抓住行为变化）。"""
    work = tmp_path / "staging"
    (work / "src").mkdir(parents=True)
    (work / "src" / "core.py").write_text("if a > 0:\n    return 1\n", encoding="utf-8")
    (work / "README").write_text("keep", encoding="utf-8")

    seen = {}

    def fake_run(task_id, image, targets="tests", timeout=600):
        seen["id"] = task_id
        return TestRunResult(tests=[], exit_code=0, artifact="fake")

    monkeypatch.setattr(mut, "run_pytest_hardened", fake_run)
    events = []
    runner = mut.make_mutation_runner("t-001", "img:1", work, on_event=events.append)

    survived = runner({"src/core.py": "if a >= 0:\n    return 1\n"})

    assert survived is True
    assert seen["id"] == "t-001-mutation"
    assert (work / "src" / "core.py").read_text(encoding="utf-8") == "if a > 0:\n    return 1\n"  # 原件未变
    assert events[-1]["outcome"] == "survived"

    # 临时目录已清理
    assert not list(Path(tempfile.gettempdir()).glob("litmus-mutation-*"))


def test_runner_reports_killed_on_test_failure(tmp_path, monkeypatch):
    """测试红 = 变异被杀死。"""
    work = tmp_path / "staging"
    work.mkdir()
    (work / "core.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(
        mut,
        "run_pytest_hardened",
        lambda *a, **k: TestRunResult(tests=[], exit_code=1, artifact="fake"),
    )
    runner = mut.make_mutation_runner("t-002", "img:1", work)
    assert runner({"core.py": "x = 2\n"}) is False


def test_runner_treats_harness_error_as_not_survived(tmp_path, monkeypatch):
    """跑测环境坏了 ≠ 变异存活——如实留账，不制造假通过。"""
    work = tmp_path / "staging"
    work.mkdir()
    (work / "core.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(
        mut,
        "run_pytest_hardened",
        lambda *a, **k: TestRunResult(tests=[], exit_code=None, artifact="fake", harness_error="docker missing"),
    )
    events = []
    runner = mut.make_mutation_runner("t-003", "img:1", work, on_event=events.append)
    assert runner({"core.py": "x = 2\n"}) is False
    assert events[-1]["action"] == "mutation-error"


def test_runner_rejects_unsafe_path(tmp_path, monkeypatch):
    """路径穿越进不来——变异不写工作区之外。"""
    work = tmp_path / "staging"
    work.mkdir()
    called = []
    monkeypatch.setattr(mut, "run_pytest_hardened", lambda *a, **k: called.append(1))
    events = []
    runner = mut.make_mutation_runner("t-004", "img:1", work, on_event=events.append)
    assert runner({"../escape.py": "x = 1\n"}) is False
    assert not called
    assert events[-1]["reason"] == "unsafe path"



def test_eval_drivers_wire_mutation_runner():
    """评测驱动必须传 mutation_runner——否则闸门装了端到端仍不跑。

    回归风险：GovernedRunner 侧接线完成，但两个评测脚本仍用旧构造调用，
    端到端跑出来还是"没闸门"的 pass。源码级锁住这个接线。
    """
    evals = Path(__file__).resolve().parents[1] / "evals"
    for name in ("rerun-governed-2026-12-09.py", "repeat-verify-2026-12-09.py"):
        src = (evals / name).read_text(encoding="utf-8")
        # 接线形态：构造期传参 mutation_runner=make_mutation_runner(...)
        # 或构造后回填 gr.mutation_runner = make_mutation_runner(...)——都要真的指向工厂
        assert (
            "mutation_runner=make_mutation_runner(" in src
            or "mutation_runner = make_mutation_runner(" in src
        ), name


def test_copytree_skips_windows_reserved_names(tmp_path):
    """回归（2026-12-12 实测）：agent 在 bash/WSL 侧建的 `nul` 文件是合法
    文件（stderr 重定向进去），但 host Windows 的 copytree 复制它会抛
    WinError 87——两个任务的变异闸门因此 error 而非 pass/fail。

    现场证据：nul 内容 = "/usr/bin/bash: line 1: cd: too many arguments"。
    保留名（含带扩展名的 NUL.txt）必须跳过，正常源码必须保留。
    注意 Windows 上 Path("nul").exists() 恒为 True（打开的是设备），
    所以用 os.listdir 判断，不用 exists()。
    """
    import os
    import shutil as sh

    root = tmp_path / "work"
    root.mkdir()
    (root / "nul").write_text(
        "/usr/bin/bash: line 1: cd: too many arguments\n", encoding="utf-8"
    )
    (root / "NUL.txt").write_text("junk", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")

    dst = tmp_path / "out"
    sh.copytree(root, dst, ignore=mut._copy_ignore)  # 修复前这行抛 WinError 87

    assert sorted(os.listdir(dst)) == ["src"]
    assert (dst / "src" / "a.py").read_text(encoding="utf-8") == "x = 1\n"


def test_windows_reserved_name_set_is_complete():
    """保留名集合覆盖 con/prn/aux/nul + com1-9 + lpt1-9（22 个）。"""
    expected = {"con", "prn", "aux", "nul"} | {
        f"com{i}" for i in range(1, 10)
    } | {f"lpt{i}" for i in range(1, 10)}
    assert mut._WINDOWS_RESERVED_STEMS == expected

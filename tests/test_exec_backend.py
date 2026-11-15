"""ADR-025 执行后端开关的契约测试——全离线（不要求 WSL/VM 存在）。

三组：① 后端枚举与 argv/stdin 纪律（脚本只走 stdin，永不出现在 argv）；
② wsl bootstrap 失败 → harness_error 映射（执行面故障不冒充测试结果）；
③ put_dir / _write_remote / _put_file 的后端分支契约（消毒路径 + 内容可回读）。
FakeVM（test_governed_runner）换的是更高层的四个函数；本文件换的是
subprocess.run 本身——同一接缝的更底层形态。
"""

import io
import subprocess
import tarfile

import pytest

import litmus.sandbox as sb
from litmus.sandbox import put_dir, workspace_dir


def _fake_run(calls, code=0, stdout="", stderr=""):
    def fake(argv, **kw):
        calls.append({"argv": argv, "input": kw.get("input")})
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    return fake


# ---- ① 后端枚举与 argv/stdin 纪律 ----


def test_default_backend_ssh():
    assert sb.EXEC_BACKEND == "ssh"


def test_backend_enum_enforced(monkeypatch):
    monkeypatch.setattr(sb, "EXEC_BACKEND", "k8s")
    with pytest.raises(ValueError, match="closed exec backend"):
        sb.exec_vm("echo hi")


def test_exec_vm_ssh_argv_discipline(monkeypatch):
    calls = []
    monkeypatch.setattr(sb.subprocess, "run", _fake_run(calls))
    sb.exec_vm("mkdir -p ~/x && echo hi")
    (call,) = calls
    # argv 恒为纯常量 + 目标别名；脚本只走 stdin
    assert call["argv"] == ["ssh", "-T", sb.SSH_TARGET]
    assert call["input"] == "mkdir -p ~/x && echo hi"
    assert "mkdir" not in " ".join(call["argv"])


def test_exec_vm_wsl_argv_discipline(monkeypatch):
    monkeypatch.setattr(sb, "EXEC_BACKEND", "wsl")
    calls = []
    monkeypatch.setattr(sb.subprocess, "run", _fake_run(calls))
    sb.exec_vm("echo hi")
    (call,) = calls
    assert call["argv"] == ["wsl", "-e", "sh"]
    assert call["input"] == "echo hi"
    assert "echo" not in " ".join(call["argv"])


# ---- ② wsl bootstrap 失败 → harness_error 映射 ----


def test_wsl_bootstrap_failure_maps_to_harness_error(monkeypatch):
    monkeypatch.setattr(sb, "EXEC_BACKEND", "wsl")
    calls = []
    monkeypatch.setattr(
        sb.subprocess, "run", _fake_run(calls, code=1, stderr="wsl not installed")
    )
    out = sb.run_pytest_hardened("t1", "img:1")
    assert out.harness_error and "exec backend failed" in out.harness_error
    assert out.tests == []
    assert out.exit_code is None


def test_ssh_backend_keeps_255_rule(monkeypatch):
    calls = []
    monkeypatch.setattr(
        sb.subprocess, "run", _fake_run(calls, code=255, stderr="conn refused")
    )
    out = sb.run_pytest_hardened("t1", "img:1")
    assert out.harness_error and "exec backend failed" in out.harness_error
    assert out.tests == []


# ---- ③ put_dir / _write_remote / _put_file 的后端分支契约 ----


def test_put_dir_wsl_tar_contract(monkeypatch, tmp_path):
    monkeypatch.setattr(sb, "EXEC_BACKEND", "wsl")
    calls = []
    monkeypatch.setattr(sb.subprocess, "run", _fake_run(calls))
    local = tmp_path / "fx"
    (local / "pkg").mkdir(parents=True)
    (local / "pkg" / "core.py").write_bytes(b"x = 1\n")

    vm_dir = put_dir(local, "t-1")
    assert vm_dir == workspace_dir("t-1")
    # 第一次调用 = exec_vm mkdir（脚本走 stdin）；第二次 = tar（字节走 stdin）
    assert "mkdir" in calls[0]["input"]
    tar_call = calls[1]
    assert tar_call["argv"][:3] == ["wsl", "-e", "sh", "-c"][:3]
    assert tar_call["argv"][4] == "tar -x -C " + vm_dir
    # tar 内容可回读：夹具文件逐字在档
    with tarfile.open(fileobj=io.BytesIO(tar_call["input"]), mode="r") as tf:
        names = tf.getnames()
        data = tf.extractfile("pkg/core.py").read().decode("utf-8")
    assert names == ["pkg/core.py"]
    assert data == "x = 1\n"


def test_put_dir_ssh_unchanged(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(sb.subprocess, "run", _fake_run(calls))
    local = tmp_path / "fx"
    local.mkdir()
    vm_dir = put_dir(local, "t-1")
    assert calls[0]["argv"] == ["ssh", "-T", sb.SSH_TARGET]  # mkdir 脚本走 stdin
    assert calls[1]["argv"][0] == "scp"
    assert calls[1]["argv"][3] == "litmus-vm:" + vm_dir + "/."


def test_write_remote_wsl_cat_contract(monkeypatch):
    monkeypatch.setattr(sb, "EXEC_BACKEND", "wsl")
    calls = []
    monkeypatch.setattr(sb.subprocess, "run", _fake_run(calls))
    sb._write_remote("~/litmus/builds/base/Dockerfile", "FROM x\n")
    assert calls[1]["argv"][4] == "cat > ~/litmus/builds/base/Dockerfile"
    assert calls[1]["input"] == "FROM x\n"


def test_put_file_wsl_rejects_traversal():
    with pytest.raises(AssertionError):
        sb._put_file_wsl("~/litmus/../evil.lock", b"x")
    with pytest.raises(AssertionError):
        sb._put_file_wsl("/etc/passwd", b"x")


def test_put_file_wsl_happy_path(monkeypatch):
    calls = []
    monkeypatch.setattr(sb.subprocess, "run", _fake_run(calls))
    sb._put_file_wsl("~/litmus/builds/t1/requirements.lock", b"pytest==8.3.4\n")
    (call,) = calls
    assert call["argv"][4] == "cat > ~/litmus/builds/t1/requirements.lock"
    assert call["input"] == b"pytest==8.3.4\n"

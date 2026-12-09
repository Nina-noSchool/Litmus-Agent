"""Windows shell routing: Git Bash discovery and spawn selection."""

import os
from unittest import mock

from litmus.shell import _git_bash, run_shell


def _nt_env(tmp_path):
    bash = tmp_path / "Git" / "bin" / "bash.exe"
    bash.parent.mkdir(parents=True)
    bash.write_text("", encoding="utf-8")
    return bash


def test_git_bash_prefers_program_files(tmp_path):
    bash = _nt_env(tmp_path)
    _git_bash.cache_clear()
    with (
        mock.patch("litmus.shell.os.name", "nt"),
        mock.patch.dict(os.environ, {"ProgramFiles": str(tmp_path)}),
    ):
        assert _git_bash() == str(bash)
    _git_bash.cache_clear()


def test_git_bash_none_off_windows():
    _git_bash.cache_clear()
    with mock.patch("litmus.shell.os.name", "posix"):
        assert _git_bash() is None
    _git_bash.cache_clear()


def test_git_bash_never_picks_wsl(tmp_path):
    _git_bash.cache_clear()
    with (
        mock.patch("litmus.shell.os.name", "nt"),
        mock.patch.dict(os.environ, {"ProgramFiles": str(tmp_path / "nope")}),
        mock.patch("litmus.shell.shutil.which", return_value=None),
    ):
        assert _git_bash() is None
    _git_bash.cache_clear()


def test_run_shell_uses_bash_list_form(tmp_path):
    bash = _nt_env(tmp_path)
    with (
        mock.patch("litmus.shell._git_bash", return_value=str(bash)),
        mock.patch("litmus.shell.subprocess.run") as run,
    ):
        run_shell("pwd", check=False)
    run.assert_called_once_with([str(bash), "-c", "pwd"], shell=False, check=False)


def test_run_shell_falls_back_to_platform_shell():
    with (
        mock.patch("litmus.shell._git_bash", return_value=None),
        mock.patch("litmus.shell.subprocess.run") as run,
    ):
        run_shell("pwd", check=False)
    run.assert_called_once_with("pwd", shell=True, check=False)


def test_posixify_rewrites_drive_paths():
    from litmus.shell import _posixify_drive_paths

    assert _posixify_drive_paths(r'cd C:\Users\runner\proj && pwd') == "cd C:/Users/runner/proj && pwd"
    assert _posixify_drive_paths(r'"C:\Users\runner\hook.sh"') == '"C:/Users/runner/hook.sh"'
    # shell escapes are not drive letters and stay untouched
    assert _posixify_drive_paths(r'echo "a\nb"') == r'echo "a\nb"'
    assert _posixify_drive_paths("ls /tmp && echo done") == "ls /tmp && echo done"


def test_git_bash_finds_portable_git_layout(tmp_path):
    """PortableGit 把 git 放在 <root>/mingw64/bin，bash 在 <root>/bin——差两层。"""
    root = tmp_path / "PortableGit"
    bash = root / "bin" / "bash.exe"
    bash.parent.mkdir(parents=True)
    bash.write_text("", encoding="utf-8")
    git = root / "mingw64" / "bin" / "git.exe"
    git.parent.mkdir(parents=True)
    git.write_text("", encoding="utf-8")

    def which(name):
        return str(git) if name == "git" else None

    _git_bash.cache_clear()
    with (
        mock.patch("litmus.shell.os.name", "nt"),
        mock.patch.dict(os.environ, {"ProgramFiles": str(tmp_path / "nope")}),
        mock.patch("litmus.shell.shutil.which", side_effect=which),
    ):
        assert _git_bash() == str(bash)
    _git_bash.cache_clear()


def test_git_bash_falls_back_to_bash_on_path(tmp_path):
    """git 不在、但 PATH 上有 bash（内置 PortableGit 的 usr/bin）时仍应选中。"""
    bash = tmp_path / "usr" / "bin" / "bash.exe"
    bash.parent.mkdir(parents=True)
    bash.write_text("", encoding="utf-8")

    def which(name):
        return str(bash) if name == "bash" else None

    _git_bash.cache_clear()
    with (
        mock.patch("litmus.shell.os.name", "nt"),
        mock.patch.dict(os.environ, {"ProgramFiles": str(tmp_path / "nope")}),
        mock.patch("litmus.shell.shutil.which", side_effect=which),
    ):
        assert _git_bash() == str(bash)
    _git_bash.cache_clear()


def test_posix_shell_missing_only_when_nt_and_no_bash():
    """只有 Windows 且真找不到 bash 才算降级；POSIX 平台永不算。"""
    from litmus.shell import posix_shell_missing

    with mock.patch("litmus.shell.os.name", "posix"), mock.patch("litmus.shell._git_bash", return_value=None):
        assert posix_shell_missing() is False
    with mock.patch("litmus.shell.os.name", "nt"), mock.patch("litmus.shell._git_bash", return_value=None):
        assert posix_shell_missing() is True
    with mock.patch("litmus.shell.os.name", "nt"), mock.patch("litmus.shell._git_bash", return_value=r"C:\Git\bin\bash.exe"):
        assert posix_shell_missing() is False


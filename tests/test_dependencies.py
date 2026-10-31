"""依赖一致性校验（T2.5/ADR-013）的离线契约：双向漂移、合法用例不误伤。"""

from litmus.verifier import dependency_drift

_LOCK = ["iniconfig==2.3.1", "packaging==26.3", "pluggy==1.7.0", "pytest==8.3.4"]


def test_consistent_freeze_is_clean():
    assert dependency_drift(_LOCK, list(_LOCK)) == []


def test_installed_but_not_locked_is_drift():
    drift = dependency_drift([*_LOCK, "poisonpkg==9.9.9"], _LOCK)

    assert len(drift) == 1
    assert "installed but not locked" in drift[0]
    assert "poisonpkg" in drift[0]


def test_locked_but_not_installed_is_drift():
    drift = dependency_drift(["pytest==8.3.4"], _LOCK)

    assert any("locked but not installed" in d for d in drift)
    assert any("iniconfig" in d for d in drift)


def test_version_mismatch_is_drift():
    drift = dependency_drift(["pytest==8.0.0"], ["pytest==8.3.4"])

    # 版本不同 = 双向漂移：venv 多出 8.0.0、锁里 8.3.4 未装
    assert len(drift) == 2


def test_empty_lines_ignored():
    assert dependency_drift(["", * _LOCK, ""], [""] + _LOCK) == []

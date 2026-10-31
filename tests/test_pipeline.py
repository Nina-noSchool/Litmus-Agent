"""两阶段管线（T3.4）的离线契约：env_fp 指纹的确定性与敏感性（不变量 13）。"""

from litmus.sandbox import env_fp

_LOCK_A = "pytest==8.3.4\n"
_LOCK_B = "pytest==8.4.0\n"
_PARAMS = {"model": "m1", "temperature": 0}


def test_env_fp_is_deterministic():
    assert env_fp("FROM x", _LOCK_A, _PARAMS, "3.12.16") == env_fp("FROM x", _LOCK_A, _PARAMS, "3.12.16")


def test_env_fp_shifts_with_lock_change():
    """依赖锁变 → 指纹变（锁文件是环境的身份成分）。"""
    assert env_fp("FROM x", _LOCK_A, _PARAMS, "3.12.16") != env_fp("FROM x", _LOCK_B, _PARAMS, "3.12.16")


def test_env_fp_shifts_with_eval_params():
    """评测参数变 → 指纹变（温度/模型在配方里）。"""
    assert env_fp("FROM x", _LOCK_A, _PARAMS, "3.12.16") != env_fp(
        "FROM x", _LOCK_A, {"model": "m2", "temperature": 0}, "3.12.16"
    )


def test_env_fp_shifts_with_build_script():
    assert env_fp("FROM x", _LOCK_A, _PARAMS, "3.12.16") != env_fp("FROM y", _LOCK_A, _PARAMS, "3.12.16")

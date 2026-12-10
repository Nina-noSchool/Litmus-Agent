"""跑评测前的环境 smoke：解释器 / litmus 可导入 / ssh 通道 / 内层 docker / 镜像齐。

背景（2026-12-11 蓝屏后连翻三次车的教训）：评测跑动的隐性依赖有三层——
解释器（项目 .venv）、ssh 目标（~/.ssh/config 别名，别用默认 litmus-vm）、
Docker 后端（Docker Desktop 必须由用户手启，沙箱启动会因 wsl.exe 黑名单 exit 5）。
开跑前先过本脚本，10 秒验完再花 30 分钟跑任务。

用法：LITMUS_VM=litmus-docker .venv/Scripts/python.exe evals/smoke-env.py
"""

import os
import subprocess

REQUIRED_IMAGES = ["repo-t62-assembly", "litmus-base"]


def _sh(*args: str, timeout: float = 20) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def main() -> int:
    fails: list[str] = []

    # 1. litmus 可导入（评测进程必须用项目 venv 的解释器）
    try:
        import litmus  # noqa: F401
    except ImportError as exc:
        fails.append(f"litmus import 失败: {exc}（用 .venv/Scripts/python.exe 跑本脚本）")

    # 2. ssh 通道（默认 litmus-vm 是旧 VM 地址，当前容器是 litmus-docker）
    target = os.environ.get("LITMUS_VM", "litmus-vm")
    r = _sh("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", target, "echo ok")
    if r.returncode != 0 or "ok" not in r.stdout:
        fails.append(
            f"ssh {target} 不通: {r.stderr.strip()[:160]}"
            "（当前容器请设 LITMUS_VM=litmus-docker）"
        )
    else:
        # 3. 内层 docker 与必需镜像
        r = _sh("ssh", "-o", "BatchMode=yes", target, "docker images --format '{{.Repository}}'")
        if r.returncode != 0:
            fails.append(f"内层 docker 不可用: {r.stderr.strip()[:160]}")
        else:
            names = set(r.stdout.split())
            missing = [i for i in REQUIRED_IMAGES if i not in names]
            if missing:
                fails.append(f"内层镜像缺失: {missing}")

    if fails:
        print("[smoke] FAIL")
        for f in fails:
            print("  -", f)
        return 1
    print(f"[smoke] OK  target={target}  litmus import / ssh / 内层 docker / 镜像齐")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

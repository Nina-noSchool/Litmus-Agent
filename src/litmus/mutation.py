"""变异抽检的 VM 侧执行器（mutagate 的 finish-gate 模式）。

spot_check 只负责造变异体和判存活，不负责执行——执行回调由组装根注入。
本模块提供那个回调：拿一组 `{相对路径: 变异后源码}`，在**独立临时工作区**里
应用变异、跑加固测试、返回是否全绿（True = 变异存活 = 测试没抓住）。

隔离纪律：
- 变异体绝不落进真实任务工作区——临时工作区用完即弃（put_dir 会先重置）；
- targets 只接受消毒过的 pytest 目标（沿用 sandbox 的 _TARGETS_SAFE）；
- 跑测失败（harness error / 非 0/1 退出码）返回 False 并留账，不静默当"已杀死"——
  把基础设施故障伪装成"测试有效"是假成功的另一种形态。
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path

from .sandbox import run_pytest_hardened

# 临时工作区的任务号后缀——normalize_task_id 接受的安全字符
_SUFFIX = "mutation"


def make_mutation_runner(
    task_id: str,
    image: str,
    work_root: Path | Callable[[], Path],
    targets: str = "tests",
    timeout: int = 600,
    on_event: Callable[[dict], None] | None = None,
) -> Callable[[dict[str, str]], bool]:
    """造一个 mutation_runner 回调给 GovernedRunner。

    Args:
        task_id / image: 跑测身份与镜像，与原任务一致（环境必须同构）。
        work_root: agent 世界的工作区根目录（staging），或延迟取它的 callable——
            组装根从 GovernedRunner 拿 staging 时构造期还没有，用 lambda 延迟到跑测时。
        targets: pytest 目标，默认全量 tests；只接受 sandbox 的消毒规则。
        timeout: 单次加固跑测超时。
        on_event: 可选的审计回调，每次跑测记一条（mutated / killed / survived / error）。

    Returns:
        run(sources) -> True 表示变异后目标测试仍全绿（存活），False 表示被杀死或跑测出错。
    """
    def run(sources: dict[str, str]) -> bool:
        if not sources:
            return False
        root = work_root() if callable(work_root) else Path(work_root)
        tmp = Path(tempfile.mkdtemp(prefix="litmus-mutation-"))
        try:
            # 先把 agent 世界整棵拷进临时目录，再逐个覆盖变异文件
            shutil.copytree(root, tmp / "work", dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git", "__pycache__"))
            for rel, code in sources.items():
                parts = Path(rel).parts
                if not parts or any(p in (".", "..") for p in parts):
                    if on_event:
                        on_event({"action": "mutation-error", "reason": "unsafe path", "path": rel})
                    return False
                dest = tmp / "work" / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(code, encoding="utf-8")

            # 临时任务号：原任务号 + 固定后缀，normalize_task_id 后仍是安全标识
            probe_id = f"{task_id}-{_SUFFIX}"
            result = run_pytest_hardened(probe_id, image, targets=targets, timeout=timeout)
            if result.harness_error:
                if on_event:
                    on_event({"action": "mutation-error", "reason": result.harness_error[:160]})
                return False  # 跑测坏了 ≠ 变异被杀死，但保守不判存活
            green = result.exit_code == 0
            if on_event:
                on_event(
                    {
                        "action": "mutation-result",
                        "files": sorted(sources),
                        "outcome": "survived" if green else "killed",
                        "exit_code": result.exit_code,
                    }
                )
            return green
        finally:
            # put_dir 在 VM 侧会先 rm -rf 同名工作区，本地临时目录也清掉
            shutil.rmtree(tmp, ignore_errors=True)

    return run

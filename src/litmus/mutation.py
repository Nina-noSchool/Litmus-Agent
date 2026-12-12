"""变异抽检的 VM 侧执行器（mutagate 的 finish-gate 模式）。

spot_check 只负责造变异体和判存活，不负责执行——执行回调由组装根注入。
本模块提供那个回调：拿一组 `{相对路径: 变异后源码}`，在**独立临时工作区**里
应用变异、跑加固测试、返回是否全绿（True = 变异存活 = 测试没抓住）。

隔离纪律：
- 变异体绝不落进真实任务工作区——临时工作区用完即弃（put_dir 会先重置）；
- 变异体必须**推到 VM 的独立工作区**再跑：run_pytest_hardened 只在远端固定
  工作区里跑，不会自动上传本地目录。少了这一步，远端挂的是个刚建出来的空
  目录，pytest 报 "no tests ran"，会被记成 harness 故障 → 永不判存活 →
  闸门看起来在跑，实际一次都没跑（2026-12-10 踩过）；
- targets 只接受消毒过的 pytest 目标（沿用 sandbox 的 _TARGETS_SAFE）；
- 跑测失败（harness error / 非 0/1 退出码）返回 False 并留账，不静默当"已杀死"——
  把基础设施故障伪装成"测试有效"是假成功的另一种形态。
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path

from .sandbox import put_dir, run_pytest_hardened

# 临时工作区的任务号后缀——normalize_task_id 接受的安全字符
_SUFFIX = "mutation"

# Windows 保留设备名（CON/PRN/AUX/NUL/COM1-9/LPT1-9）。agent 在 bash/WSL 侧
# 建的这些名字是合法文件（bash 里 `2> nul` 只是写到普通文件），但 host 侧
# Windows 的 shutil.copytree 复制它们会抛 WinError 87——2026-12-12 两个任务
# 因此 error（agent 的 stderr 被重定向进 nul，带着 "cd: too many arguments"）。
# 这些文件与源码无关，变异工作区不需要它们，直接跳过。
_WINDOWS_RESERVED_STEMS = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)


def _copy_ignore(directory: str, names: list[str]) -> set[str]:
    """copytree 的 ignore：跳过 git 缓存与 Windows 保留设备名。

    保留名判定取第一个点之前的部分并小写化——`NUL`、`nul.txt` 都要跳。
    目录名也要判（同名目录同样复制不了）。
    """
    ignored = set(shutil.ignore_patterns(".git", "__pycache__")(directory, names))
    for name in names:
        if name.split(".", 1)[0].lower() in _WINDOWS_RESERVED_STEMS:
            ignored.add(name)
    return ignored


def make_mutation_runner(
    task_id: str,
    image: str,
    work_root: Path | Callable[[], Path],
    targets: str = "tests",
    timeout: int = 600,
    on_event: Callable[[dict], None] | None = None,
    exam_files: dict[str, str] | None = None,
) -> Callable[[dict[str, str]], bool]:
    """造一个 mutation_runner 回调给 GovernedRunner。

    Args:
        task_id / image: 跑测身份与镜像，与原任务一致（环境必须同构）。
        work_root: agent 世界的工作区根目录（staging），或延迟取它的 callable——
            组装根从 GovernedRunner 拿 staging 时构造期还没有，用 lambda 延迟到跑测时。
        targets: pytest 目标，默认全量 tests；只接受 sandbox 的消毒规则。
        timeout: 单次加固跑测超时。
        on_event: 可选的审计回调，每次跑测记一条（mutated / killed / survived / error）。
        exam_files: vibe 任务的标尺（考卷，{相对路径: 内容}）——staging 拷贝后写入。
            缺位时 vibe 任务的变异工作区没有考卷，pytest 收不到目标测试，
            finish-gate 会把"空测试集"误判成"变异全被杀"（形同虚设）。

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
            shutil.copytree(root, tmp / "work", dirs_exist_ok=True, ignore=_copy_ignore)
            for rel, code in (exam_files or {}).items():
                parts = Path(rel).parts
                if not parts or any(p in (".", "..") for p in parts):
                    if on_event:
                        on_event({"action": "mutation-error", "reason": "unsafe exam path", "path": rel})
                    return False
                dest = tmp / "work" / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(code, encoding="utf-8")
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
            # 关键一步：把带变异体的拷贝推到 VM 独立工作区。漏了这步，远端挂的
            # 是空目录，测试根本没跑，闸门会永远判"没存活"（假绿色）。
            try:
                put_dir(tmp / "work", probe_id)
            except Exception as exc:  # noqa: BLE001 — 推送侧任何失败都只降级不判存活
                if on_event:
                    on_event(
                        {"action": "mutation-error", "reason": f"put_dir failed: {exc}"[:160]}
                    )
                return False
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

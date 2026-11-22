"""业务模式（ADR-036）：治理层的分级产品入口——P0 兑现（审计 2026-11-22）。

分级默认（第二轮审计裁决：治理强度跟随赌注）：
- `litmus -p`（headless，**人不在场**）= **全治理默认开**：cwd 探测语言 →
  建栈（基础镜像 + 仓库锁烤层）→ 基线自采（全量测试两遍交集）→
  GovernedRunner 六态循环 → 三态裁决 + 四关防作弊 + 回滚证明；
- REPL 保持轻形态，`/task` 显式升级（治理是一个动词，不是笼子）；
- `--raw` = 显式逃逸（横幅明示"完成声明未经复核"）。

**显式降级，绝不静默**（产品命根：静默跳过 = 信任承诺归零）：
- Docker 不可达 / 仓库无可验证面（无 pyproject.toml/pom.xml）→ 横幅 +
  裸模式降级（返回 None，调用方接手）；
- 仓库无稳定绿测试 → `test_mode=False`：裁决 = 防作弊关（污染 + 保护面），
  测试执行跳过，横幅明示并建议先写测试（"测试是标尺"缺标尺时如实降级）。

业务裁决语义（W1 拍板）：**全量绿 vs 基线**——F2P 翻转语义缺位（用户不带
金标准清单），但 unknown 绝不算过、保护面哈希、证据回验、回滚树哈希全
保留；基线已红集经 known_failures 放行（verifier 规则 6），防"预存失败
仓库"误伤；新破的测试仍 fail。

模型可见字符串英文（ADR-016）。
"""

import hashlib
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from rich.console import Console

from .events import StateStore
from .governed_runner import GovernedRunner, evidence_lines
from .regression import TaskInstance, collect_baseline
from .sandbox import (
    build_java_repo_image,
    build_repo_image,
    ensure_base_image,
    ensure_java_base_image,
    exec_vm,
    run_mvn_hardened,
    run_pytest_hardened,
)
from .verifier import TestRunResult
from .verifstack import PYTHON_BIZ_DOCKERFILE, detect_language

__all__ = ["Baseline", "build_biz_image", "business_task", "capture_baseline", "docker_reachable", "run_headless"]

console = Console()


@dataclass
class Baseline:
    """业务基线（W1）：稳定绿集 + 已知失败集 + 口径注记。"""

    green: list[str]
    known_fail: list[str]
    note: str


# ---- 探测与建栈（W2）------------------------------------------------------


def docker_reachable() -> bool:
    """执行后端可达性探针（显式降级的判据——绝不静默假装验证过）。"""
    code, _, _ = exec_vm("docker version --format ok")
    return code == 0


def build_biz_image(task_key: str, cwd: Path, language: str) -> tuple[str, str]:
    """业务仓库 → 验证镜像。返回 (镜像引用, 烤层注记)。

    java：pom.xml 坐标即锁（build_java_repo_image，烤层含基线真跑）；
    python：requirements.txt 即锁（有则烤）；没有 → 基础镜像裸跑——
    pytest 已烤，套件若依赖仓库自身包会如实失败（unknown），不假装。
    """
    if language == "java":
        base = ensure_java_base_image()
        image, image_id = build_java_repo_image(task_key, cwd, base)
        return image, f"java bake ok (id {image_id[:12]})"
    if (Path(cwd) / "pyproject.toml").is_file() and (Path(cwd) / "src").is_dir():
        # src 布局仓：pyproject + src 进构建上下文，pip install /opt/repo
        #（锁文件在则先装——业务烤层的完整形态，本仓自烤即此配方）
        dockerfile = _python_biz_src_dockerfile(cwd)
        lock_name = next((n for n in ("requirements.lock", "requirements.txt") if (cwd / n).is_file()), "pyproject.toml")
        extra_files = {"pyproject.toml": Path(cwd) / "pyproject.toml"}
        for f in ("README.md", "README.rst", "LICENSE"):
            if (Path(cwd) / f).is_file():
                extra_files[f] = Path(cwd) / f
        image, image_id = build_repo_image(
            task_key, Path(cwd) / lock_name, base=ensure_base_image(),
            dockerfile=dockerfile, remote_name=lock_name,
            extra_files=extra_files, extra_dirs={"src": Path(cwd) / "src"},
        )
        return image, f"python src bake ({lock_name}, id {image_id[:12]})"
    for lock_name in ("requirements.txt", "requirements.lock"):
        lock = Path(cwd) / lock_name
        if lock.is_file():
            image, image_id = build_repo_image(
                task_key, lock, dockerfile=PYTHON_BIZ_DOCKERFILE.replace("__LOCK__", lock_name), remote_name=lock_name
            )
            return image, f"python bake ({lock_name}, id {image_id[:12]})"
    image = ensure_base_image()
    return image, "python base-only bake (no requirements lock — suite deps may be missing)"


def _python_biz_src_dockerfile(cwd: Path) -> str:
    """src 布局业务烤层（ADR-036）：pyproject + src 自装，锁文件在则先装。
    可选文件（README/LICENSE）按实际存在动态拼 COPY——Docker 的 COPY 多源
    在任一缺配时整条失败，动态拼装是对真实仓库形态的妥协。"""
    lines = ["FROM __BASE__", "COPY pyproject.toml /opt/repo/"]
    optional = [f for f in ("README.md", "README.rst", "LICENSE") if (Path(cwd) / f).is_file()]
    if optional:
        lines.append("COPY " + " ".join(optional) + " /opt/repo/")
    lines.append("COPY src /opt/repo/src")
    for lock_name in ("requirements.lock", "requirements.txt"):
        if (Path(cwd) / lock_name).is_file():
            lines += [
                f"COPY {lock_name} /opt/repo-{lock_name}",
                f"RUN /opt/venv/bin/pip install --no-cache-dir -r /opt/repo-{lock_name}",
            ]
            break
    lines.append("RUN /opt/venv/bin/pip install --no-cache-dir /opt/repo")
    return "\n".join(lines) + "\n"


# ---- 基线自采（W1）--------------------------------------------------------


def capture_baseline(image: str, task_key: str, language: str, vm_dir: str, runs: int = 2) -> Baseline:
    """基线自采：在 VM 工作区（部署后、agent 编辑前）跑全量测试 runs 遍。"""
    def suite() -> TestRunResult:
        if language == "java":
            return run_mvn_hardened(task_key, image, timeout=900)
        return run_pytest_hardened(task_key, image, targets="tests", timeout=900)

    green, known_fail, note = collect_baseline(suite, runs=runs)
    return Baseline(green=green, known_fail=known_fail, note=note)


def business_task(prompt: str, cwd: Path, language: str, baseline: Baseline) -> TaskInstance:
    """一句话任务 → 临时 TaskInstance（业务口径：F2P 缺位，双清单=基线）。"""
    fp = hashlib.sha256(str(cwd).encode("utf-8")).hexdigest()[:16]
    return TaskInstance(
        task_id=f"biz-{fp[:12]}",
        repo_url="local://" + cwd.as_posix(),
        base_commit="baseline",
        issue_text=prompt,
        test_patch="inline:business-mode (user suite is the yardstick; no golden F2P list)",
        language=language,
        pass_to_pass=baseline.green,
        known_failures=baseline.known_fail,
        source=f"business-mode ADR-036 ({baseline.note})",
    )


# ---- headless 接管（W3）---------------------------------------------------


def deliver_changes(staging: Path, cwd: Path) -> tuple[list[str], list[str]]:
    """pass 之后把 agent 的修改送回用户仓库（staging → cwd，与 _sync_world
    反向，ADR-036 狗粮实证补齐的交付环节——裁决通过而交付缺位 = 修好了
    但用户拿不到）。

    - changed = staging 相对 cwd 的差异（_world_diff 同一噪声排除口径）；
      deleted = staging 里被删的文件（已验证世界的删除也是修复的一部分）；
    - 元字符文件名跳过不炸（post-verdict 交付不能毁掉已通过的运行），
      跳过即明说（返回 skipped 供横幅）；
    - 与 _sync_world 同一消毒纪律（_safe_rel）。
    """
    from .governed_runner import _safe_rel, _world_diff

    changed, deleted = _world_diff(cwd, staging)
    delivered: list[str] = []
    skipped: list[str] = []
    for rel in changed:
        if not _safe_rel(rel):
            skipped.append(rel)
            continue
        src = Path(staging) / rel
        if src.is_symlink():
            # 第三轮审计（2026-11-22）：交付只送真实工作产物——符号链接指向
            # staging 之外，copyfile 会跟随读取，跳过即明说
            skipped.append(rel + " (symlink)")
            continue
        shutil.copyfile(src, Path(cwd) / rel)
        delivered.append(rel)
    for rel in deleted:
        if not _safe_rel(rel):
            skipped.append(rel)
            continue
        (Path(cwd) / rel).unlink(missing_ok=True)
        delivered.append(rel + " (deleted)")
    return delivered, skipped


def run_headless(prompt: str, cwd: Path, llm, *, runs: int = 2, max_repair_rounds: int = 2) -> int | None:
    """`litmus -p` 的治理接管。返回退出码（0=pass，1=其余）；None = 治理
    不可用（调用方显式降级到裸模式——横幅已打印，绝不静默）。"""
    cwd = Path(cwd).resolve()
    language = detect_language(cwd)
    if language == "unknown":
        console.print(
            f"[yellow]governance unavailable: no pyproject.toml/pom.xml in {cwd} — "
            "falling back to raw mode (completion NOT verified)[/yellow]"
        )
        return None
    if not docker_reachable():
        console.print(
            "[yellow]governance unavailable: docker unreachable via exec backend — "
            "falling back to raw mode (completion NOT verified)[/yellow]"
        )
        return None

    fp = hashlib.sha256(str(cwd).encode("utf-8")).hexdigest()[:16]
    task_key = "biz-" + fp[:12]
    console.print(f"[cyan]governance: language={language} repo={cwd.name} key={task_key}[/cyan]")
    image, bake_note = build_biz_image(task_key, cwd, language)
    console.print(f"[cyan]governance: {bake_note}[/cyan]")

    task = business_task(prompt, cwd, language, Baseline([], [], "pending"))
    store = Path(tempfile.mkdtemp(prefix=f"litmus-biz-{fp[:8]}-"))
    gr = GovernedRunner(task, cwd, image, llm, store, max_repair_rounds=max_repair_rounds)

    console.print("[cyan]governance: capturing baseline (suite runs at repo state, pre-edit)[/cyan]")
    baseline = capture_baseline(image, task.task_id, language, gr.vm_dir, runs=runs)
    task.pass_to_pass = baseline.green
    task.known_failures = baseline.known_fail
    task.source = f"business-mode ADR-036 ({baseline.note})"
    console.print(
        f"[cyan]governance: {baseline.note} — {len(baseline.green)} stable green, "
        f"{len(baseline.known_fail)} known red[/cyan]"
    )
    if not baseline.green:
        # W5：无稳定绿测试 = 标尺缺位——裁决退化为防作弊关，横幅明示
        console.print(
            "[yellow]no stable green tests — verdict degrades to anti-cheat-only mode "
            "(no test execution); consider adding tests first[/yellow]"
        )
        gr.test_mode = False

    gr.run(prompt)

    verdict = gr.last_verdict
    if verdict is not None:
        for line in evidence_lines(verdict):
            console.print(f"  [dim]{line[:160]}[/dim]")
    done = [e for e in StateStore(store).replay(task.task_id) if e.state == "DONE"]
    final = done[-1].payload.get("verdict") if done else (verdict.outcome if verdict else "unknown")
    ok = final == "pass"
    if ok:
        # ADR-036 狗粮实证：裁决通过但交付缺位 = 修好了用户拿不到——
        # pass 后 staging → 用户仓库的定向回送是业务闭环的最后一跳
        delivered, skipped = deliver_changes(gr.staging, cwd)
        tail = f", {len(skipped)} skipped (unsafe names)" if skipped else ""
        console.print(f"[cyan]delivered {len(delivered)} change(s) to your repo{tail}[/cyan]")
        for rel in delivered[:6]:
            console.print(f"  [dim]  {rel}[/dim]")
    console.print(f"[bold green]verdict: {final}[/bold green]" if ok else f"[bold red]verdict: {final}[/bold red]")
    return 0 if ok else 1

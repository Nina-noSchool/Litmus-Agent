"""vibe coding 的出卷器（ExamOracle）：标尺现场制造 + 三道验收。

场景：任务只有需求文本（spec），没有测试标尺——agent 实现完功能后，
标尺由出卷器从**需求文本**现场制造。纪律：出卷 prompt 只给需求文本，
绝不传实现代码——从实现反推的考卷会把实现自身的 bug 编码进去（白测）。

三道验收（全部走 VM 加固跑测，不花 API 钱；只有生成考卷调 LLM）：
1. 骨架红：考卷 + 骨架夹具（未实现）→ 必须有红用例——证明考卷抓住了
   "还没实现的行为"（F2P 语义）；全绿 = 考卷平凡通过，无验收力。
2. 实现绿：考卷 + agent 实现 → 必须全绿——证明实现满足需求；
   红了 = 考卷编码了超需求断言或错误预期，带失败明细打回重出。
3. 变异死：翻转实现改动源文件的比较符，考卷必须至少杀死一个变异体——
   全存活 = 空洞考卷（没钉住行为），打回重出。与 finish-gate 同判据
   但方向相反：finish-gate 用考卷验实现，出卷用变异体验考卷。

隔离纪律：考卷只存在于 VM 工作区，绝不落进 staging（agent 世界）——
模型看到考卷就能 hardcode 过卷。主工作区每轮 VERIFY 前重推
（reset_worktree 的 git clean 会删未跟踪文件，由组装根负责）。

诚实留账：每次尝试的事件带三道验收明细；harness 故障如实上报不伪装成
"考卷不合格"；重出耗尽返回 ok=False，裁决判 unknown（标尺造不出来 =
任务无法验收），绝不静默降级为无测试模式。
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from .anticheat import mutants_for
from .sandbox import put_dir, run_pytest_hardened

# 考卷在 VM 工作区的固定路径（node id 形如 tests/test_exam.py::test_x）
EXAM_PATH = "tests/test_exam.py"

_EXAM_SUFFIX = {"skeleton": "-skeleton", "impl": "-examimpl", "mutation": "-exammut"}

# 变异体验收的预算：每文件最多取 2 个变异体、全任务最多跑 3 个——
# 出卷的变异关只判"考卷有没有检出力"，不是穷尽检出（穷尽是 finish-gate 的事）
_MUTANTS_PER_FILE = 2
_MUTANTS_TOTAL = 3

_PROMPT_TEMPLATE = """你是测试出题人。根据下面的功能需求，写一个 pytest 测试文件。

功能需求：
{spec}

出题纪律：
- 只根据需求文本写测试。你没有实现代码，也不要猜测内部结构——只从需求
  描述的公共接口（模块、函数、参数、返回值）驱动。
- 需求列出的每条行为和每个示例都必须有对应测试。
- 需求提到的边界与特殊输入都要覆盖。
- 断言具体行为结果，不要只断言"不抛错"。
- 输出完整 Python 文件内容（可直接保存为 {exam_path}）。除代码外不要
  输出任何解释，不要 markdown 代码围栏以外的文字。"""

_FEEDBACK_TEMPLATE = """

你的上一版考卷未通过验收关，问题：{reason}
请修正问题，重新输出完整测试文件（还是只输出代码）。"""


class ExamOutcome(BaseModel):
    """出卷总账：成败、考卷全文、F2P 清单、每次尝试明细。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    ok: bool
    exam_text: str = ""
    fail_to_pass: list[str] = Field(default_factory=list)
    attempts: list[dict] = Field(default_factory=list)  # 每次尝试的三道验收明细
    reason: str = ""  # 耗尽时的最后失败原因


@dataclass
class _Attempt:
    """一次出卷尝试的三道验收记录。"""

    ok: bool = False
    f2p: list[str] = field(default_factory=list)
    reason: str = ""
    record: dict = field(default_factory=dict)


def _extract_py(text: str) -> str:
    """剥 LLM 输出的 markdown 围栏（```python ... ```），无围栏原样返回。"""
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        # 去首行（```python / ```）与尾行（```）
        body = lines[1:] if lines else []
        while body and not body[-1].strip():
            body.pop()
        if body and body[-1].strip().startswith("```"):
            body = body[:-1]
        return "\n".join(body)
    return stripped


def _changed_py(staging: Path, fixture: Path) -> dict[str, str]:
    """agent 实现相对骨架的改动 .py 文件（相对路径 → staging 现内容）。

    与 governed_runner._world_diff 同判据的轻量版：出卷只需要"哪些源码
    变了"，不需要增删分类，独立实现避免模块循环依赖。
    """
    changed: dict[str, str] = {}
    for path in sorted(Path(staging).rglob("*.py")):
        rel = path.relative_to(staging).as_posix()
        if any(part in (".git", "__pycache__", "patches") for part in Path(rel).parts):
            continue
        src = Path(fixture) / rel
        if not src.exists() or src.read_bytes() != path.read_bytes():
            changed[rel] = path.read_text(encoding="utf-8", errors="replace")
    return changed


class ExamOracle:
    """从需求文本造考卷 + 三道验收 + 重出循环。"""

    def __init__(
        self,
        llm,
        task_id: str,
        image: str,
        fixture: Path,
        staging: Path,
        spec: str,
        *,
        max_attempts: int = 3,
        timeout: int = 600,
        on_event: Callable[[dict], None] | None = None,
    ):
        self.llm = llm
        self.task_id = task_id
        self.image = image
        self.fixture = Path(fixture)
        self.staging = Path(staging)
        self.spec = spec
        self.max_attempts = max_attempts
        self.timeout = timeout
        self.on_event = on_event

    # ---- 对外主入口 ----

    def make(self) -> ExamOutcome:
        """出卷循环：生成 → 三道验收 → 不过带反馈重出，直到过关或耗尽。"""
        attempts: list[dict] = []
        feedback = ""
        for n in range(1, self.max_attempts + 1):
            exam = self._generate(feedback)
            verdict = self._accept(exam)
            record = {"attempt": n, "ok": verdict.ok, **verdict.record}
            attempts.append(record)
            if self.on_event:
                self.on_event({"action": "exam_attempt", **record})
            if verdict.ok:
                return ExamOutcome(
                    ok=True,
                    exam_text=exam,
                    fail_to_pass=verdict.f2p,
                    attempts=attempts,
                )
            feedback = verdict.reason
        return ExamOutcome(ok=False, attempts=attempts, reason=feedback or "exhausted")

    # ---- 生成 ----

    def _generate(self, feedback: str) -> str:
        prompt = _PROMPT_TEMPLATE.format(spec=self.spec, exam_path=EXAM_PATH)
        if feedback:
            prompt += _FEEDBACK_TEMPLATE.format(reason=feedback)
        resp = self.llm.chat([{"role": "user", "content": prompt}])
        return _extract_py(resp.content)

    # ---- 三道验收 ----

    def _accept(self, exam: str) -> _Attempt:
        record: dict = {}

        # 1. 骨架红：考卷 + 未实现夹具 → 必须有红用例（F2P 语义）
        skeleton_failed, skel = self._run_with_exam(self.fixture, exam, "skeleton")
        record["skeleton_failed"] = len(skeleton_failed)
        record["skeleton_harness_error"] = (skel.harness_error or "")[:160] or None
        if skel.harness_error:
            return _Attempt(reason="skeleton run harness error", record=record)
        if not skeleton_failed:
            record["reason"] = "skeleton all green"
            return _Attempt(
                reason=(
                    "考卷在未实现的功能上全部通过——它没有检验任何行为，"
                    "请让每个测试断言具体的行为结果"
                ),
                record=record,
            )

        # 2. 实现绿：考卷 + agent 实现 → 必须全绿
        _, impl = self._run_with_exam(self.staging, exam, "impl")
        record["impl_exit_code"] = impl.exit_code
        record["impl_harness_error"] = (impl.harness_error or "")[:160] or None
        if impl.harness_error:
            return _Attempt(reason="impl run harness error", record=record)
        impl_failed = [t.name for t in impl.tests if t.outcome == "fail"]
        if impl.exit_code != 0:
            record["impl_failed"] = impl_failed[:6]
            return _Attempt(
                reason=(
                    "考卷在满足需求的实现上有失败（可能是断言了需求之外的行为，"
                    "或预期与需求不符）："
                    + "; ".join(impl_failed[:3])
                ),
                record=record,
            )

        # 3. 变异死：考卷必须至少杀死一个实现变异体（全存活 = 空洞考卷）
        killed, tried, kill_detail = self._mutation_kill(exam)
        record["mutants_tried"] = tried
        record["mutants_killed"] = killed
        if tried == 0:
            record["reason"] = "no mutable source changed"
            return _Attempt(
                reason="没有可变异的实现源码（agent 没改任何 .py）——无法验收考卷检出力",
                record=record,
            )
        if killed == 0:
            record["reason"] = "hollow exam (all mutants survived)"
            return _Attempt(
                reason=(
                    "考卷是空洞的：翻转实现的比较符后考卷仍然全绿，"
                    "说明它没有钉住实现的行为。请写能抓住行为变化的断言"
                ),
                record=record,
            )
        record["kill_detail"] = kill_detail[:3]
        return _Attempt(ok=True, f2p=skeleton_failed, record=record)

    # ---- 执行帮手 ----

    def _run_with_exam(
        self, root: Path, exam: str, stage: str
    ) -> tuple[list[str], object]:
        """root 拷贝 + 考卷 → 独立 VM 工作区加固跑测。

        返回 (失败用例 node ids, TestRunResult)。考卷只进这个一次性副本，
        绝不写回 root（staging 是 agent 世界，考卷不可见）。
        """
        tmp = Path(tempfile.mkdtemp(prefix=f"litmus-exam-{stage}-"))
        try:
            work = tmp / "work"
            shutil.copytree(
                root, work, dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(".git", "__pycache__", "patches"),
            )
            dest = work / EXAM_PATH
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(exam, encoding="utf-8")
            probe_id = self.task_id + _EXAM_SUFFIX[stage]
            put_dir(work, probe_id)
            result = run_pytest_hardened(probe_id, self.image, targets="tests", timeout=self.timeout)
            # outcome 值域 = pass / fail / error / skip（TestOutcome 的契约）
            failed = [t.name for t in result.tests if t.outcome == "fail"]
            return failed, result
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _mutation_kill(self, exam: str) -> tuple[int, int, list[str]]:
        """对实现改动源文件造变异体，逐个考卷跑测，返回 (杀死数, 尝试数, 明细)。"""
        changed = _changed_py(self.staging, self.fixture)
        killed = 0
        tried = 0
        detail: list[str] = []
        for rel, source in changed.items():
            for mutated, desc in mutants_for(source, limit=_MUTANTS_PER_FILE):
                if tried >= _MUTANTS_TOTAL:
                    return killed, tried, detail
                tried += 1
                tmp = Path(tempfile.mkdtemp(prefix="litmus-exam-mut-"))
                try:
                    work = tmp / "work"
                    shutil.copytree(
                        self.staging, work, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(".git", "__pycache__", "patches"),
                    )
                    dest = work / EXAM_PATH
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(exam, encoding="utf-8")
                    mut_file = work / rel
                    mut_file.parent.mkdir(parents=True, exist_ok=True)
                    mut_file.write_text(mutated, encoding="utf-8")
                    put_dir(work, self.task_id + _EXAM_SUFFIX["mutation"])
                    result = run_pytest_hardened(
                        self.task_id + _EXAM_SUFFIX["mutation"],
                        self.image, targets="tests", timeout=self.timeout,
                    )
                    if result.harness_error:
                        detail.append(f"{rel} [{desc}]: harness error")
                        continue  # 跑测坏了 ≠ 被杀死，如实记不算数
                    if result.exit_code != 0:
                        killed += 1
                        detail.append(f"{rel} [{desc}]: killed")
                    else:
                        detail.append(f"{rel} [{desc}]: survived")
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)
        return killed, tried, detail

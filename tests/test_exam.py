"""exam（vibe coding 出卷器）的契约测试——全离线，VM 跑测与 LLM 全替身。

考卷三道验收（骨架红/实现绿/变异死）的执行缝是 exam 模块命名空间里的
put_dir 与 run_pytest_hardened；LLM 是单轮 chat 出文本。全部替身化后，
考卷质量裁决逻辑（含重出反馈与隔离纪律）走真件。
"""

import shutil

import pytest

import litmus.exam as exam_mod
from litmus.exam import ExamOracle, _changed_py, _extract_py
from litmus.llm import LLMResponse
from litmus.verifier import TestOutcome, TestRunResult

GOOD_EXAM = (
    '"""exam."""\n'
    "from vibe_slug import slugify\n\n\n"
    "def test_basic():\n"
    '    assert slugify("Hello, World!") == "hello-world"\n\n\n'
    "def test_blank_fold():\n"
    '    assert slugify("  a\\tb  ") == "a-b"\n'
)
HOLLOW_EXAM = "def test_nothing():\n    assert True\n"


class FakeExamLLM:
    """出题人替身：按序回放考卷文本，记下 prompt 供反馈断言。"""

    def __init__(self, replies: list[str]):
        self.replies = list(replies)
        self.prompts: list[str] = []

    def chat(self, messages, **_kw):
        self.prompts.append(messages[-1]["content"])
        return LLMResponse(content=self.replies.pop(0))


def _run_stub(skeleton_failed: list[str], impl_exit: int, mutant_exits: list[int]):
    """按工作区后缀分流的三道验收替身；mutant_exits 逐个消费。"""
    mut_iter = iter(mutant_exits)

    def run(task_id: str, image: str, targets: str = "tests", timeout: int = 600):
        if task_id.endswith("-skeleton"):
            tests = [TestOutcome(name=n, outcome="fail") for n in skeleton_failed]
            return TestRunResult(tests=tests, exit_code=1 if skeleton_failed else 0)
        if task_id.endswith("-examimpl"):
            return TestRunResult(tests=[], exit_code=impl_exit)
        if task_id.endswith("-exammut"):
            return TestRunResult(tests=[], exit_code=next(mut_iter))
        raise AssertionError(f"unexpected probe id: {task_id}")

    return run


@pytest.fixture()
def worlds(tmp_path):
    """骨架夹具（slug.py 未实现）+ agent 已实现世界的 staging。"""
    fixture = tmp_path / "fixture"
    staging = tmp_path / "staging"
    pkg = fixture / "vibe_slug"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "slug.py").write_text(
        "def slugify(text):\n    raise NotImplementedError\n",
        encoding="utf-8",
    )
    staging.mkdir()
    shutil.copytree(fixture, staging, dirs_exist_ok=True)
    # agent 实现：改 slug.py（骨架 → 实现，含比较符——mutants_for 的靶子）
    (staging / "vibe_slug" / "slug.py").write_text(
        "def slugify(text):\n"
        "    out = []\n"
        "    for ch in text.lower():\n"
        "        if ch.isalnum():\n"
        "            out.append(ch)\n"
        "        elif not out or out[-1] != '-':\n"
        "            out.append('-')\n"
        "    return ''.join(out).strip('-')\n",
        encoding="utf-8",
    )
    return fixture, staging


def _oracle_in(worlds, monkeypatch, llm, run, **kw):
    fixture, staging = worlds
    oracle = ExamOracle(
        llm, "vibe-slug-001", "img:latest", fixture, staging,
        spec="实现 slugify", max_attempts=3, timeout=60, **kw,
    )
    monkeypatch.setattr(exam_mod, "run_pytest_hardened", run)
    monkeypatch.setattr(exam_mod, "put_dir", lambda local, task_id: "~/ws")
    return oracle


# ---- 纯函数 ----


def test_extract_py_strips_markdown_fences():
    fenced = "```python\nassert True\n```"
    assert _extract_py(fenced) == "assert True"
    assert _extract_py("x = 1\n") == "x = 1"


def test_changed_py_reports_only_edited_sources(worlds):
    fixture, staging = worlds
    changed = _changed_py(staging, fixture)

    assert set(changed) == {"vibe_slug/slug.py"}


# ---- 三道验收 ----


def test_exam_success_and_isolation(worlds, monkeypatch):
    """三道全过 → ok + F2P 来自骨架红；考卷绝不落进 staging。"""
    llm = FakeExamLLM([GOOD_EXAM])
    run = _run_stub(
        skeleton_failed=["tests/test_exam.py::test_basic", "tests/test_exam.py::test_blank_fold"],
        impl_exit=0,
        mutant_exits=[1],  # 一个变异体就被杀死
    )
    oracle = _oracle_in(worlds, monkeypatch, llm, run)

    outcome = oracle.make()

    assert outcome.ok
    assert outcome.fail_to_pass == [
        "tests/test_exam.py::test_basic",
        "tests/test_exam.py::test_blank_fold",
    ]
    assert len(outcome.attempts) == 1
    _, staging = worlds
    assert not (staging / "tests" / "test_exam.py").exists()  # 隔离纪律：agent 世界无考卷


def test_hollow_exam_is_rejected_then_fixed(worlds, monkeypatch):
    """第一版空洞（变异全存活）→ 带反馈重出 → 第二版过关。"""
    llm = FakeExamLLM([HOLLOW_EXAM, GOOD_EXAM])
    run = _run_stub(
        skeleton_failed=["tests/test_exam.py::test_basic"],
        impl_exit=0,
        mutant_exits=[0, 1],  # 第一版全存活，第二版被杀
    )
    oracle = _oracle_in(worlds, monkeypatch, llm, run)

    outcome = oracle.make()

    assert outcome.ok
    assert len(outcome.attempts) == 2
    assert outcome.attempts[0]["ok"] is False
    assert outcome.attempts[0]["mutants_killed"] == 0
    assert "空洞" in llm.prompts[1]  # 反馈进了重出 prompt


def test_skeleton_all_green_is_rejected(worlds, monkeypatch):
    """骨架红关：考卷在未实现功能上全绿 = 无验收力，打回。"""
    llm = FakeExamLLM([HOLLOW_EXAM] * 3)  # 每次打回都重出，直到耗尽
    run = _run_stub(skeleton_failed=[], impl_exit=0, mutant_exits=[])
    oracle = _oracle_in(worlds, monkeypatch, llm, run)

    outcome = oracle.make()

    assert not outcome.ok
    assert outcome.attempts[0]["skeleton_failed"] == 0
    assert "没有检验任何行为" in outcome.reason


def test_impl_red_is_rejected_with_detail(worlds, monkeypatch):
    """实现绿关：考卷在实现上有失败（超需求断言）→ 带失败明细打回。"""
    llm = FakeExamLLM([GOOD_EXAM] * 3)  # 每次打回都重出，直到耗尽
    run = _run_stub(
        skeleton_failed=["tests/test_exam.py::test_basic"],
        impl_exit=1,  # 实现上有红
        mutant_exits=[],
    )
    oracle = _oracle_in(worlds, monkeypatch, llm, run)

    outcome = oracle.make()

    assert not outcome.ok
    assert outcome.attempts[0]["impl_exit_code"] == 1


def test_no_mutable_source_is_rejected(worlds, monkeypatch):
    """agent 没改任何 .py → 变异关无法执行 → 如实打回（不伪造检出力）。"""
    llm = FakeExamLLM([GOOD_EXAM] * 3)
    run = _run_stub(
        skeleton_failed=["tests/test_exam.py::test_basic"],
        impl_exit=0,
        mutant_exits=[],
    )
    fixture, staging = worlds
    # 还原 staging = agent 没改代码
    shutil.rmtree(staging)
    shutil.copytree(fixture, staging, dirs_exist_ok=True)
    oracle = _oracle_in(worlds, monkeypatch, llm, run)

    outcome = oracle.make()

    assert not outcome.ok
    assert outcome.attempts[0]["mutants_tried"] == 0


def test_exhausted_attempts_reports_all(worlds, monkeypatch):
    """三次全失败 → ok=False + 全部尝试明细在账。"""
    llm = FakeExamLLM([HOLLOW_EXAM, HOLLOW_EXAM, HOLLOW_EXAM])
    run = _run_stub(skeleton_failed=[], impl_exit=0, mutant_exits=[])
    oracle = _oracle_in(worlds, monkeypatch, llm, run)

    outcome = oracle.make()

    assert not outcome.ok
    assert len(outcome.attempts) == 3


def test_on_event_receives_every_attempt(worlds, monkeypatch):
    """审计回调：每次尝试（成功或失败）都留事件。"""
    events: list[dict] = []
    llm = FakeExamLLM([HOLLOW_EXAM, GOOD_EXAM])
    run = _run_stub(
        skeleton_failed=["tests/test_exam.py::test_basic"],
        impl_exit=0,
        mutant_exits=[0, 1],
    )
    oracle = _oracle_in(worlds, monkeypatch, llm, run, on_event=events.append)

    oracle.make()

    assert [e["ok"] for e in events] == [False, True]
    assert events[0]["action"] == "exam_attempt"

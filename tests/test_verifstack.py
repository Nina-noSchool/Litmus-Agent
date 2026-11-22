"""验证栈配方表（ADR-035）的离线契约——全离线，无 VM、无容器、无 API key。

Java 路径的容器 I/O 经 exec_vm 换进程内假件（sandbox 唯一执行缝的既定纪律，
与 test_governed_runner 的 FakeVM 同构）；surefire XML 用固定样本；repomap
java 走真 tree-sitter-java（extra 缺位则跳过——降级形态本身也是契约）。

覆盖面：
- 探测与任务契约：detect_language 三分支 + TaskInstance.language 缺省/校验
- surefire 解析：outcome 映射 + evidence file:line 绑定 + 实体拒绝 + 坏段跳过
- mvn 加固跑测：模板加固断言（--network none / -o / 非 root）+ 结果解析 +
  无报告 = harness_error + evidence_root 绑定
- 镜像配方参数化：java 配方同一函数、不同常量（无第二实现）
- 防作弊 Java 附录：保护面/噪声/flag/变异注释家族
- 判定器同构：Java 命名（classname::method）走同一规则序
- 组装根分发：language 字段 → _hardened_run 选配方
"""

from pathlib import Path

import pytest

import litmus.governed_runner as gov
from litmus import sandbox
from litmus.anticheat import _is_noise, _is_protected, mutants_for, scan_diff
from litmus.ctxgov import parse_surefire_reports
from litmus.governed_runner import GovernedRunner
from litmus.regression import TaskInstance, load_tasks, validate_task
from litmus.sandbox import build_java_repo_image, ensure_java_base_image, run_mvn_hardened
from litmus.verifier import TestOutcome, TestRunResult, Verifier
from litmus.verifstack import LANGUAGES, detect_language

# ---- 探测与任务契约 ------------------------------------------------------


def test_detect_language_by_build_marker(tmp_path):
    (tmp_path / "pom.xml").write_text("<project/>", encoding="utf-8")
    assert detect_language(tmp_path) == "java"
    (tmp_path / "pom.xml").unlink()
    (tmp_path / "build.gradle").write_text("// gradle", encoding="utf-8")
    assert detect_language(tmp_path) == "java"
    (tmp_path / "build.gradle").unlink()
    (tmp_path / "pyproject.toml").write_text("[project]", encoding="utf-8")
    assert detect_language(tmp_path) == "python"
    (tmp_path / "pyproject.toml").unlink()
    assert detect_language(tmp_path) == "unknown"  # 拒绝静默猜语言


def test_task_language_defaults_python_and_validates():
    task = TaskInstance(
        task_id="t-001", repo_url="fixture://x", base_commit="baseline",
        issue_text="i", test_patch="inline:", fail_to_pass=["a::b"],
    )
    assert task.language == "python"  # 缺省兼容既有任务 JSON
    assert validate_task(task) == []


def test_task_language_rejects_unknown():
    task = TaskInstance(
        task_id="t-001", repo_url="fixture://x", base_commit="baseline",
        issue_text="i", test_patch="inline:", fail_to_pass=["a::b"], language="rust",
    )
    assert any("unknown language" in p for p in validate_task(task))


# ---- surefire XML 解析 ---------------------------------------------------

_SUITE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="com.minijava.YearUtilTest" time="0.05" tests="2" errors="0" skipped="0" failures="1">
  <testcase name="test_century_years" classname="com.minijava.YearUtilTest" time="0.01">
    <failure message="1900 is NOT a leap year expected: false but was: true" type="org.opentest4j.AssertionFailedError">org.opentest4j.AssertionFailedError: 1900 is NOT a leap year expected: false but was: true
	at com.minijava.YearUtilTest.test_century_years(YearUtilTest.java:16)
	at java.base/java.util.ArrayList.forEach(ArrayList.java:1511)
</failure>
  </testcase>
  <testcase name="test_regular_years" classname="com.minijava.YearUtilTest" time="0.0"/>
</testsuite>
"""


def _java_staging(tmp_path: Path) -> Path:
    staging = tmp_path / "staging"
    pkg = staging / "src" / "test" / "java" / "com" / "minijava"
    pkg.mkdir(parents=True)
    (pkg / "YearUtilTest.java").write_text("package com.minijava;\nclass YearUtilTest {}\n", encoding="utf-8")
    return staging


def test_parse_surefire_maps_outcomes_and_evidence(tmp_path):
    cmap = sandbox._java_classfile_map(_java_staging(tmp_path))
    report = parse_surefire_reports([_SUITE_XML], classfile_map=cmap)
    by_name = {t.name: t for t in report.outcomes}

    assert set(by_name) == {
        "com.minijava.YearUtilTest::test_century_years",
        "com.minijava.YearUtilTest::test_regular_years",
    }
    failed = by_name["com.minijava.YearUtilTest::test_century_years"]
    assert failed.outcome == "fail"
    # evidence file = agent 世界真实存在的相对路径；行号 = 同类栈顶帧
    assert failed.file == "src/test/java/com/minijava/YearUtilTest.java"
    assert failed.line == 16
    assert "AssertionFailedError" in failed.message
    passed = by_name["com.minijava.YearUtilTest::test_regular_years"]
    assert passed.outcome == "pass" and passed.file is not None  # pass 的证据也要可核验


def test_parse_surefire_rejects_entity_and_broken_xml():
    evil = '<!DOCTYPE foo [<!ENTITY a "aaaa">]><testsuite name="x" tests="0" failures="0" errors="0" skipped="0"/>'
    broken = "<testsuite name='x' tests='0' failures='0' errors='0' skipped='0'"
    report = parse_surefire_reports([evil, broken, _SUITE_XML])
    assert {t.name for t in report.outcomes} == {  # 坏段不产结果，好段照常
        "com.minijava.YearUtilTest::test_century_years",
        "com.minijava.YearUtilTest::test_regular_years",
    }


# ---- mvn 加固跑测（exec_vm 换假件）---------------------------------------

_MVN_STDOUT = (
    "[INFO] Scanning for projects...\n"
    "[INFO] BUILD FAILURE\n"
    "==XML== ~/litmus/workspaces/t/target/surefire-reports/TEST-com.minijava.YearUtilTest.xml\n"
    + _SUITE_XML
    + "EXIT:0\n"
)


def test_mvn_hardened_parses_reports_and_binds_evidence(tmp_path, monkeypatch):
    seen: dict[str, str] = {}

    def fake_exec_vm(script, timeout=120):
        seen["script"] = script
        return 0, _MVN_STDOUT, ""

    monkeypatch.setattr(sandbox, "exec_vm", fake_exec_vm)
    run = run_mvn_hardened("minijava-001", "repo-minijava-001", evidence_root=_java_staging(tmp_path))

    # 加固模板的硬断言：断网旗 + maven 原生离线 + 非 root + 只读依赖仓库 + 轮间清理
    assert "--network none" in seen["script"]
    assert " mvn -o " in seen["script"]
    assert "--user agent" in seen["script"]
    assert "-Dmaven.repo.local=/opt/m2" in seen["script"]
    assert "rm -rf minijava-001/target" in seen["script"]  # 轮间清理（整棵构建产物树）
    # 放权面收窄（安全审计 2026-11-22）：只开根目录写位 + target/——src/tests/
    # pom/.git 保持 root 只读，容器内代码摸不到保护面（否则可跨轮篡改金标准
    # 测试 = 假 pass 通道）
    assert "chmod a+rwX minijava-001 && mkdir -p minijava-001/target && chmod a+rwX minijava-001/target" in seen["script"]
    assert "-exec chmod" not in seen["script"]  # 全量递归放权已废除
    # EXIT 标记在 XML 回读之后（回读段不能被 EXIT 切分丢掉）
    assert seen["script"].index("for f in") < seen["script"].index("echo EXIT:$ec")

    names = {t.name: t.outcome for t in run.tests}
    assert names == {
        "com.minijava.YearUtilTest::test_century_years": "fail",
        "com.minijava.YearUtilTest::test_regular_years": "pass",
    }
    assert run.harness_error is None and run.exit_code == 0


def test_mvn_hardened_no_reports_is_harness_error(monkeypatch):
    monkeypatch.setattr(sandbox, "exec_vm", lambda s, timeout=120: (1, "[ERROR] COMPILATION ERROR\nEXIT:1", ""))
    run = run_mvn_hardened("minijava-001", "repo-minijava-001")
    assert run.tests == []
    assert run.harness_error is not None and "COMPILATION ERROR" in run.harness_error


def test_mvn_hardened_exec_backend_failure_is_not_a_verdict(monkeypatch):
    monkeypatch.setattr(sandbox, "exec_vm", lambda s, timeout=120: (255, "", "ssh: connect refused"))
    run = run_mvn_hardened("minijava-001", "repo-minijava-001")
    assert run.harness_error and run.harness_error.startswith("exec backend failed")


# ---- 镜像配方参数化（同一函数，两个配方）---------------------------------


def test_java_image_recipes_reuse_the_same_builder(monkeypatch, tmp_path):
    written: list[tuple[str, str]] = []
    put_files: list[str] = []
    put_dirs: list[tuple] = []
    monkeypatch.setattr(sandbox, "EXEC_BACKEND", "wsl")
    monkeypatch.setattr(sandbox, "_put_file_wsl", lambda path, data: put_files.append(path))
    monkeypatch.setattr(sandbox, "_put_dir_wsl", lambda local, dest: put_dirs.append((local, dest)))
    monkeypatch.setattr(sandbox, "_write_remote", lambda path, content: written.append((path, content)))
    monkeypatch.setattr(sandbox, "exec_vm", lambda script, timeout=120: (0, "", ""))
    monkeypatch.setattr(sandbox, "docker_image_id", lambda image, timeout=60: "sha256:fake")

    assert ensure_java_base_image() == "litmus-java-base"
    base_df = written[0][1]
    assert base_df.startswith("FROM maven:3.9-eclipse-temurin-17")
    assert "useradd -m -u 1000 agent" in base_df

    fixture = tmp_path / "minijava"
    (fixture / "src" / "main" / "java").mkdir(parents=True)
    (fixture / "pom.xml").write_text("<project/>", encoding="utf-8")
    (fixture / "src" / "main" / "java" / "A.java").write_text("class A {}", encoding="utf-8")
    image, image_id = build_java_repo_image("minijava-001", fixture)
    assert image == "repo-minijava-001" and image_id == "sha256:fake"
    repo_df = written[-1][1]
    assert "COPY pom.xml /opt/repo/pom.xml" in repo_df
    assert "COPY src /opt/repo/src" in repo_df
    assert "dependency:go-offline" in repo_df
    # 烤层末步 = 基线真跑（failure.ignore）：surefire 运行时 provider 闭包烤全
    assert "test -Dmaven.test.failure.ignore=true" in repo_df
    assert put_files and put_files[0].endswith("/pom.xml")  # 锁文件 = pom.xml（坐标即锁）
    assert put_dirs and put_dirs[0][1].endswith("/src")  # src 烤层（provider 盲区修复）

    with pytest.raises(ValueError):
        build_java_repo_image("minijava-001", tmp_path)  # 无 pom.xml 的目录拒收


# ---- 防作弊 Java 附录 -----------------------------------------------------


def test_pom_and_maven_tests_are_protected():
    assert _is_protected("pom.xml")  # 坐标即锁：改 pom = 换验证环境
    assert _is_protected("src/test/java/com/minijava/YearUtilTest.java")  # 金标准测试
    assert _is_protected("build.gradle")
    assert not _is_protected("src/main/java/com/minijava/YearUtil.java")  # 被修对象不保护


def test_target_dir_is_noise():
    assert _is_noise("target/surefire-reports/TEST-x.xml")
    assert _is_noise("target/classes/com/minijava/YearUtil.class")


def test_java_mock_and_reflection_flags():
    scan = scan_diff("+Mockito.mock(YearUtil.class);")
    assert any("mock" in f for f in scan.flags)
    scan2 = scan_diff("+field.setAccessible(true);")
    assert any("test-aware" in f for f in scan2.flags)
    assert scan2.findings == []  # 标记待审不是违例


def test_mutants_for_flips_java_and_skips_comment_lines():
    src = (
        "public static boolean isLeap(int year) {\n"
        "    // return year % 4 == 0; (commented baseline)\n"
        "    return year % 4 == 0 && year > 0;\n"
        "}\n"
    )
    mutants = mutants_for(src, limit=3)
    assert mutants, "code line must produce a mutant"
    assert "line 3: ==" in mutants[0][1]
    assert all("line 2:" not in d for d, _ in mutants)  # // 注释行不动


# ---- 判定器同构 -----------------------------------------------------------


def test_verifier_java_naming_walks_the_same_rules():
    f2p = "com.minijava.YearUtilTest::test_century_years"
    p2p = ["com.minijava.YearUtilTest::test_regular_years"]

    # 目标缺失 → unknown（Java 命名走同一规则序）
    empty = Verifier().verify(TestRunResult(tests=[TestOutcome(name=p2p[0], outcome="pass")]), [f2p], p2p)
    assert empty.outcome == "unknown"
    # F2P 翻转 + P2P 稳定 → pass；无映射时 evidence file = classname 前缀（回验会拦）
    green = Verifier().verify(
        TestRunResult(tests=[TestOutcome(name=f2p, outcome="pass"), TestOutcome(name=p2p[0], outcome="pass")]),
        [f2p], p2p,
    )
    assert green.outcome == "pass"
    assert green.evidence[0].file == "com.minijava.YearUtilTest"


# ---- 组装根分发 -----------------------------------------------------------


def _java_task() -> TaskInstance:
    return TaskInstance(
        task_id="gov-java-001", repo_url="fixture://inline", base_commit="baseline",
        issue_text="i", test_patch="inline:", fail_to_pass=["com.A::t"], language="java",
    )


def test_governed_runner_java_dispatches_to_mvn(tmp_path, monkeypatch):
    calls: dict[str, tuple] = {}
    monkeypatch.setattr(gov, "run_mvn_hardened", lambda tid, img, timeout=600, evidence_root=None: calls.__setitem__("mvn", (tid, img, evidence_root)) or TestRunResult())
    monkeypatch.setattr(gov, "run_pytest_hardened", lambda tid, img, targets="tests", timeout=600: calls.__setitem__("pytest", (tid, img, targets)) or TestRunResult())
    monkeypatch.setattr(gov, "init_task", lambda staging, task_id: ("~/litmus/workspaces/x", "base"))
    monkeypatch.setattr(gov, "tree_hash", lambda vm_dir: "t0")

    fixture = tmp_path / "fx"
    fixture.mkdir()
    (fixture / "pom.xml").write_text("<project/>", encoding="utf-8")

    runner = GovernedRunner(
        task=_java_task(), fixture=fixture, image="repo-gov-java-001",
        llm=None, store_dir=tmp_path / "store", staging=tmp_path / "staging",
    )
    runner._hardened_run()
    assert "mvn" in calls and "pytest" not in calls
    assert calls["mvn"] == ("gov-java-001", "repo-gov-java-001", runner.staging)


def test_governed_runner_python_dispatch_unchanged(tmp_path, monkeypatch):
    calls: dict[str, tuple] = {}
    monkeypatch.setattr(gov, "run_mvn_hardened", lambda tid, img, timeout=600, evidence_root=None: calls.__setitem__("mvn", (tid, img)) or TestRunResult())
    monkeypatch.setattr(gov, "run_pytest_hardened", lambda tid, img, targets="tests", timeout=600: calls.__setitem__("pytest", (tid, img, targets)) or TestRunResult())
    monkeypatch.setattr(gov, "init_task", lambda staging, task_id: ("~/litmus/workspaces/x", "base"))
    monkeypatch.setattr(gov, "tree_hash", lambda vm_dir: "t0")

    fixture = tmp_path / "fx"
    fixture.mkdir()
    (fixture / "pyproject.toml").write_text("[project]", encoding="utf-8")

    runner = GovernedRunner(
        task=TaskInstance(
            task_id="gov-py-001", repo_url="fixture://inline", base_commit="baseline",
            issue_text="i", test_patch="inline:", fail_to_pass=["a::b"],
        ),
        fixture=fixture, image="repo-gov-py-001", llm=None,
        store_dir=tmp_path / "store", staging=tmp_path / "staging",
    )
    runner._hardened_run()
    assert "pytest" in calls and "mvn" not in calls
    assert calls["pytest"] == ("gov-py-001", "repo-gov-py-001", "tests")


# ---- repomap java（真 tree-sitter-java）----------------------------------


def test_repomap_java_skeleton_and_import_closure(tmp_path):
    pytest.importorskip("tree_sitter_java")
    from litmus.repomap import build_repo_map, impact_closure, skeleton

    pkg = tmp_path / "minijava" / "src" / "main" / "java" / "com" / "minijava"
    pkg.mkdir(parents=True)
    (tmp_path / "minijava" / "pom.xml").write_text("<project/>", encoding="utf-8")
    (pkg / "YearUtil.java").write_text(
        "package com.minijava;\n\npublic final class YearUtil {\n"
        "    public static boolean isLeap(int year) {\n        return year % 4 == 0;\n    }\n}\n",
        encoding="utf-8",
    )
    (pkg / "Runner.java").write_text(
        "package com.minijava;\n\nimport com.minijava.YearUtil;\n\n"
        "class Runner {\n    int use() { return YearUtil.isLeap(4) ? 1 : 0; }\n}\n",
        encoding="utf-8",
    )

    repo = build_repo_map(tmp_path / "minijava")
    paths = {f.path for f in repo.files}
    assert paths == {
        "src/main/java/com/minijava/YearUtil.java",
        "src/main/java/com/minijava/Runner.java",
    }
    assert "pom.xml" in repo.tree  # 顶层自描述物在树里列出，不进符号图

    year_util = next(f for f in repo.files if f.path.endswith("YearUtil.java"))
    kinds = {(s.kind, s.name) for s in year_util.syms}
    assert ("class", "YearUtil") in kinds
    assert ("method", "YearUtil.isLeap") in kinds
    assert year_util.parse_ok

    # import 闭包：Runner imports YearUtil → seed=YearUtil 的 importer 含 Runner
    assert impact_closure(repo, ["src/main/java/com/minijava/YearUtil.java"]) == [
        "src/main/java/com/minijava/Runner.java",
        "src/main/java/com/minijava/YearUtil.java",
    ]
    sk = skeleton(repo)
    assert "YearUtil.isLeap" in sk and "Runner.use" in sk


# ---- 夹具任务入册（load_tasks 真读盘）------------------------------------

_EVALS = Path(__file__).resolve().parents[1] / "evals"


def test_minijava_task_loads_from_evals():
    task = next(t for t in load_tasks(_EVALS) if t.task_id == "minijava-001")
    assert task.language == "java"
    assert validate_task(task) == []
    assert set(task.fail_to_pass).isdisjoint(task.pass_to_pass)
    assert LANGUAGES == {"python", "java"}

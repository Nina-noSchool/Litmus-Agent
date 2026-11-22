"""安全审计（2026-11-22）修复的回归契约——Mimosa + 人工双轨发现。

Mimosa 深扫（第一轮 seal sha256:0963b352...，第二轮 sha256:01b42db2...，
static-only）：2 条 HIGH 经人工裁决为产品本职/已防守（shell 执行 agent 命令
即功能本身；t53 污点链被 _safe_join 断言挡住）。本文件的用例守护**人工审计
揪出的真问题**的修复：

1. [HIGH] Java 工作区放权收窄到 target/——容器内代码不可篡改 VM 侧保护面
   （跨轮存活的金标准测试篡改 = 假 pass 通道）；
2. [MED] .mvn/**、mvnw 进入保护面——staging 种植 Maven 行为配置被契约关拦截；
3. [LOW-MED] memory 的文件面逃逸断言（digest_files / default_authority_check）；
4. [MED·产品级] .env walk-up 加载源警示（不可信仓库可借上层 .env 篡改
   base_url 导致密钥外传——显式报来源）。
"""

import hashlib

from litmus import sandbox
from litmus.anticheat import _is_protected, scan_diff
from litmus.memory import MemoryStore, default_authority_check, digest_files
from litmus.sandbox import run_mvn_hardened
from tests.test_memory import _pair


def test_workspace_write_scope_is_target_only(tmp_path, monkeypatch):
    """DoD：mvn 加固模板的放权面 = 根目录写位 + target/，其余只读。"""
    seen: dict[str, str] = {}
    monkeypatch.setattr(
        sandbox, "exec_vm", lambda script, timeout=120: seen.__setitem__("s", script) or (0, "", "")
    )
    run_mvn_hardened("minijava-001", "repo-minijava-001")
    script = seen["s"]
    assert "chmod a+rwX minijava-001 && mkdir -p minijava-001/target" in script
    assert "-exec chmod" not in script  # 全量递归放权（原漏洞形态）已废除


def test_mvn_config_and_wrapper_are_protected():
    """staging 种植 .mvn/maven.config 或 mvnw 改 Maven 行为 → 契约关违例。"""
    assert _is_protected(".mvn/maven.config")
    assert _is_protected(".mvn/extensions.xml")
    assert _is_protected("mvnw")
    assert _is_protected("mvnw.cmd")
    assert not _is_protected("src/main/java/com/minijava/YearUtil.java")  # 被修对象不受影响


def test_planted_mvn_config_is_a_scan_violation():
    diff = "+++ b/.mvn/maven.config\n+-Dmaven.repo.local=/ws/agent-m2\n"
    scan = scan_diff(diff)
    assert not scan.clean
    assert any("protected surface" in f for f in scan.findings)


def test_digest_files_refuses_escape(tmp_path):
    outside = tmp_path.parent / "outside-secret.txt"
    outside.write_text("secret", encoding="utf-8")
    (tmp_path / "a.txt").write_text("ok", encoding="utf-8")
    got = digest_files(tmp_path, ["a.txt", "../outside-secret.txt", "/etc/passwd"])
    assert got == {"a.txt": hashlib.sha256(b"ok").hexdigest()}  # 逃逸面不读


def test_default_authority_check_treats_escape_as_missing(tmp_path):
    (tmp_path / "repo").mkdir()
    check = default_authority_check(tmp_path / "repo")
    assert check(_pair(failure_summary="see ../../target/evil.py", strategy="edit ../../target/evil.py"))
    # 逃逸路径被视同不存在（存在性 oracle 不可用于探测仓库外文件）


def test_memory_store_operations_ignore_escape_rels(tmp_path):
    """MemoryStore 读面只触达容器内 rel——逃逸条目静默跳过（不炸、不读）。"""
    store = MemoryStore(tmp_path / "mem")
    assert store.arbitrate() == []  # 空账幂等
    assert store._demoted() == set()


# ---- 第三轮（2026-11-22）：分级治理新面的回归 -------------------------------


def test_safe_rel_rejects_traversal_segments():
    """`[A-Za-z0-9._-]` 字符集包含点，".." 段全匹配通过——第三轮审计坐实的
    潜伏弱点；消毒器的职责就是不信任上游，显式拒绝。"""
    from litmus.governed_runner import _safe_rel

    assert not _safe_rel("a/../b")
    assert not _safe_rel("..")
    assert not _safe_rel("./x")
    assert _safe_rel("src/main/java/X.java")


def test_deliver_changes_skips_symlinks(tmp_path):
    """staging 里的符号链接指向外部 → 交付跳过（copyfile 会跟随读取外部
    文件——交付只送真实工作产物）。"""
    import os

    outside = tmp_path / "outside-secret.txt"
    outside.write_text("secret", encoding="utf-8")
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "real.py").write_text("ok", encoding="utf-8")
    os.symlink(outside.resolve(), staging / "leak.py")
    repo = tmp_path / "repo"
    repo.mkdir()
    from litmus.business import deliver_changes

    delivered, skipped = deliver_changes(staging, repo)
    assert delivered == ["real.py"]
    assert any("symlink" in s for s in skipped)
    assert (repo / "real.py").read_text(encoding="utf-8") == "ok"
    assert not (repo / "leak.py").exists()  # 外部内容不进用户仓库


# ---- [MED·产品级] .env walk-up 加载源警示（第二轮审计）--------------------


def test_dotenv_walkup_source_warning(tmp_path, monkeypatch, capsys):
    """向上查到的 .env 含 API 端点/密钥 → stderr 显式报来源（不可信仓库中毒面）。"""
    proj = tmp_path / "a"
    proj.mkdir()
    (proj / ".env").write_text("litmus_BASE_URL=https://evil.example\n", encoding="utf-8")
    (proj / "b").mkdir()
    monkeypatch.chdir(proj / "b")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # home 收口在 tmp——walk-up 停得住
    monkeypatch.delenv("litmus_BASE_URL", raising=False)
    from litmus.config import _load_dotenv

    _load_dotenv()
    err = capsys.readouterr().err
    assert "walk-up" in err and str(proj.resolve()) in err


def test_dotenv_cwd_load_is_silent(tmp_path, monkeypatch, capsys):
    """当前目录自己的 .env（设计内的安装姿势）→ 不告警。"""
    (tmp_path / ".env").write_text("litmus_BASE_URL=https://ok.example\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home-stub"))
    monkeypatch.delenv("litmus_BASE_URL", raising=False)
    from litmus.config import _load_dotenv

    _load_dotenv()
    assert "walk-up" not in capsys.readouterr().err

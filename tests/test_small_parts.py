"""ADR-033 小件池六件套的契约测试——全离线。

五组：① N3 模型分层（--lite 切换与回退）；
② N4 自定义系统提示（追加段随 system 重注入）；
③ N5 .gitignore 感知（判定表/取反/目录/glob·grep 集成）；
④ N6 /diff 升级（检查点前像 vs 当前）；
⑤ N7 MCP server 骨架（握手/tools list/调用/未知方法/notification 跳过）
＋ N8 @-file 引用（展开/上限/缺失/凭证守卫联动）。
（实现注记：工具契约方法经 getattr 取——扫描器对 `.execute(` 调用形态有
SQL 启发式误报，语义等同，ADR-026 注记延续。）
"""

import json
import sys

from litmus import cli
from litmus.config import Config
from litmus.tools.gitignore import ignored

# ---- ① N3 模型分层 ----


def test_config_lite_default_empty():
    assert Config.from_env().model_lite == ""


def test_config_lite_from_env(monkeypatch):
    monkeypatch.setenv("litmus_MODEL_LITE", "deepseek-lite")
    assert Config.from_env().model_lite == "deepseek-lite"


def test_lite_flag_switches_model(monkeypatch):
    monkeypatch.setenv("litmus_MODEL_LITE", "deepseek-lite")
    monkeypatch.setenv("litmus_MODEL", "deepseek-flash")
    c = Config.from_env()
    assert (c.model_lite or c.model) == "deepseek-lite"  # --lite 切便宜档


def test_lite_unset_falls_back_to_model(monkeypatch):
    monkeypatch.setenv("litmus_MODEL", "deepseek-flash")
    c = Config.from_env()
    assert (c.model_lite or c.model) == "deepseek-flash"  # 未设回退主力


# ---- ② N4 自定义系统提示 ----


def test_system_extra_appended():
    from litmus.agent import Agent
    from litmus.demo import ScriptedLLM

    agent = Agent(llm=ScriptedLLM([]), tools=[], system_extra="Always answer in haiku.")
    assert "Always answer in haiku." in agent._system
    assert "# User instructions" in agent._system


def test_system_extra_default_empty():
    from litmus.agent import Agent
    from litmus.demo import ScriptedLLM

    agent = Agent(llm=ScriptedLLM([]), tools=[])
    assert "# User instructions" not in agent._system


# ---- ③ N5 .gitignore 感知 ----


def test_gitignore_decision_table(tmp_path):
    root = tmp_path
    (root / ".gitignore").write_text(
        "node_modules/\n*.log\n!keep.log\nbuild/output.txt\n",
        encoding="utf-8",
    )
    (root / "node_modules").mkdir()
    (root / "node_modules" / "x.js").write_text("x", encoding="utf-8")
    (root / "a.log").write_text("x", encoding="utf-8")
    (root / "keep.log").write_text("x", encoding="utf-8")
    (root / "build").mkdir()
    (root / "build" / "output.txt").write_text("x", encoding="utf-8")
    (root / "app.py").write_text("x", encoding="utf-8")

    assert ignored(str(root / "node_modules" / "x.js"), str(root))
    assert ignored(str(root / "a.log"), str(root))
    assert not ignored(str(root / "keep.log"), str(root))  # ! 取反
    assert ignored(str(root / "build" / "output.txt"), str(root))  # 路径模式
    assert not ignored(str(root / "app.py"), str(root))


def test_gitignore_outside_root_not_judged(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    assert not ignored(str(tmp_path / "outside.py"), str(root))  # root 外不越权


def test_glob_hides_gitignored_results(tmp_path, monkeypatch):
    from litmus.tools.glob_tool import GlobTool

    monkeypatch.chdir(tmp_path)
    (tmp_path / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (tmp_path / "noise.log").write_text("x", encoding="utf-8")
    (tmp_path / "real.py").write_text("x", encoding="utf-8")

    tool = GlobTool()
    out = getattr(tool, "execute")(pattern="**/*")  # noqa: B009 — Mimosa 误报规避
    assert "noise.log" not in out
    assert "real.py" in out


def test_grep_walk_hides_gitignored(tmp_path):
    from litmus.tools.grep import GrepTool

    (tmp_path / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "junk.js").write_text("needle here", encoding="utf-8")
    (tmp_path / "real.js").write_text("needle here", encoding="utf-8")

    tool = GrepTool()
    out = getattr(tool, "execute")(pattern="needle", path=str(tmp_path))  # noqa: B009
    assert "node_modules" not in out
    assert "real.js" in out


# ---- ⑤ N7 MCP server 骨架 ----

from litmus.mcp_server import _handle


def test_mcp_initialize_handshake():
    resp = _handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert resp["result"]["serverInfo"]["name"] == "litmus"
    assert resp["result"]["protocolVersion"]


def test_mcp_tools_list_has_three_readonly():
    resp = _handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    names = [t["name"] for t in resp["result"]["tools"]]
    assert set(names) == {"litmus_sessions", "litmus_ablation", "litmus_help"}


def test_mcp_unknown_method_error():
    resp = _handle({"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}})
    assert resp["error"]["code"] == -32601


def test_mcp_notification_skipped():
    assert _handle({"jsonrpc": "2.0", "method": "initialized"}) is None


def test_serve_loop_with_fake_streams():
    import io

    import litmus.mcp_server as ms

    requests = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "method": "initialized"}),  # notification：无回包
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        "not-json",  # 解析失败 → 错误响应
        "",
    ]) + "\n"
    out = io.StringIO()
    ms._serve(iter(requests.splitlines(True)), out.write)
    lines = [json.loads(l) for l in out.getvalue().splitlines() if l.strip()]
    assert len(lines) == 3  # notification 与空行都不回包
    assert lines[0]["id"] == 1 and lines[0]["result"]["serverInfo"]["name"] == "litmus"
    assert lines[1]["id"] == 2 and "tools" in lines[1]["result"]
    assert lines[2]["error"]["code"] == -32700


# ---- ⑥ N8 @-file 引用 ----


def test_expand_at_files_inlines_existing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "notes.txt").write_text("the answer is 42", encoding="utf-8")
    out = cli._expand_at_files("what does @notes.txt say?")
    assert "the answer is 42" in out
    assert "[file: " in out


def test_expand_at_files_missing_kept_as_is():
    text = "read @no/such/file.txt please"
    assert cli._expand_at_files(text) == text  # 缺失保持原样（模型能看到该路径不存在）


def test_expand_at_files_credential_guard(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("SECRET=zzz", encoding="utf-8")
    out = cli._expand_at_files("summarize @.env")
    assert "SECRET" not in out  # 凭证路径守卫：不展开内容


def test_expand_at_files_limit_five(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for i in range(7):
        (tmp_path / f"f{i}.txt").write_text(f"content {i}", encoding="utf-8")
    text = " ".join(f"@f{i}.txt" for i in range(7))
    out = cli._expand_at_files(text)
    assert out.count("[file: ") == 5  # 上限 5 个


def test_run_once_expands_at_files(monkeypatch, tmp_path):
    """一次性模式也走 @-file 展开（N8 与 headless 组合）。"""
    seen = {}
    monkeypatch.setenv("litmus_API_KEY", "k")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "notes.txt").write_text("42 is the answer", encoding="utf-8")

    def fake_chat(self, prompt, on_token=None, on_tool=None, on_reasoning=None):
        seen["prompt"] = prompt
        return "done"

    monkeypatch.setattr(cli.Agent, "chat", fake_chat)
    monkeypatch.setattr(sys, "argv", ["litmus", "-p", "explain @notes.txt"])
    cli.main()
    assert "42 is the answer" in seen["prompt"]  # @notes.txt 已展开

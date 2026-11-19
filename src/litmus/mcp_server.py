"""N7（ADR-033）：MCP server 骨架——stdio JSON-RPC 2.0 子集。

把 litmus 的只读面暴露给其他 agent。**显式子集声明**：v1 只实现三个方法
（initialize / tools/list / tools/call）；能力协商细节、通知、资源订阅、
 sampling 等完整 MCP 能力标 v2.5——不冒充完整 MCP。

三只读工具（无执行面、无子进程）：
- litmus_sessions   已保存会话列表
- litmus_ablation   消融账本摘要（evals/ablation-results.json 存在时）
- litmus_help       使用说明

协议：stdio 行协议，每行一个 JSON-RPC 2.0 请求；notification（无 id）
跳过不回包；未知方法 -32601；参数无效 -32602；解析失败 -32700。
用法：`python -m litmus.mcp_server`（在 MCP 客户端配置里以 stdio 方式注册）。
"""

import json
import sys
from pathlib import Path

_PROTOCOL_VERSION = "2024-11-05"

_TOOLS = [
    {
        "name": "litmus_sessions",
        "description": "List saved litmus sessions (id, model, saved_at, preview).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "litmus_ablation",
        "description": "Summarize the memory-ablation ledger (units, pass counts, "
        "cost per arm) if evals/ablation-results.json exists.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "litmus_help",
        "description": "Usage notes for the litmus coding agent (REPL commands, "
        "headless mode, verification world).",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

_HELP_TEXT = (
    "litmus: verification-driven coding agent.\n"
    "- REPL: litmus (slash commands /help /diff /plan /tokens /undo)\n"
    "- headless: litmus -p \"task\" [--yes] (exit code 0/1/130)\n"
    "- verification: air-gapped container, three-state verdict (unknown is never a pass)\n"
    "- memory: credentialed memory governance (no-self-echo, tombstones, one-way valve)"
)


def _ablation_summary() -> str:
    """消融账本摘要（账本缺失如实说明——不编造数字）。"""
    path = Path(__file__).resolve().parent.parent.parent / "evals" / "ablation-results.json"
    if not path.is_file():
        return "ablation ledger not found (evals/ablation-results.json missing)"
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return f"ablation ledger unreadable: {e}"
    units = d.get("units", [])
    mem = [u for u in units if u.get("arm") == "mem" and not u.get("error")]
    passes = sum(1 for u in mem if u.get("gate_verdict") == "pass")
    cost = d.get("budget", {}).get("real_total", 0)
    return (
        f"memory ablation: {len(mem)}/{len(units)} valid units, "
        f"gate pass {passes}/{len(mem)}, total cost ¥{cost:.2f} "
        "(comparison baseline: T6.2 ON r1 cold-start ledger)"
    )


def _call_tool(name: str, arguments: dict) -> str:
    if name == "litmus_sessions":
        from .session import list_sessions

        return json.dumps(list_sessions(), ensure_ascii=False, indent=1)
    if name == "litmus_ablation":
        return _ablation_summary()
    if name == "litmus_help":
        return _HELP_TEXT
    raise KeyError(f"unknown tool: {name}")


# ---- JSON-RPC 2.0（子集） ----


def _handle(req: dict) -> dict | None:
    """单请求处理：notification（无 id）→ None；其余返回响应 dict。"""
    method = req.get("method", "")
    rid = req.get("id")
    if rid is None:
        return None  # notification：无 id 不回包（MCP 语义）
    try:
        if method == "initialize":
            result = {
                "protocolVersion": _PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "litmus", "version": "0.1.0"},
            }
        elif method == "tools/list":
            result = {"tools": _TOOLS}
        elif method == "tools/call":
            params = req.get("params") or {}
            name = params.get("name", "")
            text = _call_tool(name, params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": text}], "isError": False}
        else:
            return {
                "jsonrpc": "2.0", "id": rid,
                "error": {"code": -32601, "message": f"method not found: {method}"},
            }
        return {"jsonrpc": "2.0", "id": rid, "result": result}
    except (KeyError, ValueError) as e:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": str(e)}}


def _serve(read, write) -> int:
    """stdio 主循环（read/write 为可迭代的行源/写入器——离线测试可注入）。"""
    for line in read:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            write(json.dumps({
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32700, "message": "parse error"},
            }) + "\n")
            continue
        resp = _handle(req)
        if resp is not None:
            write(json.dumps(resp, ensure_ascii=False) + "\n")
    return 0


def main() -> int:
    """stdio 入口：MCP 客户端以 stdio 方式拉起本进程。"""
    return _serve(sys.stdin, lambda s: sys.stdout.write(s))


if __name__ == "__main__":
    sys.exit(main())

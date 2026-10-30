"""MCP stdio 客户端，只实现 agent 真正会用到的那一小片协议。

服务端配置在 ~/.litmus/mcp.json：

    {"mcpServers": {"fs": {"command": "npx", "args": ["-y", "some-fs-server", "/tmp"]}}}

每个服务端是一个子进程，讲 JSON-RPC 2.0，逐行消息走 stdin/stdout。
启动时握手（`initialize`）、拉取 `tools/list`，每个远程工具以
`mcp__<server>__<tool>` 之名并入 agent，因此授权、钩子与主循环
完全按内置工具对待它。服务端挂起或死亡只会让那一次调用以普通错误字符串
失败，绝不杀死循环。
/mcp 命令显示各服务端状态，并可手动重连已死的那个。
"""

import atexit
import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path

from . import __version__
from .tools.base import Tool

log = logging.getLogger(__name__)

CONFIG_FILE = Path.home() / ".litmus" / "mcp.json"
PROTOCOL_VERSION = "2025-06-18"
INIT_TIMEOUT = 15  # 启动时 initialize + tools/list 的秒数上限
CALL_TIMEOUT = 60  # 单次 tools/call 的秒数上限


class MCPError(RuntimeError):
    """与某个服务端通信时的传输或协议故障。"""


# MCPClient: 一个 stdio 服务端进程——握手、列工具、调用、关闭都经它
class MCPClient:
    """一个 stdio 服务端进程：握手、列出工具、调用、关闭。

    守护线程独占 stdout，并按请求 id 停放每个响应；这样并行工具执行
    发起的调用能各自对上回包；写锁保证两个线程的请求
    不会在 stdin 上交错。
    """

    # __init__: 记录服务端配置并立即启动握手进程
    def __init__(self, name: str, command: str, args: list = (), env: dict | None = None):
        self.name = name
        self.call_timeout = CALL_TIMEOUT
        self._command = command
        self._args = args
        self._env = env
        self._next_id = 0
        self._dead: MCPError | None = None
        self._responses: dict[int, dict] = {}
        self._cond = threading.Condition()
        self._write_lock = threading.Lock()
        self._start()

    # _start: 启动 stdio 子进程并完成 initialize/tools/list 握手
    def _start(self):
        """启动服务端进程并完成启动握手。"""
        self._proc = subprocess.Popen(
            [self._command, *self._args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env={**os.environ, **(self._env or {})},  # 服务端继承用户环境，配置可覆盖
            encoding="utf-8",
            errors="replace",
            bufsize=1,  # 行缓冲：传输层是换行分隔的 JSON
        )
        threading.Thread(target=self._read_loop, args=(self._proc,), daemon=True).start()
        with self._cond:
            self._dead = None  # 新进程从干净状态开始
            self._responses.clear()
        try:
            self._request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "litmus", "version": __version__},
            }, INIT_TIMEOUT)
            self._notify("notifications/initialized")
            listed = self._request("tools/list", {}, INIT_TIMEOUT)
            self.tools = [MCPTool(self, t) for t in listed.get("tools", [])]
        except BaseException:
            self.close()  # 只启动了一半的服务端绝不能泄漏
            raise

    # error: 只读属性，返回服务端死因，健康时为 None
    @property
    def error(self) -> MCPError | None:
        """服务端的死因；健康时为 None。"""
        return self._dead

    # reconnect: 关闭后重新起服务端进程并重做握手
    def reconnect(self):
        """为一个已死或挂起的服务端起新进程，并重做握手。
        agent 手里那些 mcp__ 工具都经由本客户端路由，
        所以握手一落地它们就恢复可用。"""
        self.close()
        try:
            self._start()
        except (MCPError, OSError) as e:
            with self._cond:
                self._dead = e if isinstance(e, MCPError) else MCPError(str(e))
            raise

    # call_tool: 调用远程工具，提取文本内容返回，出错抛 MCPError
    def call_tool(self, tool_name: str, arguments: dict) -> str:
        """调用一个远程工具，返回它的文本内容。"""
        result = self._request(
            "tools/call", {"name": tool_name, "arguments": arguments}, self.call_timeout
        )
        text = "\n".join(
            part.get("text", "")
            for part in result.get("content", [])
            if part.get("type") == "text"
        )
        if result.get("isError"):
            raise MCPError(text or f"{tool_name} reported an error")
        return text or json.dumps(result)  # 非文本内容：把原始结果直接交给模型

    # close: 关闭服务端进程，可安全重复调用
    def close(self):
        """关闭服务端。可安全重复调用。"""
        if self._proc.poll() is not None:
            return
        try:
            self._proc.stdin.close()
        except OSError:
            pass
        self._proc.terminate()
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._proc.kill()

    # _notify: 发送一条无回包的 JSON-RPC 通知
    def _notify(self, method: str):
        try:
            self._write({"jsonrpc": "2.0", "method": method, "params": {}})
        except MCPError:
            pass  # 通知没有回包可丢；下一个请求自然会撞上死掉的服务端

    # _request: 发请求并等待对应 id 的回包，超时或服务端死亡即抛错
    def _request(self, method: str, params: dict, timeout: float) -> dict:
        with self._cond:
            if self._dead is not None:
                raise self._dead
            self._next_id += 1
            req_id = self._next_id
        self._write({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        with self._cond:
            while req_id not in self._responses:
                if self._dead is not None:
                    raise self._dead
                left = deadline - time.monotonic()
                if left <= 0:
                    raise MCPError(f"MCP server {self.name!r} gave no answer to {method} in {timeout:g}s")
                self._cond.wait(left)
            msg = self._responses.pop(req_id)
        if "error" in msg:
            raise MCPError(f"MCP server {self.name!r} rejected {method}: {msg['error'].get('message', msg['error'])}")
        return msg.get("result", {})

    # _write: 以写锁保护向子进程 stdin 写一行 JSON
    def _write(self, msg: dict):
        try:
            with self._write_lock:
                self._proc.stdin.write(json.dumps(msg) + "\n")
                self._proc.stdin.flush()
        except OSError as e:
            raise MCPError(f"MCP server {self.name!r} is not writable: {e}") from e

    # _read_loop: 守护线程逐行读 stdout，把响应按 id 停放并唤醒等待者
    def _read_loop(self, proc: subprocess.Popen):
        try:
            for line in proc.stdout:
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    log.warning("MCP server %r sent a non-JSON line, skipped", self.name)
                    continue
                if "id" not in msg:
                    continue  # 服务端通知：这里不需要应答
                with self._cond:
                    self._responses[msg["id"]] = msg
                    self._cond.notify_all()
        except (OSError, ValueError):
            pass
        with self._cond:
            # stdout 关闭意味着服务端彻底没了；重连之前留下的读线程
            # 不能把新进程标记成死的
            if proc is self._proc and self._dead is None:
                self._dead = MCPError(f"MCP server {self.name!r} exited")
            self._cond.notify_all()


class MCPTool(Tool):
    """活在 MCP 服务端里的工具，以 mcp__ 前缀注册，因此永不与内置工具撞名。
    其副作用未知，故不列入 Permission.READ_ONLY，而是像任何变更类工具一样
    先过授权闸门。
    """

    # __init__: 把远程工具封装为本地 Tool，以 mcp__ 前缀命名避免撞名
    def __init__(self, client: MCPClient, spec: dict):
        self._client = client
        self._remote_name = spec["name"]
        self.name = f"mcp__{client.name}__{spec['name']}"
        self.description = spec.get("description") or ""
        self.parameters = spec.get("inputSchema") or {"type": "object", "properties": {}}

    # execute: 委托给底层客户端调用远程工具
    def execute(self, **kwargs) -> str:
        return self._client.call_tool(self._remote_name, kwargs)


_live_clients: list[MCPClient] = []


# load_mcp_tools: 启动所有已配置服务端并收集其远程工具
def load_mcp_tools(path: Path = CONFIG_FILE) -> list[Tool]:
    """启动已配置的服务端并返回其工具。文件不存在即无 MCP；
    文件损坏或某个服务端起不来，只给一条明确警告，
    agent 带着已加载的部分照常运行。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (json.JSONDecodeError, OSError) as e:
        log.warning("ignoring %s: %s", path, e)
        return []
    tools: list[Tool] = []
    for name, spec in (data.get("mcpServers") or {}).items():
        try:
            client = MCPClient(name, spec["command"], spec.get("args", []), spec.get("env"))
        except (MCPError, OSError, KeyError, TypeError) as e:
            log.warning("MCP server %r skipped: %s", name, e)
            continue
        _live_clients.append(client)
        tools.extend(client.tools)
    return tools


# _shutdown: 进程退出时关闭所有存活的服务端客户端
@atexit.register
def _shutdown():
    for client in _live_clients:
        client.close()
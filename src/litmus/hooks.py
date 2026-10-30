"""工具调用前后的用户 shell 钩子，取自 Claude Code 的 hooks 并做蒸馏。

钩子定义在 ~/.litmus/hooks.json：

    {"PreToolUse":  [{"matcher": "bash", "command": "..."}],
     "PostToolUse": [{"matcher": "*",    "command": "..."}]}

每个钩子是一条 shell 命令，工具调用以 JSON 从 stdin 喂给它。pre 钩子
用退出码 2 否决该调用，其 stderr 作为理由回给模型。post 钩子只观察已完成的
调用。钩子报错或挂起会被跳过并记一条警告：钩子辅助循环，
绝不允许杀掉循环。
"""

import json
import logging
import subprocess
from pathlib import Path

from .shell import run_shell

log = logging.getLogger(__name__)

HOOKS_FILE = Path.home() / ".litmus" / "hooks.json"
TIMEOUT = 10  # 秒；卡住的钩子不能把 agent 也卡住


class Hooks:
    """按工具名匹配的 pre / post shell 命令。"""

    # __init__: 保存 pre/post 钩子列表
    def __init__(self, pre: list[dict], post: list[dict]):
        self.pre = pre
        self.post = post

    # __bool__: 有任一钩子即视为真，供"是否配置了钩子"判断
    def __bool__(self):
        return bool(self.pre or self.post)

    # run_pre: 触发匹配的 PreToolUse 钩子，返回字符串即否决调用
    def run_pre(self, tool_name: str, tool_input: dict) -> str | None:
        """触发匹配的 PreToolUse 钩子。返回字符串即否决该调用，
        并作为工具结果给模型；返回 None 表示放行。"""
        payload = {"tool_name": tool_name, "tool_input": tool_input}
        for hook in self.pre:
            out = _fire(hook, payload)
            if out is not None and out.returncode == 2:
                reason = out.stderr.strip() or "no reason given"
                return "Blocked by hook: " + reason
        return None

    # run_post: 触发匹配的 PostToolUse 钩子，只观察不拦截
    def run_post(self, tool_name: str, tool_input: dict, result: str):
        """PostToolUse 钩子只观察已完成的调用，永不拦截。"""
        payload = {"tool_name": tool_name, "tool_input": tool_input, "tool_response": result}
        for hook in self.post:
            _fire(hook, payload)


# load_hooks: 读取 hooks.json 文件并组装成 Hooks 对象
def load_hooks(path: Path = HOOKS_FILE) -> Hooks:
    """读取 hooks.json。文件不存在即无钩子；文件损坏则给一条
    明确的警告，其余照常忽略。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Hooks([], [])
    except (json.JSONDecodeError, OSError) as e:
        log.warning("ignoring %s: %s", path, e)
        return Hooks([], [])
    pre = [h for h in data.get("PreToolUse", []) if h.get("command")]
    post = [h for h in data.get("PostToolUse", []) if h.get("command")]
    return Hooks(pre, post)


# _fire: 匹配到则执行单条钩子命令，payload 以 JSON 经 stdin 传入
def _fire(hook: dict, payload: dict):
    """若匹配器命中（工具名精确相等或 "*"）就执行钩子，payload 以
    JSON 从 stdin 传入。返回 None 表示未匹配或执行失败被跳过。"""
    matcher = hook.get("matcher", "")
    if matcher not in ("", "*", payload["tool_name"]):
        return None
    try:
        proc = run_shell(
            hook["command"], check=False, input=json.dumps(payload),
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        log.warning("hook skipped (%s): %s", e.__class__.__name__, hook["command"])
        return None
    if proc.returncode not in (0, 2):
        log.warning("hook exited %d, skipped: %s", proc.returncode, hook["command"])
        return None
    return proc
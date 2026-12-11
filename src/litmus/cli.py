"""交互式 REPL——面向用户的终端界面。"""

import argparse
import difflib
import os
import re
import subprocess
import sys
from pathlib import Path

from prompt_toolkit import prompt as pt_prompt
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel

from . import __version__
from .agent import Agent
from .config import Config
from .guards import is_credential_path
from .hooks import load_hooks
from .llm import LLM, LiteLLM
from .mcp import load_mcp_tools
from .permissions import COMMAND_STORE, LEGACY_STORE, Permission
from .projectrules import load_project_rules
from .session import list_sessions, load_session, save_session
from .skills import discovered_skills, render_index
from .tools import ALL_TOOLS

console = Console()
err_console = Console(stderr=True)

# N8（ADR-033）：@-file 引用——@token 展开为文件内容块。
# 用户主动引用自己指的文件：信任级高于网页，但仍限量（≤5 个、各 ≤2000 字符）；
# 凭证路径守卫（ADR-030③）同样适用——@.env 一样被拒。
_AT_RE = re.compile(r"(?<![\w@])@([A-Za-z0-9_./\\-]+)")

# 启动画面字标（静态常量，避免引入 pyfiglet 依赖；48 列宽，ANSI Shadow 风格）
_LOGO = (
    "██╗     ██╗████████╗███╗   ███╗██╗   ██╗███████╗",
    "██║     ██║╚══██╔══╝████╗ ████║██║   ██║██╔════╝",
    "██║     ██║   ██║   ██╔████╔██║██║   ██║███████╗",
    "██║     ██║   ██║   ██║╚██╔╝██║██║   ██║╚════██║",
    "███████╗██║   ██║   ██║ ╚═╝ ██║╚██████╔╝███████║",
    "╚══════╝╚═╝   ╚═╝   ╚═╝     ╚═╝ ╚═════╝ ╚══════╝",
)


# _parse_args: 解析命令行参数，返回 argparse 的结果
def _parse_args():
    p = argparse.ArgumentParser(
        prog="litmus",
        description="Minimal AI coding agent. Works with any OpenAI-compatible LLM.",
    )
    p.add_argument("-m", "--model", help="Model name (default: $litmus_MODEL or gpt-5.5)")
    p.add_argument("--lite", action="store_true",
                   help="Use the cheaper tier model ($litmus_MODEL_LITE) for this run (ADR-033①)")
    p.add_argument("--append-system-prompt", metavar="TEXT",
                   help="Extra instructions appended to the system prompt (N4)")
    p.add_argument("--base-url", help="API base URL (default: $OPENAI_BASE_URL)")
    p.add_argument("--api-key", help="API key (default: $OPENAI_API_KEY)")
    p.add_argument("-p", "--prompt", help="One-shot prompt (non-interactive mode)")
    p.add_argument("--raw", action="store_true",
                   help="Skip the governance layer (ungoverned run; banner notes completion is NOT verified)")
    p.add_argument("--yes", action="store_true", help="Auto-approve every tool call (for scripts and CI)")
    p.add_argument("--demo", action="store_true", help="Run the offline scripted demo (no API key needed)")
    p.add_argument("-r", "--resume", metavar="ID", help="Resume a saved session")
    p.add_argument("--max-rounds", type=int, metavar="N",
                   help="Cap tool-call rounds (default: 50)")
    p.add_argument("--max-time", type=float, metavar="SECONDS",
                   help="Cap wall-clock session time in seconds (default: no limit)")
    p.add_argument("--max-cost", type=float, metavar="USD",
                   help="Cap estimated model spend in USD (default: no limit)")
    p.add_argument("-v", "--version", action="version", version=f"%(prog)s {__version__}")
    return p.parse_args()


# main: 程序入口，解析参数、装配 agent，并按模式分发到一次性/REPL/演示
def main():
    # 解析命令行参数（模型、key、模式开关等）
    args = _parse_args()

    # 演示模式优先：离线跑一遍脚本化演示，直接退出（无需 API key）
    if args.demo:
        from .demo import run_demo
        raise SystemExit(run_demo())

    # 从环境变量构建配置：OPENAI_API_KEY / litmus_MODEL / OPENAI_BASE_URL 等
    config = Config.from_env()

    # 命令行参数覆盖环境变量（显式传入的优先级最高）
    if args.model:
        config.model = args.model
    if args.base_url:
        config.base_url = args.base_url
    if args.api_key:
        config.api_key = args.api_key
    # N3 模型分层（run 级）：--lite 切便宜档（litmus_MODEL_LITE），未设回退主力
    if args.lite:
        config.model = config.model_lite or config.model

    # 校验 key：三种 provider 的来源都没有 key 就提示并退出
    if not config.api_key:
        console.print("[red bold]No API key found.[/]")
        console.print(
            "Set one of: OPENAI_API_KEY, DEEPSEEK_API_KEY, or litmus_API_KEY\n"
            "\nExamples:\n"
            "  # OpenAI\n"
            "  export OPENAI_API_KEY=sk-...\n"
            "\n"
            "  # DeepSeek\n"
            "  export OPENAI_API_KEY=sk-... OPENAI_BASE_URL=https://api.deepseek.com\n"
            "\n"
            "  # Ollama (local)\n"
            "  export OPENAI_API_KEY=ollama OPENAI_BASE_URL=http://localhost:11434/v1 litmus_MODEL=qwen2.5-coder\n"
        )
        sys.exit(1)

    # 按 provider 选择底层模型封装：litellm 用其适配层，否则用默认 LLM（OpenAI 兼容）
    llm_cls = LiteLLM if config.provider == "litellm" else LLM
    # 构造模型客户端：携带模型名、key、地址、采样参数
    llm = llm_cls(
        model=config.model,
        api_key=config.api_key,
        base_url=config.base_url,
        temperature=config.temperature,
        max_tokens=config.max_tokens,
    )
    # 授权层：REPL 里逐个询问；一次性模式直接拒绝；--yes 全部跳过。
    # "总是允许"只活在本会话（不落盘——工具名级授权不该跨重启存活）
    if args.yes:
        permission = Permission(allow_all=True)
    elif args.prompt:
        permission = Permission()
    else:
        permission = Permission(ask=_ask_permission, command_store=COMMAND_STORE)
    # 组装最终的 agent：注入模型、全部工具 + MCP 工具、上下文上限、授权层与 hooks
    agent = Agent(
        llm=llm,
        tools=[*ALL_TOOLS, *load_mcp_tools()],
        max_context_tokens=config.max_context_tokens,
        permission=permission,
        hooks=load_hooks(),
        system_extra=getattr(args, "append_system_prompt", "") or "",
        skill_index=render_index(discovered_skills()),
        project_rules=load_project_rules(),
        max_rounds=args.max_rounds if args.max_rounds is not None else 50,
        max_time=args.max_time,
        max_cost=args.max_cost,
    )

    # 恢复已保存的会话：把上次的 messages 与模型塞回 agent，实现续聊
    if args.resume:
        loaded = load_session(args.resume)
        if loaded:
            agent.messages, loaded_model = loaded
            # 未被命令行覆盖时，从会话里恢复模型
            if not args.model:
                agent.llm.model = loaded_model
                config.model = loaded_model
            console.print(f"[green]Resumed session: {args.resume} (model: {agent.llm.model})[/green]")
        else:
            # 指定的会话 id 不存在：报错并退出
            console.print(f"[red]Session '{args.resume}' not found.[/red]")
            sys.exit(1)

    # 一次性模式（-p）：分级治理（ADR-036）——默认治理接管，--raw 显式逃逸
    if args.prompt:
        code = _dispatch_prompt(agent, args)
        if code is not None:
            raise SystemExit(code)
        return

    # 交互式 REPL：默认路径，进入循环与用户持续对话
    _repl(agent, config)


# _dispatch_prompt: -p 分发（ADR-036 W3）——治理接管优先，不可用显式降级
def _dispatch_prompt(agent: Agent, args) -> int | None:
    """headless 的分级治理入口。

    默认 = 全治理（人不在场的场景假成功危害最大，审计 2026-11-22 裁决）；
    --raw = 显式逃逸（横幅明示）；治理不可用（无可验证面 / Docker 缺位）=
    横幅 + 裸模式降级——绝不静默假装验证过。返回退出码；None = 已降级、
    由裸模式决定退出码。
    """
    if getattr(args, "raw", False):
        console.print("[yellow]--raw: governance layer skipped — completion claims are NOT verified[/yellow]")
        _run_once(agent, args.prompt)
        return None
    from .business import run_headless

    code = run_headless(args.prompt, cwd=Path.cwd(), llm=agent.llm)
    if code is None:
        console.print("[yellow]falling back to raw mode (completion NOT verified)[/yellow]")
        _run_once(agent, args.prompt)
        return None
    # token 报账对齐 _run_once 的纯文本口径（CI 可解析）
    p = agent.llm.total_prompt_tokens
    c = agent.llm.total_completion_tokens
    print(f"[tokens] {p} prompt + {c} completion = {p + c} total")
    return code


# _ask_permission: 在 REPL 里向用户询问工具授权，返回 once/always/command/deny
def _ask_permission(tool_name: str, arguments: dict) -> str:
    """REPL 授权提示。除了明确的 yes，其它一律当作拒绝。
    bash 多一档 [c]：把这条命令存成落盘前缀规则（其余工具没有
    "命令"概念，[c] 不显示）。"""
    console.print(f"\n[bold yellow]permission requested:[/] [cyan]{tool_name}[/cyan]({_brief(arguments)})")
    options = "  [y] allow once  [a] always allow this tool (this session)"
    if tool_name == "bash":
        options += "  [c] always allow this command (saved to disk)"
    options += "  [n] deny: "
    try:
        answer = pt_prompt(options).strip().lower()
    except (EOFError, KeyboardInterrupt):
        console.print("[dim]denied[/dim]")
        return "deny"
    if answer in ("y", "yes"):
        return "once"
    if answer in ("a", "always"):
        return "always"
    if answer in ("c", "command") and tool_name == "bash":
        return "command"
    return "deny"


# _run_once: 非交互模式，跑一次提示就退出
def _run_once(agent: Agent, prompt: str):
    """非交互模式：跑一次提示就退出。"""
    perm = agent.permission
    if perm is not None and perm.ask is None and not perm.allow_all:
        console.print("[dim]one-shot mode: mutating tools are refused unless you pass --yes[/dim]")

    # on_token: 逐 token 回调，实时打印到 stdout
    def on_token(tok):
        print(tok, end="", flush=True)

    # on_tool: 工具调用开始时的回调，实时打印调用名与参数摘要
    def on_tool(name, kwargs):
        console.print(f"\n[dim]> {name}({_brief(kwargs)})[/dim]")

    # on_reasoning: 思考过程走 stderr，stdout 只剩纯答案
    def on_reasoning(tok):
        err_console.print(f"[dim]{tok}[/dim]", end="")

    try:
        agent.chat(_expand_at_files(prompt), on_token=on_token, on_tool=on_tool, on_reasoning=on_reasoning)
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted.[/yellow]")
        sys.exit(130)
    except Exception as e:  # noqa: BLE001
        # 一次性模式：把错误打出来，并以非零码退出
        console.print(f"\n[red]Error: {e}[/red]")
        sys.exit(1)
    print()
    # headless 也报账：一次性模式结束时打印 token 用量与估算费用（纯文本，
    # CI 可解析——无 rich 标记；REPL 里的对应物是 /tokens）
    p = agent.llm.total_prompt_tokens
    c = agent.llm.total_completion_tokens
    line = f"[tokens] {p} prompt + {c} completion = {p + c} total"
    cost = agent.llm.estimated_cost
    if cost is not None:
        line += f"  (~${cost:.4f})"
    print(line)


# _print_welcome: REPL 启动画面——字标 + 一句主张 + 运行时状态栏 + 使用提示
def _print_welcome(agent: Agent, config: Config, mode: str) -> None:
    """纯文字启动画面：字标与主张入框，状态栏与使用提示出框（参照终端 agent 惯例）。"""
    body = "\n".join(_LOGO)
    body += "\n\n[bold]verify first.[/] evidence, not self-report."
    body += "\nagent 说「修好了」，必须拿得出证据"
    console.print(Panel(body, border_style="blue"))
    mcp_count = sum(1 for t in agent.tools if t.name.startswith("mcp__"))
    branch = ""
    try:
        r = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                           capture_output=True, text=True, timeout=3, check=False)
        if r.returncode == 0:
            branch = r.stdout.strip()
    except OSError:
        branch = ""

    def kv(key: str, value: str) -> str:
        return f"[dim]{key:<11}[/]{value}"

    console.print(kv("WORKSPACE", os.getcwd()))
    base = f"  ({config.base_url})" if config.base_url else ""
    console.print(kv("MODEL", config.model + base))
    console.print(kv("APPROVAL", mode))
    if branch:
        console.print(kv("BRANCH", branch))
    if agent.hooks:
        console.print(kv("HOOKS", f"{len(agent.hooks.pre)} pre / {len(agent.hooks.post)} post"))
    console.print(kv("MCP", f"{mcp_count} tools" if mcp_count else "none"))
    console.print(f"[dim]litmus v{__version__}[/]")
    console.print(
        "Type [bold]/help[/bold] for commands, [bold]Ctrl+C[/bold] to cancel, [bold]quit[/bold] to exit."
    )


# _repl: 交互式终端主循环，读输入 → 处理斜杠命令 → 驱动 agent
def _repl(agent: Agent, config: Config):
    """交互式 read-eval-print 循环：读取用户输入，交给 agent 执行，再回到读取，直到退出。"""
    # 根据 agent 权限决定权限模式的展示文案：允许全部调用则为自动批准，否则为可变工具前先询问
    perm = agent.permission
    mode = "auto-approve every tool call (--yes)" if (perm and perm.allow_all) else "ask before mutating tools"
    # 打印启动画面：字标 + 主张 + 运行时状态栏 + 使用提示
    _print_welcome(agent, config, mode)

    # 历史记录保存到用户主目录下的 ~/.litmus_history 文件，跨会话复用
    hist_path = os.path.expanduser("~/.litmus_history")
    history = FileHistory(hist_path)

    # 自动 journaling（ADR-027 补遗）：每轮对话结束静默存档——进程被杀最多
    # 丢最后一轮。同一会话固定同一个流（同 sid 追加 history_replaced，重放
    # 折叠收敛到最新状态）；失败降级为一次性提示，绝不打断 REPL。
    journal_sid: str | None = None
    journal_warned = False

    # Enter 提交，Esc+Enter 插入换行（便于粘贴代码块等）
    kb = KeyBindings()

    # 注册按键 Enter：提交当前输入（触发校验并交由 prompt 处理）
    @kb.add("enter")
    # _submit: 按键 Enter 时提交当前输入
    def _submit(event):
        event.current_buffer.validate_and_handle()

    # 注册按键组合 Esc+Enter：仅插入换行并不提交，便于多行/代码块输入
    @kb.add("escape", "enter")
    # _newline: 按 Esc+Enter 时插入换行而非提交，便于粘贴多行代码
    def _newline(event):
        event.current_buffer.insert_text("\n")

    # 主循环：持续读取一行/多行输入，遇到 Ctrl+C 或 EOF 时退出
    while True:
        try:
            # 带历史记录与多行支持的提示输入：plan 模式下提示词前面加 "(plan)" 标识
            user_input = pt_prompt(
                "You (plan) > " if agent.plan_mode else "You > ",
                history=history,
                multiline=True,
                key_bindings=kb,
                prompt_continuation="...  ",
            ).strip()
        except (EOFError, KeyboardInterrupt):
            # Ctrl+C / Ctrl+D：打出告别语并结束循环
            console.print("\nBye!")
            break

        if not user_input:
            # 输入为空（回车）则跳过，继续下一次读取
            continue

        # 内置斜杠命令
        # 退出命令：quit / exit 及其加斜杠的变体均直接跳出循环
        if user_input.lower() in ("quit", "exit", "/quit", "/exit"):
            break
        if user_input == "/help":
            # 查看帮助信息
            _show_help()
            continue
        if user_input == "/reset":
            # 清空当前会话上下文
            agent.reset()
            console.print("[yellow]Conversation reset.[/yellow]")
            continue
        if user_input == "/plan":
            # 切换计划模式：只读调查后给出方案，不直接改动
            agent.plan_mode = not agent.plan_mode
            if agent.plan_mode:
                console.print(
                    "[yellow]Plan mode on.[/yellow] The agent can look but not touch: it will "
                    "investigate read-only and present a plan. Type [bold]approve[/bold] to "
                    "accept the plan, or [bold]/plan[/bold] again to exit."
                )
            else:
                console.print("[yellow]Plan mode off.[/yellow]")
            continue
        if agent.plan_mode and user_input.lower() in ("approve", "/approve"):
            # 处于计划模式且用户输入 approve：退出计划模式并转为执行
            agent.plan_mode = False
            console.print("[yellow]Plan mode off.[/yellow]")
            user_input = "approve"  # 这个「批准」本身会发给模型，由它继续执行
        if user_input == "/tokens":
            # 统计并打印本次会话的 token 用量与估算费用
            p = agent.llm.total_prompt_tokens
            c = agent.llm.total_completion_tokens
            line = f"Tokens: [cyan]{p}[/cyan] prompt + [cyan]{c}[/cyan] completion = [bold]{p+c}[/bold] total"
            cost = agent.llm.estimated_cost
            if cost is not None:
                line += f"  (~${cost:.4f})"
            console.print(line)
            continue
        if user_input == "/model" or user_input.startswith("/model "):
            # 切换模型：带参数则动态切换，否则仅显示当前模型
            new_model = user_input[7:].strip() if user_input.startswith("/model ") else ""
            if new_model:
                agent.llm.model = new_model
                config.model = new_model
                console.print(f"Switched to [cyan]{new_model}[/cyan]")
            else:
                console.print(f"Current model: [cyan]{config.model}[/cyan]")
            continue
        if user_input == "/compact":
            # 压缩上下文以节省 token，并显示压缩前后的大小对比
            from .context import estimate_tokens
            before = estimate_tokens(agent.messages)
            compressed = agent.context.maybe_compress(agent.messages, agent.llm)
            after = estimate_tokens(agent.messages)
            if compressed:
                console.print(f"[green]Compressed: {before} → {after} tokens ({len(agent.messages)} messages)[/green]")
            else:
                console.print(f"[dim]Nothing to compress ({before} tokens, {len(agent.messages)} messages)[/dim]")
            continue
        if user_input == "/save":
            # 保存当前会话并提示恢复方式
            sid = save_session(agent.messages, config.model)
            console.print(f"[green]Session saved: {sid}[/green]")
            console.print(f"Resume with: litmus -r {sid}")
            continue
        if user_input == "/diff" or user_input.startswith("/diff "):
            # N6：无参 = 文件列表（现状）；/diff <n> = 第 n 个改动文件的统一 diff
            from .tools.edit import _changed_files
            arg = user_input[5:].strip()
            if not arg:
                if not _changed_files:
                    console.print("[dim]No files modified this session.[/dim]")
                else:
                    console.print(f"[bold]Files modified this session ({len(_changed_files)}):[/bold]")
                    for i, f in enumerate(sorted(_changed_files), 1):
                        console.print(f"  [cyan]{i}. {f}[/cyan]  — /diff {i} for the unified diff")
                continue
            try:
                idx = int(arg) - 1
                target = sorted(_changed_files)[idx]
            except (ValueError, IndexError):
                target = arg  # 也接受直接给路径
            diff_lines = _diff_one(target)[:200]
            if not diff_lines:
                console.print("[dim]No differences found (no checkpoint or git diff for it).[/dim]")
            else:
                for line in diff_lines:
                    style = ("green" if line.startswith("+") and not line.startswith("+++")
                             else "red" if line.startswith("-") and not line.startswith("---")
                             else "dim" if line.startswith("@@") else None)
                    console.print(line, style=style, markup=False, highlight=False)
            continue
        if user_input == "/undo":
            # 撤销最近一次修改类操作，并提示剩余可撤销数量
            from .checkpoints import pending, undo
            console.print(undo())
            left = pending()
            if left:
                console.print(f"[dim]{left} more checkpoint(s) on the stack.[/dim]")
            continue
        if user_input == "/sessions":
            # 列出所有已保存的历史会话
            sessions = list_sessions()
            if not sessions:
                console.print("[dim]No saved sessions.[/dim]")
            else:
                for s in sessions:
                    console.print(f"  [cyan]{s['id']}[/cyan] ({s['model']}, {s['saved_at']}) {s['preview']}")
            continue
        if user_input == "/mcp" or user_input.startswith("/mcp "):
            # 查看/管理 MCP 服务器
            _mcp(user_input[4:].strip())
            continue
        if user_input == "/skill" or user_input.startswith("/skill "):
            # ADR-040：手动把 skill 正文注入对话，效果等同于模型调 load_skill
            name = user_input[6:].strip()
            tool = agent._tool_by_name.get("load_skill")
            if not name:
                names = ", ".join(getattr(tool, "names", [])) or "(none)"
                console.print(f"usage: /skill <name>  available: {names}")
            elif tool is None:
                console.print("[yellow]load_skill tool is not registered.[/yellow]")
            else:
                result = tool.execute(name=name)
                if result.startswith("Error:"):
                    console.print(f"[yellow]{result}[/yellow]")
                else:
                    agent.messages.append({"role": "user", "content": result})
                    console.print(f"[green]Loaded skill: {name}[/green]")
            continue
        if user_input == "/task" or user_input.startswith("/task "):
            # ADR-036 W4：REPL 的治理升级动词——一句话任务交治理管线
            # （断网容器真跑 + 三态裁决 + 防作弊 + 回滚证明），REPL 其余
            # 对话保持轻形态
            prompt = user_input[5:].strip()
            if not prompt:
                console.print("[yellow]usage: /task <one-line task>[/yellow]")
                continue
            from .business import run_headless

            code = run_headless(prompt, cwd=Path.cwd(), llm=agent.llm)
            if code is None:
                console.print("[yellow]governance unavailable (see banner above) — continue chatting with me directly[/yellow]")
            else:
                console.print(f"[cyan]governed task finished, exit {code}[/cyan]")
            continue

        if user_input == "/permissions" or user_input.startswith("/permissions "):
            # 授权台账：会话级工具授权 + 落盘的命令级规则（窄授权）+ 遗留文件检查
            perm = agent.permission
            arg = user_input[12:].strip()
            if arg.startswith("revoke"):
                target = arg[6:].strip()
                if not target:
                    console.print("[yellow]usage: /permissions revoke <tool> | revoke command <exact rule>[/yellow]")
                elif perm is not None and perm.revoke(target):
                    console.print(f"[green]Revoked always-allow for [cyan]{target}[/cyan] (this session).[/green]")
                elif target.startswith("command "):
                    rule = target[8:].strip()
                    if perm is not None and perm.revoke_command("bash", rule):
                        console.print(f"[green]Revoked command rule [cyan]{rule}[/cyan] (removed from disk).[/green]")
                    else:
                        console.print(f"[yellow]'[cyan]{rule}[/cyan]' is not a saved command rule.[/yellow]")
                else:
                    console.print(f"[yellow]'{target}' has no always-allow in this session; "
                                  "for a saved command rule use: /permissions revoke command <exact rule>[/yellow]")
                continue
            if arg == "purge":
                if LEGACY_STORE.exists():
                    LEGACY_STORE.unlink()
                    console.print(f"[green]Deleted legacy store: {LEGACY_STORE}[/green]")
                else:
                    console.print("[dim]No legacy store found (nothing was ever persisted).[/dim]")
                continue
            if perm is not None and perm.allow_all:
                console.print("[cyan]--yes mode:[/] every tool call is allowed without asking.")
            else:
                if perm is not None and perm.granted:
                    console.print(f"[bold]Always-allow (this session):[/bold] [cyan]{', '.join(perm.granted)}[/cyan]")
                    console.print("[dim]Revoke with /permissions revoke <tool>. Grants die with the session.[/dim]")
                else:
                    console.print("[dim]No always-allow grants in this session.[/dim]")
                rules = perm.command_rules("bash") if perm is not None else []
                if rules:
                    console.print(f"[bold]Command rules (saved to disk, bash):[/bold]")
                    for rule in rules:
                        console.print(f"  [cyan]{rule}[/cyan]")
                    console.print("[dim]Prefix + word boundary; deny-listed patterns always re-ask. "
                                  "Revoke with /permissions revoke command <exact rule>.[/dim]")
                else:
                    console.print("[dim]No saved command rules yet — press [c] on a bash prompt to save one.[/dim]")
            if LEGACY_STORE.exists():
                console.print(
                    f"[yellow]Legacy store found: {LEGACY_STORE}[/yellow]\n"
                    "[dim]Tool grants persisted before 2026-12-11 — now inert, and unsafe to keep. Remove with /permissions purge.[/dim]"
                )
            continue

        # 未知的 /命令不该被当作提示词发给模型
        if user_input.startswith("/"):
            console.print(f"[yellow]Unknown command: {user_input.split()[0]} (try /help)[/yellow]")
            continue

        # N8 @-file 引用：@token 展开为文件内容块（用户主动引用，限量）
        user_input = _expand_at_files(user_input)

        # 调用 agent；streamed 收集流式输出的 token，用于判断本次是否产生过内容
        streamed: list[str] = []

        # 定义三个回调，注入 agent.chat 以便实时反馈给用户：
        # on_token: 逐个 token 流式回显在终端，并记入 streamed
        def on_token(tok, streamed=streamed):
            streamed.append(tok)
            print(tok, end="", flush=True)

        # on_tool: 工具调用开始时触发，实时打印工具名与参数摘要
        def on_tool(name, kwargs):
            console.print(f"\n[dim]> {name}({_brief(kwargs)})[/dim]")

        # on_reasoning: 暗色内联显示模型的思考过程，同时标记流式内容非空
        def on_reasoning(tok, streamed=streamed):
            streamed.append(tok)
            console.print(f"[dim]{tok}[/dim]", end="")

        try:
            # 把用户输入与三个回调一起交给 agent 处理（计划模式可用 approve 触发执行）
            response = agent.chat(user_input, on_token=on_token, on_tool=on_tool,
                                  on_reasoning=on_reasoning)
            if streamed:
                print()  # 流式输出结束后补一个换行
            else:
                # 回复没有走流式（是在工具调用之后才产生的），改用 Markdown 渲染
                console.print(Markdown(response))
        except KeyboardInterrupt:
            # 用户中途 Ctrl+C：中断当前调用但不退出
            console.print("\n[yellow]Interrupted.[/yellow]")
        except Exception as e:  # noqa: BLE001
            # 捕获任意异常：不管 chat() 抛什么，REPL 都要活着以便继续交互
            console.print(f"\n[red]Error: {e}[/red]")

        # 每轮结束自动存档（静默；磁盘失败只提醒一次）
        new_sid = _auto_journal(agent, config, journal_sid)
        if new_sid is None:
            if not journal_warned:
                journal_warned = True
                console.print("[dim]auto-save failed (disk?) — journaling paused[/dim]")
        else:
            journal_sid = new_sid


# _mcp: 处理 /mcp 命令，查看服务器状态或重组死掉的服务器
def _mcp(arg: str):
    """处理 /mcp 命令：查看服务端状态，或 `reconnect <名字>` 复活一个。"""
    from . import mcp
    parts = arg.split()
    if not parts:
        if not mcp._live_clients:
            console.print("[dim]No MCP servers running (configure ~/.litmus/mcp.json).[/dim]")
        for client in mcp._live_clients:
            if client.error is None:
                console.print(f"  [cyan]{client.name}[/cyan]: alive, {len(client.tools)} tools")
            else:
                console.print(
                    f"  [cyan]{client.name}[/cyan]: [red]dead[/red] ({client.error})"
                    f", revive with /mcp reconnect {client.name}"
                )
        return
    if len(parts) == 2 and parts[0] == "reconnect":
        client = next((c for c in mcp._live_clients if c.name == parts[1]), None)
        if client is None:
            console.print(f"[red]No MCP server named '{parts[1]}'.[/red]")
            return
        try:
            client.reconnect()
        except (mcp.MCPError, OSError) as e:
            console.print(f"[red]Reconnect failed:[/red] {e}")
        else:
            console.print(f"[green]Reconnected:[/green] [cyan]{client.name}[/cyan], {len(client.tools)} tools")
        return
    console.print("[yellow]Usage: /mcp [reconnect <name>][/yellow]")


# _show_help: 打印所有斜杠命令与输入快捷键的帮助面板
def _show_help():
    console.print(Panel(
        "[bold]Commands:[/bold]\n"
        "  /help          Show this help\n"
        "  /reset         Clear conversation history\n"
        "  /model         Show current model\n"
        "  /model <name>  Switch model mid-conversation\n"
        "  /tokens        Show token usage\n"
        "  /compact       Compress conversation context\n"
        "  /diff          Show files modified this session\n"
        "  /undo          Revert the most recent file change\n"
        "  /plan          Toggle plan mode: read-only, then a plan to approve\n"
        "  /permissions   Show session grants + saved command rules; revoke <tool> | revoke command <rule>; purge\n"
        "  /save          Save session to disk\n"
        "  /sessions      List saved sessions (auto-journaled each turn)\n"
        "  /mcp           MCP server status; /mcp reconnect <name> revives a dead one\n"
        "  /skill <name>  Load a skill's instructions into the conversation (ADR-040)\n"
        "  /task <text>   Governed task: air-gapped verify + verdict + rollback proof (ADR-036)\n"
        "  quit           Exit litmus\n"
        "\n"
        "[bold]Approval modes (chosen at launch, restart to switch):[/bold]\n"
        "  litmus         Ask before each mutating tool call (default; \"always\" lasts for the session,\n"
        "                 \"always allow this command\" saves a prefix rule that survives restarts)\n"
        "  litmus -p      One-shot: refuse mutations when nobody can answer\n"
        "  litmus --yes   Allow every tool call without asking (scripts/CI)\n"
        "  /plan          Toggle read-only plan mode within this session\n"
        "\n"
        "[bold]Budgets (set at launch, restart to change):[/bold]\n"
        "  --max-rounds N   Stop after N tool-call rounds (default 50)\n"
        "  --max-time S     Stop after S seconds of wall-clock time\n"
        "  --max-cost USD   Stop when estimated spend exceeds USD\n"
        "  First limit reached wins; a finished answer is never cut off.\n"
        "\n"
        "[bold]Input:[/bold]\n"
        "  Enter          Submit message\n"
        "  Esc+Enter      Insert newline (for pasting code)",
        title="litmus Help",
        border_style="dim",
    ))


# _brief: 把参数字典压缩成一行简短摘要，用于实时打印工具调用
def _brief(kwargs: dict, maxlen: int = 80) -> str:
    s = ", ".join(f"{k}={repr(v)[:40]}" for k, v in kwargs.items())
    return s[:maxlen] + ("..." if len(s) > maxlen else "")


# _expand_at_files: N8 @-file 引用——@token 展开为文件内容块
def _expand_at_files(text: str, max_files: int = 5, max_chars: int = 2000) -> str:
    """@token 展开为文件内容（≤5 个、各 ≤2000 字符）。

    用户主动引用自己指的文件——信任级高于网页（仍限量）。缺失/不可读/
    超限保持原 token 不动；凭证路径（ADR-030③）一样被拒。
    """
    count = 0

    def repl(m):
        nonlocal count
        rel = m.group(1)
        if count >= max_files:
            return m.group(0)
        p = Path(rel)
        if not p.is_file() or is_credential_path(rel):
            return m.group(0)
        count += 1
        try:
            content = p.read_text(encoding="utf-8", errors="replace")[:max_chars]
        except OSError:
            return m.group(0)
        return f"[file: {rel}]\n{content}\n[/file {rel}]"

    return _AT_RE.sub(repl, text)


# _diff_one: 单文件统一 diff（N6：检查点前像 vs 当前；无前像试 git diff）
def _diff_one(path_str: str) -> list[str]:
    prior = None
    try:
        from .checkpoints import original
        prior = original(path_str)
    except (OSError, ValueError):
        prior = None
    has_prior = prior is not None
    p = Path(path_str)
    now_lines = p.read_text(encoding="utf-8", errors="replace").splitlines() if p.is_file() else []
    before_lines = (prior or b"").decode("utf-8", errors="replace").splitlines() if has_prior else []
    diff = list(difflib.unified_diff(
        before_lines, now_lines,
        fromfile=f"{path_str} (before)", tofile=f"{path_str} (now)", lineterm="",
    ))
    if not diff and not has_prior:
        # 无检查点前像：回退 git diff（仓内文件可能被 bash 改过）
        try:
            git = subprocess.run(
                ["git", "diff", "--", path_str], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30, check=False, cwd=".",
            )
            if git.stdout.strip():
                return git.stdout.strip().splitlines()
        except OSError:
            pass
    return diff


# _auto_journal: 每轮对话结束的静默存档（ADR-027 补遗），返回会话 sid
def _auto_journal(agent: Agent, config: Config, sid: str | None) -> str | None:
    """把当前对话静默存档到既有流（同 sid = 追加 history_replaced，重放折叠
    收敛到最新状态）。事件流的账本增长为 O(轮数×上下文)，本地规模可接受；
    压缩治理留档不冒充已解决。失败返回 None（调用方降级提示，不打断 REPL）。
    """
    try:
        return save_session(agent.messages, config.model, sid)
    except OSError:
        return None
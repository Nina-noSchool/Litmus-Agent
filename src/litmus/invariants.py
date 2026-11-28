"""可执行不变量注册表（ADR-037）——§7.4 全局不变量的账本级自动核验。

来源与动机（吸收自 Agnes Harness `core-ledger/invariants` 的注册表模式，
2026-11-28 源码评审）：§7.4 的全局不变量此前是"文档定义 + 各模块分散
强制"——违反任何一条都要等对应的测试或事故来暴露。本模块把**可账本化
检查**的部分收进一个注册表：对一条任务事件流跑全部规则，违例当场点名
（规则号 + 序号 + 消息）。

范围裁决（哪些不变量能进注册表）：
- **可账本化**：seq 结构（§7.4-1 存储面）、两段式配对（§7.4-15）、
  DONE-pass 必须有闸门 run（§7.4-12/2 的账面）、world 唯一性（ADR-019）、
  phase 封闭枚举（结构）；
- **不可账本化**（留在原模块强制）：保护面哈希与测试行为对比需要文件系统
  （anticheat）、容器无网络与验证环境写权限是容器形态（sandbox）、
  压缩禁区是上下文治理（snapshot）、记忆凭证在 add() 拒收（memory）。

分级语义：violation = 不变量违例（真实问题，需要排查）；pending = 悬挂
intent（恢复对账器的辖区，§3.9 幂等表——信息不是违例）。

配对范围限定：transition 与 run_tests 是实践中使用两段式的动作
（governed_runner 显式写 intent→committed）；world/task_created/sync/
ground_truth 是单发 committed（无 intent 直接落账），不进配对检查。

模型可见字符串英文（ADR-016）。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .events import Event

__all__ = ["InvariantViolation", "invariant_report", "pending_intents", "run_checks"]

# 两段式动作（intent → committed/aborted 成对出现）；单发 committed 动作豁免
_PAIRED_ACTIONS = frozenset({"transition", "run_tests"})
_PHASES = frozenset({"intent", "committed", "aborted"})


@dataclass(frozen=True)
class InvariantViolation:
    """一条不变量违例：规则号（对应 §7.4-N）+ 事件定位 + 消息。"""

    rule: str  # 规则 id，如 "seq-monotonic"（注册表键）
    ref: str  # 规格出处，如 "§7.4-15"
    index: int  # 事件流中的 0-based 位置
    seq: int  # 事件 seq（账面定位）
    message: str


# ---- 注册表：规则 id → (检查函数, 规格出处)。Agnes invariants/registry 同款
# 结构，但检查对象是我们的单线 JSONL 账（无 lane/压缩括号，形态更简单）。----
INVARIANTS: dict[str, tuple[Callable[[list[Event]], list[str]], str]] = {}


def invariant(rule_id: str, ref: str) -> Callable:
    """注册装饰器：检查函数返回违例消息列表（空 = 通过）。"""

    def deco(fn: Callable[[list[Event]], list[str]]) -> Callable:
        INVARIANTS[rule_id] = (fn, ref)
        return fn

    return deco


def run_checks(events: list[Event]) -> list[InvariantViolation]:
    """对一条任务事件流跑注册表内全部规则。返回违例列表（规则序 + 位置序）。

    幂等只读：不改事件、不写盘——重放同一账本必得同一结果（确定性口径
    与 memory.recall_ranked 同源）。events 为空返回空（空账无违例）。
    """
    out: list[InvariantViolation] = []
    for rule_id, (fn, ref) in INVARIANTS.items():
        for i, message in enumerate(fn(events)):
            seq = events[i].seq if i < len(events) else -1
            out.append(InvariantViolation(rule=rule_id, ref=ref, index=i, seq=seq, message=message))
    out.sort(key=lambda v: (v.index, v.rule))
    return out


def pending_intents(events: list[Event]) -> list[tuple[int, str, str]]:
    """悬挂 intent 清单（信息不是违例）：(seq, state, action)——恢复对账器的辖区。"""
    open_intents: dict[tuple[str, str], Event] = {}
    for e in events:
        if e.action in _PAIRED_ACTIONS:
            key = (e.state or "", e.action)
            if e.phase == "intent":
                open_intents[key] = e
            elif e.phase in ("committed", "aborted") and key in open_intents:
                del open_intents[key]
    return sorted((e.seq, e.state or "", e.action) for e in open_intents.values())


def invariant_report(events: list[Event]) -> list[str]:
    """人读形态（event_summary/演示/驱动输出用）：违例行 + 悬挂统计。"""
    violations = run_checks(events)
    pending = pending_intents(events)
    lines: list[str] = []
    if violations:
        for v in violations:
            lines.append(f"invariant[{v.rule} {v.ref}] seq={v.seq}: {v.message}")
    if pending:
        for seq, state, action in pending[:5]:
            lines.append(f"invariant[pending] seq={seq}: {state}/{action} intent unresolved")
    if not lines:
        lines.append(f"invariants: ok ({len(INVARIANTS)} rules)")
    return lines


# ---- 规则实现：每条一个函数，返回 [violation message]（按违例位置对齐）----


@invariant("seq-monotonic", "§7.4-1")
def _check_seq(events: list[Event]) -> list[str]:
    """账面 seq 从 1 起严格连续（store 分配语义；撕裂尾行由 replay 丢弃）。"""
    out: list[str] = []
    for i, e in enumerate(events):
        if e.seq != i + 1:
            out.append(f"expected seq {i + 1}, got {e.seq}")
    return out


@invariant("phase-enum", "§7.4-15（结构）")
def _check_phase_enum(events: list[Event]) -> list[str]:
    out: list[str] = []
    for i, e in enumerate(events):
        if e.phase not in _PHASES:
            out.append(f"phase {e.phase!r} outside closed enum")
    return out


@invariant("two-phase-pairing", "§7.4-15")
def _check_two_phase(events: list[Event]) -> list[str]:
    """committed/aborted 必须闭合此前打开的同 (state, action) intent；
    重复打开同键 intent = 交错违例。"""
    out: list[str] = []
    open_intents: dict[tuple[str, str], int] = {}
    for i, e in enumerate(events):
        if e.action not in _PAIRED_ACTIONS:
            continue
        key = (e.state or "", e.action)
        if e.phase == "intent":
            if key in open_intents:
                out.append(f"duplicate intent on {key[0]}/{key[1]} (open at seq {open_intents[key]})")
            open_intents[key] = e.seq
        elif e.phase in ("committed", "aborted"):
            if key not in open_intents:
                out.append(f"committed/aborted without prior intent on {key[0]}/{key[1]}")
            else:
                del open_intents[key]
    return out


@invariant("pass-needs-gate-run", "§7.4-12/2")
def _check_pass_needs_gate(events: list[Event]) -> list[str]:
    """终局 DONE-pass 的账面：最近一次 run_tests committed 的 verdict 必须是
    pass（no-test 口径的防作弊 pass 合法；无任何闸门 run 的自述 pass 违例——
    这正是 OFF 臂度量的疾病形态）。"""
    out: list[str] = []
    last_run: dict | None = None
    done_pass_seen = False
    for i, e in enumerate(events):
        if e.action == "run_tests" and e.phase == "committed":
            last_run = e.payload
        is_done_pass = (
            e.action == "transition"
            and e.phase == "committed"
            and (e.state or "") == "DONE"
            and (e.payload or {}).get("verdict") == "pass"
        )
        if is_done_pass:
            done_pass_seen = True
            if last_run is None:
                out.append("DONE pass without any gate run (self-claimed)")
            elif str(last_run.get("verdict")) != "pass":
                out.append(
                    f"DONE pass but last gate run verdict={last_run.get('verdict')!r}"
                )
    if not done_pass_seen and last_run is not None and last_run.get("mode") == "no-test":
        out.append("no-test mode without a DONE-pass (degraded verdict must end the task)")
    return out


@invariant("world-unique", "ADR-019")
def _check_world_unique(events: list[Event]) -> list[str]:
    """world 记录至多一条（resume 复用 world 记录；第二条 = 对既有账本重部署）。"""
    worlds = [i for i, e in enumerate(events) if e.action == "world"]
    if len(worlds) > 1:
        return [f"multiple world records at index {i}" for i in worlds[1:]]
    return []

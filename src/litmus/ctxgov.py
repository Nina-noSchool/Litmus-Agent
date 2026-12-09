"""上下文治理：大结果落盘 + 测试输出结构化解析 + traceback 窗口化（T4.1）。

规格落点（§3.5 / §7.5-T4.1 / §7.4-14）：
- **大结果落盘**：工具输出 > 2000 token 时全文写 `tasks/{id}/artifacts/`，
  上下文只放"摘要 + 结构化关键字段 + 文件路径指针"；
- **测试输出结构化**：pytest 输出解析为 pass/fail 摘要表（测试名/耗时/
  失败断言行 + file:line），绝不把原始日志塞进上下文；
- **traceback 裁剪带证据保护区**（SWE-agent 窗口化参照）：只保留失败测试的
  断言行（`>` 源行 + `E` 详情行）与直接调用栈帧（`path.py:NN`）前后 N 行，
  其余落盘留指针。**verdict 证据行及其调用栈在保护区内，裁剪永不触碰**
  （§7.4-14 压缩禁区）——保护区不是纪律而是构造：窗口以证据行为锚点生成，
  出口处逐行断言锚点原文俱在，违反即抛错。

模块边界：纯文本函数集，无子进程、无网络；依赖仅 verifier 的 schema
（"治理层统一走 schema"）。sandbox → 本模块单向引用解析器（纯函数无状态，
边界论证见决策记录 M4-T4.1）；本模块不 import 任何执行面/判定逻辑。

模型可见字符串（指针/表头/裁剪标记）一律英文（ADR-016：行为输入不译）。
"""

import hashlib
import re
from pathlib import Path

from defusedxml import ElementTree as _XET
from pydantic import BaseModel, ConfigDict, Field

from .verifier import TestOutcome

__all__ = [
    "FailureDetail",
    "PytestReport",
    "SpillRef",
    "estimate_tokens",
    "parse_pytest_report",
    "parse_surefire_reports",
    "pytest_context_block",
    "pytest_note",
    "spill_if_large",
    "window_failure_block",
]


# ---- token 估算：保守确定性口径（T4.5 接 usage 锚定校准，§3.5） ----
# CJK ≈ 1 token/字，其余 ≈ 4 字符/token；宁可高估提前落盘，不可漏估塞爆上下文
def estimate_tokens(text: str) -> int:
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return cjk + (len(text) - cjk + 3) // 4


# ---- 大结果落盘（§3.5）：超阈值全文落 artifacts，上下文只留指针 + 摘要 ----


class SpillRef(BaseModel):
    """一次落盘的引用：全文在 artifacts，sha256 供审计比对。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    artifact: str  # 全文落盘路径
    sha256: str
    tokens: int  # 原始输出的 token 估算
    truncated: bool


def _preview(text: str, head: int = 15, tail: int = 5) -> str:
    lines = text.splitlines()
    if len(lines) <= head + tail + 1:
        return text
    trimmed = len(lines) - head - tail
    return "\n".join(
        [*lines[:head], f"    ... [{trimmed} lines trimmed -> artifact] ...", *lines[-tail:]]
    )


def spill_if_large(
    content: str,
    artifacts_dir: Path,
    stem: str,
    threshold_tokens: int = 2000,
    summary: str | None = None,
) -> tuple[str, SpillRef | None]:
    """超阈值全文落盘，返回 (进上下文的文本, 落盘引用)；不超阈值原样返回。

    summary 为 None 时上下文保留首尾预览；给了 summary（如结构化结果表）
    则上下文 = 指针 + summary，原始内容只存在盘上。
    """
    tokens = estimate_tokens(content)
    if tokens <= threshold_tokens:
        return content, None
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    # 内容寻址：固定 <stem>.log 会被同 stem 的后续落盘覆盖，指针里的 sha256
    # 就和盘上内容对不上了。按摘要命名——同内容重复落盘幂等，异内容各占一份。
    path = artifacts_dir / f"{stem}-{digest[:12]}.log"
    path.write_text(content, encoding="utf-8")
    total = len(content.splitlines())
    body = summary if summary is not None else content
    # 指针要能自己回答"中间那段怎么拿"：给出总行数与回读入口。否则模型只能
    # 把原命令再跑一遍（多一轮工具调用），落盘省下的 token 又原样烧回去。
    kept = (
        f"[output spilled: {tokens} tokens, {total} lines -> {path} sha256:{digest[:12]}"
        f" | middle omitted — read any range with read_file(offset, limit) on that path]\n"
        f"{_preview(body)}"
    )
    return kept, SpillRef(artifact=str(path), sha256=digest, tokens=tokens, truncated=True)


# ---- pytest 输出结构化解析（§3.5：解析为 pass/fail 摘要表，不塞原始日志） ----

_STATUS = {"PASSED": "pass", "FAILED": "fail", "ERROR": "error", "SKIPPED": "skip", "XFAIL": "skip", "XPASS": "pass"}
# verbose 结果行：nodeid（可含空格，如 parametrize 的 `[0 0 * * *]`）+ 结尾 outcome 词 + 可选 `[ NN%]`。
# 不能按首个空格切分——那会把带空格的参数 id 截断、整行作废；outcome 词锚定行尾才稳。
_VERBOSE_LINE_RE = re.compile(
    r"^(?P<name>\S+::.*\S)\s+(?P<verb>" + "|".join(_STATUS) + r")\s*(?:\[\s*\d+%\s*\])?\s*$"
)
# 证据锚点三类：E 详情行 / > 断言源行 / traceback 帧（path.py:NN）
_E_LINE_RE = re.compile(r"^\s*E\s")
_GT_LINE_RE = re.compile(r"^\s*>\s")
_FRAME_RE = re.compile(r"([A-Za-z]:)?[\w./\\\-]+\.py:(\d+)")
# Captured stdout/stderr 子段分隔行：帧与 E 行的抽取止于此（噪声区不产证据）
_CAPTURED_RE = re.compile(r"^-+\s+Captured\s")
_SUMMARY_RE = re.compile(r"^\s*=+\s+(.*?)\s+in\s+([0-9.]+)s\s*=+\s*$")
_DURATION_RE = re.compile(r"^\s*([0-9.]+)s\s+(?:call|setup|teardown)\s+(\S+)")


class FailureDetail(BaseModel):
    """FAILURES 段一个失败块的原文（窗口化的原料，§3.5 结构化表之外的细节）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    base: str  # `____ 测试名 ____` 分块标题
    lines: list[str] = Field(default_factory=list)


class PytestReport(BaseModel):
    """一次 pytest 运行的结构化总账（T4.1 DoD：结构化表）。"""

    model_config = ConfigDict(extra="forbid")
    __test__ = False

    outcomes: list[TestOutcome] = Field(default_factory=list)
    failures: list[FailureDetail] = Field(default_factory=list)
    summary: str | None = None  # 末行计数，如 "1 failed, 2 passed"
    duration_s: float | None = None
    durations: dict[str, float] = Field(default_factory=dict)  # node id → 毫秒（--durations 存在时）


def parse_pytest_report(text: str) -> PytestReport:
    """pytest -v 文本 → 结构化报告。

    相对 sandbox 旧最小版的升级：失败块升格为证据级——`>` 断言源行 + `E`
    详情行 + traceback 帧行进 message，帧行抽出 file/line 直供 Verifier
    证据绑定（verifier._evidence_for 优先取结构化字段，正则降为兜底）。
    """
    outcomes: dict[str, TestOutcome] = {}
    durations: dict[str, float] = {}
    for line in text.splitlines():
        dur = _DURATION_RE.match(line)
        if dur is not None and "::" in dur.group(2):
            durations[dur.group(2)] = float(dur.group(1)) * 1000.0
            continue
        if "::" not in line:
            continue
        hit = _VERBOSE_LINE_RE.match(line)
        if hit is None:
            continue
        name, verb = hit.group("name"), hit.group("verb")
        outcomes.setdefault(name, TestOutcome(name=name, outcome=_STATUS[verb]))
    for name, ms in durations.items():
        if name in outcomes:
            outcomes[name].duration_ms = ms

    # FAILURES 段：`_____ 测试名 _____` 分块（与旧版同口径，保证解析外延不变）
    in_failures = False
    current_base = None
    blocks: dict[str, list[str]] = {}
    for line in text.splitlines():
        if line.startswith("=================================") and "FAILURES" in line:
            in_failures = True
            continue
        if in_failures and line.startswith("=================================") and "short test summary" in line:
            break
        if not in_failures:
            continue
        stripped = line.strip()
        if stripped.startswith("____") and stripped.endswith("____"):
            current_base = stripped.strip("_ ").strip() or None
            if current_base:
                blocks[current_base] = []
            continue
        if current_base is not None:
            blocks[current_base].append(line)

    failures = [FailureDetail(base=base, lines=lines) for base, lines in blocks.items()]
    for block in failures:
        _fill_failure_evidence(block, outcomes)

    # 末行计数与总耗时：取最后一条 =...= 包裹行（real 输出里必为总结行）
    summary = None
    duration_s = None
    for line in reversed(text.splitlines()):
        m = _SUMMARY_RE.match(line)
        if m is not None:
            summary = m.group(1) or None
            duration_s = float(m.group(2))
            break

    return PytestReport(
        outcomes=list(outcomes.values()),
        failures=failures,
        summary=summary,
        duration_s=duration_s,
        durations=durations,
    )


def _fill_failure_evidence(block: FailureDetail, outcomes: dict[str, TestOutcome]) -> None:
    """把失败块的证据写回对应 outcome：message + 结构化 file/line。

    帧与 E 行的抽取止于 Captured 子段之前（噪声区不是证据）；
    无任何锚点的块（收集错误等）退回旧口径：保留块尾部 30 行。
    """
    body = block.lines
    for i, ln in enumerate(block.lines):
        if _CAPTURED_RE.match(ln.strip()):
            body = block.lines[:i]
            break
    e_lines = [ln for ln in body if _E_LINE_RE.match(ln) or _GT_LINE_RE.match(ln)]
    frame: tuple[str, int] | None = None
    frame_line: str | None = None
    for ln in body:
        m = _FRAME_RE.search(ln)
        if m is not None:
            frame = (m.group(0).rsplit(":", 1)[0], int(m.group(2)))
            frame_line = ln
    msg_lines = [*e_lines, frame_line] if frame_line is not None else list(e_lines)
    if msg_lines:
        message = "\n".join(msg_lines).strip()[:2000]
    else:
        message = "\n".join(body[-30:]).strip()[:2000]
    for outcome in outcomes.values():
        if outcome.outcome in ("fail", "error") and outcome.name.split("::")[-1].split("[")[0] == block.base:
            outcome.message = message
            if frame is not None:
                outcome.file, outcome.line = frame


# ---- surefire XML 解析（Java 路径，ADR-035）：结构化字段直读，无文本启发式 ----

# Java 栈帧：at com.foo.Bar.baz(Bar.java:42)——evidence 行号的来源
_FRAME_JAVA_RE = re.compile(r"at\s+([\w.$]+)\([\w.$]+\.java:(\d+)\)")
# XML 实体扩展拒绝面：surefire XML 生成自镜像世界（agent 可影响的环境）。
# 解析本体走 defusedxml（forbid_dtd/forbid_entities 结构性拒绝
# billion-laughs）；此预扫描是双保险，超限段不进解析面
_XML_ENTITY_RE = re.compile(r"<!DOCTYPE|<!ENTITY", re.IGNORECASE)
_XML_MAX_CHARS = 2_000_000  # 单套件报告上限（异常大的"报告"不进解析面）


def parse_surefire_reports(xml_texts: list[str], classfile_map: dict[str, str] | None = None) -> PytestReport:
    """surefire TEST-*.xml → 结构化报告（Java 验证路径，ADR-035）。

    与 pytest 文本解析同一产出形态（PytestReport/TestOutcome）——判定器、
    证据链、上下文块对两语言同构。坏段/实体声明/超大段跳过不猜（宁缺不
    猜，unknown 兜底在判定器）；classname → 相对路径经 classfile_map 绑定
    ——evidence file 必须是 agent 世界里真实存在的文件，映射缺失 = file
    留空（判定器的证据回验会拦，不静默放行）。
    """
    cmap = classfile_map or {}
    outcomes: list[TestOutcome] = []
    for text in xml_texts:
        if _XML_ENTITY_RE.search(text) or len(text) > _XML_MAX_CHARS:
            continue
        try:
            root = _XET.fromstring(text, forbid_dtd=True, forbid_entities=True)
        except (ValueError, SyntaxError):
            # defused 拒绝（DTD/实体）= ValueError；解析错（ParseError）= SyntaxError
            continue
        for tc in root.iter("testcase"):
            cls = tc.get("classname") or ""
            name = f"{cls}::{tc.get('name') or ''}"
            failure = tc.find("failure")
            error = tc.find("error")
            skipped = tc.find("skipped")
            outcome, message = "pass", ""
            if failure is not None:
                outcome = "fail"
                message = (failure.get("message") or "") + "\n" + (failure.text or "")
            elif error is not None:
                outcome = "error"
                message = (error.get("message") or "") + "\n" + (error.text or "")
            elif skipped is not None:
                outcome = "skip"
            entry = TestOutcome(name=name, outcome=outcome, message=message.strip()[:2000])
            # evidence file/line：类 → 仓库相对路径；行号取同类的第一个栈帧
            # （失败栈顶帧 = 断言落点，与 pytest traceback 帧抽取同语义）
            rel = cmap.get(cls)
            if rel is None and cls:
                # 兜底解析面：无精确映射时用唯一文件名匹配（com.foo.BarTest →
                # BarTest.java）；二义（同名类多份）留空不猜
                base = cls.rsplit(".", 1)[-1]
                candidates = {v for k, v in cmap.items() if k.rsplit(".", 1)[-1] == base}
                rel = next(iter(candidates)) if len(candidates) == 1 else None
            if rel is not None:
                entry.file = rel
                if outcome in ("fail", "error"):
                    for m in _FRAME_JAVA_RE.finditer(message):
                        # 帧类 = 限定名剥方法段（com.foo.BarTest.test_x → com.foo.BarTest）
                        if m.group(1).rsplit(".", 1)[0] == cls:
                            entry.line = int(m.group(2))
                            break
            outcomes.append(entry)
    return PytestReport(outcomes=outcomes)


# ---- traceback 窗口化（§7.5-T4.1，SWE-agent 参照）：证据保护区 + 落盘留指针 ----


def window_failure_block(lines: list[str], context: int = 4) -> list[str]:
    """失败块窗口化：锚点 = 断言源行（`>`）+ E 详情 + 调用栈帧，各留前后 N 行。

    保护区（§7.4-14）：锚点行原文必留——keep 集合在构造上包含全部锚点，
    出口处再逐行断言（结构证明，违反即抛 AssertionError）。
    裁剪只允许作用于锚点窗口之外，空隙以指针行标注（原文在 raw 日志）。
    """
    anchors = [
        i for i, ln in enumerate(lines) if _E_LINE_RE.match(ln) or _GT_LINE_RE.match(ln) or _FRAME_RE.search(ln)
    ]
    if not anchors or len(lines) <= len(anchors) + 2 * context + 4:
        return list(lines)
    keep: set[int] = set()
    for a in anchors:
        keep.update(range(max(0, a - context), min(len(lines), a + context + 1)))
    out: list[str] = []
    prev = -1
    for i in sorted(keep):
        if prev >= 0 and i > prev + 1:
            out.append(f"    ... [{i - prev - 1} lines trimmed -> raw log] ...")
        out.append(lines[i])
        prev = i
    missing = [lines[a] for a in anchors if lines[a] not in out]
    if missing:
        raise AssertionError("evidence protection violated: " + " | ".join(missing[:3]))
    return out


_OUTCOME_TAG = {"pass": "PASS", "fail": "FAIL", "error": "ERROR", "skip": "SKIP"}


def pytest_context_block(
    report: PytestReport,
    raw_pointer: str,
    artifacts_dir: Path | None = None,
    stem: str = "pytest",
    context: int = 4,
    threshold_tokens: int = 2000,
) -> str:
    """测试结果的上下文形态：结构化表 + 窗口化 traceback + 原始日志指针。

    组装结果若仍超阈值（例如失败极多），整块落盘、上下文只留结果表 +
    落盘指针——原始日志永远不整体进上下文（§3.5）。
    """
    counts: dict[str, int] = {}
    for t in report.outcomes:
        counts[t.outcome] = counts.get(t.outcome, 0) + 1

    head = "[TEST RESULTS]"
    if report.summary is not None:
        head += " " + report.summary
    if report.duration_s is not None:
        head += f" in {report.duration_s:.2f}s"
    if report.summary is None and counts:
        head += " " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))

    table = [head]
    for t in report.outcomes:
        row = f"{_OUTCOME_TAG.get(t.outcome, t.outcome.upper()):<5} {t.name}"
        if t.outcome == "fail" and t.file is not None:
            row += f"  ({t.file}" + (f":{t.line}" if t.line is not None else "") + ")"
        table.append(row)

    lines = list(table)
    for block in report.failures:
        lines.append("")
        lines.append(f"[TRACEBACK] {block.base}")
        lines.extend(window_failure_block(block.lines, context=context))
    lines.append(f"[RAW LOG] {raw_pointer}")
    assembled = "\n".join(lines)

    if artifacts_dir is None:
        return assembled
    kept, _ = spill_if_large(
        assembled, artifacts_dir, stem, threshold_tokens=threshold_tokens, summary="\n".join(table)
    )
    return kept


# ---- 工具结果后置注记（§3.5 的"模型可见摘要"落到工具出口） ----
# 只追加一行，不改原始输出；非测试调用直接返回 None（零成本旁路）。
#
# 存在理由：模型爱用 `pytest -q | tail -n 5` 过滤输出，失败清单会被自己的
# 管道切掉，它看不到就只能换个过滤条件重跑——实测一次任务里 29 轮有 6 轮
# 是这么烧掉的。注记由 harness 补，不依赖模型看到多少行：计数始终在，清单
# 被管道吃掉时明确告知，省掉"再跑一遍看看"的那一轮。

_PYTEST_TALLY_RE = re.compile(
    r"^\s*=*\s*\d+\s+(?:failed|passed|error|skipped|xfailed|xpassed|warning)"
)
# -q 短摘要行：`FAILED tests/x.py::t - AssertionError: ...`（nodeid 到空格止）
_PYTEST_FAILED_LINE_RE = re.compile(r"^(?:FAILED|ERROR)\s+(\S+)")
# 会切掉清单的管道工具：命中即说明"模型自己把行截了"
_PIPE_FILTER_RE = re.compile(r"\|\s*(?:tail|head|grep|sed|awk|cut)\b")
# 工具出口自己追加的退出码行（bash 工具只在非零时加）
_EXIT_CODE_RE = re.compile(r"^\[exit code: (-?\d+)\]", re.MULTILINE)
# 计数行里的失败/错误数，用来判断"非零退出"是不是测试造成的
_TALLY_FAIL_RE = re.compile(r"\b(\d+)\s+(?:failed|error)")


def pytest_note(command: str, output: str, limit: int = 8) -> str | None:
    """一次 pytest 运行的一行结构化注记；不是测试输出则返回 None。

    从输出里取末行计数与 FAILED/ERROR 清单，拼成模型可直接读的一行。
    清单被管道切掉时补一句提示，避免它为了看清单再跑一遍同样的命令。
    """
    if "pytest" not in command:
        return None

    tally: str | None = None
    failed: list[str] = []
    for line in output.splitlines():
        hit = _PYTEST_FAILED_LINE_RE.match(line)
        if hit is not None:
            if hit.group(1) not in failed:
                failed.append(hit.group(1))
        elif tally is None and _PYTEST_TALLY_RE.match(line):
            tally = line.strip().strip("=").strip()
    if tally is None and not failed:
        return None

    parts = [f"[harness] pytest: {tally}" if tally else "[harness] pytest"]
    if failed:
        shown = ", ".join(failed[:limit])
        more = f" (+{len(failed) - limit} more)" if len(failed) > limit else ""
        parts.append(f"failed: {shown}{more}")
    elif tally and ("failed" in tally or "error" in tally) and _PIPE_FILTER_RE.search(command):
        parts.append(
            "failure list not captured (your pipe cut it); rerun without a pipe to see names"
        )
    # 非零退出但没有失败用例：模型会在"63 passed"和"exit code: 1"之间反复确认，
    # 一行说清这不是测试失败，省掉换过滤条件复跑的那几轮
    code = _EXIT_CODE_RE.search(output)
    counted = _TALLY_FAIL_RE.search(tally or "")
    if code and code.group(1) != "0" and not failed and not (counted and int(counted.group(1))):
        parts.append(
            f"exit={code.group(1)} with 0 failing tests (not a test failure: "
            "warning-as-error, plugin, or a trailing command)"
        )
    return " | ".join(parts)

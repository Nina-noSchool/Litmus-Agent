"""多层上下文压缩。

Claude Code 用 4 层策略：
  1. HISTORY_SNIP   - 把旧工具输出裁成一行摘要
  2. Microcompact   - 用 LLM 摘要旧轮次（有缓存）
  3. CONTEXT_COLLAPSE - 接近硬上限时的激进压缩
  4. Autocompact    - 周期性后台压缩

litmus 用 3 层实现同样的思路：
  第 1 层 (tool_snip)     - 把啰嗦的工具结果换成截断版
  第 2 层 (summarize)     - 用 LLM 摘要旧对话
  第 3 层 (hard_collapse) - 最后手段：除摘要与最近几条外全丢
"""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .llm import LLM

_CJK_RE = re.compile(r"[一-鿿㐀-䶿豈-﫿　-〿＀-･]")
_SYMBOL_RE = re.compile(r"[^\w\s]")


# _approx_tokens: 粗略估算一段文本的 token 数，CJK 按 1.5 字符/token 计
def _approx_tokens(text: str) -> int:
    """粗略 token 估算：CJK 约 1.5 字符/token，符号密集的代码约 2.8，
    其他散文约 3.4。若统一按 3 字符算，中文为主的会话会被读成实际的一半，
    压缩就会触发得太晚；所以向上取整。"""
    cjk = len(_CJK_RE.findall(text))
    rest = len(text) - cjk
    dense = rest > 0 and len(_SYMBOL_RE.findall(text)) / len(text) > 0.25
    return math.ceil(cjk / 1.5) + int(rest / (2.8 if dense else 3.4))


# estimate_tokens: 汇总一批消息的总 token 估算值
def estimate_tokens(messages: list[dict]) -> int:
    total = 0
    for m in messages:
        if m.get("content"):
            total += _approx_tokens(m["content"])
        if m.get("tool_calls"):
            total += _approx_tokens(str(m["tool_calls"]))
    return total


class ContextManager:
    # __init__: 设定 max_tokens 以及各层压缩的触发阈值比例
    def __init__(self, max_tokens: int = 128_000):
        self.max_tokens = max_tokens
        # 各层阈值（占 max_tokens 的比例）
        self._snip_at = int(max_tokens * 0.50)    # 50% -> 裁剪工具输出
        self._summarize_at = int(max_tokens * 0.70)  # 70% -> LLM 摘要
        self._collapse_at = int(max_tokens * 0.90)   # 90% -> 硬折叠
        # 动态校准（ADR-030①）：估算器对真实分词器的系统性偏差（代码约
        # 3.5-4 字符/token，静态 2.8 会低估、阈值触发过晚），用 provider
        # 每次回报的真实 prompt_tokens 滚动修正（EMA 0.7/0.3，夹在
        # [0.5, 3] 防单次噪声）——模型换档不失效，无需静态分词表。
        self._calibration = 1.0

    # record_usage: 用一次真实回报校准估算系数
    def record_usage(self, actual: int, estimated: int) -> None:
        """provider 回报的真实 prompt_tokens 对比本地估算，滚动修正校准系数。"""
        if not actual or actual <= 0 or estimated <= 0:
            return  # ScriptedLLM 等无用量来源：跳过
        factor = max(0.5, min(3.0, actual / estimated))
        self._calibration = 0.7 * self._calibration + 0.3 * factor

    # calibrated_estimate: 校准后的 token 估算（阈值判定的唯一口径）
    def calibrated_estimate(self, messages: list[dict]) -> int:
        return int(estimate_tokens(messages) * self._calibration)

    # force_collapse: 溢出恢复的强制折叠（不等阈值，ADR-030②）
    def force_collapse(self, messages: list[dict], llm: LLM | None = None) -> None:
        """溢出兜底：立即硬折叠。供 agent 的溢出分类恢复调用。"""
        if len(messages) > 2:
            self._hard_collapse(messages, llm)

    # maybe_compress: 按需施压各层压缩，发生过压缩则返回 True
    def maybe_compress(self, messages: list[dict], llm: LLM | None = None) -> bool:
        """按需施加各层压缩。发生过压缩则返回 True。"""
        current = self.calibrated_estimate(messages)
        compressed = False

        # 第 1 层：裁剪啰嗦的工具输出
        if current > self._snip_at and self._snip_tool_outputs(messages):
            compressed = True
            current = self.calibrated_estimate(messages)

        # 第 2 层：用 LLM 摘要旧轮次
        if current > self._summarize_at and len(messages) > 10 and self._summarize_old(messages, llm, keep_recent=8):
            compressed = True
            current = self.calibrated_estimate(messages)

        # 第 3 层：硬折叠——最后手段
        if current > self._collapse_at and len(messages) > 4:
            self._hard_collapse(messages, llm)
            compressed = True

        return compressed

    # _snip_tool_outputs: 第 1 层——把超长工具输出裁成首尾几行
    @staticmethod
    def _snip_tool_outputs(messages: list[dict]) -> bool:
        """第 1 层：把超过 1500 字符的工具结果裁成首尾几行。

        这对应 Claude Code 的 HISTORY_SNIP——用一行摘要替换旧工具输出，
        回收上下文空间。
        """
        changed = False
        for m in messages:
            if m.get("role") != "tool":
                continue
            content = m.get("content", "")
            if len(content) <= 1500:
                continue
            lines = content.splitlines()
            if len(lines) <= 6:
                continue
            # 保留前 3 行 + 后 3 行
            snipped = (
                "\n".join(lines[:3])
                + f"\n... ({len(lines)} lines, snipped to save context) ...\n"
                + "\n".join(lines[-3:])
            )
            m["content"] = snipped
            changed = True
        return changed

    # _safe_split: 计算切点，保证 tool 结果不与产生它的 assistant 消息分离
    @staticmethod
    def _safe_split(messages: list[dict], keep_recent: int) -> int:
        """保留尾部应当从哪个下标开始。

        把切点往前回退，保证 'tool' 结果永不与产生它的 assistant 消息
        （带 tool_calls）分离——孤立的 tool 消息没有前置 tool_calls，
        OpenAI 兼容 API 会直接拒绝。
        """
        split = max(0, len(messages) - keep_recent)
        while split > 0 and messages[split].get("role") == "tool":
            split -= 1
        return split

    # _summarize_old: 第 2 层——用 LLM 摘要旧对话，最近若干条原样保留
    def _summarize_old(self, messages: list[dict], llm: LLM | None,
                       keep_recent: int = 8) -> bool:
        """第 2 层：摘要旧对话，最近的若干条原样保留。"""
        if len(messages) <= keep_recent:
            return False

        split = self._safe_split(messages, keep_recent)
        old = messages[:split]
        tail = messages[split:]

        summary = self._get_summary(old, llm)

        messages.clear()
        messages.append({
            "role": "user",
            "content": f"[Context compressed - conversation summary]\n{summary}",
        })
        messages.append({
            "role": "assistant",
            "content": "Got it, I have the context from our earlier conversation.",
        })
        messages.extend(tail)
        return True

    # _hard_collapse: 第 3 层——紧急压缩，只留最后几条加摘要
    def _hard_collapse(self, messages: list[dict], llm: LLM | None):
        """第 3 层：紧急压缩。只留最后 4 条 + 摘要。"""
        split = self._safe_split(messages, 4 if len(messages) > 4 else 2)
        tail = messages[split:]
        summary = self._get_summary(messages[:split], llm)

        messages.clear()
        messages.append({
            "role": "user",
            "content": f"[Hard context reset]\n{summary}",
        })
        messages.append({
            "role": "assistant",
            "content": "Context restored. Continuing from where we left off.",
        })
        messages.extend(tail)

    # _get_summary: 生成摘要；优先 LLM，失败则降级为正则提取
    def _get_summary(self, messages: list[dict], llm: LLM | None) -> str:
        """用 LLM 生成摘要；失败则降级为正则提取。"""
        flat = self._flatten(messages)

        if llm:
            try:
                resp = llm.chat(
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                "Compress this conversation into a brief summary. "
                                "Preserve: file paths edited, key decisions made, "
                                "errors encountered, current task state. "
                                "Drop: verbose command output, code listings, "
                                "redundant back-and-forth."
                            ),
                        },
                        {"role": "user", "content": flat[:15000]},
                    ],
                )
                return resp.content
            except Exception:  # noqa: BLE001, S110
                # 摘要尽力而为；失败则降级到下面的正则提取
                pass

        # 兜底：提取关键行
        return self._extract_key_info(messages)

    # _flatten: 把消息拉平成一段带 [role] 标记的纯文本
    @staticmethod
    def _flatten(messages: list[dict]) -> str:
        parts = []
        for m in messages:
            role = m.get("role", "?")
            text = m.get("content", "") or ""
            if text:
                parts.append(f"[{role}] {text[:400]}")
        return "\n".join(parts)

    # _extract_key_info: 兜底——不用 LLM，直接提取文件路径与出错行
    @staticmethod
    def _extract_key_info(messages: list[dict]) -> str:
        """兜底方案：不用 LLM，直接提取文件路径、错误与决策。"""
        import re
        files_seen = set()
        errors = []

        for m in messages:
            text = m.get("content", "") or ""
            # 提取文件路径
            for match in re.finditer(r'[\w./\-]+\.\w{1,5}', text):
                files_seen.add(match.group())
            # 提取出错行
            for line in text.splitlines():
                if "error" in line.lower():
                    errors.append(line.strip()[:150])

        parts = []
        if files_seen:
            parts.append(f"Files touched: {', '.join(sorted(files_seen)[:20])}")
        if errors:
            parts.append(f"Errors seen: {'; '.join(errors[:5])}")
        return "\n".join(parts) or "(no extractable context)"
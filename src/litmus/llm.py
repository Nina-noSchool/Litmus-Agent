"""LLM 提供方层——OpenAI 兼容 API 的薄封装。

多数提供方（DeepSeek、Qwen、Kimi、GLM、Ollama 等）都暴露 OpenAI 兼容端点，
所以直接用 openai SDK。换提供方只需改两个环境变量：
OPENAI_BASE_URL 与 OPENAI_API_KEY，仅此而已。

对**不**兼容 OpenAI 的提供方（AWS Bedrock、Google Vertex 等），
改用 LiteLLM 后端，它用统一接口路由到 100+ 家提供方。
设置环境变量 litmus_PROVIDER=litellm 即可启用。
"""

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from openai import APIConnectionError, APIError, APITimeoutError, BadRequestError, OpenAI, RateLimitError


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class LLMResponse:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0

    # message: 把响应转成 OpenAI 消息格式，供追加进历史
    @property
    def message(self) -> dict:
        """转换成 OpenAI 消息格式，便于追加进历史。"""
        msg: dict = {"role": "assistant", "content": self.content or None}
        if self.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": json.dumps(tc.arguments),
                    },
                }
                for tc in self.tool_calls
            ]
        return msg


# 每百万 token 的价格，美元。条目有三种形态：
#   (输入, 输出)                                  不区分缓存命中，输入全按未命中计
#   (未命中, 输出, 命中)                          平价模型，命中单独计价
#   (未命中, 输出, 命中, 峰未命中, 峰输出, 峰命中)  分峰谷模型（DeepSeek）
# 来源：openai.com/api/pricing、api-docs.deepseek.com、platform.claude.com、
#       platform.moonshot.ai、alibabacloud.com/help/en/model-studio
_PRICING = {
    # OpenAI - 当前旗舰
    "gpt-5.5": (5, 30),
    "gpt-5.4": (2.5, 15),
    "gpt-5.4-mini": (0.75, 4.5),
    "gpt-5.4-nano": (0.2, 1.25),
    "o4-mini": (1.1, 4.4),
    # OpenAI - 上一代（仍广泛使用）
    "gpt-4.1": (2, 8),
    "gpt-4.1-mini": (0.4, 1.6),
    "gpt-4.1-nano": (0.1, 0.4),
    "gpt-4o": (2.5, 10),
    "gpt-4o-mini": (0.15, 0.6),
    # DeepSeek（峰时为谷时两倍：UTC 01-04 与 06-10 的工作日，
    # 即北京时间 9-12 点、14-18 点——白天跑评测基本都在峰时）
    "deepseek-flash": (0.15, 0.60, 0.003, 0.30, 1.20, 0.006),
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
    # Anthropic Claude
    "claude-opus-4-6": (5, 25),
    "claude-sonnet-4-6": (3, 15),
    "claude-haiku-4-5": (1, 5),
    # Alibaba Qwen
    "qwen3-max": (0.78, 3.9),
    "qwen3-plus": (0.26, 0.78),
    "qwen-max": (0.78, 3.9),
    # Moonshot Kimi
    "kimi-k3": (3, 15),
    "kimi-k2.5": (0.6, 3),
}

# 结构与上表相同；此处的条目会覆盖内置价格
PRICING_FILE = Path.home() / ".litmus" / "pricing.json"


# _is_peak: 分峰谷计价的模型当前是否处于峰时
def _is_peak(now: datetime | None = None) -> bool:
    """DeepSeek 峰时：UTC 工作日 01:00-04:00 与 06:00-10:00。

    没有节假日表，中国法定节假日按工作日算——会按峰价估，偏保守。
    """
    now = now or datetime.now(timezone.utc)
    if now.weekday() >= 5:
        return False
    return 1 <= now.hour < 4 or 6 <= now.hour < 10


# _rates: 从价格条目取出 (未命中, 输出, 命中)，命中档缺失时为 None
def _rates(pricing, peak: bool) -> tuple[float, float, float | None]:
    """把三种价格条目归一成同一口径，供成本计算使用。"""
    if len(pricing) >= 6:
        miss, out, hit = pricing[3:6] if peak else pricing[:3]
        return float(miss), float(out), float(hit)
    if len(pricing) == 3:
        return float(pricing[0]), float(pricing[1]), float(pricing[2])
    return float(pricing[0]), float(pricing[1]), None


# _load_pricing: 内置价格表叠加用户的 pricing.json 覆盖
def _load_pricing() -> dict:
    """内置价格表叠加用户的 pricing.json：新增模型或价格变动无需等发版。
    文件缺失或损坏时，只是退回内置价格。覆盖条目同样支持三种形态，
    形状不合法的单条跳过，不牵连整张表。
    """
    pricing = dict(_PRICING)
    try:
        overrides = json.loads(PRICING_FILE.read_text(encoding="utf-8"))
        for model, entry in overrides.items():
            if isinstance(entry, (list, tuple)) and len(entry) in (2, 3, 6):
                pricing[model] = tuple(float(x) for x in entry)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        pass
    return pricing


# _adapt_rejected_param: 翻译或删除一个被服务端 400 拒绝的参数
def _adapt_rejected_param(params: dict, exc: BadRequestError) -> bool:
    """翻译或删除一个被服务端 400 拒绝的参数。

    新一代 OpenAI 模型（gpt-5、o 系）只接受 ``max_completion_tokens``
    和默认 temperature；400 消息会用引号引用违规参数名（``'max_tokens'``）。
    带引号匹配是关键：``max_completion_tokens`` 的拒绝文本
    不得再次触发翻译（否则同一参数被翻译两次，循环无界）。
    认不出任何参数时返回 False。
    """
    message = str(exc).lower()
    if "'max_tokens'" in message and "max_tokens" in params:
        params["max_completion_tokens"] = params.pop("max_tokens")
        return True
    if "'temperature'" in message and "temperature" in params:
        params.pop("temperature")
        return True
    return False


class LLM:
    # __init__: 初始化 OpenAI 客户端与 token 计数
    def __init__(
        self,
        model: str,
        api_key: str,
        base_url: str | None = None,
        **kwargs,
    ):
        self.model = model
        self.client = OpenAI(api_key=api_key, base_url=base_url)
        self.extra = kwargs  # temperature、max_tokens 等
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        # 缓存命中输入（DeepSeek 方言 prompt_cache_hit_tokens；其他提供方无此
        # 字段按 0 计）——评测预算的真实成本口径靠它，未命中 ≈ 总输入 − 命中
        self.total_cache_hit_tokens = 0

    # estimated_cost: 按累计 token 与单价估算成本，无已知价格返回 None
    @property
    def estimated_cost(self) -> float | None:
        """以美元计的粗略成本估算。模型没有已知价格时返回 None。

        命中与未命中分开计价：DeepSeek 的命中价约为未命中的 2%，全部按
        未命中算会把账单高估数倍（实测 89% 命中时高 4.6 倍）。没有命中
        档的价格条目退回"输入全按未命中价"，与旧口径一致。
        """
        pricing = _load_pricing().get(self.model)
        if not pricing:
            return None
        miss_rate, output_rate, hit_rate = _rates(pricing, _is_peak())
        # getattr：旧实例/替身可能没这个计数，缺了按 0（等价于全未命中）
        hits = max(0, getattr(self, "total_cache_hit_tokens", 0))
        misses = max(0, self.total_prompt_tokens - hits)
        # 命中档缺失时，命中部分也按未命中价计——总输入全额计费
        hit_cost_rate = miss_rate if hit_rate is None else hit_rate
        return (
            misses * miss_rate
            + hits * hit_cost_rate
            + self.total_completion_tokens * output_rate
        ) / 1_000_000

    # chat: 发送消息、流式取回响应，并处理工具调用与提供方方言
    def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        on_token=None,
        on_reasoning=None,
    ) -> LLMResponse:
        """发送消息，流式取回响应，并处理工具调用。

        给了 on_reasoning 时，它会收到思考型模型（deepseek-reasoner、
        kimi-k2-thinking 等）的 reasoning_content 增量。
        思考内容只用于显示：绝不进入历史，
        因为提供方拒收回传的 reasoning。
        """
        params: dict = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            **self.extra,
        }
        if tools:
            params["tools"] = tools

        # 提供方方言兜底。400 若用引号点名了某个参数，就适配它
        # （新一代 OpenAI 模型只接受 max_completion_tokens 与默认 temperature
        # ）；没点名的 400 则去掉一次 stream_options，与之前「只兜底一次」
        # 的旧行为一致，用于那些静默拒绝该扩展参数的服务端
        # 。循环受参数集大小约束；认不出的 400 直接抛出，
        # 而不是把 _call_with_retry 已经耗尽的
        # 重试次数再翻一倍。LiteLLM 永远不走这里：drop_params 会
        # 在那条路径上剥掉不支持的键。
        params["stream_options"] = {"include_usage": True}
        last_err = None
        for attempt in range(3):
            while True:
                try:
                    stream = self._call_with_retry(params)
                    break
                except BadRequestError as e:
                    if _adapt_rejected_param(params, e):
                        continue
                    if "stream_options" not in params:
                        raise
                    params.pop("stream_options")
            try:
                return self._drain(stream, on_token, on_reasoning)
            except (RateLimitError, APITimeoutError, APIConnectionError) as e:
                last_err = e
            except APIError as e:
                # 流中途断开：5xx 重试，4xx 不重试
                status_code = getattr(e, "status_code", None)
                if not status_code or status_code < 500:
                    raise
                last_err = e
            # 流在中途死了。此时什么都还没执行，
            # 所以整体重发是安全的；on_token 已经显示出去的
            # 那部分文本会被重新生成一遍。创建期的
            # 瞬时错误留在 _call_with_retry 内，不会落到这里。
            if attempt < 2:
                time.sleep(2**attempt)
        raise last_err

    # _drain: 消费一条响应流，累积正文/工具调用/用量并产出 LLMResponse
    def _drain(self, stream, on_token, on_reasoning) -> LLMResponse:
        """消费一条流，产出 LLMResponse。"""
        content_parts: list[str] = []
        tc_map: dict[int, dict] = {}  # 索引 -> {id, name, 参数字符串}
        prompt_tok = 0
        completion_tok = 0
        hit_tok = 0

        for chunk in stream:
            # usage 在最后一个 chunk 里；getattr 式读取能安全应对
            # OpenAI SDK 对象与 litellm 各提供方的不同形状
            usage = getattr(chunk, "usage", None)
            if usage:
                # 有些提供方会发 null 字段；统一转成 0，免得下面的
                # 累加在 int + None 上炸掉
                prompt_tok = getattr(usage, "prompt_tokens", 0) or 0
                completion_tok = getattr(usage, "completion_tokens", 0) or 0
                hit_tok = getattr(usage, "prompt_cache_hit_tokens", 0) or 0

            if not getattr(chunk, "choices", None):
                continue
            delta = chunk.choices[0].delta

            # 思考型模型把思维链单独流式返回；有人在听时才显示，
            # 但绝不混进正式回复。
            # reasoning_content 是 DeepSeek/Kimi 方言，reasoning 是
            # OpenRouter 这类聚合器归一化后的字段名
            reasoning = getattr(delta, "reasoning_content", None) or getattr(
                delta, "reasoning", None)
            if reasoning and on_reasoning:
                on_reasoning(reasoning)

            # 累积正文
            if getattr(delta, "content", None):
                content_parts.append(delta.content)
                if on_token:
                    on_token(delta.content)

            # 跨 chunk 累积工具调用
            if getattr(delta, "tool_calls", None):
                for tc_delta in delta.tool_calls:
                    idx = tc_delta.index
                    if idx not in tc_map:
                        tc_map[idx] = {"id": "", "name": "", "args": ""}
                    if tc_delta.id:
                        tc_map[idx]["id"] = tc_delta.id
                    if tc_delta.function:
                        if tc_delta.function.name:
                            tc_map[idx]["name"] = tc_delta.function.name
                        if tc_delta.function.arguments:
                            tc_map[idx]["args"] += tc_delta.function.arguments

        # 解析累积出的工具调用
        parsed: list[ToolCall] = []
        for idx in sorted(tc_map):
            raw = tc_map[idx]
            try:
                args = json.loads(raw["args"])
            except (json.JSONDecodeError, KeyError):
                args = {}
            parsed.append(ToolCall(id=raw["id"], name=raw["name"], arguments=args))

        self.total_prompt_tokens += prompt_tok
        self.total_completion_tokens += completion_tok
        self.total_cache_hit_tokens += hit_tok

        return LLMResponse(
            content="".join(content_parts),
            tool_calls=parsed,
            prompt_tokens=prompt_tok,
            completion_tokens=completion_tok,
        )

    # _call_with_retry: 针对瞬时错误做指数退避重试
    def _call_with_retry(self, params: dict, max_retries: int = 3):
        """针对瞬时错误做指数退避重试。"""
        for attempt in range(max_retries):
            try:
                return self.client.chat.completions.create(**params)
            except (RateLimitError, APITimeoutError, APIConnectionError):
                if attempt == max_retries - 1:
                    raise
                wait = 2 ** attempt
                time.sleep(wait)
            except APIError as e:
                # 5xx 重试、4xx 不重试；基类 APIError 没有 status_code，防御式读取
                status_code = getattr(e, "status_code", None)
                if status_code and status_code >= 500 and attempt < max_retries - 1:
                    time.sleep(2 ** attempt)
                else:
                    raise


class LiteLLM(LLM):
    """经 LiteLLM 的 LLM 后端，支持 100+ 家提供方。

    当目标提供方**不**兼容 OpenAI（AWS Bedrock、Google Vertex、
    Cohere 等），或你想在同一个接口下切换任意提供方时使用，
    只需更换模型字符串。
    这是「不兼容 OpenAI 就换后端」的兜底路径。

    设 litmus_PROVIDER=litellm，并使用 LiteLLM 的模型串，
    如 ``anthropic/claude-3-haiku``、``bedrock/anthropic.claude-v2``、
    ``vertex_ai/gemini-pro`` 等。
    """

    # __init__: LiteLLM 后端不新建 OpenAI 客户端，只记录字段
    def __init__(
        self,
        model: str,
        api_key: str | None = None,
        base_url: str | None = None,
        **kwargs,
    ):
        # 跳过 LLM.__init__，它会创建 OpenAI 客户端
        self.model = model
        self.api_key = api_key
        self.base_url = base_url
        self.extra = kwargs
        self.total_prompt_tokens = 0
        self.total_completion_tokens = 0
        self.total_cache_hit_tokens = 0  # 与父类同口径（DeepSeek 方言，无字段按 0）

    # _call_with_retry: 经 litellm 针对瞬时错误做重试（覆盖父类同签名方法）
    def _call_with_retry(self, params: dict, max_retries: int = 3):
        import litellm

        params["drop_params"] = True
        if self.api_key:
            params["api_key"] = self.api_key
        if self.base_url:
            params["api_base"] = self.base_url

        for attempt in range(max_retries):
            try:
                return litellm.completion(**params)
            except Exception as e:
                err = str(e).lower()
                is_transient = any(
                    kw in err
                    for kw in ["rate_limit", "timeout", "connection", "502", "503", "529"]
                )
                is_server = any(kw in err for kw in ["500", "502", "503", "504"])
                if (is_transient or is_server) and attempt < max_retries - 1:
                    time.sleep(2 ** attempt)
                else:
                    raise
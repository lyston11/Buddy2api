"""
proxy.py — 请求代理转发

功能：
  - 转发到 copilot.tencent.com/v2/chat/completions
  - 流式 SSE 原样转发
  - 非流式 SSE 聚合为单个 JSON
  - tool_calls 分片合并
  - usage 统计
  - 账号故障自动切换
"""

import asyncio
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import AsyncGenerator, Optional

import httpx

import buddy2api.database as db
import buddy2api.auth_manager as auth_manager
import buddy2api.account_pacing as account_pacing
import buddy2api.fingerprint as fingerprint
from buddy2api.paths import PROJECT_ROOT
from buddy2api.upstream_transport import client_scope
from buddy2api.reasoning_controls import (
    chat_reasoning_effort,
    resolve_reasoning_control,
    snap_workbuddy_effort,
    workbuddy_reasoning_effort,
)

BACKEND = "https://copilot.tencent.com"
RETRYABLE_STATUS_CODES = {408, 409, 425, 429, 500, 502, 503, 504}
# 账号级故障（换号就是解法）与链路级故障（换号换不掉）分开给额度：前者用满
# MAX_ACCOUNT_ATTEMPTS（必须大于账号池规模，见 auth_manager 里的注释），后者只给
# LINK_LEVEL_MAX_ATTEMPTS 次。502/503/504/408/425 是上游网关或链路信号，在账号
# 维度上不区分 —— 打满 8 个号等于把同一个故障重试 8 遍（2026-10-10 前实测：本机
# DNS 没配好导致全站 502 时，每次请求白跑 8 个号 + 7 次退避，近 7 天 62 条 502 全是这样）。
ACCOUNT_LEVEL_RETRY_STATUSES = {401, 403, 429}
LINK_LEVEL_MAX_ATTEMPTS = int(os.environ.get("CB_GATEWAY_LINK_RETRY_ATTEMPTS", "2"))

# 腾讯内容审核拦截时返回的固定话术特征（HTTP 200 + 正文是这段话）。
# 仅匹配短拒答，避免正常回答引用审查文案时被误标。
_AUDIT_PHRASE_GROUPS = (
    ("系统检测到", "敏感内容", "无法响应"),
    ("无法响应您的请求", "请检查后重新输入"),
    ("内容违规", "请检查后重新输入"),
    ("违规内容", "不能提供相关"),
)
_AUDIT_PREFIXES = (
    "系统检测到",
    "无法响应您的请求",
    "内容违规",
    "违规内容",
    "抱歉，系统检测到",
    "抱歉，无法响应",
)


def _looks_like_audit_block(text: str) -> bool:
    text = " ".join((text or "").split())
    if not text or len(text) > 240:
        return False
    if not text.startswith(_AUDIT_PREFIXES):
        return False
    return any(all(phrase in text for phrase in group) for group in _AUDIT_PHRASE_GROUPS)


# 工具停转（tool stall）检测与修复开关。
# 场景：agent 工具循环回合（请求带 tools 且历史含 role=tool），上游模型却以
# finish_reason=stop + 纯文本结束且未调用任何工具（issue #31 / #61）。
TOOL_STALL_RETRY = (
    os.environ.get("CB_GATEWAY_TOOL_STALL_RETRY", "1").strip().lower()
    not in {"0", "false", "no", "off"}
)
TOOL_STALL_FAIL_STREAM = (
    os.environ.get("CB_GATEWAY_TOOL_STALL_FAIL_STREAM", "0").strip().lower()
    in {"1", "true", "yes", "on"}
)

# 正文扣留窗口：正文累计超过这个字符数就放行转直通（见 _ContentHold）。
_CONTENT_HOLD_LIMIT = 400


def _request_has_tool_loop(body: dict) -> bool:
    """是否为 agent 工具循环回合：声明了 tools 且历史里存在工具结果。"""
    if not isinstance(body.get("tools"), list) or not body["tools"]:
        return False
    return any(
        isinstance(msg, dict) and msg.get("role") == "tool"
        for msg in (body.get("messages") or [])
    )


# 停转判定只认一个确定事实：上游一个字都没给。不看长度、也不看措辞 —— 2026-10-10 用
# logs.error_msg 复核近 7 天 647 条 tool_stall 记录：「短正文」和「正向话术」两条规则
# 命中的真停转是 0 条，全部是模型给出的完整短答案（结论、JSON 结果、收尾说明）。
# 代理层没有能力判断模型「是不是还想继续」，任何措辞启发式都是在猜，代价是拿一次
# 完整 prompt 去赌 —— 所以只保留「上游什么都没说」这个事实。
def _looks_like_stall_text(text: str) -> bool:
    """停转判定：正文（去空白后）为空才算。"""
    return not (text or "").strip()


def _is_tool_stall(body: dict, finish_reason, tool_calls: bool, text: str) -> bool:
    """判定一次上游完成是否属于工具停转（stall）。"""
    if not _request_has_tool_loop(body):
        return False
    if tool_calls:
        return False
    if (finish_reason or "stop") not in {"stop", None}:
        return False
    return _looks_like_stall_text(text)


def _event_content_chars(payload: dict) -> int:
    """本次 chunk 里正文（content）新增的字符数 —— 停转判定只看正文。"""
    total = 0
    for choice in payload.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if isinstance(delta, dict) and isinstance(delta.get("content"), str):
            total += len(delta["content"])
    return total


def _event_has_tool_calls(payload: dict) -> bool:
    """本次 chunk 是否带工具调用增量 —— 带了就说明不是停转。"""
    for choice in payload.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if isinstance(delta, dict) and delta.get("tool_calls"):
            return True
    return False


class _ContentHold:
    """工具回合的「正文扣留」缓冲。

    工具回合需要保留「模型停转时整轮重打」的能力（用 tool_choice=required 再问一次），
    而已经下发给客户端的字节收不回来。早期的做法是把上游整段响应收完再吐，代价是
    工具回合全程没有流式输出 —— 实测单轮静默 6~186 秒，客户端一个字都收不到。

    这里只扣住「有可能需要重打」的窗口：正文累计超过停转阈值就 flush 并转直通。
    停转判定只看正文（见 _is_tool_stall），不看 reasoning_content，所以推理内容始终
    即时下发 —— 客户端至少能立刻看到思考过程，而不是干等。

    阈值用原始字符数。判定（_looks_like_stall_text）已经不看长度了，这个阈值现在
    只决定「扣留多久」：正文写到这个量说明模型在正常输出，没必要继续扣着，早放行
    让客户端尽快看到。
    """

    def __init__(self, limit: int):
        self.limit = limit
        self.events: list[bytes] = []
        self.chars = 0
        self.released = False

    def feed(self, encoded: bytes, content_chars: int, has_tool_calls: bool) -> list[bytes]:
        """返回需要立刻下发的字节；仍在扣留时返回空列表。

        与正文无关的增量（典型是首包的 role、以及纯 reasoning_content）立即透传 ——
        推理内容即时下发是这个实现的关键收益，不能被扣留。只有在缓冲为空时才敢这么做，
        否则会打乱与已扣留正文的相对顺序。

        代价：一旦这一轮被判停转并重打，客户端会先收到一个多余的 role 增量。它不带
        正文也不带终止事件，客户端按 role 合并即可，属于可接受的噪声。
        """
        if self.released:
            return [encoded]
        if not self.events and not content_chars and not has_tool_calls:
            return [encoded]
        self.events.append(encoded)
        self.chars += content_chars
        if has_tool_calls or self.chars > self.limit:
            return self.flush()
        return []

    def flush(self) -> list[bytes]:
        """把扣留的事件全部下发，之后转直通。"""
        self.released = True
        pending, self.events = self.events, []
        return pending

    def drop(self) -> None:
        """丢弃扣留的事件（这一轮要重打，客户端不该看到它）。"""
        self.released = True
        self.events = []


def _is_retryable_status(status: int) -> bool:
    return status in RETRYABLE_STATUS_CODES or status in {401, 403}


def _plan_retry(
    status: int,
    attempt: int,
    max_attempts: int,
    link_failures: int,
    model_blocked: bool = False,
    account_unavailable: bool = False,
) -> tuple[bool, int]:
    """这一轮失败后要不要再换一个账号试，并返回更新后的链路级失败计数。

    账号级故障（401/403/429）换号就是解法，用满账号池额度；链路级故障
    （5xx/408/409/425）换号换不掉，只给 LINK_LEVEL_MAX_ATTEMPTS 次；「这个账号
    服务不了这个模型」不是账号故障，但换号同样有效，不占链路额度。

    `account_unavailable` 是上游明确说「这个号现在不能用」（14017/14018/11140…）：
    换号有效、额度用满账号池，同样不占链路额度 —— 它和 model_blocked 一样是
    「换个人就行」，只是被换掉的那个账号要吃长冷却。
    """
    if model_blocked or account_unavailable:
        return attempt < max_attempts - 1, link_failures
    if not _is_retryable_status(status):
        return False, link_failures
    if status not in ACCOUNT_LEVEL_RETRY_STATUSES:
        link_failures += 1
    if attempt >= max_attempts - 1:
        return False, link_failures
    return link_failures < LINK_LEVEL_MAX_ATTEMPTS, link_failures


def _plan_channel_retry(used: int) -> bool:
    """渠道校验失败后要不要换一套身份再打一次（见 _channel_verification_error）。

    11128 说的是「这次请求的头/体不像官方客户端发出的」，与账号无关：换账号没有
    意义（所有账号共用同一套指纹，换号照样被拒），换 profile 才是解法。所以只给
    一个独立额度、并且不改账号状态。
    """
    return used < CHANNEL_RETRY_LIMIT


# 失败分类：写进请求日志的 finish_reason，也是对外 error.code。
# 排障时能直接区分「上游 HTTP 报错」「连接断开」「流被截断」「SSE 解析不了」。
FAILURE_UPSTREAM_HTTP = "upstream_http"
FAILURE_UPSTREAM_DISCONNECT = "upstream_disconnect"
FAILURE_INCOMPLETE_STREAM = "incomplete_stream"
FAILURE_PARSE_ERROR = "parse_error"
# 上游渠道校验拒绝（见 _channel_verification_error）：不是账号故障，也不是链路故障，
# 而是「这一侧发出去的头/体不符合官方客户端形态」，单独一类便于排障。
FAILURE_CHANNEL = "channel_verification"
FAILURE_CLASSES = {
    FAILURE_UPSTREAM_HTTP,
    FAILURE_UPSTREAM_DISCONNECT,
    FAILURE_INCOMPLETE_STREAM,
    FAILURE_PARSE_ERROR,
    FAILURE_CHANNEL,
}


def _format_httpx_error(exc: BaseException) -> str:
    name = type(exc).__name__
    text = str(exc).strip()
    return f"{name}: {text}" if text else name


def _classify_http_status(status: int, raw: bytes) -> tuple[str, str]:
    body = raw.decode("utf-8", "replace").strip()
    if body:
        return FAILURE_UPSTREAM_HTTP, body[:500]
    return FAILURE_UPSTREAM_HTTP, f"upstream HTTP {status}, empty body"


def _failure_from_detail(detail, status: int) -> str:
    """非流式失败：优先用 error.code（如果已经是我们的类别），否则归为上游 HTTP。"""
    if isinstance(detail, dict):
        error = detail.get("error") if isinstance(detail.get("error"), dict) else detail
        if isinstance(error, dict):
            code = error.get("code")
            if code in FAILURE_CLASSES:
                return str(code)
    return FAILURE_UPSTREAM_HTTP


def _failure_log_message(failure: str, message: str) -> str:
    text = (message or "").strip()
    prefix = f"[{failure}] "
    if text.startswith(prefix):
        return text[:500]
    return (prefix + text)[:500]


# 上游说「这个模型在你这个账号上不可用」时返回的业务码。
# 实测两种文案，都是 HTTP 400：
#   model [default-model] service info not found          （这个站根本没有该模型）
#   model [gpt-5.6-sol] is only available for authorized users （有该模型但本账号无权）
# 国内站与国际站的模型集几乎不重叠，所以混装账号时这一定会发生。
_MODEL_UNAVAILABLE_CODE = 11102


def _model_unavailable_error(status: int, detail) -> bool:
    """判断上游拒绝的原因是不是「这个账号服务不了这个模型」。

    这类失败不是协议错误，也不是账号故障 —— 换个账号就能成功，所以必须当成
    「可换号」处理，而且不能给账号记失败（账号本身是好的）。
    """
    if status != 400 or not isinstance(detail, dict):
        return False
    node = detail.get("error") if isinstance(detail.get("error"), dict) else detail
    if node.get("code") == _MODEL_UNAVAILABLE_CODE:
        return True
    return str(node.get("msg") or node.get("message") or "").startswith("model [")


def _upstream_error_code(detail) -> int:
    """从上游错误体里取业务码（`error.data.code`，退化为 `error.code` / 顶层 code）。

    上游把真正的判定放在这个字段里，HTTP status 只是粗粒度包装：14017/14018 都是
    429，11140 是 403，11102 是 400 —— 只看 status 会把「账号废了」和「限流了」
    混成一件事（见 auth_manager.ACCOUNT_UNAVAILABLE_CODES 的注释）。
    """
    if not isinstance(detail, dict):
        return 0
    node = detail.get("error")
    if isinstance(node, dict):
        data = node.get("data")
        if isinstance(data, dict) and isinstance(data.get("code"), int):
            return data["code"]
        if isinstance(node.get("code"), int):
            return node["code"]
    if isinstance(detail.get("code"), int):
        return detail["code"]
    return 0


def _account_unavailable_code(status: int, detail) -> int:
    """上游是否明确说「这个账号本身不能用」，是则返回它的业务码。"""
    code = _upstream_error_code(detail)
    if code in auth_manager.ACCOUNT_UNAVAILABLE_CODES:
        return code
    return 0


# 上游的渠道校验：认为「这次请求不是官方客户端发出的」时的业务码。实测两种文案，
# 都是 HTTP 400（2026-10-24 逐头对照实测，见 fingerprint.py 开头）：
#   first message is not system prompt   首条消息不是 system
#   request illegal                      缺 X-Conversation-ID / -Request-ID / -Message-ID
# 判定依据只有我们这一侧的头与请求体，与账号本身无关 —— 不记账号失败、不耗换号额度，
# 换一套身份（app ↔ cli）重试一次才对。
_CHANNEL_VERIFICATION_CODE = 11128
CHANNEL_RETRY_LIMIT = 1


def _channel_verification_error(status: int, detail) -> bool:
    """上游是否以「渠道校验不通过」为由拒绝。"""
    if status != 400 or not isinstance(detail, dict):
        return False
    node = detail.get("error") if isinstance(detail.get("error"), dict) else detail
    if not isinstance(node, dict):
        return False
    if node.get("code") == _CHANNEL_VERIFICATION_CODE:
        return True
    text = str(node.get("msg") or node.get("message") or "").strip().lower()
    return "channel verification" in text or text.startswith("first message is not system")


async def _retry_delay(attempt: int):
    await asyncio.sleep(min(2.0, 0.25 * (2 ** attempt)))

PASSTHROUGH_BODY_KEYS = {
    "model", "messages", "tools", "tool_choice", "temperature",
    "max_tokens", "max_completion_tokens", "top_p", "stream",
    "stream_options", "stop", "presence_penalty", "frequency_penalty",
    "n", "response_format", "seed", "user", "reasoning_effort",
    "verbosity", "reasoning_summary",
}

_REASONING_DEFAULT_MODEL_IDS = frozenset({
    "deepseek-v4-pro",
    "deepseek-v4-flash",
})
_DEFAULT_REASONING_EFFORT = "high"
_VALID_REASONING_DEFAULTS = frozenset({"low", "high", "max"})
_BACKEND_ROLE_ALIASES = {
    "developer": "system",
}

DEEPSEEK_V41_FLASH_ID = "deepseek-v4.1-flash"

DEFAULT_MODELS = [
    {"id": "glm-5.2", "name": "GLM-5.2"},
    {"id": "glm-5.1", "name": "GLM-5.1"},
    {"id": "glm-5v-turbo", "name": "GLM-5V Turbo"},
    {"id": "kimi-k2.7", "name": "Kimi K2.7"},
    {"id": "kimi-k2.6", "name": "Kimi K2.6"},
    {"id": "kimi-k2.5", "name": "Kimi K2.5"},
    {"id": "deepseek-v4-pro", "name": "DeepSeek V4 Pro"},
    {"id": "deepseek-v4-flash", "name": "DeepSeek V4 Flash"},
    {
        "id": DEEPSEEK_V41_FLASH_ID,
        "name": "DeepSeek-V4.1-Flash",
        "context_window": 1_000_000,
        "max_output_tokens": 128_000,
        "supportsReasoning": True,
        "reasoning": {
            "supportedEfforts": ["low", "high", "max"],
            "defaultEffort": "high",
            "canDisableThinking": True,
        },
    },
    {"id": "minimax-m3-pay", "name": "MiniMax M3"},
    {"id": "hy3-preview-agent", "name": "HY3 Preview Agent"},
    {"id": "auto", "name": "Auto (auto routing)"},
]

# Built-in model aliases: alias_id -> backend_model_id
# Extended by user-defined aliases from database settings "model_aliases".
_BUILTIN_ALIASES = {
    # GPT-5.x 系列 → 映射到后端可用模型
    "gpt-5.5": "glm-5.2",
    "gpt-5.5-mini": "glm-5.1",
    "gpt-5.4": "glm-5.2",
    "gpt-5.4-mini": "glm-5.1",
    "gpt-5.4-codex": "glm-5.2",
    "gpt-5.1": "glm-5.2",
    "gpt-5.1-codex": "glm-5.2",
    "gpt-5": "glm-5.2",
    "gpt-5-mini": "glm-5.1",
    # GPT-4.x 系列
    "gpt-4o": "glm-5.2",
    "gpt-4o-mini": "glm-5.1",
    "gpt-4-turbo": "glm-5.2",
    "gpt-4": "glm-5.2",
    "gpt-4.1": "glm-5.2",
    "gpt-4.1-mini": "glm-5.1",
    "gpt-3.5-turbo": "glm-5.1",
    # o 系列推理模型
    "o3": "deepseek-v4-pro",
    "o3-mini": "deepseek-v4-flash",
    "o4-mini": "deepseek-v4-pro",
    "o1": "deepseek-v4-pro",
    "o1-mini": "deepseek-v4-flash",
    # Claude 系列
    "claude-3.5-sonnet": "deepseek-v4-pro",
    "claude-3-haiku": "deepseek-v4-flash",
    "claude-sonnet-4": "deepseek-v4-pro",
    "claude-opus-4": "deepseek-v4-pro",
    # DeepSeek
    "deepseek-chat": "deepseek-v4-pro",
    "deepseek-coder": "deepseek-v4-pro",
    "deepseek-r1": "deepseek-v4-pro",
    # Moonshot
    "moonshot-v1-128k": "kimi-k2.7",
    "moonshot-v1-32k": "kimi-k2.6",
}


def resolve_model_alias(model: str) -> str:
    """Resolve a WorkBuddy alias to its real backend model ID."""
    import buddy2api.aliases as aliases

    return aliases.resolve("workbuddy", model)


def _configured_reasoning_default(model: str) -> str | None:
    """Return the configured reasoning default for supported DeepSeek V4 models."""
    if model not in _REASONING_DEFAULT_MODEL_IDS:
        return None
    value = os.environ.get(
        "CB_GATEWAY_DEFAULT_REASONING_EFFORT",
        _DEFAULT_REASONING_EFFORT,
    ).strip().lower()
    return value if value in _VALID_REASONING_DEFAULTS else None


# 模型 → 上游声明的思考档位。缓存在这里而不是每次遍历目录：建请求体是每个请求的
# 热路径（`catalog.current_models` 要读 settings、合并手动项、过一遍墓碑过滤），
# 而档位表几乎不变。TTL 取与站点计费画像相同的 60s，刷新目录后 1 分钟内自然生效。
_EFFORT_DIALECT_TTL = 60.0
_effort_dialect_lock = threading.Lock()
_effort_dialect_cache: tuple[float, dict[str, list[str]]] = (0.0, {})


def _workbuddy_effort_dialect() -> dict[str, list[str]]:
    """目录里每个模型声明的 supportedEfforts（小写化）；带 60s 缓存。"""
    global _effort_dialect_cache
    now = time.time()
    with _effort_dialect_lock:
        stamp, cached = _effort_dialect_cache
        if now - stamp < _EFFORT_DIALECT_TTL:
            return cached
    mapping: dict[str, list[str]] = {}
    try:
        import buddy2api.catalog as catalog

        for item in catalog.current_models("workbuddy"):
            if not isinstance(item, dict):
                continue
            mid = str(item.get("id") or "").strip()
            reasoning = item.get("reasoning")
            efforts = reasoning.get("supportedEfforts") if isinstance(reasoning, dict) else None
            if not mid or not isinstance(efforts, list):
                continue
            clean = [
                str(value).strip().lower()
                for value in efforts
                if isinstance(value, str) and value.strip()
            ]
            if clean:
                mapping[mid] = clean
    except Exception:
        mapping = {}
    with _effort_dialect_lock:
        _effort_dialect_cache = (now, mapping)
    return mapping


def _workbuddy_supported_efforts(model: str) -> list[str] | None:
    """目录里该模型声明的思考档位；未声明时返回 None（不猜测、不改方言）。

    只读本地目录、不打上游：目录由「一键读取供应模型」写入，转发热路径不能为此发
    网络请求。目录缺失或该模型没有 supportedEfforts 时返回 None，调用方回退到
    固定方言表（与旧行为一致）。
    """
    mid = str(model or "").strip()
    if not mid:
        return None
    return _workbuddy_effort_dialect().get(mid)


# 上游要求第一条消息必须是 system prompt，否则返回
# {"code":11128,"msg":"first message is not system prompt"}。
# 客户端（如 pi 的标题生成请求）不一定带 system，缺失时这里补一条。
# 用 CB_GATEWAY_SYSTEM_PROMPT 覆盖文案；设为 off/none/false/0 可关闭注入。
_DEFAULT_SYSTEM_PROMPT = "You are a helpful assistant."
_SYSTEM_PROMPT_DISABLED = {"off", "none", "false", "0", ""}


def _fallback_system_prompt() -> str:
    value = os.environ.get("CB_GATEWAY_SYSTEM_PROMPT")
    if value is None:
        return _DEFAULT_SYSTEM_PROMPT
    value = value.strip()
    return "" if value.lower() in _SYSTEM_PROMPT_DISABLED else value


def _ensure_leading_system_message(messages):
    """保证首条消息是 system；上游不接受首条非 system 的请求。"""
    if not isinstance(messages, list) or not messages:
        return messages
    first = messages[0]
    if isinstance(first, dict) and first.get("role") == "system":
        return messages
    prompt = _fallback_system_prompt()
    if not prompt:
        return messages
    return [{"role": "system", "content": prompt}, *messages]


# 上游在 thinking 模式下要求历史里的 assistant 消息回传 reasoning_content，否则返回
# {"code":11155,"msg":"the reasoning content from the previous turn must be
# passed back in thinking mode"}。
# 客户端（pi / opencode / DSH 等）在跨模型续聊时会把上一轮的 reasoning 降级成普通
# 文本，导致该字段整体缺失；缺失时这里补一个空串占位。
# 用 CB_GATEWAY_REASONING_PASSTHROUGH=off 可关闭。
_DISABLED_VALUES = {"off", "none", "false", "0", ""}


def _reasoning_passthrough_enabled() -> bool:
    value = os.environ.get("CB_GATEWAY_REASONING_PASSTHROUGH")
    if value is None:
        return True
    return value.strip().lower() not in _DISABLED_VALUES


def _thinking_mode_enabled(reasoning_effort) -> bool:
    """判断本次请求是否真的处于思考模式。"""
    if not reasoning_effort:
        return False
    return str(reasoning_effort).strip().lower() not in {"none", "off", "disabled"}


def _ensure_reasoning_content_on_assistant_messages(messages, thinking_enabled: bool):
    """thinking 模式下为缺失 reasoning_content 的 assistant 消息补空串占位。

    显式的 null 也当成缺失：上游只看到字段值，null 与「没有这个字段」对它没有区别，
    而客户端（opencode 一类）序列化时确实会写出 null。
    """
    if not thinking_enabled or not _reasoning_passthrough_enabled():
        return messages
    if not isinstance(messages, list):
        return messages
    patched: list = []
    changed = False
    for message in messages:
        if (
            isinstance(message, dict)
            and message.get("role") == "assistant"
            and message.get("reasoning_content") is None
        ):
            message = {**message, "reasoning_content": ""}
            changed = True
        patched.append(message)
    return patched if changed else messages


# 国际站（www.workbuddy.ai）在 thinking 模式下校验的字段名是 `reasoning`，不是它自己在
# 流式增量里下发的 `reasoning_content` —— 两者同名不同向，实测（2026-09-20）：
#   - 只有 reasoning_content（真内容也一样）→ 400 code 11155；
#   - 改为/补上 reasoning                          → 200；
#   - 两个都带（内容相同）                            → 200（国内站同样接受）。
# 触发条件（逐项实测固定的结构规则）：thinking 模式开启、请求带 tools、最后一条消息
# 不是 user（即正在续接一次未完成的回合），且「最后一条 user 之后的第一条纯文本
# assistant 消息」（无 tool_calls）缺 reasoning 或为空。
# 例如「文本 assistant → tool_calls assistant → tool」这个最常见的工具回合续聊，
# 只要第一条 assistant 缺该字段就整请求被拒——这与 reasoning_content 无关，
# 所以此前补 reasoning_content 的修法对它无效。
# 占位值用单个空格：上游只要求字段非空，而空白不携带任何语义，对模型的干扰最小。
_REASONING_FIELD_PLACEHOLDER = " "


# 上游对 assistant(tool_calls) → tool 的配对是硬校验：一条 tool 消息的 tool_call_id
# 必须紧跟在声明了它的那条 assistant 之后，否则整请求 400 code 11133
# （extError.code=model_param_invalid，实测 2026-09-30）。
# 客户端的会话历史被压缩/裁剪后，会留下「没有任何 assistant 声明过」的孤儿 tool 消息
# （pi 的长会话实测 1089 条消息里 97 条孤儿），这类消息对上游无意义，直接丢弃。
# 不做「补一条 assistant」的修复：没有真实的 tool_call 参数，补出来的调用会污染上下文。
def _drop_orphan_tool_messages(messages):
    """丢弃没有对应 assistant tool_calls 的 tool 消息。"""
    if not isinstance(messages, list) or not messages:
        return messages
    pending: set = set()
    cleaned: list = []
    changed = False
    for message in messages:
        if not isinstance(message, dict):
            cleaned.append(message)
            continue
        role = message.get("role")
        if role == "assistant":
            # 新的 assistant 覆盖上一轮的待配对集合：更早未配对的 tool 消息已成为孤儿。
            pending = {
                tool_call.get("id")
                for tool_call in (message.get("tool_calls") or [])
                if isinstance(tool_call, dict) and tool_call.get("id")
            }
            cleaned.append(message)
        elif role == "tool":
            tool_call_id = message.get("tool_call_id")
            if tool_call_id in pending:
                pending.discard(tool_call_id)
                cleaned.append(message)
            else:
                changed = True
        else:
            cleaned.append(message)
    return cleaned if changed else messages


def _ensure_reasoning_field_for_continuation(messages, thinking_enabled: bool, has_tools: bool):
    """给「最后一条 user 之后的首条纯文本 assistant 消息」补上非空 reasoning。

    只改这一条：实测同一份请求，改动位置不对（例如把 reasoning 加在带 tool_calls 的
    assistant 上、或加在最后一条 user 之前）都不能解决 11155。
    """
    if not thinking_enabled or not has_tools or not _reasoning_passthrough_enabled():
        return messages
    if not isinstance(messages, list) or not messages:
        return messages
    if isinstance(messages[-1], dict) and messages[-1].get("role") == "user":
        # 最后一条是 user：这是新回合的开始，不需要回传上一轮的推理。
        return messages

    last_user = -1
    for index, message in enumerate(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            last_user = index

    for index in range(last_user + 1, len(messages)):
        message = messages[index]
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        if message.get("tool_calls"):
            # 带 tool_calls 的 assistant 不参与这条校验（给它加反而没用）。
            continue
        existing = str(message.get("reasoning") or "")
        if existing.strip():
            return messages
        # 有真实推理就镜像过去（不造假）；否则用最小占位值满足上游的非空要求。
        source = str(message.get("reasoning_content") or "")
        patched = list(messages)
        patched[index] = {
            **message,
            "reasoning": source if source.strip() else _REASONING_FIELD_PLACEHOLDER,
        }
        return patched
    return messages


def build_backend_body(payload: dict) -> dict:
    reasoning_control = resolve_reasoning_control(payload)
    body = {k: payload[k] for k in PASSTHROUGH_BODY_KEYS if k in payload}
    messages = body.get("messages")
    if isinstance(messages, list):
        body["messages"] = [
            {
                **message,
                "role": _BACKEND_ROLE_ALIASES.get(message.get("role"), message.get("role")),
            }
            if isinstance(message, dict) and message.get("role") in _BACKEND_ROLE_ALIASES
            else message
            for message in messages
        ]
        # 角色归一化之后再补 system，避免 developer 被映射成 system 时重复插入
        body["messages"] = _ensure_leading_system_message(body["messages"])
        # 必须在补 reasoning_content / reasoning 之前：孤儿 tool 消息先清掉，
        # 否则后面的补齐逻辑会对着无效历史做判断。
        body["messages"] = _drop_orphan_tool_messages(body["messages"])
    # Resolve model alias before forwarding
    raw_model = body.get("model", "auto")
    body["model"] = resolve_model_alias(raw_model)
    body.pop("reasoning_effort", None)
    if reasoning_control.mode == "default":
        default_reasoning = _configured_reasoning_default(body["model"])
        if default_reasoning:
            body["reasoning_effort"] = default_reasoning
    else:
        # WorkBuddy 每个模型的思考档位方言由上游自己声明（目录里的 supportedEfforts）：
        # deepseek-v4.1-flash 是 [low, high, max]、glm-5.2 是 [high, xhigh]、
        # gpt-5.6-sol 是 [low, medium, high, xhigh, max] —— 并不统一。
        # 以前只对两个写死的模型 ID 做方言投影，其余模型把标准档位（xhigh / medium /
        # minimal）**原样透传**给上游。上游不会因此报错，但实测 deepseek-v4.1-flash
        # 的 `xhigh` 与 `low` 思考 token 数无法区分（21-27 vs 21-34）——无论上游是
        # 忽略未知值还是等价处理，结果都是「已经调到最高，实际并没有变强」。
        # 所以只能按上游自己声明的档位表发值。
        # 只在目录**确实声明**了 supportedEfforts 时才吸附；没声明就维持旧的透传语义，
        # 不凭猜测改别人的方言。
        supported = _workbuddy_supported_efforts(body["model"])
        if supported is not None:
            reasoning_effort = snap_workbuddy_effort(reasoning_control, supported)
        elif body["model"] in _REASONING_DEFAULT_MODEL_IDS:
            reasoning_effort = workbuddy_reasoning_effort(reasoning_control)
        else:
            reasoning_effort = chat_reasoning_effort(reasoning_control)
        if reasoning_effort:
            body["reasoning_effort"] = reasoning_effort
    # 思考模式下上游要求回传 reasoning_content，缺失会导致 11155。
    # 放在这里是因为此时 reasoning_effort 才最终确定。
    if isinstance(body.get("messages"), list):
        thinking_enabled = _thinking_mode_enabled(body.get("reasoning_effort"))
        body["messages"] = _ensure_reasoning_content_on_assistant_messages(
            body["messages"],
            thinking_enabled,
        )
        # 国际站校验的是 `reasoning` 字段名（见该函数注释），与上面补 reasoning_content
        # 是两件事：这条不修，工具回合续聊在国际站会被 11155 整请求拒绝。
        body["messages"] = _ensure_reasoning_field_for_continuation(
            body["messages"],
            thinking_enabled,
            has_tools=bool(body.get("tools")),
        )
    body["stream"] = True
    if "stream_options" not in body:
        body["stream_options"] = {"include_usage": True}
    return body


def get_all_aliases() -> dict:
    """Return merged WorkBuddy aliases (built-in + user-defined)."""
    import buddy2api.aliases as aliases

    return aliases.merged_map("workbuddy")


_DEBUG_REJECT_DIR = os.environ.get("CB_GATEWAY_DEBUG_REJECT_DIR", "").strip()
_DEBUG_REJECT_KEEP = 20


def _describe_reasoning_content(message: dict):
    """区分「没这个字段」/「null」/「空串」/「有值」——排查 11155 时这四者意义完全不同。"""
    if "reasoning_content" not in message:
        return "missing"
    value = message.get("reasoning_content")
    if value is None:
        return "null"
    if value == "":
        return "empty"
    return "present"


def _dump_rejected_request(
    body: dict,
    status: int,
    raw_error: bytes,
    *,
    url: str = "",
    account_id: Optional[int] = None,
) -> None:
    """上游返回 4xx 时把请求体落盘，便于定位协议类报错（如 11155）。

    默认写入 <项目目录>/debug_rejects，最多保留最近 20 份；
    用 CB_GATEWAY_DEBUG_REJECT_DIR=off 可关闭。

    一并记下实际打出去的 URL 与账号 id —— 否则拿到一份 401 样本也无从判断是哪个
    账号、发到了哪个站点（混装国内/国际账号时这正是最需要的信息）。
    """
    if status < 400 or status >= 500:
        return
    target = _DEBUG_REJECT_DIR or str(PROJECT_ROOT / "debug_rejects")
    if target.strip().lower() in _DISABLED_VALUES:
        return
    try:
        directory = Path(target)
        directory.mkdir(parents=True, exist_ok=True)
        messages = body.get("messages")
        summary = (
            [
                {
                    "role": message.get("role"),
                    "reasoning_content": _describe_reasoning_content(message),
                    "tool_calls": len(message.get("tool_calls") or []),
                }
                for message in messages
                if isinstance(message, dict)
            ]
            if isinstance(messages, list)
            else []
        )
        token = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
        path = directory / f"reject-{status}-{token}.json"
        path.write_text(
            json.dumps(
                {
                    "status": status,
                    "error": raw_error.decode("utf-8", "replace")[:2000],
                    "url": url,
                    "account_id": account_id,
                    "model": body.get("model"),
                    "reasoning_effort": body.get("reasoning_effort"),
                    "messages_summary": summary,
                    "body": body,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        stale = sorted(directory.glob("reject-*.json"), key=lambda p: p.stat().st_mtime)
        for old in stale[:-_DEBUG_REJECT_KEEP]:
            try:
                old.unlink()
            except OSError:
                pass
        print(f"[debug] 上游拒绝的请求已保存: {path}")
    except Exception as exc:  # 诊断辅助不应影响主流程
        print(f"[debug] 保存被拒请求失败: {exc}")


def _error_payload(message: str, failure: str, status: int | None = None) -> dict:
    error = {
        "message": (message or "")[:500],
        "type": "upstream_error",
        "code": failure,
    }
    if status is not None:
        error["status"] = status
    return {"error": error}


def _safe_err(raw: bytes, status: int) -> dict:
    failure, fallback = _classify_http_status(status, raw)
    try:
        detail = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return _error_payload(fallback, failure, status)
    if not isinstance(detail, dict):
        return _error_payload(fallback, failure, status)
    error = detail.get("error")
    if isinstance(error, dict):
        merged = dict(error)
        merged.setdefault("type", "upstream_error")
        merged.setdefault("code", failure)
        if not str(merged.get("message") or "").strip():
            merged["message"] = fallback
        return {**detail, "error": merged}
    if not raw.strip():
        return _error_payload(fallback, failure, status)
    return detail


def _err_sse_event(raw: bytes, status: int, failure: str | None = None) -> bytes:
    msg = raw.decode("utf-8", "replace")[:500]
    payload = json.dumps({
        "error": {
            "message": msg,
            "type": "upstream_error",
            "code": failure or str(status),
        }
    })
    event = f"data: {payload}\n\ndata: [DONE]\n\n"
    return event.encode("utf-8")


def _json_sse_event(payload: dict) -> bytes:
    return ("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8")


def _has_terminal_choice(payload: dict) -> bool:
    choices = payload.get("choices")
    if not isinstance(choices, list):
        return False
    return any(
        isinstance(choice, dict) and bool(choice.get("finish_reason"))
        for choice in choices
    )


_MAX_SSE_EVENT_BYTES = 8 * 1024 * 1024


class _ChatStreamObserver:
    """Track completion state while Chat Completions SSE is normalized."""

    def __init__(self, fallback_model: str, expected_choices: int = 1):
        self.fallback_model = fallback_model
        if not isinstance(expected_choices, int) or isinstance(expected_choices, bool):
            expected_choices = 1
        self.expected_choice_indices = set(range(expected_choices if 1 <= expected_choices <= 128 else 1))
        self.seen_done = False
        self.saw_chat_chunk = False
        self.upstream_error = False
        self.upstream_error_event: dict | None = None
        self.finish_reasons: dict[int, str | None] = {}
        self.closed_choices: set[int] = set()
        self.content_choices: set[int] = set()
        self.reasoning_choices: set[int] = set()
        self.tool_call_choices: set[int] = set()
        self.tool_calls: dict[tuple[int, int], dict] = {}
        self.malformed_data_event = False
        self.parser_error: str | None = None
        self.usage: dict = {}
        self.content_parts: list[str] = []
        self.metadata: dict = {}

    def observe_event(self, data: bytes) -> dict | None:
        if data.strip() == b"[DONE]":
            self.seen_done = True
            return None
        if self.seen_done:
            self.parser_error = "The upstream sent data after the [DONE] event."
            return None
        try:
            obj = json.loads(data)
        except (json.JSONDecodeError, UnicodeDecodeError):
            self.malformed_data_event = True
            return None
        if not isinstance(obj, dict):
            self.malformed_data_event = True
            return None

        if "error" in obj and obj["error"] is not None:
            self.upstream_error = True
            self.upstream_error_event = obj
            return None

        choices = obj.get("choices")
        is_chat_chunk = obj.get("object") == "chat.completion.chunk" or "choices" in obj
        if is_chat_chunk and not isinstance(choices, list):
            self.parser_error = "The upstream Chat Completions chunk had an invalid choices field."
            return None
        if is_chat_chunk:
            self.saw_chat_chunk = True
            for key in ("id", "created", "model", "system_fingerprint", "service_tier"):
                if key in obj:
                    self.metadata[key] = obj[key]

        event_usage = obj.get("usage")
        if event_usage is not None and not isinstance(event_usage, dict):
            self.parser_error = "The upstream Chat Completions chunk had invalid usage data."
            return None
        if isinstance(event_usage, dict):
            self.usage.update(event_usage)
        if not is_chat_chunk:
            self.parser_error = "The upstream SSE event was not a Chat Completions chunk."
            return None

        validated_choices: list[tuple[int, dict, str | None]] = []
        event_choice_indices: set[int] = set()
        for choice in choices:
            if not isinstance(choice, dict):
                self.parser_error = "The upstream Chat Completions chunk contained an invalid choice."
                return None
            index = choice.get("index", 0)
            if not isinstance(index, int) or isinstance(index, bool):
                self.parser_error = "The upstream Chat Completions choice had an invalid index."
                return None
            if index not in self.expected_choice_indices:
                self.parser_error = "The upstream Chat Completions choice index was not requested."
                return None
            if index in event_choice_indices:
                self.parser_error = "The upstream Chat Completions chunk repeated a choice index."
                return None
            event_choice_indices.add(index)
            if index in self.closed_choices:
                self.parser_error = "The upstream sent another delta after a choice had finished."
                return None
            reason = choice.get("finish_reason")
            if reason == "":
                reason = None
                choice["finish_reason"] = None
            elif reason is not None and not isinstance(reason, str):
                self.parser_error = "The upstream Chat Completions choice had an invalid finish reason."
                return None
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                self.parser_error = "The upstream Chat Completions choice had an invalid delta."
                return None
            for content_field in ("content", "reasoning_content"):
                content = delta.get(content_field)
                if content is not None and not isinstance(content, str):
                    self.parser_error = (
                        f"The upstream Chat Completions choice had invalid {content_field}."
                    )
                    return None
            tool_deltas = delta.get("tool_calls")
            if tool_deltas is not None and not isinstance(tool_deltas, list):
                self.parser_error = "The upstream Chat Completions choice had invalid tool calls."
                return None
            if isinstance(tool_deltas, list):
                for position, tool_delta in enumerate(tool_deltas):
                    if not isinstance(tool_delta, dict):
                        self.parser_error = "The upstream tool call stream contained an invalid delta."
                        return None
                    tool_index = tool_delta.get("index", position)
                    if (
                        not isinstance(tool_index, int)
                        or isinstance(tool_index, bool)
                        or tool_index < 0
                    ):
                        self.parser_error = "The upstream tool call stream had an invalid index."
                        return None
                    call_id = tool_delta.get("id")
                    if call_id is not None and (not isinstance(call_id, str) or not call_id):
                        self.parser_error = "The upstream tool call stream had an invalid call id."
                        return None
                    call_type = tool_delta.get("type")
                    if call_type is not None and call_type != "function":
                        self.parser_error = "The upstream tool call stream had an invalid call type."
                        return None
                    function = tool_delta.get("function")
                    if function is not None and not isinstance(function, dict):
                        self.parser_error = "The upstream tool call stream had an invalid function."
                        return None
                    if isinstance(function, dict):
                        name = function.get("name")
                        if name == "":
                            function.pop("name", None)
                            name = None
                        elif name is not None and not isinstance(name, str):
                            self.parser_error = "The upstream tool call stream had an invalid function name."
                            return None
                        arguments = function.get("arguments")
                        if arguments is not None and not isinstance(arguments, str):
                            self.parser_error = "The upstream tool call stream had invalid arguments."
                            return None
            validated_choices.append((index, delta, reason))

        for index, delta, reason in validated_choices:
            self.finish_reasons.setdefault(index, None)
            if reason:
                self.finish_reasons[index] = reason
                self.closed_choices.add(index)
            content = delta.get("content")
            if content:
                self.content_parts.append(content)
                self.content_choices.add(index)
            if delta.get("reasoning_content"):
                self.reasoning_choices.add(index)
            tool_deltas = delta.get("tool_calls")
            if tool_deltas is None:
                continue
            if tool_deltas:
                self.tool_call_choices.add(index)
            for position, tool_delta in enumerate(tool_deltas):
                tool_index = tool_delta.get("index", position)
                state = self.tool_calls.setdefault(
                    (index, tool_index),
                    {"id": None, "name": None, "arguments": ""},
                )
                call_id = tool_delta.get("id")
                if call_id:
                    if state["id"] not in (None, call_id):
                        self.parser_error = "The upstream tool call stream changed a call id."
                        return None
                    state["id"] = call_id
                function = tool_delta.get("function")
                if function is None:
                    continue
                name = function.get("name")
                if name:
                    if state["name"] not in (None, name):
                        self.parser_error = "The upstream tool call stream changed a function name."
                        return None
                    state["name"] = name
                arguments = function.get("arguments")
                if arguments is None:
                    continue
                state["arguments"] += arguments
        return obj

    def missing_finish_choices(self) -> list[int]:
        return sorted(index for index, reason in self.finish_reasons.items() if not reason)

    def failure_class(self, message: str) -> str:
        """把 eof_error() 的文案归到失败类别。只有真·协议错算解析错。"""
        if self.parser_error or self.malformed_data_event:
            return FAILURE_PARSE_ERROR
        if self.upstream_error:
            return FAILURE_UPSTREAM_HTTP
        text = (message or "").lower()
        if "malformed sse" in text or "incomplete json" in text:
            return FAILURE_PARSE_ERROR
        return FAILURE_INCOMPLETE_STREAM

    def eof_error(self) -> str | None:
        if self.parser_error:
            return self.parser_error
        if self.malformed_data_event:
            return "The upstream stream ended with a malformed SSE JSON event."
        if self.upstream_error:
            return "The upstream returned an error event in an HTTP 200 stream."
        if not self.saw_chat_chunk:
            return "The upstream stream ended without a Chat Completions chunk."
        missing_choices = self.expected_choice_indices.difference(self.finish_reasons)
        if missing_choices:
            return "The upstream stream ended before all requested choices were received."
        for choice_index, reason in self.finish_reasons.items():
            if reason == "tool_calls" and choice_index not in self.tool_call_choices:
                return "The upstream ended with tool_calls but did not provide a tool call."
            if choice_index in self.tool_call_choices and reason not in {
                None,
                "tool_calls",
                "length",
                "content_filter",
            }:
                return "The upstream tool call stream ended with an inconsistent finish reason."
            if not reason and choice_index not in self.tool_call_choices:
                return "The upstream stream ended before the choice received a finish reason."
        for choice_index in self.tool_call_choices:
            calls = [
                state
                for (current_choice, _), state in self.tool_calls.items()
                if current_choice == choice_index
            ]
            if not calls:
                return "The upstream tool call stream ended before the tool call was identified."
            for state in calls:
                if self.finish_reasons.get(choice_index) in {"length", "content_filter"}:
                    continue
                if not state["id"] or not state["name"]:
                    return "The upstream tool call stream ended before the tool call was complete."
                try:
                    arguments = json.loads(state["arguments"])
                except (json.JSONDecodeError, RecursionError, TypeError):
                    return "The upstream tool call stream ended with incomplete JSON arguments."
                if not isinstance(arguments, dict):
                    return "The upstream tool call arguments were not a JSON object."
        for choice_index, reason in self.finish_reasons.items():
            if (
                reason not in {"length", "content_filter"}
                and choice_index not in self.content_choices
                and choice_index not in self.reasoning_choices
                and choice_index not in self.tool_call_choices
            ):
                return "The upstream choice ended without content, reasoning, or a tool call."
        return None

    def terminal_event(self, choice_indices: list[int]) -> bytes:
        payload = {
            "id": self.metadata.get("id") or "chatcmpl-" + os.urandom(12).hex(),
            "object": "chat.completion.chunk",
            "created": self.metadata.get("created") or int(time.time()),
            "model": self.metadata.get("model") or self.fallback_model,
            "choices": [
                {
                    "index": index,
                    "delta": {},
                    "finish_reason": "tool_calls" if index in self.tool_call_choices else "stop",
                }
                for index in choice_indices
            ],
        }
        for key in ("system_fingerprint", "service_tier"):
            if key in self.metadata:
                payload[key] = self.metadata[key]
        return _json_sse_event(payload)


class _SSEEventDecoder:
    """Decode complete SSE data fields from arbitrary byte chunks."""

    def __init__(self):
        self.parser_error: str | None = None
        self._buffer = b""
        self._data_lines: list[bytes] = []
        self._event_bytes = 0

    def feed(self, chunk: bytes) -> list[bytes]:
        if self.parser_error:
            return []
        self._buffer += chunk
        events: list[bytes] = []
        while True:
            line = self._take_line()
            if line is None:
                break
            event = self._consume_line(line)
            if event is not None:
                events.append(event)
            if self.parser_error:
                break
        if not self.parser_error and len(self._buffer) > _MAX_SSE_EVENT_BYTES:
            self._fail("The upstream SSE line exceeded the 8 MiB limit.")
        return events

    def finish(self) -> list[bytes]:
        if self.parser_error:
            return []
        events: list[bytes] = []
        while True:
            line = self._take_line(final=True)
            if line is None:
                break
            event = self._consume_line(line)
            if event is not None:
                events.append(event)
            if self.parser_error:
                return events
        if self._data_lines:
            events.append(b"\n".join(self._data_lines))
            self._data_lines = []
            self._event_bytes = 0
        return events

    def _take_line(self, *, final: bool = False) -> bytes | None:
        for index, value in enumerate(self._buffer):
            if value == 0x0A:
                line = self._buffer[:index]
                self._buffer = self._buffer[index + 1:]
                return line[:-1] if line.endswith(b"\r") else line
            if value == 0x0D:
                if index + 1 == len(self._buffer) and not final:
                    return None
                end = index + 2 if self._buffer[index + 1:index + 2] == b"\n" else index + 1
                line = self._buffer[:index]
                self._buffer = self._buffer[end:]
                return line
        if final and self._buffer:
            line = self._buffer
            self._buffer = b""
            return line
        return None

    def _consume_line(self, line: bytes) -> bytes | None:
        if len(line) > _MAX_SSE_EVENT_BYTES:
            self._fail("The upstream SSE line exceeded the 8 MiB limit.")
            return None
        if not line:
            if not self._data_lines:
                return None
            event = b"\n".join(self._data_lines)
            self._data_lines = []
            self._event_bytes = 0
            return event
        if not line.startswith(b"data:"):
            return None
        data = line[5:]
        if data.startswith(b" "):
            data = data[1:]
        self._event_bytes += len(data) + 1
        if self._event_bytes > _MAX_SSE_EVENT_BYTES:
            self._fail("The upstream SSE event exceeded the 8 MiB limit.")
            return None
        self._data_lines.append(data)
        return None

    def _fail(self, message: str) -> None:
        self.parser_error = message
        self._buffer = b""
        self._data_lines = []
        self._event_bytes = 0


def _usage_cached_tokens(usage: dict) -> int:
    """从上游 usage 提取缓存命中 token，兼容各家字段名。"""
    if not isinstance(usage, dict):
        return 0
    details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    candidates = (
        usage.get("prompt_cache_hit_tokens"),
        details.get("cached_tokens") if isinstance(details, dict) else None,
        usage.get("cache_read_input_tokens"),
    )
    values = [int(v) for v in candidates if isinstance(v, (int, float)) and v > 0]
    return max(values, default=0)


def _log_request(api_key_info, account, model_name, stream,
                  prompt_t, completion_t, total_t, credit,
                  finish_reason, status_code, error_msg, t0,
                  increment_usage: bool = True, cached_t: int = 0,
                  attempts: int = 1):
    elapsed_ms = int((time.time() - t0) * 1000)
    log_data = {
        "api_key_id": api_key_info["id"] if api_key_info else None,
        "api_key_name": api_key_info["name"] if api_key_info else None,
        "account_id": account["id"] if account else None,
        "account_name": account.get("name") if account else None,
        "provider": (account.get("provider") if account else None)
        or (api_key_info.get("_bind_channel") if api_key_info else None)
        or "workbuddy",
        "model": model_name,
        "stream": 1 if stream else 0,
        "prompt_tokens": prompt_t,
        "completion_tokens": completion_t,
        "total_tokens": total_t,
        "credit": credit,
        "cached_tokens": cached_t,
        "finish_reason": finish_reason,
        "duration_ms": elapsed_ms,
        "status_code": status_code,
        "error_msg": error_msg,
        "attempts": attempts,
        "increment_usage": increment_usage,
    }
    try:
        db.record_request(log_data)
    except Exception:
        pass
    # 日用量软上限提醒（见 account_pacing）：同一个账号每天只报一次，不改路由。
    # 放在落库之后，计数才能包含刚写完的这一条。
    if account and status_code == 200:
        try:
            note = account_pacing.note_daily_usage(
                account["id"], db.account_daily_requests(account["id"])
            )
            if note:
                print(note, file=sys.stderr)
        except Exception:
            pass


async def _json_chat_with_stall_retry(
    body: dict,
    api_key_info: Optional[dict],
    model_name: str,
) -> tuple:
    tried_ids: set[int] = set()
    # 重试额度必须大于「可用账号数」：按模型限流时，前几个账号可能都在限额中，
    # 固定 3 次会让健康账号永远轮不到（见 MAX_ACCOUNT_ATTEMPTS 的注释）。
    max_retries = max(3, auth_manager.MAX_ACCOUNT_ATTEMPTS)
    last_error = None
    link_failures = 0
    channel_retries = 0
    # 渠道校验失败要换身份重试，但账号必须不变（11128 与账号无关），
    # 所以这里记住它、下一轮直接用，不让选号器换一家。
    channel_account: Optional[dict] = None

    for attempt in range(max_retries):
        if channel_account is not None:
            account, channel_account = channel_account, None
        else:
            account = await auth_manager.pick_account_with_fallback(
                tried_ids, model=body.get("model")
            )
        if not account:
            break

        tried_ids.add(account["id"])
        headers = await auth_manager.get_valid_headers(account)
        if not headers:
            auth_manager.mark_account_failure(account["id"], 401)
            continue

        url = f"{auth_manager.backend_url_for(account)}/v2/chat/completions"
        t0 = time.time()
        result = await _collect_stream(
            url, headers, body, account, api_key_info, model_name, t0,
            attempts=attempt + 1,
        )
        if result[0] == "json":
            # 工具停转：stop+纯文本且未调用工具时，用 tool_choice=required 再打一次。
            if TOOL_STALL_RETRY:
                choice = (result[1].get("choices") or [{}])[0]
                message = choice.get("message") or {}
                if _is_tool_stall(
                    body,
                    choice.get("finish_reason"),
                    bool(message.get("tool_calls")),
                    message.get("content") or "",
                ):
                    retry_body = {**body, "tool_choice": "required"}
                    retry_t0 = time.time()
                    retry_result = await _collect_stream(
                        url, headers, retry_body, account, api_key_info, model_name, retry_t0,
                        attempts=attempt + 2,
                    )
                    if retry_result[0] == "json":
                        retry_choice = (retry_result[1].get("choices") or [{}])[0]
                        retry_message = retry_choice.get("message") or {}
                        if retry_message.get("tool_calls"):
                            auth_manager.mark_account_success(account["id"], body.get("model"))
                            return retry_result
            auth_manager.mark_account_success(account["id"], body.get("model"))
            return result

        last_error = result
        err_status = result[1][0]
        detail = result[1][1]
        channel_blocked = _channel_verification_error(err_status, detail)
        # 渠道校验失败：换一套指纹（app ↔ cli）在同一账号上再打一次，不碰账号状态。
        if channel_blocked and _plan_channel_retry(channel_retries):
            channel_retries += 1
            fingerprint.switch_channel()
            tried_ids.discard(account["id"])
            channel_account = account
            _log_request(
                api_key_info, account, model_name, False,
                0, 0, 0, 0, "retry",
                err_status, _failure_log_message(FAILURE_CHANNEL, json.dumps(detail, ensure_ascii=False)),
                t0, increment_usage=False, attempts=attempt + 1,
            )
            await _retry_delay(attempt)
            continue
        # 模型不属于这个账号的站点：换号就能成功，别把账号记成故障（它本身是好的），
        # 但要记住「这个账号服务不了这个模型」，下次直接跳过、不再浪费一次往返。
        model_blocked = _model_unavailable_error(err_status, detail)
        unavailable_code = _account_unavailable_code(err_status, detail)
        if channel_blocked:
            # 换过身份还是被渠道校验拒：这是网关侧的头/体问题，不该让账号背锅。
            pass
        elif model_blocked:
            auth_manager.mark_model_denied(account["id"], body.get("model"))
        elif unavailable_code:
            # 上游明确说这个账号不能用（见 auth_manager.ACCOUNT_UNAVAILABLE_CODES）
            auth_manager.mark_account_unavailable(account["id"], unavailable_code)
        else:
            auth_manager.mark_account_failure(account["id"], err_status, body.get("model"))
        will_retry, link_failures = _plan_retry(
            err_status, attempt, max_retries, link_failures, model_blocked,
            bool(unavailable_code),
        )
        error_message = detail
        if isinstance(detail, dict):
            error_data = detail.get("error") if isinstance(detail.get("error"), dict) else detail
            error_message = error_data.get("message", detail) if isinstance(error_data, dict) else detail
        failure = FAILURE_CHANNEL if channel_blocked else _failure_from_detail(detail, err_status)
        if channel_blocked:
            will_retry = False
        _log_request(
            api_key_info, account, model_name, False,
            0, 0, 0, 0, "retry" if will_retry else failure,
            err_status, _failure_log_message(failure, str(error_message)), t0,
            increment_usage=not will_retry,
            attempts=attempt + 1,
        )
        if not will_retry:
            return result
        await _retry_delay(attempt)

    return last_error or (
        "error",
        (503, {"error": {"message": "No available accounts", "type": "server_error"}}),
    )


async def _stream_with_stall_guard(
    body: dict,
    api_key_info: Optional[dict],
    model_name: str,
) -> AsyncGenerator[bytes, None]:
    """工具回合：先按流式转发，停转时用 tool_choice=required 在同一账号上再补一轮。

    替代早先的 _stream_collected_with_stall_retry —— 那条路为了能回退重打，把上游响应
    整段收完才吐给客户端，导致工具回合全程没有流式输出（实测单轮静默 6~186 秒，
    客户端一个字都收不到）。现在改成只扣住正文增量，推理内容即时下发。

    重打是「追加」：第一轮的正文会先补发，再接着写第二轮（见 can_retry_stall 分支）。
    判定（_looks_like_stall_text）只认「上游一个字都没给」，正文非空一律放行。
    """
    report: dict = {}
    async for chunk in _stream_upstream(
        body, api_key_info, model_name, hold_content=True, report=report
    ):
        yield chunk

    # 正文已经放行说明模型在正常输出，不再补一轮。
    if not report.get("stall") or report.get("content_released"):
        return

    # 重打只问一遍，且锁在第一轮的账号上：停转是模型行为而不是账号故障，换账号没有
    # 依据；顺带避免「同一份 prompt 在两个账号上各打一遍」（实测成对日志里账号常不同）。
    retry_report: dict = {}
    async for chunk in _stream_upstream(
        {**body, "tool_choice": "required"},
        api_key_info,
        model_name,
        report=retry_report,
        preferred_account=report.get("account"),
        max_attempts=2,
        attempt_offset=report.get("attempts", 0),
    ):
        yield chunk


async def proxy_chat_completions(
    payload: dict,
    api_key_info: Optional[dict] = None,
    log_model: Optional[str] = None,
) -> tuple:
    """
    主代理函数。

    返回:
      - ("stream", async_generator)  流式响应
      - ("json", dict)               非流式响应
      - ("error", (status_code, detail))  错误
    """
    client_wants_stream = bool(payload.get("stream"))
    body = build_backend_body(payload)
    # 每个客户端请求重置指纹上下文：渠道覆盖清空、会话 id 按这段对话派生
    # （见 fingerprint.begin_request）。放在建体之后，是因为会话指纹取自补过
    # system 的消息列表。
    fingerprint.begin_request(
        fingerprint.conversation_key(
            body.get("messages"), (api_key_info or {}).get("id")
        )
    )
    if log_model is None and isinstance(api_key_info, dict):
        log_model = api_key_info.get("_log_model")
    model_name = log_model if log_model is not None else payload.get("model", "auto")

    if client_wants_stream:
        if TOOL_STALL_RETRY and _request_has_tool_loop(body):
            return (
                "stream",
                _stream_with_stall_guard(body, api_key_info, model_name),
            )
        return (
            "stream",
            _stream_upstream(body, api_key_info, model_name),
        )

    return await _json_chat_with_stall_retry(body, api_key_info, model_name)


async def test_account_chat(account: dict, model: str = "auto", prompt: str = "ping") -> dict:
    """Run a small non-streaming request against one specific account."""
    headers = await auth_manager.get_valid_headers(account)
    if not headers:
        return {
            "ok": False,
            "status_code": 401,
            "duration_ms": 0,
            "message": "token refresh failed or account credentials are invalid",
        }

    body = build_backend_body({
        "model": model or "auto",
        "messages": [{"role": "user", "content": prompt or "ping"}],
        "stream": False,
    })
    fingerprint.begin_request(fingerprint.conversation_key(body.get("messages")))
    url = f"{auth_manager.backend_url_for(account)}/v2/chat/completions"
    t0 = time.time()
    result = await _collect_stream(url, headers, body, account, None, f"account-test:{model or 'auto'}", t0)
    duration_ms = int((time.time() - t0) * 1000)

    if result[0] == "json":
        data = result[1]
        message = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        usage = data.get("usage") or {}
        return {
            "ok": True,
            "status_code": 200,
            "duration_ms": duration_ms,
            "model": data.get("model"),
            "message": message[:240],
            "usage": usage,
        }

    status, detail = result[1]
    msg = detail
    if isinstance(detail, dict):
        err = detail.get("error") if isinstance(detail.get("error"), dict) else detail
        msg = err.get("message") if isinstance(err, dict) else detail
    return {
        "ok": False,
        "status_code": status,
        "duration_ms": duration_ms,
        "message": str(msg)[:500],
    }


async def _stream_upstream(
    body: dict,
    api_key_info: Optional[dict],
    model_name: str,
    hold_content: bool = False,
    report: Optional[dict] = None,
    preferred_account: Optional[dict] = None,
    max_attempts: Optional[int] = None,
    attempt_offset: int = 0,
) -> AsyncGenerator[bytes, None]:
    """Stream upstream SSE with pre-output account failover and backoff.

    hold_content=True 时正文增量先扣在 _ContentHold 里（见该类注释）；report 用来把
    「这一轮是否停转、正文有没有放行、用的哪个账号」回传给调用方，决定要不要重打。

    preferred_account / max_attempts 供停转重打那一轮收窄范围：重打是「再问一遍」，
    锁在第一轮的账号上、只给很小的换号额度，免得重打轮又跑一遍完整的换号循环 ——
    两个循环各自 8 次时一次客户端请求的上游调用上界是 16 次，实测出现过 9 次。

    attempt_offset 是停转重打传进来的「前面已经打过几次上游」，只用于把 logs.attempts
    记成这次客户端请求的累计值（重打那一轮报 2，而不是又报 1）。
    """
    tried_ids: set[int] = set()
    last_error = b"No available accounts"
    last_error_event: dict | None = None
    last_status = 503
    last_failure: str | None = None
    last_account = None
    last_started = time.time()
    pending_retry_log: dict | None = None
    link_failures = 0
    channel_retries = 0
    channel_account: Optional[dict] = None
    last_attempts = max(1, attempt_offset)
    # 同 _json_chat_with_stall_retry：重试额度要大于可用账号数，否则健康账号会被
    # 一批正在限流的账号挤在窗口外。重打那一轮由调用方传更小的额度进来。
    max_attempts = (
        max(3, auth_manager.MAX_ACCOUNT_ATTEMPTS) if max_attempts is None
        else max(1, int(max_attempts))
    )

    for attempt in range(max_attempts):
        if channel_account is not None:
            account, channel_account = channel_account, None
        elif preferred_account is not None:
            account, preferred_account = preferred_account, None
        else:
            account = await auth_manager.pick_account_with_fallback(
                tried_ids, model=body.get("model")
            )
        if not account:
            break
        if pending_retry_log is not None:
            _log_request(
                api_key_info,
                pending_retry_log["account"],
                model_name,
                True,
                pending_retry_log["prompt_tokens"],
                pending_retry_log["completion_tokens"],
                pending_retry_log["total_tokens"],
                pending_retry_log["credit"],
                "retry",
                pending_retry_log["status"],
                pending_retry_log["message"],
                pending_retry_log["started"],
                increment_usage=False,
                attempts=pending_retry_log.get("attempts", 1),
            )
            await _retry_delay(pending_retry_log["attempt"])
            pending_retry_log = None
        last_account = account
        # 这次客户端请求累计打到上游的第几次（换号与停转重打都累加），写进 logs.attempts。
        attempts_now = attempt_offset + attempt + 1
        last_attempts = attempts_now
        tried_ids.add(account["id"])
        headers = await auth_manager.get_valid_headers(account)
        if not headers:
            auth_manager.mark_account_failure(account["id"], 401)
            last_error = b"Account credentials are invalid"
            last_error_event = None
            last_status = 401
            last_failure = FAILURE_UPSTREAM_HTTP
            continue

        url = f"{auth_manager.backend_url_for(account)}/v2/chat/completions"
        t0 = time.time()
        last_started = t0
        observer = _ChatStreamObserver(body.get("model") or model_name, body.get("n", 1))
        decoder = _SSEEventDecoder()
        hold = _ContentHold(_CONTENT_HOLD_LIMIT) if hold_content else None
        output_started = False
        pending_terminal_events: list[bytes] = []
        pending_terminal_bytes = 0
        stop_reading = False

        try:
            timeout = httpx.Timeout(
                connect=10,
                read=auth_manager.request_timeout(300),
                write=30,
                pool=10,
            )
            # 出站客户端按（站点、代理、超时）复用：国际站一律走代理，其余直连优先、
            # 建连失败兜底；连接常驻，与官方客户端的 keep-alive agent 同形
            # （见 upstream_transport.shared_client / transport_for）
            # 账号级出站节流：单账号在途请求数超过上限时先排队（见 account_pacing）。
            # 名额要覆盖整个流式响应，所以包在 client_scope 外层。
            async with account_pacing.slot(account["id"]):
                async with client_scope(account, timeout) as client:
                    async with client.stream("POST", url, headers=headers, json=body) as response:
                        if response.status_code != 200:
                            raw_error = await response.aread()
                            _dump_rejected_request(
                                body,
                                response.status_code,
                                raw_error,
                                url=url,
                                account_id=account["id"],
                            )
                            failure, http_msg = _classify_http_status(response.status_code, raw_error)
                            last_error = http_msg.encode("utf-8")
                            last_error_event = None
                            last_status = response.status_code
                            last_failure = failure
                            detail = _safe_err(raw_error, response.status_code)
                            channel_blocked = _channel_verification_error(
                                response.status_code, detail
                            )
                            # 渠道校验失败：换一套指纹（app ↔ cli）在同一账号上再打一次。
                            # 11128 说的是我们这侧的头/体形态，与账号无关，所以既不给
                            # 账号记失败、也不占换号或链路额度。
                            if channel_blocked and _plan_channel_retry(channel_retries):
                                channel_retries += 1
                                fingerprint.switch_channel()
                                tried_ids.discard(account["id"])
                                channel_account = account
                                pending_retry_log = {
                                    "account": account,
                                    "prompt_tokens": 0,
                                    "completion_tokens": 0,
                                    "total_tokens": 0,
                                    "credit": 0,
                                    "status": response.status_code,
                                    "message": _failure_log_message(FAILURE_CHANNEL, http_msg),
                                    "started": t0,
                                    "attempt": attempt,
                                    "attempts": attempts_now,
                                }
                                continue
                            # 见 _model_unavailable_error：模型不属于这个账号的站点，
                            # 换号能成功，别把账号记成故障。
                            model_blocked = _model_unavailable_error(
                                response.status_code, detail
                            )
                            unavailable_code = _account_unavailable_code(
                                response.status_code, detail
                            )
                            if channel_blocked:
                                # 换过身份仍被拒：网关侧的头/体问题，不给账号记失败。
                                failure = FAILURE_CHANNEL
                                last_failure = FAILURE_CHANNEL
                            elif model_blocked:
                                auth_manager.mark_model_denied(
                                    account["id"], body.get("model")
                                )
                            elif unavailable_code:
                                # 上游明确说这个账号不能用（试用未激活 / 积分耗尽 /
                                # 账号级风控封禁）：打长冷却，别当限流那样 15 分钟就
                                # 重新派活（见 auth_manager.ACCOUNT_UNAVAILABLE_CODES）。
                                auth_manager.mark_account_unavailable(
                                    account["id"], unavailable_code
                                )
                                auth_manager.clear_model_rate_limit(
                                    account["id"], body.get("model")
                                )
                            else:
                                auth_manager.mark_account_failure(
                                    account["id"], response.status_code, body.get("model")
                                )
                            if channel_blocked:
                                will_retry, link_failures = False, link_failures
                            else:
                                will_retry, link_failures = _plan_retry(
                                    response.status_code, attempt, max_attempts,
                                    link_failures, model_blocked,
                                    bool(unavailable_code),
                                )
                            if will_retry:
                                pending_retry_log = {
                                    "account": account,
                                    "prompt_tokens": 0,
                                    "completion_tokens": 0,
                                    "total_tokens": 0,
                                    "credit": 0,
                                    "status": response.status_code,
                                    "message": _failure_log_message(failure, http_msg),
                                    "started": t0,
                                    "attempt": attempt,
                                    "attempts": attempts_now,
                                }
                                continue
                            _log_request(
                                api_key_info, account, model_name, True,
                                0, 0, 0, 0, failure, response.status_code,
                                _failure_log_message(failure, http_msg), t0,
                                attempts=attempts_now,
                            )
                            yield _err_sse_event(last_error, response.status_code, failure)
                            return

                        async for chunk in response.aiter_bytes():
                            if not chunk:
                                continue
                            for data in decoder.feed(chunk):
                                obj = observer.observe_event(data)
                                if obj is not None and not obj.get("error"):
                                    encoded = _json_sse_event(obj)
                                    if pending_terminal_events or _has_terminal_choice(obj):
                                        pending_terminal_events.append(encoded)
                                        pending_terminal_bytes += len(encoded)
                                        if pending_terminal_bytes > _MAX_SSE_EVENT_BYTES:
                                            observer.parser_error = (
                                                "The upstream terminal SSE events exceeded the 8 MiB limit."
                                            )
                                    else:
                                        output_started = True
                                        if hold is None:
                                            yield encoded
                                        else:
                                            for ready in hold.feed(
                                                encoded,
                                                _event_content_chars(obj),
                                                _event_has_tool_calls(obj),
                                            ):
                                                yield ready
                                if (
                                    observer.seen_done
                                    or observer.parser_error
                                    or observer.malformed_data_event
                                    or observer.upstream_error
                                ):
                                    stop_reading = True
                                    break
                            if decoder.parser_error and not observer.seen_done:
                                observer.parser_error = decoder.parser_error
                                stop_reading = True
                            if stop_reading:
                                break
        except httpx.HTTPError as exc:
            failure = FAILURE_UPSTREAM_DISCONNECT
            http_msg = _format_httpx_error(exc)
            last_error = http_msg.encode("utf-8")
            last_error_event = None
            last_status = 502
            last_failure = failure
            auth_manager.mark_account_failure(account["id"], 502, body.get("model"))
            if not output_started and attempt < max_attempts - 1:
                pending_retry_log = {
                    "account": account,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "credit": 0,
                    "status": 502,
                    "message": _failure_log_message(failure, http_msg),
                    "started": t0,
                    "attempt": attempt,
                }
                continue
            _log_request(
                api_key_info, account, model_name, True,
                0, 0, 0, 0, failure, 502, _failure_log_message(failure, http_msg), t0,
            )
            yield _err_sse_event(last_error, 502, failure)
            return

        if not stop_reading:
            for data in decoder.finish():
                obj = observer.observe_event(data)
                if obj is not None and not obj.get("error"):
                    encoded = _json_sse_event(obj)
                    if pending_terminal_events or _has_terminal_choice(obj):
                        pending_terminal_events.append(encoded)
                        pending_terminal_bytes += len(encoded)
                        if pending_terminal_bytes > _MAX_SSE_EVENT_BYTES:
                            observer.parser_error = (
                                "The upstream terminal SSE events exceeded the 8 MiB limit."
                            )
                    else:
                        output_started = True
                        if hold is None:
                            yield encoded
                        else:
                            for ready in hold.feed(
                                encoded,
                                _event_content_chars(obj),
                                _event_has_tool_calls(obj),
                            ):
                                yield ready
        if decoder.parser_error and not observer.seen_done:
            observer.parser_error = decoder.parser_error

        eof_error = observer.eof_error()
        if eof_error:
            failure = observer.failure_class(eof_error)
            last_error = (
                json.dumps(observer.upstream_error_event, ensure_ascii=False).encode("utf-8")
                if observer.upstream_error_event is not None
                else eof_error.encode("utf-8")
            )
            last_error_event = observer.upstream_error_event
            last_status = 502
            last_failure = failure
            auth_manager.mark_account_failure(account["id"], 502, body.get("model"))
            # 流中断/截断也走链路额度：它同样是链路级故障，不该打满账号池。
            will_retry, link_failures = _plan_retry(
                502, attempt, max_attempts, link_failures
            )
            if will_retry and not output_started:
                pending_retry_log = {
                    "account": account,
                    "prompt_tokens": observer.usage.get("prompt_tokens", 0),
                    "completion_tokens": observer.usage.get("completion_tokens", 0),
                    "total_tokens": observer.usage.get("total_tokens", 0),
                    "credit": observer.usage.get("credit", 0),
                    "status": 502,
                    "message": _failure_log_message(failure, eof_error),
                    "started": t0,
                    "attempt": attempt,
                    "attempts": attempts_now,
                }
                continue
            _log_request(
                api_key_info, account, model_name, True,
                observer.usage.get("prompt_tokens", 0),
                observer.usage.get("completion_tokens", 0),
                observer.usage.get("total_tokens", 0),
                observer.usage.get("credit", 0),
                failure, 502, _failure_log_message(failure, eof_error), t0,
                cached_t=_usage_cached_tokens(observer.usage),
                attempts=attempts_now,
            )
            if observer.upstream_error_event is not None:
                yield _json_sse_event(observer.upstream_error_event)
                yield b"data: [DONE]\n\n"
            else:
                yield _err_sse_event(eof_error.encode("utf-8"), 502, failure)
            return

        missing_choices = observer.missing_finish_choices()
        synthetic_terminal = None
        if missing_choices:
            synthetic_terminal = observer.terminal_event(missing_choices)
            observer.finish_reasons.update({
                index: "tool_calls" if index in observer.tool_call_choices else "stop"
                for index in missing_choices
            })
        auth_manager.mark_account_success(account["id"], body.get("model"))

        full_text = "".join(observer.content_parts)
        audit_blocked = _looks_like_audit_block(full_text)
        finish_reason = next((reason for reason in observer.finish_reasons.values() if reason), None)
        tool_stall = _is_tool_stall(body, finish_reason, bool(observer.tool_call_choices), full_text)
        # 停转 + 正文还没放行 → 这一轮可以在它后面再补一轮（见 _stream_with_stall_guard）。
        can_retry_stall = bool(hold is not None and tool_stall and not hold.released)
        log_finish = "content_filter" if audit_blocked else ("tool_stall" if tool_stall else (finish_reason or "stop"))
        log_error = (
            ("[audit blocked] " + full_text[:300]) if audit_blocked
            else ("[tool stall] " + full_text[:300]) if tool_stall
            else ""
        )
        _log_request(
            api_key_info, account, model_name, True,
            observer.usage.get("prompt_tokens", 0),
            observer.usage.get("completion_tokens", 0),
            observer.usage.get("total_tokens", 0),
            observer.usage.get("credit", 0),
            log_finish, 200, log_error, t0,
            cached_t=_usage_cached_tokens(observer.usage),
            # 要重打的一轮不计用量，最终结果由重打那一轮记账（避免一次请求算两次）。
            increment_usage=not can_retry_stall,
            attempts=attempts_now,
        )
        if report is not None:
            report["stall"] = tool_stall
            report["content_released"] = hold.released if hold is not None else True
            report["account"] = account
            report["attempts"] = attempts_now
        if tool_stall and TOOL_STALL_FAIL_STREAM and not can_retry_stall:
            # 流式已发出文本增量，无法回退重试；把本回合标记为失败，
            # 让有重试机制的客户端（DSH / OpenCode 等）自动重试。
            if hold is not None:
                hold.drop()
            yield _json_sse_event({
                "error": {
                    "message": "The model finished a tool turn without calling a tool.",
                    "type": "upstream_error",
                    "code": "upstream_tool_stall",
                },
            })
            yield b"data: [DONE]\n\n"
            return
        if can_retry_stall:
            # 重打是「追加」不是「替换」：先把这一轮的正文补发出去，再让重打那一轮
            # 接着写。终止事件与 [DONE] 仍不发，由重打那一轮收尾 —— 客户端看到的
            # 是一条连续消息（先「我这就去办」再工具调用）。早先是整轮丢弃，误判时
            # 会把模型本来正确的收尾一起扔掉。
            for event in hold.flush():
                yield event
            return
        if hold is not None:
            # 不是停转（或已转直通）时，把扣留的正文补发出去。
            for event in hold.flush():
                yield event
        for event in pending_terminal_events:
            yield event
        if synthetic_terminal is not None:
            yield synthetic_terminal
        yield b"data: [DONE]\n\n"
        return

    final_failure = pending_retry_log or {
        "account": last_account,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "credit": 0,
        "status": last_status,
        "failure": last_failure or FAILURE_UPSTREAM_HTTP,
        "message": last_error.decode("utf-8", "replace")[:500],
        "started": last_started,
    }
    failure = final_failure.get("failure") or last_failure or FAILURE_UPSTREAM_HTTP
    _log_request(
        api_key_info, final_failure["account"], model_name, True,
        final_failure["prompt_tokens"],
        final_failure["completion_tokens"],
        final_failure["total_tokens"],
        final_failure["credit"],
        failure, final_failure["status"],
        _failure_log_message(failure, final_failure["message"]),
        final_failure["started"],
        attempts=final_failure.get("attempts", last_attempts),
    )
    if last_error_event is not None:
        yield _json_sse_event(last_error_event)
        yield b"data: [DONE]\n\n"
    else:
        yield _err_sse_event(last_error, last_status, failure)


async def _collect_stream(
    url: str, headers: dict, body: dict,
    account: dict, api_key_info: Optional[dict],
    model_name: str, t0: float,
    attempts: int = 1,
) -> tuple:
    """聚合 SSE 流为单个非流式 JSON。"""
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: dict[int, dict] = {}
    model: str | None = None
    finish_reason: str | None = None
    usage: dict | None = None
    seen_done = False

    try:
        # 账号级出站节流：同一账号在途请求超过上限时先排队（见 account_pacing），
        # 名额覆盖「发请求 + 读完响应」整段。
        async with account_pacing.slot(account["id"]):
            async with client_scope(account, auth_manager.request_timeout(300)) as c:
                async with c.stream("POST", url, headers=headers, json=body) as r:
                    if r.status_code != 200:
                        raw = await r.aread()
                        detail = _safe_err(raw, r.status_code)
                        return ("error", (r.status_code, detail))

                    async for line in r.aiter_lines():
                        line = line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            seen_done = True
                            break
                        try:
                            chunk = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        model = chunk.get("model") or model
                        if chunk.get("usage"):
                            usage = chunk["usage"]
                        for choice in chunk.get("choices") or []:
                            if choice.get("finish_reason"):
                                finish_reason = choice["finish_reason"]
                            delta = choice.get("delta") or {}
                            if delta.get("content"):
                                content_parts.append(delta["content"])
                            if delta.get("reasoning_content"):
                                reasoning_parts.append(delta["reasoning_content"])
                            for tc in delta.get("tool_calls") or []:
                                idx = tc.get("index", 0)
                                slot = tool_calls.setdefault(idx, {"id": None, "name": None, "arguments": ""})
                                if tc.get("id"):
                                    slot["id"] = tc["id"]
                                fn = tc.get("function") or {}
                                if fn.get("name"):
                                    slot["name"] = fn["name"]
                                if fn.get("arguments"):
                                    slot["arguments"] += fn["arguments"]
    except httpx.HTTPError as e:
        return (
            "error",
            (502, _error_payload(_format_httpx_error(e), FAILURE_UPSTREAM_DISCONNECT, 502)),
        )

    tcs = None
    if tool_calls:
        tcs = [
            {"id": v["id"], "type": "function",
             "function": {"name": v["name"], "arguments": v["arguments"]}}
            for _, v in sorted(tool_calls.items())
        ]
        finish_reason = finish_reason or "tool_calls"

    if not seen_done and not finish_reason:
        return (
            "error",
            (502, _error_payload(
                "The upstream stream ended without [DONE] or a finish reason.",
                FAILURE_INCOMPLETE_STREAM,
                502,
            )),
        )

    if finish_reason is None and not tool_calls:
        return (
            "error",
            (502, _error_payload(
                "The upstream stream ended before a finish reason.",
                FAILURE_INCOMPLETE_STREAM,
                502,
            )),
        )

    if (
        not content_parts
        and not reasoning_parts
        and not tool_calls
        and finish_reason not in {"length", "content_filter"}
    ):
        return (
            "error",
            (502, _error_payload(
                "The upstream choice ended without content, reasoning, or a tool call.",
                FAILURE_INCOMPLETE_STREAM,
                502,
            )),
        )

    message = {"role": "assistant", "content": "".join(content_parts) or None}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tcs:
        message["tool_calls"] = tcs
    result = {
        "id": "chatcmpl-" + os.urandom(12).hex(),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model or model_name,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": finish_reason or "stop"}],
        "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }

    u = usage or {}
    _log_request(
        api_key_info, account, model_name, False,
        u.get("prompt_tokens", 0),
        u.get("completion_tokens", 0),
        u.get("total_tokens", 0),
        u.get("credit", 0),
        finish_reason or "stop", 200, "", t0,
        cached_t=_usage_cached_tokens(u),
        attempts=attempts,
    )
    return ("json", result)

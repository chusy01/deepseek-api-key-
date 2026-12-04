"""计费、峰谷价格与预算周期计算。

金额统一使用「微元」(micros, 1 元 = 1,000,000 micros) 的整数存储，
避免浮点累计误差。模型价格单位为「元 / 百万 tokens」。
"""

from __future__ import annotations

import copy
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from typing import Any, Dict, Optional, Tuple

CST = timezone(timedelta(hours=8), name="Asia/Shanghai")
MICROS_PER_YUAN = 1_000_000
PERIODS = ("total", "daily", "monthly")
PEAK_MODES = ("auto", "always", "never")

# 官方中文价格页快照（2026-12-03），单位为元 / 百万 tokens。
# 这里记录的是「空闲时段」价格，高峰时段默认乘以 2。
DEFAULT_PRICING: Dict[str, Any] = {
    "currency": "CNY",
    "peak_mode": "auto",
    "peak_multiplier": 2.0,
    "models": {
        "deepseek-flash": {
            "label": "DeepSeek Flash",
            "cache_hit": 0.02,
            "cache_miss": 1.0,
            "output": 4.0,
        },
        "deepseek-v4-pro": {
            "label": "DeepSeek V4 Pro",
            "cache_hit": 0.15,
            "cache_miss": 4.5,
            "output": 13.5,
        },
    },
}

# 官方曾使用 / 兼容的模型名映射到当前计价模型。
MODEL_ALIASES = {
    "deepseek-v4-flash": "deepseek-flash",
    "deepseek-v4-flash-vision-exp": "deepseek-flash",
    "deepseek-chat": "deepseek-flash",
    "deepseek-reasoner": "deepseek-v4-pro",
}

PRICING_DOC_URL = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"


def default_pricing() -> Dict[str, Any]:
    return copy.deepcopy(DEFAULT_PRICING)


def _number(value: Any, field: str, minimum: float = 0.0, maximum: float = 1e7) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s 必须是数字" % field)
    if math.isnan(number) or math.isinf(number) or number < minimum or number > maximum:
        raise ValueError("%s 超出允许范围" % field)
    return number


def normalize_pricing(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """校验并补全计价配置，非法输入抛出 ValueError。"""
    if raw is None:
        return default_pricing()
    if not isinstance(raw, dict):
        raise ValueError("计价配置格式错误")

    models_raw = raw.get("models")
    if not isinstance(models_raw, dict) or not models_raw:
        raise ValueError("至少需要配置一个模型价格")

    models: Dict[str, Dict[str, Any]] = {}
    for model_id, item in models_raw.items():
        model_id = str(model_id).strip()
        if not model_id or len(model_id) > 80:
            raise ValueError("模型名称不能为空且不能超过 80 个字符")
        if not isinstance(item, dict):
            raise ValueError("模型 %s 的价格格式错误" % model_id)
        label = str(item.get("label") or model_id).strip()[:80]
        models[model_id] = {
            "label": label or model_id,
            "cache_hit": _number(item.get("cache_hit"), "%s / 缓存命中" % model_id),
            "cache_miss": _number(item.get("cache_miss"), "%s / 缓存未命中" % model_id),
            "output": _number(item.get("output"), "%s / 输出" % model_id),
        }

    peak_mode = str(raw.get("peak_mode", "auto"))
    if peak_mode not in PEAK_MODES:
        raise ValueError("峰谷模式必须是 auto、always 或 never")
    multiplier = _number(raw.get("peak_multiplier", 2.0), "高峰倍率", 1.0, 20.0)

    result: Dict[str, Any] = {
        "currency": "CNY",
        "peak_mode": peak_mode,
        "peak_multiplier": multiplier,
        "models": models,
    }
    if raw.get("updated_at"):
        result["updated_at"] = str(raw.get("updated_at"))
    return result


def is_peak(ts: float, pricing: Dict[str, Any]) -> bool:
    """北京时间周一至周五 9:00-12:00、14:00-18:00 为高峰。

    无法可靠内置每年法定节假日表，因此中国法定节假日会按高峰计价（偏保守，
    不会导致预算被低估）。可在设置中选择 always / never 覆盖。
    """
    mode = pricing.get("peak_mode", "auto")
    if mode == "always":
        return True
    if mode == "never":
        return False
    local = datetime.fromtimestamp(ts, CST)
    if local.weekday() >= 5:
        return False
    minutes = local.hour * 60 + local.minute
    return (9 * 60 <= minutes < 12 * 60) or (14 * 60 <= minutes < 18 * 60)


def canonical_model_name(model: str) -> str:
    """把 Claude 模型名和带 [1m] 等后缀的模型名归一为计价模型。"""
    name = (model or "").strip()
    if name.endswith("]") and "[" in name:
        name = name.rsplit("[", 1)[0].strip()
    lower = name.lower()
    # DeepSeek 的 Anthropic 兼容层会把 Claude 模型映射到 DeepSeek 模型计费。
    if lower.startswith("claude-opus"):
        return "deepseek-v4-pro"
    if lower.startswith("claude"):
        return "deepseek-flash"
    return MODEL_ALIASES.get(name, name)


def effective_rates(
    pricing: Dict[str, Any], model: str, ts: float
) -> Tuple[str, Dict[str, float], bool, bool]:
    """返回 (规范模型名, 生效单价, 是否为未知模型回退, 是否高峰)。"""
    model = (model or "").strip()
    canonical = canonical_model_name(model)
    configured = pricing.get("models", {})
    is_fallback = False
    if canonical in configured:
        item = configured[canonical]
    else:
        # 未知模型按所有已配置模型中的最高单价估算，宁可高估，不能漏计。
        is_fallback = True
        item = {
            "label": "未知模型",
            "cache_hit": max((m["cache_hit"] for m in configured.values()), default=0.0),
            "cache_miss": max((m["cache_miss"] for m in configured.values()), default=0.0),
            "output": max((m["output"] for m in configured.values()), default=0.0),
        }
        canonical = model or "unknown"

    peak = is_peak(ts, pricing)
    multiplier = float(pricing.get("peak_multiplier", 2.0)) if peak else 1.0
    rates = {
        "cache_hit": float(item["cache_hit"]) * multiplier,
        "cache_miss": float(item["cache_miss"]) * multiplier,
        "output": float(item["output"]) * multiplier,
    }
    return canonical, rates, is_fallback, peak


def _tokens(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return number


def normalize_usage(payload: Any) -> Optional[Dict[str, int]]:
    """从 OpenAI / DeepSeek / Responses 的 usage 对象中提取 token 明细。"""
    if not isinstance(payload, dict):
        return None
    usage = payload.get("usage")
    if usage is None and isinstance(payload.get("response"), dict):
        usage = payload["response"].get("usage")
    if usage is None and isinstance(payload.get("message"), dict):
        usage = payload["message"].get("usage")
    if not isinstance(usage, dict):
        return None

    # Anthropic 协议：input_tokens 不包含缓存命中部分，需把三段相加。
    if "cache_read_input_tokens" in usage or "cache_creation_input_tokens" in usage:
        input_tokens = _tokens(usage.get("input_tokens")) or 0
        cache_read = _tokens(usage.get("cache_read_input_tokens")) or 0
        cache_creation = _tokens(usage.get("cache_creation_input_tokens")) or 0
        output_tokens = _tokens(usage.get("output_tokens")) or 0
        prompt = input_tokens + cache_read + cache_creation
        total = prompt + output_tokens
        if prompt == 0 and output_tokens == 0:
            return None
        return {
            "prompt_tokens": prompt,
            "completion_tokens": output_tokens,
            "cache_hit_tokens": cache_read,
            "cache_miss_tokens": input_tokens + cache_creation,
            "total_tokens": total,
        }

    prompt = _tokens(usage.get("prompt_tokens"))
    if prompt is None:
        prompt = _tokens(usage.get("input_tokens"))
    completion = _tokens(usage.get("completion_tokens"))
    if completion is None:
        completion = _tokens(usage.get("output_tokens"))

    details = usage.get("prompt_tokens_details")
    if not isinstance(details, dict):
        details = {}
    input_details = usage.get("input_tokens_details")
    if not isinstance(input_details, dict):
        input_details = {}

    hit = _tokens(usage.get("prompt_cache_hit_tokens"))
    if hit is None:
        hit = _tokens(details.get("cached_tokens"))
    if hit is None:
        hit = _tokens(details.get("prompt_cache_hit_tokens"))
    if hit is None:
        hit = _tokens(input_details.get("cached_tokens"))

    miss = _tokens(usage.get("prompt_cache_miss_tokens"))
    if miss is None:
        miss = _tokens(details.get("prompt_cache_miss_tokens"))

    if prompt is None:
        if hit is not None or miss is not None:
            prompt = (hit or 0) + (miss or 0)
        else:
            prompt = 0
    if hit is None:
        hit = 0
    if miss is None:
        miss = max(0, prompt - hit)
    if prompt == 0 and hit + miss > 0:
        prompt = hit + miss
    # 少数兼容实现会给出全 0 的缓存明细；此时按未命中补足，避免少计输入费用。
    if prompt > hit + miss:
        miss = prompt - hit

    completion = completion or 0
    total = _tokens(usage.get("total_tokens"))
    if total is None:
        total = prompt + completion

    if prompt == 0 and completion == 0 and total == 0:
        return None
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cache_hit_tokens": hit,
        "cache_miss_tokens": miss,
        "total_tokens": total,
    }


def calculate_cost(
    normalized_usage: Dict[str, int], pricing: Dict[str, Any], model: str, ts: float
) -> Tuple[int, str, Dict[str, Any]]:
    """根据 token 明细计算费用（微元），返回 (费用, 备注, 元信息)。"""
    canonical, rates, is_fallback, peak = effective_rates(pricing, model, ts)
    exact = (
        Decimal(normalized_usage.get("cache_hit_tokens", 0)) * Decimal(str(rates["cache_hit"]))
        + Decimal(normalized_usage.get("cache_miss_tokens", 0))
        * Decimal(str(rates["cache_miss"]))
        + Decimal(normalized_usage.get("completion_tokens", 0)) * Decimal(str(rates["output"]))
    )
    # 向上取整到 1 微元，避免出现 0 费用的使用记录。
    micros = int(exact.to_integral_value(rounding=ROUND_CEILING))
    notes = []
    if is_fallback:
        notes.append("未配置该模型价格，已按最高价估算")
    meta = {
        "model": canonical,
        "rates": rates,
        "is_fallback": is_fallback,
        "peak": peak,
        "note": "；".join(notes),
    }
    return max(0, micros), "；".join(notes), meta


def estimate_prompt_micros(
    body_length: int, pricing: Dict[str, Any], model: str, ts: float
) -> int:
    """请求前预留的输入费用估算。

    只做并发保护，不试图精确预估输出；最终仍以 usage 实际值入账。
    按 UTF-8 字节数 / 3 估算 token，对中英文混合内容偏保守。
    """
    if body_length <= 0:
        return 0
    _, rates, _, _ = effective_rates(pricing, model, ts)
    tokens = max(1, body_length // 3 + 32)
    estimate = Decimal(tokens) * Decimal(str(rates["cache_miss"]))
    return int(estimate.to_integral_value(rounding=ROUND_CEILING))


def parse_yuan_to_micros(value: Any) -> int:
    """把用户输入的金额（元）转成微元整数。"""
    if value is None or value == "":
        return 0
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValueError("金额格式不正确")
    if amount.is_nan() or amount.is_infinite() or amount < 0:
        raise ValueError("金额必须大于等于 0")
    if amount > Decimal("100000000"):
        raise ValueError("金额过大")
    micros = int((amount * MICROS_PER_YUAN).to_integral_value(rounding=ROUND_CEILING))
    return micros


def period_start(period: str, now_ts: float, reset_at: float = 0.0) -> float:
    """当前预算周期的起点时间戳。"""
    if period not in PERIODS:
        period = "total"
    if period == "total":
        start = 0.0
    else:
        local = datetime.fromtimestamp(now_ts, CST)
        if period == "daily":
            local_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        else:
            local_start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        start = local_start.timestamp()
    return max(start, float(reset_at or 0.0))


def period_end(period: str, now_ts: float) -> Optional[float]:
    """预算下一次重置的时间戳；total 返回 None。"""
    if period not in ("daily", "monthly"):
        return None
    local = datetime.fromtimestamp(now_ts, CST)
    if period == "daily":
        nxt = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    else:
        if local.month == 12:
            nxt = local.replace(
                year=local.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0
            )
        else:
            nxt = local.replace(
                month=local.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0
            )
    return nxt.timestamp()


def format_cst(ts: Optional[float]) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, CST).strftime("%Y-%m-%d %H:%M:%S")


def next_reset_label(period: str, now_ts: float) -> str:
    end = period_end(period, now_ts)
    if end is None:
        return ""
    local = datetime.fromtimestamp(end, CST)
    if period == "daily":
        return "明日 00:00"
    return "%d月%d日 00:00" % (local.month, local.day)

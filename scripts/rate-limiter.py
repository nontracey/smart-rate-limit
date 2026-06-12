#!/usr/bin/env python3
"""限流调度器——check / record / backoff / parse-headers。

状态文件：~/.qwen/cache/smart-rate-limit/rate-limit-state.json
端点缓存：~/.qwen/cache/smart-rate-limit/endpoint-cache.json
"""

import argparse
import json
import math
import random
import sys
import time
from pathlib import Path

CACHE_DIR = Path.home() / ".qwen" / "cache" / "smart-rate-limit"
STATE_FILE = CACHE_DIR / "rate-limit-state.json"
ENDPOINT_CACHE_FILE = CACHE_DIR / "endpoint-cache.json"

WINDOW_SECONDS = 60  # 滑动窗口大小


def normalize_host(host: str) -> str:
    host = host.lower().strip()
    for prefix in ("https://", "http://"):
        if host.startswith(prefix):
            host = host[len(prefix):]
    host = host.split("/")[0].split(":")[0]
    return host


def cache_key(host: str, model: str) -> str:
    return f"{normalize_host(host)}|{model}"


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def save_state(state: dict):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def load_endpoint_cache() -> dict:
    if ENDPOINT_CACHE_FILE.exists():
        try:
            return json.loads(ENDPOINT_CACHE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def save_endpoint_cache(cache: dict):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    ENDPOINT_CACHE_FILE.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")


def get_endpoint_limits(host: str, model: str) -> dict:
    """从端点缓存获取限流配额。"""
    cache = load_endpoint_cache()
    key = cache_key(host, model)
    entry = cache.get(key, {})
    return {
        "rpm": entry.get("rpm"),
        "tpm": entry.get("tpm"),
        "rpd": entry.get("rpd"),
        "context_window": entry.get("context_window"),
        "max_output_tokens": entry.get("max_output_tokens"),
    }


def cleanup_window(state_entry: dict, now: float) -> dict:
    """清理过期的时间戳记录。"""
    cutoff = now - WINDOW_SECONDS
    state_entry["request_timestamps"] = [
        ts for ts in state_entry.get("request_timestamps", [])
        if ts > cutoff
    ]
    state_entry["token_timestamps"] = [
        tt for tt in state_entry.get("token_timestamps", [])
        if tt.get("ts", 0) > cutoff
    ]
    return state_entry


def cmd_check(host: str, model: str, estimated_tokens: int | None) -> dict:
    """检查当前是否允许发请求。"""
    now = time.time()
    state = load_state()
    key = cache_key(host, model)
    entry = state.get(key, {"request_timestamps": [], "token_timestamps": [], "backoff_until": None})
    entry = cleanup_window(entry, now)

    # 检查退避
    backoff_until = entry.get("backoff_until")
    if backoff_until and now < backoff_until:
        wait = math.ceil(backoff_until - now)
        return {
            "allowed": False,
            "rpm_remaining": 0,
            "tpm_remaining": 0,
            "wait_seconds": wait,
            "reason": "backoff",
            "suggestions": [
                f"正在退避中，建议等待 {wait} 秒",
                "或切换到其他端点/模型",
            ],
        }

    limits = get_endpoint_limits(host, model)
    rpm_limit = limits.get("rpm")
    tpm_limit = limits.get("tpm")

    recent_requests = len(entry["request_timestamps"])
    recent_tokens = sum(tt.get("tokens", 0) for tt in entry["token_timestamps"])

    rpm_remaining = max(0, (rpm_limit or 999) - recent_requests) if rpm_limit else None
    tpm_remaining = max(0, (tpm_limit or 999999) - recent_tokens) if tpm_limit else None

    suggestions = []

    # 检查 RPM
    if rpm_limit and rpm_remaining <= 0:
        oldest = min(entry["request_timestamps"]) if entry["request_timestamps"] else now
        wait = max(1, math.ceil(oldest + WINDOW_SECONDS - now))
        return {
            "allowed": False,
            "rpm_remaining": 0,
            "tpm_remaining": tpm_remaining,
            "wait_seconds": wait,
            "reason": "rpm_exhausted",
            "suggestions": [
                f"RPM 已用完，建议等待 {wait} 秒",
                "或切换到其他端点/模型",
                "或减少并发子 agent 数量",
            ],
        }

    # 检查 TPM
    if tpm_limit and estimated_tokens and (recent_tokens + estimated_tokens) > tpm_limit:
        tpm_wait = max(1, math.ceil(WINDOW_SECONDS * (recent_tokens + estimated_tokens - tpm_limit) / max(1, estimated_tokens)))
        suggestions.append(f"预估 token 数 {estimated_tokens} 会超出 TPM 限制，建议等待 {tpm_wait} 秒或缩小请求范围")

    # 大请求预警
    if estimated_tokens and limits.get("context_window"):
        headroom = limits["context_window"] - estimated_tokens
        if headroom < limits.get("max_output_tokens", 4096):
            risk = "high" if headroom < 1000 else "medium"
            suggestions.append(f"输入预估 {estimated_tokens} tokens，上下文剩余空间仅 {headroom}，风险: {risk}")
            suggestions.append("建议分步操作，每步处理更小的范围")

    return {
        "allowed": True,
        "rpm_remaining": rpm_remaining,
        "tpm_remaining": tpm_remaining,
        "wait_seconds": 0,
        "reason": None,
        "suggestions": suggestions if suggestions else [],
    }


def cmd_record(host: str, model: str, tokens: int) -> dict:
    """记录一次请求的 token 消耗。"""
    now = time.time()
    state = load_state()
    key = cache_key(host, model)
    entry = state.get(key, {"request_timestamps": [], "token_timestamps": [], "backoff_until": None})
    entry = cleanup_window(entry, now)

    entry["request_timestamps"].append(now)
    entry["token_timestamps"].append({"ts": now, "tokens": tokens})
    # 退避结束，清除
    if entry.get("backoff_until") and now >= entry["backoff_until"]:
        entry["backoff_until"] = None

    state[key] = entry
    save_state(state)

    return {"recorded": True, "tokens": tokens}


def cmd_backoff(host: str, model: str, retry_after: int | None) -> dict:
    """记录 429 退避。指数退避 + jitter。"""
    now = time.time()
    state = load_state()
    key = cache_key(host, model)
    entry = state.get(key, {"request_timestamps": [], "token_timestamps": [], "backoff_until": None})

    # 计算退避时间
    if retry_after and retry_after > 0:
        base_wait = retry_after
    else:
        # 指数退避：基于历史 429 次数
        backoff_count = entry.get("backoff_count", 0)
        base_wait = min(2 ** (backoff_count + 1), 120)  # 最大 120 秒

    # jitter: ±20%
    jitter = base_wait * 0.2 * (random.random() * 2 - 1)
    wait = max(1, round(base_wait + jitter))

    entry["backoff_until"] = now + wait
    entry["backoff_count"] = entry.get("backoff_count", 0) + 1

    state[key] = entry
    save_state(state)

    return {
        "backoff": True,
        "wait_seconds": wait,
        "suggestions": [
            f"建议等待 {wait} 秒后重试",
            "或切换到其他端点/模型",
            "或减少并发子 agent 数量",
        ],
    }


def cmd_parse_headers(host: str, model: str, headers_json: str) -> dict:
    """解析 API 响应头中的限流信息，更新端点缓存。"""
    try:
        headers = json.loads(headers_json)
    except json.JSONDecodeError:
        return {"error": "Invalid JSON in --headers"}

    # 归一化 header 名（大小写不敏感）
    headers_lower = {k.lower(): v for k, v in headers.items()}

    cache = load_endpoint_cache()
    key = cache_key(host, model)
    entry = cache.get(key, {})

    updated = {}

    # 解析常见限流头
    header_mappings = {
        "x-ratelimit-limit-requests": ("rpm", int),
        "x-ratelimit-limit-tokens": ("tpm", int),
        "x-ratelimit-remaining-requests": ("rpm_remaining", int),
        "x-ratelimit-remaining-tokens": ("tpm_remaining", int),
        "x-ratelimit-reset-requests": ("rpm_reset", str),
        "x-ratelimit-reset-tokens": ("tpm_reset", str),
        "retry-after": ("retry_after", int),
        # Anthropic 风格
        "ratelimit-requests-limit": ("rpm", int),
        "ratelimit-requests-remaining": ("rpm_remaining", int),
        "ratelimit-requests-reset": ("rpm_reset", str),
        "ratelimit-tokens-limit": ("tpm", int),
        "ratelimit-tokens-remaining": ("tpm_remaining", int),
        "ratelimit-tokens-reset": ("tpm_reset", str),
    }

    for header_name, (field_name, cast) in header_mappings.items():
        value = headers_lower.get(header_name)
        if value is not None:
            try:
                parsed = cast(value)
                if field_name in ("rpm", "tpm"):
                    entry[field_name] = parsed
                    updated[field_name] = parsed
                else:
                    # 运行时信息不写缓存，只返回
                    updated[field_name] = parsed
            except (ValueError, TypeError):
                pass

    # 如果有 retry-after，触发退避
    backoff_result = None
    retry_after_val = updated.get("retry_after")
    if retry_after_val and retry_after_val > 0:
        backoff_result = cmd_backoff(host, model, retry_after_val)

    # 更新缓存
    if updated:
        entry["source"] = "response_headers"
        import datetime
        entry["detected_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        cache[key] = entry
        save_endpoint_cache(cache)

    result = {"updated": updated}
    if backoff_result:
        result["backoff"] = backoff_result
    return result


def main():
    parser = argparse.ArgumentParser(description="限流调度器")
    sub = parser.add_subparsers(dest="command", required=True)

    # check
    p_check = sub.add_parser("check", help="检查限流状态")
    p_check.add_argument("--endpoint", required=True)
    p_check.add_argument("--model", required=True)
    p_check.add_argument("--estimated-tokens", type=int, default=None)

    # record
    p_record = sub.add_parser("record", help="记录请求消耗")
    p_record.add_argument("--endpoint", required=True)
    p_record.add_argument("--model", required=True)
    p_record.add_argument("--tokens", type=int, required=True)

    # backoff
    p_backoff = sub.add_parser("backoff", help="429 退避")
    p_backoff.add_argument("--endpoint", required=True)
    p_backoff.add_argument("--model", required=True)
    p_backoff.add_argument("--retry-after", type=int, default=None)

    # parse-headers
    p_parse = sub.add_parser("parse-headers", help="解析响应头限流信息")
    p_parse.add_argument("--endpoint", required=True)
    p_parse.add_argument("--model", required=True)
    p_parse.add_argument("--headers", required=True, help="响应头 JSON")

    args = parser.parse_args()

    if args.command == "check":
        result = cmd_check(args.endpoint, args.model, args.estimated_tokens)
    elif args.command == "record":
        result = cmd_record(args.endpoint, args.model, args.tokens)
    elif args.command == "backoff":
        result = cmd_backoff(args.endpoint, args.model, args.retry_after)
    elif args.command == "parse-headers":
        result = cmd_parse_headers(args.endpoint, args.model, args.headers)
    else:
        result = {"error": f"Unknown command: {args.command}"}

    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

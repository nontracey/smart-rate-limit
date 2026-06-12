#!/usr/bin/env python3
"""探测 AI 端点的模型能力（context_window、限流配额等）。

数据来源优先级：平台 API 探测 → 本地缓存 → 保守默认值
缓存位置：~/.qwen/cache/smart-rate-limit/endpoint-cache.json
"""

import argparse
import json
import re
import sys
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

CACHE_DIR = Path.home() / ".qwen" / "cache" / "smart-rate-limit"
CACHE_FILE = CACHE_DIR / "endpoint-cache.json"

CONSERVATIVE_DEFAULTS = {
    "context_window": 4096,
    "max_output_tokens": 1024,
    "rpm": 3,
    "tpm": 40000,
    "rpd": None,
    "concurrency": 1,
}

# 已知平台的默认限流（免费/基础 tier）
PLATFORM_DEFAULTS = {
    "api.openai.com": {
        "gpt-4o": {"context_window": 128000, "max_output_tokens": 16384, "rpm": 500, "tpm": 30000},
        "gpt-4o-mini": {"context_window": 128000, "max_output_tokens": 16384, "rpm": 500, "tpm": 200000},
        "gpt-4.1": {"context_window": 1047576, "max_output_tokens": 32768, "rpm": 500, "tpm": 200000},
        "gpt-4.1-mini": {"context_window": 1047576, "max_output_tokens": 32768, "rpm": 500, "tpm": 200000},
        "gpt-4.1-nano": {"context_window": 1047576, "max_output_tokens": 32768, "rpm": 500, "tpm": 200000},
        "o3": {"context_window": 200000, "max_output_tokens": 100000, "rpm": 500, "tpm": 30000},
        "o4-mini": {"context_window": 200000, "max_output_tokens": 100000, "rpm": 500, "tpm": 30000},
    },
    "api.anthropic.com": {
        "claude-sonnet-4-20250514": {"context_window": 200000, "max_output_tokens": 64000, "rpm": 50, "tpm": 40000},
        "claude-3-5-sonnet-20241022": {"context_window": 200000, "max_output_tokens": 8192, "rpm": 50, "tpm": 40000},
        "claude-3-5-haiku-20241022": {"context_window": 200000, "max_output_tokens": 8192, "rpm": 50, "tpm": 40000},
        "claude-opus-4-20250514": {"context_window": 200000, "max_output_tokens": 32000, "rpm": 50, "tpm": 40000},
    },
    "api.deepseek.com": {
        "deepseek-chat": {"context_window": 64000, "max_output_tokens": 8192, "rpm": 30, "tpm": None},
        "deepseek-coder": {"context_window": 64000, "max_output_tokens": 8192, "rpm": 30, "tpm": None},
        "deepseek-reasoner": {"context_window": 64000, "max_output_tokens": 8192, "rpm": 30, "tpm": None},
    },
    "generativelanguage.googleapis.com": {
        "gemini-2.5-pro": {"context_window": 1048576, "max_output_tokens": 65536, "rpm": 5, "tpm": None},
        "gemini-2.5-flash": {"context_window": 1048576, "max_output_tokens": 65536, "rpm": 10, "tpm": None},
        "gemini-2.0-flash": {"context_window": 1048576, "max_output_tokens": 8192, "rpm": 15, "tpm": None},
    },
}

# 域名别名映射（同一平台的不同域名）
DOMAIN_ALIASES = {
    "openai.com": "api.openai.com",
    "chat.openai.com": "api.openai.com",
    "anthropic.com": "api.anthropic.com",
    "deepseek.com": "api.deepseek.com",
    "googleapis.com": "generativelanguage.googleapis.com",
}


def normalize_host(host: str) -> str:
    """将域名归一化到标准形式。"""
    host = host.lower().strip()
    # 去掉协议前缀
    for prefix in ("https://", "http://"):
        if host.startswith(prefix):
            host = host[len(prefix):]
    # 去掉路径和端口
    host = host.split("/")[0].split(":")[0]
    # 查别名
    return DOMAIN_ALIASES.get(host, host)


def cache_key(host: str, model: str) -> str:
    return f"{normalize_host(host)}|{model}"


def load_cache() -> dict:
    if CACHE_FILE.exists():
        try:
            return json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def save_cache(cache: dict):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_FILE.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")


def detect_openai(api_base: str, model: str, api_key: str | None) -> dict | None:
    """探测 OpenAI 兼容端点。"""
    base = api_base.rstrip("/") if api_base else f"https://api.openai.com/v1"
    url = f"{base}/models/{model}"
    headers = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        context = data.get("context_length") or data.get("context_window")
        max_out = data.get("max_output_tokens")
        result = {}
        if context:
            result["context_window"] = context
        if max_out:
            result["max_output_tokens"] = max_out
        return result if result else None
    except Exception:
        return None


def detect_ollama(model: str) -> dict | None:
    """探测本地 Ollama。"""
    try:
        url = "http://localhost:11434/api/show"
        req = urllib.request.Request(url, data=json.dumps({"name": model}).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        params = data.get("parameters", {})
        context = params.get("num_ctx")
        result = {}
        if context:
            result["context_window"] = int(context)
        result["rpm"] = 1000  # 本地基本不限
        result["tpm"] = None
        return result if result else None
    except Exception:
        return None


def detect(host: str, model: str, api_key: str | None, api_base: str | None) -> dict:
    """主探测逻辑。"""
    norm_host = normalize_host(host)
    cache = load_cache()
    key = cache_key(host, model)

    # 1. 查缓存
    if key in cache:
        entry = cache[key]
        if entry.get("source") != "fallback_default":
            entry["cached"] = True
            return entry

    # 2. 查平台默认值
    result = None
    platform_defaults = PLATFORM_DEFAULTS.get(norm_host, {})
    model_defaults = platform_defaults.get(model)
    if model_defaults:
        result = dict(model_defaults)
        result["source"] = "platform_defaults"

    # 3. API 探测
    if norm_host == "localhost" or "127.0.0.1" in norm_host or ".local" in norm_host:
        detected = detect_ollama(model)
    else:
        detected = detect_openai(api_base, model, api_key)

    if detected:
        # API 探测结果覆盖平台默认值
        if result:
            result.update(detected)
        else:
            result = detected
        result["source"] = "api_detection"

    # 4. 兜底
    if not result:
        result = dict(CONSERVATIVE_DEFAULTS)
        result["source"] = "fallback_default"

    result["detected_at"] = datetime.now(timezone.utc).isoformat()
    result["endpoint"] = norm_host
    result["model"] = model

    # 写缓存
    cache[key] = result
    save_cache(cache)

    return result


def main():
    parser = argparse.ArgumentParser(description="探测 AI 端点模型能力")
    parser.add_argument("--endpoint", required=True, help="端点域名（如 api.openai.com）")
    parser.add_argument("--model", required=True, help="模型名称")
    parser.add_argument("--api-key", default=None, help="API Key（部分端点需要）")
    parser.add_argument("--api-base", default=None, help="API Base URL（自定义端点）")
    args = parser.parse_args()

    result = detect(args.endpoint, args.model, args.api_key, args.api_base)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Token 估算器——预估文本/文件的 token 消耗，给出大请求预警。

不依赖 tiktoken，使用简易规则估算。
输出结构化建议，由 agent 决定如何调整。
"""

import argparse
import json
import sys
from pathlib import Path

CACHE_DIR = Path.home() / ".qwen" / "cache" / "smart-rate-limit"
ENDPOINT_CACHE_FILE = CACHE_DIR / "endpoint-cache.json"


def normalize_host(host: str) -> str:
    host = host.lower().strip()
    for prefix in ("https://", "http://"):
        if host.startswith(prefix):
            host = host[len(prefix):]
    host = host.split("/")[0].split(":")[0]
    return host


def cache_key(host: str, model: str) -> str:
    return f"{normalize_host(host)}|{model}"


def get_endpoint_info(host: str, model: str) -> dict:
    """从端点缓存获取模型信息。"""
    if ENDPOINT_CACHE_FILE.exists():
        try:
            cache = json.loads(ENDPOINT_CACHE_FILE.read_text(encoding="utf-8"))
            key = cache_key(host, model)
            return cache.get(key, {})
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def estimate_tokens(text: str) -> int:
    """简易 token 估算。

    规则：
    - 中文：~1.5 token/字
    - 英文：~0.75 token/word（~0.25 token/char）
    - 代码/混合：~1.0 token/char 的加权平均
    - 整体取 max(中文估算, 英文估算) 作为保守上界
    """
    if not text:
        return 0

    # 中文字符数
    cjk_count = sum(1 for c in text if '\u4e00' <= c <= '\u9fff' or '\u3400' <= c <= '\u4dbf')
    # 非中文字符
    other_count = len(text) - cjk_count

    # 中文：1.5 token/字
    cjk_tokens = cjk_count * 1.5
    # 非中文：~0.25 token/char（英文约 4 char/token）
    other_tokens = other_count * 0.3

    return max(1, int(cjk_tokens + other_tokens))


def cmd_estimate(text: str | None, file_path: str | None, host: str, model: str) -> dict:
    """估算 token 并给出建议。"""
    if file_path:
        try:
            content = Path(file_path).read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            return {"error": f"Cannot read file: {e}"}
    elif text:
        content = text
    else:
        return {"error": "Must provide --text or --file"}

    estimated = estimate_tokens(content)
    info = get_endpoint_info(host, model)
    context_window = info.get("context_window")
    max_output = info.get("max_output_tokens", 4096)

    result = {
        "estimated_tokens": estimated,
        "char_count": len(content),
        "context_window": context_window,
        "max_output_tokens": max_output,
    }

    suggestions = []

    if context_window:
        headroom = context_window - estimated
        result["headroom"] = headroom

        if headroom < 0:
            result["risk"] = "overflow"
            suggestions.append(f"输入预估 {estimated} tokens，超出上下文窗口 {context_window}")
            # 建议分步粒度
            safe_chunk = int(context_window * 0.6)
            steps = max(1, (estimated + safe_chunk - 1) // safe_chunk)
            suggestions.append(f"建议分 {steps} 步操作，每步约 {safe_chunk} tokens")
            if file_path:
                line_count = content.count('\n') + 1
                lines_per_step = max(1, line_count // steps)
                suggestions.append(f"文件共 {line_count} 行，建议每步读约 {lines_per_step} 行（使用 offset+limit）")
        elif headroom < max_output:
            result["risk"] = "high"
            suggestions.append(f"输入预估 {estimated} tokens，输出空间仅 {headroom} tokens")
            suggestions.append("建议缩小操作范围，只处理相关部分")
        elif headroom < context_window * 0.3:
            result["risk"] = "medium"
            suggestions.append(f"输入预估 {estimated} tokens，上下文剩余 {headroom} tokens")
            suggestions.append("可以考虑缩小搜索范围以提高输出质量")
        else:
            result["risk"] = "low"
    else:
        result["risk"] = "unknown"
        suggestions.append("未知上下文窗口大小，建议先运行 detect-limits 探测端点能力")

    result["suggestions"] = suggestions
    return result


def main():
    parser = argparse.ArgumentParser(description="Token 估算与预警")
    parser.add_argument("--text", default=None, help="待估算的文本")
    parser.add_argument("--file", default=None, help="待估算的文件路径")
    parser.add_argument("--endpoint", required=True, help="端点域名")
    parser.add_argument("--model", required=True, help="模型名称")
    args = parser.parse_args()

    result = cmd_estimate(args.text, args.file, args.endpoint, args.model)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

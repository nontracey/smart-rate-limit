# Smart Rate Limit

AI 端点限流顾问——探测配额、预警大请求、429 退避。只输出建议，不替 agent 做决策。

## 何时用

| 时机 | 命令 |
|------|------|
| 首次使用新端点 | `detect` |
| 并发启动子 agent 前 | `check` |
| API 响应返回限流头 | `parse-headers` |
| 收到 429 | `backoff` |
| 大文件/大上下文操作前 | `estimate` |

## 命令

所有命令输出 JSON，脚本路径：`~/code/smart-rate-limit/scripts/`

```bash
# 探测端点能力（首次自动缓存）
python3 scripts/detect-limits.py --endpoint HOST --model MODEL [--api-key KEY] [--api-base URL]

# 查限流状态
python3 scripts/rate-limiter.py check --endpoint HOST --model MODEL

# 记录请求消耗
python3 scripts/rate-limiter.py record --endpoint HOST --model MODEL --tokens NUM

# 解析响应头更新限流信息
python3 scripts/rate-limiter.py parse-headers --endpoint HOST --model MODEL --headers '{"x-ratelimit-remaining":"42",...}'

# 429 退避
python3 scripts/rate-limiter.py backoff --endpoint HOST --model MODEL [--retry-after SECONDS]

# 估算 token 数
python3 scripts/estimate-tokens.py --text "内容" [--file PATH] --model MODEL
```

## 数据来源优先级

平台响应头（最准）→ 平台 API 探测 → 本地缓存 → 保守默认值

## 缓存位置

`~/.qwen/cache/smart-rate-limit/` — 跨项目共享，自动创建

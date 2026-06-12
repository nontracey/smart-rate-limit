# Smart Rate Limit

AI 端点限流顾问——探测配额、预警大请求、429 退避。只输出建议，不替 agent 做决策。

## 解决什么问题

Agent 并发场景下容易触发模型平台的 429 限流和 token limit，当前行为是"撞墙才停"。本工具提供预防性限流建议，让主 agent 提前调整策略。

## 核心原则

- **顾问，不是执行者** — 输出结构化建议，决策权在主 agent
- **不自动分块** — 告诉主 agent 让主 agent 自己按业务边界分步
- **不每次请求前查限流** — RPM/TPM 是固定值，查一次缓存即可
- **自适应探测** — 优先以端点对应平台的对应模型的实际限制为准，自己去查，查不到才退回保守默认值
- **不增加额外请求数** — 限流信息从已有 API 响应头中学习

## 数据来源优先级

```
平台响应头（最准）→ 平台 API 探测 → 本地缓存 → 保守默认值
```

## 安装

```bash
git clone https://github.com/nontracey/smart-rate-limit.git ~/code/smart-rate-limit
```

## 使用

所有命令输出 JSON，脚本路径：`~/code/smart-rate-limit/scripts/`

### 探测端点能力（首次使用新端点时）

```bash
python3 scripts/detect-limits.py --endpoint api.openai.com --model gpt-4o
```

输出：
```json
{
  "context_window": 128000,
  "max_output_tokens": 16384,
  "rpm": 500,
  "tpm": 30000,
  "source": "platform_defaults",
  "endpoint": "api.openai.com",
  "model": "gpt-4o"
}
```

支持 `--api-key` 和 `--api-base` 参数用于自定义端点探测。

### 查限流状态（并发启动子 agent 前）

```bash
python3 scripts/rate-limiter.py check --endpoint api.openai.com --model gpt-4o
```

输出：
```json
{
  "allowed": true,
  "rpm_remaining": 42,
  "tpm_remaining": 78000,
  "wait_seconds": 0,
  "suggestions": []
}
```

### 记录请求消耗

```bash
python3 scripts/rate-limiter.py record --endpoint api.openai.com --model gpt-4o --tokens 3500
```

### 解析响应头（每次 API 响应后）

```bash
python3 scripts/rate-limiter.py parse-headers \
  --endpoint api.openai.com --model gpt-4o \
  --headers '{"x-ratelimit-remaining-requests":"42","x-ratelimit-limit-tokens":"100000"}'
```

支持 OpenAI 风格（`x-ratelimit-*`）和 Anthropic 风格（`ratelimit-*`）响应头。

### 429 退避

```bash
python3 scripts/rate-limiter.py backoff --endpoint api.openai.com --model gpt-4o --retry-after 30
```

指数退避 + jitter，防止惊群。

### Token 估算（大文件操作前预警）

```bash
# 估算文本
python3 scripts/estimate-tokens.py --text "大段文本内容" --endpoint api.openai.com --model gpt-4o

# 估算文件
python3 scripts/estimate-tokens.py --file /path/to/large-file.py --endpoint api.openai.com --model gpt-4o
```

输出：
```json
{
  "estimated_tokens": 125000,
  "context_window": 128000,
  "headroom": 3000,
  "risk": "high",
  "suggestions": [
    "输入预估 125000 tokens，输出空间仅 3000 tokens，风险: high",
    "建议缩小操作范围，只处理相关部分"
  ]
}
```

## 触发时机

| 时机 | 命令 |
|------|------|
| 首次使用新端点 | `detect-limits.py` |
| 并发启动子 agent 前 | `rate-limiter.py check` |
| API 响应返回限流头 | `rate-limiter.py parse-headers` |
| 收到 429 | `rate-limiter.py backoff` |
| 大文件/大上下文操作前 | `estimate-tokens.py` |

## 缓存位置

`~/.qwen/cache/smart-rate-limit/` — 跨项目共享，自动创建

| 文件 | 说明 |
|------|------|
| `endpoint-cache.json` | 端点能力 + 限流缓存 |
| `rate-limit-state.json` | 退避状态 + 滑动窗口请求记录 |

## 已知平台默认值

内置以下平台的常见模型默认配额（免费/基础 tier），API 探测成功后会覆盖：

- OpenAI（gpt-4o / gpt-4.1 / o3 / o4-mini 等）
- Anthropic（claude-sonnet-4 / claude-opus-4 / claude-3.5 等）
- DeepSeek（deepseek-chat / deepseek-coder / deepseek-reasoner）
- Google Gemini（gemini-2.5-pro / gemini-2.5-flash / gemini-2.0-flash）
- 本地 Ollama（自动探测，基本不限）

## 依赖

零外部依赖，仅使用 Python 3 标准库。

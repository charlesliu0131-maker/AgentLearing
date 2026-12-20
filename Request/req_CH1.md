# CH1 · 代码要求（LLM API、Prompt 与结构化输出）

> 第一章的每日任务，最新一天在最下面。
> 布置模板 / 完成记录模板见 `request.md` §三；规则见 `../../Knowledge/05-代码项目与提交.md`。
> 批改通过后，在当天任务段下方追加「完成记录」；本章验收通过后整段移到 `Coding/log/M1-llm-gateway.md`。

---

### D01（CH1-D01）· 模型 API 与参数（约 3 小时 · 待做）

#### 基于哪里改
- 目录：`Coding/CH1-D01/`（第一天，从零开始，**无基线**）；子目录 `app/llm/` `exp/` `tests/` 已建空壳
- 依赖/虚拟环境：**共享** `Coding/.venv` + `Coding/pyproject.toml`（不要在这里再建 pyproject / .venv）
- 依据：`学习笔记/CH1_D1-模型API与参数.md`（PPT 1-2 的 P5–P21）

#### 任务

**1. `app/config.py`（15 分钟）——Settings**
```python
class Settings(BaseSettings):
    deepseek_api_key: str
    deepseek_base_url: str = "https://api.deepseek.com"
    default_model: str = "deepseek-flash"
    timeout_s: float = 30.0
```
- 用 pydantic-settings 读 `../.env`：用**绝对路径定位** `Path(__file__).resolve().parents[2] / ".env"`（不依赖 cwd）
- 缺 `deepseek_api_key` 在**构造 Settings 时就报错**，不要等到第一次调用才 401
- 打印配置时绝不能带出 key 值

**2. `app/llm/client.py`（50 分钟）——统一调用入口**
```python
@dataclass(frozen=True)
class ChatResult:
    text: str
    prompt_tokens: int
    completion_tokens: int
    finish_reason: str
    model: str
    latency_ms: float

class LLMHTTPError(Exception):
    def __init__(self, status_code: int, body: str, retry_after: str | None = None): ...

class ResponseParseError(Exception): ...

class LLMClient:
    def __init__(self, settings: Settings, *, transport=None): ...   # transport 用于测试注入
    def chat(self, messages, *, max_tokens: int = 512,
             temperature: float = 0.2) -> ChatResult: ...
```
- 用 **httpx 直接 POST** `{base_url}/chat/completions`（不引 openai SDK）
- 取值路径按 P7：`choices[0].message.content` / `finish_reason` / `usage.prompt_tokens` / `completion_tokens` / `model`
- 非 2xx → 抛 `LLMHTTPError(status_code, body[:500], retry_after=响应头 Retry-After)`
- 响应体不是预期结构（无 `choices`、非 JSON）→ 抛 `ResponseParseError`，**不要静默返回空文本**
- `latency_ms` 用 `time.perf_counter()` 前后差 ×1000
- 允许注入 `httpx.MockTransport`（`transport=` 参数）→ 测试不花钱
- **这里不重试、不 sleep**（重试是 D6 的事，本轮只做「分类」）

**3. `app/llm/errors.py`（40 分钟）——先分类，再决定**
```python
class Decision(StrEnum):
    RETRY = "retry"
    FALLBACK = "fallback"
    GIVE_UP = "give_up"

def classify(exc: Exception) -> tuple[Decision, str]: ...
def backoff_seconds(attempt: int) -> float: ...
```
- 按 P19 五阶段 + 状态码：`429 / 500 / 502 / 503 / 504` → `RETRY`；`401 / 402 / 403 / 400 / 404 / 422` → `GIVE_UP`；reason 写清是哪一类
- `httpx.TimeoutException` / `httpx.ConnectError` → `RETRY`
- `backoff_seconds` 按 P20 公式：`min(8, 0.5 * 2**attempt) + random.uniform(0, 0.2)`；docstring 写出 attempt 0/1/2 的区间

**4. `exp/01_params.py`（25 分钟，真跑）**
- 同一 prompt 各跑 2 次：`temperature = 0.0 / 0.2 / 1.0`（max_tokens=60），打印「两次输出是否完全相同」
- 再用 `max_tokens=16` 强制截断：打印 `finish_reason`（应为 `length`），并断言「截断结果不能被当作完整结果」
- 结论 2 行写进脚本末尾注释
- 运行方式：脚本内 `sys.path.insert(0, str(Path(__file__).resolve().parent.parent))`（否则 `import app` 找不到）

**5. `exp/02_failures.py`（20 分钟，真跑 + mock）**
- 真跑：坏 key → 状态码 → `classify()` 结果；不存在的模型名 → 状态码 → `classify()` 结果
- 用 `httpx.MockTransport` 模拟 429、超时 → `classify()` 结果
- 打印表：`case | status | decision | reason`

**6. `tests/`（40 分钟，≥8 条，全 mock 不花钱）**
- `test_chat_returns_parsed_fields`：MockTransport 返回固定 JSON → 五个字段都对
- `test_finish_reason_length_is_preserved`：截断样本 `finish_reason == "length"` 原样带出
- `test_http_error_raises_with_status`：401 → `LLMHTTPError.status_code == 401`
- `test_retry_after_header_is_read`：429 + `Retry-After` 头 → 属性有值
- `test_bad_body_raises_response_parse_error`：缺 `choices` → `ResponseParseError`
- `test_classify_429_retry` / `test_classify_401_give_up` / `test_classify_timeout_retry`
- `test_backoff_attempt_bounds`：patch `random.uniform` → 断言 attempt 0/1/2 的基值与 `min(8, …)` 封顶

**7. `内容更新.md`（10 分钟）**
- 按 `Knowledge/05` 的模板写：今日新增功能 / 如何实现 / 验证

#### 不许做什么
- 代码、测试、日志里出现 key 字面量（只允许从 `Coding/.env` 读）
- 引 `openai` SDK（用 httpx，本轮就是自己封装）
- 在 `client.chat` 里重试或 `sleep`（D6 才做）
- 把 `finish_reason == "length"` 的结果当完整结果解析
- `except Exception: pass`，或出错返回空 `ChatResult`
- 在 `CH1-D01/` 里建 `pyproject.toml` / `.venv`
- import 别的天目录的代码

#### 验收（我会真跑）
```bash
cd Coding/CH1-D01 && ../.venv/bin/python -m pytest -q        # ≥8 passed
../.venv/bin/python exp/01_params.py                         # 参数对比表 + length 截断断言
../.venv/bin/python exp/02_failures.py                       # 真 401/404 + mock 429/超时 → Decision
ls CH1-D01/内容更新.md                                        # 存在
grep -rn "sk-" CH1-D01/app CH1-D01/exp CH1-D01/tests          # 应无输出
```
- [ ] P5–P21 落点齐：封装输入/输出（client）· 失败分类（errors）· 参数实验 · 截断判定
- [ ] `tests/` 覆盖当天全量（本天全部模块），全 mock，不发起真实调用
- [ ] `内容更新.md` 三段齐全
- [ ] 结构符合工程实际：`app/config.py` + `app/llm/{client,errors}.py`，不把全部堆一个文件

#### 完成记录 · 2026-12-18
（目录：`Coding/CH1-D01/`）

今日实现 D01 同步 LLM 调用底座（配置 / 统一调用入口 / 失败分类与退避 / 参数与失败实验）。

- 定义 `app/config.py::Settings`：pydantic-settings 绝对路径读 `Coding/.env`（`parents[2]`）；缺 key 在构造期 ValidationError；`__repr__` / `__str__` / `redacted()` 三处脱敏。
- 定义 `app/llm/client.py::LLMClient.chat()` → `ChatResult(text, prompt_tokens, completion_tokens, finish_reason, model, latency_ms)`：httpx 直连 `/chat/completions`；非 2xx → `LLMHTTPError(status_code, body[:500], retry_after)`；结构异常 → `ResponseParseError`；`transport=` 可注入 MockTransport；`extra_body` 透传（默认 None）；**本层不重试**。
- 定义 `app/llm/errors.py::classify()` → `(Decision retry/fallback/give_up, reason)`；`backoff_seconds(attempt) = min(8, 0.5*2**attempt) + U(0, 0.2)`。
- 新增 `exp/01_params.py`、`exp/02_failures.py`、`tests/{test_config,test_client,test_errors}.py`（25 条）、`内容更新.md`。

**验证（真跑）**
- `cd CH1-D01 && ../.venv/bin/python -m pytest -q` → **25 passed**
- exp/01：temp 0.0 两次相同=是；0.2 / 1.0=否；`max_tokens=16` → `finish_reason=length`（completion_tokens=16）
- exp/02：真·坏 key → 401 give_up；真·不存在模型 → 400 give_up；mock 429 → retry（Retry-After='2'）；mock ConnectTimeout → retry
- 实测发现：`deepseek-flash` 默认思考，小 `max_tokens` 会被 `reasoning_tokens` 占满（`content=""`）→ 传 `thinking=disabled` 后 60/16 预算才作用于答案

**内容更新**：`Coding/CH1-D01/内容更新.md` 已写
**提交**：`acae2fd feat(ch1-d01): 配置、统一 LLM 调用入口、失败分类与退避、参数实验`

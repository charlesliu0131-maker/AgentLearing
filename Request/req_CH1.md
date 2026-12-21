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

---

### D02（CH1-D02）· SSE 与低延迟转发（约 3 小时 · 待做）

#### 基于哪里改
- 目录：`Coding/CH1-D02/`；新建后把 `CH1-D01` 的 `app/`、`tests/`、`exp/` **整目录复制**进来（含旧测试 25 条，D02 全量测试 = 旧 25 + 新增）
- 基线：复用 `CH1-D01/app/llm/{client,errors}.py` 与 `app/config.py`（现状一句话：`LLMClient.chat()` 同步非流式调用，只拿完整结果）
- 依赖/虚拟环境：共享 `Coding/.venv`，不复制
- 依据：`学习笔记/CH1_D2-SSE与低延迟转发.md`（PPT 1-3 的 P9–P18、P22）

#### 任务

**1. `app/llm/events.py`（30 分钟）——RunEvent 协议（P14）**
```python
EventType = Literal["run.started", "text.delta", "tool.started", "tool.completed",
                    "run.retrying", "run.completed", "run.failed", "run.cancelled"]

class RunEvent(BaseModel):
    schema_version: Literal["1"] = "1"
    run_id: str
    seq: int = Field(ge=0)
    type: EventType
    created_at: datetime
    data: dict[str, Any] = Field(default_factory=dict)

def make_event(run_id: str, seq: int, type: EventType, data: dict | None = None) -> RunEvent: ...
```
- `schema_version` 强制 `"1"`：未知 type 由消费端忽略或降级，**不崩溃**

**2. `app/llm/sse.py`（30 分钟）——编码器纯函数（P15）**
```python
def encode_sse(event: RunEvent) -> bytes      # id: {seq}\nevent: {type}\ndata: {json}\n\n
def encode_heartbeat() -> bytes               # b": heartbeat\n\n"
```
- `ensure_ascii=False`；`data` 单行 JSON；两个函数必须是**纯函数**（无 IO、无时钟）

**3. `app/llm/streaming.py`（40 分钟）——SSEDecoder 状态机（P9/P10）**
```python
@dataclass(frozen=True)
class SSEEvent:
    seq: int | None    # 来自 id: 行
    event: str         # 来自 event: 行
    data: str          # 多行 data 按 \n 拼接

class SSEDecoder:
    def feed(self, raw: bytes) -> list[SSEEvent]: ...
    def close(self) -> int: ...   # 返回被丢弃的残帧行数
```
- **UTF-8 增量解码**（增量 decoder 或 bytes 缓冲），任意字节切分都能恢复（TC06）
- 空行分帧；`:` 开头 = 心跳注释行 → **不产生事件、不占 seq**；流结束缓冲非空 → **丢弃残帧并计数**，不补空行硬解

**4. `app/llm/adapter.py`（45 分钟）——归一化（P17/P18）**
```python
@dataclass(frozen=True)
class ModelStreamEvent:
    type: str                    # text_delta | usage | finish | error
    text: str = ""
    usage: dict | None = None
    finish_reason: str | None = None
    error: str | None = None

class StreamingModel(Protocol):
    def stream(self, messages, *, max_tokens: int = 512) -> AsyncIterator[ModelStreamEvent]: ...

class DeepSeekStreamAdapter:
    def __init__(self, settings: Settings, *, transport=None): ...
    def stream(self, messages, *, max_tokens: int = 512, extra_body: dict | None = None) -> AsyncIterator[ModelStreamEvent]: ...
```
- `httpx.AsyncClient.stream` 手动解析 SSE（不用 openai SDK；httpx 无隐式重试，天然满足 P16 的 `max_retries=0`）
- **4 类边界**（P17）：chunk 无 `choices`（usage-only）→ `usage` 事件；`delta.content` None/空 → 不产 `text.delta`；`finish_reason` → `finish` 事件（原样带出）；行不是合法 JSON → `error` 事件（**不崩、不断流**）
- 换模型只加 Adapter 类，下游不动（CP-12）

**5. `exp/03_vendor_stream.py`（20 分钟，真跑）**
- 真跑一次流式（`thinking=disabled`），统计：总 chunk 数、text.delta 数、空 content chunk 数、usage-only chunk 数、`finish_reason`、**TTFT（首个非空 text.delta）** 与总耗时
- 打印前 5 帧原始 data（截断到 120 字）
- 结论 2 行写进脚本末尾注释

**6. `tests/`（40 分钟）**
- 新增 `test_sse.py`：**TC01–TC06 全覆盖**（中文往返 / 换行转义 / 引号反斜杠 / 空 delta 不占 seq / >64KB 大 payload / **任意 1 字节切分都能恢复**）+ 心跳不产事件不占 seq + 残帧丢弃计数
- 新增 `test_adapter.py`：MockTransport 假 SSE 流 → 正常 delta / 无 choices / content None / finish_reason=length / usage chunk / 非 JSON 行，各断言 `ModelStreamEvent`
- **旧 25 条原样保留继续跑**（复制进来的 test_config / test_client / test_errors）

**7. `内容更新.md`（10 分钟）**
- 按 `Knowledge/05` 模板写：今日新增功能 / 如何实现（含「相对上一天：复制了哪些文件」）/ 验证

#### 不许做什么
- decoder / encoder 里做任何业务解释（协议层只管编解码）
- 把供应商 chunk 的原始字段（`id`/`object`/`created`）透传进 `RunEvent`（Adapter 边界）
- 在 adapter 里重试 / 重连 / sleep（D4/D6 的事）
- 修改 `CH1-D01/` 的任何文件（复制后只改 CH1-D02 内的副本）
- 引 websockets / openai SDK
- 在 `CH1-D02/` 建 `pyproject.toml` / `.venv`

#### 验收（我会真跑）
```bash
cd Coding/CH1-D02 && ../.venv/bin/python -m pytest -q        # ≥33 passed（旧25 + 新增）
../.venv/bin/python exp/03_vendor_stream.py                  # 真跑统计表 + TTFT
ls CH1-D02/内容更新.md                                        # 存在
grep -rn "sk-" CH1-D02/app CH1-D02/exp CH1-D02/tests          # 应无输出
```
- [ ] TC01–TC06 全过（尤其任意字节切分）
- [ ] 心跳不产生业务事件、不占 seq；残帧丢弃有计数
- [ ] Adapter 4 类边界各有测试，`finish_reason` 原样带出
- [ ] 旧 25 条测试全部保留且通过（当天全量）
- [ ] `内容更新.md` 三段齐全；结构符合工程实际（events/sse/streaming/adapter 各司其职，不堆一个文件）

#### 完成记录 · 2026-12-20
（目录：`Coding/CH1-D02/`；基线 = 复制 `CH1-D01` 的 `app/` `tests/` `exp/`）

今日实现 D02 流式协议层四件套（RunEvent 协议 / SSE 编码 / SSE 解码状态机 / 供应商流式 Adapter）。

- 定义 `app/llm/events.py`：`RunEvent(BaseModel)`（`schema_version` 锁 `"1"`、`seq ≥ 0`、`EventType` 八值 Literal、`data` dict）+ `make_event()` 统一生产入口（UTC 时间戳）。
- 定义 `app/llm/sse.py`：`encode_sse(event)` / `encode_heartbeat()` 纯函数——`data` 单行 JSON（`ensure_ascii=False`），心跳为注释帧 `b": heartbeat\n\n"`，不占 seq。
- 定义 `app/llm/streaming.py::SSEDecoder`：增量 UTF-8 解码（多字节字符跨 feed 拼回）、空行分帧（兼容 CRLF / 混合换行）、心跳不产事件、多行 `data:` 拼接、**残帧丢弃并按行计数**；`feed()` 增量扫描（O(新增字节+产出帧)，不整缓冲重扫）。
- 定义 `app/llm/adapter.py`：`ModelStreamEvent`（text_delta/usage/finish/error 四类）+ `StreamingModel` Protocol + `DeepSeekStreamAdapter`（`httpx.AsyncClient.stream` 手动解析，`normalize_vendor_frame` 纯函数覆盖 P17 四类边界；坏 JSON 只转 error 事件不断流）。
- 新增 `exp/03_vendor_stream.py`（真跑统计）、`tests/test_sse.py`（12 个）、`tests/test_adapter.py`（10 个）；旧 25 条原样保留。

**验证（真跑）**
- `cd CH1-D02 && ../.venv/bin/python -m pytest -q` → **52 passed**（旧 25 + 新 27）
- TC01–TC06 全过：中文+emoji 往返、载荷换行/引号/反斜杠转义、空 delta 不占 seq、>64KB 单事件、**逐字节切分与 2/3/7/13/64/4096 字节块均完整恢复**
- exp/03（真实 DeepSeek SSE）：111 帧 / 108 个非空 text.delta / 2 空帧 / [DONE]×1 / 0 残帧；**TTFT 390ms，总耗时 1142.9ms**；usage 账单原样记录（`prompt_cache_miss_tokens=51`）
- **实测发现**：DeepSeek 的 usage **不是独立 usage-only 帧**，而是与 `finish_reason` 同帧（`choices` 仍在）；Adapter 在同一帧产出 `finish + usage` 两个事件，PPT P17 的「usage-only 帧」场景由 `choices=[]` 测试覆盖

**内容更新**：`Coding/CH1-D02/内容更新.md` 已写
**提交**：`1446f7a feat(ch1-d02): RunEvent 协议、SSE 编解码、流式 Adapter 与协议测试`

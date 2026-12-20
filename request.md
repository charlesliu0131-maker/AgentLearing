# Coding · 每日任务台

> 训练营伴随项目。**每天在前一天代码的基础上增量修改，最终长成一个完整可运行的 Agent。**
> 规则全文见 `../AGENTS.md`，代码规范见 `../Knowledge/05-代码项目与提交.md`。
> **分卷**：本文件只保留当前模块；模块验收通过后整段移到 `log/M<n>-*.md`，§五表格记一行。本文件由 Agent 维护：Agent 写「今日任务」→ 你写代码 → 我批改 → 通过后由 Agent 追加「完成记录」并提交 GitHub。

---

## 一、最终形态（蓝图）

目标：一个**能对话、能调工具、能中断续跑、能被评测、能被观测**的单 Agent 服务。

| 阶段 | 对应模块 | 主目录 | 累计能力 |
|---|---|---|---|
| D1–D7 | M1 LLM Gateway | `app/llm/` | 统一调用、流式、结构化输出、成本与延迟日志、429 降级 |
| D8–D12 | M2 Tool Runtime | `app/tools/` | 注册表、三级风险、参数校验、权限、审计、超时重试、MCP filesystem |
| D13–D17 | M3 Agent Loop | `app/agent/loop.py` | 轮数上限、终止条件、死循环检测、计划 |
| D18–D22 | M4 状态机 + Sandbox | `app/agent/state.py` | checkpoint 续跑、Docker sandbox、HITL 确认 |
| D23–D26 | M5 Context Engineering | `app/context/` | 预算、优先级、摘要、结果压缩、debug report |
| D27–D31 | M6 Memory + RAG | `app/memory/` | hybrid 检索、rerank、行号引用、项目记忆 |
| D32–D35 | M7 Multi-Agent | `app/agent/supervisor.py` | 四子 Agent、聚合、冲突仲裁 |
| D36–D40 | M8 Agent Eval | `eval/` | eval runner、golden set、judge、失败聚类 |
| D41–D44 | M9 生产化 | `deploy/` `app/obs/` | trace、replay、metrics、compose、runbook |
| D45–D49 | M10 DeerFlow + 作品集 | — | 对照改造 + 三件套 |

**不推翻重写**：每个模块只新增文件或扩展已有函数，旧接口保持向后兼容；必须改签名时在同一天写清改了什么、为什么。

---

## 二、目录结构

```
Coding/
├── .env                    # 唯一秘钥（不进 git）；各天通过 ../.env 读取
├── .env.example
├── .venv/                  # 共享虚拟环境（不进 git）
├── pyproject.toml          # 共享依赖声明（提交）
├── uv.lock                 # 共享锁定（提交）
├── shared/                 # 可复用模板 / 通用工具（与某天业务无关）
├── CH1-D01/                # 每天一个自成体系的文件夹（CH<章>-D<天>，章内天号 01 起）
│   ├── app/                # 当天代码：main.py config.py llm/ tools/ agent/ context/ memory/ obs/
│   ├── tests/              # 当天全量测试（复用的旧测试 + 新增测试）
│   ├── exp/                # 当天一次性验证脚本，不进主流程
│   ├── cli.py              # 命令行入口：ping / chat / run
│   └── 内容更新.md          # 必建：今日新增功能 + 如何实现
├── CH1-D02/ …              # 同章下一天
├── CH2-D01/ …              # 第二章第 1 天（章内天号重新从 01 起）
├── request.md              # 本文件
└── log/                    # 模块归档
```

**规则**：每天文件夹自成体系（**禁跨天引用**）；用到之前内容就把旧文件（含旧测试）**复制**进来再改；公共资产（key、模板、工具）放 `Coding/.env`、`Coding/shared/`；**依赖与虚拟环境共享一份**（`Coding/.venv`、`Coding/pyproject.toml`、`Coding/uv.lock`）。测试覆盖**当天全量**，不能只测新增。**死命令**：结构必须符合工程实际，不为复用迁就结构。历史遗留：D0–D6 仍在根目录，不迁移。

---

## 三、任务与记录模板（Agent 使用）

**布置模板**

````markdown
### Dn · YYYY-MM-DD · 主题（目录：`Coding/CH<章>-D<天>/`）

#### 基于哪里改
- 新建当天文件夹 `Coding/CH<章>-D<天>/`；把要用到的旧文件与旧测试**复制**进来（不许跨天引用）
- 依赖/虚拟环境**不复制**：共用 `Coding/.venv` + `Coding/pyproject.toml`
- 基线：复制自 `CH<章>-D<前一日>/app/xxx.py` 的 `某函数`（现状一句话）；结构按工程实际摆，不为复用迁就

#### 任务
1. 【新增】……（文件名 + 函数名 + 职责）
2. 【修改】……（改哪个函数、加什么行为、为什么）
3. 【测试】`tests/` 覆盖**当天全量**：复用的旧测试 + 新增测试（不能只测新增）
4. 【内容更新.md】写明今日新增功能 + 如何实现（必建）
5. 【验证】……（要打印/断言的数字或表）

#### 不许做什么
- ……

#### 验收（Agent 会真跑）
```bash
cd Coding/CH<章>-D<天> && ../.venv/bin/python -m pytest -q     # 期望输出
```

- [ ] ……
- [ ] 测试覆盖当天全量（复用的旧测试 + 新增测试都在跑）
- [ ] `内容更新.md` 已写
````

**完成记录模板（批改通过后 Agent 追加）**

```markdown
#### 完成记录 · YYYY-MM-DD
（目录：`Coding/CH<章>-D<天>/`）

今日实现 XXX 功能。

- 定义 `func_name(args) -> Ret`：函数功能一句话，关键行为一句话。
- 修改 `old_func`：增添 XXX 能力，原调用方式不变 / 签名变更点。
- 新增文件 `app/xxx.py`：职责一句话。

**验证**：关键命令与真实输出（数字，不是"运行成功"）。
**内容更新**：`Coding/CH<章>-D<天>/内容更新.md` 已写
**提交**：`feat(ch1-d07): 中文描述`
```

## 四、提交流程

细则见 `../Knowledge/05-代码项目与提交.md`。要点：批改通过才提交；**在当天目录** `../.venv/bin/python -m pytest -q` 全绿（当天全量测试）；暂存区无 `.env` / `sk-`；Conventional Commits + 中文（scope 用当天目录名）；push 后读回验证。提交由 Agent 执行。

---

## 五、当前进度

- **仓库**：远程已清空（空提交 `7c60844`）；按新规则从 `CH1-D01` 重新开始
- **已完成**：无（D0–D6 旧代码已删除；历史保存在本地 tag `backup/pre-reset`）
- **进行中**：CH1-D01（作业已布置）
- **已提交**：2（清空提交 + 骨架 `48247b8`）

### 已完成模块（归档后追加）
| 模块 | 完成日 | 归档文件 |
|---|---|---|
| — | — | — |

---

## 六、每日任务

> 最新一天在最下面。模块验收通过后，把该模块的所有日任务整段移到 `log/M<n>-*.md`。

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

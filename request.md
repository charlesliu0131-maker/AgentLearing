# Coding · 每日任务台

> 训练营伴随项目。**每天在前一天代码的基础上增量修改，最终长成一个完整可运行的 Agent。**
> 规则全文见 `../AGENTS.md`，代码规范见 `../Knowledge/05-代码项目与提交.md`。
> **分卷**：本文件只保留当前模块；模块验收通过后整段移到 `log/M<n>-*.md`，§七表格记一行。本文件由 Agent 维护：Agent 写「今日任务」→ 你写代码 → 我批改 → 通过后由 Agent 追加「完成记录」并提交 GitHub。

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

## 二、目录结构（随天数长出来，不是一次建全）

```
Coding/
├── app/
│   ├── main.py             # FastAPI 入口，路由逐个加
│   ├── config.py           # pydantic-settings 读 .env，Day 0
│   ├── llm/
│   │   ├── client.py       # 统一调用入口，D1
│   │   ├── errors.py       # 错误分类 → 重试/降级/放弃，D1
│   │   └── streaming.py    # SSE 翻译层，D2
│   ├── tools/              # M2
│   ├── agent/              # M3 M4
│   ├── context/            # M5
│   ├── memory/             # M6
│   └── obs/                # 日志 → trace → metrics
├── eval/                   # M8
├── deploy/                 # M9
├── exp/                    # 当天的一次性验证脚本，不进主流程
├── tests/
├── cli.py                  # 命令行入口：ping / chat / run
├── .env.example
└── request.md              # 本文件
```

---

## 三、今日任务模板（Agent 填写）

```markdown
## Dn · YYYY-MM-DD · 主题

### 基于哪里改
- 起点：`app/xxx.py` 的 `某函数`（现状一句话）

### 今日任务
1. 【新增】……（文件名 + 函数名 + 职责）
2. 【修改】……（改哪个函数、加什么行为、为什么）
3. 【验证】……（要打印/断言的数字或表）

### 验收标准
- [ ] `python cli.py xxx` 能跑通，输出……
- [ ] 故意制造失败 X，行为是……
- [ ] 新增代码不超过 N 行 / 不引入新依赖（除非说明理由）
```

### 完成记录模板（批改通过后 Agent 追加）

```markdown
### Dn 完成记录 · YYYY-MM-DD

今日实现 XXX 功能。

- 定义 `func_name(args) -> Ret`：函数功能一句话，关键行为一句话。
- 修改 `old_func`：增添 XXX 能力，原调用方式不变 / 签名变更点。
- 新增文件 `app/xxx.py`：职责一句话。

**验证**：贴关键命令与真实输出（数字，不是"运行成功"）。
**提交**：`feat(scope): 中文描述`
```

---

## 四、Day 0 · 脚手架（约 30 分钟）

### 基于哪里改
空仓库，无代码。第 0 天，不碰课程内容，只搭地基。

### 任务

**1. 工程骨架（5 分钟）**
```bash
cd /Volumes/Mac/Hermes/Coding
uv init --bare --name agent-learning --python 3.12
uv add fastapi uvicorn httpx pydantic-settings pytest
mkdir -p app tests
touch app/__init__.py
```
- **别用系统 `python3`（3.9.6）**，现代依赖会炸
- 生成 `pyproject.toml` + `uv.lock`，两者都提交

**2. 配置层（15 分钟）→ `app/config.py`**
- 定义 `class Settings(BaseSettings)`：`deepseek_api_key: str`、`deepseek_base_url: str = "https://api.deepseek.com"`、`default_model: str = "deepseek-chat"`
- `model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")`
- 职责：**全项目唯一的配置入口**，以后任何地方要 key/模型都从这里拿，不许 `os.getenv`
- 同时写 `.env.example`（只有键名和默认值）与本机 `.env`（填真 key，不进 git）

**3. 命令行入口（5 分钟）→ `cli.py`**
- `python cli.py ping` 打印三行：`model=` / `base_url=` / `key=set|missing`
- 职责：**绝不打印 key 内容**；缺配置时输出一句人话并 `exit 1`，不要甩 traceback

**4. 第一条测试（5 分钟）→ `tests/test_config.py`**
- `test_missing_key_raises`：`monkeypatch.delenv` 清掉变量 + `monkeypatch.chdir(tmp_path)` 避开项目 `.env`，断言抛 `ValidationError` 且信息里含 `deepseek_api_key`

### 不许做什么
- 不许 `pip install` 进系统环境
- 不许把 key 写进代码、`.env.example`、`request.md`
- 不许提前建 `app/llm/`（那是 D1）
- 不许加"以后可能用到"的抽象层

### 验收（这些我会真跑）
```bash
python cli.py ping                                       # 三行，key=set
mv .env .env.bak && python cli.py ping; echo "exit=$?"   # 人话 + exit=1
mv .env.bak .env
pytest -q                                                # 1 passed
```

- [ ] ping 输出里找得到 `set`，找不到 key 的任何字符
- [ ] 缺 key 是提示不是 traceback
- [ ] `git status` 里看不到 `.env`

---

### Day 0 完成记录 · 2026-12-06

今日实现工程脚手架与统一配置入口。

- 定义 `Settings(BaseSettings)`：从 `.env` 读取 `deepseek_api_key` / `deepseek_base_url` / `default_model`，缺 key 抛 `ValidationError`。
- 新增 `cli.py: ping()`：打印 `model` / `base_url` / `key=set|missing`，缺配置输出人话并 `exit 1`，不抛 traceback。
- 新增 `tests/test_config.py: test_missing_key_raises`：清环境变量 + chdir 临时目录，断言缺 key 抛错。
- 修改 `pyproject.toml`：加 `[tool.pytest.ini_options] pythonpath = ["."]`，让 `pytest -q` 直接跑也能 import `app`。

**验证**
- `cli.py ping` → `model=deepseek-chat` / `base_url=https://api.deepseek.com` / `key=set`，exit 0
- 改名 `.env` → 人话 + `exit=1`
- `pytest -q` → 1 passed；变异验证（给字段加默认值后测试失败）证明非假绿
- `git check-ignore .env` 命中

**提交**：`b74dcf4 feat(config): 脚手架与统一配置入口`

---

## 五、D1 · 模型 API 的本质（**等你发笔记后我填具体任务**）

预习范围（不提前写死，按你笔记的深浅调整）：
- `app/llm/client.py` 统一调用入口 + usage/latency 记录
- `exp/01_usage.py` 参数实验（temperature / top_p / max_tokens → 输出变化表）
- `app/llm/errors.py` 错误分类表（401 / 429 / 5xx / 超时 → 重试 / 降级 / 放弃）

---

## 六、提交流程

细则见 `../Knowledge/05-代码项目与提交.md`。要点：批改通过才提交；`pytest -q` 全绿；暂存区无 `.env` / `sk-`；Conventional Commits + 中文；push 后读回验证。提交由 Agent 执行。

> ⚠️ 待确认：远程仓库地址。本机 `gh` 未安装，提交需要先确定用 HTTPS + PAT 还是 SSH key。

---

## 七、当前进度

- **仓库**：`Coding/` 已 `git init -b main`，`origin` → AgentLearing.git（空仓库，首推建 main）
- **已完成**：Day 0 脚手架（`b74dcf4`）
- **进行中**：D1 待笔记
- **已提交**：1 次

### 已完成模块（归档后追加）
| 模块 | 完成日 | 归档文件 |
|---|---|---|
| — | — | — |

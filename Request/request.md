# Coding · 任务台（框架）

> 训练营伴随项目：**每天在前一天代码的基础上增量修改，最终长成一个完整可运行的 Agent。**
> 规则全文见 `../../AGENTS.md`，代码规范见 `../../Knowledge/05-代码项目与提交.md`。
>
> **文件分工**
> - 本文件（`Request/request.md`）：整体框架——蓝图 · 目录 · 模板 · 提交流程 · 当前进度
> - `Request/req_CH<章>.md`：每章的代码要求（每日任务 + 完成记录），如 `req_CH1.md`
> - 模块验收通过后，该章任务整段移到 `Coding/log/M<n>-*.md`，§五表格记一行
> - 本文件由 Agent 维护：Agent 写「今日任务」→ 你写代码 → 我批改 → 通过后由 Agent 追加「完成记录」并提交 GitHub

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
├── Request/                # 任务台
│   ├── request.md          # 本文件：整体框架
│   └── req_CH1.md          # 第一章的代码要求（每日任务 + 完成记录）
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

细则见 `../../Knowledge/05-代码项目与提交.md`。要点：批改通过才提交；**在当天目录** `../.venv/bin/python -m pytest -q` 全绿（当天全量测试）；暂存区无 `.env` / `sk-`；Conventional Commits + 中文（scope 用当天目录名）；push 后读回验证。提交由 Agent 执行。

---

## 五、当前进度

- **仓库**：远程已清空（空提交 `7c60844`）；按新规则从 `CH1-D01` 重新开始
- **已完成**：无（D0–D6 旧代码已删除；历史保存在本地 tag `backup/pre-reset`）
- **已完成**：CH1-D01（`acae2fd`，25 passed）
- **已完成**：CH1-D01、CH1-D02（`1446f7a`，52 passed）
- **已完成**：CH1-D01、CH1-D02、CH1-D03（`fd3b95c`，78 passed）
- **已完成**：CH1-D01 ~ CH1-D04（`d811be2`，105 passed）
- **已完成**：CH1-D01 ~ CH1-D05（113 passed）
- **已完成**：CH1-D01 ~ CH1-D06（131 passed）
- **已完成**：CH1-D01 ~ CH1-D06（131 passed）
- **进行中**：CH1-D07（阶段一收尾作业已布置；基线已预建；pyyaml 已装）
- **已提交**：6（清空 + 骨架 + D01 任务 + Request 拆分 + D01 代码 + 记录）

### 章节任务文件
| 章 | 文件 | 状态 |
|---|---|---|
| CH1 | `Request/req_CH1.md` | D01~D06 ✅（131 passed）· D07 阶段一收尾布置 |

### 已完成模块（归档后追加）
| 模块 | 完成日 | 归档文件 |
|---|---|---|
| — | — | — |

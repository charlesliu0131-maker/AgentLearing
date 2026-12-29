"""模型配置注册表 + Provider 组装（D06 任务 1，对应讲义 P5 + 视频补充「主备平台名」）。

核心纪律（P4/P5、req「不许做」）：

- 注册表只存**平台名**（``fast-model`` / ``backup-model``）与**环境变量名**，
  不写真实模型名 / Base URL / Key——部署时改环境变量即可换模型、换供应商，程序不动；
- 密钥只从环境 / 共享 ``Coding/.env`` 读取，``.env`` 已在 ``.gitignore``；
- 每个模型按 :attr:`ModelConfig.supports_json_schema` 单独记录结构化能力
  （D01 实测：同一 ``response_format`` 关键字在不同厂商可能 400 / 静默剥离 /
  收下但不执行，「能传 ≠ 会执行」，所以能力是模型属性而非全局常量）；
- :class:`EnvProvider` 是唯一把 :class:`~app.config.Settings` /
  :class:`~app.llm.client.LLMClient` /
  :class:`~app.llm.adapter.DeepSeekStreamAdapter` 组装起来的地方；
  SDK / httpx 对象不离开 Provider，对外只返回 :class:`ProviderResult`
  （文本 + token 账 + finish_reason + 实际模型名）。

环境变量加载：导入本模块时把共享 ``Coding/.env`` 与（若存在）``CH1-D06/.env``
用 stdlib 极简解析注入 ``os.environ``（``setdefault``，真实环境变量优先），
支持 ``${VAR}`` 引用先加载文件里的值。**不新增第三方依赖**（不依赖 python-dotenv）。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config import ENV_FILE, Settings
from app.llm.adapter import DeepSeekStreamAdapter, ModelStreamEvent
from app.llm.client import LLMClient, ChatResult

#: CH1-D06 目录（models.py 位于 CH1-D06/app/llm/，parents[2] 即当天目录）。
DAY_DIR = Path(__file__).resolve().parents[2]

#: 匹配 ${VAR} 形式的环境变量引用。
_VAR_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_refs(value: str) -> str:
    """把 ``${VAR}`` 展开为当前 ``os.environ`` 中的值；未定义则展开为空串。"""

    def _sub(match: re.Match[str]) -> str:
        return os.environ.get(match.group(1), "")

    return _VAR_REF.sub(_sub, value)


def _load_dotenv_file(path: Path) -> None:
    """极简 ``.env`` 解析：忽略空行 / 注释 / ``export`` 前缀；不覆盖已有环境变量。

    同时以原始键与大写键各注入一次（``deepseek_api_key`` 与
    ``DEEPSEEK_API_KEY`` 都可查），并对值做 ``${VAR}`` 展开。
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        value = _expand_refs(value)
        # 真实进程环境优先；文件只做兜底注入。
        os.environ.setdefault(key, value)
        os.environ.setdefault(key.upper(), value)


def _bootstrap_env() -> None:
    """按顺序加载共享 .env（含真实 key）与当天 .env（主备模型映射）。"""
    _load_dotenv_file(ENV_FILE)
    day_env = DAY_DIR / ".env"
    if day_env.resolve() != ENV_FILE.resolve():
        _load_dotenv_file(day_env)


# 导入即完成环境引导，保证随后 get_provider 能读到主备变量。
_bootstrap_env()


@dataclass(frozen=True)
class ModelConfig:
    """一个平台模型的「配置指针」：只存环境变量**名**，不存敏感 / 易变的真实值。"""

    name: str                        # 平台名：fast-model / backup-model（上层只认它）
    model_env: str                   # 真实模型名读哪个环境变量
    base_url_env: str                # 供应商 Base URL 的环境变量名
    api_key_env: str                 # Key 的环境变量名（Key 不出现在代码 / 配置值里）
    supports_json_schema: bool       # 结构化输出能力按模型记（D01 实测教训）


#: 平台名 → 配置指针。主备两条；部署时在 .env / 进程环境里给不同的值即可换供应商。
_MODEL_REGISTRY: dict[str, ModelConfig] = {
    "fast-model": ModelConfig(
        name="fast-model",
        model_env="FAST_MODEL_NAME",
        base_url_env="FAST_BASE_URL",
        api_key_env="FAST_API_KEY",
        supports_json_schema=True,
    ),
    "backup-model": ModelConfig(
        name="backup-model",
        model_env="BACKUP_MODEL_NAME",
        base_url_env="BACKUP_BASE_URL",
        api_key_env="BACKUP_API_KEY",
        supports_json_schema=False,
    ),
}


def get_model(name: str) -> ModelConfig:
    """按平台名取配置；未知名称抛 ``KeyError``（由 Gateway 翻译成 ``unknown_model``）。"""
    try:
        return _MODEL_REGISTRY[name]
    except KeyError:
        raise KeyError(
            f"未知平台模型 {name!r}；已注册：{sorted(_MODEL_REGISTRY)}"
        ) from None


def available_models() -> list[str]:
    """返回全部已注册平台名（排序），供错误提示 / 自检使用。"""
    return sorted(_MODEL_REGISTRY)


def _resolve_settings(cfg: ModelConfig) -> Settings:
    """把配置指针解析成可用的 :class:`Settings`。

    优先读主备专属环境变量；任一缺失时回退到共享 :class:`Settings`
    （``Coding/.env`` 的 DEEPSEEK_* 配置，D01 起的既有契约），保证在只有一个
    DeepSeek 账号的本机环境里主备也都能真实跑通（备模型可指向同一供应商的另一
    模型别名；生产部署则用 BACKUP_* 指向真正的备用供应商）。
    """
    api_key = os.getenv(cfg.api_key_env, "")
    base_url = os.getenv(cfg.base_url_env, "")
    model_name = os.getenv(cfg.model_env, "")

    shared = Settings()
    return Settings(
        deepseek_api_key=api_key or shared.deepseek_api_key,
        deepseek_base_url=base_url or shared.deepseek_base_url,
        default_model=model_name or shared.default_model,
        timeout_s=shared.timeout_s,
    )


@dataclass(frozen=True)
class ProviderResult:
    """Provider 出口的平台中立结果（P6：SDK 对象不离开 Provider）。"""

    text: str
    prompt_tokens: int
    completion_tokens: int
    finish_reason: str
    model: str


class EnvProvider:
    """按 :class:`ModelConfig` 从环境组装的同步 / 流式 Provider。

    内部复用 D01 的 :class:`LLMClient`（同步）与 D02 的
    :class:`DeepSeekStreamAdapter`（异步 SSE），不重写 HTTP / 成帧逻辑。

    :param cfg: 平台模型配置指针
    :param transport: 仅限测试，注入 ``httpx.MockTransport`` 给同步 client
    :param async_transport: 仅限测试，注入 ``httpx.MockTransport`` 给流式 adapter
    """

    def __init__(
        self,
        cfg: ModelConfig,
        *,
        transport: Any | None = None,
        async_transport: Any | None = None,
    ) -> None:
        self.cfg = cfg
        self.settings = _resolve_settings(cfg)
        # 平台名（上层协议看到的名字）与底层真实模型名分开留痕。
        self.upstream_model = self.settings.default_model
        self._client = LLMClient(self.settings, transport=transport)
        self._async_transport = async_transport

    def complete(
        self,
        messages: list[dict],
        *,
        max_tokens: int = 512,
        json_schema: dict | None = None,
    ) -> ProviderResult:
        """一次非流式调用；返回文本 + token 账，异常形态与 D01 client 一致。"""
        extra_body: dict[str, Any] = {"thinking": {"type": "disabled"}}
        if json_schema is not None and self.cfg.supports_json_schema:
            # 原生层只是第一道；Gateway 还会做本地 Pydantic 二次校验（不变量 1）。
            extra_body["response_format"] = {
                "type": "json_schema",
                "json_schema": json_schema,
            }
        result: ChatResult = self._client.chat(
            messages,
            max_tokens=max_tokens,
            extra_body=extra_body,
        )
        return ProviderResult(
            text=result.text,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            finish_reason=result.finish_reason,
            model=result.model,
        )

    async def stream(
        self,
        messages: list[dict],
        *,
        max_tokens: int = 512,
    ):
        """流式调用：逐块 yield D02 的 :class:`ModelStreamEvent`（平台中立事件）。

        按供应商能力显式带 ``stream_options.include_usage=True``，让 usage 挂在
        finish 同帧 / 末帧返回（D02 exp/03 实测；视频 [15:00–20:00] 的 usage 陷阱）。
        """
        adapter = DeepSeekStreamAdapter(
            self.settings,
            transport=self._async_transport,
        )
        extra_body = {
            "thinking": {"type": "disabled"},
            "stream_options": {"include_usage": True},
        }
        async for event in adapter.stream(
            messages,
            max_tokens=max_tokens,
            extra_body=extra_body,
        ):
            yield event


def get_provider(cfg: ModelConfig) -> EnvProvider:
    """``get_model`` 之后的组装入口：从环境变量构造可调用 Provider。"""
    return EnvProvider(cfg)

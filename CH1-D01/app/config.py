"""集中配置（D01 任务 1）：唯一秘钥从共享的 ``Coding/.env`` 读取。

路径不依赖运行时 cwd：本文件位于 ``Coding/CH1-D01/app/config.py``，
``Path(__file__).resolve().parents[2]`` 正好是 ``Coding/``，因此 .env 固定解析为
``Coding/.env``。各天共享这一份秘钥，不复制进当天目录。
"""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# parents[0] = .../CH1-D01/app，parents[1] = .../CH1-D01，parents[2] = .../Coding
ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


class Settings(BaseSettings):
    """运行配置。

    缺 ``deepseek_api_key`` 时在**实例化阶段**直接抛 ValidationError（fail-fast），
    而不是把问题拖到第一次 API 调用才以 401 暴露。
    """

    deepseek_api_key: str
    deepseek_base_url: str = "https://api.deepseek.com"
    default_model: str = "deepseek-flash"
    timeout_s: float = 30.0

    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    def redacted(self) -> dict:
        """供打印 / 日志使用：key 永远显示为 ``***``，其余字段原样返回。"""
        data = self.model_dump()
        if data.get("deepseek_api_key"):
            data["deepseek_api_key"] = "***"
        return data

    def __repr__(self) -> str:
        # 防止直接 print(settings) / f"{settings}" 时把真实 key 带出来。
        return (
            "Settings("
            "deepseek_api_key='***', "
            f"deepseek_base_url={self.deepseek_base_url!r}, "
            f"default_model={self.default_model!r}, "
            f"timeout_s={self.timeout_s!r})"
        )

    def __str__(self) -> str:
        # Pydantic v2 的 BaseModel 自带 __str__（会列出明文 key），必须一并覆盖，
        # 否则 str(settings) / print(settings) 仍绕过 __repr__ 泄露秘钥。
        return self.__repr__()

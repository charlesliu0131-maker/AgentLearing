"""Prompt 工程化包（D05）：模板 + 版本注册表 + 内置模板。

导入本包即触发内置模板（如 ``code_review``）的注册；外部只需
``from app.prompts import get`` 即可按名称 + 版本取模板。
"""

from app.prompts.template import MissingVariableError, PromptTemplate
from app.prompts.library import get, register, versions

# 导入即注册：放在最后避免循环导入（code_review 只依赖 template / library）。
from app.prompts import code_review as _code_review  # noqa: F401

__all__ = [
    "PromptTemplate",
    "MissingVariableError",
    "register",
    "get",
    "versions",
]

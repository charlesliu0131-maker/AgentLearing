"""Prompt 最小工程接口（D05 任务 1，对应讲义 P12 五件事）。

``PromptTemplate`` 把一次性提示词固化成可复用组件，工程师要设计的五件事：
① 模板名称和当前版本 ② 必填变量及其含义 ③ 变量长度与内容边界 ④ 固定规则
与数据区域 ⑤ 缺失变量时的失败方式。

两段渲染契约（P1/P5/P13/P14）：

- ``system`` 段**原样**进入消息，**绝不做变量替换**——既是 prompt cache
  命中的前提（system 不变），也是注入防线（规则区不被外部数据污染）。
- ``user_template`` 中的 ``{var}`` 用 ``string.Formatter.parse`` 提取；
  每个变量值整体包进 ``<data>\\n...\\n</data>`` 显式数据区，与固定规则物理
  分离。缺失变量**一次列全**（按首次出现顺序），而不是只报第一个。

不引 Jinja2 / LangChain / yaml（``string.Formatter`` 足够）。
"""

from __future__ import annotations

import string
from dataclasses import dataclass


class MissingVariableError(Exception):
    """渲染时缺少必填变量；``missing`` 一次列全（按模板中首次出现顺序）。"""

    def __init__(self, missing: list[str]) -> None:
        self.missing: list[str] = list(missing)
        super().__init__(
            "渲染 Prompt 缺少必填变量：" + ", ".join(self.missing)
        )


@dataclass(frozen=True)
class PromptTemplate:
    """一份可复用、可检查、可演进的行为契约。"""

    name: str          # 如 "code_review"
    version: str       # 如 "1.0.0"（semver，版本治理见 library.py）
    system: str        # 固定规则区：原样进消息，不做任何变量替换
    user_template: str  # 允许 {var}；渲染时变量值包进 <data> 数据区
    variables: tuple[str, ...]  # 必填变量（应为 user_template 中出现的全部 {var}）

    def _referenced_variables(self) -> list[str]:
        """按首次出现顺序返回 user_template 中引用的变量名（去重）。"""
        formatter = string.Formatter()
        seen: list[str] = []
        seen_set: set[str] = set()
        for _literal, field_name, _spec, _conv in formatter.parse(self.user_template):
            if not field_name:
                continue
            # 去掉属性 / 索引部分（如 "user.name"、"items[0]" → "user" / "items"）。
            name = field_name.split(".")[0].split("[")[0]
            if name and name not in seen_set:
                seen_set.add(name)
                seen.append(name)
        return seen

    def render(self, variables: dict) -> list[dict]:
        """渲染为两条消息：``[system, user]``。

        - system 段原样返回，不做替换；
        - user 段按模板拼接，每个 ``{var}`` 的值被包进 ``<data>`` 区；
        - 变量值含 ``{`` / ``}`` 也按字面插入（不二次解析），不会污染 system。
        """
        referenced = self._referenced_variables()
        missing = [v for v in referenced if v not in variables]
        if missing:
            raise MissingVariableError(missing)

        formatter = string.Formatter()
        parts: list[str] = []
        for literal_text, field_name, _spec, _conv in formatter.parse(self.user_template):
            parts.append(literal_text)
            if field_name:
                name = field_name.split(".")[0].split("[")[0]
                # 值字面插入，绝不再经 str.format 解析——值内含花括号也安全。
                parts.append(f"<data>\n{variables[name]}\n</data>")
        user_content = "".join(parts)

        return [
            {"role": "system", "content": self.system},
            {"role": "user", "content": user_content},
        ]

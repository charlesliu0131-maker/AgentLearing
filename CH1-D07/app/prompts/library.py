"""Prompt 版本注册表（D05 任务 2，对应讲义 P15/P16）。

- 同名多版本共存（``register`` 可重复登记不同 version）；
- ``get`` **必须显式传 version**（fail-closed，不传 → TypeError；Q4 教训：
  默认取最新 = 把行为变更悄悄塞给调用方，归因错在库）；
- 未知名称 / 未知版本的报错信息里列出可选值，便于排查；
- 版本号不引 semver 解析库：``versions()`` 按 ``major.minor.patch`` 数值元组
  排序（stdlib 足够，单数字段内排序正确；限制：预发布后缀如 ``1.0.0-rc1``
  不做语义优先级解析，当前模板版本均为纯数字三级号，够用）。
"""

from __future__ import annotations

from app.prompts.template import PromptTemplate

# name -> {version -> PromptTemplate}
_REGISTRY: dict[str, dict[str, PromptTemplate]] = {}


def _semver_key(version: str) -> tuple[int, ...]:
    """把 ``"1.2.3"`` 转成可比较的数值元组；非数字段退化为 0。"""
    parts: list[int] = []
    for piece in version.split("."):
        try:
            parts.append(int(piece))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def register(t: PromptTemplate) -> None:
    """登记一个模板；同名不同版本共存，同版本重复登记覆盖。"""
    _REGISTRY.setdefault(t.name, {})[t.version] = t


def get(name: str, version: str) -> PromptTemplate:
    """按名称 + **显式**版本取模板；未知名称 / 版本抛 ``KeyError``（含可选值）。

    ``version`` 是必填位置参数：调用 ``get("code_review")`` 会直接
    ``TypeError``——这是刻意的 fail-closed 设计，不提供「默认取最新」。
    """
    versions_map = _REGISTRY.get(name)
    if versions_map is None:
        available = sorted(_REGISTRY)
        raise KeyError(f"未知 Prompt 名称 {name!r}；可选名称：{available}")
    if version not in versions_map:
        avail = sorted(versions_map, key=_semver_key)
        raise KeyError(f"未知版本 {name}@{version}；{name} 的可用版本：{avail}")
    return versions_map[version]


def versions(name: str) -> list[str]:
    """返回某名称的全部已登记版本（按 semver 升序）；未知名称返回空列表。"""
    versions_map = _REGISTRY.get(name)
    if versions_map is None:
        return []
    return sorted(versions_map, key=_semver_key)

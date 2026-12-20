"""失败分类与退避（D01 任务 3）：先分类，再决定。

``client`` 只负责发请求并抛出带状态码的异常；分类逻辑集中在本模块，后续 D06 的
重试 / 降级会消费这里的 :class:`Decision`。D01 只做分类，**不在 client 里重试或
sleep**——退避公式在这里以纯函数形式给出，供之后的执行层调用。
"""

import random
from enum import StrEnum

import httpx

from app.llm.client import LLMHTTPError, ResponseParseError


class Decision(StrEnum):
    """异常处置决策（平台语义，与具体状态码解耦）。"""

    RETRY = "retry"        # 瞬时故障：同请求重试有意义（429 / 5xx / 超时 / 连接失败）
    FALLBACK = "fallback"  # 本模型 / 本响应路线走不通：换模型或换路线（如响应结构异常）
    GIVE_UP = "give_up"    # 确定性错误：重试无意义（401 / 402 / 403 / 400 / 404 / 422）


# 讲义 P19：状态码分档——可重试的瞬时状态码
_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
# 该立即放弃的确定性状态码（鉴权 / 计费 / 请求体 / 路由 / 语义校验）
_GIVE_UP_STATUS = frozenset({400, 401, 402, 403, 404, 422})


def classify(exc: Exception) -> tuple[Decision, str]:
    """把任意异常归类为 ``(Decision, 人类可读原因)``。

    分类器自身对未知异常兜底为 :attr:`Decision.GIVE_UP`，不向外抛，避免错误处理
    路径再抛异常导致真实根因被吞。
    """
    # 1) 本项目自己封装的 HTTP 状态错误（client 非 2xx 时抛出）
    if isinstance(exc, LLMHTTPError):
        status = exc.status_code
        if status in _RETRY_STATUS:
            return Decision.RETRY, f"HTTP {status} 属瞬时状态码，同模型重试可能成功"
        if status in _GIVE_UP_STATUS:
            return Decision.GIVE_UP, f"HTTP {status} 属确定性客户端 / 鉴权错误，重试无意义"
        if 500 <= status < 600:
            return Decision.RETRY, f"HTTP {status} 为未列举的 5xx，按可重试处理"
        return Decision.GIVE_UP, f"HTTP {status} 不在可重试清单内，默认放弃"

    # 2) HTTP 成功但响应体不是预期的 Chat Completions 结构
    if isinstance(exc, ResponseParseError):
        return Decision.FALLBACK, f"响应结构异常，建议换路线 / 换模型：{exc}"

    # 3) 网络层：读 / 写 / 连接超时，或根本连不上（httpx 原生异常，client 不吞）
    if isinstance(exc, httpx.TimeoutException):
        return Decision.RETRY, f"请求超时（{type(exc).__name__}），可重试"
    if isinstance(exc, httpx.ConnectError):
        return Decision.RETRY, f"连接失败（{type(exc).__name__}），可重试"

    # 4) 其余未分类异常：不盲目重试，交由上层记录并放弃
    return Decision.GIVE_UP, f"未分类异常 {type(exc).__name__}: {exc}"


def backoff_seconds(attempt: int) -> float:
    """指数退避 + 抖动：``min(8, 0.5 * 2**attempt) + U(0, 0.2)``。

    各 ``attempt`` 的取值区间（含随机抖动，右端点开区间）：

    - attempt=0：基值 0.5，结果 ∈ [0.5, 0.7)
    - attempt=1：基值 1.0，结果 ∈ [1.0, 1.2)
    - attempt=2：基值 2.0，结果 ∈ [2.0, 2.2)
    - attempt=3：基值 4.0，结果 ∈ [4.0, 4.2)
    - attempt>=4：基值触顶 8.0（``0.5 * 2**4 == 8``），结果 ∈ [8.0, 8.2)
    """
    return min(8.0, 0.5 * (2 ** attempt)) + random.uniform(0.0, 0.2)

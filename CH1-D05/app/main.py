"""CH1-D03 应用入口：组装 FastAPI app 并挂载 Gateway 路由。

本地真跑（在 ``CH1-D03/`` 目录下）::

    ../.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000

或直接 ``../.venv/bin/python app/main.py``（下面的 ``__main__`` 已指定同参数）。
"""

from __future__ import annotations

import uvicorn
from fastapi import FastAPI

from app.gateway.routes import router

app = FastAPI(
    title="CH1-D03 · FastAPI 流式与 Run Store",
    version="1.0.0",
)
app.include_router(router)


@app.get("/health")
async def health() -> dict[str, bool]:
    """存活探针；exp/04 内嵌 uvicorn 时也用它确认服务已就绪。"""
    return {"ok": True}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="info")

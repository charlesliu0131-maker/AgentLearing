"""FastAPI 入口：挂载网关路由。"""

from fastapi import FastAPI

from app.gateway.routes import router

app = FastAPI(title="agent-learning")
app.include_router(router)


@app.get("/v1/ping")
async def ping() -> dict:
    return {"ok": True}

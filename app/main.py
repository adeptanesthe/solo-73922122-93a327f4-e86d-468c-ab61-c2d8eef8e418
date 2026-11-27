"""FastAPI 入口：空池顺序回放单池合成流水。"""

from __future__ import annotations

from fastapi import FastAPI

from .engine import PoolReplayEngine
from .models import HealthResponse, ReplayRequest

app = FastAPI(
    title="集中流动性仓位手续费回放服务",
    version="1.0.0",
    description=(
        "从空池按序回放单池事件（开仓 / 增减整数流动性 / 转让 / 领取 / "
        "按价格档拆好的单币手续费），手续费按各在档仓位流动性比例精确分摊。"
    ),
)


@app.get("/health", response_model=HealthResponse, tags=["meta"])
def health() -> HealthResponse:
    return HealthResponse(status="ok")


@app.post("/api/v1/replay", tags=["pool"])
def replay(request: ReplayRequest) -> dict:
    """对整段流水做一次性回放，返回逐条事件结果与期末仓位。"""
    return PoolReplayEngine(request.events).replay()

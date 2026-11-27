"""FastAPI 入口：空池顺序回放单池合成流水 + 换叉后凭证撤回/补发对账。"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException

from .engine import PoolReplayEngine
from .models import HealthResponse, ReorgReconcileRequest, ReplayRequest
from .reorg import ReorgInputError, reconcile

app = FastAPI(
    title="集中流动性仓位手续费回放服务",
    version="1.1.0",
    description=(
        "从空池按序回放单池事件（开仓 / 增减整数流动性 / 转让 / 领取 / "
        "按价格档拆好的单币手续费），手续费按各在档仓位流动性比例精确分摊；"
        "并提供换叉对账接口，按候选分支输出领取凭证的撤回与补发清单。"
    ),
)


@app.get("/health", response_model=HealthResponse, tags=["meta"])
def health() -> HealthResponse:
    return HealthResponse(status="ok")


@app.post("/api/v1/replay", tags=["pool"])
def replay(request: ReplayRequest) -> dict:
    """对整段流水做一次性回放，返回逐条事件结果与期末仓位。"""
    return PoolReplayEngine(request.events).replay()


@app.post("/api/v1/reorg/reconcile", tags=["reorg"])
def reorg_reconcile(request: ReorgReconcileRequest) -> dict:
    """换叉对账：共同前缀只回放一次，各分支从分叉点独立续放。

    按 ``(tx_hash, log_index)`` 将各候选分支与旧分支的领取凭证配对，
    输出逐候选分支的撤回（revocations）与补发（reissues）明细；
    被拒或实付为零的领取不出凭证，仅换所在区块的凭证照旧。
    """
    try:
        return reconcile(request)
    except ReorgInputError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": exc.code, "message": exc.message},
        ) from exc

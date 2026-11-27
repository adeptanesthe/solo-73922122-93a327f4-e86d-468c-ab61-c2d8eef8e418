"""API 请求模型（仅做宽松校验，完整语义校验在引擎内完成并逐条返回）。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ReplayRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    events: list[dict[str, Any]] = Field(
        ..., description="按时间顺序排列的单池事件流"
    )


class HealthResponse(BaseModel):
    status: str

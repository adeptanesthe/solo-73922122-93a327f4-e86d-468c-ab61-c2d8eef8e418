"""API 请求模型（仅做宽松校验，完整语义校验在引擎内完成并逐条返回）。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ReplayRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    events: list[dict[str, Any]] = Field(
        ..., description="按时间顺序排列的单池事件流"
    )


class Block(BaseModel):
    model_config = ConfigDict(extra="ignore")

    hash: str = Field(..., min_length=1, description="区块哈希")
    events: list[dict[str, Any]] = Field(
        default_factory=list, description="块内按原格式排列的事件"
    )


class CandidateBranch(BaseModel):
    model_config = ConfigDict(extra="ignore")

    branch_id: str | None = Field(
        default=None, description="候选分支标识，缺省按 candidate-{序号} 命名"
    )
    blocks: list[Block] = Field(
        default_factory=list, description="分叉点之后按顺序排列的区块"
    )


class ReorgReconcileRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    common_prefix: list[Block] = Field(
        default_factory=list,
        description="从空池开始的共同前缀区块（只回放一次）",
    )
    old_branch: list[Block] = Field(
        default_factory=list, description="旧分支区块（分叉点之后）"
    )
    candidate_branches: list[CandidateBranch] = Field(
        ..., max_length=3, description="至多三条候选分支"
    )


class HealthResponse(BaseModel):
    status: str

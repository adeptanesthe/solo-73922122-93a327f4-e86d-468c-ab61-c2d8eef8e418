"""换叉对账协调器：共同前缀 + 旧分支 + 至多三条候选分支的凭证撤回/补发配对。

流程
====
1. 用所有段的全部事件构造一台引擎（坐标压缩覆盖所有分支可能引入的新价格档），
   从空池回放共同前缀，且只回放这一次。
2. 在分叉点 ``clone()`` 出旧分支引擎与每条候选分支引擎，各自独立续放，
   仓位与精确手续费余额（Fraction）从分叉点完整接续，互不影响。
3. 逐段收集领取凭证：仅 ``accepted`` 且实付大于零的领取出凭证；
   被拒或实付为零的领取记入 ``claims_without_voucher``，不出凭证。
4. 按 ``(tx_hash, log_index)`` 把每条候选分支的凭证与旧分支配对：
   * 收款人 / 币种 / 实付额任一不同 → 撤旧补新；
   * 仅旧分支有 → 单独撤回；仅候选分支有 → 单独补发；
   * 三者一致（哪怕所在区块变了）→ 照旧，只计入 ``unchanged``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .engine import TOKEN_NAMES, PoolReplayEngine
from .models import Block, ReorgReconcileRequest

MAX_CANDIDATE_BRANCHES = 3


class ReorgInputError(Exception):
    """请求数据级错误（结构校验通过后才发现），code 随 400 响应返回。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------- #
# 凭证与分段结果
# --------------------------------------------------------------------------- #
@dataclass
class Voucher:
    """一张领取凭证：领取事件被接受且实付大于零时生成。"""

    tx_hash: str
    log_index: int
    recipient: str
    token: int
    amount: int
    block_hash: str

    @property
    def key(self) -> tuple[str, int]:
        """凭证配对键：交易哈希 + 交易内日志序号。"""
        return (self.tx_hash, self.log_index)

    def view(self) -> dict[str, Any]:
        return {
            "voucher_id": f"{self.tx_hash}#{self.log_index}",
            "tx_hash": self.tx_hash,
            "log_index": self.log_index,
            "recipient": self.recipient,
            "currency": TOKEN_NAMES[self.token],
            "amount": self.amount,
            "block_hash": self.block_hash,
        }


@dataclass
class SegmentResult:
    """一段区块（共同前缀 / 旧分支 / 单条候选分支）的回放产出。"""

    block_count: int = 0
    event_count: int = 0
    accepted_count: int = 0
    rejected_count: int = 0
    vouchers: list[Voucher] = field(default_factory=list)
    claims_without_voucher: list[dict[str, Any]] = field(default_factory=list)

    def view(self) -> dict[str, Any]:
        return {
            "block_count": self.block_count,
            "event_count": self.event_count,
            "accepted_count": self.accepted_count,
            "rejected_count": self.rejected_count,
            "voucher_count": len(self.vouchers),
            "vouchers": [v.view() for v in self.vouchers],
            "claims_without_voucher": self.claims_without_voucher,
        }


# --------------------------------------------------------------------------- #
# 分段回放
# --------------------------------------------------------------------------- #
def _claim_reference(ev: dict[str, Any], where: str) -> tuple[str, int]:
    """从需要出凭证的领取事件中取配对键，缺失或非法即整单拒绝。"""
    tx_hash = ev.get("tx_hash")
    if not isinstance(tx_hash, str) or not tx_hash.strip():
        raise ReorgInputError(
            "INVALID_CLAIM_REFERENCE",
            f"{where}：出凭证的领取缺少非空字符串 tx_hash",
        )
    log_index = ev.get("log_index")
    if isinstance(log_index, bool) or not isinstance(log_index, int) or log_index < 0:
        raise ReorgInputError(
            "INVALID_CLAIM_REFERENCE",
            f"{where}：出凭证的领取缺少非负整数 log_index",
        )
    return tx_hash, log_index


def _optional_reference(ev: dict[str, Any]) -> dict[str, Any]:
    """不出凭证的领取尽量附上配对键，便于对账定位；非法则置空。"""
    tx_hash = ev.get("tx_hash")
    log_index = ev.get("log_index")
    return {
        "tx_hash": tx_hash if isinstance(tx_hash, str) else None,
        "log_index": (
            log_index
            if isinstance(log_index, int) and not isinstance(log_index, bool)
            else None
        ),
    }


def _replay_segment(
    engine: PoolReplayEngine, blocks: list[Block], segment_name: str
) -> SegmentResult:
    """在给定引擎上按序回放一段区块，收集凭证与未出凭证的领取。"""
    result = SegmentResult(block_count=len(blocks))
    seq = 0
    for block in blocks:
        for ev in block.events:
            outcome = engine.process_event(seq, ev)
            seq += 1
            result.event_count += 1
            if outcome["status"] == "accepted":
                result.accepted_count += 1
            else:
                result.rejected_count += 1

            if not (isinstance(ev, dict) and ev.get("type") == "claim"):
                continue
            where = f"{segment_name} 区块 {block.hash} 第 {seq} 条事件"
            if outcome["status"] == "rejected":
                result.claims_without_voucher.append(
                    {
                        "block_hash": block.hash,
                        "seq": outcome["seq"],
                        "reason": "rejected",
                        "error_code": outcome["error_code"],
                        **_optional_reference(ev),
                    }
                )
            elif outcome["amount_paid"] <= 0:
                result.claims_without_voucher.append(
                    {
                        "block_hash": block.hash,
                        "seq": outcome["seq"],
                        "reason": "zero_payout",
                        **_optional_reference(ev),
                    }
                )
            else:
                tx_hash, log_index = _claim_reference(ev, where)
                result.vouchers.append(
                    Voucher(
                        tx_hash=tx_hash,
                        log_index=log_index,
                        recipient=outcome["owner"],
                        token=outcome["token"],
                        amount=outcome["amount_paid"],
                        block_hash=block.hash,
                    )
                )
    return result


def _ensure_unique_keys(vouchers: list[Voucher], chain_name: str) -> None:
    """同一条链内 (tx_hash, log_index) 必须唯一。"""
    seen: set[tuple[str, int]] = set()
    for v in vouchers:
        if v.key in seen:
            raise ReorgInputError(
                "DUPLICATE_CLAIM_REFERENCE",
                f"{chain_name} 内凭证标识重复：tx_hash={v.tx_hash} "
                f"log_index={v.log_index}",
            )
        seen.add(v.key)


# --------------------------------------------------------------------------- #
# 配对
# --------------------------------------------------------------------------- #
def _same_business_fields(old: Voucher, new: Voucher) -> bool:
    """收款人、币种、实付额三者一致即视为同一笔付款（所在区块不限）。"""
    return (
        old.recipient == new.recipient
        and old.token == new.token
        and old.amount == new.amount
    )


def _compare(
    old_vouchers: list[Voucher], candidate_vouchers: list[Voucher]
) -> dict[str, Any]:
    """把一条候选分支的凭证与旧分支配对，产出撤回/补发/照旧明细。"""
    old_by_key = {v.key: v for v in old_vouchers}
    cand_by_key = {v.key: v for v in candidate_vouchers}

    revocations: list[Voucher] = []       # 按旧分支凭证顺序
    reissue_keys: set[tuple[str, int]] = set()
    unchanged: list[tuple[Voucher, Voucher]] = []

    for old in old_vouchers:
        cand = cand_by_key.get(old.key)
        if cand is None:
            revocations.append(old)                # 仅旧分支有 → 单独撤回
        elif _same_business_fields(old, cand):
            unchanged.append((old, cand))          # 仅换所在区块 → 照旧
        else:
            revocations.append(old)                # 要素有变 → 撤旧
            reissue_keys.add(old.key)              # ……并补新

    # 补发按候选分支凭证顺序：要素有变的补新 + 仅候选分支有的单独补发
    reissues = [
        c for c in candidate_vouchers
        if c.key not in old_by_key or c.key in reissue_keys
    ]

    return {
        "revocation_count": len(revocations),
        "reissue_count": len(reissues),
        "unchanged_count": len(unchanged),
        "revocations": [v.view() for v in revocations],
        "reissues": [v.view() for v in reissues],
        "unchanged": [
            {
                "voucher_id": old.view()["voucher_id"],
                "tx_hash": old.tx_hash,
                "log_index": old.log_index,
                "recipient": old.recipient,
                "currency": TOKEN_NAMES[old.token],
                "amount": old.amount,
                "old_block_hash": old.block_hash,
                "new_block_hash": cand.block_hash,
            }
            for old, cand in unchanged
        ],
    }


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def reconcile(request: ReorgReconcileRequest) -> dict[str, Any]:
    """换叉对账入口：回放共同前缀与各分支，输出逐候选分支的撤回/补发清单。"""
    candidates = request.candidate_branches
    if len(candidates) > MAX_CANDIDATE_BRANCHES:
        raise ReorgInputError(
            "TOO_MANY_CANDIDATES",
            f"候选分支至多 {MAX_CANDIDATE_BRANCHES} 条，收到 {len(candidates)} 条",
        )

    # 坐标压缩须覆盖所有段的开仓边界，分支才能引入新价格档
    all_events: list[dict[str, Any]] = []
    for block in request.common_prefix:
        all_events.extend(block.events)
    for block in request.old_branch:
        all_events.extend(block.events)
    for branch in candidates:
        for block in branch.blocks:
            all_events.extend(block.events)

    # 共同前缀从空池只回放这一次
    prefix_engine = PoolReplayEngine(all_events)
    prefix_result = _replay_segment(prefix_engine, request.common_prefix, "共同前缀")

    # 旧分支：从分叉点 clone 独立续放
    old_result = _replay_segment(
        prefix_engine.clone(), request.old_branch, "旧分支"
    )
    _ensure_unique_keys(prefix_result.vouchers + old_result.vouchers, "旧链")

    candidate_views: list[dict[str, Any]] = []
    for index, branch in enumerate(candidates):
        branch_name = branch.branch_id or f"candidate-{index}"
        cand_result = _replay_segment(
            prefix_engine.clone(), branch.blocks, f"候选分支 {branch_name}"
        )
        _ensure_unique_keys(
            prefix_result.vouchers + cand_result.vouchers,
            f"候选链 {branch_name}",
        )
        comparison = _compare(old_result.vouchers, cand_result.vouchers)
        candidate_views.append(
            {
                "branch_index": index,
                "branch_id": branch_name,
                **cand_result.view(),
                **comparison,
            }
        )

    return {
        "common_prefix": prefix_result.view(),
        "old_branch": old_result.view(),
        "candidates": candidate_views,
    }

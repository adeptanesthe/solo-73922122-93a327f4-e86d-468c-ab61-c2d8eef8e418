"""换叉对账（/api/v1/reorg/reconcile）与引擎分叉能力自测。

运行：python -m pytest -q
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.engine import PoolReplayEngine
from app.main import app
from app.models import ReorgReconcileRequest
from app.reorg import reconcile

client = TestClient(app)

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "reorg_sample.json"


def run_reorg(payload: dict) -> dict:
    return reconcile(ReorgReconcileRequest.model_validate(payload))


def claim(position_id, owner, token, tx_hash, log_index=0):
    return {
        "type": "claim", "position_id": position_id, "owner": owner,
        "token": token, "tx_hash": tx_hash, "log_index": log_index,
    }


def open_pos(pid, owner, tl, tu, liq):
    return {
        "type": "open", "position_id": pid, "owner": owner,
        "tick_lower": tl, "tick_upper": tu, "liquidity": liq,
    }


def fee(tick, token, amount):
    return {"type": "fee", "tick": tick, "token": token, "amount": amount}


def block(hash_, events):
    return {"hash": hash_, "events": events}


# --------------------------------------------------------------------------- #
# 引擎 clone：分叉点状态完整接续且各分支互不影响
# --------------------------------------------------------------------------- #
def test_engine_clone_is_independent_and_carries_exact_state():
    prefix = [
        open_pos("A", "alice", 0, 10, 1),
        open_pos("B", "bob", 0, 10, 2),
        fee(5, 0, 10),
    ]
    branch_events = [
        fee(5, 0, 2),
        open_pos("C", "carol", 10, 20, 5),  # 分支引入的新价格档
        fee(15, 0, 25),
    ]
    # 与协调器一致：构造时传入全部相关事件，坐标压缩覆盖所有开仓边界
    engine = PoolReplayEngine(prefix + branch_events)
    for seq, ev in enumerate(prefix):
        engine.process_event(seq, ev)

    left = engine.clone()
    right = engine.clone()
    # 左分支继续入账并领取；右分支引入新价格档
    left.process_event(0, fee(5, 0, 2))
    r = left.process_event(1, claim("A", "alice", 0, "0xL", 0))
    assert r["amount_paid"] == 4  # floor(10/3 + 2/3)

    right.process_event(0, open_pos("C", "carol", 10, 20, 5))
    right.process_event(1, fee(15, 0, 25))
    r = right.process_event(2, claim("C", "carol", 0, "0xR", 0))
    assert r["amount_paid"] == 25

    # 原引擎不受分支影响：A 仍只有前缀的 10/3
    r = engine.process_event(0, claim("A", "alice", 0, "0xP", 0))
    assert r["amount_paid"] == 3
    # 左分支也不认识右分支的新仓位
    r = left.process_event(2, claim("C", "carol", 0, "0xL2", 0))
    assert r["status"] == "rejected"
    assert r["error_code"] == "POSITION_NOT_FOUND"


# --------------------------------------------------------------------------- #
# 完整示例文件：三条候选分支覆盖全部配对情形
# --------------------------------------------------------------------------- #
def test_example_file_end_to_end():
    payload = json.loads(EXAMPLE.read_text())
    result = run_reorg(payload)

    # 共同前缀只回放一次：3 个事件，无凭证
    assert result["common_prefix"]["event_count"] == 3
    assert result["common_prefix"]["voucher_count"] == 0

    # 旧分支：A 实付 4（10/3+2/3 取整），B 实付 8
    old_vouchers = {v["tx_hash"]: v for v in result["old_branch"]["vouchers"]}
    assert old_vouchers["0xT1"]["amount"] == 4
    assert old_vouchers["0xT1"]["recipient"] == "alice"
    assert old_vouchers["0xT1"]["currency"] == "token0"
    assert old_vouchers["0xT1"]["block_hash"] == "0xO2"
    assert old_vouchers["0xT2"]["amount"] == 8

    cand = {c["branch_id"]: c for c in result["candidates"]}

    # 候选 1：费用块未打包，同一笔领取实付 4→3、8→6，撤旧补新
    c1 = cand["cand-1-fee-block-dropped"]
    assert c1["revocation_count"] == 2
    assert c1["reissue_count"] == 2
    assert c1["unchanged_count"] == 0
    rev1 = {v["tx_hash"]: v for v in c1["revocations"]}
    rei1 = {v["tx_hash"]: v for v in c1["reissues"]}
    assert rev1["0xT1"]["amount"] == 4 and rei1["0xT1"]["amount"] == 3
    assert rev1["0xT2"]["amount"] == 8 and rei1["0xT2"]["amount"] == 6
    assert rei1["0xT1"]["block_hash"] == "0xC1"
    assert rei1["0xT1"]["voucher_id"] == "0xT1#0"

    # 候选 2：同一领取仅换区块 → 照旧；被拒 → 单独撤回；新领取 → 单独补发
    c2 = cand["cand-2-new-tick-range"]
    assert c2["unchanged_count"] == 1
    assert c2["unchanged"][0]["voucher_id"] == "0xT1#0"
    assert c2["unchanged"][0]["old_block_hash"] == "0xO2"
    assert c2["unchanged"][0]["new_block_hash"] == "0xD2"
    assert [v["tx_hash"] for v in c2["revocations"]] == ["0xT2"]
    assert c2["revocations"][0]["amount"] == 8
    assert [v["tx_hash"] for v in c2["reissues"]] == ["0xT3"]
    assert c2["reissues"][0]["recipient"] == "carol"
    assert c2["reissues"][0]["amount"] == 25
    # 被拒的领取不出凭证，但有留痕
    rejected = [c for c in c2["claims_without_voucher"] if c["reason"] == "rejected"]
    assert rejected[0]["tx_hash"] == "0xT2"
    assert rejected[0]["error_code"] == "NOT_HOLDER"

    # 候选 3：实付变化 4→3 撤补；0xT2 在新链零实付 → 旧凭证单独撤回
    c3 = cand["cand-3-zero-payout"]
    assert c3["revocation_count"] == 2
    assert c3["reissue_count"] == 1
    assert [v["tx_hash"] for v in c3["reissues"]] == ["0xT1"]
    assert c3["reissues"][0]["amount"] == 3
    zero = [c for c in c3["claims_without_voucher"] if c["reason"] == "zero_payout"]
    assert {z["tx_hash"] for z in zero} == {"0xT4", "0xT2"}
    assert c3["voucher_count"] == 1  # 零实付的两笔都没出凭证


# --------------------------------------------------------------------------- #
# 要素变化判定：收款人 / 币种变化同样触发撤旧补新
# --------------------------------------------------------------------------- #
def test_recipient_or_currency_change_triggers_revoke_and_reissue():
    payload = {
        "common_prefix": [
            block("0xP1", [open_pos("A", "alice", 0, 10, 1)]),
            block("0xP2", [fee(5, 0, 10), fee(5, 1, 7)]),
        ],
        "old_branch": [
            block("0xO1", [claim("A", "alice", 0, "0xT1")]),
        ],
        "candidate_branches": [
            {
                "branch_id": "cand",
                "blocks": [
                    # 同一 (tx,log)：先转给 carol 再领 → 收款人变
                    block("0xC1", [
                        {"type": "transfer", "position_id": "A",
                         "new_owner": "carol"},
                        claim("A", "carol", 0, "0xT1"),
                        claim("A", "carol", 1, "0xT9"),  # 仅候选有的新领取
                    ]),
                ],
            }
        ],
    }
    result = run_reorg(payload)
    cand = result["candidates"][0]
    assert cand["revocation_count"] == 1
    assert cand["revocations"][0]["recipient"] == "alice"
    assert cand["revocations"][0]["amount"] == 10
    assert cand["reissue_count"] == 2
    by_tx = {v["tx_hash"]: v for v in cand["reissues"]}
    assert by_tx["0xT1"]["recipient"] == "carol"
    assert by_tx["0xT1"]["amount"] == 10
    assert by_tx["0xT9"]["currency"] == "token1"
    assert by_tx["0xT9"]["amount"] == 7


# --------------------------------------------------------------------------- #
# 空共同前缀 / 空旧分支的边界
# --------------------------------------------------------------------------- #
def test_empty_prefix_and_empty_old_branch():
    payload = {
        "common_prefix": [],
        "old_branch": [],
        "candidate_branches": [
            {
                "blocks": [
                    block("0xC1", [
                        open_pos("A", "alice", 0, 10, 1),
                        fee(5, 0, 6),
                        claim("A", "alice", 0, "0xT1"),
                    ]),
                ],
            }
        ],
    }
    result = run_reorg(payload)
    cand = result["candidates"][0]
    assert result["common_prefix"]["event_count"] == 0
    assert result["old_branch"]["voucher_count"] == 0
    assert cand["revocation_count"] == 0
    assert cand["reissue_count"] == 1
    assert cand["reissues"][0]["amount"] == 6
    assert cand["branch_id"] == "candidate-0"  # 缺省命名


# --------------------------------------------------------------------------- #
# 数据级校验：同链凭证标识重复 → 400；出凭证的领取缺 tx_hash → 400
# --------------------------------------------------------------------------- #
def test_duplicate_claim_reference_rejected():
    payload = {
        "common_prefix": [block("0xP1", [open_pos("A", "alice", 0, 10, 1),
                                         fee(5, 0, 5)])],
        "old_branch": [block("0xO1", [claim("A", "alice", 0, "0xT1")])],
        "candidate_branches": [
            {"blocks": [block("0xC1", [claim("A", "alice", 0, "0xT1"),
                                       fee(5, 0, 5),  # 让第二笔也出凭证
                                       claim("A", "alice", 0, "0xT1")])]},
        ],
    }
    resp = client.post("/api/v1/reorg/reconcile", json=payload)
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "DUPLICATE_CLAIM_REFERENCE"


def test_missing_tx_hash_on_vouchered_claim_rejected():
    payload = {
        "common_prefix": [block("0xP1", [open_pos("A", "alice", 0, 10, 1),
                                         fee(5, 0, 5)])],
        "old_branch": [
            block("0xO1", [{"type": "claim", "position_id": "A",
                            "owner": "alice", "token": 0}]),
        ],
        "candidate_branches": [],
    }
    resp = client.post("/api/v1/reorg/reconcile", json=payload)
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "INVALID_CLAIM_REFERENCE"


# --------------------------------------------------------------------------- #
# API 层：候选分支条数限制、健康检查、原回放接口保持可用
# --------------------------------------------------------------------------- #
def test_more_than_three_candidates_rejected():
    payload = {
        "common_prefix": [],
        "old_branch": [],
        "candidate_branches": [{"blocks": []} for _ in range(4)],
    }
    resp = client.post("/api/v1/reorg/reconcile", json=payload)
    assert resp.status_code == 422


def test_reorg_endpoint_via_http_and_replay_still_works():
    payload = json.loads(EXAMPLE.read_text())
    resp = client.post("/api/v1/reorg/reconcile", json=payload)
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["candidates"]) == 3
    assert body["candidates"][0]["reissues"][0]["amount"] == 3

    # 原回放接口不受影响
    resp = client.post("/api/v1/replay", json={"events": [
        open_pos("A", "alice", 0, 10, 1), fee(5, 0, 4),
        {"type": "claim", "position_id": "A", "owner": "alice", "token": 0},
    ]})
    assert resp.status_code == 200
    assert resp.json()["results"][2]["amount_paid"] == 4

    # OpenAPI 中两个接口都在
    paths = client.get("/openapi.json").json()["paths"]
    assert "/api/v1/replay" in paths
    assert "/api/v1/reorg/reconcile" in paths

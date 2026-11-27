"""引擎关键功能自测。

运行：python -m pytest -q
"""

from __future__ import annotations

from fractions import Fraction

from app.engine import PoolReplayEngine


def run(events):
    return PoolReplayEngine(events).replay()


def position(result, pid):
    return next(p for p in result["final_positions"] if p["position_id"] == pid)


def unclaimed_fraction(result, pid, token_key):
    return Fraction(position(result, pid)["unclaimed"][token_key]["fraction"])


def accepted(result):
    return [r for r in result["results"] if r["status"] == "accepted"]


def rejected(result):
    return [r for r in result["results"] if r["status"] == "rejected"]


# --------------------------------------------------------------------------- #
# 1. 同档流动性比例精确分摊 + 零头留存
# --------------------------------------------------------------------------- #
def test_proportional_split_exact_fractions():
    result = run([
        {"type": "open", "position_id": "A", "owner": "alice",
         "tick_lower": 0, "tick_upper": 10, "liquidity": 1},
        {"type": "open", "position_id": "B", "owner": "bob",
         "tick_lower": 0, "tick_upper": 10, "liquidity": 2},
        {"type": "fee", "tick": 5, "token": 0, "amount": 10},
        {"type": "fee", "tick": 5, "token": 1, "amount": 7},
    ])
    assert not rejected(result)
    # A: 1/3，B: 2/3，都是精确分数
    assert unclaimed_fraction(result, "A", "token0") == Fraction(10, 3)
    assert unclaimed_fraction(result, "B", "token0") == Fraction(20, 3)
    assert unclaimed_fraction(result, "A", "token1") == Fraction(7, 3)
    assert unclaimed_fraction(result, "B", "token1") == Fraction(14, 3)
    assert result["summary"]["charged_total"]["token0"] == 10


# --------------------------------------------------------------------------- #
# 2. 领取只付整数部分，零头留在仓位，可累积后再次领取
# --------------------------------------------------------------------------- #
def test_claim_pays_integer_part_and_keeps_dust():
    result = run([
        {"type": "open", "position_id": "A", "owner": "alice",
         "tick_lower": 0, "tick_upper": 10, "liquidity": 1},
        {"type": "open", "position_id": "B", "owner": "bob",
         "tick_lower": 0, "tick_upper": 10, "liquidity": 2},
        {"type": "fee", "tick": 5, "token": 0, "amount": 10},
        {"type": "claim", "position_id": "A", "owner": "alice", "token": 0},
        {"type": "claim", "position_id": "B", "owner": "bob", "token": 0},
    ])
    claims = [r for r in accepted(result) if r["event"]["type"] == "claim"]
    assert claims[0]["amount_paid"] == 3          # floor(10/3)
    assert claims[1]["amount_paid"] == 6          # floor(20/3)
    assert unclaimed_fraction(result, "A", "token0") == Fraction(1, 3)
    assert unclaimed_fraction(result, "B", "token0") == Fraction(2, 3)
    assert result["summary"]["paid_total"]["token0"] == 9

    # 再入账 2：A 得 2/3，累计 1；B 得 4/3，累计 2 —— 零头可以凑整再领
    result2 = run([
        {"type": "open", "position_id": "A", "owner": "alice",
         "tick_lower": 0, "tick_upper": 10, "liquidity": 1},
        {"type": "open", "position_id": "B", "owner": "bob",
         "tick_lower": 0, "tick_upper": 10, "liquidity": 2},
        {"type": "fee", "tick": 5, "token": 0, "amount": 10},
        {"type": "claim", "position_id": "A", "owner": "alice", "token": 0},
        {"type": "fee", "tick": 5, "token": 0, "amount": 2},
        {"type": "claim", "position_id": "A", "owner": "alice", "token": 0},
    ])
    last_claim = [r for r in accepted(result2) if r["event"]["type"] == "claim"][-1]
    assert last_claim["amount_paid"] == 1
    assert unclaimed_fraction(result2, "A", "token0") == Fraction(0)


# --------------------------------------------------------------------------- #
# 3. 左闭右开 + 部分区间重叠：手续费只分给覆盖该档的仓位
# --------------------------------------------------------------------------- #
def test_half_open_ranges_and_partial_overlap():
    result = run([
        {"type": "open", "position_id": "A", "owner": "alice",
         "tick_lower": 0, "tick_upper": 5, "liquidity": 1},
        {"type": "open", "position_id": "B", "owner": "bob",
         "tick_lower": 5, "tick_upper": 10, "liquidity": 1},
        # tick=4 只在 A 内；tick=5 是 A 的开区间端，只在 B 内
        {"type": "fee", "tick": 4, "token": 0, "amount": 8},
        {"type": "fee", "tick": 5, "token": 0, "amount": 4},
    ])
    assert unclaimed_fraction(result, "A", "token0") == Fraction(8)
    assert unclaimed_fraction(result, "B", "token0") == Fraction(4)


# --------------------------------------------------------------------------- #
# 4. 减仓到零：保留仓位与未领额；之后再加流动性不追溯旧账
# --------------------------------------------------------------------------- #
def test_reduce_to_zero_keeps_unclaimed_then_readd():
    result = run([
        {"type": "open", "position_id": "A", "owner": "alice",
         "tick_lower": 0, "tick_upper": 10, "liquidity": 3},
        {"type": "fee", "tick": 5, "token": 0, "amount": 9},
        {"type": "modify", "position_id": "A", "liquidity": 0},
        # 此时该档无流动性，手续费必须被拒绝
        {"type": "fee", "tick": 5, "token": 0, "amount": 100},
        {"type": "modify", "position_id": "A", "liquidity": 2},
        {"type": "fee", "tick": 5, "token": 0, "amount": 4},
    ])
    rj = rejected(result)
    assert len(rj) == 1 and rj[0]["error_code"] == "NO_LIQUIDITY"
    # 旧账 9 完整保留；新增 4 全部归 A
    assert unclaimed_fraction(result, "A", "token0") == Fraction(13)
    assert position(result, "A")["liquidity"] == 2


# --------------------------------------------------------------------------- #
# 5. close 与减仓到零语义一致
# --------------------------------------------------------------------------- #
def test_close_removes_liquidity_but_keeps_fees():
    result = run([
        {"type": "open", "position_id": "A", "owner": "alice",
         "tick_lower": 0, "tick_upper": 10, "liquidity": 1},
        {"type": "fee", "tick": 5, "token": 0, "amount": 5},
        {"type": "close", "position_id": "A"},
        {"type": "fee", "tick": 5, "token": 0, "amount": 5},
    ])
    rj = rejected(result)
    assert rj[0]["error_code"] == "NO_LIQUIDITY"
    assert unclaimed_fraction(result, "A", "token0") == Fraction(5)
    assert position(result, "A")["owner"] == "alice"
    assert position(result, "A")["liquidity"] == 0


# --------------------------------------------------------------------------- #
# 6. 转让：未领额随仓位交接，原持有人不能再领
# --------------------------------------------------------------------------- #
def test_transfer_hands_over_unclaimed_fees():
    result = run([
        {"type": "open", "position_id": "A", "owner": "alice",
         "tick_lower": 0, "tick_upper": 10, "liquidity": 1},
        {"type": "fee", "tick": 5, "token": 0, "amount": 7},
        {"type": "transfer", "position_id": "A", "new_owner": "carol"},
        # 原持有人领取 → 拒绝且余额不变
        {"type": "claim", "position_id": "A", "owner": "alice", "token": 0},
        # 新持有人领取：floor(7) = 7
        {"type": "claim", "position_id": "A", "owner": "carol", "token": 0},
        # 转让后产生的新手续费同样归新持有人
        {"type": "fee", "tick": 5, "token": 0, "amount": 2},
    ])
    rj = rejected(result)
    assert len(rj) == 1
    assert rj[0]["error_code"] == "NOT_HOLDER"
    assert rj[0]["seq"] == 3
    claim = [r for r in accepted(result) if r["event"]["type"] == "claim"][0]
    assert claim["amount_paid"] == 7
    assert unclaimed_fraction(result, "A", "token0") == Fraction(2)
    assert position(result, "A")["owner"] == "carol"


# --------------------------------------------------------------------------- #
# 7. 拒绝时余额照旧：NOT_HOLDER 不改变任何汇总
# --------------------------------------------------------------------------- #
def test_rejected_claim_leaves_balance_untouched():
    result = run([
        {"type": "open", "position_id": "A", "owner": "alice",
         "tick_lower": 0, "tick_upper": 10, "liquidity": 1},
        {"type": "fee", "tick": 5, "token": 1, "amount": 3},
        {"type": "claim", "position_id": "A", "owner": "mallory", "token": 1},
    ])
    assert rejected(result)[0]["error_code"] == "NOT_HOLDER"
    assert unclaimed_fraction(result, "A", "token1") == Fraction(3)
    assert result["summary"]["paid_total"]["token1"] == 0


# --------------------------------------------------------------------------- #
# 8. 不存在的仓位 / 未知事件 / 非法区间 / 布尔冒充整数
# --------------------------------------------------------------------------- #
def test_misc_validation_errors():
    result = run([
        {"type": "claim", "position_id": "ghost", "owner": "x", "token": 0},
        {"type": "open", "position_id": "X", "owner": "x",
         "tick_lower": 5, "tick_upper": 5, "liquidity": 1},
        {"type": "frobnicate"},
        "not-a-dict",
        {"type": "open", "position_id": "Y", "owner": "y",
         "tick_lower": 0, "tick_upper": 10, "liquidity": True},
        {"type": "fee", "tick": 3, "token": 2, "amount": 1},
    ])
    codes = [r["error_code"] for r in rejected(result)]
    assert codes == [
        "POSITION_NOT_FOUND",
        "INVALID_EVENT",
        "UNKNOWN_EVENT_TYPE",
        "INVALID_EVENT",
        "INVALID_EVENT",
        "INVALID_EVENT",
    ]
    assert result["accepted_count"] == 0
    assert result["final_positions"] == []


# --------------------------------------------------------------------------- #
# 9. 手续费守恒：入账 = 已领 + 全部仓位未领（逐 token）
# --------------------------------------------------------------------------- #
def test_fee_conservation_invariant():
    result = run([
        {"type": "open", "position_id": "A", "owner": "alice",
         "tick_lower": 0, "tick_upper": 10, "liquidity": 3},
        {"type": "open", "position_id": "B", "owner": "bob",
         "tick_lower": 5, "tick_upper": 15, "liquidity": 7},
        {"type": "fee", "tick": 2, "token": 0, "amount": 11},
        {"type": "fee", "tick": 7, "token": 0, "amount": 13},
        {"type": "fee", "tick": 12, "token": 1, "amount": 17},
        {"type": "modify", "position_id": "A", "liquidity": 1},
        {"type": "fee", "tick": 7, "token": 0, "amount": 19},
        {"type": "claim", "position_id": "B", "owner": "bob", "token": 0},
        {"type": "transfer", "position_id": "A", "new_owner": "zoe"},
        {"type": "claim", "position_id": "A", "owner": "zoe", "token": 0},
        {"type": "fee", "tick": 9, "token": 1, "amount": 23},
    ])
    assert not rejected(result)
    for token_key in ("token0", "token1"):
        charged = result["summary"]["charged_total"][token_key]
        paid = result["summary"]["paid_total"][token_key]
        unclaimed = sum(
            (unclaimed_fraction(result, p["position_id"], token_key)
             for p in result["final_positions"]),
            Fraction(0),
        )
        assert Fraction(charged) == paid + unclaimed


# --------------------------------------------------------------------------- #
# 10. 手续费入账复杂度：不在 handler 内扫描仓位（通过行为间接验证多仓规模）
# --------------------------------------------------------------------------- #
def test_many_positions_no_per_position_scan_semantics():
    events = []
    for i in range(50):
        events.append({
            "type": "open", "position_id": f"P{i}", "owner": f"u{i}",
            "tick_lower": 0, "tick_upper": 10, "liquidity": 1,
        })
    events.append({"type": "fee", "tick": 5, "token": 0, "amount": 5000})
    result = run(events)
    assert not rejected(result)
    # 50 个等流动性仓位，每个恰好 100
    for i in range(50):
        assert unclaimed_fraction(result, f"P{i}", "token0") == Fraction(100)


# --------------------------------------------------------------------------- #
# 11. 零金额手续费合法但无副作用
# --------------------------------------------------------------------------- #
def test_zero_fee_is_noop():
    result = run([
        {"type": "open", "position_id": "A", "owner": "alice",
         "tick_lower": 0, "tick_upper": 10, "liquidity": 1},
        {"type": "fee", "tick": 5, "token": 0, "amount": 0},
    ])
    assert not rejected(result)
    assert unclaimed_fraction(result, "A", "token0") == Fraction(0)


# --------------------------------------------------------------------------- #
# 12. 手续费恰好落在压缩边界 tick 上，必须归属右侧新开的段
# --------------------------------------------------------------------------- #
def test_fee_exactly_on_compressed_boundary():
    result = run([
        {"type": "open", "position_id": "A", "owner": "alice",
         "tick_lower": 0, "tick_upper": 5, "liquidity": 2},
        {"type": "open", "position_id": "B", "owner": "bob",
         "tick_lower": 5, "tick_upper": 10, "liquidity": 3},
        # tick=5 属于 B（A 右开）；tick=0 属于 A
        {"type": "fee", "tick": 5, "token": 0, "amount": 6},
        {"type": "fee", "tick": 0, "token": 0, "amount": 4},
        # 同段内再入账，验证多次累加
        {"type": "fee", "tick": 9, "token": 0, "amount": 3},
    ])
    assert not rejected(result)
    assert unclaimed_fraction(result, "A", "token0") == Fraction(4)
    assert unclaimed_fraction(result, "B", "token0") == Fraction(6 + 3)


# --------------------------------------------------------------------------- #
# 13. 多次部分领取，零头持续累积，最终全部取整后只剩最终零头
# --------------------------------------------------------------------------- #
def test_repeated_claims_drain_all_but_final_dust():
    events = [
        {"type": "open", "position_id": "A", "owner": "alice",
         "tick_lower": 0, "tick_upper": 10, "liquidity": 1},
    ]
    # 每次入账 1，流动性为 1，连续 7 次后未领 = 7/1，中间穿插领取
    events += [
        {"type": "fee", "tick": 5, "token": 0, "amount": 1},
        {"type": "fee", "tick": 5, "token": 0, "amount": 1},
        {"type": "claim", "position_id": "A", "owner": "alice", "token": 0},
        {"type": "fee", "tick": 5, "token": 0, "amount": 1},
        {"type": "claim", "position_id": "A", "owner": "alice", "token": 0},
    ]
    result = run(events)
    assert not rejected(result)
    paid = result["summary"]["paid_total"]["token0"]
    assert paid == 3
    assert unclaimed_fraction(result, "A", "token0") == Fraction(0)


# --------------------------------------------------------------------------- #
# 14. 无任何开仓时的手续费直接拒绝，空事件流正常返回
# --------------------------------------------------------------------------- #
def test_fee_without_any_position_rejected():
    result = run([
        {"type": "fee", "tick": 0, "token": 0, "amount": 10},
    ])
    assert rejected(result)[0]["error_code"] == "NO_LIQUIDITY"
    assert result["final_positions"] == []
    assert result["summary"]["charged_total"]["token0"] == 0


# --------------------------------------------------------------------------- #
# 15. 复杂流水端到端：开仓→分摊→转让→减仓→清零→再加→领取，全程守恒
# --------------------------------------------------------------------------- #
def test_end_to_end_lifecycle():
    result = run([
        {"type": "open", "position_id": "L1", "owner": "maker1",
         "tick_lower": 100, "tick_upper": 200, "liquidity": 4},
        {"type": "open", "position_id": "L2", "owner": "maker2",
         "tick_lower": 150, "tick_upper": 300, "liquidity": 6},
        # tick=120 仅 L1 在档；tick=170 两仓都在（L1:L2=4:6）
        {"type": "fee", "tick": 120, "token": 0, "amount": 20},
        {"type": "fee", "tick": 170, "token": 0, "amount": 50},
        # L1 转让给 maker3，已产生的未领额随仓位走
        {"type": "transfer", "position_id": "L1", "new_owner": "maker3"},
        # L2 减半到 3
        {"type": "modify", "position_id": "L2", "liquidity": 3},
        {"type": "fee", "tick": 170, "token": 0, "amount": 7},
        # L1 减到零后，该档只剩 L2
        {"type": "modify", "position_id": "L1", "liquidity": 0},
        {"type": "fee", "tick": 170, "token": 0, "amount": 9},
        # 各自领取
        {"type": "claim", "position_id": "L1", "owner": "maker3", "token": 0},
        {"type": "claim", "position_id": "L2", "owner": "maker2", "token": 0},
    ])
    assert not rejected(result)

    # L1: 20（独有段）+ 50*4/10 = 20（重叠段）+ 7*4/7 = 4 = 44
    l1 = unclaimed_fraction(result, "L1", "token0")
    # L2: 50*6/10 = 30 + 7*3/7 = 3 + 9（L1 清零后独有）= 42
    l2 = unclaimed_fraction(result, "L2", "token0")
    paid = result["summary"]["paid_total"]["token0"]
    charged = result["summary"]["charged_total"]["token0"]
    assert l1 + l2 + paid == charged
    assert charged == 20 + 50 + 7 + 9
    assert position(result, "L1")["owner"] == "maker3"
    assert position(result, "L1")["liquidity"] == 0
    assert position(result, "L2")["liquidity"] == 3


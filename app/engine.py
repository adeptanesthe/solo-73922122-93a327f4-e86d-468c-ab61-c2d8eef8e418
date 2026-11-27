"""集中流动性单池流水回放引擎。

设计要点
========
1. 每个 token 维护一棵基于价格档（tick）坐标压缩的 Fenwick 树，
   以差分数组方式存全局 fee growth：手续费入账只做一次区间更新 O(log T)，
   不扫描任何仓位；另有一棵整数 Fenwick 树维护各档活跃流动性。
2. 仓位只保存开仓/上次结算时的 fee growth 快照与未领汇总，
   结算时按 ``L * (当前区间 fee growth - 快照)`` 精确补记，全程 Fraction。
3. 仓位区间为左闭右开 ``[tick_lower, tick_upper)``。
4. 减仓到零不删除仓位，未领额保留；转让只换持有人，未领额随仓位交接。
5. 领取只付整数部分（向下取整），最小单位以下的零头留在仓位上。
6. ``clone()`` 深拷贝分叉点状态（仓位、Fenwick 树、计数器），
   配合构造时覆盖全部相关开仓边界的坐标压缩，支持换叉后各分支
   从同一分叉点独立续放、并可引入新价格档。
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

TOKENS = (0, 1)
TOKEN_NAMES = {0: "token0", 1: "token1"}


class ReplayError(Exception):
    """事件级业务错误，code 会原样返回给调用方。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------- #
# 基础结构
# --------------------------------------------------------------------------- #
class Fenwick:
    """压缩坐标上的 Fenwick 树（差分数组语义）。

    * ``range_add(l, r, v)``：对离散点区间 ``[l, r)`` 累加 v，l/r 必须是压缩边界；
    * ``point_query(x)``：任意整数点 x 上的当前值（差分前缀和，含边界本身）；
    * ``range_sum(l, r)``：仓位区间 ``[l, r)`` 的累积值，l/r 必须是压缩边界。

    树节点可以是 int（流动性树）或 Fraction（fee growth 树）。
    """

    def __init__(self, coords: list[int]):
        self.coords = coords
        self.n = len(coords)
        self._index = {c: i for i, c in enumerate(coords)}
        self.tree: list[Any] = [0] * (self.n + 1)

    def _clone(self) -> "Fenwick":
        """复制树内容；坐标与索引构造后不再变更，直接共享。"""
        other = object.__new__(Fenwick)
        other.coords = self.coords
        other.n = self.n
        other._index = self._index
        other.tree = list(self.tree)
        return other

    def _add(self, boundary_index: int, value: Any) -> None:
        i = boundary_index + 1  # BIT 下标从 1 开始
        while i <= self.n:
            self.tree[i] += value
            i += i & -i

    def range_add(self, left: int, right: int, value: Any) -> None:
        self._add(self._index[left], value)
        self._add(self._index[right], -value)

    def _prefix_by_index(self, k: int) -> Any:
        """前 k 个边界（下标 0..k-1）的差分前缀和。"""
        acc = 0
        i = k
        while i > 0:
            acc += self.tree[i]
            i -= i & -i
        return acc

    def point_query(self, tick: int) -> Any:
        # 差分前缀和：边界点的差分从该点起生效，故取坐标 <= tick 的全部边界
        return self._prefix_by_index(bisect_right(self.coords, tick))

    def range_sum(self, left: int, right: int) -> Any:
        """离散区间 [left, right) 的累积值，两端必须都是压缩边界。

        手续费按压缩段入账，同一段内每单位流动性的 fee growth 为常数，
        逐段取段内常数值累加即可。
        """
        total = 0
        i = self._index[left]
        while self.coords[i] < right:
            total += self.point_query(self.coords[i])
            i += 1
        return total


@dataclass
class Position:
    position_id: str
    owner: str
    tick_lower: int
    tick_upper: int
    liquidity: int
    # 两个 token 各自的区间内 fee growth 快照与未领手续费（精确分数）
    fee_growth_last: list[Fraction]
    unclaimed: list[Fraction]


# --------------------------------------------------------------------------- #
# 参数校验
# --------------------------------------------------------------------------- #
def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ReplayError("INVALID_EVENT", f"{name} 必须是整数")
    return value


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReplayError("INVALID_EVENT", f"{name} 必须是非空字符串")
    return value


def _require_token(value: Any) -> int:
    token = _require_int(value, "token")
    if token not in TOKENS:
        raise ReplayError("INVALID_EVENT", "token 只能是 0 或 1")
    return token


def fraction_view(value: Fraction) -> dict[str, Any]:
    return {
        "fraction": str(value),
        "numerator": value.numerator,
        "denominator": value.denominator,
        "integer_floor": value.numerator // value.denominator,
    }


# --------------------------------------------------------------------------- #
# 回放引擎
# --------------------------------------------------------------------------- #
class PoolReplayEngine:
    def __init__(self, events: list[dict[str, Any]]):
        self.raw_events = events
        # 预扫描所有开仓边界做坐标压缩，保证 BIT 在回放前尺寸已知
        coords: set[int] = set()
        for ev in events if isinstance(events, list) else []:
            if isinstance(ev, dict) and ev.get("type") == "open":
                tl, tu = ev.get("tick_lower"), ev.get("tick_upper")
                if isinstance(tl, int) and not isinstance(tl, bool):
                    coords.add(tl)
                if isinstance(tu, int) and not isinstance(tu, bool):
                    coords.add(tu)
        self.coords = sorted(coords)

        self.bit_fee = [Fenwick(self.coords) for _ in TOKENS]
        self.bit_liq = Fenwick(self.coords)
        self.positions: dict[str, Position] = {}

        self.charged_total = [0, 0]  # 已入账手续费总额（整数最小单位）
        self.paid_total = [0, 0]     # 已实领总额

        self._handlers = self._build_handlers()

    def _build_handlers(self) -> dict[str, Any]:
        return {
            "open": self._handle_open,
            "modify": self._handle_modify,
            "close": self._handle_close,
            "transfer": self._handle_transfer,
            "claim": self._handle_claim,
            "fee": self._handle_fee,
        }

    def clone(self) -> "PoolReplayEngine":
        """深拷贝当前状态，得到从同一分叉点独立续放的引擎。

        坐标压缩在构造时已覆盖全部相关事件的开仓边界，clone 共享坐标、
        复制树与仓位，后续各分支引入新价格档的开仓互不干扰。
        """
        other = object.__new__(PoolReplayEngine)
        other.raw_events = []
        other.coords = self.coords
        other.bit_fee = [tree._clone() for tree in self.bit_fee]
        other.bit_liq = self.bit_liq._clone()
        other.positions = {
            pid: Position(
                position_id=p.position_id,
                owner=p.owner,
                tick_lower=p.tick_lower,
                tick_upper=p.tick_upper,
                liquidity=p.liquidity,
                fee_growth_last=list(p.fee_growth_last),
                unclaimed=list(p.unclaimed),
            )
            for pid, p in self.positions.items()
        }
        other.charged_total = list(self.charged_total)
        other.paid_total = list(self.paid_total)
        other._handlers = other._build_handlers()
        return other

    # ----------------------------- 内部工具 ----------------------------- #
    def _growth_inside(self, tl: int, tu: int, token: int) -> Fraction:
        """仓位区间 [tl, tu) 内累积的每单位流动性手续费。"""
        return self.bit_fee[token].range_sum(tl, tu)

    def _get_position(self, position_id: Any) -> Position:
        pid = _require_str(position_id, "position_id")
        pos = self.positions.get(pid)
        if pos is None:
            raise ReplayError("POSITION_NOT_FOUND", f"仓位 {pid} 不存在")
        return pos

    def _settle(self, pos: Position) -> None:
        """把自上次快照以来的区间手续费按当前流动性精确补记到汇总。"""
        for token in TOKENS:
            growth = self._growth_inside(pos.tick_lower, pos.tick_upper, token)
            if pos.liquidity > 0:
                pos.unclaimed[token] += pos.liquidity * (
                    growth - pos.fee_growth_last[token]
                )
            # 流动性为 0 时不产生新增，仅同步快照，便于之后重新加流动性
            pos.fee_growth_last[token] = growth

    def _position_view(self, pid: str) -> dict[str, Any]:
        p = self.positions[pid]
        # 输出前做幂等结算，把尚未触发的区间 fee growth 补记进汇总
        self._settle(p)
        return {
            "position_id": p.position_id,
            "owner": p.owner,
            "tick_lower": p.tick_lower,
            "tick_upper": p.tick_upper,
            "liquidity": p.liquidity,
            "unclaimed": {
                TOKEN_NAMES[t]: fraction_view(p.unclaimed[t]) for t in TOKENS
            },
            "fee_growth_inside_last": {
                TOKEN_NAMES[t]: str(p.fee_growth_last[t]) for t in TOKENS
            },
        }

    # ----------------------------- 事件处理 ----------------------------- #
    def _handle_open(self, ev: dict[str, Any]) -> dict[str, Any]:
        pid = _require_str(ev.get("position_id"), "position_id")
        if pid in self.positions:
            raise ReplayError("POSITION_EXISTS", f"仓位 {pid} 已存在")
        owner = _require_str(ev.get("owner"), "owner")
        tl = _require_int(ev.get("tick_lower"), "tick_lower")
        tu = _require_int(ev.get("tick_upper"), "tick_upper")
        if tl >= tu:
            raise ReplayError("INVALID_EVENT", "需要 tick_lower < tick_upper（左闭右开）")
        liquidity = _require_int(ev.get("liquidity"), "liquidity")
        if liquidity <= 0:
            raise ReplayError("INVALID_EVENT", "开仓流动性必须为正整数")

        self.bit_liq.range_add(tl, tu, liquidity)
        snapshot = [
            self._growth_inside(tl, tu, token) for token in TOKENS
        ]
        self.positions[pid] = Position(
            position_id=pid,
            owner=owner,
            tick_lower=tl,
            tick_upper=tu,
            liquidity=liquidity,
            fee_growth_last=snapshot,
            unclaimed=[Fraction(0), Fraction(0)],
        )
        return {"position": self._position_view(pid)}

    def _handle_modify(self, ev: dict[str, Any]) -> dict[str, Any]:
        pos = self._get_position(ev.get("position_id"))
        new_liq = _require_int(ev.get("liquidity"), "liquidity")
        if new_liq < 0:
            raise ReplayError("INVALID_EVENT", "流动性不能为负")
        self._settle(pos)  # 先按旧流动性结清已产生的手续费
        delta = new_liq - pos.liquidity
        if delta:
            self.bit_liq.range_add(pos.tick_lower, pos.tick_upper, delta)
        pos.liquidity = new_liq
        return {"position": self._position_view(pos.position_id)}

    def _handle_close(self, ev: dict[str, Any]) -> dict[str, Any]:
        pos = self._get_position(ev.get("position_id"))
        self._settle(pos)
        if pos.liquidity > 0:
            self.bit_liq.range_add(pos.tick_lower, pos.tick_upper, -pos.liquidity)
        pos.liquidity = 0  # 仓位保留，未领额不动
        return {"position": self._position_view(pos.position_id)}

    def _handle_transfer(self, ev: dict[str, Any]) -> dict[str, Any]:
        pos = self._get_position(ev.get("position_id"))
        new_owner = _require_str(ev.get("new_owner"), "new_owner")
        self._settle(pos)
        old_owner = pos.owner
        pos.owner = new_owner  # 未领额随仓位整体交接
        return {
            "position_id": pos.position_id,
            "previous_owner": old_owner,
            "position": self._position_view(pos.position_id),
        }

    def _handle_claim(self, ev: dict[str, Any]) -> dict[str, Any]:
        pos = self._get_position(ev.get("position_id"))
        claimant = _require_str(ev.get("owner"), "owner")
        if claimant != pos.owner:
            raise ReplayError(
                "NOT_HOLDER",
                f"{claimant} 不是仓位 {pos.position_id} 的当前持有人（持有人为 {pos.owner}）",
            )
        token = _require_token(ev.get("token"))

        self._settle(pos)
        total = pos.unclaimed[token]
        payable = total.numerator // total.denominator  # 向下取整的整数部分
        pos.unclaimed[token] = total - payable          # 零头保留在仓位
        self.paid_total[token] += payable
        return {
            "position_id": pos.position_id,
            "owner": claimant,
            "token": token,
            "amount_paid": payable,
            "remaining_unclaimed": fraction_view(pos.unclaimed[token]),
        }

    def _handle_fee(self, ev: dict[str, Any]) -> dict[str, Any]:
        tick = _require_int(ev.get("tick"), "tick")
        token = _require_token(ev.get("token"))
        amount = _require_int(ev.get("amount"), "amount")
        if amount < 0:
            raise ReplayError("INVALID_EVENT", "手续费金额不能为负")

        active_liquidity = self.bit_liq.point_query(tick)
        if active_liquidity <= 0:
            raise ReplayError(
                "NO_LIQUIDITY", f"价格档 {tick} 没有活跃仓位，手续费无法分摊"
            )

        # tick 落在段 [coords[i], coords[i+1])，对该段累加 fee growth
        i = bisect_right(self.coords, tick) - 1
        if i < 0 or i + 1 >= len(self.coords):
            # 理论上不会发生：有流动性就说明 tick 落在某个仓位区间内
            raise ReplayError(
                "NO_LIQUIDITY", f"价格档 {tick} 不在任何已知仓位区间内"
            )
        seg_left, seg_right = self.coords[i], self.coords[i + 1]
        delta_growth = Fraction(amount, active_liquidity)
        self.bit_fee[token].range_add(seg_left, seg_right, delta_growth)
        self.charged_total[token] += amount
        return {
            "tick": tick,
            "token": token,
            "amount": amount,
            "active_liquidity": active_liquidity,
            "fee_growth_delta": str(delta_growth),
        }

    # ------------------------------- 主流程 ------------------------------ #
    def process_event(self, seq: int, ev: Any) -> dict[str, Any]:
        """处理单条事件并返回逐条结果；拒绝时不做任何状态改动。"""
        try:
            if not isinstance(ev, dict):
                raise ReplayError("INVALID_EVENT", "事件必须是 JSON 对象")
            event_type = ev.get("type")
            handler = self._handlers.get(event_type)
            if handler is None:
                raise ReplayError(
                    "UNKNOWN_EVENT_TYPE",
                    f"未知事件类型 {event_type!r}，"
                    f"支持：{sorted(self._handlers)}",
                )
            data = handler(ev)
            return {"seq": seq, "status": "accepted", "event": ev, **data}
        except ReplayError as exc:
            # 拒绝时不做任何状态改动，余额照旧
            return {
                "seq": seq,
                "status": "rejected",
                "event": ev if isinstance(ev, dict) else {"raw": str(ev)},
                "error_code": exc.code,
                "error": exc.message,
            }

    def replay(self) -> dict[str, Any]:
        raw = self.raw_events if isinstance(self.raw_events, list) else []
        results = [self.process_event(seq, ev) for seq, ev in enumerate(raw)]

        return {
            "event_count": len(raw),
            "accepted_count": sum(1 for r in results if r["status"] == "accepted"),
            "rejected_count": sum(1 for r in results if r["status"] == "rejected"),
            "results": results,
            "final_positions": [
                self._position_view(pid) for pid in sorted(self.positions)
            ],
            "summary": self._summary(),
        }

    def _summary(self) -> dict[str, Any]:
        unclaimed_sum = [
            sum((p.unclaimed[t] for p in self.positions.values()), Fraction(0))
            for t in TOKENS
        ]
        return {
            "charged_total": {TOKEN_NAMES[t]: self.charged_total[t] for t in TOKENS},
            "paid_total": {TOKEN_NAMES[t]: self.paid_total[t] for t in TOKENS},
            "unclaimed_total": {
                TOKEN_NAMES[t]: fraction_view(unclaimed_sum[t]) for t in TOKENS
            },
            "positions_count": len(self.positions),
            "active_positions": sum(
                1 for p in self.positions.values() if p.liquidity > 0
            ),
        }

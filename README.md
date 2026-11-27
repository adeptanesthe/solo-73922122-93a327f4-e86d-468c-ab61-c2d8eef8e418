# 集中流动性单池手续费回放服务

做市商转让集中流动性（Uniswap V3 风格）仓位时，需要核清每笔手续费还剩多少、
归谁领取。本服务用 FastAPI 从**空池**按序回放一段单池合成流水，精确复现
开仓、增减整数流动性、转让、领取与按价格档（tick）拆好的单币手续费全过程。

## 业务规则

1. **整数最小单位记账**：流动性与手续费金额都是非负整数；手续费以最小单位整数入账。
2. **按在档流动性比例精确分摊**：某 tick 入账一笔手续费时，按当时所有覆盖该 tick
   的仓位流动性占比分配。全程使用 `Fraction` 精确分数，无浮点误差。
3. **左闭右开区间**：仓位覆盖 `[tick_lower, tick_upper)`，tick 等于 `tick_upper`
   时该仓不参与分摊。
4. **入账不扫仓位**：手续费只对全局 fee growth 做一次 Fenwick 树区间更新（O(log T)），
   各仓在被触碰或出报表时才按 `L × (区间 fee growth 增量)` 惰性结算到汇总，
   不存在逐仓扫描。
5. **减仓到零保留未领额**：`modify` 到 0 或 `close` 只撤流动性，仓位记录与未领手续费
   原样保留；之后重新加流动性不追溯撤仓期间的旧账。
6. **转让随仓交接**：`transfer` 只更换持有人，未领额整体交给新持有人，原持有人再领取
   会被拒绝。
7. **领取只付整数部分**：仅当前持有人可领取，实付为未领额向下取整的整数部分，
   最小单位以下的零头（分数部分）留在仓位继续累积。
8. **拒绝不变更状态**：任何被拒绝的事件（非持有人、仓位不存在、该档无流动性等）
   都不会改动余额，响应中携带拒绝原因。

## 事件类型

`POST /api/v1/replay` 的 `events` 按时间顺序逐条处理：

| type | 必填字段 | 说明 |
|---|---|---|
| `open` | `position_id`, `owner`, `tick_lower`, `tick_upper`, `liquidity` | 开仓，流动性须为正整数，`tick_lower < tick_upper` |
| `modify` | `position_id`, `liquidity` | 调整为指定整数流动性（可增减，可为 0） |
| `close` | `position_id` | 流动性撤到 0，仓位与未领额保留 |
| `transfer` | `position_id`, `new_owner` | 更换持有人，未领额随仓交接 |
| `claim` | `position_id`, `owner`, `token` | 持有人领取该 token 手续费的整数部分 |
| `fee` | `tick`, `token`, `amount` | 在某 tick 入账一笔单币手续费（token 取 `0`/`1`） |

拒绝错误码：`INVALID_EVENT`、`UNKNOWN_EVENT_TYPE`、`POSITION_EXISTS`、
`POSITION_NOT_FOUND`、`NOT_HOLDER`、`NO_LIQUIDITY`。

未领额以精确分数返回，例如 `"20/3"`，同时给出 `numerator`、`denominator`
与 `integer_floor`（可领取的整数部分）。

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 服务监听 http://localhost:8000，交互式文档：/docs
```

## 直接运行（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## API 调用示例

健康检查：

```bash
curl http://localhost:8000/health
# {"status":"ok"}
```

回放示例流水（文件见 `examples/sample_events.json`）：

```bash
curl -s -X POST http://localhost:8000/api/v1/replay \
  -H 'Content-Type: application/json' \
  --data @examples/sample_events.json
```

内联最小示例——两个同档仓位按 1:2 分摊 10 个最小单位，各自只能领取整数部分：

```bash
curl -s -X POST http://localhost:8000/api/v1/replay \
  -H 'Content-Type: application/json' \
  -d '{
    "events": [
      {"type": "open", "position_id": "A", "owner": "alice",
       "tick_lower": 0, "tick_upper": 10, "liquidity": 1},
      {"type": "open", "position_id": "B", "owner": "bob",
       "tick_lower": 0, "tick_upper": 10, "liquidity": 2},
      {"type": "fee", "tick": 5, "token": 0, "amount": 10},
      {"type": "claim", "position_id": "A", "owner": "alice", "token": 0},
      {"type": "claim", "position_id": "B", "owner": "bob", "token": 0}
    ]
  }'
```

返回要点：A 实付 `3`（零头 `1/3` 留存），B 实付 `6`（零头 `2/3` 留存），
`charged_total = paid_total + unclaimed_total` 守恒。

Python 调用：

```python
import requests

resp = requests.post(
    "http://localhost:8000/api/v1/replay",
    json={"events": [...]},
    timeout=10,
)
for item in resp.json()["results"]:
    if item["status"] == "accepted" and item["event"]["type"] == "claim":
        print(item["position_id"], "实付", item["amount_paid"])
    elif item["status"] == "rejected":
        print("拒绝", item["seq"], item["error_code"], item["error"])
```

## 响应结构

- `results[]`：与入参等长、同序。每条含 `seq`、`status`（`accepted`/`rejected`）、
  原 `event`；领取事件含 `amount_paid` 与 `remaining_unclaimed`，
  拒绝事件含 `error_code` 与 `error`。
- `final_positions[]`：各仓位期末持有人、流动性与两个 token 的精确未领额。
- `summary`：入账总额、实领总额、未领总额（分数）及仓位计数。

## 测试

```bash
python3 -m pip install -r requirements.txt -r requirements-dev.txt
python3 -m pytest
```

覆盖：比例精确分摊、左闭右开边界、零头留存与凑整再领、减仓/清仓保留未领额、
转让交接与原持有人拒绝、无流动性拒绝、参数校验、手续费守恒不变量、API 层等。

## 目录结构

```
app/            FastAPI 应用与回放引擎（engine.py 为核心，纯标准库数据结构）
tests/          pytest 自测
examples/       可直接 curl 的示例流水
Dockerfile / docker-compose.yml
```

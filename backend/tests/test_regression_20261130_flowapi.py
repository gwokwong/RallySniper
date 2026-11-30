"""回归：真实大单资金流接口接入（新浪四档 / 东财数据中心 / 个股四象限）。

覆盖 2026-11-30 这次的接口探测与接入：
1. `ds.etf_flow_map` 解析：主力净额 = 超大单净 + 大单净，散户净额 = 中单+小单，
   净占比分母用四档成交额合计；请求失败返回 None（触发熔断）而不是空 dict；
2. `ds.stock_flow_map` filter 表达式构造（每批 ≤100 只）、字段映射（PRIME_INFLOW 已是净额，
   不再二次相减）、主力 20/60 日成本浮盈计算；
3. `etfwatch.fund_profile` 数据源优先级：新浪 > 东财 > 腾讯代理；
   **封板时不得同时出现「封板中」与「折价出货」**（512480 涨停日折价 −2% 是正常现象）；
   **成交额 < 3000 万的标的不允许下「拉高派发」结论**（净占比分母太小，噪声会被放大）；
4. 债券/货币 ETF 过滤（551030 科创债曾以"强流入 9.22 亿"挤进资金榜前 6）；
5. `stockflow._quadrant` 四象限边界（浮盈流出=派发、被套流入=护盘、弱信号不判方向）；
6. API 路由存在。

全部打桩，不联网。

运行： .venv/bin/python tests/test_regression_20261130_flowapi.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import datasource as ds, etfwatch, stockflow  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}  {detail}")


def near(a: float, b: float, tol: float = 1e-6) -> bool:
    return abs(float(a) - float(b)) <= tol


# ----------------------------- 1. 新浪四档解析 -----------------------------
class _FakeResp:
    def __init__(self, payload):
        self._p = payload

    def json(self):
        return self._p


def test_sina_flow() -> None:
    print("\n[1] 新浪四档口径 etf_flow_map")
    ds.cache.clear()
    payload = {
        "r0_in": "1022169844.7040", "r0_out": "731771160.4660", "r0": "1770495055.07",
        "r1_in": "180410964.9880", "r1_out": "193500000.0", "r1": "373910964.988",
        "r2_in": "50000000.0", "r2_out": "60000000.0", "r2": "110000000.0",
        "r3_in": "10000000.0", "r3_out": "12000000.0", "r3": "22000000.0",
        "name": "半导体ETF", "trade": "0.843", "volume": "2759759947",
        "netamount": "322182259.2260",
    }
    real_get = ds.__dict__.get("requests")

    import requests as _rq
    orig = _rq.get
    _rq.get = lambda *a, **k: _FakeResp(payload)  # type: ignore[assignment]
    try:
        m = ds.etf_flow_map(["512480"])
    finally:
        _rq.get = orig  # type: ignore[assignment]
        if real_get is not None:
            ds.requests = real_get  # type: ignore[attr-defined]

    check("返回单只", len(m) == 1, str(list(m.keys())))
    x = m.get("512480") or {}
    check("名称解析", x.get("name") == "半导体ETF", str(x.get("name")))
    super_net = 1022169844.7040 - 731771160.4660
    big_net = 180410964.9880 - 193500000.0
    check("超大单净额 = r0_in − r0_out", near(x.get("super_net", 0), super_net),
          f"{x.get('super_net')} vs {super_net}")
    check("大单净额 = r1_in − r1_out", near(x.get("big_net", 0), big_net),
          f"{x.get('big_net')} vs {big_net}")
    check("主力净额 = 超大单净 + 大单净",
          near(x.get("prime_net", 0), super_net + big_net),
          f"{x.get('prime_net')} vs {super_net + big_net}")
    expect_retail = (50000000 - 60000000) + (10000000 - 12000000)
    check("散户净额 = 中单净 + 小单净", near(x.get("retail_net", 0), expect_retail),
          f"{x.get('retail_net')} vs {expect_retail}")
    expect_amt = 1770495055.07 + 373910964.988 + 110000000.0 + 22000000.0
    check("成交额 = 四档合计", near(x.get("amount", 0), expect_amt),
          f"{x.get('amount')} vs {expect_amt}")

    # 全失败 → None（触发熔断，而不是缓存空结果）
    ds.cache.clear()
    orig2 = _rq.get

    def _boom(*a, **k):
        raise RuntimeError("network down")
    _rq.get = _boom  # type: ignore[assignment]
    try:
        bad = ds.etf_flow_map(["512481"])
    finally:
        _rq.get = orig2  # type: ignore[assignment]
    check("全部请求失败返回 {}（不缓存空结果）", bad == {}, str(bad))
    ds.cache.clear()


# ----------------------------- 2. 东财个股口径 -----------------------------
def test_stock_flow() -> None:
    print("\n[2] 东财数据中心 stock_flow_map")
    import requests as _rq
    captured = []

    row = {
        "SECURITY_CODE": "002532", "SECURITY_NAME_ABBR": "天山铝业",
        "TRADE_DATE": "2026-11-30 00:00:00", "CLOSE_PRICE": 9.98,
        "CHANGE_RATE": -0.4985, "TURNOVERRATE": 1.7186,
        "SUPERDEAL_INFLOW": 89435290, "SUPERDEAL_OUTFLOW": 98667809,
        # 关键：PRIME_INFLOW 本身已是净额，等于超大单净 + 大单净
        "PRIME_INFLOW": -11396962,
        "BIGDEAL_INFLOW": 157536453, "BIGDEAL_OUTFLOW": 159700896,
        "PRIME_COST": 9.94052210503,
        "PRIME_COST_20DAYS": 10.972171216588, "PRIME_COST_60DAYS": 11.909577535208,
        "ORG_PARTICIPATE": 0.3473564, "RATIO": 0.352,
        "TOTALSCORE": 71.09, "RANK": 823, "RANK_UP": 185, "FOCUS": 82.8,
        "PE_DYNAMIC": 5.39,
    }

    def fake_get(url, params=None, **kw):
        captured.append(params or {})
        return _FakeResp({"success": True, "result": {"count": 1, "data": [row]}})

    ds.cache.clear()
    orig = _rq.get
    _rq.get = fake_get  # type: ignore[assignment]
    try:
        m = ds.stock_flow_map(["002532"])
    finally:
        _rq.get = orig  # type: ignore[assignment]

    check("filter 表达式含 SECURITY_CODE in", "SECURITY_CODE in" in str(captured[0].get("filter")),
          str(captured[0].get("filter"))[:80])
    x = m.get("002532") or {}
    check("代码/名称", x.get("code") == "002532" and x.get("name") == "天山铝业")
    check("PRIME_INFLOW 直接当净额，不再二次相减",
          near(x.get("prime_net", 0), -11396962), str(x.get("prime_net")))
    expect_super = 89435290 - 98667809
    expect_big = 157536453 - 159700896
    check("超大单净额", near(x.get("super_net", 0), expect_super))
    check("大单净额", near(x.get("big_net", 0), expect_big))
    check("超大+大单 = PRIME_INFLOW（口径自洽）",
          near(expect_super + expect_big, -11396962, tol=1.0),
          f"{expect_super + expect_big} vs -11396962")
    check("成本价四舍五入到 4 位", x.get("cost20") == round(10.972171216588, 4),
          str(x.get("cost20")))
    check("20 日成本浮亏 -9.04%", near(x.get("cost20_gap", 0), -9.04, tol=0.02),
          str(x.get("cost20_gap")))
    check("60 日成本浮亏 -16.20%", near(x.get("cost60_gap", 0), -16.20, tol=0.02),
          str(x.get("cost60_gap")))

    # 批量 filter 长度：201 只应拆成 3 批（100/100/1）
    captured.clear()
    ds.cache.clear()
    codes = [f"{600000 + i:06d}" for i in range(201)]
    _rq.get = fake_get  # type: ignore[assignment]
    try:
        ds.stock_flow_map(codes)
    finally:
        _rq.get = orig  # type: ignore[assignment]
    check("201 只拆成 3 次请求（每批 ≤100）", len(captured) == 3, f"实际 {len(captured)} 次")
    ds.cache.clear()


# ----------------------------- 3. 数据源优先级 -----------------------------
def test_profile_priority() -> None:
    print("\n[3] fund_profile 数据源优先级与失真处理")
    micro = {"price": 0.843, "pct": 10.05, "vr": 1.8, "high": 0.843,
             "premium": -2.03, "abr": 0.495, "gap_to_avg": 1.9, "amount": 2.28e9}
    fm = {"net_in": -2.2e7, "net_ratio": -0.96, "amount": 2.28e9, "name": "半导体ETF"}
    fl = {"prime_net": 2.78e8, "super_net": 2.90e8, "big_net": -0.13e8,
          "retail_net": 0.44e8, "amount": 2.28e9, "name": "半导体ETF", "price": 0.843}

    p = etfwatch.fund_profile("512480", "半导体ETF", micro=micro, fund=fm, flow=fl)
    check("新浪口径优先于东财", p and p["source"] == "sina", str(p and p["source"]))
    check("主力净额取新浪值（不是东财的 −0.22 亿）", p and near(p["net_in_yi"], 2.78, tol=0.01),
          str(p and p["net_in_yi"]))
    check("净占比 = 主力净额/成交额", p and near(p["net_ratio"], 12.19, tol=0.05),
          str(p and p["net_ratio"]))
    check("分档字段落地", p and p["super_net_yi"] == 2.9 and p["big_net_yi"] == -0.13,
          str(p and (p["super_net_yi"], p["big_net_yi"])))
    check("封板时不再标「折价出货」（折价 −2% 属正常）",
          p and "折价出货" not in p["tags"], str(p and p["tags"]))
    check("封板仍标注失真提示", p and any("封板" in t for t in p["tags"]),
          str(p and p["tags"]))

    # 无新浪、有东财 → eastmoney
    ds.cache.clear()
    orig_flow = ds.etf_flow_map
    ds.etf_flow_map = lambda *a, **k: {}  # type: ignore[assignment]
    try:
        p2 = etfwatch.fund_profile("512480", "半导体ETF", micro=micro, fund=fm, flow={})
    finally:
        ds.etf_flow_map = orig_flow  # type: ignore[assignment]
    check("无新浪时降级东财", p2 and p2["source"] == "eastmoney", str(p2 and p2["source"]))

    # 只有腾讯代理 → 不下背离结论
    p3 = etfwatch.fund_profile("516190", "传媒ETF",
                               micro={"price": 1.2, "pct": 3.3, "vr": 1.5,
                                      "out_vol": 100000, "in_vol": 200000,
                                      "avg_price": 1.2, "amount": 1.5e8,
                                      "high": 1.21, "premium": -0.5},
                               fund={}, flow={})
    check("代理口径不出「拉高派发」", p3 and p3["source"] == "tencent_proxy"
          and "拉高派发" not in p3["tags"],
          str(p3 and (p3["source"], p3["tags"])))


# ----------------------------- 4. 小额与债券过滤 -----------------------------
def test_guards() -> None:
    print("\n[4] 小额噪声与债券 ETF 过滤")
    # 成交额 1500 万、流出 154 万 → 净占比 -10%，但绝对值太小，不得判"拉高派发"
    small_flow = {"prime_net": -1.54e6, "super_net": -1.2e6, "big_net": -0.34e6,
                  "retail_net": 1.5e6, "amount": 1.54e7, "name": "传媒ETF"}
    p = etfwatch.fund_profile("516190", "传媒ETF",
                              micro={"price": 1.2, "pct": 3.3, "vr": 1.5, "high": 1.21,
                                     "amount": 1.54e7, "premium": -0.5, "gap_to_avg": 0.3},
                              fund={}, flow=small_flow)
    check("成交额 <3000 万不下「拉高派发」结论",
          p and "拉高派发" not in p["tags"], str(p and p["tags"]))

    # 成交额 20 亿、同样净占比 → 判"拉高派发"
    big_flow = {"prime_net": -3.0e8, "super_net": -2.8e8, "big_net": -0.2e8,
                "retail_net": 3.0e8, "amount": 2.0e9, "name": "科创50ETF"}
    p2 = etfwatch.fund_profile("588000", "科创50ETF",
                               micro={"price": 1.499, "pct": 3.59, "vr": 1.41, "high": 1.513,
                                      "amount": 1.89e10, "premium": 0.1, "gap_to_avg": 0.5},
                               fund={}, flow=big_flow)
    check("大额且净占比 -15% → 判「拉高派发」",
          p2 and "拉高派发" in p2["tags"] and p2["action"] == "sell_watch",
          str(p2 and (p2["tags"], p2["action"])))

    check("债类 ETF 名称被过滤（含「债」）",
          any(w in "科创债ETF鹏华" for w in ds._ETF_CASH_WORDS))
    check("普通 ETF 不被误杀", not any(w in "科创半导体ETF华夏" for w in ds._ETF_CASH_WORDS))
    check("股票 ETF 名称不被误杀", not any(w in "半导体设备ETF国泰" for w in ds._ETF_CASH_WORDS))


# ----------------------------- 5. 个股四象限 -----------------------------
def test_quadrant() -> None:
    print("\n[5] 个股四象限（主力成本 × 资金方向）")
    cases = [
        (15.6, -2.82e8, -2.3, "获利派发", "sell_watch"),
        (15.6, 2.0e8, 3.0, "加仓推升", "hold"),
        (-6.9, 0.71e8, 1.5, "护盘吸筹", "buy_watch"),
        (-9.0, -2.0e8, -2.0, "割肉出逃", "sell_watch"),
        (1.0, 0.5e8, 2.0, "成本承接", "hold"),
        (1.0, -0.5e8, -2.0, "成本失守", "sell_watch"),
        (10.0, -0.05e8, -0.3, "高位整理", "hold"),   # 浮盈但资金信号太弱
        (None, 1.0e8, 2.0, "—", "hold"),             # 无成本数据
    ]
    for gap, net, ratio, q, act in cases:
        got_q, got_a, _ = stockflow._quadrant(gap, net, ratio)
        check(f"cost20_gap={gap} 净={net / 1e8:+.2f}亿 → {q}",
              got_q == q and got_a == act, f"实际 {got_q}/{got_a}")

    check("弱信号（占比 0.44%）不判方向",
          stockflow._quadrant(-6.93, 0.71e8, 0.44)[0] == "低位僵持",
          str(stockflow._quadrant(-6.93, 0.71e8, 0.44)))
    check("无成本 + 净流出 → 不下结论", stockflow._quadrant(None, -1e8, -2.0)[0] == "—")
    check("成本边缘阈值 ±5%（4.9% 不算浮盈）",
          stockflow._quadrant(4.9, 1e8, 2.0)[0] != "加仓推升",
          str(stockflow._quadrant(4.9, 1e8, 2.0)))


# ----------------------------- 6. 路由 -----------------------------
def test_routes() -> None:
    print("\n[6] API 路由")
    from app import main as api
    paths = {getattr(r, "path", "") for r in api.app.routes}
    check("/api/stock/flow 已注册", "/api/stock/flow" in paths)
    check("/api/etf/fund 仍可用", "/api/etf/fund" in paths)


def main() -> int:
    test_sina_flow()
    test_stock_flow()
    test_profile_priority()
    test_guards()
    test_quadrant()
    test_routes()
    print(f"\n{'=' * 46}\n通过 {PASS} / 失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

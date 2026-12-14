"""回归：ETF 资金监控（主动买卖 / 折溢价 / 主力净额 / 竞价分层）。

覆盖 2026-11-30 这次改动：
1. 五个分项评分函数单调、有界（0~100），不会因 None/0 被误当缺失；
2. fund_profile 在三种失真场景下结论正确：
   · 东财主力口径 → 可用背离判断（拉高派发 / 逆势吸筹）
   · 腾讯代理口径 → 只出分数，不下派发/吸筹结论（封板时会反号）
   · 封板 / IOPV 未更新 → 折溢价与 ABR 都不参与评分
3. fund_scan 池内/全市场：货币 ETF 过滤、成交额门槛、排序、持仓标记；
4. fund_alerts 去重与时点（每标的每方向每日一次）；
5. auction_fund 时段守卫（非 9:15–9:35 不拿全天量冒充竞价量）+ 分层矩阵；
6. 调度器注册了 60 秒资金任务与 9:26 竞价任务；API 路由存在。

全部打桩，不联网、不依赖 data/ 下的真实缓存。

运行： .venv/bin/python tests/test_regression_20261130_etffund.py
"""
from __future__ import annotations

import inspect
import sys
from datetime import datetime as RealDatetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd  # noqa: E402

from app import datasource as ds, etfwatch  # noqa: E402

# 本套用例写于"东财 f62 / 腾讯代理"两档口径时代，验证的是**降级路径**。
# v2.0.3 起 fund_profile 会优先取新浪四档大单（真实大单口径，见
# test_regression_20261130_flowapi.py），若不在这里打桩，用例会联网拉到真实
# 新浪数据并覆盖掉桩好的东财值，导致"东财口径"用例全部失效。
# 统一打桩为"新浪源不可用"，既保持用例语义，也顺带成为降级链路的回归保障。
ds.etf_flow_map = lambda *a, **k: {}  # type: ignore[assignment]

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


# ----------------------------- 1. 评分函数 -----------------------------
def test_scores() -> None:
    print("\n[1] 分项评分函数")
    check("净占比 30% → 满分 100", near(etfwatch._score_net(30), 100))
    check("净占比 0 → 50", near(etfwatch._score_net(0), 50))
    check("净占比 -30% → 0（不越界）", near(etfwatch._score_net(-30), 0))
    check("净占比 -80% 也不为负", near(etfwatch._score_net(-80), 0))
    check("净占比 None → None（不当作 0 处理）", etfwatch._score_net(None) is None)
    check("量比 3 → 100", near(etfwatch._score_vr(3), 100))
    check("量比 1 → 50", near(etfwatch._score_vr(1), 50))
    check("涨幅 +6% → 100", near(etfwatch._score_pct(6), 100))
    check("溢价 +0.8% → 98", near(etfwatch._score_premium(0.8), 98))
    check("溢价 -0.8% → 2", near(etfwatch._score_premium(-0.8), 2))
    check("ABR 0.60 → 90", near(etfwatch._score_abr(0.60), 90))
    check("ABR 0.50 → 50", near(etfwatch._score_abr(0.50), 50))
    check("ABR 0.40 → 10", near(etfwatch._score_abr(0.40), 10))
    check("ABR 0.30 不为负", etfwatch._score_abr(0.30) == 0)
    check("等级 72 → 强流入", etfwatch._grade(72)[0] == "strong")
    check("等级 60 → 流入", etfwatch._grade(60)[0] == "in")
    check("等级 45 → 中性", etfwatch._grade(45)[0] == "flat")
    check("等级 32 → 偏弱", etfwatch._grade(32)[0] == "weak")
    check("等级 31.9 → 流出", etfwatch._grade(31.9)[0] == "out")


# ----------------------------- 2. fund_profile -----------------------------
def _micro(price=1.0, pct=2.0, high=None, abr=0.56, prem=0.2, vr=1.6, avg=0.99,
           out_v=5600, in_v=4400, weicha=100.0, volume=10000.0) -> dict:
    return {"quote_time": "20261130150000", "code": "512480", "name": "测试ETF", "price": price, "pre_close": price / (1 + pct / 100),
            "open": price, "volume": volume, "out_vol": out_v, "in_vol": in_v, "abr": abr,
            "avg_price": avg, "gap_to_avg": round((price / avg - 1) * 100, 3),
            "pct": pct, "high": high if high is not None else price, "low": price * 0.95,
            "amount": 2e9, "turnover": 5.0, "vr": vr, "weicha": weicha,
            "premium": prem, "iopv": price / (1 + (prem or 0) / 100), "source": "tencent"}


def test_profile() -> None:
    print("\n[2] fund_profile 三种失真场景")
    # 2a 东财主力口径可用
    fund = {"net_in": 5.09e8, "net_ratio": 22.3, "amount": 2.2e9}
    p = etfwatch.fund_profile("512480", "半导体ETF", micro=_micro(pct=10.05), fund=fund)
    check("东财口径 source=eastmoney", p["source"] == "eastmoney", p["source"])
    check("净额换算成亿", near(p["net_in_yi"], 5.09, 0.01), p["net_in_yi"])
    check("东财口径 +10% 涨幅 → 强流入", p["grade"] == "strong", f"{p['score']} {p['grade']}")

    # 2b 腾讯代理口径：不出现"拉高派发/逆势吸筹"
    p2 = etfwatch.fund_profile("512480", "半导体ETF", micro=_micro(pct=10.05), fund={})
    check("无东财数据时 source=tencent_proxy", p2["source"] == "tencent_proxy", p2["source"])
    check("封板时不出「拉高派发」", "拉高派发" not in p2["tags"], str(p2["tags"]))
    check("封板时不出 sell_watch", p2["action"] != "sell_watch", p2["action"])
    check("封板标签存在", any("封板" in t for t in p2["tags"]), str(p2["tags"]))

    # 2c 东财口径下的拉高派发 / 逆势吸筹
    p3 = etfwatch.fund_profile("512480", "x", micro=_micro(pct=3.0, abr=0.46),
                               fund={"net_in": -2e8, "net_ratio": -6.0, "amount": 2.2e9})
    check("涨 3% 但主力净流出 → 拉高派发", "拉高派发" in p3["tags"], str(p3["tags"]))
    check("拉高派发 → sell_watch", p3["action"] == "sell_watch", p3["action"])
    p4 = etfwatch.fund_profile("512480", "x", micro=_micro(pct=-2.0, abr=0.58),
                               fund={"net_in": 3e8, "net_ratio": 6.0, "amount": 2.2e9})
    check("跌 2% 但主力净流入 → 逆势吸筹", "逆势吸筹" in p4["tags"], str(p4["tags"]))
    check("逆势吸筹 → buy_watch", p4["action"] == "buy_watch", p4["action"])

    # 2d IOPV 未更新（|溢价|>3%）→ 标记且不参与评分
    p5 = etfwatch.fund_profile("159558", "x", micro=_micro(pct=9.97, high=1.0, prem=-6.36),
                               fund={})
    check("溢价 -6.36% 标记净值待更新", any("净值待更新" in t for t in p5["tags"]), str(p5["tags"]))
    base = etfwatch.fund_profile("159558", "x", micro=_micro(pct=9.97, high=1.0, prem=0.0), fund={})
    check("异常溢价不参与评分（与溢价 0 同分）/封板同口径",
          near(p5["score"], base["score"], 0.5), f"{p5['score']} vs {base['score']}")

    # 2e 数据缺失
    check("无行情返回 None", etfwatch.fund_profile("000000", "x", micro={}, fund={}) is None)


# ----------------------------- 3. fund_scan -----------------------------
def test_scan() -> None:
    print("\n[3] fund_scan 池内 / 全市场")
    etfwatch._pool_codes = lambda: [("512480", "半导体ETF"), ("518880", "黄金ETF")]
    etfwatch._held_codes = lambda: {"518880"}
    etfwatch._fund_map = lambda: {}          # 模拟东财不可用
    ds.etf_micro_map = lambda codes: {
        "512480": _micro(price=0.843, pct=9.0, abr=0.56, prem=0.3, vr=1.8),
        "518880": _micro(price=7.44, pct=0.0, abr=0.45, prem=-0.1, vr=0.9),
    }
    etfwatch.ds.effective_trading_date = lambda: {"date": "20261130"}
    r = etfwatch.fund_scan("pool")
    check("池内返回 2 只", r["n"] == 2, str(r["n"]))
    check("按资金分降序", r["items"][0]["score"] >= r["items"][1]["score"])
    held = [x for x in r["items"] if x["code"] == "518880"][0]
    check("持仓标的带 in_position", held["in_position"] is True)
    check("空仓标的不带持仓", [x for x in r["items"] if x["code"] == "512480"][0]["in_position"] is False)

    # 全市场：货币/低成交额被过滤
    ds.etf_flow_snapshot = lambda top=400: {
        "511360": {**_micro(price=100.0, pct=0.03, abr=0.5, prem=0.01), "is_cash": True, "amount": 6.7e10},
        "159000": {**_micro(price=1.0, pct=1.0), "is_cash": False, "amount": 1e7},
        "562500": {**_micro(price=1.2, pct=7.2, abr=0.61, prem=0.43), "is_cash": False, "amount": 1.3e9},
    }
    g = etfwatch.fund_scan("global", 10)
    codes = [x["code"] for x in g["items"]]
    check("货币 ETF 不进资金榜", "511360" not in codes, str(codes))
    check("成交额 <5000 万 不进榜", "159000" not in codes, str(codes))
    check("真实资金流入进榜", "562500" in codes, str(codes))


# ----------------------------- 4. fund_alerts -----------------------------
def test_alerts() -> None:
    print("\n[4] fund_alerts 去重与方向")
    etfwatch._FUND_ALERTED.clear()
    etfwatch._FUND_DATE = None
    etfwatch._pool_codes = lambda: [("512480", "半导体ETF"), ("516190", "传媒ETF")]
    etfwatch._held_codes = lambda: {"516190"}
    etfwatch._fund_map = lambda: {
        "516190": {"net_in": -2e8, "net_ratio": -7.0, "amount": 2.8e9},
    }
    ds.etf_micro_map = lambda codes: {
        "512480": _micro(price=0.843, pct=9.9, abr=0.56, prem=0.4, vr=2.0),
        "516190": _micro(price=0.938, pct=3.3, abr=0.465, prem=0.21, vr=1.46),
    }
    sent: list[tuple] = []
    etfwatch.notifications.add = lambda t, b, s, kind=None: sent.append(("notice", t))
    import app.notifier as nt

    nt.broadcast = lambda cfg, t, b, s: sent.append(("mail", t))
    etfwatch.load_config = lambda: type("C", (), {
        "etf": type("E", (), {"enabled": True, "fund_enabled": True})(),
        "notification": None,
    })()
    etfwatch.ds.effective_trading_date = lambda: {"date": "2026-11-30", "session_date": "20261130"}

    r1 = etfwatch.fund_alerts()
    kinds = {a["code"]: a["kind"] for a in r1["alerts"]}
    check("封板标的出「封板提示」", kinds.get("512480") == "封板提示", str(kinds))
    check("持仓 + 拉高派发 → 资金卖出", kinds.get("516190") == "资金卖出", str(kinds))
    n1 = len(sent)
    check("有提醒时推送一次", n1 == 1, str(sent))
    r2 = etfwatch.fund_alerts()
    check("同一标的同方向不重复提醒", r2["alerts"] == [], str(r2["alerts"]))
    check("第二轮不再推送", len(sent) == n1, str(sent))


# ----------------------------- 5. auction_fund -----------------------------
def test_auction() -> None:
    print("\n[5] 竞价分层与时段守卫")
    # 快照文件指到临时目录：既保证用例幂等（上一轮写的快照不会漏到这一轮），
    # 也不往真实 data/ 里塞测试数据。
    import tempfile
    real_auc = etfwatch._AUC_FILE
    etfwatch._AUC_FILE = Path(tempfile.mkdtemp()) / "etf_auction_fund.json"
    check("高开 3% + 放量 → 高开抢筹·强",
          etfwatch._auc_layer(3.0, 3.0)[0] == "高开抢筹·强")
    check("高开 3% + 缩量 → 高开缩量·虚",
          etfwatch._auc_layer(3.0, 0.3)[0] == "高开缩量·虚")
    check("平开 + 放量 → 平开放量★", etfwatch._auc_layer(0.2, 3.0)[0] == "平开放量★")
    check("平开放量给「可布局」", etfwatch._auc_layer(0.2, 3.0)[2] == "buy")
    check("深低开 + 放量 → 出逃", "出逃" in etfwatch._auc_layer(-3.0, 3.0)[0])
    check("深低开放量建议减", etfwatch._auc_layer(-3.0, 3.0)[2] == "sell")
    check("深低开缩量建议回避", etfwatch._auc_layer(-3.0, 0.2)[2] == "avoid")

    # 时段守卫：把 now 固定到收盘后
    class FakeAfter(RealDatetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 30, 15, 20, 0)
    real_dt = etfwatch.datetime
    try:
        etfwatch.datetime = FakeAfter
        etfwatch.load_config = lambda: type("C", (), {
            "etf": type("E", (), {"enabled": True, "auction_enabled": True})(),
            "notification": None,
        })()
        etfwatch.ds.effective_trading_date = lambda: {"date": "2026-11-30", "session_date": "20261130"}
        out = etfwatch.auction_fund(push=False)
        check("收盘后 window_ok=False", out["window_ok"] is False, str(out.get("window_ok")))
        check("收盘后不拿全天量冒充竞价量", out["items"] == [], str(out["items"])[:80])
        check("给出原因说明", "竞价" in (out.get("note") or ""), out.get("note"))

        class FakeIn(RealDatetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 30, 9, 26, 30)
        etfwatch.datetime = FakeIn
        etfwatch._pool_codes = lambda: [("512480", "半导体ETF")]
        etfwatch._held_codes = lambda: set()
        etfwatch._load_bars = lambda force=False: {
            "512480": pd.DataFrame({"date": ["2026-11-27"], "volume": [1.7e9], "close": [0.766]})
        }
        ds.etf_micro_map = lambda codes: {"512480": {
            "code": "512480", "name": "半导体ETF", "price": 0.812, "pre_close": 0.766,
            "open": 0.812, "quote_time": "20261130092501", "volume": 3.4e6, "premium": 0.1, "high": 0.812,
        }}
        from unittest.mock import patch
        with patch.object(ds, "datetime", FakeIn):
            out2 = etfwatch.auction_fund(push=False)
        check("竞价窗口内 window_ok=True", out2["window_ok"] is True)
        it = out2["items"][0]
        check("竞价涨幅按昨收计算", near(it["gap"], 6.01, 0.02), it["gap"])
        check("竞价量手→份换算", near(it["auc_vol_wan"], 34000.0, 1), it["auc_vol_wan"])
        check("占昨量比例 = 3.4e8/1.7e9", near(it["share_ratio"], 20.0, 0.1), it["share_ratio"])
        check("竞价快照落盘文件路径已定义", str(etfwatch._AUC_FILE).endswith("etf_auction_fund.json"))
    finally:
        etfwatch.datetime = real_dt
        etfwatch._AUC_FILE = real_auc


# ----------------------------- 6. 调度与路由 -----------------------------
def test_wiring() -> None:
    print("\n[6] 调度器与 API")
    from app import scheduler
    check("_etf_fund_job 存在", hasattr(scheduler, "_etf_fund_job"))
    check("_etf_auction_fund_job 存在", hasattr(scheduler, "_etf_auction_fund_job"))
    src = inspect.getsource(scheduler)
    check("注册了 etf_fund 任务", 'id="etf_fund"' in src)
    check("注册了 etf_auction_fund 任务", 'id="etf_auction_fund"' in src)
    check("刷新时先移除旧资金任务", 'get_job("etf_fund")' in src)
    check("竞价任务在 9:26", "minute=26" in src and "second=30" in src)

    from app import main as api
    routes = {getattr(r, "path", "") for r in api.app.routes}
    check("/api/etf/fund 路由存在", "/api/etf/fund" in routes)
    check("/api/etf/auction 路由存在", "/api/etf/auction" in routes)

    # 配置项
    from app.config import EtfConfig
    c = EtfConfig()
    check("默认开启资金监控", c.fund_enabled is True)
    check("默认 60 秒轮询", c.fund_interval_seconds == 60)
    check("默认开启竞价判断", c.auction_enabled is True)


def main() -> int:
    for fn in (test_scores, test_profile, test_scan, test_alerts, test_auction, test_wiring):
        fn()
    print(f"\n{'=' * 46}\n通过 {PASS} / {PASS + FAIL}，失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

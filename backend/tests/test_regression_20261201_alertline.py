"""回归测试 2026-12-01：ETF 手动盯盘线（alert_below / alert_below_note）。

背景：用户 12-01 于 1.247 买入 159311，纪律为「明日跌破 1.20 先减一半，
不破持有」。intraday_check 新增独立判定：不依赖布林带 K 线数据，
只要有实时价即可触发，每标的每日至多一次。

契约：不联网、不写真实 data/（配置打桩到临时目录，行情/历史打桩合成数据），
可安全重复运行。运行方式：
    backend/.venv/bin/python tests/test_regression_20261201_alertline.py
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")

import numpy as np
import pandas as pd

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'OK ' if cond else 'FAIL'} {name} {detail}")


def mk_etf(closes, vols=None):
    n = len(closes)
    vols = vols if vols is not None else np.full(n, 10000.0)
    close = np.asarray(closes, dtype=float)
    return pd.DataFrame({
        "date": pd.date_range("2026-01-01", periods=n).strftime("%Y-%m-%d"),
        "open": close, "close": close,
        "high": close * 1.01, "low": close * 0.99,
        "volume": vols, "amount": close * vols,
        "pct_change": np.concatenate([[0.0], np.diff(close) / close[:-1] * 100]),
        "turnover": np.full(n, 1.0),
    })


try:
    import app.config as C
    import app.etfwatch as ew
    from app.config import AppConfig

    # ----------------------------- 1. 配置模型 -----------------------------
    print("[1] EtfItem 新字段解析与回写")
    cfg = AppConfig()
    it = next(x for x in cfg.etf.pool if x.code == "588000")
    it.alert_below = 1.2
    it.alert_below_note = "减半纪律线"
    s = cfg.model_dump_json()
    cfg2 = AppConfig.model_validate_json(s)
    it2 = next(x for x in cfg2.etf.pool if x.code == "588000")
    check("alert_below 往返保留", it2.alert_below == 1.2, f"{it2.alert_below}")
    check("alert_below_note 往返保留", it2.alert_below_note == "减半纪律线")
    it3 = C.EtfItem(code="159311", name="x")
    check("未设置时默认 None", it3.alert_below is None)

    # ----------------------------- 2. 触发逻辑（端到端） -----------------------------
    print("[2] intraday_check 手动盯盘线触发")
    TMP = Path(tempfile.mkdtemp(prefix="alertline_test_"))
    ORIG = (ew.CACHE_DIR, ew.STATE_FILE, ew.ds.etf_history,
            ew.ds.effective_trading_date, ew.ds.etf_spot)
    orig_spot_map = ew.spot_map
    ew.spot_map = lambda: {x["code"]: x for x in ew.ds.etf_spot()}
    ew.CACHE_DIR = TMP
    ew.STATE_FILE = TMP / "state.json"

    flat = mk_etf(np.full(80, 1.30))  # 中轨/上轨远离 1.20，其余预警不干扰
    ew.ds.etf_history = lambda code, days=400: flat
    ew.ds.effective_trading_date = lambda: {"date": "2026-03-21"}

    # 临时配置：两只池内 ETF，588000 设盯盘线 1.20，512480 不设
    real_cfg_path = C.CONFIG_FILE
    tmp_cfg = TMP / "config.json"
    base = {"notification": []}  # 模拟预警不使用真实邮件渠道
    base.setdefault("etf", {})
    base["etf"]["pool"] = [
        {"code": "588000", "name": "科创50ETF", "alert_below": 1.2,
         "alert_below_note": "跌破先减一半"},
        {"code": "512480", "name": "半导体ETF"},
    ]
    base["etf"]["etf_holdings"] = []
    tmp_cfg.write_text(json.dumps(base, ensure_ascii=False), encoding="utf-8")
    C.CONFIG_FILE = tmp_cfg
    ew.invalidate()

    # 场景 A：现价 1.19 < 1.20 → 触发；同标的 K 线在 1.30，中轨类预警不掺和
    ew.ds.etf_spot = lambda ttl=30: [
        {"code": "588000", "name": "科创50ETF", "price": 1.19, "pct": None,
         "volume": None, "turnover": None},
        {"code": "512480", "name": "半导体ETF", "price": 1.19, "pct": None,
         "volume": None, "turnover": None},
    ]
    ew.refresh(force=True)
    ew.invalidate()
    ew._persist_state({})
    r = ew.intraday_check()
    hit = [a for a in r["alerts"] if a["code"] == "588000" and a["kind"] == "📌手动盯盘线触发"]
    check("跌破盯盘线触发预警", len(hit) == 1, f"alerts={r['alerts']}")
    check("预警文案含自定义纪律", bool(hit) and "减一半" in hit[0]["note"], str(hit))
    check("阈值行=盯盘线价格", bool(hit) and hit[0]["line"] == 1.2, str(hit))
    no_hit = [a for a in r["alerts"] if a["code"] == "512480"]
    check("未设线的标的不触发", len(no_hit) == 0, str(no_hit))
    r2 = ew.intraday_check()
    hit2 = [a for a in r2["alerts"] if a["code"] == "588000"]
    check("同标的同日去重", len(hit2) == 0, str(hit2))

    # 场景 B：现价 1.21 > 1.20 → 不触发（新日期重置去重集）
    ew.ds.effective_trading_date = lambda: {"date": "2026-03-24"}
    ew.ds.etf_spot = lambda ttl=30: [
        {"code": "588000", "name": "科创50ETF", "price": 1.21, "pct": None,
         "volume": None, "turnover": None},
        {"code": "512480", "name": "半导体ETF", "price": 1.21, "pct": None,
         "volume": None, "turnover": None},
    ]
    r3 = ew.intraday_check()
    hit3 = [a for a in r3["alerts"] if a["code"] == "588000"]
    check("未跌破不触发", len(hit3) == 0, str(hit3))

    # 场景 C：恰等于盯盘线 1.20 → 触发（<= 口径）
    ew.ds.etf_spot = lambda ttl=30: [
        {"code": "588000", "name": "科创50ETF", "price": 1.20, "pct": None,
         "volume": None, "turnover": None},
        {"code": "512480", "name": "半导体ETF", "price": 1.20, "pct": None,
         "volume": None, "turnover": None},
    ]
    r4 = ew.intraday_check()
    hit4 = [a for a in r4["alerts"] if a["code"] == "588000" and a["kind"] == "📌手动盯盘线触发"]
    check("等于盯盘线也触发（<=）", len(hit4) == 1, str(hit4))

    # ----------------------------- 3. 真实 config 已登记 159311 -----------------------------
    print("[3] 真实配置登记检查")
    real = json.loads(Path(real_cfg_path).read_text(encoding="utf-8"))
    tgt = next((x for x in real["etf"]["pool"] if x["code"] == "159311"), None)
    check("真实 config 159311 已设 1.20 盯盘线",
          bool(tgt) and abs(float(tgt.get("alert_below") or 0) - 1.2) < 1e-9,
          str(tgt))
    check("文案含减半纪律", bool(tgt) and "减一半" in (tgt.get("alert_below_note") or ""))

finally:
    for k, v in zip(("CACHE_DIR", "STATE_FILE"), ORIG[:2]):
        setattr(ew, k, v)
    ew.spot_map = orig_spot_map
    ew.ds.etf_history, ew.ds.effective_trading_date, ew.ds.etf_spot = ORIG[2], ORIG[3], ORIG[4]
    C.CONFIG_FILE = real_cfg_path

print(f"\n共 {len(PASS) + len(FAIL)} 项：PASS={len(PASS)} FAIL={len(FAIL)}")
if FAIL:
    print("失败项：", FAIL)
    sys.exit(1)

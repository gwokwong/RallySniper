"""回归：版本号 + 盘中实时提醒（ETF 行情降级 / 尾盘补扫 / 个股卖出邮件链路）。

覆盖 2026-11-30 这次改动：
1. 版本号接口与 VERSION 文件一致（页面底部展示它）；
2. 腾讯行情源能覆盖场内 ETF（5/1 开头）——原来漏了这两段，
   导致东财限流的 ETF 盘中买卖预警整段静默；
3. ETF 整池无行情时明确告警，而不是「静默无信号」；
4. 14:56 / 14:58 尾盘补扫任务存在且只在交易时段执行；
5. 个股卖出从「命中」到「发出邮件」全链路通。

运行： .venv/bin/python tests/test_regression_20261130_realtime.py
"""
from __future__ import annotations

import sys
from datetime import datetime
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd  # noqa: E402

from app import datasource as ds, etfwatch, sellwatch, version as version_mod  # noqa: E402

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


# ----------------------------- 1. 版本号 -----------------------------
def test_version() -> None:
    print("\n[1] 版本号")
    vf = version_mod.VERSION_FILE
    check("VERSION 文件存在", vf.exists(), str(vf))
    raw = vf.read_text(encoding="utf-8").strip() if vf.exists() else ""
    parts = raw.split(".")
    check("版本号为 x.y.z 三段", len(parts) == 3 and all(p.isdigit() for p in parts), raw)
    info = version_mod.info()
    check("info.version 与文件一致", info["version"] == raw, f"{info['version']} vs {raw}")
    check("info.label 含版本号", raw in info["label"], info["label"])
    check("started_at 可解析", bool(datetime.fromisoformat(info["started_at"])))

    from app import main as api
    r = api.app_version()
    check("/api/version 返回成功", r.get("code") in (200, 0), str(r)[:120])
    data = r.get("data") or {}
    check("/api/version 带 version 字段", data.get("version") == raw, str(data)[:120])
    check("/api/health 也带版本", (api.health().get("data") or {}).get("version", {}).get("version") == raw)


# ----------------------------- 2. 腾讯源覆盖 ETF -----------------------------
def test_tencent_etf_symbol() -> None:
    print("\n[2] 腾讯行情源覆盖场内基金")
    cases = {
        "588000": "sh588000",   # 科创50ETF
        "510300": "sh510300",   # 沪深300ETF
        "512480": "sh512480",
        "515880": "sh515880",
        "159326": "sz159326",   # 电网设备ETF（深市）
        "159915": "sz159915",
        "160632": "sz160632",   # LOF
        "600519": "sh600519",
        "000001": "sz000001",
        "300750": "sz300750",
        "830799": "bj830799",
    }
    for code, want in cases.items():
        got = ds._tx_symbol(code)
        check(f"_tx_symbol({code}) = {want}", got == want, f"得到 {got}")

    # _tencent_spot_df 里构造请求符号的逻辑：捕获实际请求的 url
    captured: dict[str, str] = {}

    class _FakeResp:
        text = ""
        encoding = "gbk"

    def fake_get(url: str, **kwargs):  # noqa: ANN001, ANN003
        captured["url"] = url
        return _FakeResp()

    import requests
    real_get = requests.get
    requests.get = fake_get  # type: ignore[assignment]
    try:
        ds._tencent_spot_df(["588000", "159326", "600519"])
    finally:
        requests.get = real_get  # type: ignore[assignment]
    url = captured.get("url", "")
    check("请求含 sh588000", "sh588000" in url, url)
    check("请求含 sz159326", "sz159326" in url, url)
    check("请求含 sh600519", "sh600519" in url, url)


# ----------------------------- 3. ETF 快照降级 -----------------------------
def test_etf_spot_map() -> None:
    print("\n[3] ETF 快照按码取数（腾讯优先）")
    real = ds.spot_quote_map
    ds.spot_quote_map = lambda codes: {  # type: ignore[assignment]
        "588000": {"name": "科创50ETF", "price": 1.5, "pre_close": 1.4,
                   "change_pct": 7.1, "volume_ratio": 2.0, "turnover": 3.2,
                   "volume": 1e6, "source": "tencent"},
        "159326": {"name": "电网ETF", "price": None},  # 无价应被剔除
    }
    try:
        m = etfwatch.spot_map(["588000", "159326"])
    finally:
        ds.spot_quote_map = real  # type: ignore[assignment]
    check("有价标的保留", "588000" in m)
    check("无价标的剔除", "159326" not in m)
    q = m.get("588000") or {}
    check("pct 字段映射", q.get("pct") == 7.1, str(q.get("pct")))
    check("vr 字段映射", q.get("vr") == 2.0, str(q.get("vr")))
    check("pre_close 字段映射", q.get("pre_close") == 1.4, str(q.get("pre_close")))


# ----------------------------- 4. 整池无行情告警 -----------------------------
def test_no_quote_warn() -> None:
    print("\n[4] 整池无行情告警")
    from app import notifier
    sent: list[str] = []
    real_bc = notifier.broadcast
    notifier.broadcast = lambda ch, title, body, sig=None: (  # type: ignore[assignment]
        sent.append(title), [{"success": True}])[1]
    from app import notifications as _ntf
    real_ntf_add = _ntf.add
    _ntf.add = lambda *a, **k: None  # type: ignore[assignment]
    try:
        etfwatch._intraday_alerted.clear()
        pool = [("588000", "科创50ETF"), ("159326", "电网ETF")]
        etfwatch._warn_if_no_quote(pool, {}, "2026-11-30")
        check("整池空 → 发告警", len(sent) == 1, str(sent))
        etfwatch._warn_if_no_quote(pool, {}, "2026-11-30")
        check("同一天不重复告警", len(sent) == 1, str(sent))
        etfwatch._warn_if_no_quote(pool, {"588000": {"price": 1.5}}, "2026-11-30")
        check("有行情时不告警", len(sent) == 1, str(sent))
    finally:
        notifier.broadcast = real_bc  # type: ignore[assignment]
        _ntf.add = real_ntf_add  # type: ignore[assignment]
        etfwatch._intraday_alerted.clear()


# ----------------------------- 5. ETF 盘中预警能出信号 -----------------------------
def test_etf_intraday_alerts() -> None:
    print("\n[5] ETF 盘中预警产出买卖信号")
    sent: list[str] = []
    from app import notifier
    real_bc, real_spot, real_bars = notifier.broadcast, etfwatch.spot_map, etfwatch._load_bars
    from app.config import AppConfig, NotifierConfig
    real_load = etfwatch.load_config
    test_cfg = AppConfig()
    test_cfg.notification = [NotifierConfig(enabled=True)]
    test_cfg.etf.vwap_enabled = False
    test_cfg.etf.rapid_enabled = False
    test_cfg.etf.spike_enabled = False
    test_cfg.etf.trail_enabled = False
    etfwatch.load_config = lambda: test_cfg
    notifier.broadcast = lambda ch, title, body, sig=None: (  # type: ignore[assignment]
        sent.append(title), [{"success": True}])[1]
    # 隔离站内通知：ETF 预警合并落盘 notifications.json，回归不得污染真实数据。
    from app import notifications as _ntf
    real_ntf_add = _ntf.add
    _ntf.add = lambda *a, **k: None  # type: ignore[assignment]

    # 60 天横盘 1.0，上轨≈1.0；未持仓标的现价 1.2 → 买入预警；持仓标的现价 0.8 → 卖出预警
    dates = pd.date_range("2026-09-01", periods=60, freq="D").strftime("%Y-%m-%d")
    bars = {"588000": pd.DataFrame({"date": dates, "close": [1.0] * 60,
                                    "open": [1.0] * 60, "high": [1.0] * 60,
                                    "low": [1.0] * 60, "volume": [1e6] * 60}),
            "159326": pd.DataFrame({"date": dates, "close": [1.0] * 60,
                                    "open": [1.0] * 60, "high": [1.0] * 60,
                                    "low": [1.0] * 60, "volume": [1e6] * 60})}
    etfwatch.spot_map = lambda *a, **k: {  # type: ignore[assignment]
        "588000": {"code": "588000", "name": "科创50ETF", "price": 1.2,
                   "pre_close": 1.0, "pct": 20.0},
        "159326": {"code": "159326", "name": "电网ETF", "price": 0.8,
                   "pre_close": 1.0, "pct": -20.0},
    }
    etfwatch._load_bars = lambda force=False: bars  # type: ignore[assignment]
    real_held = etfwatch._held_codes
    etfwatch._held_codes = lambda: {"159326"}  # type: ignore[assignment]
    etfwatch._intraday_alerted.clear()
    etfwatch._intraday_date = None
    try:
        r = etfwatch.intraday_check()
        check("两条预警等待合并，不立即发送", len(sent) == 0, str(sent))
        etfwatch._flush_intraday_buffer(etfwatch.load_config(), force=True)
    finally:
        notifier.broadcast = real_bc  # type: ignore[assignment]
        etfwatch.spot_map = real_spot  # type: ignore[assignment]
        etfwatch._load_bars = real_bars  # type: ignore[assignment]
        etfwatch._held_codes = real_held  # type: ignore[assignment]
        _ntf.add = real_ntf_add  # type: ignore[assignment]
        etfwatch.load_config = real_load
        etfwatch._intraday_alerted.clear()
    alerts = r.get("alerts") or []
    kinds = {a["code"]: a["kind"] for a in alerts}
    check("未持仓触及上轨 → 买入预警", kinds.get("588000") == "买入预警", str(kinds))
    check("持仓跌破中轨 → 卖出预警", kinds.get("159326") == "卖出预警", str(kinds))
    check("预警已推送（站内+邮件）", len(sent) == 1 and "ETF 盘中预警" in sent[0], str(sent))


# ----------------------------- 6. 尾盘补扫 -----------------------------
def test_close_window() -> None:
    print("\n[6] 收盘三分钟补扫")
    from app import scheduler
    cron = scheduler._close_window_cron()
    nxt = cron.get_next_fire_time(None, datetime(2026, 11, 30, 14, 50))
    check("下次触发在 14:56", nxt is not None and nxt.strftime("%H:%M") == "14:56",
          str(nxt))
    nxt2 = cron.get_next_fire_time(nxt, datetime(2026, 11, 30, 14, 56, 1))
    check("14:56 之后是 14:58", nxt2 is not None and nxt2.strftime("%H:%M") == "14:58",
          str(nxt2))
    nxt3 = cron.get_next_fire_time(nxt2, datetime(2026, 11, 30, 14, 59))
    check("14:58 之后跳到次日", nxt3 is not None and nxt3.day != 30, str(nxt3))

    # 非交易时段直接返回（不得触发任何扫描）
    calls: list[str] = []
    real_status = ds.market_status
    real_sell, real_pat, real_etf = scheduler._sell_job, scheduler._pattern_job, scheduler._etf_intraday_job
    ds.market_status = lambda *a, **k: {"status": "lunch"}  # type: ignore[assignment]
    scheduler._sell_job = lambda m: calls.append(m)  # type: ignore[assignment]
    scheduler._pattern_job = lambda: calls.append("pattern")  # type: ignore[assignment]
    scheduler._etf_intraday_job = lambda: calls.append("etf")  # type: ignore[assignment]
    try:
        scheduler._close_window_job()
    finally:
        ds.market_status = real_status  # type: ignore[assignment]
        scheduler._sell_job, scheduler._pattern_job = real_sell, real_pat  # type: ignore[assignment]
        scheduler._etf_intraday_job = real_etf  # type: ignore[assignment]
    check("非交易时段不补扫", not calls, str(calls))

    # 交易时段三个子任务都跑
    ds.market_status = lambda *a, **k: {"status": "trading"}  # type: ignore[assignment]
    scheduler._sell_job = lambda m: calls.append(f"sell:{m}")  # type: ignore[assignment]
    scheduler._pattern_job = lambda: calls.append("pattern")  # type: ignore[assignment]
    scheduler._etf_intraday_job = lambda: calls.append("etf")  # type: ignore[assignment]
    try:
        scheduler._close_window_job()
    finally:
        ds.market_status = real_status  # type: ignore[assignment]
        scheduler._sell_job, scheduler._pattern_job = real_sell, real_pat  # type: ignore[assignment]
        scheduler._etf_intraday_job = real_etf  # type: ignore[assignment]
    check("交易时段跑卖出+形态+ETF", calls == ["sell:intraday", "pattern", "etf"], str(calls))


# ----------------------------- 7. 个股卖出 → 邮件 -----------------------------
def test_stock_sell_mail() -> None:
    print("\n[7] 个股卖出命中 → 邮件发出")
    from app import notifier, scheduler
    from app.config import load_config

    cfg = load_config()
    held = [c for c in (cfg.holdings or []) if c]
    if not held:
        check("持仓为空（跳过本组）", True)
        return
    code = held[0]

    # 30 根缓慢上涨日线 + 今日 -9%：命中「盘中急跌」通道
    dates = pd.date_range("2026-10-01", periods=30, freq="D").strftime("%Y-%m-%d")
    closes = [10 + i * 0.1 for i in range(30)]
    hist = pd.DataFrame({
        "date": dates, "open": closes, "close": closes,
        "high": [c * 1.02 for c in closes], "low": [c * 0.98 for c in closes],
        "volume": [1e6] * 30,
        "pct_change": [0.5] * 30,
    })
    real_hist = sellwatch._completed_history
    real_quote = ds.spot_quote_map
    sellwatch._completed_history = lambda c: hist  # type: ignore[assignment]
    ds.spot_quote_map = lambda codes: {  # type: ignore[assignment]
        code: {"price": 10.0, "open": 11.0, "high": 11.0, "low": 9.9,
               "quote_time": "20261214100000", "pre_close": 11.0, "change_pct": -9.0, "volume_ratio": 2.0,
               "volume": 2e6, "turnover": 3.0, "name": "测试股"},
    }
    sent: list[str] = []
    real_bc = notifier.broadcast
    notifier.broadcast = lambda ch, title, body, sig=None: (  # type: ignore[assignment]
        sent.append(title), [{"success": True}])[1]
    # 隔离站内通知：run_sell_alert 会经 notifications.add 落盘真实 notifications.json，
    # 回归不得污染真实数据（2026-12-20）。
    real_notice_add = scheduler.notifications.add
    scheduler.notifications.add = lambda *a, **k: None  # type: ignore[assignment]
    hold = sellwatch.state
    hold.sent_keys.clear()
    hold.sent_date = None
    try:
        res = scheduler.run_sell_alert("intraday")
    finally:
        sellwatch._completed_history = real_hist  # type: ignore[assignment]
        ds.spot_quote_map = real_quote  # type: ignore[assignment]
        notifier.broadcast = real_bc  # type: ignore[assignment]
        scheduler.notifications.add = real_notice_add  # type: ignore[assignment]
        # sent_keys 留给下一段验证「同一天不重复发」
    sigs = res.get("signals") or []
    check("卖出信号命中", len(sigs) >= 1, str(len(sigs)))
    check("邮件已发出", len(sent) >= 1, str(sent))
    check("标题为盘中预警", any("盘中预警" in t for t in sent), str(sent))
    check("返回 pushed_channels>0", int(res.get("pushed_channels") or 0) >= 1,
          str(res.get("pushed_channels")))

    # 同一信号同一天重复扫描不应重复发（去重键生效）
    real_hist = sellwatch._completed_history
    real_quote = ds.spot_quote_map
    sellwatch._completed_history = lambda c: hist  # type: ignore[assignment]
    ds.spot_quote_map = lambda codes: {  # type: ignore[assignment]
        code: {"price": 10.0, "open": 11.0, "high": 11.0, "low": 9.9,
               "quote_time": "20261214100000", "pre_close": 11.0, "change_pct": -9.0, "volume_ratio": 2.0,
               "volume": 2e6, "turnover": 3.0, "name": "测试股"},
    }
    sent2: list[str] = []
    notifier.broadcast = lambda ch, title, body, sig=None: (  # type: ignore[assignment]
        sent2.append(title), [{"success": True}])[1]
    scheduler.notifications.add = lambda *a, **k: None  # type: ignore[assignment]
    try:
        res2 = scheduler.run_sell_alert("intraday")
    finally:
        sellwatch._completed_history = real_hist  # type: ignore[assignment]
        ds.spot_quote_map = real_quote  # type: ignore[assignment]
        notifier.broadcast = real_bc  # type: ignore[assignment]
        scheduler.notifications.add = real_notice_add  # type: ignore[assignment]
        # 注意：这里不能清 sent_keys——去重键就是要在两次扫描之间保留，
        # 清掉等于把「同一天只提醒一次」这条规则从测试里删了
    check("同一天重复扫描不重复发", len(sent2) == 0, str(sent2))
    check("重复扫描无新信号", len(res2.get("signals") or []) == 0, str(res2.get("signals")))
    hold.sent_keys.clear()
    hold.sent_date = None


if __name__ == "__main__":
    test_version()
    test_tencent_etf_symbol()
    test_etf_spot_map()
    test_no_quote_warn()
    test_etf_intraday_alerts()
    test_close_window()
    with patch.object(ds, "datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 12, 14, 10, 0)
        test_stock_sell_mail()
    print(f"\n{'=' * 52}\n通过 {PASS} 项，失败 {FAIL} 项")
    sys.exit(1 if FAIL else 0)

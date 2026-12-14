"""回归测试 2026-11-28：ETF 监控模块（etfwatch）。

契约：不联网、不写真实 data/（CACHE_DIR/STATE_FILE/scanstore 全部打桩到临时目录，
etf_history 打桩返回合成K线），可安全重复运行。运行方式：
    backend/.venv/bin/python tests/test_regression_20261128_etf.py
"""
import json
import shutil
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


def mk_etf(closes, vols=None, n_pad=0):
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
    import app.etfwatch as ew
    import app.config as C
    from app.config import AppConfig

    TMP = Path(tempfile.mkdtemp(prefix="etf_test_"))
    # 合成行情会触发合并预警，禁止读取本机邮件渠道或改写真实配置。
    C.CONFIG_FILE = TMP / "config.json"
    C._config = AppConfig(notification=[])
    ew.notifications.NOTIFY_FILE = TMP / "notifications.json"
    ew.scanstore.DATA = TMP
    ew.signalstore.DATA = TMP / "signals"
    ORIG = (ew.CACHE_DIR, ew.STATE_FILE, ew.ds.etf_history, ew.ds.effective_trading_date, ew.ds.etf_spot)
    orig_spot_map = ew.spot_map
    ew.spot_map = lambda: {x["code"]: x for x in ew.ds.etf_spot()}
    ew.CACHE_DIR = TMP
    ew.STATE_FILE = TMP / "state.json"
    ew.ds.etf_history = lambda code, days=400: mk_etf(
        np.linspace(1.0, 1.2, 80) * (1 + 0.001 * np.sin(np.arange(80) / 3)))
    # 合成K线末日为 2026-03-21（n=80），打桩"今日"让数据新鲜度守卫放行
    ew.ds.effective_trading_date = lambda: {"date": "2026-03-21"}

    try:
        # ----------------------------- 1. refresh + 缓存 -----------------------------
        print("[1] refresh 缓存")
        r = ew.refresh(force=True)
        check("池内全部刷新成功", len(r["ok"]) == len(r and ew._pool_codes()) and not r["fail"], str(r))
        check("缓存文件落盘", len(list(TMP.glob('*.csv'))) >= len(ew._pool_codes()))

        # ----------------------------- 2. squeeze 判定 -----------------------------
        print("[2] squeeze 判定")
        df = ew._load_bars()[ew._pool_codes()[0][0]]
        d = ew.__dict__["mw"]._indicators(df, "588000", "科创50ETF")
        sq_last = ew._squeeze(d, AppConfig().etf, len(d) - 1)
        check("squeeze 返回 bool", isinstance(sq_last, bool))
        # 带宽极小的合成序列应判 squeeze
        flat = mk_etf(np.full(80, 1.0) + np.sin(np.arange(80)) * 0.0005)
        d_flat = ew.__dict__["mw"]._indicators(flat, "588000", "科创50ETF")
        check("窄幅序列判定 squeeze=True", ew._squeeze(d_flat, AppConfig().etf, len(d_flat) - 1) is True)

        # ----------------------------- 3. scan 端到端（合成无突破 → 0信号但状态正常）-----------------------------
        print("[3] scan 端到端")
        s = ew.scan(push=False)
        check("scan success", s.get("success") is True)
        check("tier_factor ∈ {1.0, 0.25}", s.get("tier_factor") in (1.0, 0.25), str(s.get("tier_factor")))
        check("纸面状态文件生成", (TMP / "state.json").exists())

        # ----------------------------- 4. 买入/卖出状态翻转 -----------------------------
        print("[4] 纸面持仓状态翻转")
        # 直接种状态：构造突破场景验证翻转逻辑
        code0 = ew._pool_codes()[0][0]
        closes = np.concatenate([np.full(60, 1.0), np.linspace(1.0, 1.10, 20)])
        ew.ds.etf_history = lambda code, days=400: mk_etf(closes)
        ew.refresh(force=True)
        ew.invalidate()
        s2 = ew.scan(push=False)
        st = ew._load_state()
        # 上恒定带宽极小→squeeze，末段抬升+量不变→量比<1.2 可能只出 watch；两类都算"有输出"
        check("趋势抬升场景产生信号或无异常", s2.get("success") is True)
        # 手动验证卖出翻转：直接置状态后跑中轨跌破场景
        ew._persist_state({code0: {"in_position": True, "entry_date": "2026-01-01",
                                   "entry_price": 9.99, "life_line": 9.0}})
        falling = mk_etf(np.concatenate([np.linspace(1.0, 1.2, 70), np.linspace(1.2, 1.0, 10)]))
        ew.ds.etf_history = lambda code, days=400: falling
        ew.refresh(force=True)
        ew.invalidate()
        s3 = ew.scan(push=False)
        sells = [x for x in s3.get("signals", []) if x["code"] == code0 and x["direction"] == "down"]
        st2 = ew._load_state()
        check("跌回中轨产生卖出信号", len(sells) >= 1, f"sells={len(sells)}")
        check("卖出后纸面状态翻空", st2.get(code0, {}).get("in_position") is False)
        # 情绪冰点：深跌场景（z20≤-1.5 ∧ 5日≤-4%）应触发防抄底提醒（watch 级，非买入）
        freeze_sigs = [x for x in s3.get("signals", [])
                       if x["strategy"] == "情绪冰点" and x["stage"] == "watch"]
        check("深跌场景触发情绪冰点提醒", len(freeze_sigs) >= 1, f"freeze={len(freeze_sigs)}")
        check("冰点提醒非买入信号", all("勿抄底" in x["stage_label"] for x in freeze_sigs))
        # 平稳场景不应误报冰点
        flat2 = mk_etf(np.linspace(1.0, 1.05, 80))
        ew.ds.etf_history = lambda code, days=400: flat2
        ew.refresh(force=True)
        ew.invalidate()
        s4 = ew.scan(push=False)
        fz = [x for x in s4.get("signals", []) if x["strategy"] == "情绪冰点"]
        check("平稳场景不误报冰点", len(fz) == 0, f"freeze={len(fz)}")

        # ----------------------------- 5. 池子增删 -----------------------------
        print("[5] 池子增删")
        a = ew.pool_add("510300", "沪深300ETF")
        check("pool_add 成功", a["success"] is True)
        check("池子含新标的", any(it.code == "510300" for it in C.load_config().etf.pool))
        r2 = ew.pool_remove("510300")
        check("pool_remove 成功", r2["success"] is True)
        check("池子恢复", all(it.code != "510300" for it in C.load_config().etf.pool))
        dup = ew.pool_add("588000")
        check("重复添加被拒", dup["success"] is False)

        # ----------------------------- 6. 搜索与热榜打桩 -----------------------------
        print("[6] 搜索过滤")
        ew.ds.etf_universe = lambda: [{"code": "588000", "name": "科创50ETF", "price": 1.0, "pct": 1.0, "volume": 1},
                                      {"code": "512480", "name": "半导体ETF", "price": 1.0, "pct": 2.0, "volume": 1}]
        hits = ew.search_universe("半导体")
        check("按名称搜索", len(hits) == 1 and hits[0]["code"] == "512480")
        hits2 = ew.search_universe("588")
        check("按代码搜索", len(hits2) == 1 and hits2[0]["code"] == "588000")

        # ----------------------------- 6b. 盘中预警层 -----------------------------
        print("[6b] intraday_check 盘中预警")
        # 深跌场景：现价跌回中轨下方 → 持仓状态应触发卖出预警
        falling = mk_etf(np.concatenate([np.linspace(1.0, 1.2, 70), np.linspace(1.2, 1.0, 10)]))
        ew.ds.etf_history = lambda code, days=400: falling
        ew.ds.etf_spot = lambda ttl=30: [{"code": c, "name": n, "price": 0.99, "pct": None,
                                          "volume": None, "turnover": None}
                                         for c, n in ew._pool_codes()]  # 现价0.99 < 中轨
        ew.refresh(force=True)
        ew.invalidate()
        ew._persist_state({ew._pool_codes()[0][0]: {"in_position": True, "entry_price": 1.15}})
        r = ew.intraday_check()
        sells = [a for a in r["alerts"] if a["direction"] == "down"]
        check("持仓跌破中轨 → 卖出预警", len(sells) >= 1, f"alerts={len(r['alerts'])}")
        r2 = ew.intraday_check()
        sells2 = [a for a in r2["alerts"] if a["direction"] == "down"]
        check("同日同标的去重（第二次不重复）", len(sells2) == 0, f"sells2={len(sells2)}")
        # 逼近突破位 → 买入预警（空仓 + 现价接近上轨）
        rising = mk_etf(np.linspace(1.0, 1.3, 80))
        ew.ds.etf_history = lambda code, days=400: rising
        ew.ds.etf_spot = lambda ttl=30: [{"code": c, "name": n, "price": 1.33, "pct": None,
                                          "volume": None, "turnover": None}
                                         for c, n in ew._pool_codes()]  # 现价1.33 ≥ 上轨
        ew.refresh(force=True)
        ew.invalidate()
        ew._persist_state({})
        r3 = ew.intraday_check()
        buys = [a for a in r3["alerts"] if a["direction"] == "up"]
        check("触及突破位 → 买入预警", len(buys) >= 1, f"alerts={len(r3['alerts'])}")
        ew.ds.effective_trading_date = ORIG[3]  # 恢复真实日期（后续断言用）

        # ----------------------------- 6c. L1 启动两级提醒链 -----------------------------
        print("[6c] L1 启动日 → 次日追入窗口/假突破")
        import app.replay as _rp
        ORIG_TD = _rp.trading_dates
        # 持仓与本用例无关：真实配置里 588000 是手工登记的 etf_holdings，
        # 而 L1 pending 只在「未持仓」时落状态（已持仓不需要追入窗口）。
        # 不打桩就会依赖用户当前持仓，换个账户跑就 KeyError（脆弱依赖）。
        ORIG_HELD = ew._held_codes
        ew._held_codes = lambda: set()
        _rp.trading_dates = lambda: ["2026-03-20", "2026-03-21", "2026-03-23"]
        try:
            # L1 日：末日放量+5.5% 收在20日新高（一字式 high=close 保证新高判定）
            closes_l = np.linspace(1.0, 1.28, 79)
            closes_l = np.concatenate([closes_l, [closes_l[-1] * 1.055]])
            fr = mk_etf(closes_l, vols=np.concatenate([np.full(79, 1e5), [4e5]]))
            fr.loc[fr.index[-1], "high"] = closes_l[-1]
            ew.ds.etf_history = lambda code, days=400: fr
            ew.ds.effective_trading_date = lambda *a, **k: {"date": "20260321"}
            ew.refresh(force=True); ew.invalidate()
            sc = ew.scan(push=False)
            l1 = [x for x in sc["signals"] if x["strategy"] == "启动日·L1"]
            check("L1 启动日 watch 信号", len(l1) >= 1, f"signals={len(sc['signals'])}")
            st0 = ew._load_state()[ew._pool_codes()[0][0]]
            check("launch_pending 落状态", st0.get("launch_pending", {}).get("date") == "2026-03-21"
                  and st0["launch_pending"]["ref_price"] > 0)
            # 次日高开 +2%：追入窗口
            ew.ds.effective_trading_date = lambda *a, **k: {"date": "20260323"}
            ref = st0["launch_pending"]["ref_price"]
            ew.ds.etf_spot = lambda ttl=30: [{"code": c, "name": n, "price": ref * 1.02, "open": ref * 1.02, "pre_close": ref, "pct": None,
                                              "volume": None, "turnover": None} for c, n in ew._pool_codes()]
            r1 = ew.intraday_check()
            go = [a for a in r1["alerts"] if "追入窗口" in a["kind"]]
            check("次日高开≥1% → 追入窗口提醒", len(go) >= 1, f"alerts={len(r1['alerts'])}")
            r2 = ew.intraday_check()
            go2 = [a for a in r2["alerts"] if "追入窗口" in a["kind"]]
            check("追入窗口当日去重", len(go2) == 0)
            # 次日低开 -2%：假突破
            ew._intraday_alerted.clear()
            ew._persist_state({ew._pool_codes()[0][0]: {"launch_pending": {"date": "2026-03-21",
                                "ref_price": ref, "consumed": False}}})
            ew.ds.etf_spot = lambda ttl=30: [{"code": c, "name": n, "price": ref * 0.98, "open": ref * 0.98, "pre_close": ref, "pct": None,
                                              "volume": None, "turnover": None} for c, n in ew._pool_codes()]
            r3 = ew.intraday_check()
            no = [a for a in r3["alerts"] if "假突破" in a["kind"]]
            check("次日低开≤-1% → 假突破提醒", len(no) >= 1, f"alerts={len(r3['alerts'])}")
            # 过期 pending 不消费
            ew._intraday_alerted.clear()
            ew._persist_state({ew._pool_codes()[0][0]: {"launch_pending": {"date": "2026-03-10",
                                "ref_price": ref, "consumed": False}}})
            r4 = ew.intraday_check()
            old = [a for a in r4["alerts"] if "追入窗口" in a["kind"] or "假突破" in a["kind"]]
            check("过期 pending 不触发", len(old) == 0)
        finally:
            _rp.trading_dates = ORIG_TD
            ew._held_codes = ORIG_HELD
            ew._intraday_alerted.clear()

        # ----------------------------- 6d. 分时均线（VWAP）防线 -----------------------------
        print("[6d] VWAP 分时均线攻防")
        ORIG_VWAP = ew.ds.etf_minute_vwap
        ORIG_HELD = ew._held_codes
        ew._held_codes = lambda: {ew._pool_codes()[0][0]}  # 持仓打桩：code0 视为持有（脱离真实配置）
        base_vwap = 1.05  # 合成K线序列的均价附近
        ew.ds.etf_minute_vwap = lambda code, ttl=60: {"vwap": base_vwap, "bars": 48, "date": "2026-03-21"}
        ew.ds.effective_trading_date = lambda *a, **k: {"date": "20260323"}
        ew._vwap_side.clear()
        try:
            # 现价高于VWAP → 记 side=above（首次不告警）
            ew.ds.etf_spot = lambda ttl=30: [{"code": c, "name": n, "price": base_vwap * 1.01,
                                              "pct": None, "volume": None, "turnover": None}
                                             for c, n in ew._pool_codes()]
            r1 = ew.intraday_check()
            check("首次观察不告警", not [a for a in r1["alerts"] if "分时均线" in a["kind"]])
            # 跌破 VWAP×0.998 → 失守告警
            ew.ds.etf_spot = lambda ttl=30: [{"code": c, "name": n, "price": base_vwap * 0.99,
                                              "pct": None, "volume": None, "turnover": None}
                                             for c, n in ew._pool_codes()]
            ew._intraday_alerted.discard(f"{ew._pool_codes()[0][0]}:vwap_below")
            r2 = ew.intraday_check()
            lost = [a for a in r2["alerts"] if "分时均线失守" in a["kind"]]
            check("跌破分时均线 → 失守告警", len(lost) >= 1, f"alerts={len(r2['alerts'])}")
            # 收复 → 收复告警
            ew.ds.etf_spot = lambda ttl=30: [{"code": c, "name": n, "price": base_vwap * 1.01,
                                              "pct": None, "volume": None, "turnover": None}
                                             for c, n in ew._pool_codes()]
            r3 = ew.intraday_check()
            rec = [a for a in r3["alerts"] if "分时均线收复" in a["kind"]]
            check("收复分时均线 → 收复告警", len(rec) >= 1, f"alerts={len(r3['alerts'])}")
            # 浮盈回撤兑现：冲高(+5.7%)后回落≥2% → 🎯提醒（trail 每日一次）
            ew._intraday_alerted.discard(f"{ew._pool_codes()[0][0]}:trail")
            ew._intraday_peak.clear()
            # 换平坦K线序列：昨收≈base_vwap，峰值/回撤百分比可控
            flat = np.full(80, base_vwap) + np.sin(np.arange(80)) * 0.002
            ew.ds.etf_history = lambda code, days=400: pd.DataFrame(
                {"date": pd.date_range("2026-01-01", periods=80).strftime("%Y-%m-%d"),
                 "open": flat, "close": flat, "high": flat * 1.001, "low": flat * 0.999,
                 "volume": np.full(80, 1e5), "pct_change": np.concatenate([[0.], np.diff(flat) / flat[:-1] * 100])})
            ew.refresh(force=True); ew.invalidate()
            def spot_at(px):
                return lambda ttl=30: [{"code": c, "name": n, "price": px, "pct": None,
                                        "volume": None, "turnover": None} for c, n in ew._pool_codes()]
            # r5: 冲高 +5.7%（建立峰值 1.1100）
            ew.ds.etf_spot = spot_at(base_vwap * 1.057)
            ew.intraday_check()
            # r6: 回落 2.25%（自峰值）→ trail 触发
            ew.ds.etf_spot = spot_at(base_vwap * 1.0323)
            r6 = ew.intraday_check()
            trail = [a for a in r6["alerts"] if "兑现提醒" in a["kind"]]
            check("冲高后回落≥2% → 兑现提醒", len(trail) >= 1, f"alerts={len(r6['alerts'])}")
            # r7: 去重
            r7 = ew.intraday_check()
            trail2 = [a for a in r7["alerts"] if "兑现提醒" in a["kind"]]
            check("兑现提醒当日去重", len(trail2) == 0)
        finally:
            ew.ds.etf_minute_vwap = ORIG_VWAP
            ew._held_codes = ORIG_HELD
            ew._vwap_side.clear()
            ew._intraday_peak.clear()

        # ----------------------------- 7. 配置默认值 -----------------------------
        print("[7] 配置默认值")
        ec = AppConfig().etf
        check("squeeze_enabled 默认 True（回测唯一稳健）", ec.squeeze_enabled is True)
        check("trend/rotation/ignition 默认关", ec.trend_enabled is False and ec.rotation_enabled is False
              and ec.ignition_link_enabled is False)
        check("refresh 15:12 / scan 15:20", ec.refresh_time == "15:12" and ec.scan_time == "15:20")
        check("safe_asset 默认 cash", ec.safe_asset == "cash")
        check("freeze_note_enabled 默认 True", ec.freeze_note_enabled is True)
        check("intraday_enabled 默认 True / 间隔1分钟(实时化)", ec.intraday_enabled is True
              and ec.intraday_interval_minutes == 1)
        check("freeze 阈值默认 -1.5/-4", ec.freeze_z == -1.5 and ec.freeze_r5 == -4.0)
        check("vwap_enabled 默认 True / 缓冲0.2%", ec.vwap_enabled is True and ec.vwap_buffer_pct == 0.2)
        check("trail/spike/rapid 默认开", ec.trail_enabled and ec.spike_enabled and ec.rapid_enabled)
        migrated = C._migrate({})
        check("旧配置迁移自动补齐 etf 字段", AppConfig.model_validate(migrated).etf.enabled is True)

    finally:
        ew.CACHE_DIR, ew.STATE_FILE = ORIG[0], ORIG[1]
        ew.spot_map = orig_spot_map
        ew.ds.etf_history, ew.ds.effective_trading_date, ew.ds.etf_spot = ORIG[2], ORIG[3], ORIG[4]
        shutil.rmtree(TMP, ignore_errors=True)

finally:
    print()

print(f"\n===== 通过 {len(PASS)} / {len(PASS) + len(FAIL)} =====")
sys.exit(1 if FAIL else 0)

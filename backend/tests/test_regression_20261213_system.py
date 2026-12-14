"""系统调用链复核：真实日期口径、收益闭环、回放隔离与提醒重试。"""
from contextlib import ExitStack, redirect_stdout
from datetime import datetime
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, datasource as ds, market_scan as ms, replay as rp
from app import scheduler as sch, sellwatch as sw, signalstore as ss
from app import patternwatch as pw, notifications, notifier, lanban, tdxwatch
from app import etfwatch as ew


def bars(n=80):
    c = np.ones(n) * 10
    return pd.DataFrame({"date": pd.bdate_range(end="2026-12-10", periods=n).strftime("%Y-%m-%d"),
                         "open": c, "close": c, "high": c, "low": c * .98,
                         "volume": np.ones(n) * 1e6, "pct_change": np.zeros(n)})


class Clock(datetime):
    minute = 0

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 11, 10, cls.minute)


class SystemRegression(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.cfg = config.AppConfig()
        self.cfg.notification = []
        Clock.minute = 0
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(config, "_config", self.cfg))
        self.stack.enter_context(patch.object(config, "CONFIG_FILE", self.path / "config.json"))
        self.stack.enter_context(patch.object(ss, "DATA", self.path / "signals"))
        self.stack.enter_context(patch.object(ds, "effective_trading_date", return_value={
            "date": "20261211", "label": "测试", "market_label": "交易中", "is_closed": False}))

    def test_live_gates_use_last_date_before_session(self):
        ds.effective_trading_date.return_value["previous_date"] = "20261210"
        self.cfg.market_regime.enabled = False
        self.cfg.market_regime.ignition_min_breadth = 0
        for kind in ("bomb", "momentum"):
            for calendar in (["2026-12-10"], ["2026-12-10", "2026-12-11"]):
                with self.subTest(kind=kind, calendar=calendar), ExitStack() as st:
                    self.cfg.market_regime.ignition_bomb_gate_enabled = kind == "bomb"
                    self.cfg.market_regime.momentum_dead_zone_enabled = kind == "momentum"
                    st.enter_context(patch.object(ms, "effective_config", lambda: self.cfg.model_copy(deep=True)))
                    st.enter_context(patch.object(ds, "market_regime", return_value={"bull": True, "degraded": False}))
                    st.enter_context(patch.object(ds, "ignition_premium", return_value={"median": 4, "degraded": False, "n": 20}))
                    reached = st.enter_context(patch.object(ds, "limit_up_pool_codes", return_value=([], {}, {})))
                    st.enter_context(patch.object(ds, "limit_up_pool_detail", return_value=[{}] * 100))
                    st.enter_context(patch.object(rp, "trading_dates", return_value=calendar))
                    st.enter_context(patch.object(rp, "market_sentiment", return_value={"2026-12-10": {"bomb_rate": 90}}))
                    st.enter_context(patch.object(rp, "market_momentum", return_value={"2026-12-10": -2}))
                    result = ms.scan_market()
                    self.assertTrue(result.get("paused_by_ignition"))
                    reached.assert_not_called()

    def test_scheduled_signal_eval_uses_copy_of_stock_bars(self):
        stock = {"600001": bars()}
        out = io.StringIO()
        with patch.object(ds, "market_status", return_value={"status": "after_hours"}), \
             patch.object(sch.scanstore, "claim_once", return_value=True), \
             patch.object(rp, "_load_bars", return_value=stock), \
             patch.object(sch.etfwatch, "_load_bars", return_value={"588000": bars()}), \
             patch.object(ss, "resolve_pending", return_value={"resolved_new": 0, "pending": 0, "no_data": 0, "pruned_files": 0}) as resolve, \
             redirect_stdout(out):
            sch._signal_eval_job()
        resolve.assert_called_once()
        self.assertNotIn("588000", stock)
        self.assertIn("588000", resolve.call_args.kwargs["bars"])

    def test_compact_signal_date_resolves_and_partial_t1_is_visible(self):
        row = {"code": "600001", "strategy": "测试", "stage": "trigger", "price": 10}
        self.assertEqual(ss.record_batch([row], "test"), 1)
        df = bars(2)
        df["date"] = ["2026-12-11", "2026-12-14"]
        df.loc[1, "close"] = 11
        ss.resolve_pending({"600001": df})
        item = ss.list_signals()[0]
        self.assertEqual(item["tdate"], "2026-12-11")
        self.assertEqual(item["outcome"]["r_t1"], 10)
        self.assertEqual(ss.summary()["horizons"]["t1"]["n"], 1)
        self.assertEqual(ss.summary()["horizons"]["t10"]["n"], 0)

    def test_legacy_no_data_record_recovers_without_duplicate(self):
        ss.DATA.mkdir()
        sig = {"id": "20261211:600001:测试:up", "tdate": "20261211", "code": "600001",
               "strategy": "测试", "direction": "up", "outcome": {"status": "no_data", "attempts": 5}}
        (ss.DATA / "20261211.json").write_text(json.dumps({"tdate": "20261211", "signals": {sig["id"]: sig}}))
        df = bars(12)
        df["date"] = pd.bdate_range("2026-12-11", periods=12).strftime("%Y-%m-%d")
        ss.resolve_pending({"600001": df})
        ss.record_batch([{"code": "600001", "strategy": "测试", "stage": "trigger"}], "test", "2026-12-11")
        result = ss.list_signals()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["outcome"]["status"], "resolved")

    def test_sell_history_excludes_current_bar_after_close_too(self):
        df = bars()
        df.loc[len(df)-1, "date"] = "2026-12-11"
        with patch.object(ds, "stock_history", return_value=df), \
             patch.object(ds, "effective_trading_date", return_value={"date": "20261211", "is_closed": True}):
            self.assertEqual(len(sw._completed_history("600001")), len(df)-1)

    def test_replay_does_not_replace_live_history_reader(self):
        self.cfg.market_regime.ignition_enabled = False
        self.cfg.market_regime.ignition_min_breadth = 0
        self.cfg.market_regime.momentum_dead_zone_enabled = False
        self.cfg.market_filter.vp_combo_filter_enabled = False
        self.cfg.market_filter.a_kill_skip_enabled = False
        self.cfg.market_filter.turnover_max = 0
        frame = bars()
        frame.loc[65, ["pct_change", "close", "high"]] = [10, 11, 11]
        dates = frame.date.tolist()
        reader = sw._completed_history
        seen = []
        def evaluate(*args, **kwargs):
            seen.append(sw._completed_history is reader and kwargs.get("history") is not None)
            return []
        with patch.object(rp, "REPLAY_DIR", self.path / "replay"), \
             patch.object(rp, "effective_config", return_value=self.cfg), \
             patch.object(rp, "_load_bars", return_value={"600001": frame}), \
             patch.object(rp, "_bars", {"600001": frame}), \
             patch.object(rp, "_dlists", {"600001": dates}), \
             patch.object(rp, "trading_dates", return_value=dates), \
             patch.object(ds, "stock_code_names", return_value={"600001": "测试"}), \
             patch.object(rp.mw, "_strategy_wash_reversal", return_value={"hit": True, "stage": "trigger", "strength": 8}), \
             patch.object(sw, "_evaluate", side_effect=evaluate):
            rp.replay(dates[65])
        self.assertTrue(seen)
        self.assertTrue(all(seen))
        self.assertIs(sw._completed_history, reader)

    def test_replay_empty_cache_returns_structured_error(self):
        with patch.object(rp, "trading_dates", return_value=[]):
            self.assertFalse(rp.replay("2026-12-11")["success"])

    def test_replay_missing_pool_does_not_format_none_as_number(self):
        with patch.object(rp, "trading_dates", return_value=["2026-12-10", "2026-12-11"]), \
             patch.object(rp, "_load_bars", return_value={}), \
             patch.object(rp, "lu_codes_on", return_value=[]), \
             patch.object(ds, "stock_code_names", return_value={}), \
             patch.object(rp, "effective_config", return_value=self.cfg), \
             patch.object(rp, "REPLAY_DIR", self.path / "empty_replay"):
            result = rp.replay("2026-12-11")
        self.assertEqual(result["signals"], [])
        self.assertIn("样本不足", result["blocked_reason"])

    def test_fast_lanban_constructs_signal_and_failed_notice_can_retry(self):
        for obj, attr, value in (
            (ds, "datetime", Clock), (pw, "datetime", Clock), (pw.state, "date", "20261211"),
            (pw.state, "prepared", True), (pw.state, "rev_candidates", set()),
            (pw.state, "alerted", set()), (pw.state, "day_alerts", 0),
            (ds, "market_status", lambda: {"status": "trading"}),
            (tdxwatch, "latest_signals", lambda *a: {"signals": {}}),
            (rp, "trading_dates", lambda: ["2026-12-10"]),
            (rp, "lu_codes_on", lambda d: []),
            (lanban, "candidates", lambda: {"candidates": [{"code": "600001", "name": "测试", "relay_px": 11, "limit_px": 10,
                                                         "streak": 2, "t1_close": 10, "vol_ratio_1d": 2}]}),
            (ds, "spot_quote_map", lambda codes: {"600001": {"name": "测试", "price": 11, "open": 10,
                                                          "pre_close": 10, "quote_time": "20261211100000",
                                                          "change_pct": 10, "volume_ratio": 2}}),
        ):
            self.stack.enter_context(patch.object(obj, attr, value))
        with patch.object(notifications, "add", side_effect=RuntimeError("临时失败")):
            with self.assertRaises(RuntimeError):
                pw.poll_fast()
        self.assertNotIn("600001:lanban", pw.state.alerted)
        with patch.object(notifications, "add"):
            result = pw.poll_fast()
        self.assertEqual(result["new"][0]["name"], "测试")
        self.assertIn("600001:lanban", pw.state.alerted)

    def etf_setup(self, state, quote, held=True):
        self.cfg.etf.pool = [config.EtfItem(code="588000", name="测试ETF", alert_below=10)]
        self.cfg.etf.vwap_enabled = False
        self.cfg.etf.trail_enabled = False
        self.cfg.etf.spike_enabled = False
        self.cfg.etf.rapid_enabled = False
        for obj, attr, value in (
            (ew, "datetime", Clock), (ew, "_intraday_date", None), (ew, "_intraday_alerted", set()),
            (ew, "_intraday_peak", {}), (ew, "_alert_buffer", []), (ew, "_buffer_since", None),
            (ew, "_buffer_delivery", set()), (ew, "_buffer_batch", []),
            (ew, "_load_bars", lambda: {"588000": bars()}),
            (ew, "_load_state", lambda: state), (ew, "_persist_state", lambda s: None),
            (ew, "_held_codes", lambda: {"588000"} if held else set()),
            (ew, "_pool_codes", lambda: [("588000", "测试ETF")]),
            (ew, "spot_map", lambda: {"588000": quote}),
            (ew, "push_notify_enabled", lambda cfg: True),
            (rp, "trading_dates", lambda: ["2026-12-10"]),
            (notifications, "add", unittest.mock.Mock()),
        ):
            self.stack.enter_context(patch.object(obj, attr, value))

    def test_single_etf_alert_flushes_on_later_quiet_poll(self):
        self.etf_setup({"588000": {"in_position": True}}, {"price": 10, "pct": 0})
        first = ew.intraday_check()
        self.assertEqual(len(first["alerts"]), 1)
        Clock.minute = 20
        second = ew.intraday_check()
        self.assertEqual(second["alerts"], [])
        self.assertEqual(notifications.add.call_count, 1)
        self.assertEqual(ew._alert_buffer, [])

    def test_etf_l1_uses_open_not_intraday_rebound(self):
        state = {"588000": {"launch_pending": {"date": "2026-12-10", "ref_price": 10, "consumed": False}}}
        self.etf_setup(state, {"price": 10.2, "open": 9.8, "pre_close": 10, "pct": 2}, held=False)
        self.cfg.etf.pool = []
        alerts = ew.intraday_check()["alerts"]
        self.assertTrue(any("勿接" in a["kind"] for a in alerts))
        self.assertFalse(any("追入" in a["kind"] for a in alerts))

    def test_etf_l1_missing_open_does_not_invent_high_open(self):
        state = {"588000": {"launch_pending": {"date": "2026-12-10", "ref_price": 10, "consumed": False}}}
        self.etf_setup(state, {"price": 10.2, "pct": 2}, held=False)
        self.cfg.etf.pool = []
        alerts = ew.intraday_check()["alerts"]
        self.assertFalse(any("追入" in a["kind"] or "勿接" in a["kind"] for a in alerts))

    def test_etf_spot_fills_open_when_main_source_omits_it(self):
        with patch.object(ds, "etf_spot", return_value=[{"code": "588000", "price": 10.2}]), \
             patch.object(ds, "spot_quote_map", return_value={"588000": {"price": 10.2, "open": 9.8, "pre_close": 10}}), \
             patch.object(ew, "_EM_SPOT_FAIL_UNTIL", 0):
            result = ew.spot_map(["588000"])
        self.assertEqual(result["588000"]["open"], 9.8)

    def test_etf_failed_channel_retries_without_repeating_site(self):
        self.cfg.notification = [config.NotifierConfig(id="mail", enabled=True)]
        self.etf_setup({"588000": {"in_position": True}}, {"price": 10, "pct": 0})
        ew.intraday_check()
        Clock.minute = 20
        with patch.object(notifier, "broadcast", side_effect=[[{"success": False}], [{"success": True}]]) as email:
            ew.intraday_check()
            ew.intraday_check()
        self.assertEqual(email.call_count, 2)
        self.assertEqual(notifications.add.call_count, 1)
        self.assertEqual(ew._alert_buffer, [])


if __name__ == "__main__":
    unittest.main()

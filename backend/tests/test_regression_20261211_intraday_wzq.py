"""昨日断板/炸板盘中转强：事件顺序、真实时间、执行边界和集成回归。"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))
from app import config as conf, datasource as ds, intraday_wzq as wz, main as api
from app import notifications, notifier, replay, scheduler


class Clock(datetime):
    current = datetime(2026, 12, 11, 10, 0, tzinfo=wz.SH)

    @classmethod
    def now(cls, tz=None):
        return cls.current


def candidate():
    return {"code": "600001", "name": "测试", "background": "连板断板",
            "reference_close": 10., "reference_low": 9.5,
            "stage": "waiting", "samples": [], "notified": [], "note": "等待"}


def sequence():
    start = datetime(2026, 12, 11, 10, 0, tzinfo=wz.SH)
    amount = 1e6
    result = []
    high = 9.9
    for i, price in enumerate([9.75, 9.8, 9.85, 10.01, 10.03, 10.04]):
        if i:
            amount += 45000 if i < 4 else 90000
        high = max(high, price)
        now = start + timedelta(seconds=45 * i)
        result.append({"price": price, "open": 9.9, "pre_close": 10., "high": high,
                       "low": 9.7, "volume": amount / 9.9 / 100,
                       "amount": amount, "vwap": 9.9, "ts": now.timestamp(),
                       "quote_time": now.isoformat(timespec="seconds")})
    return result


def quote(sample):
    return {k: v for k, v in sample.items() if k not in ("ts", "vwap", "quote_time")} | {
        "source": "tencent", "quote_time": datetime.fromtimestamp(sample["ts"], wz.SH).strftime("%Y%m%d%H%M%S")}


class TestIntradayWzq(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="intraday_wzq_test_")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.cfg = conf.AppConfig()
        self.cfg.notification = []
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(wz, "DATA", self.directory))
        self.stack.enter_context(patch.object(wz, "datetime", Clock))
        self.stack.enter_context(patch.object(wz, "load_config", lambda: self.cfg))
        Clock.current = datetime(2026, 12, 11, 10, 0, tzinfo=wz.SH)

    def test_sequential_confirmation_only_after_new_quote_and_volume(self):
        item = candidate()
        stages = []
        for sample in sequence():
            wz._advance(item, sample, "")
            stages.append(item["stage"])
        self.assertEqual(stages, ["weak", "weak", "weak", "reclaimed", "pending", "confirmed"])
        self.assertEqual(item["trigger_price"], 10.04)
        self.assertLessEqual(item["max_buy"], 10.03 * 1.005 + .001)

    def test_strong_from_open_cannot_skip_weak(self):
        item = candidate()
        for sample in sequence():
            sample["price"] = sample["high"] = 10.2
            wz._advance(item, sample, "")
        self.assertEqual(item["stage"], "waiting")

    def test_initial_day_low_does_not_prove_observed_weakness(self):
        sample = sequence()[-1]
        sample["low"] = 9.6
        item = candidate()
        wz._advance(item, sample, "")
        self.assertEqual(item["stage"], "waiting")

    def test_breakout_without_acceleration_not_confirmed(self):
        item = candidate()
        for i, sample in enumerate(sequence()):
            sample["amount"] = 1e6 + i * 45000
            wz._advance(item, sample, "")
        self.assertEqual(item["stage"], "reclaimed")

    def test_repeated_timestamp_does_not_confirm(self):
        item = candidate()
        samples = sequence()
        for sample in samples[:-1]:
            wz._advance(item, sample, "")
        self.assertEqual(item["stage"], "pending")
        for _ in range(4):
            wz._advance(item, samples[-2], "")
        self.assertEqual(item["stage"], "pending")

    def test_confirmation_must_wait_45_seconds(self):
        item = candidate()
        samples = sequence()
        for sample in samples[:-1]:
            wz._advance(item, sample, "")
        sample = samples[-1] | {"ts": samples[-2]["ts"] + 20}
        wz._advance(item, sample, "")
        self.assertEqual(item["stage"], "pending")

    def test_fall_back_before_confirmation_cancels_breakout(self):
        item = candidate()
        for sample in sequence()[:-1]:
            wz._advance(item, sample, "")
        sample = sequence()[-1] | {"price": 10.01}
        wz._advance(item, sample, "")
        self.assertEqual(item["stage"], "reclaimed")

    def test_confirmation_respects_market_gate(self):
        item = candidate()
        for sample in sequence()[:-1]:
            wz._advance(item, sample, "")
        wz._advance(item, sequence()[-1], "昨日动量位于死区")
        self.assertNotEqual(item["stage"], "confirmed")

    def test_quote_gap_restarts_confirmation(self):
        item = candidate()
        for sample in sequence()[:-1]:
            wz._advance(item, sample, "")
        sample = sequence()[-1] | {"ts": sequence()[-2]["ts"] + 121}
        wz._advance(item, sample, "")
        self.assertNotEqual(item["stage"], "confirmed")
        self.assertEqual(len(item["samples"]), 1)

    def test_confirmation_does_not_chase_large_jump(self):
        item = candidate()
        for sample in sequence()[:-1]:
            wz._advance(item, sample, "")
        wz._advance(item, sequence()[-1] | {"price": 10.15}, "")
        self.assertNotEqual(item["stage"], "confirmed")

    def test_confirmed_candidate_invalidates_or_expires_above_cap(self):
        for price, expected in [(9.99, "invalid"), (10.2, "chased")]:
            item = candidate()
            for sample in sequence():
                wz._advance(item, sample, "")
            sample = sequence()[-1] | {"price": price, "ts": sequence()[-1]["ts"] + 45}
            wz._advance(item, sample, "")
            self.assertEqual(item["stage"], expected)

    def test_price_scale_maps_yesterday_low_to_current_preclose(self):
        item = candidate() | {"reference_close": 5., "reference_low": 4.75}
        wz._advance(item, sequence()[0], "")
        self.assertEqual(item["stop"], 9.5)

    def test_quote_validation_rejects_stale_future_missing_time_and_wrong_units(self):
        sample = sequence()[0]
        q = quote(sample)
        now = datetime.fromtimestamp(sample["ts"], wz.SH)
        self.assertEqual(wz._sample(q, now)["vwap"], 9.9)
        for changed, moment in [(q, now + timedelta(seconds=61)),
                                 (q, now - timedelta(seconds=1)),
                                 (q | {"quote_time": ""}, now),
                                 (q | {"source": "sina"}, now),
                                 (q | {"volume": q["volume"] * 100}, now),
                                 (q | {"price": float("nan")}, now)]:
            with self.assertRaises(ValueError):
                wz._sample(changed, moment)

    def test_no_new_signals_in_lunch_weekend_or_closing_auction(self):
        for now in [datetime(2026, 12, 11, 12, tzinfo=wz.SH),
                    datetime(2026, 12, 11, 14, 57, tzinfo=wz.SH),
                    datetime(2026, 12, 12, 10, tzinfo=wz.SH)]:
            Clock.current = now
            with patch.object(ds, "spot_quote_map") as quotes:
                self.assertIn("非连续", wz.poll()["reason"])
                quotes.assert_not_called()

    def test_closing_auction_quote_rejected_even_if_request_started_earlier(self):
        now = datetime(2026, 12, 11, 14, 57, tzinfo=wz.SH)
        q = quote(sequence()[0]) | {"quote_time": "20261211145700"}
        with self.assertRaisesRegex(ValueError, "集合竞价"):
            wz._sample(q, now)

    def test_gate_uses_previous_date_even_without_today_in_cache(self):
        reg = self.cfg.market_regime
        reg.ignition_enabled = False
        reg.enabled = False
        with patch.object(replay, "market_sentiment", lambda: {"2026-12-10": {"bomb_rate": 90}}):
            self.assertIn("炸板率超过", wz._gate(self.cfg, "2026-12-11", "2026-12-10"))
        with patch.object(replay, "market_sentiment", lambda: {}):
            self.assertIn("缺失", wz._gate(self.cfg, "2026-12-11", "2026-12-10"))
        with patch.object(replay, "market_sentiment", lambda: {"2026-12-10": {"bomb_rate": 20}}), \
             patch.object(replay, "market_momentum", lambda days: {"2026-12-10": -2}):
            self.assertIn("死区", wz._gate(self.cfg, "2026-12-11", "2026-12-10"))

    def test_prepare_yesterday_only_with_board_and_amount_filters(self):
        dates = ["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]
        def frame(closes, highs, pcts):
            return pd.DataFrame({"date": dates, "close": closes, "high": highs,
                                 "low": [9, 9, 9.5, 8], "pct_change": pcts})
        neutral = frame([10] * 4, [10] * 4, [0] * 4)
        cache = {f"600{i:03}": neutral for i in range(100, 201)}
        cache["600001"] = frame([9.09, 10, 9.9, 11], [9.09, 10, 10.98, 11], [10, 10, -1, 10])
        cache["600002"] = frame([10, 10, 10.2, 8], [10, 10, 11, 8], [0, 0, 2, -10])
        cache["600003"] = cache["600002"]  # illiquid
        cache["600004"] = frame([10, 10, 11, 8], [10, 10, 11, 8], [0, 0, 10, -10])
        cache["300001"] = cache["600001"]
        for code in ("600001", "600002", "600003"):
            pd.DataFrame({"date": dates, "amount": [3e8, 3e8, 1e8 if code == "600003" else 3e8, 9e8]}).to_csv(self.directory / f"{code}.csv", index=False)
        with patch.object(replay, "_load_bars", lambda: cache), patch.object(replay, "CACHE_DIR", self.directory):
            items = wz._prepare("2026-12-10", self.cfg)
        self.assertEqual({it["code"] for it in items}, {"600001", "600002"})
        self.assertEqual(next(it for it in items if it["code"] == "600001")["reference_close"], 9.9)
        with patch.object(replay, "_load_bars", lambda: {}):
            with self.assertRaises(ValueError):
                wz._prepare("2026-12-10", self.cfg)

    def test_complete_poll_restart_and_read_api_without_side_effects(self):
        items = [candidate()]
        emitted = []
        self.cfg.market_regime.enabled = False
        for obj, name, value in (
            (wz, "_prepare", lambda prev, cfg: items), (wz, "_gate", lambda *a: ""),
            (ds, "_trading_dates_back", lambda n: ["20261209", "20261210"]),
            (notifications, "add", lambda *a, **kw: emitted.append(a)),
        ):
            self.stack.enter_context(patch.object(obj, name, value))
        for sample in sequence():
            Clock.current = datetime.fromtimestamp(sample["ts"], wz.SH)
            with patch.object(ds, "spot_quote_map", lambda codes: {"600001": quote(sample)}):
                self.assertTrue(wz.poll()["success"])
        self.assertEqual(len(emitted), 2)  # reclaim and confirmation
        state = wz.status()
        self.assertTrue(state["items"][0]["actionable"])
        self.assertNotIn("samples", state["items"][0])
        self.assertEqual(len((self.directory / "2026-12-11.jsonl").read_text().splitlines()), 6)
        with patch.object(ds, "spot_quote_map", lambda codes: {"600001": quote(sequence()[-1])}):
            wz.poll()  # freshly reloaded disk state behaves like restart
        self.assertEqual(len(emitted), 2)
        Clock.current += timedelta(seconds=61)
        self.assertFalse(wz.status()["items"][0]["actionable"])
        Clock.current += timedelta(days=1)
        self.assertEqual(wz.status()["items"], [])

    def test_quote_age_measured_after_network_request(self):
        sample = sequence()[0]
        def delayed_quote(codes):
            Clock.current += timedelta(seconds=5)
            return {"600001": quote(sample | {"ts": Clock.current.timestamp()})}
        with patch.object(wz, "_prepare", lambda prev, cfg: [candidate()]), \
             patch.object(wz, "_gate", lambda *a: ""), \
             patch.object(ds, "_trading_dates_back", lambda n: ["20261210"]), \
             patch.object(ds, "spot_quote_map", delayed_quote):
            self.assertTrue(wz.poll()["success"])
        self.assertTrue(wz.status()["items"][0]["quote_ok"])

    def test_notification_failure_is_retried_and_disabled_scan_is_idle(self):
        item = candidate()
        for sample in sequence():
            wz._advance(item, sample, "")
        push = wz._build_push(item, "")
        self.assertIsNotNone(push)
        with patch.object(notifications, "add", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                wz.send_batch([push], "2026-12-11")
        self.assertNotIn("confirmed", item["notified"])
        with patch.object(notifications, "add") as add:
            wz.send_batch([push], "2026-12-11")
            again = wz._build_push(item, "")
            self.assertIsNone(again)
            wz.send_batch([again] if again else [], "2026-12-11")
            self.assertEqual(add.call_count, 1)
        self.cfg.scan.intraday_wzq_enabled = False
        with patch.object(ds, "spot_quote_map") as quotes:
            self.assertIn("关闭", wz.poll()["reason"])
            quotes.assert_not_called()

    def test_email_failure_retries_only_failed_channel_without_duplicate_notice(self):
        item = candidate()
        for sample in sequence():
            wz._advance(item, sample, "")
        self.cfg.notification = [conf.NotifierConfig(id="a", enabled=True), conf.NotifierConfig(id="b", enabled=True)]
        with patch.object(notifications, "add") as add, \
             patch.object(notifier, "broadcast", side_effect=[
                 [{"channel_id": "a", "success": True}, {"channel_id": "b", "success": False}],
                 [{"channel_id": "a", "success": True}, {"channel_id": "b", "success": True}]
             ]) as mail:
            push = wz._build_push(item, "")
            wz.send_batch([push], "2026-12-11")
            self.assertIn("未送达", item["delivery_error"])
            restored = json.loads(json.dumps(item))
            again = wz._build_push(restored, "")  # 退避窗口内不重建，避免限流死亡螺旋
            self.assertIsNone(again)
            Clock.current = Clock.current + timedelta(seconds=wz.MAIL_RETRY_BACKOFF + 1)
            again = wz._build_push(restored, "")  # 到点后允许重建重试
            self.assertIsNotNone(again)
            self.assertTrue(again["repeat"])
            wz.send_batch([again], "2026-12-11")
            self.assertEqual(add.call_count, 1)  # repeat 不重复写站内
            self.assertEqual(mail.call_count, 2)
            self.assertEqual(mail.call_args_list[-1].args[0][0].id, "b")  # 只重试 b
            settled = json.loads(json.dumps(restored))
            self.assertIsNone(wz._build_push(settled, ""))  # 送达后不再推送

    def test_read_endpoint_never_scans_or_pushes(self):
        import httpx
        async def get():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
                return await client.get("/api/wzq/intraday")
        with patch.object(wz, "poll") as poll, patch.object(notifications, "add") as notify:
            response = asyncio.run(get())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["date"], "2026-12-11")
        poll.assert_not_called()
        notify.assert_not_called()

    def test_scheduler_start_refresh_and_disable(self):
        from apscheduler.schedulers.background import BackgroundScheduler
        original = BackgroundScheduler.start
        scheduler.stop()
        with patch.object(scheduler, "load_config", lambda: self.cfg), \
             patch.object(scheduler, "_warm_caches", lambda: None), \
             patch.object(BackgroundScheduler, "start", lambda sched: original(sched, paused=True)):
            try:
                scheduler.start()
                job = scheduler._scheduler.get_job("intraday_wzq")
                self.assertEqual(job.trigger.interval.total_seconds(), 45)
                self.cfg.scan.pattern_fast_seconds = 300
                scheduler.refresh()
                self.assertEqual(scheduler._scheduler.get_job("intraday_wzq").trigger.interval.total_seconds(), 45)
                self.cfg.scan.intraday_wzq_enabled = False
                scheduler.refresh()
                self.assertIsNone(scheduler._scheduler.get_job("intraday_wzq"))
            finally:
                scheduler.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)

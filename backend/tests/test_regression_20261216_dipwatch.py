"""水下低吸提醒回归（2026-12-16，v2.0.29）。

回测依据：STRATEGY_BOUNDARY 第 29 节——水下+爆量(≥2.5×)当日 +3.65%/胜率 73%；
纯水下 -0.41% 负期望。场景参数取自上海贝岭 12-15 真实分时：
昨收 23.22、开盘 -1.12%、10:00 时 +1.25%、量比口径 ≥2.5、现价站上分时均价。
"""
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, datasource as ds, dipwatch, notifications, notifier, scheduler


def bl_quote(**kw):
    """贝岭 12-15 10:00 时点近似报价。vwap=23.5 → volume 1e5手, amount 2.35e8元。"""
    q = dict(name="上海贝岭", price=23.5, pre_close=23.22, open=22.96, high=23.88,
             low=23.32, volume=100000., amount=2.35e8, volume_ratio=2.8,
             turnover=3.5, quote_time="2026-12-15 10:00:00", source="tencent")
    q.update(kw)
    return q


class DipWatch(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.patch = lambda *a, **kw: stack.enter_context(patch.object(*a, **kw))
        self.cfg = config.AppConfig(holdings=['600171'], notification=[config.NotifierConfig(enabled=True)])
        self.patch(config, '_config', self.cfg)
        self.eff = self.patch(ds, 'effective_trading_date',
                              return_value={"date": "20261215", "session_date": "20261215"})
        self.ms = self.patch(ds, 'market_status',
                             return_value={"status": "trading", "time": "10:00:02"})
        self.dates = self.patch(ds, '_trading_dates_back',
                                return_value=["20261201", "20261202", "20261203", "20261204",
                                              "20261205", "20261208", "20261209", "20261210",
                                              "20261211", "20261214", "20261215"])
        self.pool = self.patch(ds, 'limit_up_pool_detail', return_value=[{"code": "600171"}])
        self.clock = self.patch(dipwatch, 'datetime', wraps=datetime)
        self.clock.now.return_value = datetime(2026, 12, 15, 10, 0, 0)
        stack.enter_context(patch("app.duanbanwatch._load", return_value=None))
        self.hist = self.patch(ds, 'stock_history', return_value=None)
        self.quotes = self.patch(ds, 'spot_quote_map', return_value={"600171": bl_quote()})
        self.notice = self.patch(notifications, 'add')
        self.mail = self.patch(notifier, 'broadcast', return_value=[{'success': True}])
        self.patch(scheduler, '_scheduler')
        dipwatch._state.update({"date": "", "pool": [], "pool_built": "", "sent": set(), "events": []})

    def tearDown(self):
        dipwatch._state.update({"date": "", "pool": [], "pool_built": "", "sent": set(), "events": []})

    def test_beiling_scenario_triggers_alert_once(self):
        r = dipwatch.poll()
        self.assertEqual(len(r["alerts"]), 1)
        a = r["alerts"][0]
        self.assertEqual(a["code"], "600171")
        self.assertAlmostEqual(a["gain"], 1.21, delta=0.05)
        self.assertGreaterEqual(a["volume_ratio"], 2.5)
        self.assertAlmostEqual(a["vwap"], 23.5, delta=0.05)
        self.assertIn("近10日涨停", a["background"])
        self.notice.assert_called_once()
        title = self.notice.call_args.args[0]
        self.assertIn("水下低吸", title)
        self.assertIn("上海贝岭", title)
        self.assertTrue(self.mail.called)
        # 同日去重：第二次扫描不再提醒
        r2 = dipwatch.poll()
        self.assertEqual(r2["alerts"], [])
        self.assertEqual(self.notice.call_count, 1)

    def test_below_volume_ratio_no_alert(self):
        self.quotes.return_value = {"600171": bl_quote(volume_ratio=1.2)}
        self.assertEqual(dipwatch.poll()["alerts"], [])
        self.assertFalse(self.mail.called)

    def test_price_above_band_no_alert(self):
        self.quotes.return_value = {"600171": bl_quote(price=24.2)}  # +4.2% 超出 0 轴带
        self.assertEqual(dipwatch.poll()["alerts"], [])
        self.quotes.return_value = {"600171": bl_quote(price=22.7)}  # -2.2% 超出下带
        self.assertEqual(dipwatch.poll()["alerts"], [])

    def test_below_vwap_no_alert(self):
        # 现价低于分时均价=无承接（阴跌），回测的爆量+承接缺一不可
        self.quotes.return_value = {"600171": bl_quote(price=23.2, volume=100000., amount=2.34e8)}
        self.assertEqual(dipwatch.poll()["alerts"], [])

    def test_broken_vwap_rejected(self):
        # vwap 与高低价矛盾（坏数据）→ 拒绝，不提醒
        self.quotes.return_value = {"600171": bl_quote(volume=1.)}
        self.assertEqual(dipwatch.poll()["alerts"], [])

    def test_tiny_amount_rejected(self):
        # 地量票：量比≥2.5、站上 VWAP，但预估全天成交额不足 2 亿 → 不报
        # 10:00 frac=0.125（开盘30分钟/240），amount 需 ≥2亿*0.125=0.25亿；
        # 给 0.15亿（volume 同步缩到 6383 手以保持 vwap≈23.5）→ 折算 1.2亿 < 2亿
        self.quotes.return_value = {"600171": bl_quote(volume=6383., amount=0.15e8,
                                                       volume_ratio=3.0)}
        self.assertEqual(dipwatch.poll()["alerts"], [])
        self.assertFalse(self.mail.called)

    def test_est_amount_in_alert(self):
        # 正常量：告警须带预估全天成交额字段（透明化流动性门槛）
        r = dipwatch.poll()
        self.assertEqual(len(r["alerts"]), 1)
        self.assertIn("est_amount_yi", r["alerts"][0])
        self.assertGreaterEqual(r["alerts"][0]["est_amount_yi"], 2.0)

    def test_tailpick_path_skips_liquidity_fold(self):
        # 尾盘复核：amount 已是全天快照额，enforce_liquidity=False 时不再按时段折算，
        # 小额(折算不足2亿)也应通过 _check（tailpick 自有 MIN_AMOUNT 预筛）
        # amount/volume 保持 vwap≈23.5：volume=6383手 → amount=6383*100*23.5≈1.5e7
        q = bl_quote(volume=6383., amount=0.15e8, volume_ratio=3.0)
        hit_strict = dipwatch._check("600171", dict(q), enforce_liquidity=True)
        hit_tail = dipwatch._check("600171", dict(q), enforce_liquidity=False)
        self.assertIsNone(hit_strict)   # 盘中口径：折算 1.2亿 < 2亿 → 拒绝
        self.assertIsNotNone(hit_tail)  # 尾盘口径：不折算 → 交给 tailpick 预筛

    def test_fallback_vr_estimate_and_out_of_session(self):
        # 降级源无量比 → 按 amount 进度折算
        self.quotes.return_value = {"600171": bl_quote(volume_ratio=None)}

        def fake_hist(code, days=10):
            import pandas as pd
            return pd.DataFrame({"amount": [1e8] * 10})

        self.hist.side_effect = fake_hist
        r = dipwatch.poll()
        # 折算: 2.35e8 / frac(10:00→0.25) / 1e8 ≈ 9.4 ≥2.5 → 触发
        self.assertEqual(len(r["alerts"]), 1)
        # 时段外不扫描（v2.0.32 起窗口延至 14:55 以捕捉尾盘急拉，14:58 为时段外）
        self.ms.return_value = {"status": "trading", "time": "14:58:00"}
        dipwatch._state["sent"] = set()
        self.assertIn("时段外", dipwatch.poll()["reason"])
        self.ms.return_value = {"status": "closed", "time": "12:00:00"}
        dipwatch._state["sent"] = set()
        self.assertIn("非交易时段", dipwatch.poll()["reason"])


if __name__ == '__main__':
    unittest.main()

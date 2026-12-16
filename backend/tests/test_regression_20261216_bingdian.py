"""冰点雷达回归（2026-12-16，v2.0.34）。

背景：检查发现系统唯一会宣布「冰点期」的 15:18 情绪面板自 12-03 起一次都未送达
（日线未就绪当天不重试），历史冰点日（11-17~11-26，最低 mom5=-12.19）无任何
冰点邮件；冰点日抄底选票不存在。本轮新增 bingdianwatch：盘中预估 mom5 触阈值
→ 合并候选邮件（水下爆量/冰点首板/鬼手抄底三类），盘后面板确认冰点期 → 确认邮件。
回测边界：情绪冰点整体买入已证伪（T+10 转负），只推结构化候选，邮件必带接刀风险提示。
"""
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import bingdianwatch, datasource as ds

TH = -5.0


def est_dict(est=-5.4, confirmed=False):
    return {"date": "2026-12-16", "est": est, "confirmed": confirmed,
            "mom5_yest": -3.0, "rolling_out": "2026-12-09",
            "ret_rolling_out": -2.0, "today_eq": -4.0}


def fake_bars():
    """两只票 8 日日线：等权逐日涨跌幅可控。"""
    dates = pd.date_range("2026-12-05", periods=8).strftime("%Y-%m-%d")
    pct_a = [0.0, 1.0, -1.0, 2.0, -3.0, -4.0, -2.0, -5.0]
    pct_b = [0.0, -1.0, 1.0, -2.0, 3.0, -4.0, -2.0, -3.0]
    out = {}
    for code, pct in (("600001", pct_a), ("000002", pct_b)):
        out[code] = pd.DataFrame({"date": dates, "close": 10.0, "pct_change": pct})
    return out


class BingDianRadar(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.sent = []
        self.patchers = [
            patch.object(bingdianwatch, "DATA", self.tmp),
            patch.object(bingdianwatch.ds, "effective_trading_date",
                         return_value={"date": "20261216"}),
            patch.object(bingdianwatch.notifications, "add",
                         side_effect=lambda t, b, a, **kw:
                         self.sent.append((t, b)) or {"ok": True}),
            patch.object(bingdianwatch.notifier, "broadcast", return_value=None),
        ]
        cfg_p = patch.object(bingdianwatch, "load_config")
        self.mock_cfg = cfg_p.start()
        self.mock_cfg.return_value.market_regime.momentum_dead_low = TH
        self.mock_cfg.return_value.notification = []
        self.patchers.append(cfg_p)
        for p in self.patchers[:-1]:
            p.start()
        bingdianwatch._state.update({"date": "", "sent": False, "tail_sent": False,
                                     "est": None, "candidates": None,
                                     "confirmed": False, "events": []})
        bingdianwatch._eq_cache.update({"at": 0.0, "value": None})

    def tearDown(self):
        for p in self.patchers:
            p.stop()

    # ---------- 盘中预估 ----------

    def test_estimate_mom5_math(self):
        """预估公式：mom5_est = 昨日确认 + (今日等权 - 滚出日等权) / 5。"""
        with patch.object(bingdianwatch.replay, "cache_status",
                          return_value={"end_date": "2026-12-15"}), \
             patch.object(bingdianwatch.replay, "market_momentum",
                          return_value={"2026-12-15": "-3.0"}), \
             patch.object(bingdianwatch.ds, "_trading_dates_back",
                          return_value=["20261209", "20261210", "20261211",
                                        "20261212", "20261214", "20261216"]), \
             patch.object(bingdianwatch, "daily_eq_returns",
                          return_value={"2026-12-09": -2.0}), \
             patch.object(bingdianwatch, "today_eq_return", return_value=-4.0):
            r = bingdianwatch.estimate_mom5()
        self.assertIsNotNone(r)
        self.assertFalse(r["confirmed"])
        # -3.0 + (-4.0 - (-2.0)) / 5 = -3.4
        self.assertAlmostEqual(r["est"], -3.4, places=2)

    def test_estimate_uses_confirmed_when_bars_include_today(self):
        """K线缓存已含今日 → 直接用确认值，不做抽样预估。"""
        with patch.object(bingdianwatch.replay, "cache_status",
                          return_value={"end_date": "2026-12-16"}), \
             patch.object(bingdianwatch.replay, "market_momentum",
                          return_value={"2026-12-16": -5.8}):
            r = bingdianwatch.estimate_mom5()
        self.assertTrue(r["confirmed"])
        self.assertAlmostEqual(r["est"], -5.8, places=2)

    def test_estimate_rejects_bad_data(self):
        """滚出日缺等权数据 → None，绝不硬猜。"""
        with patch.object(bingdianwatch.replay, "cache_status",
                          return_value={"end_date": "2026-12-15"}), \
             patch.object(bingdianwatch.replay, "market_momentum",
                          return_value={"2026-12-15": -3.0}), \
             patch.object(bingdianwatch.ds, "_trading_dates_back",
                          return_value=["20261209", "20261210", "20261211",
                                        "20261212", "20261214", "20261216"]), \
             patch.object(bingdianwatch, "daily_eq_returns", return_value={}), \
             patch.object(bingdianwatch, "today_eq_return", return_value=-4.0):
            self.assertIsNone(bingdianwatch.estimate_mom5())

    def test_daily_eq_returns_excludes_bse(self):
        """等权口径剔除北交所（4/8/92 前缀），与 replay 同口径。"""
        bars = fake_bars()
        bars["830001"] = pd.DataFrame({"date": ["2026-12-15"], "close": [5.0],
                                       "pct_change": [-30.0]})
        with patch.object(bingdianwatch.replay, "_load_bars", return_value=bars):
            r = bingdianwatch.daily_eq_returns()
        self.assertIn("2026-12-12", r)
        # 两只票最后一日 (-5 + -3)/2 = -4，北交所 -30 不参与
        self.assertAlmostEqual(r["2026-12-12"], -4.0, places=6)

    def test_today_eq_return_needs_coverage(self):
        """抽样覆盖 <50 只拒绝估值（坏数据不进阈值判定）。"""
        quotes = {f"60000{i}": {"price": 10.0 + i, "pre_close": 10.0} for i in range(10)}
        with patch.object(bingdianwatch.replay, "_load_bars", return_value=fake_bars()), \
             patch.object(bingdianwatch.ds, "spot_quote_map", return_value=quotes):
            self.assertIsNone(bingdianwatch.today_eq_return())
        # 覆盖足够 → 均值
        quotes = {f"60000{i:03d}": {"price": 11.0, "pre_close": 10.0} for i in range(60)}
        with patch.object(bingdianwatch.replay, "_load_bars", return_value=fake_bars()), \
             patch.object(bingdianwatch.ds, "spot_quote_map", return_value=quotes):
            self.assertAlmostEqual(bingdianwatch.today_eq_return(), 10.0, places=6)

    # ---------- 触发与防重 ----------

    def test_poll_triggers_and_dedup(self):
        """预估触阈值 → 一封合并邮件（三类候选+风险提示）；同日第二次防重。"""
        cand = {"dip": [{"code": "600160", "name": "上海贝岭", "gain": -1.2,
                         "volume_ratio": 2.8}],
                "first_board": [{"code": "002472", "name": "双环传动",
                                 "first_seal": "09:45:00", "seal_fund": 3e7}],
                "guishou": [{"code": "600699"}]}
        with patch.object(ds, "market_status",
                          return_value={"status": "trading", "time": "10:05:00"}), \
             patch.object(bingdianwatch, "estimate_mom5", return_value=est_dict(-5.4)), \
             patch.object(bingdianwatch, "collect_candidates", return_value=cand):
            r1 = bingdianwatch.poll()
            r2 = bingdianwatch.poll()
        self.assertTrue(r1["success"])
        self.assertEqual(len(self.sent), 1)
        title, body = self.sent[0]
        self.assertIn("冰点雷达", title)
        self.assertIn("-5.40", title)
        self.assertIn("上海贝岭", body)        # A 类水下爆量
        self.assertIn("双环传动", body)        # B 类冰点首板
        self.assertIn("600699", body)          # C 类鬼手抄底
        self.assertIn("T+10", body)            # 接刀负期望风险提示必带
        self.assertIn("收盘复核为准", body)
        self.assertTrue(r2["success"])
        self.assertIn("已推送", r2["reason"])
        self.assertEqual(len(self.sent), 1)    # 每日一封

    def test_poll_no_trigger_above_threshold(self):
        with patch.object(ds, "market_status",
                          return_value={"status": "trading", "time": "10:05:00"}), \
             patch.object(bingdianwatch, "estimate_mom5", return_value=est_dict(-3.4)):
            r = bingdianwatch.poll()
        self.assertTrue(r["success"])
        self.assertIn("未触冰点", r["reason"])
        self.assertEqual(len(self.sent), 0)

    def test_poll_skips_outside_window(self):
        with patch.object(ds, "market_status",
                          return_value={"status": "trading", "time": "15:02:00"}), \
             patch.object(bingdianwatch, "estimate_mom5") as m:
            r = bingdianwatch.poll()
        self.assertIn("时段外", r["reason"])
        m.assert_not_called()

    # ---------- 候选收集 ----------

    def test_dip_events_reads_dipwatch_file(self):
        """A 类直接读 dipwatch 当日落盘事件（不重复判定），按代码去重。"""
        dip_file = self.tmp / "2026-12-16.json"
        dip_file.write_text(json.dumps({"events": [
            {"code": "600160", "name": "上海贝岭", "gain": -1.2, "volume_ratio": 2.8},
            {"code": "600160", "name": "上海贝岭", "gain": -1.2, "volume_ratio": 2.9},
            {"code": "002472", "name": "双环传动", "gain": 0.5, "volume_ratio": 3.1}]}))
        with patch.object(bingdianwatch, "_dip_file", return_value=dip_file):
            ev = bingdianwatch._dip_events("20261216")
        self.assertEqual(len(ev), 2)           # 600160 去重
        self.assertEqual(ev[0]["code"], "600160")

    def test_first_boards_filter_streak1(self):
        """B 类只取连板数=1，按封板资金降序截断。"""
        pool = [{"code": "600001", "name": "甲", "streak": 2, "seal_fund": 9e8,
                 "first_seal": "09:31:00"},
                {"code": "600002", "name": "乙", "streak": 1, "seal_fund": 1e7,
                 "first_seal": "10:00:00"},
                {"code": "600003", "name": "丙", "streak": 1, "seal_fund": 5e7,
                 "first_seal": "09:40:00"}]
        with patch.object(bingdianwatch.ds, "limit_up_pool_detail", return_value=pool):
            rows = bingdianwatch._first_boards("20261216")
        self.assertEqual([r["code"] for r in rows], ["600003", "600002"])

    def test_guishou_today_only_days0(self):
        """C 类只取鬼手抄底 days_ago=0；计算中返回空。"""
        sigs = {"600699": [{"signal": "鬼手抄底", "days_ago": 0}],
                "600160": [{"signal": "鬼手抄底", "days_ago": 1}],
                "002472": [{"signal": "鬼手减仓", "days_ago": 0}]}
        with patch.object(bingdianwatch.tdxwatch, "latest_signals",
                          return_value={"signals": sigs, "computing": False}):
            out = bingdianwatch._guishou_today()
        self.assertEqual(out, [{"code": "600699"}])
        with patch.object(bingdianwatch.tdxwatch, "latest_signals",
                          return_value={"signals": {}, "computing": True}):
            self.assertEqual(bingdianwatch._guishou_today(), [])

    def test_fmt_candidates_empty_notes_no_knife(self):
        out = bingdianwatch._fmt_candidates({"dip": [], "first_board": [], "guishou": []})
        self.assertIn("接刀", out)

    # ---------- 尾盘抄底通知（v2.0.35） ----------

    def test_tail_check_fires_even_if_intraday_sent(self):
        """尾盘触阈 → 终版邮件（独立于盘中防重）：盘中已发仍发尾盘版。"""
        cand = {"dip": [{"code": "600160", "name": "上海贝岭", "gain": -1.2,
                         "volume_ratio": 2.8}],
                "first_board": [], "guishou": [{"code": "600699"}]}
        bingdianwatch._state["sent"] = True       # 盘中已发过预警
        with patch.object(ds, "market_status",
                          return_value={"status": "trading", "time": "14:35:00"}), \
             patch.object(bingdianwatch, "estimate_mom5", return_value=est_dict(-5.6)), \
             patch.object(bingdianwatch, "collect_candidates", return_value=cand):
            r = bingdianwatch.tail_check()
        self.assertTrue(r["success"])
        self.assertEqual(r["kind"], "tail")
        self.assertEqual(len(self.sent), 1)
        title, body = self.sent[0]
        self.assertIn("尾盘抄底", title)
        self.assertIn("-5.60", title)
        self.assertIn("上海贝岭", body)
        self.assertIn("14:40~14:55", body)        # A 类分批执行口径
        self.assertIn("次日晋级确认", body)        # B 类观察口径（即使为空也保留规则）
        self.assertIn("反弹 >2%", body)            # 不追价纪律
        self.assertIn("T+10", body)
        self.assertTrue(bingdianwatch._state["tail_sent"])

    def test_tail_check_dedup_and_threshold(self):
        """尾盘每日一封；未触阈值不发。"""
        with patch.object(ds, "market_status",
                          return_value={"status": "trading", "time": "14:36:00"}), \
             patch.object(bingdianwatch, "estimate_mom5", return_value=est_dict(-5.1)), \
             patch.object(bingdianwatch, "collect_candidates",
                          return_value={"dip": [], "first_board": [], "guishou": []}):
            r1 = bingdianwatch.tail_check()
            r2 = bingdianwatch.tail_check()
        self.assertEqual(r1["kind"], "tail")
        self.assertIn("尾盘已推送", r2["reason"])
        self.assertEqual(len(self.sent), 1)
        with patch.object(ds, "market_status",
                          return_value={"status": "trading", "time": "14:40:00"}), \
             patch.object(bingdianwatch, "estimate_mom5", return_value=est_dict(-3.4)):
            r3 = bingdianwatch.tail_check()       # 已防重，再验阈值分支重置状态
        bingdianwatch._state["tail_sent"] = False
        with patch.object(ds, "market_status",
                          return_value={"status": "trading", "time": "14:40:00"}), \
             patch.object(bingdianwatch, "estimate_mom5", return_value=est_dict(-3.4)):
            r4 = bingdianwatch.tail_check()
        self.assertIn("未触冰点", r4["reason"])
        self.assertEqual(len(self.sent), 1)

    def test_tail_check_time_guard(self):
        """未到尾盘（<14:30）跳过且不做预估；非交易时段跳过。"""
        with patch.object(ds, "market_status",
                          return_value={"status": "trading", "time": "13:00:00"}), \
             patch.object(bingdianwatch, "estimate_mom5") as m:
            r = bingdianwatch.tail_check()
        self.assertIn("未到尾盘", r["reason"])
        m.assert_not_called()
        with patch.object(ds, "market_status",
                          return_value={"status": "closed", "time": "15:30:00"}), \
             patch.object(bingdianwatch, "estimate_mom5") as m:
            r2 = bingdianwatch.tail_check()
        self.assertIn("非交易时段", r2["reason"])
        m.assert_not_called()

    # ---------- 盘后确认 ----------

    def test_confirm_from_panel(self):
        """面板判定冰点期 → 确认邮件（次日低吸口径）；防重；非冰点不发。"""
        panel = {"state": "冰点期", "coef": 0.25, "date": "2026-12-16",
                 "factors": {"mom5": -6.2}, "reasons": ["等权5日动量 -6.2%"]}
        with patch.object(bingdianwatch, "collect_candidates",
                          return_value={"dip": [], "first_board": [], "guishou": []}):
            r1 = bingdianwatch.confirm_from_panel(panel)
            r2 = bingdianwatch.confirm_from_panel(panel)
            r3 = bingdianwatch.confirm_from_panel({"state": "中性", "factors": {}})
        self.assertTrue(r1["success"])
        self.assertIn("已确认推送过", r2["reason"])
        self.assertIsNone(r3)
        self.assertEqual(len(self.sent), 1)
        title, body = self.sent[0]
        self.assertIn("冰点日确认", title)
        self.assertIn("-6.2", title)
        self.assertIn("次日晋级确认", body)    # B 类首板需次日晋级才有接力价值
        self.assertIn("T+10", body)

    def test_sentiment_push_hooks_confirm(self):
        """sentimentwatch.push 判冰点期时触发 confirm_from_panel。"""
        from app import sentimentwatch
        called = []
        with patch.object(sentimentwatch, "build_panel",
                          return_value={"date": "2026-12-16", "state": "冰点期",
                                        "coef": 0.25, "reasons": ["x"],
                                        "factors": {"mom5": -6.0}}), \
             patch.object(sentimentwatch.notifications, "add", return_value=None), \
             patch.object(sentimentwatch.notifier, "broadcast", return_value=None), \
             patch.object(sentimentwatch, "load_config") as cfg, \
             patch.object(sentimentwatch, "scanstore"), \
             patch.object(bingdianwatch, "confirm_from_panel",
                          side_effect=lambda p: called.append(p) or {"success": True}):
            cfg.return_value.notification = []
            sentimentwatch.push()
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0]["state"], "冰点期")


if __name__ == "__main__":
    unittest.main()

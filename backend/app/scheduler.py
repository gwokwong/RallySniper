"""全市场扫描定时任务：交易日下午 14:00 / 14:40 双时点推送。

命中「涨停回调·放量启动 / 观察中」信号后，同时写入站内通知并发送邮件。
按用户要求：两个时点各自推送，即使同一股票信号未变化也不去重。
"""
from __future__ import annotations

import math
import threading
import time
from pathlib import Path
from datetime import datetime
from functools import wraps
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from . import auctionwatch, bingdianwatch, datasource as ds, etfwatch, sentimentwatch, ignitionwatch, lanban, market_scan, notifications, notifier, patternwatch, replay, scanstore, signalstore, tdxwatch, wzqwatch
from . import sellwatch, yesterday
import json

from .config import load_config


class _TradingDayScheduler(BackgroundScheduler):
    """启动和配置刷新共用的执行前检查，覆盖定时和间隔任务，不影响手动调用。"""

    def add_job(self, func, *args, **kwargs):
        # 日志轮转每天照常运行，自检邮件在任务内部判断。
        if func is _daily_check_job:
            return super().add_job(func, *args, **kwargs)

        @wraps(func)
        def run(*job_args, **job_kwargs):
            if ds.is_trading_day():
                return func(*job_args, **job_kwargs)

        return super().add_job(run, *args, **kwargs)


_scheduler: BackgroundScheduler | None = None
_lock = threading.RLock()
YESTERDAY_TIMES = [("10", "30"), ("14", "40")]


def _push_times_cfg() -> list[tuple[str, str]]:
    """全市场推送时点（可配置，默认 14:00/14:40 尾盘）。

    scan.market_push_times 为 HH:MM 列表，支持全天任意交易时点；
    非法项忽略，全部非法时回退默认值。
    """
    try:
        raw = load_config().scan.market_push_times or []
    except Exception:  # noqa: BLE001
        raw = []
    times: list[tuple[str, str]] = []
    for t in raw:
        try:
            h, mnt = str(t).strip().split(":")
            times.append((f"{int(h):02d}", f"{int(mnt):02d}"))
        except (ValueError, AttributeError):
            continue
    return times or [("14", "00"), ("14", "40")]


def _system_email(title: str, body: str) -> None:
    """系统级通知（自检/心跳/异常）：站内 + 邮件。"""
    notifications.add(title, body, [], kind="system")
    cfg = load_config()
    if cfg.notification:
        notifier.broadcast(cfg.notification, title, body, [])


def run_daily_check() -> dict[str, Any]:
    """每日系统自检：逐项检查并发邮件（全部正常/异常标题区分）。"""
    cfg = load_config()
    checks: list[tuple[str, bool, str]] = []
    try:
        h = ds.health()
        degraded = bool(h.get("degraded"))
        checks.append(("数据源", not degraded,
                       f"akshare {h.get('akshare_version', '')}{'，降级中' if degraded else '，接口正常'}"))
    except Exception as exc:  # noqa: BLE001
        checks.append(("数据源", False, str(exc)[:80]))
    try:
        cs = replay.cache_status()
        expected = datetime.strptime(replay.completed_date(), "%Y%m%d").date().isoformat()
        checks.append(("K线缓存(回放)", cs["codes"] > 100 and cs["end_date"] == expected,
                       f"{cs['codes']} 只，覆盖至 {cs['end_date']}，应覆盖至 {expected}"))
    except Exception as exc:  # noqa: BLE001
        checks.append(("K线缓存(回放)", False, str(exc)[:80]))
    # 定时调度状态走本地 HTTP 自查：无论自检从服务进程还是独立进程触发，看到的都是服务真实状态
    try:
        import urllib.request
        with urllib.request.urlopen("http://127.0.0.1:8000/api/market/scan-status", timeout=8) as resp:
            sch = json.loads(resp.read().decode()).get("data", {})
        n_jobs = len(sch.get("jobs", []))
        checks.append(("定时调度", bool(sch.get("running")), f"{'运行中' if sch.get('running') else '未运行'}，{n_jobs} 个任务"))
    except Exception as exc:  # noqa: BLE001
        checks.append(("定时调度", False, f"查询失败：{str(exc)[:60]}"))
    ch_ok = any(c.enabled and c.smtp_host and c.mail_to for c in cfg.notification)
    checks.append(("邮件渠道", ch_ok, "已配置" if ch_ok else "未配置"))
    mf = cfg.market_filter
    boards = "/".join(n for n, on in (("主板", mf.main_board), ("科创", mf.kcb), ("创业", mf.cyb)) if on) or "无"
    checks.append(("筛选口径", True, f"{boards}，价格 {mf.min_price:g}-{mf.max_price:g} 元"))
    checks.append(("持仓", True, f"{len(cfg.holdings)} 只（0 只时卖出风控无对象）"))
    ok_all = all(ok for _, ok, _ in checks)
    title = "【系统自检】全部正常" if ok_all else "【系统自检·异常】"
    body = "\n".join(f"- {n}: {'正常' if ok else '异常'}（{detail}）" for n, ok, detail in checks)
    _system_email(title, body)
    return {"success": True, "ok_all": ok_all,
            "checks": [{"name": n, "ok": ok, "detail": d} for n, ok, d in checks]}


def _rotate_local_log() -> None:
    """本地 nohup 日志轮转（copytruncate）：>20MB 时备份并截断，服务器走 journal 不受影响。"""
    try:
        log_path = Path(__file__).resolve().parent.parent / "logs" / "local_8000.log"
        if not log_path.exists() or log_path.stat().st_size < 20 * 1024 * 1024:
            return
        backup = log_path.with_suffix(".log.1")
        backup.write_bytes(log_path.read_bytes())
        with open(log_path, "w"):
            pass  # 截断原文件（append fd 继续写入）
        print("[scheduler] 本地日志已轮转（>20MB → .1）")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 日志轮转失败: {exc}")


def _daily_check_job() -> None:
    try:
        _rotate_local_log()
        if ds.is_trading_day():
            run_daily_check()
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 每日自检失败: {exc}")


def _pattern_job() -> None:
    """盘中形态监控：反包进行中/N日新高突破，触发即提醒。"""
    try:
        r = patternwatch.poll()
        if r.get("new"):
            print(f"[scheduler] 形态监控: 新增{len(r['new'])}条")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 形态监控失败: {exc}")


def _pattern_fast_job() -> None:
    """反包候选快车道（默认45秒级）：只盯候选池，爆发即刻提醒。"""
    try:
        if ds.market_status()["status"] not in ("trading",):
            return
        r = patternwatch.poll_fast()
        if r.get("new"):
            print(f"[scheduler] 快车道: 新增{len(r['new'])}条")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 快车道失败: {exc}")


def _intraday_wzq_job() -> None:
    """独立于形态快车道：昨日断板/炸板的盘中先弱后强确认。"""
    try:
        from . import intraday_wzq
        r = intraday_wzq.poll()
        if not r.get("success"):
            print(f"[scheduler] 盘中弱转强: {r.get('reason')}")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 盘中弱转强失败: {exc}")


def _dip_watch_job() -> None:
    """水下低吸：白名单内水下/0轴+量比≥2.5+站上分时均价线→提醒（第29节回测依据）。"""
    try:
        from . import dipwatch
        r = dipwatch.poll()
        if r.get("alerts"):
            print(f"[scheduler] 水下低吸: 提醒 {len(r['alerts'])} 只")
        elif not r.get("success", True):
            print(f"[scheduler] 水下低吸: {r.get('reason')}")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 水下低吸失败: {exc}")


def _tdx_job() -> None:
    """通达信指标日K预警（收盘后）：等K线刷新完成后扫描当日信号，合并一封邮件。"""
    try:
        if ds.market_status()["status"] == "closed":
            return
        import time as _time
        for _ in range(180):  # 刷新线程运行中才等待（最多15分钟）
            if not getattr(replay, "_refreshing", False):
                break
            prog = getattr(replay, "_refresh_progress", {}) or {}
            if prog.get("finished"):
                break
            _time.sleep(5)
        r = tdxwatch.scan_today()
        items = r.get("items", [])
        if not items:
            print("[scheduler] 通达信指标: 今日无信号")
            return
        cfg2 = load_config()
        holdings = set(h for h in cfg2.holdings if len(h) == 6 and h.isdigit())
        rows, lines = [], []
        dips = [x for x in items if x["signal"] == "鬼手抄底"]
        jians = [x for x in items if x["signal"] == "鬼手减仓"]
        # 地量倍量：2026-12-20 审计证实其回测优势源于前视偏差（洗盘窗口 argmin
        # 用了买点日之后的量能确认地量），实时可执行口径 C5 +0.41% ≈ 基线 +0.19%，无超额。
        # 因此不作为买点推送，归入 others 参考组。
        others = [x for x in items if x["signal"] not in ("鬼手抄底", "鬼手减仓")]
        if dips:
            lines.append(f"【⭐鬼手抄底·买进信号】{len(dips)} 只（回测7-11月485次：次日开盘买胜率71.8%/均+5.82%）")
            for x in dips[:15]:
                star = "★持仓触发 " if x["code"] in holdings else ""
                # 大市值档降级提示：5年回测该档验证段(2025-07后)转负，只提示不硬过滤
                cap_note = (f" ⚠️大市值({x.get('amt_yi', '--')}亿)验证段转负、仅小仓试错"
                            if x.get("amt_tier") == "大" else "")
                lines.append(f"- {star}{x['name']}({x['code']}) 收盘价{x['price']} {x['pct']:+.1f}%{cap_note}")
                rows.append({"strategy": "鬼手抄底", "stage": "trigger", "stage_label": "⭐买进信号(回测72%胜率)",
                             "code": x["code"], "name": x["name"], "price": x["price"],
                             "change_pct": x["pct"],
                             "reasons": ["深跌放量单日大涨8%+，仍处长期均线下方——超跌反弹结构"] +
                                        ([cap_note.strip()] if cap_note else [])})
        if jians:
            hi = [x for x in jians if x["code"] in holdings]
            lines.append(f"【⚠️鬼手减仓·卖出预警】{len(jians)} 只触发（信号后5日平均 -2.50%）"
                         + (f"，其中持仓触发 {len(hi)} 只：{'、'.join(x['name'] for x in hi[:8])}" if hi else ""))
            for x in jians[:10]:
                star = "★持仓触发 " if x["code"] in holdings else ""
                lines.append(f"- {star}{x['name']}({x['code']}) 收盘价{x['price']} {x['pct']:+.1f}%")
                rows.append({"strategy": "鬼手减仓", "stage": "watch", "stage_label": "⚠️减仓预警",
                             "code": x["code"], "name": x["name"], "price": x["price"],
                             "change_pct": x["pct"], "direction": "down",
                             "reasons": ["RSI6高位跌破82——信号后5日平均-2.50%，持仓注意减仓"]})
        if others:
            lines.append(f"【仅供参考⚠️回测无优势】鬼手买进A/B、三线超卖首现等 {len(others)} 条（不构成建议）")
            for x in others[:8]:
                lines.append(f"- {x['name']}({x['code']}) {x['signal']} 收盘价{x['price']}")
        for row in rows:
            row["date"] = r["date"]
        title = f"【盘尾指标预警】鬼手抄底 {len(dips)} 只 / 减仓预警 {len(jians)} 只"
        body = "\n".join(lines)
        # 信号验证闭环：抄底(trigger)落盘，减仓(watch)由 record_batch 过滤
        try:
            signalstore.record_batch(rows, source="tdx")
        except Exception as exc:  # noqa: BLE001
            print(f"[scheduler] 指标信号落盘失败: {exc}")
        notifications.add(title, body, rows, kind="pattern")
        if cfg2.notification:
            notifier.broadcast(cfg2.notification, title, body, rows)
        print(f"[scheduler] 通达信指标预警: 抄底{len(dips)} 减仓{len(jians)} 其他{len(others)}")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 通达信指标预警失败: {exc}")


def _early_review_job(final: bool = False) -> None:
    """9:25撮合后、9:30开盘前复核买入候选。"""
    _run_auction_buy("review", "竞价复核", final)


def _lunch_review_job() -> None:
    """午盘复盘（11:35）：上午板块红绿榜 + 点火读数 + 候选晨盘异动 + 持仓快照/操作纪律卡 + 午后展望。"""
    try:
        if ds.market_status()["status"] not in ("trading", "lunch"):
            return
        cfg2 = load_config()
        eff = ds.effective_trading_date()
        now_hm = datetime.now().strftime("%H:%M")
        lines = [f"数据交易日：{eff.get('label') or eff.get('date')}｜复盘时点 {now_hm}（上午收盘）"]
        # ① 点火读数
        try:
            ign = ds.ignition_premium(eff["date"])
            med = ign.get("median")
            th = float(cfg2.market_regime.ignition_threshold)
            med_s = "--" if med is None else format(med, "+.2f")
            state_s = "点火进行中" if (med is not None and med >= th) else "未点火"
            lines.append(f"① 点火读数：{ign.get('prev_date', '')} 涨停池 {ign.get('pool_n', '?')} 只，"
                         f"今日中位溢价 {med_s}%（阈值 {th:g}）→ {state_s}")
        except Exception as _e:  # noqa: BLE001
            lines.append(f"① 点火读数暂不可用（{str(_e)[:40]}）")
        # ②a 涨停家数 / 连板梯队 / 热点行业（东财实时池，与外部情绪工具同源）
        try:
            pool_today = ds.limit_up_pool_detail(eff["date"].replace("-", ""), ttl=180) or []
            if pool_today:
                from collections import Counter as _Ct
                lv_cnt = _Ct(int(p.get("streak") or 1) for p in pool_today)
                ind_cnt = _Ct(str(p.get("industry", "--")) for p in pool_today)
                high_board = max(lv_cnt) if lv_cnt else 0
                lb_list = [f"{k}板×{v}" for k, v in sorted(lv_cnt.items()) if k >= 2]
                hot = "、".join(f"{k}({v})" for k, v in ind_cnt.most_common(3))
                lines.append(f"② 涨停 {len(pool_today)} 家｜连板 {sum(v for k, v in lv_cnt.items() if k >= 2)} 家｜"
                             f"高标 {high_board} 板（梯队: {' '.join(lb_list) or '无'}）")
                lines.append(f"   热点: {hot}")
        except Exception:
            lines.append("② 涨停池实时数据暂不可用")
        # ②b 板块红绿榜
        try:
            bdf = ds.industry_boards()
            if bdf is not None and not bdf.empty and "涨跌幅" in bdf.columns:
                bb = bdf[["板块名称", "涨跌幅"]].copy()
                bb["涨跌幅"] = bb["涨跌幅"].astype(float)
                top = bb.sort_values("涨跌幅", ascending=False).head(3)
                bot = bb.sort_values("涨跌幅").head(3)
                lines.append("② 板块红榜：" + "、".join(f"{r['板块名称']} {r['涨跌幅']:+.1f}%" for _, r in top.iterrows()))
                lines.append("   板块绿榜：" + "、".join(f"{r['板块名称']} {r['涨跌幅']:+.1f}%" for _, r in bot.iterrows()))
        except Exception:
            lines.append("② 板块行情暂不可用")
        # ③ 晨盘候选异动
        try:
            items = list(patternwatch.state.last_new or []) if patternwatch.state.date == eff["date"] else []
            if items:
                lines.append(f"③ 上午候选/形态异动 {len(items)} 条：" +
                             "、".join(f"{x.get('name')}({x.get('pattern')})" for x in items[:5]) +
                             ("…" if len(items) > 5 else ""))
            else:
                lines.append("③ 上午候选/形态异动：无")
        except Exception:
            pass
        # ④ 持仓快照（含表格行）
        rows = []
        holdings = [h for h in cfg2.holdings if len(h) == 6 and h.isdigit()]
        labels = {}
        try:
            quotes = ds.fresh_quote_map(holdings, eff["date"]) if holdings else {}
            names = ds.stock_code_names() if holdings else {}
            for h in holdings:
                q = quotes.get(h) or {}
                nm = next((str(n).strip() for n in (q.get("name"), names.get(h))
                           if n and str(n).strip() not in ("", h, "操作纪律", "nan", "--")), h)
                labels[h] = f"{nm}({h})" if nm != h else h
                if not q.get("price"):
                    continue
                pct = q["change_pct"]
                lines.append(f"④ 持仓 {labels[h]} 现价{q.get('price')} {pct:+.2f}%")
                rows.append({"strategy": "持仓", "stage": "watch", "stage_label": "持仓",
                             "code": h, "name": nm, "price": q.get("price"),
                             "change_pct": pct, "quote_time": q["quote_time"], "direction": "down" if pct < 0 else "up",
                             "reasons": ["午盘快照"]})
        except Exception:
            lines.append("④ 持仓行情暂不可用")
        # 操作纪律卡（每只持仓：关键价位+四条纪律）
        try:
            for h in holdings:
                cost = float(cfg2.holding_costs.get(h) or 0)
                if cost <= 0:
                    continue
                card = sellwatch.position_plan(h, cost)
                if not card.get("success"):
                    continue
                lv = card.get("levels", {})
                lines.append(f"【操作纪律·{labels.get(h, h)}｜成本 {cost:g}｜{card.get('last_date')} 参考价 {card.get('last_close')}"
                             f"（持仓浮动 {card.get('pnl_pct'):+.2f}%）】")
                lines.append(f"   生命线 {lv.get('life_line')}｜软止损 {lv.get('soft_stop')}"
                             f"｜硬止损 {lv.get('hard_stop')}｜MA10 {lv.get('ma10')}｜第一压力 {lv.get('resist')}")
                for rr in card.get("rules", []):
                    lines.append("   · " + rr)
        except Exception as _pe:  # noqa: BLE001
            lines.append(f"（操作纪律卡生成失败：{str(_pe)[:40]}）")
        # ⑤ 午后展望
        try:
            ign = ds.ignition_premium(eff["date"])
            med = ign.get("median")
            th = float(cfg2.market_regime.ignition_threshold)
            if med is not None and med >= th:
                lines.append("⑤ 午后展望：上午已达标点火——14:00/14:40 推送照常，注意炸板率与板块分化。")
            else:
                lines.append("⑤ 午后展望：上午未达标——若午后中位溢价升破阈值，点火监控约1分钟内会提醒。")
        except Exception:
            pass
        title = f"【午盘复盘】{now_hm} 上午小结（候选/持仓/板块/点火）"
        body = "\n".join(lines)
        notifications.add(title, body, rows, kind="pattern")
        if cfg2.notification:
            notifier.broadcast(cfg2.notification, title, body, rows)
        print(f"[scheduler] 午盘复盘已发送（持仓行 {len(rows)}）")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 午盘复盘失败: {exc}")


def _oversold_job() -> None:
    """超跌反转盘中提醒：市场5日动量<-5%时，在指定时点播报超跌状态+入场窗口判断。

    超跌+点火=反转黄金坑（回测：8月爆发月、9-14单日+13.74% 均从此环境启动）。
    """
    try:
        if ds.market_status()["status"] not in ("trading", "lunch"):
            return
        cfg2 = load_config()
        if not cfg2.scan.oversold_alert_enabled:
            return
        eff = ds.effective_trading_date()
        today = str(eff["date"])
        if "-" not in today:
            today = f"{today[:4]}-{today[4:6]}-{today[6:8]}"
        dts = replay.trading_dates()
        prev_list = [x for x in dts if x < today]
        if not prev_list:
            return
        prev = prev_list[-1]
        mom = replay.market_momentum(5).get(prev)
        oversold_th = float(cfg2.market_regime.momentum_dead_low)  # -5.0 超跌线
        if mom is None or mom >= oversold_th:
            return  # 未超跌 → 静默（不发邮件）
        now_hm = datetime.now().strftime("%H:%M")
        lines = [f"市场超跌状态确认：等权5日动量 {mom:+.2f}%（超跌线 {oversold_th:g}%）",
                 "此类环境历史上包含反转黄金坑（8月爆发/9-14单日+13.74% 均从此启动）。"]
        # ① 点火读数
        try:
            ign = ds.ignition_premium(eff["date"])
            med = ign.get("median")
            th_ig = float(cfg2.market_regime.ignition_threshold)
            state_s = "已达标" if (med is not None and med >= th_ig) else "未达标"
            lines.append(f"① 点火读数：{ign.get('prev_date', '')} 池今日中位溢价 "
                         f"{med if med is None else format(med, '+.2f')}% → {state_s}")
        except Exception:  # noqa: BLE001
            lines.append("① 点火读数暂不可用")
        # ② 接力候选实时表现
        try:
            r = lanban.candidates()
            codes = [c["code"] for c in r.get("candidates", [])]
            if codes:
                snap = ds.fresh_quote_map(codes, eff["date"]) or {}
                perf = []
                for c in r.get("candidates", [])[:20]:
                    q = snap.get(c["code"]) or {}
                    if q.get("change_pct") is not None:
                        perf.append(f"{c['name']} {float(q['change_pct']):+.1f}%")
                lines.append(f"② 接力候选实时（{len(codes)} 只）： " + "、".join(perf))
        except Exception:  # noqa: BLE001
            pass
        # ③ 入场窗口判断
        try:
            ign = ds.ignition_premium(eff["date"])
            med = ign.get("median")
            th_ig = float(cfg2.market_regime.ignition_threshold)
            if med is not None and med >= th_ig:
                lines.append("③ ⭐超跌+点火同时成立——反转黄金坑入场窗口开启："
                             "按推送信号执行（高置信档优先），生命线纪律不放松。")
            else:
                lines.append("③ 等待点火确认：超跌环境下反转一触即发，点火监控约1分钟级盯守，"
                             "确认后立即提醒。竞价/盘中勿抢跑，等确认信号。")
        except Exception:  # noqa: BLE001
            pass
        title = f"【超跌反转·盘中提醒】{now_hm} 市场5日动量 {mom:+.2f}%（超跌）"
        body = "\n".join(lines)
        notifications.add(title, body, [], kind="pattern")
        if cfg2.notification:
            notifier.broadcast(cfg2.notification, title, body, [])
        print(f"[scheduler] 超跌反转提醒已发送（动量 {mom:+.2f}%）")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 超跌反转提醒失败: {exc}")


def _pct_str(v: Any) -> str:
    """换手/量能展示：None/NaN/inf 一律 '--'，绝不让 nan 进邮件（2026-12-11 修复）。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return "--"
    return "--" if (math.isnan(f) or math.isinf(f)) else (f"{round(f, 2):g}")


def _holdings_digest_job(label: str) -> None:
    """持仓与昨日提醒汇总（11:20 早盘 / 14:45 尾盘）：手持清单式复核邮件。

    独立通道不与其他提醒合并；内容=持仓卖出风控摘要 + 上一交易日提醒复盘
    （尾盘版另附今日已触发提醒）。开关 scan.holdings_digest_enabled。
    """
    try:
        if ds.market_status()["status"] not in ("trading", "lunch"):
            return
        from . import holdingsdigest
        r = holdingsdigest.push_digest(label)
        if r.get("success"):
            print(f"[scheduler] 持仓汇总({label}): 持仓{r.get('n_hold')} 昨提醒{r.get('n_prev')} 今提醒{r.get('n_today')}")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 持仓汇总({label})失败: {exc}")


def _lanban_evening_job() -> None:
    """盘后烂板接力候选（15:25）：等收盘数据刷新完成后发送次日接力名单+接力确认价。"""
    try:
        if ds.market_status()["status"] == "closed":
            return
        import time as _time
        for _ in range(180):  # 刷新线程运行中才等待（最多15分钟）
            if not getattr(replay, "_refreshing", False):
                break
            prog = getattr(replay, "_refresh_progress", {}) or {}
            if prog.get("finished"):
                break
            _time.sleep(5)
        r = lanban.candidates()
        if r.get("date", "").replace("-", "") != ds.effective_trading_date()["date"]:
            print("[scheduler] 烂板接力日线未更新，跳过推送")
            return
        cands = r.get("candidates", [])
        if not cands:
            print("[scheduler] 烂板接力盘后: 无候选")
            return
        cfg2 = load_config()
        lines = [f"数据日：{r.get('date')}｜明日接力候选 {len(cands)} 只（按连板高度排序）",
                 "接力确认价=次日涨停参考价；明日竞价/盘中触及确认价即封板接力（快车道45秒同步提醒）。"]
        rows = []
        for c in cands[:15]:
            tag = "⭐二进三" if c["streak"] == 2 else ("⭐三进四" if c["streak"] == 3 else f"{c['streak']}板")
            grade, cond = lanban.seal_note(c)
            lines.append(f"- {tag} {c['name']}({c['code']}) {c['industry']}｜今日收盘{c['t1_close']}"
                         f"｜确认价 {c['relay_px']}｜量能{_pct_str(c.get('vol_ratio_1d'))}倍"
                         f"｜换手{_pct_str(c.get('turnover_pct'))}%"
                         f"｜封板确定性【{grade}】")
            rows.append({"strategy": "烂板接力", "stage": "watch", "stage_label": tag,
                         "code": c["code"], "name": c["name"], "price": c["t1_close"],
                         "date": r["date"], "change_pct": c.get("change_pct"),
                         "reasons": [f"确认价{c['relay_px']}（触及=封板接力）",
                                     f"量能{_pct_str(c.get('vol_ratio_1d'))}倍·换手{_pct_str(c.get('turnover_pct'))}%",
                                     f"封板确定性{grade}", f"行业{c['industry']}"]})
        lines.append("\n纪律（5 年打板回测口径）：明日竞价高开≥5% 才考虑（缩量锁仓板炸板率 25.5%、"
                     "打板期望 +0.9%、胜率 61%）；高开 2~7% 是鸡肋区（期望 -3.0~-3.8%），不碰；"
                     "低开直接剔除；下午板不打；封不住次日离场。")
        watch = []
        try:
            watch = lanban.first_board_watch(10)
        except Exception as exc:  # noqa: BLE001
            print(f"[scheduler] 一进二观察名单失败: {exc}")
        if watch:
            lines.append("\n【一进二·超跌首板观察】只观察主线，不发买入提醒"
                         "（回测：一进二次日开盘买全样本 -0.51%，仅「低位」分档为正）")
            for x in watch:
                lines.append(f"- {x['name']}({x['code']}) {x['industry']}｜收{x['close']}"
                             f"｜距20日高{x['dist20h']}%｜前5日{x['pre5']}%｜量能{x['vr5']}倍"
                             f"｜观察分{x['score']}")
                rows.append({"strategy": "一进二观察", "stage": "watch", "stage_label": "超跌首板",
                             "code": x["code"], "name": x["name"], "price": x["close"],
                             "change_pct": x["pct"], "date": x["date"],
                             "reasons": [f"距20日高{x['dist20h']}%", f"前5日{x['pre5']}%",
                                         f"量能{x['vr5']}倍", f"行业{x['industry']}"]})
        title = f"【烂板接力·次日候选】{len(cands)} 只（盘后名单）"
        body = "\n".join(lines)
        notifications.add(title, body, rows, kind="pattern")
        if cfg2.notification:
            notifier.broadcast(cfg2.notification, title, body, rows)
        print(f"[scheduler] 烂板接力盘后候选已发送: {len(cands)} 只 + 一进二观察 {len(watch)} 只")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 烂板接力盘后失败: {exc}")


def _lanban_auction_job(final: bool = False) -> None:
    """撮合前统一竞价候选，包含烂板接力。"""
    _run_auction_buy("preview", "竞价候选", final)


def _auction_buy_prepare_job(final: bool = False) -> None:
    _run_auction_buy("prepare", "竞价候选预计算", final)


def _run_auction_buy(phase: str, label: str, final: bool) -> None:
    try:
        from . import auctionbuy
        result = auctionbuy.prepare() if phase == "prepare" else auctionbuy.check(phase)
        if final and result.get("needs_prepare"):
            result = auctionbuy.prepare()
            if result.get("success"):
                result = auctionbuy.check(phase)  # 再次校验窗口和报价时效
        if result.get("success"):
            return
        reason = result.get("reason") or "、".join(result.get("errors", []))
    except Exception as exc:  # noqa: BLE001
        reason = str(exc)[:200]
    print(f"[scheduler] {label}失败: {reason}")
    if final:
        _system_email(f"【盘前异常】{label}失败", reason)


def _schedule_auction_buy(cfg) -> None:
    # start与refresh共用，避免新增/关闭配置后任务表不一致。
    for jid in ("auction_buy_prepare", "early_review", "lanban_auction",
                "auction_buy_prepare_retry", "early_review_retry", "lanban_auction_retry"):
        if _scheduler.get_job(jid):
            _scheduler.remove_job(jid)
    if not cfg.scan.auction_buy_enabled:
        return
    jobs = [("auction_buy_prepare", _auction_buy_prepare_job, "09:18", "09:19"),
            ("lanban_auction", _lanban_auction_job, cfg.scan.lanban_auction_time, "09:24"),
            ("early_review", _early_review_job, cfg.scan.early_review_time, "09:28")]
    for jid, fn, configured, retry in jobs:
        lo, hi, fallback = (("09:20", "09:25", "09:23") if jid == "lanban_auction"
                            else ("09:25", "09:30", "09:26"))
        if jid != "auction_buy_prepare" and not lo <= configured < hi:
            configured = fallback
        first = datetime.strptime(configured, "%H:%M")
        times = {first.strftime("%H:%M")}
        if retry > first.strftime("%H:%M"):
            times.add(retry)
        for i, hm in enumerate(sorted(times)):
            h, m = map(int, hm.split(":"))
            _scheduler.add_job(
                fn, trigger=CronTrigger(day_of_week="mon-fri", hour=h, minute=m, timezone="Asia/Shanghai"),
                id=jid if i == 0 else f"{jid}_retry", replace_existing=True,
                kwargs={"final": i == len(times) - 1},
                max_instances=1, coalesce=True, misfire_grace_time=15,
            )


def _war_map_job() -> None:
    """盘前作战地图：候选名单+生命线+昨日情绪背景（休市日跳过）。"""
    try:
        if ds.market_status()["status"] == "closed":
            return
        r = patternwatch.war_map()
        if not r.get("success"):
            raise RuntimeError(r.get("error") or "作战地图生成失败")
        s = r.get("sentiment") or {}
        ghost_rows = []
        lines = [f"昨日（{r['prev_date']}）市场情绪：炸板率 {s.get('bomb_rate', '--')}%"
                 f"（闸门阈值 {s.get('bomb_max'):g}%）、市场最高板 {s.get('max_streak', '--')} 板"]
        br = s.get("bomb_rate")
        if br is not None and br > float(s.get("bomb_max") or 45):
            lines.append("⚠️ 昨日炸板率过高：今日即使点火，开仓闸门也会拦截——今日以观察为主，降低预期。")
        else:
            lines.append("昨日分歧可控：若盘中点火确认，按纪律执行（信号以推送为准）。")
        lines.append(f"\n【反包候选 {r['n_candidates']} 只·展示前{len(r['candidates'])}只】"
                     f"（有前板取涨停日高低价中点，无前板取洗盘日收盘）")
        for c in r.get("candidates", []):
            lines.append(f"- {c['name']}({c['code']}) {c['industry']}｜昨收{c['prev_close']}"
                         f"｜生命线{c['life_line']}（洗盘日{c['wash_date'][5:]}）")
        # 鬼手抄底·5日内信号股（反弹延续关注；快车道45秒会盯二次启动）
        try:
            from . import tdxwatch as _tw
            lx = _tw.latest_signals(5)
            if lx.get("date") != r["prev_date"]:
                lx = {}
            nm_map = ds.stock_code_names()
            dip = []
            for c, v in (lx.get("signals") or {}).items():
                hit = next((x for x in v if x.get("signal") == "鬼手抄底"), None)
                if hit:
                    dip.append({"code": c, "name": nm_map.get(c, c), "days_ago": hit.get("days_ago", 0)})
            dip.sort(key=lambda x: x["days_ago"])
            if dip:
                lines.append(f"\n【鬼手抄底·5日内信号 {len(dip)} 只】（反弹延续关注；二次放量上攻则升级，快车道会提醒）")
                for x in dip[:10]:
                    lines.append(f"- {x['name']}({x['code']}) {x['days_ago']}日前信号")
                    ghost_rows.append({"strategy": "鬼手抄底", "stage": "watch",
                                       "stage_label": "抄底信号", "code": x["code"],
                                       "name": x["name"], "price": "", "change_pct": None,
                                       "reasons": [f"{x['days_ago']}日前触发，5日反弹窗口有效"]})
        except Exception as _e:  # noqa: BLE001
            lines.append(f"\n（鬼手指标列表暂不可用：{str(_e)[:40]}）")
        lines.append("\n提醒：候选≠买入信号；候选爆发时快车道45秒内提醒，"
                     "确认以点火确认+尾盘推送为准。")
        title = f"【盘前作战地图】{r['prev_date']} 情绪背景 + {r['n_candidates']} 只反包候选"
        body = "\n".join(lines)
        rows = [{"strategy": "反包候选", "stage": "watch", "stage_label": "候选",
                 "code": c["code"], "name": c["name"], "price": c["prev_close"],
                 "date": r["prev_date"], "change_pct": c.get("change_pct"),
                 "reasons": [f"生命线{c['life_line']}（洗盘日{c['wash_date'][5:]}）", f"行业{c['industry']}"]}
                for c in r.get("candidates", [])]
        rows.extend(ghost_rows)
        notifications.add(title, body, rows, kind="pattern")
        cfg2 = load_config()
        if cfg2.notification:
            notifier.broadcast(cfg2.notification, title, body, rows)
        print(f"[scheduler] 作战地图已发送: {r['n_candidates']} 只候选")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 作战地图失败: {exc}")
        _system_email("【盘前异常】作战地图失败", str(exc)[:200])

def _wzq_job() -> None:
    """弱转强观察池：收盘后筛巨量炸板名单并推送（休市日跳过）。"""
    try:
        if ds.market_status()["status"] not in ("trading", "after_hours"):
            return
        r = wzqwatch.run_watch(push=True)
        print(f"[scheduler] 弱转强观察池: {r.get('total', '?')} 只")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 弱转强观察池失败: {exc}")


def _repair_kline_job() -> None:
    """晚间、次日盘前补查，已有最新完整日线时不重复拉取。"""
    target = replay.completed_date()
    end = replay.cache_status()["end_date"] or ""
    if end.replace("-", "") < target:
        result = replay.refresh(end_date=target)
        print(f"[scheduler] K线补查 {end} → {target}: {result.get('message')}")


def _cache_refresh_job() -> None:
    """收盘后刷新全市场K线缓存（休市日跳过）。"""
    try:
        if ds.market_status()["status"] == "closed":
            return
        r = replay.refresh()
        print(f"[scheduler] K线缓存刷新: {r.get('message')}")
        # 预热市场情绪统计（炸板率/最高板）：次日 14:00 推送的炸板闸门首查
        # 不用现场加载全市场K线（进程重启后冷启动可达分钟级）。refresh 为异步
        # 线程，有界轮询等它跑完再预热（最多 15 分钟，超时则放弃由首查自算）。
        import time as _time
        for _ in range(180):  # 刷新线程运行中才等待（最多15分钟）
            if not getattr(replay, "_refreshing", False):
                break
            prog = getattr(replay, "_refresh_progress", {}) or {}
            if prog.get("finished"):
                break
            _time.sleep(5)
        st = replay.market_sentiment()
        print(f"[scheduler] 情绪统计预热: {len(st)} 个交易日")
        # 预热通达信指标（鬼手抄底5日窗口）：次日快车道/作战地图首查不冷启动
        lx = tdxwatch.latest_signals(5)
        print(f"[scheduler] 通达信指标预热: {len(lx.get('signals', {}))} 只")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] K线缓存刷新失败: {exc}")


def _signal_eval_job() -> None:
    """信号验证闭环·结果回填（默认15:30，须晚于K线缓存刷新）：离线回填 T+1/5/10 结果。"""
    try:
        if ds.market_status()["status"] == "closed":
            return
        tdate = ds.effective_trading_date()["date"]
        if not scanstore.claim_once(f"signal_eval_{tdate}"):
            print("[scheduler] 信号结果回填已有进程执行（防重跳过）")
            return
        bars = dict(replay._load_bars())
        try:
            # ETF 信号的 bars 在 etf_cache（代码前缀与个股不冲突，合并覆盖两类信号）
            for c, df in etfwatch._load_bars().items():
                bars.setdefault(c, df)
        except Exception:  # noqa: BLE001
            pass
        r = signalstore.resolve_pending(bars=bars, keep_days=load_config().scan.signal_keep_days)
        print(f"[scheduler] 信号结果回填: 新完成{r['resolved_new']} "
              f"待验证{r['pending']} 无数据{r['no_data']} 清理{r['pruned_files']}个文件")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 信号结果回填失败: {exc}")


def _sentiment_job() -> None:
    """情绪面板（15:18，收盘数据后）：六态周期标签 + 仓位系数建议。

    可靠性修复（v2.0.34）：12-03 起曾因「收盘日线未就绪」当天不重试而连续缺报
    （历史冰点日因此没有收到任何冰点通知）——未就绪时原地重试 90s×8（约12分钟），
    仍失败才放弃，保证冰点期判定当天必达。
    """
    try:
        if ds.market_status()["status"] == "closed":
            return
        r: dict = {}
        for i in range(8):
            r = sentimentwatch.push()
            if not r.get("error"):
                print(f"[scheduler] 情绪面板: {r.get('state')} ×{r.get('coef')}")
                return
            if i < 7:
                _time.sleep(90)
        print(f"[scheduler] 情绪面板失败(重试8次): {r.get('error')}")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 情绪面板失败: {exc}")


def _bingdian_job() -> None:
    """冰点雷达（每10分钟，仅交易时段）：预估 mom5 触冰点阈值 → 抄底候选合并邮件。"""
    try:
        r = bingdianwatch.poll()
        if r.get("est") is not None and r.get("candidates"):
            print(f"[scheduler] 冰点雷达: 预估 {r['est']}% 已推送候选")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 冰点雷达失败: {exc}")


def _bingdian_tail_job() -> None:
    """冰点雷达尾盘版（14:35）：终版抄底候选 + 执行口径，独立每日防重。"""
    try:
        r = bingdianwatch.tail_check()
        if r.get("kind") == "tail":
            print(f"[scheduler] 冰点雷达尾盘: 预估 {r['est']}% 已推送终版候选")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 冰点雷达尾盘失败: {exc}")


def _tailpick_job(label: str = "尾盘") -> None:
    """尾盘优选（14:35 / 15:38 明日候选版）：≤4 只个股 + ETF 建议，邮件推送。"""
    try:
        from . import tailpick
        r = tailpick.push(label)
        if r.get("success"):
            print(f"[scheduler] {label}优选: {len(r.get('stocks') or [])} 只已推送")
        else:
            print(f"[scheduler] {label}优选: {r.get('reason')}")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] {label}优选失败: {exc}")


def _tailpick_watch_job() -> None:
    """低吸提醒（每分钟，仅交易时段）：昨日候选回落进买入区间/破位即推送。

    区间与止损由 15:38「明日候选」自动生成（tailpick.persist_buy_watch），
    生成日不触发，次日首个交易会话激活；每标的「进区间」「破位」各至多提醒一次。
    """
    try:
        from . import tailpick
        r = tailpick.watch_check()
        if r.get("alerts"):
            print(f"[scheduler] 低吸提醒: {len(r['alerts'])} 条")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 低吸提醒失败: {exc}")


def _duanban_refresh_job() -> None:
    """断板登记（15:30 盘后）：昨日涨停池连板≥2 ∩ 今日未封板 → 落盘观察名单。"""
    try:
        from . import duanbanwatch
        r = duanbanwatch.refresh()
        if r.get("success"):
            print(f"[scheduler] 断板登记: {r.get('kept')}/{r.get('total')} 只")
        else:
            print(f"[scheduler] 断板登记: {r.get('reason')}")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 断板登记失败: {exc}")


def _duanban_auction_job() -> None:
    """断板弱转强（9:27 竞价）：昨日断板票竞价高开分层（秒板档/主档/观察）。"""
    try:
        if load_config().scan.auction_buy_enabled:
            return  # 已合并进提前提醒与撮合复核，避免重复旧口径邮件。
        from . import duanbanwatch
        r = duanbanwatch.auction_check()
        if r.get("alerts"):
            print(f"[scheduler] 断板弱转强: {len(r['alerts'])} 条")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 断板弱转强失败: {exc}")


def _auction_job() -> None:
    """竞价承接扫描（9:26，集合竞价后开盘前）：持仓/标的池/ETF 量价分层处置指引。"""
    try:
        if ds.market_status()["status"] == "closed":
            return
        r = auctionwatch.auc_scan()
        print(f"[scheduler] 竞价承接: 个股{len(r.get('stocks', []))} ETF{len(r.get('etfs', []))}")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 竞价承接失败: {exc}")


def _etf_refresh_job() -> None:
    """ETF K线缓存刷新（15:12，晚于个股 15:10；休市日跳过）。"""
    try:
        if ds.market_status()["status"] == "closed":
            return
        r = etfwatch.refresh()
        print(f"[scheduler] ETF缓存刷新: ok={len(r['ok'])} fail={len(r['fail'])}")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] ETF缓存刷新失败: {exc}")


def _etf_intraday_job() -> None:
    """ETF 盘中预警（每5分钟，仅交易时段）：跌破中轨/触及突破位的提前知会。"""
    try:
        if ds.market_status()["status"] not in ("trading",):
            return
        r = etfwatch.intraday_check()
        if r.get("alerts"):
            print(f"[scheduler] ETF盘中预警: {len(r['alerts'])} 条")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] ETF盘中预警失败: {exc}")


def _etf_freeze_job() -> None:
    """ETF 盘中冰点快报（默认14:40，仅交易时段；每日至多一次，claim_once 防重）。"""
    try:
        if ds.market_status()["status"] != "trading":
            return
        tdate = ds.effective_trading_date()["date"]
        if not scanstore.claim_once(f"etf_freeze_{tdate}"):
            return
        r = etfwatch.freeze_intraday()
        if r.get("hits"):
            print(f"[scheduler] ETF盘中冰点快报: {len(r['hits'])} 只")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] ETF盘中冰点快报失败: {exc}")


def _etf_preconfirm_job() -> None:
    """ETF 收盘前预确认（默认14:45，仅交易时段；每日至多一次）。

    只预告「若收盘守住/不收回，今晚会确认什么」，不产生买卖点——
    执行仍以 15:20 收盘复核为准。放在 14:45 是为了留出最后 15 分钟的决策时间。
    """
    try:
        if ds.market_status()["status"] != "trading":
            return
        tdate = ds.effective_trading_date()["date"]
        if not scanstore.claim_once(f"etf_preconfirm_{tdate}"):
            return
        r = etfwatch.etf_preconfirm()
        n = sum(len(r.get(k) or []) for k in ("buy", "sell", "near"))
        if n:
            print(f"[scheduler] ETF预确认: 买{len(r.get('buy') or [])}/"
                  f"卖{len(r.get('sell') or [])}/临界{len(r.get('near') or [])}")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] ETF预确认失败: {exc}")


def _etf_scan_job() -> None:
    """ETF 策略扫描推送（15:20 收盘确认口径，信号次日执行；跨进程防重）。"""
    try:
        if ds.market_status()["status"] == "closed":
            return
        tdate = ds.effective_trading_date()["date"]
        if not scanstore.claim_once(f"etf_scan_{tdate}"):
            print("[scheduler] ETF扫描已有进程执行（防重跳过）")
            return
        etfwatch._flush_intraday_buffer(load_config(), force=True)
        r = etfwatch.scan()
        print(f"[scheduler] ETF扫描: 信号 {len(r.get('signals', []))} 条")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] ETF扫描失败: {exc}")


def _etf_fund_job() -> None:
    """ETF 资金监控（默认 60 秒，仅交易时段）：主力净流入/主动买卖/折溢价驱动的买卖提醒。

    与 _etf_intraday_job（5 分钟、价格硬线）互补：
    价格告诉你"到了位置"，资金告诉你"这波是谁在买/卖"。两者各自去重，不会互相吞信号。
    """
    try:
        if ds.market_status()["status"] not in ("trading",):
            return
        r = etfwatch.fund_alerts()
        if r.get("alerts"):
            print(f"[scheduler] ETF资金预警: {len(r['alerts'])} 条")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] ETF资金预警失败: {exc}")


def _etf_auction_fund_job() -> None:
    """ETF 竞价资金判断（9:26:30，晚于个股竞价扫描 30 秒，避免两封邮件挤在一起）。"""
    try:
        if ds.market_status()["status"] == "closed":
            return
        tdate = ds.effective_trading_date()["session_date"]
        if not scanstore.claim_once(f"etf_auction_{tdate}"):
            return
        r = etfwatch.auction_fund()
        print(f"[scheduler] ETF竞价资金: {len(r.get('items', []))} 只")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] ETF竞价资金失败: {exc}")


def run_market_push(push_time: str | None = None, source: str = "系统定时") -> dict[str, Any]:
    """执行一次全市场扫描 + 站内通知 + 邮件推送（成功后落盘为「上一次全市场机会」）。"""
    result = market_scan.scan_market(push_time=push_time)
    if not result.get("success"):
        return result
    market_scan.persist_last_scan(result, source)
    # 信号验证闭环：trigger 级信号落盘（record_batch 内部过滤 watch/板块行）
    try:
        signalstore.record_batch(result.get("signals", []), source="market_scan")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 全市场信号落盘失败: {exc}")

    signals = result.get("signals", [])
    label = push_time or datetime.now().strftime("%H:%M")
    scan_label = result.get("scan_date_label") or ""
    closed_note = "（休市，取最近交易日收盘数据）" if result.get("is_closed") else ""
    # 1) 站内通知（无信号不写）
    notice = notifications.add_market_signals(label, signals, scan_label)

    # 2) 邮件推送
    pushed = 0
    cfg = load_config()
    if signals and cfg.notification:
        trigger_n = result.get("trigger_count", 0)
        watch_n = result.get("watch_count", 0)
        strong_n = sum(1 for s in signals if s.get("strategy") == "强势续攻")
        pullback_n = sum(1 for s in signals if s.get("strategy") == "涨停回调")
        title = f"【全市场主升浪】{scan_label} {label} 放量启动 {trigger_n} / 观察中 {watch_n}"
        content = (
            f"推送时点：{datetime.now().strftime('%Y-%m-%d ' + label)}\n"
            f"数据交易日：{scan_label}{closed_note}\n"
            f"候选股票：{result.get('candidates', 0)} 只（截止该交易日的近20日涨停池）\n"
            f"放量启动 {trigger_n} 条 / 观察中 {watch_n} 条\n"
            f"其中 强势续攻 {strong_n} 条（缩量整理或不回头续板后放量）、"
            f"涨停回调 {pullback_n} 条（缩量洗盘守住生命线）\n"
            f"表格含量比、换手率、主力净流入，红涨绿跌。"
        )
        ign = result.get("ignition") or {}
        if ign.get("today_zt") is not None:
            tier_label = {"full": "全仓档（广度普涨，信号胜率回测82.7%）",
                          "probe": "试错档（建议1/4仓位，广度不足胜率回测19.8%）"}.get(
                ign.get("size_tier"), "档位未知")
            content += (
                f"\n【广度档位】今日涨停 {ign['today_zt']} 家（阈值 {ign.get('tier_th', 100)}）→ {tier_label}。"
            )
            # 置信档位汇总（2026-11-25 因子研究：板块效应×情绪高度 → 高置信档回测86.6%）
            if signals:
                n_high = sum(1 for s in signals if s.get("confidence") == "high")
                n_norm = sum(1 for s in signals if s.get("confidence") == "normal")
                n_probe = sum(1 for s in signals if s.get("confidence") == "probe")
                content += (
                    f"\n【置信档位】高置信 {n_high} 只（同板块涨停≥4∧市场高度≥7，回测86.6%，建议3x）、"
                    f"普通 {n_norm} 只（建议1x）"
                    + (f"、试错 {n_probe} 只（建议0.5x）" if n_probe else "")
                    + "；档位仅为历史回测分层，非收益承诺。"
                )
            # 资金分配建议（用户自管仓位，系统不预留）：按 available_capital 给具体组合
            cap_amt = float(getattr(cfg, "available_capital", 0) or 0)
            if cap_amt > 0:
                try:
                    al = market_scan.recommend_allocation(
                        signals, cap_amt,
                        max_count=int(getattr(cfg, "alloc_max_count", 0) or 0),
                        commission_rate=float(getattr(cfg, "commission_rate", 0.00025) or 0.00025),
                        commission_min=float(getattr(cfg, "commission_min", 5.0) or 0))
                    if al.get("alloc"):
                        content += (f"\n【资金分配建议】可用 {al['capital']:g} 元 → 建议 {len(al['alloc'])} 只"
                                    f"（目标每只约 {al['capital'] / max(1, al['n_target']):g} 元，行业分散）")
                        for a in al["alloc"]:
                            conf = a.get("confidence_label") or ""
                            content += (f"\n- ★ {a['name']}({a['code']}) 扫描价{a['price']}"
                                        f"｜{a['lots']}手={a['shares']}股≈{a['amount']:g}元"
                                        + (f"｜{conf}" if conf else ""))
                        content += (f"\n合计投入约 {al['invested']:g} 元，留存现金约 {al['residual']:g} 元，"
                                    f"双边佣金约 {al['fee_est']:g} 元（按你的佣金参数估算）。"
                                    + (f"（{al['note']}）" if al.get("note") else "") +
                                    "\n仅为按最小交易单位的参考开局，仓位由你自行控制。")
                    else:
                        content += (f"\n【资金分配建议】可用 {cap_amt:g} 元：今日信号价格超出可买范围"
                                    f"（单只最低需 100股×现价），无法按 {al['n_target'] if isinstance(al, dict) else 1} 只组合建仓。")
                except Exception:  # noqa: BLE001
                    pass
        # 主推精选（结构化分散参考，非alpha承诺）：盈利优先→行业分散→取前3只。
        # 数据背景：点火日内按任何单一维度精选（低价/营收增速/强度）均不优于等权，
        # 此段只为资金有限时提供 2-4 只的分散结构；档位（全仓/试错）才是已验证的分层。
        trig_all = [s for s in signals if s.get("stage") == "trigger"]
        if trig_all:
            picks, seen_ind = [], set()
            # 高置信优先入精选（回测86.6%），其余按盈利优先+行业分散
            for s in sorted(trig_all, key=lambda x: (
                    x.get("confidence") != "high",
                    not x.get("profit_pos"), -(x.get("rev_yoy") if x.get("rev_yoy") is not None else -999),
                    -x.get("strength", 0))):
                ind = s.get("industry") or s.get("code", "")
                if ind in seen_ind:
                    continue
                seen_ind.add(ind)
                picks.append(s)
                if len(picks) >= 3:
                    break
            if picks:
                content += "\n【主推精选·结构化分散参考】（高置信优先+盈利+行业分散；非买入承诺，防守位以信号详情为准）"
                for s in picks:
                    ry = s.get("rev_yoy")
                    fund = f"营收{'--' if ry is None else format(ry, '+.0f') + '%'}"
                    pp = "盈利" if s.get("profit_pos") else ("未知" if s.get("profit_pos") is None else "亏损")
                    conf = s.get("confidence_label") or ""
                    content += (f"\n- ★ {s.get('name', '')}({s.get('code', '')}) 扫描价{s.get('price', '')}"
                                f"｜{fund}｜{pp}｜{s.get('industry', '--')}"
                                + (f"｜{conf}" if conf else ""))

        # 逐票命中原因（战法+指标级理由+基本面），让邮件正文自带"为什么买"
        trig = [s for s in signals if s.get("stage") == "trigger"][:10]
        if trig:
            content += "\n【买入理由明细】"
            for s in trig:
                fund = ""
                ry = s.get("rev_yoy")
                pp = s.get("profit_pos")
                if ry is not None:
                    fund += f"｜营收同比{ry:+.0f}%"
                if pp is not None:
                    fund += f"｜{'盈利' if pp else '亏损'}"
                if s.get("industry"):
                    fund += f"｜{s['industry']}"
                conf = s.get("confidence_label") or ""
                content += (f"\n- {s.get('name', '')}({s.get('code', '')})【{s.get('strategy', '')}·"
                            f"{s.get('stage_label', '放量启动')}】扫描价{s.get('price', '')}{fund}"
                            + (f"｜{conf}" if conf else "")
                            + f"：{'；'.join(s.get('reasons', []))}")
        if ds.cache.is_degraded("fund_flow_map"):
            content += "\n（资金流数据源降级中，净流入可能显示为 --）"
        results = notifier.broadcast(cfg.notification, title, content, signals,
                                     notice_id=notice["id"] if notice else None)
        pushed = sum(1 for r in results if r["success"])

    return {
        **result,
        "notice_id": notice["id"] if notice else None,
        "pushed_channels": pushed,
        "push_time": label,
    }


def _mail_rows(signals: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    """把不同模块的记录转成邮件表格通用结构。"""
    rows: list[dict[str, Any]] = []
    for s in signals:
        if kind == "yesterday":
            rows.append(s)
            continue
        level = "风险升级" if s.get("price_stage", 0) >= 2 else s.get("level", "")
        rows.append({
            "code": s.get("code", ""),
            "name": s.get("name", ""),
            "price": s.get("price", "--"),
            "change_pct": s.get("change_pct"),
            "quote_time": s.get("quote_time"), "date": s.get("date"),
            "volume_ratio": s.get("volume_ratio"),
            "turnover": s.get("turnover"),
            "net_inflow": s.get("net_inflow"),
            **({"stage": "watch"} if level == "观察" else {"direction": "down"}),
            "strategy": s.get("strategy", ""),
            "stage_label": f"{level}·{s.get('strategy', '')}",
            "reasons": s.get("reasons", []),
        })
    return rows


def run_yesterday_push(push_time: str, source: str = "系统定时") -> dict[str, Any]:
    """昨日涨停跟进简报：扫描 + 站内通知 + 邮件（成功后落盘为「上一次昨日涨停」）。"""
    result = yesterday.scan_yesterday(source=source)
    if not result.get("success"):
        return result
    title, body, mail_rows = yesterday.brief_lines(result)
    notices = notifications.add(title, f"[{push_time}] {body}", mail_rows, kind="yesterday")
    cfg = load_config()
    pushed = 0
    if cfg.notification:
        content = f"推送时点：{push_time}\n{body}"
        results = notifier.broadcast(cfg.notification, f"[{push_time}] {title}", content, mail_rows,
                                     notice_id=notices["id"])
        pushed = sum(1 for r in results if r["success"])
    return {**result, "notice_id": notices["id"], "pushed_channels": pushed, "push_time": push_time}


def _group_sell_alerts(signals: list[dict]) -> list[dict]:
    """同批通知每只股票一行，原始信号仍按策略分别记录。"""
    groups: dict[str, list[dict]] = {}
    for s in signals:
        groups.setdefault(s["code"], []).append(s)
    rows = []
    for group in groups.values():
        if len(group) == 1:
            rows.append(group[0])
            continue
        strongest = max(group, key=lambda s: s.get("price_stage", 0))
        reasons = dict.fromkeys(r for s in group for r in s["reasons"]
                                if r not in ("盘中首次预警", "盘中风险升级"))
        rows.append({**strongest, "strategy": "、".join(dict.fromkeys(s["strategy"] for s in group)),
                     "reasons": list(reasons), "exit_alert": any(s.get("exit_alert") for s in group)})
    return rows


def run_sell_alert(mode: str, *, price_only: bool = False) -> dict[str, Any]:
    """持仓卖出提醒：盘中预警 / 尾盘确认。

    用户要求卖出信号「至少通知 2 次」：尾盘确认命中后按 sell.notify_times
    （默认 2）连续发送多提醒（第1次完整理由 + 后续纪律复核），盘中预警为提前提示另算。
    """
    result = sellwatch.scan(mode, price_only=price_only)
    if not result.get("signals"):
        return result
    # 用户可能在扫描进行中取消持仓：一律以最新配置为准过滤，取消票的信号不落盘不推送
    held = {str(c) for c in load_config().holdings}
    dropped = [s for s in result["signals"] if str(s.get("code")) not in held]
    live = [s for s in result["signals"] if str(s.get("code")) in held]
    if dropped:
        print(f"[scheduler] 丢弃 {len(dropped)} 条已取消持仓的卖出信号: "
              f"{[s.get('code') for s in dropped]}")
        result["signals"] = live
        result["new_count"] = len(live)
    if not live:
        return result
    watches = [s for s in live if s.get("level") == "观察"]
    signals = [s for s in live if s.get("level") != "观察"]
    cfg = load_config()
    times = max(1, int(cfg.sell.notify_times)) if mode in ("confirm", "limit") else 1
    # 信号验证闭环：卖出预警落盘（down 信号 r<0 算验证正确）
    try:
        if signals:
            signalstore.record_batch(_mail_rows(signals, "sell"), source="sell")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 卖出信号落盘失败: {exc}")
    signals = _group_sell_alerts(signals)
    rows = _mail_rows(signals, "sell")
    names = "、".join(f"{s['name']}({s['code']})" for s in signals[:10])
    pushed = 0
    titles: list[str] = []
    for i in range(times if signals else 0):
        # 每轮推送前复核持仓：第1封邮件发出后用户取消持仓 → 剩余提醒自动终止，
        # 已取消票从标题/正文/表格中剔除（2026-12-20 修复）
        held_now = {str(c) for c in load_config().holdings}
        still = [s for s in signals if str(s.get("code")) in held_now]
        if not still:
            break
        if len(still) != len(signals):
            signals = still
            names = "、".join(f"{s['name']}({s['code']})" for s in signals[:10])
            rows = _mail_rows(signals, "sell")
        label = {"intraday": "盘中预警", "confirm": "尾盘确认", "limit": "14:45 涨停日中点复核"}[mode]
        if i:
            label += f"·第{i + 1}次提醒"
        urgent = "要跑 · " if any(s.get("exit_alert") for s in signals) else ""
        if any(s.get("price_stage", 0) >= 2 for s in signals):
            label += "·风险升级"
        title = f"【持仓卖出{label}】{urgent}{len(signals)} 只持仓触发风险信号"
        if i == 0:
            body = "\n".join(
                f"{s['name']}({s['code']}) {s['strategy']}：{' + '.join(s['reasons'])}"
                for s in signals[:10]
            )
        else:
            body = (f"再次提醒：{names} 已触发卖出确认，请按纪律执行，避免因遗漏造成损失。\n"
                    f"（第 {i + 1}/{times} 次提醒）")
        notifications.add(title, body, rows, kind="sell")
        titles.append(title)
        if cfg.notification:
            results = notifier.broadcast(cfg.notification, title, body, rows)
            pushed += sum(1 for r in results
                          if isinstance(r, dict) and r.get("success"))
    # 观察级推送前同样复核持仓（确认段推送期间也可能发生取消）
    held_now = {str(c) for c in load_config().holdings}
    watches = [s for s in watches if str(s.get("code")) in held_now]
    if watches:
        strategies = "、".join(dict.fromkeys(s["strategy"] for s in watches))
        title = f"【持仓观察】{strategies} · {len(watches)} 只"
        body = "\n".join(f"{s['name']}({s['code']}) {' + '.join(s['reasons'])}" for s in watches)
        rows = _mail_rows(watches, "sell")
        notifications.add(title, body, rows, kind="watch")
        titles.append(title)
        if cfg.notification:
            results = notifier.broadcast(cfg.notification, title, body, rows)
            pushed += sum(1 for r in results
                          if isinstance(r, dict) and r.get("success"))
    return {**result, "pushed_channels": pushed,
            "title": titles[0] if titles else "",
            "notify_times": len(titles), "notify_titles": titles}


def _job(push_time: str, heartbeat: bool = False) -> None:
    """heartbeat=True（末次推送时点）时：无信号也发系统正常邮件，扫描抛错发异常邮件。"""
    try:
        # 休市日不触发（cron 每日都会到点）：周五信号周五已推送，周末/节假日
        # 若无闸门会拿最近交易日数据重复推送（2026-11-21 审计确认的缺口）
        if ds.market_status()["status"] == "closed":
            return
        # 跨进程防重：双进程误并存（如 systemd + 手动 nohup）时两个调度器会在
        # 同一时点各自推送造成重复邮件，只有抢到令牌的进程真正发送
        tdate = ds.effective_trading_date()["date"]
        if not scanstore.claim_once(f"market_{tdate}_{push_time}"):
            print(f"[scheduler] {push_time} 全市场推送已有进程执行（防重跳过）")
            return
        result = run_market_push(push_time)
        if heartbeat and not result.get("signals"):
            if result.get("success"):
                ign = result.get("ignition") or {}
                body = (f"数据交易日：{result.get('scan_date_label') or '--'}\n"
                        f"候选：{result.get('candidates', 0)} 只；命中：0 只\n"
                        f"闸门：{ign.get('median', '--')}"
                        f"（阈值 {ign.get('threshold', '--')}，"
                        f"{'已点火' if ign.get('ignited') else '未点火'}）\n"
                        f"{('提示：' + result.get('note')) if result.get('note') else ''}\n"
                        f"调度任务、卖出风控运行正常。")
                _system_email(f"【系统自检】{push_time} 推送正常 · 今日无命中信号", body)
            else:
                _system_email(f"【系统自检·异常】{push_time} 扫描失败",
                              f"错误：{result.get('error')}")
    except Exception as exc:  # noqa: BLE001
        if heartbeat:
            _system_email(f"【系统自检·异常】{push_time} 推送任务抛错", str(exc)[:300])
        print(f"[scheduler] {push_time} 全市场推送失败: {exc}")


def _yesterday_job(push_time: str) -> None:
    try:
        if ds.market_status()["status"] not in ("trading", "lunch"):
            return
        # 跨进程防重（同 _job）：10:30 双进程并存时的重复邮件由此拦截
        tdate = ds.effective_trading_date()["date"]
        if not scanstore.claim_once(f"yesterday_{tdate}_{push_time}"):
            print(f"[scheduler] {push_time} 昨日涨停简报已有进程执行（防重跳过）")
            return
        run_yesterday_push(push_time)
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] {push_time} 昨日涨停简报失败: {exc}")


def _sell_job(mode: str, *, minute_tick: bool = False) -> None:
    try:
        market = ds.market_status()
        if mode == "intraday":
            if market["status"] != "trading":
                return
            # 这两分钟由 close_window 独立补扫，避免并发拉两遍行情。
            if minute_tick and market["time"][:5] in ("14:56", "14:58"):
                return
            sell = load_config().sell
            price_only = minute_tick and int(market["time"][3:5]) % sell.intraday_interval_minutes != 0
            if price_only and not sell.price_alert_enabled:
                return
            run_sell_alert(mode, price_only=price_only)
        elif mode == "limit":
            if market["status"] == "trading" and market["time"][:5] == "14:45":
                run_sell_alert(mode)
        elif mode == "close":
            if market["status"] == "after_hours":
                sellwatch.scan(mode)  # 只更新实际收盘形态，不发通知
        elif market["status"] in ("trading", "after_hours"):
            run_sell_alert(mode)
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 持仓卖出{mode}提醒失败: {exc}")


def _close_window_job() -> None:
    """尾盘补扫（14:56 / 14:58）：这两分钟的持仓检查由这里完整执行。

    三个子任务都有各自的去重（sellwatch 的 sent_keys 按「日+模式+代码+策略」、
    ETF 的 _intraday_alerted 按「代码:方向」），重复调用只会补上漏掉的，不会刷屏。
    """
    try:
        if ds.market_status()["status"] != "trading":
            return
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 尾盘补扫·时段判断失败: {exc}")
        return
    try:
        _sell_job("intraday")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 尾盘补扫·持仓卖出失败: {exc}")
    try:
        _pattern_job()
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 尾盘补扫·形态监控失败: {exc}")
    try:
        cfg = load_config()
        if cfg.etf.enabled and cfg.etf.intraday_enabled:
            _etf_intraday_job()
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 尾盘补扫·ETF预警失败: {exc}")


def _close_window_cron() -> CronTrigger:
    """尾盘补扫时点：收盘集合竞价前 14:56 与竞价中的 14:58。"""
    return CronTrigger(hour=14, minute="56,58", timezone="Asia/Shanghai")


def _ignition_job() -> None:
    """点火盘中监控：连续确认即提醒；可选点火即扫描（默认关）。"""
    try:
        if ds.market_status()["status"] not in ("trading", "after_hours"):
            return
        r = ignitionwatch.check()
        if r.get("fired") and r.get("confirmed_time"):
            cfg = load_config()
            if cfg.market_regime.ignition_auto_scan:
                run_market_push(f"点火确认{r['confirmed_time']}")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 点火监控失败: {exc}")


def _tdx_latest_job() -> None:
    """15:14 预热通达信指标信号（晚于 K 线刷新 15:10，早于情绪面板 15:18）。

    全市场 5200 只计算约 25 秒，放在这里算完写缓存，用户 15:15 之后打开页面
    即命中，不会看到"计算中"；也避免多个页面同时打开各自触发一遍计算。
    """
    try:
        if ds.market_status()["status"] == "closed":
            return
        r = tdxwatch.latest_signals(block=True)
        print(f"[scheduler] 通达信指标预热: {len(r.get('signals') or {})} 只")
    except Exception as exc:  # noqa: BLE001
        print(f"[scheduler] 通达信指标预热失败: {exc}")


def _warm_caches(delay: int = 20) -> None:
    """启动后后台预热标的池日K，避免第一次打开总览页等按码拉取。

    盘后或盘前重启可能中断全市场日线更新，先补查缺失的收盘日线。
    """
    def run() -> None:
        time.sleep(delay)
        try:
            if ds.market_status()["status"] in ("after_hours", "pre_open"):
                _repair_kline_job()
            cfg = load_config()
            ok_n = 0
            for code in list(cfg.watchlist):
                try:
                    if ds.stock_history(code) is not None:
                        ok_n += 1
                except Exception:  # noqa: BLE001
                    continue
            print(f"[scheduler] 启动预热完成：{ok_n}/{len(cfg.watchlist)} 只标的日K已入缓存")
        except Exception as exc:  # noqa: BLE001
            print(f"[scheduler] 启动预热失败: {exc}")

    threading.Thread(target=run, name="warm-cache", daemon=True).start()


def start() -> dict[str, Any]:
    """启动全部定时任务（幂等）：全市场、昨日涨停、持仓卖出。"""
    global _scheduler
    with _lock:
        if _scheduler is not None and _scheduler.running:
            return {"success": True, "message": "定时推送已在运行", "times": _times()}
        _scheduler = _TradingDayScheduler(timezone="Asia/Shanghai")
        push_times = _push_times_cfg()
        for idx, (hour, minute) in enumerate(push_times):
            t = f"{hour}:{minute}"
            heartbeat = idx == len(push_times) - 1  # 末次推送时点无信号也发自检邮件
            _scheduler.add_job(
                _job, trigger=CronTrigger(hour=int(hour), minute=int(minute), timezone="Asia/Shanghai"),
                args=[t, heartbeat], id=f"market_push_{hour}{minute}", max_instances=1, coalesce=True,
            )
        for hour, minute in YESTERDAY_TIMES:
            t = f"{hour}:{minute}"
            _scheduler.add_job(
                _yesterday_job,
                trigger=CronTrigger(hour=int(hour), minute=int(minute), timezone="Asia/Shanghai"),
                args=[t], id=f"yesterday_push_{hour}{minute}", max_instances=1, coalesce=True,
            )
        cfg = load_config()
        _scheduler.add_job(
            _sell_job,
            trigger=CronTrigger(hour="9-11,13-14", minute="*", timezone="Asia/Shanghai"),
            args=["intraday"], kwargs={"minute_tick": True}, id="sell_intraday", max_instances=1, coalesce=True,
        )
        ch, cm = cfg.sell.confirm_time.split(":")
        _scheduler.add_job(
            _sell_job,
            trigger=CronTrigger(hour=int(ch), minute=int(cm), timezone="Asia/Shanghai"),
            args=["confirm"], id="sell_confirm", max_instances=1, coalesce=True,
        )
        _scheduler.add_job(
            _sell_job, trigger=CronTrigger(hour=14, minute=45, timezone="Asia/Shanghai"),
            args=["limit"], id="sell_limit", max_instances=1, coalesce=True,
        )
        _scheduler.add_job(
            _sell_job, trigger=CronTrigger(hour=15, minute=5, timezone="Asia/Shanghai"),
            args=["close"], id="sell_close", max_instances=1, coalesce=True,
        )
        # 收盘三分钟补扫：14:57-15:00 是集合竞价，cron 的 */N 覆盖不到
        _scheduler.add_job(
            _close_window_job, trigger=_close_window_cron(),
            id="close_window", max_instances=1, coalesce=True,
        )
        _scheduler.add_job(
            _ignition_job,
            trigger=CronTrigger(hour="9-14", minute=f"*/{max(1, int(cfg.market_regime.ignition_watch_minutes))}",
                                timezone="Asia/Shanghai"),
            id="ignition_watch", max_instances=1, coalesce=True,
        )
        kr_h, kr_m = cfg.scan.kline_refresh_time.split(":")
        _scheduler.add_job(
            _cache_refresh_job,
            trigger=CronTrigger(hour=int(kr_h), minute=int(kr_m), timezone="Asia/Shanghai"),
            id="kline_refresh", max_instances=1, coalesce=True,
        )
        _scheduler.add_job(
            _repair_kline_job,
            trigger=CronTrigger(hour="8,20", minute=30, timezone="Asia/Shanghai"),
            id="kline_repair", max_instances=1, coalesce=True, misfire_grace_time=300,
        )
        se_h, se_m = cfg.scan.signal_eval_time.split(":")
        _scheduler.add_job(
            _signal_eval_job,
            trigger=CronTrigger(hour=int(se_h), minute=int(se_m), timezone="Asia/Shanghai"),
            id="signal_eval", max_instances=1, coalesce=True,
        )
        _scheduler.add_job(
            _tdx_latest_job,
            trigger=CronTrigger(hour=15, minute=14, timezone="Asia/Shanghai"),
            id="tdx_latest", max_instances=1, coalesce=True,
        )
        if cfg.etf.enabled:
            ef_h, ef_m = cfg.etf.refresh_time.split(":")
            _scheduler.add_job(
                _etf_refresh_job,
                trigger=CronTrigger(hour=int(ef_h), minute=int(ef_m), timezone="Asia/Shanghai"),
                id="etf_refresh", max_instances=1, coalesce=True,
            )
            es_h, es_m = cfg.etf.scan_time.split(":")
            _scheduler.add_job(
                _etf_scan_job,
                trigger=CronTrigger(hour=int(es_h), minute=int(es_m), timezone="Asia/Shanghai"),
                id="etf_scan", max_instances=1, coalesce=True,
            )
            if cfg.etf.freeze_intraday_enabled:
                fz_h, fz_m = cfg.etf.freeze_intraday_time.split(":")
                _scheduler.add_job(
                    _etf_freeze_job,
                    trigger=CronTrigger(hour=int(fz_h), minute=int(fz_m), timezone="Asia/Shanghai"),
                    id="etf_freeze", max_instances=1, coalesce=True,
                )
            if cfg.etf.preconfirm_enabled:
                pc_h, pc_m = cfg.etf.preconfirm_time.split(":")
                _scheduler.add_job(
                    _etf_preconfirm_job,
                    trigger=CronTrigger(hour=int(pc_h), minute=int(pc_m), timezone="Asia/Shanghai"),
                    id="etf_preconfirm", max_instances=1, coalesce=True,
                )
            if cfg.etf.intraday_enabled:
                _scheduler.add_job(
                    _etf_intraday_job,
                    trigger=IntervalTrigger(minutes=max(1, int(cfg.etf.intraday_interval_minutes)),
                                            timezone="Asia/Shanghai"),
                    id="etf_intraday", max_instances=1, coalesce=True,
                )
            if getattr(cfg.etf, "fund_enabled", False):
                _scheduler.add_job(
                    _etf_fund_job,
                    trigger=IntervalTrigger(seconds=max(30, int(cfg.etf.fund_interval_seconds)),
                                            timezone="Asia/Shanghai"),
                    id="etf_fund", max_instances=1, coalesce=True,
                )
            if getattr(cfg.etf, "auction_enabled", False):
                _scheduler.add_job(
                    _etf_auction_fund_job,
                    trigger=CronTrigger(hour=9, minute=26, second=30, timezone="Asia/Shanghai"),
                    id="etf_auction_fund", max_instances=1, coalesce=True,
                )
        if cfg.scan.auc_absorb_enabled:
            au_h, au_m = cfg.scan.auc_absorb_time.split(":")
            _scheduler.add_job(
                _auction_job,
                trigger=CronTrigger(hour=int(au_h), minute=int(au_m), timezone="Asia/Shanghai"),
                id="auction_watch", max_instances=1, coalesce=True,
            )
        sm_h, sm_m = cfg.scan.sentiment_panel_time.split(":")
        _scheduler.add_job(
            _sentiment_job,
            trigger=CronTrigger(hour=int(sm_h), minute=int(sm_m), timezone="Asia/Shanghai"),
            id="sentiment_panel", max_instances=1, coalesce=True,
        )
        if _scheduler.get_job("bingdian_radar"):
            _scheduler.remove_job("bingdian_radar")
        _scheduler.add_job(
            _bingdian_job,
            trigger=IntervalTrigger(minutes=10, timezone="Asia/Shanghai"),
            id="bingdian_radar", max_instances=1, coalesce=True,
        )
        if _scheduler.get_job("bingdian_tail"):
            _scheduler.remove_job("bingdian_tail")
        bt_h, bt_m = (getattr(cfg.scan, "tailpick_time", "14:35") or "14:35").split(":")
        _scheduler.add_job(
            _bingdian_tail_job,
            trigger=CronTrigger(hour=int(bt_h), minute=int(bt_m), timezone="Asia/Shanghai"),
            id="bingdian_tail", max_instances=1, coalesce=True,
        )
        if getattr(cfg.scan, "holdings_digest_enabled", True):
            _scheduler.add_job(
                _holdings_digest_job, args=["早盘"],
                trigger=CronTrigger(hour=11, minute=20, timezone="Asia/Shanghai"),
                id="holdings_digest_am", max_instances=1, coalesce=True,
            )
            _scheduler.add_job(
                _holdings_digest_job, args=["尾盘"],
                trigger=CronTrigger(hour=14, minute=45, timezone="Asia/Shanghai"),
                id="holdings_digest_pm", max_instances=1, coalesce=True,
            )
        if getattr(cfg.scan, "tailpick_enabled", True):
            tp_h, tp_m = cfg.scan.tailpick_time.split(":")
            _scheduler.add_job(
                _tailpick_job, args=["尾盘"],
                trigger=CronTrigger(hour=int(tp_h), minute=int(tp_m), timezone="Asia/Shanghai"),
                id="tailpick", max_instances=1, coalesce=True,
            )
            pl_h, pl_m = cfg.scan.tailpick_plan_time.split(":")
            _scheduler.add_job(
                _tailpick_job, args=["明日候选"],
                trigger=CronTrigger(hour=int(pl_h), minute=int(pl_m), timezone="Asia/Shanghai"),
                id="tailpick_plan", max_instances=1, coalesce=True,
            )
            if getattr(cfg.scan, "tailpick_watch_enabled", True):
                _scheduler.add_job(
                    _tailpick_watch_job,
                    trigger=IntervalTrigger(minutes=1, timezone="Asia/Shanghai"),
                    id="tailpick_watch", max_instances=1, coalesce=True,
                )
        if getattr(cfg.scan, "duanban_watch_enabled", True):
            _scheduler.add_job(
                _duanban_refresh_job,
                trigger=CronTrigger(hour=15, minute=30, timezone="Asia/Shanghai"),
                id="duanban_refresh", max_instances=1, coalesce=True,
            )
            _scheduler.add_job(
                _duanban_auction_job,
                trigger=CronTrigger(hour=9, minute=27, timezone="Asia/Shanghai"),
                id="duanban_auction", max_instances=1, coalesce=True,
            )
        dc_h, dc_m = cfg.scan.daily_check_time.split(":")
        _scheduler.add_job(
            _daily_check_job,
            trigger=CronTrigger(hour=int(dc_h), minute=int(dc_m), timezone="Asia/Shanghai"),
            id="daily_check", max_instances=1, coalesce=True,
        )
        wz_h, wz_m = cfg.scan.wzq_watch_time.split(":")
        _scheduler.add_job(
            _wzq_job,
            trigger=CronTrigger(hour=int(wz_h), minute=int(wz_m), timezone="Asia/Shanghai"),
            id="wzq_watch", max_instances=1, coalesce=True,
        )
        _scheduler.add_job(
            _pattern_job,
            trigger=CronTrigger(hour="9-14", minute=f"*/{max(1, int(cfg.scan.pattern_poll_minutes))}",
                                timezone="Asia/Shanghai"),
            id="pattern_watch", max_instances=1, coalesce=True,
        )
        if int(cfg.scan.pattern_fast_seconds or 0) > 0:
            _scheduler.add_job(
                _pattern_fast_job,
                trigger=IntervalTrigger(seconds=max(15, int(cfg.scan.pattern_fast_seconds)),
                                        timezone="Asia/Shanghai"),
                id="pattern_fast", max_instances=1, coalesce=True,
            )
        if cfg.scan.intraday_wzq_enabled:
            _scheduler.add_job(
                _intraday_wzq_job,
                trigger=IntervalTrigger(seconds=45, timezone="Asia/Shanghai"),
                id="intraday_wzq", max_instances=1, coalesce=True,
            )
        if cfg.scan.dip_watch_enabled:
            _scheduler.add_job(
                _dip_watch_job,
                trigger=IntervalTrigger(seconds=60, timezone="Asia/Shanghai"),
                id="dip_watch", max_instances=1, coalesce=True,
            )
        wm_h, wm_m = cfg.scan.war_map_time.split(":")
        _scheduler.add_job(
            _war_map_job,
            trigger=CronTrigger(hour=int(wm_h), minute=int(wm_m), timezone="Asia/Shanghai"),
            id="war_map", max_instances=1, coalesce=True,
        )
        lr_h, lr_m = cfg.scan.lunch_review_time.split(":")
        _scheduler.add_job(
            _lunch_review_job,
            trigger=CronTrigger(hour=int(lr_h), minute=int(lr_m), timezone="Asia/Shanghai"),
            id="lunch_review", max_instances=1, coalesce=True,
        )
        if cfg.scan.tdx_enabled:
            tx_h, tx_m = cfg.scan.tdx_time.split(":")
            _scheduler.add_job(
                _tdx_job,
                trigger=CronTrigger(hour=int(tx_h), minute=int(tx_m), timezone="Asia/Shanghai"),
                id="tdx_watch", max_instances=1, coalesce=True,
            )
        _schedule_auction_buy(cfg)
        lb_e_h, lb_e_m = cfg.scan.lanban_evening_time.split(":")
        _scheduler.add_job(
            _lanban_evening_job,
            trigger=CronTrigger(hour=int(lb_e_h), minute=int(lb_e_m), timezone="Asia/Shanghai"),
            id="lanban_evening", max_instances=1, coalesce=True,
        )
        if cfg.scan.oversold_alert_enabled:
            for _t in cfg.scan.oversold_times:
                _h, _m = _t.split(":")
                _scheduler.add_job(
                    _oversold_job,
                    trigger=CronTrigger(hour=int(_h), minute=int(_m), timezone="Asia/Shanghai"),
                    id=f"oversold_{_h}{_m}", max_instances=1, coalesce=True,
                )
        _scheduler.start()
        _warm_caches()
        return {"success": True, "message": "定时推送已启动", "times": _times()}


def refresh() -> dict[str, Any]:
    """配置变更后重排任务（推送时点 / 持仓卖出间隔与确认时点）。"""
    with _lock:
        if _scheduler is None or not _scheduler.running:
            return {"success": True, "message": "调度器未运行，配置将在下次启动时生效"}
        cfg = load_config()
        # 全市场推送时点重排
        for job in list(_scheduler.get_jobs()):
            if job.id.startswith("market_push_"):
                _scheduler.remove_job(job.id)
        push_times = _push_times_cfg()
        for idx, (hour, minute) in enumerate(push_times):
            t = f"{hour}:{minute}"
            heartbeat = idx == len(push_times) - 1  # 末次推送时点无信号也发自检邮件
            _scheduler.add_job(
                _job, trigger=CronTrigger(hour=int(hour), minute=int(minute), timezone="Asia/Shanghai"),
                args=[t, heartbeat], id=f"market_push_{hour}{minute}", max_instances=1, coalesce=True,
            )
        for job_id in ("sell_intraday", "sell_confirm", "sell_limit", "sell_close"):
            if _scheduler.get_job(job_id):
                _scheduler.remove_job(job_id)
        _scheduler.add_job(
            _sell_job,
            trigger=CronTrigger(hour="9-11,13-14", minute="*", timezone="Asia/Shanghai"),
            args=["intraday"], kwargs={"minute_tick": True}, id="sell_intraday", max_instances=1, coalesce=True,
        )
        ch, cm = cfg.sell.confirm_time.split(":")
        _scheduler.add_job(
            _sell_job,
            trigger=CronTrigger(hour=int(ch), minute=int(cm), timezone="Asia/Shanghai"),
            args=["confirm"], id="sell_confirm", max_instances=1, coalesce=True,
        )
        _scheduler.add_job(
            _sell_job, trigger=CronTrigger(hour=14, minute=45, timezone="Asia/Shanghai"),
            args=["limit"], id="sell_limit", max_instances=1, coalesce=True,
        )
        _scheduler.add_job(
            _sell_job, trigger=CronTrigger(hour=15, minute=5, timezone="Asia/Shanghai"),
            args=["close"], id="sell_close", max_instances=1, coalesce=True,
        )
        if _scheduler.get_job("close_window"):
            _scheduler.remove_job("close_window")
        _scheduler.add_job(
            _close_window_job, trigger=_close_window_cron(),
            id="close_window", max_instances=1, coalesce=True,
        )
        if _scheduler.get_job("ignition_watch"):
            _scheduler.remove_job("ignition_watch")
        _scheduler.add_job(
            _ignition_job,
            trigger=CronTrigger(hour="9-14", minute=f"*/{max(1, int(cfg.market_regime.ignition_watch_minutes))}",
                                timezone="Asia/Shanghai"),
            id="ignition_watch", max_instances=1, coalesce=True,
        )
        if _scheduler.get_job("kline_refresh"):
            _scheduler.remove_job("kline_refresh")
        kr_h, kr_m = cfg.scan.kline_refresh_time.split(":")
        _scheduler.add_job(
            _cache_refresh_job,
            trigger=CronTrigger(hour=int(kr_h), minute=int(kr_m), timezone="Asia/Shanghai"),
            id="kline_refresh", max_instances=1, coalesce=True,
        )
        _scheduler.add_job(
            _repair_kline_job,
            trigger=CronTrigger(hour="8,20", minute=30, timezone="Asia/Shanghai"),
            id="kline_repair", max_instances=1, coalesce=True, misfire_grace_time=300, replace_existing=True,
        )
        if _scheduler.get_job("signal_eval"):
            _scheduler.remove_job("signal_eval")
        se_h, se_m = cfg.scan.signal_eval_time.split(":")
        _scheduler.add_job(
            _signal_eval_job,
            trigger=CronTrigger(hour=int(se_h), minute=int(se_m), timezone="Asia/Shanghai"),
            id="signal_eval", max_instances=1, coalesce=True,
        )
        if _scheduler.get_job("tdx_latest"):
            _scheduler.remove_job("tdx_latest")
        _scheduler.add_job(
            _tdx_latest_job,
            trigger=CronTrigger(hour=15, minute=14, timezone="Asia/Shanghai"),
            id="tdx_latest", max_instances=1, coalesce=True,
        )
        if _scheduler.get_job("etf_refresh"):
            _scheduler.remove_job("etf_refresh")
        if _scheduler.get_job("etf_scan"):
            _scheduler.remove_job("etf_scan")
        if cfg.etf.enabled:
            ef_h, ef_m = cfg.etf.refresh_time.split(":")
            _scheduler.add_job(
                _etf_refresh_job,
                trigger=CronTrigger(hour=int(ef_h), minute=int(ef_m), timezone="Asia/Shanghai"),
                id="etf_refresh", max_instances=1, coalesce=True,
            )
            es_h, es_m = cfg.etf.scan_time.split(":")
            _scheduler.add_job(
                _etf_scan_job,
                trigger=CronTrigger(hour=int(es_h), minute=int(es_m), timezone="Asia/Shanghai"),
                id="etf_scan", max_instances=1, coalesce=True,
            )
            if _scheduler.get_job("etf_freeze"):
                _scheduler.remove_job("etf_freeze")
            if cfg.etf.freeze_intraday_enabled:
                fz_h, fz_m = cfg.etf.freeze_intraday_time.split(":")
                _scheduler.add_job(
                    _etf_freeze_job,
                    trigger=CronTrigger(hour=int(fz_h), minute=int(fz_m), timezone="Asia/Shanghai"),
                    id="etf_freeze", max_instances=1, coalesce=True,
                )
            if _scheduler.get_job("etf_preconfirm"):
                _scheduler.remove_job("etf_preconfirm")
            if cfg.etf.preconfirm_enabled:
                pc_h, pc_m = cfg.etf.preconfirm_time.split(":")
                _scheduler.add_job(
                    _etf_preconfirm_job,
                    trigger=CronTrigger(hour=int(pc_h), minute=int(pc_m), timezone="Asia/Shanghai"),
                    id="etf_preconfirm", max_instances=1, coalesce=True,
                )
            if _scheduler.get_job("etf_fund"):
                _scheduler.remove_job("etf_fund")
            if _scheduler.get_job("etf_auction_fund"):
                _scheduler.remove_job("etf_auction_fund")
            if _scheduler.get_job("etf_intraday"):
                _scheduler.remove_job("etf_intraday")
            if cfg.etf.intraday_enabled:
                _scheduler.add_job(
                    _etf_intraday_job,
                    trigger=IntervalTrigger(minutes=max(1, int(cfg.etf.intraday_interval_minutes)),
                                            timezone="Asia/Shanghai"),
                    id="etf_intraday", max_instances=1, coalesce=True,
                )
            if getattr(cfg.etf, "fund_enabled", False):
                _scheduler.add_job(
                    _etf_fund_job,
                    trigger=IntervalTrigger(seconds=max(30, int(cfg.etf.fund_interval_seconds)),
                                            timezone="Asia/Shanghai"),
                    id="etf_fund", max_instances=1, coalesce=True,
                )
            if getattr(cfg.etf, "auction_enabled", False):
                _scheduler.add_job(
                    _etf_auction_fund_job,
                    trigger=CronTrigger(hour=9, minute=26, second=30, timezone="Asia/Shanghai"),
                    id="etf_auction_fund", max_instances=1, coalesce=True,
                )
        if _scheduler.get_job("auction_watch"):
            _scheduler.remove_job("auction_watch")
        if cfg.scan.auc_absorb_enabled:
            au_h, au_m = cfg.scan.auc_absorb_time.split(":")
            _scheduler.add_job(
                _auction_job,
                trigger=CronTrigger(hour=int(au_h), minute=int(au_m), timezone="Asia/Shanghai"),
                id="auction_watch", max_instances=1, coalesce=True,
            )
        if _scheduler.get_job("sentiment_panel"):
            _scheduler.remove_job("sentiment_panel")
        sm_h, sm_m = cfg.scan.sentiment_panel_time.split(":")
        _scheduler.add_job(
            _sentiment_job,
            trigger=CronTrigger(hour=int(sm_h), minute=int(sm_m), timezone="Asia/Shanghai"),
            id="sentiment_panel", max_instances=1, coalesce=True,
        )
        if _scheduler.get_job("bingdian_radar"):
            _scheduler.remove_job("bingdian_radar")
        _scheduler.add_job(
            _bingdian_job,
            trigger=IntervalTrigger(minutes=10, timezone="Asia/Shanghai"),
            id="bingdian_radar", max_instances=1, coalesce=True,
        )
        if _scheduler.get_job("bingdian_tail"):
            _scheduler.remove_job("bingdian_tail")
        bt_h, bt_m = (getattr(cfg.scan, "tailpick_time", "14:35") or "14:35").split(":")
        _scheduler.add_job(
            _bingdian_tail_job,
            trigger=CronTrigger(hour=int(bt_h), minute=int(bt_m), timezone="Asia/Shanghai"),
            id="bingdian_tail", max_instances=1, coalesce=True,
        )
        if getattr(cfg.scan, "holdings_digest_enabled", True):
            for jid in ("holdings_digest_am", "holdings_digest_pm"):
                if _scheduler.get_job(jid):
                    _scheduler.remove_job(jid)
            _scheduler.add_job(
                _holdings_digest_job, args=["早盘"],
                trigger=CronTrigger(hour=11, minute=20, timezone="Asia/Shanghai"),
                id="holdings_digest_am", max_instances=1, coalesce=True,
            )
            _scheduler.add_job(
                _holdings_digest_job, args=["尾盘"],
                trigger=CronTrigger(hour=14, minute=45, timezone="Asia/Shanghai"),
                id="holdings_digest_pm", max_instances=1, coalesce=True,
            )
        if getattr(cfg.scan, "tailpick_enabled", True):
            if _scheduler.get_job("tailpick"):
                _scheduler.remove_job("tailpick")
            tp_h, tp_m = cfg.scan.tailpick_time.split(":")
            _scheduler.add_job(
                _tailpick_job, args=["尾盘"],
                trigger=CronTrigger(hour=int(tp_h), minute=int(tp_m), timezone="Asia/Shanghai"),
                id="tailpick", max_instances=1, coalesce=True,
            )
            if _scheduler.get_job("tailpick_plan"):
                _scheduler.remove_job("tailpick_plan")
            pl_h, pl_m = cfg.scan.tailpick_plan_time.split(":")
            _scheduler.add_job(
                _tailpick_job, args=["明日候选"],
                trigger=CronTrigger(hour=int(pl_h), minute=int(pl_m), timezone="Asia/Shanghai"),
                id="tailpick_plan", max_instances=1, coalesce=True,
            )
            if getattr(cfg.scan, "tailpick_watch_enabled", True):
                if _scheduler.get_job("tailpick_watch"):
                    _scheduler.remove_job("tailpick_watch")
                _scheduler.add_job(
                    _tailpick_watch_job,
                    trigger=IntervalTrigger(minutes=1, timezone="Asia/Shanghai"),
                    id="tailpick_watch", max_instances=1, coalesce=True,
                )
        if getattr(cfg.scan, "duanban_watch_enabled", True):
            for jid in ("duanban_refresh", "duanban_auction"):
                if _scheduler.get_job(jid):
                    _scheduler.remove_job(jid)
            _scheduler.add_job(
                _duanban_refresh_job,
                trigger=CronTrigger(hour=15, minute=30, timezone="Asia/Shanghai"),
                id="duanban_refresh", max_instances=1, coalesce=True,
            )
            _scheduler.add_job(
                _duanban_auction_job,
                trigger=CronTrigger(hour=9, minute=27, timezone="Asia/Shanghai"),
                id="duanban_auction", max_instances=1, coalesce=True,
            )
        if _scheduler.get_job("daily_check"):
            _scheduler.remove_job("daily_check")
        dc_h, dc_m = cfg.scan.daily_check_time.split(":")
        _scheduler.add_job(
            _daily_check_job,
            trigger=CronTrigger(hour=int(dc_h), minute=int(dc_m), timezone="Asia/Shanghai"),
            id="daily_check", max_instances=1, coalesce=True,
        )
        if _scheduler.get_job("wzq_watch"):
            _scheduler.remove_job("wzq_watch")
        wz_h, wz_m = cfg.scan.wzq_watch_time.split(":")
        _scheduler.add_job(
            _wzq_job,
            trigger=CronTrigger(hour=int(wz_h), minute=int(wz_m), timezone="Asia/Shanghai"),
            id="wzq_watch", max_instances=1, coalesce=True,
        )
        if _scheduler.get_job("pattern_watch"):
            _scheduler.remove_job("pattern_watch")
        _scheduler.add_job(
            _pattern_job,
            trigger=CronTrigger(hour="9-14", minute=f"*/{max(1, int(cfg.scan.pattern_poll_minutes))}",
                                timezone="Asia/Shanghai"),
            id="pattern_watch", max_instances=1, coalesce=True,
        )
        if _scheduler.get_job("pattern_fast"):
            _scheduler.remove_job("pattern_fast")
        if int(cfg.scan.pattern_fast_seconds or 0) > 0:
            _scheduler.add_job(
                _pattern_fast_job,
                trigger=IntervalTrigger(seconds=max(15, int(cfg.scan.pattern_fast_seconds)),
                                        timezone="Asia/Shanghai"),
                id="pattern_fast", max_instances=1, coalesce=True,
            )
        if _scheduler.get_job("intraday_wzq"):
            _scheduler.remove_job("intraday_wzq")
        if cfg.scan.intraday_wzq_enabled:
            _scheduler.add_job(
                _intraday_wzq_job,
                trigger=IntervalTrigger(seconds=45, timezone="Asia/Shanghai"),
                id="intraday_wzq", max_instances=1, coalesce=True,
            )
        if _scheduler.get_job("dip_watch"):
            _scheduler.remove_job("dip_watch")
        if cfg.scan.dip_watch_enabled:
            _scheduler.add_job(
                _dip_watch_job,
                trigger=IntervalTrigger(seconds=60, timezone="Asia/Shanghai"),
                id="dip_watch", max_instances=1, coalesce=True,
            )
        if _scheduler.get_job("war_map"):
            _scheduler.remove_job("war_map")
        wm_h, wm_m = cfg.scan.war_map_time.split(":")
        _scheduler.add_job(
            _war_map_job,
            trigger=CronTrigger(hour=int(wm_h), minute=int(wm_m), timezone="Asia/Shanghai"),
            id="war_map", max_instances=1, coalesce=True,
        )
        if _scheduler.get_job("lunch_review"):
            _scheduler.remove_job("lunch_review")
        lr_h, lr_m = cfg.scan.lunch_review_time.split(":")
        _scheduler.add_job(
            _lunch_review_job,
            trigger=CronTrigger(hour=int(lr_h), minute=int(lr_m), timezone="Asia/Shanghai"),
            id="lunch_review", max_instances=1, coalesce=True,
        )
        if _scheduler.get_job("tdx_watch"):
            _scheduler.remove_job("tdx_watch")
        if cfg.scan.tdx_enabled:
            tx_h, tx_m = cfg.scan.tdx_time.split(":")
            _scheduler.add_job(
                _tdx_job,
                trigger=CronTrigger(hour=int(tx_h), minute=int(tx_m), timezone="Asia/Shanghai"),
                id="tdx_watch", max_instances=1, coalesce=True,
            )
        _schedule_auction_buy(cfg)
        if _scheduler.get_job("lanban_evening"):
            _scheduler.remove_job("lanban_evening")
        lb_e_h, lb_e_m = cfg.scan.lanban_evening_time.split(":")
        _scheduler.add_job(
            _lanban_evening_job,
            trigger=CronTrigger(hour=int(lb_e_h), minute=int(lb_e_m), timezone="Asia/Shanghai"),
            id="lanban_evening", max_instances=1, coalesce=True,
        )
        for _jid in list(_scheduler.get_jobs()):
            if _jid.id.startswith("oversold_"):
                _scheduler.remove_job(_jid.id)
        if cfg.scan.oversold_alert_enabled:
            for _t in cfg.scan.oversold_times:
                _h, _m = _t.split(":")
                _scheduler.add_job(
                    _oversold_job,
                    trigger=CronTrigger(hour=int(_h), minute=int(_m), timezone="Asia/Shanghai"),
                    id=f"oversold_{_h}{_m}", max_instances=1, coalesce=True,
                )
        return {"success": True, "message": "定时任务已按新配置重排",
                "times": _times()}


def stop() -> dict[str, Any]:
    global _scheduler
    with _lock:
        if _scheduler is not None and _scheduler.running:
            _scheduler.shutdown(wait=False)
            _scheduler = None
        return {"success": True, "message": "全市场定时推送已停止"}


def _times() -> list[str]:
    return [f"{h}:{m}" for h, m in _push_times_cfg()]


def _yesterday_times() -> list[str]:
    return [f"{h}:{m}" for h, m in YESTERDAY_TIMES]


def status() -> dict[str, Any]:
    with _lock:
        running = bool(_scheduler and _scheduler.running)
        jobs = []
        if _scheduler is not None:
            for job in _scheduler.get_jobs():
                jobs.append({
                    "id": job.id,
                    "next_run": job.next_run_time.isoformat(timespec="seconds") if job.next_run_time else None,
                })
        return {
            "running": running,
            "times": _times(),
            "yesterday_times": _yesterday_times(),
            "jobs": jobs,
            "scan": market_scan.state.snapshot(),
            "yesterday": yesterday.latest_snapshot(),
            "sell": sellwatch.status(),
            "ignition": ignitionwatch.status(),
            "wzq": wzqwatch.status(),
            "pattern": patternwatch.status(),
        }

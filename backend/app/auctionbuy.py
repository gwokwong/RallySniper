"""竞价提前候选与撮合后复核；独立留存参考价，不自动下单。"""
from __future__ import annotations

from datetime import datetime
import math
import threading
from zoneinfo import ZoneInfo

from . import datasource as ds, duanbanwatch, lanban, market_scan
from . import notifications, notifier, patternwatch, replay, scanstore, tdxwatch
from .config import effective_config

SH = ZoneInfo("Asia/Shanghai")
_lock = threading.Lock()


def _day(value):
    raw = str(value).replace("-", "")[:8]
    return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"


def _num(value):
    try:
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None
    except (ValueError, TypeError):
        return None


def _window(phase, now):
    hm = now.strftime("%H:%M")
    lo, hi = ("09:20", "09:25") if phase == "preview" else ("09:25", "09:30")
    return now.weekday() < 5 and lo <= hm < hi


def prepare():
    """9:18预计算；只采用上一交易日及更早信息。"""
    cfg = effective_config()
    now = datetime.now(SH)
    today = now.strftime("%Y-%m-%d")
    if not cfg.scan.auction_buy_enabled or now.weekday() >= 5:
        return {"success": False, "reason": "未启用或休市"}
    prev = _day(ds.previous_trading_date())
    dates = [_day(d) for d in replay.trading_dates() if _day(d) < today]
    if not dates or dates[-1] != prev:
        return {"success": False, "reason": "昨日K线未更新，暂停竞价候选"}
    candidates, errors = {}, []

    def add(code, name, source, **values):
        code = str(code).zfill(6)
        if code in cfg.holdings or "退" in name or "ST" in name.upper():
            return
        if not market_scan.pass_filter(code, name, None, cfg.market_filter.model_dump())[0]:
            return
        item = candidates.setdefault(code, {"code": code, "name": name, "sources": []})
        if source not in item["sources"]:
            item["sources"].append(source)
        item.update(values)

    try:
        war = patternwatch.war_map(top_n=0, session_date=today)
        if not war.get("success") or _day(war.get("prev_date")) != prev:
            raise ValueError(war.get("error") or "反包候选日期过期")
        if cfg.strategies.洗盘反包:
            for item in war.get("candidates", []):
                add(item["code"], item["name"], "反包候选",
                    life_line=item.get("life_line"), reference_close=item.get("prev_close"))
    except Exception as exc:
        errors.append(f"反包候选：{exc}")
    try:
        ghost = tdxwatch.latest_signals(5, block=False)
        if _day(ghost.get("date")) != prev or ghost.get("computing"):
            raise ValueError("昨日指标缓存未就绪")
        if cfg.scan.tdx_enabled:
            for code, hits in (ghost.get("signals") or {}).items():
                if any(h.get("signal") == "鬼手抄底" for h in hits):
                    add(code, code, "鬼手候选")
    except Exception as exc:
        errors.append(f"鬼手候选：{exc}")
    try:
        relay = lanban.candidates()
        if _day(relay.get("date")) != prev:
            raise ValueError("昨日接力缓存未就绪")
        for item in relay.get("candidates", []):
            add(item["code"], item["name"], "烂板接力",
                relay_price=item.get("relay_px"), streak=item.get("streak"))
    except Exception as exc:
        errors.append(f"烂板接力：{exc}")
    if cfg.scan.duanban_watch_enabled:
        watch = duanbanwatch.latest() or {}
        if _day(watch.get("date")) == prev:
            for item in watch.get("items", []):
                add(item["code"], item["name"], "断板观察", streak=item.get("streak"))
        else:
            errors.append("断板观察：昨日名单未就绪")
    try:
        pool = ds.limit_up_pool_detail(prev.replace("-", ""), ttl=3600) or []
    except Exception as exc:
        pool = []
        errors.append(f"昨日涨停池：{exc}")
    # 封板时间排序因子（2026-12-16，12句忠告 R6 成立）：昨日首封越早，次日连板率与
    # 隔夜溢价越高（≤10:00 连板率 34.6%/隔夜+3.75% vs >14:30 连板率 11.2%）。
    # 池数据缺失时跳过，不阻断候选。seal_rank：≤10:00=3 / ≤11:30=2 / ≤14:00=1 / 尾盘=0。
    seal_map: dict[str, str] = {}
    for p in pool:
        c = str(p.get("code") or "").zfill(6)
        fs = str(p.get("first_seal") or "")
        if c and len(fs) == 6:
            seal_map[c] = fs
    for item in candidates.values():
        fs = seal_map.get(item["code"])
        if fs:
            item["first_seal"] = f"{fs[:2]}:{fs[2:4]}"
            item["seal_rank"] = 3 if fs <= "100000" else 2 if fs <= "113000" else 1 if fs <= "140000" else 0
    gate = ""
    reg = cfg.market_regime
    if reg.ignition_bomb_gate_enabled:
        bomb = (replay.market_sentiment().get(prev) or {}).get("bomb_rate")
        if bomb is None or not math.isfinite(float(bomb)) or float(bomb) > reg.ignition_bomb_rate_max:
            gate = "昨日炸板率超限或缺失"
    if reg.momentum_dead_zone_enabled:
        momentum = replay.market_momentum(5).get(prev)
        if momentum is None or not math.isfinite(float(momentum)):
            gate = gate or "昨日市场动量缺失"
        elif reg.momentum_dead_low <= momentum < reg.momentum_dead_high:
            gate = gate or "昨日市场动量位于死区"
    if reg.enabled and reg.weak_action == "pause":
        market = ds.market_regime()
        if market.get("degraded") or not market.get("bull"):
            gate = gate or "大盘弱势或数据缺失"
    state = {"date": today, "prev_date": prev, "items": list(candidates.values()),
             "pool_codes": [p["code"] for p in pool], "gate": gate, "errors": errors,
             "phases": {}, "prepared_at": now.isoformat(timespec="seconds")}
    with _lock:
        old = scanstore.load("auction_buy") or {}
        if old.get("date") == today:
            state["phases"] = old.get("phases", {})
        scanstore.save("auction_buy", state)
    return {"success": True, "count": len(candidates), "errors": errors}


def _quote(q, now, phase):
    try:
        stamp = datetime.strptime(str(q.get("quote_time", "")), "%Y%m%d%H%M%S").replace(tzinfo=SH)
    except ValueError:
        return None
    start = "09:20" if phase == "preview" else "09:25"
    if (stamp.date() != now.date() or stamp.strftime("%H:%M") < start
            or stamp.strftime("%H:%M") >= "09:30" or stamp > now):
        return None
    if phase == "preview" and (now - stamp).total_seconds() > 90:
        return None
    # 腾讯盘前最新成交价可能仍是昨收；买一价为集合竞价期间的报价参考。
    price = _num(q.get("bid_price") if phase == "preview" else q.get("open"))
    prev = _num(q.get("pre_close"))
    return (price, prev) if price and prev else None


def _classify(item, q, now, phase, gate, prior=None):
    row = {**item, "decision": "放弃", "note": "行情缺失、过期或撮合价未生成"}
    pair = _quote(q, now, phase)
    if not pair:
        return row
    price, prev = pair
    gap = round((price / prev - 1) * 100, 6)
    limit = math.floor(price * 1.005 * 100 + 1e-8) / 100
    if phase == "review" and prior and _num(prior.get("max_buy")):
        limit = min(limit, prior["max_buy"])
    row.update(name=q.get("name") or item["name"], price=price, gap=round(gap, 2),
               max_buy=limit, quote_time=q["quote_time"])
    stop = _num(item.get("life_line"))
    ref = _num(item.get("reference_close"))
    if stop and ref:
        stop = stop / ref * prev
        row["defense"] = round(stop, 2)
    if stop and price < stop:
        row["note"] = "跌破反包生命线"
    elif price > limit:
        row["note"] = "撮合价超过提前参考上限，放弃追价"
    elif gap >= (19.0 if item["code"].startswith(("30", "68")) else 9.0):
        row["note"] = "接近涨停，放弃竞价追入"
    elif "烂板接力" in item["sources"]:
        row["decision"] = "观察" if gap >= 5 else "放弃"
        row["note"] = "高开接力候选，等待开盘后换手与回封确认" if gap >= 5 else "接力高开不足5%，放弃本次竞价"
    elif "断板观察" in item["sources"]:
        row["decision"] = "观察" if gap >= 0 else "放弃"
        row["note"] = "断板高开仅观察，等待盘中转强确认" if gap >= 0 else "断板低开，放弃本次竞价"
    elif gap < 0 or gap >= 7:
        row["note"] = "低开或高开过度，放弃本次竞价"
    elif gate:
        row.update(decision="观察", note=gate)
    elif gap >= 2 - 1e-8:
        row.update(decision="可考虑", note="策略候选高开2~7%内；仅提前参考，尚非盘中确认信号")
    else:
        row.update(decision="观察", note="高开不足2%，等待开盘承接")
    if prior:
        row["previous_decision"] = prior.get("decision")
        if _num(prior.get("price")):
            row["preview_price"] = prior["price"]
    return row


def check(phase):
    """各阶段分别持久化投递结果；失败渠道在下一调度点重试。"""
    if phase not in ("preview", "review"):
        raise ValueError("未知竞价阶段")
    now = datetime.now(SH)
    cfg = effective_config()
    if not cfg.scan.auction_buy_enabled or not _window(phase, now):
        return {"success": False, "reason": "未启用或不在竞价提醒窗口"}
    with _lock:
        state = scanstore.load("auction_buy") or {}
        if state.get("date") != now.strftime("%Y-%m-%d"):
            return {"success": False, "needs_prepare": True, "reason": "今日候选未预计算，暂停提醒"}
        phases = state.setdefault("phases", {})
        report = phases.get(phase)
        if report and not report.get("delivered"):
            report = None  # 尚未投递成功的旧快照须按当前报价重算。
        elif (report and phase == "preview" and
              (now - datetime.fromisoformat(report["time"])).total_seconds() > 90):
            return {"success": False, "reason": "提前报价已过期，不补发旧买入参考"}
        if report is None:
            codes = sorted({x["code"] for x in state["items"]} | set(state["pool_codes"]))
            quotes = ds.spot_quote_map(codes) if codes else {}
            now = datetime.now(SH)
            if not _window(phase, now):
                return {"success": False, "reason": "行情返回时已过提醒窗口"}
            if not any(_quote(q, now, phase) for q in quotes.values()):
                return {"success": False, "reason": "无当日有效竞价报价，等待补查"}
            gaps = []
            for code in state["pool_codes"]:
                pair = _quote(quotes.get(code, {}), now, phase)
                if pair:
                    gaps.append((pair[0] / pair[1] - 1) * 100)
            gaps.sort()
            n = len(gaps)
            median = (gaps[(n - 1) // 2] + gaps[n // 2]) / 2 if n else None
            gate = state["gate"]
            reg = cfg.market_regime
            if reg.ignition_enabled and (n < reg.ignition_min_pool or median is None
                                         or median < reg.ignition_threshold):
                gate = gate or "竞价点火读数不足或缺失，等待盘中确认"
            if reg.ignition_enabled and reg.ignition_min_breadth > 0:
                gate = gate or "实时涨停广度待开盘后确认"
            prior = {x["code"]: x for x in phases.get("preview", {}).get("items", [])}
            rows = [_classify(x, quotes.get(x["code"], {}), now, phase, gate, prior.get(x["code"]))
                    for x in state["items"]]
            for row in rows:
                if ("ST" in row["name"].upper() or "退" in row["name"] or
                        (row.get("price") and not market_scan.pass_filter(
                            row["code"], row["name"], row["price"], cfg.market_filter.model_dump())[0])):
                    row.update(decision="放弃", note="不符合当前板块或价格筛选")
            rows.sort(key=lambda x: ({"可考虑": 0, "观察": 1, "放弃": 2}[x["decision"]],
                                     -x.get("seal_rank", 0), x["code"]))
            report = {"items": rows, "median": median, "sample_count": n,
                      "time": now.isoformat(timespec="seconds"), "delivered": []}
            phases[phase] = report
            scanstore.save("auction_buy", state)
        label = "提前候选" if phase == "preview" else "开盘前复核"
        counts = {d: sum(x["decision"] == d for x in report["items"]) for d in ("可考虑", "观察", "放弃")}
        title = f"【竞价买入·{label}】可考虑{counts['可考虑']} / 观察{counts['观察']} / 放弃{counts['放弃']}"
        lines = [f"{label} {report['time']}（北京时间）；候选基准日 {state['prev_date']}",
                 "买一报价作为竞价参考，会随撮合变化；参考上限为报价上方0.5%，不代表成交保证。" if phase == "preview"
                 else "本次使用9:25撮合后的开盘价；集合竞价已结束，仅供开盘后限价参考。",
                 f"昨日涨停池竞价溢价中位 {report['median']:+.2f}%（{report['sample_count']}只）" if report['median'] is not None
                 else "昨日涨停池竞价读数缺失，候选仅观察。"]
        signals = []
        for item in report["items"]:
            price = f"{item['price']:.2f}（{item['gap']:+.2f}%），参考上限{item['max_buy']:.2f}" if item.get("price") else "无有效报价"
            if item.get("defense"):
                price += f"，防守位{item['defense']:.2f}"
            seal_note = f"｜昨日{item['first_seal']}封板" if item.get("first_seal") else ""
            changed = f"；提前{item['previous_decision']}→本次{item['decision']}" if item.get("previous_decision") else ""
            lines.append(f"- 【{item['decision']}】{item['name']}({item['code']}) {'/'.join(item['sources'])}{seal_note}｜{price}｜{item['note']}{changed}")
            signals.append({"code": item["code"], "name": item["name"], "strategy": "竞价买入参考",
                            "stage": "watch", "stage_label": item["decision"], "price": item.get("price", ""),
                            "change_pct": item.get("gap"), "quote_time": item.get("quote_time"), "reasons": [item["note"]]})
        if not report["items"]:
            lines.append("今日无有效策略候选，不补入其他股票。")
        lines += state["errors"]
        lines.append("仅限价小仓参考；竞价未验证持续性，不使用全仓建议。")
        lines.append("竞价读数不等于持续点火确认；规则待前瞻验证，不套用旧回测胜率。当日新买A股最早下一交易日可卖。")
        body = "\n".join(lines)
        if not _window(phase, datetime.now(SH)):
            return {"success": False, "reason": "计算后已过提醒窗口，不补发过时机会"}
        targets = [("site", None)] + [(f"email:{ch.id}", ch) for ch in cfg.notification if ch.enabled]
        errors = []
        for key, channel in targets:
            if key in report["delivered"]:
                continue
            if not _window(phase, datetime.now(SH)):
                errors.append("已过本阶段窗口，停止补发")
                break
            try:
                if channel is None:
                    notifications.add(title, body, signals, kind="auction")
                else:
                    results = notifier.broadcast([channel], title, body, signals)
                    if not results or not all(x.get("success") for x in results):
                        raise RuntimeError("邮件投递失败")
                report["delivered"].append(key)
                scanstore.save("auction_buy", state)
            except Exception as exc:
                errors.append(f"{key}: {exc}")
        return {"success": not errors, "phase": phase, "items": report["items"], "errors": errors}

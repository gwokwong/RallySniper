"""昨日断板/炸板 → 今日先弱、收复、放量突破并持续确认。

初始参数未经收益验证；只产生买入候选，不下单、不沿用竞价回测胜率。
腾讯快照量为手、成交额为元；金额/股数计算当日VWAP，拒绝无时间戳降级源。
采样、判断和事件留存于独立目录，不用信号日收盘替代盘中成交价。
"""
from __future__ import annotations

import json
import math
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import datasource as ds, mainwave, market_scan, notifications, notifier, replay
from .config import load_config
from .scanstore import _atomic_write

DATA = Path(__file__).resolve().parents[1] / "data" / "wzq_intraday"
SH = ZoneInfo("Asia/Shanghai")
_lock = threading.Lock()
RULES = {"weak_buffer": 0.002, "break_buffer": 0.001, "volume_accel": 1.5,
         "confirm_seconds": 45, "quote_max_age": 60, "sample_max_gap": 120,
         "chase_buffer": 0.005}
# 邮件投递失败重试约束：最多 2 次、退避 5 分钟起步（配合 notifier 层熔断）。
MAIL_RETRY_MAX = 2
MAIL_RETRY_BACKOFF = 300
STAGES = {"waiting": "等待先弱", "weak": "已弱待收复", "reclaimed": "转强观察",
          "pending": "突破待确认", "confirmed": "买入候选", "invalid": "已失效",
          "chased": "超价放弃"}


def _num(value):
    try:
        v = float(value)
        return v if math.isfinite(v) and v > 0 else None
    except (ValueError, TypeError):
        return None


def _day(value):
    raw = str(value).replace("-", "")[:8]
    return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"


def _read(today):
    try:
        return json.loads((DATA / f"{today}.json").read_text())
    except FileNotFoundError:
        return {"date": today, "items": [], "prepared": False, "events": []}


def _write(state):
    DATA.mkdir(parents=True, exist_ok=True)
    _atomic_write(DATA / f"{state['date']}.json", state)


def _sealed(row, code, name):
    return (float(row["pct_change"]) >= mainwave._limit_up_threshold(code, name)
            and float(row["close"]) >= float(row["high"]) * 0.995)


def _prepare(prev, cfg):
    """只读取严格在今日之前的日线；不向券商/通知系统写入。"""
    try:
        names = json.loads((replay.BASE / "data/code_names.json").read_text())
    except (FileNotFoundError, ValueError):
        names = {}
    items, covered = [], 0
    for code, df in replay._load_bars().items():
        name = names.get(code, code)
        if not code.startswith(("60", "00", "68", "30")) or "退" in name:
            continue
        if not market_scan.pass_filter(code, name, None, cfg.market_filter.model_dump())[0]:
            continue
        dates = df["date"].astype(str).str[:10]
        history = df.loc[dates <= prev]
        if len(history) < 3 or str(history["date"].iloc[-1])[:10] != prev:
            continue
        covered += 1
        last, before = history.iloc[-1], history.iloc[-2]
        if not all(_num(last[k]) for k in ("close", "high", "low")) or not _num(before["close"]) or _sealed(last, code, name):
            continue
        streak = 0
        for i in range(len(history) - 2, -1, -1):
            if not _sealed(history.iloc[i], code, name):
                break
            streak += 1
        threshold = mainwave._limit_up_threshold(code, name)
        touched = float(last["high"]) / float(before["close"]) >= 1 + (threshold - .3) / 100
        kinds = []
        if streak >= 2:
            kinds.append("连板断板")
        if touched and float(last["close"]) <= float(last["high"]) * .985:
            kinds.append("炸板")
        if not kinds:
            continue
        # 瘦身回放索引不含成交额；只对少量候选读原CSV。
        raw = pd.read_csv(replay.CACHE_DIR / f"{code}.csv", usecols=["date", "amount"])
        amounts = raw.loc[raw.date.astype(str).str[:10] == prev, "amount"]
        if amounts.empty or not _num(amounts.iloc[-1]) or float(amounts.iloc[-1]) < 2e8:
            continue
        items.append({"code": code, "name": name, "background": "/".join(kinds),
                      "streak": streak, "reference_close": float(last["close"]),
                      "reference_low": float(last["low"]), "stage": "waiting",
                      "samples": [], "notified": [], "note": "等待今天实际出现弱势"})
    if covered < 100:
        raise ValueError(f"昨日K线覆盖不足（{covered}只），候选名单未就绪")
    return items


def _sample(q, now):
    if q.get("source") != "tencent":
        raise ValueError("非带时间戳腾讯行情，暂停确认")
    try:
        timestamp = datetime.strptime(str(q.get("quote_time")), "%Y%m%d%H%M%S").replace(tzinfo=SH)
    except ValueError as exc:
        raise ValueError("缺少有效行情时间") from exc
    if timestamp.date() != now.date() or not 0 <= (now - timestamp).total_seconds() <= RULES["quote_max_age"]:
        raise ValueError("行情过期或时间超前")
    if ds.market_status(timestamp)["status"] != "trading":
        raise ValueError("非连续交易行情")
    if timestamp.strftime("%H:%M") >= "14:57":
        raise ValueError("收盘集合竞价不产生买入候选")
    values = {k: _num(q.get(k)) for k in ("price", "open", "pre_close", "high", "low", "volume", "amount")}
    if not all(values.values()):
        raise ValueError("价格/成交量/成交额不完整")
    vwap = values["amount"] / (values["volume"] * 100)
    if not values["low"] * .98 <= vwap <= values["high"] * 1.02:
        raise ValueError("量额单位或分时均价异常")
    return {**values, "vwap": vwap, "ts": timestamp.timestamp(),
            "quote_time": timestamp.isoformat(timespec="seconds")}


def _advance(item, sample, gate):
    """纯状态迁移：此前样本构造高点/量速基准，再消费本次样本。"""
    stage = item["stage"]
    samples = item["samples"]
    if samples and sample["ts"] <= samples[-1]["ts"]:
        item["note"] = "行情时间未前进，等待新报价"
        return
    if samples and sample["ts"] - samples[-1]["ts"] > RULES["sample_max_gap"]:
        samples.clear()
        if stage == "pending":
            item["stage"] = stage = "weak"
        item.pop("pending_at", None)
    price = sample["price"]
    key = max(sample["open"], sample["vwap"], sample["pre_close"])
    # 前复权日线的最低价按当日昨收比例映射到实时价格尺度。
    stop = item["reference_low"] / item["reference_close"] * sample["pre_close"]
    previous_high = max((s["high"] for s in samples), default=sample["high"])
    rates = [(b["amount"] - a["amount"]) / (b["ts"] - a["ts"])
             for a, b in zip(samples, samples[1:]) if b["ts"] > a["ts"]]
    base = float(np.mean(rates[-3:])) if len(rates) >= 3 else None
    elapsed = sample["ts"] - samples[-1]["ts"] if samples else 0
    speed = (sample["amount"] - samples[-1]["amount"]) / elapsed if elapsed > 0 else None
    if samples and (sample["amount"] < samples[-1]["amount"] or sample["volume"] < samples[-1]["volume"]):
        item["note"] = "累计量额倒退，等待数据恢复"
        samples.clear()
        if stage == "pending":
            item["stage"] = "weak"
        return
    item.update({"price": round(price, 3), "vwap": round(sample["vwap"], 3),
                 "key_price": round(key, 3), "stop": round(stop, 3),
                 "quote_time": sample["quote_time"]})
    if stage not in ("invalid", "chased"):
        if price < stop:
            item.update(stage="invalid", note="跌破昨日低点，候选失效；今日新买仓位不能当日卖出")
        elif stage == "confirmed":
            if price < item["defense"]:
                item.update(stage="invalid", note="确认后跌回防守位，候选失效；不代表已成交止损")
            elif price > item["max_buy"]:
                item.update(stage="chased", note="超过追价上限，放弃本次候选")
        elif stage == "waiting":
            if price <= min(sample["open"], sample["vwap"]) * (1 - RULES["weak_buffer"]):
                item.update(stage="weak", weak_at=sample["quote_time"], note="已实际跌到开盘价与均价下方")
        elif price < key:
            item.update(stage="weak", note="尚未收复开盘价、昨收与分时均价")
            item.pop("pending_at", None)
        elif stage == "weak":
            item.update(stage="reclaimed", note="已收复关键位，等待放量突破此前高点")
        elif stage == "reclaimed":
            line = previous_high * (1 + RULES["break_buffer"])
            if base and base > 0 and speed is not None and speed >= base * RULES["volume_accel"] and price >= line:
                if price > line * (1 + RULES["chase_buffer"]):
                    item["note"] = "本次突破偏离过大，等待新机会，不追价"
                else:
                    item.update(stage="pending", pending_at=sample["ts"], breakout=line,
                                volume_base=base, defense=max(stop, key),
                                pending_max_buy=price * (1 + RULES["chase_buffer"]),
                                note="放量突破，等待至少45秒的新报价确认")
        elif stage == "pending":
            if price < max(item["breakout"], item["defense"]):
                item.update(stage="reclaimed", note="突破未站稳，重新等待")
            elif gate:
                item.update(stage="reclaimed", note=gate)
            elif price > item["pending_max_buy"]:
                item.update(stage="reclaimed", note="确认前已超追价上限，放弃本次突破")
            elif sample["ts"] - item["pending_at"] >= RULES["confirm_seconds"]:
                if speed is not None and speed >= item["volume_base"] * RULES["volume_accel"]:
                    change = (price / sample["pre_close"] - 1) * 100
                    if change >= mainwave._limit_up_threshold(item["code"], item["name"]) - .5:
                        item.update(stage="reclaimed", note="接近涨停，买进性不足，不确认")
                    else:
                        item.update(stage="confirmed", trigger_price=round(price, 3),
                                    max_buy=round(min(item["pending_max_buy"], price * (1 + RULES["chase_buffer"])), 3),
                                    confirmed_at=sample["quote_time"],
                                    note="先弱→收复→放量突破并持续确认；初始规则待验证")
                else:
                    item.update(stage="reclaimed", note="确认期间量速不足，重新等待")
    samples.append(sample)
    del samples[:-8]


def _gate(cfg, today, prev):
    reg = cfg.market_regime
    if reg.ignition_bomb_gate_enabled:
        bomb = (replay.market_sentiment().get(prev) or {}).get("bomb_rate")
        if bomb is None or not math.isfinite(float(bomb)):
            return "昨日炸板率缺失，暂停确认"
        if float(bomb) > reg.ignition_bomb_rate_max:
            return "昨日炸板率超过阈值，暂停确认"
    if reg.momentum_dead_zone_enabled:
        momentum = replay.market_momentum(5).get(prev)
        if momentum is None or not math.isfinite(float(momentum)):
            return "昨日市场动量缺失，暂停确认"
        if reg.momentum_dead_low <= momentum < reg.momentum_dead_high:
            return "昨日动量位于死区，暂停确认"
    if reg.enabled and reg.weak_action == "pause":
        market = ds.market_regime()
        if market.get("degraded") or not market.get("bull"):
            return "大盘弱势或数据缺失，暂停确认"
    if reg.ignition_enabled:
        ignition = ds.ignition_premium(today.replace("-", ""), ttl=30)
        median = ignition.get("median")
        if ignition.get("degraded") or median is None or not math.isfinite(float(median)):
            return "点火数据缺失，暂停确认"
        if int(ignition.get("n") or 0) < reg.ignition_min_pool or float(median) < reg.ignition_threshold:
            return "情绪未点火或样本不足，暂停确认"
        if reg.ignition_min_breadth > 0:
            breadth = ds.limit_up_pool_detail(today.replace("-", ""), ttl=30)
            if not breadth or len(breadth) < reg.ignition_min_breadth:
                return "实时涨停广度不足或缺失，暂停确认"
    return ""


def _build_push(item, gate):
    """构建单票待推送项（不发送）。返回 dict(dedup/label/title/body) 或 None。

    质量闸门（bt_wzq_gate 回测，2026-12-16 接入）：突破后价格勉强站上触发价(<1%)
    是全场最差档（T+1 -2.42%/T+5 -3.66%），不发「买入候选」提醒、降级为观察通道；
    脱离≥3% 为质量确认档（T+1 +5.02%/胜率71.3%）。质量回升后可再发正式提醒。
    """
    stage = item["stage"]
    if stage == "confirmed" and gate:
        return None
    push_stage = stage
    if stage == "confirmed":
        try:
            gain = (float(item["price"]) / float(item["trigger_price"]) - 1) * 100
            if gain < 1.0:
                if "质量闸门降级为观察" not in item["note"]:
                    item["note"] = (f"{item['note']}｜脱离触发价仅{gain:.1f}%<1%，"
                                    "回测该档 T+5 -3.66%（最差），质量闸门降级为观察")
                push_stage = "reclaimed"
            elif gain >= 3.0:
                if "质量确认档" not in item["note"]:
                    item["note"] = (f"{item['note']}｜脱离触发价{gain:.1f}%≥3%，"
                                    "质量确认档（回测 T+1 +5.02%/胜率71.3%）")
        except (KeyError, TypeError, ZeroDivisionError, ValueError):
            pass
    if push_stage not in ("reclaimed", "confirmed", "invalid", "chased"):
        return None
    # 去重键用推送档位：降级观察=confirmed_obs（质量回升后仍可再发 confirmed）。
    # 已推送过且无投递错误 → 不再推送；有 delivery_error（部分渠道未送达）→ 允许重建推送以重试。
    dedup = stage if push_stage == stage else f"{stage}_obs"
    repeat = dedup in item["notified"]
    if repeat and not item.get("delivery_error"):
        return None
    # 2026-12-20：投递失败重试加次数上限 + 退避，防止 SMTP 限流时每 45 秒一轮的
    # 「已失效」重建推送死亡螺旋（12-16 单日 168 封失效邮件、178 封发送失败）。
    if repeat and item.get("delivery_error"):
        retry = item.setdefault("mail_retry", {}).get(dedup, {})
        if int(retry.get("count", 0)) >= MAIL_RETRY_MAX:
            item["delivery_error"] = "邮件重试已达上限，停止重试（避免限流刷屏）"
            return None
        if float(retry.get("next_ts", 0)) > datetime.now(SH).timestamp():
            return None  # 退避窗口内静默，等下一次到点再重建
    label = STAGES[push_stage]
    body = (f"{item['name']}({item['code']})｜昨日{item['background']}｜{label}"
            f"\n行情 {item['quote_time']}，现价{item['price']}，分时均价{item['vwap']}"
            f"\n{item['note']}")
    if "max_buy" in item:
        body += (f"\n触发价{item['trigger_price']}；最高接受价{item['max_buy']}；"
                 f"防守位{item['defense']:.3f}；昨日低点{item['stop']}")
    if gate:
        body += f"\n市场确认暂停：{gate}"
    return {"dedup": dedup, "label": label, "body": body, "item": item, "repeat": repeat}


def send_batch(pushes: list[dict], today: str) -> None:
    """同一轮扫描的推送合并为一封邮件发送（用户诉求：同时段提醒一起分析）。

    站内通知仍逐条入列表（repeat 条目不重复入站内）；邮件只发一封，
    条目用分隔线隔开。每条按自身 mail_sent 记账：重试轮次只补未送达渠道，
    广播取各条待发渠道的并集；失败渠道在条目上标记重试。
    """
    if not pushes:
        return
    channels = [ch for ch in load_config().notification if ch.enabled]
    for p in pushes:
        item = p["item"]
        if not p.get("repeat"):
            notifications.add(f"【盘中弱转强·{p['label']}】{item['name']}", p["body"], [], kind="market")
            item["notified"].append(p["dedup"])
    if not channels:
        return
    if len(pushes) == 1:
        p = pushes[0]
        title = f"【盘中弱转强·{p['label']}】{today} {p['item']['name']}"
        body = p["body"] + "\n买入候选不等于成交；不自动下单。当天新买A股不能当日卖出。规则待前瞻验证。"
    else:
        n_confirm = sum(1 for p in pushes if p["label"] in ("确认", "质量确认"))
        title = f"【盘中弱转强】{today} 共{len(pushes)}条"
        if n_confirm:
            title += f"（买入候选{n_confirm}）"
        sep = "\n\n────────────────────\n\n"
        body = sep.join(p["body"] for p in pushes)
        body += ("\n\n买入候选不等于成交；不自动下单。当天新买A股不能当日卖出。"
                 "规则待前瞻验证。")
    pending = set()
    for p in pushes:
        item = p["item"]
        sent = item.setdefault("mail_sent", {}).setdefault(p["dedup"], [])
        pending.update(ch.id for ch in channels if ch.id not in sent)
    targets = [ch for ch in channels if ch.id in pending]
    if not targets:
        for p in pushes:
            p["item"].pop("delivery_error", None)
        return
    results = notifier.broadcast(targets, title, body, [])
    failed = {r.get("channel_id") for r in (results or []) if not r.get("success")}
    for p in pushes:
        item = p["item"]
        sent = item.setdefault("mail_sent", {}).setdefault(p["dedup"], [])
        sent.extend(ch.id for ch in targets if ch.id not in failed and ch.id not in sent)
        if failed:
            names = [ch.name or ch.id for ch in targets if ch.id in failed]
            retry = item.setdefault("mail_retry", {}).setdefault(
                p["dedup"], {"count": 0, "next_ts": 0.0})
            retry["count"] = int(retry.get("count", 0)) + 1
            retry["next_ts"] = datetime.now(SH).timestamp() + MAIL_RETRY_BACKOFF
            item["delivery_error"] = (f"邮件未送达（第 {retry['count']} 次），"
                                      f"{int(MAIL_RETRY_BACKOFF)} 秒后重试：" + "、".join(names))
        else:
            item.pop("delivery_error", None)
            item.setdefault("mail_retry", {}).pop(p["dedup"], None)


def poll():
    if not _lock.acquire(blocking=False):
        return {"success": False, "reason": "扫描进行中"}
    now = datetime.now(SH)
    today = now.strftime("%Y-%m-%d")
    state = None
    try:
        cfg = load_config()
        if not cfg.scan.intraday_wzq_enabled:
            return {"success": True, "reason": "盘中弱转强已关闭"}
        if ds.market_status(now)["status"] != "trading" or now.strftime("%H:%M") >= "14:57":
            return {"success": True, "reason": "非连续交易时段"}
        state = _read(today)
        previous = [_day(d) for d in ds._trading_dates_back(8) if _day(d) < today]
        if not previous:
            raise ValueError("上一交易日不可用")
        prev = previous[-1]
        if state.get("prev_date") != prev or not state.get("prepared"):
            state = {"date": today, "prev_date": prev, "prepared": True,
                     "items": _prepare(prev, cfg), "events": [], "rules": RULES}
        try:
            gate = _gate(cfg, today, prev)
        except Exception as exc:  # noqa: BLE001
            gate = f"市场闸门数据不可用：{str(exc)[:100]}"
        state.update(gate=gate, last_scan=now.isoformat(timespec="seconds"), error=None)
        quotes = ds.spot_quote_map([it["code"] for it in state["items"]]) if state["items"] else {}
        received_at = datetime.now(SH)
        pushes: list[dict] = []
        for item in state["items"]:
            try:
                sample = _sample(quotes.get(item["code"], {}), received_at)
            except ValueError as exc:
                item["note"] = str(exc)
                item["quote_ok"] = False
                continue
            live_name = str((quotes.get(item["code"]) or {}).get("name") or item["name"])
            if "退" in live_name or not market_scan.pass_filter(item["code"], live_name, sample["price"], cfg.market_filter.model_dump())[0]:
                item.update(quote_ok=False, note="当前筛选配置已排除此标的")
                continue
            item["quote_ok"] = True
            item["turnover"] = _num(quotes[item["code"]].get("turnover"))
            item["volume_ratio"] = _num(quotes[item["code"]].get("volume_ratio"))
            old = item["stage"]
            _advance(item, sample, gate)
            event = {"code": item["code"], "sample": sample, "stage": item["stage"],
                     "note": item["note"], "gate": gate}
            DATA.mkdir(parents=True, exist_ok=True)
            with (DATA / f"{today}.jsonl").open("a") as log:
                log.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
            if old != item["stage"]:
                state["events"].append({**event, "sample": {"price": sample["price"], "quote_time": sample["quote_time"]}})
            try:
                push = _build_push(item, gate)
                if push:
                    pushes.append(push)
            except Exception as exc:  # noqa: BLE001
                item["delivery_error"] = str(exc)[:120]
        try:
            send_batch(pushes, today)
        except Exception as exc:  # noqa: BLE001
            for p in pushes:
                p["item"]["delivery_error"] = str(exc)[:120]
        state["events"] = state["events"][-200:]
        _write(state)
        return {"success": True, "checked": len(state["items"]), "gate": gate}
    except Exception as exc:  # noqa: BLE001
        state = state or {"date": today, "items": [], "prepared": False, "events": []}
        state.update(error=str(exc)[:200], last_scan=now.isoformat(timespec="seconds"))
        _write(state)
        return {"success": False, "reason": state["error"]}
    finally:
        _lock.release()


def status():
    now = datetime.now(SH)
    today = now.strftime("%Y-%m-%d")
    state = _read(today)  # 原子替换读取，无需等待联网中的扫描锁。
    cfg = load_config()
    market = ds.market_status(now)["status"]
    rows = []
    for item in state["items"]:
        row = {k: v for k, v in item.items() if k != "samples"}
        samples = item.get("samples", [])
        fresh = bool(samples and 0 <= now.timestamp() - samples[-1]["ts"] <= RULES["quote_max_age"])
        row.update(stage_label=STAGES[item["stage"]],
                   actionable=bool(cfg.scan.intraday_wzq_enabled and item["stage"] == "confirmed"
                                   and item.get("quote_ok") and fresh and market == "trading"
                                   and now.strftime("%H:%M") < "14:57" and not state.get("gate")))
        rows.append(row)
    return {**state, "enabled": cfg.scan.intraday_wzq_enabled,
            "market_status": market,
            "interval_seconds": 45,
            "rules": RULES, "items": rows}

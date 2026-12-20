"""持仓卖出风控：仅对「已标记持有」的股票做盘中提醒。

- 日内下跌和冲高回落独立检查报价，盘中分档预警，不参与尾盘确认。
- 天量破位：行情源量比 ≥ 阈值（默认5倍）且阴线、跌破前低或MA5；
- 20日线：MA20 五日斜率向下 + 跌破超 1% 缓冲；盘中触碰先预警，
  尾盘（默认14:50）要求今日与昨日均有效跌破才发确认。
统计依据见对话中的多源回测汇总；单一信号不是高胜率保证，故按「预警/确认」分级。
"""
from __future__ import annotations

import threading
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import datasource as ds
from .config import SellConfig, StrategyRules, effective_config, load_config


class SellState:
    def __init__(self) -> None:
        self.signals: list[dict[str, Any]] = []
        self.sent_keys: set[str] = set()
        self.sent_date: str = ""
        self.last_scan: str | None = None
        self.last_mode: str | None = None
        self.checked_codes: set[str] = set()
        self.structures: dict[str, str] = {}
        self.quoted_codes: set[str] = set()
        self.last_price_check: str | None = None
        # 确认冷却：{code: (峰值价, 类型)}。同一波下跌确认过一次后，只要股价未收复峰值
        # （上涨超 cooldown_reset_pct 视为创新高、开启新一波），后续急跌只盘中预警，不再尾盘确认。
        self.confirm_peak: dict[str, tuple[float, str]] = {}
        # 主动止盈：盘中峰值 {code: (交易日YYYYMMDD, 当日最高价)}。
        # 照搬 ETF 口径，按交易日重置（quote_time 日期变化即清旧峰值）。
        self.spike_peak: dict[str, tuple[str, float]] = {}
        self._lock = threading.RLock()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": False,
                "last_scan": self.last_scan,
                "last_mode": self.last_mode,
                "signal_count": len(self.signals),
            }


state = SellState()


def _f(v: Any) -> float | None:
    try:
        f = float(v)
        return None if pd.isna(f) else f
    except (TypeError, ValueError):
        return None


def _completed_history(code: str) -> pd.DataFrame | None:
    hist = ds.stock_history(code, days=130)
    if hist is None or hist.empty:
        return None
    eff = ds.effective_trading_date()
    dates = [str(x)[:10].replace("-", "") for x in hist["date"]]
    # _evaluate始终追加目标交易日快照，因此完整收盘K线也须排除，避免重复计算。
    target = str(eff["date"]).replace("-", "")[:8]
    if dates and dates[-1] == target:
        hist = hist.iloc[:-1].copy()
        dates.pop()
    if eff.get("previous_date") and (not dates or dates[-1] != eff["previous_date"]):
        return None
    return hist


def _recent_seals(code: str, hist: pd.DataFrame) -> list[int]:
    """纪律卡和持仓监控共用近20根日线的封板位置。"""
    th = 19.5 if code.startswith(("688", "689", "300", "301")) else 9.8
    bars = hist.tail(20)
    sealed = (bars["pct_change"].astype(float) >= th) & (
        bars["close"].astype(float) >= bars["high"].astype(float) * 0.995)
    return [i for i, hit in enumerate(sealed, len(hist) - len(bars)) if hit]


def _holding_structure(code: str, hist: pd.DataFrame, q: dict, rules: StrategyRules) -> str:
    """用上一交易日已经确定的价位判断形态，仅供持仓复核。"""
    price, pre = q["price"], q["pre_close"]
    op, high, low = (_f(q.get(k)) or 0 for k in ("open", "high", "low"))
    if not (0 < low <= min(op, price) <= max(op, price) <= high < float("inf")):
        return ""
    if round(float(hist["close"].iloc[-1]), 2) != pre:
        return ""
    stamp = q["quote_time"]
    closed = stamp[8:] >= "150000"
    notes = []
    if low < op <= price and 3 * (price - low) >= 2 * (high - low):
        notes.append("高承接（下探后收回开盘价，位于日内上三分之一）")
    if op > price > pre:
        notes.append("假阴真阳（低于开盘，仍高于昨收）")

    def resistance(label: str, level: float) -> str:
        if price > level:
            action = "收盘突破" if closed else "暂越，待收盘"
        elif high > level:
            action = "冲高后收盘未站稳" if closed else "冲高回落"
        else:
            action = "未突破"
        return f"{label} {level:.2f} {action}"

    top = hist["high"].tail(20).max()
    label = "前20日高点"
    if len(hist) >= rules.box_days:
        box = hist.tail(rules.box_days)
        upper, lower = box["high"].max(), box["low"].min()
        if lower > 0 and upper <= lower * (1 + rules.box_max_range):
            box_label = f"{rules.box_days}日箱顶"
            if upper == top:
                label += "/" + box_label
            else:
                notes.append(resistance(box_label, upper))
    notes.append(resistance(label, top))
    seals = _recent_seals(code, hist)
    if seals:
        i = seals[-1]
        support = ds.limit_midpoint(hist.iloc[i])
        if (hist["low"].iloc[i + 1:].astype(float).round(3) < support).any():
            action = "此前已跌破"
        elif low < support:
            action = "跌破后收回" if price >= support else "跌破未收回"
        elif low <= support * 1.02 and (low < pre or low < op):
            action = "回踩未破"
        else:
            action = "未回踩"
        notes.append(f"{str(hist['date'].iloc[i])[:10]} 涨停日高低价中点 {support:.8g} {action}")
    phase = "收盘" if closed else "盘中"
    return f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]} {stamp[8:10]}:{stamp[10:12]} {phase} {price:.2f}｜" + "｜".join(notes)


def _limit_close_break(code: str, name: str, q: dict, hist: pd.DataFrame, mode: str) -> dict | None:
    """昨收守住涨停日中点，盘中先预警，14:45 按最新有效报价复核。"""
    price, pre = q["price"], q["pre_close"]
    if round(float(hist["close"].iloc[-1]), 2) != pre:
        return None
    seals = _recent_seals(code, hist)
    if not seals:
        return None
    bar = hist.iloc[seals[-1]]
    line = ds.limit_midpoint(bar)
    low = _f(q.get("low"))
    check_price = min(price, low) if mode == "intraday" and low and low > 0 else price
    if not check_price < line <= pre:
        return None
    stamp = q["quote_time"]
    vr = _f(q.get("volume_ratio"))
    reason = f"跌破 {str(bar['date'])[:10]} 涨停日高低价中点 {line:.8g}"
    if mode == "limit":
        level = "确认"
        reasons = [f"14:45 复核，现价 {price:.2f} {reason}，触发持仓纪律卡的减仓/离场条件"]
    elif price >= line:
        # 2026-12-16 降级：盘中跌破后已收回中点上方=回踩洗盘形态（贝岭 12-08 盘中
        # 杀到 20.26 破中点 20.73、收盘收回 22.83，随后 12-15 涨停——原「预警」会把
        # 用户在主升浪洗盘段吓出局）。观察级走【持仓观察】通道；14:45 复核仍低于
        # 中点才恢复预警/确认，纪律不变。
        level = "观察"
        reasons = [f"盘中最低 {check_price:.2f} {reason}，跌破后收回，现价 {price:.2f}",
                   "回踩涨停日中点后收回属洗盘形态；14:45 复核若仍低于中点将升级"]
    else:
        ma10 = (hist["close"].tail(9).astype(float).sum(skipna=False) + price) / 10
        watch = vr is not None and 0 < vr < 1 and price >= ma10
        level = "观察" if watch else "预警"
        reasons = [f"现价 {price:.2f} {reason}，待14:45复核"]
        if watch:
            reasons.append(f"量比 {vr:.2f}，缩量且守住 MA10({ma10:.2f})，观察能否收回")
    return {"code": code, "name": name, "price": price, "change_pct": q["change_pct"],
            "volume_ratio": vr, "quote_time": stamp, "date": f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}",
            "time": f"{stamp[8:10]}:{stamp[10:12]}", "level": level,
            "strategy": "涨停日中点跌破", "reasons": reasons}


def _evaluate(code: str, name: str, quote: dict[str, Any],
              rules: dict[str, Any], mode: str,
              cost: float | None = None, bull: bool = False,
              history: pd.DataFrame | None = None) -> list[dict[str, Any]]:
    hist = history if history is not None else _completed_history(code)
    if hist is None or len(hist) < 25:
        return []
    closes = [float(x) for x in hist["close"].astype(float)]
    lows = [float(x) for x in hist["low"].astype(float)]
    highs = [float(x) for x in hist["high"].astype(float)]
    cur = _f(quote.get("price"))
    op = _f(quote.get("open"))
    pct = _f(quote.get("change_pct"))
    low_now = _f(quote.get("low")) or cur
    vr = _f(quote.get("volume_ratio"))
    if cur is None:
        return []
    closes.append(cur)
    s = pd.Series(closes)
    # pct_series：含今日的逐日涨跌幅序列（供后续通道使用）
    pct_series = [float(x) for x in hist["pct_change"].astype(float)] + [float(pct or 0)]
    ma = s.rolling(20).mean()
    ma20 = float(ma.iloc[-1]) if pd.notna(ma.iloc[-1]) else 0.0
    ma20_prev = float(ma.iloc[-2]) if len(ma) >= 2 and pd.notna(ma.iloc[-2]) else 0.0
    ma5 = float(s.rolling(5).mean().iloc[-1])
    ma10 = float(s.rolling(10).mean().iloc[-1]) if len(s) >= 10 else 0.0
    prev_close = closes[-2]
    prev_low = lows[-1]
    slope = (ma20 - float(ma.iloc[-6])) / float(ma.iloc[-6]) if (
        len(ma) >= 6 and pd.notna(ma.iloc[-6]) and float(ma.iloc[-6]) > 0
    ) else 0.0
    buffer = float(rules.get("ma20_buffer", 0.01))
    slope_limit = float(rules.get("ma20_slope", -0.005))
    surge_limit = float(rules.get("volume_surge_ratio", 5.0))

    def pct_val(j):
        """历史第 j 日涨跌幅（j 从 0 起）。"""
        try:
            return float(hist["pct_change"].astype(float).iloc[j])
        except Exception:
            return None

    if vr is None:
        vols = [float(x) for x in hist["volume"].astype(float)[-5:]]
        qvol = _f(quote.get("volume"))
        base = sum(vols) / len(vols) if vols else 0
        # 降级源无量比字段时按「已过交易时长占比」折算全天量：
        # 盘中 quote.volume 只是当日累计量（如10:30仅约1/4），直接除全天基期会
        # 低估3~4倍，导致天量破位盘中漏报（2026-11-21 审计确认的缺口）。
        frac = 1.0
        if mode == "intraday":
            now = datetime.now(ZoneInfo("Asia/Shanghai"))
            t = now.time()
            if t >= datetime.strptime("13:00", "%H:%M").time():
                mins = 120 + (now.hour * 60 + now.minute - 13 * 60)
            elif t >= datetime.strptime("9:30", "%H:%M").time():
                mins = min(120, max(0, now.hour * 60 + now.minute - 9 * 60 - 30))
            else:
                mins = 0
            frac = max(0.15, min(1.0, mins / 240))
        vr = (qvol / (base * frac)) if (qvol and base) else 0.0

    out: list[dict[str, Any]] = []
    eff = ds.effective_trading_date()
    common = {
        "code": code, "name": name, "price": round(cur, 2),
        "quote_time": quote.get("quote_time"), "change_pct": round(pct, 2) if pct is not None else None, "volume_ratio": round(vr, 2),
        # 信号日期按数据交易日，休市时不再是自然日
        "date": f"{eff['date'][:4]}-{eff['date'][4:6]}-{eff['date'][6:]}",
        "time": datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%H:%M"),
    }

    # 1) 天量破位：量比达标 + 阴线 + 破前低或MA5
    is_yin = bool((op and cur < op) or (pct is not None and pct < 0))
    broke = bool(cur < prev_low or (ma5 > 0 and cur < ma5))
    surge_hit = (vr >= surge_limit and is_yin and
                 (broke or (mode == "intraday" and (pct or 0) <= -1.5)))
    if surge_hit:
        reasons = [
            f"量比{vr:.1f}倍达天量阈值{surge_limit:g}",
            f"现价{cur:.2f}低于前低{prev_low:.2f}" if cur < prev_low else f"现价跌破MA5({ma5:.2f})",
            f"当日{(pct or 0):+.2f}%",
        ]
        if mode == "confirm":
            reasons.append("尾盘按近收盘价确认")
        else:
            reasons.append("盘中预警，尾盘再确认")
        out.append({**common, "strategy": "天量破位",
                    "level": "确认" if mode == "confirm" else "预警",
                    "reasons": reasons})

    # 2) 20日线：盘中触碰预警；尾盘两条通道取并集
    #    严格通道：今日+昨日均有效跌破且五日斜率向下（适合趋势走坏）；
    #    快速通道：单日有效跌破 MA20 超 fast_break_pct 且收阴线（适合快速杀跌，不必等斜率转负）。
    # 涨停/大阳日豁免（2026-12-16）：封板或涨幅≥7% 的大阳日不执行趋势破位离场——
    #   下降趋势中的低位首板/准首板（贝岭 11-27 +9.78% 大阳即触发本通道确认）与
    #   弱转强点火日正是买入侧核心场景，同日喊「按纪律离场」自相矛盾；只降级一天，
    #   次日仍破位由本通道或 MA10 连续通道继续确认。
    sealed_or_big_up = False
    try:
        lp = ds.limit_price(code, prev_close) if prev_close > 0 else 0.0
        sealed_or_big_up = bool(lp and cur >= lp - 1e-6) or bool(pct is not None and pct >= 7.0)
    except Exception:  # noqa: BLE001
        sealed_or_big_up = bool(pct is not None and pct >= 7.0)
    ma20_hit = ma20 > 0 and cur < ma20 * (1 - buffer)
    ma20_prev_hit = ma20_prev > 0 and prev_close < ma20_prev * (1 - buffer)
    strict_break = bool(ma20_hit and ma20_prev_hit and slope <= slope_limit)
    fast_enabled = bool(rules.get("fast_break_enabled", True))
    fast_pct = float(rules.get("fast_break_pct", 0.02))
    fast_break = bool(fast_enabled and ma20 > 0 and cur < ma20 * (1 - fast_pct) and is_yin)
    if mode == "confirm":
        ma_hit = strict_break or fast_break
    else:
        ma_hit = bool((ma20 > 0 and (cur < ma20 or low_now < ma20 * 0.995)) or ma20_hit)
    skip_confirm = bool(mode == "confirm" and sealed_or_big_up)
    if ma_hit:
        reasons = [
            f"MA20={ma20:.2f}，现价{cur:.2f}" + (f"（跌破{buffer * 100:g}%缓冲）" if ma20_hit else "（盘中触碰）"),
            f"MA20五日斜率{slope * 100:+.2f}%",
        ]
        if mode == "confirm":
            if fast_break and not strict_break:
                reasons.append(f"快速破位：单日跌破MA20超{fast_pct * 100:g}%且收阴")
            else:
                reasons.append("昨日亦有效跌破MA20")
            if skip_confirm:
                reasons.append("当日涨停/涨幅≥7%大阳，趋势破位暂缓确认——涨停日不执行离场，次日复盘再定")
            else:
                reasons.append("尾盘确认，按纪律执行")
        else:
            reasons.append("盘中预警，需尾盘确认")
        out.append({**common, "strategy": "20日线破位",
                    "level": "确认" if (mode == "confirm" and not skip_confirm) else "预警",
                    "reasons": reasons})

    # 3) 盘中急跌由报价通道独立检查，尾盘保留缩量跌停和 MA10 确认。
    rapid_enabled = bool(rules.get("rapid_drop_enabled", True))
    ma10_enabled = bool(rules.get("ma10_break_enabled", True))
    ma10_drop = float(rules.get("ma10_break_drop_pct", 0.05))
    drop = max(0.0, -(pct or 0.0))

    # 浮盈分档（2026-11-21）：厚利票放宽急跌阈值 + 10日线移动止盈，让主升浪跑完。
    # 基准档：急跌8%、缩量跌停9.5%；厚利档（浮盈≥15%）：急跌12%、缩量11.5%、破MA10即确认。
    profit_pct = ((cur - cost) / cost * 100) if (cost and cost > 0) else 0.0
    tier_on = bool(rules.get("tier_enabled", True))
    thick = bool(tier_on and cost and cost > 0 and profit_pct >= float(rules.get("tier_profit_pct", 0.30)) * 100)
    if thick:
        shrink_drop = float(rules.get("tier_shrink_drop", 0.115))
        trail_ma10 = bool(rules.get("tier_ma10_trail", True))
    else:
        shrink_drop = float(rules.get("shrink_limit_drop", 0.095))
        trail_ma10 = False

    if mode == "confirm":
        # 急跌确认收紧（用户 2026-11-21 决策）：放量急跌多为强势票洗盘，缩量跌停才是趋势末端。
        # 原「单日急跌≥8%且收阴即确认」对金健9/15、万向9/3/9/10/9/24等洗盘日误报，改为：
        #   缩量跌停通道（量比≤shrink_limit_ratio 且跌幅≥shrink_limit_drop 且收阴）或 破MA10确认。
        # 盘中 intraday 急跌预警保持原样（提前提示照发），只收紧尾盘确认。
        shrink_ratio = float(rules.get("shrink_limit_ratio", 0.5))
        shrink_limit_hit = bool(rapid_enabled and vr <= shrink_ratio
                                and drop >= shrink_drop * 100 and is_yin)
        ma10_confirm = bool(ma10_enabled and ma10 > 0 and cur < ma10
                            and drop >= ma10_drop * 100 and is_yin)
        # 厚利档移动止盈：浮盈≥15%时，收盘跌破MA10且收阴即确认，不等急跌8%。
        # 目的是让会稽山/万向这类主升浪在均线走坏时离场，而非被单日急跌洗出。
        trail_confirm = bool(thick and trail_ma10 and ma10 > 0 and cur < ma10 and is_yin)
        # 强市放宽卖出（默认关）：强市里不因单日急跌/破MA10 砍仓，弱市照常。
        # 2026-11-30 五年回测：现行配置 +1.44% → 关第3通道 +1.31%，全线劣化，默认不启用。
        bull_relax = bool(rules.get("bull_relax_enabled", False)) and bull
        if (shrink_limit_hit or ma10_confirm or trail_confirm) and not bull_relax:
            reasons = [f"尾盘{(pct or 0):+.2f}%，现价{cur:.2f}"]
            if trail_confirm and not shrink_limit_hit and not ma10_confirm:
                reasons.append(f"厚利档移动止盈：浮盈{profit_pct:.1f}%≥{float(rules.get('tier_profit_pct', 0.30)) * 100:g}%，"
                               f"收盘跌破MA10({ma10:.2f})")
            elif ma10_confirm:
                reasons.append(f"收盘跌破MA10({ma10:.2f})，跌幅达{ma10_drop * 100:g}%")
            else:
                reasons.append(f"缩量跌停：量比{vr:.2f}≤{shrink_ratio:g}、跌幅达{shrink_drop * 100:g}%，买盘枯竭非洗盘")
            reasons.append("尾盘确认，按纪律执行")
            # peak=本轮下跌前的近20日高点，供冷却期判断股价是否收复/创新高
            peak = max(highs[-21:-1]) if len(highs) >= 21 else (max(highs) if highs else cur)
            out.append({**common, "strategy": "急跌破位",
                        "level": "确认", "reasons": reasons, "peak": round(peak, 2)})
    # 4) MA10连续破位（第4通道）：连续N天收盘跌破MA10即确认卖出。
    #    比 MA20 三通道更快，比单日急跌更稳——两根K线确认趋势而非噪音。
    ma10_consec_on = bool(rules.get("ma10_consec_enabled", True))
    ma10_consec_n = max(2, int(rules.get("ma10_consec_days", 2)))
    if ma10_consec_on and ma10 > 0:
        consec = 0
        for j in range(len(closes) - 1, max(0, len(closes) - ma10_consec_n - 2), -1):
            ma10_j = float(pd.Series(closes[:j + 1]).rolling(10).mean().iloc[-1]) if j >= 9 else None
            if ma10_j and closes[j] < ma10_j:
                consec += 1
            else:
                break
        if consec >= ma10_consec_n:
            reasons = [f"连续{consec}个交易日低于MA10({ma10:.2f})，趋势转弱"]
            # 涨停/大阳日豁免（2026-12-16，同 20日线通道）：弱转强点火日不执行离场，
            # 次日仍破位再确认。
            if mode == "confirm" and sealed_or_big_up:
                reasons.append("当日涨停/涨幅≥7%大阳，暂缓确认——涨停日不执行离场，次日复盘再定")
                out.append({**common, "strategy": "MA10连续破位",
                            "level": "预警", "reasons": reasons})
            else:
                reasons.append("尾盘确认，按纪律执行" if mode == "confirm" else "今日按盘中价暂计，待尾盘确认")
                out.append({**common, "strategy": "MA10连续破位",
                            "level": "确认" if mode == "confirm" else "预警",
                            "reasons": reasons})

    # 5) 首板后第4次回踩MA10（第5通道）：涨停后每次回踩MA10附近均视为一次考验，
    #    第4次说明主力反复护盘已到极限。从30日内最近涨停日起算，
    #    统计"收盘触及MA10（close ≤ MA10×1.02）且未大阳线脱离（pct < +3%）"的回踩事件次数。
    #    连续多天贴线只算同一次回踩，反弹离开后再次贴近才是新的一次。
    touch_exit_on = bool(rules.get("touch_ma10_exit_enabled", True))
    touch_th = max(2, int(rules.get("touch_ma10_count", 4)))
    touch_win = max(10, int(rules.get("touch_ma10_window", 30)))
    if touch_exit_on and ma10 > 0:
        # 找最近涨停日 L（30日内最近一次收盘封板）
        L = None
        dl = [str(x) for x in hist.get("date", pd.RangeIndex(len(closes)))]
        for j in range(len(closes) - 1, max(len(closes) - touch_win - 1, -1), -1):
            th = 19.5 if code.startswith(("688", "689", "300", "301")) else 9.8
            pcv = pct_val(j)
            if pcv is not None and pcv >= th and closes[j] >= highs[j] * 0.995:
                L = j
                break
        if L is not None and len(closes) - L >= 4:
            # 统计回踩事件次数：
            # 单日回踩 = 收盘价 ≤ MA10×1.02（触及或跌破）且当日涨跌幅 < +3%（非大阳线突破）
            # 连续符合条件的天数合并为一次回踩事件。
            # 可选：计数起点从最近一次强势日（涨幅≥touch_strong_pct）的次日起算——
            # 洗盘反包的入场日即反包大阳，等价于"从买入日起算"，入场前洗盘段的
            # 回踩不再占用计数；强势日之后第4次回踩才是真正的护盘极限。
            pc_series = pct_series  # 已在上面定义
            start = L + 1
            if bool(rules.get("touch_strong_reset_enabled", False)):
                strong_th = float(rules.get("touch_strong_pct", 5.0) or 5.0)
                for s0 in range(len(closes) - 2, L, -1):
                    v = pc_series[s0]
                    if v is not None and v >= strong_th:
                        start = max(start, s0 + 1)
                        break
            touch_cnt = 0
            prev_touch = False
            for j in range(start, len(closes)):
                ma10_j = float(pd.Series(closes[:j + 1]).rolling(10).mean().iloc[-1]) if j >= 9 else None
                is_touch = (ma10_j is not None and closes[j] <= ma10_j * 1.02
                            and pc_series[j] < 3.0)
                if is_touch and not prev_touch:
                    touch_cnt += 1
                prev_touch = is_touch
            if touch_cnt >= touch_th:
                reasons = [f"30日内涨停后已{touch_cnt}次回踩MA10({ma10:.2f})，护盘次数达极限"]
                reasons.append("尾盘确认，按纪律执行" if mode == "confirm" else "盘中预警，待尾盘确认")
                out.append({**common, "strategy": "首板回踩MA10极限",
                            "level": "确认" if mode == "confirm" else "预警",
                            "reasons": reasons})

    # 6) 三次放量（第6通道）：从波内首次涨停起算，累计3次放量即预警离场——不贪最后一个铜板。
    #    回测（6-11月，3406样本）：第3次放量次日开盘卖出，67.8% 的情况优于继续持有。
    surge_on = bool(rules.get("surge_exit_enabled", False))
    if surge_on:
        try:
            vols = hist["volume"].astype(float).to_numpy()
        except Exception:  # noqa: BLE001
            vols = None
        # 注意：closes 含实时追加行（len=closes 可能比 vols 多1），vols 与历史行对齐，直接使用
        if vols is not None and len(vols) >= 26:
            th_ch = 19.5 if code.startswith(("688", "689", "300", "301")) else 9.8
            n_v = len(vols)
            w = max(5, int(rules.get("surge_window", 20)))
            lo = max(1, n_v - w)
            wave_start = None
            for j0 in range(lo, n_v):
                sealed_j0 = (pct_val(j0) or 0) >= th_ch and closes[j0] >= highs[j0] * 0.995
                prev_sealed = (pct_val(j0 - 1) or 0) >= th_ch and closes[j0 - 1] >= highs[j0 - 1] * 0.995
                if sealed_j0 and not prev_sealed:
                    wave_start = j0
                    break
            if wave_start is None and any(
                    (pct_val(k) or 0) >= th_ch and closes[k] >= highs[k] * 0.995 for k in range(lo, n_v)):
                wave_start = lo
            if wave_start is not None:
                surge_need = int(rules.get("surge_days", 3))
                surge_ratio = float(rules.get("surge_vol_ratio", 1.5))
                cnt = 0
                for k in range(wave_start, n_v):
                    if k >= 5:
                        base = float(np.mean(vols[k - 5:k]))
                        if base > 0 and vols[k] >= surge_ratio * base:
                            cnt += 1
                if cnt >= surge_need:
                    reasons = [f"自波内首次涨停已累计 {cnt} 次放量（≥{surge_ratio:g}×5日均量）",
                               "第三次放量=资金兑现信号，不贪最后一个铜板，按纪律离场"]
                    out.append({**common, "strategy": "三次放量",
                                "level": "确认" if mode == "confirm" else "预警",
                                "reasons": reasons})

    return out


def _shrink_watch(q: dict, hist: pd.DataFrame) -> str | None:
    """当日用实时量比，随后两个交易日用已收盘日线还原缩量信号。"""
    closes = pd.to_numeric(hist["close"].tail(61), errors="coerce")
    if len(closes) < 59 or not (closes > 0).all():
        return None
    adjusted = closes * (q["pre_close"] / closes.iloc[-1])
    pos = pd.Series([*adjusted.tail(59), q["price"]]).rank(pct=True).iloc[-1]
    if pos < 0.8:
        return None
    vr = _f(q.get("volume_ratio"))
    if vr is not None and 0 < vr < 1:
        return f"近60日价格分位 {pos:.1%}，涨幅 {q['change_pct']:+.2f}%，量比 {vr:.2f}，观察延续性"
    if "volume" not in hist:
        return None
    dates = ds._trading_dates_back(3)
    for ago in (1, 2):
        day = str(hist["date"].iloc[-ago])[:10]
        if len(dates) < ago + 1 or day.replace("-", "") != dates[-ago-1]:
            break
        window = adjusted.iloc[:len(adjusted) - ago + 1].tail(60)
        if len(window) < 60 or not window.iloc[-2] < window.iloc[-1] <= q["price"]:
            continue
        vols = pd.to_numeric(hist["volume"].iloc[:len(hist) - ago + 1].tail(6), errors="coerce")
        if (vols > 0).all() and vols.iloc[-1] < vols.iloc[:-1].mean() and window.rank(pct=True).iloc[-1] >= 0.8:
            return f"{day} 高位缩量上涨，跟踪第 {ago} 个交易日，当前60日价格分位 {pos:.1%}"
    return None


def _exit_alerts(code: str, name: str, q: dict, hist: pd.DataFrame | None, mode: str,
                 slope_limit: float) -> list[dict]:
    """涨停离场纪律优先，单纯高位缩量上涨只观察。"""
    stamp = q.get("quote_time", "")
    if len(stamp) != 14 or not "093000" <= stamp[8:] <= "150000" or q["price"] <= q["pre_close"]:
        return []
    price, vr = q["price"], _f(q.get("volume_ratio"))
    common = {"code": code, "name": name, "price": price, "change_pct": q["change_pct"],
              "volume_ratio": vr, "quote_time": stamp, "date": f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}",
              "time": f"{stamp[8:10]}:{stamp[10:12]}", "level": "确认" if mode == "confirm" else "预警",
              "exit_alert": True}
    alerts = []
    limit_price = ds.limit_price(code, q["pre_close"])
    sealed = price == q.get("high") == limit_price
    if sealed and hist is not None and len(hist) >= 25:
        closes = pd.to_numeric(hist["close"].tail(25), errors="coerce")
        dates = [str(d)[:10].replace("-", "") for d in hist["date"].tail(25)]
        if dates + [stamp[:8]] == ds._trading_dates_back(26) and (closes > 0).all():
            ma20, base = closes.iloc[-20:].mean(), closes.iloc[:20].mean()
            slope = (ma20 - base) / base
            if closes.iloc[-1] < ma20 and slope < 0 and slope <= slope_limit:
                alerts.append({**common, "strategy": "下跌趋势涨停", "reasons": [
                    f"要跑：前一交易日收盘 {closes.iloc[-1]:.2f} 低于 MA20 {ma20:.2f}，"
                    f"MA20 五日斜率 {slope:.2%}，当前封涨停 {price:.2f} 元"]})
    if stamp[8:] >= "143000" and sealed:
        try:
            pool = ds.limit_up_pool_detail(stamp[:8], ttl=30)
            row = next((r for r in pool if r["code"] == code and r.get("limit_price") == price), {})
            first = row.get("first_seal", "")
            if len(first) == 6 and "143000" <= first <= stamp[8:]:
                at = datetime.strptime(first, "%H%M%S").strftime("%H:%M:%S")
                alerts.append({**common, "strategy": "尾盘拉涨停", "reasons": [
                    f"要跑：{at} 首次封板，当前仍封在涨停价 {price:.2f} 元"]})
        except (ValueError, RuntimeError):
            pass  # 缺少可靠首封时间，不能把早盘封板当尾盘拉板。
    if not alerts and hist is not None and (reason := _shrink_watch(q, hist)):
        alerts.append({**common, "strategy": "高位缩量上涨", "level": "观察",
                       "exit_alert": False, "reasons": [reason]})
    return alerts


_SEAL_WEAK_ABS = 20_000_000   # 封单绝对值低于 2000 万 → 薄弱
_SEAL_WEAK_RATIO = 0.5        # 封单/流通市值 低于 0.5% → 薄弱


def _seal_weak_alert(code: str, name: str, q: dict, today: str) -> dict | None:
    """持仓票涨停封住但封单薄弱 → 风险提示（用户诉求 2026-12-16）。

    「封板资金不足→封不住」盘中口径无法用历史数据回测（涨停池是收盘快照，
    存在幸存者偏差：封不住的票不在池里；bt_sealmoney 1359 事件显示收盘弱封单
    组多为大盘股、次日并不差——市值效应主导）。本提醒因此定位为**盘中风险
    提示工具**而非卖出信号：实时封单比 <0.5% 或封单 <2000 万时提示关注，
    与涨停保护（封板日不执行离场纪律）互补。数据复用当日池缓存(ttl=180)。
    """
    pre, cur = _f(q.get("pre_close")), _f(q.get("price"))
    if not pre or not cur:
        return None
    try:
        lim = ds.limit_price(code, pre)
    except Exception:  # noqa: BLE001
        return None
    if not lim or cur < lim * 0.999:
        return None  # 未封住（炸开中）由下跌/破位通道处理
    try:
        pool = ds.limit_up_pool_detail(today.replace("-", ""), ttl=180) or []
        row = next((r for r in pool if r.get("code") == code), None)
    except Exception:  # noqa: BLE001
        return None
    if not row:
        return None  # 实时池未收录（接口延迟/非涨停）不提醒
    seal = float(row.get("seal_fund") or 0)
    fmv = float(row.get("float_mv") or 0)
    if seal <= 0:
        return None
    ratio = seal / fmv * 100 if fmv > 0 else None
    weak_abs = seal < _SEAL_WEAK_ABS
    weak_ratio = ratio is not None and ratio < _SEAL_WEAK_RATIO
    if not (weak_abs or weak_ratio):
        return None
    ratio_s = f"{ratio:.2f}%" if ratio is not None else "--"
    detail = f"封单{seal / 1e8:.2f}亿({ratio_s}流通市值)"
    return {
        "code": code, "name": name, "strategy": "封单薄弱",
        "level": "预警",
        "reasons": [f"涨停封住但{detail}",
                    f"封单不足{'（<2000万）' if weak_abs else ''}"
                    f"{'（<流通市值0.5%）' if weak_ratio else ''}，"
                    "资金承接薄，炸板概率高",
                    "盘中风险提示：关注封单变化与是否反复炸板；非卖出纪律，"
                    "封板日离场仍以破位确认口径为准"],
    }


def _price_alerts(code: str, name: str, q: dict, rules: SellConfig, cost: float | None) -> list[dict]:
    """仅使用已校验的盘中报价。两种风险分别取当前最高档，跳档时不补发低档。"""
    stamp = q["quote_time"]
    cur, pre = q["price"], q["pre_close"]
    warn, escalate = rules.price_warn_pct, rules.price_escalate_pct
    alerts = []

    def add(strategy, stage, reason):
        alerts.append({
            "code": code, "name": name, "price": cur, "change_pct": q["change_pct"],
            "volume_ratio": _f(q.get("volume_ratio")), "quote_time": stamp,
            "date": f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}", "time": f"{stamp[8:10]}:{stamp[10:12]}",
            "level": "预警", "strategy": strategy, "price_stage": stage,
            "reasons": [reason, "盘中风险升级" if stage > 1 else "盘中首次预警"],
        })

    thick = rules.tier_enabled and cost and cost > 0 and cur >= cost * (1 + rules.tier_profit_pct)
    rapid = 100 * (rules.tier_rapid_pct if thick else rules.rapid_drop_pct)
    drop = -q["change_pct"]
    if rules.rapid_drop_enabled and drop >= rapid:
        add("急跌破位", 3, f"昨收 {pre:.2f}，现价 {cur:.2f}，盘中急跌 {drop:.2f}%，达到 {rapid:g}% 阈值")
    elif rules.price_alert_enabled and drop >= warn:
        add("日内下跌", 2 if drop >= escalate else 1, f"昨收 {pre:.2f}，现价 {cur:.2f}，下跌 {drop:.2f}%")
    high = _f(q.get("high"))
    # 触板判定（2026-12-16）：日内高点触及涨停价的强势票，冲板→炸板震荡→再回封
    # 是主升浪常态（贝岭 12-04 二板、洗盘反包买点均属此类），普通「冲高回落」预警
    # 会在回封前把用户吓出局（用户明确：不希望错过贝岭式涨停）。
    limit_px = None
    try:
        limit_px = ds.limit_price(code, pre)
    except Exception:  # noqa: BLE001
        limit_px = None
    touched_limit = bool(limit_px and high and high >= limit_px * 0.999)
    if (rules.price_alert_enabled and high and cur <= high < float("inf")
            and round((high / pre - 1) * 100, 2) >= warn):
        pullback = round((1 - cur / high) * 100, 2)
        if pullback >= warn:
            if touched_limit and cur >= pre:
                # 触板后回落但仍红盘：降为观察级（走【持仓观察】通道，不占卖出推送），
                # 翻绿或急跌再由其余通道升级。
                alerts.append({
                    "code": code, "name": name, "price": cur, "change_pct": q["change_pct"],
                    "volume_ratio": _f(q.get("volume_ratio")), "quote_time": stamp,
                    "date": f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}", "time": f"{stamp[8:10]}:{stamp[10:12]}",
                    "level": "观察", "strategy": "触板回落观察",
                    "reasons": [
                        f"盘中触及涨停价 {limit_px:.2f} 后回落 {pullback:.2f}%，较昨收 {q['change_pct']:+.2f}%（仍红盘）",
                        "冲板震荡常见形态，观察能否回封；翻绿或急跌再升级",
                    ],
                })
            else:
                add("冲高回落", 2 if pullback >= escalate else 1,
                    f"日内高点 {high:.2f}" + ("（触涨停板）" if touched_limit else "")
                    + f"，现价 {cur:.2f}，回落 {pullback:.2f}%，较昨收 {q['change_pct']:+.2f}%")
    # 急拉不板（2026-12-16，12句忠告 R10 强成立）：日内急拉≥4%且未触涨停、已自高点
    # 回落 1.5%~warn%、仍红盘 → 预警。回测：急拉不板当日回落率 74.6%（封板对照 20.3%），
    # 自高点 T+1 胜率仅 32%。回落 ≥warn% 后由「冲高回落」接管，此处只做提前量；
    # 时窗 09:45~14:00（午后急拉已属尾盘行为，另由尾盘通道处理）。
    hhmm = stamp[8:12] if len(stamp) >= 12 else ""
    spike_pct = round((high / pre - 1) * 100, 2) if (pre and high) else 0.0
    pull_now = round((1 - cur / high) * 100, 2) if (high and cur) else 0.0
    if (rules.price_alert_enabled and pre and high and cur
            and "0945" <= hhmm <= "1400" and spike_pct >= 4.0 and not touched_limit
            and 1.5 <= pull_now < warn and cur >= pre):
        add("急拉不板", 1,
            f"日内急拉 {spike_pct:.1f}%（高点 {high:.2f}）未触涨停，已自高点回落 {pull_now:.1f}%，"
            f"较昨收 {q['change_pct']:+.2f}%；急拉不板当日回落率 74.6%（5年回测），注意减仓")
    return alerts


def _spike_alerts(code: str, name: str, q: dict[str, Any], rules: dict[str, Any],
                  cost: float | None, today: str) -> list[dict[str, Any]]:
    """主动止盈（盘中冲高兑现）：涨上去时主动提示兑现，与破位卖出通道并行。

    回测依据（洗盘反包强承接 151 笔）：只持到次日收盘卖 +7.41%/胜率91.4%，
    继续持有段 −2.64%/胜率15.2%——利润集中在冲高段，故涨上去也要主动兑现，
    不能只靠"跌破才卖"的破位通道。

    口径照搬 ETF etfwatch 已验证逻辑：锚昨收、盘中高点记峰值、按交易日重置。
    两条通道互斥（避免同一轮刷两条）：
    - 冲高回落·兑现：峰值较昨收≥spike_trail_min% 且自峰值回落≥spike_trail_dd%
    - 冲高兑现区：现价较昨收≥spike_zone_pct%（急拉后回落概率大）
    """
    if not rules.get("spike_enabled", False):
        return []
    pre = _f(q.get("pre_close"))
    live = _f(q.get("price"))
    high = _f(q.get("high"))
    if not (pre and pre > 0 and live and live > 0):
        return []
    peak_now = max(live, high) if high and high > 0 else live
    stamp = str(q.get("quote_time") or "")
    day_key = stamp[:8] if len(stamp) >= 8 else today
    with state._lock:
        prev = state.spike_peak.get(code)
        if not prev or prev[0] != day_key:
            state.spike_peak[code] = (day_key, peak_now)
        elif peak_now > prev[1]:
            state.spike_peak[code] = (day_key, peak_now)
        else:
            peak_now = prev[1]  # 沿用当日已记录峰值

    peak_pct = (peak_now / pre - 1) * 100
    live_pct = (live / pre - 1) * 100
    dd = (peak_now - live) / peak_now * 100 if peak_now > 0 else 0.0

    # 触板回落保护（2026-12-16 涨停保护，同 _price_alerts）：日内触及涨停后炸板回落、
    # 但仍红盘，是主升浪常态（冲板→震荡→回封），不应被兑现通道当风险提示把用户吓出局。
    # 此时交给「触板回落观察」通道，spike 主动止盈让路；翻绿后 spike 正常触发。
    try:
        limit_px = ds.limit_price(code, pre)
    except Exception:  # noqa: BLE001
        limit_px = None
    if limit_px and high and high >= limit_px * 0.999 and live >= pre:
        return []
    pnl = f"，浮盈{(live - cost) / cost * 100:+.1f}%" if cost and cost > 0 else ""
    common = {
        "code": code, "name": name, "price": round(live, 2),
        "change_pct": round(float(q.get("change_pct") or 0), 2),
        "volume_ratio": _f(q.get("volume_ratio")), "quote_time": q.get("quote_time"),
        "date": f"{day_key[:4]}-{day_key[4:6]}-{day_key[6:8]}" if len(day_key) == 8 else today,
        "time": f"{stamp[8:10]}:{stamp[10:12]}" if len(stamp) >= 12 else None,
        "peak": round(peak_now, 2), "peak_pct": round(peak_pct, 2),
        "drawdown": round(dd, 2), "level": "预警",
    }
    trail_min = float(rules.get("spike_trail_min", 5.0))
    trail_dd = float(rules.get("spike_trail_dd", 2.0))
    zone_pct = float(rules.get("spike_zone_pct", 6.0))
    if (rules.get("spike_trail_enabled", False) and peak_pct >= trail_min and dd >= trail_dd):
        return [{**common, "strategy": "冲高回落·兑现",
                 "reasons": [
                     f"盘中高点 {peak_now:.2f}（较昨收 +{peak_pct:.1f}%）后回落 {dd:.1f}%",
                     f"现价 {live:.2f}（较昨收 {live_pct:+.1f}%）{pnl}",
                     "兑现窗口：回测继续持有为负期望(胜率15.2%)，可部分兑现，不贪最后一个铜板",
                 ]}]
    if rules.get("spike_zone_enabled", False) and live_pct >= zone_pct:
        return [{**common, "strategy": "冲高兑现区",
                 "reasons": [
                     f"现价 {live:.2f} 较昨收 +{live_pct:.1f}%（≥{zone_pct:g}%）{pnl}",
                     "急拉后回落概率大，兑现区口径：持仓者可部分兑现（非卖出纪律，自行决断）",
                 ]}]
    return []


def scan(mode: str = "intraday", *, preview: bool = False, price_only: bool = False) -> dict[str, Any]:
    """intraday 盘中预警，confirm 尾盘确认，limit 复核涨停日中点，close 仅刷新收盘形态。"""
    cfg = effective_config()
    rules = cfg.sell.model_dump()
    holdings = [_normalize(c) for c in cfg.holdings]
    holdings = [c for c in holdings if len(c) == 6 and c.isdigit()]
    result: dict[str, Any] = {
        "success": True, "mode": mode, "holdings": len(holdings),
        "new_count": 0, "signals": [], "enabled": cfg.sell.enabled,
        "run_mode": cfg.run_mode,
    }
    if not cfg.sell.enabled or not holdings:
        result["message"] = "未开启卖出提醒或尚未标记持有股票"
        return result
    eff = ds.effective_trading_date()
    today = eff["date"]
    if mode == "close" and (eff["market_status"] != "after_hours" or today != eff["session_date"]):
        return result
    if mode == "limit" and (eff["market_status"] != "trading" or today != eff["session_date"]):
        return result
    before_limit = mode == "intraday" and eff["market_status"] == "trading" and ds.market_status()["time"][:5] < "14:45"
    quotes = ds.fresh_quote_map(holdings, today)
    checked: set[str] = set()
    structures: dict[str, str] = {}
    names = {} if price_only else ds.stock_code_names()
    # 强市放宽卖出（默认关）：只有开启时才取大盘环境，避免每轮多打一次指数请求
    bull = False
    bull_label = None
    if mode == "confirm" and cfg.sell.bull_relax_enabled:
        try:
            reg = ds.market_regime(ma_period=cfg.market_regime.ma_period,
                                   slope_lookback=cfg.market_regime.slope_lookback,
                                   index_code=cfg.market_regime.index_code)
            bull = bool(reg.get("bull")) and not reg.get("degraded")
            bull_label = reg.get("label")
        except Exception:  # noqa: BLE001
            bull = False
    result["bull_relax"] = bull
    result["market_label"] = bull_label
    # 去重键按数据交易日：休市多次扫描仍指向同一交易日，不会重复刷屏
    found: list[dict[str, Any]] = []
    cooldown_on = not preview and bool(cfg.sell.cooldown_enabled)
    reset_pct = float(cfg.sell.cooldown_reset_pct)
    for code in holdings:
        q = quotes.get(code)
        if not q or not q.get("price"):
            continue
        # 每日检查冷却重置：只要现价较上次确认价上涨超 reset_pct（含盘中上涨日，
        # 即使当天没有确认信号），说明股价已反弹开启新一波，清除旧冷却。
        if cooldown_on and mode == "confirm" and code in state.confirm_peak:
            _p, base_price = state.confirm_peak[code]
            if float(q.get("price") or 0) > base_price * (1 + reset_pct):
                state.confirm_peak.pop(code, None)
        try:
            cost = cfg.holding_costs.get(code)
            name = names.get(code) or q.get("name") or code
            if mode == "intraday" and eff["market_status"] == "trading":
                found.extend(_price_alerts(code, name, q, cfg.sell, cost))
                # 主动止盈（盘中冲高兑现）：与破位通道并行，涨上去也提示兑现。
                # 只依赖报价+昨收，不依赖历史 K 线，故放在历史检查之前。
                found.extend(_spike_alerts(code, name, q, rules, cost,
                                           ds.effective_trading_date()["date"].replace("-", "")))
                if seal_alert := _seal_weak_alert(code, name, q, today):
                    found.append(seal_alert)
            if price_only:
                continue
            hist = _completed_history(code)
            if mode in ("intraday", "confirm") and today == eff.get("session_date", today):
                found.extend(_exit_alerts(code, name, q, hist, mode, cfg.sell.ma20_slope))
            if hist is None or len(hist) < 25:
                continue
            if mode in ("intraday", "confirm"):
                found.extend(_evaluate(code, name, q, rules, mode, cost=cost, bull=bull, history=hist))
            if mode == "limit" or before_limit:
                if alert := _limit_close_break(code, name, q, hist, mode):
                    found.append(alert)
            checked.add(code)
            if note := _holding_structure(code, hist, q, cfg.strategy_rules):
                structures[code] = note
        except Exception:  # noqa: BLE001
            continue


    with state._lock:
        if state.sent_date != today:
            state.sent_keys.clear()
            state.checked_codes.clear()
            state.structures.clear()
            state.quoted_codes.clear()
            state.spike_peak.clear()  # 主动止盈峰值按日重置，不跨日沿用
            state.last_price_check = None
            state.sent_date = today
        if mode == "intraday" and eff["market_status"] == "trading" and not preview:
            state.last_price_check = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
            state.quoted_codes = set(quotes)
        fresh = []
        risk_codes = {s["code"] for s in found if s["level"] != "观察"}
        for sig in found:
            keys = [f"{today}:{mode}:{sig['code']}:{sig['strategy']}"]
            if sig["level"] == "观察":
                if sig["code"] in risk_codes:
                    continue
                keys = [f"{today}:watch:{sig['code']}:{sig['strategy']}"]
            if stage := sig.get("price_stage"):
                channel = "回落" if sig["strategy"] == "冲高回落" else "跌幅"
                keys = [f"{today}:{mode}:{sig['code']}:{channel}:{n}" for n in range(1, stage + 1)]
            if keys[-1] in state.sent_keys:
                continue
            # 冷却期：尾盘确认信号若本票已确认过、且现价未收复下跌前峰值（即同一波下跌），
            # 只保留盘中预警、不再重复发尾盘确认（避免连续多日 2 站内+2 邮件轰炸）。
            # 股价较确认价上涨超 reset_pct 视为创新高/新一波，清除冷却允许再次确认。
            if mode == "confirm" and cooldown_on and sig.get("level") == "确认" and not sig.get("exit_alert"):
                code = sig["code"]
                prev = state.confirm_peak.get(code)
                price = float(sig.get("price") or 0)
                if prev is not None:
                    # 现价已在上方的每日检查里重置过；走到这里说明未创新高、同一波下跌 → 冷却跳过。
                    # 例：会稽山9/29确认37.66，10/8-10/9反弹至40.28(>38.79)已清除冷却，
                    # 故10/12(36.25)属新一波、放行；而10/13/10/14连续下跌不再重复发。
                    continue
                state.confirm_peak[code] = (float(sig.get("peak") or price), price)
            if not preview:
                state.sent_keys.update(keys)
            if note := structures.get(sig["code"]):
                sig["reasons"].append(note)
            fresh.append(sig)
        # 手动扫描只更新展示，不占用自动推送的去重或冷却。正式触发时覆盖同一条预览。
        def row_key(row):
            return row["date"], row["code"], row["strategy"], row["level"]
        fresh_keys = {row_key(row) for row in fresh}
        state.signals = (fresh + [row for row in state.signals if row_key(row) not in fresh_keys])[:100]
        if not price_only:
            state.last_scan = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
            state.last_mode = mode
            state.checked_codes = checked
            state.structures = structures
        result["new_count"] = len(fresh)
        result["signals"] = fresh
        result["degraded"] = ds.cache.is_degraded("stock_spot")
    return result


def _normalize(value: str) -> str:
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    return digits[-6:] if len(digits) >= 6 else digits.zfill(6) if digits else ""


def latest() -> list[dict[str, Any]]:
    with state._lock:
        return list(state.signals)


def purge_holding(code: str) -> None:
    """取消持仓后清理该票的卖出提醒瞬态（2026-12-20 修复）。

    不清理的话：state.signals 里的旧信号会继续在 /api/sell/latest 展示，
    sent_keys/confirm_peak 等残值也会影响后续行为。调用方（main.holdings_remove）
    已把该票从配置持仓中移除；本函数只做内存清理，不写配置。
    """
    code = _normalize(code)
    if not code:
        return
    with state._lock:
        state.signals = [s for s in state.signals
                         if _normalize(s.get("code") or "") != code]
        state.sent_keys = {k for k in state.sent_keys if f":{code}:" not in k}
        state.checked_codes.discard(code)
        state.quoted_codes.discard(code)
        state.structures.pop(code, None)
        state.confirm_peak.pop(code, None)
        state.spike_peak.pop(code, None)


def status() -> dict[str, Any]:
    cfg = effective_config()
    with state._lock:
        snapshot = state.snapshot()
        snapshot["scan_date"] = state.sent_date
        holdings = set(map(_normalize, cfg.holdings))
        checked = state.checked_codes & holdings
        if state.last_price_check:
            checked &= state.quoted_codes
        snapshot["checked_count"] = len(checked)
        snapshot["structures"] = {c: note for c, note in state.structures.items() if c in holdings}
        snapshot["last_price_check"] = state.last_price_check
        snapshot["missing_quotes"] = sorted(holdings - state.quoted_codes)
    return {**snapshot, "enabled": cfg.sell.enabled, "holdings": list(cfg.holdings),
            "rules": cfg.sell.model_dump(), "run_mode": cfg.run_mode,
            "times": [f"盘中每{cfg.sell.intraday_interval_minutes}分钟", cfg.sell.confirm_time, "14:45"]}


def position_plan(code: str, cost: float) -> dict[str, Any]:
    """持仓操作纪律卡：关键价位 + 四条纪律（按数据自动计算，任意持仓通用）。

    价位体系：
    - 有封板时以最近涨停日高低价中点作为生命线及止损价
    - 无封板时以近8日洗盘日最低或20日最低为生命线和硬止损，MA10为软止损
    - 第一压力 = 20日最高
    验证期：最近涨停在5个交易日内时，给出验证期到期日（5日窗口纪律）。
    """
    hist = ds.stock_history(code, days=140)
    if hist is None or len(hist) < 25:
        return {"success": False, "error": f"{code} 历史数据不足"}
    c = hist["close"].astype(float)
    h = hist["high"].astype(float)
    l = hist["low"].astype(float)
    p = hist["pct_change"].astype(float)
    dt = [str(x)[:10] for x in hist["date"]]
    n = len(dt)
    last = n - 1
    seals = _recent_seals(code, hist)
    ma10 = round(float(c.rolling(10).mean().iloc[-1]), 2)
    ma20 = round(float(c.rolling(20).mean().iloc[-1]), 2)
    high20 = round(float(h.tail(20).max()), 2)
    low20 = round(float(l.tail(20).min()), 2)
    # 洗盘日（近8日 ≤-7%，取最近）
    wash = None
    for k in range(last, max(last - 8, -1), -1):
        if float(p.iloc[k]) <= -7.0:
            wash = k
            break
    # 最近涨停日（20日内）
    lu = seals[-1] if seals else None
    midpoint = ds.limit_midpoint(hist.iloc[lu]) if lu is not None else None
    life_line = midpoint if midpoint is not None else round(float(l.iloc[wash]), 2) if wash is not None else low20
    confirm_close = round(float(c.iloc[lu]), 2) if lu is not None else None
    days_since_lu = (last - lu) if lu is not None else None
    if lu is not None and last - lu <= 4:
        expiry = dt[lu + 5] if lu + 5 <= n - 1 else "未来5个交易日"
    else:
        expiry = None
    recent_lu = [dt[j][5:] for j in seals]
    pnl_pct = round((float(c.iloc[last]) / cost - 1) * 100, 2) if cost else None
    soft_stop = midpoint if midpoint is not None else ma10
    # 成本未登记时不得除零（线上 2026-12-01 实测 ZeroDivisionError 挂整页）
    soft_pct = f"（约 {(soft_stop / cost - 1) * 100:+.1f}%）" if cost else "（未登记成本，盈亏比例未知）"
    rules = [
        (f"14:45 复核跌破 {soft_stop}（最近涨停日高低价中点）→ 减仓/离场提醒{soft_pct}"
         if midpoint is not None else f"收盘跌破 {soft_stop}（MA10）→ 当日减仓/离场{soft_pct}"),
        "盘中急跌≥8% 或 尾盘破MA10跌5% → 卖出通道自动预警，按纪律执行",
        (f"5个交易日验证期（至 {expiry}）：未突破 {high20}（20日高）→ 兑现/离场"
         if expiry else "5个交易日验证期内未突破 20日高 → 兑现/离场"),
        f"第一压力 {high20}；若触发「鬼手减仓」预警高度重视（敌对月正确率73%+）",
    ]
    return {"success": True, "code": code, "cost": cost,
            "last_close": round(float(c.iloc[last]), 2), "pnl_pct": pnl_pct,
            "last_date": dt[last],
            "levels": {"life_line": life_line, "soft_stop": soft_stop,
                        "hard_stop": life_line, "ma10": ma10, "ma20": ma20,
                        "resist": high20, "support": midpoint if midpoint is not None else low20,
                        "confirm_close": confirm_close,
                        "days_since_lu": days_since_lu,
                        "recent_lu_20d": recent_lu},
            "expiry": expiry, "rules": rules}

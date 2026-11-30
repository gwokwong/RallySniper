"""竞价承接扫描（9:26 集合竞价后、开盘前）：标的池个股 + 持仓 + ETF 池的量价分层。

量化依据（2026-11-30 三方向实证，见 reports/bt5y_relay_20261130.html）：
- 571.9 万个交易日样本：主板「平开/微幅（gap -1~1%）+ 量能 3~5 倍」时，
  T 日竞价买入 → T+1 开盘卖出 +3.2~3.3%，胜率 74~77%（全部 77 个格子最高）。
- gap≥7%（大幅高开）+ 放量：当日 open→close 为 -2.4~-4.6%（竞价/开盘就该走）。
- 低开 ≤-5% + 放量：open→close +1.6~4.1%，恐慌承接不是卖点。
- 昨日涨停股（接力候选）的次日竞价另有专门口径：
  gap≥7% = 秒板区（炸板率仅 26~34%，但基本买不到）；gap 2~7% = 鸡肋区
  （一进二打板 -1.7%、二进三打板 -3.0~-3.5%，是「能买到但期望为负」的区间）。
- 用途定位：**持仓者当日处置指引 + 接力候选竞价分层**，非无条件竞价买入信号。

数据：腾讯行情快照（个股，9:26 量比字段已含竞价成交）+ 东财 ETF 快照 + 日线缓存（昨日量额）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from . import datasource as ds, notifications, notifier, scanstore
from .config import load_config

_last: dict[str, Any] | None = None

_TH = {"main": 9.8, "cyb": 19.8, "kcb": 19.8, "bj": 29.8}


def _board(code: str) -> str:
    c = str(code).zfill(6)
    if c.startswith(("300", "301")):
        return "cyb"
    if c.startswith(("688", "689")):
        return "kcb"
    if c.startswith(("8", "4", "9")):
        return "bj"
    return "main"


def _layer(gap: float, vr: float | None) -> tuple[str, str]:
    """量价分层：返回 (标签, 处置提示)。口径=全市场 571.9 万样本竞价矩阵。"""
    vr_s = f"量比{vr:.1f}" if vr is not None else "量比--"
    heavy = vr is not None and vr >= 2
    light = vr is not None and vr < 1
    if gap >= 7:
        return ("极端高开·兑现", f"{vr_s}——gap≥7 当日 open→close 均值 -2.4~-4.6%，竞价/开盘 5 分钟内处理")
    if gap >= 5:
        return ("大幅高开·兑现区", f"{vr_s}——高开放量时当日 -1.0~-1.4%，减仓优先于持有")
    if gap >= 3:
        if heavy:
            return ("高开·放量兑现", f"{vr_s}——3~5% 放量当日约 +0.1~0.8%，冲高减、不追")
        return ("高开·量未确认", f"{vr_s}——观察开盘后能否站稳均价线")
    if gap >= 1:
        if heavy:
            return ("高开·放量承接", f"{vr_s}——1~3% 放量隔夜 +1.7~2.2%，持有为主")
        if light:
            return ("缩量高开·警惕", f"{vr_s}——缩量高开隔夜 -0.8%，弱转强失败概率高")
        return ("温和高开", f"{vr_s}——量价中性，看开盘承接")
    if gap > -1:
        if heavy:
            return ("平开·放量承接★", f"{vr_s}——最强组合：隔夜 +2.2~3.3%、胜率 73~77%")
        if light:
            return ("平开·缩量", f"{vr_s}——缩量隔夜 -0.1~-0.4%，随波逐流")
        return ("平开·量中性", f"{vr_s}——等量能确认")
    if gap > -3:
        if heavy:
            return ("低开放量·承接", f"{vr_s}——低开 1~3% 放量隔夜 +0.8~1.9%，恐慌盘承接")
        return ("小幅低开", f"{vr_s}——弱势观察")
    if heavy:
        return ("深度低开·放量承接", f"{vr_s}——≤-5% 放量当日 open→close +1.6~4.1%，不追杀")
    return ("深度低开·缩量", f"{vr_s}——缩量阴跌，规避")


def _relay_zone(gap: float, streak: int) -> tuple[str, str] | None:
    """昨日涨停（接力候选）的次日竞价分区——口径来自打板回测，不是通用分层。"""
    if streak <= 0:
        return None
    if streak >= 2:
        table = "二进三" if streak == 2 else f"{streak}进{streak + 1}"
    else:
        table = "一进二"
    if gap >= 7:
        return (f"{table}·秒板区",
                f"炸板率 {26 if streak >= 2 else 34}%，打板期望 "
                f"{'+0.8' if streak >= 2 else '+0.2'}%；但基本买不到，只在炸板回封时考虑")
    if gap >= 5:
        return (f"{table}·强承接区",
                f"炸板率 42~43%，打板期望 -1.8~-3.0%（{'缩量板可放宽' if streak >= 2 else '不建议打'}）")
    if gap >= 2:
        return (f"{table}·鸡肋区",
                f"炸板率 44~52%，打板期望 -1.7~-3.5%——能买到但期望为负，本报告最该回避的区间")
    if gap >= 0:
        return (f"{table}·弱势平开", "晋级率仅 8~18%，不接力")
    return (f"{table}·低开", "晋级率 4~10%，低开即隔夜资金不认可，直接剔除")


def _prev_state(codes: list[str], today: str) -> dict[str, dict[str, Any]]:
    """昨日状态：成交量/成交额/是否涨停/连板高度（用日线缓存，取 today 之前最后一根）。"""
    out: dict[str, dict[str, Any]] = {}
    if not codes:
        return out
    try:
        from . import replay as rp
        bars = rp._load_bars()
    except Exception:  # noqa: BLE001
        return out
    for c in codes:
        df = bars.get(c)
        if df is None or len(df) < 5:
            continue
        try:
            d = df["date"].astype(str).str.slice(0, 10)
            sub = df[d < today]
            if len(sub) == 0:
                continue
            i = len(sub) - 1
            close = float(sub["close"].iloc[i])
            vol = float(sub["volume"].iloc[i])
            pct = float(sub["pct_change"].iloc[i])
            high = float(sub["high"].iloc[i])
            th = _TH[_board(c)]
            sealed = bool(th - 0.3 <= pct <= th + 1.5 and close >= high * 0.995 and high > 0)
            streak = 0
            j = i
            while j >= 0:
                cj = float(sub["close"].iloc[j])
                hj = float(sub["high"].iloc[j])
                pj = float(sub["pct_change"].iloc[j])
                if th - 0.3 <= pj <= th + 1.5 and cj >= hj * 0.995 and hj > 0:
                    streak += 1
                    j -= 1
                else:
                    break
            out[c] = {"prev_close": close, "prev_vol": vol,
                      "prev_amt": close * vol, "sealed": sealed, "streak": streak,
                      "prev_date": str(sub["date"].iloc[i])[:10]}
        except Exception:  # noqa: BLE001
            continue
    return out


def auc_scan(push: bool = True) -> dict[str, Any]:
    """竞价承接扫描（9:26）：持仓个股 + 标的池 + ETF 池，三层量价分层 + 接力竞价分区。"""
    cfg = load_config()
    eff = ds.effective_trading_date()
    today_raw = str(eff["date"])
    today = today_raw if "-" in today_raw else f"{today_raw[:4]}-{today_raw[4:6]}-{today_raw[6:8]}"
    codes: dict[str, str] = {}
    for c in list(dict.fromkeys([*cfg.watchlist, *cfg.holdings])):
        codes[c.zfill(6)] = "持仓" if c in cfg.holdings else "标的池"
    stocks: list[dict[str, Any]] = []
    # 竞价额占比只在盘中有效：盘前/休市时快照里的成交额是「上一交易日全天额」，
    # 直接相除会得到 100%+ 的荒谬值（2026-11-30 冒烟测试踩到）。
    try:
        intraday = ds.market_status()["status"] in ("trading", "lunch")
    except Exception:  # noqa: BLE001
        intraday = False
    if codes:
        try:
            quotes = ds.spot_quote_map(list(codes.keys()))
        except Exception:  # noqa: BLE001
            quotes = {}
        prev = _prev_state(list(codes.keys()), today)
        for c, tag in codes.items():
            q = quotes.get(c)
            if not q or not q.get("pre_close") or not q.get("price"):
                continue
            gap = (float(q["price"]) / float(q["pre_close"]) - 1) * 100
            vr = q.get("volume_ratio")
            vr_f = float(vr) if isinstance(vr, (int, float)) else None
            lab, note = _layer(gap, vr_f)
            p = prev.get(c) or {}
            # 竞价金额占昨日成交额（腾讯成交额单位=元，昨日成交额≈昨收×昨日量）
            auc_amt = q.get("amount")
            auc_pct = None
            if intraday and isinstance(auc_amt, (int, float)) and p.get("prev_amt"):
                auc_pct = float(auc_amt) / float(p["prev_amt"]) * 100
                if not (0 < auc_pct <= 100):  # 超过 100% 必是行情时间不对，宁缺勿错
                    auc_pct = None
            streak = int(p.get("streak") or 0)
            rz = _relay_zone(gap, streak)
            item = {"code": c, "name": q.get("name", c), "tag": tag,
                    "price": float(q["price"]), "gap": round(gap, 2),
                    "vr": vr_f, "auc_pct": round(auc_pct, 2) if auc_pct is not None else None,
                    "layer": lab, "note": note,
                    "prev_streak": streak,
                    "relay_zone": rz[0] if rz else None,
                    "relay_note": rz[1] if rz else None,
                    "auc_amt_wan": round(float(auc_amt) / 1e4, 0) if isinstance(auc_amt, (int, float)) else None}
            stocks.append(item)
    etfs: list[dict[str, Any]] = []
    try:
        # 按码取数（腾讯优先）：东财 etf_spot 一旦限流，竞价 ETF 分区会整段空白
        from . import etfwatch as _etfw
        spot = _etfw.spot_map()
    except Exception:  # noqa: BLE001
        spot = {}
    for it in cfg.etf.pool:
        q = spot.get(it.code.zfill(6))
        if not q or not q.get("price") or not q.get("pre_close"):
            continue
        gap = (float(q["price"]) / float(q["pre_close"]) - 1) * 100
        vr = q.get("vr")
        lab, note = _layer(gap, float(vr) if vr else None)
        t0 = "T+0" if it.code.zfill(6).startswith(("518", "511", "513")) else "T+1"
        etfs.append({"code": it.code.zfill(6), "name": it.name or q.get("name", it.code),
                     "price": float(q["price"]), "gap": round(gap, 2), "vr": vr,
                     "layer": lab, "note": note, "rule": t0})
    result = {"success": True, "date": today,
              "time": datetime.now().strftime("%H:%M:%S"), "stocks": stocks, "etfs": etfs}
    global _last
    _last = result
    if push:
        has_relay = any(s["relay_zone"] for s in stocks)
        title = (f"【竞价承接·{result['time'][:5]}】个股 {len(stocks)} / ETF {len(etfs)}"
                 + ("｜含昨日涨停接力" if has_relay else ""))
        body = "个股（持仓者当日处置口径）："
        for s in stocks:
            ap = f"｜竞价额占昨额{s['auc_pct']:.1f}%" if s.get("auc_pct") is not None else ""
            sfx = "｜" + s["relay_zone"] if s.get("relay_zone") else ""
            body += (f"\n- {'★' if s['tag'] == '持仓' else ''}{s['name']}({s['code']}) "
                     f"竞价{s['gap']:+.1f}%｜{s['layer']}{ap}{sfx}｜{s['note']}")
            if s.get("relay_note"):
                body += f"\n  ↳ {s['relay_note']}"
        if etfs:
            body += "\nETF（T+1 标的日内收益不可实现，本层为当日预期管理；T+0 品种可操作）："
            for s in etfs:
                body += f"\n- {s['name']}({s['code']}·{s['rule']}) 竞价{s['gap']:+.1f}%｜{s['layer']}｜{s['note']}"
        body += "\n\n口径=竞价承接矩阵（571.9 万交易日样本）+ 打板接力分区（见 reports/bt5y_relay_20261130.html）；状态指引非买卖指令。"
        try:
            notifications.add(title, body, [], kind="auction")
            if cfg.notification:
                notifier.broadcast(cfg.notification, title, body, [])
        except Exception as exc:  # noqa: BLE001
            print(f"[auctionwatch] 推送失败: {exc}")
    try:
        scanstore.save("auction", result)
    except Exception:  # noqa: BLE001
        pass
    return result


def latest() -> dict[str, Any]:
    if _last:
        return _last
    d = scanstore.load("auction") or {}
    return {"success": bool(d), **d}

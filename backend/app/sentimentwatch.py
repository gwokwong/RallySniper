"""情绪周期引擎（sentimentwatch）：每日收盘后计算情绪因子，输出六态周期标签与仓位系数。

因子与证据（2026-11-28 冠军入场集 320 笔已结算回测，STRATEGY_BOUNDARY.md 情绪面节）：
- 宽度 AD（涨/跌家数比）：≥2 → 67.4%/+4.91% vs <1 → 37.0%/-0.42%
- 量能环比（两市成交量 5 日口径的当日环比）：5~15% → 75.9%/+5.46% vs 平量 → 46.0%/+1.64%
- 高度（市场最高连板）：≥7 → 63.6%/+4.11% vs 3~4 → 39.1%/+0.37%（单调）
- 大面（跌停家数）：≤5 → 62.6% vs ≥5 → 49.6%
- 首板占比：>80%（首板潮）→ 68.0% vs 70~80% → 38.9%
- 加速度（涨停家数环比）：骤升>20 → 68.1%；缓降 0~20 → **31.7%（最差区）**；骤降 ≤-20 → 62.7%（出清日）

六态分类（优先级从高到低，全部映射到上述已验证分桶）：
  冰点期（×0.25）mom5≤-5          —— 超跌反转区（黄金坑关注，配合点火确认）
  退潮期（×0.25）点火溢价<0 或 炸板率>45
  分歧期（×0.5） AD<1 或 涨停缓降 或 跌停≥5 —— 回测最差区（31.7%~37%）
  高潮期（×1.0）涨停≥300 或 加速度>20 且 高度≥7
  启动期（×1.0）首板占比≥80
  发酵期（×1.0）点火≥3 ∧ AD≥2 ∧ 放量
  中性   （×1.0，沿用现有全仓/试错档）
系数为**建议展示层**：实际资金分配仍以已验证的点火档位（全仓/试错）为准，
情绪系数仅作为叠加提示——六态分桶未经前瞻验证前不变动真实仓位。
"""
from __future__ import annotations

from datetime import datetime
import threading
from typing import Any

import numpy as np
import pandas as pd

from . import datasource as ds, notifications, notifier, replay, scanstore
from .config import load_config

_last: dict[str, Any] | None = None
_rebuild_lock = threading.Lock()


def _today_factors(today: str) -> dict[str, Any]:
    """当日情绪因子（全部收盘口径，来自K线缓存，零盘中依赖）。"""
    bars = replay._load_bars()
    ld = nzt = first = prom = adv = dec = covered = 0
    nzt_prev = 0
    premiums = []
    vol_today = vol_prev = 0.0
    th_map = lambda c: 19.5 if c.startswith(("688", "689", "300", "301")) else 9.8
    for code, df in bars.items():
        if code.startswith(("4", "8", "92")) or len(df) < 5:
            continue
        p = df["pct_change"].to_numpy(dtype=float)
        c = df["close"].to_numpy(dtype=float)
        h = df["high"].to_numpy(dtype=float)
        l = df["low"].to_numpy(dtype=float)
        v = df["volume"].to_numpy(dtype=float)
        th = th_map(code)
        pc = np.empty(len(p)); pc[0] = np.nan; pc[1:] = c[:-1]
        sealed = (p >= th) & (c >= h * 0.995)
        ld_arr = (p <= -(th - 0.4)) & (c <= l * 1.003)
        dtl = [str(x)[:10] for x in df["date"]]
        # 定位今日与昨日在该股自身序列中的行（停牌缺口安全）
        i_today = next((k for k in range(len(dtl) - 1, -1, -1) if dtl[k] == today), None)
        if i_today is None or i_today < 1:
            continue
        covered += 1
        i_prev = i_today - 1
        v_today, v_yest = float(v[i_today]), float(v[i_prev])
        if v_today == v_today:
            vol_today += v_today
        if v_yest == v_yest:
            vol_prev += v_yest
        if sealed[i_today]:
            nzt += 1
            if not sealed[i_prev]:
                first += 1
        if sealed[i_prev]:
            nzt_prev += 1
            if np.isfinite(p[i_today]):
                premiums.append(p[i_today])
            if sealed[i_today]:
                prom += 1
        if ld_arr[i_today]:
            ld += 1
        if p[i_today] > 0:
            adv += 1
        elif p[i_today] < 0:
            dec += 1
    return {"covered": covered, "total": len(bars), "ld": ld, "nzt": nzt, "nzt_prev": nzt_prev, "first": first, "prom": prom,
            "adv": adv, "dec": dec, "vol_today": vol_today, "vol_prev": vol_prev,
            "premium": float(np.median(premiums)) if premiums else None}


def build_panel(today: str | None = None) -> dict[str, Any]:
    """构建情绪面板：因子读数 + 六态周期标签 + 仓位系数。"""
    cfg = load_config()
    reg = cfg.market_regime
    eff = ds.effective_trading_date()
    today_raw = str(today or eff["date"]).replace("-", "")
    today = today_raw if "-" in today_raw else f"{today_raw[:4]}-{today_raw[4:6]}-{today_raw[6:8]}"
    f = _today_factors(today)
    if not f["vol_today"]:
        return {"success": False, "date": today, "error": "当日收盘日线未就绪"}
    # 允许停牌等少量缺口，刷新中断时不能把少数日线当成全市场。
    if f["covered"] < f["total"] * 0.9:
        return {"success": False, "date": today, "error": f"收盘日线覆盖不足（{f['covered']}只），等待补齐"}
    mom5 = replay.market_momentum(5).get(today)
    sent = replay.market_sentiment().get(today) or {}
    max_streak = int(sent.get("max_streak") or 0)
    bomb_today = sent.get("bomb_rate")
    # 补算历史收盘时，用昨日封板股在目标日的收盘涨幅，不能混入今天的报价。
    prem = (f["premium"] if today_raw != eff["date"] else
            ds.ignition_premium(today_raw, ttl=600).get("median"))
    ad = f["adv"] / max(f["dec"], 1)
    vol_chg = (f["vol_today"] / f["vol_prev"] - 1) * 100 if f["vol_prev"] > 0 else None
    accel = f["nzt"] - f["nzt_prev"]
    prom_rate = f["prom"] / max(f["nzt_prev"], 1) * 100
    first_ratio = f["first"] / max(f["nzt"], 1) * 100

    factors = {
        "premium": round(prem, 2) if prem is not None else None,
        "n_zt": f["nzt"], "accel": accel, "max_streak": max_streak,
        "bomb_rate": bomb_today, "ld": f["ld"], "ad": round(ad, 2),
        "first_ratio": round(first_ratio, 1), "prom_rate": round(prom_rate, 1),
        "vol_chg": round(vol_chg, 1) if vol_chg is not None else None,
        "mom5": round(mom5, 2) if mom5 is not None else None,
    }
    # 六态分类（优先级从高到低；每条规则映射已验证回测分桶）
    reasons: list[str] = []
    coef = 1.0
    if mom5 is not None and mom5 <= float(reg.momentum_dead_low):
        state, coef = "冰点期", 0.25
        reasons.append(f"等权5日动量 {mom5:+.2f}% ≤ {reg.momentum_dead_low:g}%（超跌反转区，黄金坑关注）")
    elif (prem is not None and prem < 0) or (bomb_today is not None and bomb_today > 45):
        state, coef = "退潮期", 0.25
        if prem is not None and prem < 0:
            reasons.append(f"点火溢价 {prem:+.2f}%<0，情绪退潮")
        else:
            reasons.append(f"炸板率 {bomb_today}%>45%，情绪退潮")
    elif (ad < 1) or (-20 < accel < 0) or f["ld"] >= 5:
        state, coef = "分歧期", 0.5
        if ad < 1:
            reasons.append(f"涨跌比 {ad:.2f}<1（普跌结构，回测该层 37%/-0.42%）")
        if -20 < accel < 0:
            reasons.append(f"涨停缓降 {accel} 家（回测该层 31.7%，最差区）")
        if f["ld"] >= 5:
            reasons.append(f"跌停 {f['ld']} 家（大面，回测降档 13pp）")
    elif f["nzt"] >= 300 or (accel > 20 and max_streak >= 7):
        state, coef = "高潮期", 1.0
        reasons.append(f"涨停 {f['nzt']} 家 / 加速度 +{accel} / 高度 {max_streak}——情绪爆发（回测 68.1%）")
    elif first_ratio >= 80:
        state, coef = "启动期", 1.0
        reasons.append(f"首板占比 {first_ratio:.0f}%≥80%——首板潮启动期（回测 68.0%）")
    elif prem is not None and prem >= float(reg.ignition_threshold) and ad >= 2 and \
            (vol_chg is not None and vol_chg >= 5):
        state, coef = "发酵期", 1.0
        reasons.append(f"点火 {prem:+.2f}% ∧ 宽度 {ad:.2f} ∧ 放量 {vol_chg:+.0f}%——三因子共振（回测 67~76%）")
    else:
        state, coef = "中性", 1.0
        reasons.append("各因子处于中间态，沿用现有档位")
    panel = {"date": today, "covered": f["covered"], "state": state, "coef": coef, "reasons": reasons,
             "factors": factors, "time": datetime.now().isoformat(timespec="seconds")}
    global _last
    _last = panel
    return panel


def push() -> dict[str, Any]:
    """收盘后推送情绪面板（15:18，每日简报）。"""
    cfg = load_config()
    p = build_panel()
    if p.get("error"):
        return p
    title = f"【情绪面板】{p['date']} {p['state']}（建议系数 ×{p['coef']}）"
    body = "因子读数：" + "｜".join(
        f"{k}={v}" for k, v in p["factors"].items()) + "\n判定：\n- " + "\n- ".join(p["reasons"])
    body += "\n\n系数为建议展示层，真实仓位仍以点火档位（全仓/试错）为准；不构成投资建议。"
    # 冰点日确认（v2.0.34）：面板判冰点期 → 追加「冰点日确认·抄底候选」邮件
    if p["state"] == "冰点期":
        try:
            from . import bingdianwatch
            bingdianwatch.confirm_from_panel(p)
        except Exception as exc:  # noqa: BLE001
            print(f"[sentimentwatch] 冰点日确认邮件失败: {exc}")
    try:
        notifications.add(title, body, [], kind="sentiment")
        if cfg.notification:
            notifier.broadcast(cfg.notification, title, body, [])
    except Exception as exc:  # noqa: BLE001
        print(f"[sentimentwatch] 推送失败: {exc}")
    try:
        scanstore.save("sentiment", p)
    except Exception:  # noqa: BLE001
        pass
    return p


def latest() -> dict[str, Any]:
    target = datetime.strptime(replay.completed_date(), "%Y%m%d").date().isoformat()
    if _last and _last.get("date") == target:
        return _last
    with _rebuild_lock:
        saved = scanstore.load("sentiment") or {}
        panel = max((_last or {}, saved), key=lambda p: p.get("date", ""))
        if panel.get("date") == target and panel.get("covered"):
            return panel
        end = replay.cache_status()["end_date"]
        if not end or end < target or replay._refreshing:
            return {**(panel if panel.get("date") != target else {}),
                    "error": f"日线截至 {end or '暂无'}，等待 {target} 收盘数据"}
        result = build_panel(target)
        if result.get("factors"):
            scanstore.save("sentiment", result)
        return result


def status() -> dict[str, Any]:
    return {"last": latest()}

"""烂板接力：连板换手烂板次日秒板/封板接力（用户战法，回测验证版）。

形态（T-1 烂板日，日K口径）：
- T-2 收盘涨停
- T-1 开盘未涨停（开盘没有板）+ 盘中触板 + 收盘封板 + 放量（量≥1.5×5日均量）
- 局限：日K无法区分「上午封盘」，以收盘封板近似

接力纪律（回测 6-11 月实证，次日开盘买持有5日）：
- 二进三 + 次日封住：可控 +8.65% / 分歧大 +2.58% —— 核心盈利来源
- 二进三 + 次日未封：-3.89% / -8.36% —— 封不住必须走（纪律）
- 高度≥4 未封（-3~3.8%）：高位低开必死（规则6）验证 ✓

用户九条纪律：
1 只做连板核心 2 只做情绪反转节点 3 放量换手板才有合力 4 无量上板不碰
5 二进三选换手二板次日高开秒板进 6 高位三次放量后低开必死
7 缩量不打、下午板不打、一字上来的不打 8 等待 9 跟随主力顺势
"""
from __future__ import annotations

import math
import threading
from collections import Counter
from typing import Any

import numpy as np
import pandas as pd

from . import datasource as ds
from .config import load_config

_lock = threading.Lock()
_cand_cache: dict[str, Any] | None = None   # {date, candidates}


def _detect_candidates(date: str) -> list[dict[str, Any]]:
    """扫描 date 收盘后的烂板接力候选（基于日K缓存）。"""
    from . import replay as rp
    dates = rp.trading_dates()
    if date not in dates:
        return []
    j_date = dates.index(date)
    if j_date < 2:
        return []
    d_t2 = dates[j_date - 2]   # T-2
    bars = rp._load_bars()
    names = {}
    try:
        names = ds.stock_code_names()
    except Exception:  # noqa: BLE001
        pass
    imap = {}
    try:
        imap = ds.industry_map_full()
    except Exception:  # noqa: BLE001
        pass
    out: list[dict[str, Any]] = []
    for code, df in bars.items():
        if code.startswith(("4", "8", "92")) or len(df) < 25:
            continue
        nm = str(names.get(code, ""))
        if "ST" in nm.upper() or "退" in nm:
            continue
        c = df["close"].astype(float)
        o = df["open"].astype(float)
        h = df["high"].astype(float)
        v = df["volume"].astype(float)
        p = df["pct_change"].astype(float)
        n = len(dt:=[str(x)[:10] for x in df["date"]])
        if n < 25 or dt[-1] != date:
            continue  # 停牌/数据陈旧
        th = 19.5 if code.startswith(("688", "689", "300", "301")) else 9.8
        sealed = (p >= th) & (c >= h * 0.995)
        # 连板高度（截至 date）
        run = 0
        for j in range(n):
            run = run + 1 if bool(sealed.iloc[j]) else 0
        if run < 1:
            continue
        # T-2(j-1) 收盘涨停、T-1(j=last) 烂板特征
        j = n - 1
        if j < 1:
            continue
        if not bool(sealed.iloc[j - 1]):
            continue
        limit_px = round(float(c.iloc[j - 1]) * (1 + th / 100), 2)
        if float(o.iloc[j]) >= limit_px * 0.995:
            continue  # 一字/开盘有板 → 排除（规则7：一字上来的不打）
        if float(h.iloc[j]) < limit_px * 0.995:
            continue  # 盘中未触板
        if not (float(p.iloc[j]) >= th and float(c.iloc[j]) >= float(h.iloc[j]) * 0.995):
            continue  # 收盘未封住
        v_ma5 = float(v.rolling(5).mean().iloc[j - 1]) if j >= 5 else 0
        if not (float(v.iloc[j]) >= 1.5 * max(v_ma5, 1)):
            continue  # 未放量（规则3/4）
        relay_px = ds.limit_price(code, float(c.iloc[j]))
        def _to_or_none(val: Any) -> float | None:
            """NaN/inf → None（换手列缺失时 hist_turnover 返回全 NaN，不能让 nan 穿透守卫）。"""
            try:
                f = float(val)
            except (TypeError, ValueError):
                return None
            return None if (math.isnan(f) or math.isinf(f)) else round(f, 2)

        out.append({
            "code": code, "name": nm or code,
            "industry": imap.get(code, "--"),
            "streak": run,                    # T-1 收盘连板高度（2=二进三候选）
            "limit_px": limit_px,             # T-1 板的涨停价（昨日触板位，内部用）
            "relay_px": relay_px,             # 今日接力确认价（触及=今日封板）
            "t1_close": round(float(c.iloc[j]), 2), "change_pct": _to_or_none(p.iloc[j]),
            "turnover_pct": _to_or_none(hist_turnover(df).iloc[j]) if len(hist_turnover(df)) > j else None,
            "vol_ratio_1d": _to_or_none(float(v.iloc[j]) / max(v_ma5, 1)),
            "date": date,
        })
    out.sort(key=lambda x: (-x["streak"], -x.get("vol_ratio_1d", 0)))
    return out


def hist_turnover(df: pd.DataFrame) -> pd.Series:
    if "turnover" in df.columns:
        return df["turnover"].astype(float)
    return pd.Series([np.nan] * len(df))


def seal_note(c: dict[str, Any]) -> tuple[str, str]:
    """封板确定性评级 + 明日竞价条件（口径=5 年打板回测，2026-11-30）。

    回测（二进三触板样本 5214 次）：
      换手<5% → 炸板率 28.7%、打板 +0.61%；换手 12~18% → 炸板率 39.1%、打板 -2.08%
      缩量(vprev<0.8) 且次日高开≥5% → 炸板率 25.5%、打板 +0.93%、胜率 60.9%
      缩量 但次日高开 2~7% → 炸板率 51.2%、打板 -3.77%（最差组合）
    所以盘后只能给"确定性档"，真正的开关在次日竞价高开幅度。
    """
    to = c.get("turnover_pct")
    vr = c.get("vol_ratio_1d")
    try:
        to_f = float(to) if to is not None else None
    except (TypeError, ValueError):
        to_f = None
    if to_f is None or math.isnan(to_f) or math.isinf(to_f):
        grade = "未知"
    elif to_f < 5:
        grade = "高"
    elif to_f <= 12:
        grade = "中"
    elif to_f <= 18:
        grade = "偏低"
    else:
        grade = "低"
    cond = "明日竞价必须高开≥5%（缩量锁仓板）；高开2~7%属鸡肋区（打板期望 -3.0~-3.8%），不碰；低开直接剔除"
    if grade == "低":
        cond = "换手过高（分歧大）：即使高开也不打；只在炸板回封且封单转强时小仓位试"
    return grade, cond


def first_board_watch(limit: int = 12) -> list[dict[str, Any]]:
    """一进二·超跌首板观察（只观察、不发买入提醒）。

    回测依据（一进二 55,350 个首板，2026-11-30）：
      全样本次日开盘买 -0.51%，唯一正期望分档是「低位」：
        距 20 日高 < -10% → 持 5 日 +1.40%、胜率 50.0%
        前 5 日涨幅 < -10% → 持 5 日 +7.34%、胜率 64.3%（N=1112）
      创新高（距20日高≥0）→ 持 5 日 -2.01%、胜率 34.8%
      缩量且不高开（vprev<0.8、次日 gap<5）→ 炸板率 50.1%，是最大陷阱
    因此名单只收「低位 + 未大涨 + 温和放量」的首板，用于次日观察主线，不作买入依据。
    """
    from . import replay as rp
    dates = rp.trading_dates()
    if not dates:
        return []
    d0 = dates[-1]
    bars = rp._load_bars()
    try:
        names = ds.stock_code_names()
    except Exception:  # noqa: BLE001
        names = {}
    try:
        imap = ds.industry_map_full()
    except Exception:  # noqa: BLE001
        imap = {}
    out: list[dict[str, Any]] = []
    for code, df in bars.items():
        if code.startswith(("4", "8", "92")) or len(df) < 70:
            continue
        nm = str(names.get(code, ""))
        if "ST" in nm.upper() or "退" in nm:
            continue
        dt = [str(x)[:10] for x in df["date"]]
        if not dt or dt[-1] != d0:
            continue
        th = 19.5 if code.startswith(("688", "689", "300", "301")) else 9.8
        c = df["close"].astype(float).to_numpy()
        h = df["high"].astype(float).to_numpy()
        p = df["pct_change"].astype(float).to_numpy()
        v = df["volume"].astype(float).to_numpy()
        i = len(c) - 1
        if not (p[i] >= th and c[i] >= h[i] * 0.995):
            continue
        streak = 0
        j = i
        while j >= 0 and p[j] >= th and c[j] >= h[j] * 0.995:
            streak += 1
            j -= 1
        if streak != 1:
            continue  # 只收首板
        hh20 = float(h[i - 19:i + 1].max()) if i >= 19 else np.nan
        dist20h = (c[i] / hh20 - 1) * 100 if np.isfinite(hh20) and hh20 > 0 else np.nan
        pre5 = (c[i] / c[i - 5] - 1) * 100 if i >= 5 and c[i - 5] > 0 else np.nan
        vr5 = None
        if i >= 6:
            base = float(v[i - 5:i].mean())
            vr5 = round(float(v[i]) / base, 2) if base > 0 else None
        score = 0.0
        if np.isfinite(dist20h):
            score += 3 if dist20h < -10 else (2 if dist20h < -5 else (1 if dist20h < -2 else 0))
        if np.isfinite(pre5):
            score += 2 if pre5 < -10 else (1 if pre5 < -5 else 0)
        if vr5 is not None:
            score += 2 if 1.5 <= vr5 <= 3 else (-1 if vr5 > 5 else 0)
        if score < 3:
            continue
        out.append({
            "code": code, "name": nm or code, "industry": imap.get(code, "--"),
            "close": round(float(c[i]), 2), "pct": round(float(p[i]), 2),
            "dist20h": round(float(dist20h), 2) if np.isfinite(dist20h) else None,
            "pre5": round(float(pre5), 2) if np.isfinite(pre5) else None,
            "vr5": vr5, "score": round(score, 1), "date": d0,
        })
    out.sort(key=lambda x: (-x["score"], x.get("dist20h") or 0))
    return out[:limit]


def candidates() -> dict[str, Any]:
    """今日烂板接力候选（按最近已完成交易日缓存）。"""
    global _cand_cache
    from . import replay as rp
    dates = rp.trading_dates()
    d = dates[-1]
    with _lock:
        if _cand_cache and _cand_cache.get("date") == d:
            return _cand_cache
    cands = _detect_candidates(d)
    out = {"date": d, "n": len(cands), "candidates": cands}
    with _lock:
        _cand_cache = out
    return out


def intraday_check(snap: dict[str, dict[str, Any]], now_hour: int) -> list[dict[str, Any]]:
    """盘中接力判定：候选股今日上午封板（规则7：下午板不打）→ 触发提醒。

    - 秒板/封板确认：现价 ≥ 接力确认价（=封板）
    - 排除一字上来（开盘即有板）
    - 规则6：高度≥4 且今日低开 → 标记「必死预警」不提醒买入
    """
    cands = candidates().get("candidates", [])
    fired: list[dict[str, Any]] = []
    for c in cands:
        q = snap.get(c["code"]) or {}
        price = q.get("price")
        pct = q.get("change_pct")
        if price is None or pct is None:
            continue
        p = float(pct)
        limit_px = c["limit_px"]
        sealed_now = float(price) >= limit_px * 0.995
        opened_at_limit = float(q.get("open") or 0) >= limit_px * 0.995
        low_open = (q.get("open") is not None
                    and float(q["open"]) < float(c["t1_close"]))
        note = None
        if c["streak"] >= 4 and low_open:
            note = "高位低开（规则6：三次放量后低开必死）——不接力"
        elif opened_at_limit:
            note = "一字上来（规则7）——不打"
        if not sealed_now:
            continue
        if now_hour >= 11 and now_hour < 13:
            note = note or "午间封板"
        if now_hour >= 13:
            note = note or "下午板（规则7：下午板不打）"
        fired.append({**c, "price": round(float(price), 2), "pct": round(p, 1),
                      "skip": bool(note), "note": note})
    fired.sort(key=lambda x: (x.get("skip"), -(x.get("streak", 0))))
    return fired

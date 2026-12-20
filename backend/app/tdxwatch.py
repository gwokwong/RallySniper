"""通达信指标日K预警引擎（无未来函数口径）。

来源：用户提供的三个通达信副图（主力洗盘/鬼手抄底/三线金点）。
忠实度说明：
- 鬼手抄底（买进A/买进B/抄底/减仓）可完整无未来复现 ✓
- 三线金点的 TROUGHBARS/PEAKBARS/ZIG 为未来函数（当日信号次日会消失，回测虚高），
  用无未来近似替代：「超卖首现」（VAR4首次触发）、「金叉反弹」（DIF上穿DEA+10日新低附近）、
  「CCI超卖」（CCI14<-110）；「格外关注/逃命」依赖未来函数，不做。
- 主力洗盘原文缺 VAR1 定义，无法忠实复现，未实现。
全部基于日K收盘计算（尾盘 14:45 触发时以实时快照近似当日收盘，收盘后为最终值）。
"""
from __future__ import annotations

from collections import defaultdict
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from . import datasource as ds
from .config import load_config

_lock = threading.Lock()

_signals_cache: dict[str, dict[str, list[int]]] | None = None
# {signal_name: {code: [触发日行号列表]}}（最新一次全市场扫描结果）

# ----------------------------- 结果缓存（内存 + 磁盘 + 单飞） -----------------------------
# 全市场 5200 只 × 7 个信号无法在 HTTP 请求里同步算（旧实现在 /api/tdx/latest 里
# 同步跑，实测 90s+ 超时，且 N 个并发请求会让 N 个线程同时算同一份结果把 CPU 打满）。
# 现在：内存/磁盘命中直接返回；未命中只启动**一个**后台计算线程，请求立刻返回
# computing=True，前端稍后重试即可；调度器 15:14 预热，正常交易日内不会走到计算中。
BASE = Path(__file__).resolve().parent.parent
CACHE_FILE = BASE / "data" / "tdx_latest.json"

_latest_cache: dict[str, Any] | None = None
_compute_lock = threading.Lock()      # 单飞：同一时刻只允许一个计算线程
_compute_state: dict[str, Any] = {"running": False, "since": 0.0, "error": None}
_COMPUTE_STALE_SECONDS = 300          # 计算线程超过 5 分钟未结束视为僵死，允许重开


def _tdx_sma(s: pd.Series, n: int, m: int) -> pd.Series:
    """通达信 SMA(X,N,M)：Y=(X*M+Y'*(N-M))/N，等价 ewm(alpha=M/N)。"""
    return s.ewm(alpha=m / n, adjust=False).mean()


def _ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def _compute_signals(df: pd.DataFrame) -> dict[str, np.ndarray]:
    """对单只股票计算全部信号布尔序列（对齐 df 行）。"""
    c = df["close"].astype(float)
    o = df["open"].astype(float)
    h = df["high"].astype(float)
    l = df["low"].astype(float)
    v = df["volume"].astype(float)
    n = len(df)
    ref_c = c.shift(1)
    down = c < ref_c

    # ---- 鬼手抄底 ----
    a7 = (2 * c + h + l) / 4
    v1 = a7.rolling(21).min()
    v2 = a7.rolling(21).max()
    rng = (v2 - v1).replace(0, np.nan)
    sk = _ema((a7 - v1) / rng * 100, 7)
    sd = _ema(0.667 * sk.shift(1) + 0.333 * sk, 5)
    ma_v5 = v.rolling(5).mean()
    llv120_prev = l.shift(1).rolling(120).min()

    buy_a = (
        (down.rolling(8).sum() > 4.8)          # 8日中收阴>6/10
        & (v >= 1.5 * ma_v5)                   # 放量
        & ((sk >= sd).rolling(3).max().astype(bool))  # 近3日SK曾≥SD
        & (l.shift(1) <= llv120_prev)          # 昨日最低=120日最低
    )
    cond13 = down.rolling(13).sum() > 7.8      # 13日中收阴>6/10
    sk_gt6 = (sk > sd).rolling(6).min().astype(bool)  # 连续6日SK>SD
    llv5_prev = l.shift(5).rolling(115).min()
    yang452 = (
        (c.shift(4) >= o.shift(4)) & (c.shift(3) > o.shift(3)) & (c.shift(2) > o.shift(2))
    )
    buy_b = (
        cond13 & sk_gt6 & (l.shift(5) <= llv5_prev)
        & yang452 & (o.shift(1) > c.shift(1)) & (o > ref_c)
    )
    chao_di = (
        (c < c.rolling(80).mean() - c.rolling(10).mean() / 3)
        & (v > ma_v5)
        & (c > ref_c * 1.08)
        & (c < c.rolling(13).mean() * 1.3)
    )
    diff_rsi = c - ref_c
    rsi6 = _tdx_sma(diff_rsi.clip(lower=0), 6, 1) / _tdx_sma(diff_rsi.abs(), 6, 1) * 100
    jian_cang = (rsi6.shift(1) >= 82) & (rsi6 < 82)  # RSI6 高位跌破82 → 减仓

    # ---- 三线金点（无未来替代）----
    up1 = _tdx_sma((c - ref_c).clip(lower=0), 34, 1) / _tdx_sma((c - ref_c).abs(), 7, 1) * 100
    up2 = _tdx_sma((c - ref_c).clip(lower=0), 13, 1) / _tdx_sma((c - ref_c).abs(), 13, 1) * 100
    oversold = (up1 < 20) & (up2 < 23)
    first_os = oversold & ~oversold.shift(1).fillna(False).astype(bool)
    dif = _ema(c, 21) - _ema(c, 8)
    dea = _ema(dif, 5)
    cross_dif = (dif.shift(1) <= dea.shift(1)) & (dif > dea)
    near_low10 = l <= l.rolling(10).min()
    golden = cross_dif & near_low10
    tp = (h + l + c) / 3
    # raw=True 直接走 numpy：同样公式，实测 15.8ms → 1.3ms（占单只计算耗时的 82%），
    # 结果逐位相同。旧写法在 rolling.apply 里构造 Series，全市场跑下来要 100 秒。
    cci = (tp - tp.rolling(14).mean()) / (
        0.015 * tp.rolling(14).apply(lambda x: np.mean(np.abs(x - x.mean())), raw=True))
    cci_os = cci < -110

    out = {
        "鬼手买进A": buy_a.fillna(False).to_numpy(),
        "鬼手买进B": buy_b.fillna(False).to_numpy(),
        "鬼手抄底": chao_di.fillna(False).to_numpy(),
        "鬼手减仓": jian_cang.fillna(False).to_numpy(),
        "三线超卖首现": first_os.fillna(False).to_numpy(),
        "三线金叉反弹": golden.fillna(False).to_numpy(),
        "三线CCI超卖": cci_os.fillna(False).to_numpy(),
    }
    return out


def _diliang_beiliang(df: pd.DataFrame, code: str | None = None) -> np.ndarray:
    """地量倍量（形态观察信号，勿作买点）：严格窗口口径，与 reports/zt_pullback_four_models.py 模型3一致。

    低位涨停Z（收盘<MA60）→ Z+3..Z+32 窗口的最低量日 d（且 d 量 < 窗口前高量
    max(v[z-4..z+1])/3）→ d+1..d+5 内首个倍量阳（量≥前日2倍且收阳）为信号日。

    ⚠️ 2026-12-20 审计结论（reports/zt_pullback_audit.py）：旧回测的"双段正"
    （C5 55.4%/+1.72%）来自前视偏差——窗口 argmin 用了买点日之后的量能确认地量。
    实时可执行口径（窗口裁剪到 ≤j）n=3314：C5 47.2%/+0.41% ≈ 基线 47.5%/+0.19%，
    验证段 −0.05%，剔除一字板后验证 −0.60%，按日聚合 +0.10% —— **无超额收益**。
    本函数保留信号产出仅供观察（归入盘尾邮件 others 参考组），不作为买点推送。
    实现本身是实时口径（scan_day 时窗口裁剪到最新行），无未来函数。
    """
    n = len(df)
    out = np.zeros(n, dtype=bool)
    if n < 90:
        return out
    c = df["close"].to_numpy(float)
    o = df["open"].to_numpy(float)
    v = df["volume"].to_numpy(float)
    pct = np.concatenate([[0.0], np.diff(c) / np.where(c[:-1] > 0, c[:-1], np.nan) * 100])
    th = 19.5 if (code or "")[:3] in ("300", "301", "688", "689") else 9.8
    zt = np.where(np.isfinite(pct), pct >= th - 0.3, False)
    ma60 = pd.Series(c).rolling(60, min_periods=50).mean().to_numpy()
    yang = c > o
    for z in np.where(zt)[0]:
        if z < 60 or not np.isfinite(ma60[z]) or c[z] >= ma60[z]:
            continue
        w0, w1 = z + 3, min(z + 32, n - 1)
        if w0 >= w1:
            continue
        base_hi = float(np.max(v[max(0, z - 4): min(z + 2, n)]))
        if base_hi <= 0:
            continue
        wv = v[w0:w1]
        di = int(np.argmin(wv))
        d = w0 + di
        if wv[di] >= base_hi / 3.0:
            continue
        for j in range(d + 1, min(d + 5, n - 1) + 1):
            if j >= n or j < 60:
                continue
            if yang[j] and j > 0 and v[j] >= 2.0 * v[j - 1]:
                out[j] = True
                break
    return out


def scan_day(date: str) -> list[dict[str, Any]]:
    """扫描某交易日全市场的指标信号（日K收盘口径）。date=YYYY-MM-DD。"""
    global _signals_cache
    cfg = load_config()
    from . import replay as rp
    dates = rp.trading_dates()
    if date not in dates:
        return []
    bars = rp._load_bars()
    names = {}
    try:
        names = ds.stock_code_names()
    except Exception:  # noqa: BLE001
        pass
    out: list[dict[str, Any]] = []
    bad = 0
    for code, df in bars.items():
        if code.startswith(("4", "8", "92")):
            continue
        nm = str(names.get(code, ""))
        if "ST" in nm.upper() or "退" in nm or len(df) < 45:
            continue
        # 停牌或上市较晚时，个股行号与全市场交易日序号不同。
        days = df["date"].astype(str).str[:10]
        j = days.searchsorted(date)
        if j == len(days) or days.iloc[j] != date:
            continue
        try:
            sigs = _compute_signals(df)
        except Exception:  # noqa: BLE001
            bad += 1
            continue  # 单只脏数据不能拖垮整轮扫描
        try:
            sigs["地量倍量"] = _diliang_beiliang(df, code)
        except Exception:  # noqa: BLE001
            pass  # 地量倍量算失败只影响该信号，不拖垮整轮
        # 成交额档位（replay/5y 缓存 volume 为股数，×close≈元，误差±5%）：回测显示鬼手抄底大市值档
        # 验证段(2025-07后)转负（≥10亿 40.8%/−0.70% vs <2亿 双段正），仅作文案降级提示，不硬过滤。
        # 测试桩可能无 volume 列，缺失时降级为未知档，不抛异常。
        if "volume" in df.columns:
            amt_yi = round(float(df["volume"].iloc[j]) * float(df["close"].iloc[j]) / 1e8, 2)
            amt_tier = "大" if amt_yi >= 10 else ("中" if amt_yi >= 2 else "小")
        else:
            amt_yi, amt_tier = None, "未知"
        for name, arr in sigs.items():
            if len(arr) > j and arr[j]:
                out.append({"code": code, "name": nm or code, "signal": name,
                            "price": round(float(df["close"].iloc[j]), 2),
                            "pct": round(float(df["pct_change"].iloc[j]), 2),
                            "amt_yi": amt_yi, "amt_tier": amt_tier})
    if bad:
        print(f"[tdxwatch] scan_day 跳过 {bad} 只异常K线")
    return out


def _load_disk_cache(cache_key: str) -> dict[str, Any] | None:
    """磁盘缓存命中：进程重启后不必重算（全市场一轮约 25 秒）。"""
    try:
        raw = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(raw, dict) or raw.get("_key") != cache_key:
        return None
    if not isinstance(raw.get("signals"), dict):
        return None
    return raw


def _save_disk_cache(payload: dict[str, Any]) -> None:
    """原子写：半截文件会让下次启动读到坏缓存（旧实现直接 write_text）。"""
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, CACHE_FILE)
    except Exception as exc:  # noqa: BLE001
        print(f"[tdxwatch] 缓存落盘失败: {str(exc)[:80]}")


def _compute_latest(dates: list[str], d: str, window: int) -> dict[str, Any]:
    """真正的全市场计算（调用方负责单飞与缓存）。"""
    from . import replay as rp
    start_idx = len(dates) - window
    start_date = dates[start_idx]
    d_idx = {dd: i for i, dd in enumerate(dates)}
    keep = {"鬼手抄底", "鬼手减仓", "鬼手买进A", "鬼手买进B", "三线超卖首现"}
    bars = rp._load_bars()
    names: dict[str, str] = {}
    try:
        names = ds.stock_code_names()
    except Exception:  # noqa: BLE001
        pass
    by_code: dict[str, list[dict[str, Any]]] = {}
    bad = 0
    for code, df in bars.items():
        if code.startswith(("4", "8", "92")) or len(df) < 45:
            continue
        nm = str(names.get(code, ""))
        if "ST" in nm.upper() or "退" in nm:
            continue
        dt = [str(x)[:10] for x in df["date"]]
        if dt[-1] < start_date:
            continue  # 窗口内停牌
        try:
            sigs = _compute_signals(df)
        except Exception:  # noqa: BLE001
            bad += 1
            continue  # 单只脏数据不能拖垮整轮计算
        try:
            sigs["地量倍量"] = _diliang_beiliang(df, code)
        except Exception:  # noqa: BLE001
            pass
        hits: dict[str, int] = {}
        for name, arr in sigs.items():
            if name not in keep:
                continue
            for j in np.where(arr)[0]:
                dj = dt[j]
                if dj < start_date or dj not in d_idx:
                    continue
                ago = d_idx[d] - d_idx[dj]
                if name == "鬼手减仓" and ago > 0:
                    continue  # 减仓预警仅当日有效
                if name not in hits or ago < hits[name]:
                    hits[name] = ago
        if hits:
            by_code[code] = [{"signal": k, "days_ago": v}
                             for k, v in sorted(hits.items(), key=lambda kv: kv[1])]
    if bad:
        print(f"[tdxwatch] latest_signals 跳过 {bad} 只异常K线")
    return {"date": d, "window": window, "signals": by_code, "_key": f"{d}|{window}",
            "computed_at": time.strftime("%Y-%m-%d %H:%M:%S")}


def _compute_and_store(dates: list[str], d: str, window: int) -> dict[str, Any]:
    """单飞执行：同一时刻只有一个线程在算，结果同时进内存与磁盘。"""
    global _latest_cache
    try:
        out = _compute_latest(dates, d, window)
        with _lock:
            _latest_cache = out
        _save_disk_cache(out)
        return out
    except Exception as exc:  # noqa: BLE001
        with _lock:
            _compute_state["error"] = str(exc)[:200]
            _compute_state["failed_at"] = time.time()
        print(f"[tdxwatch] latest_signals 计算失败: {str(exc)[:120]}")
        raise
    finally:
        with _lock:
            _compute_state["running"] = False


def _kick_background(dates: list[str], d: str, window: int) -> bool:
    """后台计算（幂等）：已在算就返回 False，避免 N 个请求算 N 份。

    刚失败过的 60 秒内也不再重开：数据源坏掉时若每次刷新页面都重算 25 秒，
    等于把一台机器持续钉在满核上（错误本身不会因为重算而自愈）。
    """
    with _lock:
        now = time.time()
        if _compute_state["running"] and now - _compute_state["since"] < _COMPUTE_STALE_SECONDS:
            return False
        failed_at = _compute_state.get("failed_at") or 0.0
        if _compute_state.get("error") and now - failed_at < 60:
            return False
        _compute_state.update({"running": True, "since": now, "error": None})
    t = threading.Thread(target=lambda: _compute_and_store(dates, d, window),
                         name="tdx-latest", daemon=True)
    t.start()
    return True


def latest_signals(window: int = 5, block: bool = True) -> dict[str, Any]:
    """最近 window 个交易日（默认5）内出现过的指标信号，按代码聚合。

    - 鬼手抄底：窗口内出现过即标记（days_ago=几天前，信号衰减参考）
    - 鬼手减仓：仅当日（卖出预警有时效性）
    - 噪音信号（CCI超卖/金叉反弹）不进结果

    默认 block=True 保持既有语义（调度器/扫描任务在自己的工作线程里等结果，
    这些调用方原本就同步等待 ~100 秒，现在降到 ~25 秒）。
    block=False 只给 HTTP 接口用：命中缓存立即返回；未命中只启动后台计算并
    立刻返回 ``computing=True``，绝不让请求线程同步跑（旧实现实测 90s+ 超时，
    并发打开页面还会多线程重复计算同一份结果）。
    """
    global _latest_cache
    from . import replay as rp
    dates = rp.trading_dates()
    if not dates:
        return {"date": None, "window": window, "signals": {}, "computing": False}
    d = dates[-1]
    window = max(1, min(window, len(dates)))
    cache_key = f"{d}|{window}"

    with _lock:
        if _latest_cache and _latest_cache.get("_key") == cache_key:
            return _latest_cache
    # 磁盘缓存：进程重启后同日不必重算
    disk = _load_disk_cache(cache_key)
    if disk is not None:
        with _lock:
            _latest_cache = disk
        return disk

    if block:
        with _compute_lock:
            with _lock:
                if _latest_cache and _latest_cache.get("_key") == cache_key:
                    return _latest_cache
                _compute_state.update({"running": True, "since": time.time(), "error": None})
            return _compute_and_store(dates, d, window)

    started = _kick_background(dates, d, window)
    with _lock:
        err = _compute_state.get("error")
    return {"date": d, "window": window, "signals": {}, "computing": True,
            "kicked": started, "error": err,
            "hint": "指标信号计算中（约 25 秒），稍后自动刷新"}



def scan_today() -> dict[str, Any]:
    """尾盘预警入口：今日信号 + 表格行（供调度器发送）。"""
    cfg = load_config()
    eff = ds.effective_trading_date()
    d = str(eff["date"])
    if "-" not in d:
        d = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
    items = scan_day(d)
    rows = [{"strategy": x["signal"], "stage": "trigger" if "减仓" not in x["signal"] else "watch",
             "stage_label": x["signal"] + ("（⚠️抄底类信号回测期望为负，勿盲从）"
                                           if "减仓" not in x["signal"] else "（卖出预警）"),
             "code": x["code"], "name": x["name"], "price": x["price"],
             "change_pct": x["pct"],
             "reasons": [f"通达信指标日K信号：{x['signal']}"]}
            for x in items[:30]]
    downs = [x for x in items if "减仓" in x["signal"]]
    ups = [x for x in items if "减仓" not in x["signal"]]
    return {"success": True, "date": d, "n": len(items),
            "items": items, "rows": rows, "n_down": len(downs), "n_up": len(ups),
            "ups": ups, "downs": downs}

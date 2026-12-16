"""封板资金回测：封单资金是否预示「封不住」与次日表现（2026-12-16）。

用户诉求：封板时若资金不怎么足要提醒风险——很可能封不住。
数据：涨停池 pool_em(收盘封板资金/流通市值/首封时间/炸板次数)
     × previous_em(次日涨跌幅/振幅/换手)按代码拼接。
口径：
  - 封单比 = 收盘封板资金 / 流通市值（承接意愿强度的代理）
  - 隔夜溢价 = 次日开盘价缺失 → 用次日涨跌幅+振幅近似；previous_em 无开盘价，
    改用「次日收盘涨跌幅」与「次日是否再涨停」为主指标，振幅为辅。
  - 当日「封不住」代理：炸板次数、以及 D+1 是否仍在涨停池（连板）。
"""
from __future__ import annotations

import json
import time
from datetime import date, timedelta
from pathlib import Path

import akshare as ak

OUT = Path(__file__).resolve().parent / "bt5y" / "sealmoney_stats.json"
TH = lambda code: 19.5 if code.startswith(("300", "301", "688", "689")) else 9.7


def _num(x):
    try:
        v = float(x)
        return v
    except (TypeError, ValueError):
        return None


def fetch(dstr: str) -> tuple[list, list]:
    pool, prev = [], []
    try:
        p = ak.stock_zt_pool_em(date=dstr)
        if p is not None and not p.empty:
            pool = p.to_dict("records")
    except Exception:
        pass
    try:
        q = ak.stock_zt_pool_previous_em(date=dstr)
        if q is not None and not q.empty:
            prev = q.to_dict("records")
    except Exception:
        pass
    return pool, prev


def main() -> None:
    events = []   # (date, code, name, seal_money, float_mv, ratio, first_seal, zha_count)
    perf = {}     # date_str -> {code: {next_pct, next_amp}}（d 日的表现，涨停发生在 d-1）
    today_str = date.today().strftime("%Y-%m-%d")
    d = date(2026, 12, 15)
    days = 0
    while days < 24 and d >= date(2026, 11, 17):
        dstr = d.strftime("%Y%m%d")
        pool, prev = fetch(dstr)
        days += 1
        for r in pool:
            code = str(r.get("代码") or "").zfill(6)
            seal = _num(r.get("封板资金"))
            fmv = _num(r.get("流通市值"))
            if not code or seal is None or fmv is None or fmv <= 0:
                continue
            events.append({
                "date": d.strftime("%Y-%m-%d"), "code": code,
                "name": str(r.get("名称") or ""),
                "seal_money": seal, "float_mv": fmv,
                "ratio": seal / fmv * 100,  # %
                "first_seal": str(r.get("首次封板时间") or ""),
                "zha": int(_num(r.get("炸板次数")) or 0),
                "lbc": int(_num(r.get("连板数")) or 1),
            })
        if d.strftime("%Y-%m-%d") >= today_str:
            d -= timedelta(days=1)
            continue  # 今日未收盘，表现数据不入表
        for r in prev:
            code = str(r.get("代码") or "").zfill(6)
            pct = _num(r.get("涨跌幅"))
            amp = _num(r.get("振幅"))
            if code and pct is not None:
                perf.setdefault(d.strftime("%Y-%m-%d"), {})[code] = {
                    "next_pct": pct, "next_amp": amp,
                    "next_rezt": bool(pct >= TH(code) - 0.3),
                }
        time.sleep(1.0)
        d -= timedelta(days=1)

    # join：事件涨停日 e.date 的次日表现 = perf 中第一个 > e.date 的交易日
    perf_dates = sorted(perf)
    import bisect
    for e in events:
        i = bisect.bisect_right(perf_dates, e["date"])
        nd = perf[perf_dates[i]].get(e["code"]) if i < len(perf_dates) else None
        e["next_pct"] = nd["next_pct"] if nd else None
        e["next_amp"] = nd["next_amp"] if nd else None
        e["next_rezt"] = nd["next_rezt"] if nd else None

    rows = [e for e in events if e["next_pct"] is not None]

    def agg(sub: list, key: str) -> dict:
        vals = [e[key] for e in sub if e.get(key) is not None]
        if not vals:
            return {"n": 0}
        import numpy as np
        a = np.array(vals)
        return {"n": len(a), "avg": round(float(a.mean()), 2),
                "med": round(float(np.median(a)), 2),
                "win": round(float((a > 0).mean() * 100), 1)}

    result: dict = {"total": len(rows)}

    # 1) 封单比分层 × 次日表现 / 连板率
    buckets = {}
    for e in rows:
        r = e["ratio"]
        key = ("<0.3%", ) if r < 0.3 else ("0.3~0.8%", ) if r < 0.8 else \
              ("0.8~1.5%", ) if r < 1.5 else ("1.5~3%", ) if r < 3 else ("≥3%", )
        buckets.setdefault(key[0], []).append(e)
    result["by_ratio"] = {}
    for k, sub in sorted(buckets.items()):
        rezts = sum(1 for e in sub if e["next_rezt"])
        result["by_ratio"][k] = {
            **agg(sub, "next_pct"),
            "连板率": round(rezts / len(sub) * 100, 1) if sub else 0,
            "次日振幅avg": agg(sub, "next_amp").get("avg"),
        }

    # 2) 封单绝对值分层
    b2 = {}
    for e in rows:
        s = e["seal_money"] / 1e8
        key = "<0.3亿" if s < 0.3 else "0.3~1亿" if s < 1 else "1~3亿" if s < 3 else "≥3亿"
        b2.setdefault(key, []).append(e)
    result["by_seal_money"] = {k: {**agg(sub, "next_pct"),
                                   "连板率": round(sum(1 for e in sub if e["next_rezt"]) / len(sub) * 100, 1) if sub else 0}
                               for k, sub in sorted(b2.items())}

    # 3) 炸板次数 × 次日表现（当日封板稳定性的另一代理）
    b3 = {}
    for e in rows:
        key = "0次" if e["zha"] == 0 else "1次" if e["zha"] == 1 else "2+次"
        b3.setdefault(key, []).append(e)
    result["by_zhaban"] = {k: {**agg(sub, "next_pct"),
                               "连板率": round(sum(1 for e in sub if e["next_rezt"]) / len(sub) * 100, 1) if sub else 0}
                           for k, sub in sorted(b3.items())}

    # 4) 封单比 × 首封时间 交叉（早封+大封单 vs 尾封+小封单）
    b4 = {}
    for e in rows:
        fs = e["first_seal"]
        early = "早封(≤10:00)" if len(fs) == 6 and fs <= "100000" else \
                "中段(10~14点)" if len(fs) == 6 and fs <= "140000" else \
                "尾盘(>14:00)" if len(fs) == 6 else "其他"
        rkey = "封单比<0.8%" if e["ratio"] < 0.8 else "封单比≥0.8%"
        b4.setdefault(f"{early}×{rkey}", []).append(e)
    result["by_cross"] = {k: {**agg(sub, "next_pct"),
                              "连板率": round(sum(1 for e in sub if e["next_rezt"]) / len(sub) * 100, 1) if sub else 0}
                          for k, sub in sorted(b4.items())}

    # 5) 弱封单(封单比<0.5%)里的炸板高风险:封单比与当日炸板次数相关
    import numpy as np
    ratios = np.array([e["ratio"] for e in rows])
    zas = np.array([e["zha"] for e in rows], dtype=float)
    if len(rows) > 10:
        result["corr_ratio_zha"] = round(float(np.corrcoef(ratios, zas)[0, 1]), 3)

    try:
        OUT.parent.mkdir(parents=True, exist_ok=True)
    except FileExistsError:
        pass
    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=1))
    print(json.dumps(result, ensure_ascii=False, indent=1))


def prev_date_of(d: date) -> str:
    """previous_em(date=D) 的涨停发生在 D 的前一交易日 → 键日期 = D-1 交易日。"""
    return d.strftime("%Y-%m-%d")


if __name__ == "__main__":
    main()

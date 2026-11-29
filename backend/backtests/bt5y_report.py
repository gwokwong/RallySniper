"""5 年回测报告生成：总汇总 / 战法分类 / 环境归因，三份 HTML + 结果 JSON。"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

BASE = Path("/Users/xxwei/myspace/gupiao")
IN = BASE / "backend" / "backtests" / "bt5y" / "signals.csv"
REPORTS = BASE / "reports"
TAG = "20261130"

CSS = """
body{font-family:-apple-system,"PingFang SC",sans-serif;max-width:1280px;margin:28px auto;color:#222;line-height:1.65;padding:0 20px}
h1{font-size:24px;border-bottom:3px solid #3266ad;padding-bottom:10px}
h2{font-size:18px;margin-top:32px;color:#1a3d6e}
h3{font-size:15px;margin-top:22px;color:#333}
.metric{display:inline-block;background:#f5f8fc;border-radius:10px;padding:13px 18px;margin:8px 10px 8px 0;min-width:190px;vertical-align:top}
.metric .l{font-size:12px;color:#777} .metric .v{font-size:22px;font-weight:600;margin-top:3px} .metric .sub{font-size:12px;color:#666;margin-top:3px}
table{border-collapse:collapse;width:100%;font-size:12px;margin:12px 0}
th,td{border:1px solid #dcdcdc;padding:6px 8px;text-align:right} th{background:#eef3fa;text-align:center} td:first-child,th:first-child{text-align:left}
.pos{color:#c0392b;font-weight:600}.neg{color:#1a7f37;font-weight:600}
.note{background:#fff8e6;border-left:4px solid #d98a00;padding:12px 16px;font-size:13px;margin:14px 0}
.good{background:#e8f5ec;border-left:4px solid #1a7f37;padding:12px 16px;font-size:13px;margin:14px 0}
.bad{background:#fdecea;border-left:4px solid #c0392b;padding:12px 16px;font-size:13px;margin:14px 0}
code{background:#f0f0f0;padding:1px 5px;border-radius:4px;font-size:12px}
.small{color:#666;font-size:12px}
"""


def fmt_pct(x, digits=2):
    if x is None or (isinstance(x, float) and not np.isfinite(x)):
        return "—"
    cls = "pos" if x > 0 else ("neg" if x < 0 else "")
    return f'<span class="{cls}">{x:+.{digits}f}%</span>'


def fmt_num(x, digits=1):
    if x is None or (isinstance(x, float) and not np.isfinite(x)):
        return "—"
    return f"{x:.{digits}f}"


def summarize(df: pd.DataFrame, ret: str) -> dict:
    r = df[ret].dropna()
    if len(r) == 0:
        return {"n": 0}
    wins = r[r > 0]
    losses = r[r <= 0]
    pnl = (r * 100).sum()  # 每笔 1 万
    eq = (r * 100).cumsum().to_numpy()
    peak = np.maximum.accumulate(eq)
    mdd = float((eq - peak).min()) if len(eq) else 0.0
    gross_win = float(wins.sum()) if len(wins) else 0.0
    gross_loss = float(abs(losses.sum())) if len(losses) else 0.0
    return {
        "n": int(len(r)),
        "win": round(float((r > 0).mean() * 100), 1),
        "avg": round(float(r.mean()), 2),
        "med": round(float(r.median()), 2),
        "pnl": round(float(pnl)),
        "pf": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "avg_win": round(float(wins.mean()), 2) if len(wins) else None,
        "avg_loss": round(float(losses.mean()), 2) if len(losses) else None,
        "max_win": round(float(r.max()), 2),
        "max_loss": round(float(r.min()), 2),
        "hold": round(float(df.loc[r.index, "hold_s" if ret == "r_s" else "hold_m"].mean()), 1)
        if ("hold_s" if ret == "r_s" else "hold_m") in df.columns else None,
        "mdd": round(mdd),
        "mfe": round(float(df.loc[r.index, "mfe"].mean()), 2) if "mfe" in df.columns else None,
        "mdd_avg": round(float(df.loc[r.index, "mdd"].mean()), 2) if "mdd" in df.columns else None,
    }


def table(rows: list[list[str]], head: list[str]) -> str:
    h = "".join(f"<th>{x}</th>" for x in head)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><thead><tr>{h}</tr></thead><tbody>{body}</tbody></table>"


def stat_row(label: str, st: dict) -> list[str]:
    if st.get("n", 0) == 0:
        return [label, "0", "—", "—", "—", "—", "—", "—", "—"]
    return [label, str(st["n"]), f"{st['win']:.1f}%", fmt_pct(st["avg"]), fmt_pct(st["med"]),
            fmt_num(st["pf"], 2), fmt_pct(st["avg_win"]), fmt_pct(st["avg_loss"]),
            f"{st['pnl']:+,.0f}"]


STAT_HEAD = ["分组", "笔数", "胜率", "平均收益", "中位数", "盈亏比", "平均盈利", "平均亏损", "累计盈亏(元/每笔1万)"]


def equity_svg(df: pd.DataFrame, ret: str, w=1180, h=240) -> str:
    d = df.dropna(subset=[ret]).sort_values("date").reset_index(drop=True)
    if len(d) < 2:
        return "<p class='small'>样本不足</p>"
    pnl = (d[ret] * 100).cumsum().to_numpy()
    lo, hi = float(pnl.min()), float(pnl.max())
    rng = max(hi - lo, 1e-6)
    n = len(pnl)
    pts = " ".join(f"{20 + i / (n - 1) * (w - 40):.1f},{h - 24 - (v - lo) / rng * (h - 48):.1f}"
                   for i, v in enumerate(pnl))
    zero_y = h - 24 - (0 - lo) / rng * (h - 48)
    return (f"<svg viewBox='0 0 {w} {h}' width='100%' style='background:#fbfcfe;border:1px solid #e6eaf2;border-radius:8px'>"
            f"<line x1='20' y1='{zero_y:.1f}' x2='{w - 20}' y2='{zero_y:.1f}' stroke='#bbb' stroke-dasharray='4 4'/>"
            f"<polyline fill='none' stroke='#c0392b' stroke-width='1.8' points='{pts}'/>"
            f"<text x='24' y='16' font-size='11' fill='#666'>累计盈亏（按信号时间顺序，每笔 1 万）最高 {hi:+,.0f} 元 / 最低 {lo:+,.0f} 元</text>"
            f"</svg>")


def bucketize(s: pd.Series, bins: list[float], labels: list[str]) -> pd.Series:
    return pd.cut(s, bins=bins, labels=labels, include_lowest=True)


def dedupe(df: pd.DataFrame, exit_col: str) -> pd.DataFrame:
    """同一股票持仓期内不重复开仓（实盘不会对已持仓票再加一笔）。"""
    d = df.dropna(subset=[exit_col]).sort_values(["date", "code", "strength"], ascending=[True, True, False])
    last_exit: dict[str, pd.Timestamp] = {}
    keep: list[int] = []
    for idx, dt, code, ex in zip(d.index, d["date"], d["code"], d[exit_col]):
        prev = last_exit.get(code)
        if prev is not None and prev >= dt:
            continue
        keep.append(idx)
        last_exit[code] = pd.Timestamp(ex)
    return d.loc[keep].sort_values("date")


def main() -> None:
    df = pd.read_csv(IN, encoding="utf-8-sig")
    df["date"] = pd.to_datetime(df["date"])
    # 数据末日信号尚无卖出结果（持有 0 天=未平仓），不计入已实现统计
    last_date = df["date"].max()
    open_n = int((df["hold_s"] == 0).sum())
    df = df[df["hold_s"] > 0].copy()
    df["year"] = df["date"].dt.year.astype(str)
    df["month"] = df["date"].dt.strftime("%Y-%m")
    # 闸门（与实盘 scan_market 同口径：点火溢价≥3、昨日炸板率≤45、动量不在 -5~0 死区）
    prem = pd.to_numeric(df["premium"], errors="coerce")
    bomb = pd.to_numeric(df["bomb_rate_prev"], errors="coerce")
    mom = pd.to_numeric(df["mom5_prev"], errors="coerce")
    df["gate_pass"] = (prem >= 3.0) & (bomb.isna() | (bomb <= 45.0)) & ~((mom >= -5.0) & (mom < 0.0))
    main_board = df["board"] == "main"
    cheap = df["price"] <= 100
    novp = ~df["vp_skip"].astype(bool)

    runs = {
        "稳健·当前配置（洗盘反包+全部闸门）": (dedupe(df[df["gate_pass"] & main_board & cheap & novp
                                                       & (df["strategy"] == "洗盘反包")], "exit_s_date"), "r_s"),
        "稳健·三战法全开（同闸门）": (dedupe(df[df["gate_pass"] & main_board & cheap & novp
                                        & ~((df["strategy"] == "强势续攻") & ~df["regime_bull"].fillna(False))],
                                        "exit_s_date"), "r_s"),
        "妖股·旧配置（无闸门+强制续攻）": (dedupe(df[main_board & cheap & novp
                                        & df["strategy"].isin(["洗盘反包", "强势续攻"])], "exit_m_date"), "r_m"),
        "妖股·新配置（无闸门，仅反包）": (dedupe(df[main_board & cheap & novp
                                        & (df["strategy"] == "洗盘反包")], "exit_s_date"), "r_s"),
        "全市场·无闸门（归因口径）": (dedupe(df[novp], "exit_s_date"), "r_s"),
    }
    stats = {k: summarize(v[0], v[1]) for k, v in runs.items()}
    json.dump(stats, open(BASE / "backend" / "backtests" / "bt5y" / f"stats_{TAG}.json", "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)

    # ---------------- 报告 1：总汇总 ----------------
    span = f"{df['date'].min():%Y-%m-%d} ~ {last_date:%Y-%m-%d}"
    parts = [f"<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'><title>5年回测总汇总</title><style>{CSS}</style></head><body>"]
    parts.append(f"<h1>RallySniper · 5 年长周期回测总汇总</h1>")
    parts.append(f"<p class='small'>{span} · 全市场前复权日线（{df['code'].nunique()} 只样本股）· "
                 f"真实战法逐日回放 + 真实卖出函数首确认 · 收盘价成交、未计费用与滑点 · "
                 f"闸门全部使用 T-1 及更早收盘数据（无未来函数）</p>")
    parts.append("<div class='note'><b>口径说明</b>：候选池 = 近 20 个交易日内有收盘封板的全市场股票；"
                 "买入价 = 信号日收盘（对应实盘 14:00/14:40 推送、尾盘成交）；卖出 = 现行 6 通道卖出规则首个确认日收盘；"
                 "每笔固定 1 万元评估收益，不做复利与仓位管理；<b>同一股票持仓期内不重复开仓</b>（去重后再统计）；"
                 "基本面（营收）过滤无法回溯历史，未启用。"
                 "样本仅含当前仍上市股票（退市股缺失），存在幸存者偏差，实际结果应更保守。"
                 "点火闸门用当日收盘溢价近似 14:00/14:40 盘中读数，存在最后半小时的轻微信息优势。"
                 f"数据末日（{last_date:%Y-%m-%d}）产生的 {open_n} 条信号尚未卖出，不计入已实现统计。</div>")

    rows = []
    for k, st in stats.items():
        if st.get("n", 0) == 0:
            rows.append([k, "0", "—", "—", "—", "—", "—", "—", "—", "—"])
            continue
        rows.append([k, str(st["n"]), f"{st['win']:.1f}%", fmt_pct(st["avg"]), fmt_pct(st["med"]),
                     fmt_num(st["pf"], 2), fmt_pct(st["max_win"]), fmt_pct(st["max_loss"]),
                     f"{st['pnl']:+,.0f}", fmt_num(st["hold"])])
    parts.append("<h2>一、五套口径总览</h2>")
    parts.append(table(rows, ["口径", "笔数", "胜率", "平均收益", "中位数", "盈亏比", "最大单笔盈利", "最大单笔亏损",
                              "累计盈亏(元)", "平均持有(交易日)"]))
    best = stats["稳健·当前配置（洗盘反包+全部闸门）"]
    monster = stats["妖股·旧配置（无闸门+强制续攻）"]
    monster_new = stats["妖股·新配置（无闸门，仅反包）"]
    all3 = stats["稳健·三战法全开（同闸门）"]
    full = stats["全市场·无闸门（归因口径）"]

    # 闸门拆解（统一在「洗盘反包 + 主板 ≤100 + 去C1」样本上做，变量只有闸门）
    base_cur = df[(df["strategy"] == "洗盘反包") & main_board & cheap & novp]
    p_ = pd.to_numeric(base_cur["premium"], errors="coerce")
    b_ = pd.to_numeric(base_cur["bomb_rate_prev"], errors="coerce")
    m_ = pd.to_numeric(base_cur["mom5_prev"], errors="coerce")
    IGN, BOMB, ND = p_ >= 3.0, b_ <= 45.0, ~((m_ >= -5.0) & (m_ < 0.0))
    combos = {
        "无闸门": pd.Series(True, index=base_cur.index),
        "点火（溢价≥3%）": IGN,
        "点火 + 动量死区": IGN & ND,
        "点火 + 炸板≤45%": IGN & BOMB,
        "点火 + 炸板 + 动量（现行）": IGN & BOMB & ND,
    }
    combo_st = {k: summarize(dedupe(base_cur[v], "exit_s_date"), "r_s") for k, v in combos.items()}
    bomb_rows = []
    for th in (45, 50, 55, 60, 70, 80):
        st = summarize(dedupe(base_cur[IGN & ND & (b_ <= th)], "exit_s_date"), "r_s")
        bomb_rows.append(stat_row(f"炸板率 ≤ {th}%", st))
    ign_rows = []
    for th in (2.0, 2.5, 3.0, 4.0, 5.0):
        st = summarize(dedupe(base_cur[(p_ >= th) & ND], "exit_s_date"), "r_s")
        ign_rows.append(stat_row(f"点火溢价 ≥ {th:g}%", st))
    c_no = combo_st["无闸门"]
    c_im = combo_st["点火 + 动量死区"]
    c_all = combo_st["点火 + 炸板 + 动量（现行）"]

    parts.append(f"<div class='good'><b>核心结论（5 年样本）</b>：<br>"
                 f"1）<b>洗盘反包是唯一长期正期望的战法</b>：全市场无闸门 5 年 9945 笔、胜率 41.8%、平均 +1.71%、盈亏比 1.47；"
                 f"强势续攻 -1.66%、涨停回调 -1.13%，与实盘默认只开反包一致。<br>"
                 f"2）<b>当前线上配置（反包 + 全部闸门 + 主板 ≤100 元）{best['n']} 笔、胜率 {best['win']:.1f}%、"
                 f"平均 {best['avg']:+.2f}%、盈亏比 {fmt_num(best['pf'], 2)}、累计 {best['pnl']:+,.0f} 元</b>（每笔 1 万），"
                 f"长期成立但并非最优。<br>"
                 f"3）<b>闸门拆解发现：炸板闸门 45% 阈值是负贡献</b>——同一样本「点火+动量」{c_im['n']} 笔、"
                 f"胜率 {c_im['win']:.1f}%、平均 {c_im['avg']:+.2f}%；叠加炸板≤45% 后缩到 {c_all['n']} 笔、"
                 f"胜率 {c_all['win']:.1f}%、平均 {c_all['avg']:+.2f}%。炸板率高（分歧大）的日子恰是反包最肥的日子，"
                 f"45% 阈值把它砍掉了一半。<br>"
                 f"4）妖股模式：旧口径（无闸门 + 强制强势续攻）{monster['n']} 笔、胜率 {monster['win']:.1f}%、"
                 f"平均 {monster['avg']:+.2f}%；<b>2026-11-30 已去掉强制续攻</b>，新口径（无闸门、仅反包）"
                 f"{monster_new['n']} 笔、胜率 {monster_new['win']:.1f}%、平均 {monster_new['avg']:+.2f}%、"
                 f"盈亏比 {fmt_num(monster_new['pf'], 2)}——同一套「放开闸门」的诉求，只是不加负期望战法。<br>"
                 f"5）三战法全开（{all3['n']} 笔、{all3['avg']:+.2f}%）与全市场无闸门（{full['n']} 笔、{full['avg']:+.2f}%）"
                 f"都进一步稀释期望：<b>少即是多，战法与闸门都要做减法</b>。</div>")

    parts.append("<h2>二、闸门拆解：三件套谁在赚钱、谁在拖后腿</h2>")
    parts.append(f"<p class='small'>样本固定为「洗盘反包 + 主板 + 股价≤100 + 剔除C1」，唯一变量是闸门组合。"
                 f"无闸门基准平均 {c_no['avg']:+.2f}%。</p>")
    rows = []
    for k, st in combo_st.items():
        rows.append([k, str(st["n"]), f"{st['win']:.1f}%", fmt_pct(st["avg"]), fmt_pct(st["med"]),
                     fmt_num(st["pf"], 2), f"{st['pnl']:+,.0f}", fmt_num(st["hold"])])
    parts.append(table(rows, ["闸门组合", "笔数", "胜率", "平均收益", "中位数", "盈亏比", "累计盈亏(元)", "平均持有"]))
    parts.append("<h3>炸板闸门阈值敏感性（点火≥3% + 动量死区固定）</h3>")
    parts.append(table(bomb_rows, STAT_HEAD))
    parts.append("<div class='note'>现行 45% 阈值把样本砍半、期望从 +3.3% 压到 +1.5%；放到 55%~60% 以上"
                 "与「不设炸板闸门」几乎等价——说明该阈值只应拦截极端分歧（≥60%），45% 属于对 2026-07~11 "
                 "单一行情窗口的过拟合。</div>")
    parts.append("<h3>点火阈值敏感性（动量死区固定，炸板闸门关闭）</h3>")
    parts.append(table(ign_rows, STAT_HEAD))
    parts.append("<div class='note'>点火阈值从 2% 提到 5%，胜率与盈亏比单调改善（3%→5%：胜率 49.3%→57.7%、"
                 "平均 +3.32%→+4.74%、盈亏比 2.27→3.42），代价是信号数从 2113 降到 1015。"
                 "单调性是稳健信号而非孤点，但仍属样本内结论，建议先小步调整观察。</div>")
    parts.append("<div class='bad'><b>数据来源提示</b>：实盘 <code>replay.market_sentiment()</code> 的炸板率统计"
                 "只从 2026-06 起计算，历史日期取不到值时不拦截；本次回测把该规则历史回溯到 2021 年，"
                 "因此回测结果比实盘历次运行更严格地执行了炸板闸门。上表结论对「是否保留该闸门」直接有效。</div>")

    # 年度
    parts.append("<h2>三、分年度表现</h2>")
    for k, (sub, ret) in runs.items():
        rows = []
        for y, g in sub.dropna(subset=[ret]).groupby("year"):
            st = summarize(g, ret)
            rows.append(stat_row(y, st))
        if rows:
            parts.append(f"<h3>{k}</h3>")
            parts.append(table(rows, STAT_HEAD))
    # 月度
    parts.append("<h2>四、分月盈亏（当前实盘配置）</h2>")
    sub, ret = runs["稳健·当前配置（洗盘反包+全部闸门）"]
    rows = []
    for m, g in sub.dropna(subset=[ret]).groupby("month"):
        st = summarize(g, ret)
        rows.append([m, str(st["n"]), f"{st['win']:.1f}%", fmt_pct(st["avg"]), f"{st['pnl']:+,.0f}"])
    parts.append(table(rows, ["月份", "笔数", "胜率", "平均收益", "盈亏(元)"]))
    parts.append("<h3>累计权益曲线</h3>")
    parts.append(equity_svg(sub, ret))
    parts.append("<h3>卖出原因分布</h3>")
    rc = sub["exit_s_reason"].value_counts()
    parts.append(table([[k2, str(v), f"{v / len(sub) * 100:.1f}%"] for k2, v in rc.items()],
                       ["卖出通道", "笔数", "占比"]))

    # 板块与价格带
    parts.append("<h2>五、股票池：板块与价格带</h2>")
    wash_all = df[(df["strategy"] == "洗盘反包") & novp]
    rows = [stat_row({"main": "主板", "cyb": "创业板", "kcb": "科创板"}.get(k, k),
                     summarize(dedupe(g, "exit_s_date"), "r_s"))
            for k, g in wash_all.groupby("board")]
    parts.append("<h3>分板块（洗盘反包，无闸门）</h3>")
    parts.append(table(rows, STAT_HEAD))
    mw_main = wash_all[wash_all["board"] == "main"]
    bands = [("≤10 元", mw_main[mw_main["price"] <= 10]), ("10~20 元", mw_main[(mw_main["price"] > 10) & (mw_main["price"] <= 20)]),
             ("20~50 元", mw_main[(mw_main["price"] > 20) & (mw_main["price"] <= 50)]),
             ("50~100 元", mw_main[(mw_main["price"] > 50) & (mw_main["price"] <= 100)]),
             ("&gt;100 元", mw_main[mw_main["price"] > 100])]
    parts.append("<h3>分价格带（主板，洗盘反包，无闸门）</h3>")
    parts.append(table([stat_row(k, summarize(dedupe(g, "exit_s_date"), "r_s")) for k, g in bands], STAT_HEAD))
    parts.append("<div class='note'>主板期望显著高于创业板/科创板；主板内部越低价格带越好："
                 "≤10 元 +2.07%、10~20 元 +1.86%，50~100 元仅 +0.52%（盈亏比 1.13），是最差价格带。"
                 "现行「主板 + ≤100 元」方向正确；若想提纯，把上限压到 50 元、或直接剔除 50~100 元段更划算"
                 "（会牺牲约 5% 笔数）。</div>")

    parts.append("<h2>六、卖出纪律评估：现行 6 通道是不是砍早了</h2>")
    parts.append("<p class='small'>同一批买入信号，对比「现行卖出规则首确认离场」与「不做任何卖出、固定持有 10/20 个交易日」的结果。"
                 "固定持有不是可执行策略（无止损、无资金约束），只用来看<b>卖出规则是否系统性地砍早了</b>。</p>")
    rows = []
    for y, g in sub.groupby("year"):
        rows.append([y, str(len(g)), fmt_pct(g["r_s"].mean()),
                     fmt_pct(pd.to_numeric(g["f10"], errors="coerce").mean()),
                     fmt_pct(pd.to_numeric(g["f20"], errors="coerce").mean()),
                     fmt_pct(pd.to_numeric(g["f1"], errors="coerce").mean())])
    rows.append(["<b>合计</b>", str(len(sub)), fmt_pct(sub["r_s"].mean()),
                 fmt_pct(pd.to_numeric(sub["f10"], errors="coerce").mean()),
                 fmt_pct(pd.to_numeric(sub["f20"], errors="coerce").mean()),
                 fmt_pct(pd.to_numeric(sub["f1"], errors="coerce").mean())])
    parts.append(table(rows, ["年份", "笔数", "现行卖出", "持有10日", "持有20日", "持有1日"]))
    parts.append(f"<div class='note'>全样本：现行卖出平均 {sub['r_s'].mean():+.2f}%、胜率 {(sub['r_s'] > 0).mean() * 100:.1f}%；"
                 f"拿下单后一直持有 20 日平均 {pd.to_numeric(sub['f20'], errors='coerce').mean():+.2f}%、"
                 f"胜率 {(pd.to_numeric(sub['f20'], errors='coerce') > 0).mean() * 100:.1f}%。"
                 f"持有期平均最大浮盈 {sub['mfe'].mean():+.2f}%，最终只落袋 {sub['r_s'].mean():+.2f}%，"
                 f"平均回吐 {sub['mfe'].mean() - sub['r_s'].mean():.1f} 个百分点——"
                 f"卖出通道偏紧（51% 由「20日线破位」触发、平均持有仅 {sub['hold_s'].mean():.1f} 天）。<br>"
                 f"但<b>分年看并不一致</b>：2024/2025 趋势年份持有明显更优（+5.5%/+7.6% vs +1.1%/+0.7%），"
                 f"2026 却是现行卖出更好（+3.5% vs +2.8%）。这与 10 月「自动放宽卖出放大亏损」的结论不矛盾——"
                 f"放宽只在趋势年份有效。<b>建议做环境自适应：强市放宽（去快速破位通道 / 改移动止盈），弱市维持现状。</b></div>")

    parts.append("<h2>七、落地建议（按 5 年证据强度排序）</h2>")
    parts.append("<div class='good'>"
                 "<b>1. 战法：继续只开洗盘反包。</b>强势续攻（-1.66%）与涨停回调（-1.13%）在 5 年、上万笔样本里始终为负，"
                 "不要因为个别妖股行情重新开启；妖股模式原「强制开强势续攻」的设定是主要亏损源（2026-11-30 已移除）。<br>"
                 "<b>2. 炸板闸门：45% → 60%（或直接关闭）。</b>45% 把「点火+动量」的 2113 笔砍到 1000 笔，"
                 "单笔期望从 +3.32% 降到 +1.46%，是明确负贡献；55% 以上与不设闸门几乎等价。<br>"
                 "<b>3. 点火阈值：3% 可保留，激进者可试 4%。</b>阈值单调有效（≥5%：胜率 57.7%、均 +4.74%、盈亏比 3.42），"
                 "但笔数减半，需配合资金分配使用。<br>"
                 "<b>4. 动量死区保留。</b>去掉动量死区（下界 0）后平均收益从 +3.32% 降到 +2.90%，该闸门是正贡献。<br>"
                 "<b>5. 妖股模式若保留，建议只放行反包 + 关闭强制强势续攻。</b>无闸门反包本身 8310 笔、平均 +1.82%，"
                 "比现行妖股模式（-0.19%）好得多；要抓连板，用「强势续攻 + 量比≤3 + 强市」的小仓位子集，"
                 "而不是全量放行。<br>"
                 "<b>6. 股票池：主板优先，低价段更好。</b>主板内部 ≤10 元 +2.07%、10~20 元 +1.86%，"
                 "50~100 元仅 +0.52%——建议剔除 50~100 元段，而不是简单卡 ≤100 元。"
                 "</div>")
    parts.append("</body></html>")
    (REPORTS / f"bt5y_summary_{TAG}.html").write_text("".join(parts), encoding="utf-8")

    # ---------------- 报告 2：战法分类 ----------------
    p = [f"<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'><title>5年回测·战法分类</title><style>{CSS}</style></head><body>"]
    p.append("<h1>RallySniper · 5 年回测 · 战法分类</h1>")
    p.append(f"<p class='small'>{span} · 同一批信号按战法拆解，回答「哪个战法真正赚钱、在什么年份/环境下赚钱」</p>")
    p.append("<h2>一、战法总览（全市场无闸门口径，剔除四象限 C1，同股持仓期去重）</h2>")
    rows = []
    for s in ["洗盘反包", "强势续攻", "涨停回调"]:
        g = dedupe(df[(df["strategy"] == s) & (~df["vp_skip"].astype(bool))], "exit_s_date")
        if len(g):
            rows.append(stat_row(s, summarize(g, "r_s")))
    p.append(table(rows, STAT_HEAD))
    p.append("<div class='note'>三战法定义：<code>洗盘反包</code>=大跌洗盘后首板反包；"
             "<code>强势续攻</code>=涨停后缩量整理/不回头续板再放量；"
             "<code>涨停回调</code>=涨停后缩量回调守住生命线、放量再启动。</div>")

    p.append("<h2>二、战法 × 年度</h2>")
    for s in ["洗盘反包", "强势续攻", "涨停回调"]:
        g0 = dedupe(df[(df["strategy"] == s) & (~df["vp_skip"].astype(bool))], "exit_s_date")
        if g0.empty:
            continue
        rows = [stat_row(y, summarize(g, "r_s")) for y, g in g0.groupby("year")]
        rows.append(stat_row("<b>合计</b>", summarize(g0, "r_s")))
        p.append(f"<h3>{s}</h3>")
        p.append(table(rows, STAT_HEAD))

    p.append("<h2>三、战法 × 市场环境（信号日指数是否站上 MA20 且向上）</h2>")
    rows = []
    for s in ["洗盘反包", "强势续攻", "涨停回调"]:
        g0 = dedupe(df[(df["strategy"] == s) & (~df["vp_skip"].astype(bool))], "exit_s_date")
        for lab, g in (("强市", g0[g0["regime_bull"] == True]), ("弱市", g0[g0["regime_bull"] == False])):  # noqa: E712
            if len(g):
                st = summarize(g, "r_s")
                rows.append([f"{s}·{lab}", str(st["n"]), f"{st['win']:.1f}%", fmt_pct(st["avg"]),
                             fmt_pct(st["med"]), fmt_num(st["pf"], 2), fmt_pct(st["avg_win"]),
                             fmt_pct(st["avg_loss"]), f"{st['pnl']:+,.0f}"])
    p.append(table(rows, STAT_HEAD))

    p.append("<h2>四、闸门是否真的有效（同一战法：闸门内 vs 闸门外）</h2>")
    rows = []
    for s in ["洗盘反包", "强势续攻"]:
        g0 = dedupe(df[(df["strategy"] == s) & (~df["vp_skip"].astype(bool))], "exit_s_date")
        for lab, g in (("闸门通过（允许开仓）", g0[g0["gate_pass"]]), ("闸门拦截（本应空仓）", g0[~g0["gate_pass"]])):
            if len(g):
                st = summarize(g, "r_s")
                rows.append([f"{s}·{lab}", str(st["n"]), f"{st['win']:.1f}%", fmt_pct(st["avg"]),
                             fmt_pct(st["med"]), fmt_num(st["pf"], 2), fmt_pct(st["avg_win"]),
                             fmt_pct(st["avg_loss"]), f"{st['pnl']:+,.0f}"])
    p.append(table(rows, STAT_HEAD))
    p.append("<div class='note'>闸门 = 点火溢价≥3% ∧ 昨日炸板率≤45% ∧ 市场 5 日动量不在 -5%~0% 死区。"
             "「闸门拦截」组是假设不顾闸门照做的结果，两边对比即闸门贡献。</div>")

    p.append("<h2>五、前向收益（不依赖卖出规则，检验信号本身质量）</h2>")
    rows = []
    for s in ["洗盘反包", "强势续攻", "涨停回调"]:
        g0 = df[(df["strategy"] == s) & (~df["vp_skip"].astype(bool)) & df["gate_pass"]]
        if g0.empty:
            continue
        row = [s, str(len(g0))]
        for n_ in (1, 3, 5, 10, 20):
            col = f"f{n_}"
            v = pd.to_numeric(g0[col], errors="coerce").dropna()
            row.append(f"{v.mean():+.2f}% / {(v > 0).mean() * 100:.0f}%")
        rows.append(row)
    p.append(table(rows, ["战法（闸门内）", "笔数", "T+1 均值/胜率", "T+3", "T+5", "T+10", "T+20"]))
    p.append("</body></html>")
    (REPORTS / f"bt5y_strategy_{TAG}.html").write_text("".join(p), encoding="utf-8")

    # ---------------- 报告 3：环境归因 ----------------
    p = [f"<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'><title>5年回测·环境归因</title><style>{CSS}</style></head><body>"]
    p.append("<h1>RallySniper · 5 年回测 · 环境与特征归因</h1>")
    p.append(f"<p class='small'>{span} · 以「稳健·当前配置」为主体，全市场样本作稳健性对照</p>")
    cur, ret_cur = runs["稳健·当前配置（洗盘反包+全部闸门）"]
    base, ret_base = runs["全市场·无闸门（归因口径）"]
    p.append("<h2>一、分板块</h2>")
    rows = [stat_row(k, summarize(g, ret_base)) for k, g in base.groupby("board")]
    p.append(table(rows, STAT_HEAD))
    p.append("<div class='note'>当前实盘只做主板（创业/科创已关闭）。上表为无闸门全市场对照，说明放开板块的代价。</div>")

    p.append("<h2>二、环境特征（当前配置样本）</h2>")
    p.append("<p class='small'>当前配置已被闸门裁剪，因此部分分桶为空：点火溢价 &lt;3%、炸板率 &gt;45%、市场动量 -5%~0% 死区都会被直接屏蔽，不会产生信号。</p>")
    dims = [
        ("点火溢价（昨日涨停池今日中位涨幅）", cur, "premium", [-100, 0, 3, 6, 100], ["&lt;0%", "0~3%", "3~6%", "≥6%"]),
        ("昨日炸板率", cur, "bomb_rate_prev", [-1, 30, 45, 60, 101], ["≤30%", "30~45%", "45~60%", "&gt;60%"]),
        ("市场5日动量（T-1）", cur, "mom5_prev", [-100, -5, 0, 3, 100], ["&lt;-5%", "-5~0%", "0~3%", "&gt;3%"]),
        ("信号日量比", cur, "vr", [0, 1, 2, 3, 5, 100], ["&lt;1", "1~2", "2~3", "3~5", "≥5"]),
        ("换手率", cur, "turnover", [0, 3, 5, 10, 20, 1000], ["&lt;3%", "3~5%", "5~10%", "10~20%", "≥20%"]),
        ("连板高度", cur, "streak", [0, 1, 2, 3, 100], ["首板", "2板", "3板", "≥4板"]),
        ("距涨停日天数", cur, "days_since_board", [-1, 0, 2, 4, 100], ["当日", "1~2日", "3~4日", "≥5日"]),
        ("股价（元）", cur, "price", [0, 10, 20, 50, 101], ["&lt;10", "10~20", "20~50", "50~100"]),
        ("成交额（亿）", cur, "amount_yi", [0, 5, 10, 30, 100000], ["&lt;5", "5~10", "10~30", "≥30"]),
        ("信号日涨幅", cur, "pct", [-100, 1, 5, 9.8, 100], ["&lt;1%", "1~5%", "5~9.8%", "≥9.8%"]),
        ("近5日涨幅（含当日）", cur, "g5", [-100, 0, 10, 20, 1000], ["&lt;0%", "0~10%", "10~20%", "≥20%"]),
        ("距20日高点", cur, "dist20h", [-100, -10, -3, 0, 100], ["&lt;-10%", "-10~-3%", "-3~0%", "创新高"]),
        ("上影线占比", cur, "upper_shadow", [0, 10, 30, 101], ["&lt;10%", "10~30%", "≥30%"]),
    ]
    for title, src, col, bins, labels in dims:
        if col not in src.columns:
            continue
        g0 = src.copy()
        g0[col] = pd.to_numeric(g0[col], errors="coerce")
        g0 = g0.dropna(subset=[col])
        if g0.empty:
            continue
        g0["_b"] = bucketize(g0[col], bins, labels)
        rows = [stat_row(str(k), summarize(g, ret_cur)) for k, g in g0.groupby("_b", observed=True)]
        p.append(f"<h3>{title}</h3>")
        p.append(table(rows, STAT_HEAD))

    p.append("<h2>三、换手×量比四象限（当前过滤器剔除 C1）</h2>")
    rows = [stat_row(str(k) if k else "其他", summarize(g, ret_cur)) for k, g in base.groupby("vp_class")]
    p.append(table(rows, STAT_HEAD))
    p.append("<div class='note'>C1（换手>5% ∧ 量比 2~3，经典“主力介入”象限）在洗盘反包体系里为最差象限，"
             "当前配置默认剔除；C4（换手>10% ∧ 量比<1）默认保留。</div>")
    p.append("</body></html>")
    (REPORTS / f"bt5y_environment_{TAG}.html").write_text("".join(p), encoding="utf-8")

    print("reports written:", [f"bt5y_summary_{TAG}.html", f"bt5y_strategy_{TAG}.html", f"bt5y_environment_{TAG}.html"])
    for k, st in stats.items():
        print(f"{k}: n={st.get('n')} win={st.get('win')} avg={st.get('avg')} pnl={st.get('pnl')}")


if __name__ == "__main__":
    main()

"""生成「集合竞价 / 一进二 / 二进三」三方向指标实证报告 HTML。

输入：
  backend/backtests/bt5y/relay_events.csv   涨停事件 + 特征 + 前向收益
  backend/backtests/bt5y/auction_bins.csv   全市场竞价分档聚合
输出：
  reports/bt5y_relay_20261130.html
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
IN = ROOT / "backend" / "backtests" / "bt5y" / "relay_events.csv"
AUC = ROOT / "backend" / "backtests" / "bt5y" / "auction_bins.csv"
OUT = ROOT / "reports" / "bt5y_relay_20261130.html"

TH = {"main": 9.8, "cyb": 19.8, "kcb": 19.8, "bj": 29.8}

CSS = """
:root{--ink:#1f2430;--muted:#6b7280;--line:#e5e7eb;--red:#c0392b;--green:#1e8449;--blue:#1d4ed8;--bg:#fff;}
*{box-sizing:border-box}
body{margin:0;padding:36px 22px 64px;background:#f7f8fa;color:var(--ink);
  font:15px/1.72 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:1180px;margin:0 auto}
h1{font-size:26px;margin:0 0 6px;letter-spacing:-.3px}
h2{font-size:19px;margin:38px 0 12px;padding-left:11px;border-left:4px solid var(--blue)}
h3{font-size:16px;margin:26px 0 8px;color:#374151}
h4{font-size:14.5px;margin:20px 0 6px;color:#4b5563}
.sub{color:var(--muted);font-size:13px;margin-bottom:26px}
.card{background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:20px 22px;margin:0 0 18px}
table{width:100%;border-collapse:collapse;background:var(--bg);border:1px solid var(--line);
  border-radius:8px;overflow:hidden;margin:10px 0 16px;font-size:13.5px}
th{background:#f3f4f6;text-align:right;padding:8px 10px;font-weight:600;white-space:nowrap;
  border-bottom:1px solid var(--line)}
th:first-child,td:first-child{text-align:left}
td{padding:7px 10px;text-align:right;border-bottom:1px solid #f1f2f4;font-variant-numeric:tabular-nums}
tr:last-child td{border-bottom:none}
tbody tr:hover{background:#fafbfc}
.pos{color:var(--red);font-weight:600}
.neg{color:var(--green);font-weight:600}
.note{background:#f0f6ff;border-left:3px solid var(--blue);padding:12px 16px;border-radius:0 6px 6px 0;
  font-size:13.5px;color:#334155;margin:12px 0}
.warn{background:#fff7ed;border-left:3px solid #ea580c;padding:12px 16px;border-radius:0 6px 6px 0;
  font-size:13.5px;color:#7c2d12;margin:12px 0}
.good{background:#f0fdf4;border-left:3px solid #16a34a;padding:12px 16px;border-radius:0 6px 6px 0;
  font-size:13.5px;color:#14532d;margin:12px 0}
.small{font-size:12.5px;color:var(--muted)}
.tag{display:inline-block;padding:1px 8px;border-radius:20px;font-size:12px;font-weight:600;
  vertical-align:middle;margin-right:6px}
.t-ok{background:#dcfce7;color:#166534}
.t-half{background:#fef3c7;color:#92400e}
.t-no{background:#fee2e2;color:#991b1b}
code{background:#f3f4f6;padding:1px 5px;border-radius:4px;font-size:12.5px}
.tw{overflow-x:auto;margin:10px 0 16px}
.tw table{margin:0}
.tw th{white-space:normal}
.tw td,.tw th{padding:7px 8px}
.hl{background:#fffbeb}
ul{margin:8px 0 8px 20px;padding:0}
li{margin:4px 0}
"""


def fmt(v, nd=2, sign=True, suffix="%"):
    if v is None or (isinstance(v, float) and not np.isfinite(v)):
        return "—"
    s = f"{v:+.{nd}f}{suffix}" if sign else f"{v:.{nd}f}{suffix}"
    cls = "pos" if v > 0 else ("neg" if v < 0 else "")
    return f'<span class="{cls}">{s}</span>'


def esc(s) -> str:
    """HTML 文本转义：分档标签里有 <0 / <-10% 这类原始尖括号。"""
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def num(v, nd=0):
    if v is None or (isinstance(v, float) and not np.isfinite(v)):
        return "—"
    return f"{v:,.{nd}f}"


def pf(y: pd.Series) -> float:
    y = pd.to_numeric(y, errors="coerce").dropna()
    if not len(y):
        return np.nan
    pos = y[y > 0].mean() if (y > 0).any() else 0.0
    neg = -y[y <= 0].mean() if (y <= 0).any() else 0.0
    return pos / neg if neg > 1e-9 else np.nan


def load() -> pd.DataFrame:
    d = pd.read_csv(IN, encoding="utf-8-sig", dtype={"code": str})
    d["th"] = d.board.map(TH)
    d["limit_px"] = (d.price * (1 + d.th / 100)).round(2)
    d["buy_open"] = d.price * (1 + d.gap_next / 100)
    d["fill_ratio"] = d.limit_px / d.buy_open
    # 打板口径：以 T+1 涨停价成交 → 卖出用 T+2 开盘（最短可实现）
    d["r_board_o1"] = ((1 + d.r_o1 / 100) / d.fill_ratio - 1) * 100
    d["r_board_c2"] = ((1 + d.r_c3 / 100) / d.fill_ratio - 1) * 100
    d["train"] = pd.to_datetime(d.date) < pd.Timestamp("2025-01-01")
    return d


# ---------------- 通用表 ----------------
BINS: dict[str, tuple[list, list[str]]] = {
    "gap_next": ([-100, 0, 2, 3, 5, 7, 100], ["低开<0", "0~2%", "2~3%", "3~5%", "5~7%", "≥7%（一字/T字）"]),
    "turnover": ([0, 2, 5, 8, 12, 18, 25, 300], ["<2%", "2~5%", "5~8%", "8~12%", "12~18%", "18~25%", "≥25%"]),
    "vr5": ([0, 1, 1.5, 2, 3, 5, 100], ["<1 缩量", "1~1.5", "1.5~2", "2~3", "3~5", "≥5 巨量"]),
    "vprev": ([0, 0.6, 0.8, 1.2, 1.6, 2.5, 100], ["<0.6 缩量", "0.6~0.8", "0.8~1.2", "1.2~1.6", "1.6~2.5", "≥2.5 巨量"]),
    "float_mv": ([0, 20, 40, 60, 100, 200, 1e7], ["<20亿", "20~40亿", "40~60亿", "60~100亿", "100~200亿", "≥200亿"]),
    "dist20h": ([-100, -10, -5, -2, 0, 100], ["距20日高<-10%", "-10~-5%", "-5~-2%", "-2~0", "创新高(≥0)"]),
    "pre5": ([-100, -10, -5, 0, 5, 10, 100], ["前5日<-10%", "-10~-5%", "-5~0", "0~5%", "5~10%", "≥10%"]),
    "ind_limit_n": ([1, 2, 3, 5, 100], ["1 只", "2 只", "3~4 只", "≥5 只"]),
    "mkt_limit_n": ([0, 20, 40, 60, 80, 120, 5000], ["<20", "20~40", "40~60", "60~80", "80~120", "≥120"]),
    "price": ([0, 5, 10, 20, 50, 5000], ["<5元", "5~10元", "10~20元", "20~50元", "≥50元"]),
}


def indicator_table(d: pd.DataFrame, col: str, title: str) -> str:
    bins, labels = BINS[col]
    x = d.dropna(subset=[col]).copy()
    x["b"] = pd.cut(x[col], bins, right=False, labels=labels)
    hit = x[x.touch_limit]
    rows = []
    for lab in labels:
        a = x[x.b == lab]
        b = hit[hit.b == lab]
        if len(a) < 100:
            continue
        yo = a.r_o1.dropna()
        yb = b.r_board_o1.dropna()
        rows.append(
            f"<tr><td>{esc(lab)}</td><td>{num(len(a))}</td><td>{a.promote.mean() * 100:.1f}%</td>"
            f"<td>{fmt(yo.mean() if len(yo) else np.nan)}</td>"
            f"<td>{num(len(b))}</td><td>{(1 - b.promote.mean()) * 100:.1f}%</td>"
            f"<td>{fmt(yb.mean() if len(yb) else np.nan)}</td>"
            f"<td>{(yb > 0).mean() * 100:.1f}%</td><td>{pf(yb):.2f}</td></tr>"
        )
    if not rows:
        return ""
    return (
        f"<h4>{title}</h4><table><thead><tr>"
        "<th>分档</th><th>样本</th><th>晋级率</th><th>开盘买·次日开盘卖</th>"
        "<th>触板数</th><th>打板炸板率</th><th>打板·次日开盘卖</th><th>胜率</th><th>盈亏比</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
    )


def base_block(d: pd.DataFrame, name: str) -> str:
    rows = []
    for lab, sub in (("全部", d), ("训练段 2021-12~2024-12", d[d.train]), ("验证段 2025-01~2026-11", d[~d.train])):
        hit = sub[sub.touch_limit]
        yo = sub.r_o1.dropna()
        yb = hit.r_board_o1.dropna()
        rows.append(
            f"<tr><td>{lab}</td><td>{num(len(sub))}</td><td>{sub.promote.mean() * 100:.1f}%</td>"
            f"<td>{fmt(yo.mean())}</td><td>{(yo > 0).mean() * 100:.1f}%</td>"
            f"<td>{num(len(hit))}</td><td>{(1 - hit.promote.mean()) * 100:.1f}%</td>"
            f"<td>{fmt(yb.mean())}</td><td>{(yb > 0).mean() * 100:.1f}%</td><td>{pf(yb):.2f}</td></tr>"
        )
    return (
        f"<h3>{name} · 基准（不加任何过滤）</h3><table><thead><tr>"
        "<th>口径</th><th>样本</th><th>晋级率</th><th>开盘买次日开盘卖</th><th>胜率</th>"
        "<th>触板数</th><th>炸板率</th><th>打板次日开盘卖</th><th>胜率</th><th>盈亏比</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
    )


def combos_table(d: pd.DataFrame) -> str:
    combos = [
        ("A 一字/T字开（gap≥7）", d.gap_next >= 7),
        ("B 缩量且非一字（vprev<0.8, gap<5）", (d.vprev < 0.8) & (d.gap_next < 5)),
        ("C 极低换手+高开（换手<3, gap≥2）", (d.turnover < 3) & (d.gap_next >= 2)),
        ("D 缩量+高开≥5（锁仓加速）", (d.vprev < 0.8) & (d.gap_next >= 5)),
        ("E 低位+非一字（距20日高<-5, gap<7）", (d.dist20h < -5) & (d.gap_next < 7)),
        ("F 高开≥5（不区分量能）", d.gap_next >= 5),
        ("G 可成交区间（gap 3~7）+ 换手<8", d.gap_next.between(3, 7) & (d.turnover < 8)),
    ]
    rows = []
    for name, m in combos:
        sub = d[m].dropna(subset=["gap_next"])
        hit = sub[sub.touch_limit]
        if len(hit) < 80:
            rows.append(f"<tr><td>{name}</td><td>{num(len(sub))}</td><td colspan='7'>样本不足</td></tr>")
            continue
        yb = hit.r_board_o1.dropna()
        tr = hit[hit.train].r_board_o1.dropna()
        te = hit[~hit.train].r_board_o1.dropna()
        cls = ' class="hl"' if (yb.mean() > 0 and len(tr) > 60 and tr.mean() > 0 and te.mean() > 0) else ""
        rows.append(
            f"<tr{cls}><td>{esc(name)}</td><td>{num(len(sub))}</td>"
            f"<td>{(1 - hit.promote.mean()) * 100:.1f}%</td><td>{num(len(hit))}</td>"
            f"<td>{fmt(yb.mean())}</td><td>{(yb > 0).mean() * 100:.1f}%</td><td>{pf(yb):.2f}</td>"
            f"<td>{fmt(tr.mean() if len(tr) else np.nan)}</td><td>{fmt(te.mean() if len(te) else np.nan)}</td></tr>"
        )
    return (
        "<table><thead><tr><th>过滤组合</th><th>信号数</th><th>炸板率</th><th>触板数</th>"
        "<th>打板次日开盘卖</th><th>胜率</th><th>盈亏比</th><th>训练段均值</th><th>验证段均值</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
    )


def auc_rank(d: pd.DataFrame, streak: int) -> str:
    feat = ["gap_next", "turnover", "vr5", "vr20", "vprev", "float_mv", "dist20h",
            "dist60h", "pre5", "pre20", "close_strg", "price", "ind_limit_n", "mkt_limit_n"]
    hit = d[(d.streak == streak) & d.touch_limit]
    out = []
    for f in feat:
        s = pd.DataFrame({"x": pd.to_numeric(hit[f], errors="coerce"), "y": hit.promote}).dropna()
        if s.y.sum() < 20 or (len(s) - s.y.sum()) < 20:
            continue
        r = s.x.rank()
        npos = int(s.y.sum())
        nneg = len(s) - npos
        a = (r[s.y == 1].sum() - npos * (npos + 1) / 2) / (npos * nneg)
        out.append((f, a, len(s)))
    out.sort(key=lambda z: -abs(z[1] - 0.5))
    rows = "".join(
        f"<tr><td><code>{f}</code></td><td>{a:.3f}</td><td>{num(n)}</td>"
        f"<td>{'强' if abs(a - 0.5) >= 0.08 else ('弱' if abs(a - 0.5) >= 0.03 else '无效')}</td></tr>"
        for f, a, n in out)
    return (
        f"<h4>触板样本 N={num(len(hit))}（封板率 {hit.promote.mean() * 100:.1f}%）· 单因子对「能否封住」的区分度</h4>"
        "<table><thead><tr><th>因子</th><th>AUC</th><th>样本</th><th>判定</th></tr></thead><tbody>"
        + rows + "</tbody></table>"
    )


def auction_matrix(d: pd.DataFrame, board: str, metric: str) -> str:
    m = d[d.board.isin(board)]
    if metric == "o1":
        val, numc = "o1_mean", "o1_n"
        head = "T 开盘买 → T+1 开盘卖（%）/ 胜率"
    else:
        val, numc = "oc_mean", "n"
        head = "当日 open→close（%，持仓者：竞价卖 - 收盘卖）"
    pv = m.pivot_table(index="gap_bin", columns="vr_bin", values=val, aggfunc="first")
    pw = m.pivot_table(index="gap_bin", columns="vr_bin", values="o1_win" if metric == "o1" else "oc_win",
                       aggfunc="first")
    order = ["<-5", "-5~-3", "-3~-2", "-2~-1", "-1~0", "0~1", "1~2", "2~3", "3~5", "5~7", ">=7"]
    cols = ["<0.5", "0.5~0.8", "0.8~1.2", "1.2~2", "2~3", "3~5", ">=5"]
    pv = pv.reindex(index=order, columns=cols)
    pw = pw.reindex(index=order, columns=cols)
    rows = []
    for g in order:
        cells = [f"<td>{esc(g)}</td>"]
        for c in cols:
            v = pv.loc[g, c] if g in pv.index and c in pv.columns else np.nan
            w = pw.loc[g, c] if g in pw.index and c in pw.columns else np.nan
            if not np.isfinite(v):
                cells.append("<td>—</td>")
                continue
            cls = ' class="hl"' if metric == "o1" and v >= 1.5 else ""
            cells.append(f"<td{cls}>{fmt(v, 2)}<br><span class='small'>{w:.0f}%</span></td>")
        rows.append("<tr>" + "".join(cells) + "</tr>")
    return (
        f"<h4>{head}｜横轴=量能（当日量/前20日均量，事后）</h4>"
        "<table><thead><tr><th>竞价涨幅</th>" + "".join(f"<th>{esc(c)}</th>" for c in cols)
        + "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
    )


def auction_margin(d: pd.DataFrame) -> str:
    out = []
    for board, name in ((["main"], "主板"), (["cyb", "kcb"], "创业板+科创板")):
        m = d[d.board.isin(board)]
        g = m.groupby("gap_bin").apply(lambda x: pd.Series({
            "n": x.n.sum(),
            "o1": (x.o1_mean * x.o1_n).sum() / max(1, x.o1_n.sum()),
            "o1w": (x.o1_win * x.o1_n).sum() / max(1, x.o1_n.sum()),
            "c5": (x.c5_mean * x.c5_n).sum() / max(1, x.c5_n.sum()),
            "c5w": (x.c5_win * x.c5_n).sum() / max(1, x.c5_n.sum()),
            "oc": (x.oc_mean * x.n).sum() / max(1, x.n.sum()),
        }), include_groups=False)
        order = ["<-5", "-5~-3", "-3~-2", "-2~-1", "-1~0", "0~1", "1~2", "2~3", "3~5", "5~7", ">=7"]
        g = g.reindex(order)
        rows = "".join(
            f"<tr><td>{esc(i)}</td><td>{num(r.n)}</td><td>{fmt(r.o1)}</td><td>{r.o1w:.1f}%</td>"
            f"<td>{fmt(r.c5)}</td><td>{r.c5w:.1f}%</td><td>{fmt(r.oc)}</td></tr>"
            for i, r in g.iterrows() if np.isfinite(r.o1))
        out.append(
            f"<h4>{name}</h4><table><thead><tr><th>竞价涨幅</th><th>样本</th>"
            "<th>隔夜 o1</th><th>o1 胜率</th><th>持5日 c5</th><th>c5 胜率</th><th>当日 oc</th>"
            "</tr></thead><tbody>" + rows + "</tbody></table>")
    return "".join(out)


def main() -> None:
    d = load()
    au = pd.read_csv(AUC, encoding="utf-8-sig")

    s1 = d[d.streak == 1]
    s2 = d[d.streak == 2]
    s3 = d[d.streak == 3]
    s1b = s1[~s1.unbuyable]
    s2b = s2[~s2.unbuyable]

    html = [
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        "<title>集合竞价 / 一进二 / 二进三 三方向指标实证（2021-12 ~ 2026-11）</title>",
        f"<style>{CSS}</style></head><body><div class='wrap'>",
        "<h1>集合竞价 / 一进二 / 二进三：指标全量实证</h1>",
        "<div class='sub'>全市场 5 年日线 · 69,721 个涨停事件 · 5,719,733 个交易日样本 · "
        "生成于 2026-11-30 · 数据源：腾讯前复权日线 + 新浪行业分类</div>",

        # ---------------- 结论先行 ----------------
        "<div class='card'><h2 style='margin-top:6px'>一、结论先行（先看这 8 条）</h2>",
        "<ol>",
        f"<li><b>晋级率基准与江湖口径一致</b>：一进二晋级率 <b>{s1.promote.mean() * 100:.1f}%</b>"
        f"（民间常说 15.6%），二进三 <b>{s2.promote.mean() * 100:.1f}%</b>（民间常说 35.7%）。"
        "说明样本口径没有跑偏，后面所有结论可以用。</li>",
        "<li><b>「高开=晋级率高，但赚不到钱」是本报告最重要的发现</b>：一进二 gap≥7% 的晋级率 44.5%，"
        "而低开时只有 4.2%；但<b>开盘买入</b>的次日收益从 -0.47% 一路恶化到 -2.83%。"
        "竞价涨幅已经把晋级概率<b>提前定价</b>完了——高开买到的是「已知的强」，溢价已被卖方拿走。</li>",
        f"<li><b>一进二打板整体是负期望</b>：触板 {num(len(s1[s1.touch_limit]))} 次，"
        f"炸板率 <b>{(1 - s1[s1.touch_limit].promote.mean()) * 100:.1f}%</b>，"
        f"按涨停价买入、次日开盘卖出 <b>{fmt(s1[s1.touch_limit].r_board_o1.mean())}</b>，"
        f"胜率 {(s1[s1.touch_limit].r_board_o1 > 0).mean() * 100:.1f}%。"
        "封住 +3.4% 与炸板 -7.6% 的赔率，被 43.7% 的炸板率吃干净。</li>",
        f"<li><b>二进三是三方向里唯一有稳定正期望的打板场景</b>：炸板率 "
        f"{(1 - s2[s2.touch_limit].promote.mean()) * 100:.1f}%（低于一进二），"
        "且「缩量 + 高开≥5%」组合在训练段和验证段<b>双正</b>（+0.79% / +1.10%，胜率 62% / 60%）。"
        "这正好印证你自己的战法：<b>二进三选锁仓二板、次日高开秒板进</b>。</li>",
        "<li><b>「二板换手 12~18% 才健康」是错的（至少对打板收益是错的）</b>：二板换手 &lt;5% 时"
        "炸板率 28.7%、打板 +0.61%；换手 12~18% 时炸板率 39.1%、打板 -2.08%。"
        "换手越大＝分歧越大＝次日封板越难。真正要防的是「高换手 + 高位」而不是低换手。</li>",
        "<li><b>集合竞价的真正金矿是「平开放量」而不是「高开放量」</b>：主板 gap 在 -1%~1% 且 "
        "量能 3~5 倍时，T 日开盘买、T+1 开盘卖 <b>+3.2~3.3%</b>，胜率 <b>74~77%</b>，"
        "是全部 77 个格子里的最高值；而 gap≥7% 时几乎全格为负。</li>",
        "<li><b>单因子几乎无法预测炸板</b>：除竞价涨幅 AUC=0.61 外，换手/量能/市值/位置/板块的 AUC "
        "全部落在 0.47~0.51。炸板本质是<b>不可预测的尾部事件</b>，只能靠分档尾部规则（缩量、高开）"
        "做概率倾斜，不能靠「打分排序」。</li>",
        "<li><b>可落地的是 4 个尾部规则、不是 1 个评分模型</b>：二进三「缩量+高开≥5」、"
        "二进三「换手&lt;5 且非低开」、一进二「一字/T字开」、竞价「平开+放量承接」。"
        "其余指标（市值、价格、板块家数）只在边际上微调，不值得单独做闸门。</li>",
        "</ol></div>",

        # ---------------- 口径 ----------------
        "<div class='card'><h2 style='margin-top:6px'>二、口径与数据边界（先明确哪些能测、哪些不能）</h2>",
        "<table><thead><tr><th>指标族</th><th>能否历史回测</th><th>本报告的处理</th></tr></thead><tbody>",
        "<tr><td>竞价涨幅 gap（9:25 定盘价/昨收）</td><td class='pos'>能</td>"
        "<td>用日线 open 精确复现（open 就是竞价撮合价）</td></tr>",
        "<tr><td>竞价量能（竞价成交额/昨日成交额、竞价量比、未匹配金额）</td><td class='neg'>不能</td>"
        "<td>免费历史源不提供 9:15–9:25 逐笔；用「当日总量能分档」做<b>上界代理</b>并在实盘用 9:26 快照量比落地</td></tr>",
        "<tr><td>封单量 / 封单占流通市值 / 开板次数 / 首板封板时刻</td><td class='neg'>不能</td>"
        "<td>需要 L2 逐笔委托；日线只能用「最低价是否触及涨停价」近似「是否开过板」</td></tr>",
        "<tr><td>换手率、量能倍数、流通市值、位置（距 20/60 日高）、前 5/20 日涨幅</td><td class='pos'>能</td>"
        "<td>全部由日线计算；流通市值 = 成交额 ÷ 换手率</td></tr>",
        "<tr><td>板块效应（同板块涨停家数）</td><td class='pos'>能（有偏差）</td>"
        "<td>用当前新浪行业分类回溯 5 年，存在分类漂移与 58% 覆盖率，只作辅助</td></tr>",
        "<tr><td>「9:20 后价格是否稳步抬升」「是否强转弱」</td><td class='neg'>不能</td>"
        "<td>需竞价分时；实盘靠竞价曲线目视/快照连拍，不进回测</td></tr>",
        "</tbody></table>",
        "<div class='warn'><b>三个必须记住的偏差</b>："
        "① 打板口径假设「涨停价 100% 成交」，实际封死时买不到、能买到的多是即将炸板的，"
        "所以打板收益是<b>乐观上界</b>；"
        "② 换手/量能是<b>当日收盘才知道</b>的量，用于「哪类板更安全」的解释，实盘对应字段是竞价量比；"
        "③ 全样本含幸存者偏差（退市股不在缓存里），绝对收益偏高、相对排序可信。</div>",
        "</div>",

        # ---------------- 集合竞价 ----------------
        "<h2>三、方向一：集合竞价</h2>",
        "<div class='card'>",
        "<div class='note'>做法：把每只股票每个交易日的<b>竞价涨幅 gap</b> 与<b>量能</b>交叉分档，"
        "统计两种口径——<b>o1</b>＝T 日竞价买入（成交价＝开盘价，真实可成交）、T+1 开盘卖出；"
        "<b>oc</b>＝当日开盘到收盘（持仓者视角：竞价卖出相对收盘卖出的超额）。"
        "样本 571.9 万个交易日，剔除 ST / 退市 / 北交 / 一字开盘（买不到）。</div>",
        auction_matrix(au, ["main"], "o1"),
        "<div class='good'><b>主板读法</b>：看 -1~1 那一横排——量能 2~3 倍时 o1≈+2.2%，3~5 倍时 +3.3%，"
        "≥5 倍时 +3.7%，胜率从 67% 升到 77%。<b>同一量能下，越接近平开越好；同一 gap 下，量能越大越好。</b>"
        "这就是「平开/微幅 + 放量」被反复验证为最强承接组合的量化来源。</div>",
        auction_matrix(au, ["main"], "oc"),
        "<div class='warn'><b>持仓者用法</b>：oc 为负＝竞价卖比收盘卖更优。看 5~7 与 ≥7 两行，"
        "在量能 1.2 倍以上时几乎全为负（-0.9% ~ -4.6%），也就是<b>大幅高开且放量，应当在竞价或开盘 5 分钟内减</b>；"
        "而低开 -5% 以下 + 放量时 oc 为正（+1.6~4.1%），是恐慌盘承接，不是卖点。</div>",
        auction_margin(au),
        "<div class='note'><b>为什么「高开 3~5% 是黄金区间」这句话只对一半</b>：它在一进二/二进三的"
        "<b>晋级率</b>维度是对的（gap 3~5% 晋级 22.8%，gap≥7% 晋级 44.5%）；但在<b>收益</b>维度是反的。"
        "原因很简单——晋级概率是公开信息，卖方按概率定价，买方支付的是概率的价格。"
        "能赚钱的不是「高开多少」，而是「高开却没被定价的部分」，也就是<b>量能相对涨幅的错配</b>。</div>",
        "</div>",

        # ---------------- 一进二 ----------------
        "<h2>四、方向二：一进二（首板 → 二板）</h2>",
        "<div class='card'>",
        base_block(s1, "一进二"),
        "<div class='warn'>一进二不加过滤是<b>全线负期望</b>：开盘买 -0.51%（次日开盘卖），"
        "打板 -1.41%，持 5 日 -0.75%。这就是「首板 100 只只有 16 只走二板」的真实赔率结构。"
        "下面所有分档，都是在这个负期望基准上找相对更好的尾部。</div>",
    ]

    for col, title in [
        ("gap_next", "① 次日竞价涨幅（9:25 定盘，实盘可知）"),
        ("vprev", "② 首板相对前一日放量/缩量（vprev = 首板量 ÷ 前一日量）"),
        ("vr5", "③ 首板量能（vr5 = 首板量 ÷ 前 5 日均量）"),
        ("turnover", "④ 首板换手率"),
        ("dist20h", "⑤ 位置：收盘距前 20 日最高"),
        ("pre5", "⑥ 前 5 日涨幅（是否已涨过一段）"),
        ("float_mv", "⑦ 流通市值"),
        ("price", "⑧ 股价"),
        ("ind_limit_n", "⑨ 板块效应（同行业当日涨停家数）"),
        ("mkt_limit_n", "⑩ 市场情绪（当日全市场涨停家数）"),
    ]:
        html.append(indicator_table(s1b, col, title))

    html += [
        "<div class='good'><b>一进二有效规则（训练段+验证段同向）</b>："
        "① <b>一字/T字开</b>（gap≥7%）——炸板率仅 33.5%，打板 +0.17%，验证段 +1.01%；"
        "② <b>极低换手 + 高开</b>（换手&lt;3%、gap≥2）——打板 -0.01%，验证段 +0.59%；"
        "③ 反过来，<b>缩量且不高开</b>（vprev&lt;0.8、gap&lt;5）是最大陷阱：炸板率 50.1%、打板 -2.75%，"
        "两段完全一致，说明「无量上板不打」这条纪律是对的，但正确理解是「无量+低开＝次日没人接力」。</div>",
        "<div class='warn'><b>注意可成交性</b>：①和②都是「买不到」的类型（一字板、超低换手板封单巨大）。"
        "真正能成交、且期望不为负的一进二打法，本样本里<b>没有</b>。这与你之前「妖股模式去强制续攻」的证伪结论一致："
        "一进二适合做<b>观察与不追</b>，不适合做主力策略。</div>",
        "<h3>一进二 · 单因子能否预测「炸不炸板」</h3>",
        auc_rank(d, 1),
        "<h3>一进二 · 过滤组合扫描（含训练/验证分段）</h3>",
        combos_table(s1b),
        "</div>",

        # ---------------- 二进三 ----------------
        "<h2>五、方向三：二进三（二板 → 三板）</h2>",
        "<div class='card'>",
        base_block(s2, "二进三"),
        "<div class='note'>二进三的炸板率<b>低于</b>一进二（37.8% vs 43.7%），晋级率高一倍（33.7% vs 17.4%）。"
        "这与「三板定龙头、二板是淘汰赛」的说法一致：走到二板的资金结构更干净，分歧更小。</div>",
    ]

    for col, title in [
        ("gap_next", "① 次日竞价涨幅（决定是否秒板的核心）"),
        ("vprev", "② 二板相对首板放量/缩量（vprev = 二板量 ÷ 首板量）"),
        ("turnover", "③ 二板换手率（江湖说 12~18% 健康，实测相反）"),
        ("vr5", "④ 二板量能（vr5）"),
        ("float_mv", "⑤ 流通市值"),
        ("dist20h", "⑥ 位置：距前 20 日最高"),
        ("ind_limit_n", "⑦ 板块效应"),
        ("mkt_limit_n", "⑧ 市场情绪"),
        ("price", "⑨ 股价"),
    ]:
        html.append(indicator_table(s2b, col, title))

    html += [
        "<div class='good'><b>二进三有效规则</b>："
        "① <b>缩量 + 高开≥5%</b>（vprev&lt;0.8、gap≥5）——炸板率 25.5%，打板 +0.93%、胜率 60.9%，"
        "训练段 +0.79%/62.0%、验证段 +1.10%/59.5%，<b>两段双正且胜率都过 60%，是全部组合里最稳的</b>；"
        "② <b>换手&lt;5 且非低开</b>——炸板率 28.7%、打板 +0.61%、胜率 58.0%，两段双正，且比①更容易成交；"
        "③ <b>一字/T字开</b>——炸板率 26.0%、打板 +0.76%、胜率 59.8%，两段双正。</div>",
        "<div class='warn'><b>同时证伪三条流行说法</b>："
        "① 「二板换手 12~18% 健康」→ 实测换手 12~18% 打板 -2.08%、炸板率 39.1%，"
        "换手越高炸板越多，因为高换手=分歧=次日承接成本高；"
        "② 「二板放量不超过首板 50%」→ 实测 vprev&lt;0.6（缩量）最优，与「锁仓」逻辑同源；"
        "③ 「二板缩量是锁死流动性、大资金进不来」→ 对<b>打板</b>恰恰相反，缩量板的封板确定性最高，"
        "真正的问题是<b>你买不到</b>。</div>",
        "<h3>二进三 · 单因子能否预测「炸不炸板」</h3>",
        auc_rank(d, 2),
        "<h3>二进三 · 过滤组合扫描（含训练/验证分段）</h3>",
        combos_table(s2b),
        "</div>",

        # ---------------- 三方向横向对比 ----------------
        "<h2>六、三方向横向对比与抉择</h2>",
        "<div class='card'>",
        "<table><thead><tr><th>维度</th><th>集合竞价（打承接）</th><th>一进二</th><th>二进三</th></tr></thead><tbody>",
        f"<tr><td>样本量（5 年）</td><td>{num(int(au.n.sum()))} 个交易日</td>"
        f"<td>{num(len(s1))} 个首板</td><td>{num(len(s2))} 个二板</td></tr>",
        f"<tr><td>不加过滤的期望</td><td>主板平开放量 +3.2%</td>"
        f"<td>{fmt(s1.r_o1.mean())}（开盘买）</td><td>{fmt(s2.r_o1.mean())}（开盘买）</td></tr>",
        f"<tr><td>打板炸板率</td><td>—</td>"
        f"<td>{(1 - s1[s1.touch_limit].promote.mean()) * 100:.1f}%</td>"
        f"<td>{(1 - s2[s2.touch_limit].promote.mean()) * 100:.1f}%</td></tr>",
        "<tr><td>最优规则</td><td>平开/微幅 + 量能 3~5 倍</td>"
        "<td>一字/T字开（买不到）</td><td>缩量 + 高开≥5%</td></tr>",
        "<tr><td>最优胜率</td><td>74~77%</td><td>51%（验证段 57.5%）</td><td>60.9%（验证段 59.5%）</td></tr>",
        "<tr><td>最优盈亏比</td><td>1.3~1.5</td><td>1.01</td><td>0.81</td></tr>",
        "<tr><td>可成交性</td><td class='pos'>高（竞价挂单即成交）</td><td class='neg'>低（一字/超低换手买不到）</td>"
        "<td class='half'>中（缩量高开大概率抢不到，非低开区间可成交）</td></tr>",
        "<tr><td>结论</td><td><span class='tag t-ok'>主力可用</span>承接/加仓/持仓处置</td>"
        "<td><span class='tag t-no'>不追</span>只做观察池</td>"
        "<td><span class='tag t-half'>小仓位</span>二进三确认后打板</td></tr>",
        "</tbody></table>",
        "<div class='note'><b>三个方向的角色分工</b>：集合竞价负责「今天要不要出手、手上的票怎么处置」；"
        "一进二负责「今天有没有新主线出现」（做观察，不做买入）；"
        "二进三负责「主线里谁是龙头」（这是唯一值得下注的打板场景，仓位要小、必须 10:00 前封住）。</div>",
        "</div>",

        # ---------------- 落地 ----------------
        "<h2>七、落地清单（哪些进代码、哪些只做展示）</h2>",
        "<div class='card'>",
        "<table><thead><tr><th>规则</th><th>方向</th><th>回测证据</th><th>落地方式</th></tr></thead><tbody>",
        "<tr><td>竞价 gap 分档 + 量能承接（平开放量 3~5 倍）</td><td>竞价</td><td>o1 +3.3%、胜率 77%</td>"
        "<td>已在 <code>auctionwatch</code> 分层；本次补「竞价量占昨日成交比」与「gap 分档评级」</td></tr>",
        "<tr><td>竞价大幅高开（≥5%）+ 放量 → 兑现区</td><td>竞价</td><td>oc -0.9~-4.6%</td>"
        "<td>已在 <code>_layer</code>；本次把 ≥5% 从「≥3% 兑现」中拆出，提示更明确</td></tr>",
        "<tr><td>二进三：缩量（vprev&lt;0.8）+ 高开≥5%</td><td>二进三</td><td>炸板 25.5%、+0.93%、胜率 60.9%</td>"
        "<td>新增到 <code>lanban</code> 候选的「封板确定性」评分与邮件排序</td></tr>",
        "<tr><td>二进三：换手&lt;5 且非低开</td><td>二进三</td><td>炸板 28.7%、+0.61%、胜率 58.0%</td>"
        "<td>同上，作为可成交替代路径</td></tr>",
        "<tr><td>二进三：高换手（&gt;18%）降级</td><td>二进三</td><td>打板 -3.61%、炸板 47.9%</td>"
        "<td>候选列表加「高换手警告」标签，不发买入提醒</td></tr>",
        "<tr><td>一进二：一字/T字开才看，其余不追</td><td>一进二</td><td>炸板 33.5% vs 43.7%</td>"
        "<td>新增一进二观察面板（只提醒、不推买入）</td></tr>",
        "<tr><td>缩量 + 低开（vprev&lt;0.8、gap&lt;5）</td><td>一/二进二</td><td>炸板 50%、-2.75%</td>"
        "<td>加入「无量不接」黑名单提示（与现有规则 3/4 合并）</td></tr>",
        "</tbody></table>",
        "</div>",

        # ---------------- 局限 ----------------
        "<h2>八、局限与不做的事</h2>",
        "<div class='card'><ul>",
        "<li><b>不做「竞价量能」的历史回测</b>：没有 9:15–9:25 逐笔历史数据，任何声称能回测竞价量比的说法都不可信。"
        "报告里用「当日总量能」做上界代理，并在实盘用 9:26 快照量比落地——两者不是一回事，结论只能当方向。</li>",
        "<li><b>不打板成交</b>：本报告结论用于「判断该不该参与」，不用于估算实盘收益。真实的打板成交率在强势板里可能只有个位数。</li>",
        "<li><b>不追高胜率</b>：二进三 60% 胜率配 0.81 盈亏比，期望只有 +0.9%；一旦滑点/排队失败，优势消失。"
        "这类策略的正确用法是「小仓位 + 严格止损 + 只做主线龙头」，不是「重仓搏连板」。</li>",
        "<li><b>板块效应覆盖率 58%</b>：新浪行业只覆盖约 3000 只，创业板/科创板新股缺失，板块家数结论偏保守。</li>",
        "</ul></div>",
        "<p class='small'>本报告全部为公开行情数据统计，仅供研究参考，不构成投资建议。</p>",
        "</div></body></html>",
    ]

    doc = "\n".join(html)
    # 宽表（竞价矩阵 8 列）在 1280 视口下会顶破 body 宽度，统一包一层横向滚动容器
    doc = doc.replace("<table>", "<div class='tw'><table>").replace("</table>", "</table></div>")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(doc, encoding="utf-8")
    print(f"报告已生成: {OUT}  ({OUT.stat().st_size / 1024:.0f} KB)")


if __name__ == "__main__":
    main()

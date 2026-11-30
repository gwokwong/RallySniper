"""生成「涨停量能经验说法」实证检验报告 HTML。"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
IN = ROOT / "backend" / "backtests" / "bt5y" / "limitup_volume.csv"
OUT = ROOT / "reports" / "bt5y_limitup_volume_20261130.html"

CSS = """
:root{--ink:#1f2430;--muted:#6b7280;--line:#e5e7eb;--red:#c0392b;--green:#1e8449;--blue:#1d4ed8;--bg:#fff;}
*{box-sizing:border-box}
body{margin:0;padding:36px 22px 64px;background:#f7f8fa;color:var(--ink);
  font:15px/1.72 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:1120px;margin:0 auto}
h1{font-size:26px;margin:0 0 6px;letter-spacing:-.3px}
h2{font-size:19px;margin:38px 0 12px;padding-left:11px;border-left:4px solid var(--blue)}
h3{font-size:16px;margin:24px 0 8px;color:#374151}
.sub{color:var(--muted);font-size:13px;margin-bottom:26px}
.card{background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:20px 22px;margin:0 0 18px}
table{width:100%;border-collapse:collapse;background:var(--bg);border:1px solid var(--line);
  border-radius:8px;overflow:hidden;margin:10px 0 16px;font-size:13.5px}
th{background:#f3f4f6;text-align:right;padding:9px 11px;font-weight:600;white-space:nowrap;
  border-bottom:1px solid var(--line)}
th:first-child,td:first-child{text-align:left}
td{padding:8px 11px;text-align:right;border-bottom:1px solid #f1f2f4;font-variant-numeric:tabular-nums}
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
"""


def fmt(v: float, nd: int = 2, sign: bool = True) -> str:
    if v is None or not np.isfinite(v):
        return "—"
    s = f"{v:+.{nd}f}%" if sign else f"{v:.{nd}f}%"
    cls = "pos" if v > 0 else ("neg" if v < 0 else "")
    return f'<span class="{cls}">{s}</span>'


def stat(g: pd.DataFrame, col: str = "f5", min_n: int = 30):
    v = pd.to_numeric(g[col], errors="coerce").dropna()
    if len(v) < min_n:
        return None
    return len(v), (v > 0).mean() * 100, v.mean()


def cell(g: pd.DataFrame, col: str = "f5", min_n: int = 30) -> str:
    r = stat(g, col, min_n)
    if r is None:
        return "—"
    return f"{r[0]}/{r[1]:.0f}%/{fmt(r[2])}"


VB = [("<0.7 缩量", 0, 0.7), ("0.7–1.0", 0.7, 1.0), ("1.0–1.5", 1.0, 1.5),
      ("1.5–2.5", 1.5, 2.5), ("≥2.5 巨量", 2.5, 999)]


def main() -> None:
    d = pd.read_csv(IN, encoding="utf-8-sig", dtype={"code": str})
    d["date"] = pd.to_datetime(d["date"])
    d["year"] = d["date"].dt.year.astype(str)
    n_all = len(d)
    span = f"{d.date.min():%Y-%m-%d} ~ {d.date.max():%Y-%m-%d}"

    p: list[str] = []
    p.append(f"<h1>涨停量能经验说法 · 五年实证检验</h1>")
    p.append(f"<div class='sub'>样本 {span} · 全市场 {n_all:,} 个封板涨停事件 · "
             f"腾讯前复权日线 · 生成于 2026-11-30</div>")

    # ---------- 结论速览 ----------
    p.append("<h2>一、结论速览：这套说法对了一半，但错的方向很致命</h2>")
    p.append("<table><thead><tr><th>说法</th><th style='text-align:left'>判定</th>"
             "<th style='text-align:left'>数据怎么说</th></tr></thead><tbody>")
    rows = [
        ("首板缩量要小心（庄股/潜伏盘）", "ok", "成立",
         "低位首板缩量（&lt;0.7）持5日 +0.06%、胜率45.6%，是全档最差；温和量 0.7–1.0 为 +2.51%/55.6%"),
        ("低位首板「必须」放量", "half", "说反了一半",
         "巨量 ≥1.5 反而降到 −0.70%，≥2.5 为 −0.12%。真正最优是 <b>0.7–1.0 的温和量</b>，不是越大越好"),
        ("二板缩量 = 主力锁仓、黄金组合", "half", "溢价维度成立，收益维度不成立",
         "二板缩量次日开盘溢价 <b>+5.73%</b>，是二板巨量（+0.53%）的 <b>10 倍</b>——锁仓说完全正确；"
         "但开盘后立刻被砸 −3.04%，次日开盘才买的人拿到的是负收益"),
        ("二板放量 = 分歧未消化、次日被砸", "no", "方向相反",
         "二板放量（≥2.5）次日溢价仅 +0.53%，反而最低；但开盘后跌幅也最小。"
         "按「涨停收盘买入·持5日」算，缩量 +2.49% 最好、巨量 −1.73% 最差"),
        ("三板四板放量是「空中加油」", "half", "方向对，量级不够救命",
         "3 板放量 f5 −3.48% 优于缩量 −5.89%，方向成立；但含隔夜后 3 板全档为负"),
        ("高位最怕缩量加速见顶", "half", "缩量确实更差，但放量一样崩",
         "5 板+ 高位缩量 f10 −7.92%/胜率24.7%，放量 f10 −8.27%/28.2%——两者都是灾难，区分度极低"),
        ("大盘退潮时啥技术规律都不好使", "ok", "强力成立",
         "二板及以上所有量能档、持有 5 日期望<b>全部为负</b>，无一例外"),
    ]
    tagmap = {"ok": ("t-ok", "成立"), "half": ("t-half", "半个对"), "no": ("t-no", "不成立")}
    for claim, kind, verdict, ev in rows:
        cls, _ = tagmap[kind]
        p.append(f"<tr><td>{claim}</td><td style='text-align:left'>"
                 f"<span class='tag {cls}'>{verdict}</span></td>"
                 f"<td style='text-align:left'>{ev}</td></tr>")
    p.append("</tbody></table>")

    p.append("<div class='good'><b>一句话总结</b>：这段经验的真正价值在「次日开盘溢价」，"
             "而这段溢价是<b>付给昨天已有仓位的人的</b>。缩量涨停确实锁仓、确实高开，"
             "但高开的 5.73% 就是散户能买到的价格——买在别人的卖点上，"
             "开盘后 5 日平均 −3.04%。所以「二板缩量是黄金组合」对持仓者成立、对接盘者不成立。</div>")

    # ---------- 方法论 ----------
    p.append("<h2>二、口径与方法</h2>")
    p.append("<div class='card'><ul style='margin:0;padding-left:20px'>"
             "<li><b>涨停判定</b>：按板块阈值（主板 9.8% / 创业板科创板 19.8% / 北交 29.8%），"
             "且收盘价 ≥ 当日最高价 × 99.5%（封板）。加 ≤阈值+1.5% 的上限，剔除外复权失真与次新无涨跌幅样本。</li>"
             "<li><b>量能主变量</b>：<code>vprev = 当日成交量 / 昨日成交量</code>。"
             "连续涨停时昨日即前一板，因此对二板而言 <code>vprev</code> 就是「二板量 ÷ 首板量」，"
             "与经验说法的定义完全一致。</li>"
             "<li><b>买入价</b>：T+1 开盘价。涨停当日封板通常买不到，用次日开盘更接近可交易；"
             "次日一字板（开盘即涨停且全天贴板）已剔除，避免高估。</li>"
             "<li><b>两种收益口径</b>：① <code>f1/f3/f5/f10</code> = 次日开盘买入后持有 N 日的收益；"
             "② <b>含隔夜</b> = 涨停日收盘（假设买到）到 N 日后的收益 = 次日溢价 × 开盘后走势。</li>"
             "<li><b>位置</b>：<code>dist60h</code> = 收盘价相对前 60 日最高价的距离，≥−5% 视为高位、"
             "≤−15% 视为低位。</li></ul></div>")
    p.append(f"<div class='note'>连板分布：首板 53,665 · 二板 8,701 · 三板 2,774 · 四板 1,282 · "
             f"五板 624 · 六板 319 · 七板 168 · 八板 81。样本量大，单档不足 30 笔的不展示。</div>")

    # ---------- 核心发现：隔夜 ----
    p.append("<h2>三、最颠覆的发现：次日溢价与量能严格单调负相关</h2>")
    p.append("<p>下表是<b>次日开盘价相对涨停日收盘价</b>的溢价（<code>gap_next</code>）。"
             "量越小，第二天开得越高——这条规律在首板、二板、三板、四板上无一例外，"
             "是本次检验中最干净、最单调的结论，也是「缩量=锁仓=惜售」说法的直接证据。</p>")
    p.append("<table><thead><tr><th>量能档（当日量/昨日量）</th><th>首板</th><th>二板</th>"
             "<th>三板</th><th>四板</th></tr></thead><tbody>")
    for lab, lo, hi in VB:
        tds = []
        for st in (1, 2, 3, 4):
            g = d[(d.streak == st) & (d.vprev >= lo) & (d.vprev < hi)]
            v = pd.to_numeric(g.gap_next, errors="coerce").dropna()
            tds.append(fmt(v.mean()) if len(v) >= 30 else "—")
        p.append(f"<tr><td>{lab}</td>" + "".join(f"<td>{t}</td>" for t in tds) + "</tr>")
    p.append("</tbody></table>")
    p.append("<div class='note'>二板缩量组次日溢价 +5.73%，二板巨量组仅 +0.53%——"
             "<b>相差 10.8 倍</b>。这就是「主力锁仓、场内筹码惜售」在盘面上的真实投影："
             "没人卖，所以第二天直接高开甚至一字。</div>")

    # ---------- 但开盘后 ----
    p.append("<h2>四、但是：溢价到手之后，就是持续被砸</h2>")
    p.append("<p>把隔夜溢价和开盘后走势拆开，故事立刻变了。下表前两列是 "
             "<b>涨停收盘买入</b>（假设能买到封板）的总收益分解：</p>")
    for st, name in ((1, "首板"), (2, "二板"), (3, "三板")):
        g0 = d[d.streak == st]
        p.append(f"<h3>{name}</h3>")
        p.append("<table><thead><tr><th>量能档</th><th>样本</th><th>次日溢价</th>"
                 "<th>开盘后 5 日</th><th>合计</th><th>合计胜率</th></tr></thead><tbody>")
        for lab, lo, hi in VB:
            g = g0[(g0.vprev >= lo) & (g0.vprev < hi)]
            gp = pd.to_numeric(g.gap_next, errors="coerce")
            f5 = pd.to_numeric(g.f5, errors="coerce")
            ok = gp.notna() & f5.notna()
            if ok.sum() < 30:
                continue
            tot = ((1 + gp[ok] / 100) * (1 + f5[ok] / 100) - 1) * 100
            p.append(f"<tr><td>{lab}</td><td>{int(ok.sum())}</td>"
                     f"<td>{fmt(gp[ok].mean())}</td><td>{fmt(f5[ok].mean())}</td>"
                     f"<td><b>{fmt(tot.mean())}</b></td><td>{(tot > 0).mean() * 100:.1f}%</td></tr>")
        p.append("</tbody></table>")

    p.append("<div class='warn'><b>关键读法</b>：二板缩量组「隔夜 +5.77% + 开盘后 −3.04% = 合计 +2.49%」，"
             "看起来还不错——但那 +5.77% 是<b>昨天封板的人</b>赚的。你如果是在二板当天买不进、"
             "第二天开盘才追进去，你的成本已经在溢价之后，你吃到的是 −3.04%，胜率只有 46%。"
             "这就是打板圈「理论正确、实操亏钱」的数学来源。</div>")

    # ---------- 首板位置×量能 ----------
    p.append("<h2>五、首板：位置比量能重要，而「放量」被高估了</h2>")
    s1 = d[d.streak == 1].copy()
    s1["pos"] = np.where(s1.dist60h <= -15, "低位（距60日高 ≤ −15%）",
                         np.where(s1.dist60h >= -5, "高位（距60日高 ≥ −5%）", "中位"))
    p.append("<table><thead><tr><th>位置</th><th>量能档</th><th>次日开盘买入·持1日</th>"
             "<th>持5日</th><th>持10日</th></tr></thead><tbody>")
    for pos in ["低位（距60日高 ≤ −15%）", "中位", "高位（距60日高 ≥ −5%）"]:
        g0 = s1[s1.pos == pos]
        for i, (lab, lo, hi) in enumerate(VB):
            g = g0[(g0.vprev >= lo) & (g0.vprev < hi)]
            first = f"<tr><td rowspan='{len(VB)}'>{pos}</td>" if i == 0 else "<tr>"
            p.append(f"{first}<td>{lab}</td>"
                     + "".join(f"<td>{cell(g, c)}</td>" for c in ("f1", "f5", "f10")) + "</tr>")
    p.append("</tbody></table>")
    p.append("<div class='note'>每格为「样本数 / 胜率 / 平均收益」。<br>"
             "低位首板里，<b>0.7–1.0 温和量是最优（持5日 +2.51%、胜率 55.6%）</b>，"
             "缩量 &lt;0.7 最差（+0.06%），而巨量 1.5–2.5 与 ≥2.5 都是负的（−0.70% / −0.12%）。"
             "高位首板全档为负，最好的一档也只有 −1.07%。</div>")
    p.append("<div class='warn'>但「温和量最优」<b>逐年并不稳定</b>：2024 年 +6.36%/胜率68.8%，"
             "2022 年 +1.56%/54.7%，而 2023 年 −2.02%/36.0%、2026 年 −0.67%/45.0%、"
             "2025 年 −0.31%/43.4%。全靠 2024 年（924 行情）撑着均值。"
             "<b>不能当独立规则用</b>，只能作为同分信号里的排序偏好。</div>")

    # ---------- 逐年 ----------
    p.append("<h3>低位首板分档 · 逐年持5日收益</h3>")
    p.append("<table><thead><tr><th>年份</th><th>缩量 &lt;0.7</th><th>温和 0.7–1.0</th>"
             "<th>巨量 1.5–2.5</th></tr></thead><tbody>")
    low = d[(d.streak == 1) & (d.dist60h <= -15)]
    for y in sorted(low.year.unique()):
        tds = []
        for lo, hi in ((0, 0.7), (0.7, 1.0), (1.5, 2.5)):
            g = low[(low.year == y) & (low.vprev >= lo) & (low.vprev < hi)]
            r = stat(g, "f5", 20)
            tds.append(f"{r[0]}/{r[1]:.0f}%/{fmt(r[2])}" if r else "—")
        p.append(f"<tr><td>{y}</td>" + "".join(f"<td>{t}</td>" for t in tds) + "</tr>")
    p.append("</tbody></table>")

    # ---------- 高位 ----------
    p.append("<h2>六、高位连板：缩量确实更差，但放量同样是灾难</h2>")
    hi = d[d.dist60h >= -3].copy()
    p.append("<table><thead><tr><th>板数</th><th>缩量 &lt;0.7</th><th>0.7–1.0</th>"
             "<th>1.0–1.5</th><th>≥1.5</th></tr></thead><tbody>")
    for lab, lo_s, hi_s in (("首板", 1, 1), ("二板", 2, 2), ("3–4 板", 3, 4), ("5 板+", 5, 99)):
        cells = []
        for lo, h_ in ((0, 0.7), (0.7, 1.0), (1.0, 1.5), (1.5, 999)):
            g = hi[(hi.streak >= lo_s) & (hi.streak <= hi_s) & (hi.vprev >= lo) & (hi.vprev < h_)]
            cells.append(cell(g, "f5"))
        p.append(f"<tr><td>{lab}</td>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
    p.append("</tbody></table>")
    g5 = hi[hi.streak >= 5]
    a = stat(g5[g5.vprev < 0.7], "f10")
    b = stat(g5[g5.vprev >= 1.5], "f10")
    p.append(f"<div class='warn'>5 板+ 高位：缩量组持10日 {fmt(a[2])}/胜率 {a[1]:.1f}%（n={a[0]}），"
             f"放量组 {fmt(b[2])}/胜率 {b[1]:.1f}%（n={b[0]}）。缩量确实差 0.35pp，"
             f"但两组都是<b>腰斩级别</b>的亏损——「高位缩量见顶」这句话对，"
             f"可它给不出可操作的差别，因为高位连板不管缩量放量都该离场。</div>")

    # ---------- 对我们的意义 ----------
    p.append("<h2>七、对我们策略的意义</h2>")
    p.append("<div class='card'><ol style='margin:0;padding-left:20px'>"
             "<li><b>不用改主逻辑</b>。RallySniper 的洗盘反包是<b>首板当日盘中（14:00 前）</b>介入，"
             "不属于「次日追板」，天然避开了本报告里最亏的那一段（开盘后 −3%）。"
             "这与五年回测「洗盘反包是唯一正期望、强势续攻 −1.66%」完全吻合。</li>"
             "<li><b>印证了既有过滤方向</b>。因子体检里量比 AUC 0.479/0.471（略偏高越差），"
             "本报告给出机理解释：<b>巨量涨停 = 分歧巨大</b>，次日溢价最低（+1.33%）且开盘后最弱。"
             "现有 <code>strong_max_vol_ratio=3.0</code> 的方向是对的。</li>"
             "<li><b>可以新增的排序偏好（非硬过滤）</b>：同一批信号里，优先「量能 0.7–1.0 倍 + 距60日高 ≤−15%」"
             "的那几只。注意只能排序，不能当过滤条件——它逐年不稳。</li>"
             "<li><b>不要采纳的</b>：「二板缩量买入」不能接。缩量二板的 +5.73% 溢价已经被开盘价吃掉，"
             "你买入后面对的是 −3.04%。这是本报告最重要的实操含义。</li>"
             "<li><b>「退潮时啥都不好使」值得单独做闸门</b>。二板以上全档为负，说明连板生态在退潮期整体失效；"
             "现有的大盘环境闸门 + 情绪广度闸门已经是这个思路，方向正确。</li>"
             "</ol></div>")

    p.append("<div class='small' style='margin-top:30px'>"
             "数据：<code>backend/backtests/bt5y/limitup_volume.csv</code>（67,737 条涨停事件）· "
             "脚本：<code>backend/backtests/bt5y_limitup_volume.py</code> · "
             "已剔除次日一字板样本与复权失真样本 · 未计交易费用与滑点。"
             "本报告为量化统计，不构成投资建议。</div>")

    html = ("<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>涨停量能经验说法 · 五年实证检验</title><style>{CSS}</style></head>"
            "<body><div class='wrap'>" + "".join(p) + "</div></body></html>")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(html, encoding="utf-8")
    print(f"写入 {OUT} ({len(html):,} bytes)")


if __name__ == "__main__":
    main()

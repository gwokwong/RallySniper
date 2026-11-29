"""三点战法回测（三点三线 → 四区制）的量化版。

量化口径（每根K线仅用已确认枢轴，无前视）：
- 枢轴高点：左右各 K 根内的最高（分型确认延迟 K 根）；枢轴低点同理。
- 趋势线：最近两个【下行】高点枢轴 A→B（hB<hA，间隔≥5根，窗口60根内）连线的延伸。
- 强弱线：过 A→B 区间内最低【低点枢轴】C 的平行线。
- 反转线：过结构内绝对最低点的平行线（与强弱线重合则视为弱结构，跳过）。
- 四区：收盘>趋势线=上攻地带；趋势线~强弱线=强势整理；强弱线~反转线=弱势整理；≤反转线=死亡地带。
检验三件事（10 ETF 长历史）：
  Q1 四区制的前向收益分层（趋势状态是否有效）
  Q2 突破趋势线事件（死亡/弱势 → 上攻）的 T+1/5/10 —— 即"反转起势"买点
  Q3 跌破反转线事件 → T+1/5/10 —— 即"死亡地带"离场判定
对照：与 L1/S4 的重合度（三点战法是否提供独立增量）。
"""
import sys, json
sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")
from typing import Any

import numpy as np
import pandas as pd
import pathlib

ARCHIVE = "/Users/xxwei/myspace/gupiao/backend/backtests/three_lines_result.json"
POOL = [("588000", "科创50"), ("588200", "科创芯片"), ("512480", "半导体"), ("515880", "通信"),
        ("159326", "电网设备"), ("512000", "券商"), ("512660", "军工"), ("515030", "新能源车"),
        ("512010", "医药"), ("518880", "黄金")]
K = 3          # 枢轴确认窗口（左右各3根）
WIN = 60       # 结构回看窗口


def pivots(arr: np.ndarray, kind: str) -> list[int]:
    """已确认枢轴索引（kind: high/low）。枢轴 j 在 j+K 处确认。"""
    out = []
    n = len(arr)
    for j in range(K, n - K):
        seg = arr[j - K:j + K + 1]
        if kind == "high" and arr[j] == seg.max() and (seg == arr[j]).sum() == 1:
            out.append(j)
        if kind == "low" and arr[j] == seg.min() and (seg == arr[j]).sum() == 1:
            out.append(j)
    return out


def pivots_stocks() -> tuple[list[int], list[int]]:
    raise NotImplementedError


def lines_at(h: np.ndarray, l: np.ndarray, c: np.ndarray, i: int):
    """第 i 根K线处的三线值（仅用已确认枢轴）。返回 (trend, strong, weak) 或 None。"""
    lo = i - WIN
    if lo < 0:
        return None
    ph = [j for j in pivots(h[:i - K + 1], "high") if j >= lo]
    pl = [j for j in pivots(l[:i - K + 1], "low") if j >= lo]
    if len(ph) < 2:
        return None
    a, b = ph[-2], ph[-1]
    if not (h[b] < h[a] and b - a >= 5):
        return None
    slope = (h[b] - h[a]) / (b - a)
    # 强弱线：A→B 之后（含B）至 i 之间的最低低点枢轴 C
    c_cands = [j for j in pl if j >= b]
    if not c_cands:
        return None
    cc = min(c_cands, key=lambda j: l[j])
    # 平行通道：过锚点的平行线在当前 bar 的值 = 趋势线(i) - 垂直距离（锚点处）
    st_low = int(np.argmin(l[lo:i + 1])) + lo
    off_cc = h[a] - l[cc]          # 强弱线垂直距离
    off_wk = h[a] - l[st_low]      # 反转线垂直距离
    if off_wk <= off_cc:           # 单低结构（反转/强弱重合）→ 跳过
        return None
    tr_i = h[a] + slope * (i - a)
    return tr_i, tr_i - off_cc, tr_i - off_wk


rows: list[dict[str, Any]] = []
for code, name in POOL:
    f = pathlib.Path("/Users/xxwei/myspace/gupiao/backend/backtests/etf_hist") / f"{code}.csv"
    df = pd.read_csv(f)
    df["date"] = df["date"].astype(str).str[:10]
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    v = df["volume"].to_numpy(dtype=float)
    n = len(c)
    zones = np.full(n, "", dtype=object)
    ev_break = np.zeros(n, dtype=bool)   # 上穿趋势线（进入上攻）
    ev_death = np.zeros(n, dtype=bool)   # 下破反转线（进入死亡）
    prev_zone = ""
    for i in range(WIN + K, n - 11):
        ln = lines_at(h, l, c, i)
        if ln is None:
            prev_zone = ""
            continue
        tr, st, wk = ln
        z = ("上攻" if c[i] > tr else "强势" if c[i] > st else "弱势" if c[i] > wk else "死亡")
        zones[i] = z
        if prev_zone and z == "上攻" and prev_zone in ("死亡", "弱势"):
            ev_break[i] = True
        if prev_zone and z == "死亡" and prev_zone != "死亡":
            ev_death[i] = True
        prev_zone = z
        base = {"code": code, "name": name, "date": df["date"].iloc[i], "zone": z,
                "event": "",
                "t1": (c[i + 1] / c[i] - 1) * 100, "t5": (c[i + 5] / c[i] - 1) * 100,
                "t10": (c[i + 10] / c[i] - 1) * 100}
        rows.append(base)
        if ev_break[i]:
            rows[-1].update({"event": "突破趋势线→上攻"})
        if ev_death[i]:
            rows[-1].update({"event": "跌破反转线→死亡"})

d = pd.DataFrame(rows)
n_struct = len(d)
print(f"有效结构bar {n_struct} / 总扫描约 {len(POOL) * 1500}（命中率 {n_struct / (len(POOL) * 1500) * 100:.0f}%）")
print("分区分布:", d["zone"].value_counts().to_dict())
print("事件数:", d[d["event"] != ""].shape[0], "\n")
print("===== Q1 四区制前向收益分层 =====")
for z in ("上攻", "强势", "弱势", "死亡"):
    g = d[d["zone"] == z].dropna(subset=["t5", "t10"])
    if len(g) < 10:
        continue
    print(f"  {z}整理区: {len(g)}件 T+5 {g['t5'].mean():+.2f}%/{(g['t5']>0).mean()*100:.0f}%"
          f" | T+10 {g['t10'].mean():+.2f}%/{(g['t10']>0).mean()*100:.0f}%")
print()
print("===== Q2 突破趋势线事件（反转入上攻 = 进攻信号）=====")
g = d[d["event"] == "突破趋势线→上攻"].dropna(subset=["t5", "t10"])
if len(g):
    print(f"  {len(g)}件: T+1 {g['t1'].mean():+.2f}%/{(g['t1']>0).mean()*100:.0f}%"
          f" | T+5 {g['t5'].mean():+.2f}%/{(g['t5']>0).mean()*100:.0f}%"
          f" | T+10 {g['t10'].mean():+.2f}%/{(g['t10']>0).mean()*100:.0f}%")
print()
print("===== Q3 跌破反转线事件（死亡地带 = 离场判定）=====")
g = d[d["event"] == "跌破反转线→死亡"].dropna(subset=["t5", "t10"])
if len(g):
    print(f"  {len(g)}件: T+1 {g['t1'].mean():+.2f}% | T+5 {g['t5'].mean():+.2f}%"
          f"/{(g['t5']>0).mean()*100:.0f}% | T+10 {g['t10'].mean():+.2f}%")
json.dump(d.to_dict("records"), open("/tmp/three_lines_rows.json", "w"), ensure_ascii=False)
print("\n明细 → /tmp/three_lines_rows.json")

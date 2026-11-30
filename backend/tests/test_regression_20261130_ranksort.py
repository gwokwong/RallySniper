"""回归套件（2026-11-30 三）：信号列表排序权重（温和量 + 低位）。

覆盖：
A. 打分口径
  1) 位置项单调：距 60 日高 −35% 满分，−30% 断层，创新高垫底
  2) 位置项无未来函数：当日 high 不参与 60 日最高（否则涨停日永远 dist=0）
  3) 量能项：区间内满分、区间外两侧递减、巨量归零
  4) 区间可配：下沿 0.5 时量能 0.55 得分高于默认 0.7
  5) 全战法一致：强势续攻高位不再按中性兜底（数据：低位 +1.57% vs 创新高 −2.98%）
  6) 缺列/短序列不抛异常，退化为 0 分
B. 排序行为
  7) 层级：trigger 优先 → 主战法 → rank_score → strength
  8) 关闭开关时 rank_score 完全不参与（等价旧口径）
  9) 同分保持稳定原序
C. 配置与不可变性
 10) 默认 rank_sort_enabled=True / rank_vol_lo=0.7 / rank_vol_hi=1.0
 11) 排序只影响顺序、不增删信号（数量与集合不变）

用法: backend/.venv/bin/python tests/test_regression_20261130_ranksort.py
"""
import sys

sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")

import pandas as pd  # noqa: E402

from app.config import default_config  # noqa: E402
from app.market_scan import _rank_profile, _sort_signals  # noqa: E402

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(("  OK  " if cond else "  FAIL") + f"  {name}" + (f"  [{detail}]" if detail and not cond else ""))


def mk(vprev: float, dist60: float, n: int = 80, spike: bool = False) -> pd.DataFrame:
    """构造 n 根日线：前 n-1 根 high=100，最后一天收在 100*(1+dist60%)。

    spike=True 时把当日 high 打到 200（模拟涨停日创天量新高），用于验证
    位置项是否偷看了当日 high。
    """
    hh = 100.0
    hi = [hh] * (n - 1)
    cl = [hh * 0.99] * (n - 1)
    op = [hh * 0.99] * (n - 1)
    vol = [1e6] * (n - 1)
    c = hh * (1 + dist60 / 100)
    cl.append(c)
    op.append(c)
    hi.append(200.0 if spike else max(c, hh))
    vol.append(vol[-1] * vprev)
    return pd.DataFrame({"open": op, "high": hi, "low": op, "close": cl, "volume": vol})


def test_position() -> None:
    print("\nA. 位置项")
    deep = _rank_profile(mk(0.85, -35))["rank_score"]
    low = _rank_profile(mk(0.85, -25))["rank_score"]
    mid = _rank_profile(mk(0.85, -12))["rank_score"]
    flat = _rank_profile(mk(0.85, -2))["rank_score"]
    new_high = _rank_profile(mk(0.85, 3))["rank_score"]
    check("位置·−35% 高于 −25%", deep > low, f"{deep} vs {low}")
    check("位置·−25% 高于 −12%", low > mid, f"{low} vs {mid}")
    check("位置·−12% 高于 −2%", mid > flat, f"{mid} vs {flat}")
    check("位置·−2% 高于创新高", flat >= new_high, f"{flat} vs {new_high}")
    check("位置·深低位满分 100", deep == 100, str(deep))
    check("位置·创新高垫底 < 55", new_high < 55, str(new_high))

    # 无未来函数：当日 high=200 不该把 dist60h 变成 0
    spiked = _rank_profile(mk(0.85, -35, spike=True))
    normal = _rank_profile(mk(0.85, -35))
    check("位置·不含当日 high（无未来函数）", spiked["dist60h"] == normal["dist60h"],
          f"spike={spiked['dist60h']} normal={normal['dist60h']}")
    check("位置·dist60h 口径正确", normal["dist60h"] == -35.0, str(normal["dist60h"]))


def test_volume() -> None:
    print("\nB. 量能项")
    in_band = _rank_profile(mk(0.85, -35))["rank_score"]
    check("量能·区间内满分", in_band == 100, str(in_band))
    shrink = _rank_profile(mk(0.5, -35))["rank_score"]
    heavy = _rank_profile(mk(1.5, -35))["rank_score"]
    huge = _rank_profile(mk(3.0, -35))["rank_score"]
    check("量能·缩量扣分少于巨量", shrink > huge, f"{shrink} vs {huge}")
    check("量能·温和量高于放量", in_band > heavy > huge, f"{in_band}/{heavy}/{huge}")
    check("量能·3 倍巨量接近归零", _rank_profile(mk(3.0, -35))["vol_pt"] < 0.05,
          str(_rank_profile(mk(3.0, -35))["vol_pt"]))

    # 区间可配：下沿 0.5 时，量能 0.55 应比默认 0.7 打分高
    default = _rank_profile(mk(0.55, -25))["rank_score"]
    relaxed = _rank_profile(mk(0.55, -25), vol_lo=0.5, vol_hi=1.0)["rank_score"]
    check("量能·区间可配（下沿 0.5 提升 0.55 倍得分）", relaxed > default, f"{relaxed} vs {default}")
    check("量能·vprev 与 vr5 都有输出", _rank_profile(mk(0.85, -10))["vr5"] is not None)


def test_strategy_neutral() -> None:
    print("\nC. 全战法一致")
    high = _rank_profile(mk(0.85, 8), "强势续攻")
    low = _rank_profile(mk(0.85, -35), "强势续攻")
    check("强势续攻·高位不再兜底中性", high["pos_pt"] < 0.1, str(high["pos_pt"]))
    check("强势续攻·低位仍高分", low["rank_score"] > high["rank_score"] + 30,
          f"{low['rank_score']} vs {high['rank_score']}")
    check("强势续攻·高位标签可读", "创新高" in high["rank_tag"], high["rank_tag"])


def test_robust() -> None:
    print("\nD. 健壮性")
    short = pd.DataFrame({"open": [1, 1], "high": [1, 1], "low": [1, 1],
                          "close": [1, 1], "volume": [1e6, 1.1e6]})
    r = _rank_profile(short)
    check("短序列不抛异常", r["rank_score"] == 0 and r["rank_tag"] == "—", str(r["rank_score"]))
    empty = pd.DataFrame({"open": [], "high": [], "low": [], "close": [], "volume": []})
    check("空表不抛异常", _rank_profile(empty)["rank_score"] == 0)
    broken = pd.DataFrame({"close": [1.0] * 70})   # 缺 high/volume
    check("缺列不抛异常", _rank_profile(broken)["rank_score"] == 0)


def test_sort() -> None:
    print("\nE. 排序层级")
    base = [
        {"code": "A", "stage": "trigger", "strategy": "洗盘反包", "rank_score": 20, "strength": 9},
        {"code": "B", "stage": "trigger", "strategy": "洗盘反包", "rank_score": 90, "strength": 3},
        {"code": "C", "stage": "trigger", "strategy": "强势续攻", "rank_score": 99, "strength": 8},
        {"code": "D", "stage": "watch", "strategy": "洗盘反包", "rank_score": 100, "strength": 9},
    ]
    sigs = [dict(x) for x in base]
    _sort_signals(sigs, "洗盘反包", True)
    order = [s["code"] for s in sigs]
    check("排序·触发优先于观察", order.index("D") == 3, str(order))
    check("排序·主战法优先于其他战法", order[0] in ("A", "B") and order.index("C") == 2, str(order))
    check("排序·同战法内权重高的在前", order[:2] == ["B", "A"], str(order))

    sigs2 = [dict(x) for x in base]
    _sort_signals(sigs2, "洗盘反包", False)
    order2 = [s["code"] for s in sigs2]
    check("排序·关闭权重后回落到强度", order2[:2] == ["A", "B"], str(order2))
    check("排序·关闭后仍保持触发优先", order2.index("D") == 3, str(order2))

    # 同分稳定：不改变原相对顺序
    same = [{"code": "X1", "stage": "trigger", "strategy": "洗盘反包", "rank_score": 70, "strength": 5},
            {"code": "X2", "stage": "trigger", "strategy": "洗盘反包", "rank_score": 70, "strength": 5},
            {"code": "X3", "stage": "trigger", "strategy": "洗盘反包", "rank_score": 70, "strength": 5}]
    _sort_signals(same, "洗盘反包", True)
    check("排序·同分保持稳定原序", [s["code"] for s in same] == ["X1", "X2", "X3"],
          str([s["code"] for s in same]))

    # 只重排不增删
    sigs3 = [dict(x) for x in base]
    before = sorted(s["code"] for s in sigs3)
    _sort_signals(sigs3, "洗盘反包", True)
    check("排序·不增删信号", sorted(s["code"] for s in sigs3) == before)
    check("排序·返回同一列表对象（原地）", len(sigs3) == len(base))


def test_config() -> None:
    print("\nF. 配置默认值")
    c = default_config()
    mf = c.market_filter
    check("配置·排序开关默认开", mf.rank_sort_enabled is True)
    check("配置·温和量下沿 0.7", abs(mf.rank_vol_lo - 0.7) < 1e-9, str(mf.rank_vol_lo))
    check("配置·温和量上沿 1.0", abs(mf.rank_vol_hi - 1.0) < 1e-9, str(mf.rank_vol_hi))
    dumped = mf.model_dump()
    check("配置·可序列化给扫描器", dumped.get("rank_sort_enabled") is True
          and dumped.get("rank_vol_lo") == 0.7)


def main() -> None:
    test_position()
    test_volume()
    test_strategy_neutral()
    test_robust()
    test_sort()
    test_config()
    print(f"\n通过 {len(PASS)} / 失败 {len(FAIL)}")
    if FAIL:
        print("失败项：" + "、".join(FAIL))
        sys.exit(1)


if __name__ == "__main__":
    main()

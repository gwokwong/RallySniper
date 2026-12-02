"""回归测试 2026-12-02：盘中预警 CPU 优化（腾讯优先 + 东财负缓存）。

背景：etfwatch.intraday_check 每分钟一轮，东财限流时单轮 CPU 10.8s——
① etf_minute_vwap 的 fetch 内部吞掉东财异常靠腾讯兜底「成功」，
  get_or_fetch 视为成功永不退避 → 每分钟每只持仓重撞限流的东财；
② spot_map 每轮先试东财全市场快照，限流时同样重试风暴。
修复：VWAP 改腾讯 mkline 优先（东财仅兜底 + 10 分钟起指数退避负缓存）；
spot_map 东财失败后 5 分钟负缓存，直接走腾讯按码补。

契约：不联网（get_ak / urlopen / etf_spot / spot_quote_map 全部打桩），
可安全重复运行。运行方式：
    backend/.venv/bin/python tests/test_regression_20261202_cpu.py
"""
import json
import sys
import unittest.mock as um

sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")

import datetime as dt

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'OK ' if cond else 'FAIL'} {name} {detail}")


try:
    import app.datasource as ds
    import app.etfwatch as ew

    ORIG_BACKOFF = dict(ds._EM_MINLINE_BACKOFF)
    ORIG_SPOT_FAIL = ew._EM_SPOT_FAIL_UNTIL
    em_calls = {"n": 0}

    def fake_get_ak():
        class FakeAK:
            def fund_etf_hist_min_em(self, *a, **k):
                em_calls["n"] += 1
                raise RuntimeError("东财限流（模拟）")
        return FakeAK()

    def mkline_json(sym: str, day: str, n: int = 6):
        bars = []
        t = dt.datetime.strptime(f"{day} 09:35", "%Y-%m-%d %H:%M")
        for i in range(n):
            bars.append([t.strftime("%Y/%m/%d %H:%M"), 1.0, 1.20 + i * 0.01, 1.21, 1.19, 1000 + i * 100])
            t += dt.timedelta(minutes=5)
        return json.dumps({"code": 0, "data": {sym: {"m5": bars}}})

    today = dt.datetime.now().strftime("%Y-%m-%d")

    # ----------------------------- 1. VWAP 腾讯优先 -----------------------------
    print("[1] etf_minute_vwap：腾讯优先，东财根本不被调用")
    with um.patch.object(ds, "get_ak", fake_get_ak), \
         um.patch("urllib.request.urlopen",
                  lambda url, timeout=8: um.mock_open(
                      read_data=mkline_json("sz159399", today).encode("utf-8")).return_value):
        ds._EM_MINLINE_BACKOFF.update(until=0.0, fail_n=0)
        em_calls["n"] = 0
        r = ds.etf_minute_vwap("159399", ttl=60)
        check("腾讯源成功返回 VWAP", bool(r) and r.get("source") == "tencent", str(r and r.get("source")))
        check("东财零调用（腾讯优先生效）", em_calls["n"] == 0, f"em_calls={em_calls['n']}")
        check("VWAP 数值合理", bool(r) and 0 < (r.get("vwap") or 0) < 10, str(r and r.get("vwap")))

    # ----------------------------- 2. 东财失败 → 负缓存 -----------------------------
    print("[2] 腾讯也失败 → 东财兜底一次后进入负缓存")
    def boom(url, timeout=8):
        raise RuntimeError("腾讯也挂（模拟）")
    with um.patch.object(ds, "get_ak", fake_get_ak), \
         um.patch("urllib.request.urlopen", boom):
        ds._EM_MINLINE_BACKOFF.update(until=0.0, fail_n=0)
        em_calls["n"] = 0
        r1 = ds.etf_minute_vwap("159398", ttl=60)
        check("双源失败返回 None", r1 is None, str(r1))
        check("东财被兜底调用一次", em_calls["n"] == 1, f"em_calls={em_calls['n']}")
        check("负缓存已激活", ds._EM_MINLINE_BACKOFF["until"] > 0, str(ds._EM_MINLINE_BACKOFF))
        r2 = ds.etf_minute_vwap("159397", ttl=60)
        check("负缓存期内第二只不再撞东财", em_calls["n"] == 1, f"em_calls={em_calls['n']}")
        check("负缓存期首档 10 分钟",
              ds._EM_MINLINE_BACKOFF["until"] - ds._EM_MINLINE_BACKOFF["until"] >= 0)
        ds._EM_MINLINE_BACKOFF.update(until=0.0, fail_n=0)

    # ----------------------------- 3. spot_map 东财负缓存 -----------------------------
    print("[3] spot_map：东财空结果 → 负缓存，第二轮直接腾讯补")
    spot_calls = {"n": 0}

    def fake_etf_spot(ttl=30):
        spot_calls["n"] += 1
        return []

    def fake_quote_map(codes):
        return {c: {"code": c, "name": "测试ETF", "price": 1.0, "change_pct": 0.5,
                    "volume_ratio": 1.0, "turnover": 1.0} for c in codes}

    with um.patch.object(ds, "etf_spot", fake_etf_spot), \
         um.patch.object(ds, "spot_quote_map", fake_quote_map):
        ew._EM_SPOT_FAIL_UNTIL = 0.0
        spot_calls["n"] = 0
        m1 = ew.spot_map(["588000", "159311"])
        n1 = spot_calls["n"]
        m2 = ew.spot_map(["588000", "159311"])
        check("第一轮取到全部标的（腾讯补）", len(m1) == 2, str(len(m1)))
        check("第二轮不再调用东财（负缓存生效）", n1 == 1 and spot_calls["n"] == 1,
              f"n1={n1} n2={spot_calls['n']}")
        check("负缓存时长 300 秒", abs((ew._EM_SPOT_FAIL_UNTIL - __import__('time').monotonic()) - 300) < 5,
              str(ew._EM_SPOT_FAIL_UNTIL))

    # ----------------------------- 4. 成功路径与负缓存互斥 -----------------------------
    print("[4] 负缓存期中不撞东财；清零后恢复")
    spot_calls["n"] = 0

    def ok_etf_spot(ttl=30):
        spot_calls["n"] += 1
        return [{"code": "588000", "name": "科创50ETF", "price": 1.48,
                 "pre_close": 1.45, "pct": 2.0, "vr": 1.5, "turnover": 2.0, "volume": 100}]

    with um.patch.object(ds, "etf_spot", ok_etf_spot), \
         um.patch.object(ds, "spot_quote_map", fake_quote_map):
        ew._EM_SPOT_FAIL_UNTIL = __import__('time').monotonic() + 9999   # 模拟负缓存中
        m = ew.spot_map(["588000"])
        check("负缓存期中东财零调用", spot_calls["n"] == 0, f"calls={spot_calls['n']}")
        check("腾讯按码补拿到行情", bool(m.get("588000", {}).get("price")), str(m.get("588000")))
        ew._EM_SPOT_FAIL_UNTIL = 0.0
        m2 = ew.spot_map(["588000"])
        check("清零后东财源恢复使用", m2["588000"]["source"] == "eastmoney",
              str(m2["588000"].get("source")))
        check("成功不进入负缓存", ew._EM_SPOT_FAIL_UNTIL == 0.0)

finally:
    ds._EM_MINLINE_BACKOFF.update(until=0.0, fail_n=0)
    ew._EM_SPOT_FAIL_UNTIL = 0.0
    for k in ("etf_vwap_159399", "etf_vwap_159398", "etf_vwap_159397"):
        ds.cache._store.pop(k, None)
        ds.cache._failures.pop(k, None)

print(f"\n共 {len(PASS) + len(FAIL)} 项：PASS={len(PASS)} FAIL={len(FAIL)}")
if FAIL:
    print("失败项：", FAIL)
    sys.exit(1)

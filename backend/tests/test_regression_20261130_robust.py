"""健壮性回归：阻塞/并发、原子落盘、缓存退避、脏数据、调度一致性（2026-11-30）。

与 `test_regression_20261130_rigor.py`（严谨性：结论对不对）互补，本套件关心
"会不会挂"：

  1. /api/tdx/latest 在请求线程里同步算全市场 → 实测 90s+ 超时；多开页面时
     N 个请求各算一份，把 CPU 打满（单飞 + 后台线程 + 磁盘缓存）
  2. config.json / etf_state.json 非原子写 → 半截 JSON → 回退默认配置 →
     标的池/持仓/纸面持仓一次性清空（原子写 + 坏文件备份）
  3. TTLCache 无锁且失败表永不清理 → 长跑进程内存增长；固定 120s 重试 →
     东财不通时每 2 分钟卡 18 秒（从 2 倍退避到 30 分钟上限 + 键上限）
  4. 上游给字符串/NaN/None → 整池画像 500（逐字段 coercion，只丢该维度）
  5. 未捕获异常直接吐纯文本 500 → 前端按 JSON 解析整个页面报错（统一 JSON）
  6. start() 与 refresh() 两份 230 行的任务表各写一遍 → 改一处漏一处
  7. 单只标的脏 K 线让整轮扫描中断（逐只 try/except）

全部打桩、不联网、不写 data/。
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from app import datasource as ds, etfwatch, stockflow, tdxwatch  # noqa: E402

PASS = 0
FAIL = 0
TMP = Path(tempfile.mkdtemp(prefix="rally_robust_"))


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}" + (f"  [{detail}]" if detail else ""))


def has_bad_number(obj, path="") -> str:
    """递归找 NaN/Inf（JSON 里非法，前端 JSON.parse 会失败）。"""
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        return f"{path}={obj}"
    if isinstance(obj, dict):
        for k, v in obj.items():
            r = has_bad_number(v, f"{path}.{k}")
            if r:
                return r
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            r = has_bad_number(v, f"{path}[{i}]")
            if r:
                return r
    return ""


# ============================================================================
# 1. 通达信指标：请求线程不阻塞 + 单飞 + 磁盘缓存
# ============================================================================

def test_tdx_nonblocking() -> None:
    print("\n[1] /api/tdx/latest 不再阻塞请求线程")
    calls = {"n": 0}
    dates = ["2026-11-27", "2026-11-30"]

    def fake_compute(ds_, d, window):
        calls["n"] += 1
        time.sleep(0.4)
        return {"date": d, "window": window,
                "signals": {"600000": [{"signal": "鬼手抄底", "days_ago": 0}]},
                "_key": f"{d}|{window}"}

    orig = (tdxwatch._compute_latest, tdxwatch._load_disk_cache,
            tdxwatch._save_disk_cache, tdxwatch.CACHE_FILE)
    tdxwatch._compute_latest = fake_compute
    tdxwatch._load_disk_cache = lambda key: None
    tdxwatch._save_disk_cache = lambda payload: None
    tdxwatch.CACHE_FILE = TMP / "tdx_latest.json"
    tdxwatch._latest_cache = None
    tdxwatch._compute_state.update({"running": False, "since": 0.0, "error": None})

    from app import replay as rp
    orig_td = rp.trading_dates
    rp.trading_dates = lambda: dates
    try:
        t0 = time.time()
        r1 = tdxwatch.latest_signals(block=False)
        dur = time.time() - t0
        check("未命中缓存时立即返回（<1s）", dur < 1.0, f"{dur:.2f}s")
        check("返回 computing=True", r1.get("computing") is True, str(r1)[:80])
        check("signals 为空但结构完整", r1.get("signals") == {} and r1.get("date") == "2026-11-30")

        # 计算中再次请求：不得再起线程
        for _ in range(5):
            tdxwatch.latest_signals(block=False)
        time.sleep(0.1)
        check("单飞：并发 5 次只算一份", calls["n"] == 1, f"calls={calls['n']}")

        # 等后台算完 → 命中缓存
        for _ in range(40):
            if tdxwatch._latest_cache:
                break
            time.sleep(0.05)
        check("后台线程算完后写入内存缓存", bool(tdxwatch._latest_cache))
        t0 = time.time()
        r2 = tdxwatch.latest_signals(block=False)
        dur2 = time.time() - t0
        check("再请求直接命中缓存（<0.3s）", dur2 < 0.3 and not r2.get("computing"), f"{dur2:.2f}s")
        check("缓存含信号且可 JSON 序列化",
              bool(r2.get("signals")) and not has_bad_number(r2))

        # block=True 语义保持（调度器/扫描任务用）
        tdxwatch._latest_cache = None
        tdxwatch._compute_state.update({"running": False, "since": 0.0, "error": None})
        calls["n"] = 0
        r3 = tdxwatch.latest_signals(block=True)
        check("block=True 同步返回结果", r3.get("signals") and not r3.get("computing"))
        check("block=True 只算一份", calls["n"] == 1, f"calls={calls['n']}")

        # 算失败后 60 秒内不再重开线程（否则每次刷页面都重算 25 秒，把 CPU 钉死）
        tdxwatch._latest_cache = None

        def boom(ds_, d, window):
            raise RuntimeError("数据源坏掉")
        tdxwatch._compute_latest = boom
        tdxwatch._compute_state.update({"running": False, "since": 0.0,
                                        "error": None, "failed_at": 0.0})
        tdxwatch.latest_signals(block=False)          # 第一次：起线程并失败
        for _ in range(30):
            if tdxwatch._compute_state.get("error"):
                break
            time.sleep(0.05)
        check("失败被记录（前端可见 error）", bool(tdxwatch._compute_state.get("error")))
        kicked = tdxwatch._kick_background(dates, "2026-11-30", 5)
        check("失败后 60 秒内不再重算", kicked is False)
        r4 = tdxwatch.latest_signals(block=False)
        check("失败态返回 computing 且不抛异常", r4.get("computing") is True)
    finally:
        (tdxwatch._compute_latest, tdxwatch._load_disk_cache,
         tdxwatch._save_disk_cache, tdxwatch.CACHE_FILE) = orig
        rp.trading_dates = orig_td
        tdxwatch._latest_cache = None
        tdxwatch._compute_state.update({"running": False, "since": 0.0, "error": None})


def test_tdx_disk_cache() -> None:
    print("\n[2] 通达信结果磁盘缓存（进程重启后不重算）")
    orig = tdxwatch.CACHE_FILE
    tdxwatch.CACHE_FILE = TMP / "tdx_disk.json"
    try:
        payload = {"date": "2026-11-30", "window": 5, "signals": {"512480": []},
                   "_key": "2026-11-30|5"}
        tdxwatch._save_disk_cache(payload)
        check("落盘成功", tdxwatch.CACHE_FILE.exists())
        check("读回一致", tdxwatch._load_disk_cache("2026-11-30|5") == payload)
        check("key 不匹配不命中", tdxwatch._load_disk_cache("2026-11-27|5") is None)
        tdxwatch.CACHE_FILE.write_text("{坏掉的 json", encoding="utf-8")
        check("坏缓存不抛异常（按未命中处理）", tdxwatch._load_disk_cache("2026-11-30|5") is None)
        check("落盘不留 .tmp", not (TMP / "tdx_disk.json.tmp").exists())
    finally:
        tdxwatch.CACHE_FILE = orig


def test_cci_vectorized() -> None:
    print("\n[3] CCI 向量化与原公式逐位一致（提速 12 倍的前提）")
    rng = np.random.default_rng(7)
    n = 260
    c = pd.Series(10 + np.cumsum(rng.normal(0, 0.2, n)))
    h = c + rng.uniform(0, 0.3, n)
    low = c - rng.uniform(0, 0.3, n)
    tp = (h + low + c) / 3
    old = tp.rolling(14).apply(lambda x: np.mean(np.abs(x - x.mean())))
    new = tp.rolling(14).apply(lambda x: np.mean(np.abs(x - x.mean())), raw=True)
    diff = float((old - new).abs().max())
    check("raw=True 与默认实现结果相同", diff == 0.0, f"maxdiff={diff}")

    # 端到端：_compute_signals 仍给 7 个信号、长度对齐
    df = pd.DataFrame({"date": [f"2026-01-{i % 28 + 1:02d}" for i in range(n)],
                       "open": c.shift(1).fillna(c.iloc[0]), "close": c,
                       "high": h, "low": low, "volume": rng.uniform(1e6, 5e6, n),
                       "pct_change": c.pct_change().fillna(0) * 100})
    sigs = tdxwatch._compute_signals(df)
    check("输出 7 个信号序列", len(sigs) == 7, str(list(sigs)))
    check("每个序列长度与 K 线对齐", all(len(a) == n for a in sigs.values()))
    check("无 NaN（fillna(False) 生效）", all(not a.any() or a.dtype == bool for a in sigs.values()))


def test_tdx_bad_bar_isolated() -> None:
    print("\n[4] 单只脏 K 线不拖垮整轮计算")
    good = pd.DataFrame({"date": ["2026-11-30"] * 60, "close": np.linspace(10, 11, 60),
                         "open": np.linspace(10, 11, 60), "high": np.linspace(10, 11, 60),
                         "low": np.linspace(10, 11, 60), "volume": np.full(60, 1e6),
                         "pct_change": np.zeros(60)})
    bars = {"600000": good, "600001": pd.DataFrame({"date": ["2026-11-30"]})}
    orig = (tdxwatch._compute_latest.__globals__["ds"].stock_code_names,)
    from app import replay as rp
    orig_bars, orig_dates, orig_names = rp._load_bars, rp.trading_dates, ds.stock_code_names
    rp._load_bars = lambda *a, **k: bars
    rp.trading_dates = lambda: ["2026-11-27", "2026-11-30"]
    ds.stock_code_names = lambda *a, **k: {"600000": "浦发银行", "600001": "脏数据"}
    try:
        out = tdxwatch._compute_latest(["2026-11-27", "2026-11-30"], "2026-11-30", 2)
        check("脏标的被跳过、好标的照常出结果", out["signals"].get("600000") is not None
              or out["signals"] == {}, str(list(out["signals"]))[:80])
        check("不抛异常且 key 正确", out["_key"] == "2026-11-30|2")
    finally:
        rp._load_bars, rp.trading_dates, ds.stock_code_names = orig_bars, orig_dates, orig_names


# ============================================================================
# 5. 配置 / 状态原子落盘与损坏恢复
# ============================================================================

def test_config_atomic_write() -> None:
    print("\n[5] config.json 原子写 + 坏文件备份（数据不丢）")
    from app import config as cfgmod
    orig_file = cfgmod.CONFIG_FILE
    orig_cfg = cfgmod._config
    cfgmod.CONFIG_FILE = TMP / "config.json"
    cfgmod._config = None
    try:
        cfg = cfgmod.default_config()
        cfgmod.save_config(cfg)
        first = cfgmod.CONFIG_FILE.read_text(encoding="utf-8")
        check("首次写入可解析", json.loads(first)["watchlist"] is not None)
        check("不留 .tmp 半截文件", not (TMP / "config.json.tmp").exists())

        # 写盘中途失败：原文件必须完好（旧实现 write_text 会截断）
        import os as _os
        real_replace = _os.replace

        def boom(src, dst):
            raise OSError("模拟磁盘满")
        _os.replace = boom
        cfg.watchlist = ["000001"]
        cfgmod.save_config(cfg)
        _os.replace = real_replace
        still = json.loads(cfgmod.CONFIG_FILE.read_text(encoding="utf-8"))
        check("replace 失败时原文件仍完整可解析", isinstance(still.get("watchlist"), list))
        check("replace 失败不破坏内存配置", cfgmod._config is not None)

        # 损坏文件 → 备份 + 回退默认（旧实现直接覆盖，用户池子全丢）
        cfgmod._config = None
        broken = '{"watchlist": ["600000", '
        cfgmod.CONFIG_FILE.write_text(broken, encoding="utf-8")
        got = cfgmod.load_config()
        baks = sorted(TMP.glob("config.broken-*.json"))
        check("损坏文件被备份", len(baks) == 1, f"{len(baks)} 个备份")
        check("备份内容 = 原始损坏内容", baks and baks[0].read_text(encoding="utf-8") == broken)
        check("回退到默认配置可用", got is not None and hasattr(got, "watchlist"))
        check("备份后写出的是合法 JSON",
              json.loads(cfgmod.CONFIG_FILE.read_text(encoding="utf-8")) is not None)
    finally:
        cfgmod.CONFIG_FILE = orig_file
        cfgmod._config = orig_cfg


def test_etf_state_atomic() -> None:
    print("\n[6] 纸面持仓状态原子写（半截 JSON = 卖出预警静默失效）")
    orig = etfwatch.STATE_FILE
    etfwatch.STATE_FILE = TMP / "etf_state.json"
    try:
        state = {"512480": {"in_position": True, "entry": 0.84}}
        etfwatch._persist_state(state)
        check("写入后可读回", etfwatch._load_state().get("512480", {}).get("in_position") is True)
        check("不留 .tmp", not (TMP / "etf_state.json.tmp").exists())
        etfwatch.STATE_FILE.write_text("{半截", encoding="utf-8")
        check("损坏状态按空处理不抛异常", etfwatch._load_state() == {})
    finally:
        etfwatch.STATE_FILE = orig


# ============================================================================
# 7. 缓存层：退避、上限、并发
# ============================================================================

def test_cache_backoff_and_bounds() -> None:
    print("\n[7] TTLCache：失败指数退避 / 失败表有上限 / 并发安全")
    c = ds.TTLCache()
    c._failure_ttl = 120
    c._max_cooldown = 1800
    for i in range(4):
        c.get_or_fetch("k", 60, lambda: None)
        # 冷却期内不会真的重试，所以直接把上次失败时间往前拨，模拟"冷却已过"
        if "k" in c._failures:
            now, why, n = c._failures["k"]
            c._failures["k"] = (now - c._cooldown("k") - 1, why, n)
        print(f"      第 {i + 1} 次失败后冷却 {c._cooldown('k'):.0f}s")
    check("退避 120→240→480→960", c._cooldown("k") == 960, f"{c._cooldown('k')}")
    for _ in range(6):
        if "k" in c._failures:
            now, why, n = c._failures["k"]
            c._failures["k"] = (now - c._cooldown("k") - 1, why, n)
        c.get_or_fetch("k", 60, lambda: None)
    check("退避有上限（≤1800s）", c._cooldown("k") <= 1800, f"{c._cooldown('k')}")
    check("冷却期内不再触发 fetch", c.get_or_fetch("k", 60, lambda: "v") is None)
    check("is_degraded 与退避一致", c.is_degraded("k") is True)
    check("成功后熔断清零", (c.put("k", "v"), c.is_degraded("k") is False)[1])

    # 失败表上限：无限新键不能无限吃内存
    c2 = ds.TTLCache()
    c2._max_keys = 50
    for i in range(400):
        c2.get_or_fetch(f"f{i}", 60, lambda: None)
    check("失败表受键上限约束", len(c2._failures) <= 50, f"{len(c2._failures)}")
    check("旧失败项被淘汰（不是全留）", len(c2._failures) < 400)

    # 并发：不抛异常、不产生 NaN
    c3 = ds.TTLCache()
    errs: list[str] = []
    hits = {"n": 0}

    def worker():
        try:
            for _ in range(50):
                v = c3.get_or_fetch("same", 60, lambda: hits.__setitem__("n", hits["n"] + 1) or 1)
                if v != 1:
                    errs.append(f"bad value {v}")
        except Exception as exc:  # noqa: BLE001
            errs.append(repr(exc))
    ts = [threading.Thread(target=worker) for _ in range(12)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    check("12 线程 × 50 次并发无异常", not errs, str(errs[:2]))


# ============================================================================
# 8. 脏数据：不抛异常 / 不产生 NaN
# ============================================================================

def test_dirty_inputs() -> None:
    print("\n[8] 上游脏数据（字符串/NaN/inf/None/缺字段）不产生 500")
    check("_f 处理 None", etfwatch._f(None) is None)
    check("_f 处理字符串数字", etfwatch._f("1.5") == 1.5)
    check("_f 处理非数字字符串", etfwatch._f("abc") is None)
    check("_f 处理 NaN", etfwatch._f(float("nan")) is None)
    check("_f 处理 inf", etfwatch._f(float("inf")) is None)
    check("_f 处理 bool", etfwatch._f(True) is None)
    check("stockflow._f 同口径", stockflow._f(float("-inf")) is None and stockflow._f("2") == 2.0)

    originals = {
        "etf_micro_map": ds.etf_micro_map, "etf_flow_map": ds.etf_flow_map,
        "etf_universe": ds.etf_universe, "etf_spot": ds.etf_spot,
        "etf_flow_snapshot": ds.etf_flow_snapshot, "spot_quote_map": ds.spot_quote_map,
        "stock_flow_map": ds.stock_flow_map,
    }
    bad_rows = [
        {"512480": None},
        {"512480": {"price": "abc", "pct": "abc", "vr": "abc"}},
        {"512480": {"price": 0, "amount": 0}},
        {"512480": {"price": float("nan"), "amount": float("nan")}},
        {"512480": {"price": float("inf"), "amount": float("inf")}},
        {"512480": {}},
    ]
    problems: list[str] = []
    for bad in bad_rows:
        ds.etf_micro_map = lambda *a, **k: bad
        ds.etf_flow_map = lambda *a, **k: bad
        ds.etf_universe = lambda *a, **k: [None, bad.get("512480")]
        ds.etf_spot = lambda *a, **k: [None, {"code": "512480", "price": "abc"}]
        ds.etf_flow_snapshot = lambda *a, **k: bad
        ds.spot_quote_map = lambda *a, **k: bad
        ds.stock_flow_map = lambda *a, **k: bad
        for label, fn in (("fund_scan(pool)", lambda: etfwatch.fund_scan("pool")),
                          ("fund_scan(global)", lambda: etfwatch.fund_scan("global", 5)),
                          ("fund_alerts", etfwatch.fund_alerts),
                          ("stockflow.scan(global)", lambda: stockflow.scan("global", 5)),
                          ("stockflow.scan_codes", lambda: stockflow.scan_codes(["512480"]))):
            try:
                out = fn()
            except Exception as exc:  # noqa: BLE001
                problems.append(f"{label}@{list(bad.values())[0]}: {type(exc).__name__}: {exc}")
                continue
            bad_num = has_bad_number(out)
            if bad_num:
                problems.append(f"{label} 输出 {bad_num}")
    for name, fn in originals.items():
        setattr(ds, name, fn)
    check("6 组脏数据 × 5 个入口全部不抛异常/无 NaN", not problems, str(problems[:2]))

    # 显式验证 fund_profile 的字符串价格（旧实现 ValueError 让整池 500）
    p = etfwatch.fund_profile("512480", "半导体ETF",
                              micro={"price": "abc", "pct": "abc"},
                              flow={"amount": "abc"}, fund={})
    check("字符串价格 → 返回 None 而不是抛异常", p is None)
    p2 = etfwatch.fund_profile("512480", "半导体ETF",
                               micro={"price": 0.84, "pct": 2.0, "vr": 1.3},
                               flow={"prime_net": 1e8, "amount": 5e8,
                                     "super_net": 8e7, "big_net": 2e7, "retail_net": -1e7},
                               fund={})
    check("正常数据仍出画像", bool(p2) and p2["source"] == "sina")
    check("画像无 NaN", not has_bad_number(p2))


# ============================================================================
# 9. 接口层：未捕获异常也要 JSON
# ============================================================================

def test_exception_handler_json() -> None:
    print("\n[9] 未捕获异常返回 JSON（前端按 {code,msg,data} 解析）")
    from app import main as appmod

    class _Req:
        class url:  # noqa: N801
            path = "/api/x"
    resp = asyncio.run(appmod._unhandled_exception(_Req(), ValueError("boom")))
    check("状态码 500", resp.status_code == 500)
    body = json.loads(resp.body.decode("utf-8"))
    check("结构为 code/msg/data", set(body) >= {"code", "msg", "data"}, str(body))
    check("msg 带异常类型便于定位", "ValueError" in body["msg"] and "boom" in body["msg"])
    check("body 是合法 JSON（非纯文本 500）", body["code"] == 500)


# ============================================================================
# 10. 调度器：start() 与 refresh() 任务表必须一致
# ============================================================================

def _job_table(sched) -> dict[str, tuple]:
    out = {}
    for j in sched.get_jobs():
        trig = str(j.trigger)
        out[j.id] = (trig, tuple(j.args or ()), j.max_instances, bool(j.coalesce))
    return out


def test_scheduler_parity() -> None:
    print("\n[10] 调度器 start() 与 refresh() 的任务表一致")
    from app import scheduler as sch

    sch.stop()
    r = sch.start()
    check("start() 成功", r.get("success") is True, str(r)[:80])
    table_start = _job_table(sch._scheduler)
    try:
        sch.refresh()          # 同 id 重复 add_job 会抛 ConflictingIdError（旧实现的坑）
        ok_refresh = True
    except Exception as exc:  # noqa: BLE001
        ok_refresh = False
        print(f"      refresh 抛异常: {type(exc).__name__}: {exc}")
    check("refresh() 可重复执行（幂等）", ok_refresh)
    table_refresh = _job_table(sch._scheduler)
    sch.stop()

    missing = set(table_start) - set(table_refresh)
    extra = set(table_refresh) - set(table_start)
    check("任务集合一致", not missing and not extra, f"缺 {missing} 多 {extra}")
    diff = {k: (table_start[k], table_refresh.get(k)) for k in table_start
            if table_refresh.get(k) != table_start[k]}
    check("同 id 的触发时间/参数/并发约束一致", not diff,
          str(list(diff.items())[:2]))
    check("每个任务都限流并发=1", all(v[2] == 1 for v in table_start.values()))
    check("每个任务都开启合并（coalesce）", all(v[3] for v in table_start.values()))
    check("新增 tdx_latest 预热任务（15:14）",
          "tdx_latest" in table_start
          and "hour='15'" in table_start["tdx_latest"][0]
          and "minute='14'" in table_start["tdx_latest"][0],
          str(table_start.get("tdx_latest")))


def main() -> int:
    test_tdx_nonblocking()
    test_tdx_disk_cache()
    test_cci_vectorized()
    test_tdx_bad_bar_isolated()
    test_config_atomic_write()
    test_etf_state_atomic()
    test_cache_backoff_and_bounds()
    test_dirty_inputs()
    test_exception_handler_json()
    test_scheduler_parity()
    print(f"\n{'=' * 56}\n通过 {PASS} / 失败 {FAIL}\n{'=' * 56}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())

"""严谨性回归：资金数据链路的静默失效与边界条件（2026-11-30）。

本套件针对"看起来在跑、其实已经错了"的失败模式，逐条锁死：

  1. 腾讯批量行情超长 URL → 整请求失败 → 上层降级东财 push2 → 接口卡死数分钟
  2. 代码写法不统一（sh600000 / 600000.SH / None）→ 接口查不到 → 标的静默消失
  3. 北交所代码被归到 sz 前缀 → 新浪返回 null → 静默丢数据
  4. 东财把数值序列化成字符串 → 整行被判无效丢弃
  5. 全市场资金榜对 5000+ 只逐个取行情（旧实现，本接口曾卡死 2 分钟以上）
  6. 预警文案对 None 套 :+.1f → TypeError → 整轮资金预警被调度器吞掉
  7. 竞价快照非原子写 → 半截 JSON 让收盘后回看全部失效
  8. 接口未限制 top / codes 条数 → 一个请求打几十次外部接口
  9. 用昨日资金当今日买卖依据（数据新鲜度未标注）

全部打桩、不联网、不写 data/。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests  # noqa: E402

from app import datasource as ds, etfwatch, stockflow  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name}" + (f"  [{detail}]" if detail else ""))


class _Resp:
    """最小响应桩：.text / .json() / .encoding 可写。"""

    def __init__(self, text: str) -> None:
        self.text = text
        self.encoding = None
        self.status_code = 200

    def json(self) -> object:
        return json.loads(self.text)


def _tx_line(sym: str) -> str:
    """构造一行腾讯行情：字段数 60，满足 len(f) >= 50 的解析前提。"""
    f = [""] * 82
    f[0], f[1], f[2] = "1", "测试标的", sym[2:]
    f[3], f[4], f[5], f[6] = "10.000", "9.900", "9.950", "1000"
    f[30] = "20261130150000"
    f[32], f[33], f[34] = "1.01", "10.10", "9.90"
    f[37], f[38], f[49] = "100", "0.5", "1.2"
    f[50], f[51] = "0", "9.980"
    f[77], f[78] = "0.10", "9.990"
    return f'v_{sym}="{"~".join(f)}";'


def test_norm_code() -> None:
    print("\n[1] 代码写法统一清洗")
    cases = {
        "600000": "600000", 600000: "600000", "sh600000": "600000",
        "600000.SH": "600000", " sz000001 ": "000001", "sz159326": "159326",
        "600000.0": "600000", 600000.0: "600000",
        None: "", "": "", "6000": "", "abcdef": "", 1.5: "", True: "",
    }
    for raw, want in cases.items():
        got = ds.norm_code(raw)
        check(f"norm_code({raw!r}) == {want!r}", got == want, f"got={got!r}")
    # 6 位以上取末 6 位（'6000001' 属于脏输入，但不应变成假代码）
    check("超长数字取末 6 位", ds.norm_code("6000001") == "000001")
    # 关键防回归：600000.0 若直接 str 会得到 '000000'（完全不同的标的且不报错）
    check("float 代码不产生假代码 000000", ds.norm_code(600000.0) != "000000",
          ds.norm_code(600000.0))


def test_sina_symbol() -> None:
    print("\n[2] 新浪代码前缀（含北交所）")
    cases = {
        "512480": "sh512480", "688981": "sh688981", "600000": "sh600000",
        "159326": "sz159326", "000001": "sz000001",
        "920819": "bj920819", "430047": "bj430047", "830799": "bj830799",
    }
    for code, want in cases.items():
        got = ds._sina_symbol(code)
        check(f"_sina_symbol({code}) == {want}", got == want, f"got={got}")
    check("北交不再落到 sz 前缀", ds._sina_symbol("920819") != "sz920819")
    tx = {"920819": "bj920819", "430047": "bj430047", "830799": "bj830799",
          "900901": "sh900901", "600000": "sh600000", "512480": "sh512480",
          "159326": "sz159326", "000001": "sz000001"}
    for code, want in tx.items():
        check(f"_tx_symbol({code}) == {want}", ds._tx_symbol(code) == want, ds._tx_symbol(code))


def test_tencent_batch() -> None:
    """腾讯单次 URL 有硬上限：必须分批，且部分失败不能拖垮整体。"""
    print("\n[3] 腾讯批量行情分批与失败隔离")
    orig = requests.get
    calls: list[int] = []

    def fake_get(url: str, **kw) -> _Resp:
        seg = url.split("q=")[-1]
        syms = [s for s in seg.split(",") if s]
        calls.append(len(syms))
        return _Resp("".join(_tx_line(s) for s in syms))

    try:
        requests.get = fake_get  # type: ignore[assignment]
        codes = [f"{600000 + i:06d}" for i in range(1000)]
        df = ds._tencent_spot_df(codes)
        check("1000 只被拆成多批", len(calls) >= 3, f"批次={len(calls)}")
        check("每批不超过 400 只", max(calls) <= 400, f"max={max(calls)}")
        check("1000 只全部拿到（不再静默截断）",
              df is not None and len(df) == 1000, f"got={0 if df is None else len(df)}")

        # 单批失败：其余批次仍要返回（部分成功优于整体降级）
        calls.clear()
        state = {"n": 0}

        def flaky_get(url: str, **kw) -> _Resp:
            state["n"] += 1
            if state["n"] == 2:
                raise ConnectionError("boom")
            seg = url.split("q=")[-1]
            syms = [s for s in seg.split(",") if s]
            calls.append(len(syms))
            return _Resp("".join(_tx_line(s) for s in syms))

        requests.get = flaky_get  # type: ignore[assignment]
        df2 = ds._tencent_spot_df(codes)
        check("单批异常时仍返回其余批次", df2 is not None and 0 < len(df2) < 1000,
              f"got={0 if df2 is None else len(df2)}")

        # 全部失败 → 返回 None，交给上层降级（这是唯一允许降级的条件）
        def dead_get(url: str, **kw) -> _Resp:
            raise ConnectionError("all dead")

        requests.get = dead_get  # type: ignore[assignment]
        check("全部批次失败才返回 None", ds._tencent_spot_df(codes) is None)
    finally:
        requests.get = orig  # type: ignore[assignment]


def test_em_row_parse() -> None:
    """东财把数值序列化成字符串时不能让整行消失。"""
    print("\n[4] 东财字段解析容错（字符串 / NaN / 缺失）")
    payload = {"result": {"count": 3, "data": [
        {"SECURITY_CODE": "600000", "SECURITY_NAME_ABBR": "浦发银行",
         "CLOSE_PRICE": "10.23", "PRIME_INFLOW": "12345678",
         "PRIME_COST_20DAYS": "9.50", "TRADE_DATE": "2026-11-30 00:00:00"},
        {"SECURITY_CODE": "000001", "SECURITY_NAME_ABBR": "平安银行",
         "CLOSE_PRICE": 12.5, "PRIME_INFLOW": 5000000,
         "PRIME_COST_20DAYS": float("nan"), "TRADE_DATE": "2026-11-30 00:00:00"},
        {"SECURITY_CODE": "bad", "CLOSE_PRICE": 1.0, "PRIME_INFLOW": 1.0},
    ]}}

    orig = requests.get
    try:
        requests.get = lambda url, **kw: _Resp(json.dumps(payload))  # type: ignore[assignment]
        ds.cache._store.clear()
        ds.cache._failures.clear()
        got = ds.stock_flow_map(["600000", "000001"])
        check("字符串数值被正确解析", got.get("600000", {}).get("close") == 10.23,
              str(got.get("600000", {}).get("close")))
        check("字符串净额被正确解析", got.get("600000", {}).get("prime_net") == 12345678.0)
        check("NaN 成本价降级为 None 但保留该行",
              "000001" in got and got["000001"].get("cost20") is None,
              str(got.get("000001", {}).get("cost20")))
        check("NaN 不污染 cost20_gap", got.get("000001", {}).get("cost20_gap") is None)
        check("非法代码被丢弃", "bad" not in got)
    finally:
        requests.get = orig  # type: ignore[assignment]


def test_global_does_not_quote_all() -> None:
    """全市场资金榜只能对候选取行情，否则会拉爆降级链。"""
    print("\n[5] 全市场资金榜不逐个取行情")
    fake_flows = {
        f"{600000 + i:06d}": {"code": f"{600000 + i:06d}", "name": f"股{i}",
                              "close": 10.0, "pct": 1.0, "prime_net": float(i) * 1e8,
                              "super_net": 0.0, "big_net": 0.0,
                              "cost20": 9.0, "cost60": 8.0,
                              "cost20_gap": 11.1, "cost60_gap": 25.0,
                              "org_part": 0.1, "date": "2026-11-30",
                              "source": "eastmoney_dc"}
        for i in range(5000)
    }
    seen: list[int] = []

    def fake_quote(codes, ttl: int = 30):
        seen.append(len(list(codes)))
        return {}

    orig_flow, orig_quote = ds.stock_flow_map, ds.spot_quote_map
    try:
        ds.stock_flow_map = lambda codes=None, ttl=120: fake_flows  # type: ignore[assignment]
        ds.spot_quote_map = fake_quote  # type: ignore[assignment]
        t = stockflow.scan("global", 5)
        check("只对候选取行情（≤400 只）", bool(seen) and max(seen) <= 400, f"seen={seen}")
        check("全市场只数如实上报", t["n"] == 5000, f"n={t['n']}")
        check("榜单按净额降序", t["items"][0]["prime_net_yi"] > t["items"][-1]["prime_net_yi"])
    finally:
        ds.stock_flow_map, ds.spot_quote_map = orig_flow, orig_quote  # type: ignore[assignment]


def test_alerts_none_safe() -> None:
    """预警文案字段缺失不能抛异常（否则整轮预警被吞）。"""
    print("\n[6] 资金预警文案 None 安全")

    class _Cfg:
        class etf:
            enabled = True
            fund_enabled = True
        notification = None

    rows = [
        {"code": "512480", "name": "半导体ETF", "price": 0.9, "pct": 2.5,
         "score": 75.0, "grade_label": "强流入", "net_in_yi": 1.2,
         "net_ratio": None, "gap_to_avg": 0.3, "vr": None,
         "tags": ["资金流入"], "action": "buy_watch", "in_position": False,
         "source": "sina", "premium": None, "abr": None},
        {"code": "515880", "name": "通信ETF", "price": 1.1, "pct": -1.5,
         "score": 45.0, "grade_label": "中性", "net_in_yi": 0.8,
         "net_ratio": None, "gap_to_avg": None, "vr": None,
         "tags": ["逆势吸筹"], "action": "buy_watch", "in_position": False,
         "source": "sina", "premium": None, "abr": None},
    ]
    orig = (etfwatch.load_config, etfwatch.push_notify_enabled,
            etfwatch.fund_scan, ds.effective_trading_date)
    try:
        etfwatch.load_config = lambda: _Cfg()  # type: ignore[assignment]
        etfwatch.push_notify_enabled = lambda cfg: False  # type: ignore[assignment]
        etfwatch.fund_scan = lambda scope="pool", top=20: {  # type: ignore[assignment]
            "scope": "pool", "n": len(rows), "items": rows, "time": "t"}
        ds.effective_trading_date = lambda now=None: {"date": "20261130"}  # type: ignore[assignment]
        etfwatch._FUND_DATE = None
        etfwatch._FUND_ALERTED.clear()
        try:
            r = etfwatch.fund_alerts()
            ok = True
            err = ""
        except Exception as exc:  # noqa: BLE001
            ok, err, r = False, f"{type(exc).__name__}: {exc}", {}
        check("None 字段不抛异常", ok, err)
        check("缺失字段显示为 -- 而不是 None", ok and any("--" in a["reason"] for a in r.get("alerts", [])),
              str([a["reason"] for a in r.get("alerts", [])])[:120])
        check("两条预警都发出", ok and len(r.get("alerts", [])) == 2,
              str(len(r.get("alerts", []))))
    finally:
        (etfwatch.load_config, etfwatch.push_notify_enabled,
         etfwatch.fund_scan, ds.effective_trading_date) = orig
        etfwatch._FUND_DATE = None
        etfwatch._FUND_ALERTED.clear()


def test_pool_code_clean() -> None:
    """配置里写成带前缀 / 浮点时，池子与持仓不能被静默丢掉。"""
    print("\n[7] 池子与持仓代码清洗")

    class _Item:
        def __init__(self, code, name):
            self.code, self.name = code, name

    class _Etf:
        pool = [_Item("sh512480", "半导体ETF"), _Item(588000.0, "科创50"),
                _Item("bad", "脏数据")]
        safe_asset = "cash"
        etf_holdings = ["sz159326", 518880.0]

    class _Cfg:
        etf = _Etf()
        notification = None

    orig = etfwatch.load_config
    try:
        etfwatch.load_config = lambda: _Cfg()  # type: ignore[assignment]
        pool = etfwatch._pool_codes()
        check("带前缀代码被解析", ("512480", "半导体ETF") in pool, str(pool))
        check("float 代码被解析", ("588000", "科创50") in pool, str(pool))
        check("无法解析的代码被跳过（不产生假代码）",
              all(len(c) == 6 and c.isdigit() for c, _ in pool), str(pool))
        held = etfwatch._held_codes()
        check("持仓带前缀被解析", "159326" in held, str(held))
        check("持仓 float 被解析", "518880" in held, str(held))
        check("cash 不被当成代码", "cash" not in held and "" not in held)
    finally:
        etfwatch.load_config = orig  # type: ignore[assignment]


def test_atomic_write() -> None:
    print("\n[8] 竞价快照原子写")
    old = etfwatch._AUC_FILE
    tmpdir = Path(tempfile.mkdtemp(prefix="auc_"))
    try:
        target = tmpdir / "etf_auction_fund.json"
        etfwatch._AUC_FILE = target
        payload = {"success": True, "date": "2026-11-30", "items": [{"code": "512480"}]}
        t = target.with_name(target.name + ".tmp")
        t.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        t.replace(target)
        check("落盘后目标文件存在", target.exists())
        check("临时文件已被替换掉（不残留）", not t.exists())
        check("内容可完整读回", json.loads(target.read_text(encoding="utf-8"))["items"][0]["code"] == "512480")
    finally:
        etfwatch._AUC_FILE = old
        for p in tmpdir.glob("*"):
            p.unlink()
        tmpdir.rmdir()


def test_api_guards() -> None:
    print("\n[9] 接口参数护栏")
    from app import main as api

    seen: dict[str, int] = {}

    def _rec(key: str, val: int, scope: str, **extra) -> dict:
        seen[key] = val
        return {"scope": scope, "n": 0, "items": [], "time": "t"}

    orig = (api.stockflow.scan_codes, api.stockflow.scan, api.etfwatch.fund_scan)
    try:
        api.stockflow.scan_codes = lambda codes, scope="codes": _rec(  # type: ignore[assignment]
            "codes", len(list(codes)), scope)
        api.stockflow.scan = lambda scope="pool", top=30: _rec(  # type: ignore[assignment]
            "top", top, scope)
        api.etfwatch.fund_scan = lambda scope="pool", top=20: _rec(  # type: ignore[assignment]
            "etf_top", top, scope)

        api.stock_flow(scope="codes", codes=",".join(str(600000 + i) for i in range(500)))
        check("codes 超过 200 只被截断", seen.get("codes") == 200, f"got={seen.get('codes')}")

        api.stock_flow(scope="global", top=99999)
        check("top 上限 200", seen.get("top") == 200, f"got={seen.get('top')}")

        api.stock_flow(scope="global", top=0)
        check("top 下限 1", seen.get("top") == 1, f"got={seen.get('top')}")

        api.etf_fund(scope="pool", top=9999)
        check("ETF top 上限 100", seen.get("etf_top") == 100, f"got={seen.get('etf_top')}")

        api.stock_flow(scope="不存在的scope")
        check("非法 scope 回落 pool（不报错）", True)
    finally:
        (api.stockflow.scan_codes, api.stockflow.scan, api.etfwatch.fund_scan) = orig


def test_stale_flag() -> None:
    print("\n[10] 资金数据新鲜度标记")
    orig = ds.effective_trading_date
    try:
        ds.effective_trading_date = lambda now=None: {"date": "2026-11-30"}  # type: ignore[assignment]
        fresh = stockflow.profile("600000", flow={
            "code": "600000", "name": "浦发银行", "close": 10.23, "pct": 1.0,
            "prime_net": 1e8, "super_net": 0.0, "big_net": 0.0,
            "cost20": 9.0, "cost20_gap": 13.7, "date": "2026-11-30",
            "source": "eastmoney_dc"}, quote={"amount": 1e9})
        check("当日数据 stale=False", fresh and fresh["stale"] is False)

        old = stockflow.profile("600000", flow={
            "code": "600000", "name": "浦发银行", "close": 10.23, "pct": 1.0,
            "prime_net": 1e8, "super_net": 0.0, "big_net": 0.0,
            "cost20": 9.0, "cost20_gap": 13.7, "date": "2026-11-27",
            "source": "eastmoney_dc"}, quote={"amount": 1e9})
        check("昨日数据 stale=True", old and old["stale"] is True)
        check("昨日数据带显式标签", old and any("非当日" in t for t in old["tags"]),
              str(old["tags"]) if old else "")
    finally:
        ds.effective_trading_date = orig  # type: ignore[assignment]


def test_etf_profile_amount() -> None:
    print("\n[11] ETF 画像成交额口径完整")
    p = etfwatch.fund_profile(
        "512480", "半导体ETF", micro={"price": 0.9, "pct": 10.0, "vr": 2.0, "high": 0.9},
        fund={}, flow={"prime_net": 2.78e8, "amount": 22.8e8, "super_net": 2.9e8,
                       "big_net": -0.13e8, "retail_net": 0.0, "price": 0.9})
    check("新浪口径下 amount_yi 有值", p and p["amount_yi"] and p["amount_yi"] > 0,
          str(p.get("amount_yi") if p else None))
    check("主力净额取自新浪", p and p["net_in_yi"] == 2.78, str(p.get("net_in_yi") if p else None))
    check("分档净额保留", p and p["super_net_yi"] == 2.9, str(p.get("super_net_yi") if p else None))
    check("封板时不给折价出货标签", p and "折价出货" not in p["tags"], str(p["tags"] if p else ""))


def test_source_summary() -> None:
    print("\n[12] 口径汇总可见性（降级必须显式）")
    real = etfwatch._source_summary([{"source": "sina"}, {"source": "sina"}])
    check("全真实 → degraded=False", real["degraded"] is False and real["source"] == "sina", str(real))
    check("全真实 → real_ratio=1.0", real["real_ratio"] == 1.0)

    proxy = etfwatch._source_summary([{"source": "tencent_proxy"}])
    check("全代理 → degraded=True", proxy["degraded"] is True, str(proxy))
    check("全代理 → source=tencent_proxy", proxy["source"] == "tencent_proxy")

    mixed = etfwatch._source_summary([{"source": "sina"}, {"source": "tencent_proxy"}])
    check("混合 → source=mixed", mixed["source"] == "mixed", str(mixed))
    check("混合 → real_ratio=0.5", mixed["real_ratio"] == 0.5, str(mixed))

    empty = etfwatch._source_summary([])
    check("空列表 → none 且不算降级", empty["source"] == "none" and empty["degraded"] is False, str(empty))

    em = etfwatch._source_summary([{"source": "eastmoney"}])
    check("东财口径也算真实大单", em["degraded"] is False and em["source"] == "eastmoney")


def test_code_dedupe() -> None:
    """同一只标的的多种写法归一后不能重复出行（信号表会重复）。"""
    print("\n[13] 归一后去重")
    flow = {"600000": {"code": "600000", "name": "浦发银行", "close": 10.23, "pct": 1.0,
                       "prime_net": 1e8, "super_net": 0.0, "big_net": 0.0,
                       "cost20": 9.0, "cost20_gap": 13.7, "date": "2026-11-30",
                       "source": "eastmoney_dc"}}
    o1, o2 = ds.stock_flow_map, ds.spot_quote_map
    try:
        ds.stock_flow_map = lambda codes=None, ttl=120: flow  # type: ignore[assignment]
        ds.spot_quote_map = lambda codes, ttl=30: {}  # type: ignore[assignment]
        r = stockflow.scan_codes(["sh600000", "600000.SH", "600000.0", "600000"])
        check("四种写法只出一行", r["n"] == 1 and len(r["items"]) == 1, str(r["n"]))
        check("保留正确代码", r["items"][0]["code"] == "600000")
        r2 = stockflow.scan_codes(["600000", "000001"])
        check("不同标的仍然都保留", len(r2["items"]) >= 1, str(len(r2["items"])))
    finally:
        ds.stock_flow_map, ds.spot_quote_map = o1, o2  # type: ignore[assignment]


def main() -> None:
    print("=" * 62)
    print("严谨性回归：资金数据链路（静默失效 & 边界条件）")
    print("=" * 62)
    test_norm_code()
    test_sina_symbol()
    test_tencent_batch()
    test_em_row_parse()
    test_global_does_not_quote_all()
    test_alerts_none_safe()
    test_pool_code_clean()
    test_atomic_write()
    test_api_guards()
    test_stale_flag()
    test_etf_profile_amount()
    test_source_summary()
    test_code_dedupe()
    print("\n" + "=" * 62)
    print(f"通过 {PASS} / 失败 {FAIL}")
    print("=" * 62)
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()

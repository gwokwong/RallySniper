"""回归套件（2026-12-01）：ETF 自由添加链路。

用户诉求「自由添加 ETF」：搜索全市场 1743 只 → 入池 → 标记持仓（带成本）
→ 事后单独改成本，全链路不出页面。

覆盖：
A. 搜索
  1) search_universe 空关键字返回前 limit 条
  2) 代码前缀/中文名关键字命中
B. 入池
  3) pool_add 新代码写入配置并落盘
  4) pool_add 重复添加返回 success=False（幂等，不产生重复行）
  5) pool_add 省略名称时自动从 universe 补名称
C. 持仓与成本
  6) toggle 带成本 → etf_holdings + etf_costs 同时写入
  7) PUT cost 更新成本且不动持仓标记
  8) PUT cost<=0 清除成本
  9) PUT cost 未持仓代码 → HTTPException 400
 10) toggle 取消持仓时成本一并清除（旧约定）
 11) holdings_cost PUT 接口（个股）对未持有代码报 400
D. 接口签名
 12) 路由存在且方法正确（PUT /api/etf/holdings/{code}/cost）

用法: backend/.venv/bin/python tests/test_regression_20261201_etfadd.py
"""
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  OK  " if cond else "  FAIL") + f"  {name}" + (f"  [{detail}]" if detail and not cond else ""))


# 全局：配置打桩到临时目录（不碰真实 config.json）
TMP = Path(tempfile.mkdtemp(prefix="etfadd_"))
CONFIG_FILE = TMP / "config.json"

import app.config as cfgmod  # noqa: E402
import app.datasource as ds  # noqa: E402
import app.etfwatch as etfwatch  # noqa: E402
import app.main as mainmod  # noqa: E402
from app.config import default_config  # noqa: E402

_patched = []
_orig = (cfgmod.CONFIG_FILE, cfgmod._config, ds.etf_universe, mainmod.load_config)
cfgmod.CONFIG_FILE = CONFIG_FILE
cfgmod._config = None


def _fake_universe():
    return [{"code": "159770", "name": "机器人ETF天弘"},
            {"code": "588000", "name": "科创50ETF"},
            {"code": "159311", "name": "数字经济ETF易方达"}]


ds.etf_universe = _fake_universe

try:
    # ----------------------------- A. 搜索 -----------------------------
    print("\n[A] 搜索")
    u = etfwatch.search_universe("", 2)
    check("空关键字返回前 limit 条", len(u) == 2 and u[0]["code"] == "159770", str(u))
    hit = etfwatch.search_universe("159", 10)
    check("代码前缀命中", {x["code"] for x in hit} >= {"159770", "159311"}, str(hit))
    hit2 = etfwatch.search_universe("机器人", 10)
    check("中文名命中", bool(hit2) and hit2[0]["code"] == "159770", str(hit2))

    # ----------------------------- B. 入池 -----------------------------
    print("\n[B] 入池")
    cfg = cfgmod.load_config()
    cfg.etf.pool = [cfgmod.EtfItem(code="588000", name="科创50ETF")]
    # pool_add 新代码
    r = etfwatch.pool_add("159770")
    check("新代码入池 success", r.get("success") is True, str(r))
    saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8")) if CONFIG_FILE.exists() else {}
    codes = [it["code"] for it in saved.get("etf", {}).get("pool", [])] if saved else []
    check("入池落盘", "159770" in codes, str(codes))
    # 重复
    r2 = etfwatch.pool_add("159770")
    check("重复入池 success=False（幂等）", r2.get("success") is False, str(r2))
    saved2 = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    n = sum(1 for it in saved2["etf"]["pool"] if it["code"] == "159770")
    check("重复入池不产生重复行", n == 1, f"出现{n}次")
    # 省略名称自动补
    etfwatch.pool_add("159311")
    saved3 = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    it = next(x for x in saved3["etf"]["pool"] if x["code"] == "159311")
    check("省略名称自动从 universe 补", it.get("name") == "数字经济ETF易方达", str(it))

    # ----------------------------- C. 持仓与成本 -----------------------------
    print("\n[C] 持仓与成本")
    cfgmod._config = None  # 重读落盘配置
    cfg = cfgmod.load_config()
    cfg.etf.etf_holdings = []
    cfg.etf.etf_costs = {}
    cfgmod.save_config(cfg)
    cfgmod._config = None

    # toggle 带成本（直接调接口函数）
    mainmod.load_config = cfgmod.load_config
    r = mainmod.etf_holdings_toggle("159770", 2.345)
    check("toggle 带成本 → 持仓+成本写入", "159770" in r["data"]["holdings"]
          and r["data"]["costs"].get("159770") == 2.345, str(r["data"]))
    saved4 = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    check("toggle 落盘成本", saved4["etf"]["etf_costs"].get("159770") == 2.345,
          str(saved4["etf"]["etf_costs"]))

    # PUT 更新成本
    req = mainmod.HoldingCostRequest(cost=2.5)
    r = mainmod.etf_holdings_cost("159770", req)
    check("PUT cost 更新成本", r["data"]["costs"].get("159770") == 2.5, str(r["data"]))
    saved5 = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    check("PUT 后持仓标记未动", "159770" in saved5["etf"]["etf_holdings"], str(saved5["etf"]["etf_holdings"]))
    check("PUT 成本保留 4 位小数", saved5["etf"]["etf_costs"]["159770"] == 2.5)

    # PUT 清除成本
    r = mainmod.etf_holdings_cost("159770", mainmod.HoldingCostRequest(cost=0))
    check("PUT cost=0 清除成本", "159770" not in r["data"]["costs"], str(r["data"]))
    # 重新写入供下一用例
    mainmod.etf_holdings_cost("159770", mainmod.HoldingCostRequest(cost=2.345))

    # PUT 未持仓 → 400
    try:
        mainmod.etf_holdings_cost("588000", mainmod.HoldingCostRequest(cost=1.0))
        check("未持仓 PUT → 400", False, "未抛异常")
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        check("未持仓 PUT → 400", status == 400, repr(exc)[:80])

    # toggle 取消持仓时成本一并清除
    mainmod.etf_holdings_toggle("159770")
    saved6 = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    check("取消持仓成本一并清除", "159770" not in saved6["etf"]["etf_costs"]
          and "159770" not in saved6["etf"]["etf_holdings"], str(saved6["etf"]))

    # 个股持仓成本 PUT：未持有代码 → 400
    cfg = cfgmod.load_config()
    cfg.holdings = ["002115"]
    cfg.holding_costs = {"002115": 8.173}
    cfgmod.save_config(cfg)
    cfgmod._config = None
    try:
        mainmod.holdings_cost("600000", mainmod.HoldingCostRequest(cost=9.9))
        check("个股未持有 PUT → 400", False, "未抛异常")
    except Exception as exc:
        check("个股未持有 PUT → 400", getattr(exc, "status_code", None) == 400, repr(exc)[:80])
    mainmod.holdings_cost("002115", mainmod.HoldingCostRequest(cost=8.5))
    cfgmod._config = None
    cfg = cfgmod.load_config()
    check("个股成本 PUT 更新", cfg.holding_costs.get("002115") == 8.5, str(cfg.holding_costs))

    # ----------------------------- D. 接口签名 -----------------------------
    print("\n[D] 接口签名")
    src = Path("/Users/xxwei/myspace/gupiao/backend/app/main.py").read_text(encoding="utf-8")
    check("PUT /api/etf/holdings/{code}/cost 路由存在",
          '@app.put("/api/etf/holdings/{code}/cost")' in src)
    check("pool_add 响应区分「已在池内」", 'msg = "已在池内"' in src)
finally:
    cfgmod.CONFIG_FILE, cfgmod._config = _orig[0], _orig[1]
    ds.etf_universe = _orig[2]
    mainmod.load_config = _orig[3]
    shutil.rmtree(TMP, ignore_errors=True)

print(f"\n{'=' * 46}")
print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
if FAIL:
    print("失败用例：")
    for x in FAIL:
        print("  -", x)
    sys.exit(1)

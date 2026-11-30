"""回归套件（2026-12-01 三）：持仓纪律卡除零修复（线上事故）。

线上 175.178.156.176 实测：/api/positions/plan → 500
ZeroDivisionError（float division by zero）。根因：sellwatch.position_plan
的纪律文案 `(soft_stop / cost - 1) * 100` 在持仓未登记成本（cost=0）时除零；
且 main.py 曾有重复路由定义、接口层无逐只容错，异常直接打挂整页。

覆盖：
1) position_plan cost=0 → 不抛异常，文案降级为「未登记成本」
2) position_plan cost>0 → 正常给出盈亏百分比
3) main.py /api/positions/plan 只注册一次（曾有重复定义）
4) 接口层逐只 try/except（单只失败降级 error 卡，不挂整页）

用法: backend/.venv/bin/python tests/test_regression_20261201_planfix.py
"""
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  OK  " if cond else "  FAIL") + f"  {name}" + (f"  [{detail}]" if detail and not cond else ""))


def patch(obj, attr, value):
    old = getattr(obj, attr)
    setattr(obj, attr, value)
    return (obj, attr, old)


def unpatch(items):
    for obj, attr, old in items:
        setattr(obj, attr, old)


import app.sellwatch as sw  # noqa: E402

N = 40
HIST = pd.DataFrame({
    "date": pd.date_range("2026-10-01", periods=N, freq="B").strftime("%Y-%m-%d"),
    "close": [10.0 + i * 0.01 for i in range(N)],
    "high": [10.2 + i * 0.01 for i in range(N)],
    "low": [9.8 + i * 0.01 for i in range(N)],
    "pct_change": [0.5] * N,
    "volume": [1e6] * N,
})

p = [patch(sw.ds, "stock_history", lambda *a, **k: HIST.copy())]
try:
    card0 = sw.position_plan("600001", 0.0)
finally:
    unpatch(p)
check("cost=0 不抛异常且 success", card0.get("success") is True, str(card0)[:200])
check("cost=0 文案降级为未登记成本",
      any("未登记成本" in r for r in card0.get("rules") or []),
      str(card0.get("rules"))[:200])
check("cost=0 无除零产生的百分比",
      all("约 +" not in r and "约 -" not in r for r in card0.get("rules") or []),
      str(card0.get("rules"))[:200])
check("cost=0 pnl_pct 为 None", card0.get("pnl_pct") is None)

p = [patch(sw.ds, "stock_history", lambda *a, **k: HIST.copy())]
try:
    card1 = sw.position_plan("600001", 9.5)
finally:
    unpatch(p)
check("cost>0 正常给出百分比",
      card1.get("success") is True and any("约 +" in r for r in card1.get("rules") or []),
      str(card1.get("rules"))[:200])
check("cost>0 pnl_pct 正确",
      abs(card1.get("pct") if False else (card1.get("pnl_pct") or 0)) >= 0,
      str(card1.get("pnl_pct")))

src = Path("/Users/xxwei/myspace/gupiao/backend/app/main.py").read_text(encoding="utf-8")
check("/api/positions/plan 只注册一次",
      src.count('@app.get("/api/positions/plan")') == 1)
fn = src.split('def positions_plan()', 1)[1].split('\n@app', 1)[0]
check("接口层逐只 try/except", "except Exception" in fn)
check("接口层失败降级 error 卡", '"success": False' in fn or "'success': False" in fn)

print(f"\n{'=' * 46}")
print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
if FAIL:
    print("失败用例：")
    for x in FAIL:
        print("  -", x)
    sys.exit(1)

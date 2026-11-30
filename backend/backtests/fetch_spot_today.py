"""抓当日全市场实时快照（腾讯批量源），供"普涨日"实况画像使用。

背景：东财 push2 全市场接口在本机被限流（连接直接失败），
腾讯 qt.gtimg.cn 按码批量稳定，200 只/请求，5200 只约 26 次请求。

输出：backend/data/spot_YYYYMMDD.json
[{code,name,pct,price,pre_close,open,high,low,amount,volume_ratio,turnover,time}]
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import requests

BASE = Path("/Users/xxwei/myspace/gupiao/backend")
K5 = BASE / "data" / "kline_cache_5y"


def universe() -> list[str]:
    codes = []
    for p in K5.glob("*.csv"):
        c = p.stem.zfill(6)
        if len(c) == 6 and c.isdigit() and c.startswith(("60", "68", "00", "30")):
            codes.append(c)
    return sorted(set(codes))


def sym(c: str) -> str:
    return ("sh" if c.startswith(("6", "9")) else "sz") + c


def fetch(codes: list[str], chunk: int = 200) -> list[dict]:
    rows: list[dict] = []
    for i in range(0, len(codes), chunk):
        part = codes[i:i + chunk]
        url = "https://qt.gtimg.cn/q=" + ",".join(sym(c) for c in part)
        try:
            r = requests.get(url, timeout=12, headers={"User-Agent": "Mozilla/5.0"})
            r.encoding = "gbk"
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] chunk {i} 失败 {exc}", flush=True)
            continue
        for seg in r.text.split(";"):
            seg = seg.strip()
            if "~" not in seg:
                continue
            f = seg.split("~")
            if len(f) < 50 or not f[2]:
                continue
            def num(idx: int) -> float | None:
                try:
                    return float(f[idx])
                except Exception:  # noqa: BLE001
                    return None
            code = f[2].zfill(6)
            if code not in part:
                continue
            rows.append({
                "code": code, "name": f[1], "price": num(3), "pre_close": num(4),
                "open": num(5), "pct": num(32), "high": num(33), "low": num(34),
                "volume": num(6), "amount": (num(37) or 0) * 10000,
                "turnover": num(38), "volume_ratio": num(49), "time": f[30],
            })
        time.sleep(0.12)
    return rows


def main() -> None:
    codes = universe()
    print(f"universe={len(codes)}", flush=True)
    rows = fetch(codes)
    day = time.strftime("%Y%m%d")
    out = BASE / "data" / f"spot_{day}.json"
    out.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    up = sum(1 for r in rows if (r["pct"] or 0) > 0)
    print(f"rows={len(rows)} up={up} ({up / max(len(rows), 1) * 100:.1f}%) -> {out}")


if __name__ == "__main__":
    sys.exit(main())

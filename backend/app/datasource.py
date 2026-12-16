"""AKShare 数据源封装。

统一负责：
- 懒加载 akshare（接口发现 + 调用）
- 数据缓存（避免频繁请求被封）
- DataFrame -> JSON 安全转换
- 交易时段判断

所有行情数据来自 AKShare（东方财富等公开数据源），
本模块不内置任何写死的行情数值。
"""
from __future__ import annotations

import json
import math
import threading
import time
from datetime import datetime, date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import pandas as pd

# akshare 延迟导入：未安装时也能启动服务并给出友好提示
_ak: Any | None = None
_import_error: str | None = None


def get_ak() -> Any:
    global _ak, _import_error
    if _ak is not None:
        return _ak
    if _import_error is not None:
        raise RuntimeError(f"AKShare 不可用: {_import_error}")
    try:
        import akshare as ak  # type: ignore

        _ak = ak
        return _ak
    except Exception as exc:  # noqa: BLE001
        _import_error = str(exc)
        raise RuntimeError(f"AKShare 导入失败: {exc}") from exc


def available_function(name: str) -> Callable | None:
    """从 akshare 中按名称查找函数（精确匹配优先）"""
    ak = get_ak()
    fn = getattr(ak, name, None)
    return fn if callable(fn) else None


def find_function(*candidates: str) -> tuple[Callable, str] | None:
    """按候选名顺序查找可用接口。"""
    ak = get_ak()
    for name in candidates:
        fn = getattr(ak, name, None)
        if callable(fn):
            return fn, name
    return None


# ----------------------------- 缓存 -----------------------------

class TTLCache:
    """TTL 缓存 + 失败熔断（带锁、带键上限）。

    东方财富 push2 行情接口限流时，短时间内反复重试会延长封禁时间，
    因此对失败结果做短时缓存（circuit breaker），并对外暴露状态。

    失败还要**指数退避**：本机东财 push2 是网络层不通（不是限流），每次尝试要
    白等 18 秒。旧实现固定 120 秒后重试，等于每 2 分钟就有一次 18 秒的接口卡顿
    （/api/monitor/fund-anomalies 实测稳定 18 秒，超过前端 15 秒超时）。
    现在连续失败时冷却时间翻倍、上限 30 分钟；任何一次成功立刻清零。
    """

    # 键基数上限：按代码集合缓存的接口（如 etf_flow_xxx）长时间运行会不断产生新键。
    def __init__(self) -> None:
        self._store: dict[str, tuple[float, Any]] = {}
        self._failures: dict[str, tuple[float, str, int]] = {}   # key -> (时间, 原因, 连续次数)
        self._failure_ttl = 120   # 首次失败的冷却时长（秒），后续按 2 倍退避
        self._max_cooldown = 1800  # 冷却上限 30 分钟
        self._max_keys = 300
        self._lock = threading.RLock()

    def _cooldown(self, key: str) -> float:
        """该键当前冷却时长（秒）：120s → 240s → … → 1800s。"""
        hit = self._failures.get(key)
        n = hit[2] if hit else 1
        return min(self._failure_ttl * (2 ** max(0, n - 1)), self._max_cooldown)

    def _evict(self) -> None:
        """超出键上限时按写入时间淘汰最旧的 1/4，避免长跑进程内存单调增长。"""
        if len(self._store) > self._max_keys:
            for k, _ in sorted(self._store.items(), key=lambda kv: kv[1][0])[
                    : max(1, len(self._store) // 4)]:
                self._store.pop(k, None)
        # 失败表同样要清：旧实现只清 _store，反复失败的键（每天新代码组合都会产生
        # 新键）会永久驻留，长跑进程内存单调增长。过期的直接删，超限的按时间淘汰。
        now = time.time()
        for k in [k for k, v in self._failures.items()
                  if now - v[0] > self._max_cooldown]:
            self._failures.pop(k, None)
        if len(self._failures) > self._max_keys:
            for k, _ in sorted(self._failures.items(), key=lambda kv: kv[1][0])[
                    : max(1, len(self._failures) // 4)]:
                self._failures.pop(k, None)

    def get_or_fetch(self, key: str, ttl: int, fetcher: Callable[[], Any]) -> Any:
        now = time.time()
        with self._lock:
            cached = self._store.get(key)
            if cached and now - cached[0] < ttl:
                return cached[1]
            # 熔断中：返回上一次成功值（哪怕过期），否则返回 None
            failure = self._failures.get(key)
            if failure and now - failure[0] < self._cooldown(key):
                return cached[1] if cached else None

        # 取值在锁外执行：外部请求可能耗时数十秒，持锁会让所有线程排队
        value = fetcher()
        with self._lock:
            if value is None:
                prev = self._failures.get(key)
                self._failures[key] = (now, "fetch returned None", (prev[2] + 1) if prev else 1)
                self._evict()
            else:
                self._failures.pop(key, None)
                self._store[key] = (now, value)
                self._evict()
        return value

    def peek(self, key: str) -> Any | None:
        """读取缓存值（不过期校验），用于本地持久缓存预热。"""
        with self._lock:
            cached = self._store.get(key)
            return cached[1] if cached else None

    def put(self, key: str, value: Any) -> None:
        """直接写入缓存并清除该键的熔断状态。"""
        with self._lock:
            self._store[key] = (time.time(), value)
            self._failures.pop(key, None)
            self._evict()

    def is_degraded(self, key: str) -> bool:
        with self._lock:
            failure = self._failures.get(key)
            return bool(failure and time.time() - failure[0] < self._cooldown(key))

    def clear(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._store.clear()
                self._failures.clear()
            else:
                self._store.pop(key, None)
                self._failures.pop(key, None)


cache = TTLCache()

# 股票代码->名称的本地持久缓存；网络失败时仍能显示名称并支持搜索
CODE_NAMES_FILE = Path(__file__).resolve().parent.parent / "data" / "code_names.json"


def _load_code_names_file() -> dict[str, str]:
    try:
        raw = json.loads(CODE_NAMES_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw:
            return {str(k).strip().zfill(6): str(v).strip() for k, v in raw.items()}
    except Exception:  # noqa: BLE001
        pass
    return {}


def _save_code_names_file(mapping: dict[str, str]) -> None:
    try:
        CODE_NAMES_FILE.parent.mkdir(parents=True, exist_ok=True)
        CODE_NAMES_FILE.write_text(
            json.dumps(mapping, ensure_ascii=False), encoding="utf-8"
        )
    except Exception:  # noqa: BLE001
        pass


# ----------------------------- 工具函数 -----------------------------

def df_to_records(df: pd.DataFrame | None, limit: int | None = None) -> list[dict[str, Any]]:
    """DataFrame 转 JSON 安全的记录列表"""
    if df is None or df.empty:
        return []
    out = df.copy()
    if limit:
        out = out.head(limit)
    # NaN/Inf -> None
    out = out.astype(object).where(pd.notna(out), None)
    records = out.to_dict(orient="records")
    for row in records:
        for k, v in list(row.items()):
            if hasattr(v, "item"):
                try:
                    row[k] = v.item()
                except Exception:  # noqa: BLE001
                    row[k] = str(v)
            elif isinstance(v, (pd.Timestamp, datetime, date)):
                row[k] = v.isoformat()
    return records


def _safe_call(fn: Callable, *args: Any, **kwargs: Any) -> pd.DataFrame | None:
    """调用接口，失败时返回 None（由上层决定降级策略）"""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        print(f"[datasource] 调用 {getattr(fn, '__name__', fn)} 失败: {exc}")
        return None


# ----------------------------- 行情接口 -----------------------------

def _tencent_spot_df(codes: list[str]) -> pd.DataFrame | None:
    """腾讯批量实时行情（qt.gtimg.cn）：东财限流时的可靠按码源（快、含量比）。

    字段映射（~分隔）：1名称 2代码 3现价 4昨收 5今开 6成交量 30时间 32涨跌%
    33最高 34最低 37成交额(万) 38换手率 49量比。
    """
    try:
        import requests
    except Exception:  # noqa: BLE001
        return None
    syms = []
    for c in codes:
        c = str(c).zfill(6)
        # 沪市：60/68/9 个股 + 5 开头基金（50/51/56/58 等 ETF、LOF）
        if c.startswith(("6", "9", "5")):
            syms.append("sh" + c)
        # 深市：0/2/3 个股 + 1 开头基金（159/16/18 ETF、LOF）
        elif c.startswith(("0", "2", "3", "1")):
            syms.append("sz" + c)
        # 北交（4/8/92）腾讯无标准覆盖，跳过
    if not syms:
        return None
    # 必须分批：腾讯对单次 URL 长度有硬上限（实测 600 只 / 5399 字符成功，
    # 1000 只 / 8999 字符整请求失败返回空），不分批时一次塞全市场会拿到 None，
    # 上层随即降级到东财 push2 全市场（70 页 + 限流），接口卡死数分钟。
    # 400 只/批（约 3600 字符）留足余量，单批失败不影响其余批次。
    batches = [syms[i:i + 400] for i in range(0, len(syms), 400)]
    rows: list[dict[str, Any]] = []
    failed = 0
    for bi, batch in enumerate(batches, 1):
        try:
            resp = requests.get("https://qt.gtimg.cn/q=" + ",".join(batch),
                                timeout=8, headers={"User-Agent": "Mozilla/5.0"})
            resp.encoding = "gbk"
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"[datasource] _tencent_spot_df 第{bi}/{len(batches)}批失败: {str(exc)[:60]}")
            continue
        got = 0
        for part in resp.text.split(";"):
            part = part.strip()
            if "=" not in part or "~" not in part:
                continue
            f = part.split("~")
            if len(f) < 50 or not f[2]:
                continue
            got += 1
            rows.append({"代码": f[2].zfill(6), "名称": f[1], "最新价": f[3],
                         "涨跌幅": f[32], "昨收": f[4], "今开": f[5],
                         "最高": f[33], "最低": f[34], "成交量": f[6],
                         "成交额": str(float(f[37]) * 10000) if f[37] else "0",
                         "换手率": f[38], "量比": f[49], "行情时间": f[30],
                         "买一价": f[9]})
        if not got and len(batch) > 5:
            # 整批返回空 = 该批 URL 仍被拒 or 上游抖动，必须留痕，不能静默
            print(f"[datasource] _tencent_spot_df 第{bi}/{len(batches)}批"
                  f"（{len(batch)} 只）返回 0 行")
    if failed == len(batches):
        return None          # 全批失败才判整体失败，交给上层降级
    return pd.DataFrame(rows) if rows else None


def stock_spot(ttl: int = 30) -> pd.DataFrame | None:
    """沪深京 A 股实时行情。

    主源：东方财富 stock_zh_a_spot_em（字段全、快）
    备源：新浪 stock_zh_a_spot（东财限流时降级，列名为中文但字段较少）
    """
    def fetch() -> pd.DataFrame | None:
        em = find_function("stock_zh_a_spot_em")
        if em:
            df = _safe_call(em[0])
            if df is not None and not df.empty:
                return df

        # 新浪备用源（新版 AKShare 接口名为 stock_zh_a_spot_sina）
        # 新浪需翻约70页、耗时十几秒，单独长缓存，避免每30秒重复拉取
        sina = find_function("stock_zh_a_spot_sina", "stock_zh_a_spot")
        if sina:
            return cache.get_or_fetch("stock_spot_sina", 180,
                                      lambda: _safe_call(sina[0]))
        return None

    return cache.get_or_fetch("stock_spot", ttl, fetch)


def spot_quote_map(codes: list[str] | set[str] | None = None,
                   ttl: int = 30) -> dict[str, dict[str, Any]]:
    """实时行情按代码建索引，供昨日涨停跟进/持仓风控批量取数。

    字段：price/change_pct/open/high/low/pre_close/volume/amount/volume_ratio/turnover。
    新浪降级源没有量比字段时留 None，由上层按成交量自行估算。

    空代码列表直接返回，避免为了空结果去拉全市场行情（曾导致持有列表为空时
    /api/holdings 卡住、标的池页 Promise.all 一起挂起）。
    """
    if not codes:
        return {}
    # 腾讯按码源优先：东财限流时仍能取到最新价（熔断降级曾导致邮件发旧价——用户实测痛点）
    wanted_set = {str(c).zfill(6)[-6:] for c in codes}
    tdf = _tencent_spot_df(sorted(wanted_set))
    if tdf is not None and not tdf.empty and "代码" in tdf.columns:
        out_t: dict[str, dict[str, Any]] = {}

        def val_t(row: Any, *names: str) -> float | None:
            for n in names:
                if n in tdf.columns:
                    vv = pd.to_numeric(row[n], errors="coerce")
                    return None if pd.isna(vv) else float(vv)
            return None

        for _, row in tdf.iterrows():
            code = str(row["代码"]).zfill(6)
            if code not in wanted_set:
                continue
            out_t[code] = {
                "name": str(row.get("名称", code)).strip(),
                "price": val_t(row, "最新价"),
                "change_pct": val_t(row, "涨跌幅"),
                "open": val_t(row, "今开"),
                "high": val_t(row, "最高"),
                "low": val_t(row, "最低"),
                "pre_close": val_t(row, "昨收"),
                "volume": val_t(row, "成交量"),
                "amount": val_t(row, "成交额"),
                "volume_ratio": val_t(row, "量比"),
                "turnover": val_t(row, "换手率"),
                "source": "tencent",
                "quote_time": str(row.get("行情时间", "")),
                "bid_price": val_t(row, "买一价"),
            }
        if out_t:
            missing = wanted_set - set(out_t)
            if missing and len(missing) > 0.2 * max(1, len(wanted_set)):
                # 覆盖不全时不能静默当"已全覆盖"（旧注释如此假设，但实现是只要非空就 return）：
                # 缺失标的会拿不到价格/成交额。留痕便于定位，且调用方能用 amount=0 感知。
                print(f"[datasource] 腾讯行情覆盖不足: 请求 {len(wanted_set)} 只，"
                      f"命中 {len(out_t)} 只，缺 {len(missing)} 只")
            return out_t  # 腾讯源成功 → 用最新价（缺失标的由调用方按空值处理）
    df = stock_spot(ttl)
    if df is None or df.empty:
        return {}
    cc = next((c for c in ("代码", "code", "symbol") if c in df.columns), None)
    if not cc:
        return {}
    wanted = set(codes) if codes else None

    def val(row: Any, *names: str) -> float | None:
        for n in names:
            if n in df.columns:
                try:
                    v = pd.to_numeric(row[n], errors="coerce")
                    return None if pd.isna(v) else float(v)
                except (TypeError, ValueError):
                    return None
        return None

    out: dict[str, dict[str, Any]] = {}
    for _, row in df.iterrows():
        raw = str(row[cc]).strip()
        digits = "".join(ch for ch in raw if ch.isdigit())
        code = digits[-6:] if len(digits) >= 6 else ""
        if not code or not code.isdigit() or (wanted is not None and code not in wanted):
            continue
        out[code] = {
            "name": str(row.get("名称", code)).strip(),
            "price": val(row, "最新价"),
            "change_pct": val(row, "涨跌幅"),
            "open": val(row, "今开"),
            "high": val(row, "最高"),
            "low": val(row, "最低"),
            "pre_close": val(row, "昨收"),
            "volume": val(row, "成交量"),
            "amount": val(row, "成交额"),
            "volume_ratio": val(row, "量比"),
            "turnover": val(row, "换手率"),
            "float_cap": val(row, "流通市值"),
            "total_cap": val(row, "总市值"),
            "pe_dynamic": val(row, "市盈率-动态"),
        }
    # 量比合理性护栏：>30 视为源字段异常（2026-11-27 曾出现 86.96 的脏值——
    # 某路径把快照累计量与日K均量按不同单位/进度混算），置空走回填，回填后仍超限则保持 None
    for _q in out.values():
        _vr = _q.get("volume_ratio")
        if _vr is not None and (_vr <= 0 or _vr > 30):
            _q["volume_ratio"] = None
    # 新浪源没有量比/换手率：用日K近5日均量补算（小批量标的，缓存后开销可控）
    eff = effective_trading_date()
    for code, q in out.items():
        if q["volume_ratio"] is not None and q["turnover"] is not None:
            continue
        hist = stock_history(code, days=40)
        if hist is None or hist.empty:
            continue
        dates = [str(x)[:10].replace("-", "") for x in hist["date"]]
        # 仅盘中且该日尚未收盘时剔除最后一根；休市日整根都是收盘数据，不能剔除
        if not eff["is_closed"] and dates and dates[-1] == eff["date"] and len(hist) > 1:
            hist = hist.iloc[:-1]
        if "volume" in hist.columns:
            vols = hist["volume"].astype(float)
            avg = float(vols.tail(5).mean()) if len(vols) >= 5 else 0.0
            if q["volume_ratio"] is None and avg > 0 and q["volume"]:
                _vr_bf = round(float(q["volume"]) / avg, 2)
                if 0 < _vr_bf <= 30:  # 回填后仍超限（单位错位）则不采用
                    q["volume_ratio"] = _vr_bf
        if q["turnover"] is None and "turnover" in hist.columns and len(hist) > 0:
            tv = hist["turnover"].iloc[-1]
            if pd.notna(tv):
                q["turnover"] = round(float(tv), 2)
    return out


def limit_midpoint(bar: pd.Series) -> float:
    """日线缓存为 float32，先还原分价，再保留半分中点。"""
    return round((round(float(bar["high"]), 2) + round(float(bar["low"]), 2)) / 2, 3)


def limit_price(code: str, pre_close: float, *, down: bool = False) -> float:
    """常规限价交易日的参考价，策略识别用的近似涨幅阈值不能当作价格。"""
    rate = 30 if code.startswith(("4", "8", "92")) else 20 if code.startswith(("30", "68")) else 10
    factor = 100 - rate if down else 100 + rate
    return float((Decimal(str(pre_close)) * factor / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def fresh_quote_map(codes, target: str | None = None, *, auction: bool = False) -> dict[str, dict[str, Any]]:
    """提醒用报价。盘中沿用 90 秒窗口，午休、盘后和竞价分别校验对应场次。"""
    if not codes:
        return {}
    return validated_quotes(spot_quote_map(codes), target, auction=auction)


def validated_quotes(quotes: dict, target: str | None = None, *, auction: bool = False) -> dict:
    now = datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    today = now.strftime("%Y%m%d")
    day = (target or today).replace("-", "")
    out = {}
    for code, q in quotes.items():
        if not isinstance(q, dict):
            continue
        stamp = str(q.get("quote_time") or "")
        if len(stamp) != 14 or stamp[:8] != day or not stamp.isdigit():
            continue
        try:
            at = datetime.strptime(stamp, "%Y%m%d%H%M%S")
            price = float(q.get("open" if auction else "price"))
            pre = float(q.get("pre_close"))
        except (ValueError, TypeError):
            continue
        if at > now or not (0 < price < math.inf and 0 < pre < math.inf):
            continue
        hm = stamp[8:12]
        if auction:
            if day != today or not "0925" <= hm < "0930":
                continue
        elif day < today or now.hour >= 15:
            if hm < "1500":
                continue
        elif "1130" <= now.strftime("%H%M") < "1300":
            if hm < "1129":
                continue
        elif hm < ("1300" if now.hour >= 13 else "0930") or (now - at).total_seconds() > 90:
            continue
        out[code] = {**q, "price": price, "pre_close": pre, "change_pct": round((price / pre - 1) * 100, 2)}
    return out


def scan_bars(hist: pd.DataFrame, eff: dict, quote: dict) -> pd.DataFrame | None:
    """只用目标交易日做末根 K 线。盘中用同一笔行情重算信号和表格指标。"""
    target = eff["date"]
    last = str(hist.iloc[-1]["date"]).replace("-", "")[:8]
    stamp = str(quote.get("quote_time") or "")
    live = eff.get("market_status") in ("trading", "lunch")
    earliest = "093000" if live else "150000"
    if eff["is_closed"] or len(stamp) != 14 or not stamp.isdigit() or stamp[:8] != target or stamp[8:] < earliest:
        return hist if not live and last == target else None
    previous = hist.iloc[:-1] if last == target else hist
    if previous.empty or str(previous.iloc[-1]["date"]).replace("-", "")[:8] != eff["previous_date"]:
        return None
    if not all((quote.get(k) or 0) > 0 for k in ("price", "pre_close", "open", "high", "low", "volume")):
        return None
    # 腾讯快照成交量为手，腾讯历史为股，东财历史为手。
    volume = quote["volume"] * (100 if hist.attrs.get("source") == "tx" else 1)
    bar = {"date": f"{target[:4]}-{target[4:6]}-{target[6:]}", "close": quote["price"],
           "open": quote["open"], "high": quote["high"], "low": quote["low"],
           "volume": volume, "turnover": quote.get("turnover"), "amount": quote.get("amount"),
           "pct_change": (quote["price"] / quote["pre_close"] - 1) * 100}
    return pd.concat([previous, pd.DataFrame([bar])], ignore_index=True)


def stock_code_names(ttl: int = 86400) -> dict[str, str]:
    """A 股代码 -> 名称映射。

    按稳定性排序：本地持久缓存 > 上交所/深交所静态表 > 交易所全量表 >
    实时行情。任何一条链路成功都会写入 data/code_names.json，
    因此东财限流或单个交易所接口超时都不会让名称退化成代码。
    """
    if not cache.peek("stock_code_names"):
        persisted = _load_code_names_file()
        if persisted:
            cache.put("stock_code_names", persisted)

    def merge(df: pd.DataFrame | None, cc: str, nc: str,
              target: dict[str, str]) -> None:
        if df is None or df.empty or cc not in df.columns or nc not in df.columns:
            return
        for _, row in df[[cc, nc]].iterrows():
            code = str(row[cc]).strip().zfill(6)
            name = str(row[nc]).strip()
            if len(code) == 6 and name and name != "nan":
                target[code] = name

    def fetch() -> dict[str, str] | None:
        result: dict[str, str] = {}

        # 1) 上交所 + 深交所静态表（不走东财 push2，最稳定）
        sh = find_function("stock_info_sh_name_code")
        if sh:
            for symbol in ("主板A股", "科创板"):
                df = _safe_call(sh[0], symbol=symbol)
                merge(df, "证券代码", "证券简称", result)
        sz = find_function("stock_info_sz_name_code")
        if sz:
            merge(_safe_call(sz[0], symbol="A股列表"), "A股代码", "A股简称", result)
        if len(result) >= 3000:
            _save_code_names_file(result)
            return result

        # 2) 交易所全量表（含北交所，偶尔会因 bse.cn 超时失败，忽略即可）
        found = find_function("stock_info_a_code_name")
        if found:
            merge(_safe_call(found[0]), "code", "name", result)
        if result:
            _save_code_names_file(result)
            return result

        # 3) 实时行情补充（东财未限流时可用）
        spot = stock_spot(ttl=30)
        if spot is not None and not spot.empty:
            cc = next((c for c in ("代码", "股票代码", "code", "symbol") if c in spot.columns), None)
            nc = next((c for c in ("名称", "股票名称", "简称", "name") if c in spot.columns), None)
            if cc and nc:
                merge(spot, cc, nc, result)
        if result:
            _save_code_names_file(result)
            return result

        # 4) 最后一次读取本地文件
        return _load_code_names_file() or None

    return cache.get_or_fetch("stock_code_names", ttl, fetch) or {}


def individual_fund_flow(ttl: int = 120) -> pd.DataFrame | None:
    """个股资金流排名（今日）。

    优先东财 rank 接口，被限流时降级到同花顺 stock_fund_flow_individual_ths。
    两条链路的数据结构不同，由 analyzer 层做列兼容。
    """
    def fetch() -> pd.DataFrame | None:
        # 1) 东方财富主力净流入排名
        found = find_function(
            "stock_fund_flow_individual_rank_em",   # 新（1.20.x）
            "stock_individual_fund_flow_rank",      # 旧
            "stock_fund_flow_main_em",
        )
        if found:
            fn = found[0]
            # 根据接口签名选择合法参数，避免无意义的 TypeError 日志
            import inspect
            try:
                params = inspect.signature(fn).parameters
            except Exception:  # noqa: BLE001
                params = {}
            candidates = []
            if "indicator" in params:
                candidates.append({"indicator": "今日"})
            if "symbol" in params:
                candidates.append({"symbol": "全部股票"})
            candidates.append({})
            for kwargs in candidates:
                df = _safe_call(fn, **kwargs)
                if df is not None and not df.empty:
                    return df

        # 2) 同花顺备用（走不同服务器，通常不受东财限流影响）
        ths = find_function("stock_fund_flow_individual_ths")
        if ths:
            df = _safe_call(ths[0], symbol="即时")
            if df is not None and not df.empty:
                return df
        return None

    return cache.get_or_fetch("fund_flow", ttl, fetch)


def sector_fund_flow(ttl: int = 120) -> pd.DataFrame | None:
    """板块资金流排名（今日/行业），带同花顺备用源。"""
    def fetch() -> pd.DataFrame | None:
        found = find_function(
            "stock_fund_flow_sector_rank_em",   # 新（1.20.x）
            "stock_sector_fund_flow_rank",      # 旧
        )
        if found:
            fn = found[0]
            import inspect
            try:
                params = inspect.signature(fn).parameters
            except Exception:  # noqa: BLE001
                params = {}
            candidates = []
            if "indicator" in params and "sector_type" in params:
                candidates.append({"indicator": "今日", "sector_type": "行业资金流"})
            elif "indicator" in params:
                candidates.append({"indicator": "今日"})
            candidates.append({})
            for kwargs in candidates:
                df = _safe_call(fn, **kwargs)
                if df is not None and not df.empty:
                    return df

        # 同花顺行业/概念资金流（单位为亿）
        for name in ("stock_fund_flow_industry_ths", "stock_fund_flow_concept_ths"):
            ths = find_function(name)
            if ths:
                df = _safe_call(ths[0], symbol="即时")
                if df is not None and not df.empty:
                    return df
        return None

    return cache.get_or_fetch("sector_fund_flow", ttl, fetch)


def _board_any(*names: str) -> pd.DataFrame | None:
    """按优先级依次尝试板块接口，返回第一个非空结果。

    旧写法 ``find_function("a", "b")`` 只取第一个**存在**的函数：东财在就一直用东财，
    一旦限流就直接返回空，同花顺兜底永远不会被调用——板块页在东财限流时长期空白。
    """
    for name in names:
        found = find_function(name)
        if not found:
            continue
        df = _safe_call(found[0])
        if df is not None and not df.empty:
            return df
    return None


def industry_boards(ttl: int = 60) -> pd.DataFrame | None:
    """行业板块行情。东财 → 同花顺汇总（后者有涨跌幅/上涨家数/领涨股，但无板块代码与换手率）。"""
    return cache.get_or_fetch(
        "industry_boards", ttl,
        lambda: _board_any("stock_board_industry_name_em", "stock_board_industry_summary_ths"),
    )


def concept_boards(ttl: int = 60) -> pd.DataFrame | None:
    """概念板块行情。仅东财（同花顺概念汇总接口在本机会长时间无响应，不作兜底）。"""
    return cache.get_or_fetch(
        "concept_boards", ttl,
        lambda: _board_any("stock_board_concept_name_em"),
    )


def board_change_detail(ttl: int = 60) -> pd.DataFrame | None:
    """板块异动详情。"""
    def fetch() -> pd.DataFrame | None:
        found = find_function("stock_board_change_em")
        if not found:
            return None
        for args in ((),):
            df = _safe_call(found[0], *args)
            if df is not None and not df.empty:
                return df
        return None

    return cache.get_or_fetch("board_change", ttl, fetch)


def stock_changes(ttl: int = 30) -> pd.DataFrame | None:
    """盘口异动（分时）。"""
    def fetch() -> pd.DataFrame | None:
        found = find_function("stock_changes_em")
        if not found:
            return None
        return _safe_call(found[0])

    return cache.get_or_fetch("stock_changes", ttl, fetch)


def limit_up_pool(trade_date: str | None = None, ttl: int = 120) -> pd.DataFrame | None:
    """涨停股池。trade_date 格式 YYYYMMDD。"""
    d = trade_date or effective_trading_date()["date"]

    def fetch() -> pd.DataFrame | None:
        found = find_function("stock_zt_pool_em")
        if not found:
            return None
        return _safe_call(found[0], date=d)

    return cache.get_or_fetch(f"limit_up_{d}", ttl, fetch)


def dragon_tiger_list(start_date: str | None = None, end_date: str | None = None,
                      ttl: int = 300) -> pd.DataFrame | None:
    """龙虎榜数据。日期格式 YYYYMMDD。

    多接口兼容：优先 stock_lhb_detail_em，其次 stock_lhb_stock_detail_em 等。
    """
    # 统一口径：默认截止到行情实际对应的交易日（休市时为最近交易日）
    end = end_date or effective_trading_date()["date"]
    start = start_date or (datetime.strptime(end, "%Y%m%d") - timedelta(days=7)).strftime("%Y%m%d")
    key = f"lhb_{start}_{end}"

    def fetch() -> pd.DataFrame | None:
        ak = get_ak()
        # 明细接口签名: start_date, end_date
        for name in ("stock_lhb_detail_em", "stock_lhb_stock_detail_em"):
            fn = getattr(ak, name, None)
            if callable(fn):
                df = _safe_call(fn, start_date=start, end_date=end)
                if df is not None and not df.empty:
                    return df
        # 备选：按日期
        for name in ("stock_lhb_detail_em",):
            fn = getattr(ak, name, None)
            if callable(fn):
                df = _safe_call(fn, date=end)
                if df is not None and not df.empty:
                    return df
        return None

    return cache.get_or_fetch(key, ttl, fetch)


def stock_individual_info(symbol: str, ttl: int = 300) -> pd.DataFrame | None:
    """个股基本信息。"""
    def fetch() -> pd.DataFrame | None:
        found = find_function("stock_individual_info_em")
        if not found:
            return None
        return _safe_call(found[0], symbol=symbol)

    return cache.get_or_fetch(f"info_{symbol}", ttl, fetch)


def norm_code(value: Any) -> str:
    """任意写法 → 6 位数字代码；无法解析返回空串。

    实测旧实现的坑：'sh600000' / '600000.SH' / 'sz000001' 被直接 zfill(6) 后
    拼进接口参数，接口返回空 → 整只标的静默消失；None 会变成 '00None' 这种假代码。
    统一在这里清洗，所有对外取数入口都必须先过它。
    """
    if isinstance(value, bool):
        return ""
    if isinstance(value, float):
        # 600000.0 直接 str 会变成 "600000.0" → 数字串 "6000000" → 末 6 位 "000000"，
        # 得到一个完全不同的标的且不报错。必须先消掉小数部分。
        if not value.is_integer():
            return ""
        value = int(value)
    s = str(value).strip()
    if s.endswith(".0"):
        s = s[:-2]
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) >= 6:
        return digits[-6:]
    return ""


def _tx_symbol(code: str) -> str:
    """代码 -> 腾讯行情符号（600519 -> sh600519 / 000858 -> sz000858 / 159326 -> sz159326）。

    注意基金段：沪市 5 开头（510/512/515/588 等 ETF、LOF）走 sh，
    深市 1 开头（159 ETF、16 LOF、18 封闭）走 sz。漏掉这两段会把
    场内 ETF 判成沪市代码，腾讯返回空值（2026-11-30 实测：588000/159326
    都取不到行情，ETF 盘中预警因此整段静默）。
    """
    code = norm_code(code) or str(code).strip().zfill(6)
    # 北交所在前：92 开头同样以 "9" 起头，放在 sh 判断之后就永远走不到（实测
    # 920819 被判成 sh920819，取不到行情且不报错）。
    if code.startswith(("92", "8", "4")):
        return f"bj{code}"
    if code.startswith(("60", "68", "9", "5")):
        return f"sh{code}"
    if code.startswith(("00", "30", "20", "2", "1")):
        return f"sz{code}"
    return f"sh{code}"


def _normalize_history(df: pd.DataFrame | None, source: str) -> pd.DataFrame | None:
    """统一历史K线列名为英文，便于战法计算。

    统一列：date open close high low volume amount pct_change turnover
    """
    if df is None or df.empty:
        return None
    rename = {
        "日期": "date", "开盘": "open", "收盘": "close", "最高": "high",
        "最低": "low", "成交量": "volume", "成交额": "amount",
        "涨跌幅": "pct_change", "换手率": "turnover",
        # 腾讯源已是英文列
    }
    out = df.rename(columns={k: v for k, v in rename.items() if k in df.columns}).copy()
    for c in ("open", "close", "high", "low", "volume", "amount"):
        if c in out.columns:
            out[c] = pd.to_numeric(out[c], errors="coerce")
    out = out.dropna(subset=["open", "close", "high", "low"])
    out = out.sort_values("date").reset_index(drop=True)
    # 涨跌幅：东财直接给百分比；腾讯源需自行计算
    if "pct_change" not in out.columns or out["pct_change"].isna().all():
        out["pct_change"] = out["close"].pct_change() * 100
    out["pct_change"] = pd.to_numeric(out["pct_change"], errors="coerce").fillna(out["close"].pct_change() * 100).fillna(0)
    if "turnover" not in out.columns:
        out["turnover"] = 0.0
    out["turnover"] = pd.to_numeric(out["turnover"], errors="coerce").fillna(0)
    # 腾讯 turnover 是小数比例(0.0034)，东财是百分数(0.34)，统一为百分数
    if source == "tx":
        out["turnover"] = out["turnover"] * 100
    out.attrs["source"] = source
    return out


def stock_history(code: str, days: int = 130, ttl: int = 1800) -> pd.DataFrame | None:
    """个股日K历史（前复权），东财优先，腾讯降级。

    days: 需要的近似交易日数量（用于计算60日均线+形态，默认130≈半年）。
    统一返回列：date open close high low volume amount pct_change turnover
    """
    code = str(code).strip().zfill(6)
    # 统一口径：交易日取当日，休市/盘前取最近交易日（缓存，不会逐股请求）
    eff = effective_trading_date()
    end = eff["date"]
    intraday = eff.get("market_status") in ("trading", "lunch")
    start = (datetime.strptime(end, "%Y%m%d") - timedelta(days=int(days * 1.8) + 30)).strftime("%Y%m%d")

    def fetch() -> pd.DataFrame | None:
        # 1) 东财历史（新接口名 stock_zh_a_hist_em，走 push2his，列名全）
        stale = None
        em = find_function("stock_zh_a_hist_em", "stock_zh_a_hist")
        if em:
            try:
                import inspect
                params = inspect.signature(em[0]).parameters
                kwargs: dict[str, Any] = {"symbol": code, "period": "daily",
                                          "start_date": start, "end_date": end}
                if "adjust" in params:
                    kwargs["adjust"] = "qfq"
                df = em[0](**kwargs)
                norm = _normalize_history(df, "em")
                if norm is not None and len(norm) >= 30:
                    if intraday or str(norm["date"].iloc[-1])[:10].replace("-", "") >= end:
                        return norm
                    stale = norm  # 盘后、盘前主源仍缺最新收盘日时，继续查腾讯。
            except Exception as exc:  # noqa: BLE001
                print(f"[datasource] 东财历史K线 {code} 失败: {str(exc)[:80]}")

        # 2) 腾讯历史（不同服务器，通常不受东财限流影响）
        tx = find_function("stock_zh_a_hist_tx")
        if tx:
            try:
                sym = _tx_symbol(code)
                import inspect
                params = inspect.signature(tx[0]).parameters
                kwargs = {"symbol": sym, "start_date": start.replace("-", ""), "end_date": end}
                if "adjust" in params:
                    kwargs["adjust"] = "qfq"
                df = tx[0](**kwargs)
                norm = _normalize_history(df, "tx")
                if norm is not None and len(norm) >= 30:
                    if stale is not None and str(norm["date"].iloc[-1])[:10] <= str(stale["date"].iloc[-1])[:10]:
                        return stale
                    return norm
            except Exception as exc:  # noqa: BLE001
                print(f"[datasource] 腾讯历史K线 {code} 失败: {str(exc)[:80]}")
        return stale

    return cache.get_or_fetch(f"hist_{code}_{end}_{days}_{intraday}", ttl, fetch)


def _normalize_minutes(df: pd.DataFrame | None) -> pd.DataFrame | None:
    """把新浪/东财分钟K线统一为 date/time/open/high/low/close/volume，只保留最近一个交易日。"""
    if df is None or df.empty:
        return None
    tcol = next((c for c in ("day", "时间", "date", "time") if c in df.columns), None)
    ocol = next((c for c in ("open", "开盘") if c in df.columns), None)
    hcol = next((c for c in ("high", "最高") if c in df.columns), None)
    lcol = next((c for c in ("low", "最低") if c in df.columns), None)
    ccol = next((c for c in ("close", "收盘") if c in df.columns), None)
    vcol = next((c for c in ("volume", "成交量") if c in df.columns), None)
    if not all((tcol, ocol, hcol, lcol, ccol, vcol)):
        return None
    out = df[[tcol, ocol, hcol, lcol, ccol, vcol]].copy()
    out.columns = ["datetime", "open", "high", "low", "close", "volume"]
    out["datetime"] = out["datetime"].astype(str)
    out["date"] = out["datetime"].str.slice(0, 10)
    last_day = out["date"].max()
    out = out[out["date"] == last_day].copy()
    out["time"] = out["datetime"].str.slice(11, 16)
    for col in ("open", "high", "low", "close", "volume"):
        out[col] = pd.to_numeric(out[col], errors="coerce")
    out = out.dropna(subset=["open", "high", "low", "close"])
    if out.empty:
        return None
    return out[["date", "time", "open", "high", "low", "close", "volume"]].reset_index(drop=True)


def stock_intraday_minutes(code: str, period: str = "5", ttl: int = 300) -> pd.DataFrame | None:
    """个股日内分钟K线：新浪优先（不走东财 push2，规避限流），东财降级。

    period: 1/5/15/30/60 分钟。返回最近一个交易日的分钟K线。
    """
    code = str(code).strip().zfill(6)
    period = str(period) if str(period) in ("1", "5", "15", "30", "60") else "5"

    def fetch() -> pd.DataFrame | None:
        sina = find_function("stock_zh_a_hist_min_sina")
        if sina:
            try:
                df = sina[0](symbol=_tx_symbol(code), period=period, adjust="")
                norm = _normalize_minutes(df)
                if norm is not None and len(norm) >= 5:
                    return norm
            except Exception as exc:  # noqa: BLE001
                print(f"[datasource] 新浪分钟K线 {code}/{period} 失败: {str(exc)[:80]}")

        em = find_function("stock_zh_a_hist_min_em")
        if em:
            try:
                # 休市时取最近交易日，避免用周末日期请求分钟线拿到空数据
                today = datetime.strptime(effective_trading_date()["date"], "%Y%m%d").strftime("%Y-%m-%d")
                df = em[0](symbol=code, period=period,
                           start_date=f"{today} 09:00:00", end_date=f"{today} 15:30:00",
                           adjust="")
                norm = _normalize_minutes(df)
                if norm is not None and len(norm) >= 5:
                    return norm
            except Exception as exc:  # noqa: BLE001
                print(f"[datasource] 东财分钟K线 {code}/{period} 失败: {str(exc)[:80]}")
        return None

    return cache.get_or_fetch(f"intraday:{code}:{period}", ttl, fetch)


# ----------------------------- 全市场扫描支撑 -----------------------------

def _trading_dates_back(days: int, as_of: date | None = None) -> list[str]:
    """优先使用交易日历。盘中指数日线可能还停留在前一交易日。"""
    as_of = as_of or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    cutoff = as_of.strftime("%Y%m%d")
    try:
        first, last, calendar = _local_trade_dates()
        if first <= cutoff <= last:
            return sorted(d for d in calendar if d <= cutoff)[-days:]
    except (ImportError, OSError, ValueError, TypeError):
        pass
    found = find_function("stock_zh_index_daily_em", "stock_zh_index_daily")
    if found:
        df = _safe_call(found[0], symbol="sh000001")
        if df is not None and not df.empty:
            col = "date" if "date" in df.columns else df.columns[0]
            dates = [str(x)[:10].replace("-", "") for x in df[col].tail(days + 5).tolist()]
            dates = [d for d in dates if len(d) == 8 and d.isdigit() and d <= cutoff]
            return dates[-days:]
    # 降级：自然日回溯（周末跳过，法定节假日可能多取几次空涨停池，不影响结果）
    from datetime import timedelta
    out: list[str] = []
    cur = as_of
    while len(out) < days:
        if cur.weekday() < 5:
            out.append(cur.strftime("%Y%m%d"))
        cur -= timedelta(days=1)
    return list(reversed(out))


def limit_up_pool_codes(days: int = 20, end_date: str | None = None,
                        ttl: int = 1800) -> tuple[list[str], dict[str, str], dict[str, float]]:
    """截止 end_date 的近 N 个交易日在涨停池出现过的股票（去重）。

    涨停回调战法的前提是「近期涨停过」（首板或连板均可），因此只需扫描
    近期涨停池股票，而非全市场 5000+ 只。返回 (代码列表, 代码->名称, 代码->最新价)。
    最新价取涨停池里最近一次记录的价格，用于价格区间筛选。

    end_date 为空时取最近交易日；非交易日扫描应显式传入有效交易日，
    避免把休市日当作候选窗口的终点。缓存按截止日隔离，跨日不串数据。
    """
    cutoff = str(end_date).strip() if end_date else ""
    cache_key = f"limitup_pool_codes:{days}:{cutoff or 'latest'}"

    def fetch() -> tuple[list[str], dict[str, str], dict[str, float]] | None:
        fn = find_function("stock_zt_pool_em")
        if not fn:
            return None
        codes: dict[str, str] = {}
        prices: dict[str, float] = {}
        dates = _trading_dates_back(days + 10)
        if cutoff:
            dates = [d for d in dates if d <= cutoff]
        dates = dates[-days:]
        for d in dates:
            df = _safe_call(fn[0], date=d)
            if df is None or df.empty or "代码" not in df.columns:
                continue
            nc = "名称" if "名称" in df.columns else None
            pc = "最新价" if "最新价" in df.columns else None
            for _, row in df.iterrows():
                code = str(row["代码"]).strip().zfill(6)
                if not code.isdigit():
                    continue
                codes[code] = str(row[nc]).strip() if nc else code
                if pc:
                    try:
                        prices[code] = float(row[pc])
                    except (TypeError, ValueError):
                        pass
        if not codes:
            return None
        return list(codes.keys()), codes, prices

    result = cache.get_or_fetch(cache_key, ttl, fetch)
    return result if result else ([], {}, {})


def limit_up_pool_detail(trade_date: str, ttl: int = 3600) -> list[dict[str, Any]]:
    """指定交易日涨停池明细（代码/名称/连板数/所属行业/炸板次数/封板资金）。"""
    key = f"limitup_pool_detail:{trade_date}"

    def fetch() -> list[dict[str, Any]] | None:
        fn = find_function("stock_zt_pool_em")
        if not fn:
            return None
        df = _safe_call(fn[0], date=trade_date)
        if df is None or df.empty or "代码" not in df.columns:
            return None
        out: list[dict[str, Any]] = []
        for _, row in df.iterrows():
            code = str(row["代码"]).strip().zfill(6)
            if not code.isdigit():
                continue
            def num(col: str) -> float:
                try:
                    v = pd.to_numeric(row[col], errors="coerce")
                    return 0.0 if pd.isna(v) else float(v)
                except (KeyError, TypeError, ValueError):
                    return 0.0
            out.append({
                "code": code,
                "name": str(row.get("名称", code)).strip(),
                "industry": str(row.get("所属行业", "--")).strip(),
                "streak": int(num("连板数")),
                "break_count": int(num("炸板次数")),
                "first_seal": str(row.get("首次封板时间", "")).strip(),
                "seal_fund": num("封板资金"),
                "float_mv": num("流通市值"),
                "limit_price": num("最新价"),
            })
        return out or None

    result = cache.get_or_fetch(key, ttl, fetch)
    return result or []


def _date_label(d: str) -> str:
    """YYYYMMDD -> 2026-11-20 周五（无法解析时原样返回）。"""
    try:
        wd = "周" + "一二三四五六日"[datetime.strptime(d, "%Y%m%d").weekday()]
        return f"{d[:4]}-{d[4:6]}-{d[6:]} {wd}"
    except (ValueError, IndexError):
        return d


@lru_cache(maxsize=1)
def _local_trade_dates() -> tuple[str, str, frozenset[str]]:
    from akshare.datasets import get_data_file
    dates = frozenset(json.loads(get_data_file("calendar.json").read_text(encoding="utf-8")))
    return min(dates), max(dates), dates


def is_trading_day() -> bool:
    """自动任务按上海自然日判断。盘前行情仍属于昨天，不能以行情日期代替开市日历。"""
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    if now.weekday() >= 5:
        return False
    today = now.strftime("%Y%m%d")
    try:
        first, last, dates = _local_trade_dates()
        if first <= today <= last:
            return today in dates
    except (ImportError, OSError, ValueError, TypeError):
        pass

    # 跨年后本地日历可能尚未更新。只接受覆盖当天的日历，查询失败由 TTLCache 退避重试。
    def fetch() -> bool | None:
        try:
            found = find_function("calendar_trade_date_hist_sina", "tool_trade_date_hist_sina")
            df = _safe_call(found[0]) if found else None
            if df is not None and "trade_date" in df:
                days = {str(d)[:10].replace("-", "") for d in df["trade_date"]}
                days = {d for d in days if len(d) == 8 and d.isdigit()}
                if days and min(days) <= today <= max(days):
                    return today in days
        except RuntimeError as exc:
            print(f"[datasource] 交易日历不可用: {exc}")
        print(f"[datasource] 无法确认 {today} 是否开市，暂停自动推送，稍后重试")
        return None

    return cache.get_or_fetch(f"trading_day_{today}", 86400, fetch) is True


def effective_trading_date(now: datetime | None = None) -> dict[str, Any]:
    """按上海日期和交易时段隔离缓存，开盘后不沿用盘前的昨日行情。"""
    if now is not None:
        return _effective_trading_date_impl(now)
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    key = f"effective_trading_date:{now:%Y%m%d}:{market_status(now)['status']}"
    return cache.get_or_fetch(key, 300, lambda: _effective_trading_date_impl(now))


def _effective_trading_date_impl(now: datetime) -> dict[str, Any]:
    """开盘前取严格早于今天的交易日，开盘后按交易日历切换。"""
    market = market_status(now)
    today = now.strftime("%Y%m%d")
    dates = _trading_dates_back(8, now.date())
    if today not in dates and market["status"] != "closed":
        market = {**market, "status": "closed", "label": "休市（节假日）"}
    if market["status"] == "pre_open":
        dates = [d for d in dates if d < today]
    target = dates[-1] if dates else today
    return {
        "date": target,
        "session_date": today,
        "previous_date": dates[-2] if len(dates) >= 2 else None,
        "label": _date_label(target),
        "is_closed": market["status"] in ("closed", "pre_open"),
        "market_status": market["status"],
        "market_label": market["label"],
    }


def previous_trading_date() -> str:
    """最近一个已收盘的交易日（YYYYMMDD）。"""
    dates = _trading_dates_back(4)
    today = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
    if dates and dates[-1] == today:
        return dates[-2] if len(dates) >= 2 else dates[-1]
    return dates[-1] if dates else today


def followup_date_pair(now: datetime | None = None) -> dict[str, str]:
    """「昨日涨停跟进」的日期对：涨停基准日 + 表现观察日。

    语义（用户口径）：今天看昨天的。表现观察日 = 行情接口当前实际反映的交易日；
    涨停基准日 = 表现观察日的前一个交易日。取基准日涨停池，看这些股票在观察日的表现。

    - 交易日盘中/午休/盘后：表现观察日 = 当日（如周五看周四涨停股在周五的表现）；
    - 交易日盘前、周末、节假日：行情接口反映最近已收盘交易日，表现观察日 = 该交易日
      （如周六看周四涨停股在周五收盘的表现，而不是周五涨停股自己跟自己比）。

    返回 base_date/observe_date（YYYYMMDD）及带星期几的中文标签。
    """
    now = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    dates = _trading_dates_back(8, now.date())

    # 表现观察日 = 行情接口当前实际对应的交易日（与全市场扫描统一口径）
    observe = effective_trading_date(now)["date"]

    # 涨停基准日 = 表现观察日的前一个交易日
    base: str | None = None
    if observe in dates:
        idx = dates.index(observe)
        if idx >= 1:
            base = dates[idx - 1]
    if base is None:
        earlier = [d for d in dates if d < observe]
        base = earlier[-1] if earlier else (dates[-1] if dates else observe)

    return {
        "base_date": base,
        "observe_date": observe,
        "base_label": _date_label(base),
        "observe_label": _date_label(observe),
    }


def industry_map_full(ttl: int = 43200) -> dict[str, str]:
    """全市场代码→行业映射（业绩报表「所处行业」，东财 datacenter 口径）。

    与 push2 行情接口限流隔离；未披露财报的股票（次新等）缺失，
    板块聚合检测自动忽略缺失个股。12小时缓存。
    """
    def fetch() -> dict[str, str] | None:
        fn = find_function("stock_yjbb_em")
        if not fn:
            return None
        out: dict[str, str] = {}
        for rd in ("20260930", "20260630"):  # 最新已披露报告期优先
            df = _safe_call(fn[0], date=rd)
            if df is None or df.empty:
                continue
            for _, row in df.iterrows():
                code = str(row.get("股票代码", "")).strip().zfill(6)
                ind = str(row.get("所处行业", "")).strip()
                if code.isdigit() and ind:
                    out.setdefault(code, ind)
            if out:
                break
        return out or None

    return cache.get_or_fetch("industry_map_full", ttl, fetch) or {}


def fund_flow_map(ttl: int = 180) -> dict[str, dict[str, float | str]]:
    """全市场个股资金流映射：代码 -> 净额/流入/流出/换手/涨跌幅。

    优先同花顺（一次拿全市场约 5200 只，不受东财 push2 限流影响），
    东财 rank 接口作为补充。数值统一为「元」，便于前端展示万/亿。
    """
    def fetch() -> dict[str, dict[str, float | str]] | None:
        result: dict[str, dict[str, float | str]] = {}
        ths = find_function("stock_fund_flow_individual_ths")
        if ths:
            df = _safe_call(ths[0], symbol="即时")
            if df is not None and not df.empty and "股票代码" in df.columns:
                def num(row: Any, *cols: str) -> float:
                    for c in cols:
                        if c in df.columns:
                            try:
                                v = row[c]
                                if isinstance(v, str):
                                    v = v.replace(",", "")
                                    if v.endswith("亿"):
                                        return float(v[:-1]) * 1e8
                                    if v.endswith("万"):
                                        return float(v[:-1]) * 1e4
                                return float(v)
                            except (TypeError, ValueError):
                                return 0.0
                    return 0.0
                for _, row in df.iterrows():
                    code = str(row["股票代码"]).strip().zfill(6)
                    if not code.isdigit():
                        continue
                    result[code] = {
                        "net": num(row, "净额"),
                        "inflow": num(row, "流入资金"),
                        "outflow": num(row, "流出资金"),
                        "turnover": num(row, "换手率"),
                        "change_pct": num(row, "涨跌幅"),
                        "price": num(row, "最新价"),
                        "source": "ths",
                    }
        if result:
            return result
        # 降级：东财 rank（列结构随版本变化，尽量兼容）
        em = find_function("stock_fund_flow_individual_rank_em")
        if em:
            import inspect
            kwargs: dict[str, Any] = {}
            try:
                if "indicator" in inspect.signature(em[0]).parameters:
                    kwargs = {"indicator": "今日"}
            except Exception:  # noqa: BLE001
                pass
            df = _safe_call(em[0], **kwargs)
            if df is not None and not df.empty:
                cc = next((c for c in ("代码", "股票代码") if c in df.columns), None)
                if cc:
                    for _, row in df.iterrows():
                        code = str(row[cc]).strip().zfill(6)
                        if not code.isdigit():
                            continue
                        def g(*names: str) -> float:
                            for n in names:
                                if n in df.columns:
                                    try:
                                        return float(str(row[n]).replace(",", ""))
                                    except (TypeError, ValueError):
                                        return 0.0
                            return 0.0
                        result[code] = {
                            "net": g("主力净流入-净额", "主力净流入"),
                            "inflow": g("主力流入"),
                            "outflow": g("主力流出"),
                            "turnover": 0.0,
                            "change_pct": g("今日涨跌幅"),
                            "price": 0.0,
                            "source": "em",
                        }
        return result or None

    return cache.get_or_fetch("fund_flow_map", ttl, fetch) or {}


def enrich_market_metrics(code: str, hist: Any,
                          flows: dict[str, dict[str, float | str]] | None = None,
                          names: dict[str, str] | None = None) -> dict[str, Any]:
    """从日K与资金流映射补齐单个股票的展示指标。"""
    flows = flows if flows is not None else fund_flow_map()
    names = names if names is not None else stock_code_names()
    metrics: dict[str, Any] = {
        "name": names.get(code, code),
        "volume_ratio": None,
        "turnover": None,
        "net_inflow": None,
        "inflow": None,
        "outflow": None,
    }
    if hist is not None and not getattr(hist, "empty", True) and "volume" in hist.columns:
        try:
            vols = hist["volume"].astype(float)
            cur_vol = float(vols.iloc[-1])
            base = float(vols.iloc[-6:-1].mean()) if len(vols) >= 6 else 0.0
            if base > 0:
                metrics["volume_ratio"] = round(cur_vol / base, 2)
            if "turnover" in hist.columns:
                tv = hist["turnover"].iloc[-1]
                if pd.notna(tv):
                    # _normalize_history 已统一为百分数（腾讯源 ×100、东财原本即百分数），
                    # 这里不能再乘 100，否则会出现 463% 这类异常值。
                    metrics["turnover"] = round(float(tv), 2)
        except (TypeError, ValueError, IndexError):
            pass
    flow = flows.get(code)
    if flow:
        try:
            metrics["net_inflow"] = round(float(flow["net"]), 2)
            metrics["inflow"] = round(float(flow["inflow"]), 2)
            metrics["outflow"] = round(float(flow["outflow"]), 2)
            if metrics["turnover"] is None and float(flow.get("turnover", 0)) > 0:
                metrics["turnover"] = round(float(flow["turnover"]), 2)
        except (TypeError, ValueError, KeyError):
            pass
    return metrics


# ----------------------------- 交易时段 -----------------------------

def market_status(now: datetime | None = None) -> dict[str, Any]:
    """判断 A 股市场状态（北京时间，忽略法定节假日细节）。"""
    now = now or datetime.now(ZoneInfo("Asia/Shanghai"))
    weekday = now.weekday()
    t = now.time()
    is_weekday = weekday < 5

    morning_open = datetime.strptime("09:30", "%H:%M").time()
    morning_close = datetime.strptime("11:30", "%H:%M").time()
    afternoon_open = datetime.strptime("13:00", "%H:%M").time()
    afternoon_close = datetime.strptime("15:00", "%H:%M").time()

    if not is_weekday:
        status, label = "closed", "休市（周末）"
    elif morning_open <= t <= morning_close or afternoon_open <= t <= afternoon_close:
        status, label = "trading", "交易中"
    elif morning_close < t < afternoon_open:
        status, label = "lunch", "午间休市"
    elif t < morning_open:
        status, label = "pre_open", "盘前"
    else:
        status, label = "after_hours", "盘后"

    return {
        "status": status,
        "label": label,
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%H:%M:%S"),
        "timezone": "Asia/Shanghai",
    }


def market_regime(ma_period: int = 20, slope_lookback: int = 5,
                  index_code: str = "sh000001", use_cache: bool = True) -> dict[str, Any]:
    """大盘环境：指数是否站上MA20、MA20是否向上（带10分钟缓存）。

    腾讯/sina 指数日线稳定且不限流（东财 push2 常被限流），优先腾讯。
    返回 bull=强市、close/ma/ma_prev/slope、label，供扫描层做开仓闸门。
    取数失败时返回 bull=False 但 degraded=True，由调用方决定是否降级放行。
    """
    eff = effective_trading_date()
    valid_days = {eff['date']}
    if eff['market_status'] in ('trading', 'lunch'):
        valid_days.add(eff['previous_date'])
    key = f"market_regime:{index_code}:{ma_period}:{slope_lookback}:{eff['date']}:{eff['market_status']}"
    def fetch() -> dict[str, Any]:
        df: pd.DataFrame | None = None
        for name in ("index_zh_daily_tx", "index_zh_daily_sina", "index_zh_daily_em"):
            fn = find_function(name)
            if not fn:
                continue
            try:
                got = _safe_call(fn[0], symbol=index_code)
                if got is not None and len(got) >= ma_period + slope_lookback + 2:
                    if str(got['date'].iloc[-1])[:10].replace('-', '') not in valid_days:
                        continue
                    df = got
                    break
            except Exception:  # noqa: BLE001
                continue
        if df is None:
            return {"bull": False, "degraded": True, "reason": "指数日线不可用",
                    "close": None, "ma": None, "slope": None, "label": "未知"}
        c = df["close"].astype(float).reset_index(drop=True)
        close = float(c.iloc[-1])
        ma = float(c.iloc[-ma_period:].mean())
        ma_prev = float(c.iloc[-ma_period - slope_lookback:-slope_lookback].mean())
        slope = (ma - ma_prev) / ma_prev if ma_prev else 0.0
        above = close >= ma
        rising = slope >= 0
        bull = bool(above and rising)
        label = "强市" if bull else ("弱势·破均线" if not above else "弱势·均线向下")
        return {"bull": bull, "degraded": False, "close": round(close, 2),
                "ma": round(ma, 2), "slope": round(slope * 100, 3),
                "above_ma": above, "rising_ma": rising, "label": label,
                "date": str(df["date"].iloc[-1])[:10]}
    if use_cache:
        return cache.get_or_fetch(key, 600, fetch)
    return fetch()


def ignition_premium(trade_date: str | None = None, ttl: int = 600) -> dict[str, Any]:
    """情绪点火指标：上一交易日涨停池股票今日的涨幅中位数/均值(%)。

    背景（2026-11-21 三个月全市场 2014 笔信号回测）：昨日涨停股今日的
    溢价是「情绪点火」探测器——点火日（中位溢价≥3%）买入信号胜率 44.9%
    （基线 22.8%），配合洗盘反包单战法 64.5%、平均收益 +5.36%（基线
    -3.92%）。8/9/10 月点火日分别为 6/21、4/21、2/17 天，即约 1/4 的
    交易日是情绪点火日，其余日子追高信号系统性亏钱。

    盘中扫描取实时涨幅（近似当日收盘溢价），休市时即收盘涨幅。
    trade_date: 数据交易日（eff['date']），取其前一交易日的涨停池。
    数据不可用时返回 degraded=True，由调用方决定放行（不阻塞扫描）。
    """
    trade_date = (trade_date or effective_trading_date()["date"]).replace("-", "")
    key = f"ignition_premium:{trade_date}:{market_status()['status']}"

    def fetch() -> dict[str, Any] | None:
        dates = [d for d in _trading_dates_back(10) if not trade_date or d <= trade_date]
        if len(dates) < 2:
            return None
        prev_day = dates[-2]
        detail = limit_up_pool_detail(prev_day, ttl=3600)
        if not detail:
            return None
        codes = [x["code"] for x in detail if x.get("code")]
        if not codes:
            return None
        quotes = fresh_quote_map(codes, trade_date)
        vals: list[float] = []
        for c in codes:
            q = quotes.get(c)
            if not q:
                continue
            try:
                vals.append(float(q.get("change_pct")))
            except (TypeError, ValueError):
                continue
        if not vals:
            return None
        return {"prev_date": prev_day, "n": len(vals),
                "median": round(float(pd.Series(vals).median()), 2),
                "mean": round(sum(vals) / len(vals), 2)}

    result = cache.get_or_fetch(key, min(ttl, 90), fetch)
    if result and not cache.is_degraded(key):
        return {**result, "degraded": False}
    return {"prev_date": None, "n": 0, "median": None, "mean": None,
            "degraded": True, "reason": "涨停池/行情不可用，点火闸门放行"}


def health() -> dict[str, Any]:
    """数据源健康状态"""
    result: dict[str, Any] = {
        "akshare_installed": False,
        "version": None,
        "interfaces": {},
        "error": None,
    }
    try:
        ak = get_ak()
        result["akshare_installed"] = True
        result["version"] = getattr(ak, "__version__", "unknown")
        for name in (
            "stock_zh_a_spot_em", "stock_fund_flow_individual_rank_em",
            "stock_board_industry_name_em", "stock_board_concept_name_em",
            "stock_lhb_detail_em", "stock_changes_em", "stock_zt_pool_em",
            "stock_fund_flow_sector_rank_em", "stock_board_change_em",
        ):
            result["interfaces"][name] = callable(getattr(ak, name, None))
    except Exception as exc:  # noqa: BLE001
        result["error"] = str(exc)

    # 实际接口调用层面：行情源可能被临时限流，健康状态要如实反映
    result["spot_degraded"] = cache.is_degraded("stock_spot")
    result["fund_degraded"] = cache.is_degraded("fund_flow")
    result["board_degraded"] = cache.is_degraded("industry_boards") or cache.is_degraded("concept_boards")
    result["degraded"] = any([
        result["spot_degraded"],
        result["fund_degraded"],
        result["board_degraded"],
    ])
    return result


# ----------------------------- ETF 场内基金 -----------------------------

def _etf_symbol_sina(code: str) -> str:
    c = str(code).zfill(6)
    return ("sh" if c.startswith(("5", "6")) else "sz") + c


def _normalize_etf_hist(df: pd.DataFrame | None) -> pd.DataFrame | None:
    """东财/新浪 ETF 日K → 与个股日线同列名（mainwave._indicators 可零改动复用）。

    新浪兜底无复权且缺成交额/换手率，置 NaN（degraded 由调用方按列缺失判断）。
    """
    if df is None or df.empty:
        return None
    out = pd.DataFrame()
    if "日期" in df.columns:  # 东财 fund_etf_hist_em
        out["date"] = df["日期"].astype(str)
        out["open"] = df["开盘"].astype(float)
        out["close"] = df["收盘"].astype(float)
        out["high"] = df["最高"].astype(float)
        out["low"] = df["最低"].astype(float)
        out["volume"] = df["成交量"].astype(float)
        out["amount"] = df["成交额"].astype(float)
        out["pct_change"] = df["涨跌幅"].astype(float)
        out["turnover"] = df["换手率"].astype(float)
    elif "date" in df.columns:  # 新浪 fund_etf_hist_sina（不复权兜底）
        out["date"] = df["date"].astype(str)
        for k in ("open", "close", "high", "low", "volume"):
            out[k] = df[k].astype(float)
        out["pct_change"] = out["close"].pct_change() * 100
        out["amount"] = float("nan")
        out["turnover"] = float("nan")
    else:
        return None
    return out.sort_values("date").reset_index(drop=True)


def etf_history(code: str, days: int = 250, ttl: int = 1800) -> pd.DataFrame | None:
    """ETF 日K（东财 qfq → 新浪兜底），列名与个股日线一致，TTL 缓存 + 熔断。"""
    code = str(code).zfill(6)
    key = f"etf_hist_{code}_{days}"

    def fetch() -> pd.DataFrame | None:
        try:
            ak = get_ak()
            start = (datetime.now() - timedelta(days=int(days * 1.8) + 40)).strftime("%Y%m%d")
            end = datetime.now().strftime("%Y%m%d")
            df = _safe_call(ak.fund_etf_hist_em, code, period="daily",
                            start_date=start, end_date=end, adjust="qfq")
            out = _normalize_etf_hist(df)
            if out is not None and len(out) >= 20:
                return out
        except Exception as exc:  # noqa: BLE001
            print(f"[datasource] etf_history 东财失败 {code}: {str(exc)[:60]}")
        try:
            ak = get_ak()
            df = _safe_call(ak.fund_etf_hist_sina, _etf_symbol_sina(code))
            out = _normalize_etf_hist(df)
            if out is not None:
                out = out.tail(max(days, 60)).reset_index(drop=True)
            return out
        except Exception as exc:  # noqa: BLE001
            print(f"[datasource] etf_history 新浪兜底失败 {code}: {str(exc)[:60]}")
        return None

    return cache.get_or_fetch(key, ttl, fetch)


def etf_spot(ttl: int = 30) -> list[dict[str, Any]]:
    """全市场场内 ETF 实时快照（东财单接口，短 TTL 用于盘中，长 TTL 用于搜索/热榜）。"""

    def fetch() -> list[dict[str, Any]] | None:
        try:
            ak = get_ak()
            df = _safe_call(ak.fund_etf_spot_em)
            if df is None or df.empty:
                return None
            rows: list[dict[str, Any]] = []
            for _, r in df.iterrows():
                try:
                    rows.append({
                        "code": str(r["代码"]).zfill(6),
                        "name": str(r["名称"]),
                        "price": float(r["最新价"]) if r["最新价"] == r["最新价"] else None,
                        "pre_close": float(r["昨收"]) if r["昨收"] == r["昨收"] else None,
                        "open": float(r["今开"]) if pd.notna(r.get("今开")) else None,
                        "pct": float(r["涨跌幅"]) if r["涨跌幅"] == r["涨跌幅"] else None,
                        "volume": float(r["成交量"]) if r["成交量"] == r["成交量"] else None,
                        "turnover": float(r["换手率"]) if r["换手率"] == r["换手率"] else None,
                        "vr": float(r["量比"]) if r["量比"] == r["量比"] else None,
                    })
                except (KeyError, TypeError, ValueError):
                    continue
            return rows
        except Exception as exc:  # noqa: BLE001
            print(f"[datasource] etf_spot 失败: {str(exc)[:60]}")
            return None

    return cache.get_or_fetch(f"etf_spot_{ttl}", ttl, fetch) or []


def etf_universe() -> list[dict[str, Any]]:
    """全市场 ETF 列表（搜索池子/资金榜用，长缓存）。

    数据源顺序：新浪 `fund_etf_category_sina`（1743 只、0.4 秒、不走东财）→ 东财兜底。

    为什么换成新浪优先：东财 push2 在本机走系统代理会被直接拒绝
    （ProxyError / RemoteDisconnected，直连也一样），历史上被误记为"限流"。
    而腾讯 qt.gtimg.cn / 新浪都不受影响，所以 ETF 列表这条链路改走新浪，
    把东财只当"如果能用就用"的增强项（主力净流入 f62）。
    """
    def fetch() -> list[dict[str, Any]] | None:
        try:
            fn = find_function("fund_etf_category_sina")
            if fn:
                df = _safe_call(fn[0], symbol="ETF基金")
                if df is not None and not df.empty:
                    rows: list[dict[str, Any]] = []
                    for _, r in df.iterrows():
                        code = str(r.get("代码") or "").strip()[-6:]
                        if len(code) != 6 or not code.isdigit():
                            continue
                        def num(col: str) -> float | None:
                            v = r.get(col)
                            try:
                                f = float(v)
                                return None if f != f else f
                            except Exception:  # noqa: BLE001
                                return None
                        rows.append({
                            "code": code, "name": str(r.get("名称") or code),
                            "price": num("最新价"), "pct": num("涨跌幅"),
                            "volume": num("成交量"), "amount": num("成交额"),
                            "pre_close": num("昨收"), "vr": None, "turnover": None,
                            "source": "sina",
                        })
                    if rows:
                        return rows
        except Exception as exc:  # noqa: BLE001
            print(f"[datasource] etf_universe 新浪失败: {str(exc)[:60]}")
        return etf_spot(3600) or None

    return cache.get_or_fetch("etf_universe", 600, fetch) or []


# 货币/债券/理财类 ETF 不是"资金进攻"标的，进资金榜只会占名额（成交额天然巨大）。
# 注意"债"要单列：债类命名太杂（国债/政金债/信用债/科创债/公司债/可转债…），
# 只列举具体品种必漏——2026-11-30 实测 551030 科创债ETF 就以"强流入 9.22 亿"挤进资金榜前 6。
_ETF_CASH_WORDS = ("货币", "短融", "日利", "现金", "国债", "政金债", "地方债", "信用债",
                   "理财", "添利", "保证金", "活期", "债")


def etf_flow_snapshot(top: int = 400) -> dict[str, dict[str, Any]]:
    """全市场 ETF 资金快照：新浪列表按成交额取前 top 只 + 腾讯微观结构合并。

    不使用东财：东财 push2 在本机网络层不通（见 etf_universe 注释），
    而"资金进入"的判断不必依赖大单口径——ETF 有申赎套利机制，
    主动买卖失衡 + 折溢价 + 量比 三者组合已经能刻画抢筹/出货：
      · 抢筹：主动买占比高 + 溢价转正 + 放量
      · 出货：主动卖占比高 + 折价 + 放量
    返回 {code: {...}}，字段与 etf_micro_map 一致，额外补 name/pct/amount。
    """
    uni = [x for x in etf_universe() if x.get("price")]
    if not uni:
        return {}
    for x in uni:
        if any(w in str(x.get("name") or "") for w in _ETF_CASH_WORDS):
            x["_cash"] = True
    uni.sort(key=lambda x: -(float(x.get("amount") or 0)))
    picked = uni[:max(20, top)]
    micro = etf_micro_map([x["code"] for x in picked])
    out: dict[str, dict[str, Any]] = {}
    for x in picked:
        code = x["code"]
        m = micro.get(code) or {}
        if not m.get("price"):
            continue
        m = dict(m)
        m["name"] = x.get("name") or m.get("name") or code
        m["pct"] = m.get("pct") if m.get("pct") is not None else x.get("pct")
        m["amount"] = m.get("amount") or x.get("amount")
        m["is_cash"] = bool(x.get("_cash"))
        out[code] = m
    return out


# ----------------------------- ETF 资金流 / 微观结构 -----------------------------

_ETF_FUND_URL = "https://push2.eastmoney.com/api/qt/clist/get"
_ETF_FUND_FIELDS = "f2,f3,f6,f8,f10,f12,f14,f15,f16,f17,f18,f62,f66,f72,f184"
# 东财 ETF 板块代码：沪市 ETF / 深市 ETF / 跨市场 ETF / 货币 ETF
_ETF_FS = "b:MK0021,b:MK0022,b:MK0023,b:MK0024"


def etf_fund_map(pages: int = 4, ttl: int = 90) -> dict[str, dict[str, Any]]:
    """全市场 ETF 资金流快照（东财 clist，按成交额降序取前 pages×100 只）。

    ETF 的「资金进入」有官方口径，不用自己拿内外盘去猜：
      f62  主力净流入（元）= f66 超大单 + f72 大单（实测 159516：15.78 亿 + (−8.70 亿) = 7.08 亿 ✓）
      f184 主力净占比（%）＝ 主力净流入 / 成交额
    这两个字段对 ETF 是有效的（1683 只全部有值），且比"外盘−内盘"更贴近
    "大资金进出"这个语义——内外盘只区分主动方向，不区分单笔大小。

    为什么按成交额降序只取前 400 只：东财单页上限 100 条、全市场 1683 只，
    盘中每轮都要用，翻 17 页会明显提高被限流概率；而尾部 ETF 成交额常不足百万，
    谈不上"资金进入"。池内标的若不在前 400，用 `etf_micro_map` 的腾讯按码兜底。

    返回 {code: {...}}；取数失败返回 {}（TTLCache 熔断期会回放上次成功值）。
    """
    def fetch() -> dict[str, dict[str, Any]] | None:
        try:
            import requests
        except Exception:  # noqa: BLE001
            return None
        import time as _t
        out: dict[str, dict[str, Any]] = {}
        for pn in range(1, max(1, pages) + 1):
            diff = None
            # 东财偶发连接重置（实测 3 次里会撞 1 次），单页重试 3 次再放弃；
            # 放弃后不返回残缺结果——半份数据比没数据更危险（会把冷门标的误判成无资金）。
            for attempt in range(3):
                try:
                    r = requests.get(_ETF_FUND_URL, params={
                        "pn": pn, "pz": 100, "po": 1, "np": 1, "fltt": 2, "invt": 2,
                        "fid": "f6", "fs": _ETF_FS, "fields": _ETF_FUND_FIELDS,
                    }, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
                    diff = (r.json().get("data") or {}).get("diff") or []
                    break
                except Exception as exc:  # noqa: BLE001
                    if attempt == 2:
                        print(f"[datasource] etf_fund_map 第{pn}页失败(已重试3次): {str(exc)[:60]}")
                    else:
                        _t.sleep(0.4 * (attempt + 1))
            if diff is None:
                return None
            if not diff:
                break
            for x in diff:
                code = str(x.get("f12") or "").zfill(6)
                if len(code) != 6 or not code.isdigit():
                    continue
                def num(k: str) -> float | None:
                    v = x.get(k)
                    return float(v) if isinstance(v, (int, float)) else None
                px = num("f2")
                if not px:
                    continue
                out[code] = {
                    "code": code, "name": str(x.get("f14") or code),
                    "price": px, "pct": num("f3"), "amount": num("f6"),
                    "turnover": num("f8"), "vr": num("f10"),
                    "high": num("f15"), "low": num("f16"),
                    "open": num("f17"), "pre_close": num("f18"),
                    "net_in": num("f62"), "net_ratio": num("f184"),
                    "super_in": num("f66"), "big_in": num("f72"),
                    "source": "eastmoney",
                }
        return out or None

    return cache.get_or_fetch(f"etf_fund_{pages}", ttl, fetch) or {}


# ------------------- 真实大单资金流（新浪 / 东财数据中心） -------------------
#
# 2026-11-30 实测：本机东财 push2（f62 主力净流入）在网络层不通，但另有两条链路完全可用，
# 且口径比"外盘−内盘"正规得多：
#
# 1) 新浪 MoneyFlow.ssi_ssfx_flzjtj（逐只）→ 超大单/大单/中单/小单四档买卖额。
#    净额 = Σ(r*_in − r*_out)，与接口自带 netamount 严格对平
#    （实测 600000/512480/588000/515880/510300 五只全部吻合到分）。
#    对 ETF 同样有效；主力净额 = 超大单净 + 大单净，口径≈东财 f62。
#
# 2) 东财 datacenter-web RPT_DMSK_TS_STOCKNEW（报表）→ 全市场 5207 只个股，
#    PRIME_INFLOW 已经是净额（= 超大单净 + 大单净，实测 002532 三者对平），
#    另带 PRIME_COST_20DAYS/60DAYS（主力 20/60 日成本）、ORG_PARTICIPATE（机构参与度）。
#    注意：只覆盖个股，不含 ETF；pageSize 上限 500。
#
# 为什么必须换掉代理口径：512480 涨停日，腾讯"外盘−内盘"算出 −0.22 亿（卖出），
# 真实主力是 +2.78 亿（+12.2% 净占比）——封板时成交全是被卖单砸出来的，代理口径连符号都反。

_SINA_FLOW_URL = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/"
                  "json_v2.php/MoneyFlow.ssi_ssfx_flzjtj?daima=")
_EM_DC_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_EM_DC_UA = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Referer": "https://data.eastmoney.com/",
}
_SINA_UA = {
    "User-Agent": _EM_DC_UA["User-Agent"],
    "Referer": "https://finance.sina.com.cn/",
}


def _sina_symbol(code: str) -> str:
    """6 位代码 → 新浪 daima 前缀。

    沪 5/6/9 → sh；北交 4/8/92 → bj（实测 bj920819 有数据，sh/sz920819 均返回 null）；
    其余 → sz。旧实现把北交归到 sz，会拿到 null 且静默丢数据。
    """
    c = norm_code(code) or str(code).strip().zfill(6)
    if c.startswith(("4", "8", "92")):
        return "bj" + c
    return ("sh" if c.startswith(("5", "6", "9")) else "sz") + c


def etf_flow_map(codes: list[str] | set[str] | None = None, ttl: int = 60,
                 workers: int = 8) -> dict[str, dict[str, Any]]:
    """真实大单资金流（新浪四档口径），对 ETF 与个股都有效。

    新浪这个接口只接受单只代码（传逗号只返回第一只，实测确认），
    所以按码并发请求：9 只并发实测 0.31 秒，60 只约 1.5 秒。

    返回字段（金额单位：元）：
      super_net  超大单净额（r0_in − r0_out）
      big_net    大单净额（r1_in − r1_out）
      prime_net  主力净额 = super_net + big_net（≈东财 f62）
      retail_net 散户净额（中单 + 小单）
      amount     四档成交额合计（≈当日成交额，用于算净占比）
      super_in/super_out/big_in/big_out 明细
    """
    if not codes:
        return {}
    want = sorted({c for c in (norm_code(x) for x in codes) if c})
    if not want:
        return {}
    key = f"etf_flow_{len(want)}_{abs(hash(tuple(want))) % (10 ** 10)}"

    def fetch() -> dict[str, dict[str, Any]] | None:
        try:
            import requests
            from concurrent.futures import ThreadPoolExecutor
        except Exception:  # noqa: BLE001
            return None

        def one(code: str) -> tuple[str, dict[str, Any] | None]:
            try:
                r = requests.get(_SINA_FLOW_URL + _sina_symbol(code),
                                 headers=_SINA_UA, timeout=8, proxies={"http": None, "https": None})
                d = r.json()
                if not isinstance(d, dict):
                    return code, None

                def g(k: str) -> float:
                    try:
                        return float(d.get(k) or 0)
                    except Exception:  # noqa: BLE001
                        return 0.0
                si, so = g("r0_in"), g("r0_out")
                bi, bo = g("r1_in"), g("r1_out")
                mi, mo = g("r2_in"), g("r2_out")
                li, lo = g("r3_in"), g("r3_out")
                super_net, big_net = si - so, bi - bo
                return code, {
                    "code": code, "name": str(d.get("name") or code),
                    "price": g("trade") or None,
                    "volume": g("volume"),
                    "super_in": si, "super_out": so, "super_net": super_net,
                    "big_in": bi, "big_out": bo, "big_net": big_net,
                    "prime_net": super_net + big_net,
                    "retail_net": (mi - mo) + (li - lo),
                    "amount": g("r0") + g("r1") + g("r2") + g("r3"),
                    "source": "sina",
                }
            except Exception:  # noqa: BLE001
                return code, None

        out: dict[str, dict[str, Any]] = {}
        try:
            with ThreadPoolExecutor(max_workers=max(1, min(workers, len(want)))) as ex:
                for code, row in ex.map(one, want):
                    if row and row.get("amount"):
                        out[code] = row
        except Exception as exc:  # noqa: BLE001
            print(f"[datasource] etf_flow_map 失败: {str(exc)[:60]}")
            return None
        # 全失败返回 None 触发熔断；部分成功照常返回（冷门标的可能没有资金流数据）
        return out or None

    return cache.get_or_fetch(key, ttl, fetch) or {}


def stock_flow_map(codes: list[str] | set[str] | None = None,
                   ttl: int = 120) -> dict[str, dict[str, Any]]:
    """个股主力资金（东财数据中心 RPT_DMSK_TS_STOCKNEW），含主力成本线。

    codes 给定时用 filter 精确查（每 100 只一次请求，实测 3 只 0.16 秒）；
    不给则分页拉全市场（500/页 × 11 页 ≈ 2.9 秒，走 120 秒缓存）。

    字段口径（实测 002532 天山铝业）：
      PRIME_INFLOW      主力净额**已经是净额**：超大单净 −0.92 亿 + 大单净 −0.22 亿 = −1.14 亿 ✓
      SUPERDEAL_INFLOW/OUTFLOW、BIGDEAL_INFLOW/OUTFLOW  分档买卖额
      PRIME_COST        当日主力成本价
      PRIME_COST_20DAYS / PRIME_COST_60DAYS  主力 20/60 日成本 → 可算主力浮盈浮亏
      ORG_PARTICIPATE   机构参与度（0~1）
      RATIO / RATIO_3DAYS / RATIO_50DAYS  主力占比（当日/3日/50日）
      TOTALSCORE / RANK / RANK_UP / FOCUS  东财综合评分与排名
    只覆盖个股（不含 ETF）。
    """
    want = sorted({c for c in (norm_code(x) for x in (codes or [])) if c})
    key = ("stock_flow_all" if not want
           else f"stock_flow_{len(want)}_{abs(hash(tuple(want))) % (10 ** 10)}")

    def _row(x: dict[str, Any]) -> dict[str, Any] | None:
        code = str(x.get("SECURITY_CODE") or "").zfill(6)
        if len(code) != 6 or not code.isdigit():
            return None

        def n(k: str) -> float | None:
            # 兼容字符串数字（东财偶发把数值序列化成 "1.23"）与 NaN/inf：
            # 旧实现只认 int/float，遇字符串会让整行 close/prime 为 None 被丢弃，
            # 属于静默丢数据。
            v = x.get(k)
            if v is None or isinstance(v, bool):
                return None
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            if f != f or f in (float("inf"), float("-inf")):
                return None
            return f
        close = n("CLOSE_PRICE")
        prime = n("PRIME_INFLOW")
        if close is None or prime is None:
            return None
        c20, c60 = n("PRIME_COST_20DAYS"), n("PRIME_COST_60DAYS")
        return {
            "code": code, "name": str(x.get("SECURITY_NAME_ABBR") or code),
            "close": close, "pct": n("CHANGE_RATE"), "turnover": n("TURNOVERRATE"),
            "prime_net": prime,
            "super_net": (n("SUPERDEAL_INFLOW") or 0) - (n("SUPERDEAL_OUTFLOW") or 0),
            "big_net": (n("BIGDEAL_INFLOW") or 0) - (n("BIGDEAL_OUTFLOW") or 0),
            "prime_cost": round(n("PRIME_COST"), 4) if n("PRIME_COST") else None,
            "cost20": round(c20, 4) if c20 else None,
            "cost60": round(c60, 4) if c60 else None,
            # 现价相对主力成本：正=主力浮盈、负=主力被套（这才是"派发/护盘"的分水岭）
            "cost20_gap": round((close / c20 - 1) * 100, 2) if c20 else None,
            "cost60_gap": round((close / c60 - 1) * 100, 2) if c60 else None,
            "org_part": n("ORG_PARTICIPATE"),
            "ratio": n("RATIO"), "ratio3": n("RATIO_3DAYS"), "ratio50": n("RATIO_50DAYS"),
            "score": n("TOTALSCORE"), "rank": n("RANK"), "rank_up": n("RANK_UP"),
            "focus": n("FOCUS"), "pe": n("PE_DYNAMIC"),
            "date": str(x.get("TRADE_DATE") or "")[:10],
            "source": "eastmoney_dc",
        }

    def fetch() -> dict[str, dict[str, Any]] | None:
        try:
            import requests
        except Exception:  # noqa: BLE001
            return None
        cols = ("SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_DATE,CLOSE_PRICE,CHANGE_RATE,"
                "TURNOVERRATE,PRIME_INFLOW,SUPERDEAL_INFLOW,SUPERDEAL_OUTFLOW,"
                "BIGDEAL_INFLOW,BIGDEAL_OUTFLOW,PRIME_COST,PRIME_COST_20DAYS,"
                "PRIME_COST_60DAYS,ORG_PARTICIPATE,RATIO,RATIO_3DAYS,RATIO_50DAYS,"
                "TOTALSCORE,RANK,RANK_UP,FOCUS,PE_DYNAMIC")
        out: dict[str, dict[str, Any]] = {}
        try:
            if want:
                # 精确过滤：每批 100 只（filter 表达式过长会超 URL 长度）
                for i in range(0, len(want), 100):
                    batch = want[i:i + 100]
                    expr = ",".join(f'"{c}"' for c in batch)
                    r = requests.get(_EM_DC_URL, params={
                        "reportName": "RPT_DMSK_TS_STOCKNEW", "columns": cols,
                        "pageSize": 200, "pageNumber": 1,
                        "filter": f"(SECURITY_CODE in ({expr}))",
                    }, headers=_EM_DC_UA, timeout=15, proxies={"http": None, "https": None})
                    rows = ((r.json().get("result") or {}).get("data")) or []
                    for x in rows:
                        row = _row(x)
                        if row:
                            out[row["code"]] = row
            else:
                page = 1
                total = 0
                while page <= 20:
                    r = requests.get(_EM_DC_URL, params={
                        "reportName": "RPT_DMSK_TS_STOCKNEW", "columns": cols,
                        "pageSize": 500, "pageNumber": page,
                        "sortColumns": "SECURITY_CODE", "sortTypes": "1",
                    }, headers=_EM_DC_UA, timeout=20, proxies={"http": None, "https": None})
                    res = r.json().get("result") or {}
                    rows = res.get("data") or []
                    total = int(res.get("count") or 0)
                    if not rows:
                        break
                    for x in rows:
                        row = _row(x)
                        if row:
                            out[row["code"]] = row
                    if len(out) >= total:
                        break
                    page += 1
                # 触及页数上限仍未取全：必须留痕（否则全市场榜会静默少掉尾部标的）
                if total and len(out) < total * 0.95:
                    print(f"[datasource] stock_flow_map 全市场未取全: "
                          f"got {len(out)} / count {total}（{page} 页）")
        except Exception as exc:  # noqa: BLE001
            print(f"[datasource] stock_flow_map 失败: {str(exc)[:60]}")
            return out or None
        return out or None

    return cache.get_or_fetch(key, ttl, fetch) or {}


def etf_micro_map(codes: list[str] | set[str] | None = None) -> dict[str, dict[str, Any]]:
    """腾讯 ETF 微观结构：主动买/卖盘、成交均价、IOPV、折溢价率、委差。

    腾讯 qt.gtimg.cn 的 ETF 行情行里这些字段一直都有，只是 `_tencent_spot_df`
    只解析到量比(f49)就停了——外盘(f7)/内盘(f8)/均价(f51)/委差(f50)/
    折溢价(f77)/IOPV(f78) 全被丢掉。对 ETF 来说折溢价是最直接的抢筹/出货信号：
    场内价格显著高于 IOPV＝有人愿意溢价抢筹，显著低于 IOPV＝折价抛售。

    字段口径（实测 512480 2026-11-30）：
      f7=13670220 f8=13941295，两者相加正好等于成交量 f6 → 主动买/卖量拆分，可靠
      f51=0.827 = 成交额/成交量 → 当日成交均价
      f77=-2.03 f78=0.8605 → 0.843/0.8605−1 = −2.03% ✓（折价 2%）
    """
    want = [c for c in (norm_code(x) for x in (codes or [])) if c]
    if not want:
        return {}
    try:
        import requests
    except Exception:  # noqa: BLE001
        return {}
    syms, back = [], {}
    for c in want:
        # 统一走 _tx_symbol：手写前缀会把 8/4/92 开头的北交所判成 sz/sh
        s = _tx_symbol(c)
        syms.append(s)
        back[s[2:]] = c
    out: dict[str, dict[str, Any]] = {}

    def _parse(text: str) -> None:
        for seg in text.split(";"):
            seg = seg.strip()
            if "~" not in seg:
                continue
            f = seg.split("~")
            if len(f) < 80 or not f[2]:
                continue
            code = back.get(f[2].zfill(6))
            if not code:
                continue

            def num(idx: int) -> float | None:
                try:
                    return float(f[idx])
                except Exception:  # noqa: BLE001
                    return None
            outv, inv = num(7), num(8)
            abr = (outv / (outv + inv)) if (outv is not None and inv is not None
                                           and outv + inv > 0) else None
            price, avg = num(3), num(51)
            out[code] = {
                "code": code, "name": f[1], "price": price, "pre_close": num(4), "open": num(5),
                "quote_time": f[30],
                "volume": num(6), "out_vol": outv, "in_vol": inv,
                "abr": round(abr, 4) if abr is not None else None,
                "avg_price": avg,
                "gap_to_avg": round((price / avg - 1) * 100, 3) if (price and avg) else None,
                "pct": num(32), "high": num(33), "low": num(34),
                "amount": (num(37) or 0) * 10000,
                "turnover": num(38), "vr": num(49),
                "weicha": num(50), "premium": num(77), "iopv": num(78),
                "source": "tencent",
            }

    # 分批：腾讯单次 URL 过长会静默截断（实测一次塞 400 个只回 181 个），
    # 80 个/批既能拿全，也不会把 URL 拉爆。Session 必须显式关闭：旧实现每轮
    # 新建一个且从不 close，ETF 资金监控 60 秒轮询一天会堆出上千个未释放连接。
    sess = requests.Session()
    try:
        for i in range(0, len(syms), 80):
            batch = syms[i:i + 80]
            try:
                r = sess.get("https://qt.gtimg.cn/q=" + ",".join(batch), timeout=8,
                             headers={"User-Agent": "Mozilla/5.0"})
                r.encoding = "gbk"
            except Exception as exc:  # noqa: BLE001
                print(f"[datasource] etf_micro_map 第{i // 80 + 1}批失败: {str(exc)[:60]}")
                continue
            _parse(r.text)
    finally:
        try:
            sess.close()
        except Exception:  # noqa: BLE001
            pass
    return out


def vwap_from_bars(minute_df: pd.DataFrame, today: str) -> dict[str, Any] | None:
    """当日分钟bar → VWAP（量加权收盘均价）。纯计算，可离线单测。"""
    if minute_df is None or minute_df.empty or "时间" not in minute_df.columns:
        return None
    d = minute_df[minute_df["时间"].astype(str).str[:10] == today]
    if d.empty or "收盘" not in d.columns or "成交量" not in d.columns:
        return None
    px = d["收盘"].astype(float)
    v = d["成交量"].astype(float)
    tot_v = float(v.sum())
    if tot_v <= 0:
        return None
    return {"vwap": round(float((px * v).sum() / tot_v), 4),
            "bars": int(len(d)), "date": today}


_EM_MINLINE_BACKOFF: dict[str, Any] = {"until": 0.0, "fail_n": 0}


def etf_minute_vwap(code: str, ttl: int = 60) -> dict[str, Any] | None:
    """ETF 当日分时均线（VWAP，成交量加权均价，分时图黄线口径）。

    腾讯 mkline 优先（快、不受东财限流），东财 5 分钟 K 仅兜底且带失败负缓存：
    东财限流时 akshare 内部重试+异常单次要数秒 CPU，而 fetch 靠腾讯成功返回
    会让 get_or_fetch 视为「成功」——负缓存（10 分钟起指数退避，上限 1 小时）
    避免盘中每分钟轮询时反复撞限流的东财。非交易时段/无当日bar返回 None。
    """
    code = str(code).zfill(6)
    key = f"etf_vwap_{code}"
    today = datetime.now().strftime("%Y-%m-%d")

    def _em_attempt() -> dict[str, Any] | None:
        """东财 5 分钟 K。负缓存期内直接跳过；失败进入指数退避。"""
        if time.monotonic() < _EM_MINLINE_BACKOFF["until"]:
            return None
        try:
            ak = get_ak()
            df = _safe_call(ak.fund_etf_hist_min_em, code, period="5")
            if df is not None and not df.empty:
                r = vwap_from_bars(df, today)
                if r:
                    _EM_MINLINE_BACKOFF.update(until=0.0, fail_n=0)  # 成功即清零
                    r["source"] = "eastmoney"
                    return r
        except Exception as exc:  # noqa: BLE001
            print(f"[datasource] etf_minute_vwap 东财失败 {code}: {str(exc)[:60]}")
        _EM_MINLINE_BACKOFF["fail_n"] += 1
        _EM_MINLINE_BACKOFF["until"] = time.monotonic() + min(
            600 * (2 ** (_EM_MINLINE_BACKOFF["fail_n"] - 1)), 3600)
        return None

    def _tx_attempt() -> dict[str, Any] | None:
        """腾讯 mkline 兜底→主源：m5 K 线现算 VWAP，不受东财限流影响。"""
        try:
            import urllib.request as _u
            sym = _etf_symbol_sina(code)
            url = f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={sym},m5,,80"
            raw = _u.urlopen(url, timeout=8).read().decode("utf-8", "ignore")
            data = json.loads(raw).get("data", {}).get(sym, {}).get("m5") or []

            def _t(ts: str) -> str:
                ts = str(ts).replace("/", "-")
                return ts if "-" in ts else f"{ts[:4]}-{ts[4:6]}-{ts[6:8]} {ts[8:10]}:{ts[10:12]}"

            rows = [{"时间": _t(b[0]), "收盘": float(b[2]),
                     "成交量": float(b[5])} for b in data if len(b) >= 6]
            if not rows:
                return None
            r = vwap_from_bars(pd.DataFrame(rows), today)
            if r:
                r["source"] = "tencent"
            return r
        except Exception as exc:  # noqa: BLE001
            print(f"[datasource] etf_minute_vwap 腾讯失败 {code}: {str(exc)[:60]}")
            return None

    def fetch() -> dict[str, Any] | None:
        r = _tx_attempt()          # 腾讯优先
        if r:
            return r
        return _em_attempt()       # 腾讯失败才试东财（受负缓存约束）

    return cache.get_or_fetch(key, ttl, fetch)

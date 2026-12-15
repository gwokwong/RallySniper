"""持仓与昨日提醒汇总邮件（2026-12-16，v2.0.25）。

用户需求：上一交易日提醒过、以及未卖掉的持仓个股，要在早盘 11:20 与尾盘 14:45
各收一封汇总邮件（不与其他提醒合并，独立通道，便于当作「手持清单」复核）。

内容（全部收盘/缓存口径 + 实时报价，零额外回测依赖）：
- A. 当前持仓卖出风控摘要：每股成本、现价、浮动盈亏、position_plan 档位与纪律文案
- B. 上一交易日提醒复盘：notifications 存储按 kind 分组计数 + 标题列表
- C. 今日提醒（仅尾盘封汇总）：开盘以来已触发的提醒标题，防漏看

开关：scan.holdings_digest_enabled（默认开）。两条 cron：11:20 / 14:45（交易日）。
"""
from __future__ import annotations

from typing import Any

from . import datasource as ds, notifications, notifier
from .config import load_config
from .sellwatch import position_plan


def _sessions() -> tuple[str, str]:
    """(上一已完成交易日, 今日) YYYY-MM-DD。"""
    eff = ds.effective_trading_date()
    today = str(eff.get("date") or "")
    today = today if "-" in today else f"{today[:4]}-{today[4:6]}-{today[6:8]}"
    prev = str(ds.previous_trading_date())
    prev = prev if "-" in prev else f"{prev[:4]}-{prev[4:6]}-{prev[6:8]}"
    return prev, today


def build_digest(label: str) -> dict[str, Any] | None:
    """合成汇总（不推送）。无持仓且无提醒时返回 None。"""
    cfg = load_config()
    prev, today = _sessions()
    holdings = [c for c in cfg.holdings if len(c) == 6 and c.isdigit()]

    # --- A. 持仓风控摘要 ---
    hold_lines: list[str] = []
    if holdings:
        quotes = ds.fresh_quote_map(holdings, today) or {}
        for code in holdings:
            cost = float(cfg.holding_costs.get(code) or 0)
            q = quotes.get(code) or {}
            price = q.get("price")
            pct = q.get("change_pct")
            line = f"- {code}"
            if price:
                pnl = ((price / cost - 1) * 100) if cost > 0 else None
                line += (f" 现价 {price}（今日 {pct:+.2f}%）"
                         + (f"｜持仓盈亏 {pnl:+.1f}%" if pnl is not None else ""))
            else:
                line += " 现价不可用"
            try:
                plan = position_plan(code, cost) if cost > 0 else None
            except Exception:  # noqa: BLE001
                plan = None
            if plan:
                line += f"｜{plan.get('tier', '')}｜止损位 {plan.get('stop', '--')}"
                note = str(plan.get("note") or "")
                if note:
                    line += f"｜{note[:60]}"
            else:
                line += "｜未登记成本，按基准档风控"
            hold_lines.append(line)

    # --- B. 上一交易日提醒复盘 ---
    items = notifications.list_all(200) or []
    prev_alerts = [it for it in items if str(it.get("time", ""))[:10] == prev]
    today_alerts = [it for it in items if str(it.get("time", ""))[:10] == today]
    kind_cn = {"pattern": "形态/反包", "market": "行情/优选", "etf": "ETF",
               "risk": "风控", "digest": "汇总"}

    def _group(alert_list: list[dict]) -> list[str]:
        out = []
        by_kind: dict[str, list] = {}
        for it in alert_list:
            by_kind.setdefault(str(it.get("kind") or "other"), []).append(it)
        for kind, lst in sorted(by_kind.items(), key=lambda x: -len(x[1])):
            names = "；".join(str(x.get("title", ""))[:48] for x in lst[:5])
            more = f"（等共 {len(lst)} 条）" if len(lst) > 5 else ""
            out.append(f"- [{kind_cn.get(kind, kind)}] {len(lst)} 条：{names}{more}")
        return out

    prev_lines = _group(prev_alerts)
    today_lines = _group(today_alerts)

    if not (hold_lines or prev_lines or today_lines):
        return None
    title = f"【持仓·{label}汇总】{today} 持仓 {len(holdings)} 只"
    body_parts = [f"生成时间：{today} {label}"]
    if hold_lines:
        body_parts.append("\n【A. 持仓卖出风控】按纪律执行，破位不抱侥幸：")
        body_parts.extend(hold_lines)
    if prev_lines:
        body_parts.append(f"\n【B. 上一交易日（{prev}）提醒复盘】共 {len(prev_alerts)} 条：")
        body_parts.extend(prev_lines)
    if today_lines:
        body_parts.append(f"\n【C. 今日已触发提醒】共 {len(today_alerts)} 条：")
        body_parts.extend(today_lines)
    body_parts.append("\n提醒汇总不构成投资建议；买入以策略命中+强承接口径为准。")
    return {"title": title, "body": "\n".join(body_parts),
            "n_hold": len(holdings), "n_prev": len(prev_alerts), "n_today": len(today_alerts)}


def push_digest(label: str) -> dict[str, Any]:
    """计算 + 推送汇总邮件。"""
    cfg = load_config()
    if not getattr(cfg.scan, "holdings_digest_enabled", True):
        return {"success": False, "reason": "开关关闭"}
    r = build_digest(label)
    if not r:
        return {"success": False, "reason": "无持仓且无提醒"}
    try:
        notifications.add(r["title"], r["body"], [], kind="digest")
        if cfg.notification:
            notifier.broadcast(cfg.notification, r["title"], r["body"], [])
        return {"success": True, **{k: v for k, v in r.items() if k != "body"}}
    except Exception as exc:  # noqa: BLE001
        print(f"[holdingsdigest] 推送失败: {exc}")
        return {"success": False, "reason": str(exc)[:120]}

"""邮件熔断退避 + 弱转强投递失败重试上限回归（2026-12-20）。

背景：12-16 QQ SMTP 被限流后，intraday_wzq「已失效」每 45 秒重建推送、
每次发送尝试 3 种加密 × 2 次连接，单日 168 封失效邮件 / 178 封失败。
本回归锁定两层防护：
  A. notifier 连续失败阈值 → 熔断冷却，冷却期跳过 SMTP，成功即清零；
  B. intraday_wzq 投递失败重试有次数上限 + 退避窗口，不无限重建。
不联网（SMTP 打桩）、不写真实 mail_log/notifications。
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")

from app import intraday_wzq as wz, notifier  # noqa: E402
from app.config import NotifierConfig  # noqa: E402

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(("  OK  " if cond else "  FAIL") + f"  {name}" + (f"  [{detail}]" if detail and not cond else ""))


CH = NotifierConfig(enabled=True, smtp_host="smtp.qq.com", smtp_port=465,
                    smtp_security="ssl", smtp_user="u@qq.com",
                    smtp_password="p", mail_to="a@qq.com")


def reset_circuit() -> None:
    notifier._circuit_state["fails"] = 0
    notifier._circuit_state["open_until"] = 0.0


def test_notifier_circuit(tmp: Path) -> None:
    print("\n== A. notifier 连续失败熔断 ==")
    notifier.LOG_FILE = tmp / "mail_log.json"
    orig_thr, orig_cd = notifier._CIRCUIT_FAIL_THRESHOLD, notifier._CIRCUIT_COOLDOWN
    notifier._CIRCUIT_FAIL_THRESHOLD, notifier._CIRCUIT_COOLDOWN = 3, 900
    try:
        with patch.object(notifier, "_alert_failure", lambda *a, **k: None):
            # 连续 3 次全模式失败（SMTP 打桩为连接断开）
            with patch.object(notifier, "_connect", side_effect=ConnectionError("refused")):
                reset_circuit()
                for i in range(3):
                    ok, msg = notifier.send_to_channel(CH, f"fail{i}", "body", [])
                    check(f"第{i + 1}次失败返回失败", (not ok) and "所有加密方式" in msg, msg)
                st = notifier.circuit_status()
                check("达阈值后熔断打开", st["open"] is True, str(st))
                check("连续失败计数=3", st["fails"] == 3, str(st))

            # 熔断期：不再尝试 SMTP（连接桩换成"一调用就成功"也不该被触发）
            with patch.object(notifier, "_connect", side_effect=AssertionError("不应连接")):
                ok, msg = notifier.send_to_channel(CH, "during-cooldown", "body", [])
            check("熔断期跳过SMTP", (not ok) and "熔断中" in msg, msg)

            # 成功一次即清零、关闭熔断
            reset_circuit()
            with patch.object(notifier, "_connect", return_value=object()):
                with patch.object(notifier, "_build_message", return_value=object()):
                    class _S:
                        def login(self, *a, **k): pass
                        def send_message(self, *a, **k): pass
                        def quit(self): pass
                    with patch.object(notifier, "_connect", return_value=_S()):
                        ok, msg = notifier.send_to_channel(CH, "ok", "body", [])
            check("成功后发送返回成功", ok, msg)
            st = notifier.circuit_status()
            check("成功后熔断清零", st["fails"] == 0 and st["open"] is False, str(st))
    finally:
        notifier._CIRCUIT_FAIL_THRESHOLD, notifier._CIRCUIT_COOLDOWN = orig_thr, orig_cd
        reset_circuit()


def invalid_item(count: int, next_ts: float = 0.0) -> dict:
    return {"code": "600001", "name": "测试", "background": "连板断板",
            "stage": "invalid", "samples": [], "notified": ["invalid"],
            "note": "已失效", "price": 10.0, "vwap": 10.0,
            "quote_time": "2026-12-20 10:00:00",
            "delivery_error": "邮件未送达",
            "mail_retry": {"invalid": {"count": count, "next_ts": next_ts}}}


def test_wzq_retry_cap() -> None:
    print("\n== B. intraday_wzq 失败重试上限与退避 ==")
    # 已达上限 → 停止重建
    item = invalid_item(wz.MAIL_RETRY_MAX)
    push = wz._build_push(item, "")
    check("达重试上限停止重建", push is None, str(push)[:80])
    check("上限时给出明确原因", "上限" in item.get("delivery_error", ""),
          item.get("delivery_error", ""))

    # 退避窗口内 → 静默
    future = datetime.now(wz.SH).timestamp() + wz.MAIL_RETRY_BACKOFF
    item2 = invalid_item(1, next_ts=future)
    check("退避窗口内不重建", wz._build_push(item2, "") is None)

    # 退避到点 + 未达上限 → 允许重建
    past = datetime.now(wz.SH).timestamp() - 1
    item3 = invalid_item(1, next_ts=past)
    push3 = wz._build_push(item3, "")
    check("到点且未达上限允许重建", push3 is not None and push3["repeat"] is True,
          str(push3)[:80])

    # send_batch 失败时登记次数 + 退避时间戳
    item4 = invalid_item(0)
    with patch.object(wz.notifications, "add", lambda *a, **k: None), \
         patch.object(wz.notifier, "broadcast", return_value=[{"channel_id": "email", "success": False}]), \
         patch.object(wz, "load_config", return_value=type(
             "C", (), {"notification": [NotifierConfig(id="email", enabled=True)]})()):
        wz.send_batch([{"dedup": "invalid", "label": "已失效", "body": "x",
                        "item": item4, "repeat": True}], "2026-12-20")
    retry = item4["mail_retry"]["invalid"]
    check("失败后登记重试次数", retry["count"] == 1, str(retry))
    check("失败后设置退避时间戳", retry["next_ts"] > datetime.now(wz.SH).timestamp(),
          str(retry))
    check("失败原因带重试次数", "第 1 次" in item4["delivery_error"],
          item4["delivery_error"])


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="mail_circuit_test_") as d:
        test_notifier_circuit(Path(d))
    test_wzq_retry_cap()
    print(f"\n==== TOTAL PASS={len(PASS)} FAIL={len(FAIL)} ====")
    if FAIL:
        print("失败用例：" + "、".join(FAIL))
        sys.exit(1)


if __name__ == "__main__":
    main()

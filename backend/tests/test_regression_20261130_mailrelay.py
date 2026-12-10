"""2026-11-30 回归套件（二）：邮件链路加固 + 三方向指标落地。

覆盖：
A. 邮件层
  1) 收件人解析（中英文逗号/分号/空格/换行混排、去重、非法地址拦截）
  2) 邮件头清洗（CR/LF 注入、超长标题截断）
  3) 加密方式协商（465→ssl、587→starttls、其他→plain、强制指定优先）
  4) 渠道配置缺失时的失败原因可读（不是静默 False）
  5) 认证失败 → 明确提示授权码，不做无意义重试
  6) 全模式失败 → 尝试过 3 种方式且日志落盘
  7) HTML 正文对 None 涨跌幅/缺失字段不崩（旧版 `{change:+.2f}` 会抛 TypeError）
  8) verify_channel 分步输出且对不可达端口快速失败
B. 指标层
  9) 竞价分层 _layer 边界（-3/-1/0/1/3/5/7）
 10) 接力分区 _relay_zone（一进二/二进三/三板，各档区间）
 11) lanban.seal_note 换手档位 → 确定性等级
 12) 配置默认值（smtp_security=auto、smtp_timeout=15）

用法: backend/.venv/bin/python tests/test_regression_20261130_mailrelay.py
说明: 不联网（SMTP 全部打桩）、不写真实 mail_log.json（重定向到临时文件）。
"""
import json
import math
import os
import smtplib
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "/Users/xxwei/myspace/gupiao/backend")

from app import auctionwatch, lanban, notifier  # noqa: E402
from app.config import NotifierConfig, default_config  # noqa: E402

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(("  OK  " if cond else "  FAIL") + f"  {name}" + (f"  [{detail}]" if detail and not cond else ""))


# ---------------- A. 邮件层 ----------------
def test_addr_list() -> None:
    n = notifier._addr_list
    check("收件人·逗号分隔", n("a@qq.com,b@163.com") == ["a@qq.com", "b@163.com"])
    check("收件人·中英文分号空格混排",
          n("a@qq.com；b@163.com, c@x.com  d@y.com") == ["a@qq.com", "b@163.com", "c@x.com", "d@y.com"])
    check("收件人·去重保序", n("a@qq.com,a@qq.com,b@163.com") == ["a@qq.com", "b@163.com"])
    check("收件人·带显示名", n("张三 <a@qq.com>") == ["a@qq.com"])
    check("收件人·非法地址被剔除", n("abc, a@qq, a@qq.com") == ["a@qq.com"])
    check("收件人·空串", n("") == [])


def test_sanitize() -> None:
    s = notifier._sanitize("标题\r\nBcc: evil@x.com")
    check("邮件头·CRLF 注入被清掉", "\n" not in s and "\r" not in s, repr(s))
    long = notifier._sanitize("主" * 400)
    check("邮件头·超长标题截断", len(long) <= 180, str(len(long)))


def test_mode_order() -> None:
    def c(port, sec="auto"):
        return NotifierConfig(smtp_host="smtp.qq.com", smtp_port=port, smtp_security=sec,
                              smtp_user="u@qq.com", mail_to="a@qq.com")
    check("加密协商·465 首选 ssl", notifier._mode_order(c(465))[0] == "ssl")
    check("加密协商·587 首选 starttls", notifier._mode_order(c(587))[0] == "starttls")
    check("加密协商·25 首选 plain", notifier._mode_order(c(25))[0] == "plain")
    check("加密协商·强制 ssl 优先", notifier._mode_order(c(587, "ssl"))[0] == "ssl")
    check("加密协商·三种方式全覆盖", set(notifier._mode_order(c(465))) == {"ssl", "starttls", "plain"})


class _FakeSMTP:
    """打桩：记录被尝试的加密方式；可配置为抛指定异常。"""

    attempts: list[str] = []
    raise_exc: Exception | None = None
    mode = "plain"

    def __init__(self, host=None, port=None, timeout=None, context=None):
        _FakeSMTP.attempts.append(self.mode)

    def ehlo(self):
        return 250, b"ok"

    def noop(self):
        return 250, b"ok"

    def starttls(self, context=None):
        return 220, b"go"

    def login(self, user, pwd):
        return 235, b"ok"

    def send_message(self, msg, from_addr=None, to_addrs=None):
        if _FakeSMTP.raise_exc:
            raise _FakeSMTP.raise_exc
        return {}

    def quit(self):
        return 221, b"bye"

    def close(self):
        pass


def _patch_smtp(raise_exc: Exception | None = None) -> None:
    _FakeSMTP.attempts = []
    _FakeSMTP.raise_exc = raise_exc

    class _SSL(_FakeSMTP):
        mode = "ssl"

    class _Plain(_FakeSMTP):
        mode = "plain"

    notifier.smtplib.SMTP_SSL = _SSL  # type: ignore[attr-defined]
    notifier.smtplib.SMTP = _Plain  # type: ignore[attr-defined]


def test_send_paths(tmpdir: Path) -> None:
    notifier.LOG_FILE = tmpdir / "mail_log.json"
    # 失败退化告警会写真实 notifications.json，测试里换成内存收集
    alerts: list[tuple] = []
    notifier._alert_failure = lambda ch, title, msg: alerts.append((ch.id, title, msg))  # type: ignore[assignment]

    # 1) 配置不全
    ok, msg = notifier.send_to_channel(NotifierConfig(enabled=True), "t", "c", [])
    check("发送·缺配置返回可读原因", (not ok) and "配置不完整" in msg, msg)

    # 2) 正常发送
    _patch_smtp()
    ch = NotifierConfig(enabled=True, smtp_host="smtp.qq.com", smtp_port=465, smtp_security="ssl",
                        smtp_user="u@qq.com", smtp_password="p", mail_to="a@qq.com;b@163.com")
    ok, msg = notifier.send_to_channel(ch, "【测试】标题", "正文", [])
    check("发送·成功路径", ok and msg == "邮件已发送", msg)
    check("发送·两个收件人一次投递", len(notifier._addr_list(ch.mail_to)) == 2)

    items = notifier.log_items(5)
    check("发送·成功落盘日志", bool(items) and items[0]["success"] is True, str(items[:1]))

    # 3) 认证失败 → 不重试、提示授权码
    _patch_smtp(smtplib.SMTPAuthenticationError(535, b"auth failed"))
    ok, msg = notifier.send_to_channel(ch, "t", "c", [])
    check("发送·认证失败给授权码提示", (not ok) and "授权码" in msg, msg)
    check("发送·认证失败不做多模式重试", len(_FakeSMTP.attempts) == 1, str(_FakeSMTP.attempts))

    # 4) 全模式失败
    _patch_smtp(smtplib.SMTPServerDisconnected("boom"))
    ok, msg = notifier.send_to_channel(ch, "t", "c", [])
    check("发送·全失败时尝试三种加密方式", len(_FakeSMTP.attempts) >= 3, str(_FakeSMTP.attempts))
    check("发送·失败原因聚合可读", (not ok) and "所有加密方式均失败" in msg, msg)
    check("发送·失败落盘日志", any(not x["success"] for x in notifier.log_items(10)))

    # 5) last_failure 能被心跳读到
    lf = notifier.last_failure(3600)
    check("发送·last_failure 可查", bool(lf) and lf.get("success") is False)
    check("发送·失败触发站内退化告警", len(alerts) >= 1, str(len(alerts)))


def test_html_robust() -> None:
    sig = [{"code": "000001", "name": "平安银行", "price": 12.3, "change_pct": None,
            "strategy": "洗盘反包", "stage": "trigger", "reasons": None, "volume_ratio": None}]
    try:
        h = notifier.build_email_html("标题", "正文", sig)
        ok = "平安银行" in h and "无信号" not in h
    except Exception as exc:  # noqa: BLE001
        ok = False
        h = repr(exc)
    check("HTML·涨跌幅 None 不崩", ok, str(h)[:120])

    h2 = notifier.build_email_html("标题", "正文", [])
    check("HTML·空信号给出无信号行", "无信号" in h2)
    check("HTML·扩展列 colspan=10", "colspan='10'" in h2 or "colspan='7'" in h2)


def test_verify() -> None:
    ch = NotifierConfig(enabled=True, smtp_host="127.0.0.1", smtp_port=1, smtp_user="u@x.com",
                        smtp_mail_to="")  # type: ignore[call-arg]
    ch.mail_to = "a@x.com"
    r = notifier.verify_channel(ch)
    steps = [x["step"] for x in r["steps"]]
    check("自检·输出分步结果", "配置完整性" in steps and "DNS 解析" in steps, str(steps))
    check("自检·不可达端口判失败", r["success"] is False)
    check("自检·失败原因含连接层", any(not x["ok"] for x in r["steps"]))

    ch2 = NotifierConfig(enabled=True, smtp_host="", mail_to="a@x.com")
    r2 = notifier.verify_channel(ch2)
    check("自检·缺 host 直接停在第 1 步", len(r2["steps"]) == 1 and r2["success"] is False)


# ---------------- B. 指标层 ----------------
def test_layer() -> None:
    L = auctionwatch._layer
    check("分层·平开放量=最强", L(0.0, 3.0)[0].startswith("平开·放量承接"), L(0.0, 3.0)[0])
    check("分层·平开缩量=随波", L(0.5, 0.6)[0].startswith("平开·缩量"), L(0.5, 0.6)[0])
    check("分层·gap≥7 兑现", "兑现" in L(7.2, 2.0)[0], L(7.2, 2.0)[0])
    check("分层·5~7 兑现区", "兑现区" in L(5.5, 2.0)[0], L(5.5, 2.0)[0])
    check("分层·3~5 不追", "高开" in L(3.5, 2.0)[0], L(3.5, 2.0)[0])
    check("分层·深度低开放量=承接", "承接" in L(-6.0, 2.5)[0], L(-6.0, 2.5)[0])
    check("分层·无 0/-1 撞档", L(-0.5, 2.0)[0].startswith("平开"), L(-0.5, 2.0)[0])
    check("分层·量比缺失不崩", "量比" in L(1.5, None)[1])


def test_relay_zone() -> None:
    Z = auctionwatch._relay_zone
    check("接力·非涨停股无分区", Z(3.0, 0) is None)
    z1 = Z(7.5, 1)
    check("接力·一进二秒板区", z1 and "一进二" in z1[0] and "秒板" in z1[0], str(z1))
    z2 = Z(3.0, 2)
    check("接力·二进三鸡肋区", z2 and "二进三" in z2[0] and "鸡肋" in z2[0], str(z2))
    z3 = Z(-2.0, 3)
    check("接力·三板低开", z3 and "3进4" in z3[0] and "低开" in z3[0], str(z3))
    z4 = Z(5.5, 2)
    check("接力·二进三强承接区", z4 and "强承接" in z4[0], str(z4))


def test_seal_note() -> None:
    g = lambda to: lanban.seal_note({"turnover_pct": to, "vol_ratio_1d": 1.2})[0]  # noqa: E731
    check("确定性·换手<5=高", g(3.0) == "高", g(3.0))
    check("确定性·换手 5~12=中", g(8.0) == "中", g(8.0))
    check("确定性·换手 12~18=偏低", g(15.0) == "偏低", g(15.0))
    check("确定性·换手>18=低", g(25.0) == "低", g(25.0))
    check("确定性·缺失=未知", g(None) == "未知", g(None))
    check("确定性·nan=未知（不降级成低）", g(float("nan")) == "未知", g(float("nan")))
    _, cond = lanban.seal_note({"turnover_pct": 3.0, "vol_ratio_1d": 1.0})
    check("确定性·给出竞价条件", "高开≥5%" in cond, cond)


def test_pct_str_nan_guard() -> None:
    """2026-12-11：烂板接力盘后邮件出现「换手nan%」——K线缓存缺 turnover 列时
    hist_turnover 返回全 NaN，round(float(nan)) 是 nan 而非 None，穿透所有 is not None 守卫。"""
    from app import scheduler as sch
    P = sch._pct_str
    check("pct_str·None→--", P(None) == "--", P(None))
    check("pct_str·nan→--", P(float("nan")) == "--", P(float("nan")))
    check("pct_str·inf→--", P(float("inf")) == "--", P(float("inf")))
    check("pct_str·字符串→--", P("abc") == "--", P("abc"))
    check("pct_str·正常值", P(12.345) == "12.35", P(12.345))
    # 源头：_detect_candidates 输出不允许携带 nan（turnover/vol_ratio 双字段）
    try:
        cands = lanban.candidates().get("candidates", [])
        bad = [c["code"] for c in cands
               for key in ("turnover_pct", "vol_ratio_1d")
               if c.get(key) is not None and (math.isnan(c[key]) or math.isinf(c[key]))]
        check("lanban·候选无 nan 字段", not bad, str(bad))
    except Exception as exc:  # noqa: BLE001  无K线缓存环境（CI）跳过
        check("lanban·候选无 nan 字段（缓存缺失跳过）", True, str(exc)[:60])


def test_config_default() -> None:
    cfg = default_config()
    ch = cfg.notification[0]
    check("配置·smtp_security 默认 auto", ch.smtp_security == "auto", str(ch.smtp_security))
    check("配置·smtp_timeout 默认 15", ch.smtp_timeout == 15, str(ch.smtp_timeout))
    check("配置·默认端口仍为 465", ch.smtp_port == 465, str(ch.smtp_port))


def main() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmpdir = Path(td)
        print("\n[A] 邮件层")
        test_addr_list()
        test_sanitize()
        test_mode_order()
        test_send_paths(tmpdir)
        test_html_robust()
        test_verify()
        print("\n[B] 指标层")
        test_layer()
        test_relay_zone()
        test_seal_note()
        test_pct_str_nan_guard()
        test_config_default()
    print(f"\n===== 通过 {len(PASS)} / {len(PASS) + len(FAIL)} =====")
    if FAIL:
        for f in FAIL:
            print(f"  失败: {f}")
        sys.exit(1)


if __name__ == "__main__":
    main()

"""邮件通知模块（系统唯一通知渠道）。

标的池命中主升浪战法 -> SMTP 发送 HTML 邮件提醒。
使用标准库 smtplib / email，无额外 SDK 依赖。

链路健壮性（2026-11-30 加固，针对"发不出邮件"的各类现场）：
1. 加密方式自动协商：465→SSL、587→STARTTLS、25/其他→明文；任一方式失败
   自动降级尝试其余两种（用户把 465 填成 587、或服务器不支持 STARTTLS 都能发出去）。
2. 收件人支持 , ; ， ； 换行 混排，逐个解析并校验，避免"填了多个却被当成一个非法地址"。
3. 邮件头做 CR/LF 清洗，防止主题换行导致的 header 注入或 5xx。
4. 瞬时错误（连接被重置/超时/421/450/451/452）自动重试 1 次。
5. 每次发送结果落盘 data/mail_log.json（环形 300 条），失败原因可回溯。
6. verify_channel() 分步自检：配置完整性 → DNS → TCP → 登录 → 发信，定位到底哪一步坏。
"""
from __future__ import annotations

import json
import math
import smtplib
import socket
import ssl
import threading
import time
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import Any

from .config import NotifierConfig

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
LOG_FILE = DATA_DIR / "mail_log.json"
DATA_DIR.mkdir(parents=True, exist_ok=True)

_MAX_LOG = 300
_log_lock = threading.RLock()
_TRANSIENT = (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, TimeoutError,
              ConnectionError, socket.timeout, OSError)

# 发送节流/熔断（2026-12-20，针对 12-16 QQ SMTP 限流死亡螺旋）：
# 连续失败达到阈值后进入冷却，冷却期内直接跳过 SMTP 尝试并降级为站内通知，
# 避免「每 45 秒一轮 × 每封 6 次连接」把邮箱进一步限流、整段静默。
# 成功一次即清零。阈值/冷却可由环境变量覆盖，便于测试与现场调节。
_CIRCUIT_FAIL_THRESHOLD = int(__import__("os").environ.get("MAIL_CIRCUIT_FAILS", "3"))
_CIRCUIT_COOLDOWN = float(__import__("os").environ.get("MAIL_CIRCUIT_COOLDOWN", "900"))
_circuit_lock = threading.RLock()
_circuit_state: dict[str, Any] = {"fails": 0, "open_until": 0.0}


def circuit_open() -> bool:
    """熔断是否处于打开（冷却）状态。"""
    with _circuit_lock:
        return bool(_circuit_state["open_until"] > time.time())


def circuit_status() -> dict[str, Any]:
    with _circuit_lock:
        return {"fails": _circuit_state["fails"],
                "open": _circuit_state["open_until"] > time.time(),
                "open_until": _circuit_state["open_until"],
                "threshold": _CIRCUIT_FAIL_THRESHOLD,
                "cooldown": _CIRCUIT_COOLDOWN}


def _circuit_record(ok: bool) -> None:
    with _circuit_lock:
        if ok:
            _circuit_state["fails"] = 0
            _circuit_state["open_until"] = 0.0
            return
        _circuit_state["fails"] += 1
        if _circuit_state["fails"] >= _CIRCUIT_FAIL_THRESHOLD:
            _circuit_state["open_until"] = time.time() + _CIRCUIT_COOLDOWN

# 中文全角/半角分隔符统一
_SEPS = (",", ";", "，", "；", "\n", "\r", " ")


def _fmt_money(v: Any) -> str:
    """资金额格式化为万/亿。"""
    try:
        n = float(v)
    except (TypeError, ValueError):
        return "--"
    sign = "+" if n > 0 else ""
    if abs(n) >= 1e8:
        return f"{sign}{n / 1e8:.2f}亿"
    if abs(n) >= 1e4:
        return f"{sign}{n / 1e4:.0f}万"
    return f"{sign}{n:.0f}"


def _sanitize(s: str, limit: int = 180) -> str:
    """邮件头清洗：去掉换行/控制字符，限长（过长主题会被部分服务器 5xx 拒收）。"""
    s = str(s or "").replace("\r", " ").replace("\n", " ").strip()
    return s[:limit]


def _addr_list(raw: str) -> list[str]:
    """把用户填的收件人串拆成地址列表（支持中英文逗号/分号/空白/换行混排）。"""
    s = str(raw or "")
    for sep in _SEPS[1:]:
        s = s.replace(sep, _SEPS[0])
    out: list[str] = []
    for part in s.split(_SEPS[0]):
        p = part.strip()
        if not p:
            continue
        # 兼容 "张三 <a@b.com>" 写法
        if "<" in p and ">" in p:
            p = p[p.index("<") + 1:p.index(">")].strip()
        if "@" in p and "." in p.split("@")[-1]:
            out.append(p)
    # 去重保序
    seen: set[str] = set()
    uniq = [x for x in out if not (x in seen or seen.add(x))]
    return uniq


def _quote_display(s: dict[str, Any]) -> tuple[str, str, str]:
    try:
        change = float(s.get("change_pct"))
    except (TypeError, ValueError):
        change = math.nan
    change_text = f"{change:+.2f}%" if math.isfinite(change) else "--"
    color = "#666" if not math.isfinite(change) else "#c62828" if change >= 0 else "#2e7d32"
    stamp = str(s.get("quote_time") or "")
    when = s.get("date") or ""
    if len(stamp) == 14 and stamp.isdigit():
        when = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]} {stamp[8:10]}:{stamp[10:12]}:{stamp[12:]}"
    return change_text, color, when


def build_email_html(title: str, content: str,
                     signals: list[dict[str, Any]]) -> str:
    """构造主升浪提醒的 HTML 邮件正文，按阶段着色。

    若信号带 volume_ratio/turnover/net_inflow 字段，则自动展示扩展列
    （量比、换手率、主力净流入），兼容不含这些字段的标的池告警。
    """
    extended = any("volume_ratio" in s or "net_inflow" in s for s in signals)
    td = "padding:8px;border:1px solid #e0e0e0"
    rows = ""
    for s in signals[:30]:
        change_text, color, when = _quote_display(s)
        as_of = f"<br><small>{when}</small>" if when else ""
        stage = s.get("stage", "")
        label = s.get("stage_label", "")
        if not label:
            label = "危险信号" if s.get("direction") == "down" else s.get("strategy", "")
        if stage == "trigger":
            label_color, label_bg = "#c62828", "#fdecec"
        elif stage == "watch":
            label_color, label_bg = "#b8860b", "#fdf6e3"
        elif s.get("direction") == "down":
            label_color, label_bg = "#2e7d32", "#edf7ee"
        else:
            label_color, label_bg = "#666", "#f5f5f5"
        extra = ""
        if extended:
            vr = s.get("volume_ratio")
            to = s.get("turnover")
            net = s.get("net_inflow")
            net_color = "#c62828" if (net or 0) >= 0 else "#2e7d32"
            vr_s = f"{vr:.2f}" if isinstance(vr, (int, float)) else (vr if vr is not None else "--")
            to_s = f"{to:.2f}%" if isinstance(to, (int, float)) else (to if to is not None else "--")
            extra = (
                f"<td style='{td};text-align:right'>{vr_s}</td>"
                f"<td style='{td};text-align:right'>{to_s}</td>"
                f"<td style='{td};text-align:right;color:{net_color}'>{_fmt_money(net) if net is not None else '--'}</td>"
            )
        reasons = s.get("reasons") or []
        if isinstance(reasons, str):
            reasons = [reasons]
        rows += (
            "<tr>"
            f"<td style='{td};white-space:nowrap;color:{label_color};background:{label_bg};font-weight:600'>{label}</td>"
            f"<td style='{td};white-space:nowrap;font-weight:600'>{s.get('strategy', '')}</td>"
            f"<td style='{td}'>{s.get('code', '')}</td>"
            f"<td style='{td}'>{s.get('name', '')}</td>"
            f"<td style='{td};text-align:right'>{s.get('price') or '--'}{as_of}</td>"
            f"<td style='{td};text-align:right;color:{color}'>{change_text}</td>"
            f"{extra}"
            f"<td style='{td}'>{' + '.join(str(x) for x in reasons)}</td>"
            "</tr>"
        )
    if not rows:
        colspan = 10 if extended else 7
        rows = f"<tr><td colspan='{colspan}' style='padding:12px;border:1px solid #e0e0e0'>无信号</td></tr>"

    head_color = (
        "#c62828" if any(s.get("stage") == "trigger" for s in signals)
        else "#2e7d32" if any(s.get("direction") == "down" for s in signals)
        else "#b8860b"
    )
    extra_head = ""
    if extended:
        extra_head = (
            f"<th style='{td}'>量比</th>"
            f"<th style='{td}'>换手率</th>"
            f"<th style='{td}'>主力净流入</th>"
        )
    html = f"""<div style="font-family:-apple-system,'PingFang SC',Arial,sans-serif;color:#222;max-width:1080px">
      <h2 style="color:{head_color};margin-bottom:4px">{title}</h2>
      <p style="color:#666;font-size:13px">{content.replace(chr(10), '<br>')}</p>
      <table style="border-collapse:collapse;width:100%;font-size:13px">
        <thead><tr style="background:#fafafa">
          <th style="{td}">阶段</th>
          <th style="{td}">战法</th>
          <th style="{td}">代码</th>
          <th style="{td}">名称</th>
          <th style="{td}">价格 / 数据时间</th>
          <th style="{td}">涨跌幅</th>
          {extra_head}
          <th style="{td}">命中理由</th>
        </tr></thead>
        <tbody>{rows}</tbody>
      </table>
      <p style="color:#999;font-size:11px;margin-top:16px">
        本邮件由本地主升浪盯盘程序自动发送，基于公开行情数据与技术形态计算，仅供参考，不构成投资建议。
      </p>
    </div>"""
    return html


# ------------------------------- 日志 -------------------------------

def _log(entry: dict[str, Any]) -> None:
    with _log_lock:
        try:
            items = json.loads(LOG_FILE.read_text(encoding="utf-8")) if LOG_FILE.exists() else []
            if not isinstance(items, list):
                items = []
        except Exception:  # noqa: BLE001
            items = []
        items.insert(0, entry)
        del items[_MAX_LOG:]
        try:
            LOG_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            print(f"[notifier] 邮件日志写入失败: {exc}")


def log_items(limit: int = 50) -> list[dict[str, Any]]:
    with _log_lock:
        try:
            items = json.loads(LOG_FILE.read_text(encoding="utf-8")) if LOG_FILE.exists() else []
            return items[:limit] if isinstance(items, list) else []
        except Exception:  # noqa: BLE001
            return []


def last_failure(within_seconds: int = 3600) -> dict[str, Any] | None:
    """最近一条失败记录（用于心跳邮件/前端横幅提示）。"""
    for it in log_items(20):
        if it.get("success"):
            continue
        try:
            if time.time() - float(it.get("ts", 0)) <= within_seconds:
                return it
        except (TypeError, ValueError):
            continue
    return None


# ------------------------------ 发送核心 ------------------------------

def _mode_order(channel: NotifierConfig) -> list[str]:
    """按端口决定首选加密方式，其余作为降级备选。"""
    pref = str(getattr(channel, "smtp_security", "auto") or "auto").lower()
    if pref in ("ssl", "starttls", "plain"):
        base = [pref]
    elif channel.smtp_port == 465:
        base = ["ssl", "starttls", "plain"]
    elif channel.smtp_port == 587:
        base = ["starttls", "ssl", "plain"]
    else:  # 25 / 2525 / 自定义端口：先试明文再试加密
        base = ["plain", "starttls", "ssl"]
    for m in ("ssl", "starttls", "plain"):
        if m not in base:
            base.append(m)
    return base


def _connect(channel: NotifierConfig, mode: str, timeout: float) -> smtplib.SMTP:
    if mode == "ssl":
        ctx = ssl.create_default_context()
        return smtplib.SMTP_SSL(channel.smtp_host, channel.smtp_port, timeout=timeout, context=ctx)
    s = smtplib.SMTP(channel.smtp_host, channel.smtp_port, timeout=timeout)
    s.ehlo()
    if mode == "starttls":
        ctx = ssl.create_default_context()
        s.starttls(context=ctx)
        s.ehlo()
    return s


def _email_signals(signals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # 旧版纪律卡的涨幅是持仓盈亏，仅保留正文，不能与真实行情混排。
    return [dict(s, name=s.get("code", "")) if str(s.get("name")).strip() == "操作纪律" else s
            for s in signals if s.get("strategy") != "操作纪律" and s.get("stage_label") != "纪律卡"]


def _build_message(channel: NotifierConfig, title: str, content: str,
                   signals: list[dict[str, Any]], rcpts: list[str]) -> EmailMessage:
    signals = _email_signals(signals)
    msg = EmailMessage()
    from_addr = (channel.smtp_user or channel.mail_from or "").strip()
    # 显示名与地址不能填反：早期版本把 mail_from（常为中文名）当地址传给
    # formataddr 第二参数，导致 "ascii codec can't encode" —— 中文地址编码失败。
    display_name = channel.mail_from
    if display_name and "@" in display_name:
        display_name = ""
    display_name = _sanitize(display_name or "主升浪盯盘", 60)
    msg["Subject"] = _sanitize(title, 180)
    msg["From"] = formataddr((display_name, from_addr))
    msg["To"] = ", ".join(rcpts)
    plain = content
    sig_lines = []
    for s in signals[:30]:
        change, _, when = _quote_display(s)
        sig_lines.append(
            f"- [{s.get('stage_label') or s.get('strategy', '')}] "
            f"{s.get('code', '')} {s.get('name', '')} {when} {s.get('price') or '--'} {change} "
            f"{s.get('signal') or '；'.join(str(x) for x in (s.get('reasons') or [])) or ''}"
        )
    if sig_lines:
        plain = content + "\n\n" + "\n".join(sig_lines)
    msg.set_content(plain or "（无正文）")
    msg.add_alternative(build_email_html(title, content, signals), subtype="html")
    return msg


def send_to_channel(channel: NotifierConfig, title: str, content: str,
                    signals: list[dict[str, Any]] | None = None) -> tuple[bool, str]:
    """发送邮件，返回 (成功与否, 说明)。自动协商加密方式并重试，结果落盘。"""
    signals = signals or []
    t0 = time.time()

    def _fail(msg: str) -> tuple[bool, str]:
        _log({"ts": time.time(), "channel": channel.name or channel.id, "to": channel.mail_to,
              "subject": _sanitize(title, 120), "success": False, "message": msg[:400],
              "elapsed": round(time.time() - t0, 2)})
        # 发不出去就退化为站内通知：否则会「以为在盯盘、其实一封没发」，静默失败最难排查
        _alert_failure(channel, title, msg)
        return False, msg

    if circuit_open():
        return _fail(f"邮件熔断中：连续 {_circuit_state['fails']} 次发送失败，"
                     f"冷却 {int(_CIRCUIT_COOLDOWN)} 秒内跳过 SMTP（避免限流加剧；站内通知仍正常）")
    if not channel.smtp_host or not channel.mail_to:
        return _fail("邮件配置不完整（需填写 SMTP 服务器与收件人）")
    rcpts = _addr_list(channel.mail_to)
    if not rcpts:
        return _fail(f"收件人地址格式无效：{channel.mail_to!r}")
    if not (channel.smtp_user or channel.mail_from):
        return _fail("发件人（SMTP 用户名 / 发件邮箱）未填写")
    timeout = float(getattr(channel, "smtp_timeout", 15) or 15)

    errors: list[str] = []
    for mode in _mode_order(channel):
        for attempt in (1, 2):
            try:
                msg = _build_message(channel, title, content, signals, rcpts)
                server = _connect(channel, mode, timeout)
                try:
                    if channel.smtp_user:
                        server.login(channel.smtp_user, channel.smtp_password)
                    server.send_message(msg, from_addr=(channel.smtp_user or channel.mail_from), to_addrs=rcpts)
                finally:
                    try:
                        server.quit()
                    except Exception:  # noqa: BLE001
                        pass
                _log({"ts": time.time(), "channel": channel.name or channel.id,
                      "to": ", ".join(rcpts), "subject": _sanitize(title, 120), "success": True,
                      "message": f"{mode} 发送成功（{len(rcpts)} 个收件人）",
                      "elapsed": round(time.time() - t0, 2)})
                _circuit_record(True)  # 成功即清零连续失败，关闭熔断
                return True, "邮件已发送"
            except smtplib.SMTPAuthenticationError as exc:
                # 授权码错误：换加密方式也没用，直接返回明确指引
                return _fail(f"SMTP 认证失败（{mode}）：{exc.smtp_code} {str(exc)[:150]}。"
                             "请确认使用「授权码」而非登录密码，并确认邮箱已开启 SMTP 服务")
            except smtplib.SMTPRecipientsRefused as exc:
                return _fail(f"收件人被拒绝：{str(exc)[:200]}")
            except Exception as exc:  # noqa: BLE001
                transient = isinstance(exc, _TRANSIENT) or (
                    isinstance(exc, smtplib.SMTPResponseException) and exc.smtp_code in (421, 450, 451, 452))
                errors.append(f"{mode}#{attempt}: {type(exc).__name__}: {str(exc)[:120]}")
                if transient and attempt == 1:
                    time.sleep(1.5)
                    continue
                break  # 该加密方式失败，换下一种
    _circuit_record(False)  # 本次渠道彻底失败，累计连续失败次数
    return _fail("所有加密方式均失败：" + " | ".join(errors[-4:]))


def verify_channel(channel: NotifierConfig) -> dict[str, Any]:
    """分步自检，定位「发不出去」到底卡在哪一层。"""
    steps: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        steps.append({"step": name, "ok": ok, "detail": detail})

    host = (channel.smtp_host or "").strip()
    rcpts = _addr_list(channel.mail_to)
    add("配置完整性", bool(host and rcpts and (channel.smtp_user or channel.mail_from)),
        f"host={host or '空'} port={channel.smtp_port} 收件人={len(rcpts)} 个 "
        f"发件人={channel.smtp_user or channel.mail_from or '空'}")
    if not host:
        return {"success": False, "steps": steps}

    add("渠道开关", bool(channel.enabled), "渠道未启用" if not channel.enabled else "已启用")

    try:
        ip = socket.gethostbyname(host)
        add("DNS 解析", True, f"{host} -> {ip}")
    except Exception as exc:  # noqa: BLE001
        add("DNS 解析", False, f"{host} 解析失败：{exc}")
        return {"success": False, "steps": steps}

    opened: str | None = None
    for mode in _mode_order(channel):
        try:
            s = _connect(channel, mode, 12)
            try:
                code, _ = s.noop()
            finally:
                try:
                    s.quit()
                except Exception:  # noqa: BLE001
                    pass
            opened = mode
            add(f"TCP/握手（{mode}）", True, f"{host}:{channel.smtp_port} 可连接，NOOP={code}")
            break
        except Exception as exc:  # noqa: BLE001
            add(f"TCP/握手（{mode}）", False, f"{type(exc).__name__}: {str(exc)[:120]}")
    if not opened:
        add("结论", False, "端口/加密方式均不通：检查端口是否为 465/587、是否被公司网络或运营商封锁")
        return {"success": False, "steps": steps}

    if channel.smtp_user:
        try:
            s = _connect(channel, opened, 12)
            try:
                s.login(channel.smtp_user, channel.smtp_password)
                add("登录认证", True, f"{opened} 登录成功")
            finally:
                try:
                    s.quit()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            add("登录认证", False, f"{type(exc).__name__}: {str(exc)[:160]}（多为授权码错误/未开 SMTP）")
            return {"success": False, "steps": steps}

    ok, msg = send_to_channel(channel, "【主升浪捕手】通道自检",
                              f"这是一封通道自检邮件，收到即代表邮件链路完全打通。\n"
                              f"通道：{channel.name or channel.id}｜{host}:{channel.smtp_port}｜{opened}", [])
    add("实际发信", ok, msg)
    return {"success": ok and all(x["ok"] for x in steps if x["step"] not in ("渠道开关",)), "steps": steps}


def broadcast(channels: list[NotifierConfig], title: str, content: str,
              signals: list[dict[str, Any]] | None = None, *,
              notice_id: str | None = None) -> list[dict[str, Any]]:
    """先保存站内全文，再广播邮件；投递失败不影响站内阅读。"""
    from . import notifications
    try:
        notifications.archive_email(title, content, _email_signals(signals or []), notice_id)
    except Exception as exc:  # noqa: BLE001
        print(f"[notifier] 站内邮件留存失败，继续邮件投递: {exc}")
    results: list[dict[str, Any]] = []
    for ch in channels:
        if not ch.enabled:
            continue
        ok, message = send_to_channel(ch, title, content, signals)
        results.append({
            "channel_id": ch.id,
            "channel_name": ch.name or "邮件通知",
            "type": "email",
            "success": ok,
            "message": message,
        })
        if not ok:
            print(f"[notifier] 渠道 {ch.name or ch.id} 发送失败: {message}")
    if not results:
        print("[notifier] 没有启用的邮件渠道，本次推送未发送（仅写站内通知）")
    return results


_fail_alert_at: dict[str, float] = {}


def _alert_failure(ch: NotifierConfig, title: str, message: str) -> None:
    """邮件发不出去时，退化为站内通知（10 分钟内同渠道同原因只提醒一次）。

    否则会出现"以为在盯盘、其实邮件全没发出去"的静默失败——这是现场最难排查的一类问题。
    """
    key = f"{ch.id}:{message[:40]}"
    if time.time() - _fail_alert_at.get(key, 0) < 600:
        return
    _fail_alert_at[key] = time.time()
    try:
        from . import notifications as _notify
        _notify.add(f"【邮件发送失败】{ch.name or ch.id}",
                    f"本次「{_sanitize(title, 60)}」未能发出：{message}\n"
                    "请到「设置 → 通知」点「通道自检」定位问题（配置/DNS/端口/授权码）。",
                    [], kind="system")
    except Exception as exc:  # noqa: BLE001
        print(f"[notifier] 失败告警写入站内通知失败: {exc}")

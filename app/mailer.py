"""KJ云学习 —— 邮件发送（SMTP，纯标准库）。

配置来源优先级：
1. 环境变量（推荐，写在 docker-compose.yml 里，不进数据库）
2. 默认值

环境变量：
    STUDY_HUB_SMTP_HOST      smtp.qq.com
    STUDY_HUB_SMTP_PORT      465
    STUDY_HUB_SMTP_SSL       ssl | starttls | none   （默认 ssl）
    STUDY_HUB_SMTP_USER      发信邮箱账号
    STUDY_HUB_SMTP_PASS      授权码 / 密码
    STUDY_HUB_SMTP_FROM      发件人显示名（默认 KJ云学习）
    STUDY_HUB_SMTP_FROM_ADDR 发件人地址（默认同账号）
    STUDY_HUB_EMAIL_VERIFY   1 开启「注册需要邮箱验证码」
    STUDY_HUB_RESET_EMAIL    1 开启「邮箱找回密码」

发信失败不抛异常，返回 ``(False, 原因)``，调用方转成前端提示。
"""

from __future__ import annotations

import os
import smtplib
import socket
import ssl
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid

BRAND = "KJ云学习"
TIMEOUT = 20


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def config() -> dict:
    return {
        "host": _env("STUDY_HUB_SMTP_HOST"),
        "port": _env("STUDY_HUB_SMTP_PORT", "465"),
        "mode": _env("STUDY_HUB_SMTP_SSL", "ssl").lower(),
        "user": _env("STUDY_HUB_SMTP_USER"),
        "password": _env("STUDY_HUB_SMTP_PASS"),
        "from_name": _env("STUDY_HUB_SMTP_FROM", BRAND),
        "from_addr": _env("STUDY_HUB_SMTP_FROM_ADDR"),
    }


def is_configured() -> bool:
    cfg = config()
    return bool(cfg["host"] and cfg["user"] and cfg["password"])


def register_verify_enabled() -> bool:
    """注册是否必须邮箱验证（需要 SMTP 已配置）。"""
    return _env("STUDY_HUB_EMAIL_VERIFY") == "1" and is_configured()


def reset_enabled() -> bool:
    """是否开放邮箱找回密码（需要 SMTP 已配置）。"""
    return _env("STUDY_HUB_RESET_EMAIL") == "1" and is_configured()


def _sender(cfg: dict) -> tuple[str, str]:
    return cfg["from_name"] or BRAND, cfg["from_addr"] or cfg["user"]


def _connect(cfg: dict) -> smtplib.SMTP:
    host = cfg["host"]
    try:
        port = int(cfg["port"] or 465)
    except ValueError:
        port = 465
    mode = cfg["mode"] or "ssl"
    if mode == "ssl":
        client: smtplib.SMTP = smtplib.SMTP_SSL(
            host, port, timeout=TIMEOUT, context=ssl.create_default_context()
        )
    else:
        client = smtplib.SMTP(host, port, timeout=TIMEOUT)
        client.ehlo()
        if mode == "starttls":
            client.starttls(context=ssl.create_default_context())
            client.ehlo()
    if cfg["user"]:
        client.login(cfg["user"], cfg["password"])
    return client


def send(to_addr: str, subject: str, text: str, html: str = "") -> tuple[bool, str]:
    """发送一封邮件，返回 (是否成功, 失败原因)。"""
    cfg = config()
    if not is_configured():
        return False, "邮件服务未配置"
    to_addr = str(to_addr or "").strip()
    if not to_addr or "@" not in to_addr:
        return False, "收件地址不合法"

    name, addr = _sender(cfg)
    message = MIMEMultipart("alternative")
    message["Subject"] = Header(subject, "utf-8")
    message["From"] = formataddr((str(Header(name, "utf-8")), addr))
    message["To"] = to_addr
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain=addr.split("@")[-1] or "localhost")
    message.attach(MIMEText(text, "plain", "utf-8"))
    if html:
        message.attach(MIMEText(html, "html", "utf-8"))

    try:
        client = _connect(cfg)
    except smtplib.SMTPAuthenticationError:
        return False, "邮件服务登录失败，请检查账号与授权码"
    except (socket.timeout, TimeoutError):
        return False, "连接邮件服务器超时"
    except (ssl.SSLError, smtplib.SMTPException, OSError) as exc:
        return False, "连接邮件服务器失败：%s" % str(exc)[:120]
    try:
        client.sendmail(addr, [to_addr], message.as_string())
        return True, ""
    except smtplib.SMTPRecipientsRefused:
        return False, "收件地址被邮件服务器拒绝"
    except (smtplib.SMTPException, OSError) as exc:
        return False, "发送失败：%s" % str(exc)[:120]
    finally:
        try:
            client.quit()
        except (smtplib.SMTPException, OSError):
            try:
                client.close()
            except OSError:
                pass


def code_mail(code: str, purpose: str, minutes: int = 10) -> tuple[str, str, str]:
    """验证码邮件，返回 (主题, 纯文本, HTML)。"""
    titles = {"register": "注册验证", "reset": "重置密码", "bind": "绑定邮箱"}
    action = titles.get(purpose, "身份验证")
    subject = "%s%s验证码：%s" % (BRAND, action, code)
    text = (
        "你好：\n\n"
        "你正在%s%s，本次验证码是：\n\n"
        "    %s\n\n"
        "验证码 %d 分钟内有效，请勿泄露给他人。\n"
        "如果这不是你本人的操作，请忽略本邮件，你的账号不会有任何变化。\n\n"
        "—— %s\n"
    ) % (BRAND, action, code, minutes, BRAND)
    html = """<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="margin:0;padding:24px;background:#f5f6f8;font-family:-apple-system,'Segoe UI','Microsoft YaHei',sans-serif;">
  <table role="presentation" width="100%%" cellpadding="0" cellspacing="0" style="max-width:520px;margin:0 auto;background:#fff;border-radius:12px;box-shadow:0 2px 12px rgba(0,0,0,.06);">
    <tr><td style="padding:28px 32px 8px;">
      <h2 style="margin:0 0 8px;font-size:18px;color:#1f2328;">%s · %s</h2>
      <p style="margin:0;color:#6b7280;font-size:14px;">你正在进行%s操作，请输入下面的验证码：</p>
    </td></tr>
    <tr><td style="padding:16px 32px;">
      <div style="background:#f0f4ff;border:1px solid #d6e0ff;border-radius:10px;padding:20px;text-align:center;">
        <span style="font-size:34px;letter-spacing:10px;font-weight:700;color:#2563eb;font-family:Menlo,Consolas,monospace;">%s</span>
      </div>
    </td></tr>
    <tr><td style="padding:0 32px 8px;">
      <p style="margin:0;color:#6b7280;font-size:13px;">验证码 <strong>%d 分钟</strong>内有效，请勿泄露给他人。</p>
      <p style="margin:8px 0 0;color:#9ca3af;font-size:12px;">如果这不是你本人的操作，请忽略本邮件，你的账号不会有任何变化。</p>
    </td></tr>
    <tr><td style="padding:16px 32px 28px;border-top:1px solid #f0f0f0;">
      <p style="margin:0;color:#9ca3af;font-size:12px;">—— %s</p>
    </td></tr>
  </table>
</body></html>""" % (BRAND, action, action, code, minutes, BRAND)
    return subject, text, html

#!/usr/bin/env python3
"""SMTP 连通性与投递探针。

用途：确认信「日志显示已发、收件箱却收不到」时，区分两种情况：
  A) SMTP 服务器直接拒收（会看到 5xx）
  B) 服务器 250 收下、但对方邮箱拒收/丢进垃圾箱（日志只有 250 queued，需要收件端排查）

会打印完整 SMTP 会话（set_debuglevel(1)）与 Message-ID，便于拿 Message-ID
去邮箱服务商的「自助查询/退信原因」里对。

用法（GitHub Actions 里由 smtp-probe.yml 调用）：
    SMTP_HOST=... SMTP_PORT=465 SMTP_USER=... SMTP_PASS=... \
        python tools/smtp_probe.py --to a@x.com,b@y.com
"""

from __future__ import annotations

import argparse
import os
import smtplib
import ssl
import sys
import time
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid


def build(sender: str, name: str, to: list[str], subject: str, body: str, msgid: str) -> MIMEText:
    msg = MIMEText(body, "plain", "utf-8")
    msg["From"] = formataddr((str(Header(name, "utf-8")), sender))
    msg["To"] = ", ".join(to)
    msg["Subject"] = str(Header(subject, "utf-8"))
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = msgid
    return msg


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SMTP 投递探针")
    ap.add_argument("--to", required=True, help="收件人，逗号分隔")
    ap.add_argument("--subject", default="", help="主题")
    args = ap.parse_args(argv)

    host = os.environ.get("SMTP_HOST", "").strip()
    port = int(os.environ.get("SMTP_PORT", "465") or 465)
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "").strip()
    name = os.environ.get("SMTP_FROM_NAME", "").strip() or "文献在线"
    to = [x.strip() for x in args.to.split(",") if x.strip()]

    print(f"host={host} port={port} user={user} 收件人={to}")
    if not (host and user and password and to):
        print("缺少 SMTP_HOST / SMTP_USER / SMTP_PASS 或收件人")
        return 2

    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    subject = args.subject.strip() or f"SMTP 探针 {stamp}"
    msgid = make_msgid(domain=user.split("@")[-1] or "localhost")
    body = (
        f"这是一封 SMTP 投递探针邮件，发送时间 {stamp}。\n\n"
        f"Message-ID: {msgid}\n\n"
        "如果你在收件箱看到了它，说明这条 SMTP 通道对你这个邮箱是通的；\n"
        "如果它出现在垃圾邮件里，请把发件人加白名单。\n"
    )
    msg = build(user, name, to, subject, body, msgid)
    print(f"Message-ID {msgid}")

    ctx = ssl.create_default_context()
    try:
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, context=ctx, timeout=60)
        else:
            server = smtplib.SMTP(host, port, timeout=60)
        server.set_debuglevel(1)  # 打印完整会话，看到 250 / 5xx 原文
        if port != 465:
            server.ehlo()
            server.starttls(context=ctx)
            server.ehlo()
        server.login(user, password)
        # 逐个投递：sendmail 返回「被拒收件人 dict」，空 dict 表示全部被接收
        for rcpt in to:
            refused = server.sendmail(user, [rcpt], msg.as_string())
            if refused:
                print(f"sendmail -> {rcpt}: 被拒 {refused}")
            else:
                print(f"sendmail -> {rcpt}: 250 服务器已接收（投递成功与否要看收件端）")
        server.quit()
    except smtplib.SMTPRecipientsRefused as exc:
        print(f"收件人被拒（这是关键词）：{exc.recipients}")
        return 3
    except Exception as exc:  # noqa: BLE001
        print(f"发送失败：{type(exc).__name__}: {exc}")
        return 1
    print("探针发送完成（服务器已收下；若收件箱没有，请用上面的 Message-ID 查退信原因）")
    return 0


if __name__ == "__main__":
    sys.exit(main())

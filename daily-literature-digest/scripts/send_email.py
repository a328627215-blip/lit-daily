#!/usr/bin/env python3
"""Zero-dependency SMTP email sender with HTML body and PDF/XLSX attachments.

Credentials are ALWAYS read from environment variables (never stored in config JSON):
  SMTP_HOST       e.g. smtp.qq.com / smtp.163.com / smtp.gmail.com
  SMTP_PORT       465 (SSL, default) or 587 (STARTTLS)
  SMTP_USER       sender email address
  SMTP_PASS       SMTP authorization code / app password
  SMTP_FROM_NAME  optional sender display name (default: 每日文献摘要)

Usage:
    python send_email.py --to user@example.com --subject-file subject.txt \
        --html 2026-12-13-email.html --attach 2026.12.13.pdf
    python send_email.py --to a@x.com,b@x.com --subject "每日文献摘要" \
        --html email.html --attach 2026.12.13.pdf --dry-run preview.eml
"""

from __future__ import annotations

import argparse
import mimetypes
import os
import smtplib
import ssl
from email.header import Header
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate
from pathlib import Path


def build_message(
    *,
    sender_email: str,
    sender_name: str,
    recipients: list[str],
    subject: str,
    html_body: str,
    attachments: list[Path],
) -> MIMEMultipart:
    msg = MIMEMultipart("mixed")
    msg["From"] = formataddr((str(Header(sender_name, "utf-8")), sender_email))
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = str(Header(subject, "utf-8"))
    msg["Date"] = formatdate(localtime=True)

    alt = MIMEMultipart("alternative")
    plain_fallback = "请使用支持 HTML 的邮箱客户端查看每日文献摘要正文，完整报告见附件 PDF。"
    alt.attach(MIMEText(plain_fallback, "plain", "utf-8"))
    alt.attach(MIMEText(html_body, "html", "utf-8"))
    msg.attach(alt)

    for att in attachments:
        if not att.exists():
            raise FileNotFoundError(f"附件不存在：{att}")
        ctype, _ = mimetypes.guess_type(str(att))
        subtype = (ctype.split("/", 1)[1] if ctype and "/" in ctype else "octet-stream")
        part = MIMEApplication(att.read_bytes(), _subtype=subtype)
        part.add_header("Content-Disposition", "attachment", filename=("utf-8", "", att.name))
        msg.attach(part)
    return msg


def send_smtp(
    msg: MIMEMultipart,
    recipients: list[str],
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    timeout: int = 180,  # 2-3MB 附件（PDF+XLSX）走 QQ SMTP 30 秒常常发不完，DATA 阶段会 write timeout
) -> None:
    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=timeout) as server:
            server.login(user, password)
            server.sendmail(user, recipients, msg.as_string())
    else:
        with smtplib.SMTP(host, port, timeout=timeout) as server:
            server.ehlo()
            server.starttls(context=ctx)
            server.ehlo()
            server.login(user, password)
            server.sendmail(user, recipients, msg.as_string())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="通过 SMTP 发送每日文献摘要 HTML 邮件及 PDF 附件")
    ap.add_argument("--to", required=True, help="收件人邮箱（多个用逗号分隔）")
    ap.add_argument("--subject", default="", help="邮件主题")
    ap.add_argument("--subject-file", default="", help="从文件读取邮件主题")
    ap.add_argument("--html", required=True, help="HTML 邮件正文路径")
    ap.add_argument("--attach", action="append", default=[], help="附件路径（可重复传多个，如 2026.12.13.pdf）")
    ap.add_argument("--dry-run", default="", help="不真实发信，将组装好的 .eml 写到该路径用于自检")
    args = ap.parse_args(argv)

    recipients = [x.strip() for x in args.to.split(",") if x.strip()]
    if not recipients:
        raise SystemExit("收件人为空")

    subject = args.subject.strip()
    if not subject and args.subject_file:
        subject = Path(args.subject_file).expanduser().read_text(encoding="utf-8").strip()
    if not subject:
        subject = "每日文献摘要"

    html_body = Path(args.html).expanduser().read_text(encoding="utf-8")
    attachments = [Path(a).expanduser() for a in args.attach if a.strip()]

    host = os.environ.get("SMTP_HOST", "").strip()
    port = int(os.environ.get("SMTP_PORT", "465").strip() or "465")
    user = os.environ.get("SMTP_USER", "").strip() or "digest@localhost"
    password = os.environ.get("SMTP_PASS", "").strip()
    from_name = os.environ.get("SMTP_FROM_NAME", "").strip() or "每日文献摘要"

    msg = build_message(
        sender_email=user,
        sender_name=from_name,
        recipients=recipients,
        subject=subject,
        html_body=html_body,
        attachments=attachments,
    )

    if args.dry_run:
        out = Path(args.dry_run).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(msg.as_string(), encoding="utf-8")
        print(f"[dry-run] 已生成邮件预览：{out.resolve()}（附件 {len(attachments)} 个）")
        return 0

    if not host or not password or user == "digest@localhost":
        print("SMTP 环境变量未配置（需要 SMTP_HOST / SMTP_USER / SMTP_PASS），已跳过发信。")
        return 3

    send_smtp(msg, recipients, host=host, port=port, user=user, password=password)
    print(f"邮件发送成功 -> {', '.join(recipients)}（附件：{', '.join(a.name for a in attachments) or '无'}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

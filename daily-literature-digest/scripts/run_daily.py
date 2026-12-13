#!/usr/bin/env python3
"""End-to-end daily digest orchestrator for GitHub Actions / crontab / Task Scheduler.

Executes the full automated pipeline:
  1. Resolve config (allowing RECIPIENT_EMAIL / CROSSREF_MAILTO / ELSEVIER_API_KEY env overrides)
  2. daily_literature_digest.py fetch
  3. summarize_llm.py -> YYYY-MM-DD.md + zh_YYYY-MM-DD.json
  4. markdown_to_pdf.py -> YYYY.MM.DD.pdf (1. 列表清单  2. 摘要与创新性总结)
  5. markdown_to_email.py -> YYYY-MM-DD-email.html + subject.txt
  6. merge_to_site.py -> refresh literature-online/ (data.json + index.json + chunks/ + data.js)
  7. export_xlsx.py -> daily Excel checklist (when openpyxl is installed)
  8. send_email.py -> SMTP send HTML + YYYY.MM.DD.pdf attachment
  9. daily_literature_digest.py mark-success -> advance state.json

Usage:
    python run_daily.py --config config.github.json --output-dir ./digests --site ./literature-online/data.json
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent


def run_step(name: str, cmd: list[str], *, allow_codes: set[int] | None = None) -> subprocess.CompletedProcess:
    print(f"\n==> [{name}] {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, text=True, encoding="utf-8", errors="replace", capture_output=True)
    if proc.stdout:
        print(proc.stdout.rstrip(), flush=True)
    if proc.stderr:
        print(proc.stderr.rstrip(), file=sys.stderr, flush=True)
    ok_codes = allow_codes or {0}
    if proc.returncode not in ok_codes:
        raise SystemExit(f"步骤 [{name}] 失败（exit={proc.returncode}）")
    return proc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="每日文献追踪全自动闭环执行脚本（适配 GitHub Actions / 定时任务）")
    ap.add_argument("--config", required=True, help="配置文件路径（如 config.github.json）")
    ap.add_argument("--output-dir", default="", help="归档根目录（默认读配置，自动转绝对路径）")
    ap.add_argument("--site", default="", help="可选：站点 data.json 路径，自动合并并刷新分片/data.js")
    ap.add_argument("--include-seen", action="store_true", help="忽略 state.json 去重（首次试跑用）")
    ap.add_argument("--skip-empty-email", action="store_true", help="当天 0 篇新文时不发空邮件")
    ap.add_argument("--no-email", action="store_true", help="跳过 SMTP 发信（仅生成归档与 PDF）")
    ap.add_argument("--attach-xlsx", action="store_true", help="除 YYYY.MM.DD.pdf 外同时附带 .xlsx 清单")
    ap.add_argument("--include-en-abstract", action="store_true", help="PDF 卡片中也附带英文原摘要")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--mock-llm", action="store_true", help="离线测试：使用 mock 摘要不调外部 LLM")
    ap.add_argument("--fetch-json", default="", help="可选：跳过抓取步骤，直接用已有 fetch JSON 跑后续流程")
    args = ap.parse_args(argv)

    cfg_path = Path(args.config).expanduser().resolve()
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    # Allow CI Secrets to override sensitive addresses without committing them to git
    env_recipient = os.environ.get("RECIPIENT_EMAIL", "").strip()
    env_mailto = os.environ.get("CROSSREF_MAILTO", "").strip()
    env_elsevier = os.environ.get("ELSEVIER_API_KEY", "").strip()
    if env_recipient:
        cfg["recipient_email"] = env_recipient
    if env_mailto:
        cfg["crossref_mailto"] = env_mailto
    elif env_recipient and cfg.get("crossref_mailto", "").endswith("@example.com"):
        # If recipient is comma-separated, take the first email for Crossref polite pool
        cfg["crossref_mailto"] = env_recipient.split(",")[0].strip()
    if env_elsevier:
        cfg["elsevier_api_key"] = env_elsevier

    raw_out = args.output_dir or cfg.get("output_dir") or "digests"
    out_dir = Path(raw_out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg["output_dir"] = str(out_dir)

    py = sys.executable

    with tempfile.TemporaryDirectory() as td:
        resolved_cfg = Path(td) / "resolved.config.json"
        resolved_cfg.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

        # 1) Fetch
        if args.fetch_json:
            data_json = Path(args.fetch_json).expanduser().resolve()
        else:
            fetch_cmd = [
                py, str(SCRIPT_DIR / "daily_literature_digest.py"),
                "--config", str(resolved_cfg),
                "fetch", "--workers", str(args.workers),
            ]
            if args.include_seen:
                fetch_cmd.append("--include-seen")
            proc = run_step("1/8 抓取新论文", fetch_cmd)
            lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
            data_json = Path(lines[-1])
            if not data_json.exists():
                raise SystemExit(f"未能定位抓取 JSON：{data_json}")

        payload = json.loads(data_json.read_text(encoding="utf-8"))
        papers = payload.get("papers") or []
        run_day = str(payload.get("run_id") or date.today().isoformat())[:10]
        dot_day = run_day.replace("-", ".")

        md_path = out_dir / f"{run_day}.md"
        zh_path = out_dir / "data" / f"zh_{run_day}.json"
        pdf_path = out_dir / f"{dot_day}.pdf"
        email_html = out_dir / f"{run_day}-email.html"
        subject_txt = out_dir / f"{run_day}-subject.txt"
        xlsx_path = out_dir / "清单" / f"{run_day}-清单.xlsx"

        # 2) Summarize with LLM
        sum_cmd = [
            py, str(SCRIPT_DIR / "summarize_llm.py"),
            "--data", str(data_json),
            "--out-md", str(md_path),
            "--out-zh", str(zh_path),
        ]
        if args.mock_llm:
            sum_cmd.append("--mock")
        run_step("2/8 生成中文摘要与创新点", sum_cmd)

        # 3) Generate YYYY.MM.DD.pdf
        pdf_cmd = [
            py, str(SCRIPT_DIR / "markdown_to_pdf.py"),
            str(md_path), str(pdf_path), "--date", dot_day,
        ]
        if args.include_en_abstract:
            pdf_cmd.append("--include-en-abstract")
        run_step("3/8 生成 PDF 报告", pdf_cmd)

        # 4) Render email HTML
        run_step(
            "4/8 渲染邮件正文 HTML",
            [py, str(SCRIPT_DIR / "markdown_to_email.py"), str(md_path), str(email_html), "--subject-out", str(subject_txt)],
        )

        # 5) Merge into site (optional)
        site_path = Path(args.site).expanduser().resolve() if args.site else None
        if site_path:
            run_step(
                "5/8 更新在线文献库站点",
                [py, str(SCRIPT_DIR / "merge_to_site.py"), "--site", str(site_path), "--md", str(md_path), "--no-backup"],
            )
        else:
            print("\n==> [5/8 更新在线文献库站点] 跳过（未传 --site）")

        # 6) Export daily Excel checklist (optional if openpyxl installed)
        xlsx_ready = False
        try:
            import openpyxl  # noqa: F401

            run_step(
                "6/8 导出 Excel 清单",
                [
                    py, str(SCRIPT_DIR / "export_xlsx.py"),
                    "--config", str(resolved_cfg),
                    "--data", str(data_json),
                    "--zh", str(zh_path),
                    "--date", run_day,
                    "--out", str(xlsx_path),
                ],
            )
            xlsx_ready = xlsx_path.exists()
        except ImportError:
            print("\n==> [6/8 导出 Excel 清单] 跳过（未安装 openpyxl）")

        # 7) Send email via SMTP
        email_status = "skipped"
        recipient = str(cfg.get("recipient_email") or "").strip()
        if args.no_email:
            email_status = "skipped"
            print("\n==> [7/8 发送邮件] 跳过（--no-email）")
        elif args.skip_empty_email and not papers:
            email_status = "skipped"
            print("\n==> [7/8 发送邮件] 跳过（本期 0 篇新文献）")
        elif not recipient or recipient.endswith("@example.com"):
            email_status = "not-configured"
            print("\n==> [7/8 发送邮件] 跳过（未配置真实收件人 RECIPIENT_EMAIL）")
        else:
            mail_cmd = [
                py, str(SCRIPT_DIR / "send_email.py"),
                "--to", recipient,
                "--subject-file", str(subject_txt),
                "--html", str(email_html),
                "--attach", str(pdf_path),
            ]
            if args.attach_xlsx and xlsx_ready:
                mail_cmd.extend(["--attach", str(xlsx_path)])
            res = run_step("7/8 发送带 PDF 附件邮件", mail_cmd, allow_codes={0, 3})
            email_status = "sent" if res.returncode == 0 else "not-configured"

        # 8) Mark success (only after Markdown archive exists!)
        if not args.fetch_json:
            run_step(
                "8/8 更新去重窗口 state.json",
                [
                    py, str(SCRIPT_DIR / "daily_literature_digest.py"),
                    "--config", str(resolved_cfg),
                    "mark-success",
                    "--data-file", str(data_json),
                    "--digest-file", str(md_path),
                    # 必须显式传：mark-success 分支只认 state_file / 默认路径，不读 output_dir，
                    # 不传就会写到 daily-literature-digests/state.json，与 fetch 用的不是同一个文件。
                    "--state-file", str(out_dir / "state.json"),
                    "--email-status", email_status,
                ],
            )
        else:
            print("\n==> [8/8 更新去重窗口 state.json] 跳过（离线 --fetch-json 模式）")

    print(f"\n全流程完成！PDF 报告：{pdf_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

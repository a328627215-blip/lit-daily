#!/usr/bin/env python3
"""Render a daily literature digest Markdown archive into a polished PDF (`YYYY.MM.DD.pdf`).

Structure explicitly follows the two-part research digest layout:
  1. 一、文献列表清单（紧凑汇总表：序号 / 标题 / 期刊 / 日期 / 分层 / PDF / DOI 链接）
  2. 二、每篇文章摘要与创新性总结（逐篇卡片：标题、作者单位、中文摘要【问题/方法/发现】、主要创新点、适用边界）

Uses system Edge/Chrome/Chromium headless `--print-to-pdf` (zero Python dependencies;
works out-of-the-box on Windows Edge and GitHub Actions Ubuntu Chromium).

Usage:
    python markdown_to_pdf.py 2026-12-13.md 2026.12.13.pdf
    python markdown_to_pdf.py 2026-12-13.md --out-dir /abs/output --include-en-abstract
"""

from __future__ import annotations

import argparse
import html
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import digest_parser as dp  # noqa: E402

TIER_LABEL = {"A": "A 直接关联", "B": "B 方法参考", "C": "C 扩展待核"}
TIER_STYLE = {
    "A": ("#065F46", "#D1FAE5"),
    "B": ("#1E40AF", "#DBEAFE"),
    "C": ("#92400E", "#FEF3C7"),
}


def dot_date_from_name(path: Path) -> str:
    m = re.search(r"(\d{4})[-._](\d{2})[-._](\d{2})", path.name)
    if m:
        return f"{m.group(1)}.{m.group(2)}.{m.group(3)}"
    return date.today().strftime("%Y.%m.%d")


def _esc(val: str) -> str:
    return html.escape(val or "", quote=True)


def _kv_map(paper: dict[str, Any]) -> dict[str, str]:
    return {k: dp.strip_markdown(v) for k, v in (paper.get("kv") or [])}


def _extract_paper_fields(paper: dict[str, Any]) -> dict[str, Any]:
    kv = _kv_map(paper)
    meta_head, journal_meta, doi_rows = dp.split_meta(paper.get("meta", ""))
    doi = ""
    for _k, v in doi_rows:
        doi = dp.extract_doi(v)
        if doi:
            break
    if not doi:
        doi = dp.extract_doi(paper.get("meta", "")) or dp.extract_doi(kv.get("DOI", ""))
    pub_date = ""
    dm = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", meta_head)
    if dm:
        pub_date = dm.group(1)
    journal = dp.strip_markdown(journal_meta) or re.sub(r"[（(]\d+\s*篇[)）]$", "", paper.get("section", "")).strip()
    tier = (paper.get("tier") or "").strip().upper()[:1]
    if tier not in ("A", "B", "C"):
        tier = "A" if paper.get("abstract_en") or paper.get("abstract_zh") else "C"
    evidence = (paper.get("evidence") or "").strip() or (
        "摘要核对" if (paper.get("abstract_en") or paper.get("abstract_zh")) else "题名筛选"
    )
    return {
        "zh_title": dp.strip_markdown(paper.get("zh_title") or ""),
        "en_title": dp.strip_markdown(paper.get("en_title") or ""),
        "journal": journal,
        "date": pub_date,
        "doi": doi,
        "url": f"https://doi.org/{doi}" if doi else "",
        "tier": tier,
        "evidence": evidence,
        "authors": kv.get("作者", ""),
        "aff1": kv.get("第一作者单位") or kv.get("全部单位") or "",
        "corr": kv.get("通讯作者", ""),
        "keywords": kv.get("关键词命中", ""),
        "pdf": kv.get("PDF", ""),
        "abstract_en": " ".join(dp.strip_markdown(x) for x in (paper.get("abstract_en") or []) if x.strip()),
        "abstract_zh": dp.strip_markdown(paper.get("abstract_zh") or ""),
        "innovations": [dp.strip_markdown(x) for x in (paper.get("innovations") or []) if x.strip()],
        "boundary": dp.strip_markdown(paper.get("boundary") or ""),
    }


def _format_zh_html(text: str) -> str:
    if not text:
        return '<p class="muted">摘要暂缺（出版商未开放，仅作题名级记录）。</p>'
    segs = dp.split_zh(text)
    out: list[str] = []
    for seg in segs:
        s = _esc(seg)
        s = re.sub(r"^(【(?:问题|方法|发现|结论)】)", r'<strong class="zh-tag">\1</strong>', s)
        out.append(f'<p class="zh-para">{s}</p>')
    return "".join(out)


def build_print_html(md_text: str, *, report_date: str = "", include_en_abstract: bool = False) -> str:
    """Build a self-contained print-ready HTML document for PDF rendering."""
    parsed = dp.parse_digest(md_text)
    title = parsed["title"] or f"每日文献摘要 · {report_date or date.today().strftime('%Y.%m.%d')}"
    papers = [_extract_paper_fields(p) for p in parsed["papers"]]

    # Capture closing "本期观察" if present
    notes_lines: list[str] = []
    for sec in parsed["sections"]:
        if "观察" in sec["heading"] or "总结" in sec["heading"] or "综述" in sec["heading"]:
            for ln in sec["raw_body"]:
                s = ln.strip()
                if s and s != "---":
                    notes_lines.append(dp.strip_markdown(s.lstrip("- ").strip()))

    tiers = Counter(p["tier"] for p in papers)
    evidences = Counter(p["evidence"] for p in papers)
    orig_cnt = evidences.get("原文核对", 0)
    journals_cnt = len({p["journal"] for p in papers if p["journal"]})

    # Part 1: Compact checklist table
    table_rows: list[str] = []
    for idx, p in enumerate(papers, 1):
        display_title = p["zh_title"] or p["en_title"] or "(无标题)"
        en_sub = f'<div class="tbl-en">{_esc(p["en_title"])}</div>' if p["zh_title"] and p["en_title"] else ""
        fg, bg = TIER_STYLE.get(p["tier"], ("#374151", "#F3F4F6"))
        doi_cell = (
            f'<a href="{_esc(p["url"])}">{_esc(p["doi"])}</a>'
            if p["doi"] else '<span class="muted">—</span>'
        )
        table_rows.append(
            f"<tr>"
            f'<td class="c-idx">{idx}</td>'
            f'<td class="c-title"><a class="anchor" href="#p-{idx}">{_esc(display_title)}</a>{en_sub}</td>'
            f'<td class="c-journal">{_esc(p["journal"])}</td>'
            f'<td class="c-date">{_esc(p["date"] or "—")}</td>'
            f'<td class="c-tier"><span class="pill" style="color:{fg};background:{bg}">{_esc(p["tier"])}</span></td>'
            f'<td class="c-doi">{doi_cell}</td>'
            f"</tr>"
        )

    # Part 2: Per-paper summary & innovation cards
    cards: list[str] = []
    for idx, p in enumerate(papers, 1):
        fg, bg = TIER_STYLE.get(p["tier"], ("#374151", "#F3F4F6"))
        main_title = p["zh_title"] or p["en_title"]
        en_line = f'<div class="card-en">{_esc(p["en_title"])}</div>' if p["zh_title"] and p["en_title"] else ""
        meta_bits = [b for b in (p["journal"], p["date"]) if b]
        meta_line = " ｜ ".join(meta_bits)
        doi_html = f'<a href="{_esc(p["url"])}">{_esc(p["doi"])}</a>' if p["doi"] else "—"

        kv_rows: list[str] = []
        if p["authors"]:
            kv_rows.append(f"<tr><th>作者</th><td>{_esc(p['authors'])}</td></tr>")
        if p["aff1"]:
            kv_rows.append(f"<tr><th>单位</th><td>{_esc(p['aff1'])}</td></tr>")
        if p["keywords"]:
            kv_rows.append(f"<tr><th>命中词</th><td>{_esc(p['keywords'])}</td></tr>")
        if p["pdf"]:
            kv_rows.append(f"<tr><th>PDF</th><td>{_esc(p['pdf'])}</td></tr>")
        kv_rows.append(f"<tr><th>DOI</th><td>{doi_html}</td></tr>")

        inno_html = ""
        if p["innovations"]:
            lis = "".join(f"<li>{_esc(x)}</li>" for x in p["innovations"])
            inno_html = f'<div class="sec-sub">创新性总结</div><ul class="inno-list">{lis}</ul>'

        boundary_html = (
            f'<div class="boundary"><strong>适用边界：</strong>{_esc(p["boundary"])}</div>'
            if p["boundary"] else ""
        )
        en_abs_html = (
            f'<div class="sec-sub">英文摘要</div><p class="en-abs">{_esc(p["abstract_en"])}</p>'
            if (include_en_abstract and p["abstract_en"]) else ""
        )

        cards.append(
            f'<article class="paper-card" id="p-{idx}">'
            f'<div class="card-top">'
            f'<span class="num-badge">{idx}</span>'
            f'<span class="pill" style="color:{fg};background:{bg}">{_esc(TIER_LABEL.get(p["tier"], p["tier"]))}</span>'
            f'<span class="pill ev">{_esc(p["evidence"])}</span>'
            f'<span class="card-meta">{_esc(meta_line)}</span>'
            f"</div>"
            f'<h3 class="card-title">{_esc(main_title)}</h3>'
            f"{en_line}"
            f'<table class="kv-table">{"".join(kv_rows)}</table>'
            f'<div class="sec-sub">核心摘要</div>'
            f'{_format_zh_html(p["abstract_zh"])}'
            f"{inno_html}"
            f"{boundary_html}"
            f"{en_abs_html}"
            f"</article>"
        )

    notes_html = ""
    if notes_lines:
        items = "".join(f"<li>{_esc(x)}</li>" for x in notes_lines)
        notes_html = f'<section class="notes-box"><h2>三、本期观察</h2><ul>{items}</ul></section>'

    rdate = report_date or date.today().strftime("%Y.%m.%d")
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<title>{_esc(title)}</title>
<style>
  @page {{
    size: A4;
    margin: 16mm 14mm 16mm 14mm;
    @bottom-center {{
      content: "每日文献摘要 · {rdate} · 第 " counter(page) " / " counter(pages) " 页";
      font-size: 8.5pt;
      color: #6B7280;
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: "Microsoft YaHei", "Noto Sans CJK SC", "PingFang SC", "Hiragino Sans GB", Arial, sans-serif;
    font-size: 9.6pt;
    line-height: 1.58;
    color: #1F2937;
    background: #FFFFFF;
  }}
  a {{ color: #1F4E79; text-decoration: none; }}
  .header {{
    border-bottom: 2.5px solid #1F3864;
    padding-bottom: 10px;
    margin-bottom: 14px;
  }}
  .header-row {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    gap: 12px;
  }}
  h1 {{
    margin: 0;
    font-size: 16.5pt;
    color: #1F3864;
    letter-spacing: 0.3px;
  }}
  .date-tag {{
    font-size: 10pt;
    font-weight: 700;
    color: #1F4E79;
    background: #EFF6FF;
    padding: 2px 10px;
    border-radius: 4px;
    white-space: nowrap;
  }}
  .stats-bar {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px 16px;
    margin-top: 8px;
    padding: 7px 12px;
    background: #F4F7FA;
    border-left: 3.5px solid #1F3864;
    font-size: 8.8pt;
    color: #374151;
  }}
  .stats-bar strong {{ color: #1F3864; }}
  h2 {{
    margin: 16px 0 8px;
    font-size: 12pt;
    color: #1F3864;
    border-bottom: 1px solid #CBD5E1;
    padding-bottom: 4px;
    page-break-after: avoid;
  }}
  .checklist {{
    width: 100%;
    border-collapse: collapse;
    font-size: 8.3pt;
    margin-bottom: 14px;
  }}
  .checklist th {{
    background: #1F3864;
    color: #FFFFFF;
    text-align: left;
    padding: 5px 6px;
    font-weight: 600;
  }}
  .checklist td {{
    padding: 5px 6px;
    border-bottom: 1px solid #E5E7EB;
    vertical-align: top;
  }}
  .checklist tr {{ break-inside: avoid; page-break-inside: avoid; }}
  .checklist tr:nth-child(even) td {{ background: #F9FAFB; }}
  .c-idx {{ width: 24px; text-align: center; font-weight: 700; color: #1F3864; }}
  .c-title {{ width: 42%; }}
  .c-journal {{ width: 19%; color: #374151; }}
  .c-date {{ width: 64px; white-space: nowrap; color: #4B5563; }}
  .c-tier {{ width: 34px; text-align: center; }}
  .c-doi {{ width: 18%; word-break: break-all; font-size: 7.6pt; }}
  .tbl-en {{ font-size: 7.6pt; color: #6B7280; margin-top: 1px; }}
  .pill {{
    display: inline-block;
    padding: 1px 6px;
    border-radius: 3px;
    font-size: 7.8pt;
    font-weight: 600;
    white-space: nowrap;
  }}
  .pill.ev {{ background: #EEF2F7; color: #475569; }}
  .paper-card {{
    border: 1px solid #D8E1EC;
    border-radius: 6px;
    padding: 10px 12px;
    margin-bottom: 11px;
    background: #FFFFFF;
    break-inside: avoid;
    page-break-inside: avoid;
  }}
  .card-top {{
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 6px;
    margin-bottom: 4px;
  }}
  .num-badge {{
    display: inline-block;
    min-width: 20px;
    text-align: center;
    padding: 0 6px;
    border-radius: 3px;
    background: #1F3864;
    color: #FFFFFF;
    font-size: 8.5pt;
    font-weight: 700;
  }}
  .card-meta {{
    font-size: 8.3pt;
    color: #4B5563;
    margin-left: auto;
  }}
  .card-title {{
    margin: 3px 0 2px;
    font-size: 11pt;
    color: #111827;
    line-height: 1.4;
  }}
  .card-en {{
    font-family: Georgia, "Times New Roman", serif;
    font-size: 8.8pt;
    color: #4B5563;
    margin-bottom: 6px;
  }}
  .kv-table {{
    width: 100%;
    border-collapse: collapse;
    margin: 5px 0 7px;
    background: #F8FAFC;
    border: 1px solid #E2E8F0;
    font-size: 8.2pt;
  }}
  .kv-table th {{
    width: 54px;
    text-align: left;
    padding: 3px 7px;
    color: #64748B;
    font-weight: 600;
    vertical-align: top;
    border-right: 1px solid #E2E8F0;
    white-space: nowrap;
  }}
  .kv-table td {{
    padding: 3px 7px;
    color: #1F2937;
    word-break: break-word;
  }}
  .sec-sub {{
    margin: 6px 0 3px;
    font-size: 8.5pt;
    font-weight: 700;
    color: #1F4E79;
    letter-spacing: 0.6px;
  }}
  .zh-para {{
    margin: 0 0 3px;
    text-align: justify;
    font-size: 9.2pt;
  }}
  .zh-tag {{ color: #1F3864; }}
  .inno-list {{
    margin: 2px 0 4px;
    padding-left: 18px;
    font-size: 9pt;
  }}
  .inno-list li {{ margin-bottom: 2px; }}
  .boundary {{
    margin-top: 5px;
    padding: 4px 8px;
    background: #FFFBEB;
    border-left: 3px solid #D97706;
    font-size: 8.5pt;
    color: #78350F;
  }}
  .en-abs {{
    margin: 2px 0 0;
    font-family: Georgia, "Times New Roman", serif;
    font-size: 8.2pt;
    color: #374151;
    text-align: justify;
  }}
  .notes-box {{
    margin-top: 14px;
    padding: 10px 12px;
    background: #F4F7FA;
    border-radius: 6px;
    border-left: 3.5px solid #1F4E79;
    break-inside: avoid;
  }}
  .notes-box h2 {{ margin-top: 0; border-bottom: none; padding-bottom: 0; }}
  .notes-box ul {{ margin: 4px 0 0; padding-left: 18px; font-size: 9pt; }}
  .muted {{ color: #6B7280; }}
</style>
</head>
<body>
  <header class="header">
    <div class="header-row">
      <h1>{_esc(title)}</h1>
      <span class="date-tag">{_esc(rdate)}</span>
    </div>
    <div class="stats-bar">
      <span>本期收录：<strong>{len(papers)}</strong> 篇</span>
      <span>覆盖期刊：<strong>{journals_cnt}</strong> 种</span>
      <span>分层：<strong>A {tiers.get("A", 0)}</strong> / <strong>B {tiers.get("B", 0)}</strong> / <strong>C {tiers.get("C", 0)}</strong></span>
      <span>原文核对：<strong>{orig_cnt}</strong> 篇</span>
    </div>
  </header>

  <section>
    <h2>一、文献列表清单</h2>
    <table class="checklist">
      <thead>
        <tr>
          <th>#</th>
          <th>论文标题</th>
          <th>期刊</th>
          <th>日期</th>
          <th>层</th>
          <th>DOI</th>
        </tr>
      </thead>
      <tbody>
        {"".join(table_rows) if table_rows else '<tr><td colspan="6" class="muted">本期无匹配文献</td></tr>'}
      </tbody>
    </table>
  </section>

  <section>
    <h2>二、每篇文章摘要与创新性总结</h2>
    {"".join(cards) if cards else '<p class="muted">本期无匹配文献。</p>'}
  </section>

  {notes_html}
</body>
</html>
"""


def find_browser_binary() -> str | None:
    """Locate Edge / Chrome / Chromium executable across Windows, Linux, and macOS."""
    env_bin = os.environ.get("LIT_PDF_BROWSER", "").strip()
    if env_bin and Path(env_bin).exists():
        return env_bin

    candidates = [
        "msedge", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome",
    ]
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found

    known_paths = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    ]
    for path in known_paths:
        if Path(path).exists():
            return path
    return None


def render_html_to_pdf(html_text: str, pdf_path: Path, *, html_out: Path | None = None) -> str:
    """Render HTML string to PDF using headless Edge/Chrome (or WeasyPrint fallback)."""
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    if html_out:
        html_out.parent.mkdir(parents=True, exist_ok=True)
        html_out.write_text(html_text, encoding="utf-8")

    browser = find_browser_binary()
    if browser:
        with tempfile.TemporaryDirectory() as td:
            tmp_html = html_out if html_out else (Path(td) / "digest_print.html")
            if not html_out:
                tmp_html.write_text(html_text, encoding="utf-8")
            uri = tmp_html.resolve().as_uri()
            cmd = [
                browser,
                "--headless",
                "--disable-gpu",
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--print-to-pdf-no-header",
                "--no-pdf-header-footer",
                f"--print-to-pdf={pdf_path.resolve()}",
                uri,
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
            if pdf_path.exists() and pdf_path.stat().st_size > 500:
                return f"headless:{Path(browser).name}"
            raise RuntimeError(f"无头浏览器渲染 PDF 失败（code={proc.returncode}）：{(proc.stderr or proc.stdout)[:300]}")

    try:
        import weasyprint  # type: ignore

        weasyprint.HTML(string=html_text).write_pdf(str(pdf_path))
        return "weasyprint"
    except ImportError as exc:
        raise RuntimeError(
            "未找到 Edge/Chrome/Chromium 浏览器，也未安装 weasyprint，无法生成 PDF。"
        ) from exc


def convert_markdown_to_pdf(
    md_path: Path,
    pdf_path: Path,
    *,
    report_date: str = "",
    include_en_abstract: bool = False,
    html_out: Path | None = None,
) -> tuple[Path, str]:
    rdate = report_date or dot_date_from_name(md_path)
    md_text = md_path.read_text(encoding="utf-8")
    html_text = build_print_html(md_text, report_date=rdate, include_en_abstract=include_en_abstract)
    backend = render_html_to_pdf(html_text, pdf_path, html_out=html_out)
    return pdf_path, backend


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="把每日文献归档 Markdown 渲染成排版精美的 YYYY.MM.DD.pdf 报告")
    ap.add_argument("markdown_path", help="输入归档 Markdown 文件路径")
    ap.add_argument("pdf_path", nargs="?", default="", help="输出 PDF 路径（省略时自动按 YYYY.MM.DD.pdf 命名）")
    ap.add_argument("--out-dir", default="", help="未指定 pdf_path 时的输出目录")
    ap.add_argument("--date", default="", help="报告日期（如 2026.12.13）")
    ap.add_argument("--include-en-abstract", action="store_true", help="在 PDF 卡片中同时附上英文原摘要")
    ap.add_argument("--html-out", default="", help="可选：保存中间打印 HTML 便于调试")
    args = ap.parse_args(argv)

    md_path = Path(args.markdown_path).expanduser()
    rdate = args.date or dot_date_from_name(md_path)
    if args.pdf_path:
        pdf_path = Path(args.pdf_path).expanduser()
    else:
        base_dir = Path(args.out_dir).expanduser() if args.out_dir else md_path.parent
        pdf_path = base_dir / f"{rdate}.pdf"

    html_out = Path(args.html_out).expanduser() if args.html_out else None
    out, backend = convert_markdown_to_pdf(
        md_path, pdf_path, report_date=rdate,
        include_en_abstract=args.include_en_abstract, html_out=html_out,
    )
    print(f"{out.resolve()} ({out.stat().st_size:,} bytes, backend={backend})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

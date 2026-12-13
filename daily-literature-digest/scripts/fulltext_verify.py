#!/usr/bin/env python3
"""Full-text PDF extraction & explicit evidence-level verification helper.

Closes the loop on `原文核对` without violating the core rule:
  - `extract` pulls plain text from legally downloaded PDFs in `fulltext-inbox/`
    into `<output_dir>/fulltext-summaries/extracts/<safe_doi>.txt` for reading.
  - `mark-verified` upgrades a paper's `evidence_level` to `原文核对` in
    site `data.json` and/or a digest Markdown file ONLY when explicitly invoked
    after the PDF has actually been read and verified.

Usage:
  python fulltext_verify.py extract --config /abs/cfg.json --doi 10.1016/j.cma.2026.119624
  python fulltext_verify.py extract --pdf /abs/paper.pdf --out /abs/paper.txt
  python fulltext_verify.py mark-verified --doi 10.1016/j.cma.2026.119624 --site /abs/site/data.json --md /abs/2026-12-13.md
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import lit_paths  # noqa: E402
import merge_to_site as mts  # noqa: E402


def extract_pdf_text(pdf_path: Path, max_chars: int = 60000) -> tuple[str, str]:
    """Extract text from a PDF using whichever backend is installed.

    Returns (text, backend_name). Raises RuntimeError if no extractor is available.
    """
    if not pdf_path.exists():
        raise FileNotFoundError(f"找不到 PDF 文件：{pdf_path}")

    # 1) PyMuPDF (fitz)
    try:
        import fitz  # type: ignore
    except ImportError:
        fitz = None  # type: ignore
    if fitz is not None:
        try:
            doc = fitz.open(str(pdf_path))
            try:
                parts: list[str] = []
                total = 0
                for page in doc:
                    txt = page.get_text("text") or ""
                    parts.append(txt)
                    total += len(txt)
                    if total >= max_chars:
                        break
            finally:
                doc.close()
            return "\n".join(parts)[:max_chars], "pymupdf"
        except Exception:
            # 文件损坏 / 加密 / 其实是 HTML 落地页：交给下一个后端，不要让整个函数崩掉
            pass

    # 2) pypdf / PyPDF2
    for mod_name in ("pypdf", "PyPDF2"):
        try:
            mod = __import__(mod_name)
        except ImportError:
            continue
        try:
            reader = mod.PdfReader(str(pdf_path))
            parts = []
            total = 0
            for page in reader.pages:
                txt = page.extract_text() or ""
                parts.append(txt)
                total += len(txt)
                if total >= max_chars:
                    break
            return "\n".join(parts)[:max_chars], mod_name
        except Exception:
            continue

    # 3) pdfplumber
    try:
        import pdfplumber  # type: ignore

        parts = []
        total = 0
        with pdfplumber.open(str(pdf_path)) as pdf:
            for page in pdf.pages:
                txt = page.extract_text() or ""
                parts.append(txt)
                total += len(txt)
                if total >= max_chars:
                    break
        return "\n".join(parts)[:max_chars], "pdfplumber"
    except ImportError:
        pass

    # 4) System pdftotext (Poppler)
    if shutil.which("pdftotext"):
        r = subprocess.run(
            ["pdftotext", "-enc", "UTF-8", str(pdf_path), "-"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if r.returncode == 0:
            return (r.stdout or "")[:max_chars], "pdftotext"

    raise RuntimeError(
        "无法从该文件提取文本：可能是没有可用的解析后端（pip install pypdf 或 pymupdf，"
        "或安装 pdftotext），也可能文件本身不是有效 PDF（加密、纯扫描件，"
        "或出版商返回的 HTML 反爬页被存成了 .pdf）。"
    )


def mark_site_verified(site_path: Path, dois: list[str], *, regenerate: bool = True) -> int:
    """Upgrade matching DOIs in site data.json to `原文核对`."""
    wanted = {d.strip().lower() for d in dois if d.strip()}
    if not wanted or not site_path.exists():
        return 0
    records = json.loads(site_path.read_text(encoding="utf-8"))
    now_iso = datetime.now().strftime("%Y-%m-%d")
    changed = 0
    for r in records:
        key = str(r.get("doi") or r.get("article_id") or "").strip().lower()
        if key in wanted:
            if r.get("evidence_level") != "原文核对":
                r["evidence_level"] = "原文核对"
                r["verified_at"] = now_iso
                changed += 1
    if changed:
        mts.write_site_artifacts(
            [mts.normalize_record(r) for r in records],
            site_path,
            write_chunks=regenerate,
            write_js=regenerate,
            backup=True,
        )
    return changed


def mark_markdown_verified(md_path: Path, dois: list[str]) -> int:
    """Upgrade `证据等级` lines inside paper blocks matching the given DOIs to `原文核对`."""
    wanted = [d.strip().lower() for d in dois if d.strip()]
    if not wanted or not md_path.exists():
        return 0
    text = md_path.read_text(encoding="utf-8")
    # Split into heading-delimited blocks while preserving delimiters
    parts = re.split(r"(?m)(?=^#{3,4}\s)", text)
    changed = 0
    out_parts: list[str] = []
    for block in parts:
        low = block.lower()
        if any(d in low for d in wanted):
            new_block, count = re.subn(
                r"(-\s+\*\*证据等级\*\*\s*[：:]\s*)([^\r\n]+)",
                r"\1原文核对",
                block,
            )
            if count == 0:
                new_block, count = re.subn(
                    r"(\*\*证据等级\*\*\s*[：:]\s*)([^\r\n]+)",
                    r"\1原文核对",
                    block,
                )
            if count > 0 and new_block != block:
                changed += 1
                block = new_block
        out_parts.append(block)
    if changed:
        md_path.write_text("".join(out_parts), encoding="utf-8")
    return changed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="全文 PDF 文本提取与显式原文核对升级工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_ex = sub.add_parser("extract", help="从已下载 PDF 提取纯文本供 Agent 精读")
    p_ex.add_argument("--pdf", default="", help="直接指定单个 PDF 路径")
    p_ex.add_argument("--out", default="", help="输出 txt 路径")
    p_ex.add_argument("--config", default="", help="配置文件路径（用于定位 fulltext-inbox）")
    p_ex.add_argument("--output-dir", default="")
    p_ex.add_argument("--doi", default="", help="从 pdf_index.json 按 DOI 查找已下载 PDF")
    p_ex.add_argument("--max-chars", type=int, default=60000)

    p_mv = sub.add_parser("mark-verified", help="确认已精读全文后，将证据等级升级为「原文核对」")
    p_mv.add_argument("--doi", action="append", required=True, help="已核对原文的 DOI（可重复传多个）")
    p_mv.add_argument("--site", default="", help="站点 data.json 路径")
    p_mv.add_argument("--md", default="", help="对应归档 Markdown 路径")
    p_mv.add_argument("--no-regenerate", action="store_true", help="更新站点时不重建 index.json/data.js")

    args = ap.parse_args(argv)

    if args.cmd == "extract":
        pdf_path: Path | None = Path(args.pdf).expanduser() if args.pdf else None
        out_path: Path | None = Path(args.out).expanduser() if args.out else None
        if not pdf_path:
            cfg = lit_paths.load_config(args.config)
            out_dir = lit_paths.resolve_output_dir(cfg, args.output_dir or None)
            idx_path = out_dir / "fulltext-inbox" / "pdf_index.json"
            if not idx_path.exists():
                raise SystemExit(f"找不到索引：{idx_path}")
            idx = json.loads(idx_path.read_text(encoding="utf-8"))
            low = {str(k).strip().lower(): v for k, v in idx.items()}
            info = low.get(args.doi.strip().lower())
            if not info or info.get("status") != "downloaded":
                raise SystemExit(f"索引中未找到已下载的 PDF：{args.doi}")
            pdf_path = out_dir / info["path"]
            if not out_path:
                safe = re.sub(r"[^A-Za-z0-9._-]+", "_", args.doi.strip())[:120] + ".txt"
                out_path = out_dir / "fulltext-summaries" / "extracts" / safe
        txt, backend = extract_pdf_text(pdf_path, max_chars=args.max_chars)
        if not out_path:
            out_path = pdf_path.with_suffix(".txt")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(txt, encoding="utf-8")
        print(f"已提取 {len(txt)} 字符（后端：{backend}）-> {out_path}")
        return 0

    if args.cmd == "mark-verified":
        site_n = mark_site_verified(Path(args.site).expanduser(), args.doi, regenerate=not args.no_regenerate) if args.site else 0
        md_n = mark_markdown_verified(Path(args.md).expanduser(), args.doi) if args.md else 0
        print(f"已升级为「原文核对」：站点 {site_n} 条，Markdown {md_n} 条")
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

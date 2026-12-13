#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把文献记录导出成可直接转发给别人的 Excel 清单。

用法:
    python export_xlsx.py --config /abs/cfg.json --date 2026-12-13
    python export_xlsx.py --site /abs/site/data.json --date all
    python export_xlsx.py --data /abs/digests/data/2026-12-13T043419Z.json \\
                          --zh /abs/zh_2026-12-13.json --date 2026-12-13

  --site     站点 data.json（已含中文摘要与创新点）
  --data     单批抓取 JSON（只有英文摘要），常配合 --zh
  --zh       中文摘要 JSON：{"<doi>": {"zh": "...", "inno": [...], "keywords": [...]}}
  --date     YYYY-MM-DD 或 all；对抓取 JSON 而言只有一批，写 all 或该批日期都行
  --out      指定输出文件

列：序号 / 入库日 / 分层 / 证据等级 / 标题 / 期刊 / 发表日期 / DOI / 关键词 /
    中文摘要 / 创新点 / PDF / 本地 PDF / 原文链接

PDF 状态取自 <output_dir>/fulltext-inbox/pdf_index.json（由 pdf_oa_download.py 维护）。
需要 openpyxl：python -m pip install openpyxl
"""

import argparse
import json
from datetime import datetime
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lit_paths  # noqa: E402

FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_excel_cell(value):
    """Prevent spreadsheet formula injection for string values."""
    if isinstance(value, str) and value and value[0] in FORMULA_PREFIXES:
        return "'" + value
    return value

PDF_LABEL = {
    "downloaded": "已下载",
    "blocked_by_publisher": "需机构权限",
    "no_pdf_link": "OA 无直链",
    "not_oa": "非 OA",
    "not_found": "无 OA 记录",
    "not_pdf": "链接非 PDF",
    "download_failed": "下载失败",
    "no_doi": "无 DOI",
}

COLUMNS = [
    ("序号", 6),
    ("入库日", 11),
    ("分层", 6),
    ("证据等级", 10),
    ("标题", 52),
    ("期刊", 30),
    ("发表日期", 11),
    ("DOI", 30),
    ("关键词", 26),
    ("中文摘要", 64),
    ("创新点", 52),
    ("PDF", 13),
    ("本地 PDF", 40),
    ("原文链接", 40),
]


def load_json(path):
    if path and Path(path).exists():
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:  # noqa: BLE001
            return {}
    return {}


def merge_zh(records, zh):
    """把中文摘要 JSON 合进记录；DOI 大小写不敏感匹配。"""
    if not zh:
        return records
    low = {str(k).strip().lower(): v for k, v in zh.items()}
    for r in records:
        key = str(r.get("doi") or r.get("article_id") or "").strip().lower()
        item = low.get(key)
        if not item:
            continue
        if not r.get("abstract_zh"):
            r["abstract_zh"] = item.get("zh") or ""
        if not r.get("innovations"):
            r["innovations"] = item.get("inno") or []
        if not r.get("keywords"):
            r["keywords"] = item.get("keywords") or []
    return records


def build_rows(records, pdf_index):
    low_pdf = {str(k).strip().lower(): v for k, v in (pdf_index or {}).items()}
    rows = []
    for i, r in enumerate(records, 1):
        doi = r.get("doi") or r.get("article_id") or ""
        aid = r.get("article_id") or ""
        info = low_pdf.get(str(doi).strip().lower()) or low_pdf.get(str(aid).strip().lower()) or {}
        status = info.get("status")
        rows.append([
            i,
            (r.get("added_at") or r.get("run_date") or "")[:10],
            r.get("tier") or "",
            r.get("evidence_level") or "",
            r.get("title") or "",
            r.get("journal") or "",
            r.get("published_date") or "",
            doi,
            r.get("keywords_text") or "、".join(r.get("keywords") or []),
            r.get("abstract_zh") or "",
            "；".join(r.get("innovations") or []) if isinstance(r.get("innovations"), list) else (r.get("innovations") or ""),
            PDF_LABEL.get(status, "未检查") if status else "未检查",
            info.get("path") or "",
            r.get("url") or ("https://doi.org/" + doi if doi else ""),
        ])
    return rows


def write_xlsx(rows, out_path, title):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "清单"

    head_font = Font(bold=True, size=10)
    head_fill = PatternFill("solid", fgColor="EDF2F7")
    thin = Side(style="thin", color="D0D7DE")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    for c, (name, width) in enumerate(COLUMNS, 1):
        cell = ws.cell(row=1, column=c, value=name)
        cell.font = head_font
        cell.fill = head_fill
        cell.border = border
        cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.column_dimensions[get_column_letter(c)].width = width

    for r_idx, row in enumerate(rows, 2):
        for c_idx, value in enumerate(row, 1):
            cell = ws.cell(row=r_idx, column=c_idx, value=sanitize_excel_cell(value))
            cell.border = border
            cell.alignment = Alignment(vertical="top", wrap_text=True)

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = "A1:%s%d" % (get_column_letter(len(COLUMNS)), len(rows) + 1)
    ws.row_dimensions[1].height = 20

    wb.save(out_path)
    return out_path


def main():
    ap = argparse.ArgumentParser(description="导出可转发的 Excel 文献清单")
    ap.add_argument("--config", default="")
    ap.add_argument("--site", default="")
    ap.add_argument("--data", default="")
    ap.add_argument("--zh", default="")
    ap.add_argument("--output-dir", default="")
    ap.add_argument("--date", default="", help="YYYY-MM-DD 或 all；默认今天")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    cfg = lit_paths.load_config(args.config)
    out_dir = lit_paths.resolve_output_dir(cfg, args.output_dir or None)
    records, run_day = lit_paths.load_records(
        site=args.site or None, data=args.data or None, out_dir=out_dir)
    records = merge_zh(records, load_json(args.zh))

    date_arg = args.date or datetime.now().strftime("%Y-%m-%d")
    if date_arg == "all":
        selected = records
        label = "全库"
        default_name = "全库清单-%s.xlsx" % datetime.now().strftime("%Y%m%d")
    else:
        selected = [r for r in records if (r.get("added_at") or r.get("run_date") or "")[:10] == date_arg]
        if not selected and run_day == date_arg:
            selected = records
        label = date_arg
        default_name = "%s-清单.xlsx" % date_arg

    selected = sorted(selected, key=lambda r: (r.get("tier") or "Z", r.get("published_date") or ""))

    pdf_index = load_json(out_dir / "fulltext-inbox" / "pdf_index.json")
    rows = build_rows(selected, pdf_index)

    out_path = Path(args.out).expanduser() if args.out else out_dir / "清单" / default_name
    out_path.parent.mkdir(parents=True, exist_ok=True)
    write_xlsx(rows, out_path, label)

    tally = {}
    for row in rows:
        tally[row[11]] = tally.get(row[11], 0) + 1
    print("清单：%s" % out_path)
    print("范围：%s，共 %d 条" % (label, len(rows)))
    print("PDF：" + "  ".join("%s=%d" % kv for kv in sorted(tally.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

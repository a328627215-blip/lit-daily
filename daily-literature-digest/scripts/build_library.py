#!/usr/bin/env python3
"""一键专题建库流水线（对应需求一 + 需求二）。

串联：
  1. 给定 keyword / 检索清单 JSON -> 获取文章列表（可跳过直接读已有 JSON）
  2. 多合法 OA 源下载 PDF（记录里已有的 OA pdf_url / arXiv，兜底走 Unpaywall）
  3. 为未开放的订阅论文生成「待校园网手动下载清单」to-download-YYYY-MM-DD.md
  4. 同步写入 SQLite 全文数据库（literature.db）并刷新静态站点（literature-online/data.json + 分片 + data.js）

用法:
    python build_library.py --config /abs/cfg.json --input /abs/清单/检索-ballistic.json \
        --db /abs/literature.db --site /abs/literature-online/data.json
    python build_library.py --config /abs/cfg.json --keyword "metamaterial;band gap" --all-time \
        --db /abs/literature.db --site /abs/literature-online/data.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import keyword_search as ks  # noqa: E402
import lit_db  # noqa: E402
import lit_paths  # noqa: E402
import merge_to_site as mts  # noqa: E402
import pdf_oa_download as pod  # noqa: E402


def write_to_download_list(records: list[dict[str, Any]], pdf_index: dict[str, Any], out_dir: Path) -> Path:
    """生成待校园网/机构账号手动下载的论文清单（含规范命名提示与 DOI 直链）。"""
    low_idx = {str(k).strip().lower(): v for k, v in pdf_index.items()}
    pending: list[dict[str, Any]] = []
    for r in records:
        doi = str(r.get("doi") or r.get("article_id") or "").strip()
        info = low_idx.get(doi.lower()) or {}
        if info.get("status") == "downloaded":
            continue
        pending.append({
            "doi": doi,
            "title": r.get("title") or "",
            "journal": r.get("journal") or "",
            "date": r.get("published_date") or "",
            "status": info.get("status") or "not_checked",
            "url": r.get("url") or (f"https://doi.org/{doi}" if doi else ""),
            "suggested_file": pod.safe_name(doi) if doi else "",
        })

    today = date.today().isoformat()
    inbox = out_dir / "fulltext-inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    md_path = inbox / f"to-download-{today}.md"
    lines = [
        f"# 待机构权限/手动下载清单（{today}）",
        "",
        f"- 总计待下载：**{len(pending)}** 篇（其余合法 OA 已自动落盘至 `fulltext-inbox/`）",
        "- 下载后请把 PDF 放入 `fulltext-inbox/` 目录，再运行 `pdf_oa_download.py` 与 `annotate_pdf.py` 即可自动识别挂接。",
        "",
        "| # | 期刊 | 日期 | 状态 | 建议文件名 | 标题与链接 |",
        "|---|---|---|---|---|---|",
    ]
    for i, item in enumerate(pending, 1):
        title = item["title"].replace("|", "｜")
        link = f"[{title}]({item['url']})" if item["url"] else title
        lines.append(
            f"| {i} | {item['journal']} | {item['date']} | `{item['status']}` | `{item['suggested_file']}` | {link} |"
        )
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return md_path


def download_from_direct_oa(records: list[dict[str, Any]], out_root: Path, pdf_index: dict[str, Any]) -> int:
    """优先尝试记录自带的合法 OA PDF 直链（如 arXiv / OpenAlex best_oa_location），减少 Unpaywall 调用。"""
    downloaded = 0
    for r in records:
        doi = str(r.get("doi") or r.get("article_id") or "").strip()
        pdf_url = str(r.get("pdf_url") or "").strip()
        if not doi or not pdf_url:
            continue
        if (pdf_index.get(doi) or {}).get("status") == "downloaded":
            continue
        day = str(r.get("added_at") or date.today().isoformat())[:10]
        target_dir = out_root / day
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / pod.safe_name(doi)
        if target.exists() and pod.looks_like_pdf(target):
            pdf_index[doi] = {
                "status": "downloaded",
                "url": pdf_url,
                "path": lit_paths.store_path(target, out_root.parent),
                "bytes": target.stat().st_size,
                "source": "existing_file",
                "checked_at": pod.now(),
            }
            continue
        tmp_dir = out_root / "_tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        part = tmp_dir / (target.stem + ".part")
        ok, code, ctype, size = pod.curl(pdf_url, part)
        if ok and pod.looks_like_pdf(part):
            import hashlib, os

            os.replace(part, target)
            pdf_index[doi] = {
                "status": "downloaded",
                "url": pdf_url,
                "path": lit_paths.store_path(target, out_root.parent),
                "bytes": size,
                "sha256_16": hashlib.sha256(target.read_bytes()).hexdigest()[:16],
                "source": "direct_oa",
                "checked_at": pod.now(),
            }
            downloaded += 1
    return downloaded


def build_library(
    records: list[dict[str, Any]],
    *,
    out_dir: Path,
    db_path: Path | None = None,
    site_path: Path | None = None,
    skip_download: bool = False,
    workers: int = 4,
    mailto: str = "anonymous@example.com",
) -> dict[str, Any]:
    """Run download -> index -> SQLite -> site merge for a list of literature records."""
    out_root = out_dir / "fulltext-inbox"
    out_root.mkdir(parents=True, exist_ok=True)
    index_path = out_root / "pdf_index.json"
    pdf_index: dict[str, Any] = {}
    if index_path.exists():
        try:
            pdf_index = json.loads(index_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pdf_index = {}

    direct_dl = 0
    if not skip_download and records:
        pod.MAILTO = mailto
        pod.BASE = out_dir
        direct_dl = download_from_direct_oa(records, out_root, pdf_index)
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = [ex.submit(pod.handle, r, out_root, False, pdf_index) for r in records if not str(r.get("doi") or "").startswith("arXiv:")]
            for fut in futs:
                try:
                    doi, info = fut.result()
                    if doi:
                        pdf_index[doi] = info
                except Exception:  # noqa: BLE001
                    pass
        index_path.write_text(json.dumps(pdf_index, ensure_ascii=False, indent=1), encoding="utf-8")

    # Attach pdf_local onto records before writing DB/site
    low_idx = {str(k).strip().lower(): v for k, v in pdf_index.items()}
    today = date.today().isoformat()
    normalized: list[dict[str, Any]] = []
    for r in records:
        rec = dict(r)
        rec.setdefault("added_at", today)
        rec.setdefault("run_date", today)
        doi = str(rec.get("doi") or rec.get("article_id") or "").strip()
        info = low_idx.get(doi.lower()) or {}
        if info.get("status") == "downloaded" and info.get("path"):
            rec["pdf_local"] = info["path"]
            rec["pdf_local_bytes"] = info.get("bytes", 0)
        normalized.append(mts.normalize_record(rec))

    todo_md = write_to_download_list(normalized, pdf_index, out_dir)

    db_res = (0, 0)
    if db_path:
        conn = lit_db.connect_db(db_path)
        try:
            db_res = lit_db.upsert_records(conn, normalized)
        finally:
            conn.close()

    site_added = site_updated = 0
    if site_path:
        existing = json.loads(site_path.read_text(encoding="utf-8")) if site_path.exists() else []
        merged, site_added, site_updated = mts.merge_records(existing, normalized, overwrite=False)
        mts.write_site_artifacts(merged, site_path, backup=True)

    downloaded_cnt = sum(1 for r in normalized if r.get("pdf_local"))
    return {
        "total": len(normalized),
        "downloaded": downloaded_cnt,
        "direct_oa_new": direct_dl,
        "todo_list": str(todo_md),
        "db_inserted": db_res[0],
        "db_updated": db_res[1],
        "site_added": site_added,
        "site_updated": site_updated,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="一键专题建库：检索 -> 合法 OA 下载 -> 入 SQLite 与静态网页库")
    ap.add_argument("--config", required=True, help="daily-literature-digest.config.json 路径")
    ap.add_argument("--input", default="", help="已有检索/抓取 JSON 路径（不传则用 --keyword 现查）")
    ap.add_argument("--keyword", default="", help="直接按英文关键词检索并建库")
    ap.add_argument("--scope", default="all")
    ap.add_argument("--sources", default="crossref,openalex")
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--all-time", action="store_true")
    ap.add_argument("--from-year", type=int, default=None)
    ap.add_argument("--to-year", type=int, default=None)
    ap.add_argument("--db", default="", help="SQLite 数据库路径（默认 <output_dir>/literature.db）")
    ap.add_argument("--site", default="", help="可选：同步刷新 literature-online/data.json")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--skip-download", action="store_true", help="只建库，不下 PDF")
    args = ap.parse_args(argv)

    cfg = lit_paths.load_config(args.config)
    out_dir = lit_paths.resolve_output_dir(cfg)
    mailto = cfg.get("crossref_mailto") or "anonymous@example.com"

    input_json: Path
    if args.input:
        input_json = Path(args.input).expanduser()
    elif args.keyword:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", args.keyword).strip("_")[:32] or "query"
        input_json = out_dir / "清单" / f"建库检索-{slug}-{stamp}.json"
        ks_args = [
            args.keyword, "--config", args.config, "--scope", args.scope,
            "--sources", args.sources, "--days", str(args.days),
            "--out-json", str(input_json),
        ]
        if args.all_time:
            ks_args.append("--all-time")
        if args.from_year:
            ks_args.extend(["--from-year", str(args.from_year)])
        if args.to_year:
            ks_args.extend(["--to-year", str(args.to_year)])
        rc = ks.main(ks_args)
        if rc != 0:
            return rc
    else:
        raise SystemExit("请指定 --input <JSON> 或 --keyword <关键词>")

    payload = json.loads(input_json.read_text(encoding="utf-8"))
    records = payload if isinstance(payload, list) else (payload.get("papers") or payload.get("articles") or [])

    db_path = Path(args.db).expanduser() if args.db else (out_dir / "literature.db")
    site_path = Path(args.site).expanduser() if args.site else None

    res = build_library(
        records,
        out_dir=out_dir,
        db_path=db_path,
        site_path=site_path,
        skip_download=args.skip_download,
        workers=args.workers,
        mailto=mailto,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

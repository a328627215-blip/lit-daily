#!/usr/bin/env python3
"""Merge digest Markdown or fetch JSON (+ optional zh JSON) into literature-online site data.

Also normalizes publisher names, strips redundant/empty fields, and emits:
  - data.json          (full slimmed JSON array, backward-compatible)
  - index.json         (lightweight metadata + abstract_zh without abstract_en)
  - chunks/YYYY-MM.json (monthly abstract_en lookup maps for lazy loading)
  - data.js            (window.__LIT_DATA__ bundle so double-clicking index.html works offline)

Usage:
  python merge_to_site.py --site /abs/site/data.json --md /abs/digests/2026-12-13.md
  python merge_to_site.py --site /abs/site/data.json --data /abs/digests/data/xxx.json --zh /abs/zh.json
  python merge_to_site.py --site /abs/site/data.json --optimize-existing
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import digest_parser as dp  # noqa: E402
import lit_paths  # noqa: E402

EVIDENCE_RANK = {
    "题名筛选": 1,
    "摘要核对": 2,
    "待原文核对": 3,
    "原文核对": 4,
}
TIER_RANK = {"C": 1, "B": 2, "A": 3}


def _record_key(rec: dict[str, Any]) -> str:
    doi = str(rec.get("doi") or rec.get("article_id") or "").strip().lower()
    if doi:
        return doi
    return "title:" + re.sub(r"\s+", " ", str(rec.get("title") or "").strip().lower())


def _split_keywords(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    text = str(raw or "").strip()
    if not text:
        return []
    return [x.strip() for x in re.split(r"[;；,，、]", text) if x.strip()]


def normalize_record(rec: dict[str, Any], *, keep_keywords_text: bool = False) -> dict[str, Any]:
    """Clean a single site record: normalize publisher, deduplicate keywords, drop empty bloat."""
    out = dict(rec)
    doi = str(out.get("doi") or "").strip()
    aid = str(out.get("article_id") or doi).strip()
    out["article_id"] = aid
    if doi:
        out["doi"] = doi
    if out.get("publisher"):
        out["publisher"] = dp.normalize_publisher(str(out["publisher"]))
    keywords = _split_keywords(out.get("keywords") or out.get("keywords_text"))
    out["keywords"] = keywords
    if keep_keywords_text:
        out["keywords_text"] = " ".join(keywords)
    else:
        out.pop("keywords_text", None)

    # Drop empty optional fields that bloat JSON without carrying signal
    for opt in ("pdf_access", "pdf_url", "abstract_source"):
        if opt in out and not out[opt]:
            out.pop(opt, None)

    if not out.get("url") and doi:
        out["url"] = f"https://doi.org/{doi}"
    out["tier"] = (str(out.get("tier") or "C").strip().upper()[:1]) or "C"
    if not out.get("evidence_level"):
        out["evidence_level"] = "摘要核对" if out.get("abstract_en") or out.get("abstract_zh") else "题名筛选"
    if not isinstance(out.get("innovations"), list):
        raw_inno = out.get("innovations")
        out["innovations"] = [str(raw_inno).strip()] if raw_inno and str(raw_inno).strip() else []
    return out


def merge_records(existing: list[dict[str, Any]], incoming: list[dict[str, Any]], *, overwrite: bool = False) -> tuple[list[dict[str, Any]], int, int]:
    """Idempotently merge incoming records into existing list.

    Returns (merged_list, added_count, updated_count).
    """
    by_key: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for raw in existing:
        rec = normalize_record(raw)
        k = _record_key(rec)
        if not k:
            continue
        if k not in by_key:
            order.append(k)
            by_key[k] = rec
        else:
            by_key[k] = _merge_pair(by_key[k], rec, overwrite=False)

    added = 0
    updated = 0
    for raw in incoming:
        rec = normalize_record(raw)
        k = _record_key(rec)
        if not k:
            continue
        if k not in by_key:
            order.append(k)
            by_key[k] = rec
            added += 1
        else:
            merged = _merge_pair(by_key[k], rec, overwrite=overwrite)
            if merged != by_key[k]:
                by_key[k] = merged
                updated += 1

    return [by_key[k] for k in order], added, updated


def _merge_pair(old: dict[str, Any], new: dict[str, Any], *, overwrite: bool) -> dict[str, Any]:
    out = dict(old)
    # Preserve richer evidence level unless explicitly overwriting
    old_ev = old.get("evidence_level") or "题名筛选"
    new_ev = new.get("evidence_level") or "题名筛选"
    if overwrite or EVIDENCE_RANK.get(new_ev, 0) > EVIDENCE_RANK.get(old_ev, 0):
        out["evidence_level"] = new_ev

    old_tier = old.get("tier") or "C"
    new_tier = new.get("tier") or "C"
    if overwrite or TIER_RANK.get(new_tier, 0) > TIER_RANK.get(old_tier, 0):
        out["tier"] = new_tier

    for field in (
        "title", "authors", "affiliations", "journal", "publisher", "doi", "url",
        "pdf_url", "abstract_en", "abstract_zh", "boundary", "published_date",
        "pdf_local", "pdf_local_bytes",
    ):
        if new.get(field) and (overwrite or not out.get(field)):
            out[field] = new[field]

    for list_field in ("innovations", "keywords", "hit_terms"):
        if new.get(list_field) and (overwrite or not out.get(list_field)):
            out[list_field] = new[list_field]

    return normalize_record(out)


def records_from_markdown(md_path: Path, run_day: str = "") -> list[dict[str, Any]]:
    """Parse a digest Markdown archive into site-ready article dicts."""
    text = md_path.read_text(encoding="utf-8")
    parsed = dp.parse_digest(text)
    if not run_day:
        m = re.search(r"(\d{4}-\d{2}-\d{2})", md_path.name)
        run_day = m.group(1) if m else date.today().isoformat()

    records: list[dict[str, Any]] = []
    for paper in parsed["papers"]:
        kv_map = {k: dp.strip_markdown(v) for k, v in paper.get("kv") or []}
        meta_head, journal_from_meta, doi_rows = dp.split_meta(paper.get("meta", ""))
        doi = ""
        for _k, v in doi_rows:
            doi = dp.extract_doi(v)
            if doi:
                break
        if not doi:
            doi = dp.extract_doi(paper.get("meta", "")) or dp.extract_doi(kv_map.get("DOI", ""))

        pub_date = ""
        dm = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", meta_head)
        if dm:
            pub_date = dm.group(1)

        journal = dp.strip_markdown(journal_from_meta)
        if not journal:
            sec = re.sub(r"[（(]\d+\s*篇[)）]$", "", paper.get("section", "")).strip()
            journal = sec

        title = dp.strip_markdown(paper.get("en_title") or paper.get("zh_title") or "")
        if not title and not doi:
            continue

        hit_terms = _split_keywords(kv_map.get("关键词命中", ""))
        abs_en = " ".join(dp.strip_markdown(x) for x in (paper.get("abstract_en") or []) if x.strip())
        abs_zh = dp.strip_markdown(paper.get("abstract_zh") or "")
        affs = kv_map.get("全部单位") or kv_map.get("第一作者单位") or ""
        tier = (paper.get("tier") or ("A" if abs_en else "C")).upper()[:1]
        evidence = paper.get("evidence") or ("摘要核对" if (abs_en or abs_zh) else "题名筛选")

        rec: dict[str, Any] = {
            "article_id": doi or f"md:{run_day}:{len(records)+1}",
            "run_date": run_day,
            "added_at": run_day,
            "title": title,
            "authors": kv_map.get("作者", ""),
            "affiliations": affs,
            "journal": journal,
            "publisher": "",
            "doi": doi,
            "url": f"https://doi.org/{doi}" if doi else "",
            "abstract_en": abs_en,
            "abstract_zh": abs_zh,
            "innovations": [dp.strip_markdown(x) for x in (paper.get("innovations") or []) if x.strip()],
            "boundary": dp.strip_markdown(paper.get("boundary") or ""),
            "tier": tier,
            "evidence_level": evidence,
            "keywords": hit_terms,
            "published_date": pub_date,
            "hit_terms": hit_terms,
        }
        records.append(normalize_record(rec))
    return records


def records_from_fetch(fetch_path: Path, zh_path: Path | None = None) -> list[dict[str, Any]]:
    """Convert fetch JSON (+ optional zh.json) into site-ready article dicts."""
    payload = json.loads(fetch_path.read_text(encoding="utf-8"))
    papers = payload.get("papers") or payload.get("articles") or []
    stamp = str(payload.get("run_stamp") or payload.get("created_utc") or "")
    run_day = stamp[:10] if len(stamp) >= 10 else date.today().isoformat()

    zh_map: dict[str, dict[str, Any]] = {}
    if zh_path and zh_path.exists():
        raw_zh = json.loads(zh_path.read_text(encoding="utf-8"))
        zh_map = {str(k).strip().lower(): v for k, v in raw_zh.items() if isinstance(v, dict)}

    records: list[dict[str, Any]] = []
    for p in papers:
        doi = str(p.get("doi") or p.get("article_id") or "").strip()
        zh_item = zh_map.get(doi.lower(), {}) if doi else {}
        affs = p.get("affiliations")
        if isinstance(affs, list):
            affs = "; ".join(str(x).strip() for x in affs if str(x).strip())
        abs_en = str(p.get("abstract_en") or p.get("abstract") or "").strip()
        abs_zh = str(p.get("abstract_zh") or zh_item.get("zh") or "").strip()
        inno = p.get("innovations") or zh_item.get("inno") or []
        kws = p.get("keywords") or zh_item.get("keywords") or p.get("keyword_hits") or []
        rec = {
            "article_id": doi or str(p.get("state_key") or p.get("title") or ""),
            "run_date": run_day,
            "added_at": str(p.get("added_at") or run_day)[:10],
            "title": str(p.get("title") or "").strip(),
            "authors": str(p.get("authors") or "").strip(),
            "affiliations": str(affs or "").strip(),
            "journal": str(p.get("journal") or "").strip(),
            "publisher": dp.normalize_publisher(str(p.get("publisher") or "")),
            "doi": doi,
            "url": str(p.get("cite_link") or p.get("url") or (f"https://doi.org/{doi}" if doi else "")),
            "pdf_url": str(p.get("pdf_url") or "") if p.get("pdf_access") in ("open", "preprint") else "",
            "abstract_en": abs_en,
            "abstract_zh": abs_zh,
            "innovations": inno if isinstance(inno, list) else [str(inno)],
            "boundary": str(p.get("boundary") or zh_item.get("boundary") or "").strip(),
            "tier": str(p.get("tier") or "C").upper()[:1],
            "evidence_level": str(p.get("evidence_level") or ("摘要核对" if abs_en else "题名筛选")),
            "keywords": _split_keywords(kws),
            "published_date": str(p.get("published_date") or "").strip(),
            "hit_terms": _split_keywords(p.get("keyword_hits") or p.get("hit_terms") or []),
        }
        records.append(normalize_record(rec))
    return records


def write_site_artifacts(
    records: list[dict[str, Any]],
    site_path: Path,
    *,
    write_chunks: bool = True,
    write_js: bool = True,
    backup: bool = True,
) -> dict[str, Any]:
    """Write data.json plus optional index.json, chunks/YYYY-MM.json, and offline data.js."""
    site_dir = site_path.parent
    site_dir.mkdir(parents=True, exist_ok=True)
    if backup and site_path.exists():
        bkp = site_path.with_name(f"data.before_merge_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json")
        bkp.write_bytes(site_path.read_bytes())

    data_text = json.dumps(records, ensure_ascii=False, separators=(",", ":"))
    site_path.write_text(data_text, encoding="utf-8")
    summary: dict[str, Any] = {
        "total": len(records),
        "data_json_bytes": len(data_text.encode("utf-8")),
    }

    if write_chunks:
        chunks_dir = site_dir / "chunks"
        chunks_dir.mkdir(parents=True, exist_ok=True)
        chunks: dict[str, dict[str, str]] = defaultdict(dict)
        index_rows: list[dict[str, Any]] = []
        for r in records:
            month = str(r.get("added_at") or r.get("run_date") or "unknown")[:7]
            if not re.fullmatch(r"\d{4}-\d{2}", month):
                month = "unknown"
            aid = r.get("article_id") or r.get("doi") or ""
            abs_en = r.get("abstract_en") or ""
            row = {k: v for k, v in r.items() if k != "abstract_en"}
            if abs_en and aid:
                chunks[month][aid] = abs_en
                row["_chunk"] = month
            index_rows.append(row)

        index_text = json.dumps(index_rows, ensure_ascii=False, separators=(",", ":"))
        (site_dir / "index.json").write_text(index_text, encoding="utf-8")
        chunk_bytes = 0
        for month, mapping in sorted(chunks.items()):
            ctext = json.dumps(mapping, ensure_ascii=False, separators=(",", ":"))
            (chunks_dir / f"{month}.json").write_text(ctext, encoding="utf-8")
            chunk_bytes += len(ctext.encode("utf-8"))
        summary["index_json_bytes"] = len(index_text.encode("utf-8"))
        summary["chunks_count"] = len(chunks)
        summary["chunks_total_bytes"] = chunk_bytes

    if write_js:
        # Escape </script> so inline script tags never break HTML parsing
        safe_json = data_text.replace("</", "<\\/")
        js_text = f"window.__LIT_DATA__={safe_json};\n"
        (site_dir / "data.js").write_text(js_text, encoding="utf-8")
        summary["data_js_bytes"] = len(js_text.encode("utf-8"))

    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="将归档 Markdown 或抓取 JSON 合并进站点 data.json，并生成索引分片与离线 data.js")
    ap.add_argument("--site", required=True, help="站点 data.json 路径")
    ap.add_argument("--md", default="", help="每日归档 Markdown 文件")
    ap.add_argument("--data", default="", help="抓取 JSON 文件")
    ap.add_argument("--zh", default="", help="配合 --data 使用的中文摘要 JSON")
    ap.add_argument("--date", default="", help="覆盖入库日期 YYYY-MM-DD")
    ap.add_argument("--optimize-existing", action="store_true", help="只对现有 data.json 做规范化瘦身、分片与 data.js 生成")
    ap.add_argument("--overwrite", action="store_true", help="同 DOI 存在时用新数据覆盖旧字段")
    ap.add_argument("--no-chunks", action="store_true", help="不生成 index.json 和 chunks/")
    ap.add_argument("--no-js", action="store_true", help="不生成 data.js")
    ap.add_argument("--no-backup", action="store_true", help="写盘前不留 data.before_merge_*.json 备份")
    args = ap.parse_args(argv)

    site_path = Path(args.site).expanduser()
    existing: list[dict[str, Any]] = []
    if site_path.exists():
        existing = json.loads(site_path.read_text(encoding="utf-8"))

    incoming: list[dict[str, Any]] = []
    if args.md:
        incoming = records_from_markdown(Path(args.md).expanduser(), run_day=args.date)
    elif args.data:
        zh_p = Path(args.zh).expanduser() if args.zh else None
        incoming = records_from_fetch(Path(args.data).expanduser(), zh_path=zh_p)
    elif not args.optimize_existing:
        raise SystemExit("请指定 --md、--data 或 --optimize-existing")

    merged, added, updated = merge_records(existing, incoming, overwrite=args.overwrite)
    summary = write_site_artifacts(
        merged,
        site_path,
        write_chunks=not args.no_chunks,
        write_js=not args.no_js,
        backup=not args.no_backup,
    )
    print(f"站点合并完成：共 {summary['total']} 条（新增 {added}，更新 {updated}）")
    print(f"  data.json : {summary['data_json_bytes'] / 1024:.1f} KB")
    if "index_json_bytes" in summary:
        print(f"  index.json: {summary['index_json_bytes'] / 1024:.1f} KB（分片 {summary['chunks_count']} 个，共 {summary['chunks_total_bytes'] / 1024:.1f} KB）")
    if "data_js_bytes" in summary:
        print(f"  data.js   : {summary['data_js_bytes'] / 1024:.1f} KB（支持双击 index.html 离线打开）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

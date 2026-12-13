#!/usr/bin/env python3
"""给定英文关键词，跨给定期刊与多数据库（Crossref + OpenAlex + 可选 arXiv）全量分页检索并导出清单。

对应需求一：「给定 keyword，得到给定期刊、数据库的所有文章列表」。

用法:
    python keyword_search.py "ballistic" --config /abs/cfg.json --scope P0 --days 60
    python keyword_search.py "metamaterial;band gap" --config /abs/cfg.json --all-time --sources crossref,openalex
    python keyword_search.py "3D printed concrete" --config /abs/cfg.json \
        --scope issn:0958-9465,0008-8846 --from-year 2020 --to-year 2026
    python keyword_search.py "spallation" --config /abs/cfg.json --days 180 \
        --site /abs/site/data.json --push

参数:
  --scope          all（配置里的全部期刊）/ P0 / P1 / P2 / issn:列表
  --sources        数据源组合，默认 crossref,openalex（可选加 arxiv）
  --days           回溯天数（默认 90；传 0 或 --all-time 表示不限时间全历史检索）
  --from-year      起始年份（如 2020），优先于 --days
  --to-year        结束年份（如 2026）
  --mode           all（每个词都命中，AND）/ any（任一命中，OR）
  --rows           单页条数，默认 100（Crossref 最大 200，OpenAlex 最大 200）
  --max-per-journal 每刊每源最大抓取条数（0 表示全量翻页不截断，默认 500 防止误扫超大刊）
  --site           站点 data.json；给了才能判断「已在库」，--push 也必须有它
  --push           把命中的新条目并进站点（只有元数据，证据等级=题名筛选）
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import digest_parser as dp  # noqa: E402
import export_xlsx  # noqa: E402
import lit_paths  # noqa: E402

MAILTO = "anonymous@example.com"
# OpenAlex 2026 起对匿名调用几乎一律 429，必须带 key；配置优先，其次环境变量（CI 从 Secret 注入）。
OPENALEX_API_KEY = os.environ.get("OPENALEX_API_KEY", "").strip()


def curl_text(url: str, timeout: int = 35, accept: str = "application/json") -> str:
    cmd = [
        "curl", "-sS", "-L", "--max-time", str(timeout),
        "-A", f"lit-keyword-search/2.0 (mailto:{MAILTO})",
        "-H", f"Accept: {accept}",
        url,
    ]
    for attempt in range(2):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.8 + attempt)
    return ""


def curl_json(url: str, timeout: int = 35) -> dict[str, Any] | None:
    raw = curl_text(url, timeout=timeout, accept="application/json")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def strip_tags(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def inverted_abstract(index: Any) -> str:
    if not isinstance(index, dict) or not index:
        return ""
    max_pos = -1
    for positions in index.values():
        if isinstance(positions, list) and positions:
            m = max(positions)
            if m > max_pos:
                max_pos = m
    if max_pos < 0 or max_pos > 10000:
        return ""
    words = [""] * (max_pos + 1)
    for token, positions in index.items():
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int) and 0 <= pos <= max_pos:
                words[pos] = str(token)
    return " ".join(w for w in words if w).strip()


def match_terms(blob: str, terms: list[str], mode: str) -> list[str]:
    """Word-boundary-aware keyword matcher (also allows simple English plurals)."""
    low = blob.lower()
    hits: list[str] = []
    for t in terms:
        tl = t.strip().lower()
        if not tl:
            continue
        escaped = re.escape(tl)
        pattern = rf"(?<![a-z0-9]){escaped}(?:s|es)?(?![a-z0-9])"
        if re.search(pattern, low):
            hits.append(t)
    if mode == "all":
        return hits if len(hits) == len(terms) else []
    return hits


def resolve_scope(scope: str, journals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    s = (scope or "all").strip()
    if s.upper() in {"P0", "P1", "P2"}:
        picked = [j for j in journals if (j.get("priority") or "").upper() == s.upper()]
        if not picked:
            raise SystemExit(f"配置文件里没有 priority={s} 的期刊")
        return picked
    if s.lower().startswith("issn:"):
        wanted = {x.strip() for x in s[5:].split(",") if x.strip()}
        matched = [j for j in journals if j.get("issn") in wanted]
        if matched:
            return matched
        # Allow ad-hoc ISSNs not yet listed in config
        return [{"name": f"ISSN {issn}", "issn": issn, "priority": ""} for issn in sorted(wanted)]
    return journals


def date_bounds(days: int, all_time: bool, from_year: int | None, to_year: int | None) -> tuple[str, str]:
    if from_year:
        frm = f"{from_year:04d}-01-01"
        until = f"{to_year:04d}-12-31" if to_year else ""
        return frm, until
    if all_time or days <= 0:
        until = f"{to_year:04d}-12-31" if to_year else ""
        return "", until
    frm = (date.today() - timedelta(days=days)).isoformat()
    return frm, ""


def search_crossref_journal(
    journal: dict[str, Any],
    terms: list[str],
    from_date: str,
    until_date: str,
    rows: int,
    mode: str,
    max_items: int,
) -> list[dict[str, Any]]:
    """Query Crossref for a single journal with cursor pagination."""
    filters = [f"issn:{journal['issn']}", "type:journal-article"]
    if from_date:
        filters.append(f"from-created-date:{from_date}")
    if until_date:
        filters.append(f"until-created-date:{until_date}")
    filt = ",".join(filters)
    page_size = max(10, min(int(rows or 100), 200))

    out: list[dict[str, Any]] = []
    cursor = "*"
    fetched = 0
    while True:
        params = {
            "query.bibliographic": " ".join(terms),
            "filter": filt,
            "rows": str(page_size),
            "cursor": cursor,
            "select": "DOI,title,container-title,published,abstract,author,ISSN,URL,publisher",
            "mailto": MAILTO,
        }
        url = "https://api.crossref.org/works?" + urllib.parse.urlencode(params)
        payload = curl_json(url)
        msg = (payload or {}).get("message") or {}
        items = msg.get("items") or []
        if not items:
            break
        fetched += len(items)
        for it in items:
            title = strip_tags("".join(it.get("title") or []))
            abstract = strip_tags(it.get("abstract") or "")
            hit = match_terms(f"{title} {abstract}", terms, mode)
            if not hit:
                continue
            parts = (it.get("published") or {}).get("date-parts") or [[None]]
            pub = "-".join(f"{p:02d}" for p in parts[0] if p) if parts and parts[0] else ""
            authors = []
            for a in it.get("author") or []:
                nm = " ".join(x for x in [a.get("given"), a.get("family")] if x)
                if nm:
                    authors.append(nm)
            doi = (it.get("DOI") or "").strip()
            out.append({
                "doi": doi,
                "title": title,
                "journal": strip_tags("".join(it.get("container-title") or [])) or journal["name"],
                "publisher": dp.normalize_publisher(it.get("publisher") or ""),
                "journal_priority": journal.get("priority", ""),
                "published_date": pub,
                "authors": "; ".join(authors),
                "affiliations": "",
                "abstract_en": abstract,
                "url": f"https://doi.org/{doi}" if doi else (it.get("URL") or ""),
                "pdf_url": "",
                "hit_terms": hit,
                "sources": ["Crossref"],
            })
        next_cursor = msg.get("next-cursor")
        if not next_cursor or next_cursor == cursor or len(items) < page_size:
            break
        if max_items > 0 and fetched >= max_items:
            break
        cursor = next_cursor
        time.sleep(0.25)
    return out


def search_openalex_journal(
    journal: dict[str, Any],
    terms: list[str],
    from_date: str,
    until_date: str,
    rows: int,
    mode: str,
    max_items: int,
) -> list[dict[str, Any]]:
    """Query OpenAlex for a single journal with page pagination (avoids cursor 401)."""
    filters = [f"primary_location.source.issn:{journal['issn']}", "type:article"]
    if from_date:
        filters.append(f"from_publication_date:{from_date}")
    if until_date:
        filters.append(f"to_publication_date:{until_date}")
    per_page = max(10, min(int(rows or 100), 200))

    out: list[dict[str, Any]] = []
    page = 1
    fetched = 0
    while True:
        params = {
            "search": " ".join(terms),
            "filter": ",".join(filters),
            "per-page": str(per_page),
            "page": str(page),
            "mailto": MAILTO,
        }
        if OPENALEX_API_KEY:
            params["api_key"] = OPENALEX_API_KEY
        url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
        payload = curl_json(url)
        if payload is None and OPENALEX_API_KEY:
            # 429 多是瞬时窗口打满，退一步再试一次，别把整刊判死
            time.sleep(4)
            payload = curl_json(url)
        items = (payload or {}).get("results") or []
        if not items:
            break
        fetched += len(items)
        for w in items:
            title = strip_tags(w.get("display_name") or w.get("title") or "")
            abstract = inverted_abstract(w.get("abstract_inverted_index"))
            hit = match_terms(f"{title} {abstract}", terms, mode)
            if not hit:
                continue
            doi_raw = str(w.get("doi") or "")
            doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi_raw, flags=re.I).strip()
            authors = []
            affs = []
            for au in w.get("authorships") or []:
                nm = ((au.get("author") or {}).get("display_name") or "").strip()
                if nm:
                    authors.append(nm)
                for inst in au.get("institutions") or []:
                    inm = (inst.get("display_name") or "").strip()
                    if inm and inm not in affs:
                        affs.append(inm)
            loc = w.get("primary_location") or {}
            src = loc.get("source") or {}
            oa = w.get("open_access") or {}
            best_oa = w.get("best_oa_location") or {}
            pdf_url = (best_oa.get("pdf_url") or loc.get("pdf_url") or oa.get("oa_url") or "").strip()
            out.append({
                "doi": doi,
                "title": title,
                "journal": (src.get("display_name") or journal["name"]).strip(),
                "publisher": dp.normalize_publisher(src.get("host_organization_name") or ""),
                "journal_priority": journal.get("priority", ""),
                "published_date": str(w.get("publication_date") or ""),
                "authors": "; ".join(authors),
                "affiliations": "; ".join(affs),
                "abstract_en": abstract,
                "url": f"https://doi.org/{doi}" if doi else (loc.get("landing_page_url") or w.get("id") or ""),
                "pdf_url": pdf_url if oa.get("is_oa") else "",
                "hit_terms": hit,
                "sources": ["OpenAlex"],
            })
        if len(items) < per_page or (max_items > 0 and fetched >= max_items):
            break
        page += 1
        time.sleep(0.25)
    return out


def search_arxiv(terms: list[str], from_date: str, rows: int, mode: str) -> list[dict[str, Any]]:
    """Query arXiv Atom API for English keywords."""
    joiner = " AND " if mode == "all" else " OR "
    q = joiner.join(f'all:"{t}"' for t in terms)
    params = {
        "search_query": q,
        "start": "0",
        "max_results": str(max(10, min(int(rows or 50), 200))),
        "sortBy": "submittedDate",
        "sortOrder": "descending",
    }
    url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(params)
    raw = curl_text(url, accept="application/atom+xml")
    if not raw:
        return []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out: list[dict[str, Any]] = []
    for entry in root.findall("a:entry", ns):
        title = strip_tags(entry.findtext("a:title", default="", namespaces=ns))
        abstract = strip_tags(entry.findtext("a:summary", default="", namespaces=ns))
        pub = (entry.findtext("a:published", default="", namespaces=ns) or "")[:10]
        if from_date and pub and pub < from_date:
            continue
        hit = match_terms(f"{title} {abstract}", terms, mode)
        if not hit:
            continue
        aid_url = (entry.findtext("a:id", default="", namespaces=ns) or "").strip()
        m = re.search(r"(\d{4}\.\d{4,5}(?:v\d+)?)", aid_url)
        arxiv_id = f"arXiv:{m.group(1)}" if m else aid_url
        pdf_url = f"https://arxiv.org/pdf/{m.group(1)}.pdf" if m else ""
        authors = [strip_tags(a.findtext("a:name", default="", namespaces=ns)) for a in entry.findall("a:author", ns)]
        out.append({
            "doi": arxiv_id,
            "title": title,
            "journal": "arXiv (Preprint)",
            "publisher": "arXiv",
            "journal_priority": "",
            "published_date": pub,
            "authors": "; ".join(a for a in authors if a),
            "affiliations": "",
            "abstract_en": abstract,
            "url": aid_url,
            "pdf_url": pdf_url,
            "hit_terms": hit,
            "sources": ["arXiv"],
        })
    return out


def merge_search_results(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate multi-source search hits by lowercase DOI (or normalized title), keeping richest metadata."""
    merged: dict[str, dict[str, Any]] = {}
    for r in records:
        doi = (r.get("doi") or "").strip().lower()
        key = doi or ("title:" + re.sub(r"\s+", " ", (r.get("title") or "").strip().lower()))
        if not key:
            continue
        if key not in merged:
            merged[key] = dict(r)
            merged[key]["sources"] = list(dict.fromkeys(r.get("sources") or []))
            continue
        cur = merged[key]
        cur["sources"] = list(dict.fromkeys((cur.get("sources") or []) + (r.get("sources") or [])))
        cur["hit_terms"] = list(dict.fromkeys((cur.get("hit_terms") or []) + (r.get("hit_terms") or [])))
        for field in ("abstract_en", "affiliations", "publisher", "pdf_url", "authors", "published_date"):
            if r.get(field) and (not cur.get(field) or len(str(r[field])) > len(str(cur[field]))):
                cur[field] = r[field]
    return sorted(merged.values(), key=lambda x: x.get("published_date") or "", reverse=True)


def load_site_dois(site: str) -> set[str]:
    if not site:
        return set()
    try:
        data = json.loads(Path(site).expanduser().read_text(encoding="utf-8"))
        return {(str(r.get("doi") or r.get("article_id") or "")).lower() for r in data}
    except Exception:  # noqa: BLE001
        return set()


def write_xlsx(rows: list[dict[str, Any]], out_path: Path) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    cols = [
        ("序号", 6), ("标题", 56), ("期刊", 28), ("出版商", 16), ("优先级", 8),
        ("发表日期", 11), ("DOI", 28), ("作者", 28), ("来源库", 16),
        ("命中词", 20), ("摘要（前 300 字）", 66), ("OA 链接", 36), ("已在库", 8), ("原文链接", 36),
    ]
    wb = Workbook()
    ws = wb.active
    ws.title = "检索结果"

    thin = Side(style="thin", color="D0D7DE")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    head_fill = PatternFill("solid", fgColor="EDF2F7")

    for c, (name, width) in enumerate(cols, 1):
        cell = ws.cell(row=1, column=c, value=name)
        cell.font = Font(bold=True, size=10)
        cell.fill = head_fill
        cell.border = border
        cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.column_dimensions[get_column_letter(c)].width = width

    for i, r in enumerate(rows, 2):
        vals = [
            i - 1,
            r.get("title") or "",
            r.get("journal") or "",
            r.get("publisher") or "",
            r.get("journal_priority") or "",
            r.get("published_date") or "",
            r.get("doi") or "",
            r.get("authors") or "",
            "+".join(r.get("sources") or []),
            "、".join(r.get("hit_terms") or []),
            (r.get("abstract_en") or "")[:300],
            r.get("pdf_url") or "",
            "是" if r.get("in_site") else "",
            r.get("url") or "",
        ]
        for c, v in enumerate(vals, 1):
            cell = ws.cell(row=i, column=c, value=export_xlsx.sanitize_excel_cell(v))
            cell.border = border
            cell.alignment = Alignment(vertical="top", wrap_text=True)

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{len(rows) + 1}"
    wb.save(out_path)


def push_to_site(records: list[dict[str, Any]], site_path: str | Path) -> int:
    """把新命中条目并入站点（走 merge_to_site 保持分片与 data.js 同步）。"""
    import merge_to_site as mts

    site_p = Path(site_path).expanduser()
    existing = json.loads(site_p.read_text(encoding="utf-8")) if site_p.exists() else []
    today = date.today().isoformat()
    incoming = [
        {
            "article_id": r["doi"],
            "run_date": today,
            "added_at": today,
            "title": r["title"],
            "authors": r.get("authors") or "",
            "affiliations": r.get("affiliations") or "",
            "journal": r.get("journal") or "",
            "publisher": r.get("publisher") or "",
            "doi": r["doi"],
            "url": r.get("url") or "",
            "pdf_url": r.get("pdf_url") or "",
            "abstract_en": r.get("abstract_en") or "",
            "abstract_zh": "",
            "innovations": [],
            "tier": "C",
            "evidence_level": "摘要核对" if r.get("abstract_en") else "题名筛选",
            "keywords": [],
            "published_date": r.get("published_date") or "",
            "hit_terms": r.get("hit_terms") or [],
        }
        for r in records if r.get("doi")
    ]
    merged, added, updated = mts.merge_records(existing, incoming, overwrite=False)
    if added or updated:
        mts.write_site_artifacts(merged, site_p, backup=True)
        print(f"已并入站点：新增 {added} 条，更新 {updated} 条，现共 {len(merged)} 条")
    else:
        print("无需并入：命中的都已在库")
    return added


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="给定关键词跨期刊与多数据库全量检索并出清单")
    ap.add_argument("keyword", help="英文关键词（多个词可用分号或逗号分隔）")
    ap.add_argument("--config", required=True, help="配置文件，提供 journal_filters 与 crossref_mailto")
    ap.add_argument("--scope", default="all", help="all / P0 / P1 / P2 / issn:a,b")
    ap.add_argument("--sources", default="crossref,openalex", help="数据库源：crossref,openalex,arxiv")
    ap.add_argument("--days", type=int, default=90, help="回溯天数（0 表示不限时间）")
    ap.add_argument("--all-time", action="store_true", help="不限时间全历史检索")
    ap.add_argument("--from-year", type=int, default=None, help="起始年份（如 2020）")
    ap.add_argument("--to-year", type=int, default=None, help="结束年份（如 2026）")
    ap.add_argument("--rows", type=int, default=100, help="每页条数（最大 200）")
    ap.add_argument("--max-per-journal", type=int, default=500, help="每刊每源最多扫描条数（0=不限全翻页）")
    ap.add_argument("--mode", choices=["all", "any"], default="all")
    ap.add_argument("--output-dir", default="")
    ap.add_argument("--out-json", default="", help="显式指定输出 JSON 路径")
    ap.add_argument("--site", default="")
    ap.add_argument("--push", action="store_true")
    args = ap.parse_args(argv)

    global MAILTO, OPENALEX_API_KEY
    cfg = lit_paths.load_config(args.config)
    MAILTO = cfg.get("crossref_mailto") or "anonymous@example.com"
    OPENALEX_API_KEY = str(cfg.get("openalex_api_key") or "").strip() or OPENALEX_API_KEY
    out_dir = lit_paths.resolve_output_dir(cfg, args.output_dir or None)

    terms = [t.strip() for t in re.split(r"[;；,，]", args.keyword) if t.strip()]
    if not terms:
        print("关键词为空")
        return 2
    if any(re.search(r"[\u4e00-\u9fa5]", t) for t in terms):
        print("提示：Crossref/OpenAlex/arXiv 只按英文索引，中文关键词基本检索不到，请改用英文词。")

    sources = [s.strip().lower() for s in args.sources.split(",") if s.strip()]
    journals = resolve_scope(args.scope, cfg.get("journal_filters") or [])
    if not journals and ("crossref" in sources or "openalex" in sources):
        print("配置里 journal_filters 为空，且未通过 --scope issn:... 指定期刊")
        return 2

    frm, until = date_bounds(args.days, args.all_time, args.from_year, args.to_year)
    span_desc = f"{frm or '不限'} ~ {until or '至今'}"
    print(f"关键词：{' / '.join(terms)}（{args.mode} 模式）")
    print(f"数据源：{', '.join(sources)} ｜ 范围：{args.scope}（{len(journals)} 本刊）｜ 时间：{span_desc}", flush=True)

    raw_hits: list[dict[str, Any]] = []
    for j in journals:
        j_hits = 0
        if "crossref" in sources:
            cr = search_crossref_journal(j, terms, frm, until, args.rows, args.mode, args.max_per_journal)
            raw_hits.extend(cr)
            j_hits += len(cr)
        if "openalex" in sources:
            oa = search_openalex_journal(j, terms, frm, until, args.rows, args.mode, args.max_per_journal)
            raw_hits.extend(oa)
            j_hits += len(oa)
        print(f"  {j['name']} ({j['issn']}): {j_hits} 条", flush=True)

    if "arxiv" in sources:
        ax = search_arxiv(terms, frm, args.rows, args.mode)
        raw_hits.extend(ax)
        print(f"  arXiv: {len(ax)} 条", flush=True)

    deduped = merge_search_results(raw_hits)
    site_dois = load_site_dois(args.site)
    for r in deduped:
        r["in_site"] = (r.get("doi") or "").lower() in site_dois

    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", "_".join(terms)).strip("_")[:40] or "query"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    list_dir = out_dir / "清单"
    list_dir.mkdir(parents=True, exist_ok=True)
    json_path = Path(args.out_json).expanduser() if args.out_json else (list_dir / f"检索-{slug}-{stamp}.json")
    xlsx_path = json_path.with_suffix(".xlsx")

    payload = {
        "keyword": args.keyword,
        "terms": terms,
        "mode": args.mode,
        "sources": sources,
        "scope": args.scope,
        "from_date": frm,
        "until_date": until,
        "generated_at": datetime.now().isoformat(),
        "total": len(deduped),
        "papers": deduped,
    }
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        write_xlsx(deduped, xlsx_path)
        print(f"Excel 清单：{xlsx_path}")
    except ImportError:
        print("提示：未安装 openpyxl，已跳过 .xlsx 导出（JSON 正常生成）。")
    print(f"JSON 清单：{json_path}（去重后共 {len(deduped)} 条）")

    if args.push:
        if not args.site:
            print("错误：--push 需要同时提供 --site")
            return 2
        push_to_site(deduped, args.site)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

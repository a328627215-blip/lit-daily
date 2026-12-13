#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把若干「热词」的站外检索结果预生成成站点可读的分片。

站点是纯静态页，浏览器里查不了 Crossref/OpenAlex（CORS、每页条数、配额都不允许）。
所以这里是「构建时查一次，站内秒读」：每个热词一个 search/<slug>.json，
外加 search/index.json 做索引；站点在搜索框命中热词时提示「站外还有 N 条」。

用法：
    python hot_terms.py                          # 默认 14 个热词，P0 刊，近 120 天
    python hot_terms.py --days 365 --sources crossref,openalex
    python hot_terms.py --terms "UHPC,auxetic"   # 临时只跑几个
    python hot_terms.py --list                   # 只打印词表

产物：
    literature-online/search/index.json
    literature-online/search/<slug>.json
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
KS = REPO / "daily-literature-digest" / "scripts" / "keyword_search.py"
SITE = REPO / "literature-online"
CONFIG = REPO / "config.github.json"
RAW_DIR = REPO / "digests" / "_hot_raw"

# 站点默认热词：够短、够常见、能代表用户真正会去搜的东西
DEFAULT_TERMS = [
    "metamaterial",
    "auxetic",
    "phononic",
    "impact loading",
    "ballistic",
    "blast loading",
    "spallation",
    "high strain rate",
    "fracture toughness",
    "energy absorption",
    "UHPC",
    "3D printed concrete",
    "CFST",
    "crack propagation",
]

MAX_ITEMS = 60


def slugify(term: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", term.lower()).strip("-")
    return s or "term"


def run_search(term: str, *, config: Path, scope: str, sources: str, days: int, per_journal: int) -> dict:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    out_json = RAW_DIR / (slugify(term) + ".json")
    cmd = [
        sys.executable, str(KS), term,
        "--config", str(config),
        "--scope", scope,
        "--sources", sources,
        "--days", str(days),
        "--rows", "50",
        "--max-per-journal", str(per_journal),
        "--out-json", str(out_json),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        print("  ! %s 检索失败：%s" % (term, (proc.stderr or proc.stdout or "").strip()[:200]))
        return {"papers": [], "total": 0}
    if not out_json.exists():
        return {"papers": [], "total": 0}
    return json.loads(out_json.read_text(encoding="utf-8"))


def to_shard(term: str, payload: dict, *, scope: str, days: int) -> dict:
    seen = set()
    items = []
    for r in payload.get("papers") or []:
        doi = str(r.get("doi") or "").strip()
        key = doi.lower() or str(r.get("title") or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        items.append({
            "title": str(r.get("title") or "").strip(),
            "journal": str(r.get("journal") or "").strip(),
            "published_date": str(r.get("published_date") or "").strip()[:10],
            "doi": doi,
            "url": str(r.get("url") or (f"https://doi.org/{doi}" if doi else "")).strip(),
        })
    items.sort(key=lambda x: x["published_date"], reverse=True)
    total = len(items)
    return {
        "slug": slugify(term),
        "label": term,
        "terms": [term],
        "scope": scope,
        "days": days,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "total": total,
        "truncated": total > MAX_ITEMS,
        "items": items[:MAX_ITEMS],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="预生成站外热词检索分片")
    ap.add_argument("--config", default=str(CONFIG))
    ap.add_argument("--site-dir", default=str(SITE))
    ap.add_argument("--terms", default="", help="逗号分隔，覆盖默认词表")
    ap.add_argument("--scope", default="P0")
    ap.add_argument("--sources", default="crossref,openalex", help="Crossref 保召回，OpenAlex 补摘要；只用 openalex 会漏掉大量新论文")
    ap.add_argument("--days", type=int, default=120)
    ap.add_argument("--per-journal", type=int, default=25)
    ap.add_argument("--workers", type=int, default=4, help="并发抓几个词（OpenAlex 容忍 4 路）")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args(argv)

    terms = [t.strip() for t in args.terms.split(",") if t.strip()] if args.terms else DEFAULT_TERMS
    if args.list:
        print("\n".join(terms))
        return 0

    site_dir = Path(args.site_dir).expanduser()
    search_dir = site_dir / "search"
    search_dir.mkdir(parents=True, exist_ok=True)

    print("热词 %d 个｜范围 %s｜源 %s｜回溯 %d 天｜每刊 %d 条"
          % (len(terms), args.scope, args.sources, args.days, args.per_journal))
    from concurrent.futures import ThreadPoolExecutor, as_completed

    def work(term: str) -> dict:
        payload = run_search(term, config=Path(args.config), scope=args.scope,
                             sources=args.sources, days=args.days, per_journal=args.per_journal)
        shard = to_shard(term, payload, scope=args.scope, days=args.days)
        (search_dir / (shard["slug"] + ".json")).write_text(
            json.dumps(shard, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        return {
            "slug": shard["slug"],
            "label": shard["label"],
            "terms": shard["terms"],
            "file": "search/%s.json" % shard["slug"],
            "total": shard["total"],
            "generated_at": shard["generated_at"],
        }

    index = []
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futs = {ex.submit(work, term): term for term in terms}
        for fut in as_completed(futs):
            term = futs[fut]
            done += 1
            try:
                entry = fut.result()
            except Exception as exc:  # noqa: BLE001
                print("[%d/%d] %s 失败：%s" % (done, len(terms), term, exc), flush=True)
                continue
            index.append(entry)
            print("[%d/%d] %-24s %d 条" % (done, len(terms), term, entry["total"]), flush=True)
    index.sort(key=lambda e: terms.index(e["label"]) if e["label"] in terms else 999)

    (search_dir / "index.json").write_text(
        json.dumps({"generated_at": datetime.now().isoformat(timespec="seconds"), "items": index},
                   ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8")
    hit = sum(1 for e in index if e["total"])
    print("\n完成：%d 个分片（%d 个有命中，共 %d 条）→ %s"
          % (len(index), hit, sum(e["total"] for e in index), search_dir))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

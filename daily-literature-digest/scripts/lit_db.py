#!/usr/bin/env python3
"""Zero-dependency SQLite storage backbone for daily-literature-digest.

Provides a scalable local database (using Python's built-in sqlite3 + FTS5)
for libraries that grow beyond a single JSON file, while staying 100%
interoperable with literature-online/data.json and merge_to_site.py.

Usage:
  python lit_db.py --db /abs/literature.db import-site /abs/site/data.json
  python lit_db.py --db /abs/literature.db export-site /abs/site/data.json
  python lit_db.py --db /abs/literature.db query "metamaterial" --tier A --limit 20
  python lit_db.py --db /abs/literature.db stats
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import merge_to_site as mts  # noqa: E402

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS articles (
    article_id      TEXT PRIMARY KEY,
    doi             TEXT DEFAULT '',
    run_date        TEXT DEFAULT '',
    added_at        TEXT DEFAULT '',
    published_date  TEXT DEFAULT '',
    title           TEXT NOT NULL,
    authors         TEXT DEFAULT '',
    affiliations    TEXT DEFAULT '',
    journal         TEXT DEFAULT '',
    publisher       TEXT DEFAULT '',
    url             TEXT DEFAULT '',
    pdf_url         TEXT DEFAULT '',
    pdf_local       TEXT DEFAULT '',
    pdf_local_bytes INTEGER DEFAULT 0,
    abstract_en     TEXT DEFAULT '',
    abstract_zh     TEXT DEFAULT '',
    innovations     TEXT DEFAULT '[]',
    boundary        TEXT DEFAULT '',
    tier            TEXT DEFAULT 'C',
    evidence_level  TEXT DEFAULT '题名筛选',
    keywords        TEXT DEFAULT '[]',
    hit_terms       TEXT DEFAULT '[]',
    extra_json      TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_articles_added ON articles(added_at DESC);
CREATE INDEX IF NOT EXISTS idx_articles_tier ON articles(tier);
CREATE INDEX IF NOT EXISTS idx_articles_evidence ON articles(evidence_level);
CREATE INDEX IF NOT EXISTS idx_articles_journal ON articles(journal);
CREATE INDEX IF NOT EXISTS idx_articles_doi ON articles(LOWER(doi));
"""

KNOWN_COLS = {
    "article_id", "doi", "run_date", "added_at", "published_date", "title",
    "authors", "affiliations", "journal", "publisher", "url", "pdf_url",
    "pdf_local", "pdf_local_bytes", "abstract_en", "abstract_zh",
    "innovations", "boundary", "tier", "evidence_level", "keywords", "hit_terms",
}


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    _ensure_fts(conn)
    return conn


def _ensure_fts(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts USING fts5("
            "article_id UNINDEXED, title, authors, journal, abstract_en, abstract_zh, keywords)"
        )
        return True
    except sqlite3.OperationalError:
        return False


def upsert_records(conn: sqlite3.Connection, records: list[dict[str, Any]]) -> tuple[int, int]:
    """Upsert normalized records into SQLite. Returns (inserted, updated)."""
    inserted = 0
    updated = 0
    has_fts = _ensure_fts(conn)

    for raw in records:
        rec = mts.normalize_record(raw)
        aid = str(rec.get("article_id") or rec.get("doi") or "").strip()
        if not aid:
            continue
        cur = conn.execute("SELECT * FROM articles WHERE article_id = ?", (aid,)).fetchone()
        if cur:
            old = row_to_record(cur)
            rec = mts._merge_pair(old, rec, overwrite=False)
            updated += 1
        else:
            inserted += 1

        extra = {k: v for k, v in rec.items() if k not in KNOWN_COLS}
        params = (
            aid,
            rec.get("doi") or "",
            rec.get("run_date") or "",
            rec.get("added_at") or "",
            rec.get("published_date") or "",
            rec.get("title") or "",
            rec.get("authors") or "",
            rec.get("affiliations") or "",
            rec.get("journal") or "",
            rec.get("publisher") or "",
            rec.get("url") or "",
            rec.get("pdf_url") or "",
            rec.get("pdf_local") or "",
            int(rec.get("pdf_local_bytes") or 0),
            rec.get("abstract_en") or "",
            rec.get("abstract_zh") or "",
            json.dumps(rec.get("innovations") or [], ensure_ascii=False),
            rec.get("boundary") or "",
            rec.get("tier") or "C",
            rec.get("evidence_level") or "题名筛选",
            json.dumps(rec.get("keywords") or [], ensure_ascii=False),
            json.dumps(rec.get("hit_terms") or [], ensure_ascii=False),
            json.dumps(extra, ensure_ascii=False),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO articles (
                article_id, doi, run_date, added_at, published_date, title,
                authors, affiliations, journal, publisher, url, pdf_url,
                pdf_local, pdf_local_bytes, abstract_en, abstract_zh,
                innovations, boundary, tier, evidence_level, keywords,
                hit_terms, extra_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            params,
        )
        if has_fts:
            conn.execute("DELETE FROM articles_fts WHERE article_id = ?", (aid,))
            conn.execute(
                "INSERT INTO articles_fts (article_id, title, authors, journal, abstract_en, abstract_zh, keywords) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    aid,
                    rec.get("title") or "",
                    rec.get("authors") or "",
                    rec.get("journal") or "",
                    rec.get("abstract_en") or "",
                    rec.get("abstract_zh") or "",
                    " ".join(rec.get("keywords") or []),
                ),
            )
    conn.commit()
    return inserted, updated


def row_to_record(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    extra = json.loads(d.pop("extra_json") or "{}")
    for lf in ("innovations", "keywords", "hit_terms"):
        d[lf] = json.loads(d.get(lf) or "[]")
    if not d.get("pdf_local"):
        d.pop("pdf_local", None)
        d.pop("pdf_local_bytes", None)
    if not d.get("boundary"):
        d.pop("boundary", None)
    d.update(extra)
    return mts.normalize_record(d)


def query_articles(
    conn: sqlite3.Connection,
    query: str = "",
    *,
    tier: str = "",
    evidence: str = "",
    journal: str = "",
    limit: int = 20,
) -> list[dict[str, Any]]:
    where: list[str] = []
    params: list[Any] = []
    join_fts = False

    if query.strip():
        try:
            conn.execute("SELECT 1 FROM articles_fts LIMIT 1")
            join_fts = True
        except sqlite3.OperationalError:
            join_fts = False

    if join_fts:
        safe_q = '"' + query.strip().replace('"', '""') + '"'
        sql = "SELECT a.* FROM articles a JOIN articles_fts f ON a.article_id = f.article_id WHERE articles_fts MATCH ?"
        params.append(safe_q)
    else:
        sql = "SELECT a.* FROM articles a WHERE 1=1"
        if query.strip():
            like = f"%{query.strip()}%"
            where.append("(a.title LIKE ? OR a.abstract_en LIKE ? OR a.abstract_zh LIKE ? OR a.keywords LIKE ?)")
            params.extend([like, like, like, like])

    if tier:
        where.append("a.tier = ?")
        params.append(tier.upper()[:1])
    if evidence:
        where.append("a.evidence_level = ?")
        params.append(evidence)
    if journal:
        where.append("a.journal LIKE ?")
        params.append(f"%{journal}%")

    if where:
        sql += " AND " + " AND ".join(where)
    sql += " ORDER BY a.added_at DESC, a.published_date DESC LIMIT ?"
    params.append(max(1, limit))

    rows = conn.execute(sql, params).fetchall()
    return [row_to_record(r) for r in rows]


def db_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    total = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    tiers = dict(conn.execute("SELECT tier, COUNT(*) FROM articles GROUP BY tier").fetchall())
    evidences = dict(conn.execute("SELECT evidence_level, COUNT(*) FROM articles GROUP BY evidence_level").fetchall())
    journals = conn.execute(
        "SELECT journal, COUNT(*) c FROM articles GROUP BY journal ORDER BY c DESC LIMIT 10"
    ).fetchall()
    local_pdfs = conn.execute("SELECT COUNT(*) FROM articles WHERE pdf_local != ''").fetchone()[0]
    return {
        "total": total,
        "tiers": tiers,
        "evidences": evidences,
        "local_pdfs": local_pdfs,
        "top_journals": [(r[0], r[1]) for r in journals],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SQLite 文献库管理工具（支持 FTS5 全文检索与站点导入/导出）")
    ap.add_argument("--db", required=True, help="SQLite 数据库文件路径（如 literature.db）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_imp = sub.add_parser("import-site", help="从站点 data.json 导入")
    p_imp.add_argument("site_json")

    p_exp = sub.add_parser("export-site", help="导出到站点 data.json（含 index.json / chunks / data.js）")
    p_exp.add_argument("site_json")
    p_exp.add_argument("--no-backup", action="store_true")

    p_q = sub.add_parser("query", help="全文检索")
    p_q.add_argument("term", nargs="?", default="")
    p_q.add_argument("--tier", default="")
    p_q.add_argument("--evidence", default="")
    p_q.add_argument("--journal", default="")
    p_q.add_argument("--limit", type=int, default=20)

    sub.add_parser("stats", help="查看库统计信息")
    args = ap.parse_args(argv)

    conn = connect_db(Path(args.db).expanduser())
    try:
        if args.cmd == "import-site":
            records = json.loads(Path(args.site_json).expanduser().read_text(encoding="utf-8"))
            ins, upd = upsert_records(conn, records)
            print(f"导入完成：新增 {ins} 条，更新 {upd} 条")
        elif args.cmd == "export-site":
            rows = conn.execute("SELECT * FROM articles ORDER BY added_at DESC, published_date DESC").fetchall()
            records = [row_to_record(r) for r in rows]
            summary = mts.write_site_artifacts(
                records,
                Path(args.site_json).expanduser(),
                backup=not args.no_backup,
            )
            print(f"导出完成：共 {summary['total']} 条 -> {args.site_json}")
        elif args.cmd == "query":
            hits = query_articles(
                conn, args.term, tier=args.tier, evidence=args.evidence,
                journal=args.journal, limit=args.limit,
            )
            print(f"命中 {len(hits)} 条：")
            for i, h in enumerate(hits, 1):
                print(f"{i:2d}. [{h.get('tier')}/{h.get('evidence_level')}] {h.get('title')} ({h.get('journal')}, {h.get('published_date')}) DOI:{h.get('doi')}")
        elif args.cmd == "stats":
            st = db_stats(conn)
            print(json.dumps(st, ensure_ascii=False, indent=2))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""期刊清单同步：把「内置 90 刊 + 用户自加刊」写进云库并发布 journals.json。

为什么需要它
------------
站点上的「期刊管理」要能增删、要显示每个刊现有多少篇，这些状态必须有一个
统一出处。设计取舍：
- 云库表 custom_journals 是**唯一的开关源**（enabled）——页面写它，流水线读它；
- 仓库里的 config.github.json 只当「内置刊的初始种子」和「云库挂了时的兜底」；
- journals.json 是给它读的只读快照（离线镜像、首屏快），每天随抓取刷新。

用法（本地 / Actions 均可）：
    WB_DB_ENDPOINT=... WB_DB_KEY=... python tools/journals_sync.py \
        --config config.github.json --site literature-online --data literature-online/data.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DB_ENDPOINT = os.environ.get("WB_DB_ENDPOINT", "").rstrip("/")
DB_KEY = os.environ.get("WB_DB_KEY", "").strip()
UA = "lit-journals-sync/1.0"


def db(path: str, method: str = "GET", body=None, prefer: str = "") -> list | dict | None:
    if not (DB_ENDPOINT and DB_KEY):
        raise SystemExit("缺少 WB_DB_ENDPOINT / WB_DB_KEY")
    headers = {"x-wb-webapp-access-key": DB_KEY, "User-Agent": UA}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    if prefer:
        headers["Prefer"] = prefer
    req = urllib.request.Request(f"{DB_ENDPOINT}/.cloud/database/rest/{path}", data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            raw = res.read()
            # 204（return=minimal）没有响应体，返回 {} 而不是 None：调用方用 `is not False` 判成功
            return json.loads(raw.decode("utf-8", "replace")) if raw else {}
    except urllib.error.HTTPError as exc:
        print(f"  [warn] 云库 {method} {path[:60]} -> {exc.code} {exc.read()[:200]!r}")
        return False


def issn_digits(issn: str) -> str:
    return re.sub(r"[^0-9Xx]", "", (issn or "").upper())


def row_id(issn: str) -> str:
    return "j_" + issn_digits(issn)


def norm_title(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def article_stats(data_path: Path) -> dict[str, dict]:
    raw = load_json(data_path, [])
    items = raw if isinstance(raw, list) else (raw.get("articles") or [])
    stats: dict[str, dict] = {}
    for it in items:
        name = it.get("journal") or ""
        key = norm_title(name)
        if not key:
            continue
        cur = stats.setdefault(key, {"count": 0, "last": "", "name": name})
        cur["count"] += 1
        d = (it.get("published_date") or "")[:10]
        if d > cur["last"]:
            cur["last"] = d
    return stats


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.github.json")
    ap.add_argument("--site", default="literature-online", help="站点目录（写 journals.json）")
    ap.add_argument("--data", default="", help="data.json 路径，默认 <site>/data.json")
    args = ap.parse_args(argv)

    cfg = load_json(Path(args.config), {})
    builtin = cfg.get("journal_filters") or []
    if not builtin:
        print("config 里没有 journal_filters，退出")
        return 2

    site_dir = Path(args.site)
    data_path = Path(args.data) if args.data else site_dir / "data.json"
    stats = article_stats(data_path)
    print(f"本地文章 {sum(v['count'] for v in stats.values())} 篇，覆盖 {len(stats)} 个刊名")

    existing_rows = db("custom_journals?select=*") or []
    existing = {r["id"]: r for r in existing_rows}
    print(f"云库现有期刊条目 {len(existing)} 条")

    inserted = updated = 0
    for j in builtin:
        issn = j.get("issn") or ""
        rid = row_id(issn)
        if len(rid) < 8:
            continue
        st = stats.get(norm_title(j.get("name")), {"count": 0, "last": ""})
        if rid not in existing:
            ok = db(
                "custom_journals",
                "POST",
                {
                    "id": rid,
                    "owner_profile": "p_system_builtin",
                    "issn": issn,
                    "title": j.get("name"),
                    "publisher": None,
                    "priority": j.get("priority") or "P2",
                    "enabled": True,
                    "builtin": True,
                    "articles": st["count"],
                    "last_date": st["last"] or None,
                    "added_from": "config",
                },
                prefer="return=minimal",
            )
            if ok is not False:
                inserted += 1
        else:
            db(
                "custom_journals?id=eq." + urllib.parse.quote(rid),
                "PATCH",
                {
                    "title": j.get("name"),
                    "issn": issn,
                    "priority": j.get("priority") or "P2",
                    "builtin": True,
                    "articles": st["count"],
                    "last_date": st["last"] or None,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                },
                prefer="return=minimal",
            )
            updated += 1

    # 自定义刊：只补统计，不动它自己的 enabled / priority
    for r in existing_rows:
        if r.get("builtin"):
            continue
        st = stats.get(norm_title(r.get("title")), {"count": 0, "last": ""})
        if r.get("articles") == st["count"] and (r.get("last_date") or "") == st["last"]:
            continue
        db(
            "custom_journals?id=eq." + urllib.parse.quote(r["id"]),
            "PATCH",
            {"articles": st["count"], "last_date": st["last"] or None},
            prefer="return=minimal",
        )

    rows = db("custom_journals?select=*&order=articles.desc,title.asc") or []
    enabled = [r for r in rows if r.get("enabled")]
    snapshot = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total": len(rows),
        "enabled": len(enabled),
        "journals": [
            {
                "id": r["id"],
                "issn": r.get("issn"),
                "title": r.get("title"),
                "publisher": r.get("publisher"),
                "priority": r.get("priority"),
                "enabled": bool(r.get("enabled")),
                "builtin": bool(r.get("builtin")),
                "articles": r.get("articles") or 0,
                "last_date": r.get("last_date"),
                "owner_profile": r.get("owner_profile"),
            }
            for r in rows
        ],
    }
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "journals.json").write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(f"新增 {inserted} 条内置刊，更新 {updated} 条；云库共 {len(rows)} 条（启用 {len(enabled)}）")
    # 数据源快照：页面上的「数据源」页要看真实状态（密钥到底配没配），
    # 不能让访客靠猜。这里把 Actions 环境里的可见信息原样公开——只公开"有没有"，
    # 不公开任何密钥内容。
    cfg_env = {
        "crossref_mailto": bool(os.environ.get("CROSSREF_MAILTO", "").strip()),
        "elsevier_key": bool(os.environ.get("ELSEVIER_API_KEY", "").strip()),
        "openalex_key": bool(os.environ.get("OPENALEX_API_KEY", "").strip() or (cfg.get("openalex_api_key") or "").strip()),
        "llm_key": bool(os.environ.get("LLM_API_KEY", "").strip()),
        "include_arxiv": bool(cfg.get("include_arxiv")),
        "journal_source": cfg.get("journal_source") or "crossref_created",
        "journal_lookback_days": cfg.get("journal_lookback_days"),
        "max_papers": cfg.get("max_papers"),
    }
    (site_dir / "sources.json").write_text(
        json.dumps({"generated_at": datetime.now(timezone.utc).isoformat(), "env": cfg_env},
                   ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    print(f"已写 {site_dir / 'sources.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

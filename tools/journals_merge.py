#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把云库里的期刊开关合并进抓取配置（生成 config.effective.json）。

每天跑抓取前执行一次：站点上「期刊管理」的增删/停用，就是通过这张表生效的。
安全阀：如果云库可用的启用刊少于 10 条（表被误删、网络抖动、被人为清空），
一律退回仓库里的 config.github.json，宁可抓多不可抓空。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

DB_ENDPOINT = os.environ.get("WB_DB_ENDPOINT", "").rstrip("/")
DB_KEY = os.environ.get("WB_DB_KEY", "").strip()
UA = "lit-journals-merge/1.0"
MIN_ENABLED = 10


def fetch_rows() -> list[dict]:
    if not (DB_ENDPOINT and DB_KEY):
        print("缺少 WB_DB_ENDPOINT / WB_DB_KEY，跳过合并")
        return []
    url = f"{DB_ENDPOINT}/.cloud/database/rest/custom_journals?select=issn,title,priority,enabled,builtin&enabled=eq.true"
    req = urllib.request.Request(url, headers={"x-wb-webapp-access-key": DB_KEY, "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            return json.loads(res.read().decode("utf-8", "replace")) or []
    except Exception as exc:  # noqa: BLE001
        print(f"读取云库期刊失败：{exc}")
        return []


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.github.json")
    ap.add_argument("--out", default="config.effective.json")
    args = ap.parse_args(argv)

    src = Path(args.config)
    cfg = json.loads(src.read_text(encoding="utf-8"))
    base = cfg.get("journal_filters") or []

    rows = [r for r in fetch_rows() if (r.get("issn") or "").strip() and (r.get("title") or "").strip()]
    if len(rows) < MIN_ENABLED:
        print(f"云库启用刊只有 {len(rows)} 条（< {MIN_ENABLED}），改用仓库配置里的 {len(base)} 条")
        Path(args.out).write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
        return 0

    filters = []
    seen = set()
    for r in rows:
        issn = r["issn"].strip()
        if issn.lower() in seen:
            continue
        seen.add(issn.lower())
        priority = (r.get("priority") or "P2").upper()
        if priority not in ("P0", "P1", "P2"):
            priority = "P2"
        title = r["title"].strip()
        filters.append({"name": title, "issn": issn, "priority": priority, "table_name": title})

    # P0 全收的刊最多允许 25 本，防止有人把所有刊都设成 P0 把单日抓取量打爆
    p0 = [f for f in filters if f["priority"] == "P0"]
    if len(p0) > 25:
        for f in p0[25:]:
            f["priority"] = "P1"
        print(f"P0 超过 25 本，已把后 {len(p0) - 25} 本降为 P1")

    cfg["journal_filters"] = filters
    Path(args.out).write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"合并完成：{len(filters)} 本刊（P0 {sum(1 for f in filters if f['priority']=='P0')} / "
          f"P1 {sum(1 for f in filters if f['priority']=='P1')} / "
          f"P2 {sum(1 for f in filters if f['priority']=='P2')}）→ {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

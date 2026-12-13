#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把本次抓取结果写回云端 sync_state，站点顶部「N 条文献 · 数据更新于 …」读的就是它。

以前这一步只有本机的定时任务在做；抓取搬到 GitHub Actions 之后没人写，
页面上的时间戳会一直停在本机最后一次运行，看着像"数据不更新了"。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DB_ENDPOINT = os.environ.get("WB_DB_ENDPOINT", "").rstrip("/")
DB_KEY = os.environ.get("WB_DB_KEY", "").strip()
UA = "lit-sync-state/1.0"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", default="literature-online")
    ap.add_argument("--digest", default="", help="当天归档 md 路径（可选，用来判断是否真有新文）")
    args = ap.parse_args(argv)

    if not (DB_ENDPOINT and DB_KEY):
        print("缺少 WB_DB_ENDPOINT / WB_DB_KEY，跳过")
        return 0

    site = Path(args.site)
    raw = json.loads((site / "data.json").read_text(encoding="utf-8"))
    items = raw if isinstance(raw, list) else (raw.get("articles") or [])
    latest = max((str(it.get("published_date") or "")[:10] for it in items), default="") or None
    note = ""
    if args.digest:
        p = Path(args.digest)
        if p.exists():
            note = f"今日归档 {p.name}"

    body = {
        "last_updated_at": datetime.now(timezone.utc).isoformat(),
        "total_count": len(items),
        "latest_run_date": latest,
        "note": note or f"云端抓取 {len(items)} 条",
    }
    req = urllib.request.Request(
        f"{DB_ENDPOINT}/.cloud/database/rest/sync_state?id=eq.daily",
        data=json.dumps(body, ensure_ascii=False).encode(),
        method="PATCH",
        headers={
            "x-wb-webapp-access-key": DB_KEY,
            "Content-Type": "application/json",
            "Prefer": "return=minimal",
            "User-Agent": UA,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as res:
            print(f"sync_state 已更新：{len(items)} 条，最近出版 {latest}（HTTP {res.status}）")
    except urllib.error.HTTPError as exc:
        print(f"sync_state 更新失败：{exc.code} {exc.read()[:200]!r}")
        return 0  # 不让站点时间戳阻塞发布
    return 0


if __name__ == "__main__":
    sys.exit(main())

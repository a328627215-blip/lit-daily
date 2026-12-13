#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把 fulltext-inbox/pdf_index.json 里的获取状态写回站点 data.json。

站点点开的是公开静态页，读不到本机磁盘，所以只写标记字段（不放可点链接）：
    pdf_local        相对 digests 目录的路径，如 fulltext-inbox/2026-12-12/10.1016_j.xxx.pdf
    pdf_local_bytes  文件字节数
    pdf_state        前端直接用的三态：local（本地已存）/ free（可免费获取）/ paywalled（需订阅）
                     / unknown（未判定）
    pdf_state_raw    pdf_index 里的原始 status，便于排查（not_found / blocked_by_publisher …）

前端据此显示徽章并按「能不能拿到全文」筛选，不伪装成本站托管了 PDF。

用法:
    python annotate_pdf.py --site /abs/site/data.json --config /abs/cfg.json
    python annotate_pdf.py --site /abs/site/data.json --out /abs/digests/fulltext-inbox

除上面四个字段外其余字段原样保留；写盘前自动备份 data.before_pdf_*.json，
并同步重算 index.json / chunks/ / data.js（站点首屏读的是它们，只改 data.json 不生效）。
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lit_paths  # noqa: E402
import merge_to_site  # noqa: E402

# pdf_index 的原始 status → 前端三态
STATE_MAP = {
    "downloaded": "local",
    "no_pdf_link": "free",
    "not_oa": "paywalled",
    "blocked_by_publisher": "paywalled",
    "not_found": "unknown",
    "download_failed": "unknown",
    "not_pdf": "unknown",
}



def normalize(rel, out_root):
    """索引里的历史路径有 daily-literature-digests/fulltext-inbox/... 和
    fulltext-inbox/... 两种写法，统一成后者。"""
    s = str(rel or "").replace("\\", "/")
    marker = "fulltext-inbox/"
    idx = s.find(marker)
    if idx >= 0:
        return s[idx:]
    p = Path(s)
    if p.is_absolute():
        return lit_paths.store_path(p, out_root.parent)
    return s


def main():
    ap = argparse.ArgumentParser(description="把本地 PDF 下载状态写回站点 data.json")
    ap.add_argument("--site", required=True, help="站点 data.json")
    ap.add_argument("--config", default="")
    ap.add_argument("--output-dir", default="")
    ap.add_argument("--out", default="", help="fulltext-inbox 目录，覆盖默认值")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = lit_paths.load_config(args.config)
    if args.out:
        out_root = Path(args.out).expanduser()
    else:
        out_root = lit_paths.resolve_output_dir(cfg, args.output_dir or None) / "fulltext-inbox"

    index_path = out_root / "pdf_index.json"
    if not index_path.exists():
        raise SystemExit("找不到索引：%s（先跑 pdf_oa_download.py）" % index_path)
    with open(index_path, encoding="utf-8") as f:
        index = json.load(f)

    site_path = Path(args.site).expanduser()
    with open(site_path, encoding="utf-8") as f:
        site = json.load(f)

    # 索引键大小写不一，统一按小写比对；现在整份索引都要用（不只 downloaded）
    low = {}
    for k, v in index.items():
        if not isinstance(v, dict):
            continue
        low[str(k).strip().lower()] = v
    downloaded = {k: v for k, v in low.items() if v.get("status") == "downloaded" and v.get("path")}

    marked = 0
    missing_file = 0
    tally = {}
    for r in site:
        key = str(r.get("doi") or r.get("article_id") or "").strip().lower()
        info = low.get(key)
        if info:
            raw = str(info.get("status") or "unknown")
            r["pdf_state"] = STATE_MAP.get(raw, "unknown")
            r["pdf_state_raw"] = raw
            tally[r["pdf_state"]] = tally.get(r["pdf_state"], 0) + 1
        else:
            r.pop("pdf_state", None)
            r.pop("pdf_state_raw", None)

        info = downloaded.get(key)
        if not info:
            r.pop("pdf_local", None)
            r.pop("pdf_local_bytes", None)
            continue
        rel = normalize(info.get("path"), out_root)
        full = out_root.parent / rel
        if not full.exists():
            missing_file += 1
            rel_bytes = 0
        else:
            rel_bytes = full.stat().st_size
        r["pdf_local"] = rel
        r["pdf_local_bytes"] = rel_bytes or info.get("bytes", 0) or 0
        marked += 1

    print("站点 %d 条，标记本地已存 %d 条（索引里 downloaded 共 %d 条）"
          % (len(site), marked, len(downloaded)))
    print("获取状态分布：%s" % (tally if tally else "索引未覆盖任何 DOI"))
    if missing_file:
        print("注意：%d 条索引指向的文件已不在磁盘上（路径仍写入，便于排查）" % missing_file)

    if args.dry_run:
        print("dry-run，未写盘")
        return 0

    backup = site_path.with_name("data.before_pdf_%s.json" % datetime.now().strftime("%Y%m%d_%H%M%S"))
    backup.write_bytes(site_path.read_bytes())
    summary = merge_to_site.write_site_artifacts(site, site_path, backup=False)
    print("已写回：%s（备份 %s）" % (site_path, backup.name))
    print("同步重算 index.json / chunks/ / data.js：%s" % {k: summary.get(k) for k in ("total", "data_json_bytes") if k in summary})
    return 0


if __name__ == "__main__":
    sys.exit(main())

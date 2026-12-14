#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 tools/journal_metrics.json：90 本白名单期刊的影响因子与分区。

数据来源（两份原始 CSV 不入库，只提交派生的 90 行结果）：
  · 中科院文献情报中心《期刊分区表》2025 年升级版（大类分区 / Top / 学科内排名）
  · Clarivate JCR 2025（IF / JCR 分区 / 学科内排名）
原始文件由 hitfyd/ShowJCR 项目镜像，文件名：
  FQBJCR2025-UTF8.csv、JCR2025-UTF8.csv

用法：
  python tools/journal_metrics_refresh.py --cas ../_data/FQBJCR2025.csv --jcr ../_data/JCR2025.csv
每年分区表更新后重跑一次即可，邮件里的标注随之变化。
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CFG = ROOT / "config.github.json"
OUT = ROOT / "tools" / "journal_metrics.json"


def norm(s: str) -> str:
    return (s or "").strip().upper().replace(" ", "")


def read_csv(path: Path) -> list[dict]:
    return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8-sig"))))


def load_cas(path: Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in read_csv(path):
        ids = [norm(x) for x in (r.get("ISSN/EISSN") or "").split("/") if x.strip()]
        m = re.match(r"(\d)\s*\[(\d+)/(\d+)\]", (r.get("大类分区") or "").strip())
        rec = {
            "cas_name": (r.get("Journal") or "").strip(),
            "cas_major": (r.get("大类") or "").strip(),
            "cas_zone": int(m.group(1)) if m else None,
            "cas_rank": "%s/%s" % (m.group(2), m.group(3)) if m else "",
            "cas_top": (r.get("Top") or "").strip() == "是",
            "wos": (r.get("Web of Science") or "").strip(),
        }
        for i in ids:
            out.setdefault(i, rec)
    return out


def load_jcr(path: Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in read_csv(path):
        ids = [norm(r.get("ISSN")), norm(r.get("EISSN"))]
        try:
            iff = float(r.get("IF(2025)"))
        except (TypeError, ValueError):
            iff = None
        rec = {
            "if": iff,
            "jcr_q": (r.get("IF Quartile(2025)_1") or "").strip(),
            "jcr_rank": (r.get("IF Rank(2025)_1") or "").strip(),
            "jcr_cat": (r.get("Category_1") or "").strip(),
        }
        for i in ids:
            if i:
                out.setdefault(i, rec)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cas", default=str(ROOT.parent / "_data" / "FQBJCR2025.csv"))
    ap.add_argument("--jcr", default=str(ROOT.parent / "_data" / "JCR2025.csv"))
    args = ap.parse_args()

    cas, jcr = load_cas(Path(args.cas)), load_jcr(Path(args.jcr))
    cfg = json.loads(CFG.read_text(encoding="utf-8"))
    journals = cfg.get("journal_filters") or []

    out: dict[str, dict] = {}
    miss = []
    for j in journals:
        issn = norm(j["issn"])
        c, q = cas.get(issn), jcr.get(issn)
        if not c and not q:
            miss.append(j["name"])
            continue
        rec = {"name": j["name"], "priority": j.get("priority")}
        rec.update(c or {})
        rec.update(q or {})
        out[issn] = rec

    doc = {
        "_note": "由 tools/journal_metrics_refresh.py 生成，勿手改；分区=中科院2025升级版大类，IF=JCR2025（格式已无：仅ISSN匹配）",
        "_generated": "2026-12-14",
        "_count": len(out),
        "journals": out,
    }
    OUT.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("写出 %s：%d 本，未匹配 %d 本 %s" % (OUT, len(out), len(miss), miss[:8]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""按 DOI 向 Unpaywall 查开放获取（OA）全文直链，只下载合法的 OA PDF。

只做三件事：查 OA 状态 → 下 PDF → 写索引。订阅刊一律不下，标 not_oa / blocked_by_publisher。
索引 <output_dir>/fulltext-inbox/pdf_index.json 供清单导出与增量跳过使用。

用法:
    python pdf_oa_download.py --config /abs/daily-literature-digest.config.json
    python pdf_oa_download.py --site /abs/site/data.json --workers 4
    python pdf_oa_download.py --data /abs/digests/data/2026-12-13T043419Z.json --limit 20
    python pdf_oa_download.py --config ... --refresh --report /abs/oa.json

  --site     站点 data.json（含中文摘要，最适合做全库回溯）
  --data     单批抓取 JSON；不给 --site/--data 时自动取 output_dir/data 下最新一份
  --out      索引与 PDF 根目录，默认 <output_dir>/fulltext-inbox
  --limit N  只处理前 N 条（抽样看命中率）
  --refresh  无视索引已有结果，全部重查
  --report   额外写一份 JSON 汇总

判定口径（status）:
  downloaded            拿到 PDF 且文件头是 %PDF
  no_pdf_link           Unpaywall 说 OA，但没给 PDF 直链（hybrid 刊常只给落地页）
  blocked_by_publisher  出版商要求浏览器会话或机构 IP（401/403/429）
  not_oa                Unpaywall 明确 closed
  not_found             该 DOI 在 Unpaywall 无记录
  not_pdf               链接返回的不是 PDF（多半是 HTML 落地页或登录墙）
  download_failed       网络错误/超时/超体积上限

边界：Elsevier / Wiley / Springer 的 hybrid OA 即使标 OA，PDF 直链仍需 cookie 或机构 IP，
脚本拿不到，一律落 blocked_by_publisher。不要改用镜像站或盗版源。
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lit_paths  # noqa: E402

MAX_BYTES = 60 * 1024 * 1024
UA = "Mozilla/5.0 (compatible; lit-oa-download/1.0; +mailto:{mailto})"

MAILTO = "anonymous@example.com"
BASE = Path.cwd()


def curl(url, out_path, timeout=60):
    """下载到文件，返回 (ok, http_code, content_type, size)。"""
    cmd = [
        "curl", "-sS", "-L", "--max-time", str(timeout),
        "--max-filesize", str(MAX_BYTES),
        "-A", UA.format(mailto=MAILTO),
        "-o", str(out_path),
        "-w", "%{http_code}|%{content_type}",
        url,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        meta = (r.stdout or "").strip().split("|")
        code = meta[0] if meta else "000"
        ctype = meta[1] if len(meta) > 1 else ""
        size = out_path.stat().st_size if out_path.exists() else 0
        return (r.returncode == 0 and code.startswith("2"), code, ctype, size)
    except Exception as exc:  # noqa: BLE001
        return (False, "exc", str(exc)[:80], 0)


def curl_json(url, timeout=25):
    cmd = [
        "curl", "-sS", "-L", "--max-time", str(timeout),
        "-A", UA.format(mailto=MAILTO),
        "-H", "Accept: application/json",
        url,
    ]
    for attempt in range(2):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            if r.returncode == 0 and r.stdout.strip():
                return json.loads(r.stdout)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.0 + attempt)
    return None


def unpaywall(doi):
    url = "https://api.unpaywall.org/v2/%s?email=%s" % (doi.replace("/", "%2F"), MAILTO)
    return curl_json(url)


def pick_pdf_url(record):
    """优先 best_oa_location 的 PDF 直链，其次任一 oa_location。"""
    def pdf_of(loc):
        if not isinstance(loc, dict):
            return ""
        return (loc.get("url_for_pdf") or "").strip()

    best = pdf_of(record.get("best_oa_location"))
    if best:
        return best
    for loc in record.get("oa_locations") or []:
        u = pdf_of(loc)
        if u:
            return u
    return ""


def safe_name(doi):
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", doi).strip("_")
    return (name or "unknown")[:120] + ".pdf"


def looks_like_pdf(path):
    try:
        with open(path, "rb") as f:
            return f.read(5).startswith(b"%PDF")
    except Exception:
        return False


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def handle(rec, out_root, refresh, index):
    doi = (rec.get("article_id") or rec.get("doi") or "").strip()
    if not doi:
        return doi, {"status": "no_doi", "checked_at": now()}

    prev = index.get(doi)
    if prev and not refresh and prev.get("status") in {"downloaded", "not_oa", "not_found", "no_pdf_link"}:
        return doi, prev

    day = (rec.get("added_at") or rec.get("run_date") or datetime.now().strftime("%Y-%m-%d"))[:10]
    existing = out_root / day / safe_name(doi)
    # 上一轮已落盘但索引没写成功（中途被打断）：认文件，不重下。
    if not refresh and existing.exists() and looks_like_pdf(existing):
        return doi, {
            "status": "downloaded",
            "path": lit_paths.store_path(existing, out_root.parent),
            "bytes": existing.stat().st_size,
            "source": "existing_file",
            "checked_at": now(),
        }

    data = unpaywall(doi)
    if data is None:
        return doi, {"status": "not_found", "checked_at": now()}
    if not data.get("is_oa"):
        return doi, {"status": "not_oa", "oa_status": data.get("oa_status"), "checked_at": now()}

    pdf_url = pick_pdf_url(data)
    if not pdf_url:
        return doi, {"status": "no_pdf_link", "oa_status": data.get("oa_status"), "checked_at": now()}

    target_dir = out_root / day
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / safe_name(doi)

    # 先下到 _tmp，校验通过再原子替换到正式目录。
    # 不用 unlink 清理失败文件：部分环境下删除会被改成移入回收站并限流，批量失败时会中途崩。
    tmp_dir = out_root / "_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    part = tmp_dir / (target.stem + ".part")

    ok, code, ctype, size = curl(pdf_url, part)
    if not ok:
        status = "blocked_by_publisher" if code in {"401", "403", "429"} else "download_failed"
        return doi, {"status": status, "url": pdf_url, "http": code,
                     "detail": str(ctype)[:80], "checked_at": now()}
    if not looks_like_pdf(part):
        return doi, {"status": "not_pdf", "url": pdf_url, "http": code,
                     "content_type": str(ctype)[:80], "checked_at": now()}

    os.replace(part, target)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()[:16]
    return doi, {
        "status": "downloaded",
        "url": pdf_url,
        "path": lit_paths.store_path(target, out_root.parent),
        "bytes": size,
        "sha256_16": digest,
        "oa_status": data.get("oa_status"),
        "license": (data.get("best_oa_location") or {}).get("license") or "",
        "checked_at": now(),
    }


def main():
    ap = argparse.ArgumentParser(description="下载合法开放获取（OA）的论文 PDF")
    ap.add_argument("--config", default="", help="配置文件，取 crossref_mailto 与 output_dir")
    ap.add_argument("--site", default="", help="站点 data.json")
    ap.add_argument("--data", default="", help="单批抓取 JSON")
    ap.add_argument("--out", default="", help="PDF 与索引目录，默认 <output_dir>/fulltext-inbox")
    ap.add_argument("--output-dir", default="", help="digests 输出目录，覆盖配置里的 output_dir")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--report", default="")
    args = ap.parse_args()

    cfg = lit_paths.load_config(args.config)
    global MAILTO, BASE
    MAILTO = cfg.get("crossref_mailto") or "anonymous@example.com"

    out_dir = None
    if args.out:
        out_root = Path(args.out).expanduser()
    else:
        out_dir = lit_paths.resolve_output_dir(cfg, args.output_dir or None)
        out_root = out_dir / "fulltext-inbox"
    BASE = out_root.parent
    # 数据源目录可以和 PDF 落盘目录不同：--out 只改落盘位置，抓取 JSON 仍从 output_dir 找
    if out_dir is None:
        try:
            out_dir = lit_paths.resolve_output_dir(cfg, args.output_dir or None)
        except SystemExit:
            out_dir = out_root.parent
    out_root.mkdir(parents=True, exist_ok=True)

    records, run_day = lit_paths.load_records(
        site=args.site or None, data=args.data or None,
        out_dir=out_dir or out_root.parent)
    if run_day:
        print("数据源日期：%s" % run_day)
    print("待处理 %d 条" % len(records), flush=True)

    index_path = out_root / "pdf_index.json"
    index = {}
    if index_path.exists():
        try:
            with open(index_path, encoding="utf-8") as f:
                index = json.load(f)
        except Exception:  # noqa: BLE001
            index = {}

    todo = records[: args.limit] if args.limit else records
    results = {}
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futures = {ex.submit(handle, rec, out_root, args.refresh, index): rec for rec in todo}
        for fut in futures:
            rec = futures[fut]
            try:
                doi, info = fut.result()
            except Exception as exc:  # noqa: BLE001
                doi = (rec.get("article_id") or rec.get("doi") or "").strip()
                info = {"status": "download_failed", "detail": str(exc)[:120], "checked_at": now()}
            if doi:
                results[doi] = info
            done += 1
            if done % 20 == 0 or done == len(todo):
                print("  进度 %d/%d" % (done, len(todo)), flush=True)

    index.update(results)
    with open(index_path, "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=1)

    tally = {}
    for info in results.values():
        tally[info.get("status")] = tally.get(info.get("status"), 0) + 1
    order = ["downloaded", "no_pdf_link", "blocked_by_publisher", "not_oa",
             "not_found", "not_pdf", "download_failed", "no_doi"]
    print("\n本轮结果：" + "  ".join("%s=%d" % (k, tally.get(k, 0)) for k in order if tally.get(k)))
    print("索引：%s（累计 %d 条）" % (index_path, len(index)))

    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            json.dump({"checked_at": now(), "total": len(results), "tally": tally,
                       "index_size": len(index)}, f, ensure_ascii=False, indent=1)
        print("报告：%s" % args.report)
    return 0


if __name__ == "__main__":
    sys.exit(main())

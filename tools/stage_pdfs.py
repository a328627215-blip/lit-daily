"""本机预生成订阅附件（PDF），上传到私有仓库中转；云端发信时按 DOI 取用。

为什么只能在本机跑：Elsevier 按请求来源网络判权，数据中心 IP 会被 403，
住宅宽带正常。所以这个脚本必须在你自己的电脑（或学校网络内）执行。

用法：
    python tools/stage_pdfs.py                # 按库里订阅的关键词选题并出 PDF
    python tools/stage_pdfs.py --dois a,b     # 直接指定 DOI
    python tools/stage_pdfs.py --top 5        # 每个订阅最多几篇（默认 3）
    python tools/stage_pdfs.py --dry-run      # 只打印计划，不生成不上传

环境变量：
    ELSEVIER_API_KEY   必填（本机全文权限）
    ATTACH_TOKEN       GitHub token，需 repo 权限（写私有仓库）
    ATTACH_REPO        私有仓库，默认 a328627215-blip/lit-daily-attachments
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# 本机代理变量杂乱（大写走代理小写直连），脚本统一直连，避免 CLI 环境差异
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
    os.environ.pop(_k, None)

sys.path.insert(0, str(Path(__file__).parent))
import subscriber_mail as SM  # noqa: E402
import els_pdf as EP  # noqa: E402

REPO = os.environ.get("ATTACH_REPO", "a328627215-blip/lit-daily-attachments")
TOKEN = os.environ.get("ATTACH_TOKEN", "").strip()
if not TOKEN:
    # 定时任务里不方便带环境变量，允许把 token 放在用户目录（不进仓库）
    _tf = Path(os.environ.get("USERPROFILE") or Path.home()) / ".lit-daily" / "attach_token"
    if _tf.exists():
        TOKEN = _tf.read_text(encoding="utf-8").strip()
API = "https://api.github.com"
ELSEVIER_KEY = os.environ.get("ELSEVIER_API_KEY", "").strip()
KEEP_DAYS = 7
MAX_TOTAL_MB = 10.0

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def gh(path: str, method: str = "GET", body: dict | None = None,
       raw: bytes | None = None, ctype: str = "application/json", ok=(200, 201)):
    url = path if path.startswith("http") else API + path
    headers = {"Authorization": "Bearer " + TOKEN, "Accept": "application/vnd.github+json",
               "User-Agent": "lit-stage/1.0"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
    elif raw is not None:
        data = raw
        headers["Content-Type"] = ctype
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with _OPENER.open(req, timeout=180) as r:
            blob = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        return e.code, e.read()[:400]
    if not blob:
        return status, {}
    try:
        return status, json.loads(blob.decode())
    except Exception:  # noqa: BLE001
        return status, blob


def asset_name(doi: str) -> str:
    return re.sub(r"[^A-Za-z0-9.]+", "_", doi) + ".pdf"


def get_release(tag: str) -> dict | None:
    code, d = gh("/repos/%s/releases/tags/%s" % (REPO, tag))
    return d if code == 200 else None


def ensure_release(tag: str) -> dict:
    rel = get_release(tag)
    if rel:
        return rel
    code, d = gh("/repos/%s/releases" % REPO, "POST", {
        "tag_name": tag, "name": "订阅附件 " + tag,
        "body": "本机预生成的 PDF，仅供订阅者个人阅读，7 天后自动清理。",
    })
    if code not in (200, 201):
        raise RuntimeError("建 release 失败：%s %s" % (code, d))
    return d


def upload(rel: dict, path: Path, name: str) -> str:
    up = rel["upload_url"].split("{")[0]
    url = up + "?name=" + urllib.parse.quote(name)
    code, d = gh(url, "POST", raw=path.read_bytes(), ctype="application/pdf")
    if code not in (200, 201):
        raise RuntimeError("上传 %s 失败：%s %s" % (name, code, d))
    return name


def prune(keep_days: int = KEEP_DAYS) -> None:
    """删掉超过 retain 天的旧 release，避免私有仓库无限增长。"""
    code, rels = gh("/repos/%s/releases?per_page=100" % REPO)
    if code != 200 or not isinstance(rels, list):
        return
    cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days)
    for r in rels:
        tag = r.get("tag_name") or ""
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", tag):
            continue
        try:
            made = datetime.strptime(tag, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if made < cutoff:
            c, _ = gh("/repos/%s/releases/%s" % (REPO, r["id"]), "DELETE")
            print("  清理旧 release %s → %s" % (tag, c))


def pick_from_subs(top: int) -> list[dict]:
    """按库里的订阅关键词抓候选，每个订阅取最新几篇。"""
    subs = SM.db("email_subscriptions?select=id,email,sources,restrict_journals&enabled=eq.true&confirmed=eq.true") or []
    kw_rows = SM.db("profile_keywords?select=profile_key,keyword") or []
    kw_map: dict[str, list[str]] = {}
    for r in kw_rows:
        k = (r.get("keyword") or "").strip()
        if k:
            kw_map.setdefault(r["profile_key"], []).append(k)

    issns = SM.enabled_issns()
    since = SM.biz_today() - timedelta(days=SM.LOOKBACK_DAYS)
    picked: list[dict] = []
    seen: set[str] = set()

    for sub in subs:
        sid = sub["id"]
        kws = list(dict.fromkeys(kw_map.get(sid, [])))[:12]
        if not kws:
            continue
        use_issns = issns if sub.get("restrict_journals") else None
        print("  订阅 %s 关键词 %s｜限定期刊=%s" % (sid, kws, bool(use_issns)))
        items, skipped = SM.gather(kws, since, set(), None, ["crossref", "openalex"], use_issns)
        if skipped:
            print("    未能检索：%s" % skipped)
        print("    候选 %d 篇" % len(items))
        for it in items[:top]:
            d = (it.get("doi") or "").lower()
            if not d or d in seen:
                continue
            seen.add(d)
            picked.append({"doi": d, "title": it.get("title") or "",
                           "journal": it.get("journal") or "", "date": it.get("date") or "",
                           "sid": sid})
    return picked


def run(args) -> int:
    if not ELSEVIER_KEY:
        print("缺少 ELSEVIER_API_KEY")
        return 2
    if not TOKEN and not args.dry_run:
        print("缺少 ATTACH_TOKEN")
        return 2

    today = SM.biz_today().isoformat()
    if args.dois:
        sel = [{"doi": d.strip().lower(), "title": "", "journal": "", "date": "", "sid": ""}
               for d in args.dois.split(",") if d.strip()]
    else:
        print("按订阅关键词选题（回看 %d 天）" % SM.LOOKBACK_DAYS)
        sel = pick_from_subs(args.abs_top)

    # PDF 只给前几篇（邮箱体积），摘要尽量全给（几十 KB 而已）
    targets = [t for t in sel if t["doi"].startswith("10.1016/") or args.include_non_elsevier][:args.top]
    print("\n待生成 %d 篇（Elsevier）｜摘要目标 %d 篇" % (len(targets), len(sel)))
    if args.dry_run:
        for t in targets:
            print("  [dry]", t["doi"], "|", (t["title"] or "")[:60])
        return 0

    rel = ensure_release(today)
    existing = {a["name"] for a in (rel.get("assets") or [])}
    out_dir = Path("subscribers/stage") / today
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest = {"date": today, "generated_at": datetime.now(timezone.utc).isoformat(),
                "release_tag": today, "items": {}}
    total = 0.0
    for t in targets:
        doi = t["doi"]
        name = asset_name(doi)
        if total >= MAX_TOTAL_MB:
            print("  已达附件总量上限 %.0f MB，跳过 %s" % (MAX_TOTAL_MB, doi))
            continue
        if name in existing:
            print("  已存在，复用", name)
            size = next((a.get("size") or 0 for a in rel["assets"] if a["name"] == name), 0)
            total += size / 1048576
            manifest["items"][doi] = {"asset": name, "bytes": size, "reused": True,
                                      "title": t.get("title") or ""}
            continue
        print("  生成", doi, flush=True)
        pdf = out_dir / name
        if pdf.exists() and pdf.stat().st_size > 20000:
            info = {"mode": "cached", "bytes": pdf.stat().st_size, "pages": 0, "meta": {}}
            print("    复用本地缓存 %.1f MB" % (info["bytes"] / 1048576))
        else:
            info = EP.build(doi, pdf, ELSEVIER_KEY)
        if info.get("error"):
            print("    失败：%s" % info["error"])
            continue
        size_mb = info["bytes"] / 1048576
        if size_mb > 6:
            print("    单篇 %.1f MB 过大，跳过" % size_mb)
            continue
        total += size_mb
        try:
            upload(rel, pdf, name)
        except Exception as exc:  # noqa: BLE001
            print("    上传失败：%s" % exc)
            continue
        manifest["items"][doi] = {"asset": name, "bytes": info["bytes"], "mode": info["mode"],
                                  "pages": info.get("pages", 0),
                                  "title": info["meta"].get("title", t.get("title") or ""),
                                  "journal": info["meta"].get("journal", t.get("journal") or "")}
        print("    完成 %.1f MB（%s）" % (size_mb, info["mode"]))

    # 摘要随包上云：云端对 Elsevier 一律 403、对 Semantic Scholar 常 429，
    # 本机（住宅网）这两个源都通，所以摘要在本机取，云端只负责拼进邮件。
    try:
        abs_items = [{"doi": t["doi"], "abstract": ""} for t in sel]
        print("\n补摘要（本机）…")
        SM.fill_abstracts(abs_items, els_cap=len(abs_items))
        got = {it["doi"]: it["abstract"] for it in abs_items if (it.get("abstract") or "").strip()}
        apath = out_dir / "abstracts.json"
        apath.write_text(json.dumps(
            {"date": today, "generated_at": datetime.now(timezone.utc).isoformat(), "items": got},
            ensure_ascii=False, indent=1), encoding="utf-8")
        fresh = get_release(today) or rel
        for a in [x for x in (fresh.get("assets") or []) if x["name"] == "abstracts.json"]:
            gh("/repos/%s/releases/assets/%s" % (REPO, a["id"]), "DELETE")
        up = fresh["upload_url"].split("{")[0] + "?name=abstracts.json"
        code, _ = gh(up, "POST", raw=apath.read_bytes(), ctype="application/json")
        print("abstracts.json 上传 %s，摘要 %d/%d 篇" % (code, len(got), len(sel)))
    except Exception as exc:  # noqa: BLE001
        print("摘要包生成/上传失败（不影响 PDF 附件）：%s" % exc)

    if manifest["items"]:
        mpath = out_dir / "manifest.json"
        mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            fresh = get_release(today) or rel
            for a in [x for x in (fresh.get("assets") or []) if x["name"] == "manifest.json"]:
                gh("/repos/%s/releases/assets/%s" % (REPO, a["id"]), "DELETE")
            up = fresh["upload_url"].split("{")[0] + "?name=manifest.json"
            code, _ = gh(up, "POST", raw=mpath.read_bytes(), ctype="application/json")
            print("\nmanifest 上传 %s，附件 %d 个，合计 %.1f MB" % (code, len(manifest["items"]), total))
            if code not in (200, 201):
                return 1
        except Exception as exc:  # noqa: BLE001
            print("manifest 上传失败：%s" % exc)
            return 1
    else:
        print("\n没有任何附件生成")
        return 1

    prune(KEEP_DAYS)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="本机预生成订阅 PDF 附件并上传中转仓库")
    ap.add_argument("--dois", default="", help="逗号分隔的 DOI，指定则不从订阅选题")
    ap.add_argument("--top", type=int, default=3, help="生成 PDF 的篇数（默认 3）")
    ap.add_argument("--abs-top", type=int, default=20, help="补摘要的选题篇数（默认 20，与邮件条数对齐）")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划")
    ap.add_argument("--include-non-elsevier", action="store_true", help="非 Elsevier DOI 也尝试（一般无效）")
    return run(ap.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())

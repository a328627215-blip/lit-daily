"""本机预生成订阅附件（PDF），上传到私有仓库中转；云端发信时按 DOI 取用。

为什么只能在本机跑：Elsevier 按请求来源网络判权，数据中心 IP 会被 403，
住宅宽带正常。所以这个脚本必须在你自己的电脑（或学校网络内）执行。

**不许批量下载**：出版商会把连续拉十几篇全文判成抓取，封的是账号/API Key，
不是单次请求。所以硬性三道锁（见文件头常量）：
    单次最多 2 篇、本机每天累计 3 篇、篇间隔 12 秒；篇内取图单篇限 6 张、图间隔 1.5 秒。
到上限会直接拒绝并返回退出码 3，不是警告——要更多就隔天再来。

用法：
    python tools/stage_pdfs.py                # 按库里订阅的关键词选题并出 PDF（默认 1 篇）
    python tools/stage_pdfs.py --dois a,b     # 直接指定 DOI（同样受单次/当日上限约束）
    python tools/stage_pdfs.py --top 2        # 最多 2 篇（超 2 会被压回 2）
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
# Key 允许放本机文件（不进仓库）：有机构授权的 TDM/订阅 Key 才能下到完整全文，
# 实测换成机构 Key 后 X-ELS-Status 变 OK、官方 PDF 20220581 字节多页可下。
ELSEVIER_KEY = os.environ.get("ELSEVIER_API_KEY", "").strip()
if not ELSEVIER_KEY:
    _ek = Path(os.environ.get("USERPROFILE") or Path.home()) / ".lit-daily" / "elsevier_key"
    if _ek.exists():
        ELSEVIER_KEY = _ek.read_text(encoding="utf-8").strip()
KEEP_DAYS = 7
MAX_TOTAL_MB = 160.0   # 20 篇 × 单篇≤8MB 的上限，邮件侧另有 3 篇/10MB 的附件闸门

# —— PDF 生成配额（2026-12-16 用户要求放宽到 20 篇/天）——
# 三道锁保留，只把数量上限从 2/3 提到 20/20：
#   1) 单次运行最多 MAX_PER_RUN 篇（--top 再大也压到这个数）；
#   2) 本机每天累计最多 DAILY_CAP 篇，跨多次运行累计，记录在 ~/.lit-daily/pdf_quota.json；
#   3) 每篇之间停 PAPER_WAIT 秒，篇内取图也限流（见 els_pdf.FIG_MAX_PER_PAPER）。
# 注意：出版社对连续大批量拉 PDF 有风控，篇间隔仍保留 12 秒，遇错即停不要重试轰炸。
MAX_PER_RUN = 20
DAILY_CAP = 20
PAPER_WAIT = 12.0
# 无摘要论文「读原文写解读」：本机多取几篇全文 XML 节选随包上云（云端 Elsevier 403）。
# 2026-12-16 用户要求放宽到每天 20 篇：官方 Article Retrieval 额度 50,000 次/7 天，
# 20 篇/天只占 0.3%；间隔 10 秒（远低于官方 10 次/秒限速），任何一篇 403/429 立即停手。
# 这是 API 文本挖掘（不是 PDF 批量下载）；PDF 配额也已放宽到单次 20 / 每天 20（见上）。
FULLTEXT_MAX_PER_RUN = 20
FULLTEXT_DAILY_CAP = 20
FULLTEXT_GAP = 10.0
FULLTEXT_CHARS = 9000
QUOTA_FILE = Path(os.environ.get("USERPROFILE") or Path.home()) / ".lit-daily" / "pdf_quota.json"
FULLTEXT_QUOTA_FILE = Path(os.environ.get("USERPROFILE") or Path.home()) / ".lit-daily" / "fulltext_quota.json"


def quota_today() -> dict:
    """今天的用量：{"date": "YYYY-MM-DD", "count": n}。跨天自动归零。"""
    day = date.today().isoformat()
    try:
        data = json.loads(QUOTA_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        data = {}
    if data.get("date") != day:
        data = {"date": day, "count": 0}
    return {"date": day, "count": int(data.get("count") or 0)}


def quota_bump(n: int = 1) -> int:
    q = quota_today()
    q["count"] += n
    try:
        QUOTA_FILE.parent.mkdir(parents=True, exist_ok=True)
        QUOTA_FILE.write_text(json.dumps(q), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        print("  [warn] 用量计数写不进去：%s" % exc)
    return q["count"]


def fulltext_quota_today() -> dict:
    """今日全文节选专用额度：{"date": "YYYY-MM-DD", "count": n}，跨天归零。"""
    day = date.today().isoformat()
    try:
        data = json.loads(FULLTEXT_QUOTA_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        data = {}
    if data.get("date") != day:
        data = {"date": day, "count": 0}
    return {"date": day, "count": int(data.get("count") or 0)}


def fulltext_quota_bump(n: int = 1) -> int:
    q = fulltext_quota_today()
    q["count"] += n
    try:
        FULLTEXT_QUOTA_FILE.parent.mkdir(parents=True, exist_ok=True)
        FULLTEXT_QUOTA_FILE.write_text(json.dumps(q), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        print("  [warn] 全文计数写不进去：%s" % exc)
    return q["count"]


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


def release_json(rel: dict, name: str) -> dict:
    """下载 release 里已上传的 JSON 资产（同日多次运行时合并用，避免覆盖前一次的包）。"""
    for a in (rel.get("assets") or []):
        if a.get("name") == name:
            req = urllib.request.Request(a["url"], headers={
                "Authorization": "Bearer " + TOKEN,
                "Accept": "application/octet-stream",
                "User-Agent": "lit-stage/1.0",
            })
            try:
                with _OPENER.open(req, timeout=60) as r:
                    return json.loads(r.read().decode("utf-8"))
            except Exception as exc:  # noqa: BLE001
                print("  [warn] 读旧 %s 失败：%s" % (name, exc))
    return {}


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

    # 三道锁里的前两道：单次上限 + 当日总量
    q = quota_today()
    left_today = max(0, DAILY_CAP - q["count"])
    want = min(max(1, args.top), MAX_PER_RUN)
    allow = min(want, left_today)
    print("\n限流：本次申请 %d 篇 → 单次上限 %d、今日已用 %d/%d → 实际最多 %d 篇"
          % (len(targets), MAX_PER_RUN, q["count"], DAILY_CAP, allow))
    if allow <= 0:
        print("今天已经生成过 %d 篇，达到每日上限 %d 篇，停手（明天再来，或直接用 DOI 链接）。"
              % (q["count"], DAILY_CAP))
        print("这是为了防止出版社判定批量下载而封号；确有急用可改 ~/.lit-daily/pdf_quota.json 的 count。")
        return 3
    targets = targets[:allow]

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
    built_texts: dict[str, str] = {}   # 出 PDF 时顺带拿到的全文节选，不重复请求
    total = 0.0
    built = 0
    for idx, t in enumerate(targets):
        doi = t["doi"]
        name = asset_name(doi)
        if idx and built:
            print("  …等 %.0f 秒再取下一篇（限流）" % PAPER_WAIT, flush=True)
            time.sleep(PAPER_WAIT)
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
            if not info.get("error"):
                built += 1
                used = quota_bump(1)
                print("    今日已生成 %d/%d 篇（限流计数）" % (used, DAILY_CAP))
        if info.get("error"):
            print("    失败：%s" % info["error"])
            continue
        if info.get("fulltext"):
            built_texts[doi.lower()] = info["fulltext"]
        size_mb = info["bytes"] / 1048576
        if size_mb > 8:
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
    abs_items = [{"doi": t["doi"], "abstract": ""} for t in sel]
    try:
        print("\n补摘要（本机）…")
        SM.fill_abstracts(abs_items, els_cap=len(abs_items))
        got = {it["doi"]: it["abstract"] for it in abs_items if (it.get("abstract") or "").strip()}
        fresh = get_release(today) or rel
        old_abs = (release_json(fresh, "abstracts.json").get("items") or {})
        merged_abs = {**old_abs, **got}
        apath = out_dir / "abstracts.json"
        apath.write_text(json.dumps(
            {"date": today, "generated_at": datetime.now(timezone.utc).isoformat(), "items": merged_abs},
            ensure_ascii=False, indent=1), encoding="utf-8")
        for a in [x for x in (fresh.get("assets") or []) if x["name"] == "abstracts.json"]:
            gh("/repos/%s/releases/assets/%s" % (REPO, a["id"]), "DELETE")
        up = fresh["upload_url"].split("{")[0] + "?name=abstracts.json"
        code, _ = gh(up, "POST", raw=apath.read_bytes(), ctype="application/json")
        print("abstracts.json 上传 %s，本轮摘要 %d/%d 篇（包内共 %d 篇）"
              % (code, len(got), len(sel), len(merged_abs)))

        # 无摘要论文：本机取全文 XML 节选，供云端 AI 读原文写解读（受每日 20 篇上限约束）
        try:
            ft = dict(built_texts)
            q_ft = fulltext_quota_today()
            left_ft = max(0, FULLTEXT_DAILY_CAP - q_ft["count"])
            todo = [it for it in abs_items
                    if not (it.get("abstract") or "").strip()
                    and it["doi"].lower().startswith("10.1016/")
                    and it["doi"].lower() not in ft][:min(FULLTEXT_MAX_PER_RUN, left_ft)]
            if left_ft <= 0:
                print("    今日全文节选额度已用满 %d/%d 篇，跳过" % (q_ft["count"], FULLTEXT_DAILY_CAP))
            for i, it in enumerate(todo):
                if i:
                    time.sleep(FULLTEXT_GAP)
                try:
                    raw = EP.fetch_xml(it["doi"], ELSEVIER_KEY)
                    txt = EP.xml_to_text(raw, FULLTEXT_CHARS)
                    if txt.strip():
                        ft[it["doi"].lower()] = txt
                        used_ft = fulltext_quota_bump(1)
                        print("    全文节选 %s：%d 字符（今日 %d/%d）"
                              % (it["doi"], len(txt), used_ft, FULLTEXT_DAILY_CAP))
                except Exception as exc:  # noqa: BLE001
                    print("    [warn] 取全文节选失败 %s：%s（本轮停止再试）" % (it["doi"], exc))
                    break
            fresh = get_release(today) or rel
            old_ft = (release_json(fresh, "fulltexts.json").get("items") or {})
            merged_ft = {**old_ft, **ft}
            fpath = out_dir / "fulltexts.json"
            fpath.write_text(json.dumps(
                {"date": today, "generated_at": datetime.now(timezone.utc).isoformat(), "items": merged_ft},
                ensure_ascii=False, indent=1), encoding="utf-8")
            for a in [x for x in (fresh.get("assets") or []) if x["name"] == "fulltexts.json"]:
                gh("/repos/%s/releases/assets/%s" % (REPO, a["id"]), "DELETE")
            up = fresh["upload_url"].split("{")[0] + "?name=fulltexts.json"
            code, _ = gh(up, "POST", raw=fpath.read_bytes(), ctype="application/json")
            print("fulltexts.json 上传 %s，本轮全文节选 %d 篇（包内共 %d 篇）" % (code, len(ft), len(merged_ft)))
        except Exception as exc:  # noqa: BLE001
            print("全文节选包生成/上传失败（不影响 PDF 附件）：%s" % exc)
    except Exception as exc:  # noqa: BLE001
        print("摘要包生成/上传失败（不影响 PDF 附件）：%s" % exc)

    if manifest["items"]:
        mpath = out_dir / "manifest.json"
        try:
            fresh = get_release(today) or rel
            old_items = (release_json(fresh, "manifest.json").get("items") or {})
        except Exception as exc:  # noqa: BLE001
            print("  [warn] 读旧 manifest 失败：%s" % exc)
            fresh, old_items = rel, {}
        merged_items = {**old_items, **manifest["items"]}
        manifest["items"] = merged_items
        mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            for a in [x for x in (fresh.get("assets") or []) if x["name"] == "manifest.json"]:
                gh("/repos/%s/releases/assets/%s" % (REPO, a["id"]), "DELETE")
            up = fresh["upload_url"].split("{")[0] + "?name=manifest.json"
            code, _ = gh(up, "POST", raw=mpath.read_bytes(), ctype="application/json")
            print("\nmanifest 上传 %s，包内附件 %d 个（本轮 %d 个 %.1f MB）"
                  % (code, len(merged_items), len(manifest["items"]) - len(old_items), total))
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
    ap.add_argument("--top", type=int, default=1,
                    help="本次生成 PDF 的篇数（默认 1；硬上限 %d，今天累计上限 %d）" % (MAX_PER_RUN, DAILY_CAP))
    ap.add_argument("--abs-top", type=int, default=20, help="补摘要的选题篇数（默认 20，与邮件条数对齐）")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划")
    ap.add_argument("--include-non-elsevier", action="store_true", help="非 Elsevier DOI 也尝试（一般无效）")
    return run(ap.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())

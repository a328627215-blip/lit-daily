"""订阅者邮件推送：读云库订阅 → 按关键词抓 Crossref/OpenAlex → 用订阅者自己的
AI 额度生成中文摘要 → SMTP 发送 → 写回状态与去重台账。

设计要点（为什么这么做）：
- 云库的 email_subscriptions / profile_keywords 对 publishableKey 开放读写，所以
  GitHub Actions 不需要任何管理员凭据（也不需要 service role key）。
- 订阅者的 LLM key 在浏览器里用 RSA-OAEP 公钥加密，库里只有密文；私钥只在
  SUBSCRIBER_KEY_PRIVATE Secret 里，本脚本运行时才解密。库里被拖走也解不开。
- 去重台账写在仓库的 subscribers/ledger/ 下（Actions 可提交），不依赖库里的写权限。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from email.header import Header
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate
from pathlib import Path

DB_ENDPOINT = os.environ.get("WB_DB_ENDPOINT", "https://literature-online.app.workbuddy.host").rstrip("/")
DB_KEY = os.environ.get("WB_DB_KEY", "").strip()
# 确认/退订页面必须放在托管域名上：这两个页面要写云库，而云端按 Origin 白名单放行，
# GitHub Pages 域名一律 403。托管站有分享码门禁，所以链接里要带上 sharecode。
SITE_BASE = os.environ.get("SITE_BASE", "https://literature-online.app.workbuddy.host").rstrip("/")
SITE_SHARECODE = os.environ.get("SITE_SHARECODE", "VSY5O7I52R").strip()
CROSSREF_MAILTO = os.environ.get("CROSSREF_MAILTO", "").strip()
# OpenAlex 从 2026 年起对匿名调用几乎一律 429，只能靠 API Key 进付费/登记池；
# 没配也不报错，由 Crossref 兜底，但「数据源」页会显示为限流状态。
OPENALEX_KEY = os.environ.get("OPENALEX_API_KEY", "").strip()
PRIVATE_KEY_PEM = os.environ.get("SUBSCRIBER_KEY_PRIVATE", "").strip()
SMTP_HOST = os.environ.get("SMTP_HOST", "").strip()
SMTP_PORT = int(os.environ.get("SMTP_PORT", "465") or 465)
SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASS = os.environ.get("SMTP_PASS", "").strip()
SMTP_FROM_NAME = os.environ.get("SMTP_FROM_NAME", "").strip() or "文献在线 · 每日关键词"
# PDF 附件走私有仓库中转：本机预生成（Elsevier 只在住宅/机构网络放行全文），
# 云端这里只按 DOI 取回附件挂到邮件上。没配 token 就静默跳过，不影响发信。
ATTACH_REPO = os.environ.get("ATTACH_REPO", "a328627215-blip/lit-daily-attachments").strip()
ATTACH_TOKEN = os.environ.get("ATTACH_TOKEN", "").strip()

# 业务日期一律按北京时间算。Actions 跑在 UTC 00:45（北京 08:45），UTC 还是前一天，
# 若用 date.today() 会让邮件日期、附件包名、回看窗口全部错一天。
TZ_CN = timezone(timedelta(hours=8))


def biz_today() -> date:
    return datetime.now(TZ_CN).date()
def site_url(path: str, **params) -> str:
    """拼托管站链接：带上分享码，再附业务参数。"""
    query = []
    if SITE_SHARECODE:
        query.append("sharecode=" + urllib.parse.quote(SITE_SHARECODE))
    for k, v in params.items():
        query.append(k + "=" + urllib.parse.quote(str(v or "")))
    return SITE_BASE + "/" + path.lstrip("/") + ("?" + "&".join(query) if query else "")

UA = f"lit-subscriber-mail/1.0 (mailto:{CROSSREF_MAILTO or 'noreply@example.com'})"

LEDGER_DIR = Path("subscribers/ledger")
LOOKBACK_DAYS = 3
PER_KEYWORD = 20
MAX_SUBS = 25
# 期刊 ISSN 白名单一轮只读一次，别每个订阅都打一遍云库
_ISSN_CACHE: list[str] | None = None

# 中文关键词必须先映射成英文检索词，否则 Crossref/OpenAlex 会返回一堆风马牛不相及的结果
# （实测「超高性能混凝土」直接进 Crossref 会捞到法学教学论文）。
ZH_MAP = {
    "断裂": ["fracture"], "断裂力学": ["fracture mechanics"],
    "混凝土": ["concrete"], "超高韧性混凝土": ["UHPC", "ultra-high performance concrete"],
    "超高性能混凝土": ["UHPC", "ultra-high performance concrete"],
    "超材料": ["metamaterial", "metamaterials"], "冲击": ["impact", "impact loading"],
    "侵彻": ["penetration"], "侵彻力学": ["penetration mechanics"],
    "损伤": ["damage"], "损伤演化": ["damage evolution"],
    "纤维": ["fiber"], "纤维增强": ["fiber reinforced"],
    "吸能": ["energy absorption"], "缓冲": ["cushion", "energy dissipation"],
    "有限元": ["finite element"], "数值模拟": ["numerical simulation"],
    "机器学习": ["machine learning"], "深度学习": ["deep learning"],
    "神经网络": ["neural network"], "地聚物": ["geopolymer"],
    "钢筋": ["rebar", "reinforcement"], "粘结": ["bond"], "界面": ["interface"],
    "动态": ["dynamic"], "爆炸": ["blast", "explosion"], "疲劳": ["fatigue"],
    "蠕变": ["creep"], "断裂韧性": ["fracture toughness"], "复合材料": ["composite"],
    "多孔材料": ["porous material"], "蜂窝": ["honeycomb"], "点阵": ["lattice"],
    "增材制造": ["additive manufacturing"], "3D打印": ["3D printing"],
    "盾构": ["shield tunnel"], "隧道": ["tunnel"], "抗震": ["seismic"],
    "冲击波": ["shock wave"], "应变率": ["strain rate"], "本构": ["constitutive model"],
    "超高温陶瓷": ["ultra-high temperature ceramics", "UHTC"],
    "陶瓷": ["ceramic", "ceramics"], "碳化硅": ["silicon carbide"],
    "复合材料力学": ["composite mechanics"], "轻量化": ["lightweight"],
    "机器学习势": ["machine learning potential"], "多尺度": ["multiscale"],
}


TRANSLATE_PROMPT = (
    "你是学术检索助手。用户给出一个中文研究关键词，你要把它翻成 1 到 3 个英文检索短语，"
    "用于 Crossref / OpenAlex 的标题摘要检索。要求：\n"
    "1. 用该领域国际通用的英文术语，例如 超高温陶瓷 -> ultra-high temperature ceramics。\n"
    "2. 按常用度排序，第一个是最标准的写法；可再补一个缩写或同义表达。\n"
    "3. 只输出 JSON 字符串数组，例如 [\"ultra-high temperature ceramics\", \"UHTC\"]，不要任何解释。"
)


def translate_kw(keyword: str, api_key: str, base_url: str, model: str, mock: bool) -> list[str]:
    """词典外的中文关键词：让订阅者自己的模型给出英文检索词（花他自己的额度）。"""
    if mock:
        return []
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": TRANSLATE_PROMPT},
            {"role": "user", "content": keyword},
        ],
        "temperature": 0,
    }
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", "User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=60) as res:
        payload = json.loads(res.read().decode("utf-8", "replace"))
    text = (payload.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
    text = re.sub(r"^```[a-z]*|```$", "", text.strip(), flags=re.M).strip()
    m = re.search(r"\[.*?\]", text, re.S)
    terms = json.loads(m.group(0)) if m else []
    out = [t.strip() for t in terms if isinstance(t, str) and 2 < len(t.strip()) < 80]
    if out:
        print(f"  关键词「{keyword}」词典外，模型译为：{out}")
    return out[:3]


def expand_kw(keyword: str, translate=None) -> list[str]:
    kw = (keyword or "").strip()
    if not kw:
        return []
    if not re.search(r"[\u4e00-\u9fa5]", kw):
        return [kw]
    listed = ZH_MAP.get(kw)
    if listed:
        return list(listed)
    if translate:
        try:
            return translate(kw)
        except Exception as exc:  # noqa: BLE001
            print(f"  [warn] 关键词「{kw}」翻译失败：{exc}")
    return []


# 关键词 AND：用户用「+」把几个概念串起来，要求标题/摘要里**同时**出现，
# 例如 machine learning + fracture、机器学习 + 断裂。只认 + 与「且」，
# 不切英文的 and（否则 "damage and fracture" 这类固定搭配会被拆坏）。
AND_SPLIT = re.compile(r"\s*[+＋]\s*|\s+且\s+")
AND_ROWS = 100         # AND 关键词每个概念多取一些，否则交集太小（Crossref 单页上限 1000）
AND_TERMS_PER_PART = 2  # 每个概念最多用几个同义检索词去取候选


def split_and(keyword: str) -> list[str]:
    return [p.strip() for p in AND_SPLIT.split(keyword or "") if p and p.strip()]


def term_groups(keyword: str, translate=None) -> list[list[str]] | None:
    """把一个关键词拆成「概念组」：单概念返回 [[同义词...]]，AND 返回 [[...],[...]]。

    任一概念翻不出英文就返回 None（该关键词无法检索，由调用方记入 skipped）。
    """
    parts = split_and(keyword)
    groups = []
    for part in parts:
        terms = expand_kw(part, translate)
        if not terms:
            return None
        groups.append(terms)
    return groups or None


# ---------------------------------------------------------------- 云库 REST
def db(path: str, method: str = "GET", body: dict | None = None):
    url = f"{DB_ENDPOINT}/.cloud/database/rest/{path}"
    headers = {"x-wb-webapp-access-key": DB_KEY, "User-Agent": UA}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=40) as res:
        raw = res.read()
    return json.loads(raw) if raw.strip() else None


def patch_sub(sub_id: str, fields: dict) -> None:
    body = dict(fields)
    body.setdefault("updated_at", datetime.now(timezone.utc).isoformat())
    try:
        db(f"email_subscriptions?id=eq.{urllib.parse.quote(sub_id)}", "PATCH", body)
    except Exception as exc:  # noqa: BLE001
        print(f"  [warn] 写回 {sub_id} 失败：{exc}")


# ---------------------------------------------------------------- 加解密
def decrypt_key(b64_ct: str) -> str:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    priv = serialization.load_pem_private_key(PRIVATE_KEY_PEM.encode(), password=None)
    ct = base64.b64decode(b64_ct)
    return priv.decrypt(ct, padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)).decode()


# ---------------------------------------------------------------- 抓论文
def _get_json(url: str, timeout: int = 30, retry_429: int = 1):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    for attempt in range(retry_429 + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                return json.loads(res.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            # 429 多是瞬时窗口打满，退一步再试一次，别直接把整个来源判死
            if exc.code == 429 and attempt < retry_429:
                time.sleep(3 * (attempt + 1))
                continue
            raise


def _strip_tags(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()


# 数据集 / 预印本仓库的 DOI 前缀：Crossref 与 OpenAlex 都会把它们当"论文"带进来
BLOCKED_DOI_PREFIXES = (
    "10.17632/",        # Mendeley Data
    "10.5281/zenodo",
    "10.5061/dryad",
    "10.6084/",         # figshare
    "10.24435/",
    "10.48550/arxiv",
    "10.21227/",        # IEEE DataPort
)


def is_blocked_doi(doi: str) -> bool:
    d = (doi or "").strip().lower()
    return any(d.startswith(p) for p in BLOCKED_DOI_PREFIXES)


# 订阅者勾了「只在我接入的期刊里搜」时，把期刊 ISSN 白名单拼进检索条件。
# 两个来源都支持，但一次能塞多少个不一样：Crossref 90 个稳妥（URL 约 1.9 KB），
# OpenAlex 超过 ~50 个就开始 SSL 握手超时（实测 45 个 1.7 s，60 个 26 s 后失败），
# 所以分块发请求，块内是 OR 关系，块间结果合并去重。
ISSN_CHUNK = 30


def normalize_issn(v: str) -> str:
    """统一成不带连字符的大写形式，便于比较（X 校验位要保留）。"""
    return re.sub(r"[^0-9X]", "", (v or "").upper())


def _chunked(seq: list[str], n: int):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def enabled_issns() -> list[str]:
    """取「已启用期刊」的 ISSN 白名单；云库读不到时回落到仓库里的 journals.json 快照。"""
    out: list[str] = []
    try:
        rows = db("custom_journals?select=issn&enabled=eq.true") or []
        out = [r.get("issn") for r in rows if (r.get("issn") or "").strip()]
    except Exception as exc:  # noqa: BLE001
        print(f"  [warn] 读云库期刊清单失败（{exc}），改用 journals.json 快照")
    if not out:
        for p in (Path("literature-online/journals.json"), Path("journals.json")):
            if p.exists():
                try:
                    snap = json.loads(p.read_text(encoding="utf-8"))
                    out = [j.get("issn") for j in snap.get("journals", [])
                           if j.get("enabled", True) and (j.get("issn") or "").strip()]
                    break
                except Exception:  # noqa: BLE001
                    continue
    return list(dict.fromkeys(normalize_issn(x) for x in out if normalize_issn(x)))


def fetch_crossref(term: str, since: date, issns: list[str] | None = None,
                   rows: int = PER_KEYWORD) -> list[dict]:
    """issns 非空 = 只在这些刊里搜（订阅勾了「限定期刊」）。"""
    base_filter = (
        # from-created-date = DOI 记录首次入库时间；原来的 from-index-date 是"最近被重新索引"，
        # 老论文被重新收割时同样会命中（实测 3 天窗口里混进 2013 年的文章），等于没有时间窗。
        # type:journal-article 挡掉数据集、书章、整本书。
        f"from-created-date:{since.isoformat()},type:journal-article"
    )
    chunks = list(_chunked(issns, ISSN_CHUNK)) if issns else [[]]
    out: list[dict] = []
    for chunk in chunks:
        params = {
            "query.bibliographic": term,
            "filter": base_filter + "".join(f",issn:{i}" for i in chunk),
            "rows": str(rows),
            "select": "DOI,title,container-title,ISSN,published,issued,abstract,author,URL,type",
            "sort": "score",
            "order": "desc",
        }
        if CROSSREF_MAILTO:
            params["mailto"] = CROSSREF_MAILTO
        url = "https://api.crossref.org/works?" + urllib.parse.urlencode(params)
        try:
            for it in _get_json(url).get("message", {}).get("items", []):
                doi = (it.get("DOI") or "").strip()
                if not doi:
                    continue
                if (it.get("type") or "journal-article") != "journal-article":
                    continue
                if is_blocked_doi(doi):
                    continue
                parts = (it.get("published") or it.get("issued") or {}).get("date-parts") or [[]]
                dp = parts[0] if parts else []
                pub = date(int(dp[0]), int(dp[1]) if len(dp) > 1 else 1, int(dp[2]) if len(dp) > 2 else 1) if dp else None
                authors = []
                affil = ""
                for a in it.get("author") or []:
                    name = " ".join(x for x in [a.get("given"), a.get("family")] if x).strip()
                    if name:
                        authors.append(name)
                    if not affil:
                        for af in a.get("affiliation") or []:
                            got = _strip_tags(af.get("name") or "").strip()
                            if got:
                                affil = got
                                break
                out.append({
                    "doi": doi,
                    "title": _strip_tags((it.get("title") or [""])[0]),
                    "journal": (it.get("container-title") or [""])[0],
                    "date": pub.isoformat() if pub else "",
                    "abstract": _strip_tags(it.get("abstract") or ""),
                    "authors": authors[:8],
                    "affil": affil,
                    "issns": [normalize_issn(x) for x in (it.get("ISSN") or [])],
                    "url": it.get("URL") or f"https://doi.org/{doi}",
                    "source": "Crossref",
                    "term": term,
                })
        except Exception as exc:  # noqa: BLE001
            print(f"  [warn] Crossref「{term}」失败：{exc}")
    return out


def _oa_abstract(rec: dict) -> str:
    """OpenAlex 的摘要是倒排索引 {词: [位置...]}，要按位置重排还原成正文。"""
    inv = rec.get("abstract_inverted_index") or {}
    words: list[tuple[int, str]] = []
    for w, positions in inv.items():
        for p in positions or []:
            words.append((p, w))
    return " ".join(w for _, w in sorted(words))


def _oa_affil(rec: dict) -> str:
    """取第一作者的第一家机构。

    分两层：先找结构化机构（display_name，短且规范）；全篇都没有时退回原始单位串
    （raw_affiliation_strings —— OpenAlex 有时只保留原文没做机构匹配，这层是白送的）。
    """
    for a in rec.get("authorships") or []:
        for inst in a.get("institutions") or []:
            name = (inst.get("display_name") or "").strip()
            if name:
                return name
    for a in rec.get("authorships") or []:
        raws = a.get("raw_affiliation_strings") or []
        if not raws and a.get("raw_affiliation_string"):
            raws = [a.get("raw_affiliation_string")]
        for s in raws:
            s = " ".join((s or "").split())
            if s:
                return s
    return ""


def fetch_openalex(term: str, since: date, issns: list[str] | None = None,
                   rows: int = PER_KEYWORD) -> list[dict]:
    base_filter = (
        f"from_publication_date:{since.isoformat()},type:article,"
        "primary_location.source.type:journal"
    )
    chunks = list(_chunked(issns, ISSN_CHUNK)) if issns else [[]]
    out: list[dict] = []
    for chunk in chunks:
        params = {
            "search": term,
            # 只要期刊论文：type:article 挡掉 dataset/book，source.type:journal 挡掉 Zenodo/机构仓库预印本
            "filter": base_filter + (
                ",primary_location.source.issn:" + "|".join(chunk) if chunk else ""
            ),
            "per-page": str(rows),
            "sort": "relevance_score:desc",
        }
        if CROSSREF_MAILTO:
            params["mailto"] = CROSSREF_MAILTO
        if OPENALEX_KEY:
            params["api_key"] = OPENALEX_KEY
        url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
        try:
            for it in _get_json(url).get("results", []):
                doi = (it.get("doi") or "").replace("https://doi.org/", "").strip()
                if not doi:
                    continue
                if is_blocked_doi(doi):
                    continue
                src_type = (((it.get("primary_location") or {}).get("source") or {}).get("type") or "")
                if src_type not in ("journal", ""):
                    continue
                abstract = _oa_abstract(it)
                loc = it.get("primary_location") or {}
                src = loc.get("source") or {}
                out.append({
                    "doi": doi,
                    "title": _strip_tags(it.get("title") or ""),
                    "journal": src.get("display_name") or "",
                    "date": it.get("publication_date") or "",
                    "abstract": _strip_tags(abstract),
                    "authors": [a.get("author", {}).get("display_name", "") for a in (it.get("authorships") or [])][:8],
                    "affil": _oa_affil(it),
                    "issns": [normalize_issn(x) for x in (src.get("issn") or [])],
                    "url": f"https://doi.org/{doi}",
                    "source": "OpenAlex",
                    "term": term,
                })
        except Exception as exc:  # noqa: BLE001
            print(f"  [warn] OpenAlex「{term}」失败：{exc}")
    return out


def gather(keywords: list[str], since: date, seen_dois: set[str],
           translate=None, sources=None, issns: list[str] | None = None) -> tuple[list[dict], list[str]]:
    """按关键词抓取并做相关性过滤；返回 (论文, 无法检索的关键词)。

    sources 来自订阅行里用户自己勾的检索源（"数据源"页），默认两者都用。
    issns 非空 = 订阅勾了「只在我接入的期刊里搜」；每个检索词会按 ISSN 分块查询，
    再用返回结果自带的 ISSN 复核一次（后端过滤语义若变，这里能兜住）。
    """
    use = set(sources or ["crossref", "openalex"])
    allow = set(issns or [])
    pool: dict[str, dict] = {}
    skipped: list[str] = []

    def accept(item: dict, groups: list[list[str]], kw: str) -> bool:
        """进池前的三道闸门：DOI 去重/黑名单、ISSN 白名单、标题摘要必须命中。"""
        key = item["doi"].lower()
        if is_blocked_doi(key) or key in pool or key in seen_dois:
            return False
        if allow and not (allow & set(item.get("issns") or [])):
            return False
        if not item["abstract"] and not item["title"]:
            return False
        hay = (item["title"] + " " + item["abstract"]).lower()
        # 每个概念组都必须在标题或摘要里出现（单概念就是一组，等价于原来的 OR）
        if not all(any(t.lower() in hay for t in g) for g in groups):
            return False
        item["term"] = kw
        pool[key] = item
        return True

    for kw in keywords[:6]:
        groups = term_groups(kw, translate)
        if not groups:
            skipped.append(kw)
            continue
        if len(groups) == 1:
            # 单概念：每个同义词各查一次，命中任意一个即可
            for term in groups[0]:
                batch = []
                if "crossref" in use:
                    batch += fetch_crossref(term, since, issns)
                if "openalex" in use:
                    batch += fetch_openalex(term, since, issns)
                for item in batch:
                    accept(item, groups, kw)
                time.sleep(0.4)
        else:
            # AND：先用「人工智能 + 断裂」其中一半去捞候选（多取一些），
            # 再在 accept 里要求全部概念都出现在同一条标题/摘要里。
            cand: dict[str, dict] = {}
            for g in groups:
                for term in g[:AND_TERMS_PER_PART]:
                    batch = []
                    if "crossref" in use:
                        batch += fetch_crossref(term, since, issns, rows=AND_ROWS)
                    if "openalex" in use:
                        batch += fetch_openalex(term, since, issns, rows=AND_ROWS)
                    for item in batch:
                        cand.setdefault(item["doi"].lower(), item)
                    time.sleep(0.4)
            hit = sum(1 for item in cand.values() if accept(item, groups, kw))
            print(f"  「{kw}」AND 检索：{len(cand)} 篇候选，{hit} 篇同时命中所有概念")
    items = list(pool.values())
    items.sort(key=lambda x: x.get("date") or "", reverse=True)
    return items, skipped


# ---------------------------------------------------------------- 事后补字段
AFFIL_CHUNK = 25  # 一次按 DOI 批量查多少篇（再多 URL 会过长）
CROSSREF_AFFIL_MAX = 6  # 第二层逐篇问 Crossref 的上限，防止拖慢推送
INFER_MAX = 4          # 第三层同作者推断最多做几篇
INFER_MIN_SHARED = 2   # 至少共享几位作者才采信（防同名不同人）


def _name_tokens(name: str) -> set[str]:
    """把作者名拆成 token 集合。

    不用「只取姓氏」——印度/中文作者在不同出版商那里常把姓和名颠倒，
    「SEETHAPATHI MAHALINGAM」和「Mahalingam Seethapathi」是同一人，
    只比最后一个词会判成两个不同的人。改成 token 相交即视为同一人。
    """
    parts = re.sub(r"[^A-Za-z\u4e00-\u9fff ]", " ", name or "").split()
    return {p.lower() for p in parts if len(p) >= 3}


def _shared_authors(mine: list[set[str]], theirs: list[set[str]]) -> int:
    """我方有几位作者能在对方名单里找到（任一个 token 相交即算同一人）。"""
    return sum(1 for m in mine if m and any(m & t for t in theirs))


def infer_affiliations(items: list[dict]) -> None:
    """第三层：用同组作者在其他论文里挂的单位回推。

    只在「同一批作者至少 2 人同现」时采信，结果写入 affil_inferred（来源 DOI），
    邮件里以「≈ …（据作者其他论文推断）」呈现 —— 它是推断，不是这篇论文的原标注。
    """
    for it in [x for x in items if not x.get("affil")][:INFER_MAX]:
        authors = it.get("authors") or []
        mine = [m for m in (_name_tokens(a) for a in authors) if m]
        if len(mine) < INFER_MIN_SHARED:
            continue
        params = {"query.author": authors[0], "rows": "20",
                  "select": "DOI,author,container-title"}
        if CROSSREF_MAILTO:
            params["mailto"] = CROSSREF_MAILTO
        try:
            url = "https://api.crossref.org/works?" + urllib.parse.urlencode(params)
            for w in _get_json(url, timeout=25).get("message", {}).get("items", []):
                if (w.get("DOI") or "").lower() == it["doi"].lower():
                    continue
                theirs = []
                for a in w.get("author") or []:
                    name = " ".join(x for x in [a.get("given"), a.get("family")] if x).strip()
                    if name:
                        theirs.append((name, a.get("affiliation") or []))
                if _shared_authors(mine, [_name_tokens(n) for n, _ in theirs]) < INFER_MIN_SHARED:
                    continue
                for name, affs in theirs:
                    if not any(_name_tokens(name) & m for m in mine):
                        continue
                    for af in affs:
                        got = _strip_tags(af.get("name") or "").strip()
                        if got:
                            it["affil"] = got
                            it["affil_inferred"] = (w.get("DOI") or "").lower()
                            break
                    if it.get("affil"):
                        break
                if it.get("affil"):
                    break
        except Exception as exc:  # noqa: BLE001
            print(f"  [warn] 同作者推断单位失败 {it['doi']}：{exc}")
        time.sleep(0.2)


def fill_missing(items: list[dict]) -> None:
    """选题定稿后统一补「单位」和「英文摘要」。

    为什么不在 fetch 阶段解决：gather 里 Crossref 先入池、OpenAlex 后入池，
    同一篇的 OpenAlex 记录被 DOI 去重挡掉了；而 Crossref 的 author[].affiliation
    大多数出版商根本不上传，摘要也常因版权缺失。所以这里按 DOI 直接反查 OpenAlex，
    一次请求批量取回，顺手把空摘要一起补上。
    失败只打印警告，不能让整个推送挂掉。
    """
    need = [it for it in items if not it.get("affil") or not it.get("abstract")]
    if not need:
        return
    by_doi = {it["doi"].lower(): it for it in need}
    for chunk in _chunked(list(by_doi), AFFIL_CHUNK):
        params = {
            "filter": "doi:" + "|".join(chunk),
            "select": "doi,authorships,abstract_inverted_index",
            "per-page": str(len(chunk)),
        }
        if CROSSREF_MAILTO:
            params["mailto"] = CROSSREF_MAILTO
        if OPENALEX_KEY:
            params["api_key"] = OPENALEX_KEY
        try:
            url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
            for rec in _get_json(url).get("results", []):
                doi = (rec.get("doi") or "").replace("https://doi.org/", "").strip().lower()
                item = by_doi.get(doi)
                if not item:
                    continue
                if not item.get("affil"):
                    item["affil"] = _oa_affil(rec)
                if not item.get("abstract"):
                    item["abstract"] = _strip_tags(_oa_abstract(rec))
        except Exception as exc:  # noqa: BLE001
            print(f"  [warn] 补单位/摘要失败（{len(chunk)} 篇）：{exc}")
        time.sleep(0.3)

    # 第二层：OpenAlex 也空的，逐篇问 Crossref 单条记录（Crossref 不支持 DOI 批量 OR，
    # 只能一篇一请求，所以只查今天真要发的那几篇，上限 CROSSREF_AFFIL_MAX）
    still = [it for it in items if not it.get("affil")][:CROSSREF_AFFIL_MAX]
    for it in still:
        try:
            path = "https://api.crossref.org/works/" + urllib.parse.quote(it["doi"], safe="")
            if CROSSREF_MAILTO:
                path += "?" + urllib.parse.urlencode({"mailto": CROSSREF_MAILTO})
            msg = _get_json(path, timeout=20).get("message") or {}
            for a in msg.get("author") or []:
                for af in a.get("affiliation") or []:
                    got = _strip_tags(af.get("name") or "").strip()
                    if got:
                        it["affil"] = got
                        break
                if it.get("affil"):
                    break
        except Exception as exc:  # noqa: BLE001
            print(f"  [warn] Crossref 补单位失败 {it['doi']}：{exc}")
        time.sleep(0.2)

    # 第三层：前两层都空，才做同作者推断（带 ≈ 标记，见 infer_affiliations）
    infer_affiliations(items)


# ---------------------------------------------------------------- AI 摘要
SUMMARY_PROMPT = (
    "你是土木/材料/力学方向的科研助理。基于给出的论文标题和英文摘要，写中文解读。"
    "只输出下面这样的纯文本，不要 markdown 标题、不要客套话：\n"
    "摘要：<问题→方法→发现，发现里必须带原文的具体数值或量级；原文没有数值就写清结论>\n"
    "创新点：<一句话>\n"
    "边界：<一句有原文依据的限定；原文没讨论就写「论文未讨论外推条件」>\n"
    "总长度不超过 240 字。摘要缺失时只写「摘要暂缺」四个字。"
)


def summarize(item: dict, api_key: str, base_url: str, model: str, mock: bool) -> str:
    if mock:
        return "摘要：这是 mock 环境的占位解读，用于验证链路。\n创新点：mock。\n边界：论文未讨论外推条件。"
    if not item.get("abstract"):
        return "摘要暂缺"
    user = (
        f"标题：{item['title']}\n期刊：{item['journal']}\n日期：{item['date']}\n"
        f"英文摘要：{item['abstract'][:2600]}\n"
    )
    body = {
        "model": model,
        "messages": [{"role": "system", "content": SUMMARY_PROMPT}, {"role": "user", "content": user}],
        "temperature": 0.3,
        "max_tokens": 700,
    }
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json", "User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=90) as res:
        payload = json.loads(res.read().decode("utf-8", "replace"))
    return (payload.get("choices") or [{}])[0].get("message", {}).get("content", "").strip()


# ---------------------------------------------------------------- 渲染
def render_html(sub: dict, items: list[dict], summaries: list[str],
                attach_dois: set[str] | None = None) -> str:
    attach_dois = attach_dois or set()
    rows = []
    for i, (it, sm) in enumerate(zip(items, summaries), 1):
        paras = "".join(
            f'<p style="margin:0 0 6px;font-size:13px;line-height:1.75;color:#374151">{html.escape(line.strip())}</p>'
            for line in sm.splitlines() if line.strip()
        )
        authors = ", ".join(it["authors"][:4]) + ("…" if len(it["authors"]) > 4 else "")
        affil = " ".join((it.get("affil") or "").split())
        if affil:
            cap = 60 if it.get("affil_inferred") else 88
            core = affil[:cap] + ("…" if len(affil) > cap else "")
            affil = f"≈ {core}（据作者其他论文推断）" if it.get("affil_inferred") else core
        affil_html = (
            f'<div style="font-size:11px;color:#9ca3af;margin-top:3px">'
            f'{html.escape(affil)}</div>'
            if affil else ""
        )
        en = " ".join((it.get("abstract") or "").split())
        en_html = (
            '<div style="margin-top:8px;padding-top:8px;border-top:1px dashed #d1d5db;'
            'font-size:12px;line-height:1.7;color:#6b7280">'
            '<span style="color:#9ca3af;font-weight:600">Abstract　</span>'
            + html.escape(en[:1600]) + ("…" if len(en) > 1600 else "")
            + '</div>'
        ) if en else ""
        badge = ('<span style="display:inline-block;margin-left:6px;padding:1px 6px;border-radius:3px;'
                 'background:#dcfce7;color:#166534;font-size:10.5px">PDF 已附</span>'
                 if it["doi"].lower() in attach_dois else "")
        rows.append(
            f'<table cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;margin:0 0 18px">'
            f'<tr><td style="padding:0 0 6px">'
            f'<div style="font-size:15px;font-weight:600;color:#111827;line-height:1.55">{i}. {html.escape(it["title"])}{badge}</div>'
            f'<div style="font-size:11.5px;color:#6b7280;margin-top:4px">'
            f'{html.escape(it["journal"])} ｜ {html.escape(it["date"]) or "日期未知"} ｜ '
            f'<a href="{html.escape(it["url"])}" style="color:#2563eb;text-decoration:none">DOI {html.escape(it["doi"])}</a>'
            f'{" ｜ " + html.escape(authors) if authors else ""}</div>'
            f'{affil_html}</td></tr>'
            f'<tr><td style="padding:8px 10px;background:#f8fafc;border-left:3px solid #c7d2fe">{paras}{en_html}</td></tr>'
            f'</table>'
        )
    unsub = site_url("unsubscribe.html", id=sub["id"], t=sub.get("unsubscribe_token") or "")
    return (
        '<div style="margin:0;padding:18px 10px;background:#EEF1F5;'
        'font-family:-apple-system,\'Segoe UI\',Roboto,\'PingFang SC\',\'Microsoft YaHei\',sans-serif">'
        '<table cellpadding="0" cellspacing="0" width="100%" style="border-collapse:collapse"><tr><td align="center">'
        '<table cellpadding="0" cellspacing="0" width="680" style="width:100%;max-width:680px;border-collapse:collapse;'
        'background:#fff;border:1px solid #E3E8EE">'
        '<tr><td style="padding:26px 26px 8px">'
        f'<div style="font-size:11.5px;color:#6b7280">关键词：{html.escape("、".join(sub["keywords"]))} · {biz_today().isoformat()}'
        + ('　·　检索范围：仅限我接入的期刊' if sub.get("restrict_journals") else '')
        + '</div>'
        '<h2 style="margin:6px 0 4px;font-size:20px;color:#111827">今日命中 ' + str(len(items)) + ' 篇新论文</h2>'
        '<div style="font-size:12px;color:#6b7280;margin-bottom:18px">'
        '单位取自 OpenAlex / Crossref；标 ≈ 的是按同组作者其他论文推断，非本文明注。'
        '全文 PDF 请点 DOI 到出版页查看。本信由你自己的 AI 额度生成中文解读。</div>'
        + "".join(rows) +
        '<div style="margin-top:22px;padding-top:14px;border-top:1px solid #e5e7eb;font-size:11.5px;color:#9ca3af">'
        f'不想再收：<a href="{html.escape(unsub)}" style="color:#9ca3af">一键退订</a>'
        f'　·　更多文献：<a href="{html.escape(site_url("index.html"))}" style="color:#9ca3af">文献在线</a></div>'
        '</td></tr></table></td></tr></table></div>'
    )


def render_confirm(sub: dict) -> str:
    link = site_url("confirm.html", id=sub["id"], t=sub.get("confirm_token") or "")
    return (
        '<div style="font-family:-apple-system,\'Segoe UI\',\'PingFang SC\',sans-serif;'
        'max-width:560px;margin:0 auto;padding:24px 20px;color:#1f2937">'
        '<h2 style="margin:0 0 12px;font-size:19px">确认你的邮件订阅</h2>'
        f'<p style="font-size:14px;line-height:1.8;color:#374151">有人用这个邮箱订阅了「文献在线」的关键词推送。'
        '如果这是你本人操作，点下面的按钮确认；不是的话直接忽略这封邮件，我们不会向你发送任何内容。</p>'
        f'<p style="margin:22px 0"><a href="{html.escape(link)}" '
        'style="display:inline-block;padding:11px 22px;background:#2f6fed;color:#fff;text-decoration:none;'
        'border-radius:8px;font-size:14px">确认订阅</a></p>'
        f'<p style="font-size:12px;color:#9ca3af">链接打不开就把这个地址粘到浏览器：<br>{html.escape(link)}</p>'
        '</div>'
    )


# ---------------------------------------------------------------- SMTP
def send_mail(to: str, subject: str, html_body: str,
              attachments: list[tuple[str, bytes]] | None = None) -> None:
    if attachments:
        msg = MIMEMultipart("mixed")
        alt = MIMEMultipart("alternative")
        alt.attach(MIMEText(html_body, "html", "utf-8"))
        msg.attach(alt)
        for name, blob in attachments:
            part = MIMEApplication(blob, _subtype="pdf")
            part.add_header("Content-Disposition", "attachment",
                            filename=("utf-8", "", name))
            msg.attach(part)
    else:
        msg = MIMEMultipart("alternative")
        msg.attach(MIMEText(html_body, "html", "utf-8"))
    msg["From"] = formataddr((str(Header(SMTP_FROM_NAME, "utf-8")), SMTP_USER))
    msg["To"] = to
    msg["Subject"] = Header(subject, "utf-8")
    msg["Date"] = formatdate(localtime=True)
    ctx = ssl.create_default_context()
    if SMTP_PORT == 465:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ctx, timeout=180) as server:
            server.login(SMTP_USER, SMTP_PASS)
            server.sendmail(SMTP_USER, [to], msg.as_string())
    else:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=180) as server:
            server.ehlo()
            server.starttls(context=ctx)
            server.ehlo()
            server.login(SMTP_USER, SMTP_PASS)
            server.sendmail(SMTP_USER, [to], msg.as_string())


# ---------------------------------------------------------------- PDF 附件（私有仓库中转）
_ATTACH_CACHE: dict | None = None


def _attach_index() -> dict[str, dict]:
    """读今天的附件清单（私有仓库 release 里的 manifest.json）；读不到就是空。"""
    global _ATTACH_CACHE
    if _ATTACH_CACHE is not None:
        return _ATTACH_CACHE
    _ATTACH_CACHE = {}
    if not (ATTACH_TOKEN and ATTACH_REPO):
        return _ATTACH_CACHE
    tag = biz_today().isoformat()
    try:
        url = f"https://api.github.com/repos/{ATTACH_REPO}/releases/tags/{tag}"
        rel = _gh_json(url)
        assets = {a["name"]: a for a in rel.get("assets") or []}
        man = assets.get("manifest.json")
        if not man:
            return _ATTACH_CACHE
        blob = _gh_download(man["url"])
        data = json.loads(blob.decode() or "{}")
        for doi, info in (data.get("items") or {}).items():
            name = info.get("asset")
            if name and name in assets:
                _ATTACH_CACHE[doi.lower()] = {"asset": assets[name], "title": info.get("title") or ""}
        print(f"  可用 PDF 附件 {len(_ATTACH_CACHE)} 篇")
    except Exception as exc:  # noqa: BLE001
        print(f"  [warn] 读附件清单失败：{exc}")
    return _ATTACH_CACHE


def _gh_download(url: str) -> bytes:
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + ATTACH_TOKEN,
        "Accept": "application/octet-stream",
        "User-Agent": "lit-digest/1.0",
    })
    with urllib.request.urlopen(req, timeout=180) as r:
        return r.read()


def collect_attachments(items: list[dict], limit: int = 3,
                        max_mb: float = 10.0) -> list[tuple[str, bytes]]:
    """按邮件顺序挑前几篇有 PDF 的，控制在邮箱能收的体积内。"""
    idx = _attach_index()
    if not idx:
        return []
    out: list[tuple[str, bytes]] = []
    total = 0.0
    for i, it in enumerate(items, 1):
        if len(out) >= limit:
            break
        hit = idx.get(it["doi"].lower())
        if not hit:
            continue
        size_mb = (hit["asset"].get("size") or 0) / 1048576
        if total + size_mb > max_mb:
            continue
        try:
            blob = _gh_download(hit["asset"]["url"])
        except Exception as exc:  # noqa: BLE001
            print(f"  [warn] 附件下载失败 {it['doi']}：{exc}")
            continue
        if not blob.startswith(b"%PDF"):
            continue
        safe = re.sub(r"[^A-Za-z0-9.]+", "_", it["doi"]) + ".pdf"
        out.append((f"{i:02d}_{safe}", blob))
        total += size_mb
    return out


def _gh_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + ATTACH_TOKEN,
        "Accept": "application/vnd.github+json",
        "User-Agent": "lit-digest/1.0",
    })
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


# ---------------------------------------------------------------- 台账
def ledger_path(sub_id: str) -> Path:
    return LEDGER_DIR / (hashlib.sha1(sub_id.encode()).hexdigest()[:12] + ".json")


def load_ledger(sub_id: str) -> set[str]:
    p = ledger_path(sub_id)
    if not p.exists():
        return set()
    try:
        return {str(x).lower() for x in json.loads(p.read_text(encoding="utf-8")).get("dois", [])}
    except Exception:  # noqa: BLE001
        return set()


def save_ledger(sub_id: str, dois: set[str]) -> None:
    LEDGER_DIR.mkdir(parents=True, exist_ok=True)
    keep = sorted(dois)[-400:]
    ledger_path(sub_id).write_text(
        json.dumps({"dois": keep, "updated": datetime.now(timezone.utc).isoformat()}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )


# ---------------------------------------------------------------- 主流程
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="按订阅者关键词推送论文（云库 + 订阅者自带 AI 额度）")
    ap.add_argument("--dry-run", action="store_true", help="不发信、不写库，只打印计划")
    ap.add_argument("--mock-llm", action="store_true", help="不调模型，用占位摘要验证链路")
    ap.add_argument("--only", default="", help="只处理指定订阅 id")
    ap.add_argument("--max-subs", type=int, default=MAX_SUBS)
    ap.add_argument("--confirm-only", action="store_true", help="只发确认信，不做内容推送")
    args = ap.parse_args(argv)

    if not DB_KEY:
        print("缺少 WB_DB_KEY（站点 publishableKey）")
        return 2
    if not args.dry_run and not (SMTP_HOST and SMTP_USER and SMTP_PASS):
        print("缺少 SMTP_HOST/SMTP_USER/SMTP_PASS")
        return 2
    if not args.mock_llm and not PRIVATE_KEY_PEM:
        print("缺少 SUBSCRIBER_KEY_PRIVATE，无法解密订阅者 key")
        return 2

    # 不能只取 enabled=true：确认信要能发出去，否则用户勾了「启用」之前永远收不到确认，
    # 勾了也可能因为 confirm_sent_at 已写而永远跳过。启用与否只影响内容推送。
    subs = db("email_subscriptions?select=*&order=created_at.asc") or []
    if args.only:
        subs = [s for s in subs if s["id"] == args.only]
    print(f"订阅总数：{len(subs)} 条（含未启用/待确认）")
    if not subs:
        return 0
    if len(subs) > args.max_subs:
        print(f"超过单轮上限 {args.max_subs}，本轮只处理前 {args.max_subs} 条")
        subs = subs[: args.max_subs]

    kw_rows = db("profile_keywords?select=profile_key,keyword") or []
    kw_map: dict[str, list[str]] = {}
    for row in kw_rows:
        k = (row.get("keyword") or "").strip()
        if k:
            kw_map.setdefault(row["profile_key"], []).append(k)

    today = biz_today()
    since = today - timedelta(days=LOOKBACK_DAYS)
    sent_total = 0

    for sub in subs:
        sid = sub["id"]
        email = sub.get("email") or ""
        kws = list(dict.fromkeys(kw_map.get(sid, [])))[:12]
        print(f"\n--- {email} ({sid}) 关键词 {len(kws)} 个")

        if not sub.get("unsubscribe_token"):
            token = base64.urlsafe_b64encode(os.urandom(12)).decode().rstrip("=")
            sub["unsubscribe_token"] = token
            if not args.dry_run:
                patch_sub(sid, {"unsubscribe_token": token})

        if not sub.get("confirmed"):
            if sub.get("confirm_sent_at"):
                print("  待确认（确认信已发过），本轮跳过")
                continue
            token = sub.get("confirm_token") or base64.urlsafe_b64encode(os.urandom(12)).decode().rstrip("=")
            sub["confirm_token"] = token
            if args.dry_run:
                print(f"  [dry] 会发确认信到 {email}")
            else:
                send_mail(email, "确认订阅 · 文献在线关键词推送", render_confirm(sub))
                patch_sub(sid, {"confirm_token": token, "confirm_sent_at": datetime.now(timezone.utc).isoformat(),
                                "last_status": "待确认：确认信已发送"})
                print("  已发确认信")
            continue

        if not sub.get("enabled"):
            print("  已确认但未勾选「启用」，跳过推送")
            continue

        if args.confirm_only:
            continue

        if sub.get("frequency") == "weekly" and today.weekday() != 0:
            print("  每周一推送，今天不是周一，跳过")
            continue

        if not sub.get("llm_key_enc"):
            print("  未配置 AI 额度，跳过")
            if not args.dry_run:
                patch_sub(sid, {"last_status": "未配置 AI 额度，未发送"})
            continue

        if not kws:
            print("  无关键词，跳过")
            if not args.dry_run:
                patch_sub(sid, {"last_status": "无关键词，未发送"})
            continue

        if args.mock_llm:
            api_key = "mock-only"  # 只验证链路，不真调模型，也不要求能解密
        else:
            try:
                api_key = decrypt_key(sub["llm_key_enc"])
            except Exception as exc:  # noqa: BLE001
                print(f"  解密失败：{exc}")
                if not args.dry_run:
                    patch_sub(sid, {"last_status": "密钥无法解密，请在站点重新填写 API Key"})
                continue

        base_url = (sub.get("llm_base_url") or "https://api.deepseek.com/v1").strip()
        model = (sub.get("llm_model") or "deepseek-chat").strip()
        max_items = int(sub.get("max_items") or 8)

        seen = load_ledger(sid)
        translate = lambda kw: translate_kw(kw, api_key, base_url, model, args.mock_llm)  # noqa: E731
        srcs = sub.get("sources") if isinstance(sub.get("sources"), list) and sub.get("sources") else None
        if srcs:
            print(f"  检索源：{', '.join(srcs)}")
        restrict = bool(sub.get("restrict_journals"))
        restrict_issns = None
        if restrict:
            global _ISSN_CACHE
            if _ISSN_CACHE is None:
                _ISSN_CACHE = enabled_issns()
            restrict_issns = _ISSN_CACHE or None
            if restrict_issns:
                print(f"  检索范围：只在我接入的 {len(restrict_issns)} 本期刊内")
            else:
                print("  [warn] 勾了「限定期刊」但期刊清单为空，本轮退回全库检索")
        items, skipped = gather(kws, since, seen, translate, srcs, restrict_issns)
        print(f"  命中 {len(items)} 篇（已扣除台账 {len(seen)} 条）")
        if skipped:
            print(f"  无法检索的关键词（词典外且翻译失败）：{', '.join(skipped)}")
        if not items:
            if not args.dry_run:
                note = "今日无新论文" + (f"；跳过词典外关键词 {len(skipped)} 个" if skipped else "")
                patch_sub(sid, {"last_status": note})
            continue
        items = items[:max_items]
        # 先补单位/英文摘要，再交给 AI 写中文解读（摘要补齐能减少「摘要暂缺」）
        fill_missing(items)

        summaries = []
        for it in items:
            try:
                summaries.append(summarize(it, api_key, base_url, model, args.mock_llm))
            except Exception as exc:  # noqa: BLE001
                print(f"  [warn] AI 摘要失败（{it['doi']}）：{exc}")
                summaries.append("摘要暂缺")

        subject = f"关键词速递 · {today.isoformat()} · {len(items)} 篇"
        attachments: list[tuple[str, bytes]] = []
        try:
            attachments = collect_attachments(items, limit=3, max_mb=10.0)
        except Exception as exc:  # noqa: BLE001
            print(f"  [warn] 附件汇总失败：{exc}")
        if attachments:
            print(f"  附 PDF {len(attachments)} 个：" + ", ".join(n for n, _ in attachments))
        attach_dois = {it["doi"].lower() for it in items[:3]} if attachments else set()
        if args.dry_run:
            print(f"  [dry] 会发送 {len(items)} 篇到 {email}")
            for it in items:
                print("    ", it["doi"], it["title"][:60])
            continue

        try:
            send_mail(email, subject,
                      render_html(dict(sub, keywords=kws), items, summaries, attach_dois),
                      attachments)
        except Exception as exc:  # noqa: BLE001
            print(f"  发送失败：{exc}")
            patch_sub(sid, {"last_status": f"发送失败：{type(exc).__name__}"})
            continue

        seen.update(it["doi"].lower() for it in items)
        save_ledger(sid, seen)
        patch_sub(sid, {"last_sent_at": datetime.now(timezone.utc).isoformat(),
                        "last_status": f"已发送 {len(items)} 条" + (f"，附 PDF {len(attachments)} 个" if attachments else "")})
        sent_total += 1
        print(f"  已发送 {len(items)} 条 → {email}" + (f"（含 {len(attachments)} 个 PDF）" if attachments else ""))

    print(f"\n本轮完成：{sent_total} 封")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

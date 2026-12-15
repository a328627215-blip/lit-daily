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
from datetime import date, datetime, time as dtime, timedelta, timezone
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
# 补摘要用：Elsevier 的 XML 接口连摘要一起返回，与有没有全文权限无关
ELS_KEY = os.environ.get("ELSEVIER_API_KEY", "").strip()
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


SEND_TIME_DEFAULT = "08:45"
# 「现在发一封」的请求有效期：超过这个时长的 ping_at 视为过期，不再触发（免得旧请求半夜把信发了）
PING_TTL_HOURS = 12


def parse_send_time(raw) -> dtime:
    """订阅里的 'HH:MM'（北京时间）→ time；非法或空一律退回 08:45。"""
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(raw or ""))
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if 0 <= h <= 23 and 0 <= mi <= 59:
            return dtime(h, mi)
    return dtime(8, 45)


def schedule_state(sub: dict, now: datetime | None = None) -> tuple[bool, str]:
    """这一轮该不该给这条订阅发信：返回（是否到点, 说明）。

    四道路径，按优先级：
    0) 用户在站点点了「现在发一封」（ping_at）→ 立刻发，不受时刻与「今天已发」限制，
       但只认 12 小时内的请求，且必须在最后一次发送之后（防止旧请求反复重发）；
    0.5) auto_send = false（站点上「自动推送」关着）→ 本轮不发。库里默认就是 false，
       即新的/未表态的订阅一律只手动发；要每日自动推，必须在站点上把开关打开。
       这条闸门刻意放在 ping 之后：关掉自动推送不影响「现在发一封」。
    1) 当天已发过（按北京时间比 last_sent_at 的日期）→ 一天最多一封；
    2) 还没到订阅设定的时刻 → 等下一轮（cron 每 15 分钟一轮）。
    到点后不设上限：GitHub 的定时任务会排队（实测曾迟 2 小时），晚到也补发。
    """
    now = now or datetime.now(TZ_CN)
    slot = parse_send_time(sub.get("send_time"))
    sent: datetime | None = None
    stamp = sub.get("last_sent_at")
    if stamp:
        try:
            sent = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if sent.tzinfo is None:
                sent = sent.replace(tzinfo=TZ_CN)
            sent = sent.astimezone(TZ_CN)
        except ValueError:
            sent = None

    ping = sub.get("ping_at")
    if ping:
        try:
            pt = datetime.fromisoformat(str(ping).replace("Z", "+00:00"))
            if pt.tzinfo is None:
                pt = pt.replace(tzinfo=timezone.utc)
            fresh = datetime.now(timezone.utc) - pt.astimezone(timezone.utc) < timedelta(hours=PING_TTL_HOURS)
            if fresh and (sent is None or pt > sent):
                return True, "你点了「现在发一封」，本轮发出"
        except ValueError:
            pass

    # 自动推送开关：关着就这一轮不发（只认「现在发一封」）。用 is False 而不是 not，
    # 老数据/缺列时字段是 None，按「没表态 = 开」处理，免得升级后悄悄停掉别人的订阅。
    if sub.get("auto_send") is False:
        return False, "自动推送已关闭，只在站点点「现在发一封」时才发"

    if sent and sent.date() == now.date():
        return False, f"今天 {sent.strftime('%H:%M')} 已推送过，等明天"
    sched = now.replace(hour=slot.hour, minute=slot.minute, second=0, microsecond=0)
    if now < sched:
        return False, f"未到发送时间（设定 {slot.strftime('%H:%M')}，现在 {now.strftime('%H:%M')}）"
    late = int((now - sched).total_seconds() // 60)
    tail = f" · 已延迟 {late} 分钟，补发" if late >= 30 else ""
    return True, f"发送时间 {slot.strftime('%H:%M')}{tail}"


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
# 回看天数。原来取 3 天，实测太紧：出版商是按批次登记 DOI 的（尤其 in-press 稿件），
# 2026-12-14 这天用「机器学习」在 90 刊里查 3 天窗口得到 0 篇，而 7 天窗口有 18 篇
# 未推送过的文章——于是当天静默不发信，用户只会觉得"坏了"。
# 放宽到 7 天不会重复推送：台账按 DOI 去重，推过的不可能再来一次。
LOOKBACK_DAYS = 7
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
    # 折叠内部空白：「strain  rate」这类手输的双空格会让 AND 复核永远匹配不上
    kw = re.sub(r"\s+", " ", (keyword or "")).strip()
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
        if not DB_KEY:
            raise RuntimeError("未配置云库密钥，直接用快照")
        rows = db("custom_journals?select=issn&enabled=eq.true") or []
        out = [r.get("issn") for r in rows if (r.get("issn") or "").strip()]
    except Exception as exc:  # noqa: BLE001
        print(f"  [warn] 读云库期刊清单失败（{exc}），改用 journals.json 快照")
    if not out:
        snap = load_journal_snapshot()
        out = [j.get("issn") for j in snap
               if j.get("enabled", True) and (j.get("issn") or "").strip()]
    return list(dict.fromkeys(normalize_issn(x) for x in out if normalize_issn(x)))


def fetch_crossref(term: str, since: date, issns: list[str] | None = None,
                   rows: int = PER_KEYWORD, pages: int = 1) -> list[dict]:
    """issns 非空 = 只在这些刊里搜（订阅勾了「限定期刊」）。

    pages > 1 时换成 cursor 深翻页 + 按登记日期倒序。原因有两条：一是回溯检索要
    "把命中的都列出来"，score 排序翻到后面会把长尾截掉；二是 Crossref 的 offset
    上限是 10000 条，只有 cursor 能翻过去。
    """
    base_filter = (
        # from-created-date = DOI 记录首次入库时间；原来的 from-index-date 是"最近被重新索引"，
        # 老论文被重新收割时同样会命中（实测 3 天窗口里混进 2013 年的文章），等于没有时间窗。
        # type:journal-article 挡掉数据集、书章、整本书。
        f"from-created-date:{since.isoformat()},type:journal-article"
    )
    chunks = list(_chunked(issns, ISSN_CHUNK)) if issns else [[]]
    out: list[dict] = []
    for chunk in chunks:
        cursor = "*"
        for _page in range(max(1, pages)):
            params = {
                "query.bibliographic": term,
                "filter": base_filter + "".join(f",issn:{i}" for i in chunk),
                "rows": str(rows),
                "select": "DOI,title,container-title,ISSN,published,issued,abstract,author,URL,type",
                "order": "desc",
            }
            if pages > 1:
                params["sort"] = "created"
                params["cursor"] = cursor
            else:
                params["sort"] = "score"
            if CROSSREF_MAILTO:
                params["mailto"] = CROSSREF_MAILTO
            url = "https://api.crossref.org/works?" + urllib.parse.urlencode(params)
            try:
                msg = _get_json(url).get("message", {}) or {}
            except Exception as exc:  # noqa: BLE001
                print(f"  [warn] Crossref「{term}」失败：{exc}")
                break
            items = msg.get("items") or []
            for it in items:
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
            if pages <= 1 or not items:
                break
            cursor = msg.get("next-cursor") or ""
            if not cursor:
                break
            time.sleep(0.2)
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
                   rows: int = PER_KEYWORD, pages: int = 1) -> list[dict]:
    """pages > 1 时用 cursor 翻页、按发表日期倒序；单页仍按相关度（日常推送的行为不变）。"""
    base_filter = (
        f"from_publication_date:{since.isoformat()},type:article,"
        "primary_location.source.type:journal"
    )
    chunks = list(_chunked(issns, ISSN_CHUNK)) if issns else [[]]
    out: list[dict] = []
    for chunk in chunks:
        cursor = "*"
        for _page in range(max(1, pages)):
            params = {
                "search": term,
                # 只要期刊论文：type:article 挡掉 dataset/book，source.type:journal 挡掉 Zenodo/机构仓库预印本
                "filter": base_filter + (
                    ",primary_location.source.issn:" + "|".join(chunk) if chunk else ""
                ),
                "per-page": str(rows),
            }
            if pages > 1:
                params["sort"] = "publication_date:desc"
                params["cursor"] = cursor
            else:
                params["sort"] = "relevance_score:desc"
            if CROSSREF_MAILTO:
                params["mailto"] = CROSSREF_MAILTO
            if OPENALEX_KEY:
                params["api_key"] = OPENALEX_KEY
            url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
            try:
                data = _get_json(url)
            except Exception as exc:  # noqa: BLE001
                print(f"  [warn] OpenAlex「{term}」失败：{exc}")
                break
            results = data.get("results") or []
            for it in results:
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
            if pages <= 1 or not results:
                break
            cursor = (data.get("meta") or {}).get("next_cursor") or ""
            if not cursor:
                break
            time.sleep(0.2)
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
        hay = re.sub(r"\s+", " ", (item["title"] + " " + item["abstract"]).lower())
        # 每个概念组都必须在标题或摘要里出现（单概念就是一组，等价于原来的 OR）
        if not all(any(re.sub(r"\s+", " ", t.lower()) in hay for t in g) for g in groups):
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
                    if item["abstract"]:
                        item["abstract_src"] = "openalex"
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


# ---------------------------------------------------------------- 补摘要（只搬运真摘要，不编造）
ABSTRACT_S2_BATCH = 50   # Semantic Scholar 批量接口一次最多 500，50 稳一点
ABSTRACT_EPMC_MAX = 6    # Europe PMC 只能逐篇查，限量
ABSTRACT_ELS_MAX = 10    # Elsevier 逐篇查，限量


def _local(tag: str) -> str:
    """去掉 XML 命名空间前缀：{http://...}description -> description。"""
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _s2_abstracts(dois: list[str]) -> dict[str, str]:
    """Semantic Scholar 批量接口，一次问 50 个 DOI。429 就整批放弃，不再重试。"""
    out: dict[str, str] = {}
    for chunk in _chunked(dois, ABSTRACT_S2_BATCH):
        body = json.dumps({"ids": ["DOI:" + d for d in chunk]}).encode()
        req = urllib.request.Request(
            "https://api.semanticscholar.org/graph/v1/paper/batch?fields=abstract",
            data=body, method="POST",
            headers={"Content-Type": "application/json", "User-Agent": UA},
        )
        try:
            recs = json.loads(urllib.request.urlopen(req, timeout=45).read().decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001
            print(f"  [warn] Semantic Scholar 摘要批量失败（{len(chunk)} 篇）：{exc}")
            break
        for doi, rec in zip(chunk, recs or []):
            if isinstance(rec, dict):
                ab = _strip_tags(rec.get("abstract") or "").strip()
                if ab:
                    out[doi] = ab
        time.sleep(0.4)
    return out


def _els_abstract(doi: str) -> str:
    """Elsevier：摘要随 text/xml 一起返回（dc:description），不需要全文权限。"""
    if not ELS_KEY:
        return ""
    import xml.etree.ElementTree as ET  # 只有这里用到，局部导入

    url = ("https://api.elsevier.com/content/article/doi/"
           + urllib.parse.quote(doi, safe="") + "?httpAccept=text/xml")
    req = urllib.request.Request(url, headers={
        "X-ELS-APIKey": ELS_KEY, "Accept": "text/xml", "User-Agent": UA})
    try:
        raw = urllib.request.urlopen(req, timeout=40).read()
    except Exception as exc:  # noqa: BLE001
        print(f"  [warn] Elsevier 取摘要失败 {doi}：{exc}")
        return ""
    try:
        root = ET.fromstring(raw)
    except Exception:  # noqa: BLE001
        return ""
    # 1) coredata 里的 dc:description 就是官方摘要
    for el in root.iter():
        if _local(el.tag) == "description":
            txt = _strip_tags(" ".join("".join(el.itertext()).split())).strip()
            if len(txt) > 80:
                return txt
    # 2) 退回全文里的 ce:abstract（有全文权限时才有）
    for el in root.iter():
        if _local(el.tag) == "abstract":
            parts = []
            for p in el.iter():
                if _local(p.tag) in ("para", "simple-para"):
                    txt = _strip_tags(" ".join("".join(p.itertext()).split())).strip()
                    if txt:
                        parts.append(txt)
            joined = " ".join(parts).strip()
            if len(joined) > 80:
                return joined
    return ""


def _epmc_abstracts(dois: list[str]) -> dict[str, str]:
    """Europe PMC：覆盖生物医学强、工程弱，但免费且不需要密钥。"""
    out: dict[str, str] = {}
    for doi in dois[:ABSTRACT_EPMC_MAX]:
        q = urllib.parse.quote(f'DOI:"{doi}"')
        url = ("https://www.ebi.ac.uk/europepmc/webservices/rest/search"
               f"?query={q}&resultType=core&format=json&pageSize=1")
        try:
            recs = _get_json(url, timeout=25).get("resultList", {}).get("result", []) or []
            txt = _strip_tags((recs[0] or {}).get("abstractText") or "").strip()
            if txt:
                out[doi.lower()] = txt
        except Exception:  # noqa: BLE001
            continue
        time.sleep(0.2)
    return out


def _local_abstracts() -> dict[str, str]:
    """读本机预生成的 abstracts.json（今天那份 release 里）。

    为什么要有这一层：Elsevier 的全文/摘要按**请求来源网络**判权，云端 runner 一律 403，
    Semantic Scholar 对机房 IP 动不动 429。本机（住宅网）这两个都通，所以摘要在本机取、
    随附件包一起上云，云端只负责拼进邮件。
    """
    if not (ATTACH_TOKEN and ATTACH_REPO):
        return {}
    try:
        tag = biz_today().isoformat()
        rel = _gh_json(f"https://api.github.com/repos/{ATTACH_REPO}/releases/tags/{tag}")
        assets = {a["name"]: a for a in rel.get("assets") or []}
        obj = assets.get("abstracts.json")
        if not obj:
            return {}
        data = json.loads(_gh_download(obj["url"]).decode("utf-8", "replace") or "{}")
        got = {k.lower(): v for k, v in (data.get("items") or {}).items() if isinstance(v, str) and v.strip()}
        print(f"  本机摘要包：{len(got)} 篇")
        return got
    except Exception as exc:  # noqa: BLE001
        print(f"  [warn] 读本机摘要包失败：{exc}")
        return {}


def _local_fulltexts() -> dict[str, str]:
    """读本机预生成的 fulltexts.json（今天那份 release 里）：无摘要论文的全文 XML 节选。

    同样只能本机取：云端 runner 打 Elsevier 全文接口一律 403。本机在出 PDF 时顺带留一份，
    再给缺摘要的论文补最多几篇（见 stage_pdfs.FULLTEXT_MAX_PER_RUN），云端据此写解读。
    """
    if not (ATTACH_TOKEN and ATTACH_REPO):
        return {}
    try:
        tag = biz_today().isoformat()
        rel = _gh_json(f"https://api.github.com/repos/{ATTACH_REPO}/releases/tags/{tag}")
        assets = {a["name"]: a for a in rel.get("assets") or []}
        obj = assets.get("fulltexts.json")
        if not obj:
            return {}
        data = json.loads(_gh_download(obj["url"]).decode("utf-8", "replace") or "{}")
        got = {k.lower(): v for k, v in (data.get("items") or {}).items() if isinstance(v, str) and v.strip()}
        print(f"  本机全文节选包：{len(got)} 篇")
        return got
    except Exception as exc:  # noqa: BLE001
        print(f"  [warn] 读本机全文节选包失败：{exc}")
        return {}


def attach_local_fulltexts(items: list[dict]) -> None:
    """给仍缺摘要的条目挂上本机全文节选（有则用，没有就走标题推测）。"""
    if not any(not (it.get("abstract") or "").strip() for it in items):
        return
    got = _local_fulltexts()
    if not got:
        return
    n = 0
    for it in items:
        if (it.get("abstract") or "").strip():
            continue
        txt = got.get(it["doi"].lower())
        if txt:
            it["fulltext"] = txt
            it["summary_src"] = "fulltext"
            n += 1
    print(f"  全文节选可用：{n} 篇（缺摘要条目将基于原文写解读）")


def fill_abstracts(items: list[dict], els_cap: int = ABSTRACT_ELS_MAX) -> None:
    """把「摘要为空」的条目尽量补成真实摘要，四处来源依次尝试。

    顺序按可靠性/成本排：本机摘要包（最准，免费）→ Semantic Scholar 批量（一次 50 个）
    → Elsevier XML（准但逐篇、且云端常 403）→ Europe PMC（免费兜底）。
    四处都补不上时，交给 summarize() 用标题做推测性导读并标注〔据标题推测〕。
    """
    todo = [it for it in items if not (it.get("abstract") or "").strip()]
    if not todo:
        return
    n0 = len(todo)

    got = _local_abstracts()
    for it in todo:
        ab = got.get(it["doi"].lower())
        if ab:
            it["abstract"], it["abstract_src"] = ab, "local"

    todo = [it for it in todo if not it.get("abstract")]
    if todo:
        got = _s2_abstracts([it["doi"].lower() for it in todo])
        for it in todo:
            ab = got.get(it["doi"].lower())
            if ab:
                it["abstract"], it["abstract_src"] = ab, "s2"

    todo = [it for it in todo if not it.get("abstract")]
    els = [it for it in todo if it["doi"].lower().startswith("10.1016/")][:max(0, els_cap)]
    for i, it in enumerate(els):
        ab = _els_abstract(it["doi"])
        if ab:
            it["abstract"], it["abstract_src"] = ab, "elsevier"
            continue
        # 第一篇就失败通常不是网络抖动，而是整个来源被拒（云端 403），后面的别再打
        if i == 0 and not ab:
            print("  [info] Elsevier 摘要不可用，本轮跳过该来源")
            break

    todo = [it for it in todo if not it.get("abstract")]
    if todo:
        got = _epmc_abstracts([it["doi"].lower() for it in todo])
        for it in todo:
            ab = got.get(it["doi"].lower())
            if ab:
                it["abstract"], it["abstract_src"] = ab, "epmc"

    left = sum(1 for it in items if not (it.get("abstract") or "").strip())
    print(f"  摘要补齐：原缺 {n0} 篇 → 仍缺 {left} 篇")


# ---------------------------------------------------------------- AI 摘要
SUMMARY_PROMPT = (
    "你是土木/材料/力学方向的科研助理。基于给出的论文标题和英文摘要，写中文解读。"
    "只输出下面这样的纯文本，不要 markdown 标题、不要客套话：\n"
    "摘要：<问题→方法→发现，发现里必须带原文的具体数值或量级；原文没有数值就写清结论>\n"
    "创新点：<一句话>\n"
    "边界：<一句有原文依据的限定；原文没讨论就写「论文未讨论外推条件」>\n"
    "总长度不超过 240 字。"
)

# 没有摘要时：只让模型依据标题做「推测性导读」，明确标注，且禁止编造数值/结论
TITLE_ONLY_PROMPT = (
    "你是土木/材料/力学方向的科研助理。这篇论文出版方没有提供摘要，"
    "只能依据标题、期刊和发表日期做推测性导读。"
    "严禁编造任何具体数值、实验结论、材料牌号或性能提升，只写标题能看出的研究对象与方法类别。"
    "只输出下面这样的纯文本，不要 markdown 标题、不要客套话：\n"
    "摘要：<依据标题推测这篇在研究什么、可能采用哪类方法，60 字以内，不写结果>\n"
    "创新点：<标题里体现的研究切入点，一句话>\n"
    "边界：<只写「据标题推测，未见原文，结论以出版页为准」>\n"
    "最后单独一行写：〔据标题推测〕"
)

# 没摘要但有全文节选时：让模型读原文节选写解读，禁止编造节选外内容
FULLTEXT_PROMPT = (
    "你是土木/材料/力学方向的科研助理。这篇论文出版方没有提供摘要，"
    "下面给出论文全文节选，请严格基于节选内容写中文解读，不得编造节选中没有的数值或结论。"
    "只输出下面这样的纯文本，不要 markdown 标题、不要客套话：\n"
    "摘要：<问题→方法→发现，发现须带节选中的具体数值或量级；节选没写数值就写清结论>\n"
    "创新点：<一句话，须能在节选中找到依据>\n"
    "边界：<一句有节选依据的限定；节选没讨论就写「节选未讨论外推条件」>\n"
    "总长度不超过 240 字。最后单独一行写：〔据全文节选〕"
)


def summarize(item: dict, api_key: str, base_url: str, model: str, mock: bool) -> str:
    if mock:
        return "摘要：这是 mock 环境的占位解读，用于验证链路。\n创新点：mock。\n边界：论文未讨论外推条件。"
    if item.get("abstract"):
        system = SUMMARY_PROMPT
        user = (
            f"标题：{item['title']}\n期刊：{item['journal']}\n日期：{item['date']}\n"
            f"英文摘要：{item['abstract'][:2600]}\n"
        )
    elif (item.get("fulltext") or "").strip():
        # 有原文节选：读原文写，事实须来自节选，明确标注〔据全文节选〕
        system = FULLTEXT_PROMPT
        user = (
            f"标题：{item['title']}\n期刊：{item['journal']}\n日期：{item['date']}\n"
            f"全文节选：\n{item['fulltext'][:9000]}\n"
        )
    else:
        # 用户要求：没摘要的也让 AI 生成一个；但只据标题推测，并强制打标、禁止编造结果
        system = TITLE_ONLY_PROMPT
        user = (
            f"标题：{item['title']}\n期刊：{item['journal']}\n日期：{item['date']}\n"
            "（原文摘要缺失：以上为全部已知信息，请按要求做推测性导读）\n"
        )
    body = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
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
# ---------------------------------------------------------------- 期刊评价（IF / 分区）
# 中国读者判断「这篇值不值得点开」第一眼看的就是分区和影响因子，所以随每篇一起给。
# 数据不联网取：tools/journal_metrics_refresh.py 按 ISSN 预生成 journal_metrics.json，
# 分区取中科院 2025 升级版大类，IF 取 JCR 2025；表不存在时静默降级（不显示，不影响发信）。
METRICS_PATH = Path(__file__).with_name("journal_metrics.json")
_METRICS: dict | None = None
_METRICS_BY_NAME: dict | None = None
# 分区配色：1 区红、2 区橙、3 区蓝、4 区灰——和国内科研界习惯一致
_ZONE_STYLE = {1: ("#b91c1c", "#fee2e2"), 2: ("#b45309", "#fef3c7"),
               3: ("#1d4ed8", "#dbeafe"), 4: ("#4b5563", "#f3f4f6")}


def _metrics_index() -> tuple[dict, dict]:
    global _METRICS, _METRICS_BY_NAME
    if _METRICS is None:
        try:
            raw = json.loads(METRICS_PATH.read_text("utf-8")).get("journals", {})
        except Exception as exc:  # noqa: BLE001
            print(f"  [warn] 期刊指标表读取失败（邮件不带分区与 IF）：{exc}")
            raw = {}
        _METRICS = {normalize_issn(k): v for k, v in raw.items()}
        _METRICS_BY_NAME = {}
        for issn, rec in _METRICS.items():
            key = re.sub(r"[^a-z0-9]+", "", (rec.get("name") or "").lower())
            if key:
                _METRICS_BY_NAME.setdefault(key, issn)
    return _METRICS, _METRICS_BY_NAME


def journal_metrics(item: dict) -> dict | None:
    """先按 ISSN 精确匹配（Crossref 原样给），再按刊名归一化兜底。"""
    by_issn, by_name = _metrics_index()
    for raw in item.get("issns") or []:
        rec = by_issn.get(normalize_issn(raw))
        if rec:
            return rec
    key = re.sub(r"[^a-z0-9]+", "", (item.get("journal") or "").lower())
    issn = by_name.get(key) if by_name else None
    return by_issn.get(issn) if issn else None


def metric_pills(item: dict) -> str:
    """「中科院 1 区 Top」「IF 14.4 · Q1」两枚小标签；查不到刊就返回空串。"""
    m = journal_metrics(item)
    if not m:
        return ""
    out: list[str] = []
    zone = m.get("cas_zone")
    if zone:
        fg, bg = _ZONE_STYLE.get(zone, _ZONE_STYLE[4])
        top = " Top" if m.get("cas_top") else ""
        out.append(
            f'<span style="display:inline-block;margin-left:6px;padding:0 5px;border-radius:3px;'
            f'background:{bg};color:{fg};font-size:10px;font-weight:600">中科院 {zone} 区{top}</span>'
        )
    iff = m.get("if")
    if iff:
        q = f' · {m.get("jcr_q")}' if m.get("jcr_q") else ""
        out.append(
            f'<span style="display:inline-block;margin-left:4px;padding:0 5px;border-radius:3px;'
            f'background:#eef2ff;color:#3730a3;font-size:10px;font-weight:600">IF {iff:g}{q}</span>'
        )
    return "".join(out)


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
            f'{html.escape(it["journal"])}{metric_pills(it)} ｜ {html.escape(it["date"]) or "日期未知"} ｜ '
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
        '分区取中科院 2025 大类分区，IF 取 JCR 2025，均按 ISSN 匹配本刊。'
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


def render_empty(sub: dict, since: date) -> str:
    """空结果也要发一封：它是"链路还活着"的信号灯，否则用户无法区分没新论文和坏了。"""
    kws = sub.get("keywords") or []
    scope = "仅限你接入的期刊" if sub.get("restrict_journals") else "全部文献库"
    unsub = site_url("unsubscribe.html", id=sub["id"], t=sub.get("unsubscribe_token") or "")
    return (
        '<div style="font-family:-apple-system,\'Segoe UI\',\'PingFang SC\',sans-serif;'
        'max-width:560px;margin:0 auto;padding:24px 20px;color:#1f2937">'
        '<h2 style="margin:0 0 12px;font-size:18px">今天没有新论文</h2>'
        f'<p style="font-size:14px;line-height:1.85;color:#374151">关键词「{html.escape("、".join(kws) or "（空）")}」'
        f'在 {since.isoformat()} 起的 {LOOKBACK_DAYS} 天窗口、{scope}范围内，'
        '没有找到还没推送过的文章。</p>'
        '<p style="font-size:13px;line-height:1.85;color:#6b7280">'
        '这封空信是故意发的：收到它就说明检索链路正常，只是当天确实没有新的 DOI 登记。'
        '出版商按批次登记，遇到期刊集中上线的前后几天，出现空窗是正常的——'
        '换到 7 天窗口后这种空信会明显变少。</p>'
        '<div style="margin:16px 0 0;padding:12px 14px;background:#f8fafc;'
        'border-left:3px solid #c7d2fe;font-size:13px;line-height:1.9;color:#374151">'
        '<b>想让命中变多，按这个顺序试：</b><br>'
        '① <b>缺同义词</b>：多条关键词之间是「并集去重」，把 UHPC、ultra-high performance concrete '
        '各加一条，比写成一条更稳；<br>'
        '② <b>AND 太狠</b>：用 + 连接的两个概念要求同时出现在标题或摘要里，去掉一个通常立刻有结果；<br>'
        '③ <b>范围太窄</b>：如果勾了「只在我接入的期刊里搜」，先取消，确认是不是期刊范围的问题；<br>'
        '④ <b>中文词没翻出来</b>：词典外的中文词会调用你的 AI 额度翻译，失败就整条跳过——'
        '换英文或更常见的说法。</div>'
        '<div style="margin-top:22px;padding-top:14px;border-top:1px solid #e5e7eb;font-size:11.5px;color:#9ca3af">'
        f'不想再收：<a href="{html.escape(unsub)}" style="color:#9ca3af">一键退订</a>'
        f'　·　更多文献：<a href="{html.escape(site_url("index.html"))}" style="color:#9ca3af">文献在线</a></div>'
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
    # 静默为空最难查：清单有货却一篇都对不上，多半是附件包按旧关键词生成的（改词后没重跑本机预热）。
    if not out:
        print(f"  [warn] 附件清单有 {len(idx)} 篇，但都不在本轮 {len(items)} 篇里"
              f"（多半是附件包按旧关键词生成，需在本机重跑 stage_pdfs）")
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


# ---------------------------------------------------------------- 回溯检索（--query）
# 日常推送回答"过去 3 天新出了什么"；回溯检索回答"给定关键词，这批刊里到底有哪些文章"。
# 两者共用同一套检索词表（ZH_MAP）与 ISSN 白名单，但这里不做台账去重、不发信、不写库，
# 只把命中的文章摊成一份可筛选的清单（xlsx + csv）。
RETRO_CR_ROWS = 500    # Crossref 单页上限 1000；取 500 是因为失败重翻时代价更小
RETRO_OA_ROWS = 200    # OpenAlex per-page 的硬上限就是 200
RETRO_MAX_PAGES = 6
RETRO_FILL_MAX = 400   # 补单位/摘要最多做多少篇，几千条时不要逐条追


def load_journal_snapshot() -> list[dict]:
    """仓库里那份 journals.json 快照（90 本刊的 ISSN / 名称 / 分档）。

    不能只按 cwd 找：从 tools/ 里直接跑脚本时 cwd 是 tools/，Actions 里 cwd 是仓库根，
    两种都要能取到，所以按 脚本目录 → 上级 → 仓库根 依次找。
    """
    here = Path(__file__).resolve().parent
    roots = [Path.cwd(), here, here.parent, here.parent.parent]
    seen: set[Path] = set()
    for root in roots:
        for rel in ("literature-online/journals.json", "journals.json"):
            p = (root / rel)
            if p in seen:
                continue
            seen.add(p)
            if not p.exists():
                continue
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                js = d.get("journals") if isinstance(d, dict) else d
                if isinstance(js, list) and js:
                    return js
            except Exception:  # noqa: BLE001
                continue
    return []


def resolve_journals(spec: str) -> tuple[list[str], list[str], list[str]]:
    """把 --journals 的写法解析成 ISSN 列表。

    三种写法可以混用，用逗号/顿号隔开：
      - ISSN：0950-0618 或 09500618
      - 刊名片段：cement、composites（不区分大小写，命中几本就算几本）
      - 分档：P0 / P1 / P2
    返回 (ISSN 列表, 命中的刊名, 没匹配上的 token)。
    """
    js = load_journal_snapshot()
    issns: list[str] = []
    names: list[str] = []
    miss: list[str] = []
    for raw in re.split(r"[,，;；、]", spec or ""):
        tok = raw.strip()
        if not tok:
            continue
        if re.fullmatch(r"\d{4}-?\d{3}[\dXx]", tok):
            issns.append(normalize_issn(tok))
            continue
        if tok.upper() in ("P0", "P1", "P2"):
            hit = [j for j in js if (j.get("priority") or "").upper() == tok.upper()
                   and j.get("enabled", True)]
            for j in hit:
                issns.append(normalize_issn(j.get("issn") or ""))
                names.append(j.get("title") or "")
            if not hit:
                miss.append(tok)
            continue
        low = tok.lower()
        hit = [j for j in js if j.get("enabled", True) and low in (j.get("title") or "").lower()]
        if hit:
            for j in hit:
                issns.append(normalize_issn(j.get("issn") or ""))
                names.append(j.get("title") or "")
        else:
            miss.append(tok)
    return ([i for i in dict.fromkeys(issns) if i],
            [n for n in dict.fromkeys(names) if n],
            miss)


def _merge_retro(pool: dict[str, dict], item: dict, gi: int) -> None:
    """同一 DOI 在多个源/多个检索词里出现时合并成一条，保留信息量最大的那个版本。

    Crossref 常常没有摘要、OpenAlex 有；OpenAlex 的单位比 Crossref 全。谁长用谁的。
    """
    key = item["doi"].lower()
    cur = pool.get(key)
    if cur is None:
        item = dict(item)
        item["hit_groups"] = {gi}
        item["sources"] = {item.get("source") or ""}
        pool[key] = item
        return
    cur["hit_groups"].add(gi)
    cur["sources"].add(item.get("source") or "")
    if len(item.get("abstract") or "") > len(cur.get("abstract") or ""):
        cur["abstract"] = item["abstract"]
    for f in ("affil", "journal", "date"):
        if not cur.get(f) and item.get(f):
            cur[f] = item[f]
    if len(item.get("authors") or []) > len(cur.get("authors") or []):
        cur["authors"] = item["authors"]
    if len(item.get("title") or "") > len(cur.get("title") or ""):
        cur["title"] = item["title"]


def retro_search(keyword: str, since: date, issns: list[str] | None,
                 sources=("crossref", "openalex"), pages: int = RETRO_MAX_PAGES,
                 translate=None, terms_per_concept: int = 2) -> dict:
    """回溯检索：把所有命中概念的论文都捞回来，不截断、不按天数窗口。

    检索策略和日常推送一致（每个概念都必须在标题或摘要里出现），区别只是翻页取全
    和按 DOI 合并多源结果。
    """
    groups = term_groups(keyword, translate)
    if not groups:
        raise ValueError(f"关键词「{keyword}」无法转成检索词（不在词典里，且翻译不可用）")
    use = list(sources or ("crossref", "openalex"))
    allow = set(issns or [])
    pool: dict[str, dict] = {}
    raw = {"Crossref": 0, "OpenAlex": 0}
    plan = [(gi, t) for gi, g in enumerate(groups) for t in g[:terms_per_concept]]
    print(f"  检索词 {len(plan)} 个 × 源 {len(use)} 个 × 每词最多 {pages} 页")
    for gi, term in plan:
        for src in use:
            if src == "crossref":
                batch = fetch_crossref(term, since, issns, rows=RETRO_CR_ROWS, pages=pages)
            else:
                batch = fetch_openalex(term, since, issns, rows=RETRO_OA_ROWS, pages=pages)
            raw["Crossref" if src == "crossref" else "OpenAlex"] += len(batch)
            for it in batch:
                _merge_retro(pool, it, gi)
            print(f"    [{src:8s}] {term:36s} → {len(batch):5d} 条（累计候选 {len(pool)}）")
            time.sleep(0.25)

    items: list[dict] = []
    drop_issn = drop_text = 0
    for it in pool.values():
        if allow and not (allow & set(it.get("issns") or [])):
            drop_issn += 1
            continue
        hay = ((it.get("title") or "") + " " + (it.get("abstract") or "")).lower()
        matched = []
        ok = True
        for g in groups:
            m = [t for t in g if t.lower() in hay]
            if not m:
                ok = False
                break
            matched.append(m[0])
        if not ok:
            drop_text += 1
            continue
        it["hit_terms"] = matched
        it["sources"] = sorted(x for x in it.get("sources", set()) if x)
        items.append(it)

    items.sort(key=lambda x: (x.get("date") or "", x.get("journal") or ""), reverse=True)
    return {"items": items, "candidates": len(pool), "raw": raw,
            "drop_issn": drop_issn, "drop_text": drop_text}


def write_retro_report(items: list[dict], meta: dict, out_base: Path) -> tuple[Path, Path]:
    """写 xlsx（主表 + 查询说明）和 csv。csv 用 utf-8-sig，Excel 双击打开不乱码。"""
    import csv as _csv

    out_base.parent.mkdir(parents=True, exist_ok=True)
    xlsx = out_base.with_suffix(".xlsx")
    csvp = out_base.with_suffix(".csv")
    cols = ["序号", "标题", "期刊", "发表日期", "DOI", "作者", "单位", "命中检索词", "来源", "英文摘要"]

    rows = []
    for i, it in enumerate(items, 1):
        affil = " ".join((it.get("affil") or "").split())
        rows.append([
            i,
            it.get("title") or "",
            it.get("journal") or "",
            it.get("date") or "",
            it.get("doi") or "",
            "；".join(it.get("authors") or []),
            affil,
            " / ".join(it.get("hit_terms") or []),
            "+".join(it.get("sources") or []),
            (it.get("abstract") or "").replace("\n", " "),
        ])

    with csvp.open("w", encoding="utf-8-sig", newline="") as fh:
        w = _csv.writer(fh)
        w.writerow(cols)
        w.writerows(rows)

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "文献清单"
    head_fill = PatternFill("solid", fgColor="1F4E79")
    for c, name in enumerate(cols, 1):
        cell = ws.cell(row=1, column=c, value=name)
        cell.font = Font(bold=True, color="FFFFFF", size=10)
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
    for r, row in enumerate(rows, 2):
        for c, v in enumerate(row, 1):
            cell = ws.cell(row=r, column=c, value=v)
            cell.alignment = Alignment(vertical="top", wrap_text=c in (2, 6, 7, 10))
            cell.font = Font(size=9)
    widths = [6, 62, 30, 12, 32, 30, 38, 20, 15, 80]
    for c, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(c)].width = w
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{max(1, len(rows) + 1)}"
    ws.row_dimensions[1].height = 22

    # 第二张表：这次查了什么、丢了多少
    info = wb.create_sheet("查询说明")
    kv = [
        ("关键词", meta.get("keyword", "")),
        ("检索词", " / ".join(meta.get("terms_flat") or [])),
        ("期刊范围", meta.get("journals", "")),
        ("时间窗口", f"{meta.get('since')} → {meta.get('until')}（{meta.get('days')} 天）"),
        ("数据源", meta.get("sources", "")),
        ("每个检索词翻页上限", str(meta.get("pages"))),
        ("原始候选（去重前累计）", f"Crossref {meta.get('raw_cr', 0)} 条 / OpenAlex {meta.get('raw_oa', 0)} 条"),
        ("按 DOI 去重后候选", str(meta.get("candidates", 0))),
        ("ISSN 白名单外剔除", str(meta.get("drop_issn", 0))),
        ("关键词未全命中剔除", str(meta.get("drop_text", 0))),
        ("最终命中", str(len(items))),
        ("生成时间", meta.get("generated", "")),
    ]
    for r, (k, v) in enumerate(kv, 1):
        info.cell(row=r, column=1, value=k).font = Font(bold=True, size=10)
        info.cell(row=r, column=2, value=v).font = Font(size=10)
    info.column_dimensions["A"].width = 24
    info.column_dimensions["B"].width = 90
    info.cell(row=len(kv) + 2, column=1, value="按期刊分布").font = Font(bold=True, size=10)
    for i, (jn, n) in enumerate(meta.get("by_journal") or [], 1):
        info.cell(row=len(kv) + 2 + i, column=1, value=jn).font = Font(size=9)
        info.cell(row=len(kv) + 2 + i, column=2, value=n).font = Font(size=9)

    wb.save(xlsx)
    return xlsx, csvp


def run_query(args) -> int:
    kws = (args.keywords or "").strip()
    if not kws:
        print('--query 模式必须给 --keywords，例如：--keywords "超材料" --days 365')
        return 2
    if args.journals and args.journals.strip() and args.journals.strip().lower() != "all":
        issns, names, miss = resolve_journals(args.journals)
        if miss:
            print(f"  [warn] 没匹配到期刊的写法：{', '.join(miss)}")
        if not issns:
            print("--journals 没匹配到任何期刊，中止")
            return 2
        jdesc = f"{len(names)} 本刊（{len(issns)} 个 ISSN）：{', '.join(names[:6])}" + \
                ("…" if len(names) > 6 else "")
    else:
        issns = enabled_issns()
        jdesc = f"全部启用期刊（{len(issns)} 个 ISSN）"

    today = biz_today()
    if args.from_date:
        since = date.fromisoformat(args.from_date)
    else:
        since = today - timedelta(days=max(1, args.days))
    if since >= today:
        print(f"--from-date {since} 必须早于今天 {today}")
        return 2

    print("=== 回溯检索 ===")
    src_arg = (args.sources or "both").strip().lower()
    if src_arg in ("both", ""):
        sources = ("crossref", "openalex")
    elif src_arg in ("crossref", "cr"):
        sources = ("crossref",)
    elif src_arg in ("openalex", "oa"):
        sources = ("openalex",)
    else:
        print(f"--sources 只认 both / crossref / openalex，收到 {args.sources}")
        return 2
    print(f"  关键词：{kws}")
    print(f"  期刊：  {jdesc}")
    print(f"  时间：  {since} → {today}（{(today - since).days} 天）")
    print(f"  数据源：" + " + ".join("Crossref" if s == "crossref" else "OpenAlex" for s in sources))

    t0 = time.time()
    try:
        res = retro_search(kws, since, issns, sources=sources, pages=max(1, args.pages))
    except ValueError as exc:
        print(f"  {exc}")
        return 2
    items = res["items"]
    print(f"\n  候选 {res['candidates']} 篇 → 白名单外 {res['drop_issn']}、"
          f"未全命中 {res['drop_text']} → 命中 {len(items)} 篇"
          f"（{time.time() - t0:.0f}s）")
    for name, n in res["raw"].items():
        if n == 0:
            print(f"  [warn] {name} 本轮 0 条：可能被限流（OpenAlex 无 key 时按 IP 扣额度），"
                  f"可加 --sources crossref 跳过")

    if args.limit and len(items) > args.limit:
        print(f"  --limit {args.limit}：只保留前 {args.limit} 篇")
        items = items[:args.limit]

    if items and not args.no_fill:
        todo = items[:RETRO_FILL_MAX]
        print(f"  补全单位/缺失摘要（{len(todo)} 篇）…")
        try:
            fill_missing(todo)
        except Exception as exc:  # noqa: BLE001
            print(f"  [warn] 补全失败：{exc}")

    by_journal: dict[str, int] = {}
    by_year: dict[str, int] = {}
    for it in items:
        by_journal[it.get("journal") or "(未知期刊)"] = by_journal.get(it.get("journal") or "(未知期刊)", 0) + 1
        y = (it.get("date") or "")[:4] or "(无日期)"
        by_year[y] = by_year.get(y, 0) + 1
    top_j = sorted(by_journal.items(), key=lambda x: -x[1])[:10]

    groups = term_groups(kws) or []
    meta = {
        "keyword": kws,
        "terms_flat": [t for g in groups for t in g],
        "journals": jdesc,
        "since": since.isoformat(), "until": today.isoformat(),
        "days": (today - since).days,
        "sources": "Crossref + OpenAlex",
        "pages": args.pages,
        "raw_cr": res["raw"]["Crossref"], "raw_oa": res["raw"]["OpenAlex"],
        "candidates": res["candidates"],
        "drop_issn": res["drop_issn"], "drop_text": res["drop_text"],
        "by_journal": top_j,
        "generated": datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M"),
    }
    out_base = Path(args.out) if args.out else (
        Path(__file__).resolve().parent.parent / "output" / "retro" /
        f"{re.sub(r'[^0-9A-Za-z一-龥]+', '-', kws)}_{since.isoformat()}_{today.isoformat()}"
    )
    xlsx, csvp = write_retro_report(items, meta, out_base)

    print(f"\n  年份分布：{'  '.join(f'{y} {n} 篇' for y, n in sorted(by_year.items(), reverse=True))}")
    print("  期刊分布 top10：" + "；".join(f"{j} {n}" for j, n in top_j))
    print(f"\n  清单：{xlsx}")
    print(f"  CSV ：{csvp}")
    if items:
        print("\n  前 10 条：")
        for i, it in enumerate(items[:10], 1):
            print(f"   {i:2d}. {it['date']}  {(it['journal'] or '')[:28]:28s}  {it['title'][:70]}")
    return 0


# ---------------------------------------------------------------- 主流程
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="按订阅者关键词推送论文（云库 + 订阅者自带 AI 额度）")
    ap.add_argument("--dry-run", action="store_true", help="不发信、不写库，只打印计划")
    ap.add_argument("--mock-llm", action="store_true", help="不调模型，用占位摘要验证链路")
    ap.add_argument("--only", default="", help="只处理指定订阅 id")
    ap.add_argument("--max-subs", type=int, default=MAX_SUBS)
    ap.add_argument("--confirm-only", action="store_true", help="只发确认信，不做内容推送")
    ap.add_argument("--force", action="store_true",
                    help="忽略发送时间与「今天已发」判定，立即推送（排障用，可能重复发）")
    ap.add_argument("--to", default="",
                    help="预览发送：把这一轮结果发到该地址，不改订阅、不写台账、跳过确认与时间闸门")
    ap.add_argument("--stats-only", action="store_true",
                    help="只统计命中与摘要覆盖率，不发信不写库")
    # ---- 回溯检索（不发信、不写库，只出清单） ----
    ap.add_argument("--query", action="store_true", help="回溯检索模式：给定关键词出清单，不发邮件")
    ap.add_argument("--keywords", default="", help="检索关键词；AND 用 + 连接，如 混凝土 + 冲击")
    ap.add_argument("--journals", default="", help="限定期刊：刊名片段/ISSN/P0-P2，逗号分隔；留空或 all = 全部启用刊")
    ap.add_argument("--days", type=int, default=90, help="回溯天数（默认 90）")
    ap.add_argument("--from-date", default="", help="起始日期 YYYY-MM-DD，给了就忽略 --days")
    ap.add_argument("--pages", type=int, default=RETRO_MAX_PAGES, help="每个检索词最多翻几页")
    ap.add_argument("--limit", type=int, default=0, help="只保留前 N 条（0 = 不限）")
    ap.add_argument("--no-fill", action="store_true", help="跳过单位/摘要补全，跑得更快")
    ap.add_argument("--sources", default="both", help="数据源：both（默认）/ crossref / openalex")
    ap.add_argument("--out", default="", help="输出文件前缀（不含扩展名）")
    args = ap.parse_args(argv)

    if args.query:
        return run_query(args)

    if not DB_KEY:
        print("缺少 WB_DB_KEY（站点 publishableKey）")
        return 2
    if not args.dry_run and not args.stats_only and not (SMTP_HOST and SMTP_USER and SMTP_PASS):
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
        # 预览模式：把结果发到 --to 指定地址。不改订阅、不写台账、跳过确认与时间闸门，
        # 也不会把 DOI 记成「已发」，所以不会影响正常的每日推送。
        test_to = (getattr(args, "to", "") or "").strip()
        target = test_to or email

        def _save(_kv, _sid=sid) -> None:
            if not test_to:
                patch_sub(_sid, _kv)

        print(f"\n--- {email} ({sid}) 关键词 {len(kws)} 个" + (f" → 预览发到 {target}" if test_to else ""))

        if not sub.get("unsubscribe_token"):
            token = base64.urlsafe_b64encode(os.urandom(12)).decode().rstrip("=")
            sub["unsubscribe_token"] = token
            if not args.dry_run:
                _save({"unsubscribe_token": token})

        if not sub.get("confirmed") and not test_to:
            if sub.get("confirm_sent_at"):
                print("  待确认（确认信已发过），本轮跳过")
                continue
            token = sub.get("confirm_token") or base64.urlsafe_b64encode(os.urandom(12)).decode().rstrip("=")
            sub["confirm_token"] = token
            if args.dry_run:
                print(f"  [dry] 会发确认信到 {email}")
            else:
                send_mail(email, "确认订阅 · 文献在线关键词推送", render_confirm(sub))
                _save({"confirm_token": token, "confirm_sent_at": datetime.now(timezone.utc).isoformat(),
                       "last_status": "待确认：确认信已发送"})
                print("  已发确认信")
            continue

        if not sub.get("enabled") and not test_to:
            print("  已确认但未勾选「启用」，跳过推送")
            continue

        if args.confirm_only:
            continue

        if sub.get("frequency") == "weekly" and today.weekday() != 0 and not test_to:
            print("  每周一推送，今天不是周一，跳过")
            continue

        # 按订阅自己的发送时刻发信（cron 每 15 分钟一轮，这里决定这轮是否轮到它）
        due, why = schedule_state(sub)
        print(f"  {why}")
        if not due and not (args.force or test_to or args.stats_only):
            continue

        if not sub.get("llm_key_enc"):
            print("  未配置 AI 额度，跳过")
            if not args.dry_run:
                _save({"last_status": "未配置 AI 额度，未发送", "ping_at": None})
            continue

        if not kws:
            print("  无关键词，跳过")
            if not args.dry_run:
                _save({"last_status": "无关键词，未发送", "ping_at": None})
            continue

        if args.mock_llm:
            api_key = "mock-only"  # 只验证链路，不真调模型，也不要求能解密
        else:
            try:
                api_key = decrypt_key(sub["llm_key_enc"])
            except Exception as exc:  # noqa: BLE001
                print(f"  解密失败：{exc}")
                if not args.dry_run:
                    _save({"last_status": "密钥无法解密，请在站点重新填写 API Key"})
                continue

        base_url = (sub.get("llm_base_url") or "https://api.deepseek.com/v1").strip()
        model = (sub.get("llm_model") or "deepseek-chat").strip()
        max_items = int(sub.get("max_items") or 8)

        # 预览模式不扣台账：要看的就是「如果现在发，会发出哪些」
        seen = set() if test_to else load_ledger(sid)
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
            note = "今日无新论文" + (f"；跳过词典外关键词 {len(skipped)} 个" if skipped else "")
            print(f"  {note}")
            if args.dry_run:
                continue
            # 空结果也发一封：用户需要区分「今天确实没有」和「服务挂了」
            try:
                send_mail(target, f"{'[预览] ' if test_to else ''}关键词速递 · {today.isoformat()} · 今日无新论文",
                          render_empty(dict(sub, keywords=kws), since))
                _save({"last_sent_at": datetime.now(timezone.utc).isoformat(),
                       "last_status": note + "（已发空信）", "ping_at": None})
                print(f"  已发空结果通知 → {target}")
            except Exception as exc:  # noqa: BLE001
                print(f"  空结果通知发送失败：{exc}")
                _save({"last_status": note, "ping_at": None})
            continue
        items = items[:max_items]
        # 先补单位/英文摘要，再交给 AI 写中文解读（补不到真摘要时由 summarize 据标题推测并标注）
        fill_missing(items)
        # A+B：换个数据源找真摘要（S2 / Elsevier XML / Europe PMC），找不到就留空
        fill_abstracts(items)
        # 还是没摘要的，看本机有没有传全文节选（有则读原文写，没有则标题推测）
        attach_local_fulltexts(items)
        if args.stats_only:
            have = sum(1 for it in items if (it.get("abstract") or "").strip())
            print(f"  [stats] {len(items)} 篇中 {have} 篇有摘要，缺 {len(items) - have} 篇")
            for it in items:
                print(f"    {'有' if (it.get('abstract') or '').strip() else '缺'} "
                      f"{it.get('abstract_src') or '-':9s} {it['doi']}")
            continue

        summaries = []
        for it in items:
            try:
                summaries.append(summarize(it, api_key, base_url, model, args.mock_llm))
            except Exception as exc:  # noqa: BLE001
                print(f"  [warn] AI 摘要失败（{it['doi']}）：{exc}")
                summaries.append("摘要暂缺（AI 生成失败，请点 DOI 到出版页查看）")

        subject = f"{'[预览] ' if test_to else ''}关键词速递 · {today.isoformat()} · {len(items)} 篇"
        attachments: list[tuple[str, bytes]] = []
        try:
            # 用户要求「每篇原文 PDF 都带上」（2026-12-16）：不再只挑前 3 篇。
            # 163 普通附件上限约 50MB，Base64 膨胀 ~37%，原始体积压到 32MB 内才稳。
            attachments = collect_attachments(items, limit=20, max_mb=32.0)
        except Exception as exc:  # noqa: BLE001
            print(f"  [warn] 附件汇总失败：{exc}")
        if attachments:
            print(f"  附 PDF {len(attachments)} 个：" + ", ".join(n for n, _ in attachments))
        attach_dois = set()
        for _n, _blob in attachments:
            _p = _n.split("_", 1)[0]
            if _p.isdigit() and 1 <= int(_p) <= len(items):
                attach_dois.add(items[int(_p) - 1]["doi"].lower())
        if args.dry_run:
            print(f"  [dry] 会发送 {len(items)} 篇到 {target}")
            for it in items:
                print("    ", it["doi"], it["title"][:60])
            continue

        try:
            send_mail(target, subject,
                      render_html(dict(sub, keywords=kws), items, summaries, attach_dois),
                      attachments)
        except Exception as exc:  # noqa: BLE001
            print(f"  发送失败：{exc}")
            _save({"last_status": f"发送失败：{type(exc).__name__}", "ping_at": None})
            continue

        if test_to:
            # 预览不发号：台账与订阅状态都不动
            sent_total += 1
            print(f"  已预览发送 {len(items)} 条 → {target}" + (f"（含 {len(attachments)} 个 PDF）" if attachments else ""))
            continue
        seen.update(it["doi"].lower() for it in items)
        save_ledger(sid, seen)
        _save({"last_sent_at": datetime.now(timezone.utc).isoformat(),
               "last_status": f"已发送 {len(items)} 条" + (f"，附 PDF {len(attachments)} 个" if attachments else ""),
               "ping_at": None})
        sent_total += 1
        print(f"  已发送 {len(items)} 条 → {target}" + (f"（含 {len(attachments)} 个 PDF）" if attachments else ""))

    print(f"\n本轮完成：{sent_total} 封")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Fetch daily literature candidates for Codex-authored digest summaries.

This script intentionally does not call an LLM. It gathers open metadata and
abstracts, then writes a JSON payload for a Codex automation to summarize.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from fetch_cache import DoiEnrichmentCache, DomainRateLimiter  # noqa: E402


RECIPIENT_EMAIL = ""
CROSSREF_MAILTO = ""
LANGUAGE = "zh-CN"
TIMEZONE = ""
SCHEDULE_TIME = "09:00"
# Elsevier 官方接口 key（dev.elsevier.com 免费申请）。只在补摘要/单位时用到，
# 缺省为空表示不启用该来源。
ELSEVIER_API_KEY = ""
ELSEVIER_API_HOST = "https://api.elsevier.com/content"
ELSEVIER_DOI_PREFIX = "10.1016/"
# 单篇 401/404 都不该打断流程，但「整批都 401」是 key 无效的特征——
# 静默吞掉会让用户拿到一份看起来正常、实际只有一半摘要的报告。
ELSEVIER_AUTH_STATE = {"failures": 0, "status": None}
_ELSEVIER_AUTH_LOCK = threading.Lock()
_RATE_LIMITER = DomainRateLimiter(default_interval=0.25)
_DOI_CACHE: DoiEnrichmentCache | None = None
DEFAULT_WORKERS = 4
DEFAULT_OUTPUT_DIR = Path("daily-literature-digests")
DEFAULT_STATE_FILE = DEFAULT_OUTPUT_DIR / "state.json"

PUBLISHERS = [
    {
        "key": "elsevier",
        "display": "Elsevier",
        "crossref_member": "78",
        "crossref_name": "Elsevier BV",
        "crossref_date_mode": "created-date",
        "openalex_publishers": ["P4310320990"],
    },
    {
        "key": "springer-nature",
        "display": "Springer Nature",
        "crossref_member": "297",
        "crossref_name": "Springer Science and Business Media LLC",
        "crossref_date_mode": "pub-date",
        "openalex_publishers": ["P4310319965", "P4310320108", "P4404664013"],
    },
    {
        "key": "wiley",
        "display": "Wiley",
        "crossref_member": "311",
        "crossref_name": "Wiley",
        "crossref_date_mode": "pub-date",
        "openalex_publishers": ["P4310320595"],
    },
    {
        "key": "taylor-francis-routledge",
        "display": "Taylor & Francis / Routledge",
        "crossref_member": "301",
        "crossref_name": "Informa UK Limited",
        "crossref_date_mode": "pub-date",
        "openalex_publishers": ["P4310320547", "P4310319847"],
    },
]

PUBLISHER_PDF_TEMPLATES = {
    # Elsevier/ScienceDirect has no stable unauthenticated PDF endpoint; fall back to the DOI page.
    "elsevier": "",
    "springer-nature": "https://link.springer.com/content/pdf/{doi}.pdf",
    "wiley": "https://onlinelibrary.wiley.com/doi/pdfdirect/{doi}",
    "taylor-francis-routledge": "https://www.tandfonline.com/doi/pdf/{doi}?needAccess=true",
}


KEYWORD_GROUPS = [
    {
        "label": "multi-objective optimization",
        "terms": [
            "multi-objective optimization",
            "multi objective optimization",
            "multiobjective optimization",
        ],
    },
    {
        "label": "surrogate-assisted optimization",
        "terms": [
            "surrogate-assisted optimization",
            "surrogate assisted optimization",
            "surrogate model optimization",
            "surrogate models",
        ],
    },
    {
        "label": "reinforcement learning",
        "terms": ["reinforcement learning", "deep reinforcement learning", "multi-agent reinforcement learning"],
    },
    {
        "label": "prefabricated/modular construction",
        "terms": [
            "prefabricated construction",
            "prefabricated buildings",
            "precast components",
            "modular construction",
            "off-site construction",
        ],
    },
    {
        "label": "building design/operation",
        "terms": [
            "building design",
            "building operation",
            "sustainable building design",
            "building energy",
            "building performance",
        ],
    },
    {
        "label": "HVAC control",
        "terms": ["HVAC control", "HVAC", "heating ventilation air conditioning", "multi-zone buildings"],
    },
]

EXCLUDED_TITLE_PATTERNS = [
    r"\bcorrection\b",
    r"\berratum\b",
    r"\bretraction\b",
    r"\bexpression of concern\b",
    r"\beditorial board\b",
    r"^editorial\b",
    r"^editor'?s note\b",
    r"^in this issue\b",
    r"^table of contents\b",
    r"^issue information\b",
    r"^front matter\b",
    r"^masthead\b",
    r"^call for papers\b",
    r"^reviewer acknowledgement",
    r"\bannouncement\b",
    r"\bbook review\b",
    r"\bcalendar\b",
]

USER_AGENT_BASE = "CodexDailyLiteratureDigest/1.0"
ARXIV_API = "https://export.arxiv.org/api/query"
ARXIV_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
# arXiv 的 API 索引比实际提交滞后约 1 天（实测：2026-11-25 02:45 UTC 时，
# 全站 submittedDate 最新只到 2026-11-24 03:01）。若窗口严格从 last_success
# 起算，滞后那部分条目在下次运行时已落在窗口之外，会被永久丢弃。
# 因此 arXiv 单独回看若干天，重复条目由 state_key（arxiv:<id>）去重挡住。
ARXIV_INDEX_LAG_DAYS = 3

# --- 期刊模式 -------------------------------------------------------------
# 两种检索模式：
#   publishers（默认）  按出版社 member ID + 关键词检索 Crossref，覆盖面广但无法锁定期刊
#   journals            按 ISSN 锁定特定期刊，OpenAlex 整刊取回后本地做关键词匹配
# 期刊模式存在的理由：Crossref 对 Nature/Elsevier 新论文普遍不提供 abstract 与作者单位，
# 而 OpenAlex 有（实测 NC 近 30 天 758 篇中 750 篇带摘要、单位全覆盖），
# 且 OpenAlex 支持 page 分页按 ISSN 拉整刊（cursor 分页在本环境会 401）。
JOURNAL_FILTERS: list[dict[str, Any]] = []
JOURNAL_MODE = "only"  # only = 只查期刊清单；augment = 期刊清单 + 原出版社检索
JOURNAL_LOOKBACK_DAYS = 30
# True = 期刊模式的整刊论文全收，关键词只用来分层标注、不再当过滤条件。
# 适用于「要一个覆盖全方向的文献库」而不是「只盯几个方向」的场景。
JOURNAL_KEEP_ALL = False
# 多刊清单的分档规则：P0 全收、P1 需摘要/标题命中关键词、P2 只认标题命中。
# 只有配置里给了 journal_stage_rules 才启用；不给则沿用 JOURNAL_KEEP_ALL 的老行为。
JOURNAL_STAGE_RULES: dict[str, str] = {}
# 每日入库上限：抓全之后按优先级与相关度排序截断，超出的留在候选池（--max-papers 之上）。
JOURNAL_DAILY_LIMIT = 0
# 发现新 DOI 的数据源：openalex = 按 ISSN + 出版日期；crossref_created = 按 ISSN + DOI 注册日期。
# 后者不受「期号日期在未来」影响，也绕开 OpenAlex 免费池的每日预算限制。
JOURNAL_SOURCE = "openalex"
# 配置里的 openalex_api_key 优先；没填时读环境变量（CI 从 Secret 注入）。
# 不读环境变量的话，Secret 配了也白配：2026 年起 OpenAlex 匿名调用几乎一律 429。
OPENALEX_API_KEY = os.environ.get("OPENALEX_API_KEY", "").strip()
OPENALEX_PAGE_SIZE = 100
OPENALEX_MAX_PAGES = 12
# DOI 前缀 → 出版社键，用于挑选 PDF 端点模板与展示名。
DOI_PREFIX_PUBLISHER = {
    "10.1016": ("elsevier", "Elsevier"),
    "10.1038": ("springer-nature", "Springer Nature"),
    "10.1007": ("springer-nature", "Springer Nature"),
    "10.1002": ("wiley", "Wiley"),
    "10.1111": ("wiley", "Wiley"),
    "10.1080": ("taylor-francis-routledge", "Taylor & Francis / Routledge"),
    "10.1061": ("asce", "ASCE"),
    "10.1177": ("sage", "SAGE"),
    "10.3390": ("mdpi", "MDPI"),
}


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_date(value: str) -> dt.datetime:
    value = value.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def date_only(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).date().isoformat()


def read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8-sig") as handle:
        return json.load(handle)


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def clean_list(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return [clean_text(value) for value in values if clean_text(value)]


def configured_keyword_groups(values: Any) -> list[dict[str, Any]]:
    if not isinstance(values, list):
        return []
    groups: list[dict[str, Any]] = []
    for group in values:
        if not isinstance(group, dict):
            continue
        label = clean_text(group.get("label"))
        terms = clean_list(group.get("terms"))
        if label and terms:
            groups.append({"label": label, "terms": terms})
    return groups


def configured_publishers(values: Any) -> list[dict[str, Any]]:
    if not isinstance(values, list):
        return []
    publishers: list[dict[str, Any]] = []
    for publisher in values:
        if not isinstance(publisher, dict):
            continue
        key = clean_text(publisher.get("key"))
        display = clean_text(publisher.get("display"))
        member = clean_text(publisher.get("crossref_member"))
        if not key or not display or not member:
            continue
        publishers.append(
            {
                "key": key,
                "display": display,
                "crossref_member": member,
                "crossref_name": clean_text(publisher.get("crossref_name")) or display,
                "crossref_date_mode": clean_text(publisher.get("crossref_date_mode")) or "pub-date",
                "openalex_publishers": clean_list(publisher.get("openalex_publishers")),
            }
        )
    return publishers


def configured_journals(values: Any) -> list[dict[str, Any]]:
    """解析 journal_filters：支持 ["2041-1723", ...] 或 [{name, issn}, ...]。"""
    if not isinstance(values, list):
        return []
    journals: list[dict[str, Any]] = []
    for entry in values:
        if isinstance(entry, str):
            issn = clean_text(entry).upper()
            if issn:
                journals.append({"name": issn, "issn": issn, "priority": ""})
            continue
        if not isinstance(entry, dict):
            continue
        issn = clean_text(entry.get("issn")).upper()
        name = clean_text(entry.get("name")) or issn
        if issn:
            journals.append({
                "name": name,
                "issn": issn,
                "priority": clean_text(entry.get("priority")).upper(),
            })
    deduped: dict[str, dict[str, Any]] = {}
    for journal in journals:
        deduped.setdefault(journal["issn"], journal)
    return list(deduped.values())


def read_config(path_value: str | None) -> dict[str, Any]:
    if not path_value:
        return {}
    path = Path(path_value)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    return read_json(path, {})


class ConfigError(ValueError):
    """配置错误：让定时任务给出可读的退出原因，而不是跑两分钟后抛原生 ValueError。"""


EMAIL_PLACEHOLDERS = {
    "user@example.com", "you@example.com", "your@email.com",
    "example@example.com", "name@example.com",
}

INT_LIMITS = {
    "lookback_days": (1, 3650),
    "journal_lookback_days": (1, 3650),
    "rows": (1, 1000),
    "arxiv_rows": (1, 1000),
    "max_papers": (1, 500),
}


def validate_config(config: dict[str, Any], command: str = "fetch") -> list[str]:
    """校验配置。致命问题抛 ConfigError；非致命问题返回中文警告列表。

    必须在 apply_runtime_config 的数字转换之前调用：像
    `"journal_lookback_days": "一周"` 这样的错误要在请求任何接口之前就
    说清楚，而不是跑到一半才崩，让定时任务看起来像「什么都没发生」。
    """
    warnings: list[str] = []
    if command == "fetch":
        for key in ("recipient_email", "crossref_mailto"):
            value = clean_text(config.get(key)).lower()
            if not value or value in EMAIL_PLACEHOLDERS:
                raise ConfigError(
                    f"config.{key} 还是示例值或为空（当前：{config.get(key)!r}）。"
                    "recipient_email 决定摘要发到哪；crossref_mailto 用于 Crossref / "
                    "Unpaywall 的礼貌池，填真实地址才不会被限速。"
                )

    for key, (low, high) in INT_LIMITS.items():
        if config.get(key) is None:
            continue
        raw = config[key]
        try:
            number = int(raw)
        except (TypeError, ValueError):
            raise ConfigError(
                f"config.{key} = {raw!r} 不是整数。填 7、30 这样的数字，"
                "不要写「一周」或留空字符串。"
            )
        if not low <= number <= high:
            raise ConfigError(f"config.{key} = {number} 超出合理范围 {low}–{high}。")

    if config.get("sleep") is not None:
        raw = config["sleep"]
        try:
            delay = float(raw)
        except (TypeError, ValueError):
            raise ConfigError(f"config.sleep = {raw!r} 不是数字（秒）。")
        if not 0 <= delay <= 60:
            raise ConfigError(f"config.sleep = {delay} 超出 0–60 秒。")

    output_dir = clean_text(config.get("output_dir"))
    if output_dir and not Path(output_dir).is_absolute():
        warnings.append(
            f"output_dir 是相对路径（{output_dir}）：定时任务的工作目录可能不是项目目录，"
            "归档会落到意想不到的地方。建议改成绝对路径。"
        )

    mode = clean_text(config.get("journal_mode")).lower()
    filters = configured_journals(config.get("journal_filters"))
    if mode and mode not in ("only", "augment"):
        raise ConfigError(
            f"config.journal_mode = {mode!r} 不认识。只能是 \"only\"（只扫期刊清单）、"
            "\"augment\"（期刊 + 关键词）、或留空。"
        )
    if mode in ("only", "augment") and not filters:
        warnings.append(f"journal_mode 是 {mode} 但 journal_filters 为空：实际只会跑关键词检索。")
    if filters and not mode:
        warnings.append("journal_filters 非空但 journal_mode 留空：按 only 处理（只扫清单里的刊）。")
    if len(filters) > 10:
        try:
            limit = max(0, int(config.get("journal_daily_limit") or JOURNAL_DAILY_LIMIT or 0))
        except (TypeError, ValueError):
            limit = 0
        if limit:
            warnings.append(
                f"journal_filters 有 {len(filters)} 本期刊，配合 journal_daily_limit={limit} 按档截断，"
                "扫描遍数多但入库量受控。"
            )
        else:
            warnings.append(
                f"journal_filters 有 {len(filters)} 本期刊，超过建议的 10 本；"
                "没设 journal_daily_limit，整刊全收会把站点撑爆。"
            )
    return warnings


def int_setting(cli_value: int | None, config: dict[str, Any], key: str, default: int) -> int:
    if cli_value is not None:
        return cli_value
    value = config.get(key)
    if value is None:
        return default
    return int(value)


def float_setting(cli_value: float | None, config: dict[str, Any], key: str, default: float) -> float:
    if cli_value is not None:
        return cli_value
    value = config.get(key)
    if value is None:
        return default
    return float(value)


def apply_runtime_config(args: argparse.Namespace) -> None:
    config = read_config(getattr(args, "config", None))
    # 先校验再动全局变量：配置写错时早退出，别让定时任务静默失败。
    if args.command == "fetch":
        for warning in validate_config(config, "fetch"):
            print(f"[配置提示] {warning}")
    global RECIPIENT_EMAIL, CROSSREF_MAILTO, LANGUAGE, TIMEZONE, SCHEDULE_TIME, PUBLISHERS, KEYWORD_GROUPS
    global JOURNAL_FILTERS, JOURNAL_MODE, JOURNAL_LOOKBACK_DAYS, ELSEVIER_API_KEY, JOURNAL_KEEP_ALL
    global JOURNAL_STAGE_RULES, JOURNAL_DAILY_LIMIT, JOURNAL_SOURCE, OPENALEX_API_KEY
    RECIPIENT_EMAIL = clean_text(config.get("recipient_email"))
    CROSSREF_MAILTO = clean_text(config.get("crossref_mailto")) or RECIPIENT_EMAIL
    LANGUAGE = clean_text(config.get("language")) or LANGUAGE
    TIMEZONE = clean_text(config.get("timezone")) or TIMEZONE
    SCHEDULE_TIME = clean_text(config.get("schedule_time")) or SCHEDULE_TIME
    ELSEVIER_API_KEY = clean_text(config.get("elsevier_api_key")) or os.environ.get("ELSEVIER_API_KEY", "").strip()

    configured_groups = configured_keyword_groups(config.get("keyword_groups"))
    if configured_groups:
        KEYWORD_GROUPS = configured_groups
    configured_sources = configured_publishers(config.get("publishers"))
    if configured_sources:
        PUBLISHERS = configured_sources
    configured_journal_list = configured_journals(config.get("journal_filters"))
    if configured_journal_list:
        JOURNAL_FILTERS = configured_journal_list
    JOURNAL_MODE = clean_text(config.get("journal_mode")) or JOURNAL_MODE
    if config.get("journal_keep_all") is not None:
        JOURNAL_KEEP_ALL = bool(config["journal_keep_all"])
    if config.get("journal_lookback_days") is not None:
        JOURNAL_LOOKBACK_DAYS = int(config["journal_lookback_days"])
    rules = config.get("journal_stage_rules")
    if isinstance(rules, dict):
        JOURNAL_STAGE_RULES = {
            clean_text(key).upper(): clean_text(value).lower()
            for key, value in rules.items()
            if clean_text(key) and clean_text(value)
        }
    if config.get("journal_daily_limit") is not None:
        try:
            JOURNAL_DAILY_LIMIT = max(0, int(config["journal_daily_limit"]))
        except (TypeError, ValueError):
            JOURNAL_DAILY_LIMIT = 0
    JOURNAL_SOURCE = clean_text(config.get("journal_source")).lower() or JOURNAL_SOURCE
    OPENALEX_API_KEY = clean_text(config.get("openalex_api_key")) or OPENALEX_API_KEY

    if args.command == "fetch":
        output_dir = args.output_dir or clean_text(config.get("output_dir")) or str(DEFAULT_OUTPUT_DIR)
        args.output_dir = output_dir
        args.state_file = args.state_file or clean_text(config.get("state_file")) or str(Path(output_dir) / "state.json")
        args.lookback_days = int_setting(args.lookback_days, config, "lookback_days", 7)
        args.rows = int_setting(args.rows, config, "rows", 20)
        args.arxiv_rows = int_setting(args.arxiv_rows, config, "arxiv_rows", 25)
        args.max_papers = int_setting(args.max_papers, config, "max_papers", 30)
        args.sleep = float_setting(args.sleep, config, "sleep", 0.25)
        if args.include_arxiv is None:
            args.include_arxiv = bool(config.get("include_arxiv", True))
    elif args.command == "mark-success":
        args.state_file = args.state_file or clean_text(config.get("state_file")) or str(DEFAULT_STATE_FILE)


def user_agent() -> str:
    if CROSSREF_MAILTO:
        return f"{USER_AGENT_BASE} (mailto:{CROSSREF_MAILTO})"
    return USER_AGENT_BASE


def http_json(url: str, *, retries: int = 3, delay: float = 0.6) -> Any:
    headers = {"User-Agent": user_agent(), "Accept": "application/json"}
    last_error: str | None = None
    for attempt in range(1, retries + 1):
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code} for {url}"
            if exc.code in {429, 500, 502, 503, 504} and attempt < retries:
                retry_after = exc.headers.get("Retry-After")
                sleep_for = float(retry_after) if retry_after and retry_after.isdigit() else delay * attempt
                time.sleep(sleep_for)
                continue
            raise RuntimeError(last_error) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < retries:
                time.sleep(delay * attempt)
                continue
            raise RuntimeError(last_error) from exc
    raise RuntimeError(last_error or f"Failed to fetch {url}")


def curl_text(url: str, *, ua: str = "", timeout: int = 45) -> str:
    """用系统 curl 兜底取文本。

    某些环境里（实测：Windows + 企业代理）Python 的 OpenSSL 栈与代理协商 TLS 会
    握手超时（_ssl.c:1015）或收到 502，而系统 curl 走 Schannel 正常。arXiv 的
    export.arxiv.org 就是这种情形，缺了这层兜底 arXiv 会静默抓 0 篇。
    """
    cmd = ["curl", "-sL", "--max-time", str(timeout), "-A", ua or USER_AGENT_BASE, url]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout + 15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"curl fallback unavailable: {exc}") from exc
    if proc.returncode != 0:
        message = (proc.stderr or "").strip().replace("\n", " ")[:200]
        raise RuntimeError(f"curl exit {proc.returncode}: {message or 'no stderr'}")
    if not proc.stdout.strip():
        raise RuntimeError("curl returned an empty body")
    return proc.stdout


def http_text(url: str, *, retries: int = 3, delay: float = 0.6, curl_first: bool = False) -> str:
    headers = {"User-Agent": user_agent(), "Accept": "application/atom+xml,text/xml,*/*"}
    ua = headers["User-Agent"]
    # 已知 urllib 在该域名上必然握手失败时（arXiv），直接走 curl，
    # 否则要白等 retries × 30s 超时。curl 不可用时仍回退 urllib。
    if curl_first:
        try:
            return curl_text(url, ua=ua)
        except RuntimeError:
            pass
    last_error: str | None = None
    for attempt in range(1, retries + 1):
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code} for {url}"
            if exc.code in {429, 500, 502, 503, 504} and attempt < retries:
                retry_after = exc.headers.get("Retry-After")
                sleep_for = float(retry_after) if retry_after and retry_after.isdigit() else delay * attempt
                time.sleep(sleep_for)
                continue
            raise RuntimeError(last_error) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < retries:
                time.sleep(delay * attempt)
                continue
            break
    # urllib 在传输层彻底失败时才退到 curl，避免正常环境多起一个进程。
    try:
        return curl_text(url, ua=ua)
    except RuntimeError as exc:
        raise RuntimeError(f"{last_error} | fallback: {exc}") from exc
    raise RuntimeError(last_error or f"Failed to fetch {url}")


def clean_text(value: Any) -> str:
    if isinstance(value, list):
        value = " ".join(str(item) for item in value if item)
    if not isinstance(value, str):
        return ""
    text = html.unescape(value)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def normalize_doi(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    doi = value.strip().lower()
    doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", doi)
    doi = doi.strip()
    return doi


def doi_url(doi: str) -> str:
    return f"https://doi.org/{doi}" if doi else ""


def date_from_parts(parts: Any) -> str:
    if not isinstance(parts, dict):
        return ""
    date_parts = parts.get("date-parts")
    if not date_parts or not isinstance(date_parts, list) or not date_parts[0]:
        return ""
    nums = date_parts[0]
    year = int(nums[0])
    month = int(nums[1]) if len(nums) > 1 else 1
    day = int(nums[2]) if len(nums) > 2 else 1
    try:
        return dt.date(year, month, day).isoformat()
    except ValueError:
        return ""


def crossref_date(item: dict[str, Any]) -> str:
    for field in ("published-print", "published-online", "published", "issued", "created"):
        value = date_from_parts(item.get(field))
        if value:
            return value
    return ""


def format_authors(authors: Any, max_authors: int = 6) -> str:
    if not isinstance(authors, list):
        return ""
    names: list[str] = []
    for author in authors[:max_authors]:
        if not isinstance(author, dict):
            continue
        given = clean_text(author.get("given"))
        family = clean_text(author.get("family"))
        literal = clean_text(author.get("name"))
        name = " ".join(part for part in [given, family] if part).strip() or literal
        if name:
            names.append(name)
    if len(authors) > max_authors:
        names.append("et al.")
    return "; ".join(names)


def inverted_abstract(index: Any) -> str:
    if not isinstance(index, dict):
        return ""
    positions: list[tuple[int, str]] = []
    for word, indexes in index.items():
        if not isinstance(indexes, list):
            continue
        for position in indexes:
            if isinstance(position, int):
                positions.append((position, word))
    positions.sort(key=lambda pair: pair[0])
    return clean_text(" ".join(word for _, word in positions))


def text_blob(*parts: str) -> str:
    return " ".join(part for part in parts if part).lower()


def title_hits_keyword(title: str) -> bool:
    """标题是否命中任一关键词组的检索词。用于 arXiv 的领域锚点校验。"""
    title_l = (title or "").lower()
    return any(term.lower() in title_l for group in KEYWORD_GROUPS for term in group["terms"])


def keyword_hits(title: str, abstract: str, subjects: list[str]) -> tuple[list[str], int]:
    title_l = title.lower()
    abstract_l = abstract.lower()
    subjects_l = " ".join(subjects).lower()
    hits: list[str] = []
    score = 0
    for group in KEYWORD_GROUPS:
        group_hit = False
        for term in group["terms"]:
            term_l = term.lower()
            if term_l in title_l:
                score += 3
                group_hit = True
            if term_l in abstract_l:
                score += 2
                group_hit = True
            if term_l in subjects_l:
                score += 1
                group_hit = True
        if group_hit:
            hits.append(group["label"])
    return hits, score


def keyword_group_for_term(term: str) -> str:
    term_l = term.lower()
    for group in KEYWORD_GROUPS:
        if term_l == group["label"].lower() or term_l in [item.lower() for item in group["terms"]]:
            return group["label"]
    return term


def priority_for(score: int, abstract: str) -> str:
    if score >= 6 and abstract:
        return "High"
    if score >= 3:
        return "Medium"
    return "Low"


def is_excluded_title(title: str) -> bool:
    title_l = title.lower()
    return any(re.search(pattern, title_l) for pattern in EXCLUDED_TITLE_PATTERNS)


# 跨领域误入：P2 大刊（Advanced Materials/Functional Materials 等）靠 "band gap" 这类词
# 命中机械超材料词表时，会混进光伏、宽禁带半导体、电池、催化等完全无关的论文。
# 这些词一旦出现在标题里就排除——只作用于期刊模式的多档筛选，不影响老的关键词检索。
CROSS_DOMAIN_TITLE_TERMS = [
    "perovskite", "solar cell", "photovoltaic", "photodetector", "solar-blind",
    "gallium oxide", "wide-bandgap semiconductor", "ultra-wide-bandgap",
    "lithium", "sodium-ion", "battery", "supercapacitor", "electrocatalyst",
    "photocatalyst", "catalysis", "electrochemical", "hydrogen evolution",
    "drug delivery", "protein", "gene", "cancer", "wound healing",
]


def is_cross_domain(title: str) -> bool:
    title_l = (title or "").lower()
    return any(term in title_l for term in CROSS_DOMAIN_TITLE_TERMS)


def crossref_date_filter(date_mode: str, from_date: str, until_date: str) -> str:
    if date_mode == "created-date":
        return f"from-created-date:{from_date},until-created-date:{until_date}"
    if date_mode == "index-date":
        return f"from-index-date:{from_date},until-index-date:{until_date}"
    return f"from-pub-date:{from_date},until-pub-date:{until_date}"


def crossref_query_url(member: str, term: str, from_date: str, until_date: str, rows: int, date_mode: str = "pub-date") -> str:
    params = {
        "filter": f"member:{member},type:journal-article,{crossref_date_filter(date_mode, from_date, until_date)}",
        "query.bibliographic": term,
        "rows": str(rows),
        "sort": "created" if date_mode == "created-date" else "published",
        "order": "desc",
    }
    if CROSSREF_MAILTO:
        params["mailto"] = CROSSREF_MAILTO
    return "https://api.crossref.org/works?" + urllib.parse.urlencode(params)


def arxiv_query_url(term: str, rows: int) -> str:
    quoted = f'all:"{term}"'
    params = {
        "search_query": quoted,
        "start": "0",
        "max_results": str(rows),
        "sortBy": "submittedDate",
        "sortOrder": "descending",
    }
    return ARXIV_API + "?" + urllib.parse.urlencode(params)


def openalex_doi_url(doi: str) -> str:
    params = {"filter": f"doi:{doi}", "per-page": "1"}
    if CROSSREF_MAILTO:
        params["mailto"] = CROSSREF_MAILTO
    # 摘要补全也走 OpenAlex：不带 key 会 429，整批 38 篇摘要就补不回来。
    if OPENALEX_API_KEY:
        params["api_key"] = OPENALEX_API_KEY
    return "https://api.openalex.org/works?" + urllib.parse.urlencode(params)


def normalize_crossref_item(item: dict[str, Any], publisher: dict[str, Any], query_term: str) -> dict[str, Any] | None:
    title = clean_text(item.get("title"))
    doi = normalize_doi(item.get("DOI"))
    if not title or is_excluded_title(title):
        return None
    journal = clean_text(item.get("container-title"))
    abstract = clean_text(item.get("abstract"))
    subjects = [clean_text(value) for value in item.get("subject", []) if clean_text(value)]
    hits, score = keyword_hits(title, abstract, subjects)
    if not hits:
        hits = [keyword_group_for_term(query_term)]
        score = 1
    published = crossref_date(item)
    return {
        "title": title,
        "doi": doi,
        "url": doi_url(doi) or clean_text(item.get("URL")),
        "publisher": publisher["display"],
        "publisher_key": publisher["key"],
        "crossref_publisher": clean_text(item.get("publisher")) or publisher["crossref_name"],
        "journal": journal,
        "published_date": published,
        "authors": format_authors(item.get("author")),
        "abstract": abstract,
        "abstract_source": "Crossref" if abstract else "",
        "subjects": subjects,
        "keyword_hits": hits,
        "query_term": query_term,
        "metadata_match_confidence": "direct" if score > 1 else "query-only",
        "relevance_score": score,
        "priority": priority_for(score, abstract),
        "openalex_id": "",
        "openalex_url": "",
        "open_access_url": "",
        "pdf_url": "",
        "source": "Crossref",
    }


def merge_openalex(paper: dict[str, Any], openalex_work: dict[str, Any]) -> dict[str, Any]:
    paper["openalex_id"] = clean_text(openalex_work.get("id"))
    paper["openalex_url"] = clean_text(openalex_work.get("id"))
    if not paper.get("abstract"):
        abstract = inverted_abstract(openalex_work.get("abstract_inverted_index"))
        if abstract:
            paper["abstract"] = abstract
            paper["abstract_source"] = "OpenAlex"
    concepts = [
        clean_text(topic.get("display_name"))
        for topic in openalex_work.get("concepts", [])
        if isinstance(topic, dict) and clean_text(topic.get("display_name"))
    ]
    topics = [
        clean_text(topic.get("display_name"))
        for topic in openalex_work.get("topics", [])
        if isinstance(topic, dict) and clean_text(topic.get("display_name"))
    ]
    combined_subjects = list(dict.fromkeys([*paper.get("subjects", []), *concepts, *topics]))
    paper["subjects"] = combined_subjects
    primary_location = openalex_work.get("primary_location") if isinstance(openalex_work.get("primary_location"), dict) else {}
    landing = clean_text(primary_location.get("landing_page_url"))
    pdf = clean_text(primary_location.get("pdf_url"))
    if landing and not paper.get("url"):
        paper["url"] = landing
    paper["open_access_url"] = landing
    paper["pdf_url"] = pdf
    hits, score = keyword_hits(paper["title"], paper.get("abstract", ""), combined_subjects)
    if hits:
        paper["keyword_hits"] = hits
        paper["relevance_score"] = score
        paper["metadata_match_confidence"] = "direct"
    else:
        paper["keyword_hits"] = paper.get("keyword_hits", [])
        paper["relevance_score"] = paper.get("relevance_score", 1)
    paper["priority"] = priority_for(paper["relevance_score"], paper.get("abstract", ""))
    return paper


def parse_arxiv_date(value: str) -> str:
    if not value:
        return ""
    try:
        return parse_date(value).date().isoformat()
    except ValueError:
        return ""


def secure_url(value: str) -> str:
    """Force https for known hosts; leave anything else untouched."""
    value = clean_text(value)
    if not value:
        return ""
    if value.startswith("http://") and re.match(r"^http://(www\.)?(arxiv\.org|doi\.org|dx\.doi\.org)/", value):
        return "https://" + value[len("http://"):]
    return value


def normalize_links(paper: dict[str, Any]) -> dict[str, Any]:
    """Guarantee every paper carries a landing URL and, when possible, a PDF URL.

    Priority for the landing page: DOI resolver > existing URL > OpenAlex record.
    arXiv preprints get explicit abs/ pdf pages even when no DOI exists.
    """
    doi = clean_text(paper.get("doi"))
    arxiv_id = clean_text(paper.get("arxiv_id"))
    landing = secure_url(doi_url(doi) or paper.get("url") or paper.get("open_access_url"))
    openalex = secure_url(paper.get("openalex_url"))
    pdf = secure_url(paper.get("pdf_url"))

    if arxiv_id:
        base = re.sub(r"v\d+$", "", arxiv_id)
        arxiv_abs = f"https://arxiv.org/abs/{base}"
        landing = landing or arxiv_abs
        if not pdf or "arxiv.org" in pdf:
            pdf = f"https://arxiv.org/pdf/{base}"
        paper["arxiv_url"] = arxiv_abs

    paper["url"] = landing
    paper["openalex_url"] = openalex
    paper["pdf_url"] = pdf
    paper["link_is_doi"] = bool(doi) and landing.startswith("https://doi.org/")
    # Convenience field for the digest writer: what to render in Markdown.
    paper["cite_link"] = landing or pdf or openalex
    return paper


def publisher_pdf_url(paper: dict[str, Any]) -> str:
    template = PUBLISHER_PDF_TEMPLATES.get(clean_text(paper.get("publisher_key")), "")
    doi = clean_text(paper.get("doi"))
    return template.format(doi=doi) if template and doi else ""


def probe_pdf(url: str, timeout: int = 20) -> bool:
    """True only when the URL really serves PDF bytes, not a paywall/HTML page."""
    if not url:
        return False
    request = urllib.request.Request(url, headers={"User-Agent": user_agent(), "Accept": "application/pdf,*/*"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            content_type = (response.headers.get("Content-Type") or "").lower()
            head = response.read(5)
            return head == b"%PDF-" or "application/pdf" in content_type
    except Exception:  # noqa: BLE001
        return False


def unpaywall_url(doi: str) -> str:
    email = CROSSREF_MAILTO or RECIPIENT_EMAIL or "noreply@example.com"
    return f"https://api.unpaywall.org/v2/{urllib.parse.quote(doi, safe='/')}?" + urllib.parse.urlencode({"email": email})


def enrich_open_access(paper: dict[str, Any]) -> dict[str, Any]:
    """Attach OA availability so the digest can label PDF links honestly.

    pdf_access values:
      preprint      arXiv-style preprint, PDF always downloadable
      open          publisher-hosted OA (gold/hybrid/bronze); link works in a browser
      preprint-only only a green OA copy exists (e.g. SSRN manuscript)
      subscription  no open version; PDF needs institutional access
      unknown       Unpaywall has no record yet (very recent DOI) or lookup failed
    """
    doi = clean_text(paper.get("doi"))
    paper.setdefault("oa_status", "")
    paper.setdefault("oa_pdf_url", "")
    paper.setdefault("oa_landing_url", "")
    paper.setdefault("publisher_pdf_url", "")

    if not doi:
        paper["oa_status"] = paper.get("oa_status") or "preprint"
        paper["pdf_access"] = "preprint" if paper.get("pdf_url") else "unknown"
        return paper

    try:
        data = http_json(unpaywall_url(doi), retries=2, delay=0.8)
    except Exception:  # noqa: BLE001
        paper["oa_status"] = paper.get("oa_status") or "unknown"
        paper["pdf_access"] = "open" if paper.get("pdf_url") else "unknown"
        candidate = publisher_pdf_url(paper)
        paper["publisher_pdf_url"] = candidate
        if candidate and paper["pdf_access"] == "unknown" and probe_pdf(candidate):
            paper["pdf_url"] = candidate
            paper["pdf_access"] = "open"
            paper["oa_status"] = "probe-verified"
        return paper

    status = clean_text(data.get("oa_status")) or "unknown"
    best = data.get("best_oa_location")
    best = best if isinstance(best, dict) else {}
    pdf = secure_url(best.get("url_for_pdf") or "")
    landing = secure_url(best.get("url") or "")

    paper["oa_status"] = status
    paper["oa_pdf_url"] = pdf
    paper["oa_landing_url"] = landing

    if pdf:
        paper["pdf_url"] = pdf
        paper["pdf_access"] = "open"
    elif status == "green" and landing:
        paper["pdf_access"] = "preprint-only"
    elif status == "closed":
        paper["pdf_access"] = "subscription"
    else:
        paper["pdf_access"] = "open" if paper.get("pdf_url") else "unknown"

    # Unpaywall lags behind for just-published DOIs; try the publisher's PDF endpoint directly.
    candidate = publisher_pdf_url(paper)
    paper["publisher_pdf_url"] = candidate
    if candidate and paper["pdf_access"] in {"unknown", "subscription"} and probe_pdf(candidate):
        paper["pdf_url"] = candidate
        paper["pdf_access"] = "open"
        paper["oa_status"] = "probe-verified"
    return paper


def arxiv_id_from_url(value: str) -> str:
    value = value.strip()
    match = re.search(r"arxiv\.org/abs/([^?#]+)", value)
    if match:
        return match.group(1)
    return value.rsplit("/", 1)[-1]


def normalize_arxiv_entry(entry: ET.Element) -> dict[str, Any] | None:
    title = clean_text(entry.findtext("atom:title", default="", namespaces=ARXIV_NS))
    abstract = clean_text(entry.findtext("atom:summary", default="", namespaces=ARXIV_NS))
    published_raw = clean_text(entry.findtext("atom:published", default="", namespaces=ARXIV_NS))
    updated_raw = clean_text(entry.findtext("atom:updated", default="", namespaces=ARXIV_NS))
    entry_url = clean_text(entry.findtext("atom:id", default="", namespaces=ARXIV_NS))
    if not title or is_excluded_title(title):
        return None
    arxiv_id = arxiv_id_from_url(entry_url)
    authors = []
    for author in entry.findall("atom:author", namespaces=ARXIV_NS):
        name = clean_text(author.findtext("atom:name", default="", namespaces=ARXIV_NS))
        if name:
            authors.append(name)
    subjects = []
    for category in entry.findall("atom:category", namespaces=ARXIV_NS):
        term = clean_text(category.attrib.get("term"))
        if term:
            subjects.append(term)
    pdf_url = ""
    for link in entry.findall("atom:link", namespaces=ARXIV_NS):
        if link.attrib.get("title") == "pdf":
            pdf_url = clean_text(link.attrib.get("href"))
            break
    hits, score = keyword_hits(title, abstract, subjects)
    if not hits:
        return None
    # arXiv 上单词级检索的噪音远大于 Crossref：`concrete` 同时是数学/计算机论文里的
    # “具体的”（concrete implementation / concrete category），`all:` 检索会把这类
    # 论文一并带回。这里要求标题必须含组内检索词，作为领域锚点。
    # 实测：本领域（混凝土/超材料）的 arXiv 论文标题基本都带关键词，误伤极少。
    if not title_hits_keyword(title):
        return None
    return {
        "title": title,
        "doi": "",
        "arxiv_id": arxiv_id,
        "url": entry_url or f"https://arxiv.org/abs/{arxiv_id}",
        "publisher": "arXiv",
        "publisher_key": "arxiv",
        "crossref_publisher": "",
        "journal": "arXiv preprint",
        "published_date": parse_arxiv_date(published_raw) or parse_arxiv_date(updated_raw),
        "authors": "; ".join(authors[:6] + (["et al."] if len(authors) > 6 else [])),
        "abstract": abstract,
        "abstract_source": "arXiv",
        "subjects": subjects,
        "keyword_hits": hits,
        "query_term": "",
        "metadata_match_confidence": "direct",
        "relevance_score": score,
        "priority": priority_for(score, abstract),
        "openalex_id": "",
        "openalex_url": "",
        "open_access_url": entry_url,
        "pdf_url": pdf_url,
        "source": "arXiv",
        "source_type": "preprint",
    }


def fetch_arxiv_papers(args: argparse.Namespace, window_from: dt.datetime, window_until: dt.datetime, seen_keys: set[str]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    papers_by_key: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, str]] = []
    # 回看余量专门给 arXiv 的索引延迟留窗口，已推送过的条目由 seen_keys 挡住。
    fetch_from = window_from - dt.timedelta(days=ARXIV_INDEX_LAG_DAYS)
    for group in KEYWORD_GROUPS:
        for term in group["terms"]:
            url = arxiv_query_url(term, args.arxiv_rows)
            try:
                # export.arxiv.org 在部分代理环境下 urllib 握手必失败，直接走 curl。
                xml_text = http_text(url, curl_first=True)
                root = ET.fromstring(xml_text)
            except Exception as exc:  # noqa: BLE001
                errors.append({"source": "arXiv", "term": term, "error": str(exc)})
                continue
            for entry in root.findall("atom:entry", namespaces=ARXIV_NS):
                paper = normalize_arxiv_entry(entry)
                if not paper:
                    continue
                published = paper.get("published_date")
                if published:
                    published_dt = dt.datetime.fromisoformat(published).replace(tzinfo=dt.timezone.utc)
                    if published_dt.date() < fetch_from.date() or published_dt.date() > window_until.date():
                        continue
                state_key = f"arxiv:{paper.get('arxiv_id') or paper['title'].lower()}"
                if state_key in seen_keys and not args.include_seen:
                    continue
                paper["state_key"] = state_key
                existing = papers_by_key.get(state_key)
                if not existing or paper["relevance_score"] > existing["relevance_score"]:
                    papers_by_key[state_key] = paper
            time.sleep(max(args.sleep, 3.1))
    return list(papers_by_key.values()), errors


def openalex_journal_url(issn: str, from_date: str, until_date: str, page: int) -> str:
    """按 ISSN 拉整刊。

    注意必须用 page 分页：OpenAlex 的 cursor 分页在本机网络下第二页起稳定 401
    （实测 2026-11-25），而 page 分页正常。ISSN 过滤与日期过滤用 and 组合。
    """
    filters = [
        f"primary_location.source.issn:{issn}",
        f"from_publication_date:{from_date}",
        f"to_publication_date:{until_date}",
    ]
    params = {
        "filter": ",".join(filters),
        "per-page": str(OPENALEX_PAGE_SIZE),
        "page": str(page),
    }
    if CROSSREF_MAILTO:
        params["mailto"] = CROSSREF_MAILTO
    if OPENALEX_API_KEY:
        params["api_key"] = OPENALEX_API_KEY
    return "https://api.openalex.org/works?" + urllib.parse.urlencode(params)


def crossref_journal_url(issn: str, from_date: str, until_date: str, rows: int = 200) -> str:
    """按 ISSN + DOI 注册日期拉整刊新文章。

    用 created-date 而不是 pub-date：Elsevier/Wiley 的期号日期常常落在几个月后，
    按 pub-date 筛会把最新上线的文章整批漏掉（实测有 2027-03-01 的期号）。
    """
    params = {
        "filter": ",".join([
            f"from-created-date:{from_date}",
            f"until-created-date:{until_date}",
            "type:journal-article",
        ]),
        "rows": str(rows),
        "sort": "created",
        "order": "desc",
    }
    if CROSSREF_MAILTO:
        params["mailto"] = CROSSREF_MAILTO
    return f"https://api.crossref.org/journals/{urllib.parse.quote(issn)}/works?" + urllib.parse.urlencode(params)


def crossref_item_to_paper(item: dict[str, Any], journal: dict[str, Any]) -> dict[str, Any] | None:
    """Crossref 记录 → digest 的 paper 结构（不依赖出版社关键词检索）。"""
    title = clean_text(item.get("title"))
    doi = normalize_doi(item.get("DOI"))
    if not title or is_excluded_title(title):
        return None
    abstract = clean_text(item.get("abstract"))
    if abstract.lower().startswith("abstract"):
        abstract = re.sub(r"^abstract[\s:：]*", "", abstract, flags=re.I).strip()
    abstract = clean_text(re.sub(r"<[^>]+>", " ", abstract))
    subjects = [clean_text(value) for value in item.get("subject", []) if clean_text(value)]
    hits, score = keyword_hits(title, abstract, subjects)
    published = crossref_date(item)
    return {
        "title": title,
        "doi": doi,
        "url": doi_url(doi) or clean_text(item.get("URL")),
        "publisher": clean_text(item.get("publisher")),
        "publisher_key": "",
        "crossref_publisher": clean_text(item.get("publisher")),
        "journal": clean_text(item.get("container-title")) or journal["name"],
        "journal_issn": journal["issn"],
        "journal_priority": journal.get("priority", ""),
        "published_date": published,
        "authors": format_authors(item.get("author")),
        "abstract": abstract,
        "abstract_en": abstract,
        "abstract_source": "Crossref" if abstract else "",
        "subjects": subjects,
        "keyword_hits": hits,
        "query_term": "",
        "metadata_match_confidence": "journal-issn",
        "relevance_score": score,
        "priority": priority_for(score, abstract),
        "openalex_id": "",
        "openalex_url": "",
        "open_access_url": "",
        "pdf_url": "",
        "source": "Crossref",
    }


def _norm_words(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()


def _strict_hit_terms(text: str) -> list[str]:
    """返回 text 中命中的英文检索词（词边界 + 复数），分层判定与评分共用同一套规则。"""
    padded = f" {_norm_words(text)} "
    found: list[str] = []
    for group in KEYWORD_GROUPS:
        for term in group["terms"]:
            words = _norm_words(term).split()
            if not words:
                continue
            pattern = r"\b" + r"\s+".join(re.escape(word) for word in words) + r"(?:s|es)?\b"
            if re.search(pattern, padded):
                found.append(term)
    return found


def keyword_hits_strict(title: str, abstract: str) -> tuple[list[str], int]:
    """带词边界的多词组匹配，供期刊模式使用。

    普通模式沿用子串匹配（`term in text`），因为 Crossref 查询本身已经把主题限定住了。
    期刊模式是对整刊做二次过滤，整刊里大量无关论文，子串匹配会把
    "concrete implementation"（计算机语境）这类表述算成命中，必须上词边界。
    允许名词复数（s/es）后缀。标题命中 +3、摘要命中 +2，与拆分前完全一致。
    """
    title_terms = _strict_hit_terms(title)
    abstract_terms = _strict_hit_terms(abstract)
    hits = [
        group["label"] for group in KEYWORD_GROUPS
        if any(term in title_terms or term in abstract_terms for term in group["terms"])
    ]
    return hits, 3 * len(title_terms) + 2 * len(abstract_terms)


TIER_LABELS = {
    "A": "A 直接关联",
    "B": "B 方法参考",
    "C": "C 扩展待核",
}
EVIDENCE_FULLTEXT = "原文核对"
EVIDENCE_PENDING = "待原文核对"
EVIDENCE_ABSTRACT = "摘要核对"
EVIDENCE_TITLE = "题名筛选"


def classify_tier(paper: dict[str, Any]) -> str:
    """相关度分层：A 标题直击主题，B 仅摘要命中，C 无摘要/预印本只能题录级核对。

    这是相关度分层，不是论文质量评分；与「深度解读/题录速览」也不是同一维度。
    全收模式（journal_keep_all）下会有大量未命中任何方向词的论文，
    它们同属清单内期刊但不在核心方向上，归 C（扩展待核），
    这样 A/B 仍只留给真正命中的条目，分层才有区分度。
    """
    if paper.get("source_type") == "preprint" or not clean_text(paper.get("abstract_en")):
        return "C"
    if not paper.get("keyword_hits"):
        return "C"
    if _strict_hit_terms(clean_text(paper.get("title"))):
        return "A"
    return "B"


def suggest_evidence_level(paper: dict[str, Any], fulltext_pdf: str = "") -> str:
    """证据强度的建议值；只有 agent 真读了 PDF 才能把「待原文核对」升级为「原文核对」。"""
    if fulltext_pdf:
        return EVIDENCE_PENDING
    if clean_text(paper.get("abstract_en")):
        return EVIDENCE_ABSTRACT
    return EVIDENCE_TITLE


def fulltext_pdf_for(paper: dict[str, Any], inbox_dir: Path) -> str:
    """在 fulltext-inbox 里按规范文件名 / DOI / 标题前词找 PDF，返回绝对路径或空串。"""
    try:
        candidates = sorted(inbox_dir.glob("*.pdf")) + sorted(inbox_dir.glob("*.PDF"))
    except OSError:
        return ""
    if not candidates:
        return ""

    filename = clean_text(paper.get("filename"))
    doi_words = _norm_words(normalize_doi(paper.get("doi"))).split()
    title_words = _norm_words(clean_text(paper.get("title"))).split()[:4]
    for pdf in candidates:
        stem = _norm_words(pdf.stem)
        if filename and stem == _norm_words(Path(filename).stem):
            return str(pdf.resolve())
        if doi_words and len(doi_words) >= 3 and all(word in stem.split() for word in doi_words):
            return str(pdf.resolve())
        if title_words and all(word in stem.split() for word in title_words):
            return str(pdf.resolve())
    return ""


def publisher_from_doi(doi: str) -> tuple[str, str]:
    prefix = doi.split("/", 1)[0].strip().lower() if doi else ""
    return DOI_PREFIX_PUBLISHER.get(prefix, ("", ""))


def jats_to_text(value: Any) -> str:
    """Crossref 的 abstract 是 JATS XML，去掉标签再压空白。"""
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def surname_of(name: str) -> str:
    """从 "Given Family" 取姓。仅用于生成文件名，不做学术署名判断。"""
    parts = [part for part in re.split(r"\s+", (name or "").strip()) if part]
    if not parts:
        return ""
    return parts[-1]


def build_filename(paper: dict[str, Any]) -> str:
    """生成规范文件名：YYYY_Surname_Title-Slug.pdf（用于保存 PDF / 归档）。"""
    year = (clean_text(paper.get("published_date")) or "")[:4] or "0000"
    family = ""
    for author in paper.get("authors_full") or []:
        candidate = clean_text(author.get("family")) or surname_of(author.get("name", ""))
        if candidate:
            family = candidate
            break
    if not family:
        # 出版社模式的 paper 只有 "A; B; C. et al." 这样的展示串，没有结构化作者。
        first_author = (clean_text(paper.get("authors")) or "").split(";")[0].strip()
        family = surname_of(first_author)
    family = re.sub(r"[^A-Za-z0-9]+", "", family) or "Unknown"
    words = re.sub(r"[^0-9A-Za-z]+", " ", clean_text(paper.get("title"))).split()
    slug = "-".join(words[:8])[:60].strip("-") or "untitled"
    return f"{year}_{family}_{slug}.pdf"


def normalize_openalex_work(work: dict[str, Any], journal: dict[str, Any]) -> dict[str, Any] | None:
    """把 OpenAlex work 归一化成 digest 的 paper 结构。"""
    title = clean_text(work.get("title"))
    if not title or is_excluded_title(title):
        return None
    work_type = clean_text(work.get("type"))
    if work_type and work_type not in {"article", "review", "preprint", "letter", "book-chapter"}:
        return None

    doi = normalize_doi(work.get("doi"))
    abstract_en = inverted_abstract(work.get("abstract_inverted_index"))

    authors_full: list[dict[str, Any]] = []
    for authorship in work.get("authorships") or []:
        if not isinstance(authorship, dict):
            continue
        person = authorship.get("author") if isinstance(authorship.get("author"), dict) else {}
        name = clean_text(person.get("display_name"))
        if not name:
            continue
        institutions: list[str] = []
        countries: list[str] = []
        for inst in authorship.get("institutions") or []:
            if not isinstance(inst, dict):
                continue
            display = clean_text(inst.get("display_name"))
            if display:
                institutions.append(display)
            code = clean_text(inst.get("country_code"))
            if code:
                countries.append(code)
        authors_full.append(
            {
                "name": name,
                "family": surname_of(name),
                "position": clean_text(authorship.get("author_position")),
                "is_corresponding": bool(authorship.get("is_corresponding")),
                "institutions": list(dict.fromkeys(institutions)),
                "countries": list(dict.fromkeys(countries)),
            }
        )

    affiliations: list[str] = []
    for author in authors_full:
        for inst in author["institutions"]:
            if inst not in affiliations:
                affiliations.append(inst)

    first_affil = authors_full[0]["institutions"][0] if authors_full and authors_full[0]["institutions"] else ""
    corresponding = [
        {"name": author["name"], "institutions": author["institutions"]}
        for author in authors_full
        if author["is_corresponding"]
    ]

    topics: list[str] = []
    primary_topic = work.get("primary_topic") if isinstance(work.get("primary_topic"), dict) else {}
    for key in ("display_name",):
        value = clean_text(primary_topic.get(key))
        if value:
            topics.append(value)
    for topic in work.get("topics") or []:
        if isinstance(topic, dict):
            value = clean_text(topic.get("display_name"))
            if value and value not in topics:
                topics.append(value)
    for concept in work.get("concepts") or []:
        if isinstance(concept, dict):
            value = clean_text(concept.get("display_name"))
            if value and value not in topics:
                topics.append(value)

    primary_location = work.get("primary_location") if isinstance(work.get("primary_location"), dict) else {}
    best_oa = work.get("best_oa_location") if isinstance(work.get("best_oa_location"), dict) else {}
    source = primary_location.get("source") if isinstance(primary_location.get("source"), dict) else {}
    journal_name = clean_text(source.get("display_name")) or journal["name"]
    landing = clean_text(primary_location.get("landing_page_url"))
    pdf = clean_text(best_oa.get("pdf_url")) or clean_text(primary_location.get("pdf_url"))

    hits, score = keyword_hits_strict(title, abstract_en)
    publisher_key, publisher_display = publisher_from_doi(doi)

    paper = {
        "title": title,
        "doi": doi,
        "url": doi_url(doi) or landing,
        "publisher": publisher_display or journal_name,
        "publisher_key": publisher_key,
        "crossref_publisher": "",
        "journal": journal_name,
        "issn": journal["issn"],
        "published_date": clean_text(work.get("publication_date")),
        "authors": format_authors(
            [{"name": author["name"]} for author in authors_full]
        ),
        "authors_full": authors_full,
        "affiliations": affiliations,
        "first_author_affiliation": first_affil,
        "corresponding_authors": corresponding,
        "abstract": abstract_en,
        "abstract_en": abstract_en,
        "abstract_zh": "",
        "abstract_source": "OpenAlex" if abstract_en else "",
        "abstract_status": "found" if abstract_en else "missing",
        "innovations": [],
        "subjects": topics,
        "keyword_hits": hits,
        "query_term": "",
        "metadata_match_confidence": "direct" if hits else "query-only",
        "relevance_score": score,
        "priority": priority_for(score, abstract_en),
        "openalex_id": clean_text(work.get("id")),
        "openalex_url": clean_text(work.get("id")),
        "open_access_url": landing,
        "pdf_url": pdf,
        "source": "OpenAlex",
        "source_type": "journal",
    }
    paper["filename"] = build_filename(paper)
    return paper


def backfill_abstract_crossref(paper: dict[str, Any]) -> dict[str, Any]:
    """OpenAlex 没给摘要时回查 Crossref 单篇（含作者单位）。"""
    doi = clean_text(paper.get("doi"))
    if not doi or paper.get("abstract_en"):
        return paper
    try:
        payload = http_json(
            "https://api.crossref.org/works/" + urllib.parse.quote(doi, safe="/"),
            retries=2,
        )
    except Exception:  # noqa: BLE001 - 补全失败不影响主流程
        return paper
    item = payload.get("message") if isinstance(payload.get("message"), dict) else {}
    abstract = jats_to_text(item.get("abstract"))
    if abstract:
        paper["abstract_en"] = abstract
        paper["abstract"] = abstract
        paper["abstract_source"] = "Crossref"
        paper["abstract_status"] = "found"
        hits, score = keyword_hits_strict(paper["title"], abstract)
        if hits:
            paper["keyword_hits"] = hits
            paper["relevance_score"] = score
            paper["metadata_match_confidence"] = "direct"
        paper["priority"] = priority_for(paper["relevance_score"], abstract)
    if not paper.get("affiliations"):
        affiliations: list[str] = []
        for author in item.get("author") or []:
            if not isinstance(author, dict):
                continue
            for aff in author.get("affiliation") or []:
                name = clean_text(aff.get("name")) if isinstance(aff, dict) else ""
                if name and name not in affiliations:
                    affiliations.append(name)
        if affiliations:
            paper["affiliations"] = affiliations
            paper["first_author_affiliation"] = affiliations[0]
    return paper


def elsevier_api_json(endpoint: str, doi: str, *, timeout: int = 30) -> dict[str, Any] | None:
    """调 Elsevier 官方接口，返回解析后的 JSON；无 key、无权限、未收录一律返回 None。

    实测要点（2026-11 于本机）：
    - 带 key 正常返回 200；假 key 返回 401；Elsevier 侧未收录返回 404。
    - /content/article/doi/{doi} 的 coredata['dc:description'] 就是摘要原文，
      对在版（in-press）文章同样有效，这是唯一稳定拿到 Elsevier 摘要的路径。
    - /content/abstract/doi/{doi} 不含摘要（那是需要机构订阅的 META_ABS 视图），
      但带 affiliation 列表，用于补作者单位。
    """
    if not ELSEVIER_API_KEY:
        return None
    url = f"{ELSEVIER_API_HOST}/{endpoint}/doi/{urllib.parse.quote(doi, safe='/')}"
    headers = {
        "X-ELS-APIKey": ELSEVIER_API_KEY,
        "Accept": "application/json",
        "User-Agent": user_agent(),
    }
    try:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        # 401/403 = key 无效或未授权，这个必须计数并上浮到统计里；
        # 404 = Elsevier 未收录该 DOI，属正常，静默跳过即可。
        if exc.code in (401, 403):
            with _ELSEVIER_AUTH_LOCK:
                ELSEVIER_AUTH_STATE["failures"] += 1
                ELSEVIER_AUTH_STATE["status"] = exc.code
        return None
    except Exception:  # noqa: BLE001 - 该网络下 urllib 偶发握手失败，交给 curl 兜底
        pass
    cmd = ["curl", "-sS", "--max-time", str(timeout)]
    for name, value in headers.items():
        cmd.extend(["-H", f"{name}: {value}"])
    cmd.append(url)
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout + 15
        )
    except (OSError, subprocess.SubprocessError):
        return None
    body = (proc.stdout or "").strip()
    if not body or body.startswith('{"service-error"'):
        return None
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return None


def elsevier_affiliations(doi: str) -> list[str]:
    payload = elsevier_api_json("abstract", doi)
    if not payload:
        return []
    record = payload.get("abstracts-retrieval-response") or {}
    entries = record.get("affiliation")
    if isinstance(entries, dict):
        entries = [entries]
    names: list[str] = []
    for entry in entries or []:
        name = clean_text(entry.get("affilname")) if isinstance(entry, dict) else ""
        if name and name not in names:
            names.append(name)
    return names


def backfill_elsevier(paper: dict[str, Any]) -> dict[str, Any]:
    """Elsevier 论文缺摘要/缺单位时走官方接口补齐。只处理 10.1016/ 前缀。"""
    doi = clean_text(paper.get("doi"))
    if not doi or not ELSEVIER_API_KEY or not doi.lower().startswith(ELSEVIER_DOI_PREFIX):
        return paper
    need_abstract = not paper.get("abstract_en")
    need_affiliation = not paper.get("first_author_affiliation")
    if not need_abstract and not need_affiliation:
        return paper

    if need_abstract:
        payload = elsevier_api_json("article", doi)
        record = (payload or {}).get("full-text-retrieval-response") or {}
        coredata = record.get("coredata") or {}
        abstract = " ".join(clean_text(coredata.get("dc:description")).split())
        if abstract:
            paper["abstract_en"] = abstract
            paper["abstract"] = abstract
            paper["abstract_source"] = "Elsevier"
            paper["abstract_status"] = "found"
            hits, score = keyword_hits_strict(paper["title"], abstract)
            if hits and not paper.get("keyword_hits"):
                paper["keyword_hits"] = hits
                paper["relevance_score"] = score
                paper["metadata_match_confidence"] = "direct"
            paper["priority"] = priority_for(paper.get("relevance_score", 0), abstract)
            if not paper.get("authors"):
                creators = coredata.get("dc:creator") or []
                if isinstance(creators, dict):
                    creators = [creators]
                names: list[str] = []
                for creator in creators:
                    raw = clean_text(creator.get("$")) if isinstance(creator, dict) else clean_text(creator)
                    if not raw:
                        continue
                    if "," in raw:
                        family, given = raw.split(",", 1)
                        raw = f"{given.strip()} {family.strip()}".strip()
                    names.append(raw)
                if names:
                    paper["authors"] = "; ".join(names)
                    # build_filename 期望 authors_full 是 [{"family": ..., "name": ...}]，
                    # 这里补一个 name 字段即可（surname_of 会取末词作姓）。
                    paper["authors_full"] = [{"name": name} for name in names]

    if not paper.get("first_author_affiliation"):
        names = elsevier_affiliations(doi)
        if names:
            paper["affiliations"] = names
            paper["first_author_affiliation"] = names[0]
    return paper


def journal_stage_rule(journal: dict[str, Any]) -> str:
    """这本刊走哪一档：keep_all 全收 / keyword 需关键词命中 / title 需标题命中。"""
    priority = (journal.get("priority") or "").upper()
    if JOURNAL_STAGE_RULES:
        return JOURNAL_STAGE_RULES.get(priority) or JOURNAL_STAGE_RULES.get("default") or "keyword"
    return "keep_all" if JOURNAL_KEEP_ALL else "keyword"


def fetch_journal_mode(
    args: argparse.Namespace, from_date: str, until_date: str, seen_keys: set[str]
) -> tuple[list[dict[str, Any]], list[dict[str, str]], list[dict[str, Any]], dict[str, int]]:
    """按 ISSN 锁定期刊，整刊取回后按优先级分档过滤、排序，再按每日上限截断。"""
    papers_by_key: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, str]] = []
    stats: list[dict[str, Any]] = []
    scanned = 0
    source = JOURNAL_SOURCE if JOURNAL_SOURCE in {"crossref_created", "openalex"} else "openalex"

    for journal in JOURNAL_FILTERS:
        fetched = 0
        rule = journal_stage_rule(journal)
        if source == "crossref_created":
            url = crossref_journal_url(journal["issn"], from_date, until_date, rows=200)
            try:
                payload = http_json(url, retries=3, delay=1.0)
                items = ((payload.get("message") or {}).get("items") or [])
            except Exception as exc:  # noqa: BLE001
                errors.append({"source": "Crossref", "journal": journal["name"], "page": "1", "error": str(exc)})
                items = []
            fetched = len(items)
            scanned += fetched
            for item in items:
                if not isinstance(item, dict):
                    continue
                paper = crossref_item_to_paper(item, journal)
                if not paper:
                    continue
                key = f"doi:{paper['doi']}" if paper["doi"] else f"title:{paper['title'].lower()}"
                if key in seen_keys and not args.include_seen:
                    continue
                paper["state_key"] = key
                paper["stage_rule"] = rule
                existing = papers_by_key.get(key)
                if not existing or paper["relevance_score"] > existing["relevance_score"]:
                    papers_by_key[key] = paper
            time.sleep(max(args.sleep, 0.15))
        else:
            for page in range(1, OPENALEX_MAX_PAGES + 1):
                url = openalex_journal_url(journal["issn"], from_date, until_date, page)
                try:
                    payload = http_json(url, retries=3, delay=1.0)
                except Exception as exc:  # noqa: BLE001
                    errors.append(
                        {"source": "OpenAlex", "journal": journal["name"], "page": str(page), "error": str(exc)}
                    )
                    break
                results = payload.get("results") or []
                if not results:
                    break
                fetched += len(results)
                scanned += len(results)
                for work in results:
                    if not isinstance(work, dict):
                        continue
                    paper = normalize_openalex_work(work, journal)
                    if not paper:
                        continue
                    key = f"doi:{paper['doi']}" if paper["doi"] else f"title:{paper['title'].lower()}"
                    if key in seen_keys and not args.include_seen:
                        continue
                    paper["state_key"] = key
                    paper["journal_priority"] = journal.get("priority", "")
                    paper["stage_rule"] = rule
                    existing = papers_by_key.get(key)
                    if not existing or paper["relevance_score"] > existing["relevance_score"]:
                        papers_by_key[key] = paper
                if len(results) < OPENALEX_PAGE_SIZE:
                    break
                time.sleep(max(args.sleep, 0.3))
        stats.append({
            "journal": journal["name"],
            "issn": journal["issn"],
            "priority": journal.get("priority", ""),
            "rule": rule,
            "scanned": fetched,
        })
        print(
            "[%d/%d] %-4s %-46s %3d 篇  (%s)"
            % (len(stats), len(JOURNAL_FILTERS), journal.get("priority", ""), journal["name"][:46], fetched, rule),
            flush=True,
        )
        time.sleep(max(args.sleep, 0.15))

    # 按档过滤：keep_all 全收、keyword 需关键词命中、title 需标题命中核心词。
    staged: list[dict[str, Any]] = []
    dropped = 0
    cross_domain = 0
    for paper in papers_by_key.values():
        if is_cross_domain(paper.get("title", "")):
            cross_domain += 1
            continue
        pri = (paper.get("journal_priority") or "").upper()
        rule = paper.get("stage_rule") or (JOURNAL_STAGE_RULES.get(pri) if JOURNAL_STAGE_RULES else None)
        if not rule:
            rule = "keep_all" if JOURNAL_KEEP_ALL else "keyword"
        if rule == "title":
            passed = title_hits_keyword(paper.get("title", ""))
        elif rule == "keyword":
            passed = bool(paper.get("keyword_hits"))
        else:
            passed = True
        if passed:
            staged.append(paper)
        else:
            dropped += 1

    # 排序：优先级 P0→P2，其次标题命中，再次相关度；同级内按发表日期倒序。
    priority_order = {"P0": 0, "P1": 1, "P2": 2}
    staged.sort(key=lambda item: item.get("published_date") or "", reverse=True)
    staged.sort(
        key=lambda item: (
            priority_order.get((item.get("journal_priority") or "").upper(), 3),
            0 if title_hits_keyword(item.get("title", "")) else 1,
            -int(item.get("relevance_score") or 0),
        )
    )

    daily_limit = JOURNAL_DAILY_LIMIT or args.max_papers

    # 按档配额，而不是全局取前 N：P0 的文章多，全局截断会把 P1/P2 全挤掉，
    # 结果「90 本全接」实际上只看到十几本 P0 刊。未用满的配额顺延给下一档。
    weights = [("P0", 0.40), ("P1", 0.33), ("P2", 0.27)]
    buckets: dict[str, list[dict[str, Any]]] = {key: [] for key, _ in weights}
    others: list[dict[str, Any]] = []
    for paper in staged:
        key = (paper.get("journal_priority") or "").upper()
        (buckets[key] if key in buckets else others).append(paper)

    quotas: dict[str, int] = {}
    allocated = 0
    for key, weight in weights:
        quota = int(round(daily_limit * weight))
        quotas[key] = quota
        allocated += quota
    if allocated < daily_limit:
        quotas["P0"] += daily_limit - allocated

    selected: list[dict[str, Any]] = []
    carry = 0
    for key, _ in weights:
        want = quotas[key] + carry
        take = buckets[key][:want]
        selected.extend(take)
        carry = want - len(take)
    # 名额只向下顺延会把余量作废：P1/P2 见底时（周日、或关键词档已被前几日吃干），
    # 剩下的名额回不到 P0，于是限额 30 只入库十几篇，而 P0 池还压着一百多篇。
    # 这里把剩余名额回填给仍有余量的档位，P0 优先。
    if carry:
        used = {id(item) for item in selected}
        for key in ("P0", "P1", "P2"):
            if carry <= 0:
                break
            rest = [item for item in (buckets.get(key) or []) if id(item) not in used]
            if not rest:
                continue
            take = rest[:carry]
            selected.extend(take)
            used.update(id(item) for item in take)
            carry -= len(take)
        if carry > 0 and others:
            rest = [item for item in others if id(item) not in used]
            take = rest[:carry]
            selected.extend(take)
            carry -= len(take)

    picked = {id(item) for item in selected}
    pending = [item for item in staged if id(item) not in picked]

    # 候选池落盘：截断只影响当日入库，被挤出的不丢，第二天 --include-seen 能补进来。
    pending_file = ""
    if pending:
        try:
            out_dir = Path(args.output_dir)
            pending_dir = out_dir / "pending"
            pending_dir.mkdir(parents=True, exist_ok=True)
            pending_path = pending_dir / f"{until_date}.json"
            keep_fields = (
                "doi", "title", "journal", "journal_priority", "stage_rule", "published_date",
                "authors", "abstract_en", "abstract_zh", "url", "pdf_url", "keywords",
                "keywords_text", "tier", "relevance_score", "keyword_hits", "publisher",
                "affiliations", "innovations", "evidence_level", "article_id",
            )
            full = [{k: item.get(k) for k in keep_fields if k in item} for item in pending]
            write_json(pending_path, {"date": until_date, "count": len(full), "papers": full})
            pending_file = str(pending_path)
        except Exception as exc:  # noqa: BLE001 - 候选池落盘失败不该中断抓取
            print(f"[期刊模式] 候选池写入失败：{exc}")

    # 只给最终入库的那些补摘要，量从几百篇降到几十篇，耗时可控；支持按域名限速并发与 DOI 缓存。
    if len(selected) > 40:
        print(f"[期刊模式] {len(selected)} 篇待补摘要，并发请求出版商接口（workers={getattr(args, 'workers', DEFAULT_WORKERS)}）。")
    workers = max(1, int(getattr(args, "workers", DEFAULT_WORKERS) or 1))
    min_gap = max(args.sleep, 0.2)

    def _backfill_one(paper: dict[str, Any]) -> bool:
        before = bool(paper.get("abstract_en"))
        if _DOI_CACHE is not None and _DOI_CACHE.apply_abstract(paper):
            if "Unknown" in (paper.get("filename") or ""):
                paper["filename"] = build_filename(paper)
            return (not before) and bool(paper.get("abstract_en")) and paper.get("abstract_source") == "Elsevier"
        if not paper.get("abstract_en"):
            _RATE_LIMITER.wait("api.crossref.org", min_gap)
            backfill_abstract_crossref(paper)
        need_els = (not paper.get("abstract_en") or not paper.get("first_author_affiliation"))
        if need_els and ELSEVIER_API_KEY and clean_text(paper.get("doi")).lower().startswith(ELSEVIER_DOI_PREFIX):
            _RATE_LIMITER.wait("api.elsevier.com", min_gap)
            backfill_elsevier(paper)
        if _DOI_CACHE is not None:
            _DOI_CACHE.store_abstract(paper)
        if "Unknown" in (paper.get("filename") or ""):
            paper["filename"] = build_filename(paper)
        return (not before) and bool(paper.get("abstract_en")) and paper.get("abstract_source") == "Elsevier"

    elsevier_backfilled = 0
    if workers <= 1 or len(selected) <= 1:
        for paper in selected:
            if _backfill_one(paper):
                elsevier_backfilled += 1
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for got_els in ex.map(_backfill_one, selected):
                if got_els:
                    elsevier_backfilled += 1

    summary = {
        "scanned": scanned,
        "matched": len(staged),
        "dropped_unmatched": dropped,
        "dropped_cross_domain": cross_domain,
        "keep_all": bool(JOURNAL_KEEP_ALL),
        "source": source,
        "journals": len(JOURNAL_FILTERS),
        "daily_limit": daily_limit,
        "quotas": quotas,
        "picked_by_stage": {key: sum(1 for p in selected if (p.get("journal_priority") or "").upper() == key)
                            for key, _ in weights},
        "available_by_stage": {key: len(buckets[key]) for key, _ in weights},
        "overflow": len(pending),
        "pending_file": pending_file,
        "stage_rules": dict(JOURNAL_STAGE_RULES) if JOURNAL_STAGE_RULES else {},
        "with_abstract": sum(1 for paper in selected if paper.get("abstract_en")),
        "elsevier_backfilled": elsevier_backfilled,
        "elsevier_enabled": bool(ELSEVIER_API_KEY),
    }
    if ELSEVIER_AUTH_STATE["failures"]:
        summary["elsevier_auth_failed"] = True
        summary["elsevier_auth_status"] = ELSEVIER_AUTH_STATE["status"]
        errors.append({
            "source": "Elsevier",
            "error": f"key 被拒绝（HTTP {ELSEVIER_AUTH_STATE['status']}，{ELSEVIER_AUTH_STATE['failures']} 次）"
                     "：摘要补全未生效，缺摘要的论文是真缺，不是接口抖动。请核对 elsevier_api_key 是否有效。",
        })
    if source == "crossref_created":
        no_abstract = sum(1 for paper in selected if not paper.get("abstract_en"))
        if no_abstract > len(selected) * 0.5 and selected:
            errors.append({
                "source": "Crossref",
                "error": f"{no_abstract}/{len(selected)} 篇没有摘要：Crossref 对 Wiley/Springer 新文章通常不放摘要，"
                         "激活 OpenAlex API key 后会自动批量补全。",
            })
    return selected, errors, stats, summary


def fetch_publisher_mode(
    args: argparse.Namespace,
    window_from: dt.datetime,
    window_until: dt.datetime,
    from_date: str,
    until_date: str,
    seen_keys: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """原有逻辑：按出版社 member ID + 关键词检索 Crossref，再补 arXiv。"""
    papers_by_key: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, str]] = []

    terms = sorted({term for group in KEYWORD_GROUPS for term in group["terms"]})
    for publisher in PUBLISHERS:
        for term in terms:
            url = crossref_query_url(
                publisher["crossref_member"],
                term,
                from_date,
                until_date,
                args.rows,
                publisher.get("crossref_date_mode", "pub-date"),
            )
            try:
                payload = http_json(url)
                items = payload.get("message", {}).get("items", [])
            except Exception as exc:  # noqa: BLE001 - record partial failures for digest transparency.
                errors.append({"source": "Crossref", "publisher": publisher["display"], "term": term, "error": str(exc)})
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                paper = normalize_crossref_item(item, publisher, term)
                if not paper:
                    continue
                key = paper["doi"] or f"{paper['title'].lower()}|{paper.get('journal', '').lower()}|{paper.get('published_date', '')}"
                state_key = f"doi:{paper['doi']}" if paper["doi"] else f"title:{key}"
                if state_key in seen_keys and not args.include_seen:
                    continue
                paper["state_key"] = state_key
                existing = papers_by_key.get(key)
                if not existing or paper["relevance_score"] > existing["relevance_score"]:
                    papers_by_key[key] = paper
            time.sleep(args.sleep)

    if args.include_arxiv:
        arxiv_papers, arxiv_errors = fetch_arxiv_papers(args, window_from, window_until, seen_keys)
        errors.extend(arxiv_errors)
        for paper in arxiv_papers:
            papers_by_key[paper["state_key"]] = paper

    papers = sorted(papers_by_key.values(), key=lambda item: (item.get("priority") == "High", item.get("relevance_score", 0), item.get("published_date", "")), reverse=True)
    papers = papers[: args.max_papers]

    for paper in papers:
        doi = paper.get("doi", "")
        if not doi:
            continue
        try:
            payload = http_json(openalex_doi_url(doi), retries=2)
            results = payload.get("results", [])
            if results:
                merge_openalex(paper, results[0])
        except Exception as exc:  # noqa: BLE001
            errors.append({"source": "OpenAlex", "doi": doi, "error": str(exc)})
        time.sleep(args.sleep)

    dropped_query_only = [paper for paper in papers if paper.get("metadata_match_confidence") != "direct"]
    papers = [paper for paper in papers if paper.get("metadata_match_confidence") == "direct" and paper.get("keyword_hits")]
    papers.sort(key=lambda item: (item.get("priority") == "High", item.get("relevance_score", 0), item.get("published_date", "")), reverse=True)
    return papers, errors, {"dropped_query_only": len(dropped_query_only)}


def fetch_candidates(args: argparse.Namespace) -> Path:
    global _DOI_CACHE
    output_dir = Path(args.output_dir)
    state_file = Path(args.state_file)
    use_cache = not bool(getattr(args, "no_cache", False))
    _DOI_CACHE = DoiEnrichmentCache(output_dir / "data" / "doi_cache.json") if use_cache else None
    workers = max(1, int(getattr(args, "workers", DEFAULT_WORKERS) or 1))
    state = read_json(state_file, {})
    now = utc_now()
    if args.from_date:
        window_from = parse_date(args.from_date)
    elif state.get("last_success_utc"):
        window_from = parse_date(state["last_success_utc"])
    else:
        window_from = now - dt.timedelta(days=args.lookback_days)
    if args.until_date:
        window_until = parse_date(args.until_date)
    else:
        window_until = now

    # 期刊模式是对整刊做二次过滤，命中本来就稀少，窗口给足（默认 30 天）才有东西可看。
    if JOURNAL_FILTERS and not args.from_date:
        journal_from = window_until - dt.timedelta(days=max(args.lookback_days, JOURNAL_LOOKBACK_DAYS))
        if journal_from < window_from:
            window_from = journal_from

    from_date = date_only(window_from)
    until_date = date_only(window_until)
    seen_dois = {normalize_doi(doi) for doi in state.get("seen_dois", []) if normalize_doi(doi)}
    seen_keys = {str(item) for item in state.get("seen_items", []) if item}
    seen_keys.update(f"doi:{doi}" for doi in seen_dois)

    papers: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    journal_stats: list[dict[str, Any]] = []
    journal_summary: dict[str, Any] = {}
    dropped_query_only = 0

    if JOURNAL_FILTERS:
        papers, journal_errors, journal_stats, journal_summary = fetch_journal_mode(
            args, from_date, until_date, seen_keys
        )
        errors.extend(journal_errors)

    if not JOURNAL_FILTERS or JOURNAL_MODE == "augment":
        publisher_papers, publisher_errors, publisher_summary = fetch_publisher_mode(
            args, window_from, window_until, from_date, until_date, seen_keys
        )
        errors.extend(publisher_errors)
        dropped_query_only = int(publisher_summary.get("dropped_query_only", 0))
        if JOURNAL_FILTERS:
            existing = {
                f"doi:{paper['doi']}" if paper.get("doi") else f"title:{paper['title'].lower()}"
                for paper in papers
            }
            for paper in publisher_papers:
                key = f"doi:{paper['doi']}" if paper.get("doi") else f"title:{paper['title'].lower()}"
                if key not in existing:
                    papers.append(paper)
                    existing.add(key)
        else:
            papers = publisher_papers

    # 出版社模式同样给 Elsevier 论文补摘要与单位：Crossref 对 Elsevier 新论文常返回空。
    def _elsevier_one(paper: dict[str, Any]) -> None:
        if paper.get("abstract_en") and paper.get("first_author_affiliation"):
            return
        if _DOI_CACHE is not None and _DOI_CACHE.apply_abstract(paper):
            if paper.get("abstract_en") and paper.get("first_author_affiliation"):
                return
        if ELSEVIER_API_KEY and clean_text(paper.get("doi")).lower().startswith(ELSEVIER_DOI_PREFIX):
            _RATE_LIMITER.wait("api.elsevier.com", 0.25)
            backfill_elsevier(paper)
            if _DOI_CACHE is not None:
                _DOI_CACHE.store_abstract(paper)

    if workers <= 1 or len(papers) <= 1:
        for paper in papers:
            _elsevier_one(paper)
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(_elsevier_one, papers))

    # 期刊模式已在 fetch_journal_mode 里记过一条，这里只补出版社模式漏掉的，避免重复。
    if ELSEVIER_AUTH_STATE["failures"] and not any(
        str(item.get("source", "")).lower() == "elsevier" for item in errors
    ):
        errors.append({
            "source": "Elsevier",
            "error": f"key 被拒绝（HTTP {ELSEVIER_AUTH_STATE['status']}，{ELSEVIER_AUTH_STATE['failures']} 次）"
                     "：摘要补全未生效，缺摘要的论文是真缺，不是接口抖动。请核对 elsevier_api_key 是否有效。",
        })

    papers = [normalize_links(paper) for paper in papers]
    inbox_dir = output_dir / "fulltext-inbox"

    def _enrich_oa_one(paper: dict[str, Any]) -> None:
        if _DOI_CACHE is None or not _DOI_CACHE.apply_oa(paper):
            _RATE_LIMITER.wait("api.unpaywall.org", 0.25)
            enrich_open_access(paper)
            if _DOI_CACHE is not None:
                _DOI_CACHE.store_oa(paper)
        # 出版社模式原本不带 abstract_status / abstract_en，这里统一成期刊模式的字段形状，
        # 否则归档环节按 abstract_status 分档会直接 KeyError。
        abstract_text = clean_text(paper.get("abstract_en")) or clean_text(paper.get("abstract"))
        paper["abstract_en"] = abstract_text
        paper["abstract"] = abstract_text
        paper["abstract_status"] = "found" if abstract_text else "missing"
        paper.setdefault("affiliations", [])
        paper.setdefault("first_author_affiliation", "")
        paper.setdefault("corresponding_authors", [])
        if not paper.get("filename"):
            paper["filename"] = build_filename(paper)

        # A/B/C 分层 + 证据等级：分层由脚本定；证据等级默认只是建议，
        # 「原文核对」必须由 agent 真读了 fulltext-inbox 的 PDF 后在归档里改写。
        paper["fulltext_pdf"] = fulltext_pdf_for(paper, inbox_dir)
        paper["tier"] = classify_tier(paper)
        paper["tier_label"] = TIER_LABELS[paper["tier"]]
        paper["evidence_level"] = suggest_evidence_level(paper, paper["fulltext_pdf"])

    if workers <= 1 or len(papers) <= 1:
        for paper in papers:
            _enrich_oa_one(paper)
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(_enrich_oa_one, papers))

    if _DOI_CACHE is not None:
        try:
            _DOI_CACHE.save()
        except OSError:
            pass

    tier_summary = {code: sum(1 for paper in papers if paper.get("tier") == code) for code in TIER_LABELS}
    evidence_summary: dict[str, int] = {}
    for paper in papers:
        level = paper.get("evidence_level") or EVIDENCE_TITLE
        evidence_summary[level] = evidence_summary.get(level, 0) + 1

    run_utc = window_until.astimezone(dt.timezone.utc)
    run_id = run_utc.strftime("%Y-%m-%d")
    run_stamp = run_utc.strftime("%Y-%m-%dT%H%M%SZ")
    output_path = output_dir / "data" / f"{run_stamp}.json"
    payload = {
        "run_id": run_id,
        "run_stamp": run_stamp,
        "created_utc": now.isoformat(),
        "recipient_email": RECIPIENT_EMAIL,
        "language": LANGUAGE,
        "timezone": TIMEZONE,
        "schedule_time": SCHEDULE_TIME,
        "window_from_utc": window_from.isoformat(),
        "window_until_utc": window_until.isoformat(),
        "window_from_date": from_date,
        "window_until_date": until_date,
        "keywords": KEYWORD_GROUPS,
        "journal_mode": JOURNAL_MODE if JOURNAL_FILTERS else "",
        "journal_filters": JOURNAL_FILTERS,
        "journal_stats": journal_stats,
        "journal_summary": journal_summary,
        "tier_summary": tier_summary,
        "evidence_summary": evidence_summary,
        "tier_labels": TIER_LABELS,
        "publishers": [
            *PUBLISHERS,
            *([{"key": "arxiv", "display": "arXiv", "source_type": "preprint", "url": "https://arxiv.org/"}] if args.include_arxiv and not JOURNAL_FILTERS else []),
        ],
        "papers": papers,
        "errors": errors,
        "dropped_query_only_count": dropped_query_only,
        "notes": [
            "AI interpretation must be based only on title, abstract, keywords, and metadata in this JSON.",
            "Do not infer research goals, methods, or results when abstract is missing.",
            "Every paper has cite_link (DOI landing page when available, otherwise arXiv/OpenAlex). Render it as a Markdown link in the digest and email.",
            "pdf_access tells you whether a PDF link is actually usable: open/preprint = downloadable, preprint-only = only a green manuscript (e.g. SSRN), subscription = paywalled, unknown = not yet indexed by Unpaywall. Label the digest accordingly and never imply a paywalled PDF is free.",
            "Each paper has filename = YYYY_Surname_Title-Slug.pdf. Show it so the reader can save the PDF under the same name.",
            "authors_full carries per-author institutions and is_corresponding; affiliations is the deduplicated institution list. Report the FIRST author's institution, and the corresponding author's when it differs — never merge institutions across authors.",
            "abstract_en is the publisher/OpenAlex abstract verbatim. Never translate it incorrectly or shorten it silently.",
            "Each paper has tier (A/B/C) and tier_label, based on where the keyword hit and whether an abstract exists. This is a relevance tier, NOT a quality score; never use it to exclude a paper that matched.",
            "Each paper has evidence_level: 原文核对 / 待原文核对 / 摘要核对 / 题名筛选. The script sets it from abstract availability and whether fulltext-inbox holds a matching PDF. You may write 原文核对 ONLY if you actually read that PDF and the Chinese interpretation is grounded in it; a matching file you did not read stays 待原文核对. Never upgrade it just because a PDF exists.",
            "Copy tier_label and evidence_level into the archive as `- **分层**：...` and `- **证据等级**：...` so the mail renderer can show them. The mail header counts are derived from those lines.",
            "You must fill abstract_zh and innovations yourself: abstract_zh = a 3-sentence Chinese summary following exactly the problem -> method -> finding order; innovations = 2-3 bullets, each one concrete claim from the abstract. When abstract_status is missing, set abstract_zh to an empty string, innovations to [], and write the Chinese line '摘要暂缺（出版商未开放）' instead of inventing content.",
        ],
    }
    write_json(output_path, payload)
    print(str(output_path.resolve()))
    return output_path


def mark_success(args: argparse.Namespace) -> None:
    state_file = Path(args.state_file)
    data_file = Path(args.data_file)
    state = read_json(state_file, {})
    payload = read_json(data_file, {})
    seen = {normalize_doi(doi) for doi in state.get("seen_dois", []) if normalize_doi(doi)}
    seen_items = {str(item) for item in state.get("seen_items", []) if item}
    for paper in payload.get("papers", []):
        doi = normalize_doi(paper.get("doi"))
        if doi:
            seen.add(doi)
            seen_items.add(f"doi:{doi}")
        state_key = clean_text(paper.get("state_key"))
        if state_key:
            seen_items.add(state_key)
    state.update(
        {
            "last_success_utc": payload.get("window_until_utc") or utc_now().isoformat(),
            "last_run_id": payload.get("run_id"),
            "last_data_file": str(data_file.resolve()),
            "last_digest_file": str(Path(args.digest_file).resolve()) if args.digest_file else "",
            "last_email_status": args.email_status,
            "updated_utc": utc_now().isoformat(),
            "seen_dois": sorted(seen)[-2000:],
            "seen_items": sorted(seen_items)[-3000:],
        }
    )
    write_json(state_file, state)
    print(str(state_file.resolve()))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fetch daily literature digest candidates.")
    parser.add_argument("--config", help="Path to daily-literature-digest.config.json.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    fetch = subparsers.add_parser("fetch", help="Fetch candidate papers and write JSON.")
    fetch.add_argument("--output-dir")
    fetch.add_argument("--state-file")
    fetch.add_argument("--lookback-days", type=int)
    fetch.add_argument("--from-date", help="UTC ISO timestamp or date for forced start.")
    fetch.add_argument("--until-date", help="UTC ISO timestamp or date for forced end.")
    fetch.add_argument("--rows", type=int, help="Crossref rows per publisher/keyword query.")
    fetch.add_argument("--arxiv-rows", type=int, help="arXiv rows per keyword query.")
    fetch.add_argument("--max-papers", type=int)
    fetch.add_argument("--sleep", type=float)
    fetch.add_argument("--include-arxiv", dest="include_arxiv", action="store_true", default=None)
    fetch.add_argument("--no-arxiv", dest="include_arxiv", action="store_false")
    fetch.add_argument("--include-seen", action="store_true")
    fetch.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="Concurrent enrichment workers (default 4; 1 for serial).")
    fetch.add_argument("--no-cache", action="store_true", help="Disable local DOI enrichment cache.")
    fetch.set_defaults(func=fetch_candidates)

    success = subparsers.add_parser("mark-success", help="Update state after a digest is generated.")
    success.add_argument("--state-file")
    success.add_argument("--data-file", required=True)
    success.add_argument("--digest-file", default="")
    success.add_argument("--email-status", choices=["sent", "failed", "not-configured", "skipped"], default="skipped")
    success.set_defaults(func=mark_success)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    apply_runtime_config(args)
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

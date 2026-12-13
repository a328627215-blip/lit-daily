#!/usr/bin/env python3
"""把每日文献归档 Markdown 渲染为单文件交互式 HTML 报告。

交互功能对标用户的「文献检索.html」：分层卡片浏览、全文搜索、层级/期刊/
证据/关键词多维筛选、主题分布条形图、分页、证据与摘要折叠、URL 锚点跳转。
与 markdown_to_email.py 共用 Markdown 解析，保证邮件 / Word / 网页同源。

用法：
  python digest_to_web.py <归档.md> <输出.html> [--data-file <抓取JSON>]
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
from collections import Counter
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import markdown_to_email as m2e  # noqa: E402

DOI_RE = re.compile(r"10\.\d{4,9}/\S+", re.I)
PDF_RE = re.compile(r"[\w\-.]+\.pdf", re.I)


def plain(text: str) -> str:
    """去掉行内 Markdown 标记，得到可显示的纯文本。"""
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text or "")
    return text.replace("`", "").replace("**", "").strip()


def kv_get(paper: dict, *names: str) -> str:
    for key, value in paper.get("kv", []):
        if key in names:
            return value
    return ""


def parse_meta(meta: str) -> tuple[str, str, str]:
    """从 `期刊 ｜ 日期 ｜ [DOI](url)` 取出期刊、日期、DOI。"""
    parts = [plain(p) for p in (meta or "").split("｜")]
    journal = parts[0] if parts else ""
    date = ""
    doi = ""
    for part in parts[1:]:
        m = DOI_RE.search(part)
        if m and not doi:
            doi = m.group().rstrip("`.,;）)")
        elif re.match(r"^\d{4}-\d{2}-\d{2}$", part):
            date = part
    if not doi:
        m = DOI_RE.search(meta or "")
        if m:
            doi = m.group().rstrip("`.,;）)")
    return journal, date, doi


def parse_quick_line(line: str, fallback_journal: str, fallback_date: str) -> dict:
    """解析题录速览的一行：`标题 · 期刊 · 日期 · 作者（单位） · DOI · 文件名 · PDF`。

    先用强特征把 DOI / 日期 / 文件名 / PDF 标记摘出来，剩下的按原顺序分配期刊与作者。
    期刊默认用节标题兜底，避免 DOI 占位符或作者名被误认成期刊。
    """
    parts = [p.strip() for p in line.split("·")]
    title = parts[0] if parts else line
    doi = filename = pdf = author = aff1 = ""
    date = fallback_date
    rest: list[str] = []
    for part in parts[1:]:
        s = plain(part)
        if not s:
            continue
        m = DOI_RE.search(s)
        if m and not doi:
            doi = m.group().rstrip("`.,;）)")
            continue
        # 占位 DOI（如 10.…/xxx）有 10. 与 / 但不是合法 DOI，不能留作期刊
        if re.match(r"^10\.\S*/\S+", s):
            continue
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            date = s
            continue
        if s.lower().endswith(".pdf") or PDF_RE.fullmatch(s.replace("`", "")):
            filename = s.replace("`", "")
            continue
        if re.match(r"^(?:\[?PDF|开放状态|预印本|需机构|摘要暂缺)", s):
            pdf = plain(s)
            continue
        rest.append(s)

    journal = fallback_journal
    for s in rest:
        if author or re.search(r"[（(][^）)]*[）)]", s):
            if not author:
                author = s
                am = re.match(r"^(.*?)[（(]([^）)]+)[)）]", s)
                if am:
                    author, aff1 = am.group(1).strip(), am.group(2).strip()
            continue
        if not journal or (len(s) < 45 and "10." not in s):
            journal = s

    zh = ""
    m = re.match(r"^(.+?)[（(]([^()（）]*[\u4e00-\u9fff][^()（）]*)[)）]$", title)
    if m and m.group(2) not in ("中文自译",):
        en, zh = m.group(1).strip(), m.group(2).strip()
    else:
        en = re.sub(r"[（(]中文自译[)）]$", "", title).strip()
    return {
        "tier": "C", "evidence": "题名筛选", "quick": True,
        "zh": zh, "en": en, "journal": journal, "date": date, "doi": doi,
        "filename": filename, "authors": author, "aff1": aff1, "corr": "",
        "affs": "", "keywords": "", "pdf": pdf or "摘要暂缺（出版商未开放）",
        "pdf_url": "", "fulltext": "", "abstract_en": "", "abstract_zh": "",
        "innovations": [], "boundary": "",
    }


def topic_list(value: str) -> list[str]:
    if not value:
        return []
    parts = re.split(r"[、,;；/|]+", value)
    return [p.strip() for p in parts if p.strip() and p.strip() != "无"]


def extract(md_text: str, data: dict | None = None) -> dict:
    """从归档 Markdown（可叠加抓取 JSON）提取网页所需的结构化数据。"""
    lines = md_text.splitlines()
    title, subtitle, sections = m2e.split_sections(lines)

    # 抓取 JSON 按 DOI / 英文标题索引，用来补本地 PDF 与开放获取链接
    extra: dict[str, dict] = {}

    def key(doi: str, en_title: str) -> str:
        return (doi or "").lower().strip() or re.sub(r"[^a-z0-9]", "", en_title.lower())

    def title_key(value: str) -> str:
        return "t:" + re.sub(r"[^a-z0-9]", "", (value or "").lower())

    for paper in (data or {}).get("papers", []):
        extra[key(paper.get("doi", ""), paper.get("title", ""))] = paper
        extra[title_key(paper.get("title", ""))] = paper

    def enrich_quick(item: dict) -> dict:
        src = extra.get(key(item.get("doi", ""), item.get("en", ""))) or extra.get(
            title_key(item.get("en", ""))) or {}
        if not src:
            return item
        item["keywords"] = "、".join(src.get("keyword_hits") or [])
        item["fulltext"] = src.get("fulltext_pdf", "") or ""
        item["pdf_url"] = src.get("pdf_url", "") or (
            src.get("oa_landing_url", "") if src.get("pdf_access") in ("open", "preprint") else "")
        for target, field in (("doi", "doi"), ("authors", "authors"),
                              ("aff1", "first_author_affiliation"), ("filename", "filename")):
            if not item.get(target):
                item[target] = src.get(field, "") or ""
        return item

    papers: list[dict] = []
    stats_lines: list[str] = []
    observations: list[str] = []

    for name, body in sections:
        if name.startswith("本期统计"):
            stats_lines = [ln.strip() for ln in body if ln.strip()]
            continue
        if name.startswith("本期观察"):
            observations = [ln.strip()[2:] for ln in body if ln.strip().startswith("- ")]
            continue

        # 期刊节：先按 ### / #### 切块，再分出论文与题录列表
        section_title = name
        sm = re.match(r"^(.+?)（\d+\s*篇）$", section_title)
        if sm:
            section_title = sm.group(1)
        text = re.sub(r"(?m)^\s*-{3,}\s*$", "", "\n".join(body)).strip()
        segments = [c for c in re.split(r"(?m)^(?=#{3,4} )", text) if c.strip().startswith("#")]
        head = re.split(r"(?m)^#{3,4} ", text, maxsplit=1)[0]
        para_intro = [ln.strip() for ln in head.splitlines()
                      if ln.strip() and not ln.strip().startswith(("- ", "|"))]
        date_match = re.search(r"\d{4}-\d{2}-\d{2}", " ".join(para_intro))
        fallback_date = date_match.group() if date_match else ""

        for seg in segments:
            seg_lines = [ln for ln in seg.splitlines() if ln.strip()]
            heading = re.sub(r"^#{3,4}\s+", "", seg_lines[0].strip())
            if m2e.TIER_HEADING.match(heading):
                # 分档标题后常直接跟题录列表，不能丢
                for ln in seg_lines[1:]:
                    s = ln.strip()
                    if s.startswith("- "):
                        papers.append(enrich_quick(
                            parse_quick_line(s[2:], section_title, fallback_date)))
                continue

            parsed = m2e.parse_paper(seg_lines)
            journal, date, doi = parse_meta(parsed.get("meta", ""))
            journal = journal or section_title
            date = date or fallback_date
            src = extra.get(key(doi, parsed.get("en_title", "")), {})
            filename = kv_get(parsed, "文件名") or src.get("filename", "")
            keywords = kv_get(parsed, "关键词命中")
            if not keywords and src.get("keyword_hits"):
                keywords = "、".join(src["keyword_hits"])
            pdf_mark = kv_get(parsed, "PDF")
            fulltext = src.get("fulltext_pdf", "") or ""
            pdf_url = src.get("pdf_url", "") or ""
            if src.get("pdf_access") in ("open", "preprint") and not pdf_url:
                pdf_url = src.get("oa_landing_url", "") or ""
            abstract_zh = parsed.get("abstract_zh", "")
            papers.append({
                "tier": parsed.get("tier") or "C",
                "evidence": parsed.get("evidence") or ("摘要核对" if abstract_zh else "题名筛选"),
                "quick": False,
                "zh": parsed.get("zh_title", ""),
                "en": parsed.get("en_title", ""),
                "journal": journal, "date": date, "doi": doi,
                "filename": filename,
                "authors": kv_get(parsed, "作者"),
                "aff1": kv_get(parsed, "第一作者单位"),
                "corr": kv_get(parsed, "通讯作者"),
                "affs": kv_get(parsed, "全部单位"),
                "keywords": keywords,
                "pdf": pdf_mark or ("PDF 需机构订阅" if src.get("pdf_access") == "subscription" else ""),
                "pdf_url": pdf_url, "fulltext": fulltext,
                "abstract_en": "\n".join(parsed.get("abstract_en", [])),
                "abstract_zh": abstract_zh,
                "innovations": parsed.get("innovations", []),
                "boundary": parsed.get("boundary", ""),
            })

        # 整节只有题录、没有 ### 论文标题的老写法
        if not any(not p["quick"] for p in papers if p.get("journal") == section_title):
            for ln in head.splitlines():
                s = ln.strip()
                if s.startswith("- ") and DOI_RE.search(s):
                    papers.append(enrich_quick(
                        parse_quick_line(s[2:], section_title, fallback_date)))

    for i, paper in enumerate(papers, 1):
        paper["id"] = f"P{i:03d}"

    topics: Counter[str] = Counter()
    for paper in papers:
        for topic in topic_list(paper.get("keywords", "")):
            topics[topic] += 1

    return {
        "title": title or "每日文献摘要",
        "subtitle": " ".join(subtitle),
        "stats": stats_lines,
        "observations": observations,
        "papers": papers,
        "topics": topics.most_common(),
    }


def stats_html(lines: list[str]) -> str:
    """把统计节的 Markdown 行（含表格）转成简单 HTML。"""
    out: list[str] = []
    table: list[list[str]] = []
    for line in lines:
        if line.startswith("|"):
            cells = [html.escape(plain(c)) for c in line.strip("|").split("|")]
            if not all(re.fullmatch(r":?-{2,}:?", c.strip()) for c in cells):
                table.append(cells)
            continue
        if table:
            out.append('<table class="stat-table"><thead><tr>' +
                       "".join(f"<th>{c}</th>" for c in table[0]) + "</tr></thead><tbody>" +
                       "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>"
                               for row in table[1:]) + "</tbody></table>")
            table = []
        out.append(f"<p>{m2e.inline(line)}</p>")
    if table:
        out.append('<table class="stat-table"><thead><tr>' +
                   "".join(f"<th>{c}</th>" for c in table[0]) + "</tr></thead><tbody>" +
                   "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>"
                           for row in table[1:]) + "</tbody></table>")
    return "".join(out)


WEB_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--navy:#1f3864;--ink:#1f2733;--sub:#526070;--paper:#f5f6f8;--white:#fff;
--line:#dfe5ed;--teal:#0f766e;--mint:#e7f4ef;--gold:#a56b20;--sand:#fbf2e2;--slate:#eef1f6}
*{box-sizing:border-box}html{scroll-behavior:smooth;scroll-padding-top:20px}
body{margin:0;background:var(--paper);color:var(--ink);font:15px/1.8 "Segoe UI","Microsoft YaHei","PingFang SC",sans-serif}
a{color:#1d6fa8;text-underline-offset:3px}button,input,select{font:inherit}
button,select{cursor:pointer}button:focus-visible,a:focus-visible,input:focus-visible,select:focus-visible{outline:3px solid #d69a31;outline-offset:2px}
.rail{position:fixed;inset:0 auto 0 0;width:212px;padding:26px 18px;background:var(--navy);color:#e8eef8;overflow:auto;z-index:10}
.brand{font:700 23px/1.2 Georgia,serif;letter-spacing:1px;padding:0 8px 20px;border-bottom:1px solid #3d5380}
.brand small{display:block;font:11px/1.6 "Segoe UI",sans-serif;letter-spacing:1.6px;color:#9db4de;margin-top:10px}
.rail nav{margin-top:22px}.rail nav a{display:block;padding:9px 11px;text-decoration:none;color:#c6d6f2;font-size:13px;border-radius:7px}
.rail nav a:hover{background:#2d4a80;color:#fff}.rail .foot{font-size:11px;color:#94abd4;padding:20px 8px}
.page{margin-left:212px}.hero{padding:46px 5% 34px;background:var(--navy);color:#f2f6ff}
.hero h1{font:500 clamp(26px,3vw,42px)/1.35 Georgia,"Microsoft YaHei",serif;margin:0 0 12px}
.hero .deck{color:#bdcdee;max-width:900px;font-size:14px}.eyebrow{color:#8fd9c6;font-size:12px;letter-spacing:2px;text-transform:uppercase}
.stats{display:flex;flex-wrap:wrap;gap:12px;margin-top:24px}.stat{background:#2d4a80;border-radius:12px;padding:12px 18px;min-width:118px}
.stat b{display:block;font:600 25px/1.2 Georgia,serif;color:#fff}.stat span{font-size:11px;color:#b6c9ee}
.wrap{padding:26px 5% 60px}section{scroll-margin-top:18px}
h2{font:600 21px/1.4 Georgia,"Microsoft YaHei",serif;color:var(--navy);margin:30px 0 12px;padding-bottom:8px;border-bottom:2px solid var(--navy)}
.box{background:var(--white);border:1px solid var(--line);border-radius:14px;padding:16px 20px;font-size:13.5px}
.box p{margin:4px 0}.stat-table{border-collapse:collapse;width:100%;margin:10px 0;font-size:12.5px}
.stat-table th,.stat-table td{border:1px solid var(--line);padding:5px 9px;text-align:left}
.stat-table th{background:var(--slate);color:var(--navy)}
.band{background:var(--mint);border:1px solid #bfe0d3;border-radius:12px;padding:10px 16px;margin:14px 0;font-size:13px;color:#155e50}
.band b{color:#0b4d43}
.toolbar{display:flex;flex-wrap:wrap;gap:9px;align-items:center;background:var(--white);border:1px solid var(--line);border-radius:14px;padding:13px 16px;margin:16px 0 10px;position:sticky;top:0;z-index:6}
.toolbar input[type=search]{flex:1;min-width:190px}.toolbar select{max-width:170px}
.toolbar label{font-size:12px;color:var(--sub);white-space:nowrap}.toolbar .primary{background:var(--navy);color:#fff;border-color:var(--navy)}
.count{font-size:12px;color:var(--sub);margin:0 0 10px}.count b{font-size:15px;color:var(--navy)}
.topics{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:7px}
.topicbar{display:flex;align-items:center;gap:9px;width:100%;text-align:left;background:var(--white);border:1px solid var(--line);border-radius:8px;padding:6px 10px}
.topicbar:hover{border-color:var(--teal)}.topicbar>span:first-child{width:82px;font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.topicbar .track{flex:1;height:7px;background:var(--slate);border-radius:5px;overflow:hidden}
.topicbar .fill{display:block;height:100%;background:var(--teal);border-radius:5px}.topicbar strong{font-size:12px;color:var(--navy);width:24px;text-align:right}
.card{background:var(--white);border:1px solid var(--line);border-left:4px solid var(--navy);border-radius:12px;padding:16px 20px;margin:12px 0}
.card.tier-C{border-left-color:#8c98a8}.card.tier-B{border-left-color:#a56b20}
.card.quick{border-left-style:dashed}.card h3{font:600 17px/1.5 Georgia,"Microsoft YaHei",serif;margin:8px 0 4px;color:var(--navy)}
.card h3.en,.en{font-family:Georgia,"Times New Roman",serif}.subtitle-en{color:#62748a;font-size:12.5px;margin:0 0 6px}
.tags{display:flex;flex-wrap:wrap;gap:6px;margin:6px 0}.tag{font-size:11px;padding:2px 8px;border-radius:20px;background:var(--slate);color:var(--sub)}
.tag.tier{background:var(--mint);color:#0c5c50}.tag.tier.B{background:var(--sand);color:#875315}.tag.tier.C{background:#eaedf2;color:#5b6675}
.tag.evidence.原文核对{background:#dcf0e4;color:#17603a}.tag.evidence.题名筛选{background:#eaedf2;color:#5b6675}
.kv{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:2px 22px;font-size:12.5px;margin:8px 0}
.kv div{border-bottom:1px dotted var(--line);padding:3px 0}.kv b{color:var(--sub);font-weight:600;margin-right:6px}
.two{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin:10px 0}.two>div{background:var(--slate);border-radius:9px;padding:9px 12px}
.two h4{font-size:12px;color:var(--navy);margin:0 0 4px}.two p{font-size:12.5px;margin:0}
details{margin:9px 0;border-top:1px solid var(--line);padding-top:8px}summary{cursor:pointer;font-size:12px;color:var(--teal);font-weight:600}
.abstract{font-size:12.5px;line-height:1.75;white-space:pre-wrap;color:#354255;margin:8px 0}
.chinese{font-size:13px;line-height:1.85;margin:7px 0}.chinese b{color:var(--navy)}
.innov{margin:5px 0 5px 18px;padding:0;font-size:12.5px}.innov li{margin:2px 0}
.boundary{font-size:12.5px;color:var(--sub);background:var(--sand);border-radius:8px;padding:8px 12px;margin:8px 0}
.sources{display:flex;flex-wrap:wrap;gap:10px;font-size:12px;margin-top:10px;padding-top:8px;border-top:1px solid var(--line)}
.pager{display:flex;align-items:center;justify-content:center;gap:14px;margin:22px 0}
.pager button:disabled{opacity:.4;cursor:not-allowed}.empty{background:var(--white);border:1px dashed var(--line);border-radius:12px;padding:30px;text-align:center;color:var(--sub)}
#progress{position:fixed;top:0;left:0;height:3px;background:var(--teal);z-index:20;width:0}
.note{font-size:12px;color:var(--sub)}
@media(max-width:860px){.rail{position:static;width:auto;padding:14px 18px}.rail nav{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px}.page{margin-left:0}.two{grid-template-columns:1fr}.wrap{padding:18px 4% 50px}}
@media print{.rail,.toolbar,.pager,#progress{display:none!important}.page{margin:0}.card{break-inside:avoid}details{display:block}details>*:not(summary){display:block!important}}
</style></head><body>
<div id="progress"></div>
<aside class="rail"><div class="brand">文献摘要<small>DAILY LITERATURE DIGEST</small></div>
<nav><a href="#overview">本期概览</a><a href="#topics">主题分布</a><a href="#catalog">文献目录</a><a href="#observe">本期观察</a><a href="#about">说明</a></nav>
<div class="foot">单文件离线报告<br>邮件 · Word · 网页同源</div></aside>
<main class="page">
<header class="hero"><div class="eyebrow">JOURNAL WATCH</div><h1>__TITLE__</h1>
<div class="deck">__SUBTITLE__</div><div class="stats" id="heroStats"></div></header>
<div class="wrap">
<section id="overview"><h2>本期概览</h2><div class="box" id="statBox">__STATS__</div><div class="band" id="band"></div></section>
<section id="topics"><h2>主题分布</h2><p class="note">点击条形即可按该主题筛选；再点一次工具栏「重置」恢复。</p><div class="topics" id="topicBars"></div></section>
<section id="catalog"><h2>文献目录</h2>
<div class="toolbar">
<input type="search" id="q" placeholder="搜索标题 / 作者 / 单位 / DOI / 摘要">
<select id="tier"><option value="AB">A+B 深度解读</option><option value="ALL">全部层级</option><option value="A">A 直接关联</option><option value="B">B 方法参考</option><option value="C">C 扩展待核</option></select>
<select id="journal"><option value="">全部期刊</option></select>
<select id="evidence"><option value="">全部证据等级</option></select>
<select id="topic"><option value="">全部主题</option></select>
<label><input type="checkbox" id="onlyFulltext"> 有本地PDF</label>
<label><input type="checkbox" id="onlyOriginal"> 仅原文核对</label>
<button id="reset" class="primary">重置</button>
</div>
<div class="count">筛选结果 <b id="count">0</b> 条 · 第 <span id="pageInfo">1 / 1</span> 页</div>
<div id="results"></div>
<div class="pager"><button id="prev">上一页</button><button id="next">下一页</button></div>
</section>
<section id="observe"><h2>本期观察</h2><div class="box" id="observeBox"></div></section>
<section id="about"><h2>说明</h2><div class="box"><p>分层（A 直接关联 / B 方法参考 / C 扩展待核）只表示相关度，不是质量评分，也不用于排除命中项。</p>
<p>证据等级：<b>原文核对</b>＝实际打开并读过 fulltext-inbox 中的 PDF；<b>摘要核对</b>＝依据出版商英文摘要解读；<b>题名筛选</b>＝只有题录元数据。</p>
<p>英文摘要为出版商原文照录。本地 PDF 链接需在浏览器打开本文件时才可点击；DOI 链接需要联网。</p></div></section>
</div></main>
<script id="catalogData" type="application/json">__DATA_JSON__</script>
<script>
(()=>{'use strict';const $=id=>document.getElementById(id),D=JSON.parse($('catalogData').textContent),R=D.papers;
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const TIER={A:'A 直接关联',B:'B 方法参考',C:'C 扩展待核'};
let page=0,filtered=[];const size=20;
R.forEach(r=>r.hay=[r.zh,r.en,r.doi,r.authors,r.aff1,r.corr,r.affs,r.abstract_en,r.abstract_zh,r.boundary,r.keywords,r.journal,r.filename].join(' ').toLowerCase());
const counts={A:0,B:0,C:0},ev={};R.forEach(r=>{counts[r.tier]=(counts[r.tier]||0)+1;ev[r.evidence]=(ev[r.evidence]||0)+1});
$('heroStats').innerHTML=[['命中',R.length],['A 直接关联',counts.A],['B 方法参考',counts.B],['C 扩展待核',counts.C],['原文核对',ev['原文核对']||0]].map(x=>`<div class="stat"><b>${x[1]}</b><span>${esc(x[0])}</span></div>`).join('');
const order=['原文核对','待原文核对','摘要核对','题名筛选'];
// 原文核对 0 条也要显示：0 本身是结论，隐藏会被误读成没统计。
$('band').innerHTML='<b>证据分层：</b>本期 '+R.length+' 条 ｜ '+['A','B','C'].map(k=>k+' 类 '+(counts[k]||0)+' 条').join(' ｜ ')+' ｜ '+order.filter(k=>k==='原文核对'||ev[k]).concat(Object.keys(ev).filter(k=>!order.includes(k))).map(k=>esc(k)+' '+(ev[k]||0)+' 条').join(' / ');
const opt=(el,vals)=>vals.forEach(v=>{const o=document.createElement('option');o.value=v;o.textContent=v;el.appendChild(o)});
opt($('journal'),[...new Set(R.map(r=>r.journal).filter(Boolean))].sort());
opt($('evidence'),[...new Set(R.map(r=>r.evidence).filter(Boolean))].sort());
opt($('topic'),D.topics.map(x=>x[0]));
const maxT=Math.max(1,...D.topics.map(x=>x[1]));
$('topicBars').innerHTML=D.topics.map(([k,v])=>`<button class="topicbar" data-topic="${esc(k)}"><span title="${esc(k)}">${esc(k)}</span><span class="track"><span class="fill" style="width:${v/maxT*100}%"></span></span><strong>${v}</strong></button>`).join('')||'<p class="note">本期没有可统计的关键词。</p>';
$('observeBox').innerHTML=D.observations.map(s=>`<p>· ${esc(s)}</p>`).join('')||'<p class="note">本期未生成观察。</p>';
function local(r){if(!r.fulltext)return'';const u='file:///'+String(r.fulltext).replace(/\\/g,'/').replace(/^\/+/,'');return `<a href="${esc(u)}" target="_blank" rel="noopener">本地PDF</a>`}
function kv(r){const rows=[['文件名',r.filename],['作者',r.authors],['第一作者单位',r.aff1],['通讯作者',r.corr],['全部单位',r.affs],['关键词命中',r.keywords],['PDF',r.pdf]].filter(x=>x[1]);return rows.length?`<div class="kv">${rows.map(x=>`<div><b>${esc(x[0])}</b>${esc(x[1])}</div>`).join('')}</div>`:''}
function card(r){const tags=`<span class="tag tier ${esc(r.tier)}">${esc(TIER[r.tier]||r.tier)}</span><span class="tag evidence ${esc(r.evidence)}">${esc(r.evidence)}</span>${r.quick?'<span class="tag">题录速览</span>':''}`;
const zh=r.zh?`<h3>${esc(r.zh)}</h3>`:'',en=r.en?`<p class="subtitle-en en">${esc(r.en)}</p>`:'';
const abs=r.abstract_en?`<details open><summary>英文摘要（出版商原文）</summary><p class="abstract en">${esc(r.abstract_en)}</p></details>`:'';
const ch=r.abstract_zh?`<p class="chinese">${r.abstract_zh.split(/(?=【(?:问题|方法|发现)】)/).filter(Boolean).map(x=>{const m=x.match(/^【(.+?)】(.*)$/s);return m?`<b>【${esc(m[1])}】</b>${esc(m[2])}`:esc(x)}).join(' ')}</p>`:'';
const inno=r.innovations.length?`<p class="note"><b>主要创新点</b></p><ul class="innov">${r.innovations.map(x=>`<li>${esc(x)}</li>`).join('')}</ul>`:'';
const bd=r.boundary?`<div class="boundary"><b>适用边界：</b>${esc(r.boundary)}</div>`:'';
const src=[local(r),r.pdf_url&&!r.fulltext?`<a href="${esc(r.pdf_url)}" target="_blank" rel="noopener">开放全文</a>`:'',r.doi?`<a href="https://doi.org/${esc(r.doi)}" target="_blank" rel="noopener">${esc(r.doi)}</a>`:''].filter(Boolean);
return `<article class="card tier-${esc(r.tier)} ${r.quick?'quick':''}" id="paper-${esc(r.id)}"><div class="tags">${tags}<span class="tag">${esc(r.journal)} ${esc(r.date)}</span></div>${zh}${en}${kv(r)}${abs}${ch}${inno}${bd}${src.length?`<div class="sources">${src.join('')}</div>`:''}</article>`}
function render(reset=false){if(reset)page=0;const tokens=$('q').value.trim().toLowerCase().split(/\s+/).filter(Boolean),tier=$('tier').value,j=$('journal').value,evF=$('evidence').value,topic=$('topic').value;
filtered=R.filter(r=>(tier==='ALL'||tier==='AB'&&!r.tier.startsWith('C')||r.tier.startsWith(tier))&&(!j||r.journal===j)&&(!evF||r.evidence===evF)&&(!topic||r.keywords.includes(topic))&&(!$('onlyFulltext').checked||r.fulltext)&&(!$('onlyOriginal').checked||r.evidence==='原文核对')&&tokens.every(x=>r.hay.includes(x))).sort((a,b)=>a.tier.localeCompare(b.tier)||a.id.localeCompare(b.id));
const pages=Math.max(1,Math.ceil(filtered.length/size));page=Math.max(0,Math.min(page,pages-1));
$('results').innerHTML=filtered.slice(page*size,(page+1)*size).map(card).join('')||'<p class="empty">当前筛选无匹配结果，可扩大层级或重置。</p>';
$('count').textContent=filtered.length;$('pageInfo').textContent=(page+1)+' / '+pages;$('prev').disabled=page===0;$('next').disabled=page>=pages-1}
function reset(){['q','journal','evidence','topic'].forEach(k=>$(k).value='');$('tier').value='AB';['onlyFulltext','onlyOriginal'].forEach(k=>$(k).checked=false);render(true)}
function jump(id){const r=R.find(x=>x.id===id);if(!r)return;reset();$('tier').value='ALL';$('q').value=r.en||r.zh;render(true);requestAnimationFrame(()=>document.getElementById('paper-'+id)?.scrollIntoView())}
['q','tier','journal','evidence','topic','onlyFulltext','onlyOriginal'].forEach(k=>$(k).addEventListener(k==='q'?'input':'change',()=>render(true)));
$('reset').addEventListener('click',reset);$('prev').addEventListener('click',()=>{page--;render();$('catalog').scrollIntoView()});$('next').addEventListener('click',()=>{page++;render();$('catalog').scrollIntoView()});
document.addEventListener('click',e=>{const t=e.target.closest('[data-topic]');if(t){reset();$('topic').value=t.dataset.topic;render(true);$('catalog').scrollIntoView({behavior:'smooth'})}});
function hash(){const m=location.hash.match(/^#paper-(P\d+)$/);if(m)jump(m[1])}addEventListener('hashchange',hash);reset();hash();
document.addEventListener('scroll',()=>{$('progress').style.width=(scrollY/Math.max(1,document.documentElement.scrollHeight-innerHeight)*100)+'%'},{passive:true});
window.catalog={data:D,reset,jump,stats:()=>({count:filtered.length,page:page+1})};
})();
</script></body></html>
"""


def build_html(md_text: str, data: dict | None = None, extracted: dict | None = None) -> str:
    extracted = extracted or extract(md_text, data)
    payload = json.dumps(extracted, ensure_ascii=False).replace("</", "<\\/")
    return (WEB_TEMPLATE
            .replace("__TITLE__", html.escape(extracted["title"]))
            .replace("__SUBTITLE__", html.escape(extracted["subtitle"]))
            .replace("__STATS__", stats_html(extracted["stats"]))
            .replace("__DATA_JSON__", payload))


def main() -> int:
    ap = argparse.ArgumentParser(description="把文献归档 Markdown 渲染为单文件交互式网页")
    ap.add_argument("markdown", help="归档 .md 路径")
    ap.add_argument("output", help="输出 .html 路径")
    ap.add_argument("--data-file", help="可选的抓取结果 JSON，用于补本地 PDF 与开放链接")
    args = ap.parse_args()

    md_path = Path(args.markdown)
    out_path = Path(args.output)
    data = None
    if args.data_file:
        data = json.loads(Path(args.data_file).read_text(encoding="utf-8"))
    md_text = md_path.read_text(encoding="utf-8")
    extracted = extract(md_text, data)
    doc = build_html(md_text, data, extracted)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(doc, encoding="utf-8")
    print(out_path.resolve())
    print(len(extracted["papers"]))
    print(len(doc.encode("utf-8")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

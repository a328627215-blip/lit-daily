#!/usr/bin/env python3
"""Shared Markdown parser for daily-literature-digest.

Provides a single intermediate representation (IR) consumed by:
- markdown_to_email.py
- digest_to_web.py
- markdown_to_docx.py
- merge_to_site.py

Supports both the current template (`### N. 中文标题` + `> **英文摘要**`) and
the legacy template (`#### English Title` + `**中文标题**` + `### A. 深度解读`
/ `### B. 题录速览`).
"""

from __future__ import annotations

import re
from typing import Any

PAPER_HEADING = re.compile(r"^(#{3,4})\s+(.*)$")
# 分档标题（「A. 深度解读（2 篇）」）不是论文，不能当论文渲染
TIER_HEADING = re.compile(r"^(?:[ABＡＢ][.．、]\s*|深度解读|题录速览|快速题录)")
CJK = re.compile(r"[\u4e00-\u9fff]")
DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\]\)>`\"'）]+", re.I)

PUBLISHER_ALIASES: dict[str, str] = {
    "elsevier bv": "Elsevier",
    "elsevier ltd": "Elsevier",
    "elsevier inc.": "Elsevier",
    "elsevier science": "Elsevier",
    "springer science and business media llc": "Springer Nature",
    "springer nature": "Springer Nature",
    "springer": "Springer Nature",
    "wiley-blackwell": "Wiley",
    "john wiley & sons": "Wiley",
    "john wiley and sons": "Wiley",
    "informa uk limited": "Taylor & Francis",
    "taylor & francis": "Taylor & Francis",
    "sage publications": "SAGE",
    "iop publishing": "IOP Publishing",
}


def normalize_publisher(name: str) -> str:
    """Normalize common publisher variants (e.g. 'Elsevier BV' -> 'Elsevier')."""
    raw = (name or "").strip()
    if not raw:
        return ""
    return PUBLISHER_ALIASES.get(raw.lower(), raw)


def strip_markdown(text: str) -> str:
    """Strip inline Markdown links, code ticks, and bold markers."""
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text or "")
    return s.replace("`", "").replace("**", "").strip()


def extract_doi(text: str) -> str:
    """Extract a normalized DOI string from arbitrary text/Markdown, or ''."""
    if not text:
        return ""
    m = DOI_RE.search(text)
    if not m:
        return ""
    return m.group().rstrip("`.,;）)]")


def split_sections(lines: list[str]) -> tuple[str, list[str], list[tuple[str, list[str]]]]:
    """Split a digest Markdown document into (title, subtitle_lines, [(heading, body_lines)])."""
    title, subtitle, sections = "", [], []
    current: tuple[str, list[str]] | None = None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("# ") and not title:
            title = stripped[2:].strip()
            continue
        if stripped.startswith("## "):
            if current:
                sections.append(current)
            current = (stripped[3:].strip(), [])
            continue
        if current is None:
            if stripped and not stripped.startswith(("---", "|")):
                subtitle.append(stripped)
            continue
        current[1].append(line)
    if current:
        sections.append(current)
    return title, subtitle, sections


def parse_paper(chunk: list[str]) -> dict[str, Any]:
    """Parse a single paper chunk into a normalized dictionary.

    Accepts both formats:
      A) `### 中文标题` + next-line English title + `> **英文摘要**` blockquote
      B) `#### English Title` + `**中文标题**` + `**英文摘要**` bold label
    """
    paper: dict[str, Any] = {
        "number": None,
        "zh_title": "",
        "en_title": "",
        "meta": "",
        "kv": [],
        "abstract_en": [],
        "abstract_zh": "",
        "innovations": [],
        "boundary": "",
        "loose": [],
        "tier": "",
        "evidence": "",
    }
    heading = chunk[0].strip() if chunk else ""
    hm = PAPER_HEADING.match(heading)
    level = len(hm.group(1)) if hm else 3
    raw_title = hm.group(2).strip() if hm else heading.lstrip("#").strip()
    nm = re.match(r"^(\d+)\s*[.．、]\s*(.*)$", raw_title)
    if nm:
        paper["number"] = int(nm.group(1))
        raw_title = nm.group(2).strip()

    if level >= 4:
        paper["en_title"] = raw_title
    else:
        paper["zh_title"] = raw_title

    mode = None
    for raw in chunk[1:]:
        s = raw.strip()
        if not s:
            continue

        # 引用块：可能是「> **英文摘要**」标签，也可能是摘要正文
        if s.startswith(">"):
            content = s.lstrip(">").strip()
            if not content:
                continue
            bare = content.strip("*").strip()
            if "英文摘要" in bare and len(bare) <= 20:
                mode = "abs"
                continue
            if mode == "abs":
                paper["abstract_en"].append(content)
            elif mode == "zh":
                paper["abstract_zh"] = (paper["abstract_zh"] + content).strip()
            else:
                paper["loose"].append(content)
            continue

        # 粗体行：可能是字段（**作者**：…）、也可能是标题/小标签（**英文摘要**）
        lab = re.fullmatch(r"\*\*(.+?)\*\*\s*[：:]?\s*(.*)", s)
        if lab:
            name, rest = lab.group(1).strip(), lab.group(2).strip()
            if name == "英文摘要":
                mode = "abs"
                if rest:
                    paper["abstract_en"].append(rest)
                continue
            if name == "中文摘要":
                mode = "zh"
                if rest:
                    paper["abstract_zh"] = rest
                continue
            if name == "主要创新点":
                mode = "inno"
                continue
            if name == "适用边界":
                mode = "boundary"
                if rest:
                    paper["boundary"] = rest
                continue
            if name in ("分层", "层级", "Tier") and rest:
                paper["tier"] = re.sub(r"\s+", "", rest).upper()[:1]
                mode = "kv"
                continue
            if name in ("证据等级", "证据", "Evidence") and rest:
                paper["evidence"] = rest
                mode = "kv"
                continue
            if rest:
                paper["kv"].append((name, rest))
                mode = "kv"
                continue
            if not paper["zh_title"] and CJK.search(name):
                paper["zh_title"] = name
                mode = "kv"
                continue
            if not paper["en_title"]:
                paper["en_title"] = name
                mode = "kv"
                continue
            paper["loose"].append(name)
            continue

        # 列表项字段：- **作者**：…
        m = re.match(r"^-\s+\*\*(.+?)\*\*\s*[：:]\s*(.*)$", s)
        if m:
            name, rest = m.group(1).strip(), m.group(2).strip()
            if name == "适用边界" and rest:
                paper["boundary"] = rest
                mode = "boundary"
            elif name in ("分层", "层级", "Tier") and rest:
                paper["tier"] = re.sub(r"\s+", "", rest).upper()[:1]
                mode = "kv"
            elif name in ("证据等级", "证据", "Evidence") and rest:
                paper["evidence"] = rest
                mode = "kv"
            else:
                paper["kv"].append((name, rest))
                mode = "kv"
            continue

        # 抬头行：期刊 ｜ 日期 ｜ DOI（有时包在反引号里）
        if not paper["meta"] and (s.startswith("`") or "｜" in s):
            paper["meta"] = s.strip("`")
            continue

        if s.startswith("- "):
            if mode == "inno":
                paper["innovations"].append(s[2:].strip())
            else:
                paper["loose"].append(s[2:].strip())
            continue

        if mode == "boundary":
            paper["boundary"] = (paper["boundary"] + " " + s).strip()
            continue
        if mode == "abs":
            paper["abstract_en"].append(s)
            continue
        if mode == "zh":
            paper["abstract_zh"] = (paper["abstract_zh"] + s).strip()
            continue
        if not paper["en_title"]:
            paper["en_title"] = s
            continue
        if not paper["zh_title"]:
            paper["zh_title"] = s
            continue
        paper["loose"].append(s)
    return paper


def split_meta(meta: str) -> tuple[str, str, list[tuple[str, str]]]:
    """'期刊 ｜ 日期 ｜ [doi](url)' -> (期刊 ｜ 日期, 期刊, [(DOI, doi)])"""
    if not meta:
        return "", "", []
    parts = [p.strip() for p in meta.split("｜")]
    head = " ｜ ".join(parts[:2]) if len(parts) >= 2 else meta
    kv: list[tuple[str, str]] = []
    if len(parts) >= 3:
        m = re.search(r"\[([^\]]+)\]\(([^)]+)\)", parts[2])
        if m:
            kv.append(("DOI", f"[{m.group(1)}]({m.group(2)})"))
        elif parts[2]:
            kv.append(("DOI", parts[2]))
    return head, (parts[0] if parts else ""), kv


def split_zh(abstract: str) -> list[str]:
    """Split structured Chinese abstract into 【问题】【方法】【发现】【结论】 segments."""
    segments = [x.strip() for x in re.split(r"(?=【(?:问题|方法|发现|结论)】)", abstract) if x.strip()]
    return segments or ([abstract] if abstract else [])


def split_section_chunks(body: list[str]) -> tuple[list[str], list[list[str]]]:
    """Split a journal section body into (intro_lines, heading_chunks).

    Preserves the guard against double-rendering when a section starts
    directly with `### ` or `#### ` with no intro paragraph.
    """
    joined = "\n".join(body)
    matches = list(re.finditer(r"(?m)^(?=#{3,4}\s)", joined))
    if not matches:
        return body, []
    intro_text = joined[: matches[0].start()].strip()
    intro_lines = intro_text.splitlines() if intro_text else []
    chunks: list[list[str]] = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(joined)
        part = joined[m.start():end].strip()
        if part:
            chunks.append(part.splitlines())
    return intro_lines, chunks


def parse_digest(md_text: str) -> dict[str, Any]:
    """Parse an entire digest Markdown string into a structured IR dict."""
    title, subtitle, sections = split_sections(md_text.splitlines())
    parsed_sections: list[dict[str, Any]] = []
    all_papers: list[dict[str, Any]] = []

    for heading, body in sections:
        intro_lines, chunks = split_section_chunks(body)
        sec_items: list[dict[str, Any]] = []
        for chunk in chunks:
            first = chunk[0].strip() if chunk else ""
            hm = PAPER_HEADING.match(first)
            raw_title = hm.group(2).strip() if hm else first.lstrip("#").strip()
            if TIER_HEADING.match(raw_title):
                bullets = [ln.strip()[2:].strip() for ln in chunk[1:] if ln.strip().startswith("- ")]
                sec_items.append({"type": "tier", "label": raw_title, "bullets": bullets})
            else:
                paper = parse_paper(chunk)
                paper["section"] = heading
                sec_items.append({"type": "paper", "paper": paper})
                all_papers.append(paper)
        parsed_sections.append({
            "heading": heading,
            "intro": intro_lines,
            "items": sec_items,
            "raw_body": body,
        })

    return {
        "title": title,
        "subtitle": subtitle,
        "sections": parsed_sections,
        "papers": all_papers,
    }

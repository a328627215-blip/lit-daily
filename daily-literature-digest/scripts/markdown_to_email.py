#!/usr/bin/env python3
"""Render a daily literature digest Markdown file into an inline-styled HTML email body.

Why this exists: the digest Markdown is the single source of truth. The DOCX
converter and this renderer both read it, so the email cannot drift from the
archived Word document -- a drifting email is exactly how 作者 and 英文摘要 went
missing from the mail while the DOCX kept them.

Constraints that shaped the markup:
- Every style is inline. Gmail, QQ Mail and WeChat strip <style> blocks, so a
  stylesheet would silently degrade to unstyled text.
- Layout is table-based. Outlook and WeChat's preview pane ignore flex/grid.
- No external CSS, no web fonts, no images: nothing to block or fail to load.
- Styles are written with the `font:` shorthand and a short font stack. A verbose
  stack costs ~100 bytes per paragraph, which across 30 papers with full English
  abstracts pushes the message past the point where mail clients clip it.
- Width capped at 680px: readable line length on desktop, single column on a phone.

Usage:
    python markdown_to_email.py <digest.md> <out.html> [--subject-out <file>]
"""

from __future__ import annotations

import argparse
import html
import re
import sys
from collections import Counter
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from digest_parser import (  # noqa: E402, F401
    CJK,
    PAPER_HEADING,
    TIER_HEADING,
    parse_paper,
    split_meta,
    split_sections,
    split_zh,
)

# ---------------------------------------------------------------- palette ----
NAVY = "#1F3864"
INK = "#212121"
MUTED = "#46505C"
SUBTLE = "#6B7A8C"
RULE = "#E3E8EE"
BAND = "#F4F7FA"
CARD = "#FFFFFF"

SANS = "'Microsoft YaHei',Arial,sans-serif"
SERIF = "Georgia,'Times New Roman',SimSun,serif"


def inline(text: str) -> str:
    """Markdown inline -> HTML, with DOI links preserved as clickable anchors."""
    s = html.escape(text, quote=False)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        lambda m: (f'<a href="{m.group(2)}" style="color:{NAVY};text-decoration:none;'
                   f'border-bottom:1px solid #C7D3E3">{m.group(1)}</a>'),
        s,
    )
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    return s.strip()


def plain(text: str) -> str:
    return html.escape(re.sub(r"[`*]", "", text)).strip()


def cn_number(n: int) -> str:
    digits = "零一二三四五六七八九"
    if n <= 10:
        return "十" if n == 10 else digits[n]
    if n < 20:
        return "十" + digits[n % 10]
    return digits[n // 10] + "十" + (digits[n % 10] if n % 10 else "")


# --------------------------------------------------------------- parsing ----
# Parsing helpers (split_sections, parse_paper, split_meta, split_zh,
# PAPER_HEADING, TIER_HEADING, CJK) live in digest_parser.py and are
# re-exported above so email / web / docx / site-merge share one parser.


# ------------------------------------------------------------- rendering ----
def p(inner: str, style: str) -> str:
    return f'<p style="margin:0 0 6px;{style}">{inner}</p>'


def label(text: str, mt: int = 11) -> str:
    return (f'<p style="margin:{mt}px 0 3px;font:11px/1.5 {SANS};color:{SUBTLE};'
            f'letter-spacing:1.5px">{html.escape(text)}</p>')


TIER_NAME = {"A": "直接关联", "B": "方法参考", "C": "扩展待核"}
TIER_COLOR = {
    "A": ("#20604A", "#E8F4EE"),
    "B": ("#1F4E79", "#EAF1F8"),
    "C": ("#7A5B21", "#FBF3E2"),
}


def badges(paper: dict) -> str:
    """标题下的分层 / 证据徽章；旧归档没有这两个字段时返回空串。"""
    out: list[str] = []
    tier = re.sub(r"\s+", "", paper.get("tier") or "").upper()[:1]
    if tier in TIER_COLOR:
        fg, bg = TIER_COLOR[tier]
        out.append(
            f'<span style="display:inline-block;padding:1px 7px;margin:0 5px 4px 0;'
            f'border-radius:3px;background:{bg};color:{fg};font:11px/1.6 {SANS}">'
            f'{tier} {TIER_NAME[tier]}</span>'
        )
    evidence = (paper.get("evidence") or "").strip()
    if evidence:
        strong = evidence == "原文核对"
        fg, bg = (NAVY, "#E8EDF6") if strong else (SUBTLE, "#F1F4F8")
        out.append(
            f'<span style="display:inline-block;padding:1px 7px;margin:0 5px 4px 0;'
            f'border-radius:3px;background:{bg};color:{fg};font:11px/1.6 {SANS}">'
            f'{html.escape(evidence)}</span>'
        )
    return "".join(out)


def kv_rows(rows: list[tuple[str, str]]) -> str:
    if not rows:
        return ""
    out = [
        f'<table cellpadding="0" cellspacing="0" width="100%" style="width:100%;'
        f'border-collapse:collapse;margin:10px 0 4px;border:1px solid {RULE};background:{BAND}">'
    ]
    for key, value in rows:
        out.append(
            '<tr>'
            f'<td width="86" style="width:86px;padding:5px 9px;background:{BAND};'
            f'border-right:1px solid {RULE};font:12px/1.6 {SANS};color:{SUBTLE};'
            f'vertical-align:top;white-space:nowrap">{plain(key)}</td>'
            f'<td style="padding:5px 9px;font:12.5px/1.65 {SANS};color:{INK};'
            f'vertical-align:top;word-break:break-word">{inline(value)}</td>'
            "</tr>"
        )
    out.append("</table>")
    return "".join(out)


def render_paper(index: int, paper: dict) -> str:
    head, _journal, doi_rows = split_meta(paper["meta"])
    out = [
        '<table cellpadding="0" cellspacing="0" width="100%" style="width:100%;'
        f'border-collapse:collapse"><tr><td style="padding:16px 0 0;border-top:1px solid {RULE}">'
    ]
    number = paper.get("number") or index
    badge = (f'<span style="display:inline-block;padding:1px 6px;margin-right:6px;'
             f'border-radius:3px;background:{NAVY};color:#fff;font:11.5px/1.5 {SANS};'
             f'vertical-align:2px">{number}</span>')
    title = paper["zh_title"] or paper["en_title"]
    out.append(f'<p style="margin:0 0 4px;font:700 15.5px/1.6 {SANS};color:{NAVY}">'
               f'{badge}{inline(title)}</p>')
    # 没有中文标题时，标题位已经放了英文，不要再重复一行
    if paper["en_title"] and paper["zh_title"]:
        out.append(p(inline(paper["en_title"]), f"font:12.5px/1.6 {SERIF};color:{SUBTLE}"))
    badge_html = badges(paper)
    if badge_html:
        out.append(f'<p style="margin:2px 0 4px">{badge_html}</p>')
    if head:
        out.append(f'<p style="margin:0;font:12px/1.6 {SANS};color:{MUTED}">{html.escape(head)}</p>')

    out.append(kv_rows(list(doi_rows) + paper["kv"]))

    if paper["abstract_en"]:
        out.append(label("英文摘要", mt=12))
        out.append(p(inline(" ".join(paper["abstract_en"])),
                     f"font:12.5px/1.72 {SERIF};color:#333;margin:0 0 4px"))
    if paper["abstract_zh"]:
        out.append(label("中文摘要", mt=12))
        for seg in split_zh(paper["abstract_zh"]):
            seg_html = re.sub(r"^(【(?:问题|方法|发现|结论)】)",
                              r'<strong style="color:%s">\1</strong>' % NAVY, inline(seg))
            out.append(p(seg_html, f"font:13.5px/1.85 {SANS};color:{INK};text-indent:2em;margin:0 0 3px"))
    if paper["innovations"]:
        out.append(label("主要创新点", mt=12))
        out.append(f'<ul style="margin:4px 0 0;padding-left:20px;font:13.5px/1.85 {SANS};color:{INK}">')
        for item in paper["innovations"]:
            out.append(f'<li style="margin:0 0 5px">{inline(item)}</li>')
        out.append("</ul>")
    if paper["boundary"]:
        out.append(label("适用边界", mt=12))
        out.append(p(inline(paper["boundary"]),
                     f"font:13px/1.8 {SANS};color:{SUBTLE};margin:0 0 3px"))
    if paper["loose"]:
        out.append(kv_rows([("备注", x) for x in paper["loose"]]))

    out.append("</td></tr></table>")
    return "".join(out)


def render_stats(body_lines: list[str]) -> str:
    bullets, table_rows, tail, heading = [], [], [], ""
    for raw in body_lines:
        s = raw.strip()
        if not s or s == "---":
            continue
        if s.startswith("|"):
            table_rows.append(s)
            continue
        if re.fullmatch(r"\*\*[^*]+\*\*", s):
            heading = s.strip("*")
            continue
        (bullets if s.startswith("- ") else tail).append(s[2:].strip() if s.startswith("- ") else s)

    out = [f'<table cellpadding="0" cellspacing="0" width="100%" style="width:100%;'
           f'border-collapse:collapse;margin:0 0 20px;background:{BAND};'
           f'border-left:3px solid {NAVY}"><tr><td style="padding:12px 16px">']
    for item in bullets:
        out.append(f'<p style="margin:0 0 4px;font:12.5px/1.75 {SANS};color:{INK}">·&nbsp;{inline(item)}</p>')
    for item in tail:
        out.append(f'<p style="margin:0 0 4px;font:12.5px/1.75 {SANS};color:{MUTED}">{inline(item)}</p>')

    if table_rows:
        out.append(f'<p style="margin:12px 0 5px;font:11px/1.5 {SANS};color:{SUBTLE};'
                   f'letter-spacing:1.5px">{html.escape(heading or "各刊扫描量")}</p>')
        parsed = [[c.strip() for c in r.strip("|").split("|")] for r in table_rows]
        header = parsed[0]
        data = [r for r in parsed[1:]
                if not all(re.fullmatch(r":?-{2,}:?", c or "---") for c in r)]
        width = ["54%", "23%", "23%"]
        out.append(f'<table cellpadding="0" cellspacing="0" width="100%" '
                   f'style="width:100%;border-collapse:collapse"><tr>')
        for i, cell in enumerate(header):
            out.append(f'<th align="left" style="padding:4px 6px;background:{CARD};'
                       f'border-bottom:1px solid {RULE};font:700 11.5px/1.6 {SANS};color:{MUTED};'
                       f'width:{width[i] if i < len(width) else "auto"}">{inline(cell)}</th>')
        out.append("</tr>")
        for row in data:
            out.append("<tr>")
            for cell in row:
                out.append(f'<td style="padding:4px 6px;border-bottom:1px solid {RULE};'
                           f'font:11.5px/1.6 {SANS};color:{INK}">{inline(cell)}</td>')
            out.append("</tr>")
        out.append("</table>")
    out.append("</td></tr></table>")
    return "".join(out)


def render_evidence_band(papers: list[dict], quick_count: int = 0) -> str:
    """邮件顶部统计条：本期分层计数与原文核对条数。旧归档无分层字段时整条省略。

    quick_count 是 B 档题录速览的条数：它们没有逐篇分层字段，但属于本期命中，
    必须计入分母并记作「题名筛选」，否则「本期 N 条」会比实际命中少，
    「原文核对 x 条」的分母也会偏小。按脚本的 classify_tier 规则，
    abstract_status=missing 一律归 C 类，而题录速览正是这一档，
    所以题录计入 C 类与 JSON 的 tier_summary 口径一致，不是猜测。
    """
    tiered = [paper for paper in papers if (paper.get("tier") or "").strip()]
    # 全期命中都是题录速览（无逐篇字段）时 tiered 为空，但统计条仍必须显示：
    # 「本期 N 条 / 原文核对 0 条」本身就是结论，整条省略会让收件人误判为漏统计。
    if not tiered and quick_count <= 0:
        return ""
    tier_count = Counter(paper["tier"] for paper in tiered)
    evidence_count = Counter((paper.get("evidence") or "未标注").strip() for paper in tiered)
    if quick_count > 0:
        evidence_count["题名筛选"] += quick_count
        tier_count["C"] += quick_count  # missing abstract -> C，与脚本 tier_summary 一致

    total = len(tiered) + quick_count
    tier_part = " ｜ ".join(
        f"{code} 类 {tier_count.get(code, 0)} 条" for code in ("A", "B", "C")
    )
    if quick_count > 0:
        tier_part += f"（含 {quick_count} 条题录速览，按无摘要归 C 类）"
    evidence_order = ["原文核对", "待原文核对", "摘要核对", "题名筛选", "未标注"]
    # 「原文核对 0 条」本身就是结论：收件人必须能一眼看出这批没有原文核验，
    # 不能因为计数为 0 就隐藏这一档，否则会被误读成「没统计」。
    evidence_part = " ｜ ".join(
        f"{name} {evidence_count.get(name, 0)} 条"
        for name in evidence_order if name == "原文核对" or evidence_count.get(name)
    )
    return (
        f'<table cellpadding="0" cellspacing="0" width="100%" style="width:100%;'
        f'border-collapse:collapse;margin:0 0 20px"><tr><td style="padding:9px 13px;'
        f'background:{BAND};border-left:3px solid {NAVY}">'
        f'<p style="margin:0 0 3px;font:700 11.5px/1.6 {SANS};color:{NAVY};letter-spacing:1px">'
        f'本期 {total} 条：证据分层</p>'
        f'<p style="margin:0;font:12px/1.7 {SANS};color:{INK}">{html.escape(tier_part)}</p>'
        f'<p style="margin:2px 0 0;font:12px/1.7 {SANS};color:{MUTED}">{html.escape(evidence_part)}</p>'
        f"</td></tr></table>"
    )


def render_observation(body_lines: list[str]) -> str:
    items = [re.sub(r"^\d+\.\s*", "", s.strip()) for s in body_lines if re.match(r"^\d+\.\s", s.strip())]
    if not items:
        return ""
    items_html = "".join(f'<li style="margin:0 0 8px">{inline(i)}</li>' for i in items)
    return (f'<table cellpadding="0" cellspacing="0" width="100%" style="width:100%;'
            f'border-collapse:collapse;margin:24px 0 0"><tr><td style="padding:14px 16px;'
            f'background:{BAND};border-left:3px solid {NAVY}">'
            f'<p style="margin:0 0 6px;font:700 13.5px/1.6 {SANS};color:{NAVY}">本期观察</p>'
            f'<ol style="margin:0;padding-left:20px;font:13.5px/1.85 {SANS};color:{INK}">'
            f"{items_html}</ol></td></tr></table>")


def render_journal(title: str, body_lines: list[str], number: int,
                   collected: list[dict] | None = None) -> str:
    text = "\n".join(body_lines)
    text = re.sub(r"(?m)^\s*-{3,}\s*$", "", text).strip()

    # 节首若直接是 ### ，split 的首段就是第一篇本身，不能当导语，否则整篇被重复渲染一次
    segments = [c for c in re.split(r"(?m)^(?=#{3,4} )", text) if c.strip().startswith("##")]
    head_part = re.split(r"(?m)^#{3,4} ", text, maxsplit=1)[0]
    chunks = [c for c in segments if not TIER_HEADING.match(re.sub(r"^#{3,4}\s+", "", c.strip()))]
    tiers = [c for c in segments if TIER_HEADING.match(re.sub(r"^#{3,4}\s+", "", c.strip()))]
    if segments:
        intro_lines = [ln for ln in head_part.split("\n") if ln.strip()]
    else:
        intro_lines = [ln for ln in text.split("\n") if ln.strip()]

    # 无逐篇块时本节全是题录；题录列表可能挂在「### B. 题录速览」标题之后（不在 intro 里），
    # 所以按全节统计 - 条目，否则会印出「本节 0 条题录」却在其下列出多条。
    count = len(chunks) if chunks else len([ln for ln in text.split("\n") if ln.strip().startswith("- ")])
    unit = "篇，按相关度排序" if chunks else "条题录，摘要暂缺"

    out = [
        f'<table cellpadding="0" cellspacing="0" width="100%" style="width:100%;'
        f'border-collapse:collapse;margin:26px 0 0"><tr><td style="padding:0 0 8px;'
        f'border-bottom:2px solid {NAVY}">'
        f'<p style="margin:0;font:700 17px/1.5 {SANS};color:{NAVY}">'
        f'{html.escape(cn_number(number))}、{inline(title)}</p>'
        f'<p style="margin:2px 0 0;font:11.5px/1.6 {SANS};color:{SUBTLE}">本节 {count} {unit}</p>'
        f"</td></tr></table>",
    ]

    bullet_lines = [ln.strip()[2:] for ln in intro_lines if ln.strip().startswith("- ")]
    para_lines = [s for s in (ln.strip() for ln in intro_lines)
                  if s and not s.startswith(("- ", "|"))]
    for s in para_lines:
        out.append(p(inline(s), f"font:12.5px/1.7 {SANS};color:{MUTED}"))
    if not chunks and bullet_lines:
        out.append(f'<ul style="margin:8px 0 0;padding-left:20px;font:12.5px/1.75 {SANS};color:{MUTED}">')
        for b in bullet_lines:
            out.append(f'<li style="margin:0 0 5px">{inline(b)}</li>')
        out.append("</ul>")

    # 保持原文顺序：分档标题（A. 深度解读）夹在论文之间时要落在原位
    paper_no = 0
    for seg in segments:
        lines = [ln for ln in seg.split("\n") if ln.strip()]
        tier = re.sub(r"^#{3,4}\s+", "", lines[0].strip())
        if TIER_HEADING.match(tier):
            out.append(f'<p style="margin:18px 0 0;font:700 12px/1.6 {SANS};color:{NAVY};'
                       f'letter-spacing:1px">{inline(tier)}</p>')
            # 分档标题后可以直接跟题录列表（旧提示词常写成 "### B. 题录速览"），
            # 这些段因标题级别被切块逻辑归为 tier，不能随标题一起丢掉。
            rest = [ln.strip() for ln in lines[1:] if ln.strip()]
            tier_bullets = [ln[2:].strip() for ln in rest if ln.startswith("- ")]
            tier_paras = [ln for ln in rest if not ln.startswith(("- ", "|"))]
            for s in tier_paras:
                out.append(p(inline(s), f"font:12.5px/1.7 {SANS};color:{MUTED}"))
            if tier_bullets:
                out.append(f'<ul style="margin:8px 0 0;padding-left:20px;'
                           f'font:12.5px/1.75 {SANS};color:{MUTED}">')
                for b in tier_bullets:
                    out.append(f'<li style="margin:0 0 5px">{inline(b)}</li>')
                out.append("</ul>")
            continue
        paper_no += 1
        parsed = parse_paper(lines)
        if collected is not None:
            collected.append(parsed)
        out.append(render_paper(paper_no, parsed))
    return "".join(out)


def build_html(markdown_text: str) -> tuple[str, str]:
    title, subtitle, sections = split_sections(markdown_text.splitlines())

    body: list[str] = []
    journal_no = 0
    collected: list[dict] = []
    matched_total = 0
    for name, body_lines in sections:
        if name.startswith("本期统计"):
            body.append(render_stats(body_lines))
            stats_text = " ".join(body_lines)
            hit = re.search(r"命中\s*(\d+)\s*篇", stats_text)
            if hit:
                matched_total = int(hit.group(1))
        elif name.startswith("本期观察"):
            continue  # 放到文末，和 Word 版式一致
        else:
            journal_no += 1
            body.append(render_journal(name, body_lines, journal_no, collected))

    # 统计条放在统计节之后、各刊之前；旧归档没有分层字段时 render_evidence_band 返回空。
    # 题录速览没有逐篇字段，用「命中总数 - 深度解读条数」补进分母。
    quick_count = max(0, matched_total - len(collected)) if matched_total else 0
    band = render_evidence_band(collected, quick_count)
    if band and body:
        body.insert(1, band)

    observation = ""
    for name, body_lines in sections:
        if name.startswith("本期观察"):
            observation = render_observation(body_lines)

    head = [
        f'<p style="margin:0 0 6px;font:11px/1.5 {SANS};color:{SUBTLE};letter-spacing:3px">'
        f"每 日 文 献 追 踪</p>",
        f'<p style="margin:0 0 8px;font:700 21px/1.45 {SANS};color:{NAVY}">'
        f'{html.escape(title or "文献摘要")}</p>',
    ]
    for s in subtitle:
        head.append(p(inline(s), f"font:12.5px/1.7 {SANS};color:{MUTED}"))

    foot = (
        f'<table cellpadding="0" cellspacing="0" width="100%" style="width:100%;'
        f'border-collapse:collapse;margin:24px 0 0"><tr><td style="padding:12px 0 0;'
        f'border-top:1px solid {RULE}">'
        f'<p style="margin:0;font:11px/1.7 {SANS};color:{SUBTLE}">'
        f"英文摘要为出版商原文照录，未作改写；中文摘要与创新点据原文归纳；"
        f"本邮件与同日归档的 Word 版内容一致。</p>"
        f'<p style="margin:3px 0 0;font:11px/1.7 {SANS};color:{SUBTLE}">'
        f"daily-literature-digest · 自动发送</p></td></tr></table>"
    )

    doc = (
        f'<div style="margin:0;padding:16px 8px;background:#EEF1F5">'
        '<table cellpadding="0" cellspacing="0" width="100%" style="width:100%;border-collapse:collapse">'
        '<tr><td align="center">'
        '<table cellpadding="0" cellspacing="0" width="680" style="width:100%;max-width:680px;'
        f'border-collapse:collapse;background:{CARD};border:1px solid {RULE}">'
        '<tr><td style="padding:26px 28px 20px">'
        + "".join(head) + "".join(body) + observation + foot +
        "</td></tr></table></td></tr></table></div>"
    )
    return (title or "文献摘要"), doc


BLOCK_TAG = re.compile(r"(?=<(?:/?table|/?tr|/?td|/?ul|/?ol|/?li|/?div|p)[ >])")


def make_readable(doc: str, width: int = 900) -> str:
    """在块级标签前与长行内的空格处换行。

    HTML 里这些空白会被折叠，渲染结果不变；好处是文件按行可读——把邮件正文交给
    发信工具时，行长度超过 2000 字符的文本读进上下文会被截断，整段正文就读不全。
    """
    lines = BLOCK_TAG.sub("\n", doc).split("\n")
    out: list[str] = []
    for line in lines:
        while len(line) > width:
            cut = line.rfind(" ", 0, width)
            if cut < width // 2:      # 没有合适空格（中文长句）就硬切，硬切后补一个换行
                cut = width
                out.append(line[:cut])
                line = line[cut:]
            else:
                out.append(line[:cut])
                line = line[cut + 1:]
        out.append(line)
    return "\n".join(x for x in out if x != "")


def main() -> int:
    parser = argparse.ArgumentParser(description="Render digest Markdown to an HTML mail body.")
    parser.add_argument("markdown_path")
    parser.add_argument("html_path")
    parser.add_argument("--subject-out", default=None,
                        help="Optional path to write the plain-text subject line.")
    args = parser.parse_args()

    source = Path(args.markdown_path)
    subject, doc = build_html(source.read_text(encoding="utf-8"))

    target = Path(args.html_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(make_readable(doc), encoding="utf-8")
    if args.subject_out:
        Path(args.subject_out).write_text(subject, encoding="utf-8")

    print(str(target.resolve()))
    print(f"subject: {subject}")
    print(f"size: {len(doc.encode('utf-8'))} bytes | papers: {doc.count('英文摘要')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

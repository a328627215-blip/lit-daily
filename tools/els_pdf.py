"""Elsevier 全文 XML → 可读 HTML → PDF（本机生成，需要机构网络出口）。

用法：
    python tools/els_pdf.py 10.1016/j.xxx.2026.123456 -o out.pdf
"""
from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://api.elsevier.com/content/article/doi/%s?httpAccept=text/xml"
PDF_API = "https://api.elsevier.com/content/article/doi/%s?httpAccept=application/pdf"

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]


def find_chrome() -> str | None:
    for p in CHROME_CANDIDATES:
        if Path(p).exists():
            return p
    for name in ("chrome", "msedge", "google-chrome", "chromium"):
        hit = shutil.which(name)
        if hit:
            return hit
    return None


def _text(node) -> str:
    return re.sub(r"\s+", " ", "".join(node.itertext())).strip()


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
"""显式禁用代理：本机与 CI 的代理变量差异会让请求忽成忽败，脚本自己决定直连。"""


def _get(url: str, api_key: str, accept: str, timeout: int, tries: int = 3) -> bytes:
    global _LAST_API_TS
    last: Exception | None = None
    for i in range(tries):
        _LAST_API_TS = _throttle(_LAST_API_TS, API_GAP)
        req = urllib.request.Request(
            url, headers={"X-ELS-APIKey": api_key, "User-Agent": "lit-digest/1.0", "Accept": accept}
        )
        try:
            with _OPENER.open(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError:
            raise
        except Exception as exc:  # noqa: BLE001
            last = exc
            if i < tries - 1:
                continue
    raise last or RuntimeError("request failed")


def fetch_xml(doi: str, api_key: str, timeout: int = 150) -> bytes:
    return _get(API % urllib.parse.quote(doi, safe="/"), api_key, "text/xml", timeout)


def fetch_pdf(doi: str, api_key: str, timeout: int = 180) -> bytes:
    return _get(PDF_API % urllib.parse.quote(doi, safe="/"), api_key, "application/pdf", timeout)


def pdf_pages(blob: bytes) -> int:
    """粗数页数：只看 /Type /Page，跳过 /Pages。用于判断拿到的是首页还是全文。"""
    return len(re.findall(rb"/Type\s*/Page(?![s])", blob))


def probe_pdf_len(doi: str, api_key: str, timeout: int = 40) -> int:
    """只问官方 PDF 有多大（Range: 0-0，收到头就断开），返回字节数；不确定返回 0。

    用途：20 MB 的全文在移动宽带上要拉几分钟，而内容流那种体积压图也救不回来，
    所以先看 Content-Length，超 SKIP_NATIVE_MB 直接不下载、走 XML。
    """
    url = PDF_API % urllib.parse.quote(doi, safe="/")
    req = urllib.request.Request(url, headers={
        "X-ELS-APIKey": api_key, "Accept": "application/pdf",
        "Range": "bytes=0-0", "User-Agent": "lit-digest/1.0"})
    try:
        with _OPENER.open(req, timeout=timeout) as res:
            n = int(res.headers.get("Content-Length") or 0)
            res.close()
            return n
    except urllib.error.HTTPError as exc:
        try:
            return int(exc.headers.get("Content-Length") or 0)
        except Exception:  # noqa: BLE001
            return 0
    except Exception:  # noqa: BLE001
        return 0


def shrink_pdf(blob: bytes, max_w: int | None = None, quality: int | None = None) -> bytes:
    """把官方 PDF 里的位图重压成 JPEG 并降宽，返回新 PDF；失败返回 b""。

    只动图片：正文、公式、表格线都是矢量，仍可选中复制，版式一页不改。
    2026-12-15 实测 10.1016/j.dt.2026.11.011：7.93 MB → 2.48 MB，40 页 22 图不变。
    """
    max_w = max_w or SHRINK_MAX_W
    quality = quality or SHRINK_QUALITY
    try:
        import pymupdf  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return b""
    try:
        doc = pymupdf.open(stream=blob, filetype="pdf")
        try:
            doc.subset_fonts()
        except Exception:  # noqa: BLE001
            pass
        done: dict[int, bytes | None] = {}
        for page in doc:
            for img in page.get_images(full=True):
                xref = img[0]
                if xref not in done:
                    try:
                        pix = pymupdf.Pixmap(doc, xref)
                        if pix.alpha:  # 带透明的图换成 JPEG 会变黑底，宁可不动
                            done[xref] = None
                        else:
                            if pix.n != 3:
                                pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
                            while pix.width > max_w:
                                pix.shrink(1)
                            done[xref] = pix.tobytes("jpeg", jpg_quality=quality)
                    except Exception:  # noqa: BLE001
                        done[xref] = None
                if done.get(xref):
                    try:
                        page.replace_image(xref, stream=done[xref])
                    except Exception:  # noqa: BLE001
                        pass
        out = doc.tobytes(garbage=4, deflate=True, clean=True)
        doc.close()
        return out if out and len(out) < len(blob) else b""
    except Exception:  # noqa: BLE001
        return b""


CE = "{http://www.elsevier.com/xml/common/dtd}"
SVAPI = "{http://www.elsevier.com/xml/svapi/article/dtd}"


def _flat(el) -> str:
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip()


def _local(el) -> str:
    return el.tag.split("}")[-1]


def _child(parent, name: str):
    for e in parent:
        if _local(e) == name:
            return e
    return None


def _children(parent, name: str) -> list:
    return [e for e in parent if _local(e) == name]


# ---------------------------------------------------------------- 插图
FIG_CDN = "https://ars.els-cdn.com/content/image/1-s2.0-%s-%s_lrg.jpg"
FIG_MAX_W = 1180
FIG_QUALITY = 82
_FIG_CACHE: dict[str, bytes] = {}

# —— 反封号节流（2026-12-14 用户要求：不许批量下载，会触发出版社风控封账号/IP）——
# 一篇论文的图常二三十张，按原样逐张拉就是一次小型爬站。这里：单篇最多 6 张，
# 相邻两张之间停 FIG_GAP 秒；API 调用之间也停 API_GAP 秒。宁可图少几张，
# 也不能让账号被限权——账号一封，全文接口和摘要全都没了。
FIG_MAX_PER_PAPER = 6
FIG_GAP = 1.5
API_GAP = 1.0
# 官方 PDF 的体积闸门（MB）：超过先尝试压图（文字矢量不动），仍超就用 XML 排版
NATIVE_MAX_MB = 7.0
# 官方 PDF 超过这个体积就不下载了（内容流占大头，压图也救不回来），直接走 XML，
# 免得为了一篇 20 MB 的文件白拉一遍（移动宽带下要几分钟）。
SKIP_NATIVE_MB = 12.0
# 压图参数：正文双栏里的图 1300 px 宽足够，JPEG q70 肉眼看不出差别
SHRINK_MAX_W = 1300
SHRINK_QUALITY = 70
_FIG_COUNT = 0
_LAST_FIG_TS = 0.0
_LAST_API_TS = 0.0


def _throttle(last_ts: float, gap: float) -> float:
    """离上次请求不足 gap 秒就补足，返回本次请求的时间戳。"""
    now = time.time()
    wait = gap - (now - last_ts)
    if last_ts and wait > 0:
        time.sleep(wait)
        now = time.time()
    return now


def _figure_bytes(href: str) -> bytes:
    """href 形如 pii:S0143974X26006413/gr1 → 从 Elsevier CDN 取大图（无需 API Key）。

    图注/坐标轴字号小，多用「标准图」会糊，优先 _lrg 并在本机降采样压体积。
    受 FIG_MAX_PER_PAPER 限制：一篇最多取这么多张，超出直接放弃（不报错），
    避免「一次几十张图」被 CDN 侧当成抓取。
    """
    global _FIG_COUNT, _LAST_FIG_TS
    if not href or "/" not in href:
        return b""
    if href in _FIG_CACHE:
        return _FIG_CACHE[href]
    if _FIG_COUNT >= FIG_MAX_PER_PAPER:
        print("  [info] 本篇已取 %d 张图，其余跳过（限流保护）" % _FIG_COUNT)
        return b""
    _LAST_FIG_TS = _throttle(_LAST_FIG_TS, FIG_GAP)
    _FIG_COUNT += 1
    pii, loc = href.split("/", 1)
    pii = pii.split(":")[-1].replace("-", "").replace("(", "").replace(")", "")
    url = FIG_CDN % (pii, loc)
    blob = b""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with _OPENER.open(req, timeout=40) as r:
            blob = r.read()
    except Exception as exc:  # noqa: BLE001
        print("  [warn] 取图失败 %s：%s" % (loc, exc))
    if blob[:2] == b"\xff\xd8":
        blob = _shrink(blob)
    _FIG_CACHE[href] = blob
    return blob


def _shrink(blob: bytes) -> bytes:
    """按宽度降到 1180px、JPEG q82：原件常 300–800KB，26 张就是十几 MB。"""
    try:
        import io

        from PIL import Image

        im = Image.open(io.BytesIO(blob)).convert("RGB")
        if im.width > FIG_MAX_W:
            h = int(im.height * FIG_MAX_W / im.width)
            im = im.resize((FIG_MAX_W, h), Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, "JPEG", quality=FIG_QUALITY, optimize=True)
        small = out.getvalue()
        return small if len(small) < len(blob) else blob
    except Exception:  # noqa: BLE001
        return blob


def _figure_html(label: str, caption: str, href: str) -> str:
    blob = _figure_bytes(href)
    if not blob:
        return ('<div class="fig"><div class="fcap"><b>%s</b> %s'
                '<br><span class="fna">（图片未能取回，原文见 doi）</span></div></div>'
                % (html.escape(label), html.escape(caption)))
    import base64
    return ('<div class="fig"><img src="data:image/jpeg;base64,%s">'
            '<div class="fcap"><b>%s</b> %s</div></div>'
            % (base64.b64encode(blob).decode(), html.escape(label), html.escape(caption)))



def _walk_blocks(sec):
    """按文档顺序取本节自己的段落与插图（不进入子 section，子节单独处理）。

    返回 ("p", 正文, "") 或 ("fig", 标签\\x00 图注, 图片 href)。
    """
    for child in sec:
        name = _local(child)
        if name == "para":
            txt = _flat(child)
            if txt:
                yield ("p", txt, "")
        elif name == "figure":
            yield _figure_block(child)
        elif name == "floats":
            for fig in child.iter(CE + "figure"):
                yield _figure_block(fig)


def _figure_block(fig):
    lab_el = _child(fig, "label")
    label = _flat(lab_el) if lab_el is not None else ""
    cap_el = _child(fig, "caption")
    caption = _flat(cap_el) if cap_el is not None else ""
    href = ""
    for link in fig.iter(CE + "link"):
        loc = link.get("locator") or ""
        if loc.startswith("gr"):
            href = link.get("{http://www.w3.org/1999/xlink}href") or ""
            if not href:
                href = ""
            break
    return ("fig", (label or "图") + "\x00" + caption, href)


def xml_to_html(raw: bytes) -> tuple[str, dict]:
    import xml.etree.ElementTree as ET

    root = ET.fromstring(raw)
    core = None
    for e in root:
        if _local(e) == "coredata":
            core = e
            break

    def pick(tag: str) -> str:
        if core is None:
            return ""
        el = _child(core, tag)
        return _flat(el) if el is not None else ""

    title = pick("title")
    journal = pick("publicationName")
    doi = pick("doi")
    abstract = pick("description")
    authors = [_flat(c) for c in _children(core, "creator")] if core is not None else []

    pmap = {c: p for p in root.iter() for c in p}
    # Elsevier 把插图全塞在 article 级的 <ce:floats> 里，不在正文段落间。
    # 于是按「首次被正文引用」插到对应段落后面；从没被引用的放到文末。
    pending: dict[int, tuple] = {}
    order: list[tuple] = []
    for fig in root.iter(CE + "figure"):
        blk = _figure_block(fig)
        m = re.search(r"(\d+)", blk[1].split("\x00")[0])
        n = int(m.group(1)) if m else None
        if n is not None and n not in pending:
            pending[n] = blk
            order.append((n, blk))
    fig_ref = re.compile(r"Fig(?:ure)?s?\.?\s*(\d+)", re.I)

    blocks_of = lambda sec: [b for b in _walk_blocks(sec)]
    sections: list = []
    for sec in root.iter(CE + "section"):
        head_el = _child(sec, "section-title")
        head = _flat(head_el) if head_el is not None else ""
        blocks = blocks_of(sec)
        if not blocks and not head:
            continue
        depth, cur = 1, pmap.get(sec)
        while cur is not None:
            if cur.tag == CE + "section":
                depth += 1
            cur = pmap.get(cur)
        sections.append((depth, head, blocks))

    body_html: list[str] = []
    placed: set[int] = set()

    def emit_figs(nums) -> None:
        for n in nums:
            blk = pending.get(n)
            if blk is None or n in placed:
                continue
            placed.add(n)
            label, _, caption = blk[1].partition("\x00")
            body_html.append(_figure_html(label, caption, blk[2]))

    for depth, head, blocks in sections:
        if head:
            lvl = "h2" if depth <= 1 else "h3"
            body_html.append("<%s>%s</%s>" % (lvl, html.escape(head), lvl))
        for kind, text, href in blocks:
            if kind == "p":
                body_html.append("<p>%s</p>" % html.escape(text))
                emit_figs(int(x) for x in fig_ref.findall(text) if x.isdigit())
            else:
                label, _, caption = text.partition("\x00")
                body_html.append(_figure_html(label, caption, href))
    rest = [n for n, _ in order if n not in placed]
    if rest:
        body_html.append("<h2>附：正文未引用的图</h2>")
        emit_figs(rest)

    doc = """<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<style>
@page {{ size: A4; margin: 18mm 16mm; }}
body {{ font-family: "Times New Roman", "Songti SC", serif; font-size: 10.5pt; line-height: 1.65; color: #1a1a1a; }}
h1 {{ font-size: 15pt; line-height: 1.35; margin: 0 0 6px; }}
h2 {{ font-size: 11.5pt; margin: 18px 0 6px; border-left: 3px solid #888; padding-left: 8px; }}
h3 {{ font-size: 10.5pt; margin: 13px 0 5px; color: #333; }}
p {{ margin: 0 0 7px; text-align: justify; }}
.meta {{ font-size: 9pt; color: #555; margin-bottom: 4px; }}
.abs {{ background: #f4f4f4; padding: 10px 12px; margin: 10px 0 16px; font-size: 9.8pt; }}
.note {{ margin-top: 26px; font-size: 8.5pt; color: #777; border-top: 1px solid #ccc; padding-top: 8px; }}
.fig {{ margin: 12px 0 14px; page-break-inside: avoid; text-align: center; }}
.fig img {{ max-width: 100%; border: 1px solid #ddd; }}
.fcap {{ font-size: 9pt; color: #333; text-align: left; margin-top: 5px; line-height: 1.5; }}
.fna {{ color: #999; }}
</style></head><body>
<h1>{title}</h1>
<div class="meta">{journal} · {doi}</div>
<div class="meta">{authors}</div>
<div class="abs"><b>Abstract</b><br>{abstract}</div>
{body}
<div class="note">本文件由 Elsevier 全文 XML 自动排版，仅供订阅者个人阅读；原始版式、公式与图表请见 https://doi.org/{doi}</div>
</body></html>""".format(
        title=html.escape(title or "(无标题)"),
        journal=html.escape(journal),
        doi=html.escape(doi),
        authors=html.escape("; ".join(authors[:12])),
        abstract=html.escape(abstract) if abstract else "（该篇未提供结构化摘要）",
        body="\n".join(body_html) if body_html else "<p>（未取到正文段落）</p>",
    )
    meta = {"title": title, "journal": journal, "doi": doi, "authors": authors[:12],
            "sections": len(sections),
            "paras": sum(1 for _, _, bl in sections for k, _, _ in bl if k == "p"),
            "figs": len(placed), "figs_total": len(order),
            "chars": sum(len(t) for _, _, bl in sections for k, t, _ in bl if k == "p")}
    return doc, meta


def xml_to_text(raw: bytes, max_chars: int = 9000) -> str:
    """从 Elsevier 全文 XML 抽纯文本（标题/摘要/章节正文），给云端 AI「读原文」写解读。

    不取图注、表格与参考文献；按 max_chars 截断到段落边界。取不到正文时返回空串。
    """
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(raw)
    except Exception:  # noqa: BLE001
        return ""
    core = next((e for e in root if _local(e) == "coredata"), None)

    def pick(tag: str) -> str:
        if core is None:
            return ""
        el = _child(core, tag)
        return _flat(el) if el is not None else ""

    parts: list[str] = []
    title, journal, abstract = pick("title"), pick("publicationName"), pick("description")
    if title:
        parts.append(title)
    if journal:
        parts.append("期刊：%s" % journal)
    if abstract:
        parts.append("摘要：%s" % abstract)
    for sec in root.iter(CE + "section"):
        head_el = _child(sec, "section-title")
        head = _flat(head_el) if head_el is not None else ""
        paras = [t for k, t, _h in _walk_blocks(sec) if k == "p" and t.strip()]
        if not paras and not head:
            continue
        if head:
            parts.append("## %s" % head)
        parts.extend(paras)
    seen: set[str] = set()
    lines: list[str] = []
    for p in parts:
        s = p.strip()
        if s and s not in seen:
            seen.add(s)
            lines.append(s)
    txt = "\n".join(lines)
    if len(txt) > max_chars:
        cut = txt.rfind("\n", 0, max_chars)
        txt = txt[:cut if cut > max_chars * 0.6 else max_chars]
    return txt


def html_to_pdf(html_text: str, out_path: Path, chrome: str) -> bool:
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "doc.html"
        src.write_text(html_text, encoding="utf-8")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [chrome, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
               "--virtual-time-budget=4000",
               "--print-to-pdf=%s" % out_path.resolve(), src.resolve().as_uri()]
        try:
            subprocess.run(cmd, check=True, timeout=180,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as exc:  # noqa: BLE001
            print("  [warn] chrome 打印失败：%s" % exc)
            return False
    return out_path.exists() and out_path.stat().st_size > 20000


def build(doi: str, out_path: Path, api_key: str) -> dict:
    """优先走官方 PDF（版式原样）；拿不到、太小或体积过大时退到 XML 自排版。

    2026-12-15 实测结论：官方 PDF 能不能下，取决于**学报级订阅**（同一条 Key 下 j.apm 给
    20 MB 全文、j.compstruct 只给 1 页）。能下时按这条路走：
        先探体积（Range 0-0）→ > SKIP_NATIVE_MB 直接不下载，省流量走 XML；
        ≤ NATIVE_MAX_MB          → 官方 PDF 原样用
        >  NATIVE_MAX_MB          → 压图（只换位图，文字矢量不动）→ 仍超则退 XML
    """
    global _FIG_COUNT
    _FIG_COUNT = 0  # 每篇重新计图，限流按篇算
    res = {"doi": doi, "mode": "", "pages": 0, "bytes": 0, "meta": {}}
    chrome = find_chrome()

    size_hint = 0
    try:
        size_hint = probe_pdf_len(doi, api_key)
    except Exception:  # noqa: BLE001
        pass

    try:
        blob = b""
        if size_hint > SKIP_NATIVE_MB * 1048576:
            res["note_pdf"] = ("官方 PDF 约 %.1f MB，超过 %.0f MB 不下载，改用 XML 排版"
                               % (size_hint / 1048576, SKIP_NATIVE_MB))
            print("  [info] 官方 PDF 约 %.1f MB，跳过下载，走 XML 排版" % (size_hint / 1048576))
        else:
            blob = fetch_pdf(doi, api_key)
        pages = pdf_pages(blob)
        size_mb = len(blob) / 1048576
        if pages >= 2 and size_mb <= NATIVE_MAX_MB:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(blob)
            res.update(mode="official", pages=pages, bytes=len(blob))
            return res
        if pages >= 2:
            # 超闸门先压图：正文、公式、表格线都是矢量，压完仍是出版社原版式
            small = shrink_pdf(blob)
            if small and len(small) <= NATIVE_MAX_MB * 1048576:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(small)
                res.update(mode="official-shrunk", pages=pages, bytes=len(small))
                res["note_pdf"] = ("官方 PDF %.1f MB → 压图后 %.1f MB（文字矢量未动）"
                                   % (size_mb, len(small) / 1048576))
                print("  [info] 官方 PDF %.1f MB，压图后 %.1f MB，采用"
                      % (size_mb, len(small) / 1048576))
                return res
            res["note_pdf"] = ("官方 PDF %.1f MB，压图后仍超 %.0f MB，改用 XML 排版"
                               % (size_mb, NATIVE_MAX_MB))
            print("  [info] 官方 PDF %.1f MB，压图救不回来，改走 XML 排版" % size_mb)
        elif blob:
            # 2026-12-15 实测：同一条 Key 下，Applied Mathematical Modelling 能拿 20 MB 全文，
            # Composite Structures 却只回 1 页（X-ELS-Status: not entitled to resource）
            # ⇒ 权限是「按刊」授权，不是全局开关。这里必须留痕，否则看起来像代码没走对。
            res["note_pdf"] = "官方 PDF 只给 %d 页（该刊不在机构授权范围内）" % pages
            print("  [info] 官方 PDF 只有 %d 页，属按刊未授权，改走 XML 全文" % pages)
    except Exception as exc:  # noqa: BLE001
        res["note_pdf"] = str(exc)

    try:
        raw = fetch_xml(doi, api_key)
    except Exception as exc:  # noqa: BLE001
        res["error"] = "XML 取不到：%s" % exc
        return res

    html_text, meta = xml_to_html(raw)
    res["meta"] = meta
    res["fulltext"] = xml_to_text(raw)  # 顺手留给全文节选包，避免为无摘要论文重复请求
    if not chrome:
        res["error"] = "找不到 Chrome，无法打印 PDF"
        return res
    if html_to_pdf(html_text, out_path, chrome):
        res.update(mode="xml-layout", pages=0, bytes=out_path.stat().st_size)
    else:
        res["error"] = "打印失败"
    return res


if __name__ == "__main__":
    key = os.environ.get("ELSEVIER_API_KEY", "").strip()
    if not key:
        sys.exit("缺少 ELSEVIER_API_KEY")
    if len(sys.argv) < 2:
        sys.exit("用法：els_pdf.py <DOI> [输出路径]")
    doi = sys.argv[1]
    out = Path(sys.argv[2] if len(sys.argv) > 2 else "out.pdf")
    print(json.dumps(build(doi, out, key), ensure_ascii=False, indent=1))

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
    last: Exception | None = None
    for i in range(tries):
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
    sections: list = []
    for sec in root.iter(CE + "section"):
        head_el = _child(sec, "section-title")
        head = _flat(head_el) if head_el is not None else ""
        paras = [_flat(p) for p in _children(sec, "para")]
        if not paras and not head:
            continue
        depth, cur = 1, pmap.get(sec)
        while cur is not None:
            if cur.tag == CE + "section":
                depth += 1
            cur = pmap.get(cur)
        sections.append((depth, head, [p for p in paras if p]))

    body_html: list[str] = []
    for depth, head, paras in sections:
        if head:
            lvl = "h2" if depth <= 1 else "h3"
            body_html.append("<%s>%s</%s>" % (lvl, html.escape(head), lvl))
        for p in paras:
            body_html.append("<p>%s</p>" % html.escape(p))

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
            "paras": sum(len(p) for _, _, p in sections),
            "chars": sum(len(x) for _, _, p in sections for x in p)}
    return doc, meta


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
    """优先走官方 PDF（版式原样）；只有 1 页时退到 XML 自排版。"""
    res = {"doi": doi, "mode": "", "pages": 0, "bytes": 0, "meta": {}}
    chrome = find_chrome()

    try:
        blob = fetch_pdf(doi, api_key)
        pages = pdf_pages(blob)
        if pages >= 2:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(blob)
            res.update(mode="official", pages=pages, bytes=len(blob))
            return res
    except Exception as exc:  # noqa: BLE001
        res["note_pdf"] = str(exc)

    try:
        raw = fetch_xml(doi, api_key)
    except Exception as exc:  # noqa: BLE001
        res["error"] = "XML 取不到：%s" % exc
        return res

    html_text, meta = xml_to_html(raw)
    res["meta"] = meta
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

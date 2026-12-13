#!/usr/bin/env python3
"""Zero-dependency OpenAI-compatible LLM summarizer for unattended (GitHub Actions / cron) runs.

Reads a fetch JSON produced by daily_literature_digest.py, generates strictly
abstract-grounded Chinese summaries & innovation bullets, and writes:
  - <output_dir>/YYYY-MM-DD.md           (canonical Markdown digest archive)
  - <output_dir>/data/zh_YYYY-MM-DD.json (structured Chinese summary map)

Hard anti-hallucination boundary:
  - Papers with missing abstracts are NEVER sent to the LLM; they are recorded as
    title-only (`题名筛选`, `摘要暂缺（出版商未开放）`, `innovations: []`).
  - `evidence_level` is NEVER upgraded to `原文核对` here.

Environment variables:
  LLM_API_KEY   API key (required unless --mock is set)
  LLM_BASE_URL  OpenAI-compatible base URL (default: https://api.deepseek.com/v1)
  LLM_MODEL     Model name (default: deepseek-chat)

Usage:
    python summarize_llm.py --data /abs/data/2026-12-13T010000Z.json \
        --out-md /abs/2026-12-13.md --out-zh /abs/data/zh_2026-12-13.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

SYSTEM_PROMPT = """你是一名严谨的科研文献摘要助手。你将收到若干篇学术论文的标题与英文摘要（仅开放元数据），请严格依据提供的英文摘要为每篇输出 JSON，严禁编造英文摘要中未出现的数据、方法、结论或外推条件。

返回格式必须是 JSON 对象：
{
  "items": [
    {
      "doi": "与输入完全一致的 doi 或 id",
      "zh_title": "准确自然的中文标题",
      "zh": "严格按【问题】...【方法】...【发现】...三段式写成的一段紧凑中文摘要（约120-200字）",
      "inno": ["创新点1（一句话，有摘要依据）", "创新点2（一句话，有摘要依据）"],
      "boundary": "适用边界（材料/试件/工况/尺度等限定条件；若摘要未提及则写：论文未讨论外推条件）",
      "keywords": ["3到5个简洁英文或中文专业关键词"]
    }
  ]
}
只输出合法 JSON，不要附带 Markdown 代码块之外的多余解释。"""


def call_openai_chat(
    messages: list[dict[str, str]],
    *,
    api_key: str,
    base_url: str,
    model: str,
    timeout: int = 90,
) -> str:
    endpoint = base_url.rstrip("/") + "/chat/completions"
    body = json.dumps({
        "model": model,
        "messages": messages,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
    }, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "daily-literature-digest/2.0",
    }
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = json.loads(resp.read().decode("utf-8", errors="replace"))
            return str(raw["choices"][0]["message"]["content"])
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:300]
            # Retry once without response_format if provider rejects json_object
            if exc.code == 400 and "response_format" in err_body and attempt == 0:
                body = json.dumps({
                    "model": model,
                    "messages": messages,
                    "temperature": 0.2,
                }, ensure_ascii=False).encode("utf-8")
                continue
            last_err = RuntimeError(f"LLM HTTP {exc.code}: {err_body}")
            if exc.code in (401, 403):
                raise last_err
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(2.0 * (attempt + 1))
    raise RuntimeError(f"LLM 调用失败：{last_err}")


def parse_llm_json(text: str) -> list[dict[str, Any]]:
    s = (text or "").strip()
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", s)
    if m:
        s = m.group(1).strip()
    data = json.loads(s)
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        items = data.get("items") or data.get("papers") or []
        if isinstance(items, list):
            return [x for x in items if isinstance(x, dict)]
    return []


def summarize_papers(
    papers: list[dict[str, Any]],
    *,
    api_key: str,
    base_url: str,
    model: str,
    batch_size: int = 5,
    mock: bool = False,
) -> dict[str, dict[str, Any]]:
    """Summarize papers with abstracts in batches; skip abstract-less papers strictly."""
    result: dict[str, dict[str, Any]] = {}
    with_abs: list[dict[str, Any]] = []
    for p in papers:
        key = str(p.get("doi") or p.get("state_key") or p.get("title") or "").strip()
        abs_en = str(p.get("abstract_en") or p.get("abstract") or "").strip()
        if not abs_en:
            result[key.lower()] = {
                "zh_title": "",
                "zh": "",
                "inno": [],
                "boundary": "",
                "keywords": list(p.get("keyword_hits") or []),
            }
        else:
            with_abs.append({"key": key, "paper": p, "abstract_en": abs_en})

    if mock:
        for item in with_abs:
            p = item["paper"]
            snippet = item["abstract_en"][:140]
            result[item["key"].lower()] = {
                "zh_title": f"[测试译题] {p.get('title', '')[:48]}",
                "zh": f"【问题】针对 {p.get('title', '')[:40]} 相关问题。【方法】基于英文摘要所述方法开展研究。【发现】{snippet}",
                "inno": ["依据英文摘要整理的创新点（mock 测试模式）。"],
                "boundary": "论文未讨论外推条件（mock 测试模式）。",
                "keywords": list(p.get("keyword_hits") or []),
            }
        return result

    if not api_key and with_abs:
        raise SystemExit("缺少 LLM_API_KEY 环境变量（如需离线测试请传 --mock）。")

    for i in range(0, len(with_abs), max(1, batch_size)):
        batch = with_abs[i : i + max(1, batch_size)]
        req_items = [
            {
                "doi": b["key"],
                "title": b["paper"].get("title", ""),
                "journal": b["paper"].get("journal", ""),
                "published_date": b["paper"].get("published_date", ""),
                "abstract_en": b["abstract_en"][:2800],
            }
            for b in batch
        ]
        user_msg = json.dumps({"papers": req_items}, ensure_ascii=False)
        raw_reply = call_openai_chat(
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_msg},
            ],
            api_key=api_key,
            base_url=base_url,
            model=model,
        )
        parsed_items = parse_llm_json(raw_reply)
        for pi in parsed_items:
            k = str(pi.get("doi") or "").strip().lower()
            if not k:
                continue
            result[k] = {
                "zh_title": str(pi.get("zh_title") or "").strip(),
                "zh": str(pi.get("zh") or "").strip(),
                "inno": [str(x).strip() for x in (pi.get("inno") or []) if str(x).strip()],
                "boundary": str(pi.get("boundary") or "").strip(),
                "keywords": [str(x).strip() for x in (pi.get("keywords") or []) if str(x).strip()],
            }
        if i + batch_size < len(with_abs):
            time.sleep(0.5)
    return result


def _render_pdf_tag(p: dict[str, Any]) -> str:
    acc = p.get("pdf_access") or ""
    pdf_url = p.get("pdf_url") or ""
    pub_pdf = p.get("publisher_pdf_url") or ""
    oa_land = p.get("oa_landing_url") or ""
    if acc == "open" and pdf_url:
        label = "PDF（免费阅读）" if p.get("oa_status") == "bronze" else "PDF（OA）"
        return f"[{label}]({pdf_url})"
    if acc == "preprint" and pdf_url:
        return f"[PDF]({pdf_url})"
    if acc == "preprint-only" and oa_land:
        return f"[预印本]({oa_land})"
    if acc == "subscription":
        return "`PDF 需机构订阅`"
    if pub_pdf:
        return f"[试 PDF]({pub_pdf})"
    return "`开放状态未知`"


def render_digest_markdown(payload: dict[str, Any], zh_map: dict[str, dict[str, Any]], run_day: str) -> str:
    """Render canonical Markdown archive strictly matching SKILL.md template."""
    papers = payload.get("papers") or []
    tiers = payload.get("tier_summary") or {}
    errors = payload.get("errors") or []
    with_abs = sum(1 for p in papers if (p.get("abstract_en") or p.get("abstract")))
    open_pdf = sum(1 for p in papers if p.get("pdf_access") in ("open", "preprint"))
    from_d = payload.get("window_from_date") or ""
    until_d = payload.get("window_until_date") or run_day

    lines: list[str] = [
        f"# 每日文献摘要 · {run_day}",
        "",
        "## 本期统计",
        "",
        f"- 检索窗口：{from_d} 至 {until_d}",
        f"- 本期命中：**{len(papers)}** 篇（A 类 **{tiers.get('A', 0)}** / B 类 **{tiers.get('B', 0)}** / C 类 **{tiers.get('C', 0)}**）",
        f"- 摘要覆盖：**{with_abs}/{len(papers)}** 篇有英文摘要；合法可直下 PDF：**{open_pdf}** 篇",
        f"- 丢弃仅模糊匹配（query-only）：{payload.get('dropped_query_only_count', 0)} 篇；接口异常：{len(errors)} 条",
        "",
    ]
    if errors:
        lines.append("**接口异常说明**")
        lines.append("")
        for err in errors[:10]:
            lines.append(f"- `{err.get('source', 'API')}`：{err.get('error', '')}")
        lines.append("")

    # Group by journal (preserving priority/tier order)
    by_journal: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in papers:
        j = str(p.get("journal") or "其他来源").strip()
        by_journal[j].append(p)

    idx = 0
    for journal, jpapers in sorted(by_journal.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        lines.append(f"## {journal}（{len(jpapers)} 篇）")
        lines.append("")
        for p in jpapers:
            idx += 1
            key = str(p.get("doi") or p.get("state_key") or p.get("title") or "").strip().lower()
            z = zh_map.get(key) or {}
            en_title = str(p.get("title") or "").strip()
            zh_title = z.get("zh_title") or en_title
            doi = str(p.get("doi") or "").strip()
            cite_link = str(p.get("cite_link") or (f"https://doi.org/{doi}" if doi else "")).strip()
            doi_md = f"[{doi}]({cite_link})" if (doi and cite_link) else (f"[原文链接]({cite_link})" if cite_link else "无 DOI")
            pub_date = str(p.get("published_date") or "").strip()
            tier_label = str(p.get("tier_label") or p.get("tier") or "C 扩展待核")
            ev_level = str(p.get("evidence_level") or ("摘要核对" if (p.get("abstract_en") or p.get("abstract")) else "题名筛选"))
            affs = p.get("affiliations") or []
            aff_str = "; ".join(affs) if isinstance(affs, list) else str(affs)
            corr = p.get("corresponding_authors") or []
            corr_str = "; ".join(corr) if isinstance(corr, list) else str(corr)
            hits = "、".join(p.get("keyword_hits") or [])

            lines.append(f"### {idx}. {zh_title}")
            lines.append("")
            if en_title and en_title != zh_title:
                lines.append(en_title)
                lines.append("")
            lines.append(f"`{journal} ｜ {pub_date or run_day} ｜ {doi_md}`")
            lines.append("")
            lines.append(f"- **分层**：{tier_label}")
            lines.append(f"- **证据等级**：{ev_level}")
            if p.get("filename"):
                lines.append(f"- **文件名**：`{p['filename']}`")
            if p.get("authors"):
                lines.append(f"- **作者**：{p['authors']}")
            if p.get("first_author_affiliation"):
                lines.append(f"- **第一作者单位**：{p['first_author_affiliation']}")
            if corr_str:
                lines.append(f"- **通讯作者**：{corr_str}")
            if aff_str:
                lines.append(f"- **全部单位**：{aff_str}")
            if hits:
                lines.append(f"- **关键词命中**：{hits}")
            lines.append(f"- **PDF**：{_render_pdf_tag(p)}")
            lines.append("")

            abs_en = str(p.get("abstract_en") or p.get("abstract") or "").strip()
            if abs_en:
                lines.append("> **英文摘要**")
                lines.append(">")
                lines.append(f"> {abs_en}")
                lines.append("")
            if z.get("zh"):
                lines.append(f"**中文摘要**　{z['zh']}")
                lines.append("")
            else:
                lines.append("**中文摘要**　摘要暂缺（出版商未开放，仅作题名级记录）。")
                lines.append("")
            if z.get("inno"):
                lines.append("**主要创新点**")
                lines.append("")
                for b in z["inno"]:
                    lines.append(f"- {b}")
                lines.append("")
            if z.get("boundary"):
                lines.append(f"**适用边界**：{z['boundary']}")
                lines.append("")

    if not papers:
        lines.append("## 本期结果")
        lines.append("")
        lines.append("本窗口内未检索到符合条件的新文献。")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="调用 OpenAI 兼容模型生成每日文献中文摘要与 Markdown 归档")
    ap.add_argument("--data", required=True, help="daily_literature_digest.py fetch 生成的 JSON")
    ap.add_argument("--out-md", required=True, help="输出归档 Markdown 路径")
    ap.add_argument("--out-zh", default="", help="输出中文摘要映射 JSON 路径")
    ap.add_argument("--batch-size", type=int, default=5)
    ap.add_argument("--mock", action="store_true", help="离线测试模式（不请求外部 API）")
    args = ap.parse_args(argv)

    data_path = Path(args.data).expanduser()
    payload = json.loads(data_path.read_text(encoding="utf-8"))
    run_day = str(payload.get("run_id") or date.today().isoformat())[:10]

    # 注意：环境变量存在但为空串（CI 里 `${{ secrets.X }}` 未配置就是这种）时，
    # os.environ.get 的默认值不会生效，必须再用 `or` 兜一层，否则会拼出
    # 空 base_url，报 "unknown url type: '/chat/completions'"。
    api_key = os.environ.get("LLM_API_KEY", "").strip()
    base_url = os.environ.get("LLM_BASE_URL", "").strip() or "https://api.deepseek.com/v1"
    model = os.environ.get("LLM_MODEL", "").strip() or "deepseek-chat"

    if not api_key and not args.mock:
        raise SystemExit(
            "未配置 LLM_API_KEY。云端请到仓库 Settings → Secrets and variables → Actions 添加；"
            "本地请设置环境变量。只想验证流程可加 --mock。"
        )

    zh_map = summarize_papers(
        payload.get("papers") or [],
        api_key=api_key,
        base_url=base_url,
        model=model,
        batch_size=args.batch_size,
        mock=args.mock,
    )

    if args.out_zh:
        out_zh = Path(args.out_zh).expanduser()
        out_zh.parent.mkdir(parents=True, exist_ok=True)
        out_zh.write_text(json.dumps(zh_map, ensure_ascii=False, indent=2), encoding="utf-8")

    md_text = render_digest_markdown(payload, zh_map, run_day)
    out_md = Path(args.out_md).expanduser()
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(md_text, encoding="utf-8")
    print(f"归档生成完成：{out_md.resolve()}（共 {len(payload.get('papers') or [])} 篇）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

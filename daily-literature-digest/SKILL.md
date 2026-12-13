---
name: daily-literature-digest
description: Set up, run, modify, or troubleshoot a personal AI literature digest that monitors Crossref, OpenAlex, and arXiv for new papers matching user-supplied research keywords, or sweeps a fixed list of journals by ISSN, filters out false hits, resolves open-access/PDF availability and downloads the legal OA PDFs, writes a Chinese (or configurable) Markdown summary archive, exports an Excel checklist, answers ad-hoc keyword searches across the journal list, and emails a daily digest through whatever mail tool the host has available. Use when the user asks for daily or weekly paper monitoring, journal/arXiv alerts, "papers in Nature Communications / CCR / this journal list", research keyword digests, a forwardable paper list, "download the PDFs", "search these journals for <term>", AI paper summaries by email, or a recurring 09:00 literature automation.
---

# Daily Literature Digest

## Overview

Builds a user's own daily literature digest. The bundled fetch script gathers open metadata and abstracts; the agent writes the interpretation, saves the archive, sends the email, and creates the recurring automation.

Division of labour, and the reason the script is deliberately dumb:

- **Script** (`scripts/daily_literature_digest.py`, standard library only) — queries Crossref by publisher member ID, arXiv's API, and OpenAlex for enrichment, then emits a JSON payload. It never calls an LLM, so it costs no tokens and cannot hallucinate.
- **Agent** — reads that JSON and writes the digest. Every interpretive sentence must trace back to a field in the JSON.

Hard boundary: do not read paywalled full text, and never auto-login to publisher or university sites during an unattended run. Handling PDFs the user logged in for is a separate, explicit task (see Full-Text Follow-Up).

## Setup Workflow

1. Confirm or infer these settings, asking only for what is genuinely unclear:
   - Recipient email for the digest.
   - Research keywords, grouped by theme. Crossref and arXiv need **English** terms; if the user gives Chinese topic names, keep the Chinese label but add the English terms that actually match.
   - Language (default `zh-CN`), timezone, schedule time (default `09:00`).
   - Sources (default: Elsevier, Springer Nature, Wiley, Taylor & Francis/Routledge, plus arXiv).
2. Create `daily-literature-digest.config.json` in the user's workspace — see `config.example.json` for a complete, working template. Minimum viable version:

   ```json
   {
     "recipient_email": "user@example.com",
     "crossref_mailto": "user@example.com",
     "language": "zh-CN",
     "timezone": "Asia/Shanghai",
     "schedule_time": "09:00",
     "output_dir": "daily-literature-digests",
     "keyword_groups": [
       { "label": "concrete", "terms": ["concrete", "UHPC", "ultra-high performance concrete"] },
       { "label": "metamaterial", "terms": ["metamaterial", "metastructure", "mechanical metamaterial"] }
     ],
     "include_arxiv": true,
     "rows": 20,
     "arxiv_rows": 25,
     "max_papers": 30
   }
   ```

   `crossref_mailto` is not optional in practice — without it you sit in Crossref's anonymous pool and get rate-limited. Put the user's real address there. Replace **both** `user@example.com` values; the fetch preflight rejects that placeholder.

   **Two retrieval modes.** `publishers` mode (default) searches Crossref by publisher member ID plus keywords: broad coverage, but it cannot pin a specific journal. `journals` mode pins journals by ISSN and is what you want when the user says "find papers in Nature Communications / CCR / whatever". Add:

   ```json
   {
     "journal_mode": "only",
     "journal_lookback_days": 30,
     "journal_filters": [
       { "name": "Nature Communications", "issn": "2041-1723" },
       { "name": "Cement and Concrete Research", "issn": "0008-8846" }
     ]
   }
   ```

   `journal_mode: "only"` replaces the publisher search entirely; `"augment"` runs both and merges. Note what the switch actually is: **a non-empty `journal_filters` array is what enables journals mode** — an empty `journal_mode` with filters present behaves like `"only"`, so leaving a stale journal list in the config silently kills keyword mode. Tell the user this before they edit the list, and leave `journal_filters` as `[]` when they only want keyword search. Journals mode pulls the whole issue range from OpenAlex by ISSN (page pagination — OpenAlex cursor pagination returns 401 in some networks), then filters locally on title + abstract with word boundaries. Why OpenAlex and not Crossref: Crossref returns **no author affiliations at all** for Springer Nature and no abstract for most new Elsevier papers, while OpenAlex carries per-author institutions and abstracts. A 30-day window is the practical default because in-journal keyword hits are sparse — scanning 924 papers across six journals in late 2026 yielded 24 hits.

   Journals mode adds fields every paper: `filename` (`YYYY_Surname_Title-Slug.pdf`), `authors_full` (per-author `institutions` + `is_corresponding`), `affiliations`, `first_author_affiliation`, `corresponding_authors`, `abstract_en`, `abstract_zh` (left empty for the LLM to fill), `innovations` (empty array), and `abstract_status` (`found` / `missing`). **`abstract_zh` and `innovations` are always written by the summarizing model, never by the script** — when `abstract_status` is `missing`, they must stay empty and the digest says so instead of guessing from the title.

   Every paper also carries `tier` / `tier_label` and `evidence_level`, plus payload-level `tier_summary` and `evidence_summary`:
   - **Tier** is a relevance tier, not a quality score and never a filter: `A` = keyword hit in the title with an abstract, `B` = keyword hit only in the abstract, `C` = no abstract or an arXiv preprint (title-level only). Write it in the archive as `- **分层**：A 直接关联` (use `tier_label` verbatim).
   - **Evidence** is how strongly the Chinese interpretation is grounded: `原文核对` / `待原文核对` / `摘要核对` / `题名筛选`. The script scans `<output_dir>/fulltext-inbox` for a PDF matching the filename, DOI or title words and sets `fulltext_pdf`. A matching file alone upgrades nothing — it yields `待原文核对`. Write `- **证据等级**：原文核对` **only** when the agent actually read that PDF and the interpretation rests on it. Otherwise keep the script's value. Never claim full-text verification from a file you did not open.
   - The mail renderer reads these two lines to draw per-paper badges and a top-of-mail band (`本期 N 条 … A 类 x / B 类 y / C 类 z … 原文核对 n 条`). Old archives without the lines render with no badges and no band.

   **Elsevier abstract backfill (optional but strongly recommended).** Without a key, roughly half of just-published Elsevier papers have no abstract anywhere free — Crossref returns nothing, Semantic Scholar 404s, Europe PMC is unreachable on some networks, and ScienceDirect serves 403. An Elsevier API key fixes this:

   ```json
   { "elsevier_api_key": "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" }
   ```

   Get one free at `dev.elsevier.com` (sign in, create an API key; no institutional subscription needed). The script then calls `api.elsevier.com/content/article/doi/{doi}` and reads `coredata['dc:description']` as the abstract — this works even for in-press articles that Crossref has only just registered. Note the `/abstract/` endpoint does **not** carry the abstract (that is the subscription-gated `META_ABS` view); it only exposes the `affiliation` list, which the script uses as a fallback for missing author affiliations. Only `10.1016/` DOIs are queried, and only when the abstract or the affiliation is missing. With the key, a 30-paper run went from 7/30 to 30/30 abstracts for about one extra minute. The key can also be supplied through the `ELSEVIER_API_KEY` environment variable; never commit it to a shared repo.

   `fetch` runs `validate_config()` before touching any API. Placeholder emails (`user@example.com`), non-numeric limits and unknown `journal_mode` values abort with an actionable Chinese message; a relative `output_dir`, `only`/`augment` with an empty journal list, or more than 10 journals print a `[配置提示]` warning. `mark-success` skips the check. A copied example config therefore refuses to run until the user fills in a real email — that is intentional, not a failure.
3. Run a dry fetch. Use an **absolute** config path so the command works regardless of the agent's working directory:

   ```bash
   python <skill_dir>/scripts/daily_literature_digest.py --config <abs_path>/daily-literature-digest.config.json fetch --include-seen
   ```

   The script prints the absolute path of the generated JSON as its last line. Takes 1–4 minutes depending on how many keywords and publishers are configured.
4. Inspect the JSON before writing anything. Check `papers` count, `dropped_query_only_count`, `errors`, and the `pdf_access` distribution. A run with 0 papers or a wall of `unknown` is worth reporting to the user rather than papering over.
5. Write the digest to `<output_dir>/YYYY-MM-DD.md`, following Summary Rules below.
6. Render the email body **from that same Markdown**, then send it and record the outcome:

   ```bash
   python <skill_dir>/scripts/markdown_to_email.py <abs MD> <abs YYYY-MM-DD-email.html> --subject-out <abs subject.txt>
   ```

   Send the resulting HTML as an HTML-format message (WorkBuddy → `agent-mail` with `body_format: HTML`). Parallel channels:
   - Claude Code / Codex → their Gmail or mail connector if connected.
   - No connector at all → SMTP via the user's own app password, only if the user volunteers it. **Never ask for a mail password unprompted, and never store one in the config.**
   - If none is available, skip sending, say so plainly, and pass `--email-status not-configured`. Do not quietly claim the digest was mailed.

   Do not hand-write the mail body. A hand-written body is how the mail ends up thinner than the archive — the first version of this skill mailed 第一作者单位 / 文件名 / PDF / 中文摘要 and silently dropped 作者, 通讯作者 and the English abstract, so the recipient could not check who wrote the paper or what it actually said. The renderer reads the Markdown, so the two outputs cannot drift; if a field is missing from the mail it is missing from the archive first, which is where the bug belongs.
6b. **Optional but recommended** — render an offline interactive web report from the same Markdown. This is a third view of the same data, not a separate source of truth:

   ```bash
   python <skill_dir>/scripts/digest_to_web.py <abs MD> <abs YYYY-MM-DD-网页.html> --data-file <abs JSON>
   ```

   The result is a single self-contained HTML file (no CDN, no network) with tier/evidence cards, full-text search, tier/journal/evidence/keyword filters, a clickable topic distribution bar chart, 20-per-page paging, expandable abstracts, a top evidence band, and `#paper-Pnnn` anchors. The `--data-file` argument adds local-PDF links and keyword hits that live only in the fetch JSON; without it the page still renders. The evidence band deliberately shows `原文核对 0 条` — zero is a finding, not a missing statistic.
7. Mark success **only after** the Markdown archive exists on disk:

   ```bash
   python <skill_dir>/scripts/daily_literature_digest.py --config <abs config> mark-success \
     --data-file <abs JSON> --digest-file <abs MD> --email-status <sent|failed|not-configured>
   ```

   This advances the dedupe window. Running it before the archive is written means the next run silently drops those papers forever.
8. Create the recurring automation in the host's own scheduler:
   - WorkBuddy → `automation_update`, `FREQ=DAILY;BYHOUR=9;BYMINUTE=0`.
   - Linux/macOS → crontab.
   - Windows → Task Scheduler (note that a sleeping machine skips the run; say this out loud).

## Summary Rules

- **Never upgrade `evidence_level` to `原文核对` unless the full text was actually read.** A PDF sitting in `fulltext-inbox` is only `待原文核对`; reading the publisher abstract is `摘要核对`; title and metadata only is `题名筛选`. The top-of-mail band is a count of what was really verified, so inflating it misleads the recipient about how much of the batch was checked against source text.
- **Include a paper only when a keyword actually appears in its title, abstract, or subject terms.** The script marks these `metadata_match_confidence: "direct"`. Papers with `"query-only"` are Crossref fuzzy-search leftovers — they carry the query term as a label but never matched it, and they are where MEMS papers show up under a "concrete beam" query. The script already drops them and reports the count in `dropped_query_only_count`; do not re-add them.
- Priority ranks output order; it must not be used to exclude anything that did match.
- Per paper include: Chinese title, original title, journal/source, date, publisher, authors, DOI, matched keywords, and 2–4 sentences of substance (goal → method → result → why it matters to this user).
- If `abstract` is empty, the item is **title-level only**. Say exactly that, and do not invent methods or findings.
- Preprints: mark arXiv items as preprints and note the missing DOI.
- Dates in the future are journal issue schedules, not errors. Label them "online first / issue scheduling" rather than deleting them.
- Disclose API errors (Crossref, arXiv, Unpaywall) in the digest and summarize what did succeed.
- Never pad. If three papers matched, the digest is three papers long.

## PDF and Open-Access Rules

The script enriches every paper with `pdf_access`, `oa_status`, `pdf_url`, and `publisher_pdf_url`. Render the state honestly — a link that leads to a paywall is worse than no link:

| `pdf_access` | Meaning | How to render |
|---|---|---|
| `open` | Publisher OA (gold/hybrid/bronze) or probe-verified | `[PDF（OA）](pdf_url)`; `bronze` → `[PDF（免费阅读）]` |
| `preprint` | arXiv/preprint server PDF | `[PDF](pdf_url)` |
| `preprint-only` | Only a green manuscript (e.g. SSRN) | `[SSRN 预印本](oa_landing_url)` |
| `subscription` | Closed per Unpaywall | `` `PDF 需机构订阅` `` — **do not** attach `pdf_url` |
| `unknown` | DOI too new for Unpaywall; probe failed | `[试 PDF](publisher_pdf_url)` if present, else `` `开放状态未知` `` |

Always emit a DOI landing link (`cite_link`) alongside, plus a one-line statistic of how many papers are downloadable. Elsevier has no unauthenticated PDF endpoint; for those, the DOI page is the only honest link.

## Digest Layout

Sections by keyword group, then split by priority (high / medium) inside each. Opening stat block: total hits, per-group counts, how many have abstracts, dropped `query-only` count, error count, PDF availability one-liner. Closing "本期观察" with 2–4 substantive threads across the batch — not a restatement of the titles.

In journals mode each paper is a `### N. Chinese title` block with a fixed field order — journal/date/DOI line, then `分层 / 证据等级 / 文件名 / 作者 / 第一作者单位 / 通讯作者 / 全部单位 / 关键词命中 / PDF`, then `> **英文摘要**` as a blockquote, then `**中文摘要**` with 【问题】【方法】【发现】, then `**主要创新点**` bullets, then `**适用边界**：...` as the last line. Both renderers depend on this order and these exact labels; renaming a label means editing `markdown_to_email.py` and `markdown_to_docx.py` in the same commit. `分层` and `证据等级` are optional for backward compatibility but must be present in new archives so the mail band can be counted.

`适用边界` is not a repeat of the innovation points: innovations say what the authors did, the boundary says **under which conditions their numbers may be transferred** — material grade, specimen geometry, loading history, strain-rate regime, measurement method. Write one concrete line grounded in the paper's own limitations or stated scope; if the paper states none, say so plainly (`论文未讨论外推条件`). Never invent a caveat. When the field is absent the mail renderer omits it entirely rather than printing an empty label, so older archives still render.

Write the template above. `markdown_to_email.py` additionally accepts the older shape that earlier prompts produced — `#### English title` followed by `**中文标题**`, `**英文摘要**` as a bold line instead of a blockquote, and `### A. 深度解读（N 篇）` / `### B. 题录速览` tier headings between papers — because archived digests and any prompt not yet updated still look like that. `markdown_to_docx.py` does **not** accept it, and a tier heading rendered by a naive parser becomes a fake paper titled "A. 深度解读"; so when both outputs are wanted, write the new template.

## Email Rendering

`scripts/markdown_to_email.py` turns the digest Markdown into the HTML mail body, so the mail and the archived document carry identical fields. Four constraints are not negotiable:

- **Inline styles only.** Mail clients (Gmail, QQ Mail, WeChat) strip `<style>` blocks; a stylesheet degrades to unstyled text.
- **Table layout.** Two-column meta tables are the only construct that holds up in Outlook and phone preview panes.
- **Watch the byte count.** A 30-paper issue with full English abstracts is ~95k characters of text before any markup, so a compact render lands around 250 KB. Gmail clips bodies over ~102 KB; QQ Mail and desktop clients do not. If the recipient is on Gmail, either trim the paper count or send the DOCX as an attachment instead.
- **Keep the output line-wrapped.** `make_readable()` breaks the document every ~900 characters, at whitespace and before tags. Sending means reading the whole HTML into the agent's context, and any single line over 2000 characters gets truncated — on a 255 KB body that silently cuts an English abstract in half. The wrapping changes nothing visually; the test suite checks that no tag is split.

Both renderers share one parsing rule that has bitten before: when a journal section starts directly with `### ` and has no intro paragraph, the naive `split` puts the first paper in the intro slot and renders it twice. Keep the `(?m)^(?=### )` split and the separate `head_part` extraction, and keep the guard test in `tests/test_offline.py`.

`parse_paper()` carries the two-format tolerance described under Digest Layout, plus one trap worth naming: a tier heading (`### A. 深度解读（2 篇）`) sits between papers at the same heading level, so it must be matched by `TIER_HEADING` and rendered as a small label in place — not as paper `N`, and not moved to the top of the section. `**PDF**` and `**相关度**` sometimes arrive after the innovation bullets instead of in the metadata block; they are collected into the last two meta rows wherever they appear, so the order in the archive does not change what the mail shows. `适用边界` is accepted both as a bold line and as a `- **适用边界**：...` list item, and a wrapped second line is joined to the same block; either way it is rendered once as a standalone caveat paragraph, never as a metadata row.

A tier heading may also be followed directly by a bullet list (`### B. 题录速览` then `- ...` lines) — older prompts write it that way. Those bullets live in the tier chunk, not the intro or a paper chunk, so the renderer must emit them under the tier label; otherwise the whole B section silently disappears. The guard test checks that both bullets survive and that neither becomes a paper.

## Automation Prompt Requirements

The scheduled prompt must be self-contained, because future runs do not see the setup conversation:

- Absolute paths for config, output dir and script. Scheduled tasks often run in a different working directory than the workspace — this is the single most common cause of a silent failure.
- The exact fetch command, and the `mark-success` command including both file paths.
- Recipient, language, schedule, timezone.
- The rule that summaries use abstracts/open metadata only.
- The email path to use, and the instruction to record `not-configured` rather than retry forever when it is unavailable.
- A warning that a local scheduler does not fire if the machine is asleep. Say the consoling half too: the run is not lost. `last_success_utc` in `state.json` is the window start, so the next boot sweeps the whole gap (verified: a 30-day gap produced a 30-day window, 67 papers scanned, 75 seconds). Never hand-edit `state.json` to "catch up" — moving it later skips papers permanently.
- The fact that `schedule_time` in the config is bookkeeping only; the trigger lives in the host's scheduler (rrule, crontab, Task Scheduler) and both must be changed together.
- If the digest is regenerated or re-sorted by keyword group, **map papers back by title, never by array index** — group order differs from JSON order and index mapping silently attaches the wrong DOI and PDF to a paper.

## Batch Utilities (PDF / XLSX / Keyword Search)

Three side scripts answer the questions a digest alone cannot: *which papers do I actually have on disk*, *give me a file I can forward*, and *what does the literature say about this term across the journals I follow*. `pdf_oa_download.py`, `export_xlsx.py`, `keyword_search.py` and `annotate_pdf.py` all take `--config <abs path>/daily-literature-digest.config.json` and read `output_dir` from it, so they work from any working directory. A relative `output_dir` (e.g. `"digests"` in a repo-root config) is resolved against the **config file's own directory**, never against cwd.

**Download open-access PDFs** — `scripts/pdf_oa_download.py`
```bash
python scripts/pdf_oa_download.py --config /abs/cfg.json            # newest fetch JSON
python scripts/pdf_oa_download.py --config /abs/cfg.json --site /abs/site/data.json   # whole library
python scripts/pdf_oa_download.py --config /abs/cfg.json --data /abs/digests/data/2026-12-13T043419Z.json --limit 20
```
Asks Unpaywall per DOI, downloads only legal OA PDFs to `<output_dir>/fulltext-inbox/<added_at>/<doi>.pdf`, writes `pdf_index.json`. Already-resolved entries are skipped, so daily incremental runs take 1–3 minutes.

Statuses and what they mean: `downloaded` (file verified to start with `%PDF`), `no_pdf_link` (OA but publisher exposes a landing page only), `blocked_by_publisher` (401/403/429 — **Elsevier, Wiley and Springer hybrid OA require a browser session or institutional IP; curl cannot pass, this is a hard boundary, never retry with mirrors or pirate sources**), `not_oa`, `not_found` (DOI too new for Unpaywall — usually the whole batch of a fresh run), `not_pdf`, `download_failed`.

**Export a forwardable checklist** — `scripts/export_xlsx.py`
```bash
python scripts/export_xlsx.py --config /abs/cfg.json --date 2026-12-13
python scripts/export_xlsx.py --config /abs/cfg.json --date all
python scripts/export_xlsx.py --config /abs/cfg.json --data /abs/digests/data/xxx.json --zh /abs/zh_2026-12-13.json
```
14 columns: 序号 / 入库日 / 分层 / 证据等级 / 标题 / 期刊 / 发表日期 / DOI / 关键词 / 中文摘要 / 创新点 / PDF / 本地 PDF / 原文链接. Header frozen, autofilter on. Needs `openpyxl`; PDF columns come from `pdf_index.json`. When exporting from a fetch JSON (no Chinese summaries yet) pass `--zh` with the same `{"<doi>": {"zh","inno","keywords"}}` file the merge step uses.

**Ad-hoc keyword search across the journal list** — `scripts/keyword_search.py`
```bash
python scripts/keyword_search.py "ballistic" --config /abs/cfg.json --scope P0 --days 60
python scripts/keyword_search.py "metamaterial band gap" --config /abs/cfg.json --days 90 --mode all
python scripts/keyword_search.py "3D printed concrete" --config /abs/cfg.json --scope issn:0958-9465,0008-8846
```
Crossref `query.bibliographic` + `filter=issn:…,type:journal-article,from-created-date:…`. `--scope` takes `all` / `P0` / `P1` / `P2` / `issn:a,b`; `--mode all` requires every term, `any` requires one. Terms must be English — Crossref does not index Chinese. Outputs `检索-<kw>-<stamp>.xlsx` and `.json` under `<output_dir>/清单/`. Add `--site` to mark rows already in the library; `--push` (needs `--site`) appends new hits as title-level records (evidence `题名筛选`, no Chinese summary invented).

**Mark downloaded PDFs on a website** — `scripts/annotate_pdf.py`
```bash
python scripts/annotate_pdf.py --site /abs/site/data.json --config /abs/cfg.json
```
Writes four fields and then rebuilds `index.json` / `chunks/` / `data.js` (a site that loads a light index will not see a `data.json`-only edit):

- `pdf_local`, `pdf_local_bytes` — path relative to the digests dir, for the 「本地已存」badge. A public static page cannot open a local file, so the path is informational — never build a `file://` link and never imply the site serves the PDF.
- `pdf_state` — the one field a front end should filter on: `local` (have the file) / `free` (publisher OA, `no_pdf_link` means a landing page rather than a PDF endpoint) / `paywalled` (`not_oa`, `blocked_by_publisher`) / `unknown` (`not_found`, `download_failed`, `not_pdf`).
- `pdf_state_raw` — the original index status, kept for troubleshooting.

Run it after every `pdf_oa_download.py` pass; otherwise new records stay without a state and every badge shows nothing.

## Unattended & Cloud Runs (no local machine involved)

The daily pipeline can run end-to-end on a CI runner, so the digest still arrives on days the user's laptop is off. `scripts/run_daily.py` is the single entry point; every stage is a plain script you can also run alone.

```bash
python scripts/run_daily.py --config /abs/config.github.json \
  --output-dir /abs/digests --site /abs/literature-online/data.json --skip-empty-email
```

Stage order: fetch → `summarize_llm.py` (LLM) → `markdown_to_pdf.py` → `markdown_to_email.py` → `merge_to_site.py` → `export_xlsx.py` → `send_email.py` → `mark-success`. Useful flags: `--include-seen` (first run / re-run a window), `--no-email`, `--attach-xlsx`, `--mock-llm` (offline smoke test, no API), `--fetch-json <path>` (skip fetching, replay an existing JSON — the fastest way to test a change).

- `scripts/summarize_llm.py` — OpenAI-compatible `/chat/completions` (default DeepSeek; env `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL`), batches of 5, retries, and drops `response_format` if the provider rejects it. **Hard boundary: papers without an abstract are never sent to the model** — they are written as 题名筛选 / 摘要暂缺 and `evidence_level` is never upgraded here.
- `scripts/markdown_to_pdf.py` — `YYYY.MM.DD.pdf` via headless Edge/Chrome (`--print-to-pdf`, `--no-sandbox`), so there is no Python PDF dependency. Two parts: 一、文献列表清单 (compact table) then 二、每篇文章摘要与创新性总结 (per-paper cards). Needs a CJK font on Linux (`fonts-noto-cjk`).
- `scripts/send_email.py` — stdlib SMTP, 465 SSL or 587 STARTTLS, credentials **only** from env (`SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASS` / `SMTP_FROM_NAME`), `--dry-run preview.eml` writes the MIME message without sending. Exit code 3 = not configured.
- `scripts/build_library.py` — one-shot topic library: keyword search (or `--input` JSON) → legal OA download → `fulltext-inbox/to-download-YYYY-MM-DD.md` for the rest → SQLite (`lit_db.py`) → static site refresh. `--skip-download` when the user only wants the index and the to-download list.

`deploy/github-actions/` holds a ready-to-copy `.github/workflows/` set (`daily-digest.yml` at 00:30 UTC = 08:30 Beijing, `pages.yml` publishing `literature-online/`), a 90-journal `config.github.json` template, and the deployment guide. When the user asks for "don't depend on my machine":

1. Copy `deploy/github-actions/*.yml` to the repo's `.github/workflows/`, `config.github.json` to the repo root, and add `.gitignore` entries (`deploy/github-actions/gitignore.txt`) so the real config with API keys never lands in git.
2. Secrets, never committed: `RECIPIENT_EMAIL`, `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `SMTP_FROM_NAME`, `ELSEVIER_API_KEY`, `CROSSREF_MAILTO`.
3. **Tell the user to switch off the local scheduler at the same time.** Two live schedules means two emails and two digests per day.
4. GitHub-hosted runners allow SMTP on 465/587 but block port 25. Private-repo Pages needs a paid plan; a private repo can still use Actions.
5. Repo growth is real: a PDF (~1 MB) plus a full `data.json` rewrite (~2 MB) per day. Suggest keeping PDFs in Artifacts only, or squash the history now and then.

## Full-Text Follow-Up

When the user says they have logged in to ScienceDirect, a library portal, or another publisher site:

- Never ask for passwords.
- Use only the current browser session, or PDFs the user placed in `<output_dir>/fulltext-inbox`.
- Process only the explicit batch the user named.
- Summarize each with topic, method, data/case, results, limitations, and relevance.
- Save to `<output_dir>/fulltext-summaries/YYYY-MM-DD-fulltext.md`.
- Never automate anything that needs a logged-in session, a browser cookie, or a paywall bypass. Unattended runs may fetch legal OA PDFs only (`pdf_oa_download.py`, or `build_library.py`), and must keep `blocked_by_publisher` as a hard stop.

## Self-Check

```bash
python tests/test_offline.py
```

218 offline assertions covering keyword word-boundary matching (including plurals and multi-word phrases), filename generation for all author shapes, journal config parsing, JATS cleanup, DOI-prefix → publisher mapping, OpenAlex work normalization, Elsevier 401-vs-404 handling, config validation (placeholder emails, non-numeric limits, relative output_dir, journal-mode conflicts), A/B/C tier classification, evidence-level suggestion and fulltext-inbox PDF matching, the email renderer (field parity, both Markdown formats, tier headings, tier/evidence badges and the top band, 本期观察 placement, no leftover Markdown, no double-rendered first paper, no tag split by line wrapping), and the DOCX renderer's field flow via an injected fake `docx` module (all fields reach the document object, no hardcoded personal name in header/footer or author property). No network required, and no `python-docx` install needed — run it after any edit to any script. A real conversion has been verified on a machine with `python-docx` installed (all fields present, no personal name in footer or author property); visual typography should still be checked in Word/WPS.

## References

- `references/default-config.md` — full publisher objects and all tunable defaults.
- `config.example.json` — ready-to-edit working config.
- `README.md` — install and hand-off instructions for a new user (Chinese).
- `scripts/markdown_to_email.py` — Markdown → inline-styled HTML mail body; standard library only.
- `scripts/digest_to_web.py` — Markdown (+ optional fetch JSON) → single-file interactive HTML report; standard library only, no CDN and no network at view time.
- `scripts/markdown_to_docx.py` — Markdown → DOCX; needs `python-docx`, the main script does not.
- `scripts/pdf_oa_download.py` — Unpaywall → OA PDF download + `fulltext-inbox/pdf_index.json`; standard library + `curl`.
- `scripts/export_xlsx.py` — 14-column Excel checklist from site data or a fetch JSON (+ optional `--zh`); needs `openpyxl`.
- `scripts/keyword_search.py` — ad-hoc keyword → cross-journal search, XLSX + JSON, optional `--push`.
- `scripts/annotate_pdf.py` — stamp `pdf_local` / `pdf_local_bytes` onto site records from the index.
- `scripts/lit_paths.py` — shared path resolution for the utilities (never assume cwd; relative `output_dir` is anchored to the config file's directory).
- `scripts/run_daily.py` — one-command end-to-end pipeline for cron / Task Scheduler / GitHub Actions.
- `scripts/summarize_llm.py` — OpenAI-compatible Chinese summaries + innovation points, abstract-grounded only.
- `scripts/markdown_to_pdf.py` — two-part `YYYY.MM.DD.pdf` via headless Edge/Chrome; no Python PDF dependency.
- `scripts/send_email.py` — stdlib SMTP HTML + PDF attachment, `--dry-run` writes a `.eml`.
- `scripts/build_library.py` — keyword → legal OA download → to-download list → SQLite → site refresh.
- `deploy/github-actions/` — `.github/workflows` templates (08:30 Beijing), 90-journal `config.github.json`, deployment guide, `.gitignore` fragment.

## Provenance

Forked from `xuezheng627/daily-literature-digest-skill` (MIT). Substantive changes in this version:

1. `query-only` hits are dropped instead of silently kept (the original filter was always true due to a fallthrough that set `score=1`).
2. arXiv is queried with each English term, not the group's Chinese label (the original returned zero arXiv results for non-English labels, silently).
3. Open-access and PDF availability are resolved via Unpaywall plus a publisher PDF probe, instead of trusting an OpenAlex `pdf_url` that is often a paywall endpoint.
4. Email is no longer hard-wired to a Gmail connector.
5. arXiv uses its own look-back (`ARXIV_INDEX_LAG_DAYS`, default 3) on top of the rolling window. arXiv's API indexes submissions roughly a day late, so with a strict `last_success -> now` window those entries would land outside the next window and be lost permanently.
6. arXiv entries must hit a keyword **in the title** (`title_hits_keyword`). Word-level arXiv queries are much noisier than Crossref — `concrete` also matches "concrete implementation" in maths/CS papers — and the three-day look-back otherwise floods the digest with unrelated preprints.
7. `http_text` falls back to the system `curl` binary. In some managed-proxy environments Python's OpenSSL stack fails the TLS handshake with `export.arxiv.org` (`_ssl.c:1015` or 502) while system curl (Schannel) works; without the fallback arXiv silently returns zero items.
8. Journal-directed mode (`journal_mode`): sweeps a fixed ISSN list through OpenAlex instead of keyword-searching Crossref, because Crossref leaves the `affiliation` field empty for Springer Nature journals while OpenAlex carries both affiliations and abstracts. OpenAlex cursor pagination returns 401 on this endpoint, so paging uses the `page` parameter.
9. Elsevier abstracts are backfilled from `/content/article/doi/{doi}` → `coredata['dc:description']`. Neither `/content/abstract/doi/` (`view=META_ABS` → 401, `field=abstract` → 400) nor Europe PMC, Semantic Scholar or ScienceDirect scraping yields the abstract; with the key, abstract coverage on a 30-paper run went 7/30 → 30/30.
10. The mail body is rendered from the digest Markdown by `scripts/markdown_to_email.py` rather than written by the model. The first version asked the prompt to keep the mail short and the model dutifully dropped the author list and the English abstract, so the recipient could not check authorship or content; both outputs now read the same file.

# 每日文献 · 云端版

把「抓取 → 中文摘要 → PDF → 邮件 → 更新站点」搬到 GitHub 的免费 runner 上。
**你的电脑关着、AI 不在，它照样每天北京时间 08:30 跑一次。**

---

## 一、三步跑起来

### 1. 建一个公开仓库

GitHub → New repository → 名字随意（如 `lit-daily`）→ **Public** → 不勾 README。

> 为什么必须 Public：私有仓库开 Pages 需要付费账号。这个站的数据本来就是公开的。

### 2. 把这个目录的全部内容传上去

网页上传即可：仓库首页 → `Add file` → `Upload files` → 把本目录里的
`.github`、`daily-literature-digest`、`literature-online`、`tools`、`config.github.json`、
`.gitignore` 一起拖进去（`.github` 是隐藏目录，用命令行更稳）：

```bash
cd 本目录
git init -b main
git add -A
git commit -m "init: 每日文献云端版"
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git push -u origin main
```

### 3. 打开 Pages 并填 Secrets

**Settings → Pages → Source 选 `GitHub Actions`**（不要选 branch）。

**Settings → Secrets and variables → Actions → New repository secret**，按下面填：

| Secret | 必填 | 说明 |
|---|---|---|
| `RECIPIENT_EMAIL` | ✅ | 收件邮箱 |
| `CROSSREF_MAILTO` | ✅ | Crossref 礼貌池，填同一个邮箱 |
| `LLM_API_KEY` | ✅ | 写中文摘要用。默认 DeepSeek（`platform.deepseek.com`，充 10 元能用很久） |
| `LLM_BASE_URL` | 可选 | 默认 `https://api.deepseek.com/v1`；换 OpenAI/通义就改这里 |
| `LLM_MODEL` | 可选 | 默认 `deepseek-chat` |
| `SMTP_HOST` | 发信必填 | QQ 邮箱 `smtp.qq.com` |
| `SMTP_PORT` | 发信必填 | `465` |
| `SMTP_USER` | 发信必填 | 你的邮箱地址 |
| `SMTP_PASS` | 发信必填 | QQ 邮箱的 **16 位授权码**，不是登录密码 |
| `SMTP_FROM_NAME` | 可选 | 发件人显示名 |
| `ELSEVIER_API_KEY` | 建议 | 免费申请，Elsevier 摘要覆盖率 7/30 → 30/30 |

> 没有 `LLM_API_KEY` 时流程会**直接失败**——这是故意的：宁可报错，也不让模型凭空编摘要。

### 4. 先手动跑一次

Actions → `每日文献（云端抓取）` → `Run workflow`：

- `include_seen` 勾 **true**（首跑忽略历史去重）
- `no_email` 勾 **true**（先不发信，确认没问题再取消）

跑完看日志末尾「全流程完成」，再到 `literature-online/` 看 data.json 是否变了。

---

## 二、站点会变成两个，你要选一个

| | 地址 | 谁在更新 |
|---|---|---|
| WorkBuddy 托管站（原有） | `literature-online.app.workbuddy.host/?sharecode=VSY5O7I52R` | 只有你在电脑上发布时才更新 |
| **GitHub Pages（新）** | `https://<用户名>.github.io/<仓库名>/` | 云端每天自动更新 |

GitHub Actions 写不进 WorkBuddy 的托管空间，所以云端更新只能落到 Pages 上。
**把分享链接换成 Pages 那个**，旧链接可以留着当备份，但数据会停在你最后一次手动发布那天。

点赞、浏览记录、邮件订阅仍然写同一个云数据库（跨域已验证可用），换域名不受影响。

---

## 三、三个必须知道的坑

1. **别两边同时跑**。云端 08:30 和你本机 09:00 都开着 = 一天两封邮件、两套数据。
   开云端后，把本机的定时任务停掉。
2. **GitHub 免费定时会漂**。高峰期 08:30 的任务可能 08:35–08:45 才启动，不是准点。
   介意就自己改 `daily-digest.yml` 里的 cron（UTC 时间，减 8 小时）。
3. **仓库会长胖**。PDF 不进 git（走 Artifacts 留 90 天），但 `data.json` + `data.js`
   每次全量重写约 4MB，一年约 1.5GB。介意就隔段时间 squash 一下历史。

---

## 四、目录说明

```
.github/workflows/
  daily-digest.yml   每天 08:30：抓取 → 摘要 → PDF → 邮件 → 合并站点 → 提交
  pages.yml          literature-online/ 有变化就发布到 Pages
  shards.yml         每周日 10:00：刷新站外热词分片
config.github.json   90 本刊、3 组关键词、每日上限 60 篇（邮箱/Key 留空，走 Secrets）
daily-literature-digest/scripts/   与本地技能完全同一套脚本
literature-online/   站点（data.json 全量 / index.json 轻索引 / chunks / search 分片）
tools/hot_terms.py   热词分片生成（14 个词 × P0 刊 × 近 120 天）
digests/             归档（md 进 git，PDF/Excel 进 Artifacts）
```

---

## 五、本机也能跑同一套

```bash
python daily-literature-digest/scripts/run_daily.py \
  --config config.github.json --output-dir digests \
  --site literature-online/data.json --mock-llm --no-email \
  --fetch-json digests/data/2026-12-13T043419Z.json
```

`--mock-llm` 生成的摘要带 mock 标记，只能用来验证流程，**不要提交**。

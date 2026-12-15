/* global WorkBuddyCloud */
// 台账管理页：订阅 / 期刊库 / 数据源。
// 三种数据各自的事实来源：
//   · 订阅 → 云库 email_subscriptions + profile_keywords
//   · 期刊 → 云库 custom_journals（开关的唯一真相），journals.json 只是只读快照
//   · 数据源 → sources.json（由流水线按真实环境变量生成，不是写死的说明）

const siteConfig = (typeof window !== "undefined" && window.SITE_CONFIG) || {};
const cloudCfg = siteConfig.cloud || {};
const cloud = (
  cloudCfg.enabled &&
  cloudCfg.endpoint &&
  cloudCfg.publishableKey &&
  typeof WorkBuddyCloud !== "undefined" &&
  WorkBuddyCloud.createWorkBuddyCloud
)
  ? WorkBuddyCloud.createWorkBuddyCloud({
      endpoint: cloudCfg.endpoint,
      oauthRelayBaseUrl: cloudCfg.oauthRelayBaseUrl || "",
      publishableKey: cloudCfg.publishableKey
    })
  : null;

const CLOUD_TIMEOUT = 10000;
const LLM_PRESETS = {
  deepseek: { base: "https://api.deepseek.com/v1", model: "deepseek-chat" },
  openai: { base: "https://api.openai.com/v1", model: "gpt-4o-mini" },
  moonshot: { base: "https://api.moonshot.cn/v1", model: "moonshot-v1-8k" },
  custom: { base: "", model: "" }
};

const state = {
  profileKey: "",
  canWrite: false,
  tab: "subs",
  subs: [],
  kwRows: [],
  journals: [],
  sources: null,
  busy: false
};

// 关键词样例：不是随便举的例子，每一条都是「同义词另加一条 + 用 + 收窄」的示范。
// 新人最常见的两个坑就在这里——只写一个大词（命中几百篇没法看），
// 或者把同义词塞进一条里（引擎按 + 切概念，塞进去反而搜不到）。
const KW_SAMPLES = [
  { kw: "3D printed concrete + anisotropy", tip: "3D 打印混凝土：打印方向导致的各向异性" },
  { kw: "UHPC + spalling", tip: "超高性能混凝土：高温爆裂（同义词 UHPC 与 ultra-high performance concrete 各加一条更全）" },
  { kw: "geopolymer + elevated temperature", tip: "地聚物：高温后的力学性能" },
  { kw: "钢-混凝土组合 + 剪力墙", tip: "中文关键词会自动翻成英文；这类中文固定搭配翻得比英文直译准" },
  { kw: "CFRP + fatigue", tip: "碳纤维增强复合材料：疲劳损伤" },
  { kw: "machine learning + damage detection", tip: "机器学习做结构损伤识别" },
  { kw: "metamaterial + band gap", tip: "超材料：带隙与波动控制" },
  { kw: "shear wall + cyclic loading", tip: "剪力墙：低周往复加载" },
  { kw: "blast loading + RC slab", tip: "爆炸荷载下的钢筋混凝土板" },
  { kw: "strain rate + dynamic increase factor", tip: "应变率效应与 DIF" }
];

/** 关键词质量提示：只在真的有风险时说话，不制造焦虑。 */
function kwAdviceHtml(kws) {
  const n = kws.length;
  if (!n) {
    return '<b style="color:#b91c1c">还没有关键词——这个订阅不会收到任何论文。</b>至少填 1 个，建议 2–4 个概念。';
  }
  const hasAnd = kws.some(k => /[+＋]/.test(k.keyword || ""));
  const shortSingle = n === 1 && !hasAnd && (kws[0].keyword || "").trim().length <= 22;
  if (shortSingle) {
    return '<b style="color:#b45309">只有 1 个宽词</b>，7 天窗口里常会命中上百篇，噪声大。' +
      '建议用 + 加一个限定概念，例如把「concrete」写成「concrete + impact」。';
  }
  if (n > 6) {
    return '关键词较多（' + n + ' 个），命中过少时先精简到 3–5 个核心概念。';
  }
  return '当前 ' + n + ' 个关键词，结果按 DOI 去重后合并；同义词另加一条比塞进同一条更全。';
}

/* ------------------------------------------------------------ 基础工具 */
function $(id) {
  return document.getElementById(id);
}

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, ch => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
  ));
}

function getProfileKey() {
  let key = localStorage.getItem("literature_profile_key");
  if (!key) {
    const random = (crypto && crypto.randomUUID)
      ? crypto.randomUUID().slice(0, 12)
      : Math.random().toString(36).slice(2) + Date.now().toString(36).slice(-6);
    key = "p_" + random;
    localStorage.setItem("literature_profile_key", key);
  }
  return key;
}

function randomToken() {
  if (crypto && crypto.getRandomValues) {
    const buf = new Uint8Array(16);
    crypto.getRandomValues(buf);
    return Array.from(buf, b => b.toString(16).padStart(2, "0")).join("");
  }
  return Math.random().toString(36).slice(2) + Date.now().toString(36);
}

function validEmail(v) {
  return /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(v || "");
}

function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const pad = n => String(n).padStart(2, "0");
  return d.getFullYear() + "/" + pad(d.getMonth() + 1) + "/" + pad(d.getDate()) +
    " " + pad(d.getHours()) + ":" + pad(d.getMinutes());
}

function showToast(message, isError) {
  const el = $("toast");
  el.textContent = message;
  el.classList.remove("hidden");
  el.classList.toggle("error", Boolean(isError));
  clearTimeout(showToast.timer);
  showToast.timer = setTimeout(() => el.classList.add("hidden"), isError ? 6000 : 3200);
}

function setStatus(message, isError) {
  const bar = $("statusBar");
  if (!message) {
    bar.classList.add("hidden");
    return;
  }
  bar.textContent = message;
  bar.classList.remove("hidden");
  bar.classList.toggle("error", Boolean(isError));
}

function withTimeout(promise, ms, label) {
  let timer = null;
  const guard = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error((label || "云端请求") + "超时")), ms);
  });
  return Promise.race([Promise.resolve(promise), guard]).finally(() => clearTimeout(timer));
}

async function unwrap(promiseLike) {
  const res = await withTimeout(promiseLike, CLOUD_TIMEOUT, "云端查询");
  if (res && res.error) throw new Error(res.error.message || "云端请求失败");
  return res && res.data !== undefined ? res.data : res;
}

async function write(promiseLike) {
  const res = await withTimeout(promiseLike, CLOUD_TIMEOUT, "云端写入");
  if (res && res.error) throw new Error(res.error.message || "云端写入失败");
  return res;
}

// 数据文件（journals.json / sources.json）优先从 Pages 取，托管站本地目录兜底
function dataBase() {
  try {
    const map = siteConfig.dataBaseByOrigin || {};
    return map[location.origin] || "";
  } catch (_) {
    return "";
  }
}

function shareCode() {
  try {
    return new URLSearchParams(location.search).get("sharecode") || "";
  } catch (_) {
    return "";
  }
}

async function fetchData(name) {
  const base = dataBase();
  const url = (base ? base + "/" : "") + name + "?v=" + Date.now();
  const res = await fetch(url, { cache: "no-store" });
  if (!res.ok) throw new Error(name + " HTTP " + res.status);
  return res.json();
}

/* ------------------------------------------------------------ 加密上传 API Key */
async function encryptLlmKey(plain) {
  const pub = (siteConfig.subscriber && siteConfig.subscriber.publicKey) || "";
  if (!pub) throw new Error("站点未配置订阅公钥，无法保存 key");
  if (!window.crypto || !crypto.subtle) throw new Error("当前浏览器不支持加密上传（需要 https）");
  const der = Uint8Array.from(atob(pub), ch => ch.charCodeAt(0));
  const key = await crypto.subtle.importKey("spki", der, { name: "RSA-OAEP", hash: "SHA-256" }, false, ["encrypt"]);
  const ct = await crypto.subtle.encrypt({ name: "RSA-OAEP" }, key, new TextEncoder().encode(plain));
  return btoa(String.fromCharCode.apply(null, new Uint8Array(ct)));
}

/* ------------------------------------------------------------ 加载 */
async function loadAll() {
  state.profileKey = getProfileKey();
  state.subs = [];
  state.kwRows = [];
  state.journals = [];

  // 只读模式（Pages 镜像 / file://）下不去碰云库：带 Origin 的请求会被 403，
  // 白白刷一堆失败，还不如直接读同源快照，把能看的内容先显示出来。
  if (state.canWrite && cloud) {
    setStatus("正在读取云端数据…");
    try {
      const [subs, kwRows] = await Promise.all([
        unwrap(cloud.database.from("email_subscriptions").select("*")),
        unwrap(cloud.database.from("profile_keywords").select("id,profile_key,keyword"))
      ]);
      state.subs = (subs || []).filter(
        s => s.id === state.profileKey || s.owner_profile === state.profileKey
      );
      // 固定卡片顺序：云库不带 ORDER BY，每次 PATCH 后行顺序会变，
      // 「保存/切换」完重新拉取时两张订阅卡可能互换位置，下一次点「现在发一封」就会点到另一条。
      state.subs.sort((a, b) =>
        String(a.created_at || "").localeCompare(String(b.created_at || "")) ||
        String(a.id).localeCompare(String(b.id))
      );
      state.kwRows = kwRows || [];
    } catch (err) {
      setStatus("云端读取失败：" + (err && err.message ? err.message : err), true);
    }

    // 期刊：先拿云库（开关真相），快照只用来补内置列表
    try {
      const rows = await unwrap(cloud.database.from("custom_journals").select("*"));
      state.journals = (rows || []).slice();
    } catch (_) {
      state.journals = [];
    }
  }
  try {
    const snap = await fetchData("journals.json");
    const byId = new Map(state.journals.map(j => [j.id, j]));
    (snap.journals || []).forEach(j => {
      if (!byId.has(j.id)) state.journals.push(j);
    });
  } catch (_) {
    // 快照拿不到时用云库结果，够用
  }
  if (!state.journals.length) {
    setStatus("期刊清单为空：云库与 journals.json 都没读到，稍后重试。", true);
  }

  try {
    state.sources = await fetchData("sources.json");
  } catch (_) {
    state.sources = null;
  }

  setStatus("");
  $("cloudInfo").textContent = state.canWrite
    ? "已连接云端 · 可编辑"
    : "只读模式 · 数据来自静态快照";
  renderAll();
}

/* ------------------------------------------------------------ 我的订阅 */
function keywordsOf(sid) {
  return state.kwRows
    .filter(r => r.profile_key === sid && (r.keyword || "").trim())
    .map(r => ({ id: r.id, keyword: r.keyword }));
}

function primarySources() {
  const main = state.subs.find(s => s.id === state.profileKey) || state.subs[0];
  const list = main && Array.isArray(main.sources) ? main.sources : ["crossref", "openalex"];
  return list.length ? list : ["crossref", "openalex"];
}

function renderSubs() {
  const box = $("subList");
  const dis = state.canWrite ? "" : " disabled";
  $("tabSubsCount").textContent = String(state.subs.length);
  if (!state.subs.length) {
    box.innerHTML = '<div class="empty-tip">' + (state.canWrite
      ? '还没有订阅。点下面「再订阅一个邮箱」开始。'
      : '只读模式下不显示订阅明细；到托管站才能查看和管理。') + '</div>';
    return;
  }
  const src = primarySources();
  box.innerHTML = state.subs.map(s => {
    const kws = keywordsOf(s.id);
    const chips = kws.length
      ? kws.map(k => '<span class="kw-chip">' + esc(k.keyword) +
          '<button type="button" class="kw-x" data-act="kw-del" data-sid="' + esc(s.id) +
          '" data-kid="' + esc(k.id) + '" title="移除">×</button></span>').join("")
      : '<span class="kw-empty">暂无关键词，收不到任何论文</span>';
    const badges = [
      s.confirmed ? '<span class="badge local">已确认</span>' : '<span class="badge C">待确认</span>',
      s.enabled ? '<span class="badge A">启用中</span>' : '<span class="badge paywalled">已停用</span>',
      s.auto_send === true ? '<span class="badge local">自动推送</span>' : '<span class="badge paywalled">仅手动</span>',
      s.llm_key_enc ? '<span class="badge B">已配 AI 额度</span>' : '<span class="badge C">缺 AI 额度</span>',
      s.restrict_journals ? '<span class="badge evidence">限定期刊</span>' : "",
      s.id === state.profileKey ? '<span class="badge evidence">主订阅</span>' : "",
      (s.ping_at && Date.now() - new Date(s.ping_at).getTime() < 12 * 3600 * 1000)
        ? '<span class="badge C">已请求立即发送</span>' : ""
    ].join("");
    const freq = s.frequency === "weekly" ? "weekly" : "daily";
    const auto = s.auto_send === true;
    const schedLine = auto
      ? (freq === "weekly" ? "每周一 " : "每天 ") + esc(sendTimeOf(s)) + " 自动发送"
      : "不自动发送，只在点「现在发一封」时发";
    return '' +
      '<div class="sub-card" data-sid="' + esc(s.id) + '">' +
        '<div class="sub-card-head">' +
          '<div class="badges">' + badges + '</div>' +
          '<div class="sub-card-title">' + esc(s.email || "（未填邮箱）") + '</div>' +
          '<div class="sub-card-meta">' + schedLine + " · 上次：" +
            (s.last_sent_at ? fmtTime(s.last_sent_at) : "从未") +
            (s.last_status ? " · " + esc(s.last_status) : "") +
          '</div>' +
        '</div>' +
        '<div class="sub-card-grid">' +
          '<label class="field wide"><span>收件邮箱</span>' +
            '<input type="email" maxlength="120" data-field="email" value="' + esc(s.email || "") + '"></label>' +
          '<label class="field"><span>频率</span><select class="select" data-field="frequency">' +
            '<option value="daily"' + (freq === "daily" ? " selected" : "") + '>每天</option>' +
            '<option value="weekly"' + (freq === "weekly" ? " selected" : "") + '>每周一</option></select></label>' +
          '<label class="field"><span>每期条数</span><select class="select" data-field="max_items">' +
            [5, 8, 12, 20].map(n => '<option value="' + n + '"' + ((s.max_items || 8) === n ? " selected" : "") + '>' + n + ' 条</option>').join("") +
          '</select></label>' +
          '<label class="field wide"><span>发送时间（北京时间）</span>' +
            '<label class="switch-field"><input type="checkbox" data-field="auto_send"' +
              (auto ? " checked" : "") + dis + '><span>按这个时间自动推送（不勾 = 只在你点「现在发一封」时发）</span></label>' +
            '<input type="time" step="300" data-field="send_time" value="' + esc(sendTimeOf(s)) + '" style="max-width:160px"' + dis + '>' +
            '<span class="kw-empty">流水线每 15 分钟检查一次，到点的那一轮发出；GitHub 排队时可能晚几分钟到半小时，晚到当天也会补发。' +
            '选 08:45 之前的话，当天 PDF 附件通常还没生成，只有 DOI 链接。</span>' +
          '</label>' +
          '<div class="field wide sub-kw"><span>关键词</span>' +
            '<div class="kw-row">' + chips + '</div>' +
            '<div class="kw-add">' +
              '<input type="text" maxlength="80" placeholder="如 超高温陶瓷，或 机器学习 + 断裂（+ 表示同时命中）" data-field="newkw">' +
              '<button type="button" class="btn small" data-act="kw-add" data-sid="' + esc(s.id) + '">添加</button>' +
            '</div>' +
            '<span class="kw-empty">' + kwAdviceHtml(kws) + '</span>' +
            '<span class="kw-empty">语法：用 + 连接两个概念 = 标题或摘要里必须同时出现（machine learning + fracture、' +
              '机器学习 + 断裂）。多条关键词之间是并集去重，所以同义词请另加一条，别硬塞进同一条。</span>' +
            '<details class="kw-samples"><summary>关键词样例（工程 / 材料，点一下填进输入框再改）</summary>' +
              '<div class="kw-sample-list">' +
                KW_SAMPLES.map(x =>
                  '<button type="button" class="btn small" data-act="kw-fill" data-sid="' + esc(s.id) +
                  '" data-kw="' + esc(x.kw) + '" title="' + esc(x.tip) + '">' + esc(x.kw) + '</button>'
                ).join("") +
              '</div>' +
            '</details>' +
          '</div>' +
          '<div class="field wide"><span>检索范围</span>' +
            '<label class="switch-field"><input type="checkbox" data-field="restrict_journals"' +
              (s.restrict_journals ? " checked" : "") + dis + '><span>只在我接入的期刊里搜（' +
              state.journals.filter(j => j.enabled).length + ' 本）</span></label>' +
            '<span class="kw-empty">不勾就是全库检索：没领域限定的词（如「机器学习」）会漂到医学、农学去。</span>' +
          '</div>' +
          '<label class="field wide"><span>AI 额度（API Key 只存密文，永不回显）</span>' +
            '<input type="password" maxlength="200" autocomplete="off" data-field="llmkey" ' +
            'placeholder="' + (s.llm_key_enc ? "已保存，留空表示不修改" : "sk-…（不填则不会推送）") + '">' +
            '<span class="kw-empty">服务商：' + esc(s.llm_base_url || "未设置") + ' · 模型 ' + esc(s.llm_model || "未设置") + '</span>' +
          '</label>' +
        '</div>' +
        '<div class="sub-card-actions">' +
          '<button type="button" class="btn primary small" data-act="save" data-sid="' + esc(s.id) + '"' + dis + '>保存改动</button>' +
          '<button type="button" class="btn small" data-act="auto" data-sid="' + esc(s.id) + '"' + dis + '>' +
            (auto ? "关掉自动推送" : "开启自动推送") + '</button>' +
          '<button type="button" class="btn small" data-act="ping" data-sid="' + esc(s.id) + '"' + dis + '>现在发一封给我</button>' +
          '<button type="button" class="btn small" data-act="toggle" data-sid="' + esc(s.id) + '"' + dis + '>' +
            (s.enabled ? "停用" : "启用") + '</button>' +
          '<button type="button" class="btn small" data-act="resend" data-sid="' + esc(s.id) + '"' + dis + '>重发确认信</button>' +
          '<button type="button" class="btn small danger" data-act="del" data-sid="' + esc(s.id) + '"' + dis + '>删除订阅</button>' +
          '<span class="hint">检索源：' + esc(src.join(" + ")) + ' · 流水线每 15 分钟检查一次；「现在发一封」会在下一轮发出</span>' +
        '</div>' +
      '</div>';
  }).join("");
}

/* ------------------------------------------------------------ 期刊库 */
function priorityBadge(p) {
  const map = { P0: "A", P1: "B", P2: "C" };
  return '<span class="badge ' + (map[p] || "C") + '">' + esc(p || "P2") + '</span>';
}

function renderJournals() {
  const q = ($("jSearch").value || "").trim().toLowerCase();
  const filter = $("jFilter").value;
  const sort = $("jSort").value;

  let list = state.journals.slice();
  if (q) {
    list = list.filter(j =>
      (j.title || "").toLowerCase().includes(q) ||
      (j.issn || "").toLowerCase().includes(q) ||
      (j.publisher || "").toLowerCase().includes(q)
    );
  }
  if (filter === "on") list = list.filter(j => j.enabled);
  if (filter === "off") list = list.filter(j => !j.enabled);
  if (filter === "custom") list = list.filter(j => !j.builtin);

  if (sort === "title") list.sort((a, b) => (a.title || "").localeCompare(b.title || ""));
  else if (sort === "recent") list.sort((a, b) => String(b.last_date || "").localeCompare(String(a.last_date || "")));
  else list.sort((a, b) => (b.articles || 0) - (a.articles || 0));

  const total = state.journals.length;
  const on = state.journals.filter(j => j.enabled).length;
  const custom = state.journals.filter(j => !j.builtin).length;
  $("journalSummary").textContent = "共 " + total + " 本 · 启用 " + on + " · 停用 " + (total - on) + " · 你添加的 " + custom;
  $("tabJournalsCount").textContent = String(total);

  if (!list.length) {
    $("journalList").innerHTML = '<div class="empty-tip">没有匹配的期刊。</div>';
    return;
  }
  const dis = state.canWrite ? "" : " disabled";
  $("journalList").innerHTML = list.map(j => {
    const acts = [
      '<button type="button" class="btn small" data-act="j-toggle" data-jid="' + esc(j.id) + '"' + dis + '>' +
        (j.enabled ? "停用" : "启用") + '</button>',
      j.builtin ? "" : '<button type="button" class="btn small danger" data-act="j-del" data-jid="' + esc(j.id) + '"' + dis + '>删除</button>'
    ].join("");
    return '' +
      '<div class="jrow' + (j.enabled ? "" : " off") + '">' +
        '<div class="jrow-main">' +
          '<div class="jrow-title">' + esc(j.title || j.issn) +
            (j.builtin ? ' <span class="badge evidence">内置</span>' : ' <span class="badge ext">自加</span>') +
            ' ' + priorityBadge(j.priority) +
          '</div>' +
          '<div class="jrow-meta">ISSN ' + esc(j.issn || "—") +
            (j.publisher ? " · " + esc(j.publisher) : "") +
            " · 已入库 " + (j.articles || 0) + " 篇" +
            (j.last_date ? " · 最近 " + esc(String(j.last_date).slice(0, 10)) : "") +
            (j.enabled ? "" : " · 已停用") +
          '</div>' +
        '</div>' +
        '<div class="jrow-acts">' + acts + '</div>' +
      '</div>';
  }).join("");
}

/* ------------------------------------------------------------ 数据源 */
const SOURCE_META = [
  {
    id: "crossref",
    name: "Crossref",
    role: "每日刊库抓取 · 关键词检索",
    key: "crossref_mailto",
    keyLabel: "邮箱（CROSSREF_MAILTO）",
    note: "文献元数据的主力来源。ISSN 检索与关键词检索都走它，配了邮箱能拿到更宽松的限流。",
    personal: true
  },
  {
    id: "openalex",
    name: "OpenAlex",
    role: "关键词检索补充",
    key: "openalex_key",
    keyLabel: "API Key（可选）",
    optionalKey: true,
    note: "覆盖更广，但匿名调用限流很严（常见 429），失败时由 Crossref 兜住。",
    personal: true
  },
  {
    id: "elsevier",
    name: "Elsevier ScienceDirect",
    role: "摘要补全（Elsevier 系刊）",
    key: "elsevier_key",
    keyLabel: "ELSEVIER_API_KEY",
    note: "没配密钥时这些刊的摘要靠 Crossref 兜底，会出现「摘要暂缺」。密钥只能放在仓库 Secrets 里。",
    personal: false
  },
  {
    id: "unpaywall",
    name: "Unpaywall",
    role: "全文可获取状态判定",
    key: "crossref_mailto",
    keyLabel: "邮箱",
    note: "决定文献卡上「可免费获取 / 需订阅」的徽章，以及统计里的「可获取全文」。",
    personal: false
  },
  {
    id: "arxiv",
    name: "arXiv",
    role: "预印本",
    key: "include_arxiv",
    keyLabel: "include_arxiv",
    note: "当前抓取队列不含预印本；需要的话在仓库 config.github.json 里把 include_arxiv 设为 true。",
    personal: false
  }
];

function renderSources() {
  const env = (state.sources && state.sources.env) || {};
  const personal = primarySources();
  $("tabSourcesCount").textContent = String(SOURCE_META.length);

  const cards = SOURCE_META.map(s => {
    let ok;
    let stateText;
    if (s.id === "arxiv") {
      ok = Boolean(env.include_arxiv);
      stateText = ok ? "已启用（抓取队列含预印本）" : "已关闭（抓取队列不含预印本）";
    } else if (s.key === "crossref_mailto") {
      ok = true;
      stateText = env.crossref_mailto
        ? "已接入 · " + s.keyLabel + " 已配置"
        : "已接入 · " + s.keyLabel + " 未配置（限流更紧）";
    } else if (s.optionalKey) {
      // 可选密钥：没配照样能用，只是更容易被限流，别误标成「未接入」
      ok = true;
      stateText = env[s.key]
        ? "已接入 · " + s.keyLabel + " 已配置"
        : "已接入 · 未配" + s.keyLabel + "（匿名调用，常见 429）";
    } else {
      ok = Boolean(env[s.key]);
      stateText = ok ? "已接入 · " + s.keyLabel + " 已配置" : "未接入 · 缺 " + s.keyLabel;
    }
    const toggle = s.personal
      ? '<label class="switch-field"><input type="checkbox" data-act="src-toggle" data-src="' + s.id + '"' +
        (personal.includes(s.id) ? " checked" : "") + (state.canWrite ? "" : " disabled") +
        '><span>用于我的订阅检索</span></label>'
      : '<span class="hint">只读</span>';
    return '' +
      '<div class="src-card' + (ok ? "" : " off") + '">' +
        '<div class="src-head"><strong>' + esc(s.name) + '</strong>' +
          '<span class="badge ' + (ok ? "local" : "C") + '">' + (ok ? "可用" : "未启用") + '</span></div>' +
        '<div class="src-role">' + esc(s.role) + '</div>' +
        '<div class="src-state">' + esc(stateText) + '</div>' +
        '<div class="src-note">' + esc(s.note) + '</div>' +
        '<div class="src-foot">' + toggle + '</div>' +
      '</div>';
  }).join("");
  $("sourceList").innerHTML = cards;
  if (!state.sources) {
    $("sourceList").insertAdjacentHTML("beforeend",
      '<div class="empty-tip span-all">sources.json 没读到（流水线还没生成），状态显示为默认值。</div>');
  }
}

/* ------------------------------------------------------------ 渲染与切换 */
function renderAll() {
  renderSubs();
  renderJournals();
  renderSources();
  switchTab(state.tab);
}

function switchTab(tab) {
  state.tab = tab;
  document.querySelectorAll(".tab").forEach(btn => {
    btn.classList.toggle("active", btn.dataset.tab === tab);
  });
  $("panelSubs").classList.toggle("hidden", tab !== "subs");
  $("panelJournals").classList.toggle("hidden", tab !== "journals");
  $("panelSources").classList.toggle("hidden", tab !== "sources");
}

/* ------------------------------------------------------------ 订阅写操作 */
function findSub(sid) {
  return state.subs.find(s => s.id === sid);
}

/** 订阅的发送时刻（北京时间 HH:MM）；空值或脏数据都退回默认 08:45。 */
function sendTimeOf(sub) {
  const v = String((sub && sub.send_time) || "").trim();
  return /^([01]\d|2[0-3]):[0-5]\d$/.test(v) ? v : "08:45";
}

async function saveSub(sid) {
  const card = document.querySelector('.sub-card[data-sid="' + sid + '"]');
  const sub = findSub(sid);
  if (!card || !sub) return;
  const email = card.querySelector('[data-field="email"]').value.trim();
  const frequency = card.querySelector('[data-field="frequency"]').value === "weekly" ? "weekly" : "daily";
  const maxItems = Number(card.querySelector('[data-field="max_items"]').value) || 8;
  const timeBox = card.querySelector('[data-field="send_time"]');
  const sendTime = ((timeBox && timeBox.value) || "08:45").trim();
  if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(sendTime)) {
    showToast("发送时间格式应为 HH:MM（24 小时制）", true);
    return;
  }
  const restrictBox = card.querySelector('[data-field="restrict_journals"]');
  const autoBox = card.querySelector('[data-field="auto_send"]');
  const rawKey = (card.querySelector('[data-field="llmkey"]').value || "").trim();

  if (!validEmail(email)) {
    showToast("邮箱格式不对", true);
    return;
  }
  const payload = {
    email: email,
    frequency: frequency,
    max_items: maxItems,
    send_time: sendTime,
    restrict_journals: restrictBox ? restrictBox.checked : false,
    auto_send: autoBox ? autoBox.checked : false,
    owner_profile: sub.owner_profile || state.profileKey,
    updated_at: new Date().toISOString()
  };
  if (email !== (sub.email || "")) {
    // 换邮箱必须重新确认：否则任何人都能把别人的地址改成自己的
    payload.confirmed = false;
    payload.confirm_sent_at = null;
    payload.confirm_token = randomToken();
  }
  try {
    if (rawKey) {
      if (rawKey.length < 12) throw new Error("API Key 看起来太短");
      payload.llm_key_enc = await encryptLlmKey(rawKey);
      payload.llm_key_updated_at = new Date().toISOString();
      if (!sub.llm_base_url) payload.llm_base_url = LLM_PRESETS.deepseek.base;
      if (!sub.llm_model) payload.llm_model = LLM_PRESETS.deepseek.model;
    }
    await write(cloud.database.from("email_subscriptions").update(payload).eq("id", sid));
    showToast(payload.confirm_token ? "已保存，邮箱改了要重新确认，确认信稍后自动发" : "已保存");
    await loadAll();
  } catch (err) {
    showToast("保存失败：" + (err && err.message ? err.message : err), true);
  }
}

async function toggleSub(sid) {
  const sub = findSub(sid);
  if (!sub) return;
  try {
    await write(cloud.database.from("email_subscriptions")
      .update({ enabled: !sub.enabled, updated_at: new Date().toISOString() }).eq("id", sid));
    showToast(sub.enabled ? "已停用：不再推送内容（订阅还在）" : "已启用：下一个推送日生效");
    await loadAll();
  } catch (err) {
    showToast("操作失败：" + (err && err.message ? err.message : err), true);
  }
}

/** 「自动推送」开关：关掉之后流水线不再按发送时间自动发，只剩「现在发一封」。 */
async function toggleAuto(sid) {
  const sub = findSub(sid);
  if (!sub) return;
  const next = sub.auto_send !== true;
  try {
    await write(cloud.database.from("email_subscriptions")
      .update({ auto_send: next, updated_at: new Date().toISOString() }).eq("id", sid));
    showToast(next ? "已开启自动推送：每天到点自动发一封" : "已关闭自动推送：以后只在你要的时候发");
    await loadAll();
  } catch (err) {
    showToast("操作失败：" + (err && err.message ? err.message : err), true);
  }
}

/** 「现在发一封」：只往云库写一个 ping_at，流水线下一轮（≤15 分钟）看到就发。
 *  不在浏览器里直接调 GitHub，是因为那需要把写权限的 token 放进公开页面。
 *  语义上它「占用今天这一次名额」：发出后 last_sent_at 记为今天，定时那封当天不再补。 */
async function pingSub(sid) {
  const sub = findSub(sid);
  if (!sub) return;
  if (!sub.confirmed) {
    showToast("还没确认订阅：先去邮箱点确认链接", true);
    return;
  }
  if (!sub.enabled) {
    showToast("订阅已停用，先点「启用」再发", true);
    return;
  }
  if (!sub.llm_key_enc) {
    showToast("没配 AI 额度，流水线会跳过这封：先在卡片里填 API Key", true);
    return;
  }
  if (!keywordsOf(sid).length) {
    showToast("还没有关键词，发出去只会是一封空信", true);
    return;
  }
  // 多条订阅并排时先把收件地址念出来，避免点错卡片/卡片互换后发到另一个邮箱
  if (!window.confirm("确认现在发一封邮件到 " + (sub.email || "该邮箱") + "？")) return;
  try {
    await write(cloud.database.from("email_subscriptions").update({
      ping_at: new Date().toISOString(),
      updated_at: new Date().toISOString()
    }).eq("id", sid));
    showToast("已排入队列：最多 15 分钟发到 " + (sub.email || "你的邮箱") + "，会占用今天这一次名额");
    await loadAll();
  } catch (err) {
    showToast("请求失败：" + (err && err.message ? err.message : err), true);
  }
}

function fillKeywordSample(sid, kw) {
  const card = document.querySelector('.sub-card[data-sid="' + sid + '"]');
  if (!card) return;
  const input = card.querySelector('[data-field="newkw"]');
  if (!input) return;
  input.value = kw || "";
  input.focus();
  showToast("已填入输入框，改完再点「添加」");
}

async function resendConfirm(sid) {
  const sub = findSub(sid);
  if (!sub) return;
  try {
    await write(cloud.database.from("email_subscriptions").update({
      confirmed: false,
      confirm_sent_at: null,
      confirm_token: sub.confirm_token || randomToken(),
      updated_at: new Date().toISOString()
    }).eq("id", sid));
    showToast("已标记为待确认，确认信会在下一次补发批次（最多 3 小时）发出", false);
    await loadAll();
  } catch (err) {
    showToast("操作失败：" + (err && err.message ? err.message : err), true);
  }
}

async function deleteSub(sid) {
  const sub = findSub(sid);
  if (!sub) return;
  if (!window.confirm("删除订阅「" + (sub.email || sid) + "」？\n该邮箱将不再收到任何推送，关键词也会一起删掉。")) return;
  try {
    await write(cloud.database.from("email_subscriptions").delete().eq("id", sid));
    const kws = keywordsOf(sid);
    for (const k of kws) {
      try {
        await write(cloud.database.from("profile_keywords").delete().eq("id", k.id));
      } catch (_) {
        // 关键词删不掉不阻塞删订阅
      }
    }
    showToast("订阅已删除");
    await loadAll();
  } catch (err) {
    showToast("删除失败：" + (err && err.message ? err.message : err), true);
  }
}

async function addKeyword(sid) {
  const card = document.querySelector('.sub-card[data-sid="' + sid + '"]');
  if (!card) return;
  const input = card.querySelector('[data-field="newkw"]');
  const kw = (input.value || "").trim();
  if (!kw) return;
  if (kw.length > 80) {
    showToast("关键词最多 80 字", true);
    return;
  }
  if (keywordsOf(sid).some(k => k.keyword === kw)) {
    showToast("这个关键词已经有了", true);
    return;
  }
  try {
    await write(cloud.database.from("profile_keywords").insert({ profile_key: sid, keyword: kw }));
    input.value = "";
    await loadAll();
    showToast("已添加关键词「" + kw + "」");
  } catch (err) {
    showToast("添加失败：" + (err && err.message ? err.message : err), true);
  }
}

async function deleteKeyword(kid) {
  try {
    await write(cloud.database.from("profile_keywords").delete().eq("id", kid));
    await loadAll();
    showToast("关键词已移除");
  } catch (err) {
    showToast("移除失败：" + (err && err.message ? err.message : err), true);
  }
}

async function addSub() {
  const email = window.prompt("新订阅的收件邮箱（会先发一封确认信，点了才生效）：");
  if (!email) return;
  const trimmed = email.trim();
  if (!validEmail(trimmed)) {
    showToast("邮箱格式不对", true);
    return;
  }
  const id = "p_" + ((crypto && crypto.randomUUID) ? crypto.randomUUID().slice(0, 12) : randomToken().slice(0, 12));
  try {
    await write(cloud.database.from("email_subscriptions").insert({
      id: id,
      email: trimmed,
      frequency: "daily",
      max_items: 8,
      send_time: "08:45",
      enabled: true,
      confirmed: false,
      restrict_journals: true,
      confirm_token: randomToken(),
      unsubscribe_token: randomToken(),
      owner_profile: state.profileKey,
      llm_base_url: LLM_PRESETS.deepseek.base,
      llm_model: LLM_PRESETS.deepseek.model,
      updated_at: new Date().toISOString()
    }));
    await loadAll();
    showToast("已新建订阅；先加关键词、填 AI 额度，再等确认信", false);
  } catch (err) {
    showToast("新建失败：" + (err && err.message ? err.message : err), true);
  }
}

/* ------------------------------------------------------------ 期刊写操作 */
function issnCompact(v) {
  return (v || "").toUpperCase().replace(/[^0-9X]/g, "");
}

async function lookupIssn(issn) {
  const url = "https://api.crossref.org/journals/" + encodeURIComponent(issn);
  const res = await fetch(url, { headers: { Accept: "application/json" } });
  if (!res.ok) throw new Error("Crossref 没有这个 ISSN");
  const data = await res.json();
  const msg = (data && data.message) || {};
  return { title: msg.title || "", publisher: msg.publisher || "" };
}

async function addJournal() {
  const raw = ($("jIssn").value || "").trim();
  const compact = issnCompact(raw);
  const hint = $("jAddHint");
  if (compact.length < 4) {
    showToast("ISSN 至少 4 位数字", true);
    return;
  }
  if (state.journals.some(j => issnCompact(j.issn) === compact)) {
    showToast("这本刊已经在库里了", true);
    return;
  }
  const priority = $("jPriority").value;
  const dn = compact.length === 8
    ? compact.slice(0, 4) + "-" + compact.slice(4)
    : raw;
  $("jAddBtn").disabled = true;
  hint.textContent = "正在查 Crossref…";
  let title = "";
  let publisher = "";
  try {
    const found = await lookupIssn(dn);
    title = found.title;
    publisher = found.publisher;
    hint.textContent = "查到：" + title;
  } catch (err) {
    hint.textContent = "Crossref 查不到，请手动填刊名";
    title = window.prompt("Crossref 查不到这个 ISSN。请填写期刊英文全名：", "") || "";
    if (!title.trim()) {
      hint.textContent = "";
      $("jAddBtn").disabled = false;
      return;
    }
    title = title.trim();
  }

  const id = "j_" + compact;
  try {
    await write(cloud.database.from("custom_journals").insert({
      id: id,
      owner_profile: state.profileKey,
      issn: dn,
      title: title.slice(0, 160),
      publisher: publisher ? publisher.slice(0, 120) : null,
      priority: priority,
      enabled: true,
      builtin: false,
      added_from: "manage.html"
    }));
    $("jIssn").value = "";
    hint.textContent = "";
    showToast("已添加「" + title + "」，明天 08:30 的抓取就会带上它", false);
    await loadAll();
  } catch (err) {
    showToast("添加失败：" + (err && err.message ? err.message : err), true);
  } finally {
    $("jAddBtn").disabled = false;
  }
}

async function toggleJournal(jid) {
  const j = state.journals.find(x => x.id === jid);
  if (!j) return;
  try {
    await write(cloud.database.from("custom_journals")
      .update({ enabled: !j.enabled, updated_at: new Date().toISOString() }).eq("id", jid));
    showToast(!j.enabled ? "已启用：" + j.title : "已停用：" + j.title);
    await loadAll();
  } catch (err) {
    showToast("操作失败：" + (err && err.message ? err.message : err), true);
  }
}

async function deleteJournal(jid) {
  const j = state.journals.find(x => x.id === jid);
  if (!j) return;
  if (!window.confirm("从抓取队列里删除「" + j.title + "」？\n以后再想收这本刊，需要用 ISSN 重新添加。")) return;
  try {
    await write(cloud.database.from("custom_journals").delete().eq("id", jid));
    showToast("已删除");
    await loadAll();
  } catch (err) {
    showToast("删除失败：" + (err && err.message ? err.message : err), true);
  }
}

/* ------------------------------------------------------------ 数据源写操作 */
async function toggleSource(srcId, on) {
  const next = new Set(primarySources());
  if (on) next.add(srcId);
  else next.delete(srcId);
  const list = Array.from(next);
  if (!list.length) {
    showToast("至少要留一个检索源", true);
    await loadAll();
    return;
  }
  try {
    for (const s of state.subs) {
      await write(cloud.database.from("email_subscriptions")
        .update({ sources: list }).eq("id", s.id));
    }
    showToast("已更新：你的订阅检索用 " + list.join(" + "));
    await loadAll();
  } catch (err) {
    showToast("更新失败：" + (err && err.message ? err.message : err), true);
  }
}

/* ------------------------------------------------------------ 事件 */
function bindEvents() {
  document.querySelectorAll(".tab").forEach(btn => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  $("addSubBtn").addEventListener("click", addSub);

  $("subList").addEventListener("click", ev => {
    const btn = ev.target.closest("[data-act]");
    if (!btn) return;
    const act = btn.dataset.act;
    if (act === "save") saveSub(btn.dataset.sid);
    else if (act === "ping") pingSub(btn.dataset.sid);
    else if (act === "kw-fill") fillKeywordSample(btn.dataset.sid, btn.dataset.kw);
    else if (act === "toggle") toggleSub(btn.dataset.sid);
    else if (act === "auto") toggleAuto(btn.dataset.sid);
    else if (act === "resend") resendConfirm(btn.dataset.sid);
    else if (act === "del") deleteSub(btn.dataset.sid);
    else if (act === "kw-add") addKeyword(btn.dataset.sid);
    else if (act === "kw-del") deleteKeyword(btn.dataset.kid);
  });
  $("subList").addEventListener("keydown", ev => {
    if (ev.key !== "Enter") return;
    const input = ev.target.closest('[data-field="newkw"]');
    if (!input) return;
    ev.preventDefault();
    const sid = input.closest(".sub-card").dataset.sid;
    addKeyword(sid);
  });

  $("jAddBtn").addEventListener("click", addJournal);
  $("jIssn").addEventListener("keydown", ev => {
    if (ev.key === "Enter") addJournal();
  });
  ["jSearch", "jFilter", "jSort"].forEach(id => {
    $(id).addEventListener("input", renderJournals);
    $(id).addEventListener("change", renderJournals);
  });
  $("journalList").addEventListener("click", ev => {
    const btn = ev.target.closest("[data-act]");
    if (!btn) return;
    if (btn.dataset.act === "j-toggle") toggleJournal(btn.dataset.jid);
    else if (btn.dataset.act === "j-del") deleteJournal(btn.dataset.jid);
  });

  $("sourceList").addEventListener("change", ev => {
    const input = ev.target.closest('[data-act="src-toggle"]');
    if (!input) return;
    toggleSource(input.dataset.src, input.checked);
  });
}

/* ------------------------------------------------------------ 启动 */
async function init() {
  state.profileKey = getProfileKey();
  // 云端按 Origin 白名单放行，Pages 域名写不进库：只读模式 + 引导
  const writableOrigin = siteConfig.subscribeOrigin || "";
  state.canWrite = Boolean(cloud) && (!writableOrigin || location.origin === new URL(writableOrigin).origin);
  if (!state.canWrite) {
    $("roNotice").classList.remove("hidden");
    $("cloudInfo").textContent = "只读模式（非托管域名）";
  }
  // 分享码透传：托管站整站有门禁，跳转链接都要带上
  const code = shareCode();
  if (code) {
    $("backLink").href = "./?sharecode=" + encodeURIComponent(code) + "#subscribe";
    $("roBtn").href = (siteConfig.subscribeOrigin || "") + "/manage.html?sharecode=" + encodeURIComponent(code);
  } else {
    $("roBtn").href = (siteConfig.subscribeOrigin || "") + "/manage.html";
  }
  bindEvents();
  if (!state.canWrite) {
    $("addSubBtn").disabled = true;
    $("jAddBtn").disabled = true;
  }
  await loadAll();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}

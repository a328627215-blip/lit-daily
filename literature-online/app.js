/* global WorkBuddyCloud */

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

const EVENT_WEIGHT = { like: 4, open: 2, view: 1, dislike: -5, share: 3 };
const KEYWORD_WEIGHT = 20;
const EVENTS_STORAGE_PREFIX = "literature_events_";

// 领域分类与中英文同义词默认从 taxonomy.json / taxonomy.js 加载，方便无改代码迁移学科。
const DEFAULT_TAXONOMY = {
  topicGroups: [],
  keywordSynonyms: {},
  extraSeedTerms: ["超材料", "超高性能混凝土", "混凝土材料"]
};
let TOPIC_GROUPS = [];
let KEYWORD_SYNONYMS = {};
let SEED_TERMS = new Set(DEFAULT_TAXONOMY.extraSeedTerms);

function applyTaxonomy(tax) {
  const src = tax || DEFAULT_TAXONOMY;
  TOPIC_GROUPS = Array.isArray(src.topicGroups) ? src.topicGroups : [];
  KEYWORD_SYNONYMS = (src.keywordSynonyms && typeof src.keywordSynonyms === "object") ? src.keywordSynonyms : {};
  const extra = Array.isArray(src.extraSeedTerms) ? src.extraSeedTerms : [];
  SEED_TERMS = new Set(Object.keys(KEYWORD_SYNONYMS).concat(extra));
}

applyTaxonomy((typeof window !== "undefined" && window.__LIT_TAXONOMY__) || DEFAULT_TAXONOMY);

async function loadTaxonomy() {
  if (location.protocol === "file:") return;
  try {
    const res = await withTimeout(
      fetch(withShareCode("taxonomy.json?v=" + Date.now()), { cache: "no-store" }),
      6000,
      "读取分类表"
    );
    if (res.ok) applyTaxonomy(await res.json());
  } catch (_) {
    // 已预加载 taxonomy.js 时静默沿用
  }
}

function buildArticleIndex(list) {
  state.articleMap = new Map();
  list.forEach(a => {
    state.articleMap.set(a.article_id, a);
    refreshArticleCache(a);
  });
}

function refreshArticleCache(a) {
  const kwText = Array.isArray(a.keywords) ? a.keywords.join(" ") : String(a.keywords_text || "");
  const innoText = Array.isArray(a.innovations) ? a.innovations.join(" ") : String(a.innovations || "");
  const topicHay = (String(a.title || "") + " " + String(a.abstract_en || "") + " " + kwText).toLowerCase();
  a._topics = TOPIC_GROUPS.filter(g => g.terms.some(t => topicHay.indexOf(t) >= 0)).map(g => g.id);
  a._hay = [a.title, kwText, a.abstract_en, a.abstract_zh, a.journal, innoText].join(" ").toLowerCase();
  a._searchHay = [a._hay, a.authors, a.affiliations, a.doi, a.boundary].join(" ").toLowerCase();
  a._tokens = tokenize([a.title, kwText, a.journal, a.tier].join(" "));
}

function annotateTopics(list) {
  buildArticleIndex(list);
}

function renderTopicOptions() {
  const sel = document.getElementById("topicFilter");
  if (!sel) return;
  const current = sel.value;
  const counts = {};
  state.articles.forEach(a => (a._topics || []).forEach(t => { counts[t] = (counts[t] || 0) + 1; }));
  sel.innerHTML = '<option value="">全部主题</option>' + TOPIC_GROUPS
    .filter(g => counts[g.id])
    .map(g => '<option value="' + g.id + '">' + esc(g.label) + "（" + counts[g.id] + "）</option>")
    .join("");
  sel.value = current;
}

const KEYWORD_STORAGE_PREFIX = "literature_keywords_";
// 纯中文 2-4 字基本是检索命中词（混凝土 / 超材料 / 断裂…），不是论文主题词
const isSeedTerm = t => SEED_TERMS.has(t) || /^[\u4e00-\u9fa5]{2,4}$/.test(t);
const STOPWORDS = new Set([
  "the", "and", "for", "with", "from", "that", "this", "based", "study", "effect",
  "分析", "研究", "基于", "方法", "模型", "影响", "性能", "文献", "摘要"
]);

const state = {
  articles: [],
  articleMap: new Map(),
  loadedChunks: new Set(),
  chunkPromises: new Map(),
  scoresCache: null,
  events: [],
  sync: null,
  lastSyncAt: null,
  profileKey: getProfileKey(),
  keywords: [],
  subscription: null,
  ready: false,
  page: 1,
  externalIndex: [],
  externalCache: new Map()
};

function invalidateScores() {
  state.scoresCache = null;
}

function eventsStorageKey() {
  return EVENTS_STORAGE_PREFIX + state.profileKey;
}

function loadLocalEvents() {
  try {
    const raw = localStorage.getItem(eventsStorageKey());
    const list = raw ? JSON.parse(raw) : [];
    return Array.isArray(list) ? list.slice(-500) : [];
  } catch (_) {
    return [];
  }
}

function saveLocalEvents(events) {
  try {
    localStorage.setItem(eventsStorageKey(), JSON.stringify(events.slice(-500)));
  } catch (_) {
    // 忽略本地存储配额异常
  }
}

// 文献量涨到几百条后一次性渲染会明显卡顿，按页切片。
const PAGE_SIZE = 24;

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

function keywordStorageKey() {
  return KEYWORD_STORAGE_PREFIX + state.profileKey;
}

function loadLocalKeywords() {
  try {
    const raw = localStorage.getItem(keywordStorageKey());
    const list = raw ? JSON.parse(raw) : [];
    return Array.isArray(list)
      ? list.filter(x => typeof x === "string" && x.trim()).slice(0, 30)
      : [];
  } catch (_) {
    return [];
  }
}

function saveLocalKeywords(keywords) {
  try {
    localStorage.setItem(keywordStorageKey(), JSON.stringify(keywords));
  } catch (_) {
    // 本地存储不可用时仍以云端为准
  }
}

function esc(value) {
  return String(value == null ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function unwrap(result) {
  if (result && result.error) throw new Error(result.error.message || "云端请求失败");
  return (result && result.data) || [];
}

function showToast(message, isError) {
  const el = document.getElementById("toast");
  el.textContent = message;
  el.classList.remove("hidden");
  el.classList.toggle("error", Boolean(isError));
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => el.classList.add("hidden"), 3200);
}

function setStatus(message, ok) {
  const el = document.getElementById("statusBar");
  el.textContent = message;
  el.classList.remove("hidden");
  el.classList.toggle("ok", Boolean(ok));
  if (ok) {
    clearTimeout(setStatus._timer);
    setStatus._timer = setTimeout(() => el.classList.add("hidden"), 2500);
  }
}

function formatTime(value) {
  if (!value) return "未知";
  const d = new Date(value);
  if (isNaN(d.getTime())) return String(value);
  return d.toLocaleString("zh-CN", { hour12: false });
}

// 站点开启了分享码门禁：静态资源（含 data.json）同样校验 sharecode。
// 必须把当前页面的分享码透传给数据请求，否则 403。
// 另外：当页面跑在托管域名时，数据文件实际由 GitHub Pages 每日更新，
// 这里按 site-config 的 dataBaseByOrigin 把相对路径改成 Pages 的绝对地址。
function dataBase() {
  try {
    const map = (siteConfig && siteConfig.dataBaseByOrigin) || {};
    const base = map[location.origin];
    return base ? String(base).replace(/\/+$/, "") : "";
  } catch (error) {
    return "";
  }
}

function withShareCode(url) {
  let out = url;
  try {
    const base = dataBase();
    if (base && !/^(https?:|data:|blob:|\/)/i.test(out) && out.indexOf("vendor/") !== 0) {
      out = base + "/" + out.replace(/^\.?\//, "");
    }
  } catch (error) {
    // 忽略，走相对路径
  }
  return withShareCodeLocal(out);
}

// 只补分享码、不加数据根：用于数据源（GitHub Pages）不可达时回退本目录静态文件。
function withShareCodeLocal(url) {
  try {
    const code = new URLSearchParams(location.search).get("sharecode");
    if (!code) return url;
    return url + (url.indexOf("?") >= 0 ? "&" : "?") + "sharecode=" + encodeURIComponent(code);
  } catch (error) {
    return url;
  }
}

// 弱网自保：云端请求一律加超时，卡住就退回本机存档，绝不让首屏一起等。
const CLOUD_TIMEOUT = 8000;

function withTimeout(promise, ms, label) {
  let timer = null;
  const guard = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error((label || "云端请求") + "超时（" + ms + "ms）")), ms);
  });
  return Promise.race([Promise.resolve(promise), guard]).finally(() => clearTimeout(timer));
}

function cloudCall(promise, label) {
  return withTimeout(promise, CLOUD_TIMEOUT, label);
}

// 文献正文加载策略：
// 1) file:// 双击打开时动态加载 data.js，读它挂在 window.__LIT_DATA__ 的全量数据（零 CORS 报错）；
// 2) HTTP(S) 下优先读轻量 index.json（首屏快 ~50%），再按需/空闲加载 chunks/YYYY-MM.json；
// 3) 若 index.json 不存在，回退 data.json -> data.js -> 云端表。
// 注意：data.js 不在 index.html 里静态引入，否则线上首屏会白拉 2.1MB 全量数据。
function loadEmbeddedData() {
  if (Array.isArray(window.__LIT_DATA__) && window.__LIT_DATA__.length) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const s = document.createElement("script");
    s.src = "data.js?v=20261213d";
    s.onload = resolve;
    s.onerror = () => reject(new Error("data.js 加载失败"));
    document.head.appendChild(s);
  });
}

async function loadArticlesFromFile() {
  if (location.protocol === "file:") {
    try {
      await loadEmbeddedData();
    } catch (_) {
      // 继续往下尝试 fetch（file:// 通常会失败，交由末尾兜底报错）
    }
    if (Array.isArray(window.__LIT_DATA__) && window.__LIT_DATA__.length) {
      return window.__LIT_DATA__;
    }
  }
  const v = Date.now();
  try {
    const idxRes = await fetch(withShareCode("index.json?v=" + v), { cache: "no-store" });
    if (idxRes.ok) {
      const idxList = await idxRes.json();
      if (Array.isArray(idxList) && idxList.length) return idxList;
    }
  } catch (_) {
    // 回退到完整 data.json
  }
  // 远端数据源（GitHub Pages）拉不到时，退回本目录随站点打包的静态文件（可能略旧）。
  if (dataBase()) {
    try {
      const localIdx = await fetch(withShareCodeLocal("index.json?v=" + v), { cache: "no-store" });
      if (localIdx.ok) {
        const list = await localIdx.json();
        if (Array.isArray(list) && list.length) return list;
      }
    } catch (_) {
      // 继续往下
    }
  }
  try {
    const res = await fetch(withShareCode("data.json?v=" + v), { cache: "no-store" });
    if (res.ok) {
      const list = await res.json();
      if (Array.isArray(list) && list.length) return list;
    }
  } catch (_) {
    // 回退到内嵌 data.js
  }
  if (dataBase()) {
    try {
      const localData = await fetch(withShareCodeLocal("data.json?v=" + v), { cache: "no-store" });
      if (localData.ok) {
        const list = await localData.json();
        if (Array.isArray(list) && list.length) return list;
      }
    } catch (_) {
      // 继续往下
    }
  }
  if (Array.isArray(window.__LIT_DATA__) && window.__LIT_DATA__.length) {
    return window.__LIT_DATA__;
  }
  throw new Error("未找到本地静态数据文件（index.json / data.json / data.js）");
}

async function ensureChunkFor(article) {
  if (!article || article.abstract_en || !article._chunk) return;
  const month = article._chunk;
  if (state.loadedChunks.has(month)) return;
  let promise = state.chunkPromises.get(month);
  if (!promise) {
    promise = fetch(withShareCode("chunks/" + encodeURIComponent(month) + ".json"), { cache: "force-cache" })
      .then(res => (res.ok ? res.json() : {}))
      .then(map => {
        state.loadedChunks.add(month);
        if (map && typeof map === "object") {
          Object.keys(map).forEach(aid => {
            const target = state.articleMap.get(aid);
            if (target && !target.abstract_en) {
              target.abstract_en = map[aid];
              refreshArticleCache(target);
            }
          });
        }
      })
      .catch(() => {})
      .finally(() => state.chunkPromises.delete(month));
    state.chunkPromises.set(month, promise);
  }
  await promise;
}

function hydrateAllChunksInBackground() {
  if (location.protocol === "file:") return;
  const months = Array.from(new Set(state.articles.map(a => a._chunk).filter(Boolean)));
  if (!months.length) return;
  const run = async () => {
    for (const m of months) {
      if (state.loadedChunks.has(m)) continue;
      const sample = state.articles.find(a => a._chunk === m && !a.abstract_en);
      if (sample) await ensureChunkFor(sample);
    }
    renderTopicOptions();
  };
  if (typeof requestIdleCallback === "function") {
    requestIdleCallback(() => run(), { timeout: 2500 });
  } else {
    setTimeout(() => run(), 800);
  }
}

async function loadArticlesFromCloud() {
  if (!cloud) throw new Error("云端后端未启用");
  return unwrap(await cloud.database
    .from("articles")
    .select("*")
    .order("published_date", { ascending: false })
    .limit(500));
}

async function loadAll(showMessage) {
  let articles = [];
  await loadTaxonomy();
  try {
    setStatus("正在加载文献数据…", false);
    try {
      articles = await loadArticlesFromFile();
    } catch (fileError) {
      if (!cloud) throw fileError;
      console.warn("[文献在线] 静态数据加载失败，回退云端表：", fileError && fileError.message);
      articles = await loadArticlesFromCloud();
      setStatus("静态数据不可用，已回退到云端旧数据（" + articles.length + " 篇，可能不完整）。", false);
    }
  } catch (error) {
    setStatus("文献数据加载失败：" + (error && error.message ? error.message : "未知错误") + "，请刷新重试。", false);
    return;
  }

  state.articles = articles;
  state.loadedChunks.clear();
  state.ready = true;
  annotateTopics(state.articles);
  renderTopicOptions();

  // ① 先用本机存档立刻画一版：弱网、云端卡住、离线时都不会白屏。
  state.events = loadLocalEvents();
  state.keywords = loadLocalKeywords();
  paintLoaded("已加载 " + articles.length + " 条文献（本机偏好），正在同步云端…", false, cloud ? "pending" : true);

  // ② 云端同步：每个请求最多等 8 秒，任一失败就整体退回本机存档。
  let cloudOk = false;
  if (cloud) {
    cloudOk = true;
    try {
      const syncResult = await cloudCall(cloud.database.from("sync_state").select("*").eq("id", "daily").maybeSingle(), "读取同步状态");
      if (syncResult.error) throw new Error(syncResult.error.message || "同步状态读取失败");
      state.sync = syncResult.data || null;
      state.lastSyncAt = state.sync && state.sync.last_updated_at ? state.sync.last_updated_at : null;

      state.events = unwrap(await cloudCall(cloud.database
        .from("article_events")
        .select("*")
        .eq("profile_key", state.profileKey)
        .limit(500), "读取阅读记录"));
      saveLocalEvents(state.events);

      let cloudKeywords = [];
      try {
        cloudKeywords = unwrap(await cloudCall(cloud.database
          .from("profile_keywords")
          .select("keyword")
          .eq("profile_key", state.profileKey)
          .limit(100), "读取关键词"))
          .map(r => r.keyword)
          .filter(k => typeof k === "string" && k.trim());
      } catch (_) {
        // 关键词表不可用时退回本地存档
      }

      state.keywords = Array.from(new Set(cloudKeywords)).slice(0, 30);
      saveLocalKeywords(state.keywords);
      await cloudCall(loadSubscription(), "读取订阅");
    } catch (_) {
      cloudOk = false;
      state.events = loadLocalEvents();
      state.keywords = state.keywords.length ? state.keywords : loadLocalKeywords();
    }
  } else {
    state.events = loadLocalEvents();
    state.keywords = loadLocalKeywords();
  }

  paintLoaded(
    cloud
      ? (cloudOk ? "已加载 " + articles.length + " 条文献，云端偏好已同步" : "已加载 " + articles.length + " 条文献（云端不可用，已切换本机偏好）")
      : "已加载 " + articles.length + " 条文献（本地独立模式，偏好自动保存在本机）",
    true,
    !cloudOk
  );
  hydrateAllChunksInBackground();
  loadExternalIndex().then(() => {
    const el = document.getElementById("searchInput");
    if (el) renderExternalPanel(el.value);
  });
  maybeOpenFromUrl();
  if (showMessage) showToast("已加载 " + articles.length + " 条文献");
}

async function pollSync() {
  if (!state.ready || !cloud) return;
  try {
    const result = await cloud.database.from("sync_state").select("last_updated_at").eq("id", "daily").maybeSingle();
    if (result.error) return;
    const t = result.data && result.data.last_updated_at;
    if (t && t !== state.lastSyncAt) {
      await loadAll(false);
      showToast("检测到新数据，页面已自动更新");
    }
  } catch (_) {
    // 轮询失败不打断当前页面，只保留最后一次状态提示。
  }
}

async function recordEvent(articleId, eventType) {
  const weight = EVENT_WEIGHT[eventType] == null ? 1 : EVENT_WEIGHT[eventType];
  const evt = {
    profile_key: state.profileKey,
    article_id: articleId,
    event_type: eventType,
    weight: weight,
    created_at: new Date().toISOString()
  };
  state.events.push(evt);
  saveLocalEvents(state.events);
  invalidateScores();
  renderRecommendations();
  renderCharts();

  if (cloud) {
    try {
      const { error } = await cloud.database.from("article_events").insert({
        profile_key: state.profileKey,
        article_id: articleId,
        event_type: eventType,
        weight: weight
      });
      if (error) {
        showToast("已在本机生效，云端记录失败：" + (error.message || "未知错误"), true);
        return;
      }
    } catch (_) {
      // 云端抖动时本机已落盘
    }
  }
  if (eventType === "like") showToast("已记录关注，推荐结果已更新");
  if (eventType === "dislike") showToast("已降低此类文献的推荐权重");
}

// 首屏与云端同步后各画一次：同一套刷新动作，避免两处逻辑漂移。
function paintLoaded(message, ok, cloudFailed) {
  if (!state.ready) return;
  invalidateScores();
  renderAll();
  renderSubscription();
  updateSyncInfo(cloudFailed === "pending" ? "pending" : Boolean(cloudFailed));
  setStatus(message, ok);
}

function updateSyncInfo(failed) {
  const el = document.getElementById("syncInfo");
  const total = state.articles.length;
  if (!cloud) {
    el.textContent = total + " 条文献 · 本地独立模式";
    return;
  }
  if (failed === "pending") {
    el.textContent = total + " 条文献 · 正在同步云端偏好…";
    return;
  }
  if (failed) {
    el.textContent = total + " 条文献 · 云端暂不可用（本机模式）";
    return;
  }
  const t = state.lastSyncAt ? formatTime(state.lastSyncAt) : "尚未同步";
  el.textContent = total + " 条文献 · 数据更新于 " + t + " · 每 15 秒检查";
}

function tokenize(text) {
  const parts = String(text || "")
    .toLowerCase()
    .split(/[^a-z0-9\u4e00-\u9fa5]+/)
    .filter(x => x.length >= 2 && !STOPWORDS.has(x));
  return parts;
}

function expandKeyword(keyword) {
  const lower = String(keyword || "").trim().toLowerCase();
  if (!lower) return [];
  const needles = [lower];
  (KEYWORD_SYNONYMS[lower] || []).forEach(s => {
    if (!needles.includes(s)) needles.push(s);
  });
  return needles;
}

function articleHay(article) {
  if (article._hay != null) return article._hay;
  const kwText = Array.isArray(article.keywords) ? article.keywords.join(" ") : String(article.keywords_text || "");
  return [article.title, kwText, article.abstract_en, article.abstract_zh,
    article.journal, article.innovations].join(" ").toLowerCase();
}

function matchedKeywords(article) {
  if (!state.keywords.length) return [];
  const hay = articleHay(article);
  return state.keywords.filter(k => expandKeyword(k).some(n => hay.indexOf(n) >= 0));
}

function articleTokens(article) {
  if (article._tokens) return article._tokens;
  const kwText = Array.isArray(article.keywords) ? article.keywords.join(" ") : String(article.keywords_text || "");
  return tokenize([article.title, kwText, article.journal, article.tier].join(" "));
}

function buildPreference() {
  const tokens = {};
  const journals = {};
  const tiers = {};
  const disliked = new Set();

  state.events.forEach(e => {
    const article = state.articleMap.get(e.article_id);
    const weight = Number(e.weight || EVENT_WEIGHT[e.event_type] || 0);
    if (e.event_type === "dislike") disliked.add(e.article_id);
    if (!article) return;

    articleTokens(article).forEach(t => { tokens[t] = (tokens[t] || 0) + weight; });
    journals[article.journal || "未注明"] = (journals[article.journal || "未注明"] || 0) + weight;
    tiers[article.tier || "C"] = (tiers[article.tier || "C"] || 0) + weight;
  });

  return { tokens, journals, tiers, disliked };
}

function scoreArticles() {
  if (state.scoresCache) return state.scoresCache;
  const pref = buildPreference();
  const hasPreference = Object.keys(pref.tokens).length > 0;
  const scores = {};

  state.articles.forEach(a => {
    let score = 0;
    if (hasPreference) {
      articleTokens(a).forEach(t => { score += (pref.tokens[t] || 0) * 1.2; });
      score += (pref.journals[a.journal || "未注明"] || 0) * 2;
      score += (pref.tiers[a.tier || "C"] || 0) * 2;
    } else {
      score += a.tier === "A" ? 8 : (a.tier === "B" ? 4 : 1);
      score += (a.evidence_level === "原文核对") ? 5 : 0;
    }
    if (a.evidence_level === "原文核对") score += 5;
    if (state.keywords.length) {
      score += matchedKeywords(a).length * KEYWORD_WEIGHT;
    }
    if (pref.disliked.has(a.article_id)) score -= 100;
    scores[a.article_id] = score;
  });

  state.scoresCache = scores;
  return scores;
}

function renderKeywords() {
  const el = document.getElementById("keywordChips");
  if (!state.keywords.length) {
    el.innerHTML = '<span class="keyword-chip empty">还没有关键词，输入一个试试</span>';
    return;
  }
  el.innerHTML = state.keywords.map(k => {
    const count = state.articles.length
      ? state.articles.filter(a => expandKeyword(k).some(n => articleHay(a).indexOf(n) >= 0)).length
      : null;
    const label = esc(k) + (count == null ? "" : ' <span class="chip-count">' + count + '</span>');
    return '<span class="keyword-chip' + (count === 0 ? ' no-hit' : '') + '">' +
      '<button type="button" data-action="filter-keyword" data-keyword="' + esc(k) + '" title="点击筛选文献">' + label + '</button>' +
      '<button type="button" data-action="remove-keyword" data-keyword="' + esc(k) + '" title="删除关键词">&times;</button>' +
      '</span>';
  }).join("");
}

async function addKeyword() {
  const input = document.getElementById("keywordInput");
  const keyword = (input.value || "").trim().slice(0, 40);
  if (!keyword) {
    showToast("请输入关键词", true);
    return;
  }
  if (state.keywords.some(k => k.toLowerCase() === keyword.toLowerCase())) {
    showToast("这个关键词已经添加过了", true);
    return;
  }
  if (state.keywords.length >= 30) {
    showToast("最多添加 30 个关键词", true);
    return;
  }

  state.keywords.push(keyword);
  saveLocalKeywords(state.keywords);
  invalidateScores();
  input.value = "";
  renderKeywords();
  renderSubscription();
  renderCharts();
  renderRecommendations();
  renderArticles();

  if (!cloud) {
    showToast("已添加「" + keyword + "」（本机生效）");
    return;
  }
  const { error } = await cloud.database.from("profile_keywords").insert({
    profile_key: state.profileKey,
    keyword: keyword
  });
  if (error) {
    showToast("关键词已在本机生效，云端保存失败：" + (error.message || "未知错误"), true);
  } else {
    showToast("已添加「" + keyword + "」，推荐已更新");
  }
}

async function removeKeyword(keyword) {
  state.keywords = state.keywords.filter(k => k !== keyword);
  saveLocalKeywords(state.keywords);
  invalidateScores();
  renderKeywords();
  renderSubscription();
  renderCharts();
  renderRecommendations();
  renderArticles();

  if (!cloud) return;
  const { error } = await cloud.database.from("profile_keywords")
    .delete()
    .eq("profile_key", state.profileKey)
    .eq("keyword", keyword);
  if (error) showToast("本机已删除，云端删除失败：" + (error.message || "未知错误"), true);
}

async function loadSubscription() {
  if (!cloud) return;
  try {
    const res = await cloud.database
      .from("email_subscriptions")
      .select("*")
      .eq("id", state.profileKey)
      .maybeSingle();
    state.subscription = res && res.data ? res.data : null;
  } catch (_) {
    state.subscription = null;
  }
  renderSubscription();
}

// 云端数据库按 Origin 白名单放行（只认托管域名）。页面如果跑在 GitHub Pages 这类
// 静态镜像域名上，所有写入必然 Failed to fetch。与其让用户点一次报一次错，
// 不如直接把订阅卡换成「去托管站填写」。
function subscribeHostAllowed() {
  const allowed = (siteConfig && siteConfig.subscribeOrigin) || "";
  if (!allowed) return true;
  return String(location.origin).replace(/\/+$/, "") === String(allowed).replace(/\/+$/, "");
}

function reflectSubscribeMode() {
  const panel = document.getElementById("subscribe");
  const notice = document.getElementById("subUnavailable");
  if (!panel || !notice) return;
  const off = !subscribeHostAllowed();
  panel.classList.toggle("cloud-off", off);
  notice.classList.toggle("hidden", !off);
  if (off) {
    const btn = document.getElementById("subUnavailableBtn");
    const url = (siteConfig && siteConfig.subscribeUrl) || "";
    if (btn && url) btn.href = url;
  }
}

function renderSubscription() {
  const s = state.subscription;
  const statusEl = document.getElementById("subStatus");
  const cancelBtn = document.getElementById("subCancelBtn");
  if (!statusEl) return;

  statusEl.classList.remove("on", "warn");
  if (!cloud) {
    cancelBtn.classList.add("hidden");
    statusEl.textContent = "当前为本地独立模式；如需在线邮件订阅，请在 site-config.js 中配置云端后端。";
    return;
  }
  if (!s) {
    cancelBtn.classList.add("hidden");
    statusEl.textContent = state.keywords.length
      ? "尚未设置订阅。填好邮箱和发送时间后点「保存订阅」，到点自动发送。"
      : "尚未设置订阅。先在上方添加兴趣关键词，邮件才知道要推什么。";
    return;
  }

  const emailEl = document.getElementById("subEmail");
  if (document.activeElement !== emailEl) emailEl.value = s.email || "";
  document.getElementById("subFreq").value = s.frequency === "weekly" ? "weekly" : "daily";
  document.getElementById("subMax").value = String(s.max_items || 8);
  document.getElementById("subEnabled").checked = Boolean(s.enabled);
  const subTimeEl = document.getElementById("subTime");
  if (subTimeEl && document.activeElement !== subTimeEl) {
    const st = String(s.send_time || "").trim();
    subTimeEl.value = /^([01]\d|2[0-3]):[0-5]\d$/.test(st) ? st : "08:45";
  }
  const llmBase = s.llm_base_url || "";
  const llmModel = s.llm_model || "";
  const provEl = document.getElementById("subLlmProvider");
  const baseEl = document.getElementById("subLlmBase");
  const modelEl = document.getElementById("subLlmModel");
  if (provEl) provEl.value = guessProvider(llmBase) || "deepseek";
  if (baseEl && document.activeElement !== baseEl) baseEl.value = llmBase || (LLM_PRESETS[provEl && provEl.value] || {}).base || "";
  if (modelEl && document.activeElement !== modelEl) modelEl.value = llmModel || (LLM_PRESETS[provEl && provEl.value] || {}).model || "";
  if (baseEl) baseEl.readOnly = (provEl && provEl.value !== "custom");
  if (modelEl) modelEl.readOnly = (provEl && provEl.value !== "custom");

  const keyState = document.getElementById("subKeyState");
  if (keyState) {
    keyState.classList.toggle("on", Boolean(s.llm_key_enc));
    keyState.textContent = s.llm_key_enc
      ? "已保存 API Key（加密存储，永不回显）" + (s.llm_key_updated_at ? " · 更新于 " + formatTime(s.llm_key_updated_at) : "")
      : "尚未保存 API Key：没有它不会推送";
  }
  cancelBtn.classList.remove("hidden");

  const freqTime = (function () {
    const st = String(s.send_time || "").trim();
    return /^([01]\d|2[0-3]):[0-5]\d$/.test(st) ? st : "08:45";
  })();
  const freq = (s.frequency === "weekly" ? "每周一 " : "每天 ") + freqTime;
  const kwText = state.keywords.length ? "关键词 " + state.keywords.length + " 个" : "尚未设置关键词，暂时收不到内容";
  const last = s.last_sent_at ? " · 上次发送 " + formatTime(s.last_sent_at) : "";
  const lastStatus = s.last_status ? " · 状态：" + s.last_status : "";
  if (!s.enabled) {
    statusEl.classList.add("warn");
    statusEl.textContent = "已暂停 · " + s.email + " · " + freq + "（开启后恢复）";
    return;
  }
  if (!s.confirmed) {
    statusEl.classList.add("warn");
    statusEl.textContent = "待确认 · 确认信已发到 " + s.email + "，点邮件里的链接后才会开始推送";
    return;
  }
  if (!s.llm_key_enc) {
    statusEl.classList.add("warn");
    statusEl.textContent = "已订阅，但缺 AI 额度 · " + s.email + "：填入 API Key 并保存后才会推送";
    return;
  }
  statusEl.classList.add("on");
  statusEl.textContent = "已生效 · " + s.email + " · " + freq + " · 每期 " + (s.max_items || 8) + " 条 · " + kwText + last + lastStatus;
}

function validEmail(value) {
  return /^[^\s@]+@[^\s@]+\.[^\s@]{2,}$/.test(value);
}

// —— 订阅者自带 AI 额度 ——
// 只在浏览器里用公钥加密，私钥仅存在于 GitHub Actions 的 Secret，库里永远只存密文。
const LLM_PRESETS = {
  deepseek: { base: "https://api.deepseek.com/v1", model: "deepseek-chat" },
  openai: { base: "https://api.openai.com/v1", model: "gpt-4o-mini" },
  moonshot: { base: "https://api.moonshot.cn/v1", model: "moonshot-v1-8k" },
  custom: { base: "", model: "" }
};

function subPublicKey() {
  return (siteConfig.subscriber && siteConfig.subscriber.publicKey) || "";
}

function b64FromBuf(buf) {
  const bytes = new Uint8Array(buf);
  let s = "";
  for (let i = 0; i < bytes.length; i += 1) s += String.fromCharCode(bytes[i]);
  return btoa(s);
}

async function encryptLlmKey(plain) {
  const pub = subPublicKey();
  if (!pub) throw new Error("站点未配置订阅公钥，无法保存 key");
  if (!window.crypto || !crypto.subtle) throw new Error("当前浏览器不支持加密上传（需 https 或 localhost 打开）");
  const der = Uint8Array.from(atob(pub), ch => ch.charCodeAt(0));
  const key = await crypto.subtle.importKey("spki", der, { name: "RSA-OAEP", hash: "SHA-256" }, false, ["encrypt"]);
  const ct = await crypto.subtle.encrypt({ name: "RSA-OAEP" }, key, new TextEncoder().encode(plain));
  return b64FromBuf(ct);
}

function randomToken() {
  if (window.crypto && crypto.getRandomValues) {
    const a = new Uint8Array(16);
    crypto.getRandomValues(a);
    return Array.from(a).map(x => x.toString(16).padStart(2, "0")).join("");
  }
  return String(Date.now()) + Math.random().toString(16).slice(2, 10);
}

function guessProvider(base) {
  const b = String(base || "").toLowerCase();
  if (!b) return "";
  if (b.indexOf("deepseek") >= 0) return "deepseek";
  if (b.indexOf("openai") >= 0) return "openai";
  if (b.indexOf("moonshot") >= 0) return "moonshot";
  return "custom";
}

function syncLlmProvider() {
  const sel = document.getElementById("subLlmProvider");
  const baseEl = document.getElementById("subLlmBase");
  const modelEl = document.getElementById("subLlmModel");
  if (!sel || !baseEl || !modelEl) return;
  const preset = LLM_PRESETS[sel.value] || { base: "", model: "" };
  if (sel.value === "custom") {
    baseEl.readOnly = false;
    modelEl.readOnly = false;
    return;
  }
  baseEl.readOnly = true;
  modelEl.readOnly = true;
  baseEl.value = preset.base;
  modelEl.value = preset.model;
}

async function saveSubscription() {
  if (!cloud) {
    showToast("云端未连接，暂时无法保存订阅", true);
    return;
  }
  const email = (document.getElementById("subEmail").value || "").trim();
  if (!validEmail(email)) {
    showToast("请填写正确的邮箱地址", true);
    document.getElementById("subEmail").focus();
    return;
  }
  const frequency = document.getElementById("subFreq").value === "weekly" ? "weekly" : "daily";
  const maxItems = Number(document.getElementById("subMax").value) || 8;
  const enabled = document.getElementById("subEnabled").checked;
  // 每天发送时间（北京时间 HH:MM）；空值/脏值都退回 08:45。后端 schedule_state 每 15 分钟轮询一次。
  const rawTime = (document.getElementById("subTime").value || "").trim();
  const sendTime = /^([01]\d|2[0-3]):[0-5]\d$/.test(rawTime) ? rawTime : "08:45";
  const provider = document.getElementById("subLlmProvider").value;
  const preset = LLM_PRESETS[provider] || { base: "", model: "" };
  const baseUrl = (document.getElementById("subLlmBase").value || "").trim() || preset.base;
  const model = (document.getElementById("subLlmModel").value || "").trim() || preset.model;
  const rawKey = (document.getElementById("subLlmKey").value || "").trim();

  const prev = state.subscription || {};
  const emailChanged = Boolean(prev.email) && prev.email !== email;
  const payload = {
    id: state.profileKey,
    email: email,
    frequency: frequency,
    max_items: maxItems,
    send_time: sendTime,
    enabled: enabled,
    updated_at: new Date().toISOString(),
    llm_base_url: baseUrl,
    llm_model: model
  };
  // 令牌：换邮箱就作废旧确认，重发确认信；退订令牌缺失也补一个
  if (emailChanged) {
    payload.confirmed = false;
    payload.confirm_sent_at = null;
    payload.confirm_token = randomToken();
  } else if (!prev.confirm_token) {
    payload.confirm_token = randomToken();
  }
  if (!prev.unsubscribe_token || emailChanged) payload.unsubscribe_token = randomToken();

  const btn = document.getElementById("subSaveBtn");
  btn.disabled = true;
  btn.textContent = "保存中…";
  try {
    if (rawKey) {
      if (rawKey.length < 12) throw new Error("API Key 看起来太短，请检查是否复制完整");
      payload.llm_key_enc = await encryptLlmKey(rawKey);
      payload.llm_key_updated_at = new Date().toISOString();
    }
    const { error } = await cloud.database.from("email_subscriptions").upsert(payload);
    if (error) throw new Error(error.message || "云端保存失败");
    state.subscription = Object.assign({}, prev, payload);
    document.getElementById("subLlmKey").value = "";
    renderSubscription();
    const hasKey = Boolean(payload.llm_key_enc || prev.llm_key_enc);
    if (!hasKey) {
      showToast("订阅已保存，但还没配 AI 额度：填入 API Key 并保存后才会推送", true);
    } else if (!state.subscription.confirmed) {
      showToast("订阅已保存，去邮箱点确认链接后才会开始推送", true);
    } else if (!state.keywords.length) {
      showToast("订阅已保存，但还没有关键词，先添加关键词才会收到论文", true);
    } else if (!state.subscription.auto_send) {
      showToast("订阅已保存。自动推送默认关闭：在「订阅与期刊管理」里打开「自动推送」后，每天 " + sendTime + " 定时发送");
    } else {
      showToast("订阅已保存，每天 " + sendTime + "（北京时间）起按关键词推送到 " + email);
    }
  } catch (err) {
    showToast("保存失败：" + (err && err.message ? err.message : "未知错误"), true);
  } finally {
    btn.disabled = false;
    btn.textContent = "保存订阅";
  }
}

async function cancelSubscription() {
  if (!cloud || !state.subscription) return;
  const btn = document.getElementById("subCancelBtn");
  btn.disabled = true;
  try {
    const { error } = await cloud.database
      .from("email_subscriptions")
      .delete()
      .eq("id", state.profileKey);
    if (error) throw new Error(error.message || "云端删除失败");
    state.subscription = null;
    document.getElementById("subEmail").value = "";
    document.getElementById("subEnabled").checked = false;
    const keyEl = document.getElementById("subLlmKey");
    if (keyEl) keyEl.value = "";
    const baseEl = document.getElementById("subLlmBase");
    if (baseEl) baseEl.value = "";
    const modelEl = document.getElementById("subLlmModel");
    if (modelEl) modelEl.value = "";
    const keyState = document.getElementById("subKeyState");
    if (keyState) {
      keyState.classList.remove("on");
      keyState.textContent = "尚未保存 API Key";
    }
    renderSubscription();
    showToast("已取消邮件订阅");
  } catch (err) {
    showToast("取消失败：" + (err && err.message ? err.message : "未知错误"), true);
  } finally {
    btn.disabled = false;
  }
}

function renderAll() {
  renderStats();
  renderCharts();
  renderRecommendations();
  renderArticles();
  renderKeywords();
  document.getElementById("profileKey").textContent = state.profileKey;
}

function renderStats() {
  const articles = state.articles;
  const tiers = { A: 0, B: 0, C: 0 };
  const evidence = {};
  articles.forEach(a => {
    const t = a.tier || "C";
    tiers[t] = (tiers[t] || 0) + 1;
    const e = a.evidence_level || "题名筛选";
    evidence[e] = (evidence[e] || 0) + 1;
  });
  const original = evidence["原文核对"] || 0;
  const obtainable = articles.filter(a => {
    const s = accessState(a);
    return s === "local" || s === "free";
  }).length;

  const items = [
    { label: "文献总数", value: articles.length },
    { label: "A 层", value: tiers.A || 0 },
    { label: "B 层", value: tiers.B || 0 },
    { label: "C 层", value: tiers.C || 0 },
    { label: "可获取全文", value: obtainable },
    { label: "原文核对", value: original, zero: original === 0 }
  ];

  document.getElementById("stats").innerHTML = items.map(i =>
    '<div class="stat-inline"><span class="stat-value' + (i.zero ? ' zero' : '') + '">' + i.value + '</span>' +
    '<span class="stat-label">' + esc(i.label) + '</span></div>'
  ).join("");
}

function barChart(containerId, values, color) {
  const el = document.getElementById(containerId);
  const max = Math.max(1, ...values.map(v => v.value));
  if (!values.length) {
    el.innerHTML = '<div class="empty-note">暂无数据</div>';
    return;
  }
  el.innerHTML = values.map(v =>
    '<div class="bar-row"><span title="' + esc(v.label) + '">' + esc(v.label) + '</span>' +
    '<div class="bar-track"><div class="bar-fill" style="width:' + (v.value / max * 100).toFixed(1) + '%;background:' + color + '"></div></div>' +
    '<span class="bar-value">' + v.value + '</span></div>'
  ).join("");
}

function donutChart(containerId, values) {
  const el = document.getElementById(containerId);
  const total = values.reduce((s, v) => s + v.value, 0);
  if (!total) {
    el.innerHTML = '<div class="empty-note">暂无数据</div>';
    return;
  }
  const r = 44;
  const c = 2 * Math.PI * r;
  const colors = { A: "#059669", B: "#2563eb", C: "#d97706" };
  let offset = 0;
  const circles = values.map(v => {
    const len = v.value / total * c;
    const circle = '<circle cx="66" cy="66" r="' + r + '" fill="none" stroke="' + (colors[v.label] || "#6b7280") +
      '" stroke-width="20" stroke-dasharray="' + len.toFixed(2) + ' ' + (c - len).toFixed(2) +
      '" stroke-dashoffset="' + (-offset).toFixed(2) + '"></circle>';
    offset += len;
    return circle;
  }).join("");
  const legend = values.map((v, i) =>
    '<div style="font-size:11px;margin-top:' + (i ? '3px' : '0') + '">' +
    '<span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:' + (colors[v.label] || "#6b7280") + ';margin-right:6px"></span>' +
    esc(v.label) + '：' + v.value + '</div>'
  ).join("");
  el.innerHTML = '<div style="display:flex;align-items:center;gap:16px;flex-wrap:wrap">' +
    '<svg viewBox="0 0 132 132" style="width:132px;height:132px">' + circles +
    '<text x="66" y="62" text-anchor="middle" font-size="20" font-weight="700" fill="#1f2937">' + total + '</text>' +
    '<text x="66" y="79" text-anchor="middle" font-size="10" fill="#6b7280">篇文献</text></svg>' +
    '<div>' + legend + '</div></div>';
}

function trendChart(containerId) {
  const el = document.getElementById(containerId);
  // 用入库日 added_at 而不是 published_date：预出版论文的期号日期常落在未来
  // （2026-12 就有 2027-03 的期号），按发布日期画会把横轴推到 2027，
  // 而 slice(-14) 取的是最后 14 个日期，等于把最近两周直接挤掉。
  const today = new Date().toISOString().slice(0, 10);
  const groups = {};
  state.articles.forEach(a => {
    let d = String(a.added_at || a.published_date || a.run_date || "").slice(0, 10);
    if (!d) return;
    if (d > today) d = today;
    groups[d] = (groups[d] || 0) + 1;
  });
  const dates = Object.keys(groups).sort().slice(-14);
  if (dates.length < 2) {
    el.innerHTML = '<div class="empty-note">导入更多日期的数据后显示趋势曲线</div>';
    return;
  }
  const width = 640, height = 180, pad = 28;
  const max = Math.max(...dates.map(d => groups[d]));
  const step = (width - pad * 2) / (dates.length - 1);
  const points = dates.map((d, i) => {
    const x = pad + i * step;
    const y = height - pad - (groups[d] / max) * (height - pad * 2);
    return [x, y];
  });
  const path = points.map((p, i) => (i ? "L" : "M") + p[0].toFixed(1) + "," + p[1].toFixed(1)).join(" ");
  const dots = points.map((p, i) => '<circle cx="' + p[0].toFixed(1) + '" cy="' + p[1].toFixed(1) + '" r="4" fill="#2563eb"><title>' + dates[i] + "：" + groups[dates[i]] + '</title></circle>').join("");
  const labels = dates.map((d, i) => '<text x="' + (pad + i * step).toFixed(1) + '" y="' + (height - 8) + '" text-anchor="middle" font-size="10" fill="#6b7280">' + esc(d.slice(5)) + '</text>').join("");
  el.innerHTML = '<svg viewBox="0 0 ' + width + ' ' + height + '">' +
    '<line x1="' + pad + '" y1="' + (height - pad) + '" x2="' + (width - pad) + '" y2="' + (height - pad) + '" stroke="#e5e7eb"/>' +
    '<path d="' + path + '" fill="none" stroke="#2563eb" stroke-width="2.5"/>' + dots + labels + '</svg>';
}

function renderCharts() {
  const tiers = { A: 0, B: 0, C: 0 };
  const evidence = {};
  const journals = {};
  state.articles.forEach(a => {
    tiers[a.tier || "C"] = (tiers[a.tier || "C"] || 0) + 1;
    const e = a.evidence_level || "题名筛选";
    evidence[e] = (evidence[e] || 0) + 1;
    const j = a.journal || "未注明";
    journals[j] = (journals[j] || 0) + 1;
  });

  donutChart("chartTier", Object.keys(tiers).map(k => ({ label: k, value: tiers[k] })));
  barChart("chartEvidence", Object.keys(evidence).map(k => ({ label: k, value: evidence[k] })).sort((a, b) => b.value - a.value), "#0f766e");
  barChart("chartJournal", Object.keys(journals).map(k => ({ label: k, value: journals[k] })).sort((a, b) => b.value - a.value).slice(0, 5), "#7c3aed");
  trendChart("chartTrend");

  const pref = buildPreference();
  const affinity = Object.keys(pref.tokens)
    .filter(k => pref.tokens[k] > 0)
    .sort((a, b) => pref.tokens[b] - pref.tokens[a])
    .slice(0, 6)
    .map(t => ({ label: t, value: Math.round(pref.tokens[t]) }));
  state.keywords.forEach(k => {
    if (!affinity.some(x => x.label === k)) affinity.push({ label: k, value: 12 });
  });
  if (affinity.length) {
    barChart("chartAffinity", affinity.slice(0, 10), "#b45309");
  } else {
    document.getElementById("chartAffinity").innerHTML =
      '<div class="empty-note">标记“关注”或输入关键词后显示兴趣画像</div>';
  }
}

function renderRecommendations() {
  const el = document.getElementById("recommendations");
  const scores = scoreArticles();
  const hasBehavior = state.events.some(e => e.event_type !== "view");
  const keywordHits = state.keywords.length
    ? state.articles.filter(a => matchedKeywords(a).length).length
    : 0;
  // 推荐区做主题去重：发文量大的刊（CBM 一周 30+ 篇）否则会把首屏占满，
  // 让人误以为库里只有混凝土。用户主动设了关键词时不干预，按相关度排即可。
  const ranked = state.articles.slice().sort((a, b) => (scores[b.article_id] || 0) - (scores[a.article_id] || 0));
  let top;
  if (state.keywords.length) {
    top = ranked.slice(0, 5);
  } else {
    const seen = new Set();
    const lead = [];
    const rest = [];
    ranked.forEach(a => {
      const key = (a._topics || [])[0] || "";
      if (key && !seen.has(key)) { seen.add(key); lead.push(a); } else { rest.push(a); }
    });
    top = lead.concat(rest).slice(0, 5);
  }
  if (!top.length) {
    el.innerHTML = '<div class="empty-note">云端暂无文献数据</div>';
    return;
  }

  let feedback = "";
  if (state.keywords.length) {
    feedback = keywordHits
      ? '<div class="keyword-feedback ok">关键词命中 ' + keywordHits + ' / ' + state.articles.length +
        ' 条文献，已按匹配度重新排序。</div>'
      : '<div class="keyword-feedback warn">关键词「' + esc(state.keywords.join("、")) + '」在当前 ' +
        state.articles.length + ' 条文献中没有匹配项，推荐顺序未变。可试英文词（如 fracture、crack），或点标签切换筛选。</div>';
  }

  const cards = top.map(a => {
    const hits = matchedKeywords(a);
    return '<div class="rec-card" data-action="detail" data-id="' + esc(a.article_id) + '" role="button" tabindex="0" title="点击查看详情">' +
      '<span class="rec-score">推荐度 ' + Math.round(scores[a.article_id] || 0) + '</span>' +
      '<h4>' + esc(a.title) + '</h4>' +
      (hits.length ? '<div class="rec-keyword">匹配：' + esc(hits.join("、")) + '</div>' : '') +
      '<div class="meta">' + esc(a.journal || "未注明期刊") + ' · ' + esc(a.tier || "C") + ' · ' +
      esc(a.evidence_level || "题名筛选") + '</div></div>';
  }).join("");

  el.innerHTML = feedback + cards;
  if (!hasBehavior && !state.keywords.length) {
    el.insertAdjacentHTML("beforeend", '<div class="empty-note">当前按分层与证据等级推荐。给文献标记“关注”或在上方输入兴趣关键词后，推荐会按你的偏好变化。</div>');
  }
}

// ── 站外检索 ────────────────────────────────────────────────
// 站点是静态页，没法在浏览器里实时查 Crossref/OpenAlex（CORS + 每页 200 条 + 请求配额）。
// 折中做法：构建时把若干「热词」的站外检索结果预生成到 search/<slug>.json，
// 用户在搜索框输入命中热词时，提示「站外还有 N 条」，只给题名级元数据与原文链接。
async function loadExternalIndex() {
  try {
    const res = await fetch(withShareCode("search/index.json?v=" + Date.now()), { cache: "no-store" });
    if (!res.ok) throw new Error("HTTP " + res.status);
    const payload = await res.json();
    state.externalIndex = Array.isArray(payload) ? payload : (payload.items || []);
  } catch (err) {
    state.externalIndex = [];
  }
}

function matchExternalTerm(query) {
  const q = String(query || "").trim().toLowerCase();
  if (q.length < 2) return null;
  for (const entry of state.externalIndex) {
    const keys = [entry.slug, entry.label].concat(entry.terms || []).map(s => String(s || "").toLowerCase());
    if (keys.indexOf(q) >= 0) return entry;
  }
  return null;
}

// 允许 ?q=UHPC&access=free&tier=A 直接落进对应筛选态，便于把某个筛选视图发给别人
function applyUrlFilters() {
  const params = new URLSearchParams(location.search);
  const map = { q: "searchInput", access: "accessFilter", tier: "tierFilter", topic: "topicFilter", evidence: "evidenceFilter" };
  Object.keys(map).forEach(key => {
    const value = params.get(key);
    const el = document.getElementById(map[key]);
    if (value && el) {
      const opt = el.tagName === "SELECT" ? Array.prototype.find.call(el.options, o => o.value === value) : true;
      if (opt) el.value = value;
    }
  });
}

async function renderExternalPanel(query) {
  const panel = document.getElementById("externalPanel");
  if (!panel) return;
  const entry = matchExternalTerm(query);
  if (!entry) {
    panel.classList.add("hidden");
    panel.innerHTML = "";
    return;
  }
  let data = state.externalCache.get(entry.slug);
  if (!data) {
    try {
      const res = await fetch(withShareCode(entry.file || ("search/" + entry.slug + ".json")), { cache: "force-cache" });
      data = res.ok ? await res.json() : { items: [] };
    } catch (err) {
      data = { items: [] };
    }
    state.externalCache.set(entry.slug, data);
  }
  const items = (data.items || []).slice(0, 12);
  panel.classList.remove("hidden");
  panel.innerHTML = '<div class="external-head"><span class="external-title">站外检索「' + esc(entry.label || entry.slug) + '」· ' +
    (data.total != null ? data.total : items.length) + ' 条</span>' +
    '<span class="external-note">预生成 ' + esc(String(data.generated_at || "").slice(0, 10)) + ' · 仅题名级元数据，未入库</span></div>' +
    (items.length
      ? '<div class="external-list">' + items.map(it => {
          const link = it.url || (it.doi ? "https://doi.org/" + it.doi : "");
          return '<div class="external-item">' +
            (link ? '<a href="' + esc(link) + '" target="_blank" rel="noopener">' + esc(it.title) + '</a>' : esc(it.title)) +
            ' <span class="badge ext">站外</span>' +
            '<div class="external-meta">' + esc(it.journal || "未注明期刊") + ' · ' + esc(String(it.published_date || "").slice(0, 10)) + '</div></div>';
        }).join("") + '</div>'
      : '<div class="external-note">这个词本期没有新的站外命中。</div>') +
    (data.total > items.length ? '<div class="external-note">仅列前 12 条，完整结果在 <code>digests/清单/检索-*</code> 下。</div>' : "");
}

// 三条互斥的获取状态：本地已存 > 可免费获取 > 需订阅；索引没覆盖到的算「未判定」。
// 老数据没有 pdf_state 字段时，退回 pdf_local / pdf_url 推断，避免整列变「未判定」。
function accessState(a) {
  if (a.pdf_local) return "local";
  if (a.pdf_state) return a.pdf_state;
  if (a.pdf_url) return "free";
  return "unknown";
}

const ACCESS_LABEL = { local: "本地已存", free: "可免费获取", paywalled: "需订阅", unknown: "未判定" };

function filteredArticles() {
  const q = (document.getElementById("searchInput").value || "").trim().toLowerCase();
  const topicEl = document.getElementById("topicFilter");
  const topic = topicEl ? topicEl.value : "";
  const tier = document.getElementById("tierFilter").value;
  const evidence = document.getElementById("evidenceFilter").value;
  const accessEl = document.getElementById("accessFilter");
  const access = accessEl ? accessEl.value : "";
  const sort = document.getElementById("sortBy").value;
  const scores = scoreArticles();

  let list = state.articles.filter(a => {
    if (topic && (a._topics || []).indexOf(topic) < 0) return false;
    if (tier && (a.tier || "C") !== tier) return false;
    if (evidence && (a.evidence_level || "题名筛选") !== evidence) return false;
    if (access && accessState(a) !== access) return false;
    if (!q) return true;
    const hay = a._searchHay || [a.title, a.authors, a.affiliations, a.abstract_en, a.abstract_zh, a.innovations, a.keywords_text, a.doi, a.journal].join(" ").toLowerCase();
    return expandKeyword(q).some(n => hay.indexOf(n) >= 0);
  });

  if (sort === "relevance") {
    list.sort((a, b) => (scores[b.article_id] || 0) - (scores[a.article_id] || 0));
  } else if (sort === "title") {
    list.sort((a, b) => String(a.title).localeCompare(String(b.title)));
  } else if (sort === "added") {
    // 「最新入库」按真正收进来的日期排序：出版商的期号日期常写成未来（预出版），
    // 用它排序会让在印论文长期压在最上面，刚抓到的论文反而看不见。
    list.sort((a, b) => {
      const ka = String(a.added_at || a.run_date || a.published_date || "");
      const kb = String(b.added_at || b.run_date || b.published_date || "");
      if (kb !== ka) return kb.localeCompare(ka);
      return String(b.published_date || "").localeCompare(String(a.published_date || ""));
    });
  } else {
    list.sort((a, b) => String(b.published_date || b.run_date || "").localeCompare(String(a.published_date || a.run_date || "")));
  }
  return list;
}

// 把当前筛选结果导出成 CSV（带 BOM，Excel 直接双击打开不乱码，并防公式注入）
function csvCell(value) {
  let s = String(value == null ? "" : value);
  if (s && /^[=+\-@\t\r]/.test(s)) s = "'" + s;
  return '"' + s.replace(/"/g, '""') + '"';
}

function bibtexKey(a) {
  const firstAuthor = String(a.authors || "Unknown").split(/[;,]/)[0].trim();
  const surname = (firstAuthor.split(/\s+/).pop() || "Ref").replace(/[^A-Za-z0-9]/g, "") || "Ref";
  const year = String(a.published_date || a.added_at || "2026").slice(0, 4).replace(/[^0-9]/g, "") || "2026";
  const word = String(a.title || "paper").toLowerCase().replace(/[^a-z0-9\s]/g, " ").trim().split(/\s+/).find(w => w.length >= 4) || "paper";
  return surname + year + word;
}

function toBibtex(a) {
  const authors = String(a.authors || "").split(/\s*;\s*/).filter(Boolean).join(" and ");
  const year = String(a.published_date || a.added_at || "").slice(0, 4);
  const lines = [
    "@article{" + bibtexKey(a) + ",",
    "  title = {" + String(a.title || "").replace(/[{}]/g, "") + "},",
    authors ? "  author = {" + authors.replace(/[{}]/g, "") + "}," : "",
    a.journal ? "  journal = {" + String(a.journal).replace(/[{}]/g, "") + "}," : "",
    year ? "  year = {" + year + "}," : "",
    a.doi ? "  doi = {" + a.doi + "}," : "",
    (a.url || a.doi) ? "  url = {" + (a.url || "https://doi.org/" + a.doi) + "}," : "",
    "}"
  ].filter(Boolean);
  return lines.join("\n");
}

function toRis(a) {
  const lines = ["TY  - JOUR"];
  if (a.title) lines.push("TI  - " + a.title);
  String(a.authors || "").split(/\s*;\s*/).filter(Boolean).forEach(au => lines.push("AU  - " + au));
  if (a.journal) lines.push("JO  - " + a.journal);
  const year = String(a.published_date || a.added_at || "").slice(0, 4);
  if (year) lines.push("PY  - " + year);
  if (a.doi) lines.push("DO  - " + a.doi);
  if (a.url || a.doi) lines.push("UR  - " + (a.url || "https://doi.org/" + a.doi));
  if (a.abstract_en) lines.push("AB  - " + a.abstract_en.replace(/[\r\n]+/g, " "));
  (Array.isArray(a.keywords) ? a.keywords : []).forEach(kw => lines.push("KW  - " + kw));
  lines.push("ER  - ");
  return lines.join("\r\n");
}

async function copyBibtex(id) {
  const a = findArticle(id);
  if (!a) return;
  const bib = toBibtex(a);
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(bib);
    } else {
      const ta = document.createElement("textarea");
      ta.value = bib;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
    }
    showToast("已复制 BibTeX 到剪贴板");
  } catch (_) {
    showToast("复制失败，请手动从控制台或导出 RIS 获取", true);
  }
}

function exportRis(singleArticle) {
  const list = singleArticle ? [singleArticle] : filteredArticles();
  if (!list.length) {
    showToast("当前筛选没有记录可导出", true);
    return;
  }
  const ris = list.map(toRis).join("\r\n\r\n") + "\r\n";
  const blob = new Blob([ris], { type: "application/x-research-info-systems;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = singleArticle
    ? bibtexKey(singleArticle) + ".ris"
    : "文献引文-" + new Date().toISOString().slice(0, 10) + "-" + list.length + "条.ris";
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  setTimeout(() => URL.revokeObjectURL(url), 1500);
  showToast("已导出 " + list.length + " 条 RIS（可导入 Zotero / EndNote）");
}

function exportCsv() {
  const list = filteredArticles();
  if (!list.length) {
    showToast("当前筛选没有记录可导出", true);
    return;
  }
  const head = ["序号", "入库日", "分层", "证据等级", "标题", "期刊", "发表日期", "DOI",
    "关键词", "中文摘要", "创新点", "获取状态", "PDF", "原文链接"];
  const rows = list.map((a, i) => [
    i + 1,
    a.added_at || "",
    a.tier || "",
    a.evidence_level || "",
    a.title || "",
    a.journal || "",
    a.published_date || "",
    a.doi || "",
    cleanKeywordsText(a.keywords, a.keywords_text),
    a.abstract_zh || "",
    Array.isArray(a.innovations) ? a.innovations.join("；") : (a.innovations || ""),
    ACCESS_LABEL[accessState(a)] || "",
    a.pdf_local ? "本地已存" : (a.pdf_url ? "有 OA 链接" : ""),
    a.url || (a.doi ? "https://doi.org/" + a.doi : ""),
  ]);
  const csv = [head].concat(rows).map(r => r.map(csvCell).join(",")).join("\r\n");
  const blob = new Blob(["\uFEFF" + csv], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = "文献清单-" + new Date().toISOString().slice(0, 10) + "-" + list.length + "条.csv";
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  setTimeout(() => URL.revokeObjectURL(url), 1500);
  showToast("已导出 " + list.length + " 条");
}

function renderArticles(resetPage) {
  const list = filteredArticles();
  const total = list.length;
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  if (resetPage || state.page > pages || state.page < 1) state.page = 1;
  const start = (state.page - 1) * PAGE_SIZE;
  const pageList = list.slice(start, start + PAGE_SIZE);

  document.getElementById("listCount").textContent = total
    ? "共 " + total + " 条 · 第 " + state.page + "/" + pages + " 页"
    : "共 0 条";
  const el = document.getElementById("articles");
  if (!list.length) {
    el.innerHTML = '<div class="empty-note">没有匹配的文献，试试调整筛选条件。</div>';
    renderPager(0, 1);
    return;
  }
  el.innerHTML = pageList.map(a => {
    const id = esc(a.article_id);
    const tier = a.tier || "C";
    const evidence = a.evidence_level || "题名筛选";
    const pubRaw = String(a.published_date || a.run_date || "");
    const todayStr = new Date().toISOString().slice(0, 10);
    const pubLabel = pubRaw && pubRaw.slice(0, 10) > todayStr ? "预出版 · " + pubRaw : pubRaw;
    const url = a.url || (a.doi ? "https://doi.org/" + esc(a.doi) : (a.pdf_url || ""));
    return '<article class="card">' +
      '<div class="card-head">' +
      '<div class="badges"><span class="badge ' + esc(tier) + '">' + esc(tier) + '</span>' +
      '<span class="badge evidence">' + esc(evidence) + '</span>' +
      (a.pdf_local ? '<span class="badge local" title="本地已存：' + esc(a.pdf_local) + '">本地已存</span>' : '') +
      (!a.pdf_local && a.pdf_state === "free" ? '<span class="badge free" title="出版社开放获取，点「打开原文」可取 PDF">可免费获取</span>' : '') +
      (!a.pdf_local && a.pdf_state === "paywalled" ? '<span class="badge paywalled" title="需机构订阅或校园网">需订阅</span>' : '') +
      '</div>' +
      '<h3>' + esc(a.title) + '</h3>' +
      '<div class="meta">' + esc(a.journal || "未注明期刊") + ' · ' + esc(a.authors || "作者未注明") + ' · ' + esc(pubLabel) + '</div>' +
      '<div class="card-actions">' +
      '<button class="btn small" type="button" data-action="toggle" data-id="' + id + '">展开详情</button>' +
      (url ? '<button class="btn small" type="button" data-action="open" data-id="' + id + '" data-url="' + esc(url) + '">打开原文</button>' : '') +
      '<button class="btn small" type="button" data-action="bibtex" data-id="' + id + '">复制 BibTeX</button>' +
      '<button class="btn small" type="button" data-action="like" data-id="' + id + '">关注</button>' +
      '<button class="btn small" type="button" data-action="dislike" data-id="' + id + '">降低推荐</button>' +
      '</div></div>' +
      '<div class="card-body hidden" id="body-' + id.replace(/[^a-zA-Z0-9_-]/g, "_") + '">' +
      bodyHtml(a) +
      '</div></article>';
  }).join("");
  renderPager(total, pages);
}

function renderPager(total, pages) {
  const el = document.getElementById("pager");
  if (!el) return;
  if (pages <= 1) {
    el.hidden = true;
    el.innerHTML = "";
    return;
  }
  const cur = state.page;
  const nums = [];
  const push = n => { if (nums.indexOf(n) < 0 && n >= 1 && n <= pages) nums.push(n); };
  push(1);
  for (let n = cur - 2; n <= cur + 2; n++) push(n);
  push(pages);
  nums.sort((a, b) => a - b);

  let html = '<button class="btn small" type="button" data-action="page" data-page="' + (cur - 1) + '"' +
    (cur <= 1 ? " disabled" : "") + '>上一页</button>';
  let prev = 0;
  nums.forEach(n => {
    if (prev && n - prev > 1) html += '<span class="pager-gap">…</span>';
    html += '<button class="btn small' + (n === cur ? " pager-current" : "") + '" type="button" data-action="page" data-page="' +
      n + '">' + n + "</button>";
    prev = n;
  });
  html += '<button class="btn small" type="button" data-action="page" data-page="' + (cur + 1) + '"' +
    (cur >= pages ? " disabled" : "") + '>下一页</button>';
  html += '<span class="pager-total">共 ' + total + ' 条 / ' + pages + ' 页</span>';
  el.innerHTML = html;
  el.hidden = false;
}

// 只渲染有内容的字段；整条都没内容时给一句说明，而不是四行「暂无」
function cleanKeywordsText(list, fallbackText) {
  const items = Array.isArray(list)
    ? list.map(x => String(x == null ? "" : x).trim()).filter(Boolean)
    : String(fallbackText || "").trim().split(/[;；]/).map(s => s.trim()).filter(Boolean);
  // 中文检索种子词只是「命中标识」，当条目还有真正的主题词时不重复展示
  const kept = items.filter(t => !(isSeedTerm(t) && items.length > 1));
  return (kept.length ? kept : items).slice(0, 8).join("; ");
}

function innoHtml(list) {
  if (Array.isArray(list)) {
    const items = list.map(x => String(x == null ? "" : x).trim()).filter(Boolean);
    if (!items.length) return "";
    return '<h4>主要创新点</h4><ul class="inno-list">' +
      items.map(t => '<li>' + esc(t) + '</li>').join("") + '</ul>';
  }
  const text = list == null ? "" : String(list).trim();
  return text ? '<h4>主要创新点</h4><p>' + esc(text) + '</p>' : "";
}

function bodyHtml(a) {
  const parts = [];
  const push = (label, value) => {
    if (value && String(value).trim()) {
      parts.push('<h4>' + label + '</h4><p>' + esc(value) + '</p>');
    }
  };
  push("作者单位", a.affiliations);
  push("英文摘要", a.abstract_en);
  push("中文摘要", a.abstract_zh);
  parts.push(innoHtml(a.innovations));
  push("适用边界", a.boundary);
  push("关键词", cleanKeywordsText(a.keywords, a.keywords_text));
  if (Array.isArray(a.hit_terms) && a.hit_terms.length) {
    push("检索命中", a.hit_terms.join("、"));
  }
  if (a.doi) {
    parts.push('<h4>DOI</h4><p><a href="https://doi.org/' + esc(a.doi) + '" target="_blank" rel="noopener">' + esc(a.doi) + '</a></p>');
  }
  if (a.pdf_local) {
    // 站点是公开静态页，不能直接读本机文件；给出路径供本地打开，不伪装成可点链接
    parts.push('<h4>本地全文</h4><p class="record-note">已下载到本机：' + esc(a.pdf_local) + '</p>');
  }
  if (!a.abstract_en && !a.abstract_zh) {
    parts.unshift('<p class="record-note">该条为出版社题录级记录，来源未开放摘要；点「打开原文」查看正文。</p>');
  }
  return parts.filter(Boolean).join("") || '<p class="record-note">该条暂无更多信息。</p>';
}

function findArticle(id) {
  return state.articleMap.get(id) || null;
}

// 支持 ?article=<article_id> 直接打开详情，便于分享单篇链接
function maybeOpenFromUrl() {
  try {
    const id = new URLSearchParams(location.search).get("article");
    if (id) openDetail(id);
  } catch (_) {
    // URL 解析失败时忽略
  }
}

async function openDetail(id) {
  const a = findArticle(id);
  if (!a) {
    showToast("未找到该文献记录", true);
    return;
  }
  await ensureChunkFor(a);
  const tier = a.tier || "C";
  const evidence = a.evidence_level || "题名筛选";
  const url = a.url || (a.doi ? "https://doi.org/" + a.doi : (a.pdf_url || ""));

  document.getElementById("detailBadges").innerHTML =
    '<span class="badge ' + esc(tier) + '">' + esc(tier) + '</span>' +
    '<span class="badge evidence">' + esc(evidence) + '</span>';
  document.getElementById("detailTitle").textContent = a.title || "未命名文献";
  document.getElementById("detailMeta").textContent = [
    a.journal || "未注明期刊",
    a.authors || "作者未注明",
    a.published_date || a.run_date || ""
  ].filter(Boolean).join(" · ");
  document.getElementById("detailBody").innerHTML = bodyHtml(a);
  document.getElementById("detailActions").innerHTML =
    (url ? '<button class="btn small primary" type="button" data-action="open" data-id="' + esc(id) + '" data-url="' + esc(url) + '">打开原文</button>' : '') +
    '<button class="btn small" type="button" data-action="bibtex" data-id="' + esc(id) + '">复制 BibTeX</button>' +
    '<button class="btn small" type="button" data-action="ris" data-id="' + esc(id) + '">导出 RIS</button>' +
    '<button class="btn small" type="button" data-action="like" data-id="' + esc(id) + '">关注</button>' +
    '<button class="btn small" type="button" data-action="dislike" data-id="' + esc(id) + '">降低推荐</button>' +
    '<button class="btn small ghost" type="button" data-action="close-detail">关闭</button>';

  const modal = document.getElementById("detailModal");
  modal.classList.remove("hidden");
  document.body.style.overflow = "hidden";
  document.getElementById("detailBody").scrollTop = 0;
}

function closeDetail() {
  const modal = document.getElementById("detailModal");
  if (!modal) return;
  modal.classList.add("hidden");
  document.body.style.overflow = "";
}

async function toggleBody(id) {
  const safe = id.replace(/[^a-zA-Z0-9_-]/g, "_");
  const el = document.getElementById("body-" + safe);
  if (!el) return;
  const opening = el.classList.contains("hidden");
  el.classList.toggle("hidden");
  if (opening) {
    const a = findArticle(id);
    if (a && !a.abstract_en && a._chunk) {
      await ensureChunkFor(a);
      el.innerHTML = bodyHtml(a);
    }
  }
}

function debounce(fn, waitMs) {
  let timer = null;
  return function () {
    const args = arguments;
    clearTimeout(timer);
    timer = setTimeout(() => fn.apply(this, args), waitMs);
  };
}

function bindEvents() {
  document.getElementById("refreshBtn").addEventListener("click", () => loadAll(true));
  const exportBtn = document.getElementById("exportBtn");
  if (exportBtn) exportBtn.addEventListener("click", exportCsv);
  const exportRisBtn = document.getElementById("exportRisBtn");
  if (exportRisBtn) exportRisBtn.addEventListener("click", () => exportRis(null));
  document.getElementById("resetProfileBtn").addEventListener("click", () => {
    const oldKey = state.profileKey;
    if (cloud) cloud.database.from("profile_keywords").delete().eq("profile_key", oldKey);
    localStorage.removeItem(keywordStorageKey());
    localStorage.removeItem(eventsStorageKey());
    localStorage.removeItem("literature_profile_key");
    state.profileKey = getProfileKey();
    state.keywords = [];
    state.events = [];
    saveLocalKeywords([]);
    saveLocalEvents([]);
    invalidateScores();
    document.getElementById("profileKey").textContent = state.profileKey;
    renderKeywords();
    loadAll(true);
  });
  document.getElementById("addKeywordBtn").addEventListener("click", addKeyword);
  document.getElementById("subSaveBtn").addEventListener("click", saveSubscription);
  document.getElementById("subCancelBtn").addEventListener("click", cancelSubscription);
  const provSel = document.getElementById("subLlmProvider");
  if (provSel) provSel.addEventListener("change", syncLlmProvider);
  document.getElementById("subEmail").addEventListener("keydown", e => {
    if (e.key === "Enter") {
      e.preventDefault();
      saveSubscription();
    }
  });
  document.getElementById("keywordInput").addEventListener("keydown", e => {
    if (e.key === "Enter") {
      e.preventDefault();
      addKeyword();
    }
  });
  applyUrlFilters();
  const searchEl = document.getElementById("searchInput");
  if (searchEl) {
    const debouncedRender = debounce(() => {
      renderArticles(true);
      renderExternalPanel(searchEl.value);
    }, 180);
    searchEl.addEventListener("input", debouncedRender);
    searchEl.addEventListener("change", () => {
      renderArticles(true);
      renderExternalPanel(searchEl.value);
    });
  }
  ["topicFilter", "tierFilter", "evidenceFilter", "accessFilter", "sortBy"].forEach(id => {
    const el = document.getElementById(id);
    if (!el) return;
    el.addEventListener("change", () => renderArticles(true));
  });

  document.addEventListener("click", async e => {
    const btn = e.target.closest("[data-action]");
    if (!btn) return;
    const action = btn.getAttribute("data-action");
    const id = btn.getAttribute("data-id");
    const keyword = btn.getAttribute("data-keyword") || "";
    if (action === "page") {
      const target = parseInt(btn.getAttribute("data-page"), 10);
      if (!isNaN(target)) {
        state.page = target;
        renderArticles();
        const panel = document.querySelector(".list-panel");
        if (panel) panel.scrollIntoView({ behavior: "smooth", block: "start" });
      }
      return;
    }
    if (action === "filter-keyword") {
      document.getElementById("searchInput").value = keyword;
      renderArticles(true);
      const panel = document.querySelector(".list-panel");
      if (panel) panel.scrollIntoView({ behavior: "smooth", block: "start" });
      return;
    }
    if (action === "remove-keyword") {
      await removeKeyword(keyword);
      return;
    }
    if (action === "detail") {
      await openDetail(id);
      return;
    }
    if (action === "close-detail") {
      closeDetail();
      return;
    }
    if (action === "toggle") {
      await toggleBody(id);
      btn.textContent = btn.textContent === "展开详情" ? "收起详情" : "展开详情";
      return;
    }
    if (action === "bibtex") {
      await copyBibtex(id);
      return;
    }
    if (action === "ris") {
      const a = findArticle(id);
      if (a) {
        await ensureChunkFor(a);
        exportRis(a);
      }
      return;
    }
    if (action === "open") {
      const url = btn.getAttribute("data-url");
      await recordEvent(id, "open");
      if (url) window.open(url, "_blank", "noopener");
      return;
    }
    if (action === "like" || action === "dislike") {
      await recordEvent(id, action === "like" ? "like" : "dislike");
    }
  });

  document.addEventListener("keydown", e => {
    if (e.key === "Escape") {
      closeDetail();
      return;
    }
    if (e.key === "Enter" && e.target && e.target.getAttribute) {
      if (e.target.getAttribute("data-action") === "detail") {
        e.preventDefault();
        openDetail(e.target.getAttribute("data-id"));
      }
    }
  });
}

// 管理页与主站在同一门禁下，跳转链接必须把 sharecode 透传过去，否则 403
function syncManageLink() {
  let code = "";
  try {
    code = new URLSearchParams(location.search).get("sharecode") || "";
  } catch (_) {
    code = "";
  }
  const href = "manage.html" + (code ? "?sharecode=" + encodeURIComponent(code) : "");
  ["manageLink", "manageSubLink"].forEach(id => {
    const link = document.getElementById(id);
    if (link) link.href = href;
  });
}

async function init() {
  bindEvents();
  syncManageLink();
  reflectSubscribeMode();
  setTimeout(() => {
    if (!state.ready) {
      setStatus("数据加载较慢，请稍候或点「立即刷新」", false);
    }
  }, 8000);
  await loadAll(false);
  if (cloud) setInterval(pollSync, 15000);
}

init();

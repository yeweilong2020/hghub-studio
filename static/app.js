(() => {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  const PANELS = ["detailDrawer", "tasksDrawer", "logsDrawer", "settingsDrawer"];

  const DOWNLOAD_STATES = [
    { id: "all", label: "全部" },
    { id: "undownloaded", label: "未下载" },
    { id: "downloaded", label: "已下载" },
    { id: "partial", label: "部分下载" },
  ];
  const FILTER_SCAN_STEP = 5;

  const state = {
    settings: null,
    categories: [],
    page: 1,
    pages: 0,
    size: 24,
    category: "all",
    query: "",
    items: [],
    total: 0,
    // 筛选：tag 单选，downloadState 见 DOWNLOAD_STATES，scanPages 是筛选模式下扫描的源站页数
    tag: "",
    downloadState: "all",
    scanPages: FILTER_SCAN_STEP,
    tagPool: {},
    scanned: 0,
    exhausted: true,
    filtered: false,
    sorted: false,
    // 全站索引：indexed=本次结果来自本地全站索引；index=索引构建状态
    indexed: false,
    index: null,
    indexTimer: null,
    selected: new Set(),
    loading: false,
    batch: null,
    auto: null,
    detail: null,
    dirPath: "",
    player: { media: null, episode: 1, hls: null, token: 0, ready: false },
    taskTimer: null,
    tasks: [],
    taskStatus: {},
    failedCount: 0,
    paused: false,
    logs: [],
    logTimer: null,
    progressTimer: null,
    lastReport: 0,
  };

  // ------------------------------------------------------------- utilities
  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtNum(value) {
    const number = Number(value);
    if (!Number.isFinite(number) || number <= 0) return "—";
    if (number >= 100000000) return (number / 100000000).toFixed(1) + "亿";
    if (number >= 10000) return (number / 10000).toFixed(1) + "万";
    return String(Math.round(number));
  }

  function fmtCount(value) {
    const number = Number(value);
    if (!Number.isFinite(number)) return "0";
    if (number >= 100000000) return (number / 100000000).toFixed(1) + "亿";
    if (number >= 10000) return (number / 10000).toFixed(1) + "万";
    return String(Math.round(number));
  }

  function fmtSize(value) {
    let number = Number(value) || 0;
    const units = ["B", "KB", "MB", "GB"];
    let index = 0;
    while (number >= 1024 && index < units.length - 1) {
      number /= 1024;
      index += 1;
    }
    return number.toFixed(index ? 1 : 0) + " " + units[index];
  }

  function toast(message) {
    const node = $("#toast");
    node.textContent = message;
    node.classList.add("show");
    clearTimeout(node._timer);
    node._timer = setTimeout(() => node.classList.remove("show"), 2600);
  }

  // 封面虚化：偏好存 localStorage，刷新后保持
  const BLUR_KEY = "hghub.blurCovers";

  function blurPref() {
    try {
      return localStorage.getItem(BLUR_KEY) === "1";
    } catch (_) {
      return false;
    }
  }

  function applyBlur(on) {
    const enabled = !!on;
    document.body.classList.toggle("blur-covers", enabled);
    const button = $("#toggleBlur");
    if (button) {
      button.classList.toggle("on", enabled);
      button.setAttribute("aria-pressed", enabled ? "true" : "false");
      button.textContent = enabled ? "封面已虚化" : "封面虚化";
      button.title = enabled
        ? "已打码，鼠标移到封面上可临时看清；再点一次恢复清晰"
        : "列表与详情封面打码，鼠标移到封面上可临时看清";
    }
  }

  async function api(path, options = {}) {
    const response = await fetch(path, options);
    let data = null;
    try {
      data = await response.json();
    } catch (_) {
      data = null;
    }
    if (!response.ok) {
      const error = new Error((data && data.error) || `请求失败（${response.status}）`);
      error.code = data && data.code;
      throw error;
    }
    return data;
  }

  function postJson(path, payload) {
    return api(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  }

  // hls.js 只有播放器用得到（400KB+），改为点播放时再动态加载，首屏不再被它拖慢
  let hlsPromise = null;
  function ensureHls() {
    if (window.Hls) return Promise.resolve(window.Hls);
    if (!hlsPromise) {
      hlsPromise = new Promise((resolve, reject) => {
        const script = document.createElement("script");
        script.src = window.HLS_SRC || "static/vendor/hls.min.js";
        script.onload = () => (window.Hls ? resolve(window.Hls) : reject(new Error("播放组件加载失败")));
        script.onerror = () => {
          hlsPromise = null;
          reject(new Error("播放组件加载失败（缺 static/vendor/hls.min.js）"));
        };
        document.head.appendChild(script);
      });
    }
    return hlsPromise;
  }

  function coverOf(item) {
    return item && item.cover && item.cover.url ? item.cover.url : "";
  }

  function statsLine(item) {
    const stats = item.stats || {};
    const parts = [];
    if (stats.plays) parts.push(fmtNum(stats.plays) + " 播放");
    if (stats.likes) parts.push(fmtNum(stats.likes) + " 赞");
    if (!parts.length && item.episode_count) parts.push(item.episode_count + " 集");
    return parts.join(" · ");
  }

  // --------------------------------------------------------------- panels
  function openPanel(id) {
    PANELS.forEach((panel) => {
      if (panel !== id) $("#" + panel).classList.remove("open");
    });
    $("#" + id).classList.add("open");
    $("#overlay").classList.remove("hidden");
    requestAnimationFrame(() => $("#overlay").classList.add("show"));
  }

  function closePanels() {
    PANELS.forEach((panel) => $("#" + panel).classList.remove("open"));
    $("#overlay").classList.remove("show");
    stopLogAuto();
    setTimeout(() => {
      if (!$(".drawer.open") && !$("#playerModal").classList.contains("open")) {
        $("#overlay").classList.add("hidden");
      }
    }, 220);
  }

  // --------------------------------------------------------------- auth ui
  function applyAuth() {
    const authorized = !!(state.settings && state.settings.authorized);
    const chip = $("#authChip");
    chip.textContent = authorized ? "下载已解锁" : "下载未解锁";
    chip.className = "chip " + (authorized ? "ok" : "muted");
    $("#authBanner").classList.toggle("hidden", authorized);
    const status = $("#authStatus");
    if (status) {
      status.textContent = authorized
        ? "已解锁" + (state.settings?.terms_accepted_at ? " · " + state.settings.terms_accepted_at : "")
        : "未解锁，点击页面顶部横幅一键解锁";
    }
    $("#mediaRootHint").textContent = "媒体根目录：" + (state.settings?.media_root || "/media");
  }

  async function confirmTerms() {
    const button = $("#confirmTerms");
    button.disabled = true;
    try {
      const stamp = new Date().toISOString().slice(0, 19).replace("T", " ");
      state.settings = await postJson("/api/settings", {
        terms_accepted: true,
        terms_accepted_at: stamp,
      });
      applyAuth();
      toast("下载已解锁");
    } catch (error) {
      toast(error.message || "解锁失败");
    } finally {
      button.disabled = false;
    }
  }

  // ------------------------------------------------------ library 状态标记
  function libBadges(item) {
    const lib = item.library || {};
    const done = Number(lib.downloaded || 0);
    const total = Number(lib.total || item.episode_count || 0);
    const watched = Number(lib.watched || 0);
    const out = [];
    if (done > 0) {
      out.push(lib.complete
        ? '<span class="lib-badge dl full">已下载</span>'
        : `<span class="lib-badge dl">已下 ${done}/${total || "?"}</span>`);
    }
    if (watched > 0) out.push(`<span class="lib-badge watch">看到第 ${watched} 集</span>`);
    return out.join("");
  }

  function episodeDownloaded(media, episode) {
    if (!media) return false;
    const list = media.episodes || [];
    const found = list.find((entry) => Number(entry.episode) === Number(episode));
    if (found) return !!found.downloaded;
    const lib = media.library || {};
    return (lib.episodes || []).some((value) => Number(value) === Number(episode));
  }

  async function refreshMarks(mediaIds) {
    const ids = Array.from(new Set((mediaIds || []).map(String)));
    if (!ids.length) return;
    const payload = [];
    ids.forEach((id) => {
      const item = state.items.find((entry) => String(entry.id) === id);
      let title = item?.title;
      if (!title && state.detail && String(state.detail.id) === id) title = state.detail.title;
      if (title) payload.push({ id, title, total: item?.episode_count || 0 });
    });
    if (!payload.length) return;
    try {
      const data = await postJson("/api/library/status", { items: payload });
      const map = data.items || {};
      Object.entries(map).forEach(([id, status]) => {
        const item = state.items.find((entry) => String(entry.id) === id);
        if (item) item.library = { ...(item.library || {}), ...status };
        if (state.detail && String(state.detail.id) === id) {
          const doneSet = new Set((status.episodes || []).map(Number));
          (state.detail.episodes || []).forEach((episode) => {
            episode.downloaded = doneSet.has(Number(episode.episode));
          });
          state.detail.library = { ...(state.detail.library || {}), ...status };
          if ($("#detailDrawer").classList.contains("open")) renderDetail(state.detail);
        }
        if (state.player.media && String(state.player.media.id) === id) {
          const doneSet = new Set((status.episodes || []).map(Number));
          (state.player.media.episodes || []).forEach((episode) => {
            episode.downloaded = doneSet.has(Number(episode.episode));
          });
        }
      });
      renderGrid();
      updatePlayerDownload();
      renderEpisodeMarks();
    } catch (_) {
      /* 标记刷新失败不影响主流程 */
    }
  }

  // 后端补索引是异步的：首屏先出内容，几秒后再静默刷新一次「已下载」标记
  let markTimer = null;
  function scheduleMarkRefresh(delay = 3500) {
    clearTimeout(markTimer);
    markTimer = setTimeout(() => {
      const ids = state.items.map((item) => item.id);
      if (ids.length) refreshMarks(ids);
    }, delay);
  }

  // -------------------------------------------------------------- catalog
  function renderCategories() {
    const box = $("#categories");
    box.innerHTML = state.categories.map((item) => (
      `<button class="chip-btn ${item.id === state.category ? "active" : ""}" data-category="${escapeHtml(item.id)}">${escapeHtml(item.label)}</button>`
    )).join("");
  }

  // ---- 标签筛选 / 下载状态筛选 -------------------------------------------
  function filtersActive() {
    return !!state.tag || state.downloadState !== "all";
  }

  // 「未下载优先」开启时，无筛选也走扫描视图（后端统一排序后再分页）
  function sortedMode() {
    return !!(state.settings && state.settings.undownloaded_first);
  }

  function scanMode() {
    return filtersActive() || sortedMode();
  }

  function mergeTagPool(items) {
    (items || []).forEach((item) => {
      (item.tags || []).forEach((raw) => {
        const tag = String(raw || "").trim();
        if (!tag) return;
        state.tagPool[tag] = (state.tagPool[tag] || 0) + 1;
      });
    });
  }

  function renderTagChips() {
    const box = $("#tagChips");
    if (!box) return;
    const pool = Object.entries(state.tagPool)
      .filter(([, count]) => count > 0)
      .sort((a, b) => (b[1] - a[1]) || a[0].localeCompare(b[0], "zh"));
    if (state.tag && !(state.tag in state.tagPool)) pool.unshift([state.tag, 0]);
    const shown = pool.slice(0, 14);
    if (!shown.length) {
      box.innerHTML = '<span class="filter-placeholder">当前结果里没有标签</span>';
      return;
    }
    box.innerHTML = shown.map(([tag, count]) => (
      `<button class="chip-btn ${tag === state.tag ? "active" : ""}" data-tag="${escapeHtml(tag)}"
        title="只看标签「${escapeHtml(tag)}」的作品${count ? "（" + count + "）" : ""}">${escapeHtml(tag)}
        <i>${count || ""}</i></button>`
    )).join("");
  }

  function renderStateChips() {
    const box = $("#stateChips");
    if (!box) return;
    box.innerHTML = DOWNLOAD_STATES.map((item) => (
      `<button class="chip-btn ${item.id === state.downloadState ? "active" : ""}"
        data-state="${item.id}">${item.label}</button>`
    )).join("");
  }

  function updateFilterNote() {
    const note = $("#filterNote");
    const clear = $("#clearFilters");
    const active = filtersActive();
    if (clear) clear.classList.toggle("hidden", !active);
    if (!note) return;

    // 全站索引可用时，不再说「已扫 N 部」，直接给真实全量口径
    const index = state.index || null;
    const indexNote = index && index.ready
      ? `全站索引 ${fmtNum(index.items)} 部${index.building ? " · 更新中" : ""}`
      : (index && index.building
        ? `正在建立全站索引${index.progress && index.progress.pages ? `（${index.progress.page}/${index.progress.pages} 页）` : "…"}`
        : "");

    if (!active) {
      if (state.sorted && (state.indexed || state.scanned)) {
        note.textContent = state.indexed
          ? `未下载优先 · ${indexNote || `共 ${state.total} 部`}`
          : `未下载优先 · 已扫 ${state.scanned} 部${state.exhausted ? "，源站已扫完" : "，源站还有更多"}`;
        note.classList.remove("hidden");
      } else {
        note.classList.add("hidden");
        note.textContent = "";
      }
      return;
    }
    const parts = [];
    if (state.tag) parts.push(`标签「${state.tag}」`);
    const stateLabel = (DOWNLOAD_STATES.find((item) => item.id === state.downloadState) || {}).label;
    if (state.downloadState !== "all") parts.push(stateLabel);
    let text = `筛选：${parts.join(" + ")} · 命中 ${state.total} 部`;
    if (state.indexed) {
      if (indexNote) text += `（${indexNote}）`;
    } else if (state.filtered && state.scanned) {
      text += `（已扫 ${state.scanned} 部${state.exhausted ? "，源站已扫完" : "，源站还有更多"}）`;
      if (!state.exhausted && state.page >= state.pages) {
        text += " · 点下方「再扫 5 页」继续找";
      }
    }
    note.textContent = text;
    note.classList.remove("hidden");
  }

  function clearFilters() {
    state.tag = "";
    state.downloadState = "all";
    state.scanPages = FILTER_SCAN_STEP;
    renderTagChips();
    renderStateChips();
    loadCatalog(true);
  }

  function renderSkeletons() {
    const grid = $("#grid");
    grid.innerHTML = Array.from({ length: 12 }).map(() => (
      `<div class="skeleton"><div class="sk-cover"></div><div class="sk-line"></div><div class="sk-line short"></div></div>`
    )).join("");
  }

  // 封面加载失败：自动退避重试两次，再失败才出占位块。
  // 以前是 onerror 直接把图藏掉、什么都不做，所以源站偶尔超时一次，
  // 这张封面在本次页面生命周期里就永远是空白，只能整页刷新。
  function hideCover(img) {
    img.style.display = "none";
    const holder = img.parentElement && img.parentElement.querySelector(".placeholder");
    if (holder) holder.style.display = "grid";
  }

  function coverError(img) {
    const base = img.dataset.src || img.getAttribute("src") || "";
    const tries = Number(img.dataset.tries || 0);
    if (!base || tries >= 2) {
      hideCover(img);
      return;
    }
    img.dataset.tries = String(tries + 1);
    setTimeout(() => {
      if (!img.isConnected) return;
      const sep = base.includes("?") ? "&" : "?";
      img.src = `${base}${sep}_r=${tries + 1}&_t=${Date.now()}`;
    }, 400 * Math.pow(3, tries));
  }
  window.coverError = coverError;

  function cardHtml(item) {
    const cover = coverOf(item);
    const selected = state.selected.has(item.id);
    const tags = (item.tags || []).slice(0, 2)
      .map((tag) => `<span class="tag">${escapeHtml(tag)}</span>`).join("");
    const rank = item.rank ? `<span class="card-rank">#${escapeHtml(item.rank)}</span>` : "";
    const img = cover
      ? `<img loading="lazy" decoding="async" src="${escapeHtml(cover)}" data-src="${escapeHtml(cover)}" alt="" onerror="coverError(this)">`
      : "";
    const lib = item.library || {};
    const fullBadge = lib.complete ? '<span class="card-done">✓ 已下载</span>' : "";
    return `
      <article class="card ${selected ? "selected" : ""}" data-id="${escapeHtml(item.id)}">
        <div class="card-cover" data-action="detail">
          <div class="placeholder" style="${cover ? "display:none" : ""}">▶</div>
          ${img}
          ${rank}
          ${fullBadge}
          <div class="card-check" data-action="select">${selected ? "✓" : ""}</div>
          <div class="card-overlay">
            <button class="play-fab" data-action="play" title="播放">▶</button>
            <button class="quick-dl" data-action="download">下载</button>
          </div>
        </div>
        <div class="card-body">
          <h3 class="card-title" title="${escapeHtml(item.title)}">${escapeHtml(item.title)}</h3>
          <div class="card-meta">
            <span>${item.episode_count || "?"} 集</span>
            ${item.score ? '<span class="dot"></span><span>' + escapeHtml(item.score) + " 分</span>" : ""}
            ${statsLine(item) ? '<span class="dot"></span><span>' + escapeHtml(statsLine(item)) + "</span>" : ""}
          </div>
          <div class="tagline">${libBadges(item)}${tags}</div>
        </div>
      </article>`;
  }

  // ---------------------------------------------------------------- pager
  // 页码条：只展示首尾 + 当前页附近，太长就折成省略号
  function pageNumbers(current, total) {
    if (total <= 1) return [];
    if (total <= 7) return Array.from({ length: total }, (_, index) => index + 1);
    const wanted = new Set([1, total, current - 1, current, current + 1]);
    if (current <= 3) [2, 3, 4].forEach((n) => wanted.add(n));
    if (current >= total - 2) [total - 1, total - 2, total - 3].forEach((n) => wanted.add(n));
    const ordered = [...wanted].filter((n) => n >= 1 && n <= total).sort((a, b) => a - b);
    const out = [];
    ordered.forEach((n, index) => {
      if (index && n - ordered[index - 1] > 1) out.push("gap");
      out.push(n);
    });
    return out;
  }

  function renderPager() {
    const pager = $("#pager");
    if (!pager) return;
    const pages = Number(state.pages) || 0;
    const page = Math.max(1, Number(state.page) || 1);
    // 全站索引模式下已经覆盖源站全部作品，「再扫 5 页」没有意义
    const canScanMore = !state.indexed && scanMode() && !state.exhausted && page >= pages;

    pager.classList.toggle("hidden", pages <= 1);
    const nums = $("#pagerNums");
    if (nums) {
      nums.innerHTML = pages > 1
        ? pageNumbers(page, pages).map((entry) => (
          entry === "gap"
            ? '<span class="pager-gap">…</span>'
            : `<button type="button" class="pager-num${entry === page ? " is-active" : ""}"`
              + ` data-page="${entry}"${entry === page ? ' aria-current="page"' : ""}>${entry}</button>`
        )).join("")
        : "";
    }
    const prev = $("#prevPage");
    const next = $("#nextPage");
    if (prev) prev.disabled = page <= 1;
    if (next) next.disabled = page >= pages;

    const scan = $("#scanMore");
    if (scan) {
      scan.classList.toggle("hidden", !canScanMore);
      scan.textContent = `再扫 ${FILTER_SCAN_STEP} 页继续找`;
    }

    const hint = $("#pagerHint");
    if (!hint) return;
    if (canScanMore) {
      hint.textContent = `已扫前 ${state.scanned} 部，源站还有更多`;
    } else if (pages > 1) {
      hint.textContent = `第 ${page} / ${pages} 页 · 共 ${fmtNum(state.total)} 部`;
    } else if (state.items.length) {
      hint.textContent = filtersActive()
        ? `筛选命中 ${state.total} 部，已覆盖全站`
        : (state.sorted ? `未下载优先 · 共 ${state.total} 部` : "已经到底了");
    } else {
      hint.textContent = "";
    }
  }

  function renderGrid() {
    $("#grid").innerHTML = state.items.map(cardHtml).join("");
    $("#gridEmpty").classList.add("hidden");
    $("#gridError").classList.add("hidden");
    if (!state.items.length) $("#gridEmpty").classList.remove("hidden");
    $("#statLoaded").textContent = state.items.length;
    $("#statTotal").textContent = state.total ? fmtNum(state.total) : "—";
    renderPager();
  }

  function scrollToGrid() {
    const grid = $("#grid");
    if (!grid) return;
    // 用相对位置算，避免被粘性顶栏挡住第一行
    const top = grid.getBoundingClientRect().top + window.scrollY - 76;
    window.scrollTo({ top: Math.max(0, top), behavior: "smooth" });
  }

  function gotoPage(target) {
    if (state.loading) return;
    const pages = Number(state.pages) || 0;
    const wanted = Number(target) || 1;
    const next = Math.max(1, pages ? Math.min(wanted, pages) : wanted);
    if (next === state.page && state.items.length) return;
    state.page = next;
    loadCatalog(false);
  }

  // 全站索引在后台构建时，每 3 秒问一次进度；建完自动重拉当前页，
  // 用户不用手动刷新就能看到「从 240 部变成全站 9600 部」。
  function scheduleIndexPoll() {
    clearTimeout(state.indexTimer);
    const index = state.index;
    if (!index || !index.building) return;
    state.indexTimer = setTimeout(async () => {
      try {
        const params = new URLSearchParams({ category: state.category || "all" });
        const status = await api("/api/catalog/index?" + params.toString());
        state.index = status;
        if (status.building) {
          updateFilterNote();
          scheduleIndexPoll();
          return;
        }
        if (!state.loading) loadCatalog(false);
      } catch (error) {
        scheduleIndexPoll();
      }
    }, 3000);
  }

  async function loadCatalog(reset = false) {
    if (state.loading) return;
    state.loading = true;
    if (reset) {
      state.page = 1;
      state.selected.clear();
      state.tagPool = {};
      updateSelectionBar();
      renderTagChips();
      // 有旧内容就留着（半透明），等新数据到了直接替换，避免"清空→转圈→重画"的闪烁
      const keepOld = state.items.length > 0;
      state.items = [];
      if (keepOld) $("#grid").classList.add("is-loading");
      else renderSkeletons();
      $("#gridError").classList.add("hidden");
    } else if (state.items.length) {
      // 翻页同样留旧内容压暗，数据回来一次性替换
      $("#grid").classList.add("is-loading");
      $("#gridError").classList.add("hidden");
    }
    const scan = $("#scanMore");
    if (scan) scan.classList.add("hidden");
    const params = new URLSearchParams({
      page: state.page,
      size: state.size,
      category: state.category,
    });
    if (state.query) params.set("q", state.query);
    if (state.tag) params.set("tag", state.tag);
    if (state.downloadState !== "all") params.set("state", state.downloadState);
    if (scanMode()) params.set("scan", state.scanPages);
    try {
      const data = await api("/api/catalog?" + params.toString());
      const incoming = data.items || [];
      // 翻页是「替换」，不再是「加载更多」式的追加
      state.items = incoming;
      state.page = data.page || state.page;
      state.pages = data.pages || 0;
      state.total = Number.isFinite(data.total) ? data.total : state.total;
      state.filtered = !!data.filtered;
      state.sorted = !!data.sorted;
      state.scanned = Number(data.scanned || 0);
      state.exhausted = data.exhausted !== false;
      state.indexed = !!data.indexed;
      state.index = data.index || null;
      if (Array.isArray(data.tags) && data.tags.length) {
        // 筛选模式下服务端会给当前扫描范围的标签分布，用它覆盖本地累计
        state.tagPool = {};
        data.tags.forEach((entry) => {
          if (entry && entry.tag) state.tagPool[entry.tag] = Number(entry.count || 0);
        });
      } else if (!data.filtered) {
        mergeTagPool(incoming);
      }
      renderGrid();
      renderTagChips();
      updateFilterNote();
      scheduleIndexPoll();
      $("#heroSub").textContent = state.query
        ? `“${state.query}” 的搜索结果，共 ${state.total || incoming.length} 部`
        : (state.indexed
          ? `全站 ${fmtNum(state.index ? state.index.items : state.total)} 部${filtersActive() ? `，筛选命中 ${state.total} 部` : "，未下载优先"}`
          : (filtersActive()
            ? `筛选结果 ${state.total} 部${state.scanned ? `（已扫 ${state.scanned} 部）` : ""}`
            : (state.sorted && state.scanned
              ? `未下载优先 · 已扫 ${state.scanned} 部，新内容自动靠前`
              : "从配置的源读取目录，支持搜索、在线播放与按集下载。")));
      if (reset) scheduleMarkRefresh();
      else scrollToGrid();
    } catch (error) {
      $("#grid").classList.remove("is-loading");
      $("#grid").innerHTML = "";
      $("#gridErrorText").textContent = error.message || "请检查源地址或网络";
      $("#gridError").classList.remove("hidden");
      const scan = $("#scanMore");
      if (scan) scan.classList.add("hidden");
    } finally {
      state.loading = false;
      $("#grid").classList.remove("is-loading");
    }
  }

  // ------------------------------------------------------------ selection
  function updateSelectionBar() {
    const count = state.selected.size;
    $("#selCount").textContent = count;
    $("#statSelected").textContent = count;
    $("#selectionBar").classList.toggle("hidden", count === 0);
    $$(".card").forEach((card) => {
      const on = state.selected.has(card.dataset.id);
      card.classList.toggle("selected", on);
      const check = $(".card-check", card);
      if (check) check.textContent = on ? "✓" : "";
    });
  }

  function toggleSelect(id) {
    if (state.selected.has(id)) state.selected.delete(id);
    else state.selected.add(id);
    updateSelectionBar();
  }

  // --------------------------------------------------------------- detail
  // 悬停即预热详情：点开时后端详情缓存已热，不再干等源站
  const detailPrefetched = new Set();
  function prefetchDetail(id) {
    if (!id || detailPrefetched.has(id)) return;
    detailPrefetched.add(id);
    fetch("/api/media/" + encodeURIComponent(id))
      .then((response) => { if (!response.ok) detailPrefetched.delete(id); })
      .catch(() => detailPrefetched.delete(id));
  }

  async function openDetail(id) {
    openPanel("detailDrawer");
    $("#detailTitle").textContent = "作品详情";
    $("#detailSub").textContent = "";
    $("#detailBody").innerHTML = '<div class="detail-loading">加载中…</div>';
    try {
      const detail = await api("/api/media/" + encodeURIComponent(id));
      state.detail = detail;
      renderDetail(detail);
    } catch (error) {
      $("#detailBody").innerHTML = `<div class="empty"><h3>详情加载失败</h3><p>${escapeHtml(error.message)}</p></div>`;
    }
  }

  function episodesHtml(episodes, options = {}) {
    const compact = !!options.compact;
    return episodes.map((ep) => {
      const number = Number(ep.episode);
      const downloaded = !!ep.downloaded;
      const watched = !!ep.watched || Number(ep.position) > 5;
      const cls = [
        "ep",
        downloaded ? "downloaded" : "",
        watched ? "watched" : "",
      ].filter(Boolean).join(" ");
      const inner = compact
        ? `<b>${number}</b>${downloaded ? '<i class="ep-tick">✓</i>' : ""}`
        : `<b>第 ${number} 集</b>
           <span>${ep.duration ? Math.round(ep.duration / 60) + " 分钟" : "—"}</span>
           ${downloaded ? '<span class="ep-flag">已下</span>' : ""}
           ${downloaded ? "" : `<span class="ep-dl" data-action="download-ep" data-ep="${number}" title="下载这一集">↓</span>`}`;
      return `<button class="${cls}" data-ep="${number}" title="${escapeHtml(ep.title || "")}">${inner}</button>`;
    }).join("");
  }

  function renderDetail(detail) {
    $("#detailTitle").textContent = "作品详情";
    $("#detailSub").textContent = [detail.content_type, detail.author?.name, detail.created_at]
      .filter(Boolean).join(" · ");

    const cover = coverOf(detail);
    const tags = (detail.tags || []).map((tag) => `<span class="tag">${escapeHtml(tag)}</span>`).join("");
    const stats = detail.stats || {};
    const statsHtml = [
      ["播放", stats.plays],
      ["点赞", stats.likes],
      ["收藏", stats.favorites],
      ["评论", stats.comments],
    ].filter(([, value]) => value)
      .map(([label, value]) => `<span>${label} <b>${fmtNum(value)}</b></span>`).join("");

    const episodes = detail.episodes || [];
    const lib = detail.library || {};
    const doneCount = Number(lib.downloaded || 0);
    const missing = episodes.filter((ep) => !ep.downloaded).length;
    const watched = Number(lib.watched || 0);
    const resumeEp = watched > 0 ? watched : (episodes[0]?.episode || 1);

    $("#detailBody").innerHTML = `
      <div class="detail-top">
        ${cover ? `<img class="detail-cover" src="${escapeHtml(cover)}" data-src="${escapeHtml(cover)}" alt="" onerror="coverError(this)">` : '<div class="detail-cover"></div>'}
        <div class="detail-info">
          <h3>${escapeHtml(detail.title)}</h3>
          <div class="detail-tags">${tags}</div>
          <div class="detail-stats">${statsHtml || "<span>暂无统计</span>"}</div>
          <div class="detail-stats" style="margin-top:8px">
            <span>共 <b>${episodes.length}</b> 集</span>
            <span>${detail.finished ? "已完结" : "连载中"}</span>
            ${doneCount ? `<span>已下载 <b>${doneCount}</b> 集</span>` : ""}
            ${watched ? `<span>看到第 <b>${watched}</b> 集</span>` : ""}
            ${detail.score ? `<span>评分 <b>${escapeHtml(detail.score)}</b></span>` : ""}
          </div>
        </div>
      </div>
      ${detail.description ? `<div class="detail-desc">${escapeHtml(detail.description)}</div>` : ""}
      <div class="detail-actions">
        <button class="primary" id="playFirst">▶ ${watched ? "继续看第 " + resumeEp + " 集" : "播放第一集"}</button>
        <button class="ghost" id="downloadWhole" ${missing ? "" : "disabled"}>
          ${missing ? `下载未下载（${missing} 集）` : "已全部下载"}
        </button>
      </div>
      <div class="section-title">
        <h4>选集</h4>
        <span class="hint">${episodes.length} 集 · 已下载 ${doneCount}</span>
      </div>
      <div class="episode-grid" id="episodeGrid">${episodesHtml(episodes) || '<div class="hint">暂无分集信息</div>'}</div>
    `;

    $("#playFirst").onclick = () => {
      if (episodes.length) playEpisode(detail, Number(resumeEp), { resume: true });
    };
    $("#downloadWhole").onclick = () => {
      const targets = episodes.filter((ep) => !ep.downloaded).map((ep) => Number(ep.episode));
      if (!targets.length) {
        toast("这部作品已经全部下载过了");
        return;
      }
      requestDownload(detail.id, targets);
    };
    renderEpisodeMarks();
  }

  function renderEpisodeMarks() {
    const media = state.player.media;
    if (!media || !$("#vpSheetGrid")) return;
    const episodes = media.episodes || [];
    $("#vpSheetGrid").innerHTML = episodesHtml(episodes, { compact: false }) || '<div class="hint">暂无分集</div>';
    $("#vpSheetHint").textContent = `${episodes.length} 集` + (
      state.player.episode ? ` · 正在看第 ${state.player.episode} 集` : ""
    );
    $$("#vpSheetGrid .ep").forEach((node) => {
      node.classList.toggle("playing", Number(node.dataset.ep) === Number(state.player.episode));
    });
    $$("#episodeGrid .ep").forEach((node) => {
      node.classList.toggle("playing", Number(node.dataset.ep) === Number(state.player.episode));
    });
  }

  // --------------------------------------------------------------- player
  function openPlayerShell() {
    $("#playerModal").classList.add("open");
    $("#overlay").classList.remove("hidden");
    $("#overlay").classList.add("show");
  }

  function closePlayer() {
    reportProgress(true);
    const video = $("#player");
    video.pause();
    video.removeAttribute("src");
    video.load();
    if (state.player.hls) {
      state.player.hls.destroy();
      state.player.hls = null;
    }
    state.player.ready = false;
    clearInterval(state.progressTimer);
    state.progressTimer = null;
    $("#playerModal").classList.remove("open");
    $("#vpSheet").classList.remove("open");
    if (!$(".drawer.open")) $("#overlay").classList.add("hidden");
  }

  async function playFromCard(item) {
    try {
      const detail = await api("/api/media/" + encodeURIComponent(item.id));
      state.detail = detail;
      const resume = Number(detail.library?.watched || 0);
      playEpisode(detail, resume > 0 ? resume : 1, { resume: true });
    } catch (error) {
      toast(error.message || "打开失败");
    }
  }

  async function playEpisode(media, episode, options = {}) {
    state.player.media = media;
    state.player.episode = Number(episode);
    state.player.ready = false;
    const token = ++state.player.token;
    const video = $("#player");
    video.poster = coverOf(media) || "";
    $("#playerTitle").textContent = media.title || "播放";
    $("#playerSub").textContent = `第 ${episode} 集` + (
      media.episode_count ? ` / 共 ${media.episode_count} 集` : ""
    );
    openPlayerShell();
    $("#playerLoading").classList.remove("hidden");
    $("#playerLoading").textContent = "正在解析播放地址…";
    $("#playerStatus").textContent = "—";
    updatePlayerNav();
    updatePlayerDownload();
    renderEpisodeMarks();

    if (state.player.hls) {
      state.player.hls.destroy();
      state.player.hls = null;
    }
    video.removeAttribute("src");
    video.load();

    try {
      const info = await api(`/api/play/${encodeURIComponent(media.id)}/${state.player.episode}`);
      if (token !== state.player.token) return;
      $("#playerLoading").classList.add("hidden");
      $("#playerStatus").textContent = [
        info.codec === "hevc" ? "HEVC" : "H.264",
        info.duration ? Math.round(info.duration / 60) + " 分钟" : "",
      ].filter(Boolean).join(" · ");

      const startPlayback = () => {
        state.player.ready = true;
        video.play().catch(() => {});
        startProgressTimer();
        if (options.resume) seekToSaved();
      };

      if (info.format === "mp4") {
        video.src = info.url;
        startPlayback();
      } else {
        let HlsLib = null;
        try {
          HlsLib = await ensureHls();
        } catch (_) {
          HlsLib = null;
        }
        if (token !== state.player.token) return;
        if (HlsLib && HlsLib.isSupported()) {
          const hls = new HlsLib({ maxBufferLength: 40, backBufferLength: 30 });
          state.player.hls = hls;
          let recoveries = 0;
          hls.loadSource(info.url);
          hls.attachMedia(video);
          hls.on(HlsLib.Events.MANIFEST_PARSED, () => {
            if (token === state.player.token) startPlayback();
          });
          hls.on(HlsLib.Events.ERROR, (_event, data) => {
            if (!data.fatal) return;
            if (recoveries < 2 && data.type === HlsLib.ErrorTypes.NETWORK_ERROR) {
              recoveries += 1;
              hls.startLoad();
            } else if (recoveries < 2 && data.type === HlsLib.ErrorTypes.MEDIA_ERROR) {
              recoveries += 1;
              hls.recoverMediaError();
            } else {
              $("#playerStatus").textContent = "播放失败：" + (data.details || "未知错误");
              hls.destroy();
            }
          });
        } else if (video.canPlayType("application/vnd.apple.mpegurl")) {
          video.src = info.url;
          startPlayback();
        } else {
          $("#playerStatus").textContent = HlsLib
            ? "当前浏览器不支持 HLS 播放"
            : "播放组件未加载（缺 static/vendor/hls.min.js），请检查镜像是否完整";
        }
      }
    } catch (error) {
      if (token !== state.player.token) return;
      $("#playerLoading").textContent = "解析失败：" + error.message;
    }
  }

  function seekToSaved() {
    const media = state.player.media;
    const episode = Number(state.player.episode);
    const entry = (media.episodes || []).find((item) => Number(item.episode) === episode);
    const position = Number(entry?.position || 0);
    if (position > 5) {
      const video = $("#player");
      try {
        video.currentTime = position;
        showTip(`从 ${Math.floor(position / 60)}:${String(Math.floor(position % 60)).padStart(2, "0")} 继续`);
      } catch (_) {
        /* 元数据没就绪时忽略 */
      }
    }
  }

  function showTip(text) {
    const tip = $("#vpToast");
    if (!tip) return;
    tip.textContent = text;
    tip.classList.remove("hidden");
    clearTimeout(tip._timer);
    tip._timer = setTimeout(() => tip.classList.add("hidden"), 1800);
  }

  function updatePlayerNav() {
    const episodes = state.player.media?.episodes || [];
    const index = episodes.findIndex((item) => Number(item.episode) === Number(state.player.episode));
    $("#prevEp").disabled = index <= 0;
    $("#nextEp").disabled = index < 0 || index >= episodes.length - 1;
  }

  function switchEpisode(offset) {
    const episodes = state.player.media?.episodes || [];
    if (!episodes.length) return;
    const index = episodes.findIndex((item) => Number(item.episode) === Number(state.player.episode));
    const next = episodes[index + offset];
    if (!next) {
      showTip(offset > 0 ? "已经是最后一集" : "已经是第一集");
      return;
    }
    reportProgress(true);
    playEpisode(state.player.media, Number(next.episode));
  }

  // ------------------------------------------------------------ 观看进度
  function startProgressTimer() {
    clearInterval(state.progressTimer);
    state.progressTimer = setInterval(() => reportProgress(false), 8000);
  }

  function reportProgress(immediate) {
    const media = state.player.media;
    const video = $("#player");
    if (!media || !state.player.ready || !video) return;
    const duration = Number(video.duration || 0);
    const position = Number(video.currentTime || 0);
    if (!duration || position < 1) return;
    const now = Date.now();
    if (!immediate && now - state.lastReport < 5000) return;
    state.lastReport = now;
    const payload = JSON.stringify({
      media_id: String(media.id),
      episode: Number(state.player.episode),
      position: Math.round(position),
      duration: Math.round(duration),
    });
    try {
      fetch("/api/progress", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: payload,
        keepalive: true,
      }).catch(() => {});
    } catch (_) {
      /* 忽略上报失败 */
    }
    const entry = (media.episodes || []).find((item) => Number(item.episode) === Number(state.player.episode));
    if (entry) entry.position = position;
  }

  // --------------------------------------------------------------- tasks
  const STATUS_TEXT = {
    queued: "排队中",
    running: "下载中",
    done: "已完成",
    failed: "失败",
    cancelled: "已取消",
  };

  function syncPauseButton() {
    const button = $("#togglePause");
    if (!button) return;
    const paused = !!state.paused;
    button.classList.toggle("paused", paused);
    button.setAttribute("aria-pressed", paused ? "true" : "false");
    button.textContent = paused ? "继续下载" : "暂停下载";
    button.title = paused
      ? "队列已暂停，点这里继续领取任务"
      : "暂停后不再领取新任务，正在下载的当前集会下完";
  }

  async function pollTasks() {
    try {
      const data = await api("/api/tasks?limit=100");
      const items = data.items || [];
      const finished = [];
      items.forEach((task) => {
        const previous = state.taskStatus[task.id];
        if (previous && previous !== task.status && task.status === "done" && task.kind === "video") {
          finished.push(task.media_id);
        }
        state.taskStatus[task.id] = task.status;
      });
      state.tasks = items;
      state.paused = !!data.paused;
      syncPauseButton();

      const active = items.filter((item) => item.status === "queued" || item.status === "running").length;
      const badge = $("#taskBadge");
      badge.textContent = active;
      badge.classList.toggle("hidden", active === 0);
      const summary = data.summary || {};
      const total = Object.values(summary).reduce((sum, value) => sum + value, 0);
      const prefix = state.paused ? "已暂停 · " : "";
      const speed = state.batch && state.batch.status === "running" && state.batch.speed
        ? " · " + state.batch.speed : "";
      $("#taskSummary").textContent = total
        ? prefix + `进行中 ${(summary.running || 0) + (summary.queued || 0)} · 完成 ${summary.done || 0} · 失败 ${summary.failed || 0}${speed}`
        : prefix + "暂无任务";
      state.failedCount = summary.failed || 0;
      syncRetryButton();
      renderTasks();
      updatePlayerDownload();
      if (finished.length) refreshMarks(finished);
      pollBatch();
      pollAuto();
    } catch (_) {
      /* 静默失败，不打断浏览 */
    }
  }

  function syncRetryButton() {
    const button = $("#retryFailed");
    if (!button) return;
    const count = Number(state.failedCount || 0);
    button.classList.toggle("hidden", count <= 0);
    button.textContent = count > 0 ? `重试失败 (${count})` : "重试失败";
    button.title = "把失败的任务重新放回队列；仍在退避中的任务会自动重试";
  }

  async function retryFailed(ids) {
    try {
      const data = await postJson("/api/tasks/retry", ids && ids.length ? { ids } : {});
      toast(data && data.count ? `已重新入队 ${data.count} 个任务` : "没有可重试的任务");
    } catch (error) {
      toast(error.message || "重试失败");
    }
    pollTasks();
  }

  function renderTasks() {
    const list = $("#taskList");
    if (!state.tasks.length) {
      list.innerHTML = '<div class="empty" style="padding:40px 10px"><h3>队列为空</h3><p>在作品详情里选择「下载未下载」或单集下载。</p></div>';
      return;
    }
    list.innerHTML = state.tasks.map((task) => {
      const status = task.status || "queued";
      const progress = status === "done" ? 100 : Number(task.progress || 0);
      const kind = task.kind === "cover" ? "封面" : task.kind === "metadata" ? "元数据" : "";
      const detail = status === "failed" ? (task.error || "失败")
        : status === "running" ? `${progress.toFixed(0)}%${task.speed ? " · " + task.speed : ""}${task.size ? " · " + fmtSize(task.size) : ""}`
        : status === "done" ? fmtSize(task.size)
        : task.attempt ? `${STATUS_TEXT[status] || status} · 第 ${task.attempt} 次重试`
        : STATUS_TEXT[status] || status;
      const sub = [kind, detail].filter(Boolean).join(" · ");
      return `
        <div class="task" data-task="${task.id}">
          <div class="task-head">
            <div style="min-width:0">
              <div class="task-title" title="${escapeHtml(task.title)}">${escapeHtml(task.title)}</div>
              <div class="task-sub">${escapeHtml(sub)}</div>
            </div>
            <span class="status ${status}">${STATUS_TEXT[status] || status}</span>
          </div>
          <div class="progress"><i style="width:${Math.max(2, progress)}%"></i></div>
          ${status === "queued" || status === "running"
            ? `<div class="task-actions"><button data-cancel="${task.id}">取消</button></div>` : ""}
          ${status === "failed"
            ? `<div class="task-actions"><button data-retry="${task.id}">重新下载</button></div>` : ""}
        </div>`;
    }).join("");
  }

  // -------------------------------------------------------- batch (全量)
  const BATCH_STATES = {
    idle: { text: "未开始", cls: "idle", note: "把整个目录的作品逐集下到本地，已下载的自动跳过" },
    running: { text: "下载中", cls: "running", note: "" },
    paused: { text: "已暂停", cls: "paused", note: "暂停中，已入队的当前集会下完，不会再领新任务" },
    done: { text: "已完成", cls: "done", note: "目录已扫完，队列也清空了" },
    error: { text: "已中断", cls: "error", note: "" },
  };

  function fmtDuration(seconds) {
    const value = Number(seconds);
    if (!Number.isFinite(value) || value <= 0) return "—";
    if (value < 60) return `${Math.round(value)} 秒`;
    if (value < 3600) return `${Math.round(value / 60)} 分钟`;
    if (value >= 86400) {
      const days = Math.floor(value / 86400);
      const hours = Math.round((value % 86400) / 3600);
      return hours ? `${days} 天 ${hours} 小时` : `${days} 天`;
    }
    const hours = Math.floor(value / 3600);
    const minutes = Math.round((value % 3600) / 60);
    return minutes ? `${hours} 小时 ${minutes} 分` : `${hours} 小时`;
  }

  function renderBatch() {
    const batch = state.batch;
    const bar = $("#batchBar");
    if (!bar || !batch) return;
    const meta = BATCH_STATES[batch.status] || BATCH_STATES.idle;
    const pill = $("#batchState");
    pill.textContent = meta.text;
    pill.className = "batch-pill " + meta.cls;

    const note = $("#batchNote");
    const scanning = batch.phase === "scan" && batch.status === "running";
    if (batch.error) {
      note.textContent = batch.error;
    } else if (meta.note) {
      note.textContent = meta.note;
    } else if (scanning) {
      note.textContent = `正在扫目录并逐个入队（第 ${batch.page || 0}${batch.pages ? " / " + batch.pages : ""} 页）`;
    } else if (batch.phase === "drain") {
      note.textContent = "目录已扫完，正在把队列里剩下的分集下完";
    } else {
      note.textContent = meta.note;
    }

    $("#batchFill").style.width = `${Math.max(0, Math.min(100, Number(batch.percent) || 0))}%`;
    $("#batchDone").textContent = fmtCount(batch.done || 0);
    $("#batchTotal").textContent = batch.total ? fmtCount(batch.total) : "—";
    $("#batchSpeed").textContent = batch.speed || "—";
    $("#batchScan").textContent = batch.page || batch.pages
      ? `${batch.page || 0} / ${batch.pages || "?"}`
      : "—";
    $("#batchEta").textContent = batch.remaining ? fmtDuration(batch.eta_seconds) : "—";
    const queue = batch.queue || {};
    $("#batchQueue").textContent = `队列 ${queue.queued || 0} 排队 · ${queue.running || 0} 下载中 · ${queue.failed || 0} 失败`;

    const start = $("#batchStart");
    const pause = $("#batchPause");
    const running = batch.status === "running";
    const paused = batch.status === "paused";
    start.classList.toggle("hidden", running);
    start.textContent = paused ? "继续全量下载" : (batch.status === "done" ? "再扫一遍" : "开始全量下载");
    pause.classList.toggle("hidden", !running);
    pause.textContent = "暂停";
  }

  async function pollBatch() {
    try {
      state.batch = await api("/api/batch");
      renderBatch();
    } catch (_) {
      /* 静默失败，不打断浏览 */
    }
  }

  async function startBatch() {
    try {
      state.batch = await postJson("/api/batch/start", {});
      renderBatch();
      toast(state.batch.status === "paused" ? "全量下载已继续" : "已开始全量下载，正在扫目录入队");
      pollTasks();
    } catch (error) {
      toast(error.message || "启动失败");
    }
  }

  async function pauseBatch(paused = true) {
    try {
      state.batch = await postJson("/api/batch/pause", { paused });
      renderBatch();
      toast(paused ? "全量下载已暂停" : "全量下载已继续");
      pollTasks();
    } catch (error) {
      toast(error.message || "操作失败");
    }
  }

  // -------------------------------------------------------- auto (自动追更)
  function renderAuto() {
    const auto = state.auto;
    const bar = $("#autoBar");
    if (!bar || !auto) return;
    const pill = $("#autoState");
    if (auto.scanning) {
      pill.textContent = "检查中";
      pill.className = "batch-pill running";
    } else if (auto.enabled) {
      pill.textContent = "已开启";
      pill.className = "batch-pill done";
    } else {
      pill.textContent = "未开启";
      pill.className = "batch-pill idle";
    }
    const toggle = $("#autoToggle");
    toggle.textContent = auto.enabled ? "关闭自动追更" : "开启自动追更";
    toggle.classList.toggle("primary", !auto.enabled);
    toggle.classList.toggle("ghost", auto.enabled);

    const note = $("#autoNote");
    if (auto.error) {
      note.textContent = "上次检查失败：" + auto.error;
    } else if (!auto.baseline_done) {
      note.textContent = "开启后首轮只记录现有作品，不下载存量内容；之后的新更新自动入队";
    } else {
      note.textContent = `每 ${auto.interval_minutes} 分钟检查源站前 ${auto.scan_pages} 页，新作品 / 新分集自动入队`;
    }
    $("#autoKnown").textContent = fmtCount(auto.known_count || 0);
    $("#autoLast").textContent = auto.last_scan_at || "—";
    $("#autoNext").textContent = auto.enabled ? (auto.next_scan_at || "即将") : "—";
    const result = auto.last_result;
    $("#autoResult").textContent = result
      ? (result.skipped
        ? result.skipped
        : (result.baseline
          ? `基线已建立：${result.seen} 部`
          : `新 ${result.new_media || 0} 部 · 更新 ${result.updated_media || 0} 部 · 入队 ${result.episodes_queued || 0} 集`))
      : "";
  }

  async function pollAuto() {
    try {
      state.auto = await api("/api/auto");
      renderAuto();
    } catch (_) {
      /* 静默失败，不打断浏览 */
    }
  }

  async function toggleAuto() {
    try {
      const enabled = !(state.auto && state.auto.enabled);
      state.auto = await postJson("/api/auto/toggle", { enabled });
      renderAuto();
      toast(enabled
        ? (state.auto.baseline_done ? "自动追更已开启" : "自动追更已开启：首轮只建立基线，不下载存量内容")
        : "自动追更已关闭");
      pollTasks();
    } catch (error) {
      toast(error.message || "操作失败");
    }
  }

  async function scanAutoNow() {
    try {
      state.auto = await postJson("/api/auto/scan", {});
      renderAuto();
      toast("正在检查更新…");
      setTimeout(pollAuto, 1500);
    } catch (error) {
      toast(error.message || "操作失败");
    }
  }

  async function requestDownload(mediaId, episodes, options = {}) {    if (!state.settings || !state.settings.authorized) {
      toast("请先点击顶部横幅确认后解锁下载");
      window.scrollTo({ top: 0, behavior: "smooth" });
      return false;
    }
    try {
      const result = await postJson("/api/download", {
        media_id: mediaId,
        episodes,
        force: !!options.force,
      });
      if (!result.count) {
        toast(result.skipped ? `这些分集已经下载过了（跳过 ${result.skipped} 集）` : "没有可下载的分集");
        return false;
      }
      const skippedNote = result.skipped ? `，跳过已下载 ${result.skipped} 集` : "";
      if (options.quiet) {
        toast(options.message
          ? options.message + skippedNote
          : `已加入下载队列：${result.count} 集${skippedNote}`);
      } else {
        toast(`已加入队列：${result.count} 个任务${skippedNote}`);
        openPanel("tasksDrawer");
      }
      pollTasks();
      return true;
    } catch (error) {
      toast(error.message || "加入队列失败");
      if (error.code === "AUTH_REQUIRED") openSettings();
      return false;
    }
  }

  // ------------------------------------------------- 边看边下（当前这一集）
  function videoTaskFor(mediaId, episode) {
    return (state.tasks || []).find(
      (task) => task.kind === "video"
        && String(task.media_id) === String(mediaId)
        && Number(task.episode) === Number(episode)
    );
  }

  function updatePlayerDownload() {
    const button = $("#playerDownload");
    if (!button) return;
    const media = state.player.media;
    const label = $("span", button);
    const setLabel = (text) => { if (label) label.textContent = text; };
    button.classList.remove("done", "busy");
    if (!media) {
      button.disabled = true;
      setLabel("下载本集");
      return;
    }
    if (!state.settings || !state.settings.authorized) {
      button.disabled = true;
      setLabel("需先解锁");
      return;
    }
    if (episodeDownloaded(media, state.player.episode)) {
      button.disabled = true;
      button.classList.add("done");
      setLabel("已下载");
      return;
    }
    const task = videoTaskFor(media.id, state.player.episode);
    if (!task) {
      button.disabled = false;
      setLabel("下载本集");
      return;
    }
    const progress = Math.round(Number(task.progress) || 0);
    if (task.status === "running") {
      button.disabled = true;
      button.classList.add("busy");
      setLabel(progress + "%");
    } else if (task.status === "queued") {
      button.disabled = true;
      button.classList.add("busy");
      setLabel("排队中");
    } else if (task.status === "failed" || task.status === "cancelled") {
      button.disabled = false;
      setLabel("重试本集");
    } else {
      button.disabled = false;
      setLabel("下载本集");
    }
  }

  async function downloadCurrentEpisode() {
    const media = state.player.media;
    if (!media) return;
    const episode = Number(state.player.episode);
    const button = $("#playerDownload");
    if (button) {
      button.disabled = true;
      $("span", button).textContent = "加入中…";
    }
    const ok = await requestDownload(media.id, [episode], {
      quiet: true,
      message: `第 ${episode} 集已加入下载，可继续观看`,
    });
    if (!ok) updatePlayerDownload();
    else setTimeout(updatePlayerDownload, 800);
  }

  // ----------------------------------------------------------------- 日志
  function stopLogAuto() {
    clearInterval(state.logTimer);
    state.logTimer = null;
    const box = $("#logAuto");
    if (box) box.checked = false;
  }

  function renderLogs() {
    const list = $("#logList");
    if (!state.logs.length) {
      list.innerHTML = '<div class="empty" style="padding:34px 10px"><h3>暂无日志</h3><p>下载、播放、源站请求的异常都会记录在这里。</p></div>';
      return;
    }
    const nearBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 60;
    list.innerHTML = state.logs.map((item) => (
      `<div class="log-row ${item.level.toLowerCase()}">
         <span class="log-time">${escapeHtml(item.ts)}</span>
         <span class="log-level">${escapeHtml(item.level)}</span>
         <span class="log-msg">${escapeHtml(item.msg)}</span>
       </div>`
    )).join("");
    if (nearBottom) list.scrollTop = list.scrollHeight;
  }

  async function loadLogs() {
    const level = $("#logLevel")?.value || "";
    try {
      const data = await api("/api/logs?limit=300" + (level ? "&level=" + level : ""));
      state.logs = data.items || [];
      $("#logSummary").textContent = `最近 ${state.logs.length} 条 · v${data.version || ""}`;
      renderLogs();
    } catch (error) {
      $("#logList").innerHTML = `<div class="empty"><h3>日志读取失败</h3><p>${escapeHtml(error.message)}</p></div>`;
    }
  }

  function openLogs() {
    openPanel("logsDrawer");
    loadLogs();
  }

  // ------------------------------------------------------------- settings
  function openSettings() {
    const settings = state.settings || {};
    $("#authorization_reference").value = settings.authorization_reference || "";
    $("#base_url").value = settings.base_url || "";
    $("#source_module").value = settings.source_module || "sources.huangguo_source";
    $("#library_subdir").value = settings.library_subdir || "library";
    $("#workers").value = String(settings.workers || 1);
    $("#delay_seconds").value = settings.delay_seconds ?? 1.5;
    $("#codec_prefer").value = settings.codec_prefer || "h264";
    $("#undownloaded_first").checked = settings.undownloaded_first !== false;
    $("#auto_interval_minutes").value = settings.auto_interval_minutes ?? 30;
    $("#auto_scan_pages").value = settings.auto_scan_pages ?? 3;
    $("#auto_max_per_scan").value = settings.auto_max_per_scan ?? 50;
    $("#settingsHint").textContent = "";
    $("#dirBrowser").classList.add("hidden");
    openPanel("settingsDrawer");
  }

  async function saveSettings(event) {
    event.preventDefault();
    const payload = {
      authorization_reference: $("#authorization_reference").value.trim(),
      base_url: $("#base_url").value.trim(),
      source_module: $("#source_module").value.trim(),
      library_subdir: $("#library_subdir").value.trim(),
      workers: Number($("#workers").value),
      delay_seconds: Number($("#delay_seconds").value),
      codec_prefer: $("#codec_prefer").value,
      undownloaded_first: $("#undownloaded_first").checked,
      auto_interval_minutes: Number($("#auto_interval_minutes").value),
      auto_scan_pages: Number($("#auto_scan_pages").value),
      auto_max_per_scan: Number($("#auto_max_per_scan").value),
    };
    try {
      const saved = await postJson("/api/settings", payload);
      const sourceChanged = state.settings.base_url !== saved.base_url
        || state.settings.source_module !== saved.source_module;
      const sortChanged = !!state.settings.undownloaded_first !== !!saved.undownloaded_first;
      state.settings = saved;
      applyAuth();
      toast("设置已保存");
      $("#settingsHint").textContent = "已保存到 data/settings.json";
      if (sourceChanged || sortChanged) loadCatalog(true);
      pollAuto();
    } catch (error) {
      toast(error.message || "保存失败");
      $("#settingsHint").textContent = error.message;
    }
  }

  async function loadDirs(path) {
    try {
      const data = await api("/api/dirs?path=" + encodeURIComponent(path || ""));
      state.dirPath = data.path || "";
      $("#dirPath").textContent = "/" + state.dirPath;
      $("#dirList").innerHTML = (data.dirs || []).map((name) => (
        `<button type="button" class="dir-item" data-dir="${escapeHtml(name)}">${escapeHtml(name)}</button>`
      )).join("") || '<span class="hint">空目录</span>';
    } catch (error) {
      toast(error.message || "读取目录失败");
    }
  }

  // ---------------------------------------------------------------- events
  function bindPlayerEvents() {
    const video = $("#player");
    const stage = $("#vpStage");

    $("#vpBack").onclick = () => closePlayer();
    $("#vpEpisodes").onclick = () => {
      const sheet = $("#vpSheet");
      const open = sheet.classList.toggle("open");
      if (open) renderEpisodeMarks();
    };
    $("#vpSheetClose").onclick = () => $("#vpSheet").classList.remove("open");
    $("#vpInfo").onclick = () => {
      if (!state.player.media) return;
      closePlayer();
      openDetail(state.player.media.id);
    };
    $("#playerDownload").onclick = downloadCurrentEpisode;
    $("#prevEp").onclick = () => switchEpisode(-1);
    $("#nextEp").onclick = () => switchEpisode(1);

    video.addEventListener("ended", () => {
      reportProgress(true);
      const episodes = state.player.media?.episodes || [];
      const index = episodes.findIndex((item) => Number(item.episode) === Number(state.player.episode));
      if (index >= 0 && index < episodes.length - 1) switchEpisode(1);
      else showTip("这部作品已经看完了");
    });
    video.addEventListener("pause", () => reportProgress(false));

    // 上滑下一集 / 下滑上一集；避开底部原生控制条区域
    let touch = null;
    stage.addEventListener("touchstart", (event) => {
      if (event.touches.length !== 1) { touch = null; return; }
      const point = event.touches[0];
      const rect = stage.getBoundingClientRect();
      touch = {
        y: point.clientY,
        x: point.clientX,
        nearControls: point.clientY > rect.top + rect.height - 84,
      };
    }, { passive: true });
    stage.addEventListener("touchend", (event) => {
      if (!touch) return;
      const point = event.changedTouches[0];
      const dy = point.clientY - touch.y;
      const dx = point.clientX - touch.x;
      const nearControls = touch.nearControls;
      touch = null;
      if (nearControls || $("#vpSheet").classList.contains("open")) return;
      if (Math.abs(dy) < 70 || Math.abs(dy) < Math.abs(dx) * 1.5) return;
      switchEpisode(dy < 0 ? 1 : -1);
    }, { passive: true });

    let wheelAt = 0;
    stage.addEventListener("wheel", (event) => {
      if (Math.abs(event.deltaY) < 24) return;
      const now = Date.now();
      if (now - wheelAt < 700) return;
      wheelAt = now;
      switchEpisode(event.deltaY > 0 ? 1 : -1);
    }, { passive: true });

    $("#vpSheetGrid").addEventListener("click", (event) => {
      const downloadEp = event.target.closest('[data-action="download-ep"]');
      if (downloadEp) {
        event.stopPropagation();
        const episode = Number(downloadEp.dataset.ep);
        requestDownload(state.player.media.id, [episode], {
          quiet: true,
          message: `第 ${episode} 集已加入下载`,
        });
        return;
      }
      const node = event.target.closest(".ep");
      if (!node) return;
      $("#vpSheet").classList.remove("open");
      reportProgress(true);
      playEpisode(state.player.media, Number(node.dataset.ep));
    });
  }

  function bindEvents() {
    // 搜索词一变，标签池也会变，顺手清掉标签单选
    const applyQuery = (value) => {
      state.query = String(value || "").trim();
      state.tag = "";
      state.scanPages = FILTER_SCAN_STEP;
      renderTagChips();
      loadCatalog(true);
    };

    $("#searchBtn").onclick = () => applyQuery($("#searchInput").value);
    $("#searchInput").addEventListener("keydown", (event) => {
      if (event.key === "Enter") applyQuery(event.target.value);
    });
    let searchTimer = null;
    $("#searchInput").addEventListener("input", (event) => {
      clearTimeout(searchTimer);
      const value = event.target.value.trim();
      searchTimer = setTimeout(() => {
        if (value !== state.query) applyQuery(value);
      }, 500);
    });

    $("#categories").addEventListener("click", (event) => {
      const button = event.target.closest("[data-category]");
      if (!button) return;
      state.category = button.dataset.category;
      state.tag = "";               // 换分类后标签池会变，先清掉单选
      state.scanPages = FILTER_SCAN_STEP;
      renderCategories();
      renderTagChips();
      loadCatalog(true);
    });

    const tagBox = $("#tagChips");
    if (tagBox) {
      tagBox.addEventListener("click", (event) => {
        const button = event.target.closest("[data-tag]");
        if (!button) return;
        const tag = button.dataset.tag;
        state.tag = state.tag === tag ? "" : tag;   // 再点一次取消
        state.scanPages = FILTER_SCAN_STEP;
        renderTagChips();
        updateFilterNote();
        loadCatalog(true);
      });
    }

    const stateBox = $("#stateChips");
    if (stateBox) {
      stateBox.addEventListener("click", (event) => {
        const button = event.target.closest("[data-state]");
        if (!button) return;
        if (state.downloadState === button.dataset.state) return;
        state.downloadState = button.dataset.state;
        state.scanPages = FILTER_SCAN_STEP;
        renderStateChips();
        updateFilterNote();
        loadCatalog(true);
      });
    }

    const clearBtn = $("#clearFilters");
    if (clearBtn) clearBtn.onclick = () => {
      clearFilters();
      toast("已清除筛选");
    };

    $("#sizeSelect").addEventListener("change", (event) => {
      state.size = Number(event.target.value);
      loadCatalog(true);
    });

    const batchStartBtn = $("#batchStart");
    if (batchStartBtn) batchStartBtn.onclick = () => startBatch();
    const batchPauseBtn = $("#batchPause");
    if (batchPauseBtn) batchPauseBtn.onclick = () => pauseBatch(true);

    const autoToggleBtn = $("#autoToggle");
    if (autoToggleBtn) autoToggleBtn.onclick = () => toggleAuto();
    const autoScanBtn = $("#autoScan");
    if (autoScanBtn) autoScanBtn.onclick = () => scanAutoNow();

    const blurBtn = $("#toggleBlur");
    if (blurBtn) {
      blurBtn.onclick = () => {
        const next = !document.body.classList.contains("blur-covers");
        applyBlur(next);
        try {
          localStorage.setItem(BLUR_KEY, next ? "1" : "0");
        } catch (_) {
          /* 隐私模式下存不了，仅本次生效 */
        }
        toast(next ? "封面已虚化，鼠标移到封面上可临时看清" : "封面已恢复清晰");
      };
    }

    const pauseBtn = $("#togglePause");
    if (pauseBtn) {
      pauseBtn.onclick = async () => {
        const target = !state.paused;
        try {
          const result = await api("/api/tasks/pause", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ paused: target }),
          });
          state.paused = !!result.paused;
          syncPauseButton();
          toast(state.paused
            ? "下载已暂停，当前这一集下完后不再领取新任务"
            : "下载已继续");
          pollTasks();
        } catch (error) {
          toast(error.message || "操作失败");
        }
      };
    }

    const prevBtn = $("#prevPage");
    if (prevBtn) prevBtn.onclick = () => gotoPage(state.page - 1);
    const nextBtn = $("#nextPage");
    if (nextBtn) nextBtn.onclick = () => gotoPage(state.page + 1);
    const pagerNums = $("#pagerNums");
    if (pagerNums) {
      pagerNums.addEventListener("click", (event) => {
        const button = event.target.closest("[data-page]");
        if (button) gotoPage(Number(button.dataset.page));
      });
    }
    // 筛选模式：当前扫描范围筛完了，扩大扫描范围重筛
    const scanBtn = $("#scanMore");
    if (scanBtn) {
      scanBtn.onclick = () => {
        if (state.loading) return;
        state.scanPages += FILTER_SCAN_STEP;
        loadCatalog(true);
      };
    }
    $("#retryBtn").onclick = () => loadCatalog(true);

    $("#grid").addEventListener("mouseover", (event) => {
      const card = event.target.closest(".card");
      if (card) prefetchDetail(card.dataset.id);
    });

    $("#grid").addEventListener("click", (event) => {
      const card = event.target.closest(".card");
      if (!card) return;
      const action = event.target.closest("[data-action]");
      if (!action) return;
      const id = card.dataset.id;
      const item = state.items.find((entry) => entry.id === id);
      if (!item) return;
      if (action.dataset.action === "select") {
        event.stopPropagation();
        toggleSelect(id);
        return;
      }
      if (action.dataset.action === "play") {
        playFromCard(item);
        return;
      }
      if (action.dataset.action === "download") {
        const missing = Number(item.library?.total || item.episode_count || 0) - Number(item.library?.downloaded || 0);
        if (item.library?.complete || missing === 0) {
          toast("这部作品已经全部下载过了");
          return;
        }
        requestDownload(id, "all");
        return;
      }
      if (action.dataset.action === "detail") openDetail(id);
    });

    $("#detailBody").addEventListener("click", (event) => {
      const downloadEp = event.target.closest('[data-action="download-ep"]');
      if (downloadEp) {
        event.stopPropagation();
        requestDownload(state.detail.id, [Number(downloadEp.dataset.ep)]);
        return;
      }
      const episode = event.target.closest(".ep");
      if (episode) playEpisode(state.detail, Number(episode.dataset.ep), { resume: true });
    });

    $("#selectionBar").addEventListener("click", async (event) => {
      if (event.target.id === "clearSelection") {
        state.selected.clear();
        updateSelectionBar();
        return;
      }
      if (event.target.id === "downloadSelected") {
        const ids = Array.from(state.selected).slice(0, 20);
        if (!ids.length) return;
        if (!state.settings.authorized) {
          toast("请先点击顶部横幅确认后解锁下载");
          window.scrollTo({ top: 0, behavior: "smooth" });
          return;
        }
        toast(`正在为 ${ids.length} 部作品创建任务…`);
        for (const id of ids) {
          await requestDownload(id, "all", { quiet: true });
        }
        state.selected.clear();
        updateSelectionBar();
        openPanel("tasksDrawer");
      }
    });

    $("#openTasks").onclick = () => {
      openPanel("tasksDrawer");
      pollTasks();
    };
    $("#openLogs").onclick = openLogs;
    $("#openSettings").onclick = openSettings;
    const termsBtn = $("#confirmTerms");
    if (termsBtn) termsBtn.onclick = confirmTerms;
    $("#closeSettings").onclick = closePanels;
    $("#refreshTasks").onclick = pollTasks;
    $("#clearTasks").onclick = async () => {
      try {
        await api("/api/tasks/clear", { method: "POST" });
      } catch (error) {
        toast(error.message || "清理失败");
      }
      pollTasks();
    };
    $("#retryFailed").onclick = () => retryFailed();
    $("#taskList").addEventListener("click", async (event) => {
      const retry = event.target.closest("[data-retry]");
      if (retry) {
        await retryFailed([Number(retry.dataset.retry)]);
        return;
      }
      const button = event.target.closest("[data-cancel]");
      if (!button) return;
      await api(`/api/tasks/${button.dataset.cancel}/cancel`, { method: "POST" });
      pollTasks();
    });

    $("#logLevel").onchange = loadLogs;
    $("#logAuto").onchange = (event) => {
      clearInterval(state.logTimer);
      state.logTimer = event.target.checked ? setInterval(loadLogs, 4000) : null;
    };
    $("#logDownload").onclick = () => window.open("/api/logs/file", "_blank");
    $("#logClear").onclick = async () => {
      await api("/api/logs/clear", { method: "POST" });
      loadLogs();
    };

    $("#settingsForm").addEventListener("submit", saveSettings);
    $("#browseDirs").onclick = () => {
      $("#dirBrowser").classList.toggle("hidden");
      if (!$("#dirBrowser").classList.contains("hidden")) loadDirs(state.dirPath || "");
    };
    $("#dirList").addEventListener("click", (event) => {
      const button = event.target.closest("[data-dir]");
      if (!button) return;
      const next = state.dirPath ? state.dirPath + "/" + button.dataset.dir : button.dataset.dir;
      $("#library_subdir").value = next;
      loadDirs(next);
    });
    $("#dirUp").onclick = () => {
      const parts = (state.dirPath || "").split("/").filter(Boolean);
      parts.pop();
      loadDirs(parts.join("/"));
    };
    $("#createDir").onclick = async () => {
      const name = $("#newDirName").value.trim();
      if (!name) return;
      try {
        await postJson("/api/dirs", { path: state.dirPath, name });
        $("#newDirName").value = "";
        loadDirs(state.dirPath);
        toast("目录已创建");
      } catch (error) {
        toast(error.message || "创建失败");
      }
    };

    $("#overlay").addEventListener("click", () => {
      if ($("#playerModal").classList.contains("open")) closePlayer();
      else closePanels();
    });
    document.addEventListener("click", (event) => {
      const closer = event.target.closest("[data-close]");
      if (!closer) return;
      if (closer.dataset.close === "playerModal") closePlayer();
      else closePanels();
    });
    document.addEventListener("keydown", (event) => {
      const tag = (event.target.tagName || "").toLowerCase();
      const typing = tag === "input" || tag === "select" || tag === "textarea";
      if (event.key === "Escape") {
        if ($("#vpSheet").classList.contains("open")) {
          $("#vpSheet").classList.remove("open");
        } else if ($("#playerModal").classList.contains("open")) closePlayer();
        else closePanels();
        return;
      }
      if (typing || !$("#playerModal").classList.contains("open")) return;
      if (event.key === "ArrowDown" || event.key === "ArrowRight") {
        event.preventDefault();
        switchEpisode(1);
      } else if (event.key === "ArrowUp" || event.key === "ArrowLeft") {
        event.preventDefault();
        switchEpisode(-1);
      }
    });
  }

  // ------------------------------------------------------------- deep link
  async function handleHash() {
    const media = location.hash.match(/^#\/media\/(\d+)/);
    const playing = location.hash.match(/^#\/play\/(\d+)\/(\d+)/);
    if (playing) {
      try {
        const detail = await api("/api/media/" + playing[1]);
        state.detail = detail;
        playEpisode(detail, Number(playing[2]), { resume: true });
      } catch (_) {
        /* 链接失效时保持列表页 */
      }
      return;
    }
    if (media) {
      openDetail(media[1]);
      return;
    }
    if (location.hash === "#/settings") openSettings();
    if (location.hash === "#/logs") openLogs();
    if (location.hash === "#/tasks") {
      openPanel("tasksDrawer");
      pollTasks();
    }
  }

  // ------------------------------------------------------------------ init
  async function init() {
    bindEvents();
    bindPlayerEvents();
    applyBlur(blurPref());
    try {
      const data = await api("/api/bootstrap");
      state.settings = data.settings;
      state.categories = data.categories || [];
      renderCategories();
      renderStateChips();
      applyAuth();
      await loadCatalog(true);
      pollBatch();
      pollAuto();
      pollTasks();
      state.taskTimer = setInterval(pollTasks, 2500);
      handleHash();
      window.addEventListener("hashchange", handleHash);
    } catch (error) {
      $("#grid").innerHTML = "";
      $("#gridErrorText").textContent = error.message || "初始化失败";
      $("#gridError").classList.remove("hidden");
    }
  }

  init();
})();

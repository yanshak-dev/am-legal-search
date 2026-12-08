const STORAGE_KEYS = {
  apiKey: "am_legal_gemini_api_key",
  model: "am_legal_gemini_model",
  maxResults: "am_legal_max_results",
  grounding: "am_legal_grounding",
  theme: "am_legal_theme",
  history: "am_legal_history",
};

const SOURCE_LABELS = {
  "arlis.am": { name: "arlis.am", cls: "source-arlis", hint: "Законодательство" },
  "datalex.am": { name: "datalex.am", cls: "source-datalex", hint: "Судебные дела" },
  "e-gov.am": { name: "e-gov.am", cls: "source-egov", hint: "Правительство" },
  "cassationcourt.am": { name: "cassationcourt.am", cls: "source-cassation", hint: "Кассационный суд" },
};

const DEPRECATED_MODELS = new Set([
  "gemini-2.0-flash",
  "gemini-2.0-flash-lite",
  "gemini-2.5-flash",
  "gemini-2.5-pro",
]);

const state = {
  hasServerKey: false,
  defaultModel: "gemini-3.5-flash-lite",
  lanUrl: window.location.origin,
  lastResponse: null,
  activeFilter: "all",
  loadingTimer: null,
};

// DOM elements
const $ = (id) => document.getElementById(id);

const els = {
  queryInput: $("queryInput"),
  searchForm: $("searchForm"),
  searchSubmit: $("searchSubmit"),
  heroCopy: $("heroCopy"),
  examplesWrap: $("examplesWrap"),
  loadingPanel: $("loadingPanel"),
  loadingStage: $("loadingStage"),
  loadingSub: $("loadingSub"),
  errorPanel: $("errorPanel"),
  resultsSection: $("resultsSection"),
  overviewMeta: $("overviewMeta"),
  overviewText: $("overviewText"),
  searchMetaBar: $("searchMetaBar"),
  resultFilters: $("resultFilters"),
  docsGrid: $("docsGrid"),
  apiBanner: $("apiBanner"),
  apiKeyDot: $("apiKeyDot"),
  settingsModal: $("settingsModal"),
  phoneModal: $("phoneModal"),
  historyDrawer: $("historyDrawer"),
  inputApiKey: $("inputApiKey"),
  selectModel: $("selectModel"),
  inputMaxResults: $("inputMaxResults"),
  maxResultsVal: $("maxResultsVal"),
  chkGrounding: $("chkGrounding"),
  lanUrlText: $("lanUrlText"),
  phoneQrImg: $("phoneQrImg"),
  historyList: $("historyList"),
  toast: $("toast"),
};

function showToast(msg) {
  els.toast.textContent = msg;
  els.toast.classList.remove("hidden");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => els.toast.classList.add("hidden"), 2600);
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function getSettings() {
  let savedModel = localStorage.getItem(STORAGE_KEYS.model) || "";
  if (!savedModel || DEPRECATED_MODELS.has(savedModel)) {
    savedModel = state.defaultModel;
    localStorage.setItem(STORAGE_KEYS.model, savedModel);
  }
  return {
    apiKey: localStorage.getItem(STORAGE_KEYS.apiKey) || "",
    model: savedModel,
    maxResults: parseInt(localStorage.getItem(STORAGE_KEYS.maxResults) || "4", 10),
    grounding: localStorage.getItem(STORAGE_KEYS.grounding) !== "false",
  };
}

function updateApiIndicator() {
  const { apiKey } = getSettings();
  const active = Boolean(apiKey || state.hasServerKey);
  els.apiKeyDot.classList.toggle("ok", active);
  els.apiBanner.classList.toggle("hidden", active);
}

function initTheme() {
  const saved = localStorage.getItem(STORAGE_KEYS.theme);
  const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  const theme = saved || (prefersDark ? "dark" : "light");
  document.documentElement.setAttribute("data-theme", theme);
}

function toggleTheme() {
  const cur = document.documentElement.getAttribute("data-theme") || "light";
  const next = cur === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  localStorage.setItem(STORAGE_KEYS.theme, next);
}

function updatePhoneQr(targetUrl) {
  state.lanUrl = targetUrl;
  els.lanUrlText.textContent = targetUrl;
  if (els.phoneQrImg) {
    els.phoneQrImg.src = `/api/qr.svg?url=${encodeURIComponent(targetUrl)}`;
  }
}

async function fetchHealth() {
  try {
    const r = await fetch("/api/health");
    if (!r.ok) return;
    const data = await r.json();
    state.hasServerKey = Boolean(data.has_server_api_key);
    if (data.default_model) state.defaultModel = data.default_model;
    const host = window.location.hostname;
    const isLocalHost = host === "localhost" || host === "127.0.0.1";
    const phoneTarget = isLocalHost && data.lan_url ? data.lan_url : window.location.origin;
    updatePhoneQr(phoneTarget);
    updateApiIndicator();
  } catch {
    // ignore
  }
}

function getSelectedSources() {
  return Array.from(document.querySelectorAll(".source-chip input:checked")).map((el) => el.value);
}

function startLoadingAnimation() {
  const stages = [
    ["Переводим и анализируем запрос…", "Подбираем точные юридические термины на армянском"],
    ["Ищем на arlis.am, datalex.am, e-gov.am, cassationcourt.am…", "Опрашиваем официальные базы параллельно"],
    ["Читаем найденные документы…", "Извлекаем релевантные статьи, нормы и решения"],
    ["Формируем краткое резюме…", "Gemini готовит структурированный ответ на вашем языке"],
  ];
  let idx = 0;
  els.loadingStage.textContent = stages[0][0];
  els.loadingSub.textContent = stages[0][1];
  els.loadingPanel.classList.remove("hidden");
  clearInterval(state.loadingTimer);
  state.loadingTimer = setInterval(() => {
    idx = Math.min(idx + 1, stages.length - 1);
    els.loadingStage.textContent = stages[idx][0];
    els.loadingSub.textContent = stages[idx][1];
  }, 3200);
}

function stopLoadingAnimation() {
  clearInterval(state.loadingTimer);
  els.loadingPanel.classList.add("hidden");
}

async function runSearch(queryText) {
  const q = queryText.trim();
  if (q.length < 2) return;

  const sources = getSelectedSources();
  if (sources.length === 0) {
    showToast("Выберите хотя бы один портал для поиска");
    return;
  }

  const settings = getSettings();
  els.errorPanel.classList.add("hidden");
  els.resultsSection.classList.add("hidden");
  els.searchSubmit.disabled = true;
  startLoadingAnimation();

  try {
    const resp = await fetch("/api/search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        query: q,
        sources,
        max_results_per_source: settings.maxResults,
        use_google_grounding: settings.grounding,
        gemini_api_key: settings.apiKey || null,
        gemini_model: settings.model || null,
      }),
    });

    if (!resp.ok) {
      const errData = await resp.json().catch(() => ({}));
      throw new Error(errData.detail || `Ошибка сервера (${resp.status})`);
    }

    const data = await resp.json();
    state.lastResponse = data;
    state.activeFilter = "all";
    saveToHistory(data);
    renderResults(data);
  } catch (err) {
    els.errorPanel.textContent = `Не удалось выполнить поиск: ${err.message}`;
    els.errorPanel.classList.remove("hidden");
  } finally {
    stopLoadingAnimation();
    els.searchSubmit.disabled = false;
  }
}

function renderResults(data) {
  els.heroCopy.classList.add("hidden");
  els.examplesWrap.classList.add("hidden");
  els.resultsSection.classList.remove("hidden");

  const sec = (data.elapsed_ms / 1000).toFixed(1);
  els.overviewMeta.textContent = `${data.documents.length} док. · ${sec} сек${data.model_used ? ` · ${data.model_used}` : ""}`;
  els.overviewText.textContent = data.overview;

  // Meta bar: Armenian query + clickable per-source counters matching displayed documents
  const pills = [];
  if (data.armenian_query && data.armenian_query !== data.query) {
    pills.push(`<span class="meta-pill">HY запрос: ${escapeHtml(data.armenian_query)}</span>`);
  }
  for (const st of data.source_statuses || []) {
    if (st.status === "skipped") continue;
    const countLabel = st.status === "error" ? "ошибка" : st.found;
    const clickable = st.found > 0 ? ` data-jump-source="${escapeHtml(st.source)}" style="cursor:pointer"` : "";
    pills.push(`<span class="meta-pill"${clickable}>${escapeHtml(st.source)}: ${countLabel}</span>`);
  }
  els.searchMetaBar.innerHTML = pills.join("");
  els.searchMetaBar.querySelectorAll("[data-jump-source]").forEach((el) => {
    el.addEventListener("click", () => {
      state.activeFilter = el.dataset.jumpSource;
      renderFilterTabs(state.lastResponse.documents);
      renderDocCards(state.lastResponse.documents);
      els.resultFilters.scrollIntoView({ behavior: "smooth", block: "nearest" });
    });
  });

  renderFilterTabs(data.documents);
  renderDocCards(data.documents);
}

function renderFilterTabs(docs) {
  const counts = { all: docs.length };
  for (const d of docs) {
    counts[d.source] = (counts[d.source] || 0) + 1;
  }

  const tabs = [{ key: "all", label: "Все", count: counts.all }];
  for (const src of Object.keys(SOURCE_LABELS)) {
    if (counts[src]) {
      tabs.push({ key: src, label: src, count: counts[src] });
    }
  }

  els.resultFilters.innerHTML = tabs
    .map(
      (t) => `
      <button type="button" class="filter-tab ${state.activeFilter === t.key ? "active" : ""}" data-filter="${t.key}">
        <span>${escapeHtml(t.label)}</span>
        <span class="filter-count">(${t.count})</span>
      </button>`
    )
    .join("");

  els.resultFilters.querySelectorAll(".filter-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.activeFilter = btn.dataset.filter;
      renderFilterTabs(state.lastResponse.documents);
      renderDocCards(state.lastResponse.documents);
    });
  });
}

function renderDocCards(docs) {
  const filtered =
    state.activeFilter === "all"
      ? docs
      : docs.filter((d) => d.source === state.activeFilter);

  if (!filtered.length) {
    els.docsGrid.innerHTML = `<div class="empty-state">Документы не найдены. Попробуйте изменить формулировку или включить больше порталов.</div>`;
    return;
  }

  els.docsGrid.innerHTML = filtered
    .map((doc) => {
      const info = SOURCE_LABELS[doc.source] || { name: doc.source, cls: "source-arlis" };
      const relLabel =
        doc.relevance === "high"
          ? "Высокая релевантность"
          : doc.relevance === "medium"
            ? "Релевантно"
            : "Дополнительно";
      const relCls = doc.relevance === "high" ? "rel-high" : "rel-medium";
      const metaBits = [doc.doc_number, doc.date, doc.meta].filter(Boolean).join(" · ");
      const showOrig = doc.original_title && doc.original_title.trim() !== doc.title.trim();
      const pointsHtml =
        doc.key_points && doc.key_points.length
          ? `<ul class="doc-points">${doc.key_points.map((p) => `<li>${escapeHtml(p)}</li>`).join("")}</ul>`
          : "";

      return `
        <article class="doc-card">
          <div class="doc-top">
            <span class="source-badge ${info.cls}">${escapeHtml(info.name)}</span>
            ${relLabel ? `<span class="rel-badge ${relCls}">${relLabel}</span>` : ""}
            ${metaBits ? `<span class="doc-meta-inline">${escapeHtml(metaBits)}</span>` : ""}
          </div>

          <h3 class="doc-title">
            <a href="${escapeHtml(doc.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(doc.title)}</a>
          </h3>

          ${showOrig ? `<div class="doc-orig-title">${escapeHtml(doc.original_title)}</div>` : ""}

          <p class="doc-summary">${escapeHtml(doc.summary)}</p>

          ${pointsHtml}

          <div class="doc-footer">
            <span class="doc-url-preview" title="${escapeHtml(doc.url)}">${escapeHtml(doc.url)}</span>
            <div class="doc-actions">
              <button type="button" class="btn-secondary btn-sm copy-link-btn" data-url="${escapeHtml(doc.url)}">Копировать</button>
              <a class="btn-primary btn-sm" href="${escapeHtml(doc.url)}" target="_blank" rel="noopener noreferrer">Открыть документ ↗</a>
            </div>
          </div>
        </article>
      `;
    })
    .join("");

  els.docsGrid.querySelectorAll(".copy-link-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(btn.dataset.url);
        showToast("Ссылка скопирована");
      } catch {
        showToast("Не удалось скопировать ссылку");
      }
    });
  });
}

// History
function loadHistory() {
  try {
    return JSON.parse(localStorage.getItem(STORAGE_KEYS.history) || "[]");
  } catch {
    return [];
  }
}

function saveToHistory(response) {
  const list = loadHistory().filter((item) => item.query !== response.query);
  list.unshift({
    query: response.query,
    timestamp: new Date().toLocaleString(),
    docCount: (response.documents || []).length,
    response,
  });
  localStorage.setItem(STORAGE_KEYS.history, JSON.stringify(list.slice(0, 20)));
}

function renderHistory() {
  const list = loadHistory();
  if (!list.length) {
    els.historyList.innerHTML = `<div class="empty-state">История поисков пока пуста.</div>`;
    return;
  }
  els.historyList.innerHTML = list
    .map(
      (item, idx) => `
      <button type="button" class="history-item" data-idx="${idx}">
        <div class="history-q">${escapeHtml(item.query)}</div>
        <div class="history-meta">${escapeHtml(item.timestamp)} · документов: ${item.docCount}</div>
      </button>`
    )
    .join("");

  els.historyList.querySelectorAll(".history-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      const item = list[Number(btn.dataset.idx)];
      if (item && item.response) {
        els.queryInput.value = item.query;
        state.lastResponse = item.response;
        state.activeFilter = "all";
        renderResults(item.response);
        els.historyDrawer.classList.add("hidden");
      }
    });
  });
}

// Modals
function openSettings() {
  const s = getSettings();
  els.inputApiKey.value = s.apiKey;
  els.selectModel.value = s.model;
  els.inputMaxResults.value = String(s.maxResults);
  els.maxResultsVal.textContent = String(s.maxResults);
  els.chkGrounding.checked = s.grounding;
  els.settingsModal.classList.remove("hidden");
}

function bindEvents() {
  els.searchForm.addEventListener("submit", (e) => {
    e.preventDefault();
    runSearch(els.queryInput.value);
  });

  // Submit on Enter (Shift+Enter for newline)
  els.queryInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      runSearch(els.queryInput.value);
    }
  });

  // Source chips visual state
  document.querySelectorAll(".source-chip input").forEach((chk) => {
    chk.addEventListener("change", () => {
      chk.closest(".source-chip").classList.toggle("active", chk.checked);
    });
  });

  // Example chips
  document.querySelectorAll(".example-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      els.queryInput.value = btn.dataset.q;
      runSearch(btn.dataset.q);
    });
  });

  // Brand reset
  $("brandReset").addEventListener("click", (e) => {
    e.preventDefault();
    els.heroCopy.classList.remove("hidden");
    els.examplesWrap.classList.remove("hidden");
    els.resultsSection.classList.add("hidden");
    els.errorPanel.classList.add("hidden");
    els.queryInput.focus();
  });

  // Topbar buttons
  $("btnTheme").addEventListener("click", toggleTheme);
  $("btnSettings").addEventListener("click", openSettings);
  $("btnOpenSettingsFromBanner").addEventListener("click", openSettings);
  $("btnPhone").addEventListener("click", () => els.phoneModal.classList.remove("hidden"));
  $("btnHistory").addEventListener("click", () => {
    renderHistory();
    els.historyDrawer.classList.remove("hidden");
  });

  // Settings actions
  els.inputMaxResults.addEventListener("input", () => {
    els.maxResultsVal.textContent = els.inputMaxResults.value;
  });

  $("btnSaveSettings").addEventListener("click", () => {
    localStorage.setItem(STORAGE_KEYS.apiKey, els.inputApiKey.value.trim());
    localStorage.setItem(STORAGE_KEYS.model, els.selectModel.value);
    localStorage.setItem(STORAGE_KEYS.maxResults, els.inputMaxResults.value);
    localStorage.setItem(STORAGE_KEYS.grounding, String(els.chkGrounding.checked));
    updateApiIndicator();
    els.settingsModal.classList.add("hidden");
    showToast("Настройки сохранены");
  });

  $("btnClearKey").addEventListener("click", () => {
    els.inputApiKey.value = "";
    localStorage.removeItem(STORAGE_KEYS.apiKey);
    updateApiIndicator();
    showToast("Ключ удалён из браузера");
  });

  // Phone copy LAN URL
  $("btnCopyLan").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(state.lanUrl);
      showToast("Адрес скопирован");
    } catch {
      showToast("Не удалось скопировать");
    }
  });

  // Clear history
  $("btnClearHistory").addEventListener("click", () => {
    localStorage.removeItem(STORAGE_KEYS.history);
    renderHistory();
    showToast("История очищена");
  });

  // Close buttons & backdrop click
  document.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => $(btn.dataset.close).classList.add("hidden"));
  });

  [els.settingsModal, els.phoneModal, els.historyDrawer].forEach((backdrop) => {
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) backdrop.classList.add("hidden");
    });
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      els.settingsModal.classList.add("hidden");
      els.phoneModal.classList.add("hidden");
      els.historyDrawer.classList.add("hidden");
    }
  });
}

initTheme();
bindEvents();
updateApiIndicator();
fetchHealth();

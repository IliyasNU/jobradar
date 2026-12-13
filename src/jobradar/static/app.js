"use strict";
// JobRadar web version. Plain DOM APIs only: all source data is inserted as text, never HTML.
(() => {
  const PAGE = 20;
  const VIEWS = ["feed", "saved", "hidden", "sources"];
  const CATEGORIES = ["backend", "ml_ai", "data_science", "data_analyst", "data_engineering"];
  const defaultPreferences = () => ({ categories: [...CATEGORIES], place: null, no_experience: false, minimum_score: 70 });
  const KIND_LABELS = {
    youngjunior: "Young&Junior",
    greenhouse: "Greenhouse", lever: "Lever", ashby: "Ashby", smartrecruiters: "SmartRecruiters",
    wordpress: "Карьерный сайт", hh: "HeadHunter", himalayas: "Himalayas", jobicy: "Jobicy",
    rss: "RSS", telegram: "Telegram", linkedin_search: "LinkedIn (поисковый индекс)",
  };
  const STATES = {
    ok: "Работает", partial: "Частично", failed: "Ошибка", cooldown: "Пауза по лимиту",
    not_due: "Ждёт интервала", running: "Идёт", interrupted: "Прерван", already_running: "Уже идёт",
  };

  const $ = (id) => document.getElementById(id);
  const state = {
    view: "feed",
    tz: "Asia/Almaty",
    overview: null,
    preferences: null,
    preferenceDirty: false,
    preferenceDraft: defaultPreferences(),
    filters: { q: "", sort: "best", place: "", min: null, unseen: false },
    lists: {
      feed: { offset: 0, total: 0, seq: 0 },
      saved: { offset: 0, total: 0, seq: 0 },
      hidden: { offset: 0, total: 0, seq: 0 },
    },
    counts: { feed: null, saved: null, hidden: null },
  };

  class AuthError extends Error {}
  class ApiError extends Error {
    constructor(status, detail) {
      super(detail || `HTTP ${status}`);
      this.status = status;
    }
  }

  async function api(path, { method = "GET", body, keepalive = false } = {}) {
    const headers = { "X-JobRadar-Web": "1" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const response = await fetch(path, {
      method, headers, keepalive, credentials: "same-origin", cache: "no-store",
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (response.status === 401 && !path.startsWith("/web/login")) {
      showLogin();
      throw new AuthError("unauthorized");
    }
    if (!response.ok) {
      let detail;
      try { detail = (await response.json()).detail; } catch { /* not JSON */ }
      throw new ApiError(response.status, typeof detail === "string" ? detail : undefined);
    }
    return response.status === 204 ? null : response.json();
  }

  // Element builder: attributes, event handlers (on*), and text/Node children.
  function h(tag, attrs = {}, ...children) {
    const el = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") el.className = value;
      else if (key === "text") el.textContent = value;
      else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
      else el.setAttribute(key, value === true ? "" : String(value));
    }
    for (const child of children.flat()) {
      if (child === null || child === undefined || child === false) continue;
      el.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return el;
  }

  function safeUrl(value) {
    try {
      const url = new URL(value);
      return url.protocol === "https:" || url.protocol === "http:" ? url.href : null;
    } catch {
      return null;
    }
  }

  function extLink(url, text, cls) {
    const href = safeUrl(url);
    if (!href) return h("span", { class: cls }, text);
    return h("a", { href, target: "_blank", rel: "noopener noreferrer", class: cls }, text);
  }

  const formatters = {};
  function fmt(kind, iso) {
    if (!iso) return "—";
    const options = {
      date: { day: "2-digit", month: "2-digit", year: "numeric" },
      datetime: { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" },
      short: { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" },
      time: { hour: "2-digit", minute: "2-digit" },
    }[kind];
    const key = `${kind}|${state.tz}`;
    formatters[key] ||= new Intl.DateTimeFormat("ru-RU", { ...options, timeZone: state.tz });
    const date = new Date(iso);
    return Number.isNaN(date.getTime()) ? "—" : formatters[key].format(date);
  }

  function daysAgo(iso) {
    const days = Math.floor((Date.now() - Date.parse(iso)) / 86_400_000);
    return days <= 0 ? "сегодня" : days === 1 ? "вчера" : `${days} дн. назад`;
  }

  function minutesAgo(iso) {
    if (!iso) return "ещё не было";
    const minutes = Math.round((Date.now() - Date.parse(iso)) / 60_000);
    if (minutes < 1) return "только что";
    if (minutes < 60) return `${minutes} мин назад`;
    if (minutes < 48 * 60) return `${Math.round(minutes / 60)} ч назад`;
    return fmt("datetime", iso);
  }

  function plural(n, one, few, many) {
    const mod10 = n % 10, mod100 = n % 100;
    if (mod10 === 1 && mod100 !== 11) return one;
    if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
    return many;
  }

  let toastTimer;
  function toast(text) {
    const el = $("toast");
    el.textContent = text;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.hidden = true; }, 3500);
  }

  function failed(error, what) {
    if (error instanceof AuthError) return;
    toast(`${what}: ${error.message || "ошибка сети"}`);
  }

  // ---------- Sign-in ----------
  function showLogin(message) {
    $("boot").hidden = true;
    $("app").hidden = true;
    $("login").hidden = false;
    const error = $("login-error");
    error.hidden = !message;
    error.textContent = message || "";
    $("login-key").focus();
  }

  async function submitLogin(event) {
    event.preventDefault();
    const key = $("login-key").value.trim();
    if (!key) return showLogin("Введите ключ доступа.");
    const button = event.submitter || $("login-form").querySelector("button");
    button.disabled = true;
    try {
      await api("/web/login", { method: "POST", body: { key } });
      $("login-key").value = "";
      await startApp();
    } catch (error) {
      showLogin(error.status === 401 ? "Неверный ключ." : `Не удалось войти: ${error.message}`);
    } finally {
      button.disabled = false;
    }
  }

  async function boot() {
    const match = location.hash.match(/^#login=([A-Za-z0-9._-]{10,200})$/);
    if (match) {
      history.replaceState(null, "", location.pathname + "#feed");
      try {
        await api("/web/login", { method: "POST", body: { token: match[1] } });
      } catch {
        return showLogin("Ссылка недействительна, устарела или уже использована. Запросите новую командой /web.");
      }
    } else {
      const session = await api("/web/session").catch(() => ({ authenticated: false }));
      if (!session.authenticated) return showLogin();
    }
    await startApp();
  }

  async function startApp() {
    $("boot").hidden = true;
    $("login").hidden = true;
    $("app").hidden = false;
    restoreFilters();
    try {
      await loadOverview();
    } catch (error) {
      failed(error, "Не удалось загрузить состояние");
    }
    try {
      await loadPreferences();
    } catch (error) {
      setPreferenceStatus("Не удалось загрузить фильтры. Обновите страницу перед изменением.", true);
      $("preferences-save").disabled = $("preferences-reset").disabled = true;
      failed(error, "Не удалось загрузить фильтры");
    }
    route();
  }

  // ---------- Header / overview ----------
  async function loadOverview() {
    const data = await api("/api/v1/overview");
    state.overview = data;
    state.tz = data.timezone || state.tz;
    const worker = $("worker-pill");
    worker.className = `pill ${data.worker_alive ? "ok" : "bad"}`;
    worker.textContent = data.worker_alive ? "Сервис работает" : "Нет сигнала от фонового процесса";
    const notes = data.notifications;
    const toggle = $("pause-toggle");
    toggle.disabled = !notes.enabled;
    toggle.setAttribute("aria-pressed", String(notes.paused));
    if (!notes.enabled) {
      toggle.className = "pill pill-button bad";
      toggle.textContent = "Уведомления выключены в .env";
    } else {
      toggle.className = `pill pill-button ${notes.paused ? "warn" : "ok"}`;
      toggle.textContent = notes.paused ? "Уведомления: пауза" : "Уведомления: включены";
      toggle.title = notes.paused ? "Нажмите, чтобы включить" : "Нажмите, чтобы поставить на паузу";
    }
    $("next-window").textContent =
      notes.enabled && !notes.paused ? `Следующая рассылка: ${fmt("short", notes.next_window)}` : "";
    fillScores(data.thresholds);
  }

  async function togglePause() {
    const paused = $("pause-toggle").getAttribute("aria-pressed") === "true";
    try {
      await api("/api/v1/notifications/paused", { method: "PUT", body: { paused: !paused } });
      await loadOverview();
      toast(paused ? "Автоуведомления включены" : "Автоуведомления на паузе. Сбор продолжается.");
    } catch (error) {
      failed(error, "Не удалось переключить уведомления");
    }
  }

  function fillScores(thresholds) {
    const select = $("min-score");
    if (select.options.length) return;
    const values = [...new Set([thresholds.store, 60, 65, thresholds.notify, 75, 80, 85, 90, state.preferenceDraft.minimum_score])]
      .filter((v) => v >= thresholds.store && v <= 100)
      .sort((a, b) => a - b);
    for (const value of values) {
      const suffix = value === thresholds.notify ? " (как в Telegram)" : "";
      select.append(h("option", { value }, `${value}${suffix}`));
    }
    if (state.filters.min === null || !values.includes(state.filters.min)) {
      state.filters.min = thresholds.notify;
    }
    select.value = String(state.filters.min);
  }

  // ---------- Routing ----------
  function route() {
    const view = location.hash.slice(1);
    state.view = VIEWS.includes(view) ? view : "feed";
    for (const tab of document.querySelectorAll(".tab")) {
      const active = tab.dataset.view === state.view;
      tab.setAttribute("aria-selected", String(active));
      tab.tabIndex = active ? 0 : -1;
    }
    for (const name of VIEWS) $(`view-${name}`).hidden = name !== state.view;
    if (state.view === "sources") loadSources();
    else loadList(state.view, true);
    refreshCounts();
  }

  function setCount(view, total) {
    state.counts[view] = total;
    const el = document.querySelector(`[data-count="${view}"]`);
    if (el) el.textContent = total === null ? "" : String(total);
  }

  async function refreshCounts() {
    for (const view of ["saved", "hidden"]) {
      if (view === state.view) continue;
      api(`/api/v1/cards?view=${view}&limit=1`).then((d) => setCount(view, d.total)).catch(() => {});
    }
  }

  // ---------- Filters ----------
  function restoreFilters() {
    try {
      const saved = JSON.parse(localStorage.getItem("jobradar.filters") || "{}");
      if (typeof saved.q === "string") state.filters.q = saved.q.slice(0, 60);
      if (["best", "latest"].includes(saved.sort)) state.filters.sort = saved.sort;
      state.filters.unseen = saved.unseen === true;
    } catch { /* ignore broken storage */ }
    $("q").value = state.filters.q;
    $("unseen").checked = state.filters.unseen;
    syncFilterButtons();
  }

  function saveFilters() {
    const { q, sort, unseen } = state.filters;
    try { localStorage.setItem("jobradar.filters", JSON.stringify({ q, sort, unseen })); } catch { /* private mode */ }
  }

  function syncFilterButtons() {
    for (const b of document.querySelectorAll("[data-sort]")) {
      b.setAttribute("aria-checked", String(b.dataset.sort === state.filters.sort));
    }
    for (const b of document.querySelectorAll("[data-place]")) {
      b.setAttribute("aria-checked", String(b.dataset.place === (state.preferenceDraft.place || "")));
    }
  }

  function filtersChanged() {
    saveFilters();
    syncFilterButtons();
    loadList("feed", true);
  }

  function setPreferenceStatus(message, error = false) {
    const status = $("preferences-status");
    status.textContent = message;
    status.className = error ? "small error" : "muted small";
  }

  function syncPreferences() {
    const prefs = state.preferenceDraft;
    for (const checkbox of document.querySelectorAll("[data-category]")) {
      checkbox.checked = prefs.categories.includes(checkbox.dataset.category);
      checkbox.disabled = checkbox.checked && prefs.categories.length === 1;
    }
    $("no-experience").checked = prefs.no_experience;
    const score = $("min-score");
    if (![...score.options].some((option) => Number(option.value) === prefs.minimum_score)) {
      score.append(h("option", { value: prefs.minimum_score }, String(prefs.minimum_score)));
    }
    score.value = String(prefs.minimum_score);
    syncFilterButtons();
  }

  function preferencesEdited() {
    state.preferenceDirty = true;
    syncPreferences();
    setPreferenceStatus("Есть изменения — нажмите «Сохранить фильтры».");
  }

  async function loadPreferences() {
    state.preferences = await api("/api/v1/preferences");
    state.preferenceDraft = { ...state.preferences, categories: [...state.preferences.categories] };
    state.filters.place = state.preferences.place || "";
    state.filters.min = state.preferences.minimum_score;
    state.preferenceDirty = false;
    syncPreferences();
    const threshold = Math.max(state.overview?.thresholds.notify || 70, state.preferences.minimum_score);
    $("preferences-save").disabled = $("preferences-reset").disabled = false;
    setPreferenceStatus(`Сохранено. Автоуведомления — от ${threshold} баллов.`);
  }

  async function applyPreferences(reset = false) {
    if (!reset && !state.preferenceDraft.categories.length) {
      setPreferenceStatus("Выберите хотя бы одно направление.", true);
      return;
    }
    const save = $("preferences-save"), clear = $("preferences-reset");
    save.disabled = clear.disabled = true;
    try {
      const body = reset ? defaultPreferences() : state.preferenceDraft;
      await api("/api/v1/preferences", { method: "PUT", body });
      await loadPreferences();
      $("random-slot").replaceChildren();
      await loadList("feed", true);
      toast("Фильтры сохранены для просмотра и уведомлений.");
    } catch (error) {
      if (!(error instanceof AuthError)) setPreferenceStatus(`Не удалось сохранить: ${error.message}`, true);
    } finally {
      save.disabled = clear.disabled = false;
    }
  }

  function feedQuery(offset) {
    const f = state.filters;
    const params = new URLSearchParams({ view: "feed", limit: PAGE, offset, sort: f.sort });
    if (f.q.trim()) params.set("keyword", f.q.trim());
    if (f.unseen) params.set("unseen", "true");
    return params;
  }

  // ---------- Lists ----------
  async function loadList(view, reset) {
    const list = state.lists[view];
    const container = $(`${view}-list`);
    const more = $(`${view}-more`);
    const summary = $(`${view}-summary`);
    if (reset) list.offset = 0;
    const seq = ++list.seq;
    const params = view === "feed"
      ? feedQuery(list.offset)
      : new URLSearchParams({ view, limit: PAGE, offset: list.offset });
    more.disabled = true;
    if (reset) summary.textContent = "Загрузка…";
    let page;
    try {
      page = await api(`/api/v1/cards?${params}`);
    } catch (error) {
      if (seq === list.seq) summary.textContent = "";
      more.disabled = false;
      return failed(error, "Не удалось загрузить вакансии");
    }
    if (seq !== list.seq) return; // a newer request replaced this one
    if (reset) container.replaceChildren();
    for (const card of page.items) container.append(renderCard(card, view));
    list.offset += page.items.length;
    list.total = page.total;
    setCount(view, page.total);
    more.hidden = list.offset >= page.total;
    more.disabled = false;
    summary.textContent = summaryText(view, page.total, list.offset);
    if (!page.total) container.replaceChildren(emptyState(view));
  }

  function summaryText(view, total, shown) {
    if (!total) return "";
    const noun = plural(total, "вакансия", "вакансии", "вакансий");
    if (view === "feed") {
      const base = `Найдено ${total} ${noun}`;
      return shown < total ? `${base}, показано ${shown}` : base;
    }
    return view === "saved" ? `В избранном: ${total}` : `Скрыто: ${total}. Они не попадают в ленту и уведомления.`;
  }

  function emptyState(view) {
    const text = {
      feed: "Подходящих актуальных вакансий нет. Попробуйте снизить порог совпадения, убрать фильтры или сбросить поиск. Сбор продолжается автоматически.",
      saved: "Избранное пусто. Нажмите «В избранное» на карточке вакансии.",
      hidden: "Скрытых вакансий нет.",
    }[view];
    return h("div", { class: "empty" }, text);
  }

  // ---------- Card ----------
  function scoreClass(score) {
    return score >= 85 ? "great" : score >= 70 ? "good" : "maybe";
  }

  function scoreLabel(score) {
    return score >= 85 ? "Отличное" : score >= 70 ? "Хорошее" : "Возможное";
  }

  function salaryText(v) {
    const from = v.salary_from === null || v.salary_from === undefined ? null : Number(v.salary_from);
    const to = v.salary_to === null || v.salary_to === undefined ? null : Number(v.salary_to);
    if (from === null && to === null) return null;
    const n = (x) => x.toLocaleString("ru-RU", { maximumFractionDigits: 0 });
    let text = from !== null && to !== null ? `${n(from)}–${n(to)}` : from !== null ? `от ${n(from)}` : `до ${n(to)}`;
    if (v.salary_currency) text += ` ${v.salary_currency}`;
    if (v.salary_gross === true) text += " (до налогов)";
    else if (v.salary_gross === false) text += " (на руки)";
    return text;
  }

  function fact(term, ...value) {
    return h("div", {}, h("dt", {}, term), h("dd", {}, ...value));
  }

  function markOpened(card, v) {
    api(`/api/v1/vacancies/${v.id}/opened`, { method: "POST", keepalive: true }).catch(() => {});
    v.seen = true;
    card.querySelector(".badge.new")?.remove();
  }

  function renderCard(v, view, extra = "") {
    const card = h("article", {
      class: `card${v.is_active ? "" : " is-closed"}${extra ? ` ${extra}` : ""}`,
      "data-id": v.id,
    });
    const badges = h("span", { class: "badges" },
      !v.seen && view === "feed" ? h("span", { class: "badge new" }, "Новая") : null,
      !v.is_active ? h("span", { class: "badge closed" }, "Закрыта") : null,
    );
    const title = extLink(v.url, v.title);
    if (title.tagName === "A") title.addEventListener("click", () => markOpened(card, v));
    const metaParts = [v.company, v.location, v.employment_format,
      v.experience_requirement ? `Опыт: ${v.experience_requirement}` : null].filter(Boolean);

    card.append(h("div", { class: "card-head" },
      h("div", { class: `score ${scoreClass(v.relevance_score)}`, title: `${scoreLabel(v.relevance_score)} совпадение` },
        String(v.relevance_score), h("small", {}, scoreLabel(v.relevance_score))),
      h("div", {},
        h("h3", {}, title, badges),
        metaParts.length ? h("p", { class: "meta" }, metaParts.join(" · ")) : null),
    ));

    const salary = salaryText(v);
    if (salary) card.append(h("p", { class: "salary" }, `💰 ${salary}`));
    if (v.skills?.length) card.append(h("ul", { class: "skills" }, v.skills.slice(0, 20).map((s) => h("li", {}, s))));
    if (v.matching_reason) card.append(h("p", { class: "reason" }, `✅ ${v.matching_reason}`));

    const source = v.source_home ? extLink(v.source_home, v.source_label) : h("span", {}, v.source_label);
    const facts = h("dl", { class: "facts" },
      fact("Опубликовано", v.published_at
        ? `${fmt("date", v.published_at)} · ${daysAgo(v.published_at)}`
        : "дата не указана источником"),
      fact("Обнаружено JobRadar", fmt("datetime", v.collected_at)),
      fact("Источник", source),
    );
    if (v.also?.length) {
      const links = [];
      v.also.forEach((other, i) => {
        if (i) links.push(", ");
        links.push(extLink(other.url, other.label));
      });
      facts.append(fact("Также опубликовано", ...links));
    }
    card.append(facts);
    if (v.source === "linkedin_search") {
      card.append(h("p", { class: "note" }, "Найдено в поисковом индексе. Актуальность проверьте на LinkedIn."));
    }
    if (v.description) {
      const text = v.description.length > 6000 ? `${v.description.slice(0, 6000)}…` : v.description;
      card.append(h("details", { class: "desc" }, h("summary", {}, "Описание"), h("div", { class: "desc-text" }, text)));
    }

    const actions = h("div", { class: "actions" });
    const open = extLink(v.url, "Открыть вакансию ↗", "btn primary");
    if (open.tagName === "A") open.addEventListener("click", () => markOpened(card, v));
    actions.append(open);
    if (view === "hidden") {
      actions.append(h("button", { type: "button", class: "btn", onclick: () => setHidden(card, v, view, false) }, "Вернуть в ленту"));
    } else {
      const save = h("button", { type: "button", class: "btn", "aria-pressed": String(v.saved) });
      const paint = () => {
        save.textContent = v.saved ? "★ В избранном" : "☆ В избранное";
        save.setAttribute("aria-pressed", String(v.saved));
      };
      paint();
      save.addEventListener("click", () => toggleSaved(save, v, paint));
      actions.append(save,
        h("button", { type: "button", class: "btn ghost", onclick: () => setHidden(card, v, view, true) }, "Скрыть"));
    }
    card.append(actions);
    return card;
  }

  async function toggleSaved(button, v, paint) {
    button.disabled = true;
    try {
      const result = await api(`/api/v1/vacancies/${v.id}/saved`, { method: "PUT", body: { saved: !v.saved } });
      v.saved = result.saved;
      paint();
      if (state.counts.saved !== null) setCount("saved", state.counts.saved + (v.saved ? 1 : -1));
      toast(v.saved ? "Сохранено в избранное" : "Убрано из избранного");
    } catch (error) {
      failed(error, "Не удалось сохранить");
    } finally {
      button.disabled = false;
    }
  }

  async function setHidden(card, v, view, hidden) {
    try {
      await api(`/api/v1/vacancies/${v.id}/hidden`, { method: "PUT", body: { hidden } });
    } catch (error) {
      return failed(error, hidden ? "Не удалось скрыть" : "Не удалось вернуть");
    }
    v.hidden = hidden;
    if (state.counts.hidden !== null) setCount("hidden", state.counts.hidden + (hidden ? 1 : -1));
    if (view === "feed" && state.counts.feed !== null) setCount("feed", state.counts.feed + (hidden ? -1 : 1));
    const undo = h("button", { type: "button", class: "btn small" }, hidden ? "Вернуть" : "Скрыть снова");
    const placeholder = h("div", { class: "placeholder" },
      h("span", {}, `${hidden ? "Скрыто" : "Возвращено в ленту"}: ${v.title}`), undo);
    undo.addEventListener("click", async () => {
      try {
        await api(`/api/v1/vacancies/${v.id}/hidden`, { method: "PUT", body: { hidden: !hidden } });
      } catch (error) {
        return failed(error, "Не удалось отменить");
      }
      v.hidden = !hidden;
      if (state.counts.hidden !== null) setCount("hidden", state.counts.hidden + (hidden ? -1 : 1));
      if (view === "feed" && state.counts.feed !== null) setCount("feed", state.counts.feed + (hidden ? 1 : -1));
      placeholder.replaceWith(renderCard(v, view, card.classList.contains("is-random") ? "is-random" : ""));
    });
    card.replaceWith(placeholder);
  }

  async function showRandom() {
    const slot = $("random-slot");
    try {
      const v = await api("/api/v1/cards/random");
      const card = renderCard(v, "feed", "is-random");
      const close = h("button", { type: "button", class: "btn ghost small", onclick: () => slot.replaceChildren() }, "Закрыть");
      card.querySelector(".actions").append(close);
      slot.replaceChildren(card);
      card.scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (error) {
      if (error.status === 404) {
        slot.replaceChildren();
        toast("Новых вакансий по этим фильтрам пока нет. Поиск продолжается.");
      }
      else failed(error, "Не удалось получить вакансию");
    }
  }

  // ---------- Sources ----------
  function sourceLabel(source, labels) {
    if (labels?.[source]) return labels[source];
    const kind = source.split(":")[0];
    return KIND_LABELS[kind] || source;
  }

  async function loadSources() {
    let status, runs;
    try {
      [status, runs] = await Promise.all([api("/api/v1/sources"), api("/api/v1/collections?limit=10")]);
      await loadOverview();
    } catch (error) {
      return failed(error, "Не удалось загрузить источники");
    }
    const stats = state.overview.stats;
    $("kpis").replaceChildren(
      kpi(stats.total_collected, "вакансий в базе"),
      kpi(stats.relevant, `подходящих сейчас (от ${state.overview.thresholds.notify})`),
      kpi(stats.notifications_delivered, "отправлено в Telegram"),
      kpi(minutesAgo(stats.last_successful_collection), "последний успешный сбор"),
    );
    $("collect-info").textContent =
      `Автосбор каждые ${state.overview.collection_interval_minutes} мин. Кнопка запускает внеплановый сбор: ` +
      "интервалы источников, паузы после ошибок и лимит Brave соблюдаются.";
    renderBrave(status.linkedin);
    renderHealth(status);
    renderChannels(status.telegram);
    renderRuns(runs);
  }

  function kpi(value, label) {
    return h("div", { class: "kpi" }, h("b", {}, String(value)), h("span", {}, label));
  }

  function renderBrave(linkedin) {
    const box = $("brave");
    const budget = linkedin.budget;
    const ready = linkedin.enabled && linkedin.search_key_configured;
    const used = budget.requests_reserved;
    const pct = Math.min(100, Math.round((used / budget.request_limit) * 100));
    box.replaceChildren(
      h("p", { class: "muted" }, ready ? "Включено. Расход ограничен общим лимитером." : "Не настроено."),
      h("div", { class: "meter", role: "meter", "aria-valuemin": 0, "aria-valuemax": budget.request_limit, "aria-valuenow": used, "aria-label": "Запросы Brave за 31 день" },
        h("span")),
      h("p", {}, `${used} из ${budget.request_limit} запросов за ${budget.window_days} дн. · осталось ${budget.remaining}`),
      h("p", { class: "muted small" },
        `Сбор раз в ${budget.collection_interval_hours} ч. Следующий: ${budget.next_collection_at ? fmt("datetime", budget.next_collection_at) : "при ближайшем сборе"}.`),
    );
    // Width set through CSSOM: CSP forbids inline style attributes.
    box.querySelector(".meter span").style.width = `${pct}%`;
  }

  function renderHealth(status) {
    const table = $("health");
    const health = status.health || {};
    const labels = status.labels || {};
    const rows = Object.entries(health).sort((a, b) =>
      sourceLabel(a[0], labels).localeCompare(sourceLabel(b[0], labels), "ru"));
    const head = h("tr", {}, ["Источник", "Статус", "Попытка", "Успех", "Получено / свежих / новых подходящих", "Следующая"]
      .map((t, i) => h("th", { scope: "col", class: i >= 2 ? "num" : null }, t)));
    const body = rows.map(([source, e]) => h("tr", {},
      h("td", {}, sourceLabel(source, labels),
        (e.status === "failed" || e.status === "cooldown") && e.last_error ? h("span", { class: "err" }, String(e.last_error).slice(0, 160)) : null),
      h("td", {}, h("span", { class: `state ${e.status}` }, STATES[e.status] || e.status || "—")),
      h("td", { class: "num" }, fmt("short", e.last_attempt_at)),
      h("td", { class: "num" }, fmt("short", e.last_success_at)),
      h("td", { class: "num" }, `${e.fetched ?? e.collected ?? 0} / ${e.collected ?? 0} / ${e.new_matching ?? 0}`),
      h("td", { class: "num" }, e.next_attempt_at ? fmt("short", e.next_attempt_at) : "в ближайший сбор"),
    ));
    if (!rows.length) body.push(h("tr", {}, h("td", { colspan: 6 }, "Сбор ещё не выполнялся.")));
    table.replaceChildren(h("thead", {}, head), h("tbody", {}, body));
  }

  function renderChannels(telegram) {
    state.telegram = telegram;
    $("reader").textContent = telegram.account_reader_configured
      ? "Чтение истории каналов через аккаунт подключено."
      : "Чтение истории не настроено: бот видит только каналы, куда он добавлен.";
    const list = $("channels");
    list.replaceChildren(...telegram.channels.map((name) => {
      const shown = name.startsWith("-") ? name : `@${name}`;
      return h("li", {}, shown, h("button", {
        type: "button", "aria-label": `Убрать ${shown}`, title: "Убрать",
        onclick: () => changeChannel(name, true),
      }, "×"));
    }));
    if (!telegram.channels.length) list.append(h("li", {}, "Список пуст"));
  }

  async function changeChannel(channel, remove) {
    const error = $("channel-error");
    error.hidden = true;
    if (remove && !confirm(`Убрать канал ${channel.startsWith("-") ? channel : `@${channel}`} из поиска?`)) return;
    try {
      const result = await api("/api/v1/sources/telegram-channels", { method: "POST", body: { channel, remove } });
      renderChannels({ ...state.telegram, channels: result.channels });
      if (!remove) $("channel-input").value = "";
      toast(remove ? "Канал убран" : "Канал добавлен");
    } catch (e) {
      if (e.status === 422) {
        error.textContent = "Укажите username канала (5–32 символа: латиница, цифры, _) или ID вида -100…";
        error.hidden = false;
      } else {
        failed(e, "Не удалось изменить список каналов");
      }
    }
  }

  function renderRuns(runs) {
    const numeric = new Set([0, 1, 3, 4]);
    const head = h("tr", {}, ["Начало", "Длительность", "Статус", "Получено", "Сохранено", "Ошибка"]
      .map((t, i) => h("th", { scope: "col", class: numeric.has(i) ? "num" : null }, t)));
    const body = runs.map((run) => {
      const seconds = run.finished_at ? Math.max(0, Math.round((Date.parse(run.finished_at) - Date.parse(run.started_at)) / 1000)) : null;
      return h("tr", {},
        h("td", { class: "num" }, fmt("short", run.started_at)),
        h("td", { class: "num" }, seconds === null ? "—" : seconds < 120 ? `${seconds} с` : `${Math.round(seconds / 60)} мин`),
        h("td", {}, h("span", { class: `state ${run.status}` }, STATES[run.status] || run.status)),
        h("td", { class: "num" }, String(run.collected)),
        h("td", { class: "num" }, String(run.stored)),
        h("td", {}, run.error_type || ""),
      );
    });
    if (!runs.length) body.push(h("tr", {}, h("td", { colspan: 6 }, "Сборов ещё не было.")));
    $("runs").replaceChildren(h("thead", {}, head), h("tbody", {}, body));
  }

  async function collectNow() {
    const button = $("collect");
    const result = $("collect-result");
    button.disabled = true;
    button.textContent = "Идёт сбор… (может занять несколько минут)";
    result.textContent = "";
    try {
      const r = await api("/api/v1/collect", { method: "POST" });
      if (r.status === "already_running") {
        result.textContent = "Сбор уже идёт в фоне. Обновите страницу через пару минут.";
      } else {
        const head = r.status === "ok" ? "Готово" : "Готово частично: часть источников с ошибкой";
        result.textContent = `${head}. Получено ${r.collected}, сохранено ${r.stored}, новых подходящих ${r.new_matching ?? 0}.`;
      }
      await loadSources();
      state.counts.feed = null;
    } catch (error) {
      if (error.status === 502) result.textContent = "Все источники сейчас недоступны. Подробности в таблице диагностики.";
      else failed(error, "Сбор не выполнен");
    } finally {
      button.disabled = false;
      button.textContent = "Запустить сбор сейчас";
    }
  }

  // ---------- Events ----------
  function bind() {
    $("login-form").addEventListener("submit", submitLogin);
    $("logout").addEventListener("click", async () => {
      await api("/web/logout", { method: "POST" }).catch(() => {});
      showLogin();
    });
    $("pause-toggle").addEventListener("click", togglePause);
    window.addEventListener("hashchange", route);
    for (const tab of document.querySelectorAll(".tab")) {
      tab.addEventListener("click", () => { location.hash = tab.dataset.view; });
      tab.addEventListener("keydown", (event) => {
        if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
        const tabs = [...document.querySelectorAll(".tab")];
        const next = tabs[(tabs.indexOf(tab) + (event.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length];
        next.focus();
        location.hash = next.dataset.view;
      });
    }
    let debounce;
    $("q").addEventListener("input", () => {
      clearTimeout(debounce);
      debounce = setTimeout(() => {
        state.filters.q = $("q").value.slice(0, 60);
        filtersChanged();
      }, 350);
    });
    $("filters").addEventListener("submit", (event) => {
      event.preventDefault();
      clearTimeout(debounce);
      state.filters.q = $("q").value.slice(0, 60);
      filtersChanged();
    });
    for (const b of document.querySelectorAll("[data-sort]")) {
      b.addEventListener("click", () => { state.filters.sort = b.dataset.sort; filtersChanged(); });
    }
    for (const b of document.querySelectorAll("[data-place]")) {
      b.addEventListener("click", () => {
        state.preferenceDraft.place = b.dataset.place || null;
        preferencesEdited();
      });
    }
    $("min-score").addEventListener("change", () => {
      state.preferenceDraft.minimum_score = Number($("min-score").value);
      preferencesEdited();
    });
    for (const checkbox of document.querySelectorAll("[data-category]")) {
      checkbox.addEventListener("change", () => {
        state.preferenceDraft.categories = [...document.querySelectorAll("[data-category]:checked")]
          .map((input) => input.dataset.category);
        preferencesEdited();
      });
    }
    $("no-experience").addEventListener("change", () => {
      state.preferenceDraft.no_experience = $("no-experience").checked;
      preferencesEdited();
    });
    $("preferences-save").addEventListener("click", () => applyPreferences());
    $("preferences-reset").addEventListener("click", () => applyPreferences(true));
    $("unseen").addEventListener("change", () => {
      state.filters.unseen = $("unseen").checked;
      filtersChanged();
    });
    $("random").addEventListener("click", showRandom);
    for (const view of ["feed", "saved", "hidden"]) {
      $(`${view}-more`).addEventListener("click", () => loadList(view, false));
    }
    $("collect").addEventListener("click", collectNow);
    $("channel-form").addEventListener("submit", (event) => {
      event.preventDefault();
      const value = $("channel-input").value.trim();
      if (value) changeChannel(value, false);
    });
    document.addEventListener("keydown", (event) => {
      const typing = ["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement?.tagName);
      if (event.key === "/" && !typing && !$("app").hidden) {
        event.preventDefault();
        location.hash = "feed";
        $("q").focus();
      }
    });
    setInterval(() => {
      if (document.visibilityState === "visible" && !$("app").hidden) {
        loadOverview().catch(() => {});
        if (!state.preferenceDirty) {
          const previous = JSON.stringify(state.preferences);
          loadPreferences().then(() => {
            if (previous !== JSON.stringify(state.preferences) && state.view === "feed") loadList("feed", true);
          }).catch(() => {});
        }
      }
    }, 60_000);
  }

  bind();
  boot();
})();

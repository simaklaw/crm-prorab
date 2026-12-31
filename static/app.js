/* СтройCRM — клиент. PDF.js и OCR локальны; DaData вызывается только по явному запросу владельца. */
"use strict";

const state = {
  me: null, company: null,
  project: null, tab: "estimate",
  voice: null,
  recorder: null, recChunks: [], recBlob: null, recStream: null,
};

const app = document.getElementById("app");
const modalRoot = document.getElementById("modal-root");
let modalReturnFocus = null;
let pdfViewerCleanup = null;
let ocrWorkerCleanup = null;

/* ---------- утилиты ---------- */

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function money(kop) {
  const value = Math.trunc(Number(kop) || 0);
  const sign = value < 0 ? "−" : "";
  const absolute = Math.abs(value);
  const rub = Math.floor(absolute / 100), k = absolute % 100;
  const s = rub.toLocaleString("ru-RU");
  return k === 0 ? `${sign}${s} ₽` : `${sign}${s},${String(k).padStart(2, "0")} ₽`;
}

function qty(milli) {
  const v = milli / 1000;
  return v.toLocaleString("ru-RU", { maximumFractionDigits: 3 });
}

function fmtDate(iso) {
  if (!iso) return "";
  const d = new Date(iso.length === 10 ? iso + "T00:00:00" : iso);
  return d.toLocaleDateString("ru-RU");
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    method: opts.method || "GET",
    headers: opts.body ? { "Content-Type": "application/json" } : undefined,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  let data = {};
  try { data = await res.json(); } catch { /* пустой ответ */ }
  if (!res.ok) {
    const err = new Error(data.error || `Ошибка ${res.status}`);
    err.status = res.status; err.data = data;
    throw err;
  }
  return data;
}

function toast(msg, kind = "ok") {
  const root = document.getElementById("toast-root");
  const el = document.createElement("div");
  el.className = `toast toast-${kind}`;
  // Уведомления о результате операции должны объявляться скринридером.
  el.setAttribute("role", "status");
  el.setAttribute("aria-live", "polite");
  el.setAttribute("aria-atomic", "true");
  el.textContent = msg;
  while (root.children.length >= 3) root.firstElementChild.remove();
  root.appendChild(el);
  setTimeout(() => el.remove(), 5000);
}

function banner(msg, kind = "error") {
  return `<div class="banner banner-${kind}" role="alert">${esc(msg)}</div>`;
}

function setBanner(container, msg, kind = "error") {
  const old = container.querySelector(".banner");
  if (old) old.remove();
  if (msg) container.insertAdjacentHTML("afterbegin", banner(msg, kind));
}

function openModal(html) {
  modalReturnFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  modalRoot.innerHTML = `<div class="overlay"><div class="modal" role="dialog" aria-modal="true" aria-label="Диалоговое окно" tabindex="-1">${html}</div></div>`;
  const overlay = modalRoot.querySelector(".overlay");
  const dialog = modalRoot.querySelector(".modal");
  overlay.addEventListener("click", e => { if (e.target === overlay) closeModal(); });

  // Модальное окно удерживает клавиатурный фокус внутри себя.
  dialog.addEventListener("keydown", e => {
    if (e.key === "Escape") {
      e.preventDefault();
      closeModal();
      return;
    }
    if (e.key !== "Tab") return;
    const focusable = [...dialog.querySelectorAll(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
    )].filter(el => el.getClientRects().length && el.getAttribute("aria-hidden") !== "true");
    if (!focusable.length) {
      e.preventDefault();
      dialog.focus();
      return;
    }
    const first = focusable[0], last = focusable[focusable.length - 1];
    if (e.shiftKey && (document.activeElement === first || !dialog.contains(document.activeElement))) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && (document.activeElement === last || !dialog.contains(document.activeElement))) {
      e.preventDefault();
      first.focus();
    }
  });

  const first = dialog.querySelector(
    'input:not([disabled]), select:not([disabled]), textarea:not([disabled]), button:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])'
  );
  (first || dialog).focus();
  return dialog;
}

function closeModal() {
  if (pdfViewerCleanup) {
    const cleanup = pdfViewerCleanup;
    pdfViewerCleanup = null;
    cleanup();
  }
  if (ocrWorkerCleanup) {
    const cleanup = ocrWorkerCleanup;
    ocrWorkerCleanup = null;
    cleanup();
  }
  modalRoot.innerHTML = "";
  const target = modalReturnFocus;
  modalReturnFocus = null;
  if (target && target.isConnected && typeof target.focus === "function") target.focus();
}

function badge(text, cls) { return `<span class="badge ${cls}">${esc(text)}</span>`; }

function progressBar(pct, overdue) {
  const p = Math.max(0, Math.min(100, Number(pct) || 0));
  return `<div class="progress" title="Выполнено ${p}% плана">
    <div class="progress-fill${overdue ? " overdue" : ""}" style="width:${p}%"></div></div>
    <span class="small muted">${p}%${overdue ? ' · <span class="err-text"><b>просрочено</b></span>' : ""}</span>`;
}

function taskDueBadge(t) {
  if (t.overdue) return badge(`срок ${fmtDate(t.due_date)} · просрочено`, "b-bad");
  return badge(`срок ${fmtDate(t.due_date)}`, "b-neutral");
}

function reportBadge(r) {
  if (r.status === "submitted") return badge("На приёмке", "b-wait");
  if (r.status === "returned") return badge("Возвращено", "b-bad");
  if (r.accepted_milli < r.qty_milli)
    return badge(`Принято частично: ${qty(r.accepted_milli)} из ${qty(r.qty_milli)}`, "b-part");
  return badge("Принято полностью", "b-ok");
}

function busy(btn, on, label) {
  if (!btn) return;
  btn.disabled = on;
  if (on) { btn.dataset.label = btn.textContent; btn.textContent = label || "Подождите…"; }
  else if (btn.dataset.label) { btn.textContent = btn.dataset.label; }
}

/* ---------- каркас ---------- */

function navIcon(href) {
  const paths = {
    "#/overview": '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
    "#/pricebook": '<path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H20v17H6.5A2.5 2.5 0 0 0 4 22z"/><path d="M4 5.5v14A2.5 2.5 0 0 1 6.5 17H20"/>',
    "#/company": '<rect x="4" y="3" width="16" height="18" rx="2"/><path d="M9 21v-4h6v4M8 7h2m4 0h2M8 11h2m4 0h2"/>',
    "#/journal": '<path d="M8 4H5a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6a2 2 0 0 0-2-2h-3"/><rect x="8" y="2" width="8" height="4" rx="1"/><path d="M8 11h8M8 15h8"/>',
    "#/my": '<rect x="3" y="3" width="18" height="18" rx="3"/><path d="m7 12 3 3 7-7"/>',
    "#/plans": '<path d="M6 3h9l4 4v14H6a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z"/><path d="M14 3v5h5M8 13h8M8 17h5"/>'
  };
  return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">' + (paths[href] || paths["#/overview"]) + '</svg>';
}

function shell(content, opts = {}) {
  const u = state.me;
  const roleLabel = u.role === "owner" ? "Владелец" : "Прораб";
  const links = u.role === "owner"
    ? [["#/overview", "Обзор и объекты", "Обзор"], ["#/pricebook", "Справочник расценок", "Расценки"],
       ["#/company", "Компания", "Компания"], ["#/journal", "Журнал действий", "Журнал"]]
    : [["#/my", "Мои задачи", "Задачи"], ["#/plans", "Чертежи объектов", "Чертежи"]];
  const current = location.hash || (u.role === "owner" ? "#/overview" : "#/my");
  const nav = links.map(([href, label]) => {
    const isCurrent = current === href || (href === "#/overview" && current.startsWith("#/project/"));
    const ariaCurrent = isCurrent
      ? ` aria-current="${current === href ? "page" : "location"}"`
      : "";
    return `<a href="${href}" class="navlink${isCurrent ? " active" : ""}"${ariaCurrent}><span class="navlink-icon">${navIcon(href)}</span><span>${label}</span></a>`;
  }).join("");
  return `
  <div class="app-shell">
    <aside class="app-sidebar">
      <a class="brand" href="${u.role === "owner" ? "#/overview" : "#/my"}" aria-label="CRM Прораб — главная">
        <span class="logo" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 10.5 12 4l9 6.5M5 9.5V20h14V9.5M9 20v-6h6v6"/></svg></span><span class="brand-copy">Прораб<span>УПРАВЛЕНИЕ СТРОЙКОЙ</span></span>
      </a>
      <div class="sidebar-section-label">РАБОЧЕЕ ПРОСТРАНСТВО</div>
      <nav class="topnav" aria-label="Основная навигация">${nav}</nav>
      <div class="sidebar-spacer"></div>
      <div class="sidebar-status"><span class="status-dot"></span><span><b>Локальная база</b><small>Данные на этом устройстве</small></span></div>
      <div class="who">
        <span class="avatar" aria-hidden="true">${esc((u.name || "?").trim().charAt(0).toUpperCase())}</span>
        <span class="who-meta"><b>${esc(u.name)}</b><small>${roleLabel}</small></span>
        <span id="offline-pill" class="badge b-part hidden" title="Неотправленные отчёты в офлайн-очереди"></span>
      </div>
      <div class="sidebar-actions">
        <button class="btn btn-ghost btn-sm" id="change-password">Пароль</button>
        <button class="btn btn-ghost btn-sm" id="logout">Выйти</button>
      </div>
    </aside>
    <div class="workspace">
      <header class="workspace-topbar">
        <div><span class="topbar-kicker">СТРОИТЕЛЬНАЯ CRM</span><span class="topbar-context">${roleLabel} · рабочая панель</span></div>
        <span class="topbar-local"><span class="status-dot"></span> Автономный режим</span>
      </header>
      <main class="wrap workspace-main">${content}</main>
      <footer class="wrap foot workspace-foot">CRM Прораб · локальная строительная CRM. Данные хранятся в SQLite на этом устройстве. При временном отсутствии сети отчёты сохраняются в очереди отправки.</footer>
    </div>
  </div>`;
}

function bindShell() {
  const b = document.getElementById("logout");
  if (b) b.onclick = async () => {
    await api("/api/logout", { method: "POST" });
    state.me = null; location.hash = "#/login"; render();
  };
  const pw = document.getElementById("change-password");
  if (pw) pw.onclick = openChangePasswordModal;
  updateOfflinePill();
  flushOfflineQueue();
}

function openChangePasswordModal() {
  const m = openModal(`
    <h2>Сменить пароль</h2>
    <p class="muted small">После смены все сессии этого пользователя завершатся — нужно будет войти заново новым паролем.</p>
    <div id="pw-err"></div>
    <form id="pw-form">
      <label>Текущий пароль<input type="password" name="current_password" autocomplete="current-password" required></label>
      <label>Новый пароль (не короче 6 символов)<input type="password" name="new_password" autocomplete="new-password" required></label>
      <label>Повторите новый пароль<input type="password" name="repeat" autocomplete="new-password" required></label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="pw-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Сменить пароль</button>
      </div>
    </form>`);
  m.querySelector("#pw-cancel").onclick = closeModal;
  const f = m.querySelector("#pw-form");
  f.onsubmit = async e => {
    e.preventDefault();
    if (f.new_password.value !== f.repeat.value) { setBanner(m, "Новый пароль и повтор не совпадают."); return; }
    const btn = f.querySelector("button[type=submit]"); busy(btn, true);
    try {
      await api("/api/me/password", { method: "PATCH", body: {
        current_password: f.current_password.value, new_password: f.new_password.value } });
      closeModal(); state.me = null; location.hash = "#/login";
      toast("Пароль изменён. Войдите снова новым паролем.");
      render();
    } catch (err) { busy(btn, false); setBanner(m, err.message); }
  };
}

/* ---------- офлайн-очередь отчётов (IndexedDB, без внешних библиотек) ---------- */
const OFFLINE_DB = "crm-prorab-offline";
function offlineStore() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(OFFLINE_DB, 1);
    req.onupgradeneeded = () => { req.result.createObjectStore("queue", { keyPath: "id", autoIncrement: true }); };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}
async function offlineAdd(item) {
  const db = await offlineStore();
  return new Promise((resolve, reject) => {
    const tx = db.transaction("queue", "readwrite");
    tx.objectStore("queue").add(item);
    tx.oncomplete = () => resolve(); tx.onerror = () => reject(tx.error);
  });
}
async function offlineAll() {
  const db = await offlineStore();
  return new Promise((resolve, reject) => {
    const req = db.transaction("queue", "readonly").objectStore("queue").getAll();
    req.onsuccess = () => resolve(req.result || []);
    req.onerror = () => reject(req.error);
  });
}
async function offlineRemove(id) {
  const db = await offlineStore();
  return new Promise((resolve, reject) => {
    const tx = db.transaction("queue", "readwrite");
    tx.objectStore("queue").delete(id);
    tx.oncomplete = () => resolve(); tx.onerror = () => reject(tx.error);
  });
}
async function updateOfflinePill() {
  const pill = document.getElementById("offline-pill");
  if (!pill) return;
  try {
    const q = await offlineAll();
    pill.classList.toggle("hidden", !q.length);
    pill.textContent = q.length ? `В очереди: ${q.length}` : "";
    pill.className = "badge " + (q.length ? "b-part" : "b-neutral") + (q.length ? "" : " hidden");
  } catch { /* IndexedDB недоступен — очередь просто не используется */ }
}
async function flushOfflineQueue() {
  try {
    const q = await offlineAll();
    for (const item of q) {
      try {
        await api("/api/reports", { method: "POST", body: item.payload });
        await offlineRemove(item.id);
      } catch (err) {
        if (err.status && err.status >= 400 && err.status < 500) await offlineRemove(item.id);
        break;
      }
    }
  } catch { /* сеть ещё недоступна */ }
  updateOfflinePill();
}
window.addEventListener("online", () => { flushOfflineQueue(); toast("Сеть вернулась: отправляем очередь отчётов"); });

/* ---------- вход ---------- */

function renderLogin(errMsg, keep) {
  app.innerHTML = `
  <main class="login-wrap">
    <div class="card login-card">
      <div class="brand big"><span class="logo" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 10.5 12 4l9 6.5M5 9.5V20h14V9.5M9 20v-6h6v6"/></svg></span> CRM Прораб</div>
      <p class="muted">Учёт работ бригады: план → сдано → принято → счёт. Учебная компания создаётся автоматически.</p>
      <div id="login-err">${errMsg ? banner(errMsg) : ""}</div>
      <form id="login-form">
        <label>Логин<input name="username" autocomplete="username" value="${esc(keep?.username || "")}" required></label>
        <label>Пароль<input name="password" type="password" autocomplete="current-password" value="${esc(keep?.password || "")}" required></label>
        <button class="btn btn-primary btn-block" type="submit">Войти</button>
      </form>
      <div class="demo-row">
        <button class="btn btn-ghost" id="demo-owner">Владелец (демо)</button>
        <button class="btn btn-ghost" id="demo-foreman">Прораб (демо)</button>
      </div>
      <p class="muted small">Демо-доступы: <code>owner / owner123</code> и <code>prorab / prorab123</code>.
      Обе роли работают в одной компании — откройте их в разных профилях браузера.</p>
    </div>
  </main>`;
  const form = document.getElementById("login-form");
  async function doLogin(username, password) {
    const btn = form.querySelector("button[type=submit]");
    busy(btn, true, "Вход…");
    try {
      const data = await api("/api/login", { method: "POST", body: { username, password } });
      state.me = data.user;
      await loadMe();
      location.hash = state.me.role === "owner" ? "#/overview" : "#/my";
      render();
    } catch (e) {
      busy(btn, false);
      document.getElementById("login-err").innerHTML =
        banner(e.message + " Заполненные поля сохранены — исправьте и повторите.");
    }
  }
  form.onsubmit = e => {
    e.preventDefault();
    doLogin(form.username.value.trim(), form.password.value);
  };
  document.getElementById("demo-owner").onclick = () => doLogin("owner", "owner123");
  document.getElementById("demo-foreman").onclick = () => doLogin("prorab", "prorab123");
}

/* ---------- владелец: обзор ---------- */

async function renderOverview() {
  const data = await api("/api/overview");
  const totalEst = data.projects.reduce((s, p) => s + p.estimate_total_kop, 0);
  const totalInv = data.projects.reduce((s, p) => s + p.invoiced_total_kop, 0);
  const totalAcc = data.projects.reduce((s, p) => s + (p.accepted_total_kop || 0), 0);
  const totalUnb = data.projects.reduce((s, p) => s + (p.unbilled_kop || 0), 0);
  const totalPaid = data.projects.reduce((s, p) => s + (p.paid_kop || 0), 0);
  const totalDebt = data.projects.reduce((s, p) => s + (p.debt_kop || 0), 0);
  const cards = data.projects.map(p => `
    <a class="card project-card" href="#/project/${p.id}">
      <div class="pc-head"><h3>${esc(p.name)}</h3>
        ${p.pending_reports ? badge(`${p.pending_reports} на приёмку`, "b-wait") : ""}</div>
      ${p.estimate_total_kop ? `<div class="progress" title="Выставлено ${p.estimate_total_kop ? Math.round(p.invoiced_total_kop * 100 / p.estimate_total_kop) : 0}% сметы">
        <div class="progress-fill" style="width:${Math.min(100, Math.round(p.invoiced_total_kop * 100 / Math.max(1, p.estimate_total_kop)))}%"></div></div>` : ""}
      ${p.tasks_count ? `<div class="muted small">Принято по плану задач: ${Math.max(0, Math.min(100, Number(p.work_progress_pct) || 0))}%</div>
        <div class="progress" role="progressbar" aria-label="Прогресс принятых работ"
             aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.max(0, Math.min(100, Number(p.work_progress_pct) || 0))}">
          <div class="progress-fill" style="width:${Math.max(0, Math.min(100, Number(p.work_progress_pct) || 0))}%"></div></div>` : ""}
      <div class="muted small">${esc(p.address)}</div>
      <div class="kv">
        <div><span class="muted">Стоимость сметы</span><b>${money(p.estimate_total_kop)}</b></div>
        <div><span class="muted">Выставлено счетов</span><b>${money(p.invoiced_total_kop)}</b></div>
        <div><span class="muted">Оплачено</span><b>${money(p.paid_kop || 0)}</b></div>
        <div><span class="muted">Долг по счетам</span><b class="${Number(p.debt_kop || 0) > 0 ? "debt-value" : ""}">${money(p.debt_kop || 0)}</b></div>
        ${p.billing_variance_kop ? `<div><span class="muted">Отклонение ставок</span><b>${money(p.billing_variance_kop)}</b></div>` : ""}
        <div><span class="muted">Позиций сметы</span><b>${p.items_count}</b></div>
        <div><span class="muted">Задач</span><b>${p.tasks_count}</b></div>
      </div>
      <span class="btn btn-ghost btn-sm">Открыть объект →</span>
    </a>`).join("");
  const archivedCards = (data.archived_projects || []).map(p => `
    <a class="card project-card archived-project-card" href="#/project/${p.id}">
      <div class="pc-head"><h3>${esc(p.name)}</h3>${badge("В архиве", "b-neutral")}</div>
      <div class="muted small">${esc(p.address || "Адрес не указан")}</div>
      <div class="kv">
        <div><span class="muted">Выставлено счетов</span><b>${money(p.invoiced_total_kop)}</b></div>
        <div><span class="muted">Долг по счетам</span><b>${money(p.debt_kop)}</b></div>
        <div><span class="muted">Задач в истории</span><b>${p.tasks_count}</b></div>
        <div><span class="muted">Архивирован</span><b>${fmtDate(p.archived_at)}</b></div>
      </div>
      <span class="btn btn-ghost btn-sm">Открыть историю →</span>
    </a>`).join("");
  app.innerHTML = shell(`
    <section class="page-heading">
      <div><div class="eyebrow">ПАНЕЛЬ УПРАВЛЕНИЯ</div><h1>Обзор</h1>
        <p class="page-subtitle">Сводная картина по объектам, выполненным работам и расчётам с заказчиками.</p></div>
      <div class="page-heading-meta"><span class="summary-chip">${data.projects.length} ${data.projects.length === 1 ? "объект" : data.projects.length > 1 && data.projects.length < 5 ? "объекта" : "объектов"}</span></div>
    </section>
    <div class="stats">
      <div class="stat card"><span class="muted">Стоимость сметы</span><b>${money(totalEst)}</b></div>
      <div class="stat card"><span class="muted">Принято работ</span><b>${money(totalAcc)}</b></div>
      <div class="stat card"><span class="muted">Выставлено счетов</span><b>${money(totalInv)}</b></div>
      <div class="stat card"><span class="muted">Оплачено заказчиками</span><b>${money(totalPaid)}</b></div>
      <div class="stat card ${totalDebt > 0 ? "stat-debt" : ""}"><span class="muted">Долг по счетам</span><b>${money(totalDebt)}</b></div>
      <div class="stat card"><span class="muted">Принято, но ещё не выставлено</span><b>${money(totalUnb)}</b></div>
    </div>
    <div class="section-heading">
      <div><div class="eyebrow">ПОРТФЕЛЬ ПРОЕКТОВ</div><h2>Объекты</h2>
        <p class="section-subtitle">Статус работ и финансовые показатели по каждой площадке.</p></div>
      <button class="btn btn-primary" id="new-project">+ Новый объект</button>
    </div>
    <div class="grid">${cards || `<div class="card empty"><h3>Объектов пока нет</h3>
      <p>Следующий шаг: создайте первый объект кнопкой «Новый объект» выше.</p></div>`}</div>
    ${archivedCards ? `<section class="archive-section">
      <div class="section-heading"><div><div class="eyebrow">ИСТОРИЯ ПРОЕКТОВ</div><h2>Архив объектов</h2>
        <p class="section-subtitle">Закрытые объекты доступны для просмотра документов и учёта оплат.</p></div>
        <span class="summary-chip">${data.archived_projects.length} в архиве</span></div>
      <div class="grid">${archivedCards}</div>
    </section>` : ""}`);
  bindShell();
  document.getElementById("new-project").onclick = openNewProjectModal;
}

function openNewProjectModal() {
  const m = openModal(`
    <h2>Новый объект</h2>
    <div id="np-err"></div>
    <form id="np-form">
      <label>Название объекта<input name="name" placeholder="например, Дом" required></label>
      <label>Адрес<input name="address" placeholder="улица, участок (необязательно)"></label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="np-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Создать объект</button>
      </div>
    </form>`);
  m.querySelector("#np-cancel").onclick = closeModal;
  m.querySelector("#np-form").onsubmit = async e => {
    e.preventDefault();
    const f = e.target, btn = f.querySelector("button[type=submit]");
    busy(btn, true);
    try {
      const r = await api("/api/projects", { method: "POST", body: {
        name: f.elements.name.value, address: f.elements.address.value } });
      closeModal(); toast("Объект создан");
      location.hash = `#/project/${r.id}`; render();
    } catch (err) {
      busy(btn, false);
      setBanner(m, err.message + " Введённые поля сохранены.");
    }
  };
  m.querySelector("input[name=name]").focus();
}

/* ---------- владелец: карточка объекта ---------- */

async function renderProject(pid) {
  const data = await api(`/api/projects/${pid}`);
  // Оперативные сигналы собираются из уже существующих рабочих разделов.
  // Ошибка одного вторичного раздела не должна блокировать открытие объекта.
  const [stockSnapshot, snagSnapshot] = await Promise.all([
    api(`/api/projects/${pid}/materials`).catch(() => null),
    api(`/api/projects/${pid}/snags`).catch(() => null),
  ]);
  const lowStockCount = stockSnapshot
    ? (stockSnapshot.materials || []).filter(m => m.low_stock).length : null;
  const openSnagsCount = snagSnapshot
    ? (snagSnapshot.snags || []).filter(s => s.status !== "closed").length : null;
  state.project = data;
  const p = data.project;
  const pendingReports = data.reports.filter(r => r.status === "submitted").length;
  const taskProgress = Math.max(0, Math.min(100, Number(data.work_progress_pct) || 0));
  const overdueTasks = data.tasks.filter(task => task.overdue).length;
  const completedTasks = data.tasks.filter(task => Number(task.progress_pct) >= 100).length;
  const tabs = [
    ["estimate", `Смета (${data.estimate.length})`],
    ["tasks", `Задачи (${data.tasks.length})`],
    ["team", "Команда объекта"],
    ["change-orders", "Дополнительные работы"],
    ["gantt", "График работ"],
    ["plans", "Чертежи и дефекты"],
    ["shifts", "Смены и время"],
    ["stock", "Склад"],
    ["expenses", "Прямые расходы"],
    ["advances", "Авансы заказчика"],
    ["reports", `Отчёты (${pendingReports} на приёмку)`],
    ["docs", `Акты и счета (${data.documents.length})`],
    ["exec-docs", "Исполнительная документация"],
  ];
  app.innerHTML = shell(`
    <div class="crumbs"><a href="#/overview">← Все объекты</a></div>
    <header class="project-heading">
      <div class="project-heading-copy">
        <div class="eyebrow">СТРОИТЕЛЬНЫЙ ОБЪЕКТ</div>
        <h1>${esc(p.name)}</h1>
        ${p.address ? `<div class="project-address">${esc(p.address)}</div>` : ""}
      </div>
      ${p.archived_at
        ? `<button class="btn btn-primary btn-sm" id="restore-project">Восстановить объект</button>`
        : `<div class="project-heading-actions">
            <button class="btn btn-ghost btn-sm" id="edit-project">Изменить объект</button>
            <button class="btn btn-ghost btn-sm" id="archive-project">В архив</button>
          </div>`}
    </header>
    <section class="project-document-shortcuts card" aria-labelledby="project-document-shortcuts-title">
      <div class="project-document-shortcuts-copy">
        <div class="eyebrow">БЫСТРЫЙ ДОСТУП</div>
        <h2 id="project-document-shortcuts-title">Документы и накладные</h2>
        <p>Акты и счета, АОСР/АООК с общим журналом, закупки и складские накладные.</p>
        <p class="muted small">Акт и счёт доступны после приёмки работ; документы поставки — в заявке на закупку, М-11 — по выдаче материала.</p>
      </div>
      <div class="project-document-shortcut-actions">
        <button class="btn btn-secondary" type="button" data-go-tab="docs">Акты и счета</button>
        <button class="btn btn-secondary" type="button" data-go-tab="exec-docs">АОСР, АООК и журнал</button>
        <button class="btn btn-secondary" type="button" data-go-tab="stock">Склад и накладные</button>
      </div>
    </section>
    ${p.archived_at ? `<div class="project-archive-banner" role="status">
      <b>Объект в архиве</b> · ${fmtDate(p.archived_at)}.
      ${esc(p.archive_reason || "Рабочие операции заблокированы.")}
      Документы и история доступны для просмотра; поступившие оплаты можно учитывать.
    </div>` : ""}
    <section class="project-progress card" aria-label="Сводка выполнения работ">
      <div class="project-progress-main">
        <div>
          <div class="eyebrow">ХОД РАБОТ</div>
          <div class="project-progress-value">${data.tasks.length ? taskProgress + "%" : "—"}</div>
          <div class="muted small">${data.tasks.length ? "Взвешенный прогресс назначенных работ по стоимости планов" : "Задачи ещё не созданы"}</div>
        </div>
        <div class="project-progress-track" role="progressbar" aria-label="Взвешенный прогресс назначенных работ"
             aria-valuemin="0" aria-valuemax="100" aria-valuenow="${data.tasks.length ? taskProgress : 0}">
          <span style="width:${data.tasks.length ? taskProgress : 0}%"></span>
        </div>
      </div>
      <div class="project-progress-facts">
        <div><b>${data.tasks.length}</b><span>Всего задач</span></div>
        <div><b>${completedTasks}</b><span>Завершено</span></div>
        <div><b>${overdueTasks}</b><span>С просрочкой</span></div>
        <div><b>${pendingReports}</b><span>На приёмке</span></div>
      </div>
    </section>
    <section class="project-attention card" aria-label="Оперативная сводка объекта">
      <div class="section-heading">
        <div><h2>Оперативная сводка</h2>
          <p class="section-subtitle">Сигналы, которые требуют внимания по объекту</p></div>
      </div>
      <div class="attention-grid">
        <button class="attention-item" type="button" data-go-tab="reports">
          <span class="attention-value ${pendingReports ? "attention-warn" : ""}">${pendingReports}</span>
          <span class="attention-label">Отчёты на приёмке</span>
          <span class="attention-hint">Перейти к проверке работ →</span>
        </button>
        <button class="attention-item" type="button" data-go-tab="tasks">
          <span class="attention-value ${overdueTasks ? "attention-danger" : ""}">${overdueTasks}</span>
          <span class="attention-label">Просроченные задачи</span>
          <span class="attention-hint">Проверить сроки →</span>
        </button>
        <button class="attention-item" type="button" data-go-tab="stock">
          <span class="attention-value ${lowStockCount > 0 ? "attention-warn" : ""}">${lowStockCount === null ? "—" : lowStockCount}</span>
          <span class="attention-label">Материалы ниже минимума</span>
          <span class="attention-hint">Открыть склад →</span>
        </button>
        <button class="attention-item" type="button" data-go-tab="docs">
          <span class="attention-value ${Number(data.debt_kop || 0) > 0 ? "attention-warn" : ""}">${money(data.debt_kop || 0)}</span>
          <span class="attention-label">Долг по счетам</span>
          <span class="attention-hint">Проверить оплаты →</span>
        </button>
        <button class="attention-item" type="button" data-go-tab="plans">
          <span class="attention-value ${openSnagsCount > 0 ? "attention-danger" : ""}">${openSnagsCount === null ? "—" : openSnagsCount}</span>
          <span class="attention-label">Незакрытые дефекты</span>
          <span class="attention-hint">Проверить замечания →</span>
        </button>
      </div>
      ${pendingReports === 0 && overdueTasks === 0 && lowStockCount === 0 && openSnagsCount === 0 && Number(data.debt_kop || 0) === 0
        ? `<p class="attention-clear" role="status">Активных сигналов по срокам, приёмке, складу, дефектам и оплатам нет.</p>`
        : (lowStockCount === null || openSnagsCount === null
          ? `<p class="attention-clear" role="status">Часть данных оперативной сводки не загрузилась. Откройте соответствующий раздел для проверки.</p>`
          : "")}
    </section>
    <div class="section-heading project-finance-heading">
      <div><h2>Финансы объекта</h2><p class="section-subtitle">Смета, принятые работы, выставление и оплата</p></div>
    </div>
    <div class="finance-overview-grid" aria-label="Финансовая сводка объекта">
      <section class="finance-group" aria-labelledby="finance-work-title">
        <div class="finance-group-heading"><span class="finance-group-index">01</span><h3 id="finance-work-title">Работы и смета</h3></div>
        <button class="finance-metric" type="button" data-finance-tab="estimate">
          <span>Стоимость сметы</span><b>${money(data.estimate_total_kop)}</b><small>Утверждённый объём работ</small>
        </button>
        <button class="finance-metric" type="button" data-finance-tab="reports">
          <span>Принято работ</span><b>${money(data.accepted_total_kop || 0)}</b><small>По результатам приёмки</small>
        </button>
        <button class="finance-metric" type="button" data-finance-tab="docs">
          <span>Принято, но не выставлено</span><b>${money(data.unbilled_kop || 0)}</b><small>Можно включить в акт и счёт</small>
        </button>
      </section>
      <section class="finance-group" aria-labelledby="finance-billing-title">
        <div class="finance-group-heading"><span class="finance-group-index">02</span><h3 id="finance-billing-title">Счета и оплаты</h3></div>
        <button class="finance-metric" type="button" data-finance-tab="docs">
          <span>Выставлено по счетам</span><b>${money(data.invoiced_total_kop)}</b><small>Сумма действующих счетов</small>
        </button>
        <button class="finance-metric" type="button" data-finance-tab="docs">
          <span>Оплачено по счетам</span><b>${money(data.paid_kop || 0)}</b><small>Прямые оплаты и чистые зачёты</small>
        </button>
        <button class="finance-metric" type="button" data-finance-tab="docs">
          <span>Долг по счетам</span><b class="${Number(data.debt_kop || 0) > 0 ? "finance-debt" : ""}">${money(data.debt_kop || 0)}</b><small>Не включает свободный аванс</small>
        </button>
      </section>
      <section class="finance-group" aria-labelledby="finance-other-title">
        <div class="finance-group-heading"><span class="finance-group-index">03</span><h3 id="finance-other-title">Прочие операции</h3></div>
        <button class="finance-metric" type="button" data-finance-tab="advances">
          <span>Незачтённый аванс</span><b>${money(data.customer_advance_available_kop || 0)}</b><small>Не уменьшает долг до зачёта в счёт</small>
        </button>
        <button class="finance-metric" type="button" data-finance-tab="expenses">
          <span>Прямые расходы</span><b>${money(data.project_expenses_total_kop || 0)}</b><small>Отдельно от закупок и оплат счетов</small>
        </button>
        <button class="finance-metric" type="button" data-finance-tab="docs">
          <span>Отклонение ставок к приёмке</span><b>${money(data.billing_variance_kop || 0)}</b><small>Плюс — выше ставки приёмки; минус — ниже</small>
        </button>
      </section>
    </div>
    <div class="section-heading project-tabs-heading">
      <div><h2>Рабочие разделы</h2><p class="section-subtitle">Управление процессами на объекте</p></div>
    </div>
    <div class="tabs" role="tablist" aria-label="Рабочие разделы объекта" aria-orientation="horizontal">
      ${tabs.map(([k, label]) => {
        const selected = state.tab === k;
        return `<button
          type="button"
          id="project-tab-${k}"
          role="tab"
          aria-selected="${selected}"
          aria-controls="tab-body"
          tabindex="${selected ? "0" : "-1"}"
          class="tab ${selected ? "active" : ""}"
          data-tab="${k}"
        >${esc(label)}</button>`;
      }).join("")}
    </div>
    <section id="tab-body" role="tabpanel" aria-labelledby="project-tab-${state.tab}" tabindex="0"></section>`);
  bindShell();
  app.dataset.projectArchived = p.archived_at ? "true" : "false";
  const editButton = document.getElementById("edit-project");
  if (editButton) editButton.onclick = () => openEditProjectModal(data);
  const archiveButton = document.getElementById("archive-project");
  if (archiveButton) archiveButton.onclick = () => openArchiveProjectModal(p);
  const restoreButton = document.getElementById("restore-project");
  if (restoreButton) restoreButton.onclick = async () => {
    busy(restoreButton, true);
    try {
      await api(`/api/projects/${p.id}/restore`, { method: "POST", body: {} });
      toast("Объект восстановлен"); renderProject(p.id);
    } catch (err) {
      busy(restoreButton, false); toast(err.message, "error");
    }
  };
  const projectTabs = Array.from(app.querySelectorAll('[role="tab"]'));
  const selectProjectTab = async tabKey => {
    state.tab = tabKey;
    await renderProject(pid);
    document.getElementById(`project-tab-${tabKey}`)?.focus({ preventScroll: true });
  };
  projectTabs.forEach((button, index) => {
    button.onclick = () => selectProjectTab(button.dataset.tab);
    button.onkeydown = event => {
      let nextIndex;
      if (event.key === "ArrowRight") nextIndex = (index + 1) % projectTabs.length;
      else if (event.key === "ArrowLeft") nextIndex = (index - 1 + projectTabs.length) % projectTabs.length;
      else if (event.key === "Home") nextIndex = 0;
      else if (event.key === "End") nextIndex = projectTabs.length - 1;
      else return;
      event.preventDefault();
      selectProjectTab(projectTabs[nextIndex].dataset.tab);
    };
  });
  app.querySelectorAll("[data-finance-tab]").forEach(b => b.onclick = () => {
    state.tab = b.dataset.financeTab;
    renderProject(pid).then(() => {
      document.querySelector(".project-tabs-heading")?.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  });
  app.querySelectorAll("[data-go-tab]").forEach(b => b.onclick = () => {
    state.tab = b.dataset.goTab;
    renderProject(pid);
    document.querySelector(".project-tabs-heading")?.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  const body = document.getElementById("tab-body");
  if (state.tab === "estimate") renderEstimateTab(body, data);
  if (state.tab === "tasks") renderTasksTab(body, data);
  if (state.tab === "team") renderProjectTeamTab(body, data);
  if (state.tab === "change-orders") renderChangeOrdersTab(body, data);
  if (state.tab === "gantt") renderGanttTab(body, data);
  if (state.tab === "plans") renderPlansTab(body, data);
  if (state.tab === "shifts") renderShiftsTab(body, data);
  if (state.tab === "stock") renderStockTab(body, data);
  if (state.tab === "expenses") renderProjectExpensesTab(body, data);
  if (state.tab === "advances") renderCustomerAdvancesTab(body, data);
  if (state.tab === "reports") renderReportsTab(body, data);
  if (state.tab === "docs") renderDocsTab(body, data);
  if (state.tab === "exec-docs") renderExecutiveDocumentsTab(body, data);
  if (p.archived_at) {
    body.querySelectorAll("button, input, select, textarea").forEach(control => {
      if (control.matches("[data-pay]")) return;
      control.disabled = true;
    });
    body.querySelectorAll("[data-void]").forEach(control => control.remove());
  }
}

function openArchiveProjectModal(project) {
  const m = openModal(`
    <h2>Архивировать объект</h2>
    <p>Объект исчезнет из активного списка. Его документы, оплаты, отчёты и история сохранятся. Новые рабочие операции будут заблокированы.</p>
    <p class="muted small">Перед архивацией система проверит незакрытые отчёты, невыставленные принятые объёмы, дефекты и выданные материалы.</p>
    <div id="archive-error"></div>
    <label>Причина архивации (необязательно)
      <textarea id="archive-reason" rows="3" maxlength="500" placeholder="Например: работы завершены, объект передан заказчику"></textarea>
    </label>
    <div class="modal-actions">
      <button type="button" class="btn btn-ghost" id="archive-cancel">Отмена</button>
      <button type="button" class="btn btn-primary" id="archive-confirm">Переместить в архив</button>
    </div>`);
  m.querySelector("#archive-cancel").onclick = closeModal;
  m.querySelector("#archive-confirm").onclick = async () => {
    const btn = m.querySelector("#archive-confirm");
    busy(btn, true, "Проверяем объект…");
    try {
      await api(`/api/projects/${project.id}/archive`, {
        method: "POST", body: { reason: m.querySelector("#archive-reason").value }
      });
      closeModal(); toast("Объект перемещён в архив"); location.hash = "#/overview"; render();
    } catch (err) {
      busy(btn, false);
      const blockers = err.data?.blockers || [];
      if (blockers.length) {
        const list = blockers.map(x => `<li>${esc(x.label)}: <b>${x.count}</b></li>`).join("");
        setBanner(m, `Нельзя архивировать объект. Необходимо устранить препятствия: ${blockers.map(x => `${x.label} (${x.count})`).join("; ")}.`);
      } else setBanner(m, err.message);
    }
  };
}

function openEditProjectModal(data) {
  const p = data.project;
  const m = openModal(`
    <h2>Изменить объект</h2>
    <p class="muted small">Правка не меняет уже выпущенные акты и счета: название и адрес в них зафиксированы снимком.</p>
    <div id="ep-err"></div>
    <form id="ep-form">
      <label>Название объекта<input name="name" value="${esc(p.name)}" required></label>
      <label>Адрес<input name="address" value="${esc(p.address)}"></label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="ep-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Сохранить</button>
      </div>
    </form>`);
  m.querySelector("#ep-cancel").onclick = closeModal;
  m.querySelector("#ep-form").onsubmit = async e => {
    e.preventDefault();
    const f = e.target, btn = f.querySelector("button[type=submit]");
    busy(btn, true);
    try {
      await api(`/api/projects/${p.id}`, { method: "PATCH", body: {
        name: f.elements.name.value, address: f.elements.address.value } });
      closeModal(); toast("Объект обновлён"); renderProject(p.id);
    } catch (err) {
      busy(btn, false);
      setBanner(m, err.message + " Введённые поля сохранены.");
    }
  };
}

function renderEstimateTab(body, data) {
  const rows = data.estimate.map(it => `
    <tr>
      <td>${esc(it.name)}<div class="muted small">строка файла: ${it.source_row ?? "—"}</div></td>
      <td>${esc(it.unit)}</td>
      <td class="num">${qty(it.qty_milli)}
        <div class="muted small">В задачах: ${qty(it.planned_milli || 0)} · принято: ${qty(it.accepted_milli || 0)}</div></td>
      <td class="num">${money(it.price_kop)}</td>
      <td class="num"><b>${money(it.amount_kop)}</b></td>
      <td><button class="btn btn-ghost btn-sm" data-edit="${it.id}">Изменить ставку</button>
          <button class="btn btn-ghost btn-sm" data-to-book="${it.id}" title="Сохранить позицию в справочник расценок">В справочник</button></td>
    </tr>`).join("");
  body.innerHTML = `
    <div class="toolbar-row">
      <button class="btn btn-primary" id="import-btn">Загрузить смету (CSV / XLSX)</button>
      <button class="btn btn-ghost" id="manual-item-btn">Добавить вручную</button>
      <button class="btn btn-ghost" id="from-book-btn">Из справочника расценок</button>
      <button class="btn btn-ghost" id="work-norms-btn">Нормативы материалов</button>
      <label class="m29-period-field">М-29 с<input type="date" id="m29-start" value="${new Date(new Date(new Date().getFullYear(), new Date().getMonth(), 1).getTime() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 10)}"></label>
      <label class="m29-period-field">по<input type="date" id="m29-end" value="${new Date(Date.now() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 10)}"></label>
      <button class="btn btn-primary" id="m29-export-btn">Скачать М-29 XLSX</button>
      ${data.estimate.length ? `<a class="btn btn-ghost" href="/api/projects/${data.project.id}/estimate/export.csv">Скачать смету (CSV)</a>` : ""}
      <span class="muted small">Примеры: examples/tile.csv, examples/tile.xlsx</span>
    </div>
    ${data.estimate.length ? `
    <div class="card table-wrap"><table>
      <thead><tr><th>Наименование</th><th>Ед.</th><th class="num">Количество</th>
      <th class="num">Цена</th><th class="num">Сумма</th><th></th></tr></thead>
      <tbody>${rows}</tbody></table></div>`
    : `<div class="card empty">
        <h3>Смета пуста</h3>
        <p>Следующий шаг: загрузите CSV или XLSX с колонками «Наименование, Единица, Количество, Цена».
        Затем создайте задачу для прораба.</p>
        <p class="muted small">Для пробы возьмите examples/tile.csv из папки проекта.</p>
      </div>`}`;
  document.getElementById("import-btn").onclick = () => openImportModal(data.project.id);
  document.getElementById("manual-item-btn").onclick = () => openManualItemModal(data);
  document.getElementById("from-book-btn").onclick = () => openFromPriceBookModal(data);
  document.getElementById("work-norms-btn").onclick = () => openWorkMaterialNormsModal(data);
  document.getElementById("m29-export-btn").onclick = () => {
    const start = document.getElementById("m29-start").value;
    const end = document.getElementById("m29-end").value;
    if (!start || !end || start > end) {
      toast("Укажите корректный период для М-29", "error");
      return;
    }
    location.href = `/api/projects/${data.project.id}/m29.xlsx?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}`;
  };
  body.querySelectorAll("[data-to-book]").forEach(b => b.onclick = () => {
    const it = data.estimate.find(x => x.id === Number(b.dataset.toBook));
    openToPriceBookModal(it, data.project.id);
  });
  body.querySelectorAll("[data-edit]").forEach(b => b.onclick = () => {
    const it = data.estimate.find(x => x.id === Number(b.dataset.edit));
    openEditItemModal(it, data.project.id);
  });
}

async function openWorkMaterialNormsModal(data) {
  const pid = data.project.id;
  let stock, normsData;
  try {
    [stock, normsData] = await Promise.all([
      api(`/api/projects/${pid}/materials`),
      api(`/api/projects/${pid}/work-material-norms`),
    ]);
  } catch (err) {
    toast("Не удалось загрузить нормативы: " + err.message, "error");
    return;
  }
  const materials = stock.materials || [];
  if (!data.estimate.length || !materials.length) {
    toast("Для настройки нормативов нужны сметные позиции и материалы объекта", "warn");
    return;
  }
  const m = openModal(`
    <h2>Нормативы расхода материалов</h2>
    <p class="muted small">Укажите количество материала на одну единицу конкретной сметной работы. Норматив не списывает материал со склада и не является фактическим расходом.</p>
    <div id="work-norm-error"></div>
    <form id="work-norm-form">
      <label>Сметная работа<select name="estimate_item_id" required>
        ${data.estimate.map(it => `<option value="${it.id}">${esc(it.name)} · ${esc(it.unit)}</option>`).join("")}
      </select></label>
      <label>Материал<select name="material_id" required>
        ${materials.map(mat => `<option value="${mat.id}">${esc(mat.name)} · ${esc(mat.unit)}</option>`).join("")}
      </select></label>
      <label>Норма на 1 единицу работы, <span id="work-norm-unit">${esc(materials[0].unit)}</span>
        <input name="qty_per_unit" inputmode="decimal" placeholder="например, 3,5" required></label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="work-norm-close">Закрыть</button>
        <button type="submit" class="btn btn-primary">Сохранить норматив</button>
      </div>
    </form>
    <h3>Настроенные нормативы</h3>
    <div id="work-norm-list" class="muted small">Загружаем…</div>`);
  const form = m.querySelector("#work-norm-form");
  const materialSelect = form.elements.material_id;
  const syncUnit = () => {
    const material = materials.find(x => x.id === Number(materialSelect.value));
    m.querySelector("#work-norm-unit").textContent = material ? material.unit : "";
  };
  materialSelect.onchange = syncUnit;
  m.querySelector("#work-norm-close").onclick = closeModal;
  const refresh = async () => {
    const result = await api(`/api/projects/${pid}/work-material-norms`);
    const list = m.querySelector("#work-norm-list");
    if (!result.norms.length) {
      list.innerHTML = '<div class="empty small">Нормативы ещё не заданы.</div>';
      return;
    }
    list.innerHTML = result.norms.map(n => `
      <div class="doc-row">
        <div><b>${esc(n.work_name)}</b><div class="muted small">${qty(n.qty_per_unit_milli)} ${esc(n.material_unit)} на 1 ${esc(n.work_unit)} · ${esc(n.material_name)}</div></div>
        <button type="button" class="btn btn-ghost btn-sm" data-delete-work-norm="${n.id}">Удалить</button>
      </div>`).join("");
    list.querySelectorAll("[data-delete-work-norm]").forEach(button => {
      button.onclick = async () => {
        if (!confirm("Удалить этот норматив?")) return;
        button.disabled = true;
        try {
          await api(`/api/projects/${pid}/work-material-norms/${button.dataset.deleteWorkNorm}`, { method: "DELETE" });
          toast("Норматив удалён");
          await refresh();
        } catch (err) {
          button.disabled = false;
          setBanner(m, err.message);
        }
      };
    });
  };
  form.onsubmit = async e => {
    e.preventDefault();
    const button = form.querySelector('button[type="submit"]');
    busy(button, true, "Сохраняем…");
    try {
      await api(`/api/projects/${pid}/work-material-norms`, { method: "POST", body: {
        estimate_item_id: Number(form.elements.estimate_item_id.value),
        material_id: Number(form.elements.material_id.value),
        qty_per_unit: form.elements.qty_per_unit.value,
      }});
      form.elements.qty_per_unit.value = "";
      toast("Норматив сохранён");
      await refresh();
      busy(button, false);
    } catch (err) {
      busy(button, false);
      setBanner(m, err.message + " Значения формы сохранены.");
    }
  };
  syncUnit();
  await refresh();
}


function openEditItemModal(it, pid) {
  const m = openModal(`
    <h2>Изменить позицию сметы</h2>
    <p class="muted small">Поздняя правка сметы не меняет уже выпущенные акты и счета: в них ставка и объём зафиксированы.</p>
    <div id="edit-err"></div>
    <form id="edit-form">
      <label>Наименование<input name="name" value="${esc(it.name)}" required></label>
      <label>Единица<input name="unit" value="${esc(it.unit)}" required></label>
      <label>Количество<input name="qty" inputmode="decimal" value="${qty(it.qty_milli).replace(/\s/g, "")}" required></label>
      <label>Цена, ₽ за единицу<input name="price" inputmode="decimal" value="${(it.price_kop / 100).toFixed(2).replace(".", ",").replace(",00", "")}" required></label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Сохранить</button>
      </div>
    </form>`);
  m.querySelector("#cancel").onclick = closeModal;
  m.querySelector("#edit-form").onsubmit = async e => {
    e.preventDefault();
    const f = e.target, btn = f.querySelector("button[type=submit]");
    busy(btn, true);
    try {
      await api(`/api/estimate-items/${it.id}`, { method: "PATCH", body: {
        name: f.elements.name.value, unit: f.elements.unit.value,
        qty: f.elements.qty.value, price: f.elements.price.value } });
      closeModal(); toast("Позиция обновлена"); renderProject(pid);
    } catch (err) {
      busy(btn, false);
      setBanner(m, err.message + " Поля сохранены — исправьте значение.");
    }
  };
}

/* ---------- импорт ---------- */

function openImportModal(pid) {
  const imp = { filename: null, content_b64: null, mapping: null, has_header: true, width: 0, preview: null };
  const m = openModal(`
    <h2>Загрузка сметы</h2>
    <div id="imp-err"></div>
    <p class="muted small">CSV (разделитель ; или ,) или XLSX. Десятичная запятая поддерживается.
    Старый XLS: откройте файл в Excel / LibreOffice Calc и сохраните копию в XLSX.</p>
    <label class="file-label">Файл сметы
      <input type="file" id="imp-file" accept=".csv,.xlsx,.xls,.txt"></label>
    <div id="imp-stage"></div>`);
  const stage = m.querySelector("#imp-stage");
  const fileInput = m.querySelector("#imp-file");

  fileInput.onchange = async () => {
    setBanner(m, null);
    const file = fileInput.files[0];
    if (!file) return;
    stage.innerHTML = `<p class="muted">Читаем файл…</p>`;
    try {
      const b64 = await new Promise((resolve, reject) => {
        const fr = new FileReader();
        fr.onload = () => resolve(String(fr.result).split(",")[1]);
        fr.onerror = () => reject(new Error("Не удалось прочитать файл"));
        fr.readAsDataURL(file);
      });
      const parsed = await api(`/api/projects/${pid}/estimate/parse`, { method: "POST",
        body: { filename: file.name, content_b64: b64 } });
      imp.filename = file.name; imp.content_b64 = b64;
      imp.mapping = parsed.suggested_mapping; imp.has_header = parsed.has_header;
      imp.width = parsed.width; imp.headers = parsed.rows_preview[0] || [];
      renderMapping();
      await refreshPreview();
    } catch (e) {
      stage.innerHTML = "";
      setBanner(m, e.message + " Выберите другой файл — поля выше сохранены.");
    }
  };

  function colOptions(selected) {
    let out = `<option value="">— не выбрано —</option>`;
    for (let i = 0; i < imp.width; i++) {
      const hint = imp.headers[i] ? ` «${esc(String(imp.headers[i]).slice(0, 24))}»` : "";
      out += `<option value="${i}" ${selected === i ? "selected" : ""}>Колонка ${i + 1}${hint}</option>`;
    }
    return out;
  }

  function renderMapping() {
    const fields = [["name", "Наименование *"], ["unit", "Единица *"], ["qty", "Количество *"], ["price", "Цена *"]];
    stage.innerHTML = `
      <div class="map-grid">${fields.map(([k, label]) => `
        <label>${label}<select data-map="${k}">${colOptions(imp.mapping[k])}</select></label>`).join("")}
      </div>
      <label class="check"><input type="checkbox" id="imp-header" ${imp.has_header ? "checked" : ""}>
        Первая строка — заголовок (не импортировать)</label>
      <div id="imp-preview"></div>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="imp-cancel">Отмена</button>
        <button type="button" class="btn btn-primary" id="imp-commit" disabled>Добавить позиции</button>
      </div>`;
    stage.querySelectorAll("[data-map]").forEach(sel => sel.onchange = () => {
      imp.mapping[sel.dataset.map] = sel.value === "" ? null : Number(sel.value);
      refreshPreview();
    });
    stage.querySelector("#imp-header").onchange = e => { imp.has_header = e.target.checked; refreshPreview(); };
    stage.querySelector("#imp-cancel").onclick = closeModal;
    stage.querySelector("#imp-commit").onclick = doCommit;
  }

  async function refreshPreview() {
    const box = stage.querySelector("#imp-preview");
    const commitBtn = stage.querySelector("#imp-commit");
    if (!box) return;
    if (Object.values(imp.mapping).some(v => v === null || v === undefined)) {
      box.innerHTML = `<p class="muted">Сопоставьте все четыре колонки, чтобы увидеть предпросмотр.</p>`;
      commitBtn.disabled = true;
      return;
    }
    box.innerHTML = `<p class="muted">Проверяем строки…</p>`;
    try {
      const pv = await api(`/api/projects/${pid}/estimate/preview`, { method: "POST",
        body: { filename: imp.filename, content_b64: imp.content_b64,
                mapping: imp.mapping, has_header: imp.has_header } });
      imp.preview = pv;
      const rows = pv.rows.map(r => `
        <tr class="${r.ok ? "" : "row-bad"}">
          <td class="num">${r.row_num}</td>
          <td>${esc(r.name)}</td><td>${esc(r.unit)}</td>
          <td class="num">${esc(r.qty)}</td><td class="num">${esc(r.price)}</td>
          <td>${r.ok ? `<b>${money(r.amount_kop)}</b>` :
            `<span class="err-text">${r.errors.map(esc).join("; ")}</span>`}</td>
        </tr>`).join("");
      box.innerHTML = `
        ${pv.duplicate ? banner("Этот файл с тем же сопоставлением уже импортирован на этот объект. Повторная загрузка не создаст дубли.", "warn") : ""}
        ${pv.invalid_count ? banner(`Строк с ошибками: ${pv.invalid_count}. Такие строки не будут добавлены, пока ошибки не исправлены.`, "warn") : ""}
        <div class="table-wrap preview-wrap"><table>
          <thead><tr><th>№ строки</th><th>Наименование</th><th>Ед.</th>
          <th class="num">Количество</th><th class="num">Цена</th><th>Сумма / ошибка</th></tr></thead>
          <tbody>${rows}</tbody></table></div>
        <div class="sum-line">Корректных строк: <b>${pv.valid_count}</b> ·
          С ошибками: <b>${pv.invalid_count}</b> ·
          Итог до записи: <b>${money(pv.total_kop)}</b></div>`;
      commitBtn.disabled = pv.valid_count === 0 || pv.duplicate;
      commitBtn.textContent = pv.duplicate ? "Уже импортировано" : `Добавить ${pv.valid_count} поз.`;
    } catch (e) {
      box.innerHTML = "";
      setBanner(m, e.message);
      commitBtn.disabled = true;
    }
  }

  async function doCommit() {
    const btn = stage.querySelector("#imp-commit");
    busy(btn, true, "Записываем…");
    try {
      const res = await api(`/api/projects/${pid}/estimate/commit`, { method: "POST",
        body: { filename: imp.filename, content_b64: imp.content_b64,
                mapping: imp.mapping, has_header: imp.has_header } });
      closeModal();
      toast(res.message, res.duplicate ? "warn" : "ok");
      await renderProject(pid);
    } catch (e) {
      busy(btn, false);
      setBanner(m, e.message + " Заполненные поля и файл сохранены — исправьте ошибки и повторите.");
    }
  }
}


function openManualItemModal(data) {
  const pid = data.project.id;
  const m = openModal(`
    <h2>Позиция сметы вручную</h2>
    <p class="muted small">Для разовых работ без файла сметы. Количество и цена — числа больше нуля, десятичная запятая допустима.</p>
    <div id="mi-err"></div>
    <form id="mi-form">
      <label>Наименование<input name="name" placeholder="например, Кладка перегородок" required></label>
      <label>Единица<input name="unit" placeholder="м², м, шт, т" required></label>
      <label>Количество<input name="qty" inputmode="decimal" placeholder="например, 25" required></label>
      <label>Цена за единицу, ₽<input name="price" inputmode="decimal" placeholder="например, 1500" required></label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="mi-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Добавить в смету</button>
      </div>
    </form>`);
  m.querySelector("#mi-cancel").onclick = closeModal;
  m.querySelector("#mi-form").onsubmit = async e => {
    e.preventDefault();
    const f = e.target, btn = f.querySelector("button[type=submit]");
    busy(btn, true);
    try {
      await api(`/api/projects/${pid}/estimate/manual`, { method: "POST", body: {
        name: f.elements.name.value, unit: f.elements.unit.value,
        qty: f.elements.qty.value, price: f.elements.price.value } });
      closeModal(); toast("Позиция добавлена в смету"); renderProject(pid);
    } catch (err) {
      busy(btn, false);
      setBanner(m, err.message + " Введённые поля сохранены.");
    }
  };
}

function openToPriceBookModal(it, pid) {
  const m = openModal(`
    <h2>В справочник расценок</h2>
    <p class="muted small">Позиция «${esc(it.name)}» (${qty(it.qty_milli)} ${esc(it.unit)} × ${money(it.price_kop)})
    сохранится в общий справочник компании и будет предлагаться для других объектов.</p>
    <div id="tb-err"></div>
    <form id="tb-form">
      <label>Раздел справочника<input name="section" placeholder="например, Отделочные работы"></label>
      <label>Заметка<input name="note" placeholder="необязательно"></label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="tb-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Сохранить в справочник</button>
      </div>
    </form>`);
  m.querySelector("#tb-cancel").onclick = closeModal;
  m.querySelector("#tb-form").onsubmit = async e => {
    e.preventDefault();
    const f = e.target, btn = f.querySelector("button[type=submit]");
    busy(btn, true);
    try {
      await api(`/api/estimate-items/${it.id}/to-price-book`, { method: "POST", body: {
        section: f.elements.section.value, note: f.elements.note.value } });
      closeModal(); toast("Позиция сохранена в справочник расценок"); renderProject(pid);
    } catch (err) {
      busy(btn, false);
      setBanner(m, err.message + " Введённые поля сохранены.");
    }
  };
}

async function openFromPriceBookModal(data) {
  const pid = data.project.id;
  let book;
  try {
    book = await api("/api/price-book");
  } catch (err) {
    toast(err.message, "error");
    return;
  }
  const m = openModal(`
    <h2>Добавить из справочника расценок</h2>
    <div id="fb-err"></div>
    <label>Поиск по справочнику<input id="fb-q" placeholder="название или раздел"></label>
    <div id="fb-list"></div>
    <div class="modal-actions">
      <button type="button" class="btn btn-ghost" id="fb-cancel">Отмена</button>
      <button type="button" class="btn btn-primary" id="fb-add">Добавить выбранные</button>
    </div>`);
  const list = m.querySelector("#fb-list");
  function draw(q) {
    const needle = (q || "").trim().toLowerCase();
    const items = (book.items || []).filter(it =>
      !needle || it.name.toLowerCase().includes(needle) || (it.section || "").toLowerCase().includes(needle));
    list.innerHTML = items.length ? items.map(it => `
      <label class="check bill-line">
        <input type="checkbox" value="${it.id}">
        <span><b>${esc(it.name)}</b> — ${qty(it.qty_milli)} ${esc(it.unit)} × ${money(it.price_kop)}
        ${it.section ? `<span class="muted small">· ${esc(it.section)}</span>` : ""}</span>
      </label>`).join("")
      : `<p class="muted">В справочнике пока нет позиций${needle ? " по этому запросу" : ""}.
         Добавить можно кнопкой «В справочник» в смете любого объекта.</p>`;
  }
  draw("");
  m.querySelector("#fb-q").oninput = e => draw(e.target.value);
  m.querySelector("#fb-cancel").onclick = closeModal;
  m.querySelector("#fb-add").onclick = async e => {
    const ids = [...list.querySelectorAll('input[type="checkbox"]:checked')].map(c => Number(c.value));
    if (!ids.length) { setBanner(m, "Выберите хотя бы одну позицию."); return; }
    busy(e.target, true);
    try {
      const r = await api(`/api/projects/${pid}/estimate/from-price-book`, { method: "POST", body: { ids } });
      closeModal(); toast(`Добавлено позиций: ${r.added}`); renderProject(pid);
    } catch (err) {
      busy(e.target, false);
      setBanner(m, err.message);
    }
  };
}

/* ---------- задачи ---------- */

function renderTasksTab(body, data) {
  const cards = data.tasks.map(t => `
    <div class="card">
      <div class="pc-head"><h3>${esc(t.item_name)}</h3>${taskDueBadge(t)}</div>
      <div class="muted small">Прораб: ${esc(t.assignee_name)} · ставка сметы: ${money(t.price_kop)} / ${esc(t.unit)}</div>
      <div class="muted small">Период: ${fmtDate(t.start_date || t.due_date)} — ${fmtDate(t.due_date)}${t.depends_on_id ? ` · после задачи №${t.depends_on_id}` : ""}</div>
      <div class="actions"><button class="btn btn-ghost btn-sm" data-dates="${t.id}">Сроки и зависимости</button></div>
      ${progressBar(t.progress_pct, t.overdue)}
      <div class="kv four">
        <div><span class="muted">План</span><b>${qty(t.plan_milli)} ${esc(t.unit)}</b></div>
        <div><span class="muted">На проверке</span><b>${qty(t.pending_milli)} ${esc(t.unit)}</b></div>
        <div><span class="muted">Принято</span><b>${qty(t.accepted_milli)} ${esc(t.unit)}</b></div>
        <div><span class="muted">Осталось</span><b>${qty(Math.max(0, t.remaining_milli))} ${esc(t.unit)}</b></div>
      </div>
    </div>`).join("");
  body.innerHTML = `
    <div class="toolbar-row"><button class="btn btn-primary" id="task-btn"
      ${data.estimate.length ? "" : "disabled"}>Создать задачу</button></div>
    ${data.tasks.length ? `<div class="grid">${cards}</div>`
    : `<div class="card empty"><h3>Задач пока нет</h3>
       <p>${data.estimate.length
          ? "Следующий шаг: создайте задачу — выберите позицию сметы, прораба, срок и плановый объём."
          : "Сначала загрузите смету на вкладке «Смета», затем создайте задачу."}</p></div>`}`;
  document.getElementById("task-btn").onclick = () => openTaskModal(data);
  body.querySelectorAll("[data-dates]").forEach(b => b.onclick = () => {
    const t = data.tasks.find(x => x.id === Number(b.dataset.dates));
    openTaskDatesModal(t, data);
  });
}

function openTaskDatesModal(t, data) {
  const pid = data.project.id;
  const others = data.tasks.filter(x => x.id !== t.id);
  const item = data.estimate.find(x => x.id === t.estimate_item_id);
  const otherAllocated = others.filter(x => x.estimate_item_id === t.estimate_item_id)
    .reduce((sum, x) => sum + x.plan_milli, 0);
  const maxPlan = Math.max(0, (item?.qty_milli || 0) - otherAllocated);
  const m = openModal(`
    <h2>Сроки и зависимости</h2>
    <p class="muted small">Задача: <b>${esc(t.item_name)}</b>. Предшествующая задача не может создать цикл.</p>
    <div id="td-err"></div>
    <form id="td-form">
      <label>Плановый объём (${esc(item?.unit || "")})
        <input name="plan" inputmode="decimal" value="${qty(t.plan_milli).replace(/\s/g, "")}" required></label>
      <p class="muted small">Уже принято: ${qty(t.accepted_milli || 0)}. Максимум с учётом других задач по позиции: ${qty(maxPlan)}.</p>
      <label>Начало<input type="date" name="start" value="${esc(t.start_date || t.due_date)}"></label>
      <label>Срок (окончание)<input type="date" name="due" value="${esc(t.due_date)}" required></label>
      <label>После задачи
        <select name="dep">
          <option value="">— нет предшествующей —</option>
          ${others.map(x => `<option value="${x.id}" ${x.id === t.depends_on_id ? "selected" : ""}>${esc(x.item_name)} (срок ${esc(x.due_date)})</option>`).join("")}
        </select></label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="td-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Сохранить</button>
      </div>
    </form>`);
  m.querySelector("#td-cancel").onclick = closeModal;
  m.querySelector("#td-form").onsubmit = async e => {
    e.preventDefault();
    const f = e.target, btn = f.querySelector("button[type=submit]");
    busy(btn, true);
    try {
      await api(`/api/tasks/${t.id}`, { method: "PATCH", body: {
        plan_qty: f.elements.plan.value,
        start_date: f.elements.start.value, due_date: f.elements.due.value,
        depends_on_id: f.elements.dep.value || null } });
      closeModal(); toast("План и сроки задачи обновлены"); renderProject(pid);
    } catch (err) {
      busy(btn, false);
      setBanner(m, err.message + " Введённые поля сохранены.");
    }
  };
}

function openTaskModal(data) {
  const pid = data.project.id;
  const m = openModal(`
    <h2>Новая задача прорабу</h2>
    <div id="task-err"></div>
    <form id="task-form">
      <label>Позиция сметы
        <select name="item" required>
          <option value="">— выберите —</option>
          ${data.estimate.map(it => `<option value="${it.id}">${esc(it.name)} (${qty(it.qty_milli)} ${esc(it.unit)})</option>`).join("")}
        </select></label>
      <div id="item-info" class="muted small"></div>
      <label>Прораб
        <select name="assignee" required>
          <option value="">— выберите —</option>
          ${data.foremen.map(u => `<option value="${u.id}">${esc(u.name)}</option>`).join("")}
        </select></label>
      <label>Начало<input type="date" name="start"></label>
      <label>Срок<input type="date" name="due" required></label>
      <label>После задачи (необязательно)
        <select name="dep">
          <option value="">— нет предшествующей —</option>
          ${data.tasks.map(x => `<option value="${x.id}">${esc(x.item_name)} (срок ${esc(x.due_date)})</option>`).join("")}
        </select></label>
      <label>Плановый объём <span id="plan-unit" class="muted"></span>
        <input name="plan" inputmode="decimal" placeholder="например, 50" required></label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Создать задачу</button>
      </div>
    </form>`);
  const f = m.querySelector("#task-form");
  const due = new Date(); due.setDate(due.getDate() + 7);
  f.due.value = due.toISOString().slice(0, 10);
  const start = new Date(); start.setDate(start.getDate() - 2);
  f.start.value = start.toISOString().slice(0, 10);
  f.item.onchange = () => {
    const it = data.estimate.find(x => x.id === Number(f.item.value));
    const available = it ? Math.max(0, it.qty_milli - (it.planned_milli || 0)) : 0;
    m.querySelector("#item-info").textContent = it
      ? `В смете: ${qty(it.qty_milli)} ${it.unit}; уже распределено: ${qty(it.planned_milli || 0)}; свободно: ${qty(available)}. Ставка: ${money(it.price_kop)} за ${it.unit}.`
      : "";
    m.querySelector("#plan-unit").textContent = it ? `(${it.unit}; доступно ${qty(available)})` : "";
    if (it) f.plan.value = qty(available).replace(/\s/g, "");
  };
  m.querySelector("#cancel").onclick = closeModal;
  f.onsubmit = async e => {
    e.preventDefault();
    const btn = f.querySelector("button[type=submit]");
    busy(btn, true);
    try {
      await api(`/api/projects/${pid}/tasks`, { method: "POST", body: {
        estimate_item_id: Number(f.item.value), assignee_id: Number(f.assignee.value),
        start_date: f.start.value, due_date: f.due.value,
        depends_on_id: f.dep.value ? Number(f.dep.value) : null,
        plan_qty: f.plan.value } });
      closeModal(); toast("Задача создана"); state.tab = "tasks"; renderProject(pid);
    } catch (err) {
      busy(btn, false);
      setBanner(m, err.message + " Заполненные поля сохранены.");
    }
  };
}

/* ---------- отчёты и приёмка ---------- */

function reportPhotoGallery(photos) {
  if (!Array.isArray(photos) || !photos.length) return "";
  return `<div class="report-photo-grid" aria-label="Фотографии выполненных работ">
    ${photos.map(photo => `<a href="/api/files/${photo.id}" target="_blank" rel="noopener"
      aria-label="Открыть фотографию: ${esc(photo.name)}">
      <img src="/api/files/${photo.id}" alt="${esc(photo.name)}" loading="lazy">
    </a>`).join("")}
  </div>`;
}

function renderReportsTab(body, data) {
  const sorted = [...data.reports].sort((a, b) =>
    (a.status === "submitted" ? 0 : 1) - (b.status === "submitted" ? 0 : 1) || b.id - a.id);
  const cards = sorted.map(r => {
    const actions = r.status === "submitted" ? `
      <div class="actions" data-actions="${r.id}">
        <button class="btn btn-ok btn-sm" data-act="all">Принять всё (${qty(r.qty_milli)} ${esc(r.unit)})</button>
        <button class="btn btn-ghost btn-sm" data-act="part">Принять часть…</button>
        <button class="btn btn-bad btn-sm" data-act="return">Вернуть…</button>
      </div>
      <div class="decision-box" data-box="${r.id}"></div>` : "";
    const outcome = r.status === "accepted"
      ? `<div class="small">Принято: <b>${qty(r.accepted_milli)} ${esc(r.unit)}</b> из ${qty(r.qty_milli)} ${esc(r.unit)}
         ${r.accepted_milli < r.qty_milli ? `· не оплачивается: ${qty(r.qty_milli - r.accepted_milli)} ${esc(r.unit)}` : ""}
         ${r.invoiced_milli ? `· выставлено в документах: ${qty(r.invoiced_milli)} ${esc(r.unit)}` : "· ещё не выставлено"}</div>`
      : r.status === "returned"
      ? `<div class="small err-text">Возвращено: ${esc(r.decision_comment)}</div>` : "";
    return `
    <div class="card report-card" data-report="${r.id}">
      <div class="pc-head"><h3>${esc(r.item_name)}</h3>${reportBadge(r)}</div>
      <div class="muted small">${esc(r.author_name)} · ${fmtDate(r.created_at)} · отчёт №${r.id}</div>
      <div>Выполнено: <b>${qty(r.qty_milli)} ${esc(r.unit)}</b> · дата работ: ${esc(r.work_date || "не указана")}${r.comment ? ` · «${esc(r.comment)}»` : ""}</div>
      ${r.material_consumption?.length ? `<div class="small"><b>Расход материалов:</b> ${r.material_consumption.map(x => `${esc(x.material_name_snapshot)} — ${x.actual_qty_milli == null ? "не указан" : qty(x.actual_qty_milli) + " " + esc(x.material_unit_snapshot)}`).join("; ")}</div>` : ""}
      ${reportPhotoGallery(r.photos)}
      ${outcome}
      ${r.status === "accepted" && r.decider_name ? `<div class="muted small">Принял: ${esc(r.decider_name)} · ${fmtDate(r.decided_at)}</div>` : ""}
      ${actions}
    </div>`;
  }).join("");
  body.innerHTML = cards || `<div class="card empty"><h3>Отчётов пока нет</h3>
    <p>Следующий шаг: прораб сдаёт работу со своего телефона — отчёт появится здесь на приёмку.</p></div>`;

  body.querySelectorAll("[data-actions]").forEach(box => {
    const rid = Number(box.dataset.actions);
    const r = data.reports.find(x => x.id === rid);
    const card = body.querySelector(`[data-report="${rid}"]`);
    const dbox = body.querySelector(`[data-box="${rid}"]`);
    async function decide(payload, btn) {
      busy(btn, true);
      try {
        await api(`/api/reports/${rid}/decision`, { method: "POST", body: payload });
        toast(payload.action === "return" ? "Отчёт возвращён прорабу" : "Работа принята");
        renderProject(data.project.id);
      } catch (e) {
        busy(btn, false);
        setBanner(dbox, e.message + " Введённые значения сохранены.");
      }
    }
    box.querySelector('[data-act="all"]').onclick = e =>
      decide({ action: "accept" }, e.target);
    box.querySelector('[data-act="part"]').onclick = () => {
      dbox.innerHTML = `
        <div class="inline-form">
          <label>Принять, ${esc(r.unit)} (сдано ${qty(r.qty_milli)})
            <input inputmode="decimal" id="part-qty" placeholder="например, 42"></label>
          <label>Комментарий (необязательно)<input id="part-comment"></label>
          <div class="actions">
            <button class="btn btn-ok btn-sm" id="part-ok">Принять часть</button>
            <button class="btn btn-ghost btn-sm" id="part-cancel">Отмена</button>
          </div>
        </div>`;
      dbox.querySelector("#part-cancel").onclick = () => { dbox.innerHTML = ""; };
      dbox.querySelector("#part-ok").onclick = e =>
        decide({ action: "accept", accepted_qty: dbox.querySelector("#part-qty").value,
                 comment: dbox.querySelector("#part-comment").value }, e.target);
    };
    box.querySelector('[data-act="return"]').onclick = () => {
      dbox.innerHTML = `
        <div class="inline-form">
          <label>Причина возврата (обязательно)
            <input id="ret-comment" placeholder="что исправить прорабу"></label>
          <div class="actions">
            <button class="btn btn-bad btn-sm" id="ret-ok">Вернуть отчёт</button>
            <button class="btn btn-ghost btn-sm" id="ret-cancel">Отмена</button>
          </div>
        </div>`;
      dbox.querySelector("#ret-cancel").onclick = () => { dbox.innerHTML = ""; };
      dbox.querySelector("#ret-ok").onclick = e =>
        decide({ action: "return", comment: dbox.querySelector("#ret-comment").value }, e.target);
    };
  });
}


/* ---------- авансы заказчика ---------- */
async function renderCustomerAdvancesTab(body, data) {
  const pid = data.project.id;
  body.innerHTML = '<div class="card empty">Загружаем регистр авансов…</div>';
  try {
    const ledger = await api('/api/projects/' + pid + '/customer-advances');
    const methods = { bank: 'Банк', cash: 'Наличные', card: 'Карта', other: 'Другое' };
    const invoices = (data.documents || []).filter(d => d.kind === 'invoice' && d.status !== 'voided' && Number(d.debt_kop || 0) > 0);
    let html = '<div class="stats">' +
      '<div class="stat card"><span class="muted">Получено авансов</span><b>' + money(ledger.received_total_kop) + '</b></div>' +
      '<div class="stat card"><span class="muted">Зачтено в счета</span><b>' + money(ledger.allocated_total_kop) + '</b></div>' +
      '<div class="stat card"><span class="muted">Возвращено</span><b>' + money(ledger.refunded_total_kop) + '</b></div>' +
      '<div class="stat card"><span class="muted">Незачтённый остаток</span><b>' + money(ledger.available_total_kop) + '</b></div></div>' +
      '<div class="toolbar-row"><div><h3 style="margin:0">Авансы заказчика</h3><p class="muted small">Поступления, зачёты и возвраты ведутся раздельно.</p></div>' +
      '<button class="btn btn-primary btn-sm" id="customer-advance-add">Зафиксировать поступление</button></div>' +
      '<div class="card"><p class="muted small" style="margin:0"><b>Правило учёта:</b> поступление аванса не является оплатой конкретного счёта. Задолженность уменьшается только после отдельного зачёта. Возврат уменьшает свободный остаток, не удаляя исходное поступление.</p></div>';
    if (ledger.advances.length) {
      ledger.advances.forEach(a => {
        html += '<div class="card doc-row"><div><b>' + money(a.amount_kop) + ' · ' + fmtDate(a.receipt_date) + '</b>' +
          '<div class="muted small">' + esc(methods[a.method] || a.method) + ' · ' + esc(a.comment || 'Без комментария') + '</div>' +
          '<div class="muted small">Зачтено: ' + money(a.allocated_kop) + ' · возвращено: ' + money(a.refunded_kop) + '</div>' +
          '<div class="muted small">Свободный остаток: <b>' + money(a.available_kop) + '</b></div>' +
          '<div class="muted small">Внёс: ' + esc(a.created_by_name || 'Пользователь') + '</div></div><div class="actions">';
        if (a.available_kop > 0 && invoices.length) html += '<button class="btn btn-ghost btn-sm" data-advance-allocate="' + a.id + '">Зачесть в счёт</button>';
        if (a.available_kop > 0) html += '<button class="btn btn-ghost btn-sm" data-advance-refund="' + a.id + '">Вернуть остаток</button>';
        html += '</div></div>';
      });
    } else html += '<div class="card empty">Поступлений аванса пока нет.</div>';
    html += '<div class="section-heading"><div><h3>История зачётов</h3></div></div>';
    if (ledger.allocations.length) ledger.allocations.forEach(x => {
      html += '<div class="card doc-row"><div><b>' + money(x.net_amount_kop) + ' из ' + money(x.amount_kop) + ' · счёт №' + esc(x.invoice_number) + '</b>' +
        '<div class="muted small">' + fmtDate(x.allocated_date) + ' · ' + esc(x.comment || 'Зачёт аванса') + '</div>' +
        '<div class="muted small">Аванс №' + x.advance_id + ' · сторнировано: ' + money(x.reversed_kop) + '</div></div><div class="actions">' +
        (x.net_amount_kop > 0 ? '<button class="btn btn-ghost btn-sm" data-allocation-reverse="' + x.id + '">Сторнировать</button>' : '<span class="badge">Полностью сторнирован</span>') +
        '</div></div>';
    }); else html += '<div class="card empty">Зачётов пока нет.</div>';
    html += '<div class="section-heading"><div><h3>История сторно зачётов</h3></div></div>';
    if (ledger.allocation_reversals.length) ledger.allocation_reversals.forEach(x => {
      html += '<div class="card doc-row"><div><b>' + money(x.amount_kop) + ' · счёт №' + esc(x.invoice_number) + '</b>' +
        '<div class="muted small">' + fmtDate(x.reversal_date) + ' · ' + esc(x.reason) + '</div>' +
        '<div class="muted small">Зачёт №' + x.allocation_id + ' · ' + esc(x.created_by_name || 'Пользователь') + '</div></div><span class="badge">Сторно</span></div>';
    }); else html += '<div class="card empty">Сторно пока не проводилось.</div>';
    html += '<div class="section-heading"><div><h3>История возвратов</h3></div></div>';
    if (ledger.refunds.length) ledger.refunds.forEach(x => {
      html += '<div class="card doc-row"><div><b>' + money(x.amount_kop) + ' · ' + fmtDate(x.refund_date) + '</b>' +
        '<div class="muted small">' + esc(methods[x.method] || x.method) + ' · ' + esc(x.comment || 'Возврат заказчику') + '</div>' +
        '<div class="muted small">Аванс №' + x.advance_id + '</div></div><span class="badge">Возвращено</span></div>';
    }); else html += '<div class="card empty">Возвратов пока нет.</div>';
    body.innerHTML = html;
    body.querySelector('#customer-advance-add').onclick = () => openCustomerAdvanceReceiptModal(pid);
    body.querySelectorAll('[data-advance-allocate]').forEach(button => button.onclick = () =>
      openCustomerAdvanceAllocationModal(pid, ledger.advances.find(a => a.id === Number(button.dataset.advanceAllocate)), invoices));
    body.querySelectorAll('[data-advance-refund]').forEach(button => button.onclick = () =>
      openCustomerAdvanceRefundModal(pid, ledger.advances.find(a => a.id === Number(button.dataset.advanceRefund))));
    body.querySelectorAll('[data-allocation-reverse]').forEach(button => button.onclick = () => {
      const allocation = ledger.allocations.find(x => x.id === Number(button.dataset.allocationReverse));
      if (allocation) openCustomerAdvanceAllocationReversalModal(pid, allocation);
    });
  } catch (err) {
    body.innerHTML = '<div class="card empty">' + banner(err.message) + '</div>';
  }
}

function customerAdvanceRequestId(prefix) {
  const token = crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2);
  return (prefix + '-' + token).replace(/[^A-Za-z0-9_-]/g, '').slice(0, 64);
}

function openCustomerAdvanceReceiptModal(pid) {
  const m = openModal('<h2>Поступление аванса заказчика</h2><p class="muted small">Поступление не оплачивает счёт до оформления зачёта.</p>' +
    '<div id="customer-advance-error"></div><form id="customer-advance-form">' +
    '<label>Дата поступления<input name="receipt_date" type="date" required></label>' +
    '<label>Сумма, ₽<input name="amount" inputmode="decimal" placeholder="Например, 150000,00" required></label>' +
    '<label>Способ поступления<select name="method"><option value="bank">Банк</option><option value="cash">Наличные</option><option value="card">Карта</option><option value="other">Другое</option></select></label>' +
    '<label>Основание / комментарий<textarea name="comment" rows="2" maxlength="500"></textarea></label>' +
    '<div class="modal-actions"><button type="button" class="btn btn-ghost" id="customer-advance-cancel">Отмена</button><button type="submit" class="btn btn-primary">Зафиксировать поступление</button></div></form>');
  const form = m.querySelector('#customer-advance-form');
  form.elements.receipt_date.value = new Date().toISOString().slice(0, 10);
  m.querySelector('#customer-advance-cancel').onclick = closeModal;
  form.onsubmit = async event => {
    event.preventDefault(); const button = form.querySelector('button[type="submit"]'); busy(button, true);
    try {
      await api('/api/projects/' + pid + '/customer-advances', { method: 'POST', body: {
        request_id: customerAdvanceRequestId('advance-receipt'), receipt_date: form.elements.receipt_date.value,
        amount: form.elements.amount.value, method: form.elements.method.value, comment: form.elements.comment.value,
      }});
      closeModal(); toast('Поступление аванса зафиксировано'); renderProject(pid);
    } catch (err) { busy(button, false); setBanner(m, err.message); }
  };
}

function openCustomerAdvanceAllocationModal(pid, advance, invoices) {
  if (!advance || !invoices.length) return;
  const options = invoices.map(d => '<option value="' + d.id + '">№' + esc(d.number) + ' · долг ' + money(d.debt_kop) + '</option>').join('');
  const m = openModal('<h2>Зачёт аванса в счёт</h2><p class="muted small">Свободный остаток: <b>' + money(advance.available_kop) + '</b>.</p>' +
    '<div id="customer-advance-error"></div><form id="customer-advance-form"><label>Счёт<select name="invoice_document_id" required>' + options + '</select></label>' +
    '<label>Сумма зачёта, ₽<input name="amount" inputmode="decimal" required></label>' +
    '<label>Дата зачёта<input name="allocated_date" type="date" required></label><label>Комментарий<input name="comment" maxlength="500"></label>' +
    '<div class="modal-actions"><button type="button" class="btn btn-ghost" id="customer-advance-cancel">Отмена</button><button type="submit" class="btn btn-primary">Зачесть аванс</button></div></form>');
  const form = m.querySelector('#customer-advance-form');
  form.elements.allocated_date.value = new Date().toISOString().slice(0, 10);
  m.querySelector('#customer-advance-cancel').onclick = closeModal;
  form.onsubmit = async event => {
    event.preventDefault(); const button = form.querySelector('button[type="submit"]'); busy(button, true);
    try {
      await api('/api/customer-advances/' + advance.id + '/allocations', { method: 'POST', body: {
        request_id: customerAdvanceRequestId('advance-allocation'),
        invoice_document_id: Number(form.elements.invoice_document_id.value), amount: form.elements.amount.value,
        allocated_date: form.elements.allocated_date.value, comment: form.elements.comment.value,
      }});
      closeModal(); toast('Аванс зачтён в счёт'); renderProject(pid);
    } catch (err) { busy(button, false); setBanner(m, err.message); }
  };
}

function openCustomerAdvanceAllocationReversalModal(pid, allocation) {
  const remaining = Number(allocation.net_amount_kop || 0);
  if (!remaining) return;
  const m = openModal('<h2>Сторно зачёта аванса</h2>' +
    '<p class="muted small">Исходная запись останется в истории. Не сторнированный остаток: <b>' + money(remaining) + '</b>.</p>' +
    '<div id="customer-advance-error"></div><form id="customer-advance-form">' +
    '<label>Сумма сторно, ₽<input name="amount" inputmode="decimal" value="' + (remaining / 100).toFixed(2) + '" required></label>' +
    '<label>Дата сторно<input name="reversal_date" type="date" required></label>' +
    '<label>Причина (обязательно)<textarea name="reason" rows="3" maxlength="500" required></textarea></label>' +
    '<div class="modal-actions"><button type="button" class="btn btn-ghost" id="customer-advance-cancel">Отмена</button>' +
    '<button type="submit" class="btn btn-primary">Провести сторно</button></div></form>');
  const form = m.querySelector('#customer-advance-form');
  form.elements.reversal_date.value = new Date().toISOString().slice(0, 10);
  m.querySelector('#customer-advance-cancel').onclick = closeModal;
  form.onsubmit = async event => {
    event.preventDefault();
    const button = form.querySelector('button[type="submit"]'); busy(button, true);
    try {
      await api('/api/customer-advance-allocations/' + allocation.id + '/reverse', {
        method: 'POST', body: {
          request_id: customerAdvanceRequestId('advance-reversal'),
          amount: form.elements.amount.value,
          reversal_date: form.elements.reversal_date.value,
          reason: form.elements.reason.value,
        }
      });
      closeModal(); toast('Сторно зачёта проведено'); renderProject(pid);
    } catch (err) { busy(button, false); setBanner(m, err.message); }
  };
}

function openCustomerAdvanceRefundModal(pid, advance) {
  if (!advance || advance.available_kop <= 0) return;
  const m = openModal('<h2>Возврат остатка аванса</h2><p class="muted small">Доступно к возврату: <b>' + money(advance.available_kop) + '</b>. Зачтённые суммы вернуть нельзя.</p>' +
    '<div id="customer-advance-error"></div><form id="customer-advance-form"><label>Дата возврата<input name="refund_date" type="date" required></label>' +
    '<label>Сумма возврата, ₽<input name="amount" inputmode="decimal" required></label>' +
    '<label>Способ возврата<select name="method"><option value="bank">Банк</option><option value="cash">Наличные</option><option value="card">Карта</option><option value="other">Другое</option></select></label>' +
    '<label>Основание / комментарий<input name="comment" maxlength="500"></label>' +
    '<div class="modal-actions"><button type="button" class="btn btn-ghost" id="customer-advance-cancel">Отмена</button><button type="submit" class="btn btn-primary">Зафиксировать возврат</button></div></form>');
  const form = m.querySelector('#customer-advance-form');
  form.elements.refund_date.value = new Date().toISOString().slice(0, 10);
  m.querySelector('#customer-advance-cancel').onclick = closeModal;
  form.onsubmit = async event => {
    event.preventDefault(); const button = form.querySelector('button[type="submit"]'); busy(button, true);
    try {
      await api('/api/customer-advances/' + advance.id + '/refunds', { method: 'POST', body: {
        request_id: customerAdvanceRequestId('advance-refund'), refund_date: form.elements.refund_date.value,
        amount: form.elements.amount.value, method: form.elements.method.value, comment: form.elements.comment.value,
      }});
      closeModal(); toast('Возврат аванса зафиксирован'); renderProject(pid);
    } catch (err) { busy(button, false); setBanner(m, err.message); }
  };
}

/* ---------- документы ---------- */

function renderProjectExpensesTab(body, data) {
  const pid = data.project.id;
  const expenses = data.project_expenses || [];
  const active = expenses.filter(x => x.status === "active");
  const voided = expenses.filter(x => x.status === "voided");
  const total = active.reduce((sum, x) => sum + Number(x.amount_kop || 0), 0);
  const methods = { bank: "Банк", cash: "Наличные", card: "Карта", other: "Другое" };
  body.innerHTML = `
    <div class="toolbar-row">
      <div><h3 style="margin:0">Прямые расходы объекта</h3>
        <p class="muted small">Активных записей: ${active.length} · аннулировано: ${voided.length}</p></div>
      <div class="actions"><b>${money(total)}</b>
        <button class="btn btn-primary btn-sm" id="project-expense-add">Добавить расход</button></div>
    </div>
    <div class="card">
      <p class="muted small" style="margin-top:0"><b>Что сюда вносить:</b> аренда техники, топливо для работ, проживание, связь, мелкие хозяйственные и прочие расходы непосредственно по объекту.</p>
      <p class="muted small"><b>Не дублируйте:</b> закупку материалов, доставку закупок и складские движения — они уже учитываются в снабжении; оплату выставленного счёта — во вкладке «Акты и счета». Эта ведомость не меняет суммы счетов, оплат и складских остатков.</p>
    </div>
    ${expenses.length ? expenses.map(x => `
      <div class="card doc-row">
        <div>
          <b>${esc(x.category)}</b> ${x.status === "voided" ? badge("Аннулирован", "b-bad") : badge("Учтён", "b-ok")}
          <div class="muted small">${fmtDate(x.expense_date)} · ${money(x.amount_kop)} · ${esc(methods[x.method] || x.method)}</div>
          ${x.payee ? `<div class="muted small">Получатель: ${esc(x.payee)}</div>` : ""}
          ${x.comment ? `<div class="small">${esc(x.comment)}</div>` : ""}
          <div class="muted small">Внёс: ${esc(x.created_by_name || "Пользователь")} · ${fmtDate(x.created_at)}</div>
          ${x.status === "voided" ? `<div class="muted small">Причина аннулирования: ${esc(x.void_reason || "—")} · ${fmtDate(x.voided_at)}</div>` : ""}
        </div>
        ${x.status === "active" ? `<button class="btn btn-ghost btn-sm" data-expense-void="${x.id}">Аннулировать</button>` : ""}
      </div>`).join("") : `
      <div class="card empty"><h3>Прямых расходов пока нет</h3>
        <p>Добавьте только те расходы, которые не отражены в закупках, складском учёте или оплатах по счетам.</p></div>`}
    `;
  const add = body.querySelector("#project-expense-add");
  if (add) add.onclick = () => openProjectExpenseModal(data);
  body.querySelectorAll("[data-expense-void]").forEach(button => {
    button.onclick = () => openProjectExpenseVoidModal(pid, Number(button.dataset.expenseVoid));
  });
}


function openProjectExpenseModal(data) {
  const pid = data.project.id;
  const requestId = (crypto.randomUUID ? crypto.randomUUID() :
    String(Date.now()) + Math.random().toString(16).slice(2)).replace(/[^A-Za-z0-9_-]/g, "").slice(0, 64);
  const m = openModal(`
    <h2>Прямой расход объекта</h2>
    <p class="muted small">Записывайте расходы, которые не прошли через закупки, склад или оплату счёта.</p>
    <div id="project-expense-error"></div>
    <form id="project-expense-form">
      <label>Дата расхода<input name="expense_date" type="date" required></label>
      <label>Категория<select name="category" required>
        <option value="Аренда техники">Аренда техники</option>
        <option value="Топливо и эксплуатация">Топливо и эксплуатация</option>
        <option value="Проживание и командировки">Проживание и командировки</option>
        <option value="Связь и административные">Связь и административные</option>
        <option value="Хозяйственные расходы">Хозяйственные расходы</option>
        <option value="Прочее">Прочее</option>
      </select></label>
      <label>Получатель / контрагент<input name="payee" maxlength="160" placeholder="Организация или физическое лицо"></label>
      <label>Сумма, ₽<input name="amount" inputmode="decimal" placeholder="Например, 12500,00" required></label>
      <label>Способ оплаты<select name="method">
        <option value="bank">Банк</option><option value="cash">Наличные</option>
        <option value="card">Карта</option><option value="other">Другое</option>
      </select></label>
      <label>Назначение / комментарий<textarea name="comment" rows="3" maxlength="1000" placeholder="Что оплачено и для каких работ"></textarea></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="project-expense-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Сохранить расход</button></div>
    </form>`);
  const form = m.querySelector("#project-expense-form");
  form.elements.expense_date.value = new Date().toISOString().slice(0, 10);
  m.querySelector("#project-expense-cancel").onclick = closeModal;
  form.onsubmit = async event => {
    event.preventDefault();
    const button = form.querySelector('button[type="submit"]');
    busy(button, true);
    try {
      await api(`/api/projects/${pid}/expenses`, { method: "POST", body: {
        expense_date: form.elements.expense_date.value,
        category: form.elements.category.value,
        payee: form.elements.payee.value,
        amount: form.elements.amount.value,
        method: form.elements.method.value,
        comment: form.elements.comment.value,
        request_id: requestId,
      }});
      closeModal(); toast("Прямой расход сохранён");
      await renderProject(pid);
    } catch (err) {
      busy(button, false);
      setBanner(m, err.message + " Введённые поля сохранены.");
    }
  };
}


function openProjectExpenseVoidModal(pid, expenseId) {
  const m = openModal(`
    <h2>Аннулировать расход</h2>
    <p class="muted small">Запись останется в истории, но перестанет учитываться в сумме прямых расходов.</p>
    <div id="project-expense-void-error"></div>
    <form id="project-expense-void-form">
      <label>Причина аннулирования<textarea name="reason" rows="3" maxlength="500" required></textarea></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="project-expense-void-cancel">Отмена</button>
        <button type="submit" class="btn btn-bad">Аннулировать</button></div>
    </form>`);
  const form = m.querySelector("#project-expense-void-form");
  m.querySelector("#project-expense-void-cancel").onclick = closeModal;
  form.onsubmit = async event => {
    event.preventDefault();
    const button = form.querySelector('button[type="submit"]');
    busy(button, true);
    try {
      await api(`/api/project-expenses/${expenseId}/void`, {
        method: "POST", body: { reason: form.elements.reason.value },
      });
      closeModal(); toast("Расход аннулирован");
      await renderProject(pid);
    } catch (err) {
      busy(button, false);
      setBanner(m, err.message + " Введённые поля сохранены.");
    }
  };
}


function renderDocsTab(body, data) {
  const billable = data.reports.filter(r =>
    r.status === "accepted" && r.accepted_milli > r.invoiced_milli);
  const acts = data.documents.filter(d => d.kind === "act");
  const invoices = data.documents.filter(d => d.kind === "invoice");
  const activeInvoices = invoices.filter(d => d.status !== "voided");
  const invoiceTotal = activeInvoices.reduce((sum, d) => sum + Number(d.total_kop || 0), 0);
  const paidTotal = activeInvoices.reduce((sum, d) => sum + Number(d.paid_kop || 0), 0);
  const debtTotal = activeInvoices.reduce((sum, d) => sum + Number(d.debt_kop || 0), 0);
  const payBadge = d => {
    if (d.status === "voided") return badge("Аннулирован", "b-bad");
    if (d.kind !== "invoice") return badge("Выставлен", "b-ok");
    if (d.payment_status === "paid") return badge("Оплачен", "b-ok");
    if (d.payment_status === "partial") return badge(`Частично: долг ${money(d.debt_kop || 0)}`, "b-part");
    return badge("Не оплачен", "b-wait");
  };
  const docRow = d => {
    const isInvoice = d.kind === "invoice";
    const paidPct = isInvoice && Number(d.total_kop || 0) > 0
      ? Math.max(0, Math.min(100, Number(d.paid_kop || 0) * 100 / Number(d.total_kop))) : 0;
    return `
    <article class="card doc-row document-card">
      <div class="document-main">
        <div class="document-title-line">
          <b class="document-number">${esc(d.number)}</b>
          ${badge(isInvoice ? "Счёт" : "Акт", isInvoice ? "b-part" : "b-ok")}
          ${payBadge(d)}
        </div>
        <div class="document-meta">${fmtDate(d.created_at)} · ${isInvoice ? "К оплате по счёту" : "Стоимость акта"}: <b>${money(d.total_kop)}</b></div>
        ${isInvoice && d.status !== "voided" ? `
          <div class="document-payment">
            <div class="document-payment-labels"><span>Оплачено: <b>${money(d.paid_kop || 0)}</b></span><span>Остаток: <b>${money(d.debt_kop || 0)}</b></span></div>
            <div class="document-payment-track" role="progressbar" aria-label="Оплата счёта ${esc(d.number)}" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(paidPct)}">
              <span style="width:${paidPct.toFixed(2)}%"></span>
            </div>
          </div>` : ""}
        ${d.status === "voided" ? `<div class="document-void-reason">Причина аннулирования: ${esc(d.void_reason || "не указана")}</div>` : ""}
        ${isInvoice && d.status !== "voided" ? `
          <div class="document-history-wrap">
            <button class="btn btn-ghost btn-sm" type="button" data-payment-history="${d.id}" aria-expanded="false" aria-controls="payment-history-${d.id}">История оплат и зачётов</button>
            <div class="document-payment-history" id="payment-history-${d.id}" hidden></div>
          </div>` : ""}
      </div>
      <div class="actions doc-actions" aria-label="Действия с документом">
        <a class="btn btn-ghost btn-sm" href="/documents/${d.id}/print" target="_blank" rel="noopener">Печать</a>
        <a class="btn btn-ghost btn-sm" href="/api/documents/${d.id}/export.xlsx">XLSX</a>
        ${!isInvoice ? `<a class="btn btn-ghost btn-sm" href="/api/documents/${d.id}/ks2.xlsx">КС-2 XLSX · проект</a><a class="btn btn-ghost btn-sm" href="/api/documents/${d.id}/ks3.xlsx">КС-3 XLSX · проект</a>` : ""}
        <a class="btn btn-ghost btn-sm" href="/api/documents/${d.id}/export.docx">DOCX</a>
        ${isInvoice && d.status !== "voided" && Number(d.debt_kop || 0) > 0 ? `<button class="btn btn-primary btn-sm" data-pay="${d.id}">Внести оплату</button>` : ""}
        ${d.status !== "voided" ? `<button class="btn btn-bad btn-sm" data-void="${d.id}">Аннулировать</button>` : ""}
      </div>
    </article>`;
  };
  body.innerHTML = `
    <section class="docs-overview" aria-label="Сводка по документам">
      <div class="docs-overview-item"><span>Счетов выставлено</span><b>${money(invoiceTotal)}</b><small>${activeInvoices.length} действующих</small></div>
      <div class="docs-overview-item"><span>Получено оплат</span><b>${money(paidTotal)}</b><small>По действующим счетам</small></div>
      <div class="docs-overview-item ${debtTotal > 0 ? "docs-overview-debt" : ""}"><span>Осталось получить</span><b>${money(debtTotal)}</b><small>Без свободных авансов</small></div>
      <div class="docs-overview-item"><span>Готово к выставлению</span><b>${billable.length}</b><small>Принятых позиций работ</small></div>
    </section>
    <div class="toolbar-row docs-toolbar">
      <button class="btn btn-primary" id="doc-btn" ${billable.length ? "" : "disabled"}>
        Выставить акт и счёт</button>
      <a class="btn btn-ghost" href="/api/projects/${data.project.id}/documents/export.csv">Реестр документов (CSV)</a>
      <button class="btn btn-ghost" type="button" id="payment-ledger-toggle" aria-expanded="false">Журнал расчётов</button>
      <span class="muted small">${billable.length
        ? `Принятых работ, готовых к выставлению: ${billable.length}`
        : "Выставлять можно только принятые и ещё не выставленные работы"}</span>
    </div>
    <section class="project-payment-ledger card" id="project-payment-ledger" hidden aria-label="Журнал расчётов объекта"></section>
    ${data.documents.length ? `
      <h3>Акты (${acts.length})</h3>${acts.map(docRow).join("")}
      <h3>Счета (${invoices.length})</h3>${invoices.map(docRow).join("")}`
    : `<div class="card empty"><h3>Документов пока нет</h3>
       <p>Следующий шаг: примите отчёт прораба (полностью или частично), затем выставьте акт и счёт
       из принятых работ. Ставка предлагается из сметы, её можно ввести вручную.</p></div>`}`;
  document.getElementById("doc-btn").onclick = () => openDocumentsModal(data, billable);
  body.querySelectorAll("[data-pay]").forEach(b => b.onclick = () => openPaymentModal(data, b.dataset.pay));
  body.querySelectorAll("[data-void]").forEach(b => b.onclick = () => openVoidModal(data, b.dataset.void));
  const ledgerButton = body.querySelector("#payment-ledger-toggle");
  const ledgerPanel = body.querySelector("#project-payment-ledger");
  let ledgerLoaded = false;
  ledgerButton.onclick = async () => {
    const expanded = ledgerButton.getAttribute("aria-expanded") === "true";
    ledgerButton.setAttribute("aria-expanded", expanded ? "false" : "true");
    ledgerPanel.hidden = expanded;
    if (expanded || ledgerLoaded) return;
    ledgerButton.disabled = true;
    ledgerPanel.innerHTML = '<p class="muted small">Загружаем журнал расчётов…</p>';
    try {
      const ledger = await api(`/api/projects/${data.project.id}/payment-ledger`);
      ledgerPanel.innerHTML = paymentLedgerMarkup(ledger, data.project.id);
      bindPaymentLedgerFilters(ledgerPanel, ledger.rows || [], data.project.id);
      ledgerLoaded = true;
    } catch (error) {
      ledgerPanel.innerHTML = `<p class="form-error" role="alert">Не удалось загрузить журнал: ${esc(error.message)}. Повторите открытие раздела.</p>`;
      ledgerButton.setAttribute("aria-expanded", "false");
      ledgerPanel.hidden = true;
    } finally {
      ledgerButton.disabled = false;
    }
  };
  body.querySelectorAll("[data-payment-history]").forEach(button => {
    let historyLoaded = false;
    button.onclick = async () => {
      const panel = body.querySelector(`#payment-history-${button.dataset.paymentHistory}`);
      const expanded = button.getAttribute("aria-expanded") === "true";
      if (expanded) {
        button.setAttribute("aria-expanded", "false");
        panel.hidden = true;
        return;
      }
      button.setAttribute("aria-expanded", "true");
      panel.hidden = false;
      if (historyLoaded) return;
      button.disabled = true;
      panel.innerHTML = '<p class="muted small">Загружаем историю…</p>';
      try {
        const history = await api(`/api/documents/${button.dataset.paymentHistory}/payments`);
        panel.innerHTML = paymentHistoryMarkup(history);
        historyLoaded = true;
      } catch (error) {
        panel.innerHTML = `<p class="form-error" role="alert">Не удалось загрузить историю: ${esc(error.message)}. Закройте и откройте раздел повторно.</p>`;
        button.setAttribute("aria-expanded", "false");
        panel.hidden = true;
      } finally {
        button.disabled = false;
      }
    };
  });
}

function constructionJournalParticipantSnapshotMarkup(snapshot) {
  if (!snapshot) return "";
  const doc = snapshot.authority_document || {};
  const file = snapshot.authority_file;
  const evidence = file
    ? ` · файл <a href="/api/files/${Number(file.id)}" target="_blank" rel="noopener">${esc(file.name || "документ")}</a>, SHA-256 <code>${esc(file.sha256 || "")}</code> (не проверен)`
    : " · файл-основание не прикреплён";
  return `<br><span class="muted small">Карточка заявленного представителя: ${esc(snapshot.name || "")} · ${esc(snapshot.organization_name || "")} · ${esc(snapshot.position || "")} · UUID CRM <code>${esc(snapshot.c13_4_participant_uuid || "")}</code>. Документ: ${esc(doc.name || "")} № ${esc(doc.number || "")} от ${fmtDate(doc.date)}${evidence}. Статус полномочий: ${esc(snapshot.authority_status || "declared_not_verified")} — CRM не проверяет.</span>`;
}

function constructionJournalSignerIdentityMarkup(signers) {
  if (!Array.isArray(signers) || !signers.length) return "";
  return signers.map(signer => {
    const name = [signer.name, signer.position].filter(Boolean).map(esc).join(" · ");
    const organization = signer.organization ? ` · ${esc(signer.organization)}` : "";
    const guid = signer.external_person_id ? `<code>${esc(signer.external_person_id)}</code>` : "не указан";
    const source = signer.external_person_id_source ? ` · источник заявлен: ${esc(signer.external_person_id_source)}` : "";
    const status = signer.external_person_id_status === "declared_not_verified"
      ? "заявлен, CRM не проверяла"
      : signer.external_person_id_status === "not_provided" ? "не предоставлен" : "неизвестен";
    return `<div>${name || "Подписант"}${organization} · GUID ${guid}${source} · статус: ${status}</div>`;
  }).join("");
}

function constructionJournalParticipantsPreviewMarkup(participants) {
  if (!Array.isArray(participants) || !participants.length) {
    return '<p class="muted small">В выбранной карточке участники не указаны.</p>';
  }
  const categoryLabels = {
    developer: "Застройщик / технический заказчик",
    builder: "Подрядчик",
    builder_control: "Строительный контроль подрядчика",
    designer: "Проектировщик",
    subcontractor: "Фактический исполнитель"
  };
  return `<ul class="section5-participant-preview-list">${participants.map((person, index) => {
    const category = categoryLabels[person.category] || person.role || person.category || "Не указана";
    const guid = person.external_person_id
      ? `<code>${esc(person.external_person_id)}</code>` : "Не предоставлен";
    const source = person.external_person_id_source || "Не указан";
    const status = person.external_person_id_status === "declared_not_verified"
      ? "Заявлен; CRM не проверяет"
      : person.external_person_id_status === "not_provided" ? "Не предоставлен" : "Неизвестен; не проверен";
    return `<li class="section5-participant-preview-item">
      <h4>${esc(person.name || `Участник ${index + 1}`)}</h4>
      <dl>
        <div><dt>Роль / категория</dt><dd>${esc(category)}</dd></div>
        <div><dt>Должность</dt><dd>${esc(person.position || "Не указана")}</dd></div>
        <div><dt>Организация</dt><dd>${esc(person.organization || "Не указана")}</dd></div>
        <div><dt>Внешний GUID</dt><dd>${guid}</dd></div>
        <div><dt>Заявленный источник</dt><dd>${esc(source)}</dd></div>
        <div><dt>Состояние данных</dt><dd>${esc(status)}</dd></div>
      </dl>
    </li>`;
  }).join("")}</ul>`;
}

function renderConstructionJournalWorkspace(body, data) {
  const canCreate = state.me?.role === "owner" && !data.project.archived_at;
  const root = body.querySelector("#construction-journal-workspace");
  const list = root?.querySelector("#construction-journal-list");
  const identifiersPanel = root?.querySelector("#construction-object-identifiers");
  if (!root || !list) return;
  const loadIdentifiers = async () => {
    if (!identifiersPanel) return;
    try {
      const response = await api(`/api/projects/${data.project.id}/construction-object-identifiers`);
      const ids = response.identifiers;
      const line = (label, value, source) => `<div class="document-meta"><b>${label}:</b> ${value ? `<code>${esc(value)}</code>` : "не задан"}${source ? `<br><span class="muted small">Источник: ${esc(source)}</span>` : ""}</div>`;
      identifiersPanel.innerHTML = `
        <div class="toolbar-row"><div><b>Идентификаторы объекта для будущих форматов C13.4</b>
          <div class="muted small">Это отдельные поля XSD; значение из одного поля не копируется в другое и не генерируется из ID CRM.</div></div>
          ${state.me?.role === "owner" && !data.project.archived_at ? '<button class="btn btn-ghost btn-sm" id="edit-construction-object-identifiers">Задать / изменить</button>' : ""}</div>
        ${line("permanentObjectId", ids.permanent_object_id, ids.permanent_object_id_source)}
        ${line("permanentObjectUUID", ids.permanent_object_uuid, ids.permanent_object_uuid_source)}
        <p class="muted small">CRM проверяет только формат GUID и уникальность в компании. Источник и принадлежность GUID объекту не проверены; данные введены пользователем. Статус: ${esc(ids.verification)}. Версия: ${esc(ids.version)}.</p>
        ${ids.history?.length ? `<details><summary>История реквизитов (${ids.history.length})</summary>${ids.history.map(v => `<div class="document-meta"><b>Версия ${esc(v.version)}</b> · ${fmtDate(v.created_at)} · ${esc(v.actor_name)}<br>${esc(v.change_summary)}<br><span class="muted small">permanentObjectId: ${esc(v.permanent_object_id || "не задан")} · permanentObjectUUID: ${esc(v.permanent_object_uuid || "не задан")}</span></div>`).join("")}</details>` : ""}`;
      const edit = identifiersPanel.querySelector("#edit-construction-object-identifiers");
      if (edit) edit.onclick = () => openConstructionObjectIdentifiersModal(data, ids, loadIdentifiers);
    } catch (error) {
      identifiersPanel.innerHTML = `<p class="form-error" role="alert">Не удалось загрузить идентификаторы объекта: ${esc(error.message)}</p>`;
    }
  };
  const load = async () => {
    try {
      const result = await api(`/api/projects/${data.project.id}/construction-journals`);
      const journals = result.journals || [];
      list.innerHTML = journals.length ? journals.map(j => `
        <article class="card document-card">
          <div class="document-main">
            <div class="document-title-line"><b>Журнал № ${esc(j.journal_number)}</b>${badge(j.status === "active" ? "Ведётся" : "Закрыт", j.status === "active" ? "b-wait" : "b-part")}</div>
            <div class="muted small">Стабильный UUID записи журнала CRM: <code>${esc(j.c13_4_document_uuid || "не задан")}</code></div>
            <div class="document-meta">${esc(({construction:"Строительство",reconstruction:"Реконструкция",capital_repair:"Капитальный ремонт"})[j.construction_type] || j.construction_type)} · начало ${fmtDate(j.start_date)}${j.end_date ? " · окончание " + fmtDate(j.end_date) : ""}</div>
            <div class="muted small">Титульные сведения: редакция ${esc(j.title_version || 1)}${j.actual_end_date ? " · фактическое окончание " + fmtDate(j.actual_end_date) : ""}${j.closed_at ? " · закрыт " + fmtDate(j.closed_at) + (j.closed_by_name ? " (" + esc(j.closed_by_name) + ")" : "") : ""}</div>
            <div class="muted small">${j.entries.length} записей · разделы: ${Object.entries(j.sections).map(([k,v]) => k + " — " + v).join(" · ") || "пока пусто"}</div>
            <div class="muted small">Режим: ${esc(j.mode_label)}. Это не XML-журнал по приказу № 1026/пр; CRM не проверяет электронные подписи или полномочия представителей.</div>
            <div class="muted small">${(j.participants || []).length ? "Заявленные представители (" + j.participants.length + "): " + j.participants.map(p => esc(p.last_name) + " " + esc(p.first_name)).join(", ") + ". Статус: заявлено, CRM не проверяет полномочия." : "Структурированные представители не внесены. Свободный текст титула не подтверждает полномочия."}</div>
            ${(j.participants || []).length ? "<details><summary>Карточки представителей</summary>" + j.participants.map(p => {
              const evidence = p.authority_file;
              return "<div class=\"document-meta\"><b>" + esc(p.party_role_label) + "</b> · " + esc(p.organization_name) + "<br>" + esc([p.last_name, p.first_name, p.middle_name].filter(Boolean).join(" ")) + " · " + esc(p.position) + "<br>Документ: " + esc(p.authority_document?.name || "") + " № " + esc(p.authority_document?.number || "") + " от " + fmtDate(p.authority_document?.date) + (evidence ? "<br>Файл основания (не проверен): <a href=\"/api/files/" + Number(evidence.id) + "\" target=\"_blank\" rel=\"noopener\">" + esc(evidence.name) + "</a> · SHA-256 <code>" + esc(evidence.sha256) + "</code>" : "") + "<br><span class=\"muted small\">GUID записи CRM: <code>" + esc(p.c13_4_participant_uuid) + "</code>" + (p.inn ? " · ИНН " + esc(p.inn) : "") + (p.ogrn ? " · ОГРН " + esc(p.ogrn) : "") + (p.nrs_number ? " · НРС " + esc(p.nrs_number) + " (не проверен)" : "") + " · " + esc(p.authority_status) + "</span></div>";
            }).join("") + "</details>" : ""}
            <details><summary>Записи журнала</summary>
              ${j.entries.map(e => `<div class="document-meta"><b>Раздел ${e.section_no}</b> · ${fmtDate(e.entry_date)} · ${esc(e.created_by_name)}${e.correction_of_id ? " · исправление записи #" + e.correction_of_id + (e.correction_of_uuid ? " (GUID " + esc(e.correction_of_uuid) + ")" : "") : ""}<br><span class="muted small">Стабильный GUID записи CRM: <code>${esc(e.c13_4_record_uuid || "не задан")}</code></span><br>${Object.entries(e.payload || {}).filter(([k,v]) => k !== "contractor_participant_snapshot" && v !== "" && v !== false && v != null).map(([k,v]) => `<b>${esc(({organization:"Организация, ведущая журнал",person_name:"ФИО",position:"Должность",work_type:"Вид работ",start_date:"Начало",end_date:"Окончание",journal_name:"Специальный журнал",issued_date:"Выдан",representative:"Представитель, ведущий журнал",representative_position:"Должность представителя",handover_date:"Передан",receiver_organization:"Организация получателя",receiver:"Получатель",receiver_position:"Должность получателя",handover_basis:"Основание передачи",link_or_file:"Ссылка или файл спецжурнала",conditions:"Условия",work_name:"Работы",work_location:"Место",method:"Метод",materials:"Материалы",tests:"Испытания",contractor_representative:"Представитель подрядчика",contractor_position:"Должность представителя подрядчика",document_name:"Документ",document_number:"Номер",document_date:"Подписан",signers:"Подписанты",confirmed_signed:"Пользователь CRM подтвердил факт подписания (не проверено CRM)",confirmation_method:"Способ подтверждения в CRM",confirmation_actor_id:"ID пользователя CRM, сделавшего отметку",confirmation_actor_name:"Пользователь CRM, сделавшего отметку",confirmation_recorded_at:"Время фиксации ручного подтверждения",executive_document_id:"Документ в реестре CRM №",executive_document_type:"Тип документа CRM",executive_document_version:"Редакция документа CRM",executive_document_signers_snapshot:"Подписанты из карточки CRM",executive_document_signers_identity_snapshot:"Заявленные GUID и источники подписантов (не проверены CRM)",executive_document_attachments_count:"Приложений в карточке CRM",signed_original_file_id:"Подписанный оригинал, файл №",signed_original_name:"Подписанный оригинал",signed_original_sha256:"SHA-256 оригинала",signed_original_size_bytes:"Размер оригинала, байт",signed_original_uploaded_at:"Оригинал загружен"})[k] || k)}:</b> ${k === "executive_document_signers_identity_snapshot" ? constructionJournalSignerIdentityMarkup(v) : k === "confirmation_method" && v === "manual_crm_checkbox" ? "Ручная отметка пользователя CRM (без OTP)" : esc(v)}`).join(" · ")}${constructionJournalParticipantSnapshotMarkup(e.payload?.contractor_participant_snapshot)}${e.correction_reason ? "<br>Причина: " + esc(e.correction_reason) : ""}</div>`).join("") || '<p class="muted small">Записей пока нет</p>'}
            </details>
          </div>
          <div class="actions doc-actions">
            <a class="btn btn-ghost btn-sm" href="/api/construction-journals/${j.id}/print" target="_blank" rel="noopener">Печатная форма</a>
            ${j.status === "active" ? `
              <button class="btn btn-ghost btn-sm" data-journal-entry="1" data-journal-id="${j.id}">Персонал · раздел 1</button>
              <button class="btn btn-ghost btn-sm" data-journal-entry="3" data-journal-id="${j.id}">Работы · раздел 3</button>
              ${state.me?.role === "owner" ? '<button class="btn btn-ghost btn-sm" data-journal-participant="' + j.id + '">Представитель</button><button class="btn btn-ghost btn-sm" data-journal-entry="2" data-journal-id="' + j.id + '">Спецжурналы · раздел 2</button><button class="btn btn-ghost btn-sm" data-journal-entry="5" data-journal-id="' + j.id + '">Исполнительные документы · раздел 5</button><button class="btn btn-ghost btn-sm" data-journal-title="' + j.id + '">Титульные сведения</button><button class="btn btn-ghost btn-sm" data-journal-close="' + j.id + '">Закрыть журнал</button>' : ""}
            ` : ""}
          </div>
        </article>`).join("") : '<div class="card empty"><h3>Общий журнал пока не создан</h3><p>Создайте рабочую карточку журнала и вносите подтверждённые записи по мере выполнения работ.</p></div>';
      list.querySelectorAll("[data-journal-entry]").forEach(button => {
        button.onclick = () => {
          const journal = journals.find(item => String(item.id) === String(button.dataset.journalId));
          openConstructionJournalEntryModal(data, button.dataset.journalId,
            Number(button.dataset.journalEntry), load, journal?.participants || []);
        };
      });
      list.querySelectorAll("[data-journal-participant]").forEach(button => {
        button.onclick = () => openConstructionJournalParticipantModal(data, button.dataset.journalParticipant, load);
      });
      list.querySelectorAll("[data-journal-title]").forEach(button => {
        button.onclick = () => {
          const journal = journals.find(x => String(x.id) === String(button.dataset.journalTitle));
          if (journal) openConstructionJournalTitleModal(data, journal, load);
        };
      });
      list.querySelectorAll("[data-journal-close]").forEach(button => {
        button.onclick = () => {
          const journal = journals.find(x => String(x.id) === String(button.dataset.journalClose));
          if (journal) openConstructionJournalCloseModal(data, journal, load);
        };
      });
    } catch (error) {
      list.innerHTML = `<p class="form-error" role="alert">Не удалось загрузить журналы: ${esc(error.message)}</p>`;
    }
  };
  const create = root.querySelector("#create-construction-journal");
  if (create) create.onclick = () => openConstructionJournalModal(data, load);
  loadIdentifiers();
  load();
}

function openConstructionObjectIdentifiersModal(data, identifiers, onSuccess) {
  const m = openModal(`
    <h2>GUID объекта капитального строительства</h2>
    <p class="muted small">Введите значения из документа или реестра, где они присвоены объекту. permanentObjectId и permanentObjectUUID — разные поля C13.4. CRM проверит формат GUID и повторное использование в этой компании, но не подтвердит источник или принадлежность объекта.</p>
    <form id="construction-object-identifiers-form" class="form-grid">
      <label class="full">permanentObjectId<input name="permanent_object_id" maxlength="36" value="${esc(identifiers.permanent_object_id || "")}" placeholder="xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx"></label>
      <label class="full">Источник / реквизиты permanentObjectId<input name="permanent_object_id_source" maxlength="500" value="${esc(identifiers.permanent_object_id_source || "")}" placeholder="Документ, реестровая запись или ссылка"></label>
      <label class="full">permanentObjectUUID<input name="permanent_object_uuid" maxlength="36" value="${esc(identifiers.permanent_object_uuid || "")}" placeholder="xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx"></label>
      <label class="full">Источник / реквизиты permanentObjectUUID<input name="permanent_object_uuid_source" maxlength="500" value="${esc(identifiers.permanent_object_uuid_source || "")}" placeholder="Документ, реестровая запись или ссылка"></label>
      <label class="full">Основание изменения<input name="change_summary" required maxlength="500" placeholder="Например: сверено с реквизитами объекта в документе…"></label>
      <div class="form-actions full"><button class="btn btn-ghost" type="button" id="construction-object-identifiers-cancel">Отмена</button><button class="btn btn-primary" type="submit">Сохранить реквизиты</button></div>
    </form>`);
  m.querySelector("#construction-object-identifiers-cancel").onclick = closeModal;
  const form = m.querySelector("#construction-object-identifiers-form");
  form.onsubmit = async event => {
    event.preventDefault();
    const f = form.elements;
    const button = form.querySelector('[type="submit"]');
    busy(button, true);
    try {
      await api(`/api/projects/${data.project.id}/construction-object-identifiers`, {method:"PUT", body:{
        permanent_object_id:f.permanent_object_id.value, permanent_object_uuid:f.permanent_object_uuid.value,
        permanent_object_id_source:f.permanent_object_id_source.value,
        permanent_object_uuid_source:f.permanent_object_uuid_source.value,
        expected_version:Number(identifiers.version || 0), change_summary:f.change_summary.value,
        request_id:"object-guid-"+(crypto.randomUUID ? crypto.randomUUID() : String(Date.now()))
      }});
      closeModal(); toast("Реквизиты GUID сохранены с историей изменений"); await onSuccess();
    } catch(error) { busy(button,false); toast(error.message,"error"); }
  };
}

async function openConstructionJournalParticipantModal(data, journalId, onSuccess) {
  let files = [];
  try {
    const result = await api(`/api/projects/${data.project.id}/files`);
    files = (result.files || []).filter(file => file.kind === "doc");
  } catch (error) {
    toast("Не удалось загрузить список документов объекта: " + error.message, "error");
    return;
  }
  const m = openModal(`
    <h2>Заявленный представитель</h2>
    <p class="muted small">Карточка фиксирует сведения, которые внёс пользователь. CRM проверяет формат ИНН и ОГРН, но не полномочия, не НРС и не подпись. Файл и SHA-256 — только предоставленное подтверждение, без проверки подлинности. Запись не открывает разделы 4 и 6 и не является участником XML-пакета.</p>
    <form id="construction-journal-participant-form" class="form-grid">
      <label class="full">Сторона<select name="party_role" required>
        <option value="developer">Застройщик</option>
        <option value="technical_customer">Технический заказчик</option>
        <option value="operating_entity">Лицо, ответственное за эксплуатацию</option>
        <option value="regional_operator">Региональный оператор</option>
        <option value="design_organization">Лицо, готовящее проектную документацию</option>
        <option value="construction_organization" selected>Лицо, осуществляющее строительство</option>
      </select></label>
      <label class="full">Организация<input name="organization_name" required maxlength="250"></label>
      <label>ИНН, если известен<input name="inn" inputmode="numeric" maxlength="12"></label>
      <label>ОГРН или ОГРНИП, если известен<input name="ogrn" inputmode="numeric" maxlength="15"></label>
      <label>Фамилия<input name="last_name" required maxlength="80"></label>
      <label>Имя<input name="first_name" required maxlength="80"></label>
      <label>Отчество<input name="middle_name" maxlength="80"></label>
      <label>Должность<input name="position" required maxlength="200"></label>
      <label class="full">Наименование документа о полномочиях<input name="authority_doc_name" required maxlength="250" placeholder="Приказ, доверенность или устав"></label>
      <label>Номер документа<input name="authority_doc_number" required maxlength="120"></label>
      <label>Дата документа<input name="authority_doc_date" type="date" required></label>
      <label class="full">Номер НРС, если указан в документе<input name="nrs_number" maxlength="40" placeholder="Не проверяется"></label>
      <label class="full">Файл документа о полномочиях, если имеется<select name="authority_file_id"><option value="">Не прикреплён</option>${files.map(file => `<option value="${file.id}">${esc(file.name)} · ${(file.size_bytes / 1024).toFixed(0)} КБ · ${fmtDate(file.created_at)}</option>`).join("")}</select><span class="muted small">Выберите документ, уже загруженный во вкладке «Файлы» этого объекта. CRM сохранит SHA-256, но не проверит подлинность.</span></label>
      <div class="form-actions full"><button class="btn btn-ghost" type="button" id="journal-participant-cancel">Отмена</button><button class="btn btn-primary" type="submit">Сохранить заявленные сведения</button></div>
    </form>`);
  m.querySelector("#journal-participant-cancel").onclick = closeModal;
  const form = m.querySelector("#construction-journal-participant-form");
  form.onsubmit = async event => {
    event.preventDefault();
    const f = form.elements;
    const button = form.querySelector('[type="submit"]');
    busy(button, true);
    try {
      await api(`/api/construction-journals/${Number(journalId)}/participants`, {method:"POST", body:{
        party_role:f.party_role.value, organization_name:f.organization_name.value,
        inn:f.inn.value, ogrn:f.ogrn.value, last_name:f.last_name.value, first_name:f.first_name.value,
        middle_name:f.middle_name.value, position:f.position.value,
        authority_doc_name:f.authority_doc_name.value, authority_doc_number:f.authority_doc_number.value,
        authority_doc_date:f.authority_doc_date.value, nrs_number:f.nrs_number.value,
        authority_file_id:f.authority_file_id.value || null,
        request_id:"jparty-"+(crypto.randomUUID ? crypto.randomUUID() : String(Date.now()))
      }});
      closeModal(); toast("Сведения о представителе сохранены без проверки полномочий"); await onSuccess();
    } catch(error) { busy(button,false); toast(error.message,"error"); }
  };
}

function openConstructionJournalModal(data, onSuccess) {
  const m = openModal(`
    <h2>Новый общий журнал работ</h2>
    <p class="muted small">Рабочий реестр и бумажная заготовка. Не является XML-журналом по приказу № 1026/пр.</p>
    <form id="construction-journal-form" class="form-grid">
      <label>Номер журнала<input name="journal_number" required maxlength="100"></label>
      <label>Вид работ<select name="construction_type"><option value="construction">Строительство</option><option value="reconstruction">Реконструкция</option><option value="capital_repair">Капитальный ремонт</option></select></label>
      <label>Дата начала работ<input name="start_date" type="date" required></label>
      <label>Номер разрешения на строительство<input name="permit_number" maxlength="120"></label>
      <label>Дата разрешения<input name="permit_date" type="date"></label>
      <label class="full">Застройщик / технический заказчик — организация<input name="developer_org" maxlength="250"></label>
      <label>Представитель<input name="developer_person" maxlength="200"></label>
      <label>Должность<input name="developer_position" maxlength="200"></label>
      <label class="full">Основание полномочий<input name="developer_authority" maxlength="500"></label>
      <label class="full">Лицо, осуществляющее строительство — организация<input name="builder_org" maxlength="250"></label>
      <label>Представитель<input name="builder_person" maxlength="200"></label>
      <label>Должность<input name="builder_position" maxlength="200"></label>
      <label class="full">Основание полномочий<input name="builder_authority" maxlength="500"></label>
      <div class="form-actions full"><button class="btn btn-ghost" type="button" id="journal-cancel">Отмена</button><button class="btn btn-primary" type="submit">Создать рабочий журнал</button></div>
    </form>`);
  m.querySelector("#journal-cancel").onclick = closeModal;
  const form = m.querySelector("#construction-journal-form");
  form.onsubmit = async event => {
    event.preventDefault(); const f = form.elements; const button = form.querySelector('[type="submit"]'); busy(button, true);
    const parties = {
      developer: {organization:f.developer_org.value,representative:f.developer_person.value,position:f.developer_position.value,authority:f.developer_authority.value},
      construction_organization: {organization:f.builder_org.value,representative:f.builder_person.value,position:f.builder_position.value,authority:f.builder_authority.value}
    };
    try {
      await api(`/api/projects/${data.project.id}/construction-journals`, {method:"POST",body:{
        journal_number:f.journal_number.value,construction_type:f.construction_type.value,
        start_date:f.start_date.value,permit_number:f.permit_number.value,permit_date:f.permit_date.value,
        parties,request_id:"journal-"+(crypto.randomUUID ? crypto.randomUUID() : String(Date.now()))
      }});
      closeModal(); toast("Рабочий журнал создан"); await onSuccess();
    } catch(error) { busy(button,false); toast(error.message,"error"); }
  };
}

function openConstructionJournalEntryModal(data, journalId, sectionNo, onSuccess, participants = []) {
  const contractorParticipants = (participants || []).filter(p => p.party_role === "construction_organization");
  const schemas = {
    1: {title:"Раздел 1 · Инженерно-технический персонал", fields:[["organization","Организация",true],["person_name","ФИО специалиста",true],["position","Должность",true],["work_type","Вид выполняемых работ",true],["start_date","Дата начала работы на объекте","date"],["end_date","Дата окончания работы на объекте","date"]]},
    2: {title:"Раздел 2 · Специальные журналы", fields:[["journal_name","Наименование специального журнала",true],["issued_date","Дата выдачи","date",true],["organization","Организация, ведущая журнал",true],["representative","Представитель, ведущий журнал",true],["representative_position","Должность представителя, ведущего журнал",false],["handover_date","Дата передачи заказчику","date",true],["receiver_organization","Организация получателя",true],["receiver","Получатель",true],["receiver_position","Должность получателя",false],["handover_basis","Основание передачи / реквизиты выдачи",false],["link_or_file","Ссылка на электронный журнал или файл",false]]},
    3: {title:"Раздел 3 · Сведения о выполнении работ", fields:[["conditions","Условия производства работ",true],["work_name","Наименование и описание работ",true],["work_location","Место работ: оси, отметки, этаж/участок",true],["method","Методы выполнения",true],["materials","Материалы, изделия и конструкции",false],["tests","Испытания и опробования",false],["contractor_representative","ФИО представителя подрядчика",true],["contractor_position","Должность представителя подрядчика",true]]},
    5: {title:"Раздел 5 · Исполнительная документация", fields:[["document_name","Наименование документа",true],["document_number","Номер документа",true],["document_date","Дата подписания","date",true],["work_type","Вид работ",true],["work_location","Место расположения конструкции/участка",true],["signers","Должности и ФИО подписантов",true],["confirmed_signed","Ручное подтверждение пользователя CRM: фактически подписан всеми необходимыми лицами","checkbox",true]]}
  };
  const schema = schemas[sectionNo]; if (!schema) return;
  const m = openModal(`
    <h2>${schema.title}</h2>
    <p class="muted small">Дата записи — дата фактического события, а не дата ввода в CRM.</p>
    ${sectionNo === 5 ? '<p class="muted small">Запись можно внести только по существующему исполнительному документу из реестра этого объекта. Номер и дата подписания подставятся из его карточки и должны совпасть с подписанным документом. Внешний GUID каждого лица и его источник вводятся отдельно в карточке участника; прежняя общая строка подписантов не используется для определения личности. CRM проверяет только формат GUID и наличие заявленного источника, но не проверяет источник, личность, полномочия или подписи. Это не XML-подготовка.</p><p class="muted small">Флажок — только ручное заявление текущего пользователя CRM о факте подписания. CRM сохранит учётную запись, время и этот способ в неизменяемой записи и аудите. OTP не используется; запись не проверяет личности подписантов, их полномочия или электронную подпись и не означает юридическую равнозначность подписи.</p>' : ""}
    <form id="construction-journal-entry-form" class="form-grid">
      <label>Дата события<input name="entry_date" type="date" required></label>
      ${sectionNo === 3 ? `<label class="full">Карточка заявленного представителя подрядчика<select name="contractor_participant_id"><option value="">Не связывать с карточкой</option>${contractorParticipants.map(p => `<option value="${Number(p.id)}">${esc([p.last_name, p.first_name, p.middle_name].filter(Boolean).join(" "))} · ${esc(p.organization_name)} · ${esc(p.position)} · полномочия не проверены</option>`).join("")}</select><span class="muted small">Выбор переносит сведения и snapshot карточки в запись. Статус остаётся «заявлено, CRM не проверяет»; это не подтверждение полномочий.</span></label>` : ""}
      ${sectionNo === 5 ? `<label class="full">Исполнительный документ из реестра CRM<select name="executive_document_id" required><option value="">Загрузка документов…</option></select></label><section class="section5-participant-preview full" aria-labelledby="section5-participant-preview-title"><h3 id="section5-participant-preview-title">Участники выбранной карточки</h3><p class="muted small">Отображаются только данные выбранной карточки. CRM не подтверждает личность, источник или полномочия; факт подписания здесь не отображается.</p><div id="section5-participant-preview-content" role="status" aria-live="polite" aria-atomic="true">Выберите исполнительный документ для просмотра его участников.</div></section><label class="full">Подписанный оригинал документа (приложение из карточки документа)<select name="signed_original_file_id" required><option value="">Сначала выберите документ выше</option></select></label>` : ""}
      ${schema.fields.map(([name,label,type,required]) => `<label class="full">${label}${type === "date" ? `<input name="${name}" type="date" ${required ? "required" : ""}>` : type === "checkbox" ? `<input name="${name}" type="checkbox" ${required ? "required" : ""}>` : `<textarea name="${name}" rows="2" maxlength="4000" ${required ? "required" : ""}></textarea>`}</label>`).join("")}
      <div class="form-actions full"><button class="btn btn-ghost" type="button" id="journal-entry-cancel">Отмена</button><button class="btn btn-primary" type="submit">Добавить запись</button></div>
    </form>`);
  m.querySelector("#journal-entry-cancel").onclick = closeModal;
  const form = m.querySelector("#construction-journal-entry-form");
  if (sectionNo === 3) {
    const participantSelect = form.elements.contractor_participant_id;
    const representativeInput = form.elements.contractor_representative;
    const positionInput = form.elements.contractor_position;
    participantSelect.onchange = () => {
      const participant = contractorParticipants.find(p => String(p.id) === String(participantSelect.value));
      representativeInput.readOnly = Boolean(participant);
      positionInput.readOnly = Boolean(participant);
      if (participant) {
        representativeInput.value = [participant.last_name, participant.first_name, participant.middle_name].filter(Boolean).join(" ");
        positionInput.value = participant.position || "";
      }
    };
  }
  if (sectionNo === 5) {
    const select = form.elements.executive_document_id;
    const originalSelect = form.elements.signed_original_file_id;
    const numberInput = form.elements.document_number;
    const dateInput = form.elements.document_date;
    const signersInput = form.elements.signers;
    const participantPreview = form.querySelector("#section5-participant-preview-content");
    let selectedDocumentId = "";
    (async () => {
      try {
        const result = await api(`/api/projects/${data.project.id}/executive-documents`);
        const docs = (result.documents || []).filter(d => d.status === "draft" && d.doc_number && d.document_date);
        select.innerHTML = docs.length
          ? '<option value="">Выберите документ…</option>' + docs.map(d => `<option value="${d.id}">${esc(d.doc_type)} ${esc(d.doc_number)} от ${esc(d.document_date)} · ${esc(d.work_name)}</option>`).join("")
          : '<option value="">Нет документов с заполненными номером и датой</option>';
        select.onchange = () => {
          const doc = docs.find(d => String(d.id) === String(select.value));
          if (!doc) {
            form.elements.confirmed_signed.checked = false;
            selectedDocumentId = "";
            numberInput.value = "";
            dateInput.value = "";
            signersInput.value = "";
            form.elements.document_name.value = "";
            form.elements.work_type.value = "";
            form.elements.work_location.value = "";
            originalSelect.innerHTML = '<option value="">Сначала выберите документ выше</option>';
            participantPreview.innerHTML = "Выберите исполнительный документ для просмотра его участников.";
            return;
          }
          if (selectedDocumentId !== String(doc.id)) form.elements.confirmed_signed.checked = false;
          selectedDocumentId = String(doc.id);
          numberInput.value = doc.doc_number || "";
          dateInput.value = doc.document_date || "";
          signersInput.value = (doc.participants || []).map(p => [p.organization, p.position, p.name].filter(Boolean).join(" — ")).join("; ");
          form.elements.document_name.value = doc.doc_type === "AOOK" ? "АООК" : "АОСР";
          form.elements.work_type.value = doc.work_name || "";
          form.elements.work_location.value = doc.work_location || "";
          participantPreview.innerHTML = constructionJournalParticipantsPreviewMarkup(doc.participants || []);
          const attachments = doc.attachments || [];
          originalSelect.innerHTML = attachments.length
            ? '<option value="">Выберите подписанный оригинал…</option>' + attachments.map(a => `<option value="${a.file_id}">${esc(a.name)} · ${esc(a.category || "")}${a.doc_number ? " · " + esc(a.doc_number) : ""}</option>`).join("")
            : '<option value="">У документа нет приложений — загрузите подписанный оригинал в его карточку</option>';
        };
      } catch (error) {
        select.innerHTML = `<option value="">Не удалось загрузить: ${esc(error.message)}</option>`;
      }
    })();
  }
  form.onsubmit = async event => {
    event.preventDefault(); const f = form.elements; const payload = {};
    for (const [name,,type] of schema.fields) payload[name] = type === "checkbox" ? f[name].checked : f[name].value;
    if (sectionNo === 3) payload.contractor_participant_id = Number(f.contractor_participant_id.value || 0) || null;
    if (sectionNo === 5) {
      payload.executive_document_id = Number(f.executive_document_id.value || 0);
      payload.signed_original_file_id = Number(f.signed_original_file_id.value || 0);
    }
    const button = form.querySelector('[type="submit"]'); busy(button,true);
    try {
      await api(`/api/construction-journals/${Number(journalId)}/entries`, {method:"POST",body:{
        section_no:sectionNo,entry_date:f.entry_date.value,payload,
        request_id:"jentry-"+(crypto.randomUUID ? crypto.randomUUID() : String(Date.now()))
      }});
      closeModal(); toast("Запись добавлена в журнал"); await onSuccess();
    } catch(error) { busy(button,false); toast(error.message,"error"); }
  };
}

function openConstructionJournalTitleModal(data, journal, onSuccess) {
  const parties = journal.parties || {};
  const dev = parties.developer || {};
  const builder = parties.construction_organization || {};
  const m = openModal(`
    <h2>Титульные сведения журнала № ${esc(journal.journal_number)}</h2>
    <p class="muted small">Редакция ${esc(journal.title_version || 1)}. Изменение создаёт новую редакцию с основанием; прежняя редакция сохраняется в истории.</p>
    <form id="construction-journal-title-form" class="form-grid">
      <label>Номер журнала<input name="journal_number" required maxlength="100" value="${esc(journal.journal_number)}"></label>
      <label>Вид работ<select name="construction_type">
        <option value="construction"${journal.construction_type === "construction" ? " selected" : ""}>Строительство</option>
        <option value="reconstruction"${journal.construction_type === "reconstruction" ? " selected" : ""}>Реконструкция</option>
        <option value="capital_repair"${journal.construction_type === "capital_repair" ? " selected" : ""}>Капитальный ремонт</option></select></label>
      <label>Дата начала работ<input name="start_date" type="date" required value="${esc(journal.start_date || "")}"></label>
      <label>Дата окончания работ<input name="end_date" type="date" value="${esc(journal.end_date || "")}"></label>
      <label>Номер разрешения на строительство<input name="permit_number" maxlength="120" value="${esc(journal.permit_number || "")}"></label>
      <label>Дата разрешения<input name="permit_date" type="date" value="${esc(journal.permit_date || "")}"></label>
      <label class="full">Застройщик / технический заказчик — организация<input name="developer_org" maxlength="250" value="${esc(dev.organization || "")}"></label>
      <label>Представитель<input name="developer_person" maxlength="200" value="${esc(dev.representative || "")}"></label>
      <label>Должность<input name="developer_position" maxlength="200" value="${esc(dev.position || "")}"></label>
      <label class="full">Основание полномочий<input name="developer_authority" maxlength="500" value="${esc(dev.authority || "")}"></label>
      <label class="full">Лицо, осуществляющее строительство — организация<input name="builder_org" maxlength="250" value="${esc(builder.organization || "")}"></label>
      <label>Представитель<input name="builder_person" maxlength="200" value="${esc(builder.representative || "")}"></label>
      <label>Должность<input name="builder_position" maxlength="200" value="${esc(builder.position || "")}"></label>
      <label class="full">Основание полномочий<input name="builder_authority" maxlength="500" value="${esc(builder.authority || "")}"></label>
      <label class="full">Основание изменения титульных сведений<input name="change_summary" required maxlength="500"></label>
      <div class="form-actions full"><button class="btn btn-ghost" type="button" id="journal-title-cancel">Отмена</button><button class="btn btn-primary" type="submit">Сохранить новую редакцию</button></div>
    </form>`);
  m.querySelector("#journal-title-cancel").onclick = closeModal;
  const form = m.querySelector("#construction-journal-title-form");
  form.onsubmit = async event => {
    event.preventDefault(); const f = form.elements; const button = form.querySelector('[type="submit"]'); busy(button, true);
    const nextParties = {...parties,
      developer: {organization:f.developer_org.value,representative:f.developer_person.value,position:f.developer_position.value,authority:f.developer_authority.value},
      construction_organization: {organization:f.builder_org.value,representative:f.builder_person.value,position:f.builder_position.value,authority:f.builder_authority.value}};
    try {
      await api(`/api/construction-journals/${Number(journal.id)}/title`, {method:"PUT",body:{
        journal_number:f.journal_number.value,construction_type:f.construction_type.value,
        start_date:f.start_date.value,end_date:f.end_date.value,
        permit_number:f.permit_number.value,permit_date:f.permit_date.value,
        parties:nextParties,expected_version:Number(journal.title_version || 1),
        change_summary:f.change_summary.value,
        request_id:"jtitle-"+(crypto.randomUUID ? crypto.randomUUID() : String(Date.now()))
      }});
      closeModal(); toast("Титульные сведения обновлены"); await onSuccess();
    } catch(error) { busy(button,false); toast(error.message,"error"); }
  };
}

function openConstructionJournalCloseModal(data, journal, onSuccess) {
  const m = openModal(`
    <h2>Закрыть журнал № ${esc(journal.journal_number)}</h2>
    <p class="muted small">Закрытие необратимо: после него журнал нельзя дополнять или изменять титульные сведения. Это фиксация в рабочем реестре CRM, а не подпись заказчика и не перевод в электронный архив по приказу № 1026/пр.</p>
    <form id="construction-journal-close-form" class="form-grid">
      <label>Дата фактического окончания работ<input name="actual_end_date" type="date" required></label>
      <label class="full">Основание закрытия<input name="close_reason" required maxlength="500"></label>
      <label class="full">Подтверждаю закрытие журнала<input name="confirmed_closed" type="checkbox" required></label>
      <div class="form-actions full"><button class="btn btn-ghost" type="button" id="journal-close-cancel">Отмена</button><button class="btn btn-primary" type="submit">Закрыть журнал</button></div>
    </form>`);
  m.querySelector("#journal-close-cancel").onclick = closeModal;
  const form = m.querySelector("#construction-journal-close-form");
  form.onsubmit = async event => {
    event.preventDefault(); const f = form.elements; const button = form.querySelector('[type="submit"]'); busy(button, true);
    try {
      await api(`/api/construction-journals/${Number(journal.id)}/close`, {method:"POST",body:{
        actual_end_date:f.actual_end_date.value,close_reason:f.close_reason.value,
        confirmed_closed:f.confirmed_closed.checked,
        request_id:"jclose-"+(crypto.randomUUID ? crypto.randomUUID() : String(Date.now()))
      }});
      closeModal(); toast("Журнал закрыт"); await onSuccess();
    } catch(error) { busy(button,false); toast(error.message,"error"); }
  };
}

function renderExecutiveDocumentsTab(body, data) {
  const canCreate = state.me?.role === "owner" && !data.project.archived_at;
  body.innerHTML = `
    <section id="construction-journal-workspace" class="card" style="margin-bottom:18px">
      <div class="toolbar-row"><div><h2>Общий журнал работ</h2>
        <p class="muted small">Рабочий реестр по приказу № 1026/пр. Электронный XML-режим и подписание пока не реализованы.</p></div>
        ${canCreate ? '<button class="btn btn-secondary" id="create-construction-journal">Создать журнал</button>' : ""}</div>
      <div id="construction-object-identifiers" aria-live="polite"><p class="muted small">Загружаем идентификаторы объекта…</p></div>
      <div id="construction-journal-list" aria-live="polite"><p class="muted small">Загружаем журналы…</p></div>
    </section>
    <div class="toolbar-row">
      <div><h2>Исполнительная документация</h2>
        <p class="muted small">Реестр АОСР и АООК. Черновики помогают собрать реквизиты, но не заменяют фактическое освидетельствование и подписи комиссии.</p></div>
      ${canCreate ? '<div class="actions"><button class="btn btn-primary" id="create-aosr">Создать АОСР</button><button class="btn btn-secondary" id="create-aook">Создать АООК</button></div>' : ""}
    </div>
    <div id="executive-document-list" aria-live="polite"><p class="muted small">Загружаем реестр…</p></div>`;
  renderConstructionJournalWorkspace(body, data);
  const list = body.querySelector("#executive-document-list");
  let executiveDocuments = [];
  const load = async () => {
    try {
      const result = await api(`/api/projects/${data.project.id}/executive-documents`);
      const docs = result.documents || [];
      executiveDocuments = docs;
      list.innerHTML = docs.length ? docs.map(d => `
        <article class="card document-card">
          <div class="document-main">
            <div class="document-title-line">
              <b>${esc(d.doc_number || "Без номера")}</b>
              ${badge(d.doc_type === "AOSR" ? "АОСР" : "АООК", "b-part")}
              ${badge(d.status === "draft" ? "Черновик" : "Аннулирован", d.status === "draft" ? "b-wait" : "b-bad")}
            </div>
            <div class="document-meta">${esc(d.work_name)} · ${esc(d.work_location)}</div>
            <div class="muted small">Освидетельствование: ${d.inspection_date ? fmtDate(d.inspection_date) : "не указано"} · Участников: ${(d.participants || []).length}</div>
            <div class="muted small">РД: ${esc(d.project_document)}</div>
            <div class="executive-completeness">
              <b>Заполнение карточки: ${Number(d.completeness?.completed || 0)} из ${Number(d.completeness?.total || 0)}</b>
              <details>
                <summary>Показать проверку реквизитов</summary>
                <ul class="small">
                  ${(d.completeness?.items || []).map(item => `<li>${item.complete ? "Заполнено" : "Не заполнено"} — ${esc(item.label)}</li>`).join("")}
                </ul>
                <p class="muted small">${esc(d.completeness?.notice || "Проверка заполнения не подтверждает юридическую комплектность акта.")}</p>
              </details>
            </div>
            <div class="executive-attachments">
              <b>Приложения (${(d.attachments || []).length})</b>
              ${(d.attachments || []).map(a => `<div class="document-meta"><a href="/api/files/${Number(a.file_id)}" target="_blank" rel="noopener">${esc(a.name)}</a> · ${esc(({project:"Проектная документация",quality:"Документ качества",laboratory:"Лабораторный протокол",material:"Документ на материал",photo:"Фото",other:"Прочее"})[a.category] || "Прочее")}${a.doc_number ? " · № " + esc(a.doc_number) : ""}${a.doc_date ? " · " + fmtDate(a.doc_date) : ""}${a.pages ? " · " + Number(a.pages) + " л." : ""}</div>`).join("") || '<span class="muted small">Приложения не загружены</span>'}
            </div>
          </div>
          <div class="actions doc-actions">
            ${state.me?.role === "owner" && d.status === "draft" ? `<button class="btn btn-ghost btn-sm" type="button" data-aosr-edit="${d.id}">Редактировать</button><button class="btn btn-ghost btn-sm" type="button" data-aosr-attachment="${d.id}">Добавить приложение</button>` : ""}
            ${state.me?.role === "owner" ? `<button class="btn btn-ghost btn-sm" type="button" data-aosr-history="${d.id}">История редакций</button>` : ""}
            ${state.me?.role === "owner" ? `<a class="btn btn-ghost btn-sm" href="/api/executive-documents/${d.id}/${d.doc_type === "AOOK" ? "aook" : "aosr"}.docx">Скачать проект DOCX</a>` : ""}
          </div>
        </article>`).join("") : '<div class="card empty"><h3>Исполнительных документов пока нет</h3><p>Создайте черновик АОСР после подготовки исходных реквизитов и материалов.</p></div>';
    } catch (error) {
      list.innerHTML = `<p class="form-error" role="alert">Не удалось загрузить реестр: ${esc(error.message)}</p>`;
    }
  };
  // Реестр загружается асинхронно: делегируем обработчик контейнеру,
  // иначе кнопки приложений ещё не существуют в момент первичной привязки.
  list.addEventListener("click", event => {
    const attachmentButton = event.target.closest("[data-aosr-attachment]");
    if (attachmentButton) return openAosrAttachmentModal(data, attachmentButton.dataset.aosrAttachment, load);
    const editButton = event.target.closest("[data-aosr-edit]");
    if (editButton) {
      const doc = executiveDocuments.find(item => String(item.id) === editButton.dataset.aosrEdit);
      if (doc) {
        if (doc.doc_type === "AOOK") openAookModal(data, load, doc);
        else openAosrEditModal(data, doc, load);
      } else load();
      return;
    }
    const historyButton = event.target.closest("[data-aosr-history]");
    if (historyButton) {
      const doc = executiveDocuments.find(item => String(item.id) === historyButton.dataset.aosrHistory);
      openAosrVersionHistory(historyButton.dataset.aosrHistory, doc?.doc_type || "AOSR");
    }
  });
  load();
  const create = body.querySelector("#create-aosr");
  if (create) create.onclick = () => openAosrDraftModal(data, load);
  const createAook = body.querySelector("#create-aook");
  if (createAook) createAook.onclick = () => openAookModal(data, load);
}

function openAosrDraftModal(data, onSuccess) {
  openModal(`
    <h2>Новый черновик АОСР</h2>
    <p class="muted small">Заполняйте по фактическим данным объекта. Не указывайте результат освидетельствования до решения комиссии.</p>
    <form id="aosr-draft-form" class="form-grid">
      <label>Номер акта<input name="doc_number" maxlength="100" placeholder="Например, АОСР-01"></label>
      <label>Дата составления<input name="document_date" type="date"></label>
      <label>Дата освидетельствования<input name="inspection_date" type="date"></label>
      <label class="full">Наименование скрытых работ<input name="work_name" required maxlength="4000"></label>
      <label class="full">Место выполнения работ<input name="work_location" required maxlength="4000" placeholder="Оси, отметки, этаж, участок"></label>
      <label class="full">Проектная/рабочая документация<input name="project_document" required maxlength="4000" placeholder="Шифр, лист, редакция"></label>
      <label class="full">Применённые материалы и изделия<textarea name="materials_description" rows="2" maxlength="4000"></textarea></label>
      <label class="full">Документы качества<textarea name="quality_documents" rows="2" maxlength="4000"></textarea></label>
      <label class="full">Участники комиссии<textarea name="participants" rows="3" placeholder="Каждая строка: ФИО | роль | организация | основание полномочий | внешний GUID (необязательно) | источник GUID (необязательно)"></textarea><span class="muted small">Внешний GUID — отдельное пользовательское заявление. CRM проверит формат и наличие источника, но не проверит их достоверность или личность.</span></label>
      <label class="full">Результат осмотра<textarea name="inspection_result" rows="2" maxlength="4000" placeholder="Оставьте пустым до фактического осмотра комиссией"></textarea></label>
      <label class="full">Последующие работы<textarea name="subsequent_work" rows="2" maxlength="4000"></textarea></label>
      <div class="form-actions full">
        <button class="btn btn-ghost" type="button" id="aosr-cancel">Отмена</button>
        <button class="btn btn-primary" type="submit">Сохранить черновик</button>
      </div>
    </form>`);
  document.getElementById("aosr-cancel").onclick = closeModal;
  const form = document.getElementById("aosr-draft-form");
  form.onsubmit = async event => {
    event.preventDefault();
    const f = form.elements;
    const participants = f.participants.value.split("\n").map(line => line.trim()).filter(Boolean).map(line => {
      const [name = "", role = "", organization = "", authority = "", external_person_id = "", external_person_id_source = ""] = line.split("|").map(x => x.trim());
      return { name, role, organization, authority, external_person_id, external_person_id_source };
    });
    const requestId = "aosr-" + (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2));
    const submit = form.querySelector('[type="submit"]');
    busy(submit, true);
    try {
      await api(`/api/projects/${data.project.id}/executive-documents`, {
        method: "POST",
        body: {
          doc_type: "AOSR", request_id: requestId,
          doc_number: f.doc_number.value, document_date: f.document_date.value,
          inspection_date: f.inspection_date.value, work_name: f.work_name.value,
          work_location: f.work_location.value, project_document: f.project_document.value,
          materials_description: f.materials_description.value,
          quality_documents: f.quality_documents.value, participants,
          inspection_result: f.inspection_result.value, subsequent_work: f.subsequent_work.value
        }
      });
      closeModal();
      toast("Черновик АОСР сохранён");
      await onSuccess();
    } catch (error) {
      busy(submit, false);
      toast(error.message, "error");
    }
  };
}


function openAookModal(data, onSuccess, doc = null) {
  const editing = Boolean(doc);
  const a = doc?.aook_data || {};
  const decision = a.decision || {};
  const people = (doc?.participants || []).map(p =>
    [({developer:"Застройщик / техзаказчик", builder:"Подрядчик", builder_control:"Строительный контроль подрядчика", designer:"Проектировщик", subcontractor:"Фактический исполнитель"})[p.category] || p.category, p.name, p.position, p.organization, p.authority, p.external_person_id || "", p.external_person_id_source || ""].join(" | ")).join("\n");
  const m = openModal(`
    <h2>${editing ? "Редактирование черновика АООК" : "Новый черновик АООК"}</h2>
    <p class="muted small">Рекомендуемый образец приложения № 4 к приказу Минстроя России № 344/пр. Заполняйте по документам объекта; решение комиссии и подписи не создаются автоматически.</p>
    <form id="aook-draft-form" class="form-grid">
      <label>Номер акта<input name="doc_number" maxlength="100" value="${esc(doc?.doc_number || "")}"></label>
      <label>Дата составления<input name="document_date" type="date" value="${esc(doc?.document_date || "")}"></label>
      <label class="full">Предъявленная ответственная конструкция<input name="work_name" required maxlength="4000" value="${esc(doc?.work_name || "")}" placeholder="Например, монолитная железобетонная фундаментная плита"></label>
      <label class="full">Место / участок<input name="work_location" required maxlength="4000" value="${esc(doc?.work_location || "")}"></label>
      <label class="full">1. Краткая характеристика конструкции<textarea name="construction_description" rows="2" maxlength="4000">${esc(a.construction_description || "")}</textarea></label>
      <label class="full">2. Проектная документация, номера чертежей и разработчики<input name="project_document" required maxlength="4000" value="${esc(doc?.project_document || "")}"><textarea name="project_designers" rows="2" maxlength="4000" placeholder="Наименование проектировщика, раздел, ГИП/разработчики">${esc(a.project_designers || "")}</textarea></label>
      <label class="full">3. Скрытые работы и реквизиты соответствующих АОСР<textarea name="hidden_works_refs" rows="2" maxlength="4000">${esc(a.hidden_works_refs || "")}</textarea></label>
      <label class="full">4. Применённые материалы, изделия и документы качества/безопасности<textarea name="materials_quality" rows="2" maxlength="4000">${esc(a.materials_quality || "")}</textarea></label>
      <label class="full">5. Исполнительные схемы, экспертизы, обследования и подтверждающие документы<textarea name="supporting_documents" rows="2" maxlength="4000">${esc(a.supporting_documents || "")}</textarea></label>
      <label class="full">6. Испытания и опробования: документы, даты, номера<textarea name="tests" rows="2" maxlength="4000">${esc(a.tests || "")}</textarea></label>
      <label>7. Начало работ<input name="start_date" type="date" value="${esc(a.start_date || "")}"></label>
      <label>Окончание работ<input name="end_date" type="date" value="${esc(a.end_date || "")}"></label>
      <label class="full">8. Подтверждение соответствия: конкретные требования, нормы и разделы проекта<textarea name="compliance" rows="2" maxlength="4000">${esc(a.compliance || "")}</textarea></label>
      <fieldset class="full"><legend>9. Проект решения комиссии — отметить только подтверждённое</legend>
        <label><input name="use_as_intended" type="checkbox" ${decision.use_as_intended ? "checked" : ""}> Использование конструкции по назначению</label>
        <label>Частичное нагружение, % проектной нагрузки<input name="partial_load_percent" type="number" min="1" max="100" step="1" value="${esc(decision.partial_load_percent || "")}"></label>
        <label>Полное нагружение — условия<textarea name="full_load_conditions" rows="2" maxlength="4000">${esc(decision.full_load_conditions || "")}</textarea></label>
        <label>Разрешённые последующие работы<textarea name="subsequent_work" rows="2" maxlength="4000">${esc(decision.subsequent_work || "")}</textarea></label>
      </fieldset>
      <label class="full">Представители комиссии<textarea name="participants" rows="5" placeholder="Каждая строка: категория | ФИО | должность | организация | основание полномочий | внешний GUID | источник GUID">${esc(people)}</textarea><span class="muted small">Категории: Застройщик / техзаказчик; Подрядчик; Строительный контроль подрядчика; Проектировщик (если привлечён); Фактический исполнитель (при субподряде). Внешний GUID — заявленный, CRM не проверяет источник или личность.</span></label>
      <label class="full">Дополнительные сведения<textarea name="additional_info" rows="2" maxlength="4000">${esc(a.additional_info || "")}</textarea></label>
      <label>Количество экземпляров<input name="copies_count" maxlength="100" value="${esc(a.copies_count || "")}"></label>
      ${editing ? `<label class="full">Причина изменения<input name="change_summary" maxlength="500" placeholder="Например, уточнены реквизиты проекта"></label>` : ""}
      <div class="form-actions full">
        <button class="btn btn-ghost" type="button" id="aook-cancel">Отмена</button>
        <button class="btn btn-primary" type="submit">${editing ? "Сохранить новую редакцию" : "Сохранить черновик АООК"}</button>
      </div>
    </form>`);
  m.querySelector("#aook-cancel").onclick = closeModal;
  const form = m.querySelector("#aook-draft-form");
  form.onsubmit = async event => {
    event.preventDefault();
    const f = form.elements;
    const participants = f.participants.value.split("\n").map(line => line.trim()).filter(Boolean).map(line => {
      const [categoryLabel = "", name = "", position = "", organization = "", authority = "", external_person_id = "", external_person_id_source = ""] = line.split("|").map(x => x.trim());
      const categories = {"застройщик / техзаказчик":"developer", "застройщик":"developer",
        "технический заказчик":"developer", "лицо, ответственное за эксплуатацию":"developer",
        "региональный оператор":"developer", "подрядчик":"builder",
        "строительный контроль подрядчика":"builder_control", "проектировщик":"designer",
        "фактический исполнитель":"subcontractor"};
      const category = categories[categoryLabel.toLowerCase()] || categoryLabel;
      return { category, name, role: category, position, organization, authority, external_person_id, external_person_id_source };
    });
    const aook_data = {
      construction_description: f.construction_description.value,
      project_designers: f.project_designers.value, hidden_works_refs: f.hidden_works_refs.value,
      materials_quality: f.materials_quality.value, supporting_documents: f.supporting_documents.value,
      tests: f.tests.value, start_date: f.start_date.value, end_date: f.end_date.value,
      compliance: f.compliance.value, additional_info: f.additional_info.value,
      copies_count: f.copies_count.value, full_load_conditions: f.full_load_conditions.value,
      subsequent_work: f.subsequent_work.value,
      decision: { use_as_intended: f.use_as_intended.checked,
        partial_load_percent: f.partial_load_percent.value || null }
    };
    const requestId = "aook-" + (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2));
    const submit = form.querySelector('[type="submit"]'); busy(submit, true);
    try {
      const body = { doc_number: f.doc_number.value, document_date: f.document_date.value,
        inspection_date: "", work_name: f.work_name.value, work_location: f.work_location.value,
        project_document: f.project_document.value, participants, aook_data };
      if (editing) {
        body.expected_version = Number(doc.version || 1); body.request_id = requestId;
        body.change_summary = f.change_summary.value;
        await api(`/api/executive-documents/${Number(doc.id)}`, { method: "PUT", body });
      } else {
        body.doc_type = "AOOK"; body.request_id = requestId;
        await api(`/api/projects/${data.project.id}/executive-documents`, { method: "POST", body });
      }
      closeModal(); toast(editing ? "Редакция АООК сохранена" : "Черновик АООК сохранён");
      await onSuccess();
    } catch (error) { busy(submit, false); toast(error.message, "error"); }
  };
}


function openAosrEditModal(data, doc, onSuccess) {
  const participantText = (doc.participants || []).map(p =>
    [p.name, p.role, p.organization, p.authority, p.external_person_id || "", p.external_person_id_source || ""].join(" | ")).join("\n");
  const m = openModal(`
    <h2>Редактирование черновика АОСР</h2>
    <p class="muted small">Текущая редакция: v${Number(doc.version || 1)}. После сохранения предыдущая редакция останется в истории.</p>
    <form id="aosr-edit-form" class="form-grid">
      <label>Номер акта<input name="doc_number" maxlength="100" value="${esc(doc.doc_number || "")}"></label>
      <label>Дата составления<input name="document_date" type="date" value="${esc(doc.document_date || "")}"></label>
      <label>Дата освидетельствования<input name="inspection_date" type="date" value="${esc(doc.inspection_date || "")}"></label>
      <label class="full">Наименование скрытых работ<input name="work_name" required maxlength="4000" value="${esc(doc.work_name || "")}"></label>
      <label class="full">Место выполнения работ<input name="work_location" required maxlength="4000" value="${esc(doc.work_location || "")}"></label>
      <label class="full">Проектная/рабочая документация<input name="project_document" required maxlength="4000" value="${esc(doc.project_document || "")}"></label>
      <label class="full">Применённые материалы и изделия<textarea name="materials_description" rows="2" maxlength="4000">${esc(doc.materials_description || "")}</textarea></label>
      <label class="full">Документы качества<textarea name="quality_documents" rows="2" maxlength="4000">${esc(doc.quality_documents || "")}</textarea></label>
      <label class="full">Участники комиссии<textarea name="participants" rows="3">${esc(participantText)}</textarea><span class="muted small">Каждая строка: ФИО | роль | организация | основание полномочий | внешний GUID | источник GUID. Внешний GUID — заявленный, CRM не проверяет источник или личность.</span></label>
      <label class="full">Результат осмотра<textarea name="inspection_result" rows="2" maxlength="4000">${esc(doc.inspection_result || "")}</textarea></label>
      <label class="full">Последующие работы<textarea name="subsequent_work" rows="2" maxlength="4000">${esc(doc.subsequent_work || "")}</textarea></label>
      <label class="full">Причина изменения<input name="change_summary" maxlength="500" placeholder="Например, уточнены оси и номер листа РД"></label>
      <div class="form-actions full">
        <button class="btn btn-ghost" type="button" id="aosr-edit-cancel">Отмена</button>
        <button class="btn btn-primary" type="submit">Сохранить новую редакцию</button>
      </div>
    </form>`);
  m.querySelector("#aosr-edit-cancel").onclick = closeModal;
  const form = m.querySelector("#aosr-edit-form");
  form.onsubmit = async event => {
    event.preventDefault();
    const f = form.elements;
    const participants = f.participants.value.split("\n").map(line => line.trim()).filter(Boolean).map(line => {
      const [name = "", role = "", organization = "", authority = "", external_person_id = "", external_person_id_source = ""] = line.split("|").map(x => x.trim());
      return { name, role, organization, authority, external_person_id, external_person_id_source };
    });
    const button = form.querySelector('[type="submit"]');
    busy(button, true);
    try {
      await api(`/api/executive-documents/${Number(doc.id)}`, {
        method: "PUT",
        body: {
          expected_version: Number(doc.version || 1),
          request_id: "aosr-edit-" + (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2)),
          change_summary: f.change_summary.value,
          doc_number: f.doc_number.value, document_date: f.document_date.value,
          inspection_date: f.inspection_date.value, work_name: f.work_name.value,
          work_location: f.work_location.value, project_document: f.project_document.value,
          materials_description: f.materials_description.value,
          quality_documents: f.quality_documents.value, participants,
          inspection_result: f.inspection_result.value, subsequent_work: f.subsequent_work.value
        }
      });
      closeModal();
      toast("Новая редакция сохранена");
      await onSuccess();
    } catch (error) {
      busy(button, false);
      toast(error.message, "error");
    }
  };
}


async function openAosrVersionHistory(documentId, docType = "AOSR") {
  try {
    const result = await api(`/api/executive-documents/${Number(documentId)}/versions`);
    const versions = result.versions || [];
    const m = openModal(`
      <h2>История редакций ${docType === "AOOK" ? "АООК" : "АОСР"}</h2>
      <div class="version-history-list">
        ${versions.map(v => `
          <article class="card">
            <b>Редакция v${Number(v.version)}</b>
            <div class="muted small">${fmtDate(v.created_at)} · ${esc(v.actor_name || "Пользователь")}</div>
            <p>${esc(v.change_summary || "Без описания")}</p>
            <details><summary>Содержимое редакции</summary>
              <p><b>${esc(v.snapshot.work_name || "")}</b></p>
              <p>${esc(v.snapshot.work_location || "")}</p>
              <p class="muted small">РД: ${esc(v.snapshot.project_document || "")}</p>
              <p class="muted small">Материалы: ${esc(v.snapshot.materials_description || "не указаны")}</p>
              <p class="muted small">Документы качества: ${esc(v.snapshot.quality_documents || "не указаны")}</p>
              <p class="muted small">Участников: ${(JSON.parse(v.snapshot.participants_json || "[]")).length}</p>
            </details>
          </article>`).join("") || '<p class="muted">История отсутствует.</p>'}
      </div>`);
    return m;
  } catch (error) {
    toast(error.message, "error");
  }
}


function openAosrAttachmentModal(data, documentId, onSuccess) {
  const m = openModal(`
    <h2>Приложение к исполнительному документу</h2>
    <p class="muted small">Файл сохраняется в хранилище объекта, связывается с черновиком и получает SHA-256. Допустимы PDF, PNG, JPG, WEBP, DOCX и XLSX; максимум 25 МБ.</p>
    <form id="aosr-attachment-form" class="form-grid">
      <label class="full">Файл<input name="file" type="file" accept=".pdf,.png,.jpg,.jpeg,.webp,.docx,.xlsx" required></label>
      <label>Тип приложения<select name="category">
        <option value="project">Проектная документация</option>
        <option value="quality">Документ качества</option>
        <option value="laboratory">Лабораторный протокол</option>
        <option value="material">Документ на материал</option>
        <option value="photo">Фото</option>
        <option value="other">Прочее</option>
      </select></label>
      <label>Номер документа<input name="doc_number" maxlength="200"></label>
      <label>Дата документа<input name="doc_date" type="date"></label>
      <label>Количество листов<input name="pages" type="number" min="0" max="10000" step="1" value="0"></label>
      <div class="form-actions full">
        <button class="btn btn-ghost" type="button" id="aosr-attachment-cancel">Отмена</button>
        <button class="btn btn-primary" type="submit">Загрузить и прикрепить</button>
      </div>
    </form>`);
  m.querySelector("#aosr-attachment-cancel").onclick = closeModal;
  const form = m.querySelector("#aosr-attachment-form");
  form.onsubmit = async event => {
    event.preventDefault();
    const file = form.elements.file.files[0];
    if (!file) return;
    if (file.size > 25 * 1024 * 1024) {
      toast("Файл больше 25 МБ", "error");
      return;
    }
    const button = form.querySelector('[type="submit"]');
    busy(button, true, "Загружаем…");
    try {
      const content = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result).split(",")[1]);
        reader.onerror = () => reject(new Error("Не удалось прочитать файл"));
        reader.readAsDataURL(file);
      });
      const requestId = "aosr-file-" + (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2));
      await api(`/api/executive-documents/${Number(documentId)}/attachments`, {
        method: "POST",
        body: {
          request_id: requestId, filename: file.name, content_b64: content,
          category: form.elements.category.value, doc_number: form.elements.doc_number.value,
          doc_date: form.elements.doc_date.value, pages: form.elements.pages.value
        }
      });
      closeModal();
      toast("Приложение прикреплено к документу");
      await onSuccess();
    } catch (error) {
      busy(button, false);
      toast(error.message, "error");
    }
  };
}

function paymentLedgerMarkup(ledger, projectId) {
  const totals = ledger.totals || {};
  const methodLabels = { bank: "Банк", cash: "Наличные", card: "Карта", other: "Другое" };
  const rows = ledger.rows || [];
  const tableRows = rows.map(row => {
    const amount = Number(row.amount_kop || 0);
    const isCash = Boolean(row.cash_flow);
    const reference = row.invoice_id
      ? `<a href="/documents/${Number(row.invoice_id)}/print" target="_blank" rel="noopener">Счёт ${esc(row.invoice_number || "")}</a>`
      : row.advance_id ? `Аванс №${Number(row.advance_id)}` : "—";
    return `<tr data-ledger-type="${esc(row.event_type)}" data-ledger-date="${esc(row.event_date)}">
      <td>${fmtDate(row.event_date)}</td>
      <td><b>${esc(row.event_label || row.event_type)}</b>
        <div class="muted small">${isCash ? "Движение денег" : "Внутренний зачёт"}${row.method ? " · " + esc(methodLabels[row.method] || row.method) : ""}</div>
        ${row.comment ? `<div class="muted small">${esc(row.comment)}</div>` : ""}
        ${row.actor_name ? `<div class="muted small">Оформил: ${esc(row.actor_name)}</div>` : ""}
      </td>
      <td>${reference}</td>
      <td class="num ${amount < 0 ? "ledger-amount-out" : "ledger-amount-in"}"><b>${money(Math.abs(amount))}</b>${amount < 0 ? " · расход" : ""}</td>
    </tr>`;
  }).join("");
  return `
    <div class="payment-ledger-heading">
      <div><h3>Журнал расчётов</h3><p class="muted small">Поступления и возвраты показывают реальные движения денег. Зачёты и их сторно уменьшают или восстанавливают долг по счёту, но не являются повторным движением денег.</p></div>
      <a class="btn btn-secondary payment-ledger-export" id="payment-ledger-export" href="/api/projects/${Number(projectId)}/payment-ledger/export.csv">Скачать CSV</a>
    </div>
    <div class="payment-ledger-summary" aria-label="Итоги расчётов">
      <div><span>Получено денег</span><b id="ledger-cash-received">${money(totals.cash_received_kop || 0)}</b><small>Прямые оплаты + авансы</small></div>
      <div><span>Возвращено</span><b id="ledger-cash-refunded">${money(totals.advance_refunded_kop || 0)}</b><small>Возвраты авансов</small></div>
      <div><span>Чистый денежный поток</span><b id="ledger-cash-net">${money(totals.cash_net_kop || 0)}</b><small>Получено минус возвращено</small></div>
      <div><span>Погашено по счетам</span><b id="ledger-invoice-applied">${money(totals.invoice_applied_kop || 0)}</b><small>Оплаты + чистые зачёты</small></div>
    </div>
    <div class="payment-ledger-filters">
      <label>С даты<input type="date" id="ledger-from"></label>
      <label>По дату<input type="date" id="ledger-to"></label>
      <label>Операция<select id="ledger-type">
        <option value="">Все операции</option>
        <option value="direct_payment">Прямые оплаты</option>
        <option value="advance_received">Поступления авансов</option>
        <option value="advance_refund">Возвраты авансов</option>
        <option value="advance_allocation">Зачёты авансов</option>
        <option value="allocation_reversal">Сторно зачётов</option>
      </select></label>
    </div>
    <div class="table-wrap payment-ledger-table-wrap">
      <table class="payment-ledger-table">
        <thead><tr><th>Дата</th><th>Операция</th><th>Документ / источник</th><th class="num">Сумма</th></tr></thead>
        <tbody id="payment-ledger-rows">${tableRows || '<tr><td colspan="4" class="muted">Операций пока нет.</td></tr>'}</tbody>
      </table>
    </div>
    <p class="muted small" id="payment-ledger-count">${rows.length} операций. Суммы зачётов не включены в денежные поступления.</p>
  `;
}

function bindPaymentLedgerFilters(panel, rows, projectId) {
  const tbody = panel.querySelector("#payment-ledger-rows");
  const count = panel.querySelector("#payment-ledger-count");
  const from = panel.querySelector("#ledger-from");
  const to = panel.querySelector("#ledger-to");
  const type = panel.querySelector("#ledger-type");
  const exportLink = panel.querySelector("#payment-ledger-export");
  const render = () => {
    const filtered = rows.filter(row =>
      (!from.value || row.event_date >= from.value) &&
      (!to.value || row.event_date <= to.value) &&
      (!type.value || row.event_type === type.value));
    const methodLabels = { bank: "Банк", cash: "Наличные", card: "Карта", other: "Другое" };
    tbody.innerHTML = filtered.length ? filtered.map(row => {
      const amount = Number(row.amount_kop || 0);
      const isCash = Boolean(row.cash_flow);
      const reference = row.invoice_id
        ? `<a href="/documents/${Number(row.invoice_id)}/print" target="_blank" rel="noopener">Счёт ${esc(row.invoice_number || "")}</a>`
        : row.advance_id ? `Аванс №${Number(row.advance_id)}` : "—";
      return `<tr data-ledger-type="${esc(row.event_type)}" data-ledger-date="${esc(row.event_date)}">
        <td>${fmtDate(row.event_date)}</td>
        <td><b>${esc(row.event_label || row.event_type)}</b>
          <div class="muted small">${isCash ? "Движение денег" : "Внутренний зачёт"}${row.method ? " · " + esc(methodLabels[row.method] || row.method) : ""}</div>
          ${row.comment ? `<div class="muted small">${esc(row.comment)}</div>` : ""}
          ${row.actor_name ? `<div class="muted small">Оформил: ${esc(row.actor_name)}</div>` : ""}
        </td>
        <td>${reference}</td>
        <td class="num ${amount < 0 ? "ledger-amount-out" : "ledger-amount-in"}"><b>${money(Math.abs(amount))}</b>${amount < 0 ? " · расход" : ""}</td>
      </tr>`;
    }).join("") : '<tr><td colspan="4" class="muted">Нет операций по выбранным условиям.</td></tr>';
    const sumType = eventType => filtered
      .filter(row => row.event_type === eventType)
      .reduce((sum, row) => sum + Number(row.amount_kop || 0), 0);
    const direct = sumType("direct_payment");
    const advances = sumType("advance_received");
    const refunds = -sumType("advance_refund");
    const allocations = sumType("advance_allocation") + sumType("allocation_reversal");
    const cashReceived = direct + advances;
    panel.querySelector("#ledger-cash-received").textContent = money(cashReceived);
    panel.querySelector("#ledger-cash-refunded").textContent = money(refunds);
    panel.querySelector("#ledger-cash-net").textContent = money(cashReceived - refunds);
    panel.querySelector("#ledger-invoice-applied").textContent = money(direct + allocations);
    count.textContent = `Показано ${filtered.length} из ${rows.length} операций. Суммы зачётов не включены в денежные поступления.`;
    const params = new URLSearchParams();
    if (from.value) params.set("from", from.value);
    if (to.value) params.set("to", to.value);
    if (type.value) params.set("type", type.value);
    exportLink.href = `/api/projects/${Number(projectId)}/payment-ledger/export.csv${params.toString() ? "?" + params.toString() : ""}`;
  };
  [from, to, type].forEach(control => control.addEventListener("change", render));
  render();
}

function paymentHistoryMarkup(history) {
  const methods = { bank: "Банк", cash: "Наличные", card: "Карта" };
  const direct = (history.payments || []).map(payment => `
    <article class="payment-history-entry">
      <div><b>${money(payment.amount_kop)}</b><span class="muted small"> · ${fmtDate(payment.paid_date)} · ${esc(methods[payment.method] || payment.method)}</span></div>
      ${payment.comment ? `<div class="muted small">${esc(payment.comment)}</div>` : ""}
    </article>`).join("");
  const allocations = (history.advance_allocations || []).map(allocation => `
    <article class="payment-history-entry">
      <div><b>${money(allocation.net_amount_kop)}</b><span class="muted small"> · Аванс №${Number(allocation.advance_id)} · поступил ${fmtDate(allocation.receipt_date)} · зачтён ${fmtDate(allocation.allocated_date)}</span></div>
      ${allocation.comment ? `<div class="muted small">${esc(allocation.comment)}</div>` : ""}
      ${(allocation.reversals || []).map(reversal => `<div class="payment-history-reversal">Сторно ${money(reversal.amount_kop)} · ${fmtDate(reversal.reversal_date)} · ${esc(reversal.reason)}</div>`).join("")}
    </article>`).join("");
  return `
    <div class="payment-history-summary">
      <span>Прямые оплаты: <b>${money(history.direct_paid_kop || 0)}</b></span>
      <span>Зачтено авансов: <b>${money(history.advance_allocated_kop || 0)}</b></span>
      <span>Погашено всего: <b>${money(history.paid_kop || 0)}</b></span>
      <span>Остаток долга: <b>${money(history.debt_kop || 0)}</b></span>
    </div>
    <section><h4>Прямые платежи</h4>${direct || '<p class="muted small">Прямых оплат пока нет.</p>'}</section>
    <section><h4>Зачёты авансов</h4>${allocations || '<p class="muted small">Зачётов авансов пока нет.</p>'}</section>
  `;
}

function openPaymentModal(data, did) {
  const d = data.documents.find(x => x.id === Number(did));
  const requestId = (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2));
  const m = openModal(`
    <h2>Оплата по счёту ${esc(d.number)}</h2>
    <p class="muted small">Сумма счёта: <b>${money(d.total_kop)}</b> · уже оплачено: <b>${money(d.paid_kop || 0)}</b> · долг: <b>${money(d.debt_kop || 0)}</b>. Переплата запрещена.</p>
    <div id="pay-err"></div>
    <form id="pay-form">
      <label>Сумма оплаты, ₽<input name="amount" inputmode="decimal" value="${(Number(d.debt_kop || 0) / 100).toFixed(2).replace(".", ",")}" required>
        <span class="muted small">Подставлена вся оставшаяся задолженность. Сумму можно изменить для частичной оплаты.</span></label>
      <label>Дата оплаты<input type="date" name="paid_date" required></label>
      <label>Способ<select name="method"><option value="bank">Банк</option><option value="cash">Наличные</option><option value="card">Карта</option></select></label>
      <label>Комментарий<input name="comment" placeholder="платёжное поручение, приходник…"></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="pay-cancel">Отмена</button>
      <button type="submit" class="btn btn-primary">Внести оплату</button></div>
    </form>`);
  const f = m.querySelector("#pay-form");
  f.paid_date.value = new Date(Date.now() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 10);
  m.querySelector("#pay-cancel").onclick = closeModal;
  f.onsubmit = async e => {
    e.preventDefault();
    const btn = f.querySelector("button[type=submit]"); busy(btn, true);
    try {
      const res = await api(`/api/documents/${did}/payments`, { method: "POST", body: {
        request_id: requestId, amount: f.amount.value, paid_date: f.paid_date.value,
        method: f.method.value, comment: f.comment.value } });
      closeModal(); toast(`Оплата внесена. Долг теперь ${money(res.debt_kop)}`); renderProject(data.project.id);
    } catch (err) { busy(btn, false); setBanner(m, err.message + " Поля сохранены."); }
  };
}

function openVoidModal(data, did) {
  const d = data.documents.find(x => x.id === Number(did));
  const m = openModal(`
    <h2>Аннулировать ${d.kind === "act" ? "акт" : "счёт"} ${esc(d.number)}?</h2>
    <p class="muted small">Сторно помечает аннулированным документ и парный документ той же партии, а выставленный объём снова можно будет выставить корректным документом. Документ с оплатами аннулировать нельзя. Причина обязательна и попадёт в журнал.</p>
    <div id="void-err"></div>
    <form id="void-form">
      <label>Причина аннулирования<input name="reason" placeholder="например, неверная ставка" required></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="void-cancel">Отмена</button>
      <button type="submit" class="btn btn-bad">Аннулировать</button></div>
    </form>`);
  m.querySelector("#void-cancel").onclick = closeModal;
  const f = m.querySelector("#void-form");
  f.onsubmit = async e => {
    e.preventDefault();
    const btn = f.querySelector("button[type=submit]"); busy(btn, true);
    try {
      await api(`/api/documents/${did}/void`, { method: "POST", body: { reason: f.reason.value } });
      closeModal(); toast("Документ аннулирован, объём освобождён"); renderProject(data.project.id);
    } catch (err) { busy(btn, false); setBanner(m, err.message); }
  };
}

/* ---------- склад объекта (журнал движений) ---------- */

function purchaseHistoryMarkup(history) {
  if (!history || !history.length) return "";
  const labels = {
    created: "Заявка создана", approve: "Заявка согласована",
    reject: "Заявка отклонена", order_updated: "Заказ оформлен или обновлён",
    received: "Поставка оприходована",
  };
  return `<details class="purchase-history">
    <summary>История действий (${history.length})</summary>
    ${history.map(entry => `
      <div class="muted small purchase-history-entry">
        <b>${esc(labels[entry.action] || entry.action)}</b> · ${fmtDate(entry.created_at)}
        · ${esc(entry.actor_name || "Пользователь")}
        ${entry.details && entry.details.summary ? `<div>${esc(entry.details.summary)}</div>` : ""}
      </div>`).join("")}
  </details>`;
}

function purchaseRequestProgressMarkup(lines = []) {
  const fullyReceived = lines.filter(line => Number(line.qty_milli) > 0 && Number(line.received_milli) >= Number(line.qty_milli)).length;
  return `
    <div class="procurement-request-summary" aria-label="Сводка приёмки">
      Полностью принято: ${fullyReceived} из ${lines.length} позиций
    </div>
    ${lines.map(line => {
      const requested = Math.max(0, Number(line.qty_milli) || 0);
      const received = Math.max(0, Number(line.received_milli) || 0);
      const progress = requested > 0 ? Math.min(100, Math.round(received / requested * 100)) : 0;
      return `<div class="purchase-line-progress-wrap">
        <div class="doc-line"><span>${esc(line.name_snapshot)} — ${qty(requested)} ${esc(line.unit_snapshot)}</span><span class="muted small">Принято: ${qty(received)} / ${qty(requested)} ${esc(line.unit_snapshot)}</span></div>
        <div class="purchase-line-progress" role="progressbar" aria-label="Приёмка позиции: ${progress}%" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${progress}"><span style="width:${progress}%"></span></div>
      </div>`;
    }).join("")}`;
}

async function renderStockTab(body, data) {
  const pid = data.project.id;
  const isOwner = state.me && state.me.role === "owner";
  let mats = [], requests = [], suppliers = [], analytics = [], analyticsTruncated = false, projectAnalytics = null, priceTrends = { series: [], alerts: [], truncated: false };
  let transfers = [], companyProjects = [];
  const optionalWarnings = [];
  try {
    // Основные данные склада и заявок обязательны. Справочники и аналитика —
    // вторичные: их сбой не должен скрывать материалы и действующие закупки.
    const [stock, procurement] = await Promise.all([
      api(`/api/projects/${pid}/materials`),
      api(`/api/projects/${pid}/purchase-requests`),
    ]);
    const optionalLoads = isOwner ? await Promise.all([
      api("/api/suppliers").catch(error => ({ __error: error, suppliers: [] })),
      api("/api/procurement/analytics").catch(error => ({ __error: error, rows: [] })),
      api(`/api/projects/${pid}/procurement/analytics`).catch(error => ({ __error: error })),
      api("/api/procurement/price-trends").catch(error => ({ __error: error, series: [], alerts: [] })),
    ]) : [{ suppliers: [] }, { rows: [] }, null, { series: [], alerts: [] }];
    const [supplierData, analyticsData, projectAnalyticsData, priceTrendData] = optionalLoads;
    [
      ["справочник поставщиков", supplierData],
      ["сравнение закупочных цен", analyticsData],
      ["аналитика закупок объекта", projectAnalyticsData],
      ["динамика закупочных цен", priceTrendData],
    ].forEach(([label, result]) => {
      if (result && result.__error) optionalWarnings.push(label);
    });
    mats = stock.materials || [];
    requests = procurement.requests || [];
    const reservationPairs = await Promise.all(mats.map(async material => {
      try {
        const result = await api(`/api/projects/${pid}/materials/${material.id}/reservations`);
        return [material.id, result];
      } catch (err) {
        return [material.id, { reservations: [], reserved_milli: material.reserved_milli || 0,
          available_milli: material.available_milli ?? material.balance_milli }];
      }
    }));
    var reservationsByMaterial = Object.fromEntries(reservationPairs);
    try { transfers = (await api(`/api/projects/${pid}/stock-transfers`)).transfers || []; } catch (err) {}
    if (isOwner) {
      try {
        const overview = await api("/api/overview");
        companyProjects = (overview.projects || []).filter(p => !p.archived_at);
      } catch (err) {}
    }
    suppliers = supplierData.suppliers || [];
    analytics = analyticsData.rows || [];
    analyticsTruncated = Boolean(analyticsData.truncated);
    projectAnalytics = projectAnalyticsData;
    priceTrends = priceTrendData || { series: [], alerts: [], truncated: false };
  } catch (err) { body.innerHTML = banner(err.message); return; }
  const statusLabels = {
    pending: "Ожидает согласования", approved: "Согласована", rejected: "Отклонена",
    ordered: "Заказана", partially_received: "Принята частично", received: "Поставка принята",
  };
  body.innerHTML = `
    <div class="toolbar-row stock-toolbar-row">
      ${isOwner ? `<button class="btn btn-primary" id="mat-btn">Добавить материал</button>` : ""}
      <button class="btn btn-ghost" id="purchase-request-btn">Заявка на закупку</button>
      </div>
    <details class="stock-guidance">
      <summary>Как учитываются складские остатки и расход</summary>
      <p class="muted small">Остаток считается по журналу движений; приёмка закупки создаёт складской приход. Выдача и возврат отражают движение на складе, а фактический расход фиксируется отдельно в принятом отчёте прораба и используется в М-29.</p>
    </details>
    ${optionalWarnings.length ? `<p class="muted small" role="status">Часть дополнительных данных не загрузилась (${optionalWarnings.map(esc).join(", ")}). Основные остатки и заявки доступны; повторите открытие раздела позже, чтобы обновить аналитику.</p>` : ""}
    ${isOwner && projectAnalytics ? `
      <section class="card procurement-project-summary">
        <h3>Фактические затраты на закупки объекта</h3>
        <div class="kv">
          <div><span class="muted">Материалы</span><b>${money(projectAnalytics.summary.goods_value_kop)}</b></div>
          <div><span class="muted">Доставка</span><b>${money(projectAnalytics.summary.transport_cost_kop)}</b></div>
          <div><span class="muted">Всего с доставкой</span><b>${money(projectAnalytics.summary.actual_value_kop)}</b></div>
          <div><span class="muted">Сравнимый план</span><b>${projectAnalytics.summary.variance_kop == null ? "Нет данных" : money(projectAnalytics.summary.planned_value_kop)}</b></div>
          <div><span class="muted">Отклонение план-факт</span><b>${projectAnalytics.summary.variance_kop == null ? "Нет данных" : money(projectAnalytics.summary.variance_kop) + " (" + (projectAnalytics.summary.variance_basis_points / 100).toFixed(2) + "%)"}</b></div>
        </div>
        <p class="muted small">План-факт рассчитан только по принятым позициям с сохранённой плановой ценой. Общая фактическая сумма включает все приёмки.</p>
        ${projectAnalytics.rows.length ? `<details><summary>Отклонения по материалам (${projectAnalytics.rows.length})</summary>
          ${projectAnalytics.rows.map(x => `<div class="doc-line"><span><b>${esc(x.material_name)}</b><span class="muted small"> · принято ${qty(x.qty_milli)} ${esc(x.material_unit)} · доставка ${money(x.transport_cost_kop)}</span></span>
            <span class="small">${x.variance_kop == null ? "План не зафиксирован" : `Отклонение: <b>${money(x.variance_kop)}</b> (${(x.variance_basis_points / 100).toFixed(2)}%)`}</span></div>`).join("")}
        </details>` : '<p class="muted small">Данные появятся после приёмки закупок.</p>'}
        ${projectAnalytics.truncated ? '<p class="muted small">В расчёт включены последние 1 000 приёмок. История длиннее лимита.</p>' : ""}
      </section>` : ""}
    <h3>Материалы на объекте</h3>
    ${mats.length ? mats.map(m => {
      const reservationData = reservationsByMaterial[m.id] || { reservations: [] };
      const reservations = reservationData.reservations || [];
      return `
      <div class="card doc-row stock-material-row"><div class="stock-material-main">
        <b>${esc(m.name)}</b>
        ${m.low_stock ? badge("физический остаток низкий", "b-part") : ""}
        ${m.available_low_stock && !m.low_stock ? badge("свободный остаток низкий", "b-part") : ""}
        <div class="stock-material-metrics">
          <span>Физический остаток: <b>${qty(m.balance_milli)} ${esc(m.unit)}</b></span>
          <span>резерв: <b>${qty(m.reserved_milli || reservationData.reserved_milli || 0)} ${esc(m.unit)}</b></span>
          <span>свободно: <b>${qty(m.available_milli ?? reservationData.available_milli ?? m.balance_milli)} ${esc(m.unit)}</b></span>
        </div>
        ${m.min_qty_milli ? `<div class="muted small stock-material-minimum">Минимальный остаток: ${qty(m.min_qty_milli)} ${esc(m.unit)}</div>` : ""}
        <div class="muted small">Принято закупок на ${money(m.purchased_kop || 0)}${m.transport_kop ? ` · в том числе доставка ${money(m.transport_kop)}` : ""}</div>
        <div class="muted small">Это накопленная сумма принятых закупок, а не оценка стоимости текущего складского остатка.</div>
        ${reservations.length ? `<details class="stock-reservations"><summary>Резервы и история (${reservations.length})</summary>
          ${reservations.map(r => {
            const consumed = Math.max(0, Number(r.consumed_milli || 0));
            const remaining = Math.max(0, Number(r.qty_milli || 0) - consumed);
            const task = (data.tasks || []).find(t => Number(t.id) === Number(r.task_id));
            const statusLabel = r.close_reason === "consumed" || consumed >= Number(r.qty_milli)
              ? "выдача завершена" : r.status === "active" ? "активен" : "освобождён";
            return `<div class="doc-line"><span><b>${qty(r.qty_milli)} ${esc(m.unit)}</b> · ${statusLabel}
              <div class="muted small">Выдано всего: ${qty(consumed)} из ${qty(r.qty_milli)} ${esc(m.unit)} · ${r.status === "active" ? `остаток к выдаче: ${qty(remaining)}` : `не выдано: ${qty(remaining)}`}</div>
              ${task ? `<div class="muted small">Задача: ${esc(task.item_name)} · ${esc(task.assignee_name || "")}</div>`
                : r.task_id ? `<div class="muted small">Задача №${Number(r.task_id)}</div>` : ""}
              <div class="muted small">${esc(r.comment || "Без комментария")} · ${esc(r.created_by_name || "Пользователь")} · ${fmtDate(r.created_at)}</div>
              ${r.released_at ? `<div class="muted small">${r.close_reason === "consumed" ? "Выдача завершена" : "Освобождён"}: ${fmtDate(r.released_at)}</div>` : ""}
              ${r.issues && r.issues.length ? `<details class="reservation-issues"><summary>Выдачи (${r.issues.length})</summary>
                ${r.issues.map(issue => `<div class="muted small">№${issue.id} · ${qty(issue.qty_milli)} ${esc(m.unit)} → ${esc(issue.issued_to_user_name || "получатель не указан")} · ${esc(issue.created_by_name || "Пользователь")} · ${fmtDate(issue.created_at)}${issue.comment ? " · " + esc(issue.comment) : ""}</div>`).join("")}
              </details>` : ""}
            </span>
            ${isOwner && r.status === "active" && remaining > 0 ? `<span class="actions">
              <button class="btn btn-primary btn-sm" data-reservation-consume="${r.id}">Выдать из резерва</button>
              <button class="btn btn-ghost btn-sm" data-reservation-release="${r.id}">Освободить остаток</button>
            </span>` : ""}</div>`;
          }).join("")}
        </details>` : '<p class="muted small">Активных резервов и истории нет.</p>'}
      </div><div class="actions stock-material-actions">
        ${isOwner ? `<button class="btn btn-ok btn-sm" data-move="in:${m.id}">Прямой приход</button><button class="btn btn-ghost btn-sm" data-reserve="${m.id}">Резервировать</button><button class="btn btn-ghost btn-sm" data-inventory-count="${m.id}">Инвентаризация</button><button class="btn btn-ghost btn-sm" data-cost-ledger="${m.id}">Себестоимость</button>` : ""}
        <button class="btn btn-ghost btn-sm" data-move="out:${m.id}">Выдать</button>
        <button class="btn btn-ghost btn-sm" data-move="return:${m.id}">Возврат</button>
        <button class="btn btn-ghost btn-sm" data-m11-history="${m.id}">Выдачи / М-11</button>
      </div></div>`;
    }).join("") : `<div class="card empty"><h3>Материалов пока нет</h3><p>Владелец добавляет материалы. Для закупки сначала создайте материал в справочнике объекта.</p></div>`}
    <section class="card stock-transfer-panel">
      <div class="row-between"><h3>Перемещения между объектами</h3>
        ${isOwner && !data.project.archived_at && mats.length && companyProjects.some(p => p.id !== pid)
          ? '<button class="btn btn-primary btn-sm" id="stock-transfer-add">Переместить материал</button>' : ""}
      </div>
      ${transfers.length ? transfers.map(t => `<div class="stock-transfer-row">
        <div><b>№${t.id} · ${esc(t.name_snapshot)}</b> ${t.status === "in_transit" ? badge("В пути", "b-part") : badge("Получено", "b-ok")}
          <div class="muted small">${esc(t.source_project_name)} → ${esc(t.destination_project_name)} · ${qty(t.qty_milli)} ${esc(t.unit_snapshot)}</div>
          <div class="muted small">${esc(t.comment || "Без комментария")} · ${fmtDate(t.created_at)} · оценка ${money(t.total_cost_kop || 0)}</div>
          ${t.history && t.history.length ? `<details><summary>История перемещения (${t.history.length})</summary>
            ${t.history.map(h => `<div class="muted small">${h.event === "dispatched" ? "Отправлено" : h.event === "received" ? "Получено" : esc(h.event)} · ${fmtDate(h.created_at)} · ${esc(h.actor_name || "Пользователь")} · ${esc(h.details || "")}</div>`).join("")}
          </details>` : ""}
        </div>
        ${isOwner && t.status === "in_transit" && t.destination_project_id === pid && !data.project.archived_at
          ? `<button class="btn btn-ok btn-sm" data-transfer-receive="${t.id}">Подтвердить получение</button>` : ""}
      </div>`).join("") : '<p class="muted small">Перемещений по этому объекту пока нет.</p>'}
      <p class="muted small">При отправке материал вычитается из доступного остатка отправителя. На объекте-получателе он появится только после подтверждения получения.</p>
    </section>
    ${isOwner ? `<div class="row-between"><h3>Поставщики</h3><button class="btn btn-primary btn-sm" id="supplier-add-btn">Добавить поставщика</button></div><div class="card">
      ${suppliers.length ? suppliers.map(s => `<div class="doc-line"><span><b>${esc(s.name)}</b> ${s.is_active ? "" : '<span class="badge">Неактивен</span>'}<span class="muted small"> · заказов: ${s.order_count || 0} · закуплено на ${money(s.received_value_kop || 0)}</span>
        <span class="muted small">${esc(s.inn || "")}${s.phone ? " · " + esc(s.phone) : ""}</span></span>
        <span class="actions"><button class="btn btn-ghost btn-sm" data-supplier-edit="${s.id}">Изменить</button><button class="btn btn-ghost btn-sm" data-supplier-history="${s.id}">История цен</button></span></div>`).join("") : '<p class="muted small">Поставщиков пока нет. Добавьте справочник или оформите первый заказ.</p>'}
    </div>` : ""}
    ${isOwner ? `<details class="card procurement-price-trends">
      <summary><b>Динамика цен и резкое подорожание</b></summary>
      <p class="muted small">Средневзвешенная цена по фактическим приёмкам, с распределённой доставкой. Сравнение ведётся отдельно по материалу, единице измерения и поставщику.</p>
      ${priceTrends.alerts.length ? `<div class="card" style="margin:8px 0">
        <b>Требуют проверки (${priceTrends.alerts.length})</b>
        ${priceTrends.alerts.slice(0, 20).map(x => `<div class="doc-line">
          <span><b>${esc(x.material_name)}</b> · ${esc(x.material_unit)}<div class="muted small">${esc(x.supplier_name)} · ${esc(x.from_month)} → ${esc(x.month)}</div></span>
          <span><b>+${(x.increase_basis_points / 100).toFixed(2)}%</b><div class="muted small">${money(x.previous_price_kop)} → ${money(x.current_price_kop)} / ед.</div></span>
        </div>`).join("")}
      </div>` : '<p class="muted small">Подтверждённых сигналов резкого подорожания пока нет.</p>'}
      ${priceTrends.series.length ? priceTrends.series.slice(0, 80).map(x => `<div class="doc-line">
        <div><b>${esc(x.material_name)}</b><div class="muted small">${esc(x.material_unit)} · ${esc(x.supplier_name)}</div>
          <div class="muted small">${x.months.map(m => `${esc(m.month)}: ${money(m.average_landed_price_kop)}`).join(" → ")}</div>
        </div>
        <div class="muted small">${x.months.reduce((n, m) => n + m.receipt_count, 0)} приёмок</div>
      </div>`).join("") : '<p class="muted small">История появится после первых приёмок закупок.</p>'}
      ${priceTrends.series.length > 80 ? '<p class="muted small">Показаны первые 80 групп материалов и поставщиков; расчёт трендов учитывает всю историю приёмок.</p>' : ""}
      <p class="muted small">Сигнал: рост от 20% к предыдущему календарному месяцу при наличии не менее двух приёмок в каждом из сравниваемых месяцев. Это повод проверить документы и условия поставки, а не автоматическое заключение о завышении цены.</p>
    </details>` : ""}
    ${isOwner ? `<details class="card procurement-analytics">
      <summary><b>Сравнение закупочных цен</b></summary>
      <p class="muted small">Средняя цена поставщика и фактическая цена материала с учётом распределённой доставки. Данные сгруппированы по материалу и поставщику.</p>
      ${analytics.length ? analytics.slice(0, 100).map(x => `<div class="doc-line">
        <div><b>${esc(x.material_name)}</b><div class="muted small">${esc(x.supplier_name)} · принято ${qty(x.qty_milli)} ${esc(x.material_unit)} · приёмок: ${x.receipt_count}</div></div>
        <div><b>${money(x.average_landed_price_kop)} / ед.</b><div class="muted small">Без доставки: ${money(x.average_supplier_price_kop)} · последняя: ${money(x.last_landed_price_kop)}</div>
          ${x.planned_average_price_kop != null ? `<div class="muted small">План: ${money(x.planned_average_price_kop)} / ед. · отклонение от плана: ${money(x.variance_kop)} (${(x.variance_basis_points / 100).toFixed(2)}%)</div>` : `<div class="muted small">Плановая цена не зафиксирована</div>`}
        </div>
      </div>`).join("") : '<p class="muted small">Аналитика появится после первых приёмок закупок.</p>'}
      ${analytics.length > 100 || analyticsTruncated ? '<p class="muted small">Показаны первые 100 сравнений по последним 1 000 приёмкам.</p>' : ""}
    </details>` : ""}
    <div class="row-between procurement-requests-heading">
      <h3>Заявки и закупки</h3>
      ${requests.length ? `<label class="purchase-request-filter">Показать
        <select id="purchase-request-filter">
          <option value="all">Все заявки</option>
          <option value="active">Активные</option>
          <option value="closed">Завершённые</option>
        </select>
      </label>` : ""}
    </div>
    ${requests.length ? requests.map(r => `
      <div class="card procurement-request-card" data-purchase-status="${esc(r.status)}">
        <div class="row-between">
          <b>Заявка №${r.id}</b><span class="badge">${esc(statusLabels[r.status] || r.status)}</span>
        </div>
        <div class="muted small">Автор: ${esc(r.requested_by_name || "")} · требуется к ${esc(r.need_by)}</div>
        ${purchaseRequestProgressMarkup(r.lines)}
        ${r.comment ? `<p class="small">${esc(r.comment)}</p>` : ""}
        ${r.decision_comment ? `<p class="small muted">Решение: ${esc(r.decision_comment)}</p>` : ""}
        ${r.supplier ? `<p class="small muted">Поставщик: ${esc(r.supplier)} · заказ №${esc(r.order_number)} · поставка: ${esc(r.expected_delivery || "не указана")}</p>` : ""}
        ${purchaseHistoryMarkup(r.history)}
        ${purchaseDocumentsMarkup(r.documents)}
        ${purchaseDeliveriesMarkup(r.deliveries, isOwner)}
        <div class="actions">
          ${isOwner ? `<button class="btn btn-ghost btn-sm" data-purchase-files="${r.id}">Накладные и документы (${(r.documents || []).length})</button>` : ""}
          ${isOwner && r.status === "pending" ? `<button class="btn btn-ok btn-sm" data-purchase-approve="${r.id}">Согласовать</button><button class="btn btn-ghost btn-sm" data-purchase-reject="${r.id}">Отклонить</button>` : ""}
          ${isOwner && r.status === "approved" ? `<button class="btn btn-primary btn-sm" data-purchase-order="${r.id}">Оформить заказ</button>` : ""}
          ${isOwner && ["ordered","partially_received"].includes(r.status) ? r.lines.filter(line => line.received_milli < line.qty_milli).map(line => `<button class="btn btn-ok btn-sm" data-purchase-receive="${r.id}:${line.id}">Принять: ${esc(line.name_snapshot)}</button>`).join("") : ""}
        </div>
      </div>`).join("")
      : `<div class="card empty"><p>Заявок на закупку пока нет.</p></div>`}
    <p class="muted small hidden" id="purchase-request-filter-empty" role="status" aria-live="polite">В выбранном фильтре заявок нет.</p>
    `;
  const purchaseRequestFilter = body.querySelector("#purchase-request-filter");
  if (purchaseRequestFilter) purchaseRequestFilter.onchange = () => {
    const filter = purchaseRequestFilter.value;
    let visible = 0;
    body.querySelectorAll(".procurement-request-card").forEach(card => {
      const closed = ["received", "rejected"].includes(card.dataset.purchaseStatus);
      const show = filter === "all" || (filter === "closed" ? closed : !closed);
      card.classList.toggle("hidden", !show);
      if (show) visible += 1;
    });
    body.querySelector("#purchase-request-filter-empty")?.classList.toggle("hidden", visible > 0);
  };
  const addBtn = document.getElementById("mat-btn");
  if (addBtn) addBtn.onclick = () => openMaterialModal(data);
  document.getElementById("purchase-request-btn").onclick = () =>
    openPurchaseRequestModal(data, mats, () => isOwner ? renderProject(pid) : renderForeman());
  body.querySelectorAll("[data-reserve]").forEach(b => b.onclick = () => {
    const mat = mats.find(x => x.id === Number(b.dataset.reserve));
    if (mat) openStockReservationModal(data, mat);
  });
  body.querySelectorAll("[data-reservation-release]").forEach(b => b.onclick = async () => {
    const id = Number(b.dataset.reservationRelease);
    if (!id || !confirm("Освободить неиспользованный остаток резерва? Уже выданный материал останется в истории выдачи.")) return;
    busy(b, true);
    try {
      await api(`/api/stock-reservations/${id}/release`, { method: "POST", body: {} });
      toast("Резерв освобождён"); await renderProject(pid);
    } catch (err) { busy(b, false); toast(err.message, "error"); }
  });
  body.querySelectorAll("[data-reservation-consume]").forEach(b => b.onclick = async () => {
    const id = Number(b.dataset.reservationConsume);
    const reservation = mats.flatMap(material =>
      (reservationsByMaterial[material.id]?.reservations || []).map(row => ({ ...row, material })))
      .find(row => Number(row.id) === id);
    if (reservation) await openStockReservationConsumeModal(data, reservation.material, reservation);
  });
  body.querySelectorAll("[data-inventory-count]").forEach(b => b.onclick = async () => {
    const mat = mats.find(x => x.id === Number(b.dataset.inventoryCount));
    if (mat) await openInventoryAdjustmentModal(data, mat);
  });
  body.querySelectorAll("[data-cost-ledger]").forEach(b => b.onclick = async () => {
    const mat = mats.find(x => x.id === Number(b.dataset.costLedger));
    if (mat) await openStockCostLedgerModal(data, mat);
  });
  body.querySelectorAll("[data-move]").forEach(b => b.onclick = async () => {
    const [type, mid] = b.dataset.move.split(":");
    const mat = mats.find(x => x.id === Number(mid));
    await openStockMoveModal(data, mat, type);
  });
  body.querySelectorAll("[data-m11-history]").forEach(b => b.onclick = async () => {
    const mat = mats.find(x => x.id === Number(b.dataset.m11History));
    if (mat) await openStockM11HistoryModal(data, mat);
  });
  const transferAdd = document.getElementById("stock-transfer-add");
  if (transferAdd) transferAdd.onclick = () => openStockTransferModal(data, mats, companyProjects);
  body.querySelectorAll("[data-transfer-receive]").forEach(b => b.onclick = async () => {
    const id = Number(b.dataset.transferReceive);
    if (!id || !confirm("Подтвердить фактическое получение материала на объект?")) return;
    busy(b, true);
    try {
      await api(`/api/stock-transfers/${id}/receive`, { method: "POST", body: {} });
      toast("Получение подтверждено"); await renderProject(pid);
    } catch (err) { busy(b, false); toast(err.message, "error"); }
  });
  body.querySelectorAll("[data-purchase-approve]").forEach(b => b.onclick = () => {
    const request = requests.find(r => r.id === Number(b.dataset.purchaseApprove));
    if (request) openPurchaseApproveModal(pid, request, mats);
  });
  body.querySelectorAll("[data-purchase-reject]").forEach(b => b.onclick = () => openPurchaseRejectModal(pid, b.dataset.purchaseReject));
  body.querySelectorAll("[data-purchase-order]").forEach(b => b.onclick = () => openPurchaseOrderModal(pid, b.dataset.purchaseOrder, suppliers));
  body.querySelectorAll("[data-supplier-history]").forEach(b => b.onclick = () => openSupplierPriceHistory(b.dataset.supplierHistory));
  const supplierAdd = document.getElementById("supplier-add-btn");
  if (supplierAdd) supplierAdd.onclick = () => openSupplierModal(null, pid);
  body.querySelectorAll("[data-supplier-edit]").forEach(b => b.onclick = () => {
    const supplier = suppliers.find(x => x.id === Number(b.dataset.supplierEdit));
    if (supplier) openSupplierModal(supplier, pid);
  });
  body.querySelectorAll("[data-purchase-files]").forEach(b => b.onclick = () => {
    const request = requests.find(r => r.id === Number(b.dataset.purchaseFiles));
    if (request) openPurchaseDocumentsModal(pid, request);
  });
  body.querySelectorAll("[data-delivery-allocate]").forEach(b => b.onclick = () => {
    const delivery = requests.flatMap(r => r.deliveries || []).find(d => d.id === Number(b.dataset.deliveryAllocate));
    if (delivery) openPurchaseDeliveryModal(pid, delivery);
  });
  body.querySelectorAll("[data-purchase-receive]").forEach(b => b.onclick = () => {
    const [requestId, lineId] = b.dataset.purchaseReceive.split(":");
    const request = requests.find(r => r.id === Number(requestId));
    const line = request?.lines.find(item => item.id === Number(lineId));
    if (request && line) openPurchaseReceiveModal(pid, request, line);
  });
}



function purchaseDeliveriesMarkup(deliveries = [], isOwner = false) {
  if (!deliveries.length) return "";
  return `<div class="purchase-deliveries small"><b>Поставки и доставка</b>
    ${deliveries.map(d => `<div class="doc-line"><span>${esc(d.delivery_ref)} · приёмок: ${d.receipt_count}
      ${d.status === "allocated" ? ` · транспорт: ${money(d.transport_cost_kop)} распределён` : " · ожидает распределения"}</span>
      ${isOwner && d.status === "open" ? `<button class="btn btn-ghost btn-sm" data-delivery-allocate="${d.id}">Распределить доставку</button>` : ""}</div>`).join("")}
  </div>`;
}

async function openPurchaseDeliveryModal(pid, delivery) {
  const m = openModal(`
    <h2>Транспортные расходы</h2>
    <p class="muted small">Доставка «${esc(delivery.delivery_ref)}», принятых позиций: ${delivery.receipt_count}.</p>
    <p>Укажите общую стоимость перевозки. Сумма будет распределена между всеми приёмками этой доставки пропорционально стоимости материалов. Остаток округления распределяется до копейки. После подтверждения изменить сумму или добавить приёмки в эту доставку нельзя.</p>
    <div id="delivery-cost-error"></div>
    <form id="delivery-cost-form">
      <label>Общая стоимость доставки, ₽<input name="transport_cost" inputmode="decimal" value="0,00" required></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="delivery-cost-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Распределить по материалам</button></div>
    </form>`);
  m.querySelector("#delivery-cost-cancel").onclick = closeModal;
  const form = m.querySelector("#delivery-cost-form");
  form.onsubmit = async e => {
    e.preventDefault();
    const btn = form.querySelector('button[type="submit"]'); busy(btn, true);
    try {
      await api(`/api/purchase-deliveries/${delivery.id}/allocate`, {
        method: "POST", body: { transport_cost: form.transport_cost.value },
      });
      closeModal(); toast("Транспортные расходы распределены по материалам"); renderProject(pid);
    } catch (err) { busy(btn, false); setBanner(m, err.message); }
  };
}

function purchaseDocumentsMarkup(documents = []) {
  if (!documents.length) return "";
  const labels = { invoice: "Счёт", waybill: "Накладная", act: "Акт", other: "Документ" };
  return `<div class="purchase-documents small">
    <b>Документы поставки</b>
    ${documents.map(d => `<div class="doc-line"><span>${labels[d.doc_type] || "Документ"}: ${esc(d.name)}</span>
      <a href="/api/files/${d.file_id}" target="_blank" rel="noopener">Открыть</a></div>`).join("")}
  </div>`;
}

async function openPurchaseDocumentsModal(pid, request) {
  const labels = { invoice: "Счёт", waybill: "Накладная", act: "Акт", other: "Другой документ" };
  const m = openModal(`
    <h2>Документы поставки №${request.id}</h2>
    <p class="muted small">PDF, JPG, PNG или WebP, до 25 МБ. Документ сохраняется в истории закупки и не удаляется отдельно.</p>
    <div id="purchase-doc-error"></div>
    ${purchaseDocumentsMarkup(request.documents)}
    <form id="purchase-doc-form">
      <label>Тип документа<select name="doc_type">
        <option value="waybill">Накладная</option><option value="invoice">Счёт</option>
        <option value="act">Акт</option><option value="other">Другой документ</option>
      </select></label>
      <label>Файл<input name="file" type="file" accept=".pdf,.jpg,.jpeg,.png,.webp" required></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="purchase-doc-cancel">Закрыть</button>
        <button type="submit" class="btn btn-primary">Прикрепить</button></div>
    </form>`);
  m.querySelector("#purchase-doc-cancel").onclick = closeModal;
  const form = m.querySelector("#purchase-doc-form");
  form.onsubmit = async e => {
    e.preventDefault();
    const file = form.file.files[0];
    if (!file) return;
    if (file.size > 25 * 1024 * 1024) { setBanner(m, "Файл больше 25 МБ."); return; }
    const btn = form.querySelector('button[type="submit"]'); busy(btn, true, "Загружаем…");
    try {
      const content_b64 = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result).split(",")[1]);
        reader.onerror = () => reject(new Error("Не удалось прочитать файл"));
        reader.readAsDataURL(file);
      });
      await api(`/api/purchase-requests/${request.id}/files`, { method: "POST", body: {
        filename: file.name, doc_type: form.doc_type.value, content_b64,
      }});
      closeModal(); toast("Документ прикреплён к закупке"); renderProject(pid);
    } catch (err) { busy(btn, false); setBanner(m, err.message + " Можно повторить загрузку."); }
  };
}

function addPurchaseLineEditorRow(container, mats, materialId = "", qtyValue = "") {
  const row = document.createElement("div");
  row.className = "card purchase-line-editor";
  row.innerHTML = `
    <label>Материал<select name="material_id" required>
      ${mats.map(x => `<option value="${x.id}" ${Number(materialId) === x.id ? "selected" : ""}>${esc(x.name)} — ${esc(x.unit)}</option>`).join("")}
    </select></label>
    <label>Количество<input name="qty" inputmode="decimal" required placeholder="например, 25" value="${esc(qtyValue)}"></label>
    <button type="button" class="btn btn-ghost btn-sm" data-remove-purchase-line>Убрать позицию</button>`;
  row.querySelector("[data-remove-purchase-line]").onclick = () => {
    row.remove();
    syncPurchaseLineEditor(container);
  };
  container.appendChild(row);
  syncPurchaseLineEditor(container);
}

function syncPurchaseLineEditor(container) {
  const rows = [...container.querySelectorAll(".purchase-line-editor")];
  rows.forEach(row => {
    row.querySelector("[data-remove-purchase-line]").disabled = rows.length <= 1;
  });
}

function collectPurchaseLineEditor(container) {
  return [...container.querySelectorAll(".purchase-line-editor")].map(row => ({
    material_id: Number(row.querySelector('[name="material_id"]').value),
    qty: row.querySelector('[name="qty"]').value,
  }));
}



function openSupplierModal(supplier, pid) {
  const editing = Boolean(supplier);
  const m = openModal(`
    <h2>${editing ? "Карточка поставщика" : "Новый поставщик"}</h2>
    <div id="supplier-form-error"></div>
    <form id="supplier-form">
      <label>Наименование<input name="name" required maxlength="200" value="${esc(supplier?.name || "")}"></label>
      <label>ИНН<input name="inn" inputmode="numeric" maxlength="12" value="${esc(supplier?.inn || "")}"></label>
      <label>Контактное лицо<input name="contact_name" maxlength="160" value="${esc(supplier?.contact_name || "")}"></label>
      <label>Телефон<input name="phone" maxlength="40" value="${esc(supplier?.phone || "")}"></label>
      <label>Электронная почта<input name="email" type="email" maxlength="160" value="${esc(supplier?.email || "")}"></label>
      <label>Примечание<textarea name="note" rows="2" maxlength="1000">${esc(supplier?.note || "")}</textarea></label>
      ${editing ? `<label class="check-row"><input type="checkbox" name="is_active" ${supplier.is_active ? "checked" : ""}> Активный поставщик</label>` : ""}
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="supplier-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Сохранить</button></div>
    </form>`);
  m.querySelector("#supplier-cancel").onclick = closeModal;
  const form = m.querySelector("#supplier-form");
  form.onsubmit = async e => {
    e.preventDefault();
    const btn = form.querySelector('button[type="submit"]'); busy(btn, true);
    const body = {
      name: form.name.value, inn: form.inn.value, contact_name: form.contact_name.value,
      phone: form.phone.value, email: form.email.value, note: form.note.value,
    };
    if (editing) body.is_active = form.is_active.checked;
    try {
      await api(editing ? `/api/suppliers/${supplier.id}` : "/api/suppliers",
        { method: editing ? "PATCH" : "POST", body });
      closeModal(); toast(editing ? "Карточка поставщика обновлена" : "Поставщик добавлен");
      renderProject(pid);
    } catch (err) { busy(btn, false); setBanner(m, err.message); }
  };
}

async function openSupplierPriceHistory(supplierId) {
  try {
    const data = await api(`/api/suppliers/${supplierId}/price-history`);
    const rows = data.prices || [];
    const m = openModal(`
      <h2>История цен: ${esc(data.supplier.name)}</h2>
      <p class="muted small">Фактические цены по приёмкам. Показаны последние 200 записей.</p>
      ${rows.length ? rows.map(x => `<div class="doc-line"><div><b>${esc(x.material_name)}</b>
        <div class="muted small">${esc(x.project_name)} · заказ №${esc(x.order_number)} · ${esc(x.created_at)}</div>
        <div class="muted small">Принято: ${qty(x.qty_milli)} ${esc(x.material_unit)}</div></div>
        <div><b>${money(x.price_kop)} / ед.</b>${x.transport_cost_kop ? `<div class="muted small">С доставкой: ${money(x.landed_price_kop)} / ед. (доставка ${money(x.transport_cost_kop)} за приёмку)</div>` : ""}</div></div>`).join("") : '<div class="card empty">Приёмок от этого поставщика пока нет.</div>'}
      <div class="modal-actions"><button type="button" class="btn btn-primary" id="supplier-history-close">Закрыть</button></div>`);
    m.querySelector("#supplier-history-close").onclick = closeModal;
  } catch (err) { toast(err.message, "error"); }
}

function openPurchaseRequestModal(data, mats, onSuccess = () => renderProject(data.project.id)) {
  const requestId = (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2));
  if (!mats.length) { toast("Сначала добавьте материал на вкладке «Склад»", "error"); return; }
  const m = openModal(`
    <h2>Заявка на закупку</h2>
    <p class="muted small">Добавьте все необходимые материалы в одну заявку. Владелец сможет согласовать или скорректировать количества.</p>
    <div id="purchase-request-error"></div>
    <form id="purchase-request-form">
      <div id="purchase-request-lines"></div>
      <button type="button" class="btn btn-ghost btn-sm" id="purchase-request-add-line">+ Добавить материал</button>
      <label>Требуется к дате<input name="need_by" type="date" required></label>
      <label>Комментарий<input name="comment" maxlength="1000" placeholder="Для каких работ нужны материалы"></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="purchase-request-cancel">Отмена</button>
      <button type="submit" class="btn btn-primary">Отправить владельцу</button></div>
    </form>`);
  m.querySelector("#purchase-request-cancel").onclick = closeModal;
  const form = m.querySelector("#purchase-request-form");
  const lines = m.querySelector("#purchase-request-lines");
  addPurchaseLineEditorRow(lines, mats, mats[0].id, "");
  m.querySelector("#purchase-request-add-line").onclick = () => {
    if (lines.querySelectorAll(".purchase-line-editor").length >= 50) {
      toast("В одной заявке может быть не более 50 позиций", "error"); return;
    }
    addPurchaseLineEditorRow(lines, mats, mats[0].id, "");
  };
  form.onsubmit = async e => {
    e.preventDefault();
    const btn = form.querySelector("button[type=submit]"); busy(btn, true);
    try {
      await api(`/api/projects/${data.project.id}/purchase-requests`, { method: "POST", body: {
        request_id: requestId, need_by: form.need_by.value, comment: form.comment.value,
        items: collectPurchaseLineEditor(lines),
      }});
      closeModal(); toast("Заявка отправлена на согласование"); onSuccess();
    } catch (err) { busy(btn, false); setBanner(m, err.message + " Поля сохранены."); }
  };
}

function openPurchaseApproveModal(pid, request, mats) {
  const m = openModal(`
    <h2>Согласование заявки №${request.id}</h2>
    <p class="muted small">Проверьте состав и количества. При необходимости измените позиции или добавьте материал до подтверждения заказа.</p>
    <div id="purchase-approve-error"></div>
    <form id="purchase-approve-form">
      <div id="purchase-approve-lines"></div>
      <button type="button" class="btn btn-ghost btn-sm" id="purchase-approve-add-line">+ Добавить материал</button>
      <label>Новая дата необходимости<input name="need_by" type="date" required value="${esc(request.need_by)}"></label>
      <label>Комментарий к заявке<textarea name="request_comment" rows="2" maxlength="1000">${esc(request.comment || "")}</textarea></label>
      <label>Комментарий решения (необязательно)<textarea name="decision_comment" rows="2" maxlength="1000"></textarea></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="purchase-approve-cancel">Отмена</button>
      <button type="submit" class="btn btn-primary">Согласовать заявку</button></div>
    </form>`);
  m.querySelector("#purchase-approve-cancel").onclick = closeModal;
  const form = m.querySelector("#purchase-approve-form");
  const lines = m.querySelector("#purchase-approve-lines");
  request.lines.forEach(line => addPurchaseLineEditorRow(lines, mats, line.material_id, qty(line.qty_milli)));
  m.querySelector("#purchase-approve-add-line").onclick = () => {
    if (lines.querySelectorAll(".purchase-line-editor").length >= 50) {
      toast("В одной заявке может быть не более 50 позиций", "error"); return;
    }
    addPurchaseLineEditorRow(lines, mats, mats[0].id, "");
  };
  form.onsubmit = async e => {
    e.preventDefault();
    const btn = form.querySelector("button[type=submit]"); busy(btn, true);
    try {
      await api(`/api/purchase-requests/${request.id}/decision`, { method: "POST", body: {
        action: "approve", comment: form.decision_comment.value,
        need_by: form.need_by.value, request_comment: form.request_comment.value,
        items: collectPurchaseLineEditor(lines),
      }});
      closeModal(); toast("Заявка согласована"); renderProject(pid);
    } catch (err) { busy(btn, false); setBanner(m, err.message + " Изменения сохранены в форме."); }
  };
}

function openPurchaseRejectModal(pid, requestId) {
  const m = openModal(`
    <h2>Отклонить заявку №${requestId}</h2><div id="purchase-reject-error"></div>
    <form id="purchase-reject-form">
      <label>Причина отклонения<textarea name="comment" required maxlength="1000"></textarea></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="purchase-reject-cancel">Отмена</button>
      <button type="submit" class="btn btn-primary">Отклонить заявку</button></div>
    </form>`);
  m.querySelector("#purchase-reject-cancel").onclick = closeModal;
  const form = m.querySelector("#purchase-reject-form");
  form.onsubmit = async e => {
    e.preventDefault(); const btn = form.querySelector("button[type=submit]"); busy(btn, true);
    try {
      await api(`/api/purchase-requests/${requestId}/decision`, { method: "POST", body: { action: "reject", comment: form.comment.value } });
      closeModal(); toast("Заявка отклонена"); renderProject(pid);
    } catch (err) { busy(btn, false); setBanner(m, err.message); }
  };
}

async function openPurchaseOrderModal(pid, requestId, suppliers = []) {
  const m = openModal(`
    <h2>Оформление заказа №${requestId}</h2><div id="purchase-order-error"></div>
    <form id="purchase-order-form">
      <label>Поставщик<input name="supplier" required maxlength="200" list="purchase-supplier-options" autocomplete="off">
        <datalist id="purchase-supplier-options">${suppliers.filter(s => s.is_active).map(s => `<option value="${esc(s.name)}">`).join("")}</datalist>
      </label>
      <label>Номер заказа / накладной<input name="order_number" required maxlength="100"></label>
      <label>Ожидаемая дата поставки<input name="expected_delivery" type="date"></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="purchase-order-cancel">Отмена</button>
      <button type="submit" class="btn btn-primary">Сохранить заказ</button></div>
    </form>`);
  m.querySelector("#purchase-order-cancel").onclick = closeModal;
  const form = m.querySelector("#purchase-order-form");
  form.onsubmit = async e => {
    e.preventDefault(); const btn = form.querySelector("button[type=submit]"); busy(btn, true);
    try {
      await api(`/api/purchase-requests/${requestId}/order`, { method: "PATCH", body: {
        supplier: form.supplier.value, order_number: form.order_number.value,
        expected_delivery: form.expected_delivery.value || undefined,
      }});
      closeModal(); toast("Заказ сохранён"); renderProject(pid);
    } catch (err) { busy(btn, false); setBanner(m, err.message); }
  };
}

function openPurchaseReceiveModal(pid, request, line) {
  const requestIdempotency = (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2));
  const requested = Math.max(0, Number(line.qty_milli) || 0);
  const received = Math.max(0, Number(line.received_milli) || 0);
  const remaining = Math.max(0, requested - received);
  const openDelivery = [...(request.deliveries || [])].reverse().find(delivery => delivery.status === "open");
  const deliveryRef = openDelivery ? openDelivery.delivery_ref : "";
  const m = openModal(`
    <h2>Приёмка поставки</h2>
    <div class="purchase-receive-context">
      <b>${esc(line.name_snapshot)}</b>
      <span>Заказано: ${qty(requested)} ${esc(line.unit_snapshot)} · принято: ${qty(received)} ${esc(line.unit_snapshot)}</span>
      <span>Остаток к приёмке: <b>${qty(remaining)} ${esc(line.unit_snapshot)}</b></span>
    </div>
    <p class="muted small">Фактическое количество и закупочная цена будут записаны в журнал склада. По умолчанию подставлен остаток позиции; для частичной приёмки измените количество.</p>
    <div id="purchase-receive-error"></div>
    <form id="purchase-receive-form">
      <label>Фактически принято, ${esc(line.unit_snapshot)}<input name="qty" inputmode="decimal" value="${esc(qty(remaining))}" required></label>
      <label>Фактическая цена за единицу, ₽<input name="price" inputmode="decimal" required></label>
      <label>Номер физической доставки (необязательно)<input name="delivery_ref" maxlength="100" placeholder="Например, ТТН-154" value="${esc(deliveryRef)}">
        <span class="muted small">Для одной машины используйте одинаковый номер. Открытая доставка заявки подставляется автоматически; для новой очистите поле. Пустое значение создаст отдельную доставку.</span></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="purchase-receive-cancel">Отмена</button>
      <button type="submit" class="btn btn-primary">Оприходовать на склад</button></div>
    </form>`);
  m.querySelector("#purchase-receive-cancel").onclick = closeModal;
  const form = m.querySelector("#purchase-receive-form");
  form.onsubmit = async e => {
    e.preventDefault(); const btn = form.querySelector("button[type=submit]"); busy(btn, true);
    try {
      await api(`/api/purchase-requests/${request.id}/receive`, { method: "POST", body: {
        line_id: Number(line.id), qty: form.qty.value, price: form.price.value,
        request_id: requestIdempotency, delivery_ref: form.delivery_ref.value,
      }});
      closeModal(); toast("Поставка принята и оприходована"); renderProject(pid);
    } catch (err) { busy(btn, false); setBanner(m, err.message + " Поля сохранены."); }
  };
}

function openMaterialModal(data) {
  const m = openModal(`
    <h2>Новый материал объекта</h2><div id="mat-err"></div>
    <form id="mat-form">
      <label>Наименование<input name="name" placeholder="например, Цемент М400" required></label>
      <label>Единица<input name="unit" value="шт"></label>
      <label>Минимальный остаток (необязательно)<input name="min_qty" inputmode="decimal" placeholder="например, 5"></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="mat-cancel">Отмена</button>
      <button type="submit" class="btn btn-primary">Добавить</button></div>
    </form>`);
  m.querySelector("#mat-cancel").onclick = closeModal;
  const f = m.querySelector("#mat-form");
  f.onsubmit = async e => {
    e.preventDefault();
    const btn = f.querySelector("button[type=submit]"); busy(btn, true);
    try {
      await api(`/api/projects/${data.project.id}/materials`, { method: "POST", body: {
        name: f.name.value, unit: f.unit.value, min_qty: f.min_qty.value || undefined } });
      closeModal(); toast("Материал добавлен"); renderProject(data.project.id);
    } catch (err) { busy(btn, false); setBanner(m, err.message + " Поля сохранены."); }
  };
}

async function openStockTransferModal(data, materials, projects) {
  const pid = data.project.id;
  const destinations = projects.filter(p => p.id !== pid && !p.archived_at);
  if (!materials.length || !destinations.length) {
    toast("Для перемещения нужны материал и другой активный объект", "error"); return;
  }
  const requestId = (crypto.randomUUID ? crypto.randomUUID() :
    String(Date.now()) + Math.random().toString(16).slice(2)).replace(/[^A-Za-z0-9_-]/g, "").slice(0, 64);
  const m = openModal(`
    <h2>Перемещение материала</h2>
    <p class="muted small">Материал будет списан из свободного остатка объекта-отправителя. На получателе он появится после отдельного подтверждения.</p>
    <div id="stock-transfer-error"></div>
    <form id="stock-transfer-form">
      <label>Объект-получатель<select name="destination_project_id" required>
        ${destinations.map(p => `<option value="${p.id}">${esc(p.name)}</option>`).join("")}
      </select></label>
      <label>Материал<select name="material_id" required>
        ${materials.map(mat => `<option value="${mat.id}" data-available="${mat.available_milli ?? mat.balance_milli}">${esc(mat.name)} · свободно ${qty(mat.available_milli ?? mat.balance_milli)} ${esc(mat.unit)}</option>`).join("")}
      </select></label>
      <label>Количество<input name="qty" inputmode="decimal" required></label>
      <label>Комментарий<input name="comment" maxlength="500" placeholder="Например, переброска на соседний объект"></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="stock-transfer-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Отправить</button></div>
    </form>`);
  m.querySelector("#stock-transfer-cancel").onclick = closeModal;
  const form = m.querySelector("#stock-transfer-form");
  form.onsubmit = async e => {
    e.preventDefault();
    const btn = form.querySelector('button[type="submit"]'); busy(btn, true);
    try {
      await api(`/api/projects/${pid}/stock-transfers`, { method: "POST", body: {
        destination_project_id: Number(form.destination_project_id.value),
        material_id: Number(form.material_id.value), qty: form.qty.value,
        comment: form.comment.value, request_id: requestId,
      }});
      closeModal(); toast("Материал отправлен. Ожидается подтверждение получателя."); await renderProject(pid);
    } catch (err) { busy(btn, false); setBanner(m, err.message + " Поля сохранены; повторная отправка использует тот же ключ."); }
  };
}

async function openStockReservationConsumeModal(data, mat, reservation) {
  if (!state.me || state.me.role !== "owner" || reservation.status !== "active") return;
  const pid = data.project.id;
  const remaining = Math.max(0, Number(reservation.qty_milli || 0) - Number(reservation.consumed_milli || 0));
  if (!remaining) return;
  let membersData;
  try {
    membersData = await api(`/api/projects/${pid}/members`);
  } catch (err) {
    toast(err.message, "error");
    return;
  }
  const recipients = [{ id: Number(state.me.id), name: (state.me.name || "Владелец") + " — себе" }];
  (membersData.members || []).filter(member => member.is_active).forEach(member => {
    const id = Number(member.user_id);
    if (id && !recipients.some(recipient => recipient.id === id))
      recipients.push({ id, name: member.name + " — прораб" });
  });
  const task = (data.tasks || []).find(item => Number(item.id) === Number(reservation.task_id));
  const taskLabel = task
    ? task.item_name + (task.assignee_name ? " · " + task.assignee_name : "")
    : reservation.task_id ? "Задача №" + reservation.task_id : "Не привязана";
  const requestId = (crypto.randomUUID ? crypto.randomUUID() :
    String(Date.now()) + Math.random().toString(16).slice(2)).replace(/[^A-Za-z0-9_-]/g, "").slice(0, 64);
  const m = openModal(`
    <h2>Выдача из резерва</h2>
    <p><b>${esc(mat.name)}</b> · резерв №${reservation.id}</p>
    <p class="muted small">Выдано ранее: <b>${qty(reservation.consumed_milli || 0)} ${esc(mat.unit)}</b> · доступно в резерве: <b>${qty(remaining)} ${esc(mat.unit)}</b></p>
    <p class="muted small">Задача: ${esc(taskLabel)}</p>
    <div id="consume-reservation-error"></div>
    <form id="consume-reservation-form">
      <label>Количество, ${esc(mat.unit)}
        <input name="qty" type="number" min="0.001" max="${(remaining / 1000).toFixed(3)}" step="0.001" inputmode="decimal" required>
      </label>
      <label>Кому выдаём
        <select name="issued_to_user_id" required>
          ${recipients.map(recipient => `<option value="${recipient.id}">${esc(recipient.name)}</option>`).join("")}
        </select>
      </label>
      <label>Комментарий к выдаче<input name="comment" maxlength="500" placeholder="Например, выдано на монтаж"></label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="consume-reservation-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Подтвердить выдачу</button>
      </div>
    </form>`);
  m.querySelector("#consume-reservation-cancel").onclick = closeModal;
  const form = m.querySelector("#consume-reservation-form");
  form.onsubmit = async e => {
    e.preventDefault();
    const btn = form.querySelector('button[type="submit"]');
    busy(btn, true);
    try {
      await api(`/api/stock-reservations/${reservation.id}/consume`, {
        method: "POST",
        body: {
          qty: form.qty.value,
          issued_to_user_id: Number(form.issued_to_user_id.value),
          comment: form.comment.value,
          request_id: requestId,
        },
      });
      closeModal();
      toast("Выдача из резерва зарегистрирована");
      await renderProject(pid);
    } catch (err) {
      busy(btn, false);
      setBanner(m, err.message + " Поля сохранены; повторная отправка использует тот же ключ.");
    }
  };
}

async function openStockReservationModal(data, mat) {
  const pid = data.project.id;
  const requestId = (crypto.randomUUID ? crypto.randomUUID() :
    String(Date.now()) + Math.random().toString(16).slice(2)).replace(/[^A-Za-z0-9_-]/g, "").slice(0, 64);
  const m = openModal(`
    <h2>Резерв материала</h2>
    <p><b>${esc(mat.name)}</b> · свободно ${qty(mat.available_milli ?? mat.balance_milli)} ${esc(mat.unit)}</p>
    <p class="muted small">Резерв уменьшает свободный остаток. Он не списывает материал и может быть освобождён владельцем.</p>
    <div id="reserve-error"></div>
    <form id="reserve-form">
      <label>Количество, ${esc(mat.unit)}<input name="qty" inputmode="decimal" required></label>
      <label>Связанная задача (необязательно)
        <select name="task_id"><option value="">— без привязки —</option>
          ${(data.tasks || []).map(task => `<option value="${task.id}">${esc(task.item_name)} · ${esc(task.assignee_name || "Прораб")} · срок ${esc(task.due_date)}</option>`).join("")}
        </select>
      </label>
      <label>Назначение / комментарий<input name="comment" maxlength="500" placeholder="Например, для монтажной бригады"></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="reserve-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Создать резерв</button></div>
    </form>`);
  m.querySelector("#reserve-cancel").onclick = closeModal;
  const form = m.querySelector("#reserve-form");
  form.onsubmit = async e => {
    e.preventDefault();
    const btn = form.querySelector('button[type="submit"]'); busy(btn, true);
    try {
      await api(`/api/projects/${pid}/materials/${mat.id}/reservations`, {
        method: "POST", body: {
          qty: form.qty.value, comment: form.comment.value, request_id: requestId,
          task_id: form.task_id.value ? Number(form.task_id.value) : null,
        }
      });
      closeModal(); toast("Материал зарезервирован"); await renderProject(pid);
    } catch (err) { busy(btn, false); setBanner(m, err.message + " Поля сохранены; повторная отправка использует тот же ключ."); }
  };
}

async function openInventoryAdjustmentModal(data, mat) {
  const pid = data.project.id;
  const requestId = (crypto.randomUUID ? crypto.randomUUID() :
    String(Date.now()) + Math.random().toString(16).slice(2)).replace(/[^A-Za-z0-9_-]/g, "").slice(0, 64);
  let history = [];
  try {
    const result = await api(`/api/projects/${pid}/materials/${mat.id}/inventory-adjustments`);
    history = result.adjustments || [];
  } catch (err) {
    toast(err.message, "error");
    return;
  }
  const m = openModal(`
    <h2>Инвентаризация: ${esc(mat.name)}</h2>
    <p>Учётный остаток: <b>${qty(mat.balance_milli)} ${esc(mat.unit)}</b></p>
    <p class="muted small">Укажите фактически пересчитанное количество. Излишек без подтверждённой оценки останется с неизвестной себестоимостью. Оценку за единицу указывайте только при увеличении остатка; недостача списывается по регистру.</p>
    <div id="inventory-adjustment-error"></div>
    <form id="inventory-adjustment-form">
      <label>Фактический остаток, ${esc(mat.unit)}
        <input name="counted_qty" inputmode="decimal" value="${qty(mat.balance_milli)}" required>
      </label>
      <label>Оценка единицы, ₽ <span class="muted small">(необязательно, только для излишка)</span>
        <input name="unit_cost" inputmode="decimal" placeholder="Оставьте пустым, если стоимость неизвестна">
      </label>
      <label>Причина корректировки
        <input name="reason" maxlength="300" required placeholder="Например, пересчёт после инвентаризации">
      </label>
      <label>Комментарий
        <input name="comment" maxlength="500" placeholder="Место хранения, комиссия, акт пересчёта…">
      </label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="inventory-adjustment-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Зафиксировать остаток</button>
      </div>
    </form>
    ${history.length ? `<details class="stock-inventory-history"><summary>Предыдущие корректировки (${history.length})</summary>
      ${history.slice(0, 5).map(row => `<div class="doc-line"><span><b>${row.qty_delta_milli > 0 ? "+" : "−"}${qty(Math.abs(row.qty_delta_milli))} ${esc(mat.unit)}</b> · ${esc(row.reason)}
        <div class="muted small">${fmtDate(row.created_at)} · ${esc(row.actor_name_snapshot || "Пользователь")}${row.comment ? " · " + esc(row.comment) : ""}</div></span></div>`).join("")}
    </details>` : ""}
  `);
  m.querySelector("#inventory-adjustment-cancel").onclick = closeModal;
  const form = m.querySelector("#inventory-adjustment-form");
  const countInput = form.elements.counted_qty;
  const unitCostInput = form.elements.unit_cost;
  const updateUnitCostAvailability = () => {
    const actual = Number(String(countInput.value || "").replace(",", "."));
    const book = Number(mat.balance_milli) / 1000;
    const surplus = Number.isFinite(actual) && actual > book;
    unitCostInput.disabled = !surplus;
    if (!surplus) unitCostInput.value = "";
  };
  countInput.addEventListener("input", updateUnitCostAvailability);
  updateUnitCostAvailability();
  form.onsubmit = async e => {
    e.preventDefault();
    const btn = form.querySelector('button[type="submit"]');
    busy(btn, true);
    try {
      const result = await api(`/api/projects/${pid}/materials/${mat.id}/inventory-adjustments`, {
        method: "POST",
        body: {
          counted_qty: form.counted_qty.value,
          unit_cost: form.unit_cost.value,
          reason: form.reason.value,
          comment: form.comment.value,
          request_id: requestId,
        },
      });
      closeModal();
      toast(`Остаток скорректирован: ${qty(result.balance_milli)} ${mat.unit}`);
      await renderProject(pid);
    } catch (err) {
      busy(btn, false);
      setBanner(m, err.message + " Данные формы сохранены; повторная отправка использует тот же ключ.");
    }
  };
}

async function openStockCostLedgerModal(data, mat) {
  let ledger;
  try {
    ledger = await api(`/api/projects/${data.project.id}/materials/${mat.id}/cost-ledger`);
  } catch (err) {
    toast(err.message, "error");
    return;
  }
  const labels = {
    opening_unknown: "Начальный остаток",
    receipt: "Приход",
    issue: "Выдача",
    return: "Возврат",
    transfer_out: "Перемещение — отправка",
    transfer_in: "Перемещение — приёмка",
    freight_adjustment: "Транспортные расходы",
    inventory_adjustment: "Инвентаризация",
    reversal: "Сторно",
  };
  const sourceLabels = {
    material_opening: "начальный остаток",
    stock_move: "складское движение",
    stock_transfer: "межобъектное перемещение",
    purchase_delivery_allocation: "распределение доставки",
    stock_inventory_adjustment: "инвентаризация",
  };
  const quantity = value => {
    const n = Number(value || 0);
    return n === 0 ? "0" : (n > 0 ? "+" : "−") + qty(Math.abs(n));
  };
  const cost = value => value == null ? "неизвестна" :
    (Number(value) > 0 ? "+" : Number(value) < 0 ? "−" : "") + money(Math.abs(Number(value)));
  const m = openModal(`
    <h2>Стоимостной регистр: ${esc(mat.name)}</h2>
    <div class="stock-cost-ledger-summary">
      <div class="stock-cost-ledger-kpi"><span>Физический остаток</span><b>${qty(ledger.physical_balance_milli)} ${esc(mat.unit)}</b></div>
      <div class="stock-cost-ledger-kpi"><span>Количество в регистре</span><b>${qty(ledger.ledger_balance_milli)} ${esc(mat.unit)}</b></div>
      <div class="stock-cost-ledger-kpi"><span>Известный остаток</span><b>${qty(ledger.known_qty_milli)} ${esc(mat.unit)}</b></div>
      <div class="stock-cost-ledger-kpi"><span>Стоимость известной части</span><b>${money(ledger.known_cost_kop)}</b></div>
      <div class="stock-cost-ledger-kpi"><span>Неоценённое количество</span><b>${qty(ledger.unknown_qty_milli)} ${esc(mat.unit)}</b></div>
      <div class="stock-cost-ledger-kpi"><span>Средняя цена известной части</span><b>${ledger.known_average_price_kop == null ? "—" : money(ledger.known_average_price_kop) + " / ед."}</b></div>
    </div>
    <div class="banner ${ledger.is_reconciled ? "banner-ok" : "banner-warn"}">
      ${ledger.is_reconciled
        ? "Количество сверено с физическим складским балансом."
        : "Расхождение количества: " + quantity(ledger.reconciliation_delta_milli) + " " + esc(mat.unit) + ". Нужна проверка операций."}
    </div>
    ${ledger.unknown_qty_milli > 0
      ? '<p class="muted small">Стоимость показана только для известной части остатка. Неизвестное количество не оценено и не включено в сумму.</p>'
      : '<p class="muted small">Для всего остатка определена себестоимость по событийной модели; это не рыночная стоимость.</p>'}
    <h3>Последние события</h3>
    ${ledger.events.length ? `<div class="stock-cost-ledger-events">
      ${ledger.events.map(event => `<div class="stock-cost-event-row">
        <div><b>${esc(labels[event.event_type] || event.event_type)}</b>
          <div class="muted small">${fmtDate(event.effective_at)} · ${esc(event.actor_name_snapshot || "Пользователь")}</div>
          ${event.comment ? `<div class="muted small">${esc(event.comment)}</div>` : ""}
          <div class="muted small">${esc(event.source_type)} №${event.source_id}</div>
        </div>
        <div class="stock-cost-event-values"><b>${quantity(event.qty_delta_milli)} ${esc(mat.unit)}</b>
          <span>${cost(event.cost_delta_kop)}</span></div>
      </div>`).join("")}
    </div>` : '<p class="muted small">Событий пока нет.</p>'}
    ${ledger.events_truncated ? '<p class="muted small">Показаны последние 200 событий.</p>' : ""}
    <div class="modal-actions"><button type="button" class="btn btn-primary" id="stock-cost-ledger-close">Закрыть</button></div>
  `);
  m.querySelector("#stock-cost-ledger-close").onclick = closeModal;
}

async function openStockM11HistoryModal(data, mat) {
  let moves = [];
  try {
    const result = await api(`/api/projects/${data.project.id}/materials/${mat.id}/moves`);
    moves = (result.moves || []).filter(move => move.move_type === "out");
    if (state.me && state.me.role === "foreman") {
      moves = moves.filter(move => Number(move.issued_to_user_id) === Number(state.me.id));
    }
  } catch (error) {
    toast(error.message, "error");
    return;
  }
  const m = openModal(`
    <h2>Выдачи материала: ${esc(mat.name)}</h2>
    <p class="muted small">М-11 формируется отдельно для каждой конкретной выдачи. Возврат не изменяет ранее сформированную накладную.</p>
    ${moves.length ? moves.map(move => `
      <div class="doc-line">
        <span>
          <b>Выдача №${move.id} · ${qty(move.qty_milli)} ${esc(mat.unit)}</b>
          <div class="muted small">${fmtDate(move.created_at)} · получатель: ${esc(move.issued_to_user_name || "не указан")}</div>
          <div class="muted small">Отпустил: ${esc(move.created_by_name_snapshot || "Пользователь")}${move.comment ? " · " + esc(move.comment) : ""}</div>
        </span>
        <a class="btn btn-ghost btn-sm" href="/api/stock-moves/${move.id}/m11.xlsx">Скачать М-11 XLSX</a>
      </div>`).join("") : '<p class="muted small">Выдач, доступных для формирования М-11, пока нет.</p>'}
    <div class="modal-actions"><button type="button" class="btn btn-primary" id="m11-close">Закрыть</button></div>`);
  m.querySelector("#m11-close").onclick = closeModal;
}

async function openStockMoveModal(data, mat, moveType) {
  // /api/projects/{id} is owner-only; the foremen roster is therefore a safe
  // fallback when session UI state is being refreshed after a mutation.
  const isOwner = Boolean((state.me && state.me.role === "owner") || Array.isArray(data.foremen));
  const titles = { in: "Приход на склад", out: "Выдача материала", return: "Возврат материала" };
  const requestId = (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2));
  let openIssues = [];
  if (moveType === "return") {
    try {
      const result = await api(`/api/projects/${data.project.id}/materials/${mat.id}/moves`);
      openIssues = result.open_issues || [];
    } catch (err) {
      toast(err.message, "error");
      return;
    }
  }

  const ownerOutRecipients = isOwner ? `
    <label>Кому выдаём
      <select name="issued_to_user_id" required>
        <option value="${state.me.id}">Владелец — себе</option>
        ${(data.foremen || []).map(u => `<option value="${u.id}">${esc(u.name)} — прораб</option>`).join("")}
      </select>
    </label>` : "";
  const returnIssueSelector = moveType === "return" && openIssues.length ? `
    <label>Какую выдачу возвращаем?
      <select name="return_of_move_id" required>
        ${openIssues.map(issue => `<option value="${issue.issue_move_id}">
          Выдача №${issue.issue_move_id} · ${esc(issue.recipient_name)} · доступно
          ${qty(issue.outstanding_milli)} из ${qty(issue.qty_milli)} ${esc(mat.unit)}
          ${issue.outstanding_cost_kop != null ? " · стоимость остатка " + money(issue.outstanding_cost_kop) : " · себестоимость не определена"}
          · ${fmtDate(issue.issued_at)}${issue.comment ? " · " + esc(issue.comment) : ""}
        </option>`).join("")}
      </select>
    </label>` : "";
  const foremanReturnQty = openIssues.reduce((sum, issue) => sum + Number(issue.outstanding_milli || 0), 0);
  const noReturnBalance = moveType === "return" && openIssues.length === 0;
  const recipientHint = moveType === "out" && !isOwner
    ? `<p class="muted small">Выдача будет записана на вас как получателя. Владелец сможет сверить невозвращённый остаток по вашей выдаче.</p>`
    : moveType === "out" && isOwner
      ? `<p class="muted small">Выберите сотрудника, которому фактически передаётся материал. Каждая выдача будет иметь собственный остаток и историю возвратов.</p>`
      : moveType === "return" && isOwner
        ? `<p class="muted small">Возврат привязывается к конкретной выдаче. Другие выдачи этого же сотрудника не изменяются.</p>`
        : moveType === "return"
          ? `<p class="muted small">Открытых ваших выдач: <b>${openIssues.length}</b> · доступно к возврату: <b>${qty(foremanReturnQty)} ${esc(mat.unit)}</b>.</p>`
          : "";

  const m = openModal(`
    <h2>${titles[moveType]}: ${esc(mat.name)}</h2>
    <p class="muted small">Текущий остаток склада: <b>${qty(mat.balance_milli)} ${esc(mat.unit)}</b></p>
    ${recipientHint}
    ${noReturnBalance ? `<div class="banner banner-warn">${isOwner ? "Нет открытых выдач для возврата." : "По вашим выдачам нет материала, доступного к возврату. Обратитесь к владельцу для проверки журнала."}</div>` : ""}
    <div id="move-err"></div>
    <form id="move-form">
      ${moveType === "out" && isOwner ? ownerOutRecipients : ""}
      ${moveType === "return" ? returnIssueSelector : ""}
      <label>Количество, ${esc(mat.unit)}<input name="qty" inputmode="decimal" required ${noReturnBalance ? "disabled" : ""}></label>
      ${moveType === "in" ? `<label>Цена закупки за единицу, ₽<input name="price" inputmode="decimal" placeholder="необязательно"></label>` : ""}
      <label>Комментарий<input name="comment" placeholder="накладная, объект работ…"></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="move-cancel">Отмена</button>
      <button type="submit" class="btn btn-primary" ${noReturnBalance ? "disabled" : ""}>Провести</button></div>
    </form>`);
  m.querySelector("#move-cancel").onclick = closeModal;
  const f = m.querySelector("#move-form");
  f.onsubmit = async e => {
    e.preventDefault();
    const btn = f.querySelector("button[type=submit]"); busy(btn, true);
    const recipientId = f.elements.issued_to_user_id?.value;
    try {
      await api(`/api/projects/${data.project.id}/materials/${mat.id}/moves`, { method: "POST", body: {
        request_id: requestId, move_type: moveType, qty: f.qty.value,
        issued_to_user_id: moveType === "out" ? recipientId : undefined,
        return_of_move_id: moveType === "return" ? Number(f.elements.return_of_move_id.value) : undefined,
        price: f.price ? f.price.value : undefined,
        comment: f.comment.value } });
      closeModal(); toast("Движение проведено"); renderProject(data.project.id);
    } catch (err) { busy(btn, false); setBanner(m, err.message + " Поля сохранены."); }
  };
}

function openDocumentsModal(data, billable) {
  const pid = data.project.id;
  const requestId = (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2));
  const m = openModal(`
    <h2>Акт и счёт из принятых работ</h2>
    <p class="muted small">По умолчанию подставляется ставка, зафиксированная при приёмке, а не текущая цена сметы.
    Владелец может изменить её вручную: отклонение будет записано в журнал действий.
    Ставка и объём фиксируются в документе. Акт и счёт создаются одной транзакцией.</p>
    <div id="doc-err"></div>
    <form id="doc-form">
      <div class="document-period-fields">
        <label>Отчётный период с<input type="date" name="period_start"></label>
        <label>по<input type="date" name="period_end"></label>
      </div>
      <p class="muted small">Период сохраняется в акте и переносится в рабочую форму КС-2.</p>
      ${billable.map(r => {
        const remain = r.accepted_milli - r.invoiced_milli;
        const rateKop = r.accepted_price_kop ?? r.price_kop;
        const rate = (rateKop / 100).toFixed(2).replace(".", ",").replace(",00", "");
        return `
        <div class="bill-line">
          <label class="check"><input type="checkbox" name="sel" value="${r.id}" checked>
            <b>${esc(r.item_name)}</b> — ${qty(remain)} ${esc(r.unit)}
            <span class="muted small">(отчёт №${r.id}, принято ${qty(r.accepted_milli)} из ${qty(r.qty_milli)})</span></label>
          <label class="rate-label">Ставка, ₽ за ${esc(r.unit)}
            <input inputmode="decimal" name="rate-${r.id}" value="${rate}"></label>
        </div>`;
      }).join("")}
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="cancel">Отмена</button>
        <button type="submit" class="btn btn-primary" id="doc-submit">Создать акт и счёт</button>
      </div>
    </form>`);
  m.querySelector("#cancel").onclick = closeModal;
  const f = m.querySelector("#doc-form");
  f.onsubmit = async e => {
    e.preventDefault();
    const btn = m.querySelector("#doc-submit");
    const lines = [...f.querySelectorAll('input[name="sel"]:checked')].map(cb => ({
      report_id: Number(cb.value),
      price: f.querySelector(`[name="rate-${cb.value}"]`).value,
    }));
    if (!lines.length) { setBanner(m, "Выберите хотя бы одну работу."); return; }
    busy(btn, true, "Создаём документы…");
    try {
      const res = await api(`/api/projects/${pid}/documents`, { method: "POST",
        body: { request_id: requestId, lines,
          period_start: f.elements.period_start.value,
          period_end: f.elements.period_end.value } });
      closeModal();
      toast(res.idempotent ? res.message
        : `Созданы ${res.documents.map(d => d.number).join(" и ")} на ${money(res.documents[0].total_kop)}`);
      state.tab = "docs";
      renderProject(pid);
    } catch (err) {
      busy(btn, false);
      setBanner(m, err.message + " Выбранные работы и ставки сохранены.");
    }
  };
}

/* ---------- прораб ---------- */

async function renderForeman() {
  const [tasksData, reportsData, voice] = await Promise.all([
    api("/api/my/tasks"), api("/api/my/reports"),
    api("/api/voice/status").catch(() => ({ available: false, reasons: ["статус недоступен"] })),
  ]);
  state.voice = voice;
  const tasks = tasksData.tasks;
  const projectIds = [...new Set(tasks.map(t => t.project_id))];
  const procurementByProject = {};
  await Promise.all(projectIds.map(async pid => {
    try {
      const [stock, procurement, changeOrders, transferData] = await Promise.all([
        api(`/api/projects/${pid}/materials`),
        api(`/api/projects/${pid}/purchase-requests`),
        api(`/api/projects/${pid}/change-orders`),
        api(`/api/projects/${pid}/stock-transfers`),
      ]);
      const materials = stock.materials || [];
      const reservationPairs = await Promise.all(materials.map(async material => {
        try {
          const result = await api(`/api/projects/${pid}/materials/${material.id}/reservations`);
          return [material.id, result.reservations || []];
        } catch (err) { return [material.id, []]; }
      }));
      procurementByProject[pid] = { materials, reservationsByMaterial: Object.fromEntries(reservationPairs),
        stockIssues: stock.stock_issues || [], stockIssuesTruncated: Boolean(stock.stock_issues_truncated),
        requests: procurement.requests || [], changeOrders: changeOrders.change_orders || [],
        transfers: transferData.transfers || [] };
    } catch (err) {
      procurementByProject[pid] = { materials: [], requests: [], error: err.message };
    }
  }));
  const procurementSection = projectIds.map(pid => {
    const projectName = (tasks.find(t => t.project_id === pid) || {}).project_name || `Объект №${pid}`;
    const info = procurementByProject[pid] || { materials: [], requests: [] };
    return `
      <div class="card foreman-project-card">
        <div class="row-between"><b>${esc(projectName)}</b>
          <div class="actions"><button class="btn btn-ghost btn-sm" data-foreman-purchase-request="${pid}">Заявка на материал</button>
          <button class="btn btn-primary btn-sm" data-foreman-change-order="${pid}">Запрос допработы</button></div></div>
        ${info.materials?.length ? `<details class="foreman-stock-summary">
          <summary>Материалы и резервы (${info.materials.length})</summary>
          ${info.materials.map(mat => {
            const history = (info.reservationsByMaterial || {})[mat.id] || [];
            return `<div class="doc-row"><div><b>${esc(mat.name)}</b>
              <div class="muted small">Физически: ${qty(mat.balance_milli)} ${esc(mat.unit)} · резерв: ${qty(mat.reserved_milli || 0)} ${esc(mat.unit)} · свободно: ${qty(mat.available_milli ?? mat.balance_milli)} ${esc(mat.unit)}</div>
              ${history.length ? `<div class="muted small">${history.map(r => `${qty(r.qty_milli)} ${esc(mat.unit)} — ${r.status === "active" ? "резерв активен" : "резерв освобождён"}${r.comment ? ": " + esc(r.comment) : ""}`).join("; ")}</div>` : ""}
            </div></div>`;
          }).join("")}
        </details>` : ""}
        ${info.stockIssues?.length ? `<details class="foreman-stock-documents">
          <summary>Мои выдачи и накладные М-11 (${info.stockIssues.length}${info.stockIssuesTruncated ? "+" : ""})</summary>
          ${info.stockIssues.map(issue => `<div class="doc-line">
            <span><b>${esc(issue.material_name)}</b> · ${qty(issue.qty_milli)} ${esc(issue.material_unit)}
              <div class="muted small">${fmtDate(issue.created_at)} · ${esc(issue.recipient_name || "получатель не указан")}${issue.comment ? " · " + esc(issue.comment) : ""}</div>
            </span>
            <a class="btn btn-ghost btn-sm" href="/api/stock-moves/${issue.id}/m11.xlsx">М-11 XLSX</a>
          </div>`).join("")}
          ${info.stockIssuesTruncated ? '<p class="muted small">Показаны последние 200 выдач.</p>' : ""}
        </details>` : ""}
        ${info.changeOrders?.length ? info.changeOrders.map(co => `<div class="doc-row"><div>
          <b>${esc(co.description)}</b> · ${qty(co.qty_milli)} ${esc(co.unit)}
          <div class="muted small">${esc(({pending:"ожидает решения",approved:"утверждена",rejected:"отклонена"}[co.status] || co.status))}</div>
          ${co.decision_comment ? `<div class="muted small">${esc(co.decision_comment)}</div>` : ""}
        </div></div>`).join("") : '<p class="muted small">Запросов дополнительных работ пока нет.</p>'}
        ${info.transfers?.length ? `<details class="foreman-transfer-summary">
          <summary>Межобъектные перемещения (${info.transfers.length})</summary>
          ${info.transfers.map(t => `<div class="doc-row"><div>
            <b>${esc(t.name_snapshot)} · ${t.status === "in_transit" ? "в пути" : "получено"}</b>
            <div class="muted small">${esc(t.source_project_name)} → ${esc(t.destination_project_name)} · ${qty(t.qty_milli)} ${esc(t.unit_snapshot)}</div>
            <div class="muted small">${esc(t.comment || "Без комментария")} · ${fmtDate(t.created_at)}</div>
          </div></div>`).join("")}
        </details>` : ""}
        ${info.error ? `<p class="muted small">${esc(info.error)}</p>` : ""}
        ${info.requests.length ? info.requests.map(r => `
          <div class="doc-row foreman-purchase-request"><div>
            <b>Заявка №${r.id}</b> · ${esc(({pending:"ожидает согласования",approved:"согласована",rejected:"отклонена",ordered:"заказана",partially_received:"принята частично",received:"получена"}[r.status] || r.status))}
            <div class="muted small">К ${esc(r.need_by)}</div>
            ${purchaseRequestProgressMarkup(r.lines)}
            ${r.decision_comment ? `<div class="muted small">${esc(r.decision_comment)}</div>` : ""}
            ${purchaseHistoryMarkup(r.history)}
          </div></div>`).join("") : `<p class="muted small">Заявок пока нет.</p>`}
      </div>`;
  }).join("");
  const taskCards = tasks.map(t => `
    <div class="card task-card">
      <div class="pc-head"><h3>${esc(t.item_name)}</h3>${taskDueBadge(t)}</div>
      <div class="muted small">Объект: ${esc(t.project_name)}</div>
      ${progressBar(t.progress_pct, t.overdue)}
      <div class="kv four">
        <div><span class="muted">План</span><b>${qty(t.plan_milli)} ${esc(t.unit)}</b></div>
        <div><span class="muted">На проверке</span><b>${qty(t.pending_milli)} ${esc(t.unit)}</b></div>
        <div><span class="muted">Принято</span><b>${qty(t.accepted_milli)} ${esc(t.unit)}</b></div>
        <div><span class="muted">Осталось</span><b>${qty(Math.max(0, t.remaining_milli))} ${esc(t.unit)}</b></div>
      </div>
      <button class="btn btn-primary btn-block" data-submit-task="${t.id}">Сдать работу</button>
    </div>`).join("");

  const history = reportsData.reports.map(r => `
    <div class="card foreman-report-history-card">
      <div class="pc-head"><b>${esc(r.item_name)}</b>${reportBadge(r)}</div>
      <div class="muted small">${esc(r.project_name)} · ${fmtDate(r.created_at)} · отчёт №${r.id}</div>
      <div>Сдано: <b>${qty(r.qty_milli)} ${esc(r.unit)}</b> · дата выполнения: ${esc(r.work_date || "не указана")}${r.comment ? ` · «${esc(r.comment)}»` : ""}</div>
      ${r.material_consumption?.length ? `<details class="report-material-snapshot"><summary>Фактический расход материалов</summary>${r.material_consumption.map(x => `<div class="doc-row"><span>${esc(x.material_name_snapshot)} · норма: ${x.norm_qty_per_unit_milli_snapshot == null ? "не задана" : qty(x.norm_qty_per_unit_milli_snapshot) + " " + esc(x.material_unit_snapshot) + " на единицу работы"}</span><b>${x.actual_qty_milli == null ? "Факт не указан" : qty(x.actual_qty_milli) + " " + esc(x.material_unit_snapshot)}</b></div>`).join("")}</details>` : ""}
      ${reportPhotoGallery(r.photos)}
      ${r.status === "returned" ? `<div class="small err-text">Причина возврата: ${esc(r.decision_comment)}</div>` : ""}
      ${r.status === "accepted" && r.accepted_milli < r.qty_milli
        ? `<div class="small">Не оплачивается: ${qty(r.qty_milli - r.accepted_milli)} ${esc(r.unit)}</div>` : ""}
    </div>`).join("");

  app.innerHTML = shell(`
    <h1>Мои задачи</h1>
    ${tasks.length ? `<div class="grid">${taskCards}</div>`
      : `<div class="card empty"><h3>Задач пока нет</h3>
         <p>Следующий шаг: попросите владельца назначить вам задачу на объекте. Она появится здесь.</p></div>`}
    ${tasks.length ? `
    <h2 id="submit-anchor">Сдать работу</h2>
    <div class="card foreman-report-card" id="report-card">
      <div id="rep-err"></div>
      <form id="report-form">
        <label>Задача
          <select name="task" required>
            ${tasks.map(t => `<option value="${t.id}">${esc(t.item_name)} — ${esc(t.project_name)} (осталось ${qty(Math.max(0, t.remaining_milli))} ${esc(t.unit)})</option>`).join("")}
          </select></label>
        <label>Дата выполнения работ
          <input name="work_date" type="date" value="${new Date(Date.now() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 10)}" required></label>
        <label>Сколько сделано, <span id="rep-unit"></span>
          <input name="qty" inputmode="decimal" placeholder="например, 45" required></label>
        <div class="report-material-consumption">
          <h3>Фактический расход материалов</h3>
          <p class="muted small">Укажите расход материалов именно на эту работу. Выдача со склада и М-11 автоматически расходом не считаются. Поля можно оставить пустыми, если данные пока не внесены.</p>
          <div id="rep-material-usage"></div>
        </div>
        <label>Комментарий (можно отредактировать после расшифровки)
          <textarea name="comment" rows="3" placeholder="например, Второй этаж"></textarea></label>
        <label class="file-label">Фотографии выполненных работ
          <input type="file" id="rep-photos" accept="image/jpeg,image/png,image/webp,.jpg,.jpeg,.png,.webp" multiple>
        </label>
        <p class="muted small">До 8 фотографий JPG, PNG или WebP. Изображения автоматически уменьшаются перед отправкой, чтобы быстрее загружаться с телефона.</p>
        <div id="rep-photo-preview" class="report-photo-preview"></div>
        <div class="voice-box">
          <div class="actions">
            <button type="button" class="btn btn-ghost btn-sm" id="rec-start">🎙 Записать</button>
            <button type="button" class="btn btn-ghost btn-sm" id="rec-stop" disabled>■ Остановить</button>
            <button type="button" class="btn btn-ghost btn-sm" id="rec-transcribe" disabled>Расшифровать</button>
          </div>
          <audio id="rec-audio" controls class="hidden"></audio>
          <div class="muted small" id="voice-hint"></div>
        </div>
        <p class="muted small">Расшифровка только попадает в комментарий — план она не меняет и отчёт не отправляет.
        Количество проверяете вы. Отправка — только кнопкой ниже.</p>
        <button type="submit" class="btn btn-primary btn-block" id="rep-submit">Отправить на приёмку</button>
      </form>
    </div>` : ""}
    <h2>Снабжение объектов</h2>
    <p class="muted small">Создавайте заявки на материалы. Владелец увидит их на согласовании и отметит фактическое поступление.</p>
    ${procurementSection || `<div class="card empty"><p>Заявки появятся после назначения задачи на объект.</p></div>`}
    <h2>Моё время</h2>
    <div class="card">
      <p class="muted small">Отметьте отработанное время по объекту. Запись идёт только на вас и не меняет сданные объёмы работ.</p>
      <button class="btn btn-ghost" id="my-time-btn">Добавить время</button>
      <div id="my-time-list" class="muted small" style="margin-top:8px">Загружаем ваши записи…</div>
    </div>
    <h2>История моих отчётов</h2>
    ${history || `<div class="card empty"><p>Отчётов пока нет. Сдайте первую работу — статус появится здесь.</p></div>`}`);
  bindShell();
  app.querySelectorAll("[data-foreman-purchase-request]").forEach(button => {
    const pid = Number(button.dataset.foremanPurchaseRequest);
    button.onclick = () => openPurchaseRequestModal({ project: { id: pid } },
      (procurementByProject[pid] || {}).materials || [], renderForeman);
  });
  app.querySelectorAll("[data-foreman-change-order]").forEach(button => {
    const pid = Number(button.dataset.foremanChangeOrder);
    button.onclick = () => openForemanChangeOrderModal(pid);
  });

  if (!tasks.length) return;
  const form = document.getElementById("report-form");
  const unitSpan = document.getElementById("rep-unit");
  function syncUnit() {
    const t = tasks.find(x => x.id === Number(form.task.value));
    unitSpan.textContent = t ? t.unit : "";
    const usage = document.getElementById("rep-material-usage");
    if (!usage) return;
    const projectMaterials = (procurementByProject[t?.project_id]?.materials || []);
    if (!projectMaterials.length) {
      usage.innerHTML = '<p class="muted small">На объекте пока нет карточек материалов.</p>';
      return;
    }
    const norms = new Map((t?.material_norms || []).map(n => [Number(n.material_id), n]));
    usage.innerHTML = projectMaterials.map(material => {
      const norm = norms.get(Number(material.id));
      return `<label class="report-material-input">
        <span><b>${esc(material.name)}</b> · ${esc(material.unit)}
          ${norm ? `<span class="muted small">Норма: ${qty(norm.qty_per_unit_milli)} ${esc(material.unit)} на 1 ${esc(t.unit)}</span>` : '<span class="muted small">Норматив не задан</span>'}
        </span>
        <input data-material-qty="${material.id}" inputmode="decimal" placeholder="Фактически израсходовано">
      </label>`;
    }).join("");
  }
  form.task.onchange = syncUnit; syncUnit();
  app.querySelectorAll("[data-submit-task]").forEach(b => b.onclick = () => {
    form.task.value = b.dataset.submitTask; syncUnit();
    document.getElementById("submit-anchor").scrollIntoView({ behavior: "smooth" });
    form.qty.focus();
  });

  setupVoice(form);
  const myTimeBtn = document.getElementById("my-time-btn");
  if (myTimeBtn) {
    myTimeBtn.onclick = () => openTimeModal({ project: tasks[0] ? { id: tasks[0].project_id, name: tasks[0].project_name } : { id: 0, name: "—" },
      projects: [...new Map(tasks.map(t => [t.project_id, { id: t.project_id, name: t.project_name }])).values()] }, false);
    const listEl = document.getElementById("my-time-list");
    (async () => {
      try {
        const firstPid = tasks[0] && tasks[0].project_id;
        if (!firstPid) { listEl.textContent = "Сначала владелец назначит задачу на объекте."; return; }
        const d = await api(`/api/projects/${firstPid}/time-entries`);
        const mine = (d.entries || []).filter(x => x.user_id === state.me.id);
        listEl.innerHTML = mine.length ? mine.map(x => `${fmtDate(x.work_date)} — ${x.minutes} мин (${esc(TIME_KIND_LABELS[x.kind] || x.kind)})`).join("<br>")
          : "Записей времени пока нет.";
      } catch (err) { listEl.textContent = err.message; }
    })();
  }

  const photoInput = document.getElementById("rep-photos");
  const photoPreview = document.getElementById("rep-photo-preview");
  let selectedReportPhotos = [];
  let selectedPhotoUrls = [];
  let pendingPhotoUpload = null;
  let pendingReportPayload = null;

  function renderSelectedPhotos() {
    selectedPhotoUrls.forEach(url => URL.revokeObjectURL(url));
    selectedPhotoUrls = [];
    photoPreview.innerHTML = selectedReportPhotos.map((file, index) => {
      const url = URL.createObjectURL(file);
      selectedPhotoUrls.push(url);
      return `
      <div class="report-photo-preview-item">
        <img src="${url}" alt="Выбранная фотография ${index + 1}">
        <span>${esc(file.name)}</span>
      </div>`;
    }).join("");
  }
  photoInput.onchange = () => {
    const files = Array.from(photoInput.files || []);
    if (files.length > 8) {
      photoInput.value = "";
      selectedReportPhotos = [];
      renderSelectedPhotos();
      setBanner(document.getElementById("report-card"), "Можно выбрать не более 8 фотографий к одному отчёту.");
      return;
    }
    const valid = files.every(file =>
      /^(image\/(jpeg|png|webp))$/.test(file.type) ||
      /\.(jpe?g|png|webp)$/i.test(file.name));
    if (!valid) {
      photoInput.value = "";
      selectedReportPhotos = [];
      renderSelectedPhotos();
      setBanner(document.getElementById("report-card"), "Поддерживаются только фотографии JPG, PNG и WebP.");
      return;
    }
    selectedReportPhotos = files;
    renderSelectedPhotos();
  };

  async function prepareReportPhoto(file) {
    if (typeof createImageBitmap !== "function") {
      if (file.size > 5 * 1024 * 1024) throw new Error("Браузер не поддерживает сжатие фото. Выберите файл меньше 5 МБ.");
      return file;
    }
    const bitmap = await createImageBitmap(file);
    const scale = Math.min(1, 1920 / Math.max(bitmap.width, bitmap.height));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(bitmap.width * scale));
    canvas.height = Math.max(1, Math.round(bitmap.height * scale));
    const context = canvas.getContext("2d");
    context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    bitmap.close?.();
    const blob = await new Promise((resolve, reject) =>
      canvas.toBlob(result => result ? resolve(result) : reject(new Error("Не удалось сжать фотографию")), "image/jpeg", 0.82));
    if (blob.size > 5 * 1024 * 1024) throw new Error("После сжатия фотография всё ещё больше 5 МБ.");
    return blob;
  }

  async function buildPhotoPayload(files) {
    const photos = [];
    let total = 0;
    for (const file of files) {
      const blob = await prepareReportPhoto(file);
      total += blob.size;
      if (total > 16 * 1024 * 1024) throw new Error("Общий размер фотографий после сжатия превышает 16 МБ.");
      const dataUrl = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result).split(",")[1]);
        reader.onerror = () => reject(new Error("Не удалось прочитать фотографию"));
        reader.readAsDataURL(blob);
      });
      const filename = blob.type === "image/jpeg"
        ? file.name.replace(/\.[^.]+$/, "") + ".jpg" : file.name;
      photos.push({ filename, content_b64: dataUrl });
    }
    return photos;
  }

  async function retryPhotoUpload() {
    if (!pendingPhotoUpload) return;
    const retryButton = document.getElementById("rep-photo-retry");
    if (retryButton) busy(retryButton, true, "Загружаем…");
    try {
      await api(`/api/reports/${pendingPhotoUpload.reportId}/photos`, {
        method: "POST", body: {
          request_id: pendingPhotoUpload.requestId,
          photos: pendingPhotoUpload.photos,
        },
      });
      pendingPhotoUpload = null;
      toast("Фотографии прикреплены к отчёту");
      renderForeman();
    } catch (err) {
      if (retryButton) busy(retryButton, false);
      const errBox = document.getElementById("rep-err");
      if (errBox) {
        errBox.innerHTML = banner("Отчёт уже зарегистрирован, но фотографии пока не загружены: " + err.message) +
          '<button type="button" class="btn btn-primary btn-sm" id="rep-photo-retry">Повторить отправку фотографий</button>';
        document.getElementById("rep-photo-retry").onclick = retryPhotoUpload;
      }
    }
  }

  form.onsubmit = async e => {
    e.preventDefault();
    if (pendingPhotoUpload) {
      await retryPhotoUpload();
      return;
    }
    const btn = document.getElementById("rep-submit");
    busy(btn, true, "Отправляем…");
    if (!pendingReportPayload) {
      pendingReportPayload = {
        request_id: `r-${Date.now()}-${Math.random().toString(36).slice(2, 14)}`,
        task_id: Number(form.task.value), qty: form.qty.value,
        work_date: form.work_date.value, comment: form.comment.value,
        material_consumption: [...form.querySelectorAll("[data-material-qty]")]
          .filter(input => input.value.trim() !== "")
          .map(input => ({ material_id: Number(input.dataset.materialQty), qty: input.value })),
      };
    }
    const payload = pendingReportPayload;
    let preparedPhotos = [];
    try {
      if (selectedReportPhotos.length) preparedPhotos = await buildPhotoPayload(selectedReportPhotos);
      const created = await api("/api/reports", { method: "POST", body: payload });
      if (preparedPhotos.length) {
        pendingPhotoUpload = {
          reportId: created.id,
          requestId: `photo-${Date.now()}-${Math.random().toString(36).slice(2, 14)}`,
          photos: preparedPhotos,
        };
        try {
          await api(`/api/reports/${created.id}/photos`, {
            method: "POST", body: {
              request_id: pendingPhotoUpload.requestId,
              photos: pendingPhotoUpload.photos,
            },
          });
          pendingPhotoUpload = null;
          pendingReportPayload = null;
          toast("Отчёт и фотографии отправлены владельцу");
          renderForeman();
        } catch (photoError) {
          busy(btn, false);
          const errBox = document.getElementById("rep-err");
          errBox.innerHTML = banner("Отчёт уже зарегистрирован, но фотографии не прикрепились: " + photoError.message) +
            '<button type="button" class="btn btn-primary btn-sm" id="rep-photo-retry">Повторить отправку фотографий</button>';
          document.getElementById("rep-photo-retry").onclick = retryPhotoUpload;
        }
      } else {
        pendingReportPayload = null;
        toast("Отчёт отправлен на приёмку владельцу");
        renderForeman();
      }
    } catch (err) {
      if (!err.status && !selectedReportPhotos.length) {
        try {
          await offlineAdd({ payload, queued_at: new Date().toISOString() });
          await updateOfflinePill();
          pendingReportPayload = null;
          toast("Нет сети: отчёт сохранён в очередь и отправится сам при восстановлении связи", "warn");
          renderForeman();
          return;
        } catch { /* IndexedDB недоступен — ниже обычный показ ошибки */ }
      }
      busy(btn, false);
      setBanner(document.getElementById("report-card"),
        err.message + " Заполненные поля сохранены — исправьте и отправьте снова.");
    }
  };
}

function setupVoice(form) {
  const hint = document.getElementById("voice-hint");
  const startBtn = document.getElementById("rec-start");
  const stopBtn = document.getElementById("rec-stop");
  const trBtn = document.getElementById("rec-transcribe");
  const audioEl = document.getElementById("rec-audio");
  const v = state.voice;

  const baseHint = v.available
    ? `Запишите голос, остановите, прослушайте и расшифруйте. Запись обрабатывается локально (${v.engine || "whisper"}) и никуда не отправляется.`
    : "Голосовая расшифровка недоступна: " + v.reasons.join("; ") +
      ". Ручной ввод ниже — полный рабочий путь. Для микрофона на отдельном телефоне нужен доступный с него HTTPS-адрес этого сервера (см. README).";
  hint.textContent = baseHint;

  if (!navigator.mediaDevices || !window.MediaRecorder) {
    startBtn.disabled = true;
    hint.textContent = "Микрофон в этом браузере недоступен (нужен защищённый контекст). " + baseHint;
    return;
  }

  startBtn.onclick = async () => {
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      state.recStream = stream;
      state.recChunks = [];
      const rec = new MediaRecorder(stream);
      state.recorder = rec;
      rec.ondataavailable = e => { if (e.data.size) state.recChunks.push(e.data); };
      rec.onstop = () => {
        state.recBlob = new Blob(state.recChunks, { type: rec.mimeType || "audio/webm" });
        audioEl.src = URL.createObjectURL(state.recBlob);
        audioEl.classList.remove("hidden");
        trBtn.disabled = !v.available;
        stream.getTracks().forEach(t => t.stop());
        hint.textContent = v.available
          ? "Запись готова: прослушайте и нажмите «Расшифровать»."
          : "Запись готова для прослушивания. Расшифровка недоступна — введите текст вручную. " + baseHint;
      };
      rec.start();
      startBtn.disabled = true; stopBtn.disabled = false; trBtn.disabled = true;
      audioEl.classList.add("hidden");
      hint.textContent = "Идёт запись… нажмите «Остановить».";
    } catch (e) {
      hint.textContent = "Микрофон недоступен или запрет разрешения: " + e.message +
        ". Разрешите доступ к микрофону или введите текст вручную — поля формы работают без записи.";
    }
  };
  stopBtn.onclick = () => {
    if (state.recorder && state.recorder.state !== "inactive") state.recorder.stop();
    startBtn.disabled = false; stopBtn.disabled = true;
  };
  trBtn.onclick = async () => {
    if (!state.recBlob) return;
    busy(trBtn, true, "Расшифровываем…");
    try {
      const res = await fetch("/api/transcribe", { method: "POST",
        headers: { "Content-Type": "application/octet-stream" }, body: state.recBlob });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Ошибка расшифровки");
      form.comment.value = (form.comment.value ? form.comment.value + " " : "") + data.text;
      hint.textContent = "Расшифровка добавлена в комментарий. Проверьте текст и количество, затем отправьте кнопкой.";
    } catch (e) {
      hint.textContent = e.message + " Введите текст вручную — это полный рабочий путь.";
    } finally {
      busy(trBtn, false);
    }
  };
}


/* ---------- владелец: компания и команда ---------- */

async function renderCompany() {
  const [meData, teamData, dadataData] = await Promise.all([
    api("/api/me"), api("/api/team"),
    api("/api/integrations/dadata/status").catch(() => ({ configured: false })),
  ]);
  const c = meData.company || {};
  const users = teamData.users || [];
  const dadataConfigured = Boolean(dadataData.configured);
  const userRow = u => `
    <div class="card doc-row">
      <div>
        <b>${esc(u.name)}</b> ${badge(u.role === "owner" ? "Владелец" : "Прораб", u.role === "owner" ? "b-owner" : "b-foreman")}
        ${u.is_active ? "" : badge("Отключён", "b-bad")}
        <div class="muted small">Логин: ${esc(u.username)}${u.role === "foreman" ? ` · задач: ${u.tasks_count}` : ""}</div>
      </div>
      <div class="actions">
        ${u.is_active
          ? `<button class="btn btn-bad btn-sm" data-deactivate="${u.id}">Отключить</button>`
          : `<button class="btn btn-ok btn-sm" data-activate="${u.id}">Включить</button>`}
      </div>
    </div>`;
  app.innerHTML = shell(`
    <h1>Компания и команда</h1>
    <div class="card">
      <h2 style="margin-top:0">Реквизиты компании</h2>
      <p class="muted small">Эти данные печатаются в актах и счетах. После выпуска документа реквизиты
      в нём фиксируются снимком и не меняются при поздних правках.</p>
      <div id="comp-err"></div>
      <form id="comp-form">
        <label>Название компании<input name="name" value="${esc(c.name || "")}" required></label>
        <label>ИНН<input name="inn" inputmode="numeric" value="${esc(c.inn || "")}" placeholder="10 или 12 цифр"></label>
        <label>Заказчик<input name="customer_name" value="${esc(c.customer_name || "")}" placeholder="кто принимает работы"></label>
        <div class="actions"><button class="btn btn-primary" type="submit">Сохранить реквизиты</button></div>
      </form>
    </div>
    <div class="card dadata-card" id="dadata-lookup-card">
      <h2 style="margin-top:0">Подсказка реквизитов из DaData</h2>
      <p class="muted small">Поиск выполняется только после нажатия. В DaData уйдёт ровно строка из поля ниже — ничего не отправляется при вводе. Выбранное название и ИНН попадут в форму выше, но сохранятся только после ручного нажатия «Сохранить реквизиты».</p>
      <label>Название организации или ИНН
        <input id="dadata-query" maxlength="300" autocomplete="off" value="${esc(c.inn || c.name || "")}" ${dadataConfigured ? "" : "disabled"}>
      </label>
      <p id="dadata-query-preview" class="small muted" aria-live="polite"></p>
      <div class="actions"><button class="btn btn-ghost" type="button" id="dadata-search" ${dadataConfigured ? "" : "disabled"}>Найти варианты в DaData</button></div>
      <p id="dadata-status" class="small ${dadataConfigured ? "muted" : "warn-text"}" role="status" aria-live="polite">${dadataConfigured
        ? "Интеграция настроена. Запрос уйдёт только при явном нажатии на кнопку поиска."
        : "Поиск недоступен: на сервере не настроен DADATA_API_TOKEN. Внешние запросы не выполняются."}</p>
      <div id="dadata-results" aria-live="polite"></div>
    </div>
    <div class="toolbar-row"><h2 style="margin:0">Команда</h2>
      <button class="btn btn-primary btn-sm" id="new-user">+ Добавить сотрудника</button></div>
    <div class="card">
      <h2 style="margin-top:0">Резервная копия</h2>
      <p class="muted small">ZIP с онлайн-копией базы SQLite. Скачивание доступно только владельцу; сервер при этом продолжает работать.</p>
      <a class="btn btn-ghost" href="/api/admin/backup.zip">Скачать бэкап базы (.zip)</a>
    </div>
    ${users.map(userRow).join("") || `<div class="card empty"><h3>Сотрудников пока нет</h3></div>`}`);
  bindShell();
  const cf = document.getElementById("comp-form");
  cf.onsubmit = async e => {
    e.preventDefault();
    const btn = cf.querySelector("button[type=submit]");
    busy(btn, true);
    try {
      await api("/api/company", { method: "PATCH", body: {
        name: cf.elements.name.value, inn: cf.elements.inn.value,
        customer_name: cf.elements.customer_name.value } });
      toast("Реквизиты сохранены"); renderCompany();
    } catch (err) {
      busy(btn, false);
      setBanner(document.getElementById("comp-err").parentElement, err.message + " Введённые поля сохранены.");
    }
  };
  const dadataQuery = document.getElementById("dadata-query");
  const dadataSearch = document.getElementById("dadata-search");
  const dadataPreview = document.getElementById("dadata-query-preview");
  const dadataStatus = document.getElementById("dadata-status");
  const dadataResults = document.getElementById("dadata-results");
  const updateDadataPreview = () => {
    const query = dadataQuery.value.trim();
    dadataPreview.textContent = query
      ? `При нажатии в DaData будет отправлено только: «${query}»`
      : "Введите название или ИНН; до нажатия запрос не отправляется.";
    dadataSearch.disabled = !dadataConfigured || query.length < 2 || query.length > 300;
    dadataResults.innerHTML = "";
  };
  updateDadataPreview();
  dadataQuery.addEventListener("input", updateDadataPreview);
  dadataSearch.onclick = async () => {
    const query = dadataQuery.value.trim();
    if (!dadataConfigured || query.length < 2 || query.length > 300) return;
    dadataQuery.disabled = true;
    busy(dadataSearch, true, "Ищем…");
    dadataStatus.textContent = `Отправляем в DaData только запрос: «${query}»`;
    dadataResults.innerHTML = "";
    try {
      const result = await api("/api/integrations/dadata/party-suggest", {
        method: "POST", body: { query },
      });
      const suggestions = result.suggestions || [];
      if (!suggestions.length) {
        dadataStatus.textContent = "Подсказок не найдено. Проверьте запрос или введите реквизиты вручную.";
        return;
      }
      dadataStatus.textContent = `Найдено вариантов: ${suggestions.length}. Выберите подходящий — данные не будут сохранены автоматически.`;
      dadataResults.innerHTML = `<div class="dadata-results">${suggestions.map((item, index) => `
        <div class="dadata-result">
          <div><b>${esc(item.name || item.value || "Организация")}</b>
            <div class="muted small">ИНН: ${esc(item.inn || "не указан")}</div></div>
          <button class="btn btn-ghost btn-sm" type="button" data-dadata-choice="${index}">Подставить в форму</button>
        </div>`).join("")}</div>`;
      dadataResults.querySelectorAll("[data-dadata-choice]").forEach(button => {
        button.onclick = () => {
          const item = suggestions[Number(button.dataset.dadataChoice)];
          if (!item) return;
          cf.elements.name.value = item.name || item.value || "";
          if (item.inn) cf.elements.inn.value = item.inn;
          toast("Подсказка подставлена. Проверьте реквизиты и сохраните форму вручную.");
          cf.elements.name.focus();
        };
      });
    } catch (err) {
      dadataStatus.textContent = `${err.message} Можно ввести реквизиты вручную.`;
    } finally {
      busy(dadataSearch, false);
      dadataQuery.disabled = !dadataConfigured;
      dadataSearch.disabled = !dadataConfigured || dadataQuery.value.trim().length < 2;
    }
  };
  document.getElementById("new-user").onclick = openNewUserModal;
  app.querySelectorAll("[data-deactivate]").forEach(b => b.onclick = async () => {
    busy(b, true);
    try {
      await api(`/api/users/${b.dataset.deactivate}/deactivate`, { method: "POST" });
      toast("Пользователь отключён, его сессии завершены"); renderCompany();
    } catch (err) { busy(b, false); toast(err.message, "error"); }
  });
  app.querySelectorAll("[data-activate]").forEach(b => b.onclick = async () => {
    busy(b, true);
    try {
      await api(`/api/users/${b.dataset.activate}/activate`, { method: "POST" });
      toast("Пользователь включён"); renderCompany();
    } catch (err) { busy(b, false); toast(err.message, "error"); }
  });
}

function openNewUserModal() {
  const m = openModal(`
    <h2>Новый сотрудник</h2>
    <div id="nu-err"></div>
    <form id="nu-form">
      <label>Имя<input name="name" placeholder="например, Пётр Сидоров" required></label>
      <label>Логин<input name="username" placeholder="латиница, без пробелов" required></label>
      <label>Роль
        <select name="role">
          <option value="foreman">Прораб</option>
          <option value="owner">Владелец</option>
        </select></label>
      <label>Пароль (не короче 6 символов)<input name="password" type="password" autocomplete="new-password" required></label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="nu-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Создать</button>
      </div>
    </form>`);
  m.querySelector("#nu-cancel").onclick = closeModal;
  m.querySelector("#nu-form").onsubmit = async e => {
    e.preventDefault();
    const f = e.target, btn = f.querySelector("button[type=submit]");
    busy(btn, true);
    try {
      await api("/api/users", { method: "POST", body: {
        name: f.elements.name.value, username: f.elements.username.value,
        role: f.elements.role.value, password: f.elements.password.value } });
      closeModal(); toast("Сотрудник создан"); renderCompany();
    } catch (err) {
      busy(btn, false);
      setBanner(m, err.message + " Введённые поля сохранены.");
    }
  };
}

/* ---------- владелец: журнал действий ---------- */

const AUDIT_LABELS = {
  project_created: "Создан объект", project_edited: "Изменён объект",
  estimate_imported: "Импорт сметы", estimate_item_edited: "Правка сметы",
  task_created: "Создана задача", report_created: "Отчёт прораба",
  report_accepted: "Принято", report_returned: "Возвращено",
  documents_created: "Акт и счёт", user_created: "Создан сотрудник",
  user_activated: "Сотрудник включён", user_deactivated: "Сотрудник отключён",
  company_edited: "Реквизиты компании",
};

function auditCard(e) {
  return `<div class="card">
    <div class="pc-head"><b>${esc(AUDIT_LABELS[e.action] || e.action)}</b>
      <span class="muted small">${fmtDate(e.created_at)}</span></div>
    <div class="small">${esc(e.details || "")}</div>
    <div class="muted small">Кто: ${esc(e.actor_name || "—")}</div>
  </div>`;
}

async function renderJournal() {
  const data = await api("/api/audit?limit=100");
  const events = data.events || [];
  app.innerHTML = shell(`
    <h1>Журнал действий</h1>
    <p class="muted">Кто и что сделал: импорты, задачи, приёмки, документы, команда и реквизиты.
    Последние ${events.length} событий, сначала новые.</p>
    ${events.length ? events.map(auditCard).join("")
      : `<div class="card empty"><h3>Журнал пуст</h3>
         <p>Следующий шаг: загрузите смету или создайте задачу — действие появится здесь.</p></div>`}`);
  bindShell();
}


/* ---------- владелец: график работ (Гант) ---------- */

function ganttDate(iso) {
  return iso ? new Date(iso + "T00:00:00") : null;
}

function renderGanttTab(body, data) {
  const tasks = [...data.tasks].sort((a, b) =>
    String(a.start_date || a.due_date).localeCompare(String(b.start_date || b.due_date)));
  if (!tasks.length) {
    body.innerHTML = `<div class="card empty"><h3>График пока пуст</h3>
      <p>Следующий шаг: создайте задачу на вкладке «Задачи» — здесь появится график работ по срокам.</p></div>`;
    return;
  }
  let min = null, max = null;
  for (const t of tasks) {
    const s = ganttDate(t.start_date || t.due_date), e = ganttDate(t.due_date);
    if (!min || s < min) min = s;
    if (!max || e > max) max = e;
  }
  const pad = 2 * 86400000;
  min = new Date(min.getTime() - pad); max = new Date(max.getTime() + pad);
  const span = Math.max(1, max - min);
  const pct = d => ((d - min) / span * 100).toFixed(2) + "%";
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const months = [];
  let cur = new Date(min.getFullYear(), min.getMonth(), 1);
  while (cur <= max) {
    months.push({ label: cur.toLocaleDateString("ru-RU", { month: "short", year: "2-digit" }),
                  left: pct(cur) });
    cur = new Date(cur.getFullYear(), cur.getMonth() + 1, 1);
  }
  const byId = {};
  tasks.forEach(t => { byId[t.id] = t; });
  const rows = tasks.map(t => {
    const s = ganttDate(t.start_date || t.due_date), e = ganttDate(t.due_date);
    const done = Math.max(0, Math.min(100, t.progress_pct || 0));
    const dep = t.depends_on_id && byId[t.depends_on_id];
    const arrow = dep ? `<span class="gantt-arrow" style="left:${pct(ganttDate(dep.due_date))}" title="После: ${esc(dep.item_name)}">←</span>` : "";
    return `<div class="gantt-row">
      <div class="gantt-label" title="${esc(t.item_name)}">
        <b>${esc(t.item_name)}</b>
        <span class="muted small">${esc(t.assignee_name)} · ${fmtDate(t.start_date || t.due_date)} — ${fmtDate(t.due_date)}</span>
      </div>
      <div class="gantt-track">
        ${arrow}
        <div class="gantt-bar${t.overdue ? " overdue" : ""}" style="left:${pct(s)};width:${Math.max(1.5, (e - s) / span * 100)}%" title="${esc(t.item_name)}: ${done}% плана">
          <div class="gantt-fill" style="width:${done}%"></div>
        </div>
      </div>
    </div>`;
  }).join("");
  body.innerHTML = `
    <div class="card">
      <div class="toolbar-row"><h3 style="margin:0">График работ по задачам</h3>
        <span class="muted small">Полоса — период задачи, заливка — % принятого плана; ← — предшествующая задача; сегодня — вертикальная линия. На телефоне график прокручивается вбок внутри карточки.</span></div>
      <div class="gantt">
        <div class="gantt-head"><div class="gantt-label"></div>
          <div class="gantt-track gantt-months">${months.map(mo =>
            `<span class="gantt-month" style="left:${mo.left}">${esc(mo.label)}</span>`).join("")}</div></div>
        <div class="gantt-body">
          ${today >= min && today <= max ? `<div class="gantt-today" style="left:${pct(today)}"></div>` : ""}
          ${rows}
        </div>
      </div>
    </div>`;
}

/* ---------- чертежи, 3D и дефекты ---------- */

const FILE_KIND_LABELS = { plan: "План / чертёж", model3d: "3D-модель", photo: "Фото", doc: "Документ (PDF)" };
const SNAG_STATUS_LABELS = { open: "Открыт", fixed: "Исправлен", closed: "Закрыт" };

async function renderPlansTab(body, data) {
  const pid = data.project.id;
  let filesData;
  try {
    filesData = await api(`/api/projects/${pid}/files`);
  } catch (err) {
    body.innerHTML = `<div class="card">${banner(err.message)}</div>`;
    return;
  }
  const files = filesData.files || [];
  const plans = files.filter(f => f.kind === "plan" || f.kind === "photo");
  const models = files.filter(f => f.kind === "model3d");
  const docs = files.filter(f => f.kind === "doc");
  const fileCard = f => `
    <div class="card doc-row">
      <div><b>${esc(f.name)}</b> ${badge(FILE_KIND_LABELS[f.kind] || f.kind, f.kind === "model3d" ? "b-part" : "b-neutral")}
        <div class="muted small">${fmtDate(f.created_at)} · ${(f.size_bytes / 1024).toFixed(0)} КБ${f.created_by_name ? ` · ${esc(f.created_by_name)}` : ""}
        ${f.open_snags ? ` · <span class="err-text">открытых дефектов: ${f.open_snags}</span>` : ""}</div></div>
      <div class="actions">
        ${f.name.toLowerCase().endsWith(".pdf")
          ? `<button class="btn btn-ghost btn-sm" type="button" data-pdf-preview="${f.id}">Просмотр PDF</button>`
          : `<a class="btn btn-ghost btn-sm" href="/api/files/${f.id}" target="_blank" rel="noopener">Открыть</a>`}
        ${/\.(pdf|png|jpe?g|webp)$/i.test(f.name)
          ? `<button class="btn btn-ghost btn-sm" type="button" data-ocr-id="${f.id}">Извлечь текст (OCR)</button>` : ""}
        ${state.me?.role === "owner" ? `<button class="btn btn-bad btn-sm" data-del-file="${f.id}">Удалить</button>` : ""}
      </div>
    </div>`;
  body.innerHTML = `
    <div class="toolbar-row">
      <button class="btn btn-primary" id="upload-file-btn">Загрузить файл</button>
      <span class="muted small">План этажа (PNG/JPG/PDF), фото, облегчённая 3D-модель (OBJ/STL/PLY/GLB) — до 25 МБ. Файлы хранятся локально в базе объекта.</span>
    </div>
    <h3>Планы и фото — отметки дефектов</h3>
    ${plans.length ? plans.map(fileCard).join("") : `<div class="card empty"><p>Пока нет планов. Загрузите план этажа или фото объекта — и отмечайте дефекты прямо на нём.</p></div>`}
    <h3>3D-модели</h3>
    ${models.length ? models.map(fileCard).join("") : `<div class="card empty"><p>3D-моделей нет. Загрузите OBJ/STL/PLY/GLB — модель откроется в простом просмотрщике ниже (вращение мышью/пальцем).</p></div>`}
    <div id="model-viewer"></div>
    <h3>Документы</h3>
    ${docs.length ? docs.map(fileCard).join("") : `<div class="card empty"><p>PDF-документов нет.</p></div>`}
    <h3>Отметки дефектов</h3>
    <div id="snag-area"><p class="muted">Загружаем отметки…</p></div>`;
  document.getElementById("upload-file-btn").onclick = () => openUploadFileModal(data);
  body.querySelectorAll("[data-del-file]").forEach(b => b.onclick = async () => {
    if (!confirm("Удалить файл? Отметки дефектов на нём должны быть удалены заранее.")) return;
    busy(b, true);
    try {
      await api(`/api/files/${b.dataset.delFile}`, { method: "DELETE" });
      toast("Файл удалён"); renderPlansTab(body, data);
    } catch (err) {
      busy(b, false); toast(err.message, "error");
    }
  });
  body.querySelectorAll("[data-pdf-preview]").forEach(b => b.onclick = () => {
    const file = docs.find(f => f.id === Number(b.dataset.pdfPreview));
    if (file) openPdfViewer(file);
  });
  body.querySelectorAll("[data-ocr-id]").forEach(b => b.onclick = () => {
    const file = files.find(f => f.id === Number(b.dataset.ocrId));
    if (file) openOcrDraft(file);
  });
  body.querySelectorAll("a[href^='/api/files/']").forEach(a => {
    const f = files.find(x => `/api/files/${x.id}` === a.getAttribute("href"));
    if (f && f.kind === "model3d") {
      a.onclick = e => {
        e.preventDefault();
        openModelViewer(f, document.getElementById("model-viewer"));
      };
    }
  });
  await renderSnagsArea(document.getElementById("snag-area"), data, plans);
}

async function openPdfViewer(file) {
  const dialog = openModal(`
    <h2 id="pdf-viewer-title"></h2>
    <div class="pdf-viewer-toolbar">
      <button type="button" class="btn btn-ghost btn-sm" id="pdf-prev" aria-label="Предыдущая страница" disabled>Назад</button>
      <span id="pdf-page-status" class="small muted" role="status" aria-live="polite">Загружаем PDF…</span>
      <button type="button" class="btn btn-ghost btn-sm" id="pdf-next" aria-label="Следующая страница" disabled>Далее</button>
      <button type="button" class="btn btn-ghost btn-sm" id="pdf-zoom-out" aria-label="Уменьшить масштаб" disabled>−</button>
      <button type="button" class="btn btn-ghost btn-sm" id="pdf-zoom-in" aria-label="Увеличить масштаб" disabled>+</button>
      <button type="button" class="btn btn-primary btn-sm" id="pdf-close">Закрыть</button>
    </div>
    <div id="pdf-viewer-error" class="banner banner-error hidden" role="alert"></div>
    <div class="pdf-viewer-scroll" id="pdf-viewer-scroll">
      <canvas class="pdf-viewer-canvas" id="pdf-viewer-canvas" aria-label="Страница PDF"></canvas>
    </div>`);
  dialog.classList.add("pdf-viewer-modal");
  const title = dialog.querySelector("#pdf-viewer-title");
  const status = dialog.querySelector("#pdf-page-status");
  const errorBox = dialog.querySelector("#pdf-viewer-error");
  const scroll = dialog.querySelector("#pdf-viewer-scroll");
  const canvas = dialog.querySelector("#pdf-viewer-canvas");
  const prev = dialog.querySelector("#pdf-prev");
  const next = dialog.querySelector("#pdf-next");
  const zoomOut = dialog.querySelector("#pdf-zoom-out");
  const zoomIn = dialog.querySelector("#pdf-zoom-in");
  title.textContent = file.name;
  dialog.querySelector("#pdf-close").onclick = closeModal;

  let loadingTask = null;
  let renderTask = null;
  let pdfDocument = null;
  let pageNumber = 1;
  let zoom = 1;
  let renderGeneration = 0;
  let disposed = false;
  const resizeHandler = () => { if (pdfDocument && !disposed) renderPage(); };
  pdfViewerCleanup = () => {
    disposed = true;
    renderGeneration += 1;
    if (renderTask) renderTask.cancel();
    if (loadingTask) loadingTask.destroy().catch(() => {});
    window.removeEventListener("resize", resizeHandler);
  };

  async function renderPage() {
    if (!pdfDocument || disposed) return;
    const generation = ++renderGeneration;
    if (renderTask) renderTask.cancel();
    try {
      const page = await pdfDocument.getPage(pageNumber);
      if (disposed || generation !== renderGeneration) return;
      const baseViewport = page.getViewport({ scale: 1 });
      const fitWidth = Math.max(240, Math.min(1000, scroll.clientWidth - 24));
      const fitScale = fitWidth / baseViewport.width;
      const viewport = page.getViewport({ scale: fitScale * zoom });
      const pixelRatio = Math.min(window.devicePixelRatio || 1, 2);
      canvas.width = Math.max(1, Math.floor(viewport.width * pixelRatio));
      canvas.height = Math.max(1, Math.floor(viewport.height * pixelRatio));
      canvas.style.width = `${Math.floor(viewport.width)}px`;
      canvas.style.height = `${Math.floor(viewport.height)}px`;
      const context = canvas.getContext("2d", { alpha: false });
      renderTask = page.render({
        canvasContext: context,
        viewport,
        transform: pixelRatio === 1 ? null : [pixelRatio, 0, 0, pixelRatio, 0, 0],
      });
      await renderTask.promise;
      if (disposed || generation !== renderGeneration) return;
      status.textContent = `Страница ${pageNumber} из ${pdfDocument.numPages} · масштаб ${Math.round(zoom * 100)}%`;
      prev.disabled = pageNumber <= 1;
      next.disabled = pageNumber >= pdfDocument.numPages;
      zoomOut.disabled = zoom <= 0.5;
      zoomIn.disabled = zoom >= 2.5;
    } catch (err) {
      if (err?.name === "RenderingCancelledException" || disposed) return;
      errorBox.textContent = `Не удалось отобразить страницу: ${err?.message || "ошибка рендеринга"}`;
      errorBox.classList.remove("hidden");
    }
  }

  prev.onclick = () => { if (pageNumber > 1) { pageNumber -= 1; renderPage(); } };
  next.onclick = () => { if (pdfDocument && pageNumber < pdfDocument.numPages) { pageNumber += 1; renderPage(); } };
  zoomOut.onclick = () => { zoom = Math.max(0.5, zoom - 0.25); renderPage(); };
  zoomIn.onclick = () => { zoom = Math.min(2.5, zoom + 0.25); renderPage(); };
  window.addEventListener("resize", resizeHandler);

  try {
    const pdfjs = await import("/static/pdfjs/pdf.min.mjs");
    if (disposed) return;
    pdfjs.GlobalWorkerOptions.workerSrc = "/static/pdfjs/pdf.worker.min.mjs";
    loadingTask = pdfjs.getDocument({
      url: `/api/files/${Number(file.id)}`,
      cMapUrl: "/static/pdfjs/cmaps/",
      cMapPacked: true,
      standardFontDataUrl: "/static/pdfjs/standard_fonts/",
      wasmUrl: "/static/pdfjs/wasm/",
      isEvalSupported: false,
    });
    pdfDocument = await loadingTask.promise;
    if (disposed) return;
    await renderPage();
  } catch (err) {
    if (disposed) return;
    status.textContent = "PDF не открыт";
    errorBox.textContent = `Не удалось открыть PDF: ${err?.message || "ошибка чтения файла"}`;
    errorBox.classList.remove("hidden");
  }
}

async function openOcrDraft(file) {
  const dialog = openModal(`
    <h2 id="ocr-title">Черновое распознавание текста</h2>
    <p class="muted small">Файл обрабатывается локально в этом браузере. Для PDF распознаются первые 10 страниц, последовательно; изображения уменьшаются до 2200 px по длинной стороне. Результат может содержать ошибки: проверьте и исправьте его вручную. OCR ничего не меняет в реквизитах, смете, финансах или документах.</p>
    <p id="ocr-status" class="small" role="status" aria-live="polite">Подготавливаем локальный OCR…</p>
    <progress id="ocr-progress" class="ocr-progress" max="100" value="0" aria-label="Ход распознавания"></progress>
    <div id="ocr-warning" class="banner banner-warn hidden" role="status"></div>
    <label>Текстовый черновик — проверьте и исправьте вручную
      <textarea id="ocr-text-output" rows="12" spellcheck="true" disabled></textarea>
    </label>
    <div class="modal-actions">
      <button type="button" class="btn btn-ghost" id="ocr-copy" disabled>Скопировать текст</button>
      <button type="button" class="btn btn-primary" id="ocr-close">Закрыть</button>
    </div>`);
  dialog.classList.add("ocr-modal");
  const status = dialog.querySelector("#ocr-status");
  const progress = dialog.querySelector("#ocr-progress");
  const warning = dialog.querySelector("#ocr-warning");
  const output = dialog.querySelector("#ocr-text-output");
  const copyButton = dialog.querySelector("#ocr-copy");
  dialog.querySelector("#ocr-title").textContent = `OCR — ${file.name}`;
  dialog.querySelector("#ocr-close").onclick = closeModal;

  let disposed = false;
  let worker = null;
  let pdfLoadingTask = null;
  let pdfDocument = null;
  let renderTask = null;
  let pageCount = 1;
  let currentPage = 1;
  const terminateWorker = () => {
    if (worker) {
      const activeWorker = worker;
      worker = null;
      Promise.resolve(activeWorker.terminate()).catch(() => {});
    }
  };
  ocrWorkerCleanup = () => {
    disposed = true;
    if (renderTask) {
      try { renderTask.cancel(); } catch { /* render завершился одновременно с закрытием */ }
    }
    if (pdfLoadingTask) {
      const task = pdfLoadingTask;
      pdfLoadingTask = null;
      Promise.resolve(task.destroy()).catch(() => {});
    } else if (pdfDocument) {
      const document = pdfDocument;
      pdfDocument = null;
      Promise.resolve(document.destroy()).catch(() => {});
    }
    terminateWorker();
  };

  const setStatus = text => { if (!disposed) status.textContent = text; };
  const drawImageCanvas = async (bytes, mime) => {
    const blob = new Blob([bytes], { type: mime || "image/jpeg" });
    let image, closeImage = () => {};
    if (typeof createImageBitmap === "function") {
      image = await createImageBitmap(blob);
      closeImage = () => image.close();
    } else {
      const url = URL.createObjectURL(blob);
      image = new Image();
      try {
        await new Promise((resolve, reject) => {
          image.onload = resolve;
          image.onerror = () => reject(new Error("Не удалось прочитать изображение"));
          image.src = url;
        });
      } finally {
        URL.revokeObjectURL(url);
      }
    }
    const scale = Math.min(1, 2200 / Math.max(image.width, image.height));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(image.width * scale));
    canvas.height = Math.max(1, Math.round(image.height * scale));
    canvas.getContext("2d", { alpha: false }).drawImage(image, 0, 0, canvas.width, canvas.height);
    closeImage();
    return canvas;
  };

  try {
    setStatus("Загружаем файл и локальный движок OCR…");
    const response = await fetch(`/api/files/${Number(file.id)}`);
    if (!response.ok) throw new Error("Не удалось прочитать файл объекта");
    const fileBuffer = await response.arrayBuffer();
    if (disposed) return;
    if (!fileBuffer.byteLength || fileBuffer.byteLength > 25 * 1024 * 1024) {
      throw new Error("Размер файла превышает допустимый предел 25 МБ");
    }
    const isPdf = file.name.toLowerCase().endsWith(".pdf");
    if (isPdf) {
      const pdfjs = await import("/static/pdfjs/pdf.min.mjs");
      if (disposed) return;
      pdfjs.GlobalWorkerOptions.workerSrc = "/static/pdfjs/pdf.worker.min.mjs";
      pdfLoadingTask = pdfjs.getDocument({
        data: new Uint8Array(fileBuffer), cMapUrl: "/static/pdfjs/cmaps/", cMapPacked: true,
        standardFontDataUrl: "/static/pdfjs/standard_fonts/", wasmUrl: "/static/pdfjs/wasm/",
        isEvalSupported: false,
      });
      pdfDocument = await pdfLoadingTask.promise;
      if (disposed) return;
      pageCount = Math.min(pdfDocument.numPages, 10);
      if (pdfDocument.numPages > pageCount) {
        warning.textContent = `В документе ${pdfDocument.numPages} страниц. Для экономии памяти будут обработаны только первые ${pageCount}.`;
        warning.classList.remove("hidden");
      }
    }
    if (disposed) return;
    const module = await import("/static/ocr/tesseract.esm.min.js");
    const tesseract = module.default || module;
    worker = await tesseract.createWorker("rus", 1, {
      workerPath: "/static/ocr/worker.min.js",
      corePath: "/static/ocr/core",
      langPath: "/static/ocr/lang",
      gzip: true,
      workerBlobURL: false,
      logger: message => {
        if (disposed) return;
        const phase = Number(message.progress) || 0;
        const percent = Math.round(((currentPage - 1 + phase) / pageCount) * 100);
        progress.value = Math.max(0, Math.min(100, percent));
        setStatus(`${message.status || "Обработка"}${pageCount > 1 ? ` · страница ${currentPage} из ${pageCount}` : ""}`);
      },
    });
    if (disposed) { terminateWorker(); return; }
    const recognized = [];
    const recognizeCanvas = async (canvas, pageNumber) => {
      currentPage = pageNumber;
      setStatus(`Распознаём ${isPdf ? `страницу ${currentPage} из ${pageCount}` : "изображение"}…`);
      let result;
      try {
        result = await worker.recognize(canvas);
      } finally {
        canvas.width = 0;
        canvas.height = 0;
      }
      const text = String(result?.data?.text || "").trim();
      recognized.push(isPdf ? `Страница ${pageNumber}\n${text}` : text);
      output.value = recognized.filter(Boolean).join("\n\n");
      progress.value = Math.round((pageNumber / pageCount) * 100);
    };
    if (isPdf) {
      for (let pageNumber = 1; pageNumber <= pageCount; pageNumber += 1) {
        if (disposed) return;
        setStatus(`Подготавливаем страницу ${pageNumber} из ${pageCount}…`);
        const page = await pdfDocument.getPage(pageNumber);
        const base = page.getViewport({ scale: 1 });
        const scale = Math.min(2.5, 2200 / Math.max(base.width, base.height));
        const viewport = page.getViewport({ scale });
        const canvas = document.createElement("canvas");
        canvas.width = Math.max(1, Math.ceil(viewport.width));
        canvas.height = Math.max(1, Math.ceil(viewport.height));
        try {
          renderTask = page.render({ canvasContext: canvas.getContext("2d", { alpha: false }), viewport });
          await renderTask.promise;
          renderTask = null;
          if (!disposed) await recognizeCanvas(canvas, pageNumber);
        } finally {
          renderTask = null;
          canvas.width = 0;
          canvas.height = 0;
          page.cleanup();
        }
      }
    } else {
      const canvas = await drawImageCanvas(fileBuffer, response.headers.get("Content-Type"));
      if (disposed) return;
      await recognizeCanvas(canvas, 1);
    }
    if (disposed) return;
    output.disabled = false;
    copyButton.disabled = !output.value.trim();
    status.textContent = output.value.trim()
      ? "Черновик готов. Проверьте распознанные буквы, цифры, ИНН и суммы вручную."
      : "Текст не распознан. Проверьте качество изображения или введите текст вручную.";
    progress.value = 100;
    if (pdfLoadingTask) {
      const task = pdfLoadingTask;
      pdfLoadingTask = null;
      Promise.resolve(task.destroy()).catch(() => {});
      pdfDocument = null;
    }
  } catch (err) {
    if (!disposed) {
      status.textContent = `Не удалось выполнить OCR: ${err?.message || "ошибка обработки"}`;
      warning.textContent = "Файл не отправлялся стороннему OCR-сервису. Можно открыть его обычным способом и ввести данные вручную.";
      warning.classList.remove("hidden");
      output.disabled = false;
    }
  } finally {
    terminateWorker();
    if (!disposed) ocrWorkerCleanup = null;
  }

  output.addEventListener("input", () => { copyButton.disabled = !output.value.trim(); });
  copyButton.onclick = async () => {
    if (!output.value.trim()) return;
    try {
      await navigator.clipboard.writeText(output.value);
      toast("Исправленный текст скопирован");
    } catch {
      output.focus();
      output.select();
      status.textContent = "Выделите текст и выберите «Копировать» в меню устройства.";
    }
  };
}

async function renderSnagsArea(area, data, plans) {
  const pid = data.project.id;
  let snags = [];
  try {
    snags = (await api(`/api/projects/${pid}/snags`)).snags || [];
  } catch (err) {
    area.innerHTML = banner(err.message);
    return;
  }
  const byFile = {};
  snags.forEach(s => { (byFile[s.file_id] = byFile[s.file_id] || []).push(s); });
  const planBlock = f => `
    <div class="card">
      <h3 style="margin-top:0">${esc(f.name)} <span class="muted small">— нажмите на план, чтобы поставить отметку</span></h3>
      <div class="plan-wrap" data-plan="${f.id}">
        <img src="/api/files/${f.id}" alt="${esc(f.name)}">
        ${(byFile[f.id] || []).map((s, i) => `
          <button type="button" class="snag-pin snag-${s.status}" style="left:${s.x * 100}%;top:${s.y * 100}%"
            data-snag="${s.id}" title="${esc(s.title)}">${i + 1}</button>`).join("")}
      </div>
      <div class="snag-list">
        ${(byFile[f.id] || []).map((s, i) => `
          <div class="doc-row" style="padding:6px 0">
            <div><b>${i + 1}. ${esc(s.title)}</b> ${badge(SNAG_STATUS_LABELS[s.status] || s.status, s.status === "open" ? "b-bad" : s.status === "fixed" ? "b-part" : "b-ok")}
              <div class="muted small">${esc(s.author_name)} · ${fmtDate(s.created_at)}${s.comment ? ` · ${esc(s.comment)}` : ""}</div></div>
            <div class="actions">
              ${(state.me?.role === "owner" || (state.me?.role === "foreman" && s.author_id === state.me.id && s.status !== "closed"))
                ? `<button class="btn btn-ghost btn-sm" data-snag-edit="${s.id}">Изменить</button>` : ""}
              ${(state.me?.role === "owner" || (state.me?.role === "foreman" && s.author_id === state.me.id && s.status !== "closed"))
                ? `<button class="btn btn-bad btn-sm" data-snag-del="${s.id}">Удалить</button>` : ""}
            </div>
          </div>`).join("") || `<p class="muted small">Отметок на этом плане пока нет.</p>`}
      </div>
    </div>`;
  area.innerHTML = plans.length
    ? plans.map(planBlock).join("")
    : `<div class="card empty"><p>Сначала загрузите план этажа или фото (кнопка «Загрузить файл» выше) — дефекты отмечаются прямо на изображении.</p></div>`;
  area.querySelectorAll("[data-plan]").forEach(wrap => {
    wrap.onclick = e => {
      if (e.target.closest(".snag-pin")) return;
      const rect = wrap.getBoundingClientRect();
      const x = Math.min(1, Math.max(0, (e.clientX - rect.left) / rect.width));
      const y = Math.min(1, Math.max(0, (e.clientY - rect.top) / rect.height));
      const f = plans.find(p => p.id === Number(wrap.dataset.plan));
      openSnagModal(f, x, y, data, area);
    };
  });
  area.querySelectorAll("[data-snag]").forEach(pin => pin.onclick = () => {
    const s = snags.find(x => x.id === Number(pin.dataset.snag));
    const canEdit = s && (state.me?.role === "owner" ||
      (state.me?.role === "foreman" && s.author_id === state.me.id && s.status !== "closed"));
    if (canEdit) openSnagEditModal(s, data, area);
  });
  area.querySelectorAll("[data-snag-edit]").forEach(b => b.onclick = () => {
    const s = snags.find(x => x.id === Number(b.dataset.snagEdit));
    if (s) openSnagEditModal(s, data, area);
  });
  area.querySelectorAll("[data-snag-del]").forEach(b => b.onclick = async () => {
    busy(b, true);
    try {
      await api(`/api/snags/${b.dataset.snagDel}`, { method: "DELETE" });
      toast("Отметка удалена");
      renderPlansTab(document.getElementById("tab-body"), data);
    } catch (err) {
      busy(b, false); toast(err.message, "error");
    }
  });
}

function openUploadFileModal(data) {
  const pid = data.project.id;
  const m = openModal(`
    <h2>Загрузить файл объекта</h2>
    <p class="muted small">План этажа (PNG/JPG), фото, PDF или 3D-модель (OBJ/STL/PLY/GLB), до 25 МБ.
    Файл хранится локально в базе этого объекта. Тип определится по расширению.</p>
    <div id="up-err"></div>
    <label class="file-label">Файл<input type="file" id="up-file" accept=".png,.jpg,.jpeg,.webp,.pdf,.obj,.stl,.ply,.glb,.gltf"></label>
    <label>Подпись (необязательно)<input id="up-name" placeholder="например, План 1 этажа"></label>
    <div class="modal-actions">
      <button type="button" class="btn btn-ghost" id="up-cancel">Отмена</button>
      <button type="button" class="btn btn-primary" id="up-send" disabled>Загрузить</button>
    </div>`);
  let chosen = null;
  m.querySelector("#up-cancel").onclick = closeModal;
  m.querySelector("#up-file").onchange = e => {
    chosen = e.target.files[0] || null;
    m.querySelector("#up-send").disabled = !chosen;
    if (chosen && !m.querySelector("#up-name").value) {
      m.querySelector("#up-name").value = chosen.name.replace(/\.[^.]+$/, "");
    }
  };
  m.querySelector("#up-send").onclick = async e => {
    if (!chosen) return;
    busy(e.target, true, "Загружаем…");
    try {
      const b64 = await new Promise((resolve, reject) => {
        const fr = new FileReader();
        fr.onload = () => resolve(String(fr.result).split(",")[1]);
        fr.onerror = () => reject(new Error("Не удалось прочитать файл"));
        fr.readAsDataURL(chosen);
      });
      await api(`/api/projects/${pid}/files`, { method: "POST", body: {
        filename: chosen.name, mime: chosen.type || "", content_b64: b64,
        name: m.querySelector("#up-name").value } });
      closeModal(); toast("Файл загружен");
      state.tab = "plans"; renderProject(pid);
    } catch (err) {
      busy(e.target, false);
      setBanner(m, err.message + " Выбранный файл сохранён — можно повторить.");
    }
  };
}

function openSnagModal(file, x, y, data, area) {
  const m = openModal(`
    <h2>Новая отметка дефекта</h2>
    <p class="muted small">План: ${esc(file.name)} · место: ${Math.round(x * 100)}% × ${Math.round(y * 100)}%</p>
    <div id="sn-err"></div>
    <form id="sn-form">
      <label>Что не так (заголовок)<input name="title" placeholder="например, трещина в перегородке" required></label>
      <label>Комментарий<textarea name="comment" rows="3" placeholder="подробности, фото со слов прораба…"></textarea></label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="sn-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Поставить отметку</button>
      </div>
    </form>`);
  m.querySelector("#sn-cancel").onclick = closeModal;
  m.querySelector("#sn-form").onsubmit = async e => {
    e.preventDefault();
    const f = e.target, btn = f.querySelector("button[type=submit]");
    busy(btn, true);
    try {
      await api("/api/snags", { method: "POST", body: {
        file_id: file.id, x, y, title: f.elements.title.value, comment: f.elements.comment.value } });
      closeModal(); toast("Отметка дефекта поставлена");
      renderPlansTab(document.getElementById("tab-body"), data);
    } catch (err) {
      busy(btn, false);
      setBanner(m, err.message + " Введённые поля сохранены.");
    }
  };
  m.querySelector("input[name=title]").focus();
}

function openSnagEditModal(s, data, area) {
  const m = openModal(`
    <h2>Отметка дефекта</h2>
    <p class="muted small">${esc(s.author_name)} · ${fmtDate(s.created_at)}</p>
    <div id="se-err"></div>
    <form id="se-form">
      <label>Заголовок<input name="title" value="${esc(s.title)}" required></label>
      <label>Комментарий<textarea name="comment" rows="3">${esc(s.comment)}</textarea></label>
      <label>Статус
        <select name="status" ${state.me?.role === "foreman" && s.status !== "open" ? "disabled" : ""}>
          ${(state.me?.role === "foreman"
            ? (s.status === "open" ? ["open", "fixed"] : [s.status]).map(k => [k, SNAG_STATUS_LABELS[k] || k])
            : Object.entries(SNAG_STATUS_LABELS)).map(([k, label]) =>
            `<option value="${k}" ${s.status === k ? "selected" : ""}>${label}</option>`).join("")}
        </select></label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="se-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Сохранить</button>
      </div>
    </form>`);
  m.querySelector("#se-cancel").onclick = closeModal;
  m.querySelector("#se-form").onsubmit = async e => {
    e.preventDefault();
    const f = e.target, btn = f.querySelector("button[type=submit]");
    busy(btn, true);
    try {
      await api(`/api/snags/${s.id}`, { method: "PATCH", body: {
        title: f.elements.title.value, comment: f.elements.comment.value, status: f.elements.status.value } });
      closeModal(); toast("Отметка обновлена");
      renderPlansTab(document.getElementById("tab-body"), data);
    } catch (err) {
      busy(btn, false);
      setBanner(m, err.message + " Введённые поля сохранены.");
    }
  };
}

/* Простой локальный 3D-просмотр OBJ/STL без внешних библиотек:
   вершины рисуем на canvas, вращение — перетаскиванием. Для GLB/PLY показываем подсказку. */
async function openModelViewer(file, host) {
  host.innerHTML = `<div class="card"><h3 style="margin-top:0">3D: ${esc(file.name)}</h3>
    <p class="muted small">Загружаем модель локально…</p></div>`;
  let text;
  try {
    const res = await fetch(`/api/files/${file.id}`);
    if (!res.ok) throw new Error("Не удалось загрузить модель");
    text = await res.text();
  } catch (err) {
    host.innerHTML = `<div class="card">${banner(err.message)}</div>`;
    return;
  }
  const ext = (file.name.split(".").pop() || "").toLowerCase();
  let tris = null;
  if (ext === "obj") tris = parseObj(text);
  else if (ext === "stl") tris = parseStl(text);
  else if (ext === "ply") tris = parsePly(text);
  if (!tris || !tris.length) {
    host.innerHTML = `<div class="card"><h3 style="margin-top:0">3D: ${esc(file.name)}</h3>
      <p>Этот формат (${esc(ext || "—")}) простой просмотрщик не рисует. Откройте файл через «Открыть» в полной BIM-программе,
      а для быстрой проверки вида загрузите модель в формате OBJ, STL или PLY.</p>
      <div class="mesh-info muted small">Анализируем модель на сервере…</div></div>`;
    loadMeshInfo(file, host.querySelector(".mesh-info"));
    return;
  }
  host.innerHTML = `<div class="card">
    <div class="toolbar-row"><h3 style="margin:0">3D: ${esc(file.name)}</h3>
      <span class="muted small">Тяните мышью или пальцем, чтобы вращать; колесо — масштаб. Треугольников: ${tris.length}</span></div>
    <canvas class="model-canvas" width="860" height="420" style="width:100%;height:auto;display:block;background:#101418;border-radius:9px;touch-action:none"></canvas>
    <div class="mesh-info muted small">Анализируем модель на сервере (объём, площадь, габариты)…</div>
  </div>`;
  drawModel(host.querySelector(".model-canvas"), tris);
  loadMeshInfo(file, host.querySelector(".mesh-info"));
}

function parseObj(text) {
  const verts = [], tris = [];
  for (const line of text.split("\n")) {
    const p = line.trim().split(/\s+/);
    if (p[0] === "v") verts.push([parseFloat(p[1]), parseFloat(p[2]), parseFloat(p[3])]);
    else if (p[0] === "f") {
      const idx = p.slice(1, 4).map(tok => {
        const i = parseInt(tok.split("/")[0], 10);
        return verts[i < 0 ? verts.length + i : i - 1];
      });
      if (idx.every(Boolean)) tris.push(idx);
    }
  }
  return tris;
}

function parseStl(text) {
  const tris = [];
  const nums = text.trim().split(/\s+/).map(Number);
  if (nums.length >= 84 && (nums.length - 84) % 12 === 0) {
    const n = (nums.length - 84) / 12;
    for (let i = 0; i < n; i++) {
      const o = 84 + i * 12;
      tris.push([[nums[o + 3], nums[o + 4], nums[o + 5]],
                 [nums[o + 6], nums[o + 7], nums[o + 8]],
                 [nums[o + 9], nums[o + 10], nums[o + 11]]]);
    }
    return tris;
  }
  const verts = [];
  for (const line of text.split("\n")) {
    const p = line.trim().split(/\s+/);
    if (p[0] === "vertex") verts.push([parseFloat(p[1]), parseFloat(p[2]), parseFloat(p[3])]);
  }
  for (let i = 0; i + 2 < verts.length; i += 3) tris.push([verts[i], verts[i + 1], verts[i + 2]]);
  return tris;
}

function parsePly(text) {
  const verts = [], tris = [];
  let mode = null, inFaces = false;
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    if (line === "end_header") { mode = "data"; continue; }
    if (mode !== "data" || !line) continue;
    const p = line.split(/\s+/);
    if (!inFaces) {
      if (p.length >= 3 && p.slice(0, 3).every(x => !isNaN(Number(x)))) {
        verts.push([Number(p[0]), Number(p[1]), Number(p[2])]);
        continue;
      }
      inFaces = true;
    }
    if (/^\d+$/.test(p[0]) && p.length >= 4) {
      const idx = p.slice(1, 4).map(Number);
      if (idx.every(i => verts[i])) tris.push(idx.map(i => verts[i]));
    }
  }
  return tris;
}

async function loadMeshInfo(file, el) {
  if (!el) return;
  try {
    const info = await api(`/api/files/${file.id}/mesh-info`);
    const fmt = n => (n === null || n === undefined) ? "—" : Number(n).toLocaleString("ru-RU", { maximumFractionDigits: 3 });
    el.innerHTML = `<b>Анализ меша (${esc(info.engine === "trimesh" ? "trimesh" : "встроенный парсер")}):</b>
      треугольников ${fmt(info.triangles)}, вершин ${fmt(info.vertices)},
      габариты ${info.dimensions.map(fmt).join(" × ")},
      площадь поверхности ${fmt(info.surface_area)}, объём ${fmt(info.volume)}
      ${info.watertight === null ? "" : `, замкнутость: ${info.watertight ? "да" : "нет"}`}.`;
  } catch (err) {
    el.textContent = "Анализ меша недоступен: " + err.message;
  }
}

function drawModel(canvas, tris) {
  const ctx = canvas.getContext("2d");
  const all = tris.flat();
  const mins = [Infinity, Infinity, Infinity], maxs = [-Infinity, -Infinity, -Infinity];
  all.forEach(v => v.forEach((c, i) => { mins[i] = Math.min(mins[i], c); maxs[i] = Math.max(maxs[i], c); }));
  const center = mins.map((m, i) => (m + maxs[i]) / 2);
  const size = Math.max(...maxs.map((m, i) => m - mins[i]), 1e-9);
  let ax = -0.5, ay = 0.6, scale = Math.min(canvas.width, canvas.height) * 0.42 / size;
  function render() {
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    const cx = Math.cos(ax), sx = Math.sin(ax), cy = Math.cos(ay), sy = Math.sin(ay);
    const proj = v => {
      let [x, y, z] = [v[0] - center[0], v[1] - center[1], v[2] - center[2]];
      let x1 = x * cy + z * sy, z1 = -x * sy + z * cy;
      let y2 = y * cx - z1 * sx, z2 = y * sx + z1 * cx;
      return [canvas.width / 2 + x1 * scale, canvas.height / 2 - y2 * scale, z2];
    };
    const faces = tris.map(t => {
      const p = t.map(proj);
      const depth = (p[0][2] + p[1][2] + p[2][2]) / 3;
      return { p, depth };
    }).sort((a, b) => a.depth - b.depth);
    for (const f of faces) {
      ctx.beginPath();
      ctx.moveTo(f.p[0][0], f.p[0][1]);
      ctx.lineTo(f.p[1][0], f.p[1][1]);
      ctx.lineTo(f.p[2][0], f.p[2][1]);
      ctx.closePath();
      ctx.fillStyle = "rgba(232,89,12,0.85)";
      ctx.strokeStyle = "rgba(255,255,255,0.25)";
      ctx.fill(); ctx.stroke();
    }
  }
  render();
  let drag = null;
  canvas.addEventListener("pointerdown", e => { drag = [e.clientX, e.clientY]; canvas.setPointerCapture(e.pointerId); });
  canvas.addEventListener("pointermove", e => {
    if (!drag) return;
    ay += (e.clientX - drag[0]) * 0.01;
    ax += (e.clientY - drag[1]) * 0.01;
    drag = [e.clientX, e.clientY];
    render();
  });
  canvas.addEventListener("pointerup", () => { drag = null; });
  canvas.addEventListener("wheel", e => {
    e.preventDefault();
    scale *= e.deltaY < 0 ? 1.1 : 0.9;
    render();
  }, { passive: false });
}



/* ---------- дополнительные работы ---------- */
async function renderChangeOrdersTab(body, data) {
  const pid = data.project.id;
  try {
    const [payload, team] = await Promise.all([
      api('/api/projects/' + pid + '/change-orders'),
      api('/api/projects/' + pid + '/members'),
    ]);
    const rows = payload.change_orders || [];
    const projectForemen = (team.members || []).filter(person => person.is_active)
      .map(person => ({id: person.user_id, name: person.name}));
    body.innerHTML = '<div class="section-heading"><div><h3>Дополнительные работы</h3>' +
      '<p class="section-subtitle">Заявка не меняет смету. Позиция и задача создаются только после подтверждения заказчика и утверждения владельцем.</p></div></div>' +
      (rows.length ? '<div class="table-wrap"><table><thead><tr><th>Работа</th><th>Объём</th><th>Инициатор</th><th>Статус</th><th>Решение</th><th></th></tr></thead><tbody>' +
      rows.map(row => '<tr><td><b>' + esc(row.description) + '</b><div class="muted small">' + esc(row.request_comment || '') +
      '</div></td><td>' + qty(row.qty_milli) + ' ' + esc(row.unit) + '</td><td>' + esc(row.requester_name || '—') +
      '<div class="muted small">' + fmtDate(row.created_at) + '</div></td><td>' +
      esc(({pending:'Ожидает решения',approved:'Утверждена',rejected:'Отклонена'}[row.status] || row.status)) +
      '</td><td>' + (row.status === 'approved' ? money(row.approved_price_kop) +
      '<div class="muted small">Заказчик: ' + esc(row.customer_confirmation_ref) + '</div><div class="muted small">Задача №' + row.task_id + '</div>' :
      esc(row.decision_comment || '—')) + '<div class="muted small">' +
      (row.history || []).map(event => esc(event.actor_name) + ' · ' + fmtDate(event.created_at) + ' · ' + esc(event.details || event.event)).join('<br>') +
      '</div></td><td>' +
      (row.status === 'pending' ? '<button class="btn btn-primary btn-sm" data-co-review="' + row.id + '">Рассмотреть</button>' : '') +
      '</td></tr>').join('') + '</tbody></table></div>' : '<div class="empty-state">Заявок на дополнительные работы пока нет.</div>');
    body.querySelectorAll('[data-co-review]').forEach(button => {
      const row = rows.find(item => item.id === Number(button.dataset.coReview));
      button.onclick = () => openChangeOrderDecisionModal(pid, row, projectForemen);
    });
  } catch (err) {
    body.innerHTML = '<div class="notice notice-error">' + esc(err.message) + '</div>';
  }
}

function openChangeOrderDecisionModal(pid, order, foremen) {
  const m = openModal('<h2>Дополнительная работа №' + order.id + '</h2><p><b>' +
    esc(order.description) + '</b> · ' + qty(order.qty_milli) + ' ' + esc(order.unit) + '</p>' +
    '<p class="muted small">' + esc(order.request_comment || '') + '</p><div id="co-error"></div>' +
    '<form id="co-form"><label>Цена за единицу, ₽<input name="price" required inputmode="decimal"></label>' +
    '<label>Ответственный прораб<select name="assignee" required><option value="">— выберите —</option>' +
    foremen.map(person => '<option value="' + person.id + '">' + esc(person.name) + '</option>').join('') +
    '</select></label><label>Срок выполнения<input type="date" name="due" required></label>' +
    '<label class="check-row"><input type="checkbox" name="confirmed" required> Подтверждение заказчика получено</label>' +
    '<label>Реквизит/способ подтверждения<input name="confirmation_ref" required maxlength="500" placeholder="Допсоглашение, письмо, сообщение и т. п."></label>' +
    '<label>Комментарий владельца<textarea name="comment" rows="2" maxlength="2000"></textarea></label>' +
    '<div class="modal-actions"><button type="button" class="btn btn-ghost" id="co-reject">Отклонить</button>' +
    '<button type="button" class="btn btn-ghost" id="co-cancel">Отмена</button>' +
    '<button type="submit" class="btn btn-primary">Утвердить и создать задачу</button></div></form>');
  m.querySelector('#co-cancel').onclick = closeModal;
  const form = m.querySelector('#co-form');
  form.onsubmit = async event => {
    event.preventDefault();
    const button = form.querySelector('[type=submit]'); busy(button, true, 'Сохраняем…');
    try {
      await api('/api/change-orders/' + order.id + '/decision', {method:'POST', body:{
        action:'approve', price:form.elements.price.value, assignee_id:Number(form.elements.assignee.value),
        due_date:form.elements.due.value, customer_confirmed:form.elements.confirmed.checked,
        customer_confirmation_ref:form.elements.confirmation_ref.value, comment:form.elements.comment.value
      }});
      closeModal(); toast('Дополнительная работа утверждена'); await renderProject(pid);
    } catch (err) { busy(button, false); setBanner(m, err.message); }
  };
  m.querySelector('#co-reject').onclick = async () => {
    const reason = form.elements.comment.value.trim();
    if (!reason) { setBanner(m, 'Для отклонения укажите причину в комментарии.'); return; }
    const button = m.querySelector('#co-reject'); busy(button, true);
    try {
      await api('/api/change-orders/' + order.id + '/decision', {method:'POST', body:{action:'reject', comment:reason}});
      closeModal(); toast('Заявка отклонена'); await renderProject(pid);
    } catch (err) { busy(button, false); setBanner(m, err.message); }
  };
}

function openForemanChangeOrderModal(pid) {
  const m = openModal('<h2>Запрос дополнительной работы</h2><p class="muted small">Не включайте работу в отчёт как согласованную до решения владельца.</p>' +
    '<div id="foreman-co-error"></div><form id="foreman-co-form">' +
    '<label>Наименование<input name="description" required maxlength="300"></label>' +
    '<div class="form-grid"><label>Единица<input name="unit" required maxlength="40" placeholder="м2, м.п., шт"></label>' +
    '<label>Количество<input name="qty" required inputmode="decimal"></label></div>' +
    '<label>Обоснование<textarea name="comment" rows="3" maxlength="2000"></textarea></label>' +
    '<div class="modal-actions"><button type="button" class="btn btn-ghost" id="foreman-co-cancel">Отмена</button>' +
    '<button type="submit" class="btn btn-primary">Отправить владельцу</button></div></form>');
  m.querySelector('#foreman-co-cancel').onclick = closeModal;
  const requestId = 'co-' + Date.now() + '-' + Math.random().toString(36).slice(2,10);
  const form = m.querySelector('#foreman-co-form');
  form.onsubmit = async event => {
    event.preventDefault();
    const button = form.querySelector('[type=submit]'); busy(button, true, 'Отправляем…');
    try {
      await api('/api/projects/' + pid + '/change-orders', {method:'POST', body:{
        request_id:requestId,
        description:form.elements.description.value, unit:form.elements.unit.value,
        qty:form.elements.qty.value, comment:form.elements.comment.value
      }});
      closeModal(); toast('Запрос отправлен владельцу'); renderForeman();
    } catch (err) { busy(button, false); setBanner(m, err.message); }
  };
}

/* ---------- команда объекта ---------- */

async function renderProjectTeamTab(body, data) {
  const pid = data.project.id;
  let payload;
  try {
    payload = await api('/api/projects/' + pid + '/members');
  } catch (err) {
    body.innerHTML = '<div class="notice notice-error">' + esc(err.message) + '</div>';
    return;
  }
  const members = payload.members || [];
  const available = payload.available_foremen || [];
  body.innerHTML = [
    '<div class="section-heading"><div><h3>Команда объекта</h3>',
    '<p class="section-subtitle">Назначайте активных прорабов на объект. Доступ предоставляется только к рабочим данным назначенного объекта.</p></div></div>',
    '<form id="project-member-form" class="toolbar-row">',
    '<label class="field-grow">Активный прораб<select name="user_id" required ' + (available.length ? '' : 'disabled') + '>',
    '<option value="">Выберите сотрудника</option>',
    available.map(person => '<option value="' + person.id + '">' + esc(person.name) + ' · ' + esc(person.username) + '</option>').join(''),
    '</select></label><button class="btn btn-primary" type="submit" ' + (available.length ? '' : 'disabled') + '>Назначить на объект</button></form>',
    available.length ? '' : '<p class="muted small">Нет свободных активных прорабов. Нового сотрудника можно создать в разделе «Компания».</p>',
    '<div class="table-wrap"><table><thead><tr><th>Сотрудник</th><th>Логин</th><th>Статус</th><th>Назначен</th><th>Кем</th></tr></thead><tbody>',
    members.length ? members.map(person => '<tr><td><b>' + esc(person.name) + '</b></td><td>' + esc(person.username) +
      '</td><td><span class="badge ' + (person.is_active ? 'b-ok' : 'b-muted') + '">' +
      (person.is_active ? 'Активен' : 'Отключён') + '</span></td><td>' + fmtDate(person.created_at) +
      '</td><td>' + esc(person.assigned_by_name || '—') + '</td></tr>').join('') :
      '<tr><td colspan="5" class="muted">На объект ещё не назначены прорабы.</td></tr>',
    '</tbody></table></div>',
    '<p class="muted small">Назначение не удаляет историю задач, отчётов, смен и складских операций. Сотрудники других компаний и отключённые учётные записи назначены быть не могут.</p>',
  ].join('');
  const form = body.querySelector('#project-member-form');
  if (form) form.onsubmit = async event => {
    event.preventDefault();
    const button = form.querySelector('button[type="submit"]');
    busy(button, true, 'Назначаем…');
    try {
      const result = await api('/api/projects/' + pid + '/members', {
        method: 'POST', body: { user_id: form.elements.user_id.value },
      });
      toast(result.already_assigned ? 'Прораб уже назначен' : 'Прораб назначен на объект');
      await renderProject(pid);
    } catch (err) {
      busy(button, false);
      toast(err.message, 'error');
    }
  };
}


/* ---------- смены и учёт времени ---------- */

const TIME_KIND_LABELS = { work: "Работа", break: "Перерыв", travel: "Дорога", other: "Прочее", vacation: "Отпуск", sick: "Больничный", dayoff: "Выходной" };

async function renderShiftsTab(body, data) {
  const pid = data.project.id;
  const [shiftsData, timeData] = await Promise.all([
    api(`/api/projects/${pid}/shifts`).catch(() => ({ shifts: [] })),
    api(`/api/projects/${pid}/time-entries`).catch(() => ({ entries: [], total_minutes: 0 })),
  ]);
  const shifts = shiftsData.shifts || [];
  const entries = timeData.entries || [];
  const fmtMin = m => `${Math.floor(m / 60)} ч ${m % 60} мин`;
  body.innerHTML = `
    <div class="toolbar-row">
      <button class="btn btn-primary" id="shift-btn">Назначить смену</button>
      <button class="btn btn-ghost" id="time-btn">Добавить время</button>
      <a class="btn btn-ghost" href="/api/projects/${pid}/timesheet/export.csv">Экспорт таймшита (CSV)</a>
      <span class="muted small">Всего учтено: <b>${fmtMin(timeData.total_minutes || 0)}</b> по объекту.</span>
    </div>
    <h3>Смены</h3>
    ${shifts.length ? shifts.map(sh => `
      <div class="card doc-row"><div><b>${esc(sh.user_name)}</b> · ${fmtDate(sh.work_date)} · ${esc(sh.start_time)}–${esc(sh.end_time)}${sh.is_night ? badge("ночная", "b-wait") : ""} <span class="muted small">(${fmtMin(sh.duration_minutes || 0)})</span>
        ${sh.note ? `<div class="muted small">${esc(sh.note)}</div>` : ""}</div>
        <div class="actions"><button class="btn btn-bad btn-sm" data-del-shift="${sh.id}">Удалить</button></div></div>`).join("")
      : `<div class="card empty"><p>Смен пока нет. Назначьте смену сотруднику кнопкой выше.</p></div>`}
    <h3>Учёт времени</h3>
    ${entries.length ? entries.map(t => `
      <div class="card doc-row"><div><b>${esc(t.user_name)}</b> · ${fmtDate(t.work_date)} · ${fmtMin(t.minutes)} (${esc(TIME_KIND_LABELS[t.kind] || t.kind)})
        ${t.note ? `<div class="muted small">${esc(t.note)}</div>` : ""}</div>
        <div class="actions"><button class="btn btn-bad btn-sm" data-del-time="${t.id}">Удалить</button></div></div>`).join("")
      : `<div class="card empty"><p>Записей времени пока нет.</p></div>`}`;
  document.getElementById("shift-btn").onclick = () => openShiftModal(data);
  document.getElementById("time-btn").onclick = () => openTimeModal(data, true);
  body.querySelectorAll("[data-del-shift]").forEach(b => b.onclick = async () => {
    if (!confirm("Удалить смену?")) return;
    busy(b, true);
    try { await api(`/api/shifts/${b.dataset.delShift}`, { method: "DELETE" }); toast("Смена удалена"); renderShiftsTab(body, data); }
    catch (err) { busy(b, false); toast(err.message, "error"); }
  });
  body.querySelectorAll("[data-del-time]").forEach(b => b.onclick = async () => {
    if (!confirm("Удалить запись времени?")) return;
    busy(b, true);
    try { await api(`/api/time-entries/${b.dataset.delTime}`, { method: "DELETE" }); toast("Запись удалена"); renderShiftsTab(body, data); }
    catch (err) { busy(b, false); toast(err.message, "error"); }
  });
}

function openShiftModal(data) {
  const pid = data.project.id;
  const people = [...(data.foremen || []), ...(state.me ? [state.me] : [])];
  const m = openModal(`
    <h2>Назначить смену</h2><div id="sh-err"></div>
    <form id="sh-form">
      <label>Сотрудник<select name="user_id" required>
        ${people.map(u => `<option value="${u.id}">${esc(u.name)}</option>`).join("")}</select></label>
      <label>Дата<input type="date" name="work_date" required></label>
      <label>Начало<input type="time" name="start_time" value="08:00"></label>
      <label>Конец<input type="time" name="end_time" value="17:00"></label>
      <p class="muted small">Ночная смена: укажите конец раньше начала, например 20:00–08:00 — смена пройдёт через полночь.</p>
      <label>Заметка<input name="note" placeholder="например, бригада А, объект с 8:00"></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="sh-cancel">Отмена</button>
      <button type="submit" class="btn btn-primary">Назначить</button></div>
    </form>`);
  const f = m.querySelector("#sh-form");
  f.work_date.value = new Date().toISOString().slice(0, 10);
  m.querySelector("#sh-cancel").onclick = closeModal;
  f.onsubmit = async e => {
    e.preventDefault();
    const btn = f.querySelector("button[type=submit]"); busy(btn, true);
    try {
      await api(`/api/projects/${pid}/shifts`, { method: "POST", body: {
        user_id: Number(f.user_id.value), work_date: f.work_date.value,
        start_time: f.start_time.value, end_time: f.end_time.value, note: f.note.value } });
      closeModal(); toast("Смена назначена"); renderProject(pid);
    } catch (err) { busy(btn, false); setBanner(m, err.message + " Поля сохранены."); }
  };
}

function openTimeModal(data, ownerMode) {
  const pid = data.project.id;
  const isForemanSelf = !ownerMode;
  const people = isForemanSelf ? [state.me] : [...(data.foremen || []), ...(state.me ? [state.me] : [])];
  const m = openModal(`
    <h2>Добавить время</h2><div id="tm-err"></div>
    <form id="tm-form">
      ${isForemanSelf ? "" : `<label>Сотрудник<select name="user_id" required>${people.map(u => `<option value="${u.id}">${esc(u.name)}</option>`).join("")}</select></label>`}
      <label>Объект<select name="project_id" required>
        ${(data.projects || []).map(p => `<option value="${p.id}" ${p.id === pid ? "selected" : ""}>${esc(p.name)}</option>`).join("") || `<option value="${pid}">${esc(data.project.name)}</option>`}
      </select></label>
      <label>Дата<input type="date" name="work_date" required></label>
      <label>Минут<input name="minutes" inputmode="numeric" placeholder="например, 480" required></label>
      <label>Вид<select name="kind">
        <option value="work">Работа</option><option value="break">Перерыв</option>
        <option value="travel">Дорога</option><option value="other">Прочее</option>
        <option value="vacation">Отпуск</option><option value="sick">Больничный</option><option value="dayoff">Выходной</option></select></label>
      <label>Заметка<input name="note"></label>
      <div class="modal-actions"><button type="button" class="btn btn-ghost" id="tm-cancel">Отмена</button>
      <button type="submit" class="btn btn-primary">Добавить</button></div>
    </form>`);
  const f = m.querySelector("#tm-form");
  f.work_date.value = new Date().toISOString().slice(0, 10);
  m.querySelector("#tm-cancel").onclick = closeModal;
  f.onsubmit = async e => {
    e.preventDefault();
    const btn = f.querySelector("button[type=submit]"); busy(btn, true);
    const targetPid = Number(f.project_id.value || pid);
    try {
      await api(`/api/projects/${targetPid}/time-entries`, { method: "POST", body: {
        user_id: isForemanSelf ? state.me.id : Number(f.user_id.value),
        work_date: f.work_date.value, minutes: f.minutes.value, kind: f.kind.value, note: f.note.value } });
      closeModal(); toast("Время добавлено");
      if (ownerMode) renderProject(pid); else renderForeman();
    } catch (err) { busy(btn, false); setBanner(m, err.message + " Поля сохранены."); }
  };
}

/* ---------- владелец: справочник расценок ---------- */

async function renderPriceBook() {
  const data = await api("/api/price-book");
  const items = data.items || [];
  const bySection = {};
  items.forEach(it => {
    const sec = it.section || "Без раздела";
    if (!bySection[sec]) bySection[sec] = [];
    bySection[sec].push(it);
  });
  const row = it => `
    <tr>
      <td>${esc(it.name)}${it.norm_code ? `<div class="muted small">Код нормы: ${esc(it.norm_code)}${it.norm_source ? ` · ${esc(it.norm_source)}` : ""}</div>` : ""}${it.note ? `<div class="muted small">${esc(it.note)}</div>` : ""}</td>
      <td>${esc(it.unit)}</td>
      <td class="num">${qty(it.qty_milli)}</td>
      <td class="num">${money(it.price_kop)}</td>
      <td class="num"><b>${money(it.amount_kop)}</b></td>
      <td><button class="btn btn-bad btn-sm" data-pb-del="${it.id}">Удалить</button></td>
    </tr>`;
  app.innerHTML = shell(`
    <h1>Справочник расценок</h1>
    <p class="muted">Общая база компании: позиции с единицами и ставками. Из справочника позиции добавляются
    в смету любого объекта одной кнопкой (вкладка «Смета» → «Из справочника расценок»), а в сам справочник
    они попадают вручную или кнопкой «В справочник» из сметы.</p>
    <div class="toolbar-row">
      <button class="btn btn-primary" id="pb-new">Добавить позицию</button>
      <label style="margin:0;flex:1;min-width:180px">Поиск<input id="pb-q" placeholder="название, раздел или код нормы"></label>
    </div>
    <div id="pb-body">
    ${items.length ? Object.entries(bySection).map(([sec, list]) => `
      <h3>${esc(sec)}</h3>
      <div class="card table-wrap"><table>
        <thead><tr><th>Наименование</th><th>Ед.</th><th class="num">Количество</th><th class="num">Цена</th><th class="num">Сумма</th><th></th></tr></thead>
        <tbody>${list.map(row).join("")}</tbody></table></div>`).join("")
      : `<div class="card empty"><h3>Справочник пуст</h3>
         <p>Следующий шаг: добавьте первую позицию кнопкой выше или сохраните позицию из сметы кнопкой «В справочник».</p></div>`}
    </div>`);
  bindShell();
  document.getElementById("pb-new").onclick = openPriceBookModal;
  const q = document.getElementById("pb-q");
  q.oninput = async () => {
    const d = await api(`/api/price-book?q=${encodeURIComponent(q.value)}`);
    const list = d.items || [];
    document.getElementById("pb-body").innerHTML = list.length
      ? `<div class="card table-wrap"><table>
          <thead><tr><th>Наименование</th><th>Ед.</th><th class="num">Количество</th><th class="num">Цена</th><th class="num">Сумма</th><th></th></tr></thead>
          <tbody>${list.map(row).join("")}</tbody></table></div>`
      : `<div class="card empty"><p>Ничего не нашлось по запросу «${esc(q.value)}».</p></div>`;
    bindPbDeletes();
  };
  function bindPbDeletes() {
    app.querySelectorAll("[data-pb-del]").forEach(b => b.onclick = async () => {
      busy(b, true);
      try {
        await api(`/api/price-book/${b.dataset.pbDel}`, { method: "DELETE" });
        toast("Позиция удалена из справочника"); renderPriceBook();
      } catch (err) {
        busy(b, false); toast(err.message, "error");
      }
    });
  }
  bindPbDeletes();
}

function openPriceBookModal() {
  const m = openModal(`
    <h2>Позиция справочника расценок</h2>
    <div id="pb-err"></div>
    <form id="pb-form">
      <label>Наименование<input name="name" placeholder="например, Кладка перегородок из газоблока" required></label>
      <label>Единица<input name="unit" placeholder="м², м, шт, т" required></label>
      <label>Количество<input name="qty" inputmode="decimal" placeholder="по умолчанию 1"></label>
      <label>Цена за единицу, ₽<input name="price" inputmode="decimal" placeholder="например, 1500" required></label>
      <label>Раздел<input name="section" placeholder="например, Отделочные работы"></label>
      <label>Заметка<input name="note"></label>
      <label>Код нормы (ФСНБ/ГЭСН)<input name="norm_code" placeholder="например, 01-01-001-01" maxlength="40"></label>
      <label>Источник нормы<input name="norm_source" placeholder="например, ФСНБ-2022, ФГИС ЦС" maxlength="300"></label>
      <div class="modal-actions">
        <button type="button" class="btn btn-ghost" id="pb-cancel">Отмена</button>
        <button type="submit" class="btn btn-primary">Добавить в справочник</button>
      </div>
    </form>`);
  m.querySelector("#pb-cancel").onclick = closeModal;
  m.querySelector("#pb-form").onsubmit = async e => {
    e.preventDefault();
    const f = e.target, btn = f.querySelector("button[type=submit]");
    busy(btn, true);
    try {
      await api("/api/price-book", { method: "POST", body: {
        name: f.elements.name.value, unit: f.elements.unit.value, qty: f.elements.qty.value,
        price: f.elements.price.value, section: f.elements.section.value, note: f.elements.note.value,
        norm_code: f.elements.norm_code.value, norm_source: f.elements.norm_source.value } });
      closeModal(); toast("Позиция добавлена в справочник"); renderPriceBook();
    } catch (err) {
      busy(btn, false);
      setBanner(m, err.message + " Введённые поля сохранены.");
    }
  };
}


async function renderForemanPlans() {
  const tasksData = await api("/api/my/tasks");
  const projectIds = [...new Set((tasksData.tasks || []).map(t => t.project_id))];
  const blocks = [];
  for (const pid of projectIds) {
    const [filesData, snagsData] = await Promise.all([
      api(`/api/projects/${pid}/files`), api(`/api/projects/${pid}/snags`)]);
    const files = filesData.files || [];
    const plans = files.filter(f => f.kind === "plan" || f.kind === "photo");
    const models = files.filter(f => f.kind === "model3d");
    const snags = snagsData.snags || [];
    const projName = (tasksData.tasks.find(t => t.project_id === pid) || {}).project_name || `Объект №${pid}`;
    const byFile = {};
    snags.forEach(s => { (byFile[s.file_id] = byFile[s.file_id] || []).push(s); });
    blocks.push(`
      <h2>${esc(projName)}</h2>
      ${plans.length ? plans.map(f => `
        <div class="card">
          <h3 style="margin-top:0">${esc(f.name)}</h3>
          <div class="plan-wrap" data-fp-plan="${f.id}">
            <img src="/api/files/${f.id}" alt="${esc(f.name)}">
            ${(byFile[f.id] || []).map((s, i) => `
              <button type="button" class="snag-pin snag-${s.status}" style="left:${s.x * 100}%;top:${s.y * 100}%"
                data-fp-snag="${s.id}" title="${esc(s.title)}">${i + 1}</button>`).join("")}
          </div>
          <div class="snag-list">
            ${(byFile[f.id] || []).map((s, i) => `
              <div class="doc-row" style="padding:6px 0">
                <div><b>${i + 1}. ${esc(s.title)}</b> ${badge(SNAG_STATUS_LABELS[s.status] || s.status, s.status === "open" ? "b-bad" : s.status === "fixed" ? "b-part" : "b-ok")}
                  <div class="muted small">${esc(s.author_name)} · ${fmtDate(s.created_at)}${s.comment ? ` · ${esc(s.comment)}` : ""}</div></div>
              </div>`).join("") || `<p class="muted small">Отметок пока нет — нажмите на план, чтобы указать дефект.</p>`}
          </div>
        </div>`).join("")
        : `<div class="card empty"><p>Планов на этом объекте пока нет — владелец загрузит их позже.</p></div>`}
      ${models.length ? `<div class="card"><h3 style="margin-top:0">3D-модели</h3>
        ${models.map(f => `<div class="doc-row" style="padding:4px 0"><span>${esc(f.name)}</span>
          <a class="btn btn-ghost btn-sm" href="/api/files/${f.id}" target="_blank" rel="noopener">Скачать модель</a></div>`).join("")}</div>` : ""}
    `);
  }
  app.innerHTML = shell(`
    <h1>Чертежи объектов</h1>
    <p class="muted">Планы ваших объектов. Нажмите на план, чтобы отметить дефект (snag) прямо на месте.
    Отметка появится у владельца на вкладке «Чертежи и дефекты».</p>
    ${blocks.join("") || `<div class="card empty"><h3>Задач пока нет</h3>
      <p>Когда владелец назначит вам задачу, чертежи её объекта появятся здесь.</p></div>`}`);
  bindShell();
  app.querySelectorAll("[data-fp-plan]").forEach(wrap => {
    wrap.onclick = e => {
      if (e.target.closest(".snag-pin")) return;
      const rect = wrap.getBoundingClientRect();
      const x = Math.min(1, Math.max(0, (e.clientX - rect.left) / rect.width));
      const y = Math.min(1, Math.max(0, (e.clientY - rect.top) / rect.height));
      const fid = Number(wrap.dataset.fpPlan);
      const fakeFile = { id: fid, name: "план объекта" };
      const m = openModal(`
        <h2>Отметить дефект</h2>
        <div id="fp-err"></div>
        <form id="fp-form">
          <label>Что не так<input name="title" placeholder="например, трещина в перегородке" required></label>
          <label>Комментарий<textarea name="comment" rows="3"></textarea></label>
          <div class="modal-actions">
            <button type="button" class="btn btn-ghost" id="fp-cancel">Отмена</button>
            <button type="submit" class="btn btn-primary">Поставить отметку</button>
          </div>
        </form>`);
      m.querySelector("#fp-cancel").onclick = closeModal;
      m.querySelector("#fp-form").onsubmit = async ev => {
        ev.preventDefault();
        const f = ev.target, btn = f.querySelector("button[type=submit]");
        busy(btn, true);
        try {
          await api("/api/snags", { method: "POST", body: {
            file_id: fid, x, y, title: f.elements.title.value, comment: f.elements.comment.value } });
          closeModal(); toast("Отметка дефекта поставлена");
          renderForemanPlans();
        } catch (err) {
          busy(btn, false);
          setBanner(m, err.message + " Введённые поля сохранены.");
        }
      };
      m.querySelector("input[name=title]").focus();
    };
  });
}

/* ---------- роутер ---------- */

async function loadMe() {
  const data = await api("/api/me");
  state.me = data.user;
  state.company = data.company || null;
}

async function render() {
  try {
    if (!state.me) await loadMe();
    const hash = location.hash || "";
    if (!state.me) { renderLogin(); return; }
    if (state.me.role === "foreman") {
      if (hash.startsWith("#/plans")) { await renderForemanPlans(); return; }
      if (hash.startsWith("#/project") || hash.startsWith("#/overview")) {
        location.hash = "#/my"; return;
      }
      await renderForeman(); return;
    }
    if (hash.startsWith("#/pricebook")) { await renderPriceBook(); return; }
    if (hash.startsWith("#/company")) { await renderCompany(); return; }
    if (hash.startsWith("#/journal")) { await renderJournal(); return; }
    const pm = hash.match(/^#\/project\/(\d+)/);
    if (pm) { await renderProject(Number(pm[1])); return; }
    await renderOverview();
  } catch (e) {
    if (e.status === 401) { state.me = null; renderLogin(); return; }
    app.innerHTML = `<main class="wrap"><div class="card">${banner(e.message)}
      <button class="btn btn-ghost" onclick="location.reload()">Обновить страницу</button></div></main>`;
  }
}

window.addEventListener("hashchange", render);
render();

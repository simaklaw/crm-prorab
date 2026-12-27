/* СтройCRM — клиент. Без внешних библиотек, шрифтов и аналитики. */
"use strict";

const state = {
  me: null, company: null,
  project: null, tab: "estimate",
  voice: null,
  recorder: null, recChunks: [], recBlob: null, recStream: null,
};

const app = document.getElementById("app");
const modalRoot = document.getElementById("modal-root");

/* ---------- утилиты ---------- */

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function money(kop) {
  const rub = Math.floor(kop / 100), k = kop % 100;
  const s = rub.toLocaleString("ru-RU");
  return k === 0 ? `${s} ₽` : `${s},${String(k).padStart(2, "0")} ₽`;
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
  modalRoot.innerHTML = `<div class="overlay"><div class="modal" role="dialog">${html}</div></div>`;
  const overlay = modalRoot.querySelector(".overlay");
  overlay.addEventListener("click", e => { if (e.target === overlay) closeModal(); });
  return modalRoot.querySelector(".modal");
}

function closeModal() { modalRoot.innerHTML = ""; }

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

function shell(content, opts = {}) {
  const u = state.me;
  const roleLabel = u.role === "owner" ? "Владелец" : "Прораб";
  const nav = u.role === "owner"
    ? `<a href="#/overview" class="navlink">Обзор и объекты</a>
       <a href="#/company" class="navlink">Компания</a>
       <a href="#/journal" class="navlink">Журнал действий</a>` : "";
  return `
  <header class="top">
    <div class="wrap top-in">
      <div class="brand"><span class="logo">▲</span> CRM Прораб</div>
      <nav class="topnav">${nav}</nav>
      <div class="who">
        <span class="who-name">${esc(u.name)} ${badge(roleLabel, u.role === "owner" ? "b-owner" : "b-foreman")}</span>
        <button class="btn btn-ghost btn-sm" id="logout">Выйти</button>
      </div>
    </div>
  </header>
  <main class="wrap">${content}</main>
  <footer class="wrap foot">Локальная демо-CRM. Данные хранятся в SQLite на этом компьютере.</footer>`;
}

function bindShell() {
  const b = document.getElementById("logout");
  if (b) b.onclick = async () => {
    await api("/api/logout", { method: "POST" });
    state.me = null; location.hash = "#/login"; render();
  };
}

/* ---------- вход ---------- */

function renderLogin(errMsg, keep) {
  app.innerHTML = `
  <main class="login-wrap">
    <div class="card login-card">
      <div class="brand big"><span class="logo">▲</span> CRM Прораб</div>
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
  const cards = data.projects.map(p => `
    <a class="card project-card" href="#/project/${p.id}">
      <div class="pc-head"><h3>🏠 ${esc(p.name)}</h3>
        ${p.pending_reports ? badge(`${p.pending_reports} на приёмку`, "b-wait") : ""}</div>
      ${p.estimate_total_kop ? `<div class="progress" title="Выставлено ${p.estimate_total_kop ? Math.round(p.invoiced_total_kop * 100 / p.estimate_total_kop) : 0}% сметы">
        <div class="progress-fill" style="width:${Math.min(100, Math.round(p.invoiced_total_kop * 100 / Math.max(1, p.estimate_total_kop)))}%"></div></div>` : ""}
      <div class="muted small">${esc(p.address)}</div>
      <div class="kv">
        <div><span class="muted">Стоимость сметы</span><b>${money(p.estimate_total_kop)}</b></div>
        <div><span class="muted">Выставлено счетов</span><b>${money(p.invoiced_total_kop)}</b></div>
        <div><span class="muted">Позиций сметы</span><b>${p.items_count}</b></div>
        <div><span class="muted">Задач</span><b>${p.tasks_count}</b></div>
      </div>
      <span class="btn btn-ghost btn-sm">Открыть объект →</span>
    </a>`).join("");
  app.innerHTML = shell(`
    <h1>Обзор</h1>
    <div class="stats">
      <div class="stat card"><span class="muted">Стоимость сметы (все объекты)</span><b>${money(totalEst)}</b></div>
      <div class="stat card"><span class="muted">Принято работ</span><b>${money(totalAcc)}</b></div>
      <div class="stat card"><span class="muted">Выставлено счетов</span><b>${money(totalInv)}</b></div>
      <div class="stat card"><span class="muted">Принято, но ещё не выставлено</span><b>${money(totalUnb)}</b></div>
    </div>
    <div class="toolbar-row"><h2 style="margin:0">Объекты</h2>
      <button class="btn btn-primary btn-sm" id="new-project">+ Новый объект</button></div>
    <div class="grid">${cards || `<div class="card empty"><h3>Объектов пока нет</h3>
      <p>Следующий шаг: создайте первый объект кнопкой «Новый объект» выше.</p></div>`}</div>`);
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
  state.project = data;
  const p = data.project;
  const tabs = [
    ["estimate", `Смета (${data.estimate.length})`],
    ["tasks", `Задачи (${data.tasks.length})`],
    ["reports", `Отчёты (${data.reports.filter(r => r.status === "submitted").length} на приёмку)`],
    ["docs", `Акты и счета (${data.documents.length})`],
  ];
  app.innerHTML = shell(`
    <div class="crumbs"><a href="#/overview">← Объекты</a></div>
    <h1>🏠 ${esc(p.name)}</h1>
    <div class="muted">${esc(p.address)}</div>
    <div class="toolbar-row"><button class="btn btn-ghost btn-sm" id="edit-project">Изменить объект</button></div>
    <div class="stats">
      <div class="stat card"><span class="muted">Стоимость сметы</span><b>${money(data.estimate_total_kop)}</b></div>
      <div class="stat card"><span class="muted">Принято работ</span><b>${money(data.accepted_total_kop || 0)}</b></div>
      <div class="stat card"><span class="muted">Сумма выставленных счетов</span><b>${money(data.invoiced_total_kop)}</b></div>
      <div class="stat card"><span class="muted">Принято, но ещё не выставлено</span><b>${money(data.unbilled_kop || 0)}</b></div>
    </div>
    <div class="tabs">${tabs.map(([k, label]) =>
      `<button class="tab ${state.tab === k ? "active" : ""}" data-tab="${k}">${esc(label)}</button>`).join("")}
    </div>
    <section id="tab-body"></section>`);
  bindShell();
  document.getElementById("edit-project").onclick = () => openEditProjectModal(data);
  app.querySelectorAll(".tab").forEach(b => b.onclick = () => {
    state.tab = b.dataset.tab; renderProject(pid);
  });
  const body = document.getElementById("tab-body");
  if (state.tab === "estimate") renderEstimateTab(body, data);
  if (state.tab === "tasks") renderTasksTab(body, data);
  if (state.tab === "reports") renderReportsTab(body, data);
  if (state.tab === "docs") renderDocsTab(body, data);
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
      <td class="num">${qty(it.qty_milli)}</td>
      <td class="num">${money(it.price_kop)}</td>
      <td class="num"><b>${money(it.amount_kop)}</b></td>
      <td><button class="btn btn-ghost btn-sm" data-edit="${it.id}">Изменить ставку</button></td>
    </tr>`).join("");
  body.innerHTML = `
    <div class="toolbar-row">
      <button class="btn btn-primary" id="import-btn">Загрузить смету (CSV / XLSX)</button>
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
  body.querySelectorAll("[data-edit]").forEach(b => b.onclick = () => {
    const it = data.estimate.find(x => x.id === Number(b.dataset.edit));
    openEditItemModal(it, data.project.id);
  });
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
      renderProject(pid);
    } catch (e) {
      busy(btn, false);
      setBanner(m, e.message + " Заполненные поля и файл сохранены — исправьте ошибки и повторите.");
    }
  }
}

/* ---------- задачи ---------- */

function renderTasksTab(body, data) {
  const cards = data.tasks.map(t => `
    <div class="card">
      <div class="pc-head"><h3>${esc(t.item_name)}</h3>${taskDueBadge(t)}</div>
      <div class="muted small">Прораб: ${esc(t.assignee_name)} · ставка сметы: ${money(t.price_kop)} / ${esc(t.unit)}</div>
      ${progressBar(t.progress_pct, t.overdue)}
      <div class="kv four">
        <div><span class="muted">План</span><b>${qty(t.plan_milli)} ${esc(t.unit)}</b></div>
        <div><span class="muted">Сдано</span><b>${qty(t.submitted_milli)} ${esc(t.unit)}</b></div>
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
      <label>Срок<input type="date" name="due" required></label>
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
  f.item.onchange = () => {
    const it = data.estimate.find(x => x.id === Number(f.item.value));
    m.querySelector("#item-info").textContent = it
      ? `Единица и ставка берутся из сметы: ${it.unit}, ${money(it.price_kop)} за ${it.unit}.`
      : "";
    m.querySelector("#plan-unit").textContent = it ? `(${it.unit})` : "";
    if (it && !f.plan.value) f.plan.value = qty(it.qty_milli).replace(/\s/g, "");
  };
  m.querySelector("#cancel").onclick = closeModal;
  f.onsubmit = async e => {
    e.preventDefault();
    const btn = f.querySelector("button[type=submit]");
    busy(btn, true);
    try {
      await api(`/api/projects/${pid}/tasks`, { method: "POST", body: {
        estimate_item_id: Number(f.item.value), assignee_id: Number(f.assignee.value),
        due_date: f.due.value, plan_qty: f.plan.value } });
      closeModal(); toast("Задача создана"); state.tab = "tasks"; renderProject(pid);
    } catch (err) {
      busy(btn, false);
      setBanner(m, err.message + " Заполненные поля сохранены.");
    }
  };
}

/* ---------- отчёты и приёмка ---------- */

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
      <div>Сдано: <b>${qty(r.qty_milli)} ${esc(r.unit)}</b>${r.comment ? ` · «${esc(r.comment)}»` : ""}</div>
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

/* ---------- документы ---------- */

function renderDocsTab(body, data) {
  const billable = data.reports.filter(r =>
    r.status === "accepted" && r.accepted_milli > r.invoiced_milli);
  const acts = data.documents.filter(d => d.kind === "act");
  const invoices = data.documents.filter(d => d.kind === "invoice");
  const docRow = d => `
    <div class="card doc-row">
      <div>
        <b>${esc(d.number)}</b> ${badge(d.kind === "act" ? "Акт" : "Счёт", d.kind === "act" ? "b-ok" : "b-part")}
        <div class="muted small">${fmtDate(d.created_at)} · ${money(d.total_kop)}</div>
      </div>
      <a class="btn btn-ghost btn-sm" href="/documents/${d.id}/print" target="_blank" rel="noopener">Открыть и печать</a>
    </div>`;
  body.innerHTML = `
    <div class="toolbar-row">
      <button class="btn btn-primary" id="doc-btn" ${billable.length ? "" : "disabled"}>
        Выставить акт и счёт</button>
      <span class="muted small">${billable.length
        ? `Принятых работ, готовых к выставлению: ${billable.length}`
        : "Выставлять можно только принятые и ещё не выставленные работы"}</span>
    </div>
    ${data.documents.length ? `
      <h3>Акты (${acts.length})</h3>${acts.map(docRow).join("")}
      <h3>Счета (${invoices.length})</h3>${invoices.map(docRow).join("")}`
    : `<div class="card empty"><h3>Документов пока нет</h3>
       <p>Следующий шаг: примите отчёт прораба (полностью или частично), затем выставьте акт и счёт
       из принятых работ. Ставка предлагается из сметы, её можно ввести вручную.</p></div>`}`;
  document.getElementById("doc-btn").onclick = () => openDocumentsModal(data, billable);
}

function openDocumentsModal(data, billable) {
  const pid = data.project.id;
  const requestId = (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2));
  const m = openModal(`
    <h2>Акт и счёт из принятых работ</h2>
    <p class="muted small">Ставка подставляется из сметы; владелец может ввести её вручную.
    Ставка и объём фиксируются в документе — поздняя правка сметы не изменит этот счёт.
    Акт и счёт создаются одной транзакцией; повторный запрос не выставит работу дважды.</p>
    <div id="doc-err"></div>
    <form id="doc-form">
      ${billable.map(r => {
        const remain = r.accepted_milli - r.invoiced_milli;
        const rate = (r.price_kop / 100).toFixed(2).replace(".", ",").replace(",00", "");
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
        body: { request_id: requestId, lines } });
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
  const taskCards = tasks.map(t => `
    <div class="card task-card">
      <div class="pc-head"><h3>${esc(t.item_name)}</h3>${taskDueBadge(t)}</div>
      <div class="muted small">Объект: ${esc(t.project_name)}</div>
      ${progressBar(t.progress_pct, t.overdue)}
      <div class="kv four">
        <div><span class="muted">План</span><b>${qty(t.plan_milli)} ${esc(t.unit)}</b></div>
        <div><span class="muted">Сдано</span><b>${qty(t.submitted_milli)} ${esc(t.unit)}</b></div>
        <div><span class="muted">Принято</span><b>${qty(t.accepted_milli)} ${esc(t.unit)}</b></div>
        <div><span class="muted">Осталось</span><b>${qty(Math.max(0, t.remaining_milli))} ${esc(t.unit)}</b></div>
      </div>
      <button class="btn btn-primary btn-block" data-submit-task="${t.id}">Сдать работу</button>
    </div>`).join("");

  const history = reportsData.reports.map(r => `
    <div class="card">
      <div class="pc-head"><b>${esc(r.item_name)}</b>${reportBadge(r)}</div>
      <div class="muted small">${esc(r.project_name)} · ${fmtDate(r.created_at)} · отчёт №${r.id}</div>
      <div>Сдано: <b>${qty(r.qty_milli)} ${esc(r.unit)}</b>${r.comment ? ` · «${esc(r.comment)}»` : ""}</div>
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
    <div class="card" id="report-card">
      <div id="rep-err"></div>
      <form id="report-form">
        <label>Задача
          <select name="task" required>
            ${tasks.map(t => `<option value="${t.id}">${esc(t.item_name)} — ${esc(t.project_name)} (осталось ${qty(Math.max(0, t.remaining_milli))} ${esc(t.unit)})</option>`).join("")}
          </select></label>
        <label>Сколько сделано, <span id="rep-unit"></span>
          <input name="qty" inputmode="decimal" placeholder="например, 45" required></label>
        <label>Комментарий (можно отредактировать после расшифровки)
          <textarea name="comment" rows="3" placeholder="например, Второй этаж"></textarea></label>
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
    <h2>История моих отчётов</h2>
    ${history || `<div class="card empty"><p>Отчётов пока нет. Сдайте первую работу — статус появится здесь.</p></div>`}`);
  bindShell();

  if (!tasks.length) return;
  const form = document.getElementById("report-form");
  const unitSpan = document.getElementById("rep-unit");
  function syncUnit() {
    const t = tasks.find(x => x.id === Number(form.task.value));
    unitSpan.textContent = t ? t.unit : "";
  }
  form.task.onchange = syncUnit; syncUnit();
  app.querySelectorAll("[data-submit-task]").forEach(b => b.onclick = () => {
    form.task.value = b.dataset.submitTask; syncUnit();
    document.getElementById("submit-anchor").scrollIntoView({ behavior: "smooth" });
    form.qty.focus();
  });

  setupVoice(form);

  form.onsubmit = async e => {
    e.preventDefault();
    const btn = document.getElementById("rep-submit");
    busy(btn, true, "Отправляем…");
    try {
      await api("/api/reports", { method: "POST", body: {
        task_id: Number(form.task.value), qty: form.qty.value, comment: form.comment.value } });
      toast("Отчёт отправлен на приёмку владельцу");
      renderForeman();
    } catch (err) {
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
  const [meData, teamData] = await Promise.all([api("/api/me"), api("/api/team")]);
  const c = meData.company || {};
  const users = teamData.users || [];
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
    <div class="toolbar-row"><h2 style="margin:0">Команда</h2>
      <button class="btn btn-primary btn-sm" id="new-user">+ Добавить сотрудника</button></div>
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
      if (hash.startsWith("#/project") || hash.startsWith("#/overview")) {
        location.hash = "#/my"; return;
      }
      await renderForeman(); return;
    }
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

let CONFIG = null;
let currentGroup = null;
let currentMachine = null;
let refreshTimer = null;
let allRows = [];
let lastSignature = "";

const $ = (selector) => document.querySelector(selector);

const FALLBACK_HEADERS = [
  "CLIENTE", "SEQ.", "CÓD. INTERNO", "DESCRIÇÃO", "OP", "OP- ORDEM",
  "LOTE PLAN", "LOTE REAL", "SALDO", "MATERIAL", "PESO PEÇA", "CONSUMO",
  "MO", "PÇS/HR", "HRS NEC.", "PRODUÇÃO 24H", "FALTA", "OBSERVAÇÃO ADICIONAL",
  "MOTIVO", "DESCRITIVO"
];

async function api(url) {
  const response = await fetch(url, {
    cache: "no-store",
    headers: { "Cache-Control": "no-cache" }
  });

  let payload = null;
  try {
    payload = await response.json();
  } catch (_) {
    throw new Error(`Resposta inválida do servidor (HTTP ${response.status})`);
  }

  if (!response.ok || payload.ok === false) {
    throw new Error(payload.error || `HTTP ${response.status}`);
  }

  return payload;
}

function setOnline(isOnline) {
  for (const id of ["connection", "connection2"]) {
    const element = document.getElementById(id);
    if (!element) continue;

    element.className = isOnline ? "online" : "offline";
    element.textContent = isOnline ? "● ONLINE" : "● SEM CONEXÃO";
  }
}

function show(id) {
  document.querySelectorAll("main > section").forEach((section) => {
    section.classList.add("hidden");
  });

  const target = document.getElementById(id);
  if (target) target.classList.remove("hidden");
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

// Colunas cujo valor numérico deve ser arredondado (sem casas decimais).
const ROUND_HEADERS = ["CONSUMO", "PÇS/HR", "HRS NEC.", "PRODUÇÃO 24H"];

// Detecta datas/horas em formato ISO (ex.: 2026-09-15T14:30:00), para trocar
// o separador "T" por espaço. Isso NÃO afeta textos comuns que apenas
// contêm a letra "T" (ex.: "TORNO", "TESTE"), diferente do comportamento antigo.
const ISO_DATETIME_PATTERN = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/;

function formatValue(header, value) {
  if (value === null || value === undefined || value === "") return "";

  // Estas três colunas devem aparecer sempre sem casas decimais,
  // inclusive quando o valor vier do CSV como texto.
  if (ROUND_HEADERS.includes(header)) {
    const numericValue = Number(String(value).replace(",", "."));
    if (Number.isFinite(numericValue)) {
      return String(Math.round(numericValue));
    }
  }

  if (typeof value === "number") {
    return new Intl.NumberFormat("pt-BR", {
      maximumFractionDigits: 3
    }).format(value);
  }

  const text = String(value);

  if (ISO_DATETIME_PATTERN.test(text)) {
    return escapeHtml(text.replace("T", " "));
  }

  return escapeHtml(text);
}

function cellClass(header, value) {
  if (value === null || value === undefined || value === "") return "";

  if ([
    "SEQ.", "OP", "LOTE PLAN", "LOTE REAL", "SALDO",
    "PESO PEÇA", "CONSUMO", "MO", "PÇS/HR", "HRS NEC.", "PRODUÇÃO 24H"
  ].includes(header)) {
    return "num";
  }

  if (header === "FALTA") return "date";

  return "";
}

function renderTable() {
  const query = ($("#filter")?.value || "").trim().toLowerCase();
  const showEmpty = $("#show-empty")?.checked;

  const headers = allRows.length
    ? Object.keys(allRows[0]).filter((header) => !header.startsWith("_"))
    : FALLBACK_HEADERS;

  const filtered = allRows.filter((row) => {
    const hasData = headers.some(
      (header) => row[header] !== null && row[header] !== undefined && row[header] !== ""
    );

    if (!showEmpty && !hasData) return false;
    if (!query) return true;

    return Object.entries(row)
      .filter(([key]) => !key.startsWith("_"))
      .some(([, value]) => String(value ?? "").toLowerCase().includes(query));
  });

  $("#grid thead").innerHTML =
    "<tr>" +
    headers.map((header) => `<th>${escapeHtml(header)}</th>`).join("") +
    "</tr>";

  const keyCount = new Map();
  $("#grid tbody").innerHTML = filtered.map((row) => {
    const rowColor = row._cor || "normal";
    const baseKey = rowKeyForCompare(row);
    const occurrence = (keyCount.get(baseKey) || 0) + 1;
    keyCount.set(baseKey, occurrence);
    return `<tr class="row-${escapeHtml(rowColor)}" data-k="${escapeHtml(baseKey + "#" + occurrence)}">` +
      headers.map((header) => {
        const value = row[header];
        const cls = cellClass(header, value);
        return `<td class="${cls}" data-h="${escapeHtml(header)}" data-v="${escapeHtml(String(value ?? ""))}">${formatValue(header, value)}</td>`;
      }).join("") +
      "</tr>";
  }).join("");

  $("#row-counter").textContent =
    `${filtered.length} item(ns) de ${allRows.length}`;
}

async function loadProduction() {
  if (!currentGroup || !currentMachine) return;

  try {
    const data = await api(
      `/api/production/${encodeURIComponent(currentGroup)}/${encodeURIComponent(currentMachine)}`
    );

    const signature = JSON.stringify([
      data.file_modified,
      data.last_update,
      data.row_count,
      data.rows
    ]);

    allRows = data.rows || [];

    $("#machine-title").textContent = data.machine || currentMachine;
    $("#source").textContent =
      `Aba ${data.sheet} • ${data.source_file} • ${data.row_count} itens`;

    $("#last-update").textContent = data.last_update || "não informado";
    $("#file-modified").textContent = data.file_modified || "—";

    if (signature !== lastSignature) {
      renderTable();
      lastSignature = signature;
    }

    $("#message").classList.add("hidden");
    setOnline(true);

  } catch (error) {
    setOnline(false);

    $("#message").textContent =
      `Não foi possível atualizar esta máquina: ${error.message}`;

    $("#message").classList.remove("hidden");
  }
}

function startRefresh() {
  clearInterval(refreshTimer);

  const seconds = Math.max(
    2,
    Number(CONFIG?.refresh_seconds || 5)
  );

  refreshTimer = setInterval(loadProduction, seconds * 1000);
}

function openGroup(group) {
  currentGroup = group.id;

  $("#group-title").textContent = group.nome;

  $("#machine-cards").innerHTML = group.maquinas.map((machine) => `
    <button class="card machine-card" data-machine="${escapeHtml(machine)}">
      <span class="name">${escapeHtml(machine)}</span>
      <span class="count">Abrir programação</span>
    </button>
  `).join("");

  document.querySelectorAll("#machine-cards .machine-card")
    .forEach((card) => {
      card.addEventListener("click", () =>
        openMachine(card.dataset.machine)
      );
    });

  show("machines");
}

function openMachine(machine) {
  currentMachine = machine;
  lastSignature = "";
  $("#filter").value = "";

  show("production");
  loadProduction();
  startRefresh();
}

function directMachineFromUrl() {
  const parts = location.pathname.split("/").filter(Boolean);

  if (parts.length !== 2 || !CONFIG) return false;

  const group = CONFIG.grupos.find(
    (item) => item.id === parts[0]
  );

  if (!group || !group.maquinas.includes(parts[1])) return false;

  currentGroup = group.id;
  currentMachine = parts[1];

  $("#filter").value = "";

  show("production");
  loadProduction();
  startRefresh();

  return true;
}

async function init() {
  try {
    CONFIG = await api("/api/config");

    $("#groups").innerHTML = CONFIG.grupos.map((group) => `
      <button class="card group-card" data-group="${escapeHtml(group.id)}">
        <span class="name">${escapeHtml(group.nome)}</span>
        <span class="count">${group.maquinas.length} máquinas cadastradas</span>
      </button>
    `).join("");

    CONFIG.grupos.forEach((group) => {
      const card = document.querySelector(
        `[data-group="${CSS.escape(group.id)}"]`
      );

      if (card) {
        card.addEventListener("click", () => openGroup(group));
      }
    });

    setOnline(true);

    if (!directMachineFromUrl()) {
      show("home");
    }

  } catch (error) {
    setOnline(false);
    show("home");

    $("#groups").innerHTML = `
      <div class="message">
        <strong>Não foi possível conectar ao servidor.</strong><br>
        ${escapeHtml(error.message)}
      </div>
    `;
  }
}

$("#back")?.addEventListener("click", () => {
  clearInterval(refreshTimer);
  show("home");
});

$("#back2")?.addEventListener("click", () => {
  clearInterval(refreshTimer);
  show("machines");
});

$("#filter")?.addEventListener("input", renderTable);
$("#show-empty")?.addEventListener("change", renderTable);

$("#fullscreen")?.addEventListener("click", async () => {
  try {
    if (!document.fullscreenElement) {
      await document.documentElement.requestFullscreen();
    } else {
      await document.exitFullscreen();
    }
  } catch (_) {}
});

init();

// ============================================================
// DASHBOARD PCP
// ============================================================
let dashboardData = null;
let dashboardDates = [];
let dashboardSelectedMachine = null;

function formatNumber(value) {
  if (value === null || value === undefined || value === "" || Number.isNaN(Number(value))) return "—";
  return new Intl.NumberFormat("pt-BR", { maximumFractionDigits: 3 }).format(Number(value));
}

function variationClass(value) {
  if (value === null || value === undefined || Number(value) === 0) return "neutral";
  return Number(value) > 0 ? "positive" : "negative";
}

function populateDashboardGroups() {
  const select = $("#dashboard-group");
  if (!select || !CONFIG) return;
  select.innerHTML = `<option value="all">Todos os setores</option>` + CONFIG.grupos.map(g =>
    `<option value="${escapeHtml(g.id)}">${escapeHtml(g.nome)}</option>`
  ).join("");
  populateDashboardMachines();
}

function populateDashboardMachines() {
  const groupId = $("#dashboard-group")?.value || "all";
  const select = $("#dashboard-machine");
  if (!select || !CONFIG) return;
  const groups = groupId === "all" ? CONFIG.grupos : CONFIG.grupos.filter(g => g.id === groupId);
  const machines = [...new Set(groups.flatMap(g => g.maquinas))];
  select.innerHTML = `<option value="all">Todas as máquinas</option>` + machines.map(m =>
    `<option value="${escapeHtml(m)}">${escapeHtml(m)}</option>`
  ).join("");
}

async function loadDashboardDates() {
  const data = await api("/api/dashboard/dates");
  dashboardDates = data.dates || [];
  const select = $("#dashboard-date");
  if (!select) return;
  select.innerHTML = dashboardDates.length
    ? dashboardDates.map(d => `<option value="${escapeHtml(d)}">${escapeHtml(d.split("-").reverse().join("/"))}</option>`).join("")
    : `<option value="">Nenhum snapshot disponível</option>`;
}

function renderDashboardMachines() {
  const container = $("#dashboard-machines");
  if (!container) return;
  const selectedGroup = $("#dashboard-group")?.value || "all";
  const selectedMachine = $("#dashboard-machine")?.value || "all";
  // Defesa adicional no frontend: mesmo que uma resposta antiga/fora de filtro
  // chegue ao navegador, nunca exibir máquinas de outro setor.
  const machines = (dashboardData?.machines || []).filter(m =>
    (selectedGroup === "all" || m.group_id === selectedGroup) &&
    (selectedMachine === "all" || m.machine === selectedMachine)
  );
  if (!machines.length) {
    container.innerHTML = `<div class="message">Não há snapshot para os filtros selecionados.</div>`;
    $("#dashboard-detail")?.classList.add("hidden");
    return;
  }

  container.innerHTML = machines.map((m) => {
    const cls = variationClass(m.variation_saldo);
    const encodedMachine = escapeHtml(m.machine);
    const encodedGroup = escapeHtml(m.group_id);
    return `<button class="dashboard-machine-card" data-dashboard-machine="${encodedMachine}" data-dashboard-group="${encodedGroup}">
      <div class="dashboard-machine-head">
        <strong>${escapeHtml(m.machine)}</strong>
        <span>${escapeHtml(m.group_name)}</span>
      </div>
      <div class="dashboard-values">
        <div class="dashboard-value"><span>06h</span><strong>${formatNumber(m.snapshot_saldo)}</strong></div>
        <div class="dashboard-value"><span>Atual</span><strong>${formatNumber(m.current_saldo)}</strong></div>
        <div class="dashboard-value"><span>Linhas</span><strong>${formatNumber(m.row_count)}</strong></div>
        <div class="dashboard-value"><span>Variação</span><strong class="${cls}">${formatNumber(m.variation_saldo)}</strong></div>
      </div>
    </button>`;
  }).join("");

  container.querySelectorAll("[data-dashboard-machine]").forEach(card => {
    card.addEventListener("click", () => {
      const machine = dashboardData?.machines?.find(m =>
        m.machine === card.dataset.dashboardMachine && m.group_id === card.dataset.dashboardGroup
      );
      if (machine) showDashboardDetailByMachine(machine);
    });
  });
}

function setText(selector, value) {
  const element = $(selector);
  if (element) element.textContent = value;
  return element;
}

function renderDashboardSummary() {
  const t = dashboardData?.totals || {};
  setText("#sum-snapshot", formatNumber(t.snapshot_saldo));
  setText("#sum-current", formatNumber(t.current_saldo));
  const variation = $("#sum-variation");
  if (variation) {
    variation.textContent = formatNumber(t.variation_saldo);
    variation.className = variationClass(t.variation_saldo);
  }
  const selectedGroup = $("#dashboard-group")?.value || "all";
  const selectedMachine = $("#dashboard-machine")?.value || "all";
  const count = (dashboardData?.machines || []).filter(m =>
    (selectedGroup === "all" || m.group_id === selectedGroup) &&
    (selectedMachine === "all" || m.machine === selectedMachine)
  ).length;
  setText("#sum-machines", String(count));
}

function renderCompareTable(tableId, rows, changedKeys, mode) {
  const table = $(tableId);
  if (!table) return;
  const headers = [
    "CLIENTE", "SEQ.", "CÓD. INTERNO", "DESCRIÇÃO", "OP", "OP- ORDEM",
    "LOTE PLAN", "LOTE REAL", "SALDO", "PRODUÇÃO 24H", "MATERIAL", "PESO PEÇA", "CONSUMO",
    "MO", "PÇS/HR", "HRS NEC.", "PRODUÇÃO 24H", "FALTA", "OBSERVAÇÃO ADICIONAL", "MOTIVO", "DESCRITIVO"
  ];
  table.querySelector("thead").innerHTML = `<tr>${headers.map(h => `<th>${escapeHtml(h)}</th>`).join("")}</tr>`;
  if (!rows || !rows.length) {
    table.querySelector("tbody").innerHTML = `<tr><td class="compare-empty" colspan="${headers.length}">Nenhuma linha encontrada.</td></tr>`;
    return;
  }
  table.querySelector("tbody").innerHTML = rows.map(row => {
    const key = rowKeyForCompare(row);
    const classes = [];
    if (row._cor === "azul" || row._cor === "verde" || row._cor === "normal") classes.push(`row-${row._cor}`);
    if (changedKeys.has(key)) classes.push("changed-row");
    if (mode === "current" && row._new_in_current) classes.push("new-row");
    return `<tr class="${classes.join(" ")}">${headers.map(h => `<td data-h="${escapeHtml(h)}" data-v="${escapeHtml(String(row[h] ?? ""))}">${formatValue(h, row[h])}</td>`).join("")}</tr>`;
  }).join("");
}

function rowKeyForCompare(row) {
  const op = String(row?.["OP- ORDEM"] ?? "").trim();
  if (op) return "OP:" + op;
  return "ROW:" + [row?.["CÓD. INTERNO"], row?.["SEQ."], row?.["DESCRIÇÃO"]].map(v => String(v ?? "").trim()).join("|");
}

function showDashboardDetail(index) {
  const machine = dashboardData?.machines?.[index];
  if (!machine) return;
  showDashboardDetailByMachine(machine);
}

function showDashboardDetailByMachine(machine) {
  if (!machine) return;
  dashboardSelectedMachine = machine;
  $("#detail-heading").textContent = `${machine.group_name} • ${machine.machine}`;
  $("#snapshot-meta").textContent = machine.snapshot_at ? `Registrado em ${machine.snapshot_at}` : "Snapshot 06h";
  const fileInfo = machine.file_modified ? `Arquivo: ${machine.file_modified}` : "Arquivo: —";
  const sheetInfo = machine.last_update ? `Planilha: ${machine.last_update}` : "Planilha: não informado";
  $("#current-meta").textContent = `${sheetInfo} • ${fileInfo}`;

  const snapshotRows = machine.snapshot_rows || [];
  const currentRows = machine.current_rows || [];
  const snapMap = new Map(snapshotRows.map(r => [rowKeyForCompare(r), r]));
  const curMap = new Map(currentRows.map(r => [rowKeyForCompare(r), r]));
  const changedKeys = new Set();

  for (const key of new Set([...snapMap.keys(), ...curMap.keys()])) {
    const s = snapMap.get(key);
    const c = curMap.get(key);
    if (!s || !c) {
      changedKeys.add(key);
      continue;
    }
    const fields = ["CLIENTE", "SEQ.", "CÓD. INTERNO", "DESCRIÇÃO", "OP", "OP- ORDEM", "LOTE PLAN", "LOTE REAL", "SALDO", "MATERIAL", "PESO PEÇA", "CONSUMO", "MO", "PÇS/HR", "HRS NEC.", "PRODUÇÃO 24H", "FALTA", "OBSERVAÇÃO ADICIONAL", "MOTIVO", "DESCRITIVO"];
    if (fields.some(f => String(s[f] ?? "") !== String(c[f] ?? ""))) changedKeys.add(key);
  }

  const currentForRender = currentRows.map(r => ({...r, _new_in_current: !snapMap.has(rowKeyForCompare(r))}));
  renderCompareTable("#snapshot-grid", snapshotRows, changedKeys, "snapshot");
  renderCompareTable("#current-grid", currentForRender, changedKeys, "current");
  const detail = $("#dashboard-detail");
  if (detail) {
    detail.classList.remove("hidden");
    detail.scrollIntoView({ behavior: "smooth", block: "start" });
  }
}
async function loadDashboard() {
  const date = $("#dashboard-date")?.value;
  if (!date) return;
  const group = $("#dashboard-group")?.value || "all";
  const machine = $("#dashboard-machine")?.value || "all";
  const message = $("#dashboard-message");
  if (message) message.classList.add("hidden");
  try {
    const query = new URLSearchParams({
      date,
      group,
      machine,
      _refresh: Date.now().toString()
    });
    dashboardData = await api(`/api/dashboard?${query.toString()}`);
    renderDashboardSummary();
    renderDashboardMachines();
    if (message) message.classList.add("hidden");
  } catch (error) {
    if (message) {
      message.textContent = `Não foi possível carregar o Dashboard PCP: ${error.message}`;
      message.classList.remove("hidden");
    }
  }
}

window.__dashboardPcpVersion = "3.8";

async function openDashboard() {
  try {
    const auth = await api("/api/dashboard/auth");
    if (!auth.authenticated) {
      openDashboardLogin();
      return;
    }
    await enterDashboard(auth.username);
  } catch (error) {
    openDashboardLogin();
  }
}

window.openDashboard = openDashboard;

function openDashboardLogin() {
  const overlay = $("#dashboard-login");
  if (!overlay) return;
  $("#dashboard-login-error")?.classList.add("hidden");
  $("#dashboard-password").value = "";
  overlay.classList.remove("hidden");
  setTimeout(() => $("#dashboard-username")?.focus(), 50);
}

async function enterDashboard(username) {
  show("dashboard");
  setText("#dashboard-user", username ? `Usuário: ${username}` : "");
  try {
    await loadDashboardDates();
    populateDashboardGroups();
    await loadDashboard();
  } catch (error) {
    if (error.message.includes("autenticação")) {
      show("home");
      openDashboardLogin();
      return;
    }
    const message = $("#dashboard-message");
    if (message) {
      message.textContent = `Não foi possível carregar o Dashboard PCP: ${error.message}`;
      message.classList.remove("hidden");
    }
  }
}

$("#dashboard-login-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const errorBox = $("#dashboard-login-error");
  errorBox.classList.add("hidden");
  try {
    const response = await fetch("/api/dashboard/login", {
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json", "Cache-Control": "no-cache" },
      body: JSON.stringify({
        username: $("#dashboard-username").value,
        password: $("#dashboard-password").value
      })
    });
    const data = await response.json();
    if (!response.ok || data.ok === false) throw new Error(data.error || "Falha no login.");
    $("#dashboard-login")?.classList.add("hidden");
    await enterDashboard(data.username);
  } catch (error) {
    if (errorBox) {
      errorBox.textContent = error.message;
      errorBox.classList.remove("hidden");
    }
    $("#dashboard-password")?.focus();
  }
});

$("#dashboard-login-cancel")?.addEventListener("click", () => $("#dashboard-login").classList.add("hidden"));
$("#dashboard-pcp")?.addEventListener("click", openDashboard);
console.info("Dashboard PCP carregado - versão 3.7");
$("#dashboard-back")?.addEventListener("click", () => show("home"));
$("#dashboard-logout")?.addEventListener("click", async () => {
  try { await fetch("/api/dashboard/logout", { method: "POST", cache: "no-store" }); } catch (_) {}
  $("#dashboard-detail")?.classList.add("hidden");
  show("home");
});
$("#dashboard-refresh")?.addEventListener("click", loadDashboard);
$("#dashboard-group")?.addEventListener("change", () => {
  populateDashboardMachines();
  loadDashboard();
});
$("#dashboard-machine")?.addEventListener("change", loadDashboard);
$("#dashboard-date")?.addEventListener("change", loadDashboard);
$("#detail-close")?.addEventListener("click", () => $("#dashboard-detail").classList.add("hidden"));

/* ===== SELEÇÃO DE CÉLULAS + SOMA (planilha da máquina e Dashboard PCP) =====
   Clique = seleciona | Ctrl+clique = soma/tira uma célula | Shift+clique = intervalo
   Arrastar = intervalo | Clique no título da coluna = coluna inteira | Esc = limpa
   Ctrl+C = copia as células selecionadas (colar no Excel)
   Usa o valor REAL da célula (data-v), não o texto arredondado da tela.
   ======================================================================== */
(function () {
  // keep: true = ao redesenhar a tabela (atualização automática / filtro) a seleção é refeita
  const TABLES = {
    "grid":          { label: "Planilha", keep: true },
    "snapshot-grid": { label: "06h",      keep: false },
    "current-grid":  { label: "Atual",    keep: false }
  };
  const NUMERIC = new Set(["LOTE PLAN", "LOTE REAL", "SALDO", "PRODUÇÃO 24H", "PESO PEÇA", "CONSUMO", "MO", "PÇS/HR", "HRS NEC."]);
  const fmt = new Intl.NumberFormat("pt-BR", { maximumFractionDigits: 2 });

  let selected = new Set();
  const owner = new WeakMap();   // célula -> id da tabela
  let anchor = null;             // { table, r, c }
  let base = new Set();          // seleção anterior ao arrasto (usada com Ctrl)
  let dragging = false;
  let bar = null;
  let copiedTimer = null;

  function parseNum(v) {
    if (v === null || v === undefined || v === "") return null;
    let t = String(v).trim();
    if (t.includes(",")) t = t.replace(/\./g, "").replace(",", ".");   // pt-BR
    const n = Number(t);                                              // ponto sozinho = decimal
    return Number.isFinite(n) ? n : null;
  }

  function ensureBar() {
    if (bar) return bar;
    bar = document.createElement("div");
    bar.id = "selection-bar";
    bar.className = "selection-bar";
    bar.innerHTML =
      '<div class="sel-main"><span class="sel-label">SOMA</span><strong class="sel-total">0</strong></div>' +
      '<div class="sel-stats"></div>' +
      '<div class="sel-groups"></div>' +
      '<span class="sel-copied"></span>' +
      '<button type="button" class="sel-clear">Limpar (Esc)</button>';
    document.body.appendChild(bar);
    bar.querySelector(".sel-clear").addEventListener("click", clearSelection);
    return bar;
  }

  function updateBar() {
    const b = ensureBar();
    if (!selected.size) {
      b.classList.remove("on");
      document.body.classList.remove("has-selection");
      return;
    }
    let sum = 0, count = 0, min = Infinity, max = -Infinity;
    const groups = new Map();
    for (const td of selected) {
      const header = td.dataset.h;
      if (!NUMERIC.has(header)) continue;
      const n = parseNum(td.dataset.v);
      if (n === null) continue;
      sum += n; count++;
      if (n < min) min = n;
      if (n > max) max = n;
      const key = (TABLES[owner.get(td)]?.label || "") + " · " + header;
      const g = groups.get(key) || { sum: 0, count: 0 };
      g.sum += n; g.count++;
      groups.set(key, g);
    }
    b.querySelector(".sel-total").textContent = count ? fmt.format(sum) : "—";
    b.querySelector(".sel-stats").textContent = count
      ? `Média ${fmt.format(sum / count)} · Contagem ${count}` +
        (selected.size !== count ? ` (de ${selected.size} selecionadas)` : "") +
        ` · Mín ${fmt.format(min)} · Máx ${fmt.format(max)}`
      : `${selected.size} selecionada(s) · nenhuma célula numérica (selecione SALDO, LOTE, PRODUÇÃO 24H…)`;
    const box = b.querySelector(".sel-groups");
    box.innerHTML = groups.size > 1
      ? [...groups].map(([k, g]) => `<span class="sel-chip">${escapeHtml(k)}: <b>${fmt.format(g.sum)}</b></span>`).join("")
      : "";
    b.classList.add("on");
    document.body.classList.add("has-selection");
  }

  function setSelection(next) {
    for (const td of selected) if (!next.has(td)) td.classList.remove("cell-selected");
    for (const td of next) {
      if (!selected.has(td)) td.classList.add("cell-selected");
      if (!owner.has(td)) { const t = td.closest("table"); if (t) owner.set(td, t.id); }
    }
    selected = next;
    updateBar();
  }

  function clearSelection() {
    anchor = null; dragging = false; base = new Set();
    setSelection(new Set());
  }

  function pos(td) {
    return { table: td.closest("table"), r: td.parentElement.sectionRowIndex, c: td.cellIndex };
  }

  function rectCells(a, b) {
    const out = new Set();
    const rows = a.table.tBodies[0].rows;
    const r1 = Math.min(a.r, b.r), r2 = Math.max(a.r, b.r);
    const c1 = Math.min(a.c, b.c), c2 = Math.max(a.c, b.c);
    for (let r = r1; r <= r2; r++) {
      for (let c = c1; c <= c2; c++) {
        const td = rows[r]?.cells[c];
        if (td && td.dataset.h) out.add(td);
      }
    }
    return out;
  }

  function columnCells(table, c) {
    const out = new Set();
    for (const tr of table.tBodies[0].rows) {
      const td = tr.cells[c];
      if (td && td.dataset.h) out.add(td);
    }
    return out;
  }

  function union(a, b) { return new Set([...a, ...b]); }

  function onMouseDown(e) {
    if (e.button !== 0) return;
    const td = e.target.closest("td[data-h]");
    const th = e.target.closest("thead th");
    const table = e.currentTarget;
    const additive = e.ctrlKey || e.metaKey;

    if (th && !td) {                                   // clique no título = coluna inteira
      const col = columnCells(table, th.cellIndex);
      setSelection(additive ? union(selected, col) : col);
      anchor = null;
      return;
    }
    if (!td) return;
    const p = pos(td);

    if (e.shiftKey && anchor && anchor.table === table) {          // intervalo
      setSelection(union(additive ? selected : new Set(), rectCells(anchor, p)));
      return;
    }
    if (additive) {                                                // liga/desliga uma célula
      const next = new Set(selected);
      if (next.has(td)) next.delete(td); else next.add(td);
      anchor = p; base = next; dragging = true;
      setSelection(next);
      return;
    }
    anchor = p; base = new Set(); dragging = true;                 // clique simples / início do arrasto
    setSelection(new Set([td]));
  }

  function onMouseOver(e) {
    if (!dragging || !anchor) return;
    const td = e.target.closest("td[data-h]");
    if (!td || td.closest("table") !== anchor.table) return;
    setSelection(union(base, rectCells(anchor, pos(td))));
  }

  // Tabela redesenhada: na planilha da máquina a seleção é refeita pela chave da linha
  // (OP-ORDEM) + coluna, então continua valendo após atualização automática ou filtro.
  function onRerender(tableId) {
    const table = document.getElementById(tableId);
    const keep = TABLES[tableId].keep;
    const keys = new Set();
    const next = new Set();
    for (const td of selected) {
      if (owner.get(td) !== tableId) { next.add(td); continue; }   // outras tabelas não mudam
      const k = td.parentElement?.dataset.k;
      if (keep && k) keys.add(k + "|" + td.cellIndex);
    }
    if (keys.size && table.tBodies[0]) {
      for (const tr of table.tBodies[0].rows) {
        const k = tr.dataset.k;
        if (!k) continue;
        for (let c = 0; c < tr.cells.length; c++) if (keys.has(k + "|" + c)) next.add(tr.cells[c]);
      }
    }
    anchor = null; dragging = false; base = new Set();
    setSelection(next);
  }

  function copySelection() {
    const byRow = new Map();
    for (const td of selected) {
      const tr = td.parentElement;
      if (!byRow.has(tr)) byRow.set(tr, []);
      byRow.get(tr).push(td);
    }
    const trs = [...byRow.keys()].sort((a, b) =>
      (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING) ? -1 : 1);
    const text = trs.map(tr =>
      byRow.get(tr).sort((a, b) => a.cellIndex - b.cellIndex).map(td => td.textContent.trim()).join("\t")
    ).join("\n");
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.cssText = "position:fixed;left:-9999px;top:0;opacity:0";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (_) {}
    ta.remove();
    const el = ensureBar().querySelector(".sel-copied");
    el.textContent = ok ? "✓ copiado" : "";
    clearTimeout(copiedTimer);
    copiedTimer = setTimeout(() => { el.textContent = ""; }, 1800);
  }

  for (const id of Object.keys(TABLES)) {
    const table = document.getElementById(id);
    if (!table) continue;
    table.addEventListener("mousedown", onMouseDown);
    table.addEventListener("mouseover", onMouseOver);
    if (table.tBodies[0]) new MutationObserver(() => onRerender(id)).observe(table.tBodies[0], { childList: true });
  }
  document.addEventListener("mouseup", () => { dragging = false; });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { clearSelection(); return; }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "c" && selected.size) {
      const tag = (document.activeElement?.tagName || "").toUpperCase();
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      e.preventDefault();
      copySelection();
    }
  });

  // Voltar para as máquinas, fechar a comparação ou sair do Dashboard também limpa a barra.
  for (const sel of ["#production", "#dashboard-detail", "#dashboard"]) {
    const el = document.querySelector(sel);
    if (el) new MutationObserver(() => { if (el.classList.contains("hidden")) clearSelection(); })
      .observe(el, { attributes: true, attributeFilter: ["class"] });
  }
})();

/* ===== IMPRIMIR OP (etiqueta Zebra ZPL enviada pelo servidor) =====
   O operador escolhe a linha e a quantidade nesta janela. O servidor valida
   tudo, escolhe a impressora pela máquina (impressoras.json) e envia o ZPL.
   A seleção de células da tabela NÃO é usada aqui.
   =================================================================== */
(function () {
  const button = document.getElementById("print-op");
  if (!button) return;

  let state = null; // { group, machine, rows, max, selected, qty, request_id, sending }

  function newRequestId() {
    if (window.crypto && crypto.getRandomValues) {
      const b = new Uint8Array(16); crypto.getRandomValues(b);
      return [...b].map(x => x.toString(16).padStart(2, "0")).join("");
    }
    return Date.now().toString(36) + Math.random().toString(36).slice(2);
  }

  function fmtNum(v) {
    if (v === "" || v === null || v === undefined) return "";
    const n = Number(v);
    return Number.isFinite(n) ? new Intl.NumberFormat("pt-BR", { maximumFractionDigits: 3 }).format(n) : String(v);
  }

  const overlay = document.createElement("div");
  overlay.className = "auth-overlay hidden";
  overlay.innerHTML = `<div class="auth-modal print-modal" role="dialog" aria-modal="true">
    <div class="print-head">
      <h3>Imprimir OP</h3>
      <span class="print-machine"></span>
    </div>
    <div class="print-body"></div>
  </div>`;
  document.body.appendChild(overlay);
  const body = overlay.querySelector(".print-body");

  function close() {
    if (state && state.sending) return; // não fecha durante o envio
    overlay.classList.add("hidden");
    state = null;
  }
  overlay.addEventListener("mousedown", (e) => { if (e.target === overlay) close(); });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !overlay.classList.contains("hidden")) { e.stopPropagation(); close(); }
  }, true);

  function message(kind, text) {
    return `<div class="print-msg ${kind}">${escapeHtml(text)}</div>`;
  }

  // ---- Passo 1: escolher linha e quantidade ----
  function renderSelect(errorText) {
    const s = state;
    const filter = (s.filter || "").toLowerCase();
    const rows = s.rows.filter(r => !filter ||
      [r.op, r.cod, r.descricao, r.cliente].some(v => String(v || "").toLowerCase().includes(filter)));
    body.innerHTML = `
      ${s.blocked ? message("error", s.printerError) : ""}
      ${!s.blocked && !s.defaultPrinter ? message("info", "Esta máquina não tem impressora padrão. Selecione uma impressora abaixo.") : ""}
      ${errorText ? message("error", errorText) : ""}
      <input type="search" class="print-filter" placeholder="Filtrar OP, código, descrição ou cliente..." value="${escapeHtml(s.filter || "")}">
      <div class="print-list">
        ${rows.length ? `<table>
          <thead><tr><th></th><th>OP- ORDEM</th><th>CÓD. INTERNO</th><th>DESCRIÇÃO</th><th>LOTE PLAN</th><th>SALDO</th></tr></thead>
          <tbody>${rows.map(r => `
            <tr class="${s.selected === r.index ? "sel" : ""}" data-index="${r.index}">
              <td><input type="radio" name="print-row" ${s.selected === r.index ? "checked" : ""}></td>
              <td class="mono">${escapeHtml(r.op)}</td>
              <td>${escapeHtml(r.cod)}</td>
              <td>${escapeHtml(r.descricao)}</td>
              <td class="num">${escapeHtml(fmtNum(r.lote_plan))}</td>
              <td class="num">${escapeHtml(fmtNum(r.saldo))}</td>
            </tr>`).join("")}</tbody></table>`
          : `<div class="print-empty">${s.rows.length ? "Nenhuma linha corresponde ao filtro." : "Nenhuma linha com OP nesta planilha."}</div>`}
      </div>
      <div class="print-qty">
        <label class="print-printer">Impressora
          <select class="printer">
            ${s.defaultPrinter ? "" : `<option value="" ${s.printer ? "" : "selected"}>Selecione...</option>`}
            ${s.printers.map(p => `<option value="${escapeHtml(p.ip)}" ${p.ip === s.printer ? "selected" : ""}>${escapeHtml(p.ip === s.defaultPrinter ? "★ Padrão da máquina — " : "")}${escapeHtml(p.label)}</option>`).join("")}
          </select>
        </label>
        <label>Quantidade de etiquetas
          <input type="number" class="qty" min="1" max="${s.max}" step="1" value="${escapeHtml(String(s.qty || 1))}">
        </label>
        <small>Máximo de ${s.max} etiquetas por impressão.</small>
      </div>
      ${s.saida ? `<div class="print-saida ${s.selected === "saida" ? "sel" : ""}">
        <input type="radio" name="print-row" ${s.selected === "saida" ? "checked" : ""}>
        <div><span>Última OP que saiu da fila${s.saida.saiu_em ? ` (saiu em ${escapeHtml(s.saida.saiu_em)})` : ""}</span>
        <strong><span class="mono">${escapeHtml(s.saida.op)}</span> · ${escapeHtml(s.saida.cod)} · ${escapeHtml(s.saida.descricao)} · Lote ${escapeHtml(fmtNum(s.saida.lote_plan))}</strong></div>
      </div>` : ""}
      <div class="auth-actions">
        <button type="button" class="go" ${s.blocked ? "disabled" : ""}>Continuar</button>
        <button type="button" class="secondary-button cancel">Cancelar</button>
      </div>`;

    const keep = () => { s.qty = body.querySelector(".qty").value; s.printer = body.querySelector(".printer").value; };
    const filterInput = body.querySelector(".print-filter");
    filterInput.addEventListener("input", () => {
      s.filter = filterInput.value; keep();
      renderSelect();
      const f = body.querySelector(".print-filter"); f.focus(); f.setSelectionRange(f.value.length, f.value.length);
    });
    body.querySelectorAll("tbody tr").forEach(tr => tr.addEventListener("click", () => {
      s.selected = Number(tr.dataset.index); keep(); renderSelect();
    }));
    const saidaBox = body.querySelector(".print-saida");
    if (saidaBox) saidaBox.addEventListener("click", () => { s.selected = "saida"; keep(); renderSelect(); });
    body.querySelector(".cancel").addEventListener("click", close);
    body.querySelector(".go").addEventListener("click", () => {
      keep();
      const qtyText = String(s.qty).trim();
      s.qty = qtyText;
      if (s.selected === null || s.selected === undefined) return renderSelect("Selecione a linha que deseja imprimir.");
      if (!s.printer) return renderSelect("Selecione a impressora.");
      if (!/^\d+$/.test(qtyText)) return renderSelect("Quantidade inválida. Informe um número inteiro.");
      const q = Number(qtyText);
      if (q < 1 || q > s.max) return renderSelect(`Quantidade inválida. Informe de 1 a ${s.max}.`);
      s.request_id = newRequestId(); // um pedido = um id; clique repetido não duplica
      renderConfirm();
    });
  }

  // ---- Passo 2: confirmação ----
  function renderConfirm() {
    const s = state;
    const row = s.selected === "saida" ? s.saida : s.rows.find(r => r.index === s.selected);
    body.innerHTML = `
      <div class="print-confirm">
        <div><span>Máquina</span><strong>${escapeHtml(s.machine)}</strong></div>
        <div><span>OP selecionada</span><strong class="mono">${escapeHtml(row.op)}</strong>${s.selected === "saida" ? " <em>(OP que saiu da fila)</em>" : ""}</div>
        <div><span>Cód. interno</span><strong>${escapeHtml(row.cod)}</strong></div>
        <div><span>Quantidade</span><strong>${escapeHtml(s.qty)} etiqueta(s)</strong></div>
        <div class="wide ${s.printer === s.defaultPrinter ? "" : "printer-changed"}"><span>Impressora</span><strong>${escapeHtml(s.printer)}${s.printer === s.defaultPrinter ? " (padrão da máquina)" : " — ATENÇÃO: diferente da impressora padrão da máquina"}</strong></div>
        <div class="wide"><span>Descrição</span><strong>${escapeHtml(row.descricao)}</strong></div>
      </div>
      <div class="print-status"></div>
      <div class="auth-actions">
        <button type="button" class="confirm">Confirmar impressão</button>
        <button type="button" class="secondary-button back">Voltar</button>
      </div>`;
    body.querySelector(".back").addEventListener("click", () => renderSelect());
    body.querySelector(".confirm").addEventListener("click", () => send(row));
  }

  async function send(row) {
    const s = state;
    if (s.sending) return;
    s.sending = true;
    body.querySelectorAll("button").forEach(b => { b.disabled = true; });
    body.querySelector(".print-status").innerHTML = message("info", "Enviando para a impressora...");
    let data = null, status = 0;
    try {
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 30000);
      const response = await fetch("/api/print", {
        method: "POST",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          group: s.group, machine: s.machine, op: row.op, cod: row.cod,
          index: row.index, quantity: Number(s.qty), request_id: s.request_id, printer: s.printer,
          source: s.selected === "saida" ? "saida" : "planilha",
        }),
        signal: controller.signal,
      });
      clearTimeout(timer);
      status = response.status;
      data = await response.json().catch(() => null);
    } catch (_) {
      data = null;
    }
    s.sending = false;
    renderResult(row, data, status);
  }

  // ---- Passo 3: resultado ----
  function renderResult(row, data, status) {
    let kind, title, text;
    if (data && data.ok) {
      kind = "ok"; title = "Enviado à impressora";
      text = data.message + " Confira a etiqueta na impressora.";
    } else if (!data) {
      kind = "warn"; title = "Resultado incerto";
      text = "Não houve resposta do servidor. A etiqueta pode ou não ter sido enviada. Confira na impressora antes de tentar de novo.";
    } else if (data.uncertain) {
      kind = "warn"; title = "Resultado incerto";
      text = data.error;
    } else if (data.stage === "conexao") {
      kind = "error"; title = "Falha de conexão";
      text = data.error;
    } else {
      kind = "error"; title = "Não foi possível imprimir";
      text = data.error || `Erro HTTP ${status}.`;
    }
    body.innerHTML = `
      <div class="print-result ${kind}">
        <strong>${escapeHtml(title)}</strong>
        <p>${escapeHtml(text)}</p>
        <small>Máquina ${escapeHtml(state.machine)} · OP ${escapeHtml(row.op)} · ${escapeHtml(state.qty)} etiqueta(s) · Impressora ${escapeHtml(state.printer)}</small>
      </div>
      <div class="auth-actions">
        ${kind === "error" ? `<button type="button" class="retry">Tentar novamente</button>` : ""}
        <button type="button" class="secondary-button done">Fechar</button>
      </div>`;
    body.querySelector(".done").addEventListener("click", close);
    const retry = body.querySelector(".retry");
    if (retry) retry.addEventListener("click", () => renderSelect());
  }

  async function open() {
    if (!currentGroup || !currentMachine) return;
    state = { group: currentGroup, machine: currentMachine, rows: [], max: 10, selected: null, qty: 1, filter: "" };
    overlay.querySelector(".print-machine").textContent = `Máquina: ${currentMachine}`;
    body.innerHTML = message("info", "Carregando linhas da planilha...");
    overlay.classList.remove("hidden");
    try {
      const data = await api(`/api/print/rows/${encodeURIComponent(currentGroup)}/${encodeURIComponent(currentMachine)}`);
      if (!state) return;
      state.rows = data.rows || [];
      state.max = data.max_labels || 10;
      state.printerError = data.printer_ready ? null : data.printer_error;
      state.blocked = !!data.printing_blocked;
      state.printers = data.printers || [];
      state.defaultPrinter = data.default_printer || "";
      state.printer = state.defaultPrinter;
      state.saida = data.saida || null;
      renderSelect();
    } catch (error) {
      if (!state) return;
      body.innerHTML = message("error", `Não foi possível carregar as linhas: ${error.message}`) +
        `<div class="auth-actions"><button type="button" class="secondary-button done">Fechar</button></div>`;
      body.querySelector(".done").addEventListener("click", close);
    }
  }

  button.addEventListener("click", open);
  button.addEventListener("mousedown", (e) => e.stopPropagation());
})();

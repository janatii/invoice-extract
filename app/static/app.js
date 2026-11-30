const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function api(path, opts = {}) {
  const r = await fetch(path, opts);
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch {}
    throw new Error(msg);
  }
  return r.json();
}
const putJSON = (path, body) => api(path, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.remove("show"), 2400);
}

function money(v, cur) {
  if (v == null) return "";
  try { return new Intl.NumberFormat(undefined, { style: "currency", currency: cur || "EUR" }).format(v); }
  catch { return `${v} ${cur || ""}`.trim(); }
}

function download(name, obj) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([JSON.stringify(obj, null, 2)], { type: "application/json" }));
  a.download = name;
  a.click();
  URL.revokeObjectURL(a.href);
}

const STATUS_LABEL = { needs_review: "needs review", validated: "validated", ok: "ok (unverified)" };
const statusText = (inv) => inv.status === "processing" && inv.stage ? `processing · ${inv.stage}` : (STATUS_LABEL[inv.status] || inv.status);
const statusBadge = (inv) => `<span class="status ${esc(inv.status)}">${esc(statusText(inv))}${inv.edited ? " · edited" : ""}</span>`;
const confClass = (c) => (c == null ? "" : c >= 0.8 ? "good" : c >= 0.6 ? "mid" : "bad");
const confPill = (c) => (c == null ? "" : `<span class="conf ${confClass(c)}" title="confidence">${Math.round(c * 100)}</span>`);

// ---------------------------------------------------------------- tabs
$$("nav button").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab, b)));
function showTab(name, btn) {
  $$("nav button").forEach((b) => b.classList.toggle("active", b === btn || (!btn && b.dataset.tab === name)));
  $$(".tab").forEach((t) => t.classList.toggle("active", t.id === `tab-${name}`));
  if (name === "history") {
    if (btn && btn.dataset.filter !== undefined) $("#status-filter").value = btn.dataset.filter;
    loadHistory();
  }
  if (name === "settings") loadSettings();
}

// ---------------------------------------------------------------- badges
async function refreshBadge() {
  const s = await api("/api/settings");
  const ex = s.provider === "anthropic" ? `Claude · ${s.anthropic_model}` : `${s.openai_model}`;
  const ocr = { service: "PaddleOCR-VL", vl: "PaddleOCR-VL (text)", none: "no OCR" }[s.ocr_backend] || s.ocr_backend;
  $("#model-badge").textContent = `${ex} · ${ocr}`;
}

// ---------------------------------------------------------------- extract
const drop = $("#drop");
const fileInput = $("#file");
["dragenter", "dragover"].forEach((e) => drop.addEventListener(e, (ev) => { ev.preventDefault(); drop.classList.add("over"); }));
["dragleave", "drop"].forEach((e) => drop.addEventListener(e, (ev) => { ev.preventDefault(); drop.classList.remove("over"); }));
drop.addEventListener("drop", (ev) => handleFiles(ev.dataTransfer.files));
fileInput.addEventListener("change", () => { handleFiles(fileInput.files); fileInput.value = ""; });
const camera = $("#camera");
camera.addEventListener("change", () => { handleFiles(camera.files); camera.value = ""; });
document.addEventListener("paste", (ev) => {
  const files = [...ev.clipboardData.files].filter(accepted);
  if (files.length && $("#tab-extract").classList.contains("active")) handleFiles(files);
});

const PENDING = new Set(["queued", "processing"]);
const isPdf = (f) => f.type === "application/pdf" || /\.pdf$/i.test(f.name);
const accepted = (f) => f.type.startsWith("image/") || isPdf(f);
const cards = new Map(); // invoice id -> card element (cards waiting for a result)

async function handleFiles(list) {
  const files = [...list].filter(accepted);
  if (!files.length) return toast("Only PDFs and images are supported");
  const els = files.map((f) => {
    const card = document.createElement("div");
    card.className = "card";
    const thumb = isPdf(f) ? `<div class="thumb-pdf">PDF</div>` : `<img src="${URL.createObjectURL(f)}" alt="">`;
    card.innerHTML = `${thumb}
      <div><div class="title">${esc(f.name)}</div><div class="sum">Uploading…</div></div>
      <div class="actions"><span class="status queued">uploading</span></div>`;
    $("#queue").prepend(card);
    return card;
  });
  const fd = new FormData();
  files.forEach((f) => fd.append("files", f));
  try {
    const res = await api("/api/extract", { method: "POST", body: fd });
    res.forEach((inv, i) => {
      renderCard(els[i], inv);
      if (inv.id && PENDING.has(inv.status)) cards.set(inv.id, els[i]);
    });
  } catch (e) {
    els.forEach((c, i) => renderCard(c, { filename: files[i].name, status: "error", error: e.message }));
  }
  pollCards();
}

let pollTimer = null;
async function pollCards() {
  clearTimeout(pollTimer);
  if (!cards.size) return;
  try {
    const rows = await api(`/api/invoices?ids=${[...cards.keys()].join(",")}`);
    for (const inv of rows) {
      const card = cards.get(inv.id);
      if (!card) continue;
      renderCard(card, inv);
      if (!PENDING.has(inv.status)) cards.delete(inv.id);
    }
  } catch {}
  pollTimer = setTimeout(pollCards, 1500);
}

function summary(inv) {
  if (inv.status === "queued") return "Waiting for a free worker…";
  if (inv.status === "processing") return { preprocessing: "Reading pages…", ocr: "OCR and layout…", extracting: "Extracting fields…", verifying: "Checking…" }[inv.stage] || "Starting…";
  if (["error", "rejected", "duplicate"].includes(inv.status)) return esc(inv.error || "Failed");
  const parts = [inv.vendor_name, inv.invoice_number && `#${inv.invoice_number}`, inv.invoice_date, money(inv.total, inv.currency)].filter(Boolean);
  const v = inv.validation;
  const issues = v ? ` · ${v.errors} error${v.errors === 1 ? "" : "s"}, ${v.warnings} warning${v.warnings === 1 ? "" : "s"}` : "";
  const secs = (inv.duration_ms ? ` · ${(inv.duration_ms / 1000).toFixed(1)}s` : "");
  return esc(parts.join(" · ") || "No fields found") + `<span class="small">${issues}${secs}</span>`;
}

function renderCard(card, inv) {
  $(".sum", card).innerHTML = summary(inv);
  const pdfThumb = $(".thumb-pdf", card);
  if (pdfThumb && inv.id && inv.mime_type === "application/pdf")
    pdfThumb.outerHTML = `<img src="/api/invoices/${inv.id}/page/1?dpi=40" alt="">`;
  const a = $(".actions", card);
  a.innerHTML = statusBadge(inv) + " ";
  const target = inv.id || inv.duplicate_of;
  if (target && !PENDING.has(inv.status)) {
    const btn = document.createElement("button");
    btn.className = "secondary";
    btn.textContent = inv.status === "duplicate" ? `Open #${target}` : inv.status === "needs_review" ? "Review" : "Open";
    btn.onclick = () => openDetail(target, (updated) => inv.id && renderCard(card, updated));
    a.append(btn);
  }
}

// ---------------------------------------------------------------- history / review queue
let searchTimer;
$("#search").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(loadHistory, 250); });
$("#status-filter").addEventListener("change", loadHistory);

async function loadHistory() {
  const q = $("#search").value.trim();
  const status = $("#status-filter").value;
  const params = new URLSearchParams();
  if (q) params.set("q", q);
  if (status) params.set("status", status);
  const rows = await api(`/api/invoices?${params}`);
  $("#history-empty").hidden = rows.length > 0;
  $("#history tbody").innerHTML = rows.map((r) => `
    <tr data-id="${r.id}">
      <td class="c-id">${r.id}</td><td class="c-file" title="${esc(r.filename)}">${esc(r.filename)}</td>
      <td class="c-vendor">${esc(r.vendor_name) || '<span class="muted">No vendor</span>'}</td>
      <td class="c-number">${esc(r.invoice_number)}</td><td class="c-date">${esc(r.invoice_date)}</td>
      <td class="c-total num">${esc(money(r.total, r.currency))}</td>
      <td class="c-conf num">${confPill(r.confidence)}</td>
      <td class="c-status">${statusBadge(r)}</td>
    </tr>`).join("");
  $$("#history tbody tr").forEach((tr) => tr.addEventListener("click", () => openDetail(+tr.dataset.id, loadHistory)));
  clearTimeout(loadHistory._t);
  if (rows.some((r) => PENDING.has(r.status)) && $("#tab-history").classList.contains("active"))
    loadHistory._t = setTimeout(loadHistory, 2000);
}

$("#export-all").addEventListener("click", async () => {
  const status = $("#status-filter").value || "validated,needs_review,ok";
  const rows = await api(`/api/invoices?limit=10000&status=${encodeURIComponent(status)}`);
  const full = await Promise.all(rows.map((r) => api(`/api/invoices/${r.id}`)));
  download("invoices.json", full.map((r) => ({ id: r.id, filename: r.filename, status: r.status, confidence: r.confidence, ...r.data })));
});

// ---------------------------------------------------------------- review dialog
const dlg = $("#detail");
let current = null, onChange = null;
$("[data-close]", dlg).onclick = () => dlg.close();
function showPane(name) {
  dlg.dataset.pane = name;
  $$(".pane-switch button", dlg).forEach((b) => b.classList.toggle("active", b.dataset.pane === name));
}
$$(".pane-switch button", dlg).forEach((b) => (b.onclick = () => showPane(b.dataset.pane)));
function showSub(name) {
  $$(".subtabs button", dlg).forEach((b) => b.classList.toggle("active", b.dataset.sub === name));
  $$(".sub", dlg).forEach((s) => s.classList.toggle("active", s.id === `d-sub-${name}`));
  if (name === "json") $("#d-editor").value = JSON.stringify(collectForm(), null, 2);
}
$$(".subtabs button", dlg).forEach((b) => (b.onclick = () => showSub(b.dataset.sub)));
dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); });

async function openDetail(id, cb) {
  onChange = cb;
  current = await api(`/api/invoices/${id}`);
  fillDetail();
  showPane("json");
  showSub("fields");
  dlg.showModal();
}

function renderPages(inv) {
  const view = $("#d-view");
  const key = `${inv.id}:${inv.created_at}`;
  if (view.dataset.key === key) return;
  view.dataset.key = key;
  const src = `/api/invoices/${inv.id}/image`;
  const n = inv.page_count || 1;
  const imgs = inv.mime_type === "application/pdf"
    ? Array.from({ length: n }, (_, i) => [i + 1, `/api/invoices/${inv.id}/page/${i + 1}?dpi=130`])
    : [[1, src]];
  view.innerHTML = imgs.map(([p, url]) =>
    `<div class="pg" data-page="${p}"><img src="${url}" alt="Page ${p}" loading="lazy"><div class="hl-layer"></div></div>`).join("");
}

function fillDetail() {
  const inv = current;
  $("#d-title").textContent = `#${inv.id} · ${inv.filename}`;
  $("#d-status").outerHTML = `<span id="d-status">${statusBadge(inv)}</span>`;
  $("#d-open").href = `/api/invoices/${inv.id}/image`;
  renderPages(inv);
  const v = inv.validation || {};
  const tok = inv.input_tokens != null ? ` · ${inv.input_tokens} in / ${inv.output_tokens} out tokens` : "";
  const pages = inv.pages ? ` · ${inv.pages.map((p) => `p${p.page}: ${p.kind}${p.source ? "/" + p.source : ""}`).join(", ")}` : "";
  const reviewed = inv.reviewed_at ? ` · approved by ${inv.reviewed_by || "?"} ${inv.reviewed_at.slice(0, 16).replace("T", " ")}` : "";
  $("#d-meta").innerHTML = `${esc(inv.model || "")} · ${inv.duration_ms ?? "?"} ms${esc(tok)}${esc(pages)}` +
    (v.confidence != null ? ` · confidence ${confPill(v.confidence)}` : "") + esc(reviewed);
  $("#d-error").hidden = !inv.error;
  $("#d-error").textContent = inv.error || "";
  renderIssues(v.issues || []);
  renderForm(inv);
  $("#d-raw").textContent = inv.raw_output || "";
  $("#d-raw-wrap").hidden = !inv.raw_output;
  const busy = PENDING.has(inv.status);
  $("#d-save").disabled = busy || !inv.data;
  $("#d-approve").disabled = busy || !inv.data || inv.status === "validated";
}

function renderIssues(issues) {
  const ul = $("#d-issues");
  ul.innerHTML = issues.map((i, k) =>
    `<li class="sev-${esc(i.severity)}" data-k="${k}"><span class="sev">${esc(i.severity)}</span> ${esc(i.message)}</li>`).join("");
  $$("li", ul).forEach((li) => (li.onclick = () => {
    const i = issues[+li.dataset.k];
    const f = (i.fields || [])[0];
    if (f) focusField(f);
    else if (i.page) scrollToPage(i.page);
  }));
}

// ---- form
const DOC_FIELDS = [["document_type", "Type"], ["invoice_number", "N° de facture"], ["invoice_date", "Date de facture"],
  ["due_date", "Échéance"], ["purchase_order", "Bon de commande"], ["currency", "Devise"], ["language", "Langue"]];
const PARTY_FIELDS = [["name", "Raison sociale"], ["address", "Adresse"], ["ice", "ICE"], ["if_number", "IF (Identifiant fiscal)"],
  ["rc", "RC"], ["patente", "Patente"], ["cnss", "CNSS"], ["tax_id", "SIREN / SIRET"], ["vat_number", "N° TVA intracom."],
  ["email", "Email"], ["phone", "Téléphone"], ["iban", "RIB / IBAN"]];
const AMOUNT_FIELDS = [["subtotal", "Total HT"], ["discount", "Remise"], ["shipping", "Frais de port / transport"],
  ["total", "Total TTC"], ["amount_paid", "Acompte / déjà réglé"], ["amount_due", "Net à payer"]];
const OTHER_FIELDS = [["payment_terms", "Mode / conditions de règlement"], ["payment_details", "Coordonnées bancaires"],
  ["notes", "Notes (dont montant en lettres)"]];
const NUMERIC = new Set(["subtotal", "discount", "shipping", "total", "amount_paid", "amount_due", "rate", "base", "amount",
  "quantity", "unit_price", "tax_rate"]);
const TAX_COLS = [["label", "Libellé"], ["rate", "Taux %"], ["base", "Base HT"], ["amount", "Montant"]];
const ITEM_COLS = [["reference", "Réf."], ["description", "Désignation"], ["quantity", "Qté"], ["unit", "Unité"],
  ["unit_price", "PU HT"], ["discount", "Remise"], ["tax_rate", "TVA %"], ["amount", "Montant HT"]];

function fieldMeta(path) {
  const v = current.validation || {};
  const src = (current.sources || {})[path];
  const flagged = (v.issues || []).some((i) => i.severity !== "info" && (i.fields || []).includes(path));
  return { conf: (v.field_confidence || {})[path], src, flagged, ev: (v.evidence || {})[path] };
}

function inputRow(path, label, value) {
  const m = fieldMeta(path);
  const orig = m.src && typeof m.src.original_value === "string" && String(m.src.original_value) !== String(value ?? "")
    ? `<span class="orig" title="printed on the invoice">“${esc(m.src.original_value)}”</span>` : "";
  const locate = m.src && (m.src.evidence || []).length ? `<button type="button" class="locate" data-path="${esc(path)}" title="Show on the document">⌖</button>` : "";
  const key = path.split(".").pop();
  const input = path === "document_type"
    ? `<select data-path="${path}">${["invoice", "receipt", "credit_note", "quote", "other"].map((t) => `<option ${t === value ? "selected" : ""}>${t}</option>`).join("")}</select>`
    : `<input data-path="${esc(path)}" ${NUMERIC.has(key) ? 'inputmode="decimal" data-num="1"' : ""} value="${esc(value ?? "")}">`;
  return `<label class="f ${m.flagged ? "flagged" : ""}"><span class="lbl">${esc(label)} ${confPill(m.conf)}</span>
    <span class="ctl">${input}${locate}</span>${orig}</label>`;
}

function tableRows(kind, rows, cols) {
  const head = `<tr>${cols.map(([, l]) => `<th>${esc(l)}</th>`).join("")}<th></th><th></th></tr>`;
  const body = rows.map((r, i) => {
    const path = `${kind}[${i}]`;
    const m = kind === "line_items" ? fieldMeta(path) : { conf: null, flagged: false };
    const locate = kind === "line_items" && m.src && (m.src.evidence || []).length
      ? `<button type="button" class="locate" data-path="${path}" title="Show on the document">⌖</button>` : "";
    return `<tr class="${m.flagged ? "flagged" : ""}">${cols.map(([k]) => {
      const cm = kind === "taxes" ? fieldMeta(`${path}.${k}`) : {};
      return `<td class="${cm.flagged ? "flagged" : ""}"><input data-row="${kind}" data-key="${k}" ${NUMERIC.has(k) ? 'inputmode="decimal" data-num="1"' : ""} value="${esc(r[k] ?? "")}"></td>`;
    }).join("")}<td class="tight">${confPill(m.conf)}${locate}</td><td class="tight"><button type="button" class="icon rm" title="Remove row">✕</button></td></tr>`;
  }).join("");
  return `<div class="tbl-wrap"><table class="edit" data-kind="${kind}"><thead>${head}</thead><tbody>${body}</tbody></table></div>
    <button type="button" class="secondary add-row" data-kind="${kind}">+ Add row</button>`;
}

function renderForm(inv) {
  const d = inv.data;
  const f = $("#d-form");
  if (!d) { f.innerHTML = `<p class="muted">No extracted data yet.</p>`; return; }
  const sec = (title, html) => `<section class="fsec"><h3>${esc(title)}</h3>${html}</section>`;
  const fields = (list, prefix = "") => `<div class="grid">${list.map(([k, l]) =>
    inputRow(prefix + k, l, prefix ? (d[prefix.slice(0, -1)] || {})[k] : d[k])).join("")}</div>`;
  f.innerHTML =
    sec("Document", fields(DOC_FIELDS)) +
    sec("Fournisseur", fields(PARTY_FIELDS, "vendor.")) +
    sec("Client", fields(PARTY_FIELDS, "customer.")) +
    sec("Lignes de facture", tableRows("line_items", d.line_items || [], ITEM_COLS)) +
    sec("Détail TVA", tableRows("taxes", d.taxes || [], TAX_COLS)) +
    sec("Totaux", fields(AMOUNT_FIELDS)) +
    sec("Règlement", fields(OTHER_FIELDS));
  $$(".locate", f).forEach((b) => (b.onclick = (e) => { e.preventDefault(); showEvidence(b.dataset.path); }));
  $$("input[data-path], select[data-path]", f).forEach((el) => el.addEventListener("focus", () => showEvidence(el.dataset.path, false)));
  $$(".rm", f).forEach((b) => (b.onclick = () => b.closest("tr").remove()));
  $$(".add-row", f).forEach((b) => (b.onclick = () => {
    const kind = b.dataset.kind;
    const cols = kind === "taxes" ? TAX_COLS : ITEM_COLS;
    const tmp = document.createElement("tbody");
    tmp.innerHTML = tableRows(kind, [{}], cols).match(/<tbody>([\s\S]*)<\/tbody>/)[1];
    const tr = tmp.firstElementChild;
    $(".rm", tr).onclick = () => tr.remove();
    $(`table[data-kind="${kind}"] tbody`, f).append(tr);
  }));
}

function parseNum(s) {
  s = String(s).trim();
  if (!s) return null;
  let t = s.replace(/[^\d,.\-]/g, "");
  if (t.includes(",") && t.includes(".")) t = t.lastIndexOf(".") > t.lastIndexOf(",") ? t.replace(/,/g, "") : t.replace(/\./g, "").replace(",", ".");
  else if (t.includes(",")) t = t.replace(",", ".");
  const n = Number(t);
  return Number.isFinite(n) ? n : s;
}

function collectForm() {
  const d = structuredClone(current.data || {});
  $$("#d-form input[data-path], #d-form select[data-path]").forEach((el) => {
    const parts = el.dataset.path.split(".");
    const raw = el.value;
    const val = el.dataset.num ? parseNum(raw) : (raw.trim() === "" ? null : raw.trim());
    if (parts.length === 2) { d[parts[0]] = d[parts[0]] || {}; d[parts[0]][parts[1]] = val; }
    else d[parts[0]] = val;
  });
  for (const kind of ["line_items", "taxes"]) {
    d[kind] = $$(`#d-form table[data-kind="${kind}"] tbody tr`).map((tr) => {
      const row = {};
      $$("input[data-key]", tr).forEach((el) => {
        row[el.dataset.key] = el.dataset.num ? parseNum(el.value) : (el.value.trim() === "" ? null : el.value.trim());
      });
      return row;
    }).filter((r) => Object.values(r).some((v) => v !== null));
  }
  return d;
}

// ---- evidence highlighting
function scrollToPage(page) {
  const pg = $(`#d-view .pg[data-page="${page}"]`);
  if (pg) { if (dlg.dataset.pane === "json" && matchMedia("(max-width: 760px)").matches) showPane("doc"); pg.scrollIntoView({ behavior: "smooth", block: "start" }); }
}

function showEvidence(path, switchPane = true) {
  $$("#d-view .hl").forEach((h) => h.remove());
  const src = (current.sources || {})[path];
  const evs = (src && src.evidence) || [];
  let first = null;
  for (const ev of evs) {
    const pg = $(`#d-view .pg[data-page="${ev.page}"]`);
    if (!pg) continue;
    const layer = $(".hl-layer", pg);
    const box = document.createElement("div");
    box.className = "hl" + (ev.bbox ? "" : " page-only");
    if (ev.bbox) {
      const [x0, y0, x1, y1] = ev.bbox;
      Object.assign(box.style, { left: `${x0 * 100}%`, top: `${y0 * 100}%`, width: `${(x1 - x0) * 100}%`, height: `${(y1 - y0) * 100}%` });
    }
    box.title = ev.text || "";
    layer.append(box);
    first = first || box;
  }
  if (!first) return;
  if (switchPane && matchMedia("(max-width: 760px)").matches) showPane("doc");
  first.scrollIntoView({ behavior: "smooth", block: "center" });
}

function focusField(path) {
  showSub("fields");
  const base = path.replace(/\.\w+$/, "");
  const el = $(`#d-form input[data-path="${CSS.escape(path)}"], #d-form select[data-path="${CSS.escape(path)}"]`) ||
    (/^(line_items|taxes)\[\d+\]/.test(path) ? $$(`#d-form table[data-kind="${path.split("[")[0]}"] tbody tr`)[+path.match(/\[(\d+)\]/)[1]] : null);
  if (el) { el.scrollIntoView({ behavior: "smooth", block: "center" }); (el.focus ? el : $("input", el))?.focus?.(); }
  showEvidence((current.sources || {})[path] ? path : base, false);
}

// ---- actions
async function save(data) {
  current = await putJSON(`/api/invoices/${current.id}`, { data });
  fillDetail(); onChange?.(current); refreshQueue(true);
  return current;
}

$("#d-save").onclick = async () => {
  try {
    let data;
    if ($("#d-sub-json").classList.contains("active")) {
      try { data = JSON.parse($("#d-editor").value); } catch (e) { return toast(`Invalid JSON: ${e.message}`); }
    } else data = collectForm();
    await save(data);
    toast(current.status === "validated" ? "Saved · all checks pass" : `Saved · ${current.validation?.errors ?? 0} issue(s) left`);
  } catch (e) { toast(e.message); }
};
$("#d-approve").onclick = async () => {
  try {
    const data = $("#d-sub-json").classList.contains("active") ? JSON.parse($("#d-editor").value) : collectForm();
    if (JSON.stringify(data) !== JSON.stringify(current.data)) await save(data);
    current = await api(`/api/invoices/${current.id}/approve`, { method: "POST" });
    fillDetail(); onChange?.(current); refreshQueue(true); toast("Approved");
  } catch (e) { toast(e.message); }
};
$("#d-copy").onclick = async () => { await navigator.clipboard.writeText(JSON.stringify(collectForm(), null, 2)); toast("Copied"); };
$("#d-download").onclick = () => download(`invoice-${current.id}.json`, { ...collectForm(), _validation: current.validation, _sources: current.sources });
$("#d-reextract").onclick = async (e) => {
  e.target.disabled = true;
  try {
    current = await api(`/api/invoices/${current.id}/reextract`, { method: "POST" });
    while (PENDING.has(current.status) && dlg.open) {
      e.target.textContent = statusText(current);
      fillDetail();
      await new Promise((r) => setTimeout(r, 1500));
      current = await api(`/api/invoices/${current.id}`);
    }
    fillDetail(); onChange?.(current);
  } catch (err) { toast(err.message); }
  e.target.disabled = false; e.target.textContent = "Re-extract";
};
$("#d-delete").onclick = async () => {
  if (!confirm(`Delete invoice #${current.id}?`)) return;
  await api(`/api/invoices/${current.id}`, { method: "DELETE" });
  dlg.close(); toast("Deleted");
  if ($("#tab-history").classList.contains("active")) loadHistory();
};

// ---------------------------------------------------------------- settings
const form = $("#settings");
function syncProviderFields() {
  const p = form.provider.value;
  $$("fieldset[data-provider]").forEach((fs) => (fs.hidden = fs.dataset.provider !== p));
}
form.addEventListener("change", (e) => { if (e.target.name === "provider") syncProviderFields(); });

async function loadSettings() {
  const s = await api("/api/settings");
  for (const [k, v] of Object.entries(s)) {
    const el = form.elements[k];
    if (el) el.value = v ?? "";
  }
  syncProviderFields();
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const values = Object.fromEntries(new FormData(form).entries());
  await putJSON("/api/settings", values);
  await loadSettings(); await refreshBadge();
  $("#settings-msg").textContent = "Saved."; setTimeout(() => ($("#settings-msg").textContent = ""), 2000);
});

async function refreshQueue(once = false) {
  try {
    const q = await api("/api/queue");
    const b = $("#queue-badge");
    if (!q.kafka.ok) {
      b.textContent = "Kafka unreachable";
      b.style.color = "var(--err)";
    } else {
      const running = q.pool ? q.pool.busy : q.processing;
      b.textContent = `${q.workers} worker${q.workers === 1 ? "" : "s"} · ${running} running · ${q.queued} queued`;
      b.style.color = "";
    }
    const n = q.counts?.needs_review || 0;
    const rc = $("#review-count");
    rc.hidden = !n; rc.textContent = n;
    $("#queue-info").innerHTML = `Kafka <code>${esc(q.kafka.bootstrap)}</code>, topic <code>${esc(q.kafka.topic)}</code>` +
      (q.kafka.ok ? `, ${q.kafka.partitions} partitions` : ` · <span style="color:var(--err)">${esc(q.kafka.error)}</span>`) +
      `<br>Database: ${esc(q.database)}` +
      `<br>Embedded workers: ${q.embedded ? `${q.pool?.running ?? 0} running` : "off (run <code>python -m app.worker</code>)"}` +
      (q.pool?.error ? `<br><span style="color:var(--err)">${esc(q.pool.error)}</span>` : "");
  } catch {}
  if (!once) setTimeout(refreshQueue, 3000);
}

refreshBadge();
refreshQueue();

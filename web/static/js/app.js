// Paperlift app: upload + live queue, history / review queue, review dialog, account and admin.
// Every /api call goes to the web service, which checks the session and the plan's quota and
// forwards to the extraction engine.

let me = null;          // signed-in account (from /auth/me)
let PLANS = [];

const putJSON = (path, body) => api(path, { method: "PUT", json: body });
const postJSON = (path, body) => api(path, { method: "POST", json: body ?? {} });

function money(v, cur) {
  if (v == null) return "";
  try { return new Intl.NumberFormat("fr-MA", { style: "currency", currency: cur || "MAD" }).format(v); }
  catch { return `${v} ${cur || ""}`.trim(); }
}

function download(name, obj) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([JSON.stringify(obj, null, 2)], { type: "application/json" }));
  a.download = name;
  a.click();
  URL.revokeObjectURL(a.href);
}

const STATUS_LABEL = {
  needs_review: "à vérifier", validated: "validée", ok: "ok (non vérifiée)", queued: "en attente", processing: "en cours",
  error: "erreur", rejected: "refusée", duplicate: "doublon", uploading: "envoi…",
};
const STAGE_LABEL = { ingestion: "réception", preprocessing: "lecture", ocr: "OCR", extracting: "extraction", verifying: "vérification" };
const statusText = (inv) => inv.status === "processing" && inv.stage ? `en cours · ${STAGE_LABEL[inv.stage] || inv.stage}` : (STATUS_LABEL[inv.status] || inv.status);
const statusBadge = (inv) => `<span class="status ${esc(inv.status)}">${esc(statusText(inv))}${inv.edited ? " · modifiée" : ""}</span>`;
const confClass = (c) => (c == null ? "" : c >= 0.8 ? "good" : c >= 0.6 ? "mid" : "bad");
const confPill = (c) => (c == null ? "" : `<span class="conf ${confClass(c)}" title="confiance">${Math.round(c * 100)}</span>`);
const plural = (n, word) => `${n} ${word}${n > 1 ? "s" : ""}`;

// ---------------------------------------------------------------- account + quota
async function loadMe() {
  me = await api("/auth/me");
  renderUsage();
  $("#admin-tab").hidden = !me.is_admin;
  const name = me.first_name ? `Bonjour ${me.first_name}` : "Extraire des factures";
  $("#hello").textContent = name;
  return me;
}

function renderUsage() {
  const u = me.usage;
  $("#plan-pill").textContent = u.plan_label;
  const limited = u.quota != null;
  $("#quota").hidden = !limited;
  const full = limited && u.remaining <= 0;
  $("#upload-zone").hidden = full;
  $("#limit").hidden = !full;
  if (!limited) {
    $("#usage-mini").innerHTML = `<b>${u.used}</b> facture${u.used > 1 ? "s" : ""}${u.period === "month" ? " ce mois-ci" : ""}`;
    $("#hello-sub").textContent = "Déposez vos factures : Paperlift lit, extrait et vérifie chaque champ.";
    return;
  }
  const pct = Math.min(100, Math.round((u.used / u.quota) * 100));
  $("#quota-used").textContent = u.used;
  $("#quota-total").textContent = ` / ${u.quota}`;
  $("#quota-fill").style.width = `${pct}%`;
  $("#quota-bar").setAttribute("aria-valuemax", u.quota);
  $("#quota-bar").setAttribute("aria-valuenow", u.used);
  $("#quota").classList.toggle("near", pct >= 80 && !full);
  $("#quota").classList.toggle("full", full);
  const period = u.period === "month" ? " ce mois-ci" : "";
  $("#quota-label").textContent = me.plan === "free" ? "Factures d'essai utilisées" : `Factures utilisées${period}`;
  $("#quota-hint").textContent = full ? "Quota atteint." : `Il vous reste ${plural(u.remaining, "facture")}${period}.`;
  $("#usage-mini").innerHTML = `<b>${u.remaining}</b> restante${u.remaining > 1 ? "s" : ""} sur ${u.quota}`;
  $("#limit-title").textContent = me.plan === "free"
    ? `Vous avez utilisé vos ${u.quota} factures d'essai.`
    : `Vous avez atteint les ${u.quota} factures de votre formule ${u.plan_label}${period}.`;
  $("#hello-sub").textContent = me.plan === "free"
    ? `Votre essai comprend ${u.quota} extractions complètes. Aucune carte bancaire n'est demandée.`
    : "Déposez vos factures : Paperlift lit, extrait et vérifie chaque champ.";
}

$("#logout").onclick = async () => { try { await postJSON("/auth/logout"); } finally { location.href = "/"; } };
$$("[data-goto]").forEach((b) => (b.onclick = () => showTab(b.dataset.goto)));

// ---------------------------------------------------------------- tabs
$$(".tabs button").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab, b)));
function showTab(name, btn) {
  $$(".tabs button").forEach((b) => b.classList.toggle("active", b === btn || (!btn && b.dataset.tab === name)));
  $$(".tab").forEach((t) => t.classList.toggle("active", t.id === `tab-${name}`));
  if (name === "history") {
    if (btn && btn.dataset.filter !== undefined) $("#status-filter").value = btn.dataset.filter;
    loadHistory();
  }
  if (name === "account") { (me ? Promise.resolve(me) : loadMe()).then(renderAccount); loadAccountSettings(); }
  if (name === "admin") { loadUsers(); loadSettings(); }
  window.scrollTo({ top: 0 });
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
const BATCH = 20;        // = MAX_UPLOAD_FILES on the server
const cards = new Map(); // invoice id -> card element (cards waiting for a result)

async function handleFiles(list) {
  const files = [...list].filter(accepted);
  if (!files.length) return toast("Seuls les PDF et les images sont acceptés");
  const u = me?.usage;
  if (u && u.quota != null && files.length > u.remaining) {
    renderUsage();
    return toast(u.remaining
      ? `Il vous reste ${plural(u.remaining, "facture")} : sélectionnez-en ${u.remaining} au maximum.`
      : "Quota atteint : choisissez une formule pour continuer.");
  }
  const els = files.map((f) => {
    const card = document.createElement("div");
    card.className = "card";
    const thumb = isPdf(f) ? `<div class="thumb-pdf">PDF</div>` : `<img src="${URL.createObjectURL(f)}" alt="">`;
    card.innerHTML = `${thumb}
      <div><div class="title">${esc(f.name)}</div><div class="sum">Envoi…</div></div>
      <div class="actions"><span class="status queued">envoi…</span></div>`;
    $("#queue").prepend(card);
    return card;
  });
  // The server takes at most BATCH files per request: send bigger selections in several requests.
  for (let start = 0; start < files.length; start += BATCH) {
    const part = files.slice(start, start + BATCH), partEls = els.slice(start, start + BATCH);
    const fd = new FormData();
    part.forEach((f) => fd.append("files", f));
    try {
      const res = await api("/api/extract", { method: "POST", body: fd });
      res.forEach((inv, i) => {
        renderCard(partEls[i], inv);
        if (inv.id && PENDING.has(inv.status)) cards.set(inv.id, partEls[i]);
      });
    } catch (e) {
      partEls.forEach((c, i) => renderCard(c, { filename: part[i].name, status: "error", error: e.message }));
      if (e.status === 402) { toast(e.message); break; }
    }
    pollCards();
  }
  loadMe().catch(() => {});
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
      if (!PENDING.has(inv.status)) { cards.delete(inv.id); refreshCounts(); }
    }
  } catch {}
  pollTimer = setTimeout(pollCards, 1500);
}

function summary(inv) {
  if (inv.status === "queued") return "En attente d'un emplacement libre…";
  if (inv.status === "processing") return { preprocessing: "Lecture des pages…", ocr: "OCR et mise en page…", extracting: "Extraction des champs…", verifying: "Vérification…" }[inv.stage] || "Démarrage…";
  if (["error", "rejected", "duplicate"].includes(inv.status)) return esc(inv.error || "Échec");
  const parts = [inv.vendor_name, inv.invoice_number && `N° ${inv.invoice_number}`, inv.invoice_date, money(inv.total, inv.currency)].filter(Boolean);
  const v = inv.validation;
  const issues = v ? ` · ${plural(v.errors, "erreur")}, ${plural(v.warnings, "alerte")}` : "";
  const secs = inv.duration_ms ? ` · ${(inv.duration_ms / 1000).toFixed(1).replace(".", ",")} s` : "";
  return esc(parts.join(" · ") || "Aucun champ trouvé") + `<span class="small">${issues}${secs}</span>`;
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
    btn.className = "btn ghost";
    btn.type = "button";
    btn.textContent = inv.status === "duplicate" ? `Ouvrir #${target}` : inv.status === "needs_review" ? "Vérifier" : "Ouvrir";
    btn.onclick = () => openDetail(target, (updated) => inv.id && renderCard(card, updated));
    a.append(btn);
  }
}

// ---------------------------------------------------------------- history / review queue
let searchTimer;
const selected = new Set();   // invoice ids ticked in the history table (kept across refreshes)
$("#search").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(loadHistory, 250); });
$("#status-filter").addEventListener("change", loadHistory);

async function loadHistory() {
  const q = $("#search").value.trim();
  const status = $("#status-filter").value;
  $("#history-title").textContent = status === "needs_review" ? "À vérifier" : "Historique";
  const params = new URLSearchParams();
  if (q) params.set("q", q);
  if (status) params.set("status", status);
  const rows = await api(`/api/invoices?${params}`);
  $("#history-empty").hidden = rows.length > 0;
  $("#history").closest(".table-panel").hidden = rows.length === 0;
  $("#history tbody").innerHTML = rows.map((r) => `
    <tr data-id="${r.id}" tabindex="0" class="${selected.has(r.id) ? "sel" : ""}">
      <td class="c-sel"><input type="checkbox" class="row-sel" aria-label="Sélectionner la facture #${r.id}"${selected.has(r.id) ? " checked" : ""}></td>
      <td class="c-id">${r.id}</td><td class="c-file" title="${esc(r.filename)}">${esc(r.filename)}</td>
      <td class="c-vendor">${esc(r.vendor_name) || '<span class="muted">Fournisseur inconnu</span>'}</td>
      <td class="c-number">${esc(r.invoice_number)}</td><td class="c-date">${esc(r.invoice_date)}</td>
      <td class="c-total num">${esc(money(r.total, r.currency))}</td>
      <td class="c-conf num">${confPill(r.confidence)}</td>
      <td class="c-status">${statusBadge(r)}</td>
      <td class="c-hook">${webhookCell(r)}</td>
    </tr>`).join("");
  $$("#history tbody tr").forEach((tr) => {
    tr.addEventListener("click", () => openDetail(+tr.dataset.id, loadHistory));
    tr.addEventListener("keydown", (e) => { if (e.key === "Enter" && e.target === tr) openDetail(+tr.dataset.id, loadHistory); });
  });
  $$("#history .send-hook").forEach((b) => b.addEventListener("click", (e) => { e.stopPropagation(); sendWebhook(b); }));
  const shown = new Set(rows.map((r) => r.id));
  for (const id of [...selected]) if (!shown.has(id)) selected.delete(id);   // filtered out or deleted elsewhere
  $$("#history .c-sel").forEach((td) => td.addEventListener("click", (e) => e.stopPropagation()));
  $$("#history .row-sel").forEach((cb) => cb.addEventListener("change", () => {
    const tr = cb.closest("tr"), id = +tr.dataset.id;
    cb.checked ? selected.add(id) : selected.delete(id);
    tr.classList.toggle("sel", cb.checked);
    updateSelection();
  }));
  updateSelection();
  clearTimeout(loadHistory._t);
  const busy = rows.some((r) => PENDING.has(r.status) || ["pending", "retrying"].includes(r.webhook?.status));
  if (busy && $("#tab-history").classList.contains("active"))
    loadHistory._t = setTimeout(loadHistory, rows.some((r) => PENDING.has(r.status)) ? 2000 : 5000);
}

function updateSelection() {
  const boxes = $$("#history .row-sel");
  const n = selected.size;
  const all = $("#select-all"), btn = $("#delete-selected");
  if (!all || !btn) return;
  all.checked = boxes.length > 0 && n === boxes.length;
  all.indeterminate = n > 0 && n < boxes.length;
  btn.hidden = n === 0;
  btn.textContent = `Supprimer (${n})`;
}

$("#select-all")?.addEventListener("change", (e) => {
  $$("#history .row-sel").forEach((cb) => {
    cb.checked = e.target.checked;
    const id = +cb.closest("tr").dataset.id;
    e.target.checked ? selected.add(id) : selected.delete(id);
    cb.closest("tr").classList.toggle("sel", e.target.checked);
  });
  updateSelection();
});

$("#delete-selected")?.addEventListener("click", async () => {
  const ids = [...selected];
  if (!ids.length) return;
  if (!confirm(`Supprimer ${ids.length} facture${ids.length > 1 ? "s" : ""} et leurs fichiers ? Cette action est définitive.`)) return;
  const btn = $("#delete-selected");
  btn.disabled = true;
  let done = 0;
  const failed = [];
  for (const id of ids) {   // one at a time: the engine deletes the row and its stored file
    btn.textContent = `Suppression… ${done + failed.length + 1}/${ids.length}`;
    try { await api(`/api/invoices/${id}`, { method: "DELETE" }); selected.delete(id); done++; }
    catch (e) { failed.push(`#${id} : ${e.message}`); }
  }
  btn.disabled = false;
  toast(failed.length ? `${done} supprimée(s), ${failed.length} échec(s) — ${failed[0]}` : `${done} facture${done > 1 ? "s" : ""} supprimée${done > 1 ? "s" : ""}`);
  refreshCounts();
  loadHistory();
});

// Webhook column: delivery status + "Envoyer" (enabled on failures and on validated invoices never sent).
const hhmm = (iso) => { try { return new Date(iso).toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" }); } catch { return ""; } };
function webhookCell(r) {
  const w = r.webhook;
  if (!me?.webhook_url && !w) return `<span class="muted">—</span>`;
  let badge;
  if (!w) badge = r.status === "validated" ? `<span class="hook none">non envoyé</span>` : `<span class="muted">—</span>`;
  else if (w.status === "sent") badge = `<span class="hook sent" title="Envoyé le ${esc((w.sent_at || "").replace("T", " ").slice(0, 16))} UTC">envoyé</span>`;
  else if (w.status === "error") badge = `<span class="hook error" title="${esc(w.last_error || "")} · ${w.attempts} tentative(s)">erreur</span>`;
  else if (w.status === "retrying") badge = `<span class="hook retrying" title="${esc(w.last_error || "")} · tentative ${w.attempts}">nouvel essai ${esc(hhmm(w.next_attempt_at))}</span>`;
  else badge = `<span class="hook pending">envoi…</span>`;
  const sendable = r.status === "validated" && me?.webhook_url && (!w || w.status === "error" || w.status === "retrying");
  const title = w?.status === "sent" ? "Déjà envoyé avec succès" : sendable ? "Envoyer cette facture au webhook maintenant" : "Rien à envoyer";
  return `${badge}<button type="button" class="btn ghost send-hook" data-id="${r.id}" ${sendable ? "" : "disabled"} title="${title}">Envoyer</button>`;
}

async function sendWebhook(btn) {
  btn.disabled = true;
  btn.textContent = "Envoi…";
  try {
    const d = await postJSON(`/api/invoices/${btn.dataset.id}/webhook`);
    toast(d.status === "sent" ? `Facture #${btn.dataset.id} envoyée` : `Échec de l'envoi : ${d.last_error}`);
  } catch (e) { toast(e.message); }
  loadHistory();
}

$("#export-all").addEventListener("click", async () => {
  const status = $("#status-filter").value || "validated,needs_review,ok";
  const rows = await api(`/api/invoices?limit=10000&status=${encodeURIComponent(status)}`);
  const full = await Promise.all(rows.map((r) => api(`/api/invoices/${r.id}`)));
  download("factures.json", full.map((r) => ({ id: r.id, filename: r.filename, status: r.status, confidence: r.confidence, ...r.data })));
});

async function refreshCounts() {
  try {
    const c = await api("/api/counts");
    const n = c.needs_review || 0;
    const rc = $("#review-count");
    rc.hidden = !n; rc.textContent = n;
  } catch {}
}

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

// Previous / next: the invoices listed in the history table, in its order, when the dialog opened.
let navIds = [], dirty = false;

async function openDetail(id, cb, keepNav = false) {
  onChange = cb;
  try { current = await api(`/api/invoices/${id}`); } catch (e) { return toast(e.message); }
  if (!keepNav) navIds = $$("#history tbody tr").map((tr) => +tr.dataset.id);
  fillDetail();
  dirty = false;
  updateNav();
  if (!dlg.open) {
    showPane("json");
    showSub("fields");
    dlg.showModal();
  }
}

function updateNav() {
  const i = navIds.indexOf(current?.id);
  $(".d-nav").hidden = i < 0 || navIds.length < 2;
  $("#d-prev").disabled = i <= 0;
  $("#d-next").disabled = i < 0 || i >= navIds.length - 1;
  $("#d-pos").textContent = i < 0 ? "" : `${i + 1} / ${navIds.length}`;
}

async function stepDetail(delta) {
  const i = navIds.indexOf(current?.id), j = i + delta;
  if (i < 0 || j < 0 || j >= navIds.length) return;
  if (dirty && !confirm("Modifications non enregistrées. Passer quand même à l'autre facture ?")) return;
  await openDetail(navIds[j], onChange, true);
}

$("#d-prev").addEventListener("click", () => stepDetail(-1));
$("#d-next").addEventListener("click", () => stepDetail(1));
dlg.addEventListener("input", () => { dirty = true; });
dlg.addEventListener("keydown", (e) => {
  if (e.altKey || e.ctrlKey || e.metaKey || !["ArrowLeft", "ArrowRight"].includes(e.key)) return;
  if (e.target.closest("input, textarea, select, [contenteditable]")) return;   // keep arrows for editing
  e.preventDefault();
  stepDetail(e.key === "ArrowLeft" ? -1 : 1);
});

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
  const pages = inv.pages ? ` · ${inv.pages.map((p) => `p${p.page} : ${p.kind}`).join(", ")}` : "";
  const reviewed = inv.reviewed_at ? ` · validée par ${inv.reviewed_by || "?"} le ${inv.reviewed_at.slice(0, 16).replace("T", " à ")}` : "";
  const secs = inv.duration_ms != null ? `${(inv.duration_ms / 1000).toFixed(1).replace(".", ",")} s` : "";
  const tech = me?.is_admin && inv.model ? `${inv.model} · ` : "";
  $("#d-meta").innerHTML = esc(`${tech}${secs}${pages}`) +
    (v.confidence != null ? ` · confiance ${confPill(v.confidence)}` : "") + esc(reviewed);
  $("#d-error").hidden = !inv.error;
  $("#d-error").textContent = inv.error || "";
  renderIssues(v.issues || []);
  renderForm(inv);
  $("#d-raw").textContent = inv.raw_output || "";
  $("#d-raw-wrap").hidden = !inv.raw_output || !me?.is_admin;
  const busy = PENDING.has(inv.status);
  $("#d-save").disabled = busy || !inv.data;
  $("#d-approve").disabled = busy || !inv.data || inv.status === "validated";
}

const SEV_LABEL = { error: "erreur", warning: "alerte", info: "info" };
function renderIssues(issues) {
  const ul = $("#d-issues");
  ul.innerHTML = issues.map((i, k) =>
    `<li class="sev-${esc(i.severity)}" data-k="${k}"><span class="sev">${esc(SEV_LABEL[i.severity] || i.severity)}</span> ${esc(i.message)}</li>`).join("");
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
  ["email", "E-mail"], ["phone", "Téléphone"], ["iban", "RIB / IBAN"]];
const AMOUNT_FIELDS = [["subtotal", "Total HT"], ["discount", "Remise"], ["shipping", "Frais de port / transport"],
  ["total", "Total TTC"], ["withholding_tax", "Retenue à la source (RAS)"], ["amount_paid", "Acompte / déjà réglé"], ["amount_due", "Net à payer"]];
const OTHER_FIELDS = [["payment_terms", "Mode / conditions de règlement"], ["payment_details", "Coordonnées bancaires"],
  ["notes", "Notes (dont montant en lettres)"]];
const NUMERIC = new Set(["subtotal", "discount", "shipping", "total", "withholding_tax", "amount_paid", "amount_due", "rate", "base", "amount",
  "quantity", "unit_price", "tax_rate"]);
const TAX_COLS = [["label", "Libellé"], ["rate", "Taux %"], ["base", "Base HT"], ["amount", "Montant"]];
const ITEM_COLS = [["reference", "Réf."], ["description", "Désignation"], ["quantity", "Qté"], ["unit", "Unité"],
  ["unit_price", "PU HT"], ["discount", "Remise"], ["tax_rate", "TVA %"], ["amount", "Montant HT"]];
const DOC_TYPES = [["invoice", "Facture"], ["receipt", "Reçu"], ["credit_note", "Avoir"], ["quote", "Devis"], ["other", "Autre"]];

function fieldMeta(path) {
  const v = current.validation || {};
  const src = (current.sources || {})[path];
  const flagged = (v.issues || []).some((i) => i.severity !== "info" && (i.fields || []).includes(path));
  return { conf: (v.field_confidence || {})[path], src, flagged, ev: (v.evidence || {})[path] };
}

const LOCATE_ICON = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="7"/><path d="M12 2v4M12 18v4M2 12h4M18 12h4"/></svg>`;

function inputRow(path, label, value) {
  const m = fieldMeta(path);
  const orig = m.src && typeof m.src.original_value === "string" && String(m.src.original_value) !== String(value ?? "")
    ? `<span class="orig" title="tel qu'imprimé sur la facture">« ${esc(m.src.original_value)} »</span>` : "";
  const locate = m.src && (m.src.evidence || []).length ? `<button type="button" class="locate" data-path="${esc(path)}" aria-label="Voir sur le document" title="Voir sur le document">${LOCATE_ICON}</button>` : "";
  const key = path.split(".").pop();
  const input = path === "document_type"
    ? `<select data-path="${path}">${DOC_TYPES.map(([t, l]) => `<option value="${t}" ${t === value ? "selected" : ""}>${l}</option>`).join("")}</select>`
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
      ? `<button type="button" class="locate" data-path="${path}" aria-label="Voir sur le document">${LOCATE_ICON}</button>` : "";
    return `<tr class="${m.flagged ? "flagged" : ""}">${cols.map(([k, l]) => {
      const cm = kind === "taxes" ? fieldMeta(`${path}.${k}`) : {};
      return `<td class="${cm.flagged ? "flagged" : ""}"><input aria-label="${esc(l)}" data-row="${kind}" data-key="${k}" ${NUMERIC.has(k) ? 'inputmode="decimal" data-num="1"' : ""} value="${esc(r[k] ?? "")}"></td>`;
    }).join("")}<td class="tight">${confPill(m.conf)}${locate}</td><td class="tight"><button type="button" class="icon rm" aria-label="Supprimer la ligne">✕</button></td></tr>`;
  }).join("");
  return `<div class="tbl-wrap"><table class="edit" data-kind="${kind}"><thead>${head}</thead><tbody>${body}</tbody></table></div>
    <button type="button" class="btn ghost add-row" data-kind="${kind}">+ Ajouter une ligne</button>`;
}

function renderForm(inv) {
  const d = inv.data;
  const f = $("#d-form");
  if (!d) { f.innerHTML = `<p class="muted">Pas encore de données extraites.</p>`; return; }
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
  fillDetail(); dirty = false; onChange?.(current); refreshCounts();
  return current;
}

$("#d-save").onclick = async () => {
  try {
    let data;
    if ($("#d-sub-json").classList.contains("active")) {
      try { data = JSON.parse($("#d-editor").value); } catch (e) { return toast(`JSON invalide : ${e.message}`); }
    } else data = collectForm();
    await save(data);
    toast(current.status === "validated" ? "Enregistré · tous les contrôles passent" : `Enregistré · ${plural(current.validation?.errors ?? 0, "problème")} restant(s)`);
  } catch (e) { toast(e.message); }
};
$("#d-approve").onclick = async () => {
  try {
    const data = $("#d-sub-json").classList.contains("active") ? JSON.parse($("#d-editor").value) : collectForm();
    if (JSON.stringify(data) !== JSON.stringify(current.data)) await save(data);
    current = await postJSON(`/api/invoices/${current.id}/approve`);
    fillDetail(); onChange?.(current); refreshCounts(); toast("Facture validée");
  } catch (e) { toast(e.message); }
};
$("#d-copy").onclick = async () => { await navigator.clipboard.writeText(JSON.stringify(collectForm(), null, 2)); toast("Copié"); };
$("#d-download").onclick = () => download(`facture-${current.id}.json`, { ...collectForm(), _validation: current.validation, _sources: current.sources });
$("#d-reextract").onclick = async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  try {
    current = await postJSON(`/api/invoices/${current.id}/reextract`);
    while (PENDING.has(current.status) && dlg.open) {
      btn.textContent = statusText(current);
      fillDetail();
      await new Promise((r) => setTimeout(r, 1500));
      current = await api(`/api/invoices/${current.id}`);
    }
    fillDetail(); onChange?.(current);
  } catch (err) { toast(err.message); }
  btn.disabled = false; btn.textContent = "Ré-extraire";
};
$("#d-delete").onclick = async () => {
  if (!confirm(`Supprimer la facture #${current.id} et son fichier ?`)) return;
  try {
    await api(`/api/invoices/${current.id}`, { method: "DELETE" });
    dlg.close(); toast("Facture supprimée"); refreshCounts();
    if ($("#tab-history").classList.contains("active")) loadHistory();
  } catch (e) { toast(e.message); }
};

// ---------------------------------------------------------------- account
function renderAccount() {
  const u = me.usage;
  const rows = [["Nom", [me.first_name, me.last_name].filter(Boolean).join(" ") || "—"], ["E-mail", me.email],
    ["Société", me.company || "—"], ["ICE", me.ice || "—"], ["Téléphone", me.phone || "—"],
    ["Inscrit le", (me.created_at || "").slice(0, 10).split("-").reverse().join("/")]];
  $("#profile").innerHTML = rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
  const quota = u.quota == null ? "Factures illimitées" : `${u.used} / ${u.quota} factures${u.period === "month" ? " ce mois-ci" : ""}`;
  const req = me.requested_plan ? `<p style="margin:12px 0 0"><span class="tag">Demande en cours : ${esc(planLabel(me.requested_plan))}</span></p>` : "";
  $("#current-plan").innerHTML = `<p class="big">${esc(u.plan_label)}</p><p class="muted" style="margin:0">${esc(quota)} · ${plural(me.invoices_total, "facture")} depuis l'inscription</p>${req}`;
  $("#plan-cards").innerHTML = PLANS.filter((p) => p.id !== "free").map((p) => {
    const isCur = p.id === me.plan;
    const asked = p.id === me.requested_plan;
    const q = p.quota == null ? "Factures illimitées" : `${p.quota.toLocaleString("fr-FR")} factures${p.period === "month" ? " / mois" : ""}`;
    const action = isCur ? `<span class="tag" style="align-self:flex-start;margin-top:10px">Formule actuelle</span>`
      : asked ? `<button class="btn ghost" type="button" disabled>Demande envoyée</button>`
      : `<button class="btn ${p.id === "onprem" ? "ghost" : ""}" type="button" data-plan="${p.id}">${p.id === "onprem" ? "Demander un devis" : "Demander cette formule"}</button>`;
    return `<div class="plan-card ${isCur ? "current" : ""}"><b>${esc(p.label)}</b><span class="q">${esc(q)}</span><span class="p">${esc(p.price)}</span>${action}</div>`;
  }).join("");
  $$("#plan-cards [data-plan]").forEach((b) => (b.onclick = async () => {
    try {
      me = await postJSON("/auth/plan-request", { plan: b.dataset.plan });
      renderAccount(); toast("Demande envoyée : nous revenons vers vous rapidement.");
    } catch (e) { toast(e.message); }
  }));
}
const planLabel = (id) => (PLANS.find((p) => p.id === id) || {}).label || id;

// ---------------------------------------------------------------- account settings: review + webhook + auth
let acct = null;
let secretShown = false;

$$("#tab-account .subnav button").forEach((b) => (b.onclick = () => showAcctPane(b.dataset.acct)));
function showAcctPane(name) {
  $$("#tab-account .subnav button").forEach((x) => { x.classList.toggle("active", x.dataset.acct === name); x.setAttribute("aria-selected", x.dataset.acct === name); });
  $$(".acct-pane").forEach((p) => p.classList.toggle("active", p.id === `acct-${name}`));
}

function renderSettings() {
  $("#set-review").checked = acct.review_required;
  $("#set-review-help").textContent = acct.review_required
    ? "Activée : chaque facture extraite attend votre validation dans « À vérifier ». Les anomalies détectées y sont signalées."
    : "Désactivée : chaque facture extraite est validée automatiquement, sans vérification. Les anomalies restent visibles dans le détail.";
  const form = $("#webhook-form");
  if (document.activeElement !== form.webhook_url) form.webhook_url.value = acct.webhook_url || "";
  $("#webhook-test").disabled = !acct.webhook_url;
  $("#signature-on").hidden = !acct.webhook_url;
  $("#signature-off").hidden = !!acct.webhook_url;
  $("#webhook-secret").textContent = secretShown ? acct.webhook_secret || "" : "••••••••••••";
  $("#secret-show").textContent = secretShown ? "Masquer" : "Afficher";
  const last = $("#webhook-last");
  if (!acct.webhook_url) last.innerHTML = "";
  else if (!acct.webhook_last_at) last.innerHTML = `<span class="muted">Aucun envoi pour l'instant.</span>`;
  else {
    const when = acct.webhook_last_at.slice(0, 16).replace("T", " à ");
    last.innerHTML = acct.webhook_last_status === "ok"
      ? `<span class="ok-text">Dernier envoi réussi</span> <span class="muted">· ${esc(when)} UTC</span>`
      : `<span class="err-text">Dernier envoi en échec : ${esc(acct.webhook_last_status)}</span> <span class="muted">· ${esc(when)} UTC</span>`;
  }
  renderAuth();
}

// ---- authentication form
const authForm = $("#auth-form");
function renderAuth() {
  const a = acct.webhook_auth || { type: "none" };
  if (authForm.contains(document.activeElement)) return;  // don't overwrite while typing
  authForm.reset();
  authForm.querySelector(`input[name=type][value="${a.type}"]`).checked = true;
  for (const [k, v] of Object.entries(a)) {
    const el = authForm.elements[k];
    if (el && k !== "type") el.value = v ?? "";
  }
  if (a.type === "oauth2" && !a.client_auth) authForm.client_auth.value = "basic";
  syncAuthFields();
}
function syncAuthFields() {
  const t = authForm.querySelector("input[name=type]:checked").value;
  $$(".auth-fields", authForm).forEach((f) => (f.hidden = f.dataset.auth !== t));
  $$(".auth-types label", authForm).forEach((l) => l.classList.toggle("on", l.querySelector("input").checked));
}
authForm.addEventListener("change", (e) => { if (e.target.name === "type") syncAuthFields(); });
authForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const type = authForm.querySelector("input[name=type]:checked").value;
  const auth = { type };
  $$(`.auth-fields[data-auth="${type}"] [name]`, authForm).forEach((el) => (auth[el.name] = el.value));
  try {
    acct = await putJSON("/auth/settings", { webhook_auth: auth });
    document.activeElement?.blur?.();
    renderSettings();
    toast(type === "none" ? "Authentification : signature seule" : "Authentification enregistrée");
  } catch (ex) { toast(ex.message); }
});

// ---- code samples
$$(".code-tabs .subtabs button").forEach((b) => (b.onclick = () => {
  $$(".code-tabs .subtabs button").forEach((x) => x.classList.toggle("active", x === b));
  $$(".code-tabs pre").forEach((p) => p.classList.toggle("active", p.dataset.code === b.dataset.code));
}));

async function loadAccountSettings() {
  acct = await api("/auth/settings");
  renderSettings();
  loadApiClients();
}

// ---- API clients (public /v1 API)
const fmtWhen = (t) => (t ? esc(t.slice(0, 16).replace("T", " ")) + " UTC" : '<span class="muted">jamais</span>');
async function loadApiClients() {
  const rows = await api("/auth/api-clients");
  $("#api-clients").innerHTML = rows.length
    ? rows.map((c) => `<tr><td>${esc(c.name)}</td><td><code>${esc(c.client_id)}</code></td><td>${fmtWhen(c.created_at)}</td>
        <td>${fmtWhen(c.last_used_at)}</td><td><button class="btn plain" type="button" data-revoke="${c.id}" data-name="${esc(c.name)}">Révoquer</button></td></tr>`).join("")
    : `<tr><td colspan="5" class="muted">Aucun client API.</td></tr>`;
}
$("#api-client-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const c = await postJSON("/auth/api-clients", { name: e.target.name.value });
    e.target.reset();
    $("#api-token-name").textContent = c.name;
    $("#api-token-value").textContent = c.token;
    $("#api-token-once").hidden = false;
    loadApiClients();
  } catch (ex) { toast(ex.message); }
});
$("#api-token-copy").onclick = async () => { await navigator.clipboard.writeText($("#api-token-value").textContent); toast("Jeton copié"); };
$("#api-clients").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-revoke]");
  if (!b || !confirm(`Révoquer « ${b.dataset.name} » ? Les appels avec son jeton seront refusés immédiatement.`)) return;
  try { await api(`/auth/api-clients/${b.dataset.revoke}`, { method: "DELETE" }); $("#api-token-once").hidden = true; loadApiClients(); toast("Client révoqué"); }
  catch (ex) { toast(ex.message); }
});

$("#set-review").addEventListener("change", async (e) => {
  try {
    acct = await putJSON("/auth/settings", { review_required: e.target.checked });
    me.review_required = acct.review_required;
    renderSettings();
    toast(acct.review_required ? "Vérification activée pour les prochaines factures" : "Les prochaines factures seront validées automatiquement");
  } catch (ex) { e.target.checked = !e.target.checked; toast(ex.message); }
});

$("#webhook-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const had = !!acct.webhook_url;
    acct = await putJSON("/auth/settings", { webhook_url: e.target.webhook_url.value });
    me.webhook_url = acct.webhook_url;
    document.activeElement?.blur?.();
    renderSettings();
    toast(acct.webhook_url ? (had ? "URL enregistrée" : "Webhook activé : copiez le secret de signature ci-dessous") : "Webhook désactivé");
  } catch (ex) { toast(ex.message); }
});

$("#webhook-test").onclick = async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  try {
    const r = await postJSON("/auth/settings/webhook-test");
    acct = r; renderSettings();
    toast(r.ok ? "Test reçu par votre serveur" : `Échec du test : ${r.error}`);
  } catch (ex) { toast(ex.message); }
  btn.disabled = !acct.webhook_url;
};
$("#secret-show").onclick = () => { secretShown = !secretShown; renderSettings(); };
$("#secret-copy").onclick = async () => { await navigator.clipboard.writeText(acct.webhook_secret || ""); toast("Secret copié"); };
$("#secret-rotate").onclick = async () => {
  if (!confirm("Régénérer le secret ? Votre serveur devra utiliser le nouveau pour vérifier les signatures.")) return;
  try { acct = await postJSON("/auth/settings/webhook-secret"); secretShown = true; renderSettings(); toast("Nouveau secret généré"); }
  catch (ex) { toast(ex.message); }
};

// ---------------------------------------------------------------- admin: accounts
$$("#tab-admin .subnav button").forEach((b) => (b.onclick = () => {
  $$("#tab-admin .subnav button").forEach((x) => x.classList.toggle("active", x === b));
  $$(".admin-pane").forEach((p) => p.classList.toggle("active", p.id === `admin-${b.dataset.admin}`));
}));

const planOptions = (sel) => PLANS.map((p) => `<option value="${p.id}" ${p.id === sel ? "selected" : ""}>${esc(p.label)}</option>`).join("");

async function loadUsers() {
  const users = await api("/admin/users");
  $("#users-body").innerHTML = users.map((u) => `
    <tr data-id="${u.id}">
      <td><b>${esc(u.email)}</b><br><span class="small muted">${esc([u.first_name, u.last_name].filter(Boolean).join(" "))}</span>
        ${u.requested_plan ? `<br><span class="tag">demande : ${esc(planLabel(u.requested_plan))}</span>` : ""}</td>
      <td>${esc(u.company || "")}</td>
      <td><select data-f="plan" aria-label="Formule">${planOptions(u.plan)}</select></td>
      <td class="num">${u.invoices_used}${u.usage.quota != null ? ` / ${u.usage.quota}` : ""}
        ${u.invoices_used ? `<button class="btn ghost" type="button" data-reset title="Remettre le compteur à zéro">0</button>` : ""}</td>
      <td class="num">${u.invoices_total}</td>
      <td><input type="checkbox" data-f="is_admin" aria-label="Administrateur" ${u.is_admin ? "checked" : ""} ${u.id === me.id ? "disabled" : ""}></td>
      <td>${u.id === me.id ? "" : `<button class="btn danger" type="button" data-del>Supprimer</button>`}</td>
    </tr>`).join("");
  $$("#users-body tr").forEach((tr) => {
    const id = tr.dataset.id;
    const upd = async (body, msg) => {
      try { await putJSON(`/admin/users/${id}`, body); toast(msg); loadUsers(); if (+id === me.id) loadMe(); }
      catch (e) { toast(e.message); loadUsers(); }
    };
    $("[data-f=plan]", tr).onchange = (e) => upd({ plan: e.target.value }, "Formule mise à jour");
    const adm = $("[data-f=is_admin]", tr);
    adm.onchange = () => upd({ is_admin: adm.checked }, "Droits mis à jour");
    const reset = $("[data-reset]", tr);
    if (reset) reset.onclick = () => upd({ invoices_used: 0 }, "Compteur remis à zéro");
    const del = $("[data-del]", tr);
    if (del) del.onclick = async () => {
      if (!confirm("Supprimer ce compte ? Ses factures restent dans le moteur.")) return;
      try { await api(`/admin/users/${id}`, { method: "DELETE" }); toast("Compte supprimé"); loadUsers(); } catch (e) { toast(e.message); }
    };
  });
}

$("#new-user").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    await postJSON("/admin/users", { email: f.email.value, password: f.password.value, plan: f.plan.value, is_admin: f.is_admin.checked });
    f.reset(); toast("Compte créé"); loadUsers();
  } catch (ex) { toast(ex.message); }
});

// ---------------------------------------------------------------- admin: engine settings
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
  const ex = s.provider === "anthropic" ? `Claude · ${s.anthropic_model}` : `${s.openai_model}`;
  const ocr = { service: "PaddleOCR-VL", vl: "PaddleOCR-VL (texte)", none: "sans OCR" }[s.ocr_backend] || s.ocr_backend;
  $("#model-badge").textContent = `Modèles actifs : ${ex} · ${ocr}`;
  refreshQueue();
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await putJSON("/api/settings", Object.fromEntries(new FormData(form).entries()));
    await loadSettings();
    $("#settings-msg").textContent = "Enregistré.";
    setTimeout(() => ($("#settings-msg").textContent = ""), 2000);
  } catch (ex) { toast(ex.message); }
});

async function refreshQueue() {
  try {
    const q = await api("/api/queue");
    $("#queue-info").innerHTML =
      `${q.workers} worker${q.workers > 1 ? "s" : ""} · ${q.pool ? q.pool.busy : q.processing} en cours · ${q.queued} en attente<br>` +
      (q.queue && !q.queue.ok ? `File d'attente : <span style="color:var(--err)">${esc(q.queue.error)}</span><br>` : "") +
      `<br>Base de données du moteur : ${esc(q.database)}` +
      `<br>Workers intégrés : ${q.embedded ? `${q.pool?.running ?? 0} actifs` : "désactivés (lancer <code>python -m app.worker</code>)"}` +
      (q.pool?.error ? `<br><span style="color:var(--err)">${esc(q.pool.error)}</span>` : "");
  } catch (e) { $("#queue-info").textContent = e.message; }
}

// ---------------------------------------------------------------- start
(async function start() {
  try { PLANS = (await api("/auth/config")).plans; } catch {}
  $("#new-user-plan").innerHTML = planOptions("free");
  await loadMe();
  if (location.hash === "#webhook" || location.hash === "#api") { showTab("account"); showAcctPane(location.hash.slice(1)); }   // links from /docs
  refreshCounts();
  setInterval(refreshCounts, 15000);
})();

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

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.remove("show"), 2200);
}

function money(v, cur) {
  if (v == null) return "";
  try { return new Intl.NumberFormat(undefined, { style: "currency", currency: cur || "USD" }).format(v); }
  catch { return `${v} ${cur || ""}`.trim(); }
}

function download(name, obj) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([JSON.stringify(obj, null, 2)], { type: "application/json" }));
  a.download = name;
  a.click();
  URL.revokeObjectURL(a.href);
}

// ---------------------------------------------------------------- tabs
$$("nav button").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));
function showTab(name) {
  $$("nav button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  $$(".tab").forEach((t) => t.classList.toggle("active", t.id === `tab-${name}`));
  if (name === "history") loadHistory();
  if (name === "settings") loadSettings();
}

// ---------------------------------------------------------------- model badge
async function refreshBadge() {
  const s = await api("/api/settings");
  $("#model-badge").textContent = s.provider === "anthropic"
    ? `Claude · ${s.anthropic_model}`
    : `Local · ${s.openai_model} @ ${s.openai_base_url.replace(/^https?:\/\//, "")}`;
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
  if (!files.length) return toast("Only images and PDFs are supported");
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
  // All files in one request; the server queues one Kafka job per image and returns at once.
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
  if (inv.status === "processing") return "Extracting…";
  if (inv.status !== "ok") return esc(inv.error || "Failed");
  const parts = [inv.vendor_name, inv.invoice_number && `#${inv.invoice_number}`, inv.invoice_date, money(inv.total, inv.currency)].filter(Boolean);
  const secs = (inv.pages?.length > 1 ? ` · ${inv.pages.length} pages` : "") +
    (inv.duration_ms ? ` · ${(inv.duration_ms / 1000).toFixed(1)}s` : "");
  return esc(parts.join(" · ") || "No fields found") + `<span class="small">${secs}</span>`;
}

function renderCard(card, inv) {
  $(".sum", card).innerHTML = summary(inv);
  const pdfThumb = $(".thumb-pdf", card);
  if (pdfThumb && inv.id && inv.mime_type === "application/pdf")
    pdfThumb.outerHTML = `<img src="/api/invoices/${inv.id}/page/1?dpi=40" alt="">`;
  const a = $(".actions", card);
  a.innerHTML = `<span class="status ${inv.status}">${inv.status}</span> `;
  if (inv.id && !PENDING.has(inv.status)) {
    const btn = document.createElement("button");
    btn.className = "secondary";
    btn.textContent = inv.status === "ok" ? "View JSON" : "Details";
    btn.onclick = () => openDetail(inv.id, (updated) => renderCard(card, updated));
    a.append(btn);
  }
}

// ---------------------------------------------------------------- history
let searchTimer;
$("#search").addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(loadHistory, 250); });

async function loadHistory() {
  const q = $("#search").value.trim();
  const rows = await api(`/api/invoices${q ? `?q=${encodeURIComponent(q)}` : ""}`);
  $("#history-empty").hidden = rows.length > 0;
  $("#history tbody").innerHTML = rows.map((r) => `
    <tr data-id="${r.id}">
      <td class="c-id">${r.id}</td><td class="c-file" title="${esc(r.filename)}">${esc(r.filename)}</td>
      <td class="c-vendor">${esc(r.vendor_name) || '<span class="muted">No vendor</span>'}</td>
      <td class="c-number">${esc(r.invoice_number)}</td><td class="c-date">${esc(r.invoice_date)}</td>
      <td class="c-total num">${esc(money(r.total, r.currency))}</td><td class="c-model small">${esc(r.model)}</td>
      <td class="c-status"><span class="status ${r.status}">${r.status}${r.edited ? " · edited" : ""}</span></td>
    </tr>`).join("");
  $$("#history tbody tr").forEach((tr) => tr.addEventListener("click", () => openDetail(+tr.dataset.id, loadHistory)));
  clearTimeout(loadHistory._t);
  if (rows.some((r) => PENDING.has(r.status)) && $("#tab-history").classList.contains("active"))
    loadHistory._t = setTimeout(loadHistory, 2000);
}

$("#export-all").addEventListener("click", async () => {
  const rows = await api("/api/invoices?limit=10000");
  const full = await Promise.all(rows.filter((r) => r.status === "ok").map((r) => api(`/api/invoices/${r.id}`)));
  download("invoices.json", full.map((r) => ({ id: r.id, filename: r.filename, created_at: r.created_at, ...r.data })));
});

// ---------------------------------------------------------------- detail dialog
const dlg = $("#detail");
let current = null, onChange = null;
$("[data-close]", dlg).onclick = () => dlg.close();
// On phones the detail view shows one pane at a time.
function showPane(name) {
  dlg.dataset.pane = name;
  $$(".pane-switch button", dlg).forEach((b) => b.classList.toggle("active", b.dataset.pane === name));
}
$$(".pane-switch button", dlg).forEach((b) => (b.onclick = () => showPane(b.dataset.pane)));
dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); });

async function openDetail(id, cb) {
  onChange = cb;
  current = await api(`/api/invoices/${id}`);
  fillDetail();
  showPane("json");
  dlg.showModal();
}

function fillDetail() {
  const inv = current;
  $("#d-title").textContent = `#${inv.id} · ${inv.filename}`;
  const src = `/api/invoices/${inv.id}/image?t=${encodeURIComponent(inv.created_at)}`;
  const view = $("#d-view");
  if (view.dataset.src !== src) {
    view.dataset.src = src;
    // PDFs as rendered page images: works everywhere, including mobile browsers without inline PDF.
    view.innerHTML = inv.mime_type === "application/pdf"
      ? Array.from({ length: inv.page_count || 1 }, (_, i) =>
          `<img src="/api/invoices/${inv.id}/page/${i + 1}" alt="Page ${i + 1}" loading="lazy">`).join("")
      : `<img src="${src}" alt="">`;
  }
  const tok = inv.input_tokens != null ? ` · ${inv.input_tokens} in / ${inv.output_tokens} out tokens` : "";
  $("#d-open").href = src;
  const pages = inv.pages ? ` · ${inv.pages.map((p) => `p${p.page}: ${p.kind}`).join(", ")}` : "";
  $("#d-meta").textContent = `${inv.provider || ""} · ${inv.model || ""} · ${inv.duration_ms ?? "?"} ms${tok}${pages}${inv.edited ? " · edited by hand" : ""}`;
  $("#d-error").hidden = !inv.error;
  $("#d-error").textContent = inv.error || "";
  $("#d-editor").value = inv.data ? JSON.stringify(inv.data, null, 2) : "";
  $("#d-raw").textContent = inv.raw_output || "";
  $("#d-raw-wrap").hidden = !inv.raw_output;
}

$("#d-save").onclick = async () => {
  let data;
  try { data = JSON.parse($("#d-editor").value); } catch (e) { return toast(`Invalid JSON: ${e.message}`); }
  current = await api(`/api/invoices/${current.id}`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });
  fillDetail(); onChange?.(current); toast("Saved");
};
$("#d-copy").onclick = async () => { await navigator.clipboard.writeText($("#d-editor").value); toast("Copied"); };
$("#d-download").onclick = () => {
  try { download(`invoice-${current.id}.json`, JSON.parse($("#d-editor").value)); } catch { toast("Invalid JSON"); }
};
$("#d-reextract").onclick = async (e) => {
  e.target.disabled = true; e.target.textContent = "Extracting…";
  try {
    current = await api(`/api/invoices/${current.id}/reextract`, { method: "POST" });
    while (PENDING.has(current.status) && dlg.open) {
      e.target.textContent = current.status === "queued" ? "Queued…" : "Extracting…";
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
  await api("/api/settings", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(values) });
  await loadSettings(); await refreshBadge();
  $("#settings-msg").textContent = "Saved."; setTimeout(() => ($("#settings-msg").textContent = ""), 2000);
});

async function refreshQueue() {
  try {
    const q = await api("/api/queue");
    const b = $("#queue-badge");
    if (!q.kafka.ok) {
      b.textContent = "Kafka unreachable";
      b.style.color = "var(--err)";
    } else {
      const running = q.pool ? q.pool.busy : q.processing;
      b.textContent = `${q.workers} workers · ${running} running · ${q.queued} queued`;
      b.style.color = "";
    }
    $("#queue-info").innerHTML = `Kafka <code>${esc(q.kafka.bootstrap)}</code>, topic <code>${esc(q.kafka.topic)}</code>` +
      (q.kafka.ok ? `, ${q.kafka.partitions} partitions` : ` · <span style="color:var(--err)">${esc(q.kafka.error)}</span>`) +
      `<br>Embedded workers: ${q.embedded ? `${q.pool?.running ?? 0} running` : "off (run <code>python -m app.worker</code>)"}` +
      (q.pool?.error ? `<br><span style="color:var(--err)">${esc(q.pool.error)}</span>` : "");
  } catch {}
  setTimeout(refreshQueue, 3000);
}

refreshBadge();
refreshQueue();

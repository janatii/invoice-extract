// Developer docs (FR / EN): copy buttons, language tabs, language switch, the reader's own configuration.
(function () {
  const EN = document.documentElement.lang === "en";
  const T = EN
    ? { copy: "Copy", copied: "Copied", failed: "Failed", noUrl: "No URL configured.", setUp: "Set it up",
        url: "URL", auth: "Authentication", none: "Nothing sent yet.", ok: "Last delivery succeeded",
        ko: "Last delivery failed",
        labels: { none: "signature only", bearer: "Bearer token", basic: "HTTP Basic", header: "custom header", oauth2: "OAuth2" } }
    : { copy: "Copier", copied: "Copié", failed: "Échec", noUrl: "Aucune URL configurée.", setUp: "La configurer",
        url: "URL", auth: "Authentification", none: "Aucun envoi pour l'instant.", ok: "Dernier envoi réussi",
        ko: "Dernier envoi en échec",
        labels: { none: "signature seule", bearer: "jeton Bearer", basic: "HTTP Basic", header: "en-tête personnalisé", oauth2: "OAuth2" } };

  // language switch: remembered for the docs only (cookie read by /docs)
  document.querySelectorAll("[data-docs-lang]").forEach((a) => a.addEventListener("click", () => {
    document.cookie = `docs_lang=${a.dataset.docsLang}; path=/docs; max-age=31536000; samesite=lax`;
  }));

  // API examples use this site's own address
  document.querySelectorAll(".base-url").forEach((e) => (e.textContent = location.origin));

  document.querySelectorAll(".code .copy").forEach((b) => b.addEventListener("click", async () => {
    const text = b.parentElement.querySelector("pre").innerText;
    try { await navigator.clipboard.writeText(text); b.textContent = T.copied; } catch { b.textContent = T.failed; }
    setTimeout(() => (b.textContent = T.copy), 1500);
  }));

  document.querySelectorAll(".tabs-code").forEach((box) => {
    const btns = [...box.querySelectorAll(".tl button")], codes = [...box.querySelectorAll(".code")];
    btns.forEach((b, i) => b.addEventListener("click", () => {
      btns.forEach((x, j) => x.classList.toggle("on", j === i));
      codes.forEach((c, j) => c.classList.toggle("on", j === i));
    }));
  });

  (async () => {
    try {
      const s = await api("/auth/settings");
      document.getElementById("mine").hidden = false;
      document.getElementById("mine-url").innerHTML = s.webhook_url
        ? `${T.url} : <code>${esc(s.webhook_url)}</code>` : `${T.noUrl} <a href="/app#webhook">${T.setUp}</a>`;
      document.getElementById("mine-auth").textContent = `${T.auth} : ${T.labels[(s.webhook_auth || {}).type] || T.labels.none}`;
      document.getElementById("mine-last").innerHTML = !s.webhook_last_at ? T.none
        : s.webhook_last_status === "ok" ? `<span class="ok">${T.ok}</span> · ${esc(s.webhook_last_at.replace("T", " ").slice(0, 16))} UTC`
        : `<span class="ko">${T.ko} : ${esc(s.webhook_last_status)}</span>`;
    } catch {}
  })();
})();

// Sign-up and login forms.
(async function () {
  const form = $("#auth-form");
  const err = $("#form-error");
  const mode = form.dataset.mode; // signup | login

  try {
    const cfg = await api("/auth/config");
    if (mode === "signup" && !cfg.signup) {
      form.hidden = true;
      $("#closed").hidden = false;
    }
    if (mode === "login" && !cfg.signup) $$(".signup-link").forEach((a) => (a.hidden = true));
    if (!cfg.marketing) $$("a[href='/']").forEach((a) => a.setAttribute("href", "/connexion"));
  } catch {}

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    err.hidden = true;
    const data = Object.fromEntries(new FormData(form).entries());
    if (mode === "signup") data.accept = !!form.accept.checked;
    const btn = $("button[type=submit]", form);
    btn.disabled = true;
    try {
      await api(mode === "signup" ? "/auth/signup" : "/auth/login", { method: "POST", json: data });
      location.href = "/app";
    } catch (ex) {
      err.textContent = ex.message;
      err.hidden = false;
      btn.disabled = false;
    }
  });
})();

// Admin portal helpers. No outside libraries.
(() => {
  "use strict";
  document.querySelectorAll("[data-confirm]").forEach((b) =>
    b.addEventListener("click", (e) => { if (!confirm(b.dataset.confirm)) e.preventDefault(); }));
  document.querySelectorAll(".ts").forEach((c) => {
    const t = parseFloat(c.dataset.ts);
    c.textContent = t ? new Date(t * 1000).toLocaleString() : "never";
  });

  function show(box, ok, title, lines) {
    box.hidden = false;
    box.className = "result " + (ok ? "good" : "bad");
    box.replaceChildren();
    const h = document.createElement("b");
    h.textContent = title;
    box.appendChild(h);
    (lines || []).forEach((l) => {
      const d = document.createElement("div");
      if (l && l.warn) { d.className = "warnline"; d.textContent = l.text; } else d.textContent = l;
      box.appendChild(d);
    });
  }
  async function post(url, form, extra) {
    const fd = new FormData(form);
    Object.entries(extra || {}).forEach(([k, v]) => fd.set(k, v));
    const r = await fetch(url, { method: "POST", body: fd });
    try { return await r.json(); } catch (e) { return { ok: false, message: "Server error (" + r.status + ")" }; }
  }

  // ---- model form
  const mform = document.getElementById("model-form");
  if (mform) {
    const box = document.getElementById("test-result");
    const provider = document.getElementById("provider"), url = document.getElementById("base_url");
    provider.addEventListener("change", () => {
      if (provider.value === "ollama" && /\/v1\/?$/.test(url.value)) url.value = "http://127.0.0.1:11434";
      if (provider.value === "openai" && /:11434\/?$/.test(url.value)) url.value = "http://127.0.0.1:11434/v1";
    });
    document.getElementById("fetch-models").addEventListener("click", async (e) => {
      e.target.disabled = true;
      const j = await post("/portal/models/test", mform, { only_list: "1" });
      e.target.disabled = false;
      const dl = document.getElementById("model-list");
      dl.replaceChildren();
      (j.models || []).forEach((m) => { const o = document.createElement("option"); o.value = m; dl.appendChild(o); });
      show(box, j.ok, j.message, j.models && j.models.length ? ["Models on the server: " + j.models.join(", ")] : []);
    });
    document.getElementById("test-model").addEventListener("click", async (e) => {
      e.target.disabled = true; e.target.textContent = "Testing…";
      const j = await post("/portal/models/test", mform);
      e.target.disabled = false; e.target.textContent = "Test model";
      show(box, j.ok, j.ok ? "Model works" : "Model test failed", [j.message]);
    });
  }

  // ---- database form
  const dform = document.getElementById("db-form");
  if (dform) {
    const box = document.getElementById("test-result");
    const type = document.getElementById("db_type"), port = document.getElementById("port");
    const label = document.getElementById("dbname-label");
    const sync = (changed) => {
      const opt = type.options[type.selectedIndex];
      const sqlite = type.value === "sqlite";
      document.querySelectorAll(".net").forEach((n) => { n.hidden = sqlite; });
      label.textContent = sqlite ? "Full path of the .db file on this server" : type.value === "oracle" ? "Service name" : "Database name";
      if (changed && opt.dataset.port !== "0") port.value = opt.dataset.port;
    };
    type.addEventListener("change", () => sync(true));
    sync(false);
    document.getElementById("test-db").addEventListener("click", async (e) => {
      e.target.disabled = true; e.target.textContent = "Connecting…";
      const j = await post("/portal/databases/test", dform);
      e.target.disabled = false; e.target.textContent = "Test connection";
      const lines = [];
      if (j.rights) lines.push(j.can_write ? { warn: true, text: "⚠ " + j.rights } : j.rights);
      if (j.tables && j.tables.length) lines.push("Tables: " + j.tables.slice(0, 60).join(", ") + (j.tables.length > 60 ? " …" : ""));
      show(box, j.ok, j.message, lines);
    });
  }
})();

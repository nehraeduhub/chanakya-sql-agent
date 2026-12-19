// Chanakya chat screen. No outside libraries; all text is inserted with textContent.
(() => {
  "use strict";
  const boot = JSON.parse(document.getElementById("boot").textContent);
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const $ = (id) => document.getElementById(id);
  const log = $("log"), q = $("q"), dbSel = $("db"), modelSel = $("model");
  const spinner = $("spinner"), spinWord = $("spin-word"), spinTime = $("spin-time"), suggest = $("suggest");

  let history = [];          // [{question, sql}] sent for follow-ups
  let last = null;           // last result {question, sql, columns, rows}
  let busy = false, aborter = null, timer = null, started = 0;
  const inputHistory = JSON.parse(localStorage.getItem("chanakya.inputs") || "[]");
  let histIdx = inputHistory.length;

  // ------------------------------------------------------------------ helpers
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }
  function scroll() { log.scrollTop = log.scrollHeight; window.scrollTo(0, document.body.scrollHeight); }
  function block(kind) { const b = el("div", "blk " + (kind || "")); log.appendChild(b); scroll(); return b; }
  function line(parent, bullet, text, cls) {
    const l = el("div", "ln " + (cls || ""));
    l.appendChild(el("span", "bullet", bullet));
    const t = el("span", "txt", text);
    l.appendChild(t);
    parent.appendChild(l);
    scroll();
    return l;
  }
  function sub(parent, text, cls) {
    const l = el("div", "sub " + (cls || ""));
    l.appendChild(el("span", "elbow", "⎿"));
    l.appendChild(el("span", "txt", text));
    parent.appendChild(l);
    scroll();
    return l;
  }

  const KW = /\b(SELECT|FROM|WHERE|AND|OR|NOT|IN|IS|NULL|AS|JOIN|LEFT|RIGHT|INNER|OUTER|FULL|CROSS|ON|GROUP|BY|ORDER|HAVING|LIMIT|TOP|OFFSET|FETCH|FIRST|NEXT|ROWS|ONLY|DISTINCT|UNION|ALL|INTERSECT|EXCEPT|WITH|CASE|WHEN|THEN|ELSE|END|LIKE|ILIKE|BETWEEN|EXISTS|ASC|DESC|COUNT|SUM|AVG|MIN|MAX|OVER|PARTITION|CAST|COALESCE)\b/i;
  function highlight(sql) {
    const pre = el("pre", "code");
    const re = /('(?:[^']|'')*')|(--[^\n]*)|(\b\d+(?:\.\d+)?\b)|([A-Za-z_][A-Za-z0-9_$]*)|([\s\S])/g;
    let m;
    while ((m = re.exec(sql)) !== null) {
      if (m[1]) pre.appendChild(el("span", "s", m[1]));
      else if (m[2]) pre.appendChild(el("span", "c", m[2]));
      else if (m[3]) pre.appendChild(el("span", "n", m[3]));
      else if (m[4]) pre.appendChild(KW.test(m[4]) && m[4].length === m[4].match(KW)[0].length ? el("span", "k", m[4]) : document.createTextNode(m[4]));
      else pre.appendChild(document.createTextNode(m[5]));
    }
    return pre;
  }

  function table(columns, rows) {
    const wrap = el("div", "tablewrap");
    const t = el("table", "result");
    const thead = el("thead"), tr = el("tr");
    columns.forEach((c) => tr.appendChild(el("th", null, c)));
    thead.appendChild(tr);
    t.appendChild(thead);
    const tb = el("tbody");
    const shown = rows.slice(0, 1000);
    shown.forEach((r) => {
      const row = el("tr");
      r.forEach((v) => {
        if (v === null) row.appendChild(el("td", "null", "NULL"));
        else row.appendChild(el("td", typeof v === "number" ? "num" : null, String(v)));
      });
      tb.appendChild(row);
    });
    t.appendChild(tb);
    wrap.appendChild(t);
    return wrap;
  }

  // Bar chart for "label, number" results (2 to 40 rows)
  function chart(columns, rows) {
    if (columns.length !== 2 || rows.length < 2 || rows.length > 40) return null;
    if (!rows.every((r) => typeof r[1] === "number" && r[1] >= 0)) return null;
    const max = Math.max(...rows.map((r) => r[1])) || 1;
    const box = el("div", "chart");
    rows.forEach((r) => {
      const row = el("div", "bar-row");
      row.appendChild(el("span", "bar-label", r[0] === null ? "NULL" : String(r[0])));
      const track = el("span", "bar-track");
      const bar = el("span", "bar");
      bar.style.width = Math.max(0.5, (100 * r[1]) / max) + "%";
      track.appendChild(bar);
      row.appendChild(track);
      row.appendChild(el("span", "bar-val", r[1].toLocaleString("en-IN")));
      box.appendChild(row);
    });
    return box;
  }

  async function exportAll(sql, dbId, question, btn) {
    btn.disabled = true;
    btn.textContent = "Exporting…";
    try {
      const r = await fetch("/api/export", {
        method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify({ sql, db_id: dbId }),
      });
      if (!r.ok) {
        const j = await r.json().catch(() => ({}));
        btn.textContent = j.error || "Export failed";
        return;
      }
      const blob = await r.blob();
      const a = el("a");
      a.href = URL.createObjectURL(blob);
      a.download = csvName(question).replace(".csv", "-all.csv");
      document.body.appendChild(a); a.click();
      setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
      btn.textContent = "Exported (" + Math.round(blob.size / 1024).toLocaleString("en-IN") + " KB)";
    } catch (e) {
      btn.textContent = "Export failed: " + e.message;
      btn.disabled = false;
    }
  }

  function toCSV(columns, rows) {
    const esc = (v) => {
      if (v === null || v === undefined) return "";
      let s = String(v);
      // stop spreadsheet formulas in text cells (CSV injection)
      if (typeof v === "string" && /^[=+\-@\t\r]/.test(s)) s = "'" + s;
      return /[",\n\r]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
    };
    return "\ufeff" + [columns, ...rows].map((r) => r.map(esc).join(",")).join("\r\n");
  }
  function download(name, text) {
    const a = el("a");
    a.href = URL.createObjectURL(new Blob([text], { type: "text/csv;charset=utf-8" }));
    a.download = name;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  }
  async function copy(text) {
    try { await navigator.clipboard.writeText(text); return true; } catch (e) {
      const ta = el("textarea"); ta.value = text; document.body.appendChild(ta); ta.select();
      const ok = document.execCommand("copy"); ta.remove(); return ok;
    }
  }
  function button(label, fn) {
    const b = el("button", "chip", label);
    b.type = "button";
    b.addEventListener("click", fn);
    return b;
  }

  // ------------------------------------------------------------------ pickers
  function fillPickers() {
    dbSel.replaceChildren(); modelSel.replaceChildren();
    if (!boot.dbs.length) dbSel.appendChild(el("option", null, "none yet"));
    boot.dbs.forEach((d) => { const o = el("option", null, d.name); o.value = d.id; if (d.default) o.selected = true; dbSel.appendChild(o); });
    if (!boot.models.length) modelSel.appendChild(el("option", null, "none yet"));
    boot.models.forEach((m) => { const o = el("option", null, m.name + " (" + m.model + ")"); o.value = m.id; if (m.default) o.selected = true; modelSel.appendChild(o); });
    const saved = JSON.parse(localStorage.getItem("chanakya.pick") || "{}");
    if (saved.db && boot.dbs.some((d) => String(d.id) === String(saved.db))) dbSel.value = saved.db;
    if (saved.model && boot.models.some((m) => String(m.id) === String(saved.model))) modelSel.value = saved.model;
    updateCwd();
  }
  function updateCwd() {
    const db = boot.dbs.find((d) => String(d.id) === dbSel.value);
    const m = boot.models.find((x) => String(x.id) === modelSel.value);
    $("cwd").textContent = "database: " + (db ? db.name + " (" + db.type + ")" : "none") + "  ·  model: " + (m ? m.model : "none") + "  ·  signed in as " + boot.username;
    localStorage.setItem("chanakya.pick", JSON.stringify({ db: dbSel.value, model: modelSel.value }));
  }
  dbSel.addEventListener("change", () => { history = []; updateCwd(); info("Switched database. Follow-up memory cleared."); });
  modelSel.addEventListener("change", updateCwd);

  function info(text, cls) { const b = block("info"); line(b, "⏺", text, cls || "dim"); }

  // ------------------------------------------------------------------ spinner
  function startSpin(word) {
    busy = true; started = Date.now(); spinner.hidden = false; spinWord.textContent = word || "Thinking…";
    timer = setInterval(() => { spinTime.textContent = Math.round((Date.now() - started) / 1000) + "s"; }, 250);
  }
  function stopSpin() { busy = false; spinner.hidden = true; clearInterval(timer); aborter = null; }

  // ------------------------------------------------------------------ streaming
  async function stream(url, payload, question) {
    const out = block("turn");
    const steps = {};
    let sqlNow = "", resultShown = false, noteLine = null;
    aborter = new AbortController();
    startSpin(question ? "Thinking…" : "Running…");
    try {
      const resp = await fetch(url, {
        method: "POST", signal: aborter.signal,
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify(payload),
      });
      if (!resp.ok || !resp.body) {
        let msg = "Request failed (" + resp.status + ")";
        try { msg = (await resp.json()).error || msg; } catch (e) { /* not JSON */ }
        if (resp.status === 401) msg += " Reload the page.";
        line(out, "⏺", msg, "err");
        return;
      }
      const reader = resp.body.getReader();
      const dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let i;
        while ((i = buf.indexOf("\n")) >= 0) {
          const raw = buf.slice(0, i); buf = buf.slice(i + 1);
          if (!raw.trim()) continue;
          const ev = JSON.parse(raw);
          handle(ev);
        }
      }
    } catch (e) {
      if (e.name === "AbortError") line(out, "⏺", "Stopped. The model or database may still finish in the background.", "dim");
      else line(out, "⏺", "Connection problem: " + e.message, "err");
    } finally {
      stopSpin();
      q.focus();
    }

    function handle(ev) {
      switch (ev.type) {
        case "step":
          spinWord.textContent = ev.text + "…";
          steps[ev.id] = line(out, "⏺", ev.text, "running");
          break;
        case "step_done":
          if (steps[ev.id]) steps[ev.id].className = "ln ok";
          sub(out, ev.text);
          break;
        case "sql": {
          Object.values(steps).forEach((s) => { if (s.classList.contains("running")) s.className = "ln ok"; });
          sqlNow = ev.sql;
          const box = el("div", "sqlbox");
          box.appendChild(highlight(ev.sql));
          out.appendChild(box);
          scroll();
          break;
        }
        case "blocked":
          sub(out, "Blocked: " + ev.text, "err");
          break;
        case "db_error":
          markRunning("err");
          sub(out, "Database error: " + ev.text, "err");
          break;
        case "result": {
          markRunning("ok");
          resultShown = true;
          const head = line(out, "⏺", "Result", "ok");
          head.classList.add("result-head");
          const ch = chart(ev.columns, ev.rows);
          if (ch) out.appendChild(ch);
          if (ev.columns.length) out.appendChild(table(ev.columns, ev.rows));
          let note = ev.row_count.toLocaleString("en-IN") + (ev.row_count === 1 ? " row" : " rows") + " · " + ev.duration_ms + " ms";
          if (ev.truncated) note += " · stopped at the " + ev.max_rows + "-row limit";
          if (ev.rows.length > 1000) note += " · showing the first 1000 here, CSV has all";
          noteLine = sub(out, note, ev.truncated ? "warn" : "");
          last = { question: question || "", sql: sqlNow, columns: ev.columns, rows: ev.rows, export_sql: ev.export_sql, db: dbSel.value };
          const acts = el("div", "acts");
          const snap = last;
          acts.appendChild(button("Copy SQL", async (e) => { e.target.textContent = (await copy(snap.sql)) ? "Copied" : "Copy failed"; }));
          if (ev.columns.length) acts.appendChild(button(ev.truncated ? "CSV (shown rows)" : "Download CSV", () => download(csvName(snap.question), toCSV(snap.columns, snap.rows))));
          if (ev.truncated && boot.can_export && snap.export_sql) acts.appendChild(button("Export all rows", (e) => exportAll(snap.export_sql, snap.db, snap.question, e.target)));
          if (boot.is_admin && snap.question) acts.appendChild(button("Save as example", (e) => saveExample(snap, e.target)));
          out.appendChild(acts);
          scroll();
          break;
        }
        case "total":
          if (noteLine) noteLine.querySelector(".txt").textContent += " · " + ev.count.toLocaleString("en-IN") + " rows match in total";
          if (last) last.total = ev.count;
          break;
        case "answer":
          line(out, "⏺", ev.text, "answer");
          break;
        case "cannot_answer":
          markRunning("ok");
          line(out, "⏺", "I can't answer that from this database: " + ev.text, "warn");
          break;
        case "error":
          markRunning("err");
          line(out, "⏺", ev.text, "err");
          break;
        case "note":
          sub(out, ev.text, "dim");
          break;
        case "done":
          markRunning(ev.status === "ok" ? "ok" : "err");
          if (ev.status === "ok" && question && sqlNow) {
            history.push({ question, sql: sqlNow });
            history = history.slice(-Math.max(boot.history_turns, 0));
          }
          if (!resultShown && ev.status === "blocked") sub(out, "No query was run.", "dim");
          if (ev.duration_ms !== undefined) {
            const t = el("div", "elapsed", "✻ " + (ev.duration_ms / 1000).toFixed(1) + "s" + (ev.attempts > 1 ? " · " + ev.attempts + " attempts" : ""));
            out.appendChild(t);
          }
          scroll();
          break;
        default:
          break;
      }
    }
    function markRunning(state) {
      Object.values(steps).forEach((s) => { if (s.classList.contains("running")) s.className = "ln " + state; });
    }
  }

  function csvName(question) {
    const base = (question || "result").toLowerCase().replace(/[^a-z0-9\u0900-\u097f]+/g, "-").replace(/^-|-$/g, "").slice(0, 40) || "result";
    return "chanakya-" + base + "-" + new Date().toISOString().slice(0, 16).replace(/[:T]/g, "") + ".csv";
  }

  async function saveExample(snap, btn) {
    const r = await fetch("/api/examples", {
      method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: JSON.stringify({ db_id: dbSel.value, question: snap.question, sql: snap.sql }),
    });
    const j = await r.json().catch(() => ({}));
    btn.textContent = r.ok ? "Saved (" + j.count + " examples)" : (j.error || "Not saved");
    btn.disabled = r.ok;
  }

  // ------------------------------------------------------------------ commands
  const COMMANDS = [
    ["/help", "Show tips and commands"],
    ["/schema", "Show the tables and columns the agent can see"],
    ["/refresh", "Re-read the database structure (after changes)"],
    ["/run", "Run your own SELECT:  /run SELECT ..."],
    ["/sql", "Show the last SQL again"],
    ["/csv", "Download the last result as CSV"],
    ["/export", "Export every row of the last result as CSV"],
    ["/save", "Save the last question and SQL as an example (admin)"],
    ["/db", "Switch database:  /db <name>"],
    ["/model", "Switch model:  /model <name>"],
    ["/clear", "Clear the screen and follow-up memory"],
    ["/settings", "Open the admin portal"],
  ];

  async function command(text) {
    const [cmd, ...rest] = text.trim().split(/\s+/);
    const arg = text.trim().slice(cmd.length).trim();
    const b = block("turn");
    switch (cmd.toLowerCase()) {
      case "/help": {
        line(b, "⏺", "Ask anything about the data, for example:", "ok");
        ["how many personnel are in each unit?", "list pending leave applications from last month", "पिछले साल कितने कोर्स पास हुए?", "now only for the North sector   (follow-ups remember the last questions)"].forEach((x) => sub(b, x, "dim"));
        line(b, "⏺", "Commands", "ok");
        COMMANDS.forEach(([c, d]) => sub(b, c.padEnd(10, " ") + d));
        line(b, "⏺", "Every query is checked to be one read-only SELECT before it runs, and every run is logged.", "dim");
        break;
      }
      case "/clear":
        log.querySelectorAll(".blk").forEach((x) => x.remove());
        history = []; last = null;
        break;
      case "/schema":
      case "/refresh": {
        const head = line(b, "⏺", cmd === "/refresh" ? "Re-reading the structure" : "Tables and columns", "running");
        const r = await fetch("/api/schema?db_id=" + encodeURIComponent(dbSel.value) + (cmd === "/refresh" ? "&refresh=1" : ""));
        const j = await r.json().catch(() => ({ error: "Bad reply" }));
        if (!r.ok) { head.className = "ln err"; sub(b, j.error, "err"); break; }
        head.className = "ln ok";
        sub(b, j.tables + " tables and views in " + j.name);
        const pre = el("pre", "code schema", j.text);
        b.appendChild(pre);
        break;
      }
      case "/run":
        b.remove();
        if (!arg) { info("Give the SQL after /run, for example: /run SELECT COUNT(*) FROM units", "warn"); break; }
        userEcho(text);
        await stream("/api/run", { sql: arg, db_id: dbSel.value }, null);
        break;
      case "/sql":
        if (!last) { line(b, "⏺", "No query yet.", "dim"); break; }
        line(b, "⏺", "Last SQL", "ok");
        { const box = el("div", "sqlbox"); box.appendChild(highlight(last.sql)); b.appendChild(box); }
        break;
      case "/csv":
        if (!last || !last.columns.length) { line(b, "⏺", "No result to download yet.", "dim"); break; }
        download(csvName(last.question), toCSV(last.columns, last.rows));
        line(b, "⏺", "Downloaded " + last.rows.length + " rows as CSV.", "ok");
        break;
      case "/export":
        if (!last || !last.export_sql) { line(b, "⏺", "Ask a question first.", "dim"); break; }
        if (!boot.can_export) { line(b, "⏺", "Only an admin can export full results.", "warn"); break; }
        { const btn = el("span"); line(b, "⏺", "Exporting every row (up to " + boot.export_max_rows.toLocaleString("en-IN") + ")…", "running");
          await exportAll(last.export_sql, last.db, last.question, btn); line(b, "⏺", btn.textContent, "ok"); }
        break;
      case "/save":
        if (!boot.is_admin) { line(b, "⏺", "Only an admin can save examples.", "warn"); break; }
        if (!last || !last.question) { line(b, "⏺", "Ask a question first.", "dim"); break; }
        { const fake = el("span"); await saveExample(last, fake); line(b, "⏺", fake.textContent, "ok"); }
        break;
      case "/db":
      case "/model": {
        const list = cmd === "/db" ? boot.dbs : boot.models;
        const sel = cmd === "/db" ? dbSel : modelSel;
        if (!arg) { line(b, "⏺", "Available: " + (list.map((x) => x.name).join(", ") || "none"), "ok"); break; }
        const hit = list.find((x) => x.name.toLowerCase() === arg.toLowerCase()) || list.find((x) => x.name.toLowerCase().includes(arg.toLowerCase()));
        if (!hit) { line(b, "⏺", "No match for " + arg, "warn"); break; }
        sel.value = hit.id; sel.dispatchEvent(new Event("change"));
        b.remove();
        break;
      }
      case "/settings":
        window.location.href = boot.is_admin ? "/portal" : "/";
        break;
      default:
        line(b, "⏺", "Unknown command " + cmd + ". Type /help.", "warn");
    }
    scroll();
  }

  function userEcho(text) {
    const b = block("user");
    b.appendChild(el("span", "prompt", "> "));
    b.appendChild(el("span", null, text));
  }

  // ------------------------------------------------------------------ input
  function autosize() { q.style.height = "auto"; q.style.height = Math.min(q.scrollHeight, 220) + "px"; }
  q.addEventListener("input", () => { autosize(); showSuggest(); });

  function showSuggest() {
    const v = q.value;
    if (!v.startsWith("/") || v.includes(" ")) { suggest.hidden = true; return; }
    const hits = COMMANDS.filter(([c]) => c.startsWith(v.toLowerCase()));
    if (!hits.length) { suggest.hidden = true; return; }
    suggest.replaceChildren();
    hits.forEach(([c, d], i) => {
      const r = el("div", "sg" + (i === 0 ? " on" : ""));
      r.appendChild(el("span", "c", c)); r.appendChild(el("span", "d", d));
      r.addEventListener("mousedown", (e) => { e.preventDefault(); q.value = c + " "; suggest.hidden = true; q.focus(); });
      suggest.appendChild(r);
    });
    suggest.hidden = false;
  }

  async function submit() {
    const text = q.value.trim();
    if (!text || busy) return;
    q.value = ""; autosize(); suggest.hidden = true;
    if (inputHistory[inputHistory.length - 1] !== text) inputHistory.push(text);
    localStorage.setItem("chanakya.inputs", JSON.stringify(inputHistory.slice(-100)));
    histIdx = inputHistory.length;
    if (text.startsWith("/")) {
      if (!text.toLowerCase().startsWith("/run")) userEcho(text);
      await command(text);
      return;
    }
    userEcho(text);
    await stream("/api/ask", { question: text, db_id: dbSel.value, model_id: modelSel.value, history }, text);
  }

  q.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      if (!suggest.hidden) {
        const on = suggest.querySelector(".sg.on .c");
        if (on && q.value.trim() !== on.textContent) { e.preventDefault(); q.value = on.textContent + " "; suggest.hidden = true; return; }
      }
      e.preventDefault(); submit();
    } else if (e.key === "Tab" && !suggest.hidden) {
      e.preventDefault();
      const on = suggest.querySelector(".sg.on .c");
      if (on) { q.value = on.textContent + " "; suggest.hidden = true; }
    } else if (e.key === "ArrowUp" && !q.value.includes("\n") && (q.selectionStart === 0 || !q.value)) {
      if (histIdx > 0) { histIdx--; q.value = inputHistory[histIdx]; e.preventDefault(); autosize(); }
    } else if (e.key === "ArrowDown" && !q.value.includes("\n") && histIdx < inputHistory.length) {
      histIdx++; q.value = inputHistory[histIdx] || ""; e.preventDefault(); autosize();
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (busy && aborter) aborter.abort();
      suggest.hidden = true;
    }
  });

  fillPickers();
  if (boot.maintenance) $("repair-banner").hidden = false;
  if (!boot.dbs.length || !boot.models.length) {
    const b = block("turn");
    line(b, "⏺", "Setup needed", "warn");
    if (!boot.models.length) sub(b, boot.is_admin ? "Add your local model under Models (top bar)." : "Ask an admin to add a model.");
    if (!boot.dbs.length) sub(b, boot.is_admin ? "Add a database under Databases (top bar)." : "Ask an admin to add a database.");
  }
  q.focus();
})();

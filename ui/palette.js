"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const q = $("q"), list = $("list"), result = $("result"), statusEl = $("status"), hints = $("hints");
  // Things that open something else: the palette gets out of the way immediately.
  const LAUNCH = new Set(["app_launch", "file_open", "file_reveal", "url_open", "web_search", "project_open", "window_focus", "lock_screen"]);
  const KIND = { app: "Application", file: "File", folder: "Folder", project: "Project", workflow: "Workflow", command: "Command", ai: "AI", web: "Web", calc: "Calculator", system: "System", power: "Power", history: "Recent" };
  const EXAMPLES = ["chrome", "find pdfs in downloads from this week", "organize downloads", "why is my laptop slow?", "remind me to stretch in 30 minutes", "system overview"];

  let items = [], sel = 0, seq = 0, timer = null, power = "active";
  let task = null, streamed = "", progress = "", inHost = false, voice = "idle";

  // The core mirrors what JARVIS is doing right now.
  function paintCore() {
    const st = power !== "active" ? "off" : voice === "listening" ? "listening" : (voice === "transcribing" || running()) ? "thinking"
      : task && task.approvals && task.approvals.length ? "alert" : "";
    $("lead").innerHTML = J.core(st);
    $("mic").classList.toggle("live", voice === "listening");
  }

  const hide = () => { if (inHost) window.pywebview.api.hide_palette(); };

  // ---------------------------------------------------------------- list view
  function renderList() {
    if (!items.length) {
      list.innerHTML = q.value.trim()
        ? `<div class="empty"><strong>No matches</strong><span>Nothing local matches “${J.esc(q.value.trim())}”.</span></div>`
        : `<div class="empty"><strong>What do you need?</strong><span>Type an app, a file, a workflow, or a question.</span><div class="ex">${EXAMPLES.map((e) => `<span data-ex="${J.esc(e)}">${J.esc(e)}</span>`).join("")}</div></div>`;
      return;
    }
    list.innerHTML = items.map((it, i) => `
      <div class="item ${i === sel ? "sel" : ""} ${it.kind === "ai" ? "ai" : ""}" role="option" aria-selected="${i === sel}" data-i="${i}">
        <span class="ic">${J.icon(it.kind)}</span>
        <span class="tt">${J.esc(it.title)}</span>
        <span class="st">${J.esc(it.subtitle || "")}</span>
        <span class="kd">${i === sel ? '<kbd>↵</kbd>' : J.esc(KIND[it.kind] || "")}</span>
      </div>`).join("");
    const cur = list.querySelector(".sel");
    if (cur) cur.scrollIntoView({ block: "nearest" });
  }

  async function suggest() {
    const mine = ++seq;
    try {
      const data = await J.get("/api/suggest?q=" + encodeURIComponent(q.value));
      if (mine !== seq) return;                    // a newer keystroke already superseded this
      items = data.items; sel = 0; renderList(); setStatus();
    } catch (e) {
      if (mine === seq) { items = []; renderList(); setStatus(e.message, "bad"); }
    }
  }

  function setStatus(text, cls) {
    if (!text) {
      text = power === "active" ? "" : "JARVIS is off — type “on” to resume";
      cls = power === "active" ? "" : "warn";
    }
    statusEl.className = "status " + (cls || "");
    statusEl.textContent = text;
  }

  function setHints() {
    hints.innerHTML = task
      ? `<span><kbd>Esc</kbd> Back</span>${task.approvals && task.approvals.length ? "<span><kbd>Ctrl</kbd><kbd>↵</kbd> Approve</span>" : ""}${running() ? "<span><kbd>Ctrl</kbd><kbd>.</kbd> Cancel</span>" : ""}<span><kbd>Ctrl</kbd><kbd>O</kbd> Open in JARVIS</span>`
      : `<span><kbd>↑</kbd><kbd>↓</kbd> Navigate</span><span><kbd>↵</kbd> Run</span><span><kbd>Esc</kbd> Close</span>`;
  }

  // ---------------------------------------------------------------- execution
  async function run(it) {
    if (!it) return;
    const a = it.action;
    if (a.type === "fill") { q.value = a.text; return suggest(); }
    try {
      const r = await J.post("/api/execute", { action: a, text: q.value.trim() || it.title });
      if (r.task_id) {
        if (a.type === "tool" && LAUNCH.has(a.tool)) { q.value = ""; hide(); if (!inHost) setStatus("Started: " + it.title); return; }
        showTask(r.task_id, it.title);
      } else {
        if (r.close) return hide();
        q.value = ""; setStatus(r.message || "Done"); suggest();
      }
    } catch (e) { setStatus(e.message, "bad"); }
  }

  const running = () => task && ["created", "planned", "executing"].includes(task.state);

  async function showTask(id, title) {
    task = { id, title, state: "planned", steps: [] }; streamed = ""; progress = "";
    list.hidden = true; result.hidden = false;
    renderTask();
    await refresh();
  }

  async function refresh() {
    if (!task) return;
    try { const t = await J.get("/api/tasks/" + task.id); if (task && t.id === task.id) { task = t; renderTask(); } }
    catch (e) { setStatus(e.message, "bad"); }
  }

  function renderTask() {
    const busy = running();
    result.innerHTML = `
      <div class="head"><h2>${J.esc(task.title)}</h2>${J.chip(task.state)}</div>
      ${busy ? `<div class="progress"><i class="spinner"></i><span>${J.esc(progress || "Working…")}</span></div>` : ""}
      ${J.taskBody(task, streamed)}`;
    setHints(); paintCore();
  }

  function back() {
    task = null; result.hidden = true; list.hidden = false; setHints(); paintCore(); q.focus(); q.select(); suggest();
  }

  async function decide(decision) {
    const a = task && task.approvals && task.approvals[0];
    if (!a) return;
    try { await J.post("/api/approvals/" + a.id, { decision }); await refresh(); }
    catch (e) { setStatus(e.message, "bad"); }
  }

  // ---------------------------------------------------------------- events
  J.on((evt) => {
    const d = evt.data || {};
    if (evt.type === "power") { power = d.state; paintPower(); suggest(); }
    if (evt.type === "_connected") { loadStatus(); }
    if (evt.type === "_disconnected") setStatus("Lost connection to JARVIS", "bad");
    if (evt.type === "voice") {
      voice = d.state; paintCore();
      if (d.state === "listening") setStatus("Listening…", "live");
      else if (d.state === "transcribing") setStatus("Got it — working out what you said…", "live");
      else if (d.detail) setStatus(d.detail.length > 3 && !/didn|couldn|could not|failed|needs/i.test(d.detail) ? `Heard: “${d.detail}”` : d.detail, /didn|couldn|could not|failed|needs/i.test(d.detail) ? "warn" : "live");
      else setStatus();
    }
    // A spoken command started a task: show it here, exactly like a typed one.
    if (evt.type === "task" && d.origin === "user" && !task && voice !== "idle" && !["completed", "failed", "cancelled"].includes(d.state)) showTask(d.id, d.title);
    if (!task) return;
    if (evt.type === "task" && d.id === task.id) refresh();
    if (evt.type === "approval" && d.task_id === task.id) refresh();
    if (evt.type === "progress" && d.task_id === task.id) { progress = d.message; if (running()) renderTask(); }
    if (evt.type === "ai.delta" && d.task_id === task.id) { streamed += d.text; renderTask(); result.scrollTop = result.scrollHeight; }
  });

  function paintPower() {
    const off = power !== "active";
    $("power").classList.toggle("off", off);
    $("powerText").textContent = off ? "OFF" : "ON";
    $("power").title = off ? "JARVIS is off — click to switch on" : "JARVIS is on — click to switch off";
    paintCore();
    q.placeholder = off ? "JARVIS is off" : "Tell me what you need";
    setStatus();
  }

  async function loadStatus() {
    try { const s = await J.get("/api/status"); power = s.power; paintPower(); } catch (_) { /* events will retry */ }
  }

  // ---------------------------------------------------------------- input
  q.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(suggest, 35); });

  document.addEventListener("keydown", (e) => {
    if (task) {
      if (e.key === "Escape") { e.preventDefault(); back(); }
      else if (e.key === "Enter" && e.ctrlKey) { e.preventDefault(); decide("approve"); }
      else if (e.key === "." && e.ctrlKey) { e.preventDefault(); J.post(`/api/tasks/${task.id}/cancel`).then(refresh).catch((x) => setStatus(x.message, "bad")); }
      else if (e.key.toLowerCase() === "o" && e.ctrlKey) { e.preventDefault(); J.post("/api/ui/show", { window: "main", page: "activity:" + task.id }); }
      return;
    }
    if (e.key === "ArrowDown") { e.preventDefault(); sel = Math.min(sel + 1, items.length - 1); renderList(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); sel = Math.max(sel - 1, 0); renderList(); }
    else if (e.key === "Enter") { e.preventDefault(); clearTimeout(timer); (async () => { if (seq === 0 || !items.length) await suggest(); run(items[sel]); })(); }
    else if (e.key === "Tab") { e.preventDefault(); const it = items[sel]; if (it && it.kind !== "ai") { q.value = it.title; suggest(); } }
    else if (e.key === "Escape") { e.preventDefault(); if (q.value) { q.value = ""; suggest(); } else hide(); }
  });

  list.addEventListener("mousemove", (e) => {
    const row = e.target.closest(".item");
    if (row && +row.dataset.i !== sel) { sel = +row.dataset.i; renderList(); }
  });
  list.addEventListener("click", (e) => {
    const ex = e.target.closest("[data-ex]");
    if (ex) { q.value = ex.dataset.ex; q.focus(); return suggest(); }
    const row = e.target.closest(".item");
    if (row) run(items[+row.dataset.i]);
  });
  result.addEventListener("click", (e) => {
    const d = e.target.closest("[data-decide]");
    if (d) return decide(d.dataset.decide);
    const open = e.target.closest("[data-open]");
    if (open) J.post("/api/execute", { action: { type: "tool", tool: "file_open", args: { path: open.dataset.open } }, text: "" }).then(hide).catch((x) => setStatus(x.message, "bad"));
  });
  $("mic").innerHTML = J.icon("mic");
  $("mic").addEventListener("click", async () => {
    try { const r = await J.post("/api/voice/listen"); voice = r.listening ? "listening" : "idle"; paintCore(); if (r.listening) setStatus("Listening…", "live"); else setStatus(); }
    catch (e) { setStatus(e.message, "bad"); }
    q.focus();
  });
  $("power").addEventListener("click", async () => {
    try { const r = await J.post("/api/power", { state: power === "active" ? "suspended" : "active" }); power = r.power; paintPower(); suggest(); }
    catch (e) { setStatus(e.message, "bad"); }
    q.focus();
  });

  // Called by the window host every time the hotkey brings the palette up.
  window.onPaletteShow = () => {
    hadFocus = document.hasFocus();
    if (task && !running() && !(task.approvals && task.approvals.length)) back();
    if (!task) { q.focus(); q.select(); suggest(); }
  };
  // Hide when you click away - but only once the palette has actually had focus, so it can never
  // vanish in the instant it appears.
  let hadFocus = false;
  window.addEventListener("focus", () => { hadFocus = true; });
  window.addEventListener("blur", () => { if (inHost && hadFocus && !(task && running()) && voice === "idle") { hadFocus = false; hide(); } });

  (async () => {
    setHints();
    await J.session();
    inHost = !!(window.pywebview && window.pywebview.api);
    await loadStatus();
    J.connect();
    q.focus();
    suggest();
  })();
})();

"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const page = $("page");
  const { esc, icon, chip } = J;
  const NAV = [["command", "Command", "command"], ["activity", "Activity", "activity"], ["workflows", "Workflows", "workflow"],
               ["projects", "Projects", "project"], ["memory", "Memory", "memory"], ["system", "System", "system"], ["settings", "Settings", "settings"]];
  const EXAMPLES = ["find pdfs in downloads from this week", "organize downloads", "system overview", "why is my laptop slow?", "open chrome", "remind me to stretch in 30 minutes"];
  const LAUNCH = new Set(["app_launch", "file_open", "file_reveal", "url_open", "web_search", "project_open", "window_focus"]);

  const S = { page: "command", power: "active", status: null, feed: [], tasks: {}, streams: {}, progress: {},
              filter: "all", selected: null, sysTimer: null, sugg: [], sel: 0, seq: 0, voice: "idle", said: "" };

  // What the core shows: off, listening, thinking (working / transcribing), alert (needs you), or idle.
  function coreState() {
    if (S.power !== "active") return "off";
    if (S.voice === "listening") return "listening";
    if (S.voice === "transcribing" || S.feed.some((id) => S.tasks[id] && running(S.tasks[id]))) return "thinking";
    if (S.status && S.status.voice && S.status.voice.speaking) return "speaking";
    if (S.status && S.status.tasks.pending_approvals) return "alert";
    return "";
  }
  function paintCores() {
    const st = coreState();
    document.querySelectorAll(".core").forEach((c) => { if (!c.closest(".boot")) c.className = "core " + st; });
    const mic = $("mic");
    if (mic) mic.classList.toggle("live", S.voice === "listening");
  }
  function greeting() {
    const h = new Date().getHours();
    return h < 5 ? "Still up" : h < 12 ? "Good morning" : h < 17 ? "Good afternoon" : "Good evening";
  }
  const running = (t) => ["created", "planned", "executing"].includes(t.state);

  // ---------------------------------------------------------------- chrome
  function toast(msg, bad) {
    const t = $("toast");
    t.textContent = msg; t.className = "toast" + (bad ? " bad" : ""); t.hidden = false;
    clearTimeout(toast.t); toast.t = setTimeout(() => (t.hidden = true), bad ? 6000 : 2600);
  }
  const fail = (e) => toast(e.message || String(e), true);

  function paintNav() {
    const pending = S.status ? S.status.tasks.pending_approvals || 0 : 0;
    $("nav").innerHTML = NAV.map(([id, label, ic], i) =>
      `<button data-page="${id}" class="${S.page === id ? "on" : ""}" title="Ctrl+${i + 1}">${icon(ic)}${label}${id === "activity" && pending ? `<span class="n">${pending}</span>` : ""}</button>`).join("");
  }

  function paintChrome() {
    const off = S.power !== "active", st = S.status;
    document.body.classList.toggle("off", off);
    $("power").setAttribute("aria-checked", String(!off));
    $("powerLabel").textContent = off ? "OFF" : "ON";
    $("power").title = off ? "JARVIS is off. Click to switch on." : "JARVIS is on. Click to switch everything off.";
    const b = $("banner");
    if (off) {
      const paused = st ? st.tasks.paused || 0 : 0;
      b.hidden = false; b.className = "banner";
      b.innerHTML = `${icon("power")}<span>JARVIS is switched off. No tasks, automations, hotkeys (except the power shortcut), agent bridge or network requests are active.${paused ? ` ${paused} paused task(s) will wait for you — nothing resumes on its own.` : ""}</span>`;
    } else b.hidden = true;
    if (st) {
      const t = st.tasks, parts = [];
      const run = (t.executing || 0) + (t.planned || 0) + (t.created || 0);
      if (run) parts.push(`${run} running`);
      if (t.pending_approvals) parts.push(`${t.pending_approvals} awaiting approval`);
      if (t.paused) parts.push(`${t.paused} paused`);
      $("summary").textContent = off ? "Inactive" : parts.join(" · ") || "Idle";
      const hk = st.hotkeys.registered || {};
      const v = st.voice || {}, ln = (k, val, cls) => `<div class="ln"><span>${k}</span><b class="${cls || ""}">${esc(val)}</b></div>`;
      $("sideFoot").innerHTML = off
        ? ln("Switch on", hk.toggle_power || "tray icon")
        : ln("Palette", hk.palette || "not set") + ln("Talk", hk.voice || "not set") + ln("Power", hk.toggle_power || "not set") +
          ln("Mic", v.microphone === "off" ? "off" : v.hands_free === "claps" ? "two claps" : v.hands_free === "wake_word" ? "wake word" : "recording", v.microphone === "off" ? "" : "hot") +
          ln("Observing", st.learning && st.learning.observing ? "apps only" : "off", st.learning && st.learning.observing ? "live" : "");
    }
    paintNav();
    paintHero();
    paintCores();
  }

  async function loadStatus() {
    try { S.status = await J.get("/api/status"); S.power = S.status.power; paintChrome(); } catch (e) { fail(e); }
  }

  function go(p, arg) {
    clearInterval(S.sysTimer); S.sysTimer = null;
    S.page = p;
    $("title").textContent = NAV.find((n) => n[0] === p)[1];
    paintNav();
    page.style.animation = "none"; void page.offsetWidth; page.style.animation = "";
    PAGES[p](arg);
  }

  // ---------------------------------------------------------------- command page
  function entryHtml(id) {
    const t = S.tasks[id];
    if (!t) return "";
    return `<div class="entry" data-task="${esc(id)}">
      <div class="eh"><h3>${esc(t.title)}</h3><span class="when">${esc(J.ago(t.created_at))}</span>${chip(t.state)}
        ${running(t) ? `<button class="btn ghost" data-cancel="${esc(id)}" title="Cancel">${icon("x")}</button>` : ""}</div>
      ${running(t) ? `<div class="prog"><i class="spinner"></i><span>${esc(S.progress[id] || "Working…")}</span></div>` : ""}
      ${J.taskBody(t, S.streams[id])}
    </div>`;
  }

  function paintFeed() {
    const feed = $("feed");
    if (!feed) return;
    feed.innerHTML = S.feed.length ? S.feed.map(entryHtml).join("")
      : `<div class="chips">${EXAMPLES.map((e) => `<span data-ex="${esc(e)}">${esc(e)}</span>`).join("")}</div>`;
    const hero = $("hero");
    if (hero) hero.classList.toggle("compact", S.feed.length > 0);
    paintCores();
  }

  // The hero: the core, a greeting, and a ticker of real state. Collapses once there is work to show.
  function paintHero() {
    const el = $("heroText");
    if (!el) return;
    const st = S.status || {}, t = st.tasks || {}, v = st.voice || {}, l = st.learning || {}, off = S.power !== "active";
    const line = off ? "Standing by. Nothing runs until you switch me on."
      : S.said ? S.said
      : t.pending_approvals ? `${t.pending_approvals} action${t.pending_approvals > 1 ? "s are" : " is"} waiting for your authorisation.`
      : t.paused ? `${t.paused} paused task${t.paused > 1 ? "s" : ""} waiting for you. Nothing resumes on its own.`
      : "All systems nominal. What do you need?";
    const tick = (k, val, cls) => `<span>${k}<b class="${cls || ""}">${esc(val)}</b></span>`;
    el.innerHTML = `<h2>${off ? "Offline" : greeting() + "."}</h2><div class="say">${esc(line)}</div>
      <div class="ticker">${tick("Core", (st.core_memory_mb || "–") + " MB")}${tick("Tasks", (t.running_now || 0) + " active", t.running_now ? "live" : "")}
      ${tick("Brain", st.ai && st.ai.configured ? "online" : "no key", st.ai && st.ai.configured ? "live" : "hot")}
      ${tick("Memory", (l.memories || 0) + " facts")}${tick("Mic", v.microphone === "off" || !v.microphone ? "off" : "open", v.microphone && v.microphone !== "off" ? "hot" : "")}</div>`;
  }

  function paintSugg() {
    const box = $("sugg");
    if (!box) return;
    box.hidden = !S.sugg.length || !$("cmd").value.trim();
    box.innerHTML = S.sugg.map((it, i) => `<div class="item ${i === S.sel ? "sel" : ""}" data-i="${i}">${icon(it.kind)}<span class="tt">${esc(it.title)}</span><span class="st">${esc(it.subtitle || "")}</span>${i === S.sel ? "<kbd>↵</kbd>" : ""}</div>`).join("");
  }

  async function suggest() {
    const mine = ++S.seq, text = $("cmd").value;
    if (!text.trim()) { S.sugg = []; return paintSugg(); }
    try {
      const d = await J.get("/api/suggest?q=" + encodeURIComponent(text));
      if (mine === S.seq) { S.sugg = d.items.slice(0, 7); S.sel = 0; paintSugg(); }
    } catch (e) { fail(e); }
  }

  async function runItem(it, text) {
    if (!it) return;
    if (it.action.type === "fill") { $("cmd").value = it.action.text; return suggest(); }
    try {
      const r = await J.post("/api/execute", { action: it.action, text: text || it.title });
      if ($("cmd")) { $("cmd").value = ""; S.sugg = []; paintSugg(); }
      if (r.task_id) {
        await track(r.task_id);
        if (S.page !== "command") go("command");
      } else if (r.message) toast(r.message);
    } catch (e) { fail(e); }
  }

  async function track(id) {
    try {
      S.tasks[id] = await J.get("/api/tasks/" + id);
      if (!S.feed.includes(id)) S.feed.unshift(id);
      paintFeed();
    } catch (e) { fail(e); }
  }

  function commandPage() {
    page.innerHTML = `<div class="col">
      <div class="hero" id="hero">${J.core(coreState())}<div class="txt" id="heroText"></div></div>
      <div class="cmd framed"><span class="lead">›</span><input id="cmd" type="text" spellcheck="false" autocomplete="off" placeholder="${S.power === "active" ? "Tell me what you need" : "JARVIS is off"}" aria-label="Command">
        <button class="micbtn" id="mic" title="Talk to JARVIS" aria-label="Talk to JARVIS">${icon("mic")}</button></div>
      <div id="sugg" class="sugg" hidden></div>
      <div id="feed" class="feed"></div></div>`;
    paintHero();
    paintFeed();
    const cmd = $("cmd");
    let timer;
    cmd.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(suggest, 40); });
    cmd.addEventListener("keydown", (e) => {
      if (e.key === "ArrowDown") { e.preventDefault(); S.sel = Math.min(S.sel + 1, S.sugg.length - 1); paintSugg(); }
      else if (e.key === "ArrowUp") { e.preventDefault(); S.sel = Math.max(S.sel - 1, 0); paintSugg(); }
      else if (e.key === "Escape") { cmd.value = ""; S.sugg = []; paintSugg(); }
      else if (e.key === "Enter") { e.preventDefault(); clearTimeout(timer); (async () => { await suggest(); runItem(S.sugg[S.sel], cmd.value.trim()); })(); }
    });
    cmd.focus();
  }

  // ---------------------------------------------------------------- activity page
  const FILTERS = { all: null, running: "created,planned,executing", waiting: "awaiting_approval,paused", done: "completed", failed: "failed,cancelled" };

  async function activityPage(arg) {
    if (arg) S.selected = arg;
    page.innerHTML = `<div class="split"><div class="left"><div class="filters">${Object.keys(FILTERS).map((f) => `<button data-filter="${f}" class="${S.filter === f ? "on" : ""}">${f[0].toUpperCase() + f.slice(1)}</button>`).join("")}</div><div id="tlist"></div></div><div class="right" id="tdetail"></div></div>`;
    await paintTasks();
  }

  async function paintTasks() {
    const box = $("tlist");
    if (!box) return;
    try {
      const st = FILTERS[S.filter];
      const d = await J.get("/api/tasks?limit=80" + (st ? "&state=" + st : ""));
      if (!$("tlist")) return;
      if (!S.selected && d.tasks.length) S.selected = d.tasks[0].id;
      box.innerHTML = d.tasks.length ? d.tasks.map((t) => `<div class="trow ${t.id === S.selected ? "on" : ""}" data-sel="${t.id}">
          <div class="a"><span class="t">${esc(t.title)}</span>${chip(t.state)}</div>
          <div class="b"><span>${esc(t.origin)}${t.workflow ? " · workflow" : t.kind === "ai" ? " · AI" : ""}</span><span>${esc(J.ago(t.created_at))}</span></div></div>`).join("")
        : `<div class="blank"><strong>Nothing here</strong>${S.filter === "all" ? "Tasks you run appear in this list." : "No tasks match this filter."}</div>`;
      await paintDetail();
    } catch (e) { fail(e); }
  }

  async function paintDetail() {
    const box = $("tdetail");
    if (!box) return;
    if (!S.selected) { box.innerHTML = `<div class="blank"><strong>No task selected</strong>Select a task to see its steps, evidence and output.</div>`; return; }
    let t;
    try { t = await J.get("/api/tasks/" + S.selected); } catch (_) { box.innerHTML = `<div class="blank"><strong>Task not found</strong></div>`; return; }
    if (!$("tdetail")) return;
    S.tasks[t.id] = t;
    const dur = t.started_at && t.finished_at ? (t.finished_at - t.started_at).toFixed(1) + " s" : "";
    const moved = (t.steps || []).some((s) => ["file_batch_move", "file_move"].includes(s.tool) && s.state === "completed");
    box.innerHTML = `<div class="detail">
      <div class="dh"><h2>${esc(t.title)}</h2>${chip(t.state)}</div>
      <div class="muted" style="font-size:12px">Started by ${esc(t.origin)} · ${esc(new Date(t.created_at * 1000).toLocaleString())}${dur ? " · took " + dur : ""} · id ${esc(t.id)}</div>
      <div class="acts">
        ${running(t) ? `<button class="btn" data-cancel="${t.id}">Cancel</button>${t.kind !== "ai" ? `<button class="btn" data-pause="${t.id}">Pause</button>` : ""}` : ""}
        ${t.state === "awaiting_approval" ? `<button class="btn" data-cancel="${t.id}">Cancel task</button>` : ""}
        ${t.state === "paused" ? `<button class="btn primary" data-resume="${t.id}">Resume</button><button class="btn" data-cancel="${t.id}">Cancel</button>` : ""}
        ${moved ? `<button class="btn" data-undo="${t.id}">Undo file moves</button>` : ""}
      </div>
      ${running(t) ? `<div class="entry"><div class="prog"><i class="spinner"></i><span>${esc(S.progress[t.id] || "Working…")}</span></div></div>` : ""}
      ${J.taskBody(t, S.streams[t.id])}</div>`;
  }

  // ---------------------------------------------------------------- workflows page
  function trigText(t) {
    if (t.type === "schedule") return t.daily ? `daily ${t.daily}${t.days ? " (" + t.days.join(", ") + ")" : ""}` : `every ${t.every}`;
    if (t.type === "folder") return `watches ${t.path}`;
    return t.type;
  }
  async function workflowsPage() {
    try {
      const d = await J.get("/api/workflows");
      if (S.page !== "workflows") return;
      page.innerHTML = `<div class="col">
        <div class="sec"><h2>Saved workflows</h2>
          <div class="group">${d.workflows.length ? d.workflows.map((w) => `<div class="row">
              <span class="ic">${icon("workflow")}</span>
              <div class="grow"><div class="name">${esc(w.name)}${w.trusted ? '<span class="tag" title="You marked this file trusted: consequential steps run without asking. Destructive steps always ask.">trusted</span>' : ""}${w.triggers.map((t) => `<span class="tag">${esc(trigText(t))}</span>`).join("")}</div>
              <div class="desc">${esc(w.description || "")} · ${w.steps.length} step${w.steps.length === 1 ? "" : "s"}: ${esc(w.steps.map((s) => s.tool).join(" → "))}</div></div>
              <button class="btn" data-run="${esc(w.slug)}" ${S.power !== "active" ? "disabled" : ""}>Run</button></div>`).join("")
            : `<div class="blank"><strong>No workflows yet</strong>Add a .toml file to the workflows folder.</div>`}</div></div>
        ${d.errors.length ? `<div class="sec"><h2>Files with errors</h2><div class="group">${d.errors.map((e) => `<div class="row"><span class="ic" style="color:var(--bad)">${icon("warn")}</span><div class="grow"><div class="name">${esc(e.path.split("\\").pop())}</div><div class="desc error-text">${esc(e.error)}</div></div></div>`).join("")}</div></div>` : ""}
        ${d.automations.errors.length ? `<div class="sec"><h2>Trigger problems</h2><div class="group">${d.automations.errors.map((e) => `<div class="row"><div class="grow error-text">${esc(e)}</div></div>`).join("")}</div></div>` : ""}
        <div class="sec"><h2>Authoring</h2><p>Workflows are plain TOML files: steps, dependencies, conditions, retries, approval gates, and schedule or folder triggers. The same file can be run from here, the palette, a schedule, or by an agent.</p>
          <div class="acts" style="display:flex;gap:8px"><button class="btn" id="wfFolder">Open workflows folder</button><button class="btn" id="wfReload">Reload</button></div>
          <div class="faint mono selectable">${esc(d.folder)}</div></div></div>`;
    } catch (e) { fail(e); page.innerHTML = `<div class="blank"><strong>Unavailable</strong>${esc(e.message)}</div>`; }
  }

  // ---------------------------------------------------------------- projects page
  async function projectsPage(refresh) {
    page.innerHTML = `<div class="blank"><i class="spinner" style="display:inline-block"></i></div>`;
    try {
      const d = await J.get("/api/projects" + (refresh ? "?refresh=1" : ""));
      if (S.page !== "projects") return;
      page.innerHTML = `<div class="col wide"><div class="sec"><h2>Discovered workspaces</h2>
        <div class="group">${d.projects.length ? d.projects.map((p) => `<div class="row">
            <span class="ic">${icon("project")}</span>
            <div class="grow"><div class="name">${esc(p.name)}${p.kinds.map((k) => `<span class="tag">${esc(k)}</span>`).join("")}</div><div class="desc selectable">${esc(p.path)}</div></div>
            ${Object.keys(p.saved).map((c) => `<button class="btn" data-prun="${esc(p.path)}" data-cmd="${esc(c)}" title="${esc(p.saved[c].join(" "))}">${esc(c)}</button>`).join("")}
            ${Object.keys(p.detected).map((c) => `<button class="btn ghost" data-prun="${esc(p.path)}" data-cmd="${esc(c)}" title="Detected: ${esc(p.detected[c].join(" "))} — asks for approval">${esc(c)}</button>`).join("")}
            <button class="btn" data-popen="${esc(p.path)}">Open</button></div>`).join("")
          : `<div class="blank"><strong>No projects found</strong>Add project roots in Settings.</div>`}</div>
        <div><button class="btn" id="prRefresh">Rescan</button></div></div></div>`;
    } catch (e) { fail(e); page.innerHTML = `<div class="blank"><strong>Unavailable</strong>${esc(e.message)}</div>`; }
  }

  // ---------------------------------------------------------------- system page
  const meter = (pct) => `<div class="meter"><i class="${pct >= 90 ? "max" : pct >= 75 ? "hi" : ""}" style="width:${Math.min(100, pct)}%"></i></div>`;
  async function systemPage() {
    page.innerHTML = `<div class="col wide" id="sys"><div class="blank"><i class="spinner" style="display:inline-block"></i></div></div>`;
    let ticks = 0;
    const light = async () => {
      // Frequent refresh touches only the three cheap tiles: no process scan, no nvidia-smi.
      try {
        const v = await J.get("/api/system?light=1");
        const set = (id, pct, detail) => { const t = $(id); if (!t) return; t.querySelector(".v").firstChild.textContent = pct.toFixed(0); if (detail) t.querySelector(".d").textContent = detail; const m = t.querySelector(".meter i"); m.style.width = Math.min(100, pct) + "%"; m.className = pct >= 90 ? "max" : pct >= 75 ? "hi" : ""; };
        set("tCpu", v.cpu_percent);
        set("tMem", v.memory.percent, `${v.memory.used_gb} of ${v.memory.total_gb} GB`);
      } catch (_) { /* next tick */ }
    };
    const paint = async (first) => {
      if (S.page !== "system") return;
      if (first !== true) {
        if (document.hidden || S.hidden) return;         // nothing runs while the window is hidden
        if (++ticks % 5) return light();                 // full scan only every 15 s
      }
      try {
        const [o, st, hp] = await Promise.all([J.get("/api/system?gpu=1"), J.get("/api/status"), J.get("/api/providers/health")]);
        if (S.page !== "system") return;
        const g = o.gpu || {}, a = st.automations, ix = st.index;
        $("sys").innerHTML = `
          <div class="tiles">
            <div class="tile" id="tCpu"><span class="l">CPU</span><span class="v">${o.cpu_percent.toFixed(0)}<small>%</small></span><span class="d">${o.cpu_cores} threads · ${o.process_count} processes</span>${meter(o.cpu_percent)}</div>
            <div class="tile" id="tMem"><span class="l">Memory</span><span class="v">${o.memory.percent.toFixed(0)}<small>%</small></span><span class="d">${o.memory.used_gb} of ${o.memory.total_gb} GB</span>${meter(o.memory.percent)}</div>
            <div class="tile"><span class="l">GPU</span><span class="v">${g.available ? g.utilization_percent.toFixed(0) : "–"}<small>${g.available ? "%" : ""}</small></span><span class="d">${g.available ? `${g.temperature_c} °C · ${g.vram_used_mb} / ${g.vram_total_mb} MB` : "nvidia-smi unavailable"}</span>${meter(g.available ? g.utilization_percent : 0)}</div>
            <div class="tile"><span class="l">Battery</span><span class="v">${o.battery ? o.battery.percent.toFixed(0) : "–"}<small>${o.battery ? "%" : ""}</small></span><span class="d">${o.battery ? (o.battery.plugged_in ? "Plugged in" : "On battery") : "No battery"} · up ${o.uptime_hours} h</span>${meter(o.battery ? Math.min(o.battery.percent, 74) : 0)}</div>
          </div>
          <div class="two">
            <div class="sec"><h2>Top by CPU</h2><div class="group"><table class="t"><tr><th>Process</th><th class="num">CPU</th><th class="num">Memory</th></tr>${o.top_cpu.map((p) => `<tr><td>${esc(p.name)}</td><td class="num">${p.cpu} %</td><td class="num">${p.mem_mb} MB</td></tr>`).join("")}</table></div></div>
            <div class="sec"><h2>Top by memory</h2><div class="group"><table class="t"><tr><th>Process</th><th class="num">CPU</th><th class="num">Memory</th></tr>${o.top_memory.map((p) => `<tr><td>${esc(p.name)}</td><td class="num">${p.cpu} %</td><td class="num">${p.mem_mb} MB</td></tr>`).join("")}</table></div></div>
          </div>
          <div class="sec"><h2>Storage</h2><div class="group">${o.disks.map((d) => `<div class="row"><div class="grow"><div class="name">${esc(d.drive)}</div><div class="desc">${d.free_gb} GB free of ${d.total_gb} GB</div>${meter(d.used_percent)}</div><span class="muted">${d.used_percent} %</span></div>`).join("")}</div></div>
          <div class="sec"><h2>AI capacity</h2><p>${hp.ai_requests_7d && (hp.ai_requests_7d.ok || hp.ai_requests_7d.failed) ? `Last 7 days: ${hp.ai_requests_7d.ok || 0} requests answered, ${hp.ai_requests_7d.failed || 0} failed.` : "No AI requests in the last 7 days."} JARVIS sends each request to the first model with room.</p>
            <div class="group">${hp.providers.filter((p) => p.has_key).map((p) => p.models.map((m) => `<div class="row"><div class="grow"><div class="name">${esc(p.id)} · ${esc(m.model)}<span class="tag ${p.key_rejected ? "warn" : m.wait_s ? "warn" : "on"}">${p.key_rejected ? "key rejected" : m.wait_s ? "busy " + m.wait_s + "s" : "ready"}</span></div>
              <div class="desc">${m.tpm_limit ? `${m.tokens_last_minute} of ${m.tpm_limit} tokens this minute · ` : ""}${m.requests_left != null ? `${m.requests_left} requests left today · ` : ""}${m.calls_24h} calls in 24 h, ${m.failed_24h} failed${m.avg_tokens ? ` · ~${m.avg_tokens} tokens per call` : ""}</div></div></div>`).join("")).join("") || `<div class="blank"><strong>No AI keys</strong>Add one in Settings.</div>`}</div>
            <div class="faint" style="font-size:12px">No key yet: ${esc(hp.providers.filter((p) => !p.has_key).map((p) => p.id).join(", ") || "none")}. Add keys in Settings → AI providers.</div></div>
          <div class="sec"><h2>JARVIS runtime</h2><div class="group">
            <div class="row"><div class="grow"><div class="name">Background core</div><div class="desc">pid ${st.pid} · up ${Math.round(st.uptime_s / 60)} min · window host ${st.ui_host_running ? "open" : "closed"}</div></div><span class="muted">${st.core_memory_mb} MB</span></div>
            <div class="row"><div class="grow"><div class="name">Automations</div><div class="desc">${a.running ? `${a.schedules.length} schedule(s), ${a.watches.length} folder watch(es)` : "Stopped"}${a.schedules.length ? " · next: " + esc(a.schedules.map((s) => s.workflow + " " + new Date(s.next * 1000).toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" })).join(", ")) : ""}</div></div><span class="chip plain">${a.running ? "event-driven" : "off"}</span></div>
            <div class="row"><div class="grow"><div class="name">Agent bridge (MCP / API)</div><div class="desc">127.0.0.1:${st.bridge.port} · loopback only</div></div><span class="chip ${st.bridge.open ? "completed" : "cancelled"}">${st.bridge.open ? "Open" : "Closed"}</span></div>
            <div class="row"><div class="grow"><div class="name">Network</div><div class="desc">${esc(st.access.network)}</div></div></div>
            <div class="row"><div class="grow"><div class="name">Microphone</div><div class="desc">${esc(st.access.microphone)}</div></div></div>
            <div class="row"><div class="grow"><div class="name">File index</div><div class="desc">${ix.files.toLocaleString()} items${ix.last_refresh ? " · refreshed " + esc(J.ago(ix.last_refresh)) + (ix.last_duration_s ? ` in ${ix.last_duration_s}s` : "") : " · not built yet"}${ix.refreshing ? " · refreshing now" : ""}</div></div><button class="btn" id="reindex" ${S.power !== "active" || ix.refreshing ? "disabled" : ""}>Rebuild</button></div>
          </div></div>`;
      } catch (e) { if ($("sys")) $("sys").innerHTML = `<div class="blank"><strong>Diagnostics unavailable</strong>${esc(e.message)}</div>`; }
    };
    await paint(true);
    S.sysTimer = setInterval(paint, 3000);   // only while this page is open and the window is visible
  }

  // ---------------------------------------------------------------- memory page
  async function memoryPage() {
    try {
      const [d, cfg] = await Promise.all([J.get("/api/memory"), J.get("/api/settings")]);
      if (S.page !== "memory") return;
      const h = d.habits, L = cfg.settings.learning, top = Math.max(1, ...h.top_apps.map((a) => a.hours));
      const when = (ts) => new Date(ts * 1000).toLocaleDateString(undefined, { day: "numeric", month: "short" });
      page.innerHTML = `<div class="col">
        <div class="sec"><h2>What I know about you</h2>
          <p>Things I picked up from our conversations, and things you told me to remember. I use the relevant ones when you ask for something. Remove anything that is wrong.</p>
          <div class="group">${d.memories.length ? d.memories.map((m) => `<div class="mem">
              <div class="grow">${esc(m.text)}<div class="meta">${esc(m.kind)} · ${m.source === "learned" ? "learned" : "from you"} · ${when(m.ts)}</div></div>
              <button class="btn ghost danger" data-forget="${m.id}" title="Forget this">${icon("x")}</button></div>`).join("")
            : `<div class="blank"><strong>Nothing yet</strong>As we work together I will note your preferences, projects and habits here.</div>`}</div>
          <div style="display:flex;gap:8px"><input class="field" id="memNew" style="flex:1" placeholder="Tell me something to remember — e.g. “Call me sir”, “My physics exam is on 3 December”"><button class="btn" id="memAdd">Remember</button></div></div>

        <div class="sec"><h2>How you work</h2>
          <p>${d.status.observing ? "I note which app and window is in front, and for how long." : "Observation is off."} Titles only — never screen contents, keystrokes or anything in a private window. Kept on this computer for 45 days.</p>
          ${h.sessions ? `<div class="group">${h.top_apps.map((a) => `<div class="bar"><span class="nm">${esc(a.process.replace(".exe", ""))}</span><span class="tr"><i style="width:${Math.round(a.hours / top * 100)}%"></i></span><span class="vl">${a.hours} h</span></div>`).join("")}</div>
            <div class="group"><div class="row"><div class="grow"><div class="name">Observed</div><div class="desc">${h.hours_observed} hours across ${h.sessions} window sessions in the last ${h.days} days</div></div></div>
              <div class="row"><div class="grow"><div class="name">Most active around</div><div class="desc">${esc(h.busiest_hours.join(", ") || "not enough data yet")}</div></div></div>
              <div class="row"><div class="grow"><div class="name">Longest in</div><div class="desc wrap">${esc(h.top_windows.slice(0, 4).map((w) => `${w.title.slice(0, 46)} (${w.minutes} min)`).join(" · ") || "–")}</div></div></div></div>`
            : `<div class="group"><div class="blank"><strong>No observations yet</strong>${d.status.observing ? "Patterns appear here after you have used the computer for a while." : "Switch on observation below to let me learn your routine."}</div></div>`}</div>

        <div class="sec"><h2>Learning controls</h2><div class="group">
          <div class="row"><div class="grow"><div class="name">Learn from our conversations</div><div class="desc">After each exchange, keep lasting preferences and facts (uses the cloud model briefly).</div></div><button class="tog" role="switch" aria-checked="${L.remember}" data-tog="learning.remember"></button></div>
          <div class="row"><div class="grow"><div class="name">Observe how I work</div><div class="desc">Record the app and window in front. Stops when JARVIS is off.</div></div><button class="tog" role="switch" aria-checked="${L.observe_activity}" data-tog="learning.observe_activity"></button></div>
          <div class="row"><div class="grow"><div class="name">Forget</div><div class="desc">${d.status.learned} learned facts · ${d.status.conversations} conversation turns · ${d.status.activity_sessions} observations</div></div>
            <button class="btn danger" data-wipe="learned">Learned facts</button><button class="btn danger" data-wipe="conversation">Conversation</button><button class="btn danger" data-wipe="activity">Observations</button></div></div></div>
      </div>`;
    } catch (e) { fail(e); page.innerHTML = `<div class="blank"><strong>Unavailable</strong>${esc(e.message)}</div>`; }
  }

  // ---------------------------------------------------------------- settings page
  const TIERS = ["Read", "Reversible", "Consequential", "Destructive"];
  async function settingsPage() {
    try {
      const [d, br, g, tg] = await Promise.all([J.get("/api/settings"), J.get("/api/bridge"), J.get("/api/google"), J.get("/api/telegram")]);
      if (S.page !== "settings") return;
      const vs = (S.status && S.status.voice) || {};
      const s = d.settings, hk = S.status ? S.status.hotkeys : { failed: {} };
      const failed = Object.entries(hk.failed || {}).map(([k, v]) => `${k}: ${v}`).join(" · ");
      page.innerHTML = `<div class="col">
        <div class="sec"><h2>AI providers</h2><p>Reasoning runs in the cloud; nothing is loaded on this laptop. Providers are tried in this order with automatic fallback. Keys are stored in Windows Credential Manager.</p>
          <div class="group">${d.providers.map((p) => `<div class="row" style="flex-wrap:wrap" data-prov="${p.id}">
            <div class="grow" style="min-width:150px"><div class="name">${esc(p.id)}<span class="tag">${p.has_key ? "key saved" : "no key"}</span></div><div class="desc">${p.last_error ? `<span class="error-text">${esc(p.last_error)}</span>` : esc(p.base_url)}</div></div>
            <input class="field mono" style="width:150px" data-model="fast" value="${esc(p.fast || "")}" title="Fast model" aria-label="Fast model">
            <input class="field mono" style="width:150px" data-model="strong" value="${esc(p.strong || "")}" title="Strong model" aria-label="Strong model">
            <input class="field" style="width:130px" type="password" data-key placeholder="${p.has_key ? "Replace key" : "API key"}" aria-label="API key">
            <button class="btn" data-savekey>Save</button><button class="btn ghost" data-test ${p.has_key ? "" : "disabled"}>Test</button>
            <div class="desc" data-testout style="flex-basis:100%;display:none"></div></div>`).join("")}</div></div>

        <div class="sec"><h2>Shortcuts</h2><div class="group">
          <div class="row"><div class="grow"><div class="name">Command palette</div><div class="desc">Global. Active now: ${esc((hk.registered || {}).palette || "none")}. If taken by another program, tries ${esc([].concat(s.hotkeys.palette_fallback).join(", "))}.</div></div><input class="field mono" id="hkPalette" value="${esc(s.hotkeys.palette)}"></div>
          <div class="row"><div class="grow"><div class="name">Master switch</div><div class="desc">Works even while JARVIS is off.</div></div><input class="field mono" id="hkPower" value="${esc(s.hotkeys.toggle_power)}"></div>
          <div class="row"><div class="grow desc">${failed ? `<span class="error-text">${esc(failed)}</span>` : "Format: ctrl+alt+shift+j"}</div><button class="btn" id="hkSave">Apply</button></div></div></div>

        <div class="sec"><h2>Voice</h2><p>Speech is recognised and synthesised in the cloud; only the wake word is detected on this laptop. The microphone is closed unless you are talking to me or the wake word is on.</p><div class="group">
          <div class="row"><div class="grow"><div class="name">Push to talk</div><div class="desc">Press, speak, pause. Active now: ${esc((hk.registered || {}).voice || "not registered")}</div></div><input class="field mono" id="hkVoice" value="${esc(s.hotkeys.voice || "")}"><button class="btn" id="voiceTry">Talk now</button></div>
          <div class="row"><div class="grow"><div class="name">Hands-free trigger</div><div class="desc wrap">How to summon me without the keyboard. Either choice keeps the microphone open; both stop with the master switch. Two claps is detected by a small local routine; “Hey Jarvis” uses a heavier model (about 180 MB).${vs.last_error ? ` <span class="error-text">${esc(vs.last_error)}</span>` : ""}</div></div>
            <select class="field" id="handsFree">${[["off", "Off"], ["claps", "Two claps"], ["wake_word", "“Hey Jarvis”"]].map(([v, l]) => `<option value="${v}" ${(s.voice.hands_free === v || (v === "wake_word" && s.voice.hands_free === "off" && s.voice.wake_word)) ? "selected" : ""}>${l}</option>`).join("")}</select></div>
          <div class="row"><div class="grow"><div class="name">Clap sensitivity</div><div class="desc">1 needs loud claps close to the laptop · 10 reacts to soft or distant claps (more false triggers).</div></div><input class="field" style="width:60px" type="number" min="1" max="10" id="clapSens" value="${s.voice.clap_sensitivity}"></div>
          <div class="row"><div class="grow"><div class="name">Microphone</div><div class="desc wrap" id="micOut">Measures the input level for two seconds. Speak or clap while it runs. Nothing is recorded.</div></div><button class="btn" id="micTest">Test microphone</button></div>
          <div class="row"><div class="grow"><div class="name">Speak replies</div><div class="desc">Answer aloud when you spoke to me.</div></div><button class="tog" role="switch" aria-checked="${s.voice.tts_enabled}" data-tog="voice.tts_enabled"></button></div>
          <div class="row"><div class="grow"><div class="name">Voice</div><div class="desc">A British neural voice. Others: en-GB-ThomasNeural, en-GB-SoniaNeural, en-US-GuyNeural.</div></div><input class="field mono" id="voiceName" style="width:170px" value="${esc(s.voice.voice || "")}"><button class="btn" id="voiceTest">Test</button></div></div></div>

        <div class="sec"><h2>Google</h2><p>Calendar, Gmail and Drive. Sending mail, uploading, and changing or deleting events always ask first; an outside agent must ask before reading your mail or files.</p><div class="group">
          <div class="row"><div class="grow"><div class="name">Account<span class="tag ${g.connected ? "on" : "warn"}">${g.connected ? "connected" : g.flow === "waiting" ? "waiting for sign-in" : g.expired ? "sign-in expired" : "not connected"}</span></div>
            <div class="desc wrap">${g.connected ? esc(g.account || "signed in") : g.error ? `<span class="error-text">${esc(g.error)}</span>` : g.client_configured ? "Sign in once in your browser. Your password never passes through JARVIS." : "No Google OAuth client is saved. Paste the client ID and secret from Google Cloud Console (Desktop app)."}</div></div>
            ${g.connected ? `<button class="btn danger" id="gDisconnect">Disconnect</button>` : `<button class="btn primary" id="gConnect">${g.expired ? "Reconnect Google" : "Connect Google"}</button>`}</div>
          ${g.client_configured ? "" : `<div class="row"><input class="field mono" id="gId" style="flex:1" placeholder="Client ID"><input class="field mono" id="gSecret" type="password" style="width:200px" placeholder="Client secret"></div>`}</div></div>

        <div class="sec"><h2>Phone (Telegram)</h2><p>Message JARVIS from your phone. Only the paired Telegram account is obeyed; risky steps come as Approve / Deny buttons. Works while this laptop is on and awake.</p><div class="group">
          <div class="row"><div class="grow"><div class="name">Bot<span class="tag ${tg.paired ? "on" : "warn"}">${tg.paired ? "paired" : tg.configured ? "waiting to pair" : "not set up"}</span></div>
            <div class="desc wrap">${tg.configured ? (tg.paired ? "@" + esc(tg.bot || "") + " is linked to your Telegram." : `In Telegram, open @${esc(tg.bot || "your bot")} and send: <b class="mono">${esc(tg.pair_code || "")}</b>`) : "Create a bot with @BotFather in Telegram, then paste its token here."}${tg.last_error ? ` <span class="error-text">${esc(tg.last_error)}</span>` : ""}</div></div>
            ${tg.paired ? `<button class="btn danger" id="tgUnpair">Unpair</button>` : ""}</div>
          ${tg.configured ? "" : `<div class="row"><input class="field mono" id="tgToken" type="password" style="flex:1" placeholder="Bot token from @BotFather"><button class="btn primary" id="tgSave">Connect</button></div>`}</div></div>

        <div class="sec"><h2>General</h2><div class="group">
          <div class="row"><div class="grow"><div class="name">Start with Windows</div><div class="desc">Starts in the state you left it. Off stays off.</div></div><button class="tog" role="switch" aria-checked="${s.startup.launch_with_windows}" data-tog="startup.launch_with_windows"></button></div>
          <div class="row"><div class="grow"><div class="name">Notifications</div><div class="desc">Approvals, failures and long tasks finishing.</div></div><button class="tog" role="switch" aria-checked="${s.notifications.enabled}" data-tog="notifications.enabled"></button></div>
          <div class="row"><div class="grow"><div class="name">Reduce motion</div><div class="desc">Also follows the Windows setting.</div></div><button class="tog" role="switch" aria-checked="${s.ui.reduced_motion}" data-tog="ui.reduced_motion"></button></div>
          <div class="row"><div class="grow"><div class="name">Keep windows warm</div><div class="desc">Minutes the window process stays loaded after closing, for instant re-open. 0 releases memory immediately.</div></div><input class="field" style="width:60px" type="number" min="0" max="240" id="warm" value="${s.ui.keep_warm_minutes}"></div></div></div>

        <div class="sec"><h2>Connect Claude and other agents</h2><p>Agents get tools, not a shell. They can never approve their own requests, change settings, or switch JARVIS on.</p><div class="group">
          <div class="row"><div class="grow"><div class="name">Claude Code</div><div class="desc mono selectable">${esc(br.claude_code)}</div></div><button class="btn" data-copy="${esc(br.claude_code)}">Copy</button></div>
          <div class="row"><div class="grow"><div class="name">Claude Desktop / other MCP clients (stdio)</div><div class="desc mono selectable">${esc(JSON.stringify({ command: br.stdio.command, args: br.stdio.args, cwd: br.stdio.cwd }))}</div></div><button class="btn" data-copy="${esc(JSON.stringify({ mcpServers: { jarvis: { command: br.stdio.command, args: br.stdio.args, cwd: br.stdio.cwd } } }, null, 2))}">Copy config</button></div>
          <div class="row"><div class="grow"><div class="name">HTTP endpoint</div><div class="desc mono selectable">${esc(br.url)} · Authorization: Bearer ${esc(d.agent_token_hint)}</div></div><button class="btn" data-copy="${esc(br.token)}">Copy token</button><button class="btn ghost" id="rotate">Rotate</button></div></div></div>

        <div class="sec"><h2>Permissions</h2><p>What each kind of caller may do without asking. Destructive actions always ask, and agents can never be set to run consequential actions unattended.</p><div class="group"><table class="t"><tr><th>Caller</th>${TIERS.map((t) => `<th>${t}</th>`).join("")}</tr>
          ${Object.entries(s.permissions.policy).map(([o, row]) => `<tr><td>${esc(o)}</td>${row.map((v, i) => `<td><select class="field" data-pol="${o}" data-tier="${i}">${["allow", "ask", "deny"].map((x) => `<option ${x === v ? "selected" : ""} ${x === "allow" && (i === 3 || (i === 2 && ["ai", "agent"].includes(o))) ? "disabled" : ""}>${x}</option>`).join("")}</select></td>`).join("")}</tr>`).join("")}</table></div></div>

        <div class="sec"><h2>Indexed folders</h2><p>File names in these folders are searchable. One folder per line. Contents are never uploaded or indexed.</p>
          <textarea class="field" id="roots" rows="5" spellcheck="false">${esc(s.index.roots.join("\n"))}</textarea>
          <div><button class="btn" id="rootsSave">Save folders</button></div></div>
        <div class="faint" style="font-size:11px">Data folder: <span class="mono selectable">${esc(d.home)}</span></div></div>`;
    } catch (e) { fail(e); page.innerHTML = `<div class="blank"><strong>Unavailable</strong>${esc(e.message)}</div>`; }
  }
  const patch = (p) => J.post("/api/settings", { patch: p });
  const nest = (dotted, v) => dotted.split(".").reduceRight((acc, k) => ({ [k]: acc }), v);

  const PAGES = { command: commandPage, activity: activityPage, workflows: workflowsPage, projects: projectsPage, memory: memoryPage, system: systemPage, settings: settingsPage };

  // ---------------------------------------------------------------- global clicks
  document.addEventListener("click", async (e) => {
    const t = e.target.closest("button, [data-ex], [data-open], [data-sel], .sugg .item");
    if (!t) return;
    const d = t.dataset;
    try {
      if (d.page) return go(d.page);
      if (t.id === "power") { const r = await J.post("/api/power", { state: S.power === "active" ? "suspended" : "active" }); S.power = r.power; await loadStatus(); return go(S.page); }
      if (d.ex) { $("cmd").value = d.ex; $("cmd").focus(); return suggest(); }
      if (t.matches(".sugg .item")) return runItem(S.sugg[+d.i], $("cmd").value.trim());
      if (d.decide) { const id = t.closest("[data-approval]").dataset.approval; await J.post("/api/approvals/" + id, { decision: d.decide }); return; }
      if (d.cancel) return void (await J.post(`/api/tasks/${d.cancel}/cancel`));
      if (d.pause) return void (await J.post(`/api/tasks/${d.pause}/pause`));
      if (d.resume) return void (await J.post(`/api/tasks/${d.resume}/resume`));
      if (d.undo) return runItem({ action: { type: "tool", tool: "file_undo", args: { task_id: d.undo } }, title: "Undo file moves" });
      if (d.open) return void (await J.post("/api/execute", { action: { type: "tool", tool: "file_open", args: { path: d.open } }, text: "" }));
      if (d.sel) { S.selected = d.sel; document.querySelectorAll(".trow").forEach((r) => r.classList.toggle("on", r.dataset.sel === d.sel)); return paintDetail(); }
      if (d.filter) { S.filter = d.filter; S.selected = null; return activityPage(); }
      if (d.run) return runItem({ action: { type: "workflow", slug: d.run }, title: t.closest(".row").querySelector(".name").firstChild.textContent });
      if (d.prun) return runItem({ action: { type: "tool", tool: "project_run", args: { name: d.prun, command: d.cmd } }, title: `${d.cmd}: ${d.prun.split("\\").pop()}` });
      if (d.popen) { await J.post("/api/execute", { action: { type: "tool", tool: "project_open", args: { name: d.popen } }, text: "" }); return toast("Opening project"); }
      if (t.id === "prRefresh") return projectsPage(true);
      if (t.id === "wfFolder") return void (await J.post("/api/workflows/open-folder"));
      if (t.id === "wfReload") { const r = await J.post("/api/workflows/reload"); toast(`${r.workflows} workflow(s) loaded`); return workflowsPage(); }
      if (t.id === "mic" || t.id === "voiceTry") { const r = await J.post("/api/voice/listen"); S.voice = r.listening ? "listening" : "idle"; paintCores(); return; }
      if (t.id === "micTest") {
        const out = $("micOut"); out.textContent = "Listening for two seconds — speak or clap now…";
        const r = await J.post("/api/voice/mictest");
        if (!$("micOut")) return;
        out.innerHTML = r.error ? `<span class="error-text">${esc(r.error)}</span>`
          : r.silent ? `<span class="error-text">No signal at all from “${esc(r.device)}”. It is muted or disabled: check the Fn microphone key and Windows Settings → Sound → Input.</span>`
          : `<span style="color:var(--ok)">Working.</span> ${esc(r.device)} — loudest ${r.loudest}, background ${r.average}. ${r.loudest < 400 ? "That is quiet: speak closer, or raise the input volume in Windows Sound settings." : "Speech and claps at this level will be picked up."}`;
        return;
      }
      if (t.id === "voiceTest") { await patch({ voice: { voice: $("voiceName").value.trim() } }); await J.post("/api/voice/say", { text: "Good to see you. All systems are online." }); return toast("Speaking…"); }
      if (t.id === "gConnect") {
        const body = $("gId") ? { client_id: $("gId").value.trim(), client_secret: $("gSecret").value.trim() } : {};
        await J.post("/api/google/connect", body); toast("Finish signing in in your browser");
        const poll = setInterval(async () => { if (S.page !== "settings") return clearInterval(poll); const g = await J.get("/api/google"); if (g.flow !== "waiting") { clearInterval(poll); settingsPage(); } }, 2500);
        return settingsPage();
      }
      if (t.id === "tgSave") { await J.post("/api/telegram", { token: $("tgToken").value.trim() }); toast("Bot connected — send it the code shown"); return settingsPage(); }
      if (t.id === "tgUnpair") { await J.post("/api/telegram", { action: "unpair" }); toast("Phone unpaired"); return settingsPage(); }
      if (t.id === "gDisconnect") { await J.post("/api/google/disconnect"); toast("Google disconnected"); return settingsPage(); }
      if (d.forget) { await J.post("/api/memory/delete", { id: +d.forget }); return memoryPage(); }
      if (d.wipe) { await J.post("/api/memory/delete", { all: d.wipe }); toast("Forgotten"); return memoryPage(); }
      if (t.id === "memAdd") { const v = $("memNew").value.trim(); if (!v) return; const r = await J.post("/api/memory", { text: v, kind: /prefer|call me|always|never|don't|do not/i.test(v) ? "preference" : "fact" }); toast(r.duplicate ? "I already know that" : "Remembered"); return memoryPage(); }
      if (t.id === "reindex") return runItem({ action: { type: "tool", tool: "index_refresh", args: {} }, title: "Rebuild file index" });
      if (d.copy) { await navigator.clipboard.writeText(d.copy); return toast("Copied"); }
      if (t.id === "rotate") { await J.post("/api/bridge/rotate"); toast("Token rotated. Reconnect HTTP clients."); return settingsPage(); }
      if (d.tog) { const v = t.getAttribute("aria-checked") !== "true"; await patch(nest(d.tog, v)); t.setAttribute("aria-checked", String(v)); if (d.tog === "ui.reduced_motion") document.body.classList.toggle("reduced", v); await loadStatus(); return toast("Saved"); }
      if (t.id === "hkSave") { const r = await patch({ hotkeys: { palette: $("hkPalette").value.trim(), toggle_power: $("hkPower").value.trim(), voice: $("hkVoice").value.trim() } }); await loadStatus(); const f = Object.values(r.hotkeys.failed || {}); toast(f.length ? f.join(" · ") : "Shortcuts applied", f.length > 0); return settingsPage(); }
      if (t.id === "rootsSave") { await patch({ index: { roots: $("roots").value.split("\n").map((x) => x.trim()).filter(Boolean) } }); return toast("Saved. Rebuild the index from System to apply."); }
      const prov = t.closest("[data-prov]");
      if (prov && "savekey" in d) {
        const id = prov.dataset.prov, key = prov.querySelector("[data-key]").value.trim();
        await patch({ ai: { providers: { [id]: { fast: prov.querySelector('[data-model="fast"]').value.trim(), strong: prov.querySelector('[data-model="strong"]').value.trim() } } } });
        if (key) await J.post("/api/providers/key", { provider: id, key });
        toast("Saved"); return settingsPage();
      }
      if (prov && "test" in d) {
        const out = prov.querySelector("[data-testout]");
        out.style.display = "block"; out.textContent = "Testing…";
        const r = await J.post("/api/providers/test", { provider: prov.dataset.prov });
        const line = (t) => r[t] ? (r[t].error ? `${t}: ${esc(r[t].model)} — <span class="error-text">${esc(r[t].error)}</span>` : `${t}: ${esc(r[t].model)} — ${r[t].tool_calling ? "can use JARVIS tools" : "<span class=\"error-text\">answers, but cannot use tools</span>"} (${r[t].ms} ms)`) : "";
        out.innerHTML = (r.ok ? `<span style="color:var(--ok)">Usable.</span> ` : `<span class="error-text">Not usable yet.</span> `) + [line("fast"), line("strong")].filter(Boolean).join(" · ");
      }
    } catch (err) { fail(err); }
  });

  document.addEventListener("change", async (e) => {
    const t = e.target;
    try {
      if (t.dataset.pol) {
        const row = [...document.querySelectorAll(`[data-pol="${t.dataset.pol}"]`)].map((x) => x.value);
        await patch({ permissions: { policy: { [t.dataset.pol]: row } } }); toast("Permission saved");
      }
      if (t.id === "handsFree") { await patch({ voice: { hands_free: t.value, wake_word: false } }); await loadStatus(); toast(t.value === "off" ? "Hands-free off. Microphone closed." : t.value === "claps" ? "Clap twice to summon me" : "Say “Hey Jarvis”"); }
      if (t.id === "clapSens") { await patch({ voice: { clap_sensitivity: Math.max(1, Math.min(10, +t.value || 5)) } }); await J.post("/api/voice/restart"); toast("Sensitivity saved"); }
      if (t.id === "warm") { await patch({ ui: { keep_warm_minutes: Math.max(0, +t.value || 0) } }); toast("Saved"); }
    } catch (err) { fail(err); }
  });

  document.addEventListener("keydown", (e) => {
    if (e.ctrlKey && /^[1-7]$/.test(e.key)) { e.preventDefault(); go(NAV[+e.key - 1][0]); }
    if (e.ctrlKey && e.key.toLowerCase() === "k") { e.preventDefault(); go("command"); }
  });

  // ---------------------------------------------------------------- live events
  let statusTimer = null;
  const refreshStatusSoon = () => { clearTimeout(statusTimer); statusTimer = setTimeout(loadStatus, 150); };
  J.on(async (evt) => {
    const d = evt.data || {};
    if (evt.type === "_connected") { $("banner").classList.remove("bad"); await loadStatus(); }
    if (evt.type === "_disconnected") { const b = $("banner"); b.hidden = false; b.className = "banner bad"; b.innerHTML = `${icon("warn")}<span>Lost connection to the JARVIS core. Reconnecting…</span>`; }
    if (evt.type === "power") { S.power = d.state; S.voice = "idle"; await loadStatus(); go(S.page); }
    if (evt.type === "voice") {
      S.voice = d.state;
      if (d.detail) { S.said = d.state === "idle" ? `“${d.detail}”` : d.detail; paintHero(); }
      if (d.state === "listening") { S.said = "Listening…"; paintHero(); }
      paintCores(); refreshStatusSoon();
    }
    if (evt.type === "learned") toast("Noted: " + d.text);
    if (evt.type === "progress") { S.progress[d.task_id] = d.message; if (S.page === "command") paintFeed(); }
    if (evt.type === "task" && d.origin === "user" && !S.feed.includes(d.id) && d.state !== "completed" && S.voice !== "idle") { S.feed.unshift(d.id); }
    if (evt.type === "ai.delta") { S.streams[d.task_id] = (S.streams[d.task_id] || "") + d.text; if (S.page === "command" && S.feed.includes(d.task_id)) paintFeed(); }
    if (evt.type === "task" || evt.type === "approval") {
      refreshStatusSoon();
      const id = d.task_id || d.id;
      if (evt.type === "task" && d.origin !== "user" && !S.feed.includes(id) && d.state === "awaiting_approval") S.feed.unshift(id);
      if (S.feed.includes(id)) { try { S.tasks[id] = await J.get("/api/tasks/" + id); } catch (_) { /* gone */ } if (S.page === "command") paintFeed(); }
      if (S.page === "activity") paintTasks();
    }
  });

  // Called by the window host each time the window is shown.
  window.onHide = () => { S.hidden = true; document.body.classList.add("paused"); };   // nothing animates off-screen
  document.addEventListener("visibilitychange", () => document.body.classList.toggle("paused", document.hidden || !!S.hidden));
  window.onShow = (target) => {
    S.hidden = false; document.body.classList.remove("paused");
    if (target && target.startsWith("activity:")) return go("activity", target.slice(9));
    if (target && PAGES[target]) return go(target);
    loadStatus();
    if (S.page === "command" && $("cmd")) $("cmd").focus();
  };

  // Start-up sequence: the core assembles and reports real state. Under two seconds, once per launch.
  async function boot() {
    const el = $("boot");
    if (!el || document.body.classList.contains("reduced") || matchMedia("(prefers-reduced-motion: reduce)").matches || /noboot/.test(location.hash)) return;
    el.hidden = false;
    el.innerHTML = `${J.core("thinking")}<div class="word">JARVIS</div><div class="lines" id="bootLines"></div>`;
    const st = S.status || {}, l = st.learning || {}, lines = [
      ["Runtime", st.version ? "v" + st.version + " online" : "starting"],
      ["Brain", st.ai && st.ai.configured ? "cloud link established" : "no provider key"],
      ["Memory", (l.memories || 0) + " facts · " + (l.activity_sessions || 0) + " observations"],
      ["Status", st.power === "active" ? "at your service" : "standing by — switched off"]];
    for (const [k, v] of lines) {
      $("bootLines").insertAdjacentHTML("beforeend", `<span>${k} <b>${esc(v)}</b></span>`);
      await new Promise((r) => setTimeout(r, 260));
    }
    await new Promise((r) => setTimeout(r, 420));
    el.classList.add("done");
    setTimeout(() => (el.hidden = true), 520);
  }

  (async () => {
    $("brand").innerHTML = `${J.core("")}<b>JARVIS</b>`;
    paintNav();
    try {
      await J.session();
      await loadStatus();
      const s = await J.get("/api/settings");
      if (s.settings.ui.reduced_motion) document.body.classList.add("reduced");
    } catch (e) { fail(e); }
    J.connect();
    boot();
    const m = location.hash.match(/p=(\w+)/);
    go(m && PAGES[m[1]] ? m[1] : "command");
  })();
})();

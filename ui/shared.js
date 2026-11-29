// Shared client: session, API calls, live events, icons and result rendering.
"use strict";

const J = (() => {
  let token = null;
  const listeners = new Set();

  async function session() {
    if (token) return token;
    const m = location.hash.match(/t=([\w-]+)/);            // development: token passed in the URL fragment
    if (m) { token = m[1]; return token; }
    if (!window.pywebview || !window.pywebview.api) {
      await new Promise((res) => window.addEventListener("pywebviewready", res, { once: true }));
    }
    token = (await window.pywebview.api.session()).token;
    return token;
  }

  async function api(method, path, body) {
    const t = await session();
    const r = await fetch(path, {
      method, headers: { Authorization: "Bearer " + t, ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
    let data = null;
    try { data = await r.json(); } catch (_) { /* empty body */ }
    if (!r.ok) throw new Error((data && data.error) || `Request failed (${r.status})`);
    return data;
  }
  const get = (p) => api("GET", p);
  const post = (p, b) => api("POST", p, b || {});

  // Live events over a streamed fetch (EventSource cannot send an Authorization header).
  async function connect() {
    for (;;) {
      try {
        const t = await session();
        const r = await fetch("/api/events", { headers: { Authorization: "Bearer " + t } });
        if (!r.ok) throw new Error("events " + r.status);
        emit({ type: "_connected", data: {} });
        const reader = r.body.getReader();
        const dec = new TextDecoder();
        let buf = "";
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += dec.decode(value, { stream: true });
          let i;
          while ((i = buf.indexOf("\n\n")) >= 0) {
            const chunk = buf.slice(0, i); buf = buf.slice(i + 2);
            if (chunk.startsWith("data:")) { try { emit(JSON.parse(chunk.slice(5))); } catch (_) { /* skip */ } }
          }
        }
      } catch (_) { /* fall through to retry */ }
      emit({ type: "_disconnected", data: {} });
      await new Promise((res) => setTimeout(res, 2500));
    }
  }
  function emit(evt) { listeners.forEach((fn) => { try { fn(evt); } catch (e) { console.error(e); } }); }
  function on(fn) { listeners.add(fn); return () => listeners.delete(fn); }

  // ---- helpers
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const el = (html) => { const t = document.createElement("template"); t.innerHTML = html.trim(); return t.content.firstElementChild; };
  function ago(ts) {
    if (!ts) return "";
    const s = Math.max(0, Date.now() / 1000 - ts);
    if (s < 45) return "just now";
    if (s < 3600) return Math.round(s / 60) + " min ago";
    if (s < 86400) return Math.round(s / 3600) + " h ago";
    return new Date(ts * 1000).toLocaleDateString(undefined, { day: "numeric", month: "short" });
  }
  function bytes(n) {
    if (n == null) return "";
    const u = ["B", "KB", "MB", "GB"]; let i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return (i ? n.toFixed(1) : n) + " " + u[i];
  }
  const STATE = { created: "Queued", planned: "Queued", executing: "Running", awaiting_approval: "Needs approval", paused: "Paused", completed: "Done", failed: "Failed", cancelled: "Cancelled" };
  const stateLabel = (s) => STATE[s] || s;
  const chip = (state) => `<span class="chip ${esc(state)}">${esc(stateLabel(state))}</span>`;

  const P = {
    app: '<rect x="2.5" y="2.5" width="11" height="11" rx="2.5"/><path d="M2.5 6h11"/>',
    file: '<path d="M9 2H4.5A1.5 1.5 0 0 0 3 3.5v9A1.5 1.5 0 0 0 4.5 14h7a1.5 1.5 0 0 0 1.5-1.5V6z"/><path d="M9 2v4h4"/>',
    folder: '<path d="M2 4.5A1.5 1.5 0 0 1 3.5 3h2.6l1.5 1.8h4.9A1.5 1.5 0 0 1 14 6.3v5.2a1.5 1.5 0 0 1-1.5 1.5h-9A1.5 1.5 0 0 1 2 11.5z"/>',
    project: '<path d="M5.5 5 2.5 8l3 3M10.5 5l3 3-3 3M9 3.5l-2 9"/>',
    workflow: '<circle cx="3.5" cy="4" r="1.5"/><circle cx="12.5" cy="8" r="1.5"/><circle cx="3.5" cy="12" r="1.5"/><path d="M5 4h3a3 3 0 0 1 3 3M5 12h3a3 3 0 0 0 3-3"/>',
    command: '<path d="m3 4.5 3.5 3.5L3 11.5M8.5 11.5H13"/>',
    ai: '<path d="M8 2.2 9.4 6.6 13.8 8 9.4 9.4 8 13.8 6.6 9.4 2.2 8l4.4-1.4z"/>',
    web: '<circle cx="8" cy="8" r="5.5"/><path d="M2.5 8h11M8 2.5c2 1.8 2 9.2 0 11M8 2.5c-2 1.8-2 9.2 0 11"/>',
    calc: '<rect x="3.5" y="2" width="9" height="12" rx="1.5"/><path d="M6 5h4M6 8.5h.01M10 8.5h.01M6 11h.01M10 11h.01"/>',
    system: '<rect x="2" y="3" width="12" height="8" rx="1.5"/><path d="M6 13.5h4M8 11v2.5"/>',
    power: '<path d="M8 2v5.5M4.6 4.2a5 5 0 1 0 6.8 0"/>',
    history: '<circle cx="8" cy="8" r="5.5"/><path d="M8 5v3.2l2 1.3"/>',
    activity: '<path d="M2 8h2.5l2-4.5 3 9 2-4.5H14"/>',
    settings: '<circle cx="8" cy="8" r="2"/><path d="M8 1.8v1.8M8 12.4v1.8M1.8 8h1.8M12.4 8h1.8M3.6 3.6l1.3 1.3M11.1 11.1l1.3 1.3M3.6 12.4l1.3-1.3M11.1 4.9l1.3-1.3"/>',
    check: '<path d="m3.5 8.5 3 3 6-7"/>',
    warn: '<path d="M8 2.5 14 13H2zM8 6.5v3M8 11.2h.01"/>',
    x: '<path d="m4 4 8 8M12 4l-8 8"/>',
    search: '<circle cx="7" cy="7" r="4.5"/><path d="m10.5 10.5 3 3"/>',
    enter: '<path d="M12.5 3.5v4a2 2 0 0 1-2 2h-7M6 6.5l-3 3 3 3"/>',
    mic: '<rect x="6" y="2" width="4" height="7.5" rx="2"/><path d="M3.5 7.5a4.5 4.5 0 0 0 9 0M8 12v2.2"/>',
    memory: '<path d="M8 2.5v11M8 5.5 4.5 3.5M8 8l3.8-2M8 10.5l-3.2 1.6"/><circle cx="8" cy="8" r="6"/>',
    stop: '<rect x="4.5" y="4.5" width="7" height="7" rx="1"/>',
    bridge: '<path d="M6.5 9.5a3 3 0 0 0 4.2 0l2-2a3 3 0 0 0-4.2-4.2l-.7.7M9.5 6.5a3 3 0 0 0-4.2 0l-2 2a3 3 0 0 0 4.2 4.2l.7-.7"/>',
  };
  // The core: JARVIS's one living element. State class: "", thinking, listening, speaking, alert, off.
  const core = (state) => `<span class="core ${state || ""}" aria-hidden="true"><svg viewBox="0 0 200 200">
    <circle class="ring" cx="100" cy="100" r="95" stroke-width="1"/><circle class="ticks" cx="100" cy="100" r="86"/>
    <circle class="arc a1" cx="100" cy="100" r="72"/><circle class="arc a2" cx="100" cy="100" r="58"/>
    <circle class="arc a3" cx="100" cy="100" r="45"/><circle class="halo" cx="100" cy="100" r="31"/>
    <circle class="heart" cx="100" cy="100" r="11"/></svg></span>`;
  const icon = (name) => `<svg class="icon" viewBox="0 0 16 16" aria-hidden="true">${P[name] || P.command}</svg>`;

  // ---- result rendering (used by the palette and the main window)
  function inline(text) {
    return esc(text).replace(/`([^`\n]+)`/g, "<code>$1</code>").replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  }
  function kv(obj) {
    const rows = Object.entries(obj).filter(([, v]) => v !== null && v !== undefined && v !== "")
      .map(([k, v]) => `<dt>${esc(k.replace(/_/g, " "))}</dt><dd>${typeof v === "object" ? `<span class="mono">${esc(JSON.stringify(v))}</span>` : esc(v)}</dd>`);
    return rows.length ? `<dl class="kv selectable">${rows.join("")}</dl>` : "";
  }
  function fileRows(list) {
    return `<div class="rows">${list.map((f) => `<div class="r" data-open="${esc(f.path)}" title="${esc(f.path)}">${icon(f.is_dir ? "folder" : "file")}<span class="t">${esc(f.name)}</span><span class="s">${esc(f.modified || "")}</span></div>`).join("")}</div>`;
  }
  function output(tool, out) {
    if (out == null) return "";
    if (typeof out !== "object") return `<div class="answer selectable">${inline(out)}</div>`;
    if (out.truncated && out.preview) return `<pre>${esc(out.preview)}</pre>`;
    if (typeof out.answer === "string") return `<div class="answer selectable">${inline(out.answer)}</div>`;
    if (Array.isArray(out.results) && out.results.length && out.results[0].path) return fileRows(out.results);
    if (Array.isArray(out.results)) return `<div class="muted">No files matched.</div>`;
    if ("exit_code" in out) {
      return `<div class="evidence ${out.exit_code === 0 ? "ok" : "no"}">${icon(out.exit_code === 0 ? "check" : "warn")} exit code ${esc(out.exit_code)} · ${esc(out.duration_s)}s</div>` +
        (out.stdout ? `<pre>${esc(out.stdout)}</pre>` : "") + (out.stderr ? `<pre>${esc(out.stderr)}</pre>` : "");
    }
    if (typeof out.content === "string") return `<pre>${esc(out.content)}</pre>`;
    if (Array.isArray(out.findings)) {
      const o = out.overview || {};
      return `<div class="rows">${out.findings.map((f) => `<div class="r">${icon("activity")}<span class="t" style="white-space:normal">${esc(f)}</span></div>`).join("")}</div>` +
        kv({ cpu: o.cpu_percent != null ? o.cpu_percent + " %" : null, memory: o.memory ? o.memory.percent + " % of " + o.memory.total_gb + " GB" : null,
             gpu: out.gpu && out.gpu.available ? `${out.gpu.utilization_percent} % · ${out.gpu.temperature_c} °C` : null, note: out.limits });
    }
    const simple = {}, lists = [];
    for (const [k, v] of Object.entries(out)) {
      if (Array.isArray(v) && v.length && typeof v[0] === "object") lists.push([k, v]);
      else if (Array.isArray(v)) simple[k] = v.slice(0, 40).join(", ");
      else if (v && typeof v === "object") simple[k] = Object.entries(v).map(([a, b]) => `${a}: ${typeof b === "object" ? JSON.stringify(b) : b}`).join(" · ");
      else simple[k] = v;
    }
    let html = kv(simple);
    for (const [k, v] of lists) {
      html += `<div class="faint" style="font-size:11px;margin-top:4px;text-transform:uppercase;letter-spacing:.04em">${esc(k.replace(/_/g, " "))}</div><div class="rows selectable">` +
        v.slice(0, 40).map((row) => {
          const vals = Object.values(row).map((x) => (typeof x === "object" ? JSON.stringify(x) : String(x)));
          return `<div class="r"><span class="t">${esc(vals[0])}</span><span class="s">${esc(vals.slice(1, 4).join(" · "))}</span></div>`;
        }).join("") + "</div>";
    }
    return html || `<div class="muted">Done.</div>`;
  }
  function approvalCard(a) {
    const d = a.details || {};
    const affected = (d.affected || []).map(esc).join("\n");
    return `<div class="approval" data-approval="${esc(a.id)}">
      <h3>${esc(d.summary || a.summary || a.tool)}</h3>
      ${d.warning ? `<div class="error-text">${esc(d.warning)}</div>` : ""}
      ${d.risk ? `<div class="risk">${esc(d.risk)}</div>` : ""}
      ${affected ? `<div class="affected">${affected}</div>` : ""}
      <div class="risk">${d.reversible ? "Reversible" : "Not reversible"}${a.tier_name ? " · " + esc(a.tier_name) : ""}${a.tool ? " · " + esc(a.tool) : ""}</div>
      <div class="actions"><button class="btn primary" data-decide="approve">Approve</button><button class="btn" data-decide="deny">Deny</button></div>
    </div>`;
  }
  // Full task body: approvals, per-step evidence, output/error. Returns HTML.
  function taskBody(t, streamed) {
    let html = "";
    for (const a of t.approvals || []) html += approvalCard(a);
    const res = t.result || {};
    if (t.kind === "ai") {
      const text = res.answer || streamed || "";
      if (text) html += `<div class="answer selectable">${inline(text)}</div>`;
      if (res.tools_used && res.tools_used.length) html += `<div class="faint" style="font-size:12px">Used ${esc([...new Set(res.tools_used)].join(", "))} · ${esc(res.model || "")}</div>`;
    }
    const steps = (t.steps || []).filter((s) => t.kind !== "ai" || s.state !== "completed" || t.state !== "completed");
    const multi = (t.steps || []).length > 1 && t.kind !== "ai";
    for (const s of steps) {
      if (multi) html += `<div style="display:flex;align-items:center;gap:8px;margin-top:4px"><strong style="font-weight:600">${esc(s.title || s.tool)}</strong>${chip(s.state)}</div>`;
      if (s.state === "completed") {
        if (s.evidence) html += `<div class="evidence ${s.verified === 1 ? "ok" : s.verified === 0 ? "no" : ""}">${icon(s.verified === 0 ? "warn" : "check")} ${s.verified === 1 ? "Verified" : s.verified === 0 ? "Not verified" : "Done"} · ${esc(s.evidence)}</div>`;
        if (t.kind !== "ai") html += output(s.tool, s.output);
      } else if (s.error && s.state !== "awaiting_approval") {
        html += `<div class="${s.state === "failed" ? "error-text" : "muted"} selectable">${esc(s.error)}</div>`;
      }
    }
    if (t.state === "failed" && t.error && !steps.some((s) => s.error === t.error)) html += `<div class="error-text selectable">${esc(t.error)}</div>`;
    if (t.note && ["paused", "cancelled"].includes(t.state)) html += `<div class="muted">${esc(t.note)}</div>`;
    return `<div class="out">${html}</div>`;
  }

  return { session, api, get, post, connect, on, esc, el, ago, bytes, chip, stateLabel, icon, core, output, taskBody, approvalCard, inline };
})();

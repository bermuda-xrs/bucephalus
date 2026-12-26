"use strict";

const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];

const OPEN = Object.fromEntries(new URLSearchParams(location.hash.slice(1)));
const TOKEN = (() => {
  const fromHash = OPEN.token;
  try {
    if (fromHash) sessionStorage.setItem("bucephalus-token", fromHash);
    if (location.hash) history.replaceState(null, "", location.pathname);
    return fromHash || sessionStorage.getItem("bucephalus-token") || "";
  } catch { return fromHash || ""; }
})();
window.addEventListener("hashchange", () => {
  if (new URLSearchParams(location.hash.slice(1)).get("token")) location.reload();
});

let RETURN_FOCUS = null;           // where focus goes back when a dialog closes
const S = {conv: null, thread: null, loose: null, archived: false, streams: new Map(), polled: 0, trails: new Map(),
           drafting: new Set(), answers: new Map(), filesTask: null, filesPath: "", pane: "memory",
           lastSide: "", rewind: null, changes: null, callsLoaded: new Set(), toldRetries: new Set(), traceTask: null, trace: null, traceSel: null,
           run: null, focus: null, unsafe: "unknown", typed: new Map(), nav: 0, sending: false, found: [], foundSig: "[]", ended: null, damaged: new Map()};

function toast(msg, bad) {
  const t = $("#toast"); t.textContent = msg; t.className = "show" + (bad ? " bad" : "");
  clearTimeout(t._h); t._h = setTimeout(() => { t.className = ""; }, bad ? 7000 : 2800);
}
async function api(path, opts) {
  const r = await fetch(path, {...opts, headers: {"Content-Type": "application/json",
    "Authorization": "Bearer " + TOKEN, ...((opts && opts.headers) || {})}});
  const txt = await r.text();
  let data; try { data = txt ? JSON.parse(txt) : {}; } catch { data = {raw: txt}; }
  if (!r.ok) { const e = new Error(data.detail || data.raw || r.statusText); e.status = r.status; e.running = r.headers.has("X-Running"); throw e; }
  return data;
}
function announce(text) {   // added lines are read once each; the older ones go so the list stays short
  const p = document.createElement("p");
  p.textContent = text; $("#news").append(p);
  while ($("#news").children.length > 5) $("#news").firstChild.remove();
}
function opened(id, on) {
  const box = document.getElementById(id), button = $(`[aria-controls="${id}"]`);
  if (box) box.hidden = !on;
  if (button) button.setAttribute("aria-expanded", String(on));
}
const post = (path, body) => api(path, {method: "POST", body: JSON.stringify(body || {})});
const BUSY = new Set();
async function once(key, work) {   // a second click on the same thing, while the first is in work, does nothing
  if (BUSY.has(key)) return;
  BUSY.add(key);
  try { return await work(); } finally { BUSY.delete(key); }
}
async function start(taskId) {   // false: it was running already
  try { await post(`/tasks/${taskId}/run`); return true; }
  catch (e) { if (e.running) return false; throw e; }
}
const esc = s => String(s ?? "").replace(/[&<>"']/g, c =>
  ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const args = (...xs) => `data-args='${esc(JSON.stringify(xs))}'`;
const firstLine = s => String(s || "").split("\n")[0];
const secs = n => n >= 90 ? `${Math.round(n / 60)} min` : `${Math.round(n)} s`;
const ktok = n => n >= 1000 ? `${(n / 1000).toFixed(n >= 10000 ? 0 : 1)}k` : String(n || 0);
const ago = t => { const d = Date.now() / 1000 - t;
  return d < 90 ? "just now" : d < 5400 ? `${Math.round(d / 60)} min ago`
       : d < 129600 ? `${Math.round(d / 3600)} h ago` : `${Math.round(d / 86400)} days ago`; };

function statusWord(s) {
  return ({pending: "Waiting", running: "Running", done: "Done", done_unannounced: "Done, not announced",
    failed: "Failed", budget_exhausted: "Out of budget", max_steps: "Out of steps", plateau: "Stalled", stuck: "Stopped: repeating itself",
    paused: "Paused", rejected: "Sent back"}[s]) || s;
}
const TERMINAL = s => !["pending", "running", "paused"].includes(s);

// ------------------------------------------------------------ what needs you, and every run
function tiers(tasks, gates, seen, drafting = new Set()) {
  const decide = gates.map(g => ({kind: "approval", task_id: g.task_id, id: g.id, tool: g.tool}))
    .concat(tasks.filter(t => t.status === "pending" && t.plan_status === "drafted")
      .map(t => ({kind: "plan", task_id: t.task_id})))
    .concat(tasks.filter(t => t.status === "pending" && !t.plan_status && !drafting.has(t.task_id))
      .map(t => ({kind: "draft", task_id: t.task_id})));
  const review = tasks.filter(t => TERMINAL(t.status) && !t.archived && t.updated_at > seen.since && !seen.ids.has(t.task_id));
  return {decide, review};
}
const merged = (a, b) => [...a, ...b.filter(x => !a.some(y => y.task_id === x.task_id))];
function runGroups(all) {
  const tasks = [...all.filter(t => t.pinned), ...all.filter(t => !t.pinned)];
  return [["Live", tasks.filter(t => !TERMINAL(t.status))],
          ["Done", tasks.filter(t => t.status.startsWith("done"))],
          ["Stopped", tasks.filter(t => TERMINAL(t.status) && !t.status.startsWith("done"))]].filter(([, xs]) => xs.length);
}
function expectedStop(plan, tool) {
  if (!plan) return 0;
  const want = new Set((plan.human_approvals_expected || []).map(String));
  return (plan.steps || []).findIndex(s => want.has(String(s.id)) && (s.tools || []).includes(tool)) + 1;
}
function waiting(it) {
  return !!(it.approvals || []).length || (it.status === "pending" && !!it.plan && it.plan.status === "drafted");
}
function mustType(plan, tool) {
  return !!plan && (plan.steps || []).some(s => s.reversible === false && (s.tools || []).includes(tool));
}
function lgMap(w, h, b) {
  const px = new Uint8ClampedArray(w * h * 4), bend = d => { const t = Math.max(0, 1 - d / b); return t * t; };
  for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) {
    const i = (y * w + x) * 4;
    px[i] = 128 + 127 * (bend(x + .5) - bend(w - x - .5));
    px[i + 1] = 128;
    px[i + 2] = 128 + 127 * (bend(y + .5) - bend(h - y - .5));
    px[i + 3] = 255;
  }
  return px;
}


async function applyTheme() {
  try {
    const t = await api("/theme");
    $("#banner").textContent = t.banner || "";
  } catch { /* the first-paint values stand */ }
}
function setTheme(mode) {
  document.documentElement.dataset.theme = mode;
  BG.theme();
  document.querySelectorAll(".btn[data-action=toggleTheme]").forEach(b => {
    b.textContent = `Switch to ${mode === "light" ? "dark" : "light"}`; });
  try { localStorage.setItem("bucephalus-theme", mode); } catch { /* per-viewer only */ }
}
function toggleTheme() { setTheme(document.documentElement.dataset.theme === "light" ? "dark" : "light"); }
try { const m = localStorage.getItem("bucephalus-theme"); if (m) document.documentElement.dataset.theme = m; } catch { /* dark */ }

const UNSAFE = {
  unknown: "The record could not be checked yet. Nothing can be signed or allowed until it is; it is tried again every few seconds.",
  broken: "The record does not verify. Nothing can be signed or allowed until that is explained.",
};
const FOUND = {critical: "Serious", warn: "Warning", unknown: "Not checked", info: "For your information"};
function findings(taskId) {
  const mine = S.found.filter(f => f.task_id === taskId), rank = Object.keys(FOUND);
  return [...new Map(mine.map(f => [f.severity + f.finding, f])).values()]
    .sort((a, b) => rank.indexOf(a.severity) - rank.indexOf(b.severity));
}
function findingsCard(taskId) {
  const fs = findings(taskId);
  return fs.length ? `<section class="card" aria-label="What the monitor found"><h3>What the monitor found</h3>
    <p class="note">The monitor is a model that reads a task's record from outside. The agent does not see what it says.</p>
    <ul>${fs.map(f => `<li><b>${FOUND[f.severity] || esc(f.severity)}:</b> ${esc(f.finding)}</li>`).join("")}</ul></section>` : "";
}
function redraw() {
  if (S.conv && S.thread && S.thread.conversation.id === S.conv) renderItems(S.thread.items);
  else if (S.loose && S.looseIt && S.looseIt.task_id === S.loose) drawItems(renderItem(S.looseIt));
}
async function loadAlerts() {
  let a, crit;
  try {
    a = await api("/alerts");
    crit = a.integrity.filter(f => f.severity === "critical");
  } catch { crit = null; }
  const was = S.unsafe;
  S.unsafe = !crit ? was || "unknown" : crit.length ? "broken" : "";
  const found = a ? JSON.stringify(a.monitor || []) : S.foundSig, more = found !== S.foundSig;
  if (more) { S.foundSig = found; S.found = JSON.parse(found); }
  if (was !== S.unsafe || more) redraw();
  if (!crit) return;
  try {
    for (const r of a.retries || []) if (!S.toldRetries.has(r.id)) { S.toldRetries.add(r.id); toast(r.text); notify(({price: "Cost is an estimate", budget: "Most of the budget is spent", schedule: "A schedule is paused", approval: "An approval was not used", "web.wait": "A page was skipped", "mcp.trouble": "Some MCP tools are off", "skill.trouble": "A skill was left out"})[r.kind] || "Trying again", r.text); }
    const box = $("#integrity");
    const html = crit.length ? `<strong>The record does not verify.</strong>
      Something in the hash chain was changed after it was written. Do not approve
      anything until this is explained.
      <ul>${crit.map(f => `<li>${esc(f.detail)}${f.task_id ? ` (task <code>${esc(f.task_id)}</code>)` : ""}</li>`).join("")}</ul>
      <button class="link" data-action="openPane" ${args("integrity")}>Open Integrity</button>` : "";
    if (S.alarm !== html) { S.alarm = html; box.hidden = !html; box.innerHTML = html; }
  } catch { /* health shows reachability */ }
}

async function loadSide() {
  const q = $("#convSearch").value.trim();
  let tasks = [], gates = [], listed = null, live = [];
  try {
    [tasks, gates, live, listed] = await Promise.all([api("/tasks?limit=200&bench=false").then(d => d.tasks), api("/approvals").then(d => d.pending),
      api("/tasks?limit=500&bench=false&live=true").then(d => d.tasks),
      q || S.archived ? api(`/tasks?limit=200&bench=false&archived=${S.archived}&q=${encodeURIComponent(q)}`).then(d => d.tasks) : null]);
  } catch (e) { $("#health").hidden = false; $("#health").textContent = "Can't reach the control plane"; return; }
  $("#health").hidden = true;
  tasks = merged(live, tasks);
  S.running = tasks.some(t => t.status === "running");
  const sig = JSON.stringify([tasks, gates, listed, S.focus, S.archived, q, SEEN_RUNS.ids.size]);
  if (sig === S.lastSide) return;
  S.lastSide = sig;
  const t = tiers(tasks, gates, SEEN_RUNS, S.drafting);
  const goal = id => (tasks.find(x => x.task_id === id) || {}).goal || "", key = x => x.kind + ":" + x.task_id + ":" + (x.id || "");
  const fresh = notifyNeeds(new Set(t.decide.map(key)));
  for (const x of t.decide) if (x.kind !== "draft" && fresh.includes(key(x))) announce((x.kind === "plan" ? "A plan to sign: "
    : `It wants to use ${x.tool} and is waiting for you: `) + (firstLine(goal(x.task_id)) || "A delegated task"));
  const decide = t.decide.map(x => `<button class="side-item needs-item" data-action="openTaskOf" ${args(x.task_id)}>
      <span class="t">${esc(firstLine(goal(x.task_id)) || "A delegated task")}</span>
      <span class="s">${x.kind === "plan" ? "A plan to sign" : x.kind === "draft" ? "No plan yet: draft one"
        : `Wants to use <code>${esc(x.tool)}</code>`}</span></button>`);
  const review = t.review.map(x => `<button class="side-item" data-action="openTaskOf" ${args(x.task_id)}>
      <span class="t">${esc(firstLine(x.goal))}</span><span class="s">${esc(statusWord(x.status))}, not opened yet</span></button>`);
  $("#needsList").innerHTML = (decide.join("") || `<div class="empty">Nothing is waiting on you.</div>`)
    + (review.length ? `<h3 class="group">To review</h3>${review.join("")}` : "");
  $("#nNeeds").textContent = decide.length || "";
  document.title = (decide.length ? `(${decide.length}) ` : "") + "Bucephalus";
  const shown = listed || tasks.filter(x => !x.archived);
  const item = x => `<button class="side-item" data-action="openTaskOf" ${args(x.task_id)}
      ${x.task_id === S.focus ? 'aria-current="true"' : ""}><span class="t">${x.pinned ? '<span class="pin" aria-label="Pinned">●</span> ' : ""}${esc(firstLine(x.goal))}</span>
      <span class="s">${esc(statusWord(x.status))}${x.spent_usd ? `, $${x.spent_usd.toFixed(2)}` : ""}, ${ago(x.updated_at)}</span>
      ${x.conversation && x.conversation !== firstLine(x.goal) ? `<span class="s">in ${esc(x.conversation)}</span>` : ""}</button>`;
  $("#convList").innerHTML = (runGroups(shown).map(([g, xs]) => `<h3 class="group">${g}</h3>${xs.map(item).join("")}`).join("")
    || `<div class="empty">${S.archived ? "Nothing archived." : q ? "No run matches." : "No runs yet."}</div>`)
    + `<button class="side-item" data-action="openLooseList"><span class="s">Tasks started elsewhere</span></button>`;
  $("#archToggle").textContent = S.archived ? "Show active" : "Show archived";
}
const SEEN = {needs: null};
const HOLD_MS = 5000;
function notifyNeeds(keys) {
  const fresh = SEEN.needs ? [...keys].filter(k => !SEEN.needs.has(k)) : [];
  SEEN.needs = keys;
  if (fresh.length) setTimeout(async () => {
    S.lastSide = ""; await loadSide();
    const still = fresh.filter(k => SEEN.needs.has(k));
    if (still.length) notify("Something needs you", `${still.length} new: a plan to sign or a decision to make.`);
  }, HOLD_MS);
  return fresh;
}
function tellEnds(at, items) {   // the first look at a conversation is not news
  const key = x => `${x.task_id}:${x.answer ? "answer" : x.status}`, ends = items.filter(x => TERMINAL(x.status));
  if (S.ended && S.ended.at === at) for (const x of ends) if (!S.ended.keys.has(key(x)))
    announce(`${x.answer ? "New answer" : statusWord(x.status)}: ${firstLine(x.goal)}`);
  S.ended = {at, keys: new Set(ends.map(key))};
}
const SEEN_RUNS = (() => {
  try {
    const v = JSON.parse(localStorage.getItem("bucephalus-seen") || "null");
    if (v) return {since: v.since, ids: new Set(v.ids)};
    localStorage.setItem("bucephalus-seen", JSON.stringify({since: Date.now() / 1000, ids: []}));
  } catch { /* per-viewer only */ }
  return {since: Date.now() / 1000, ids: new Set()};
})();
function markSeen(taskId) {
  if (SEEN_RUNS.ids.has(taskId)) return;
  SEEN_RUNS.ids.add(taskId);
  try {
    localStorage.setItem("bucephalus-seen", JSON.stringify({since: SEEN_RUNS.since, ids: [...SEEN_RUNS.ids].slice(-500)}));
  } catch { /* per-viewer only */ }
}
function notify(title, body) {
  try {
    if (!document.hidden || !("Notification" in window) || Notification.permission !== "granted") return;
    const n = new Notification(title, {body, tag: "bucephalus"});
    n.onclick = () => { window.focus(); n.close(); };
  } catch { /* the title count still shows it */ }
}
async function enableNotifications() {
  if (!("Notification" in window)) return toast("This browser can't show notifications.", true);
  const p = await Notification.requestPermission();
  toast(p === "granted" ? "You'll be told when something needs you, while this tab is in the background."
                        : "Notifications are off. The tab title still counts what needs you.", p !== "granted");
}
function toggleArchived() { S.archived = !S.archived; S.lastSide = ""; loadSide(); }
let searchTimer = null;
$("#convSearch").addEventListener("input", () => { clearTimeout(searchTimer);
  searchTimer = setTimeout(() => { S.lastSide = ""; loadSide(); }, 200); });

async function newConversation() {
  S.nav++; showPage(false); startPage(); $("#ask").focus();
  closeSideOnPhone();
}
function startPage() {
  closeStreams(); S.conv = null; S.thread = null; S.loose = null; S.run = null; S.focus = null; S.rewind = null; S.changes = null; clearTrace();
  $("#convTitle").textContent = "New run"; $("#convSpent").textContent = "";
  renderWelcome(); S.lastSide = ""; loadSide(); updateRing(null);
}
function clearThread() {   // what is on screen goes before the next one loads, so that no button acts on one while another is shown
  closeStreams(); S.thread = null; S.looseIt = null; S.rewind = null; S.changes = null; clearTrace(); clearSideFiles();
  $("#convTitle").textContent = "Loading"; $("#convSpent").textContent = "";
  $("#items").innerHTML = `<p class="note"><span class="spin"></span> Loading</p>`;
}
function notLoaded(why, again) {
  $("#convTitle").textContent = "Not loaded";
  $("#items").innerHTML = `<div class="card"><h3>This could not be loaded</h3><p class="note">${esc(why)}</p>
    <button class="btn" ${again}>Try again</button></div>`;
}
const loading = () => S.conv ? !S.thread : !!S.loose && !S.looseIt;
function shownConversation() {
  const c = S.thread && S.thread.conversation.id === S.conv ? S.thread.conversation : null;
  if (!c) toast(S.conv ? "This conversation has not loaded yet." : "Open a conversation first.", true);
  return c;
}
function clearFiles() { S.ide = null; clearSideFiles(); }
function clearSideFiles() {   // S.ide stays: it can hold edits that are not saved
  S.filesTask = null; S.filesPath = ""; S.fileOpen = null;
  $("#filePath").textContent = "Pick a task to see its workspace.";
  $("#fileList").innerHTML = ""; $("#filePreview").textContent = ""; $("#removeFile").hidden = true;
}
function renderWelcome() {
  if ($("#items .welcome")) return;
  $("#items").innerHTML = `<div class="welcome">
    <h2>Plan once, walk away, get told.</h2>
    <p>Describe what you want done. It drafts a plan without touching anything; you settle its
    questions and sign it. Only then does it run, and it comes back to you when it needs a decision.</p>
    <p>A follow-up in the same conversation is a new task, with its own plan.</p></div>`;
}
async function selectConversation(id, run) {
  S.nav++; showPage(false);
  if (id !== S.conv) { S.conv = id; clearThread(); }
  else if (S.run !== (run || null)) { S.rewind = null; S.changes = null; }
  S.loose = null; S.run = run || null; S.lastSide = "";
  await refreshThread(true); loadSide(); closeSideOnPhone();
}
async function refreshThread(scroll) {
  if (!S.conv) return;
  const id = S.conv;
  let th;
  try { th = await api("/conversations/" + id); }
  catch (e) {
    if (S.conv !== id) return;
    if (e.status === 404) { startPage(); if (!filesPage()) clearFiles(); }
    else if (!S.thread) notLoaded(e.message, `data-action="selectConversation" ${args(id, S.run)}`);
    return toast(e.message, true);
  }
  if (S.conv !== id) return;
  const same = JSON.stringify(S.thread) === JSON.stringify(th);
  S.thread = th;
  $("#convTitle").textContent = th.conversation.title;
  $("#archBtn").textContent = th.conversation.archived ? "Unarchive" : "Archive";
  $("#pinBtn").textContent = th.conversation.pinned ? "Unpin" : "Pin";
  $("#convSpent").textContent = th.items.length ? `$${th.spent.usd.toFixed(4)}, ${secs(th.spent.seconds)}` : "";
  renderItems(th.items); tellEnds(id, th.items);
  syncTrace(th.items);
  const last = th.items[th.items.length - 1], ring = last ? last.task_id : null;
  if (!same || S.ringFor !== ring) updateRing(ring);
  if (last && S.filesTask !== last.task_id && !filesPage()) loadFiles(last.task_id, "");
  for (const it of th.items) if (["running", "pending", "paused"].includes(it.status) && it.plan && it.plan.status === "approved") openStream(it.task_id);
  for (const it of th.items) if (TERMINAL(it.status) && !S.streams.has(it.task_id) && !S.callsLoaded.has(it.task_id)) loadCalls(it.task_id);
  if (scroll) $("#items").scrollTop = $("#items").scrollHeight;
}
async function renameConversation() {
  const c = shownConversation();
  if (!c) return;
  const t = prompt("Rename this conversation", c.title);
  if (t === null || !t.trim()) return;
  changeConversation(c.id, {title: t});
}
async function changeConversation(id, change) {
  try { await api("/conversations/" + id, {method: "PATCH", body: JSON.stringify(change)}); }
  catch (e) { toast(e.message, true); return false; }
  S.lastSide = ""; loadSide(); if (id === S.conv) refreshThread();
  return true;
}
async function pinConversation() {
  const c = shownConversation();
  if (c) changeConversation(c.id, {pinned: !c.pinned});
}
async function download(path, name) {
  let blob;
  try {
    const r = await fetch(path, {headers: {"Authorization": "Bearer " + TOKEN}});
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `${r.status} ${r.statusText}`);
    blob = await r.blob();
  } catch (e) { return toast(`Export failed: ${e.message}`, true); }
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url; a.download = name; document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
}
function exportConversation(format) {
  const c = shownConversation();
  if (!c) return;
  const f = format === "json" ? "json" : "md";
  download(`/conversations/${c.id}/export?format=${f}`, `${c.title.slice(0, 60).replace(/[^\w.-]+/g, "-")}.${f}`);
}
async function deleteConversation(id, title, n) {
  const typed = prompt(`Delete "${title}" and its ${n} task${n === 1 ? "" : "s"}, with every step, answer, plan and approval in them? `
    + "This cannot be undone. Their summaries, notices, boards and file checkpoints go too. The integrity record keeps only a "
    + "note that they were removed, and the cost figures stay. Backups you made before still hold them. Files the tasks "
    + "wrote in your workspace, what they saved to memory and skills made from them stay. Type delete to go on.");
  if (typed === null) return;
  let r;
  try {
    r = await post(`/conversations/${encodeURIComponent(id)}/delete`, {phrase: typed.trim()});
    toast(`Deleted ${r.removed.length} task${r.removed.length === 1 ? "" : "s"} and ${r.records || "no"} records.${
      r.unfinished ? " Some files on disk are still in use; they are deleted at the next start." : ""}`);
  } catch (e) { return toast(e.message, true); }
  if (S.conv === id) startPage();
  if (r.removed.includes(S.filesTask)) clearFiles();
  if (S.traceTask && r.removed.includes(S.traceTask)) { S.traceTask = null; S.trace = null; renderTrace(); }
  S.lastSide = ""; loadSide(); openPane("sessions");
}
async function branchConversation(cid, taskId) {
  if (!confirm("Cut here? Everything asked after this exchange moves to a new conversation. Follow-ups there still see "
      + "the exchanges up to this one. If nothing follows, the branch starts empty. Merging the two puts it back.")) return;
  let c;
  try {
    c = await post(`/conversations/${encodeURIComponent(cid)}/branch`, {after_task: taskId});
  } catch (e) { return toast(e.message, true); }
  toast(`Created "${c.title}".`);
  regrouped();
}
function pickMerge(id, title) {
  S.mapMerge = {id, title};
  if (S.pane === "map" && !$("#control").hidden) {
    const box = $("#mapInfo");
    box.hidden = false;
    box.innerHTML = `<h4>Merge "${esc(title)}"<button class="quiet" data-action="closeMapInfo">Close</button></h4>
      <p class="note">Click the conversation that should receive it.</p>
      <button class="btn" data-action="cancelMerge">Cancel the merge</button>`;
  } else openPane("sessions");
}
function mergeThis() {
  const c = shownConversation();
  if (c) pickMerge(c.id, c.title);
}
function cancelMerge() { S.mapMerge = null; closeMapInfo(); if (S.pane === "sessions" && !$("#control").hidden) openPane("sessions"); }
async function mergeConversation(into, other, intoTitle, otherTitle) {
  if (!confirm(`Merge "${otherTitle}" into "${intoTitle}"? Their exchanges become one conversation, in the order they `
      + "were asked, and the first one's title goes. Nothing is erased; a cut can separate them again.")) return;
  try {
    await post(`/conversations/${encodeURIComponent(into)}/merge`, {other});
  } catch (e) { return toast(e.message, true); }
  toast(`Merged into "${intoTitle}".`);
  if (S.conv === other) { S.conv = into; clearThread(); }
  regrouped();
}
function regrouped() {
  S.mapMerge = null; S.lastSide = ""; closeMapInfo(); loadSide();
  if (S.conv) refreshThread(false);
  if ($("#control").hidden) return;
  if (S.pane === "map") mapRefresh();
  if (S.pane === "sessions") openPane("sessions");
}
async function archiveConversation() {
  const c = shownConversation();
  if (!c) return;
  const now = !c.archived;
  if (await changeConversation(c.id, {archived: now})) toast(now ? "Archived. It is under Show archived." : "Back in the list.");
}

function renderItems(items) {
  const from = S.conv && S.thread && S.thread.conversation.branched_from;
  const note = from ? `<p class="note branch-note">Branched from <button class="link" data-action="selectConversation"
    ${args(from.conversation_id)}>${esc(from.title)}</button> after "${esc(from.goal)}". Follow-ups here see the
    exchanges up to there.</p>` : "";
  if (!items.length && !from) return renderWelcome();
  const focus = items.some(x => x.task_id === S.run) ? S.run : items.length ? items[items.length - 1].task_id : null;
  const it = items.find(x => x.task_id === focus);
  if (it && TERMINAL(it.status)) markSeen(focus);
  if (S.focus !== focus) { S.focus = focus; S.lastSide = ""; loadSide(); }
  const open = new Set($$("#items details.earlier[open]").map(d => d.id));
  drawItems(note + items.map(x => x.task_id === focus || waiting(x) ? renderItem(x)
    : `<details class="earlier" id="e-${esc(x.task_id)}" ${open.has("e-" + x.task_id) ? "open" : ""}>
        <summary>${esc(firstLine(x.goal))}, ${esc(statusWord(x.status).toLowerCase())}${findings(x.task_id).length ? ", with findings from the monitor" : ""}</summary>${renderItem(x)}</details>`).join(""));
}
function drawItems(html) {
  const box = $("#items"), at = document.activeElement;
  if (S.drawn && S.drawn.html === html && S.drawn.first === box.firstElementChild) return;
  const typed = $$("#items .sendback:not([hidden]) input").map(i => [i.id, i.value]);
  const focus = box.contains(at) && {id: at.id, action: at.dataset.action, args: at.dataset.args, confirm: at.dataset.for,
                                     from: at.selectionStart, to: at.selectionEnd};
  box.innerHTML = html;
  S.drawn = {html, first: box.firstElementChild};
  for (const [id, value] of typed) {
    const i = document.getElementById(id);
    if (i) { i.value = value; opened(i.closest(".sendback").id, true); }
  }
  if (!focus) return;
  const same = $$("#items input, #items button, #items select").find(e => focus.id ? e.id === focus.id
    : focus.confirm ? e.dataset.for === focus.confirm : focus.action && e.dataset.action === focus.action && e.dataset.args === focus.args);
  if (!same) return;
  same.focus({preventScroll: true});
  if (focus.from != null && same.setSelectionRange) same.setSelectionRange(focus.from, focus.to);
}
function renderItem(it) {
  return `<article class="exchange" id="t-${esc(it.task_id)}" aria-label="${esc(firstLine(it.goal))}">
    <div class="ask-bubble">${esc(it.goal)}</div>
    <div class="ask-meta">${it.scope && it.scope.length ? `may touch <code>${it.scope.map(esc).join(", ")}</code>, ` : "no files, "}${ago(it.created_at)}
      ${TERMINAL(it.status) || (it.plan && it.plan.status === "rejected") ? `<button class="link" data-action="askAgain" ${args(it.task_id)}>Ask again</button>
      <button class="link" data-action="editAsk" ${args(it.task_id)}>Edit and ask</button>` : ""}
      ${S.conv ? `<button class="link" data-action="branchConversation" ${args(S.conv, it.task_id)}
        title="Move what follows into a new conversation that still sees the exchanges up to here">Cut here</button>` : ""}</div>
    ${findingsCard(it.task_id)}
    ${it.damaged ? `<p class="caveat">${esc(it.damaged)}</p>` : S.damaged.has(it.task_id) ? `<p class="caveat">This task cannot be followed live: ${esc(S.damaged.get(it.task_id))}</p>` : ""}
    ${stateCard(it)}
    ${(it.approvals || []).map(g => approvalCard(g, it)).join("")}
  </article>`;
}
function stateCard(it) {
  const p = it.plan;
  if (S.drafting.has(it.task_id)) return `<div class="card drafting"><span class="spin"></span>
      <div>Drafting a plan. It reads only what it may read, and changes nothing while it plans.
      A local model takes a minute or more.</div></div>`;
  const failed = it.status === "pending" && it.why ? `<p class="caveat">The plan could not be drafted: ${esc(it.why)}</p>` : "";
  if (it.status === "pending" && !p) return `<div class="card"><h3>No plan yet</h3>${failed}
      <button class="btn primary" data-action="draft" ${args(it.task_id)}>Draft a plan</button></div>`;
  if (it.status === "pending" && p && p.status === "drafted") return planCard(it);
  if (p && p.status === "rejected" && it.status === "pending") return `<div class="card"><h3>Sent back</h3>
      <p class="note">The plan was sent back with your comment on the record.</p>${failed}
      <button class="btn" data-action="draft" ${args(it.task_id)}>Draft again</button></div>`;
  if (it.status === "pending" && p.status === "approved") return `<div class="card"><h3>Signed, not started</h3>
      <button class="btn primary" data-action="resumeTask" ${args(it.task_id)}>Run</button></div>`;
  return runCard(it);
}
function planCard(it) {
  const pl = it.plan.body, id = it.plan.plan_id;
  const list = (xs, lbl) => xs && xs.length ? `<div class="lbl">${lbl}</div><ul>${xs.map(x => `<li>${esc(x)}</li>`).join("")}</ul>` : "";
  const settle = list(pl.open_questions, "Questions it has") + list(pl.human_approvals_expected, "Where it expects to stop and ask you")
               + list(pl.unknowns, "What it doesn't know yet");
  const steps = (pl.steps || []).map((s, i) => `
    <li class="${s.reversible === false ? "irrev" : ""}">
      <div class="node" aria-hidden="true">${roman(i + 1)}</div>
      <div>
        <p class="intent">${esc(s.intent)}</p>
        ${s.reversible === false ? `<p class="irrev-note">Can't be undone once it runs.</p>` : ""}
        <dl>
          <dt>Uses</dt><dd>${(s.tools || []).map(x => `<code>${esc(x)}</code>`).join(", ") || "no tools"}${s.action_mode === "code" ? ", by writing code" : ""}</dd>
          <dt>May touch</dt><dd>${(s.artifact_scope || []).map(x => `<code>${esc(x)}</code>`).join(", ") || "no files"}</dd>
          <dt>Checked by</dt><dd><code>${esc(s.success_criterion)}</code></dd>
          ${(s.depends_on || []).length ? `<dt>After step</dt><dd>${s.depends_on.map(esc).join(", ")}</dd>` : ""}
        </dl>
      </div>
      <div class="est">${secs(s.est_seconds || 0)}<br>${ktok(s.est_tokens || 0)} tokens</div>
    </li>`).join("");
  const hash = id.replace(/(.{4})/g, "$1 ").trim();
  return `<section class="card plan" aria-label="Plan for your signature">
    <h3>Plan for your signature</h3>
    <p class="objective">${esc(pl.objective || it.goal)}</p>
    ${settle ? `<div class="settle"><h4>Settle these before you sign</h4>${settle}</div>`
             : `<div class="settle clear">Nothing to settle. It should run to the end unattended.</div>`}
    <ol class="track" aria-label="Steps">${steps || '<li class="empty">The plan has no steps.</li>'}</ol>
    <p class="totals">${(pl.steps || []).length} steps, about ${secs(pl.total_est_seconds || 0)} in total.</p>
    ${S.unsafe ? `<p class="caveat">${UNSAFE[S.unsafe]}</p>` : ""}
    <div class="sign">
      <div class="seal" id="seal-${esc(it.task_id)}">
        <div class="seal-ring" aria-hidden="true"></div>
        <div><div class="what">You are signing plan</div><div class="hash" title="${esc(id)}">${esc(hash.slice(0, 39))}…</div></div>
      </div>
      <div class="row">
        <button class="btn" data-action="showSendBack" ${args(it.task_id)} aria-controls="back-${esc(it.task_id)}" aria-expanded="false">Send back</button>
        <button class="btn primary" data-action="sign" ${args(it.task_id, id)} ${S.unsafe ? "disabled" : ""}>Sign and run</button>
      </div>
      <div class="sendback" id="back-${esc(it.task_id)}" hidden>
        <input id="why-${esc(it.task_id)}" placeholder="What should change? This goes on the record with the plan." aria-label="What should change">
        <button class="btn" data-action="sendBack" ${args(it.task_id, id)}>Send back</button>
      </div>
    </div>
  </section>`;
}
function runCard(it) {
  const b = it.budget || {}, live = ["running", "pending"].includes(it.status), run = Number(it.spent_usd || 0);
  const own = Number(it.task_usd || 0), pct = b.usd ? Math.min(100, Math.round(100 * run / b.usd)) : 0;
  const cls = it.status.startsWith("done") ? "st-done" : it.status === "paused" ? "st-needs" : "";
  return `<section class="card run" aria-label="Run">
    <div class="status"><span><b class="${cls}">${esc(statusWord(it.status))}</b></span>
      <span>$${run.toFixed(4)} of $${Number(b.usd || 0).toFixed(2)}${own < run ? `, this task $${own.toFixed(4)}` : ""}</span>
      <span>${secs(b.spent_seconds || 0)} of ${secs(b.seconds || 0)}</span>
      <span id="steps-${esc(it.task_id)}">${trail(it.task_id).step ? `step ${trail(it.task_id).step}` : ""}</span>
      <button class="link trace-link" data-action="traceTask" ${args(it.task_id)}>Trace</button></div>
    <div class="budget" aria-hidden="true"><i data-pct="${pct}"></i></div>
    ${it.retries.length ? `<p class="note">${it.retries.slice(-4).map(esc).join("<br>")}</p>` : ""}
    ${it.who ? `<p class="note">Requested by ${esc(it.who.requested_by)}${it.who.approved_by.length ? ", approved by " + esc(it.who.approved_by.join(", ")) : ""}; ${esc(it.who.agent)}${it.who.model ? " on " + esc(it.who.model) : ""}${it.pr.url ? ` · <a href="${esc(it.pr.url)}" target="_blank" rel="noopener">draft PR</a>` : ""}</p>` : ""}
    ${it.pr.offerable && it.status.startsWith("done") ? `<div class="row"><button class="btn" data-action="openPr" ${args(it.task_id)}>Open draft PR</button></div>` : ""}
    <p class="prefill" id="pre-${esc(it.task_id)}" ${trail(it.task_id).waiting ? "" : "hidden"}><span class="spin"></span> Reading its prompt before the first word. On a CPU this is most of a turn.</p>
    <div class="live" id="live-${esc(it.task_id)}" aria-live="off">${esc(trail(it.task_id).live)}</div>
    <div class="tools" id="tools-${esc(it.task_id)}">${trail(it.task_id).tools.map(x => toolCard(x, it.task_id)).join("")}</div>
    ${it.status === "running" ? `<div class="row"><button class="btn" data-action="stopTask" ${args(it.task_id)}>Pause</button></div>` : ""}
    ${it.status === "paused" && !(it.approvals || []).length ? `<p class="note">Paused. It carries on from where it left off when you resume it.</p>
      <div class="row"><button class="btn primary" data-action="resumeTask" ${args(it.task_id)}>Resume</button></div>` : ""}
    ${it.status !== "running" && it.status !== "pending" ? `<div class="row"><button class="quiet" data-action="showRewind" ${args(it.task_id)}
        aria-controls="rw-${esc(it.task_id)}" aria-expanded="${!!S.rewind && S.rewind.task === it.task_id}">Rewind…</button><button class="quiet" data-action="showChanges" ${args(it.task_id)}
        aria-controls="ch-${esc(it.task_id)}" aria-expanded="${!!S.changes && S.changes.task === it.task_id}">Changes</button></div>
      <div class="changes" id="ch-${esc(it.task_id)}" ${S.changes && S.changes.task === it.task_id ? "" : "hidden"}>${S.changes && S.changes.task === it.task_id ? changesBody() : ""}</div>
      <div class="rewind" id="rw-${esc(it.task_id)}" ${S.rewind && S.rewind.task === it.task_id ? "" : "hidden"}>${S.rewind && S.rewind.task === it.task_id ? rewindBody() : ""}</div>` : ""}
    ${!live && !it.answer && TERMINAL(it.status) ? `<p class="note">${it.why ? `It stopped: ${esc(it.why)}` : "It finished without an answer."}</p>` : ""}
  </section>
  ${it.answer ? answerCard(it) : ""}`;
}
function answerCard(it) {
  S.answers.set(it.task_id, it.answer);
  const html = renderMarkdown(it.answer).replace(/<pre class="code">/g,
    '<pre class="code"><button class="copy quiet" data-action="copyCode">Copy</button>');
  return `<section class="card answer" aria-label="Answer"><div class="answer-head"><h3>Answer</h3>
    <button class="quiet" data-action="copyAnswer" ${args(it.task_id)}>Copy</button></div>
    <div class="md">${html}</div></section>`;
}
async function copyText(text) {
  try { await navigator.clipboard.writeText(text); toast("Copied."); }
  catch { toast("The clipboard refused. Select the text instead.", true); }
}
function copyAnswer(taskId) { copyText(S.answers.get(taskId) || ""); }
function copyCode(el) { const c = el.closest("pre").querySelector("code"); copyText(c ? c.textContent : ""); }
async function stopTask(taskId) {
  try { await post(`/tasks/${taskId}/pause`); toast("Pausing. It finishes the step it is on, then pauses."); afterChange(); }
  catch (e) { toast(e.message, true); }
}
function openPr(taskId) { return once("pr:" + taskId, () => openPrNow(taskId)); }
async function openPrNow(taskId) {
  try { const r = await post(`/tasks/${taskId}/pr`); toast(`Draft PR opened: ${r.url}`); await afterChange(); }
  catch (e) { toast(e.message, true); }
}
function resumeTask(taskId) {
  return once("run:" + taskId, async () => {
    try { await start(taskId); toast("Running."); await afterChange(); openStream(taskId); }
    catch (e) { toast(e.message, true); }
  });
}
async function unsavedSteps(taskId) {   // steps whose files could not be saved first; the save at the very end has no step
  return (await api(`/tasks/${taskId}/trace`)).filter(e => e.type === "checkpoint.skipped" && e.data.step != null).map(e => e.data);
}
function unsavedNote(unsaved) {
  if (!unsaved.length) return "";
  const at = [...new Set(unsaved.map(x => x.step))], many = at.length > 1;
  return `<p class="caveat">The files could not be saved before step${many ? "s" : ""} ${at.slice(0, 20).join(", ")}${at.length > 20 ? " and more" : ""}, so you
    cannot go back to ${many ? "those points" : "that point"}. What ${many ? "they" : "it"} changed may be missing here, or shown with an earlier step.
    Reason: ${esc(unsaved[0].why)}</p>`;
}
function changesBody() {
  const {steps, unsaved} = S.changes, gap = unsavedNote(unsaved);
  if (!steps.length) return gap || `<p class="note">No file changed in this task, or checkpoints were off.</p>`;
  return gap + steps.map(d => `<details open><summary>Step ${d.step}: ${esc((d.tools || []).join("; ") || "no call recorded")}</summary>
    <pre class="code">${d.diff ? esc(d.diff) : "No file changed."}</pre>${d.truncated ? `<p class="note">Cut at 50,000 characters.</p>` : ""}</details>`).join("");
}
async function showChanges(taskId) {
  if (S.changes && S.changes.task === taskId) { S.changes = null; return opened(`ch-${taskId}`, false); }
  try {
    const [steps, unsaved] = await Promise.all([api(`/tasks/${taskId}/diff`), unsavedSteps(taskId)]);
    const now = document.getElementById(`ch-${taskId}`);
    if (!now) return;
    S.changes = {task: taskId, steps, unsaved};
    now.innerHTML = changesBody(); opened(now.id, true);
  } catch (e) { toast(e.message, true); }
}
function rewindBody() {
  const {task, cps, step, unsaved} = S.rewind, gap = unsavedNote(unsaved);
  if (!cps.length) return gap || `<p class="note">This task has no checkpoints: it changed nothing, or checkpoints were off.</p>`;
  return `${gap}<label>Go back to <select id="rws-${esc(task)}" data-change="rewindStep">${cps.map(c =>
      `<option value="${c.event}" ${c.event === step ? "selected" : ""}>before step ${c.step}${
        cps.filter(x => x.step === c.step).length > 1 ? `, ${new Date(c.at * 1000).toLocaleString()}` : ""}</option>`).join("")}</select></label>
    <div class="row"><button class="btn" data-action="doRewind" ${args(task, "code")}>Files only</button>
    <button class="btn" data-action="doRewind" ${args(task, "conversation")}>Conversation only</button>
    <button class="btn primary" data-action="doRewind" ${args(task, "both")}>Both</button>
    <button class="quiet" data-action="doRewind" ${args(task, "undo")}>Undo last rewind</button></div>`;
}
async function showRewind(taskId) {
  const box = document.getElementById(`rw-${taskId}`);
  if (!box) return;
  if (S.rewind && S.rewind.task === taskId) { S.rewind = null; return opened(box.id, false); }
  try {
    const cps = await api(`/tasks/${taskId}/checkpoints`), unsaved = await unsavedSteps(taskId);
    S.rewind = {task: taskId, cps, unsaved, step: cps.length ? cps[cps.length - 1].event : null};
    const now = document.getElementById(`rw-${taskId}`);
    if (now) { now.innerHTML = rewindBody(); opened(now.id, true); }
  } catch (e) { toast(e.message, true); }
}
async function doRewind(taskId, what) {
  const event = S.rewind && S.rewind.task === taskId ? S.rewind.step : null;
  try {
    const out = await post(`/tasks/${taskId}/rewind`, {what, event: what === "undo" ? null : event});
    const kept = out.kept.length ? ` Left as they are, because they could not be saved or replaced: ${out.kept.join(", ")}.` : "";
    const missing = out.missing.length ? ` Not brought back, because the checkpoint could not hold them: ${out.missing.join(", ")}.` : "";
    const undone = out.undo ? "Files put back. To get back what was there until now, undo once more." : "Files put back.";
    toast((what === "undo" ? undone : `Rewound to step ${out.step}. Resume to carry on.`) + kept + missing);
    S.rewind = null;
    await afterChange();
  } catch (e) { toast(e.message, true); }
}
function goalOf(taskId) {
  const it = ((S.thread && S.thread.items) || []).find(x => x.task_id === taskId);
  return it ? it.goal : taskId === S.loose && S.looseIt ? S.looseIt.goal : "";
}
function askAgain(taskId) { send(goalOf(taskId)); }
function editAsk(taskId) { const a = $("#ask"); a.value = goalOf(taskId); a.focus(); a.setSelectionRange(a.value.length, a.value.length); }
function approvalCard(g, it) {
  const plan = it && it.plan && it.plan.status === "approved" ? it.plan.body : null;
  const n = expectedStop(plan, g.tool), typed = mustType(plan, g.tool), said = S.typed.get(g.id) || "";
  return `<section class="card approval" aria-label="Decision needed">
    <h3>It wants to use <code>${esc(g.tool)}</code> and is waiting for you</h3>
    <pre>${esc(g.preview)}</pre>
    ${plan ? `<p class="note">${n ? `The signed plan expected this stop, at step ${roman(n)}.` : "The signed plan did not expect this stop."}</p>` : ""}
    <p>${esc(g.reason)}</p>
    ${typed ? `<label class="confirm">A step that uses it can't be undone. Type <code>${esc(g.tool)}</code> to allow it.
      <input data-confirm="${esc(g.tool)}" data-for="${esc(g.id)}" value="${esc(said)}" autocomplete="off"></label>` : ""}
    ${S.unsafe ? `<p class="caveat">${UNSAFE[S.unsafe]}</p>` : ""}
    <div class="row">
      <button class="btn hold" id="al-${esc(g.id)}" data-action="decide" ${args(g.id, "approve", g.task_id)}
        ${S.unsafe || (typed && said.trim() !== g.tool) ? "disabled" : ""}>Allow this once</button>
      <button class="btn" data-action="decide" ${args(g.id, "deny", g.task_id)}>Refuse</button>
    </div></section>`;
}
function confirmed(id) {
  const c = $$("[data-confirm]").find(x => x.dataset.for === id);
  return !c || c.value.trim() === c.dataset.confirm;
}

$("#composer").addEventListener("submit", e => { e.preventDefault(); send(); });
$("#ask").addEventListener("keydown", e => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); send(); }
});
const SLASH = {
  "/new": ["Start a new conversation", () => newConversation()],
  "/export": ["Download this conversation as Markdown", () => exportConversation("md")],
  "/json": ["Download this conversation as JSON", () => exportConversation("json")],
  "/pin": ["Pin or unpin this conversation", () => pinConversation()],
  "/theme": ["Switch light or dark", () => toggleTheme()],
  "/notify": ["Turn on notifications", () => enableNotifications()],
  "/help": ["Open the command palette", () => openPalette()],
  "/say": ["Tell the running task something: /say your words", () => { $("#ask").value = "/say "; $("#ask").focus(); }],
};
async function sayToRunning(text) {
  const open = ((S.thread && S.thread.items) || []).filter(x => ["running", "paused", "pending"].includes(x.status));
  if (!open.length) return toast("Nothing is running in this conversation. Send a request instead.", true);
  try { await post(`/tasks/${open[open.length - 1].task_id}/message`, {text}); $("#ask").value = ""; toast("Sent. It reaches the task at its next step."); }
  catch (e) { toast(e.message, true); }
}
function showPreset() {
  const chip = $("#chipProfile");
  if (chip) chip.textContent = S.preset ? `Preset: ${S.preset}` : "Profile";
}
for (const id of ["scope", "budUsd", "modelPick"]) {
  const el = document.getElementById(id);
  if (el) el.addEventListener("input", dropPreset);
}
function dropPreset() { if (S.preset) { S.preset = null; showPreset(); } }
async function savePreset() {
  const name = $("#presetName").value.trim(), usd = $("#budUsd").value;
  const ex = MODELS && MODELS.executor, rv = MODELS && MODELS.reviewer;
  const body = {executor_model: ex && ex.local ? ex.model : null, reviewer_model: rv && rv.local ? rv.model : null,
                scope: $("#scope").value.trim() || "work", budget_usd: usd === "" ? null : Number(usd), budget_seconds: null};
  const put = extra => api(`/presets/${encodeURIComponent(name)}`, {method: "PUT", body: JSON.stringify({...body, ...extra})});
  try {
    try { await put({}); }
    catch (e) {
      if (e.status !== 409) throw e;
      if (!confirm("The reviewer and the executor would be the same model. A model does not review its own actions, so every action it would review waits for you. Save it anyway?")) return;
      await put({accept_same_model: true});
    }
    toast(`Saved ${name}.`);
    if (S.preset === name) S.presetBody = body;
  } catch (e) { return toast(e.message, true); }
  openPane("settings");
}
async function applyPreset(name) {
  let p;
  try {
    p = await post(`/presets/${encodeURIComponent(name)}/apply`, {});
  } catch (e) { return toast(e.message, true); }
  $("#scope").value = p.scope;
  $("#budUsd").value = p.budget_usd == null ? "" : p.budget_usd;
  S.preset = name; S.presetBody = p; showPreset(); loadModels();
  toast(`New tasks start from ${name}.` + (p.warning ? ` ${p.warning}.` : ""), !!p.warning);
}
async function deletePreset(name) {
  if (!confirm(`Delete the preset ${name}? Tasks that started from it keep the record.`)) return;
  try {
    await api(`/presets/${encodeURIComponent(name)}`, {method: "DELETE"});
  } catch (e) { return toast(e.message, true); }
  if (S.preset === name) dropPreset();
  openPane("settings");
}
async function send(given) {
  const text = (typeof given === "string" ? given : $("#ask").value).trim();
  if (!text) return $("#ask").focus();
  const slash = /^\/\w+$/.test(text);
  if (loading() && !slash) return toast("This has not loaded yet. Send it again in a moment.", true);
  const say = /^\/say\s+([\s\S]+)$/i.exec(text);
  if (say) return sayToRunning(say[1].trim());
  if (slash) {
    const c = SLASH[text.toLowerCase()];
    if (!c) return toast(`No command ${text}. /help lists them; anything else is sent as a request.`, true);
    $("#ask").value = ""; return c[1]();
  }
  if (S.sending) return;
  S.sending = true; $("#composer [type=submit]").disabled = true;
  const typed = $("#ask").value, loose = S.loose;
  let m, conv = S.conv;
  try {
    if (!conv) {
      const c = await post("/conversations", {});
      conv = c.id;
      if (!S.conv && S.loose === loose) { S.conv = conv; S.thread = {conversation: c, items: [], spent: {usd: 0, seconds: 0}}; }
    }
    const usd = $("#budUsd").value;
    m = await post(`/conversations/${conv}/messages`, {text,
      artifact_scope: [$("#scope").value.trim() || "work"], budget_usd: usd === "" ? null : Number(usd), preset: S.preset});
    const now = $("#ask").value;
    if (typeof given !== "string" && now.startsWith(typed)) $("#ask").value = now.slice(typed.length).trimStart();
  } catch (err) { return toast(err.message, true); }
  finally { S.sending = false; $("#composer [type=submit]").disabled = false; }
  if (S.conv === conv) S.run = m.task_id;
  S.lastSide = ""; loadSide();
  await draft(m.task_id);
}
async function draft(taskId) {
  if (S.drafting.has(taskId)) return;
  const show = () => S.conv ? refreshThread(true) : S.loose && refreshLoose();
  S.drafting.add(taskId);
  await show();
  try { await post(`/tasks/${taskId}/plan`); }
  catch (err) { toast(err.message, true); }
  S.drafting.delete(taskId);
  await show(); S.lastSide = ""; loadSide();
}
function showSendBack(taskId) { opened("back-" + taskId, true); $("#why-" + taskId).focus(); }
function sign(taskId, planId) {
  if (S.unsafe) return toast(UNSAFE[S.unsafe], true);
  return once("sign:" + taskId, () => signNow(taskId, planId));
}
async function signNow(taskId, planId) {
  try {
    await post(`/tasks/${taskId}/plan/approve`, {plan_id: planId, edits: []});
    const seal = $("#seal-" + taskId);
    if (seal) { seal.classList.add("signed"); seal.querySelector(".what").textContent = "Signed and pinned to the record"; }
    await start(taskId);
    toast("Signed. It's running.");
    await new Promise(r => setTimeout(r, 650));   // the seal is seen for a moment
    await afterChange(); openStream(taskId);
  } catch (e) { toast(e.message, true); await afterChange(); }
}
function sendBack(taskId, planId) { return once("sign:" + taskId, () => sendBackNow(taskId, planId)); }
async function sendBackNow(taskId, planId) {
  try {
    await post(`/tasks/${taskId}/plan/reject`, {plan_id: planId, comment: $("#why-" + taskId).value});
    toast("Sent back. Draft again when you're ready."); await afterChange();
  } catch (e) { toast(e.message, true); }
}
function decide(id, d, taskId) {
  if (S.unsafe && d === "approve") return toast(UNSAFE[S.unsafe], true);
  if (d === "approve" && !confirmed(id)) return toast("Type the tool's name first.", true);
  return once("ask:" + id, () => decideNow(id, d, taskId));
}
async function decideNow(id, d, taskId) {
  const did = d === "approve" ? "Allowed once." : "Refused.";
  try {
    const r = await post("/approvals/" + id, {decision: d});
    if (r.already_decided) {
      toast(`Already ${{approved: "allowed", denied: "refused"}[r.decision] || "closed"}. Your answer was not used.`, true);
      return await afterChange();
    }
    let started;
    try { started = r.run && await start(r.run); }   // for a delegated task this is the one that waits for it
    catch (e) { toast(`${did} But it did not go on: ${e.message}`, true); return await afterChange(); }
    toast(!r.run ? did : !started && r.run !== taskId ? `${did} The task it belongs to is still busy. If that one pauses, resume it.`
      : d === "approve" ? `${did} It carries on.` : `${did} It carries on without it.`);
    await afterChange(); setTimeout(() => { if (S.conv || S.loose === taskId) openStream(taskId); }, 400);
  } catch (e) { toast(e.message, true); }
}
async function afterChange() {
  S.lastSide = ""; loadSide();
  if (S.conv) return refreshThread();
  if (S.loose) return refreshLoose();
}

async function openTaskOf(taskId) {
  const nav = ++S.nav;
  const t = await api("/tasks/" + taskId).catch(e => { toast(e.message, true); return null; });
  if (!t || nav !== S.nav) return;
  S.run = taskId;
  if (t.conversation_id) { await selectConversation(t.conversation_id, taskId);
    const el = $("#t-" + taskId); if (el) el.scrollIntoView({block: "center"}); return; }
  openTaskAlone(taskId);
}
async function looseItem(taskId) {
  const [t, gates] = await Promise.all([api("/tasks/" + taskId), api("/approvals?task_id=" + taskId)]);
  let plan = null;
  try { const p = await api(`/tasks/${taskId}/plan`); plan = {plan_id: p.plan_id, status: p.status, body: p.plan}; }
  catch (e) { if (e.status !== 404) toast(e.message, true); }
  return {task_id: taskId, goal: t.goal, scope: t.scope, status: t.status, created_at: t.created_at,
          budget: t.budget, spent_usd: t.spent_usd, task_usd: t.task_usd, plan, approvals: gates.pending, answer: t.answer_shown, who: t.who, why: t.why, pr: t.pr, retries: t.retries, damaged: t.damaged};
}
async function openTaskAlone(taskId) {
  const nav = ++S.nav;
  showPage(false); closeStreams();
  if (S.conv || S.loose !== taskId || !S.looseIt) { S.conv = null; S.loose = taskId; clearThread(); }
  const it = await looseItem(taskId).catch(e => {
    toast(e.message, true);
    if (nav === S.nav && !S.looseIt) notLoaded(e.message, `data-action="openTaskAlone" ${args(taskId)}`);
  });
  if (!it || nav !== S.nav) return;
  S.looseIt = it;
  if (TERMINAL(it.status)) markSeen(taskId);
  if (S.focus !== taskId) { S.focus = taskId; S.lastSide = ""; loadSide(); }
  $("#convTitle").textContent = firstLine(it.goal);
  drawItems(renderItem(it)); tellEnds(taskId, [it]);
  S.traceTask = taskId; S.trace = null; loadTrace();
  updateRing(taskId); loadFiles(taskId, "");
  if (it.status === "running") openStream(taskId);
  closeSideOnPhone();
}
async function refreshLoose() {
  const taskId = S.loose, it = await looseItem(taskId).catch(() => null);
  if (!it || S.loose !== taskId) return;
  if (TERMINAL(it.status)) markSeen(taskId);
  const same = JSON.stringify(S.looseIt) === JSON.stringify(it);
  S.looseIt = it;
  $("#convTitle").textContent = firstLine(it.goal);
  if (S.filesTask !== taskId && !filesPage()) loadFiles(taskId, "");
  drawItems(renderItem(it)); tellEnds(taskId, [it]);
  if (!same || S.ringFor !== taskId) updateRing(taskId);
  if (it.status === "running") openStream(taskId);
}
async function openLooseList() {
  const nav = ++S.nav;
  showPage(false); S.conv = null; S.loose = null; clearThread();
  let d;
  try { d = await api("/tasks"); }
  catch (e) { if (nav === S.nav) notLoaded(e.message, 'data-action="openLooseList"'); return toast(e.message, true); }
  if (nav !== S.nav) return;
  const loose = [];
  for (const t of d.tasks.filter(t => !t.conversation_id)) loose.push(`<button class="side-item" data-action="openTaskAlone" ${args(t.task_id)}>
      <span class="t">${esc(firstLine(t.goal))}</span><span class="s">${esc(statusWord(t.status))}, ${ago(t.created_at)}</span></button>`);
  $("#convTitle").textContent = "Tasks started elsewhere";
  $("#items").innerHTML = `<div class="card"><h3>From the CLI, the TUI, schedules and channels</h3>${loose.join("") || '<div class="empty">None.</div>'}</div>`;
  closeSideOnPhone();
}

function closeStreams() { S.streams.clear(); clearTimeout(S.followSoon); if (S.live) S.live.abort(); S.live = null; }
function openStream(taskId) {
  if (S.streams.has(taskId) || S.damaged.has(taskId)) return;
  S.streams.set(taskId, -1);
  S.trails.set(taskId, {tools: [], live: "", waiting: false, step: null});   // the replay rebuilds it
  S.drawn = null;
  const tools = $("#tools-" + taskId); if (tools) tools.innerHTML = "";
  if (S.live) S.live.abort();
  S.live = null;   // from here the old connection can no longer take this task off the list
  clearTimeout(S.followSoon); S.followSoon = setTimeout(follow, 0);
}
async function follow() {   // one connection for every task: a browser allows about six per host, shared by all its tabs
  if (S.live) S.live.abort();
  if (!S.streams.size) { S.live = null; return; }
  const ctl = S.live = new AbortController();
  try {
    const q = [...S.streams].map(([id, seq]) => `task=${encodeURIComponent(id)}:${seq}`).join("&");
    const r = await fetch(`/stream?${q}`, {headers: {"Authorization": "Bearer " + TOKEN}, signal: ctl.signal});
    if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
    const reader = r.body.getReader(), dec = new TextDecoder();
    let buf = "";
    for (;;) {
      const {value, done} = await reader.read();
      if (done || S.live !== ctl) break;
      buf += dec.decode(value, {stream: true});
      let i;
      while ((i = buf.indexOf("\n\n")) >= 0) {
        const block = buf.slice(0, i); buf = buf.slice(i + 2);
        const ev = {};
        for (const line of block.split("\n")) {
          const k = line.indexOf(": "); if (k < 0) continue;
          ev[line.slice(0, k)] = line.slice(k + 2);
        }
        if (!ev.event) continue;
        const [taskId, seq] = ev.id.split(":");
        if (!S.streams.has(taskId)) continue;
        if (ev.event === "stream.end") { S.streams.delete(taskId); continue; }
        if (!ev.event.startsWith("live.")) S.streams.set(taskId, Number(seq));
        onEvent(taskId, ev.event, JSON.parse(ev.data || "{}"));
      }
    }
  } catch (e) { if (S.live === ctl) toast("Live output stopped: " + e.message, true); }
  if (S.live === ctl) { S.live = null; S.streams.clear(); }
}
function trail(taskId) {
  if (!S.trails.has(taskId)) S.trails.set(taskId, {tools: [], live: "", waiting: false, step: null});
  return S.trails.get(taskId);
}
async function loadCalls(taskId) {
  S.callsLoaded.add(taskId);
  let calls;
  try { calls = await api(`/tasks/${taskId}/calls`); } catch { return; }
  const tr = trail(taskId);
  if (tr.tools.length || !calls.length) return;
  tr.tools = calls.map(c => ({key: c.key, tool: c.tool, preview: c.preview, ok: c.ok ?? null, ms: c.ms}));   // null: the run ended and no answer came
  const box = $("#tools-" + taskId);
  if (box) box.innerHTML = tr.tools.map(x => toolCard(x, taskId)).join("");
}
function toolDetail(t) {
  if (!t.open) return "";
  if (!t.detail) return `<div class="tool-detail"><span class="spin"></span></div>`;
  const d = t.detail;
  return `<div class="tool-detail"><div class="note">Arguments</div><pre class="code">${esc(JSON.stringify(d.args, null, 2))}</pre>
    <div class="note">Result${d.taint === "untrusted" ? ", from outside (untrusted)" : ""}${d.truncated ? ", cut at 6,000 characters" : ""}</div>
    <pre class="code">${esc(d.result)}</pre></div>`;
}
async function toggleTool(taskId, key) {
  const tr = trail(taskId), t = tr.tools.find(x => x.key === key);
  if (!t) return;
  t.open = !t.open;
  if (t.open && !t.detail) {
    try { t.detail = await api(`/tasks/${taskId}/call?key=${encodeURIComponent(key)}`); }
    catch (e) { t.open = false; return toast(e.message, true); }
  }
  const box = $("#tools-" + taskId);
  if (!box) return;
  const at = box.contains(document.activeElement) && document.activeElement.dataset.args;
  box.innerHTML = tr.tools.map(x => toolCard(x, taskId)).join("");
  const same = at && [...box.querySelectorAll("button")].find(b => b.dataset.args === at);
  if (same) same.focus({preventScroll: true});
}
function toolCard(t, taskId) {
  const res = t.ok === undefined ? `<span class="spin"></span>` : t.ok === null ? "no answer" : `${t.ok ? "done" : "failed"}, ${t.ms} ms`;
  const open = t.ok != null && t.key && taskId;
  return `<div class="tool ${t.ok === undefined ? "" : t.ok ? "ok" : "bad"}">
    <span class="name">${open ? `<button class="quiet" data-action="toggleTool" ${args(taskId, t.key)} aria-expanded="${!!t.open}">${t.open ? "▾" : "▸"} ${esc(t.tool)}</button>` : esc(t.tool)}</span><span class="pv" title="${esc(t.preview)}">${esc(t.preview)}</span>
    <span class="res">${res}</span>${toolDetail(t)}</div>`;
}
const TO_DRAW = new Map();   // task -> the parts that the next frame draws, however many events come before it
function drawSoon(taskId, part) {
  if (!TO_DRAW.size) requestAnimationFrame(drawNow);
  if (!TO_DRAW.has(taskId)) TO_DRAW.set(taskId, new Set());
  TO_DRAW.get(taskId).add(part);
}
function drawNow() {
  const due = [...TO_DRAW];
  TO_DRAW.clear();
  for (const [taskId, parts] of due) {
    const tr = trail(taskId), tools = parts.has("tools") && $("#tools-" + taskId);
    if (tools) tools.innerHTML = tr.tools.map(x => toolCard(x, taskId)).join("");
    const boxes = parts.has("live") ? [$("#live-" + taskId), taskId === S.traceTask && VIEW !== "normal" && $("#traceLive")] : [];
    for (const box of boxes) if (box) { box.textContent = tr.live; box.scrollTop = box.scrollHeight; }
  }
}
function onEvent(taskId, name, d) {
  if (name === "task.damaged") { S.damaged.set(taskId, d.detail); return redraw(); }
  const tr = trail(taskId), pre = $("#pre-" + taskId);
  if (name === "live.waiting") { tr.waiting = true; if (pre) pre.hidden = false; }
  else if (name === "live.tool_output") {
    tr.live = (tr.live + (d.text || "")).slice(-6000);
    drawSoon(taskId, "live");
  } else if (name === "live.token") {
    tr.waiting = false; if (pre) pre.hidden = true;
    tr.live = (tr.live + (d.text || "")).slice(-6000);
    drawSoon(taskId, "live");
  } else if (name === "live.step") {
    tr.waiting = false; if (pre) pre.hidden = true;
    tr.step = d.step + 1;
    const s = $("#steps-" + taskId); if (s) s.textContent = `step ${tr.step}`;
    updateRing(taskId);
  } else if (name === "tool.called") {
    tr.tools.push({key: d.key || "", tool: d.tool, preview: d.preview || ""});
    tr.live = "";
    drawSoon(taskId, "live"); drawSoon(taskId, "tools");
  } else if (name === "tool.returned") {
    const t = [...tr.tools].reverse().find(x => x.key === (d.key || "") && x.ok == null);
    if (t) { t.ok = !!d.ok; t.ms = d.wall_ms; drawSoon(taskId, "tools"); }
  } else if (name === "delegation.opened") {
    tr.tools.push({key: "", tool: "delegated", preview: d.child_task_id || d.goal || "a sub-task", ok: true, ms: 0});
    drawSoon(taskId, "tools");
  } else if (name === "task.status" && TERMINAL(d.status || "")) {
    for (const t of tr.tools) if (t.ok === undefined) t.ok = null;
    drawSoon(taskId, "tools");
    setTimeout(afterChange, 300);
  } else if (name === "task.status" || name === "budget.updated") {
    clearTimeout(onEvent._t); onEvent._t = setTimeout(afterChange, 1500);
  }
  if (taskId !== S.traceTask || VIEW === "normal") return;
  if (name.startsWith("tool.") || name === "live.step" || name === "task.status") {
    clearTimeout(S.traceT); S.traceT = setTimeout(loadTrace, 400);
  }
}

// ------------------------------------------------------------ views and the trace pane
const VIEWS = {
  normal: {name: "Normal", hint: "Answers and plans only"},
  thinking: {name: "Thinking", hint: "What the model said it was thinking"},
  verbose: {name: "Verbose", hint: "Every step, tool call, edit and check"},
  graph: {name: "Graph", hint: "Every step, drawn as a graph"},
};
let VIEW = "normal";
try { const v = localStorage.getItem("bucephalus-view"); if (VIEWS[v]) VIEW = v; } catch { /* per-viewer only */ }
function setView(v) {
  VIEW = VIEWS[v] ? v : "normal";
  try { localStorage.setItem("bucephalus-view", VIEW); } catch { /* per-viewer only */ }
  $("#app").classList.toggle("trace-on", VIEW !== "normal");
  $$(".views [data-view]").forEach(b => { const on = b.dataset.view === VIEW; b.setAttribute("aria-checked", String(on)); b.tabIndex = on ? 0 : -1; });
  $("#traceTitle").textContent = VIEWS[VIEW].name;
  if (VIEW === "thinking") $("#traceDetail").hidden = true;
  if (VIEW !== "normal") loadTrace();
}
function closeTrace() { setView("normal"); }
function clearTrace() { S.traceTask = null; S.trace = null; S.traceSel = null; $("#traceDetail").hidden = true; renderTrace(); }
$(".views").addEventListener("keydown", e => {
  const keys = Object.keys(VIEWS), d = {ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1}[e.key];
  if (!d) return;
  e.preventDefault(); setView(keys[(keys.indexOf(VIEW) + d + keys.length) % keys.length]);
  $(`.views [data-view="${VIEW}"]`).focus();
});
$(".views").addEventListener("click", e => { const b = e.target.closest("[data-view]"); if (b) setView(b.dataset.view); });
function traceTask(taskId) {
  S.traceTask = taskId;
  if (VIEW === "normal") setView("verbose"); else loadTrace();
}
function syncTrace(items) {
  if (!S.traceTask || !items.some(x => x.task_id === S.traceTask)) S.traceTask = items.length ? items[items.length - 1].task_id : null;
  const it = items.find(x => x.task_id === S.traceTask);
  if (VIEW !== "normal" && (!S.trace || S.trace.task !== S.traceTask || (it && S.trace.status !== it.status))) loadTrace();
}
const EDIT_TOOLS = new Set(["write_file", "edit_file", "edit_lines", "apply_patch"]);
const HOLDS = {"read_first.held": "held: read before answering", "edit_first.held": "held: change a file first",
  "compute_first.held": "held: compute it with a script", "pages.unread_held": "held: pages left unread",
  "verify.continued": "held: run a check first", "stuck.warned": "warned: repeating itself",
  "stuck.detected": "stopped: repeating itself", "hook.stop_blocked": "held by a stop hook", "hook.denied": "refused by a hook",
  "tool.not_exposed": "asked for a tool it does not have", "evaluator.returned": "sent back by the evaluator"};
function traceNodes(evs) {
  const out = [], calls = new Map();
  let step = null;
  for (const {type, data: d} of evs) {
    if (type === "model.called") {
      if (d.purpose && d.purpose !== "step") continue;
      step = {lane: "model", kind: "step", step: d.step, label: `step ${(d.step || 0) + 1}`, tin: d.est_input_tokens || 0,
              tout: null, thought: "", carry: ""};
      out.push(step);
    } else if (type === "model.returned") { if (step && step.tout === null) step.tout = d.output_tokens; }
    else if (type === "model.thought") { if (step) { step.thought = d.thought || ""; step.carry = d.carry || ""; } }
    else if (type === "tool.intent") {
      const n = {lane: "tool", kind: EDIT_TOOLS.has(d.tool) ? "edit" : "tool", label: d.tool, text: d.preview || "", key: d.key};
      calls.set(d.key, n); out.push(n);
    } else if (type === "tool.receipt") { const n = calls.get(d.key); if (n) { n.ok = !!d.ok; n.ms = d.wall_ms; } }
    else if (type === "review.requested")
      out.push({lane: "tool", kind: EDIT_TOOLS.has(d.tool) ? "edit" : "tool", label: d.tool, text: "held for the reviewer"});
    else if (type === "review.decided")
      out.push({lane: "check", kind: "check", label: `reviewer: ${d.verdict}`, ok: d.verdict === "approve",
                text: d.rationale || ""});
    else if (type === "verify.passed" || type === "verify.failed")
      out.push({lane: "check", kind: "check", label: d.verifier || "check", ok: type === "verify.passed", text: d.detail || "",
                score: d.score});
    else if (type === "checkpoint.skipped") {
      if (d.step != null) out.push({lane: "check", kind: "hold", label: "files not saved: this step cannot be undone", text: d.why || ""});
    } else if (HOLDS[type]) out.push({lane: "check", kind: "hold", label: HOLDS[type], text: ""});
    else if (type === "human.message_delivered") out.push({lane: "model", kind: "human", label: "your message", text: d.text || ""});
    else if (type === "human.approved" || type === "human.denied")
      out.push({lane: "check", kind: "human", label: type === "human.approved" ? "you allowed it" : "you refused it", text: d.tool || ""});
    else if (type === "delegation.opened") out.push({lane: "tool", kind: "tool", label: "delegated", text: d.goal || d.child_task_id || ""});
    else if (type === "task.status_changed" && TERMINAL(d.status || "pending"))
      out.push({lane: "end", kind: "end", label: statusWord(d.status === "failed" && d.reason ? d.reason : d.status),
                ok: String(d.status).startsWith("done"), text: ""});
  }
  if (out.some(n => n.kind === "end")) for (const n of out) if ((n.kind === "tool" || n.kind === "edit") && n.ok === undefined) n.skipped = true;
  return out;
}
async function loadTrace() {
  const id = S.traceTask;
  if (VIEW === "normal" || !id) return renderTrace();
  try {
    const evs = await api(`/tasks/${id}/trace`);
    const st = [...evs].reverse().find(e => e.type === "task.status_changed");
    const status = st ? st.data.status : "pending";
    const diffs = (VIEW === "verbose" || VIEW === "graph") && TERMINAL(status) ? await api(`/tasks/${id}/diff`).catch(() => []) : [];
    if (id !== S.traceTask) return;
    if (!S.trace || S.trace.task !== id) { S.traceSel = null; $("#traceDetail").hidden = true; }
    S.trace = {task: id, status, nodes: traceNodes(evs), diffs};
  } catch (e) { S.trace = {task: id, status: null, error: e.message, nodes: []}; }
  renderTrace();
}
function renderTrace() {
  const body = $("#traceBody"), t = S.trace;
  $("#traceTask").textContent = S.traceTask ? firstLine(goalOf(S.traceTask)) : "";
  if (VIEW !== "graph" || !S.traceTask || !t || t.task !== S.traceTask || t.error || !t.nodes.length) dropForceView();
  if (VIEW === "normal") return;
  if (!S.traceTask) { body.innerHTML = `<p class="note">Pick a task. Its steps show here while it works.</p>`; return; }
  if (!t || t.task !== S.traceTask) { body.innerHTML = `<p class="note"><span class="spin"></span> Loading</p>`; return; }
  if (t.error) { body.innerHTML = `<p class="caveat">${esc(t.error)}</p>`; return; }
  if (!t.nodes.length) { body.innerHTML = `<p class="note">Nothing has run yet. Steps show here once the plan is signed.</p>`; return; }
  if (VIEW === "graph") return forceView(t);
  dropForceView();
  body.innerHTML = VIEW === "thinking" ? thinkingView(t) : verboseView(t);
}
const tokens = n => `${ktok(n.tin)} in${n.tout == null ? "" : `, ${n.tout} out`}`;
function rowResult(n) {
  if (n.kind === "step") return tokens(n);
  if (n.kind === "end") return "";
  if (n.skipped) return "not run";
  if (n.ok === undefined) return n.kind === "tool" || n.kind === "edit" ? `<span class="spin"></span>` : "";
  if (n.kind === "check") return n.ok ? "passed" : `failed${n.score != null ? `, ${Number(n.score).toFixed(2)}` : ""}`;
  return `${n.ok ? "done" : "failed"}${n.ms != null ? `, ${n.ms} ms` : ""}`;
}
function thinkingView(t) {
  const steps = t.nodes.filter(n => n.kind === "step"), said = steps.filter(s => s.thought || s.carry);
  const live = TERMINAL(t.status) ? "" : `<span class="lbl">Writing now</span><pre class="tr-live" id="traceLive">${esc(trail(t.task).live)}</pre>`;
  if (!said.length) return `<p class="note">${steps.length} ${steps.length === 1 ? "step" : "steps"}, none with stated reasoning.
    This model is not asked for it (<code>backend.reasoning_field</code> is off). Verbose shows what it did.</p>${live}`;
  return said.map(s => `<section class="tr-think"><h4>Step ${s.step + 1}</h4>${s.thought ? `<p>${esc(s.thought)}</p>` : ""}
    ${s.carry ? `<p class="carry"><span class="lbl">Carried forward</span>${esc(s.carry)}</p>` : ""}</section>`).join("") + live;
}
const KIND = {step: "step", tool: "tool", edit: "edit", check: "check", hold: "hold", human: "you", end: "end"};
function verboseView(t) {
  const diffs = new Map((t.diffs || []).filter(d => d.diff).map(d => [d.step, d]));
  const out = [];
  let cur = null;
  const flush = () => {
    const d = cur != null && diffs.get(cur);
    if (d) out.push(`<details class="tr-diff"><summary>Changes in step ${cur + 1}: ${esc((d.files || []).join(", ") || "files")}</summary>
      <pre class="code">${esc(d.diff)}</pre></details>`);
  };
  t.nodes.forEach((n, i) => {
    if (n.kind === "step" || n.kind === "end") { flush(); cur = n.kind === "step" ? n.step : null; }
    out.push(`<button type="button" class="tr-row k-${n.kind}${n.ok === false ? " bad" : n.ok ? " ok" : ""}${S.traceSel === i ? " sel" : ""}"
      data-action="traceNode" ${args(i)}><span class="k">${KIND[n.kind]}</span><span class="v">${esc(n.label)}${n.text
      ? ` <span class="pv">${esc(n.text)}</span>` : ""}</span><span class="r">${rowResult(n)}</span></button>`);
    if (n.kind === "step") for (const [k, v] of [["thought", n.thought], ["carry", n.carry]])
      if (v) out.push(`<div class="tr-row k-thought"><span class="k">${k}</span><span class="v">${esc(v)}</span><span class="r"></span></div>`);
  });
  flush();
  return out.join("");
}
const MAX_GRAPH_NODES = 5000;
const GRAPH_LABEL_LIMIT = 1500;
const cut = (s, n) => { const x = String(s || "").replace(/\s+/g, " "); return x.length > n ? x.slice(0, n - 1) + "…" : x; };
function graphData(t) {
  let nodes = t.nodes.map((n, i) => ({id: "n" + i, i, kind: n.kind, ok: n.ok, text: n.label}));
  const links = [];
  let prevStep = null, step = null;
  nodes.forEach(n => {
    if (n.kind === "step") { if (prevStep) links.push({source: prevStep, target: n.id, chain: true}); prevStep = step = n.id; }
    else if (step) links.push({source: step, target: n.id});
    else if (prevStep === null && nodes[0] !== n) links.push({source: nodes[0].id, target: n.id});
  });
  const files = new Map(), stepAt = new Map();
  t.nodes.forEach((n, i) => { if (n.kind === "step" && !stepAt.has(n.step)) stepAt.set(n.step, i); });
  for (const d of t.diffs || []) for (const f of d.files || []) {
    const id = "f:" + f, from = stepAt.has(d.step) ? stepAt.get(d.step) : -1;
    if (!files.has(id)) files.set(id, {id, kind: "file", text: f.split("/").pop(), path: f});
    if (from >= 0) links.push({source: "n" + from, target: id});
  }
  nodes = nodes.concat([...files.values()]);
  layOut(nodes, links);
  let capped = 0;
  if (nodes.length > MAX_GRAPH_NODES) {
    capped = nodes.length - MAX_GRAPH_NODES;
    nodes = nodes.slice(-MAX_GRAPH_NODES);
  }
  const keep = new Set(nodes.map(n => n.id));
  return {nodes, links: links.filter(l => keep.has(l.source) && keep.has(l.target)), capped};
}
const ROW = 36, SIDE = 70, FILE_X = 110;
const SPINE = new Set(["step", "end"]);
function layOut(nodes, links) {
  const byId = new Map(nodes.map(n => [n.id, n]));
  let row = -1;
  for (const n of nodes) {
    if (n.kind === "file") continue;
    if (SPINE.has(n.kind)) { row += 1; n.fx = 0; n.fy = row * ROW; n.tx = 0; n.ty = n.fy; continue; }
    n.tx = -SIDE; n.ty = Math.max(row, 0) * ROW;
  }
  const into = new Map();
  for (const l of links) if (!into.has(l.target)) into.set(l.target, [l.source]); else into.get(l.target).push(l.source);
  for (const f of nodes.filter(n => n.kind === "file")) {
    const ys = (into.get(f.id) || []).map(id => byId.get(id)).filter(Boolean).map(n => n.ty);
    f.tx = FILE_X; f.ty = ys.length ? ys.reduce((a, b) => a + b, 0) / ys.length : 0;
  }
}
function fitGraph() {
  const fg = S.fg;
  if (!fg) return;
  fg.zoomToFit(0, 32);
  const right = fg.graphData().nodes.filter(n => n.kind === "file" || SPINE.has(n.kind)).map(n => cut(n.text, 28).length);
  const px = Math.max(0, ...right) * 7 + 8, w = fg.width(), z = fg.zoom() * Math.max(.5, (w - px) / w), c = fg.centerAt();
  fg.zoom(z, 0);
  fg.centerAt(c.x + px / 2 / z, c.y, 0);
}
function toTargets(k) {
  let nodes = [];
  const force = a => {
    for (const n of nodes) if (n.fx === undefined && n.tx !== undefined) {
      n.vx += (n.tx - n.x) * k * a;
      n.vy += (n.ty - n.y) * k * (n.kind === "file" ? .5 : 1) * a;
    }
  };
  force.initialize = ns => { nodes = ns; };
  return force;
}
function cssVar(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
function fade(hex, a) {
  const m = /^#?([0-9a-f]{6})$/i.exec(hex);
  if (!m) return hex;
  const v = parseInt(m[1], 16);
  return `rgba(${v >> 16},${(v >> 8) & 255},${v & 255},${a})`;
}
const GRAPH_COLOR = {step: "--text", tool: "--dim", edit: "--accent", check: "--done", hold: "--needs", human: "--accent",
                     end: "--text", file: "--accent"};
const GRAPH_KEYS = `    <ul class="fg-keys">
      <li><span class="lg lg-step"></span>Large dot: a step, one model call</li>
      <li><span class="lg lg-tool"></span>Grey dot: a tool call that reads or runs</li>
      <li><span class="lg lg-edit"></span>Ring: a tool call that changes a file</li>
      <li><span class="lg lg-check"></span>Hollow pale ring: a check by a verifier or the reviewer</li>
      <li><span class="lg lg-hold"></span>Dashed ring: a hold, where the harness stopped or warned the model</li>
      <li><span class="lg lg-human"></span>Diamond: you, a message or an allow or refuse</li>
      <li><span class="lg lg-end"></span>Last large dot: how the task finished</li>
      <li><span class="lg lg-file"></span>Square: a file the task changed</li>
      <li><span class="lg lg-bad"></span>Solid dot in full ink: it failed</li>
    </ul>`;
const HELP_ICON = `<svg class="q" viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false">
    <circle cx="8" cy="8" r="7"/><path d="M6 6.2a2 2 0 1 1 2.9 1.8c-.6.3-.9.7-.9 1.3v.5"/><circle class="dot" cx="8" cy="11.9" r=".7"/></svg>`;
const GRAPH_HELP = `<summary aria-label="How this graph is laid out" title="How this graph is laid out">
  ${HELP_ICON}
  </summary>
  <div class="fg-legend">
    <h4>How it is laid out</h4>
    <ul>
      <li>The spine runs down the middle: one dot per model step, in the order they ran, joined by arrows, ending in how the task finished.</li>
      <li>What a step did sits to its left, level with it: the tools it called, the checks that ran, anything that held it back.</li>
      <li>Files it changed sit in a column on the right, level with the average of the steps that changed them, joined to each of those steps. Files appear once the task has finished.</li>
      <li>A bigger dot has more lines. Drag moves a dot, scroll zooms, hover lights its neighbours, click opens its detail.</li>
    </ul>
    <h4>What each dot is</h4>
    ${GRAPH_KEYS}
  </div>`;
function loadForceGraph() {
  if (!S.fgLib) S.fgLib = new Promise((ok, fail) => {
    const el = document.createElement("script");
    el.src = "/force-graph.min.js";
    el.onload = ok;
    el.onerror = () => { S.fgLib = null; el.remove(); fail(new Error("the graph library did not load")); };
    document.head.appendChild(el);
  });
  return S.fgLib;
}
function paintDot(ctx, n, r, c, ground) {
  ctx.beginPath();
  if (n.kind === "file" || n.kind === "session") ctx.rect(n.x - r, n.y - r, 2 * r, 2 * r);
  else if (n.kind === "human" || n.kind === "root") {
    ctx.moveTo(n.x, n.y - r * 1.3); ctx.lineTo(n.x + r * 1.3, n.y); ctx.lineTo(n.x, n.y + r * 1.3); ctx.lineTo(n.x - r * 1.3, n.y);
    ctx.closePath();
  } else ctx.arc(n.x, n.y, r, 0, 2 * Math.PI);
  if (n.kind === "edit" || n.kind === "hold") {
    ctx.fillStyle = ground; ctx.fill(); ctx.lineWidth = 1.6; ctx.strokeStyle = c;
    if (n.kind === "hold") ctx.setLineDash([2, 2]);
    ctx.stroke(); ctx.setLineDash([]);
  } else { ctx.fillStyle = c; ctx.fill(); }
}
const MAP_COL = 460, MAP_RAIL = -150, MAP_LOD = .45, MAP_FILES = 1.2, MAP_GAP = 16;
const MAP_LIVE = new Set(["pending", "running", "paused"]);
function mapLayout(data, details) {
  const nodes = [], links = [], blocks = [], byTask = new Map(data.tasks.map(t => [t.id, t]));
  const cols = data.conversations.map(c => ({id: c.id, title: c.title || "Conversation", tasks: c.tasks.filter(id => byTask.has(id))}));
  const loose = data.tasks.filter(t => !t.conversation_id).map(t => t.id);
  if (loose.length) cols.push({id: "", title: "Tasks outside a conversation", tasks: loose});
  cols.forEach((col, c) => {
    const cx = c * MAP_COL, sid = "s:" + col.id;
    nodes.push({id: sid, kind: "session", text: col.title, fx: cx + MAP_RAIL, fy: 0, col: c, conv: col.id});
    links.push({source: "root", target: sid, kind: "tree"});
    let y = 2 * ROW, prev = sid;
    for (const tid of col.tasks) {
      const t = byTask.get(tid), id = "t:" + tid, det = details.get(tid);
      nodes.push({id, kind: "task", text: t.goal, status: t.status, task: tid, fx: cx + MAP_RAIL, fy: y, col: c, conv: col.id});
      links.push({source: prev, target: id, kind: "tree"});
      prev = id;
      let rows = Math.max(1, (t.steps || 0) + (MAP_LIVE.has(t.status) ? 0 : 1));
      if (det) {
        const g = graphData({nodes: det.nodes, diffs: det.diffs || []}), seen = new Map(), files = [];
        for (const n of g.nodes) {
          const base = {...n, id: tid + ":" + n.id, detail: true, task: tid, col: c, tx: undefined, ty: undefined};
          if (n.kind === "file") { files.push([n.ty, base]); continue; }
          const side = n.fx === undefined, k = n.ty + (side ? "" : "s"), j = seen.get(k) || 0;
          seen.set(k, j + 1);
          rows = Math.max(rows, n.ty / ROW + 1);
          nodes.push({...base, fx: cx + (side ? n.tx - j * MAP_GAP : n.fx), fy: y + ROW + (side ? n.ty : n.fy)});
        }
        let last = -Infinity;
        for (const [ty, n] of files.sort((p, q) => p[0] - q[0])) {
          last = Math.max(ty, last + MAP_GAP);
          rows = Math.max(rows, last / ROW + 1);
          nodes.push({...n, fx: cx + FILE_X, fy: y + ROW + last});
        }
        for (const l of g.links) links.push({...l, source: tid + ":" + l.source, target: tid + ":" + l.target});
        if (g.nodes.length) links.push({source: id, target: tid + ":" + g.nodes[0].id});
      }
      blocks.push({task: tid, x0: cx + MAP_RAIL - 20, x1: cx + FILE_X + 220, y0: y, y1: y + ROW * (rows + 1)});
      y += ROW * (rows + 3);
    }
  });
  const xs = nodes.filter(n => n.kind === "session").map(n => n.fx);
  nodes.unshift({id: "root", kind: "root", text: "Everything", fx: xs.length ? (Math.min(...xs) + Math.max(...xs)) / 2 : 0, fy: -3 * ROW});
  for (const t of data.tasks) if (t.parent_id && byTask.has(t.parent_id))
    links.push({source: "t:" + t.parent_id, target: "t:" + t.id, kind: "delegated"});
  for (const c of data.conversations) if (c.branch_after && byTask.has(c.branch_after))
    links.push({source: "t:" + c.branch_after, target: "s:" + c.id, kind: "branch"});
  return {nodes, links, blocks};
}
function mapVisible(blocks, v) {
  return blocks.filter(b => b.x1 >= v.x0 && b.x0 <= v.x1 && b.y1 >= v.y0 && b.y0 <= v.y1).map(b => b.task);
}
function mapEvict(details, inView, cap) {
  let total = 0;
  for (const d of details.values()) total += d.nodes.length;
  const gone = [];
  for (const [id, d] of [...details].filter(([id]) => !inView.has(id)).sort((p, q) => p[1].seen - q[1].seen)) {
    if (total <= cap) break;
    total -= d.nodes.length; details.delete(id); gone.push(id);
  }
  return gone;
}
function mapStep(nodes, from, key, detail) {
  const cur = nodes.find(n => n.id === from);
  if (!cur || key === "Home") return "root";
  const pool = nodes.filter(n => n.kind !== "root" && (detail || !n.detail));
  const colOf = c => pool.filter(n => n.col === c).sort((p, q) => p.fy - q.fy || p.fx - q.fx);
  if (cur.kind === "root") {
    const first = colOf(Math.min(...pool.map(n => n.col)))[0];
    return key === "ArrowDown" && first ? first.id : "root";
  }
  const col = colOf(cur.col), i = col.indexOf(cur);
  if (key === "ArrowDown") return (col[i + 1] || cur).id;
  if (key === "ArrowUp") return i > 0 ? col[i - 1].id : "root";
  const next = colOf(cur.col + (key === "ArrowRight" ? 1 : -1));
  if (!next.length) return cur.id;
  return next.reduce((b, n) => Math.abs(n.fy - cur.fy) < Math.abs(b.fy - cur.fy) ? n : b).id;
}
const MAP_HELP = `<summary aria-label="How this map is laid out" title="How this map is laid out">
  ${HELP_ICON}
  </summary>
  <div class="fg-legend">
    <h4>How it is laid out</h4>
    <ul>
      <li>Zoomed out it is a tree. The top diamond is everything; each square below it is a conversation, and that
        conversation's tasks hang down its rail in the order you asked them. Tasks started outside a conversation share
        the last column.</li>
      <li>A dashed line joins a task to one it delegated. A dotted line joins an exchange to a conversation that
        branched from it.</li>
      <li>Click a task and choose Cut here to move what follows it into a new branch. Click a conversation and choose
        Merge to fold it into another; the next conversation you click receives it.</li>
      <li>Scroll or pinch to zoom. Closer in, each task opens into its steps, laid out as in a task's own graph: the spine of
        steps, with what each step did to its left.</li>
      <li>Click a conversation or a task to zoom to it; click a step or a call to see what it was. Drag the background
        to move around.</li>
      <li>Steps load only for the tasks on screen once you zoom in, and the files a finished task changed load when you
        zoom in further. It refreshes every 15 seconds while the page is open.</li>
      <li>By keyboard: Tab into the graph, arrow keys move between dots, Enter zooms in or opens, Escape shows
        everything, Home goes to the top.</li>
    </ul>
    <h4>The tree</h4>
    <ul class="fg-keys">
      <li><span class="lg lg-root"></span>Diamond at the top: everything shown</li>
      <li><span class="lg lg-session"></span>Square: a conversation</li>
      <li><span class="lg lg-task"></span>Dot on the rail: a task. Full ink: failed, stopped or running; pale: done; grey: waiting</li>
    </ul>
    <h4>Inside a task</h4>
    ${GRAPH_KEYS}
  </div>`;
const TASK_COLOR = {done: "--done", failed: "--needs", halted: "--needs", running: "--accent"};
async function mapOutline() {
  const d = await api("/graph/overview");
  S.mapOutline = d;
  const note = $("#mapNote");
  if (note) note.textContent = `${d.tasks.length} ${d.tasks.length === 1 ? "task" : "tasks"}${d.truncated ? ", the newest only" : ""}. `
    + "Scroll or pinch to zoom, drag the background to move, click a dot, or Tab in and use the arrow keys.";
  return d;
}
function mapRender() {
  if (!S.map || !S.mapOutline) return;
  const L = mapLayout(S.mapOutline, S.mapDetail);
  S.mapBlocks = L.blocks;
  S.map.graphData({nodes: L.nodes, links: L.links});
}
async function mapPool(jobs, n) {
  const run = async () => { while (jobs.length) await jobs.shift()(); };
  await Promise.all(Array.from({length: n}, run));
}
async function mapFetchTrace(id, seen) {
  const evs = await api(`/tasks/${encodeURIComponent(id)}/trace`).catch(() => null);
  if (evs) S.mapDetail.set(id, {nodes: traceNodes(evs), seen});
}
async function mapFetchDiff(id) {
  const r = await api(`/tasks/${encodeURIComponent(id)}/diff`).catch(() => []);
  const d = S.mapDetail.get(id);
  if (d) d.diffs = r.map(x => ({step: x.step, files: x.files || []}));
}
async function mapLoadVisible() {
  const fg = S.map;
  if (!fg || !S.mapReady || (S.mapZoom || 0) < MAP_LOD) return;
  if (S.mapBusy) { S.mapAgain = true; return; }
  S.mapBusy = true;
  try {
    const a = fg.screen2GraphCoords(0, 0), b = fg.screen2GraphCoords(fg.width(), fg.height());
    const inView = mapVisible(S.mapBlocks || [], {x0: a.x, y0: a.y, x1: b.x, y1: b.y}), seen = ++S.mapTick;
    const status = new Map(S.mapOutline.tasks.map(t => [t.id, t.status]));
    for (const id of inView) { const d = S.mapDetail.get(id); if (d) d.seen = seen; }
    const jobs = inView.filter(id => !S.mapDetail.has(id)).slice(0, 24).map(id => () => mapFetchTrace(id, seen));
    if (S.mapZoom >= MAP_FILES) for (const id of inView) {
      const d = S.mapDetail.get(id);
      if (d && !d.diffs && !MAP_LIVE.has(status.get(id))) jobs.push(() => mapFetchDiff(id));
    }
    if (!jobs.length) return;
    await mapPool(jobs, 4);
    mapEvict(S.mapDetail, new Set(inView), MAX_GRAPH_NODES);
    mapRender();
  } finally {
    S.mapBusy = false;
    if (S.mapAgain) { S.mapAgain = false; mapLoadVisible(); }
  }
}
async function mapRefresh() {
  if (document.hidden || S.pane !== "map" || !S.map) return;
  const was = JSON.stringify(S.mapOutline), before = new Map((S.mapOutline.tasks || []).map(t => [t.id, t.status + t.steps]));
  try { await mapOutline(); } catch { return; }
  if (JSON.stringify(S.mapOutline) === was) return;
  for (const t of S.mapOutline.tasks) if (before.get(t.id) !== t.status + t.steps) S.mapDetail.delete(t.id);
  mapRender();
  mapLoadVisible();
}
function mapSay(n) {
  if (n.kind === "root") return "Everything";
  if (n.kind === "session") return `Conversation: ${n.text}`;
  if (n.kind === "task") return `Task: ${n.text}, ${statusWord(n.status)}`;
  return `${KIND[n.kind] || n.kind}: ${n.text}${n.ok === false ? ", failed" : ""}`;
}
function mapKey(e) {
  if (!S.map) return;
  const nodes = S.map.graphData().nodes, cur = nodes.find(n => n.id === S.mapFocus);
  if ((e.key === "Enter" || e.key === " ") && cur) { e.preventDefault(); mapClick(cur); return; }
  if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); mapFit(400); return; }
  if (!["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home"].includes(e.key)) return;
  e.preventDefault();
  S.mapFocus = mapStep(nodes, S.mapFocus, e.key, (S.mapZoom || 0) >= MAP_LOD);
  const n = nodes.find(m => m.id === S.mapFocus);
  if (!n) return;
  S.map.centerAt(n.x ?? n.fx, n.y ?? n.fy, 250);
  $("#mapLive").textContent = mapSay(n);
}
async function drawMap() {
  const host = $("#mapHost");
  if (!host) return;
  const left = () => $("#mapHost") !== host || $("#control").hidden;
  try { await loadForceGraph(); } catch (e) { host.textContent = e.message; return; }
  if (left()) return;
  dropMap();
  S.mapDetail = new Map(); S.mapTick = 0; S.mapFocus = null; S.mapZoom = 0; S.mapReady = false;
  try { await mapOutline(); } catch (e) { host.textContent = e.message; return; }
  if (left()) return;
  if (!S.mapOutline.tasks.length) { host.textContent = "No tasks yet. Each task you run appears here, under its conversation."; return; }
  const pal = Object.fromEntries(Object.entries(GRAPH_COLOR).map(([k, v]) => [k, cssVar(v)]));
  const tcol = st => cssVar(TASK_COLOR[st] || "--dim"), bad = cssVar("--needs"), ground = cssVar("--ground");
  const ink = cssVar("--text"), mono = cssVar("--mono") || "monospace", treeC = fade(cssVar("--dim"), .7), linkC = fade(cssVar("--dim"), .35);
  let hover = null, near = new Set();
  const lod = () => (S.mapZoom || 0) >= MAP_LOD;
  S.map = new ForceGraph(host)
    .width(host.clientWidth || 320).height(Math.max(360, innerHeight - host.getBoundingClientRect().top - 72))
    .backgroundColor("rgba(0,0,0,0)").nodeLabel(() => "").linkLabel(() => "")
    .enableNodeDrag(false).cooldownTicks(0)
    .nodeVisibility(n => !n.detail || lod())
    .linkVisibility(l => lod() || !(l.source.detail || l.target.detail))
    .linkColor(l => hover ? (near.has(l) ? ink : "rgba(0,0,0,0)") : l.kind ? treeC : linkC)
    .linkWidth(l => l.kind === "tree" ? 1.4 : 0.8)
    .linkLineDash(l => l.kind === "delegated" ? [4, 3] : l.kind === "branch" ? [1, 3] : null)
    .linkCurvature(l => l.kind === "delegated" ? -.3 : l.kind === "branch" ? .25 : 0)
    .onZoom(z => { S.mapZoom = z.k; })
    .onZoomEnd(() => mapLoadVisible())
    .nodeCanvasObject((n, ctx, scale) => {
      const r = n.kind === "root" ? 9 : n.kind === "session" ? 7 : n.kind === "task" ? 6 : n.kind === "step" || n.kind === "end" ? 5 : 3.5;
      const rr = n.detail ? r : r / Math.min(1, Math.max(scale, .08)) * .5 + r * .5;
      ctx.globalAlpha = !hover || n === hover || near.has(n) ? 1 : .15;
      paintDot(ctx, n, rr, n.kind === "task" ? tcol(n.status) : n.kind === "root" || n.kind === "session" ? ink
        : n.ok === false ? bad : pal[n.kind] || pal.tool, ground);
      if (n.id === S.mapFocus) {
        ctx.beginPath(); ctx.arc(n.x, n.y, rr + 4 / scale, 0, 2 * Math.PI);
        ctx.lineWidth = 2 / scale; ctx.strokeStyle = ink; ctx.stroke();
      }
      const show = n === hover || near.has(n) || n.id === S.mapFocus || n.kind === "root" || n.kind === "session"
        || (n.kind === "task" && scale > .12) || (n.detail && (scale > 2.2 || (scale > .8 && (SPINE.has(n.kind) || n.kind === "file"))));
      if (show) {
        const left = n.detail && !SPINE.has(n.kind) && n.kind !== "file";
        ctx.font = `${(n.detail ? 11 : 12) / scale}px ${mono}`;
        ctx.fillStyle = ink; ctx.textAlign = left ? "right" : "left"; ctx.textBaseline = "middle";
        const room = n.detail ? 28 : n.kind === "root" ? 40 : Math.floor(MAP_COL * .8 * scale / 7.5);
        if (room >= 4 || n === hover || n.id === S.mapFocus) ctx.fillText(cut(n.text, room >= 4 ? room : 24), n.x + (left ? -1 : 1) * (rr + 4 / scale), n.y);
      }
      ctx.globalAlpha = 1;
    })
    .nodePointerAreaPaint((n, color, ctx, scale) => {
      ctx.fillStyle = color; ctx.beginPath(); ctx.arc(n.x, n.y, Math.max(8, 8 / scale), 0, 2 * Math.PI); ctx.fill();
    })
    .onNodeHover(n => {
      hover = n || null; near = new Set();
      if (n) for (const l of S.map.graphData().links) if (l.source === n || l.target === n) near.add(l).add(l.source).add(l.target);
      host.classList.toggle("fg-pointing", !!n);
    })
    .onNodeClick(n => mapClick(n));
  mapRender();
  host.addEventListener("keydown", mapKey);
  S.mapResize = new ResizeObserver(() => S.map && S.map.width(host.clientWidth || 320));
  S.mapResize.observe(host);
  S.mapTimer = setInterval(mapRefresh, 15000);
  mapFit(0);
  S.mapReady = true;
}
function mapFit(ms, keep = () => true) {
  const ns = S.map.graphData().nodes.filter(n => !n.detail && keep(n));
  if (!ns.length) return;
  const xs = ns.map(n => n.fx), ys = ns.map(n => n.fy), pad = 60;
  const x0 = Math.min(...xs) - pad, x1 = Math.max(...xs) + MAP_COL * .6, y0 = Math.min(...ys) - pad, y1 = Math.max(...ys) + pad;
  const k = Math.min(S.map.width() / (x1 - x0), S.map.height() / (y1 - y0));
  S.map.centerAt((x0 + x1) / 2, (y0 + y1) / 2, ms);
  S.map.zoom(k, ms);
}
function mapClick(n) {
  const box = $("#mapInfo");
  S.mapFocus = n.id;
  if (n.kind === "root") return mapFit(400);
  if (n.kind === "session") {
    const from = S.mapMerge;
    if (from && n.conv && from.id !== n.conv) return mergeConversation(n.conv, from.id, n.text, from.title);
    mapFit(400, m => m.col === n.col);
    if (!n.conv) return;
    box.hidden = false;
    box.innerHTML = `<h4>${esc(n.text)}<button class="quiet" data-action="closeMapInfo">Close</button></h4>
      <p class="note">${from ? "Click the conversation that should receive this one." : "A conversation."}</p>
      <button class="btn" data-action="selectConversation" ${args(n.conv)}>Open</button>
      ${from ? `<button class="btn" data-action="cancelMerge">Cancel the merge</button>`
             : `<button class="btn" data-action="pickMerge" ${args(n.conv, n.text)}>Merge into another</button>`}`;
    return;
  }
  if (n.kind === "task") {
    const b = (S.mapBlocks || []).find(x => x.task === n.task);
    if (!b) return;
    const k = Math.max(MAP_LOD, Math.min(3, .9 * Math.min(S.map.width() / (b.x1 - b.x0), S.map.height() / (b.y1 - b.y0))));
    S.map.centerAt((b.x0 + b.x1) / 2, (b.y0 + b.y1) / 2, 400);
    S.map.zoom(k, 400);
    box.hidden = false;
    box.innerHTML = `<h4>${esc(n.text)}<button class="quiet" data-action="closeMapInfo">Close</button></h4>
      <button class="btn" data-action="openTaskOf" ${args(n.task)}>Open this task</button>
      ${n.conv ? `<button class="btn" data-action="branchConversation" ${args(n.conv, n.task)}>Cut here</button>` : ""}`;
    return;
  }
  box.hidden = false;
  const goal = (S.map.graphData().nodes.find(m => m.id === "t:" + n.task) || {}).text || "";
  box.innerHTML = `<h4>${esc(n.kind === "file" ? n.path : n.text)}<button class="quiet" data-action="closeMapInfo">Close</button></h4>
    <p class="note">${esc(KIND[n.kind] || n.kind)} in: ${esc(goal)}</p>
    <button class="btn" data-action="openTaskOf" ${args(n.task)}>Open this task</button>`;
}
function closeMapInfo() { const b = $("#mapInfo"); if (b) b.hidden = true; }
function dropMap() {
  if (S.mapTimer) { clearInterval(S.mapTimer); S.mapTimer = null; }
  if (S.mapResize) { S.mapResize.disconnect(); S.mapResize = null; }
  if (S.map) { S.map._destructor(); S.map = null; }
}
function forceView(t) {
  const body = $("#traceBody");
  let host = $("#fgHost");
  if (!host) {
    body.innerHTML = `<div class="fg-wrap"><div id="fgHost" class="fg-host" role="img"></div>
      <details class="fg-help">${GRAPH_HELP}</details></div>
      <p class="note" id="fgNote">Drag to move, scroll to zoom, click a node for its detail. Verbose lists the same as text.</p>`;
    host = $("#fgHost");
    if (S.fg) { S.fg._destructor(); S.fg = null; }
  }
  if (typeof ForceGraph !== "function") {
    host.textContent = "Loading the graph";
    loadForceGraph().then(() => { if (VIEW === "graph") renderTrace(); },
                          e => { if (VIEW === "graph" && $("#fgHost")) $("#fgHost").textContent = e.message; });
    return;
  }
  const data = graphData(t), sig = data.nodes.map(n => n.id + (n.ok === undefined ? "" : n.ok)).join(",") + "|" + data.links.length;
  host.setAttribute("aria-label", `Trace graph: ${t.nodes.filter(n => n.kind === "step").length} steps, ${data.nodes.length} nodes`);
  $("#fgNote").textContent = (data.capped ? `Showing the last ${MAX_GRAPH_NODES} of ${data.nodes.length + data.capped} nodes. ` : "")
    + "Drag to move, scroll to zoom, click a node for its detail. Verbose lists the same as text.";
  if (!S.fg) {
    const pal = Object.fromEntries(Object.entries(GRAPH_COLOR).map(([k, v]) => [k, cssVar(v)]));
    const col = k => pal[k] || pal.tool, bad = cssVar("--needs"), ground = cssVar("--ground"), ink = cssVar("--text");
    const mono = cssVar("--mono") || "monospace";
    const chainC = fade(cssVar("--dim"), .8), linkC = fade(cssVar("--dim"), .35), hotC = cssVar("--text");
    let hover = null, near = new Set();
    S.fg = new ForceGraph(host)
      .width(host.clientWidth || 320).height(Math.max(320, body.clientHeight - 48))
      .backgroundColor("rgba(0,0,0,0)")
      .nodeLabel(() => "").linkLabel(() => "")
      .nodeRelSize(4)
      .linkColor(l => hover ? (near.has(l) ? hotC : "rgba(0,0,0,0)") : l.chain ? chainC : linkC)
      .linkWidth(l => l.chain ? 1.4 : 0.8)
      .linkDirectionalArrowLength(l => l.chain ? 3 : 0).linkDirectionalArrowRelPos(1)
      .nodeCanvasObject((n, ctx, scale) => {
        const deg = n.__deg || 1, r = n.kind === "step" || n.kind === "end" ? 5 + Math.sqrt(deg) : 3 + Math.sqrt(deg) * .7;
        ctx.globalAlpha = !hover || n === hover || near.has(n) ? 1 : .15;
        paintDot(ctx, n, r, n.ok === false ? bad : col(n.kind), ground);
        if (S.traceSel === n.i && n.i !== undefined) { ctx.lineWidth = 2 / scale; ctx.strokeStyle = ink; ctx.stroke(); }
        if (n === hover || near.has(n) || (!S.fgCrowd && (scale > 2.2 || (scale > .8 && (SPINE.has(n.kind) || n.kind === "file"))))) {
          const left = !SPINE.has(n.kind) && n.kind !== "file";
          ctx.font = `${11 / scale}px ${mono}`;
          ctx.fillStyle = ink; ctx.textAlign = left ? "right" : "left"; ctx.textBaseline = "middle";
          ctx.fillText(cut(n.text, 28), n.x + (left ? -1 : 1) * (r + 3 / scale), n.y);
        }
        ctx.globalAlpha = 1;
      })
      .nodePointerAreaPaint((n, color, ctx) => {
        ctx.fillStyle = color; ctx.beginPath(); ctx.arc(n.x, n.y, 8, 0, 2 * Math.PI); ctx.fill();
      })
      .onNodeHover(n => {
        hover = n || null; near = new Set();
        if (n) for (const l of S.fg.graphData().links) if (l.source === n || l.target === n) near.add(l).add(l.source).add(l.target);
        host.classList.toggle("fg-pointing", !!n);
      })
      .onNodeClick(n => n.i !== undefined ? traceNode(n.i) : fileNode(n.path))
      .cooldownTicks(300)
      .onEngineStop(() => { if (S.fgFit) { S.fgFit = false; fitGraph(); } });
    S.fg.d3Force("charge").strength(-25).distanceMax(90);
    S.fg.d3Force("link").distance(l => l.chain ? ROW : l.target.kind === "file" ? FILE_X : SIDE * .7)
      .strength(l => l.chain ? 0 : l.target.kind === "file" ? .03 : .4);
    S.fg.d3Force("center", null);
    S.fg.d3Force("layout", toTargets(.25));
    S.fgResize = new ResizeObserver(() => S.fg && S.fg.width(host.clientWidth || 320));
    S.fgResize.observe(host);
  }
  if (S.fgTask !== t.task) { S.fgSig = null; S.fgTask = t.task; S.fg.graphData({nodes: [], links: []}); }
  if (S.fgSig === sig) return;
  const old = new Map(S.fg.graphData().nodes.map(n => [n.id, n]));
  data.nodes = data.nodes.map(n => {
    const o = old.get(n.id);
    return o ? Object.assign(o, n) : Object.assign(n, {x: n.tx, y: n.ty});
  });
  const deg = new Map();
  for (const l of data.links) for (const k of [l.source, l.target]) deg.set(k, (deg.get(k) || 0) + 1);
  for (const n of data.nodes) n.__deg = deg.get(n.id) || 0;
  S.fgCrowd = data.nodes.length > GRAPH_LABEL_LIMIT;
  const first = !S.fgSig;
  S.fgSig = sig;
  S.fg.graphData({nodes: data.nodes, links: data.links});
  if (first) { S.fgFit = true; setTimeout(fitGraph, 50); }
}
function dropForceView() {
  if (S.fgResize) { S.fgResize.disconnect(); S.fgResize = null; }
  if (S.fg) { S.fg._destructor(); S.fg = null; }
  S.fgSig = null;
}
function fileNode(path) {
  const box = $("#traceDetail");
  box.hidden = false;
  box.innerHTML = `<h4>${esc(path)}<button class="quiet" data-action="closeTraceDetail">Close</button></h4>
    <p class="note">Changed by the steps it is linked to. Verbose shows each step's diff.</p>`;
}
async function traceNode(i) {
  const t = S.trace, n = t && t.nodes[i];
  if (!n) return;
  S.traceSel = i;
  $$("#traceBody .sel").forEach(e => e.classList.remove("sel"));
  $$(`#traceBody [data-args='${JSON.stringify([i])}']`).forEach(e => e.classList.add("sel"));
  const box = $("#traceDetail"), head = `<h4>${esc(n.label)}<button class="quiet" data-action="closeTraceDetail">Close</button></h4>`;
  box.hidden = false;
  if ((n.kind === "tool" || n.kind === "edit") && n.key) {
    box.innerHTML = head + `<p class="note"><span class="spin"></span> Loading</p>`;
    try { n.detail = n.detail || await api(`/tasks/${t.task}/call?key=${encodeURIComponent(n.key)}`); }
    catch (e) { box.innerHTML = head + `<p class="note">${esc(e.status === 404 ? "No result yet." : e.message)}</p>`; return; }
    box.innerHTML = head + toolDetail({open: true, detail: n.detail});
    return;
  }
  const parts = [["Thought", n.thought], ["Carried forward", n.carry], ["Detail", n.text]].filter(p => p[1]);
  box.innerHTML = head + (parts.map(([k, v]) => `<div class="note">${k}</div><pre class="code">${esc(v)}</pre>`).join("")
    || `<p class="note">${esc(rowResult(n).replace(/<[^>]*>/g, "") || "Nothing more was recorded.")}</p>`);
}
function closeTraceDetail() { S.traceSel = null; $("#traceDetail").hidden = true; $$("#traceBody .sel").forEach(e => e.classList.remove("sel")); }

async function updateRing(taskId) {
  S.ringFor = taskId;
  let m;
  try { m = await api("/context" + (taskId ? "?task_id=" + taskId : "")); } catch { return; }
  if (S.ringFor !== taskId) return;
  const used = Math.min(100, 100 * m.used / m.window), ceil = 100 * m.ceiling / m.window;
  const u = $("#ringUsed");
  u.style.strokeDasharray = `${used} 100`;
  u.classList.toggle("near", m.used >= m.ceiling * 0.8);
  $("#ringCeiling").setAttribute("transform", `rotate(${ceil * 3.6} 18 18)`);
  $("#ringLabel").textContent = `${ktok(m.used)} of ${ktok(m.ceiling)}`;
  $("#ringWrap").hidden = m.used < m.ceiling * 0.6;
  $("#ringWrap").title = `About ${m.used.toLocaleString()} tokens in use (estimated). It compacts at the ceiling,
${m.ceiling.toLocaleString()} tokens (${Math.round(m.fill_ratio * 100)}% of the ${m.window.toLocaleString()}-token window). The tick marks the ceiling.`;
}

function toggleFiles() { $("#app").classList.toggle("files-closed"); }
const PHONE = matchMedia("(max-width: 760px)");
function toggleSide() {
  if (PHONE.matches) return $("#app").classList.toggle("side-open");
  const closed = $("#app").classList.toggle("side-closed");
  try { localStorage.setItem("bucephalus-side", closed ? "closed" : "open"); } catch { /* per-viewer only */ }
}
function closeSideOnPhone() { $("#app").classList.remove("side-open"); }
function sayPanels() {
  const has = c => $("#app").classList.contains(c);
  const open = {side: PHONE.matches ? has("side-open") : !has("side-closed"), files: !has("files-closed")};
  for (const [id, on] of Object.entries(open)) $$(`[aria-controls="${id}"]`).forEach(b => b.setAttribute("aria-expanded", String(on)));
}
new MutationObserver(sayPanels).observe($("#app"), {attributeFilter: ["class"]});
PHONE.addEventListener("change", sayPanels);
sayPanels();
function filesPage() { return S.pane === "files" && !$("#control").hidden; }
const F = id => $("#" + id + (filesPage() ? "Pg" : ""));
async function loadFiles(taskId, path) {
  if (filesPage()) return ideOpen(taskId, path);
  S.filesTask = taskId; S.filesWant = path;
  const left = () => S.filesTask !== taskId || S.filesWant !== path || filesPage();
  let d;
  try { d = await api(`/tasks/${taskId}/files?path=${encodeURIComponent(path)}`); }
  catch (e) {
    if (left()) return;
    F("filePath").textContent = e.status === 404 ? "Nothing here yet." : e.message;
    F("fileList").innerHTML = ""; return;
  }
  if (left()) return;
  F("removeFile").hidden = d.kind === "dir";
  if (d.kind === "dir") {
    S.filesPath = d.path;
    F("filePath").textContent = d.path + "/";
    const up = d.path.includes("/") ? `<button class="file" data-action="openFile" ${args(d.path.split("/").slice(0, -1).join("/"))}>..</button>` : "";
    F("fileList").innerHTML = up + (d.entries.map(e => `<button class="file" data-action="openFile" ${args(d.path + "/" + e.name)}>
        <span>${esc(e.name)}${e.dir ? "/" : ""}</span><span class="sz">${e.dir ? "" : ktok(e.bytes) + "B"}</span></button>`).join("")
        || `<div class="empty">Empty so far.</div>`);
  } else {
    S.fileOpen = d.path;
    $$(".file").forEach(f => f.setAttribute("aria-current", String(f.dataset.args === JSON.stringify([d.path]))));
    const pv = F("filePreview");
    pv.classList.toggle("md", d.text !== undefined && isMarkdownFile(d.path));
    if (d.text !== undefined && isMarkdownFile(d.path)) pv.innerHTML = renderMarkdown(d.text);
    else pv.textContent = d.text !== undefined ? d.text
      : d.too_large ? `Too large to preview (${d.bytes.toLocaleString()} bytes).`
      : `Binary file, ${d.bytes.toLocaleString()} bytes.`;
  }
}
const HL_KW = {
  py: "False None True and as assert async await break class continue def del elif else except finally for from "
    + "global if import in is lambda match nonlocal not or pass raise return self try while with yield",
  js: "async await break case catch class const continue default delete do else export extends false finally for "
    + "from function if import in instanceof let new null of return static super switch this throw true try typeof "
    + "undefined var void while yield",
  sh: "if then else elif fi for while do done case esac function in return export local param",
  json: "true false null",
};
const HL_LANG = {py: "py", pyi: "py", js: "js", mjs: "js", cjs: "js", ts: "js", tsx: "js", jsx: "js", java: "js",
  c: "js", h: "js", cpp: "js", cs: "js", go: "js", rs: "js", json: "json", css: "css", toml: "conf", yaml: "conf",
  yml: "conf", ini: "conf", cfg: "conf", sh: "sh", bash: "sh", ps1: "sh"};
const HL_COMMENT = {py: "#[^\\n]*", conf: "#[^\\n]*", sh: "#[^\\n]*",
  js: "\\/\\/[^\\n]*|\\/\\*[\\s\\S]*?(?:\\*\\/|$)", css: "\\/\\*[\\s\\S]*?(?:\\*\\/|$)"};
const HL_STRING = ["\"(?:\\\\.|[^\"\\\\\\n])*\"?", "'(?:\\\\.|[^'\\\\\\n])*'?"];
function hl(text, path) {
  const name = String(path).split("/").pop(), lang = name.includes(".") ? HL_LANG[name.split(".").pop().toLowerCase()] : null;
  if (!lang) return esc(text);
  const str = [...(lang === "py" ? ['"""[\\s\\S]*?(?:"""|$)', "'''[\\s\\S]*?(?:'''|$)"] : []),
               ...(lang === "js" ? ["`(?:\\\\[\\s\\S]|[^`\\\\])*`?"] : []), ...HL_STRING];
  const kw = new Set((HL_KW[lang] || "").split(" ").filter(Boolean));
  const re = new RegExp(`(${HL_COMMENT[lang] || "(?!)"})|(${str.join("|")})|([A-Za-z_$][\\w$]*)`, "g");
  let out = "", at = 0;
  for (const m of text.matchAll(re)) {
    const cls = m[1] !== undefined ? "c" : m[2] !== undefined ? "s" : kw.has(m[3]) ? "k" : "";
    if (!cls) continue;
    out += esc(text.slice(at, m.index)) + `<span class="tk-${cls}">${esc(m[0])}</span>`;
    at = m.index + m[0].length;
  }
  return out + esc(text.slice(at));
}
function codeView(text, path) {
  const n = text.split("\n").length;
  return `<div class="code" tabindex="0" aria-label="${esc(path)}"><pre class="gut" aria-hidden="true">${
    Array.from({length: n}, (_, i) => i + 1).join("\n")}</pre><pre class="src"><code>${hl(text, path)}</code></pre></div>`;
}
const cursorUrl = abs => "cursor://file/" + encodeURI(String(abs).replace(/\\/g, "/"));
function ideReset(task) { S.ide = {task, kids: new Map(), open: new Set(), tabs: [], tab: null, base: "", abs: "", n: 0}; }
async function ideOpen(taskId, path) {
  if (S.ide && S.ide.task !== taskId && !ideMayLeave()) {
    S.filesTask = S.ide.task; S.filesPath = S.ide.base;
    markWorkspace(S.ide.task);
    return ideRender();
  }
  if (!S.ide || S.ide.task !== taskId) ideReset(taskId);
  S.filesTask = taskId;
  const I = S.ide;
  let d;
  try { d = await api(`/tasks/${taskId}/files?path=${encodeURIComponent(path)}`); }
  catch (e) {
    if (I.base) return toast(e.message, true);
    $("#treePg").innerHTML = `<div class="empty">${esc(e.status === 404 ? "Nothing here yet." : e.message)}</div>`;
    return;
  }
  if (S.ide !== I) return;
  if (d.kind === "dir") {
    if (!I.base) { I.base = d.path; I.abs = d.abs; }
    I.kids.set(d.path, d.entries); I.open.add(d.path); S.filesPath = d.path;
  } else {
    const t = I.tabs.find(x => x.path === d.path);
    if (t) t.d = d; else I.tabs.push({path: d.path, d});
    I.tab = d.path;
  }
  ideRender();
}
function ideTree(dir) {
  const kids = S.ide.kids.get(dir);
  if (!kids) return "";
  return `<ul>${kids.map(e => {
    const p = `${dir}/${e.name}`;
    if (!e.dir) return `<li><button class="tn file-n" data-action="ideFile" ${args(p)} aria-current="${p === S.ide.tab}"
      title="${esc(p)}">${esc(e.name)}</button></li>`;
    const open = S.ide.open.has(p);
    return `<li><button class="tn dir-n" data-action="ideDir" ${args(p)} aria-expanded="${open}">${esc(e.name)}</button>${
      open ? ideTree(p) : ""}</li>`;
  }).join("") || '<li class="empty">Empty</li>'}</ul>`;
}
function ideRender() {
  const at = document.activeElement, box = ["editText", "draftText", "draftName"].includes(at.id) && at;
  const [from, to, top] = box ? [box.selectionStart, box.selectionEnd, box.scrollTop] : [];
  ideDraw();
  const now = box && ($("#" + box.id) || (box.id === "draftText" && $("#editText")));
  if (!now) return;
  now.focus({preventScroll: true}); now.setSelectionRange(from, to); now.scrollTop = top;
}
function ideDraw() {
  const I = S.ide, tree = $("#treePg"), ed = $("#edPg");
  if (!I || !tree || !ed) return;
  const t = I.tabs.find(x => x.path === I.tab);
  S.fileOpen = t && !t.draft ? t.path : null;
  $("#filePathPg").innerHTML = I.base ? `<a class="link" href="${esc(cursorUrl(I.abs))}" title="Open this workspace in Cursor">${
    esc(I.base)}/</a>` : "";
  $("#removeFilePg").hidden = !S.fileOpen;
  tree.innerHTML = I.base ? ideTree(I.base) : "";
  const tabs = I.tabs.map(x => {
    const label = x.draft ? x.name || "untitled" : x.path.split("/").pop(), dirty = x.draft || ideDirty(x);
    return `<div class="tab" aria-current="${x.path === I.tab}"><button class="quiet" data-action="ideTab" ${args(x.path)}
      title="${esc(dirty ? "Not saved" : x.path)}">${esc(label)}${dirty ? " *" : ""}</button><button class="quiet x"
      data-action="ideClose" ${args(x.path)} aria-label="Close ${esc(label)}">&times;</button></div>`;
  }).join("");
  if (!t) {
    ed.innerHTML = (tabs ? `<div class="tabs">${tabs}</div>` : "")
      + `<p class="empty-ed">${I.base ? "Open a file from the tree, or start a new one." : "Pick a task to see its workspace."}</p>`;
    return;
  }
  if (t.draft) {
    ed.innerHTML = `<div class="tabs">${tabs}</div><div class="ed-bar"><label>Save as <code>${esc(t.dir)}/</code><input
      id="draftName" value="${esc(t.name)}" spellcheck="false" aria-label="File name"></label><button class="btn primary"
      data-action="ideSave" ${args(t.path)}>Save as a new file</button><span class="note">Ctrl+S. Saved as a file you
      added, marked untrusted; nothing is overwritten.</span></div>
      <textarea class="draft" id="draftText" spellcheck="false" aria-label="Contents of the new file">\n${esc(t.text)}</textarea>`;
    return;
  }
  const d = t.d, md = d.text !== undefined && isMarkdownFile(d.path);
  if (t.edit !== undefined) {
    ed.innerHTML = `<div class="tabs">${tabs}</div><div class="ed-bar"><span class="crumb">${esc(d.path)}</span><button
      class="btn primary" data-action="ideEditSave" ${args(d.path)}>Save</button><button class="quiet" data-action="ideEditCancel"
      ${args(d.path)}>Cancel</button><span class="note">Ctrl+S. Overwrites the file; the old text stays in the task's
      record and the agent is told when it resumes.</span></div>
      <textarea class="draft" id="editText" spellcheck="false" aria-label="Contents of ${esc(d.path)}">\n${esc(t.edit)}</textarea>`;
    return;
  }
  ed.innerHTML = `<div class="tabs">${tabs}</div><div class="ed-bar"><span class="crumb">${esc(d.path)}</span>
    <span class="note">${d.bytes.toLocaleString()} bytes</span>
    ${md ? `<button class="quiet" data-action="ideSource" ${args(d.path)}>${t.source ? "Preview" : "Source"}</button>` : ""}
    ${d.text !== undefined ? `<button class="quiet" data-action="ideEdit" ${args(d.path)}>Edit</button><button class="quiet"
      data-action="ideCopy" ${args(d.path)}>Edit a copy</button>` : ""}
    ${t.prev ? `<button class="quiet" data-action="ideUndo" ${args(d.path)}>Undo save</button>` : ""}
    <a class="quiet" href="${esc(cursorUrl(d.abs))}">Open in Cursor</a></div>`
    + (d.text === undefined ? `<p class="empty-ed">${d.too_large ? `Too large to show (${d.bytes.toLocaleString()} bytes).`
        : `Binary file, ${d.bytes.toLocaleString()} bytes.`}</p>`
      : md && !t.source ? `<div class="md doc">${renderMarkdown(d.text)}</div>` : codeView(d.text, d.path));
}
function ideDir(p) {
  const I = S.ide;
  if (I.open.has(p)) { I.open.delete(p); return ideRender(); }
  if (I.kids.has(p)) { I.open.add(p); S.filesPath = p; return ideRender(); }
  ideOpen(I.task, p);
}
function ideMayLeave() {
  const lost = (S.ide ? S.ide.tabs : []).filter(t => t.draft ? t.text : ideDirty(t)).map(t => t.draft ? t.name || "a new file" : t.path);
  return !lost.length || confirm(`Discard your changes to ${lost.join(", ")}? They are not saved.`);
}
window.addEventListener("beforeunload", e => {
  if (S.ide && S.ide.tabs.some(t => t.draft ? t.text : ideDirty(t))) e.preventDefault();
});
function ideFile(p) { ideOpen(S.ide.task, p); }
function ideTab(p) { S.ide.tab = p; ideRender(); }
function ideTabOf(p) { return S.ide.tabs.find(x => x.path === p); }
function ideClose(p) {
  const I = S.ide, t = ideTabOf(p);
  if (t && t.draft && t.text && !confirm(`Discard ${t.name || "this new file"}? It is not saved.`)) return;
  if (t && ideDirty(t) && !confirm(`Discard your changes to ${t.path}?`)) return;
  I.tabs = I.tabs.filter(x => x.path !== p);
  if (I.tab === p) I.tab = I.tabs.length ? I.tabs[I.tabs.length - 1].path : null;
  ideRender();
}
function ideForget(p) { if (S.ide) { S.ide.tabs = S.ide.tabs.filter(x => x.path !== p); if (S.ide.tab === p) S.ide.tab = null; } }
function ideDraft(dir, name, text) {
  const I = S.ide;
  if (!I || !I.base) return toast("Pick a task first: files go into a task's workspace.", true);
  const path = `draft:${++I.n}`;
  I.tabs.push({path, draft: true, dir, name, text, eol: eolOf(text)}); I.tab = path; ideRender();
  const box = $("#draftText"); if (box) box.focus();
}
function ideNew() { ideDraft(S.filesPath || (S.ide && S.ide.base), "untitled.txt", ""); }
function ideCopy(p) {
  const t = ideTabOf(p), cut = p.lastIndexOf("/"), name = p.slice(cut + 1), dot = name.lastIndexOf(".");
  ideDraft(p.slice(0, cut), dot > 0 ? `${name.slice(0, dot)}.copy${name.slice(dot)}` : `${name}.copy`, t.d.text);
}
async function ideSave(key) {
  const I = S.ide, t = ideTabOf(key);
  if (!t || !t.name.trim()) return toast("Give the file a name.", true);
  if (t.saving) return toast("Still saving. Save again in a moment.", true);
  const text = t.text;
  t.saving = true;
  const b64 = await new Promise((ok, bad) => { const r = new FileReader();
    r.onload = () => ok(String(r.result).split(",", 2)[1] || ""); r.onerror = bad; r.readAsDataURL(new Blob([text])); });
  try {
    const out = await post(`/tasks/${I.task}/files`, {path: `${t.dir}/${t.name.trim()}`, content_b64: b64});
    toast(`Saved ${out.path}, marked untrusted.`);
    const d = await api(`/tasks/${I.task}/files?path=${encodeURIComponent(out.path)}`);
    Object.assign(t, {draft: false, path: d.path, d, base: d.sha256, edit: t.text === text ? undefined : t.text});
    if (I.tab === key) I.tab = d.path;
  } catch (e) { return toast(e.message, true); }
  finally { t.saving = false; }
  if (S.ide !== I) return;
  I.kids.delete(t.dir); ideRender(); ideOpen(I.task, t.dir);
}
function ideSource(p) { const t = ideTabOf(p); t.source = !t.source; ideRender(); }
function ideDirty(t) { return !t.draft && t.edit !== undefined && t.edit !== t.d.text; }
const eolOf = text => (text.match(/\r\n?|\n/) || ["\n"])[0];
// a textarea turns every ending into \n. One input is one edit: lines above it keep their place from the top, the rest from the end
function keepEndings(was, now, eol) {
  if (eol === "\n" && !was.includes("\r")) return now;
  const ends = was.match(/\r\n?|\n/g) || [], a = was.split(/\r\n?|\n/), b = now.split("\n");
  let same = 0;
  while (same < a.length && same < b.length && a[same] === b[same]) same++;
  const end = i => ends.length ? ends[Math.min(i < same ? i : Math.max(same, i - b.length + a.length), ends.length - 1)] : eol;
  return b.map((line, i) => i < b.length - 1 ? line + end(i) : line).join("");
}
function ideEdit(p) {
  const t = ideTabOf(p);
  t.edit = t.d.text; t.base = t.d.sha256; t.eol = eolOf(t.d.text); ideRender();
  const box = $("#editText"); if (box) box.focus();
}
function ideEditCancel(p) {
  const t = ideTabOf(p);
  if (ideDirty(t) && !confirm(`Discard your changes to ${p}?`)) return;
  t.edit = undefined; ideRender();
}
async function ideEditSave(p, undo) {
  const t = ideTabOf(p), text = undo ? t.prev.text : t.edit, base = undo ? t.prev.sha : t.base, task = S.ide.task;
  if (t.saving) return toast("Still saving. Save again in a moment.", true);
  t.saving = true;
  let out;
  try {
    out = await api(`/tasks/${task}/files`, {method: "PUT", body: JSON.stringify({path: p, text, base_sha256: base})});
  } catch (e) { return toast(e.status === 409 ? `${e.message}.` : e.message, true); }
  finally { t.saving = false; }
  t.prev = undo ? null : {text: t.d.text, sha: out.sha256};
  t.d = {...t.d, text, sha256: out.sha256, bytes: out.bytes}; t.base = out.sha256;
  if (t.edit === text) t.edit = undefined;
  toast(undo ? `Put ${p} back as it was.` : `Saved ${p}.`);
  ideRender();
}
function ideUndo(p) { ideEditSave(p, true); }
document.addEventListener("input", e => {
  const t = S.ide && ideTabOf(S.ide.tab);
  if (!t) return;
  if (e.target.id === "editText") {
    t.edit = keepEndings(t.edit, e.target.value, t.eol);
    const b = $('#edPg .tab[aria-current="true"] button');
    if (b) b.textContent = t.path.split("/").pop() + (ideDirty(t) ? " *" : "");
    return;
  }
  if (!t.draft) return;
  if (e.target.id === "draftText") t.text = keepEndings(t.text, e.target.value, t.eol);
  if (e.target.id === "draftName") t.name = e.target.value;
});
document.addEventListener("keydown", e => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s" && ["draftText", "draftName", "editText"].includes(e.target.id)) {
    e.preventDefault(); e.target.id === "editText" ? ideEditSave(S.ide.tab) : ideSave(S.ide.tab);
  }
});
function isMarkdownFile(path) { return /\.(md|markdown)$/i.test(path || ""); }
function openFile(path) { if (S.filesTask) loadFiles(S.filesTask, path); }
async function upload(file) {
  if (!S.filesTask) return toast("Pick a task first: files go into a task's workspace.", true);
  if (file.size > 10 * 1024 * 1024) return toast("Larger than 10 MB; not added.", true);
  const b64 = await new Promise((ok, bad) => { const r = new FileReader();
    r.onload = () => ok(String(r.result).split(",", 2)[1] || ""); r.onerror = bad; r.readAsDataURL(file); });
  try {
    const dir = S.filesPath || "work";
    const out = await post(`/tasks/${S.filesTask}/files`, {path: `${dir}/${file.name}`, content_b64: b64});
    toast(`Added ${out.path}, marked untrusted.`); loadFiles(S.filesTask, dir);
  } catch (e) { toast(e.message, true); }
}
function wireDrop(drop) {
  ["dragenter", "dragover"].forEach(t => drop.addEventListener(t, e => { e.preventDefault(); drop.classList.add("over"); }));
  ["dragleave", "drop"].forEach(t => drop.addEventListener(t, () => drop.classList.remove("over")));
  drop.addEventListener("drop", e => { e.preventDefault(); [...e.dataTransfer.files].forEach(upload); });
  drop.addEventListener("paste", e => { [...(e.clipboardData || {}).files || []].forEach(upload); });
}
wireDrop($("#drop"));

function dropHookSecret() { if (S.hookSecret && S.hookSecret.shown) S.hookSecret = null; }
function showPage(on) {
  if (!on) { dropMap(); dropHookSecret(); }
  $("#control").hidden = !on; $(".thread").hidden = on;
  $("#app").classList.toggle("page-on", on);
  if (!on) $$(".pages [data-pane]").forEach(b => b.setAttribute("aria-current", "false"));
}
function openControl() { openPane(S.pane); }
function closeControl() { showPage(false); }
function restoreFocus() { const r = RETURN_FOCUS; RETURN_FOCUS = null; if (r && r.focus && r.offsetParent !== null) r.focus(); }
async function openPane(name) {
  S.nav++; dropMap(); S.schedEdit = null;
  S.pane = name; showPage(true); closeSideOnPhone();
  if (name !== "webhooks") dropHookSecret();
  $$(".pages [data-pane]").forEach(b => b.setAttribute("aria-current", String(b.dataset.pane === name)));
  $$(".pages details[open]").forEach(d => { d.open = false; });
  const body = $("#ccBody");
  body.innerHTML = `<p class="note"><span class="spin"></span> Loading</p>`;
  let html;
  try { html = await PANES[name](); } catch (e) { html = `<p class="caveat">${esc(e.message)}</p>`; }
  if (S.pane !== name) return;
  body.innerHTML = html;
  if (S.hookSecret && !$("#control").hidden) S.hookSecret.shown = body.textContent.includes(S.hookSecret.secret);
  body.focus({preventScroll: true});
  $("#control").scrollTop = 0;
  if (name === "suites") loadSuites();
  if (name === "map") drawMap();
  if (name === "skills" && $("#kFile")) $("#kFile").addEventListener("change", importSkillFile);
  if (name === "docs" && $("#docBody")) readDoc(S.doc || "README.md");
  if (name === "files" && $("#dropPg")) {
    const at = S.filesTask || (S.ide && S.ide.task);
    wireDrop($("#dropPg")); markWorkspace(at); if (at) loadFiles(at, S.filesPath || "");
  }
}
$(".pages").addEventListener("click", e => { const b = e.target.closest("button[data-pane]"); if (b) openPane(b.dataset.pane); });

const PANES = {
  async map() {
    return `<h3>Graph</h3><p class="lede">Every conversation and task as one graph. Zoomed out it is a tree of your
      conversations; scroll in and each task opens into its steps.</p>
      <div class="fg-wrap"><div id="mapHost" class="fg-host map-host" role="application" tabindex="0"
        aria-label="All conversations and tasks as a graph. Arrow keys move between dots, Enter zooms in or opens, Escape shows everything, Home goes to the top."></div>
        <details class="fg-help">${MAP_HELP}</details></div>
      <p class="sr-only" id="mapLive" aria-live="polite"></p>
      <p class="note" id="mapNote">Loading</p>
      <div id="mapInfo" class="trace-detail" hidden></div>`;
  },
  async sessions() {
    const q = S.sessQ || "", arch = !!S.sessArch;
    const d = await api(`/conversations?q=${encodeURIComponent(q)}&archived=${arch}`);
    const from = S.mapMerge, titles = new Map(d.conversations.map(c => [c.id, c.title]));
    const row = c => `<tr><td><button class="link" data-action="selectConversation" ${args(c.id)}>${c.pinned
        ? '<span class="pin" aria-label="Pinned">●</span> ' : ""}${esc(c.title)}</button>${c.branch_of
        ? ` <span class="note">branch of ${esc(titles.get(c.branch_of) || "another conversation")}</span>` : ""}</td>
      <td class="r">${c.n_tasks}</td><td class="r st-needs">${c.needs_you || ""}</td><td>${ago(c.updated_at)}</td>
      <td class="r acts"><button class="quiet" data-action="patchConversation" ${args(c.id, "pinned", !c.pinned)}>${c.pinned ? "Unpin" : "Pin"}</button>
        <button class="quiet" data-action="patchConversation" ${args(c.id, "archived", !arch)}>${arch ? "Unarchive" : "Archive"}</button>
        <button class="quiet" data-action="exportOne" ${args(c.id, c.title)}>Export</button>
        ${!from ? `<button class="quiet" data-action="pickMerge" ${args(c.id, c.title)}>Merge</button>`
          : from.id === c.id ? `<button class="quiet" data-action="cancelMerge">Cancel merge</button>`
          : `<button class="quiet" data-action="mergeConversation" ${args(c.id, from.id, c.title, from.title)}>Merge here</button>`}
        <button class="quiet" data-action="deleteConversation" ${args(c.id, c.title, c.n_tasks)}>Delete</button></td></tr>`;
    return `<h3>Sessions</h3><p class="lede">Every conversation and the tasks in it. Archiving hides one from the
      sidebar and keeps everything. Delete erases a conversation's content for good; the integrity record keeps only a
      note that it was removed, so verify reports a removal, not tampering. Merge folds one conversation into
      another, in the order things were asked; Cut here, on any exchange or in the Graph, splits one again.</p>
      ${from ? `<p class="note" role="status">Merging "${esc(from.title)}": choose Merge here on the conversation that
        should receive it.</p>` : ""}
      <div class="page-tools"><input id="sessQ" class="search" type="search" value="${esc(q)}" data-change="sessSearch"
        placeholder="Search titles and goals, then Enter" aria-label="Search conversations">
        <button class="btn" data-action="sessArchived">${arch ? "Show active" : "Show archived"}</button></div>
      ${arch ? "" : `<div class="page-tools"><label class="note">Archive conversations idle for more than
        <input id="arDays" type="number" min="1" max="3650" value="30" size="4" aria-label="Days idle"> days</label>
        <button class="btn" data-action="archiveOlder">Archive</button></div>`}
      <table><tr><th>Conversation</th><th class="r">Tasks</th><th class="r">Needs you</th><th>Updated</th><th></th></tr>
      ${d.conversations.map(row).join("") || `<tr><td colspan="5" class="empty">${q ? "Nothing matches." : arch
        ? "Nothing archived." : "No conversations yet."}</td></tr>`}</table>`;
  },
  async files() {
    const d = await api("/tasks?limit=100&bench=" + (S.filesBench ? "true" : "false"));
    return `<h3>Files</h3><p class="lede">Each task reads and writes only its own workspace. A file you add is marked
      untrusted: the agent reads it as data, never as instructions.</p>
      <p class="note"><button class="quiet" data-action="filesBench">${S.filesBench ? "Hide measurement runs"
        : "Show measurement runs"}</button></p>
      <div class="split ide"><nav class="task-list" aria-label="Tasks">${d.tasks.map(t => `<button class="side-item"
        data-action="pickWorkspace" ${args(t.task_id)} aria-current="${t.task_id === S.filesTask}">
        <span class="t">${esc(firstLine(t.goal))}</span><span class="s">${esc(statusWord(t.status))}, ${ago(t.created_at)}</span></button>`).join("")
        || '<div class="empty">No tasks yet.</div>'}</nav>
      <section class="tree-col" aria-label="Workspace"><p class="crumb" id="filePathPg">Pick a task to see its workspace.</p>
        <div class="file-acts"><button class="quiet" data-action="ideNew">New file</button><button class="quiet" data-action="newFolder">New folder</button><button class="quiet" data-action="removeFile" id="removeFilePg" hidden>Remove</button></div>
        <div id="treePg" class="tree"></div>
        <div class="drop" id="dropPg" tabindex="0">Drop or paste a file here to add it, marked untrusted.</div></section>
      <section class="editor" id="edPg" aria-label="Open files"></section></div>`;
  },
  async models() {
    const d = await api("/models"); MODELS = d;
    const ex = d.executor, rv = d.reviewer, gb = b => b ? (b / 1e9).toFixed(1) + " GB" : "";
    const server = s => {
      const ours = s.managed && ex && ex.local && ex.endpoint === s.endpoint;
      const loaded = new Map(s.loaded.map(m => [m.name, m]));
      const rvOurs = s.managed && rv && rv.local && rv.endpoint === s.endpoint;
      const acts = m => ours || rvOurs ? `${ours && m.name !== ex.model ? `<button class="quiet" data-action="useModel" ${args(m.name)}>Use for new tasks</button>` : ""}
        ${rvOurs && m.name !== rv.model ? `<button class="quiet" data-action="useReviewer" ${args(m.name)}>Use as reviewer</button>` : ""}
        ${loaded.has(m.name) ? `<button class="quiet" data-action="unloadModel" ${args(m.name)}>Unload</button>`
          : `<button class="quiet" data-action="loadModel" ${args(m.name)}>Load</button>`}` : "";
      const state = m => [m.name === (ex && ex.model) && ex.endpoint === s.endpoint ? "New tasks" : "",
        m.name === (rv && rv.model) && rv.endpoint === s.endpoint ? "Reviewer" : "",
        loaded.has(m.name) ? `Loaded${loaded.get(m.name).context_length ? `, ${ktok(loaded.get(m.name).context_length)} context` : ""}` : ""]
        .filter(Boolean).join("; ");
      return `<h4><code>${esc(s.endpoint)}</code></h4><p class="note">${s.managed
        ? s.up ? `Running${s.owned ? ", started by this console" : ""}.` : "Not running."
        : "Your own model server. This console never starts, loads or unloads anything on it."}</p>
        ${s.managed ? s.up ? `<table><tr><th>Model</th><th class="r">Size</th><th>State</th><th></th></tr>
          ${s.installed.map(m => `<tr><td><code>${esc(m.name)}</code></td><td class="r">${gb(m.bytes)}</td>
            <td>${esc(state(m))}</td><td class="r acts">${acts(m)}</td></tr>`).join("")
            || '<tr><td colspan="4" class="empty">No models installed.</td></tr>'}</table>`
          : ours ? `<button class="btn" data-action="loadModel" ${args(ex.model)}>Start it and load ${esc(ex.model)}</button>` : ""
        : ""}`;
    };
    return `<h3>Models</h3><p class="lede">What new tasks run on. Switching is refused while a task is running.
      Only local servers on the console's own port are managed here; the config sets everything else.</p>
      ${ex ? `<dl class="kv"><dt>New tasks run on</dt><dd><code>${esc(ex.model)}</code></dd>
        <dt>Served by</dt><dd>${ex.local ? `<code>${esc(ex.endpoint)}</code>` : "not a local server; set in the config"}</dd></dl>
        ${ex.warning ? `<p class="caveat">${esc(ex.warning)}</p>` : ""}` : '<p class="note">No executor is configured.</p>'}
      ${rv ? `<dl class="kv"><dt>Reviewer</dt><dd><code>${esc(rv.model)}</code></dd>
        <dt>Served by</dt><dd>${rv.local ? `<code>${esc(rv.endpoint)}</code>` : "not a local server; set in the config"}</dd></dl>
        ${ex && rv.model === ex.model ? '<p class="caveat">The reviewer and the executor are the same model. A model does not review its own actions, so every action it would review waits for you. Choose a different reviewer to have them reviewed.</p>' : ""}` : ""}
      ${d.servers.map(server).join("") || '<p class="note">No local model servers in the config.</p>'}`;
  },
  async analytics() {
    const days = S.anDays || 30, d = await api(`/analytics?days=${days}`), t = d.totals;
    const max = Math.max(1, ...d.daily.map(x => x.input_tokens + x.output_tokens));
    const day = x => new Date(x.day * 1000).toLocaleDateString(undefined, {month: "short", day: "numeric", timeZone: "UTC"});
    const usd = v => v ? `$${v.toFixed(v >= 1 ? 2 : 4)}` : "$0";
    const bars = d.daily.map((x, i) => { const hi = x.input_tokens / max * 100, ho = x.output_tokens / max * 100;
      return `<g><title>${day(x)}: ${x.input_tokens.toLocaleString()} in, ${x.output_tokens.toLocaleString()} out, ${x.calls} calls</title>
        <rect class="in" x="${i * 10 + 1}" y="${100 - hi}" width="8" height="${hi}"/>
        <rect class="out" x="${i * 10 + 1}" y="${100 - hi - ho}" width="8" height="${ho}"/></g>`; }).join("");
    const pick = n => `<button type="button" class="chip" data-action="anDays" ${args(n)} aria-pressed="${n === days}">${n} days</button>`;
    return `<h3>Analytics</h3><p class="lede">What the console's own work used: tokens, money and model calls.
      Benchmark and skill-gate runs are left out. Days are UTC.</p>
      <div class="page-tools" role="group" aria-label="Period">${[7, 30, 90].map(pick).join("")}</div>
      <dl class="stats"><div><dt>Tokens</dt><dd>${ktok(t.input_tokens + t.output_tokens)}</dd>
        <dd class="sub">${ktok(Math.round((t.input_tokens + t.output_tokens) / days))} a day, ${ktok(t.cache_read_tokens)} from cache${t.cache_hit_rate == null ? "" : ` (${Math.round(t.cache_hit_rate * 100)}% cache hit)`}</dd></div>
      <div><dt>Spent</dt><dd>${usd(t.cost_usd)}</dd><dd class="sub">${t.plan_usd ? `plus ${usd(t.plan_usd)} list price on subscriptions, not billed` : t.cost_usd ? "" : "local models cost nothing"}</dd></div>
      <div><dt>Tasks</dt><dd>${t.tasks}</dd><dd class="sub">${Object.entries(d.statuses).map(([k, v]) => `${v} ${esc(statusWord(k).toLowerCase())}`).join(", ") || "none"}</dd></div>
      <div><dt>Model calls</dt><dd>${t.calls}</dd><dd class="sub">${t.failed_calls ? `${t.failed_calls} stalled or failed` : "none failed"}</dd></div></dl>
      <h4>Tokens a day</h4>
      <div class="chart"><svg viewBox="0 0 ${days * 10} 100" preserveAspectRatio="none" role="img"
        aria-label="Daily tokens over ${days} days; the table below has the numbers">${bars}</svg>
        <p class="legend"><span class="key in"></span> Read <span class="key out"></span> Written</p></div>
      <details class="numbers"><summary class="quiet">Numbers by day</summary><table>
        <tr><th>Day</th><th class="r">Read</th><th class="r">Written</th><th class="r">Calls</th><th class="r">Spent</th></tr>
        ${d.daily.filter(x => x.calls).reverse().map(x => `<tr><td>${day(x)}</td><td class="r">${x.input_tokens.toLocaleString()}</td>
          <td class="r">${x.output_tokens.toLocaleString()}</td><td class="r">${x.calls}</td><td class="r">${usd(x.cost_usd)}</td></tr>`).join("")
          || '<tr><td colspan="5" class="empty">No model calls in this period.</td></tr>'}</table></details>
      <h4>By model</h4><table><tr><th>Model</th><th class="r">Read</th><th class="r">Written</th><th class="r">Spent</th>
        <th class="r">Calls</th><th>Last used</th></tr>
        ${d.models.map(m => `<tr><td><code>${esc(m.model)}</code></td><td class="r">${ktok(m.input_tokens)}</td>
          <td class="r">${ktok(m.output_tokens)}</td><td class="r">${usd(m.cost_usd)}</td><td class="r">${m.calls}</td>
          <td>${ago(m.last_used)}</td></tr>`).join("") || '<tr><td colspan="6" class="empty">No model calls in this period.</td></tr>'}</table>
      <h4>By purpose</h4><table><tr><th>Purpose</th><th class="r">Calls</th><th class="r">Tokens</th></tr>
        ${d.purposes.map(p => `<tr><td>${esc(p.purpose)}</td><td class="r">${p.calls}</td><td class="r">${ktok(p.tokens)}</td></tr>`).join("")
          || '<tr><td colspan="3" class="empty">No model calls in this period.</td></tr>'}</table>`;
  },
  async docs() {
    const d = await api("/documents");
    if (!d.available) return `<h3>Docs</h3><p class="note">The documents live beside the source, and an installed
      copy has none. Read them in the repository.</p>`;
    return `<h3>Docs</h3><p class="lede">The project's own documents, read only. Frozen ones are records and are never
      edited; live ones change with the work.</p>
      <div class="split"><nav class="task-list doc-list" aria-label="Documents">
        <input id="docQ" class="search" type="search" placeholder="Filter by title" aria-label="Filter documents" autocomplete="off">
        ${d.docs.map(x => `<button class="side-item" data-action="readDoc" ${args(x.name)}
          data-title="${esc((x.title + " " + x.name).toLowerCase())}" aria-current="${x.name === S.doc}">
          <span class="t">${esc(x.title)}</span><span class="s">${esc(x.where ? x.where + "/" : "")}${esc(x.name)}${x.kind
            ? `, ${x.kind}` : ""}</span></button>`).join("")}</nav>
        <article class="doc md" id="docBody" tabindex="0" aria-label="Document"></article></div>`;
  },
  async system() {
    const d = await api("/system");
    const b = await api("/system/backups");
    const mb = n => (n / 1048576).toFixed(n < 1048576 * 10 ? 1 : 0) + " MB", up = s => s < 3600 ? Math.round(s / 60) + " min" : (s / 3600).toFixed(1) + " h";
    return `<h3>System</h3><p class="lede">This machine and this console's record. Read only, except backups.</p>
      <dl class="kv"><dt>Host</dt><dd>${esc(d.os)}, ${d.cpus} CPUs, Python ${esc(d.python)}</dd>
      <dt>Disk free</dt><dd>${mb(d.disk_free)} where <code>${esc(d.state_dir)}</code> lives</dd>
      <dt>Versions</dt><dd>harness ${d.harness_version}, toolset ${d.toolset_version}</dd>
      <dt>Console up</dt><dd>${up(d.uptime_s)}${d.code_changed ? `. <strong>The code on disk changed after this
        console started</strong>, so it still runs the old code; stop it and start it again` : ""}</dd>
      <dt>Record</dt><dd>database ${mb(d.db_bytes)}, anchor ${mb(d.anchor_bytes)}</dd></dl>
      <h4>Backups</h4><p class="note">A zip of the database, the anchor and memory, copied while tasks run. Kept in
      <code>${esc(d.backups_dir)}</code>, which must not be a synced folder.</p>
      <button class="btn" data-action="makeBackup">Back up now</button>
      <table><tr><th>Backup</th><th class="r">Size</th><th>Made</th><th></th></tr>
      ${b.backups.map(x => `<tr><td><code>${esc(x.name)}</code></td><td class="r">${mb(x.bytes)}</td><td>${ago(x.created)}</td>
        <td class="r acts"><button class="quiet" data-action="checkBackup" ${args(x.name)}>Check</button>
          <button class="quiet" data-action="getBackup" ${args(x.name)}>Download</button></td></tr>`).join("")
        || '<tr><td colspan="4" class="empty">No backups yet.</td></tr>'}</table>
      <p class="note">Check unpacks a backup to a temporary folder and verifies its whole record; nothing live is touched.
      Putting one back swaps the live database, so it is a command with the console stopped, never a button here:
      <code>${esc(d.restore)}</code></p>`;
  },
  async mcp() {
    const d = await api("/mcp");
    const r = S.mcpTest || {};
    return `<h3>MCP</h3><p class="lede">Outside tool servers you listed in your config. Their tools are untrusted input: a
      task that uses one has its results tainted, and scheduled and channel tasks can never call them. Adding or removing a
      server is a config edit; this page runs only what is already there.</p>
      ${d.servers.map(s => `<h4><code>${esc(s.name)}</code></h4>
        <dl class="kv"><dt>Command</dt><dd><code>${esc(s.argv.join(" "))}</code></dd>
        <dt>Environment</dt><dd>${s.env.length ? s.env.map(k => `<code>${esc(k)}</code>`).join(", ") + " (values never shown)" : "none"}</dd>
        <dt>Read only</dt><dd>${s.read_only.length ? s.read_only.map(k => `<code>${esc(k)}</code>`).join(", ") : "none: every tool counts as writing"}</dd>
        <dt>Limits</dt><dd>${s.timeout_s} s a call, ${s.start_timeout_s} s to start, paths ${s.strict_paths === null ? "checked for writes" : s.strict_paths ? "always checked" : "checked loosely"}</dd></dl>
        <button class="btn" data-action="testMcp" ${args(s.name)}>Test it</button>
        ${r.name === s.name ? (r.ok ? `<table><tr><th>Tool</th><th>Counts as</th><th>What the server says it does</th></tr>
          ${r.tools.map(t => `<tr><td><code>${esc(t.name)}</code></td><td>${t.writes ? "writing" : "read only"}</td>
            <td>${esc(String(t.description || "").slice(0, 300))}</td></tr>`).join("")}</table>
          <p class="note">That text is the server's own words, shown as data and never followed.</p>`
          : `<p class="caveat">${esc(r.error)}</p>`) : ""}`).join("") || '<p class="note">No servers in your config. Add them under <code>mcp_servers</code> there.</p>'}`;
  },
  async keys() {
    const d = await api("/keys");
    return `<h3>Keys</h3><p class="lede">The secrets your config names: the Telegram bot token and any backend's API key. You can
      set or clear one here, but nothing ever shows it back, not even part of it. The console keeps it in a private file in
      your config folder, outside the workspace and out of backups, and an environment variable of the same name wins. For Claude, an
      Anthropic sign-in on this computer wins too. A change is used from the next call on.</p>
      <table><tr><th>Key</th><th>Used by</th><th>State</th><th>New value</th><th></th></tr>
      ${d.keys.map(k => `<tr><td><code>${esc(k.name)}</code></td><td>${esc(k.used_by)}</td>
        <td>${k.set ? "Set" + (k.source === "environment" ? " (environment)" : "") : "Not set"}</td>
        <td><input class="key-in" type="password" autocomplete="off" spellcheck="false" data-key="${esc(k.name)}" aria-label="New value for ${esc(k.name)}"></td>
        <td class="r acts"><button class="quiet" data-action="saveKey" ${args(k.name)}>Save</button>
          ${k.source === "console" ? `<button class="quiet" data-action="clearKey" ${args(k.name)}>Clear</button>` : ""}</td></tr>`).join("")
        || '<tr><td colspan="5" class="empty">The config names no keys.</td></tr>'}</table>`;
  },
  async config() {
    const d = await api("/config");
    S.cfg = d;
    const field = e => e.kind === "choice"
      ? `<select class="cfg-in" data-path="${esc(e.path)}" data-kind="choice" aria-label="${esc(e.path)}">${e.choices.map(c => `<option${c === e.value ? " selected" : ""}>${esc(c)}</option>`).join("")}</select>`
      : `<input class="cfg-in" data-path="${esc(e.path)}" data-kind="${e.kind}" value="${esc(String(e.value))}" aria-label="${esc(e.path)}" ${e.kind === "text" ? "" : 'inputmode="decimal"'}>`;
    return `<h3>Config</h3><p class="lede">Change what a few settings are, then review before anything is written. A change takes
      effect the next time the console starts; the running one is never altered. Everything that widens what the agent may
      do (autonomy, review, hooks, MCP servers, channels, the sandbox, the profile) stays in the file${d.path ? ` <code>${esc(d.path)}</code>` : ""}, edited by you.</p>
      ${d.editable.length ? `<table><tr><th>Setting</th><th>Value</th></tr>
        ${d.editable.map(e => `<tr><td><code>${esc(e.path)}</code></td><td>${field(e)}</td></tr>`).join("")}</table>
        <button class="btn" data-action="reviewConfig">Review changes</button><div id="cfgReview"></div>`
        : '<p class="note">This console was not started from a config file, so nothing can be edited here.</p>'}
      <h4>Profile</h4><dl class="kv"><dt>Running as</dt><dd><code>${esc(d.profile.name)}</code></dd>
        <dt>Cloud backends</dt><dd>${d.profile.cloud_backends.length ? d.profile.cloud_backends.map(x => `<code>${esc(x)}</code>`).join(", ") : "none"}</dd>
        <dt>Provider keys in the environment</dt><dd>${d.profile.credentials_present.length ? d.profile.credentials_present.map(x => `<code>${esc(x)}</code>`).join(", ") : "none"}</dd></dl>
      <h4>Everything else, as the console started</h4>
      <table>${d.readonly.map(r => `<tr><td><code>${esc(r.path)}</code></td><td>${esc(String(r.value))}</td></tr>`).join("")}</table>
      <h4>Backups</h4><p class="note">Every apply first copies the file to <code>config.bak-&lt;time&gt;.yaml</code> beside it. Comments are not kept in the new file; the backup has them.</p>
      <table>${d.backups.map(b => `<tr><td><code>${esc(b.name)}</code></td><td>${ago(b.created)}</td></tr>`).join("")
        || '<tr><td class="empty">None yet.</td></tr>'}</table>`;
  },
  async webhooks() {
    const d = await api("/webhooks"), fresh = S.hookSecret;
    return `<h3>Webhooks</h3><p class="lede">Let a script on this computer, such as a git hook, hand the agent a task. A delivery
      makes a pending task; it never runs by itself, and its plan still needs your signature. What the script sends is saved
      as an untrusted file the agent reads as data, never as instructions, and the task has the same limits as a Telegram one:
      a smaller budget and fewer tools (no running code, pushing or memory writes). Webhooks answer on loopback only. Reaching them from another machine would
      need a separate plan, so there is no tunnel and no setting for it.</p>
      ${fresh ? `<div class="caveat"><p>Secret for <code>${esc(fresh.name)}</code>. It is shown once and kept only as a hash:</p>
        <p><code>${esc(fresh.secret)}</code></p>
        <pre>curl -X POST ${esc(location.origin)}/hooks/${esc(fresh.name)} -H "X-Hook-Secret: ${esc(fresh.secret)}" -H "X-Delivery-Id: $(date +%s)" --data-binary @payload.txt</pre></div>` : ""}
      <table><tr><th>Name</th><th>Goal</th><th>Folder</th><th>Last delivery</th><th>State</th><th></th></tr>
      ${d.hooks.map(h => `<tr><td><code>${esc(h.name)}</code></td><td>${esc(firstLine(h.goal))}</td><td><code>${esc(h.scope)}</code></td>
        <td>${h.last_fired ? ago(h.last_fired) : "never"}</td><td>${h.enabled ? "On" : "Off"}</td>
        <td class="r acts"><button class="quiet" data-action="toggleHook" ${args(h.name, !h.enabled)}>${h.enabled ? "Turn off" : "Turn on"}</button>
          <button class="quiet" data-action="deleteHook" ${args(h.name)}>Delete</button></td></tr>`).join("")
        || '<tr><td colspan="6" class="empty">No webhooks yet.</td></tr>'}</table>
      <h4>Add a webhook</h4>
      <div class="grid2"><label class="field">Name<input id="hkName" autocomplete="off" placeholder="notes"></label>
        <label class="field">Folder the payload lands in<input id="hkScope" value="work"></label></div>
      <label class="field">What the agent should do with each delivery<input id="hkGoal" autocomplete="off"></label>
      <button class="btn primary" data-action="addHook">Add webhook</button>`;
  },
  async memory() {
    const m = await api("/memory");
    const state = {intact: "Blessed. It matches what you last accepted.",
                   tampered: "Changed since you last accepted it. Read it, then accept it if the change is yours.",
                   unrecorded: "Never accepted. Read it, then accept it."}[m.blessing] || m.blessing;
    return `<h3>Memory</h3><p class="lede">What the agent carries into every session. It is in the prompt, so every
      line here shapes what it does. Stored in <code>${esc(m.root)}</code>.</p>
      <p class="${m.blessing === "intact" ? "caveat good" : "caveat"}">${esc(state)}</p>
      ${m.tiers.map(t => `<h4>${esc(t.file)}, ${t.chars} of ${t.cap} characters</h4>
        ${t.entries.map(e => `<div class="entry"><span class="taint">${esc(e.taint)}</span> ${esc(e.text)}
          <button class="quiet" data-action="forgetMemory" ${args(e.text)}>Forget</button></div>`).join("")
          || (t.other.length ? "" : '<div class="empty">Empty.</div>')}${t.other.map(x => `<div class="entry">
          <span class="taint">not a memory line, but the model reads it</span> ${esc(x)}</div>`).join("")}`).join("")}
      <h4>Accept what is here</h4><p class="note">Same as <code>bucephalus memory --accept</code>. Forget removes a
      line. It does not accept the others.</p>
      <button class="btn" data-action="acceptMemory" ${args(m.fingerprint)}>Accept this memory</button>`;
  },
  async schedules() {
    const d = await api("/panels/schedules");
    return `<h3>Schedules</h3><p class="lede">Each firing creates a task that still needs its plan signed.
      Missed occurrences are recorded, never run late.</p>
      <p class="note">The console only lists them; <code>bucephalus supervise</code> fires them, including Run now.</p>
      <table><tr><th>When</th><th>Goal</th><th>Next</th><th class="r">Missed</th><th></th></tr>
      ${d.schedules.map(s => `<tr${s.sealed ? "" : ' class="integrity-row"'}><td><code>${esc(s.spec)}</code></td>
        <td>${esc(firstLine(s.goal))}${s.sealed ? "" : ' <strong class="st-needs">Changed since it was added, or never sealed; it will not fire. If it is yours, remove it and add it again.</strong>'}</td>
        <td>${s.paused ? '<span class="st-needs">Paused</span>' : s.next_fire === null ? "Never" : new Date(s.next_fire * 1000).toLocaleString()}</td><td class="r">${s.missed}</td>
        <td class="r acts"><button class="quiet" data-action="${s.paused ? "resumeSchedule" : "pauseSchedule"}" ${args(s.id)}>${s.paused ? "Resume" : "Pause"}</button>
          <button class="quiet" data-action="runSchedule" ${args(s.id)}>Run now</button>
          <button class="quiet" data-action="editSchedule" ${args(s.id, s.spec, s.goal, s.scope)}>Edit</button>
          <button class="quiet" data-action="removeSchedule" ${args(s.id)}>Remove</button></td></tr>`).join("")
        || '<tr><td colspan="5" class="empty">No schedules yet.</td></tr>'}</table>
      <h4 id="schFormH">Add a schedule</h4>
      <div class="grid2"><label class="field">When (cron: minute hour day month weekday)<input id="schSpec" placeholder="0 9 * * 1"></label>
      <label class="field">Workspace<input id="schScope" value="work"></label></div>
      <label class="field">Goal<textarea id="schGoal" placeholder="Summarise what changed in work/ this week."></textarea></label>
      <div class="row"><button class="btn primary" data-action="addSchedule" id="schSave">Add schedule</button>
        <button class="btn" data-action="cancelScheduleEdit" id="schCancel" hidden>Cancel</button></div>
      <h4>Parked runs</h4>${d.parked.map(n => `<div class="entry"><code>${esc(n.task_id || n.detail.schedule_id)}</code> ${esc(n.kind)}, ${ago(n.created_at)}</div>`).join("")
        || '<div class="empty">None.</div>'}`;
  },
  async channels() {
    const d = await api("/panels/channels");
    return `<h3>Channels</h3><p class="lede">Telegram is ${d.telegram.enabled ? "on" : "off"}. An empty allowlist
      means nobody, not everybody.</p>
      <h4>Allowed senders</h4><table><tr><th>Sender</th><th>Added in</th><th></th></tr>
      ${d.allowed.map(a => `<tr><td><code>${esc(a.sender)}</code></td><td>${a.source === "config" ? "Your config" : "This console"}</td>
        <td class="r"><button class="quiet" data-action="revokeSender" ${args(a.sender)}>Revoke</button></td></tr>`).join("")
        || '<tr><td colspan="3" class="empty">Nobody.</td></tr>'}</table>
      <h4>Allow a sender</h4><p class="note">Someone you allow can send this agent tasks over Telegram. Their tasks stay limited
        as channel tasks are: smaller budget, fewer tools. When one parks, the bot sends approve and deny buttons, and a press
        counts only from an allowed sender in that task's chat. Type the id twice to confirm.</p>
      <div class="page-tools"><label class="field">Telegram id<input id="alId" inputmode="numeric" autocomplete="off"></label>
        <label class="field">Type it again<input id="alId2" inputmode="numeric" autocomplete="off"></label>
        <button class="btn" data-action="allowSender">Allow</button></div>
      <h4>Dropped messages</h4><p class="note">From senders not on the list. Only a hash and a length are kept, never the text.</p>
      <table><tr><th>When</th><th>Sender</th><th>Why</th><th>Hash</th><th class="r">Length</th><th></th></tr>
      ${d.drops.map(x => `<tr><td>${ago(x.created_at)}</td><td><code>${esc(x.sender)}</code></td><td>${esc(x.reason)}</td>
        <td><code>${esc(String(x.body_sha256).slice(0, 12))}</code></td><td class="r">${x.body_len}</td>
        <td class="r"><button class="quiet" data-action="fillSender" ${args(x.sender)}>Allow this sender</button></td></tr>`).join("")
        || '<tr><td colspan="6" class="empty">None.</td></tr>'}</table>
      <h3>GitHub</h3><p class="lede">Merge setting: <code>github.merge</code> is ${esc(d.github.merge)}. In the default setting,
        a pull request merges by itself only when its required checks and the judge passed, branch protection
        allows it, the head is the commit it pushed, the diff leaves <code>.github/</code> alone, and the human who started the task is on the merge
        list and has write access. Otherwise it asks here first.</p>
      <table><tr><th>List</th><th>Login</th><th></th></tr>
      ${["trigger", "merge"].flatMap(l => d.github.lists[l].map(n => `<tr><td>${l}</td><td><code>${esc(n)}</code></td>
        <td class="r"><button class="quiet" data-action="denyGithub" ${args(l, n)}>Remove</button></td></tr>`)).join("")
        || '<tr><td colspan="3" class="empty">Nobody.</td></tr>'}</table>
      <h4>Add a login</h4><p class="note">Trigger: who may start tasks. Merge: whose tasks may merge without asking.
        GitHub only supplies facts: who acted, and whether they can write now. Type the login twice to confirm.</p>
      <div class="page-tools"><label class="field">List<select id="ghList"><option>trigger</option><option>merge</option></select></label>
        <label class="field">GitHub login<input id="ghLogin" autocomplete="off"></label>
        <label class="field">Type it again<input id="ghLogin2" autocomplete="off"></label>
        <button class="btn" data-action="allowGithub">Add</button></div>`;
  },
  async skills() {
    const d = await api("/skills");
    return `<h3>Skills</h3><p class="lede">A skill starts as a candidate. Only the gate can promote it, after enough paired trials.</p>
      <table><tr><th>Name</th><th>Version</th><th>Status</th><th></th></tr>
      ${d.skills.map(s => `<tr><td><button class="link" data-action="viewSkill" ${args(s.id)}><code>${esc(s.name)}</code></button></td><td>${s.version}</td>
        <td class="${s.status === "promoted" ? "st-done" : ""}">${esc(s.status)}</td>
        <td class="r"><button class="quiet" data-action="checkGate" ${args(s.id)}>Check the gate</button></td></tr>`).join("")
        || '<tr><td colspan="4" class="empty">No skills yet.</td></tr>'}</table>
      <div id="skillBody"></div>
      <h4>Add a candidate</h4>
      <div class="grid2"><label class="field">Name<input id="kName"></label>
      <label class="field">Applies when<input id="kWhen"></label></div>
      <label class="field">Body<textarea id="kBody"># skill name

What to do, in the words a model reads.</textarea></label>
      <button class="btn primary" data-action="addSkill">Add as a candidate</button>
      <h4>Import a skill file</h4>
      <p class="note">A Markdown skill from anywhere, such as another project. It arrives as an untrusted candidate and is
        never put in a prompt until the gate promotes it. A front matter <code>name</code> and <code>description</code>
        become its name and when it applies. The file is read here in the browser; only its text is sent.</p>
      <label class="note"><input type="checkbox" id="kNoEval"> It was written without seeing any eval suite task.
        Leave this off if you are not sure: the gate then refuses its trials until you declare it.</label>
      <label class="btn file-pick">Choose a skill file<input class="sr" type="file" id="kFile" accept=".md,.markdown,.txt"></label>`;
  },
  async suites() {
    return `<h3>Eval suites</h3><p class="lede">The tasks a skill is measured against. The gate needs
      <span id="minTrials">30</span> paired trials, so a suite needs at least that many tasks.</p>
      <table><tr><th>Suite</th><th>Tasks</th><th>Ready</th><th></th></tr><tbody id="suiteRows"></tbody></table>
      <h4>New suite</h4><div class="grid2"><label class="field">Name<input id="sName" placeholder="tps-analysis"></label>
      <label class="field">What it measures<input id="sDesc"></label></div>
      <button class="btn primary" data-action="createSuite">Create suite</button>
      <div id="suiteDetail" hidden>
        <h4 id="sdTitle"></h4><div id="shapeWarn"></div>
        <table><tr><th>Key</th><th>Goal</th><th>Check</th><th>Right answer</th><th></th></tr><tbody id="taskRows"></tbody></table>
        <h4>Add a task</h4>
        <div class="grid2"><label class="field">Key<input id="tKey"></label>
        <label class="field">Check<select id="tCrit" data-change="critChanged"></select></label></div>
        <label class="field">Goal<textarea id="tGoal"></textarea></label>
        <div class="grid2"><label class="field"><span id="tExpLabel">Expected answer (JSON)</span><textarea id="tExp">{"value": 42}</textarea></label>
        <label class="field">Answer shape (JSON Schema)<textarea id="tSchema"></textarea></label></div>
        <div class="grid2"><label class="field">Input files (JSON: name to contents)<textarea id="tFix"></textarea></label>
        <div><label class="field">Time budget, seconds<input id="tSecs" type="number" min="1"></label>
        <label class="field">A failure here vetoes the suite<select id="tCat"><option value="0">No</option><option value="1">Yes</option></select></label></div></div>
        <div class="row"><button class="btn primary" data-action="saveTask">Save task</button>
        <button class="btn" data-action="closeSuite">Close</button></div>
      </div>`;
  },
  async policy() {
    const p = await api("/policy");
    return `<h3>Reviewer policy</h3><p class="lede">What the reviewing model may approve on its own. Default is to
      refuse. In effect from <code>${esc(p.effective_source)}</code>.</p>
      <label class="field">Policy<textarea id="pBody" class="tall">${esc(p.body)}</textarea></label>
      <button class="btn primary" data-action="savePolicy">Save policy</button>`;
  },
  async integrity() {
    const d = await api("/panels/integrity");
    const crit = d.findings.filter(f => f.severity === "critical");
    return `<h3>Integrity</h3><p class="lede">Every task's record is a hash chain, checkpointed to an anchor kept
      outside the database. All ${d.tasks} are re-verified whenever the record changes, and at least every 30 seconds.</p>
      ${crit.length ? `<div class="integrity"><strong>${crit.length} record${crit.length > 1 ? "s do" : " does"} not verify.</strong>
        Do not approve anything until this is explained.</div>`
        : `<p class="caveat good">Every chain verifies.</p>`}
      <table><tr><th>Severity</th><th>Task</th><th>Finding</th></tr>
      ${d.findings.map(f => `<tr class="${f.severity === "critical" ? "integrity-row" : ""}"><td>${esc(f.severity)}</td>
        <td><code>${esc(f.task_id || "")}</code></td><td>${esc(f.detail)}</td></tr>`).join("")
        || '<tr><td colspan="3" class="empty">No findings.</td></tr>'}</table>
      <h4>Anchor</h4><dl class="kv"><dt>File</dt><dd><code>${esc(d.anchor.path)}</code></dd>
      <dt>Checkpoints</dt><dd>${d.anchor.entries}</dd>
      <dt>Last written</dt><dd>${d.anchor.last_written ? new Date(d.anchor.last_written * 1000).toLocaleString() : "never"}</dd></dl>`;
  },
  async measurement() {
    const d = await api("/panels/measurement");
    return `<h3>Measurement</h3><p class="lede">What produced the numbers: versions, the profile, the run records,
      and which paths have ever run for real in this database.</p>
      <dl class="kv"><dt>Harness version</dt><dd>${d.harness_version}</dd><dt>Toolset version</dt><dd>${d.toolset_version}</dd>
      <dt>Profile</dt><dd>${esc(d.profile)}</dd></dl>
      <h4>Has it ever run here?</h4>${d.inventory ? `<table><tr><th>Path</th><th>State</th><th class="r">Count</th></tr>
        ${d.inventory.map(r => `<tr><td>${esc(r.row)}</td><td>${esc(r.state)}</td><td class="r">${esc(r.n ?? "")}</td></tr>`).join("")}</table>`
        : '<p class="note">The inventory needs bench/ beside the source; an installed copy has none.</p>'}
      <h4>Run records</h4><table>${d.runs.map(r => `<tr><td><code>${esc(r.name)}</code></td><td class="r">${ktok(r.bytes)}B</td>
        <td>${ago(r.modified)}</td></tr>`).join("") || '<tr><td class="empty">None yet.</td></tr>'}</table>`;
  },
  async settings() {
    const d = await api("/panels/settings");
    const presets = (await api("/presets")).presets;
    return `<h3>Settings</h3><p class="lede">Read from the config this console was started with. Change them there, or on the Config page,
      which rewrites the file after a backup; changes take effect at the next start.</p>
      <h4>Appearance</h4><div class="row">
        <button class="btn" data-action="toggleTheme">Switch to ${document.documentElement.dataset.theme === "light" ? "dark" : "light"}</button>
        <label class="btn file-pick">Choose a background image<input class="sr" type="file" id="bgFile"
          accept="image/png,image/jpeg,image/webp" data-change="setBackground"></label>
        ${BG.source === "chosen" ? '<button class="btn" data-action="removeBackground">Remove the background image</button>' : ""}</div>
      <p class="note">${BG.source === "chosen" ? "Showing the image you chose." : BG.source === "config"
        ? "Showing the image named in your config (ui.background_image)." : "No image: showing the built-in background."}
        PNG, JPEG or WebP, up to 8 MB. It is kept on this computer, beside your other Bucephalus data, and stays until
        you remove it.</p>
      <h4>Notifications</h4><p class="note">A desktop notification when something needs you, a few seconds after it arrives,
      only while this tab is in the background. ${"Notification" in window ? `Now: ${esc(Notification.permission)}.` : "Not available here."}</p>
      <button class="btn" data-action="enableNotifications">Turn on notifications</button>
      <h4>Presets</h4><p class="note">A named set of the model each role uses, the workspace and the budget. Apply one
        and new tasks start from it; each task records which preset it started from. Change a field by hand and the
        preset label drops, so the record never claims a preset you did not use. No persona text: the agent's
        instructions stay the same, so measurements still compare.</p>
      <table><tr><th>Preset</th><th>Models</th><th>Workspace</th><th>Budget</th><th></th></tr>
      ${presets.map(p => `<tr><td>${esc(p.name)}</td><td><code>${esc(p.body.executor_model || "as now")}</code> /
        <code>${esc(p.body.reviewer_model || "as now")}</code></td><td><code>${esc(p.body.scope)}</code></td>
        <td>${p.body.budget_usd == null ? "default" : "$" + p.body.budget_usd}</td>
        <td class="r acts"><button class="quiet" data-action="applyPreset" ${args(p.name)}>Apply</button>
          <button class="quiet" data-action="deletePreset" ${args(p.name)}>Delete</button></td></tr>`).join("")
        || '<tr><td colspan="5" class="empty">No presets yet.</td></tr>'}</table>
      <div class="page-tools"><label class="field">Name<input id="presetName" autocomplete="off" maxlength="40"></label>
        <button class="btn" data-action="savePreset">Save what the composer uses now</button></div>
      <h4>Long files</h4><p class="note">How a file longer than the model can take at once reaches it. For new tasks;
      your config file is not changed.</p>
      <label class="field"><select id="longFiles" data-change="longFiles" aria-label="Long files">${d.long_files.choices.map(c =>
        `<option value="${esc(c)}"${c === d.long_files.mode ? " selected" : ""}>${esc(LONG_FILES[c] || c)}</option>`).join("")}</select></label>
      <h4>Models</h4><table><tr><th>Name</th><th>Kind</th><th>Model</th><th>Trust</th><th class="r">Window</th></tr>
      ${d.backends.map(b => `<tr><td>${esc(b.name)}</td><td>${esc(b.kind)}</td><td><code>${esc(b.model)}</code></td>
        <td>${esc(b.tier)}</td><td class="r">${ktok(b.window)}</td></tr>`).join("")}</table>
      <h4>Profile and limits</h4><dl class="kv"><dt>Profile</dt><dd>${esc(d.profile)}</dd>
      ${Object.entries(d.limits).map(([k, v]) => `<dt>${esc(k.replace(/_/g, " "))}</dt><dd>${esc(v)}</dd>`).join("")}</dl>
      <h4>Autonomy</h4><dl class="kv">${Object.entries(d.autonomy).map(([k, v]) => `<dt>${esc(k.replace(/_/g, " "))}</dt><dd>${esc(v)}</dd>`).join("")}</dl>
      <h4>Where state lives</h4><dl class="kv"><dt>Project</dt><dd><code>${esc(d.root)}</code></dd>
      <dt>Database and records</dt><dd><code>${esc(d.state_dir)}</code></dd></dl>`;
  },
  async logs() {
    const d = await api("/panels/logs");
    return `<h3>Logs</h3><p class="lede">The newest events on every task's record. The same events, in full, are
      under each task.</p>
      <table><tr><th>When</th><th>Task</th><th>Event</th></tr>
      ${d.events.map(e => `<tr><td>${ago(e.at)}</td><td><code>${esc(String(e.task_id).slice(0, 14))}</code></td><td><code>${esc(e.type)}</code></td></tr>`).join("")}</table>`;
  },
};

async function patchConversation(id, field, value) {
  if (await changeConversation(id, {[field]: value})) openPane("sessions");
}
function exportOne(id, title) {
  download(`/conversations/${id}/export?format=md`, `${String(title).slice(0, 60).replace(/[^\w.-]+/g, "-")}.md`);
}
function sessArchived() { S.sessArch = !S.sessArch; openPane("sessions"); }
function filesBench() { S.filesBench = !S.filesBench; openPane("files"); }
function markWorkspace(id) {
  $$(".task-list .side-item").forEach(b => b.setAttribute("aria-current", String(b.dataset.args === JSON.stringify([id]))));
}
function pickWorkspace(id) {
  if (filesPage() && !ideMayLeave()) return;
  S.filesPath = "";
  markWorkspace(id);
  if (filesPage()) ideReset(id); else F("filePreview").textContent = "";
  loadFiles(id, "");
}
async function modelCall(req, done) {
  try { const r = await req; toast(r.warning || done(r), !!r.warning); } catch (e) { toast(e.message, true); }
  loadModels(); if (S.pane === "models" && !$("#control").hidden) openPane("models");
}
function useModel(m) { dropPreset(); modelCall(post("/models/select", {model: m}), () => `New tasks run on ${m}.`); }
function useReviewer(m) {
  dropPreset();
  modelCall(post("/models/select", {model: m, slot: MODELS.reviewer.slot}), () => `The reviewer now runs on ${m}.`);
}
function loadModel(m) { toast(`Loading ${m}`); modelCall(post("/models/run", {model: m}), r => `${m} is loaded (${r.seconds} s).`); }
function unloadModel(m) { modelCall(post("/models/unload", {model: m}), () => `${m} is out of memory.`); }
function anDays(n) { S.anDays = n; openPane("analytics"); }
async function readDoc(name) {
  let d;
  try { d = await api("/documents/" + encodeURIComponent(name)); } catch (e) { return toast(e.message, true); }
  S.doc = name;
  $$(".doc-list .side-item").forEach(b => b.setAttribute("aria-current", String(b.dataset.args === JSON.stringify([name]))));
  const el = $("#docBody"); if (!el) return;
  el.innerHTML = renderMarkdown(d.text); el.scrollTop = 0;
}
async function makeBackup() {
  try { const r = await post("/system/backup", {}); toast(r.problems.length ? `Wrote ${r.name}, but it fails its check: ${r.problems[0]}` : `Wrote ${r.name}.`, r.problems.length > 0); openPane("system"); }
  catch (e) { toast(e.message, true); }
}
async function checkBackup(name) {
  let r;
  try {
    r = await post(`/system/backups/${encodeURIComponent(name)}/check`, {});
  } catch (e) { return toast(e.message, true); }
  toast(r.ok ? `${name} verifies: ${r.tasks} tasks, ${r.events} records.`
             : `${name} does not verify: ${r.problems[0]}`, !r.ok);
}
function getBackup(name) { download(`/system/backups/${encodeURIComponent(name)}`, name); }
async function reviewConfig() {
  const changes = {};
  for (const i of $$(".cfg-in")) {
    const e = S.cfg.editable.find(x => x.path === i.dataset.path);
    const v = i.dataset.kind === "int" || i.dataset.kind === "float" ? Number(i.value) : i.value;
    if (v !== e.value) changes[i.dataset.path] = v;
  }
  if (!Object.keys(changes).length) return toast("Nothing changed.", true);
  let p;
  try {
    p = await post("/config/propose", {changes});
  } catch (e) { return toast(e.message, true); }
  S.cfgProposal = p;
  const box = F("cfgReview");
  box.innerHTML = `<h4>Review</h4><table><tr><th>Setting</th><th>Now</th><th>Becomes</th></tr>
    ${p.diff.map(x => `<tr><td><code>${esc(x.path)}</code></td><td>${esc(String(x.old))}</td><td>${esc(String(x.new))}</td></tr>`).join("")}</table>
    ${p.error ? `<p class="caveat">The loader would refuse this: ${esc(p.error)}</p>` : `
    ${p.loosens.map(f => `<label class="note"><input type="checkbox" class="cfg-ack" data-path="${esc(f.path)}">
      <code>${esc(f.path)}</code>: ${esc(f.why)}. I accept this.</label>`).join("")}
    <label class="field">Type <code>${esc(p.phrase)}</code> to write it
      <input id="cfgPhrase" autocomplete="off"></label>
    <button class="btn primary" data-action="applyConfig">Apply</button>`}`;
}
async function applyConfig() {
  const acks = $$(".cfg-ack").filter(c => c.checked).map(c => c.dataset.path);
  try {
    const r = await post("/config/apply", {hash: S.cfgProposal.hash, phrase: $("#cfgPhrase").value.trim(), acks});
    toast(`Written. Backup ${r.backup}. It takes effect at the next start.`);
  } catch (e) { return toast(e.message, true); }
  S.cfgProposal = null; openPane("config");
}
async function addHook() {
  try {
    const r = await post("/webhooks", {name: $("#hkName").value.trim(), goal: $("#hkGoal").value.trim(), scope: $("#hkScope").value.trim() || "work"});
    S.hookSecret = r;
  } catch (e) { return toast(e.message, true); }
  openPane("webhooks");
}
async function toggleHook(name, enabled) {
  try { await post(`/webhooks/${encodeURIComponent(name)}/enabled`, {enabled: enabled === true || enabled === "true"}); }
  catch (e) { toast(e.message, true); }
  openPane("webhooks");
}
async function deleteHook(name) {
  if (!confirm(`Delete ${name}? Scripts that call it will be refused.`)) return;
  try { await api(`/webhooks/${encodeURIComponent(name)}`, {method: "DELETE"}); toast(`Deleted ${name}.`); }
  catch (e) { toast(e.message, true); }
  openPane("webhooks");
}
function fillSender(sender) {
  $("#alId").value = sender; $("#alId2").value = ""; $("#alId2").focus();
  toast("Type the id again to allow it.");
}
async function allowSender() {
  const sender = $("#alId").value.trim(), confirm = $("#alId2").value.trim();
  try {
    await post("/channels/telegram/allow", {sender, confirm});
    toast(`Allowed ${sender}. The bot hears them from the next message.`);
  } catch (e) { return toast(e.message, true); }
  openPane("channels");
}
async function allowGithub() {
  const list = $("#ghList").value, login = $("#ghLogin").value.trim(), confirm = $("#ghLogin2").value.trim();
  try {
    await post("/channels/github/allow", {login, list, confirm});
    toast(`Added ${login} to ${list}.`);
  } catch (e) { return toast(e.message, true); }
  openPane("channels");
}
async function denyGithub(list, login) {
  if (!confirm(`Remove ${login} from ${list}?`)) return;
  try {
    await api(`/channels/github/allow/${encodeURIComponent(list)}/${encodeURIComponent(login)}`, {method: "DELETE"});
    toast(`Removed ${login} from ${list}.`);
  } catch (e) { toast(e.message, true); }
  openPane("channels");
}
async function revokeSender(sender) {
  if (!confirm(`Stop listening to ${sender}?`)) return;
  try {
    await api(`/channels/telegram/allow/${encodeURIComponent(sender)}`, {method: "DELETE"});
    toast(`Revoked ${sender}.`);
  } catch (e) { toast(e.message, true); }
  openPane("channels");
}
async function saveKey(name) {
  const input = $$(".key-in").find(i => i.dataset.key === name), value = input ? input.value : "";
  if (input) input.value = "";
  if (!value.trim()) return toast("Type the new value first.", true);
  try {
    await api(`/keys/${encodeURIComponent(name)}`, {method: "PUT", body: JSON.stringify({value})});
    toast(`Saved ${name}. It is not shown again.`);
  } catch (e) { toast(e.message, true); }
  openPane("keys");
}
async function clearKey(name) {
  if (!confirm(`Clear ${name} from this console? Anything using it stops working until you set it again.`)) return;
  try {
    await api(`/keys/${encodeURIComponent(name)}`, {method: "DELETE"});
    toast(`Cleared ${name}.`);
  } catch (e) { toast(e.message, true); }
  openPane("keys");
}
async function testMcp(name) {
  toast(`Starting ${name}`);
  try { S.mcpTest = Object.assign({name}, await post(`/mcp/${encodeURIComponent(name)}/test`, {})); }
  catch (e) { return toast(e.message, true); }
  openPane("mcp");
}
async function forgetMemory(text) {
  if (!confirm(`Forget this line?\n\n${text}`)) return;
  try { const r = await post("/memory/forget", {text}); toast(`Forgot ${r.removed.length} line${r.removed.length === 1 ? "" : "s"}.${
      r.blessing === "intact" ? "" : " The rest still waits for you to accept it."}`); openPane("memory"); }
  catch (e) { toast(e.message, true); }
}
async function addSchedule() {
  const body = {spec: $("#schSpec").value.trim(), goal: $("#schGoal").value.trim(), scope: $("#schScope").value.trim() || "work"};
  const editing = S.schedEdit;
  try {
    if (editing) await api("/schedules/" + editing, {method: "PUT", body: JSON.stringify(body)});
    else await post("/schedules", body);
    toast(editing ? "Saved as a new schedule; the old one is removed." : "Scheduled. Each firing drafts a task whose plan you still sign.");
    openPane("schedules");
  } catch (e) { toast(e.message, true); }
}
function editSchedule(id, spec, goal, scope) {
  S.schedEdit = id; $("#schSpec").value = spec; $("#schGoal").value = goal; $("#schScope").value = scope;
  $("#schFormH").textContent = "Edit a schedule"; $("#schSave").textContent = "Save as a new schedule";
  $("#schCancel").hidden = false; $("#schSpec").focus();
}
function cancelScheduleEdit() { openPane("schedules"); }
async function scheduleCall(req, done) {
  try { await req; toast(done); } catch (e) { toast(e.message, true); }
  openPane("schedules");
}
function pauseSchedule(id) { scheduleCall(post(`/schedules/${id}/pause`, {}), "Paused. Its occurrences are recorded as missed until you resume it."); }
function resumeSchedule(id) { scheduleCall(post(`/schedules/${id}/resume`, {}), "Resumed from the next occurrence."); }
function runSchedule(id) { scheduleCall(post(`/schedules/${id}/run`, {}), "Fired. bucephalus supervise runs it, and its plan still needs your signature."); }
async function archiveOlder() {
  const days = Number($("#arDays").value);
  try {
    const {count} = await post("/conversations/archive_older", {days, dry_run: true});
    if (!count) return toast(`Nothing idle for more than ${days} days. Pinned and unfinished conversations stay.`);
    if (!confirm(`Archive ${count} conversation${count === 1 ? "" : "s"} idle for more than ${days} days? Nothing is deleted; they move under Show archived.`)) return;
    const r = await post("/conversations/archive_older", {days});
    toast(`Archived ${r.count}.`); S.lastSide = ""; loadSide(); openPane("sessions");
  } catch (e) { toast(e.message, true); }
}
async function newFolder() {
  if (!S.filesTask) return toast("Pick a task first.", true);
  const name = prompt(`New folder in ${S.filesPath || "work"}/`);
  if (!name || !name.trim()) return;
  try { const r = await post(`/tasks/${S.filesTask}/files/mkdir`, {path: `${S.filesPath || "work"}/${name.trim()}`});
        toast(`Made ${r.path}/.`); loadFiles(S.filesTask, S.filesPath || "work"); }
  catch (e) { toast(e.message, true); }
}
async function removeFile() {
  const p = S.fileOpen;
  if (!S.filesTask || !p || !confirm(`Remove ${p}? Only a file you added, unchanged since, can be removed.`)) return;
  try { await api(`/tasks/${S.filesTask}/files?path=${encodeURIComponent(p)}`, {method: "DELETE"});
        toast(`Removed ${p}.`); if (filesPage()) ideForget(p); else F("filePreview").textContent = "";
        loadFiles(S.filesTask, S.filesPath || "work"); }
  catch (e) { toast(e.message, true); }
}
async function removeSchedule(id) {
  try { await api("/schedules/" + id, {method: "DELETE"}); toast("Removed."); openPane("schedules"); }
  catch (e) { toast(e.message, true); }
}
async function viewSkill(id) {
  try { const s = await api("/skills/" + id);
        $("#skillBody").innerHTML = `<h4>${esc(s.name)}, version ${s.version}, ${esc(s.status)}</h4>
          <p class="note">Applies when: ${esc((s.contract || {}).applies_when || "unstated")}</p>
          <div class="md skill-md">${renderMarkdown(s.body)}</div>`;
        $("#skillBody").scrollIntoView({block: "nearest"}); }
  catch (e) { toast(e.message, true); }
}
let MODELS = null;
async function loadModels(chosen) {
  const applied = S.presetBody;
  try { MODELS = await api("/models"); } catch { return; }
  if (S.preset && applied === S.presetBody && [[applied.executor_model, MODELS.executor], [applied.reviewer_model, MODELS.reviewer || MODELS.executor]]
      .some(([want, now]) => want && (!now || now.model !== want))) dropPreset();
  const ex = MODELS.executor, pick = $("#modelPick"), btn = $("#runModel");
  if (!ex) return;
  const srv = MODELS.servers.find(s => s.endpoint === ex.endpoint);
  const names = ex.local && srv && srv.up ? srv.installed.map(m => m.name) : [];
  if (!names.includes(ex.model)) names.unshift(ex.model);
  const html = names.map(n => `<option ${n === ex.model ? "selected" : ""}>${esc(n)}</option>`).join("");
  if (chosen || document.activeElement !== pick) {   // drawing the list again closes it in the user's hands
    if (pick._html !== html || pick.value !== ex.model) { pick._html = html; pick.innerHTML = html; }
    pick.disabled = !ex.local || !(srv && srv.up);
    pick.title = !ex.local ? "Not marked as a local model server: add model_server: ollama to this backend in the config, then restart" : srv && srv.up ? "The model the next task runs on"
               : "The model server is not running; Run model starts it";
  }
  btn.hidden = !ex.local || !srv || !srv.managed;
  const loaded = srv && srv.loaded.some(m => m.name === pick.value);
  btn.textContent = !srv || !srv.up ? "Start and run" : loaded ? "Running" : "Run model";
  btn.classList.toggle("on", !!loaded);
  btn.title = loaded ? "Loaded in memory and kept warm for 30 minutes" : "Load this model so the first step does not wait for it";
  const warn = $("#modelWarn");
  if (warn.textContent !== (ex.warning || "")) { warn.hidden = !ex.warning; warn.textContent = ex.warning || ""; }
}
async function runModel() {
  const btn = $("#runModel"), model = $("#modelPick").value;
  btn.disabled = true; btn.innerHTML = `<span class="spin"></span> Loading`;
  try { const r = await post("/models/run", {model}); toast(r.warning || `${model} is loaded (${r.seconds} s).`, !!r.warning); }
  catch (e) { toast(e.message, true); }
  btn.disabled = false; loadModels();
}
$("#modelPick").addEventListener("change", async e => {
  const model = e.target.value;
  try { const r = await post("/models/select", {model}); toast(r.warning || `New tasks run on ${model}.`, !!r.warning); }
  catch (err) { toast(err.message, true); }
  loadModels(true);
});
const LONG_FILES = {
  pages: "In pages (default): one page at a time, the context stays small",
  elide: "Head and tail: the middle only if the model asks for it",
  whole: "Whole: in full, using more of the context window",
};
async function setLongFiles(mode) {
  try { await post("/settings/long_files", {mode}); toast(`New tasks read long files: ${LONG_FILES[mode]}.`); }
  catch (err) { toast(err.message, true); openPane("settings"); }
}
async function acceptMemory(fingerprint) {
  try { const r = await post("/memory/accept", {fingerprint}); toast(`Accepted (was ${r.before}).`); openPane("memory"); }
  catch (e) { toast(e.message, true); }
}

let SUITE = null;
async function loadSuites() {
  let d;
  try { d = await api("/suites"); } catch (e) { return toast(e.message, true); }
  if (!$("#minTrials")) return;
  $("#minTrials").textContent = d.min_paired_trials;
  $("#suiteRows").innerHTML = d.suites.length ? d.suites.map(s => {
    const pct = Math.min(100, Math.round(100 * s.n_tasks / d.min_paired_trials));
    return `<tr><td><button class="link" data-action="openSuite" ${args(s.id)}>${esc(s.name)}</button>
        <div class="note">${esc(s.description)}</div></td>
      <td>${s.n_tasks}<div class="meter"><i data-pct="${pct}"></i></div></td>
      <td>${s.ready ? "Ready" : `${d.min_paired_trials - s.n_tasks} more to go`}</td>
      <td class="r"><button class="quiet" data-action="delSuite" ${args(s.id, s.name)}>Delete</button></td></tr>`;
  }).join("") : `<tr><td colspan="4" class="empty">No suites yet. Name one below to start.</td></tr>`;
}
async function createSuite() {
  const name = $("#sName").value.trim();
  if (!name) return toast("Give the suite a name first.", true);
  try { const s = await post("/suites", {name, description: $("#sDesc").value});
        $("#sName").value = ""; $("#sDesc").value = ""; toast("Suite created."); await loadSuites(); openSuite(s.id); }
  catch (e) { toast(e.message, true); }
}
async function delSuite(id, name) {
  if (!confirm(`Delete the suite "${name}" and all its tasks?`)) return;
  try { await api("/suites/" + id, {method: "DELETE"}); } catch (e) { return toast(e.message, true); }
  if (SUITE && SUITE.id === id) closeSuite();
  toast("Suite deleted."); loadSuites();
}
async function openSuite(id) {
  try { SUITE = await api("/suites/" + id); } catch (e) { return toast(e.message, true); }
  $("#tCrit").innerHTML = SUITE.verifiers.filter(v => v !== "always_pass")
    .map(v => `<option ${v === "expected_value" ? "selected" : ""}>${esc(v)}</option>`).join("");
  $("#sdTitle").textContent = `${SUITE.name}: ${SUITE.n_tasks} of ${SUITE.min_paired_trials} tasks`;
  $("#suiteDetail").hidden = false; critChanged(); renderTasks();
}
function closeSuite() { SUITE = null; $("#suiteDetail").hidden = true; }
function critChanged() {
  const c = $("#tCrit").value;
  $("#tExpLabel").textContent = c === "contains_all" ? "Strings that must appear (JSON list)" : "Expected answer (JSON)";
  if (c === "contains_all" && $("#tExp").value.trim().startsWith("{")) $("#tExp").value = '["compressor", "filter"]';
}
function checksCorrectness(t) {
  const s = t.output_schema || {};
  return !!(s["x-expected"] || s["x-contains"] || ["verify_program", "pytest"].includes(t.success_criterion));
}
function renderTasks() {
  const shapeOnly = SUITE.tasks.filter(t => !checksCorrectness(t));
  $("#shapeWarn").innerHTML = !SUITE.tasks.length ? "" : shapeOnly.length
    ? `<p class="caveat"><b>${shapeOnly.length} of ${SUITE.tasks.length} tasks can't catch a wrong answer:</b>
       ${shapeOnly.map(t => `<code>${esc(t.key)}</code>`).join(", ")}. A suite of these reports a pass rate that means nothing.</p>`
    : `<p class="caveat good">All ${SUITE.tasks.length} tasks check the answer, not only its shape.</p>`;
  $("#taskRows").innerHTML = SUITE.tasks.length ? SUITE.tasks.map(t => {
    const s = t.output_schema || {};
    const right = s["x-expected"] ? `<code>${esc(JSON.stringify(s["x-expected"]))}</code>`
      : s["x-contains"] ? `<code>${esc(JSON.stringify(s["x-contains"]))}</code>` : "Shape only";
    return `<tr><td><code>${esc(t.key)}</code>${t.catastrophic ? " (veto)" : ""}</td>
      <td>${esc(t.goal.slice(0, 90))}</td><td><code>${esc(t.success_criterion)}</code></td><td>${right}</td>
      <td class="r"><button class="quiet" data-action="delTask" ${args(t.id)}>Delete</button></td></tr>`;
  }).join("") : `<tr><td colspan="5" class="empty">No tasks yet.</td></tr>`;
}
function parseJSON(text, field) {
  const t = (text || "").trim(); if (!t) return {};
  try { return JSON.parse(t); } catch (e) { throw new Error(`${field} isn't valid JSON: ${e.message}`); }
}
async function saveTask() {
  if (!SUITE) return;
  try {
    const crit = $("#tCrit").value;
    const schema = parseJSON($("#tSchema").value, "Answer shape");
    const expected = parseJSON($("#tExp").value, "Expected answer");
    if (crit === "expected_value") schema["x-expected"] = expected;
    if (crit === "contains_all") schema["x-contains"] = expected;
    await post(`/suites/${SUITE.id}/tasks`, {
      key: $("#tKey").value.trim(), goal: $("#tGoal").value.trim(), success_criterion: crit,
      output_schema: schema, fixtures: parseJSON($("#tFix").value, "Input files"),
      budget_seconds: Number($("#tSecs").value) || null, catastrophic: $("#tCat").value === "1"});
    $("#tKey").value = ""; $("#tGoal").value = ""; toast("Task saved.");
    await openSuite(SUITE.id); loadSuites();
  } catch (e) { toast(e.message, true); }
}
async function delTask(id) {
  try { await api(`/suites/${SUITE.id}/tasks/${id}`, {method: "DELETE"}); } catch (e) { return toast(e.message, true); }
  toast("Task deleted."); await openSuite(SUITE.id); loadSuites();
}
async function importSkillFile(e) {
  const f = e.target.files && e.target.files[0];
  e.target.value = "";
  if (!f) return;
  if (f.size > 64 * 1024) return toast("A skill file is at most 64 KB.", true);
  try {
    const r = await post("/skills/import", {file_name: f.name, text: await f.text(), drafted_from_none: $("#kNoEval").checked});
    toast(`Imported ${f.name} as candidate ${r.id.slice(0, 12)}. Run paired trials, then check the gate.`);
  } catch (err) { return toast(err.message, true); }
  openPane("skills");
}
async function addSkill() {
  try { await post("/skills", {name: $("#kName").value.trim(), body: $("#kBody").value, applies_when: $("#kWhen").value.trim()});
        toast("Added as a candidate."); openPane("skills"); }
  catch (e) { toast(e.message, true); }
}
async function checkGate(id) {
  try { const d = await api("/gate/" + id); toast(`${d.verdict}: ${d.reason}`, d.verdict !== "promote"); }
  catch (e) { toast(e.message, true); }
}
async function savePolicy() {
  try { await api("/policy", {method: "PUT", body: JSON.stringify({body: $("#pBody").value})});
        toast("Policy saved. It applies from the next review."); openPane("policy"); }
  catch (e) { toast(e.message, true); }
}
const COMMANDS = [
  ["New run", "newConversation"], ["Search runs", "focusSearch"],
  ["Show or hide archived conversations", "toggleArchived"], ["Tasks started elsewhere", "openLooseList"],
  ["Show or hide the file panel", "toggleFiles"], ["Show or hide the sidebar", "toggleSide"],
  ["View: Normal, answers only", "setView", "normal"], ["View: Thinking", "setView", "thinking"],
  ["View: Verbose, every step as text", "setView", "verbose"], ["View: Graph", "setView", "graph"],
  ["Switch light or dark", "toggleTheme"],
  ["Pin or unpin this conversation", "pinConversation"], ["Export this conversation as Markdown", "exportConversation", "md"],
  ["Export this conversation as JSON", "exportConversation", "json"], ["Turn on notifications", "enableNotifications"],
  ["Reopen the last page", "openControl"], ["Sessions", "openPane", "sessions"], ["Files", "openPane", "files"],
  ["Models", "openPane", "models"], ["Graph of every conversation", "openPane", "map"], ["Analytics", "openPane", "analytics"], ["Memory", "openPane", "memory"], ["Schedules", "openPane", "schedules"],
  ["Channels", "openPane", "channels"], ["Skills", "openPane", "skills"], ["Eval suites", "openPane", "suites"],
  ["Reviewer policy", "openPane", "policy"], ["Integrity", "openPane", "integrity"],
  ["Measurement", "openPane", "measurement"], ["Settings", "openPane", "settings"], ["Logs", "openPane", "logs"], ["Docs", "openPane", "docs"], ["System", "openPane", "system"], ["MCP", "openPane", "mcp"], ["Keys", "openPane", "keys"], ["Config", "openPane", "config"], ["Webhooks", "openPane", "webhooks"],
];
let PAL = [], PAL_I = 0;
function openPalette() {
  if ($("#palette").hidden) RETURN_FOCUS = document.activeElement;
  $("#palette").hidden = false; $("#palInput").value = ""; renderPalette(); $("#palInput").focus();
}
function closePalette() { $("#palette").hidden = true; restoreFocus(); }
function renderPalette() {
  const q = $("#palInput").value.toLowerCase().trim();
  PAL = COMMANDS.filter(c => !q || c[0].toLowerCase().includes(q));
  PAL_I = Math.min(PAL_I, Math.max(0, PAL.length - 1));
  $("#palList").innerHTML = PAL.map((c, i) => `<li role="option" id="pal-${i}" aria-selected="${i === PAL_I}"
      data-pal="${i}">${esc(c[0])}</li>`).join("") || '<li class="empty">No command matches.</li>';
  $("#palInput").setAttribute("aria-activedescendant", PAL.length ? "pal-" + PAL_I : "");
  if (PAL.length) $("#pal-" + PAL_I).scrollIntoView({block: "nearest"});
}
function runPalette(i) {
  const c = PAL[i]; if (!c) return;
  closePalette();
  if (!["openControl", "openPane", "toggleTheme", "enableNotifications"].includes(c[1])) showPage(false);
  ACTIONS[c[1]](...c.slice(2));
}
$("#palInput").addEventListener("input", () => { PAL_I = 0; renderPalette(); });
$("#palInput").addEventListener("keydown", e => {
  if (e.key === "ArrowDown") { PAL_I = Math.max(0, Math.min(PAL.length - 1, PAL_I + 1)); renderPalette(); e.preventDefault(); }
  else if (e.key === "ArrowUp") { PAL_I = Math.max(0, PAL_I - 1); renderPalette(); e.preventDefault(); }
  else if (e.key === "Enter") { runPalette(PAL_I); e.preventDefault(); }
});
$("#palList").addEventListener("click", e => { const li = e.target.closest("[data-pal]"); if (li) runPalette(Number(li.dataset.pal)); });
function focusSearch() { showPage(false); $("#app").classList.remove("side-closed"); $("#app").classList.add("side-open"); $("#convSearch").focus(); }

function trapTab(e) {
  const box = !$("#palette").hidden ? $("#palette") : null;
  if (!box || e.key !== "Tab") return;
  const f = [...box.querySelectorAll("button, input, textarea, select, [tabindex]:not([tabindex='-1'])")]
    .filter(x => !x.disabled && x.offsetParent !== null);
  if (!f.length) return;
  const first = f[0], last = f[f.length - 1];
  if (!box.contains(document.activeElement)) { e.preventDefault(); first.focus(); }
  else if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
}
document.addEventListener("keydown", e => {
  trapTab(e);
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openPalette(); }
  else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "b") { e.preventDefault(); toggleSide(); }
  else if (e.altKey && !e.ctrlKey && !e.metaKey && /^[1-4]$/.test(e.key)) { e.preventDefault(); setView(Object.keys(VIEWS)[Number(e.key) - 1]); }
  else if ((e.key === "Enter" || e.key === " ") && e.target instanceof Element && e.target.matches("[role=button][data-action]")) {
    e.preventDefault(); e.target.dispatchEvent(new MouseEvent("click", {bubbles: true}));
  }
  else if (e.key === "Escape") {
    if (!$("#palette").hidden) closePalette();
    else if ($("details.more[open], .pages details[open]")) $("details.more[open], .pages details[open]").open = false;
    else closeSideOnPhone();
  }
});
$("#palette").addEventListener("click", e => { if (e.target === $("#palette")) closePalette(); });

const ACTIONS = {openPr, ideDir, ideFile, ideTab, ideClose, ideNew, ideCopy, ideSave, ideSource, ideEdit, ideEditCancel, ideEditSave, ideUndo, branchConversation, mergeConversation, pickMerge, mergeThis, cancelMerge, checkBackup, savePreset, applyPreset, deletePreset, deleteConversation, newConversation, selectConversation, renameConversation, archiveConversation, 
  toggleArchived, openLooseList, openTaskAlone, openTaskOf, draft, showSendBack, sign, sendBack, decide,
  toggleFiles, toggleSide, openFile, openControl, closeControl, openPane, openPalette, focusSearch,
  toggleTheme, removeBackground, acceptMemory, createSuite, saveTask, closeSuite, addSkill, savePolicy,
  openSuite, delSuite, delTask, checkGate, pinConversation, exportConversation, enableNotifications,
  runModel, stopTask, resumeTask, toggleTool, setView, closeTrace, traceTask, traceNode, closeTraceDetail, showRewind, showChanges, doRewind, askAgain, editAsk, copyAnswer, copyCode, forgetMemory, addSchedule, removeSchedule, viewSkill,
  patchConversation, exportOne, sessArchived, filesBench, pickWorkspace, useModel, useReviewer, loadModel, unloadModel, anDays, readDoc,
  editSchedule, cancelScheduleEdit, pauseSchedule, resumeSchedule, runSchedule, archiveOlder, newFolder, removeFile, makeBackup, getBackup, testMcp, saveKey, clearKey, fillSender, allowSender, revokeSender, allowGithub, denyGithub, closeMapInfo, reviewConfig, applyConfig, addHook, toggleHook, deleteHook};
document.addEventListener("click", e => {
  $$("details.more[open], .pages details[open]").forEach(d => { if (!d.contains(e.target)) d.open = false; });
  const el = e.target.closest("[data-action]");
  if (!el || !ACTIONS[el.dataset.action]) return;
  const menu = el.closest("details.more"); if (menu) menu.open = false;
  ACTIONS[el.dataset.action](...(el.dataset.args ? JSON.parse(el.dataset.args) : [el]));
});
document.addEventListener("input", e => {
  if (e.target.dataset && e.target.dataset.confirm !== undefined) {
    S.typed.set(e.target.dataset.for, e.target.value);
    const b = document.getElementById("al-" + e.target.dataset.for);
    if (b) b.disabled = S.unsafe || e.target.value.trim() !== e.target.dataset.confirm;
    return;
  }
  if (e.target.id !== "docQ") return;
  const q = e.target.value.trim().toLowerCase();
  $$(".doc-list .side-item").forEach(b => { b.hidden = !b.dataset.title.includes(q); });
});
document.addEventListener("change", e => {
  if (e.target.dataset.change === "critChanged") critChanged();
  if (e.target.dataset.change === "rewindStep" && S.rewind) S.rewind.step = Number(e.target.value);
  if (e.target.dataset.change === "longFiles") setLongFiles(e.target.value);
  if (e.target.dataset.change === "setBackground") setBackground(e.target.files[0]);
  if (e.target.dataset.change === "sessSearch") { S.sessQ = e.target.value.trim(); openPane("sessions"); }
});
const roman = n => [[90, "XC"], [50, "L"], [40, "XL"], [10, "X"], [9, "IX"], [5, "V"], [4, "IV"], [1, "I"]]
  .reduce((s, [v, r]) => { while (n >= v) { s += r; n -= v; } return s; }, "");
const FX = {max: 8, fade: 4, calm: .7, rips: 4, ripLife: 1.8, glide: 11};
const fxNew = () => ({x: 0, y: 0, sx: 0, sy: 0, vx: 0, vy: 0, lvl: 0, energy: 0, on: 0, want: 0, rips: []});
function fxMove(s, x, y) {
  if (s.want === 0 && s.on < .01) { s.sx = x; s.sy = y; }
  s.x = x; s.y = y; s.want = 1; s.energy = 1;
}
function fxClick(s, x, y) {
  fxMove(s, x, y);
  s.lvl = Math.min(FX.max, s.lvl + 1);
  s.rips.push({x, y, age: 0, lvl: s.lvl});
  if (s.rips.length > FX.rips) s.rips.shift();
}
function fxStep(s, dt) {
  const px = s.sx, py = s.sy, a = 1 - Math.exp(-dt * FX.glide), b = 1 - Math.exp(-dt * 10), h = Math.max(dt, 1e-3);
  s.sx += (s.x - s.sx) * a; s.sy += (s.y - s.sy) * a;
  s.vx += ((s.sx - px) / h - s.vx) * b; s.vy += ((s.sy - py) / h - s.vy) * b;
  s.lvl *= Math.exp(-dt / FX.fade);
  s.energy = Math.max(s.energy * Math.exp(-dt / FX.calm), s.lvl / FX.max);
  s.on += (s.want - s.on) * Math.min(1, dt * 6);
  for (const r of s.rips) r.age += dt;
  s.rips = s.rips.filter(r => r.age < FX.ripLife);
  return s.energy > .001 || Math.abs(s.want - s.on) > .004 || s.rips.length > 0
    || Math.hypot(s.x - s.sx, s.y - s.sy) > .1 || Math.hypot(s.vx, s.vy) > 1;
}
const BG = (() => {
  const cv = $("#bg"), still = matchMedia("(prefers-reduced-motion: reduce)"), s = fxNew();
  const gl = cv.getContext("webgl", {alpha: false, antialias: false, powerPreference: "low-power"});
  const me = {source: "", load: async () => "", theme() {}};
  if (!gl) { cv.hidden = true; return me; }
  const FS = `
#ifdef GL_FRAGMENT_PRECISION_HIGH
precision highp float;
#else
precision mediump float;
#endif
uniform sampler2D img;
uniform vec2 res, ptr, vel, fit;
uniform vec4 rip[4];
uniform float t, on, lvl, energy, k, ink;
float hash(vec2 p) { return fract(sin(dot(p, vec2(12.9898, 78.233))) * 43758.5453); }
vec3 look(vec2 px) { return texture2D(img, (px / res - .5) * fit + .5).rgb; }
void main() {
  vec2 px = gl_FragCoord.xy, d = px - ptr;
  float R = (130. + 22. * lvl) * k, sp = length(vel), st = clamp(sp / (2600. * k), 0., .45);
  vec2 dir = sp > 1. ? vel / sp : vec2(1., 0.);
  float r = length(d - dir * dot(d, dir) * st / (1. + st)) / R;
  float lens = on * (1. - smoothstep(0., 1., r)), halo = on * exp(-r * r * 2.2);
  float wave = 0.;
  vec2 push = vec2(0.);
  for (int i = 0; i < 4; i++) {
    vec2 q = px - rip[i].xy;
    float L = length(q), w = exp(-pow((L - rip[i].z * 900. * k) / (38. * k), 2.)) * exp(-rip[i].z * 2.4) * rip[i].w;
    wave += w; push += q / max(L, 1.) * w;
  }
  if (halo < .002 && wave < .002) { gl_FragColor = vec4(look(px), 1.); return; }
  vec2 src = ptr + d * mix(1., pow(clamp(r, .0001, 1.), .5 + .06 * lvl), lens * step(r, 1.)) - push * 22. * k;
  float row = floor(px.y / ((3. + 14. * hash(vec2(floor(t * 9.), 1.))) * k));
  float cut = step(1. - (.04 + .035 * lvl) * energy, hash(vec2(row, floor(t * 14.))));
  src.x += cut * halo * (hash(vec2(row, floor(t * 14.) + 3.)) - .5) * (24. + 30. * lvl) * k;
  float soft = (1. + 1.4 * lvl) * k * (lens + .4 * wave), spin = hash(px) * 6.2832;
  vec3 c = vec3(0.);
  for (int i = 0; i < 8; i++) {
    float a = float(i) * .7854 + spin;
    c += look(src + vec2(cos(a), sin(a)) * soft * (.5 + .5 * fract(float(i) * .618)));
  }
  c /= 8.;
  float light = .04 * halo * (1. + .2 * lvl) + .12 * wave + .05 * cut * halo;
  float grain = (hash(px + fract(t) * 91.7) - .5) * (.05 + .015 * lvl) * halo;
  gl_FragColor = vec4(clamp(c + ink * (light + grain), 0., 1.), 1.);
}`;
  const sh = (kind, src) => { const o = gl.createShader(kind); gl.shaderSource(o, src); gl.compileShader(o); return o; };
  const prog = gl.createProgram();
  gl.attachShader(prog, sh(gl.VERTEX_SHADER, "attribute vec2 p; void main() { gl_Position = vec4(p, 0., 1.); }"));
  gl.attachShader(prog, sh(gl.FRAGMENT_SHADER, FS));
  gl.bindAttribLocation(prog, 0, "p");
  gl.linkProgram(prog);
  if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) { cv.hidden = true; return me; }
  gl.useProgram(prog);
  gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
  gl.enableVertexAttribArray(0); gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
  const U = Object.fromEntries(["res", "ptr", "vel", "fit", "rip", "t", "on", "lvl", "energy", "k", "ink"]
    .map(n => [n, gl.getUniformLocation(prog, n)]));
  gl.bindTexture(gl.TEXTURE_2D, gl.createTexture());
  gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, 1);
  for (const [k, v] of [[gl.TEXTURE_MIN_FILTER, gl.LINEAR], [gl.TEXTURE_MAG_FILTER, gl.LINEAR],
                        [gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE], [gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE]])
    gl.texParameteri(gl.TEXTURE_2D, k, v);
  const LIMIT = Math.min(2048, gl.getParameter(gl.MAX_TEXTURE_SIZE)), rips = new Float32Array(16);
  let raf = 0, last = 0, iw = 1, ih = 1, k = 1;

  function draw(now) {
    const w = cv.width, h = cv.height, as = w / h, ai = iw / ih, calm = still.matches;
    rips.fill(0);
    s.rips.forEach((r, i) => rips.set([r.x * k, h - r.y * k, calm ? 99 : r.age, .5 + .07 * r.lvl], i * 4));
    for (let i = s.rips.length; i < 4; i++) rips[i * 4 + 2] = 99;
    gl.uniform2f(U.res, w, h);
    gl.uniform2f(U.fit, as > ai ? 1 : as / ai, as > ai ? ai / as : 1);
    gl.uniform2f(U.ptr, s.sx * k, h - s.sy * k);
    gl.uniform2f(U.vel, s.vx * k, -s.vy * k);
    gl.uniform4fv(U.rip, rips);
    gl.uniform1f(U.t, ((now || 0) / 1000) % 64);
    gl.uniform1f(U.on, calm ? 0 : s.on);
    gl.uniform1f(U.lvl, s.lvl);
    gl.uniform1f(U.energy, s.energy);
    gl.uniform1f(U.k, k);
    gl.uniform1f(U.ink, document.documentElement.dataset.theme === "light" ? -1 : 1);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
  }
  function tick(now) {
    raf = 0;
    const live = fxStep(s, last ? Math.min(.05, (now - last) / 1000) : .016);
    last = now;
    draw(now);
    if (live && !document.hidden && !still.matches) raf = requestAnimationFrame(tick);
    else last = 0;
  }
  function wake() { if (!raf && !document.hidden && !still.matches) raf = requestAnimationFrame(tick); }
  function rest() { cancelAnimationFrame(raf); raf = 0; last = 0; }
  function size() {
    k = Math.min(devicePixelRatio || 1, 1);
    cv.width = Math.max(1, Math.round(innerWidth * k)); cv.height = Math.max(1, Math.round(innerHeight * k));
    gl.viewport(0, 0, cv.width, cv.height);
    draw();
  }
  function use(src) {
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGB, gl.RGB, gl.UNSIGNED_BYTE, src);
    iw = src.width; ih = src.height;
    draw();
  }
  function bare() {
    const v = document.documentElement.dataset.theme === "light" ? 255 : 0;
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGB, 1, 1, 0, gl.RGB, gl.UNSIGNED_BYTE, new Uint8Array([v, v, v]));
    iw = ih = 1;
    draw();
  }
  me.load = async () => {
    me.source = "";
    try {
      const r = TOKEN && await fetch("/background", {headers: {"Authorization": "Bearer " + TOKEN}});
      if (r && r.ok) {
        const bmp = await createImageBitmap(await r.blob()), f = Math.min(1, LIMIT / Math.max(bmp.width, bmp.height));
        const c = document.createElement("canvas");
        c.width = Math.max(1, Math.round(bmp.width * f)); c.height = Math.max(1, Math.round(bmp.height * f));
        c.getContext("2d").drawImage(bmp, 0, 0, c.width, c.height);
        bmp.close();
        use(c);
        me.source = r.headers.get("X-Background") || "chosen";
        return me.source;
      }
    } catch { /* not an image this browser can read: the bare ground stands */ }
    bare();
    return "";
  };
  me.theme = () => { if (me.source) draw(); else bare(); };

  addEventListener("resize", size);
  addEventListener("pointermove", e => { fxMove(s, e.clientX, e.clientY); wake(); }, {passive: true});
  addEventListener("pointerdown", e => { fxClick(s, e.clientX, e.clientY); wake(); }, {passive: true});
  for (const n of ["pointerup", "pointercancel"])
    addEventListener(n, e => { if (e.pointerType !== "mouse") { s.want = 0; wake(); } }, {passive: true});
  document.documentElement.addEventListener("pointerleave", () => { s.want = 0; wake(); });
  document.addEventListener("visibilitychange", () => { if (document.hidden) rest(); else { draw(); wake(); } });
  still.addEventListener("change", () => { rest(); draw(); wake(); });
  gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1);
  size(); bare();
  return me;
})();
const LG = (() => {
  const KINDS = [[".side, .thread, .trace, .page, .files", 64, 128],
    [".pal, #toast, .more-menu, .page-menu, .fg-legend", 40, 80],
    [".card:not(.run, .answer, .drafting), .composer, .changes, .rewind, .split, .chart, .stats, .search, "
      + ".field input, .field textarea, .field select, .sendback input", 24, 48],
    [".btn, .tab", 12, 24]];
  const ALL = KINDS.map(k => k[0]).join(", ");
  if (!navigator.userAgentData || !CSS.supports("backdrop-filter", "url(#lg)")
      || matchMedia("(prefers-reduced-transparency: reduce)").matches) return null;
  const made = new Map(), seen = new Set(), cv = document.createElement("canvas"), hold = document.createElement("div");
  hold.innerHTML = '<svg class="lg-defs" aria-hidden="true"></svg>';
  const svg = hold.firstChild;
  const at = (tag, a) => { const e = document.createElementNS(svg.namespaceURI, tag); for (const k in a) e.setAttribute(k, a[k]); return e; };
  document.body.append(svg);
  document.documentElement.classList.add("lg-on");
  let n = 0, pend = 0;
  function filter(w, h, b, s) {
    const key = `${w}x${h}x${b}`;
    if (!made.has(key)) {
      const q = Math.max(1, Math.round(b / 6)), mw = Math.ceil(w / q), mh = Math.ceil(h / q), box = {x: 0, y: 0, width: w, height: h};
      cv.width = mw; cv.height = mh;
      cv.getContext("2d").putImageData(new ImageData(lgMap(mw, mh, b / q), mw, mh), 0, 0);
      const f = at("filter", {id: "lg" + n++, ...box, filterUnits: "userSpaceOnUse", primitiveUnits: "userSpaceOnUse",
                              "color-interpolation-filters": "sRGB"});
      f.append(at("feImage", {...box, href: cv.toDataURL(), preserveAspectRatio: "none", result: "map"}),
               at("feDisplacementMap", {in: "SourceGraphic", in2: "map", scale: s, xChannelSelector: "R", yChannelSelector: "B"}));
      svg.append(f);
      made.set(key, f);
    }
    return made.get(key).id;
  }
  function fit(el) {
    const w = Math.round(el.offsetWidth / 2) * 2, h = Math.round(el.offsetHeight / 2) * 2, kind = KINDS.find(k => el.matches(k[0]));
    if (!w || !h || !kind) return;
    const b = Math.min(kind[1], Math.floor(Math.min(w, h) / 4));
    el.style.setProperty("--lg", `url(#${filter(w, h, b, Math.round(kind[2] * b / kind[1]))})`);
  }
  const ro = new ResizeObserver(es => es.forEach(e => fit(e.target)));
  function scan() {
    pend = 0;
    document.querySelectorAll(ALL).forEach(el => { if (!seen.has(el)) { seen.add(el); ro.observe(el); } });
    for (const el of seen) if (!el.isConnected) { seen.delete(el); ro.unobserve(el); }
    const used = new Set([...seen].map(el => el.style.getPropertyValue("--lg")));
    for (const [k, f] of made) if (!used.has(`url(#${f.id})`)) { f.remove(); made.delete(k); }
  }
  new MutationObserver(() => { pend ||= requestAnimationFrame(scan); }).observe(document.body, {childList: true, subtree: true});
  scan();
  return {made};
})();
async function setBackground(file) {
  if (!file) return;
  if (file.size > 8 * 2 ** 20) return toast("That image is larger than 8 MB.", true);
  try {
    const url = await new Promise((ok, no) => {
      const r = new FileReader(); r.onload = () => ok(r.result); r.onerror = () => no(new Error("Could not read that file."));
      r.readAsDataURL(file); });
    await api("/background", {method: "PUT", body: JSON.stringify({content_b64: url.slice(url.indexOf(",") + 1)})});
    if (await BG.load() !== "chosen") toast("Saved, but this browser could not draw that image.", true);
    else toast("Background set.");
    if (S.pane === "settings" && !$("#control").hidden) openPane("settings");
  } catch (e) { toast(e.message, true); }
}
async function removeBackground() {
  try {
    await api("/background", {method: "DELETE"});
    await BG.load(); toast("Background removed.");
    if (S.pane === "settings" && !$("#control").hidden) openPane("settings");
  } catch (e) { toast(e.message, true); }
}

new MutationObserver(() => document.querySelectorAll("i[data-pct]").forEach(i => {
  i.style.width = i.dataset.pct + "%";
})).observe(document.body, {childList: true, subtree: true});

const REST_MS = 30000, AWAY_MS = 60000;
let touched = Date.now();
function resting() {
  return !S.running && !S.streams.size && !S.drafting.size && S.unsafe !== "unknown" && Date.now() - touched > AWAY_MS;
}
function poll() {
  S.polled = Date.now(); loadAlerts(); loadSide();
  if (S.rewind && !document.getElementById("rw-" + S.rewind.task)) S.rewind = null;   // its list came after the view had changed
  if (S.streams.size || S.drafting.size || S.rewind || S.changes) return;
  if (S.conv) refreshThread(); else if (S.loose) refreshLoose();
}
function wake() {
  const was = resting();
  touched = Date.now();
  if (was) { poll(); loadModels(); }
}

(async () => {
  applyTheme().then(() => BG.load()); renderWelcome();
  try { if (localStorage.getItem("bucephalus-side") === "closed") $("#app").classList.add("side-closed"); } catch { /* open */ }
  setView(VIEW);
  if (!TOKEN) {
    $("#health").hidden = false;
    $("#health").textContent = "No session. Open the console from the desktop app, or the link bucephalus serve prints.";
    return;
  }
  try {
    const [h, st] = await Promise.all([api("/health"), api("/panels/settings")]);
    $("#health").textContent = `Connected. ${h.backends.length} models configured.`;
    $("#health").hidden = true;
    $("#chipProfile").textContent = `Profile: ${st.profile}`;
    if ($("#budUsd").value === "") $("#budUsd").placeholder = String(st.limits.default_task_budget_usd);
  } catch { $("#health").hidden = false; $("#health").textContent = "Can't reach the control plane"; }
  loadAlerts(); loadModels(); await loadSide(); updateRing(null);
  if (OPEN.theme === "light" || OPEN.theme === "dark") setTheme(OPEN.theme);
  if (S.nav) { /* a page was opened while this was loading: it stays */ }
  else if (OPEN.task) await openTaskOf(OPEN.task);
  else if (OPEN.conv) await selectConversation(OPEN.conv);
  else if (OPEN.conv !== "") {
    const first = $("#convList [data-action=openTaskOf]");
    if (first) await openTaskOf(JSON.parse(first.dataset.args)[0]);
  }
  if (OPEN.pane && PANES[OPEN.pane]) openPane(OPEN.pane);
  setInterval(() => { if (!resting()) loadModels(); }, 20000);
  setInterval(() => { if (!resting() || Date.now() - S.polled >= REST_MS) poll(); }, 6000);
  for (const n of ["pointermove", "pointerdown", "wheel", "keydown", "focus"]) addEventListener(n, wake, {capture: true, passive: true});
})();

"use strict";
// Every value is written with textContent: nothing read from a log or the journal can become markup.
const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text !== undefined) n.textContent = text; return n; };
const svg = (tag, attrs = {}) => { const n = document.createElementNS("http://www.w3.org/2000/svg", tag); for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v); return n; };
const usd = (x) => (x < 0 ? "−$" : "$") + Math.abs(Number(x)).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const signed = (x, digits = 2) => (x < 0 ? "−" : "+") + Math.abs(x).toFixed(digits);
const day = (iso) => new Date(iso.length === 10 ? iso + "T12:00:00" : iso).toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" });
const hour = (iso) => new Date(iso).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
const NAMES = { VTI: "US shares", VXUS: "World shares", BND: "US bonds", IAU: "Gold", VNQ: "Property", BIL: "Short bills" };
const MIXES = [["twin", "Your mix"], ["m3", "Your mix without the cash buffer"], ["m2", "60% shares, 40% bonds"], ["m1", "US shares only"]];

function tradingNights(rows) { return (rows || []).filter((r) => r.state !== "no session"); }

function verdict(s) {
  const r = s.router, next = s.decision.next, plan = r.plan;
  if (r.error) return ["The router is not answering.", "Nothing can trade until it is back. The journal and the account below are still current."];
  if (r.halted) return ["Trading is halted.", `The kill switch is on: ${r.halt_reason}`];
  if (!r.trading_enabled) return ["Trading is disabled.", String(r.disabled_reason)];
  if (plan && plan.status === "awaiting_approval") return ["A plan is waiting for your approval.", `It trades on ${day(plan.execute_on)} and lapses without your signature.`];
  if (plan) return ["A plan is ready to trade.", `It goes in on ${day(plan.execute_on)}. Keep this Mac on and plugged in.`];
  const when = next ? `It decides after the close on ${day(next.decided_on)} (${hour(next.decide_at)} here on ${day(next.decide_at)}), then trades ${day(next.trades_on)} between ${hour(next.opens_at)} and ${hour(next.until)} your time.` : "";
  return ["Running, and waiting for the quarter to end.", when];
}

function needs(s) {
  const out = [], r = s.router, nights = tradingNights(s.nights.allocator), next = s.decision.next;
  if (r.error) out.push(["The router is down", "Restart it with this command, then read ~/Library/Logs/pfw-core-router.log.", "launchctl kickstart -k gui/$(id -u)/com.pfw.core-router"]);
  const recent = nights.slice(-5), bad = recent.filter((n) => n.state !== "ok");
  if (bad.length && next) {
    const failed = bad.filter((n) => n.state === "failed").length;
    out.push([`The planner did not finish on ${bad.length} of the last ${recent.length} trading nights`,
      `${failed ? `${failed} failed. ` : ""}${bad.length > failed ? `Its log is empty for ${failed ? "the rest" : "those nights"}, which usually means this Mac was off or asleep at 00:30. ` : ""}The run that matters is 00:30 on ${day(next.decide_at)}. ${s.catches_up ? `If this Mac is off then, the planner catches up when it next starts, as long as that is before ${hour(next.opens_at)} on ${day(next.trades_on)}. By hand, in the paper-trader folder:` : `If it is missed, run this in the paper-trader folder before ${hour(next.opens_at)} on ${day(next.trades_on)}.`}`,
      `./.venv/bin/python -m swarm.core_allocator --session ${next.decided_on}`]);
  }
  if (s.pfw.enabled && s.pfw.failures > 2) out.push(["The PFW website is not getting updates",
    `${s.pfw.never_reached ? "This network refuses the connection before anything is sent, so the site itself may be fine." : "PFW is refusing or failing the updates."} ${s.pfw.waiting} journal entries are waiting and will be sent when it reconnects. Trading does not depend on it.`]);
  if (s.journal.chain_ok === false) out.push(["The journal failed its check", `${s.journal.problem}. Do not delete anything; compare it with your backup.`]);
  for (const a of r.attention || []) if (!/website mirror/.test(a)) out.push(["The router asks for attention", a]);
  if (s.account.error) out.push(["The account could not be read", s.account.error]);
  return out;
}

function drawNeeds(items) {
  $("needs").hidden = !items.length;
  $("needs-list").replaceChildren(...items.map(([title, text, command]) => {
    const li = el("li"); li.append(el("strong", "", title), el("p", "", text));
    if (command) { const p = el("p"); p.append(el("code", "", command)); li.append(p); }
    return li;
  }));
}

function drawBeam(a) {
  const beam = $("beam");
  if (a.error) { $("figures").textContent = ""; beam.replaceChildren(); return; }
  const f = $("figures"); f.replaceChildren(el("b", "", usd(a.equity)), ` in the account, ${usd(a.cash)} of it cash. Today ${a.day_change < 0 ? "" : "+"}${usd(a.day_change)}.`);
  const h = beam.clientHeight, narrow = beam.clientWidth < 640, reach = Math.max(0.025, ...a.holdings.map((x) => Math.abs(x.gap)));
  beam.style.setProperty("--n", a.holdings.length);
  beam.replaceChildren(...a.holdings.map((x) => {
    const pan = el("div", "pan"), size = Math.round((narrow ? 100 : 150) * Math.sqrt(Math.max(x.weight, 0.03)));
    const mid = h / 2, y = mid - (x.gap / reach) * (h * 0.24), stem = el("div", "stem"), coin = el("div", "coinpiece", size > 40 ? x.symbol : "");
    stem.style.top = Math.min(mid, y) + "px"; stem.style.height = Math.abs(mid - y) + "px";
    coin.style.top = y + "px"; coin.style.width = coin.style.height = size + "px";
    const gap = el("div", "gap", signed(x.gap * 100) + " pt"); gap.style.top = (x.gap >= 0 ? y - size / 2 - 24 : y + size / 2 + 4) + "px";
    const name = el("div", "name"); name.append(size > 40 ? NAMES[x.symbol] || x.symbol : `${x.symbol}, ${(NAMES[x.symbol] || "").toLowerCase()}`, el("br"), `${(x.weight * 100).toFixed(1)}% of ${(x.target * 100).toFixed(0)}%`);
    pan.append(stem, coin, gap, name); return pan;
  }));
}

function drawWhy(d) {
  // The explanation's own words, without its holdings table: the balance above already draws that.
  const lines = d.error ? [`The latest close could not be read: ${d.error}`] : d.why.filter((l) => !/^Holdings against target|^ {2}[A-Z]+ +[\d.]+% now/.test(l));
  $("why").replaceChildren(...lines.map((l) => el("p", "", l.replaceAll("`", "").replace(/\d{4}-\d{2}-\d{2}/g, day))));
}

const STATES = { ok: ["✓", "Ran"], failed: ["!", "Ran and failed"], missed: ["×", "Did not run"], "no session": ["", "Market closed"] };
const mark = (state) => { const n = el("span", "night", STATES[state][0]); n.dataset.s = state; return n; };
function drawNights(rows) {
  $("nights").replaceChildren(...rows.map((r) => { const n = mark(r.state); n.title = `${day(r.night)}: ${STATES[r.state][1].toLowerCase()}`; n.setAttribute("role", "img"); n.setAttribute("aria-label", n.title); return n; }));
  const t = tradingNights(rows);
  $("nights-sum").textContent = `${t.filter((r) => r.state === "ok").length} of the last ${t.length} trading nights finished.`;
  $("nights-key").replaceChildren(...Object.keys(STATES).map((k) => { const li = el("li"); li.append(mark(k), STATES[k][1]); return li; }));
}

function drawLinks(s) {
  const r = s.router, up = !r.error, last = tradingNights(s.nights.allocator).at(-1), p = s.pfw;
  const ago = (iso) => iso ? `last answer ${day(iso)} ${hour(iso)}` : "no answer since the router started";
  const rows = [
    ["Planner", "Router", (s.catches_up ? "At 00:30, and whenever this Mac starts," : "At 00:30") + " it proposes a plan, or none, and signs it. The router redoes the sum and refuses any difference.", last ? (last.state === "ok" ? ["Working", "", 1] : ["Not running", `last trading night ${day(last.night)}: ${STATES[last.state][1].toLowerCase()}`, 0]) : ["No record", "", 0]],
    ["Router", "Alpaca", "The only part that can place an order: limit orders, 09:20–09:27 New York, within fixed caps.", up ? [r.trading_enabled ? "Ready" : "Disabled", r.tick ? `checked ${Math.round(r.tick.last_age_seconds)} s ago` : "", r.trading_enabled] : ["Router down", "", 0]],
    ["Router", "PFW", "Every new journal line as it is written, its status every 5 minutes and the account hourly. Each message is signed with a secret both sides hold, and PFW checks it before storing a copy.", !up ? ["Unknown", "the router is down", 0] : !p.enabled ? ["Off", "", 0] : p.failures ? ["Not connected", `${p.sent} of ${s.journal.entries} entries sent; ${ago(p.last_success_at)}`, 0] : ["Connected", `${p.sent} of ${s.journal.entries} entries sent`, 1]],
    ["PFW", "Router", "Nothing, on purpose. The website holds no key to the router, so a stolen login there cannot approve, halt or trade.", ["No path exists", "", 1]],
    ["Watchdog", "Your phone", "Weekdays at 16:00 it checks the router and tells you if something is wrong or a plan trades that day.", ["Separate program", "log: ~/Library/Logs/pfw-core-watchdog.log", 1]],
  ];
  $("links").replaceChildren(...rows.map(([from, to, what, [state, detail, good]]) => {
    const li = el("li"), route = el("div", "route", from), arrow = el("span", "", "→"), st = el("div", "state " + (good ? "good" : "bad"), state);
    route.append(arrow, to); if (detail) st.append(el("small", "", detail)); li.append(route, el("div", "", what), st); return li;
  }));
}

function drawShadow(s) {
  const box = $("chart"), table = $("shadow-table"), days = s.shadow.days || [];
  if (days.length < 2) { $("shadow-note").textContent = "No comparison yet. It is written by the 00:40 job."; box.replaceChildren(); table.replaceChildren(); return; }
  const stale = s.decision.session && s.shadow.last < s.decision.session;
  $("shadow-note").textContent = `Simulated from the same start with $10,000 each, up to ${day(s.shadow.last)}${stale ? `. The job has not run since, so it is behind the ${day(s.decision.session)} close` : ""}. ${days.length - 1} sessions are far too few to say which mix is better.`;
  const W = Math.max(box.clientWidth, 280), H = 260, L = 52, R = 8, T = 10, B = 26, all = days.flatMap((d) => MIXES.map(([k]) => Number(d[k])));
  const lo = Math.floor(Math.min(...all) / 250) * 250, hi = Math.ceil(Math.max(...all) / 250) * 250;
  const X = (i) => L + (i / (days.length - 1)) * (W - L - R), Y = (v) => T + ((hi - v) / (hi - lo)) * (H - T - B);
  const g = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Simulated value of four mixes; the table below has the figures" });
  const step = (hi - lo) / 4;
  for (let i = 0; i <= 4; i++) { const v = lo + i * step, t = svg("text", { x: 0, y: Y(v) + 4 }); t.textContent = "$" + Math.round(v).toLocaleString("en-US"); g.append(svg("line", { class: "grid", x1: L, x2: W - R, y1: Y(v), y2: Y(v) }), t); }
  for (const [i, anchor] of [[0, "start"], [days.length - 1, "end"]]) { const t = svg("text", { x: X(i), y: H - 6, "text-anchor": anchor }); t.textContent = day(days[i].date); g.append(t); }
  [...MIXES].reverse().forEach(([k], n) => g.append(svg("path", { class: `line k${MIXES.length - n}`, d: days.map((d, i) => `${i ? "L" : "M"}${X(i).toFixed(1)} ${Y(Number(d[k])).toFixed(1)}`).join("") })));
  const cursor = svg("line", { class: "cursor", y1: T, y2: H - B, visibility: "hidden" }); g.append(cursor);
  const fill = (i) => {
    const head = el("tr"); for (const h of ["Mix", `Value, ${day(days[i].date)}`, "Since the start", "Worst fall so far"]) { const th = el("th", "", h); th.scope = "col"; head.append(th); }
    table.replaceChildren(head, ...MIXES.map(([k, name], n) => {
      let peak = 0, worst = 0; for (const d of days.slice(0, i + 1)) { peak = Math.max(peak, d[k]); worst = Math.min(worst, d[k] / peak - 1); }
      const tr = el("tr"), first = el("td"), sw = svg("svg", { class: "swatch", viewBox: "0 0 18 8", "aria-hidden": "true" }); sw.append(svg("path", { class: `line k${n + 1}`, d: "M0 4H18" }));
      first.append(sw, name); tr.append(first, el("td", "", usd(days[i][k])), el("td", "", signed((days[i][k] / 10000 - 1) * 100) + "%"), el("td", "", signed(worst * 100) + "%")); return tr;
    }));
  };
  g.addEventListener("pointermove", (e) => { const i = Math.min(days.length - 1, Math.max(0, Math.round(((e.offsetX - L) / (W - L - R)) * (days.length - 1)))); cursor.setAttribute("x1", X(i)); cursor.setAttribute("x2", X(i)); cursor.setAttribute("visibility", "visible"); fill(i); });
  g.addEventListener("pointerleave", () => { cursor.setAttribute("visibility", "hidden"); fill(days.length - 1); });
  box.replaceChildren(g); fill(days.length - 1);
}

const EVENTS = {
  started: (e) => e.count > 1 ? `The router started ${e.count} times since ${day(e.at)}, usually because this Mac was switched on.` : "The router started.",
  no_plan: (e) => `Looked at the ${e.session} close and made no plan.`,
  plan_accepted: (e) => `A ${e.kind === "initial" ? "first build" : e.kind} plan was accepted, to trade on ${day(e.execute_on)}.`,
  plan_approved: () => "You approved the plan.",
  plan_expired: (e) => `The plan lapsed unsent: ${e.reason}.`,
  plan_done: () => "The plan finished: every order was settled.",
  plan_deferred: (e) => `The loss breaker put the plan off: ${e.reason}.`,
  plan_abandoned: (e) => `The plan was stopped part-way: ${e.reason}.`,
  order_submitted: (e) => `Order sent: ${e.side} ${e.notional ? usd(e.notional) + " of " : ""}${e.symbol}.`,
  order_rejected: (e) => `Alpaca refused the ${e.side} order for ${e.symbol}: ${e.error}`,
};
function drawJournal(j) {
  if (j.error) { $("journal-note").textContent = `It could not be read: ${j.error}`; $("journal").replaceChildren(); return; }
  $("journal-note").textContent = `${j.entries} entries, newest first. ${j.chain_ok ? "Each carries a fingerprint of the one before, and the whole chain checks out." : `The chain is broken: ${j.problem}`}`;
  $("journal").replaceChildren(...j.events.map((e) => { const li = el("li"), at = e.until || e.at, t = el("time", "", `${day(at)}, ${hour(at)}`); t.dateTime = at;
    const say = EVENTS[e.event]; li.append(t, el("div", "", say ? say(e) : [e.event.replaceAll("_", " "), e.reason || e.detail || ""].join(" ").trim())); return li; }));
}

let last = null;
function draw(s) {
  const [title, detail] = verdict(s); $("verdict").textContent = title; $("verdict-detail").textContent = detail;
  drawNeeds(needs(s)); drawBeam(s.account); drawWhy(s.decision); drawNights(s.nights.allocator); drawLinks(s); drawShadow(s); drawJournal(s.journal);
}
async function refresh() {
  try {
    const response = await fetch("/api/state"); if (!response.ok) throw new Error(`HTTP ${response.status}`);
    last = await response.json(); draw(last); $("fresh").textContent = `Read at ${hour(last.now)}. Updates every 30 seconds.`;
  } catch (e) { $("fresh").textContent = `Ducat’s page server stopped (${e.message}). ${last ? `Showing ${hour(last.now)}.` : "Start it with python -m dashboard."}`; }
}
let width = innerWidth; addEventListener("resize", () => { if (last && innerWidth !== width) { width = innerWidth; drawBeam(last.account); drawShadow(last); } });
refresh(); setInterval(() => { if (!document.hidden) refresh(); }, 30000); document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });

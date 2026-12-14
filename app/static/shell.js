// Shared by every page: small helpers, toasts, and the header (nav links + live status + listener controls).
// Load it at the end of <body>, before the page's own script.

const $ = id => document.getElementById(id);
const esc = s => (s ?? "").toString().replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
// "2026-10-28T14:19:08" -> "2:19 م" (12-hour clock everywhere)
const t12 = iso => { if (!iso) return ""; const [h, m] = iso.slice(11, 16).split(":").map(Number);
  return `${h % 12 || 12}:${String(m).padStart(2, "0")} ${h < 12 ? "ص" : "م"}`; };
// opens the message in the Telegram desktop app (private channel: works for members only)
const tgLink = msgId => Shell.state?.tg_channel_id
  ? `tg://privatepost?channel=${Shell.state.tg_channel_id}&post=${msgId}` : null;
const STATUS = { pending:"منتظر", done:"اتحدّث", failed:"محتاج مراجعة", rejected:"مرفوض", duplicate:"مكرر" };

async function api(path, method = "GET") {
  const r = await fetch(path, { method });
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(body.detail || r.statusText);
  return body;
}

// log=false for messages that are only about the page itself (they'd clutter the notifications list)
function toast(msg, log = true) {
  let t = $("toast");
  if (!t) { t = document.createElement("div"); t.id = "toast"; document.body.appendChild(t); }
  t.textContent = msg; t.classList.add("show"); clearTimeout(t._h);
  t._h = setTimeout(() => t.classList.remove("show"), Math.max(2500, msg.length * 60));  // long messages stay longer
  if (!log) return;
  const level = msg.startsWith("⚠️") ? "warning" : msg.startsWith("✅") ? "success" : "info";
  fetch("/api/notifications/panel", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text: msg, level }) }).catch(() => {});
}

// The page's own state (tab, filter, search, day…) lives in the URL, so a refresh or a shared link reopens the same view.
const param = (name, def = "") => new URLSearchParams(location.search).get(name) ?? def;
function setParam(name, value, def = "") {  // the default is left out, to keep URLs short
  const u = new URL(location.href);
  if (value === def || value === null || value === undefined) u.searchParams.delete(name); else u.searchParams.set(name, value);
  history.replaceState(history.state, "", u);
}

// After a refresh: back to the same scroll position, with the same sections (<details>) open.
// Kept per tab in sessionStorage (per page), never required: the page works the same without it.
const Restore = (() => {
  const store = (k, v) => { try { if (v === undefined) return JSON.parse(sessionStorage.getItem(k) || "null");
                                   sessionStorage.setItem(k, JSON.stringify(v)); } catch { return null; } };
  // scroll is kept per view (path + query: tab, day…); a header link reopens a page's last view
  const sKey = () => "scroll:" + location.pathname + location.search, dKey = "open:" + location.pathname;
  const remember = () => {
    store("last:" + location.pathname, location.search);
    document.querySelector("header.shell nav a.active")?.setAttribute("href", location.pathname + location.search);
  };
  const replace = history.replaceState.bind(history);  // every page updates its URL this way
  history.replaceState = (...args) => { replace(...args); remember(); };
  remember();
  const keyOf = d => d.id || d.dataset.key || d.querySelector("summary")?.id
    || (d.querySelector("summary h3, summary")?.textContent || "").trim().slice(0, 60);
  if ("scrollRestoration" in history) history.scrollRestoration = "manual";  // the page builds itself after load

  let saveT;
  addEventListener("scroll", () => { clearTimeout(saveT); saveT = setTimeout(() => store(sKey(), scrollY), 150); }, { passive: true });
  addEventListener("pagehide", () => store(sKey(), scrollY));

  // content arrives asynchronously, so keep trying until the page is tall enough (or the user scrolls first)
  const y = store(sKey());
  if (y > 0) {
    let stop = false;
    const quit = () => { stop = true; };
    ["wheel", "touchstart", "keydown", "mousedown"].forEach(e => addEventListener(e, quit, { once: true, passive: true }));
    const t0 = Date.now();
    (function tryScroll() {
      if (stop) return;
      if (document.documentElement.scrollHeight - innerHeight >= y) { scrollTo(0, y); if (Math.abs(scrollY - y) < 2) return; }
      if (Date.now() - t0 < 6000) setTimeout(tryScroll, 100);
    })();
  }

  const open = store(dKey) || {};
  const apply = root => root.querySelectorAll?.("details").forEach(d => { const k = keyOf(d); if (k in open) d.open = open[k]; });
  document.addEventListener("toggle", e => {
    if (e.target.tagName !== "DETAILS") return;
    open[keyOf(e.target)] = e.target.open; store(dKey, open);
  }, true);
  new MutationObserver(ms => ms.forEach(m => m.addedNodes.forEach(n => n.nodeType === 1 && (n.tagName === "DETAILS"
    ? (keyOf(n) in open && (n.open = open[keyOf(n)])) : apply(n))))).observe(document.body, { childList: true, subtree: true });
  apply(document);
  return { remember, last: path => store("last:" + path) || "" };
})();

const Shell = (() => {
  // to add a page: one entry here, one FileResponse route in app/main.py
  const LINKS = [
    { href: "/", icon: "📋", label: "الحجوزات" },
    { href: "/sources", icon: "🛰", label: "المصادر", badge: s => (s.sources || []).filter(x => x.state === "bad").length, hint: "مصادر فيها مشكلة" },
    { href: "/compare", icon: "📊", label: "مقارنة مع مدينتي",
      badge: s => (s.compare?.wrong || 0) + (s.official?.reserve || 0) + (s.official?.release || 0),
      hint: "حجوزات النهارده في مدينتي من غير رسالة تليجرام، واختلافات مع الموقع الرسمي" },
    { href: "/unparsed", icon: "📨", label: "رسايل مااتقرتش",
      badge: s => (s.unparsed?.length || 0) + (s.missing?.length || 0),
      hint: "رسايل النهارده اللي شكلها حجز ومااتقرتش، وعدادات ناقصة" },
    { href: "/notifications", icon: "🔔", label: "الإشعارات",
      badge: s => s.notifications_unread, hint: "إشعارات مهمة مش مقروءة" },
  ];
  const here = location.pathname.replace(/\/+$/, "") || "/";
  const subs = [];
  let state = null;

  document.head.insertAdjacentHTML("beforeend", `<link rel="icon" href="/static/icon.ico">`);
  document.body.insertAdjacentHTML("afterbegin", `
  <header class="shell">
    <a class="brand" href="/"><span class="logo">🏗</span><span><b>بيت الوطن</b><small>مزامنة الحجوزات مع مدينتي</small></span></a>
    <nav>${LINKS.map(l => `<a href="${l.href === here ? l.href + location.search : l.href + Restore.last(l.href)}" class="${l.href === here ? "active" : ""}">${l.icon} <span>${l.label}</span>
      <b class="badge" data-badge="${l.href}" title="${esc(l.hint || "")}" hidden></b></a>`).join("")}</nav>
    <div class="state">
      <span id="stSources"><span class="st">…</span></span>
      <span class="st" id="stDash"><i></i><span>…</span></span>
      <span class="st" id="stQueue" title="بيشوف القطع المنتظرة لو كانت اتحجزت في الداشبورد خلاص" hidden>🔄 <span></span></span>
      <label class="st switch" id="stAuto" title="تحديث الداشبورد تلقائي للقطع المطابقة 100%">
        <input type="checkbox" id="autoMode"><span>تحديث تلقائي</span></label>
      <button id="listenerBtn">…</button>
    </div>
  </header>`);

  const chip = (id, cls, text, title = "") => {
    const el = $(id);
    el.className = "st " + cls;
    el.lastElementChild.textContent = text;
    el.title = title;
  };

  function paint(s) {
    $("stSources").innerHTML = (s.sources || []).map(source => {
      const cls = source.state === "ok" ? "ok live" : source.state;
      const icon = source.name === "telegram" ? "✈️" : source.name === "eltaiseer" ? "🌐" : "🛰";
      const title = source.error || source.detail || (source.last_event_at ? `آخر حجز ${t12(source.last_event_at)}` : "");
      return `<span class="st ${esc(cls)}"${title ? ` title="${esc(title)}"` : ""}><i></i><span>${icon} ${esc(source.label)}</span></span>`;
    }).join("");
    if (s.dashboard_configured) chip("stDash", "ok", "مدينتي جاهزة", s.dashboard_url);
    else chip("stDash", "warn", "مدينتي مش متظبطة", "اكتب بيانات الدخول في .env");
    $("stQueue").hidden = !s.queue;
    $("stQueue").lastElementChild.textContent = `بيراجع… (${s.queue})`;
    $("autoMode").checked = s.auto_mode;
    $("autoMode").disabled = !s.dashboard_configured;
    $("stAuto").className = "st switch" + (s.auto_mode ? " on" : "") + (s.dashboard_configured ? "" : " disabled");
    const b = $("listenerBtn");
    if (!b._busy) { b.textContent = s.sources_running ? "⏸ إيقاف" : "▶ تشغيل"; b.className = s.sources_running ? "stop" : "primary"; }
    for (const l of LINKS) {
      const el = document.querySelector(`[data-badge="${l.href}"]`), n = l.badge?.(s) || 0;
      el.hidden = !n; el.textContent = n;
    }
  }

  async function refresh() {
    try { state = await api("/api/state"); }
    catch (e) { $("stSources").innerHTML = `<span class="st bad" title="${esc(e.message)}"><i></i><span>السيرفر مش شغال</span></span>`; throw e; }
    paint(state);
    for (const fn of subs) await fn(state);
    return state;
  }

  $("listenerBtn").onclick = async () => {
    const b = $("listenerBtn");
    b.disabled = b._busy = true;
    try {
      if (!state) await refresh();
      if (state.sources_running) { await api("/api/listener/stop", "POST"); toast("⏸ اتوقف"); }
      else {
        b.textContent = "بيشغّل…";
        const r = await api("/api/listener/start", "POST");
        const messages = [`▶ اشتغل – جاب ${r.caught_up} حجز فاتوا`];
        for (const [name, error] of Object.entries(r.errors || {})) {
          const label = state.sources?.find(source => source.name === name)?.label || name;
          messages.push(`⚠️ ${label}: ${error}`);
        }
        // Let each result remain visible before showing the next source's error.
        const showNext = () => {
          const message = messages.shift();
          toast(message);
          if (messages.length) setTimeout(showNext, Math.max(2500, message.length * 60) + 200);
        };
        showNext();
      }
    } catch (err) { toast("⚠️ " + err.message); }
    b.disabled = b._busy = false;
    await refresh().catch(() => {});
  };
  $("autoMode").onchange = async e => {
    try { await api(`/api/auto-mode/${e.target.checked ? 1 : 0}`, "POST"); }
    catch (err) { toast("⚠️ " + err.message); }
    await refresh().catch(() => {});
  };

  setInterval(() => refresh().catch(() => {}), 5000);
  return {
    refresh,
    get state() { return state; },
    // fn(state) runs after every refresh (the 5s poll included)
    onState(fn) { subs.push(fn); },
  };
})();

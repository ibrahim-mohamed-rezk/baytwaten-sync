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

async function api(path, method = "GET", data) {
  const r = await fetch(path, { method, ...(data === undefined ? {} : {
    headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) }) });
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
    document.querySelector("header.shell a.active")?.setAttribute("href", location.pathname + location.search);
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

const Theme = (() => {
  const media = matchMedia("(prefers-color-scheme: dark)");
  let setting;
  const read = () => { try { setting = localStorage.getItem("theme"); } catch { setting = null; } };
  function apply() {
    const dark = setting === "dark" || (setting !== "light" && media.matches);
    document.documentElement.dataset.theme = dark ? "dark" : "light";
    if ($("darkMode")) {
      $("darkMode").checked = dark;
      $("stTheme").classList.toggle("on", dark);
    }
  }
  read(); apply();
  media.addEventListener("change", apply);
  addEventListener("storage", e => { if (e.key === "theme" || e.key === null) { read(); apply(); } });
  return { apply, toggle(dark) {
    setting = dark ? "dark" : "light";
    try { localStorage.setItem("theme", setting); } catch { /* Keep the choice for this page. */ }
    apply();
  } };
})();

const Shell = (() => {
  // to add a page: one entry here, one FileResponse route in app/main.py
  const LINKS = [
    { href: "/", icon: "📋", label: "الحجوزات" },
    { href: "/compare", icon: "📊", label: "مقارنة مع مدينتي",
      badge: s => (s.compare?.wrong || 0) + (s.official?.reserve || 0) + (s.official?.release || 0),
      hint: "حجوزات النهارده في مدينتي من غير رسالة تليجرام، واختلافات مع الموقع الرسمي" },
    { href: "/unparsed", icon: "📨", label: "رسايل مااتقرتش",
      badge: s => (s.unparsed?.length || 0) + (s.missing?.length || 0),
      hint: "رسايل النهارده اللي شكلها حجز ومااتقرتش، وعدادات ناقصة" },
    { href: "/sources", icon: "🛰", label: "المصادر", badge: s => (s.sources || []).filter(x => x.state === "bad").length, hint: "مصادر فيها مشكلة" },
    { href: "/notifications", icon: "🔔", label: "الإشعارات", bell: true,  // shown as an icon beside the status button
      badge: s => s.notifications_unread, hint: "إشعارات مهمة مش مقروءة" },
  ];
  const here = location.pathname.replace(/\/+$/, "") || "/";
  const hrefOf = l => l.href === here ? l.href + location.search : l.href + Restore.last(l.href);
  const bell = LINKS.find(l => l.bell);
  const subs = [];
  let state = null;

  document.head.insertAdjacentHTML("beforeend", `<link rel="icon" href="/static/icon.ico">`);
  document.body.insertAdjacentHTML("afterbegin", `
  <header class="shell">
    <a class="brand" href="/"><span class="logo">🏗</span><span><b>بيت الوطن</b><small>مزامنة الحجوزات مع مدينتي</small></span></a>
    <nav>${LINKS.filter(l => !l.bell).map(l => `<a href="${hrefOf(l)}" class="${l.href === here ? "active" : ""}" title="${l.label}">${l.icon} <span>${l.label}</span>
      <b class="badge" data-badge="${l.href}" title="${esc(l.hint || "")}" hidden></b></a>`).join("")}</nav>
    <div class="state">
      <div class="menu" id="bellMenu">
        <button type="button" class="bell ${bell.href === here ? "active" : ""}" id="bellBtn" title="${bell.label}"
                aria-haspopup="true" aria-expanded="false">${bell.icon}
          <b class="badge" data-badge="${bell.href}" title="${esc(bell.hint)}" hidden></b></button>
        <div class="dropdown notif-drop" id="bellDrop" hidden>
          <div class="dd-head">الإشعارات المهمة <button type="button" class="linkish" id="bellAllRead">✓ علّم الكل مقروء</button></div>
          <div id="bellList"><div class="dd-empty">…</div></div>
          <a class="dd-foot" id="bellPage" href="${hrefOf(bell)}">افتح صفحة الإشعارات ←</a>
        </div>
      </div>
      <div class="menu status-menu" id="statusMenu">
        <button type="button" id="statusBtn" class="status-btn" aria-haspopup="true" aria-expanded="false">
          <i></i><span id="statusText">…</span>
          <em class="tag" id="statusQueue" title="بيشوف القطع المنتظرة لو كانت اتحجزت في الداشبورد خلاص" hidden></em>
          <em class="tag auto" id="statusAuto" title="تحديث الداشبورد تلقائي شغال" hidden>⚡</em>
          <span class="caret">▾</span>
        </button>
        <div class="dropdown" id="statusDrop" hidden>
          <div class="dd-head">المصادر <a href="/sources">التفاصيل ←</a></div>
          <div id="ddSources"></div>
          <div class="dd-head">مدينتي</div>
          <div id="ddDash"></div>
          <label class="dd-switch" id="stAuto" title="تحديث الداشبورد تلقائي للقطع المطابقة 100%">
            <span><b>تحديث تلقائي</b><small>يحجز في مدينتي القطع المطابقة 100% من غير ما تدوس</small></span>
            <input type="checkbox" id="autoMode"><span class="knob"></span></label>
          <label class="dd-switch" id="stTheme"><span><b>🌙 الوضع الليلي</b></span>
            <input type="checkbox" id="darkMode"><span class="knob"></span></label>
          <button id="listenerBtn">…</button>
        </div>
      </div>
    </div>
  </header>`);

  Theme.apply();
  $("darkMode").onchange = e => Theme.toggle(e.target.checked);
  new ResizeObserver(entries => {
    document.documentElement.style.setProperty("--shell-height", entries[0].target.offsetHeight + "px");
  }).observe(document.querySelector("header.shell"));
  const ICONS = { telegram: "✈️", eltaiseer: "🌐", rabie: "👷" };
  const row = (cls, icon, label, detail) =>
    `<div class="dd-row ${esc(cls)}"><i></i><span class="ic">${icon}</span><b>${esc(label)}</b><small>${esc(detail || "")}</small></div>`;
  const ago = iso => iso ? `آخر حجز ${t12(iso)}` : "";

  function paint(s) {
    const sources = s.sources || [];
    $("ddSources").innerHTML = sources.map(src => row(src.state, ICONS[src.name] || "🛰", src.label,
      src.error || src.detail || (src.state === "off" ? "مقفول" : ago(src.last_event_at)))).join("");
    $("ddDash").innerHTML = s.dashboard_configured
      ? row("ok", "🏢", "مدينتي جاهزة", s.queue ? `بيراجع ${s.queue} قطعة…` : "")
      : row("warn", "🏢", "مدينتي مش متظبطة", "اكتب بيانات الدخول في .env");

    // the button sums everything up: worst state first
    const on = sources.filter(x => x.state !== "off"), bad = on.filter(x => x.state === "bad");
    const warn = on.filter(x => x.state === "warn");
    let cls = "ok", text = "شغال", why = `كله شغال · ${on.length} مصادر`;
    if (!s.sources_running) { cls = "idle"; text = "واقف"; why = "المصادر واقفة، شغّلها من هنا"; }
    else if (bad.length) { cls = "bad"; text = bad.length === on.length ? "واقع" : "مشكلة";
                           why = bad.map(x => `${x.label}: ${x.error || "فيه مشكلة"}`).join("\n"); }
    else if (warn.length) { cls = "warn"; text = "متأخر"; why = warn.map(x => `${x.label} متأخر`).join("\n"); }
    if (!s.dashboard_configured && cls === "ok") { cls = "warn"; text = "مدينتي"; why = "مدينتي مش متظبطة"; }
    $("statusBtn").title = why;
    $("statusBtn").className = "status-btn " + cls + (cls === "ok" ? " live" : "");
    $("statusText").textContent = text;
    $("statusQueue").hidden = !s.queue;
    $("statusQueue").textContent = `🔄${s.queue}`;
    $("statusAuto").hidden = !s.auto_mode;

    $("autoMode").checked = s.auto_mode;
    $("autoMode").disabled = !s.dashboard_configured;
    $("stAuto").className = "dd-switch" + (s.auto_mode ? " on" : "") + (s.dashboard_configured ? "" : " disabled");
    const b = $("listenerBtn");
    if (!b._busy) { b.textContent = s.sources_running ? "⏸ إيقاف كل المصادر" : "▶ تشغيل كل المصادر"; b.className = s.sources_running ? "stop" : "primary"; }
    for (const l of LINKS) {
      const el = document.querySelector(`[data-badge="${l.href}"]`), n = l.badge?.(s) || 0;
      el.hidden = !n; el.textContent = n;
    }
  }

  // header dropdowns (status, 🔔): one open at a time, closed by an outside click or Esc
  const menus = { status: ["statusMenu", "statusBtn", "statusDrop"], bell: ["bellMenu", "bellBtn", "bellDrop"] };
  const setOpen = (name, open) => {
    const [, btn, drop] = menus[name];
    $(drop).hidden = !open; $(btn).setAttribute("aria-expanded", open);
    if (open && name === "bell") loadBell();
  };
  for (const name in menus) $(menus[name][1]).onclick = e => {
    e.stopPropagation();
    const open = $(menus[name][2]).hidden;
    for (const other in menus) if (other !== name) setOpen(other, false);
    setOpen(name, open);
  };
  document.addEventListener("click", e => {
    for (const name in menus) if (!$(menus[name][0]).contains(e.target)) setOpen(name, false);
  });
  document.addEventListener("keydown", e => { if (e.key === "Escape") for (const name in menus) setOpen(name, false); });

  // 🔔: the latest important notifications, each one can be marked read here
  const LEVEL_ICON = { info: "ℹ️", success: "✅", warning: "⚠️", error: "⛔" };
  const day = iso => iso?.slice(0, 10) === new Date().toLocaleDateString("en-CA") ? "" : iso?.slice(5, 10).replace("-", "/") + " ";
  async function loadBell() {
    let items;
    try { items = (await api("/api/notifications?filter=important&limit=8")).items; }
    catch (e) { $("bellList").innerHTML = `<div class="dd-empty">⚠️ ${esc(e.message)}</div>`; return; }
    $("bellAllRead").hidden = !items.some(n => !n.read);
    $("bellList").innerHTML = items.length ? items.map(n => `
      <div class="notif ${n.read ? "" : "unread"}" data-id="${n.id}">
        <span class="ic">${LEVEL_ICON[n.level] || "ℹ️"}</span>
        <div class="txt"><b>${esc(n.title)}</b>${n.body ? `<small>${esc(n.body)}</small>` : ""}
          <span class="when">${esc(day(n.at))}${t12(n.at)}</span></div>
        ${n.read ? "" : `<button type="button" class="mark" title="علّم إنها اتقرت">✓</button>`}
      </div>`).join("") : `<div class="dd-empty">مفيش إشعارات مهمة</div>`;
  }
  $("bellList").onclick = async e => {
    const b = e.target.closest(".mark");
    if (!b) return;
    e.stopPropagation();
    try { await api(`/api/notifications/${b.closest(".notif").dataset.id}/read`, "POST"); } catch (err) { toast("⚠️ " + err.message, false); }
    await loadBell(); refresh().catch(() => {});
  };
  $("bellAllRead").onclick = async e => {
    e.stopPropagation();
    const ids = [...document.querySelectorAll("#bellList .notif")].map(n => +n.dataset.id);
    try { if (ids.length) await api(`/api/notifications/read?up_to=${Math.max(...ids)}`, "POST"); } catch (err) { toast("⚠️ " + err.message, false); }
    await loadBell(); refresh().catch(() => {});
  };

  async function refresh() {
    try { state = await api("/api/state"); }
    catch (e) { $("statusBtn").className = "status-btn bad"; $("statusText").textContent = "السيرفر مش شغال"; throw e; }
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

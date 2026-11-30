// CardBrain — progressive enhancement: everything works without JS, this makes it feel like an app.
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const EUR = new Intl.NumberFormat("fr-FR", { style: "currency", currency: "EUR" });
const DAY = new Intl.DateTimeFormat("fr-FR", { day: "2-digit", month: "2-digit" });

/* ---------------------------------------------------------------- toasts & progress */

function toast(message, kind = "ok") {
  let box = $("#toasts");
  if (!box) {
    box = document.createElement("div");
    box.id = "toasts";
    document.body.append(box);
  }
  const el = document.createElement("div");
  el.className = `toast toast-${kind}`;
  el.textContent = message;
  box.append(el);
  setTimeout(() => el.classList.add("out"), 3500);
  setTimeout(() => el.remove(), 4000);
}

function flashesToToasts(root) {
  $$(".flash", root).forEach((f) => {
    toast(f.textContent.trim(), f.classList.contains("flash-err") ? "err" : "ok");
    f.remove();
  });
}

const progress = {
  start() { document.documentElement.classList.add("loading"); },
  done() { document.documentElement.classList.remove("loading"); },
};

/* ---------------------------------------------------------------- page swapping (SPA feel) */

function sameOrigin(url) {
  try { return new URL(url, location.href).origin === location.origin; } catch { return false; }
}

function swap(html, url, { push = true, replace = false, keepScroll = false } = {}) {
  const doc = new DOMParser().parseFromString(html, "text/html");
  const apply = () => {
    for (const sel of ["main", ".nav", ".topbar"]) {
      const next = $(sel, doc);
      const cur = $(sel);
      if (next && cur) cur.replaceWith(next);
    }
    document.title = doc.title;
    document.body.dataset.sync = doc.body.dataset.sync || "";
    if (replace) history.replaceState({}, "", url);
    else if (push) history.pushState({}, "", url);
    if (!keepScroll) window.scrollTo(0, 0);
    init(document);
  };
  if (document.startViewTransition && !keepScroll) document.startViewTransition(apply);
  else apply();
}

async function navigate(url, opts = {}) {
  progress.start();
  try {
    const resp = await fetch(url, { headers: { "X-CardBrain": "nav" }, credentials: "same-origin" });
    if (!resp.ok && resp.status !== 422) throw new Error(resp.status);
    // fetch drops the #fragment: keep it, it selects a section tab (e.g. /prices#wishlist).
    swap(await resp.text(), resp.url + new URL(url, location.href).hash, opts);
  } catch {
    location.href = url;
  } finally {
    progress.done();
  }
}

async function submitForm(form, submitter) {
  const method = (form.getAttribute("method") || "get").toUpperCase();
  const data = new FormData(form);
  if (submitter && submitter.name) data.append(submitter.name, submitter.value);
  if (method === "GET") {
    const url = new URL(form.action || location.href);
    url.search = new URLSearchParams(data).toString();
    return navigate(url.toString());
  }
  progress.start();
  form.querySelectorAll("button").forEach((b) => (b.disabled = true));
  try {
    const resp = await fetch(form.action, { method, body: data, credentials: "same-origin" });
    if (!sameOrigin(resp.url)) { location.href = resp.url; return; }   // e.g. OAuth redirect to claude.ai
    swap(await resp.text(), resp.url, { push: resp.url !== location.href });
  } catch {
    form.submit();
  } finally {
    progress.done();
  }
}

document.addEventListener("click", (e) => {
  const a = e.target.closest("a[href]");
  if (!a || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
  if (a.target || a.hasAttribute("download") || a.dataset.native !== undefined) return;
  const href = a.getAttribute("href");
  if (!href || href.startsWith("#") || !sameOrigin(a.href)) return;
  const path = new URL(a.href).pathname;
  if (path.startsWith("/static/") || path.startsWith("/api/") || path === "/sw.js") return;
  e.preventDefault();
  if (a.dataset.sheet !== undefined) { openCardSheet(a.href); return; }
  closeCardSheet({ silent: true });
  navigate(a.href);
});

document.addEventListener("submit", (e) => {
  const form = e.target;
  if (form.dataset.native !== undefined || !sameOrigin(form.action || location.href)) return;
  if (form.dataset.confirm && !confirm(form.dataset.confirm)) { e.preventDefault(); return; }
  e.preventDefault();
  submitForm(form, e.submitter);
});

window.addEventListener("popstate", () => {
  if ($(".sheet[data-card]")) { closeCardSheet({ silent: true }); return; }   // back gesture closes the sheet
  navigate(location.href, { push: false });
});

/* ---------------------------------------------------------------- card sheet */

async function openCardSheet(url) {
  progress.start();
  try {
    const partial = new URL(url);
    partial.searchParams.set("partial", "sheet");
    const resp = await fetch(partial, { credentials: "same-origin" });
    if (!resp.ok) throw new Error(resp.status);
    const html = await resp.text();
    closeCardSheet({ silent: true });
    const el = document.createElement("div");
    el.className = "sheet";
    el.dataset.card = "1";
    el.innerHTML = `<div class="sheet-panel" role="dialog" aria-modal="true" tabindex="-1">${html}` +
      `<button type="button" class="secondary sheet-close">Fermer</button></div>`;
    $$("img[loading=lazy]", el).forEach((img) => { img.loading = "eager"; });   // visible at once
    el.addEventListener("click", (e) => {
      if (e.target === el || e.target.closest(".sheet-close")) closeCardSheet();
    });
    document.body.append(el);
    document.documentElement.classList.add("sheet-open");
    $(".sheet-panel", el).focus({ preventScroll: true });
    history.pushState({ sheet: 1 }, "", location.href);
    initThumbs(el);
    const chart = $(".price-chart[data-oracle]", el);
    if (chart) loadPriceChart(chart);
  } catch {
    location.href = url;   // the full card page works without the sheet
  } finally {
    progress.done();
  }
}

function closeCardSheet({ silent = false } = {}) {
  const el = $(".sheet[data-card]");
  if (!el) return;
  // Drop the history entry added on open: the popstate handler then removes the sheet.
  if (!silent && history.state?.sheet) { history.back(); return; }
  el.remove();
  document.documentElement.classList.remove("sheet-open");
}

document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  closeCardSheet();
  $$("details.menu[open], details.drawer[open]").forEach((m) => m.removeAttribute("open"));
});

/* ---------------------------------------------------------------- drawers (bottom sheets made of <details>) */

document.addEventListener("click", (e) => {
  const close = e.target.closest(".drawer-close");
  if (close) close.closest("details.drawer")?.removeAttribute("open");
});

/* ---------------------------------------------------------------- section tabs */

// One panel at a time; the choice is kept in the URL (#id) and per page for the session, so a form
// submitted from a tab (wishlist, alerts…) comes back on the same tab.
function initTabs(root) {
  $$("[data-tabs]", root).forEach((bar) => {
    const links = $$("a[href^='#']", bar);
    const panels = links.map((a) => document.getElementById(a.getAttribute("href").slice(1))).filter(Boolean);
    if (panels.length < 2) return;
    const key = `tab:${location.pathname}`;
    bar.setAttribute("role", "tablist");
    const show = (id, remember) => {
      if (!panels.some((p) => p.id === id)) id = panels[0].id;
      links.forEach((a) => {
        const target = a.getAttribute("href").slice(1);
        a.setAttribute("role", "tab");
        a.setAttribute("aria-controls", target);
        a.setAttribute("aria-selected", String(target === id));
      });
      panels.forEach((p) => { p.setAttribute("role", "tabpanel"); p.hidden = p.id !== id; });
      const active = $(`a[href="#${id}"]`, bar);   // keep the active tab visible in a scrolling tab bar
      if (active.offsetLeft < bar.scrollLeft) bar.scrollLeft = active.offsetLeft - 10;
      else if (active.offsetLeft + active.offsetWidth > bar.scrollLeft + bar.clientWidth) {
        bar.scrollLeft = active.offsetLeft + active.offsetWidth - bar.clientWidth + 10;
      }
      if (remember) {
        try { sessionStorage.setItem(key, id); } catch { /* private mode */ }
        history.replaceState(history.state, "", `${location.pathname}${location.search}#${id}`);
      }
      // Charts drawn while their panel was hidden get their real width.
      if ($("[data-chart]", document.getElementById(id))) window.dispatchEvent(new Event("resize"));
    };
    links.forEach((a) => a.addEventListener("click", (e) => {
      e.preventDefault();
      const stuck = bar.getBoundingClientRect().top <= parseFloat(getComputedStyle(bar).top) + 1;
      show(a.getAttribute("href").slice(1), true);
      if (stuck) {   // scrolled past the tabs: start the new panel right under them
        const panel = panels.find((p) => !p.hidden);
        window.scrollTo(0, window.scrollY + panel.getBoundingClientRect().top - bar.getBoundingClientRect().bottom);
      }
    }));
    let saved = null;
    try { saved = sessionStorage.getItem(key); } catch { /* private mode */ }
    const hash = location.hash.slice(1);
    show(panels.some((p) => p.id === hash) ? hash : saved, false);
  });
}

/* Horizontal rows (filters, tabs): faded edges where there is more to scroll. */
function initScrollFades(root) {
  $$(".chips, .tabbar", root).forEach((row) => {
    const update = () => {
      row.classList.toggle("fade-l", row.scrollLeft > 4);
      row.classList.toggle("fade-r", row.scrollLeft + row.clientWidth < row.scrollWidth - 4);
    };
    row.addEventListener("scroll", update, { passive: true });
    update();
  });
}

/* ---------------------------------------------------------------- "⋯" menus */

document.addEventListener("click", (e) => {
  $$("details.menu[open]").forEach((m) => {
    // Close when tapping outside the menu or once an action is chosen.
    if (!m.contains(e.target) || e.target.closest(".menu-list a, .menu-list button")) m.removeAttribute("open");
  });
});

/* ---------------------------------------------------------------- live search & infinite scroll */

function initLiveSearch(root) {
  const input = $("input[data-live]", root);
  const results = $("#results", root);
  if (!input || !results) return;
  let timer, controller;
  input.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(async () => {
      controller?.abort();
      controller = new AbortController();
      const url = new URL(location.href);
      url.searchParams.set("q", input.value);
      url.searchParams.delete("page");
      const partial = new URL(url);
      partial.searchParams.set("partial", "results");
      try {
        progress.start();
        const resp = await fetch(partial, { signal: controller.signal });
        results.innerHTML = await resp.text();
        history.replaceState({}, "", url);
        initResults(results);
      } catch { /* aborted */ } finally { progress.done(); }
    }, 280);
  });
}

function initInfinite(root) {
  const sentinel = $("[data-next]", root);
  if (!sentinel || !("IntersectionObserver" in window)) return;
  const obs = new IntersectionObserver(async (entries) => {
    if (!entries.some((e) => e.isIntersecting)) return;
    obs.disconnect();
    sentinel.textContent = "Chargement…";
    const resp = await fetch(sentinel.dataset.next);
    const doc = new DOMParser().parseFromString(await resp.text(), "text/html");
    const rows = $("#results .rows", document);
    $$(".rows > *", doc).forEach((el) => rows.append(el));
    const next = $("[data-next]", doc);
    sentinel.replaceWith(next || document.createComment("end"));
    initResults(rows.parentElement);
  }, { rootMargin: "400px" });
  obs.observe(sentinel);
}

function initResults(root) {
  initInfinite(root);
  initThumbs(root);
  $$("details.card", root).forEach((d) => {
    if (d.dataset.bound) return;
    d.dataset.bound = "1";
    d.addEventListener("toggle", () => {
      const box = $(".price-chart[data-oracle]", d);
      if (d.open && box) loadPriceChart(box);
    });
  });
}

async function loadPriceChart(box) {
  if (box.dataset.loaded) return;
  box.dataset.loaded = "1";
  try {
    const data = await (await fetch(`/api/prices/card/${encodeURIComponent(box.dataset.oracle)}`)).json();
    const series = data.find((s) => s.series.length);
    if (!series) { box.textContent = "Pas encore d'historique de prix."; return; }
    lineChart(box, series.series, { label: series.label, compact: true });
  } catch { box.textContent = ""; }
}

/* Thumbnails whose picture fails to load become the same tinted tile as cards without a picture. */
function initThumbs(root) {
  const fallback = (img) => {
    const tile = document.createElement("span");
    tile.className = `${img.className} ph ph-${img.dataset.ph || "c"}`;
    tile.setAttribute("aria-hidden", "true");
    tile.textContent = img.dataset.initial || "";
    img.replaceWith(tile);
  };
  $$("img[data-ph]", root).forEach((img) => {
    if (img.dataset.watched) return;
    img.dataset.watched = "1";
    if (img.complete && img.naturalWidth === 0 && img.getAttribute("src")) fallback(img);
    else img.addEventListener("error", () => fallback(img), { once: true });
  });
  // Full card picture in a card sheet or expanded row: no empty gap when it fails.
  $$("img.card-img", root).forEach((img) => {
    if (img.complete && img.naturalWidth === 0) img.remove();
    else img.addEventListener("error", () => img.remove(), { once: true });
  });
}

/* ---------------------------------------------------------------- charts (SVG, no library) */

function lineChart(box, series, { label = "", compact = false } = {}) {
  box.innerHTML = "";
  if (series.length < 2) {
    const only = series[0];
    box.innerHTML = `<p class="hint">${only ? `${EUR.format(only.value)} au ${only.day.split("-").reverse().join("/")} · ` : ""}la courbe apparaît dès le deuxième relevé.</p>`;
    return;
  }
  const W = box.clientWidth || 320;
  const H = compact ? 110 : 180;
  const pad = { l: 46, r: 10, t: 12, b: 22 };
  const values = series.map((p) => p.value);
  let lo = Math.min(...values), hi = Math.max(...values);
  if (lo === hi) { lo -= 1; hi += 1; }
  const span = hi - lo;
  lo -= span * 0.08; hi += span * 0.08;
  const x = (i) => pad.l + (i / (series.length - 1)) * (W - pad.l - pad.r);
  const y = (v) => pad.t + (1 - (v - lo) / (hi - lo)) * (H - pad.t - pad.b);
  const pts = series.map((p, i) => `${x(i).toFixed(1)},${y(p.value).toFixed(1)}`).join(" ");
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.setAttribute("class", "chart");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", label || "Évolution du prix");
  const ticks = [lo + (hi - lo) * 0.1, (lo + hi) / 2, hi - (hi - lo) * 0.1];
  let inner = ticks.map((t) => `<line class="grid" x1="${pad.l}" x2="${W - pad.r}" y1="${y(t)}" y2="${y(t)}"/>` +
    `<text class="axis" x="${pad.l - 6}" y="${y(t) + 4}" text-anchor="end">${t >= 100 ? Math.round(t) : t.toFixed(t >= 10 ? 0 : 2)}</text>`).join("");
  inner += `<polygon class="area" points="${pad.l},${H - pad.b} ${pts} ${x(series.length - 1)},${H - pad.b}"/>`;
  inner += `<polyline class="line" points="${pts}"/>`;
  inner += `<text class="axis" x="${pad.l}" y="${H - 5}">${DAY.format(new Date(series[0].day))}</text>`;
  inner += `<text class="axis" x="${W - pad.r}" y="${H - 5}" text-anchor="end">${DAY.format(new Date(series.at(-1).day))}</text>`;
  inner += `<line class="cursor" y1="${pad.t}" y2="${H - pad.b}" visibility="hidden"/><circle class="dot" r="4" visibility="hidden"/>`;
  svg.innerHTML = inner;
  const tip = document.createElement("div");
  tip.className = "chart-tip";
  box.append(svg, tip);
  const cursor = $(".cursor", svg), dot = $(".dot", svg);
  const show = (clientX) => {
    const r = svg.getBoundingClientRect();
    const rel = ((clientX - r.left) / r.width) * W;
    const i = Math.max(0, Math.min(series.length - 1, Math.round(((rel - pad.l) / (W - pad.l - pad.r)) * (series.length - 1))));
    const p = series[i];
    cursor.setAttribute("x1", x(i)); cursor.setAttribute("x2", x(i)); cursor.setAttribute("visibility", "visible");
    dot.setAttribute("cx", x(i)); dot.setAttribute("cy", y(p.value)); dot.setAttribute("visibility", "visible");
    tip.textContent = `${p.day.split("-").reverse().join("/")} · ${EUR.format(p.value)}`;
    tip.classList.add("on");
  };
  svg.addEventListener("pointermove", (e) => show(e.clientX));
  svg.addEventListener("pointerdown", (e) => show(e.clientX));
  svg.addEventListener("pointerleave", () => { tip.classList.remove("on"); cursor.setAttribute("visibility", "hidden"); dot.setAttribute("visibility", "hidden"); });
}

function initCharts(root) {
  $$("[data-chart]", root).forEach((box) => {
    const data = JSON.parse($(`#${box.dataset.chart}`).textContent);
    const periods = $$("[data-period]", box.parentElement);
    const draw = (days) => {
      const cutoff = days ? new Date(Date.now() - days * 864e5).toISOString().slice(0, 10) : "";
      lineChart(box, data.filter((p) => p.day >= cutoff), { label: box.getAttribute("aria-label") });
      periods.forEach((b) => b.classList.toggle("on", Number(b.dataset.period) === days));
    };
    periods.forEach((b) => b.addEventListener("click", () => draw(Number(b.dataset.period))));
    draw(Number(box.dataset.days || 0));
    window.addEventListener("resize", () => draw(Number($("[data-period].on", box.parentElement)?.dataset.period || 0)), { once: true });
  });
  // Bars: widths come from data attributes (no inline styles allowed by the CSP).
  $$("[data-w]", root).forEach((el) => { el.style.width = `${Math.max(1, Number(el.dataset.w) * 100)}%`; });
}

/* ---------------------------------------------------------------- misc */

function initCopy(root) {
  $$("[data-copy]", root).forEach((btn) => btn.addEventListener("click", async () => {
    const text = $(btn.dataset.copy).textContent;
    try { await navigator.clipboard.writeText(text); toast("Liste copiée : colle-la dans l'import de Mythic Tools."); }
    catch { toast("Copie impossible : sélectionne le texte à la main.", "err"); }
  }));
}

let poller;
function initAutoRefresh() {
  clearInterval(poller);
  const watching = document.body.dataset.sync === "1" || $("[data-autorefresh]");
  if (!watching) return;
  poller = setInterval(async () => {
    try {
      const s = await (await fetch("/api/status")).json();
      const busy = s.sync_running || s.update_pending || ["checking", "running"].includes(s.update_state) || s.enrich.tags_running
        || s.buy_running;
      if (!busy) {
        clearInterval(poller);
        navigate(location.href, { replace: true, keepScroll: true });
        toast("Données à jour.");
      }
    } catch { /* server restarting (update): keep polling */ }
  }, 3000);
}

/* ---------------------------------------------------------------- practice (goldfish playtester) */

function initPractice(root) {
  const host = $("#practice", root);
  if (!host) return;
  const deck = JSON.parse($("#deck-data").textContent);
  const st = {};
  const expand = (cards) => cards.flatMap((c) => Array.from({ length: c.qty }, (_, i) => ({ ...c, id: `${c.en}-${i}-${Math.random()}` })));
  const shuffle = (a) => { for (let i = a.length - 1; i > 0; i--) { const j = Math.floor(Math.random() * (i + 1)); [a[i], a[j]] = [a[j], a[i]]; } return a; };
  const isLand = (c) => /Land/.test(c.type);
  const img = (src) => { const i = document.createElement("img"); i.src = src; i.alt = ""; i.loading = "lazy"; return i; };

  function newGame() {
    Object.assign(st, { library: shuffle(expand(deck.library)), hand: [], battlefield: [], graveyard: [], exile: [],
      command: expand(deck.commanders), life: 40, turn: 0, mulligans: 0, landPlayed: false, bottoming: 0, log: [] });
    draw(7);
    log("Nouvelle partie : 7 cartes piochées.");
    render();
  }
  function draw(n = 1) { for (let i = 0; i < n && st.library.length; i++) st.hand.push(st.library.shift()); }
  function log(msg) { st.log.unshift(msg); st.log = st.log.slice(0, 30); }
  function mulligan() {
    st.mulligans += 1;
    st.library = shuffle([...st.library, ...st.hand]);
    st.hand = [];
    draw(7);
    st.bottoming = Math.max(0, st.mulligans - 1);   // Commander: first mulligan is free
    log(`Mulligan n°${st.mulligans}${st.bottoming ? ` : choisis ${st.bottoming} carte(s) à mettre en dessous` : " (gratuit)"}.`);
    render();
  }
  function nextTurn() {
    st.turn += 1;
    st.landPlayed = false;
    st.battlefield.forEach((c) => (c.tapped = false));
    if (st.turn > 1) draw(1);
    log(`Tour ${st.turn}${st.turn > 1 ? " : pioche, dégagement" : " : pas de pioche si tu commences"}.`);
    render();
  }
  function move(card, from, to, msg) {
    st[from] = st[from].filter((c) => c !== card);
    if (to === "librarybottom") st.library.push(card); else st[to].push(card);
    if (msg) log(msg);
    render();
  }
  function act(card, zone) {
    if (zone === "hand" && st.bottoming) {
      st.bottoming -= 1;
      return move(card, "hand", "librarybottom", `${card.name} mise en dessous de la bibliothèque.`);
    }
    const options = {
      hand: [["Jouer", () => {
        if (isLand(card)) { if (st.landPlayed) toast("Un seul terrain par tour.", "err"); st.landPlayed = true; }
        move(card, "hand", "battlefield", `${card.name} jouée.`);
      }], ["Défausser", () => move(card, "hand", "graveyard", `${card.name} défaussée.`)],
        ["Exiler", () => move(card, "hand", "exile")], ["Dessous de la bibliothèque", () => move(card, "hand", "librarybottom")]],
      battlefield: [[card.tapped ? "Dégager" : "Engager", () => { card.tapped = !card.tapped; render(); }],
        ["Cimetière", () => move(card, "battlefield", "graveyard", `${card.name} au cimetière.`)],
        ["Exil", () => move(card, "battlefield", "exile")], ["Main", () => move(card, "battlefield", "hand")]],
      command: [["Lancer", () => move(card, "command", "battlefield", `${card.name} lancé depuis la zone de commandement.`)]],
      graveyard: [["Main", () => move(card, "graveyard", "hand")], ["Champ de bataille", () => move(card, "graveyard", "battlefield")]],
      exile: [["Main", () => move(card, "exile", "hand")]],
    }[zone] || [];
    sheet(card, options);
  }
  function sheet(card, options) {
    $(".sheet")?.remove();
    const el = document.createElement("div");
    el.className = "sheet";
    el.innerHTML = `<div class="sheet-card"><b></b></div><div class="sheet-actions"></div>`;
    if (card.img) $(".sheet-card", el).prepend(img(card.img));
    $("b", el).textContent = card.name;
    options.forEach(([label, fn]) => {
      const b = document.createElement("button");
      b.className = "secondary";
      b.textContent = label;
      b.addEventListener("click", () => { el.remove(); fn(); });
      $(".sheet-actions", el).append(b);
    });
    const close = document.createElement("button");
    close.textContent = "Fermer";
    close.addEventListener("click", () => el.remove());
    $(".sheet-actions", el).append(close);
    el.addEventListener("click", (e) => { if (e.target === el) el.remove(); });
    document.body.append(el);
  }
  function tile(card, zone) {
    const b = document.createElement("button");
    b.className = `tile${card.tapped ? " tapped" : ""}`;
    b.title = card.en;
    if (card.img) b.append(img(card.img));
    const cap = document.createElement("span");
    cap.textContent = card.name;
    b.append(cap);
    b.addEventListener("click", () => act(card, zone));
    return b;
  }
  function render() {
    const untappedLands = st.battlefield.filter((c) => isLand(c) && !c.tapped).length;
    $("#pt-turn", host).textContent = st.turn;
    $("#pt-life", host).textContent = st.life;
    $("#pt-lib", host).textContent = st.library.length;
    $("#pt-mana", host).textContent = untappedLands;
    $("#pt-hint", host).textContent = st.bottoming ? `Touche ${st.bottoming} carte(s) de ta main à mettre en dessous.` : "";
    for (const zone of ["command", "hand", "battlefield", "graveyard", "exile"]) {
      const box = $(`#pt-${zone}`, host);
      box.innerHTML = "";
      let cards = st[zone];
      if (zone === "battlefield") cards = [...cards.filter((c) => !isLand(c)), ...cards.filter(isLand)];
      cards.forEach((c) => box.append(tile(c, zone)));
      const count = $(`#pt-${zone}-n`, host);
      if (count) count.textContent = st[zone].length;
    }
    $("#pt-log", host).innerHTML = st.log.map((l) => `<li></li>`).join("");
    $$("#pt-log li", host).forEach((li, i) => (li.textContent = st.log[i]));
  }
  const on = (id, fn) => $(id, host).addEventListener("click", fn);
  on("#pt-new", newGame);
  on("#pt-mull", mulligan);
  on("#pt-next", nextTurn);
  on("#pt-draw", () => { draw(1); log("Carte piochée."); render(); });
  on("#pt-life-up", () => { st.life += 1; render(); });
  on("#pt-life-down", () => { st.life -= 1; render(); });
  on("#pt-scry", () => {
    const top = st.library[0];
    if (top) sheet(top, [["Garder dessus", () => {}], ["Mettre dessous", () => { st.library.push(st.library.shift()); log("Regard 1 : carte mise en dessous."); render(); }]]);
  });
  newGame();
}

/* ---------------------------------------------------------------- web push */

function initPush(root) {
  $$("[data-push-enable]", root).forEach((btn) => {
    if (!("serviceWorker" in navigator) || !("PushManager" in window)) {
      btn.disabled = true;
      btn.textContent = "Notifications non disponibles ici";
      return;
    }
    btn.addEventListener("click", async () => {
      try {
        if ((await Notification.requestPermission()) !== "granted") throw new Error("permission refusée");
        const reg = await navigator.serviceWorker.ready;
        const { key } = await (await fetch("/api/push/key")).json();
        const b64 = key.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (key.length % 4)) % 4);
        const raw = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
        const sub = (await reg.pushManager.getSubscription())
          || (await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: raw }));
        const resp = await fetch("/api/push/subscribe", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": $("meta[name=csrf]").content },
          body: JSON.stringify(sub),
        });
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        toast("Notifications activées sur cet appareil.");
        btn.textContent = "Notifications activées";
      } catch (err) {
        toast(`Activation impossible : ${err.message}`, "err");
      }
    });
  });
}

/* ---------------------------------------------------------------- boot */

function init(root) {
  flashesToToasts(root);
  initTabs(root);
  initLiveSearch(root);
  initResults(root);
  initCharts(root);
  initScrollFades(root);
  initCopy(root);
  initPractice(root);
  initPush(root);
  initAutoRefresh();
}

document.addEventListener("DOMContentLoaded", () => init(document));
if ("serviceWorker" in navigator) {
  window.addEventListener("load", () => navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {}));
}

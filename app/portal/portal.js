// Agency portal: a thin client over the /v1 agency and buyer endpoints.
// No framework and no build step. All server text is put on the page with textContent, never as HTML.
"use strict";

(() => {
  const KEY_STORE = "alpr.portal.key"; // sessionStorage: gone when the tab closes
  const $ = (id) => document.getElementById(id);
  let profile = null;
  const objectUrls = [];

  // ------------------------------------------------------------------ API

  class ApiError extends Error {
    constructor(status, code, message) { super(message); this.status = status; this.code = code; }
  }

  async function api(method, path, body) {
    const key = sessionStorage.getItem(KEY_STORE);
    const headers = { "X-API-Key": key || "" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const r = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body),
                                  cache: "no-store", credentials: "omit" });
    if (r.status === 401) { signOut("Your API key was not accepted. Sign in again."); throw new ApiError(401, "unauthorized", "signed out"); }
    if (!r.ok) {
      let code = "error", msg = `Request failed (${r.status})`;
      try {
        const j = await r.json();
        if (j.message) { msg = j.message; code = j.error || code; }
        else if (typeof j.detail === "string") msg = j.detail;
        else if (Array.isArray(j.detail)) msg = j.detail.map((d) => `${(d.loc || []).slice(-1)[0]}: ${d.msg}`).join("; ");
      } catch (_) { /* not JSON */ }
      throw new ApiError(r.status, code, msg);
    }
    const type = r.headers.get("content-type") || "";
    return type.startsWith("image/") ? r.blob() : r.json();
  }

  // ------------------------------------------------------------------ helpers

  function el(tag, attrs = {}, ...children) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") e.className = v;
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else e.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat(Infinity)) if (c !== null && c !== undefined) e.append(c instanceof Node ? c : String(c));
    return e;
  }

  const label = (s) => String(s || "").replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());
  const money = (cents) => (cents == null ? "" : `$${(cents / 100).toFixed(2)}`);
  function when(iso) {
    if (!iso) return "";
    // The API sends naive UTC timestamps; mark them as UTC before showing local time.
    const d = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(iso) ? iso : iso + "Z");
    return isNaN(d) ? iso : d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  }

  function notify(msg, bad = false) {
    const n = $("notice");
    n.textContent = msg;
    n.className = bad ? "notice bad" : "notice";
    n.hidden = !msg;
    if (msg && !bad) setTimeout(() => { if (n.textContent === msg) n.hidden = true; }, 6000);
  }
  const fail = (e) => { if (e.status !== 401) notify(e.message, true); };

  function clearPhotos() { while (objectUrls.length) URL.revokeObjectURL(objectUrls.pop()); }

  function facts(pairs) {
    return el("dl", { class: "facts" }, pairs.filter(([, v]) => v !== undefined).map(([k, v]) => [el("dt", {}, k), el("dd", {}, v)]));
  }

  function sightingBlock(s, photoPath) {
    if (!s) return el("p", { class: "muted" }, "No sighting to show (none yet, or it has been purged).");
    const lat = Number(s.lat).toFixed(5), lon = Number(s.lon).toFixed(5);
    const map = `https://www.openstreetmap.org/?mlat=${lat}&mlon=${lon}#map=17/${lat}/${lon}`;
    const box = el("div", {},
      facts([
        ["Seen", when(s.observed_at)],
        ["Location", el("span", {}, `${lat}, ${lon} `, el("a", { href: map, target: "_blank", rel: "noopener noreferrer" }, "Open map"))],
        ["State", s.jurisdiction || ""],
        ["Read confidence", s.confidence == null ? undefined : `${Math.round(s.confidence * 100)}%`],
      ]));
    if (photoPath) {
      const btn = el("button", { type: "button", class: "secondary" }, "Show photo");
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        try {
          const blob = await api("GET", photoPath);
          const url = URL.createObjectURL(blob);
          objectUrls.push(url);
          btn.replaceWith(el("img", { class: "photo", src: url, alt: "Plate photo" }));
        } catch (e) {
          btn.replaceWith(el("p", { class: "muted" }, e.status === 404 ? "No photo is kept for this sighting yet." : e.message));
        }
      });
      box.append(el("p", { class: "muted" }, "Confirm the plate in the photo before acting. Viewing it is logged."), btn);
    }
    return box;
  }

  function fillSelect(select, values, selected) {
    select.replaceChildren(...values.map((v) => el("option", { value: v, selected: v === selected }, label(v))));
  }

  // ------------------------------------------------------------------ session

  function signOut(msg) {
    sessionStorage.removeItem(KEY_STORE);
    profile = null;
    clearPhotos();
    $("app").hidden = true;
    $("who").hidden = true;
    $("view-signin").hidden = false;
    $("signin-error").textContent = msg || "";
    $("signin-key").value = "";
  }

  async function start() {
    try {
      profile = await api("GET", "/v1/agency/me");
    } catch (e) {
      if (e.status !== 401) {
        sessionStorage.removeItem(KEY_STORE);
        signOut(e.code === "not_law_enforcement"
          ? "This key isn't for a verified law-enforcement agency. Contact the operator if your agency is awaiting verification."
          : e.message);
      }
      return;
    }
    $("view-signin").hidden = true;
    $("app").hidden = false;
    $("who").hidden = false;
    $("who-name").textContent = profile.organization_name;
    $("who-state").textContent = profile.jurisdiction;

    const o = profile.tasking_options;
    const tf = $("tasking-form");
    fillSelect(tf.reason, o.reasons);
    fillSelect(tf.source, o.sources, "agency_entry");
    Object.assign(tf.days, { min: o.min_days, max: o.max_days, value: o.default_days });
    fillSelect($("lookup-form").purpose, profile.approved_purposes, "law_enforcement");
    showSettings();
    showTab("taskings");
  }

  // ------------------------------------------------------------------ tabs

  function showTab(name) {
    for (const b of document.querySelectorAll(".tabs button")) b.classList.toggle("active", b.dataset.tab === name);
    for (const s of document.querySelectorAll(".tab")) s.hidden = s.id !== `tab-${name}`;
    notify("");
    if (name === "taskings") loadTaskings();
    if (name === "purchases") loadPurchases();
  }

  // ------------------------------------------------------------------ taskings

  async function loadTaskings() {
    const a = profile.alert_settings;
    $("no-destination").hidden = Boolean(a.webhook_url || a.alert_email);
    try {
      const rows = await api("GET", `/v1/taskings?active_only=${!$("show-ended").checked}`);
      $("taskings-body").replaceChildren(...rows.map((t) => el("tr", { class: "clickable", onclick: () => openTasking(t.tasking_id) },
        el("td", { class: "plate" }, t.plate), el("td", {}, label(t.reason)), el("td", {}, t.case_reference),
        el("td", { class: `status-${t.status}` }, label(t.status)), el("td", {}, when(t.expires_at)),
        el("td", {}, String(t.match_count)), el("td", {}, when(t.last_alert_at)),
        el("td", {}, el("button", { type: "button", class: "link" }, "Open")))));
      $("taskings-empty").hidden = rows.length > 0;
    } catch (e) { fail(e); }
  }

  async function openTasking(id) {
    const box = $("tasking-detail");
    clearPhotos();
    try {
      const t = await api("GET", `/v1/taskings/${encodeURIComponent(id)}`);
      const cancel = t.status === "active"
        ? el("button", { type: "button", class: "danger", onclick: () => cancelTasking(t) }, "Remove from hotlist") : null;
      box.replaceChildren(
        el("div", { class: "row" }, el("h2", {}, "Hotlist entry ", el("span", { class: "plate" }, t.plate)),
           el("button", { type: "button", class: "secondary", onclick: () => { box.hidden = true; clearPhotos(); } }, "Close")),
        facts([["Reason", label(t.reason)], ["Source", label(t.source)], ["Case", t.case_reference],
               ["Status", label(t.status)], ["Added", when(t.created_at)], ["Expires", when(t.expires_at)],
               ["Alerts sent", String(t.match_count)]]),
        el("h2", {}, "Latest sighting"),
        sightingBlock(t.latest_sighting, t.latest_sighting && t.latest_sighting.photo_url),
        cancel);
      box.hidden = false;
      box.scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (e) { fail(e); }
  }

  async function cancelTasking(t) {
    if (!window.confirm(`Remove ${t.plate} (case ${t.case_reference}) from the hotlist? Alerts stop immediately.`)) return;
    try {
      await api("DELETE", `/v1/taskings/${encodeURIComponent(t.tasking_id)}`);
      notify(`${t.plate} removed from the hotlist.`);
      $("tasking-detail").hidden = true;
      loadTaskings();
    } catch (e) { fail(e); }
  }

  async function createTasking(ev) {
    ev.preventDefault();
    const f = ev.target;
    const btn = f.querySelector("button[type=submit]");
    btn.disabled = true;
    try {
      const t = await api("POST", "/v1/taskings", {
        plate: f.plate.value.trim(), reason: f.reason.value, source: f.source.value,
        case_reference: f.case_reference.value.trim(), days: Number(f.days.value) });
      notify(`${t.plate} is on the hotlist until ${when(t.expires_at)}.`);
      f.plate.value = ""; f.case_reference.value = "";
      loadTaskings();
    } catch (e) { fail(e); } finally { btn.disabled = false; }
  }

  // ------------------------------------------------------------------ plate lookup

  async function checkPlate(ev) {
    ev.preventDefault();
    const f = ev.target, out = $("lookup-result");
    const plate = f.plate.value.trim(), purpose = f.purpose.value;
    out.hidden = true;
    try {
      const a = await api("GET", `/v1/plates/${encodeURIComponent(plate)}/availability?purpose=${encodeURIComponent(purpose)}`);
      if (!a.available) {
        out.replaceChildren(el("p", {}, el("span", { class: "plate" }, a.plate),
          ` has no sighting you can buy from the last ${a.lookback_days} days.`));
      } else {
        const form = el("form", { class: "grid" },
          el("label", {}, "Case number", el("input", { name: "case_reference", required: true, minlength: 3, maxlength: 128 })),
          el("div", { class: "actions" }, el("button", { type: "submit" }, `Buy latest sighting (${money(a.price_cents)})`)));
        form.addEventListener("submit", (e) => buy(e, a.plate, purpose, a.price_cents));
        out.replaceChildren(
          el("p", {}, el("span", { class: "plate" }, a.plate), ` was seen in the last ${a.lookback_days} days.`),
          form);
      }
      out.hidden = false;
    } catch (e) { fail(e); }
  }

  async function buy(ev, plate, purpose, price) {
    ev.preventDefault();
    const f = ev.target, caseRef = f.case_reference.value.trim();
    if (!window.confirm(`Buy the latest sighting of ${plate} for ${money(price)} under case ${caseRef}?`)) return;
    const btn = f.querySelector("button[type=submit]");
    btn.disabled = true;
    // One key per click on Buy: a retried request can't charge twice.
    f.dataset.idem = f.dataset.idem || crypto.randomUUID().replace(/-/g, "");
    try {
      const p = await api("POST", "/v1/purchases", { plate, purpose, case_reference: caseRef, idempotency_key: f.dataset.idem });
      $("lookup-result").hidden = true;
      $("lookup-form").reset();
      showTab("purchases");
      openPurchase(p.purchase_id);
    } catch (e) {
      if (e.code === "no_new_sighting") notify("Nothing newer than your last lookup of this plate. Open it from Lookups history.", true);
      else fail(e);
      btn.disabled = false;
    }
  }

  // ------------------------------------------------------------------ purchases

  async function loadPurchases() {
    try {
      const rows = await api("GET", "/v1/purchases");
      $("purchases-body").replaceChildren(...rows.map((p) => el("tr", { class: "clickable", onclick: () => openPurchase(p.purchase_id) },
        el("td", {}, when(p.created_at)), el("td", { class: "plate" }, p.plate), el("td", {}, label(p.purpose)),
        el("td", {}, p.case_reference), el("td", {}, money(p.price_cents)),
        el("td", { class: `status-${p.status}` }, label(p.status)),
        el("td", {}, el("button", { type: "button", class: "link" }, "Open")))));
      $("purchases-empty").hidden = rows.length > 0;
    } catch (e) { fail(e); }
  }

  async function openPurchase(id) {
    const box = $("purchase-detail");
    clearPhotos();
    try {
      const p = await api("GET", `/v1/purchases/${encodeURIComponent(id)}`);
      box.replaceChildren(
        el("div", { class: "row" }, el("h2", {}, "Lookup ", el("span", { class: "plate" }, p.plate)),
           el("button", { type: "button", class: "secondary", onclick: () => { box.hidden = true; clearPhotos(); } }, "Close")),
        facts([["Purpose", label(p.purpose)], ["Case", p.case_reference], ["Price", money(p.price_cents)],
               ["Status", label(p.status)], ["Bought", when(p.created_at)]]),
        p.purged ? el("p", { class: "muted" }, "This sighting has passed its retention period and was deleted.")
                 : sightingBlock(p.sighting, p.photo_url));
      box.hidden = false;
      box.scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ alert settings

  function showSettings() {
    const a = profile.alert_settings, f = $("settings-form");
    f.webhook_url.value = a.webhook_url || "";
    f.alert_email.value = a.alert_email || "";
    f.rotate_secret.checked = false;
    $("secret-status").textContent = a.webhook_url
      ? (a.webhook_secret_set ? "A webhook secret is set. Tick the box above to replace it." : "No webhook secret yet.")
      : "";
  }

  async function saveSettings(ev) {
    ev.preventDefault();
    const f = ev.target;
    try {
      const r = await api("PUT", "/v1/agency/alert-settings", {
        webhook_url: f.webhook_url.value.trim() || null, alert_email: f.alert_email.value.trim() || null,
        rotate_secret: f.rotate_secret.checked });
      profile.alert_settings = { webhook_url: r.webhook_url, alert_email: r.alert_email,
                                 webhook_secret_set: Boolean(r.webhook_url) };
      $("secret-box").hidden = !r.webhook_secret;
      $("secret-value").textContent = r.webhook_secret || "";
      showSettings();
      notify("Alert settings saved.");
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ wiring

  document.addEventListener("DOMContentLoaded", () => {
    $("signin-form").addEventListener("submit", (ev) => {
      ev.preventDefault();
      sessionStorage.setItem(KEY_STORE, $("signin-key").value.trim());
      $("signin-key").value = "";
      start();
    });
    $("signout").addEventListener("click", () => signOut());
    for (const b of document.querySelectorAll(".tabs button")) b.addEventListener("click", () => showTab(b.dataset.tab));
    $("tasking-form").addEventListener("submit", createTasking);
    $("show-ended").addEventListener("change", loadTaskings);
    $("refresh-taskings").addEventListener("click", loadTaskings);
    $("lookup-form").addEventListener("submit", checkPlate);
    $("refresh-purchases").addEventListener("click", loadPurchases);
    $("settings-form").addEventListener("submit", saveSettings);
    if (sessionStorage.getItem(KEY_STORE)) start(); else signOut();
  });
})();

// Agency portal: hotlist, lookups, usage, people and audit export for a police agency.
// No framework and no build step. All server text is put on the page with textContent, never as HTML.
"use strict";

(() => {
  const P = window.Portal;
  const { api, el, label, money, when, notify, fail, facts, fillSelect } = P;
  const $ = (id) => document.getElementById(id);
  let profile = null, isAdmin = false, showTab = null;
  const objectUrls = [];

  function clearPhotos() { while (objectUrls.length) URL.revokeObjectURL(objectUrls.pop()); }

  function noLockText(age) {
    const a = Number(age);
    const old = age == null || !isFinite(a) ? "" : a < 90 ? ` from ${Math.round(a)} s before` : a < 5400 ? ` from ${Math.round(a / 60)} min before` : ` from ${Math.round(a / 3600)} h before`;
    return `No GPS lock when seen. Location is the camera's last known position${old}.`;
  }

  // photos: whatever has photo_url, scene_url and scene_plate_box (the sighting, or the lookup it came with).
  function sightingBlock(s, plate, photos) {
    if (!s) return el("p", { class: "muted" }, "No sighting to show (none yet, or it has been purged).");
    const lat = Number(s.lat).toFixed(5), lon = Number(s.lon).toFixed(5);
    const map = `https://www.openstreetmap.org/?mlat=${lat}&mlon=${lon}#map=17/${lat}/${lon}`;
    const box = el("div", {},
      facts([
        ["Seen", when(s.observed_at)],
        ["Location", el("span", {}, `${lat}, ${lon} `, el("a", { href: map, target: "_blank", rel: "noopener noreferrer" }, "Open map"))],
        ["GPS", s.gps_locked === false ? el("span", { class: "warn" }, noLockText(s.gps_fix_age_s)) : undefined],
        ["State", s.jurisdiction || ""],
        ["Read confidence", s.confidence == null ? undefined : `${Math.round(s.confidence * 100)}%`],
      ]));
    const photoPath = photos && photos.photo_url, scenePath = photos && photos.scene_url;
    async function load(path) {
      const url = URL.createObjectURL(await api("GET", path));
      objectUrls.push(url);
      return url;
    }
    if (photoPath || scenePath) {
      const btn = el("button", { type: "button", class: "secondary" }, photoPath && scenePath ? "Show photos" : "Show photo");
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        const shown = [];
        const missing = (e) => el("p", { class: "muted" }, e.status === 404 ? "No photo is kept for this sighting yet." : e.message);
        if (photoPath) {
          try { shown.push(el("img", { class: "photo", src: await load(photoPath), alt: "Plate photo" })); }
          catch (e) { shown.push(missing(e)); }
        }
        if (scenePath) {
          try {
            shown.push(el("h3", {}, "Full photo"), P.scenePhoto(await load(scenePath), plate, photos.scene_plate_box),
              el("p", { class: "muted small" }, `The yellow outline marks ${plate}. Faces and other cars' plates are blurred automatically, which can miss some.`));
          } catch (e) { shown.push(missing(e)); }
        }
        btn.replaceWith(...shown);
      });
      box.append(el("p", { class: "muted" }, "Confirm the plate in the photo before acting. Viewing it is logged."), btn);
    }
    return box;
  }


  // ------------------------------------------------------------------ session

  function signedOut() {
    profile = null;
    clearPhotos();
    $("app").hidden = true;
    $("view-pending").hidden = true;
  }

  async function start(sess) {
    const org = sess.organization;
    $("who-org").textContent = org ? org.organization_name : "";
    if (!org || org.status !== "verified") {
      $("app").hidden = true;
      $("pending-org").textContent = org ? org.organization_name : "";
      $("pending-status").textContent = org ? label(org.status) : "no agency";
      $("view-pending").hidden = false;
      return;
    }
    try {
      profile = await api("GET", "/v1/agency/me");
    } catch (e) {
      $("view-pending").hidden = false;
      $("pending-status").textContent = e.message;
      return;
    }
    const mine = (sess.account.portals || []).find((p) => p.portal === "agency");
    isAdmin = (mine ? mine.role : sess.account.role) === "agency_admin";
    for (const b of document.querySelectorAll(".admin-only")) b.hidden = !isAdmin;
    $("view-pending").hidden = true;
    $("app").hidden = false;
    $("who-org").textContent = `${profile.organization_name} · ${profile.jurisdiction}`;

    const o = profile.tasking_options;
    const tf = $("tasking-form");
    fillSelect(tf.reason, o.reasons);
    fillSelect(tf.source, o.sources, "agency_entry");
    Object.assign(tf.days, { min: o.min_days, max: o.max_days, value: o.default_days });
    fillSelect($("lookup-form").purpose, profile.approved_purposes, "law_enforcement");
    showSettings();
    showTab("taskings");
  }

  function onTab(name) {
    if (name === "taskings") loadTaskings();
    if (name === "purchases") loadPurchases();
    if (name === "usage") loadUsage();
    if (name === "people") loadPeople();
    if (name === "account") P.accountPanel($("tab-account"));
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
        sightingBlock(t.latest_sighting, t.plate, t.latest_sighting),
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

  const price = (cents) => (cents ? money(cents) : "Free");

  async function checkPlate(ev) {
    ev.preventDefault();
    const f = ev.target, out = $("lookup-result");
    const plate = f.plate.value.trim(), purpose = f.purpose.value;
    out.hidden = true;
    try {
      const a = await api("GET", `/v1/plates/${encodeURIComponent(plate)}/availability?purpose=${encodeURIComponent(purpose)}&similar=true`);
      if (!a.available) {
        out.replaceChildren(el("h3", {}, "Exact match"), el("p", {}, el("span", { class: "plate" }, a.plate),
          ` has no sighting available from the last ${a.lookback_days} days.`));
      } else {
        out.replaceChildren(
          el("h3", {}, "Exact match"),
          el("p", {}, el("span", { class: "plate" }, a.plate), ` was seen in the last ${a.lookback_days} days.`),
          lookupForm(a.plate, purpose, a.price_cents));
      }
      out.append(...similarPlates(a, purpose));
      out.hidden = false;
    } catch (e) { fail(e); }
  }

  // typed: the plate the officer searched for, when this one is only similar to it.
  function lookupForm(plate, purpose, cents, typed) {
    const form = el("form", { class: "grid" },
      el("label", {}, "Case number", el("input", { name: "case_reference", required: true, minlength: 3, maxlength: 128 })),
      el("div", { class: "actions" }, el("button", { type: "submit" }, `Show latest sighting (${price(cents).toLowerCase()})`)));
    form.addEventListener("submit", (e) => lookUp(e, plate, purpose, cents, typed));
    return form;
  }

  // The camera may have misread the plate. These are leads for a person to check, never matches.
  function similarPlates(a, purpose) {
    const cut = el("h3", { class: "cutline" }, el("span", {}, "Close matches, not exact"));
    if (!a.similar || !a.similar.length) return [cut, el("p", { class: "muted" }, "No close matches to show.")];
    const rows = a.similar.map((s) => {
      const pick = el("button", { type: "button", class: "secondary", "aria-label": `Look up close match ${s.plate}` }, "Look up");
      const row = el("li", {}, el("div", { class: "row" },
        el("span", {}, el("span", { class: "plate" }, s.plate), " ", el("span", { class: "warn" }, "Close, not exact")), pick));
      pick.addEventListener("click", () => {
        pick.hidden = true;
        const form = lookupForm(s.plate, purpose, s.price_cents, a.plate);
        row.append(form);
        form.case_reference.focus();
      });
      return row;
    });
    return [
      cut,
      el("p", { class: "muted" }, `These are not ${a.plate}. They were seen in the last ${a.lookback_days} days and differ by a character or two, so one could be a misread of it, or a different car. Compare the photo before you treat one as a hit.`),
      el("ul", { class: "similar" }, rows),
      a.similar_more ? el("p", { class: "muted" }, `Only the closest ${a.similar.length} are shown.`) : "",
    ];
  }

  async function lookUp(ev, plate, purpose, cents, typed) {
    ev.preventDefault();
    const f = ev.target, caseRef = f.case_reference.value.trim();
    const differs = typed ? `${plate} is not the plate you typed (${typed}). ` : "";
    if (!window.confirm(`${differs}Show the latest sighting of ${plate} under case ${caseRef}? ${cents ? `This costs ${money(cents)}.` : "It's free."} The lookup is logged.`)) return;
    const btn = f.querySelector("button[type=submit]");
    btn.disabled = true;
    // One key per lookup: a retried request can't charge twice.
    f.dataset.idem = f.dataset.idem || crypto.randomUUID().replace(/-/g, "");
    try {
      const p = await api("POST", "/v1/purchases", { plate, purpose, case_reference: caseRef, idempotency_key: f.dataset.idem,
        ...(typed ? { searched_plate: typed } : {}) });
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
        el("td", {}, p.case_reference), el("td", {}, price(p.price_cents)),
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
        facts([["Purpose", label(p.purpose)], ["Case", p.case_reference], ["Price", price(p.price_cents)],
               ["Status", label(p.status)], ["Looked up", when(p.created_at)]]),
        p.purged ? el("p", { class: "muted" }, "This sighting has passed its retention period and was deleted.")
                 : sightingBlock(p.sighting, p.plate, p));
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

  // ------------------------------------------------------------------ usage and billing

  async function loadUsage() {
    try {
      const u = await api("GET", "/v1/agency/usage");
      $("usage-body").replaceChildren(
        el("p", {}, `${u.active_hotlist} plates on the hotlist now. ${u.price_cents ? `A lookup costs ${money(u.price_cents)}.` : "Lookups are free for now."}`),
        P.table(["Month", "Lookups", "Refunded", "Lookup charges", "Hotlist alerts"],
          u.months.map((m) => el("tr", {}, el("td", {}, m.month), el("td", {}, String(m.lookups)), el("td", {}, String(m.refunded)),
                                 el("td", {}, money(m.amount_cents)), el("td", {}, String(m.alerts)))),
          "No lookups or alerts yet."));
      $("invoices-body").replaceChildren(u.invoices.length
        ? P.table(["Invoice", "Date", "Amount", "Status"], u.invoices.map((i) => el("tr", {},
            el("td", {}, i.number), el("td", {}, when(i.created_at)), el("td", {}, money(i.amount_cents)), el("td", {}, label(i.status)))))
        : el("p", { class: "muted" }, u.billing_connected ? "No invoices yet."
            : "Invoices will appear here once billing is switched on. Pilot agencies aren't charged."));
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ people

  async function loadPeople() {
    try {
      const rows = await api("GET", "/v1/agency/users");
      const me = P.session.account.account_id;
      $("people-body").replaceChildren(P.table(["Name", "Email", "Role", "Status", "Authenticator", "Last sign-in", ""],
        rows.map((u) => el("tr", {},
          el("td", {}, u.name || ""), el("td", {}, u.email), el("td", {}, u.role === "agency_admin" ? "Administrator" : "Officer"),
          el("td", {}, !u.active ? "Turned off" : u.invite_pending ? "Invite sent" : "Active"),
          el("td", {}, u.mfa_enabled ? "On" : "Not set up"), el("td", {}, when(u.last_login_at)),
          el("td", { class: "row-actions" }, u.account_id === me ? el("span", { class: "muted" }, "You") : [
            u.active ? P.action(u.other_portals ? "Remove" : "Turn off", async () => {
              if (!window.confirm(u.other_portals
                ? `Remove ${u.email} from your agency? Their sign-in keeps working for their other portal.`
                : `Turn off ${u.email}? They're signed out at once.`)) return;
              await api("POST", `/v1/agency/users/${u.account_id}/deactivate`); loadPeople();
            }, "danger") : P.action("Turn on", async () => { await api("POST", `/v1/agency/users/${u.account_id}/reactivate`); loadPeople(); }, "secondary"),
            u.other_portals ? null : P.action(u.invite_pending ? "New invite link" : "Reset sign-in", async () => {
              if (!u.invite_pending && !window.confirm(`Reset ${u.email}? They're signed out and must set a new password and authenticator.`)) return;
              const r = await api("POST", `/v1/agency/users/${u.account_id}/reset`, { clear_mfa: true });
              $("people-link").replaceChildren(P.secretBox(`Link for ${u.email}`, r.link, "We emailed it too. It works once."));
              loadPeople();
            }, "secondary"),
          ])))));
    } catch (e) { fail(e); }
    $("apikey-box").replaceChildren(P.action("Issue a new API key", async () => {
      if (!window.confirm("Issue a new API key? The current key stops working immediately.")) return;
      const r = await api("POST", "/v1/agency/api-key");
      $("apikey-box").replaceChildren(P.secretBox("New API key, shown once", r.api_key, "Store it in your system's secret settings now."));
    }, "secondary"));
  }

  async function addPerson(ev) {
    ev.preventDefault();
    const f = ev.target;
    try {
      const r = await api("POST", "/v1/agency/users", { email: f.email.value.trim(), name: f.name.value.trim() || null, role: f.role.value });
      if (!r.invite_url) {
        // They already had a sign-in (for example as a driver): it now opens your agency's portal too.
        $("people-link").replaceChildren(el("p", { class: "notice" },
          `${r.account.email} already has an account. It now opens your agency's portal too, and they'll set up an authenticator app at their next sign-in if they haven't.`));
        f.reset();
        loadPeople();
        return;
      }
      $("people-link").replaceChildren(P.secretBox(`Invite for ${r.account.email}`, r.invite_url,
        "We emailed this link. If it doesn't arrive, give it to them yourself. It works once and expires in 7 days."));
      f.reset();
      loadPeople();
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ audit export

  async function exportAudit(ev) {
    ev.preventDefault();
    try { await P.download(`/v1/agency/audit?format=csv&days=${ev.target.days.value}`, `audit-${new Date().toISOString().slice(0, 10)}.csv`); }
    catch (e) { fail(e); }
  }

  async function previewAudit() {
    try {
      const rows = await api("GET", `/v1/agency/audit?days=${$("audit-form").days.value}`);
      $("audit-body").replaceChildren(P.table(["Time", "Action", "Plate", "Purpose", "Case", "By"],
        rows.slice(0, 200).map((r) => el("tr", {}, el("td", {}, when(r.time_utc)), el("td", {}, label(r.action.replace(".", " "))),
          el("td", { class: "plate" }, r.plate_or_target || ""), el("td", {}, label(r.purpose)), el("td", {}, r.case_reference || ""),
          el("td", {}, r.by_email || "API key"))), "Nothing in this period."));
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ agency sign-up

  async function showSignup() {
    let opts = { agency_types: ["police_department", "sheriff_office", "state_police", "law_enforcement_agency"] };
    try { opts = await api("GET", "/v1/signup/options"); } catch (_) { /* use defaults */ }
    const sel = el("select", { name: "organization_type", required: true });
    fillSelect(sel, opts.agency_types, "police_department");
    P.authCard(
      el("h1", {}, "Request access for your agency"),
      el("p", { class: "muted" }, "For sworn law-enforcement agencies only. We verify every agency before it can see data. You'll be its first administrator and can add officers after."),
      P.form([
        P.input("Agency name", "organization_name", { required: true, minlength: 2, maxlength: 256 }),
        el("label", {}, "Agency type", sel),
        P.input("ORI number", "ori", { required: true, minlength: 3, maxlength: 32, spellcheck: "false" }),
        P.input("State (2 letters)", "jurisdiction", { required: true, minlength: 2, maxlength: 2, autocapitalize: "characters" }),
        P.input("Your name and rank", "name", { required: true, minlength: 2, maxlength: 128 }),
        P.input("Your agency email", "email", { type: "email", required: true, autocomplete: "username" }),
        P.input("Password (12+ characters)", "password", { type: "password", required: true, minlength: 12, autocomplete: "new-password" }),
      ], "Request access", async (f) => {
        const s = await api("POST", "/v1/signup/agency", {
          organization_name: f.organization_name.value.trim(), organization_type: f.organization_type.value,
          ori: f.ori.value.trim(), jurisdiction: f.jurisdiction.value.trim().toUpperCase(), name: f.name.value.trim(),
          email: f.email.value.trim(), password: f.password.value });
        P.route(s);
      }, el("p", { class: "small" }, P.link("Back to sign in", () => P.showLogin()))));
  }

  // ------------------------------------------------------------------ wiring

  document.addEventListener("DOMContentLoaded", () => {
    showTab = P.tabs(onTab);
    $("tasking-form").addEventListener("submit", createTasking);
    $("show-ended").addEventListener("change", loadTaskings);
    $("refresh-taskings").addEventListener("click", loadTaskings);
    $("lookup-form").addEventListener("submit", checkPlate);
    $("refresh-purchases").addEventListener("click", loadPurchases);
    $("settings-form").addEventListener("submit", saveSettings);
    $("people-form").addEventListener("submit", addPerson);
    $("audit-form").addEventListener("submit", exportAudit);
    $("audit-preview").addEventListener("click", previewAudit);
  });

  P.boot({
    roles: ["agency_admin", "officer"],
    signinNote: "For verified law-enforcement agencies. Every search, view and photo is logged with your name.",
    signup: { linkText: "Request access for your agency", show: showSignup },
    onSignedIn: start,
    onSignedOut: signedOut,
  });
})();

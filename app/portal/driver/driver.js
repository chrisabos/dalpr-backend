// Driver portal: sign up, pair cameras by code, see camera health, earnings and payouts.
"use strict";

(() => {
  const P = window.Portal;
  const { api, el, label, money, when, ago, notify, fail } = P;
  const $ = (id) => document.getElementById(id);
  let showTab = null, profile = null, pollTimer = null, setupTimer = null;

  function onTab(name) {
    if (name !== "devices") stopTimers();
    if (name === "home") loadHome();
    if (name === "devices") loadDevices();
    if (name === "earnings") loadEarnings();
    if (name === "payouts") loadPayouts();
    if (name === "account") P.accountPanel($("tab-account"));
  }

  async function start() {
    $("app").hidden = false;
    try { profile = await api("GET", "/v1/me/profile"); } catch (e) { fail(e); }
    showTab("home");
  }

  function stopTimers() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    if (setupTimer) { clearInterval(setupTimer); setupTimer = null; }
  }

  const stat = (n, k, cls) => el("div", { class: `stat ${cls || ""}` }, el("div", { class: "n" }, n), el("div", { class: "k" }, k));

  // Healthy if it talked to us recently; a camera that's parked is fine for a while.
  function health(d) {
    if (!d.last_seen_at) return ["Waiting for first upload", "health-warn"];
    const h = (Date.now() - new Date(d.last_seen_at + "Z")) / 3600000;
    if (h < 24) return ["Online", "health-ok"];
    if (h < 24 * 7) return [`Last seen ${ago(d.last_seen_at)}`, "health-warn"];
    return [`Not seen for ${ago(d.last_seen_at).replace(" ago", "")}`, "health-bad"];
  }

  // ------------------------------------------------------------------ overview

  async function loadHome() {
    try {
      const [goal, bal, devs, met] = await Promise.all([api("GET", "/v1/me/goal"), api("GET", "/v1/me/balance"), api("GET", "/v1/me/devices"),
        api("GET", "/v1/me/metrics?days=7")]);
      window.DriverGoal.show($("goal"), goal);
      const week = met.last_7_days;
      const online = devs.devices.filter((d) => health(d)[1] === "health-ok").length;
      $("home-stats").replaceChildren(
        stat(money(bal.available_cents), "Ready to cash out"),
        stat(money(bal.pending_cents), "Held for a few days"),
        stat(money(bal.total_cents), "Total balance"),
        stat(`${online} / ${devs.devices.length}`, "Cameras online", devs.devices.length && online < devs.devices.length ? "attention" : ""),
        stat(String(week.hours_online), "Hours on, last 7 days"),
        stat(String(week.miles), "Miles driven, last 7 days"));
      const next = [];
      if (!devs.devices.length) next.push(el("li", {}, "Pair your first camera under ", P.link("Cameras", () => showTab("devices")), "."));
      if (profile && profile.payout_setup_url && !profile.payout_account_set) next.push(el("li", {}, "Set up payouts under ", P.link("Payouts", () => showTab("payouts")), " so you can cash out."));
      if (!P.session.account.mfa_enabled) next.push(el("li", {}, "Protect your account with an authenticator app under ", P.link("My account", () => showTab("account")), "."));
      $("home-next").replaceChildren(el("h2", {}, next.length ? "Next steps" : "All set"),
        next.length ? el("ul", { class: "steps" }, next) : el("p", { class: "muted" }, "Drive as usual. Your cameras upload on their own."));
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ cameras

  async function loadDevices() {
    try {
      const r = await api("GET", "/v1/me/devices");
      $("pair-status").replaceChildren(...r.waiting.map((w) =>
        el("p", { class: "warn" }, `Waiting for ${w.name || "the camera"} to finish pairing. Keep it on and online; this updates by itself.`)));
      if (r.waiting.length && !pollTimer) pollTimer = setInterval(loadDevices, 5000);
      if (!r.waiting.length && pollTimer) { clearInterval(pollTimer); pollTimer = null; }
      $("devices-body").replaceChildren(P.table(["Name", "Status", "Last upload", "Plates today", "Miles (7 days)", "Hours on (7 days)", "Hours driving (7 days)", "Last state", "Software", "Paired", ""],
        r.devices.map((d) => {
          const [txt, cls] = health(d);
          return el("tr", {}, el("td", {}, d.name), el("td", { class: cls }, txt), el("td", {}, ago(d.last_upload_at)),
            el("td", {}, String(d.uploads_today)),
            el("td", {}, d.metrics ? String(d.metrics.last_7_days.miles) : ""),
            el("td", {}, d.metrics ? String(d.metrics.last_7_days.hours_online) : ""),
            el("td", {}, d.metrics ? String(d.metrics.last_7_days.hours_moving) : ""),
            el("td", {}, d.last_state || ""), el("td", {}, d.software_version || ""),
            el("td", {}, when(d.paired_at)),
            el("td", { class: "row-actions" },
              P.action("Hotspot", () => openSetupLink(d), "secondary"),
              P.action("Rename", async () => {
                const name = window.prompt("New name for this camera", d.name);
                if (!name || !name.trim()) return;
                await api("PATCH", `/v1/me/devices/${d.device_id}`, { name: name.trim() });
                loadDevices();
              }, "secondary"),
              P.action("Remove", async () => {
                if (!window.confirm(`Remove ${d.name}? It stops uploading until you pair it again.`)) return;
                await api("DELETE", `/v1/me/devices/${d.device_id}`);
                notify(`${d.name} removed.`);
                loadDevices();
              }, "danger")));
        }), "No cameras yet. Pair one above."));
    } catch (e) { fail(e); }
  }

  // A paired camera's setup page (to set the hotspot) opens only through a short-lived link from here.
  async function openSetupLink(d) {
    const box = $("link-status");
    try {
      const r = await api("POST", `/v1/me/devices/${d.device_id}/setup-link`);
      box.replaceChildren(el("p", {}, `Setup page for ${d.name}: `,
        el("a", { href: r.url, target: "_blank", rel: "noopener noreferrer", class: "button" }, "Open camera setup"),
        el("span", { class: "muted small" }, " Works for 15 minutes, on your home Wi-Fi.")));
    } catch (e) {
      box.replaceChildren(el("p", { class: "warn" }, e.message || String(e)));
    }
  }

  // ------------------------------------------------------------------ add a camera (phone on home Wi-Fi)

  function cameraLinks(cams) {
    if (!cams.length) {
      return el("div", {},
        el("p", { class: "warn" }, "No camera found on this connection yet. Make sure this phone is on the same home Wi-Fi as the camera, and the camera has been on for 2 minutes. This checks again every few seconds."),
        el("p", { class: "muted small" }, "Still nothing? Try ",
          el("a", { href: "http://dalpr.local/", target: "_blank", rel: "noopener noreferrer" }, "http://dalpr.local"),
          " (works if you left the hostname as dalpr in Imager)."));
    }
    return el("div", {}, el("p", {}, cams.length === 1 ? "Found your camera:" : "Found these cameras on your Wi-Fi:"),
      el("ul", { class: "camera-links" }, cams.map((c) => el("li", {},
        el("a", { href: c.setup_url, target: "_blank", rel: "noopener noreferrer", class: "button" },
          cams.length === 1 ? "Open camera setup" : `Open camera …${c.camera}`),
        el("span", { class: "muted small" }, ` last seen ${ago(c.seen_at)}`)))));
  }

  async function addCamera() {
    const box = $("setup-box");
    stopTimers();
    let r;
    try { r = await api("POST", "/v1/me/devices/setup-code"); } catch (e) { fail(e); return; }
    const before = new Set(((await api("GET", "/v1/me/devices")).devices || []).map((d) => d.device_id));
    const expires = new Date(r.expires_at + "Z");
    const left = el("span", { class: "muted small" });
    const links = el("div", {}, cameraLinks(r.cameras));
    box.replaceChildren(
      el("p", {}, "Type this code on the camera's setup page:"),
      el("div", { class: "setup-code" }, r.code), left, links);
    let ticks = 0;
    const tick = async () => {
      const secs = Math.max(0, Math.round((expires - Date.now()) / 1000));
      left.textContent = secs ? `Expires in ${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, "0")}.` : "This code has expired. Tap Add camera for a new one.";
      if (!secs) { stopTimers(); return; }
      if (ticks++ % 5) return;  // every 5 s: did a camera pair, and which cameras are on this Wi-Fi?
      try {
        const devs = await api("GET", "/v1/me/devices");
        const fresh = devs.devices.find((d) => !before.has(d.device_id));
        if (fresh) {
          stopTimers();
          box.replaceChildren(el("p", { class: "health-ok" }, `Camera online: ${fresh.name}. You can put it in the car now.`));
          loadDevices();
          return;
        }
        links.replaceChildren(cameraLinks((await api("GET", "/v1/me/devices/nearby")).cameras));
      } catch (e) { /* keep trying */ }
    };
    tick();
    setupTimer = setInterval(tick, 1000);
  }

  async function pair(ev) {
    ev.preventDefault();
    const f = ev.target, btn = f.querySelector("button[type=submit]");
    btn.disabled = true;
    try {
      await api("POST", "/v1/me/devices/pair", { code: f.code.value.trim(), name: f.name.value.trim() || null });
      f.reset();
      notify("Code accepted. The camera finishes pairing within a few seconds.");
      loadDevices();
    } catch (e) { fail(e); } finally { btn.disabled = false; }
  }

  // ------------------------------------------------------------------ earnings and payouts

  async function loadEarnings() {
    try {
      const rows = await api("GET", "/v1/me/earnings");
      $("earnings-body").replaceChildren(P.table(["Date", "Type", "Amount", "Available from"],
        rows.map((r) => el("tr", {}, el("td", {}, when(r.created_at)), el("td", {}, label(r.kind)),
          el("td", {}, money(r.amount_cents)), el("td", {}, r.available_at ? when(r.available_at) : "")),
        ), "No earnings yet."));
    } catch (e) { fail(e); }
  }

  async function loadPayouts() {
    try {
      const [bal, rows] = await Promise.all([api("GET", "/v1/me/balance"), api("GET", "/v1/me/payouts")]);
      profile = await api("GET", "/v1/me/profile");
      const setup = $("payout-setup");
      if (profile.payout_setup_url) {
        setup.replaceChildren(el("p", {}, "Payouts go straight to your bank through our payment partner."),
          el("a", { href: profile.payout_setup_url, class: "button" }, profile.payout_account_set ? "Update bank details" : "Set up payouts"));
      } else if (!profile.payout_account_set) {
        setup.replaceChildren(el("p", { class: "warn" },
          "Driver pay isn't open yet, so there's nothing to set up here for now."));
      } else {
        setup.replaceChildren(el("p", {}, "Your payout account is connected."));
      }
      const can = profile.payout_account_set && bal.available_cents >= profile.min_payout_cents;
      setup.append(
        el("p", {}, `Ready to cash out: ${money(bal.available_cents)}. Minimum payout ${money(profile.min_payout_cents)}. New earnings are held ${profile.earnings_hold_days} days.`),
        can ? P.action(`Cash out ${money(bal.available_cents)}`, async () => {
          if (!window.confirm(`Send ${money(bal.available_cents)} to your payout account?`)) return;
          const p = await api("POST", "/v1/me/payouts");
          notify(`Payout of ${money(p.amount_cents)} sent.`);
          loadPayouts();
        }) : null);
      $("payouts-body").replaceChildren(P.table(["Date", "Amount", "Status"],
        rows.map((p) => el("tr", {}, el("td", {}, when(p.created_at)), el("td", {}, money(p.amount_cents)),
          el("td", { class: `status-${p.status}` }, label(p.status)))), "No payouts yet."));
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ sign-up

  async function showSignup() {
    let states = [];
    try { states = (await api("GET", "/v1/signup/options")).driver_states || []; } catch (e) { /* shown below */ }
    const stateSelect = el("select", { name: "home_state", required: true },
      el("option", { value: "" }, "Choose your state"), states.map((s) => el("option", { value: s }, s)));
    P.authCard(
      el("h1", {}, "Become a driver"),
      el("p", { class: "muted" }, "Put a camera on your dash and drive as you normally do. You must be 18 or older."),
      el("p", { class: "warn" }, "Signing up here is unpaid for now. We're testing on the road and still building the payment system."),
      P.form([
        P.input("Your name", "name", { maxlength: 128, autocomplete: "name" }),
        P.input("Email", "email", { type: "email", required: true, autocomplete: "username" }),
        P.input("Password (12+ characters)", "password", { type: "password", required: true, minlength: 12, autocomplete: "new-password" }),
        el("label", {}, "Home state", stateSelect),
        el("p", { class: "muted small" }, states.length
          ? "Sign-up is open only in these states for now."
          : "Sign-up isn't open in any state yet."),
        el("label", { class: "inline" }, el("input", { type: "checkbox", name: "agree", required: true }),
          "I agree to the driver terms and privacy policy"),
      ], "Create account", async (f) => {
        P.route(await api("POST", "/v1/signup/driver", { name: f.name.value.trim() || null, email: f.email.value.trim(), password: f.password.value, home_state: f.home_state.value }));
      }, el("p", { class: "small" }, P.link("I already have an account", () => P.showLogin()))));
  }

  document.addEventListener("DOMContentLoaded", () => {
    showTab = P.tabs(onTab);
    $("pair-form").addEventListener("submit", pair);
    $("refresh-devices").addEventListener("click", loadDevices);
    $("add-camera").addEventListener("click", addCamera);
  });

  P.boot({
    roles: ["driver"],
    signinNote: "Drivers: see your cameras, earnings and payouts.",
    signup: { linkText: "Create a driver account", show: showSignup },
    onSignedIn: start,
    onSignedOut: () => { $("app").hidden = true; stopTimers(); },
  });
})();

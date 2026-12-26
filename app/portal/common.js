// Shared by the agency portal, the driver portal and the operator console: the API client, small DOM
// helpers, and every sign-in screen (password, authenticator code, authenticator setup, invite and
// reset links, forgotten password, account settings). No framework and no build step.
// Server text is always put on the page with textContent, never as HTML.
"use strict";

window.Portal = (() => {
  const $ = (id) => document.getElementById(id);
  let session = null;      // the /v1/auth/me answer
  let cfg = null;          // what boot() was given
  let idleTimer = null;

  // ------------------------------------------------------------------ API

  class ApiError extends Error {
    constructor(status, code, message) { super(message); this.status = status; this.code = code; }
  }

  async function api(method, path, body, opts = {}) {
    const headers = { "X-Requested-With": "dalpr-portal" };
    if (session && session.csrf_token) headers["X-CSRF-Token"] = session.csrf_token;
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const r = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body),
                                  cache: "no-store", credentials: "same-origin" });
    if (r.status === 401 && !opts.quiet401) {
      showSignedOut("You were signed out. Sign in again.");
      throw new ApiError(401, "unauthorized", "signed out");
    }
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
    resetIdle();
    const type = r.headers.get("content-type") || "";
    if (type.startsWith("image/") || type.startsWith("text/csv")) return r.blob();
    const j = await r.json();
    if (j && typeof j === "object" && j.csrf_token) session = j;
    return j;
  }

  // ------------------------------------------------------------------ helpers

  // The full camera picture, with an outline around the plate it was read from. Click it for full size.
  // box: [x1, y1, x2, y2] as fractions of the picture, or null.
  function scenePhoto(url, plate, box) {
    const frame = el("a", { class: "scene", href: url, target: "_blank", title: "Open full size" },
      el("img", { src: url, alt: `Full photo from the camera that read ${plate}` }));
    if (box) {
      const mark = el("span", { class: "scene-mark" });
      // Centered on the plate, never smaller than a clear ring around it: a distant plate can be a few pixels
      // wide on screen, and the border must not cover it.
      mark.style.left = `${(box[0] + box[2]) * 50}%`;
      mark.style.top = `${(box[1] + box[3]) * 50}%`;
      mark.style.width = `max(${(box[2] - box[0]) * 130}%, 28px)`;
      mark.style.height = `max(${(box[3] - box[1]) * 150}%, 20px)`;
      frame.append(mark);
    }
    return frame;
  }

  function el(tag, attrs = {}, ...children) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") e.className = v;
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else e.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat(Infinity)) if (c !== null && c !== undefined && c !== false) e.append(c instanceof Node ? c : String(c));
    return e;
  }

  const label = (s) => String(s || "").replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());
  const money = (cents) => (cents == null ? "" : `${cents < 0 ? "-" : ""}$${(Math.abs(cents) / 100).toFixed(2)}`);
  function when(iso) {
    if (!iso) return "";
    // The API sends naive UTC timestamps; mark them as UTC before showing local time.
    const d = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(iso) ? iso : iso + "Z");
    return isNaN(d) ? iso : d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  }
  function ago(iso) {
    if (!iso) return "never";
    const d = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(iso) ? iso : iso + "Z");
    const m = Math.round((Date.now() - d) / 60000);
    if (m < 2) return "just now";
    if (m < 90) return `${m} min ago`;
    if (m < 48 * 60) return `${Math.round(m / 60)} h ago`;
    return `${Math.round(m / 1440)} days ago`;
  }

  function notify(msg, bad = false) {
    const n = $("notice");
    if (!n) return;
    n.textContent = msg;
    n.className = bad ? "notice bad" : "notice";
    n.hidden = !msg;
    if (msg && !bad) setTimeout(() => { if (n.textContent === msg) n.hidden = true; }, 6000);
  }
  const fail = (e) => { if (e.status !== 401) notify(e.message, true); };

  function facts(pairs) {
    return el("dl", { class: "facts" }, pairs.filter(([, v]) => v !== undefined).map(([k, v]) => [el("dt", {}, k), el("dd", {}, v)]));
  }

  function table(headers, rows, empty) {
    if (!rows.length) return el("p", { class: "muted" }, empty || "Nothing here yet.");
    return el("table", { class: "list" }, el("thead", {}, el("tr", {}, headers.map((h) => el("th", {}, h)))),
      el("tbody", {}, rows));
  }

  function fillSelect(select, values, selected) {
    select.replaceChildren(...values.map((v) => el("option", { value: v, selected: v === selected }, label(v))));
  }

  // A button that runs fn once at a time and shows any error.
  function action(text, fn, cls) {
    const b = el("button", { type: "button", class: cls });
    b.textContent = text;
    b.addEventListener("click", async () => {
      b.disabled = true;
      try { await fn(b); } catch (e) { fail(e); } finally { b.disabled = false; }
    });
    return b;
  }

  // Shows a one-time secret (link or key) with a copy button.
  function secretBox(title, value, note) {
    if (value.startsWith("/")) value = location.origin + value;  // links come back relative without PUBLIC_BASE_URL
    const code = el("code", {}, value);
    const copy = el("button", { type: "button", class: "secondary" }, "Copy");
    copy.addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(value); copy.textContent = "Copied"; } catch (_) { copy.textContent = "Select and copy"; }
    });
    return el("div", { class: "secret" }, el("strong", {}, title), note ? el("p", { class: "muted" }, note) : null, code, copy);
  }

  async function download(path, filename) {
    const blob = await api("GET", path);
    const url = URL.createObjectURL(blob);
    const a = el("a", { href: url, download: filename });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  }

  // ------------------------------------------------------------------ tabs

  function tabs(onShow) {
    const show = (name) => {
      for (const b of document.querySelectorAll(".tabs button")) b.classList.toggle("active", b.dataset.tab === name);
      for (const s of document.querySelectorAll(".tab")) s.hidden = s.id !== `tab-${name}`;
      notify("");
      onShow(name);
    };
    for (const b of document.querySelectorAll(".tabs button")) b.addEventListener("click", () => show(b.dataset.tab));
    return show;
  }

  // ------------------------------------------------------------------ idle sign-out

  function resetIdle() {
    if (idleTimer) clearTimeout(idleTimer);
    if (!session || session.stage !== "signed_in") return;
    idleTimer = setTimeout(() => showSignedOut("Signed out after inactivity."), (session.idle_minutes || 30) * 60000);
  }

  // ------------------------------------------------------------------ sign-in screens

  function authCard(...children) {
    $("app").hidden = true;
    $("who").hidden = true;
    const box = $("auth");
    box.replaceChildren(el("section", { class: "card narrow" }, ...children));
    box.hidden = false;
    const first = box.querySelector("input");
    if (first) first.focus();
  }

  function form(fields, submitText, onSubmit, extra) {
    const err = el("p", { class: "error", role: "alert" });
    const btn = el("button", { type: "submit" }, submitText);
    const f = el("form", { class: "stack", autocomplete: "on" }, fields, btn, err, extra);
    f.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      err.textContent = "";
      btn.disabled = true;
      try { await onSubmit(f); } catch (e) { err.textContent = e.status === 401 && e.code === "unauthorized" ? "" : e.message; }
      finally { btn.disabled = false; }
    });
    return f;
  }

  const input = (lbl, name, attrs = {}) => el("label", {}, lbl, el("input", { name, ...attrs }));
  const link = (text, fn) => el("button", { type: "button", class: "link", onclick: fn }, text);

  function showSignedOut(msg) {
    session = null;
    if (idleTimer) clearTimeout(idleTimer);
    if (cfg && cfg.onSignedOut) cfg.onSignedOut();
    showLogin(msg);
  }

  function showLogin(msg) {
    authCard(
      el("h1", {}, "Sign in"),
      el("p", { class: "muted" }, cfg.signinNote || ""),
      msg ? el("p", { class: "warn" }, msg) : null,
      form([
        input("Email", "email", { type: "email", required: true, autocomplete: "username", maxlength: 320 }),
        input("Password", "password", { type: "password", required: true, autocomplete: "current-password", maxlength: 256 }),
      ], "Sign in", async (f) => {
        const s = await api("POST", "/v1/auth/login", { email: f.email.value.trim(), password: f.password.value }, { quiet401: true });
        f.password.value = "";
        route(s);
      }, el("p", { class: "muted small" }, link("Forgot your password?", showForgot),
        cfg.signup ? [" · ", link(cfg.signup.linkText, () => cfg.signup.show())] : null)));
  }

  function showForgot() {
    authCard(
      el("h1", {}, "Reset your password"),
      el("p", { class: "muted" }, "We'll email a link that works once. Your authenticator app stays as it is."),
      form([input("Email", "email", { type: "email", required: true, autocomplete: "username" })], "Send link", async (f) => {
        await api("POST", "/v1/auth/forgot", { email: f.email.value.trim() });
        authCard(el("h1", {}, "Check your email"),
          el("p", {}, "If that address has an account, a reset link is on its way. It expires in a couple of hours."),
          link("Back to sign in", () => showLogin()));
      }, el("p", { class: "small" }, link("Back to sign in", () => showLogin()))));
  }

  function showSetPassword(token, kind) {
    const min = 12;
    authCard(
      el("h1", {}, kind === "invite" ? "Set up your account" : "Choose a new password"),
      el("p", { class: "muted" }, `Use at least ${min} characters. A few unrelated words works well.`),
      form([
        input("New password", "password", { type: "password", required: true, minlength: min, autocomplete: "new-password" }),
        input("Type it again", "again", { type: "password", required: true, minlength: min, autocomplete: "new-password" }),
      ], "Save password", async (f) => {
        if (f.password.value !== f.again.value) throw new Error("The two passwords don't match.");
        const r = await api("POST", "/v1/auth/accept", { token, password: f.password.value });
        if (r.portal && r.portal !== location.pathname) { location.href = r.portal; return; }
        showLogin("Password saved. Sign in with it now.");
      }));
  }

  function codeInput() {
    return input("6-digit code", "code", { inputmode: "numeric", autocomplete: "one-time-code", required: true,
                                          pattern: "[0-9 ]{6,7}", maxlength: 7 });
  }

  function showMfa() {
    authCard(
      el("h1", {}, "Enter your code"),
      el("p", { class: "muted" }, "Open your authenticator app and type the 6-digit code for this account."),
      form([codeInput()], "Continue", async (f) => route(await api("POST", "/v1/auth/mfa", { code: f.code.value }, { quiet401: true })),
        el("p", { class: "small" }, link("Use a different account", signOut))));
  }

  async function mfaSetupBlock(onDone) {
    const s = await api("POST", "/v1/auth/mfa/setup");
    const img = el("img", { class: "qr", alt: "QR code for your authenticator app", src: `/v1/auth/mfa/qr.svg?t=${Date.now()}` });
    return el("div", {},
      el("ol", { class: "steps" },
        el("li", {}, "Install an authenticator app on your phone (Google Authenticator, Microsoft Authenticator, 1Password, Authy or similar)."),
        el("li", {}, "In the app, add an account and scan this code:"),
      ),
      img,
      el("p", { class: "muted small" }, "Can't scan? Enter this key by hand: ", el("code", { class: "key" }, s.secret.replace(/(.{4})/g, "$1 ").trim())),
      el("p", {}, "Then type the 6-digit code the app shows:"),
      form([codeInput()], "Turn on", async (f) => onDone(await api("POST", "/v1/auth/mfa/enable", { code: f.code.value }, { quiet401: true }))));
  }

  async function showMfaSetup() {
    authCard(el("h1", {}, "Add an authenticator app"),
      el("p", { class: "muted" }, "Accounts that can see sighting data need a second step at sign-in."),
      await mfaSetupBlock(route),
      el("p", { class: "small" }, link("Sign out", signOut)));
  }

  // ------------------------------------------------------------------ portals

  const portalsOf = (s) => (s.account.portals && s.account.portals.length ? s.account.portals
    : [{ portal: "agency", path: s.portal, name: "Portal", role: s.account.role }]);
  const roleNames = { agency_admin: "administrator", officer: "officer", driver: "driver", staff: "staff" };

  // Lists every portal this sign-in opens. Used by the sign-in page and when a portal isn't linked.
  function chooser(s, heading, note) {
    authCard(el("h1", {}, heading),
      el("p", { class: "muted" }, note || `Signed in as ${s.account.email}. Your account opens:`),
      el("ul", { class: "portal-list" }, portalsOf(s).map((p) => el("li", {},
        el("a", { class: "portal-choice", href: p.path }, el("strong", {}, p.name),
          el("span", { class: "muted small" }, p.portal === "agency" && s.organization
            ? `${s.organization.organization_name} · ${label(roleNames[p.role] || p.role)}` : label(roleNames[p.role] || p.role)))))),
      el("p", { class: "small" }, link("Sign out", signOut)));
  }

  // "Switch to" links in the header when the account opens more than one portal.
  function switcher(s) {
    const who = $("who");
    let nav = $("portal-switch");
    const others = portalsOf(s).filter((p) => p.portal !== cfg.portal);
    if (!others.length) { if (nav) nav.remove(); return; }
    if (!nav) { nav = el("nav", { id: "portal-switch", class: "switch", "aria-label": "Your other portals" }); who.insertBefore(nav, $("signout")); }
    nav.replaceChildren("Switch to ", ...others.flatMap((p, i) => [i ? " · " : "", el("a", { href: p.path }, p.name)]));
  }

  function route(s) {
    session = s;
    if (s.stage === "mfa") return showMfa();
    if (s.stage === "mfa_setup") return showMfaSetup();
    const mine = portalsOf(s);
    if (!cfg.portal) {
      // The shared sign-in page: go straight to the only portal, or let the person pick.
      if (mine.length === 1) { location.replace(mine[0].path); return; }
      return chooser(s, "Choose a portal");
    }
    if (!mine.some((p) => p.portal === cfg.portal)) {
      return chooser(s, "Not linked to this portal",
        `${s.account.email} isn't linked to the ${cfg.name || "this portal"}. Your account opens:`);
    }
    $("auth").hidden = true;
    $("who").hidden = false;
    $("who-name").textContent = s.account.name || s.account.email;
    switcher(s);
    resetIdle();
    cfg.onSignedIn(s);
  }

  async function signOut() {
    try { await api("POST", "/v1/auth/logout", undefined, { quiet401: true }); } catch (_) { /* already gone */ }
    showSignedOut();
  }

  // ------------------------------------------------------------------ account settings

  async function accountPanel(box) {
    const s = session;
    const a = s.account;
    const mfaPart = el("div", {});
    const drawMfa = () => {
      const acct = session.account;
      if (acct.mfa_enabled) {
        mfaPart.replaceChildren(el("p", {}, "Authenticator app: ", el("strong", {}, "on")),
          acct.mfa_required ? el("p", { class: "muted small" }, "Your role must keep it on. To move it to a new phone, ask an administrator for a reset link.")
            : form([codeInput()], "Turn off", async (f) => { await api("POST", "/v1/auth/mfa/disable", { code: f.code.value }); notify("Authenticator turned off."); drawMfa(); }));
      } else {
        mfaPart.replaceChildren(el("p", {}, "Authenticator app: ", el("strong", {}, "off")),
          action("Set up an authenticator app", async () => {
            mfaPart.replaceChildren(await mfaSetupBlock(() => { notify("Authenticator turned on."); drawMfa(); }));
          }, "secondary"));
      }
    };
    drawMfa();
    box.replaceChildren(
      el("div", { class: "card" }, el("h2", {}, "Your account"),
        facts([["Email", a.email], ["Name", a.name || ""],
          ["Portals", portalsOf(s).map((p) => `${p.name} (${roleNames[p.role] || p.role})`).join(", ")],
          ["Last sign-in", when(a.last_login_at)]])),
      el("div", { class: "card" }, el("h2", {}, "Two-step sign-in"), mfaPart),
      el("div", { class: "card" }, el("h2", {}, "Change password"),
        form([
          input("Current password", "current", { type: "password", required: true, autocomplete: "current-password" }),
          input("New password", "next", { type: "password", required: true, minlength: 12, autocomplete: "new-password" }),
        ], "Change password", async (f) => {
          await api("POST", "/v1/auth/password", { current_password: f.current.value, new_password: f.next.value });
          f.reset();
          notify("Password changed. Other signed-in browsers were signed out.");
        })));
  }

  // ------------------------------------------------------------------ boot

  function boot(options) {
    cfg = options;
    // Which portal this page is: agency, driver or admin. None means the shared sign-in page.
    if (cfg.portal === undefined && cfg.roles) {
      cfg.portal = cfg.roles.includes("staff") ? "admin" : cfg.roles.includes("driver") ? "driver" : "agency";
    }
    cfg.name = cfg.name || { agency: "agency portal", driver: "driver portal", admin: "operator console" }[cfg.portal];
    document.addEventListener("DOMContentLoaded", async () => {
      if ($("signout")) $("signout").addEventListener("click", signOut);
      // Invite and reset links carry their token after "#", so it never reaches a server log.
      const m = /^#(invite|reset)=([A-Za-z0-9_-]+)$/.exec(location.hash);
      if (m) {
        history.replaceState(null, "", location.pathname);
        return showSetPassword(m[2], m[1]);
      }
      // Links from the home page open sign-up straight away.
      if (location.hash === "#signup" && cfg.signup) {
        history.replaceState(null, "", location.pathname);
        try {
          const s = await api("GET", "/v1/auth/me", undefined, { quiet401: true });
          return route(s);
        } catch (_) { return cfg.signup.show(); }
      }
      try {
        route(await api("GET", "/v1/auth/me", undefined, { quiet401: true }));
      } catch (e) {
        showLogin(e.status === 401 ? "" : e.message);
      }
    });
  }

  return { api, ApiError, el, scenePhoto, label, money, when, ago, notify, fail, facts, table, fillSelect, action, secretBox,
           download, tabs, form, input, link, boot, route, accountPanel, authCard, showLogin, signOut,
           get session() { return session; } };
})();

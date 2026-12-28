// Sales demo of the agency portal. The page runs the portal's real screens (portal/index.html, agency.js,
// common.js); this file stands in for the server and answers from made-up data held in this browser tab.
// Nothing is sent anywhere and nothing is saved: reloading the page starts over. No sign-in is needed.
// tests/test_demo_page.py checks that these answers have the same fields as the real API's.
"use strict";

const Demo = (() => {
  const MIN = 60e3, HOUR = 60 * MIN, DAY = 24 * HOUR;
  const LOOKBACK_DAYS = 21, COOLDOWN_MIN = 15;   // the server's defaults (app/config.py)
  const REASONS = ["stolen_vehicle", "stolen_plate", "amber_alert", "silver_alert", "missing_person", "felony_warrant", "wanted_suspect"];
  const SOURCES = ["agency_entry", "ncic", "state_hotlist"];
  const AGENCY = "Sample Police Department (demo)";
  const ME = "sgt.rivera@sample-pd.example";

  // Points on main roads around Augusta, GA (never a home).
  const PLACES = {
    washington: ["Washington Road", 33.52289, -82.11828], gordon: ["Gordon Highway", 33.43761, -82.15787],
    wrightsboro: ["Wrightsboro Road", 33.47063, -82.11732], columbia: ["Columbia Road", 33.50661, -82.19474],
    i520: ["I-520", 33.47364, -82.08632], i20: ["I-20", 33.48073, -82.16651],
    riverwatch: ["Riverwatch Parkway", 33.52671, -82.10731], belair: ["North Belair Road", 33.50948, -82.14224],
    wheeler: ["Wheeler Road", 33.48769, -82.10788],
  };
  // Where and what the next simulated reads are.
  const NEXT = [["washington", "suv", "#7d1f24"], ["gordon", "sedan", "#e8e9ea"], ["wheeler", "pickup", "#26476b"],
    ["belair", "sedan", "#2b2d30"], ["i20", "suv", "#9aa0a5"]];

  let db;

  class DemoError extends Error {
    constructor(status, code, message) { super(message); this.status = status; this.code = code; }
  }
  const stamp = (t) => (t == null ? null : new Date(t).toISOString().slice(0, 19));   // naive UTC, like the API
  let ids = 0;
  const newId = () => (++ids).toString(16).padStart(8, "0") + "d".repeat(24);
  const normalize = (raw) => {
    const p = String(raw || "").toUpperCase().replace(/[^A-Z0-9]/g, "");
    if (p.length < 2 || p.length > 8) throw new DemoError(422, "invalid_plate", "plate must be 2-8 letters/digits");
    return p;
  };

  function record(action, target, detail = {}, at = Date.now()) {
    const { purpose = null, case_reference = null, ...rest } = detail;
    db.audit.unshift({ time_utc: stamp(at), action, plate_or_target: target, purpose, case_reference, by_email: ME,
      detail: JSON.stringify(rest) });
  }

  // look: { body, color, shown }. shown is the plate in the photo, when the camera misread it.
  function see(plate, at, place, body, color, confidence, shown) {
    const [road, lat, lon] = PLACES[place];
    const s = { id: newId(), plate, at, road, lat, lon, confidence, look: { body, color, shown: shown || plate } };
    db.sightings.push(s);
    return s;
  }
  const latest = (plate) => db.sightings.filter((s) => s.plate === plate && Date.now() - s.at < LOOKBACK_DAYS * DAY)
    .sort((a, b) => b.at - a.at)[0];

  function addTasking(plate, reason, source, case_reference, days, created, status = "active") {
    const t = { id: newId(), plate, reason, source, case_reference, status, created, expires: created + days * DAY, matches: [], lastAlert: null };
    db.taskings.push(t);
    record("tasking.created", plate, { case_reference, reason, source, days, tasking_id: t.id }, created);
    return t;
  }
  function alertOn(t, s) { t.matches.push(s); t.lastAlert = s.at; }

  function addPurchase(plate, sighting, case_reference, at) {
    const p = { id: newId(), plate, purpose: "law_enforcement", case_reference, at, sighting };
    db.purchases.push(p);
    record("purchase.completed", plate, { purpose: p.purpose, case_reference, purchase_id: p.id, price_cents: 0 }, at);
    return p;
  }

  function person(name, email, role, extra = {}) {
    return { account_id: newId(), email, name, role, mfa_enabled: true, mfa_required: true, active: true, invite_pending: false,
      created_at: stamp(Date.now() - 40 * DAY), last_login_at: stamp(Date.now() - 20 * MIN),
      portals: [{ portal: "agency", path: "/portal/", name: "Agency portal", role, user_id: "demo" }], ...extra };
  }

  function reset() {
    ids = 0;
    const now = Date.now();
    db = { audit: [], sightings: [], taskings: [], purchases: [], nextRead: 0, stage: "signed_in",
      alerts: { webhook_url: "https://dispatch.sample-pd.example/alpr", alert_email: null, webhook_secret_set: true } };
    db.people = [
      person("Sgt. Rivera", ME, "agency_admin"),
      person("Ofc. Brooks", "ofc.brooks@sample-pd.example", "officer", { last_login_at: stamp(now - 3 * HOUR) }),
      person("Det. Lindqvist", "det.lindqvist@sample-pd.example", "officer", { last_login_at: stamp(now - 26 * HOUR) }),
      person("Ofc. Tran", "ofc.tran@sample-pd.example", "officer", { mfa_enabled: false, invite_pending: true, last_login_at: null }),
    ];
    // Plates are DEMO or TEST and three digits, so none looks like a real one. Digits differ in every place
    // from plate to plate, so close matches come up only where the demo wants them (DEMO825).
    addTasking("DEMO592", "stolen_vehicle", "ncic", "26-03977", 14, now - 24 * DAY, "expired");
    addPurchase("DEMO592", null, "26-03977", now - 23 * DAY);                       // past retention: deleted
    addTasking("DEMO603", "stolen_plate", "agency_entry", "26-04210", 30, now - 9 * DAY, "cancelled");
    const plate = addTasking("DEMO259", "stolen_plate", "state_hotlist", "26-04388", 30, now - 6 * DAY);
    const warrant = addTasking("DEMO481", "felony_warrant", "agency_entry", "26-04402", 30, now - 4 * DAY);
    const stolen = addTasking("DEMO147", "stolen_vehicle", "ncic", "26-04417", 30, now - 2 * DAY);
    addTasking("DEMO360", "missing_person", "agency_entry", "26-04431", 14, now - 20 * HOUR);
    alertOn(plate, see("DEMO259", now - 3 * DAY - 2 * HOUR, "gordon", "pickup", "#e8e9ea", .94));
    alertOn(warrant, see("DEMO481", now - 29 * HOUR, "i520", "sedan", "#2b2d30", .97));
    alertOn(stolen, see("DEMO147", now - 27 * HOUR, "columbia", "suv", "#26476b", .96));
    alertOn(stolen, see("DEMO147", now - 48 * MIN, "wrightsboro", "suv", "#26476b", .98));
    // For plate lookups.
    see("DEMO714", now - 5 * HOUR, "riverwatch", "sedan", "#7d1f24", .97);
    see("DEMO936", now - 2 * DAY - HOUR, "wheeler", "pickup", "#2b2d30", .95);
    see("DEMO82S", now - 9 * HOUR, "belair", "sedan", "#9aa0a5", .83, "DEMO825");  // a misread: the photo shows DEMO825
    see("DEMO895", now - 31 * HOUR, "i20", "suv", "#e8e9ea", .96);                 // a different car, one character off
    const old = see("DEMO078", now - 5 * DAY, "washington", "suv", "#9aa0a5", .96);
    addPurchase("DEMO078", old, "26-04322", now - 4 * DAY);
    db.audit.sort((a, b) => (a.time_utc < b.time_utc ? 1 : -1));
  }

  // ------------------------------------------------------------------ close matches (same rule as app/similar.py)

  const LOOKALIKES = new Set("0O 0D 0Q OD OQ DQ 1I 1L 1T 1J IL IT 17 14 2Z 27 4A 5S 6G 68 7T 7Z 8B 38 3B CG UV VY MN KX EF PR HM HN"
    .split(" ").flatMap((p) => [p, p[1] + p[0]]));
  function closeness(typed, other) {
    if (typed === other) return null;
    if (typed.length === other.length) {
      const diff = [...typed].map((c, i) => c + other[i]).filter((p) => p[0] !== p[1]);
      if (diff.length > 2) return null;
      const unlike = diff.filter((p) => !LOOKALIKES.has(p)).length;
      return !unlike ? diff.length : diff.length === 1 ? 3 : 3 + unlike;
    }
    const [short, long] = typed.length < other.length ? [typed, other] : [other, typed];
    return long.length - short.length === 1 && [...long].some((_, i) => long.slice(0, i) + long.slice(i + 1) === short) ? 3 : null;
  }
  function similar(plate) {
    if (plate.length < 5) return [];
    return [...new Set(db.sightings.map((s) => s.plate))].filter((p) => latest(p)).map((p) => [closeness(plate, p), p])
      .filter(([c]) => c !== null).sort((a, b) => a[0] - b[0] || (a[1] < b[1] ? -1 : 1)).map(([, p]) => p);
  }

  // ------------------------------------------------------------------ views, field for field like the API's

  const session = () => ({ stage: db.stage, csrf_token: "demo", account: db.people[0], portal: "/portal/",
    organization: { organization_name: AGENCY, jurisdiction: "GA", status: "verified", law_enforcement: true },
    idle_minutes: 24 * 60 });   // the real portal signs out after 30 idle minutes; a meeting shouldn't
  const sightingView = (s) => ({ observed_at: stamp(s.at), lat: s.lat, lon: s.lon, jurisdiction: "GA", confidence: s.confidence,
    gps_locked: true, gps_fix_age_s: null });
  const box = () => [...PLATE_BOX];
  const taskingView = (t) => ({ tasking_id: t.id, plate: t.plate, reason: t.reason, source: t.source, case_reference: t.case_reference,
    status: t.status, created_at: stamp(t.created), expires_at: stamp(t.expires), match_count: t.matches.length,
    last_alert_at: stamp(t.lastAlert) });
  const purchaseView = (p) => ({ purchase_id: p.id, plate: p.plate, purpose: p.purpose, case_reference: p.case_reference,
    price_cents: 0, status: "completed", created_at: stamp(p.at) });

  const userView = ({ portals, ...u }) => ({ ...u, other_portals: portals.length > 1 });

  function findIn(list, id, what) {
    const x = list.find((i) => i.id === id);
    if (!x) throw new DemoError(404, "not_found", `${what} not found`);
    return x;
  }

  // ------------------------------------------------------------------ the stand-in server

  const NOT_HERE = "This is the demo, so there's no real account to change.";
  const routes = [
    ["GET", /^\/v1\/auth\/me$/, () => { if (db.stage === "out") throw new DemoError(401, "unauthorized", "not signed in"); return session(); }],
    ["POST", /^\/v1\/auth\/login$/, () => { db.stage = "mfa"; return session(); }],
    ["POST", /^\/v1\/auth\/mfa$/, () => { db.stage = "signed_in"; return session(); }],
    ["POST", /^\/v1\/auth\/logout$/, () => { db.stage = "out"; return { ok: true }; }],
    ["POST", /^\/v1\/signup\/agency$/, () => { throw new DemoError(403, "demo", "Agencies request access at dalpr.com, not in the demo."); }],
    ["GET", /^\/v1\/agency\/me$/, () => ({ organization_name: AGENCY, jurisdiction: "GA", approved_purposes: ["law_enforcement"],
      alert_settings: { ...db.alerts },
      tasking_options: { reasons: REASONS, sources: SOURCES, min_days: 7, max_days: 30, default_days: 14 } })],
    ["PUT", /^\/v1\/agency\/alert-settings$/, (m, b) => {
      db.alerts = { webhook_url: b.webhook_url || null, alert_email: b.alert_email || null, webhook_secret_set: Boolean(b.webhook_url) };
      record("agency.alert_settings", null, { email_set: Boolean(b.alert_email), secret_rotated: Boolean(b.rotate_secret) });
      return { webhook_url: db.alerts.webhook_url, alert_email: db.alerts.alert_email,
        webhook_secret: b.webhook_url && b.rotate_secret ? "demo-secret-not-real" : null };
    }],

    ["GET", /^\/v1\/taskings$/, (m, b, q) => db.taskings.filter((t) => q.get("active_only") === "false" || t.status === "active")
      .sort((a, c) => c.created - a.created).map(taskingView)],
    ["POST", /^\/v1\/taskings$/, (m, b) => {
      const plate = normalize(b.plate), case_reference = String(b.case_reference || "").trim();
      if (!db.alerts.webhook_url && !db.alerts.alert_email) throw new DemoError(409, "no_alert_destination", "set a webhook URL or alert email first");
      const same = db.taskings.find((t) => t.plate === plate && t.case_reference === case_reference && t.status === "active");
      return taskingView(same || addTasking(plate, b.reason, b.source, case_reference, b.days, Date.now()));
    }],
    ["GET", /^\/v1\/taskings\/(\w+)$/, (m) => {
      const t = findIn(db.taskings, m[1], "tasking"), s = t.matches[t.matches.length - 1];
      record("tasking.viewed", t.plate, { tasking_id: t.id });
      const base = `/v1/taskings/${t.id}`;
      return { ...taskingView(t), latest_sighting: s ? { ...sightingView(s), photo_url: `${base}/photo`, scene_url: `${base}/scene`,
        scene_plate_box: box() } : null };
    }],
    ["DELETE", /^\/v1\/taskings\/(\w+)$/, (m) => {
      const t = findIn(db.taskings, m[1], "tasking");
      t.status = "cancelled";
      record("tasking.cancelled", t.plate, { tasking_id: t.id });
      return taskingView(t);
    }],
    ["GET", /^\/v1\/taskings\/(\w+)\/(photo|scene)$/, (m) => {
      const t = findIn(db.taskings, m[1], "tasking"), s = t.matches[t.matches.length - 1];
      record(`tasking.${m[2]}_viewed`, t.plate, { tasking_id: t.id, sighting_id: s.id });
      return { picture: m[2], look: s.look };
    }],

    ["GET", /^\/v1\/plates\/([^/]+)\/availability$/, (m, b, q) => {
      const plate = normalize(decodeURIComponent(m[1])), purpose = q.get("purpose"), close = similar(plate), available = Boolean(latest(plate));
      record("plate.availability", plate, { purpose, available, similar: close });
      return { plate, available, price_cents: available ? 0 : null, lookback_days: LOOKBACK_DAYS,
        similar: close.map((p) => ({ plate: p, price_cents: 0 })), similar_more: false };
    }],
    ["POST", /^\/v1\/purchases$/, (m, b) => {
      const plate = normalize(b.plate), s = latest(plate);
      if (!s) throw new DemoError(404, "no_sighting", "no sighting available for this plate");
      const prior = db.purchases.find((p) => p.sighting === s);
      if (prior) throw new DemoError(409, "no_new_sighting", `no sighting newer than the one in purchase ${prior.id}`);
      const p = addPurchase(plate, s, String(b.case_reference).trim(), Date.now());
      return { purchase_id: p.id, plate, price_cents: 0, status: "completed" };
    }],
    ["GET", /^\/v1\/purchases$/, () => [...db.purchases].sort((a, c) => c.at - a.at).map(purchaseView)],
    ["GET", /^\/v1\/purchases\/(\w+)$/, (m) => {
      const p = findIn(db.purchases, m[1], "purchase"), s = p.sighting, base = `/v1/purchases/${p.id}`;
      record("purchase.viewed", p.plate, { purchase_id: p.id });
      return { ...purchaseView(p), purged: !s, sighting: s ? sightingView(s) : null, photo_url: s ? `${base}/photo` : null,
        scene_url: s ? `${base}/scene` : null, scene_plate_box: s ? box() : null };
    }],
    ["GET", /^\/v1\/purchases\/(\w+)\/(photo|scene)$/, (m) => {
      const p = findIn(db.purchases, m[1], "purchase");
      record(`purchase.${m[2]}_viewed`, p.plate, { purchase_id: p.id, sighting_id: p.sighting.id });
      return { picture: m[2], look: p.sighting.look };
    }],

    ["GET", /^\/v1\/agency\/usage$/, () => {
      const months = {};
      const month = (t) => (months[stamp(t).slice(0, 7)] ||= { lookups: 0, refunded: 0, amount_cents: 0, alerts: 0 });
      for (const p of db.purchases) month(p.at).lookups++;
      for (const t of db.taskings) for (const s of t.matches) month(s.at).alerts++;
      return { months: Object.keys(months).sort().reverse().map((k) => ({ month: k, ...months[k] })),
        active_hotlist: db.taskings.filter((t) => t.status === "active").length, price_cents: 0, invoices: [], billing_connected: false };
    }],
    ["GET", /^\/v1\/agency\/users$/, () => db.people.map(userView)],
    ["POST", /^\/v1\/agency\/users$/, (m, b) => {
      const email = String(b.email).trim().toLowerCase();
      if (db.people.some((u) => u.email === email)) throw new DemoError(409, "email_taken", "this person already belongs to an agency");
      const account = person(b.name, email, b.role, { mfa_enabled: false, invite_pending: true, last_login_at: null });
      db.people.push(account);
      record("agency.user_added", account.account_id, { email, role: b.role });
      return { account: userView(account), invite_url: "https://dalpr.com/portal/#demo-link-not-real" };
    }],
    ["POST", /^\/v1\/agency\/users\/(\w+)\/(deactivate|reactivate)$/, (m) => {
      const u = db.people.find((p) => p.account_id === m[1]);
      u.active = m[2] === "reactivate";
      record(`account.${m[2]}d`, u.account_id);
      return userView(u);
    }],
    ["POST", /^\/v1\/agency\/users\/(\w+)\/reset$/, (m) => ({ account: userView(db.people.find((p) => p.account_id === m[1])),
      link: "https://dalpr.com/portal/#demo-link-not-real" })],
    ["POST", /^\/v1\/agency\/api-key$/, () => { record("agency.api_key_rotated", null); return { api_key: "demo-key-not-real" }; }],
    ["GET", /^\/v1\/agency\/audit$/, (m, b, q) => {
      const since = stamp(Date.now() - Number(q.get("days") || 90) * DAY), rows = db.audit.filter((r) => r.time_utc >= since);
      record("agency.audit_export", null, { days: Number(q.get("days") || 90), rows: rows.length, format: q.get("format") || "json" });
      if (q.get("format") !== "csv") return rows;
      const cols = ["time_utc", "action", "plate_or_target", "purpose", "case_reference", "by_email", "detail"];
      const cell = (v) => { const s = v == null ? "" : /^[=+\-@]/.test(v) ? `'${v}` : String(v); return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s; };
      return { csv: [cols, ...rows.map((r) => cols.map((c) => r[c]))].map((r) => r.map(cell).join(",")).join("\r\n") + "\r\n" };
    }],
  ];

  function handle(method, path, body) {
    const url = new URL(path, "https://demo.invalid");
    for (const [verb, pattern, answer] of routes) {
      const m = verb === method && pattern.exec(url.pathname);
      if (m) return answer(m, body || {}, url.searchParams);
    }
    throw new DemoError(403, "demo", NOT_HERE);
  }

  // A camera reads a hotlist plate: the newest active entry that isn't in its alert cooldown.
  function simulate() {
    const now = Date.now();
    const t = db.taskings.filter((x) => x.status === "active" && !(x.lastAlert && now - x.lastAlert < COOLDOWN_MIN * MIN))
      .sort((a, b) => b.created - a.created)[0];
    if (!t) return null;
    const before = latest(t.plate);
    const [place, body, color] = NEXT[db.nextRead++ % NEXT.length];
    const s = see(t.plate, now, place, before ? before.look.body : body, before ? before.look.color : color, .97);
    alertOn(t, s);
    return { plate: t.plate, road: s.road };
  }

  // ------------------------------------------------------------------ pictures
  // Drawn, not photographed, and marked as samples: no real car, plate or person is in the demo.

  const W = 1600, H = 900, CAR = { x: 930, y: 690, w: 330 };   // the car ahead: middle, bottom, width
  const PLATE = { x: CAR.x - 47, y: CAR.y - 118, w: 94, h: 47 };
  const PLATE_BOX = [PLATE.x / W, PLATE.y / H, (PLATE.x + PLATE.w) / W, (PLATE.y + PLATE.h) / H];

  function shape(c, fill, points) {
    c.fillStyle = fill; c.beginPath();
    points.forEach(([x, y], i) => (i ? c.lineTo(x, y) : c.moveTo(x, y)));
    c.closePath(); c.fill();
  }
  function rounded(c, fill, x, y, w, h, r) { c.fillStyle = fill; c.beginPath(); c.roundRect(x, y, w, h, r); c.fill(); }
  function fade(c, y0, y1, from, to) { const g = c.createLinearGradient(0, y0, 0, y1); g.addColorStop(0, from); g.addColorStop(1, to); return g; }

  function road(c) {
    c.fillStyle = fade(c, 0, 430, "#8fb4d4", "#dfe9ef"); c.fillRect(0, 0, W, 430);
    for (let i = 0; i < 46; i++) {                                                   // trees
      const x = i * 37 - 20, far = Math.min(1, Math.abs(x - 800) / 800), r = 26 + far * 70 + (i * 53 % 23);
      c.fillStyle = ["#48613f", "#3d5537", "#56704a"][i % 3];
      c.beginPath(); c.ellipse(x, 425 - r * .55, r * .8, r, 0, 0, 7); c.fill();
    }
    c.fillStyle = fade(c, 415, H, "#8d9a6c", "#66764a"); c.fillRect(0, 415, W, H);
    shape(c, "#b9b7ae", [[735, 415], [865, 415], [1920, H], [-320, H]]);              // shoulder
    shape(c, fade(c, 415, H, "#83868a", "#54575b"), [[742, 415], [858, 415], [1800, H], [-200, H]]);
    shape(c, "#e9c63a", [[744, 415], [746, 415], [-130, H], [-160, H]]);
    shape(c, "#eceded", [[854, 415], [856, 415], [1765, H], [1738, H]]);
    for (let k = 0; k < 7; k++) {                                                    // lane dashes toward the horizon
      const a = 415 + 485 * (k / 7) ** 2.1, b = 415 + 485 * ((k + .45) / 7) ** 2.1, at = (y) => 798 - (y - 415) * .1, wide = (y) => 1 + (y - 415) * .02;
      shape(c, "#eceded", [[at(a) - wide(a), a], [at(a) + wide(a), a], [at(b) + wide(b), b], [at(b) - wide(b), b]]);
    }
    for (const [x, s] of [[1330, 1], [1090, .45], [985, .22]]) {                      // utility poles
      c.fillStyle = "#5d5046"; c.fillRect(x, 470 - 460 * s, 14 * s, 460 * s + 30 * s); c.fillRect(x - 55 * s, 470 - 425 * s, 124 * s, 9 * s);
    }
  }

  function shade(hex, by) {
    const n = parseInt(hex.slice(1), 16), f = (v) => Math.max(0, Math.min(255, Math.round(v + by)));
    return `rgb(${f(n >> 16)},${f(n >> 8 & 255)},${f(n & 255)})`;
  }

  // The back of a car. x: middle, y: bottom of the tires, w: width. plate: text, or null for a blurred one.
  function car(c, x, y, w, body, color, plate) {
    c.save(); c.translate(x, y); c.scale(w / 330, w / 330);
    c.fillStyle = "rgba(20,22,25,.35)"; c.beginPath(); c.ellipse(0, -4, 185, 17, 0, 0, 7); c.fill();
    rounded(c, "#17181a", -148, -62, 52, 62, 8); rounded(c, "#17181a", 96, -62, 52, 62, 8);
    const top = { sedan: -228, suv: -276, pickup: -262 }[body], belt = body === "sedan" ? -158 : -168;
    shape(c, fade(c, top, belt, shade(color, 26), color), [[-104, top + 8], [-92, top], [92, top], [104, top + 8], [146, belt + 6], [-146, belt + 6]]);
    shape(c, fade(c, top, belt, "#4a5a66", "#1f272d"), [[-90, top + 18], [90, top + 18], [118, belt - 6], [-118, belt - 6]]);
    shape(c, "rgba(255,255,255,.13)", [[-40, top + 18], [6, top + 18], [-22, belt - 6], [-78, belt - 6]]);
    rounded(c, fade(c, belt, -36, shade(color, 14), shade(color, -28)), -160, belt, 320, -belt - 34, 20);
    if (body === "pickup") { rounded(c, shade(color, -34), -138, belt + 8, 276, 5, 2); rounded(c, shade(color, -20), -34, belt + 18, 68, 13, 4); }
    else rounded(c, shade(color, -30), -118, belt + 24, 236, 3, 1);
    for (const s of [-1, 1]) {
      if (body === "pickup") rounded(c, "#b3211c", s < 0 ? -158 : 132, belt + 12, 26, 62, 5);
      else rounded(c, "#b3211c", s < 0 ? -156 : 100, belt + 30, 56, 26, 7);
      rounded(c, "#e9635a", s < 0 ? -150 : 138, belt + 36, 12, 12, 3);
    }
    rounded(c, body === "pickup" ? "#a9adb1" : shade(color, -42), -164, -66, 328, 34, 10);
    rounded(c, "#1c1d1f", -140, -36, 280, 12, 4);
    c.restore();
    const px = x - w * 47 / 330, py = y - w * 118 / 330, k = w / 330;
    if (plate === null) {                                                            // blurred, as the camera does it
      const tones = ["#c9c9c6", "#b2b3b4", "#d3d2cd", "#a9abad", "#c0bfbb"];
      for (let i = 0; i < 24; i++) { c.fillStyle = tones[(i * 7 + (i >> 2)) % 5]; c.fillRect(px + (i % 8) * 11.75 * k, py + Math.floor(i / 8) * 15.7 * k, 12.4 * k, 16.2 * k); }
      return;
    }
    c.save(); c.translate(px, py); c.scale(k, k);
    rounded(c, "#2a2a2a", -2, -2, 98, 51, 5); rounded(c, "#fafaf7", 0, 0, 94, 47, 4);
    c.textAlign = "center"; c.fillStyle = "#8a5a00"; c.font = "700 8px Arial, sans-serif"; c.fillText("SAMPLE", 47, 10);
    c.fillStyle = "#15171a"; c.font = "700 23px 'Arial Narrow', Arial, sans-serif"; c.fillText(plate, 47, 36, 84);
    c.restore();
  }

  function draw(kind, look) {
    const view = kind === "scene" ? { x: 0, y: 0, w: W, h: H, out: 1600 } : { x: 710, y: 375, w: 440, h: 330, out: 960 };
    const canvas = document.createElement("canvas"), k = view.out / view.w;
    canvas.width = view.out; canvas.height = Math.round(view.h * k);
    const c = canvas.getContext("2d");
    c.scale(k, k); c.translate(-view.x, -view.y);
    road(c);
    car(c, 560, 575, 175, "sedan", "#b7bcc0", null);                                 // someone else's car: its plate is blurred
    car(c, CAR.x, CAR.y, CAR.w, look.body, look.color, look.shown);
    c.setTransform(1, 0, 0, 1, 0, 0);
    c.font = "700 26px Arial, sans-serif";
    const note = "SAMPLE PICTURE, NOT A REAL CAR", wide = c.measureText(note).width;
    c.fillStyle = "#ffe600"; c.fillRect(0, 0, wide + 32, 44); c.fillStyle = "#111"; c.fillText(note, 16, 31);
    return new Promise((done) => canvas.toBlob(done, "image/jpeg", .9));
  }

  reset();
  return { handle, simulate, reset, draw, DemoError };
})();

if (typeof module !== "undefined") module.exports = Demo;   // for the tests, which run it in Node

if (typeof window !== "undefined") {
  // Every request the portal makes is answered here. The page is also served with connect-src 'none'.
  window.fetch = async (path, opts = {}) => {
    const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
    try {
      const r = Demo.handle(opts.method || "GET", String(path), opts.body ? JSON.parse(opts.body) : undefined);
      if (r && r.picture) return new Response(await Demo.draw(r.picture, r.look), { headers: { "Content-Type": "image/jpeg" } });
      if (r && r.csv !== undefined) return new Response(r.csv, { headers: { "Content-Type": "text/csv" } });
      return json(200, r);
    } catch (e) {
      if (!(e instanceof Demo.DemoError)) throw e;
      return json(e.status, { error: e.code, message: e.message });
    }
  };

  document.addEventListener("DOMContentLoaded", () => {
    const $ = (id) => document.getElementById(id), say = $("demo-say");
    $("demo-reset").addEventListener("click", () => location.reload());
    $("demo-read").addEventListener("click", async () => {
      if ($("app").hidden) { say.textContent = "Sign in first. Any email, password and code work in the demo."; return; }
      const hit = Demo.simulate();
      if (!hit) {
        say.textContent = "Nothing to alert on: add a plate to the hotlist. A plate alerts at most once every 15 minutes, so it can't be used to follow a car.";
        return;
      }
      say.textContent = `A camera just read ${hit.plate} on ${hit.road}. In real use the alert goes to the agency's own system (Alert settings).`;
      document.querySelector('[data-tab="taskings"]').click();
      for (let i = 0; i < 40; i++) {      // the list redraws first; then open the entry that matched
        await new Promise((r) => setTimeout(r, 25));
        const row = [...document.querySelectorAll("#taskings-body tr")].find((tr) => tr.querySelector(".plate").textContent === hit.plate);
        if (row && i > 1) { row.click(); break; }
      }
    });
  });
}

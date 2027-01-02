// Operator console: scan heat map, latest plates, checking plates and labeling training images, verify agencies, review flagged sightings, suppress plates, refunds, drivers,
// finance, the audit log and portal accounts. Screens over the existing /v1/admin API.
"use strict";

(() => {
  const P = window.Portal;
  const { api, el, label, money, when, ago, notify, fail } = P;
  const $ = (id) => document.getElementById(id);
  let showTab = null;
  const objectUrls = [];
  const q = (params) => new URLSearchParams(Object.entries(params).filter(([, v]) => v)).toString();

  function onTab(name) {
    while (objectUrls.length) URL.revokeObjectURL(objectUrls.pop());
    const load = { home: loadHome, map: loadMap, recent: loadRecent, training: startTraining, tuning: loadTuning, agencies: loadAgencies, flagged: loadFlagged, suppress: loadSuppressed,
                   purchases: () => loadPurchases(""), applications: openApplications, drivers: loadDrivers, finance: loadFinance, audit: () => loadAudit({}),
                   accounts: loadAccounts, account: () => P.accountPanel($("tab-account")) }[name];
    if (load) load();
  }

  const stat = (n, k, tab, attention) => el("div", { class: `stat ${attention ? "attention" : ""}` },
    el("div", { class: "n" }, String(n)), el("div", { class: "k" }, tab ? P.link(k, () => showTab(tab)) : k));

  async function loadHome() {
    try {
      const o = await api("GET", "/v1/admin/overview");
      $("home-stats").replaceChildren(
        stat(o.buyers_pending, "Agencies waiting", "agencies", o.buyers_pending > 0),
        stat(o.flagged_sightings, "Flagged sightings", "flagged", o.flagged_sightings > 0),
        stat(o.sightings_to_check, "Reads to check", "training", o.sightings_to_check > 0),
        stat(o.sightings_24h, "Sightings, last 24 h", "recent"), stat(o.purchases_24h, "Lookups, last 24 h", "purchases"),
        stat(o.driver_applications_new, "New driver applications", "applications", o.driver_applications_new > 0),
        stat(o.drivers, "Drivers", "drivers"), stat(o.devices_seen_24h, "Cameras seen, last 24 h"),
        stat(o.active_taskings, "Active hotlist entries"));
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ scan map

  let scanMap = null, statesLoaded = false, pendingFocus = null;

  async function loadMap() {
    if (!scanMap) scanMap = window.ScanMap.create($("scanmap"));
    scanMap.resize();  // the tab was hidden, so the canvas had no size yet
    const days = $("map-days").value;
    try {
      if (!statesLoaded) { scanMap.setStates(await api("GET", "/v1/admin/map/states")); statesLoaded = true; }
      const m = await api("GET", `/v1/admin/sightings/heatmap?days=${days}`);
      scanMap.setCells(m.cells, m.digits);
      const range = $("map-days").selectedOptions[0].textContent.toLowerCase();
      $("map-summary").textContent = m.total
        ? `${m.total.toLocaleString()} scan${m.total === 1 ? "" : "s"} in ${m.cells.length.toLocaleString()} place${m.cells.length === 1 ? "" : "s"}, ${range}.`
          + (m.truncated ? " Only the busiest places are shown." : "")
        : `No scans ${range === "everything kept" ? "kept" : range}.`;
      $("map-legend-max").textContent = m.total ? `(busiest 110 m square: ${scanMap.maxCount().toLocaleString()})` : "";
      if (pendingFocus) { scanMap.focus(pendingFocus.lat, pendingFocus.lon); pendingFocus = null; }
      else { scanMap.clearPin(); scanMap.fit(); }
      const top = [...m.cells].sort((a, b) => b[2] - a[2]).slice(0, 10);
      $("map-table").replaceChildren(P.table(["Scans", "Place (lat, lon)", ""],
        top.map(([lat, lon, n]) => el("tr", {}, el("td", {}, n.toLocaleString()),
          el("td", {}, `${lat.toFixed(m.digits)}, ${lon.toFixed(m.digits)}`),
          el("td", {}, P.link("Show on map", () => { scanMap.focus(lat, lon); $("scanmap").scrollIntoView({ block: "center" }); })))),
        "No scans in this time."));
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ latest plates

  function sightingsTable(rows, reload, empty) {
    return P.table(["Uploaded", "Seen", "Plate", "Where", "Confidence", "Driver", "Status", "Photo", ""],
        rows.map((s) => {
          const photoCell = el("td", {}, s.photo_url ? P.action("Show photo", async (btn) => {
            const url = URL.createObjectURL(await api("GET", s.photo_url));
            objectUrls.push(url);
            btn.replaceWith(el("img", { class: "photo", src: url, alt: `Photo of ${s.plate}` }));
          }, "secondary") : el("span", { class: "muted" }, "none"),
          s.scene_url ? P.action("Full photo", async (btn) => {
            const url = URL.createObjectURL(await api("GET", s.scene_url));
            objectUrls.push(url);
            btn.replaceWith(P.scenePhoto(url, s.plate, s.scene_plate_box));
          }, "secondary") : null);
          const review = (accept) => P.action(!accept ? "Reject" : s.needs_check ? "It's right" : "Accept", async () => {
            if (!accept && !window.confirm(`Reject this read of ${s.plate}? It won't be sold or paid.`)) return;
            await api("POST", `/v1/admin/sightings/${s.id}/review`, { accept });
            notify(`Read of ${s.plate} ${accept ? "accepted" : "rejected"}.`); reload();
          }, accept ? "secondary" : "danger");
          return el("tr", {}, el("td", {}, ago(s.uploaded_at)), el("td", {}, when(s.observed_at)),
            el("td", {}, el("span", { class: "plate" }, s.plate), s.plate_region ? el("div", { class: "muted small" }, s.plate_region) : null),
            el("td", {}, s.jurisdiction, " ", P.link("map", () => { pendingFocus = { lat: s.lat, lon: s.lon }; showTab("map"); }),
              s.gps_locked === false ? el("div", { class: "warn small" }, s.gps_fix_age_s == null ? "no GPS lock" : `no GPS lock, last fix ${Math.round(s.gps_fix_age_s)} s old`) : null),
            el("td", {}, s.confidence == null ? "" : `${Math.floor(s.confidence * 100)}%`),
            el("td", { class: "small" }, s.driver_email || s.contributor_id),
            el("td", { class: `status-${s.status}` }, label(s.status), s.reason ? el("div", { class: "muted small" }, label(s.reason)) : null,
              s.needs_check ? el("div", { class: "warn small" }, "Needs a check") : null,
              s.typed_plate && s.typed_plate !== s.plate ? el("div", { class: "muted small" }, `You typed ${s.typed_plate}`) : null),
            photoCell,
            el("td", { class: "row-actions" }, s.status !== "accepted" || s.needs_check ? review(true) : null, s.status !== "rejected" ? review(false) : null));
        }), empty);
  }

  async function loadRecent() {
    try {
      const rows = await api("GET", "/v1/admin/sightings/recent?limit=10");
      $("recent-body").replaceChildren(sightingsTable(rows, loadRecent, "No plates uploaded yet."));
    } catch (e) { fail(e); }
  }

  // Reads the camera wasn't sure enough of: how many are left, and the ones with no image to label.
  async function loadChecks() {
    try {
      const r = await api("GET", "/v1/admin/sightings/to-check?limit=10");
      $("checks-summary").textContent = r.total
        ? `${r.total.toLocaleString()} read${r.total === 1 ? "" : "s"} under ${Math.round(r.below * 100)}% confidence still to check.`
        : `Every read under ${Math.round(r.below * 100)}% confidence has been checked.`;
      $("checks-misread").hidden = !r.misread;
      $("checks-misread-text").textContent = r.misread === 1 ? "You typed a different plate for 1 read that police can still find."
        : `You typed a different plate for ${r.misread.toLocaleString()} reads that police can still find.`;
      $("checks-other").hidden = !r.without_image;
      $("checks-other-count").textContent = r.without_image > r.sightings.length ? `The newest ${r.sightings.length} of ${r.without_image.toLocaleString()}.` : "";
      $("checks-body").replaceChildren(sightingsTable(r.sightings, loadChecks, ""));
    } catch (e) { fail(e); }
  }

  async function rejectMisread() {
    if (!window.confirm("Reject every read you typed a different plate for? They won't be sold or paid.")) return;
    try {
      const r = await api("POST", "/v1/admin/sightings/reject-misread");
      notify(`${r.rejected.toLocaleString()} read${r.rejected === 1 ? "" : "s"} rejected.`); loadChecks();
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ check plates and label training images

  const training = { items: [], at: -1, done: false, busy: false };

  async function trainingProgress() {
    const s = await api("GET", "/v1/admin/training");
    const states = s.labeled_by_state.filter((r) => r.plate_region).map((r) => `${r.plate_region} ${r.count}`).join(", ");
    $("training-progress").textContent = `${s.labeled.toLocaleString()} labeled, ${s.unlabeled.toLocaleString()} to go.`
      + (states ? ` Labeled by state: ${states}.` : "")
      + (!s.collecting ? " Collecting new images is turned off."
        : s.total >= s.max_images ? ` The store is full (${s.max_images.toLocaleString()} images), so new ones aren't being kept.` : "");
    return s;
  }

  async function startTraining() {
    Object.assign(training, { items: [], at: -1, done: $("training-filter").value === "done", busy: false });
    await Promise.all([trainingStep(1), loadChecks(), loadFrames(false), window.MarkPlates.start()]);
  }

  // Whole photos from cameras (training only, never plate reads), a page at a time.
  let framesAfter = "";
  const frameUrls = [];

  async function loadFrames(more) {
    const size = 12;
    try {
      const r = await api("GET", `/v1/admin/training/frames?${q({ limit: size, after: more ? framesAfter : "" })}`);
      if (!more) { while (frameUrls.length) URL.revokeObjectURL(frameUrls.pop()); $("frames-list").replaceChildren(); }
      $("frames-progress").textContent = (r.total ? `${r.total.toLocaleString()} photo${r.total === 1 ? "" : "s"} kept.` : "No photos yet.")
        + (!r.collecting ? " Collecting new ones is turned off."
          : r.total >= r.max_frames ? ` The store is full (${r.max_frames.toLocaleString()} photos), so new ones aren't being kept.` : "");
      $("frames-download").hidden = !r.total;
      $("frames-more").hidden = r.items.length < size;
      if (r.items.length) framesAfter = r.items[r.items.length - 1].id;
      for (const item of r.items) {
        const url = URL.createObjectURL(await api("GET", `${item.image_url}?small=true`));
        frameUrls.push(url);
        const found = item.finds && item.finds.boxes.length;
        // What the camera found is shown only once the photo is marked, so that it can't steer the marking.
        const about = [item.light, item.plates ? `${item.plates.length} marked` : "not marked yet", item.finds && item.plates ? `camera found ${found} plate${found === 1 ? "" : "s"}` : ""].filter(Boolean).join(", ");
        const card = el("figure", {},
          el("a", { href: item.image_url, target: "_blank", rel: "noopener" }, el("img", { class: "photo", src: url, alt: "Whole photo from a camera" })),
          el("figcaption", { class: "muted small" }, about),
          P.action("Delete", async () => {
            if (!window.confirm("Delete this photo? It can't be brought back.")) return;
            await api("DELETE", `/v1/admin/training/frames/${item.id}`);
            card.remove(); notify("Photo deleted.");
          }, "danger"));
        $("frames-list").append(card);
      }
    } catch (e) { fail(e); }
  }

  // Run one step at a time, so a double press of Enter can't label the next image with this plate.
  async function trainingStep(by, act) {
    if (training.busy) return;
    training.busy = true;
    try {
      if (act && (await act()) === false) return;
      training.at = Math.max(0, training.at + by);
      if (training.at >= training.items.length) {
        const last = training.items[training.items.length - 1];
        const more = await api("GET", `/v1/admin/training/images?${q({ labeled: training.done ? "true" : "", after: training.done && last ? last.id : "" })}`);
        if (more.length) { training.items = more; training.at = 0; } else training.at = training.items.length;
      }
      await showTraining(await trainingProgress());
    } catch (e) { fail(e); } finally { training.busy = false; }
  }

  async function showTraining(summary) {
    const item = training.items[training.at];
    $("training-item").hidden = !item;
    if (!item) {
      $("training-progress").textContent += training.done ? " No more labeled images."
        : summary.total ? " Nothing left to label." : " Images appear here as cameras upload photos.";
      return;
    }
    const f = $("training-form"), img = $("training-photo"), canvas = $("training-zoom");
    f.plate.value = item.plate || item.guess || "";
    f.region.value = item.plate ? item.plate_region || "" : /^[A-Za-z]{2}$/.test(item.guess_region || "") ? item.guess_region : "";
    $("training-check").hidden = !item.needs_check;
    $("training-guess").textContent = item.plate ? `Already labeled${item.guess ? `. The camera read ${item.guess}` : ""}. Saving replaces the label.`
      : item.guess ? `The camera read ${item.guess}${item.guess_confidence == null ? "" : ` (${Math.round(item.guess_confidence * 100)}% sure)`}. Check every letter against the image. If you change it, the camera's read is rejected.`
      : "The camera's read was deleted with its sighting, so type the plate from the image.";
    $("training-back").disabled = training.at === 0;
    canvas.getContext("2d").clearRect(0, 0, canvas.width, canvas.height);
    img.removeAttribute("src");
    while (objectUrls.length) URL.revokeObjectURL(objectUrls.pop());
    const url = URL.createObjectURL(await api("GET", item.image_url));
    objectUrls.push(url);
    img.src = url;
    await img.decode();
    drawCloseUp();
    f.plate.focus(); f.plate.select();
  }

  function drawCloseUp() {
    const img = $("training-photo"), canvas = $("training-zoom"), ctx = canvas.getContext("2d", { willReadFrequently: true });
    if (!img.naturalWidth) return;
    // Cameras frame the photo around the plate: centered, about 70% of the way down, a quarter of the width.
    const w = img.naturalWidth * 0.4, h = Math.min(w / 2, img.naturalHeight);
    const y = Math.min(Math.max(0, img.naturalHeight * 0.7 - h / 2), img.naturalHeight - h);
    ctx.imageSmoothingQuality = "high";
    ctx.drawImage(img, img.naturalWidth * 0.3, y, w, h, 0, 0, canvas.width, canvas.height);
    if ($("training-brighten").checked) stretchLight(ctx, canvas.width, canvas.height);
  }

  // Spread the plate's own dark-to-light range over the full range. Measured on the middle of the close-up, where the
  // plate is, so headlights around it don't count. Only what is on screen changes, never the stored image.
  function stretchLight(ctx, w, h) {
    const image = ctx.getImageData(0, 0, w, h), d = image.data, counts = new Uint32Array(256);
    let n = 0;
    for (let y = Math.round(h * 0.25); y < h * 0.75; y += 2) {
      for (let x = Math.round(w * 0.22); x < w * 0.78; x += 2) {
        const i = (y * w + x) * 4;
        counts[Math.round(0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2])]++;
        n++;
      }
    }
    const level = (share) => { let sum = 0, v = 0; while (v < 255 && (sum += counts[v]) < n * share) v++; return v; };
    const dark = level(0.02), light = level(0.98), gain = Math.min(255 / Math.max(light - dark, 1), 12);
    if (gain < 1.15) return;
    for (let i = 0; i < d.length; i++) if (i % 4 !== 3) d[i] = (d[i] - dark) * gain;
    ctx.putImageData(image, 0, 0);
  }

  function saveTraining(ev) {
    ev.preventDefault();
    const f = ev.target;
    trainingStep(1, async () => {
      const item = training.items[training.at];
      const r = await api("POST", `/v1/admin/training/images/${item.id}/label`, { plate: f.plate.value, plate_region: f.region.value.trim() || null });
      if (r.result === "deleted_suppressed") {
        training.items.splice(training.at--, 1);
        notify("That plate is suppressed, so its image was deleted.");
      } else {
        Object.assign(item, r, { needs_check: false });
        notify(r.read === "rejected" ? `Saved as ${r.plate}. The camera's read, ${item.guess}, was rejected. Press Back if you mistyped.` : "");
      }
      loadChecks();
      return true;
    });
  }

  function deleteTraining() {
    trainingStep(1, async () => {
      const item = training.items[training.at];
      if (!window.confirm(item.guess ? `Delete this image for good? The camera's read, ${item.guess}, stays as it is.` : "Delete this image for good?")) return false;
      await api("DELETE", `/v1/admin/training/images/${item.id}`);
      loadChecks();
      training.items.splice(training.at--, 1);
      return true;
    });
  }

  function notAPlate() {
    trainingStep(1, async () => {
      const item = training.items[training.at];
      if (!window.confirm(item.guess ? `Not a license plate? The camera's read, ${item.guess}, is rejected and this image is deleted.`
        : "Not a license plate? This image is deleted.")) return false;
      await api("POST", `/v1/admin/training/images/${item.id}/not-a-plate`);
      training.items.splice(training.at--, 1);
      notify(""); loadChecks();
      return true;
    });
  }

  // ------------------------------------------------------------------ camera tuning

  // [name, how to show a value]
  const SETTINGS = {
    shutter_us: ["Shutter", (v) => `1/${Math.round(1e6 / v).toLocaleString()} s`],
    night_shutter_us: ["Longest shutter in the dark", (v) => `1/${Math.round(1e6 / v).toLocaleString()} s`],
    target_luma: ["Picture brightness", String],
    lens_position: ["Sharpest at", (v) => `${Math.round(1 / v)} m`],
    ocr_pad: ["Margin around the plate", (v) => `${Math.round(v * 100)}%`],
    ocr_large_model: ["Larger reading model", (v) => (v ? "on" : "off")],
    ocr_red_channel: ["Second read in red", (v) => (v ? "on" : "off")],
    min_confidence: ["Lowest confidence kept", (v) => `${Math.round(v * 100)}%`],
    vote_frames: ["Reads to vote over", String],
    vote_wait_s: ["Longest wait for votes", (v) => `${v} s`],
  };
  const OUTCOMES = { won: "Better, now the best", worse: "Worse", no_difference: "No clear difference", fewer_found: "Found too few plates",
                     unsupported: "Camera can't run it", stopped: "Stopped, another won", kept: "Stayed the best", beaten: "Beaten",
                     restarted: "Test started over" };
  const percent = (x) => (x == null ? "" : `${(x * 100).toFixed(1)}%`);
  const changeText = (b) => {
    if (b.is_best) return "Best so far";
    const [, name, from, to] = /^(\w+): (.+) to (.+)$/.exec(b.change) || [];
    const [title, show] = SETTINGS[name] || [name, String];
    return `${title}: ${show(JSON.parse(from))} \u2192 ${show(JSON.parse(to))}`;
  };
  const tuningCells = (b) => [el("td", {}, changeText(b)), el("td", {}, percent(b.score)), el("td", {}, b.found.toLocaleString()),
    el("td", {}, b.read.toLocaleString()), el("td", {}, `${b.right.toLocaleString()} of ${b.reviewed.toLocaleString()}`),
    el("td", {}, b.found_per_hour == null ? "" : b.found_per_hour.toLocaleString()),
    el("td", {}, percent(b.blurred))];
  const TUNING_COLUMNS = ["Settings", "Score", "Found", "Read", "Right, of checked", "Found per hour", "Blurred"];

  const LIGHTS = { day: "Day", night: "Night" };

  const LOOKS = { clear: "Clear", small: "Too small", dark: "Too dark", washed: "Washed out", blurred: "Blurred" };

  // Where plates are lost, from the camera's first scan to a read that staff confirmed.
  function stepsBlock(s, scan) {
    const head = el("h3", {}, "Where plates are lost");
    // Marked photos are of any date, not of this round, so they stay out of the table.
    const missed = el("p", {}, scan.readable
      ? `Before this: the first scan found ${scan.found.toLocaleString()} of ${scan.readable.toLocaleString()} readable plates (${percent(scan.found / scan.readable)}) in the photos you marked.`
      : "Before this: plates the first scan missed aren't measured yet. Mark the plates in some whole photos to see how many it misses.");
    if (!s.found) return [head, missed, el("p", { class: "muted" }, "Nothing counted yet. This needs camera version 0.21.0 or later.")];
    const share = (n, of) => (of ? percent(n / of) : "");
    const wrong = s.reviewed - s.right - s.unreadable;
    const rows = [
      ["Found by the first scan", s.found, "", ""],
      ["Some text read", s.text, share(s.text, s.found), "The rest: no letters or digits could be read"],
      ["Read with enough confidence", s.read, share(s.read, s.text), "The rest: the reader was never sure enough"],
      ["Saved on the camera", s.kept, share(s.kept, s.read), "The rest: the same plate again, or not allowed there"],
      ["Reached the server", s.received, share(s.received, s.kept), "The rest: still waiting to upload, or turned down"],
      ["Right, of those checked", `${s.right.toLocaleString()} of ${s.reviewed.toLocaleString()}`, share(s.right, s.reviewed),
        s.reviewed ? `${wrong.toLocaleString()} read wrong, ${s.unreadable.toLocaleString()} that you couldn't read either` : ""],
    ];
    return [head, missed,
      el("p", { class: "muted small" }, "This round, all settings together, starting from the plates the first scan found."),
      P.table(["Step", "Plates", "Of the step before", ""], rows.map(([name, n, pct, why]) =>
        el("tr", {}, el("td", {}, name), el("td", {}, n.toLocaleString()), el("td", {}, pct), el("td", { class: "small muted" }, why)))),
      el("h3", {}, "By how the plate looked"),
      P.table(["Picture", "Found", "Read", "Right, of checked"], s.looks.filter((l) => l.found || l.reviewed).map((l) =>
        el("tr", {}, el("td", {}, LOOKS[l.look]), el("td", {}, `${l.found.toLocaleString()} (${share(l.found, s.found) || "0%"})`),
          el("td", {}, `${l.read.toLocaleString()} (${share(l.read, l.found) || "0%"})`),
          el("td", {}, `${l.right.toLocaleString()} of ${l.reviewed.toLocaleString()}`)))),
      el("p", { class: "muted small" }, "The camera sorts plates by size, contrast and sharpness, so this is a rough guide. If most are clear but not read, the reading is the weak step. If most are dark, small or blurred, it's the picture."),
    ];
  }

  function tuningCard(t) {
    const reviews = t.bundles.reduce((n, b) => n + b.needs_reviews, 0);
    const status = !t.enabled ? "Paused. Cameras run only the best settings so far."
      : t.at_maximum ? "No single change does better any more. Cameras run the best settings."
      : `Round ${t.round}. ` + (reviews ? `At least ${reviews} more reads to check before anything can be decided.` : "Counting until the difference is clear.");
    const best = Object.entries({ ...t.defaults, ...t.bundles[0].settings })
      .map(([k, v]) => { const [title, show] = SETTINGS[k] || [k, String]; return `${title}: ${show(v)}`; }).join(". ") + ".";
    const now = P.table([...TUNING_COLUMNS, "Status"], t.bundles.map((b) => {
      const needs = [b.needs_found ? `${b.needs_found} more plates` : "", b.needs_reviews ? `${b.needs_reviews} more checks` : ""].filter(Boolean);
      return el("tr", {}, ...tuningCells(b), el("td", { class: "small" }, needs.length ? `Needs ${needs.join(", ")}`
        : b.chance_better == null ? "" : `${Math.round(b.chance_better * 100)}% likely better than the best`));
    }), "Nothing yet.");
    const past = P.table(["Round", ...TUNING_COLUMNS, "Result"], t.past.map((b) =>
      el("tr", {}, el("td", {}, String(b.round)), ...tuningCells(b), el("td", {}, OUTCOMES[b.status] || b.status))), "Nothing tested yet.");
    return el("div", { class: "card" },
      el("div", { class: "row" }, el("h2", {}, LIGHTS[t.light]),
        el("button", { type: "button", class: "secondary", "aria-label": `${t.enabled ? "Pause" : "Resume"} the ${t.light} test`,
                       onclick: () => switchTuning(t.light, !t.enabled) }, t.enabled ? "Pause" : "Resume")),
      el("p", { class: "muted" }, status), now, ...stepsBlock(t.steps, t.first_scan),
      el("h3", {}, "Best settings so far"), el("p", {}, best),
      el("h3", {}, "Tested before"), past);
  }

  function showTuning(s) {
    $("tuning-status").textContent = "";
    $("tuning-lights").replaceChildren(...s.lights.map(tuningCard));
  }

  async function loadTuning() {
    try { showTuning(await api("GET", "/v1/admin/tuning")); } catch (e) { fail(e); }
  }

  async function switchTuning(light, enabled) {
    try { showTuning(await api("POST", "/v1/admin/tuning", { light, enabled })); } catch (e) { fail(e); }
  }

  async function startTuningOver() {
    if (!window.confirm("Start the day and night tests over? Do this after changing the camera itself, such as its focus. Both begin again from the default settings and count from zero. Past results stay listed.")) return;
    try { showTuning(await api("POST", "/v1/admin/tuning/start-over")); } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ agencies

  async function loadAgencies() {
    const status = $("agency-filter").value;
    try {
      const rows = await api("GET", `/v1/admin/buyers?${q({ status })}`);
      $("agencies-body").replaceChildren(P.table(["Agency", "Type", "ORI / licence", "State", "Contact", "Signed up", "Status", ""],
        rows.map((b) => el("tr", {},
          el("td", {}, b.organization_name), el("td", {}, label(b.organization_type)), el("td", {}, b.license_number || ""),
          el("td", {}, b.jurisdiction), el("td", {}, b.email), el("td", {}, when(b.created_at)),
          el("td", { class: `status-${b.status}` }, label(b.status), b.notes ? el("div", { class: "muted small" }, b.notes) : null),
          el("td", { class: "row-actions" },
            b.status !== "verified" ? P.action("Verify", async () => {
              const notes = window.prompt(`Verify ${b.organization_name} for: ${b.declared_purposes.join(", ")}.\nHow did you check them? (saved to the audit log)`);
              if (!notes || !notes.trim()) return;
              await api("POST", `/v1/admin/buyers/${b.user_id}/verify`, { approve: true, notes: notes.trim() });
              notify(`${b.organization_name} verified.`); loadAgencies();
            }) : null,
            b.status === "pending" ? P.action("Reject", async () => {
              const notes = window.prompt(`Reject ${b.organization_name}? Reason:`);
              if (!notes || !notes.trim()) return;
              await api("POST", `/v1/admin/buyers/${b.user_id}/verify`, { approve: false, notes: notes.trim() });
              loadAgencies();
            }, "danger") : null,
            b.status === "verified" ? P.action("Suspend", async () => {
              if (!window.confirm(`Suspend ${b.organization_name}? Its people lose access to data at once.`)) return;
              await api("POST", `/v1/admin/buyers/${b.user_id}/suspend`); loadAgencies();
            }, "danger") : null,
            P.action("Invite admin", async () => {
              const email = window.prompt(`Email for ${b.organization_name}'s portal administrator`, b.email);
              if (!email) return;
              const r = await api("POST", `/v1/admin/buyers/${b.user_id}/invite`, { email: email.trim() });
              if (r.linked_existing) {  // no invite link: they keep the sign-in they have
                $("agency-link").replaceChildren();
                notify(`${r.account.email} now runs ${b.organization_name} with the sign-in they already have.`);
              } else $("agency-link").replaceChildren(P.secretBox(`Invite for ${r.account.email}`, r.invite_url, "Emailed too. Works once, for 7 days."));
            }, "secondary")))),
        status === "pending" ? "No agencies waiting." : "None."));
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ flagged sightings

  async function loadFlagged() {
    try {
      const rows = await api("GET", "/v1/admin/sightings/flagged");
      $("flagged-body").replaceChildren(P.table(["Seen", "Plate", "Why flagged", "Driver", "Photo", ""],
        rows.map((s) => {
          const photoCell = el("td", {}, s.photo_url ? P.action("Show photo", async (btn) => {
            const url = URL.createObjectURL(await api("GET", s.photo_url));
            objectUrls.push(url);
            btn.replaceWith(el("img", { class: "photo", src: url, alt: `Photo of ${s.plate}` }));
          }, "secondary") : el("span", { class: "muted" }, "none"));
          const review = (accept) => P.action(accept ? "Accept" : "Reject", async () => {
            await api("POST", `/v1/admin/sightings/${s.id}/review`, { accept });
            notify(`Sighting of ${s.plate} ${accept ? "accepted" : "rejected"}.`); loadFlagged();
          }, accept ? "" : "danger");
          return el("tr", {}, el("td", {}, when(s.observed_at)), el("td", { class: "plate" }, s.plate), el("td", {}, label(s.reason)),
            el("td", { class: "small" }, s.contributor_id), photoCell, el("td", { class: "row-actions" }, review(true), review(false)));
        }), "Nothing flagged."));
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ suppressions

  async function loadSuppressed() {
    try {
      const rows = await api("GET", "/v1/admin/suppressions");
      $("suppress-body").replaceChildren(P.table(["Plate", "Reason", "Since"],
        rows.map((s) => el("tr", {}, el("td", { class: "plate" }, s.plate), el("td", {}, s.reason), el("td", {}, when(s.created_at)))),
        "No suppressed plates."));
    } catch (e) { fail(e); }
  }

  async function suppress(ev) {
    ev.preventDefault();
    const f = ev.target;
    if (!window.confirm(`Suppress ${f.plate.value.trim()}? It will never be sold or alerted on.`)) return;
    try {
      const r = await api("POST", "/v1/admin/suppressions", { plate: f.plate.value.trim(), reason: f.reason.value.trim() });
      notify(`${r.plate} suppressed.`); f.reset(); loadSuppressed();
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ lookups and refunds

  async function loadPurchases(plate) {
    try {
      const rows = await api("GET", `/v1/admin/purchases?${q({ plate })}`);
      $("purchases-body").replaceChildren(P.table(["Date", "Buyer", "Plate", "Purpose", "Case", "Price", "Status", ""],
        rows.map((p) => el("tr", {}, el("td", {}, when(p.created_at)), el("td", {}, p.organization_name || p.buyer_id),
          el("td", { class: "plate" }, p.plate), el("td", {}, label(p.purpose)), el("td", {}, p.case_reference),
          el("td", {}, money(p.price_cents)), el("td", { class: `status-${p.status}` }, label(p.status)),
          el("td", {}, p.status === "completed" ? P.action("Refund", async () => {
            const reason = window.prompt(`Refund ${money(p.price_cents)} to ${p.organization_name}? Reason:`);
            if (!reason || reason.trim().length < 3) return;
            await api("POST", `/v1/admin/purchases/${p.purchase_id}/refund`, { reason: reason.trim() });
            notify("Refunded."); loadPurchases(plate);
          }, "danger") : null))),
        "No lookups found."));
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ drivers

  async function loadDrivers() {
    try {
      const rows = await api("GET", "/v1/admin/contributors");
      // Last 7 days from the cameras' own tallies. "Driving" is the share of hours on spent driving, red lights included: a
      // camera left running in a parked car shows many hours on and a low share (flagged).
      const pct = (x) => (x == null ? "" : `${Math.round(x * 100)}%`);
      $("drivers-body").replaceChildren(P.table(["Email", "Joined", "Cameras", "Last seen", "Hours on (7d)", "Driving (7d)",
        "Miles (7d)", "Plates/hour reading (7d)", "Sightings kept", "Balance", "Payouts set up", "Monthly goal"],
        rows.map((d) => {
          const w = d.last_7_days || {};
          const parked = w.hours_online >= 2 && w.moving_share != null && w.moving_share < 0.3;
          return el("tr", {}, el("td", {}, d.email), el("td", {}, when(d.created_at)), el("td", {}, String(d.devices)),
            el("td", {}, ago(d.last_seen_at)), el("td", {}, String(w.hours_online ?? 0)),
            el("td", { class: parked ? "health-bad" : "", title: parked ? "Mostly on while parked" : "" }, pct(w.moving_share)),
            el("td", {}, String(w.miles ?? 0)), el("td", {}, w.plates_per_reading_hour == null ? "" : String(w.plates_per_reading_hour)),
            el("td", {}, String(d.sightings_kept)), el("td", {}, money(d.balance_cents)),
            el("td", {}, d.payout_account_set ? "Yes" : "No"),
            el("td", { class: "row-actions" }, d.select_goal
              ? [`${(Math.floor(d.select_goal.seconds / 360) / 10).toFixed(1)} of ${d.select_goal.goal_hours} h`, P.action("Remove goal", async () => {
                if (!window.confirm(`Take ${d.email} off the monthly driving goal?`)) return;
                await api("DELETE", `/v1/admin/contributors/${d.user_id}/select`); loadDrivers();
              }, "secondary")]
              : P.action("Make select driver", async () => {
                if (!window.confirm(`Make ${d.email} a select driver? Their portal starts showing the monthly driving goal.`)) return;
                await api("PUT", `/v1/admin/contributors/${d.user_id}/select`); loadDrivers();
              }, "secondary")));
        }), "No drivers yet."));
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ driver applications

  function openApplications() {
    $("applications-link").replaceChildren();
    return loadApplications();
  }

  async function loadApplications() {
    const f = $("applications-filter");
    try {
      const r = await api("GET", `/v1/admin/driver-applications?${q({ status: f.status.value, city: f.city.value, min_hours: f.min_hours.value, sort: f.sort.value })}`);
      const p = r.places;
      $("places-summary").replaceChildren(el("strong", {}, p.limit == null ? `${p.used} taken, no limit set` : `${p.used} of ${p.limit} taken`),
        `. ${p.with_camera} driver${p.with_camera === 1 ? " has" : "s have"} a camera paired.`);
      if (document.activeElement !== $("places-form").limit) $("places-form").limit.value = p.limit ?? "";
      const city = f.city.value, cityName = f.city.selectedOptions[0].dataset.name;
      const cities = r.cities.some((c) => c.key === city) || !city ? r.cities : [{ key: city, name: cityName, count: 0 }, ...r.cities];
      f.city.replaceChildren(el("option", { value: "" }, "All cities"), ...cities.map((c) =>
        el("option", { value: c.key, "data-name": c.name, selected: c.key === city }, `${c.name} (${c.count})`)));
      const n = r.applications.length;
      $("applications-count").textContent = n ? `${n} application${n === 1 ? "" : "s"}, ${r.applications.reduce((t, a) => t + a.hours_per_week, 0).toLocaleString()} driving hours a week in total.` : "";
      $("applications-body").replaceChildren(P.table(["Name", "Main city", "Hours a week", "Driving", "Applied", "Status", ""],
        r.applications.map(applicationRow), "No applications match."));
    } catch (e) { fail(e); }
  }

  function applicationRow(a) {
    const path = `/v1/admin/driver-applications/${a.id}`;
    const invite = (url) => $("applications-link").replaceChildren(url
      ? P.secretBox(`Sign-up link for ${a.name}`, url, `Send it to ${[a.email, a.phone].filter(Boolean).join(" or ")}. It works once, for 7 days.`)
      : el("p", { class: "warn" }, `${a.name} already has an account. Tell them they can add a camera in the driver portal.`));
    const move = (status, text, cls) => P.action(text, async () => {
      if (a.status === "approved" && !window.confirm(`Take ${a.name}'s place back?${a.cameras ? ` Their ${a.cameras === 1 ? "camera stops" : `${a.cameras} cameras stop`} uploading now.` : ""}`)) return;
      await api("POST", `${path}/status`, { status }); openApplications();
    }, cls);
    return el("tr", {},
      el("td", {}, el("strong", {}, a.name), el("div", { class: "small" }, a.email), a.phone ? el("div", { class: "small" }, a.phone) : null,
        a.note ? el("div", { class: "muted small" }, a.note) : null),
      el("td", {}, `${a.city}, ${a.state}`), el("td", {}, String(a.hours_per_week), el("span", { class: "only-narrow" }, " h a week")),
      el("td", {}, label(a.driving)), el("td", {}, when(a.applied_at)),
      el("td", {}, { new: "New", waitlist: "Waiting list", approved: "Approved", declined: "Declined" }[a.status],
        a.status !== "approved" ? null : el("div", { class: "muted small" }, a.invite_pending ? "Hasn't signed up yet"
          : a.cameras ? `${a.cameras} camera${a.cameras === 1 ? "" : "s"}` : "No camera yet")),
      el("td", {}, el("div", { class: "row-actions" },
        a.status === "approved" ? null : P.action("Approve", async () => {
          const r = await api("POST", `${path}/approve`);
          notify(`${a.name} approved.`); await loadApplications(); invite(r.invite_url);
        }),
        a.status === "approved" && a.invite_pending ? P.action("New link", async () => invite((await api("POST", `${path}/link`)).invite_url), "secondary") : null,
        a.status === "waitlist" ? null : move("waitlist", a.status === "approved" ? "Take place back" : "Waiting list", "secondary"),
        a.status === "declined" || a.status === "approved" ? null : move("declined", "Decline", "danger"),
        a.status === "declined" && !a.has_account ? P.action("Delete", async () => {
          if (!window.confirm(`Delete ${a.name}'s application? It can't be brought back.`)) return;
          await api("DELETE", path); openApplications();
        }, "danger") : null)));
  }

  async function savePlaces(ev) {
    ev.preventDefault();
    const v = ev.target.limit.value.trim();
    try {
      await api("PUT", "/v1/admin/driver-places", { limit: v === "" ? null : Number(v) });
      ev.target.limit.blur(); notify("Saved."); loadApplications();
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ finance

  async function loadFinance() {
    try {
      const f = await api("GET", "/v1/admin/finance");
      $("finance-body").replaceChildren(
        P.facts([["Gross lookup sales", money(f.gross_sales_cents)], ["Platform revenue", money(f.platform_revenue_cents)],
                 ["Owed to drivers", money(f.contributor_liability_cents)], ["Paid out to drivers", money(f.paid_out_cents)],
                 ["Lookups", String(f.purchases)],
                 ["Ledger balanced", el("span", { class: f.ledger_balanced ? "health-ok" : "health-bad" }, f.ledger_balanced ? "Yes" : "NO: investigate")]]));
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ audit log

  async function loadAudit(params) {
    try {
      const rows = await api("GET", `/v1/admin/audit?${q({ ...params, limit: 300 })}`);
      $("audit-body").replaceChildren(P.table(["#", "Time", "Action", "Target", "Actor", "Details"],
        rows.map((a) => {
          const d = { ...(a.detail || {}) };
          const by = d.by_email; delete d.by_email; delete d.by_account;
          return el("tr", {}, el("td", {}, String(a.seq)), el("td", {}, when(a.at)), el("td", {}, a.action),
            el("td", { class: "small" }, a.target || ""), el("td", { class: "small" }, by || a.actor_id || "system"),
            el("td", { class: "small" }, Object.keys(d).length ? JSON.stringify(d) : ""));
        }), "No entries."));
    } catch (e) { fail(e); }
  }

  async function verifyChain() {
    try {
      const r = await api("GET", "/v1/admin/audit/verify");
      const p = $("audit-chain");
      p.textContent = r.ok ? "Chain checked: no entry has been changed or removed." : `Chain broken at entry ${r.first_bad_seq}. Investigate now.`;
      p.className = r.ok ? "health-ok" : "warn";
    } catch (e) { fail(e); }
  }

  // ------------------------------------------------------------------ accounts

  async function loadAccounts() {
    try {
      const rows = await api("GET", `/v1/admin/accounts?${q({ role: $("accounts-filter").value })}`);
      const me = P.session.account.account_id;
      const has = (a, k) => (a.portals || []).some((p) => p.portal === k);
      const linkBtn = (a, k, text) => has(a, k) ? null : P.action(text, async () => {
        if (!window.confirm(`Let ${a.email} open the ${k === "admin" ? "operator console" : "driver portal"} with the same sign-in?`)) return;
        await api("POST", `/v1/admin/accounts/${a.account_id}/portals`, { portal: k }); loadAccounts();
      }, "secondary");
      $("accounts-body").replaceChildren(P.table(["Email", "Name", "Portals", "Agency", "Status", "Authenticator", "Last sign-in", ""],
        rows.map((a) => el("tr", {}, el("td", {}, a.email), el("td", {}, a.name || ""),
          el("td", {}, (a.portals && a.portals.length ? a.portals : [{ portal: a.role, role: a.role }]).map((p, i) => [i ? ", " : "",
            label(p.role), (a.portals || []).length > 1 && a.account_id !== me ? [" ", P.link("remove", async () => {
              if (!window.confirm(`Remove ${label(p.role)} from ${a.email}? Their other portals keep working.`)) return;
              try { await api("DELETE", `/v1/admin/accounts/${a.account_id}/portals/${p.portal}`); loadAccounts(); } catch (e) { fail(e); }
            })] : null])),
          el("td", {}, a.organization_name || ""), el("td", {}, !a.active ? "Turned off" : a.invite_pending ? "Invite sent" : "Active"),
          el("td", {}, a.mfa_enabled ? "On" : "Off"), el("td", {}, when(a.last_login_at)),
          el("td", { class: "row-actions" }, a.account_id === me ? [el("span", { class: "muted" }, "You"), " ", linkBtn(a, "driver", "Add driver portal")] : [
            a.active ? P.action("Turn off", async () => {
              if (!window.confirm(`Turn off ${a.email}?`)) return;
              await api("POST", `/v1/admin/accounts/${a.account_id}/deactivate`); loadAccounts();
            }, "danger") : P.action("Turn on", async () => { await api("POST", `/v1/admin/accounts/${a.account_id}/reactivate`); loadAccounts(); }, "secondary"),
            linkBtn(a, "driver", "Add driver portal"), linkBtn(a, "admin", "Add console"),
            P.action("Reset sign-in", async () => {
              if (!window.confirm(`Reset ${a.email}? They're signed out and get a link to set a new password and authenticator.`)) return;
              const r = await api("POST", `/v1/admin/accounts/${a.account_id}/reset`, { clear_mfa: true });
              $("staff-link").replaceChildren(P.secretBox(`Link for ${a.email}`, r.link, "Emailed too. Works once."));
            }, "secondary")]))), "No accounts."));
    } catch (e) { fail(e); }
  }

  async function addStaff(ev) {
    ev.preventDefault();
    const f = ev.target;
    try {
      const r = await api("POST", "/v1/admin/staff", { email: f.email.value.trim(), name: f.name.value.trim() || null });
      $("staff-link").replaceChildren(P.secretBox(`Invite for ${r.account.email}`, r.invite_url, "Emailed too. Works once, for 7 days."));
      f.reset(); loadAccounts();
    } catch (e) { fail(e); }
  }

  document.addEventListener("DOMContentLoaded", () => {
    showTab = P.tabs(onTab);
    $("agency-filter").addEventListener("change", loadAgencies);
    $("map-days").addEventListener("change", loadMap);
    $("map-zoom-in").addEventListener("click", () => scanMap && scanMap.zoom(2));
    $("map-zoom-out").addEventListener("click", () => scanMap && scanMap.zoom(0.5));
    $("map-fit").addEventListener("click", () => { if (scanMap) { scanMap.clearPin(); scanMap.fit(); } });
    $("recent-refresh").addEventListener("click", loadRecent);
    $("training-brighten").addEventListener("change", drawCloseUp);
    $("training-filter").addEventListener("change", startTraining);
    $("training-form").addEventListener("submit", saveTraining);
    $("training-skip").addEventListener("click", () => trainingStep(1));
    $("training-back").addEventListener("click", () => trainingStep(-1));
    $("training-delete").addEventListener("click", deleteTraining);
    $("training-notplate").addEventListener("click", notAPlate);
    $("checks-reject").addEventListener("click", rejectMisread);
    $("tuning-review").addEventListener("click", () => showTab("training"));
    $("tuning-start-over").addEventListener("click", startTuningOver);
    $("frames-more").addEventListener("click", () => loadFrames(true));
    $("suppress-form").addEventListener("submit", suppress);
    $("purchase-search").addEventListener("submit", (ev) => { ev.preventDefault(); loadPurchases(ev.target.plate.value.trim()); });
    $("audit-form").addEventListener("submit", (ev) => { ev.preventDefault(); loadAudit({ target: ev.target.target.value.trim(), actor_id: ev.target.actor_id.value.trim() }); });
    $("audit-verify").addEventListener("click", verifyChain);
    $("staff-form").addEventListener("submit", addStaff);
    $("places-form").addEventListener("submit", savePlaces);
    $("applications-filter").addEventListener("change", loadApplications);
    $("applications-filter").addEventListener("submit", (ev) => ev.preventDefault());
    $("accounts-filter").addEventListener("change", loadAccounts);
  });

  P.boot({
    roles: ["staff"],
    signinNote: "Staff only.",
    onSignedIn: () => { $("app").hidden = false; showTab("home"); },
    onSignedOut: () => { $("app").hidden = true; },
  });
})();

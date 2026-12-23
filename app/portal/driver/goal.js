// The monthly driving goal on the driver portal's Overview, for select drivers only (GET /v1/me/goal).
// It counts time driven, never speed or plates.
"use strict";

window.DriverGoal = (() => {
  const { el, ago } = window.Portal;
  const SVG = "http://www.w3.org/2000/svg";

  // Rounded down, so the page never says 40.0 before the goal is really reached.
  const hours = (seconds) => (Math.floor(seconds / 360) / 10).toFixed(1);
  const whole = (h) => String(Number(h.toFixed(1)));
  function duration(seconds) {
    const min = Math.ceil(seconds / 60), h = Math.floor(min / 60), m = min % 60;
    return [h ? `${h} h` : "", m || !h ? `${m} min` : ""].filter(Boolean).join(" ");
  }
  // "2026-12-23" is a plain date, so show it without shifting it to the viewer's time zone.
  const plain = (day, opts) => new Date(`${day}T00:00:00Z`).toLocaleDateString(undefined, { timeZone: "UTC", ...opts });
  const monthName = (month) => plain(`${month}-01`, { month: "long" });
  const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

  function car() {
    const svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("viewBox", "0 0 48 22");
    svg.setAttribute("class", "goal-car");
    svg.setAttribute("aria-hidden", "true");
    const add = (tag, attrs) => {
      const e = document.createElementNS(SVG, tag);
      for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
      svg.append(e);
    };
    add("path", { d: "M2 17v-6l8-2 7-7h14l8 7 7 2v6z", fill: "currentColor" });
    add("path", { d: "M14 9l5-5h5v5zM26 4h4l6 5H26z", class: "goal-glass" });
    add("circle", { cx: 12, cy: 17, r: 4.5, fill: "currentColor", class: "goal-wheel" });
    add("circle", { cx: 37, cy: 17, r: 4.5, fill: "currentColor", class: "goal-wheel" });
    return svg;
  }

  function road(g) {
    const share = Math.min(g.seconds / (g.goal_hours * 3600), 1);
    const fill = el("div", { class: "goal-fill" }), marker = el("div", { class: "goal-marker" }, car());
    fill.style.width = `${share * 100}%`;  // set from script: the page's CSP refuses style attributes
    marker.style.left = `clamp(24px, ${share * 100}%, 100% - 24px)`;  // stays on the road at both ends
    return el("div", { class: "goal-road" },
      el("div", { class: "goal-lane" }, marker),
      el("div", { class: "goal-track", role: "progressbar", "aria-label": "Hours driven this month", "aria-valuemin": 0,
        "aria-valuemax": g.goal_hours, "aria-valuenow": Math.min(Number(hours(g.seconds)), g.goal_hours) }, fill),
      el("ol", { class: "goal-stops" }, g.milestones.map((m) => el("li", { class: m.reached_on ? "reached" : "" },
        el("b", {}, `${whole(m.hours)} h`),
        el("span", {}, m.reached_on ? plain(m.reached_on, { month: "short", day: "numeric" }) : "to go")))));
  }

  function headline(g) {
    if (g.status === "reached") return `You made it. ${monthName(g.month)}'s goal is done.`;
    if (g.status === "next_month") return "Don't rush to catch up. A fresh month is close.";
    const rest = `about ${duration(g.needed_per_day_seconds)} a day gets you there`;
    if (g.status === "on_pace") return `You're on pace: ${rest}.`;
    return `Still within reach: ${rest}.`;
  }

  function week(w) {
    const share = Math.min(w.seconds / w.goal_seconds, 1), met = w.seconds >= w.goal_seconds;
    const fill = el("div", { class: "goal-fill" });
    fill.style.width = `${share * 100}%`;
    return el("div", { class: "card" }, el("h2", {}, "This week"),
      el("p", { class: "goal-week" }, el("b", {}, hours(w.seconds)), ` of ${whole(w.goal_seconds / 3600)} hours`),
      el("div", { class: "goal-track thin" }, fill),
      el("p", {}, w.streak > 1 ? `${w.streak} full weeks in a row.` : w.streak ? "1 full week. Fill the next one to keep the streak going." : "Fill the bar to start a streak."),
      el("p", { class: "muted small" }, met ? "This week is done." : "Weeks run Monday to Sunday. Four full weeks make the month."));
  }

  function calendar(g) {
    const [y, m] = g.month.split("-").map(Number);
    const count = new Date(Date.UTC(y, m, 0)).getUTCDate(), lead = (new Date(Date.UTC(y, m - 1, 1)).getUTCDay() + 6) % 7;
    const driven = new Map(g.days.map((d) => [d.day, d.seconds]));
    const cells = [];
    for (let d = 1; d <= count; d++) {
      const key = `${g.month}-${String(d).padStart(2, "0")}`, s = driven.get(key) || 0;
      // Two hours fills a square, so a very long day earns nothing extra.
      const level = s >= 7200 ? "l3" : s >= 3600 ? "l2" : s > 0 ? "l1" : "";
      const cell = el("li", { class: `${level}${key === g.today ? " today" : ""}${key > g.today ? " ahead" : ""}` },
        el("span", {}, String(d)), s ? el("b", {}, hours(s)) : null);
      if (d === 1) cell.style.gridColumnStart = String(lead + 1);
      cells.push(cell);
    }
    return el("div", { class: "card" }, el("h2", {}, `${monthName(g.month)}, hours by day`),
      el("div", { class: "goal-days head", "aria-hidden": "true" }, ["M", "T", "W", "T", "F", "S", "S"].map((d) => el("span", {}, d))),
      el("ol", { class: "goal-days" }, cells));
  }

  function past(g) {
    if (!g.past_months.length) return null;
    const won = g.past_months.filter((p) => p.reached).length;
    return el("div", { class: "card" }, el("h2", {}, "Past months"),
      el("p", { class: "muted" }, `Goal reached in ${won} of ${plural(g.past_months.length, "month")}.`),
      el("ul", { class: "goal-months" }, g.past_months.map((p) => el("li", { class: p.reached ? "reached" : "" },
        el("span", {}, plain(`${p.month}-01`, { month: "short", year: "numeric" })), el("b", {}, `${hours(p.seconds)} h`),
        el("span", {}, p.reached ? "Goal reached" : "")))));
  }

  // The first look after passing a milestone says so once. Remembered in this browser only.
  function fresh(g) {
    const passed = g.milestones.filter((m) => m.reached_on).length;
    try {
      const key = `goal-seen-${g.month}`, seen = Number(localStorage.getItem(key) || 0);
      if (passed <= seen) return null;
      localStorage.setItem(key, String(passed));
    } catch (e) { return null; }
    if (g.status === "reached") return null;  // the headline already says it
    return el("p", { class: "goal-new", role: "status" }, `New milestone: ${whole(g.milestones[passed - 1].hours)} hours driven.`);
  }

  function show(box, g) {
    box.hidden = !g.selected;
    if (!g.selected) { box.replaceChildren(); return; }
    const [y, m] = g.month.split("-").map(Number);
    const lastDay = plain(new Date(Date.UTC(y, m, 0)).toISOString().slice(0, 10), { month: "long", day: "numeric" });
    // Midnight UTC in the driver's own time: when a camera without the update ends its day.
    const utcMidnight = new Date(`${g.today}T00:00:00Z`).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
    const note = ["Driving with the camera on counts, and so do red lights and other stops of up to ",
      `${plural(g.max_stop_minutes, "minute")}, once you drive on. Longer stops don't count. Speed and plate counts don't matter.`,
      ` The month closes at midnight at the end of ${lastDay}.`,
      ` ${g.counted_at ? `Last update from your camera: ${ago(g.counted_at)}.` : "Your camera hasn't sent any hours yet."}`,
      " Your agreement with us decides what you're paid."];
    const outdated = g.camera_outdated ? el("p", { class: "warn" }, "Your camera needs a software update. Until it has it, red lights ",
      `and other stops aren't counted, and its days end at ${utcMidnight}.`) : "";
    box.replaceChildren(
      el("section", { class: `card goal-card ${g.status}` },
        el("div", { class: "goal-top" },
          el("p", { class: "goal-count" }, el("b", {}, hours(g.seconds)), ` of ${g.goal_hours} hours`),
          el("p", { class: "goal-left" }, el("b", {}, String(g.days_left)), g.days_left === 1 ? " day left" : " days left")),
        el("h2", {}, headline(g)), fresh(g), road(g),
        el("p", { class: "small" }, el("b", {}, "Check this when you're parked."), " Take breaks. Spreading the hours out works just as well as long days.")),
      el("div", { class: "goal-pair" }, week(g.week), calendar(g)),
      past(g) || "", outdated, el("p", { class: "muted small" }, note));
  }

  return { show };
})();

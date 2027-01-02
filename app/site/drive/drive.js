// The driver application form. Staff see what it sends in the operator console (app/applications.py).
"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const form = $("apply-form"), error = $("apply-error"), button = form.querySelector("button");

  async function call(path, body) {
    const r = await fetch(path, { method: body ? "POST" : "GET", cache: "no-store", credentials: "same-origin",
      headers: { "X-Requested-With": "dalpr-portal", ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body && JSON.stringify(body) });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.message || "Something in the form isn't right. Check your answers and try again.");
    return j;
  }

  async function loadStates() {
    try {
      const states = (await call("/v1/signup/options")).driver_states || [];
      for (const s of states) form.state.append(new Option(s, s));
      if (states.length === 1) form.state.value = states[0];
      $("state-note").textContent = states.length ? "Only states we've launched in are listed." : "Applications aren't open in any state yet.";
      button.disabled = !states.length;
    } catch (e) { error.textContent = "The form didn't load fully. Reload the page to try again."; }
  }

  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    error.textContent = "";
    button.disabled = true;
    try {
      await call("/v1/driver-applications", {
        name: form.elements.name.value, email: form.email.value, phone: form.phone.value || null, city: form.city.value,
        state: form.state.value, hours_per_week: Number(form.hours_per_week.value), driving: form.driving.value,
        note: form.note.value || null, adult: form.adult.checked });
      $("apply-box").hidden = true;
      $("apply-done").hidden = false;
      $("apply-done").focus();
    } catch (e) {
      const m = e instanceof TypeError ? "Couldn't reach the server. Check your connection and try again." : e.message;
      error.textContent = m.charAt(0).toUpperCase() + m.slice(1);
    } finally { button.disabled = false; }
  });

  loadStates();
})();

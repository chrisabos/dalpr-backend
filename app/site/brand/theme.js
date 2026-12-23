// Light and dark mode for the site and the portals. The device's own setting applies until someone
// uses the button; their choice is then kept in this browser. Loaded in <head> without defer, so a
// saved choice applies before the first paint.
"use strict";
(() => {
  const root = document.documentElement;
  const system = window.matchMedia("(prefers-color-scheme: dark)");
  let saved = null;
  try { saved = localStorage.getItem("theme"); } catch (e) { /* storage blocked: follow the device */ }
  if (saved === "dark" || saved === "light") root.dataset.theme = saved;

  const isDark = () => (root.dataset.theme ? root.dataset.theme === "dark" : system.matches);
  const MOON = "M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5z";
  const SUN = "M12 7a5 5 0 1 0 0 10 5 5 0 0 0 0-10zM11 1h2v3h-2zM11 20h2v3h-2zM1 11h3v2H1zM20 11h3v2h-3z"
    + "M3.5 4.9l1.4-1.4 2.1 2.1-1.4 1.4zM17 18.4l1.4-1.4 2.1 2.1-1.4 1.4zM17 5.6l2.1-2.1 1.4 1.4-2.1 2.1zM3.5 19.1l2.1-2.1L7 18.4l-2.1 2.1z";

  document.addEventListener("DOMContentLoaded", () => {
    const bar = document.querySelector(".site-nav") || document.querySelector(".top");
    if (!bar) return;
    const NS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(NS, "svg");
    const path = document.createElementNS(NS, "path");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("aria-hidden", "true");
    svg.append(path);
    const button = document.createElement("button");
    button.type = "button";
    button.className = "theme";
    button.append(svg);
    const show = () => {
      const name = isDark() ? "Switch to light mode" : "Switch to dark mode";
      path.setAttribute("d", isDark() ? SUN : MOON);
      button.setAttribute("aria-label", name);
      button.title = name;
    };
    button.addEventListener("click", () => {
      root.dataset.theme = isDark() ? "light" : "dark";
      try { localStorage.setItem("theme", root.dataset.theme); } catch (e) { /* lasts for this page only */ }
      show();
    });
    system.addEventListener("change", show);
    show();
    bar.append(button);
  });
})();

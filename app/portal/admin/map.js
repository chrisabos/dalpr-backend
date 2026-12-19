// Operator console scan map: a heat map of where plates were read, drawn on a canvas over state outlines
// served by our own API. No third-party map tiles, so nothing about where staff look leaves the server.
// The API gives counts per ~110 m grid cell, never single reads.
"use strict";

window.ScanMap = (() => {
  // Sequential blue ramp (light = few scans, dark = many), from the console's chart palette.
  const RAMP = ["#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#2370cd", "#1757ac", "#0e3d7e"];
  const US = { lat0: 24.3, lon0: -125, lat1: 49.5, lon1: -66.5 };
  const MIN_SCALE = 256, MAX_SCALE = 256 * 2 ** 19;

  // Web Mercator: lon/lat -> 0..1 world units.
  const wx = (lon) => (lon + 180) / 360;
  const wy = (lat) => { const s = Math.sin((lat * Math.PI) / 180); return 0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI); };
  const unLon = (x) => x * 360 - 180;
  const unLat = (y) => (Math.atan(Math.sinh(Math.PI * (1 - 2 * y))) * 180) / Math.PI;

  function hexRgb(h) { return [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16)); }

  // 256-entry colour lookup by heat level, interpolating the ramp.
  const LUT = (() => {
    const stops = RAMP.map(hexRgb), out = new Uint8ClampedArray(256 * 3);
    for (let i = 0; i < 256; i++) {
      const t = (i / 255) * (stops.length - 1), k = Math.min(Math.floor(t), stops.length - 2), f = t - k;
      for (let c = 0; c < 3; c++) out[i * 3 + c] = stops[k][c] + (stops[k + 1][c] - stops[k][c]) * f;
    }
    return out;
  })();

  function create(box, { onStatus } = {}) {
    const canvas = document.createElement("canvas");
    canvas.className = "scanmap-canvas";
    canvas.setAttribute("role", "img");
    canvas.setAttribute("aria-label", "Heat map of plate scans");
    const tip = document.createElement("div");
    tip.className = "scanmap-tip";
    tip.hidden = true;
    box.replaceChildren(canvas, tip);

    const heat = document.createElement("canvas");
    let states = null, cells = [], digits = 3, maxN = 1, pin = null;
    let view = { scale: 2048, cx: wx(-84), cy: wy(33) };  // world units at canvas centre
    let w = 0, h = 0, dpr = 1, raf = 0;

    const toPx = (lon, lat) => [(wx(lon) - view.cx) * view.scale + w / 2, (wy(lat) - view.cy) * view.scale + h / 2];

    function resize() {
      dpr = window.devicePixelRatio || 1;
      w = box.clientWidth; h = box.clientHeight;
      if (!w || !h) return;
      canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr);
      heat.width = canvas.width; heat.height = canvas.height;
      draw();
    }

    function draw() {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(paint);
    }

    function polygons(geom) {
      return geom.type === "Polygon" ? [geom.coordinates] : geom.type === "MultiPolygon" ? geom.coordinates : [];
    }

    function paint() {
      if (!w || !h) return;
      const g = canvas.getContext("2d");
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
      g.fillStyle = "#e9edf2";
      g.fillRect(0, 0, w, h);
      if (states) {
        g.beginPath();
        for (const f of states.features) for (const poly of polygons(f.geometry)) for (const ring of poly) {
          ring.forEach(([lon, lat], i) => { const [x, y] = toPx(lon, lat); i ? g.lineTo(x, y) : g.moveTo(x, y); });
          g.closePath();
        }
        g.fillStyle = "#ffffff"; g.fill("evenodd");
        g.strokeStyle = "#b9c1cd"; g.lineWidth = 1; g.stroke();
      }
      paintHeat(g);
      if (pin) {
        const [x, y] = toPx(pin.lon, pin.lat);
        g.beginPath(); g.arc(x, y, 7, 0, 2 * Math.PI);
        g.lineWidth = 3; g.strokeStyle = "#ffffff"; g.stroke();
        g.lineWidth = 2; g.strokeStyle = "#a11d2b"; g.stroke();
      }
      if (states && view.scale < 256 * 64) labelStates(g);
    }

    function labelStates(g) {
      // Two-letter codes at each state's largest ring's box centre, only once states are big enough to hold them.
      g.font = "11px system-ui, sans-serif"; g.fillStyle = "#8a93a3"; g.textAlign = "center"; g.textBaseline = "middle";
      for (const f of states.features) {
        let best = null, area = 0;
        for (const poly of polygons(f.geometry)) {
          const r = poly[0]; let a = 0, x0 = 1e9, x1 = -1e9, y0 = 1e9, y1 = -1e9;
          for (const [lon, lat] of r) { x0 = Math.min(x0, lon); x1 = Math.max(x1, lon); y0 = Math.min(y0, lat); y1 = Math.max(y1, lat); }
          a = (x1 - x0) * (y1 - y0);
          if (a > area) { area = a; best = [(x0 + x1) / 2, (y0 + y1) / 2, x1 - x0]; }
        }
        if (!best) continue;
        const [x, y] = toPx(best[0], best[1]);
        const widthPx = (wx(best[2]) - wx(0)) * view.scale;
        if (widthPx > 40 && x > 0 && y > 0 && x < w && y < h) g.fillText(f.properties.code, x, y);
      }
    }

    function radiusPx() {
      // A cell spans 10^-digits degrees; draw each blob a little larger than its cell so neighbours blend.
      const cellPx = (10 ** -digits / 360) * view.scale;
      return Math.max(14, Math.min(60, cellPx * 1.6));
    }

    function paintHeat(g) {
      if (!cells.length) return;
      const hg = heat.getContext("2d");
      hg.setTransform(dpr, 0, 0, dpr, 0, 0);
      hg.clearRect(0, 0, w, h);
      const r = radiusPx();
      // Greyscale density first (alpha adds up where blobs overlap), then colour it from the ramp.
      const blob = document.createElement("canvas");
      blob.width = blob.height = Math.ceil(r * 2 * dpr);
      const bg = blob.getContext("2d"), br = (r * dpr);
      const grad = bg.createRadialGradient(br, br, 0, br, br, br);
      grad.addColorStop(0, "rgba(0,0,0,1)"); grad.addColorStop(1, "rgba(0,0,0,0)");
      bg.fillStyle = grad; bg.fillRect(0, 0, blob.width, blob.height);
      hg.setTransform(1, 0, 0, 1, 0, 0);
      // Sum cells into screen bins half a blob wide, so the shading shows density at the current zoom:
      // zoomed out, a city's many squares add up to one dark spot instead of every blob saturating.
      const bs = r / 2, bins = new Map();
      for (const [lat, lon, n] of cells) {
        const [x, y] = toPx(lon, lat);
        if (x < -r || y < -r || x > w + r || y > h + r) continue;
        const k = `${Math.floor(x / bs)},${Math.floor(y / bs)}`, b = bins.get(k);
        if (b) { b.n += n; b.x += x * n; b.y += y * n; } else bins.set(k, { n, x: x * n, y: y * n });
      }
      let top = 1;
      for (const b of bins.values()) top = Math.max(top, b.n);
      for (const b of bins.values()) {
        hg.globalAlpha = Math.max(0.15, Math.sqrt(b.n / top));
        hg.drawImage(blob, (b.x / b.n) * dpr - br, (b.y / b.n) * dpr - br);
      }
      hg.globalAlpha = 1;
      const img = hg.getImageData(0, 0, heat.width, heat.height), d = img.data;
      for (let i = 0; i < d.length; i += 4) {
        const a = d[i + 3];
        if (!a) continue;
        d[i] = LUT[a * 3]; d[i + 1] = LUT[a * 3 + 1]; d[i + 2] = LUT[a * 3 + 2];
        d[i + 3] = Math.min(235, a < 40 ? a * 2.75 : 70 + a);  // faint edges fade out, dense cores stay readable
      }
      hg.putImageData(img, 0, 0);
      g.setTransform(1, 0, 0, 1, 0, 0);
      g.drawImage(heat, 0, 0);
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
    }

    function zoomAt(px, py, factor) {
      const s = Math.min(MAX_SCALE, Math.max(MIN_SCALE, view.scale * factor));
      const ax = view.cx + (px - w / 2) / view.scale, ay = view.cy + (py - h / 2) / view.scale;
      view = { scale: s, cx: ax - (px - w / 2) / s, cy: ay - (py - h / 2) / s };
      draw();
    }

    function fitBounds(lat0, lon0, lat1, lon1) {
      const x0 = wx(lon0), x1 = wx(lon1), y0 = wy(lat1), y1 = wy(lat0);
      const spanX = Math.max(x1 - x0, 1e-5), spanY = Math.max(y1 - y0, 1e-5);
      const s = Math.min((w * 0.85) / spanX, (h * 0.85) / spanY, 256 * 2 ** 15);
      view = { scale: Math.max(MIN_SCALE, s), cx: (x0 + x1) / 2, cy: (y0 + y1) / 2 };
      draw();
    }

    function fit() {
      if (!cells.length) return fitBounds(US.lat0, US.lon0, US.lat1, US.lon1);
      let a = 90, b = 180, c = -90, d = -180;
      for (const [lat, lon] of cells) { a = Math.min(a, lat); c = Math.max(c, lat); b = Math.min(b, lon); d = Math.max(d, lon); }
      const pad = 10 ** -digits * 2;
      fitBounds(a - pad, b - pad, c + pad, d + pad);
    }

    // ---- pointer: drag to pan, wheel / double-click to zoom, hover for counts
    let drag = null;
    canvas.addEventListener("pointerdown", (e) => { drag = { x: e.clientX, y: e.clientY, cx: view.cx, cy: view.cy }; canvas.setPointerCapture(e.pointerId); tip.hidden = true; });
    canvas.addEventListener("pointerup", () => { drag = null; });
    canvas.addEventListener("pointercancel", () => { drag = null; });
    canvas.addEventListener("pointermove", (e) => {
      const rect = canvas.getBoundingClientRect(), px = e.clientX - rect.left, py = e.clientY - rect.top;
      if (drag) {
        view.cx = drag.cx - (e.clientX - drag.x) / view.scale;
        view.cy = drag.cy - (e.clientY - drag.y) / view.scale;
        return draw();
      }
      hover(px, py);
    });
    canvas.addEventListener("pointerleave", () => { tip.hidden = true; });
    canvas.addEventListener("wheel", (e) => {
      e.preventDefault();
      const rect = canvas.getBoundingClientRect();
      zoomAt(e.clientX - rect.left, e.clientY - rect.top, Math.exp(-e.deltaY * 0.0015));
    }, { passive: false });
    canvas.addEventListener("dblclick", (e) => {
      const rect = canvas.getBoundingClientRect();
      zoomAt(e.clientX - rect.left, e.clientY - rect.top, e.shiftKey ? 0.5 : 2);
    });

    function hover(px, py) {
      const r = Math.max(radiusPx(), 12);
      let best = null, bd = r * r;
      for (const c of cells) {
        const [x, y] = toPx(c[1], c[0]), dd = (x - px) ** 2 + (y - py) ** 2;
        if (dd < bd) { bd = dd; best = c; }
      }
      if (!best) { tip.hidden = true; return; }
      const [lat, lon, n] = best;
      tip.textContent = `${n.toLocaleString()} scan${n === 1 ? "" : "s"} near ${lat.toFixed(digits)}, ${lon.toFixed(digits)}`;
      tip.hidden = false;
      tip.style.left = `${Math.min(px + 14, w - tip.offsetWidth - 4)}px`;
      tip.style.top = `${Math.max(py - 30, 4)}px`;
    }

    new ResizeObserver(resize).observe(box);

    return {
      setStates(fc) { states = fc; draw(); },
      setCells(list, d) {
        cells = list || []; digits = d || 3;
        maxN = cells.reduce((m, c) => Math.max(m, c[2]), 1);
        draw();
      },
      maxCount: () => maxN,
      fit,
      zoom(f) { zoomAt(w / 2, h / 2, f); },
      focus(lat, lon) {
        pin = { lat, lon };
        view = { scale: 256 * 2 ** 15, cx: wx(lon), cy: wy(lat) };
        draw();
      },
      clearPin() { pin = null; draw(); },
      resize,
      viewCentre: () => [unLat(view.cy), unLon(view.cx)],
    };
  }

  return { create, RAMP };
})();

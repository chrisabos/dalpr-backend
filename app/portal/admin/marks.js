// Operator console: draw a box around every plate in a whole training photo. The server side is app/marks.py.
"use strict";

window.MarkPlates = (() => {
  const P = window.Portal;
  const { api, notify, fail } = P;
  const $ = (id) => document.getElementById(id);
  const HANDLE = 6;                 // CSS pixels: a shorter drag than this is a click
  const COLORS = { readable: "#ffd400", unreadable: "#ff9a3c", camera: "#4da3ff", missed: "#ff4d4d" };

  let item = null, img = null, url = null, busy = false, done = false;
  let boxes = [], selected = -1;    // {box: [x1, y1, x2, y2] as fractions, readable}
  let view = { scale: 1, x: 0, y: 0 };  // photo pixel (x, y) is at the canvas's top left; scale = canvas px per photo px
  let drag = null, moveMode = false;

  const canvas = () => $("mark-canvas");
  const fitScale = () => Math.min(canvas().width / img.naturalWidth, canvas().height / img.naturalHeight);

  function resize() {
    const c = canvas(), r = c.getBoundingClientRect(), d = window.devicePixelRatio || 1;
    if (!r.width) return;
    c.width = Math.round(r.width * d); c.height = Math.round(r.height * d);
    if (img) fit();
  }

  function clamp() {
    const c = canvas(), w = c.width / view.scale, h = c.height / view.scale;
    // Smaller than the canvas: centered. Larger: no further than its edges.
    const hold = (v, size, all) => (size >= all ? (all - size) / 2 : Math.min(Math.max(v, 0), all - size));
    view.x = hold(view.x, w, img.naturalWidth); view.y = hold(view.y, h, img.naturalHeight);
  }

  function fit() { view = { scale: fitScale(), x: 0, y: 0 }; clamp(); draw(); }

  function zoom(factor, cx, cy) {
    if (!img) return;
    const c = canvas();
    if (cx === undefined) { cx = c.width / 2; cy = c.height / 2; }
    const px = view.x + cx / view.scale, py = view.y + cy / view.scale;
    view.scale = Math.min(Math.max(view.scale * factor, fitScale()), 8);
    view.x = px - cx / view.scale; view.y = py - cy / view.scale;
    clamp(); draw();
  }

  function draw() {
    const c = canvas(), g = c.getContext("2d"), d = window.devicePixelRatio || 1;
    g.setTransform(1, 0, 0, 1, 0, 0);
    g.clearRect(0, 0, c.width, c.height);
    if (!img) return;
    g.imageSmoothingEnabled = view.scale < 2;
    g.setTransform(view.scale, 0, 0, view.scale, -view.x * view.scale, -view.y * view.scale);
    g.drawImage(img, 0, 0);
    g.setTransform(1, 0, 0, 1, 0, 0);
    const frame = (b, color, width, dash = [], grow = 0) => {
      const x = (b[0] * img.naturalWidth - view.x) * view.scale, y = (b[1] * img.naturalHeight - view.y) * view.scale;
      const w = (b[2] - b[0]) * img.naturalWidth * view.scale, h = (b[3] - b[1]) * img.naturalHeight * view.scale;
      const p = (width / 2 + grow) * d;   // the line goes around the plate, not over it
      g.setLineDash(dash.map((v) => v * d)); g.lineWidth = width * d; g.strokeStyle = color;
      g.strokeRect(x - p, y - p, w + 2 * p, h + 2 * p);
    };
    if (done && item.finds) for (const f of item.finds.boxes) frame(f.box, COLORS.camera, 2, [], 4);
    if (done && item.camera) for (const b of item.camera.missed) frame(b, COLORS.missed, 2, [], 4);
    boxes.forEach((b, i) => frame(b.box, b.readable ? COLORS.readable : COLORS.unreadable, i === selected ? 4 : 2, b.readable ? [] : [6, 4]));
    if (drag && drag.kind === "draw" && drag.box) frame(drag.box, COLORS.readable, 2);
  }

  function tools() {
    const s = boxes[selected];
    $("mark-count").textContent = boxes.length ? `${boxes.length} box${boxes.length === 1 ? "" : "es"}` : "No boxes yet";
    $("mark-save").disabled = !boxes.length;
    $("mark-none").disabled = boxes.length > 0;
    $("mark-remove").disabled = !s;
    $("mark-blur").disabled = !s;
    $("mark-blur").textContent = s && !s.readable ? "It can be read" : "Too small or blurred to read";
    $("mark-key").textContent = done ? "Yellow: your boxes. Orange dashes: unreadable. Blue: the camera found it. Red: the camera missed it."
      : "Yellow: a plate. Orange dashes: too small or blurred to read.";
    draw();
  }

  // ---- pointer

  const at = (e) => {
    const r = canvas().getBoundingClientRect(), k = canvas().width / r.width;
    return { cx: (e.clientX - r.left) * k, cy: (e.clientY - r.top) * k };
  };
  const toPhoto = ({ cx, cy }) => [Math.min(Math.max((view.x + cx / view.scale) / img.naturalWidth, 0), 1),
    Math.min(Math.max((view.y + cy / view.scale) / img.naturalHeight, 0), 1)];

  function down(e) {
    if (!img || drag) return;
    const p = at(e);
    canvas().setPointerCapture(e.pointerId);
    const move = moveMode || e.shiftKey || e.button !== 0;
    drag = { kind: move ? "move" : "draw", from: p, start: toPhoto(p), x: view.x, y: view.y, id: e.pointerId, box: null };
  }

  function moved(e) {
    if (!drag || e.pointerId !== drag.id) return;
    const p = at(e);
    if (drag.kind === "move") {
      view.x = drag.x - (p.cx - drag.from.cx) / view.scale; view.y = drag.y - (p.cy - drag.from.cy) / view.scale;
      clamp();
    } else {
      const far = Math.max(Math.abs(p.cx - drag.from.cx), Math.abs(p.cy - drag.from.cy)) >= HANDLE * (window.devicePixelRatio || 1);
      const [x, y] = toPhoto(p), [sx, sy] = drag.start;
      drag.box = far ? [Math.min(x, sx), Math.min(y, sy), Math.max(x, sx), Math.max(y, sy)] : null;
    }
    draw();
  }

  function up(e) {
    if (!drag || e.pointerId !== drag.id) return;
    const d = drag;
    drag = null;
    if (d.kind === "draw" && e.type !== "pointercancel") {
      if (d.box && d.box[2] > d.box[0] && d.box[3] > d.box[1]) {
        boxes.push({ box: d.box, readable: true });
        selected = boxes.length - 1;
      } else {   // a click: select the smallest box under it, with a little room around small ones
        const [x, y] = d.start, mx = 8 / view.scale / img.naturalWidth, my = 8 / view.scale / img.naturalHeight;
        const area = (b) => (b[2] - b[0]) * (b[3] - b[1]);
        selected = boxes.map((b, i) => i).filter((i) => {
          const b = boxes[i].box;
          return x >= b[0] - mx && x <= b[2] + mx && y >= b[1] - my && y <= b[3] + my;
        }).sort((a, b) => area(boxes[a].box) - area(boxes[b].box))[0] ?? -1;
      }
    }
    tools();
  }

  function key(e) {
    if (!item || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key === "Delete" || e.key === "Backspace") remove();
    else if (e.key === "Enter" && boxes.length) save(boxes);
    else if (e.key === "+" || e.key === "=") zoom(1.5);
    else if (e.key === "-") zoom(1 / 1.5);
    else if (e.key.startsWith("Arrow")) {
      const step = 0.2 * canvas().width / view.scale;
      view.x += { ArrowLeft: -step, ArrowRight: step }[e.key] || 0;
      view.y += { ArrowUp: -step, ArrowDown: step }[e.key] || 0;
      clamp(); draw();
    } else return;
    e.preventDefault();
  }

  function remove() {
    if (selected < 0) return;
    boxes.splice(selected, 1); selected = -1; tools();
  }

  function blur() {
    if (selected < 0) return;
    boxes[selected].readable = !boxes[selected].readable; tools();
  }

  // ---- photos

  const plates = (n) => `${n.toLocaleString()} plate${n === 1 ? "" : "s"}`;

  function summary(r) {
    $("mark-progress").textContent = r.total ? `${r.marked.toLocaleString()} marked, ${r.unmarked.toLocaleString()} to go.`
      : "Photos appear here once a camera with training photos turned on has uploaded some.";
    const c = r.camera;
    $("mark-score").hidden = !c.readable;
    if (c.readable) {
      $("mark-score").textContent = `The camera's plate finder found ${c.found.toLocaleString()} of ${plates(c.readable)} you marked as readable `
        + `(${Math.round((100 * c.found) / c.readable)}%), and marked ${c.false.toLocaleString()} thing${c.false === 1 ? "" : "s"} that ${c.false === 1 ? "isn't a plate" : "aren't plates"}.`;
    }
    $("mark-download").hidden = !r.marked;
  }

  async function load(after) {
    const r = await api("GET", `/v1/admin/training/marks?${new URLSearchParams({ marked: done, ...(after ? { after } : {}) })}`);
    summary(r);
    item = r.item; img = null; selected = -1;
    boxes = item && item.plates ? item.plates.map((p) => ({ box: p.box, readable: p.readable })) : [];
    $("mark-item").hidden = !item;
    if (url) { URL.revokeObjectURL(url); url = null; }
    if (!item) {
      if (r.total) $("mark-progress").textContent += done ? " No more marked photos." : after && r.unmarked ? " You skipped the rest. Open this tab again to see them." : "";
      return;
    }
    $("mark-save").textContent = done ? "Save changes and next" : "Save and next";
    $("mark-skip").textContent = done ? "Next" : "Skip";
    draw();
    url = URL.createObjectURL(await api("GET", item.image_url));
    const next = new Image();
    next.src = url;
    await next.decode();
    img = next;
    resize();
    tools();
  }

  // One step at a time, so a double press of Enter can't save these boxes to the next photo.
  async function step(act) {
    if (busy) return;
    busy = true;
    try { await act(); } catch (e) { fail(e); } finally { busy = false; }
  }

  const save = (list) => step(async () => {
    if (!item || !img) return;
    const r = await api("PUT", `/v1/admin/training/frames/${item.id}/plates`, { plates: list });
    const c = r.camera;
    $("mark-last").textContent = !c ? "Saved." : `Saved. In that photo the camera found ${c.found} of ${plates(c.readable)} you could read`
      + (c.false ? `, and ${c.false} thing${c.false === 1 ? "" : "s"} you didn't mark.` : ".");
    notify("");
    await load(item.id);
    canvas().focus({ preventScroll: true });
  });

  function start() {
    done = $("mark-filter").value === "done";
    $("mark-last").textContent = "";
    return step(() => load());
  }

  document.addEventListener("DOMContentLoaded", () => {
    const c = canvas();
    c.addEventListener("pointerdown", down);
    c.addEventListener("pointermove", moved);
    c.addEventListener("pointerup", up);
    c.addEventListener("pointercancel", up);
    c.addEventListener("contextmenu", (e) => e.preventDefault());
    c.addEventListener("wheel", (e) => { e.preventDefault(); const p = at(e); zoom(Math.exp(-e.deltaY * 0.0015), p.cx, p.cy); }, { passive: false });
    c.addEventListener("keydown", key);
    window.addEventListener("resize", () => { if (img) resize(); });
    $("mark-in").addEventListener("click", () => zoom(1.5));
    $("mark-out").addEventListener("click", () => zoom(1 / 1.5));
    $("mark-fit").addEventListener("click", () => img && fit());
    $("mark-move").addEventListener("click", () => {
      moveMode = !moveMode;
      $("mark-move").setAttribute("aria-pressed", String(moveMode));
      c.classList.toggle("moving", moveMode);
    });
    $("mark-save").addEventListener("click", () => save(boxes));
    $("mark-none").addEventListener("click", () => save([]));
    $("mark-blur").addEventListener("click", blur);
    $("mark-remove").addEventListener("click", remove);
    $("mark-skip").addEventListener("click", () => step(() => load(item.id)));
    $("mark-filter").addEventListener("change", start);
  });

  return { start };
})();

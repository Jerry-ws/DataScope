// Minimal dependency-free SVG charts: vertical/horizontal bars (optional error bars) and lines,
// with legend (>= 2 series), recessive grid, hover tooltips and a crosshair on lines.
(function () {
  const NS = "http://www.w3.org/2000/svg";
  const SERIES = ["var(--series-1)", "var(--series-2)", "var(--series-3)", "var(--series-4)"];
  const tip = () => document.getElementById("tooltip");

  function el(tag, attrs, parent) {
    const e = document.createElementNS(NS, tag);
    for (const k in attrs) e.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  }
  function fmt(v) {
    if (v == null || Number.isNaN(v)) return "–";
    const a = Math.abs(v);
    if (a >= 1e9) return (v / 1e9).toFixed(1) + "B";
    if (a >= 1e6) return (v / 1e6).toFixed(1) + "M";
    if (a >= 1e4) return (v / 1e3).toFixed(1) + "k";
    if (Number.isInteger(v)) return v.toLocaleString();
    return a >= 100 ? v.toFixed(0) : a >= 1 ? v.toFixed(2) : String(Number(v.toPrecision(3)));
  }
  function niceTicks(lo, hi, n = 5) {
    if (hi === lo) hi = lo + 1;
    const step0 = (hi - lo) / n, mag = Math.pow(10, Math.floor(Math.log10(step0)));
    const step = [1, 2, 2.5, 5, 10].map(m => m * mag).find(s => s >= step0);
    const out = [], end = Math.ceil(hi / step - 1e-9) * step;
    for (let v = Math.floor(lo / step + 1e-9) * step; v <= end + step * 1e-9; v += step) out.push(+v.toFixed(10));
    return out;
  }
  function showTip(evt, html) {
    const t = tip(); t.innerHTML = html; t.hidden = false;
    const x = Math.min(evt.clientX + 14, window.innerWidth - t.offsetWidth - 8);
    t.style.left = x + "px"; t.style.top = (evt.clientY + 14) + "px";
  }
  function hideTip() { tip().hidden = true; }

  function frame(container, spec, height) {
    container.innerHTML = "";
    const box = document.createElement("div"); box.className = "chartbox";
    if (spec.title) { const t = document.createElement("div"); t.className = "chart-title"; t.textContent = spec.title; box.appendChild(t); }
    if (spec.series.length > 1) {
      const lg = document.createElement("div"); lg.className = "legend";
      spec.series.forEach((s, i) => { lg.insertAdjacentHTML("beforeend", `<span><i style="background:${SERIES[i % 4]}"></i>${s.name}</span>`); });
      box.appendChild(lg);
    }
    container.appendChild(box);
    const W = Math.max((container.getBoundingClientRect().width || container.parentElement.getBoundingClientRect().width || 660) - 30, 320), H = height;
    const svg = el("svg", { width: W, height: H, viewBox: `0 0 ${W} ${H}` }, box);
    return { svg, W, H };
  }

  function bar(container, spec) {
    const horiz = !!spec.horizontal;
    const n = spec.x.length, S = spec.series.slice(0, 4);
    const H = horiz ? Math.max(120, n * 26 + 40) : 260;
    const { svg, W } = frame(container, spec, H);
    const vals = S.flatMap(s => s.values).concat((spec.error || []).flat()).filter(v => v != null);
    const lo = Math.min(0, ...vals), hi = Math.max(...vals);
    const ticks = niceTicks(lo, hi);
    const tmin = ticks[0], tmax = ticks[ticks.length - 1];
    if (horiz) {
      const L = Math.min(220, Math.max(...spec.x.map(s => s.length)) * 6.5 + 12), R = 16, T = 8, B = 24;
      const sx = v => L + (v - tmin) / (tmax - tmin) * (W - L - R);
      ticks.forEach(t => { el("line", { x1: sx(t), x2: sx(t), y1: T, y2: H - B, class: "gridline" }, svg); el("text", { x: sx(t), y: H - 8, "text-anchor": "middle" }, svg).textContent = fmt(t); });
      const band = (H - T - B) / n, bh = Math.min(18, band * 0.7 / S.length);
      spec.x.forEach((lab, i) => {
        el("text", { x: L - 8, y: T + band * i + band / 2 + 4, "text-anchor": "end" }, svg).textContent = lab;
        S.forEach((s, j) => {
          const v = s.values[i]; if (v == null) return;
          const y = T + band * i + (band - bh * S.length) / 2 + j * bh;
          const x0 = sx(Math.min(0, v)), w = Math.abs(sx(v) - sx(0));
          const r = el("rect", { x: x0, y: y + 1, width: Math.max(w, 1), height: bh - 2, rx: 4, fill: SERIES[j] }, svg);
          r.addEventListener("mousemove", e => showTip(e, `<b>${lab}</b><br>${s.name}: ${fmt(v)}` + (spec.error && spec.error[i] && spec.error[i][0] != null ? `<br>95% CI ${fmt(spec.error[i][0])} – ${fmt(spec.error[i][1])}` : "")));
          r.addEventListener("mouseleave", hideTip);
        });
        const e = spec.error && spec.error[i];
        if (e && e[0] != null) {
          const y = T + band * i + band / 2;
          el("line", { x1: sx(e[0]), x2: sx(e[1]), y1: y, y2: y, stroke: "var(--text-primary)", "stroke-width": 1.5 }, svg);
          [e[0], e[1]].forEach(v => el("line", { x1: sx(v), x2: sx(v), y1: y - 4, y2: y + 4, stroke: "var(--text-primary)", "stroke-width": 1.5 }, svg));
        }
      });
      el("line", { x1: sx(0), x2: sx(0), y1: T, y2: H - B, class: "axis" }, svg);
    } else {
      const L = 52, R = 10, T = 10, B = 34;
      const sy = v => T + (1 - (v - tmin) / (tmax - tmin)) * (H - T - B);
      ticks.forEach(t => { el("line", { x1: L, x2: W - R, y1: sy(t), y2: sy(t), class: "gridline" }, svg); el("text", { x: L - 6, y: sy(t) + 4, "text-anchor": "end" }, svg).textContent = fmt(t); });
      const band = (W - L - R) / n, bw = Math.min(40, band * 0.75 / S.length);
      const every = Math.ceil(n / Math.floor((W - L) / 46));
      spec.x.forEach((lab, i) => {
        if (i % every === 0) el("text", { x: L + band * i + band / 2, y: H - 14, "text-anchor": "middle" }, svg).textContent = String(lab).slice(0, Math.max(6, Math.floor(band / 6.5)));
        S.forEach((s, j) => {
          const v = s.values[i]; if (v == null) return;
          const x = L + band * i + (band - bw * S.length) / 2 + j * bw;
          const y0 = sy(Math.max(0, v)), h = Math.abs(sy(v) - sy(0));
          const r = el("rect", { x: x + 1, y: y0, width: bw - 2, height: Math.max(h, 1), rx: 4, fill: SERIES[j] }, svg);
          r.addEventListener("mousemove", e => showTip(e, `<b>${lab}</b><br>${s.name}: ${fmt(v)}`));
          r.addEventListener("mouseleave", hideTip);
        });
      });
      el("line", { x1: L, x2: W - R, y1: sy(0), y2: sy(0), class: "axis" }, svg);
      if (spec.x_label) el("text", { x: W - R, y: H - 1, "text-anchor": "end" }, svg).textContent = spec.x_label;
    }
  }

  function line(container, spec) {
    const H = 260, S = spec.series.slice(0, 4);
    const { svg, W } = frame(container, spec, H);
    const L = 56, R = 12, T = 10, B = 34, n = spec.x.length;
    const vals = S.flatMap(s => s.values).filter(v => v != null);
    const ticks = niceTicks(Math.min(...vals), Math.max(...vals));
    const tmin = ticks[0], tmax = ticks[ticks.length - 1];
    const sx = i => L + (n === 1 ? 0.5 : i / (n - 1)) * (W - L - R);
    const sy = v => T + (1 - (v - tmin) / (tmax - tmin)) * (H - T - B);
    ticks.forEach(t => { el("line", { x1: L, x2: W - R, y1: sy(t), y2: sy(t), class: "gridline" }, svg); el("text", { x: L - 6, y: sy(t) + 4, "text-anchor": "end" }, svg).textContent = fmt(t); });
    const every = Math.ceil(n / Math.floor((W - L) / 56));
    spec.x.forEach((lab, i) => { if (i % every === 0) el("text", { x: sx(i), y: H - 14, "text-anchor": "middle" }, svg).textContent = String(lab).slice(0, 10); });
    (spec.annotations || []).forEach(a => {
      const i = spec.x.indexOf(a.x); if (i < 0) return;
      el("line", { x1: sx(i), x2: sx(i), y1: T, y2: H - B, stroke: "var(--text-secondary)", "stroke-dasharray": "4 3" }, svg);
      el("text", { x: sx(i) + 4, y: T + 10 }, svg).textContent = a.label;
    });
    S.forEach((s, j) => {
      let d = "", pen = false;
      s.values.forEach((v, i) => { if (v == null) { pen = false; return; } d += (pen ? "L" : "M") + sx(i).toFixed(1) + "," + sy(v).toFixed(1); pen = true; });
      el("path", { d, fill: "none", stroke: SERIES[j], "stroke-width": 2, "stroke-linejoin": "round" }, svg);
    });
    // crosshair + tooltip
    const cross = el("line", { y1: T, y2: H - B, stroke: "var(--text-muted)", visibility: "hidden" }, svg);
    const dots = S.map((s, j) => el("circle", { r: 4, fill: SERIES[j], stroke: "var(--surface-1)", "stroke-width": 2, visibility: "hidden" }, svg));
    const hit = el("rect", { x: L, y: T, width: W - L - R, height: H - T - B, fill: "transparent" }, svg);
    hit.addEventListener("mousemove", e => {
      const rect = svg.getBoundingClientRect();
      const px = (e.clientX - rect.left) * (W / rect.width);
      const i = Math.max(0, Math.min(n - 1, Math.round((px - L) / (W - L - R) * (n - 1))));
      cross.setAttribute("x1", sx(i)); cross.setAttribute("x2", sx(i)); cross.setAttribute("visibility", "visible");
      S.forEach((s, j) => { const v = s.values[i]; if (v == null) { dots[j].setAttribute("visibility", "hidden"); return; } dots[j].setAttribute("cx", sx(i)); dots[j].setAttribute("cy", sy(v)); dots[j].setAttribute("visibility", "visible"); });
      showTip(e, `<b>${spec.x[i]}</b>` + S.map((s, j) => `<br><i style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${SERIES[j]}"></i> ${s.name}: ${fmt(s.values[i])}`).join(""));
    });
    hit.addEventListener("mouseleave", () => { cross.setAttribute("visibility", "hidden"); dots.forEach(d => d.setAttribute("visibility", "hidden")); hideTip(); });
  }

  window.Charts = {
    render(container, spec) {
      if (!spec || !spec.x || !spec.x.length) { container.innerHTML = ""; return; }
      const draw = () => (spec.type === "line" ? line : bar)(container, spec);
      draw();
      // redraw when the container is resized (layout settling, window resize, theme panels)
      if (container._ro) container._ro.disconnect();
      let lastW = container.getBoundingClientRect().width;
      container._ro = new ResizeObserver(() => {
        const w = container.getBoundingClientRect().width;
        if (Math.abs(w - lastW) > 8) { lastW = w; draw(); }
      });
      container._ro.observe(container);
    },
    fmt,
  };
})();

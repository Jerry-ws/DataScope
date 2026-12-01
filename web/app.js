// DataScope workspace front-end (no build step, no dependencies).
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = v => Charts.fmt(v);

async function api(path, opts = {}) {
  const r = await fetch(path, { headers: opts.body && !(opts.body instanceof FormData) ? { "Content-Type": "application/json" } : {}, ...opts });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || r.statusText);
  return data;
}
const post = (path, body) => api(path, { method: "POST", body: JSON.stringify(body || {}) });

function table(cols, rows, opts = {}) {
  if (!rows.length) return `<p class="muted">No rows.</p>`;
  const isNum = cols.map((_, i) => rows.every(r => r[i] == null || typeof r[i] === "number"));
  const cell = (v, i) => isNum[i] ? `<td class="num">${v == null ? "" : esc(typeof v === "number" && !Number.isInteger(v) ? v.toFixed(opts.dp ?? 4).replace(/\.?0+$/, "") : v.toLocaleString())}</td>` : `<td>${esc(v)}</td>`;
  return `<div class="tablewrap"><table><thead><tr>${cols.map(c => `<th>${esc(c)}</th>`).join("")}</tr></thead><tbody>${rows.map(r => `<tr>${r.map(cell).join("")}</tr>`).join("")}</tbody></table></div>`;
}
const recTable = (recs, cols) => recs.length ? table(cols || Object.keys(recs[0]), recs.map(r => (cols || Object.keys(recs[0])).map(c => r[c]))) : `<p class="muted">Nothing yet.</p>`;

// ------------------------------------------------------------------ navigation & theme
document.querySelectorAll("#nav a").forEach(a => a.onclick = () => show(a.dataset.page));
function show(page) {
  document.querySelectorAll("#nav a").forEach(a => a.classList.toggle("active", a.dataset.page === page));
  document.querySelectorAll(".page").forEach(p => p.hidden = p.id !== "page-" + page);
  location.hash = page;
  ({ sources: loadSources, pipelines: loadPipelines, cleaning: loadCleaning, sql: loadSql, analytics: loadAnalytics, performance: loadPerf, analyst: () => {} })[page]();
}
$("#theme").onclick = () => {
  const d = document.documentElement, next = d.dataset.theme === "dark" ? "light" : "dark";
  d.dataset.theme = next; localStorage.theme = next;
};
if (localStorage.theme) document.documentElement.dataset.theme = localStorage.theme;
else if (matchMedia("(prefers-color-scheme: dark)").matches) document.documentElement.dataset.theme = "dark";

// ------------------------------------------------------------------ overview
async function loadOverview() {
  const o = await api("/api/overview");
  $("#k-trips").textContent = o.trips ? o.trips.toLocaleString() : "0";
  $("#k-range").textContent = o.from ? `${o.from.slice(0, 10)} → ${o.to.slice(0, 10)}` : "no data";
  $("#k-rev").textContent = o.revenue ? "$" + fmt(o.revenue) : "–";
  $("#k-engine").textContent = o.engine;
  $("#k-llm").innerHTML = o.llm_available ? `<span class="pill good">● ${esc(o.model)}</span>` : `<span class="pill bad">● no API key</span>`;
  $("#datadir").textContent = o.data_dir + (o.synthetic ? " · synthetic" : "");
  return o;
}

// ------------------------------------------------------------------ jobs
async function runJob(title, path, body, onDone) {
  const box = $("#job-box"); box.hidden = false;
  let job;
  try { job = await post(path, body); } catch (e) { alert(e.message); return; }
  document.querySelectorAll(".page:not([hidden])").forEach(p => p.prepend(box));
  $("#job-title").textContent = title;
  const tick = async () => {
    job = await api("/api/jobs/" + job.id);
    $("#job-status").textContent = job.status; $("#job-status").className = "pill " + (job.status === "done" ? "good" : job.status === "failed" ? "bad" : "");
    $("#job-log").textContent = job.log.join("\n") + (job.error ? "\n" + job.error : "");
    $("#job-log").scrollTop = 1e9;
    if (job.status === "running") setTimeout(tick, 1000);
    else { loadOverview(); onDone && onDone(job); }
  };
  tick();
}

// ------------------------------------------------------------------ data sources
async function loadSources() {
  const cat = await api("/api/catalog");
  $("#catalog").innerHTML = table(["name", "type", "rows", "columns", "description"],
    cat.map(t => [t.name + (t.meta ? " ·meta" : ""), t.type, t.rows, t.columns.length, t.description]));
  const raw = await api("/api/raw-files");
  $("#rawfiles").innerHTML = table(["file", "MB"], raw.map(f => [f.name, f.mb]));
}
$("#btn-syn").onclick = () => runJob("Generate synthetic data", "/api/ingest/synthetic",
  { start: $("#syn-start").value, months: +$("#syn-months").value, rows: +$("#syn-rows").value }, loadSources);
$("#btn-nyc").onclick = () => {
  const months = $("#nyc-months").value.split(",").map(s => s.trim()).filter(Boolean);
  if (!confirm(`Download ${months.length} month(s) of NYC TLC yellow-taxi data (~50 MB each) and hourly weather?`)) return;
  runJob("Download NYC TLC data", "/api/ingest/nyc", { months }, loadSources);
};
$("#btn-upload").onclick = async () => {
  const f = $("#upload").files[0]; if (!f) return alert("choose a file");
  const fd = new FormData(); fd.append("file", f);
  try { const r = await api("/api/ingest/upload", { method: "POST", body: fd }); alert(`Registered ${r.name} (${r.rows.toLocaleString()} rows)`); loadSources(); }
  catch (e) { alert(e.message); }
};

// ------------------------------------------------------------------ pipelines
async function loadPipelines() {
  const s = await api("/api/pipeline/status");
  $("#pending").textContent = s.pending.length ? `${s.pending.length} new/changed raw file(s): ${s.pending.join(", ")}` : "Up to date - nothing to load.";
  $("#manifest").innerHTML = recTable(s.manifest, ["file_name", "rows_in", "rows_out", "status", "processed_at", "run_id"]);
  $("#dq").innerHTML = recTable(s.dq, ["file_name", "rule", "description", "action", "failed_rows", "pct"]);
  $("#lineage").innerHTML = recTable(s.lineage, ["event_at", "run_id", "step", "source", "target", "rows_in", "rows_out", "detail"]);
  $("#alerts").innerHTML = s.alerts.length ? recTable(s.alerts, ["raised_at", "file_name", "kind", "message"]) : `<p class="muted">No alerts.</p>`;
  $("#constraints").innerHTML = recTable(s.constraints, ["file_name", "constraint_name", "metric", "threshold", "status"]);
  $("#quarantine").innerHTML = recTable(s.quarantine, ["dq_reason", "rows"]);
  $("#metrics").innerHTML = s.metrics.length ? recTable(s.metrics) : "";
  $("#openlineage").textContent = s.openlineage_latest || "";
}
$("#btn-etl").onclick = () => runJob("Pipeline", "/api/pipeline/run", { force: false }, loadPipelines);
$("#btn-etl-force").onclick = () => runJob("Pipeline (reprocess all)", "/api/pipeline/run", { force: true }, loadPipelines);

// ------------------------------------------------------------------ generic data cleaning
let cleanState = null;
async function loadCleaning() {
  const ds = await api("/api/clean/datasets");
  $("#clean-existing").innerHTML = `<option value="">Choose an uploaded file…</option>` + ds.map(d => `<option>${esc(d.dataset)}</option>`).join("");
}
function renderClean(st) {
  cleanState = st;
  $("#clean-body").hidden = false;
  const p = st.profile;
  $("#clean-summary").textContent = `${st.dataset} · ${p.rows.toLocaleString()} rows · ${p.columns} columns · ${p.duplicate_rows} duplicate rows`;
  $("#clean-profile").innerHTML = table(["column", "type", "semantic", "missing %", "distinct", "min", "max", "outliers (IQR)", "top values"],
    p.profile.map(c => [c.name, c.duckdb_type, c.semantic_type, (c.missing_rate * 100).toFixed(1), c.distinct, c.min ?? "", c.max ?? "", c.outliers_iqr ?? "", c.top_values.slice(0, 3).map(t => `${t[0]} (${t[1]})`).join(", ")]));
  const opts = `<option value="">(none)</option>` + p.profile.map(c => `<option>${esc(c.name)}</option>`).join("");
  const tsel = $("#clean-target").value;
  $("#clean-target").innerHTML = opts; $("#clean-target").value = st.target || tsel || "";
  $("#clean-split").innerHTML = opts;
  $("#clean-rules").innerHTML = `<div class="tablewrap"><table><thead><tr><th>apply</th><th>rule</th><th>column</th><th>action</th><th>affected rows</th><th>why</th><th>examples</th></tr></thead><tbody>` +
    st.rules.map((r, i) => `<tr><td><input type="checkbox" data-i="${i}" class="rule-on" ${r.enabled ? "checked" : ""}></td>
      <td>${esc(r.kind)}</td><td>${esc(r.column ?? "(all)")}</td>
      <td>${r.kind === "missing" ? `<select data-i="${i}" class="rule-strategy">${r.params.options.map(o => `<option ${o === r.params.strategy ? "selected" : ""}>${o}</option>`).join("")}</select>` : esc(r.action)}</td>
      <td class="num">${r.affected_rows.toLocaleString()}</td><td style="white-space:normal;min-width:280px">${esc(r.reason)}</td>
      <td style="white-space:normal">${esc((r.examples || []).join(" | "))}</td></tr>`).join("") + `</tbody></table></div>`;
  document.querySelectorAll(".rule-on").forEach(el => el.onchange = () => { cleanState.rules[+el.dataset.i].enabled = el.checked; });
  document.querySelectorAll(".rule-strategy").forEach(el => el.onchange = () => {
    const r = cleanState.rules[+el.dataset.i]; r.params.strategy = el.value; r.enabled = el.value !== "keep";
    document.querySelector(`.rule-on[data-i="${el.dataset.i}"]`).checked = r.enabled;
  });
  loadCleanRuns();
}
async function loadCleanRuns() {
  if (!cleanState) return;
  const runs = await api(`/api/clean/${encodeURIComponent(cleanState.dataset)}/runs`);
  $("#clean-runs").innerHTML = runs.length ? table(["run", "created", "rows in", "rows out", "quarantined", "downloads"],
    runs.map(r => [r.run_id, r.created_at, r.rows_in, r.rows_out, r.quarantined, `dl:${r.run_id}`])) : `<p class="muted">No runs yet.</p>`;
  $("#clean-runs").querySelectorAll("td").forEach(td => { const m = td.textContent.match(/^dl:(.+)$/); if (m) td.innerHTML = dlLinks(m[1]); });
}
function dlLinks(run) {
  const base = `/api/clean/${encodeURIComponent(cleanState.dataset)}/runs/${run}/download/`;
  return ["parquet", "csv", "quarantine", "report"].map(k => `<a href="${base}${k}" class="tiny">${k}</a>`).join(" · ");
}
$("#btn-clean-upload").onclick = async () => {
  const f = $("#clean-file").files[0]; if (!f) return alert("choose a file");
  const fd = new FormData(); fd.append("file", f);
  $("#btn-clean-upload").disabled = true;
  try { renderClean(await api("/api/clean/upload", { method: "POST", body: fd })); loadCleaning(); }
  catch (e) { alert(e.message); }
  $("#btn-clean-upload").disabled = false;
};
$("#clean-existing").onchange = async e => {
  if (!e.target.value) return;
  try { renderClean(await post(`/api/clean/${encodeURIComponent(e.target.value)}/suggest`, {})); } catch (err) { alert(err.message); }
};
$("#clean-target").onchange = async e => {   // re-suggest so the target gets "drop rows without a label"
  if (!cleanState) return;
  const st = await post(`/api/clean/${encodeURIComponent(cleanState.dataset)}/suggest`, { target: e.target.value || null });
  st.target = e.target.value; renderClean(st);
};
$("#btn-clean-ml").onclick = async () => {
  const target = $("#clean-target").value; if (!target) return alert("choose a target column");
  $("#clean-ml").innerHTML = `<p class="muted spin">Checking</p>`;
  try {
    const r = await post(`/api/clean/${encodeURIComponent(cleanState.dataset)}/ml_checks`, { target, split_column: $("#clean-split").value || null });
    $("#clean-ml").innerHTML = `<p class="tiny muted">task: ${esc(r.task)} · rows checked ${r.rows_checked.toLocaleString()} · ${esc(r.note)}</p>` +
      (r.warnings.length ? table(["severity", "check", "column", "detail"], r.warnings.map(w => [w.severity, w.check, w.column, w.detail])) : `<p>No warnings.</p>`) +
      (r.class_shares ? `<p class="tiny">class shares: ${esc(JSON.stringify(r.class_shares))}</p>` : "") +
      `<details class="sqlblock"><summary>Association with target</summary>${table(["column", "pearson r", "normalised MI"], r.association_with_target.map(a => [a.column, a.pearson_r ?? "", a.nmi]))}</details>` +
      (r.drift ? `<details class="sqlblock" open><summary>Train/test drift</summary>${table(["column", "PSI", "KS"], r.drift.map(d => [d.column, d.psi, d.ks ?? ""]))}</details>` : "");
  } catch (e) { $("#clean-ml").innerHTML = `<div class="error">${esc(e.message)}</div>`; }
};
$("#btn-clean-apply").onclick = async () => {
  $("#btn-clean-apply").disabled = true; $("#clean-status").textContent = "running…";
  try {
    const r = await post(`/api/clean/${encodeURIComponent(cleanState.dataset)}/apply`, { rules: cleanState.rules });
    const applied = r.rules.filter(x => x.enabled);
    $("#clean-result").innerHTML = `<div class="statgrid">
        <div class="stat"><div class="l">rows in</div><div class="v">${r.rows_in.toLocaleString()}</div></div>
        <div class="stat"><div class="l">rows out</div><div class="v">${r.rows_out.toLocaleString()}</div></div>
        <div class="stat"><div class="l">quarantined</div><div class="v">${r.quarantined.toLocaleString()}</div></div>
        <div class="stat"><div class="l">columns</div><div class="v">${r.columns_in} → ${r.columns_out}</div></div></div>
      <p>Download: ${dlLinks(r.run_id)}</p><p class="muted tiny">${esc(r.undo)}</p>` +
      table(["rule", "column", "action", "rows changed / quarantined"], applied.map(x => [x.kind, x.column ?? "(all)", x.kind === "missing" ? x.params.strategy : x.action, x.applied_count ?? ""])) +
      `<details class="sqlblock"><summary>Before / after (missing rate by column)</summary>${table(["column", "before missing %", "after missing %", "before type", "after type"],
        r.before.columns.map(c => { const a = r.after.columns.find(x => x.name === c.name) || {}; return [c.name, (c.missing_rate * 100).toFixed(1), a.missing_rate == null ? "dropped" : (a.missing_rate * 100).toFixed(1), c.type, a.type ?? ""]; }))}</details>`;
    $("#clean-status").textContent = "done"; loadCleanRuns();
  } catch (e) { $("#clean-status").textContent = ""; alert(e.message); }
  $("#btn-clean-apply").disabled = false;
};

// ------------------------------------------------------------------ SQL studio
const SAMPLES = {
  "Hourly demand": "SELECT pickup_hour, count(*) AS trips, round(avg(fare_amount), 2) AS avg_fare\nFROM trips GROUP BY 1 ORDER BY 1;",
  "Top zones by revenue (CTE + window)": "WITH z AS (\n  SELECT pu_zone_id, sum(total_amount) AS revenue, count(*) AS trips\n  FROM trips GROUP BY 1\n)\nSELECT zones.borough, zones.zone, revenue, trips,\n       rank() OVER (PARTITION BY zones.borough ORDER BY revenue DESC) AS rank_in_borough\nFROM z JOIN zones ON zones.zone_id = z.pu_zone_id\nQUALIFY rank_in_borough <= 3\nORDER BY borough, rank_in_borough;",
  "Rain vs dry (join weather)": "SELECT w.is_rain, count(*) / count(DISTINCT w.ts) AS trips_per_hour,\n       avg(t.duration_min) AS avg_duration\nFROM trips t JOIN weather_hourly w ON w.ts = date_trunc('hour', t.pickup_at)\nGROUP BY 1;",
  "7-day rolling demand": "SELECT pickup_date, count(*) AS trips,\n       avg(count(*)) OVER (ORDER BY pickup_date ROWS 6 PRECEDING) AS rolling_7d\nFROM trips GROUP BY 1 ORDER BY 1;",
  "Partition pruning (check EXPLAIN)": "SELECT count(*), avg(fare_amount)\nFROM trips\nWHERE year = 2024 AND month = 2;",
  "Data quality summary": "SELECT rule, action, sum(failed_rows) AS failed, round(100.0 * sum(failed_rows) / sum(total_rows), 3) AS pct\nFROM dq_results GROUP BY ALL ORDER BY failed DESC;",
};
Object.keys(SAMPLES).forEach(k => $("#samples").insertAdjacentHTML("beforeend", `<option>${esc(k)}</option>`));
$("#samples").onchange = e => { if (SAMPLES[e.target.value]) $("#sql").value = SAMPLES[e.target.value]; e.target.value = ""; };
let lastResult = null;

async function loadSql() {
  const cat = await api("/api/catalog");
  $("#schema").innerHTML = cat.map(t => `<details ${t.name === "trips" ? "open" : ""}><summary>${esc(t.name)} <span class="muted">${t.rows == null ? "" : fmt(t.rows)}</span></summary>${t.columns.map(c => `<div class="col" data-col="${esc(c.name)}"><span>${esc(c.name)}</span><span>${esc(c.type)}</span></div>`).join("")}</details>`).join("");
  $("#schema").querySelectorAll(".col").forEach(c => c.onclick = () => insertAtCursor(c.dataset.col));
  loadHistory();
}
async function loadHistory() {
  const h = await api("/api/sql/history");
  $("#history").innerHTML = h.map(q => `<div class="hist" title="${esc(q.sql)}">${q.error ? "✗" : "✓"} ${esc(q.elapsed_ms)}ms · ${esc(q.sql.replace(/\s+/g, " "))}</div>`).join("");
  $("#history").querySelectorAll(".hist").forEach(d => d.onclick = () => { $("#sql").value = d.title; });
}
function insertAtCursor(text) {
  const ta = $("#sql"), s = ta.selectionStart;
  ta.value = ta.value.slice(0, s) + text + ta.value.slice(ta.selectionEnd); ta.focus(); ta.selectionStart = ta.selectionEnd = s + text.length;
}
function selectedSql() {
  const ta = $("#sql");
  return ta.selectionStart !== ta.selectionEnd ? ta.value.slice(ta.selectionStart, ta.selectionEnd) : ta.value;
}
async function runSql() {
  $("#sql-error").hidden = true; $("#sql-plan").hidden = true; $("#sql-chart").innerHTML = "";
  $("#btn-run").disabled = true; $("#sql-meta").textContent = "running…";
  try {
    const r = await post("/api/sql/run", { sql: selectedSql() });
    lastResult = r;
    $("#sql-meta").textContent = `${r.row_count.toLocaleString()} rows · ${r.elapsed_ms} ms${r.truncated ? ` · showing first ${r.rows.length}` : ""}`;
    $("#sql-result").innerHTML = table(r.columns, r.rows);
  } catch (e) { $("#sql-error").textContent = e.message; $("#sql-error").hidden = false; $("#sql-meta").textContent = ""; }
  $("#btn-run").disabled = false; loadHistory();
}
$("#btn-run").onclick = runSql;
$("#sql").addEventListener("keydown", e => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); runSql(); }
  if (e.key === "Tab") { e.preventDefault(); insertAtCursor("    "); }
});
$("#btn-explain").onclick = async () => {
  $("#sql-error").hidden = true;
  try {
    const r = await post("/api/sql/explain", { sql: selectedSql().trim().replace(/;$/, "") });
    $("#sql-plan").textContent = `EXPLAIN ANALYZE (${r.elapsed_ms} ms)\n\n${r.analyze}`; $("#sql-plan").hidden = false;
  } catch (e) { $("#sql-error").textContent = e.message; $("#sql-error").hidden = false; }
};
$("#btn-chart").onclick = () => {
  if (!lastResult || lastResult.columns.length < 2) return alert("run a query with an x column and numeric columns first");
  const r = lastResult, num = r.columns.map((_, i) => r.rows.every(x => x[i] == null || typeof x[i] === "number"));
  let series = r.columns.map((c, i) => ({ name: c, values: r.rows.map(x => x[i]) })).filter((_, i) => i > 0 && num[i]).slice(0, 3);
  // one y-axis only: keep further series only when they share the first series' scale
  const mag = s => Math.max(...s.values.map(v => Math.abs(v ?? 0))) || 1;
  series = series.filter((s, i) => i === 0 || (mag(s) / mag(series[0]) < 5 && mag(series[0]) / mag(s) < 5));
  if (!series.length) return alert("no numeric column to chart");
  const x = r.rows.map(row => String(row[0]));
  const isTime = /date|hour|ts|week|month|day/i.test(r.columns[0]);
  Charts.render($("#sql-chart"), { type: isTime && x.length > 12 ? "line" : "bar", title: series.map(s => s.name).join(", ") + " by " + r.columns[0], x, series, horizontal: !isTime && x.length > 12, x_label: r.columns[0] });
};

// ------------------------------------------------------------------ analytics
const ANALYSES = [["anomaly_zones", "Anomaly detection"], ["rain_effect", "Rain effect"], ["revenue_zones", "Revenue per hour"], ["structural_change", "Structural change"], ["congestion_pricing_did", "Congestion pricing DiD"], ["congestion_pricing_ddd", "Congestion pricing DDD"]];
function loadAnalytics() {
  if ($("#analysis-buttons").children.length) return;
  ANALYSES.forEach(([id, label]) => {
    const b = document.createElement("button"); b.className = "ghost"; b.textContent = label; b.onclick = () => runAnalysis(id, b);
    $("#analysis-buttons").appendChild(b);
  });
  const all = document.createElement("button"); all.textContent = "Run all";
  all.onclick = async () => { for (const [id] of ANALYSES) await runAnalysis(id); };
  $("#analysis-buttons").appendChild(all);
}
function statTiles(stats) {
  const tiles = [];
  for (const [k, v] of Object.entries(stats)) {
    if (v == null || typeof v === "object") continue;
    let val = typeof v === "number" ? (k.includes("p_value") ? (v < 0.001 ? "< 0.001" : v.toFixed(3)) : fmt(v)) : v;
    tiles.push(`<div class="stat"><div class="l">${esc(k.replace(/_/g, " "))}</div><div class="v">${esc(val)}</div></div>`);
  }
  for (const [k, v] of Object.entries(stats)) if (Array.isArray(v) && v.length === 2 && typeof v[0] === "number")
    tiles.push(`<div class="stat"><div class="l">${esc(k.replace(/_/g, " "))}</div><div class="v">[${fmt(v[0])}, ${fmt(v[1])}]</div></div>`);
  return `<div class="statgrid">${tiles.join("")}</div>`;
}
async function runAnalysis(id, btn) {
  let card = document.getElementById("an-" + id);
  if (!card) { card = document.createElement("div"); card.id = "an-" + id; card.className = "analysis"; $("#analyses").appendChild(card); }
  card.innerHTML = `<p class="muted spin">Running ${esc(id)}</p>`;
  try {
    const a = await post("/api/analyses/" + id);
    if (a.status === "unavailable") { card.innerHTML = `<h3>${esc(a.title)}</h3><div class="q">${esc(a.question)}</div><p class="muted">${esc(a.conclusion)}</p>`; return; }
    const src = a.data_source === "real" ? `<span class="pill good">real data</span>` : `<span class="pill bad">synthetic data · method validation only</span>`;
    const gt = a.ground_truth ? `<div class="gt"><span class="pill good">ground truth</span> ${Object.entries(a.ground_truth).map(([k, v]) => `${esc(k)}: <b>${esc(v)}</b>`).join(" · ")}</div>` : "";
    card.innerHTML = `<h3>${esc(a.title)} ${src}</h3><div class="q">${esc(a.question)}</div>
      <div class="grid2"><div>
        <div class="conclusion">${esc(a.conclusion)}</div>
        <ul>${a.findings.map(f => `<li>${esc(f)}</li>`).join("")}</ul>
        ${statTiles(a.stats)}${gt}
        ${(a.caveats || []).map(c => `<p class="muted tiny">⚠ ${esc(c)}</p>`).join("")}
        ${a.specifications ? `<details class="sqlblock"><summary>All specifications run (${a.specifications.length})</summary>${a.primary_specification ? `<p class="tiny">${esc(a.primary_specification)}</p>` : ""}${(() => { const sp = a.specifications; const keys = Object.keys(sp[0]).filter(k => k !== "primary"); return table(["primary", ...keys], sp.map(x => [x.primary ? "★" : "", ...keys.map(k => Array.isArray(x[k]) ? x[k].join(" – ") : x[k])])); })()}</details>` : ""}
        <details class="sqlblock"><summary>Method</summary><p>${esc(a.method)}</p></details>
        ${a.sql.map((s, i) => `<details class="sqlblock"><summary>SQL ${i + 1}</summary><pre>${esc(s)}</pre></details>`).join("")}
        <p class="muted tiny">computed in ${a.elapsed_s}s</p>
      </div><div class="chart-slot"></div></div>`;
    Charts.render(card.querySelector(".chart-slot"), a.chart);
  } catch (e) { card.innerHTML = `<div class="error">${esc(e.message)}</div>`; }
}

// ------------------------------------------------------------------ performance
async function loadPerf() {
  const b = await api("/api/bench");
  const A = b.A, B = b.B, C = b.C;
  if (A) {
    const m = A.machine;
    let html = `<div class="bench-section"><h2>Experiment A - engine performance</h2><p class="muted tiny">${m.cpu_count} logical CPUs · ${m.ram_gb} GB RAM · ${esc(m.platform)} · fresh process per cell · load and query timed separately (warm = median of ${A.repeats} runs after a cold run) · same thread budget for every engine · PostgreSQL memory is server-side (not measured)</p>`;
    const sizes = [...new Set(A.results.map(r => r.rows))];
    Object.entries(A.datasets || {}).forEach(([n, d]) => { html += `<p class="tiny ${d.replicated ? "error" : "muted"}">${Number(n).toLocaleString()} rows: ${esc(d.source)} data, ${d.replicated ? "REPLICATED x" + d.copies + " - " + esc(d.warning) : (d.distinct_rows || 0).toLocaleString() + " distinct rows"}</p>`; });
    html += `<p class="muted tiny">thread budget ${A.threads} · versions ${esc(JSON.stringify(m.versions || {}))}</p><div id="a-charts"></div>`;
    html += table(["query", "rows", "engine", "load s", "cold query s", "warm median s", "warm IQR", "peak RSS MB", "same result", "error"],
      A.results.map(r => [r.query, r.rows, r.engine, r.load_s ?? "–", r.cold_query_s ?? "–", r.warm_median_s ?? "–", r.warm_iqr_s ? r.warm_iqr_s.join(" – ") : "–", r.peak_rss_mb ?? "–", r.consistent == null ? "–" : r.consistent ? "✓" : "✗", r.error || ""]));
    html += `</div>`;
    $("#bench-a").innerHTML = html;
    const engines = [...new Set(A.results.map(r => r.engine))];
    sizes.sort((a, b) => b - a).forEach(n => {
      const div = document.createElement("div"); $("#a-charts").appendChild(div);
      const qs = Object.keys(A.queries);
      Charts.render(div, { type: "bar", title: `Warm query time (s, median) at ${n.toLocaleString()} rows`, x: qs.map(q => q.replace(/^Q\d_/, "")),
        series: engines.slice(0, 4).map(e => ({ name: e, values: qs.map(q => (A.results.find(r => r.rows === n && r.query === q && r.engine === e) || {}).warm_median_s ?? null) })) });

    });
  } else $("#bench-a").innerHTML = `<p class="muted">No Experiment A results yet.</p>`;
  if (B) {
    $("#bench-b").innerHTML = `<div class="bench-section"><h2>Experiment B - SQL optimisation (${B.rows.toLocaleString()} rows)</h2>` + B.sections.map((s, si) =>
      `<h3>${esc(s.id)} · ${esc(s.title)}</h3><p class="muted tiny">${esc(s.note || "")}${s.sizes_mb ? " · sizes: " + Object.entries(s.sizes_mb).map(([k, v]) => `${k} ${v} MB`).join(", ") : ""}</p>` +
      table(["query", "variant", "median ms", "row groups read", "files read", "data read", "consistent", "plan"],
        s.rows.map((r, ri) => [r.query, r.variant, r.median_ms, r.row_groups_scanned || "", r.files_scanned || "", r.data_read || "", r.consistent ?? "", r.plan ? `plan:${si}:${ri}` : ""])) ).join("") + `<pre id="b-plan" class="plan" hidden></pre></div>`;
    $("#bench-b").querySelectorAll("td").forEach(td => {
      const m = td.textContent.match(/^plan:(\d+):(\d+)$/); if (!m) return;
      td.innerHTML = `<a href="#" class="tiny">view</a>`;
      td.querySelector("a").onclick = e => { e.preventDefault(); const p = $("#b-plan"); p.textContent = B.sections[+m[1]].rows[+m[2]].plan; p.hidden = false; p.scrollIntoView({ block: "nearest" }); };
    });
  } else $("#bench-b").innerHTML = `<p class="muted">No Experiment B results yet.</p>`;
  if (C) {
    const cats = [...new Set(C.summary.map(r => r.category))].filter(c => c !== "ALL").concat(["ALL"]);
    const systems = [...new Set(C.summary.map(r => r.system))];
    const all = C.summary.filter(r => r.category === "ALL");
    const pct = v => (v * 100).toFixed(1) + "%";
    $("#bench-c").innerHTML = `<div class="bench-section"><h2>Experiment C - Text-to-SQL ablation</h2><p class="muted tiny">TS = test-suite accuracy over ${esc(C.variants.join(", "))}; EX = single-DB accuracy; ${C.repeats} runs per question; CI = cluster bootstrap over questions.</p>` +
      table(["model", "system", "TS", "95% CI", "EX", "EX−TS (lucky)", "VES", "stability", "latency s", "LLM calls", "SQL runs", "in tok", "out tok"],
        all.map(r => [r.model || "?", r.system, pct(r.ts_accuracy), `${pct(r.ts_ci95_cluster_bootstrap[0])} – ${pct(r.ts_ci95_cluster_bootstrap[1])}`, pct(r.ex_accuracy), pct(r.ex_minus_ts), r.ves, r.answer_stability, r.avg_latency_s, r.avg_llm_calls, r.avg_sql_executions, r.avg_input_tokens, r.avg_output_tokens])) + `<div id="c-chart"></div></div>`;
    Charts.render($("#c-chart"), { type: "bar", title: "Test-suite accuracy by system (%)", x: all.map(r => (C.models && C.models.length > 1 ? (r.model || "").replace(/^gemini-/, "") + " · " : "") + r.system),
      series: [{ name: "TS accuracy", values: all.map(r => +(r.ts_accuracy * 100).toFixed(1)) }],
      error: all.map(r => r.ts_ci95_cluster_bootstrap.map(x => +(x * 100).toFixed(1))) });
  } else $("#bench-c").innerHTML = `<p class="muted">No Experiment C results yet (needs a Claude API key; run <code>python -m datascope bench-c</code>).</p>`;
  const N = b.NAB;
  $("#bench-nab").innerHTML = N ? `<div class="bench-section"><h2>Anomaly detector on labelled data (NAB nyc_taxi)</h2>` +
    table(["FDR q", "recall", "windows found", "precision", "true events", "F1"], N.results.map(x => [x.fdr_q, x.recall, `${x.windows_detected}/${x.windows}`, x.precision, `${x.true_events}/${x.events}`, x.f1])) +
    `<p class="muted tiny">⚠ ${esc(N.caveat)}</p></div>` : `<p class="muted">No NAB validation yet (button above downloads the 0.3 MB NAB series).</p>`;
  const AN = b.ANALYST;
  $("#bench-analyst").innerHTML = AN ? `<div class="bench-section"><h2>AI Analyst - closed-form answers</h2><p>Accuracy ${pct(AN.accuracy)} (Wilson 95% CI ${pct(AN.accuracy_ci95_wilson[0])} – ${pct(AN.accuracy_ci95_wilson[1])}, ${AN.runs} runs) · mean grounded share ${AN.mean_grounded_share} · fully grounded ${AN.fully_grounded_reports}/${AN.runs}</p></div>` : `<p class="muted">No AI Analyst eval yet (<code>python -m datascope bench-analyst</code>, needs an API key).</p>`;
}
const benchBody = () => ({ rows: +$("#bench-rows").value, repeats: 3 });
$("#btn-bench-a").onclick = () => runJob("Experiment A", "/api/bench/A", benchBody(), loadPerf);
$("#btn-bench-b").onclick = () => runJob("Experiment B", "/api/bench/B", benchBody(), loadPerf);
$("#btn-bench-d").onclick = () => runJob("Experiment D", "/api/bench/D", benchBody(), loadPerf);
$("#btn-nab").onclick = () => { if (confirm("Download the NAB nyc_taxi series and labels from GitHub (~0.3 MB)?")) runJob("NAB validation", "/api/bench/NAB", benchBody(), loadPerf); };
$("#btn-report").onclick = async () => {
  const r = await api("/api/report.md");
  const blob = new Blob([r.markdown], { type: "text/markdown" });
  const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = "datascope-report.md"; a.click();
};

// ------------------------------------------------------------------ AI analyst
const chatHistory = [];
function md(text) {
  // tiny, safe markdown: escape first, then format
  let h = esc(text);
  h = h.replace(/```(?:\w+)?\n([\s\S]*?)```/g, (_, c) => `<pre>${c}</pre>`);
  h = h.replace(/((?:^\|.*\|\s*$\n?)+)/gm, block => {
    const lines = block.trim().split("\n").filter(l => !/^\|\s*:?-+/.test(l));
    return "<table>" + lines.map((l, i) => "<tr>" + l.replace(/^\||\|$/g, "").split("|").map(c => i ? `<td>${c.trim()}</td>` : `<th>${c.trim()}</th>`).join("") + "</tr>").join("") + "</table>";
  });
  h = h.replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>");
  h = h.replace(/^#{1,4} (.*)$/gm, "<h3>$1</h3>").replace(/^\s*[-*] (.*)$/gm, "<li>$1</li>");
  return h.replace(/\n\n/g, "<br><br>").replace(/(<\/li>)\n/g, "$1");
}
async function ask() {
  const q = $("#question").value.trim(); if (!q) return;
  $("#question").value = "";
  $("#chat").insertAdjacentHTML("beforeend", `<div class="msg user">${esc(q)}</div>`);
  const m = document.createElement("div"); m.className = "msg"; m.innerHTML = `<span class="muted spin">Analysing - exploring schema, running SQL</span>`;
  $("#chat").appendChild(m); m.scrollIntoView({ block: "end" });
  $("#btn-ask").disabled = true;
  try {
    const r = await post("/api/agent/ask", { question: q, context: chatHistory.slice(-6), use_rag: $("#use-rag").checked });
    chatHistory.push({ question: q, answer: r.answer });
    const steps = r.steps.filter(s => s.type === "tool" && s.tool !== "submit_answer");
    m.innerHTML = `<div class="answer">${md(r.answer || r.error || "(no answer)")}</div>
      ${r.error ? `<div class="error">${esc(r.error)}</div>` : ""}
      ${r.citations && r.citations.length ? `<p class="tiny muted">Sources consulted: ${r.citations.map(c => `<code>${esc(c)}</code>`).join(" ")}</p>` : ""}
      ${r.grounding && r.grounding.numbers_checked ? `<p class="tiny ${r.grounding.ungrounded.length ? "error" : "muted"}">Numeric grounding: ${r.grounding.grounded}/${r.grounding.numbers_checked} numbers in this answer appear in a tool result${r.grounding.ungrounded.length ? " · not found: " + esc(r.grounding.ungrounded.join(", ")) : ""}</p>` : ""}
      <div class="charts"></div>
      ${r.final_sql ? `<details class="sqlblock"><summary>Final SQL</summary><pre>${esc(r.final_sql)}</pre></details>` : ""}
      <div class="trace"><details><summary>${steps.length} tool calls · ${r.latency_s}s · ${r.usage.input_tokens.toLocaleString()} in / ${r.usage.output_tokens.toLocaleString()} out tokens</summary>
        ${steps.map((s, i) => `<details><summary>${i + 1}. ${esc(s.tool)} ${s.error ? "✗" : "✓"}</summary><pre>${esc(s.input.sql || JSON.stringify(s.input))}</pre>${s.error ? `<div class="error">${esc(s.error)}</div>` : ""}${s.result && s.result.columns ? table(s.result.columns, s.result.rows.slice(0, 10)) : s.result ? `<pre>${esc(JSON.stringify(s.result, null, 1))}</pre>` : ""}</details>`).join("")}
      </details></div>`;
    (r.charts || []).forEach(c => { const d = document.createElement("div"); m.querySelector(".charts").appendChild(d); Charts.render(d, c); });
  } catch (e) { m.innerHTML = `<div class="error">${esc(e.message)}</div>`; }
  $("#btn-ask").disabled = false;
}
$("#btn-ask").onclick = ask;
$("#question").addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); ask(); } });

// ------------------------------------------------------------------ boot
loadOverview().then(async () => {
  const page = location.hash.slice(1) || "sources";
  show(page);
  // ?demo=1 runs each page's default action (used for README screenshots)
  if (!new URLSearchParams(location.search).has("demo")) return;
  const wait = ms => new Promise(r => setTimeout(r, ms));
  await wait(800);
  if (page === "sql") { await runSql(); $("#btn-chart").click(); }
  if (page === "analytics") { for (const id of ["rain_effect", "congestion_pricing_ddd"]) await runAnalysis(id); }
  if (page === "cleaning") {
    const sel = $("#clean-existing"); await loadCleaning();
    if (sel.options.length > 1) { sel.value = sel.options[1].value; sel.dispatchEvent(new Event("change")); }
  }
});

"use strict";

const state = {
  sessionId: null,
  filename: "",
  inspection: null,
  selectedPurpose: "kpi_reporting",
  cleaning: null,
  cleanedOffset: 0,
  kpiBundle: null,
  goal: "Executive Performance Overview",
  userPrompt: "",
  kpis: [],
  primaryDateCol: "",
  breakdowns: [],
  slicers: [],
  themeId: "executive_amber",
  filters: {},
  tableOffset: 0,
  sortCol: null,
  sortDir: "desc",
};

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function fmtBytes(n) {
  if (n < 1024) return `${n} B`;
  if (n < 1048576) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1073741824) return `${(n / 1048576).toFixed(1)} MB`;
  return `${(n / 1073741824).toFixed(2)} GB`;
}

function fmtNum(val, fmtType = "number", sym = "$") {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
  const n = Number(val);
  const abs = Math.abs(n);
  if (fmtType === "percentage") return `${(n * 100).toFixed(1)}%`;
  if (fmtType === "integer") return Math.round(n).toLocaleString();
  if (fmtType === "currency") {
    if (abs >= 1e9) return `${n < 0 ? "-" : ""}${sym}${(abs / 1e9).toFixed(2)}B`;
    if (abs >= 1e6) return `${n < 0 ? "-" : ""}${sym}${(abs / 1e6).toFixed(2)}M`;
    if (abs >= 1e4) return `${n < 0 ? "-" : ""}${sym}${Math.round(abs).toLocaleString()}`;
    return `${n < 0 ? "-" : ""}${sym}${abs.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }
  if (abs >= 1e6) return `${(n / 1e6).toFixed(2)}M`;
  return n.toLocaleString(undefined, { maximumFractionDigits: 2 });
}

function toast(msg, isErr = false) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.toggle("error", isErr);
  el.classList.remove("hidden");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.add("hidden"), 3500);
}

let _progressTimer = null;
let _progressStart = 0;

function setLoading(on, msg = "Processing full dataset...", pct = 0, detail = "", rows = null) {
  const ov = $("loadingOverlay");
  if (on) {
    if (ov.classList.contains("hidden")) {
      _progressStart = performance.now();
      clearInterval(_progressTimer);
      _progressTimer = setInterval(() => {
        const secs = ((performance.now() - _progressStart) / 1000).toFixed(1);
        $("progressElapsed").textContent = `${secs}s elapsed`;
      }, 150);
    }
    ov.classList.remove("hidden");
    updateProgress(pct, msg, detail, rows);
  } else {
    clearInterval(_progressTimer);
    ov.classList.add("hidden");
  }
}

function updateProgress(pct, stage, detail = "", rows = null) {
  const p = Math.max(0, Math.min(100, Math.round(pct)));
  $("progressPct").textContent = `${p}%`;
  $("progressFill").style.width = `${p}%`;
  if (stage) $("loadingText").textContent = stage;
  if (detail !== null && detail !== undefined) $("progressDetail").textContent = detail;
  if (rows !== null && rows !== undefined) {
    $("progressRows").textContent = rows > 0 ? `${Number(rows).toLocaleString()} rows` : "—";
  }
}

function uploadFileWithProgress(file) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    const startTs = performance.now();
    xhr.open("POST", "/api/upload-raw", true);
    xhr.upload.onprogress = (ev) => {
      if (ev.lengthComputable) {
        const pct = (ev.loaded / ev.total) * 100;
        const secs = Math.max(0.1, (performance.now() - startTs) / 1000);
        const speed = fmtBytes(ev.loaded / secs) + "/s";
        updateProgress(pct, `Uploading ${file.name}`, `${fmtBytes(ev.loaded)} / ${fmtBytes(ev.total)} (${speed})`, 0);
      }
    };
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        try { resolve(JSON.parse(xhr.responseText)); } catch (e) { reject(e); }
      } else {
        let msg = `Upload failed (${xhr.status})`;
        try { msg = JSON.parse(xhr.responseText).detail || msg; } catch {}
        reject(new Error(msg));
      }
    };
    xhr.onerror = () => reject(new Error("Network error while uploading file."));
    const fd = new FormData();
    fd.append("file", file);
    xhr.send(fd);
  });
}

async function fetchNdjsonStream(url, bodyObj, onProgress) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(bodyObj),
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try { detail = (await res.json()).detail || detail; } catch {}
    throw new Error(detail);
  }
  const reader = res.body.getReader();
  const dec = new TextDecoder("utf-8");
  let buf = "";
  let finalData = null;

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    const lines = buf.split("\n");
    buf = lines.pop() || "";
    for (const ln of lines) {
      if (!ln.trim()) continue;
      const ev = JSON.parse(ln);
      if (ev.type === "progress" && onProgress) {
        onProgress(ev);
      } else if (ev.type === "result") {
        finalData = ev.data;
      } else if (ev.type === "error") {
        throw new Error(ev.detail || "Processing error.");
      }
    }
  }
  if (buf.trim()) {
    const ev = JSON.parse(buf);
    if (ev.type === "result") finalData = ev.data;
    else if (ev.type === "error") throw new Error(ev.detail || "Processing error.");
  }
  return finalData;
}

function goStep(n) {
  document.querySelectorAll(".step-panel").forEach((p, idx) => {
    p.classList.toggle("active", idx + 1 === n);
  });
  document.querySelectorAll("#stepper .step").forEach((btn) => {
    const sn = Number(btn.dataset.step);
    btn.classList.toggle("active", sn === n);
    btn.classList.toggle("done", sn < n);
    if (sn === 2 && state.inspection) btn.disabled = false;
    if (sn === 3 && state.cleaning) btn.disabled = false;
    if (sn === 4 && state.cleaning && state.kpis.length) btn.disabled = false;
  });
  window.scrollTo({ top: 0, behavior: "smooth" });
}

async function apiJson(url, opts = {}) {
  const res = await fetch(url, opts);
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try { const d = await res.json(); detail = d.detail || detail; } catch {}
    throw new Error(detail);
  }
  return res.json();
}

// --- STEP 1: UPLOAD & SAMPLES ---
async function loadSamples() {
  try {
    const data = await apiJson("/api/samples");
    const box = $("sampleList");
    if (!data.samples.length) { box.innerHTML = `<p class="muted small">No sample files found.</p>`; return; }
    box.innerHTML = data.samples.map((s) => `
      <div class="sample-item">
        <div class="btn-row" style="justify-content:space-between">
          <h4>${s.type === "xlsx" ? "📗" : "📄"} ${esc(s.filename)}</h4>
          <span class="type-pill">${esc(s.type.toUpperCase())} • ${fmtBytes(s.size_bytes)}</span>
        </div>
        <p class="muted small" style="margin:0">${esc(s.description)}</p>
        <div><button class="btn btn-secondary btn-sm" data-sample="${esc(s.filename)}">Inspect Sample File →</button></div>
      </div>
    `).join("");
    box.querySelectorAll("[data-sample]").forEach((btn) => {
      btn.addEventListener("click", () => handleLoadSample(btn.dataset.sample));
    });
  } catch (e) {
    console.error(e);
  }
}

async function handleLoadSample(filename) {
  setLoading(true, `Scanning 100% of ${filename}...`);
  try {
    const data = await apiJson("/api/load-sample", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ filename }),
    });
    state.sessionId = data.session_id;
    state.filename = data.filename;
    state.inspection = data.inspection;
    state.cleaning = null;
    $("reconciliationCard").classList.add("hidden");
    renderInspection();
    goStep(2);
    toast(`Scanned 100% of ${data.filename}`);
  } catch (e) {
    toast(e.message, true);
  } finally {
    setLoading(false);
  }
}

async function handleUploadFile(file) {
  if (!file) return;
  setLoading(true, `Uploading ${file.name}...`, 0, `0 B / ${fmtBytes(file.size)}`, 0);
  try {
    // Phase 1: True live byte upload % (0 -> 100%)
    const up = await uploadFileWithProgress(file);
    updateProgress(100, "Upload complete — starting full scan...", `${fmtBytes(up.size_bytes)} saved`, 0);

    // Phase 2: True live streaming scan % (0 -> 100%)
    const data = await fetchNdjsonStream(
      "/api/inspect-stream",
      { session_id: up.session_id },
      (ev) => updateProgress(ev.percent, ev.stage, ev.detail, ev.rows),
    );
    state.sessionId = data.session_id;
    state.filename = data.filename;
    state.inspection = data.inspection;
    state.cleaning = null;
    $("reconciliationCard").classList.add("hidden");
    renderInspection();
    goStep(2);
    toast(`100% scanned ${data.filename} (${data.inspection.data_row_count.toLocaleString()} rows)`);
  } catch (e) {
    toast(e.message, true);
  } finally {
    setLoading(false);
  }
}

// --- STEP 2: INSPECT & CLEAN ---
function renderInspection() {
  const ins = state.inspection;
  if (!ins) return;
  $("inspectFilename").textContent = state.filename;
  $("inspectMeta").textContent = `${ins.file_type.toUpperCase()} • ${fmtBytes(ins.file_size_bytes)} • Encoding: ${ins.encoding} • ${ins.delimiter_label} • Sheet: "${ins.active_sheet}"`;
  if ($("datasetBriefText")) {
    $("datasetBriefText").textContent = ins.dataset_summary || "File loaded and fully scanned. Review the findings below before cleaning.";
  }

  // Readiness ring
  const sc = ins.readiness_score;
  const col = sc >= 85 ? "#059669" : sc >= 65 ? "#d97706" : "#dc2626";
  $("scoreRing").style.background = `conic-gradient(${col} ${sc}%, #e2e8f0 ${sc}%)`;
  $("scoreVal").textContent = `${sc}`;

  $("inspectMetrics").innerHTML = [
    ["Data Rows Scanned", ins.data_row_count.toLocaleString(), false],
    ["Columns", ins.columns.length, false],
    ["Header Row", `Row ${ins.header_row + 1}`, ins.header_row > 0],
    ["Total/Summary Rows", ins.summary_row_count.toLocaleString(), ins.summary_row_count > 0],
    ["Exact Duplicates", ins.duplicate_row_count.toLocaleString(), ins.duplicate_row_count > 0],
    ["Merged Cells", `${ins.vertical_merge_count}v / ${ins.banner_merge_count}b`, ins.vertical_merge_count > 0],
    ["Formulas / Errors", `${ins.formula_cells} / ${ins.error_cell_count}`, ins.error_cell_count > 0 || ins.formula_missing_cache > 0],
  ].map(([lbl, val, warn]) => `
    <div class="metric-box ${warn ? "warn" : ""}">
      <div class="m-val">${esc(val)}</div>
      <div class="m-lbl">${esc(lbl)}</div>
    </div>
  `).join("");

  // Checklist
  $("handlingChecklist").innerHTML = ins.data_handling_checklist.map((item) => {
    const icon = item.status === "ok" ? "✅" : item.status === "adjusted" ? "🛠️" : "⚠️";
    return `<li><span>${icon}</span><div><strong>${esc(item.step)}</strong><div class="muted">${esc(item.detail)}</div></div></li>`;
  }).join("");

  // Issues
  $("issuesList").innerHTML = ins.issues.length
    ? ins.issues.map((it) => `
      <div class="issue-item ${it.severity}">
        <strong>${it.severity === "warning" ? "⚠️" : "ℹ️"} ${esc(it.title)}</strong>
        <div>${esc(it.detail)}</div>
        <div class="small" style="margin-top:3px;font-weight:600">${esc(it.action)}</div>
      </div>
    `).join("")
    : `<p class="muted small">No structural issues detected! Dataset is clean and ready.</p>`;

  // Sheet select
  const sw = $("sheetSelectWrap");
  if (ins.sheets.length > 1) {
    sw.classList.remove("hidden");
    $("sheetSelect").innerHTML = ins.sheets.map((s) =>
      `<option value="${esc(s.name)}" ${s.name === ins.active_sheet ? "selected" : ""}>${esc(s.name)}${s.hidden ? " (hidden)" : ""}</option>`
    ).join("");
  } else {
    sw.classList.add("hidden");
  }
  $("headerRowInput").value = ins.header_row + 1;
  $("headerReason").textContent = ins.header_reason;

  // Raw preview
  const maxC = Math.max(1, ...ins.raw_preview.map((r) => r.cells.length));
  let rawHtml = `<thead><tr><th>#</th>${Array.from({ length: maxC }, (_, i) => `<th>Col ${i + 1}</th>`).join("")}</tr></thead><tbody>`;
  ins.raw_preview.forEach((r) => {
    const cls = r.is_header ? "row-header" : r.is_banner ? "row-banner" : "";
    const tag = r.is_header ? " (HDR)" : r.is_banner ? " (SKIP)" : "";
    rawHtml += `<tr class="${cls}"><td>${r.row_number}${tag}</td>${Array.from({ length: maxC }, (_, i) => `<td>${esc(r.cells[i] || "")}</td>`).join("")}</tr>`;
  });
  rawHtml += "</tbody>";
  $("rawPreviewTable").innerHTML = rawHtml;

  // Purpose selector (render cards now, apply per-column defaults right after table renders)
  const profiles = ins.purpose_profiles || [];
  state.selectedPurpose = ins.recommended_purpose || "kpi_reporting";
  renderPurposeSelector(ins.recommended_purpose, ins.recommended_purpose_reason, profiles, false);

  // Per-column controls
  const types = ["currency", "percentage", "integer", "decimal", "date", "datetime", "boolean", "identifier", "category", "text"];
  const strats = [
    ["keep_null", "Keep Null"],
    ["fill_zero", "Fill 0"],
    ["fill_mean", "Fill Mean"],
    ["fill_median", "Fill Median"],
    ["fill_unknown", "Fill 'Unknown'"],
    ["drop_row", "Drop Row"],
  ];
  let colHtml = `<thead><tr>
    <th>Keep</th><th>Original Header</th><th>Clean Power BI Name</th><th>Type</th>
    <th>Missing Strategy</th><th>Fill Down</th><th>Nulls</th><th>Uniques</th><th>Quirks &amp; Samples</th>
  </tr></thead><tbody>`;
  ins.columns.forEach((c, idx) => {
    const recStrat = c.recommended_missing_strategy || "keep_null";
    const roleBadge = c.special_role ? `<span class="role-pill">${esc(c.special_role)}</span>` : "";
    const invBadge = c.invalid_total > 0 ? `<span class="inv-pill">${c.invalid_total.toLocaleString()} invalid</span>` : "";
    const recHint = c.null_count > 0 && c.missing_strategy_reason
      ? `<span class="rec-hint" title="${esc(c.missing_strategy_reason)}">💡 Rec: ${esc(recStrat.replace("_", " "))}</span>`
      : "";
    colHtml += `<tr data-col-idx="${idx}" data-orig-name="${esc(c.original_name)}">
      <td><input type="checkbox" class="col-inc" checked /></td>
      <td><strong>${esc(c.original_name)}</strong>${roleBadge}${invBadge}</td>
      <td><input type="text" class="col-name" value="${esc(c.suggested_name)}" style="min-width:130px" /></td>
      <td><select class="col-type">${types.map((t) => `<option value="${t}" ${t === c.detected_type ? "selected" : ""}>${t}</option>`).join("")}</select></td>
      <td><select class="col-miss">${strats.map(([v, l]) => `<option value="${v}" ${v === recStrat ? "selected" : ""}>${l}</option>`).join("")}</select>${recHint}</td>
      <td style="text-align:center"><input type="checkbox" class="col-ff" /></td>
      <td>${c.null_count.toLocaleString()} <span class="muted">(${c.null_pct}%)</span></td>
      <td>${c.unique_count.toLocaleString()}${c.unique_is_lower_bound ? "+" : ""}</td>
      <td style="white-space:normal;min-width:240px">
        ${c.quirks.map((q) => `<span class="quirk-pill">${esc(q)}</span>`).join("")}
        <div class="muted small" style="margin-top:2px">Samples: ${esc(c.sample_values.slice(0, 3).join(" | "))}</div>
      </td>
    </tr>`;
  });
  colHtml += "</tbody>";
  $("columnRulesTable").innerHTML = colHtml;
  const activeProfile = profiles.find((p) => p.id === state.selectedPurpose);
  if (activeProfile) applyPurposeDefaults(activeProfile);
}

async function handleReinspect() {
  if (!state.sessionId) return;
  const sheetName = state.inspection.sheets.length > 1 ? $("sheetSelect").value : null;
  const headerRow = Math.max(0, Number($("headerRowInput").value || 1) - 1);
  setLoading(true, "Re-scanning full dataset...", 0, "Opening file", 0);
  try {
    const data = await fetchNdjsonStream(
      "/api/inspect-stream",
      { session_id: state.sessionId, sheet_name: sheetName, header_row: headerRow },
      (ev) => updateProgress(ev.percent, ev.stage, ev.detail, ev.rows),
    );
    state.inspection = data.inspection;
    renderInspection();
    toast("Re-scan complete (100% verified).");
  } catch (e) {
    toast(e.message, true);
  } finally {
    setLoading(false);
  }
}

function renderPurposeSelector(recId, recReason, profiles, applyDefaults = false) {
  const grid = $("purposeGrid");
  if (!grid || !profiles.length) return;
  if ($("purposeRecReason") && recReason) {
    $("purposeRecReason").textContent = `Recommended: ${profiles.find((p) => p.id === recId)?.label || recId} — ${recReason}`;
  }
  grid.innerHTML = profiles.map((p) => `
    <div class="purpose-item ${state.selectedPurpose === p.id ? "selected" : ""}" data-pid="${esc(p.id)}">
      ${p.id === recId ? `<span class="p-rec">Best fit</span>` : ""}
      <div class="p-head"><span>${p.icon || "📊"}</span><span>${esc(p.label)}</span></div>
      <div class="muted small">${esc(p.desc)}</div>
    </div>
  `).join("");
  const active = profiles.find((p) => p.id === state.selectedPurpose) || profiles[0];
  if ($("purposeRuleNote") && active) {
    $("purposeRuleNote").innerHTML = `<strong>Careful-handling rule (${esc(active.label)}):</strong> ${esc(active.rule_note)}`;
  }
  if (applyDefaults && active && active.defaults) {
    applyPurposeDefaults(active);
  }
  grid.querySelectorAll(".purpose-item").forEach((el) => {
    el.addEventListener("click", () => {
      state.selectedPurpose = el.dataset.pid;
      const chosen = profiles.find((p) => p.id === state.selectedPurpose);
      renderPurposeSelector(recId, recReason, profiles, true);
      if (chosen) toast(`Adapted cleaning rules for: ${chosen.label}`);
    });
  });
}

function applyPurposeDefaults(profile) {
  const d = profile.defaults || {};
  if ($("optExcludeSummary")) $("optExcludeSummary").checked = !!d.exclude_summary_rows;
  if ($("optRemoveDupes")) $("optRemoveDupes").checked = !!d.remove_duplicates;
  if ($("optUnmerge")) $("optUnmerge").checked = !!d.unmerge_forward_fill;
  if ($("optTrim")) $("optTrim").checked = !!d.trim_whitespace;
  if ($("optNormalizeNulls")) $("optNormalizeNulls").checked = !!d.normalize_null_tokens;
  if ($("optStripCurrency")) $("optStripCurrency").checked = !!d.strip_currency_symbols;
  if ($("optInvalidContact") && d.invalid_contact_action) $("optInvalidContact").value = d.invalid_contact_action;

  // Adapt per-column missing-value defaults carefully (never imputing money for Financial Audit or contacts for CRM!)
  if (state.inspection && state.inspection.columns) {
    document.querySelectorAll("#columnRulesTable tbody tr").forEach((tr) => {
      const idx = Number(tr.dataset.colIdx);
      const col = state.inspection.columns[idx];
      if (!col) return;
      const sel = tr.querySelector(".col-miss");
      if (!sel) return;
      if (profile.id === "financial_audit" || profile.id === "time_series") {
        sel.value = "keep_null";
      } else if (col.special_role || col.detected_type === "identifier" || col.detected_type === "date" || col.detected_type === "datetime") {
        sel.value = "keep_null";
      } else if (profile.prefer_fill_unknown_cat && col.detected_type === "category" && col.null_count > 0) {
        sel.value = "fill_unknown";
      } else if (profile.prefer_impute_numeric && ["currency", "decimal", "integer"].includes(col.detected_type) && col.null_count > 0 && col.null_pct < 50) {
        sel.value = "fill_median";
      } else {
        sel.value = col.recommended_missing_strategy || "keep_null";
      }
    });
  }
}

function gatherCleaningConfig() {
  const ins = state.inspection;
  const rules = [];
  document.querySelectorAll("#columnRulesTable tbody tr").forEach((tr) => {
    rules.push({
      original_name: tr.dataset.origName,
      clean_name: tr.querySelector(".col-name").value.trim(),
      include: tr.querySelector(".col-inc").checked,
      target_type: tr.querySelector(".col-type").value,
      missing_strategy: tr.querySelector(".col-miss").value,
      forward_fill: tr.querySelector(".col-ff").checked,
    });
  });
  return {
    sheet_name: ins.sheets.length > 1 ? $("sheetSelect").value : ins.active_sheet,
    header_row: Math.max(0, Number($("headerRowInput").value || 1) - 1),
    purpose: state.selectedPurpose || "kpi_reporting",
    trim_whitespace: $("optTrim").checked,
    normalize_null_tokens: $("optNormalizeNulls").checked,
    remove_duplicates: $("optRemoveDupes").checked,
    exclude_summary_rows: $("optExcludeSummary").checked,
    unmerge_forward_fill: $("optUnmerge").checked,
    strip_currency_symbols: $("optStripCurrency").checked,
    invalid_contact_action: $("optInvalidContact") ? $("optInvalidContact").value : "keep_and_flag",
    column_rules: rules,
  };
}

async function handleRunClean() {
  if (!state.sessionId) return;
  const config = gatherCleaningConfig();
  setLoading(true, "Starting full dataset cleaning...", 0, "Preparing rules & SQLite", 0);
  try {
    const data = await fetchNdjsonStream(
      "/api/clean-stream",
      { session_id: state.sessionId, config },
      (ev) => updateProgress(ev.percent, ev.stage, ev.detail, ev.rows),
    );
    state.cleaning = data.cleaning;
    state.cleanedOffset = 0;
    state.kpiBundle = data.kpi_suggestions;
    initKpiDesignerState();
    renderReconciliation(data.sample);
    $("reconciliationCard").classList.remove("hidden");
    $("reconciliationCard").scrollIntoView({ behavior: "smooth", block: "start" });
    document.querySelector('#stepper .step[data-step="3"]').disabled = false;
    toast(`Cleaned & verified ${data.cleaning.rows_after.toLocaleString()} rows!`);
  } catch (e) {
    toast(e.message, true);
  } finally {
    setLoading(false);
  }
}

function renderReconciliation(sample) {
  const c = state.cleaning;
  const rec = c.reconciliation;
  if ($("cleaningBriefText")) {
    $("cleaningBriefText").textContent = c.cleaning_summary || "Cleaning complete. All rows reconciled.";
  }
  $("dlCleanedBtn").href = `/api/download/${state.sessionId}/cleaned`;
  $("exportCsvBtn").href = `/api/download/${state.sessionId}/cleaned`;
  const dlEx = $("dlExcludedBtn");
  if (rec.excluded_rows_saved) {
    dlEx.href = `/api/download/${state.sessionId}/excluded`;
    dlEx.textContent = `Download excluded_rows.csv (${rec.excluded_row_count})`;
    dlEx.classList.remove("hidden");
  } else {
    dlEx.classList.add("hidden");
  }

  const numRows = rec.numeric_checks.map((nc) => `
    <tr>
      <td><strong>${esc(nc.column)}</strong></td>
      <td>${nc.pre_imputation_sum.toLocaleString(undefined, { maximumFractionDigits: 4 })}</td>
      <td>${nc.cleaned_sum.toLocaleString(undefined, { maximumFractionDigits: 4 })}</td>
      <td style="color:${Math.abs(nc.difference) < 1e-6 ? "#059669" : "#d97706"};font-weight:700">${nc.difference === 0 ? "0 (exact)" : nc.difference.toLocaleString(undefined, { maximumFractionDigits: 4 })}</td>
    </tr>
  `).join("");

  $("reconciliationBody").innerHTML = `
    <div class="recon-grid">
      <div class="table-wrap">
        <table>
          <thead><tr><th>Row Reconciliation Step</th><th>Count</th></tr></thead>
          <tbody>
            <tr><td>Raw rows after header</td><td><strong>${rec.raw_rows_after_header.toLocaleString()}</strong></td></tr>
            <tr><td>Blank separator rows removed</td><td>−${rec.blank_rows_removed.toLocaleString()}</td></tr>
            <tr><td>Summary / Total rows excluded</td><td>−${rec.summary_rows_excluded.toLocaleString()}</td></tr>
            <tr><td>Exact duplicate rows excluded</td><td>−${rec.duplicate_rows_excluded.toLocaleString()}</td></tr>
            <tr><td>Rows dropped (missing required)</td><td>−${rec.missing_rows_excluded.toLocaleString()}</td></tr>
            <tr style="background:#ecfdf5"><td><strong>Cleaned rows kept (100% preserved)</strong></td><td><strong>${rec.cleaned_rows_kept.toLocaleString()} ${rec.row_balance_check ? "✅" : "⚠️"}</strong></td></tr>
          </tbody>
        </table>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Numeric Column</th><th>Pre-Impute Sum</th><th>Cleaned Sum</th><th>Diff</th></tr></thead>
          <tbody>${numRows || '<tr><td colspan="4" class="muted">No numeric columns.</td></tr>'}</tbody>
        </table>
      </div>
    </div>
  `;
  $("cleaningLogList").innerHTML = c.cleaning_log.map((l) => `<li>${esc(l)}</li>`).join("");
  renderCleanedSample(sample);
}

function renderCleanedSample(sample) {
  const cols = state.cleaning.columns;
  const end = Math.min(sample.total, sample.offset + sample.rows.length);
  $("cleanPageInfo").textContent = `Rows ${sample.offset + 1}–${end} of ${sample.total.toLocaleString()}`;
  $("cleanPrevPage").disabled = sample.offset === 0;
  $("cleanNextPage").disabled = end >= sample.total;
  let html = `<thead><tr>${cols.map((c) => `<th>${esc(c.name)} <span class="muted small">(${c.type})</span></th>`).join("")}</tr></thead><tbody>`;
  sample.rows.forEach((r) => {
    html += `<tr>${cols.map((c) => `<td>${r[c.name] === null || r[c.name] === undefined ? '<span class="muted">null</span>' : esc(r[c.name])}</td>`).join("")}</tr>`;
  });
  html += "</tbody>";
  $("cleanedSampleTable").innerHTML = html;
}

async function loadCleanedPage(newOffset) {
  const data = await apiJson(`/api/cleaned-rows/${state.sessionId}?offset=${Math.max(0, newOffset)}&limit=25`);
  state.cleanedOffset = data.offset;
  renderCleanedSample(data);
}

// --- STEP 3: KPI DESIGNER ---
function initKpiDesignerState() {
  const b = state.kpiBundle;
  state.kpis = JSON.parse(JSON.stringify(b.suggested_kpis));
  state.primaryDateCol = b.default_date_column || "";
  state.breakdowns = [...(b.default_breakdowns || [])];
  state.slicers = [...(b.default_slicers || [])];
  state.goal = "Executive Performance Overview";
  if (state.inspection && state.inspection.purpose_profiles) {
    const pp = state.inspection.purpose_profiles.find((p) => p.id === state.selectedPurpose);
    if (pp && pp.default_goal) state.goal = pp.default_goal;
  }
  state.themeId = "executive_amber";
  $("projectNameInput").value = `${state.filename.replace(/\.[^.]+$/, "").replace(/[_-]+/g, " ")} KPIs`.replace(/\b\w/g, (c) => c.toUpperCase());
  renderKpiDesigner();
}

function renderKpiDesigner() {
  const b = state.kpiBundle;
  const cols = state.cleaning.columns;
  $("kpiDomainMeta").textContent = `Detected domain: ${b.domain} • ${state.cleaning.rows_after.toLocaleString()} cleaned rows • ${cols.length} columns`;
  if ($("kpiGenBriefText")) {
    $("kpiGenBriefText").textContent = b.generation_summary || "KPIs generated and prioritized from your cleaned dataset.";
  }

  // Learned insights panel
  const insights = b.learned_insights || [];
  const cBadge = $("computeUsedBadge");
  if (cBadge) {
    const be = b.compute_backend === "gpu_cupy" ? "🎮 Computed on NVIDIA GPU (CUDA)" : "⚡ Computed on Multi-Core CPU + NumPy";
    cBadge.textContent = be;
  }
  const insCard = $("learnedInsightsCard");
  if (insights.length) {
    insCard.classList.remove("hidden");
    const icons = { driver: "🎯", target: "⚠️", trend: "📈", ratio: "🔗", alert: "🧪", cleanup: "🧹" };
    $("learnedInsightsGrid").innerHTML = insights.map((it) => `
      <div class="insight-item ${esc(it.kind || "")}">
        <strong>${icons[it.kind] || "💡"} ${esc(it.title)}</strong>
        <div class="muted">${esc(it.detail)}</div>
      </div>
    `).join("");
  } else {
    $("learnedInsightsGrid").innerHTML = `<div class="insight-item"><strong>Dataset profiled cleanly</strong><div class="muted">No unusual alerts or target gaps detected; KPIs are ranked by completeness and variation.</div></div>`;
  }
  const skipped = b.skipped_columns || [];
  const skRow = $("skippedColsRow");
  if (skipped.length) {
    skRow.classList.remove("hidden");
    skRow.innerHTML = `<strong>Auto-skipped non-informative columns:</strong> ` + skipped.map((s) => `${esc(s.column)} (${esc(s.reason)})`).join(" • ");
  } else {
    skRow.classList.add("hidden");
  }

  const q1 = b.questions.find((q) => q.id === "q_goal");
  if (q1) {
    $("q1Title").textContent = q1.title;
    $("q1Sub").textContent = q1.subtitle;
    $("goalCards").innerHTML = q1.options.map((o) => `
      <div class="goal-card ${state.goal === o.label ? "selected" : ""}" data-goal="${esc(o.label)}">
        <strong>${esc(o.label)}</strong>
        <span class="muted small">${esc(o.desc)}</span>
      </div>
    `).join("");
    $("goalCards").querySelectorAll(".goal-card").forEach((el) => {
      el.addEventListener("click", () => { state.goal = el.dataset.goal; renderKpiDesigner(); });
    });
  }

  // Date selector
  $("dateColSelect").innerHTML = `<option value="">(None — no time trend)</option>` +
    b.date_columns.map((d) => `<option value="${esc(d)}" ${d === state.primaryDateCol ? "selected" : ""}>${esc(d)}</option>`).join("");

  // KPI List
  const colNames = cols.map((c) => c.name);
  const targetOptions = ['<option value="">(None)</option>']
    .concat(b.numeric_columns.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`)).join("");

  $("kpiList").innerHTML = state.kpis.map((k, idx) => `
    <div class="kpi-editor-card ${k.enabled ? "" : "disabled"}" data-kidx="${idx}">
      <div class="kpi-editor-meta">
        ${k.priority ? `<span class="prio-pill ${esc(k.priority)}">${esc(k.priority)}</span>` : ""}
        ${k.learned_signal ? `<span class="signal-pill">${esc(k.learned_signal)}</span>` : ""}
        <span class="muted">${esc(k.why_suggested || k.description || "")}</span>
        ${k.importance_score !== undefined && k.importance_score !== null ? `<span class="score-mini">Score ${k.importance_score}/100</span>` : ""}
      </div>
      <div class="kpi-editor-item">
        <input type="checkbox" class="k-en" ${k.enabled ? "checked" : ""} title="Include KPI" style="width:18px;height:18px;margin-bottom:6px;accent-color:var(--primary)" />
        <label>KPI Title<input type="text" class="k-name" value="${esc(k.name)}" /></label>
        <label>Column<select class="k-col">${colNames.map((n) => `<option value="${esc(n)}" ${n === k.source_column ? "selected" : ""}>${esc(n)}</option>`).join("")}</select></label>
        <label>Agg<select class="k-agg">
          ${["SUM", "AVG", "COUNT", "DISTINCTCOUNT", "MIN", "MAX", "RATIO"].map((a) => `<option value="${a}" ${a === k.aggregation ? "selected" : ""}>${a}</option>`).join("")}
        </select></label>
        <label>Format<select class="k-fmt">
          ${[["currency", "Currency"], ["percentage", "Percent %"], ["integer", "Integer"], ["number", "Decimal"]].map(([v, l]) => `<option value="${v}" ${v === k.format_type ? "selected" : ""}>${l}</option>`).join("")}
        </select></label>
        <label>Target Col<select class="k-tcol">${targetOptions}</select></label>
        <label>Fixed Target<input type="number" step="any" class="k-tval" value="${k.target_value ?? ""}" placeholder="Optional" /></label>
        <label>Compare<select class="k-tc">
          ${[["none", "None"], ["mom", "MoM"], ["qoq", "QoQ"], ["yoy", "YoY"], ["prior_period", "Prior"]].map(([v, l]) => `<option value="${v}" ${v === k.time_comparison ? "selected" : ""}>${l}</option>`).join("")}
        </select></label>
        <button type="button" class="btn btn-ghost btn-sm k-del" title="Remove KPI">🗑</button>
      </div>
    </div>
  `).join("");

  // Set target col selected values & wire edits
  $("kpiList").querySelectorAll(".kpi-editor-card").forEach((el) => {
    const idx = Number(el.dataset.kidx);
    const k = state.kpis[idx];
    el.querySelector(".k-tcol").value = k.target_column || "";
    el.querySelector(".k-en").addEventListener("change", (e) => { k.enabled = e.target.checked; el.classList.toggle("disabled", !k.enabled); });
    el.querySelector(".k-name").addEventListener("input", (e) => { k.name = e.target.value; });
    el.querySelector(".k-col").addEventListener("change", (e) => { k.source_column = e.target.value; });
    el.querySelector(".k-agg").addEventListener("change", (e) => { k.aggregation = e.target.value; });
    el.querySelector(".k-fmt").addEventListener("change", (e) => { k.format_type = e.target.value; });
    el.querySelector(".k-tcol").addEventListener("change", (e) => { k.target_column = e.target.value || null; });
    el.querySelector(".k-tval").addEventListener("input", (e) => { k.target_value = e.target.value === "" ? null : Number(e.target.value); });
    el.querySelector(".k-tc").addEventListener("change", (e) => { k.time_comparison = e.target.value; });
    el.querySelector(".k-del").addEventListener("click", () => { state.kpis.splice(idx, 1); renderKpiDesigner(); });
  });

  // Breakdown & Slicer chips (with auto-learned driver tooltip/share!)
  const dims = b.dimension_columns;
  const rankMap = {};
  (b.driver_rankings || []).forEach((r) => { rankMap[r.column] = r; });
  $("breakdownChips").innerHTML = dims.length
    ? dims.map((d) => {
      const rm = rankMap[d];
      const hint = rm ? ` (${Math.round(rm.top_share * 100)}% top)` : "";
      const title = rm ? rm.reason : "";
      return `<button type="button" class="chip ${state.breakdowns.includes(d) ? "selected" : ""}" data-bdim="${esc(d)}" title="${esc(title)}">${esc(d)}${esc(hint)}</button>`;
    }).join("")
    : `<span class="muted small">No categorical columns detected.</span>`;
  $("breakdownChips").querySelectorAll(".chip").forEach((ch) => {
    ch.addEventListener("click", () => {
      const v = ch.dataset.bdim;
      if (state.breakdowns.includes(v)) state.breakdowns = state.breakdowns.filter((x) => x !== v);
      else state.breakdowns.push(v);
      ch.classList.toggle("selected");
    });
  });

  $("slicerChips").innerHTML = dims.length
    ? dims.map((d) => `<button type="button" class="chip ${state.slicers.includes(d) ? "selected" : ""}" data-sdim="${esc(d)}">${esc(d)}</button>`).join("")
    : `<span class="muted small">No categorical columns detected.</span>`;
  $("slicerChips").querySelectorAll(".chip").forEach((ch) => {
    ch.addEventListener("click", () => {
      const v = ch.dataset.sdim;
      if (state.slicers.includes(v)) state.slicers = state.slicers.filter((x) => x !== v);
      else state.slicers.push(v);
      ch.classList.toggle("selected");
    });
  });

  // Theme cards
  $("themeCards").innerHTML = b.themes.map((t) => `
    <div class="theme-card ${state.themeId === t.id ? "selected" : ""}" data-theme="${esc(t.id)}">
      <strong>${esc(t.name)}</strong>
      <div class="muted small">${esc(t.description)}</div>
      <div class="swatches">${t.palette.slice(0, 6).map((c) => `<span style="background:${c}"></span>`).join("")}</div>
    </div>
  `).join("");
  $("themeCards").querySelectorAll(".theme-card").forEach((card) => {
    card.addEventListener("click", () => { state.themeId = card.dataset.theme; renderKpiDesigner(); });
  });
}

async function handleApplyIntent() {
  const prompt = $("intentInput").value.trim();
  if (!prompt) return toast("Type what you want your KPIs to show first.", true);
  try {
    const res = await apiJson("/api/parse-intent", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: state.sessionId, prompt }),
    });
    state.userPrompt = prompt;
    if (res.matched_kpis && res.matched_kpis.length) {
      // Disable existing, prepend matched
      state.kpis.forEach((k) => { k.enabled = false; });
      state.kpis = [...res.matched_kpis, ...state.kpis];
    }
    if (res.breakdown_columns && res.breakdown_columns.length) {
      state.breakdowns = res.breakdown_columns;
      state.slicers = res.breakdown_columns;
    }
    if (res.primary_date_column) state.primaryDateCol = res.primary_date_column;
    if (res.time_grain) $("timeGrainSelect").value = res.time_grain;
    if (res.top_n) $("topNInput").value = res.top_n;

    renderKpiDesigner();
    const nb = $("intentNotes");
    nb.innerHTML = res.notes.map((n) => `<div>• ${esc(n)}</div>`).join("");
    nb.classList.remove("hidden");
    toast("Updated KPIs from your request!");
  } catch (e) {
    toast(e.message, true);
  }
}

function openCustomKpiModal() {
  const cols = state.cleaning.columns;
  const numCols = state.kpiBundle.numeric_columns;
  $("ckCol1").innerHTML = cols.map((c) => `<option value="${esc(c.name)}">${esc(c.name)} (${c.type})</option>`).join("");
  $("ckCol2").innerHTML = cols.map((c) => `<option value="${esc(c.name)}">${esc(c.name)} (${c.type})</option>`).join("");
  $("ckTargetCol").innerHTML = `<option value="">(None)</option>` + numCols.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("");
  $("ckName").value = "";
  $("ckTarget").value = "";
  $("customKpiModal").classList.remove("hidden");
}

function saveCustomKpi() {
  const name = $("ckName").value.trim() || "Custom KPI";
  const agg = $("ckAgg").value;
  state.kpis.unshift({
    id: `kpi_custom_${Math.random().toString(16).slice(2, 8)}`,
    name,
    description: `Custom ${agg} KPI`,
    source_column: $("ckCol1").value,
    secondary_column: agg === "RATIO" ? $("ckCol2").value : null,
    aggregation: agg,
    format_type: $("ckFmt").value,
    currency_symbol: "$",
    target_value: $("ckTarget").value === "" ? null : Number($("ckTarget").value),
    target_column: $("ckTargetCol").value || null,
    polarity: $("ckPol").value,
    time_comparison: state.primaryDateCol ? "mom" : "none",
    enabled: true,
    is_custom: true,
  });
  $("customKpiModal").classList.add("hidden");
  renderKpiDesigner();
  toast(`Added custom KPI "${name}"`);
}

function buildKpiConfigRequest() {
  return {
    session_id: state.sessionId,
    project_name: $("projectNameInput").value.trim() || "KPI Executive Dashboard",
    table_name: $("tableNameInput").value.trim() || "FactData",
    goal: state.goal,
    user_prompt: state.userPrompt,
    primary_date_column: $("dateColSelect").value || null,
    breakdown_columns: state.breakdowns,
    slicer_columns: state.slicers,
    time_grain: $("timeGrainSelect").value,
    theme_id: state.themeId,
    top_n: Number($("topNInput").value || 8),
    kpis: state.kpis,
    include_detail_page: $("includeDetailPage").checked,
    include_date_table: $("includeDateTable").checked,
  };
}

// --- STEP 4: LIVE DASHBOARD PREVIEW & EXPORT ---
async function refreshDashboardPreview(resetFilters = false) {
  if (resetFilters) { state.filters = {}; state.tableOffset = 0; }
  const cfg = buildKpiConfigRequest();
  setLoading(true, "Computing exact KPIs over 100% of cleaned rows...", 55, "Running SQLite aggregations", state.cleaning ? state.cleaning.rows_after : 0);
  try {
    const pv = await apiJson("/api/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        config: cfg,
        filters: state.filters,
        sort_col: state.sortCol,
        sort_dir: state.sortDir,
        table_offset: state.tableOffset,
        table_limit: 20,
      }),
    });
    renderDashboardPreview(pv);
    document.querySelector('#stepper .step[data-step="4"]').disabled = false;
    goStep(4);
  } catch (e) {
    toast(e.message, true);
  } finally {
    setLoading(false);
  }
}

function renderDashboardPreview(pv) {
  const t = pv.theme;
  const canvas = $("dashboardCanvas");
  canvas.style.background = t.bg;
  canvas.style.color = t.text;
  $("pbiHeader").style.background = t.header_bg;
  $("pbiHeader").style.color = t.header_fg;
  $("pbiTitle").textContent = pv.project_name;
  $("pbiSub").textContent = `${pv.goal}  •  Generated ${pv.generated_at}`;
  $("pbiRowBadge").textContent = pv.filtered_rows === pv.total_rows
    ? `${pv.total_rows.toLocaleString()} rows (100%)`
    : `Filtered: ${pv.filtered_rows.toLocaleString()} of ${pv.total_rows.toLocaleString()} rows`;

  // Slicers
  const sBox = $("pbiSlicers");
  const sKeys = Object.keys(pv.slicer_options || {});
  sBox.innerHTML = sKeys.map((sc) => {
    const cur = pv.active_filters[sc] || "__ALL__";
    return `<div class="slicer-box" style="background:${t.card_bg};color:${t.text}">
      <label>${esc(sc)}</label>
      <select data-slicer="${esc(sc)}">
        <option value="__ALL__" ${cur === "__ALL__" ? "selected" : ""}>All (${pv.slicer_options[sc].length})</option>
        ${pv.slicer_options[sc].map((o) => `<option value="${esc(o.value)}" ${cur === o.value ? "selected" : ""}>${esc(o.value)} (${o.count.toLocaleString()})</option>`).join("")}
      </select>
    </div>`;
  }).join("");
  sBox.querySelectorAll("[data-slicer]").forEach((sel) => {
    sel.addEventListener("change", () => {
      if (sel.value === "__ALL__") delete state.filters[sel.dataset.slicer];
      else state.filters[sel.dataset.slicer] = sel.value;
      state.tableOffset = 0;
      refreshDashboardPreview(false);
    });
  });

  // KPI Cards
  $("pbiKpiRow").innerHTML = pv.kpis.map((k) => {
    const pctFill = k.target_value ? Math.max(4, Math.min(100, (Number(k.value || 0) / Number(k.target_value)) * 100)) : 0;
    const barColor = k.status === "good" ? t.good : k.status === "bad" ? t.bad : k.status === "warn" ? t.neutral : t.palette[0];
    const badge = k.variance_pct !== null
      ? `<span class="kpi-pill ${k.status}">${k.variance_pct >= 0 ? "+" : ""}${(k.variance_pct * 100).toFixed(1)}% vs tgt</span>`
      : k.period_delta_pct !== null
      ? `<span class="kpi-pill ${k.status}">${k.period_delta_pct >= 0 ? "▲" : "▼"} ${Math.abs(k.period_delta_pct * 100).toFixed(1)}%</span>`
      : "";
    return `<div class="pbi-kpi-card" style="background:${t.card_bg};color:${t.text};border-top:4px solid ${barColor}">
      <div class="kpi-title">${esc(k.name)}</div>
      <div class="kpi-value">${fmtNum(k.value, k.format_type, k.currency_symbol)}</div>
      <div class="kpi-meta">
        <span style="opacity:0.7">${k.target_value !== null ? `Tgt: ${fmtNum(k.target_value, k.format_type, k.currency_symbol)}` : (k.period_label || k.aggregation)}</span>
        ${badge}
      </div>
      ${k.target_value ? `<div class="kpi-bar"><div class="kpi-bar-fill" style="width:${pctFill}%;background:${barColor}"></div></div>` : ""}
    </div>`;
  }).join("");

  // Style visual cards
  document.querySelectorAll(".pbi-visual").forEach((v) => { v.style.background = t.card_bg; v.style.color = t.text; });

  // Live Auto-Generated Executive Insights
  const insPanel = $("pbiInsightsPanel");
  const ins = pv.insights;
  if (insPanel && ins) {
    insPanel.style.background = t.card_bg;
    insPanel.style.color = t.text;
    $("pbiInsightsSummary").textContent = ins.summary || "";
    const icons = { good: "✅", bad: "🚨", warn: "⚠️", driver: "🎯", info: "💡" };
    $("pbiInsightsCards").innerHTML = (ins.cards || []).map((c) => `
      <div class="pbi-ins-card ${esc(c.kind || "info")}">
        <strong>${icons[c.kind] || "💡"} ${esc(c.title)}</strong>
        <div style="opacity:0.82">${esc(c.detail)}</div>
      </div>
    `).join("");
    const acts = ins.actions || [];
    $("pbiInsightsActions").innerHTML = acts.length
      ? `<strong style="opacity:0.75">Recommended next steps:</strong>` + acts.map((a) => `<span class="action-pill">→ ${esc(a)}</span>`).join("")
      : "";
  }

  // Trend SVG Line Chart
  const pk = pv.primary_kpi;
  if (pv.trend_series && pv.trend_series.length) {
    $("trendTitle").textContent = `${pk.name} Trend (${pv.time_grain})`;
    $("trendChart").innerHTML = renderLineSvg(pv.trend_series, t, pk.format_type, pk.currency_symbol);
  } else {
    $("trendTitle").textContent = "Time Trend (No Date Column Selected)";
    $("trendChart").innerHTML = `<p class="muted small">Select a date column in Step 3 to view time trends.</p>`;
  }

  // Breakdown Bar SVG
  const b0 = pv.breakdowns && pv.breakdowns[0];
  if (b0 && b0.items.length) {
    $("barTitle").textContent = `${b0.kpi_name} by ${b0.column}`;
    $("barChart").innerHTML = renderBarSvg(b0.items, t, b0.format_type, b0.currency_symbol);
  } else {
    $("barTitle").textContent = "Category Breakdown";
    $("barChart").innerHTML = `<p class="muted small">Pick a breakdown dimension in Step 3.</p>`;
  }

  // Donut SVG
  const b1 = (pv.breakdowns && pv.breakdowns[1]) || b0;
  if (b1 && b1.items.length) {
    $("donutTitle").textContent = `Share by ${b1.column}`;
    $("donutChart").innerHTML = renderDonutSvg(b1.items, t, b1.format_type, b1.currency_symbol);
  } else {
    $("donutTitle").textContent = "Share Distribution";
    $("donutChart").innerHTML = `<p class="muted small">No dimension selected.</p>`;
  }

  // Detail Table
  const tb = pv.table;
  const end = Math.min(tb.total, tb.offset + tb.rows.length);
  $("tblPageInfo").textContent = `${tb.offset + 1}–${end} / ${tb.total.toLocaleString()}`;
  $("tblPrevBtn").disabled = tb.offset === 0;
  $("tblNextBtn").disabled = end >= tb.total;
  let thtml = `<thead><tr>${tb.columns.map((c) =>
    `<th data-sort="${esc(c.name)}" style="cursor:pointer">${esc(c.name)}${state.sortCol === c.name ? (state.sortDir === "asc" ? " ▲" : " ▼") : ""}</th>`
  ).join("")}</tr></thead><tbody>`;
  tb.rows.forEach((r) => {
    thtml += `<tr>${tb.columns.map((c) => {
      const v = r[c.name];
      if (v === null || v === undefined) return `<td class="muted">—</td>`;
      if (c.type === "currency" || c.type === "percentage") return `<td>${fmtNum(v, c.type, c.currency_symbol)}</td>`;
      return `<td>${esc(v)}</td>`;
    }).join("")}</tr>`;
  });
  thtml += "</tbody>";
  $("previewDetailTable").innerHTML = thtml;
  $("previewDetailTable").querySelectorAll("th[data-sort]").forEach((th) => {
    th.addEventListener("click", () => {
      const col = th.dataset.sort;
      if (state.sortCol === col) state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
      else { state.sortCol = col; state.sortDir = "desc"; }
      refreshDashboardPreview(false);
    });
  });
}

function renderLineSvg(series, theme, fmtType, sym) {
  const W = 580, H = 220, padL = 62, padR = 16, padT = 18, padB = 34;
  const vals = series.map((d) => Number(d.value || 0));
  const tgts = series.filter((d) => d.target !== null && d.target !== undefined).map((d) => Number(d.target));
  const maxV = Math.max(1, ...vals, ...tgts) * 1.1;
  const iw = W - padL - padR, ih = H - padT - padB;
  const x = (i) => padL + (series.length === 1 ? iw / 2 : (i / (series.length - 1)) * iw);
  const y = (v) => padT + ih - (v / maxV) * ih;

  const linePts = series.map((d, i) => `${x(i).toFixed(1)},${y(d.value).toFixed(1)}`).join(" ");
  const areaPts = `${x(0).toFixed(1)},${(padT + ih).toFixed(1)} ${linePts} ${x(series.length - 1).toFixed(1)},${(padT + ih).toFixed(1)}`;
  const targetLine = tgts.length === series.length
    ? `<polyline fill="none" stroke="${theme.neutral}" stroke-width="2" stroke-dasharray="5,4" points="${series.map((d, i) => `${x(i).toFixed(1)},${y(d.target).toFixed(1)}`).join(" ")}" />`
    : "";

  const gridLines = [0, 0.25, 0.5, 0.75, 1].map((f) => {
    const gy = padT + ih * (1 - f);
    return `<line x1="${padL}" x2="${W - padR}" y1="${gy}" y2="${gy}" stroke="#94a3b8" stroke-opacity="0.22" />
      <text x="${padL - 8}" y="${gy + 4}" text-anchor="end" font-size="10" fill="${theme.muted}">${fmtNum(maxV * f, fmtType, sym)}</text>`;
  }).join("");

  const step = Math.max(1, Math.ceil(series.length / 7));
  const labels = series.map((d, i) => (i % step === 0 || i === series.length - 1)
    ? `<text x="${x(i)}" y="${H - 10}" text-anchor="middle" font-size="10" fill="${theme.muted}">${esc(d.period)}</text>` : "").join("");

  const dots = series.length <= 24 ? series.map((d, i) =>
    `<circle cx="${x(i)}" cy="${y(d.value)}" r="3.5" fill="${theme.palette[0]}"><title>${esc(d.period)}: ${fmtNum(d.value, fmtType, sym)}</title></circle>`
  ).join("") : "";

  return `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block">
    ${gridLines}
    <polygon points="${areaPts}" fill="${theme.palette[0]}" fill-opacity="0.14" />
    <polyline fill="none" stroke="${theme.palette[0]}" stroke-width="2.5" points="${linePts}" />
    ${targetLine}${dots}${labels}
  </svg>`;
}

function renderBarSvg(items, theme, fmtType, sym) {
  const maxV = Math.max(1, ...items.map((d) => d.value));
  return `<div style="display:flex;flex-direction:column;gap:8px;max-height:230px;overflow-y:auto">
    ${items.map((it, i) => {
      const pct = (it.value / maxV) * 100;
      return `<div style="font-size:12px">
        <div style="display:flex;justify-content:space-between;margin-bottom:2px">
          <span style="font-weight:600;max-width:65%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(it.label)}</span>
          <span style="color:${theme.muted}">${fmtNum(it.value, fmtType, sym)}</span>
        </div>
        <div style="height:10px;background:rgba(148,163,184,0.2);border-radius:999px;overflow:hidden">
          <div style="height:100%;width:${pct.toFixed(1)}%;background:${theme.palette[i % theme.palette.length]};border-radius:999px"></div>
        </div>
      </div>`;
    }).join("")}
  </div>`;
}

function renderDonutSvg(items, theme, fmtType, sym) {
  const top = items.slice(0, 6);
  const total = top.reduce((s, d) => s + Math.max(0, d.value), 0) || 1;
  const r = 56, cx = 75, cy = 75, circ = 2 * Math.PI * r;
  let offset = 0;
  const slices = top.map((it, i) => {
    const frac = Math.max(0, it.value) / total;
    const len = frac * circ;
    const seg = `<circle r="${r}" cx="${cx}" cy="${cy}" fill="none" stroke="${theme.palette[i % theme.palette.length]}" stroke-width="24"
      stroke-dasharray="${len.toFixed(2)} ${circ.toFixed(2)}" stroke-dashoffset="${(-offset).toFixed(2)}" transform="rotate(-90 ${cx} ${cy})">
      <title>${esc(it.label)}: ${fmtNum(it.value, fmtType, sym)} (${(frac * 100).toFixed(1)}%)</title></circle>`;
    offset += len;
    return seg;
  }).join("");

  const legend = top.map((it, i) => `
    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;font-size:11.5px">
      <span style="display:flex;align-items:center;gap:6px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">
        <i style="width:9px;height:9px;border-radius:2px;background:${theme.palette[i % theme.palette.length]};display:inline-block;flex-shrink:0"></i>${esc(it.label)}
      </span>
      <strong>${((it.value / total) * 100).toFixed(1)}%</strong>
    </div>
  `).join("");

  return `<div style="display:flex;align-items:center;gap:14px;flex-wrap:wrap">
    <svg viewBox="0 0 150 150" style="width:140px;height:140px;flex-shrink:0">${slices}
      <text x="${cx}" y="${cy + 4}" text-anchor="middle" font-size="11" font-weight="700" fill="${theme.text}">${fmtNum(total, fmtType, sym)}</text>
    </svg>
    <div style="flex:1;min-width:120px;display:flex;flex-direction:column;gap:5px">${legend}</div>
  </div>`;
}

async function handleExportPbip() {
  const cfg = buildKpiConfigRequest();
  setLoading(true, "Building Power BI Project (.pbip ZIP)...", 65, "Generating PBIR, TMDL, DAX & streaming CSV", state.cleaning ? state.cleaning.rows_after : 0);
  try {
    const res = await fetch("/api/export-pbip", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(cfg),
    });
    if (!res.ok) {
      let msg = `Export failed (${res.status})`;
      try { msg = (await res.json()).detail || msg; } catch {}
      if (res.status === 402) {
        openLicenseModal("activate", msg);
        return;
      }
      throw new Error(msg);
    }
    const blob = await res.blob();
    const a = document.createElement("a");
    const url = URL.createObjectURL(blob);
    a.href = url;
    a.download = `${cfg.project_name.replace(/[<>:"/\\|?*]+/g, " ").trim() || "KPI Dashboard"}_PowerBI_Project.zip`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
    toast("Power BI Project (.pbip ZIP) downloaded!");
  } catch (e) {
    toast(e.message, true);
  } finally {
    setLoading(false);
  }
}

function applyHardwareBadge(hw) {
  const badge = $("hwBadge");
  const sel = $("computeModeSelect");
  const instBtn = $("installGpuBtn");
  if (sel && hw.preference) sel.value = hw.preference;
  if (badge && hw.mode_label) {
    badge.classList.remove("hidden", "gpu", "fallback");
    if (hw.gpu_compute_active) {
      badge.textContent = `🎮 ${hw.mode_label}`;
      badge.classList.add("gpu");
    } else if (hw.preference === "gpu" && !hw.gpu_ready) {
      badge.textContent = `⚠️ ${hw.mode_label}`;
      badge.classList.add("fallback");
    } else {
      badge.textContent = `⚡ ${hw.mode_label}`;
    }
    badge.title = hw.gpu_note || "";
  }
  if (instBtn) {
    const showInst = Boolean(hw.gpu_detected && !hw.gpu_ready);
    instBtn.classList.toggle("hidden", !showInst);
    if (showInst && hw.recommended_pkg) {
      instBtn.textContent = `Auto-Install ${hw.recommended_pkg}`;
    }
  }
}

async function handleInstallGpu() {
  setLoading(true, "Auto-installing CUDA GPU support...", 10, "Checking NVIDIA driver & downloading wheel", 0);
  try {
    const res = await fetchNdjsonStream(
      "/api/install-gpu-stream",
      {},
      (ev) => updateProgress(ev.percent, ev.stage, ev.detail, 0),
    );
    if (res && res.hardware) applyHardwareBadge(res.hardware);
    toast(res && res.detail ? res.detail : "GPU setup complete.", !(res && res.ok));
  } catch (e) {
    toast(e.message, true);
  } finally {
    setLoading(false);
  }
}

async function loadHardware() {
  try {
    const hw = await apiJson("/api/hardware");
    applyHardwareBadge(hw);
  } catch {}
}

async function handleComputeModeChange(mode) {
  try {
    const hw = await apiJson("/api/compute-mode", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode }),
    });
    applyHardwareBadge(hw);
    toast(hw.gpu_note || `Compute mode set to ${mode.toUpperCase()}`);
  } catch (e) {
    toast(e.message, true);
  }
}

// --- LICENSE / QR PAYMENT / ABOUT / EULA ---
let _licStatus = null;

async function loadLicenseStatus() {
  try {
    const st = await apiJson("/api/license");
    _licStatus = st;
    const btn = $("openLicenseBtn");
    if (btn) {
      btn.classList.toggle("licensed", !!st.licensed);
      btn.textContent = st.licensed ? "✓ PRO" : "Activate Pro";
    }
    const banner = $("licStatusBanner");
    if (banner) {
      banner.classList.toggle("ok", !!st.licensed);
      banner.textContent = st.licensed
        ? `✓ ${st.message} (ID: ${st.license_id || "—"})`
        : st.message;
    }
    if ($("licMachineId")) $("licMachineId").textContent = st.machine_id || "—";
    if ($("licPriceLabel")) $("licPriceLabel").textContent = st.price_label || "";
    const supEmail = st.support_email || st.support_contact || "aman.jawalekar@gmail.com";
    if ($("notifyPaymentBtn")) $("notifyPaymentBtn").textContent = `✉ I Paid — Email ${supEmail}`;
    if ($("upiRow") && $("licUpiId")) {
      if (st.upi_id) {
        $("licUpiId").textContent = st.upi_id;
        $("upiRow").classList.remove("hidden");
      } else {
        $("upiRow").classList.add("hidden");
      }
    }
    if ($("licSupportInline")) $("licSupportInline").textContent = st.support_contact || "Support";
    if ($("aboutProduct")) $("aboutProduct").textContent = st.app_name || "PowerBI KPI Maker";
    if ($("aboutVersion")) $("aboutVersion").textContent = st.version || "1.0.0";
    if ($("aboutSeller")) $("aboutSeller").textContent = st.seller_name || "—";
    if ($("aboutSupport")) $("aboutSupport").textContent = st.support_contact || "—";
    if ($("deactivateKeyBtn")) $("deactivateKeyBtn").classList.toggle("hidden", !st.licensed);

    const qrImg = $("licQrImg");
    const qrPh = $("licQrPlaceholder");
    if (qrImg && qrPh) {
      if (st.has_qr) {
        qrImg.src = `/api/license/qr?t=${Date.now()}`;
        qrImg.classList.remove("hidden");
        qrPh.classList.add("hidden");
      } else {
        qrImg.classList.add("hidden");
        qrPh.classList.remove("hidden");
      }
    }
  } catch (e) {
    console.error("License check failed:", e);
  }
}

function openLicenseModal(tab = "activate", alertMsg = "") {
  loadLicenseStatus();
  $("licenseModal").classList.remove("hidden");
  switchLicTab(tab);
  const lm = $("licMsg");
  if (alertMsg) {
    lm.textContent = alertMsg;
    lm.className = "lic-msg err";
    lm.classList.remove("hidden");
  } else {
    lm.classList.add("hidden");
  }
}

async function switchLicTab(tab) {
  document.querySelectorAll(".lic-tab").forEach((b) => b.classList.toggle("active", b.dataset.lictab === tab));
  $("licTabActivate").classList.toggle("active", tab === "activate");
  $("licTabAbout").classList.toggle("active", tab === "about");
  $("licTabEula").classList.toggle("active", tab === "eula");
  if (tab === "eula") {
    try {
      const data = await apiJson("/api/docs/eula");
      $("eulaText").textContent = data.text || "";
    } catch {}
  }
}

async function handleActivateKey() {
  const key = $("licKeyInput").value.trim();
  const lm = $("licMsg");
  try {
    const res = await fetch("/api/license/activate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key }),
    });
    const data = await res.json();
    lm.textContent = data.detail || (res.ok ? "Activated!" : "Invalid key.");
    lm.className = `lic-msg ${res.ok ? "ok" : "err"}`;
    lm.classList.remove("hidden");
    if (res.ok) {
      $("licKeyInput").value = "";
      await loadLicenseStatus();
      toast("Pro license activated! All exports unlocked.");
    }
  } catch (e) {
    lm.textContent = e.message;
    lm.className = "lic-msg err";
    lm.classList.remove("hidden");
  }
}

async function handleDeactivateKey() {
  await apiJson("/api/license/deactivate", { method: "POST" });
  await loadLicenseStatus();
  toast("License removed from this PC.");
}

function buildPaymentNotification() {
  const supEmail = (_licStatus && (_licStatus.support_email || _licStatus.support_contact)) || "aman.jawalekar@gmail.com";
  const mid = (_licStatus && _licStatus.machine_id) || $("licMachineId").textContent || "";
  const upi = (_licStatus && _licStatus.upi_id) || "paytmqr5n92la@ptys";
  const name = ($("payBuyerName") ? $("payBuyerName").value.trim() : "") || "(Your Name)";
  const buyerEmail = ($("payBuyerEmail") ? $("payBuyerEmail").value.trim() : "") || "(Your Email)";
  const utr = ($("payUtrInput") ? $("payUtrInput").value.trim() : "") || "(Attach screenshot or enter UTR)";
  const subject = `PowerBI KPI Maker Pro — Payment Notification (${mid})`;
  const body = [
    `Hello Support,`,
    ``,
    `I have completed payment for PowerBI KPI Maker Pro via Paytm / UPI (${upi}).`,
    `Please verify my payment and send my Pro license key.`,
    ``,
    `Buyer Name: ${name}`,
    `Reply Email: ${buyerEmail}`,
    `Machine ID: ${mid}`,
    `UPI Transaction / UTR: ${utr}`,
    `App Version: ${(_licStatus && _licStatus.version) || "1.0.0"}`,
    ``,
    `(Note: Payment screenshot attached below.)`,
  ].join("\n");
  return { supEmail, subject, body };
}

function handleNotifyPaymentEmail() {
  const { supEmail, subject, body } = buildPaymentNotification();
  const mailto = `mailto:${encodeURIComponent(supEmail)}?subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(body)}`;
  window.location.href = mailto;
  toast(`Opening email draft to ${supEmail} — please attach your payment screenshot and send!`);
}

async function handleCopyNotifyText() {
  const { supEmail, subject, body } = buildPaymentNotification();
  const full = `To: ${supEmail}\nSubject: ${subject}\n\n${body}`;
  try {
    await navigator.clipboard.writeText(full);
    toast(`Payment email text copied! Paste into Gmail to send to ${supEmail}.`);
  } catch {
    toast(`Send to ${supEmail} with your Machine ID and screenshot.`, true);
  }
}

// --- WIRING ---
document.addEventListener("DOMContentLoaded", () => {
  loadSamples();
  loadHardware();
  loadLicenseStatus();
  $("openLicenseBtn").addEventListener("click", () => openLicenseModal("activate"));
  $("closeLicModalBtn").addEventListener("click", () => $("licenseModal").classList.add("hidden"));
  document.querySelectorAll(".lic-tab").forEach((b) => b.addEventListener("click", () => switchLicTab(b.dataset.lictab)));
  $("copyMidBtn").addEventListener("click", async () => {
    try { await navigator.clipboard.writeText($("licMachineId").textContent); toast("Machine ID copied!"); }
    catch { toast("Select and copy the Machine ID manually.", true); }
  });
  if ($("copyUpiBtn")) {
    $("copyUpiBtn").addEventListener("click", async () => {
      try { await navigator.clipboard.writeText($("licUpiId").textContent); toast("UPI ID copied!"); }
      catch { toast("Select and copy the UPI ID manually.", true); }
    });
  }
  $("activateKeyBtn").addEventListener("click", handleActivateKey);
  $("deactivateKeyBtn").addEventListener("click", handleDeactivateKey);
  if ($("notifyPaymentBtn")) $("notifyPaymentBtn").addEventListener("click", handleNotifyPaymentEmail);
  if ($("copyNotifyBtn")) $("copyNotifyBtn").addEventListener("click", handleCopyNotifyText);
  $("computeModeSelect").addEventListener("change", (e) => handleComputeModeChange(e.target.value));
  $("installGpuBtn").addEventListener("click", handleInstallGpu);

  document.querySelectorAll("#stepper .step").forEach((btn) => {
    btn.addEventListener("click", () => { if (!btn.disabled) goStep(Number(btn.dataset.step)); });
  });

  const dz = $("dropzone");
  $("browseBtn").addEventListener("click", () => $("fileInput").click());
  $("fileInput").addEventListener("change", (e) => handleUploadFile(e.target.files[0]));
  ["dragenter", "dragover"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add("dragover"); }));
  ["dragleave", "drop"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove("dragover"); }));
  dz.addEventListener("drop", (e) => handleUploadFile(e.dataTransfer.files[0]));

  $("backToUploadBtn").addEventListener("click", () => goStep(1));
  $("reinspectBtn").addEventListener("click", handleReinspect);
  $("sheetSelect").addEventListener("change", handleReinspect);
  $("runCleanBtn").addEventListener("click", handleRunClean);
  $("cleanPrevPage").addEventListener("click", () => loadCleanedPage(state.cleanedOffset - 25));
  $("cleanNextPage").addEventListener("click", () => loadCleanedPage(state.cleanedOffset + 25));
  $("proceedToKpiBtn").addEventListener("click", () => goStep(3));

  $("backToCleanBtn").addEventListener("click", () => goStep(2));
  $("applyIntentBtn").addEventListener("click", handleApplyIntent);
  $("intentInput").addEventListener("keydown", (e) => { if (e.key === "Enter") handleApplyIntent(); });
  $("dateColSelect").addEventListener("change", (e) => { state.primaryDateCol = e.target.value; });
  $("addCustomKpiBtn").addEventListener("click", openCustomKpiModal);
  $("ckAgg").addEventListener("change", (e) => $("ckCol2Wrap").classList.toggle("hidden", e.target.value !== "RATIO"));
  $("closeModalBtn").addEventListener("click", () => $("customKpiModal").classList.add("hidden"));
  $("cancelModalBtn").addEventListener("click", () => $("customKpiModal").classList.add("hidden"));
  $("saveCustomKpiBtn").addEventListener("click", saveCustomKpi);
  $("buildDashboardBtn").addEventListener("click", () => refreshDashboardPreview(true));

  $("backToKpiBtn").addEventListener("click", () => goStep(3));
  $("tblPrevBtn").addEventListener("click", () => { state.tableOffset = Math.max(0, state.tableOffset - 20); refreshDashboardPreview(false); });
  $("tblNextBtn").addEventListener("click", () => { state.tableOffset += 20; refreshDashboardPreview(false); });
  $("exportPbipBtn").addEventListener("click", handleExportPbip);
});

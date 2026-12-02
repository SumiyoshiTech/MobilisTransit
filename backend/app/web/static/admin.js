(function () {
  "use strict";

  const el = (id) => document.getElementById(id);

  function clearChildren(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function formatDiff(diffSec) {
    if (diffSec === null || diffSec === undefined) return "N/A";
    const sign = diffSec > 0 ? "+" : "";
    const mins = (diffSec / 60).toFixed(2);
    return `${sign}${Math.round(diffSec)} s (${sign}${mins} min)`;
  }

  // --- Tabs ---
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.add("hidden"));
      btn.classList.add("active");
      el(btn.dataset.tab).classList.remove("hidden");
    });
  });

  // --- 1. Health & Provenance ---
  async function loadHealth() {
    try {
      const res = await fetch("/health");
      if (!res.ok) return;
      const data = await res.json();
      el("prov-route").textContent = `Route: ${data.active_route || "Line 9"}`;
      el("prov-net").textContent = `Network: ${data.network_version || "v1"}`;
      el("prov-model").textContent = `Model: ${data.active_model_version || "baseline"}`;
      el("prov-sumo").textContent = `SUMO: ${data.sumo_available ? "READY" : "REPLAY-ONLY"}`;
    } catch (_) {
      el("prov-sumo").textContent = "SUMO: OFFLINE";
    }
  }

  // --- Routes & Stops ---
  async function loadStopsForRoute(routeId) {
    const stopSelect = el("exp-stop");
    clearChildren(stopSelect);
    if (!routeId) return;
    const res = await fetch(`/routes/${encodeURIComponent(routeId)}/stops`);
    if (!res.ok) return;
    const payload = await res.json();
    const stops = Array.isArray(payload) ? payload : (payload.stops || []);
    stops.forEach((s, idx) => {
      const opt = document.createElement("option");
      opt.value = s.stop_id || s.id;
      opt.textContent = `${idx + 1}. ${s.name || s.stop_name || opt.value}`;
      stopSelect.appendChild(opt);
    });
  }

  async function loadRoutes() {
    const routeSelect = el("exp-route");
    clearChildren(routeSelect);
    const res = await fetch("/routes");
    if (!res.ok) return;
    const payload = await res.json();
    const routes = Array.isArray(payload) ? payload : (payload.routes || []);
    routes.forEach((r) => {
      const opt = document.createElement("option");
      opt.value = r.route_id || r.id;
      opt.textContent = r.name || r.route_name || opt.value;
      routeSelect.appendChild(opt);
    });
    if (routeSelect.value) {
      await loadStopsForRoute(routeSelect.value);
    }
  }

  el("exp-route").addEventListener("change", (e) => loadStopsForRoute(e.target.value));

  // --- 2. Stored Runs & Experiments Browser ---
  async function loadExperiments() {
    const params = new URLSearchParams();
    const demand = el("filter-demand").value;
    const minHold = el("filter-min-hold").value;
    const maxHold = el("filter-max-hold").value;
    const status = el("filter-status").value;

    if (demand) params.set("demand_profile", demand);
    if (minHold !== "") params.set("min_hold_s", minHold);
    if (maxHold !== "") params.set("max_hold_s", maxHold);
    if (status) params.set("status", status);

    const qs = params.toString();
    const url = qs ? `/experiments?${qs}` : "/experiments";
    const tbody = el("experiments-tbody");

    try {
      const res = await fetch(url);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const payload = await res.json();
      const items = Array.isArray(payload) ? payload : (payload.experiments || payload.items || []);
      clearChildren(tbody);

      if (items.length === 0) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 5;
        td.className = "muted";
        td.textContent = "No matching experiments found.";
        tr.appendChild(td);
        tbody.appendChild(tr);
        return;
      }

      items.forEach((exp) => {
        const tr = document.createElement("tr");
        const expId = exp.experiment_id || exp.id;
        const st = (exp.status || "UNKNOWN").toUpperCase();

        // Col 1: ID + Name
        const tdId = document.createElement("td");
        const strong = document.createElement("strong");
        strong.textContent = expId;
        const divName = document.createElement("div");
        divName.className = "muted";
        divName.textContent = exp.name || "";
        tdId.append(strong, divName);

        // Col 2: Invariants
        const tdInv = document.createElement("td");
        tdInv.textContent = `${exp.demand_profile || "—"} | seed ${exp.random_seed ?? "—"} | ${exp.departure_time || "—"}`;

        // Col 3: Intervention
        const tdInt = document.createElement("td");
        const hold = exp.stop_hold_s ?? 0;
        const mult = exp.traffic_multiplier ?? 1.0;
        tdInt.textContent = `Hold: ${hold}s @ ${exp.intervention_stop_id || "—"} | Traffic: ${mult}x`;

        // Col 4: Status Badge (non-color text indicator)
        const tdStatus = document.createElement("td");
        const badge = document.createElement("span");
        badge.className = `badge badge-${st.toLowerCase()}`;
        badge.textContent = `[${st}]`;
        tdStatus.appendChild(badge);

        // Col 5: Action
        const tdAct = document.createElement("td");
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn-secondary";
        btn.textContent = "Inspect / Compare";
        btn.disabled = st !== "COMPLETED";
        btn.addEventListener("click", () => inspectComparison(exp));
        tdAct.appendChild(btn);

        tr.append(tdId, tdInv, tdInt, tdStatus, tdAct);
        tbody.appendChild(tr);
      });
    } catch (err) {
      clearChildren(tbody);
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 5;
      td.textContent = `Failed to load experiments: ${err.message}`;
      tr.appendChild(td);
      tbody.appendChild(tr);
    }
  }

  el("filter-form").addEventListener("submit", (e) => {
    e.preventDefault();
    loadExperiments();
  });
  el("refresh-runs-btn").addEventListener("click", loadExperiments);

  // --- 3. Paired Delay Experiment Submission & Polling ---
  function validateClientForm(rawDepart, payload) {
    if (!payload.name || !payload.name.trim()) return "Experiment name is required.";
    if (!payload.route_id) return "Select a route.";
    if (!rawDepart) return "Departure time is required.";
    if (payload.departure_time_s === null || Number.isNaN(payload.departure_time_s)) {
        return `Invalid departure time "${rawDepart}". Use HH:MM:SS (00:00:00 to 23:59:59).`;
    }
    if (!payload.intervention_stop_id) return "Select an intervention stop.";
    if (!Number.isInteger(payload.stop_hold_s) || payload.stop_hold_s < 0 || payload.stop_hold_s > 900) {
        return "Stop hold duration must be an integer between 0 and 900 seconds.";
    }
    if (Number.isNaN(payload.traffic_multiplier) || payload.traffic_multiplier < 0.5 || payload.traffic_multiplier > 2.5) {
        return "Traffic multiplier must be between 0.5 and 2.5.";
    }
    if (!Number.isInteger(payload.random_seed)) {
        return "Random seed must be an integer.";
    }
    return null;
  }

  async function pollExperiment(jobId) {
    const statusBox = el("job-status-box");
    statusBox.classList.remove("hidden");
    statusBox.textContent = `Job ${jobId}: RUNNING...`;

    for (let attempt = 0; attempt < 120; attempt++) {
      await new Promise((r) => setTimeout(r, 1500));
      const res = await fetch(`/experiments/${encodeURIComponent(jobId)}`);
      if (!res.ok) continue;
      const exp = await res.json();
      const st = (exp.status || "").toUpperCase();
      statusBox.textContent = `Job ${jobId}: [${st}]`;

      if (st === "COMPLETED") {
        await loadExperiments();
        await inspectComparison(exp);
        return;
      }
      if (st === "FAILED") {
        const errBox = el("form-error-box");
        errBox.textContent = exp.error_message || `Experiment ${jobId} failed during execution.`;
        errBox.classList.remove("hidden");
        await loadExperiments();
        return;
      }
    }
  }
  
  el("submit-exp-btn").addEventListener("click", () => {
    el("experiment-form").requestSubmit(); // dispara o handler de submit (e a validação nativa)
    });

  el("experiment-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errBox = el("form-error-box");
    const statusBox = el("job-status-box");
    const submitBtn = el("submit-exp-btn");

    errBox.classList.add("hidden");
    errBox.textContent = "";

    const rawDepart = el("exp-depart").value;
    const payload = {
      name: el("exp-name").value,
      route_id: el("exp-route").value,
      intervention_stop_id: el("exp-stop").value,
      stop_hold_s: Number(el("exp-hold").value),
      traffic_multiplier: Number(el("exp-mult").value),
      demand_profile: el("exp-demand").value,
      departure_time_s: parseHmsToSeconds(rawDepart),
      random_seed: Number(el("exp-seed").value),
    };

    console.log("submit disparou");
    console.log("payload", payload);

    const validationError = validateClientForm(rawDepart,payload);
    if (validationError) {
      errBox.textContent = validationError;
      errBox.classList.remove("hidden");
      return;
    }

    // Prevent double submission while keeping input values intact (BR-008)
    submitBtn.disabled = true;
    submitBtn.textContent = "Submitting...";

    try {
        
      const res = await fetch("/experiments", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });

      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        const msg = body.message || (body.error && body.error.message) || body.detail || `Request failed (${res.status})`;
        errBox.textContent = typeof msg === "string" ? msg : JSON.stringify(msg);
        errBox.classList.remove("hidden");
        return;
      }

      const jobId = body.experiment_id || body.job_id || body.id;
      statusBox.textContent = `Submitted experiment ${jobId}...`;
      statusBox.classList.remove("hidden");
      await loadExperiments();

      if ((body.status || "").toUpperCase() === "COMPLETED") {
        await inspectComparison(body);
      } else if (jobId) {
        await pollExperiment(jobId);
      }
    } catch (err) {
      errBox.textContent = `Network error: ${err.message}`;
      errBox.classList.remove("hidden");
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = "Run Paired Experiment";
    }
  });

  // --- 4. Stop-by-Stop Comparison & Offline SVG Chart ---
  function renderPropagationSvg(rows) {
    const svg = el("propagation-svg");
    clearChildren(svg);
    const ns = "http://www.w3.org/2000/svg";
    if (!rows.length) return;

    const W = 900, H = 280;
    const pad = { top: 20, right: 25, bottom: 55, left: 55 };
    const plotW = W - pad.left - pad.right;
    const plotH = H - pad.top - pad.bottom;

    const diffs = rows.map((r) => Number(r.difference_s ?? r.delta_s ?? 0));
    const maxVal = Math.max(10, ...diffs);
    const minVal = Math.min(0, ...diffs);
    const span = maxVal - minVal || 1;
    const zeroY = pad.top + ((maxVal - 0) / span) * plotH;

    // Zero baseline axis
    const axis = document.createElementNS(ns, "line");
    axis.setAttribute("x1", String(pad.left));
    axis.setAttribute("x2", String(W - pad.right));
    axis.setAttribute("y1", String(zeroY));
    axis.setAttribute("y2", String(zeroY));
    axis.setAttribute("stroke", "#64748B");
    axis.setAttribute("stroke-width", "1.5");
    svg.appendChild(axis);

    // Y-axis max label
    const yLabel = document.createElementNS(ns, "text");
    yLabel.setAttribute("x", "8");
    yLabel.setAttribute("y", String(pad.top + 10));
    yLabel.setAttribute("fill", "#1E3A8A");
    yLabel.setAttribute("font-size", "12");
    yLabel.textContent = `+${Math.round(maxVal)}s`;
    svg.appendChild(yLabel);

    const barSlot = plotW / rows.length;
    const barW = Math.max(6, Math.min(28, barSlot * 0.65));

    rows.forEach((row, i) => {
      const val = diffs[i];
      const x = pad.left + i * barSlot + (barSlot - barW) / 2;
      const barH = (Math.abs(val) / span) * plotH;
      const y = val >= 0 ? zeroY - barH : zeroY;

      const rect = document.createElementNS(ns, "rect");
      rect.setAttribute("x", String(x));
      rect.setAttribute("y", String(y));
      rect.setAttribute("width", String(barW));
      rect.setAttribute("height", String(Math.max(2, barH)));
      rect.setAttribute("fill", val > 0 ? "#D97706" : "#0284C7");
      svg.appendChild(rect);

      const lbl = document.createElementNS(ns, "text");
      lbl.setAttribute("x", String(x + barW / 2));
      lbl.setAttribute("y", String(H - 18));
      lbl.setAttribute("text-anchor", "middle");
      lbl.setAttribute("fill", "#0F172A");
      lbl.setAttribute("font-size", "10");
      lbl.textContent = `S${i + 1}`;
      svg.appendChild(lbl);
    });
  }

  function parseHmsToSeconds(hms) {
    const match = /^(\d{2}):(\d{2}):(\d{2})$/.exec(hms.trim());
    if (!match) return null;
    const h = Number(match[1]);
    const m = Number(match[2]);
    const s = Number(match[3]);
    if (h > 23 || m > 59 || s > 59) return null;
    return h * 3600 + m * 60 + s;
  }

  function formatSecondsToHms(sec) {
    if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return "—";
    const total = Math.max(0, Math.round(Number(sec)));
    const h = String(Math.floor(total / 3600)).padStart(2, "0");
    const m = String(Math.floor((total % 3600) / 60)).padStart(2, "0");
    const s = String(total % 60).padStart(2, "0");
    return `${h}:${m}:${s}`;
  }

  async function inspectComparison(exp) {
    const expId = exp.experiment_id || exp.id;
    const baselineId = exp.baseline_experiment_id || expId;
    const url = `/experiments/compare?baseline_experiment_id=${encodeURIComponent(baselineId)}&perturbed_experiment_id=${encodeURIComponent(expId)}`;

    const res = await fetch(url);
    if (!res.ok) return;
    const data = await res.json();

    el("comparison-content").classList.remove("hidden");
    el("compare-subtitle").textContent =
      `Baseline (${data.baseline_experiment_id || baselineId}) vs. Perturbed (${data.perturbed_experiment_id || expId})`;

    const invBox = el("compare-invariants");
    invBox.classList.remove("hidden");
    invBox.textContent = `Shared Invariants — Demand: ${exp.demand_profile || "—"} | Departure: ${exp.departure_time || "—"} | Seed: ${exp.random_seed ?? "—"}`;

    const rows = data.stops || data.comparisons || [];
    const tbody = el("comparison-tbody");
    clearChildren(tbody);

    rows.forEach((row) => {
      const tr = document.createElement("tr");
      const diff = row.difference_s ?? row.delta_s ?? 0;

      const tdStop = document.createElement("td");
      tdStop.textContent = `${row.stop_name || row.stop_id} (${row.stop_id})`;

      const tdBase = document.createElement("td");
      tdBase.textContent = row.baseline_arrival || "—";

      const tdPert = document.createElement("td");
      tdPert.textContent = row.perturbed_arrival || row.scenario_arrival || "—";

      const tdDiff = document.createElement("td");
      const span = document.createElement("span");
      span.className = diff > 0 ? "badge badge-delay" : "badge badge-completed";
      span.textContent = formatDiff(diff);
      tdDiff.appendChild(span);

      tr.append(tdStop, tdBase, tdPert, tdDiff);
      tbody.appendChild(tr);
    });

    renderPropagationSvg(rows);
  }

  // Bootstrap
  loadHealth();
  loadRoutes();
  loadExperiments();
})();
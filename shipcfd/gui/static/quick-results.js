// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
// Only the saved Quick case selects this view. C_V here is the entire viscous
// contribution. In an older Time-domain record post.C_V denotes wall shear.
(() => {
  "use strict";
  // Match FN_COMPARED and FN_JUDGED_MAX in quick_estimate/estimate.py.
  function speedNote(fn, compact = false) {
    const nominalFn = Math.round(fn * 1000) / 1000;
    if (nominalFn < 0.108) return compact ? "Extrapolation below Fn 0.108"
      : "Extrapolation below the lowest comparison speed (Fn 0.108).";
    if (nominalFn > 0.316) return compact ? "Extrapolation above Fn 0.316"
      : "Extrapolation above the highest comparison speed (Fn 0.316).";
    if (nominalFn > 0.260) return compact ? "Above the assessment limit of Fn 0.260"
      : "Above the accuracy assessment limit (Fn 0.260). Higher speeds were reported separately.";
    return "";
  }

  // Placeholders break the curve. Never turn a missing estimate into a zero.
  window.shipCFDQuickSweep = (runs, revision, latest) => {
    const points = [];
    for (const run of runs) {
      if (run.method !== "quick_estimate" || run.record?.split("/")[1] !== revision) continue;
      const result = latest.get(run.run_id);
      const note = speedNote(run.Fn, true);
      const label = result ? "Estimate" : "No estimate yet";
      points.push({
        Fn: run.Fn, U: run.U, R_T: result?.R_T ?? null, C_T: result?.C_T ?? null,
        status: result && note ? label + " · " + note : label,
      });
    }
    return points.sort((a, b) => a.Fn - b.Fn);
  };

  window.showShipCFDQuickResult = (data, $, num, coefficient) => {
    const s = data.summary, q = s.quick_estimate, n = s.normalization;
    const values = $("result-values");
    values.replaceChildren();
    function entry(label, value) {
      const box = document.createElement("div");
      const term = document.createElement("dt"), amount = document.createElement("dd");
      term.textContent = label;
      amount.textContent = value;
      box.append(term, amount);
      values.append(box);
    }
    entry("Estimated total resistance", num(s.post.R_T) + " N");
    entry("Estimated C_T × 10³", coefficient(s.post.C_T));
    entry("C_V · viscous total × 10³", coefficient(q.C_V));
    entry("1 + k · derived form factor", num(q.one_plus_k));
    entry("Wall shear × 10³", coefficient(q.C_shear));
    entry("Viscous pressure × 10³", coefficient(q.C_viscous_pressure));
    entry("C_F · ITTC-57 × 10³", coefficient(q.C_F_ITTC57));
    entry("C_W · empirical wave × 10³", coefficient(q.C_W));
    entry("C_bulb · empirical bulb × 10³", coefficient(q.C_B));
    entry("C_TR · empirical transom × 10³", coefficient(q.C_TR));
    const [fnLabel, speedLabel] = window.shipCFDQuickSpeedText(s);
    // Read the saved analysis, even when the current setup has a different loading.
    const T = q.identity?.T;
    const draught = Number.isFinite(T) && T > 0 ? " · Draught T = " + Number(T.toPrecision(9)) + " m" : "";
    $("result-basis").textContent =
      "Fn = " + fnLabel + " · U = " + speedLabel + " m/s · " + n.length_basis + " = " +
      num(n.length) + " m" + draught + " · S = " + num(n.area) + " m² (" + n.area_basis + ") · ρ = " + num(n.rho) + " kg/m³. " +
      "C_V, the sum of wall shear and viscous pressure, is calculated. C_W, C_bulb and C_TR are Holtrop’s 1984 empirical terms. " +
      "C_T is the sum of these four. C_F is used only to derive 1 + k.";
    const notes = document.createElement("ul");
    notes.className = "note-lines";
    function note(message) {
      const item = document.createElement("li");
      item.textContent = message;
      notes.append(item);
    }
    const speed = speedNote(s.Fn);
    // Above the assessed speeds, how much of this total is the empirical wave term.
    if (speed) note(speed + (Math.round(s.Fn * 1000) / 1000 > 0.260 && s.post.C_T > 0
      ? " The empirical wave term is " + num(100 * q.C_W / s.post.C_T) + "% of the total." : ""));
    if (q.bulb_rule.h_B_capped) note("The bulb height was capped at 60% of the forward draught.");
    if (q.C_TR > 0) {
      // Both coefficients are on the saved case area. Use the unscaled values.
      const share = q.C_TR / s.post.C_T;
      note("The immersed-transom correction adds " + num(share * s.post.R_T) + " N (" +
        num(100 * share) + "% of the total). Check the draught and transom immersion. " +
        "This term may overlap with viscous pressure drag. No matched validation case is available.");
    } else if (q.conditions?.some(c => c.code === "immersed_transom")) {
      note("The transom is immersed at rest. The empirical correction is zero at this speed. " +
        "No matched validation case is available.");
    }
    const y = q.wall || {};
    const area = Number.isFinite(y.area_mean);
    const mean = area ? y.area_mean : y.face_mean;
    const measured = Number.isFinite(mean);
    if (measured) {
      note("Hull y⁺ (" + (area ? "area mean" : "face mean") + ") = " + num(mean) +
        ". Range " + num(y.min) + "–" + num(y.max) + ".");
      if (area && Number.isFinite(y.area_share_below_band) && Number.isFinite(y.area_share_above_band))
        note("Hull area with y⁺ below 30 is " + num(100*y.area_share_below_band) +
          "%. Above 300 it is " + num(100*y.area_share_above_band) + "%.");
      else note("The share of hull area outside the y⁺ band is unavailable.");
      if (mean < 30 || mean > 300 || y.min < 30 || y.max > 300 ||
          q.conditions?.some(c => c.code === "wall_yplus_outside_band")) {
        note("Quick uses a prescribed mesh. Wall shear is less certain where y⁺ is outside the wall-function target of 30–300.");
        if (mean < 30)
          note("In the comparisons with towing tests, 97–99% of the hull area was below 30 on DTC and on KCS through Fn = 0.195.");
      }
    } else note("Measured hull y⁺ is unavailable. Wall resolution and its effect on shear cannot be assessed for this run.");
    if (!q.mesh?.fingerprint?.sha256) note("The solved mesh identity is unavailable.");
    const covered = new Set(["bulb_height_capped", "immersed_transom",
      "wall_yplus_outside_band", "wall_yplus_unavailable", "mesh_identity_unavailable"]);
    // Earlier results can retain a warning based on the unrounded Fn.
    if (speed) {
      covered.add("speed_above_judged");
      covered.add("speed_below_compared");
    }
    for (const condition of q.conditions || []) if (!covered.has(condition.code)) note(condition.text);
    const checks = $("result-checks");
    checks.removeAttribute("title");
    checks.replaceChildren(notes);
    checks.classList.toggle("warning", !measured || y.min < 30 || y.max > 300 ||
      !q.mesh?.fingerprint?.sha256 || Boolean(q.conditions?.length) ||
      Boolean(speed) || q.bulb_rule.h_B_capped || q.C_TR !== 0);
    $("trace-caption").textContent = "Mean over iterations " + q.iteration_start + "–" + q.iteration_end +
      ". The curves show the calculated viscous components, without the empirical terms. " +
      "Numerical uncertainty has not been established.";
  };
})();

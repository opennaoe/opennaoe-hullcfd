// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
(() => {
  "use strict";
  // The two reference pages, Verification and validation and How it works. They describe every method
  // that the application offers and do not change with the method chosen. Text marked data-offered belongs to the
  // methods named there; methods.js takes it out where none of them is offered, and then numbers the sections.
  // Computed ranges and rounded per-hull differences of the KCS and DTC computations with Time-domain simulation.
  // Measured tables and per-speed differences are not included: the measurements belong to others.
  const benchmarks = [
    {name: "KCS", records: 10, stationarityPassed: 5, ciPercentMin: 0.08180364173741797, ciPercentMax: 0.8817260983660381, pressureRatio: 0.7693063189470805, frictionRatio: 2.7622803279273493},
    {name: "DTC", records: 10, stationarityPassed: 8, ciPercentMin: 0.6832534841364872, ciPercentMax: 1.2324452099080097, pressureRatio: 0.48991682627764654, frictionRatio: 1.2912815402302273}
  ];
  const campaign = {records: 20, sweep: 12, grid: 6, additional: 2, stationarityPassed: 13, precisionPassed: 20, precisionLimitPercent: 5};
  const sweeps = [
    {hull: "KCS", sample_count: 6, fn_min: 0.108, fn_max: 0.282, signed_min_percent: -9.19, signed_max_percent: 13.47, signed_mean_percent: -0.37, mean_absolute_percent: 6.92},
    {hull: "DTC", sample_count: 6, fn_min: 0.174, fn_max: 0.218, signed_min_percent: -7.63, signed_max_percent: -4.09, signed_mean_percent: -5.73, mean_absolute_percent: 5.73}
  ];
  // Mean absolute differences in per cent before rounding, [through Fn 0.260, all speeds], each speed counted once,
  // and the agreement of the two methods computed at the same speeds. No measured coefficient is distributed.
  const comparison = {
    hulls: [
      {name: "KCS", length: 7.279, speeds: [108, 152, 195, 227, 260, 282], quick_estimate: [3.5, 4.8], time_domain: [6.7, 6.9]},
      {name: "DTC", length: 5.976, speeds: [174, 183, 192, 200, 209, 218], quick_estimate: [3.3, 3.3], time_domain: [5.7, 5.7]},
      {name: "Series 60", length: 6.096, speeds: [222, 242, 262, 282], quick_estimate: [3.7, 3.7]},
      {name: "Wigley", length: 4.000, speeds: [150, 200, 250, 267, 289, 316], quick_estimate: [2.2, 2.8]}
    ],
    shared: {quick_estimate: [3.4, 4.1], time_domain: [6.2, 6.3]},
    all: {quick_estimate: [3.2, 3.7]},
    // 100 × (C_T of Quick estimate / C_T of Time-domain simulation − 1), from coefficients rounded to four digits
    versusTimeDomain: [
      ["KCS", "0.108", -17.10], ["KCS", "0.152", -13.03], ["KCS", "0.195", -2.67],
      ["KCS", "0.227", 3.84, "6.04%"], ["KCS", "0.260", 10.19, "6.38%"], ["KCS", "0.282", -3.48],
      ["DTC", "0.174", 6.32], ["DTC", "0.183", 7.93], ["DTC", "0.192", 10.52],
      ["DTC", "0.200", 11.27], ["DTC", "0.209", 9.94], ["DTC", "0.218", 11.71, "5.11%"]
    ]
  };
  const NAMES = {quick_estimate: "Quick estimate", time_domain: "Time-domain simulation"};
  const QUICK = "quick_estimate", FULL = "time_domain";
  const signedPercent = value => `${value < 0 ? "−" : "+"}${Math.abs(value).toFixed(2)}%`;
  const rounded = value => value.toFixed(2);
  const limits = {hullBytes: 64*1024*1024, previewTriangles: 150000, speedCount: 12, processCount: 256, minimumScaleDenominator: 1};
  // the one scope statement, given by the page from shipcfd/scope.py
  const escapeText = text => String(text || "").replace(/[&<>]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;"})[c]);
  const scope = escapeText(window.shipcfdScope);
  // on this page without its last sentence, which points to this page
  const scopeHere = escapeText(window.shipcfdScopeOnEvidencePage);
  // elsewhere the page it names is a link to that page, inserted after escaping and only where named once
  const evidencePage = "Verification and validation";
  const scopeLinked = scope.split(evidencePage).length === 2
    ? scope.replace(evidencePage, `<a href="#panel-validation">${evidencePage}</a>`) : scope;

  // The parts of the pages: a section and a subsection open and close; a cell or a sentence can belong to a method.
  const offered = (...methods) => methods.length ? ` data-offered="${methods.join(" ")}"` : "";
  const section = (id, title, body, {open = false, methods = []} = {}) =>
    `<details class="reference-section" id="${id}"${open ? " open" : ""}${offered(...methods)}><summary><h2>${title}</h2></summary><div class="reference-body">${body}</div></details>`;
  const sub = (id, title, body, ...methods) =>
    `<details class="reference-subsection" id="${id}"${offered(...methods)}><summary><h3>${title}</h3></summary><div class="reference-body">${body}</div></details>`;
  const table = (label, head, rows, foot = []) => {
    const cell = (tag, value, attributes = "") => {
      const {html, methods = []} = typeof value === "object" ? value : {html: value};
      return `<${tag}${attributes}${offered(...methods)}>${html}</${tag}>`;
    };
    const line = ([first, ...cells]) => {
      const {methods = [], choice = false, ...rest} = typeof first === "object" && first.row ? first : {row: first};
      return `<tr${offered(...methods)}${choice ? " data-choice" : ""}>${cell("th", rest.row, ' scope="row"')}${cells.map(value => cell("td", value)).join("")}</tr>`;
    };
    return `<div class="table-wrap" role="region" aria-label="${label}" tabindex="0"><table><thead><tr>${head.map(value => cell("th", value, ' scope="col"')).join("")}</tr></thead><tbody>${rows.map(line).join("")}</tbody>${foot.length ? `<tfoot>${foot.map(line).join("")}</tfoot>` : ""}</table></div>`;
  };
  const by = (method, html) => ({html, methods: [method]});
  // Shown only where the application offers a choice of method.
  const choice = html => `<span data-choice> ${html}</span>`;
  const only = (method, html) => `<span${offered(method)}> ${html}</span>`;
  const list = (...items) => `<ul class="reference-list">${items.map(item => Array.isArray(item) ? `<li${offered(item[0])}>${item[1]}</li>` : `<li>${item}</li>`).join("")}</ul>`;
  const link = (id, text) => `<a class="section-ref" href="#${id}">${text}</a>`;   // the number is given by the page
  const external = (url, text) => `<a href="${url}" target="_blank" rel="noopener noreferrer">${text}</a>`;
  const CT = "C<sub>T</sub>", YPLUS = "y<sup>+</sup>";
  const SHOWN = [QUICK, FULL];

  const agreement = every => {
    const count = hull => hull.speeds.filter(fn => every || fn <= 260).length;
    const range = speeds => { const used = speeds.filter(fn => every || fn <= 260); return [used[0], used.at(-1)].map(fn => (fn / 1000).toFixed(3)).join("–"); };
    const row = (name, fn, cases, entry) => [{row: name, methods: SHOWN.filter(key => entry[key])}, fn, String(cases), ...SHOWN.map(key => by(key, entry[key] ? entry[key][every ? 1 : 0].toFixed(1) + "%" : entry === comparison.all ? "—" : "Not computed"))];
    const total = hulls => hulls.reduce((sum, hull) => sum + count(hull), 0), pair = comparison.hulls.slice(0, 2);
    const spread = hulls => { const speeds = hulls.flatMap(hull => hull.speeds).sort((a, b) => a - b); return range(speeds); };
    return table(every ? "Mean absolute difference at all speeds" : "Mean absolute difference through Fn 0.260",
      ["Hull", "Fn", "Cases", ...SHOWN.map(key => by(key, NAMES[key]))],
      comparison.hulls.map(hull => row(hull.name, range(hull.speeds), count(hull), hull)),
      [row("KCS and DTC", spread(pair), total(pair), comparison.shared), row("All four hulls", spread(comparison.hulls), total(comparison.hulls), comparison.all)]);
  };
  const difference = value => `${value < 0 ? "−" : "+"}${Math.abs(value).toFixed(2)}%`;
  const versus = method => {
    const rows = comparison.versusTimeDomain, half = rows.length / 2;
    const cells = row => [`${row[1]}${row[3] ? " *" : ""}`, difference(row[2])];
    return table(`Difference of ${NAMES[method]} from Time-domain simulation`, ["KCS, Fn", "Difference", "DTC, Fn", "Difference"],
      rows.slice(0, half).map((row, k) => [...cells(row), ...cells(rows[half + k])]));
  };
  const flagged = comparison.versusTimeDomain.filter(row => row[3]).map(row => `${row[0]} Fn ${row[1]} (${row[3]})`).join(", ");
  const speedList = name => comparison.hulls.find(hull => hull.name === name).speeds.map(fn => (fn / 1000).toFixed(3)).join(", ");

  const validation = `
    <div class="section-heading"><div><h1 id="heading-validation">Verification and validation</h1></div><div class="heading-actions"><button type="button" class="reference-toggle"></button></div></div>
    <p class="scope-note"><strong>Scope:</strong> ${scopeHere}</p>
    ${section("vv-summary", "Summary", `
      <p>The computed total resistance coefficient ${CT} is compared with towing-tank measurements of model hulls. The table gives the mean absolute difference, as a percentage of the measured coefficient, at speeds up to Fn 0.260. Each speed has equal weight.</p>
      ${agreement(false)}
      <p class="reference-note">Difference = 100 × (computed ${CT} − measured ${CT}) / measured ${CT}. A positive difference is an overprediction. Both coefficients use the reference area of the measurements (${link("vv-area", "Reference area")}). <span${offered(FULL)}>${choice("Time-domain simulations were not carried out for Series 60 and Wigley; the methods are compared with each other in the row KCS and DTC.")}</span></p>
      <p class="reference-note">These values describe the cases tested. They are not an uncertainty of the method and cannot be transferred to another hull. The numerical uncertainty has not been established for any method.</p>
      ${sub("vv-range", "Range of the comparisons", `
        ${table("Range of the comparisons", ["Item", ...SHOWN.map(key => by(key, NAMES[key]))], [
          ["Hulls", by(QUICK, "KCS, DTC, Series 60, Wigley"), by(FULL, "KCS, DTC")],
          ["Assessed speeds", by(QUICK, "Fn 0.108–0.260; tests continue to Fn 0.316"), by(FULL, "Fn 0.108–0.282 (KCS), Fn 0.174–0.218 (DTC)")],
          ["Model length", by(QUICK, "4.0–7.3 m"), by(FULL, "6.0–7.3 m")]
        ])}
        <p>Planing hulls, asymmetric hulls, immersed transoms, confined water and full-scale roughness are outside the comparisons for every method.</p>`)}
      ${sub("vv-all-speeds", "Results including speeds above Fn 0.260", `
        ${agreement(true)}
        <p class="reference-note">Six of the 22 cases are above Fn 0.260. They show the behaviour of the methods beyond the assessed speeds of Quick estimate and do not extend its range.</p>`, QUICK)}`, {open: true})}
    ${section("vv-cases", "Test cases and experimental data", `
      ${table("Test cases and measurements", ["Hull", "Model length", "Froude numbers", "Measurement", "Difference in test conditions"], [
        ["KCS", "7.279&nbsp;m, 1&nbsp;:&nbsp;31.599", speedList("KCS"), "Tokyo 2015 Workshop, Case 2.1 [1], as tabulated by Feng et al. [2]", "Model free to sink and trim, with appendages; different water properties"],
        ["DTC", "5.976&nbsp;m, 1&nbsp;:&nbsp;59.407", speedList("DTC"), "el Moctar et al. [3], Table 4; also Feng et al. [2], Table 6", "Model free to sink and trim, with appendages"],
        [{row: "Series 60, C<sub>B</sub> 0.60", methods: [QUICK]}, "6.096&nbsp;m", speedList("Series 60"), "Kim and Jenkins [4], Table 6, fixed model", "Interpolated to the computed speeds after conversion of the length basis"],
        [{row: "Wigley", methods: [QUICK]}, "4.000&nbsp;m", speedList("Wigley"), "Tanaka et al. [5], Fig. 10, fixed model", "Values read from the published curve"]
      ])}
      <p>All computations used the bare hull, held at its draught without sinkage or trim. The differences in test conditions have not been corrected.</p>`)}
    ${section("vv-quick", NAMES[QUICK], `
      ${sub("vv-quick-agreement", "Agreement with measurements", `
        ${table("Agreement of Quick estimate with measurements", ["Hull", "Cases through Fn 0.260", "Signed differences", "Signed mean", "Mean absolute"], [
          ["KCS", "5", "−7.7% to +0.2%", "−3.4%", "3.5%"], ["DTC", "6", "+2.0% to +3.9%", "+3.3%", "3.3%"],
          ["Series 60", "2", "—", "+3.7%", "3.7%"], ["Wigley", "3", "—", "−2.2%", "2.2%"]
        ])}
        <p>A range is given only where a hull has at least five cases. Agreement in the total does not establish the accuracy of its parts. Errors of opposite sign in the calculated viscous resistance and in the empirical terms can compensate each other.</p>`)}
      ${sub("vv-quick-repeat", "Repeatability on Windows", `
        <p>KCS at Fn 0.260 and Series 60 at Fn 0.222 were computed again with this application on a Windows computer. The total resistance differed from the earlier cluster computations by +0.011% and +0.022%. The two repeated totals agree with the earlier ones. This gives no additional evidence of accuracy.</p>`)}
      ${sub("vv-quick-limits", "Limitations", list(
        `<strong>Waves:</strong> no free surface is computed. Wave, bulb and transom resistance are empirical.`,
        `<strong>Wall distance:</strong> the mesh is prescribed. For DTC, and for KCS up to Fn 0.195, ${YPLUS} was below 30 on 97–99% of the hull area. It was also low for Wigley. The wall shear is less certain where ${YPLUS} is outside 30–300.`,
        `<strong>Bulbous bow:</strong> the height of the bulb reached the limit of the empirical formula in every DTC case, and the limiting value was used.`,
        `<strong>Transom:</strong> none of the four hulls has an immersed transom. For a hull that has one, the empirical transom term may overlap with the pressure part of the calculated viscous resistance.`))}
      ${sub("vv-quick-cost", "Computational cost", `
        <p>The 16 solutions through Fn 0.260 required 5.3–11.9 core-hours each on a computing cluster, excluding mesh generation. The time on another computer will differ.</p>`)}`, {methods: [QUICK]})}
    ${section("vv-time-domain", NAMES[FULL], `
      <p>The evidence comprises ${campaign.records} computations of the KCS and DTC models, made in July and August 2026: ${campaign.sweep} at the speeds of the measurements, ${campaign.grid} for the grid refinement and ${campaign.additional} additional. They were run from the command line with the calculation used by this application. The speed series used the settings of the Fine mesh.</p>
      ${sub("vv-full-agreement", "Agreement with measurements", `
        ${table("Agreement of Time-domain simulation with measurements", ["Hull", "Cases", "Signed differences", "Signed mean", "Mean absolute"],
          sweeps.map(b => [`${b.hull}, Fn ${b.fn_min.toFixed(3)}–${b.fn_max.toFixed(3)}`, String(b.sample_count), `${signedPercent(b.signed_min_percent)} to ${signedPercent(b.signed_max_percent)}`, signedPercent(b.signed_mean_percent), `${b.mean_absolute_percent.toFixed(2)}%`]))}
        <p>For KCS the small signed mean results from differences of opposite sign at different speeds. The mean absolute difference gives the typical magnitude. Only the six speeds of each series are included.</p>`)}
      ${sub("vv-full-statistics", "Statistical convergence", `
        ${table("Statistical convergence of the force records", ["Measure", ...benchmarks.map(b => b.name), "Total"], [
          ["Force records", ...benchmarks.map(b => String(b.records)), String(campaign.records)],
          ["Stationarity criterion satisfied", ...benchmarks.map(b => `${b.stationarityPassed} of ${b.records}`), `${campaign.stationarityPassed} of ${campaign.records}`],
          [`95% confidence half-width, % of mean ${CT}`, ...benchmarks.map(b => `${rounded(b.ciPercentMin)}–<wbr>${rounded(b.ciPercentMax)}`), `at most ${campaign.precisionLimitPercent} in ${campaign.precisionPassed} of ${campaign.records}`]
        ])}
        <p>Seven records do not satisfy the stationarity criterion of ${link("vv-checks", "Quality checks applied to each case")}. The confidence interval measures the precision of the time average. It excludes mesh, modelling and experimental uncertainty and does not replace the stationarity check.</p>`)}
      ${sub("vv-full-grid", "Grid refinement", `
        <p>Each hull was computed on a coarse, a middle and a fine grid. The convergence ratio is R = (fine − middle) / (middle − coarse).</p>
        ${table("Convergence ratios", ["Hull", "Pressure coefficient C<sub>P</sub>", "Wall-shear coefficient C<sub>Fv</sub>"], benchmarks.map(b => [b.name, rounded(b.pressureRatio), rounded(b.frictionRatio)]))}
        <p>The pressure coefficient decreases monotonically, with a smaller change at each refinement (0 &lt; R &lt; 1). The change in the wall-shear coefficient grows (R &gt; 1), so the wall shear has not converged. No numerical uncertainty can therefore be stated for the total resistance.</p>`)}
      ${sub("vv-full-limits", "Limitations and computational cost", list(
        "The hull is fixed. Sinkage, trim, appendages and propulsion are not represented.",
        "The numerical uncertainty and the modelling error of the total resistance are not established.",
        "The Extra fine mesh has not been compared with measurements.",
        "For 60 s of simulated time at KCS Fn 0.260, the estimated cost on the coarse grid of the refinement study is 954 core-hours."))}`, {methods: [FULL]})}
    ${section("vv-methods", "Comparison of the methods", `
      <div${offered(QUICK)}><p>The table gives the difference in ${CT} of Quick estimate relative to Time-domain simulation at the speeds computed with both, as a percentage of the value from Time-domain simulation. A positive value means that Quick estimate gives the higher resistance. KCS at Fn 0.282 is above its assessed speeds.</p>
      ${versus(QUICK)}</div>
      <p class="reference-note">* The Time-domain force has a relative standard deviation above 5%: ${flagged}. The meshes and the averaging intervals differ between the methods, and the differences include these effects. Time-domain simulation is not a measurement; the comparison with measurements is given in ${link("vv-summary", "Summary")}.</p>`, {methods: [QUICK]})}
    ${section("vv-checks", "Quality checks applied to each case", `
      ${table("Quality checks", ["Check", "Criterion", "Further assessment required"], [
        ["Mesh quality", "Layer coverage and mesh-quality limits are satisfied. Only an accepted mesh can be solved.", "Inspect the mesh and its layers in Visualization."],
        [{row: "Force convergence<br><small>Quick estimate</small>", methods: [QUICK]}, "Between the last two blocks of 1,000 iterations, the total, pressure and shear forces change by less than 0.5% of the total. The 95% half-width is below 1%.", "No estimate is given unless the criterion is satisfied. A converged force does not establish accuracy."],
        [{row: "Wall distance<br><small>Quick estimate</small>", methods: [QUICK]}, `The measured ${YPLUS} is compared with 30–300 over the hull area.`, "Treat the wall shear as less certain where the values are outside this range."],
        [{row: "Range of the method<br><small>Quick estimate</small>", methods: [QUICK]}, "A note appears for a speed below Fn 0.108 or above Fn 0.260, a limited bulb height or an immersed transom.", "Establish whether the hull and its loading resemble one of the test cases."],
        [{row: "Wall distance<br><small>Time-domain simulation</small>", methods: [FULL]}, `The estimated ${YPLUS} at the highest speed is 30–300. Otherwise the case cannot be solved.`, `ITTC 7.5-03-02-04 recommends 30–100. Review the measured ${YPLUS} after the solution.`],
        [{row: "Force stationarity<br><small>Time-domain simulation</small>", methods: [FULL]}, "The averaging interval has at least 100 samples, a standard deviation below 5% of the mean and a drift below 2%.", "Confirm in the force history that the start-up transient is excluded."],
        [{row: "Statistical precision<br><small>Time-domain simulation</small>", methods: [FULL]}, "The 95% confidence half-width of the batch means is at most 5% of the mean.", "Assess the influence of mesh, time step and domain separately."]
      ])}
      <p>A normal end of the solver, low residuals or a narrow confidence interval does not establish the accuracy of the resistance. For a new hull, a measurement at a similar loading and speed is the most reliable check.</p>`)}
    ${section("vv-reduction", "Definitions and data reduction", `
      ${sub("vv-force", "Resistance and coefficients", `
        <p>Half of the symmetric hull is computed. The calculated resistance is twice the magnitude of the mean longitudinal force on this half.</p>
        ${list(
          [QUICK, `<strong>Quick estimate:</strong> the calculated resistance is the viscous resistance, C<sub>V</sub>. The total is C<sub>T</sub> = C<sub>V</sub> + C<sub>W</sub> + C<sub>bulb</sub> + C<sub>TR</sub>, with the empirical terms of ${link("vv-empirical", "Empirical resistance terms")}.`],
          [FULL, "<strong>Time-domain simulation:</strong> the calculated resistance is the total resistance, C<sub>T</sub>."])}
        <p>Coefficients are obtained by dividing by ½ρSU², where ρ is the water density, S the wetted area and U the speed.</p>`)}
      ${sub("vv-averaging", "Averaging", list(
        [QUICK, "<strong>Quick estimate:</strong> the forces are averaged over iterations 3,001–4,000."],
        [FULL, "<strong>Time-domain simulation:</strong> the force is integrated linearly between samples and divided by the duration. Six batches of equal duration give the 95% confidence interval, assuming that they are approximately independent. The speed series are averaged from 30 s, or from 45 s for the 90 s run at KCS Fn 0.108, to the last sample."]))}
      ${sub("vv-area", "Reference area", `
        <p>For KCS the measurements use the static wetted surface with rudder of Tokyo 2015 Case 2.1, S<sub>0</sub> = 0.1803 L<sub>pp</sub>² = 9.552 m². The computed coefficients were normalized with 9.5121 m² and are multiplied by 9.5121 / 9.552 for the comparison, a reduction of 0.42%. The other hulls need no adjustment.</p>`)}
      ${sub("vv-empirical", "Empirical resistance terms", `
        <p>The wave, bulb and transom coefficients C<sub>W</sub>, C<sub>bulb</sub> and C<sub>TR</sub> follow Holtrop and Mennen [6] with the revisions of Holtrop [7]. The hull parameters are measured on the hull below the still waterline at the draught of the case.</p>`, QUICK)}`)}
    ${section("vv-references", "References", `<ol class="reference-sources">
      <li>${external("https://t2015.nmri.go.jp/Instructions_KCS/instruction_KCS.html", "Tokyo 2015 Workshop on CFD in Ship Hydrodynamics, KCS, Case 2.1")}.</li>
      <li>Feng, Y., el Moctar, O., &amp; Schellin, T. E. (2021). Parametric hull form optimization of containerships for minimum resistance in calm water and in waves. <em>Journal of Marine Science and Application</em>, 20(4), 670–693, Tables 6 and 8. ${external("https://doi.org/10.1007/s11804-021-00243-w", "doi:10.1007/s11804-021-00243-w")}</li>
      <li>el Moctar, O., Shigunov, V., &amp; Zorn, T. (2012). Duisburg Test Case: Post-Panamax container ship for benchmarking. <em>Ship Technology Research</em>, 59(3), 50–64. ${external("https://doi.org/10.1179/str.2012.59.3.004", "doi:10.1179/str.2012.59.3.004")}</li>
      <li${offered(QUICK)}>Kim, Y.-H., &amp; Jenkins, D. (1981). Trim and sinkage effects on wave resistance with Series 60, C<sub>B</sub> = 0.60. Report DTNSRDC/SPD-1013-01, David W. Taylor Naval Ship Research and Development Center. ${external("https://apps.dtic.mil/sti/tr/pdf/ADA105972.pdf", "AD-A105972")}</li>
      <li${offered(QUICK)}>Tanaka et al. (1984). <em>Journal of the Kansai Society of Naval Architects, Japan</em>, 195, 61. ${external("https://doi.org/10.14856/kansaiks.195.0_61", "doi:10.14856/kansaiks.195.0_61")}</li>
      <li${offered(QUICK)}>Holtrop, J., &amp; Mennen, G. G. J. (1982). ${external("https://www.marin.nl/en/publications/an-approximate-power-prediction-method", "An approximate power prediction method")}. <em>International Shipbuilding Progress</em>, 29, 166–170.</li>
      <li${offered(QUICK)}>Holtrop, J. (1984). A statistical re-analysis of resistance and propulsion data. <em>International Shipbuilding Progress</em>, 31, 272–276.</li>
    </ol>`)}`;

  const STEPS = [
    [{row: "Method", choice: true}, "Select the calculation method. The tabs from Hull to Visualization then show the settings and cases of that method."],
    ["Hull", "Import an STL or OBJ file, or load the example. Specify the units and the scale, and confirm the bow direction."],
    ["Condition", "Enter the draught or the displaced volume, the water properties and the speeds. Check the waterline and the hull properties in the preview."],
    ["Mesh setup", `${only(FULL, "Time-domain simulation: select the mesh.")} Set the computing resources. <strong>Save</strong> creates one case for each speed.`],
    ["Build mesh", "Build the mesh of the selected case. Review the mesh checks and inspect the mesh in 3D."],
    ["Solve", `${only(FULL, "Time-domain simulation: specify the end time and the save interval in <strong>Solver settings</strong>.")} Start the solution and monitor the force and residual histories.`],
    ["Results", `${only(FULL, "Time-domain simulation: choose <strong>Create analysis</strong> to average the force history.")} Review the resistance and its checks. Export the report or the data.`],
    ["Visualization", "Select <strong>Mesh</strong> or <strong>Results</strong>, then a surface. Save pictures as required."]
  ];
  const help = `
    <div class="section-heading"><div><h1 id="heading-help">How it works</h1></div><div class="heading-actions"><button type="button" class="reference-toggle"></button></div></div>
    <p class="scope-note"><strong>Scope:</strong> ${scopeLinked}</p>
    ${section("help-methods", "Calculation methods", `
      <p>Every method uses OpenFOAM v2412 with the k–ω SST turbulence model. Half of the symmetric hull is computed and its forces are doubled. The hull is held at its draught without sinkage or trim. Propulsion and ship motions are not represented.</p>
      ${table("Calculation methods", ["Item", ...SHOWN.map(key => by(key, NAMES[key]))], [
        ["Flow solution", by(QUICK, "Steady flow of water below the still waterplane (<code>simpleFoam</code>)"), by(FULL, "Water and air in physical time (<code>interFoam</code>)")],
        ["Waves", by(QUICK, "Not computed. Wave, bulb and transom resistance are added by the empirical method of Holtrop and Mennen."), by(FULL, "Computed")],
        ["Mesh", by(QUICK, "Prescribed"), by(FULL, "Fine or Extra fine")],
        ["Resistance", by(QUICK, "Mean of iterations 3,001–4,000, with the empirical terms"), by(FULL, "Mean of the force history over a selected interval")],
        ["Flow results", by(QUICK, "Pressure, wall shear and velocity below the still waterplane"), by(FULL, "Pressure, wall shear, velocity, free surface and animation")],
        ["Stopped solution", by(QUICK, "Must be repeated from the start"), by(FULL, "Can be continued from a complete saved time")]
      ])}
      <p>The accuracy, range and computational cost of the methods are given in <a href="#panel-validation">${evidencePage}</a>.</p>`, {open: true})}
    ${section("help-procedure", "Procedure", `
      ${table("Procedure", ["Tab", "Action"], STEPS)}
      <p>One mesh build or solution runs at a time, and further requests wait in a queue. The tabs from Build mesh to Visualization list the cases that are ready for that tab. A case uses the settings saved for it; saving does not start a calculation.</p>`)}
    ${section("help-input", "Input data", `
      ${sub("help-geometry", "Hull geometry", list(
        "<strong>Surface:</strong> a symmetric hull in STL or OBJ format, as a full hull or as the half at y ≤ 0. The application detects which it is.",
        "<strong>Axes:</strong> x along the hull, z upwards, the centreplane at y = 0 and the keel at z = 0. The prepared hull has its bow towards +x and its waterline at z = 0.",
        "<strong>Bow direction:</strong> it is determined from the shape and marked <strong>detected</strong>. Select the other direction only if it is incorrect. For a hull with similar ends, such as the Wigley example, the direction must be selected.",
        "<strong>Keel:</strong> if the lowest point of the hull is not at z = 0, Condition states its position. <strong>Move the keel to z = 0</strong> corrects the hull used in the case. The file is not changed."))}
      ${sub("help-condition", "Scale, loading and speed", list(
        "<strong>Scale ratio:</strong> use 1 : 1 if the file has the size to be simulated. For a 200 m ship as a 5 m model, use 1 : 40 and enter the condition at model size. Results apply to the simulated size and are not extrapolated to full scale.",
        "<strong>Loading:</strong> enter the draught above the keel or the displaced volume; the other is calculated. The initial draught of 60% of the hull height is only a starting value.",
        "<strong>Reference length Lpp:</strong> the Froude number is based on this length. If it is left blank, the waterline length at the draught is used.",
        "<strong>Speeds:</strong> the highest speed determines the size of the domain for every case of the list.",
        "<strong>First calculation:</strong> a model length of 4–7 m is recommended, for example the Wigley hull at 1 : 2 (5 m)."))}
      ${sub("help-limits", "Input limits", `
        ${table("Input limits", ["Input", "Limit"], [
          ["Hull file", "STL or OBJ, up to 64 MiB. The preview may be reduced to 150,000 triangles; the calculation uses the original surface."],
          ["Units and scale", "Metres, centimetres or millimetres; scale 1 : 1 or a larger denominator"],
          ["Model length", `No fixed upper limit${only(FULL, `(Time-domain simulation: within the check of ${YPLUS}, ${link("help-yplus", "Wall distance")})`)}`],
          ["Speeds", "1–12 different positive values, as Fn or in m/s"],
          ["Processes", "1–256; the practical number depends on the processors, the memory and the mesh"]
        ])}
        <p>Acceptance of an input does not establish the accuracy of its result.</p>`)}`)}
    ${section("help-mesh", "Mesh and computing resources", `
      ${sub("help-mesh-types", "Mesh", list(
        [QUICK, "<strong>Quick estimate:</strong> the mesh is prescribed. It ends at the still waterplane, has a uniform refinement on the wetted hull and eight layers along it."],
        [FULL, "<strong>Time-domain simulation:</strong> <strong>Fine</strong> is the standard mesh. <strong>Extra fine</strong> is intended for a study of mesh sensitivity and requires more memory and time. <strong>Coarse</strong> is a check of the geometry and cannot be solved."],
        "A mesh is accepted when its checks are satisfied. <strong>Mesh accepted · reused</strong> means that an accepted mesh is used again without a new build."))}
      ${sub("help-yplus", `Wall distance ${YPLUS}`, `
        <p>${YPLUS} is the height of the first cell above the hull in wall units. The wall treatment is intended for values of 30–300. ITTC 7.5-03-02-04 recommends 30–100.</p>
        ${list(
          [QUICK, "<strong>Quick estimate:</strong> Results gives the measured values. A value outside the range does not prevent the solution, but the wall shear is less certain."],
          [FULL, "<strong>Time-domain simulation:</strong> Mesh setup estimates the value for the model length and the highest speed. A case can be solved only if the estimate is 30–300. For a model of 4–7 m at Fn 0.10–0.30, the Fine mesh gives an estimate of 30–100."])}`)}
      ${sub("help-resources", "Computing resources", `
        <p><strong>Automatic</strong> selects the number of processes from the detected processors and memory. A larger number is not always faster. The estimate is checked against the accepted mesh before a new solution, and fewer processes may then be used. A manual number applies to the cases saved while it is selected.${only(FULL, "A continued solution keeps the number of processes of its saved fields.")}</p>`)}`)}
    ${section("help-solution", "Solution control", `
      ${sub("help-saved-fields", "Duration and saved fields", list(
        [QUICK, "<strong>Quick estimate:</strong> the solution has 4,000 iterations. The two most recent saved iterations are kept for Visualization."],
        [FULL, "<strong>Time-domain simulation:</strong> <strong>Simulation end time</strong> is the simulated time, not the computing time. <strong>Save fields every</strong> must divide it exactly. The five most recent sets of flow fields are kept; earlier sets are deleted to limit disk use. A shorter interval therefore covers a shorter period."],
        "The force and residual histories are kept completely."))}
      ${sub("help-stop", "Stopping, continuing and restarting", list(
        [QUICK, "<strong>Quick estimate:</strong> <strong>Stop</strong> ends the solution. No estimate is given, and the solution cannot be continued. <strong>Start fresh solve</strong> repeats it on the accepted mesh. A surface may still be displayed for diagnosis."],
        [FULL, "<strong>Time-domain simulation:</strong> <strong>Stop</strong> saves the current time step before the solver ends, which can take several minutes. <strong>Stop now</strong> ends it immediately, and the step being saved may be lost."],
        [FULL, "<strong>Continue saved solution</strong> extends a run from its latest complete saved time. <strong>Start fresh solve</strong> begins at 0 s on the accepted mesh. For a case that was continued, new solver settings are required first."]))}
      ${sub("help-interruption", "Interruption and closing", list(
        "After a shutdown or restart of the computer, choose <strong>Recover interrupted case</strong> where it is offered. This checks the saved data and does not start the solver.",
        "Closing the window does not stop a running calculation. <strong>Close application</strong> stops it after confirmation.",
        [FULL, "During a Time-domain simulation, <strong>Save, then close</strong> saves the current time step first."],
        "Close the application before installing an update."))}`)}
    ${section("help-results", "Results", `
      ${sub("help-averaging", "Averaging and convergence", list(
        [QUICK, "<strong>Quick estimate:</strong> the forces are averaged over iterations 3,001–4,000. The estimate is given only if the total, pressure and shear forces have converged. The notes above the values identify a condition that requires attention."],
        [FULL, "<strong>Time-domain simulation:</strong> <strong>Create analysis</strong> averages the force history. If <strong>Average from</strong> is blank, the last 50% of the record is used. Select a later start if the start-up transient is still present. <strong>Provisional</strong> marks the result of a short, stopped or failed run."],
        `The criteria are given in <a href="#vv-checks">${evidencePage}</a>.`))}
      ${sub("help-coefficients", "Resistance coefficients", `
        <p>Coefficients are resistances divided by ½ρSU² at the simulated size, where ρ is the water density, S the wetted area and U the speed. Labels with <strong>×10³</strong> show the coefficient multiplied by 1,000.</p>
        ${table("Resistance coefficients", ["Symbol", "Quantity"], [
          [CT, `Total resistance.${only(QUICK, "Quick estimate: C<sub>T</sub> = C<sub>V</sub> + C<sub>W</sub> + C<sub>bulb</sub> + C<sub>TR</sub>")}`],
          [{row: "C<sub>V</sub>", methods: [QUICK]}, "Calculated viscous resistance: wall shear and viscous pressure"],
          [{row: "C<sub>W</sub>, C<sub>bulb</sub>, C<sub>TR</sub>", methods: [QUICK]}, "Empirical wave, bulb and immersed-transom resistance. The column of C<sub>bulb</sub> in results.csv is C_B"],
          [{row: "C<sub>P</sub>, C<sub>Fv</sub>", methods: [FULL]}, "Pressure and wall-shear parts of the calculated resistance"],
          ["C<sub>F</sub>", "Friction line of ITTC-1957"],
          [{row: "1 + k", methods: [QUICK]}, "Form factor of Quick estimate, C<sub>V</sub> / C<sub>F</sub>"],
          [{row: "C<sub>R</sub>", methods: [FULL]}, "Residuary resistance, C<sub>T</sub> − C<sub>F</sub>. If a form factor k is supplied, C<sub>T</sub> − (1 + k)C<sub>F</sub> is given as an estimate of the wave resistance C<sub>W</sub>."]
        ])}`)}
      ${sub("help-plots", "Plots", list(
        "Drag a rectangle or use Ctrl + scroll to zoom, and Shift + drag to pan.",
        "<strong>Adjust axes and scale</strong> sets the axis limits, a linear or logarithmic scale and the position of the legend. <strong>Fit Y to visible range</strong> adapts the vertical axis.",
        [FULL, "<strong>Analysis interval</strong> shows the averaged part of the force history. <strong>Full history / follow data</strong> shows the complete record."],
        "<strong>Speed sweep</strong> plots the results of the speeds that were saved together.",
        "These settings do not change the results."))}
      ${sub("help-reports", "Reports and data export", `
        <p>Each analysis is saved with its case. To export it later, select the case and the analysis in <strong>Results to inspect</strong>. No new solution is required.</p>
        ${table("Exports", ["Export", "Contents"], [
          ["Export report (PDF)", "Main results with a picture, then the hull, the inputs, the resistance, the force history, the computed flow, the checks, the method and the record of the analysis"],
          ["Report as web page (HTML)", "The same report for use with a screen reader, with the figures described and the hull given in tables. The PDF is not tagged."],
          ["Export CSV", "Summary of the analysis"],
          ["Export full history", "Complete force history"],
          [{row: "Reproduction bundle", methods: [FULL]}, `Inputs, force histories and analyses with their checksums, for repeating the analysis or preparing the calculation again.${only(QUICK, "Not available for Quick estimate.")}`]
        ])}
        <p><strong>Save results</strong> stores the report, the web page and both CSV files in the folder of the case. The flow fields are not included in any export.</p>`)}`)}
    ${section("help-visualization", "Visualization", `
      ${sub("help-surfaces", "Surfaces and quantities", `
        ${table("Surfaces and quantities", ["Selection", by(QUICK, NAMES[QUICK]), by(FULL, NAMES[FULL])], [
          ["Mesh", by(QUICK, "Hull below the still waterline, waterplane, or both"), by(FULL, "Boundary surfaces; hull with the mesh at the waterplane")],
          ["Results on the hull", by(QUICK, `Pressure, ${YPLUS} and skin friction. The hull above the waterline is shown in grey and is not calculated.`), by(FULL, `Pressure, reduced pressure, water fraction and ${YPLUS}, as saved`)],
          ["Results in the flow", by(QUICK, "Pressure and flow speed on the centreplane and the waterplane"), by(FULL, "Pressure, flow speed and water fraction on the centreplane; wave elevation of the free surface, with or without the hull")],
          ["Saved results", by(QUICK, "The two most recent saved iterations, after the solution has ended"), by(FULL, "Complete saved times, also during the solution")],
          ["Animation", by(QUICK, "Not available"), by(FULL, "Free surface of the last 10 s, if <strong>Save the free surface for an animation</strong> was selected before the solution")]
        ])}
        <p><strong>Refresh saved surfaces</strong> updates the list. Large surfaces may be reduced for display, as stated below the picture.</p>`)}
      ${sub("help-views", "Views, axes and pictures", list(
        "Drag to rotate, scroll to zoom, and use Shift + drag or right-drag to pan. Views open with the bow on the left.",
        "The axes in the corner turn with the view: x points towards the bow, y to port and z upwards. A plane view shows the two axes in its plane. In Hull and Condition the axes are those of the hull file.",
        "The hull and the flow are symmetric about y = 0. Mesh, Results and Animation show the computed half (y ≤ 0) as its mirror image, so that its outer side faces the viewer with the bow on the left. <strong>Mirror across centreplane</strong> adds the other half to the picture.",
        "On the free surface, the colour varies across each displayed triangle with the height of its corners. This changes the picture only, not the saved solution. Animation has the same colours and one scale for all frames.",
        "With polygon edges off, the hardware view of the hull and water shows the nearest sheet of water where the free surface folds. Turn on <strong>Show polygon edges</strong> to inspect the overlap.",
        "<strong>Save picture</strong> creates a PNG with the case, surface, colour scale and axes."))}`)}
    ${section("help-files", "Project files", `
      ${sub("help-saving", "Saving and backup", list(
        "<strong>Save</strong> in Hull and Condition stores the settings in the project file. In Mesh setup it also creates the cases. Unsaved changes are lost when the window is closed or reloaded.",
        "Mesh and solver output is saved automatically.",
        "<strong>Project file location</strong> opens the folder of the project. The project file contains settings and case locations only. The meshes and results are stored separately in the Linux workspace of the application. For a complete backup, copy the whole workspace folder while no calculation is running."))}
      ${sub("help-removing", "Removing and deleting cases", list(
        "<strong>Remove case</strong> hides a case and keeps its data. <strong>Restore</strong> in Build mesh returns it to the lists.",
        "<strong>Delete permanently</strong> erases the data of the case after confirmation. This cannot be undone."))}
      ${sub("help-case-files", "Folder structure", `
        <p><strong>Open solver files</strong> in Solve opens the solver folder of the selected case, also during a run.</p>
        ${table("Solver folder", ["Item", "Contents"], [
          ["<code>constant</code>", "Mesh and material data"],
          ["<code>system</code>", "Numerical settings. Change them only in the application; files changed directly may prevent the verification of a saved solution."],
          ["<code>0</code>", "Initial conditions"],
          ["Numbered folders", `Velocity, pressure and other saved fields.${only(QUICK, "Quick estimate: numbered by iteration.")}${only(FULL, "Time-domain simulation: numbered by simulated time; the latest may be incomplete during a run.")}`],
          ["<code>processor0</code>, …", "Parts of the fields of a parallel run. Keep them together."],
          ["<code>postProcessing</code>", `Force and residual histories, ${YPLUS} and surfaces`]
        ])}
        <p>Do not move or edit files while a case is running.</p>`)}`)}
    ${section("help-support", "Support", `
      ${sub("help-errors", "Errors and diagnostics", list(
        "Follow the action stated with the message. If the problem remains, send a diagnostic report to <a href=\"mailto:feedback@opennaoe.org\">feedback@opennaoe.org</a> with the version, the action attempted and the message.",
        "<strong>Mesh or solution:</strong> select the case in Build mesh or Solve and choose <strong>Save diagnostics</strong> below its log.",
        "<strong>Installation:</strong> in HullCFD Setup, choose <strong>Show log</strong> and keep a copy of the latest log. <strong>Installation help</strong> in Setup describes installation, restart and repair.",
        "Review the report before sending it. It can contain a Windows user name, local paths and case names. Nothing is sent automatically."))}
      ${sub("help-verify", "Verification of the download", `
        <p>Compare the SHA-256 checksum of the installation ZIP with the value published for that download on opennaoe.org. For an archived version it is also given in its Zenodo record.</p>
        ${table("Checksum commands", ["System", "Command"], [
          ["Windows", "<code>certutil -hashfile &lt;file&gt; SHA256</code>"],
          ["macOS", "<code>shasum -a 256 &lt;file&gt;</code>"],
          ["Linux", "<code>sha256sum &lt;file&gt;</code>"]
        ])}
        <p>Equal values confirm that the ZIP is the one supplied. The setup program of a released version is signed, and Windows shows its publisher. Setup verifies the application before installation.</p>`)}`)}`;

  // The pages as shown: what belongs only to methods that are not offered is taken out, the sections are numbered,
  // a reference to a section gets its number, and one button opens or closes every section.
  window.createShipCFDReference = (root, available) => {
    for (const name of ["validation", "help"]) {
      const page = root.querySelector("#panel-" + name);
      for (const element of [...page.querySelectorAll("[data-offered]")])
        if (!element.dataset.offered.split(" ").some(method => available.includes(method))) element.remove();
      if (available.length < 2) for (const element of page.querySelectorAll("[data-choice]")) element.remove();
      const all = [...page.querySelectorAll("details")], button = page.querySelector(".reference-toggle");
      page.querySelectorAll(":scope > .reference-section").forEach((part, major) => {
        const numbered = (heading, text) => { const mark = document.createElement("span"); mark.className = "reference-number"; mark.textContent = text; heading.prepend(mark, " "); };
        numbered(part.querySelector("h2"), String(major + 1));
        part.querySelectorAll("h3").forEach((heading, minor) => numbered(heading, `${major + 1}.${minor + 1}`));
      });
      const label = () => { const open = all.every(part => part.open); button.textContent = open ? "Collapse all" : "Expand all"; button.setAttribute("aria-expanded", String(open)); };
      button.addEventListener("click", () => { const open = !all.every(part => part.open); all.forEach(part => { part.open = open; }); label(); });
      all.forEach(part => part.addEventListener("toggle", label));
      label();
      // Printed pages have every section open; the screen then returns to what the reader had open.
      let before = null;
      addEventListener("beforeprint", () => { before ??= all.map(part => part.open); all.forEach(part => { part.open = true; }); });
      addEventListener("afterprint", () => { before?.forEach((open, k) => { all[k].open = open; }); before = null; });
    }
    for (const link of root.querySelectorAll("#panel-validation a.section-ref,#panel-help a.section-ref")) {
      const number = root.querySelector(link.getAttribute("href"))?.querySelector(".reference-number")?.textContent;
      if (number) link.textContent = "Section " + number;
    }
  };
  window.shipcfdKnowledgeData = {benchmarks, campaign, sweeps, comparison, limits};
  window.shipcfdKnowledgeHTML = {validation, help};
})();

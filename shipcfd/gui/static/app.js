// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
(() => {
  "use strict";
  window.shipCFDMemoryWarning=resources=>{
    if(resources?.execution_block)return resources.execution_block;
    const bytes=resources?.memory_available_bytes;
    if(!Number.isFinite(bytes)||bytes<0||bytes>=7.3e9)return "";
    return `Low available memory: ${(bytes/1024**3).toFixed(1)} GiB is below the archived solve reference of 7.3 GB (6.8 GiB). The solve may run slowly or fail. Free memory or use a computer with more available memory before starting; leave room for Windows and other applications. This reference is not a prediction for your hull.`;
  };
  // What the lowest part of a hull is. xz holds the x and z of the three vertices of every face of the
  // file, lo and hi its bounds. The surface is cut at 100 stations along x, and each station has the lowest z of
  // the surface there: of the faces that cross its plane, not of the vertices near it, so that the answer does
  // not depend on how a surface is divided into faces. The bottom is the median of these over the middle 60% of
  // the length. If the lowest point of the hull is within a band of 0.1% of its depth of that level, the lowest
  // part is the bottom itself ("bottom"), and "share" is the part of the length that lies in the band above the
  // lowest point. Otherwise it is a local part ("local"): "below" is how far the lowest point is below the
  // bottom, and "from" and "to" are the x of the lowest points themselves, the vertices within the band above
  // the lowest one. A surface of flat faces has its lowest point at a vertex, so this is where the part that
  // reaches the lowest level is, however narrow it is and whatever else lies below the bottom; the stations
  // are not used for it, since a narrow part can lie between two of them. This describes the file for the
  // user. It cannot tell which reference a draught uses, so no correction of a draught is derived from it.
  // Lengths are in the file's units.
  window.shipCFDKeelShape = (xz, lo, hi) => {
    const stations = 100, length = hi[0] - lo[0], depth = hi[2] - lo[2];
    if (!(length > 0) || !(depth > 0) || xz.length < 6) return null;
    const lowest = new Array(stations).fill(Infinity), step = length / stations;
    for (let i = 0; i + 5 < xz.length; i += 6) {
      const x = [xz[i], xz[i + 2], xz[i + 4]], z = [xz[i + 1], xz[i + 3], xz[i + 5]];
      const first = Math.max(0, Math.ceil((Math.min(x[0], x[1], x[2]) - lo[0]) / step - .5));
      const last = Math.min(stations - 1, Math.floor((Math.max(x[0], x[1], x[2]) - lo[0]) / step - .5));
      for (let k = first; k <= last; k++) {
        const plane = lo[0] + (k + .5) * step;
        for (let e = 0; e < 3; e++) {
          const x0 = x[e], x1 = x[(e + 1) % 3], z0 = z[e], z1 = z[(e + 1) % 3];
          if ((x0 - plane) * (x1 - plane) > 0) continue;
          const cut = x0 === x1 ? Math.min(z0, z1) : z0 + (plane - x0) / (x1 - x0) * (z1 - z0);
          if (cut < lowest[k]) lowest[k] = cut;
        }
      }
    }
    const cut = lowest.filter(Number.isFinite).length;
    const middle = lowest.slice(Math.round(.2 * stations), Math.round(.8 * stations)).filter(Number.isFinite).sort((a, b) => a - b);
    if (!middle.length) return null;
    const bottom = middle[Math.floor(middle.length / 2)], band = 1e-3 * depth, below = bottom - lo[2];
    const local = below > band;
    if (!local) return {kind: "bottom", bottom, below: 0, share: lowest.filter(z => z <= lo[2] + band).length / cut, from: null, to: null};
    let from = Infinity, to = -Infinity;
    for (let i = 0; i + 1 < xz.length; i += 2) if (xz[i + 1] <= lo[2] + band) { from = Math.min(from, xz[i]); to = Math.max(to, xz[i]); }
    return {kind: "local", bottom, below, share: 0, from, to};
  };
  window.startShipCFD = async bridge => {
    const root = document.getElementById("shipcfd-app");
    const $ = id => root.querySelector(`#${id}`);
    const all = selector => root.querySelectorAll(selector);
    const chrome = $("app-chrome");
    const measureBottom = () => root.style.setProperty("--app-chrome-bottom", `${Math.max(0, Math.ceil(chrome.getBoundingClientRect().bottom))}px`);
    const measureChrome = () => {
      root.style.setProperty("--app-chrome-height", `${Math.ceil(chrome.getBoundingClientRect().height)}px`);
      measureBottom();
    };
    measureChrome();
    new ResizeObserver(measureChrome).observe(chrome);
    let bottomQueued = false;
    window.addEventListener("scroll", () => { if (!bottomQueued) { bottomQueued = true; requestAnimationFrame(() => { bottomQueued = false; measureBottom(); }); } }, {passive: true});
    let triangles = [], asset = null, selected = "hull", prepared = [];
    let yaw = -0.32, pitch = 1.08, drag = null, busy = false, dirty = false;
    let hullZoom = 1, hullPan = [0, 0], inputBounds = null, keelShape = null, coresChosen = false, meshRequest = null;
    let assetEpoch = 0;
    let jobs = [], runtime = null, jobBusy = false, connected = false, lastStateAt = null, pendingRequest = null;
    let meshEstimates = {}, appClosing = false, restoredProject = false, connectionFailed = false;
    let resolvedDraft = null, latestState = {}, lastSpeedUnit = "fn";
    let hydrostatics = null, hydroSerial = 0, hydroTimer = null;
    // the model length checked at the last save, the bow found from the hull shape,
    // and the draught last suggested from the hull's height.
    let savedLength = null, bow = {status:"idle"}, bowSerial = 0, bowTimer = 0, bowRunning = false, bowAgain = false, lastSuggested = null, stateLoaded = false;
    // Live regions are rewritten only when their text changes, so that they are not announced again.
    const setText = (element, text) => { if (element.textContent !== text) element.textContent = text; };
    // with the Fine mesh, a length of 4–7 m keeps the estimated y+ within ITTC 7.5-03-02-04's 30–100 for
    // Fn 0.10–0.30 in fresh or sea water at 5–30 °C (shipcfd.domain.compute_domain).
    const LENGTH_RANGE = [4, 7], DRAUGHT_FRACTION = .6;
    let exampleScale = null;   // the scale the example's draught and length were last set for; null for a user's hull
    const draftFields = ["file-unit","scale-denominator","orientation","trust-declared-orientation","draught","volume","length","area","beam","form-factor","rho","nu","water-type","water-temperature","speed-unit","speeds","mesh-preset","cores","process-mode","keel-to-z0"];
    const draftChoices = ["trust-declared-orientation","keel-to-z0"];
    let savedDraftKey = null, preparedDraftKey = null, draftSavedAt = "", navigationPending = false;
    const previewCanvases = [$("hull-view"), $("condition-view")];
    const number = id => Number($(id).value);
    // A choice between two or three options is a group of radio buttons. Its value stays in
    // one hidden input with the id the rest of the page reads and sets, so that a value set by the
    // page (a restored project, the detected bow) also moves the mark. As a list did, the input
    // takes only a value that one of its options has; any other leaves no option marked.
    const choiceOptions = id => [...all(`input[type="radio"][name="${id}"]`)];
    for (const id of ["file-unit", "orientation", "speed-unit", "mesh-preset", "residual-mode", "method"]) {
      const field = $(id), options = choiceOptions(id), own = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
      const mark = () => options.forEach(option => { option.checked = option.value === own.get.call(field); });
      Object.defineProperty(field, "value", {configurable: true, get: () => own.get.call(field),
        set: value => { const text = String(value ?? ""); own.set.call(field, options.some(option => option.value === text) ? text : ""); mark(); }});
      options.forEach(option => option.addEventListener("change", () => {
        if (!option.checked) return;
        own.set.call(field, option.value);
        options.forEach(other => { other.setCustomValidity(""); other.removeAttribute("aria-invalid"); });
        for (const type of ["input", "change"]) field.dispatchEvent(new Event(type, {bubbles: true}));
      }));
      mark();
    }
    const focusChoice = id => (choiceOptions(id).find(option => option.checked) || choiceOptions(id)[0])?.focus();
    // The calculation method. Where the page offers more than one, Method is its first
    // page, the choice is part of the saved setup, and the other pages open once a method is chosen.
    for (const name of ["validation", "help"]) $("panel-" + name).innerHTML = window.shipcfdKnowledgeHTML?.[name] || "";
    const methodsUI = window.createShipCFDMethods(root, {demo: bridge.demo, changed: () => {
      meshFeedback("");
      if (asset) { updateSaveStatus(); updateSpeeds(); scheduleMeshEstimate(); }
      viewUI.syncMethod();
      // The lists of the working pages have the cases of the method chosen.
      if (connected && latestState) { resultsUI.update(latestState); viewUI.update(latestState); showRuns(prepared); }
      if (connected) updateRuntimeNotice();
    }});
    // Include the method in comparisons even when a previous choice is unavailable.
    // Saving with only the legacy method still uses the original draft format.
    draftFields.push("method");
    const quickCase = run => run?.method === "quick_estimate";
    const display = value => Number.isFinite(value) ? value.toLocaleString("en", {maximumSignificantDigits: 4}) : "—";
    // A notice is blue; the answer to something the user just asked for (a stop, a start, a
    // save of settings) has its own colour, and a refusal is amber.
    const notify = (message, error = false, action = false) => {
      $("notice").textContent = message;
      $("notice").setAttribute("role", error ? "alert" : "status");
      $("notice").classList.toggle("error", error);
      $("notice").classList.toggle("action", action && !error);
      $("notice").hidden = !message;
    };
    // Keep action feedback with the action and with its resulting mesh progress.
    // The page-wide notice can be above the viewport on a tall setup page.
    const meshFeedback = (message, error = false, reveal = true) => {
      for (const id of ["mesh-action-status", "mesh-build-status"]) {
        $(id).textContent = message;
        $(id).setAttribute("role", error ? "alert" : "status");
        $(id).classList.toggle("error", error);
        $(id).classList.toggle("progress", Boolean(message) && busy && !error);
        $(id).hidden = !message || (id === "mesh-build-status" && casesUI.stage() !== "mesh");
      }
      if (message && reveal) requestAnimationFrame(() => {
        const target = selected === "mesh" ? $("mesh-action-status") : selected === "run" ? $("mesh-build-status") : null;
        target?.scrollIntoView({block:"nearest"});
      });
    };
    root.addEventListener("input", () => notify(""), true);
    root.addEventListener("change", () => notify(""), true);
    root.addEventListener("click", event => { if (event.target.closest("button")) notify(""); }, true);
    const caseName = window.shipcfdCaseName;
    let solverTarget = null, draftSolver = {end_time:60, write_interval:1};
    const continuationRecords = new Map();
    let continuationRun = "", continuationSelected = "";
    const resultsUI = window.createShipCFDResults(root, bridge, notify, showFolder, methodsUI);
    // the shared page frame of contents panel, Dark theme switch and links within the page
    window.createShipCFDFrame?.(root, {show: (name, stage) => navigate(name, stage)});
    const viewUI = window.createShipCFDViewPanel(root, bridge, methodsUI);
    new ResizeObserver(()=>root.style.setProperty("--bottom-dock-height", $("bottom-dock").getBoundingClientRect().height+"px")).observe($("bottom-dock"));
    // A page's row of actions stands at the foot of the window also when the page is short: the
    // page is made at least as tall as the room between the title and the footer line.
    const pageRoom = () => { const main = root.querySelector("main"), style = getComputedStyle(main), top = root.querySelector(".app-chrome")?.getBoundingClientRect().height || 0; root.style.setProperty("--page-room", Math.max(0, innerHeight - top - $("bottom-dock").getBoundingClientRect().height - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom)) + "px"); };
    for (const element of [root.querySelector(".app-chrome"), $("bottom-dock")]) if (element) new ResizeObserver(pageRoom).observe(element);
    addEventListener("resize", pageRoom); pageRoom();
    const section = (name, stage, scroll = false) => {
      // A page that needs a method is not opened before one is chosen, whatever asked for it.
      const refused = methodsUI.locked(name);
      if (refused) { name = methodsUI.first; stage = undefined; }
      notify(refused ? methodsUI.message : "", refused);
      const previous=selected;
      selected = name;
      if (name === "run" && stage) casesUI.select(undefined, stage);
      if (name !== "run" && $("continuation-dialog").open) $("continuation-dialog").close();
      all("main>section").forEach(panel => { panel.hidden = panel.id !== `panel-${name}`; });
      $("mesh-build-status").hidden = name !== "run" || casesUI.stage() !== "mesh" || !$("mesh-build-status").textContent;
      all("nav button").forEach(button => {
        if (button.dataset.section === name && (name !== "run" || button.dataset.stage === casesUI.stage())) button.setAttribute("aria-current", "step");
        else button.removeAttribute("aria-current");
      });
      if (scroll) requestAnimationFrame(() => { measureChrome(); $("panel-" + name).scrollIntoView({block:"start"}); });
      if (name === "hull" || name === "condition") requestAnimationFrame(draw);
      if (name === "condition") { updateSpeeds(); scheduleHydrostatics(); }
      if (name === "mesh" || name === "hull") refreshCaseName();
      // Mesh setup needs the length the case will use; after a change of the hull it is checked again.
      if (name === "mesh") { if (!hydrostatics && !declaredLength()) void refreshHydrostatics(); else scheduleMeshEstimate(); }
      if(name==="results"&&previous==="run"&&casesUI.selected())resultsUI.select(casesUI.selected());
      if(name==="viewer"&&previous==="run"&&casesUI.selected())viewUI.select(casesUI.selected(),undefined,true);
      if (name === "viewer") viewUI.open(); else viewUI.hide();
      if (name === "results" || name === "run") requestAnimationFrame(() => {resultsUI.redraw();drawSetup();});
    };
    const casesUI = window.createShipCFDCases(root, {
      methodsUI,
      select: (run, stage) => { notify(""); $("mesh-save-status").hidden=true; $("setup-run").value = run?.run_id || ""; drawSetup(); showRuns(prepared); if (selected === "run") all('nav [data-section="run"]').forEach(b => { if (b.dataset.stage === stage) b.setAttribute("aria-current", "step"); else b.removeAttribute("aria-current"); }); if (stage === "solve") void resultsUI.live(latestState, run?.run_id); else void resultsUI.live(latestState, null); },
      action: operate, configure: openSolver, continuation: openContinuation,
      remove: removeCase, restore: restoreCase, purge: purgeCase,
      openSolverFiles: openSolverFiles,
      view: run => { viewUI.select(run.run_id, "mesh"); section("viewer"); }
    });
    all("[data-section]").forEach(button => button.addEventListener("click", () => void navigate(button.dataset.section, button.dataset.stage)));
    if (methodsUI.choice) section(methodsUI.first);
    // A step is checked with the browser's constraint validation before Continue leaves it. Rules that
    // min/max cannot state (a value above zero, draught or volume, the speed list) are set as custom
    // validity, and every message names the field as the page labels it, with what to enter.
    const rule = (id, value) => {
      const blank = value.trim() === "", v = Number(value);
      switch (id) {
        case "orientation": return blank ? "Bow direction: choose the end where the bow is in your file." : "";
        case "scale-denominator": return v >= 1 ? "" : "Scale ratio: enter 1 or larger after “1 :”; 1 keeps the size of the file.";
        case "draught": return blank ? ($("volume").value.trim() ? "" : "Draught T: enter the draught, or leave it blank and enter the displaced volume ∇.") : v > 0 ? "" : "Draught T: enter a value greater than zero.";
        case "volume": return blank || v > 0 ? "" : "Displaced volume ∇: enter a value greater than zero, or leave it blank.";
        case "length": return blank || v > 0 ? "" : "Reference length Lpp: enter a value greater than zero, or leave it blank to use the computed waterline length.";
        case "area": return blank || v > 0 ? "" : "Wetted area S: enter a value greater than zero, or leave it blank to compute it.";
        case "beam": return blank || v > 0 ? "" : "Waterline beam B: enter a value greater than zero, or leave it blank to compute it.";
        case "rho": return !blank && v > 0 ? "" : "Water density: enter a value greater than zero, in kg/m³.";
        case "nu": return !blank && v > 0 ? "" : "Kinematic viscosity: enter a value greater than zero, in m²/s.";
        case "form-factor": return !blank && v >= 0 ? "" : "Form factor k: enter zero or a positive value; use 0 if it is not known.";
        case "water-temperature": return !blank && v >= 0 && v <= 40 ? "" : "Water temperature: enter a value from 0 to 40 °C.";
        case "speeds": try { speeds(); return ""; } catch (error) { return "Speed values: " + error.message; }
        case "case-name": { const name = value.trim(); return !caseNameEdited || blank || (caseNamePattern.test(name) && !name.endsWith(".") && !windowsReserved.test(name.split(".")[0])) ? "" : "Case name: use up to 64 letters, digits, _ . + or -, starting with a letter."; }
        case "cores": return Number.isInteger(v) && v >= 1 && v <= 256 ? "" : "Parallel CPU processes (MPI): enter a whole number from 1 to 256.";
        case "mesh-preset": return ["coarse", "fine-fs-coarse", "extra-fine"].includes(value) ? "" : "Choose a mesh resolution: Coarse for a geometry check, or Fine or Extra fine for a flow solution.";
        default: return "";
      }
    };
    const fieldName = field => {
      const label = root.querySelector(`label[for="${field.id}"]`)?.cloneNode(true);
      label?.querySelectorAll(".unit,.tag").forEach(part => part.remove());
      return label?.textContent.trim().replace(/\s+/g, " ") || field.id;
    };
    const stepReady = name => {
      const panel = $("panel-" + name);
      if (!panel || !["hull", "condition", "mesh"].includes(name)) return true;
      if (name === "hull" && !asset) { notify("Hull file: choose an STL or OBJ file, or choose Use Wigley example hull (OBJ format).", true); $("hull-file").focus(); return false; }
      for (const field of panel.querySelectorAll("input,select,textarea")) {
        if (field.type === "file" || !field.willValidate) continue;
        const group = field.closest("[data-methods]");
        if (group && !group.dataset.methods.split(/\s+/).includes(methodsUI.value())) continue;
        // a group of radio buttons is checked by the rule of its choice, on the group's first button
        if (field.type === "radio") { field.setCustomValidity(field === choiceOptions(field.name)[0] && $(field.name) ? rule(field.name, $(field.name).value) : ""); }
        else field.setCustomValidity(field.validity.badInput ? "" : rule(field.id, field.value));
        if (field.checkValidity()) continue;
        field.setAttribute("aria-invalid", "true");
        for (let d = field.closest("details"); d; d = d.parentElement?.closest("details")) d.open = true;
        if ($("panel-" + name).hidden) section(name, undefined, false);
        field.focus();
        field.reportValidity();
        notify(field.validity.customError ? field.validationMessage : `${fieldName(field)}: ${field.validationMessage}`, true);
        return false;
      }
      return true;
    };
    for (const eventName of ["input", "change"]) root.addEventListener(eventName, event => {
      if (event.target.validity?.customError) event.target.setCustomValidity("");
      event.target.removeAttribute("aria-invalid");
      if (!busy && event.target.closest("#panel-hull,#panel-condition,#panel-mesh")) meshFeedback("");
    }, true);
    // Save and Continue are separate. Continue moves between the setup pages without
    // saving; the setup stays in this window and the status bar says whether it is saved. Leaving
    // Mesh setup for Build mesh warns when the current setup has not been saved as cases.
    all("[data-next]").forEach(button => button.addEventListener("click", async () => {
      const from = button.closest("main>section")?.id.replace("panel-", "");
      if (from !== "mesh" && !stepReady(from)) return;
      const name=button.dataset.next,stage=name === "run" ? button.dataset.nextStage || "mesh" : undefined;
      if (bridge.demo && from === "hull") { savedLength = modelLength(); updateLengthNote(); }
      if (!bridge.demo && from === "mesh" && methodsUI.value() && !setupPrepared()) {
        if(navigationPending || busy)return;navigationPending=true;
        try {
          const none=!prepared.length;
          const choice=await navigationChoice("This mesh setup is not saved",`Build mesh lists only saved cases, ready to mesh or being meshed. This setup will not appear there until you save it. Save creates one case for each speed; it does not start meshing.${none?" No cases are saved yet.":""}`,"Save and continue","Continue without saving",none);
          if(choice==="save" && await prepareCases())section(name,stage,true);
          else if(choice==="continue"){section(name,stage,true);updateSaveStatus();}
        } finally { navigationPending=false; }
      } else await navigate(name,stage);
    }));
    for (const id of ["save-hull","save-condition"]) $(id).addEventListener("click", () => void saveDraft());
    function speeds() {
      const values = $("speeds").value.trim().split(/[\s,]+/).filter(Boolean).map(Number);
      if (!values.length || values.length > 12 || values.some(v => !Number.isFinite(v) || v <= 0)) throw Error("Enter between 1 and 12 finite positive speed values.");
      if (new Set(values).size !== values.length) throw Error("Remove duplicate speed values.");
      return values.sort((a,b)=>a-b);
    }
    // Case name: the automatic name preparation would give is proposed. It is sent only when the
    // user enters another name; several speeds add each speed's Froude number to that name.
    let caseNameEdited = false, caseNameSuggestion = "", savePending = false;
    const caseNamePattern = /^[A-Za-z][A-Za-z0-9_.+-]{0,63}$/, windowsReserved = /^(con|prn|aux|nul|com[1-9]|lpt[1-9])$/i;
    const pythonG6 = value => {
      // Python's format(value, ".6g") for the Froude numbers used in automatic names
      if (!Number.isFinite(value) || value < 1e-4 || value >= 1e6) return "";
      const text = value.toPrecision(6);
      return text.includes("e") ? "" : text.includes(".") ? text.replace(/0+$/, "").replace(/\.$/, "") : text;
    };
    function knownCaseNames() {
      return latestState.case_names || [...(latestState.runs || []), ...(latestState.retained_runs || []), ...(latestState.archived_cases || [])].map(r => r.display_name).filter(Boolean);
    }
    function automaticCaseName() {
      let values; try { values = speeds(); } catch { return ""; }
      if (!asset || values.length !== 1 || $("speed-unit").value !== "fn") return "";
      const fn = pythonG6(values[0]); if (!fn) return "";
      const dot = asset.name.lastIndexOf("."), stem = dot > 0 ? asset.name.slice(0, dot) : asset.name;
      const initial = [...stem.normalize("NFKD").toUpperCase()].find(c => c >= "A" && c <= "Z") || "H";
      const now = new Date(), prefix = `${initial}_Fn${fn}_${["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"][now.getUTCMonth()]}${now.getUTCDate()}`;
      const names = knownCaseNames(), lower = new Set(names.map(n => n.toLowerCase()));
      let next = 0;
      for (const n of names) { const i = n.lastIndexOf("_"); if (i > 0 && n.slice(0, i) === prefix && /^[0-9]+$/.test(n.slice(i + 1))) next = Math.max(next, Number(n.slice(i + 1))); }
      do next += 1; while (lower.has(`${prefix}_${next}`.toLowerCase()));
      return `${prefix}_${next}`;
    }
    // The case name is the first input, in Hull. It is left empty for automatic names;
    // the automatic name is not written into it, and its hint is the same in every state.
    function refreshCaseName() { caseNameSuggestion = bridge.demo ? "" : automaticCaseName(); }
    function editCaseName() { section("hull", undefined, false); $("case-name").scrollIntoView({block:"center"}); $("case-name").focus(); $("case-name").select?.(); }
    function enteredCaseName(allowTaken = false) {
      const name = $("case-name").value.trim();
      if (!caseNameEdited || !name) return null;
      if (!caseNamePattern.test(name) || name.endsWith(".") || windowsReserved.test(name.split(".")[0])) throw Error("Case name: use up to 64 letters, digits, _ . + or -, starting with a letter.");
      let several = false; try { several = speeds().length > 1; } catch { several = false; }
      if (!allowTaken && !several && knownCaseNames().some(n => n.toLowerCase() === name.toLowerCase())) throw Error(`Case name ${name} is already used in this project. Choose another name.`);
      return name;
    }
    // The names a save would give under an entered name, as preparation gives them: the name
    // itself, or with several speeds the name and each Froude number. Null when they cannot be
    // known here (several speeds entered in m/s or knots, or speeds not yet valid).
    function namesFor(base) {
      let values; try { values = speeds(); } catch { return null; }
      if (values.length === 1) return [base];
      if ($("speed-unit").value !== "fn") return null;
      const parts = values.map(pythonG6); if (parts.some(p => !p)) return null;
      return parts.map(fn => `${base}_Fn${fn}`);
    }
    function takenNames() { return new Set(knownCaseNames().map(n => n.toLowerCase())); }
    // The first name after the entered one, counting on from a final _N, whose names are all free.
    function freeCaseName(base) {
      const taken = takenNames(), match = /^(.*)_([0-9]+)$/.exec(base), stem = match ? match[1] : base;
      let n = match ? Number(match[2]) : 1;
      for (let i = 0; i < 999; i++) {
        n += 1; const name = `${stem}_${n}`;
        if (name.length > 64) return null;
        const names = namesFor(name); if (!names) return null;
        if (names.every(x => !taken.has(x.toLowerCase()))) return name;
      }
      return null;
    }
    // Who holds a name already used: a listed case, a removed case or a deleted one (names are
    // compared ignoring case, as preparation compares them).
    function nameHolder(name) {
      const key = name.toLowerCase(), same = r => r.display_name?.toLowerCase() === key;
      const case_ = name === stored(name) ? "" : " Case names are compared ignoring capitals.";
      if ((latestState.runs || []).some(same)) return `A case in the case list is named ${stored(name)}.${case_}`;
      if ((latestState.archived_cases || []).some(same)) return `A removed case is named ${stored(name)}; Restore on Build mesh brings it back.${case_}`;
      return `A case deleted from this project was named ${stored(name)}.${case_}`;
    }
    function stored(name) { return knownCaseNames().find(n => n.toLowerCase() === name.toLowerCase()) || name; }
    // Save in Mesh setup is always available. It never replaces a case: names are not
    // reused, so the case, its mesh and its results stay as they are. A name already given is
    // reported with the next free name; saving settings already saved as cases asks first.
    async function confirmSaveCases() {
      let name; try { name = enteredCaseName(true); } catch (error) { meshFeedback(`${error.message} No mesh was started.`, true); return false; }
      const kept = " Saving never overwrites a case or reuses its name, so its mesh, flow solutions and results stay as they are.";
      if (name) {
        const taken = takenNames(), clash = namesFor(name)?.find(x => taken.has(x.toLowerCase()));
        if (!clash) return true;
        const next = freeCaseName(name);
        if (!next) { meshFeedback(`${nameHolder(clash)}${kept} Enter another case name in Hull. No mesh was started.`, true); editCaseName(); notify(`${nameHolder(clash)} Enter another case name. Nothing was saved.`, true); return false; }
        if (!await confirmAction(`Case name ${stored(clash)} is already used`,`${nameHolder(clash)}${kept} Save as ${next} instead, or choose another name.`, `Save as ${next}`, "Choose another name", false)) { editCaseName(); return false; }
        $("case-name").value = next; caseNameEdited = true; updatePreparationStatus();
        return true;
      }
      if (!setupPrepared()) return true;
      const cases = liveSavedCases().map(caseName), one = cases.length === 1;
      let several = false; try { several = speeds().length > 1; } catch { several = false; }
      const listed = cases.slice(0, 3).join(", ") + (cases.length > 3 ? ` and ${cases.length - 3} more` : "");
      const added = several ? "new cases, one per speed," : `a new case${caseNameSuggestion ? `, ${caseNameSuggestion},` : ""}`;
      return confirmAction(`These settings are already saved as ${one ? "a case" : "cases"}`, `${listed} ${one ? "uses" : "use"} these settings. Saving again adds ${added} with the same settings; the existing ${one ? "case and its output are" : "cases and their output are"} kept. To change the settings instead, edit them before saving.`, several ? "Save new cases" : "Save new case", "Cancel", false);
    }
    function cellRow(parent, values) {
      const row = document.createElement("tr");
      values.forEach(value => { const td = document.createElement("td"); td.textContent = value; row.append(td); });
      parent.append(row);
    }
    function updateSpeeds() {
      $("speed-rows").replaceChildren();
      const declared = $("length").value.trim() !== "" && number("length") > 0;
      const length = declared ? number("length") : hydrostatics?.length;
      const resolved = Number.isFinite(length) && length > 0;
      const basis = declared ? "Declared Lpp" : resolved ? `Computed ${hydrostatics.length_basis || "LWL"}` : "Computed LWL";
      try {
        const dimensional = $("speed-unit").value === "m/s", factor = Math.sqrt(9.81 * length);
        const values = speeds();
        methodsUI.speeds(dimensional ? (resolved ? values.map(speed => speed / factor) : []) : values);
        values.forEach(value => cellRow($("speed-rows"), [dimensional ? (resolved ? display(value / factor) : "After geometry checks") : display(value), dimensional ? display(value) : resolved ? display(value * factor) : "After geometry checks", basis]));
        $("speed-caption").textContent = resolved ? "Speed preview · g = 9.81 m/s²" : "Speed is calculated after the hull geometry is checked";
      } catch (error) { methodsUI.speeds([]); cellRow($("speed-rows"), [error.message, "—", "—"]); }
    }
    // the y+ each solving mesh would have, under its choice in Mesh setup before cases are
    // saved, from preparation's own calculation. Every case of a sweep is meshed for its highest speed.
    let meshYplus = null, meshYplusSerial = 0, meshYplusTimer;
    const MESH_LABEL = {"fine-fs-coarse": "Fine", "extra-fine": "Extra fine"};
    const declaredLength = () => $("length").value.trim() !== "" && number("length") > 0;
    // An estimate belongs to the inputs it was computed for: a change clears it until the new one arrives, and
    // Save waits for it. The service applies the same gate to the resolved case, whatever the page shows.
    let meshYplusPending = Promise.resolve();
    function scheduleMeshEstimate() {
      clearTimeout(meshYplusTimer); ++meshYplusSerial;
      if (meshYplus) { meshYplus = null; showMeshEstimate(); }
      meshYplusPending = new Promise(done => { meshYplusTimer = setTimeout(() => refreshMeshEstimate().then(done, done), 300); });
    }
    // The selected mesh's refusal, or "": a case whose estimate is outside 30–300 cannot be solved.
    function meshBlock() {
      if (methodsUI.value() !== "time_domain") return "";
      const preset = $("mesh-preset").value, m = meshYplus?.meshes?.[preset];
      if (!m || m.solvable) return "";
      const low = m.yplus < 30, advice = low && preset === "extra-fine" ? "Choose Fine, or a scale that gives a longer model."
        : `Choose a scale that gives a ${low ? "longer" : "shorter"} model; 4–7 m is recommended.`;
      return `${MESH_LABEL[preset]} cannot be solved for this model (y+ ${low ? "below 30" : "above 300"}). ${advice}`;
    }
    const yplusText = value => value < 100 ? value.toFixed(1) : value.toFixed(0);
    function showMeshEstimate() {
      for (const preset of Object.keys(MESH_LABEL)) {
        const line = $(`yplus-${preset}`), m = meshYplus?.meshes?.[preset];
        line.hidden = !m; line.classList.toggle("outside", Boolean(m && !m.solvable));
        if (!m) { line.textContent = ""; continue; }
        const at = `Estimated y+ ${yplusText(m.yplus)} at Fn ${meshYplus.fn_max.toFixed(2)}`;
        line.textContent = !m.solvable ? `${at}: ${m.yplus < 30 ? "below 30" : "above 300"}; cannot be solved.`
          : m.yplus <= 100 ? `${at}: within ITTC's 30–100.` : `${at}: accepted; ITTC recommends 30–100.`;
      }
      const text = meshBlock(); $("mesh-yplus-notice").hidden = !text; $("mesh-yplus-notice").textContent = text;
    }
    async function refreshMeshEstimate() {
      const serial = ++meshYplusSerial;
      if (!bridge.meshEstimate || methodsUI.value() !== "time_domain") return;
      await waterPending.catch(() => {});
      let input = null;
      try {
        const length = declaredLength() ? number("length") : hydrostatics?.length, values = speeds(), nu = number("nu");
        const fnMax = $("speed-unit").value === "m/s" ? values.at(-1) / Math.sqrt(9.81 * length) : values.at(-1);
        if (!waterError && [length, nu, fnMax].every(v => Number.isFinite(v) && v > 0)) input = {length, fn_max: fnMax, nu};
      } catch { input = null; }
      let result = null;
      if (input) { try { result = await bridge.meshEstimate(input); } catch { result = null; } }
      if (serial !== meshYplusSerial) return;
      meshYplus = result ? {...result, fn_max: input.fn_max} : null;
      showMeshEstimate();
    }
    function parseSurface(bytes, name) {
      let points = []; const maxFaces = 150000, lo = [Infinity,Infinity,Infinity], hi = [-Infinity,-Infinity,-Infinity]; let faceCount = 0, stride = 1;
      // x and z of every vertex, also of the faces the preview leaves out, for the shape of the keel
      let xz = new Float32Array(1 << 16), filled = 0;
      const face = (...vertices) => {
        if (vertices.some(v => v.length !== 3 || v.some(x => !Number.isFinite(x)))) throw Error("Surface has invalid coordinates.");
        vertices.forEach(v=>v.forEach((value,k)=>{lo[k]=Math.min(lo[k],value);hi[k]=Math.max(hi[k],value);}));
        if (filled + 6 > xz.length) { const larger = new Float32Array(xz.length * 2); larger.set(xz); xz = larger; }
        for (const v of vertices) { xz[filled++] = v[0]; xz[filled++] = v[2]; }
        if (points.length >= maxFaces) { points = points.filter((_,index)=>index%2===0); stride *= 2; }
        if (faceCount % stride === 0) points.push(vertices);
        faceCount++;
      };
      if (name.toLowerCase().endsWith(".stl")) {
        const view = new DataView(bytes);
        const n = bytes.byteLength >= 84 ? view.getUint32(80, true) : 0;
        if (n > 0 && 84 + n * 50 === bytes.byteLength) {
          for (let i = 0; i < n; i++) {
            const pos = 84 + i * 50 + 12, vertices = [];
            for (let k = 0; k < 3; k++) vertices.push([0, 1, 2].map(j => view.getFloat32(pos + k * 12 + j * 4, true)));
            face(...vertices);
          }
        } else {
          const text = new TextDecoder().decode(bytes), vertices = [];
          for (const match of text.matchAll(/\bvertex\s+(\S+)\s+(\S+)\s+(\S+)/g)) vertices.push(match.slice(1).map(Number));
          if (vertices.length % 3) throw Error("Incomplete ASCII STL triangle.");
          for (let i = 0; i < vertices.length; i += 3) face(...vertices.slice(i, i + 3));
        }
      } else if (name.toLowerCase().endsWith(".obj")) {
        const vertices = [];
        for (const line of new TextDecoder().decode(bytes).split(/\r?\n/)) {
          const fields = line.trim().split(/\s+/);
          if (fields[0] === "v") vertices.push(fields.slice(1, 4).map(Number));
          if (fields[0] === "f") {
            const indices = fields.slice(1).map(v => Number(v.split("/")[0]));
            if (indices.length < 3 || indices.some(i => !Number.isInteger(i) || i === 0)) throw Error("Invalid OBJ face.");
            const faceVertices = indices.map(i => vertices[i > 0 ? i - 1 : vertices.length + i]);
            if (faceVertices.some(v => !v)) throw Error("OBJ refers to a missing vertex.");
            for (let k = 1; k < faceVertices.length - 1; k++) face(faceVertices[0], faceVertices[k], faceVertices[k + 1]);
          }
        }
      } else throw Error("Choose an STL or OBJ file.");
      if (!points.length) throw Error("No triangles found in this surface.");
      return {triangles:points,bounds:[lo,hi],faceCount,keel:window.shipCFDKeelShape(xz.subarray(0, filled), lo, hi)};
    }
    const scale = () => number("file-unit") / number("scale-denominator");
    function geometry() {
      if (!triangles.length || !Number.isFinite(scale()) || scale() <= 0) return null;
      const lo = [Infinity, Infinity, Infinity], hi = [-Infinity, -Infinity, -Infinity];
      inputBounds.forEach((values,i)=>values.forEach((value,k)=>{(i===0?lo:hi)[k]=value*scale();}));
      return {lo, hi, spans: hi.map((x, i) => x - lo[i])};
    }
    const modelLength = () => geometry()?.spans[0] ?? NaN;
    // The model-length note: nothing until the setup is saved; then whether the
    // saved length lies within the range that keeps the Fine mesh's y+ within ITTC's recommendation.
    function updateLengthNote() {
      const length = modelLength(), box = $("scale-guidance");
      if (methodsUI.value() !== "time_domain") { box.hidden = true; return; }
      const checked = Number.isFinite(length) && Number.isFinite(savedLength) && Math.abs(savedLength - length) <= 1e-9 * Math.max(1, length);
      const outside = checked && (length < LENGTH_RANGE[0] || length > LENGTH_RANGE[1]);
      box.hidden = !checked; box.classList.toggle("warning", outside); box.classList.toggle("within", checked && !outside);
      setText($("scale-guidance-title"), !checked ? "" : outside
        ? `Overall model length ${display(length)} m is outside the recommended 4–7 m, where the Fine mesh gives an estimated y+ of 30 to 100 at Fn 0.10–0.30. A case is solved if its estimate is 30 to 300; Mesh setup shows it for your length and speed.`
        : `Overall model length ${display(length)} m is within the recommended 4–7 m, where the Fine mesh gives an estimated y+ of 30 to 100 at Fn 0.10–0.30.`);
    }
    // A draught suggested from the hull's height for a hull the user loads.
    function suggestedDraught() {
      const g = geometry(); if (!g || !asset || asset.example) return null;
      const value = Number((DRAUGHT_FRACTION * g.spans[2]).toPrecision(3));
      return value > 0 ? value : null;
    }
    function updateDraughtSuggestion() {
      const value = suggestedDraught(), note = $("draught-suggestion"); note.hidden = value === null;
      if (value === null) { $("draught-suggestion-text").textContent = ""; return; }
      const entered = $("draught").value.trim(), using = entered !== "" && Number(entered) === value;
      $("draught-suggestion-text").textContent = using
        ? `Suggested: 60% of the hull's height (z span ${display(geometry().spans[2])} m). Replace it with the design draught if you know it.`
        : `Suggested from the hull's height: ${display(value)} m (60% of the z span).`;
      $("use-suggested-draught").hidden = using; $("use-suggested-draught").textContent = `Use ${display(value)} m`;
    }
    // Bow direction from the hull shape, by preparation's own check at the entered or
    // suggested draught. A detected direction is set only for a newly chosen file the user has not
    // changed; a saved or changed choice is kept, and a disagreement is shown.
    function bowDraught() {
      const entered = $("draught").value.trim(), suggestion = suggestedDraught();
      if (entered !== "" && Number(entered) > 0) return [Number(entered), Number(entered) === suggestion ? "the suggested draught" : "the entered draught"];
      return suggestion === null ? [null, ""] : [suggestion, "the suggested draught"];
    }
    function scheduleBow() {
      clearTimeout(bowTimer); ++bowSerial;
      if (!asset) return;
      // The Wigley example has the same shape at both ends: it is a hull whose bow cannot be
      // detected, and is presented as one.
      if (asset.example) { bow = {status:"undetected", reason:"shape", example:true}; updateBowNote(); return; }
      if (!bridge.bowDirection) { bow = {status:"unavailable"}; updateBowNote(); return; }
      bow = {status:"pending"}; updateBowNote();
      bowTimer = setTimeout(() => void detectBow(), 400);
    }
    async function detectBow() {
      // One check at a time: a change made while one runs starts another when it ends.
      if (bowRunning) { bowAgain = true; return; }
      const serial = ++bowSerial, chosen = asset, [draught, basis] = bowDraught();
      if (draught === null) { bow = {status:"unavailable"}; updateBowNote(); return; }
      bowRunning = true;
      try {
        const input = await request({preview:true, bowDraught:draught});
        if (serial !== bowSerial || asset !== chosen) return;
        const data = await bridge.bowDirection(input);
        if (serial !== bowSerial || asset !== chosen) return;
        bow = {status: data.direction ? "detected" : "undetected", direction: data.direction, draught, basis, reason: data.reason, detail: data.detail || ""};
        const field = $("orientation"), declared = $("trust-declared-orientation"), before = [field.value, declared.checked];
        if (["file", "detected"].includes(chosen.bowSource) || (chosen.bowSource === "saved" && !field.value)) {
          // The app's own choice follows the shape: the detected direction, or none where the
          // shape cannot show the bow, so that the user chooses.
          chosen.bowSource = data.direction ? "detected" : "file";
          field.value = data.direction || ""; declared.checked = false;
        } else if (chosen.bowSource === "user") {
          // Chosen in this session: against a detected direction it is an override, and where
          // the shape cannot show the bow it is the declaration; either is used as chosen.
          declared.checked = Boolean(field.value) && field.value !== data.direction;
        } else if (chosen.bowSource === "saved" && field.value === data.direction) declared.checked = false;
        else if (chosen.bowSource === "unconfirmed" || !declared.checked) {
          // A saved direction that the shape contradicts or cannot show, and that nobody declared:
          // it is not taken as a declaration now. No option is marked until the user chooses.
          chosen.bowSource = "unconfirmed"; field.value = ""; declared.checked = false; bow.unconfirmed = Boolean(data.direction);
        }
        if (before[0] !== field.value || before[1] !== declared.checked) invalidate({target: field});
      } catch (error) {
        if (serial !== bowSerial || asset !== chosen) return;
        bow = {status:"failed", detail: error.message};
      } finally {
        bowRunning = false;
        if (bowAgain) { bowAgain = false; void detectBow(); }
      }
      updateBowNote(); draw();
    }
    // The bow is always looked for in the hull shape. A direction it shows is marked and
    // called "detected". Where the shape cannot show the bow, no option is marked and the word is
    // "please choose": choosing is then the user's declaration. A direction chosen against a
    // detected one is an override. A declaration or an override is used as chosen, so preparation
    // is told not to check the bow again for it (its check would refuse the first as unverifiable
    // and the second as contradicted); in every other state preparation checks the direction.
    // That instruction is one saved value, the hidden box, set only by a choice made in this
    // session or restored with a saved setup, never by a check of a saved direction.
    const bowOverridden = () => bow.status === "detected" && Boolean($("orientation").value) && $("orientation").value !== bow.direction;
    const bowTrusted = () => $("trust-declared-orientation").checked;
    function updateBowNote() {
      const help = $("orientation-help"), word = $("orientation-status"), chosen = $("orientation").value;
      const at = bow.draught ? `T = ${display(bow.draught)} m` : "this draught";
      const ask = chosen ? "Your chosen direction is used." : "Please choose a direction.";
      let state = chosen || !asset ? "" : "please choose", text;
      if (bow.status === "pending") { state = "checking"; text = "Checking the hull shape for the bow…"; }
      else if (bow.status === "detected" && chosen === bow.direction) { state = "detected"; text = "Detected from the hull shape. Change it only if you want to override."; }
      else if (bow.status === "detected" && chosen) { state = "overridden"; text = "You have overridden the automatically detected bow direction. Change it back if it was done by mistake. Your chosen direction will be used without the automatic bow check."; }
      else if (bow.status === "detected") text = bow.unconfirmed ? "The saved bow direction differs from the automatically detected one and was not confirmed. Please choose a direction." : "Please choose a direction.";
      else if (bow.status === "undetected") {
        const reason = bow.reason === "surface" ? `Reason: the hull surface could not be checked. ${bow.detail}`.trim()
          : bow.reason === "waterline" ? `Reason: the waterplane at ${at} does not reach both ends of the hull; check the draught.`
          : "One possible reason: it might be a symmetric hull.";
        if (chosen && (bowTrusted() || bow.example)) state = "chosen";
        text = `Automatic bow direction detection didn't work for this hull shape. ${reason} ${ask}`;
      }
      else if (bow.status === "failed") text = `Automatic bow direction detection could not run: ${bow.detail} ${chosen ? "The chosen direction is checked when the cases are saved." : "Please choose a direction; it is checked when the cases are saved."}`;
      else text = "Please choose the end where the bow is in your file.";
      setText(word, state); word.hidden = !state; word.dataset.state = state.replace(" ", "-");
      setText(help, text);
    }
    // The vertical datum. The draught is measured from z = 0. Where the lowest point of the
    // file's hull is not at z = 0, Condition and Mesh setup offer to use the hull moved so that it is;
    // the file is not changed, and the choice can be taken back. The rule is preparation's own.
    function keelOffset() {
      const g = geometry(); if (!g) return null;
      return Math.abs(g.lo[2]) > Math.max(g.spans[2], 1) * 1e-5 ? g.lo[2] : null;
    }
    let datumShown = "";
    function updateDatum() {
      const offset = keelOffset(), moved = $("keel-to-z0").checked, g = geometry();
      // drawn again only when it changes: the previews redraw on every pointer movement
      const shown = JSON.stringify([offset, moved, g ? g.lo[2] : null, scale(), keelShape, asset?.name]);
      if (shown === datumShown) return;
      datumShown = shown;
      for (const id of ["datum-condition", "datum-mesh"]) {
        const box = $(id); box.replaceChildren(); box.hidden = offset === null && !moved; box.classList.toggle("applied", moved);
        if (box.hidden) continue;
        const heading = document.createElement("strong"), text = document.createElement("p"), action = document.createElement("button");
        action.type = "button";
        const shift = g ? -g.lo[2] : 0, by = `${display(Math.abs(shift))} m ${shift >= 0 ? "upward" : "downward"}`;
        // What the lowest part is decides what the user is told: the hull's own bottom, where the file's datum is
        // simply offset, or a local part below it. For a local part the page says what it measured and what
        // HullCFD does; it does not say how to change a draught, since it cannot know the draught's reference.
        const k = scale(), local = keelShape?.kind === "local", below = local ? display(keelShape.below * k) : "";
        // where the lowest points themselves are: one place, or the range between them
        const place = local ? [display(keelShape.from * k), display(keelShape.to * k)] : [];
        const where = !local ? "" : place[0] === place[1] ? `, at x = ${place[0]} m,` : `, between x = ${place[0]} and ${place[1]} m,`;
        const share = keelShape ? `${Math.max(1, Math.round(keelShape.share * 100))}%` : "";
        if (moved && local) {
          heading.textContent = "Lowest point moved to z = 0";
          text.textContent = `HullCFD uses this hull moved ${by} (at the simulated scale), so that its lowest point is at z = 0. That point is on a local part of the hull${where} about ${below} m below the level of the bottom amidships. Enter the draught measured from the lowest point, or enter the displaced volume instead, which does not depend on the datum. Your file is not changed.`;
          action.textContent = "Use the file's datum instead"; action.className = "datum-undo";
        } else if (moved) {
          heading.textContent = "Keel moved to z = 0";
          text.textContent = `HullCFD uses this hull moved ${by} (at the simulated scale), so that its lowest point is at z = 0. The draught is measured from that point. Your file is not changed.`;
          action.textContent = "Use the file's datum instead"; action.className = "datum-undo";
        } else if (local) {
          heading.textContent = "The lowest point of the hull is not at z = 0";
          text.textContent = `The lowest point is at z = ${display(offset)} m (at the simulated scale). It is on a local part of the hull${where} about ${below} m below the level of the bottom amidships: a skeg, a bulb, an appendage, or a keel that is deeper there. HullCFD measures the draught from the lowest point of the hull, at z = 0, and cannot tell which reference your draught uses. It can use the hull moved ${by}, so that its lowest point is at z = 0; your file is not changed. Then enter the draught measured from that lowest point, or enter the displaced volume instead, which does not depend on the datum.`;
          action.textContent = "Move the lowest point to z = 0"; action.className = "datum-move";
        } else {
          heading.textContent = "The keel is not at z = 0 in this file";
          text.textContent = `The bottom of the hull is at z = ${display(offset)} m (at the simulated scale)${keelShape ? `: about ${share} of its length lies within 0.1% of the hull's depth of that level` : ""}. The file's vertical datum is offset by ${display(Math.abs(offset) / Math.max(g.spans[2], 1e-12) * 100)}% of the hull's depth. HullCFD measures the draught from z = 0. It can use the hull moved ${by}, so that its keel is at z = 0; your file is not changed.`;
          action.textContent = "Move the keel to z = 0"; action.className = "datum-move";
        }
        action.addEventListener("click", () => {
          const field = $("keel-to-z0"); field.checked = !moved;
          field.dispatchEvent(new Event("input", {bubbles: true}));
          if (id === "datum-mesh") meshFeedback(field.checked ? "The keel is moved to z = 0 for this setup. Choose Save to save the cases." : "The file's vertical datum is used again.");
          $(id).querySelector("button")?.focus();
        });
        box.append(heading, text, action);
      }
    }
    // The previews show the hull as it is in the file, seen so that the bow is on the left, as in the
    // Mesh, Results and Animation views: from the other side when the bow is towards +x. A view
    // the user turned by hand is kept; a preset view follows the bow direction when it is chosen or found.
    let cameraBow = "";
    function presetCamera(view) {
      const turned = $("orientation").value === "bow_at_xLpp_fwd";
      yaw = view === "iso" ? (turned ? Math.PI - .32 : -.32) : turned ? Math.PI : 0;
      pitch = view === "top" ? Math.PI / 2 : view === "side" ? 0 : 1.08;
      cameraBow = $("orientation").value;
    }
    function draw() {
      updateDatum();
      if (cameraBow !== $("orientation").value) {
        const preset = [...all("[data-view]")].find(b => b.getAttribute("aria-pressed") === "true");
        if (preset) presetCamera(preset.dataset.view); else cameraBow = $("orientation").value;
      }
      if (!["hull", "condition"].includes(selected)) return;
      const canvas = $(selected === "condition" ? "condition-view" : "hull-view"), ctx = canvas.getContext("2d");
      const width = canvas.clientWidth, height = canvas.clientHeight;
      if (!width || !height) return;
      const dpr = window.devicePixelRatio || 1;
      canvas.width = Math.round(width * dpr); canvas.height = Math.round(height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, width, height);
      const g = geometry(); if (!g) return;
      const bowDirection = $("orientation").value === "bow_at_xLpp_fwd" ? "+x" : "−x";
      ["x", "y", "z"].forEach((axis, k) => { $(`span-${axis}`).textContent = `${display(g.spans[k])} m`; });
      // Canvas cannot directly resolve light-dark(); use the computed element colors.
      const probe = document.createElement("span"); probe.style.color = "var(--blue)"; root.append(probe);
      const blue = getComputedStyle(probe).color; probe.style.color = "var(--paper)";
      const paper = getComputedStyle(probe).color; probe.remove();
      const blueRGB = blue.match(/[\d.]+/g).slice(0,3).map(Number), paperRGB = paper.match(/[\d.]+/g).slice(0,3).map(Number);
      const center = g.lo.map((x, i) => (x + g.hi[i]) / 2);
      const camera = v => {
        // Right-handed: the projection below reflects y, so it takes −y. The picture is then a true view of the file,
        // and its axes are those of axisDirections.
        const x = v[0] - center[0], y = center[1] - v[1], z = v[2] - center[2];
        const a = x * Math.cos(yaw) - y * Math.sin(yaw), b = x * Math.sin(yaw) + y * Math.cos(yaw);
        return [a, b * Math.sin(pitch) - z * Math.cos(pitch), b * Math.cos(pitch) + z * Math.sin(pitch)];
      };
      const transformed = triangles.map(t => t.map(v => camera(v.map(x => x * scale()))));
      const extentLo = [Infinity,Infinity], extentHi = [-Infinity,-Infinity];
      transformed.forEach(t => t.forEach(p => [0,1].forEach(k => { extentLo[k] = Math.min(extentLo[k],p[k]); extentHi[k] = Math.max(extentHi[k],p[k]); })));
      const factor = Math.min((width-36)/Math.max(extentHi[0]-extentLo[0],.001),(height-70)/Math.max(extentHi[1]-extentLo[1],.001)) * .85 * hullZoom;
      const screen = p => [width/2+hullPan[0]*width+p[0]*factor,height/2+hullPan[1]*height+p[1]*factor,p[2]*factor];
      const project = v => screen(camera(v));
      const path = vertices => { ctx.beginPath(); vertices.forEach((v, i) => { const p = project(v); i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1]); }); ctx.closePath(); };
      const draft = $("draught").value.trim() ? number("draught") : resolvedDraft;
      // The draught is measured from z = 0 of the file, or from the hull's lowest point once the
      // keel is moved to z = 0. The previews stay in the file's coordinates.
      const keelMoved = $("keel-to-z0").checked, datum = keelMoved ? g.lo[2] : 0;
      const validPlane = Number.isFinite(draft) && draft > 0 && draft + datum >= g.lo[2] && draft + datum <= g.hi[2];
      const showPlane = selected === "condition" && validPlane;
      const z = draft + datum, pad = Math.max(g.spans[0],g.spans[1]) * .06;
      const plane = [[g.lo[0]-pad,g.lo[1]-pad,z],[g.hi[0]+pad,g.lo[1]-pad,z],[g.hi[0]+pad,g.hi[1]+pad,z],[g.lo[0]-pad,g.hi[1]+pad,z]];
      if (showPlane) { path(plane); ctx.globalAlpha=.12;ctx.fillStyle=blue;ctx.fill();ctx.globalAlpha=1; }
      // Both previews show the hull as it is in the file. The draught is the height of the
      // waterplane above the keel, which preparation requires at z = 0 in the file.
      $("condition-bow").textContent = $("orientation").value ? `Hull shown as in the file · bow towards ${bowDirection}, as set in Hull.` : "Hull shown as in the file · bow direction not chosen yet (Hull).";
      $("condition-plane").textContent = showPlane ? `Waterplane at draught T = ${display(draft)} m, measured upward from ${keelMoved ? `the lowest point of the hull (z = ${display(g.lo[2])} m in the file)` : "the keel (z = 0 in the file)"}${!$("draught").value.trim() ? "; calculated from the displaced volume" : number("draught") === suggestedDraught() ? "; suggested value" : ""}.` : Number.isFinite(draft) && draft > 0 ? `A waterplane ${display(draft)} m above the keel lies outside the hull's height (z = ${display(g.lo[2])} to ${display(g.hi[2])} m in the file).` : "Waterplane: enter the draught or the displaced volume.";
      const projected = transformed.map(t => t.map(screen));
      projected.sort((a, b) => a.reduce((s, p) => s + p[2], 0) - b.reduce((s, p) => s + p[2], 0));
      projected.forEach(t => {
        ctx.beginPath(); t.forEach((p, k) => k ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1])); ctx.closePath();
        const u = t[1].map((v,k) => v-t[0][k]), v = t[2].map((a,k) => a-t[0][k]);
        const normal = [u[1]*v[2]-u[2]*v[1],u[2]*v[0]-u[0]*v[2],u[0]*v[1]-u[1]*v[0]];
        const norm = Math.hypot(...normal) || 1, light = .27 + .45 * Math.abs((normal[0]*.3-normal[1]*.6+normal[2]*.74)/norm);
        ctx.fillStyle = `rgb(${blueRGB.map((c,k) => Math.round(c*light+paperRGB[k]*(1-light))).join(",")})`; ctx.globalAlpha = 1; ctx.fill();
        ctx.strokeStyle = blue; ctx.globalAlpha = .14; ctx.lineWidth = .35; ctx.stroke();
      });
      if (showPlane) {
        path(plane);ctx.globalAlpha=.09;ctx.fillStyle=blue;ctx.fill();ctx.globalAlpha=.8;ctx.strokeStyle=blue;ctx.lineWidth=1;ctx.stroke();
        ctx.globalAlpha=1;ctx.lineWidth=2;
        for (const segment of hydrostatics?.waterline_outline || []) {
          ctx.beginPath();segment.forEach((point,i)=>{const p=project(point);i?ctx.lineTo(p[0],p[1]):ctx.moveTo(p[0],p[1]);});ctx.stroke();
        }
      }
      if ($("orientation").value) {
        const positive = $("orientation").value === "bow_at_xLpp_fwd";
        const tip = project([positive ? g.hi[0] : g.lo[0], 0, g.hi[2]]);
        const base = project([center[0] + (positive ? .28 : -.28) * g.spans[0], 0, g.hi[2]]);
        const angle = Math.atan2(tip[1] - base[1], tip[0] - base[0]);
        ctx.globalAlpha=1;ctx.strokeStyle=blue;ctx.fillStyle=blue;ctx.lineWidth=2;
        ctx.beginPath();ctx.moveTo(base[0],base[1]-12);ctx.lineTo(tip[0],tip[1]-12);
        for (const turn of [-.45,.45]) {
          ctx.moveTo(tip[0]-8*Math.cos(angle+turn),tip[1]-12-8*Math.sin(angle+turn));
          ctx.lineTo(tip[0],tip[1]-12);
        }
        ctx.stroke();ctx.font="bold 12px system-ui";
        ctx.fillText("Bow " + bowDirection + (bow.status !== "detected" ? "" : bowOverridden() ? " · overridden" : " · detected"), Math.min(base[0],tip[0]), Math.min(base[1],tip[1])-20);
      }
      // The axes of the file, with the camera and the drawing of Visualization, in the corner that the opening view
      // leaves free.
      ctx.globalAlpha = 1;
      window.shipCFD3DMath.drawAxes(ctx, 54, 54, window.shipCFD3DMath.axisDirections(yaw, pitch));
      window.shipCFDMark(ctx, width, height);
    }
    function invalidate(event) {
      // A draught the app suggested follows the hull's height when the unit or scale changes.
      if (event && ["file-unit","scale-denominator"].includes(event.target.id) && lastSuggested !== null && $("draught").value.trim() !== "" && Number($("draught").value) === lastSuggested) {
        const next = suggestedDraught(); if (next !== null) $("draught").value = String(next);
      }
      // The example's own draught and length follow its scale too, so that 1 : 2 gives a consistent 5 m model.
      if (event && ["file-unit","scale-denominator"].includes(event.target.id) && exampleScale !== null && Number.isFinite(scale()) && scale() > 0) {
        const same = (id, base) => $(id).value.trim() !== "" && Math.abs(Number($(id).value) - base * exampleScale) <= 1e-9 * base;
        const tidy = value => String(Number(value.toPrecision(12)));
        if (same("draught", .625)) $("draught").value = tidy(.625 * scale());
        if (same("length", 10)) $("length").value = tidy(10 * scale());
        exampleScale = scale();
      }
      lastSuggested = suggestedDraught();
      if (!event || ["file-unit","scale-denominator","draught","keel-to-z0"].includes(event.target.id)) scheduleBow(); else updateBowNote();
      const geometryChanged = !event || ["file-unit","scale-denominator","orientation","trust-declared-orientation","keel-to-z0","draught","volume","length","area","beam"].includes(event.target.id);
      if (geometryChanged) {
        resolvedDraft = null;hydrostatics = null; ++hydroSerial; clearTimeout(hydroTimer);
        $("hydrostatics-values").replaceChildren();$("hydrostatics-warnings").replaceChildren();
        hydroStatus("The condition changed. Hydrostatics are calculated again.");
      }
      dirty = true; notify("");
      eitherCondition();
      updateSaveStatus();
      updateSpeeds(); draw();
      if (geometryChanged && selected === "condition") scheduleHydrostatics();
      scheduleMeshEstimate();
    }
    // One of draught and displaced volume is entered. The other is greyed out and shows
    // the calculated value; clearing the entered one makes the other available. A setup saved
    // with both keeps the draught.
    function eitherCondition() {
      const draught = $("draught"), volume = $("volume");
      const hasDraught = draught.value.trim() !== "";
      if (hasDraught && volume.value.trim() !== "") volume.value = "";
      volume.disabled = hasDraught; draught.disabled = !hasDraught && volume.value.trim() !== "";
      const calculated = (value, unit) => Number.isFinite(value) ? `Calculated: ${display(value)} ${unit}` : "Calculated from the other value";
      volume.placeholder = volume.disabled ? calculated(hydrostatics?.volume, "m³") : "";
      draught.placeholder = draught.disabled ? calculated(resolvedDraft, "m") : "";
    }
    function scheduleHydrostatics() {
      clearTimeout(hydroTimer);
      hydroTimer = setTimeout(() => void refreshHydrostatics(), 450);
    }
    // The status line of the hydrostatics: marked when the condition is resolved or needs attention.
    function hydroStatus(text, state = "") { const line = $("hydrostatics-status"); setText(line, text); line.dataset.state = state; }
    async function refreshHydrostatics() {
      clearTimeout(hydroTimer);
      const serial = ++hydroSerial;
      hydroStatus("Checking the full hull at this condition…");
      try {
        if (!bridge.geometryPreview) {
          hydroStatus("The installed app calculates hydrostatic properties and can find draught from displaced volume. This demo only shows the draught you enter.");
          draw();return;
        }
        if (!$("orientation").value) {
          hydrostatics=null;$("hydrostatics-values").replaceChildren();$("hydrostatics-warnings").replaceChildren();
          hydroStatus("Choose the bow direction in Hull first.", "attention");
          draw();return;
        }
        const input = await request({preview:true});
        if (serial !== hydroSerial) return;
        const data = await bridge.geometryPreview(input);
        if (serial !== hydroSerial) return;
        hydrostatics = data; resolvedDraft = Number.isFinite(data.draught) ? data.draught : null;
        $("hydrostatics-values").replaceChildren();$("hydrostatics-warnings").replaceChildren();
        [["Displaced volume",data.volume,"m³"],["Draught T",data.draught,"m"],["Wetted area",data.area,"m²"],["Waterline length",data.lwl,"m"],["Waterline beam",data.beam,"m"],["Hull depth",data.depth,"m"],["Freeboard",data.freeboard,"m"]].forEach(([label,value,unit])=>{
          const row=document.createElement("tr"),name=document.createElement("th"),cell=document.createElement("td");name.scope="row";name.textContent=label;cell.textContent=`${display(value)}${Number.isFinite(value)?` ${unit}`:""}`;row.append(name,cell);$("hydrostatics-values").append(row);
        });
        if (data.can_prepare === false || data.status === "invalid") hydroStatus("Review the condition warnings before preparing cases.", "attention");
        else hydroStatus(`Condition calculated${data.draught_source === "solved_from_nabla" ? " · draught from the displaced volume" : ""}. Review these values before Mesh setup.`, "resolved");
        // The reminder that the bow direction is the user's own is given in Hull, where it is set.
        (data.warnings || []).filter(warning=>!String(warning).startsWith("Bow direction is user-declared")).forEach(warning=>window.shipcfdDiagnostic($("hydrostatics-warnings"),"Check this condition",String(warning),"warning"));
        eitherCondition(); draw(); updateSpeeds(); scheduleMeshEstimate();
      } catch (error) {
        if (serial !== hydroSerial) return;
        hydrostatics=null;$("hydrostatics-values").replaceChildren();$("hydrostatics-warnings").replaceChildren();
        hydroStatus(error.message, "attention");
      }
    }
    async function setAsset(bytes, name, example = false, chosenFile = false) {
      if (!example) exampleScale = null;
      const surface = parseSurface(bytes, name);
      // A newly chosen file is a different hull: values entered for the previous hull,
      // including the Wigley example's draught and length, do not carry over.
      if (chosenFile) { ["draught","volume","length","area","beam"].forEach(id => { $(id).value = ""; }); $("form-factor").value = "0"; }
      const expected = new TextEncoder().encode(window.shipcfdExample), supplied = new Uint8Array(bytes);
      example = supplied.length === expected.length && supplied.every((value,index)=>value===expected[index]);
      $("trust-declared-orientation").checked = false;
      // A newly chosen file has its own vertical datum: moving the keel is chosen again for it.
      if (chosenFile) $("keel-to-z0").checked = false;
      // A newly chosen file has no direction until its shape shows one or the user chooses.
      if (chosenFile) $("orientation").value = "";
      triangles = surface.triangles; inputBounds = surface.bounds; keelShape = surface.keel; asset = {bytes, name, example, bowSource: example ? "example" : chosenFile ? "file" : "saved"};
      hullZoom = 1; hullPan = [0,0];
      if (chosenFile || example) savedLength = null;
      if (chosenFile && !example) { const value = suggestedDraught(); if (value !== null) $("draught").value = String(value); }
      $("file-name").textContent = name;
      // The button states the selection while the example is the hull; the file name
      // beside Choose file says the same, so the dimmed text is not the only sign of it.
      $("use-example").disabled = example;
      $("use-example").textContent = example ? "Wigley example hull is selected" : "Use Wigley example hull (OBJ format)";
      $("file-detail").textContent = surface.faceCount > triangles.length ? "Reduced preview; the complete uploaded surface is retained for preparation." : "";
      $("file-detail").hidden = !$("file-detail").textContent;
      invalidate();
    }
    $("choose-hull").addEventListener("click", () => $("hull-file").click());
    $("hull-file").addEventListener("change", async event => {
      const epoch = ++assetEpoch, file = event.target.files[0]; if (!file) return;
      try {
        if (file.size > 64 * 1024 * 1024) throw Error("Choose an STL or OBJ surface up to 64 MiB.");
        notify("Reading hull and preparing its display preview…");
        const bytes = await file.arrayBuffer(); if (epoch !== assetEpoch) return;
        await setAsset(bytes, file.name, false, true);
      } catch (error) { notify(error.message, true); }
    });
    function example() {
      ++assetEpoch; $("hull-file").value = "";
      // the example has its keel at z = 0: a move chosen for the hull before it does not carry over
      $("keel-to-z0").checked = false;
      $("file-unit").value = "1"; $("scale-denominator").value = "1";
      $("orientation").value = ""; $("draught").value = "0.625"; $("length").value = "10";
      ["volume","area","beam"].forEach(id => { $(id).value = ""; }); $("form-factor").value = "0";
      exampleScale = 1;
      setAsset(new TextEncoder().encode(window.shipcfdExample).buffer, "wigley-example.obj", true);
    }
    $("use-example").addEventListener("click", example);
    // A direction the user chooses is theirs. Against a detected direction it is an override;
    // where the shape cannot show the bow it is the declaration; both are used as chosen. While
    // the shape is being checked the question is settled when the check ends, and after a check
    // that failed preparation checks the direction (set before the listener below, which reads it).
    $("orientation").addEventListener("input",()=>{
      if(asset&&asset.bowSource!=="example")asset.bowSource="user";
      const chosen=$("orientation").value;
      $("trust-declared-orientation").checked=Boolean(chosen)&&(bow.status==="detected"?chosen!==bow.direction:bow.status==="undetected");
    });
    // The radio buttons of a choice report through its hidden input, once.
    all("#panel-hull input:not([type=file]):not([type=radio]),#panel-hull select,#panel-condition input:not([type=radio]),#panel-condition select,#panel-condition textarea,#panel-mesh input:not(#case-name):not([type=radio]),#panel-mesh select").forEach(control => control.addEventListener("input", event => { ++assetEpoch; invalidate(event); }));
    let waterSerial=0,waterPending=Promise.resolve(),waterError="";
    function waterControls() {
      const type=$("water-type").value,manual=type==="manual";
      $("rho").readOnly=!manual;$("nu").readOnly=!manual;
      $("water-temperature").disabled=manual||bridge.demo;
      if(bridge.demo){for(const option of $("water-type").options)option.disabled=["fresh","sea"].includes(option.value);}
    }
    async function updateWater() {
      const serial=++waterSerial,type=$("water-type").value;waterError="";waterControls();
      if(type==="manual"){$("water-source").textContent="Enter measured density and viscosity, or keep the saved values. Automatic options calculate them from temperature.";return;}

      $("water-source").textContent="Calculating water properties for the selected temperature…";
      try{const value=number("water-temperature");if(!Number.isFinite(value)||value<0||value>40)throw Error("Choose a water temperature from 0 to 40 °C.");const data=await bridge.waterProperties(type,value);if(serial!==waterSerial)return;$("rho").value=data.rho;$("nu").value=data.nu;$("water-source").textContent=type==="sea" ? `Calculated at ${value} °C and salinity ${data.salinity_g_kg} g/kg, at atmospheric pressure.` : `Calculated fresh-water values at ${value} °C and atmospheric pressure.`;}
      catch(error){if(serial!==waterSerial)return;waterError=error.message;$("water-source").textContent=error.message;}
    }
    ["water-type","water-temperature"].forEach(id=>$(id).addEventListener("input",()=>{waterPending=updateWater();}));
    waterPending=updateWater();
    $("case-name").addEventListener("input",()=>{caseNameEdited=$("case-name").value.trim()!=="";updateSaveStatus();});
    $("use-suggested-draught").addEventListener("click",()=>{const value=suggestedDraught();if(value===null)return;$("draught").value=String(value);$("draught").dispatchEvent(new Event("input",{bubbles:true}));$("draught").focus();});
    $("cores").addEventListener("input",()=>{coresChosen=true;$("process-mode").value="manual";$("cores").readOnly=false;});
    $("process-mode").addEventListener("change",()=>{
      coresChosen=$("process-mode").value==="manual";$("cores").readOnly=!coresChosen;
      if(!coresChosen && runtime?.resources?.default_processes)$("cores").value=runtime.resources.default_processes;
    });
    $("speed-unit").addEventListener("change", () => {
      const unit = $("speed-unit").value, length = number("length") > 0 ? number("length") : hydrostatics?.length;
      try {
        if (unit !== lastSpeedUnit) {
          if (length > 0) { const factor = Math.sqrt(9.81*length); $("speeds").value = speeds().map(v => String(unit === "m/s" ? v*factor : v/factor)).join(", "); }
          else { $("speeds").value = ""; notify("Re-enter speeds in the selected unit. The app will calculate the waterline length."); }
        }
      } catch (error) { notify(error.message, true); }
      lastSpeedUnit = unit; updateSpeeds();
    });
    all("[data-view]").forEach(button => button.addEventListener("click", () => {
      const view = button.dataset.view;
      presetCamera(view);
      hullZoom = 1; hullPan = [0,0];
      all("[data-view]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.view === view))); draw();
    }));
    for (const canvas of previewCanvases) {
    canvas.addEventListener("pointerdown", event => { if(![0,1,2].includes(event.button))return;event.preventDefault();canvas.focus();drag = [event.clientX,event.clientY,event.shiftKey||event.button!==0];canvas.setPointerCapture(event.pointerId); });
    canvas.addEventListener("pointermove", event => { if (!drag) return;const dx=event.clientX-drag[0],dy=event.clientY-drag[1];if(drag[2]){hullPan[0]+=dx/canvas.clientWidth;hullPan[1]+=dy/canvas.clientHeight;}else{yaw+=dx*.008;pitch=Math.max(-1.55,Math.min(1.55,pitch+dy*.008));}drag=[event.clientX,event.clientY,drag[2]];all("[data-view]").forEach(b=>b.setAttribute("aria-pressed","false"));draw(); });
    ["pointerup", "pointercancel", "lostpointercapture"].forEach(type => canvas.addEventListener(type, () => { drag = null; }));
    canvas.addEventListener("contextmenu", event => event.preventDefault());
    canvas.addEventListener("wheel",event=>{event.preventDefault();hullZoom=Math.max(.15,Math.min(40,hullZoom*Math.exp(-Math.max(-400,Math.min(400,event.deltaY))*.0015)));draw();},{passive:false});
    canvas.addEventListener("keydown",event=>{if(["+","=","-","_","Home","ArrowLeft","ArrowRight","ArrowUp","ArrowDown"].includes(event.key)){event.preventDefault();if(event.key==="Home"){hullZoom=1;hullPan=[0,0];presetCamera("iso");all("[data-view]").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.view==="iso")));}else if(["+","=","-","_"].includes(event.key)){hullZoom=Math.max(.15,Math.min(40,hullZoom*(["+","="].includes(event.key)?1.2:1/1.2)));}else{const x=event.key==="ArrowLeft"?-1:event.key==="ArrowRight"?1:0,y=event.key==="ArrowUp"?-1:event.key==="ArrowDown"?1:0;if(event.shiftKey){hullPan[0]+=x*.05;hullPan[1]+=y*.05;}else{yaw+=x*.08;pitch=Math.max(-1.55,Math.min(1.55,pitch+y*.08));}}draw();}});
    new ResizeObserver(draw).observe(canvas);
    }
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", draw);
    window.shipCFDOnTheme?.(draw);
    function draftSnapshot() {
      return {schema:"shipcfd.setup-draft/1",filename:asset?.name || "",hull_upload_id:asset?.upload_id || "",hull_sha256:asset?.sha256 || `unsaved-${assetEpoch}`,fields:Object.fromEntries(draftFields.map(id=>[id,id==="trust-declared-orientation"?bowTrusted():id==="keel-to-z0"?$(id).checked:$(id).value]))};
    }
    // CPU resource mode is Automatic whenever the app opens or a project, draft or case input
    // is restored. A manual count applies to the cases saved while it is chosen:
    // solver settings and continuations record the case's own count as a manual one, and
    // restoring that would silently turn the next cases manual too. Saved cases keep their counts.
    function automaticProcessMode() {
      $("process-mode").value="automatic";coresChosen=false;$("cores").readOnly=true;
      if(Number.isInteger(runtime?.resources?.default_processes))$("cores").value=runtime.resources.default_processes;
    }
    // The restored form compares with the saved cases' settings as it is shown: in Automatic.
    function automaticDraft(draft) { return draft ? {...draft, fields: {...draft.fields, "process-mode": "automatic"}} : draft; }
    function draftKey(draft, semantic=false) {
      if(!draft)return null;
      const fields=Object.fromEntries(draftFields.map(id=>[id,draft.fields[id]]));
      fields.method=window.shipcfdMethodRules.comparable(fields.method);
      if(fields["process-mode"]==="automatic")delete fields.cores;
      if(semantic){
        for(const id of ["file-unit","scale-denominator","draught","volume","length","area","beam","form-factor","rho","nu","water-temperature","cores"])if(fields[id]!==""&&Number.isFinite(Number(fields[id])))fields[id]=Number(fields[id]);
        const speeds=String(fields.speeds).trim().split(/[\s,]+/).filter(Boolean).map(Number);if(speeds.length&&speeds.every(Number.isFinite))fields.speeds=speeds.sort((a,b)=>a-b);
        if(fields["process-mode"]==="automatic")delete fields.cores;
        if(fields["water-type"]==="manual")delete fields["water-temperature"];
      }
      return JSON.stringify({filename:draft.filename,hull:draft.hull_sha256,fields});
    }
    // Cases saved from the latest preparation that are still in the case list, neither removed nor
    // deleted. Cases prepared by the earliest versions carry no revision; they are taken as listed.
    function liveSavedCases(){
      const runs=latestState.runs||[],kept=latestState.retained_runs||runs;
      const current=runs.filter(r=>r.revision!==undefined&&r.revision===latestState.revision);
      if(current.length)return current;
      return kept.length&&kept.every(r=>r.revision===undefined)?runs:[];
    }
    function settingsMatchPrepared(){return ["coarse","fine-fs-coarse","extra-fine"].includes($("mesh-preset").value) && preparedDraftKey!==null && draftKey(draftSnapshot(),true)===preparedDraftKey;}
    function setupPrepared(){return settingsMatchPrepared()&&liveSavedCases().length>0;}
    function updatePreparationStatus(){
      if(!asset)return;
      // Save stays available in Hull, Condition and Mesh setup; the status says whether
      // there is anything new to save, and Save in Mesh setup asks before adding cases with
      // settings already saved as cases or under a name already used.
      $("prepare").disabled=busy||!stateLoaded||!bridge.demo&&!methodsUI.value();
      // Beside Save and Continue: whether Build mesh already lists these settings as cases.
      const status=$("preparation-save-status"),saved=setupPrepared();
      if (!methodsUI.value()) {
        setText(status, "Choose a calculation method before saving.");
        status.dataset.state = "";
        return;
      }
      setText(status,bridge.demo?"Preview only: no case files or meshes are created.":saved?(caseNameEdited?"These settings are already saved as cases. Save adds cases under the new name.":"These settings are already saved as cases. Continue to Build mesh."):settingsMatchPrepared()?"The cases saved from these settings were removed or deleted. Save before continuing to Build mesh.":"Save before continuing to Build mesh.");
      status.dataset.state=bridge.demo?"":saved?"saved":"unsaved";
    }
    function updateSaveStatus(){
      if(!asset)return;
      if(savedDraftKey!==null)dirty=draftKey(draftSnapshot())!==savedDraftKey;
      lastSuggested=suggestedDraught();updateLengthNote();updateDraughtSuggestion();updateBowNote();
      for(const id of ["save-hull","save-condition"]){$(id).hidden=Boolean(bridge.demo);$(id).disabled=busy||!methodsUI.value();}
      updatePreparationStatus();
      // Beside Save in Hull and Condition: whether the setup shown is the one saved.
      const text=bridge.demo?"Preview only · inputs are not saved":busy?"Saving…":dirty?"Unsaved setup changes":savedDraftKey===null?"Setup not saved yet":`Setup saved${draftSavedAt?` at ${draftSavedAt}`:""}`;
      all(".setup-save-status").forEach(status=>{setText(status,text);status.classList.toggle("unsaved",!bridge.demo&&(dirty||savedDraftKey===null));});
    }
    function holdSetupNavigation(){
      const controls=[...all('button[data-section],button[data-next]')],disabled=controls.map(control=>control.disabled);
      controls.forEach(control=>{control.disabled=true;});
      return ()=>controls.forEach((control,index)=>{control.disabled=disabled[index];});
    }
    async function saveDraft(){
      if(busy || bridge.demo)return false;
      if(!methodsUI.value()){notify("Choose a calculation method before saving.",true);return false;}
      const releaseNavigation=holdSetupNavigation();
      busy=true;updateSaveStatus();
      try{
        await waterPending;
        if(!asset)throw Error("Choose a hull before saving this setup.");
        const chosen=asset;
        if(!chosen.upload_id){
          chosen.uploadPromise ||= bridge.uploadHull(chosen.name,new Blob([chosen.bytes]));
          try{const uploaded=await chosen.uploadPromise;chosen.upload_id=uploaded.upload_id;chosen.sha256=uploaded.sha256;}finally{delete chosen.uploadPromise;}
        }
        if(asset!==chosen)throw Error("The hull changed while saving. Save the new selection again.");
        const snapshot=draftSnapshot(),key=draftKey(snapshot);
        if (!methodsUI.choice && snapshot.fields.method === window.shipcfdMethodRules.DEFAULT) delete snapshot.fields.method;
        const result=await bridge.saveDraft(snapshot);
        if(!result?.saved)throw Error("The application did not confirm this save. Your edits remain in this window.");
        savedDraftKey=key;draftSavedAt=new Date().toLocaleTimeString([], {hour:"2-digit",minute:"2-digit"});
        savedLength=(inputBounds[1][0]-inputBounds[0][0])*Number(snapshot.fields["file-unit"])/Number(snapshot.fields["scale-denominator"]);
        dirty=draftKey(draftSnapshot())!==key;
        notify(result.warning || (dirty?"The earlier edits were saved. Newer changes still need saving.":"Setup saved. Save in Mesh setup creates cases from it."));
        return dirty?false:result;
      }catch(error){notify(`Could not save the setup: ${error.message}`,true);return false;}
      finally{busy=false;releaseNavigation();updateSaveStatus();}
    }
    function navigationChoice(title,detail,saveLabel="Save and continue",continueLabel="Continue without saving",disableContinue=false){
      const dialog=$("navigation-dialog");$("navigation-heading").textContent=title;$("navigation-detail").textContent=detail;$("navigation-save").textContent=saveLabel;$("navigation-continue").textContent=continueLabel;$("navigation-continue").disabled=disableContinue;
      return new Promise(resolve=>{const finish=value=>{dialog.close();cleanup();resolve(value);},cancel=event=>{event.preventDefault();finish("stay");},save=()=>finish("save"),proceed=()=>finish("continue"),stay=()=>finish("stay");const cleanup=()=>{dialog.removeEventListener("cancel",cancel);$("navigation-save").removeEventListener("click",save);$("navigation-continue").removeEventListener("click",proceed);$("navigation-stay").removeEventListener("click",stay);};dialog.addEventListener("cancel",cancel);$("navigation-save").addEventListener("click",save);$("navigation-continue").addEventListener("click",proceed);$("navigation-stay").addEventListener("click",stay);dialog.showModal();});
    }
    async function navigate(name,stage){
      if(methodsUI.locked(name)){notify(methodsUI.message,true);if(selected==="method")methodsUI.focus();return false;}
      if(name===selected && (name!=="run" || stage===casesUI.stage()))return true;
      if(navigationPending)return false;
      if(busy){notify("Please wait for the current save or preparation to finish, then change tabs.");return false;}
      if(!bridge.demo && ["hull","condition","mesh"].includes(selected) && !["hull","condition","mesh"].includes(name) && dirty){
        navigationPending=true;
        try{const choice=await navigationChoice("Save setup changes before changing tabs?","Changing tabs keeps your edits in this window. Save them to keep them after closing or reloading the application. Existing cases and their saved output are unaffected.");if(choice==="stay")return false;if(choice==="save"&&!await saveDraft())return false;}finally{navigationPending=false;}
      }
      section(name,stage,true);updateSaveStatus();return true;
    }
    async function restoreProject(project,epoch=++assetEpoch){
      if(epoch!==assetEpoch)return false;
      if(project.input && !await restoreInput(project.input,epoch))return false;
      if(project.input_draft?.hull_sha256 && asset)asset.sha256=project.input_draft.hull_sha256;
      if(project.draft){
        const draft=project.draft,bytes=await bridge.hullBytes(draft.hull_upload_id);
        if(epoch!==assetEpoch)return false;
        await setAsset(bytes,draft.filename);
        if(epoch!==assetEpoch)return false;
        for(const id of draftFields){if(draftChoices.includes(id))$(id).checked=draft.fields[id]===true;else $(id).value=["area","beam"].includes(id)?"":draft.fields[id];}
        asset.upload_id=draft.hull_upload_id;asset.sha256=draft.hull_sha256;
        automaticProcessMode();
        lastSpeedUnit=$("speed-unit").value;waterPending=updateWater();await waterPending;
        if(epoch!==assetEpoch)return false;
        $("mesh-preset-notice").hidden=true;
      }
      if (project.draft || project.input) {
        methodsUI.restore(project.draft ? project.draft.fields.method : project.input.method, true);
        updateSpeeds();
        scheduleMeshEstimate();
        viewUI.syncMethod();
      }
      const savedTime=project.saved_stages?.setup;draftSavedAt=savedTime&&Number.isFinite(Date.parse(savedTime))?new Date(savedTime).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit"}):"";
      preparedDraftKey=draftKey(automaticDraft(project.prepared_draft),true);
      savedDraftKey=project.input||project.draft?draftKey(draftSnapshot()):null;
      savedLength=savedDraftKey!==null?modelLength():null;
      dirty=false;updateSaveStatus();draw();return true;
    }
    async function request({preview=false,bowDraught=null}={}) {
      if (!preview) { await waterPending;if(waterError)throw Error(waterError); }
      if (!asset) throw Error("Choose a hull file.");
      const fields = preview ? ["scale-denominator"] : ["rho", "nu", "cores", "scale-denominator"];
      for (const id of fields) if (!Number.isFinite(number(id)) || number(id) <= 0) throw Error(rule(id, $(id).value) || `${fieldName($(id))}: enter a value greater than zero.`);
      if (number("scale-denominator") < 1) throw Error(rule("scale-denominator", $("scale-denominator").value));
      if (!preview && (!Number.isInteger(number("cores")) || number("cores") > 256)) throw Error(rule("cores", $("cores").value));

      const length = $("length").value.trim() ? number("length") : null;
      if (length !== null && (!Number.isFinite(length) || length <= 0)) throw Error("Reference length must be finite and positive, or blank.");
      const optional = id => $(id).value.trim() ? number(id) : null;
      let draught = optional("draught"), volume = optional("volume"), area = optional("area"), beam = optional("beam");
      const formFactor = methodsUI.value() === "quick_estimate" ? 0 : number("form-factor");
      // The bow check needs only the hull and one waterplane.
      if (bowDraught !== null) { draught = bowDraught; volume = area = beam = null; }
      if (draught === null && volume === null) throw Error("Enter draught or displaced volume at simulated scale.");
      if ([draught,volume,area,beam].some(v => v !== null && (!Number.isFinite(v) || v <= 0))) throw Error("Draught, volume, declared area and beam must be positive when entered.");
      if (!preview && (!Number.isFinite(formFactor) || formFactor < 0)) throw Error("Form factor must be finite and nonnegative.");
      let speedValues;try{speedValues=speeds();}catch(error){if(!preview)throw error;speedValues=[.18];}
      const settings = {units_to_metres: number("file-unit"), scale_denominator: number("scale-denominator"), orientation: $("orientation").value || (bowDraught !== null ? "bow_at_x0_aft" : ""), trust_declared_orientation:bowTrusted(), keel_to_z0:$("keel-to-z0").checked, draught, volume, area, beam, form_factor: preview ? 0 : formFactor, speed_unit: $("speed-unit").value, length, rho: preview ? 999.1 : number("rho"), nu: preview ? .00000113902 : number("nu"), water_type:preview?"validated-fresh-15":$("water-type").value, water_temperature_c:preview?15:$("water-type").value==="manual"?null:number("water-temperature"), fn_sweep: speedValues, mesh_preset: methodsUI.value()==="quick_estimate"?"fine-fs-coarse":$("mesh-preset").value, n_cores: preview ? 1 : number("cores"), process_mode:preview?"manual":$("process-mode").value, end_time: draftSolver.end_time, write_interval: draftSolver.write_interval};
      if (!preview) { const caseName = enteredCaseName(); if (caseName) settings.case_name = caseName; }
      // Only the legacy single-method workflow can omit the method from a prepared case.
      const method = methodsUI.value();
      if (!preview && !method) throw Error("Choose a calculation method before saving.");
      if (method && (methodsUI.choice || method !== window.shipcfdMethodRules.DEFAULT)) settings.method = method;
      const selectedAsset = asset; let hull;
      if (bridge.demo) {
        const bytes = new Uint8Array(selectedAsset.bytes); let binary = "";
        for (let i = 0; i < bytes.length; i += 16384) binary += String.fromCharCode(...bytes.subarray(i, i + 16384));
        hull = {hull_base64:btoa(binary)};
      } else {
        if (!selectedAsset.upload_id) {
          if (!preview) notify("Uploading the complete hull surface to the local application…");
          selectedAsset.uploadPromise ||= bridge.uploadHull(selectedAsset.name, new Blob([selectedAsset.bytes]));
          try { const uploaded = await selectedAsset.uploadPromise;selectedAsset.upload_id = uploaded.upload_id;selectedAsset.sha256=uploaded.sha256; }
          finally { delete selectedAsset.uploadPromise; }
        }
        if (asset !== selectedAsset) throw Error("The selected hull changed during upload. Check the new selection and try again.");
        hull = {hull_upload_id:selectedAsset.upload_id};
      }
      return {filename:selectedAsset.name,...hull,...settings};
    }
    function showRuns(runs) {
      prepared = runs;
      const chosen = casesUI.update({...latestState, runs, jobs}, {demo:bridge.demo, busy:jobBusy || busy, connected, lastStateAt, pending:pendingRequest});
      $("setup-run").value = chosen?.run_id || "";
      drawSetup();
      // The estimated y+ stops a Time-domain case only. A Quick estimate has a prescribed mesh, often below 30:
      // its mesh check gives the estimate and Results the measured values.
      const outside = chosen && !quickCase(chosen) && meshEstimates[chosen.run_id] && !meshEstimates[chosen.run_id].in_band;
      $("wall-warning").hidden = !outside;
      $("wall-warning-detail").textContent = outside ? `${caseName(chosen)}: estimated y+ ${display(meshEstimates[chosen.run_id].yplus_estimate)} is outside 30–300, so this case cannot be solved. In Mesh setup, save a new case with ${meshEstimates[chosen.run_id].yplus_estimate < 30 ? "Fine, or a scale that gives a longer model" : "a scale that gives a shorter model"}; 4–7 m suits the Fine mesh.` : "";
      renderContinuation(chosen);
      followMeshRequest(); refreshCaseName(); updatePreparationStatus();
    }
    // After Build mesh is requested, the message near the top states what the job is doing now.
    function followMeshRequest() {
      if (!meshRequest || !connected) return;
      const run = prepared.find(r => r.run_id === meshRequest.runId), job = jobs.find(j => j.job_id === meshRequest.runId);
      if (!run) { meshRequest = null; return; }
      const name = caseName(run), shown = $("mesh-build-status").textContent;
      // Another action's message has replaced the request's: stop following rather than overwrite it.
      if (shown !== meshRequest.shown && !shown.startsWith(`${meshRequest.label} requested for ${name}`)) { meshRequest = null; return; }
      const meshing = job?.phase === "mesh", outcome = (job?.stage_details?.mesh?.outcome || job?.outcome || job?.status || "").replaceAll("_", " ");
      let message = "", error = false, active = false;
      // "Another attempt" only once this request's build has been seen running: a
      // build still waiting to start keeps saying so at every refresh.
      if (meshing && job.status === "running") { message = `Building mesh for ${name}…`; active = true; meshRequest.seenRunning = true; }
      else if (meshing && job.status === "stop_requested") { message = `Stopping the mesh build for ${name}…`; active = true; meshRequest.seenRunning = true; }
      else if (meshing && job.status === "queued") { message = meshRequest.seenRunning ? `Mesh build for ${name}: another attempt is queued.` : `${meshRequest.label} requested for ${name}. ${window.shipCFDQueueNote(latestState, job.job_id)}`; active = true; }
      else if (job?.accepted_mesh && !meshRequest.wasAccepted) message = `Mesh built for ${name}. Review its checks and the 3D mesh before continuing to Solve.`;
      else if (meshing && job.status === "recovery_required") { message = `The mesh build for ${name} was interrupted. Recover the case before continuing.`; error = true; }
      else if (meshing && meshRequest.seenActive) { message = `The mesh build for ${name} ended: ${outcome}. Select the case to see its mesh status and log.`; error = outcome !== "cancelled"; }
      else return;
      if (active) { meshRequest.seenActive = true; meshRequest.shown = message; } else meshRequest = null;
      if ($("mesh-build-status").textContent !== message || $("mesh-build-status").classList.contains("error") !== error) meshFeedback(message, error, false);
      for (const id of ["mesh-action-status", "mesh-build-status"]) $(id).classList.toggle("progress", active);
    }
    const simulationTime = value => Number.isFinite(value) ? Number(value.toPrecision(12)).toLocaleString("en", {maximumSignificantDigits:12}) : "—";
    function continuationRecord(run) {
      let entry = continuationRecords.get(run.run_id);
      if (!entry || entry.input_sha256 !== run.input_sha256) {
        entry = {input_sha256:run.input_sha256, preview:null, additional_time:null, write_interval:null, message:"", error:false};
        continuationRecords.set(run.run_id, entry);
      }
      return entry;
    }
    function continuationValues(preview) {
      const additional = number("continuation-additional"), interval = number("continuation-write-interval");
      const end = Number.isFinite(preview?.checkpoint_time_s) ? preview.checkpoint_time_s + additional : NaN;
      let error = "";
      if (!Number.isFinite(additional) || additional <= 0) error = "Enter a positive amount of additional physical simulation time.";
      else if (!Number.isFinite(end) || end <= preview.checkpoint_time_s) error = "The new target time must be later than the saved time.";
      else if (!Number.isFinite(interval) || interval <= 0 || interval > additional) error = "Enter a positive output interval no greater than the added time.";
      else {
        // The solver counts its saves from the saved time it continues from, so the solution at
        // the new target is saved only when the added time is a whole number of intervals.
        const writes = additional / interval;
        if (!Number.isFinite(writes) || Math.abs(writes-Math.round(writes)) > 1e-9*writes) error = `The output interval must divide the added time of ${simulationTime(additional)} s exactly, so that the solution at the new target time is saved. For 3 s added, for example, use 1 s or 0.5 s.`;
      }
      return {additional, interval, end, error};
    }
    function continuationFailure(error, recovering = false) {
      const detail = error?.message || "The local service could not verify this saved solution.";
      if (error?.transient || /budget|time.?limit|timed out|did not answer in time|cooperative|verification.*pending/i.test(detail)) return `The saved solution check did not finish. This does not mean the solution is missing. Refresh the case status before retrying; the service may still be checking saved data. No new solve was started.\n${detail}`;
      if (/process|ownership|owner|still running|absence/i.test(detail)) return `${recovering ? "Recovery could not confirm that the old simulation has stopped." : "The saved solution cannot be checked while process ownership is uncertain."} Wait for the old simulation processes to stop, then choose Recover interrupted case again. No new solve was started.\n${detail}`;
      if (/no (?:verified |complete |usable |saved )*(?:saved )?(?:write|checkpoint)|checkpoint.*unavailable/i.test(detail)) return `No usable saved solution has been confirmed. Review the details before deciding whether to start from 0 s. Earlier fields and results are retained.\n${detail}`;
      return `${recovering ? "Recovery" : "Continuation"} could not be completed. Review this message before checking the saved solution again. Keep the saved files unchanged; earlier results remain available in View saved results. No new solve was started.\n${detail}`;
    }
    function renderContinuation(run) {
      if (!run || bridge.demo) return;
      if (continuationSelected && continuationSelected !== run.run_id) {
        const previous = continuationRecords.get(continuationSelected);
        if (previous) { previous.preview = null; previous.additional_time = null; previous.write_interval = null; previous.message = ""; previous.error = false; }
      }
      if (continuationSelected && continuationSelected !== run.run_id && $("continuation-dialog").open) $("continuation-dialog").close();
      continuationSelected = run.run_id;
      if (quickCase(run)) return;
      const entry = continuationRecord(run), job = jobs.find(j=>j.job_id===run.run_id);
      const active = ["running","queued","stop_requested"].includes(job?.status), recovery = job?.status === "recovery_required";
      const stopped = job?.phase === "solve" && job.status === "finished";
      const attempt = job?.stage_details?.solve?.attempt || "";
      const changedAttempt = entry.attempt && attempt && entry.attempt !== attempt;
      if (active || recovery || changedAttempt) entry.preview = null;
      // Drop messages from the prior stopped state as soon as execution state
      // changes, even before its new attempt identifier arrives. Keep a new
      // recovery failure visible during subsequent polls of the same state.
      if (changedAttempt || ((active || recovery) && entry.jobStatus !== job.status)) {
        entry.message = ""; entry.error = false;
      }
      // A lost recovery response must not leave a failure from that request
      // over the later, freshly observed recovered state. This is not proof
      // of a usable checkpoint: a separate saved-solution check is required.
      if (entry.recoveryPending && stopped && !changedAttempt) {
        entry.recoveryPending = false; entry.error = false;
        entry.message = "Case recovery finished. Check the saved solution before continuing. No solver was started.";
        notify(entry.message);
      }
      if (active || changedAttempt) entry.recoveryPending = false;
      if (changedAttempt) entry.attempt = attempt;
      entry.jobStatus = job?.status;
      const preview = entry.preview, verified = Boolean(preview?.can_continue && Number.isFinite(preview.checkpoint_time_s));
      const needsMesh = stateSolveBlocked(run) || preview?.next_action === "new_mesh";
      const cannotResume = preview?.can_continue === false && ["fresh_solve", "new_mesh"].includes(preview.next_action);
      const failedCheck = preview?.can_continue === false;
      const checkError = entry.error && !preview;
      if (continuationRun !== run.run_id) {
        continuationRun = run.run_id;
        $("continuation-additional").value = entry.additional_time ?? 3;
        $("continuation-write-interval").value = entry.write_interval ?? run.solver_settings?.write_interval ?? 1;
      }
      let title, detail, severity = "info";
      if (entry.checking) { title = "Checking saved solution…"; detail = entry.recovering ? "Checking that earlier simulation processes have stopped, then verifying the saved flow data. This can take up to 150 seconds. No new solve is started." : "Checking that the saved flow data are complete and match this case's mesh and solver settings. The solver remains stopped."; severity = "progress"; }
      else if (recovery) { title = "Interrupted case · verification required"; detail = "The application stopped unexpectedly. Recover this case to confirm that old simulation processes have stopped and check the saved solutions. The solver will remain stopped until you choose Continue."; severity = "warning"; }
      else if (active && !connected) { title = "Connection lost · status unknown"; detail = `Last received status: ${job.status.replaceAll("_", " ")}. Reconnect before checking saved solutions; no stop or restart has been confirmed.`; severity = "warning"; }
      else if (active) { title = `Case ${job.status.replaceAll("_", " ")}`; detail = "Continuation controls are unavailable while this case is active or queued. Stop the case and wait for confirmed termination before checking saved solutions."; severity = "progress"; }
      else if (!job?.accepted_mesh) { title = "Accepted mesh required"; detail = "Build and accept this case's mesh before starting a solve. There is no verified saved flow solution to continue."; }
      else if (job?.continuation_pending && job.status === "finished") {
        title = job.outcome === "failed" ? "Resources prevented the saved continuation from starting" : "Saved continuation was cancelled before it started";
        const reason = job.outcome === "failed" && job.detail ? job.detail + " " : "";
        detail = reason + 'Your saved solution is available. Choose "Resume saved continuation" to run to the saved target, or Solver settings for a solve from 0 s.';
      }
      else if (job?.continuation_pending && job.status === "paused") { title = "Saved continuation is paused"; detail = "This continuation paused when the app closed. Choose \"Resume saved continuation\" to continue from its saved solution. Reopening the app did not restart the solver."; severity = "warning"; }
      else if (!stopped) { title = "No stopped solver output to continue"; detail = "Start fresh solve begins from initialized flow at 0 s. Once a solve stops and complete fields have been saved, check them here to continue."; }
      else if (needsMesh) { title = "Prepare a new mesh before solving"; detail = preview?.next_action === "new_mesh" ? preview.reason : "This case uses mesh settings that are not supported for resistance calculations in this version. Choose Fine or Extra fine in Mesh setup, prepare a new case, and start from 0 s. Existing results will be kept."; severity = "warning"; }
      else if (verified) { title = `Saved solution available at ${simulationTime(preview.checkpoint_time_s)} s`; detail = preview.proof_kind === "recovered_after_process_absence" ? "The recovered data are complete and match their mesh. Their state before the interruption cannot be confirmed. Progress after this saved time cannot be recovered. Review the additional time, then choose Continue." : preview.proof_kind === "legacy_reverified" ? "The older saved solution is complete and matches its mesh. This check cannot establish whether the files were changed before it. Review the additional time, then choose Continue." : "The saved solution is complete and matches this case's mesh and solver settings. Review the additional time, then choose Continue."; severity = ["legacy_reverified", "recovered_after_process_absence"].includes(preview.proof_kind) ? "warning" : "success"; }
      else if (failedCheck) { title = cannotResume ? "This saved solution cannot be continued" : preview.verification_pending ? "Saved solution check did not finish" : "Saved solution could not be checked"; detail = preview.reason || "The saved data could not be checked. Review the technical details before trying again."; if (preview.next_action === "recover") detail += " Choose Recover interrupted case first."; else if (preview.next_action === "wait") detail += " Wait for the case to stop, then check again."; severity = "warning"; }
      else if (checkError) { title = "Saved solution check failed"; detail = entry.message; severity = "warning"; }
      else { title = "Find where this solution can resume"; detail = "Check the saved data to find the latest usable solution. Solver progress may be later than the most recent complete save."; }
      $("continuation-state").className = `diagnostic ${severity}`;
      $("continuation-state-title").textContent = title; $("continuation-state-detail").textContent = detail;
      const recordedTime = Number.isFinite(job?.checkpoint_time_s) ? job.checkpoint_time_s : NaN;
      $("continuation-checkpoint").textContent = cannotResume || needsMesh ? "Unavailable" : verified ? `${simulationTime(preview.checkpoint_time_s)} s` : Number.isFinite(recordedTime) ? `${simulationTime(recordedTime)} s · ${recovery ? "needs checking" : job?.continuation_pending ? "checked on resume" : "check before continuing"}` : "Not checked";
      $("continuation-original-end").textContent = `${simulationTime(preview?.original_end_time_s ?? run.solver_settings?.end_time)} s`;
      const observedTime = preview?.observed_solver_time_s ?? job?.stage_details?.solve?.simulation_time_s;
      $("continuation-observed").textContent = `${Number.isFinite(observedTime) ? `Last time reported by the solver: ${simulationTime(observedTime)} s. This may be later than the usable saved solution. ` : "The last solver progress time is not available. "}The original target is the requested stopping time, not the time reached.`;
      const technical = preview?.technical_detail || (verified && preview.proof_kind !== "guarded_exit" ? preview.verification_note : "");
      $("continuation-technical").hidden = !technical;
      $("continuation-technical-detail").textContent = technical || "";
      const values = continuationValues(preview);
      $("continuation-new-end").textContent = cannotResume || needsMesh ? "Cannot continue" : verified && Number.isFinite(values.end) ? `${simulationTime(values.end)} s` : job?.continuation_pending && Number.isFinite(run.solver_settings?.end_time) ? `${simulationTime(run.solver_settings.end_time)} s` : "Not calculated";
      $("continuation-calculation").textContent = needsMesh ? "Prepare a new Fine or Extra fine mesh, then start from 0 s." : cannotResume ? "Start a new solution from 0 s to run this case again. Existing results will be kept." : verified && Number.isFinite(values.end) ? `${simulationTime(preview.checkpoint_time_s)} s saved + ${simulationTime(values.additional)} s added = ${simulationTime(values.end)} s new target.` : job?.continuation_pending && Number.isFinite(recordedTime) ? `Saved continuation: ${simulationTime(recordedTime)} s to ${simulationTime(run.solver_settings?.end_time)} s. Its source is checked again before the solver starts.` : checkError ? "The check failed. Review the issue above before retrying; no continuation target is available yet." : failedCheck ? preview.verification_pending ? "Retry the saved solution check to calculate the new target time." : "Continuation is unavailable until the issue above is resolved." : "Choose \"Check saved solution\" to find the time you can resume from.";
      const blocked = busy || jobBusy || !connected || Boolean(latestState.worker_error);
      $("continuation-recover").hidden = !recovery && preview?.next_action !== "recover";
      $("continuation-recover").disabled = busy || jobBusy || !connected || job?.can_recover === false;
      // A continuation cancelled before it started is resumed, not checked: it has no saved time of its own yet.
      $("continuation-check").hidden = recovery || cannotResume || needsMesh || Boolean(job?.continuation_pending && stopped);
      $("continuation-check").disabled = blocked || !stopped;
      $("continuation-check").textContent = verified ? "Recheck saved solution" : failedCheck || checkError ? "Retry saved solution check" : "Check saved solution";
      $("continuation-resume").hidden = !job?.continuation_pending || !["paused", "finished"].includes(job.status);
      $("continuation-resume").disabled = blocked || !runtime?.preflight_passed || jobs.some(j=>j.status === "recovery_required");
      $("continuation-additional").disabled = $("continuation-write-interval").disabled = blocked || !stopped || !verified;
      $("continuation-fields").hidden = cannotResume || needsMesh;
      $("continuation-start").hidden = cannotResume || needsMesh;
      $("continuation-fresh").hidden = needsMesh || !stopped || !failedCheck || !["fresh_solve", "review_saved_files"].includes(preview.next_action);
      $("continuation-fresh").disabled = blocked || !runtime?.preflight_passed || jobs.some(j=>j.status === "recovery_required") || !job?.accepted_mesh;
      $("continuation-mesh").hidden = !needsMesh;
      $("continuation-mesh").disabled = busy || jobBusy;
      $("continuation-start").disabled = blocked || !stopped || !verified || Boolean(values.error) || !runtime?.preflight_passed || jobs.some(j=>j.status === "recovery_required") || stateSolveBlocked(run);
      $("continuation-start").textContent = verified && Number.isFinite(values.end) && values.additional > 0 ? `Continue from ${simulationTime(preview.checkpoint_time_s)} s to ${simulationTime(values.end)} s` : "Continue from saved time";
      // Highlight the next useful step, including the fresh-solve fallback.
      // Styling does not change focus, validation, or confirmation behaviour.
      const primaryAction = recovery ? "recover" : needsMesh ? "mesh" : !$("continuation-resume").hidden ? "resume" : cannotResume ? "fresh" : verified ? "start" : "check";
      for (const action of ["recover", "resume", "mesh", "fresh", "start", "check"]) {
        const button = $(`continuation-${action}`);
        button.classList.toggle("primary", action === primaryAction && !button.hidden);
      }
      $("continuation-results").disabled = busy || jobBusy;
      const partials = preview?.partial_times || [];
      $("continuation-partials").hidden = !partials.length;
      const partialKey = JSON.stringify(partials);
      if ($("continuation-partial-list").dataset.key !== partialKey) {
        $("continuation-partial-list").dataset.key = partialKey; $("continuation-partial-list").replaceChildren();
        for (const partial of partials) { const item = document.createElement("li"); item.textContent = String(partial); $("continuation-partial-list").append(item); }
      }
      const feedback = (checkError && stopped && !needsMesh ? "" : entry.message) || (verified ? values.error || (!connected ? "Connection unavailable. Reconnect to the local application before continuing." : latestState.worker_error ? "Resolve the worker issue before continuing. The saved solution remains available." : !runtime?.preflight_passed ? "Simulation support is unavailable. Restore the local runtime before continuing this verified saved solution." : jobs.some(j=>j.status === "recovery_required") ? "Recover the other interrupted case before starting new work." : "") : "");
      $("continuation-feedback").hidden = !feedback; $("continuation-feedback").textContent = feedback;
      $("continuation-feedback").classList.toggle("error", entry.error || Boolean(verified && values.error));
      $("continuation-feedback").setAttribute("role", entry.error || (verified && values.error) ? "alert" : "status");
    }
    function stateSolveBlocked(run) { return meshEstimates[run.run_id]?.numerical_guidance?.mesh_solve_allowed === false; }
    function openContinuation(run) {
      if (!run || quickCase(run)) return;
      section("run", "solve"); casesUI.select(run.run_id, "solve");
      $("continuation-case-name").textContent = caseName(run);
      renderContinuation(run);
      if (!$("continuation-dialog").open) $("continuation-dialog").showModal();
      $("continuation-heading").focus({preventScroll:true});
    }
    function acceptContinuationPreview(run, preview) {
      const entry = continuationRecord(run); entry.preview = preview;
      entry.attempt = jobs.find(j=>j.job_id===run.run_id)?.stage_details?.solve?.attempt || "";
      if (preview.can_continue) {
        if (entry.additional_time === null) entry.additional_time = preview.suggested_additional_time_s > 0 ? preview.suggested_additional_time_s : 3;
        if (entry.write_interval === null) entry.write_interval = preview.write_interval_s ?? run.solver_settings?.write_interval ?? 1;
        continuationRun = "";
      }
      return entry;
    }
    async function checkContinuation(run) {
      if (!run || busy || jobBusy) return;
      const job = jobs.find(j=>j.job_id===run.run_id);
      if (job?.status !== "finished" || job.phase !== "solve") { renderContinuation(run); return; }
      const entry = continuationRecord(run); entry.checking = true; entry.message = ""; entry.error = false;
      entry.attempt = job.stage_details?.solve?.attempt || "";
      jobBusy = true; showRuns(prepared);
      try { const preview = await bridge.continuationPreview(run); if (casesUI.selected() === run.run_id) acceptContinuationPreview(run, preview); else entry.preview = null; }
      catch (error) { entry.preview = null; entry.message = continuationFailure(error); entry.error = true; }
      finally { entry.checking = false; jobBusy = false; await refresh(); }
    }
    async function continueSaved(run) {
      if (!run || busy || jobBusy) return;
      const entry = continuationRecord(run), displayed = entry.preview, values = continuationValues(displayed);
      if (!displayed?.can_continue || values.error) { renderContinuation(run); return; }
      jobBusy = true; entry.message = "Rechecking the saved solution before continuation…"; entry.error = false;
      const span = `from ${simulationTime(displayed.checkpoint_time_s)} s to ${simulationTime(values.end)} s`;
      pendingRequest = {run_id: run.run_id, title: "Continue saved solution · request in progress", detail: `Rechecking the saved solution before continuing ${span}. The solver has not started; the previous solve's record returns if the request stops.`};
      showRuns(prepared);
      let submissionStarted = false;
      try {
        const current = await bridge.continuationPreview(run);
        if (casesUI.selected() !== run.run_id) { entry.preview = null; notify("Case selection changed. No continuation was started. Select the case and check its saved solutions again."); return; }
        acceptContinuationPreview(run, current);
        if (!current.can_continue) { entry.message = ""; return; }
        if (current.checkpoint_sha256 !== displayed.checkpoint_sha256 || current.checkpoint_time_s !== displayed.checkpoint_time_s || JSON.stringify(current.partial_times || []) !== JSON.stringify(displayed.partial_times || [])) {
          entry.message = "The available saved solution changed. Review the updated saved time and new target time, then choose Continue again."; return;
        }
        let acceptRollback = false;
        if (current.requires_rollback_confirmation) {
          acceptRollback = await confirmAction(`Continue from the complete ${simulationTime(current.checkpoint_time_s)} s write?`, `Progress after ${simulationTime(current.checkpoint_time_s)} s will not be used. Later incomplete or inconsistent writes will be set aside only in the new continuation copy; the original partial files, logs and earlier results remain saved. The solver will continue the saved flow solution to ${simulationTime(values.end)} s. It cannot resume the exact interrupted instant.`, `Continue to ${simulationTime(values.end)} s`, "Keep case stopped");
          if (!acceptRollback) { entry.message = "Continuation cancelled. The case remains stopped and all saved files are retained."; return; }
        }
        submissionStarted = true;
        pendingRequest = {...pendingRequest, detail: `Preparing the continuation ${span}: saving the new version and checking the saved solution. The solver starts after this.`}; showRuns(prepared);
        const result = await bridge.continueSolve(run, {additional_time:values.additional, checkpoint_sha256:current.checkpoint_sha256, accept_rollback:acceptRollback, write_interval:values.interval});
        entry.message = "";
        await refresh();
        const next = result.runs?.[0] || prepared.find(r=>r.run_id === result.run_id);
        if ($("continuation-dialog").open) $("continuation-dialog").close();
        section("run", "solve"); if (next) casesUI.select(next.run_id, "solve");
        notify(`Continuation requested from ${simulationTime(current.checkpoint_time_s)} s to ${simulationTime(values.end)} s for ${caseName(next || run)}. Results and Visualization will follow this continuation; previous files remain saved in the project folder.`);
      } catch (error) { pendingRequest = null; entry.message = submissionStarted ? `The continuation request could not be confirmed. Review the refreshed case status before repeating it; it may already be queued or running. Earlier settings, saved files and results are retained.\n${error.message}` : continuationFailure(error); entry.error = true; notify(entry.message, true); }
      finally { pendingRequest = null; jobBusy = false; await refresh(); }
    }
    async function confirmFreshSolve(run) {
      const job = jobs.find(j=>j.job_id===run.run_id);
      if (job?.phase !== "solve" || (!job.stage_details?.solve && job.status !== "finished")) return true;
      if (quickCase(run)) return confirmAction(`Run ${caseName(run)} again?`, "The solver starts from a uniform stream on the accepted mesh. Earlier logs and results are retained.", "Start fresh solve", "Keep previous run");
      const unavailable = continuationRecord(run).preview?.can_continue === false;
      return confirmAction(`Start ${caseName(run)} from 0 s?`, unavailable ? "This starts a new flow solution at 0 s using the accepted mesh. Earlier execution logs, saved solutions and results remain available." : "A fresh solve uses the accepted mesh and initializes a new flow solution at 0 s. To add time to the saved solution, choose Keep saved solution, then Continue saved solution for this case. Earlier execution logs, fields and results remain saved.", "Start fresh solve", "Keep saved solution");
    }
    // A confirmation that changes nothing already saved (a save under a free name) is not styled as
    // a destructive action.
    function confirmAction(title, detail, action, keep="Keep running", danger=true) {
      const dialog=$("action-dialog");
      $("action-heading").textContent=title;$("action-detail").textContent=detail;$("action-detail").hidden=!detail;$("action-confirm").textContent=action;$("action-keep").textContent=keep;
      $("action-confirm").classList.toggle("danger-button",danger);$("action-confirm").classList.toggle("primary",!danger);
      return new Promise(resolve=>{
        let accepted=false;
        const confirm=()=>{accepted=true;dialog.close();},cancel=()=>dialog.close();
        const closed=()=>{$("action-confirm").removeEventListener("click",confirm);$("action-keep").removeEventListener("click",cancel);resolve(accepted);};
        $("action-confirm").addEventListener("click",confirm);$("action-keep").addEventListener("click",cancel);dialog.addEventListener("close",closed,{once:true});dialog.showModal();$("action-keep").focus();
      });
    }
    async function removeCase(run) {
      if(!run||busy||jobBusy)return;
      if(!await confirmAction(`Remove ${caseName(run)} from the workspace?`,"The case is then listed on Build mesh only, marked Removed. Its saved files, execution history and results are retained. Use Restore beside its status there to use it again. Active or interrupted work must be stopped or recovered first.","Remove case","Keep case"))return;
      jobBusy=true;showRuns(prepared);
      try{await bridge.deleteCase(run);await refresh();notify(`${caseName(run)} removed from the workspace. Its saved data and results are retained.`);}
      catch(error){notify(error.message,true);}
      finally{jobBusy=false;showRuns(prepared);}
    }
    async function restoreCase(run) {
      if(!run||busy||jobBusy)return;jobBusy=true;showRuns(prepared);
      try{await bridge.restoreCase(run);await refresh();notify(`${caseName(run)} restored. Select it in the case list to continue.`);}
      catch(error){notify(error.message,true);}
      finally{jobBusy=false;showRuns(prepared);}
    }
    async function purgeCase(run) {
      if(!run||busy||jobBusy)return;
      if(!await confirmAction(`Permanently delete ${caseName(run)}?`,"This cannot be undone. All saved settings for this case, its mesh, solve files, analyses and named workspace folder will be deleted. Exported copies elsewhere are kept. Shared preparation history and source geometry remain. Deletion is blocked if another case still uses this mesh or saved solution.","Delete permanently","Keep saved case"))return;
      jobBusy=true;showRuns(prepared);notify(`Deleting ${caseName(run)}…`);
      try{await bridge.purgeCase(run);await refresh();notify(`${caseName(run)} permanently deleted. Exported copies elsewhere were kept.`);}
      catch(error){await refresh();notify(error.message,true);}
      finally{jobBusy=false;showRuns(prepared);}
    }
    async function reviewWslMemory() {
      try { await bridge.reviewWslMemory(); notify("Review the shared WSL allowance in the Windows dialog."); }
      catch(error) { notify(error.message,true); }
    }
    $("review-wsl-memory").addEventListener("click",reviewWslMemory);
    async function operate(action, run, label) {
      if (!run || jobBusy || busy) return;
      if (action === "review_wsl_memory") { await reviewWslMemory(); return; }
      if (action === "start_solve") { await startRun(run); return; }
      if (action === "continue_solve") { openContinuation(run); return; }
      if (action === "recover") {
        if (!quickCase(run) && jobs.find(j=>j.job_id===run.run_id)?.phase === "solve") openContinuation(run);
        if (!await confirmAction(`Recover ${caseName(run)}?`, quickCase(run) ? "Check that the old processes stopped. This keeps the earlier attempt and starts no work. An interrupted Quick solve must start again." : "Recovery checks that the old simulation processes have stopped and verifies the preserved attempt. Complete saved solutions may then be available for continuation. The interrupted timestep and unsaved progress may be lost. All saved files, execution logs and earlier results are retained. Recovery does not start the solver.", "Verify and recover", "Keep case stopped")) return;
      }
      // What is sent says which decision was confirmed, and for which state of the job:
      // "cancel_queued" for a request that has not started, "stop" for a running job,
      // each with the revision of the job state the dialog was built from. That state is read
      // once, here, before any question is asked. The service refuses when the job has left the
      // status or has been committed again since, so neither a job that started while the dialog
      // was open nor a later request or attempt of the same case is stopped on the strength of an
      // answer given for another state.
      const seen = ["stop","stop_now"].includes(action) ? jobs.find(j=>j.job_id===run.run_id) : null;
      let request = action, queuedWork = "";
      // a solve that is stopping is finishing its time step and saving it. Stop now
      // ends that wait; the solver is then stopped at once, as every Stop did before.
      if (action === "stop_now" && !await confirmAction(`Stop ${caseName(run)} now, without waiting for the save?`, quickCase(run) ? "An incomplete Quick solve gives no estimate. A new solve starts from the beginning." : "The solver is stopped at once. The time step it is saving may be lost; the run can then be continued only from the last complete save before it. Saved fields are kept, then checked.", "Stop now", "Keep waiting")) return;
      if (action === "stop" && seen?.status === "queued") {
        // A queued request has started nothing: cancelling it loses no work.
        const work = queuedWork = seen.phase === "mesh" ? "mesh build" : "solve";
        request = "cancel_queued";
        if (!await confirmAction(`Cancel the queued ${work} of ${caseName(run)}?`, `This ${work} has not started, so no work is lost. The case, its completed stages and its logs are kept, and you can request the ${work} again. Other queued cases are unchanged.`, "Cancel request", "Keep in queue", false)) return;
      }
      else if (action === "stop" && seen?.phase === "solve" && quickCase(run)) {
        if (!await confirmAction(`Stop ${caseName(run)}?`, "An incomplete Quick solve gives no estimate. The accepted mesh and previous results are kept. The next solve starts from a uniform stream.", "Stop case")) return;
      }
      else if (action === "stop") {
        const isMesh=seen?.phase==="mesh";
        let title=`Stop ${caseName(run)}?`,warning="";
        if(!isMesh){
          jobBusy=true;showRuns(prepared);notify("Checking the force averaging samples before stopping…");
          try{
            const entered=$("result-run").value===run.run_id?$("average-start").value.trim():"";
            const advice=bridge.stopAdvice?await bridge.stopAdvice(run,entered===""?null:Number(entered)):null;
            if(advice?.status==="insufficient"){
              title=`Stop with only ${advice.sample_count} / ${advice.minimum_samples} averaging samples?`;
              warning=`${caseName(run)}: the ${advice.window_basis} window (${simulationTime(advice.window_start_s)}–${simulationTime(advice.last_force_time_s)} s) currently has ${advice.sample_count} force samples; normal resistance-averaging checks require at least ${advice.minimum_samples}. Short diagnostic averages may still be generated without convergence or a confidence interval. Saved field intervals are separate. You can still inspect complete saved fields. `;
            }else if(advice?.status!=="ready")warning="The force-sample count could not be verified. Stopping may leave too few samples for resistance averaging. Complete saved fields can still be inspected. ";
          }catch{warning="The force-sample count could not be verified. Stopping may leave too few samples for resistance averaging. Complete saved fields can still be inspected. ";}
          finally{jobBusy=false;showRuns(prepared);}
        }
        if(!await confirmAction(title,isMesh?"The mesh job will stop. A partly built mesh is not accepted; this stage may need to restart. Completed stages and logs are retained. Other queued cases are unchanged.":warning+"The solver finishes its current time step, saves it and then stops, so the run can be continued from that time. On a large mesh this can take a few minutes; Stop now ends the wait. Saved fields are kept, then checked. Other queued cases are unchanged.","Stop case"))return;
      }
      const meshAction = casesUI.stage() === "mesh";
      const actionFeedback = meshAction ? meshFeedback : (message, error = false) => notify(message, error, true);
      if (action === "recover") { const entry = continuationRecord(run); entry.checking = true; entry.recovering = true; entry.recoveryPending = false; entry.error = false; entry.message = "Verifying the interrupted case and its saved data. This can take up to 150 seconds. No solver is started."; }
      meshRequest = meshAction && ["mesh","retry","resume"].includes(action) ? {runId: run.run_id, label, wasAccepted: Boolean(jobs.find(j=>j.job_id===run.run_id)?.accepted_mesh), seenActive: false, seenRunning: false} : null;
      jobBusy = true; actionFeedback(`${label} requested for ${caseName(run)}…`); showRuns(prepared);
      let recovered = false;
      try {
        const result = await bridge.job(request, run, seen?.revision);
        if (action === "retry" && result?.phase === "mesh" && result?.status === "paused") await bridge.job("resume",run);
        if (action === "recover") { recovered = true; const entry = continuationRecord(run); entry.preview = null; entry.message = "Case recovered. The solver remains stopped. Check the saved solution before continuing."; entry.error = false; }
        actionFeedback(request === "cancel_queued" ? `Queued ${queuedWork} of ${caseName(run)} cancelled. It had not started.` : quickCase(run) && ["stop","stop_now"].includes(action) && seen?.phase === "solve" ? "Stop requested. Waiting for the Quick solve to finish stopping." : action === "stop_now" ? "Immediate stop requested for this case. Waiting for confirmed termination; the time step being saved may be lost." : action === "stop" ? seen?.phase === "solve" ? "Stop requested for this case. The solver is finishing its current time step and saving it; this can take a few minutes. Stop now ends the wait." : "Stop requested for this case. Waiting for confirmed termination." : action === "recover" ? "Case recovered. No solver was started; saved outputs remain available." : `${label} requested for ${caseName(run)}.`);
      }
      catch (error) {
        if (action === "recover") { const entry = continuationRecord(run); entry.message = continuationFailure(error, true); entry.error = true; entry.recoveryPending = Boolean(error?.transient || error instanceof TypeError); actionFeedback(entry.message, true); }
        else { meshRequest = null; actionFeedback(`${error.message} Refreshing saved status.`, true); }
      }
      finally { if (action === "recover") { const entry = continuationRecord(run); entry.checking = false; entry.recovering = false; } jobBusy = false; await refresh(); }
      if (recovered && !quickCase(run) && jobs.find(j=>j.job_id===run.run_id)?.phase === "solve") await checkContinuation(run);
    }
    async function openSolverFiles(run) {
      if(!run||busy||jobBusy||!bridge.openFolder)return;
      jobBusy=true;showRuns(prepared);
      try{await showFolder(await bridge.openFolder("solve",run));}
      catch(error){notify(error.message,true);}
      finally{jobBusy=false;showRuns(prepared);}
    }
    function openSolver(run) {
      if (quickCase(run)) return;
      const job = jobs.find(j => j.job_id === run?.run_id);
      if (!run || !job?.accepted_mesh || !["waiting","paused","finished"].includes(job.status)) { notify("An accepted, stopped mesh is required before solver setup.", true); return; }
      solverTarget = run;
      section("run","solve");
      $("solver-source").replaceChildren();
      const option = document.createElement("option"); option.value = run.run_id; option.textContent = caseName(run); $("solver-source").append(option);
      $("solver-source").value = run.run_id;
      $("solver-case-name").textContent = caseName(run);
      $("solver-continuation-note").hidden = !job.continued_from;
      $("end-time").value = run.solver_settings?.end_time ?? 60;
      $("write-interval").value = run.solver_settings?.write_interval ?? 1;
      $("surfaces-every-save").checked = run.surfaces_every_save === true;
      $("animation-frames").checked = run.animation_frames === true;
      all('input[name="solver-mode"]').forEach(control=>{control.checked=control.value==="update_current";});
      $("solver-status").textContent = "";
      $("solver-dialog").dataset.durationEdited="false";
      solverDurationWarning();
      if (!$("solver-dialog").open) $("solver-dialog").showModal();
    }
    async function startRun(run) {
      if(!run||busy||jobBusy)return;
      if (quickCase(run) && !window.shipCFDSolverDefined(latestState,run)) {
        notify("This Quick case has no iteration target. Save a new case in Mesh setup.",true); return;
      }
      if(!window.shipCFDSolverDefined(latestState,run)){openSolver(run);return;}
      // A continued version runs from its saved time: a solve from 0 s needs settings of its own,
      // saved as a new version, so its button opens Solver settings and launches nothing.
      if(jobs.find(j=>j.job_id===run.run_id)?.continued_from){openSolver(run);return;}
      if (!await confirmFreshSolve(run)) return;
      jobBusy=true;showRuns(prepared);notify(`Checking the saved mesh for ${caseName(run)}…`);
      try{
        const state=await bridge.state();executionState(state);showRuns(state.runs||[]);
        const current=prepared.find(r=>r.run_id===run.run_id),job=jobs.find(j=>j.job_id===run.run_id);
        if(!current||!job?.accepted_mesh||!["waiting","paused","finished"].includes(job.status))throw Error("A stopped, accepted mesh is required before starting this solve. Refresh and review the case status.");
        if(state.worker_error||(state.jobs||[]).some(j=>j.status==="recovery_required"))throw Error("Resolve the interrupted worker before starting a solve.");
        if(job.continuation_pending)throw Error("This case has a saved continuation. Use Resume saved continuation, or save new fresh solve settings before starting from 0 s.");
        if(job.status==="finished")await bridge.job("retry",current);
        await bridge.job(job.status==="paused"?"resume":"solve",current);
        section("run","solve");casesUI.select(current.run_id,"solve");notify(quickCase(current) ? `Quick estimate requested for ${caseName(current)} · ${current.declared_iterations} iterations.` : `Fresh solve requested from 0 s to ${simulationTime(current.solver_settings.end_time)} s for ${caseName(current)}.`,false,true);
      }catch(error){notify(error.message,true);}
      finally{jobBusy=false;await refresh();}
    }
    function updateRuntimeNotice() {
      const resourceBlock = runtime?.resources?.execution_block;
      const quickBlock = window.shipCFDQuickBlock(runtime, methodsUI.value());
      $("runtime-label").textContent = resourceBlock ? "Resources need attention" : quickBlock ? "Quick estimate unavailable" : runtime?.preflight_passed ? "Simulation engine ready" : "Simulation engine unavailable";
      $("runtime-detail").textContent = resourceBlock || quickBlock || runtime?.detail || "The simulation engine has not passed its startup checks.";
      $("runtime-box").hidden = !resourceBlock && !quickBlock && Boolean(runtime?.preflight_passed);
    }
    function executionState(state) {
      latestState = state; resultsUI.update(state); viewUI.update(state);
      jobs = state.jobs || []; runtime = state.runtime; connected = true;
      lastStateAt = new Date().toISOString(); root.dataset.connection = "connected";
      const resources = runtime?.resources;
      const memoryWarning=window.shipCFDMemoryWarning(resources);
      $("resource-warning").textContent=memoryWarning;$("resource-warning").hidden=!memoryWarning;
      if (resources) {
        $("review-wsl-memory").hidden = !resources.can_review_wsl_memory || !bridge.reviewWslMemory;
        if (!coresChosen && Number.isInteger(resources.default_processes)) $("cores").value = resources.default_processes;
        $("cores").readOnly=$("process-mode").value==="automatic";
        const host=resources.windows_host;
        $("resource-detail").textContent = `${host?.installed_memory_bytes?`Windows RAM: ${display(host.installed_memory_bytes/1024**3)} GiB. `:""}${resources.physical_cores_available ?? "Unknown"} physical CPU cores. Available Linux RAM: ${display(resources.memory_available_bytes/1024**3)} GiB; swap: ${display(resources.swap_total_bytes/1024**3)} GiB. Automatic: ${resources.default_processes ?? 1} CPU process${(resources.default_processes ?? 1)===1?"":"es"}.`;
      }
      meshEstimates = state.mesh_estimates || {};
      const choices=(state.runs||[]).filter(r=>meshEstimates[r.run_id]?.resolved);
      const old=$("setup-run").value, signature=JSON.stringify(choices.map(r=>[r.run_id,r.display_name]));
      if($("setup-run").dataset.signature!==signature){$("setup-run").dataset.signature=signature;$("setup-run").replaceChildren();choices.forEach(r=>{const option=document.createElement("option");option.value=r.run_id;option.textContent=caseName(r);$("setup-run").append(option);});if(choices.some(r=>r.run_id===old))$("setup-run").value=old;}
      const resourceBlock=resources?.execution_block;
      updateRuntimeNotice();
      $("execution-label").textContent = state.worker_error ? "Worker needs attention" : resourceBlock ? "Resources need attention" : runtime?.preflight_passed ? "Simulation engine ready" : "Simulation engine unavailable";
      $("execution-detail").textContent = state.worker_error || resourceBlock || (jobs.some(j => j.status === "recovery_required") ? "An interrupted job needs recovery before new work can start." : runtime?.preflight_passed ? "" : runtime?.detail || "The simulation engine has not passed its startup checks.");
      $("execution-warning").hidden = !bridge.demo && Boolean(runtime?.preflight_passed) && !state.worker_error && !resourceBlock && !jobs.some(j=>j.status==="recovery_required");
      updateSaveStatus();
    }
    function drawSetup(){
      $("setup-attention-panel").hidden=true;
      const data=meshEstimates[casesUI.selected()],s=data?.resolved;$("resolved-panel").hidden=!s || casesUI.stage()!=="mesh";if(!s || casesUI.stage()!=="mesh")return;const d=s.domain;
      $("setup-values").replaceChildren();
      [["Reference length",`${display(s.L_pp_used)} m · ${s.length_basis}`],["Draught",`${display(s.T_used)} m · ${s.T_source.replaceAll("_"," ")}`],["Full-hull volume",`${display(s.nabla)} m³`],["Wetted area",`${display(s.S_used)} m² · ${s.S_source}`],["Computed beam",`${display(s.B_computed)} m`],["Input surface",s.half_body_input?"Half hull":"Full hull · half simulated"],["Background cells",`${d.nx} × ${d.ny} × ${d.nz} = ${(d.nx*d.ny*d.nz).toLocaleString("en")}`],["Cell width",`${display(d.h0)} m`],["Surface refinement",`${d.hull_level_min===d.hull_level_max?"level "+d.hull_level_min:`levels ${d.hull_level_min}–${d.hull_level_max}`}; ${d.boundary_layers} layers`],["Estimated y+",display(data.yplus_estimate)+(quickCase(prepared.find(r=>r.run_id===casesUI.selected()))?"":` · ${data.in_band?"within":"outside"} [30, 300]`)],["Vertical domain",`${display(d.z_bottom)} to ${display(d.z_top)} m`],["Maximum Fn in speed list",String(s.Fn_max)]].forEach(([label,value])=>{const div=document.createElement("div"),dt=document.createElement("dt"),dd=document.createElement("dd");dt.textContent=label;dd.textContent=value;div.append(dt,dd);$("setup-values").append(div);});window.shipCFDSubscripts($("setup-values"));
      const attention=$("setup-attention"),notesList=$("setup-notes"),blockReason=data.numerical_guidance?.mesh_block_reason;
      notesList.replaceChildren(); attention.replaceChildren();
      const diagnostic = window.shipcfdDiagnostic;
      // Only an unsupported mesh profile and an estimated y+ outside 30–300 stop a solve (the queue refuses
      // both). The y+ estimate has its own banner above this panel, so it is not repeated here.
      const blocking="Must be resolved before solving", advisory="Does not stop the solve · results may be less accurate";
      for (const warning of data.numerical_guidance?.mesh_warnings || []) diagnostic(attention, warning === blockReason ? blocking : advisory, warning, warning === blockReason ? "error" : "warning");
      const notes = [...new Set(s.notes || [])];
      notes.forEach(note => {
        let text = String(note).replace(/np\.float64\(([-+.0-9eE]+)\)/g, "$1");
        // A bow direction used as the user set it is their choice, said in Hull where it is made.
        // Here it is a line of the record, not a check needing attention.
        if (text.startsWith("WARNING: orientation auto-check disabled")) text = "Bow direction: used as set in Hull, without the automatic check.";
        if (/\b(error|failed|fatal|warning)\b|warn-only/i.test(text)) {
          const shown = text.replace(/^WARNING:\s*/, ""); // the item's label already says it is a warning
          diagnostic(notesList, "Check this input", shown, "warning");
          diagnostic(attention, advisory, shown, "warning");
          return;
        }
        // Information: no repeated heading; a short "topic:" prefix is shown in bold.
        const item=document.createElement("li"),detail=document.createElement("p"),topic=text.match(/^([^:]{1,40}):\s+(.+)$/s);
        item.className="diagnostic info check-note";
        if(topic){const key=document.createElement("strong");key.textContent=topic[1];detail.append(key," ",topic[2]);}else detail.textContent=text;
        item.append(detail);notesList.append(item);
      });
      const chosenRun=prepared.find(r=>r.run_id===casesUI.selected());
      $("setup-attention-heading").textContent=`Checks needing attention${chosenRun?` · ${caseName(chosenRun)}`:""}`;
      $("setup-attention-panel").classList.toggle("blocking",Boolean(attention.querySelector(".diagnostic.error")));
      $("setup-attention-panel").hidden=!attention.children.length;
      const views = [{id:"domain-plot",axis:"waterplane",title:"Waterplane · z = 0",vmin:d.y_side,vmax:0}, {id:"domain-profile",axis:"profile",title:"Centreplane profile · y = 0",vmin:d.z_bottom,vmax:d.z_top}];
      const xmin=Math.min(d.x_inlet,d.x_outlet),xmax=Math.max(d.x_inlet,d.x_outlet);
      const visible=views.map(view=>({...view,width:$(view.id).clientWidth,height:$(view.id).clientHeight})).filter(view=>view.width>10&&view.height>10);
      if(!visible.length)return;
      // One metres-per-pixel factor keeps the two hull sections directly comparable.
      const factor=Math.min(...visible.flatMap(view=>[(view.width-100)/(xmax-xmin),(view.height-108)/(view.vmax-view.vmin)]));
      for (const view of visible) {
        const {id,axis,title,vmin,vmax,width,height}=view,plot=$(id),ratio=devicePixelRatio||1;
        plot.width=width*ratio;plot.height=height*ratio;
        const context=plot.getContext("2d");context.setTransform(ratio,0,0,ratio,0,0);context.clearRect(0,0,width,height);context.font="12px system-ui";
        const color=getComputedStyle(root).color,w=(xmax-xmin)*factor,h=(vmax-vmin)*factor,left=(width-w)/2,top=46+(height-108-h)/2,bottom=top+h,right=left+w;
        const x=value=>left+(value-xmin)*factor,y=value=>bottom-(value-vmin)*factor;
        context.strokeStyle=color;context.fillStyle=color;context.lineWidth=1;context.strokeRect(left,top,w,h);
        context.textAlign="left";context.fillText(`${title} · x increases →`,left,19);
        context.setLineDash([5,4]);context.beginPath();context.moveTo(left,y(0));context.lineTo(right,y(0));context.stroke();context.setLineDash([]);
        const sections=s.hull_sections?.[axis] || [];
        context.save();context.beginPath();context.rect(left-1,top-1,w+2,h+2);context.clip();
        context.strokeStyle="#237caf";context.lineWidth=2;
        for(const polyline of sections){if(polyline.length<2)continue;context.beginPath();polyline.forEach((point,i)=>i?context.lineTo(x(point[0]),y(point[1])):context.moveTo(x(point[0]),y(point[1])));context.stroke();}
        context.restore();
        const ax=right-12,ay=top+20,len=Math.min(80,w*.25);
        context.strokeStyle=color;context.fillStyle=color;context.beginPath();context.moveTo(ax,ay);context.lineTo(ax-len,ay);context.lineTo(ax-len+7,ay-4);context.moveTo(ax-len,ay);context.lineTo(ax-len+7,ay+4);context.stroke();context.textAlign="right";context.fillText("Flow −x",ax,ay+17);
        context.textAlign="left";context.fillText(`Outlet x=${display(d.x_outlet)} m`,x(d.x_outlet),bottom+22);context.textAlign="right";context.fillText(`Inlet x=${display(d.x_inlet)} m`,x(d.x_inlet),bottom+22);
        context.textAlign="left";context.fillText(axis==="waterplane"?`y=${display(vmin)} to 0 m · dashed centreplane`:`z=${display(vmin)} to ${display(vmax)} m · dashed waterline`,left,height-10);
        if(!sections.length){context.textAlign="center";context.fillText("Hull section unavailable for this saved case",width/2,top+h*.6);}
        window.shipCFDMark(context,width,height);
      }
    }
    $("setup-run").addEventListener("change",drawSetup);
    ["domain-plot","domain-profile"].forEach(id=>new ResizeObserver(drawSetup).observe($(id)));
    matchMedia("(prefers-color-scheme: dark)").addEventListener("change",drawSetup);
    window.shipCFDOnTheme?.(drawSetup);
    async function refresh() {
      if (appClosing) return;
      try {
        const state = await bridge.state(); if (appClosing) return;
        executionState(state);
        if (!restoredProject) {
          const projectEpoch=assetEpoch,project = await bridge.project();
          if (!dirty && assetEpoch===projectEpoch) await restoreProject(project);
          restoredProject = true;
        }
        showRuns(state.runs || []);
        if (selected === "run" && casesUI.stage() === "solve") await resultsUI.live(state, casesUI.selected());
        if (connectionFailed) { connectionFailed = false; notify("Connection restored. Saved case status is up to date; no jobs were restarted."); }
      }
      catch (error) {
        connected = false; connectionFailed = true; root.dataset.connection = "lost";
        showRuns(prepared);
        const detail = `Current job status is unknown.${lastStateAt ? ` Last successful status: ${new Date(lastStateAt).toLocaleString()}.` : ""} The worker may still be running; no stop or restart has been confirmed. Save diagnostics below to retain the last received log. If reopening fails on Windows, open HullCFD setup and select Show log.`;
        $("runtime-label").textContent = $("execution-label").textContent = "Connection lost · status unknown";
        $("runtime-detail").textContent = $("execution-detail").textContent = detail;
        $("runtime-box").hidden = false;
        $("execution-warning").hidden = false;
        notify(`Connection unavailable: ${error.message} ${detail}`, true);
      }
    }
    $("close-app").hidden = bridge.demo;
    $("close-app").addEventListener("click", async () => {
      if(busy || navigationPending || appClosing)return;
      navigationPending = true;
      let active = false, solving = null, saveFirst = null;
      try {
        // One question when nothing is running: the save choice is that question
        // when setup changes are unsaved, otherwise a plain Yes / No.
        const wasDirty = dirty;
        if(dirty){const choice=await navigationChoice("Save setup changes before closing?","Unsaved setup changes will be lost when this window closes. Prepared cases and saved simulation output are kept.","Save and close","Close without saving");if(choice==="stay")return;if(choice==="save"&&!await saveDraft())return;}
        active = jobs.some(j => ["running", "queued", "stop_requested"].includes(j.status));
        const stopping = jobs.some(j => j.status === "stop_requested");
        solving = jobs.find(j => j.phase === "solve" && j.status === "running");
        if (quickCase(solving) || jobs.some(j => quickCase(j) && j.phase === "solve" && j.status === "stop_requested")) {
          if (!await confirmAction("Close while a Quick solve is active?", "Closing stops the solve and pauses the queue. An incomplete solve gives no estimate and must start again. Completed results are kept.", "Stop work and close", "Keep app open")) return;
        } else if (stopping) {
          // A requested stop is still writing or checking its last save.
          if (!await confirmAction("Stopping is not finished. Close anyway?", "The solver has not yet confirmed that it stopped and saved its last solution. If you close now, that save may be incomplete and results since the previous complete save may be lost. Keep the app open until the solve shows that it has stopped.", "Close anyway", "Keep app open")) return;
        } else if (solving && bridge.job) {
          // the running solve can save its time step first; the queue is paused, as on
          // every close, and the application closes when the solver has ended.
          const choice = await navigationChoice("A solve is running. Save its current time step before closing?", "Save, then close: the solver finishes its current time step, saves it and stops, so the run can be continued from that time; the queue is paused and the application then closes. On a large mesh this can take a few minutes. Close now: the solver is stopped at once and the run can be continued only from its last complete save. Completed stages, logs and saved solutions are kept either way.", "Save, then close", "Close now");
          if (choice === "stay") return;
          saveFirst = choice === "save" ? solving : null;
        } else if (active) {
          if (!await confirmAction("Stop background work and close HullCFD?", "Closing the application stops active mesh or solver jobs and pauses the queue. Completed stages, logs and saved solutions are kept. A partial mesh may need to restart; the current solver timestep may be lost. A new checkpoint is not guaranteed. This window will close after the application accepts the request.", "Stop work and close", "Keep app open")) return;
        } else if (!wasDirty && !await confirmAction("Do you want to close Hull Resistance CFD?", "", "Yes", "No")) return;
      } finally { navigationPending = false; }
      appClosing = true; $("close-app").disabled = true;
      const kept = active ? "Active work is stopped and the queue paused. Completed stages, logs and saved solutions are kept." : "Saved projects, meshes and results are kept.";
      showClosed("Closing Hull Resistance CFD…", saveFirst ? "The solver is finishing its current time step and saving it. The application closes when it has stopped." : active ? "Stopping active work and pausing the queue; saved files are kept." : kept);
      try {
        if (saveFirst) {
          const run = prepared.find(item => item.run_id === saveFirst.job_id);
          if (!run) throw Error("The running case is not in the case list any more, so its solve was not asked to save.");
          await bridge.job("stop_hold", run, saveFirst.revision);
          const asked = Date.now();
          for (;;) {
            await new Promise(resolve => setTimeout(resolve, 1000));
            const current = (await bridge.state()).jobs?.find(j => j.job_id === saveFirst.job_id);
            if (!current || !["running", "stop_requested"].includes(current.status)) break;
            showClosed("Closing Hull Resistance CFD…", `The solver is finishing its current time step and saving it… ${Math.round((Date.now() - asked) / 1000)} s. The application closes when it has stopped; this can take a few minutes on a large mesh.`);
          }
        }
        const reply = await bridge.close();
        if (reply?.closing !== true) throw Error("The application did not acknowledge the close request. This window has been kept open.");
        // The service has accepted and stops by itself. The app's own window closes now, as in Wave Loads and
        // Motions; a browser tab that was reused may refuse, and then shows the closed page below.
        window.close();
        const started = Date.now();
        for (;;) {
          await new Promise(resolve => setTimeout(resolve, 500));
          try { await bridge.health(); }
          catch {
            showClosed("Hull Resistance CFD is closed", `${kept} You can close this window. To use the tool again, open it from its shortcut.`);
            window.close();
            return;
          }
          const seconds = Math.round((Date.now() - started) / 1000);
          showClosed("Closing Hull Resistance CFD…", seconds < 30
            ? `${active ? "Waiting for active work to stop" : "Stopping the local service"}… ${seconds} s. Saved files are kept.`
            : `The local service is still stopping after ${seconds} s. Wait before opening HullCFD again. If the window remains unresponsive, open HullCFD setup and select Show log.`);
        }
      } catch (error) {
        // The workspace returns; keyboard focus returns to the control that can retry.
        showClosed(); appClosing = false; $("close-app").disabled = false; notify(`${error.message} If normal close stays unavailable on Windows, open HullCFD setup and select Show log.`, true);
        $("close-app").focus();
      }
    });
    // After Close application is confirmed, the workspace gives way to one message, which says when the tool is closed.
    function showClosed(title, text) {
      const first = !root.classList.contains("app-is-closed");
      root.classList.toggle("app-is-closed", Boolean(title));
      $("app-closed").hidden = !title;
      if (!title) return;
      for (const dialog of root.querySelectorAll("dialog[open]")) dialog.close();
      $("app-closed-title").textContent = title; $("app-closed-text").textContent = text;
      if (first) $("app-closed-title").focus();
    }
    async function restoreInput(data, epoch = ++assetEpoch) {
      if (!data || epoch !== assetEpoch) return false;
      const bytes = data.hull_upload_id ? await bridge.hullBytes(data.hull_upload_id) : Uint8Array.from(atob(data.hull_base64), c => c.charCodeAt(0)).buffer;
      if (epoch !== assetEpoch) return false;
      parseSurface(bytes, data.filename); // reject malformed saved geometry before changing any inputs
      draftSolver = {end_time:data.end_time, write_interval:data.write_interval};
      const olderMesh = data.mesh_preset && !["coarse", "fine-fs-coarse", "extra-fine"].includes(data.mesh_preset);
      const fields = {"file-unit":"units_to_metres","scale-denominator":"scale_denominator",orientation:"orientation",draught:"draught",volume:"volume",length:"length",rho:"rho",nu:"nu",area:"area",beam:"beam","form-factor":"form_factor","speed-unit":"speed_unit","mesh-preset":"mesh_preset",cores:"n_cores","end-time":"end_time","write-interval":"write_interval"};
      Object.entries(fields).forEach(([id,key]) => { $(id).value = ["area","beam"].includes(id) ? "" : data[key] ?? (key === "speed_unit" ? "fn" : key === "form_factor" ? 0 : ""); });
      // Retain the saved case exactly. A different preset requires the user's
      // selection and a new preparation; never relabel an existing old mesh.
      if (olderMesh) $("mesh-preset").value = "";
      $("mesh-preset-notice").hidden = !olderMesh;
      $("mesh-preset-notice").textContent = olderMesh ? "This project was saved with older mesh settings. Choose a resolution above, then click Save. Existing meshes and results will be kept." : "";
      $("water-type").value=["fresh","sea"].includes(data.water_type)?data.water_type:"manual";$("water-temperature").value=data.water_temperature_c??15;waterPending=updateWater();
      $("speeds").value = data.fn_sweep.join(", "); lastSpeedUnit = data.speed_unit || "fn";
      await setAsset(bytes, data.filename);
      if (epoch !== assetEpoch) return false;
      $("trust-declared-orientation").checked = data.trust_declared_orientation === true;
      $("keel-to-z0").checked = data.keel_to_z0 === true;
      if (data.hull_upload_id) asset.upload_id = data.hull_upload_id;
      automaticProcessMode();
      await waterPending;
      if (epoch !== assetEpoch) return false;
      dirty = false;
      return true;
    }
    let folderEpoch = 0;
    async function showFolder(folder, savedMessage = "") {
      if (!folder) return;
      const epoch = ++folderEpoch;
      let current = folder;
      if (savedMessage) notify(`${savedMessage} Opening the saved folder…`);
      try {
        const start = Date.now();
        while (["pending","claimed"].includes(current.status) && bridge.folderStatus && Date.now() - start < 6000) {
          await new Promise(resolve=>setTimeout(resolve,300));
          if (epoch !== folderEpoch) return;
          current = await bridge.folderStatus(folder.request_id);
        }
      } catch { current = {...current, message:"Folder opening could not be confirmed. Your saved files are retained."}; }
      if (epoch !== folderEpoch) return;
      if (current.status === "requested") {
        notify(`${savedMessage ? savedMessage + " " : ""}The folder was requested in your file browser.`);
        return;
      }
      $("folder-message").textContent = `${savedMessage ? savedMessage + " " : ""}${current.message || (["pending","claimed"].includes(current.status) ? "Folder opening has not been confirmed yet. Copy this path to open it yourself." : "The file browser could not open automatically. Copy this path to open the folder.")}`;
      $("folder-path").value = current.explorer_path || current.path || "";
      $("folder-copy").disabled = !$("folder-path").value;
      $("folder-copy-status").textContent = "";
      if (!$("folder-dialog").open) $("folder-dialog").showModal();
    }
    $("folder-close").addEventListener("click",()=>$("folder-dialog").close());
    $("folder-copy").addEventListener("click",async()=>{
      const field = $("folder-path"); if (!field.value) return;
      try { if (!navigator.clipboard?.writeText) throw Error("Clipboard unavailable"); await navigator.clipboard.writeText(field.value); $("folder-copy-status").textContent="Folder path copied."; }
      catch { field.focus(); field.select(); $("folder-copy-status").textContent="Path selected. Press Ctrl+C (or Cmd+C) to copy it."; }
    });
    // One project file is kept in the workspace and restored when the app opens; the button beside
    // Save shows its folder. Every file of every case is under that folder, but a case's
    // mesh and solver files are in folders named by identifiers, and the named case folder holds
    // Linux links that Windows Explorer cannot open. With a case selected in Build mesh, Solve or
    // Results, the button therefore also opens that case's actual mesh and solver folders.
    all(".project-location").forEach(button=>{
      button.disabled=Boolean(bridge.demo);
      button.addEventListener("click",async()=>{
        if (busy || bridge.demo) return;
        try {
          const project = await bridge.openFolder("workspace");
          const id = selected === "results" ? $("result-run").value : selected === "run" ? casesUI.selected() : "";
          const run = prepared.find(item => item.run_id === id), opened = [];
          if (run) for (const [kind, name] of [["mesh_files", "mesh"], ["solve", "solver"]]) {
            // A case without that folder yet, or a folder that cannot be opened, is passed over.
            try { if (["pending","claimed","requested"].includes((await bridge.openFolder(kind, run)).status)) opened.push(name); } catch {}
          }
          await showFolder(project);
          if (opened.length && project.status !== "unavailable") notify(`The project folder and the ${opened.join(" and ")} folder${opened.length > 1 ? "s" : ""} of ${caseName(run)} were requested in your file browser.`);
        }
        catch(error){notify(error.message,true);}
      });
    });
    all("[data-save-stage]").forEach(button => {
      button.disabled = Boolean(bridge.demo);
      button.addEventListener("click", async () => {
        button.disabled=true;
        try { await saveDraft(); } finally { button.disabled=Boolean(bridge.demo); }
      });
    });
    $("save-case-stage").addEventListener("click", async()=>{
      const run = prepared.find(r=>r.run_id===casesUI.selected()); if (!run || busy || bridge.demo) return;
      const stage = casesUI.stage() === "mesh" ? "mesh" : "run";
      busy=true;showRuns(prepared);notify(stage === "mesh" ? "Saving the accepted mesh record…" : "Saving this case's run status…");
      try { const result=await bridge.saveStage(stage,null,run); const message=result?.warning || (stage === "mesh" ? `Mesh saved for ${caseName(run)}.` : `Run status saved for ${caseName(run)}.`); notify(message); await showFolder(result?.folder,message); }
      catch(error){notify(error.message,true);}finally{busy=false;await refresh();}
    });
    function solverDurationWarning() {
      const flow = solverTarget ? number("end-time")*solverTarget.U/solverTarget.length : NaN;
      $("solver-duration-warning").hidden = (!window.shipCFDSolverDefined(latestState,solverTarget)&&$("solver-dialog").dataset.durationEdited!=="true") || !Number.isFinite(flow) || flow >= 10.6;
      $("solver-duration-warning").textContent = `Short run: ${display(flow)} flow-through times (end time × U / Lpp), below the shortest reference run of 10.6. Increase end time and review force settling; low-speed cases may need 90 s or longer. The analysis defaults to the final 50%.`;
    }
    $("end-time").addEventListener("input",()=>{$("solver-dialog").dataset.durationEdited="true";solverDurationWarning();});
    // Saves the solver settings; a solve is started with the selected case's own button.
    async function saveSolver() {
      if (!solverTarget || busy || jobBusy) return;
      const end = number("end-time"), interval = number("write-interval");
      if (!Number.isFinite(end) || end <= 0 || !Number.isFinite(interval) || interval <= 0 || interval > end) { $("solver-status").textContent = "Enter positive times; the output interval must not exceed the end time."; return; }
      const writes = end / interval;
      if (!Number.isFinite(writes) || Math.abs(writes-Math.round(writes)) > 1e-9*writes) { $("solver-status").textContent = "Choose an output interval that divides the end time, so a final field is saved (for example, 60 s and 1 s)."; return; }
      const mode=root.querySelector('input[name="solver-mode"]:checked')?.value || "update_current";
      const surfaces=$("surfaces-every-save").checked, frames=$("animation-frames").checked;
      busy = true; ["apply-solver","solver-close","end-time","write-interval","surfaces-every-save","animation-frames"].forEach(id=>$(id).disabled=true);all('input[name="solver-mode"]').forEach(control=>{control.disabled=true;});
      $("solver-status").textContent = "Checking the saved mesh and solver settings…";
      try {
        const current = await bridge.state(); executionState(current); showRuns(current.runs || []);
        if (current.worker_error || (current.jobs || []).some(j=>j.status==="recovery_required")) throw Error("Resolve the interrupted worker before starting or changing a solve.");
        let run = solverTarget;
        // A continued version always gets new settings from 0 s, even with the same values.
        const continued = (current.jobs || []).some(j=>j.job_id===run.run_id && j.continued_from);
        if (mode === "create_new" || continued || !window.shipCFDSolverDefined(current,run) || end !== run.solver_settings?.end_time || interval !== run.solver_settings?.write_interval || surfaces !== (run.surfaces_every_save === true) || frames !== (run.animation_frames === true)) {
          const result = await bridge.solverSettings(run, end, interval, mode, surfaces, frames);
          const state = await bridge.state(); executionState(state); showRuns(state.runs || []);
          run = prepared.find(r => r.run_id === result.mesh_reused_run_id);
          if (!run) throw Error("Settings were saved, but the updated case was not returned. Refresh the case list before starting.");
          solverTarget = run; $("solver-case-name").textContent = caseName(run); casesUI.select(run.run_id, "solve");
        }
        $("solver-dialog").close();section("run","solve");casesUI.select(run.run_id,"solve");
        const savedMessage = `Solve settings saved for ${caseName(run)}: target ${simulationTime(run.solver_settings.end_time)} s, fields every ${simulationTime(run.solver_settings.write_interval)} s${run.surfaces_every_save ? ", 3D surfaces at every save" : ""}${run.animation_frames ? ", free surface saved for an animation" : ""}.`;
        notify(savedMessage,false,true);
        if (bridge.saveStage) {
          try { const saved = await bridge.saveStage("solver",null,run); const message=saved?.warning || savedMessage; notify(message,false,true); await showFolder(saved?.folder,message); }
          catch(error) { notify(`${savedMessage} The folder record could not be saved: ${error.message}`,true); }
        }
        await refresh();
      } catch(error) { $("solver-status").textContent = error.message; notify(error.message,true); }
      finally { busy=false; ["apply-solver","solver-close","end-time","write-interval","surfaces-every-save","animation-frames"].forEach(id=>$(id).disabled=false);all('input[name="solver-mode"]').forEach(control=>{control.disabled=false;});showRuns(prepared); }
    }
    $("cluster-export").addEventListener("click",async()=>{
      const run=prepared.find(r=>r.run_id===casesUI.selected());if(!run||busy)return;
      busy=true;$("cluster-export").disabled=true;$("cluster-status").textContent="Packaging the prepared case and cluster instructions…";
      try{await bridge.clusterExport(run);$("cluster-status").textContent="Cluster ZIP downloaded. Follow its README on the cluster, then return the ZIP made by its result-packing command to this case.";}
      catch(error){$("cluster-status").textContent=error.message;}
      finally{busy=false;$("cluster-export").disabled=false;}
    });
    $("cluster-import").addEventListener("click",()=>{if(busy)return;$("cluster-file").value="";$("cluster-file").click();});
    $("cluster-file").addEventListener("change",async event=>{
      const file=event.target.files[0],run=prepared.find(r=>r.run_id===casesUI.selected());if(!file||!run||busy)return;
      busy=true;$("cluster-import").disabled=true;$("cluster-status").textContent="Importing and checking the returned case identity…";
      try{if(file.size>512*1024*1024)throw Error("Returned ZIP exceeds the 512 MiB import limit.");const result=await bridge.clusterImport(run,file);await refresh();$("cluster-status").textContent=`External results imported · completion unverified. ${result.analysis_id?"A diagnostic analysis is available in Results.":result.analysis_error||"No analysis could be produced; imported files were retained."}`;}
      catch(error){$("cluster-status").textContent=error.message;}
      finally{busy=false;$("cluster-import").disabled=false;}
    });
    $("apply-solver").addEventListener("click",()=>saveSolver());
    $("solver-close").addEventListener("click",()=>$("solver-dialog").close());
    $("solver-dialog").addEventListener("cancel",event=>{if(busy)event.preventDefault();});
    $("continuation-close").addEventListener("click",()=>$("continuation-dialog").close());
    $("continuation-check").addEventListener("click",()=>checkContinuation(prepared.find(r=>r.run_id===casesUI.selected())));
    $("continuation-fresh").addEventListener("click",async()=>{
      const run = prepared.find(r=>r.run_id===casesUI.selected());
      $("continuation-dialog").close();
      await startRun(run);
    });
    $("continuation-mesh").addEventListener("click",()=>{
      $("continuation-dialog").close(); section("mesh"); focusChoice("mesh-preset");
    });
    $("mesh-preset").addEventListener("change",()=>{ $("mesh-preset-notice").hidden = true; showMeshEstimate(); });
    $("continuation-recover").addEventListener("click",()=>operate("recover",prepared.find(r=>r.run_id===casesUI.selected()),"Recover interrupted case"));
    $("continuation-resume").addEventListener("click",async()=>{await operate("resume",prepared.find(r=>r.run_id===casesUI.selected()),"Resume saved continuation");if ($("continuation-dialog").open && ["queued","running"].includes(jobs.find(j=>j.job_id===casesUI.selected())?.status)) $("continuation-dialog").close();});
    $("continuation-start").addEventListener("click",()=>continueSaved(prepared.find(r=>r.run_id===casesUI.selected())));
    for (const id of ["continuation-additional", "continuation-write-interval"]) $(id).addEventListener("input",()=>{
      const run = prepared.find(r=>r.run_id===casesUI.selected()); if (!run) return;
      const entry = continuationRecord(run); entry.additional_time = $("continuation-additional").value; entry.write_interval = $("continuation-write-interval").value; entry.message = ""; entry.error = false; renderContinuation(run);
    });
    $("continuation-results").addEventListener("click",()=>{
      const run = prepared.find(r=>r.run_id===casesUI.selected()); if (!run) return;
      const versions = (latestState.retained_runs || prepared).filter(r=>(r.case_id || r.run_id)===(run.case_id || run.run_id)).slice().sort((a,b)=>(b.case_version || 1)-(a.case_version || 1));
      const saved = versions.find(r=>(latestState.analyses || []).some(a=>a.run_id===r.run_id)) || versions.find(r=>(latestState.executions || []).some(e=>e.run_id===r.run_id)) || run;
      if ($("continuation-dialog").open) $("continuation-dialog").close();
      $("result-run").value = saved.run_id; $("result-run").dispatchEvent?.(new Event("change", {bubbles:true})); section("results");
    });
    window.addEventListener("beforeunload", event => { if (dirty && !bridge.demo && !appClosing) { event.preventDefault(); event.returnValue = ""; } });
    async function prepareCases() {
      if (!bridge.demo && !methodsUI.value()) {
        meshFeedback("Choose a calculation method before saving.", true);
        return false;
      }
      if (busy || jobBusy) { meshFeedback("Another action is still in progress. Wait for it to finish."); return; }
      if (!["hull", "condition", "mesh"].every(stepReady)) { meshFeedback($("notice").textContent, true, false); return; }
      clearTimeout(meshYplusTimer); meshYplusPending = refreshMeshEstimate(); await meshYplusPending;
      if (busy || jobBusy) { meshFeedback("Another action is still in progress. Wait for it to finish."); return; }
      const blocked = meshBlock();
      if (blocked) { meshFeedback(blocked, true, false); focusChoice("mesh-preset"); return; }
      if (!bridge.demo) {
        if (savePending) return false;
        savePending = true;
        try { if (!await confirmSaveCases()) return false; } finally { savePending = false; }
        if (busy || jobBusy) { meshFeedback("Another action is still in progress. Wait for it to finish."); return false; }
      }
      const controls = [...all("input,select,textarea,#choose-hull,#use-example,#prepare,#cluster-export,#cluster-import")];
      const disabled = controls.map(control => control.disabled);
      const releaseNavigation=holdSetupNavigation();
      let success=false;
      try {
        busy = true; root.setAttribute("aria-busy", "true");updateSaveStatus();
        controls.forEach(control => { control.disabled = true; });
        meshFeedback(bridge.demo ? "Previewing the selected setup…" : "Checking the hull and saving case files…");
        const result = await bridge.prepare(await request());
        resolvedDraft = result.runs[0]?.draught ?? null; draw(); dirty = false; caseNameEdited = false; $("case-name").value = "";
        savedDraftKey=draftKey(draftSnapshot());preparedDraftKey=draftKey(draftSnapshot(),true);draftSavedAt=new Date().toLocaleTimeString([], {hour:"2-digit",minute:"2-digit"});success=true;savedLength=modelLength();
        if (!bridge.demo) { const state = await bridge.state(); executionState(state); showRuns(state.runs || []); }
        else showRuns(result.runs);
        casesUI.select("", "mesh");
        meshFeedback(bridge.demo ? "Preview only. No files or meshes were created." : `${result.runs.length} case${result.runs.length===1?"":"s"} saved. Continue to Build mesh, select a case and choose Build mesh. No mesh has started.`);
      } catch (error) {
        meshFeedback(`${error.message} No mesh was started.`, true);
      } finally {
        if (!bridge.demo) await refresh();
        busy = false; root.removeAttribute("aria-busy");
        controls.forEach((control, index) => { control.disabled = disabled[index]; });
        releaseNavigation();
        for(const id of ["mesh-action-status","mesh-build-status"])$(id).classList.remove("progress");
        waterControls(); showRuns(prepared);updateSaveStatus();
      }
      return success;
    }
    $("prepare").addEventListener("click", prepareCases);
    if (!bridge.demo) {
      $("prepare").disabled = true;
      $("runtime-label").textContent = "OpenFOAM execution adapter not connected";
      $("runtime-detail").textContent = "Case preparation is available. Mesh and solve actions require the simulation engine.";
    }
    if(bridge.demo)$("prepare").textContent="Preview mesh setup";
    example(); dirty = false;
    root.dataset.started = "true"; // controls are live, even while a stored project is loading
    try {
      const state = await bridge.state();
      if (!bridge.demo) { executionState(state); const projectEpoch=assetEpoch,project = await bridge.project(); if (!dirty && assetEpoch===projectEpoch) await restoreProject(project); restoredProject = true; }
      if (!bridge.demo && state.runs?.length) showRuns(state.runs);
      stateLoaded = true;
    } catch (error) { connectionFailed = true; notify(error.message, true); meshFeedback(error.message, true); stateLoaded = true; }
    updateSaveStatus();
    root.dataset.loaded = "true"; // the initial state and saved project have been read
    $("resolved-panel").querySelector(".domain-views").addEventListener("toggle",drawSetup);
    void prepared; void dirty;
    if (!bridge.demo) {
      // A failed close request must not permanently stop status polling.
      const poll = async () => { if (!appClosing && !busy && !jobBusy) await refresh(); setTimeout(poll, 2000); };
      setTimeout(poll, 2000);
    }
  };
})();

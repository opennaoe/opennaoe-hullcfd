// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
// The choice of a calculation method. The page offers the methods named in
// window.shipcfdMethods, which the service takes from shipcfd/methods.py. With one method there is
// no Method page: that method is the choice, and the page is the page of 1.0.x. With more, Method is
// the first page, and until a method is chosen only the pages that help to choose can be opened.
(() => {
  "use strict";
  const NAMES = {quick_estimate: "Quick estimate", time_domain: "Time-domain simulation"};
  const ORDER = Object.keys(NAMES), DEFAULT = "time_domain";
  // Pages that can be read before a method is chosen.
  const OPEN = ["method", "validation", "help"];
  const MESSAGE = "Choose a method on the Method page first.";
  const rules = {
    NAMES, ORDER, DEFAULT, OPEN, MESSAGE,
    // The methods offered, in the order of the Method page; a list that names none is the default method.
    offered: value => { const list = ORDER.filter(name => Array.isArray(value) && value.includes(name)); return list.length ? list : [DEFAULT]; },
    choice: offered => offered.length > 1,
    first: offered => offered.length > 1 ? "method" : "hull",
    initial: offered => offered.length > 1 ? "" : offered[0],
    locked: (page, value, offered) => offered.length > 1 && !offered.includes(value) && !OPEN.includes(page),
    // Only an absent method identifies a legacy setup. An unfinished or unavailable
    // choice needs an explicit selection even if only Time-domain is now offered.
    restored: (saved, offered, hasContent) => offered.includes(saved) ? saved
      : saved === undefined && hasContent && offered.includes(DEFAULT) ? DEFAULT : "",
    // In a comparison of setups, one that names no method is one of the default method.
    comparable: value => value === undefined ? DEFAULT : value,
  };
  // The setup controls future cases. A recorded case without a method is from 1.0.x.
  const caseMethod = run => run ? (run.method ?? DEFAULT) : "";
  const caseLabel = run => NAMES[caseMethod(run)] || "Unknown method";
  // chosen: the method chosen where the page offers several, else "". The lists of cases read it.
  window.shipcfdMethodRules = {...rules, caseMethod, caseLabel, chosen: ""};

  window.createShipCFDMethods = (root, host = {}) => {
    const $ = id => root.querySelector("#" + id), all = selector => [...root.querySelectorAll(selector)];
    const offered = rules.offered(window.shipcfdMethods), choice = rules.choice(offered), field = $("method");
    const value = () => offered.includes(field.value) ? field.value : "";
    const recovery = $("method-recovery"), accept = $("use-available-method");
    const restore = (savedMethod, hasContent) => {
      field.value = rules.restored(savedMethod, offered, hasContent);
      recovery.hidden = !hasContent || !!value();
      if (!recovery.hidden) {
        const name = NAMES[savedMethod === undefined ? DEFAULT : savedMethod];
        const reason = name ? `The saved setup uses ${name}, which is unavailable in this version.`
          : "The saved setup needs a calculation method.";
        $("method-recovery-text").textContent = reason + (choice
          ? " Choose a method before saving. Your saved setup is unchanged."
          : " Your saved setup is unchanged until you choose a method and save.");
        accept.hidden = choice;
        if (!choice) accept.textContent = "Use " + NAMES[offered[0]];
      }
      apply();
    };
    accept.addEventListener("click", () => {
      if (choice || recovery.hidden) return;
      field.value = offered[0];
      field.dispatchEvent(new Event("change", {bubbles: true}));
    });
    // Verification and validation and How it works describe every method offered, whichever is chosen.
    window.createShipCFDReference(root, offered);
    const guide = choice ? window.createShipCFDGuide(root, offered) : null;
    // Every working page names the method and leads back to the choice; its lists have the cases of that method.
    const headings = {};
    if (choice) {
      for (const page of ["hull", "condition", "mesh", "run", "results", "viewer"]) {
        const line = document.createElement("p"), name = document.createElement("strong"), link = document.createElement("a");
        line.className = "setup-method";
        link.href = "#panel-method";
        link.textContent = "Change";
        link.setAttribute("aria-label", "Change the calculation method");
        line.append("Method: ", name, " · ", link);
        $("panel-" + page).querySelector(".section-heading").append(line);
        headings[page] = {line, name};
      }
      if (host.demo) {
        root.querySelector(".app-header .version").textContent = "Preview without OpenFOAM";
      }
    }
    const setText = (element, text) => { if (element.textContent !== text) element.textContent = text; };
    function speeds(values) {
      const key = value(), note = $("method-speeds");
      note.hidden = !choice || !key || key === DEFAULT || !values.length;
      if (note.hidden) return;
      const low = values.filter(fn => fn < .108 - 1e-12);
      const high = values.filter(fn => fn > .260000000001);
      const list = speeds => speeds.map(fn => Number(fn.toPrecision(6))).join(", ");
      let text = "Quick estimate accuracy was assessed at benchmark speeds from Fn 0.108 to 0.260.";
      if (values.length > 1) text += " The highest speed sets the mesh for the whole list.";
      if (low.length) text += " Values below Fn 0.108 include " + list(low) + ".";
      if (high.length) text += " Values above Fn 0.260 include " + list(high) + ".";
      if (!low.length && !high.length) text += " Check that the hull is suitable for the empirical wave estimate.";
      setText(note, text);
    }
    const meshTitle = $("heading-mesh").textContent;
    const apply = () => {
      const method = value();
      if (method) root.dataset.method = method; else delete root.dataset.method;
      window.shipcfdMethodRules.chosen = choice ? method : "";
      for (const button of all(".top-nav [data-section]")) {
        const locked = rules.locked(button.dataset.section, method, offered);
        button.classList.toggle("locked", locked);
        if (locked) button.setAttribute("aria-disabled", "true"); else button.removeAttribute("aria-disabled");
      }
      setText($("method-current"), method ? "Chosen method: " + NAMES[method] + "." : "No method is chosen yet.");
      if (!choice) return;
      for (const cell of all("[data-method-col]")) cell.classList.toggle("is-chosen", cell.dataset.methodCol === method);
      for (const {line, name} of Object.values(headings)) { line.hidden = !method; setText(name, NAMES[method] || ""); }
      const customMesh = method && method !== DEFAULT;
      $("method-mesh").hidden = !customMesh;
      setText($("method-mesh"), guide.describe(method, "mesh"));
      setText($("heading-mesh"), customMesh ? "Review the mesh and computing resources" : meshTitle);
    };
    root.classList.toggle("method-choice", choice);
    $("panel-method").hidden = true;
    root.querySelector('.top-nav [data-section="method"]').hidden = !choice;
    for (const card of all("[data-method-card]")) card.hidden = !offered.includes(card.dataset.methodCard);
    for (const cell of all("[data-method-col]")) cell.hidden = !offered.includes(cell.dataset.methodCol);
    field.value = rules.initial(offered);
    field.addEventListener("change", () => {
      if (value()) recovery.hidden = true;
      apply();
      host.changed?.(value());
    });
    apply();
    return {
      offered, choice, first: rules.first(offered), message: MESSAGE, value, speeds,
      locked: page => rules.locked(page, value(), offered),
      set: method => { field.value = offered.includes(method) ? method : ""; apply(); },
      restore,
      focus: () => (all('input[name="method"]').find(option => option.checked) || all('input[name="method"]').find(option => !option.closest("[hidden]")))?.focus(),
    };
  };
})();

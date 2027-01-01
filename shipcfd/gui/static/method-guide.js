// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
// Included only when several methods are offered.
(() => {
  "use strict";
  // The line of each method's card, and the note on its mesh in Mesh setup. The evidence and the instructions are on
  // the reference pages (knowledge.js).
  const guide = {
    quick_estimate: {
      summary: "4 hulls · 16 comparisons through Fn = 0.260 · No wave field",
      mesh: "The mesh is prescribed. It ends at the still waterplane, with eight layers along the hull for the flow near the wall. There is no air region and no refinement for waves."
    },
    time_domain: {
      summary: "12 comparisons and a grid study",
      mesh: ""
    }
  };
  window.createShipCFDGuide = (root, offered) => {
    for (const key of offered) {
      const line = document.createElement("span");
      line.className = "method-evidence";
      line.textContent = guide[key].summary;
      root.querySelector(`[data-method-card="${key}"] .method-feature`).append(line);
    }
    return {describe: (key, page) => guide[key]?.[page] || ""};
  };
})();

// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
// The frame that every OpenNAOE tool's page shares,
// around this tool's own workflow and menu: the Dark theme switch at the right end of the menu, the contents panel
// shown and hidden from the button at its left end, and links to places in the page, such as Verify the
// download in the footer. It is loaded before the page is drawn, so that a theme chosen earlier applies at once.
(() => {
  "use strict";
  const KEY = "opennaoe-theme", EVENT = "opennaoe-theme";
  const html = document.documentElement, system = matchMedia("(prefers-color-scheme: dark)");
  // The page follows the system's scheme unless the reader chooses the other one; the choice is kept in this browser
  // only, and only while it differs from the system's. The local application listens on a new port each time it
  // starts and a page's storage belongs to its port, so on 127.0.0.1 a cookie of this computer keeps it as well.
  const web = /^https?:$/.test(location.protocol);
  const recall = () => {
    let theme = null;
    try { theme = localStorage.getItem(KEY); } catch { /* storage off: the system's scheme */ }
    // A restricted preview may deny both storage and cookies. Theme persistence is optional.
    if (theme !== "dark" && theme !== "light" && web) {
      try { theme = /(?:^|;\s*)opennaoe-theme=(dark|light)(?:;|$)/.exec(document.cookie)?.[1] ?? null; }
      catch { return null; }
    }
    return theme === "dark" || theme === "light" ? theme : null;
  };
  const keep = theme => {
    try { if (theme) localStorage.setItem(KEY, theme); else localStorage.removeItem(KEY); } catch { /* not kept */ }
    if (web) {
      try { document.cookie = `${KEY}=${theme || ""}; Path=/; SameSite=Strict; Max-Age=${theme ? 34560000 : 0}`; }
      catch { /* The switch still works for this session. */ }
    }
  };
  const stored = recall();
  if (stored) html.dataset.theme = stored;
  const dark = () => html.dataset.theme ? html.dataset.theme === "dark" : system.matches;
  const setDark = value => {
    if (value === system.matches) delete html.dataset.theme; else html.dataset.theme = value ? "dark" : "light";
    keep(html.dataset.theme);
    document.dispatchEvent(new Event(EVENT));
  };
  system.addEventListener("change", () => { if (!html.dataset.theme) document.dispatchEvent(new Event(EVENT)); });
  // What draws its own colours (plots and previews) asks which theme is shown and redraws when it changes.
  window.shipCFDDark = dark;
  window.shipCFDOnTheme = redraw => document.addEventListener(EVENT, redraw);

  window.createShipCFDFrame = (root, {show}) => {
    const $ = id => root.querySelector("#" + id);
    const panel = $("contents-panel"), list = $("contents-list"), open = $("contents-toggle"), hide = $("contents-hide");
    const edge = $("contents-size"), theme = $("theme-switch");
    // the Dark theme switch: pressed while the page is dark, its knob at the right
    const pressed = () => theme.setAttribute("aria-pressed", String(dark()));
    theme.addEventListener("click", () => { setDark(!dark()); pressed(); });
    document.addEventListener(EVENT, pressed);
    pressed();

    // The contents panel. From 720 px it stands at the left under the menu and the page moves aside for it; hidden,
    // it leaves the page the whole width. It is open by default from 1360 px and hidden below until the reader shows
    // it; that choice and its width are kept in this browser only. Below 720 px it opens as a drawer over the page.
    const DOCK = matchMedia("(min-width: 720px)"), WIDE = matchMedia("(min-width: 1360px)");
    const W = {min: 240, max: 380, first: 250, page: 460, button: 30, key: 10};
    const STATE = "opennaoe-hullcfd-contents";
    const recallState = key => { try { return localStorage.getItem(key); } catch { return null; } };
    const keepState = (key, value) => { try { localStorage.setItem(key, value); } catch { /* not kept */ } };
    let choice = ["shown", "hidden"].includes(recallState(STATE)) ? recallState(STATE) : null, drawer = false;
    let wanted = Number(recallState(STATE + "-width")) || W.first, width = W.first;
    const setWidth = value => {
      const max = Math.max(W.min, Math.min(W.max, html.clientWidth - W.page));
      width = Math.round(Math.min(Math.max(value, W.min), max));
      root.style.setProperty("--contents-w", `${width}px`);
      edge.setAttribute("aria-valuemax", String(max));
      edge.setAttribute("aria-valuenow", String(width));
      edge.setAttribute("aria-valuetext", `${width} pixels`);
    };
    const choose = value => { setWidth(value); wanted = width; keepState(STATE + "-width", String(width)); };
    const apply = () => {
      const dock = DOCK.matches, side = dock && (choice ? choice === "shown" : WIDE.matches), over = !dock && drawer;
      root.classList.toggle("contents-side", side);
      root.classList.toggle("contents-drawer", over);
      panel.hidden = !(side || over);
      open.setAttribute("aria-expanded", String(side || over));
      open.title = side ? "Hide the contents" : "Contents";
      hide.textContent = dock ? "Hide" : "Close";
      for (const element of root.children) if (element !== panel && element.localName !== "dialog") element.inert = over;
      setWidth(wanted);
    };
    const closeDrawer = focusBack => { drawer = false; apply(); if (focusBack) open.focus(); };
    open.addEventListener("click", () => {
      if (DOCK.matches) { choice = root.classList.contains("contents-side") ? "hidden" : "shown"; keepState(STATE, choice); }
      else drawer = true;
      apply();
      if (!panel.hidden) (list.querySelector("a[aria-current]") ?? list.querySelector("a"))?.focus();
    });
    hide.addEventListener("click", () => {
      if (DOCK.matches) { choice = "hidden"; keepState(STATE, choice); apply(); open.focus(); } else closeDrawer(true);
    });
    panel.addEventListener("keydown", event => { if (event.key === "Escape" && drawer) { event.preventDefault(); closeDrawer(true); } });
    document.addEventListener("click", event => { if (drawer && !panel.contains(event.target) && !open.contains(event.target)) closeDrawer(false); });
    for (const query of [DOCK, WIDE]) query.addEventListener("change", () => { drawer = false; apply(); });
    addEventListener("resize", () => setWidth(wanted));
    // The width: the panel's right edge dragged, the arrow keys, Home and End on that edge, or the two buttons for a
    // pointer that cannot drag (WCAG 2.2, SC 2.5.7); a double click goes back to the first width.
    $("contents-narrower").addEventListener("click", () => choose(width - W.button));
    $("contents-wider").addEventListener("click", () => choose(width + W.button));
    let drag = null;
    edge.addEventListener("pointerdown", event => {
      if (event.button !== 0) return;
      event.preventDefault();
      edge.setPointerCapture(event.pointerId);
      drag = {x: event.clientX, w: width};
      root.classList.add("contents-sizing");
    });
    edge.addEventListener("pointermove", event => { if (drag) setWidth(drag.w + event.clientX - drag.x); });
    const drop = () => { if (!drag) return; drag = null; root.classList.remove("contents-sizing"); choose(width); };
    for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) edge.addEventListener(type, drop);
    edge.addEventListener("dblclick", () => choose(W.first));
    edge.addEventListener("keydown", event => {
      const step = {ArrowLeft: -1, ArrowRight: 1}[event.key];
      if (step) choose(width + step * (event.shiftKey ? W.button : W.key));
      else if (event.key === "Home") choose(W.min);
      else if (event.key === "End") choose(W.max);
      else return;
      event.preventDefault();
    });

    // The entries: the menu's pages in its order, each a link to its page, and under it the sections that the page
    // shows now (its headings, and the topics of How it works and Verification and validation). A section that is
    // hidden, such as a result not yet computed, has no entry, and the placeholder of an empty result is no section.
    const pages = () => [...root.querySelectorAll(".top-nav [data-section]:not([hidden])")].map(button => ({
      name: button.dataset.section, stage: button.dataset.stage || "", label: button.textContent.trim(),
      current: button.hasAttribute("aria-current"),
    }));
    let serial = 0;
    const shown = (element, page) => {
      for (let node = element.parentElement; node && node !== page; node = node.parentElement) if (node.hidden) return false;
      return true;
    };
    const sectionsOf = name => {
      const page = $("panel-" + name);
      if (!page) return [];
      return [...page.querySelectorAll("h2")]
        .filter(heading => !heading.closest(".empty-result,dialog") && shown(heading, page) && heading.textContent.trim())
        .map(heading => {
          const place = heading.closest("details.reference-section") || heading;
          if (!place.id) place.id = `contents-${name}-${++serial}`;
          return {id: place.id, label: heading.textContent.trim().replace(/\s+/g, " ")};
        });
    };
    const expanded = new Map();
    let shownPage = "", signature = "";
    const render = () => {
      const data = pages().map(page => ({...page, key: page.name + ":" + page.stage, sections: sectionsOf(page.name)}));
      const current = data.find(page => page.current)?.key || "";
      if (current !== shownPage) { expanded.clear(); shownPage = current; }    // the page shown has its sections open
      const next = JSON.stringify(data.map(page => [page.key, page.label, page.current, expanded.get(page.key), page.sections]));
      if (next === signature) return mark();
      signature = next;
      const focused = list.contains(document.activeElement) ? document.activeElement.dataset.entry : "";
      list.replaceChildren(...data.map(page => {
        const item = document.createElement("li"), row = document.createElement("div"), link = document.createElement("a");
        row.className = "contents-page";
        link.href = "#panel-" + page.name;
        link.textContent = page.label;
        link.dataset.page = page.name;
        link.dataset.stage = page.stage;
        link.dataset.entry = "page:" + page.key;
        if (page.current) { link.setAttribute("aria-current", "page"); item.className = "here"; }
        row.append(link);
        item.append(row);
        if (page.sections.length) {
          const open = expanded.has(page.key) ? expanded.get(page.key) : page.current;
          const sub = document.createElement("ul"), toggle = document.createElement("button");
          sub.id = "contents-sub-" + page.key.replace(":", "-").replace(/-$/, "");
          sub.hidden = !open;
          for (const section of page.sections) {
            const entry = document.createElement("li"), target = document.createElement("a");
            target.href = "#" + section.id;
            target.textContent = section.label;
            Object.assign(target.dataset, {page: page.name, stage: page.stage, target: section.id, entry: "section:" + page.key + ":" + section.id});
            entry.append(target);
            sub.append(entry);
          }
          toggle.type = "button";
          toggle.className = "contents-expand";
          toggle.dataset.entry = "toggle:" + page.key;
          toggle.setAttribute("aria-controls", sub.id);
          toggle.setAttribute("aria-expanded", String(open));
          toggle.setAttribute("aria-label", "Sections of " + page.label);
          toggle.addEventListener("click", () => { expanded.set(page.key, sub.hidden); render(); });
          row.append(toggle);
          item.append(sub);
        }
        return item;
      }));
      if (focused) [...list.querySelectorAll("[data-entry]")].find(element => element.dataset.entry === focused)?.focus();
      mark();
    };
    // The section being read, on the page shown: the last whose heading has passed a line a little below the menu.
    let queued = false;
    function mark() {
      queued = false;
      const line = $("app-chrome").getBoundingClientRect().bottom + 0.25 * innerHeight;
      let best = null, top = -Infinity;
      for (const link of list.querySelectorAll("li.here a[data-target]")) {
        const target = root.querySelector("#" + CSS.escape(link.dataset.target));
        const y = target && target.getClientRects().length ? target.getBoundingClientRect().top : Infinity;
        if (y <= line && y > top) { top = y; best = link; }
      }
      for (const link of list.querySelectorAll("a[data-target]")) {
        if (link === best) link.setAttribute("aria-current", "location"); else link.removeAttribute("aria-current");
      }
    }
    const queue = () => { if (!queued) { queued = true; requestAnimationFrame(render); } };
    addEventListener("scroll", () => { if (!queued) { queued = true; requestAnimationFrame(mark); } }, {passive: true});
    // Pages, results and cases appear and go; the contents follow them, but not their own changes.
    new MutationObserver(records => { if (records.some(record => !panel.contains(record.target))) queue(); })
      .observe(root, {subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ["hidden", "aria-current"]});

    // Going to a page or a place in it, from the contents or from a link in the page such as Verify the download:
    // the page is shown, a collapsed group around the place opens, and the focus moves there.
    const go = async (name, stage, id) => {
      if (await show(name, stage || undefined) === false) return;
      if (drawer) closeDrawer(false);
      const target = id ? root.querySelector("#" + CSS.escape(id)) : $("panel-" + name);
      if (!target) return;
      for (let group = target.closest("details"); group; group = group.parentElement?.closest("details")) group.open = true;
      requestAnimationFrame(() => {
        target.scrollIntoView({block: "start"});
        const focus = id ? target.matches("details") ? target.querySelector("summary") : target : target.querySelector("h1") || target;
        if (!focus.matches("a[href],button,input,select,textarea,summary,[tabindex]")) focus.setAttribute("tabindex", "-1");
        focus.focus({preventScroll: true});
      });
    };
    list.addEventListener("click", event => {
      const link = event.target.closest("a[data-page]");
      if (!link) return;
      event.preventDefault();
      go(link.dataset.page, link.dataset.stage, link.dataset.target);
    });
    root.addEventListener("click", event => {
      const link = event.target.closest('a[href^="#"]');
      if (!link || event.defaultPrevented || panel.contains(link)) return;
      const id = decodeURIComponent(link.getAttribute("href").slice(1));
      const target = id && root.querySelector("#" + CSS.escape(id)), page = target?.closest("main > section");
      if (!page) return;
      event.preventDefault();
      go(page.id.replace(/^panel-/, ""), undefined, id);
    });
    apply();
    render();
    return {refresh: queue};
  };
})();

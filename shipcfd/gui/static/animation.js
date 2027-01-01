// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
// The Animation tab of Visualization: the hull with the free surface the solver saved at
// each frame time, played on the page and saved as an animated GIF. The frames are read through the
// same saved-surface service as the Results tab, one at a time; nothing is generated from fields.
(() => {
  "use strict";
  // ---- GIF89a writer: one global colour table, LZW-compressed frames, looping ----------------------
  // The colour table is made by median cut over all frames' colours at 5 bits per channel; every
  // pixel takes the nearest table colour. One table for all frames keeps colours from flickering.
  window.shipCFDGif = (() => {
    function palette(frames) {
      const counts = new Uint32Array(32768), sums = new Float64Array(32768 * 3);
      for (const rgba of frames) for (let i = 0; i < rgba.length; i += 4) {
        const key = (rgba[i] >> 3) << 10 | (rgba[i + 1] >> 3) << 5 | rgba[i + 2] >> 3;
        counts[key]++; sums[key * 3] += rgba[i]; sums[key * 3 + 1] += rgba[i + 1]; sums[key * 3 + 2] += rgba[i + 2];
      }
      const used = []; for (let key = 0; key < 32768; key++) if (counts[key]) used.push(key);
      // Median cut: the box with the widest channel (weighted by its pixels) is split at the pixel
      // median of that channel until there are 256 boxes; each colour is its box's mean.
      const channel = (key, c) => c === 0 ? key >> 10 : c === 1 ? key >> 5 & 31 : key & 31;
      const measure = keys => {
        let best = -1, axis = 0, pixels = 0;
        for (let c = 0; c < 3; c++) { let lo = 31, hi = 0; for (const key of keys) { const v = channel(key, c); if (v < lo) lo = v; if (v > hi) hi = v; } if (hi - lo > best) { best = hi - lo; axis = c; } }
        for (const key of keys) pixels += counts[key];
        return { keys, axis, spread: best, score: best * Math.sqrt(pixels) };
      };
      const boxes = used.length ? [measure(used)] : [];
      while (boxes.length < 256) {
        let pick = -1; boxes.forEach((box, i) => { if (box.keys.length > 1 && box.spread > 0 && (pick < 0 || box.score > boxes[pick].score)) pick = i; });
        if (pick < 0) break;
        const { keys, axis } = boxes[pick];
        keys.sort((a, b) => channel(a, axis) - channel(b, axis));
        let half = 0, total = 0, cut = 1; for (const key of keys) total += counts[key];
        for (let i = 0; i < keys.length - 1; i++) { half += counts[keys[i]]; if (half >= total / 2) { cut = i + 1; break; } cut = i + 1; }
        boxes.splice(pick, 1, measure(keys.slice(0, cut)), measure(keys.slice(cut)));
      }
      const colours = boxes.map(({ keys }) => { let n = 0; const rgb = [0, 0, 0]; for (const key of keys) { n += counts[key]; for (let c = 0; c < 3; c++) rgb[c] += sums[key * 3 + c]; } return rgb.map(v => Math.round(v / n)); });
      while (colours.length < 2) colours.push([0, 0, 0]);
      const lookup = new Int16Array(32768).fill(-1);
      const index = key => {
        if (lookup[key] >= 0) return lookup[key];
        const r = (key >> 10 << 3) + 4, g = ((key >> 5 & 31) << 3) + 4, b = ((key & 31) << 3) + 4;
        let best = 0, distance = Infinity;
        colours.forEach(([cr, cg, cb], i) => { const d = (cr - r) ** 2 + (cg - g) ** 2 + (cb - b) ** 2; if (d < distance) { distance = d; best = i; } });
        return (lookup[key] = best);
      };
      // A key in a box of its own is that box's colour exactly.
      boxes.forEach(({ keys }, i) => { if (keys.length === 1) lookup[keys[0]] = i; });
      return { colours, index };
    }
    // The bytes are written into fixed-size typed chunks, not a growing array of numbers, which
    // took about ten times the file's size in memory.
    function sink() {
      const chunks = [], size = 1 << 20;
      let chunk = new Uint8Array(size), at = 0, length = 0;
      const byte = v => { if (at === size) { chunks.push(chunk); chunk = new Uint8Array(size); at = 0; } chunk[at++] = v; length++; };
      return {
        byte, bytes: (...values) => values.forEach(byte), word: v => { byte(v & 255); byte(v >> 8 & 255); },
        result: () => { const out = new Uint8Array(length); let k = 0; for (const c of chunks) { out.set(c, k); k += c.length; } out.set(chunk.subarray(0, at), k); return out; }
      };
    }
    // LZW for GIF: codes grow from minimum+1 bits to 12 bits, a clear code restarts a full table.
    function lzw(indices, minimum, out) {
      const clear = 1 << minimum, end = clear + 1;
      let size = minimum + 1, next = end + 1, table = new Map(), bits = 0, held = 0, filled = 0;
      const block = new Uint8Array(255);
      const flush = () => { out.byte(filled); for (let i = 0; i < filled; i++) out.byte(block[i]); filled = 0; };
      const emit = code => { held |= code << bits; bits += size; while (bits >= 8) { block[filled++] = held & 255; held >>>= 8; bits -= 8; if (filled === 255) flush(); } };
      out.byte(minimum);
      emit(clear);
      let prefix = indices[0];
      for (let i = 1; i < indices.length; i++) {
        const k = indices[i], key = prefix << 8 | k, known = table.get(key);
        if (known !== undefined) { prefix = known; continue; }
        emit(prefix);
        if (next === 4096) { emit(clear); table = new Map(); next = end + 1; size = minimum + 1; }
        else { if (next >= 1 << size) size++; table.set(key, next++); }
        prefix = k;
      }
      emit(prefix); emit(end);
      if (bits > 0) { block[filled++] = held & 255; if (filled === 255) flush(); }
      if (filled) flush();
      out.byte(0);
    }
    // The file is made in steps, one after the palette and one after each frame, so that the page
    // can let the browser draw and can stop between them; encode() runs all steps at once.
    function* steps(frames, width, height, delay) {
      if (!frames.length || frames.some(f => f.length !== width * height * 4)) throw Error("Every frame must be a picture of the same size.");
      const { colours, index } = palette(frames);
      yield;
      let depth = 1; while (1 << depth < colours.length) depth++;
      const table = 1 << depth, minimum = Math.max(2, depth), out = sink();
      out.bytes(..."GIF89a".split("").map(c => c.charCodeAt(0)));
      out.word(width); out.word(height); out.bytes(0xf0 | (depth - 1), 0, 0);
      for (let i = 0; i < table; i++) out.bytes(...(colours[i] || [0, 0, 0]));
      out.bytes(0x21, 0xff, 11, ..."NETSCAPE2.0".split("").map(c => c.charCodeAt(0)), 3, 1, 0, 0, 0);
      const pixels = new Uint8Array(width * height);
      for (const rgba of frames) {
        out.bytes(0x21, 0xf9, 4, 0); out.word(Math.max(1, Math.round(delay))); out.bytes(0, 0);
        out.byte(0x2c); out.word(0); out.word(0); out.word(width); out.word(height); out.byte(0);
        for (let p = 0, i = 0; p < pixels.length; p++, i += 4) pixels[p] = index((rgba[i] >> 3) << 10 | (rgba[i + 1] >> 3) << 5 | rgba[i + 2] >> 3);
        lzw(pixels, minimum, out);
        yield;
      }
      out.byte(0x3b);
      return out.result();
    }
    function encode(frames, width, height, delay) {
      const run = steps(frames, width, height, delay);
      for (;;) { const step = run.next(); if (step.done) return step.value; }
    }
    return { encode, steps };
  })();

  // The last ten seconds of the frames a solve saved, at most 31.
  const SPAN = 10, MOST = 31;
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

  window.createShipCFDAnimation = (root, bridge, host) => {
    const $ = id => root.querySelector(`#animation-${id}`);
    // generation counts the resets; a GIF being made stops when it changes.
    let renderer = null, frames = [], hull = null, range = null, index = 0, timer = 0, job = null, saving = false, key = "", generation = 0;
    const panel = $("panel"), canvas = $("canvas");
    const source = kind => (host.catalogue()?.sources || []).find(s => s.kind === kind);
    function available() {
      const times = source("animation")?.times || [];
      if (!times.length) return [];
      const last = Number(times.at(-1).time);
      return times.filter(t => Number(t.time) >= last - SPAN - 1e-9 * Math.max(1, last)).slice(-MOST);
    }
    // Times are shown to 0.01 s, or to 0.001 s where the frames are closer than 0.1 s.
    const seconds = (time, list) => { const step = list.length > 1 ? Number(list[1].time) - Number(list[0].time) : 1; return Number(time).toFixed(step < 0.1 ? 3 : 2); };
    const label = time => `t = ${seconds(time, frames.length ? frames : available())} s`;
    function busy() { return Boolean(job) || saving; }
    function controls() {
      const loaded = frames.length > 0, item = host.run(), focused = document.activeElement;
      $("load").disabled = busy() || bridge.demo || !item || !available().length;
      $("cancel").disabled = !job;
      $("play").disabled = !loaded || busy();
      $("frame").disabled = !loaded || busy();
      $("save").disabled = !loaded || busy();
      $("speed").disabled = busy();
      root.querySelectorAll("[data-animation-view]").forEach(button => { button.disabled = !loaded || saving; });
      mirrorOption();
      $("frame").max = String(Math.max(0, frames.length - 1));
      // Load and Cancel loading take turns in one place. The one shown takes the keyboard focus
      // from the one hidden, and Play takes it after frames have loaded.
      const [shown, hidden] = job ? [$("cancel"), $("load")] : [$("load"), $("cancel")];
      shown.hidden = false;
      if (focused === hidden) (!job && loaded ? $("play") : shown).focus();
      hidden.hidden = true;
      host.changed();
    }
    function describe() {
      const item = host.run(), times = available(), all = source("animation")?.times || [];
      if (bridge.demo) return host.message("Offline preview. The installed application makes animations from the free-surface frames a solve saved.");
      if (!item) return host.message(host.empty());
      if (!times.length) return host.message(host.catalogue()?.active_solve ? "The solve is running. Its animation frames can be loaded once it has stopped." : "This solve saved no animation frames. In Solve, open Solver settings, tick Save the free surface for an animation, and run the solve again.");
      if (!frames.length) host.message(`${times.length} frames saved from ${seconds(times[0].time, times)} to ${seconds(times.at(-1).time, times)} s${all.length > times.length ? ` (the last ${SPAN} s of the ${all.length} saved)` : ""}. Load animation reads them; it can take a minute.`);
    }
    function legend() {
      const shown = Boolean(range) && frames.length > 0; $("legend").hidden = !shown; if (!shown) return;
      const [low, high] = range, f = v => (Math.abs(v) < 1e-3 && v !== 0 ? v.toExponential(2) : v.toPrecision(3));
      $("max").textContent = f(high); $("mid").textContent = f((low + high) / 2); $("min").textContent = f(low);
    }
    function scene(water) {
      if (!hull) return water;
      return { ...hull, kind: "scene", patch: "combined", field: "z", values: water.values, units: "metres · wave elevation z", layers: [{ role: "hull", data: hull }, { role: "water", data: water }], decimated: hull.decimated || water.decimated, saved_faces: hull.saved_faces + water.saved_faces };
    }
    function show(k, first = false) {
      if (!frames.length || !renderer) return;
      index = Math.max(0, Math.min(frames.length - 1, k));
      const data = scene(frames[index].data);
      if (first) { renderer.setData(data); renderer.edges(false); renderer.wantMirror($("mirror").checked); }
      renderer.replace(data); mirrorOption();
      $("frame").value = String(index);
      const text = `${label(frames[index].time)} · frame ${index + 1} of ${frames.length}`;
      $("time").textContent = text; $("frame").setAttribute("aria-valuetext", text); $("clock").textContent = label(frames[index].time);
    }
    // The simulated half is shown with its reflection across the centreplane unless the user unticks Mirror: the
    // whole hull and its wave pattern (display only; nothing is computed). What the user asked for is kept apart
    // from whether the frame shown can be reflected: a frame that crosses y = 0 is drawn as it is, with the option
    // unavailable while it is shown, and the frames after it are reflected again.
    const reflectable = () => frames.length > 0 && window.shipCFD3DMath.mirrorEligible(scene(frames[index].data));
    function mirrorOption() {
      const able = reflectable();
      $("mirror").disabled = !able || busy();
      $("mirror").title = able || !frames.length ? "Reflect the simulated half across y = 0 for display only."
        : "This frame crosses the centreplane (y = 0) and is shown as it is.";
    }
    function reflect() {
      if (!renderer || !frames.length) return;
      renderer.wantMirror($("mirror").checked);
      renderer.replace(scene(frames[index].data));     // the view stays as the user has it
      mirrorOption();
    }
    function pause() { clearInterval(timer); timer = 0; $("play").textContent = "Play"; $("play").setAttribute("aria-pressed", "false"); }
    function play() {
      if (timer) { pause(); return; }
      if (!frames.length) return;
      $("play").textContent = "Pause"; $("play").setAttribute("aria-pressed", "true");
      timer = setInterval(() => show((index + 1) % frames.length), Number($("speed").value));
    }
    function check(current) { if (current !== job || current.cancelled) throw Error("Animation loading cancelled. Saved simulation files are unchanged."); }
    // The view's identity is kept here: Cancel loading clears the job's copy, and the job is
    // checked again after every request, before the next one.
    async function fetchOne(request, current) {
      let reply;
      for (let attempt = 0; ; attempt++) {
        try { reply = await bridge.viewStart(request); break; }
        catch (error) { if (error.httpStatus !== 409 || !/already loading/.test(error.message) || attempt >= 40) throw error; await sleep(500); check(current); }
      }
      const id = current.viewId = reply.view_id; check(current); controls();
      for (let polls = 0, failures = 0; ; polls++) {
        await sleep(polls ? 800 : 150); check(current);
        let status;
        try { status = await bridge.viewStatus(id); }
        catch (error) { check(current); if (error.transient && ++failures <= 10) continue; throw error; }
        check(current);
        if (status.status === "loading") continue;
        if (status.status !== "ready") throw Error(status.detail || "A frame could not be read.");
        break;
      }
      const data = await bridge.viewData(id); check(current); current.viewId = null;
      if (Object.entries(request).some(([name, value]) => data[name] !== value)) throw Error("A returned frame does not belong to the selected case and time.");
      return data;
    }
    async function load() {
      const item = host.run(), times = available(), water = source("animation"), mesh = source("mesh");
      if (busy() || bridge.demo || !item || !times.length || !water) return;
      if (host.loadingElsewhere()) { host.message("A surface is loading in Mesh or Results. Wait for it or cancel it, then load the animation."); return; }
      pause(); frames = []; hull = null; range = null; legend(); renderer?.clear();
      const current = job = { cancelled: false, viewId: null }; controls();
      const base = { run_id: item.run_id, input_sha256: item.input_sha256 };
      try {
        const hullPatch = mesh?.patches?.find(p => p.name === "hull");
        if (mesh && hullPatch) {
          host.message("Reading the hull from the accepted mesh…");
          hull = await fetchOne({ ...base, attempt: mesh.attempt, kind: "mesh", time: "0", patch: "hull", field: "mesh" }, current);
        }
        const loaded = [];
        for (const [k, t] of times.entries()) {
          host.message(`Reading frame ${k + 1} of ${times.length} (t = ${t.time} s)… Cancel loading stops it.`);
          loaded.push({ time: t.time, data: await fetchOne({ ...base, attempt: water.attempt, kind: "animation", time: t.time, patch: "interface", field: "z" }, current) });
        }
        // One colour scale for all frames, so that a colour means the same elevation in each.
        let low = Infinity, high = -Infinity;
        for (const { data } of loaded) {
          const [min, max] = window.shipCFD3DMath.valueRange(data);
          low = Math.min(low, min); high = Math.max(high, max);
        }
        for (const { data } of loaded) data.source_value_range = [low, high];
        frames = loaded; range = [low, high]; key = item.run_id + ":" + water.attempt;
        ensureRenderer(); show(0, true); legend();
        host.message(`${frames.length} frames loaded, ${label(frames[0].time)} to ${label(frames.at(-1).time).slice(4)}. ${hull ? "The hull is the accepted mesh's." : "No hull boundary was found in the mesh; the free surface is shown alone."} Colours follow the elevation on each displayed triangle, with one scale for all frames. Large surfaces are reduced for display.`);
      } catch (error) {
        if (current.viewId) void bridge.viewCancel(current.viewId).catch(() => {});
        if (current === job) { frames = []; hull = null; range = null; legend(); renderer?.clear(); host.message(error.message + (current.cancelled ? "" : " Loading animation frames stopped; the saved files are unchanged.")); }
      } finally { if (current === job) job = null; controls(); }
    }
    async function cancel() {
      if (!job || job.cancelled) return; job.cancelled = true; controls();
      // The read in progress is cancelled once, here; the loading loop then stops at its next check.
      const id = job.viewId; job.viewId = null;
      if (id) { try { await bridge.viewCancel(id); } catch (_) { /* the loop reports the cancellation */ } }
    }
    function ensureRenderer() { if (!renderer) renderer = window.createShipCFD3D(canvas, text => host.message(text)); }
    // Every frame of the GIF is the view on the page, drawn again, with the case at the top left, the
    // colour scale at the top right, the simulation time at the bottom left and OpenNAOE at the bottom
    // right.
    // What is saved is fixed when Save is chosen: the frames, their times, the scale, the case's
    // name and the speed. A reset or close while the GIF is being made stops it before anything
    // is downloaded.
    async function save() {
      if (!frames.length || busy()) return;
      const mine = generation, shot = frames.slice(), scale = [$("max").textContent, $("min").textContent];
      const name = window.shipcfdCaseName(host.run()), delay = Number($("speed").value) / 10;
      const wasPlaying = Boolean(timer), keep = index, hadFocus = document.activeElement === $("save");
      const current = () => { if (generation !== mine) throw Error("the case or its frames changed while the GIF was being made, so nothing was saved"); };
      pause(); saving = true; controls();
      try {
        const picture = new Image();
        picture.src = renderer.picture(); await picture.decode(); current();
        const width = Math.min(960, picture.width - picture.width % 2), height = Math.max(2, Math.round(picture.height * width / picture.width));
        const out = document.createElement("canvas"); out.width = width; out.height = height;
        const ctx = out.getContext("2d", { willReadFrequently: true }), rgba = [];
        const text = (words, x, y, align = "left", font = "12px sans-serif") => { ctx.save(); ctx.font = font; ctx.textAlign = align; ctx.lineJoin = "round"; ctx.lineWidth = 3; ctx.strokeStyle = "rgba(255,255,255,.9)"; ctx.fillStyle = "#182b40"; ctx.strokeText(words, x, y); ctx.fillText(words, x, y); ctx.restore(); };
        for (let k = 0; k < shot.length; k++) {
          host.message(`Making the GIF: frame ${k + 1} of ${shot.length}…`);
          show(k); const image = new Image(); image.src = renderer.picture(); await image.decode(); current();
          ctx.fillStyle = "#fff"; ctx.fillRect(0, 0, width, height); ctx.drawImage(image, 0, 0, width, height);
          text(name, 10, 18, "left", "bold 13px sans-serif");
          const x = width - 58, y = 12, gradient = ctx.createLinearGradient(x, y + 90, x, y);
          for (const f of [0, 1 / 3, 2 / 3, 1]) gradient.addColorStop(f, `rgb(${window.shipCFD3DMath.colour(f).map(v => Math.round(v * 255)).join(",")})`);
          ctx.fillStyle = gradient; ctx.fillRect(x, y, 10, 90); ctx.strokeStyle = "#8a99aa"; ctx.strokeRect(x + .5, y + .5, 9, 89);
          text(scale[0], x + 14, y + 9, "left", "11px sans-serif"); text(scale[1], x + 14, y + 90, "left", "11px sans-serif");
          text("Wave elevation z (m)", width - 8, y + 106, "right", "11px sans-serif");
          text(label(shot[k].time), 10, height - 10, "left", "12px sans-serif");
          text("OpenNAOE", width - 8, height - 10, "right", "bold 11px sans-serif");
          rgba.push(ctx.getImageData(0, 0, width, height).data);
          await sleep(0); current();
        }
        // Compressed a frame at a time, with the page drawn and the reset checked between frames.
        const run = window.shipCFDGif.steps(rgba, width, height, delay);
        let step, done = 0;
        while (!(step = run.next()).done) { host.message(done ? `Making the GIF: compressing frame ${done} of ${shot.length}…` : "Making the GIF: choosing its colours…"); done++; await sleep(0); current(); }
        const bytes = step.value;
        const link = document.createElement("a"); link.download = `${name}-animation.gif`.replace(/[^a-zA-Z0-9._-]+/g, "_");
        link.href = URL.createObjectURL(new Blob([bytes], { type: "image/gif" })); document.body.append(link); link.click(); link.remove();
        setTimeout(() => URL.revokeObjectURL(link.href), 60000);
        host.message(`Animation saved as a GIF: ${shot.length} frames, ${width} × ${height} pixels, ${(bytes.length / 1048576).toFixed(1)} MB, each frame with its simulation time.`);
      } catch (error) { host.message("The animation was not saved: " + error.message + "."); }
      finally {
        saving = false;
        if (generation === mine) { show(keep); if (wasPlaying) play(); }
        controls();
        if (hadFocus && !$("save").disabled && (document.activeElement === document.body || !document.activeElement)) $("save").focus();
      }
    }
    $("load").addEventListener("click", () => void load());
    $("cancel").addEventListener("click", () => void cancel());
    $("play").addEventListener("click", play);
    $("save").addEventListener("click", () => void save());
    $("frame").addEventListener("input", () => { pause(); show(Number($("frame").value)); });
    $("speed").addEventListener("change", () => { if (timer) { pause(); play(); } });
    $("mirror").addEventListener("change", () => { if (frames.length && !busy()) reflect(); });
    root.querySelectorAll("[data-animation-view]").forEach(button => button.addEventListener("click", () => renderer?.reset(button.dataset.animationView)));
    return {
      busy,
      // Shown: the case's frames are described; a loaded animation of the same solve is kept.
      show: () => { panel.hidden = false; ensureRenderer(); const item = host.run(), water = source("animation"); if (frames.length && key !== (item?.run_id + ":" + water?.attempt)) reset(); renderer.draw(); describe(); controls(); },
      hide: () => { pause(); panel.hidden = true; },
      update: () => { if (!panel.hidden) { describe(); controls(); } },
      reset,
      close: () => { generation++; pause(); renderer?.close(); }
    };
    function reset() { generation++; pause(); if (job) void cancel(); frames = []; hull = null; range = null; key = ""; legend(); renderer?.clear(); $("time").textContent = "No frames loaded"; $("clock").textContent = ""; controls(); }
  };
})();

// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
(() => {
  "use strict";
  window.shipcfdCaseName = run => run?.display_name || (run?.run_id ? `Case ${run.run_id.slice(0,8)} · Fn ${run.Fn}` : "Preview only");
  const family = run => run.case_id || run.run_id;
  const caseOrder = (a,b) => (b.created_at||"").localeCompare(a.created_at||"") || (a.Fn||0)-(b.Fn||0) || (a.run_id||"").localeCompare(b.run_id||"");
  window.shipCFDCaseChoices = state => {
    const current=state.runs||[],all=state.retained_runs||current,groups=new Map();
    for(const run of [...current,...all]){const key=family(run);if(!groups.has(key))groups.set(key,[]);if(!groups.get(key).some(r=>r.run_id===run.run_id))groups.get(key).push(run);}
    return [...groups.values()].map(list=>list.find(r=>current.some(c=>c.run_id===r.run_id))||list.reduce((a,b)=>(b.case_version||1)>(a.case_version||1)?b:a)).sort(caseOrder);
  };
  // The lists of the working pages. Where the application offers several methods, each list has the
  // cases of the method chosen on the Method page; and it has the cases its page can use now: Build mesh all of
  // them, Solve those with a mesh that can be solved, Results those with a result or an ended solve, and each
  // view of Visualization those with saved data for it. A removed case is listed on Build mesh only, to restore it.
  const methodRules = () => window.shipcfdMethodRules;
  const chosenMethod = () => methodRules()?.chosen || "";
  const ofChosenMethod = run => !chosenMethod() || methodRules().caseMethod(run) === chosenMethod();
  const WORKING = ["running", "queued", "stop_requested", "recovery_required"];
  const QUICK_SAVE = 1000; // iterations between the saved fields of a Quick estimate
  window.shipCFDCaseReady = (state, run, page) => {
    const id = run.run_id, job = (state.jobs || []).find(j => j.job_id === id), solve = job?.stage_details?.solve;
    const ended = (state.executions || []).some(e => e.run_id === id);
    const analysed = (state.analyses || []).some(a => a.run_id === id);
    const running = job?.phase === "solve" && ["running", "stop_requested"].includes(job.status);
    if (page === "solve") {
      if (job?.phase === "solve" && WORKING.includes(job.status) || job?.continuation_pending || solve?.attempt) return true;
      return Boolean(job?.accepted_mesh) && state.mesh_estimates?.[id]?.numerical_guidance?.mesh_solve_allowed !== false;
    }
    // A completed Quick solve without an estimate is listed too: Results gives the reason.
    // A continuation extends an ended solve, so its case stays listed while it waits and runs.
    if (page === "results") return analysed || Boolean(job?.continued_from || job?.continuation_pending) || Boolean(state.analysis_errors?.[id]) || ended && (!quick(run) || !solve || solve.outcome === "completed");
    // Visualization lists what its service offers (ViewerManager._sources): a mesh that was accepted or whose build
    // has ended; the fields of an ended solve, or the last save of a running one; the frames of an ended solve.
    if (page === "view-mesh") return Boolean(job?.accepted_mesh) || job?.phase === "mesh" && job.status === "finished" && Boolean(job.mesh_attempts || job.stage_details?.mesh?.attempt);
    const finished = job?.phase === "solve" && job.status === "finished", saved = finished && (job.fields_saved ?? !job.no_saved_fields);
    if (page === "view-results") {
      if (quick(run)) return finished && (!solve || solve.outcome === "completed" || solve.iteration >= QUICK_SAVE);
      return running ? Boolean(job.continued_from) || solve?.simulation_time_s >= run.solver_settings?.write_interval : saved;
    }
    // The service reads from the files what an ended solve saved: a stopped one may have no fields or no frames,
    // a continued one may keep the frames of the solve before it.
    if (page === "view-animation") return finished && job.animation_saved === true && !quick(run);
    return true;
  };
  const listable = (state, page) => page === "mesh" || page === "solve" ? state.runs || [] : window.shipCFDCaseChoices(state).filter(run => !run.archived);
  window.shipCFDListed = (state, page) => listable(state, page).filter(run => ofChosenMethod(run) && window.shipCFDCaseReady(state, run, page));
  // What an empty list says, and what a list leaves out: cases of the method that are not ready for the page and,
  // on Build mesh, the cases of another method.
  const count = (n, text) => `${n} ${text.replace("(s)", n === 1 ? "" : "s")}`;
  window.shipCFDListEmpty = (state, page) => {
    const kind = chosenMethod() ? `${methodRules().NAMES[chosenMethod()]} ` : "", any = listable(state, page).some(ofChosenMethod);
    if (page === "mesh" || !any) return `No ${kind}case is saved yet. Complete Hull, Condition and Mesh setup, then choose Save in Mesh setup.`;
    return {
      solve: `No ${kind}case is ready to solve. Build its mesh in Build mesh first.`,
      results: `No ${kind}case has finished results yet. Run one in Solve first.`,
      "view-mesh": `No ${kind}case has a saved mesh yet. Build one in Build mesh first.`,
      "view-results": `No ${kind}case has saved flow results yet. Run one in Solve first.`,
      "view-animation": `No case has a saved animation. Tick Save the free surface for an animation in Solver settings before a solve.`,
    }[page];
  };
  window.shipCFDListNote = (state, page) => {
    const all = listable(state, page), own = all.filter(ofChosenMethod), hidden = own.filter(run => !window.shipCFDCaseReady(state, run, page)).length;
    const parts = [];
    if (hidden && hidden < own.length) parts.push(`Not listed: ${count(hidden, {
      solve: "case(s) without a mesh ready to solve", results: "case(s) without finished results", "view-mesh": "case(s) without a saved mesh",
      "view-results": "case(s) without saved flow results", "view-animation": "case(s) without a saved animation"}[page])}.`);
    if (page === "mesh") {
      const others = new Map();
      for (const run of all) if (!ofChosenMethod(run)) { const label = methodRules().caseLabel(run); others.set(label, (others.get(label) || 0) + 1); }
      for (const [label, n] of others) parts.push(`This project also has ${count(n, `${label} case(s)`)}. Choose that method on the Method page to see ${n === 1 ? "it" : "them"}.`);
    }
    return parts.join(" ");
  };
  window.shipCFDCurrentCase = (state, selected) => {
    const run=[...(state.runs||[]),...(state.retained_runs||[])].find(r=>r.run_id===selected);
    return run?window.shipCFDCaseChoices(state).find(r=>family(r)===family(run))?.run_id||"":"";
  };
  window.shipCFDFollowCurrent = (previous, next, selected) => {
    const run=[...(previous.runs||[]),...(previous.retained_runs||[])].find(r=>r.run_id===selected);
    return window.shipCFDCurrentCase(next,selected)||(run?window.shipCFDCaseChoices(next).find(r=>family(r)===family(run))?.run_id:"")||"";
  };
  const quick = run => run?.method === "quick_estimate";
  window.shipCFDQuickBlock = (runtime, method) => {
    const probe = runtime?.quick_estimate;
    if (method !== "quick_estimate" || !runtime?.preflight_passed || probe?.available !== false) return "";
    return `${probe.detail || "The steady solver is unavailable"}. Check the OpenFOAM v2412 installation and restart the application. Time-domain simulation is still available.`;
  };
  window.shipCFDSolverDefined = (state, run) => {
    if (quick(run)) return Number.isInteger(run.declared_iterations) && run.declared_iterations > 0;
    const job=(state.jobs||[]).find(j=>j.job_id===run?.run_id);
    return Boolean(job?.solver_settings_defined||job?.stage_details?.solve?.attempt||job?.continuation_pending||(state.executions||[]).some(e=>e.run_id===run?.run_id));
  };
  // Match the six significant digits of a saved Quick case name. Preserve
  // the original Fn if a shorter label would put it in another warning band.
  window.shipCFDQuickSpeedText = ({Fn, U}) => {
    const compact = value => Number(value.toPrecision(6));
    const shortFn = Number.isFinite(Fn) ? compact(Fn) : null;
    const fn = shortFn === null ? "After preparation"
      : String(Math.round(shortFn * 1000) === Math.round(Fn * 1000) ? shortFn : Fn);
    // Four digits, as for the other method, unless Fn itself is given more finely than a thousandth.
    const digits = shortFn !== null && shortFn === Math.round(shortFn * 1000) / 1000 ? 4 : 6;
    return [fn, Number.isFinite(U) ? String(Number(U.toPrecision(digits))) : "—"];
  };
  // The gate records the nominal estimate for domain.U_max, even for a slower case.
  window.shipCFDMeshYPlusText = (run, estimate) => {
    const value = Number.isFinite(estimate) ? estimate.toFixed(1) : "not recorded";
    if (!quick(run)) return `Estimated y+: ${value}.`;
    if (!Number.isFinite(estimate)) return "The mesh y⁺ estimate is unavailable.";
    const speed = Number.isFinite(run.Fn_max) ? ` (Fn ${run.Fn_max})` : "";
    const selected = Number.isFinite(run.Fn) ? ` for Fn ${run.Fn}` : "";
    const usual = estimate < 30 ? "A value below 30 is usual with this prescribed mesh. "
      : estimate > 300 ? "Above 300 the wall functions are outside their range: use a shorter model. " : "";
    return `Estimated y⁺ at the mesh sizing speed${speed} is ${value}. ${usual}` +
      `After the solve, check the measured hull y⁺${selected} in Results.`;
  };
  window.shipCFDSettingsLabel = (state, run) => {
    if(!run)return "No case selected";
    const job=(state.jobs||[]).find(item=>item.job_id===run.run_id);
    const execution=(state.executions||[]).filter(item=>item.run_id===run.run_id).sort((a,b)=>(a.created_utc||"").localeCompare(b.created_utc||"")).at(-1);
    const detail=job?.stage_details?.solve;
    const active=job?.phase==="solve"&&["running","queued","stop_requested","recovery_required"].includes(job.status);
    const outcome=detail?.outcome||execution?.outcome||(detail?.attempt?detail.status:null);
    const status=active?({running:"solve running",queued:"solve queued",stop_requested:"stopping solve",recovery_required:"solve interrupted"})[job.status]:job?.continuation_pending?"continuation ready":outcome?`${execution?.origin==="cluster_import"?"external solve":"solve"} ${outcome.replaceAll("_"," ")}`:(state.analyses||[]).some(item=>item.run_id===run.run_id)?"saved analysis available":"no solve recorded";
    if(run.method==="quick_estimate")return [Number.isInteger(run.declared_iterations)?`${run.declared_iterations} iterations`:"",status,run.archived?"removed from workspace":""].filter(Boolean).join(" · ");
    return [window.shipCFDSolverDefined(state,run)&&Number.isFinite(run.solver_settings?.end_time)?`Target ${run.solver_settings.end_time} s`:"",window.shipCFDSolverDefined(state,run)&&Number.isFinite(run.solver_settings?.write_interval)?`Fields every ${run.solver_settings.write_interval} s`:"",run.animation_frames===true?"animation frames":"",status,run.archived?"removed from workspace":""].filter(Boolean).join(" · ");
  };
  // Coefficients and lengths written C_T or L_pp in the text get their subscripts on the page.
  window.shipCFDSubscripts = (...elements) => {
    const symbol = /\b([CLR])_(TR|Fv|pp|WL|bulb|[BCFPRTVW])\b/;
    for (const element of elements) {
      if (!element || !document.createTreeWalker) continue;
      const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT), found = [];
      while (walker.nextNode()) if (symbol.test(walker.currentNode.data)) found.push(walker.currentNode);
      for (const node of found) {
        const parts = node.data.split(new RegExp(symbol, "g")), made = [];
        for (let i = 0; i < parts.length; i += 3) {
          if (parts[i]) made.push(parts[i]);
          if (i + 2 < parts.length) { const sub = document.createElement("sub"); sub.textContent = parts[i + 2]; made.push(parts[i + 1], sub); }
        }
        node.replaceWith(...made);
      }
    }
  };
  window.shipcfdDuration = seconds => {
    if (!Number.isFinite(seconds)) return "Not recorded";
    const n = Math.max(0, Math.floor(seconds));
    return [Math.floor(n / 3600), Math.floor(n % 3600 / 60), n % 60].map(value => String(value).padStart(2, "0")).join(":");
  };
  window.shipCFDStageStatus = (job, stage) => {
    if (!job) return stage === "mesh" ? "Ready to mesh" : "Mesh required";
    if (job.phase !== stage && ["running","queued","stop_requested","recovery_required"].includes(job.status)) return `${stage === "mesh" && job.accepted_mesh ? "Mesh accepted · " : ""}${job.phase === "mesh" ? "Mesh" : "Solve"} · ${job.status.replaceAll("_", " ")}`;
    if (job.phase === stage && job.status === "recovery_required") return `${stage === "mesh" ? "Mesh" : "Solve"} · interrupted · recovery required`;
    if (job.phase === stage && ["running", "queued", "stop_requested"].includes(job.status)) return `${stage === "mesh" ? "Mesh" : "Solve"} · ${job.status.replaceAll("_", " ")}`;
    const detail = job.stage_details?.[stage] || (job.phase === stage ? job : null);
    if (stage === "mesh" && job.accepted_mesh) return "Mesh accepted";
    if (stage === "solve" && job.accepted_mesh && job.status === "waiting" && !job.stage_details?.solve) return "Ready to solve";
    if (stage === "solve" && !detail) return job.accepted_mesh ? "Ready to solve" : "Mesh required";
    const status = detail?.outcome || detail?.status || "not started";
    return `${stage === "mesh" ? "Mesh" : "Solve"} · ${status.replaceAll("_", " ")}`;
  };
  // One job runs at a time. The worker takes the first queued job in the order of
  // the job list (local_jobs.run_next), and starts nothing while a case needs recovery. So
  // what a queued job waits for is the running job and the queued jobs listed before it.
  const jobWork = (state, job) => {
    const run = [...(state.runs || []), ...(state.retained_runs || []), ...(state.archived_cases || [])].find(r => r.run_id === job.job_id);
    const other = run && !ofChosenMethod(run) ? ` (${methodRules().caseLabel(run)})` : "";
    return `${job.phase === "mesh" ? "mesh build" : "solve"} of ${window.shipcfdCaseName(run || {run_id: job.job_id, Fn: "?"})}${other}`;
  };
  window.shipCFDQueue = state => {
    const jobs = state.jobs || [];
    return {running: jobs.filter(j => ["running", "stop_requested"].includes(j.status)), queued: jobs.filter(j => j.status === "queued"), interrupted: jobs.filter(j => j.status === "recovery_required")};
  };
  window.shipCFDQueueAhead = (state, jobId) => {
    const jobs = state.jobs || [], index = jobs.findIndex(j => j.job_id === jobId);
    if (index < 0 || jobs[index].status !== "queued") return [];
    return [...jobs.filter(j => ["running", "stop_requested"].includes(j.status)), ...jobs.slice(0, index).filter(j => j.status === "queued")];
  };
  // What a queued job is waiting for, as a sentence; "" for a job that is not queued.
  window.shipCFDQueueNote = (state, jobId) => {
    const job = (state.jobs || []).find(j => j.job_id === jobId);
    if (job?.status !== "queued") return "";
    const interrupted = (state.jobs || []).find(j => j.status === "recovery_required");
    if (interrupted) return `Queued: it waits until the interrupted ${jobWork(state, interrupted)} is recovered.`;
    const ahead = window.shipCFDQueueAhead(state, jobId).map(j => `the ${jobWork(state, j)}`);
    if (!ahead.length) return "Waiting to start.";
    if (ahead.length === 1) return `Queued: it starts when ${ahead[0]} finishes.`;
    return `Queued behind ${ahead.length} jobs: it starts after ${ahead.length === 2 ? `${ahead[0]} and ${ahead[1]}` : `${ahead[0]}, ${ahead[1]} and ${ahead.length - 2} more`}.`;
  };
  window.shipcfdDiagnostic = (parent, title, text, severity = "info") => {
    const item = document.createElement(parent.tagName === "UL" ? "li" : "div");
    item.className = `diagnostic ${severity}`;
    const heading = document.createElement("strong"), detail = document.createElement("p");
    heading.textContent = title;
    // text is a string, or a list of parts joined by spaces in which {strong: "…"} is shown in bold
    if (Array.isArray(text)) text.filter(Boolean).forEach((part, index) => {
      if (index) detail.append(" ");
      if (typeof part === "object") { const bold = document.createElement("strong"); bold.textContent = part.strong; detail.append(bold); }
      else detail.append(part);
    });
    else detail.textContent = text;
    item.append(heading, detail); parent.append(item);
  };
  window.createShipCFDCases = (root, callbacks) => {
    const $ = id => root.querySelector(`#${id}`), name = window.shipcfdCaseName;
    const duration = window.shipcfdDuration, diagnostic = window.shipcfdDiagnostic;
    const LOG_IDLE_WARNING_S = 1800;
    const roughly = seconds => { const minutes = Math.round(seconds / 60); return seconds < 90 ? `${Math.round(seconds)} s` : seconds < 5400 ? `${minutes} min` : `${Math.floor(minutes / 60)} h ${minutes % 60} min`; };
    let state = {}, settings = {}, selected = "", stage = "mesh", signature = "";
    // The case last selected stays the selection while the page shown does not list it, and is used again on a
    // page that does.
    const runFor = () => window.shipCFDListed(state, stage).find(r => r.run_id === selected);
    const shown = () => runFor()?.run_id || "";
    const jobFor = id => (state.jobs || []).find(j => j.job_id === id);
    const pendingLogs = new Map();
    const logFor = kind => kind === "mesh" ? $("job-summary") : $("solve-job-summary");
    function selecting(node) {
      const selection=document.getSelection?.();
      if(!selection || selection.isCollapsed)return false;
      for(let i=0;i<selection.rangeCount;i++)if(selection.getRangeAt(i).intersectsNode(node))return true;
      return false;
    }
    function updateLog(node, text, context) {
      if(node.dataset.context!==context){
        node.dataset.context=context;pendingLogs.delete(node);node.textContent=text;
        return;
      }
      if(node.textContent===text){pendingLogs.delete(node);return;}
      if(selecting(node)){pendingLogs.set(node,{text,context});return;}
      pendingLogs.delete(node);node.textContent=text;
    }
    document.addEventListener?.("selectionchange",()=>{
      for(const [node,pending] of pendingLogs)if(!selecting(node)){
        pendingLogs.delete(node);if(node.dataset.context===pending.context && node.textContent!==pending.text)node.textContent=pending.text;
      }
    });
    const gib = value => !Number.isFinite(value) ? "Not recorded" : value===0 ? "0 GiB" : value<256*1024**2 ? `${(value/1024**2).toFixed(1)} MiB` : `${(value/1024**3).toFixed(2)} GiB`;
    function renderFailure(kind, detail) {
      const panel=$(`${kind}-failure-help`), data=detail?.failure_diagnostics;
      panel.hidden=!data;
      const signature=JSON.stringify([selected,detail?.attempt,data]);
      if(panel.dataset.signature===signature)return;
      panel.dataset.signature=signature;panel.replaceChildren();
      if(!data)return;
      const heading=document.createElement("h3"),text=document.createElement("p"),evidence=document.createElement("p");
      heading.textContent=data.title;text.textContent=data.explanation;evidence.textContent=data.oom_status||"";
      panel.append(heading,text);
      if(data.message){const message=document.createElement("pre");message.className="failure-message";message.textContent=data.message;panel.append(message);}
      // Memory figures belong to memory failures only.
      if(["oom_observed","allocation_failed","sigkill"].includes(data.kind)){
      panel.append(evidence);
      const memory=data.memory, start=memory?.start, values=document.createElement("dl");values.className="failure-memory";
      const current=state.memory_now || {};
      const rows=start ? [
        ["Linux/WSL RAM budget",gib(start.memory_total_bytes)],
        ["Available before command",gib(start.memory_available_bytes)],
        ["Lowest available observed",gib(memory.minimum_memory_available_bytes)],
        ["Swap budget / available before command",`${gib(start.swap_total_bytes)} / ${gib(start.swap_available_bytes)}`],
      ] : [
        ["Memory during this attempt","Not recorded for this attempt"],
        ["Current Linux/WSL RAM budget",gib(current.memory_total_bytes)],
        ["Currently available RAM / swap",`${gib(current.memory_available_bytes)} / ${gib(current.swap_available_bytes)}`],
      ];
      rows.push(["MPI workers",data.mpi_processes ?? "Not recorded"]);
      rows.forEach(([label,value])=>{const item=document.createElement("div"),dt=document.createElement("dt"),dd=document.createElement("dd");dt.textContent=label;dd.textContent=value;item.append(dt,dd);values.append(item);});
      panel.append(values);
      const note=document.createElement("p");note.className="hint";
      note.textContent=start ? "Memory is shared with other Linux processes. The minimum is sampled once per second and may miss a brief peak; these figures are not the solver's own RAM usage or total Windows RAM." : "Current figures were captured when this panel opened. They do not show memory at the earlier failure. Save diagnostics includes the latest available reading.";
      panel.append(note);
      }
      const help=document.createElement("details"),summary=document.createElement("summary"),list=document.createElement("ol");
      summary.textContent="What to do before retrying";help.open=true;
      data.actions.forEach(action=>{const li=document.createElement("li");li.textContent=action;list.append(li);});
      help.append(summary,list);
      const links=document.createElement("p");links.className="hint";
      data.sources.forEach(([label,url],i)=>{if(i)links.append(document.createTextNode(" · "));const a=document.createElement("a");a.textContent=label;a.href=url;a.target="_blank";a.rel="noopener noreferrer";links.append(a);});
      help.append(links);panel.append(help);
    }
    function choose(id, wantedStage) {
      if (id !== undefined) selected = id || "";
      if (wantedStage) stage = wantedStage;
      render(); callbacks.select?.(runFor(), stage);
    }
    function actionButton(parent, action, label, run, disabled = false) {
      const button = document.createElement("button"); button.type = "button";
      button.textContent = label; button.dataset.runId = run.run_id || ""; button.dataset.action = action;
      if(["remove","purge"].includes(action))button.className="danger-button";
      if(action==="view")button.id="case-view";
      if(action==="remove")button.id="case-remove";
      if(["mesh","start_solve","resume","retry","recover","continue_setup"].includes(action))button.classList.add("primary");
      if(action === "start_solve" && parent.querySelector('[data-action="continue_setup"]'))button.classList.remove("primary");
      const resourceBlock=["mesh","solve","start_solve","run","resume"].includes(action) && state.runtime?.resources?.execution_block;
      button.disabled = disabled || Boolean(resourceBlock);if(resourceBlock)button.title=resourceBlock;button.setAttribute("aria-label", `${label} · ${name(run)}`);
      button.addEventListener("click", () => {
        if (!["restore","purge"].includes(action)) choose(run.run_id, action === "configure" ? "solve" : undefined);
        if (action === "configure") callbacks.configure(run);
        else if (action === "view") callbacks.view(run);
        else if (action === "remove") callbacks.remove(run);
        else if (action === "restore") callbacks.restore(run);
        else if (action === "purge") callbacks.purge(run);
        else if (action === "continue_setup") callbacks.continuation(run);
        else callbacks.action(action, run, label);
      }); parent.append(button);
    }
    function renderRow(parent, run, archived = false) {
      const job = jobFor(run.run_id), row = document.createElement("tr");
      row.dataset.runId = run.run_id || ""; row.className = run.run_id === selected && !archived ? "selected-case" : "";
      const title = document.createElement("td"), select = document.createElement("button");
      select.className = "case-name"; select.type = "button"; select.textContent = name(run);
      select.title = "Case names use the saved UTC date; preparation details use your local time.";
      select.disabled = settings.demo || archived; select.setAttribute("aria-pressed", String(run.run_id === selected && !archived));
      select.dataset.selectCase = run.run_id || "";
      select.addEventListener("click", () => choose(run.run_id)); title.append(select); row.append(title);
      const lastStatus = window.shipCFDStageStatus(job, stage);
      const status = archived ? run.deletion_pending ? "Removed · deletion incomplete" : "Removed" : settings.demo ? "Not prepared" : !settings.connected && activeStatus(job) ? `Status unknown · last received: ${lastStatus}` : lastStatus;
      const speed = quick(run) ? window.shipCFDQuickSpeedText(run) : [
        Number.isFinite(run.Fn) ? Number(run.Fn.toPrecision(4)).toString() : "After preparation",
        Number.isFinite(run.U) ? run.U.toPrecision(4) : "—",
      ];
      [...speed, status].forEach(value => { const cell = document.createElement("td"); cell.textContent = value; row.append(cell); });
      const statusCell=row.lastElementChild;
      if(settings.connected && activeStatus(job))statusCell.classList.add("case-status-active");
      if (archived) {
        const actions=document.createElement("div");actions.className="case-actions removed-case-actions";
        if(!run.deletion_pending)actionButton(actions,"restore","Restore",run,settings.busy || !settings.connected);
        actionButton(actions,"purge",run.deletion_pending?"Finish deleting":"Delete permanently",run,settings.busy || !settings.connected || activeStatus(job) || job?.status==="recovery_required");
        statusCell.append(actions);
      }
      parent.append(row);
    }
    function activeStatus(job){return Boolean(job && ["running","queued","stop_requested"].includes(job.status));}
    // The line under the case's name that says what the case is waiting for or why an action
    // is unavailable. A queued stage names the job it waits for.
    function caseNote(job, active) {
      if (state.worker_error) return `Worker blocked: ${state.worker_error}`;
      if (!settings.connected) return active ? "Connection lost. Current job status is unknown." : "Waiting for service connection.";
      if (!state.runtime?.preflight_passed) return state.runtime?.detail || "Simulation support unavailable.";
      const work = job?.phase === "mesh" ? "Mesh build" : "Solve";
      // A stage queued on the page that shows it says so in its own status panel below.
      if (job?.status === "queued" && job.phase === stage) return "";
      if (job?.status === "queued") return `${work} queued. ${window.shipCFDQueueNote(state, job.job_id).replace(/^Queued: it/, "It").replace(/^Queued behind/, "It is behind")}`;
      if (active && job.phase !== stage) return job.status === "stop_requested" ? `The ${work.toLowerCase()} is stopping.` : `The ${work.toLowerCase()} is running.`;
      if (active || job?.accepted_mesh) return "";
      return job?.detail || "Solve becomes available after mesh acceptance.";
    }
    function renderActions(){
      const actions=$("case-actions"),run=runFor();actions.replaceChildren();
      if(!run || settings.demo)return;
      const job=jobFor(run.run_id);
      const active = job && ["running", "queued", "stop_requested"].includes(job.status);
      const unavailable = window.shipCFDQuickBlock(state.runtime, run.method);
      const block = settings.busy || !settings.connected || !state.runtime?.preflight_passed || Boolean(unavailable) || Boolean(state.worker_error) || (state.jobs || []).some(j => j.status === "recovery_required");
      const note = unavailable && !active && settings.connected && !state.worker_error && job?.status !== "recovery_required"
        ? unavailable : caseNote(job, active);
      if (note) { const reason = document.createElement("span"); reason.className = "hint"; reason.id = "case-note"; reason.textContent = note; actions.append(reason); }
      if (active && job.phase === stage) {
        actionButton(actions, "stop", job.status === "stop_requested" ? "Stopping…" : job.status === "queued" ? "Cancel queued request" : "Stop", run, settings.busy || !settings.connected || job.status === "stop_requested");
        // a stopping solve is saving its time step first; Stop now ends that wait.
        if (stage === "solve" && job.status === "stop_requested") actionButton(actions, "stop_now", "Stop now", run, settings.busy || !settings.connected);
      }
      else if (active) { /* The note says which stage is active. */ }
      else if (job?.status === "recovery_required") actionButton(actions, "recover", "Recover interrupted case", run, settings.busy || !settings.connected || job.can_recover === false);
      else if (stage === "solve" && job?.accepted_mesh) {
        if (!quick(run) && job.phase === "solve" && !job.no_saved_fields && (job.status === "finished" || job.continuation_pending && job.status === "paused")) actionButton(actions, "continue_setup", job.continuation_pending ? "Resume saved continuation…" : "Continue saved solution…", run, settings.busy || !settings.connected);
        if (!quick(run)) actionButton(actions, "configure", "Solver settings", run, block || state.mesh_estimates?.[run.run_id]?.numerical_guidance?.mesh_solve_allowed === false);
        // "Fresh" once a solve of this version has run or ended; a version that has not been solved
        // yet starts its first solve.
        actionButton(actions, "start_solve", job.phase === "solve" && (job.stage_details?.solve || job.status === "finished") ? "Start fresh solve" : "Start solve", run, block || job.continuation_pending || state.mesh_estimates?.[run.run_id]?.numerical_guidance?.mesh_solve_allowed === false);
      }
      else if (stage === "mesh" && job?.accepted_mesh) { /* The saved mesh is available for inspection below. */ }
      else if (stage === "mesh") actionButton(actions, !job ? "mesh" : job.status === "paused" ? "resume" : "retry", !job ? "Build mesh" : job.status === "paused" ? "Continue mesh" : "Retry mesh", run, block);
      const failure=job?.stage_details?.[stage]?.failure_diagnostics;
      if (job?.status==="finished" && job.outcome==="failed" && !job.continuation_pending && !job.continued_from &&
          ["oom_observed","allocation_failed"].includes(failure?.kind) && !state.mesh_estimates?.[run.run_id]?.automatic_resources)
        actionButton(actions,"retry_automatic",stage==="solve"?"Start fresh with automatic workers":"Retry mesh with automatic workers",run,block);
      if (["oom_observed","allocation_failed","sigkill"].includes(failure?.kind) && state.runtime?.resources?.can_review_wsl_memory)
        actionButton(actions,"review_wsl_memory","Review WSL memory on this PC",run,settings.busy || !settings.connected);
      if (stage === "mesh" && job) actionButton(actions,"view","Inspect this mesh in 3D",run,settings.busy || active || job.status === "recovery_required");
      actionButton(actions,"remove","Remove case",run,settings.busy || !settings.connected || active || job?.status==="recovery_required");
    }
    // Above the case list: what the worker is doing and what follows, in queue order.
    function renderQueue() {
      const box = $("queue-summary"), {running, queued, interrupted} = window.shipCFDQueue(state);
      box.replaceChildren(); box.hidden = settings.demo || !settings.connected || !(running.length || queued.length);
      if (box.hidden) return;
      const part = (label, list, joiner) => {
        const bold = document.createElement("strong"); bold.textContent = label; box.append(" ", bold, " ");
        const shown = list.slice(0, 3).map(j => jobWork(state, j));
        box.append(shown.join(joiner) + (list.length > 3 ? ` and ${list.length - 3} more` : "") + ".");
      };
      box.append("One job runs at a time.");
      if (running.length) part("Running now:", running, ", ");
      if (queued.length) part(interrupted.length ? "Waiting for a case to be recovered:" : running.length ? "Next:" : "Waiting to start:", queued, ", then ");
    }
    const explain = {
      surfaceFeatureExtract: "Reading hull edges for refinement.", blockMesh: "Building the background grid.",
      decomposePar: "Dividing the case between CPU processes.",
      snappyHexMesh: "Refining the hull and waterline, snapping faces and adding wall layers; this can take tens of minutes.",
      checkMesh: "Checking mesh topology and quality.", setFields: "Initializing water and air fields.",
      simpleFoam: "Solving the steady flow below the waterplane.",
      interFoam: "Advancing the flow solution and saving fields.",
      reconstructPar: "Combining saved parallel results.",
      reconstructParMesh: "Preparing a combined copy of the parallel mesh for display."
    };
    // The worker's own account of a stage, shown as a sentence beside the other facts.
    const sentence = text => text ? `${text[0].toUpperCase()}${text.slice(1)}${/[.!?]$/.test(text) ? "" : "."}` : "";
    function renderStage(kind, job, run) {
      const box = $(`${kind}-stage-info`), log = kind === "mesh" ? $("job-summary") : $("solve-job-summary"); box.replaceChildren();
      const detail = job?.stage_details ? job.stage_details[kind] : (job?.phase === kind ? job : null);
      renderFailure(kind,detail);
      const context=`${run.run_id}:${kind}:${detail?.attempt || "none"}`;
      if(log.dataset.context!==context)$(`${kind}-log-copy-status`).textContent="";
      box.setAttribute("aria-busy",String(Boolean(settings.connected && detail && ["running","queued","stop_requested"].includes(detail.status))));
      // A continuation being requested or waiting to start is said so, not as the
      // previous solve's outcome.
      const pending = kind === "solve" && settings.pending?.run_id === run.run_id ? settings.pending : null;
      if (pending) { box.setAttribute("aria-busy","true"); diagnostic(box, pending.title, pending.detail); return; }
      if (kind === "solve" && job?.continuation_pending && !(job.stage_details?.solve?.attempt)) {
        const from = Number.isFinite(job.checkpoint_time_s) ? ` from ${Number(job.checkpoint_time_s.toPrecision(6))} s` : "", to = Number.isFinite(run.solver_settings?.end_time) ? ` to ${Number(run.solver_settings.end_time.toPrecision(6))} s` : "";
        diagnostic(box, job.status === "paused" ? "Continuation paused" : "Continuation queued", job.status === "paused" ? `The continuation${from}${to} paused when the app closed. Choose Resume saved continuation to start it.` : `Continuing the saved solution${from}${to}. The solver starts when the queue reaches this case; the saved solution is copied into the new version first.`);
        updateLog(log,"No execution log yet for this continuation.",context); return;
      }
      const queueNote = job?.phase === kind ? window.shipCFDQueueNote(state, job.job_id) : "";
      if (!detail && queueNote) {
        box.setAttribute("aria-busy","true");
        diagnostic(box, `${kind === "mesh" ? "Mesh" : "Solve"} · queued`, queueNote, "progress");
        updateLog(log,"No execution log yet: this stage has not started.",context); return;
      }
      if (!detail) {
        // A solve that has not started has nothing to report: the line under the case's name
        // says what to do next.
        if (kind === "mesh") diagnostic(box, "Mesh not started", "Build this case's mesh, then inspect its checks.");
        updateLog(log,"No execution log for this stage.",context); return;
      }
      const active = ["running", "queued", "stop_requested"].includes(detail.status);
      const disconnected = !settings.connected && (active || (job?.phase === kind && activeStatus(job)));
      const reused = kind === "mesh" && detail.status === "reused" && job?.accepted_mesh;
      const outcome = reused ? "accepted · reused" : job?.phase === kind && job.status === "recovery_required" ? "interrupted · recovery required" : detail.outcome || detail.status?.replaceAll("_", " ") || "Recorded";
      const progress = quick(run) ? (Number.isInteger(detail.iteration)
        ? `Iteration ${detail.iteration} of ${detail.declared_iterations ?? run.declared_iterations}.` : "")
        : Number.isFinite(detail.simulation_time_s) ? `Simulated ${Number(detail.simulation_time_s.toPrecision(5))}${Number.isFinite(detail.end_time_s) ? ` of ${Number(detail.end_time_s.toPrecision(5))}` : ""} s.` : "";
      const timestep = !quick(run) && Number.isFinite(detail.delta_t_s) ? `Time step ${Number(detail.delta_t_s.toPrecision(4))} s.` : "";
      // While snappyHexMesh runs, its loop and pass replace the general description.
      const mp = active && !disconnected && detail.command === "snappyHexMesh" ? detail.mesh_progress : null;
      // The loop's end follows the case's own snappyHexMeshDict; the time bound appears only
      // for a loop that runs until no cell is selected, i.e. possibly to OpenFOAM's pass limit.
      const count = value => Number(value).toLocaleString("en-GB");
      const end = mp?.end ? mp.end.max_cells > 0 ? ` It ends at the first pass from pass ${mp.end.from_pass} that selects ${count(mp.end.max_cells)} cells or fewer.` : ` It ends when a pass selects no cells${mp.loop === "feature refinement" ? "" : ` or at pass ${mp.max_passes}`}${Number.isFinite(mp.max_remaining_s) ? `; at most ${roughly(mp.max_remaining_s)} left` : ""}.` : "";
      const facts = [Number.isFinite(mp?.selected_cells) ? `${mp.selected_pass === mp.pass ? "" : `pass ${mp.selected_pass} `}selected ${count(mp.selected_cells)} cells` : "", Number.isFinite(mp?.seconds_per_pass) ? `about ${roughly(mp.seconds_per_pass)} per pass` : ""].filter(Boolean).join("; ");
      const meshStep = mp ? `snappyHexMesh, ${mp.loop}: pass ${mp.pass}${mp.loop === "snapping" && mp.max_passes ? ` of ${mp.max_passes}` : ""}${facts ? ` (${facts})` : ""}.${end}` : "";
      const remaining = disconnected ? "" : active && queueNote ? queueNote : active && kind === "mesh" ? detail.command ? "" : "Waiting for the first utility to start." : active ? Number.isFinite(detail.remaining_wall_s) ? `About ${duration(detail.remaining_wall_s)} left at the current rate.` : "Time left appears once the solver rate is known." : sentence(detail.detail) || "Saved stage retained.";
      const command = queueNote && active ? "" : detail.command ? active && !disconnected ? meshStep || `${detail.command}: ${explain[detail.command] || "Executing this stage's recorded utility."}` : `Last recorded utility: ${detail.command}${detail.command === "reconstructParMesh" && detail.display_copy?.status === "succeeded" ? ", which wrote a combined copy of the parallel mesh" : ""}.` : "";
      // The server shows the mesh's own last log (checkMesh) after the display copy.
      const shown = detail.log_name && detail.log_name !== detail.command ? `Log shown: ${detail.log_name}.` : "";
      const elapsed = Number.isFinite(detail.elapsed_wall_s) ? `${active && !disconnected ? "Elapsed" : "Wall time"} ${duration(detail.elapsed_wall_s)}.` : "";
      const received = settings.lastStateAt ? ` Last successful status: ${new Date(settings.lastStateAt).toLocaleString()}.` : "";
      diagnostic(box, disconnected ? `${kind === "mesh" ? "Mesh" : "Solve"} · status unknown` : reused ? "Mesh accepted · reused" : `${kind === "mesh" ? "Mesh" : "Solve"} · ${outcome}`, disconnected ? `Connection lost.${received} Last received status: ${outcome}. The worker may still be running; no stop or restart has been confirmed. The log below is the last received snapshot.` : reused ? "This case reuses a mesh that was built and accepted earlier, so it needs no mesh build of its own. The build details and log below are those of the original build." : [command, elapsed && {strong: elapsed}, progress, timestep, remaining], disconnected ? "warning" : reused ? "success" : ["failed", "rejected"].includes(outcome) ? "error" : active ? "progress" : "info");
      // Reported, not acted on: a long silence or a collapsed time step. OpenFOAM writes
      // every solver step and snappyHexMesh pass; 30 min without output points to a sleeping
      // computer, memory pressure or a stalled process.
      if (active && !disconnected && Number.isFinite(detail.log_idle_s) && detail.log_idle_s >= LOG_IDLE_WARNING_S)
        diagnostic(box, `No new output for ${roughly(detail.log_idle_s)}`, `${detail.command || "The current utility"} has written nothing to its log for this long. OpenFOAM normally writes every pass or time step, so the computer may be asleep or short of memory, or a process may be stalled. Check that the computer is awake and has free memory. If output does not resume, stop this stage and save diagnostics.`, "warning");
      // The queue's automatic second mesh attempt (fewer wall layers) starts its own attempt;
      // the elapsed time counts both, and the stage says so.
      const earlier = kind === "mesh" && detail.attempt_number > 1 ? detail.earlier_attempts || [] : [];
      if (earlier.length)
        diagnostic(box, `Automatic retry: attempt ${detail.attempt_number} of 2`, `Attempt 1 ${earlier[0].detail ? `stopped (${earlier[0].detail.replace(/\.$/, "")})` : "did not pass"}${Number.isFinite(earlier[0].elapsed_s) ? ` after ${duration(earlier[0].elapsed_s)}` : ""}, so HullCFD started a second attempt with fewer wall layers. The elapsed time counts both attempts.`);
      // snappyHexMesh recovered under the bounded rule in native_worker.py.
      const recovered = Array.isArray(detail.teardown_recovered) ? detail.teardown_recovered : [];
      if (recovered.length)
        diagnostic(box, "MPI shutdown report", `${recovered.map(r => `${r.utility}: mpirun exited ${r.returncode}`).join("; ")} with only Open MPI's "exiting improperly" report after the utility had ended normally and rewritten every processor mesh. HullCFD kept that exit code, recorded the recovery and continued; checkMesh and the mesh checks verify the mesh.`);
      // A failed display copy leaves the accepted mesh unchanged.
      const copy = kind === "mesh" ? detail.display_copy : null;
      if (copy && (copy.status === "failed" || copy.status === "unknown"))
        diagnostic(box, copy.status === "failed" ? "Combined display copy not written" : "Combined display copy: outcome unknown", `${copy.cause ? `reconstructParMesh: ${copy.cause.replace(/\.?$/, ".")} ` : ""}The accepted mesh is unchanged and the solver can run on it; a solve skips reconstructPar, so its combined fields will be unavailable. The full log is log.reconstructParMesh in the case folder.`, "warning");
      const collapse = detail.time_step_collapse;
      if (active && !disconnected && kind === "solve" && collapse)
        diagnostic(box, "The time step has collapsed", `The solver's time step is ${Number(collapse.delta_t_s.toPrecision(3))} s against ${Number(collapse.initial_delta_t_s.toPrecision(3))} s at the start. interFoam shortens the step to keep the Courant number within its limit, so a step this small usually means velocities have grown sharply somewhere and the solution is diverging. Progress will be very slow. Consider stopping, then check the last saved time in Visualization and this case's mesh checks.`, "warning");
      updateLog(log,[`Case: ${name(run)}`, `Stage: ${kind}`, disconnected ? `Current status unknown; last received status: ${outcome}.${received}` : `Status: ${outcome}`, reused ? "The following is the original mesh build record, not a new mesh operation." : "", detail.attempt ? `${reused ? "Source mesh attempt" : "Attempt"}: ${detail.attempt}` : "", detail.command ? `Last recorded utility: ${detail.command}` : "", Number.isFinite(detail.elapsed_wall_s) ? `${reused ? "Original mesh build wall time" : detail.attempt_number > 1 ? `Wall time of attempts 1–${detail.attempt_number}` : "Attempt wall time"}: ${duration(detail.elapsed_wall_s)} (hh:mm:ss)` : "", progress, timestep, active && !disconnected && Number.isFinite(detail.remaining_wall_s) ? `About ${duration(detail.remaining_wall_s)} left at the current rate.` : "", detail.detail || "", shown, detail.log_tail || "No utility output recorded for this stage yet."].filter(Boolean).join("\n"),context);
    }
    function renderDetail() {
      const run = runFor(), job = jobFor(selected); $("case-workspace").hidden = !run || settings.demo;
      $("case-selection-empty").hidden = Boolean(run) && !settings.demo || !settings.demo && !window.shipCFDListed(state, stage).length;
      if (!run || settings.demo) return;
      $("case-title").textContent = name(run);
      const estimate=state.mesh_estimates?.[run.run_id];
      const plan=job?.stage_details?.[stage]?.resource_plan || (stage==="mesh" ? estimate?.mesh_resource_plan : job?.fresh_resource_plan);
      const savedCores=plan?.workers || estimate?.n_cores;
      const cells=plan?.cells ? ` · ${plan.cells.toLocaleString()} ${stage==="mesh"?"estimated":"accepted"} cells` : "";
      $("case-meta").textContent = `Fn ${run.Fn} · U ${Number.isFinite(run.U) ? Number(run.U.toPrecision(4)) : "—"} m/s · ${run.created_at ? `Prepared ${new Date(run.created_at).toLocaleString()}` : "Earlier saved case"}${savedCores?` · ${savedCores} CPU process${savedCores === 1 ? "" : "es"}${plan?.automatic?" (automatic)":""}`:""}${cells}`;
      if(plan?.reason) $("case-meta").textContent += " · "+plan.reason;
      if(plan?.warning) $("case-meta").textContent += " "+plan.warning;
      const next=stage==="solve" && job?.status==="finished" && job.outcome==="failed" ? job?.fresh_resource_plan : null;
      if(next?.automatic && next.prior_memory_failure)
        $("case-meta").textContent += next.execution_block ? " "+next.execution_block : ` A fresh solve will check again and currently calls for ${next.workers} worker${next.workers===1?"":"s"}.`;
      // Solve shows a case's solve only once the case can be solved: with an accepted mesh, which
      // every queued, running, stopped and ended solve has. Until then the note beside
      // the case's name says what the case is waiting for.
      const meshStage = stage === "mesh", solvable = !meshStage && Boolean(job?.accepted_mesh);
      const solveAttempt = job?.phase === "solve" && Boolean(job.stage_details?.solve?.attempt);
      const solveActivity = solveAttempt || job?.phase === "solve" && ["queued","running","stop_requested","recovery_required"].includes(job.status) || Boolean(job?.continuation_pending) || settings.pending?.run_id === run.run_id;
      $("case-solver-target").hidden = !solvable;
      const solveStarted=job?.phase==="solve"&&(["queued","running","stop_requested","recovery_required"].includes(job.status)||job.stage_details?.solve?.attempt||job.continuation_pending);
      const solverDefined=window.shipCFDSolverDefined(state,run);
      const windowSize = state.mesh_estimates?.[run.run_id]?.numerical_guidance?.averaging_iterations;
      const reading = Number.isInteger(windowSize) ? ` The estimate uses the final ${windowSize} iterations if total, pressure and shear forces settle.` : "";
      $("case-solver-target").textContent = quick(run)
        ? `Fixed solve · ${run.declared_iterations} iterations from a uniform stream.${reading} A stopped solve must start again.`
        : solverDefined ? `Saved solve target: ${run.solver_settings?.end_time ?? "not set"} s · Save fields every ${run.solver_settings?.write_interval ?? "not set"} s.${solveStarted?"":" Review Solver settings before starting."}` : "Define Solver settings before starting a solve.";
      $("solve-setup-warnings").replaceChildren();
      if(solvable&&solverDefined)for(const warning of state.mesh_estimates?.[run.run_id]?.numerical_guidance?.solve_warnings||[])diagnostic($("solve-setup-warnings"),"Review solver settings",warning,"warning");
      $("case-solver-files").disabled = settings.busy || !settings.connected || !solveAttempt;
      $("solver-files-row").hidden = !solvable || !solveAttempt;
      const hint = $("solver-files-hint");
      hint.dataset.timeHint ??= hint.textContent;
      hint.textContent = quick(run)
        ? "Numbered folders refer to iterations. The two most recent scheduled saves are kept."
        : hint.dataset.timeHint;
      for (const kind of ["mesh", "solve"]) {
        renderStage(kind, job, run);
        const shown = kind === "mesh" ? meshStage : solvable;
        $(`${kind}-stage-info`).hidden = !shown;
        if (!shown) $(`${kind}-failure-help`).hidden = true;
      }
      $("case-mesh-stage").hidden = !meshStage;
      $("case-solve-stage").hidden = !solvable;
      $("solve-jobs-panel").hidden = !solveActivity;
      $("cluster-controls").hidden = quick(run) || !(meshStage || solvable);
      const checks = $("mesh-checks"); checks.replaceChildren(); checks.hidden = !meshStage;
      const gate = job?.accepted_mesh_gate || job?.stage_details?.mesh?.mesh_gate || job?.mesh_gate;
      if (gate) diagnostic(checks, gate.passed ? job?.accepted_mesh ? "Mesh acceptance passed" : "Mesh checks passed · not accepted for Solve" : "Mesh acceptance failed", `${gate.passed && !job?.accepted_mesh ? "The quality checks passed, but this mesh build has not been accepted for Solve. " : ""}Layer coverage: ${Number.isFinite(gate.coverage_pct) ? gate.coverage_pct.toFixed(1) + "%" : "not recorded"}. ${window.shipCFDMeshYPlusText(run, gate.yplus_estimate)}${quick(run) && gate.reason === "pass" ? "" : " " + (gate.reason || "")}`, gate.passed ? job?.accepted_mesh ? "success" : "warning" : "error");
      else if (job?.accepted_mesh) diagnostic(checks, "Accepted mesh retained", "The saved mesh passed the recorded layer and quality checks.", "success");
      const actual = job?.actual_yplus || job?.stage_details?.solve?.actual_yplus;
      if (actual && !quick(run)) diagnostic(checks, "Measured hull y+", `Mean ${Number(actual.mean.toPrecision(4))}; range ${Number(actual.minimum.toPrecision(4))}–${Number(actual.maximum.toPrecision(4))} at ${actual.time} s. Saved source: ${actual.source}. Compare with the pre-mesh estimate; the estimate can be low.`, actual.minimum < 30 || actual.maximum > 300 ? "warning" : "info");
      // Saved cases keep their frozen snappyHexMeshDict; those saved before 1.0.15 have
      // minRefinementCells 0, so a refinement loop can run on to the 100-pass cap.
      if (!quick(run) && state.mesh_estimates?.[run.run_id]?.min_refinement_cells === 0 && !job?.accepted_mesh)
        diagnostic(checks, "Saved with the earlier refinement setting", "This case was saved before refinement loops stopped at their levels, so a refinement loop can run on to OpenFOAM's limit of 100 passes; on a large mesh this can add more than an hour. A saved case keeps its settings. To mesh with the new setting, enter a new case name in Hull, then Save in Mesh setup.", "warning");
      const guidance = state.mesh_estimates?.[run.run_id]?.numerical_guidance;
      if (guidance?.mesh_solve_allowed === false) diagnostic(checks, guidance.mesh_geometry_only ? "Geometry check only" : "New mesh required", guidance.mesh_block_reason || "Prepare a new Fine or Extra fine mesh before solving resistance. Existing results will be kept.", "warning");
    }
    function render() {
      const runs = window.shipCFDListed(state, stage), removed = stage === "mesh" ? (state.archived_cases || []).filter(ofChosenMethod) : [];
      const rows=[...runs.map(run=>({run,archived:false})),...removed.map(run=>({run,archived:true}))].sort((a,b)=>caseOrder(a.run,b.run));
      const note = window.shipCFDListNote(state, stage);
      const focused = document.activeElement, focusId = focused?.dataset.runId || focused?.dataset.selectCase, focusAction = focused?.dataset.action;
      // Live utility output does not rebuild the case rows or steal keyboard focus.
      const nextSignature = JSON.stringify([runs.map(r => [r.run_id, r.display_name, r.created_at, r.method]), note, chosenMethod(), removed, state.jobs?.map(j => [j.job_id,j.phase,j.status,j.outcome,j.detail,j.accepted_mesh,j.can_continue_solve,j.checkpoint_time_s,j.can_recover,j.continuation_pending]), selected, stage, {...settings, lastStateAt: settings.connected ? null : settings.lastStateAt}, state.runtime, state.worker_error, state.mesh_estimates]);
      if (nextSignature !== signature) {
        signature = nextSignature;
        $("run-rows").replaceChildren();
        rows.forEach(({run,archived})=>renderRow($("run-rows"),run,archived));
        if (!rows.length) { const row = document.createElement("tr"), cell = document.createElement("td"); cell.colSpan = 4; cell.textContent = window.shipCFDListEmpty(state, stage); row.append(cell); $("run-rows").append(row); }
        $("recent-case-count").textContent = `${rows.length} ${rows.length === 1 ? "case" : "cases"}`;
        $("run-list-note").textContent = note; $("run-list-note").hidden = !note;
        renderActions(); renderQueue();
        if (focusId) root.querySelector(focusAction ? `button[data-run-id="${focusId}"][data-action="${focusAction}"]` : `button[data-select-case="${focusId}"]`)?.focus({preventScroll:true});
      }
      const quickPage = chosenMethod() ? chosenMethod() === "quick_estimate" : quick(runFor());
      $("heading-run").textContent=stage === "mesh" ? "Build and inspect the mesh" : quickPage ? "Run the Quick estimate" : "Run or continue the solver";
      $("heading-cases").textContent = stage === "mesh" ? "List of prepared cases" : "List of cases to solve";
      $("run-next").textContent=stage === "mesh" ? (settings.demo ? "Continue to Solve →" : "Save mesh and continue to Solve →") : "Continue to Results →";
      $("run-next").dataset.next=stage === "mesh" ? "run" : "results";
      $("run-next").dataset.nextStage="solve";
      $("save-case-stage").textContent=stage === "mesh" ? "Save mesh" : "Save run status";
      $("save-case-stage").disabled=settings.demo || settings.busy || !settings.connected || !runFor() || (stage === "mesh" && !jobFor(shown())?.accepted_mesh);
      renderDetail();
    }
    $("case-solver-files").addEventListener("click", () => callbacks.openSolverFiles?.(runFor()));
    for(const kind of ["mesh","solve"]){
      const button=$(`${kind}-copy-log`);
      button.addEventListener("mousedown",event=>event.preventDefault());
      button.addEventListener("click",async()=>{
        const log=logFor(kind),context=log.dataset.context,text=log.textContent,status=$(`${kind}-log-copy-status`);
        try{
          if(!navigator.clipboard?.writeText)throw Error("Clipboard unavailable");
          await navigator.clipboard.writeText(text);
          if(log.dataset.context===context)status.textContent="Shown log copied.";
        }catch{
          if(log.dataset.context!==context)return;
          const range=document.createRange();range.selectNodeContents(log);
          const selection=document.getSelection();selection.removeAllRanges();selection.addRange(range);
          status.textContent="Log selected. Press Ctrl+C (or Cmd+C) to copy.";
        }
      });
      $(`${kind}-save-diagnostics`).addEventListener("click",()=>{
        const run=runFor();if(!run)return;
        const job=jobFor(selected),detail=job?.stage_details?.[kind] || (job?.phase===kind ? job : null);
        const report=[`${window.shipcfdToolName} · execution diagnostics`,`Scope: ${window.shipcfdScope}`,`Report created: ${new Date().toISOString()}`,`Case: ${name(run)}`,`Run ID: ${run.run_id}`,`Stage: ${kind}`,`Service connection: ${settings.connected ? "available" : "unavailable; status is the last received snapshot"}`,`Last successful status: ${settings.lastStateAt || "Not recorded"}`,"", "Recorded attempt details (memory sampling may be absent for older attempts):",JSON.stringify(detail,null,2),"", "Automatic resource detection and execution policy at last successful status (not historical failure evidence):",JSON.stringify(state.runtime?.resources || {},null,2),"", "Last received Linux/WSL memory snapshot (not historical failure evidence):",`Memory observed: ${state.memory_now_observed_at || "Not recorded"}`,JSON.stringify(state.memory_now || {},null,2),"", "Displayed log excerpt:",logFor(kind).textContent].join("\n");
        const url=URL.createObjectURL(new Blob([report],{type:"text/plain;charset=utf-8"})),link=document.createElement("a");
        link.href=url;link.download=`HullCFD_${name(run).replace(/[^a-z0-9_.-]/gi,"_").slice(0,80)}_${kind}_diagnostics.txt`;
        link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
        $(`${kind}-log-copy-status`).textContent="Diagnostic report sent to browser downloads.";
      });
    }
    return {
      update(next, options) {
        const previous = (state.runs || []).find(r => r.run_id === selected);
        state = next; settings = options;
        if (!(state.runs || []).some(r => r.run_id === selected)) {
          // A saved continuation replaces the selected version of the same
          // case, including when its submission reply is lost. Never select an
          // unrelated case or make a selection on initial load/removal.
          selected = previous ? (state.runs || []).find(r => family(r) === family(previous))?.run_id || "" : "";
        }
        render(); return runFor();
      },
      select: choose, selected: shown, stage: () => stage
    };
  };
})();

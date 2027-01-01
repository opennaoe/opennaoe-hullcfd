// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
(() => {
  const fragment = new URLSearchParams(location.hash.slice(1));
  let token = fragment.get("session") || sessionStorage.getItem("shipcfd-session");
  if (fragment.has("session")) { sessionStorage.setItem("shipcfd-session", token); history.replaceState(null, "", location.pathname); }
  let revision = null;
  const statePath = "state?wait_for_results=0";
  const pendingPreparations = new Map();
  async function api(path, body, timeout = 30000, retry = 0) {
    const controller = new AbortController(), timer = setTimeout(() => controller.abort(), timeout);
    try {
    const response = await fetch(`/api/v1/${path}`, {method: body ? "POST" : "GET", headers: {"Authorization": `Bearer ${token}`, ...(body ? {"Content-Type": "application/json"} : {})}, ...(body ? {body: JSON.stringify(body)} : {}), signal: controller.signal});
    const result = await response.json();
    if (!response.ok) {
      const error = Error(result.error || "Local service request failed.");
      error.httpStatus = response.status;
      throw error;
    }
    return result;
    } catch (error) {
      if (error.name === "AbortError") {const timeoutError=Error(body?.action === "recover" ? "Recovery did not answer within three minutes. It may still be checking saved data. Refresh the case status before retrying; no new solve was requested." : "The local service did not answer in time. Saved work is retained; refresh status before repeating an action. If it stays unresponsive on Windows, open HullCFD setup, select Show log and save a copy.");timeoutError.transient=true;throw timeoutError;}
      // One dropped read may be transient. Never retry a mutation here.
      if (error instanceof TypeError && !body && !retry && path === statePath) {
        return api(path, undefined, timeout, 1);
      }
      if(error instanceof TypeError && !body && /^view-(catalogue|status|data)\?/.test(path)){
        if(!retry)return api(path,body,timeout,1);
        const offline=Error("Surface loading temporarily lost contact with Hull Resistance CFD. The existing display request is retained while its status is checked.");offline.transient=true;throw offline;
      }
      throw error;
    } finally { clearTimeout(timer); }
  }
  function downloadBlob(blob, filename) {
    const url = URL.createObjectURL(blob), link = document.createElement("a");
    link.href = url; link.download = filename; document.body.append(link); link.click(); link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  async function rawRequest(path, body, timeout = 300000) {
    const controller = new AbortController(), timer = setTimeout(()=>controller.abort(),timeout);
    try {
      const response = await fetch(path, {method:body?"POST":"GET",headers:{Authorization:`Bearer ${token}`,...(body?{"Content-Type":"application/octet-stream"}:{})},...(body?{body}:{}),signal:controller.signal});
      if(!response.ok) throw Error((await response.json()).error || "Local file transfer failed.");
      return response;
    } catch(error) {if(error.name==="AbortError")throw Error("The file transfer timed out. Saved cases were retained; check status before retrying.");throw error;} finally {clearTimeout(timer);}
  }
  // A pending reply confirms contact, but has no job status or revision. Keep
  // the last complete state until publication finishes. Never repeat an action.
  const waiting = shown => {
    const line = document.getElementById("results-pending");
    line.textContent = shown ? "The application is busy with results. The last status may be out of date. This page will refresh automatically." : "";
    line.hidden = !shown;
  };
  let waitingReaders = 0;
  async function readState() {
    let pending = false;
    try {
      for (;;) {
        const state = await api(statePath);
        if (state.pending !== "results") {
          revision = state.revision;
          return state;
        }
        if (!pending) {
          pending = true;
          waitingReaders++;
          waiting(true);
        }
        await new Promise(resolve => setTimeout(resolve, 2000));
      }
    } finally {
      if (pending && --waitingReaders === 0) waiting(false);
    }
  }
  window.startShipCFD({
    demo: false,
    waterProperties: async (type, temperature) => api(`water-properties?water_type=${encodeURIComponent(type)}&temperature_c=${encodeURIComponent(temperature)}`),
    uploadHull: async (name,blob) => (await rawRequest(`/api/v1/hull-upload?filename=${encodeURIComponent(name)}`,blob)).json(),
    hullBytes: async id => (await rawRequest(`/api/v1/hull-upload?upload_id=${encodeURIComponent(id)}`)).arrayBuffer(),
    geometryPreview: async input => api("geometry-preview", {input}, 120000),
    meshEstimate: async input => api("mesh-estimate", input, 20000),
    bowDirection: async input => api("bow-direction", {input}, 120000),
    continuationPreview: async run => api("continuation-preview", {run_id:run.run_id,input_sha256:run.input_sha256}, 180000),
    stopAdvice: async (run, t_start = null) => api("stop-advice", {run_id:run.run_id,input_sha256:run.input_sha256,t_start}, 12000),
    continueSolve: async (run, settings) => {
      const result = await api("continue-solve", {run_id:run.run_id,input_sha256:run.input_sha256,
        expected_revision:revision,request_id:crypto.randomUUID().replaceAll("-", ""),...settings}, 180000);
      revision=result.revision;return result;
    },
    deleteCase: async run => api("case-delete", {run_id:run.run_id,input_sha256:run.input_sha256,request_id:crypto.randomUUID().replaceAll("-", "")}),
    restoreCase: async run => api("case-restore", {run_id:run.run_id,input_sha256:run.input_sha256,request_id:crypto.randomUUID().replaceAll("-", "")}),
    purgeCase: async run => api("case-purge", {run_id:run.run_id,input_sha256:run.input_sha256,confirmation:window.shipcfdCaseName(run),request_id:crypto.randomUUID().replaceAll("-", "")}),
    clusterExport: async run => {
      const result=await api("cluster-export",{run_id:run.run_id,input_sha256:run.input_sha256},120000);
      const response=await rawRequest(result.download_url);downloadBlob(await response.blob(),result.filename);return result;
    },
    clusterImport: async (run,file) => (await rawRequest(`/api/v1/cluster-import?run_id=${encodeURIComponent(run.run_id)}`,file,300000)).json(),
    close: async () => api("close", {}, 5000),
    health: async () => api("health", undefined, 1500),
    project: async () => api("project-state"),
    saveDraft: async input => api("stage-save", {stage:"draft",input},120000),
    saveMeshForSolve: async run => api("stage-save", {stage:"mesh",run_id:run.run_id,input_sha256:run.input_sha256,open_folder:false},120000),
    saveStage: async (stage, input, run = null, analysis = null) => api("stage-save", {
      stage, ...(input ? {input} : {}), ...(run ? {run_id:run.run_id,input_sha256:run.input_sha256} : {}), ...(analysis ? {analysis_id:analysis} : {})
    },120000),
    saveProject: async input => api("stage-save", {stage:"project",input},120000),
    reviewWslMemory: () => api("review-wsl-memory", {}),
    openFolder: async (kind,run=null,analysis=null) => api("folder-open", {kind,
      ...(run ? {run_id:run.run_id,input_sha256:run.input_sha256} : {}), ...(analysis ? {analysis_id:analysis} : {})}),
    folderStatus: async id => api(`folder-open-status?request_id=${encodeURIComponent(id)}`),
    solverSettings: async (run, end_time, write_interval, mode = "update_current", surfaces_every_save = false, animation_frames = false) => {
      const result = await api("solver-settings", {run_id: run.run_id, input_sha256: run.input_sha256,
        expected_revision: revision, request_id: crypto.randomUUID().replaceAll("-", ""), end_time, write_interval, mode, surfaces_every_save, animation_frames});
      revision = result.revision; return result;
    },
    state: readState,
    prepare: async input => {
      const fingerprint = JSON.stringify({...input, n_cores:input.process_mode === "automatic" ? null : input.n_cores});
      // A lost response is not evidence that preparation failed. Retry exactly
      // the same request so the service can return its already-saved cases.
      const request = pendingPreparations.get(fingerprint) || {expected_revision: revision, request_id: crypto.randomUUID().replaceAll("-", ""), input};
      pendingPreparations.set(fingerprint, request);
      try {
        const result = await api("prepare", request);
        revision = result.revision; pendingPreparations.delete(fingerprint); return result;
      } catch (error) {
        if (error.httpStatus >= 400 && error.httpStatus < 500) pendingPreparations.delete(fingerprint);
        throw error;
      }
    },
    // Recovery verifies saved files within a 150 s service budget. Allow the
    // response the same headroom as continuation; never retry a job implicitly.
    // A stop or a cancellation names the job state it was confirmed for (revision).
    job: async (action, run, revision) => api("jobs", {action, run_id: run.run_id, input_sha256: run.input_sha256, request_id: crypto.randomUUID().replaceAll("-", ""), ...(revision === undefined ? {} : {revision})}, action === "recover" ? 180000 : 30000),
    analyse: async (run, t_start, diagnostic, execution_id) => api("analysis", {run_id: run.run_id, input_sha256: run.input_sha256, request_id: crypto.randomUUID().replaceAll("-", ""), t_start, diagnostic, ...(execution_id?{execution_id}:{})}),
    result: async (run, analysis) => api(`result?run_id=${run}&analysis_id=${analysis}`),
    history: async run => api(`history?run_id=${run}`),
    viewCatalogue: async run => api(`view-catalogue?run_id=${encodeURIComponent(run)}`,undefined,60000),
    viewStart: async selection => api("view", selection),
    viewStatus: async id => api(`view-status?view_id=${encodeURIComponent(id)}`),
    viewData: async id => api(`view-data?view_id=${encodeURIComponent(id)}`,undefined,120000),
    viewCancel: async id => api("view-cancel", {view_id: id}),
    download: async (run, analysis, kind) => {
      const response = await fetch(`/api/v1/download?run_id=${run}&kind=${kind}${analysis ? `&analysis_id=${analysis}` : ""}`, {headers: {Authorization: `Bearer ${token}`}});
      if (!response.ok) throw Error((await response.json()).error || "Export failed");
      const blob = await response.blob(), url = URL.createObjectURL(blob), link = document.createElement("a");
      link.href = url; link.download = response.headers.get("Content-Disposition")?.match(/filename="([^"]+)"/)?.[1] || `shipcfd-${kind}`;
      document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
  });
})();

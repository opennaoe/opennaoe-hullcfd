// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
(() => {
  "use strict";
  function niceTicks(low,high,intervals=4) {
    if(!Number.isFinite(low)||!Number.isFinite(high)||low>high)throw Error("Invalid chart range.");
    if(low===high){const pad=Math.abs(low)*.05||1;low-=pad;high+=pad;}
    const raw=(high-low)/Math.max(1,intervals),power=10**Math.floor(Math.log10(raw));
    const step=([1,2,2.5,5,10].find(v=>v*power>=raw*(1-1e-12))||10)*power;
    const first=Math.floor(low/step+1e-10),last=Math.ceil(high/step-1e-10);
    const values=Array.from({length:last-first+1},(_,i)=>Number(((first+i)*step).toPrecision(13)));
    return {min:values[0],max:values.at(-1),step,values};
  }
  window.shipCFDChartTicks=niceTicks;
  window.createShipCFDResults = (root, bridge, notify, showFolder = async()=>{}, methodsUI) => {
    const $ = id => root.querySelector(`#${id}`);
    const methodOf = row => row?.method ?? "time_domain";
    // The solver of a Quick estimate counts iterations, not seconds.
    const liveAxis = () => live?.x === "iteration" ? "Iteration" : "Simulation time (s)";
    const quickSelected = () => methodOf(selectedRun()) === "quick_estimate";
    const emptyTitle=$("empty-result-title").textContent;
    const emptyHelp=$("empty-result-help").textContent;
    const num = v => typeof v === "number" && Number.isFinite(v) ? (v !== 0 && Math.abs(v) < .001 ? v.toExponential(3) : v.toLocaleString("en", {maximumSignificantDigits: 4})) : "Unavailable";
    const coefficient = v => Number.isFinite(v) ? (v*1000).toPrecision(4) : "Unavailable";
    // C_T − (1+k) C_F (post.C_R) is the residuary coefficient C_R when k = 0 and the ITTC-1978
    // form-factor estimate of C_W when k is the hull's form factor; the solver resolves no wave component.
    const residualLabel = k => k === 0 ? "C_R · residuary, C_T − C_F × 10³" : Number.isFinite(k) && k > 0 ? "C_W · ITTC-1978 estimate, C_T − (1+k) C_F × 10³" : "C_T − (1+k) C_F × 10³";
    let state = {}, viewed = null, loading = 0, working = false, live = null, desiredAnalysis = "", liveEpoch = 0, preview = null, previewEpoch = 0, previewError = false, previewSourceKey = "", preferredRun = "";
    function options(select, values, empty) {
      const old = select.value;
      const key = JSON.stringify(values);
      if (select.dataset.key === key) return;
      select.dataset.key = key; select.replaceChildren();
      for (const [value, label] of values.length ? values : [["", empty]]) {
        const item = document.createElement("option"); item.value = value; item.textContent = label; select.append(item);
      }
      if (values.some(v => v[0] === old)) select.value = old;
    }
    const plots = {};
    let monitorKey = "";
    function chart(id, xs, lines, xLabel, yLabel, averagingWindow = null, yUnit = "") {
      const plot = plots[id] ||= window.createShipCFDPlot($(id), {logarithmic:id === "residual-plot",focusWindow:id === "result-plot" || id === "preview-plot"});
      const identity = id === "preview-plot" ? preview?.run_id+":"+preview?.attempt : id === "result-plot" ? viewed?.summary.analysis_id : id === "sweep-plot" ? $("result-run").value + ":" + $("sweep-metric").value : monitorKey + (id === "residual-plot" ? ":" + $("residual-mode").value : "");
      const recent=id==="preview-plot"&&xs.length>1?[xs[0]+(xs.at(-1)-xs[0])*.5,xs.at(-1)]:null;
      plot.setData({xs,lines,xLabel,yLabel,yUnit,xUnit:xLabel==="Iteration"?"iterations":"s",window:recent||averagingWindow,windowLabel:recent?"Recent samples · last 50% of time":"Analysis interval",windowIsDisplayOnly:Boolean(recent)},identity);
    }
    function render(data) {
      const s=data.summary,p=s.post,n=s.normalization,quick=quickSelected();
      if(methodOf(s)!==methodOf(selectedRun()) || Boolean(s.quick_estimate)!==quick || (quick&&!window.showShipCFDQuickResult))
        throw Error("The saved result does not match the available method for this case.");
      ++previewEpoch;preview=null;previewError=false;viewed=data;
      $("available-result").hidden=true;
      $("empty-result").hidden=true;$("result-content").hidden=false;
      const loadedRun=(state.retained_runs||state.runs||[]).find(r=>r.run_id===s.run_id);
      $("result-heading").textContent=`${window.shipcfdCaseName(loadedRun||{run_id:s.run_id,Fn:s.Fn})} · ${quick ? "saved estimate" : s.execution_origin==="cluster_import" ? "saved analysis of an imported solve" : s.diagnostic ? "saved provisional analysis" : "saved analysis"}`;
      $("result-heading").title=`Saved analysis ${s.analysis_id}`;
      const canvas=$("result-plot");
      $("result-plot-title").textContent=quick?"Viscous coefficients by iteration":"Resistance coefficients over time";
      const label=quick?"Viscous total, pressure and wall shear against iteration":"Total, pressure and wall-shear resistance coefficients over simulation time";
      canvas.ariaLabel=label+(canvas.dataset.plotInstructions||"");
      if(quick){
        window.showShipCFDQuickResult(data,$,num,coefficient);
        window.shipCFDSubscripts($("result-values"),$("result-basis"),$("result-checks"));
        redraw();controls();return;
      }
      $("result-values").replaceChildren();
      [["Total resistance",`${num(p.R_T)} N`],["C_T × 10³",coefficient(p.C_T)],["C_P · pressure × 10³",coefficient(p.C_P)],["C_Fv · wall shear × 10³",coefficient(p.C_V)],["C_F · ITTC-57 × 10³",coefficient(p.C_F)],[residualLabel(n.form_factor),coefficient(p.C_R)],["C_W · from the CFD solution","Not separated by the solver"],["Fixed sinkage / trim","0 m / 0°"]].forEach(([label,value])=>{const d=document.createElement("div"),dt=document.createElement("dt"),dd=document.createElement("dd");dt.textContent=label;dd.textContent=value;d.append(dt,dd);if(label==="C_T × 10³"){const ci=document.createElement("small");ci.className="coefficient-ci";ci.title="The confidence interval uses the same × 10³ scale as C_T.";ci.textContent=Number.isFinite(p.C_T_ci95)?`95% CI ±${coefficient(p.C_T_ci95)}` : "95% CI unavailable";dd.append(" ",ci);}$("result-values").append(d);});
      $("result-basis").textContent=`U = ${num(s.U)} m/s · ${n.length_basis} = ${num(n.length)} m · S = ${num(n.area)} m² (${n.area_basis}) · ρ = ${num(n.rho)} kg/m³ · k = ${num(n.form_factor)}. Averaging: ${num(p.averaging_window_start)}–${num(p.averaging_window_end)} s; ${p.n_samples_force} full-resolution samples.`;
      // One note, a line for each thing to know before the numbers are used.
      const actual=s.actual_yplus,outside=actual&&(actual.minimum<30||actual.maximum>300),external=s.execution_origin==="cluster_import";
      const lines=[
        [external?"External result":s.diagnostic?"Provisional result":"Saved result",`${external?"imported cluster output; completion and the actual mesh are not verified here (recorded outcome: "+s.execution_outcome+")":"from a "+s.execution_outcome+" solve"}. It is a saved snapshot and does not follow a newer solve.${s.diagnostic?" An unfinished or thinly sampled run does not establish a converged resistance.":""}`],
        ["Force stationarity",`${p.converged_force?"met":"not met"} (std/mean ${num(p.force_std_over_mean_pct)}%, drift ${num(p.force_drift_pct)}%).`],
        ["Statistical precision",p.converged_stat?`met (95% CI on C_T × 10³: ±${coefficient(p.C_T_ci95)}).`:`not established (95% CI on C_T × 10³: ${Number.isFinite(p.C_T_ci95)?"±"+coefficient(p.C_T_ci95):"unavailable"}).`],
        ["Hull y+",actual?`mean ${num(actual.mean)}, range ${num(actual.minimum)}–${num(actual.maximum)} at ${num(actual.time)} s; estimate before meshing ${num(s.mesh_yplus_estimate)}.${outside?" Some values are outside 30–300: review the wall treatment before relying on the resistance.":""}`:`not available in the saved output; estimate before meshing ${num(s.mesh_yplus_estimate)}, which can be low and is not a flow measurement.`],
        ["Not established by these checks","numerical uncertainty and benchmark validation."],
      ];
      const list=document.createElement("ul");list.className="note-lines";
      for(const [title,text] of lines){const item=document.createElement("li"),strong=document.createElement("strong");strong.textContent=title+": ";item.append(strong,text);list.append(item);}
      $("result-checks").replaceChildren(list);if(actual)$("result-checks").title=`y+ read from ${actual.source}`;else $("result-checks").removeAttribute("title");
      $("result-checks").classList.toggle("warning",Boolean(s.diagnostic||external||!p.converged_force||!p.converged_stat||outside||!actual));
      if(p.notes?.length){const details=document.createElement("details"),summary=document.createElement("summary"),notes=document.createElement("ul");summary.textContent="Recorded analysis notes";for(const note of p.notes){const item=document.createElement("li");item.textContent=String(note);notes.append(item);}details.append(summary,notes);$("result-checks").append(details);}
      $("trace-caption").textContent=`The values above are averages; the curves are instantaneous, on the same ×10³ scale. Shading marks the averaged interval. ${data.trace.display_sample_count} display points from ${data.trace.raw_sample_count} samples; exports and statistics use all samples.`;
      window.shipCFDSubscripts($("result-values"),$("result-basis"),$("result-checks"));
      redraw(); controls();
    }
    function redrawSweep() {
      const run = selectedRun(), quick = quickSelected();
      const revision = run?.record?.split("/")[1];
      const latest = new Map();
      for (const item of state.analyses || []) {
        if (!revision || item.revision !== revision || methodOf(item) !== methodOf(run) ||
            item.diagnostic || item.execution_origin === "cluster_import") continue;
        if (quick && item.execution_origin !== "local") continue;
        const old = latest.get(item.run_id);
        if (!old || item.created_utc >= old.created_utc) latest.set(item.run_id, item);
      }
      const points = quick
        ? window.shipCFDQuickSweep(state.retained_runs || state.runs || [], revision, latest)
        : [...latest.values()].sort((a,b) => a.Fn - b.Fn);
      const count = points.filter(p => Number.isFinite(p.R_T) && Number.isFinite(p.C_T)).length;
      // One speed is no sweep.
      $("sweep-panel").hidden = count < 2;
      $("result-rows").replaceChildren();
      $("sweep-caption").textContent = "";
      if (count < 2) return;

      const speeds = points.map(p => quick ? window.shipCFDQuickSpeedText(p) : [num(p.Fn), num(p.U)]);
      // Even two speeds closer than six significant digits must have distinct rows.
      const expand = quick && new Set(speeds.map(pair => pair[0])).size < points.length;
      for (const [index, point] of points.entries()) {
        const tr = document.createElement("tr");
        const [fn, speed] = speeds[index];
        for (const text of [expand ? String(point.Fn) : fn, speed, point.R_T === null ? "—" : num(point.R_T),
            point.C_T === null ? "—" : coefficient(point.C_T), quick ? point.status : "Saved analysis"]) {
          const td = document.createElement("td");
          td.textContent = text;
          tr.append(td);
        }
        $("result-rows").append(tr);
      }
      const metric = $("sweep-metric").value;
      const values = points.map(p => p[metric] === null ? null : metric === "C_T" ? p.C_T * 1000 : p.R_T);
      const line = {name: quick ? "Estimated " + metric : metric, values, showPoints: quick};
      chart("sweep-plot", points.map(p => p.Fn), [line], "Froude number Fn",
        metric === "R_T" ? "Resistance (N)" : "C_T × 10³");
      if (quick) {
        $("sweep-caption").textContent = "The latest estimate of each speed saved together with the selected case." +
          (count < points.length ? " Speeds without an estimate leave a gap." : "");
      } else {
        const external = viewed?.summary.execution_origin === "cluster_import";
        $("sweep-caption").textContent =
          "The latest analysis of a completed solve for each speed saved together with the selected case. Provisional and imported results are left out" +
          (external ? ", the selected one included." : ".");
      }
    }
    function redraw() {
      if(viewed?.summary.quick_estimate){
        const t=viewed.trace,q=viewed.summary.quick_estimate;
        chart("result-plot",t.iteration,[
          {name:"Viscous total",values:t.C_V.map(v=>v*1000)},
          {name:"Viscous pressure",values:t.C_viscous_pressure.map(v=>v*1000)},
          {name:"Wall shear",values:t.C_shear.map(v=>v*1000)}
        ],"Iteration","Coefficient × 10³",[q.iteration_start,q.iteration_end]);
      }else if(viewed){const t=viewed.trace,p=viewed.summary.post;chart("result-plot",t.time_s,[{name:"C_T",values:t.C_T.map(v=>v*1000)},{name:"C_P",values:t.C_P.map(v=>v*1000)},{name:"C_Fv",values:t.C_V.map(v=>v*1000)}],"Simulation time (s)","Coefficient × 10³",[p.averaging_window_start,p.averaging_window_end]);}
      redrawSweep();
      if(live?.time_s?.length)chart("live-plot",live.time_s,live.x==="iteration"?[{name:"Viscous force",values:live.Fx_full_N},{name:"Pressure part",values:live.Fx_pressure_full_N},{name:"Shear part",values:live.Fx_viscous_full_N}]:[{name:"Full-hull Fx",values:live.Fx_full_N}],liveAxis(),"Force (N)",null,"N");
      if(live?.residuals){const r=live.residuals,mode=$("residual-mode").value;chart("residual-plot",r.time_s,r.series.map(line=>({name:line.name,values:line[mode]})),liveAxis(),mode === "final" ? "Final residual" : "Initial residual");}
      if(preview?.time_s?.length && !$("analysis-select").value)renderPreview();
      Object.values(plots).forEach(plot=>plot.draw());
    }
    function currentJob(){return (state.jobs||[]).find(j=>j.job_id===$("result-run").value);}
    function activeSolve(){const job=currentJob();return job?.phase==="solve"&&["running","queued","stop_requested"].includes(job.status);}
    function previewSource(){const job=currentJob();return JSON.stringify([$("result-run").value,job?.stage_details?.solve?.attempt||job?.active_attempt||""]);}
    function renderPreview(){
      if(!preview?.time_s?.length||preview.run_id!==$("result-run").value||$("analysis-select").value)return;
      const run=(state.retained_runs||state.runs||[]).find(r=>r.run_id===preview.run_id),n=preview.normalization,denom=n?.rho*n?.area*n?.speed**2/2;
      const valid=Number.isFinite(denom)&&denom>0,signs=preview.Fx_full_N.map(v=>v<0?-1:1);
      // Orient each instantaneous component with that sample's total force;
      // C_T then matches the explicitly labelled resistance magnitude.
      const series=(values)=>valid?(values||[]).map((v,i)=>signs[i]*v/denom):[];
      const ct=series(preview.Fx_full_N),cp=series(preview.Fx_pressure_full_N),cv=series(preview.Fx_viscous_full_N),time=preview.time_s.at(-1);
      $("available-result").hidden=false;$("empty-result").hidden=true;$("result-content").hidden=true;
      $("preview-title").textContent=`${window.shipcfdCaseName(run)} · force history`;
      $("preview-caption").textContent=`${activeSolve()?"Solve in progress: i":"I"}nstantaneous values at ${num(time)} s (${preview.time_s.length} force sample${preview.time_s.length===1?"":"s"}), not a time average. The start-up transient may not have settled; stationarity, uncertainty and accuracy are not established.${preview.time_s.length<2?" One sample cannot define an average.":""}`;
      $("preview-values").replaceChildren();
      for(const [label,value] of [["Instantaneous resistance magnitude",`${num(Math.abs(preview.Fx_full_N.at(-1)))} N`],["Instantaneous C_T × 10³",coefficient(ct.at(-1))],["Pressure coefficient × 10³",coefficient(cp.at(-1))],["Wall-shear coefficient × 10³",coefficient(cv.at(-1))]]){const box=document.createElement("div"),dt=document.createElement("dt"),dd=document.createElement("dd");dt.textContent=label;dd.textContent=value;box.append(dt,dd);$("preview-values").append(box);}
      window.shipCFDSubscripts($("preview-values"));
      chart("preview-plot",preview.time_s,[{name:"C_T",values:ct.map(v=>v*1000)},{name:"C_P",values:cp.map(v=>v*1000)},{name:"C_Fv",values:cv.map(v=>v*1000)}],"Simulation time (s)","Instantaneous coefficient × 10³");
    }
    async function refreshPreview(){
      if(quickSelected()||bridge.demo||working||desiredAnalysis||$("analysis-select").value)return;
      const id=$("result-run").value,epoch=++previewEpoch;if(!id)return;
      try{const data=await bridge.history(id);if(epoch!==previewEpoch||working||desiredAnalysis||id!==$("result-run").value||$("analysis-select").value)return;
        if(data.run_id&&data.run_id!==id)throw Error("The returned history belongs to a different case.");
        const attempt=currentJob()?.stage_details?.solve?.attempt||currentJob()?.active_attempt;
        if(data.attempt&&attempt&&data.attempt!==attempt)throw Error("The solver attempt changed; refreshing the selected case.");
        preview={...data,run_id:id};previewError=false;$("empty-result-help").textContent=emptyHelp;$("available-result").hidden=!data.time_s?.length;$("empty-result").hidden=Boolean(data.time_s?.length);renderPreview();controls();
      }catch(error){if(epoch===previewEpoch){preview=null;previewError=true;$("available-result").hidden=true;$("empty-result").hidden=false;$("empty-result-help").textContent="Available samples could not be read: "+error.message+" Saved fields can still be inspected independently.";controls();}}
    }
    function selectedExecution() {
      const id=$("result-run").value,analysis=(state.analyses||[]).find(a=>a.analysis_id===$("analysis-select").value && a.run_id===id);
      const list=(state.executions||[]).filter(e=>e.run_id===id).sort((a,b)=>(a.created_utc||"").localeCompare(b.created_utc||""));
      if(!analysis&&activeSolve())return null;
      return list.find(e=>e.execution_id===analysis?.execution_id) || list.at(-1);
    }
    function controls() {
      const id=$("result-run").value,execution=selectedExecution(),quick=quickSelected();
      const analysis=$("analysis-select").value,ready=viewed?.summary.run_id===id&&viewed.summary.analysis_id===analysis;
      const select=$("analysis-select"),hasSaved=[...select.options].some(option=>option.value),hasSamples=preview?.run_id===id&&Boolean(preview.time_s?.length),checked=preview?.run_id===id;
      const latest=[...select.options].find(option=>!option.value);
      $("empty-result-title").textContent=quick?(hasSaved?"Saved Quick estimate":"No completed Quick estimate"):emptyTitle;
      if(quick)$("empty-result-help").textContent="Quick results use the settled iteration interval of a completed solve.";
      if(latest)latest.textContent=quick?"No completed estimate":hasSamples?"Current force history":previewError?"Results could not be checked":checked?(hasSaved?"Current force history · no samples yet":"No results available yet"):!id||bridge.demo?"No results available yet":analysis?"Current force history":"Checking for results…";
      // A saved analysis already passed the server's sample requirement. Latest
      // solve output must establish it from the current, successfully read history.
      const savedSource=(state.analyses||[]).some(a=>a.run_id===id&&a.analysis_id===analysis);
      const canAverage=savedSource||new Set((checked?preview.time_s||[]:[]).filter(Number.isFinite)).size>=2;
      const availability=analysis?(quick?"Saved estimate selected.":"Saved analysis selected."):(latest?.textContent||"No results available yet")+(hasSamples&&!canAverage?". Create analysis needs at least two distinct force times.":"");
      if($("result-availability").textContent!==availability)$("result-availability").textContent=availability;
      select.disabled=working||!hasSaved;
      $("analysis-selector").hidden=!hasSaved;
      const active=activeSolve()&&!analysis;
      // Shown where there is a stopped or ended solve to average.
      $("analysis-options").hidden=quick||active||!execution;
      $("average-start").disabled=quick||bridge.demo||working||!execution;
      $("save-results").disabled=bridge.demo||working||!ready;
      $("open-results-folder").disabled=bridge.demo||working||!id;
      const provisional=execution&&execution.outcome!=="completed";
      if(provisional)$("diagnostic-analysis").checked=true;
      $("diagnostic-analysis").disabled=quick||bridge.demo||working||!execution||Boolean(provisional);
      $("analyse").disabled=quick||bridge.demo||working||!execution||!canAverage;
      root.querySelectorAll("[data-export]").forEach(b=>{
        b.hidden=quick&&b.dataset.export==="bundle";
        b.disabled=b.hidden||bridge.demo||working||(b.dataset.export==="bundle"?!execution||Boolean(analysis)&&!ready:!ready);
      });
      const error=state.analysis_errors?.[id];
      const job=currentJob(),hasSolve=activeSolve()||job?.stage_details?.solve?.attempt||execution;
      // what the case has is said once, beside its selection. The line before this one
      // names the solve ("Target 15 s · Fields every 3 s · solve cancelled"); this adds what
      // can be done with it, and nothing where no solve is recorded.
      const sampleStatus=hasSamples?"Its force samples are shown below.":previewError?"Its force samples could not be read.":checked?"No force samples yet.":"Checking for force samples…";
      const text=quick?(error||""):!hasSolve?"":error?`Saved analysis unavailable: ${error}. Force samples and saved fields can still be inspected.`:analysis?"":activeSolve()?`${sampleStatus} An average can be created after the solve stops.`:execution?`${execution.origin==="cluster_import"?"Imported output, not verified here. ":""}${sampleStatus}${hasSamples&&!canAverage?" An average needs at least two force times.":""}`:sampleStatus;
      if($("analysis-status").textContent!==text)$("analysis-status").textContent=text;
      choices();
    }
    // The saved analyses as radio buttons beside the case; the hidden list keeps the value,
    // as before, so every reader of the selection is unchanged.
    function choices(){
      const select=$("analysis-select"),box=$("analysis-choices"),key=JSON.stringify([...select.options].map(option=>[option.value,option.textContent]));
      if(box.dataset.key!==key){box.dataset.key=key;box.replaceChildren(...[...select.options].map(option=>{const label=document.createElement("label"),input=document.createElement("input");label.className="choice";input.type="radio";input.name="analysis-choice";input.value=option.value;label.append(input,option.textContent);return label;}));}
      box.querySelectorAll("input").forEach(input=>{input.checked=input.value===select.value;input.disabled=select.disabled;});
    }
    let selectionKey = "", readingKey = null;
    function selection() { return JSON.stringify([$("result-run").value, $("analysis-select").value]); }
    function hideResult() { viewed=null;$("result-content").hidden=true;$("empty-result").hidden=false; }
    function syncSelection() {
      const key=selection();
      if(key!==selectionKey){selectionKey=key;++loading;readingKey=null;hideResult();}
      if(viewed&&(viewed.summary.run_id!==$("result-run").value||viewed.summary.analysis_id!==$("analysis-select").value))hideResult();
    }
    async function selectAnalysis() {
      syncSelection();
      const run=$("result-run").value,analysis=$("analysis-select").value,epoch=++loading,key=selection();
      viewed=null;$("result-content").hidden=true;$("empty-result").hidden=false;
      $("available-result").hidden=true;
      controls();
      if(!run||!analysis){viewed=null;$("result-content").hidden=true;$("empty-result").hidden=false;controls();void refreshPreview();redraw();return;}
      readingKey=key;
      try {const data=await bridge.result(run,analysis);if(epoch===loading&&selection()===key){
        if(data.summary?.run_id!==run||data.summary?.analysis_id!==analysis)throw Error("The returned analysis does not match the selected case and analysis.");
        render(data);
      }}
      catch(error){if(epoch===loading){viewed=null;$("result-content").hidden=true;$("empty-result").hidden=false;notify(error.message,true);controls();}}
      finally {if(epoch===loading)readingKey=null;}
    }
    function update(next) {
      const previous=$("result-run").value;
      const chosen=window.shipCFDCurrentCase(next,preferredRun)||window.shipCFDFollowCurrent(state,next,previous);
      state=next;
      options($("result-run"),window.shipCFDListed(state,"results").map(r=>[r.run_id,window.shipcfdCaseName(r)]),"No finished results");
      const note=$("result-run").value?window.shipCFDListNote(state,"results"):bridge.demo?"":window.shipCFDListEmpty(state,"results");
      $("result-list-note").textContent=note;$("result-list-note").hidden=!note;$("result-run").disabled=!$("result-run").value;
      if(chosen&&[...$("result-run").options].some(o=>o.value===chosen))$("result-run").value=chosen;
      preferredRun="";
      const source=previewSource();
      if(previous!==$("result-run").value||source!==previewSourceKey){++previewEpoch;preview=null;previewError=false;viewed=null;$("available-result").hidden=true;$("result-content").hidden=true;$("empty-result").hidden=false;$("empty-result-help").textContent=emptyHelp;}
      previewSourceKey=source;
      $("result-settings-status").textContent=window.shipCFDSettingsLabel(state,(state.retained_runs||state.runs||[]).find(r=>r.run_id===$("result-run").value));
      const list=(state.analyses||[]).filter(a=>a.run_id===$("result-run").value&&methodOf(a)===methodOf(selectedRun())).sort((a,b)=>b.created_utc.localeCompare(a.created_utc));
      // Quick has no time-history preview. Open its latest accepted result directly.
      const current=quickSelected()?[]:[["","No results available yet"]];
      options($("analysis-select"),[...current,...list.map((a,i)=>[a.analysis_id,`Saved ${quickSelected()?"estimate":"analysis"} ${list.length-i} · ${new Date(a.created_utc).toLocaleString()}${a.execution_origin==="cluster_import"?" · external":a.diagnostic?" · provisional":""}`])],"No results available yet");
      if(desiredAnalysis&&list.some(a=>a.analysis_id===desiredAnalysis)){$("analysis-select").value=desiredAnalysis;desiredAnalysis="";}
      syncSelection();
      if(!$("result-run").value||!$("analysis-select").value)hideResult();
      else if(!working&&!viewed&&readingKey!==selection())void selectAnalysis();
      controls();redraw();
      if(!$("panel-results").hidden&&!$("analysis-select").value)void refreshPreview();
    }
    $("result-run").addEventListener("change",()=>{$("diagnostic-analysis").checked=false;viewed=null;preview=null;$("available-result").hidden=true;$("result-content").hidden=true;$("analysis-select").value="";update(state);if(!quickSelected())void selectAnalysis();});
    $("analysis-select").addEventListener("change",selectAnalysis);
    $("analysis-choices").addEventListener("change",event=>{if(event.target.name!=="analysis-choice")return;$("analysis-select").value=event.target.value;void selectAnalysis();});
    $("sweep-metric").addEventListener("change",redraw);
    $("diagnostic-analysis").addEventListener("change",controls);
    const selectedRun = () => (state.retained_runs || state.runs || []).find(run=>run.run_id === $("result-run").value);
    $("open-results-folder").addEventListener("click",async()=>{
      const run=selectedRun();if (!run || working || bridge.demo) return;
      const analysis=$("analysis-select").value || null;
      working=true;controls();notify("Opening this case's results folder…");
      try { await showFolder(await bridge.openFolder("results",run,analysis)); }
      catch(error) { notify(error.message,true); } finally { working=false;controls(); }
    });
    $("save-results").addEventListener("click",async()=>{
      const run=selectedRun(),analysis=$("analysis-select").value;
      if (!run || !analysis || working || bridge.demo || viewed?.summary.run_id!==run.run_id || viewed.summary.analysis_id!==analysis) return;
      working=true;controls();notify("Saving the selected analysis in its case folder…");
      try { const result=await bridge.saveStage("results",null,run,analysis);const message=result?.warning || `Results saved for ${window.shipcfdCaseName(run)}.`;notify(message);await showFolder(result?.folder,message); }
      catch(error) { notify(error.message,true); } finally { working=false;controls(); }
    });
    $("analyse").addEventListener("click",async()=>{
      if($("analyse").disabled)return;
      const run=(state.retained_runs||state.runs||[]).find(r=>r.run_id===$("result-run").value);if(!run)return;
      const value=$("average-start").value.trim(),start=value===""?null:Number(value);
      if(start!==null&&(!Number.isFinite(start)||start<0)){notify("Enter a finite nonnegative averaging start, or leave it blank.",true);return;}
      syncSelection();const epoch=++loading,key=selection();
      // This request supersedes a pending saved-result read. Its stale finally
      // cannot clear readingKey, so release it here for recovery after failure.
      readingKey=null;
      working=true;controls();
      try{const execution=selectedExecution();const data=await bridge.analyse(run,start,$("diagnostic-analysis").checked||execution?.outcome!=="completed",execution?.execution_id);if(epoch!==loading||selection()!==key||!(state.retained_runs||state.runs||[]).some(r=>r.run_id===run.run_id))return;
        if(data.summary?.run_id!==run.run_id||!data.summary?.analysis_id)throw Error("The returned analysis does not match the requested case.");
        // Select the new result now, without waiting for the next workspace poll.
        const select=$("analysis-select"),id=data.summary.analysis_id;
        // A workspace poll can publish the new analysis before this reply.
        if(![...select.options].some(option=>option.value===id)){
          const option=document.createElement("option");option.value=id;option.textContent="New analysis "+id.slice(0,8);select.append(option);
        }
        select.value=id;
        syncSelection();desiredAnalysis=data.summary.analysis_id;render(data);notify("A new analysis is saved. Earlier analyses are retained.");}
      catch(error){notify(error.message,true);}
      finally{working=false;controls();}
    });
    root.querySelectorAll("[data-export]").forEach(button=>button.addEventListener("click",async()=>{
      working=true;controls();
      try{await bridge.download($("result-run").value,viewed?.summary.analysis_id,button.dataset.export);notify("Export ready.");}
      catch(error){notify(error.message,true);}
      finally{working=false;controls();}
    }));
    ["result-plot","sweep-plot","live-plot"].forEach(id=>new ResizeObserver(redraw).observe($(id)));
    matchMedia("(prefers-color-scheme: dark)").addEventListener("change",redraw);
    window.shipCFDOnTheme?.(redraw);
    $("residual-mode").addEventListener("change",redraw);
    for(const id of ["live-plot","residual-plot","preview-plot"])chart(id,[],[],"Simulation time (s)",id==="residual-plot"?"Residual":"Available samples");
    return {update,redraw:()=>{redraw();if(!$("panel-results").hidden)void refreshPreview();},select:id=>{if(id!==$("result-run").value){preferredRun=id;preview=null;viewed=null;$("available-result").hidden=true;$("result-content").hidden=true;$("analysis-select").value="";update(state);if(!quickSelected())void selectAnalysis();}},live:async (next, selectedRun)=>{
      const epoch=++liveEpoch;
      const job=(next.jobs||[]).find(j=>j.job_id===selectedRun);
      // A case that is only ready to solve has no force history or residuals to show.
      if(!selectedRun||bridge.demo||!(next.jobs||[]).some(j=>j.job_id===selectedRun&&(Boolean(j.stage_details?.solve?.attempt)||j.phase==="solve"&&["running","stop_requested"].includes(j.status)))){$("live-panel").hidden=true;$("residual-panel").hidden=true;live=null;return;}
      const attempt=job?.stage_details?.solve?.attempt||job?.active_attempt||"";
      const identity=selectedRun+":"+attempt;
      if(identity!==monitorKey){monitorKey=identity;live=methodOf((next.retained_runs||next.runs||[]).find(run=>run.run_id===selectedRun))==="quick_estimate"?{x:"iteration"}:null;chart("live-plot",[],[],liveAxis(),"Force (N)",null,"N");chart("residual-plot",[],[],liveAxis(),"Residual");}
      $("live-panel").hidden=false;
      $("residual-panel").hidden=false;$("residual-caption").textContent=live?.residuals?.label||`Waiting for completed ${liveAxis()==="Iteration"?"iterations":"solver timesteps"}.`;
      try{
        const response=await bridge.history(selectedRun);if(epoch!==liveEpoch)return;
        if(response.run_id&&response.run_id!==selectedRun||response.attempt&&attempt&&response.attempt!==attempt)throw Error("The solver attempt changed; refreshing the selected case.");
        live=response;
        $("live-caption").textContent=live.label||"No force samples yet.";
        $("residual-caption").textContent=live.residuals?.label||"Residual output is not available from this solver yet.";
        redraw();
      }catch(error){if(epoch===liveEpoch){$("residual-caption").textContent="Live data could not be refreshed. "+error.message;$("live-caption").textContent="Last received force samples; live refresh temporarily unavailable.";}}
    }};
  };
})();

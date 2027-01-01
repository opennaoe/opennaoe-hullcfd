// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
(() => {
  "use strict";
  const quantities={p:"Pressure · p",p_rgh:"Reduced pressure · p_rgh",U:"Velocity magnitude · |U|","alpha.water":"Water fraction · α",yPlus:"Wall units · y⁺",wallShearStress:"Wall shear stress",z:"Wave elevation · z",mesh:"Mesh edges"};
  // A Quick estimate is shown in coefficients of the ship speed, which the server computes.
  const coefficients={p:"Pressure coefficient · Cp",U:"Flow speed / ship speed · |u|/U",yPlus:"Wall units · y⁺",wallShearStress:"Skin friction · 10³ Cf"};
  const surfaceNames={hull:"Hull",hullSurface:"Hull",midPlane:"Centreplane",centreplane:"Centreplane",interface:"Free surface",waterplane:"Waterplane"};
  const cacheLimit=128*1024*1024;
  // Colour choices of a surface, shown as sub-tabs in this order.
  const fieldOrder=['p','p_rgh','U','alpha.water','yPlus','wallShearStress'];
  const ordered=list=>[...list].sort((a,b)=>(fieldOrder.indexOf(a)+1||99)-(fieldOrder.indexOf(b)+1||99)||a.localeCompare(b));
  function retainedBytes(value,seen=new Set()){
    if(value===null||typeof value!=="object")return typeof value==="number"?8:0;
    if(seen.has(value))return 0;seen.add(value);
    if(ArrayBuffer.isView(value))return value.byteLength;
    return 32+Object.values(value).reduce((n,item)=>n+retainedBytes(item,seen),0);
  }
  window.createShipCFDViewPanel=(root,bridge,methodsUI)=>{
    const $=id=>root.querySelector(`#view-${id}`),message=text=>$('status').textContent=text;
    let state={},runs=[],catalogue=null,mode="mesh",tabs=[],selectedTab="",field="",renderer=null,lastData=null,loadedKey="",loading=false,refreshing=false,visible=false,stale=false,unseen=false,epoch=0,poll=0,context=null,viewId=null,jobSignature="",queued=false;
    const cache=new Map(),fieldChoices=new Map(),lastViews=new Map();let cacheBytes=0,pendingStarts=0;
    let parked=null; // the case and its saved surfaces while the list of a mode is empty; returning shows them again
    const run=()=>runs.find(r=>r.run_id===$('run').value);
    // The Animation tab shares the case, the saved-surface catalogue and the status line.
    const animation=window.createShipCFDAnimation(root,bridge,{run,catalogue:()=>catalogue,message:text=>message(text),loadingElsewhere:()=>loading||pendingStarts>0,empty:()=>window.shipCFDListEmpty(state,'view-animation'),changed:()=>controls()});
    const chosen=()=>tabs.find(t=>t.key===selectedTab);
    // The physical surface of a tab: Hull is read from written surfaces at one
    // time and from saved fields at another, under different tab keys.
    const physical=tab=>tab?tab.combined?'combined':tab.label:'';
    const time=()=>$('time').value;
    // The saves of a Quick estimate are numbered by iteration.
    const quick=()=>run()?.method==='quick_estimate';
    const at=value=>quick()?`iteration ${value}`:`${value} s`;
    const sourceTime=(source)=>source?.times?.find(t=>t.time===(source.kind==='mesh'?'0':time()));
    const patchFields=(source,patch)=>{const saved=sourceTime(source);return saved?.patch_fields?saved.patch_fields[patch]||[]:saved?.fields||[];};
    const fieldsFor=tab=>tab?.combined&&mode!=='mesh'&&quick()?(patchFields(tab.source,tab.hullPatch).length?patchFields(tab.water,tab.waterPatch):[]):tab?.combined?(patchFields(tab.source,tab.hullPatch).length&&patchFields(tab.water,tab.waterPatch).length?[mode==='mesh'?'mesh':'z']:[]):patchFields(tab?.source,tab?.patch);
    const currentKey=()=>JSON.stringify([run()?.run_id,run()?.input_sha256,mode,time(),selectedTab,field,chosen()?.source.attempt,chosen()?.water?.attempt]);
    function options(select,items,empty){
      const old=select.value,key=JSON.stringify([items,empty]);if(select.dataset.key===key)return;
      select.dataset.key=key;select.replaceChildren();for(const [value,label] of items.length?items:[["",empty]]){const item=document.createElement('option');item.value=value;item.textContent=label;select.append(item);}if(items.some(item=>item[0]===old))select.value=old;
    }
    function retain(){
      if(!lastData||!loadedKey||!renderer)return;
      const snapshot=renderer.snapshot?.(),entry={data:lastData,snapshot,edges:$('edges').checked,mirror:$('mirror').checked,legend:$('legend-position').value};
      entry.bytes=retainedBytes(entry);const old=cache.get(loadedKey);if(old){cacheBytes-=old.bytes;cache.delete(loadedKey);}
      if(entry.bytes>cacheLimit)return;
      cache.set(loadedKey,entry);cacheBytes+=entry.bytes;
      while(cache.size>16||cacheBytes>cacheLimit){const key=cache.keys().next().value;cacheBytes-=cache.get(key).bytes;cache.delete(key);}
    }
    const elevationView=data=>data?.field==='z'&&(data.patch==='interface'||data.patch==='combined');
    function clear(){
      renderer?.clear();lastData=null;loadedKey="";$('loaded').textContent="No surface loaded for this selection.";$('loaded').dataset.full="";$('loaded').title="";$('legend').hidden=true;$('summary').textContent='Select a surface to load it. Each loaded view keeps its camera and zoom.';$('save-image').disabled=true;$('mirror').disabled=true;$('mirror').checked=false;
    }
    // A surface that could not be shown says so where the picture would be; the reason is in the status line.
    function failed(text){message(text);if(!lastData)$('loaded').textContent='This surface could not be displayed. The reason is in the status line above the surface tabs.';}
    function invalidate(){retain();++epoch;queued=false;if(context){context.cancelled=true;if(viewId)void bridge.viewCancel(viewId).catch(()=>{});}clearTimeout(poll);context=null;viewId=null;loading=false;clear();}
    function settings(){
      const item=run(),job=(state.jobs||[]).find(j=>j.job_id===item?.run_id),storage=catalogue?.storage;
      let text=mode==='mesh'?(job?.accepted_mesh?'Mesh accepted':window.shipCFDStageStatus(job,'mesh')):window.shipCFDSettingsLabel(state,item);
      if(mode==='results'&&storage){text+=`. Actual solver writes: ${storage.write_interval_s?`every ${storage.write_interval_s} s; `:''}${storage.processor_count>1?`time folders are inside processor0 … processor${storage.processor_count-1}`:'time folders are inside the solver folder'}.`;}
      const configured=item?.solver_settings?.write_interval,actual=storage?.write_interval_s;
      if(mode==='results'&&Number.isFinite(configured)&&Number.isFinite(actual)&&Math.abs(configured-actual)>1e-10*Math.max(1,Math.abs(actual)))text+=` The saved attempt's write interval differs from the current setting (${configured} s); the saved-time choices follow the actual files.`;
      $('settings-status').textContent=text;
    }
    function syncMethod(){
      if (!methodsUI?.choice) return;
      const allowed = methodsUI.value() === "time_domain";
      if (!allowed && mode === "animation" && !animation.busy()) selectMode("mesh");
      $("animation-tab").hidden = !allowed && mode !== "animation";
    }
    function controls(){
      syncMethod();
      settings();
      // Surface tabs, colour tabs and the saved time stay usable while a surface
      // loads: a new choice replaces the request. Disabling a focused
      // control would also drop keyboard focus.
      $('run').disabled=loading||animation.busy()||bridge.demo||!$('run').value;$('time').disabled=bridge.demo;
      // Animation has its own panel; the case list above is shared.
      const animating=mode==='animation';$('surface-tabs').hidden=animating;$('surface-panel').hidden=animating;
      // While a surface loads only Cancel loading can be used in this row; the status
      // is checked without being asked.
      $('refresh').disabled=refreshing||loading||bridge.demo;
      root.querySelectorAll('[data-surface-view],#view-zoom-in,#view-zoom-out').forEach(button=>button.disabled=loading);
      const cancel=$('cancel');if(!loading&&!cancel.hidden&&cancel===document.activeElement)$('refresh').focus();cancel.hidden=!loading;cancel.disabled=!viewId;
      $('controls').setAttribute('aria-busy',String(loading||refreshing));$('status').classList.toggle('progress',loading);$('status').classList.toggle('ready',!loading&&Boolean(lastData));
      $('controls').setAttribute('aria-labelledby',`view-${mode}-tab`);root.querySelectorAll('[data-view-mode]').forEach(button=>{const selected=button.dataset.viewMode===mode;button.disabled=loading||animation.busy();button.setAttribute('aria-selected',String(selected));button.tabIndex=selected?0:-1;});
      const surfaces=[...root.querySelectorAll('[data-surface-tab]')];
      surfaces.forEach(button=>button.disabled=!fieldsFor(tabs.find(t=>t.key===button.dataset.surfaceTab)).length);
      const first=surfaces.find(button=>!button.disabled);
      surfaces.forEach(button=>{const selected=button.dataset.surfaceTab===selectedTab;button.setAttribute('aria-selected',String(selected));button.tabIndex=selected||!selectedTab&&button===first?0:-1;if(selected)$('surface-panel').setAttribute('aria-labelledby',button.id);});
      if(!chosen())$('surface-panel').removeAttribute('aria-labelledby');
      root.querySelectorAll('[data-colour-field]').forEach(button=>{const selected=button.dataset.colourField===field;button.setAttribute('aria-selected',String(selected));button.tabIndex=selected?0:-1;});
      $('time-label').textContent=quick()?'Saved iteration':'Saved time';
      $('time-control').hidden=mode!=='results';$('legend-control').hidden=mode==='mesh';$('legend-position').disabled=!lastData||$('legend').hidden;$('save-image').disabled=!lastData||loading;
    }
    // The solver of a Quick estimate saves the stress divided by the density; the saved dimensions say so.
    const named=data=>data.quick&&data.field!=='mesh'?coefficients[data.field]:(quantities[data.field]||data.field)+(data.field!=='wallShearStress'?'':(data.units||'').startsWith('m²/s²')?' · |τw|/ρ':' · |τw|');
    // The colours of the scale, from its low to its high end: a gradient, or its bands.
    const scaleStops=range=>{
      const css=rgb=>`rgb(${rgb.map(v=>Math.round(v*255)).join(',')})`,bands=lastData?.colour_scale?.bands,math=window.shipCFD3DMath;
      return bands?Array.from({length:bands},(_,i)=>[i/bands,(i+1)/bands].map(f=>[f,css(math.scaled((i+.5)/bands,[0,1],bands))])).flat():[0,1/3,2/3,1].map(f=>[f,css(math.colour(range.min===range.max ? .5 : f))]);
    };
    function legend(data,range){
      $('legend').hidden=data.values===null||!Number.isFinite(range.min)||!Number.isFinite(range.max);
      if($('legend').hidden)return;
      const number=v=>Number(v.toPrecision(6)).toString();
      $('min').textContent=number(range.min);$('mid').textContent=number((range.min+range.max)/2);$('max').textContent=number(range.max);$('quantity').textContent=named(data);$('units').textContent=(data.units||'').split(' · ')[0].replace(/^metres$/,'m');$('units').title=data.units||'';
      $('legend').dataset.position=$('legend-position').value;
      $('legend').querySelector('.colour-scale').style.background=`linear-gradient(to top, ${scaleStops(range).map(([f,rgb])=>`${rgb} ${f*100}%`).join(', ')})`;
      $('legend').setAttribute('aria-label',`${$('quantity').textContent}: ${number(range.min)} to ${number(range.max)} ${$('units').textContent}`);
    }
    // What a surface of a Quick estimate shows, and what this method does not compute.
    function quickNotes(tab){
      const plane={midPlane:'Centreplane y = 0, below the still waterline',waterplane:'Waterplane z = 0'}[tab.patch],calculated='Hull below the still waterline';
      const notes=[plane||(tab.combined?(field==='U'?'Waterplane z = 0':calculated+' and waterplane z = 0'):calculated)];
      if(lastData?.hull_shape)notes.push(tab.patch==='midPlane'||field==='U'?'the hull in grey is drawn for reference':'the hull above it, in grey, is not calculated');
      if(tab.combined||tab.patch==='waterplane')notes.push('this method calculates no waves');
      if(field==='p')notes.push('Cp excludes the hydrostatic pressure');
      const scale=lastData?.colour_scale,saved=renderer?.info?.().saved;
      if(scale&&saved&&(saved[0]<scale.range[0]||saved[1]>scale.range[1])){const number=v=>Number(v.toPrecision(3));notes.push(`the colours cover the values near the hull; the saved values reach from ${number(saved[0])} to ${number(saved[1])}`);}
      return notes;
    }
    // The part of a wide surface to open on: the hull with a quarter of its length around it.
    function placed(data){
      const tab=chosen(),box=data.hull_box;
      if(!data.quick||!box)return data;
      const [lo,hi]=box,length=hi[0]-lo[0],margin=length/4,half=lo[1]<-length*1e-9?-1:1,view={...data};
      if(tab.combined||['midPlane','waterplane'].includes(tab.patch))view.focus=[[lo[0]-margin,half<0?-margin:0,lo[2]-margin/2],[hi[0]+margin,half<0?0:margin,tab.patch==='midPlane'?hi[2]:0]];
      if(mode==='mesh')return view;
      const surfaces=(data.layers||[{data}]).map(layer=>layer.data).filter(part=>part.field===data.field);
      view.colour_scale=window.shipCFD3DMath.nearHullScale(surfaces,box);
      return view;
    }
    // A plane opens square on. The hull opens from below, where its calculated part is seen, also with the
    // mesh of the waterplane, which would hide it from above; with the flow, the ship is seen on the water.
    const opening=tab=>!quick()?'iso':tab.patch==='waterplane'?'top':tab.patch==='midPlane'?'side':mode==='results'&&tab.combined?'iso':'below';
    function explain(){
      const tab=chosen(),parts=[];
      if(!tab){$('summary').textContent=tabs.length?'Select a surface to load it. Each loaded view keeps its camera and zoom.':'No saved surface is available for this selection.';$('summary').classList.toggle('warning',false);$('summary').title='';return;}
      if(mode==='mesh')parts.push(quick()&&(tab.combined||tab.patch==='waterplane')?(tab.combined?'Saved hull mesh and':'Saved')+' mesh of the waterplane z = 0, where the calculated domain ends':tab.combined?'Saved hull mesh and waterplane mesh section at z = 0':tab.patch==='waterplane'?'Volume-mesh section at z = 0':tab.patch==='midPlane'?'Saved mesh on the centreplane y = 0':'Saved '+tab.label.toLowerCase()+' boundary mesh');
      else if(quick())parts.push(...quickNotes(tab));
      else parts.push(tab.combined?'Hull (grey) and free surface (elevation in m) at the same saved time':tab.patch==='interface'?'Free surface (α = 0.5), coloured by elevation in metres':tab.patch==='centreplane'||tab.patch==='midPlane'?'Saved flow on the centreplane y = 0, including the hull cutout':'Saved hull flow values');
      if(lastData){
        if(lastData.decimated)parts.push('reduced display; small features may change');
        else if(mode==='mesh'&&lastData.kind!=='scene')parts.push(lastData.saved_faces.toLocaleString()+' saved faces');
        if(lastData.diagnostic)parts.push('provisional snapshot');
        const info=renderer?.info?.();
        if(info?.wireframe)parts.push('saved-edge wireframe');
        if(info?.mode==='software')parts.push('software view; depth ordering is approximate');
        if($('mirror').checked)parts.push('mirrored for display only');
        // A free surface reduced without keeping each of its open edges says so.
        if([lastData,...(lastData.layers||[]).map(layer=>layer.data)].some(part=>part.edges_reduced))parts.push('the free surface\'s own edges are reduced with the rest and are approximate');
        // A polygon the checks refuse to fill is left open, with its saved outline drawn, and
        // said so. A reduced display has no outline to draw: there it is left out.
        if(info?.unfilled)parts.push(`${info.unfilled.toLocaleString()} saved polygon${info.unfilled===1?'':'s'} could not be filled safely and ${info.unfilled===1?'is':'are'} left open, with ${info.unfilled===1?'its outline':'their outlines'} drawn`);
        if(info?.omitted)parts.push(`${info.omitted.toLocaleString()} saved polygon${info.omitted===1?'':'s'} could not be filled safely and ${info.omitted===1?'is':'are'} left out of this reduced display`);
      }
      $('summary').textContent=parts.join(' · ')+'.';
      $('summary').classList.toggle('warning',Boolean(lastData?.decimated||renderer?.info?.().mode==='software'||renderer?.info?.().unfilled||renderer?.info?.().omitted));
      const reason=renderer?.info?.().unfilledReason;
      $('summary').title=lastData?`${lastData.coordinates||'Case coordinates, metres'} · saved attempt ${lastData.attempt}. Source simulation files are unchanged.${reason?` First polygon not filled: ${reason}`:''}`:'';
    }
    function display(data,saved=null){
      if(!renderer)renderer=window.createShipCFD3D($('canvas'),text=>{
        message(text);const info=renderer?.info?.();
        if(info&&lastData){legend(lastData,info);explain();}
      });
      const reflect=(data.kind==='scene'||['hull','hullSurface','interface'].includes(data.patch)||data.quick&&data.patch==='waterplane'||data.patch_type==='wall')&&window.shipCFD3DMath.mirrorEligible(data);
      // The results of a Quick estimate open as the whole ship, without the mesh lines over the colours.
      const flow=Boolean(data.quick)&&mode==='results',mirrored=reflect&&flow;
      const range=saved?.snapshot&&renderer.restore?renderer.restore(saved.snapshot):renderer.setData(data,{view:opening(chosen()),mirror:mirrored});
      lastData=data;loadedKey=currentKey();$('edges').disabled=Boolean(range.wireframe);$('edges').checked=range.wireframe||Boolean(saved?saved.edges:!flow&&!elevationView(data));renderer.edges($('edges').checked);
      $('mirror').disabled=!reflect;$('mirror').checked=Boolean(saved?saved.mirror&&reflect:mirrored);$('mirror').title=reflect?'Reflect the saved half-domain across y = 0 for display only.':'This surface does not need reflection across y = 0.';
      if(saved)$('legend-position').value=saved.legend;legend(data,range);
      // The case, time and field are shown by the controls above, so the view's own name is the
      // surface alone. The full identity stays in the tooltip and on a saved picture.
      const label=chosen()?.label||data.patch;
      $('loaded').dataset.base=`${window.shipcfdCaseName(run())} · ${label}${mode==='mesh'?' · mesh':''}${mode==='results'?` · ${at(data.time)} · ${named(data)}`:''}${data.diagnostic?' · provisional':''}`;
      $('loaded').textContent=mode==='mesh'?`${label} mesh`:label;identity();explain();retain();controls();
      message(saved?'Loaded surface reopened with its camera, zoom and display settings.':`Surface ready${catalogue?.active_solve?' · provisional snapshot from the running solve':''}. Other loaded tabs remain available.`);
    }
    function identity(){
      const full=$('loaded').dataset.base+($('mirror').checked?' · mirrored (display only)':'');
      $('loaded').dataset.full=full;$('loaded').title=lastData?`${full} · saved attempt ${lastData.attempt}`:full;
    }
    function restore(){if(loading||pendingStarts)return false;const saved=cache.get(currentKey());if(!saved)return false;display(saved.data,saved);return true;}
    const fieldKey=()=>JSON.stringify([run()?.run_id,mode,physical(chosen())]);
    // Manual activation: arrow keys move focus; Enter or Space loads (WAI-ARIA tabs pattern for slow panels).
    function arrows(event,button,list){
      if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;event.preventDefault();
      const available=[...list.querySelectorAll('button:not(:disabled)')],index=available.indexOf(button),next=event.key==='Home'?0:event.key==='End'?available.length-1:(index+(event.key==='ArrowLeft'?-1:1)+available.length)%available.length;available[next]?.focus();
    }
    function colours(list){
      const shown=mode==='results'&&list.length>1?list:[],names=JSON.stringify([shown,quick()]);$('colour-tabs').hidden=!shown.length;
      if($('colour-list').dataset.names===names)return;$('colour-list').dataset.names=names;
      $('colour-list').replaceChildren(...shown.map((name,i)=>{const button=document.createElement('button');button.type='button';button.id=`view-colour-${i}`;button.dataset.colourField=name;button.textContent=(quick()?coefficients:quantities)[name]||name;button.setAttribute('role','tab');button.setAttribute('aria-controls','view-surface-panel');button.addEventListener('click',()=>selectColour(name));button.addEventListener('keydown',event=>arrows(event,button,$('colour-list')));return button;}));
    }
    function selectFields(){
      const tab=chosen(),list=ordered(fieldsFor(tab)),saved=fieldChoices.get(fieldKey());
      // Only a colour the user chose is remembered; a fallback where it is not saved is not.
      field=list.includes(saved)?saved:['centreplane','midPlane'].includes(tab?.patch)&&list.includes('alpha.water')?'alpha.water':list[0]||'';
      $('kind').value=tab?.source.kind||'';options($('patch'),tab?[[tab.patch,tab.label]]:[],'No saved surface');
      colours(list);controls();explain();
    }
    // A surface, colour or time the user chose: show it, from memory or by loading.
    function want(){
      if(!chosen())return;
      if(loading||pendingStarts){
        queued=true;const job=context;message('Stopping the earlier request, then loading the new selection…');
        if(job&&!job.cancelled){job.cancelled=true;if(viewId)void bridge.viewCancel(viewId).catch(()=>{});}
        return;
      }
      if(!restore())void load();
    }
    function current(){return lastData&&loadedKey===currentKey()||loading&&context?.key===currentKey()&&!context.cancelled;}
    function selectSurface(key){
      if(key===selectedTab&&current())return;
      if(key!==selectedTab){retain();selectedTab=key;clear();selectFields();}
      want();
    }
    function selectColour(name){
      if(name===field&&current())return;
      if(name!==field){retain();field=name;fieldChoices.set(fieldKey(),field);clear();controls();explain();}
      want();
    }
    function afterRequest(){if(!queued)return;queued=false;if(!restore())void load();}
    function rebuild(preferredTime){
      const sources=(catalogue?.sources||[]).filter(s=>mode==='mesh'?s.kind==='mesh':!['mesh','animation'].includes(s.kind)),before=chosen();
      options($('kind'),sources.map(s=>[s.kind,s.kind]),'No saved source');
      const old=preferredTime??time(),times=[...new Set(sources.flatMap(s=>s.times.map(t=>t.time)))].sort((a,b)=>Number(a)-Number(b));
      options($('time'),times.map(t=>[t,mode==='mesh'?'Saved mesh':at(t)]),'No complete saved time');
      // Keep the chosen time while it is saved; otherwise show the latest.
      if(times.length)$('time').value=times.includes(old)?old:times.at(-1);
      const all=[];
      for(const s of sources)for(const patch of s.patches){
        // Prefer the sampled surface to the duplicate reconstructed hull fields.
        if(s.kind==='fields'&&((patch.name==='hull'&&sources.some(v=>v.kind==='surfaces'&&patchFields(v,'hullSurface').length))||(patch.name==='midPlane'&&sources.some(v=>v.kind==='surfaces'&&patchFields(v,'centreplane').length))))continue;
        if(s.kind==='surfaces'&&!patchFields(s,patch.name).length&&((patch.name==='hullSurface'&&sources.some(v=>v.kind==='fields'&&patchFields(v,'hull').length))||(patch.name==='centreplane'&&sources.some(v=>v.kind==='fields'&&patchFields(v,'midPlane').length))))continue;
        all.push({key:s.kind+':'+patch.name,source:s,patch:patch.name,label:surfaceNames[patch.name]||patch.name});
      }
      const hull=all.find(t=>['hull','hullSurface'].includes(t.patch)),water=all.find(t=>t.patch===(mode==='mesh'||quick()?'waterplane':'interface'));
      if(hull&&water)all.push({key:'combined',source:hull.source,water:water.source,patch:'combined',combined:true,hullPatch:hull.patch,waterPatch:water.patch,label:mode==='mesh'||quick()?'Hull + waterplane':'Hull + free surface'});
      const rank=t=>t.label==='Hull'?0:t.label==='Centreplane'?1:t.patch==='interface'||t.patch==='waterplane'?2:t.combined?3:4;
      tabs=all.sort((a,b)=>rank(a)-rank(b)||a.label.localeCompare(b.label));
      // Keep the selected surface when it is still available at this time, also
      // if it is now read from another source; otherwise select nothing.
      if(!tabs.some(t=>t.key===selectedTab&&fieldsFor(t).length))selectedTab=(before&&tabs.find(t=>physical(t)===physical(before)&&fieldsFor(t).length))?.key||'';
      const tabNames=JSON.stringify(tabs.map(tab=>[tab.key,tab.label]));
      if($('surface-tabs').dataset.names!==tabNames){$('surface-tabs').dataset.names=tabNames;$('surface-tabs').replaceChildren(...tabs.map((tab,i)=>{const button=document.createElement('button');button.type='button';button.id=`view-surface-${i}`;button.dataset.surfaceTab=tab.key;button.textContent=tab.label;button.setAttribute('role','tab');button.setAttribute('aria-controls','view-surface-panel');button.addEventListener('click',()=>selectSurface(tab.key));button.addEventListener('keydown',event=>arrows(event,button,$('surface-tabs')));return button;}));}
      selectFields();if(lastData&&loadedKey!==currentKey()){retain();clear();}if(!lastData)restore();controls();
    }
    function caseOptions(id){
      const page='view-'+mode,listed=window.shipCFDListed(state,page);
      options($('run'),listed.map(r=>[r.run_id,window.shipcfdCaseName(r)]),{mesh:'No saved mesh',results:'No saved flow results',animation:'No saved animation'}[mode]);
      if(id&&listed.some(r=>r.run_id===id))$('run').value=id;
      const note=listed.length?window.shipCFDListNote(state,page):'';$('list-note').textContent=note;$('list-note').hidden=!note;
    }
    async function refresh(manual=false){
      if(loading||refreshing||bridge.demo)return;stale=false;const id=$('run').value,serial=epoch;if(!id){catalogue=null;rebuild();message(window.shipCFDListEmpty(state,'view-'+mode));return;}
      refreshing=true;controls();if(!lastData)message('Checking saved surfaces…');
      try{const data=await bridge.viewCatalogue(id);if(serial!==epoch||id!==$('run').value)return;if(data.run_id&&data.run_id!==id)throw Error('Returned surfaces belong to a different case.');catalogue=data;rebuild();if(mode==='animation'){animation.update();return;}
        if(manual&&!lastData&&chosen()){want();return;}
        const detail=mode==='mesh'?catalogue.notices:catalogue.detail;
        if(!lastData)message((detail?detail+' ':'')+(chosen()?`Select ${chosen().label} to load it${mode==='results'?` at ${at(time())}`:''}.`:tabs.length?'Select a surface to load it.':mode==='mesh'?'No mesh of this case can be shown.':''));}
      catch(error){if(serial===epoch)message('Saved surfaces could not be refreshed: '+error.message+' Previously loaded tabs are kept.');}
      finally{refreshing=false;controls();if(serial!==epoch&&visible)void refresh();}
    }
    function ensure(job,allowCancelled=false){if(!job||job!==context||job.serial!==epoch||job.key!==currentKey()||(!allowCancelled&&job.cancelled)||!runs.some(r=>r.run_id===job.run.run_id&&r.input_sha256===job.run.input_sha256))throw Error('The surface selection changed or was cancelled. Saved simulation files are unchanged.');}
    function finish(job){
      ensure(job);let picture=job.parts[0];if(job.combined){const [hull,water]=job.parts;picture={...hull,kind:'scene',scene_mesh:job.mesh,patch:'combined',...(job.mesh?{field:'mesh',values:null,units:'metres'}:hull.quick?{field:water.field,values:water.values,units:water.units,hull_coloured:hull.field===water.field}:{field:'z',values:water.values,units:'metres · wave elevation z'}),water_opaque:Boolean(hull.quick),layers:[{role:'hull',data:hull},{role:'water',data:water}],decimated:job.parts.some(p=>p.decimated),saved_faces:job.parts.reduce((n,p)=>n+p.saved_faces,0)};}
      loading=false;context=null;viewId=null;if(!visible)unseen=true;display(placed(picture));afterRequest();
      // Saved surfaces that changed while this loaded are listed once it is shown.
      if(stale&&visible)void refresh();
    }
    async function next(){
      const job=context;ensure(job);
      while(job.requests.length){
        job.active=job.requests.shift();
        const retained=[...cache.values()].flatMap(entry=>entry.data.layers?entry.data.layers.map(layer=>layer.data):[entry.data]).find(data=>Object.entries(job.active).every(([key,value])=>data[key]===value));
        if(retained){job.parts.push(retained);continue;}
        // An invalidated selection can lose its context before start returns.
        // Keep the returned ID local until identity is checked, then cancel a
        // stale conversion before allowing another request into the same slot.
        pendingStarts++;controls();
        try{
          let reply;
          // A replaced request is cancelled first; its display process may need a moment to stop.
          for(let attempt=0;;attempt++){
            try{reply=await bridge.viewStart(job.active);break;}
            catch(error){if(error.httpStatus!==409||!/already loading/.test(error.message)||attempt>=40)throw error;await new Promise(resolve=>setTimeout(resolve,500));ensure(job);}
          }
          const startedId=reply.view_id;
          try{ensure(job);}catch(error){await bridge.viewCancel(startedId);throw error;}
          viewId=startedId;controls();poll=setTimeout(status,100);return;
        }finally{pendingStarts--;controls();if(!pendingStarts&&!loading)afterRequest();}
      }
      finish(job);
    }
    function loadingMessage(job,detail){
      job.detail=detail;
      const checked=job.manual?` Status checked at ${new Date().toLocaleTimeString()}; ${Math.floor((Date.now()-job.started)/1000)} s elapsed.`:'';
      message(detail+checked);job.manual=false;
    }
    async function status(){
      const job=context;if(!job||job.polling||!viewId)return;job.polling=true;
      try{
        ensure(job,true);const reply=await bridge.viewStatus(viewId);ensure(job,true);
        if(reply.status==='loading'){loadingMessage(job,reply.detail);poll=setTimeout(status,800);return;}
        if(reply.status!=='ready'||job.cancelled)throw Error(job.cancelled?'Display loading cancelled.':reply.detail);
        job.downloading=true;loadingMessage(job,'Surface generated. Transferring the saved display data…');
        const data=await bridge.viewData(viewId);ensure(job);
        if(Object.entries(job.active).some(([key,value])=>data[key]!==value))throw Error('Returned surface does not match the selected case, time and attempt.');
        job.parts.push(data);job.failures=0;if(job.requests.length){await next();return;}
        finish(job);
      }catch(error){
        if(job!==context)return;
        if(error.transient){
          if(++job.failures<=3){message('Surface generation is still being checked. Retaining the request and retrying its status; the solver is unaffected.');poll=setTimeout(status,1500);}
          else{message('Loading status is temporarily unavailable; it is checked again every few seconds. This request is retained and no duplicate conversion was started. Cancel loading ends it.');poll=setTimeout(status,5000);}
          return;
        }
        loading=false;context=null;viewId=null;if(!visible)unseen=true;controls();(job.cancelled?message:failed)(error.message+' Previously loaded tabs are retained.');afterRequest();
      }finally{job.polling=false;job.downloading=false;}
    }
    function checkLoading(){
      const job=context;if(!loading||!job){void refresh(true);return;}
      job.manual=true;job.failures=0;
      if(!viewId){message('The surface request is being submitted. Its status will appear when the request is accepted.');return;}
      if(job.polling){
        if(job.downloading)loadingMessage(job,'Surface generated. Display data are still transferring; the existing request is active.');
        else message('Checking loading status… The existing status request is still in progress.');
        return;
      }
      clearTimeout(poll);message('Checking loading status…');void status();
    }
    async function load(){
      const tab=chosen(),item=run();if(loading||pendingStarts||bridge.demo||!item||!tab||!fieldsFor(tab).length)return;if(restore())return;
      retain();clear();loading=true;controls();message('Preparing the selected saved surface. You can cancel loading without stopping the solve.');
      const base={run_id:item.run_id,input_sha256:item.input_sha256,time:mode==='mesh'?'0':time()};
      const request=(source,patch,field)=>({...base,attempt:source.attempt,kind:source.kind,patch,field});
      const hullFields=tab.combined?(sourceTime(tab.source)?.patch_fields?.[tab.hullPatch]||sourceTime(tab.source)?.fields||[]):[];
      const requests=tab.combined?[request(tab.source,tab.hullPatch,mode==='mesh'?'mesh':hullFields.includes('p')?'p':hullFields[0]),request(tab.water,tab.waterPatch,mode==='mesh'?'mesh':quick()?field:'z')]:[request(tab.source,tab.patch,field)];
      context={serial:epoch,key:currentKey(),run:item,combined:tab.combined,mesh:mode==='mesh',requests,parts:[],failures:0,cancelled:false,started:Date.now(),manual:false};
      const job=context;
      try{await next();}catch(error){if(job!==context)return;loading=false;context=null;viewId=null;if(!visible)unseen=true;controls();(job.cancelled?message:failed)(error.message);afterRequest();}
    }
    $('refresh').addEventListener('click',checkLoading);
    $('cancel').addEventListener('click',async()=>{if(!context||!viewId)return;queued=false;context.cancelled=true;try{await bridge.viewCancel(viewId);message('Display cancellation requested. Solver files and retained tabs are unchanged.');}catch(error){message(error.message);}finally{controls();}});
    function selectMode(next){
      if(loading||animation.busy()||next===mode||next==='animation'&&methodsUI?.choice&&$('animation-tab').hidden)return;
      // Each mode keeps its surface and saved time. Returning reopens that view
      // if it is still kept; a time no longer saved falls back to the latest.
      if(mode==='animation')animation.hide();
      else{lastViews.set(mode,{key:selectedTab,surface:physical(chosen()),time:time()});retain();clear();}
      mode=next;selectedTab='';
      // Each mode lists the cases with saved data for it. A case that this mode cannot show gives way
      // to the first that it can.
      const before=$('run').value||parked?.id||'';caseOptions(before);const now=$('run').value;
      if(now&&before!==now){parked=null;changed();if(mode==='animation'){animation.show();controls();}return;}
      if(!now){if(before)parked??={id:before,catalogue};catalogue=null;}
      else if(parked){catalogue=parked.catalogue;parked=null;if(!catalogue)void refresh();}
      if(mode==='animation'){rebuild();animation.show();controls();return;}
      const view=lastViews.get(mode);rebuild(view?.time);
      const previous=view?.surface&&(tabs.find(t=>t.key===view.key)||tabs.find(t=>physical(t)===view.surface&&fieldsFor(t).length));
      if(previous){selectedTab=previous.key;selectFields();if(!restore()){selectedTab='';selectFields();}}
      if(!lastData)message(!now?window.shipCFDListEmpty(state,'view-'+mode):tabs.length?'Select a surface to load it.':mode==='mesh'?catalogue?.notices||'No mesh of this case can be shown.':catalogue?.detail||'No complete saved flow results were found for this case.');
    }
    root.querySelectorAll('[data-view-mode]').forEach(button=>{button.addEventListener('click',()=>selectMode(button.dataset.viewMode));button.addEventListener('keydown',event=>{if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;event.preventDefault();const order=['mesh','results','animation'].filter(key=>!$(key+'-tab').hidden),at=order.indexOf(mode);selectMode(event.key==='Home'?order[0]:event.key==='End'?order.at(-1):order[(at+(event.key==='ArrowRight'?1:order.length-1))%order.length]);$(`${mode}-tab`).focus();});});
    function changed(){parked=null;invalidate();animation.reset();catalogue=null;selectedTab='';lastViews.clear();rebuild();void refresh();}
    $('run').addEventListener('change',changed);
    $('time').addEventListener('change',()=>{retain();clear();rebuild();if(lastData)return;if(chosen())want();else message(`${run()?.method==='quick_estimate'?'':'Time '}${at(time())} selected. Select a surface to load it.`);});
    $('legend-position').addEventListener('change',()=>{$('legend').dataset.position=$('legend-position').value;});
    $('edges').addEventListener('change',()=>renderer?.edges($('edges').checked));
    $('mirror').addEventListener('change',()=>{if(!lastData||$('mirror').disabled)return;try{const range=renderer.mirror($('mirror').checked);legend(lastData,range);identity();explain();}catch(error){$('mirror').checked=!$('mirror').checked;message(error.message);}});
    root.querySelectorAll('[data-surface-view]').forEach(button=>button.addEventListener('click',()=>renderer?.reset(button.dataset.surfaceView)));
    $('zoom-in').addEventListener('click',()=>renderer?.zoom(1.25));$('zoom-out').addEventListener('click',()=>renderer?.zoom(.8));
    $('save-image').addEventListener('click',async()=>{
      if(!lastData||!renderer||loading)return;
      try{
        const imageKey=loadedKey,stops=scaleStops(renderer.info()),image=new Image();
        image.src=renderer.picture($('legend').hidden?'':$('legend-position').value);await image.decode();
        if(imageKey!==loadedKey||!lastData)throw Error('The selected surface changed. Save the picture again.');
        const out=document.createElement('canvas');out.width=image.width;const ctx=out.getContext('2d');ctx.font='13px sans-serif';
        // Lines end at a space, or within a word that is wider than the picture.
        const wrap=text=>{const lines=[];let line='';for(const char of text){if(line&&ctx.measureText(line+char).width>out.width-36){const space=char===' '?line.length:line.lastIndexOf(' ');lines.push(space>0?line.slice(0,space):line);line=space>0?line.slice(space+1):'';}if(line||char!==' ')line+=char;}if(line)lines.push(line);return lines;};
        const captions=wrap($('loaded').dataset.full),notes=wrap(lastData.diagnostic?'Provisional saved snapshot · convergence and accuracy are not established.':'Saved surface display · see the run record for verification and limits.');
        // What the page says beside a view of a Quick estimate goes with its picture: no waves are
        // calculated, and the saved values may reach beyond the colours.
        if(lastData.quick&&mode==='results')notes.unshift(...wrap($('summary').textContent));
        const head=43+17*captions.length,foot=24+17*notes.length;
        out.height=image.height+head+foot;ctx.fillStyle='#fff';ctx.fillRect(0,0,out.width,out.height);ctx.drawImage(image,0,head);
        ctx.fillStyle='#182b40';ctx.font='bold 16px sans-serif';ctx.fillText('OpenNAOE · Hull Resistance CFD',18,23);ctx.font='13px sans-serif';captions.forEach((line,i)=>ctx.fillText(line,18,45+i*17));
        if(!$('legend').hidden){
          const position=$('legend-position').value,x=position.endsWith('left')?18:out.width-210,y=head+(position.startsWith('bottom')?Math.max(18,image.height-180):18),gradient=ctx.createLinearGradient(x,y+125,x,y);
          for(const [f,rgb] of stops)gradient.addColorStop(f,rgb);
          ctx.fillStyle=gradient;ctx.fillRect(x,y,16,125);
          // Keep the surface visible behind the legend; only the text has a
          // thin light outline for contrast over both dark and light colours.
          ctx.save();ctx.fillStyle='#182b40';ctx.strokeStyle='rgba(255,255,255,.85)';ctx.lineWidth=3;ctx.lineJoin='round';ctx.font='12px sans-serif';
          const label=(text,left,top)=>{ctx.strokeText(text,left,top);ctx.fillText(text,left,top);};
          label($('max').textContent,x+24,y+10);label($('mid').textContent,x+24,y+66);label($('min').textContent,x+24,y+125);let caption='',row=0;for(const word of [$('quantity').textContent,$('units').textContent].filter(Boolean).join(' · ').split(' ')){if(caption&&ctx.measureText(caption+' '+word).width>out.width-x-8){label(caption,x,y+148+15*row++);caption=word;}else caption+=(caption?' ':'')+word;}label(caption,x,y+148+15*row);ctx.restore();
        }
        ctx.fillStyle='#182b40';ctx.font='13px sans-serif';notes.forEach((line,i)=>ctx.fillText(line,18,head+image.height+22+i*17));
        const link=document.createElement('a');link.download=(`${window.shipcfdCaseName(run())}-${chosen()?.label}-${mode==='mesh'?'mesh':run()?.method==='quick_estimate'?'iteration-'+time():time()+'s'}-${lastData.field}`).replace(/[^a-zA-Z0-9._-]+/g,'_')+'.png';link.href=out.toDataURL('image/png');document.body.append(link);link.click();link.remove();message('Picture saved with its case, surface, time and colour scale.');
      }catch(error){message('Picture could not be saved: '+error.message);}
    });
    rebuild();if(bridge.demo)message('Offline preview. The installed application displays saved meshes and flow fields.');
    return {
      syncMethod,
      update:next=>{
        const shown=$('run').value,old=shown||parked?.id||'',follow=window.shipCFDFollowCurrent(state,next,old),previous=runs.find(r=>r.run_id===old);
        const attempts=jobs=>{const job=(jobs||[]).find(j=>j.job_id===old);return JSON.stringify([job?.stage_details?.mesh?.attempt,job?.stage_details?.solve?.attempt,job?.mesh_attempts]);};
        const attemptChanged=attempts(state.jobs)!==attempts(next.jobs);
        state=next;runs=state.retained_runs||state.runs||[];caseOptions(follow);
        const now=$('run').value,replaced=attemptChanged||Boolean(now&&now!==old)||Boolean(now&&previous&&previous.input_sha256!==run()?.input_sha256);
        if(replaced||shown!==now){
          const kept=catalogue;invalidate();animation.reset();catalogue=null;selectedTab='';
          if(replaced)lastViews.clear();
          parked=now||!old?null:{id:old,catalogue:replaced?null:parked?.catalogue||kept};
          rebuild();
        }
        const job=(state.jobs||[]).find(j=>j.job_id===now),active=['running','stop_requested'].includes(job?.status);
        const signature=JSON.stringify([now,job?.phase,job?.status,job?.outcome,job?.mesh_attempts,job?.stage_details?.solve?.attempt,active?Math.floor(Date.now()/15000):0]);
        if(signature!==jobSignature&&!loading){jobSignature=signature;if(visible)void refresh();else stale=true;}
        controls();
      },
      // Returning to Visualization from Build mesh or Solve follows the case selected there, except
      // while a surface loads or after one loaded or failed while the panel was hidden: that view
      // is kept for the reader to see. Leaving Visualization never cancels a load.
      select:(id,kind,follow=false)=>{if(follow&&(loading||pendingStarts||unseen))return false;if(loading){message('Cancel loading before selecting another case.');return false;}if(animation.busy()){message('Cancel loading the animation before selecting another case.');return false;}const before=$('run').value;if(kind){if(mode==='animation')animation.hide();mode=kind==='mesh'?'mesh':'results';selectedTab='';}const target=window.shipCFDCurrentCase(state,id)||id;caseOptions(target);const now=$('run').value;if(before!==now){invalidate();animation.reset();catalogue=null;selectedTab='';lastViews.clear();}parked=now||!target?null:parked?.id===target?parked:{id:target,catalogue:null};rebuild();controls();return true;},
      open:()=>{visible=true;unseen=false;if(!catalogue||stale)void refresh();renderer?.draw();if(mode==='animation')animation.show();},hide:()=>{visible=false;retain();if(mode==='animation')animation.hide();},close:()=>{clearTimeout(poll);cache.clear();renderer?.close();animation.close();}
    };
  };
})();

// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
(() => {
  "use strict";
  // "OpenNAOE" in the bottom-right corner of every picture the tool draws: the
  // plots, the hull and condition views and the domain sections. Drawn in the canvas, so a
  // copied or saved picture keeps it. The 3D view of Visualization carries it as an overlay
  // and its saved picture in its heading.
  window.shipCFDMark=(ctx,width,height)=>{ctx.save();ctx.font="600 10px system-ui";ctx.textAlign="right";ctx.textBaseline="alphabetic";ctx.globalAlpha=.65;ctx.fillStyle=getComputedStyle(ctx.canvas).color||"#5d6d7e";ctx.fillText("OpenNAOE",width-6,height-5);ctx.restore();};
  function intervalRange(data, excluded=new Set(), logarithmic=false) {
    if(!data?.window?.every(Number.isFinite)||!(data.window[1]>data.window[0]))return null;
    const [start,end]=data.window,ys=[],valid=y=>Number.isFinite(y)&&(!logarithmic||y>0),ty=y=>logarithmic?Math.log10(y):y,uy=y=>logarithmic?10**y:y;
    for(const line of data.lines.filter(line=>!excluded.has(line.name))){
      line.values.forEach((value,i)=>{if(data.xs[i]>=start&&data.xs[i]<=end&&valid(value))ys.push(ty(value));});
      for(const edge of [start,end])for(let i=1;i<data.xs.length;i++)if(data.xs[i-1]<=edge&&data.xs[i]>=edge&&data.xs[i]>data.xs[i-1]&&valid(line.values[i-1])&&valid(line.values[i])){const ratio=(edge-data.xs[i-1])/(data.xs[i]-data.xs[i-1]);ys.push(ty(line.values[i-1])+ratio*(ty(line.values[i])-ty(line.values[i-1])));break;}
    }
    if(!ys.length)return null;
    let low=Math.min(...ys),high=Math.max(...ys);const pad=(high-low)*.08||Math.abs(low)*.05||.5;low-=pad;high+=pad;
    return [start,end,uy(low),uy(high)];
  }
  window.shipCFDPlotMath={intervalRange};
  window.shipCFDPlotCount=0;
  window.createShipCFDPlot = (canvas, {logarithmic=false,focusWindow=false}={}) => {
    let data=null, key=null, fixed=null, box=null, range=null, drag=null, scale=logarithmic?"log":"linear",mode="all",autoPending=true;
    const frame=document.createElement("div");frame.className="plot-frame";canvas.before(frame);frame.append(canvas);
    const hidden=new Set(), controls=document.createElement("div");controls.className="plot-controls";
    // one line to read a sample, one for the pointer, and the axes always in view: a
    // changed limit, scale or legend position is applied at once, so there is no Apply button.
    const plotId=++window.shipCFDPlotCount;
    const choice=(name,label,options)=>`<div class="choice-field plot-choice" role="radiogroup" aria-label="${label}"><span class="choice-label">${label}</span><span class="choice-options">${options.map(([value,text],i)=>`<label class="choice"><input type="radio" name="plot-${name}-${plotId}" value="${value}"${i?"":" checked"}>${text}</label>`).join("")}</span></div>`;
    controls.innerHTML=`<p class="plot-readout" data-readout aria-live="off">Move over the plot to read a sample.</p><p class="hint plot-help" data-help></p><div class="plot-adjust"><div class="plot-adjust-head"><h4>Adjust axes and scale</h4><em data-state class="plot-state" role="status" aria-live="polite" aria-atomic="true"></em></div><div class="plot-axes"><label>X minimum <input data-bound="0" type="number" step="any"></label><label>X maximum <input data-bound="1" type="number" step="any"></label><label>Y minimum <input data-bound="2" type="number" step="any"></label><label>Y maximum <input data-bound="3" type="number" step="any"></label></div><div class="plot-choices" data-scale>${choice("scale","Y scale",[["linear","Linear"],["log","Logarithmic"]])}</div><div class="plot-choices" data-legend-position>${choice("legend","Legend position",[["top-right","Top right"],["top-left","Top left"],["bottom-right","Bottom right"],["bottom-left","Bottom left"]])}</div><div class="plot-actions"><button type="button" data-reset>Reset / follow data</button><button type="button" data-window hidden>Analysis interval</button><button type="button" data-fit-y>Fit Y to visible range</button></div><p class="hint" data-error role="status"></p></div>`;
    canvas.after(controls);canvas.tabIndex=0;canvas.style.touchAction="none";
    const series=document.createElement("div");series.className="plot-series plot-legend";series.setAttribute("role","group");series.setAttribute("aria-label","Plot legend");frame.append(series);
    canvas.dataset.plotInstructions=". Drag to zoom, Shift-drag to pan, plus or minus to zoom, Home to reset.";
    canvas.setAttribute("aria-label",canvas.getAttribute("aria-label")+canvas.dataset.plotInstructions);
    const bounds=[...controls.querySelectorAll("[data-bound]")],state=controls.querySelector("[data-state]"),error=controls.querySelector("[data-error]");
    // A group of radio buttons read and set as one value, as the selects they replace were.
    const group=box=>({get value(){return box.querySelector("input:checked")?.value||"";},set value(v){box.querySelectorAll("input").forEach(input=>input.checked=input.value===v);},addEventListener:(name,handler)=>box.addEventListener(name,handler)});
    const scaleInput=group(controls.querySelector("[data-scale]")),legendInput=group(controls.querySelector("[data-legend-position]")),help=controls.querySelector("[data-help]"),readout=controls.querySelector("[data-readout]");
    scaleInput.value=scale;
    const ty=y=>scale==="log"?Math.log10(y):y, uy=y=>scale==="log"?10**y:y;
    const validY=y=>Number.isFinite(y)&&(scale!=="log"||y>0);
    const label=v=>v===0?"0":Math.abs(v)>=1e5||Math.abs(v)<1e-3?v.toExponential(2):Number(v.toPrecision(6)).toString();
    function legendEntries(){
      const names=data.lines.map(line=>line.name),signature=names.join("|");
      if(series.dataset.key===signature)return;
      series.dataset.key=signature;series.replaceChildren();if(names.length===1)hidden.clear();
      const symbols={C_T:["C","T","total"],C_P:["C","P","pressure"],C_Fv:["C","Fv","wall shear"],"Full-hull Fx":["F","x","full hull"],p_rgh:["p","rgh",""],omega:["ω","",""]};
      names.forEach((name,i)=>{
        const entry=document.createElement(names.length>1?"button":"span");entry.className="plot-legend-entry";entry.dataset.series=name;
        const sample=document.createElementNS("http://www.w3.org/2000/svg","svg");sample.setAttribute("viewBox","0 0 34 12");sample.setAttribute("aria-hidden","true");
        const line=document.createElementNS(sample.namespaceURI,"line");line.setAttribute("x1","1");line.setAttribute("y1","6");line.setAttribute("x2","33");line.setAttribute("y2","6");line.setAttribute("stroke-width","2");if(i===1)line.setAttribute("stroke-dasharray","7 3");if(i===2)line.setAttribute("stroke-dasharray","2 3");sample.append(line);
        const symbol=document.createElement("span"),parts=symbols[name];symbol.className="series-name";
        if(parts){symbol.append(document.createTextNode(parts[0]));if(parts[1]){const sub=document.createElement("sub");sub.textContent=parts[1];symbol.append(sub);}if(parts[2])symbol.append(document.createTextNode(" · "+parts[2]));}else symbol.textContent=name;
        entry.append(sample,symbol);
        if(names.length>1){entry.type="button";entry.title="Show or hide "+name;entry.addEventListener("click",()=>{if(hidden.has(name))hidden.delete(name);else hidden.add(name);draw();});}
        series.append(entry);
      });
      series.hidden=!names.length;
      help.textContent="Drag or Ctrl + scroll to zoom · Shift-drag to pan"+(names.length>1?" · click a legend entry to show or hide its curve":"");
    }
    // The state is a polite status: its text is replaced only when its words change,
    // so a redraw for a new sample or a moving pointer is not announced.
    function sync(extra=""){
      const text=(mode==="interval"?`${data.windowLabel||"Analysis interval"}: ${label(data.window[0])}–${label(data.window[1])} ${data.xUnit||"s"}${data.windowIsDisplayOnly?" · display only":""}`:mode==="fit"?"Y axis fitted to the visible range":fixed?"User-defined range shown":data?.window?"Full history · including startup":"Following available data")+extra;
      if(state.textContent!==text)state.textContent=text;
      if(range&&!bounds.some(input=>input===document.activeElement)){
        // Four digits of the visible span: enough to repeat the view, without a dozen decimals.
        const digits=(a,b)=>Math.min(12,Math.max(0,3-Math.floor(Math.log10(Math.abs(b-a)||1))));
        const shownLimits=[digits(range[0],range[1]),digits(range[0],range[1]),digits(range[2],range[3]),digits(range[2],range[3])];
        bounds.forEach((input,i)=>input.value=String(Number(range[i].toFixed(shownLimits[i]))));
      }
    }
    function ticks(lo,hi){
      const nice=window.shipCFDChartTicks(lo,hi);return nice.values.filter(v=>v>=lo-1e-12&&v<=hi+1e-12);
    }
    function draw(){
      const width=canvas.clientWidth,height=canvas.clientHeight;if(width<10||height<10)return;
      const dpr=devicePixelRatio||1;canvas.width=Math.round(width*dpr);canvas.height=Math.round(height*dpr);
      const ctx=canvas.getContext("2d");ctx.setTransform(dpr,0,0,dpr,0,0);ctx.clearRect(0,0,width,height);
      const dark=window.shipCFDDark?window.shipCFDDark():matchMedia("(prefers-color-scheme: dark)").matches,ink=getComputedStyle(canvas).color;
      const palette=dark?["#9ac8fc","#efb989","#80cdbb"]:["#0a58a8","#9c4b0b","#167366"];
      [...series.children].forEach((entry,i)=>{entry.querySelector("line").setAttribute("stroke",palette[i%palette.length]);const show=!hidden.has(entry.dataset.series);entry.dataset.hidden=String(!show);if(entry.tagName==="BUTTON")entry.setAttribute("aria-pressed",String(show));});
      ctx.fillStyle=ink;ctx.font="11px system-ui";box={left:76,right:width-18,top:18,bottom:height-44};
      const corner=legendInput.value;series.style.left=corner.endsWith("left")?(box.left+9)+"px":"auto";series.style.right=corner.endsWith("right")?(width-box.right+9)+"px":"auto";series.style.top=(corner.startsWith("bottom")?Math.max(box.top+8,box.bottom-series.offsetHeight-8):box.top+8)+"px";
      const lines=(data?.lines||[]).filter(line=>!hidden.has(line.name)),xs=data?.xs||[];
      let x0=Infinity,x1=-Infinity,y0=Infinity,y1=-Infinity,zeros=false;
      lines.forEach(line=>line.values.forEach((y,i)=>{if(scale==="log"&&y===0)zeros=true;if(Number.isFinite(xs[i])&&validY(y)){x0=Math.min(x0,xs[i]);x1=Math.max(x1,xs[i]);y0=Math.min(y0,ty(y));y1=Math.max(y1,ty(y));}}));
      if(!Number.isFinite(x0)||!Number.isFinite(y0)){range=null;ctx.fillText(lines.length?"Waiting for plottable samples":"Select a series to display",20,35);if(zeros)ctx.fillText("Zero residuals are omitted on a logarithmic axis.",20,58);sync();return;}
      if(x0===x1){x0-=.01;x1+=.01;}
      const pad=(y1-y0)*.08||.5;y0-=pad;y1+=pad;
      if(mode==="interval")fixed=intervalRange(data,hidden,scale==="log");
      if(!fixed){const x=window.shipCFDChartTicks(x0,x1,width<450?2:4);x0=x.min;x1=x.max;if(scale!=="log"){const y=window.shipCFDChartTicks(y0,y1);y0=y.min;y1=y.max;}range=[x0,x1,uy(y0),uy(y1)];}
      else range=[...fixed];
      [x0,x1]=range;y0=ty(range[2]);y1=ty(range[3]);
      const px=x=>box.left+(x-x0)/(x1-x0)*(box.right-box.left),py=y=>box.bottom-(ty(y)-y0)/(y1-y0)*(box.bottom-box.top);
      if(data.window?.every(Number.isFinite)){const a=Math.max(box.left,px(data.window[0])),b=Math.min(box.right,px(data.window[1]));if(b>a){ctx.fillStyle=dark?"#26394d":"#edf2f8";ctx.fillRect(a,box.top,b-a,box.bottom-box.top);}}
      const yTicks=scale==="log"?Array.from({length:Math.min(100,Math.max(0,Math.floor(y1)-Math.ceil(y0)+1))},(_,i)=>10**(Math.ceil(y0)+i)):ticks(range[2],range[3]);
      if(!yTicks.length)yTicks.push(range[2],range[3]);
      yTicks.forEach(y=>{ctx.strokeStyle=dark?"#34465c":"#dce3eb";ctx.beginPath();ctx.moveTo(box.left,py(y));ctx.lineTo(box.right,py(y));ctx.stroke();ctx.fillStyle=ink;ctx.textAlign="right";ctx.fillText(label(y),box.left-7,py(y)+4);});
      const xt=ticks(x0,x1);xt.forEach(x=>{ctx.fillStyle=ink;ctx.textAlign="center";ctx.fillText(label(x),px(x),box.bottom+18);});
      ctx.save();ctx.beginPath();ctx.rect(box.left,box.top,box.right-box.left,box.bottom-box.top);ctx.clip();
      lines.forEach(line=>{const k=data.lines.indexOf(line);ctx.strokeStyle=palette[k%palette.length];ctx.lineWidth=1.7;ctx.setLineDash(k===1?[7,3]:k===2?[2,3]:[]);ctx.beginPath();let started=false;
        line.values.forEach((value,i)=>{if(!validY(value)||!Number.isFinite(xs[i])){started=false;return;}const x=px(xs[i]),y=py(value);if(started)ctx.lineTo(x,y);else ctx.moveTo(x,y);started=true;});ctx.stroke();ctx.setLineDash([]);
        if(line.showPoints||xs.length<20)line.values.forEach((value,i)=>{if(validY(value)&&Number.isFinite(xs[i])){ctx.fillStyle=palette[k%palette.length];ctx.beginPath();ctx.arc(px(xs[i]),py(value),2.5,0,2*Math.PI);ctx.fill();}});
      });ctx.restore();
      ctx.fillStyle=ink;ctx.textAlign="center";ctx.fillText(data.xLabel,(box.left+box.right)/2,height-5);
      ctx.save();ctx.translate(13,(box.top+box.bottom)/2);ctx.rotate(-Math.PI/2);ctx.fillText(data.yLabel+(scale==="log"?" · log scale":""),0,0);ctx.restore();
      window.shipCFDMark(ctx,width,height);
      if(drag&&!drag.pan){ctx.strokeStyle="#0b61b9";ctx.setLineDash([4,3]);ctx.strokeRect(drag.start[0],drag.start[1],drag.end[0]-drag.start[0],drag.end[1]-drag.start[1]);ctx.setLineDash([]);}
      let extra=zeros&&!error.textContent?" · zero values omitted on log axis":"";
      if(mode==="interval"&&Math.max(Math.abs(uy(y0)),Math.abs(uy(y1)))>0){let peak=0;lines.forEach(line=>line.values.forEach((v,i)=>{if(Number.isFinite(v)&&(xs[i]<data.window[0]||xs[i]>data.window[1]))peak=Math.max(peak,Math.abs(v));}));if(peak>8*Math.max(Math.abs(range[2]),Math.abs(range[3])))extra+=" · larger startup/extreme values are visible in Full history";}
      sync(extra);
    }
    function setRange(next,nextMode="custom"){if(next.every(Number.isFinite)&&Number.isFinite(next[1]-next[0])&&Number.isFinite(next[3]-next[2])&&next[0]<next[1]&&next[2]<next[3]&&(scale!=="log"||next[2]>0)){autoPending=false;fixed=next;mode=nextMode;error.textContent="";draw();return true;}return false;}
    function zoom(factor,cx=.5,cy=.5){if(!range)return;const [a,b,c,d]=range,y0=ty(c),y1=ty(d),x=a+cx*(b-a),y=y0+cy*(y1-y0);setRange([x-(x-a)*factor,x+(b-x)*factor,uy(y-(y-y0)*factor),uy(y+(y1-y)*factor)]);}
    function reset(){autoPending=false;fixed=null;mode="all";drag=null;error.textContent="";draw();}
    controls.querySelector("[data-reset]").addEventListener("click",reset);
    controls.querySelector("[data-fit-y]").addEventListener("click",()=>{if(!range)return;const next=intervalRange({...data,window:range.slice(0,2)},hidden,scale==="log");if(next)setRange(next,"fit");else error.textContent="No visible samples in this interval.";});
    controls.querySelector("[data-window]").addEventListener("click",()=>{const next=intervalRange(data,hidden,scale==="log");if(next)setRange(next,"interval");});

    // A limit takes effect when its field is left or Enter is pressed; a set that cannot be
    // drawn is said, and the plot keeps the limits it has.
    bounds.forEach(input=>input.addEventListener("change",()=>{const next=bounds.map(field=>field.value.trim()===""?NaN:Number(field.value));if(!setRange(next))error.textContent="Enter finite minimum and maximum values with minimum below maximum. Logarithmic Y limits must both be positive.";}));
    scaleInput.addEventListener("change",()=>{autoPending=false;scale=scaleInput.value;fixed=null;if(mode!=="interval")mode="all";error.textContent="";draw();});
    legendInput.addEventListener("change",draw);
    function position(event){const rect=canvas.getBoundingClientRect();return [Math.max(box.left,Math.min(box.right,event.clientX-rect.left)),Math.max(box.top,Math.min(box.bottom,event.clientY-rect.top))];}
    canvas.addEventListener("pointerdown",event=>{if(event.button!==0||!range)return;const rect=canvas.getBoundingClientRect();if(event.clientX-rect.left<box.left||event.clientY-rect.top<box.top||event.clientX-rect.left>box.right||event.clientY-rect.top>box.bottom)return;event.preventDefault();canvas.focus();const point=position(event);drag={start:point,end:point,pan:event.shiftKey,original:[...range]};canvas.setPointerCapture(event.pointerId);});
    canvas.addEventListener("pointermove",event=>{if(!drag){if(range&&data?.xs?.length){const point=position(event),x=range[0]+(point[0]-box.left)/(box.right-box.left)*(range[1]-range[0]);let index=-1,best=Infinity;data.xs.forEach((t,i)=>{const distance=Math.abs(t-x);if(Number.isFinite(t)&&t>=range[0]&&t<=range[1]&&distance<best){best=distance;index=i;}});if(index>=0){const value=text=>{const b=document.createElement("b");b.className="plot-value";b.textContent=text;return b;},parts=[`${data.xLabel} = `,value(label(data.xs[index]))];data.lines.filter(line=>!hidden.has(line.name)).forEach(line=>parts.push(` · ${line.name}: `,value(Number.isFinite(line.values[index])?label(line.values[index])+(data.yUnit?" "+data.yUnit:""):"unavailable")));if(!data.yUnit)parts.push(` (${data.yLabel})`);readout.replaceChildren(...parts);}}return;}drag.end=position(event);if(drag.pan){const [a,b,c,d]=drag.original,dx=(drag.end[0]-drag.start[0])/(box.right-box.left)*(b-a),dy=(drag.end[1]-drag.start[1])/(box.bottom-box.top)*(ty(d)-ty(c));fixed=[a-dx,b-dx,uy(ty(c)+dy),uy(ty(d)+dy)];mode="custom";}draw();});
    canvas.addEventListener("pointerup",()=>{if(!drag)return;const selection=drag;drag=null;if(!selection.pan&&Math.abs(selection.start[0]-selection.end[0])>6&&Math.abs(selection.start[1]-selection.end[1])>6){const [a,b,c,d]=selection.original,x=p=>a+(p-box.left)/(box.right-box.left)*(b-a),y=p=>uy(ty(d)-(p-box.top)/(box.bottom-box.top)*(ty(d)-ty(c)));setRange([x(Math.min(selection.start[0],selection.end[0])),x(Math.max(selection.start[0],selection.end[0])),y(Math.max(selection.start[1],selection.end[1])),y(Math.min(selection.start[1],selection.end[1]))]);}else draw();});
    ["pointercancel","lostpointercapture"].forEach(name=>canvas.addEventListener(name,()=>{drag=null;draw();}));
    canvas.addEventListener("wheel",event=>{if(!event.ctrlKey||!range)return;event.preventDefault();const p=position(event);zoom(Math.exp(Math.max(-400,Math.min(400,event.deltaY))*.002),(p[0]-box.left)/(box.right-box.left),(box.bottom-p[1])/(box.bottom-box.top));},{passive:false});
    canvas.addEventListener("keydown",event=>{if(["Home","+","=","-","_"].includes(event.key)){event.preventDefault();if(event.key==="Home")reset();else zoom(["+","="].includes(event.key) ? .5 : 2);}});
    new ResizeObserver(draw).observe(canvas);
    return {setData(next,identity){const changed=identity!==key;if(changed){autoPending=true;key=identity;fixed=null;mode="all";drag=null;hidden.clear();series.dataset.key="";error.textContent="";}data=next;const hasWindow=Boolean(next.window?.every(Number.isFinite)&&next.window[1]>next.window[0]);controls.querySelector("[data-window]").hidden=!hasWindow;controls.querySelector("[data-window]").textContent=next.windowIsDisplayOnly?"Recent samples":"Analysis interval";controls.querySelector("[data-reset]").textContent=hasWindow?"Full history / follow data":"Reset / follow data";legendEntries();if(autoPending&&focusWindow&&hasWindow){autoPending=false;fixed=intervalRange(data,hidden,scale==="log");if(fixed)mode="interval";}draw();},draw,reset,info:()=>({fixed:fixed&&[...fixed],range:range&&[...range],scale,key,mode,hidden:[...hidden]})};
  };
})();

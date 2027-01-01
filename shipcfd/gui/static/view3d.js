// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
(() => {
  "use strict";
  const clamp = (x, a, b) => Math.max(a, Math.min(b, x));
  // Complete patches only: dropping every nth polygon makes false mesh holes.
  // These limits apply to both display modes, never to the saved simulation.
  const completeLimits = {faces: 100000, vertices: 600000, triangles: 300000};
  const softwareLimits = completeLimits;
  const colour = fraction => {
    const stops = [[.12,.23,.68],[.08,.7,.82],[.96,.86,.23],[.78,.12,.12]];
    const t=clamp(fraction,0,1)*3, i=Math.min(2,Math.floor(t)), f=t-i;
    return stops[i].map((v,k)=>v+(stops[i+1][k]-v)*f);
  };
  // A colour scale with its own ends and bands of equal step, for the views that state one: a value
  // beyond an end takes the colour of that end. Without it a surface spans its own values, unbanded.
  const scaled = (value,[low,high],bands) => {
    const fraction=high===low ? .5 : clamp((value-low)/(high-low),0,1);
    return colour(bands ? (Math.min(bands-1,Math.floor(fraction*bands+1e-9))+.5)/bands : fraction);
  };
  // The scale that shows the flow at a hull: the values near it, by area, between their 1st and 99th
  // percentiles, widened to a round step. A few cells at the stem hold the stagnation pressure, and
  // the far water hardly any change; scaled to the extremes, the rest of the picture has one colour.
  function nearHullScale(surfaces,box){
    const [lo,hi]=box,reach=(hi[0]-lo[0])/4,seen=[];
    for(const data of surfaces){
      if(!data.values)continue;
      const at=i=>[data.points[i*3],data.points[i*3+1],data.points[i*3+2]];
      data.faces.forEach((face,index)=>{
        const pts=face.map(at),centre=[0,1,2].map(k=>pts.reduce((sum,p)=>sum+p[k],0)/pts.length);
        if(centre[0]<lo[0]-reach||centre[0]>hi[0]+reach||Math.abs(centre[1])>reach||centre[2]<lo[2]-reach)return;
        const normal=[0,0,0];
        for(let i=1;i<pts.length-1;i++){
          const u=pts[i].map((v,k)=>v-pts[0][k]),v=pts[i+1].map((w,k)=>w-pts[0][k]);
          normal[0]+=u[1]*v[2]-u[2]*v[1];normal[1]+=u[2]*v[0]-u[0]*v[2];normal[2]+=u[0]*v[1]-u[1]*v[0];
        }
        seen.push([data.values[index],Math.hypot(...normal)/2]);
      });
    }
    seen.sort((a,b)=>a[0]-b[0]);
    const total=seen.reduce((sum,v)=>sum+v[1],0);
    if(!(total>0))return null;
    const percentile=share=>{let sum=0;for(const [value,area] of seen){sum+=area;if(sum>=share*total)return value;}return seen.at(-1)[0];};
    const low=percentile(.01),high=percentile(.99);
    if(!(high>low))return null;
    const widest=(high-low)/12,power=10**Math.floor(Math.log10(widest)+1e-9),step=power*[5,2,1].find(v=>v*power<=widest*(1+1e-9));
    const first=Math.floor(low/step+1e-9),last=Math.ceil(high/step-1e-9),digits=Math.max(0,-Math.floor(Math.log10(step)+1e-9));
    return {range:[first,last].map(n=>Number((n*step).toFixed(digits))),bands:last-first};
  }
  const rotation = (yaw,pitch) => {
    const c=Math.cos(yaw),s=Math.sin(yaw),a=Math.sin(pitch),b=Math.cos(pitch);
    return [c,-s*a,s*b,-s,-c*a,c*b,0,b,a]; // column-major, z up
  };
  const transform=(r,p)=>[r[0]*p[0]+r[3]*p[1]+r[6]*p[2],r[1]*p[0]+r[4]*p[1]+r[7]*p[2],r[2]*p[0]+r[5]*p[1]+r[8]*p[2]];
  const fitScale=(halfExtent,pose,aspect)=>{
    const r=rotation(...pose),x=Math.abs(r[0])*halfExtent[0]+Math.abs(r[3])*halfExtent[1]+Math.abs(r[6])*halfExtent[2],y=Math.abs(r[1])*halfExtent[0]+Math.abs(r[4])*halfExtent[1]+Math.abs(r[7])*halfExtent[2];
    return Math.min(.88*aspect/Math.max(x,1e-6),.88/Math.max(y,1e-6));
  };
  // OpenFOAM's isosurface repeats a mesh point where the cut passes exactly through
  // it, as at a flat free surface on a mesh plane early in a solve. Equal
  // coordinates are one vertex, edges of no length are removed and the walk is split
  // into a loop wherever it returns to an earlier vertex. A loop is dropped only if
  // all its points lie on one line; a loop whose signed area cancels is kept and
  // refused by the checks. Several loops must form one safe arrangement (pairwise
  // within 60 degrees, the same way round, no crossing, overlap or containment,
  // touching only at repeated points); otherwise the polygon is refused. This is the
  // same rule as the server's reader (viewer.py).
  // Every point within 1e-12 D of one line, D the loop's diameter, the line through
  // such a pair (ties broken by coordinates), so the start of the loop does not
  // matter; a dropped loop then covers at most 2e-12 D^2 (as viewer._on_one_line).
  function onOneLine(points,loop){
    if(loop.length<2)return true;
    let diameter=0,pair=null;
    const key=p=>p.join(","),less=(a,b)=>{for(let k=0;k<3;k++){if(a[k]!==b[k])return a[k]<b[k];}return false;};
    for(let i=0;i<loop.length;i++)for(let j=i+1;j<loop.length;j++){
      const p=points[loop[i]],q=points[loop[j]],d=Math.hypot(p[0]-q[0],p[1]-q[1],p[2]-q[2]);
      const ordered=less(q,p)?[q,p]:[p,q];
      if(d>diameter||(d===diameter&&pair&&(less(ordered[0],pair[0])||(key(ordered[0])===key(pair[0])&&less(ordered[1],pair[1]))))){diameter=d;pair=ordered;}
    }
    if(diameter===0)return true;
    const [o,far]=pair,dir=far.map((x,k)=>x-o[k]);
    return loop.every(v=>{const q=points[v].map((x,k)=>x-o[k]);return Math.hypot(q[1]*dir[2]-q[2]*dir[1],q[2]*dir[0]-q[0]*dir[2],q[0]*dir[1]-q[1]*dir[0])/diameter<=1e-12*diameter;});
  }
  function newell(points,loop){
    const o=points[loop[0]],n=[0,0,0];
    loop.forEach((v,i)=>{const p=points[v].map((x,k)=>x-o[k]),q=points[loop[(i+1)%loop.length]].map((x,k)=>x-o[k]);n[0]+=p[1]*q[2]-p[2]*q[1];n[1]+=p[2]*q[0]-p[0]*q[2];n[2]+=p[0]*q[1]-p[1]*q[0];});
    return n;
  }
  // How far apart two projected coordinates may be and still count as one, per projected
  // axis in units of the face's scale, as viewer._slack: 32 units
  // in the last place of the arithmetic on the coordinates as given, wherever the face lies.
  function slackOf(){return [32*Number.EPSILON,32*Number.EPSILON];}
  function checkArrangement(points,loops){
    const folds="Saved polygon folds back on itself; cannot triangulate safely.",overlap="Saved polygon lobes overlap or touch; cannot triangulate safely.";
    const normals=loops.map(loop=>newell(points,loop)),total=[0,1,2].map(k=>normals.reduce((s,n)=>s+n[k],0)),size=Math.hypot(...total);
    if(!Number.isFinite(size)||size===0)throw Error(folds);
    const lengths=normals.map(n=>Math.hypot(...n)),dot=(a,b)=>a[0]*b[0]+a[1]*b[1]+a[2]*b[2];
    if(Math.min(...lengths)===0)throw Error(folds);
    for(let i=0;i<normals.length;i++)for(let j=i+1;j<normals.length;j++)if(dot(normals[i],normals[j])<.5*lengths[i]*lengths[j])throw Error(folds);
    const every=loops.flat(),o=points[every[0]];
    let scale=0;for(const v of every)for(let k=0;k<3;k++)scale=Math.max(scale,Math.abs(points[v][k]-o[k]));
    const axis=total.map(Math.abs).indexOf(Math.max(...total.map(Math.abs))),axes=[0,1,2].filter(i=>i!==axis),xy=new Map(every.map(v=>[v,axes.map(k=>(points[v][k]-o[k])/scale)]));
    const epsilon=32*Number.EPSILON,[sx,sy]=slackOf(),cross=(a,b,c)=>{const u=(b[0]-a[0])*(c[1]-a[1]),w=(b[1]-a[1])*(c[0]-a[0]),d=u-w,spread=sx*(Math.abs(c[1]-a[1])+Math.abs(b[1]-a[1]))+sy*(Math.abs(b[0]-a[0])+Math.abs(c[0]-a[0]));return Math.abs(d)<=epsilon*(Math.abs(u)+Math.abs(w))+2*spread?0:d;};
    const onSegment=(a,b,p)=>cross(a,b,p)===0&&p[0]>=Math.min(a[0],b[0])-sx&&p[0]<=Math.max(a[0],b[0])+sx&&p[1]>=Math.min(a[1],b[1])-sy&&p[1]<=Math.max(a[1],b[1])+sy;
    const edges=loop=>loop.map((v,i)=>[v,loop[(i+1)%loop.length]]);
    const area=loop=>edges(loop).reduce((s,[a,b])=>s+xy.get(a)[0]*xy.get(b)[1]-xy.get(b)[0]*xy.get(a)[1],0);
    const signs=new Set(loops.map(loop=>Math.sign(area(loop))));
    if(signs.size!==1||signs.has(0))throw Error(folds);
    const inside=(loop,p)=>{let hit=false;for(const [a,b] of edges(loop)){const pa=xy.get(a),pb=xy.get(b);if(onSegment(pa,pb,p))return true;if((pa[1]>p[1])!==(pb[1]>p[1])&&pa[0]+(p[1]-pa[1])*(pb[0]-pa[0])/(pb[1]-pa[1])>p[0])hit=!hit;}return hit;};
    for(let i=0;i<loops.length;i++)for(let j=i+1;j<loops.length;j++){
      for(const [a,b] of edges(loops[i]))for(const [c,d] of edges(loops[j])){
        const shared=[a,b].filter(v=>v===c||v===d);if(shared.length===2)throw Error(overlap);
        const pa=xy.get(a),pb=xy.get(b),pc=xy.get(c),pd=xy.get(d);
        if(shared.length){
          if((!shared.includes(c)&&onSegment(pa,pb,pc))||(!shared.includes(d)&&onSegment(pa,pb,pd))||(!shared.includes(a)&&onSegment(pc,pd,pa))||(!shared.includes(b)&&onSegment(pc,pd,pb)))throw Error(overlap);
          continue;
        }
        const ac=cross(pa,pb,pc),ad=cross(pa,pb,pd),ca=cross(pc,pd,pa),cb=cross(pc,pd,pb);
        if((((ac>0&&ad<0)||(ac<0&&ad>0))&&((ca>0&&cb<0)||(ca<0&&cb>0)))||onSegment(pa,pb,pc)||onSegment(pa,pb,pd)||onSegment(pc,pd,pa)||onSegment(pc,pd,pb))throw Error(overlap);
      }
      for(const [one,other] of [[loops[i],loops[j]],[loops[j],loops[i]]]){
        const probes=[...other.filter(v=>!one.includes(v)).map(v=>xy.get(v)),...edges(other).map(([a,b])=>[(xy.get(a)[0]+xy.get(b)[0])/2,(xy.get(a)[1]+xy.get(b)[1])/2])];
        if(probes.some(p=>inside(one,p)))throw Error(overlap);
      }
    }
  }
  // The closed walk without repeated points or out-and-back steps, as
  // viewer._reduce_walk: the same up to rotation from any start, reversed when the
  // walk is; the removed steps are returned as spikes, so their edges are still drawn.
  function reduceWalk(face){
    let stack=[];const spikes=[];
    for(const v of face){
      if(stack.length&&stack[stack.length-1]===v)continue;
      if(stack.length>1&&stack[stack.length-2]===v){spikes.push([v,stack.pop()]);continue;}
      stack.push(v);
    }
    while(stack.length>1){
      const n=stack.length;
      if(stack[n-1]===stack[0])stack.pop();
      else if(n===2){spikes.push(stack);stack=stack.slice(0,1);}
      else if(stack[n-1]===stack[1]){spikes.push([stack[1],stack[0]]);stack=stack.slice(1,-1);}
      else if(stack[n-2]===stack[0]){spikes.push([stack[0],stack[n-1]]);stack=stack.slice(1,-1);}
      else break;
    }
    return {walk:stack,spikes};
  }
  // True if two repeated points alternate round the walk (u, v, u, v), as viewer._interleaved.
  function interleaved(walk){
    const count=new Map();walk.forEach(v=>count.set(v,(count.get(v)||0)+1));
    const repeated=[...count].filter(([,n])=>n>1).map(([v])=>v);
    for(let i=0;i<repeated.length;i++)for(let j=i+1;j<repeated.length;j++){
      const order=walk.filter(x=>x===repeated[i]||x===repeated[j]);
      if(order.filter((x,k)=>x!==order[(k+1)%order.length]).length>2)return true;
    }
    return false;
  }
  // The kept loops and every piece of the split, as
  // viewer._split_walk: the reduced walk is dropped whole if it traverses each edge as
  // often each way, refused if two repeated points alternate round it, and otherwise
  // split at each return, which gives the same loops from any start either way round.
  function splitWalk(points) {
    const first=new Map();
    const face=points.map((p,i)=>{const k=p.join(",");if(!first.has(k))first.set(k,i);return first.get(k);});
    let {walk,spikes}=reduceWalk(face);
    const count=new Map();walk.forEach((v,i)=>{const k=v+">"+walk[(i+1)%walk.length];count.set(k,(count.get(k)||0)+1);});
    if(walk.length<3||[...count].every(([k,n])=>{const [a,b]=k.split(">");return (count.get(b+">"+a)||0)===n;}))return {kept:[],pieces:(walk.length>1?[walk]:[]).concat(spikes)};
    if(interleaved(walk))throw Error("Saved polygon lobes overlap or touch; cannot triangulate safely.");
    const less=(a,b)=>{for(let k=0;k<3;k++)if(a[k]!==b[k])return a[k]<b[k];return false;};
    const rotationLess=(i,j)=>{for(let t=0;t<walk.length;t++){const a=points[walk[(i+t)%walk.length]],b=points[walk[(j+t)%walk.length]];if(less(a,b))return true;if(less(b,a))return false;}return false;};
    let start=0;for(let k=1;k<walk.length;k++)if(rotationLess(k,start))start=k;
    walk=walk.slice(start).concat(walk.slice(0,start));
    const stack=[],where=new Map(),loops=[];
    for(const v of walk){
      if(where.has(v)){const k=where.get(v);loops.push(stack.slice(k));for(const u of stack.slice(k+1))where.delete(u);stack.length=k+1;}
      else{where.set(v,stack.length);stack.push(v);}
    }
    loops.push(stack);
    const kept=loops.filter(loop=>loop.length>=3&&!onOneLine(points,loop));
    if(kept.length>1)checkArrangement(points,kept);
    return {kept,pieces:loops.concat(spikes)};
  }
  function simpleLoops(points) {return splitWalk(points).kept;}
  // Triangles, the outlines accepted for filling and each outline's own triangles
  // (the software view fills each outline as its own primitive).
  // Pieces that are not filled (a dropped walk, spikes, lines) are returned as
  // `extra` so that the software view can still stroke their saved edges.
  function triangulateFace(points) {
    let loops,extra=[];
    const whole=points.map((_,i)=>i);
    if(new Set(points.map(p=>p.join(","))).size!==points.length){
      const split=splitWalk(points);loops=split.kept;extra=split.pieces.filter(piece=>!loops.includes(piece));
    }
    else if(onOneLine(points,whole)){loops=[];extra=[whole];} // a face on one line covers nothing
    else loops=[whole];
    const perLoop=loops.map(loop=>triangulateSimple(loop.map(i=>points[i])).map(t=>t.map(i=>loop[i])));
    return {triangles:perLoop.flat(),loops,perLoop,extra:extra.filter(piece=>piece.length>1)};
  }
  function triangulate(points) {return triangulateFace(points).triangles;}
  function triangulateSimple(points) {
    let original;
    for(const tilt of [[0,0],[.125,.0625],[-.125,-.0625],[.0625,-.125],[-.0625,.125],[.5,.25],[-.5,-.25],[.25,-.5],[-.25,.5]]){
      try{return triangulateProjection(points,tilt);}
      catch(error){if(!/^Saved polygon /.test(error.message))throw error;original ||= error;}
    }
    throw original;
  }
  function triangulateProjection(points,tilt) {
    // Cut-cell faces can be concave. A vertex-zero fan crosses their cutouts.
    // Ear clipping uses the dominant projection and rejects unsafe outlines.
    if(points.length===3)return [[0,1,2]];
    const local=points.map(p=>p.map((v,k)=>v-points[0][k]));
    let scale=0;for(const p of local)for(const v of p)scale=Math.max(scale,Math.abs(v));
    if(!Number.isFinite(scale)||scale<=0)throw Error("Saved polygon has no usable display area.");
    local.forEach(p=>p.forEach((v,k)=>p[k]=v/scale));
    const normal=[0,0,0],size=points.length,epsilon=32*Number.EPSILON;
    local.forEach((p,i)=>{const q=local[(i+1)%size];normal[0]+=p[1]*q[2]-p[2]*q[1];normal[1]+=p[2]*q[0]-p[0]*q[2];normal[2]+=p[0]*q[1]-p[1]*q[0];});
    // A nonplanar OpenFOAM polygon can collapse an edge in the dominant
    // projection. Try bounded oblique projections, retaining the original 3D
    // vertices, edge order and scalar. Every attempt keeps intersection checks.
    const axis=normal.map(Math.abs).indexOf(Math.max(...normal.map(Math.abs))),axes=[0,1,2].filter(i=>i!==axis),xy=local.map(p=>axes.map((i,k)=>p[i]+tilt[k]*p[axis]));
    // Roundoff is relative to the products in this orientation test (a fixed
    // area tolerance mistakes short snappyHexMesh edges for intersections), plus
    // the rounding of the projected coordinates themselves:
    // x differences multiply y differences and the reverse.
    const [sx,sy]=slackOf(),cross=(a,b,c)=>{const u=(b[0]-a[0])*(c[1]-a[1]),v=(b[1]-a[1])*(c[0]-a[0]),d=u-v,spread=sx*(Math.abs(c[1]-a[1])+Math.abs(b[1]-a[1]))+sy*(Math.abs(b[0]-a[0])+Math.abs(c[0]-a[0]));return Math.abs(d)<=epsilon*(Math.abs(u)+Math.abs(v))+2*spread?0:d;};
    const onSegment=(a,b,p)=>cross(a,b,p)===0&&p[0]>=Math.min(a[0],b[0])-sx&&p[0]<=Math.max(a[0],b[0])+sx&&p[1]>=Math.min(a[1],b[1])-sy&&p[1]<=Math.max(a[1],b[1])+sy;
    for(let i=0;i<size;i++)for(let j=i+1;j<size;j++){
      if(j===i+1||(i===0&&j===size-1))continue;
      const a=xy[i],b=xy[(i+1)%size],c=xy[j],d=xy[(j+1)%size],ac=cross(a,b,c),ad=cross(a,b,d),ca=cross(c,d,a),cb=cross(c,d,b);
      if((((ac>0&&ad<0)||(ac<0&&ad>0))&&((ca>0&&cb<0)||(ca<0&&cb>0)))||onSegment(a,b,c)||onSegment(a,b,d)||onSegment(c,d,a)||onSegment(c,d,b))throw Error("Saved polygon outline intersects itself; cannot triangulate safely.");
    }
    const area=xy.reduce((sum,p,i)=>sum+p[0]*xy[(i+1)%size][1]-xy[(i+1)%size][0]*p[1],0);
    if(area===0)throw Error("Saved polygon has no usable projected display area.");
    const sign=area>0?1:-1,remaining=Array.from({length:size},(_,i)=>i),triangles=[];
    while(remaining.length>3){
      let clipped=false;
      for(let k=0;k<remaining.length;k++){
        const b=remaining[k],a=remaining[(k+remaining.length-1)%remaining.length],c=remaining[(k+1)%remaining.length],turn=sign*cross(xy[a],xy[b],xy[c]);
        if(turn===0&&onSegment(xy[a],xy[c],xy[b])){remaining.splice(k,1);clipped=true;break;}
        if(turn<=0)continue;
        if(remaining.some(p=>p!==a&&p!==b&&p!==c&&Math.min(sign*cross(xy[a],xy[b],xy[p]),sign*cross(xy[b],xy[c],xy[p]),sign*cross(xy[c],xy[a],xy[p]))>=0))continue;
        triangles.push([a,b,c]);remaining.splice(k,1);clipped=true;break;
      }
      if(!clipped)throw Error("Saved polygon cannot be triangulated safely.");
    }
    if(remaining.length!==3||sign*cross(...remaining.map(i=>xy[i]))<=0)throw Error("Saved polygon cannot be triangulated safely.");
    triangles.push(remaining);return triangles;
  }
  // The smallest and largest saved values of a surface, before any reduction for display.
  const waterElevation=data=>data.patch==="interface"&&data.field==="z"&&Boolean(data.values);
  function valueRange(data){
    let min=Infinity,max=-Infinity;
    if(data.values)for(const value of data.values){min=Math.min(min,value);max=Math.max(max,value);}
    if(data.values&&data.source_value_range){const range=data.source_value_range;if(!Array.isArray(range)||range.length!==2||range.some(v=>!Number.isFinite(v))||range[0]>min||range[1]<max)throw Error("Invalid source scalar range.");[min,max]=range;}
    // Keep the same scale when switching between the two colourings. Polygon
    // means alone need not include the highest and lowest saved vertices.
    if(waterElevation(data)){
      const [lo,hi]=surfaceBounds(data);
      min=Math.min(min,lo[2]);max=Math.max(max,hi[2]);
    }
    return [min,max];
  }
  function buffers(data, limits=null, frame=null, scale=null) {
    if(data.geometry==="waterplane-section"){
      const bounds=surfaceBounds(data),[lo,hi]=frame||bounds,budget=limits||completeLimits;
      if(data.kind!=="mesh"||data.field!=="mesh"||data.values!==null||!Array.isArray(data.segments)||!data.segments.length||data.segments.length>budget.faces||data.section_edges!==data.segments.length||data.sampled||data.sample_stride!==1||data.points.some((v,i)=>i%3===2&&v!==0))throw Error("Invalid saved waterplane section.");
      const center=lo.map((v,i)=>(v+hi[i])/2),radius=Math.hypot(...lo.map((v,i)=>hi[i]-v))/2||1,edges=[],polygons=[];
      data.segments.forEach(segment=>{
        if(!Array.isArray(segment)||segment.length!==2||segment.some(i=>!Number.isInteger(i)||i<0||i*3+2>=data.points.length))throw Error("Invalid waterplane edge.");
        const points=segment.map(i=>center.map((v,k)=>(data.points[i*3+k]-v)/radius));
        if(!limits)edges.push(...points[0],...points[1]);
        polygons.push({points,normal:[0,0,1],colour:[.15,.4,.65],wireframe:true});
      });
      return {positions:new Float32Array(),normals:new Float32Array(),colours:new Float32Array(),edges:new Float32Array(edges),polygons,halfExtent:lo.map((v,i)=>(hi[i]-v)/2/radius),min:Infinity,max:-Infinity,rendered_faces:0,input_faces:0,section_edges:data.segments.length,decimated:false,sample_stride:1,wireframe:true};
    }
    if (!Array.isArray(data.points) || !data.points.length || data.points.length%3 || !Array.isArray(data.faces) || !data.faces.length) throw Error("Invalid surface geometry.");
    const reduced=data.decimated===true;
    if(data.sampled===true || data.sample_stride>1 || (!reduced&&Number.isFinite(data.saved_faces)&&data.saved_faces!==data.faces.length))throw Error("This is an older sampled preview with omitted faces. Load the saved surface again for a complete view; it cannot show whether the mesh has holes.");
    if (reduced) {
      const animationSurface = data.kind === "animation" && data.patch === "interface" && data.field === "z";
      if ((data.kind && data.kind !== "surfaces" && !animationSurface) ||
          !Number.isInteger(data.saved_faces) || data.saved_faces < 1 ||
          data.display_faces !== data.faces.length || data.display_method !== "spatial vertex clustering") {
        throw Error("Invalid reduced result-surface provenance.");
      }
    }
    const budget=limits||completeLimits;
    if(data.faces.length>budget.faces)throw Error(`This patch exceeds the ${budget.faces.toLocaleString()}-face complete-view limit. Choose a smaller boundary patch. No faces were dropped; the saved mesh is unchanged.`);
    const lo=[Infinity,Infinity,Infinity],hi=[-Infinity,-Infinity,-Infinity];
    data.points.forEach((v,i)=>{if(!Number.isFinite(v))throw Error("Nonfinite surface coordinate.");lo[i%3]=Math.min(lo[i%3],v);hi[i%3]=Math.max(hi[i%3],v);});
    if(reduced){
      if(!Array.isArray(data.bounds)||data.bounds.length!==2||data.bounds.some(v=>!Array.isArray(v)||v.length!==3||v.some(n=>!Number.isFinite(n)))||data.bounds[0].some((v,i)=>v>data.bounds[1][i]))throw Error("Invalid source surface bounds.");
      for(let i=0;i<3;i++){lo[i]=Math.min(lo[i],data.bounds[0][i]);hi[i]=Math.max(hi[i],data.bounds[1][i]);}
    }
    if(frame){for(let i=0;i<3;i++){lo[i]=frame[0][i];hi[i]=frame[1][i];}}
    const center=lo.map((v,i)=>(v+hi[i])/2), radius=Math.hypot(...lo.map((v,i)=>hi[i]-v))/2 || 1;
    const point=i=>center.map((v,k)=>(data.points[i*3+k]-v)/radius);
    const values=data.values;
    // Saved-edge inspection needs no invented diagonals or filled projection.
    const meshEdges=data.kind==="mesh" && data.field==="mesh" && values===null;
    if(values!==null && (!Array.isArray(values)||values.length!==data.faces.length||values.some(v=>!Number.isFinite(v))))throw Error("Invalid saved face values.");
    let vertexCount=0,triangleCount=0;
    // Validate every face before allocating display buffers. Never fill gaps.
    data.faces.forEach(face=>{
      if(!Array.isArray(face)||face.length<3||face.length>64)throw Error("Unsupported polygon size.");
      face.forEach(i=>{if(!Number.isInteger(i)||i<0||i*3+2>=data.points.length)throw Error("Invalid polygon index.");});
      vertexCount+=face.length;triangleCount+=face.length-2;
    });
    if(vertexCount>budget.vertices || triangleCount>budget.triangles)throw Error("This patch exceeds the complete-view polygon budget. Choose a smaller boundary patch. No faces were dropped; the saved mesh is unchanged.");
    // Preserve the existing filled-mesh view when every face projects safely.
    // A mesh-edge request can fall back to every saved perimeter. A field view
    // leaves a polygon that cannot be filled safely open, with its saved edges,
    // and counts it, so that one polygon does not withhold the surface;
    // nothing is filled that the checks refuse. A display the server reduced has
    // triangles only: a polygon its reduction could not fill is not in it at all,
    // neither outline nor place, and is counted apart as left out.
    let wireframe=false,unfilled=0,unfilledReason="";
    const prepared=data.faces.map(face=>{
      const pts=face.map(point);
      if(wireframe)return {pts,triangles:[],loops:[],perLoop:[],extra:[]};
      // Triangulated from the saved coordinates, as the server does, not the
      // fitted display ones, whose centring adds rounding.
      try{return {pts,...triangulateFace(face.map(i=>[data.points[i*3],data.points[i*3+1],data.points[i*3+2]]))};}
      catch(error){
        if(!/^Saved polygon /.test(error.message))throw error;
        if(meshEdges){wireframe=true;return {pts,triangles:[],loops:[],perLoop:[],extra:[]};}
        unfilled++;unfilledReason ||= error.message;return {pts,triangles:[],loops:[],perLoop:[],extra:[[...pts.keys(),0]]};
      }
    });
    // No polygon could be filled: the saved edges alone are the picture.
    if(!meshEdges&&unfilled===data.faces.length)wireframe=true;
    const omitted=Number.isInteger(data.unfilled_faces)&&data.unfilled_faces>0?data.unfilled_faces:0;
    if(omitted&&typeof data.unfilled_reason==="string")unfilledReason ||= data.unfilled_reason;
    let [min,max]=valueRange(data);
    const saved=[min,max];
    if(values&&scale)[min,max]=scale.range;
    // On a banded scale the values are interpolated between the faces, so that the bands end in smooth
    // contours: a point has the mean of its faces, the nearer ones weighing more. The hardware view
    // takes the fraction of the scale at each point and colours each pixel; it is marked by the third
    // component, which no colour has. A fraction beyond the scale is passed on as it is: cut here, it
    // would move the bands of the triangles it belongs to. In software the banded view colours whole faces.
    // Elevation is a coordinate. Interpolate that coordinate within each
    // accepted triangle, then look up its colour. No neighbouring faces,
    // reconstructed values, or changes to the geometry are involved.
    const elevation=waterElevation(data);
    let fractions=null;
    if(elevation){
      fractions=new Float64Array(data.points.length/3);
      for(let i=0;i<fractions.length;i++)fractions[i]=max===min ? .5 : (data.points[3*i+2]-min)/(max-min);
    }else if(values&&scale?.bands&&!limits){
      const sums=new Float64Array(data.points.length/3),weights=new Float64Array(data.points.length/3);
      data.faces.forEach((face,index)=>{
        const {pts}=prepared[index],centre=[0,1,2].map(k=>pts.reduce((sum,p)=>sum+p[k],0)/pts.length);
        face.forEach((i,k)=>{const weight=1/Math.max(Math.hypot(...pts[k].map((v,axis)=>v-centre[axis])),1e-9);sums[i]+=weight*values[index];weights[i]+=weight;});
      });
      fractions=sums.map((sum,i)=>max===min ? .5 : (sum/weights[i]-min)/(max-min));
    }
    const positions=[],normals=[],colours=[],edges=[],polygons=[];
    data.faces.forEach((face,index)=>{
      const {pts}=prepared[index],rgb=values ? scaled(values[index],[min,max],scale?.bands) : [.3,.57,.8];
      let normal=[0,0,1];
      const triangles=wireframe?[]:prepared[index].triangles;
      for(let i=0;i<triangles.length;i++){
        const [a,b,c]=triangles[i],u=pts[b].map((v,k)=>v-pts[a][k]),v=pts[c].map((v,k)=>v-pts[a][k]);
        let n=[u[1]*v[2]-u[2]*v[1],u[2]*v[0]-u[0]*v[2],u[0]*v[1]-u[1]*v[0]],length=Math.hypot(...n)||1;n=n.map(v=>v/length);
        if(i===0)normal=n;
        if(limits)break; // Canvas2D needs polygons, not duplicate GPU arrays.
        [a,b,c].forEach(k=>{positions.push(...pts[k]);normals.push(...n);if(fractions)colours.push(fractions[face[k]],elevation?0:scale.bands,-1);else colours.push(...rgb);});
      }
      if(!limits)pts.forEach((p,i)=>edges.push(...p,...pts[(i+1)%pts.length]));
      // The software view fills only the accepted outlines: the lobes of
      // a polygon split at a repeated point, nothing for a polygon without area.
      // Each fill keeps its own normal, from its first triangle as for a face,
      // and is depth-sorted on its own.
      const triangleNormal=([a,b,c])=>{const u=pts[b].map((v,k)=>v-pts[a][k]),v=pts[c].map((v,k)=>v-pts[a][k]),n=[u[1]*v[2]-u[2]*v[1],u[2]*v[0]-u[0]*v[2],u[0]*v[1]-u[1]*v[0]],length=Math.hypot(...n)||1;return n.map(x=>x/length);};
      const fills=wireframe?[]:prepared[index].loops.map((loop,k)=>({points:loop.map(i=>pts[i]),normal:prepared[index].perLoop[k].length?triangleNormal(prepared[index].perLoop[k][0]):normal}));
      if(elevation&&limits)fills.forEach((fill,k)=>{
        // Keep the original perimeter for the edges option, including split lobes.
        fill.facets=prepared[index].perLoop[k].map(t=>({points:t.map(i=>pts[i]),z:t.map(i=>fractions[face[i]])}));
      });
      const lines=wireframe?[]:prepared[index].extra.map(piece=>piece.map(i=>pts[i]));
      polygons.push({points:pts,fills,lines,normal,colour:rgb,source:index,wireframe});
    });
    return {positions:new Float32Array(positions),normals:new Float32Array(normals),colours:new Float32Array(colours),edges:new Float32Array(edges),polygons,halfExtent:lo.map((v,i)=>(hi[i]-v)/2/radius),min,max,saved,rendered_faces:data.faces.length,input_faces:data.saved_faces||data.faces.length,decimated:reduced,sample_stride:1,wireframe,unfilled,omitted,unfilledReason};
  }
  function surfaceBounds(data){
    if(!Array.isArray(data.points)||!data.points.length||data.points.length%3)throw Error("Invalid surface geometry.");
    const lo=[Infinity,Infinity,Infinity],hi=[-Infinity,-Infinity,-Infinity];
    data.points.forEach((v,i)=>{if(!Number.isFinite(v))throw Error("Nonfinite surface coordinate.");lo[i%3]=Math.min(lo[i%3],v);hi[i%3]=Math.max(hi[i%3],v);});
    if(data.decimated){if(!Array.isArray(data.bounds)||data.bounds.length!==2||data.bounds.some(p=>!Array.isArray(p)||p.length!==3||p.some(v=>!Number.isFinite(v)))||data.bounds[0].some((v,i)=>v>data.bounds[1][i]))throw Error("Invalid source surface bounds.");for(let i=0;i<3;i++){lo[i]=Math.min(lo[i],data.bounds[0][i]);hi[i]=Math.max(hi[i],data.bounds[1][i]);}}
    return [lo,hi];
  }
  const layersOf=data=>data.kind==="scene"?data.layers:[{role:"surface",data}];
  function mirrorEligible(data){
    const layers=layersOf(data);if(!Array.isArray(layers)||!layers.length)return false;
    let low=Infinity,high=-Infinity,scale=0;
    for(const layer of layers){const [lo,hi]=surfaceBounds(layer.data);low=Math.min(low,lo[1]);high=Math.max(high,hi[1]);scale=Math.max(scale,...lo.map(Math.abs),...hi.map(Math.abs));}
    const tolerance=Math.max(scale*1e-9,1e-10);
    return !(low < -tolerance && high > tolerance) && Math.max(Math.abs(low),Math.abs(high))>tolerance;
  }
  // The Canvas2D view's drawing list, sorted back to front. Each accepted fill has its
  // own normal and depth, and its edges are stroked right after it at the same depth
  // (a stable sort keeps that order), so a lobe's edges are never under its own fill
  // or on the wrong side of another face. The saved edges of pieces that
  // are not filled are stroked at their own depth; a face that is only a wireframe is
  // stroked as saved. Together the strokes draw every saved edge of the face.
  function softwarePrimitives(polygons,r,showEdges=true){
    const depth=points=>points.reduce((sum,p)=>sum+p[2],0)/points.length,list=[];
    for(const face of polygons){
      if(face.wireframe){const points=face.points.map(p=>transform(r,p));list.push({kind:"stroke",face,points,normal:face.normal,depth:depth(points)});continue;}
      const fills=(face.fills??[{points:face.points,normal:face.normal}]).map(fill=>Array.isArray(fill)?{points:fill,normal:face.normal}:fill);
      for(const fill of fills){
        const points=fill.points.map(p=>transform(r,p)),d=depth(points);
        if(fill.facets){
          for(const facet of fill.facets)list.push({kind:"fill",face,points:facet.points.map(p=>transform(r,p)),z:facet.z,normal:fill.normal,depth:d});
        }else list.push({kind:"fill",face,points,normal:fill.normal,depth:d});
        if(showEdges&&!face.plain)list.push({kind:"stroke",face,points,normal:fill.normal,depth:d});
      }
      if(showEdges&&!face.plain)for(const line of face.lines??[]){const points=line.map(p=>transform(r,p));list.push({kind:"stroke",face,points,normal:face.normal,depth:depth(points)});}
    }
    return list.sort((a,b)=>a.depth-b.depth);
  }
  // The other half of a surface that is symmetric about y = 0, from its display buffers: the same
  // triangles with the same values, wound the other way round. Triangulated again, a polygon could
  // be divided along its other diagonal, and its interpolated values would differ from its twin's.
  function reflected(part){
    const across=array=>array.map((v,i)=>i%3===1?-v:v),flip=p=>[p[0],-p[1],p[2]],turn=points=>points.map(flip).reverse();
    const rewind=array=>{const out=new Float32Array(array.length);for(let i=0;i<array.length;i+=9){out.set(array.subarray(i,i+3),i);out.set(array.subarray(i+6,i+9),i+3);out.set(array.subarray(i+3,i+6),i+6);}return out;};
    return {...part,positions:rewind(across(part.positions)),normals:rewind(across(part.normals)),colours:rewind(part.colours),edges:across(part.edges),
      polygons:part.polygons.map(face=>({...face,points:turn(face.points),normal:flip(face.normal),
        // The edges of a waterplane section are lines only.
        ...(face.fills&&{fills:face.fills.map(fill=>({points:turn(fill.points),normal:flip(fill.normal),
          ...(fill.facets&&{facets:fill.facets.map(f=>({points:turn(f.points),z:[...f.z].reverse()}))})})),lines:face.lines.map(turn)})}))};
  }
  // Canvas2D uses the gradient of z on the projected triangle. Include
  // each crossed colour stop, so the scale agrees with the fragment shader.
  function elevationPaint(ctx,points,z,scale,tx,ty){
    const css=t=>"rgb("+colour(t).map(c=>Math.round(c*255)).join(",")+")";
    const [a,b,c]=points,dx=b[0]-a[0],dy=b[1]-a[1],ex=c[0]-a[0],ey=c[1]-a[1];
    const det=dx*ey-dy*ex,low=Math.min(...z),high=Math.max(...z);
    if(low===high||!det)return css(low);
    const gx=((z[1]-z[0])*ey-(z[2]-z[0])*dy)/det,gy=((z[2]-z[0])*dx-(z[1]-z[0])*ex)/det;
    const norm=gx*gx+gy*gy;
    if(!norm||!Number.isFinite(norm))return css(z[0]);
    const at=t=>[tx+scale*(a[0]+(t-z[0])*gx/norm),ty-scale*(a[1]+(t-z[0])*gy/norm)];
    const gradient=ctx.createLinearGradient(...at(low),...at(high));
    gradient.addColorStop(0,css(low));
    for(const t of [1/3,2/3])if(low<t&&t<high)gradient.addColorStop((t-low)/(high-low),css(t));
    gradient.addColorStop(1,css(high));
    return gradient;
  }
  function displayBuffers(data,limits=null,mirror=false){
    if(data.kind!=="scene"&&!mirror&&!data.focus&&!data.hull_shape)return buffers(data,limits,null,data.colour_scale);
    const layers=layersOf(data);
    if(!Array.isArray(layers)||!layers.length||layers.length>2||(data.kind==="scene"&&(layers.length!==2||layers[0].role!=="hull"||layers[1].role!=="water")))throw Error("Invalid hull and free-surface view.");
    if(mirror&&!mirrorEligible(data))throw Error("Mirroring requires a half-hull view on one side of y = 0; this geometry already spans both sides or has no half-width.");
    const frame=[[Infinity,Infinity,Infinity],[-Infinity,-Infinity,-Infinity]];
    // The hull's shape outside the calculation, in grey (hull_shape), is drawn with the saved surfaces.
    const drawn=data.hull_shape?[...layers,{role:"shape",data:{...data.hull_shape,values:null}}]:layers,extent=[[0,0,0],[0,0,0]];
    // A view that names its place (focus) is fitted to that part of the surfaces, not to all of them.
    if(data.focus){frame[0]=[...data.focus[0]];frame[1]=[...data.focus[1]];}
    else for(const layer of drawn){const bounds=surfaceBounds(layer.data);for(let k=0;k<3;k++){frame[0][k]=Math.min(frame[0][k],bounds[0][k]);frame[1][k]=Math.max(frame[1][k],bounds[1][k]);}}
    if(mirror){const width=Math.max(Math.abs(frame[0][1]),Math.abs(frame[1][1]));frame[0][1]=-width;frame[1][1]=width;}
    const parts=[],centre=frame[0].map((v,i)=>(v+frame[1][i])/2),radius=Math.hypot(...frame[0].map((v,i)=>frame[1][i]-v))/2||1;let min=Infinity,max=-Infinity,saved=[Infinity,-Infinity],inputFaces=0,decimated=false,unfilled=0,omitted=0,unfilledReason="";
    const isGrey=layer=>layer.role==="shape"||layer.role==="hull"&&!data.hull_coloured;
    // Coloured surfaces share one scale: the stated one, or the range of all their saved values.
    const ranges=drawn.filter(layer=>!isGrey(layer)&&layer.data.values).map(layer=>valueRange(layer.data));
    const scale=data.colour_scale||(ranges.length>1?{range:[Math.min(...ranges.map(r=>r[0])),Math.max(...ranges.map(r=>r[1]))]}:null);
    for(const layer of drawn){
      const shape=layer.role==="shape",grey=isGrey(layer);
      surfaceBounds(layer.data).forEach((corner,side)=>corner.forEach((v,k)=>{const reach=(v-centre[k])/radius;extent[side][k]=side?Math.max(extent[1][k],reach,mirror&&k===1?-reach:0):Math.min(extent[0][k],reach,mirror&&k===1?-reach:0);}));
      const original=buffers(layer.data,limits,frame,grey?null:scale);if(layer.data.kind!=="reference"&&!shape)inputFaces+=original.input_faces;decimated ||= original.decimated;unfilled+=original.unfilled||0;omitted+=original.omitted||0;unfilledReason ||= original.unfilledReason||"";
      if(!grey&&Number.isFinite(original.min)){min=Math.min(min,original.min);max=Math.max(max,original.max);saved=[Math.min(saved[0],original.saved[0]),Math.max(saved[1],original.saved[1])];}
      const add=part=>{
        // The free surface is seen through; the waterplane of a calculation without waves is not.
        const opacity=layer.role==="water"&&layer.data.geometry!=="waterplane-section"&&!data.water_opaque?.48:1,unlit=!grey&&(layer.role==="water"||Number.isFinite(part.min));
        if(grey){for(let i=0;i<part.colours.length;i++)part.colours[i]=[.65,.69,.73][i%3];part.polygons.forEach(p=>p.colour=[.65,.69,.73]);}
        if(shape){part.edges=new Float32Array();part.polygons.forEach(p=>p.plain=true);}
        part.polygons.forEach(p=>{p.opacity=opacity;p.unlit=unlit;});
        parts.push({...part,shape,opacity,field:Number(unlit)});
      };
      // The frame of a mirrored view is centred on y = 0.
      const twin=mirror?reflected(original):null;
      add(original);
      if(twin)add(twin);
    }
    // Opaque hull first. Keep the transparent water and its reflection together at the end.
    parts.sort((a,b)=>b.opacity-a.opacity);
    const join=key=>{const result=new Float32Array(parts.reduce((n,p)=>n+p[key].length,0));let offset=0;for(const p of parts){result.set(p[key],offset);offset+=p[key].length;}return result;};
    let start=0,edgeStart=0;const groups=parts.map(p=>{const group={start,count:p.positions.length/3,edgeStart,edgeCount:p.edges.length/3,opacity:p.opacity,field:p.field,wireframe:p.wireframe};start+=group.count;edgeStart+=group.edgeCount;return group;});
    return {positions:join("positions"),normals:join("normals"),colours:join("colours"),edges:join("edges"),polygons:parts.flatMap(p=>p.polygons),groups,halfExtent:parts[0].halfExtent,reach:Math.hypot(...[0,1,2].map(k=>Math.max(-extent[0][k],extent[1][k]))),min,max,saved,rendered_faces:parts.reduce((n,p)=>n+(p.shape?0:p.rendered_faces),0),input_faces:inputFaces,decimated,sample_stride:1,wireframe:parts.some(p=>p.wireframe),section_edges:parts.reduce((n,p)=>n+(p.section_edges||0),0),scene:data.kind==="scene",mirrored:mirror,unfilled,omitted,unfilledReason};
  }
  // The directions of the case's axes in a view, the farthest from the reader first: x towards the bow, y to
  // port, z up. An axis along the line of sight is left out, so that a flat view has the two in its plane.
  // The projection of the surfaces is a reflection of the right-handed case frame: with the bow on the left it shows
  // the outer side of the computed half (y <= 0) as its mirror image, the other half of a symmetric hull.
  // In that picture y points the other way than the projected coordinate, and so the axes stay right-handed.
  const axisDirections=(yaw,pitch)=>{
    const r=rotation(yaw,pitch),across=[1,-1,1];
    return ["x","y","z"].map((label,k)=>({label,x:across[k]*r[3*k],y:across[k]*r[3*k+1],depth:across[k]*r[3*k+2]})).filter(axis=>Math.hypot(axis.x,axis.y)>.12).sort((a,b)=>a.depth-b.depth);
  };
  const AXES={box:104,arm:36,inset:8,above:22,colours:{x:"#b3261e",y:"#1b7a3d",z:"#1f55b5"}};
  // Drawn about (cx, cy) from axisDirections or the like: the arrows have the length of the axes as the view shortens them.
  function drawAxes(ctx,cx,cy,directions,unit=1){
    const arrows=directions.map(({label,x,y})=>{
      const length=Math.hypot(x,y),u=x/length,v=-y/length,reach=AXES.arm*unit*length;
      return {label,u,v,reach,at:[cx+u*(reach+10*unit),cy+v*(reach+10*unit)]};
    });
    // Two letters that would touch are moved apart: that of the shorter arrow gives way.
    for(const short of arrows)for(const long of arrows){
      if(short.reach>=long.reach)continue;
      const away=short.at.map((x,k)=>x-long.at[k]),distance=Math.hypot(...away)||1,step=Math.max(0,15*unit-distance)/distance;
      short.at=short.at.map((x,k)=>x+away[k]*step);
    }
    ctx.save();ctx.lineCap="round";ctx.lineJoin="round";ctx.textAlign="center";ctx.textBaseline="middle";ctx.font=`700 ${13*unit}px system-ui, sans-serif`;
    for(const {label,u,v,reach,at} of arrows){
      const tip=[cx+u*reach,cy+v*reach],head=Math.min(8*unit,reach*.6);
      const trace=()=>{ctx.beginPath();ctx.moveTo(cx,cy);ctx.lineTo(...tip);ctx.moveTo(tip[0]-head*(u+.5*v),tip[1]-head*(v-.5*u));ctx.lineTo(...tip);ctx.lineTo(tip[0]-head*(u-.5*v),tip[1]-head*(v+.5*u));ctx.stroke();};
      // A light outline keeps each axis readable over the surface.
      ctx.strokeStyle="rgba(255,255,255,.9)";ctx.lineWidth=5*unit;trace();ctx.lineWidth=4*unit;ctx.strokeText(label,...at);
      ctx.strokeStyle=ctx.fillStyle=AXES.colours[label];ctx.lineWidth=2.2*unit;trace();ctx.fillText(label,...at);
    }
    ctx.restore();
  }
  window.shipCFD3DMath={axisDirections,drawAxes,colour,scaled,nearHullScale,rotation,fitScale,triangulate,buffers,displayBuffers,softwarePrimitives,mirrorEligible,surfaceBounds,valueRange,softwareLimits,completeLimits};
  window.createShipCFD3D = (canvas, notify=()=>{}) => {
    let gl=null,context=null,program=null,locations,objects={},loaded=null,raw=null,frame=0,mode="webgl",reason="",observer=null,bound=false;
    // The views show the bow, at +x in the case's coordinates, on the left: the hull comes towards
    // the viewer in the oblique view, and the side view shows the outside of the simulated half.
    const BOW_LEFT=Math.PI,OBLIQUE=BOW_LEFT-.32;
    let yaw=OBLIQUE,pitch=.65,fitPose=[yaw,pitch],zoom=1,pan=[0,0],drag=null,disposed=false;
    let showEdges=true,mirrorEnabled=false,mirrorWanted=false;
    // The axes lie over the picture, since a WebGL canvas takes no text; a saved picture has them drawn in.
    const axes=canvas.parentNode?.append&&document.createElement?.("canvas"),axesContext=axes?.getContext?.("2d");
    if(axesContext){axes.className="view-axes";axes.setAttribute("aria-hidden","true");canvas.parentNode.append(axes);}
    function drawOverlay(dpr){
      if(!axesContext)return;
      const size=Math.round(AXES.box*dpr);
      if(axes.width!==size)axes.width=axes.height=size;
      axesContext.clearRect(0,0,size,size);
      if(loaded)drawAxes(axesContext,size/2,size/2,axisDirections(yaw,pitch),dpr);
    }
    // WebGL 1 requires matching varying and shared uniform precision in both shaders. The varyings take
    // the high precision wherever pixels have it, since a point can lie far beyond the ends of the scale.
    const vertex=precision=>`attribute vec3 position,normal,colour; uniform mat3 rotation; uniform vec2 scale,pan; uniform float depth; uniform mediump float lines; varying ${precision} vec3 rgb,n; void main(){vec3 p=rotation*position;gl_Position=vec4(p.xy*scale+pan,-p.z*depth-lines*.0001,1.);rgb=colour;n=rotation*normal;}`;
    const fragment=precision=>`precision ${precision} float; varying ${precision} vec3 rgb,n; uniform mediump float lines,field,opacity;
      vec3 scaled(float t,float bands){
        t=clamp(t,0.,1.);
        if(bands>0.)t=(min(bands-1.,floor(t*bands))+.5)/bands;
        t*=3.;
        vec3 a=vec3(.12,.23,.68),b=vec3(.08,.7,.82),c=vec3(.96,.86,.23),d=vec3(.78,.12,.12);
        return t<1.?mix(a,b,t):t<2.?mix(b,c,t-1.):mix(c,d,t-2.);
      }
      void main(){vec3 base=rgb.z<-.5?scaled(rgb.x,rgb.y):rgb;float light=.45+.55*abs(dot(normalize(n),normalize(vec3(.3,.5,1.))));gl_FragColor=vec4(lines>.5?vec3(.12,.19,.27):base*mix(light,1.,field),opacity);}`;
    function shader(type,source){const s=gl.createShader(type);if(!s)throw Error("Graphics shader allocation failed.");gl.shaderSource(s,source);gl.compileShader(s);if(!gl.getShaderParameter(s,gl.COMPILE_STATUS)){gl.deleteShader(s);throw Error("Graphics shader compilation failed.");}return s;}
    function release(){
      if(!gl)return;
      Object.values(objects).forEach(object=>gl.deleteBuffer(object));objects={};
      if(program)gl.deleteProgram(program);program=null;
    }
    function initialize(){
      let vs,fs;
      try {
        program=gl.createProgram();if(!program)throw Error("Graphics program allocation failed.");
        const precision=gl.getShaderPrecisionFormat?.(gl.FRAGMENT_SHADER,gl.HIGH_FLOAT)?.precision>0?"highp":"mediump";
        vs=shader(gl.VERTEX_SHADER,vertex(precision));fs=shader(gl.FRAGMENT_SHADER,fragment(precision));gl.attachShader(program,vs);gl.attachShader(program,fs);gl.linkProgram(program);
        if(!gl.getProgramParameter(program,gl.LINK_STATUS))throw Error("Graphics program linking failed.");
        locations={};["position","normal","colour"].forEach(n=>locations[n]=gl.getAttribLocation(program,n));["rotation","scale","pan","depth","lines","field","opacity"].forEach(n=>locations[n]=gl.getUniformLocation(program,n));
        ["positions","normals","colours","edges"].forEach(n=>{objects[n]=gl.createBuffer();if(!objects[n])throw Error("Graphics buffer allocation failed.");});
        gl.enable(gl.DEPTH_TEST);gl.depthFunc(gl.LEQUAL);gl.disable(gl.CULL_FACE);
      } finally {if(vs)gl.deleteShader(vs);if(fs)gl.deleteShader(fs);}
    }
    function info(){
      const selection=loaded?.section_edges?`${loaded.section_edges.toLocaleString()} actual waterplane mesh edges and ${(loaded.rendered_faces||0).toLocaleString()} hull polygons${loaded.mirrored?" including display reflection":""}. The section is cropped around the hull; no grid is invented or sampled.`:loaded?.scene||loaded?.mirrored?`${(loaded?.rendered_faces||0).toLocaleString()} display polygons${loaded?.mirrored?" including centreplane reflection (display only)":""}. ${loaded?.decimated?"Saved result surfaces retain their declared display reduction.":"No source faces were dropped."}${loaded?.wireframe?" The hull uses complete saved-edge wireframe where filled projection is unavailable.":""}`:loaded?.wireframe?("Saved-edge wireframe: all " + loaded.rendered_faces.toLocaleString() + " face perimeters; filled-face projection unavailable, so no faces were filled."):loaded?.decimated?`Approximate display: ${loaded.rendered_faces.toLocaleString()} triangles from ${loaded.input_faces.toLocaleString()} saved polygons. Small features and topology may change; do not assess mesh quality from this view.`:`All ${(loaded?.rendered_faces||0).toLocaleString()} patch faces shown; no display sampling.`;
      return {mode,wireframe:Boolean(loaded?.wireframe),mirrored:Boolean(loaded?.mirrored),message:mode==="software"?`Software 3D view — ${reason} Drag, zoom and pan still work. ${selection} Large patches can respond more slowly. Depth ordering is approximate where surfaces intersect.`:`Hardware 3D view. ${selection}`,rendered_faces:loaded?.rendered_faces||0,input_faces:loaded?.input_faces||0,decimated:loaded?.decimated||false,sampled:false,sample_stride:1,min:loaded?.min,max:loaded?.max,saved:loaded?.saved,unfilled:loaded?.unfilled||0,omitted:loaded?.omitted||0,unfilledReason:loaded?.unfilledReason||""};
    }
    function useSoftware(why){
      if(mode==="software")return;
      let next=canvas,ctx;
      try{ctx=canvas.getContext("2d",{alpha:false});}catch(_){ctx=null;}
      // A canvas that owns WebGL cannot also own a 2D context. Replace only
      // the display element, retaining its attributes and the saved geometry.
      if(!ctx){
        if(!canvas.parentNode||!canvas.cloneNode)throw Error("Neither graphics mode could open the view. Saved simulation files are unchanged.");
        next=canvas.cloneNode(false);ctx=next.getContext("2d",{alpha:false});
        if(!ctx)throw Error("Neither graphics mode could open the view. Saved simulation files are unchanged.");
        observer?.unobserve(canvas);canvas.parentNode.replaceChild(next,canvas);canvas=next;
        if(bound)bindEvents();observer?.observe(canvas);
      }
      release();gl=null;context=ctx;mode="software";reason=why;drag=null;
      canvas.dataset.renderer=mode;
      if(raw)loaded=displayBuffers(raw,softwareLimits,mirrorEnabled);
      notify(info().message);redraw();
    }
    function upload(){if(!loaded||mode!=="webgl")return;Object.keys(objects).forEach(n=>{gl.bindBuffer(gl.ARRAY_BUFFER,objects[n]);gl.bufferData(gl.ARRAY_BUFFER,loaded[n],gl.STATIC_DRAW);});}
    function drawHardware(width,height){
      gl.viewport(0,0,canvas.width,canvas.height);gl.clearColor(.94,.96,.98,1);gl.clear(gl.COLOR_BUFFER_BIT|gl.DEPTH_BUFFER_BIT);
      if(!loaded)return;
      const fit=fitScale(loaded.halfExtent,fitPose,width/height);gl.useProgram(program);gl.uniformMatrix3fv(locations.rotation,false,new Float32Array(rotation(yaw,pitch)));gl.uniform2f(locations.scale,fit*zoom*height/width,fit*zoom);gl.uniform2f(locations.pan,...pan);
      // A view fitted to part of its surfaces keeps the rest of them inside the depth range.
      gl.uniform1f(locations.depth,Math.min(.4,.98/(loaded.reach||1)));
      const groups=loaded.groups||[{start:0,count:loaded.positions.length/3,edgeStart:0,edgeCount:loaded.edges.length/3,opacity:1,field:Number(Number.isFinite(loaded.min)),wireframe:loaded.wireframe}];
      gl.blendFunc(gl.SRC_ALPHA,gl.ONE_MINUS_SRC_ALPHA);
      let waterDepth=false;
      for(const group of groups){
      gl.uniform1f(locations.lines,0);gl.uniform1f(locations.field,group.field);gl.uniform1f(locations.opacity,group.opacity);gl.depthMask(group.opacity===1);if(group.opacity<1)gl.enable(gl.BLEND);else gl.disable(gl.BLEND);
      [["position","positions"],["normal","normals"],["colour","colours"]].forEach(([a,b])=>{gl.bindBuffer(gl.ARRAY_BUFFER,objects[b]);gl.enableVertexAttribArray(locations[a]);gl.vertexAttribPointer(locations[a],3,gl.FLOAT,false,0,0);});
      // A fold or two overlapping display triangles can tint the same pixel
      // repeatedly. In the combined view first establish the nearest visible
      // water depth across both halves, keeping the opaque hull colour.
      // Edge inspection still shows the original transparent layers.
      const water=group.opacity<1&&raw.field==="z"&&!showEdges;
      if(water&&!waterDepth){
        gl.colorMask(false,false,false,false);gl.depthMask(true);
        gl.drawArrays(gl.TRIANGLES,group.start,loaded.positions.length/3-group.start);
        gl.colorMask(true,true,true,true);gl.depthMask(false);waterDepth=true;
      }
      if(!water){gl.enable(gl.POLYGON_OFFSET_FILL);gl.polygonOffset(1,1);}
      gl.drawArrays(gl.TRIANGLES,group.start,group.count);gl.disable(gl.POLYGON_OFFSET_FILL);
      if(showEdges||group.wireframe){gl.uniform1f(locations.lines,1);gl.bindBuffer(gl.ARRAY_BUFFER,objects.edges);gl.vertexAttribPointer(locations.position,3,gl.FLOAT,false,0,0);["normal","colour"].forEach(a=>{gl.disableVertexAttribArray(locations[a]);gl.vertexAttrib3f(locations[a],0,0,1);});gl.drawArrays(gl.LINES,group.edgeStart,group.edgeCount);}
      }
      gl.depthMask(true);gl.disable(gl.BLEND);
    }
    function drawSoftware(width,height,dpr){
      context.setTransform(dpr,0,0,dpr,0,0);context.fillStyle="#f0f5fa";context.fillRect(0,0,width,height);
      if(!loaded)return;
      const r=rotation(yaw,pitch),scale=fitScale(loaded.halfExtent,fitPose,width/height)*zoom*height/2;
      const primitives=softwarePrimitives(loaded.polygons,r,showEdges);
      context.lineWidth=.65;context.strokeStyle="#1f3045";context.lineJoin="round";
      const light=[.3,.5,1],lightLength=Math.hypot(...light);
      const trace=list=>{
        context.beginPath();list.forEach((p,i)=>{
          const x=p[0]*scale+(pan[0]+1)*width/2,y=-p[1]*scale+(1-pan[1])*height/2;
          if(i)context.lineTo(x,y);else context.moveTo(x,y);
        });context.closePath();
      };
      for(const {kind,face,points,normal,z} of primitives){
        const n=transform(r,normal),shade=(face.unlit??Number.isFinite(loaded.min))?1:.45+.55*Math.abs(n.reduce((sum,v,i)=>sum+v*light[i],0)/lightLength);
        context.globalAlpha=face.opacity??1;
        context.fillStyle=z?elevationPaint(context,points,z,scale,(pan[0]+1)*width/2,(1-pan[1])*height/2):`rgb(${face.colour.map(v=>Math.round(clamp(v*shade,0,1)*255)).join(",")})`;
        trace(points);
        if(kind==="stroke"){context.stroke();continue;}
        context.fill();
        // Neighbouring opaque faces meet without a light seam when no edges are drawn over them.
        if(!showEdges&&context.globalAlpha===1){context.save();context.strokeStyle=context.fillStyle;context.stroke();context.restore();}
      }
      context.globalAlpha=1;
    }
    function draw(){
      frame=0;if(disposed)return;
      const width=canvas.clientWidth,height=canvas.clientHeight;if(width<10||height<10)return;
      const dpr=Math.min(window.devicePixelRatio||1,2),w=Math.round(width*dpr),h=Math.round(height*dpr);
      if(canvas.width!==w)canvas.width=w;if(canvas.height!==h)canvas.height=h;
      if(mode==="software")drawSoftware(width,height,dpr);else drawHardware(width,height);
      drawOverlay(dpr);
    }
    const redraw=()=>{if(!frame&&!disposed)frame=requestAnimationFrame(draw);};
    // "home" is the view a surface opens in, which the Home key returns to.
    let home="iso";
    const reset=(view=home)=>{yaw=view==="iso"||view==="below"?OBLIQUE:BOW_LEFT;pitch=view==="top"?Math.PI/2:view==="side"?0:view==="below"?-.35:.65;fitPose=[yaw,pitch];zoom=1;pan=[0,0];redraw();};
    function bindEvents(){
      const target=canvas;
      target.addEventListener("pointerdown",event=>{if(![0,1,2].includes(event.button))return;event.preventDefault();target.focus();target.setPointerCapture(event.pointerId);drag={x:event.clientX,y:event.clientY,pan:event.shiftKey||event.button!==0};});
      target.addEventListener("pointermove",event=>{if(!drag)return;const dx=event.clientX-drag.x,dy=event.clientY-drag.y;if(drag.pan){pan[0]+=dx*2/target.clientWidth;pan[1]-=dy*2/target.clientHeight;}else{yaw+=dx*.008;pitch=clamp(pitch+dy*.008,-Math.PI/2,Math.PI/2);}drag.x=event.clientX;drag.y=event.clientY;redraw();});
      ["pointerup","pointercancel","lostpointercapture"].forEach(type=>target.addEventListener(type,()=>drag=null));
      target.addEventListener("contextmenu",event=>event.preventDefault());
      target.addEventListener("wheel",event=>{event.preventDefault();zoom=clamp(zoom*Math.exp(-clamp(event.deltaY,-400,400)*.0015),.15,40);redraw();},{passive:false});
      target.addEventListener("keydown",event=>{
        if(["+","=","-","_","Home","ArrowLeft","ArrowRight","ArrowUp","ArrowDown"].includes(event.key)){event.preventDefault();if(event.key==="Home")reset();else if(["+","=","-","_"].includes(event.key))zoom=clamp(zoom*(["+","="].includes(event.key)?1.2:1/1.2),.15,40);else{const x=event.key==="ArrowLeft"?-1:event.key==="ArrowRight"?1:0,y=event.key==="ArrowUp"?-1:event.key==="ArrowDown"?1:0;if(event.shiftKey){pan[0]+=x*.08;pan[1]-=y*.08;}else{yaw+=x*.08;pitch=clamp(pitch+y*.08,-Math.PI/2,Math.PI/2);}}redraw();}
      });
      target.addEventListener("webglcontextlost",event=>{
        event.preventDefault();if(mode!=="webgl"||disposed)return;
        try{useSoftware("The graphics context was interrupted.");}catch(error){notify(error.message);}
      });
    }
    try{gl=canvas.getContext("webgl",{alpha:false,antialias:true});if(gl)initialize();}catch(_){useSoftware("The graphics driver could not open the hardware view.");}
    if(!gl&&mode!=="software")useSoftware("Hardware graphics are unavailable.");
    canvas.dataset.renderer=mode;bindEvents();bound=true;observer=new ResizeObserver(redraw);observer.observe(canvas);
    return {
      setData:(data,{view="iso",mirror=false}={})=>{const next=displayBuffers(data,mode==="software"?softwareLimits:null,mirror);raw=data;loaded=next;home=view;mirrorEnabled=mirrorWanted=mirror;try{upload();}catch(_){useSoftware("The graphics driver could not load this surface.");}reset();return loaded;},
      // Another surface in the same place, keeping the camera: the frames of an animation.
      // The reflection asked for is kept from surface to surface, apart from whether each can be reflected:
      // one that cannot (it crosses y = 0) is drawn as it is, and the next that can is reflected again.
      replace:data=>{const reflect=mirrorWanted&&mirrorEligible(data),next=displayBuffers(data,mode==="software"?softwareLimits:null,reflect);raw=data;loaded=next;mirrorEnabled=reflect;try{upload();}catch(_){useSoftware("The graphics driver could not load this surface.");}redraw();return loaded;},
      mirror:value=>{if(!raw)return;const next=displayBuffers(raw,mode==="software"?softwareLimits:null,Boolean(value));loaded=next;mirrorEnabled=mirrorWanted=Boolean(value);try{upload();}catch(_){useSoftware("The graphics driver could not load this surface.");}reset();return loaded;},
      // What "replace" is asked to do with the surfaces that can be reflected; the view is not changed.
      wantMirror:value=>{mirrorWanted=Boolean(value);},
      clear:()=>{raw=null;loaded=null;redraw();},
      snapshot:()=>({raw,loaded,home,yaw,pitch,fitPose:[...fitPose],zoom,pan:[...pan],showEdges,mirrorEnabled,mirrorWanted,mode}),
      restore:saved=>{raw=saved.raw;loaded=saved.loaded;home=saved.home||"iso";yaw=saved.yaw;pitch=saved.pitch;fitPose=[...saved.fitPose];zoom=saved.zoom;pan=[...saved.pan];showEdges=saved.showEdges;mirrorEnabled=saved.mirrorEnabled;mirrorWanted=saved.mirrorWanted??saved.mirrorEnabled;if(saved.mode!==mode)loaded=displayBuffers(raw,mode==="software"?softwareLimits:null,mirrorEnabled);try{upload();}catch(_){useSoftware("The graphics driver could not restore this surface.");}redraw();return loaded;},
      // The view with its axes at the lower left, or at the upper left where the legend has that corner.
      picture:legend=>{
        draw();
        const out=axesContext&&loaded&&document.createElement("canvas"),ctx=out&&out.getContext("2d");
        if(!ctx)return canvas.toDataURL("image/png");
        const dpr=Math.min(window.devicePixelRatio||1,2),half=AXES.box/2+AXES.inset;
        out.width=canvas.width;out.height=canvas.height;ctx.drawImage(canvas,0,0);
        drawAxes(ctx,half*dpr,legend==="bottom-left"?half*dpr:out.height-(half+AXES.above-AXES.inset)*dpr,axisDirections(yaw,pitch),dpr);
        return out.toDataURL("image/png");
      },
      draw:redraw,reset,info,edges:value=>{showEdges=value;redraw();},zoom:factor=>{zoom=clamp(zoom*factor,.15,40);redraw();},
      close:()=>{disposed=true;observer.disconnect();release();raw=null;loaded=null;axes?.remove?.();}
    };
  };
})();

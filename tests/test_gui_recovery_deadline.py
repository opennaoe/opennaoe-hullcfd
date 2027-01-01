# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Execute real bridge requests against delayed responses with a virtual clock."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_recovery_survives_backend_budget_but_timeout_never_replays_a_job():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed to execute the local service bridge")
    script = r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
global.window={startShipCFD:b=>global.bridge=b};
global.location={hash:'',pathname:'/'};
global.sessionStorage={getItem:()=> 'synthetic-session'};
global.crypto=require('node:crypto').webcrypto;
let now=0,id=0;const timers=new Map(),requests=[];
global.setTimeout=(fn,delay)=>{timers.set(++id,{fn,at:now+delay});return id;};
global.clearTimeout=id=>timers.delete(id);
function advance(ms){now+=ms;for(const [id,t] of timers)if(t.at<=now){timers.delete(id);t.fn();}}
global.fetch=(path,options)=>new Promise((resolve,reject)=>{
  const request={path,body:options.body&&JSON.parse(options.body),resolve};requests.push(request);
  options.signal.addEventListener('abort',()=>{const e=Error('fixture deadline');e.name='AbortError';reject(e);});
});
vm.runInThisContext(fs.readFileSync('shipcfd/gui/static/local.js','utf8'));
const run={run_id:'a'.repeat(32),input_sha256:'b'.repeat(64)};
(async()=>{
  let finished=false;
  const first=bridge.job('recover',run).finally(()=>{finished=true;});
  advance(30001);await Promise.resolve();assert.equal(finished,false);
  advance(120000);await Promise.resolve();assert.equal(finished,false);
  requests[0].resolve({ok:true,json:async()=>({status:'finished',outcome:'interrupted'})});
  assert.equal((await first).status,'finished');assert.equal(timers.size,0);
  const second=bridge.job('recover',run);
  const rejected=assert.rejects(second,e=>e.transient===true&&e.message.includes('three minutes')&&e.message.includes('no new solve'));
  advance(180000);await rejected;assert.equal(requests.length,2);
  assert.notEqual(requests[0].body.request_id,requests[1].body.request_id);
  const stop=bridge.job('stop',run),stopError=assert.rejects(stop,e=>e.transient===true);
  advance(30000);await stopError;assert.equal(requests.length,3);
  const health=bridge.health(),healthError=assert.rejects(health,e=>e.transient===true);
  advance(1500);await healthError;assert.equal(requests.length,4);
  assert.equal(timers.size,0);
  process.stdout.write(JSON.stringify({passed:true}));
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    result = subprocess.run(
        [node, "-e", script], cwd=ROOT, capture_output=True, text=True,
        check=True, timeout=15,
    )
    assert json.loads(result.stdout) == {"passed": True}

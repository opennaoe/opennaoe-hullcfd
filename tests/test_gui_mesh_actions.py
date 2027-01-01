# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""A lost preparation response must not create a second set of cases on retry."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("failure", ["network", "timeout", "server", "validation"])
@pytest.mark.parametrize("mode", ["manual", "automatic"])
def test_preparation_retry_reuses_uncertain_request(failure, mode):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed to execute the local service bridge")
    script = r"""
const assert=require('node:assert/strict');
const fs=require('node:fs'),vm=require('node:vm');
global.window={startShipCFD:b=>global.bridge=b};
global.location={hash:'',pathname:'/'};
global.sessionStorage={getItem:()=> 'synthetic-session'};
global.crypto=require('node:crypto').webcrypto;
const failure=process.argv[1], mode=process.argv[2], requests=[];
let first=true, stateRevision='initial';
global.fetch=async(path,options)=>{
  if(path.endsWith('/state?wait_for_results=0'))return {ok:true,json:async()=>({revision:stateRevision})};
  const body=JSON.parse(options.body);requests.push(body);
  if(first){
    first=false;stateRevision='saved-before-response';
    if(failure==='network')throw new TypeError('Synthetic connection loss');
    if(failure==='timeout'){const e=Error('Synthetic timeout');e.name='AbortError';throw e;}
    return {ok:false,status:failure==='server'?500:422,json:async()=>({error:'Synthetic refusal'})};
  }
  return {ok:true,json:async()=>({revision:'saved-before-response',runs:[{run_id:'same-saved-case'}]})};
};
vm.runInThisContext(fs.readFileSync('shipcfd/gui/static/local.js','utf8'));
(async()=>{
  await bridge.state();
  await assert.rejects(bridge.prepare({mesh_preset:'fine-fs-coarse',process_mode:mode,n_cores:1}));
  await bridge.state();
  const result=await bridge.prepare({mesh_preset:'fine-fs-coarse',process_mode:mode,n_cores:mode==='automatic'?2:1});
  assert.equal(result.runs[0].run_id,'same-saved-case');
  assert.equal(requests.length,2);
  if(failure==='validation'){
    assert.notEqual(requests[0].request_id,requests[1].request_id);
    assert.equal(requests[1].expected_revision,'saved-before-response');
  }else assert.deepEqual(requests[1],requests[0]);
  await bridge.prepare({mesh_preset:'extra-fine'});
  assert.notEqual(requests[2].request_id,requests[1].request_id);
  assert.equal(requests[2].expected_revision,'saved-before-response');
  process.stdout.write(JSON.stringify({passed:true}));
})().catch(error=>{console.error(error);process.exitCode=1;});
"""
    result = subprocess.run(
        [node, "-e", script, failure, mode], cwd=ROOT, text=True,
        capture_output=True, check=True, timeout=15,
    )
    assert json.loads(result.stdout) == {"passed": True}

# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Loopback continuation routing and readable startup failure; no CFD execution."""

import json
from types import SimpleNamespace

import pytest

from shipcfd.gui.__main__ import main
from shipcfd.local_jobs import JobError
from tests.test_local_gui import authorized, http

pytest_plugins = ("tests.test_local_gui",)


@pytest.mark.parametrize("route,method", [("continuation-preview","continuation_preview"),
                                         ("continue-solve","continue_saved")])
def test_continuation_routes_keep_auth_and_forward_only_to_owned_service(service, monkeypatch, route, method):
    seen = []
    result = {"can_continue":False,"reason":"Synthetic blocked checkpoint","next_action":"recover"}
    if route == "continue-solve":
        # This routing-only stub publishes no cases. The storage hook receives
        # the same run-list shape as a real continuation response.
        result = {"revision": None, "runs": []}
    def called(body):
        seen.append(body)
        return result
    monkeypatch.setattr(service.execution,method,called)
    body = {"run_id":"a"*32,"input_sha256":"b"*64}
    unauth = {"Origin":service.origin,"Content-Type":"application/json"}
    assert http(service,"/api/v1/"+route,method="POST",body=json.dumps(body),headers=unauth)[0] == 401
    assert seen == []
    code,_,raw = http(service,"/api/v1/"+route,method="POST",body=json.dumps(body),headers=authorized(service))
    assert code == 200 and json.loads(raw)==result
    assert seen == [body]


@pytest.mark.parametrize("route", ["continuation-preview","continue-solve"])
def test_continuation_rejects_unrecognised_requests(service, route):
    code,_,raw = http(service,"/api/v1/"+route,method="POST",body='{"path":"../../personal"}',headers=authorized(service))
    assert code == 422
    assert "error" in json.loads(raw)


def test_busy_job_workspace_is_a_readable_startup_error_and_releases_gui_lock(monkeypatch, capsys):
    closed=[]
    workspace=SimpleNamespace(close=lambda:closed.append(True))
    monkeypatch.setattr("shipcfd.gui.__main__.PreparationWorkspace",lambda _:workspace)
    monkeypatch.setattr("shipcfd.gui.__main__.NativeRuntime",lambda **_:None)
    def busy(*args,**kwargs):
        raise JobError("another worker owns this job workspace")
    monkeypatch.setattr("shipcfd.gui.__main__.Server",busy)
    assert main(["--no-browser"]) == 1
    message=capsys.readouterr().err
    assert "Saved cases and results are retained" in message
    assert "Traceback" not in message and closed==[True]

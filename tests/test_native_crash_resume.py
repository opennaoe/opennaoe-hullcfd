# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Real killed service and guardian children, synthetic OpenFOAM utilities."""

import hashlib
import json
import os
import subprocess
import sys
import time

import pytest
import yaml

from shipcfd.local_jobs import JobError, LocalJobs
from shipcfd.run_record import prepare_run
from tests.test_native_runtime import eventually

pytest_plugins = ("tests.test_native_runtime",)


@pytest.mark.parametrize(
    "corrupt", [None, "mesh", "receipt", "request", "stale_receipt", "fields", "missing_fields_proof", "owner", "missing_time", "invalid_field_sha", "no_fields_invalid_sha", "list_result", "list_receipt"]
)
def test_killed_service_recovers_only_guardian_sealed_unchanged_checkpoint(
    native, runtime_environment, config_path, tmp_path, corrupt
):
    data = yaml.safe_load(config_path.read_text())
    data["mesh"]["preset"] = "fine-fs-coarse"
    config_path.write_text(yaml.safe_dump(data))
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    prior_receipt = None
    if corrupt == "stale_receipt":
        earlier_root = tmp_path / "earlier"
        earlier = prepare_run(config_path, "wigley", 0, earlier_root / "runs")
        with LocalJobs(earlier_root, native, runner_identity=native.identity) as queue:
            queue.submit(
                earlier,
                expected_sha256=hashlib.sha256(earlier.read_bytes()).hexdigest(),
                key="earlier",
                until="solve",
            )
            queue.run_next()
            done = queue.run_next()
            assert done["outcome"] == "completed"
            prior_receipt = (
                earlier_root / done["active_attempt"] / "native-mesh-receipt.json"
            ).read_bytes()
    program = """import json,sys,time
from pathlib import Path
root=Path(sys.argv[1])
started=time.monotonic()
def ready(phase):
    temporary=root/('ready-'+phase+'.tmp')
    temporary.write_text(json.dumps({'phase':phase,'elapsed_seconds':time.monotonic()-started}))
    temporary.replace(root/('ready-'+phase+'.json'))
ready('python')
from shipcfd.local_jobs import LocalJobs
from shipcfd.native_runtime import NativeRuntime
ready('imports')
runtime = NativeRuntime(enabled=True)
assert runtime.info['preflight_passed'], runtime.info['detail']
ready('runtime')
with LocalJobs(Path(sys.argv[1]), runtime, runner_identity=runtime.identity) as queue:
    queue.submit(Path(sys.argv[2]), expected_sha256=sys.argv[3], key='killed-service', until='solve')
    assert queue.run_next()['status'] == 'queued'
    ready('mesh')
    queue.run_next()
"""
    child = subprocess.Popen(
        [sys.executable, "-c", program, str(tmp_path), str(path), digest],
        env={**runtime_environment, "CFD_HOLD": "1", "CFD_WRITE_CHECKPOINT": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    def wait_for_service(predicate, phase):
        # Imports, twelve preflight utility launches, mesh and solver setup
        # are separate fixture preparation stages. A single aggregate 15-second
        # deadline can kill a progressing service before the test begins.
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if predicate():
                return
            if child.poll() is not None:
                output, errors = child.communicate()
                pytest.fail(
                    f"Test service exited {child.returncode} during {phase}: "
                    f"stdout={output.decode(errors='replace')!r}; "
                    f"stderr={errors.decode(errors='replace')!r}"
                )
            time.sleep(0.025)
        progress = [json.loads(p.read_text()) for p in sorted(tmp_path.glob('ready-*.json'))]
        pytest.fail(f"Test service did not reach {phase} within its 15-second phase limit; completed={progress}")

    try:
        for phase in ('python', 'imports', 'runtime', 'mesh'):
            wait_for_service(lambda phase=phase: (tmp_path / f'ready-{phase}.json').is_file(), phase)
        wait_for_service(
            lambda: list((path.parent / "solve").glob("*/case/solver.started")),
            'solver readiness',
        )
        attempt = next(
            (path.parent / "solve").glob("*/case/solver.started")
        ).parent.parent
        assert (attempt / "native-mesh-receipt.json").is_file()
        # Only this test-owned service PID is killed. Its guardian must reap
        # every owned solver child before the queue can be recovered.
        solver_pid = int((attempt / "case/solver.started").read_text())
        child.kill()
        child.communicate(timeout=15)
        eventually(lambda: (attempt / "native-result.json").is_file(), 15)
        assert (
            json.loads((attempt / "native-result.json").read_text())[
                "processes_stopped"
            ]
            is True
        )
        proof = json.loads((attempt / "native-fields.json").read_text())
        assert proof["processes_stopped"] is True
        assert any(entry["path"] == "1/U" for entry in proof["entries"])
        with pytest.raises(ProcessLookupError):
            os.kill(solver_pid, 0)
        if corrupt == "mesh":
            (attempt / "case/constant/polyMesh/points").write_text(
                "changed after guarded initialization"
            )
        elif corrupt == "receipt":
            receipt = json.loads((attempt / "native-mesh-receipt.json").read_text())
            receipt["accepted_mesh_sha256"] = "0" * 64
            (attempt / "native-mesh-receipt.json").write_text(json.dumps(receipt))
        elif corrupt == "request":
            request_path = attempt / "request.json"
            request_path.write_bytes(request_path.read_bytes() + b"\n")
        elif corrupt == "stale_receipt":
            (attempt / "native-mesh-receipt.json").write_bytes(prior_receipt)
        elif corrupt == "fields":
            (attempt / "case/1/U").write_text("edited but complete saved field\n***** //\n")
        elif corrupt == "missing_fields_proof":
            (attempt / "native-fields.json").unlink()
        elif corrupt == "owner":
            (attempt / "native-owner.json").write_text("{}")
        elif corrupt == "missing_time":
            import shutil
            shutil.rmtree(attempt / "case/1")
        elif corrupt in {"invalid_field_sha", "no_fields_invalid_sha"}:
            if corrupt == "no_fields_invalid_sha":
                import shutil
                shutil.rmtree(attempt / "case/1")
            native_result = attempt / "native-result.json"
            data = json.loads(native_result.read_text())
            data["fields_proof_sha256"] = {"malformed": True}
            native_result.write_text(json.dumps(data))
        elif corrupt == "list_result":
            (attempt / "native-result.json").write_text("[]")
        elif corrupt == "list_receipt":
            (attempt / "native-mesh-receipt.json").write_text("[]")
        with LocalJobs(tmp_path, native, runner_identity=native.identity) as queue:
            state = queue.snapshot()[0]
            assert state["status"] == "recovery_required"
            assert queue.get(state["job_id"])["result"].get("mesh_proof_sha256") is None
            recovered = queue.resolve_interrupted(
                state["job_id"],
                processes_confirmed_absent=True,
                note="Test verified its own service and solver PIDs exited; guardian confirmed all children stopped",
            )
            if corrupt:
                assert recovered["result"]["checkpoint"] == "unavailable"
                with pytest.raises(JobError, match="No verified complete saved write"):
                    queue.continue_solve(
                        state["job_id"], expected_sha256=digest, key="continue"
                    )
            else:
                assert recovered["result"]["checkpoint"] == "available"
                assert recovered["resume_candidate"]["checkpoint"]["time"] == 1
                queue.continue_solve(
                    state["job_id"], expected_sha256=digest, key="continue"
                )
                done = queue.run_next()
                assert done["outcome"] == "completed"
                assert done["accepted_mesh"] == state["accepted_mesh"]
                assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=15)

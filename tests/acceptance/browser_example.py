# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Prepare the exact example served to the browser in a disposable test workspace."""
import argparse
import base64
import hashlib
import json
import re
from pathlib import Path
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
import uuid


def check_browser_example(url):
    parsed = urlsplit(url)
    assert parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and parsed.port
    assert parsed.fragment.startswith("session=")
    base = f"{parsed.scheme}://{parsed.netloc}"
    headers = {"Authorization": "Bearer " + parsed.fragment.removeprefix("session="),
               "Origin": base, "Content-Type": "application/json"}
    with urlopen(Request(base + "/", headers=headers), timeout=15) as response:
        page = response.read().decode("utf-8")
    example, _ = json.JSONDecoder().raw_decode(re.split(r"window\.shipcfdExample\s*=\s*", page, maxsplit=1)[1])
    hull = example.encode("utf-8")
    with urlopen(Request(base + "/api/v1/state", headers=headers), timeout=15) as response:
        state = json.load(response)
    assert not state["runs"], "Acceptance must use a fresh disposable workspace"
    form = {"filename": "wigley-example.obj", "hull_base64": base64.b64encode(hull).decode(),
            "units_to_metres": 1, "scale_denominator": 1, "orientation": "bow_at_x0_aft",
            "draught": 0.625, "length": 10, "rho": 1000, "nu": 1e-6,
            "fn_sweep": [0.2181, 0.2184], "mesh_preset": "coarse", "n_cores": 1,
            "end_time": 10, "write_interval": 1}
    body = json.dumps({"request_id": uuid.uuid4().hex,
                       "expected_revision": state["revision"], "input": form}).encode()
    start = time.monotonic()
    with urlopen(Request(base + "/api/v1/prepare", data=body, headers=headers), timeout=120) as response:
        result = json.load(response)
    assert [run["Fn"] for run in result["runs"]] == form["fn_sweep"]
    assert all(run["execution"] == "not_started" for run in result["runs"])
    return {"schema": "shipcfd.browser-example-acceptance/1", "passed": True,
            "prepared_runs": len(result["runs"]), "browser_example_sha256": hashlib.sha256(hull).hexdigest(),
            "browser_example_bytes": len(hull), "preparation_seconds": round(time.monotonic() - start, 2),
            "solver_executed": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    session = json.loads(args.session.read_text(encoding="utf-8-sig"))
    result = check_browser_example(session["url"])
    args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result))

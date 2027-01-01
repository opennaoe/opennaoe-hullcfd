# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Frozen runs retain the exact lock bytes bound to their software identity."""

import hashlib
import json
from pathlib import Path

import pytest

from shipcfd.run_record import RunRecordError, load_run_record, prepare_run
from tests.test_run_record import config_path  # noqa: F401


def test_dependency_locks_are_frozen_and_mutation_rejected(config_path, tmp_path):  # noqa: F811
    record = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    data = json.loads(record.read_text())
    root = Path(__file__).resolve().parents[1]
    for name in ("requirements-runtime.lock", "requirements-dev.lock"):
        frozen = record.parent / "inputs/software" / name
        assert frozen.read_bytes() == (root / name).read_bytes()
        identity = next(
            x for x in data["software"]["source_files"] if x["path"] == name
        )
        assert hashlib.sha256(frozen.read_bytes()).hexdigest() == identity["sha256"]
    frozen.chmod(0o644)
    frozen.write_text("changed")
    with pytest.raises(RunRecordError):
        load_run_record(record)

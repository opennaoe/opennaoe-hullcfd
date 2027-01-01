# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Structural recovery and stop-advice regressions; no physical CFD claim."""

import hashlib
import io
import json
import os
import shutil
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from shipcfd import native_worker
from shipcfd.foam_checkpoint import FieldReadError, _Reader
from shipcfd.gui.stop_advice import force_stop_advice
from shipcfd.post import PostProcessingError, _convergence_check
from shipcfd.solve_resume import (
    continuation_paths,
    inspect_checkpoint,
    prepare_continuation,
)
from tests._foam_fields import foam_header, saved_field_text, write_restart_mesh


class StoppedWriteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def case(self, cores=1):
        case = self.root / ("case-" + str(cores))
        (case / "0.orig").mkdir(parents=True)
        for name in ("U", "alpha.water", "p_rgh", "k", "omega", "nut"):
            (case / "0.orig" / name).write_text(saved_field_text(name, "0"))
        parents = [case / f"processor{i}" for i in range(cores)] if cores > 1 else [case]
        for parent in parents:
            write_restart_mesh(parent)
            for name in ("0.2", "0.25"):
                folder = parent / name
                folder.mkdir()
                for field in (case / "0.orig").iterdir():
                    (folder / field.name).write_text(saved_field_text(field.name, name))
                (folder / "rAU").write_text(self.rau(name))
                (folder / "uniform").mkdir()
                (folder / "uniform/time").write_text(
                    foam_header("time", "dictionary", name + "/uniform")
                    + f'value {name}; name "{name}"; index {round(float(name)/.002)}; deltaT .002; deltaT0 .002;\n'
                )
            partial = parent / "0.256"
            partial.mkdir()
            (partial / "U").write_text("interrupted incomplete field")
        (case / "system").mkdir()
        (case / "system/controlDict").write_text("startFrom startTime;\nstopAt endTime;\nendTime 2;\nwriteInterval .05;\n")
        return case, parents

    @staticmethod
    def rau(name):
        return saved_field_text("rAU", name).replace("[0 0 0 0 0 0 0]", "[-1 3 1 0 0 0 0]")

    def forces(self, case, times, start="0", *, mtime=None):
        path = case / "postProcessing/forces" / start / "force.dat"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"{t:.12g} (1 0 0) (1 0 0) (0 0 0)\n" for t in times))
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def test_valid_rau_recovers_previous_complete_serial_write(self):
        case, _ = self.case()
        checkpoint = inspect_checkpoint(case, 1)
        self.assertEqual(checkpoint["time"], .25)
        self.assertEqual(checkpoint["quarantine"], ["0.256"])
        self.assertIn("0.25/rAU", [f["path"] for f in checkpoint["fields"]])

    def test_valid_rau_recovers_every_parallel_rank(self):
        case, _ = self.case(2)
        checkpoint = inspect_checkpoint(case, 2)
        self.assertEqual(checkpoint["time_names"], ["0.25", "0.25"])
        self.assertEqual(sum(f["path"].endswith("/rAU") for f in checkpoint["fields"]), 2)

    def test_binary_rau_requires_exact_dimensions_count_and_finite_values(self):
        case, parents = self.case()
        field = parents[0] / "0.25/rAU"
        prefix = foam_header("rAU", "volScalarField", "0.25", binary=True).encode() + b"dimensions [-1 3 1 0 0 0 0]; internalField nonuniform List<scalar> 2("
        suffix = b"); boundaryField { hull { type zeroGradient; } }\n"
        field.write_bytes(prefix + struct.pack("<2d", .001, .002) + suffix)
        self.assertEqual(inspect_checkpoint(case, 1)["time"], .25)
        field.write_bytes(prefix + struct.pack("<2d", .001, float("nan")) + suffix)
        self.assertEqual(inspect_checkpoint(case, 1)["time"], .2)
        field.write_bytes(prefix + struct.pack("<d", .001) + suffix)
        self.assertEqual(inspect_checkpoint(case, 1)["time"], .2)

    def test_wrong_rau_dimensions_keep_older_write_and_report_the_file(self):
        case, _ = self.case()
        (case / "0.25/rAU").write_text(saved_field_text("rAU", "0.25"))
        reasons = []
        self.assertEqual(inspect_checkpoint(case, 1, diagnostics=reasons)["time"], .2)
        self.assertTrue(any(r["path"] == "0.25/rAU" and "dimensions" in r["reason"] for r in reasons))

    def test_unsupported_extra_field_is_not_silently_accepted(self):
        case, _ = self.case()
        (case / "0.25/arbitrary").write_text(saved_field_text("arbitrary", "0.25"))
        reasons = []
        self.assertEqual(inspect_checkpoint(case, 1, diagnostics=reasons)["time"], .2)
        self.assertTrue(any("arbitrary" in r["path"] for r in reasons))

    def test_missing_rank_field_uses_earlier_complete_write(self):
        case, parents = self.case(2)
        (parents[1] / "0.25/U").unlink()
        reasons = []
        self.assertEqual(inspect_checkpoint(case, 2, diagnostics=reasons)["time"], .2)
        self.assertTrue(any("processor1/0.25" == r["path"] and "U" in r["reason"] for r in reasons))

    def test_verification_timeout_is_not_reported_as_no_checkpoint(self):
        case, _ = self.case()
        def limit():
            raise TimeoutError("synthetic read budget exhausted")
        with self.assertRaises(TimeoutError):
            inspect_checkpoint(case, 1, limit)

    def test_continuation_copy_starts_at_point25_and_preserves_source(self):
        case, _ = self.case(2)
        self.forces(case, np.arange(128) * .002)
        before = {p.relative_to(case).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in case.rglob("*") if p.is_file()}
        checkpoint = inspect_checkpoint(case, 2)
        target = self.root / "continued"
        for source in continuation_paths(case, checkpoint):
            dest = target / source.relative_to(case)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest)
        prepare_continuation(target, checkpoint, "a" * 32, end_time=2, write_interval=.05)
        self.assertIn("startFrom latestTime;", (target / "system/controlDict").read_text())
        self.assertEqual(inspect_checkpoint(target, 2)["time"], .25)
        after = {p.relative_to(case).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in case.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertTrue((case / "processor1/0.256/U").exists())
        copied = target / "postProcessing/forces/0/force.dat"
        self.assertLessEqual(max(float(l.split()[0]) for l in copied.read_text().splitlines()), .25)

    def test_large_binary_chunks_preserve_extrema_and_reject_internal_nan(self):
        values = [float(i) for i in range(50000)]
        def reader(numbers):
            stream = io.BufferedReader(io.BytesIO(str(len(numbers)).encode() + b"(" + struct.pack("<" + str(len(numbers)) + "d", *numbers) + b")"))
            r = _Reader(stream);r.binary = True
            return r.typed_list("scalar")
        parsed = reader(values)
        self.assertEqual((parsed.minimum, parsed.maximum, parsed.count), (0, 49999, 50000))
        values[20000] = float("nan")
        with self.assertRaises(FieldReadError):
            reader(values)

    def test_force_warning_reproduces_69_of_100_at_point254(self):
        case, _ = self.case();times = np.linspace(0, .254, 137)
        self.forces(case, times)
        advice = force_stop_advice(case)
        self.assertEqual((advice["sample_count"], advice["window_start_s"], advice["last_force_time_s"]), (69, .127, .254))
        self.assertEqual(advice["status"], "insufficient")
        with self.assertRaisesRegex(PostProcessingError, "69 samples"):
            _convergence_check(times, np.ones(len(times)))

    def test_exactly_100_matches_the_analysis_sample_gate(self):
        case, _ = self.case();times = np.arange(199) * .002
        self.forces(case, times)
        advice = force_stop_advice(case)
        self.assertEqual((advice["status"], advice["sample_count"]), ("ready", 100))
        self.assertEqual(_convergence_check(times, np.ones(len(times)))[4], 100)

    def test_explicit_averaging_start_is_counted_from_raw_samples(self):
        case, _ = self.case();self.forces(case, np.linspace(0, .254, 137))
        self.assertEqual(force_stop_advice(case, t_start=.2)["sample_count"], 29)

    def test_partial_force_line_is_not_counted(self):
        case, _ = self.case();path = self.forces(case, np.linspace(0, .254, 137))
        with path.open("a") as stream:
            stream.write("0.256 (1 0")
        self.assertEqual(force_stop_advice(case)["sample_count"], 69)

    def test_restart_samples_use_the_same_truncation_as_analysis(self):
        case, _ = self.case();self.forces(case, np.arange(301) * .001, mtime=100)
        self.forces(case, np.arange(251, 281) * .001, start="0.25", mtime=200)
        advice = force_stop_advice(case)
        self.assertEqual(advice["last_force_time_s"], .28)
        self.assertEqual(advice["sample_count"], 141)

    def test_ambiguous_restart_warns_instead_of_claiming_ready(self):
        case, _ = self.case();self.forces(case, [0, .2, .3], mtime=100)
        self.forces(case, [.25, .26], start="0.25", mtime=100)
        self.assertEqual(force_stop_advice(case)["status"], "unavailable")

    def test_quick_check_limit_is_advisory_and_never_changes_force_files(self):
        case, _ = self.case();path = self.forces(case, np.arange(199) * .002);before = path.read_bytes()
        with patch("shipcfd.gui.stop_advice.MAX_ADVICE_BYTES", 10):
            self.assertEqual(force_stop_advice(case)["status"], "unavailable")
        self.assertEqual(path.read_bytes(), before)

    def test_linked_force_tree_is_not_read(self):
        case, _ = self.case();foreign = self.root / "foreign";foreign.mkdir()
        (case / "postProcessing").mkdir();(case / "postProcessing/forces").symlink_to(foreign, target_is_directory=True)
        self.assertEqual(force_stop_advice(case)["status"], "unavailable")

    def test_invalid_selected_start_is_not_reported_ready(self):
        case, _ = self.case();self.forces(case, [0, .1, .2])
        for value in (-1, .3, float("nan"), True):
            with self.subTest(value=value):
                self.assertEqual(force_stop_advice(case, t_start=value)["status"], "unavailable")

    def guardian_check(self, elapsed):
        case, _ = self.case();directory = self.root / "guardian";directory.mkdir();request = directory / "native-request.json"
        request.write_text(json.dumps({"case": str(case), "parent_pid": os.getppid(), "commands": [{"seal_mesh": {"input_request_sha256": "a" * 64, "accepted_mesh_sha256": "b" * 64}}, {"argv": ["must-not-run"]}]}))
        clock = [0];write = native_worker.write_json;seal = native_worker.seal_solver_fields
        def write_receipt(path, data):
            write(path, data)
            if path.name == "native-mesh-receipt.json":
                (directory / "native-stop").write_text("stop")
        def seal_after_slow_io(path, result, check):
            clock[0] = elapsed;check()
            return seal(path, result, check)
        with patch.object(native_worker.ctypes, "CDLL") as library, patch.object(native_worker.signal, "signal"), patch.object(native_worker, "cleanup", return_value=True), patch.object(native_worker, "write_json", side_effect=write_receipt), patch.object(native_worker, "seal_solver_fields", side_effect=seal_after_slow_io), patch.object(native_worker.time, "monotonic", side_effect=lambda: clock[0]):
            library.return_value.prctl.return_value = 0
            self.assertEqual(native_worker.main(request), 0)
        return json.loads((directory / "native-result.json").read_text()), case, directory

    def test_cancelled_guardian_keeps_the_full_60_second_verification_budget(self):
        result, case, directory = self.guardian_check(6)
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["fields_verification"], "verified")
        self.assertEqual(result["fields_proof_sha256"], hashlib.sha256((directory / "native-fields.json").read_bytes()).hexdigest())
        self.assertTrue((case / "0.25/U").is_file())

    def test_guardian_timeout_retains_fields_and_marks_verification_pending(self):
        result, case, directory = self.guardian_check(61)
        self.assertEqual(result["fields_verification"], "pending")
        self.assertTrue(result["processes_stopped"])
        self.assertTrue((case / "0.25/rAU").exists())
        self.assertFalse((directory / "native-fields.json").exists())


if __name__ == "__main__":
    unittest.main()

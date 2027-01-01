# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Tests for shipcfd.clean_case (safe, audited case cleanup).

Dry-run by default; DELETE/ARCHIVE plan built as an explicit list so anything
unmatched is kept by construction. All fixtures are synthesized fake cases.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from shipcfd.clean_case import INIT_MARKER, build_plan, main


def _make_case(root: Path) -> Path:
    """Build a fake OpenFOAM case tree exercising every rule and edge case."""
    case = root / "kcs_case"
    files = [
        "system/controlDict",
        "constant/polyMesh/f",
        "constant/triSurface/hull.stl",
        "0.orig/U",
        "0/U",
        "3.5/U",
        "60/U",
        "processor0/0/U",
        "processor0/constant/f",
        "processor0/100/U",
        "processor1/0/U",
        "processor1/4000/U",
        "postProcessing/forces/0/force.dat",
        "log.interFoam_x",
        "log.slurm.123",
        "dynamicCode/f",
        "VTK/f",
        "run_solve_collar.sh",
    ]
    for rel in files:
        p = case / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"content:{rel}\n")
    return case


def _snapshot(root: Path) -> dict[str, str | None]:
    """Map every path under ``root`` to its file-hash (dirs -> None)."""
    snap: dict[str, str | None] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for d in dirnames:
            rel = os.path.relpath(os.path.join(dirpath, d), root)
            snap[rel + "/"] = None
        for f in filenames:
            fp = Path(dirpath) / f
            rel = os.path.relpath(fp, root)
            snap[rel] = hashlib.sha256(fp.read_bytes()).hexdigest()
    return snap


def _precleans(case: Path) -> list[Path]:
    return sorted(case.glob("preclean_*"))


# ---------------------- (a) dry-run is a no-op ---------------------


def test_dry_run_leaves_tree_byte_identical(tmp_path, capsys):
    case = _make_case(tmp_path)
    before = _snapshot(case)

    rc = main([str(case)])  # no --yes -> dry-run
    assert rc == 0

    assert _snapshot(case) == before
    out = capsys.readouterr().out
    assert "DRY-RUN" in out
    # Banner shown in dry-run too.
    assert "active SLURM job" in out


# ---------------------- (b) execute: delete + archive --------------


def test_execute_deletes_exact_set_and_archives(tmp_path):
    case = _make_case(tmp_path)
    rc = main([str(case), "--yes"])
    assert rc == 0

    # Deleted exactly these.
    assert not (case / "3.5").exists()
    assert not (case / "60").exists()
    assert not (case / "processor0" / "100").exists()
    assert not (case / "processor1" / "4000").exists()
    assert not (case / "dynamicCode").exists()
    assert not (case / "VTK").exists()

    # postProcessing + both logs moved into a single preclean_*/ intact.
    assert not (case / "postProcessing").exists()
    assert not (case / "log.interFoam_x").exists()
    assert not (case / "log.slurm.123").exists()
    pre = _precleans(case)
    assert len(pre) == 1
    arch = pre[0]
    assert (arch / "postProcessing" / "forces" / "0" / "force.dat").is_file()
    assert (
        arch / "postProcessing" / "forces" / "0" / "force.dat"
    ).read_text() == "content:postProcessing/forces/0/force.dat\n"
    assert (arch / "log.interFoam_x").is_file()
    assert (arch / "log.slurm.123").is_file()

    # Survivors.
    for rel in (
        "0",
        "0.orig",
        "system",
        "constant",
        "processor0/0",
        "processor0/constant",
        "processor1/0",
        "run_solve_collar.sh",
    ):
        assert (case / rel).exists(), rel


def test_init_marker_kept_with_the_initialised_fields(tmp_path):
    """processor*/0 holds the initialised fields and is kept, so the solve
    script's marker is kept too (a re-solve must not re-initialise)."""
    case = _make_case(tmp_path)
    marker = case / INIT_MARKER
    marker.write_text("initialised by job 1\n")
    plan = build_plan(case)
    assert (marker, "initialisation marker (processor*/0 kept)") in plan.kept
    assert all(a.path != marker for a in plan.actions)
    assert main([str(case), "--yes"]) == 0
    assert marker.is_file()
    assert (case / "processor0" / "0").is_dir()


# ---------------------- (c) --no-archive deletes instead ----------


def test_no_archive_deletes_pp_and_logs_without_preclean(tmp_path):
    case = _make_case(tmp_path)
    rc = main([str(case), "--yes", "--no-archive"])
    assert rc == 0

    assert not (case / "postProcessing").exists()
    assert not (case / "log.interFoam_x").exists()
    assert not (case / "log.slurm.123").exists()
    assert _precleans(case) == []  # no archive dir created
    # Deletes still happened; the kept entries are still there.
    assert not (case / "60").exists()
    assert (case / "0").exists()
    assert (case / "run_solve_collar.sh").exists()


# ---------------------- (d) not-a-case aborts, touches nothing -----


def test_missing_controldict_aborts_and_touches_nothing(tmp_path, capsys):
    case = tmp_path / "not_a_case"
    (case / "constant").mkdir(parents=True)  # constant present, controlDict absent
    (case / "60" / "U").parent.mkdir(parents=True)
    (case / "60" / "U").write_text("x")
    before = _snapshot(case)

    rc = main([str(case)])
    assert rc == 1
    assert "controlDict" in capsys.readouterr().err
    assert _snapshot(case) == before  # nothing touched


# ---------------------- (e) decimal dir + "0" survivor ------------


def test_decimal_dir_deleted_and_zero_kept_all_modes(tmp_path):
    # dry-run: both are kept.
    case = _make_case(tmp_path / "a")
    main([str(case)])
    assert (case / "3.5").exists() and (case / "0").exists()

    # execute: 3.5 (value > 0) deleted, "0" kept.
    case = _make_case(tmp_path / "b")
    main([str(case), "--yes"])
    assert not (case / "3.5").exists()
    assert (case / "0").exists()

    # execute --no-archive: same — "0" kept, 3.5 gone.
    case = _make_case(tmp_path / "c")
    main([str(case), "--yes", "--no-archive"])
    assert not (case / "3.5").exists()
    assert (case / "0").exists()


# ---------------------- idempotence -------------------------------


def test_second_run_leaves_prior_archive_intact_and_archives_nothing(tmp_path):
    case = _make_case(tmp_path)
    main([str(case), "--yes"])  # run 1: archives pp + logs
    pre = _precleans(case)
    assert len(pre) == 1
    first_archive = pre[0]
    first_snapshot = _snapshot(first_archive)

    # Run 2: postProcessing + logs are gone, so there is nothing to archive,
    # and the prior archive is a keep (never re-processed).
    plan = build_plan(case)
    assert [a for a in plan.actions if a.op == "archive"] == []
    assert plan.archive_dir is None
    assert any(
        p.name.startswith("preclean_") and reason == "prior archive"
        for p, reason in plan.kept
    )

    rc = main([str(case), "--yes"])
    assert rc == 0
    # Still exactly one preclean_, unchanged.
    assert _precleans(case) == [first_archive]
    assert _snapshot(first_archive) == first_snapshot

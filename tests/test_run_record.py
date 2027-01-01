# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Recorded preparations use real case building and synthetic force histories."""

from __future__ import annotations

import csv
import hashlib
import json
import shutil
from pathlib import Path

import numpy as np
import pytest
import yaml

from shipcfd.case_builder import build_case
from shipcfd.config import load_batch_config
from shipcfd.post import post_from_record, process_case
from shipcfd.run_case import resolve_case
from shipcfd.config import ConfigError
from shipcfd.run_record import (
    RunRecordError,
    load_run_record,
    prepare_run,
    write_record_analysis,
)
from tests._synth_post import write_force_dat
from tests._wigley import write_wigley_stl


@pytest.fixture
def config_path(tmp_path):
    write_wigley_stl(tmp_path / "hull.stl")
    data = {
        "schema_version": 2,
        "mode": "prediction",
        "mesh": {"preset": "coarse"},
        "solver": {
            "end_time": 10,
            "write_interval": 1,
            "n_cores": 1,
            "motion_mode": "fixed",
        },
        "environment": {"rho_water": 1000, "nu_water": 1e-6},
        "cases": [
            {
                "case_id": "wigley",
                "stl_path": "hull.stl",
                "scale_factor": 0.1,
                "particulars": {"T": 0.625, "L_pp": 10},
                "fn_sweep": [0.2181, 0.2184],
                "orientation_check": False,
            }
        ],
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def history(case_dir):
    time = np.linspace(0.01, 10, 1000)
    return write_force_dat(case_dir, time, np.full(time.shape, -50.0))


def rewrite(path, edit):
    """Resign intentionally malformed fixtures so schema checks are exercised."""
    data = json.loads(path.read_text())
    edit(data)
    raw = json.dumps(data).encode()
    path.write_bytes(raw)
    path.with_suffix(".json.sha256").write_text(hashlib.sha256(raw).hexdigest())


def test_nearby_speeds_have_unique_ids_exact_context_and_same_domain(
    config_path, tmp_path
):
    paths = [prepare_run(config_path, "wigley", i, tmp_path / "runs") for i in (0, 1)]
    records = [load_run_record(p) for p in paths]
    assert paths[0].parent != paths[1].parent
    assert [r.spec.Fn for r in records] == [0.2181, 0.2184]
    assert all(r.spec.Fn_max == 0.2184 for r in records)
    assert (
        records[0].data["manifest"]["domain"] == records[1].data["manifest"]["domain"]
    )
    for r in records:
        history(r.case_dir)
        result = post_from_record(r.path)
        assert result.post.R_T == pytest.approx(100)
        expected_ct = 100 / (0.5 * 1000 * r.S_used * r.manifest.U_inlet**2)
        assert result.post.C_T == pytest.approx(expected_ct)
        assert result.post.C_P == pytest.approx(0.6 * expected_ct)
        assert result.post.C_V == pytest.approx(0.4 * expected_ct)
    assert post_from_record(paths[0]).post.C_T != post_from_record(paths[1]).post.C_T


def test_same_build_and_analysis_as_shared_engine(config_path, tmp_path):
    record = load_run_record(prepare_run(config_path, "wigley", 0, tmp_path / "runs"))
    spec, _, _ = resolve_case(
        load_batch_config(config_path), "wigley", 0.2181, case_dir=tmp_path / "legacy"
    )
    manifest = build_case(spec)
    for p in record.case_dir.rglob("*"):
        if p.is_file():
            assert (
                p.read_bytes()
                == (spec.case_dir / p.relative_to(record.case_dir)).read_bytes()
            )
    history(record.case_dir)
    direct = process_case(
        record.case_dir,
        manifest.L_pp_used,
        manifest.S,
        manifest.U_inlet,
        manifest.rho_water,
        manifest.nu_water,
        com_z_initial=manifest.com_z,
        form_factor=spec.form_factor,
        solver_mode=spec.solver_mode,
    )
    frozen = post_from_record(record.path).post
    for field in ("R_T", "C_T", "C_P", "C_V", "C_F", "C_R", "Re"):
        assert getattr(frozen, field) == getattr(direct, field)


def test_relocates_and_reopens_after_original_inputs_deleted(
    config_path, tmp_path, monkeypatch
):
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    before = load_run_record(path)
    history(before.case_dir)
    expected = post_from_record(path).post.C_T
    config_path.unlink()
    (tmp_path / "hull.stl").unlink()
    moved = tmp_path / "relocated"
    shutil.move(str(path.parent), moved)

    def forbidden(*args, **kwargs):
        raise AssertionError("post-processing must not rebuild geometry")

    monkeypatch.setattr("shipcfd.case_builder.build_case", forbidden)
    monkeypatch.setattr("shipcfd.config.load_batch_config", forbidden)
    monkeypatch.chdir(tmp_path)
    assert post_from_record(moved / "input.json").post.C_T == expected
    out = write_record_analysis(moved / "input.json", include_html=True)
    assert "Fn 0.2181" in (out / "report.html").read_text()
    assert "Execution status is unverified" in (out / "report.html").read_text()


@pytest.mark.parametrize("target", ["record", "hull", "dictionary"])
def test_changed_frozen_bytes_rejected(config_path, tmp_path, target):
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    record = load_run_record(path)
    asset = {
        "record": path,
        "hull": record.spec.stl_path,
        "dictionary": path.parent / "inputs/generated/system/controlDict",
    }[target]
    asset.write_bytes(asset.read_bytes() + b"\n")
    with pytest.raises(RunRecordError, match="checksum mismatch"):
        post_from_record(path)


@pytest.mark.parametrize(
    "edit",
    [
        lambda d: d.update(schema="shipcfd.resolved-run/99"),
        lambda d: d.update(extra="unknown"),
        lambda d: d["manifest"].update(U_inlet=float("nan")),
        lambda d: d["manifest"].update(rho_water=0),
        lambda d: d["spec"].update(stl_path="../outside.stl"),
        lambda d: d["selection"].update(speed_index=True),
        lambda d: d["selection"].update(fn_sweep=[0.2181]),
        lambda d: d["normalization"].update(S_used=123),
    ],
)
def test_malformed_record_rejected(config_path, tmp_path, edit):
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    rewrite(path, edit)
    with pytest.raises(RunRecordError):
        load_run_record(path)


def test_record_of_an_earlier_version_opens_without_the_vertical_datum_choice(config_path, tmp_path):
    """A record written before "keel_to_z0" existed has no such field; it is "no"."""
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    assert load_run_record(path).spec.keel_to_z0 is False
    rewrite(path, lambda d: d["spec"].pop("keel_to_z0"))
    assert load_run_record(path).spec.keel_to_z0 is False
    rewrite(path, lambda d: d["spec"].pop("stl_orientation"))
    with pytest.raises(RunRecordError, match="invalid fields for CaseSpec"):
        load_run_record(path)


@pytest.mark.parametrize(
    "edit",
    [
        lambda d: d["environment"].update(rho_water=float("nan")),
        lambda d: d["solver"].update(ignored_option=123),
        lambda d: d["solver"].update(stabilized_turbulence=True),
        lambda d: d["solver"].update(solver_mode="steady"),
        lambda d: d["solver"].update(motion_mode="free"),
    ],
)
def test_invalid_input_rejected_before_case_build(
    config_path, tmp_path, monkeypatch, edit
):
    data = yaml.safe_load(config_path.read_text())
    edit(data)
    config_path.write_text(yaml.safe_dump(data))

    def forbidden(*args, **kwargs):
        raise AssertionError("invalid setup reached case building")

    monkeypatch.setattr("shipcfd.case_builder.build_case", forbidden)
    with pytest.raises((RunRecordError, ConfigError)):
        prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    assert not (tmp_path / "runs").exists()


@pytest.mark.parametrize("field, value", [("motion_mode", "free"), ("solver_mode", "steady")])
def test_a_record_of_another_kind_of_run_is_refused(config_path, tmp_path, field, value):
    """A record names a fixed hull and a solve in physical time."""
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    assert json.loads(path.read_text())["spec"]["motion_mode"] == "fixed"
    assert json.loads(path.read_text())["spec"]["solver_mode"] == "time_accurate"
    rewrite(path, lambda d: d["spec"].update({field: value}))
    with pytest.raises(RunRecordError):
        load_run_record(path)


def test_analysis_revisions_preserve_previous_outputs(config_path, tmp_path):
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    history(load_run_record(path).case_dir)
    a = write_record_analysis(path)
    saved = {p.name: p.read_bytes() for p in a.iterdir()}
    b = write_record_analysis(path, 7)
    assert a != b
    assert saved == {p.name: p.read_bytes() for p in a.iterdir()}
    metadata = json.loads((b / "analysis.json").read_text())
    assert metadata["execution_status"] == "unverified"
    assert metadata["Fn"] == 0.2181
    assert metadata["actual_start_s"] >= 7
    assert metadata["actual_end_s"] == 10
    with (b / "results.csv").open() as stream:
        row = next(csv.DictReader(stream))
    assert float(row["Fn"]) == 0.2181
    assert float(row["R_T_pred_N"]) == 100


def test_changing_raw_history_during_analysis_rejected(
    config_path, tmp_path, monkeypatch
):
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    force = history(load_run_record(path).case_dir)
    original = post_from_record

    def changed(*args, **kwargs):
        run = original(*args, **kwargs)
        force.write_bytes(force.read_bytes() + b"\n")
        return run

    monkeypatch.setattr("shipcfd.post.post_from_record", changed)
    with pytest.raises(RunRecordError, match="changed during analysis"):
        write_record_analysis(path)
    assert not list((path.parent / "analyses").iterdir())


def test_record_cli_preparation_post_and_report(config_path, tmp_path, capsys):
    from shipcfd.post import main as post_main
    from shipcfd.report import main as report_main
    from shipcfd.run_record import main as prepare_main

    assert (
        prepare_main(
            [
                "--config",
                str(config_path),
                "--case-id",
                "wigley",
                "--speed-index",
                "0",
                "--runs-dir",
                str(tmp_path / "runs"),
            ]
        )
        == 0
    )
    path = Path(capsys.readouterr().out.strip())
    history(load_run_record(path).case_dir)
    assert post_main(["--record", str(path)]) == 0
    assert report_main(["--record", str(path), "--t-start", "6"]) == 0
    assert len(list((path.parent / "analyses").glob("*/analysis.json"))) == 2


def test_very_close_speeds_keep_exact_csv_and_experimental_association(
    config_path, tmp_path
):
    data = yaml.safe_load(config_path.read_text())
    values = [0.218123451, 0.218123452]
    data["cases"][0]["fn_sweep"] = values
    data["cases"][0]["experimental"] = [
        {"Fn": values[0], "C_T_e3": 4.0},
        {"Fn": values[1], "C_T_e3": 5.0},
    ]
    config_path.write_text(yaml.safe_dump(data))
    path = prepare_run(config_path, "wigley", 1, tmp_path / "runs")
    record = load_run_record(path)
    assert record.experimental.Fn == values[1]
    assert record.experimental.C_T_e3 == 5.0
    history(record.case_dir)
    out = write_record_analysis(path)
    with (out / "results.csv").open() as stream:
        row = next(csv.DictReader(stream))
    assert float(row["Fn"]) == values[1]
    assert float(row["C_T_exp"]) == 0.005


def test_declared_area_and_computed_length_basis_preserved(config_path, tmp_path):
    data = yaml.safe_load(config_path.read_text())
    particulars = data["cases"][0]["particulars"]
    del particulars["L_pp"]
    particulars["S"] = 14.9  # Within the geometry gate, distinct from computed S.
    config_path.write_text(yaml.safe_dump(data))
    record = load_run_record(prepare_run(config_path, "wigley", 0, tmp_path / "runs"))
    assert record.manifest.length_basis == "L_WL"
    assert record.S_source == "declared"
    assert record.S_used == 14.9 != record.manifest.S
    history(record.case_dir)
    result = post_from_record(record.path).post
    assert result.C_T == pytest.approx(
        100 / (0.5 * 1000 * 14.9 * record.manifest.U_inlet**2)
    )


def test_frozen_asset_symlink_escape_rejected(config_path, tmp_path):
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    record = load_run_record(path)
    record.spec.stl_path.unlink()
    record.spec.stl_path.symlink_to(tmp_path / "hull.stl")
    with pytest.raises(RunRecordError, match="escapes run directory"):
        load_run_record(path)


def test_missing_snapshot_inventory_entry_rejected(config_path, tmp_path):
    path = prepare_run(config_path, "wigley", 0, tmp_path / "runs")
    rewrite(
        path,
        lambda d: d.update(
            inputs=[
                f
                for f in d["inputs"]
                if f["path"] != "inputs/generated/system/controlDict"
            ]
        ),
    )
    with pytest.raises(RunRecordError, match="required frozen inputs"):
        load_run_record(path)

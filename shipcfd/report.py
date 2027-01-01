# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""One-page HTML report of a solved case.

Writes a single self-contained HTML file: no JavaScript and no external
resources, with the figures embedded as base64 PNG (matplotlib, Agg).
Every number comes from :func:`shipcfd.post.post_from_config`, the same
call ``python -m shipcfd.post`` makes, so the report shows exactly what
post computes for the same ``--t-start``. The histories drawn are the
merged ones post reads (:func:`shipcfd.post.load_histories`), scaled by
post's own ``coef_per_newton``.

Contents, in order: header (case, hull, Fn, U, grid preset, cell count,
mesh gate, averaging window); summary table with footnoted definitions;
total-resistance coefficient against time with the averaging window, the
batch means and the window mean; its viscous and pressure components
against time; heave and pitch against time when the motion file exists.

CLI::

    python -m shipcfd.report --config <config.yaml> \\
        --case-dir cases/batch/<case_id>_Fn<nnn> [--t-start SECONDS] [--out FILE]

The default output is ``<output_dir>/<case_id>_Fn<nnn>/report.html``, under
the config's ``output_dir`` where post writes its report CSV.
"""

from __future__ import annotations

from shipcfd import command_name

import base64
import html
import io
import logging
import re
from datetime import datetime
from pathlib import Path

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

from shipcfd.post import (
    CONV_DRIFT_PCT_THRESHOLD,
    CONV_STAT_CI_FRAC_THRESHOLD,
    CONV_STD_PCT_THRESHOLD,
    FORCE_COL_PRESSURE_X,
    FORCE_COL_TIME,
    FORCE_COL_TOTAL_X,
    FORCE_COL_VISCOUS_X,
    HALF_BODY_FACTOR,
    MIN_AVG_SAMPLES,
    MOTION_COL_COM_Z,
    MOTION_COL_ROT_Y,
    MOTION_COL_TIME,
    Histories,
    PostRun,
    load_histories,
    solved_with_note,
)
from shipcfd.scope import FULL_NAME, NOT_RECORDED, SCOPE, run_scope

logger = logging.getLogger(__name__)

REPORT_FILENAME = "report.html"
FIG_SIZE_IN = (8.0, 3.6)
FIG_DPI = 110
# The start-up transient is orders of magnitude larger than the settled
# signal, so each axis is scaled to the averaging window, padded by this
# fraction of the window's range on either side.
Y_PAD_FRAC = 0.5


# ---------------------- Figures ------------------------------------


def tool_version() -> str:
    """Version of HullCFD: the installed package's metadata if
    there is any, otherwise the ``version`` in the checkout's pyproject.toml."""
    from importlib.metadata import PackageNotFoundError, version
    from shipcfd import NATIVE_BUILD

    if NATIVE_BUILD:
        from shipcfd.run_record import application_identity
        return application_identity()["version"]

    try:
        return version("shipcfd")
    except PackageNotFoundError:
        pass
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    try:
        m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject.read_text(),
                      re.MULTILINE)
    except OSError:
        m = None
    return m.group(1) if m else "unknown"


def _png_data_uri(fig: Figure) -> str:
    """Render ``fig`` as PNG (no Software metadata) and return a data: URI.

    Every figure carries "OpenNAOE" in its bottom-right corner.
    """
    fig.text(0.995, 0.005, "OpenNAOE", ha="right", va="bottom", fontsize=7, color="0.4", fontweight="bold")
    FigureCanvasAgg(fig)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=FIG_DPI, metadata={"Software": None})
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _window_ylim(ax, t: np.ndarray, ys: list[np.ndarray], w0: float, w1: float) -> None:
    """Scale the y-axis to the values inside the averaging window."""
    mask = (t >= w0) & (t <= w1)
    vals = np.concatenate([y[mask] for y in ys])
    if vals.size == 0:
        return
    lo, hi = float(vals.min()), float(vals.max())
    pad = Y_PAD_FRAC * (hi - lo) or 0.05 * abs(hi) or 1.0
    ax.set_ylim(lo - pad, hi + pad)


def _fig_total(hist: Histories, run: PostRun, t_label: str) -> str:
    post = run.post
    t = hist.forces[:, FORCE_COL_TIME]
    c_t = post.coef_per_newton * hist.forces[:, FORCE_COL_TOTAL_X]
    w0, w1 = post.averaging_window_start, post.averaging_window_end
    fig = Figure(figsize=FIG_SIZE_IN, layout="constrained")
    ax = fig.add_subplot()
    ax.axvspan(w0, w1, color="0.9", label="averaging window")
    ax.plot(t, c_t, lw=0.6, color="C0", label="$C_T$")
    edges = post.batch_edges
    for i, m in enumerate(post.C_T_batch_means):
        ax.hlines(m, edges[i], edges[i + 1], colors="C3", lw=2.0,
                  label="batch means" if i == 0 else None)
    ax.hlines(post.C_T, w0, w1, colors="k", lw=1.2, linestyles="--",
              label="window mean")
    _window_ylim(ax, t, [c_t], w0, w1)
    ax.set_xlabel(t_label)
    ax.set_ylabel("$C_T$")
    ax.legend(loc="upper right", fontsize="small")
    return _png_data_uri(fig)


def _fig_components(hist: Histories, run: PostRun, t_label: str) -> str:
    post = run.post
    t = hist.forces[:, FORCE_COL_TIME]
    c_v = post.coef_per_newton * hist.forces[:, FORCE_COL_VISCOUS_X]
    c_p = post.coef_per_newton * hist.forces[:, FORCE_COL_PRESSURE_X]
    w0, w1 = post.averaging_window_start, post.averaging_window_end
    fig = Figure(figsize=FIG_SIZE_IN, layout="constrained")
    ax = fig.add_subplot()
    ax.axvspan(w0, w1, color="0.9", label="averaging window")
    ax.plot(t, c_v, lw=0.6, color="C2", label="$C_{Fv}$ (viscous)")
    ax.plot(t, c_p, lw=0.6, color="C1", label="$C_P$ (pressure)")
    _window_ylim(ax, t, [c_v, c_p], w0, w1)
    ax.set_xlabel(t_label)
    ax.set_ylabel("coefficient")
    ax.legend(loc="upper right", fontsize="small")
    return _png_data_uri(fig)


def _fig_motion(hist: Histories, run: PostRun, t_label: str) -> str:
    assert hist.motion is not None
    post = run.post
    t = hist.motion[:, MOTION_COL_TIME]
    com_z = hist.motion[:, MOTION_COL_COM_Z]
    heave_mm = 1000.0 * (com_z - run.manifest.com_z)
    pitch = hist.motion[:, MOTION_COL_ROT_Y]
    w0, w1 = post.averaging_window_start, post.averaging_window_end
    fig = Figure(figsize=(FIG_SIZE_IN[0], 2 * FIG_SIZE_IN[1] - 0.6), layout="constrained")
    ax_h, ax_p = fig.subplots(2, 1, sharex=True)
    for ax, y, label in ((ax_h, heave_mm, "heave (mm, up)"),
                         (ax_p, pitch, "pitch (deg, bow up)")):
        ax.axvspan(w0, w1, color="0.9")
        ax.plot(t, y, lw=0.6, color="C0")
        _window_ylim(ax, t, [y], w0, w1)
        ax.set_ylabel(label)
    ax_p.set_xlabel(t_label)
    return _png_data_uri(fig)


# ---------------------- Mesh information ----------------------------


def _mesh_info(case_dir: Path, run: PostRun) -> tuple[str, str, str]:
    """``(cell count, layer coverage, y+ estimate)`` as text, read from the
    case's ``log.checkMesh`` and ``log.snappyHexMesh`` by the mesh gate's
    own parsers; "not available" where a log is missing or unreadable."""
    from shipcfd.mesh_gate import (
        CHECKMESH_LOG_NAME,
        SNAPPY_LOG_NAME,
        MeshGateError,
        evaluate_mesh_gate,
        parse_checkmesh,
    )

    na = "not available"
    cells = na
    log = case_dir / CHECKMESH_LOG_NAME
    if log.is_file():
        try:
            n = parse_checkmesh(log).n_cells
            cells = f"{n:,}".replace(",", " ") if n is not None else na
        except MeshGateError as e:
            logger.warning("cell count: %s", e)
    coverage = yplus = na
    if (case_dir / SNAPPY_LOG_NAME).is_file():
        try:
            gate = evaluate_mesh_gate(case_dir, run.manifest.domain.yplus_estimate)
            verdict = "PASS" if gate.passed else "FAIL"
            coverage = f"{gate.coverage_pct:.1f} % (gate {verdict})"
            yplus = f"{gate.yplus_estimate:.1f}"
        except MeshGateError as e:
            logger.warning("mesh gate: %s", e)
    return cells, coverage, yplus


# ---------------------- HTML ----------------------------------------

_CSS = """
:root { color-scheme: light; }
body { font-family: system-ui, sans-serif; max-width: 52rem; margin: 2rem auto;
       padding: 0 1rem; color: #1a1a1a; background: #fff; line-height: 1.45; }
h1 { font-size: 1.4rem; margin-bottom: 0.2rem; }
h2 { font-size: 1.1rem; margin-top: 2rem; }
table { border-collapse: collapse; margin: 0.5rem 0; }
th, td { text-align: left; padding: 0.25rem 0.9rem 0.25rem 0; border-bottom: 1px solid #ddd; }
td.num { font-variant-numeric: tabular-nums; }
ol.notes { font-size: 0.85rem; color: #444; padding-left: 1.4rem; }
img { max-width: 100%; height: auto; }
p.provenance { font-size: 0.8rem; color: #666; margin-top: 2rem; }
p.scope { font-size: 0.85rem; padding: 0.4rem 0.7rem; border-left: 4px solid #b77b1f; background: #fbf6ee; }
"""


def _row(label: str, value: str, note: int | None = None) -> str:
    sup = f"<sup>{note}</sup>" if note is not None else ""
    return f"<tr><th>{label}{sup}</th><td class=\"num\">{html.escape(value)}</td></tr>"


def _run_scope_html(data: dict | None) -> str:
    """The run's own scope statement, when the report is made from a run record and it differs from SCOPE."""
    if data is None:
        return ""
    saved = run_scope(data)
    if saved is None:
        return f"<p class=\"scope-run\">{html.escape(NOT_RECORDED, quote=False)}</p>"
    if saved != SCOPE:
        return f"<p class=\"scope-run\"><strong>Scope recorded with this run:</strong> {html.escape(saved, quote=False)}</p>"
    return ""


def render_html(run: PostRun, hist: Histories, case_dir: Path, t_start: float | None, *, execution: dict | None = None,
                run_record: dict | None = None) -> str:
    """The report page for ``run`` (see the module docstring); ``run_record`` is the data of the run's input.json,
    whose own scope statement is stated beside this version's when it differs or is absent."""
    post, spec, manifest = run.post, run.spec, run.manifest
    lts = manifest.solver_mode == "lts"
    t_label = "pseudo-iteration" if lts else "time (s)"
    t_unit = "" if lts else " s"
    cells, coverage, yplus = _mesh_info(case_dir, run)
    window = (
        f"{post.averaging_window_start:.2f}–{post.averaging_window_end:.2f}{t_unit}"
        + (f" (--t-start {t_start:g})" if t_start is not None else " (default window)")
    )
    hull = spec.stl_path.name if spec.stl_path is not None else "not recorded"
    motion = hist.motion is not None

    header = "".join([
        _row("Averaging estimator", post.averaging_method),
        _row("Case", run.case_id),
        _row("Hull", hull),
        _row("Fn", str(run.fn)),
        _row("U", f"{manifest.U_inlet:.4f} m/s"),
        _row("Grid preset", str(spec.mesh_preset)),
        _row("Cells", cells),
        _row("Mesh gate: layer coverage", coverage),
        _row("Mesh gate: y+ estimate", yplus),
        _row("Averaging window", window),
    ])
    summary = "".join([
        _row("C<sub>T</sub>", f"{post.C_T:.5e}", 1),
        _row("C<sub>Fv</sub>", f"{post.C_V:.5e}", 2),
        _row("C<sub>P</sub>", f"{post.C_P:.5e}", 3),
        _row("R<sub>T</sub>", f"{post.R_T:.4f} N", 4),
        _row("95 % CI on C<sub>T</sub>", f"± {post.C_T_ci95:.3e}", 5),
        _row("std/mean", f"{post.force_std_over_mean_pct:.3f} %", 6),
        _row("drift", f"{post.force_drift_pct:.3f} %", 7),
        _row("converged", str(post.converged), 8),
        _row("converged_stat", str(post.converged_stat), 9),
    ])
    motion_clause = (
        "; the same two tests on the heave signal, as the hull is free to move"
        if motion else ""
    )
    notes = [
        (f"C<sub>T</sub> = R<sub>T</sub> / (½ ρ S U²), with ρ = "
        f"{manifest.rho_water:g} kg/m³ and S = {run.S_used:.4f} m² "
        f"({html.escape(run.S_source)})."),
        ("The viscous (wall shear stress) part of the hull x-force, averaged over "
        "the window and normalized as for C<sub>T</sub>, as in the validation summary. "
        "C<sub>F</sub> is kept for the ITTC-57 friction line, which the report "
        "CSV lists as C_F_pred."),
        ("The pressure part of the hull x-force, normalized the same way; "
        "C<sub>Fv</sub> + C<sub>P</sub> = C<sub>T</sub>."),
        (f"Total resistance of the full hull: {HALF_BODY_FACTOR:g} × the mean x-force "
        "on the half-body hull over the averaging window."),
        ("Half-width of the 95 % confidence interval on the mean, by batch means: "
        f"the window is split into {len(post.C_T_batch_means) or 'equal'} batches of equal "
        "time span, and a Student-t interval is formed on the mean of the batch means."),
        ("Standard deviation of the total x-force over the window, divided by "
        "the absolute window mean."),
        ("Difference between the mean x-force over the second and first halves "
        "of the window, divided by the absolute window mean."),
        (f"True when the window holds at least {MIN_AVG_SAMPLES} force samples, std/mean &lt; "
        f"{CONV_STD_PCT_THRESHOLD:g} % and drift &lt; {CONV_DRIFT_PCT_THRESHOLD:g} %{motion_clause}."),
        ("True when the 95 % confidence half-width is at most "
        f"{100 * CONV_STAT_CI_FRAC_THRESHOLD:g} % of the mean force."),
    ]
    # A run read from its record has no configuration file.
    settings = run.config.solver.solved_with if run.config is not None else {}
    solved_with = f"<p>{html.escape(solved_with_note(settings))}</p>" if settings else ""
    figs = [
        ("Total-resistance coefficient",
         ("Shaded: averaging window. Red: the batch means. Dashed: the window "
         "mean. The y-axis is scaled to the averaging window."),
         _fig_total(hist, run, t_label)),
        ("Viscous and pressure components",
         "Shaded: averaging window. The y-axis is scaled to the averaging window.",
         _fig_components(hist, run, t_label)),
    ]
    if motion:
        figs.append(("Heave and pitch",
                     ("Heave is the centre-of-mass rise from its initial height. "
                     "Shaded: averaging window."),
                     _fig_motion(hist, run, t_label)))
    fig_html = "".join(
        f"<h2>{title}</h2><img alt=\"{html.escape(title)}\" src=\"{uri}\">"
        f"<p class=\"caption\">{caption}</p>"
        for title, caption, uri in figs
    )
    title = f"{run.case_id} Fn {run.fn}"
    record_note = (
        "<p>Diagnostic analysis from frozen preparation inputs. "
        "Execution status is unverified; solver completion is not recorded.</p>"
        if run.record_path else ""
    )
    if execution is not None:
        outcome = html.escape(execution["outcome"])
        identity = html.escape(execution["execution_id"])
        record_note = (
            f"<p>Recorded execution: <strong>{outcome}</strong>. Output version {identity}. "
            "Process completion is separate from resistance accuracy and numerical validation.</p>"
        )
        if execution.get("origin") == "cluster_import":
            record_note += (
                "<p><strong>Diagnostic cluster import: executed configuration unverified.</strong> "
                "Frozen input identity and transfer hashes were checked. Generated mesh, "
                "initial/continued fields and external solver completion remain unverified. "
                "This report does not establish numerical acceptance.</p>"
            )
        elif execution["outcome"] != "completed":
            record_note += "<p><strong>Diagnostic analysis of an incomplete/failed execution. Do not report this as a completed resistance prediction.</strong></p>"
        elif execution.get("analysis_diagnostic"):
            record_note += "<p><strong>Diagnostic analysis explicitly selected. Provisional results do not establish a reliable resistance prediction.</strong></p>"
    return (
        "<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{html.escape(title)}</title><style>{_CSS}</style></head><body>"
        f"<h1>{html.escape(title)}</h1>"
        f"<p class=\"scope\"><strong>Scope:</strong> {html.escape(SCOPE, quote=False)}</p>"
        f"{_run_scope_html(run_record)}"
        f"{record_note}{solved_with}"
        f"<table>{header}</table>"
        f"<h2>Summary</h2><table>{summary}</table>"
        "<ol class=\"notes\">" + "".join(f"<li>{n}</li>" for n in notes) + "</ol>"
        f"{fig_html}<p class=\"provenance\">Generated by {html.escape(FULL_NAME)} "
        f"{html.escape(tool_version())} on {datetime.now().astimezone().date().isoformat()}</p>"
        "</body></html>\n"
    )


def default_report_path(run: PostRun, case_dir: Path) -> Path:
    """``<output_dir>/<case_id>_Fn<nnn>/report.html``."""
    from shipcfd.run_case import report_csv_path

    if run.record_path:
        raise ValueError("recorded reports require a new analysis directory")
    return report_csv_path(run.config, run.case_id).parent / case_dir.name / REPORT_FILENAME


# ---------------------- CLI -----------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Write the HTML report of an already-solved case. Exit codes as post."""
    import argparse

    from shipcfd.config import ConfigError
    from shipcfd.post import CaseBuildError, PostProcessingError, post_from_config
    from shipcfd.run_case import (
        EXIT_BUILD_ERROR,
        EXIT_CONFIG_ERROR,
        EXIT_OK,
        EXIT_POST_ERROR,
        _setup_logging,
    )

    p = argparse.ArgumentParser(
        prog=command_name("report"),
        description="Write a one-page HTML report of an already-solved case.",
    )
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--config", help="The config the case was built from")
    source.add_argument("--record", type=Path, help="Frozen input.json; write a new diagnostic report")
    p.add_argument(
        "--case-dir",
        help="Solved case directory, named <case_id>_Fn<nnn>",
    )
    p.add_argument(
        "--t-start",
        type=float,
        default=None,
        metavar="SECONDS",
        help="Start of the averaging window, as for " + command_name("post"),
    )
    p.add_argument(
        "--out",
        default=None,
        metavar="FILE",
        help="Output file (default <output_dir>/<case_id>_Fn<nnn>/report.html)",
    )
    p.add_argument("--verbose", action="store_true", help="INFO-level logging")
    args = p.parse_args(argv)
    _setup_logging(args.verbose)
    if args.record:
        if args.case_dir or args.out:
            p.error("--record writes a new analysis in the run; omit --case-dir and --out")
        from shipcfd.run_record import write_record_analysis

        try:
            out = write_record_analysis(args.record, args.t_start, include_html=True)
        except (ConfigError, PostProcessingError, OSError) as exc:
            logger.error("recorded report failed: %s", exc)
            return EXIT_POST_ERROR
        print(out)
        return EXIT_OK
    if not args.case_dir:
        p.error("--case-dir is required with --config")

    case_dir = Path(args.case_dir)
    try:
        run = post_from_config(Path(args.config), case_dir, args.t_start)
        hist = load_histories(case_dir)
    except ConfigError as e:
        logger.error("config error: %s", e)
        return EXIT_CONFIG_ERROR
    except CaseBuildError as e:
        logger.error("build_case failed: %s", e)
        return EXIT_BUILD_ERROR
    except PostProcessingError as e:
        logger.error("process_case failed: %s", e)
        return EXIT_POST_ERROR

    out = Path(args.out) if args.out else default_report_path(run, case_dir)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_html(run, hist, case_dir, args.t_start), encoding="utf-8")
    print(f"case_id={run.case_id} Fn={run.fn} C_T={run.post.C_T:.3e} -> {out}")
    return EXIT_OK


if __name__ == "__main__":
    import sys

    sys.exit(main())

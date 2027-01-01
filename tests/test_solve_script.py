# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Tests for scripts/run_solve_time_accurate.sh (stop on USR1, continuation).

The script runs under bash with fake srun, sbatch and scontrol on PATH. The
fake srun plays interFoam: it can send USR1 to the script (as Slurm's
--signal=B:USR1 would), wait for `stopAt writeNow`, write a time directory
on every processor and exit; any other application (the initialisation
steps) is only recorded. All cases are synthesized.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "run_solve_time_accurate.sh"
FIXTURE_CD = REPO / "tests" / "fixtures" / "dicts_time_accurate" / "controlDict.fixed"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")

FOOTER = "// " + "*" * 73 + " //\n"
FIELDS = ("U", "p_rgh", "alpha.water", "uniform/time")
N_PROC = 2

FAKE_SRUN = r"""#!/bin/bash
if [ "$3" != interFoam ]; then
    echo "$*" >> "$FAKE_DIR/init_calls"
    [ "$3" = "$FAKE_INIT_FAIL" ] && exit 7
    exit 0
fi
printf "%s\\n" "$@" > "$FAKE_DIR/srun_args"
grep '^stopAt' system/controlDict > "$FAKE_DIR/stopat_at_start"
ls processor0 | grep -E '^[0-9.]+$' | sort -g | tail -n 1 > "$FAKE_DIR/newest_at_start"
write_time() {
    for p in processor*; do
        for f in U p_rgh alpha.water uniform/time; do
            mkdir -p "$p/$1/$(dirname $f)"
            printf 'FoamFile {}\ndata\n\n%s' "$FAKE_FOOTER" > "$p/$1/$f"
        done
    done
    mkdir -p postProcessing/forces/0
    echo "$1 0 0" >> postProcessing/forces/0/force.dat
}
signal_and_wait() {
    kill -USR1 $PPID
    for i in $(seq 100); do
        grep -q '^stopAt *writeNow;' system/controlDict && return 0
        sleep 0.05
    done
    echo "writeNow never set" >&2
    exit 99
}
case "$FAKE_MODE" in
    end)        write_time "$FAKE_T"; echo End ;;
    signal)     signal_and_wait; write_time "$FAKE_T"; echo End ;;
    noprogress) signal_and_wait; echo End ;;
    crash)      signal_and_wait; echo "--> FOAM FATAL ERROR"; exit 1 ;;
esac
exit 0
"""

FAKE_SBATCH = """#!/bin/bash
printf '%s\\n' "$@" > "$FAKE_DIR/sbatch_args"
echo 2002
"""

FAKE_SCONTROL = """#!/bin/bash
echo "JobId=1001 JobName=kcs_ta TimeLimit=$FAKE_LIMIT Command=$FAKE_SCRIPT $FAKE_CASE"
"""


def _write_time(case: Path, t: str, procs=range(N_PROC)) -> None:
    for i in procs:
        for f in FIELDS:
            p = case / f"processor{i}" / t / f
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("FoamFile {}\ndata\n\n" + FOOTER)


@pytest.fixture()
def env(tmp_path):
    """A fake cluster: bin/ with srun/sbatch/scontrol, a case, $HOME."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("srun", FAKE_SRUN), ("sbatch", FAKE_SBATCH),
                       ("scontrol", FAKE_SCONTROL)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    wm = tmp_path / "wm" / "bin" / "tools"
    wm.mkdir(parents=True)
    (wm / "RunFunctions").write_text("")
    home = tmp_path / "home"
    home.mkdir()
    case = tmp_path / "kcs_case"
    (case / "system").mkdir(parents=True)
    cd = FIXTURE_CD.read_text()
    cd = re.sub(r"^endTime\s+\S+;", "endTime         3;", cd, flags=re.MULTILINE)
    (case / "system" / "controlDict").write_text(cd)
    for i in range(N_PROC):
        (case / f"processor{i}" / "0").mkdir(parents=True)
    fake = tmp_path / "fake"
    fake.mkdir()
    e = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(home),
        "WM_PROJECT_DIR": str(tmp_path / "wm"),
        "SLURM_JOB_ID": "1001",
        "SLURM_NTASKS": str(N_PROC),
        "SLURM_JOB_ACCOUNT": "def-test",
        "SLURM_JOB_PARTITION": "cpu",
        "SLURM_JOB_NUM_NODES": "1",
        "SLURM_MEM_PER_CPU": "4096",
        "SLURM_JOB_NAME": "kcs_ta",
        "SLURM_SUBMIT_DIR": str(tmp_path),
        "FAKE_DIR": str(fake),
        "FAKE_FOOTER": FOOTER,
        "FAKE_LIMIT": "00:20:00",
        "FAKE_SCRIPT": str(SCRIPT),
        "FAKE_CASE": str(case),
        "FAKE_MODE": "end",
        "FAKE_T": "3",
        "FAKE_INIT_FAIL": "",
    }
    return {"env": e, "case": case, "home": home, "fake": fake, "root": tmp_path}


def _run(env, **extra):
    e = dict(env["env"])
    e.update(extra)
    return subprocess.run(["bash", str(SCRIPT), str(env["case"])], env=e,
                          cwd=env["root"], capture_output=True, text=True, check=False,
                          timeout=60)


def _stop_at(case: Path) -> str:
    m = re.search(r"^stopAt\s+(\w+);", (case / "system" / "controlDict").read_text(), re.MULTILINE)
    return m.group(1)


def _sbatch_args(env):
    p = env["fake"] / "sbatch_args"
    return p.read_text().splitlines() if p.exists() else None


def test_default_path_runs_the_same_srun_command_and_copies_results(env):
    """SHIPCFD_AUTO_CONTINUE unset: same srun command and log name as before."""
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert (env["fake"] / "srun_args").read_text().split() == \
        ["-n", str(N_PROC), "interFoam", "-parallel"]
    assert (env["case"] / "log.interFoam_ta_1001").read_text().strip() == "End"
    assert len(list(env["home"].glob("kcs_case_ta_results_*"))) == 1
    assert _sbatch_args(env) is None
    assert _stop_at(env["case"]) == "endTime"


def test_resubmits_after_a_clean_stop(env):
    _write_time(env["case"], "1")
    _write_time(env["case"], "2")
    r = _run(env, SHIPCFD_AUTO_CONTINUE="1", FAKE_MODE="signal", FAKE_T="2.5")
    assert r.returncode == 0, r.stderr
    assert "USR1 received" in r.stderr
    assert "submitted segment 2 as job 2002" in r.stderr
    assert (env["fake"] / "newest_at_start").read_text().strip() == "2"
    assert _sbatch_args(env) == [
        "--parsable",
        "--account=def-test",
        "--partition=cpu",
        "--nodes=1",
        f"--ntasks={N_PROC}",
        "--mem-per-cpu=4096M",
        "--time=00:20:00",
        "--job-name=kcs_ta",
        f"--chdir={env['root']}",
        "--dependency=afterany:1001",
        "--export=ALL,SHIPCFD_SEGMENT=2",
        str(SCRIPT),
        str(env["case"]),
    ]
    assert _stop_at(env["case"]) == "endTime"
    assert (env["case"] / "log.interFoam_ta_seg1_1001").exists()
    assert not list(env["home"].iterdir())
    # complete earlier writes are left alone
    assert not list(env["case"].glob("processor*/*.incomplete_*"))


def test_resubmit_keeps_memory_per_node(env):
    del env["env"]["SLURM_MEM_PER_CPU"]
    env["env"]["SLURM_MEM_PER_NODE"] = "192000"
    r = _run(env, SHIPCFD_AUTO_CONTINUE="1", SHIPCFD_SEGMENT="4",
             FAKE_MODE="signal", FAKE_T="1")
    assert r.returncode == 0, r.stderr
    args = _sbatch_args(env)
    assert "--mem=192000M" in args
    assert not any(a.startswith("--mem-per-cpu") for a in args)
    assert "--export=ALL,SHIPCFD_SEGMENT=5" in args


def test_resubmit_keeps_the_job_account_without_sbatch_account(env):
    """An allocation given as --account on the command line reaches the job
    only as SLURM_JOB_ACCOUNT; the next segment must carry it."""
    env["env"].pop("SBATCH_ACCOUNT", None)
    env["env"]["SLURM_JOB_ACCOUNT"] = "def-cmdline"
    r = _run(env, SHIPCFD_AUTO_CONTINUE="1", FAKE_MODE="signal", FAKE_T="1")
    assert r.returncode == 0, r.stderr
    assert "--account=def-cmdline" in _sbatch_args(env)


def test_crash_does_not_resubmit_and_next_segment_resets_stop_at(env):
    r = _run(env, SHIPCFD_AUTO_CONTINUE="1", FAKE_MODE="crash")
    assert r.returncode == 1
    assert "interFoam exited 1" in r.stderr
    assert _sbatch_args(env) is None
    assert _stop_at(env["case"]) == "writeNow"  # left by the crashed segment
    r = _run(env, SHIPCFD_AUTO_CONTINUE="1", FAKE_MODE="end")
    assert r.returncode == 0, r.stderr
    assert (env["fake"] / "stopat_at_start").read_text().split() == ["stopAt", "endTime;"]


def test_cap_stops_the_chain(env):
    r = _run(env, SHIPCFD_AUTO_CONTINUE="1", SHIPCFD_SEGMENT="3",
             SHIPCFD_MAX_SEGMENTS="3", FAKE_MODE="signal", FAKE_T="1")
    assert r.returncode == 3
    assert "reached SHIPCFD_MAX_SEGMENTS=3" in r.stderr
    assert _sbatch_args(env) is None
    assert _stop_at(env["case"]) == "endTime"


def test_no_progress_stops_the_chain(env):
    _write_time(env["case"], "1")
    r = _run(env, SHIPCFD_AUTO_CONTINUE="1", FAKE_MODE="noprogress")
    assert r.returncode == 3
    assert "no progress past t = 1" in r.stderr
    assert _sbatch_args(env) is None


def test_not_opted_in_stops_cleanly_without_resubmitting(env):
    r = _run(env, FAKE_MODE="signal", FAKE_T="1")
    assert r.returncode == 3
    assert "not resubmitting (SHIPCFD_AUTO_CONTINUE is not 1)" in r.stderr
    assert _sbatch_args(env) is None
    assert (env["case"] / "log.interFoam_ta_1001").exists()
    assert not list(env["home"].iterdir())
    assert _stop_at(env["case"]) == "endTime"


def test_segment_reaching_end_time_copies_post_processing(env):
    _write_time(env["case"], "2")
    r = _run(env, SHIPCFD_AUTO_CONTINUE="1", SHIPCFD_SEGMENT="2",
             FAKE_MODE="end", FAKE_T="3")
    assert r.returncode == 0, r.stderr
    assert _sbatch_args(env) is None
    (dest,) = env["home"].glob("kcs_case_ta_results_*")
    assert (dest / "forces" / "0" / "force.dat").read_text().strip() == "3 0 0"
    assert (env["case"] / "log.interFoam_ta_seg2_1001").exists()


def test_signal_at_end_time_still_copies(env):
    r = _run(env, SHIPCFD_AUTO_CONTINUE="1", FAKE_MODE="signal", FAKE_T="3")
    assert r.returncode == 0, r.stderr
    assert _sbatch_args(env) is None
    assert len(list(env["home"].glob("kcs_case_ta_results_*"))) == 1


def _truncate_footer(p: Path) -> None:
    p.write_text("FoamFile {}\ndata, cut off")


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (lambda c: _truncate_footer(c / "processor1/2/U"),
         "processor1/2/U has no OpenFOAM footer"),
        (lambda c: (c / "processor0/2/p_rgh").write_text(""),
         "processor0/2/p_rgh empty"),
        (lambda c: (c / "processor1/2/alpha.water").unlink(),
         "processor1/2 file set differs from processor1/1"),
        (lambda c: shutil.rmtree(c / "processor1/2"), "processor1/2 missing"),
    ],
    ids=["no-footer", "empty", "file-missing", "dir-missing"],
)
def test_cut_off_time_directory_is_moved_aside(env, damage, message):
    _write_time(env["case"], "1")
    _write_time(env["case"], "2")
    damage(env["case"])
    r = _run(env, SHIPCFD_AUTO_CONTINUE="1", FAKE_MODE="signal", FAKE_T="1.5")
    assert r.returncode == 0, r.stderr
    assert "time 2 incomplete" in r.stderr
    assert message in r.stderr
    assert (env["fake"] / "newest_at_start").read_text().strip() == "1"
    assert not list(env["case"].glob("processor*/2"))
    assert list(env["case"].glob("processor0/2.incomplete_1001"))
    assert "--export=ALL,SHIPCFD_SEGMENT=2" in _sbatch_args(env)


def test_short_time_limit_warns(env):
    r = _run(env, FAKE_LIMIT="00:10:00")
    assert r.returncode == 0, r.stderr
    assert "time limit 00:10:00 is under 900 s" in r.stderr
    r = _run(env, FAKE_LIMIT="1-00:00:00")
    assert "under 900 s" not in r.stderr


def test_header_signal_line():
    text = SCRIPT.read_text()
    assert "#SBATCH --signal=B:USR1@600\n" in text
    assert "SIGNAL_LEAD=600" in text
    assert "\ntrap on_usr1 USR1\n" in text


@pytest.mark.parametrize("command_only", [False, True])
def test_continuation_preserves_spaced_script_case_and_runtime_paths(env, command_only):
    source = env["root"] / "source folder" / "solver script.sh"
    source.parent.mkdir()
    shutil.copy2(SCRIPT, source)
    case = env["root"] / "case with spaces"
    env["case"].rename(case)
    env["case"] = case
    runtime = env["root"] / "runtime with spaces"
    Path(env["env"]["WM_PROJECT_DIR"]).rename(runtime)
    env["env"].update(FAKE_SCRIPT=str(source), FAKE_CASE=str(case), WM_PROJECT_DIR=str(runtime))
    command = '$FAKE_SCRIPT' if command_only else '$FAKE_SCRIPT $FAKE_CASE'
    (env["root"] / "bin/scontrol").write_text(
        '#!/bin/bash\n' + f'echo "JobId=1001 TimeLimit=$FAKE_LIMIT Command={command} WorkDir=$SLURM_SUBMIT_DIR"\n'
    )
    result = _run(env, SHIPCFD_AUTO_CONTINUE="1", FAKE_MODE="signal", FAKE_T="1")
    assert result.returncode == 0, result.stderr
    assert _sbatch_args(env)[-2:] == [str(source), str(case)]


def _init_calls(env):
    p = env["fake"] / "init_calls"
    return p.read_text().splitlines() if p.exists() else []


def test_uninitialised_case_runs_allsolve_init_steps_then_marks_it(env):
    (env["case"] / "system" / "topoSetDict").write_text("")
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert _init_calls(env) == [
        f"-n {N_PROC} topoSet -parallel",
        f"-n {N_PROC} setFields -parallel",
        f"-n {N_PROC} renumberMesh -overwrite -parallel",
    ]
    assert (env["case"] / ".shipcfd_initialised").is_file()
    assert (env["fake"] / "srun_args").read_text().split() == \
        ["-n", str(N_PROC), "interFoam", "-parallel"]
    # a second job finds the marker and does not initialise again
    (env["fake"] / "init_calls").unlink()
    shutil.rmtree(env["case"] / "processor0" / "3")
    shutil.rmtree(env["case"] / "processor1" / "3")
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert _init_calls(env) == []


def test_init_without_topo_set_dict_skips_topo_set(env):
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert [c.split()[2] for c in _init_calls(env)] == ["setFields", "renumberMesh"]


def test_case_with_a_later_time_is_not_initialised(env):
    _write_time(env["case"], "1")
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert _init_calls(env) == []
    assert not (env["case"] / ".shipcfd_initialised").exists()


def test_failed_init_step_stops_the_job_without_marker(env):
    r = _run(env, FAKE_INIT_FAIL="setFields")
    assert r.returncode == 7
    assert "setFields failed (exit 7)" in r.stderr
    assert not (env["case"] / ".shipcfd_initialised").exists()
    assert not (env["fake"] / "srun_args").exists()

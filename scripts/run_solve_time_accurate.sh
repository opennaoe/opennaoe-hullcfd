#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
#SBATCH --job-name=shipcfd_ta
#SBATCH --ntasks=48
#SBATCH --mem-per-cpu=3800M
# Choose a per-rank memory request that fits the available memory on the allocated nodes.
#SBATCH --time=24:00:00
#SBATCH --signal=B:USR1@600
#SBATCH --output=log.slurm.%j
#
# Solve-ONLY time-accurate (transient interFoam) run of an existing, meshed,
# already-decomposed case. Local time stepping is not suitable for
# resistance.
#
# Usage:
#   export SBATCH_ACCOUNT=your-account   # your allocation
#   sbatch [--ntasks=N] \
#       scripts/run_solve_time_accurate.sh <case_dir>
#
# <case_dir> is REQUIRED (no default). The allocation is not set in this
# file: export SBATCH_ACCOUNT before submitting, as above; sbatch reads it.
#
# Select transient solver settings and the end time when preparing the case.
# The exported controlDict uses the latest complete field time for restart.
# Field initialisation: when the case has no time directory later than 0
# and no marker file .shipcfd_initialised, the job first runs the
# initialisation steps of the generated Allsolve, each in parallel with srun:
#   runParallel topoSet               (only when system/topoSetDict exists)
#   runParallel setFields
#   runParallel renumberMesh -overwrite
# logging to log.topoSet, log.setFields and log.renumberMesh, then writes the
# marker. A failed step ends the job with its exit status and no marker.
# Beyond that this job runs interFoam only — NO decomposePar, NO
# reconstructPar (run that separately after the run). The mesh + N-way
# decomposition are reused.
#
# Core count follows SLURM_NTASKS so one script serves any hull/Fn and any
# partition width. SBATCH directives cannot read shell vars, so the in-file
# --ntasks=48 is only a default; override it (and the job name) on the
# command line — command-line flags beat in-file directives. Use --nodes=1
# and choose --ntasks for the node and memory available in your partition.
# Use `sinfo -o "%c"` to check node core counts. Without --nodes, Slurm
# may spread the ranks across many nodes and the solver runs slowly:
#   export SBATCH_ACCOUNT=your-account   # your allocation
#   sbatch --nodes=1 --ntasks=96 --job-name=kcs_Fn152_ta \
#       scripts/run_solve_time_accurate.sh cases/batch/kcs_Fn152
#
# Stopping before the time limit (always on): Slurm sends USR1 to this
# script 600 s before the limit (--signal above). The handler sets
# `stopAt writeNow` in system/controlDict; with `runTimeModifiable yes`
# interFoam writes the current time and exits cleanly. Every job first
# resets stopAt to endTime, and moves aside a newest time directory that is
# incomplete on any processor (missing, a missing or empty file, or no
# OpenFOAM footer), so `startFrom latestTime` resumes from the last complete
# write.
#
# Automatic continuation (opt-in): export SHIPCFD_AUTO_CONTINUE=1 before
# sbatch. After a clean stop on USR1 below endTime, the job resubmits itself
# with the same account, partition, nodes, tasks, memory, time limit and job
# name, `--dependency=afterany:<this job>` and SHIPCFD_SEGMENT=<n+1>. It does
# not resubmit after a crash, without progress, or once SHIPCFD_SEGMENT
# reaches SHIPCFD_MAX_SEGMENTS (default 10). Each segment logs to
# log.interFoam_ta_seg<n>_<jobid>. postProcessing/ is copied to $HOME only
# by the segment that reaches endTime.
# Exit status: interFoam's on a crash; 3 when the run stopped before endTime
# and no continuation was submitted; 0 otherwise.
#
# OpenFOAM environment: the script loads OpenFOAM through environment
# modules on the compute node. Set OPENFOAM_MODULES to the line your cluster
# needs, which `module spider openfoam/v2412` prints (the modules to load
# first, then the OpenFOAM module itself). For example:
#   export OPENFOAM_MODULES="gcc/12.3 openmpi/4.1.5 openfoam/v2412"
# Leave it unset if OpenFOAM is already on the path on the compute nodes.

if [ -z "$1" ]; then
    echo "usage: sbatch scripts/run_solve_time_accurate.sh <case_dir>  (export SBATCH_ACCOUNT first)" >&2
    exit 2
fi
CASE=$1

AUTO_CONTINUE=${SHIPCFD_AUTO_CONTINUE:-0}
SEGMENT=${SHIPCFD_SEGMENT:-1}
MAX_SEGMENTS=${SHIPCFD_MAX_SEGMENTS:-10}
SIGNAL_LEAD=600         # seconds; must match --signal in the header
FOOTER='***** //'       # end of the OpenFOAM footer line written to every file

say() { echo "[shipcfd seg ${SEGMENT} $(date +%F_%T)] $*" >&2; }

set_stop_at() {
    sed -i "s/^\(stopAt[[:space:]]\+\)[A-Za-z]\+;/\1$1;/" system/controlDict
}

# Numeric time directories over all processor*, ascending, one each.
list_times() {
    for p in processor*; do ls -1 "$p"; done 2>/dev/null \
        | grep -E '^[0-9]*\.?[0-9]+([eE][-+]?[0-9]+)?$' | sort -gu
}

newest_time() { list_times | tail -n 1; }

# float comparison: is_ge a b  ->  a >= b
is_ge() { awk -v a="$1" -v b="$2" 'BEGIN { exit !(a + 0 >= b + 0) }'; }

# Seconds in a Slurm time string ([D-]HH[:MM[:SS]], HH:MM:SS, MM:SS, MM);
# empty if unlimited or unparsable.
limit_seconds() {
    awk -v t="$1" 'BEGIN {
        d = 0
        if (t !~ /^[0-9]+(-[0-9]+)?(:[0-9]+)?(:[0-9]+)?$/) exit
        if (index(t, "-")) { split(t, a, "-"); d = a[1]; t = a[2]; has_d = 1 }
        n = split(t, p, ":")
        if (has_d) { h = p[1]; m = (n > 1) ? p[2] : 0; s = (n > 2) ? p[3] : 0 }
        else if (n == 3) { h = p[1]; m = p[2]; s = p[3] }
        else if (n == 2) { h = 0; m = p[1]; s = p[2] }
        else { h = 0; m = p[1]; s = 0 }
        print d * 86400 + h * 3600 + m * 60 + s
    }'
}

job_field() {  # value of <name>= in `scontrol show job`, first token only
    echo "$JOB_INFO" | tr ' ' '\n' | sed -n "s/^$1=//p" | head -n 1
}

# Command paths can contain spaces. End at the next Slurm key, not the
# first blank. Supported arguments are the one required case directory.
job_command() {
    echo "$JOB_INFO" | awk '
        match($0, /(^|[[:space:]])Command=/) {
            value = substr($0, RSTART + RLENGTH)
            sub(/[[:space:]]+[A-Za-z][A-Za-z0-9_]*=.*/, "", value)
            print value
            exit
        }'
}

# Move the newest time directory aside on every processor if it is
# incomplete on any of them. Time 0 is never touched.
check_newest_time() {
    local times newest prev p f fails=""
    times=$(list_times)
    newest=$(echo "$times" | tail -n 1)
    if [ -z "$newest" ] || ! awk -v t="$newest" 'BEGIN { exit !(t + 0 > 0) }'; then
        return 0
    fi
    prev=$(echo "$times" | awk -v n="$newest" '$1 + 0 > 0 && $1 + 0 < n + 0' | tail -n 1)
    [ -n "$prev" ] || say "time $newest: no earlier write to compare the file set with"
    for p in processor*; do
        if [ ! -d "$p/$newest" ]; then
            fails="$fails; $p/$newest missing"
            continue
        fi
        if [ -n "$prev" ] && [ -d "$p/$prev" ]; then
            if [ "$(cd "$p/$prev" && find . -type f | sort)" != \
                 "$(cd "$p/$newest" && find . -type f | sort)" ]; then
                fails="$fails; $p/$newest file set differs from $p/$prev"
            fi
        fi
        while IFS= read -r f; do
            [ -n "$f" ] || continue
            if [ ! -s "$f" ]; then
                fails="$fails; $f empty"
            elif ! tail -c 200 "$f" | grep -qF -- "$FOOTER"; then
                fails="$fails; $f has no OpenFOAM footer"
            fi
        done < <(find "$p/$newest" -type f | sort)
    done
    if [ -n "$fails" ]; then
        say "time $newest incomplete, moved aside to <processor>/$newest.incomplete_${SLURM_JOB_ID}:${fails#;}"
        for p in processor*; do
            [ -d "$p/$newest" ] && mv "$p/$newest" "$p/$newest.incomplete_${SLURM_JOB_ID}"
        done
    fi
    return 0
}

GOT_SIGNAL=0
TRAPPED=0
on_usr1() {
    GOT_SIGNAL=1
    TRAPPED=1
    say "USR1 received: setting stopAt writeNow"
    [ -f system/controlDict ] && set_stop_at writeNow
}
trap on_usr1 USR1

if [ -n "${OPENFOAM_MODULES:-}" ]; then
    module purge
    module load ${OPENFOAM_MODULES}
fi
. "$WM_PROJECT_DIR/bin/tools/RunFunctions"

cd "$CASE" || { echo "ERROR: cannot cd to $CASE" >&2; exit 1; }

# A previous segment that crashed after writeNow was set must not make this
# one stop at once.
[ "$GOT_SIGNAL" = 1 ] || set_stop_at endTime

JOB_INFO=$(scontrol -o show job "$SLURM_JOB_ID" 2>/dev/null)
TIME_LIMIT=$(job_field TimeLimit)
limit_s=$(limit_seconds "$TIME_LIMIT")
if [ -n "$limit_s" ] && [ "$limit_s" -lt 900 ]; then
    say "WARNING: time limit $TIME_LIMIT is under 900 s; USR1 comes ${SIGNAL_LEAD} s before it"
fi

check_newest_time
START_TIME=$(newest_time)
START_TIME=${START_TIME:-0}

# Initialise fields as the generated Allsolve does, once per case.
if [ ! -e .shipcfd_initialised ] && \
   ! awk -v t="$START_TIME" 'BEGIN { exit !(t + 0 > 0) }'; then
    init_steps=()
    [ -f system/topoSetDict ] && init_steps+=("topoSet")
    init_steps+=("setFields" "renumberMesh -overwrite")
    for step in "${init_steps[@]}"; do
        app=${step%% *}
        say "initialising: $step"
        srun -n ${SLURM_NTASKS} $step -parallel > "log.$app" 2>&1
        init_rc=$?
        if [ "$init_rc" -ne 0 ]; then
            say "$app failed (exit $init_rc); see $CASE/log.$app"
            exit "$init_rc"
        fi
    done
    echo "initialised by job ${SLURM_JOB_ID} on $(date +%F_%T)" > .shipcfd_initialised
fi

# Unique per-run log (JOB_ID) — never clobber a previous run's log/force
# history (a reused log name truncates the prior run).
LOG=log.interFoam_ta_${SLURM_JOB_ID}
[ "$AUTO_CONTINUE" = 1 ] && LOG=log.interFoam_ta_seg${SEGMENT}_${SLURM_JOB_ID}

# In the background so the USR1 trap runs while interFoam is still going;
# wait again after each trap until srun itself has exited (127: already
# reaped by the previous wait, whose status stands).
srun -n ${SLURM_NTASKS} interFoam -parallel > "$LOG" 2>&1 &
SRUN_PID=$!
rc=
while :; do
    TRAPPED=0
    wait "$SRUN_PID"
    w=$?
    [ "$w" -eq 127 ] && [ -n "$rc" ] && break
    rc=$w
    [ "$TRAPPED" = 1 ] || break
done

END_TIME=$(awk '$1 == "endTime" { sub(/;.*/, "", $2); print $2; exit }' system/controlDict)
REACHED_TIME=$(newest_time)
REACHED_TIME=${REACHED_TIME:-0}
reached_end=0
is_ge "$REACHED_TIME" "$(awk -v e="$END_TIME" 'BEGIN { print e * (1 - 1e-6) }')" && reached_end=1

# On success, copy the force history into $HOME
# (scratch filesystems are often purged). A partial/failed run leaves
# postProcessing in place — preserve it manually if you want to keep it.
if [ "$rc" -eq 0 ] && { [ "$GOT_SIGNAL" = 0 ] || [ "$reached_end" = 1 ]; }; then
    dest="$HOME/$(basename "$CASE")_ta_results_$(date +%F_%H%M)"
    cp -r postProcessing "$dest"
    echo "results preserved -> $dest"
    exit 0
fi
if [ "$rc" -ne 0 ]; then
    echo "interFoam exited $rc — postProcessing NOT auto-preserved" >&2
    exit "$rc"
fi

# Clean stop on USR1 below endTime.
set_stop_at endTime
say "stopped cleanly at t = $REACHED_TIME of $END_TIME (started at $START_TIME)"
if [ "$AUTO_CONTINUE" != 1 ]; then
    say "not resubmitting (SHIPCFD_AUTO_CONTINUE is not 1); submit the same command to continue"
    exit 3
fi
if grep -q "FOAM FATAL" "$LOG"; then
    say "not resubmitting: FOAM FATAL in $LOG"
    exit 3
fi
if is_ge "$START_TIME" "$REACHED_TIME"; then
    say "not resubmitting: no progress past t = $START_TIME"
    exit 3
fi
if [ "$SEGMENT" -ge "$MAX_SEGMENTS" ]; then
    say "not resubmitting: segment $SEGMENT reached SHIPCFD_MAX_SEGMENTS=$MAX_SEGMENTS"
    exit 3
fi

SCRIPT=$(job_command)
if [ ! -f "$SCRIPT" ]; then
    SCRIPT=${SCRIPT%" $CASE"}
fi
if [ -z "$SCRIPT" ] || [ ! -f "$SCRIPT" ]; then
    say "not resubmitting: cannot find this script from scontrol (Command='$SCRIPT')"
    exit 3
fi
opts=()
[ -n "${SLURM_JOB_ACCOUNT:-}" ] && opts+=(--account="$SLURM_JOB_ACCOUNT")
[ -n "${SLURM_JOB_PARTITION:-}" ] && opts+=(--partition="$SLURM_JOB_PARTITION")
[ -n "${SLURM_JOB_NUM_NODES:-}" ] && opts+=(--nodes="$SLURM_JOB_NUM_NODES")
opts+=(--ntasks="$SLURM_NTASKS")
if [ -n "${SLURM_MEM_PER_CPU:-}" ]; then
    opts+=(--mem-per-cpu="${SLURM_MEM_PER_CPU}M")
elif [ -n "${SLURM_MEM_PER_NODE:-}" ]; then
    opts+=(--mem="${SLURM_MEM_PER_NODE}M")
fi
[ -n "$limit_s" ] && opts+=(--time="$TIME_LIMIT")
[ -n "${SLURM_JOB_NAME:-}" ] && opts+=(--job-name="$SLURM_JOB_NAME")
opts+=(--chdir="${SLURM_SUBMIT_DIR:-$PWD}")
opts+=(--dependency=afterany:"$SLURM_JOB_ID")
opts+=(--export=ALL,SHIPCFD_SEGMENT=$((SEGMENT + 1)))

if next=$(sbatch --parsable "${opts[@]}" "$SCRIPT" "$CASE"); then
    say "submitted segment $((SEGMENT + 1)) as job $next"
    exit 0
fi
say "not resubmitting: sbatch failed"
exit 3

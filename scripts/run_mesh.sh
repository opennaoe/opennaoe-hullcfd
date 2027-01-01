#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
#SBATCH --job-name=shipcfd_mesh
#SBATCH --ntasks=48
#SBATCH --mem-per-cpu=3800M
# Choose a per-rank memory request that fits the available memory on the allocated nodes.
#SBATCH --time=06:00:00
#SBATCH --output=log.slurm.mesh.%j
#
# Rebuild ONLY the mesh for an existing case, then STOP — no solve.
#
# Usage:
#   export SBATCH_ACCOUNT=your-account   # your allocation
#   sbatch [--ntasks=N] scripts/run_mesh.sh <case_dir>
#
# Submit an exported case directory with fresh background-mesh settings.
# The job builds the mesh on the allocated ranks. Check mesh quality before solving.
#
# Core count follows SLURM_NTASKS so one script serves any hull/Fn and any
# partition width. SBATCH directives cannot read shell vars, so the in-file
# --ntasks=48 is only a default; override it (and the job name) on the
# command line — command-line flags beat in-file directives. Use --nodes=1
# and choose --ntasks for the node and memory available in your partition.
# Use `sinfo -o "%c"` to check node core counts. Without --nodes, Slurm
# may spread the ranks across many nodes and the solver runs slowly:
#   export SBATCH_ACCOUNT=your-account   # your allocation
#   sbatch --nodes=1 --ntasks=96 --job-name=kcs_Fn152_mesh \
#       scripts/run_mesh.sh cases/batch/kcs_Fn152
#
# OpenFOAM environment: the script loads OpenFOAM through environment
# modules on the compute node. Set OPENFOAM_MODULES to the line your cluster
# needs, which `module spider openfoam/v2412` prints (the modules to load
# first, then the OpenFOAM module itself). For example:
#   export OPENFOAM_MODULES="gcc/12.3 openmpi/4.1.5 openfoam/v2412"
# Leave it unset if OpenFOAM is already on the path on the compute nodes.

if [ -z "$1" ]; then
    echo "usage: sbatch scripts/run_mesh.sh <case_dir>  (export SBATCH_ACCOUNT first)" >&2
    exit 2
fi
CASE=$1

if [ -n "${OPENFOAM_MODULES:-}" ]; then
    module purge
    module load ${OPENFOAM_MODULES}
fi
. $WM_PROJECT_DIR/bin/tools/RunFunctions

cd "$CASE" || { echo "ERROR: cannot cd to $CASE" >&2; exit 1; }

# --- mesh build (refinement is snappy-native; no topoSet/refineMesh) ---
# Force numberOfSubdomains=SLURM_NTASKS so this standalone script always
# partitions the FRESH background blockMesh to match the allocation, regardless
# of what decomposeParDict the case currently holds. This decomposePar is SAFE
# because it partitions a new background mesh.
surfaceFeatureExtract                                       > log.surfaceFeatureExtract 2>&1
blockMesh                                                   > log.blockMesh 2>&1
foamDictionary -entry numberOfSubdomains -set ${SLURM_NTASKS} system/decomposeParDict > /dev/null
decomposePar                                                > log.decomposePar 2>&1
srun -n ${SLURM_NTASKS} snappyHexMesh -overwrite -parallel  > log.snappyHexMesh 2>&1
restore0Dir -processor
srun -n ${SLURM_NTASKS} checkMesh -parallel -latestTime     > log.checkMesh 2>&1

echo "Mesh build finished. Check mesh quality before starting the solver."

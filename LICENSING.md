<!-- SPDX-License-Identifier: CC-BY-4.0 -->
<!-- SPDX-FileCopyrightText: 2026 OpenNAOE -->
# Licensing

From version 2.0.0 the tool's own code is under the GNU General Public License, version 3 or (at your option) any later
version (`GPL-3.0-or-later`; the text is in `LICENSE`), with the additional permission below. Versions 1.0.0 to 1.0.19
were released under the OpenNAOE Tool Licence 1.0, which stays the licence of those versions.

Each file states its licence in an SPDX header, or in a `.license` file beside it. `NOTICE` lists the third-party
components. The source of each released version is at <https://github.com/opennaoe/opennaoe-hullcfd>, under the tag of the
version (`v2.0.0`).

## Additional permission for GSW-Python

`shipcfd/water_properties.py` uses GSW-Python, the Gibbs SeaWater (GSW) Oceanographic Toolbox of TEOS-10, for the density of
water. Setup installs it from the Python Package Index, unchanged, under its own licence
(`LICENSE.GSW-Python-3.6.23.txt`), which permits redistribution without modification only. Therefore:

> Additional permission under GNU GPL version 3 section 7
>
> If you modify this Program, or any covered work, by linking or combining it with GSW-Python (or a modified version of
> that library), containing parts covered by the terms of the licence of GSW-Python, the licensors of this Program grant you
> additional permission to convey the resulting work. Corresponding Source for a non-source form of such a combination
> shall include the source code for the parts of GSW-Python used as well as that of the covered work.

This permission applies to all files of the tool that are under `GPL-3.0-or-later`, except those in `templates/`,
`scripts/run_mesh.sh` and `scripts/run_solve_time_accurate.sh`, which do not use GSW-Python.

## Your hulls and results

No rights are claimed in the hulls you load, or in the results, pictures and reports that the tool produces for you. The case
files that it writes contain the text of the templates, which is under `GPL-3.0-or-later`.

## The parts and OpenFOAM

| Part | How it relates to OpenFOAM | Licence |
|---|---|---|
| OpenFOAM dictionaries in `templates/` (`controlDict`, `fvSchemes`, `fvSolution`, `snappyHexMeshDict`, `0.orig/*` and the rest) | Developed starting from the DTCHullMoving tutorial of OpenFOAM v2412; the single-phase dictionaries of the Quick estimate in `templates/quick_estimate/` also follow the simpleFoam motorBike tutorial. `fvOptions.j2` holds the coded sources that OpenFOAM compiles against its own libraries at run time, on the user's computer. | GPL-3.0-or-later, as the tutorials require |
| Run scripts in `templates/` (`Allmesh`, `Allsolve`, `Allreconstruct`) and the cluster run scripts `scripts/run_mesh.sh` and `scripts/run_solve_time_accurate.sh` | Source OpenFOAM's `RunFunctions` | GPL-3.0-or-later |
| `shipcfd/` (case preparation, meshing control, execution, post-processing, the local interface), `tools/`, the other scripts in `scripts/`, the installers and launchers | Write case files from the templates, run OpenFOAM's executables as separate processes and read their output files. They link no OpenFOAM library. | GPL-3.0-or-later, with the additional permission above |
| `shipcfd/quick_estimate/holtrop.py` | None. The resistance terms of Holtrop and Mennen (1982) with Holtrop (1984), from the Python implementation of the OpenNAOE Resistance and Propulsion tool | MIT (`LICENSES/MIT.txt`) |
| `shipcfd/fonts/` | None. The Arimo fonts of the reports, version 1.33, regular and bold, reduced to the characters a report can use. Copyright 2010 Google Inc. | SIL Open Font License 1.1 (`LICENSES/OFL-1.1.txt`) |
| The analytic Wigley example | None | CC0 1.0 |
| Documentation and computed validation records | Prose and the project's own results | CC BY 4.0 |

Setup installs OpenFOAM v2412 from OpenCFD's packages, under their own licence. The tool is distributed without any OpenFOAM
binary.

## Name, logo and icon

The OpenNAOE name and logo and the icon of the tool are not licensed (`LICENSES/LicenseRef-OpenNAOE-NotLicensed.txt`). The
tool works with other artwork in their place. A modified version says that it is modified, and does not present itself as
OpenNAOE's.

## Copyright

Copyright 2026 OpenNAOE, the project of Mohammed Abdul Hannan, who holds this copyright.

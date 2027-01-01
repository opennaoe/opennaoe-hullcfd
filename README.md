<!-- SPDX-License-Identifier: CC-BY-4.0 -->
<!-- SPDX-FileCopyrightText: 2026 OpenNAOE -->

# OpenNAOE Hull Resistance CFD

**Version 2.0.0** · [Windows download and requirements](https://opennaoe.org/tools/ship-resistance/) · [Installation and use](https://opennaoe.org/tools/ship-resistance/install/) · [Build from source](BUILD.md)

Calculate the calm-water resistance of a fixed, symmetric hull at model scale. Import an STL or OBJ hull, or start with the analytic Wigley example. HullCFD prepares the mesh, runs OpenFOAM v2412 on your computer and displays the forces and flow fields.

## Choose the calculation

| | Quick estimate | Time-domain simulation |
|---|---|---|
| Use it to | Compare resistance across speeds | Examine waves, forces and their evolution |
| Flow | Steady water flow below the still waterplane with simpleFoam | Air and water in physical time with interFoam |
| Resistance | Mean over iterations 3,001–4,000 plus empirical wave, bulb and immersed-transom terms | Mean over a selected time interval |
| Free surface | No calculated waves | Elevation, saved views and animation |
| Interrupted run | Start the solve again | Continue from a complete saved time |

## First calculation

1. Open **Method** and choose **Quick estimate**. Under **Hull**, select the Wigley example.
2. Enter a project name and check the dimensions, water properties and speed. Save the case under **Mesh setup**.
3. Build the mesh, check its quality and start the solve. Review the force history and wall resolution in **Results**.
4. Inspect **Visualization**. Export a PDF or HTML report and CSV data. To study wave elevation, run a separate **Time-domain simulation**.

The hull stays fixed at the specified draught. The calculation excludes sinkage, trim, propulsion and ship motions. Results apply to the model at the specified speed. Use **Verification and validation** in the application to check the comparison hulls, operating range and limitations before interpreting a result. The numerical uncertainty is not established.

## Source and citation

The [build instructions](BUILD.md) cover local execution, automated checks and the Windows installer. See [Contributing](CONTRIBUTING.md) for changes and reproducible examples.

To cite the tool, use the reference given on its [Zenodo record](https://doi.org/10.5281/zenodo.24573444), which holds every version.

The software is released under the [GNU General Public License, version 3 or later](LICENSE), with an additional permission for GSW-Python. See [licensing by component](LICENSING.md) and [third-party notices](NOTICE). The documentation is under CC BY 4.0. The OpenNAOE name, logo and icons are not licensed.

This offering is not approved or endorsed by OpenCFD Limited, producer and distributor of the OpenFOAM software and owner of the OPENFOAM® and OpenCFD® trade marks.

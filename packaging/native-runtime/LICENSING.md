# OpenNAOE Hull Resistance CFD licences

Copyright 2026 OpenNAOE, the project of Mohammed Abdul Hannan, who holds this copyright.

The application, including its browser interface, its case templates and its run scripts, is under the GNU General Public License, version 3 or (at your option) any later version, with the additional permission below. The full terms are in LICENSE. The source of this version is at https://github.com/opennaoe/opennaoe-hullcfd, under the tag v2.0.0.

Versions 1.0.0 to 1.0.19 were released under the OpenNAOE Tool Licence 1.0, which stays the licence of those versions.

## Additional permission for GSW-Python

The application uses GSW-Python, the Gibbs SeaWater (GSW) Oceanographic Toolbox of TEOS-10, for the density of water. Setup installs it from the Python Package Index, unchanged, under its own licence (LICENSE.GSW-Python-3.6.23.txt), which permits redistribution without modification only. Therefore:

> Additional permission under GNU GPL version 3 section 7
>
> If you modify this Program, or any covered work, by linking or combining it with GSW-Python (or a modified version of
> that library), containing parts covered by the terms of the licence of GSW-Python, the licensors of this Program grant you
> additional permission to convey the resulting work. Corresponding Source for a non-source form of such a combination
> shall include the source code for the parts of GSW-Python used as well as that of the covered work.

This permission applies to all parts of the application that are under GPL-3.0-or-later, except the files in templates/, scripts/run_mesh.sh and scripts/run_solve_time_accurate.sh, which do not use GSW-Python.

## Your hulls and results

No rights are claimed in the hulls you load, or in the results, pictures and reports that the application produces for you. The case files that it writes contain the text of the templates, which is under GPL-3.0-or-later.

## Other parts

The OpenFOAM case dictionaries and coded sources in templates/ were developed starting from tutorials of OpenFOAM v2412, and the run scripts use its RunFunctions; their headers identify their origins. The application runs OpenFOAM's executables as separate processes and links no OpenFOAM library.

The resistance terms of Holtrop and Mennen (1982) with Holtrop (1984) that the Quick estimate uses come from the Python implementation of the OpenNAOE Resistance and Propulsion tool and are under the MIT licence; the text is in LICENSES/MIT.txt.

The original explanatory text in the application is also available under CC BY 4.0. The analytic Wigley example is under CC0. The Arimo fonts of the reports are under the SIL Open Font License 1.1, in LICENSES/OFL-1.1.txt. The OpenNAOE name and logo and the icon of the tool are not licensed. A modified version says that it is modified, and does not present itself as OpenNAOE's. The applicable texts are in LICENSES/. NOTICE gives the third-party acknowledgements.

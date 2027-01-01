# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Quick estimate: calm-water resistance of a fixed hull from a double-body solve.

The viscous resistance, its shear and pressure parts, comes from a steady single-phase
RANS solve below the still waterplane (``simpleFoam``, a double body). The wave, bulb and
immersed-transom parts come from the empirical method of Holtrop and Mennen (1982) with the
revisions of Holtrop (1984), evaluated on the hull form measured below the waterplane:

    C_T = C_V + C_W + C_B + C_TR,   with C_V = C_shear + C_viscous_pressure.

The recipe (mesh, solver settings, iterations and how the force history is read) is the one
whose results were compared with towing-tank measurements on the KCS, DTC, Series 60 and
Wigley hulls. It is frozen in :mod:`shipcfd.quick_estimate.case` and
:mod:`shipcfd.quick_estimate.reading`; a change to it is a new recipe identifier.

Modules:

``case``       the double-body case, made from the free-surface case the tool builds;
``reading``    the force history of the solve: completeness, settlement, C_V and its parts;
``hull_form``  the hull form below the waterplane, the bulb rule and the transom area;
``holtrop``    the wave, bulb and transom terms (Holtrop and Mennen, 1982; Holtrop, 1984);
``estimate``   the result: every term, the total and every condition that limits it;
``report``     the result as a page.
"""

METHOD = "quick_estimate"
NAME = "Quick estimate"
RECIPE_ID = "quick-estimate/1"
RESULT_SCHEMA = "shipcfd.quick-estimate/1"

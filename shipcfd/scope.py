# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""The tool's name and its one statement of scope.

Every place that states the scope takes it from ``SCOPE``, word for word: the
interface's first page, How it works and printed pages,
the run record, the configuration files and project files the tool writes, the
HTML and PDF reports, the reproduction bundle's instructions, the cluster handoff and the
offline demo. Data files (CSV and JSON tables of results) hold data only. A
record saved earlier and opened again keeps the text it was saved with, and a
document derived from such a run (its analysis record, HTML report,
reproduction bundle and cluster handoff) states this version's text and, beside
it, the run's own text or that the run recorded none (``run_scope_lines``).
The Verification and validation page states ``SCOPE_ON_EVIDENCE_PAGE``, the same
text without the sentence that points to that page.
"""

from __future__ import annotations

# The public name; "HullCFD" is only the
# short name of the installed app and its shortcut.
NAME = "Hull Resistance CFD"
FULL_NAME = "OpenNAOE Hull Resistance CFD"

# What the tool calculates, its use with its evidence, and where the evidence is shown. The
# Verification and validation page states the first two sentences only, since the third points to that page.
SCOPE_ON_EVIDENCE_PAGE = (
    "OpenNAOE Hull Resistance CFD simulates the calm-water resistance of a fixed "
    "hull with OpenFOAM. It supports learning, teaching and early design "
    "exploration with documented numerical benchmarks and measured comparisons."
)
SCOPE = SCOPE_ON_EVIDENCE_PAGE + " Please visit Verification and validation for details."

# The first lines of a configuration file the tool writes (YAML comments, so
# that the parsed settings are unchanged).
CONFIG_HEADER = f"# {FULL_NAME}: configuration of a run\n# Scope: {SCOPE}\n"

# A run whose record was saved before records carried a scope statement.
NOT_RECORDED = "This run's record states no scope; it was saved by a version of the tool that did not record one."


def run_scope(data):
    """The scope statement a run's record (its input.json) was saved with, or None if it states none."""
    text = data.get("scope") if isinstance(data, dict) else None
    return text if isinstance(text, str) and text.strip() else None


def run_scope_lines(data):
    """The scope lines of a document derived from a run: this version's statement, word for word, then the run's
    own statement when it differs, or NOT_RECORDED when it has none. A document made from an earlier run thus never
    presents today's statement as the one that run was saved with."""
    saved = run_scope(data)
    lines = [f"Scope: {SCOPE}"]
    if saved is None:
        lines.append(NOT_RECORDED)
    elif saved != SCOPE:
        lines.append(f"Scope recorded with this run: {saved}")
    return lines

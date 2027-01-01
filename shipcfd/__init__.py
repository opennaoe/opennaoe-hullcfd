# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
from importlib.machinery import EXTENSION_SUFFIXES


NATIVE_BUILD = __file__.endswith(tuple(EXTENSION_SUFFIXES))


def command_name(command):
    """Display the entry point appropriate to this distribution."""
    return f"hullcfd {command}" if NATIVE_BUILD else f"python -m {__name__}.{command}"

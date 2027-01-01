# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Save incomplete form edits separately from validated, executable cases."""
import base64
import hashlib

from shipcfd.gui.uploads import resolve_upload, upload_info
from shipcfd.gui.workspace import InputError
from shipcfd.methods import METHODS

FIELDS = {
    "file-unit": "units_to_metres", "scale-denominator": "scale_denominator",
    "orientation": "orientation", "trust-declared-orientation": "trust_declared_orientation",
    "draught": "draught", "volume": "volume", "length": "length", "area": "area",
    "beam": "beam", "form-factor": "form_factor", "rho": "rho", "nu": "nu",
    "water-type": "water_type", "water-temperature": "water_temperature_c",
    "speed-unit": "speed_unit", "speeds": "fn_sweep", "mesh-preset": "mesh_preset",
    "cores": "n_cores", "process-mode": "process_mode", "keel-to-z0": "keel_to_z0",
    "method": "method",
}
# Yes-or-no choices. A draft saved before a choice existed does not have it; it is then "no".
CHOICES = {"trust-declared-orientation", "keel-to-z0"}
# Fields a draft need not have: a later yes-or-no choice, and the calculation method, which the
# page saves only when it offers more than one.
LATER_CHOICES = {"keel-to-z0", "method"}


def validate_draft(value, workspace_path):
    if not isinstance(value, dict) or set(value) != {
        "schema", "filename", "hull_upload_id", "hull_sha256", "fields"
    } or value["schema"] != "shipcfd.setup-draft/1":
        raise InputError("Unsupported saved setup draft")
    fields = value["fields"]
    if not isinstance(fields, dict) or not set(FIELDS) - LATER_CHOICES <= set(fields) <= set(FIELDS):
        raise InputError("The saved draft has missing or unsupported input fields")
    for key, item in fields.items():
        if key in CHOICES:
            if type(item) is not bool:
                raise InputError("Invalid saved bow-direction choice" if key == "trust-declared-orientation"
                                 else "Invalid saved vertical-datum choice")
        elif not isinstance(item, str) or len(item) > (4096 if key == "speeds" else 128):
            raise InputError("Invalid saved draft input")
    # A draft may hold no choice of method yet (""), never a name the tool does not have.
    if fields.get("method", "") not in ("", *METHODS):
        raise InputError("Invalid saved calculation method")
    # Numeric/required-input checks belong to case preparation. A draft may
    # contain blanks and invalid values; it must never become an executable case.
    try:
        resolve_upload(workspace_path, value["hull_upload_id"], value["filename"])
        info = upload_info(workspace_path, value["hull_upload_id"])
    except (ValueError, OSError) as exc:
        raise InputError(str(exc)) from exc
    if value["hull_sha256"] != info["sha256"]:
        raise InputError("The draft's hull no longer matches its saved upload")


def input_draft(data, workspace_path):
    """A small comparable form snapshot; geometry bytes stay in the input/upload."""
    if data is None:
        return None
    fields = {}
    defaults = {"speed_unit": "fn", "form_factor": 0, "water_temperature_c": 15,
                "process_mode": "automatic"}
    for field, key in FIELDS.items():
        # The method is part of the snapshot only where the input names one, so that an input
        # prepared before the tool had methods compares as it did.
        if field == "method" and "method" not in data:
            continue
        value = data.get(key, defaults.get(key))
        if field in CHOICES:
            fields[field] = value is True
        elif field == "speeds":
            fields[field] = ", ".join(map(str, value or []))
        elif field == "water-type":
            fields[field] = value if value in {"fresh", "sea"} else "manual"
        elif field == "mesh-preset":
            fields[field] = value if value in {"coarse", "fine-fs-coarse", "extra-fine"} else ""
        else:
            fields[field] = "" if value is None else str(value)
    if data.get("hull_upload_id"):
        digest = upload_info(workspace_path, data["hull_upload_id"])["sha256"]
    else:
        digest = hashlib.sha256(base64.b64decode(data["hull_base64"], validate=True)).hexdigest()
    return {"filename": data["filename"], "hull_sha256": digest, "fields": fields}

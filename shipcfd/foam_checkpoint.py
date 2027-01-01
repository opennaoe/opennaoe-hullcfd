# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Conservative, streaming inspection of saved OpenCFD field files.

This is a file-integrity check, not a replacement for OpenFOAM or a numerical
validation. Only the ordinary field/list formats written by our fixed interFoam
cases are accepted. No dictionary directives, variable expansion or code runs.
Binary lists use the architecture in FoamFile and exact raw byte counts (there
is no whitespace between their opening delimiter and the binary payload).
Framing reference: OpenCFD v2412 OSstream::beginRawWrite/endRawWrite,
https://api.openfoam.com/2412/OSstream_8C_source.html . This module implements
its own conservative reader; no upstream implementation is incorporated.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from io import BufferedReader, BytesIO
from pathlib import Path

import numpy


class FieldReadError(ValueError):
    pass


_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z")
_COMPONENTS = {
    "scalar": 1,
    "vector": 3,
    "sphericalTensor": 1,
    "symmTensor": 6,
    "tensor": 9,
    "label": 1,
}

# Fields created by the fixed interFoam/kOmegaSST case but not necessarily
# present in 0.orig. Required fields take their authority from frozen 0.orig,
# never this convenience map. Unknown additional fields are not restart proof.
# OpenCFD v2412 createAlphaFluxes.H writes alphaPhi0.<phase> as phi*alpha:
# https://api.openfoam.com/2412/createAlphaFluxes_8H_source.html .
SOLVER_FIELD_SCHEMAS = {
    "p": ("volScalarField", (1, -1, -2, 0, 0, 0, 0)),
    "rho": ("volScalarField", (1, -3, 0, 0, 0, 0, 0)),
    # interFoam initCorrectPhi.H AUTO_WRITEs this when correctPhi=yes.
    # OpenCFD v2412: dimTime/dimDensity, not an arbitrary auxiliary field.
    # https://api.openfoam.com/2412/initCorrectPhi_8H_source.html
    "rAU": ("volScalarField", (-1, 3, 1, 0, 0, 0, 0)),
    "phi": ("surfaceScalarField", (0, 3, -1, 0, 0, 0, 0)),
    "rhoPhi": ("surfaceScalarField", (1, 0, -1, 0, 0, 0, 0)),
    "alphaPhi.water": ("surfaceScalarField", (0, 3, -1, 0, 0, 0, 0)),
    "alphaPhi0.water": ("surfaceScalarField", (0, 3, -1, 0, 0, 0, 0)),
    "alpha.air": ("volScalarField", (0, 0, 0, 0, 0, 0, 0)),
    "yPlus": ("volScalarField", (0, 0, 0, 0, 0, 0, 0)),
}

# Solver restart bookkeeping is not a cell or face field. OpenCFD v2412
# initContinuityErrs.H constructs this READ_IF_PRESENT/AUTO_WRITE dimensionless
# UniformDimensionedField<scalar>; UniformDimensionedField::writeData emits
# exactly a dimensions entry and one scalar value (source package
# openfoam2412-source 2412.260127-1).
SOLVER_UNIFORM_SCHEMAS = {
    "uniform/cumulativeContErr": {
        "class": "uniformDimensionedScalarField",
        "dimensions": (0, 0, 0, 0, 0, 0, 0),
    },
}


def saved_field_schema(name, frozen):
    """Resolve old-time fields using the trusted current-field schema.

    OpenCFD GeometricField names history fields <name>_0 recursively. Alpha
    subcycling can save alpha.water_0 with Euler time integration. A suffix
    never authorizes an unknown base or changes its class or dimensions.
    Checked in GeometricField.C of the official v2412 source package.
    """
    if name in SOLVER_UNIFORM_SCHEMAS:
        return SOLVER_UNIFORM_SCHEMAS[name]
    # GeometricField histories are direct children of a time directory.
    # A suffix must not authorize an unrecognised nested bookkeeping file.
    if "/" in name:
        return None
    base = name
    while True:
        if base in frozen:
            return frozen[base]
        if base in SOLVER_FIELD_SCHEMAS:
            field_class, dimensions = SOLVER_FIELD_SCHEMAS[base]
            return {"class": field_class, "dimensions": dimensions}
        if not base.endswith("_0"):
            return None
        base = base[:-2]

# OpenCFD v2412 functionObjects persist optional state in this one IOdictionary.
# Its placement may be master-only, unlike physical fields and uniform/time.
# https://api.openfoam.com/2412/functionObjectProperties_8H_source.html
AUXILIARY_PROPERTIES = "uniform/functionObjects/functionObjectProperties"


@dataclass(frozen=True)
class _List:
    kind: str
    count: int
    minimum: float | int | None = None
    maximum: float | int | None = None


class _Reader:
    def __init__(self, stream, check=None):
        self.stream, self.check = stream, check
        self.pending = None
        self.binary = False
        self.endian, self.scalar, self.label = "<", "d", "i"
        self.depth = 0

    def pulse(self):
        if self.check:
            self.check()

    def _char(self):
        return self.stream.read(1)

    def token(self):
        self.pulse()
        if self.pending is not None:
            value, self.pending = self.pending, None
            return value
        while True:
            char = self._char()
            if not char:
                return None
            if char.isspace():
                continue
            if char == b"/":
                following = self.stream.peek(1)[:1]
                if following == b"/":
                    self._char()
                    while True:
                        line = self.stream.readline(65536)
                        self.pulse()
                        if not line or line.endswith(b"\n"):
                            break
                    continue
                if following == b"*":
                    self._char()
                    last = b""
                    count = 0
                    while True:
                        char = self._char()
                        if not char:
                            raise FieldReadError("Unterminated field comment")
                        if last == b"*" and char == b"/":
                            break
                        last = char
                        count += 1
                        if count % 65536 == 0:
                            self.pulse()
                        if count > 16 * 1024 * 1024:
                            raise FieldReadError("Saved field comment is too long")
                    continue
            break
        if char in b"{}()[];":
            return char.decode("ascii")
        if char == b'"':
            value = bytearray()
            escaped = False
            while True:
                char = self._char()
                if not char:
                    raise FieldReadError("Unterminated field string")
                if char == b'"' and not escaped:
                    break
                value.extend(char)
                escaped = char == b"\\" and not escaped
                if len(value) > 65536:
                    raise FieldReadError("Field token is too long")
            return self._text(value)
        value = bytearray(char)
        while True:
            following = self.stream.peek(1)[:1]
            if not following or following.isspace() or following in b'{}()[];"':
                break
            value.extend(self._char())
            if len(value) > 65536:
                raise FieldReadError("Field token is too long")
        result = self._text(value)
        if result.startswith(("#", "$")):
            raise FieldReadError(
                "Unresolved dictionary directives or variables in saved field"
            )
        if result.lower() in {"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity"}:
            raise FieldReadError("Nonfinite saved field value")
        if _NUMBER.fullmatch(result) and not math.isfinite(float(result)):
            raise FieldReadError("Nonfinite saved field value")
        return result

    @staticmethod
    def _text(value):
        try:
            result = value.decode("ascii")
        except UnicodeError as exc:
            raise FieldReadError(
                "Unexpected binary bytes outside a typed field list"
            ) from exc
        if any(ord(c) < 32 for c in result):
            raise FieldReadError("Control byte in field text")
        return result

    def peek(self):
        if self.pending is None:
            self.pending = self.token()
        return self.pending

    def expect(self, value):
        if self.token() != value:
            raise FieldReadError(f"Expected {value!r} in saved field")

    def header(self, object_name):
        self.expect("FoamFile")
        self.expect("{")
        header = self.dictionary("}")
        if (
            header.get("version") != ["2.0"]
            or header.get("format") not in (["ascii"], ["binary"])
            or not isinstance(header.get("object"), list)
            or len(header["object"]) != 1
            or (object_name is not None and header["object"] != [object_name])
            or not isinstance(header.get("class"), list)
            or len(header["class"]) != 1
            or not isinstance(header["class"][0], str)
        ):
            raise FieldReadError("Unsupported or mismatched FoamFile header")
        self.binary = header["format"] == ["binary"]
        if self.binary:
            arch = header.get("arch", [])
            match = (
                re.fullmatch(r"(LSB|MSB);label=(32|64);scalar=(32|64)", arch[0])
                if len(arch) == 1
                else None
            )
            if not match:
                raise FieldReadError("Binary field has no supported architecture")
            self.endian = "<" if match[1] == "LSB" else ">"
            self.label = "i" if match[2] == "32" else "q"
            self.scalar = "f" if match[3] == "32" else "d"
        return header

    def dictionary(self, end=None):
        self.depth += 1
        if self.depth > 64:
            raise FieldReadError("Saved field dictionary is too deeply nested")
        result = {}
        while True:
            key = self.token()
            if key == end:
                break
            if key is None or key in "{}()[];":
                raise FieldReadError("Incomplete saved field dictionary")
            if key in result or len(result) >= 10000:
                raise FieldReadError("Duplicate or excessive saved dictionary entries")
            if self.peek() == "{":
                self.token()
                result[key] = self.dictionary("}")
                if self.peek() == ";":
                    self.token()
            else:
                terms = []
                while self.peek() != ";":
                    if self.peek() is None or self.peek() == "}":
                        raise FieldReadError("Missing saved field statement terminator")
                    terms.append(self.term())
                    if len(terms) > 10000:
                        raise FieldReadError("Excessive saved field statement length")
                self.token()
                if not terms:
                    raise FieldReadError("Empty saved field statement")
                result[key] = terms
        self.depth -= 1
        return result

    def term(self):
        value = self.token()
        if value in ("(", "["):
            self.depth += 1
            if self.depth > 64:
                raise FieldReadError("Saved field list is too deeply nested")
            end = ")" if value == "(" else "]"
            values = []
            while self.peek() != end:
                if self.peek() is None or len(values) >= 10000:
                    raise FieldReadError("Incomplete or oversized untyped field list")
                values.append(self.term())
            self.token()
            self.depth -= 1
            return values
        if value is None or value in "{}()[];":
            raise FieldReadError("Unexpected saved field delimiter")
        if value == "nonuniform":
            kind = self.token()
            match = re.fullmatch(
                r"List<(scalar|vector|sphericalTensor|symmTensor|tensor|label)>",
                kind or "",
            )
            if not match:
                raise FieldReadError("Unsupported saved field list type")
            return self.typed_list(match[1])
        return value

    def typed_list(self, kind):
        count = self.token()
        if (
            not isinstance(count, str)
            or len(count) > 16
            or not re.fullmatch(r"\d+", count)
        ):
            raise FieldReadError("Missing saved field list count")
        count = int(count)
        if count > 2**40:
            raise FieldReadError("Impossible saved field list count")
        components = _COMPONENTS[kind]
        minimum = maximum = None

        def observe(value):
            nonlocal minimum, maximum
            if not math.isfinite(value):
                raise FieldReadError("Nonfinite saved field value")
            minimum = value if minimum is None else min(value, minimum)
            maximum = value if maximum is None else max(value, maximum)

        if self.binary:
            # OpenCFD omits the raw block entirely for a zero-sized list.
            if count:
                self.expect("(")
                code = self.label if kind == "label" else self.scalar
                item = numpy.dtype(self.endian + code)
                remaining = count * components
                while remaining:
                    self.pulse()
                    # Bound allocation to this chunk (2 MiB of doubles). Array
                    # checks are about 20 times faster than unpacking each value
                    # into a Python number; the checks are the same.
                    take = min(remaining, 262144)
                    data = self.stream.read(take * item.itemsize)
                    if len(data) != take * item.itemsize:
                        raise FieldReadError("Truncated binary saved field list")
                    numbers = numpy.frombuffer(data, dtype=item)
                    if kind != "label" and not numpy.isfinite(numbers).all():
                        raise FieldReadError("Nonfinite saved field value")
                    convert = int if kind == "label" else float
                    low, high = convert(numbers.min()), convert(numbers.max())
                    minimum = low if minimum is None else min(minimum, low)
                    maximum = high if maximum is None else max(maximum, high)
                    remaining -= take
                # Read exactly the delimiter, without skipping possible binary
                # whitespace: a short list must never consume the next token.
                if self._char() != b")":
                    raise FieldReadError(
                        "Binary saved field list length does not match its count"
                    )
            elif self.peek() == "(":
                self.token()
                self.expect(")")
        else:
            opening = self.token()
            if opening not in ("(", "{"):
                raise FieldReadError("Missing saved field list delimiter")
            size = 1 if opening == "{" and count else count
            for _ in range(size):
                if components > 1:
                    self.expect("(")
                for _ in range(components):
                    value = self.token()
                    if not isinstance(value, str) or not _NUMBER.fullmatch(value):
                        raise FieldReadError(
                            "Invalid saved field numeric value or list count"
                        )
                    if kind == "label" and not re.fullmatch(r"[+-]?\d+", value):
                        raise FieldReadError("Invalid saved mesh label")
                    observe(int(value) if kind == "label" else float(value))
                if components > 1:
                    self.expect(")")
            self.expect("}" if opening == "{" else ")")
        return _List(kind, count, minimum, maximum)


def _number(value):
    return (
        isinstance(value, str)
        and bool(_NUMBER.fullmatch(value))
        and math.isfinite(float(value))
    )


def _uniform(value, kind):
    if not isinstance(value, list) or len(value) != 2 or value[0] != "uniform":
        return False
    item = value[1]
    return (
        _number(item)
        if _COMPONENTS[kind] == 1
        else isinstance(item, list)
        and len(item) == _COMPONENTS[kind]
        and all(_number(x) for x in item)
    )


def mesh_sizes(parent: Path, check=None):
    """Read the owner/neighbour lists, independently of descriptive comments."""
    sizes = {}
    for name in ("owner", "neighbour"):
        path = parent / "constant/polyMesh" / name
        with path.open("rb") as stream:
            reader = _Reader(stream, check)
            header = reader.header(name)
            if header["class"] != ["labelList"]:
                raise FieldReadError("Unsupported initialized mesh addressing list")
            values = reader.typed_list("label")
            if reader.token() is not None or (
                values.minimum is not None and values.minimum < 0
            ):
                raise FieldReadError("Invalid initialized mesh addressing")
        sizes[name] = values
    owner, neighbour = sizes["owner"], sizes["neighbour"]
    if not owner.count or owner.maximum is None or neighbour.count > owner.count:
        raise FieldReadError("Empty or inconsistent initialized mesh addressing")
    last_cell = max(
        owner.maximum, neighbour.maximum if neighbour.maximum is not None else -1
    )
    with (parent / "constant/polyMesh/boundary").open("rb") as stream:
        reader = _Reader(stream, check)
        if reader.header("boundary")["class"] != ["polyBoundaryMesh"]:
            raise FieldReadError("Unsupported initialized mesh boundary")
        count = reader.token()
        if (
            not isinstance(count, str)
            or not re.fullmatch(r"\d{1,6}", count)
            or int(count) > 10000
        ):
            raise FieldReadError("Invalid initialized mesh patch count")
        reader.expect("(")
        patches = {}
        next_face = neighbour.count
        for _ in range(int(count)):
            name = reader.token()
            if not isinstance(name, str) or name in patches or name in "{}()[];":
                raise FieldReadError("Invalid initialized mesh patch name")
            reader.expect("{")
            patch = reader.dictionary("}")
            faces, start = patch.get("nFaces"), patch.get("startFace")
            if (
                not isinstance(faces, list)
                or len(faces) != 1
                or not re.fullmatch(r"\d{1,16}", str(faces[0]))
                or start != [str(next_face)]
            ):
                raise FieldReadError("Invalid initialized mesh patch addressing")
            patches[name] = int(faces[0])
            next_face += int(faces[0])
        reader.expect(")")
        if reader.token() is not None or next_face != owner.count:
            raise FieldReadError(
                "Initialized mesh patch faces do not cover its boundary"
            )
    return {"vol": int(last_cell) + 1, "surface": neighbour.count, "patches": patches}


def field_header(path: Path, check=None):
    with path.open("rb") as stream:
        # The shipped initial alpha.water dictionary retains object alpha;
        # saved output is checked against its actual filename below.
        return _Reader(stream, check).header(None)


def _dimensions(terms):
    if (
        not isinstance(terms, list)
        or len(terms) != 1
        or not isinstance(terms[0], list)
        or len(terms[0]) != 7
        or not all(_number(value) for value in terms[0])
    ):
        raise FieldReadError("Missing or invalid field dimensions")
    try:
        values = tuple(Decimal(value) for value in terms[0])
    except InvalidOperation as exc:
        raise FieldReadError("Invalid field dimension exponent") from exc
    if not all(value.is_finite() for value in values):
        raise FieldReadError("Nonfinite field dimension exponent")
    return values


def field_schema(path: Path, check=None):
    """Read literal class/dimensions from the frozen initial-field prefix.

    Initial templates legitimately contain includes and $internalField later
    in their bodies. Read at most 64 KiB and stop after the literal dimensions;
    do not evaluate or even scan those later expressions into authority.
    """
    with path.open("rb") as stream:
        prefix = stream.read(65536)
    reader = _Reader(BufferedReader(BytesIO(prefix)), check)
    header = reader.header(None)
    for _ in range(32):
        key = reader.token()
        if key is None or key in {"internalField", "boundaryField"}:
            break
        if key in "{}()[];":
            raise FieldReadError("Invalid frozen field dimension prefix")
        terms = []
        while reader.peek() != ";":
            if reader.peek() is None or len(terms) >= 32:
                raise FieldReadError("Missing frozen field dimensions")
            terms.append(reader.term())
        reader.token()
        if key == "dimensions":
            return {
                "class": header["class"][0],
                "dimensions": [str(value) for value in _dimensions(terms)],
            }
    raise FieldReadError("Frozen initial field has no literal dimension vector")


# The case's controlDict sets timePrecision 6 (templates/controlDict.j2). OpenFOAM raises
# it by one where two times would share a name, up to Time::maxPrecision_ = 3 - log10(SMALL),
# which is 18 in double precision.
TIME_PRECISION = 6
MAX_TIME_PRECISION = 18


def time_is_named(value, name):
    """Whether OpenFOAM names the time `value` by the directory name `name`.

    Time::timeName writes a time in general format with timePrecision significant
    digits: 6 unless the case sets more, and the solver raises it where two times
    would otherwise share a name. A time saved on the write grid has a value that
    is its name. A time saved between scheduled writes, as by "stopAt writeNow",
    has a value with more digits than its name: the step at
    0.1572712... s is saved in the directory 0.157271. Time::setControls starts a
    continuation from the directory's name and accepts a stored value that names
    the same time.

    The name must be the text OpenFOAM writes, not a number equal to it: for a
    precision p from TIME_PRECISION up to MAX_TIME_PRECISION, the value in C's "%g"
    form with p significant digits (which is the general format of a C++ stream,
    and Python's "g") is the name, character for character. "1e-5", "1.00000e-05",
    "+1e-05" and "01e-05" are equal in value to "1e-05" and are not its name; nor
    is "0.1572710" a name of 0.157271. A directory renamed to such a
    form is therefore refused.
    """
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    if not isinstance(name, str) or not math.isfinite(number):
        return False
    return any(
        format(number, f".{precision}g") == name
        for precision in range(TIME_PRECISION, MAX_TIME_PRECISION + 1)
    )


def validate_field(
    path: Path,
    *,
    time_value,
    sizes,
    expected_class=None,
    expected_dimensions=None,
    auxiliary_properties=False,
    allowed_patch_types=None,
    check=None,
):
    """Read all field bytes and check syntax, count and finite numeric values."""
    with path.open("rb") as stream:
        reader = _Reader(stream, check)
        header = reader.header(path.name)
        field_class = header["class"][0]
        if expected_class and field_class != expected_class:
            raise FieldReadError("Saved field class differs from the initial field")
        location = header.get("location")
        if auxiliary_properties:
            if (
                tuple(path.parts[-3:]) != tuple(AUXILIARY_PROPERTIES.split("/"))
                or field_class != "dictionary"
                or not isinstance(location, list)
                or len(location) != 1
            ):
                raise FieldReadError("Invalid function-object properties identity")
            local = "uniform/functionObjects"
            if location != [local]:
                parts = location[0].split("/")
                if (
                    len(parts) != 3
                    or "/".join(parts[1:]) != local
                    or not _number(parts[0])
                    or float(parts[0]) != time_value
                ):
                    raise FieldReadError("Invalid function-object properties location")
            body = reader.dictionary()

            def ordinary(value):
                if isinstance(value, dict):
                    for key, item in value.items():
                        ordinary(key)
                        ordinary(item)
                elif isinstance(value, list):
                    for item in value:
                        ordinary(item)
                elif isinstance(value, str) and (
                    "#" in value
                    or "$" in value
                    or value.lower()
                    in {"nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity"}
                    or (_NUMBER.fullmatch(value) and not math.isfinite(float(value)))
                ):
                    raise FieldReadError(
                        "Nonliteral or nonfinite function-object state"
                    )

            ordinary(body)
            return {"class": field_class, "auxiliary": "functionObjectProperties"}
        # TimeIO.C writes instance=<time>, local=uniform. Also accept a local
        # header spelling "uniform" only here: its numeric value below must
        # independently agree with the directory's time.
        uniform_scalar = field_class == "uniformDimensionedScalarField"
        local_time_header = (
            ((field_class == "dictionary" and path.name == "time") or uniform_scalar)
            and path.parent.name == "uniform"
            and location == ["uniform"]
        )
        if uniform_scalar and (
            path.name != "cumulativeContErr"
            or path.parent.name != "uniform"
            or not isinstance(location, list)
            or len(location) != 1
            or (
                location != ["uniform"]
                and location[0] != path.parent.parent.name + "/uniform"
            )
        ):
            raise FieldReadError("Invalid uniform restart state identity or location")
        if location and not local_time_header:
            try:
                parts = location[0].split("/")
                value = float(
                    parts[-2]
                    if path.parent.name == "uniform" and parts[-1] == "uniform"
                    else parts[-1]
                )
            except (ValueError, TypeError, IndexError) as exc:
                raise FieldReadError("Invalid saved field location") from exc
            if value != time_value:
                raise FieldReadError(
                    "Saved field location differs from its directory time"
                )
        body = reader.dictionary()
        if uniform_scalar:
            if set(body) != {"dimensions", "value"}:
                raise FieldReadError("Incomplete or unsupported uniform restart state")
            dimensions = _dimensions(body["dimensions"])
            if expected_dimensions is None or dimensions != tuple(
                Decimal(str(value)) for value in expected_dimensions
            ):
                raise FieldReadError("Uniform restart state dimensions differ from the solver schema")
            value = body["value"]
            if not isinstance(value, list) or len(value) != 1 or not _number(value[0]):
                raise FieldReadError("Invalid or nonfinite uniform restart scalar")
            return {
                "class": field_class,
                "dimensions": [str(value) for value in dimensions],
                # This value is global in the supported solver: compare it
                # between ranks as well as checking each file's byte proof.
                "uniform_value": str(Decimal(value[0]).normalize()),
            }
        if (
            field_class == "dictionary"
            and path.name == "time"
            and path.parent.name == "uniform"
        ):
            value = body.get("value")
            if (
                not isinstance(value, list)
                or len(value) != 1
                or not _number(value[0])
                or float(path.parent.parent.name) != time_value
                or not time_is_named(value[0], path.parent.parent.name)
            ):
                raise FieldReadError("Saved uniform/time disagrees with the checkpoint")
            for key in ("deltaT", "deltaT0"):
                value = body.get(key)
                if (
                    not isinstance(value, list)
                    or len(value) != 1
                    or not _number(value[0])
                    or float(value[0]) <= 0
                ):
                    raise FieldReadError("Invalid saved restart timestep")
            result = {
                "class": field_class,
                "delta_t": float(body["deltaT"][0]),
                "delta_t0": float(body["deltaT0"][0]),
            }
            name, index = body.get("name"), body.get("index")
            # The stored name is the directory's name as OpenFOAM writes it, character for
            # character: "0.006290841270", "+0.00629084127" and "6.29084127000e-03" are equal
            # in value to "0.00629084127" and are not its name.
            if (
                not isinstance(name, list)
                or len(name) != 1
                or not _number(name[0])
                or name[0] != path.parent.parent.name
                or float(name[0]) != time_value
            ):
                raise FieldReadError(
                    "Saved restart time name differs from its directory"
                )
            if (
                not isinstance(index, list)
                or len(index) != 1
                or not re.fullmatch(r"\d{1,16}", str(index[0]))
                or int(index[0]) < 1
            ):
                raise FieldReadError("Invalid or missing saved restart time index")
            result["time_index"] = int(index[0])
            return result
        match = re.fullmatch(
            r"(vol|surface)(Scalar|Vector|SphericalTensor|SymmTensor|Tensor)Field",
            field_class,
        )
        if not match:
            raise FieldReadError("Unsupported saved restart field class")
        kind = match[2][0].lower() + match[2][1:]
        dimensions = _dimensions(body.get("dimensions"))
        if expected_dimensions is not None and dimensions != tuple(
            Decimal(str(value)) for value in expected_dimensions
        ):
            raise FieldReadError("Saved field dimensions differ from the frozen field")
        value = body.get("internalField")
        if not _uniform(value, kind) and (
            not isinstance(value, list)
            or len(value) != 1
            or not isinstance(value[0], _List)
            or value[0].kind != kind
            or value[0].count != sizes[match[1]]
        ):
            raise FieldReadError(
                "Saved internal field count differs from its initialized mesh"
            )
        boundary = body.get("boundaryField")
        if not isinstance(boundary, dict) or not boundary:
            raise FieldReadError("Missing saved boundary field dictionary")
        if set(boundary) != set(sizes["patches"]):
            raise FieldReadError(
                "Saved boundary field patches differ from the initialized mesh"
            )
        for name, patch in boundary.items():
            if (
                not isinstance(patch, dict)
                or not isinstance(patch.get("type"), list)
                or len(patch["type"]) != 1
            ):
                raise FieldReadError("Incomplete saved boundary field patch")
            if allowed_patch_types is not None and patch["type"][0] not in allowed_patch_types:
                raise FieldReadError("This boundary condition is unsupported for protected display generation: " + str(patch["type"][0]))
            for key in (
                "value",
                "gradient",
                "inletValue",
                "refValue",
                "refGradient",
                "valueFraction",
            ):
                values = patch.get(key)
                if (
                    isinstance(values, list)
                    and len(values) == 1
                    and isinstance(values[0], _List)
                    and values[0].count != sizes["patches"][name]
                ):
                    raise FieldReadError(
                        "Saved boundary field list count differs from its initialized mesh patch"
                    )
        return {
            "class": field_class,
            "dimensions": [
                str(value)
                for value in (
                    expected_dimensions
                    if expected_dimensions is not None
                    else dimensions
                )
            ],
            "mesh_values": sizes[match[1]],
        }

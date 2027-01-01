# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Compile the installed Linux application modules for the CPython 3.12 WSL runtime.

This step builds the Linux payload. Only the stripped extension modules enter the
runtime payload. Source, generated C and compiler intermediates remain outside.

On Ubuntu 24.04 x86-64 install python3.12-dev, a C compiler and Node.js.
In a Python 3.12 build venv run:
  python -m pip install --require-hashes -r tools/native-build/requirements.lock
  npm ci --prefix tools/native-build --ignore-scripts
  python tools/build_native_runtime.py /path/to/new/runtime --jobs 4 \
      --minifier "$PWD/tools/native-build/node_modules/.bin/html-minifier-terser"

The Windows host must authenticate its embedded payload before invoking the
WSL staging command. Application dependency wheels use requirements-runtime.lock.

The default build enables Quick estimate and Time-domain simulation.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import tomllib

import Cython






def compile_module(source, root, destination, scratch, relative=None):
    relative = relative or source.relative_to(root)
    parts = relative.with_suffix("").parts
    qualified = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
    work = scratch / qualified
    work.mkdir()
    # A neutral, relative filename avoids embedding the path of the source
    # in tracebacks or source positions in the shipped machine code.
    shutil.copyfile(source, work / "module.py")
    subprocess.run(
        [sys.executable, "-m", "cython", "-3", "-D", "--module-name", qualified,
         "-X", "annotation_typing=False,infer_types=False,binding=True",
         "-o", "module.c", "module.py"],
        cwd=work, check=True,
    )
    include = sysconfig.get_path("include")
    if not (Path(include) / "Python.h").is_file():
        raise OSError(f"Python development header missing in {include}")
    target = destination / relative.with_suffix(sysconfig.get_config_var("EXT_SUFFIX"))
    target.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [os.environ.get("CC", "cc"), "-std=c11", "-O1", "-fPIC", "-shared",
         "-fvisibility=hidden", "-fno-ident", "-DNDEBUG", "-g0", "-Wl,--strip-all", "-I", include,
         "-o", str(target), "module.c"], cwd=work, check=True,
    )
    subprocess.run(["objcopy", "--remove-section=.comment", str(target)], check=True)


def bundle_assets(root, staging, scratch, minifier):
    # Render the same production interface that the local GUI serves. Keep
    # nonce attributes for substitution on each HTTP response. Terser keeps
    # top-level names because the script blocks share a global environment.
    sys.path.insert(0, str(root))
    try:
        from shipcfd.gui.assets import fragment
        from shipcfd.release_runtime import payload_identity, verified_files, MANIFEST, SCHEMA
    finally:
        sys.path.pop(0)
    nonce = "HULLCFD_BUILT_NONCE"
    markup = fragment(demo=False, nonce=nonce)
    if subprocess.check_output([minifier, "--version"], text=True).strip() != "7.2.0":
        raise ValueError("The browser asset build requires html-minifier-terser 7.2.0")
    options = {"removeComments": True, "minifyCSS": True,
               "minifyJS": {"mangle": {"toplevel": False}, "compress": False,
                            "format": {"comments": False, "quote_style": 2}}}
    config = scratch / "html-options.json"
    config.write_text(json.dumps(options))
    rendered = subprocess.run([minifier, "--config-file", str(config)], input=markup,
                              text=True, capture_output=True, check=True).stdout
    attribute = f' nonce="{nonce}"'
    if (not markup.count(attribute) or rendered.count(attribute) != markup.count(attribute)
            or "sourceMappingURL=" in rendered or "<!-- OPENNAOE_" in rendered):
        raise ValueError("Invalid compiled browser interface")
    static = staging / "shipcfd/gui/static"
    static.mkdir(exist_ok=True)
    (static / "interface.html").write_text(rendered, encoding="utf-8")
    # These bytes have their own visible attributions or are independently
    # consumed by the GUI's example identity and favicon paths.
    keep = ["LICENSE", "NOTICE", "LICENSING.md", "LICENSE.GSW-Python-3.6.23.txt",
            "scripts/run_mesh.sh", "scripts/run_solve_time_accurate.sh"]
    keep.extend("shipcfd/gui/static/" + name for name in
                ("wigley-example.obj", "wigley-example.obj.license", "hullcfd-favicon.png",
                 "hullcfd-favicon.png.license", "opennaoe-logo.svg"))
    fonts = [f"shipcfd/fonts/Arimo-{weight}.ttf" for weight in ("Bold", "Regular")]
    keep.extend(name + end for name in fonts for end in ("", ".license"))
    keep.extend(path.relative_to(root).as_posix() for path in sorted((root / "LICENSES").glob("*.txt")))
    templates = sorted((root / "templates").rglob("*.j2"))
    gpl = "SPDX-License-" + "Identifier: GPL-3.0-or-later"  # split so that reuse lint does not parse it here
    if not templates or any(gpl not in path.read_text(encoding="utf-8") for path in templates):
        raise ValueError("Unrecognized case template licence")
    keep.extend(path.relative_to(root).as_posix() for path in templates)
    for name in keep:
        source = root / name
        if name in {"NOTICE", "LICENSING.md", "LICENSES/LicenseRef-OpenNAOE-NotLicensed.txt"}:
            source = root / "packaging/native-runtime" / name
        if source.resolve(strict=True) != source or not source.is_file():
            raise ValueError("Invalid runtime data file: " + name)
        target = staging / name
        target.parent.mkdir(exist_ok=True, parents=True)
        shutil.copy2(source, target)
    # Keep the pinned requirements and their hashes.
    lock = (root / "requirements-runtime.lock").read_text().splitlines()
    (staging / "requirements-runtime.lock").write_text(
        "\n".join(line for line in lock if not line.startswith("#") or line.startswith("# SPDX-")) + "\n")
    subprocess.run([os.environ.get("CC", "cc"), "-std=c11", "-Wall", "-Wextra", "-Werror",
                    "-O2", "-g0", "-s", "-o", str(staging / "hullcfd"),
                    str(root / "packaging/linux-native-entry.c")], check=True)
    subprocess.run(["objcopy", "--remove-section=.comment", str(staging / "hullcfd")], check=True)
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    manifest = {"schema": SCHEMA, "version": version, "platform": "linux-x86_64-cpython312",
                "sha256": payload_identity(staging)[0]}
    (staging / MANIFEST).write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    verified_files(staging, exact=True)


def build(root, destination, jobs, minifier):
    if (sys.platform, platform.machine(), sys.version_info[:2]) != ("linux", "x86_64", (3, 12)):
        raise ValueError("Build on x86-64 Linux using CPython 3.12")
    if not 1 <= jobs <= 32:
        raise ValueError("Choose between one and 32 build workers")
    if Cython.__version__ != "3.2.4":
        raise ValueError("The native build requires Cython 3.2.4")
    root = root.resolve()
    destination = destination.resolve()
    if destination.exists():
        raise ValueError("Choose a new output directory")
    destination.parent.mkdir(parents=True, exist_ok=True)
    sources = sorted(path for path in (root / "shipcfd").rglob("*.py")
                     if path.name != "dataset.py")
    if not sources or root / "shipcfd/gui/__main__.py" not in sources:
        raise ValueError("Missing application entry point")
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        work = Path(temp)
        staging = work / "runtime"
        with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = [pool.submit(compile_module, source, root, staging, work) for source in sources]
            for private_path, module in (("tools/private_wsl_policy.py", "wsl_policy"),
                                         ("tools/native-build/guest_setup.py", "runtime_setup")):
                futures.append(pool.submit(compile_module, root / private_path, root, staging, work,
                                           Path("shipcfd") / (module + ".py")))
            for future in concurrent.futures.as_completed(futures):
                future.result()
        bundle_assets(root, staging, work, minifier)
        staging.rename(destination)
    return len(futures)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--minifier", default="html-minifier-terser")
    args = parser.parse_args()
    count = build(Path(__file__).resolve().parents[1], args.destination, args.jobs, args.minifier)
    print(f"Compiled {count} application modules")

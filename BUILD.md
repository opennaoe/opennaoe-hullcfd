<!-- SPDX-License-Identifier: CC-BY-4.0 -->
<!-- SPDX-FileCopyrightText: 2026 OpenNAOE -->

# Building HullCFD 2.0.0

Use an x86-64 Linux environment with CPython 3.12. The dependency hashes target Linux x86-64 wheels. Run the commands below from the source root. Keep the workspace and build output outside the source tree.

## Run the application and tests

On Ubuntu 24.04 install Python 3.12 with the venv package. Create a virtual environment and install the locked dependencies.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install --require-hashes -r requirements-dev.lock
python -m pytest -q
python -m shipcfd.gui --workspace "$HOME/HullCFD-workspace"
```

The default invocation supports case preparation and opens the local interface. To run the mesh and solver from source, first install and initialise OpenFOAM v2412 (OpenCFD) and Open MPI. Check that the OpenFOAM commands are on the path in the same terminal.

```sh
command -v blockMesh snappyHexMesh simpleFoam interFoam mpirun
python -m shipcfd.gui --workspace "$HOME/HullCFD-workspace" --enable-native-execution
```

Run as an ordinary user. Keep the terminal open until you close the application. The included tests cover the hydrostatics, the resistance terms, the averaging, the saved records, the local service and the control of meshing and solving, with small programs in place of the solver. They need no OpenFOAM installation and take several minutes. They establish the software's behaviour. A working solver and a mesh check are needed to assess a CFD run.

## Build the Windows installer

Use Ubuntu 24.04 x86-64, the active environment above, Python 3.12 development headers, GCC, binutils, Node.js with npm and Mono development tools with the .NET Framework 4.7.2 reference assemblies. Build from an unmodified copy.

```sh
set -eu
python -m pip install --require-hashes -r tools/native-build/requirements.lock
npm ci --prefix tools/native-build --ignore-scripts
out=$(mktemp -d)
python tools/build_native_runtime.py "$out/runtime" --jobs 4 \
    --minifier "$PWD/tools/native-build/node_modules/.bin/html-minifier-terser"
receipt=$(sha256sum "$out/runtime/runtime.json" | cut -d' ' -f1)
python tools/build_compiled_installer.py "$out/runtime" "$out/OpenNAOE-HullCFD-Setup.exe" \
    --receipt-sha256 "$receipt" --compiler "$(command -v mcs)"
mono "$out/OpenNAOE-HullCFD-Setup.exe" --verify
printf 'Build directory %s\n' "$out"
```

The build compiles the Linux application modules and bundles the local interface, templates, notices and runtime dependency list. The Windows host embeds that payload. The verification command checks the package without installing it. A local build carries no publisher signature. Use the [installation guide](https://opennaoe.org/tools/ship-resistance/install/) for the official signed release. Setup obtains OpenFOAM and supporting packages during installation.

## Source map

| Directory | Contents |
|---|---|
| `shipcfd/` | Hull preparation, case management, meshing, post-processing and reports |
| `shipcfd/quick_estimate/` | Steady-flow calculation and resistance terms |
| `shipcfd/gui/` | Local service and interface |
| `templates/` and `scripts/` | Case dictionaries and run scripts |
| `tools/` and `packaging/` | Runtime builder, Windows host, installation policy and notices |
| `tests/` | Regression tests, with their fixtures |

# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Build the x64 .NET Framework Windows host around an inspected Linux payload.

Run on Linux with mono-devel's .NET Framework 4.7.2 reference assemblies,
or on Windows with the Framework 4.x csc.exe.
The input receipt hash comes from the separate native-payload inspection.
"""
import argparse
import base64
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build(runtime, expected, destination, compiler):
    sys.path.insert(0, str(ROOT))
    from shipcfd.release_runtime import verified_files
    runtime = runtime.resolve(strict=True)
    files = verified_files(runtime, expected)
    policy = json.loads((ROOT / "packaging/runtime-policy.json").read_text())
    version = json.loads((runtime / "runtime.json").read_text())["version"]
    destination = destination.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as working:
        work = Path(working)
        blob = work / "application.tar.gz"
        with blob.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w|", format=tarfile.USTAR_FORMAT) as archive:
                for name, path in sorted(files.items()):
                    member = tarfile.TarInfo("app/" + name)
                    data = path.read_bytes()
                    member.size = len(data)
                    member.mode = 0o755 if name == "hullcfd" or name.endswith(".sh") else 0o644
                    archive.addfile(member, io.BytesIO(data))
        # Use the same 128 px frame as the earlier installer. The shell's small
        # associated icon loses detail when enlarged on a high-DPI display.
        brand = io.BytesIO()
        with Image.open(ROOT / "packaging/hullcfd.ico") as icon:
            icon.ico.getimage((128, 128)).save(brand, format="PNG")
        values = {"Version": version, "BrandPng": base64.b64encode(brand.getvalue()).decode("ascii"),
                  "Archive": sha(blob), "Receipt": expected,
                  "RootUri": policy["ubuntu_rootfs_url"], "RootSha": policy["ubuntu_rootfs_sha256"],
                  "WslUri": policy["wsl_package"]["url"], "WslSha": policy["wsl_package"]["sha256"],
                  "WslFile": policy["wsl_package"]["file"]}
        source = work / "Package.cs"
        source.write_text('[assembly:System.Reflection.AssemblyVersion("' + version + '.0")]\n'
                          '[assembly:System.Reflection.AssemblyFileVersion("' + version + '.0")]\n'
                          "namespace HullCFD { internal static class Package {\n" +
                          "".join("internal const string " + key + " = " + json.dumps(val) + ";\n"
                                  for key, val in values.items()) + "} }\n")
        exe = work / "OpenNAOE-HullCFD-Setup.exe"
        mono = Path(compiler).name.lower().startswith("mcs")
        flag = "-" if mono else "/"
        flags = ["nologo", "target:winexe", "platform:x64", "optimize+", "debug-", "warnaserror+",
                 "out:" + exe.name, "resource:" + blob.name + ",HullCFD.Runtime",
                 "win32icon:" + str(ROOT / "packaging/hullcfd.ico")]
        if mono:
            flags.append("sdk:4.7.2")
        refs = ["System", "System.Core", "System.Drawing", "System.Windows.Forms", "System.Web.Extensions",
                "System.IO.Compression"]
        files = sorted((ROOT / "tools/native-build/windows").glob("*.cs"))
        subprocess.run([compiler, *(flag + f for f in flags), *(flag + "r:" + x + ".dll" for x in refs),
                        str(source), *(str(file) for file in files)], cwd=work, check=True)
        if not exe.is_file():
            raise ValueError("The Windows compiler produced no installer")
        os.replace(exe, destination)
    return {"version": version,
            "runtime_receipt_sha256": expected,
            "embedded_archive_sha256": values["Archive"], "installer_sha256": sha(destination)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--receipt-sha256", required=True)
    parser.add_argument("--compiler", default=shutil.which("mcs") or "csc")
    args = parser.parse_args()
    print(json.dumps(build(args.runtime, args.receipt_sha256, args.destination, args.compiler)))

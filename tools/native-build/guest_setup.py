# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""Install the compiled engine in the verified, application-owned Ubuntu guest."""
from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.metadata
import fcntl
import os
from pathlib import Path
import platform
import pwd
import re
import subprocess
import tempfile
import uuid

from shipcfd.release_runtime import digest, verified_files
from shipcfd.runtime_install import stage
from shipcfd import wsl_policy

BASE = Path("/opt/opennaoe-hullcfd")
FOAM = "/usr/lib/openfoam/openfoam2412/etc/bashrc"
KEY = "DC93C096174122E256DA24063386DD74948D208F"
# OpenCFD's public package-signing key, distributed at https://dl.openfoam.com/pubkey.gpg.
# APT still authenticates the repository metadata and hashes every package.
VENDOR_PUBLIC_KEY = """-----BEGIN PGP PUBLIC KEY BLOCK-----
Comment: signing for openfoam.com packages

mQINBF6fBMQBEACqRTvEOYTj/c9VdywKrT8k59YWzMokpS78HsItpzPClH+inVSI
mXlW9vu8AFr+pBMNBVxIIgVJtc44cPsIR5O1rLoDqrjGO0PmTv9ayQZyVttav8u1
8CM/NB8oNFpxzyQpx0nKByJmQSwd5W+aDQc5rf7EW43FGIiNS19xVhqizYbfurMt
0hFZ9LSTEBkjElIu91nxIxBNPq7xjzFbCFx2qKvQU9asbzP1SMF7k8l/e3WLQnWl
SkDnO0ElPYPhuRXNY1y74/c0eGrsyOfKmBtA/7NjJP9MlB1OXqYMuxLnOPi0EsXz
sw9XtAV36cBc0OMrqfkiodmlR9Bqy+wQSCigvFRdidVjDMO5PBq4pcVjcqBXhCGU
6EQ5mB5L9LI7qYUiZclkPSEgXcz02tTxC1SsjqVIScF/v1GPhuGupwj2RKpF+XXR
bebMSdYqiqs8oBkQdGYEPujt/CTBxjxRrDJYxqyhEZ5D8j3u66K0EJ/isGTJadzg
RbV67qWidjsh5Gs2rhzoyRXCAY04YXBNES7tTNw0gY1GvkqdH86jkk6y7gHzWOoe
R6KK2gNM0SccTUgMqgKg51KI2clXdjOCSR9lFCOsQ8CjXgizi/I8u2vU7s/lEe/D
casS9DRXPhvvReZq0vfMxsoMTiyZRnSuTRKMJH1pjcIwi8oCO1NWWjrcawARAQAB
tCJvcGVuZm9hbS1jb20gPGFkbWluQG9wZW5jZmQuY28udWs+iQJOBBMBCAA4FiEE
3JPAlhdBIuJW2iQGM4bddJSNII8FAl6fMBcCGwMFCwkIBwIGFQoJCAsCBBYCAwEC
HgECF4AACgkQM4bddJSNII8xmg/9FlJi4lXNzPj1jtNqHuKdDjvWfc19SdupoPJh
ox+BDokXaf252tDIvy7VljtoCdFsnKm/dVnrM39PrhBmX0cxaM6GoyvWlO3NyWtY
FaWgudNkLrU+wykYqv8YdYhtFA08rUPCuhqsi6YVRv3jFLGlygfIZwdSY3tnbOr9
k/4bUP9kXcEJLVMErt7O3pFJ010p7IAYzYMk79W0q9wqpzmxmR5TiERfKMT1NEH0
hTdgAWk3Y62PVNHs05cYQNt3m7s/6lho4Sk1+bzDzDiuYUAE4US61z+FXwoF0+MW
GFtVF90p8mAVR+jPA8jqBnuk2Q7ghiGBgFYFn7XBAJkclGwIMOEuv4I+YvINJ2EB
e/whJBukv6BN36BGbsJNEdwGLS2Oqpb4WCAhlrDrF3J5lPwrYvRItY+87Q+KAlZc
AcQnv2vplK8RWBauHC3K7+rgtJ1KwBhGa06zYUalufe8N6NEpwQuAh9QuIQfOhHd
nWe7yvv1aY22Ldj0ZUxTrmG0BZObLHcO8wdoY95uMxtCZZ6DR8rzpUDxUQoIjP3y
FbA5BjS2RLCXU1n927RlJ5Exu1g261Yduaf0qgMOlfaQYo8wj/MDlM+Vfz2yNpD/
fqESgTpLDpl1Zu95BU649DV7M/x0ZwzyRhM1UsO3v2MXKWKgDz0drglCK3351XP/
PfOLQKE=
=Slzt
-----END PGP PUBLIC KEY BLOCK-----
"""
REPOSITORIES = (
    "https://dl.openfoam.com/repos/deb",
    "https://downloads.sourceforge.net/project/openfoam/repos/deb",
    "https://netix.dl.sourceforge.net/project/openfoam/repos/deb",
)
FOAM_SOURCE = Path("/etc/apt/sources.list.d/opennaoe-openfoam.sources")
PACKAGE = "2412.260127-1"
APT = ["apt-get", "-o", "Acquire::Retries=2", "-o", "Acquire::https::Timeout=45",
       "-o", "Acquire::http::Timeout=45", "-o", "DPkg::Lock::Timeout=90",
       "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold"]


def say(message):
    print(message, flush=True)


def valid_vendor_key(path):
    result = subprocess.run(["gpg", "--batch", "--show-keys", "--with-colons", path],
                            capture_output=True, text=True)
    records = [line.split(":") for line in result.stdout.splitlines()]
    primary = [row for row in records if row[0] == "pub"]
    fingerprints = [row[9] for row in records if row[0] == "fpr" and len(row) > 9]
    if not primary and not fingerprints:
        return False
    if (result.returncode or len(primary) != 1 or not fingerprints or fingerprints[0] != KEY
            or primary[0][1] in ("r", "e", "d", "i")):
        raise ValueError("OpenFOAM returned a different or unusable package signing key")
    return True


def install_vendor_key(keyring):
    with tempfile.TemporaryDirectory() as temporary:
        key = Path(temporary) / "key"
        fetched = subprocess.run(["curl", "-fsSL", "--proto", "=https", "--proto-redir", "=https",
                                  "--max-time", "30", "--retry", "1", "--max-filesize", "65536",
                                  "https://dl.openfoam.com/pubkey.gpg", "-o", key])
        if fetched.returncode or not valid_vendor_key(key):
            say("Using the verified OpenFOAM package signing key included with Setup")
            key.write_text(VENDOR_PUBLIC_KEY, encoding="ascii")
            if not valid_vendor_key(key):
                raise ValueError("Setup could not verify the included OpenFOAM package signing key")
        keyring.parent.mkdir(exist_ok=True)
        pending = keyring.with_suffix(".tmp")
        subprocess.run(["gpg", "--batch", "--yes", "--dearmor", "--output", pending, key], check=True)
        pending.chmod(0o644)
        pending.replace(keyring)


def fetch_openfoam(apt, source, packages):
    for index, repository in enumerate(REPOSITORIES):
        if index:
            say("Retrying the OpenFOAM packages from " + repository)
        pending = source.with_suffix(".tmp")
        pending.write_text(
            f"Types: deb\nURIs: {repository}\nSuites: noble\nComponents: main\n"
            "Signed-By: /etc/apt/keyrings/opennaoe-openfoam.gpg\n")
        pending.replace(source)
        try:
            apt("--error-on=any", "update")
            apt("--download-only", *packages)
            return
        except subprocess.CalledProcessError:
            if index == len(REPOSITORIES) - 1:
                raise


def system_components():
    env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    def apt(*args):
        subprocess.run(APT + list(args), check=True, env=env)
    if subprocess.check_output(["dpkg", "--audit"], text=True).strip():
        say("Completing an interrupted package installation")
        result = subprocess.run(["dpkg", "--force-confdef", "--force-confold", "--configure", "-a"], env=env)
        if result.returncode:
            apt("--fix-broken", "install", "-y", "--no-install-recommends")
    def available():
        checks = (f'source {FOAM} >/dev/null && for p in surfaceFeatureExtract blockMesh decomposePar '
                  'snappyHexMesh checkMesh topoSet setFields renumberMesh interFoam reconstructPar '
                  'reconstructParMesh mpirun g++ make wmake; do command -v "$p" >/dev/null || exit 1; done; '
                  'test -r "$FOAM_SRC/finiteVolume/lnInclude/fvCFD.H" && '
                  '[[ "${WM_PROJECT_VERSION#v}" == 2412 ]] && mpirun --version | grep -q "Open MPI"')
        return (os.path.isfile(FOAM) and subprocess.run(["bash", "-c", checks, "bash"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
                and subprocess.run(["/usr/bin/python3.12", "-I", "-c", "import ensurepip,venv"],
                                   stderr=subprocess.DEVNULL).returncode == 0)
    if available():
        say("OpenFOAM v2412 and its supporting programs are ready")
        return
    say("Installing Ubuntu components for OpenFOAM v2412")
    # An interrupted attempt may have left an unavailable OpenFOAM mirror configured.
    FOAM_SOURCE.unlink(missing_ok=True)
    apt("update")
    apt("install", "-y", "--no-install-recommends", "ca-certificates", "curl", "gnupg",
        "python3.12-venv", "build-essential", "openmpi-bin")
    install_vendor_key(Path("/etc/apt/keyrings/opennaoe-openfoam.gpg"))
    packages = ["install", "-y", "--no-install-recommends", "--reinstall", *[name + "=" + PACKAGE for name in
                ("openfoam2412-dev", "openfoam2412", "openfoam2412-common", "openfoam2412-tools")]]
    fetch_openfoam(apt, FOAM_SOURCE, packages)
    apt("--no-download", *packages)
    if not available():
        raise ValueError("The installed OpenFOAM v2412 programs did not pass their component checks")


def application_account():
    try:
        account = pwd.getpwnam("opennaoe")
    except KeyError:
        if os.path.lexists("/home/opennaoe"):
            raise ValueError("The existing application home folder has no matching account")
        subprocess.run(["/usr/sbin/useradd", "--create-home", "--home-dir", "/home/opennaoe",
                        "--shell", "/bin/bash", "opennaoe"], check=True)
        account = pwd.getpwnam("opennaoe")
    if account.pw_uid == 0 or account.pw_dir != "/home/opennaoe" or Path(account.pw_dir).is_symlink():
        raise ValueError("The private application account has an unexpected identity")


def check_dependencies(lock):
    for line in lock.read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        name, version = line.split()[0].split("==", 1)
        package = importlib.metadata.distribution(name)
        if package.version != version or not package.files:
            raise ValueError("The installed dependency requires repair: " + name)
        for item in package.files:
            if item.hash is None:
                continue
            with package.locate_file(item).open("rb") as stream:
                hashed = hashlib.file_digest(stream, item.hash.mode).digest()
            if base64.urlsafe_b64encode(hashed).decode().rstrip("=") != item.hash.value:
                raise ValueError("A dependency file requires repair: " + name)


def python_environment(installed):
    lock = installed / "requirements-runtime.lock"
    parent = BASE / "environments"
    parent.mkdir(exist_ok=True)
    identity = digest(lock)
    for env in sorted(parent.glob(identity + "-*")):
        if env.is_symlink() or not (env / "bin/python3.12").is_file():
            continue
        setting = {**os.environ, "PATH": str(env / "bin") + ":" + os.environ["PATH"]}
        if subprocess.run([installed / "hullcfd", "provision", "--check-dependencies"],
                          env=setting, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            say("Reusing the verified application dependencies")
            return env
    env = parent / (identity + "-" + uuid.uuid4().hex)
    say("Installing the verified application dependencies")
    subprocess.run(["/usr/bin/python3.12", "-m", "venv", str(env)], check=True)
    py = str(env / "bin/python")
    subprocess.run([py, "-I", "-m", "pip", "--isolated", "install", "--disable-pip-version-check",
                    "--no-cache-dir", "--no-input", "--only-binary=:all:", "--require-hashes",
                    "-r", str(lock)], check=True)
    subprocess.run([py, "-I", "-m", "pip", "check"], check=True)
    setting = {**os.environ, "PATH": str(env / "bin") + ":" + os.environ["PATH"]}
    subprocess.run([installed / "hullcfd", "provision", "--check-dependencies"], env=setting, check=True)
    return env


def install(source, expected, environment_id):
    if (os.geteuid() != 0 or platform.freedesktop_os_release().get("VERSION_ID") != "24.04"
            or platform.freedesktop_os_release().get("ID") != "ubuntu"
            or platform.machine() != "x86_64" or not re.fullmatch("[a-f0-9]{32}", environment_id)):
        raise ValueError("Setup needs the private Ubuntu 24.04 x64 engine")
    verified_files(source, expected)
    # configure checks a root-owned regular marker before it writes anything.
    wsl_policy.configure(environment_id)
    BASE.mkdir(exist_ok=True, mode=0o755)
    if BASE.resolve() != BASE or BASE.stat().st_uid != 0 or BASE.stat().st_mode & 0o022:
        raise ValueError("The private engine location has unexpected permissions")
    with (BASE / "installation.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        application_account()
        system_components()
        versions = BASE / "versions"
        installed = stage(source, versions, expected)
        for directory in [versions, installed, *(p for p in installed.rglob("*") if p.is_dir())]:
            directory.chmod(0o755)
        env = python_environment(installed)
        args = dict(env={**os.environ, "PATH": str(env / "bin") + ":" + os.environ["PATH"]})
        subprocess.run([installed / "hullcfd", "gui", "--help"], check=True, stdout=subprocess.DEVNULL, **args)
        selections = BASE / "selections"
        selections.mkdir(exist_ok=True)
        selection = selections / uuid.uuid4().hex
        selection.mkdir()
        (selection / "app").symlink_to(installed)
        (selection / "python").symlink_to(env)
        link = BASE / (".ready-" + uuid.uuid4().hex)
        link.symlink_to(selection)
        os.replace(link, BASE / "current")
    say("The compiled application and OpenFOAM v2412 are ready")


def main():
    parser = argparse.ArgumentParser(description="Install the compiled CFD application in its private engine.")
    parser.add_argument("--check-dependencies", action="store_true")
    parser.add_argument("--environment-id")
    parser.add_argument("--receipt-sha256")
    args = parser.parse_args()
    source = Path(__file__).resolve().parents[1]
    if args.check_dependencies:
        check_dependencies(source / "requirements-runtime.lock")
        return
    if not args.receipt_sha256 or not args.environment_id:
        parser.error("Provide the private environment ID and runtime receipt SHA-256")
    install(source, args.receipt_sha256, args.environment_id)

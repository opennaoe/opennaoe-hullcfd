# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 OpenNAOE
"""OpenFOAM package verification and mirror recovery in the private Linux guest."""
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


@pytest.fixture
def guest(monkeypatch):
    if sys.platform != "linux":
        pytest.skip("The compiled installation guest runs Ubuntu")
    import shipcfd
    from tools import private_wsl_policy

    # The native build installs this source as shipcfd.wsl_policy.
    monkeypatch.setattr(shipcfd, "wsl_policy", private_wsl_policy, raising=False)
    path = Path(__file__).resolve().parents[1] / "tools/native-build/guest_setup.py"
    spec = importlib.util.spec_from_file_location("guest_setup", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(not shutil.which("gpg"), reason="GnuPG is required")
def test_invalid_download_uses_verified_vendor_key(guest, monkeypatch, tmp_path):
    home = tmp_path / "gnupg"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("GNUPGHOME", str(home))
    run = subprocess.run

    def wrong_content(command, **kwargs):
        if command[0] == "curl":
            Path(command[-1]).write_text("<html>Download temporarily unavailable</html>")
            return subprocess.CompletedProcess(command, 0)
        return run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", wrong_content)
    keyring = tmp_path / "keys" / "openfoam.gpg"
    guest.install_vendor_key(keyring)
    assert guest.valid_vendor_key(keyring)
    assert keyring.stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("validity,fingerprint", [("-", "A" * 40), ("r", None)])
def test_different_or_revoked_vendor_key_is_rejected(guest, monkeypatch, tmp_path, validity, fingerprint):
    records = f"pub:{validity}:4096:1:123456:\nfpr:::::::::{fingerprint or guest.KEY}:\n"
    responses = []

    def downloaded_key(command, **kwargs):
        responses.append(command[0])
        return subprocess.CompletedProcess(command, 0, stdout=records)

    monkeypatch.setattr(subprocess, "run", downloaded_key)
    target = tmp_path / "keyring.gpg"
    with pytest.raises(ValueError, match="different or unusable"):
        guest.install_vendor_key(target)
    assert responses == ["curl", "gpg"]
    assert not target.exists()


@pytest.mark.parametrize("failure", ["update", "--download-only"])
def test_apt_changes_mirror_after_rejected_metadata_or_packages(guest, tmp_path, failure):
    source = tmp_path / "openfoam.sources"
    packages = ["install", "--reinstall", "openfoam2412=" + guest.PACKAGE]
    requests = []

    def apt(*args):
        state = source.read_text()
        uri = next(line[6:] for line in state.splitlines() if line.startswith("URIs: "))
        assert "Signed-By: /etc/apt/keyrings/opennaoe-openfoam.gpg" in state
        requests.append((uri, args))
        if uri == guest.REPOSITORIES[0] and failure in args:
            raise subprocess.CalledProcessError(100, args)

    guest.fetch_openfoam(apt, source, packages)
    mirror = guest.REPOSITORIES[1]
    assert requests[-2:] == [(mirror, ("--error-on=any", "update")), (mirror, ("--download-only", *packages))]


def test_all_mirrors_reject_content(guest, tmp_path):
    source = tmp_path / "openfoam.sources"
    attempts = []

    def apt(*args):
        attempts.append(source.read_text())
        raise subprocess.CalledProcessError(100, args)

    with pytest.raises(subprocess.CalledProcessError):
        guest.fetch_openfoam(apt, source, ["install", "openfoam2412=" + guest.PACKAGE])
    assert len(attempts) == len(guest.REPOSITORIES)

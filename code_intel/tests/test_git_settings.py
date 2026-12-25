"""What git prints for a person, as they have set it up, changes no answer of code-intel."""

from __future__ import annotations

import json
import os
import subprocess
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.git_settings import SETTINGS, for_reading

# stands in for gpg: signs anything, and finds every signature good
GPG = """#!/bin/sh
cat > /dev/null
case "$*" in
*--verify*) echo "gpg: Good signature from somebody" >&2 ;;
*) printf -- '-----BEGIN PGP SIGNATURE-----\\n\\nabc\\n-----END PGP SIGNATURE-----\\n'; printf '\\n[GNUPG:] SIG_CREATED \\n' >&2 ;;
esac
"""


@pytest.fixture
def signed(git_repo, tmp_path, monkeypatch):
    """A repository of a person who signs commits and has git show the signatures."""
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)  # set when code-intel itself runs these tests
    gpg = tmp_path / "gpg"
    gpg.write_text(GPG)
    gpg.chmod(0o755)
    repo = git_repo("shop")
    for key, value in (
        ("gpg.program", str(gpg)),
        ("user.signingKey", "somebody"),
        ("commit.gpgSign", "true"),
        ("log.showSignature", "true"),
    ):
        repo.git("config", key, value)
    repo.write("shop.py", "def price(item):\n    return item.price\n")
    repo.commit("start")
    repo.write("cart.py", "from shop import price\n\n\ndef total(item):\n    return price(item, 2)\n")
    repo.write("shop.py", "def price(item, digits):\n    return round(item.price, digits)\n")
    repo.commit("Fix wrong price (#7)")
    repo.write("shop.py", "def price(item):\n    return item.price\n")
    repo.commit("simpler")
    shown = subprocess.run(["git", "log", "--format=%s"], cwd=repo.path, capture_output=True, text=True, check=True).stdout
    assert "Good signature" in shown  # else this tests nothing
    return repo


def test_signed_commits_are_reviewed_like_others(signed):
    def review() -> dict:
        res = CliRunner().invoke(
            cli, ["review", "HEAD~1..HEAD", "--repo", str(signed.path), "--no-model", "--no-cache", "--format", "json"]
        )
        assert res.exit_code == 0, res.output
        return {k: v for k, v in json.loads(res.stdout).items() if k not in ("stats", "timings")}

    shown = review()
    signed.git("config", "log.showSignature", "false")
    assert shown == review() and [f for f in shown["findings"] if '"Fix wrong price (#7)"' in f["message"]]


def test_the_mcp_server_reads_signed_commits_like_others(signed, monkeypatch, tmp_path):
    from code_intel.mcp import stdio_server as server

    def run(transport: str) -> None:
        shown = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=signed.path, capture_output=True, text=True, check=True)
        assert (transport, shown.stdout) == ("stdio", "simpler\n")

    monkeypatch.setattr(server, "create_mcp_server", lambda *_a, **_kw: SimpleNamespace(run=run))
    res = CliRunner().invoke(server.cli, ["--db", str(tmp_path)])
    assert res.exit_code == 0, res.output


def test_the_settings_come_after_those_given_and_go_when_the_command_ends(git_repo, monkeypatch):
    repo = git_repo("shop")
    for name, value in (
        ("COUNT", "2"),
        ("KEY_0", "log.showSignature"),
        ("VALUE_0", "true"),
        ("KEY_1", "core.excludesFile"),
        ("VALUE_1", "mine"),
    ):
        monkeypatch.setenv(f"GIT_CONFIG_{name}", value)
    before = dict(os.environ)

    def asked(key: str) -> str:
        return subprocess.run(["git", "config", key], cwd=repo.path, capture_output=True, text=True, check=True).stdout.strip()

    with for_reading():
        assert {key: asked(key) for key in SETTINGS} == SETTINGS and asked("core.excludesFile") == "mine"
    assert dict(os.environ) == before and asked("log.showSignature") == "true"

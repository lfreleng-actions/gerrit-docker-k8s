# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Tests for scripts/gerrit-site-export.py.

Each test builds a small Gerrit site fixture (bare repositories with
refs, an ``etc/gerrit.config`` naming ``basePath``, SSH host keys and
the entries the export must leave out) and runs the tool the way the
documentation does, as ``python3 scripts/gerrit-site-export.py``.

The tool must run on Python 3.8, and CI runs this module under 3.8 as
well, so it keeps to 3.8 syntax and APIs too.

Process detection reads a fake ``/proc`` tree named by the
``GERRIT_SITE_EXPORT_PROC`` variable, which the tool reserves for tests.
Every test starts with one holding only pid 1 and the exporter's own
``self`` entry, sharing one root and mount namespace, so processes on
the host running the suite cannot affect it; the tests that exercise
the real ``/proc`` point the variable back at it.
"""

from __future__ import annotations

import hashlib
import http.server
import importlib
import io
import json
import os
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import tarfile
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "gerrit-site-export.py"
PROC_ENV = "GERRIT_SITE_EXPORT_PROC"
GERRIT_VERSION = "3.10.1"
EXCLUDED = ["cache", "index", "logs", "tmp", "bin", ".gerritcodereview/tmp", ".chart"]
CREDENTIALS = [".ssh", ".config/gerrit_to_platform", "etc/lfs.secure.config"]
EXCLUDED += CREDENTIALS
ARCHIVES = ["git.tar.zst", "site.tar.zst"]
GIT_ENV = {
    "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
}
HAS_PROC = os.path.isdir("/proc/self")
# The mount namespace every fake process, and the exporter, shares by default.
MNT_NS = "mnt:[4026531841]"
# Stands in for zstd: passes data through and accepts any archive.
FAKE_ZSTD = 'if [ "$1" = -tq ]; then exit 0; fi; cat'

pytestmark = pytest.mark.skipif(
    not (shutil.which("rsync") and shutil.which("git")),
    reason="the export needs rsync and git",
)
needs_zstd = pytest.mark.skipif(not shutil.which("zstd"), reason="packing needs zstd")
needs_proc = pytest.mark.skipif(not HAS_PROC, reason="needs a Linux /proc")


@pytest.fixture(autouse=True)
def empty_proc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point process detection at a fake /proc holding an init and self."""
    proc = tmp_path / "proc"
    fake_process(proc, 1, ["/sbin/init"], Path("/"))
    fake_process(proc, "self", ["python3"], Path("/"))
    monkeypatch.setenv(PROC_ENV, str(proc))
    monkeypatch.delenv("GERRIT_SITE", raising=False)
    return proc


def _git(repo: Path, *args: str, stdin: str | None = None) -> str:
    result = subprocess.run(
        ["git", "--git-dir", str(repo), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, **GIT_ENV},
    )
    return result.stdout.strip()


def _bare_repo(path: Path, branches: list[str], meta_config: bool) -> str | None:
    """Create a bare repository holding one commit under each ref."""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--bare", "-q", str(path)],
        check=True,
        capture_output=True,
    )
    tree = _git(path, "mktree", stdin="")
    commit = _git(path, "commit-tree", tree, "-m", "Initial")
    for branch in branches:
        _git(path, "update-ref", f"refs/heads/{branch}", commit)
    if not meta_config:
        return None
    meta = _git(path, "commit-tree", tree, "-m", "Project config")
    _git(path, "update-ref", "refs/meta/config", meta)
    return meta


def _write_war(path: Path, version: str = f"v{GERRIT_VERSION}") -> None:
    """Lay out a war as a release does: its version in a nested jar."""
    nested = io.BytesIO()
    with zipfile.ZipFile(nested, "w") as jar:
        jar.writestr("com/google/gerrit/common/Version", f"{version}\n")
    with zipfile.ZipFile(path, "w") as war:
        war.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\r\n")
        war.writestr(
            "WEB-INF/lib/com_google_gerrit_common_libversion.jar", nested.getvalue()
        )


@pytest.fixture()
def site(tmp_path: Path) -> dict[str, Any]:
    """Build a Gerrit site and return its paths and expected values."""
    root = tmp_path / "site"
    (root / "etc").mkdir(parents=True)
    (root / "etc" / "gerrit.config").write_text(
        '[gerrit]\n\tbasePath = git\n\tcanonicalWebUrl = "http://localhost/"\n'
    )
    for name in ("cache", "index", "logs", "tmp", ".gerritcodereview/tmp"):
        (root / name).mkdir(parents=True)
        (root / name / "data").write_text(f"{name} contents\n")
    (root / ".gerritcodereview" / "keep").write_text("kept\n")
    (root / "plugins").mkdir()
    (root / "plugins" / "replication.jar").write_bytes(b"jar")
    (root / "bin").mkdir()
    _write_war(root / "bin" / "gerrit.war")

    meta = {
        "All-Projects.git": _bare_repo(
            root / "git" / "All-Projects.git", [], meta_config=True
        ),
        "apps/web.git": _bare_repo(
            root / "git" / "apps" / "web.git", ["master", "stable"], meta_config=True
        ),
        "plain.git": _bare_repo(root / "git" / "plain.git", ["main"], False),
    }
    refs = {"All-Projects.git": 1, "apps/web.git": 3, "plain.git": 1}

    fingerprints: dict[str, str] = {}
    if shutil.which("ssh-keygen"):
        key = root / "etc" / "ssh_host_ed25519_key"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
            check=True,
        )
        listing = subprocess.run(
            ["ssh-keygen", "-l", "-E", "sha256", "-f", str(key)],
            stdout=subprocess.PIPE,
            text=True,
            check=True,
        ).stdout
        fingerprints[key.name] = listing.split()[1]

    return {
        "root": root,
        "out": tmp_path / "export",
        "meta": meta,
        "refs": refs,
        "fingerprints": fingerprints,
    }


def repositories_of(site: dict[str, Any]) -> dict[str, Any]:
    """The manifest's git.repositories for the fixture site's repositories."""
    return {
        name: {
            "refs": site["refs"][name],
            "meta_config": site["meta"][name],
            "head": _git(site["root"] / "git" / name, "symbolic-ref", "HEAD"),
        }
        for name in site["refs"]
    }


def run_export(*args: str, env: dict[str, str] | None = None) -> Any:
    """Run the export tool and return the completed process."""
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
        check=False,
    )


def run_on(site: dict[str, Any], *args: str, env: dict[str, str] | None = None) -> Any:
    """Run the export tool against the fixture site."""
    return run_export(
        *args, "--site", str(site["root"]), "--out", str(site["out"]), env=env
    )


def export_ok(
    site: dict[str, Any], *args: str, env: dict[str, str] | None = None
) -> dict[str, Any]:
    """Run an export that must succeed and return its manifest."""
    result = run_on(site, *args, env=env)
    assert result.returncode == 0, result.stderr
    manifest: dict[str, Any] = json.loads((site["out"] / "manifest.json").read_text())
    return manifest


def export_fails(
    site: dict[str, Any], message: str, *args: str, env: dict[str, str] | None = None
) -> Any:
    """Run an export that must fail with message and leave no manifest."""
    result = run_on(site, *args, env=env)
    assert result.returncode != 0
    errors = [line for line in result.stderr.splitlines() if ": error: " in line]
    assert len(errors) == 1, result.stderr
    assert message in errors[0]
    assert not (site["out"] / "manifest.json").exists()
    assert not (site["out"] / "manifest.json.tmp").exists()
    return result


def snapshot(root: Path) -> dict[str, tuple[int, float, str]]:
    """Map each path under root to its mode, mtime and content hash."""
    state = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""
        state[str(path.relative_to(root))] = (info.st_mode, info.st_mtime, digest)
    return state


def tool_path(
    tmp_path: Path, hide: tuple[str, ...] = (), fakes: dict[str, str] | None = None
) -> str:
    """Build a PATH offering every current tool but hide, plus fakes.

    Each fake is a shell script body standing in for the named tool.
    An entry or directory on PATH that cannot be inspected is skipped.
    """
    shadow = tmp_path / "bin-shadow"
    shadow.mkdir(exist_ok=True)
    for name, body in (fakes or {}).items():
        fake = shadow / name
        fake.write_text(f"#!/bin/sh\n{body}\n")
        fake.chmod(0o755)
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not os.path.isdir(directory):
            continue
        try:
            entries = os.scandir(directory)
        except OSError:
            continue
        with entries:
            for entry in entries:
                link = shadow / entry.name
                if entry.name in hide or link.exists() or link.is_symlink():
                    continue
                try:
                    usable = entry.is_file() and os.access(entry.path, os.X_OK)
                except OSError:
                    continue
                if usable:
                    link.symlink_to(entry.path)
    return str(shadow)


def fake_process(
    proc: Path,
    pid: int | str,
    argv: list[str] | None,
    cwd: Path | None = None,
    root: Path | None = Path("/"),
    mnt: str | None = MNT_NS,
) -> Path:
    """Add a process to a fake /proc with its command line, cwd, root and
    mount namespace; by default it shares the exporter's root and namespace."""
    base = proc / str(pid)
    base.mkdir(parents=True)
    if argv is not None:
        (base / "cmdline").write_bytes(b"".join(os.fsencode(a) + b"\0" for a in argv))
    if cwd is not None:
        (base / "cwd").symlink_to(cwd)
    if root is not None:
        (base / "root").symlink_to(root)
    if mnt is not None:
        (base / "ns").mkdir()
        (base / "ns" / "mnt").symlink_to(mnt)
    return base


def _fake_gerrit(argv: list[str], cwd: Path) -> subprocess.Popen[bytes]:
    """Start a real process whose command line reads as the given argv."""
    return subprocess.Popen(
        ["java", "-c", "sleep 60; :", *argv],
        executable="/bin/sh",
        cwd=cwd,
    )


def test_help_documents_every_option() -> None:
    result = run_export("--help")
    assert result.returncode == 0
    for option in (
        "seed",
        "final",
        "backup",
        "--site",
        "--git",
        "--out",
        "--i-stopped-writes",
        "--pack",
        "--encrypt",
        "--upload",
        "--include-cache",
        "--exclude",
        "--dry-run",
        "--help",
    ):
        assert option in result.stdout, option


def test_seed_builds_layout_without_excluded_dirs(site: dict[str, Any]) -> None:
    manifest = export_ok(site, "seed")
    out = site["out"]

    assert (out / "site" / "etc" / "gerrit.config").is_file()
    assert (out / "site" / "plugins" / "replication.jar").is_file()
    assert (out / "site" / ".gerritcodereview" / "keep").is_file()
    for name in EXCLUDED:
        assert not (out / "site" / name).exists(), name
    assert not (out / "site" / "git").exists()
    for name in site["refs"]:
        assert (out / "git" / name / "HEAD").is_file(), name
    assert manifest["mode"] == "seed"
    assert "consistency" not in manifest


def test_final_manifest_contents(site: dict[str, Any]) -> None:
    manifest = export_ok(site, "final")
    root = site["root"].resolve()

    assert list(manifest) == [
        "schema",
        "created",
        "mode",
        "consistency",
        "gerrit_version",
        "site",
        "git",
        "ssh_host_keys",
        "excluded",
        "archives",
    ]
    assert manifest["schema"] == 1
    assert manifest["mode"] == "final"
    assert manifest["consistency"] == {"git": "verified", "h2": "stopped"}
    assert manifest["created"].endswith("Z")
    assert manifest["gerrit_version"] == GERRIT_VERSION
    assert manifest["site"]["path"] == str(root)
    assert manifest["site"]["bytes"] > 0
    assert manifest["git"]["path"] == str(root / "git")
    assert manifest["git"]["bytes"] > 0
    assert manifest["git"]["repositories"] == repositories_of(site)
    assert manifest["ssh_host_keys"] == site["fingerprints"]
    assert manifest["excluded"] == EXCLUDED
    assert manifest["archives"] == {}


@pytest.mark.parametrize(
    ("recorded", "expected"),
    [
        pytest.param(
            "lfx\n",
            "lfx",
            marks=pytest.mark.xfail(
                strict=True, reason="SAML profiles not yet implemented"
            ),
        ),
        pytest.param(
            "lfx-2",
            "lfx-2",
            marks=pytest.mark.xfail(
                strict=True, reason="SAML profiles not yet implemented"
            ),
        ),
        ("", None),
        ("\n", None),
    ],
)
def test_manifest_records_the_chosen_saml_profile(
    site: dict[str, Any], recorded: str, expected: str | None
) -> None:
    """site-init's .chart/saml-profile is left out, so the manifest names it."""
    chart = site["root"] / ".chart"
    chart.mkdir(exist_ok=True)
    (chart / "saml-profile").write_text(recorded, encoding="utf-8")
    manifest = export_ok(site, "final")
    assert manifest.get("saml_profile") == expected
    assert not (site["out"] / "site" / ".chart").exists()


@pytest.mark.parametrize("link", [".chart", ".chart/saml-profile"])
def test_manifest_skips_a_linked_saml_profile(
    site: dict[str, Any], tmp_path: Path, link: str
) -> None:
    """A record reached through a link may lie outside the site: leave it out."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "saml-profile").write_text("lfx\n", encoding="utf-8")
    chart = site["root"] / ".chart"
    if link == ".chart":
        chart.symlink_to(outside, target_is_directory=True)
    else:
        chart.mkdir(exist_ok=True)
        (chart / "saml-profile").symlink_to(outside / "saml-profile")
    assert "saml_profile" not in export_ok(site, "final")


START_XFAIL = pytest.mark.xfail(
    strict=True, reason="#428: the export does not yet guard against a start"
)
# A start of the chart's site-init during the copy, run in the site
STARTS = {
    "record removed": "rm -f .chart/saml-profile",
    "record switched": "rm -f .chart/saml-profile && echo fallback >.chart/saml-profile",
    "config reinstalled": "cp etc/gerrit.config c.new && mv -f c.new etc/gerrit.config",
    "start stopped part way": ": >.chart/config-pending",
}


def start_during_copy(site: dict[str, Any], tmp_path: Path, start: str) -> str:
    """A PATH whose rsync runs start in the site once, then copies."""
    flag = tmp_path / "started"
    body = (
        f"[ -e {flag} ] || {{ : >{flag}; (cd {site['root']} && {start}); }}\n"
        f'exec {shutil.which("rsync")} "$@"'
    )
    return tool_path(tmp_path, fakes={"rsync": body, "zstd": FAKE_ZSTD})


@START_XFAIL
@pytest.mark.parametrize("mode", ["seed", "backup"])
@pytest.mark.parametrize("start", list(STARTS))
def test_export_fails_when_a_start_overlaps_it(
    site: dict[str, Any], tmp_path: Path, mode: str, start: str
) -> None:
    """A start between copying gerrit.config and the keystore and reading
    .chart/saml-profile would pair one profile's identity with the
    other's saml_profile; the toolbox runs the tool without site-backup.
    """
    chart = site["root"] / ".chart"
    chart.mkdir(exist_ok=True)
    (chart / "saml-profile").write_text("lfx\n", encoding="utf-8")
    env = {"PATH": start_during_copy(site, tmp_path, STARTS[start])}
    export_fails(site, "Gerrit started during the export", mode, env=env)
    assert not [p for p in site["out"].iterdir() if p.is_file()]


def test_export_of_a_site_without_chart_ignores_a_config_edit(
    site: dict[str, Any], tmp_path: Path
) -> None:
    """No start rewrites a site the chart never ran: an edit passes."""
    env = {"PATH": start_during_copy(site, tmp_path, STARTS["config reinstalled"])}
    assert "saml_profile" not in export_ok(site, "seed", env=env)


@START_XFAIL
@pytest.mark.parametrize("mode", ["seed", "final"])
def test_export_refuses_a_start_that_did_not_finish(
    site: dict[str, Any], mode: str
) -> None:
    """site-init holds .chart/config-pending until it chooses the profile."""
    chart = site["root"] / ".chart"
    chart.mkdir(exist_ok=True)
    (chart / "saml-profile").write_text("lfx\n", encoding="utf-8")
    (chart / "config-pending").write_text("", encoding="utf-8")
    export_fails(site, "config-pending", mode)
    assert not site["out"].exists()


def test_final_reads_the_version_of_a_release_war(site: dict[str, Any]) -> None:
    """The release's own tag, without its leading v."""
    _write_war(site["root"] / "bin" / "gerrit.war", "v3.7.2")

    assert export_ok(site, "final")["gerrit_version"] == "3.7.2"


def test_final_records_no_version_without_the_version_jar(
    site: dict[str, Any],
) -> None:
    """A war's manifest does not name the version a release runs."""
    with zipfile.ZipFile(site["root"] / "bin" / "gerrit.war", "w") as war:
        war.writestr(
            "META-INF/MANIFEST.MF",
            f"Manifest-Version: 1.0\r\nImplementation-Version: {GERRIT_VERSION}\r\n",
        )

    assert export_ok(site, "final")["gerrit_version"] is None


def test_rerun_is_idempotent_and_follows_deletions(site: dict[str, Any]) -> None:
    first = export_ok(site, "seed")
    layout = sorted(str(p.relative_to(site["out"])) for p in site["out"].rglob("*"))
    second = export_ok(site, "seed")
    del first["created"], second["created"]
    assert first == second
    assert layout == sorted(
        str(p.relative_to(site["out"])) for p in site["out"].rglob("*")
    )

    shutil.rmtree(site["root"] / "git" / "plain.git")
    (site["root"] / "plugins" / "replication.jar").unlink()
    manifest = export_ok(site, "final")
    assert not (site["out"] / "git" / "plain.git").exists()
    assert not (site["out"] / "site" / "plugins" / "replication.jar").exists()
    assert "plain.git" not in manifest["git"]["repositories"]


def test_export_never_modifies_the_source(site: dict[str, Any]) -> None:
    before = snapshot(site["root"])
    export_ok(site, "seed")
    export_ok(site, "final")
    assert snapshot(site["root"]) == before


def test_include_cache_copies_the_cache(site: dict[str, Any]) -> None:
    manifest = export_ok(site, "seed", "--include-cache")
    assert (site["out"] / "site" / "cache" / "data").is_file()
    assert "cache" not in manifest["excluded"]

    manifest = export_ok(site, "seed")
    assert not (site["out"] / "site" / "cache").exists()
    assert "cache" in manifest["excluded"]


@needs_zstd
@pytest.mark.parametrize("mode", ["final", "backup"])
def test_export_leaves_out_credentials(site: dict[str, Any], mode: str) -> None:
    """A site that is also the service account's home holds its credentials.

    The chart supplies them from Secrets, so no export, nor its archive,
    carries the replication key, the gerrit-to-platform token or the lfs
    plugin's S3 keys.
    """
    root = site["root"]
    (root / ".ssh").mkdir()
    (root / ".ssh" / "id_ed25519").write_text("replication key\n")
    g2p = root / ".config" / "gerrit_to_platform"
    g2p.mkdir(parents=True)
    (g2p / "gerrit_to_platform.ini").write_text("[github.com]\ntoken = x\n")
    (root / ".config" / "other").write_text("kept\n")
    lfs_keys = "[s3]\n\taccessKey = lfs-access-key\n\tsecretKey = lfs-secret-key\n"
    (root / "etc" / "lfs.secure.config").write_text(lfs_keys)
    (root / "etc" / "lfs.config").write_text("[storage]\n\tbackend = s3\n")

    manifest = export_ok(site, mode, "--pack")
    assert manifest["excluded"] == EXCLUDED
    out = site["out"] / "site"
    assert (out / ".config" / "other").is_file()
    for name in CREDENTIALS:
        assert not (out / name).exists(), name
    tar_path = site["out"] / "site.tar"
    subprocess.run(
        ["zstd", "-q", "-d", str(site["out"] / "site.tar.zst"), "-o", str(tar_path)],
        check=True,
    )
    with tarfile.open(tar_path) as tar:
        names = tar.getnames()
    assert "site/.config/other" in names
    assert "site/etc/lfs.config" in names
    for name in CREDENTIALS:
        assert not any(
            n == f"site/{name}" or n.startswith(f"site/{name}/") for n in names
        )
    assert b"lfs-secret-key" not in tar_path.read_bytes()
    assert not [
        p for p in site["out"].rglob("*") if p.is_file() and b"lfs-" in p.read_bytes()
    ]


@pytest.mark.parametrize("mode", ["final", "backup"])
@pytest.mark.parametrize(
    ("alias", "target", "secret"),
    [
        (".config", "settings", "settings/gerrit_to_platform/gerrit_to_platform.ini"),
        (".ssh", "keys", "keys/id_ed25519"),
        (".config/gerrit_to_platform", "../g2p", "g2p/gerrit_to_platform.ini"),
        (".ssh", ".", "id_ed25519"),
        (".ssh", "..", "../id_ed25519"),
        (".ssh", "git/keys", "git/keys/id_ed25519"),
        (".ssh/id_ed25519", "../keys/id_ed25519", "keys/id_ed25519"),
        (".ssh/keys", "../git/keys", "git/keys/id_ed25519"),
        (
            ".config/gerrit_to_platform/gerrit_to_platform.ini",
            "../../etc/token.ini",
            "etc/token.ini",
        ),
        (
            ".config/gerrit_to_platform/gerrit_to_platform.ini",
            "../../etc/replication.config",
            "etc/replication.config",
        ),
        ("etc/lfs.secure.config", "lfs-keys.config", "etc/lfs-keys.config"),
        ("etc/lfs.secure.config", "../keys/lfs.config", "keys/lfs.config"),
    ],
)
def test_export_refuses_credentials_linked_into_the_site(
    site: dict[str, Any], mode: str, alias: str, target: str, secret: str
) -> None:
    """Leaving out the alias alone would copy its target under another name."""
    root = site["root"]
    (root / secret).parent.mkdir(parents=True, exist_ok=True)
    (root / secret).write_text("credential\n")
    (root / alias).parent.mkdir(parents=True, exist_ok=True)
    (root / alias).symlink_to(target)

    export_fails(site, "under another name", mode)
    leaked = [p for p in site["out"].rglob("*") if p.is_file()]
    assert not [p for p in leaked if "credential" in p.read_text()]


@pytest.mark.parametrize("mode", ["final", "backup"])
def test_export_refuses_credentials_linked_into_an_outside_store(
    site: dict[str, Any], tmp_path: Path, mode: str
) -> None:
    """The repository store is copied apart from the site, so its own check."""
    store = tmp_path / "store"
    shutil.move(str(site["root"] / "git"), store)
    (store / "keys").mkdir()
    (store / "keys" / "id_ed25519").write_text("credential\n")
    (site["root"] / ".ssh").symlink_to(store / "keys")
    result = run_export(
        mode,
        "--site",
        str(site["root"]),
        "--git",
        str(store),
        "--out",
        str(site["out"]),
    )
    assert result.returncode != 0
    assert "under another name" in result.stderr
    assert not list(site["out"].rglob("id_ed25519"))


@pytest.mark.parametrize("mode", ["final", "backup"])
def test_export_refuses_a_credential_link_through_another_link(
    site: dict[str, Any], mode: str
) -> None:
    """With up -> ., up/../keys is the site's keys/, as the OS resolves it."""
    root = site["root"]
    (root / "keys").mkdir()
    (root / "keys" / "id_ed25519").write_text("credential\n")
    (root / ".ssh").mkdir()
    (root / ".ssh" / "up").symlink_to(".")
    (root / ".ssh" / "id_ed25519").symlink_to("up/../keys/id_ed25519")

    export_fails(site, "under another name", mode)
    assert not list(site["out"].rglob("id_ed25519"))


@pytest.mark.parametrize("mode", ["final", "backup"])
def test_export_refuses_a_credential_directory_link_out(
    site: dict[str, Any], tmp_path: Path, mode: str
) -> None:
    """The walk does not enter .ssh/keys -> elsewhere, so it cannot vouch for it.

    Here elsewhere links the key back into the site's keys/.
    """
    root = site["root"]
    (root / "keys").mkdir()
    (root / "keys" / "id_ed25519").write_text("credential\n")
    external = tmp_path / "external-keys"
    external.mkdir()
    (external / "id_ed25519").symlink_to(root / "keys" / "id_ed25519")
    (root / ".ssh").mkdir()
    (root / ".ssh" / "keys").symlink_to(external)

    export_fails(site, "under another name", mode)
    assert not list(site["out"].rglob("id_ed25519"))


@pytest.mark.parametrize("mode", ["final", "backup"])
def test_export_refuses_a_hard_linked_credential(
    site: dict[str, Any], mode: str
) -> None:
    """rsync copies the other name of a hard-linked key as a file of its own."""
    root = site["root"]
    (root / "keys").mkdir()
    (root / "keys" / "id_ed25519").write_text("credential\n")
    (root / ".ssh").mkdir()
    os.link(root / "keys" / "id_ed25519", root / ".ssh" / "id_ed25519")

    export_fails(site, "under another name", mode)
    assert not list(site["out"].rglob("id_ed25519"))


@pytest.mark.parametrize("mode", ["final", "backup"])
def test_export_refuses_a_hard_linked_lfs_secure_config(
    site: dict[str, Any], mode: str
) -> None:
    """The lfs plugin's S3 keys would leave under the file's other name."""
    root = site["root"]
    (root / "etc" / "lfs-keys.config").write_text("[s3]\n\tsecretKey = credential\n")
    os.link(root / "etc" / "lfs-keys.config", root / "etc" / "lfs.secure.config")

    export_fails(site, "under another name", mode)
    assert not list(site["out"].rglob("lfs-keys.config"))


@pytest.mark.parametrize("mode", ["final", "backup"])
def test_export_refuses_a_store_holding_credentials(
    site: dict[str, Any], mode: str
) -> None:
    """With --git the site itself, the repository copy would take .ssh/ too."""
    (site["root"] / ".ssh").mkdir()
    (site["root"] / ".ssh" / "id_ed25519").write_text("credential\n")
    result = run_export(
        mode,
        "--site",
        str(site["root"]),
        "--git",
        str(site["root"]),
        "--out",
        str(site["out"]),
    )
    assert result.returncode != 0
    assert "under another name" in result.stderr
    assert not list(site["out"].rglob("id_ed25519"))


@needs_zstd
@pytest.mark.parametrize("mode", ["final", "backup"])
def test_export_accepts_the_links_a_chart_site_holds(
    site: dict[str, Any], mode: str
) -> None:
    """site-init's g2p replication.config link, and a projected Secret's."""
    root = site["root"]
    (root / "etc" / "replication.config").write_text("[remote]\n")
    g2p = root / ".config" / "gerrit_to_platform"
    g2p.mkdir(parents=True)
    (g2p / "replication.config").symlink_to("/var/gerrit/etc/replication.config")

    (root / ".ssh" / "..2026_11_11").mkdir(parents=True)
    (root / ".ssh" / "..2026_11_11" / "id_ed25519").write_text("key\n")
    (root / ".ssh" / "..data").symlink_to("..2026_11_11")
    (root / ".ssh" / "id_ed25519").symlink_to("..data/id_ed25519")

    export_ok(site, mode)
    out = site["out"] / "site"
    assert (out / "etc" / "replication.config").is_file()
    assert not os.path.lexists(out / ".config" / "gerrit_to_platform")
    assert not os.path.lexists(out / ".ssh")


@pytest.mark.parametrize("mode", ["final", "backup"])
@pytest.mark.parametrize(
    ("alias", "target", "secret"),
    [
        (".ssh", "keys", "keys/id_ed25519"),
        (".ssh/id_ed25519", "keys/id_ed25519", "keys/id_ed25519"),
        (".ssh/keys", "keys", "keys/id_ed25519"),
        (".config", "settings", "settings/gerrit_to_platform/gerrit_to_platform.ini"),
        (
            ".config/gerrit_to_platform/gerrit_to_platform.ini",
            "keys/token.ini",
            "keys/token.ini",
        ),
        (
            ".config/gerrit_to_platform/replication.config",
            "keys/token.ini",
            "keys/token.ini",
        ),
    ],
)
def test_export_refuses_an_absolute_credential_link_mounted_elsewhere(
    site: dict[str, Any],
    tmp_path: Path,
    mode: str,
    alias: str,
    target: str,
    secret: str,
) -> None:
    """The backup mounts the volume at another path than Gerrit's pod does.

    A link written as /var/gerrit/keys then dangles here, so no resolved
    path shows that it names the site's keys/, which rsync would copy.
    """
    root, pod_site = site["root"], tmp_path / "var-gerrit"
    (root / secret).parent.mkdir(parents=True, exist_ok=True)
    (root / secret).write_text("credential\n")
    (root / alias).parent.mkdir(parents=True, exist_ok=True)
    (root / alias).symlink_to(pod_site / target)
    assert not pod_site.exists()

    export_fails(site, "under another name", mode)
    leaked = [p for p in site["out"].rglob("*") if p.is_file()]
    assert not [p for p in leaked if "credential" in p.read_text()]


@pytest.mark.parametrize("alias", [".ssh", ".config"])
def test_export_refuses_a_credential_link_leaving_the_site(
    site: dict[str, Any], tmp_path: Path, alias: str
) -> None:
    """Where the link leads in Gerrit's own mounts cannot be told from here."""
    home = tmp_path / "home"
    (home / "gerrit_to_platform").mkdir(parents=True)
    (home / "gerrit_to_platform" / "gerrit_to_platform.ini").write_text("x\n")
    (site["root"] / alias).symlink_to(home)

    export_fails(site, "under another name", "final")
    assert not list(site["out"].rglob("gerrit_to_platform*"))


def test_dry_run_writes_nothing(site: dict[str, Any]) -> None:
    result = run_on(site, "final", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert not site["out"].exists()
    assert "rsync" in result.stdout
    assert "--checksum" in result.stdout
    assert "manifest.json" in result.stdout
    assert "zstd" not in result.stdout


@needs_zstd
def test_dry_run_with_pack_writes_nothing(site: dict[str, Any]) -> None:
    result = run_on(site, "final", "--dry-run", "--pack")
    assert result.returncode == 0, result.stderr
    assert not site["out"].exists()
    assert "zstd" in result.stdout
    assert "site.tar.zst" in result.stdout


def test_dry_run_leaves_a_previous_export_alone(site: dict[str, Any]) -> None:
    export_ok(site, "seed")
    before = snapshot(site["out"])
    result = run_on(site, "final", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert snapshot(site["out"]) == before


def run_lone_copy(site: dict[str, Any], tmp_path: Path, *args: str) -> Any:
    """Run a copy of only the tool, alone in a directory, as on a Gerrit host."""
    lone = tmp_path / "lone"
    lone.mkdir(exist_ok=True)
    tool = Path(shutil.copy(SCRIPT, lone))
    paths = ["--site", str(site["root"]), "--out", str(site["out"])]
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    # -S: the project's editable install puts scripts/ on site-packages' path.
    return subprocess.run(
        [
            sys.executable,
            "-S",
            str(tool),
            *args,
            *(paths if args != ("--help",) else []),
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=lone,
        check=False,
    )


def test_help_runs_from_a_lone_copy_of_the_tool(
    site: dict[str, Any], tmp_path: Path
) -> None:
    result = run_lone_copy(site, tmp_path, "--help")
    assert result.returncode == 0, result.stderr
    assert "backup" in result.stdout


@needs_zstd
def test_pack_records_archive_checksums(site: dict[str, Any]) -> None:
    manifest = export_ok(site, "final", "--pack")
    archives = manifest["archives"]
    assert sorted(archives) == ARCHIVES
    for name, digest in archives.items():
        data = (site["out"] / name).read_bytes()
        assert hashlib.sha256(data).hexdigest() == digest

    tar_path = site["out"] / "site.tar"
    subprocess.run(
        ["zstd", "-q", "-d", str(site["out"] / "site.tar.zst"), "-o", str(tar_path)],
        check=True,
    )
    with tarfile.open(tar_path) as tar:
        names = tar.getnames()
    assert "site/etc/gerrit.config" in names
    assert not any(n.startswith("site/cache") for n in names)

    manifest = export_ok(site, "final")
    assert manifest["archives"] == {}
    assert not (site["out"] / "site.tar.zst").exists()


def test_git_option_overrides_base_path(site: dict[str, Any], tmp_path: Path) -> None:
    repos = tmp_path / "repos"
    shutil.move(str(site["root"] / "git"), str(repos))
    manifest = export_ok(site, "final", "--git", str(repos))
    assert manifest["git"]["path"] == str(repos.resolve())
    assert sorted(manifest["git"]["repositories"]) == sorted(site["refs"])


def test_site_defaults_to_gerrit_site_env(site: dict[str, Any]) -> None:
    result = run_export(
        "seed",
        "--out",
        str(site["out"]),
        env={"GERRIT_SITE": str(site["root"])},
    )
    assert result.returncode == 0, result.stderr
    assert (site["out"] / "manifest.json").is_file()


def test_final_refuses_while_gerrit_runs(
    site: dict[str, Any], empty_proc: Path
) -> None:
    (site["root"] / "logs" / "gerrit.pid").write_text("4242\n")
    fake_process(empty_proc, 4242, ["sleep", "60"])

    result = run_on(site, "final")
    assert result.returncode != 0
    assert "Gerrit is running" in result.stderr
    assert "pid 4242" in result.stderr
    assert not site["out"].exists()

    assert run_on(site, "seed").returncode == 0
    result = run_on(site, "final", "--i-stopped-writes")
    assert result.returncode == 0, result.stderr


@needs_proc
def test_final_honours_pid_file_on_real_proc(site: dict[str, Any]) -> None:
    (site["root"] / "logs" / "gerrit.pid").write_text(f"{os.getpid()}\n")
    result = run_on(site, "final", env={PROC_ENV: "/proc"})
    assert result.returncode != 0
    assert "Gerrit is running" in result.stderr
    assert not site["out"].exists()


@needs_proc
@pytest.mark.parametrize(
    "launch",
    ["relative-war", "default-site-path", "symlinked-site", "site-path-equals"],
)
def test_final_refuses_while_foreground_gerrit_runs(
    site: dict[str, Any], tmp_path: Path, launch: str
) -> None:
    root = site["root"]
    link = tmp_path / "site-link"
    link.symlink_to(root)
    argv, cwd = {
        "relative-war": (["-jar", "bin/gerrit.war", "daemon", "-d", str(root)], root),
        "default-site-path": (["-jar", "bin/gerrit.war", "daemon"], root),
        "symlinked-site": (
            ["-jar", f"{link}/bin/gerrit.war", "daemon", "-d", str(link)],
            tmp_path,
        ),
        "site-path-equals": (
            ["-jar", "/opt/gerrit.war", "daemon", f"--site-path={link}"],
            tmp_path,
        ),
    }[launch]
    proc = _fake_gerrit(argv, cwd)
    try:
        result = run_on(site, "final", env={PROC_ENV: "/proc"})
    finally:
        proc.kill()
        proc.wait()
    assert result.returncode != 0
    assert "--i-stopped-writes" in result.stderr
    assert not site["out"].exists()


@needs_proc
@pytest.mark.parametrize("war", ["other-site", "this-site"])
def test_final_ignores_gerrit_on_another_site(
    site: dict[str, Any], tmp_path: Path, war: str
) -> None:
    other = tmp_path / "other-site"
    (other / "bin").mkdir(parents=True)
    war_path = (other if war == "other-site" else site["root"]) / "bin" / "gerrit.war"
    proc = _fake_gerrit(["-jar", str(war_path), "daemon", "-d", str(other)], tmp_path)
    try:
        export_ok(site, "final", env={PROC_ENV: "/proc"})
    finally:
        proc.kill()
        proc.wait()


def test_final_runs_with_stale_pid_file(site: dict[str, Any]) -> None:
    (site["root"] / "logs" / "gerrit.pid").write_text("999999999\n")
    export_ok(site, "final")


# A classpath long enough that any column-limited listing truncates it.
LONG_CLASSPATH = ":".join(f"/opt/lib/dependency-{i}.jar" for i in range(2000))


@pytest.mark.parametrize(
    "case",
    [
        "absolute-site-path",
        "relative-site-path",
        "default-site-path",
        "site-path-equals",
        "short-site-path",
        "symlinked-site-path",
        "war-outside-the-site",
        "long-command-line",
    ],
)
def test_proc_detects_gerrit_on_this_site(
    site: dict[str, Any], tmp_path: Path, empty_proc: Path, case: str
) -> None:
    root = site["root"]
    link = tmp_path / "site-link"
    link.symlink_to(root)
    war = ["java", "-jar", "/opt/gerrit/gerrit.war", "daemon"]
    argv, cwd = {
        "absolute-site-path": ([*war, "-d", str(root)], tmp_path),
        "relative-site-path": ([*war, "-d", "site"], tmp_path),
        "default-site-path": ([*war, "--console-log"], root),
        "site-path-equals": ([*war, f"--site-path={root}"], tmp_path),
        "short-site-path": ([*war, f"-d{root}"], tmp_path),
        "symlinked-site-path": ([*war, "--site-path", "site-link"], tmp_path),
        "war-outside-the-site": (
            ["java", "-jar", str(tmp_path / "gerrit.war"), "daemon", "-d", str(root)],
            tmp_path,
        ),
        "long-command-line": (
            ["java", "-cp", LONG_CLASSPATH, *war[1:], "-d", str(root)],
            tmp_path,
        ),
    }[case]
    fake_process(empty_proc, 100, ["/sbin/init"], Path("/"))
    fake_process(empty_proc, 200, argv, cwd)

    result = run_on(site, "final")
    assert result.returncode != 0
    assert "Gerrit is running" in result.stderr
    assert "pid 200" in result.stderr
    assert not site["out"].exists()


@pytest.mark.parametrize(
    "case",
    [
        "war-in-this-site-serving-another",
        "not-a-daemon",
        "not-gerrit",
        "zombie",
        "absolute-site-path-without-cwd",
        "vanished",
        "not-gerrit-in-another-namespace",
    ],
)
def test_proc_ignores_processes_not_serving_this_site(
    site: dict[str, Any], tmp_path: Path, empty_proc: Path, case: str
) -> None:
    root = site["root"]
    other = tmp_path / "other-site"
    other.mkdir()
    own_war = str(root / "bin" / "gerrit.war")
    if case == "war-in-this-site-serving-another":
        fake_process(
            empty_proc, 300, ["java", "-jar", own_war, "daemon", "-d", str(other)], root
        )
    elif case == "not-a-daemon":
        fake_process(empty_proc, 300, ["java", "-jar", own_war, "version"], root)
    elif case == "not-gerrit":
        fake_process(empty_proc, 300, ["java", "-jar", "app.jar", "daemon"], root)
    elif case == "zombie":
        fake_process(empty_proc, 300, [], root)
    elif case == "not-gerrit-in-another-namespace":
        argv = ["java", "-jar", "app.jar", "daemon"]
        fake_process(empty_proc, 300, argv, root, root=other, mnt="mnt:[1]")
    elif case == "absolute-site-path-without-cwd":
        fake_process(
            empty_proc, 300, ["java", "-jar", own_war, "daemon", "-d", str(other)]
        )
    else:
        (empty_proc / "300").symlink_to(tmp_path / "gone")

    export_ok(site, "final")


@pytest.mark.parametrize(
    "case",
    [
        "different-root",
        "different-mount-namespace",
        "unreadable-root",
        "unreadable-namespace-link",
        "own-namespace-unreadable",
    ],
)
def test_proc_fails_closed_for_gerrit_in_another_namespace(
    site: dict[str, Any], tmp_path: Path, empty_proc: Path, case: str
) -> None:
    # In a container, -d /var/gerrit names a path in Gerrit's own view.
    chroot = tmp_path / "chroot"
    (chroot / "var" / "gerrit").mkdir(parents=True)
    views: dict[str, dict[str, Any]] = {
        "different-root": {"root": chroot},
        "different-mount-namespace": {"mnt": "mnt:[4026532999]"},
        "unreadable-root": {"root": None},
        "unreadable-namespace-link": {"mnt": None},
    }
    if case == "own-namespace-unreadable":
        (empty_proc / "self" / "ns" / "mnt").unlink()
    war = ["java", "-jar", "/opt/gerrit.war", "daemon", "-d", "/var/gerrit"]
    fake_process(empty_proc, 450, war, Path("/"), **views.get(case, {}))

    result = run_on(site, "final")
    assert result.returncode != 0
    assert "Gerrit (pid 450) runs in another filesystem namespace" in result.stderr
    assert "its site cannot be compared" in result.stderr
    assert "--i-stopped-writes" in result.stderr
    assert not site["out"].exists()

    export_ok(site, "final", "--i-stopped-writes")
    export_ok(site, "seed")


def test_proc_compares_gerrit_in_the_same_namespace(
    site: dict[str, Any], empty_proc: Path
) -> None:
    war = ["java", "-jar", "/opt/gerrit.war", "daemon", "-d"]
    fake_process(empty_proc, 460, [*war, "/var/gerrit-elsewhere"], Path("/"))
    export_ok(site, "final")
    fake_process(empty_proc, 470, [*war, str(site["root"])], Path("/"))
    result = run_on(site, "final")
    assert result.returncode != 0
    assert "Gerrit is running" in result.stderr
    assert "pid 470" in result.stderr


@pytest.mark.parametrize("case", ["unreadable-cmdline", "unknown-cwd", "missing-value"])
def test_proc_fails_closed_when_a_gerrit_cannot_be_inspected(
    site: dict[str, Any], empty_proc: Path, case: str
) -> None:
    war = ["java", "-jar", "/opt/gerrit.war", "daemon"]
    if case == "unreadable-cmdline":
        (fake_process(empty_proc, 400, None, Path("/")) / "cmdline").mkdir()
    elif case == "unknown-cwd":
        fake_process(empty_proc, 400, [*war, "-d", "relative/site"])
    else:
        fake_process(empty_proc, 400, [*war, "-d"], Path("/"))

    result = run_on(site, "final")
    assert result.returncode != 0
    assert "cannot tell which site Gerrit (pid 400) serves" in result.stderr
    assert "--i-stopped-writes" in result.stderr
    assert not site["out"].exists()

    export_ok(site, "final", "--i-stopped-writes")


def test_final_refuses_proc_hiding_pid_1(
    site: dict[str, Any], empty_proc: Path
) -> None:
    # hidepid=invisible and ptraceable hide pid 1 like other users' processes.
    shutil.rmtree(str(empty_proc / "1"))
    fake_process(empty_proc, 700, ["sleep", "60"], Path("/"))
    result = run_on(site, "final")
    assert result.returncode != 0
    assert "hides pid 1 (hidepid?)" in result.stderr
    assert "--i-stopped-writes" in result.stderr
    assert not site["out"].exists()

    export_ok(site, "final", "--i-stopped-writes")
    export_ok(site, "seed")


def test_final_refuses_proc_hiding_process_details(
    site: dict[str, Any], empty_proc: Path
) -> None:
    # hidepid=noaccess lists every process but hides what each runs.
    (empty_proc / "1" / "cmdline").unlink()
    (empty_proc / "1" / "cmdline").mkdir()
    result = run_on(site, "final")
    assert result.returncode != 0
    assert "cannot tell which site Gerrit (pid 1) serves" in result.stderr
    assert not site["out"].exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root traverses any directory")
def test_proc_fails_closed_when_site_path_cannot_be_resolved(
    site: dict[str, Any], tmp_path: Path, empty_proc: Path
) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "alias").symlink_to(site["root"])
    war = ["java", "-jar", "/opt/gerrit.war", "daemon"]
    fake_process(empty_proc, 500, [*war, "-d", str(locked / "alias")], Path("/"))
    locked.chmod(0)
    try:
        result = run_on(site, "final")
    finally:
        locked.chmod(0o755)
    assert result.returncode != 0
    assert "cannot tell which site Gerrit (pid 500) serves" in result.stderr
    assert not site["out"].exists()


def test_final_needs_proc_unless_writes_were_stopped(
    site: dict[str, Any], tmp_path: Path
) -> None:
    env = {PROC_ENV: str(tmp_path / "no-proc")}
    result = run_on(site, "final", env=env)
    assert result.returncode != 0
    assert "cannot list processes" in result.stderr
    assert "--i-stopped-writes" in result.stderr
    assert not site["out"].exists()

    export_ok(site, "final", "--i-stopped-writes", env=env)
    export_ok(site, "seed", env=env)


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ((), "give a mode"),
        (("seed", "seed"), "mode given twice"),
        (("seed", "--bogus"), "unknown argument: --bogus"),
        (("seed", "--out"), "--out needs a value"),
        (("seed", "--encrypt", "rot13:x"), "--encrypt takes"),
        (("seed", "--encrypt", "age:"), "--encrypt takes"),
        (("final", "--upload", "https://example.invalid/x"), "--upload takes"),
        (("seed", "--pack"), "need final or backup mode"),
        (("seed", "--upload", "s3://bucket/prefix"), "need final or backup mode"),
        (("final", "--sse", "AES256"), "--sse needs --upload"),
        (
            ("final", "--upload", "s3://b/p", "--sse", "rot13"),
            "--sse takes aws:kms, AES256 or none",
        ),
        (
            ("final", "--upload", "s3://b/p", "--upload-urls", "urls.json"),
            "--upload or --upload-urls, not both",
        ),
        (("seed", "--upload-urls", "urls.json"), "need final or backup mode"),
    ],
)
def test_refuses_bad_arguments(
    site: dict[str, Any], args: tuple[str, ...], message: str
) -> None:
    result = run_on(site, *args)
    assert result.returncode != 0
    assert message in result.stderr
    assert len(result.stderr.strip().splitlines()) == 1


def test_refuses_missing_site(tmp_path: Path) -> None:
    result = run_export(
        "seed", "--site", str(tmp_path / "absent"), "--out", str(tmp_path / "o")
    )
    assert result.returncode != 0
    assert "cannot read site directory" in result.stderr


def test_refuses_without_site(tmp_path: Path) -> None:
    result = run_export("seed", "--out", str(tmp_path / "o"))
    assert result.returncode != 0
    assert "no site" in result.stderr


def test_refuses_missing_base_path(site: dict[str, Any]) -> None:
    (site["root"] / "etc" / "gerrit.config").write_text("[gerrit]\n")
    result = run_on(site, "seed")
    assert result.returncode != 0
    assert "gerrit.basePath is not set" in result.stderr


@pytest.mark.parametrize("where", ["inside-site", "inside-git", "site", "parent"])
def test_refuses_export_overlapping_the_source(
    site: dict[str, Any], tmp_path: Path, where: str
) -> None:
    target = {
        "inside-site": site["root"] / "export",
        "inside-git": site["root"] / "git" / "export",
        "site": site["root"],
        "parent": tmp_path,
    }[where]
    before = snapshot(site["root"])
    result = run_export("seed", "--site", str(site["root"]), "--out", str(target))
    assert result.returncode != 0
    assert "overlaps" in result.stderr
    assert snapshot(site["root"]) == before


def test_final_refuses_unreadable_repository(site: dict[str, Any]) -> None:
    (site["root"] / "git" / "broken.git").mkdir()
    export_fails(site, "cannot read refs of repository: broken.git", "final")


def test_refuses_dot_dot_after_missing_directory(
    site: dict[str, Any], tmp_path: Path
) -> None:
    before = snapshot(site["root"])
    out = f"{tmp_path}/missing/../site/export"
    result = run_export("seed", "--site", str(site["root"]), "--out", out)
    assert result.returncode != 0
    assert "overlaps" in result.stderr
    assert snapshot(site["root"]) == before
    assert not (tmp_path / "missing").exists()


def test_accepts_dot_dot_after_existing_directory(
    site: dict[str, Any], tmp_path: Path
) -> None:
    out = f"{tmp_path}/site/../export"
    result = run_export("seed", "--site", str(site["root"]), "--out", out)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "export" / "manifest.json").is_file()


@pytest.mark.parametrize("part", ["site", "git"])
def test_refuses_symlinked_destination(site: dict[str, Any], part: str) -> None:
    site["out"].mkdir()
    target = site["root"] if part == "site" else site["root"] / "git"
    (site["out"] / part).symlink_to(target)
    before = snapshot(site["root"])
    result = run_on(site, "seed")
    assert result.returncode != 0
    assert "refusing to write through symlink" in result.stderr
    assert snapshot(site["root"]) == before


@pytest.mark.parametrize("name", ["manifest.json", "manifest.json.tmp", "site.tar.zst"])
def test_refuses_symlinked_output_file(site: dict[str, Any], name: str) -> None:
    site["out"].mkdir()
    (site["out"] / name).symlink_to(site["root"] / "etc" / "gerrit.config")
    before = snapshot(site["root"])
    result = run_on(site, "seed")
    assert result.returncode != 0
    assert "refusing to write through symlink" in result.stderr
    assert snapshot(site["root"]) == before
    assert not (site["out"] / "site").exists()


def test_refuses_directory_at_manifest_path(site: dict[str, Any]) -> None:
    (site["out"] / "manifest.json").mkdir(parents=True)
    result = run_on(site, "seed")
    assert result.returncode != 0
    assert "not a regular file" in result.stderr
    assert not any((site["out"] / "manifest.json").iterdir())


@pytest.mark.parametrize("target", ["inside", "outside"])
def test_excludes_symlinked_base_path(
    site: dict[str, Any], tmp_path: Path, target: str
) -> None:
    root = site["root"]
    store = root / "repos" if target == "inside" else tmp_path / "store"
    shutil.move(str(root / "git"), str(store))
    (root / "git").symlink_to("repos" if target == "inside" else store)

    manifest = export_ok(site, "seed")
    for name in ("git", "repos"):
        path = site["out"] / "site" / name
        assert not path.exists() and not path.is_symlink(), name
    assert sorted(manifest["git"]["repositories"]) == sorted(site["refs"])
    assert manifest["git"]["path"] == str(store.resolve())
    for path in (site["out"] / "site").rglob("*"):
        assert not path.is_symlink(), path


@pytest.mark.parametrize("given", ["base-path", "git-option"])
def test_excludes_symlinked_ancestor_of_base_path(
    site: dict[str, Any], tmp_path: Path, given: str
) -> None:
    root = site["root"]
    storage = tmp_path / "srv-storage"
    storage.mkdir()
    shutil.move(str(root / "git"), str(storage / "repos"))
    (root / "storage").symlink_to(storage)
    (root / "etc" / "gerrit.config").write_text(
        "[gerrit]\n\tbasePath = storage/repos\n"
    )
    args = ["--git", str(root / "storage" / "repos")] if given == "git-option" else []

    manifest = export_ok(site, "seed", *args)
    assert not os.path.lexists(site["out"] / "site" / "storage")
    for path in (site["out"] / "site").rglob("*"):
        assert not path.is_symlink(), path
    assert sorted(manifest["git"]["repositories"]) == sorted(site["refs"])
    assert manifest["git"]["path"] == str((storage / "repos").resolve())


REFUSED_LINKS = "symlinks in the repository store are not followed"


@pytest.mark.parametrize("mode", ["seed", "final"])
@pytest.mark.parametrize("layout", ["repository", "namespace"])
def test_refuses_linked_repositories(
    site: dict[str, Any], tmp_path: Path, layout: str, mode: str
) -> None:
    store, mnt = site["root"] / "git", tmp_path / "mnt"
    mnt.mkdir()
    name = "plain.git" if layout == "repository" else "apps"
    shutil.move(str(store / name), str(mnt / name))
    (store / name).symlink_to(mnt / name)
    before = snapshot(site["root"])

    result = export_fails(site, REFUSED_LINKS, mode)
    assert str(store / name) in result.stderr
    assert not site["out"].exists()
    assert snapshot(site["root"]) == before


def test_refusal_names_every_linked_path(site: dict[str, Any], tmp_path: Path) -> None:
    store = site["root"] / "git"
    links = [store / "team.git", store / "apps" / "team", store / "plain.git" / "x"]
    for link in links:
        link.symlink_to(tmp_path)
    errors = export_fails(site, REFUSED_LINKS, "seed").stderr
    for link in links:
        assert str(link) in errors, link


@pytest.mark.parametrize("link", ["dangling", "looping"])
def test_refuses_unusable_repository_link(
    site: dict[str, Any], tmp_path: Path, link: str
) -> None:
    target = tmp_path / "gone" if link == "dangling" else Path("..")
    (site["root"] / "git" / "apps" / "mirror.git").symlink_to(target)
    export_fails(site, REFUSED_LINKS, "final")
    export_fails(site, REFUSED_LINKS, "seed")
    assert not site["out"].exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
def test_unreadable_store_directory_fails_the_copy(site: dict[str, Any]) -> None:
    namespace = site["root"] / "git" / "apps"
    namespace.chmod(0)
    try:
        export_fails(site, "rsync failed with exit status 23", "seed")
    finally:
        namespace.chmod(0o755)


@pytest.mark.parametrize("layout", ["under-linked-repository", "link-to-output"])
def test_refuses_output_reachable_through_a_store_link(
    site: dict[str, Any], tmp_path: Path, layout: str
) -> None:
    store, mnt = site["root"] / "git", tmp_path / "mnt"
    if layout == "under-linked-repository":
        mnt.mkdir()
        shutil.move(str(store / "plain.git"), str(mnt / "plain.git"))
        (store / "plain.git").symlink_to(mnt / "plain.git")
        out = mnt / "plain.git" / "export"
    else:
        out = site["out"]
        out.mkdir()
        (store / "apps" / "out.git").symlink_to(out)
    before = snapshot(site["root"])

    result = run_export("final", "--site", str(site["root"]), "--out", str(out))
    assert result.returncode != 0
    assert REFUSED_LINKS in result.stderr
    assert not out.exists() or not any(out.iterdir())
    assert snapshot(site["root"]) == before


@pytest.mark.parametrize("given", ["base-path", "git-option"])
def test_refuses_non_canonical_repository_path(
    site: dict[str, Any], tmp_path: Path, given: str
) -> None:
    root = site["root"]
    storage = tmp_path / "storage"
    (storage / "child").mkdir(parents=True)
    shutil.move(str(root / "git"), str(storage / "repos"))
    (root / "repos").mkdir()
    (root / "link").symlink_to(storage / "child")
    if given == "base-path":
        (root / "etc" / "gerrit.config").write_text(
            "[gerrit]\n\tbasePath = link/../repos\n"
        )
        result = run_on(site, "seed")
    else:
        result = run_on(site, "seed", "--git", f"{root}/link/../repos")
    assert result.returncode != 0
    assert "has '..' after a symlink" in result.stderr
    assert f"pass {(storage / 'repos').resolve()}" in result.stderr
    assert not site["out"].exists()

    manifest = export_ok(
        site, "seed", "--git", str(storage / "repos"), "--exclude", "link"
    )
    assert sorted(manifest["git"]["repositories"]) == sorted(site["refs"])


def test_refuses_site_path_with_dot_dot_after_symlink(
    site: dict[str, Any], tmp_path: Path
) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "a" / "b")
    given = f"{tmp_path}/link/../../site"
    result = run_export("seed", "--site", given, "--out", str(site["out"]))
    assert result.returncode != 0
    assert f"site path {given} has '..' after a symlink" in result.stderr
    assert not site["out"].exists()


def test_excludes_root_entries_whatever_their_type(
    site: dict[str, Any], tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    for name in ("cache", "logs", "index", "bin"):
        shutil.move(str(site["root"] / name), str(elsewhere / name))
        (site["root"] / name).symlink_to(elsewhere / name)
    (site["root"] / "tmp").rename(tmp_path / "tmp-dir")
    (site["root"] / "tmp").write_text("a file, not a directory\n")

    export_ok(site, "seed")
    for name in ("cache", "logs", "index", "bin", "tmp"):
        path = site["out"] / "site" / name
        assert not path.exists() and not path.is_symlink(), name


@pytest.mark.parametrize("kind", ["directory", "symlink"])
def test_excludes_chart_state(site: dict[str, Any], tmp_path: Path, kind: str) -> None:
    state = tmp_path / "state" if kind == "symlink" else site["root"] / ".chart"
    state.mkdir()
    (state / "site-state.json").write_text('{"source": "release"}\n')
    if kind == "symlink":
        (site["root"] / ".chart").symlink_to(state)

    manifest = export_ok(site, "final")
    path = site["out"] / "site" / ".chart"
    assert not path.exists() and not path.is_symlink()
    assert ".chart" in manifest["excluded"]


def test_final_copies_ref_rewritten_with_same_size_and_mtime(
    site: dict[str, Any],
) -> None:
    export_ok(site, "seed")
    ref = Path("apps/web.git/refs/heads/master")
    source = site["root"] / "git" / ref
    copy = site["out"] / "git" / ref
    source.write_text(f"{site['meta']['apps/web.git']}\n")
    assert source.stat().st_size == copy.stat().st_size
    stamp = copy.stat().st_mtime_ns
    os.utime(source, ns=(stamp, stamp))

    export_ok(site, "final")
    assert copy.read_text() == source.read_text()


@needs_zstd
def test_pack_archives_are_private(site: dict[str, Any]) -> None:
    saved = os.umask(0o022)
    try:
        export_ok(site, "final", "--pack")
    finally:
        os.umask(saved)
    for name in ARCHIVES:
        assert (site["out"] / name).stat().st_mode & 0o077 == 0, name


# Stand-ins that copy the archive and log its permissions while they run.
FAKE_ENCRYPT = {
    "age": 'ls -l "$5" | cut -c1-10 >> "$LOG"; cat "$5" > "$4"',
    "gpg": 'ls -l "$8" | cut -c1-10 >> "$LOG"; cat "$8" > "$7"',
}


@needs_zstd
@pytest.mark.parametrize("kind", ["age", "gpg"])
def test_encrypted_archives_are_private(
    site: dict[str, Any], tmp_path: Path, kind: str
) -> None:
    log = tmp_path / "modes.log"
    path = tool_path(tmp_path, fakes={kind: FAKE_ENCRYPT[kind]})
    saved = os.umask(0o022)
    try:
        manifest = export_ok(
            site,
            "final",
            "--encrypt",
            f"{kind}:recipient",
            env={"PATH": path, "LOG": str(log)},
        )
    finally:
        os.umask(saved)
    names = [f"{name}.{kind}" for name in ARCHIVES]
    assert sorted(manifest["archives"]) == names
    for name in names:
        assert (site["out"] / name).stat().st_mode & 0o077 == 0, name
    for name in ARCHIVES:
        assert not (site["out"] / name).exists(), name
    assert log.read_text().split() == ["-rw-------", "-rw-------"]


def test_final_fails_when_hashing_fails(site: dict[str, Any], tmp_path: Path) -> None:
    # The integrity check swaps the archive for a directory, which
    # cannot be read for hashing.
    zstd = 'if [ "$1" = -tq ]; then rm -f "$2" && mkdir "$2"; else cat; fi'
    path = tool_path(tmp_path, fakes={"zstd": zstd})
    export_fails(
        site,
        "cannot compute the sha256 of site.tar.zst",
        "final",
        "--pack",
        env={"PATH": path},
    )


@pytest.mark.parametrize(
    ("tool", "args", "message"),
    [
        ("rsync", ("seed",), "rsync failed with exit status 23"),
        ("zstd", ("final", "--pack"), "zstd failed with exit status 1"),
        ("ssh-keygen", ("final",), "cannot fingerprint SSH host key"),
        ("aws", ("final", "--upload", "s3://bucket/x"), "removal of the uploaded"),
        ("age", ("final", "--encrypt", "age:r"), "age encryption of"),
    ],
)
def test_failing_step_aborts_without_manifest(
    site: dict[str, Any], tmp_path: Path, tool: str, args: tuple[str, ...], message: str
) -> None:
    if tool == "ssh-keygen" and not site["fingerprints"]:
        pytest.skip("needs ssh-keygen to make host keys")
    fakes = {"zstd": FAKE_ZSTD, tool: "exit 23" if tool == "rsync" else "exit 1"}
    export_fails(site, message, *args, env={"PATH": tool_path(tmp_path, fakes=fakes)})


@pytest.mark.parametrize(
    ("hide", "args", "missing"),
    [
        (("zstd",), ("final", "--pack", "--zstd", "tool"), "zstd"),
        (("age",), ("final", "--encrypt", "age:r"), "age"),
        (("gpg",), ("final", "--encrypt", "gpg:KEY"), "gpg"),
        (("aws",), ("final", "--upload", "s3://bucket/x"), "aws"),
        (("ssh-keygen",), ("final",), "ssh-keygen"),
        (("rsync",), ("seed",), "rsync"),
    ],
)
def test_reports_the_missing_tool(
    site: dict[str, Any],
    tmp_path: Path,
    hide: tuple[str, ...],
    args: tuple[str, ...],
    missing: str,
) -> None:
    if missing == "ssh-keygen" and not site["fingerprints"]:
        pytest.skip("needs ssh-keygen to make host keys")
    fakes = {t: "exit 0" for t in ("zstd", "age", "gpg", "aws") if t not in hide}
    path = tool_path(tmp_path, hide=hide, fakes=fakes)
    result = run_on(site, *args, env={"PATH": path})
    assert result.returncode != 0
    assert f"required tool not found: {missing}" in result.stderr
    assert not site["out"].exists()


def test_optional_tools_are_not_needed(site: dict[str, Any], tmp_path: Path) -> None:
    path = tool_path(tmp_path, hide=("zstd", "age", "gpg", "aws"))
    export_ok(site, "seed", env={"PATH": path})
    export_ok(site, "final", env={"PATH": path})


@pytest.mark.skipif(os.geteuid() == 0, reason="root traverses any directory")
def test_tool_path_skips_entries_it_cannot_inspect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As /usr/sbin/weakpass_edit does on macOS, a link into a directory
    # only root can read raises on stat instead of reading as missing.
    tools = tmp_path / "tools"
    tools.mkdir()
    locked = tmp_path / "locked"
    locked.mkdir()
    (tools / "unreadable").symlink_to(locked / "tool")
    usable = tools / "usable"
    usable.write_text("#!/bin/sh\n")
    usable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools))
    locked.chmod(0)
    try:
        shadow = Path(tool_path(tmp_path))
    finally:
        locked.chmod(0o755)
    assert sorted(entry.name for entry in shadow.iterdir()) == ["usable"]
    assert os.readlink(shadow / "usable") == str(usable)


def test_failed_rerun_leaves_no_manifest(site: dict[str, Any], tmp_path: Path) -> None:
    path = tool_path(tmp_path, fakes={"zstd": FAKE_ZSTD})
    manifest = export_ok(site, "final", "--pack", env={"PATH": path})
    assert sorted(manifest["archives"]) == ARCHIVES

    (site["root"] / "git" / "broken.git").mkdir()
    export_fails(
        site, "cannot read refs of repository", "final", "--pack", env={"PATH": path}
    )
    for name in ARCHIVES:
        assert not (site["out"] / name).exists(), name


def test_rerun_removes_the_manifest_before_the_archives(
    site: dict[str, Any], tmp_path: Path
) -> None:
    path = tool_path(tmp_path, fakes={"zstd": FAKE_ZSTD})
    export_ok(site, "final", "--pack", env={"PATH": path})
    result = run_on(site, "final", "--pack", "--dry-run", env={"PATH": path})
    assert result.returncode == 0, result.stderr
    removal = [line for line in result.stdout.splitlines() if " rm -f " in line]
    assert len(removal) == 1, result.stdout
    removed = [Path(p).name for p in removal[0].split()[3:]]
    assert removed[0] == "manifest.json", removed
    assert sorted(removed[1:]) == ARCHIVES


def test_upload_sends_archives_then_manifest(
    site: dict[str, Any], tmp_path: Path
) -> None:
    log = tmp_path / "aws.log"
    fakes = {"zstd": FAKE_ZSTD, "aws": 'echo "$@" >> "$LOG"'}
    env = {"PATH": tool_path(tmp_path, fakes=fakes), "LOG": str(log)}
    export_ok(site, "final", "--upload", "s3://bucket/prefix/", env=env)
    out = site["out"]
    assert log.read_text().splitlines() == [
        "s3 rm s3://bucket/prefix/manifest.json",
        f"s3 cp --sse aws:kms {out}/site.tar.zst s3://bucket/prefix/site.tar.zst",
        f"s3 cp --sse aws:kms {out}/git.tar.zst s3://bucket/prefix/git.tar.zst",
        f"s3 cp --sse aws:kms {out}/manifest.json.tmp s3://bucket/prefix/manifest.json",
    ]


def test_failed_upload_never_publishes_a_manifest(
    site: dict[str, Any], tmp_path: Path
) -> None:
    log = tmp_path / "aws.log"
    fail_git = 'echo "$@" >> "$LOG"; case "$5" in *git.tar.zst) exit 1;; esac'
    fakes = {"zstd": FAKE_ZSTD, "aws": fail_git}
    env = {"PATH": tool_path(tmp_path, fakes=fakes), "LOG": str(log)}
    export_fails(
        site, "upload of git.tar.zst", "final", "--upload", "s3://b/p", env=env
    )
    calls = log.read_text().splitlines()
    assert calls[0] == "s3 rm s3://b/p/manifest.json"
    assert not [c for c in calls if c.endswith("/manifest.json") and " cp " in c]


@pytest.mark.parametrize(
    ("sse", "flags"),
    [
        ("aws:kms", "--sse aws:kms "),
        ("AES256", "--sse AES256 "),
        ("none", ""),
    ],
)
def test_sse_reaches_the_s3_copy(
    site: dict[str, Any], tmp_path: Path, sse: str, flags: str
) -> None:
    log = tmp_path / "aws.log"
    fakes = {"zstd": FAKE_ZSTD, "aws": 'echo "$@" >> "$LOG"'}
    env = {"PATH": tool_path(tmp_path, fakes=fakes), "LOG": str(log)}
    export_ok(site, "final", "--upload", "s3://b/p", "--sse", sse, env=env)
    out = site["out"]
    assert log.read_text().splitlines() == [
        "s3 rm s3://b/p/manifest.json",
        f"s3 cp {flags}{out}/site.tar.zst s3://b/p/site.tar.zst",
        f"s3 cp {flags}{out}/git.tar.zst s3://b/p/git.tar.zst",
        f"s3 cp {flags}{out}/manifest.json.tmp s3://b/p/manifest.json",
    ]


# Stands for the signature in a pre-signed URL: no output may show it.
SIGNATURE = "X-Amz-Signature=c0ffee5ecret"
UPLOADS = ["site.tar.zst", "git.tar.zst", "manifest.json"]


@pytest.fixture()
def put_server(tmp_path: Path) -> Iterator[Any]:
    """An HTTPS server on 127.0.0.1 recording each PUT, as a bucket's
    pre-signed URLs take them; statuses sets a file name's reply status.
    Its env hides aws and fakes zstd, so the tests need neither installed.
    """
    if not shutil.which("openssl"):
        pytest.skip("needs openssl to make the server's certificate")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"]
        + ["-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"]
        + ["-keyout", str(key), "-out", str(cert)],
        capture_output=True,
        check=True,
    )
    state = SimpleNamespace(received=[], statuses={})

    class Bucket(http.server.BaseHTTPRequestHandler):
        def do_PUT(self) -> None:
            length = self.headers["Content-Length"]
            body = self.rfile.read(int(length or 0))
            name = self.path.partition("?")[0].rsplit("/", 1)[-1]
            chunked = self.headers["Transfer-Encoding"]
            state.received.append((name, length, chunked, self.path, body))
            reply = f"denied: {self.path}".encode()
            self.send_response(state.statuses.get(name, 200))
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Bucket)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(str(cert), str(key))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"https://127.0.0.1:{server.server_address[1]}/bucket/export"
    state.urls = {name: f"{base}/{name}?{SIGNATURE}" for name in UPLOADS}
    path = tool_path(tmp_path, hide=("aws",), fakes={"zstd": FAKE_ZSTD})
    state.env = {"SSL_CERT_FILE": str(cert), "PATH": path}
    yield state
    server.shutdown()
    server.server_close()
    thread.join()


def url_file(tmp_path: Path, urls: Any, text: str | None = None) -> str:
    path = tmp_path / "urls.json"
    path.write_text(json.dumps(urls) if text is None else text)
    return str(path)


def assert_no_url(result: Any) -> None:
    output = result.stdout + result.stderr
    for secret in (SIGNATURE, "/bucket/", ".invalid/"):
        assert secret not in output, output
    assert not re.search(r"127\.0\.0\.1:\d", output), output  # host:port


def test_upload_urls_puts_archives_then_manifest(
    site: dict[str, Any], tmp_path: Path, put_server: Any
) -> None:
    urls = url_file(tmp_path, put_server.urls)
    result = run_on(site, "final", "--upload-urls", urls, env=put_server.env)
    assert result.returncode == 0, result.stderr
    out = site["out"]
    local = {
        "site.tar.zst": (out / "site.tar.zst").read_bytes(),
        "git.tar.zst": (out / "git.tar.zst").read_bytes(),
        "manifest.json": (out / "manifest.json").read_bytes(),
    }
    assert [r[0] for r in put_server.received] == UPLOADS
    for name, length, chunked, path, body in put_server.received:
        assert body == local[name], name
        assert length == str(len(local[name])), name
        assert chunked is None, name
        assert path.endswith(f"/{name}?{SIGNATURE}"), name
    for name in UPLOADS:
        assert f"PUT {name} -> 127.0.0.1: HTTP 200" in result.stderr
    assert_no_url(result)


def test_upload_urls_fails_on_a_status_outside_2xx(
    site: dict[str, Any], tmp_path: Path, put_server: Any
) -> None:
    put_server.statuses["git.tar.zst"] = 403
    env = put_server.env
    urls = url_file(tmp_path, put_server.urls)
    result = export_fails(
        site, "upload of git.tar.zst", "final", "--upload-urls", urls, env=env
    )
    assert "HTTP 403" in result.stderr
    assert [r[0] for r in put_server.received] == UPLOADS[:2]
    assert_no_url(result)


def test_upload_urls_dry_run_names_each_host(
    site: dict[str, Any], tmp_path: Path, put_server: Any
) -> None:
    urls = url_file(tmp_path, put_server.urls)
    dry = ("--upload-urls", urls, "--dry-run")
    result = run_on(site, "final", *dry, env=put_server.env)
    assert result.returncode == 0, result.stderr
    puts = [line for line in result.stdout.splitlines() if line.startswith("PUT ")]
    assert puts == [f"PUT {name} -> 127.0.0.1" for name in UPLOADS]
    assert not put_server.received
    assert not site["out"].exists()
    assert_no_url(result)


GOOD_URLS = {name: f"https://b.example.invalid/{name}?{SIGNATURE}" for name in UPLOADS}


@pytest.mark.parametrize(
    ("urls", "text", "args"),
    [
        (None, "{not json", ()),
        (list(GOOD_URLS.values()), None, ()),
        ({k: v for k, v in GOOD_URLS.items() if k != "manifest.json"}, None, ()),
        ({**GOOD_URLS, "extra.tar.zst": GOOD_URLS["git.tar.zst"]}, None, ()),
        ({**GOOD_URLS, "git.tar.zst": 7}, None, ()),
        ({**GOOD_URLS, "git.tar.zst": "http://b.example.invalid/g"}, None, ()),
        ({**GOOD_URLS, "git.tar.zst": "https:///g"}, None, ()),
        ({**GOOD_URLS, "git.tar.zst": f"https://b\uff0fg\uff1f{SIGNATURE}"}, None, ()),
        ({**GOOD_URLS, "git.tar.zst": f"https://b:x/g?{SIGNATURE}"}, None, ()),
        ({**GOOD_URLS, "git.tar.zst": f"https://b:99999/g?{SIGNATURE}"}, None, ()),
        ({**GOOD_URLS, "git.tar.zst": f"https://bad host/g?{SIGNATURE}"}, None, ()),
        ({**GOOD_URLS, "git.tar.zst": f"https://b\x07/g?{SIGNATURE}"}, None, ()),
        ({**GOOD_URLS, "git.tar.zst": f"https://b/g h?{SIGNATURE}"}, None, ()),
        (GOOD_URLS, None, ("--encrypt", "age:recipient")),
    ],
)
def test_upload_urls_refuses_a_bad_file_before_copying(
    site: dict[str, Any],
    tmp_path: Path,
    urls: Any,
    text: str | None,
    args: tuple[str, ...],
) -> None:
    path = url_file(tmp_path, urls, text)
    message = f"--upload-urls {path}: "
    result = export_fails(site, message, "final", "--upload-urls", path, *args)
    assert not site["out"].exists()
    assert_no_url(result)


def test_upload_urls_refuses_a_missing_file(
    site: dict[str, Any], tmp_path: Path
) -> None:
    missing = str(tmp_path / "absent.json")
    message = f"--upload-urls {missing}: "
    export_fails(site, message, "final", "--upload-urls", missing)
    assert not site["out"].exists()


@needs_zstd
def test_backup_packs_a_running_site(site: dict[str, Any], empty_proc: Path) -> None:
    (site["root"] / "logs" / "gerrit.pid").write_text("4242\n")
    fake_process(empty_proc, 4242, ["sleep", "60"])

    manifest = export_ok(site, "backup")
    assert manifest["mode"] == "backup"
    assert manifest["consistency"] == {"git": "verified", "h2": "best-effort"}
    assert manifest["gerrit_version"] == GERRIT_VERSION
    assert manifest["git"]["repositories"] == repositories_of(site)
    assert sorted(manifest["archives"]) == ARCHIVES
    for name, digest in manifest["archives"].items():
        data = (site["out"] / name).read_bytes()
        assert hashlib.sha256(data).hexdigest() == digest
    for name in site["refs"]:
        _git(site["out"] / "git" / name, "fsck", "--no-progress")


def git_shim(
    tmp_path: Path,
    before_bundle: str = "",
    after_fetch: str = "",
    after_bundle: str = "",
) -> str:
    """A PATH whose git runs a script around a backup's repository copy.

    before_bundle and after_bundle run just before and after ``git bundle
    create`` on apps/web.git, as a Gerrit writing at that moment would;
    after_fetch runs after the fetch into its copy. All see the
    repository as $repo.
    """
    shim = tmp_path / "git-shim"
    shim.mkdir()
    real = shutil.which("git")
    (shim / "git").write_text(
        "#!/bin/sh\n"
        "repo=\n"
        "for arg; do case $arg in --git-dir=*) repo=${arg#--git-dir=} ;; esac; done\n"
        'case "$repo $*" in\n'
        f"  */apps/web.git*' bundle create '*) {before_bundle or ':'} ;;\n"
        "esac\n"
        f'{real} "$@" || exit $?\n'
        'case "$repo $*" in\n'
        f"  */apps/web.git*' bundle create '*) {after_bundle or ':'} ;;\n"
        f"  */apps/web.git*' fetch '*) {after_fetch or ':'} ;;\n"
        "esac\n"
    )
    (shim / "git").chmod(0o755)
    return f"{shim}{os.pathsep}{os.environ['PATH']}"


def all_paths(root: Path) -> list[str]:
    """Every path under root, not root itself."""
    return [os.path.join(t, n) for t, d, f in os.walk(root) for n in d + f]


def refs_of(repo: Path) -> str:
    return _git(repo, "for-each-ref", "--format=%(objectname) %(refname)")


def test_backup_copies_repositories_through_git(site: dict[str, Any]) -> None:
    (site["root"] / "git" / "notes.txt").write_text("not a repository\n")
    result = run_on(site, "backup", "--dry-run")
    assert result.returncode == 0, result.stderr
    lines = [shlex.split(line[2:]) for line in result.stdout.splitlines()]
    rsync = [
        line for line in lines if line[0] == "rsync" and line[-1].endswith("/git/")
    ]
    assert len(rsync) == 1, result.stdout
    assert "--exclude=*.git/" in rsync[0]
    assert "--exclude=*.lock" in rsync[0]
    bundles = [line for line in lines if "bundle" in line]
    git_dirs = [a for line in bundles for a in line if a.startswith("--git-dir=")]
    assert sorted(git_dirs) == sorted(
        f"--git-dir={site['root'] / 'git' / name}" for name in site["refs"]
    )


@needs_zstd
def test_backup_keeps_repository_metadata(site: dict[str, Any]) -> None:
    web = site["root"] / "git" / "apps" / "web.git"
    _git(web, "config", "receive.denyNonFastForwards", "true")
    _git(web, "symbolic-ref", "HEAD", "refs/heads/stable")
    (web / "description").write_text("The web app\n")
    (web / "info").mkdir(exist_ok=True)
    (web / "info" / "exclude").write_text("*.tmp\n")
    (site["root"] / "git" / "notes.txt").write_text("not a repository\n")
    subprocess.run(
        ["git", "init", "-q", "--bare", str(site["root"] / "git" / "empty.git")],
        check=True,
    )

    manifest = export_ok(site, "backup")
    copy = site["out"] / "git" / "apps" / "web.git"
    assert refs_of(copy) == refs_of(web)
    assert _git(copy, "config", "receive.denyNonFastForwards") == "true"
    assert _git(copy, "symbolic-ref", "HEAD") == "refs/heads/stable"
    assert _git(copy, "remote") == ""
    assert (copy / "description").read_text() == "The web app\n"
    assert (copy / "info" / "exclude").read_text() == "*.tmp\n"
    assert not (copy / "FETCH_HEAD").exists()
    assert (site["out"] / "git" / "notes.txt").read_text() == "not a repository\n"
    assert manifest["git"]["repositories"]["empty.git"] == {
        "refs": 0,
        "meta_config": None,
        "head": _git(site["root"] / "git" / "empty.git", "symbolic-ref", "HEAD"),
    }
    assert manifest["git"]["repositories"]["apps/web.git"]["head"] == (
        "refs/heads/stable"
    )
    assert not list(site["out"].glob(".scratch-*"))


@needs_zstd
@needs_zstd
def test_backup_copies_a_repository_without_info(site: dict[str, Any]) -> None:
    web = site["root"] / "git" / "apps" / "web.git"
    shutil.rmtree(web / "info", ignore_errors=True)

    export_ok(site, "backup")
    copy = site["out"] / "git" / "apps" / "web.git"
    assert refs_of(copy) == refs_of(web)
    assert not (copy / "info").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
def test_backup_refuses_an_unreadable_info_directory(site: dict[str, Any]) -> None:
    hidden = site["root"] / "git" / "apps" / "web.git" / "info" / "hidden"
    hidden.mkdir(parents=True)
    (hidden / "attributes").write_text("* -diff\n")
    hidden.chmod(0)
    try:
        export_fails(site, f"cannot read {hidden}", "backup")
    finally:
        hidden.chmod(0o755)
    assert not (site["out"] / "git.tar.zst").exists()
    assert not list(site["out"].glob(".scratch-*"))


def test_backup_survives_refs_packed_during_the_copy(
    site: dict[str, Any], tmp_path: Path
) -> None:
    web = site["root"] / "git" / "apps" / "web.git"
    _git(web, "update-ref", "refs/changes/01/1/1", _git(web, "rev-parse", "master"))
    set_sequence(site["root"] / "git" / "All-Projects.git", "2")
    # Gerrit packs the refs and moves master just as the copy starts.
    moved = (
        'git --git-dir="$repo" pack-refs --all --prune && '
        'next=$(git --git-dir="$repo" commit-tree '
        '"$(git --git-dir="$repo" mktree </dev/null)" -p refs/heads/master -m next) && '
        'git --git-dir="$repo" update-ref refs/heads/master "$next"'
    )
    env = {**GIT_ENV, "PATH": git_shim(tmp_path, before_bundle=moved)}

    manifest = export_ok(site, "backup", env=env)
    copy = site["out"] / "git" / "apps" / "web.git"
    assert (web / "packed-refs").exists()
    assert refs_of(copy) == refs_of(web)
    assert manifest["git"]["repositories"]["apps/web.git"]["refs"] == 4
    _git(copy, "fsck", "--connectivity-only", "--no-progress")


@needs_zstd
def test_backup_survives_a_concurrent_gc(site: dict[str, Any], tmp_path: Path) -> None:
    web = site["root"] / "git" / "apps" / "web.git"
    tree = _git(
        web,
        "mktree",
        stdin="100644 blob "
        + _git(web, "hash-object", "-w", "--stdin", stdin="x")
        + "\tf\n",
    )
    topic = _git(web, "commit-tree", tree, "-p", "refs/heads/stable", "-m", "topic")
    _git(web, "update-ref", "refs/heads/stable", topic)
    # The branch goes, and a gc prunes its objects, just as the copy starts.
    gc = (
        'git --git-dir="$repo" update-ref -d refs/heads/stable && '
        'git --git-dir="$repo" gc -q --prune=now'
    )
    env = {**GIT_ENV, "PATH": git_shim(tmp_path, before_bundle=gc)}

    manifest = export_ok(site, "backup", env=env)
    copy = site["out"] / "git" / "apps" / "web.git"
    assert refs_of(copy) == refs_of(web)
    assert manifest["git"]["repositories"]["apps/web.git"]["refs"] == 2
    _git(copy, "fsck", "--connectivity-only", "--no-progress")


@needs_zstd
def test_backup_never_copies_lock_files(site: dict[str, Any]) -> None:
    web = site["root"] / "git" / "apps" / "web.git"
    for lock in (
        "config.lock",
        "packed-refs.lock",
        "HEAD.lock",
        "refs/heads/master.lock",
        "objects/info/commit-graph.lock",
        "objects/pack/multi-pack-index.lock",
        "info/exclude.lock",
    ):
        (web / lock).parent.mkdir(parents=True, exist_ok=True)
        (web / lock).write_text("stale\n")
    (site["root"] / "git" / "store.lock").write_text("stale\n")

    export_ok(site, "backup")
    assert not list((site["out"] / "git").rglob("*.lock"))
    tar_path = site["out"] / "git.tar"
    subprocess.run(
        ["zstd", "-q", "-d", str(site["out"] / "git.tar.zst"), "-o", str(tar_path)],
        check=True,
    )
    with tarfile.open(tar_path) as tar:
        names = tar.getnames()
    assert "git/apps/web.git/HEAD" in names
    assert not [name for name in names if name.endswith(".lock")]


@pytest.mark.parametrize(
    ("after_fetch", "message"),
    [
        (
            'git --git-dir="$repo" update-ref -d refs/heads/stable',
            "the copy of apps/web.git differs from its bundle's refs",
        ),
        (
            'find "$repo/objects" -type f -delete',
            "connectivity check failed for the copy of apps/web.git",
        ),
    ],
    ids=["refs", "objects"],
)
def test_backup_publishes_nothing_from_a_bad_copy(
    site: dict[str, Any], tmp_path: Path, after_fetch: str, message: str
) -> None:
    env = {"PATH": git_shim(tmp_path, after_fetch=after_fetch)}
    export_fails(site, message, "backup", env=env)
    assert not (site["out"] / "git.tar.zst").exists()
    assert not list(site["out"].glob(".scratch-*"))


def test_backup_refuses_a_copy_missing_a_blob(
    site: dict[str, Any], tmp_path: Path
) -> None:
    web = site["root"] / "git" / "apps" / "web.git"
    blob = _git(web, "hash-object", "-w", "--stdin", stdin="content")
    tree = _git(web, "mktree", stdin=f"100644 blob {blob}\tf\n")
    topic = _git(web, "commit-tree", tree, "-p", "refs/heads/stable", "-m", "topic")
    _git(web, "update-ref", "refs/heads/stable", topic)
    # Unpack the fetched pack into loose objects, then lose the one blob.
    lose_blob = (
        'mv "$repo"/objects/pack/*.pack "$repo/all.pack" && '
        'rm -f "$repo"/objects/pack/* && '
        'git --git-dir="$repo" unpack-objects -q <"$repo/all.pack" && '
        f'rm "$repo/all.pack" "$repo/objects/{blob[:2]}/{blob[2:]}"'
    )
    env = {"PATH": git_shim(tmp_path, after_fetch=lose_blob)}
    export_fails(
        site,
        "connectivity check failed for the copy of apps/web.git",
        "backup",
        env=env,
    )
    assert not (site["out"] / "git.tar.zst").exists()


@needs_zstd
def test_backup_accepts_head_outside_refs_heads(site: dict[str, Any]) -> None:
    """Gerrit points All-Projects' HEAD at refs/meta/config; fsck rejects it."""
    all_projects = site["root"] / "git" / "All-Projects.git"
    _git(all_projects, "symbolic-ref", "HEAD", "refs/meta/config")
    plain = site["root"] / "git" / "plain.git"
    _git(plain, "symbolic-ref", "HEAD", "refs/heads/unborn")

    export_ok(site, "backup")
    out = site["out"] / "git"
    assert _git(out / "All-Projects.git", "symbolic-ref", "HEAD") == "refs/meta/config"
    assert _git(out / "plain.git", "symbolic-ref", "HEAD") == "refs/heads/unborn"
    assert refs_of(out / "All-Projects.git") == refs_of(all_projects)
    assert refs_of(out / "plain.git") == refs_of(plain)


@needs_zstd
def test_backup_keeps_a_detached_head(site: dict[str, Any]) -> None:
    """A detached HEAD whose commit no ref reaches keeps that commit."""
    web = site["root"] / "git" / "apps" / "web.git"
    tree = _git(web, "mktree", stdin="")
    master = _git(web, "rev-parse", "refs/heads/master")
    lone = _git(web, "commit-tree", tree, "-p", master, "-m", "Only from HEAD")
    _git(web, "update-ref", "--no-deref", "HEAD", lone)
    plain = site["root"] / "git" / "plain.git"
    main = _git(plain, "rev-parse", "refs/heads/main")
    _git(plain, "update-ref", "--no-deref", "HEAD", main)

    manifest = export_ok(site, "backup")
    out = site["out"] / "git"
    copy = out / "apps" / "web.git"
    assert _git(copy, "rev-parse", "HEAD") == lone
    assert (
        subprocess.run(
            ["git", "--git-dir", str(copy), "symbolic-ref", "-q", "HEAD"],
            capture_output=True,
            check=False,
        ).returncode
        == 1
    )
    assert _git(copy, "cat-file", "-t", lone) == "commit"
    assert refs_of(copy) == refs_of(web)
    assert not (copy / "FETCH_HEAD").exists()
    _git(copy, "fsck", "--no-progress", "--no-dangling")
    assert _git(out / "plain.git", "rev-parse", "HEAD") == main
    repositories = manifest["git"]["repositories"]
    assert repositories["apps/web.git"]["head"] == lone
    assert repositories["plain.git"]["head"] == main
    assert repositories["All-Projects.git"]["head"] == _git(
        site["root"] / "git" / "All-Projects.git", "symbolic-ref", "HEAD"
    )


def test_backup_refuses_a_detached_head_moved_during_the_copy(
    site: dict[str, Any], tmp_path: Path
) -> None:
    web = site["root"] / "git" / "apps" / "web.git"
    _git(web, "update-ref", "--no-deref", "HEAD", "refs/heads/master")
    moved = 'git --git-dir="$repo" update-ref --no-deref HEAD refs/meta/config'
    env = {"PATH": git_shim(tmp_path, after_bundle=moved)}
    export_fails(
        site, "HEAD of apps/web.git changed during the copy", "backup", env=env
    )
    assert not (site["out"] / "git.tar.zst").exists()


def test_backup_refuses_a_head_changed_during_the_copy(
    site: dict[str, Any], tmp_path: Path
) -> None:
    # Gerrit makes a branch the bundle lacks the default one, just after bundling.
    new_head = (
        'git --git-dir="$repo" update-ref refs/heads/next refs/heads/master && '
        'git --git-dir="$repo" symbolic-ref HEAD refs/heads/next'
    )
    env = {"PATH": git_shim(tmp_path, after_bundle=new_head)}
    export_fails(
        site, "HEAD of apps/web.git changed during the copy", "backup", env=env
    )
    assert not (site["out"] / "git.tar.zst").exists()


def set_sequence(repo: Path, value: str) -> None:
    """Point repo's refs/sequences/changes at a blob holding value, as Gerrit."""
    blob = _git(repo, "hash-object", "-w", "--stdin", stdin=value)
    _git(repo, "update-ref", "refs/sequences/changes", blob)


def add_change(repo: Path, number: int) -> None:
    """Give repo the meta ref of change number, at its first commit."""
    commit = _git(repo, "rev-list", "--max-count=1", "--all")
    _git(repo, "update-ref", f"refs/changes/{number % 100:02d}/{number}/meta", commit)


def sequence_of(repo: Path) -> str:
    return _git(repo, "cat-file", "blob", "refs/sequences/changes")


def test_backup_copies_the_change_sequence_last(site: dict[str, Any]) -> None:
    set_sequence(site["root"] / "git" / "All-Projects.git", "1")
    result = run_on(site, "backup", "--dry-run")
    assert result.returncode == 0, result.stderr
    bundles = [line for line in result.stdout.splitlines() if " bundle " in line]
    assert len(bundles) == len(site["refs"]), result.stdout
    assert "/All-Projects.git " in bundles[-1], bundles


@needs_zstd
def test_backup_keeps_changes_made_during_the_copy_below_the_sequence(
    site: dict[str, Any], tmp_path: Path
) -> None:
    git_dir = site["root"] / "git"
    set_sequence(git_dir / "All-Projects.git", "21")
    add_change(git_dir / "apps" / "web.git", 20)
    # Gerrit reserves 21 to 40 and creates change 21 in a repository not yet copied.
    reserve = (
        f'blob=$(printf 41 | git --git-dir="{git_dir}/All-Projects.git"'
        " hash-object -w --stdin) && "
        f'git --git-dir="{git_dir}/All-Projects.git"'
        ' update-ref refs/sequences/changes "$blob" && '
        f'git --git-dir="{git_dir}/plain.git" update-ref refs/changes/21/21/meta'
        " refs/heads/main"
    )
    env = {"PATH": git_shim(tmp_path, after_bundle=reserve)}
    export_ok(site, "backup", env=env)
    out = site["out"] / "git"
    assert "refs/changes/21/21/meta" in refs_of(out / "plain.git")
    assert sequence_of(out / "All-Projects.git") == "41"


@pytest.mark.parametrize(
    ("sequence", "message"),
    [
        ("7", "refs/sequences/changes of All-Projects.git is 7, not above change 7"),
        ("x", "refs/sequences/changes of All-Projects.git is not a number"),
        (None, "change 7 in apps/web.git has no refs/sequences/changes"),
    ],
    ids=["behind", "garbled", "missing"],
)
def test_backup_refuses_changes_the_sequence_does_not_cover(
    site: dict[str, Any], sequence: str | None, message: str
) -> None:
    git_dir = site["root"] / "git"
    if sequence is not None:
        set_sequence(git_dir / "All-Projects.git", sequence)
    add_change(git_dir / "apps" / "web.git", 7)
    export_fails(site, message, "backup")
    assert not (site["out"] / "git.tar.zst").exists()


@needs_zstd
def test_backup_accepts_a_site_without_changes(site: dict[str, Any]) -> None:
    set_sequence(site["root"] / "git" / "All-Projects.git", "1")
    export_ok(site, "backup")
    assert sequence_of(site["out"] / "git" / "All-Projects.git") == "1"


@pytest.mark.parametrize(
    "mode", ["seed", "final", pytest.param("backup", marks=needs_zstd)]
)
def test_exports_are_private(site: dict[str, Any], mode: str) -> None:
    """Every path an export writes, archives included, is owner-only."""
    web = site["root"] / "git" / "apps" / "web.git"
    (web / "info").mkdir(exist_ok=True)
    (web / "info" / "exclude").write_text("*.tmp\n")
    for path in [site["root"], *map(Path, all_paths(site["root"]))]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    packed = ["--pack"] if mode == "final" and shutil.which("zstd") else []

    saved = os.umask(0o022)
    try:
        manifest = export_ok(site, mode, *packed)
    finally:
        os.umask(saved)
    paths = list(all_paths(site["out"]))
    assert str(site["out"] / "git" / "apps" / "web.git" / "info" / "exclude") in paths
    assert not [p for p in paths if Path(p).name.startswith(".scratch-")]
    assert [p for p in paths if os.lstat(p).st_mode & 0o077] == []
    for name in manifest["archives"]:
        tar_path = site["out"] / "unpacked.tar"
        subprocess.run(
            ["zstd", "-q", "-f", "-d", str(site["out"] / name), "-o", str(tar_path)],
            check=True,
        )
        with tarfile.open(tar_path) as tar:
            assert [m.name for m in tar if m.mode & 0o077] == [], name
        tar_path.unlink()


# openrsync, macOS's rsync, ignores --chmod and keeps source modes below
# the top directory; this rsync drops --chmod and widens what it copied.
OPENRSYNC = """n=$#
for a; do case $a in --chmod=*) ;; *) set -- "$@" "$a" ;; esac; done
shift "$n"
{real} "$@"
status=$?
for dest; do :; done
chmod -R go+rX "$dest" || exit 1
exit "$status"
"""


@pytest.mark.parametrize(
    "mode", ["seed", "final", pytest.param("backup", marks=needs_zstd)]
)
def test_exports_are_private_under_an_rsync_ignoring_chmod(
    site: dict[str, Any], tmp_path: Path, mode: str
) -> None:
    for path in [site["root"], *map(Path, all_paths(site["root"]))]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    real = shlex.quote(str(shutil.which("rsync")))
    env = {"PATH": tool_path(tmp_path, fakes={"rsync": OPENRSYNC.format(real=real)})}

    export_ok(site, mode, env=env)
    paths = list(all_paths(site["out"]))
    assert str(site["out"] / "site" / "etc" / "gerrit.config") in paths
    assert [p for p in paths if os.lstat(p).st_mode & 0o077] == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
def test_export_fails_when_a_copy_cannot_be_made_private(
    site: dict[str, Any], tmp_path: Path
) -> None:
    locked = site["out"] / "site" / ".gerritcodereview"
    lock = f"chmod 300 {shlex.quote(str(locked))} || exit 1\n"
    real = shlex.quote(str(shutil.which("rsync")))
    widen = OPENRSYNC.format(real=real)
    rsync = widen.replace(
        'exit "$status"', f'case $dest in */site/) {lock}esac\nexit "$status"'
    )
    env = {"PATH": tool_path(tmp_path, fakes={"rsync": rsync})}
    try:
        export_fails(site, "chmod failed", "seed", env=env)
    finally:
        if locked.exists():
            locked.chmod(0o700)


@needs_zstd
def test_backup_ignores_a_shared_repository_setting(site: dict[str, Any]) -> None:
    """A source's core.sharedRepository is kept but never widens a copy."""
    for rel in ("All-Projects.git", "apps/web.git"):
        _git(site["root"] / "git" / rel, "config", "core.sharedRepository", "group")
    export_ok(site, "backup")
    copy = site["out"] / "git"
    assert [p for p in all_paths(copy) if os.lstat(p).st_mode & 0o077] == []
    for rel in ("All-Projects.git", "apps/web.git"):
        assert _git(copy / rel, "config", "core.sharedRepository") == "group"


@needs_zstd
def test_backup_bundles_privately(site: dict[str, Any], tmp_path: Path) -> None:
    log = tmp_path / "modes.log"
    # Python, not stat: GNU stat takes -c, BSD stat on macOS -f.
    modes = (
        "import os, sys; "
        "print(*(format(os.stat(p).st_mode & 0o777, 'o') for p in sys.argv[1:]))"
    )
    record = (
        "for a; do case $a in */repository.bundle)"
        f' {shlex.quote(sys.executable)} -c {shlex.quote(modes)} "$a" "${{a%/*}}"'
        f" >> {shlex.quote(str(log))} ;; esac; done"
    )
    env = {"PATH": git_shim(tmp_path, after_bundle=record)}
    saved = os.umask(0o022)
    try:
        export_ok(site, "backup", env=env)
    finally:
        os.umask(saved)
    assert log.read_text().split() == ["600", "700"]
    assert not list(site["out"].glob(".scratch-*"))


@pytest.mark.parametrize(
    "mode", ["seed", "final", pytest.param("backup", marks=needs_zstd)]
)
def test_exports_leave_out_lock_files(site: dict[str, Any], mode: str) -> None:
    etc = site["root"] / "etc"
    locks = ["gerrit.config.new.lock", "secure.config.new.lock", "gerrit.config.lock"]
    for name in locks:
        (etc / name).write_text("stale\n")
    (site["root"] / "git" / "plain.git" / "refs" / "heads" / "main.lock").write_text(
        "stale\n"
    )

    export_ok(site, mode)
    assert (site["out"] / "site" / "etc" / "gerrit.config").is_file()
    assert not list((site["out"] / "site").rglob("*.lock"))
    assert not list((site["out"] / "git").rglob("*.lock"))


@pytest.mark.parametrize(
    "mode", ["seed", "final", pytest.param("backup", marks=needs_zstd)]
)
def test_exports_delete_locks_an_earlier_copy_left(
    site: dict[str, Any], mode: str
) -> None:
    export_ok(site, mode)
    # Left by a seed that predates the lock exclusion.
    stale = [
        site["out"] / "git" / "plain.git" / "refs" / "heads" / "main.lock",
        site["out"] / "git" / "plain.git" / "config.lock",
        site["out"] / "site" / "etc" / "gerrit.config.lock",
    ]
    for lock in stale:
        lock.write_text("stale\n")

    export_ok(site, mode)
    assert not list((site["out"] / "site").rglob("*.lock"))
    assert not list((site["out"] / "git").rglob("*.lock"))


@needs_zstd
def test_backup_follows_deleted_refs(site: dict[str, Any]) -> None:
    export_ok(site, "backup")
    web = site["root"] / "git" / "apps" / "web.git"
    _git(web, "pack-refs", "--all")
    _git(web, "update-ref", "-d", "refs/heads/stable")

    manifest = export_ok(site, "backup")
    assert manifest["git"]["repositories"]["apps/web.git"]["refs"] == 2
    copy = site["out"] / "git" / "apps" / "web.git"
    assert "stable" not in _git(copy, "for-each-ref", "--format=%(refname)")


def test_backup_refuses_a_ref_without_its_object(site: dict[str, Any]) -> None:
    broken = site["root"] / "git" / "plain.git" / "refs" / "heads" / "broken"
    broken.write_text("1234567890123456789012345678901234567890\n")

    result = export_fails(site, "cannot read refs of plain.git", "backup")
    assert "missing object" in result.stderr
    assert "refs/heads/broken" in result.stderr
    assert not (site["out"] / "git.tar.zst").exists()


H2_TRIO = ["events-log-db.h2.db", "events-log-db.lock.db", "events-log-db.trace.db"]


@pytest.mark.parametrize(
    "mode", ["seed", "final", pytest.param("backup", marks=needs_zstd)]
)
def test_exclude_leaves_out_the_named_paths(site: dict[str, Any], mode: str) -> None:
    data = site["root"] / "data"
    (data / "big").mkdir(parents=True)
    (data / "big" / "blob").write_text("disposable\n")
    (data / "sub").mkdir()
    for name in [*H2_TRIO, "kept.db", "sub/events-log-db.h2.db"]:
        (data / name).write_text(f"{name}\n")
    # A copy without the exclusions first: the export drops them from it
    export_ok(site, "seed")
    assert (site["out"] / "site" / "data" / H2_TRIO[0]).is_file()

    patterns = ["data/events-log-db*", "data/big"]
    args = [a for p in patterns for a in ("--exclude", p)]
    manifest = export_ok(site, mode, *args)
    copy = site["out"] / "site" / "data"
    for name in [*H2_TRIO, "big"]:
        assert not (copy / name).exists(), name
    # A trailing * matches names within its own directory only
    assert (copy / "kept.db").is_file()
    assert (copy / "sub" / "events-log-db.h2.db").is_file()
    assert manifest["excluded"] == [*EXCLUDED, *patterns]


def test_exclude_reaches_rsync_unescaped(site: dict[str, Any]) -> None:
    result = run_on(site, "seed", "--dry-run", "--exclude=data/events-log-db*")
    assert result.returncode == 0, result.stderr
    assert "--exclude=/data/events-log-db*" in result.stdout


# Each pattern --exclude refuses, and --exclude-from with it.
REFUSED_PATTERNS = [
    "/data/events",
    "../data",
    "data/../etc",
    "./data",
    "data//x",
    "data/*/x",
    "data/x?",
    "data/[ab]",
    "git",
    "git/plain.git",
    "etc",
    "etc/gerrit.config",
    "etc/secure.config",
    "data",
    "data/replication",
    "data/replication/ref-updates",
    "cache",
    "logs/*",
    ".ssh",
    ".chart/backup-lock",
    "All-Users.git",
    "data/All-Users-cache",
    "data/All-User*",
    "A*",
    "data/events-log-db*/",
    "data/big/",
]


@pytest.mark.parametrize("pattern", REFUSED_PATTERNS)
@pytest.mark.parametrize("mode", ["seed", "backup"])
def test_exclude_refuses_site_structure(
    site: dict[str, Any], pattern: str, mode: str
) -> None:
    before = snapshot(site["root"])
    export_fails(
        site, f"--exclude {pattern}", mode, "--exclude", "tmpdata", "--exclude", pattern
    )
    assert not site["out"].exists()
    assert snapshot(site["root"]) == before


@pytest.mark.parametrize("pattern", REFUSED_PATTERNS)
def test_exclude_from_refuses_what_exclude_refuses(
    site: dict[str, Any], tmp_path: Path, pattern: str
) -> None:
    (patterns := tmp_path / "exclusions").write_text(f"tmpdata\n{pattern}\n")
    export_fails(site, f"--exclude {pattern}", "seed", "--exclude-from", str(patterns))
    assert not site["out"].exists()


def test_exclude_from_skips_comments_and_combines_with_exclude(
    site: dict[str, Any], tmp_path: Path
) -> None:
    data = site["root"] / "data"
    (data / "big").mkdir(parents=True)
    (data / "big" / "blob").write_text("disposable\n")
    for name in [*H2_TRIO, "kept.db"]:
        (data / name).write_text(f"{name}\n")
    patterns = tmp_path / "exclusions"
    patterns.write_text("# Host state\n\n   \ndata/big\n#data/kept.db\n")
    args = ("--exclude", "data/events-log-db*", "--exclude-from", str(patterns))
    manifest = export_ok(site, "final", *args)
    copy = site["out"] / "site" / "data"
    for name in [*H2_TRIO, "big"]:
        assert not (copy / name).exists(), name
    assert (copy / "kept.db").is_file()
    assert manifest["excluded"] == [*EXCLUDED, "data/events-log-db*", "data/big"]


def test_exclude_from_refuses_a_missing_file(
    site: dict[str, Any], tmp_path: Path
) -> None:
    missing = str(tmp_path / "absent")
    message = f"--exclude-from {missing}: "
    export_fails(site, message, "seed", "--exclude-from", missing)
    assert not site["out"].exists()


def test_exclude_refuses_a_wildcard_matching_all_users_state(
    site: dict[str, Any],
) -> None:
    (site["root"] / "data" / "x-All-Users-state").mkdir(parents=True)
    export_fails(site, "--exclude data/x*", "seed", "--exclude", "data/x*")
    assert not site["out"].exists()


@pytest.mark.parametrize("pattern", ["data/plugin", "data/pl*", "data/plugin/deep"])
@pytest.mark.parametrize("kind", ["dir", "file"])
def test_exclude_refuses_a_directory_holding_all_users_state(
    site: dict[str, Any], pattern: str, kind: str
) -> None:
    state = site["root"] / "data" / "plugin" / "deep" / "All-Users-state"
    state.parent.mkdir(parents=True)
    if kind == "dir":
        state.mkdir()
    else:
        state.write_text("state\n")
    export_fails(site, f"--exclude {pattern}", "seed", "--exclude", pattern)
    assert not site["out"].exists()


def test_exclude_does_not_follow_links_out_of_the_excluded_path(
    site: dict[str, Any], tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    (outside / "All-Users-state").mkdir(parents=True)
    plugin = site["root"] / "data" / "plugin"
    plugin.mkdir(parents=True)
    (plugin / "link").symlink_to(outside)
    (site["root"] / "data" / "pl-link").symlink_to(outside)
    for pattern in ["data/plugin", "data/pl-link", "data/pl*"]:
        export_ok(site, "seed", "--exclude", pattern, "--drop-foreign-links")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
@pytest.mark.parametrize(
    "pattern", ["data/plugin", "data/plugin/locked/x*", "data/plugin/locked/x"]
)
def test_exclude_refuses_a_directory_it_cannot_inspect(
    site: dict[str, Any], pattern: str
) -> None:
    locked = site["root"] / "data" / "plugin" / "locked"
    (locked / "x").mkdir(parents=True)
    locked.chmod(0)
    try:
        export_fails(site, f"cannot inspect {locked}", "seed", "--exclude", pattern)
        assert not site["out"].exists()
    finally:
        locked.chmod(0o700)


@pytest.mark.parametrize("where", ["site", "parent"])
def test_exclude_refuses_any_path_when_the_store_holds_the_site(
    site: dict[str, Any], where: str
) -> None:
    store = site["root"] if where == "site" else site["root"].parent
    export_fails(
        site, "--exclude data/x", "seed", "--git", str(store), "--exclude", "data/x"
    )
    assert not site["out"].exists()


def test_exclude_refuses_a_store_given_inside_the_site(
    site: dict[str, Any],
) -> None:
    store = site["root"] / "srv" / "repos"
    shutil.copytree(site["root"] / "git", store, symlinks=True)
    export_fails(site, "--exclude srv", "seed", "--git", str(store), "--exclude", "srv")
    assert not site["out"].exists()
    link = site["root"] / "repos-link"
    link.symlink_to(store)
    export_fails(
        site,
        "--exclude srv/repos",
        "seed",
        "--git",
        str(link),
        "--exclude",
        "srv/repos",
    )


def has_python_zstd() -> bool:
    try:
        importlib.import_module("compression.zstd")
    except ImportError:
        return False
    return True


needs_python_zstd = pytest.mark.skipif(
    not has_python_zstd(), reason="Python packing needs compression.zstd, 3.14+"
)
HOST_LINKS = [
    ("hooks/change-merged", "/usr/local/bin/change-merged"),
    ("hooks/patchset-created", "../../outside/patchset-created"),
]
# Runs the tool with compression.zstd unimportable, as on Python 3.13 or older.
WITHOUT_PYTHON_ZSTD = (
    "import os, runpy, sys; tool = sys.argv.pop(1); sys.argv[0] = tool;"
    " sys.path[0] = os.path.dirname(tool); sys.modules['compression.zstd'] = None;"
    " runpy.run_path(tool, run_name='__main__')"
)


def add_link(site: dict[str, Any], name: str, target: str) -> None:
    (site["root"] / name).parent.mkdir(parents=True, exist_ok=True)
    (site["root"] / name).symlink_to(target)


def chart_links(site: dict[str, Any]) -> None:
    """The links a chart site holds: site-init's g2p link and hook links."""
    root = site["root"]
    (root / "etc" / "replication.config").write_text("[remote]\n")
    add_link(
        site,
        ".config/gerrit_to_platform/replication.config",
        "/var/gerrit/etc/replication.config",
    )
    for hook in ("change-merged", "patchset-created"):
        add_link(site, f"hooks/{hook}", f"/opt/gerrit-tools/bin/{hook}")


def unzstd(archive: Path) -> bytes:
    """Decompress archive with the zstd program, or compression.zstd."""
    if shutil.which("zstd"):
        command = ["zstd", "-q", "-d", "-c", str(archive)]
        return subprocess.run(command, capture_output=True, check=True).stdout
    data: bytes = importlib.import_module("compression.zstd").decompress(
        archive.read_bytes()
    )
    return data


def test_help_documents_the_host_options() -> None:
    result = run_export("--help")
    assert result.returncode == 0
    for text in ("--zstd", "--drop-foreign-links", "gerrit_export_host.py"):
        assert text in result.stdout, text


def test_help_documents_the_upload_and_exclusion_options() -> None:
    result = run_export("--help")
    assert result.returncode == 0
    for text in ("--sse", "--upload-urls", "--exclude-from", "fresh prefix"):
        assert text in result.stdout, text


@pytest.mark.parametrize("mode", ["seed", "final"])
def test_export_accepts_the_sites_own_g2p_link(site: dict[str, Any], mode: str) -> None:
    root = Path(os.path.realpath(site["root"]))
    (root / "etc" / "replication.config").write_text("[remote]\n")
    add_link(
        site,
        ".config/gerrit_to_platform/replication.config",
        str(root / "etc" / "replication.config"),
    )
    export_ok(site, mode)
    assert not os.path.lexists(site["out"] / "site" / ".config" / "gerrit_to_platform")


@pytest.mark.parametrize("target", ["etc/other.config", "etc"])
def test_export_refuses_another_g2p_link_into_the_site(
    site: dict[str, Any], target: str
) -> None:
    root = Path(os.path.realpath(site["root"]))
    (root / "etc" / "other.config").write_text("token = x\n")
    add_link(site, ".config/gerrit_to_platform/replication.config", str(root / target))
    export_fails(site, "under another name", "final")


@pytest.mark.parametrize("mode", ["seed", "final", "backup"])
def test_export_refuses_links_the_import_refuses(
    site: dict[str, Any], mode: str
) -> None:
    for name, target in HOST_LINKS:
        add_link(site, name, target)
    result = export_fails(site, "--drop-foreign-links", mode)
    for name, target in HOST_LINKS:
        assert f"{name} -> {target}" in result.stderr
    assert "--exclude" in result.stderr
    assert not site["out"].exists()


@pytest.mark.parametrize("mode", ["final", "backup"])
def test_drop_foreign_links_leaves_them_out(site: dict[str, Any], mode: str) -> None:
    if mode == "backup" and not shutil.which("zstd") and not has_python_zstd():
        pytest.skip("backup packs, which needs zstd or compression.zstd")
    for name, target in HOST_LINKS:
        add_link(site, name, target)
    add_link(site, "hooks/ref-updated", "/opt/gerrit-tools/bin/ref-updated")
    result = run_on(site, mode, "--drop-foreign-links")
    assert result.returncode == 0, result.stderr
    manifest = json.loads((site["out"] / "manifest.json").read_text())
    assert manifest["dropped_links"] == sorted(n for n, _ in HOST_LINKS)
    for name, _ in HOST_LINKS:
        assert result.stderr.count(name) == 1, result.stderr
        assert not os.path.lexists(site["out"] / "site" / name)
    kept = site["out"] / "site" / "hooks" / "ref-updated"
    assert os.readlink(kept) == "/opt/gerrit-tools/bin/ref-updated"


@pytest.mark.parametrize("hooks_path", ["", "/var/gerrit/hooks"])
def test_export_passes_links_the_import_accepts(
    site: dict[str, Any], hooks_path: str
) -> None:
    if hooks_path:
        config = site["root"] / "etc" / "gerrit.config"
        config.write_text(config.read_text() + f"[hooks]\n\tpath = {hooks_path}\n")
    add_link(site, "hooks/change-merged", "/opt/gerrit-tools/bin/change-merged")
    add_link(site, "hooks/comment-added", "../etc/comment-added")
    manifest = export_ok(site, "final")
    out = site["out"] / "site" / "hooks"
    assert os.readlink(out / "change-merged") == "/opt/gerrit-tools/bin/change-merged"
    assert os.readlink(out / "comment-added") == "../etc/comment-added"
    assert "dropped_links" not in manifest


@pytest.mark.parametrize("exclude", ["hooks", "hooks/change-*"])
def test_exclude_covering_a_foreign_link_lets_the_export_run(
    site: dict[str, Any], exclude: str
) -> None:
    add_link(site, "hooks/change-merged", "/usr/local/bin/change-merged")
    manifest = export_ok(site, "final", "--exclude", exclude)
    assert not os.path.lexists(site["out"] / "site" / "hooks" / "change-merged")
    assert "dropped_links" not in manifest


@pytest.mark.parametrize(
    "name", ["etc/gerrit.config", "etc/secure.config", "data/replication/ref-updates"]
)
def test_drop_foreign_links_refuses_links_on_site_structure(
    site: dict[str, Any], tmp_path: Path, name: str
) -> None:
    held = tmp_path / "held"
    held.write_bytes((site["root"] / "etc" / "gerrit.config").read_bytes())
    (site["root"] / name).unlink(missing_ok=True)
    add_link(site, name, str(held))
    export_fails(site, "replace the link", "final", "--drop-foreign-links")
    assert not site["out"].exists()


LINKED_STRUCTURE = [
    # A linked keystore, even to a file within the site.
    ([("etc/host-saml.jks", "real.jks")], "etc/host-saml.jks, which is a link"),
    # A link under data/replication, and a directory link that leads into it.
    (
        [("data/replication/ref-updates", "../../queue")],
        "data/replication/ref-updates, a link under data/replication",
    ),
    (
        [("data/replication", "../queue")],
        "data/replication, which is a link",
    ),
    # A path the import needs beneath a link.
    ([("etc", "conf")], "etc/gerrit.config, which lies beneath etc, a link"),
    (
        [("etc/gerrit.config", "../conf/gerrit.config")],
        "etc/gerrit.config, which is a link",
    ),
    # Configuration leading into a repository store linked out of the site.
    (
        [("srv", "STORE"), ("etc/gerrit.config", "../srv/host.config")],
        "etc/gerrit.config, which is a link",
    ),
]


@pytest.mark.parametrize(("links", "error"), LINKED_STRUCTURE)
def test_links_on_what_the_import_needs_are_refused(
    site: dict[str, Any], tmp_path: Path, links: list[tuple[str, str]], error: str
) -> None:
    root = site["root"]
    config = ["git", "config", "-f", str(root / "etc" / "gerrit.config")]
    subprocess.run([*config, "saml.keystorePath", "etc/host-saml.jks"], check=True)
    (root / "etc" / "real.jks").write_bytes(b"keystore")
    (root / "queue").mkdir()
    (root / "conf").mkdir()
    shutil.copy(root / "etc" / "gerrit.config", root / "conf" / "gerrit.config")
    store = tmp_path / "external" / "repos"
    if ("srv", "STORE") in links:
        subprocess.run([*config, "gerrit.basePath", "srv"], check=True)
        store.parent.mkdir()
        os.replace(root / "git", store)
        shutil.copy(root / "etc" / "gerrit.config", store / "host.config")
    for name, target in links:
        path = root / name
        if path.is_dir() and not path.is_symlink():
            if name == "etc":
                shutil.copytree(path, root / target, dirs_exist_ok=True)
            shutil.rmtree(path)
        path.unlink(missing_ok=True)
        add_link(site, name, str(store) if target == "STORE" else target)
    for mode, args in [
        ("seed", []),
        ("final", ["--drop-foreign-links"]),
        ("backup", ["--drop-foreign-links", "--exclude", "queue"]),
    ]:
        result = export_fails(site, error, mode, *args)
        assert "replace the link with the file or directory" in result.stderr
        assert not site["out"].exists()


@pytest.mark.parametrize(
    "configured",
    ["etc/host-saml.jks", "SITE/etc/host-saml.jks", "/var/gerrit/etc/host-saml.jks"],
)
@pytest.mark.parametrize(
    ("args", "error"),
    [
        (["--drop-foreign-links"], "etc/host-saml.jks, which is a link"),
        (["--exclude", "etc/host-*"], "--exclude etc/host-* overlaps site structure"),
    ],
)
def test_configured_saml_keystore_is_kept(
    site: dict[str, Any], tmp_path: Path, configured: str, args: list[str], error: str
) -> None:
    root = site["root"]
    held = tmp_path / "host-saml.jks"
    held.write_bytes(b"keystore")
    path = configured.replace("SITE", str(root.resolve()))
    config = ["git", "config", "-f", str(root / "etc" / "gerrit.config")]
    subprocess.run([*config, "saml.keystorePath", path], check=True)
    add_link(site, "etc/host-saml.jks", str(held))
    export_fails(site, error, "final", *args)
    assert not site["out"].exists()


@pytest.mark.parametrize(
    "configured",
    [
        "./etc/host.jks",
        "etc/./host.jks",
        "etc//host.jks",
        "etc/host.jks/",
        "tmp/../etc/host.jks",
        "../site/etc/host.jks",
        "SITE/etc/../etc/host.jks",
        "SITE/./etc/host.jks",
        "/var/gerrit/tmp/../etc/host.jks",
        "SITE",
    ],
)
def test_unnormalized_saml_keystore_is_refused(
    site: dict[str, Any], configured: str
) -> None:
    root = site["root"]
    path = configured.replace("SITE", str(root.resolve()))
    config = ["git", "config", "-f", str(root / "etc" / "gerrit.config")]
    subprocess.run([*config, "saml.keystorePath", path], check=True)
    (root / "tmp").mkdir(exist_ok=True)
    (root / "etc" / "host.jks").write_bytes(b"keystore")
    for mode, args in [
        ("backup", []),
        ("seed", ["--exclude", "etc/host*"]),
        ("final", ["--drop-foreign-links"]),
    ]:
        result = export_fails(site, f"saml.keystorePath {path} ", mode, *args)
        assert "the site" in result.stderr
        assert not site["out"].exists()


@pytest.mark.parametrize(
    "configured",
    ["/opt/keys/host.jks", "/var/gerrit-old/etc/host.jks", "SITE-old/etc/host.jks"],
)
def test_saml_keystore_outside_the_site_is_refused(
    site: dict[str, Any], configured: str
) -> None:
    root = site["root"]
    path = configured.replace("SITE", str(root.resolve()))
    config = ["git", "config", "-f", str(root / "etc" / "gerrit.config")]
    subprocess.run([*config, "saml.keystorePath", path], check=True)
    for mode, args in [
        ("backup", []),
        ("seed", ["--exclude", "etc/host*"]),
        ("final", ["--drop-foreign-links"]),
    ]:
        result = export_fails(
            site, f"saml.keystorePath {path} lies outside", mode, *args
        )
        assert "move the keystore into the site" in result.stderr
        assert not site["out"].exists()


@pytest.mark.parametrize("kind", ["missing", "directory"])
@pytest.mark.parametrize(
    "configured", ["etc/host.jks", "SITE/etc/host.jks", "/var/gerrit/etc/host.jks"]
)
def test_configured_saml_keystore_must_be_a_file(
    site: dict[str, Any], configured: str, kind: str
) -> None:
    root = site["root"]
    path = configured.replace("SITE", str(root.resolve()))
    config = ["git", "config", "-f", str(root / "etc" / "gerrit.config")]
    subprocess.run([*config, "saml.keystorePath", path], check=True)
    if kind == "directory":
        (root / "etc" / "host.jks").mkdir()
    for mode, args in [
        ("backup", []),
        ("seed", ["--drop-foreign-links"]),
        ("final", ["--exclude", "scratch"]),
    ]:
        result = export_fails(site, "SAML keystore etc/host.jks, which is", mode, *args)
        assert "not a regular file" in result.stderr
        assert not site["out"].exists()


@pytest.mark.parametrize(
    "configured", ["etc/samlKeystore.jks", "/var/gerrit/etc/samlKeystore.jks"]
)
def test_missing_default_saml_keystore_passes(
    site: dict[str, Any], configured: str
) -> None:
    config = ["git", "config", "-f", str(site["root"] / "etc" / "gerrit.config")]
    subprocess.run([*config, "saml.keystorePath", configured], check=True)
    export_ok(site, "backup")


@pytest.mark.parametrize(
    "configured",
    [
        "etc/bridge/host.jks",
        "SITE/etc/bridge/host.jks",
        "/var/gerrit/etc/bridge/host.jks",
    ],
)
def test_keystore_beneath_a_linked_ancestor_is_refused(
    site: dict[str, Any], configured: str
) -> None:
    root = site["root"]
    path = configured.replace("SITE", str(root.resolve()))
    config = ["git", "config", "-f", str(root / "etc" / "gerrit.config")]
    subprocess.run([*config, "saml.keystorePath", path], check=True)
    (root / "data" / "deep").mkdir(parents=True, exist_ok=True)
    (root / "data" / "deep" / "host.jks").write_bytes(b"keystore")
    add_link(site, "etc/bridge", "../data/deep")
    error = "etc/bridge/host.jks, which lies beneath etc/bridge, a link"
    for mode, args in [("seed", []), ("final", ["--exclude", "data/deep*"])]:
        export_fails(site, error, mode, *args)
        assert not site["out"].exists()


@pytest.mark.parametrize(
    ("base", "keystore"),
    [
        ("git", "logs/host.jks"),
        ("git", "x.lock/host.jks"),
        ("git", "tmp/host.jks"),
        ("srv/repos", "srv/repos/host.jks"),
        ("git", "git/host.jks"),
        ("git", "plugins/host.jks"),
        ("git", "lib/host.jks"),
    ],
)
def test_what_the_import_needs_in_a_path_left_out_is_refused(
    site: dict[str, Any], base: str, keystore: str
) -> None:
    root = site["root"]
    config = ["git", "config", "-f", str(root / "etc" / "gerrit.config")]
    subprocess.run([*config, "gerrit.basePath", base], check=True)
    subprocess.run([*config, "saml.keystorePath", keystore], check=True)
    (root / base).parent.mkdir(parents=True, exist_ok=True)
    os.replace(root / "git", root / base)
    (root / keystore).parent.mkdir(parents=True, exist_ok=True)
    (root / keystore).write_bytes(b"keystore")
    for mode in ("backup", "seed", "final"):
        result = export_fails(site, f"{keystore}, which lies in a path", mode)
        assert "move it to a path both keep" in result.stderr
        assert not site["out"].exists()


@pytest.mark.parametrize(
    "links",
    [
        [("hooks/custom", "../plugins/custom.jar")],
        [("hooks/key", "../.ssh/id_rsa")],
        [("extra", "lib"), ("hooks/custom", "../extra/custom.jar")],
    ],
)
def test_links_into_trees_the_import_skips_are_refused(
    site: dict[str, Any], links: list[tuple[str, str]]
) -> None:
    for name, target in links:
        add_link(site, name, target)
    result = export_fails(site, "--drop-foreign-links", "final")
    for name, target in links:
        assert f"{name} -> {target}" in result.stderr
    manifest = export_ok(site, "final", "--drop-foreign-links")
    assert manifest["dropped_links"] == sorted(n for n, _ in links)


@pytest.mark.parametrize("skipped", ["plugins", "lib"])
def test_links_through_a_link_the_import_skips_are_refused(
    site: dict[str, Any], skipped: str
) -> None:
    shutil.rmtree(site["root"] / skipped, ignore_errors=True)
    (site["root"] / "data" / "custom").mkdir(parents=True)
    add_link(site, skipped, "data")
    add_link(site, "hooks/custom", f"../{skipped}/custom")
    result = export_fails(site, "--drop-foreign-links", "final")
    assert f"hooks/custom -> ../{skipped}/custom" in result.stderr
    manifest = export_ok(site, "final", "--drop-foreign-links")
    assert manifest["dropped_links"] == ["hooks/custom"]


def import_unpacks(site: dict[str, Any], tmp_path: Path) -> None:
    """Unpack the export's site.tar.zst as site-import does, setting its
    absolute links aside for skip_regenerated; raise if refused.
    """
    if sys.version_info < (3, 11):
        pytest.skip("site-import's code needs Python 3.11 or newer")
    script = (
        "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]);"
        " import site_import_unpack as u; out = Path(sys.argv[3]); links = [];"
        " u.unpack(Path(sys.argv[2]), out, links); u.skip_regenerated(links,"
        " out / 'site' / 'etc' / 'gerrit.config', Path('/opt/gerrit-tools/bin'))"
    )
    scripts = SCRIPT.parent.parent / "K8S" / "charts" / "gerrit" / "files" / "scripts"
    archive, out = site["out"] / "site.tar.zst", tmp_path / "imported"
    command = [sys.executable, "-c", script, str(scripts), str(archive), str(out)]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


@needs_zstd
@pytest.mark.parametrize(
    ("links", "dropped"),
    [
        # Unpacked before z, the hook resolves into plugins/.
        (
            [("z", "data/sub"), ("hooks/custom", "../z/../plugins/custom")],
            ["hooks/custom"],
        ),
        # Once a is dropped, the hook leaves the site.
        (
            [("a", "plugins/deep"), ("hooks/custom", "../a/../../data")],
            ["a", "hooks/custom"],
        ),
    ],
)
def test_links_are_checked_as_the_import_unpacks_them(
    site: dict[str, Any],
    tmp_path: Path,
    links: list[tuple[str, str]],
    dropped: list[str],
) -> None:
    (site["root"] / "data" / "sub").mkdir(parents=True, exist_ok=True)
    for name, target in links:
        add_link(site, name, target)
    result = export_fails(site, "--drop-foreign-links", "final")
    for name, target in links:
        assert (f"{name} -> {target}" in result.stderr) == (name in dropped)
    manifest = export_ok(site, "final", "--pack", "--drop-foreign-links")
    assert manifest["dropped_links"] == dropped
    import_unpacks(site, tmp_path)


@needs_zstd
@pytest.mark.parametrize(
    ("target", "dropped"),
    [
        ("/opt/gerrit-tools/bin/change-merged", []),
        ("/usr/local/bin/change-merged", ["hooks/change-merged"]),
    ],
)
def test_links_through_an_absolute_link_resolve_without_it(
    site: dict[str, Any], tmp_path: Path, target: str, dropped: list[str]
) -> None:
    # The import sets absolute links aside, so the alias resolves to nothing.
    add_link(site, "hooks/change-merged", target)
    add_link(site, "hooks/custom", "change-merged")
    manifest = export_ok(site, "final", "--pack", "--drop-foreign-links")
    assert manifest.get("dropped_links", []) == dropped
    assert os.readlink(site["out"] / "site" / "hooks" / "custom") == "change-merged"
    import_unpacks(site, tmp_path)


@needs_zstd
def test_links_through_a_lock_directory_resolve_without_it(
    site: dict[str, Any], tmp_path: Path
) -> None:
    # rsync leaves a.lock/ out whole, so the import resolves the hook lexically.
    (site["root"] / "data" / "sub" / "deep").mkdir(parents=True)
    add_link(site, "a.lock/bridge", "../data/sub/deep")
    add_link(site, "hooks/custom", "../a.lock/bridge/../../plugins/custom")
    result = export_fails(site, "--drop-foreign-links", "final")
    assert "hooks/custom -> ../a.lock/bridge/../../plugins/custom" in result.stderr
    manifest = export_ok(site, "final", "--pack", "--drop-foreign-links")
    assert manifest["dropped_links"] == ["hooks/custom"]
    import_unpacks(site, tmp_path)


@pytest.mark.parametrize("target", ["../../site/data", "../x/../../site/data"])
def test_links_leaving_the_site_and_coming_back_are_refused(
    site: dict[str, Any], target: str
) -> None:
    # Placed at /var/gerrit, ../../site/data would lead to /var/site/data.
    (site["root"] / "x").mkdir()
    add_link(site, "hooks/custom", target)
    result = export_fails(site, "--drop-foreign-links", "final")
    assert f"hooks/custom -> {target}" in result.stderr
    manifest = export_ok(site, "final", "--drop-foreign-links")
    assert manifest["dropped_links"] == ["hooks/custom"]


def test_links_within_trees_the_import_skips_pass(site: dict[str, Any]) -> None:
    for name in ("plugins/custom.jar", "lib/custom.jar", "lost+found/x", "cache/x"):
        add_link(site, name, f"/opt/{name}")
    manifest = export_ok(site, "final", "--include-cache")
    assert "dropped_links" not in manifest
    out = site["out"] / "site"
    assert os.readlink(out / "plugins" / "custom.jar") == "/opt/plugins/custom.jar"
    assert os.readlink(out / "cache" / "x") == "/opt/cache/x"


@needs_zstd
@needs_python_zstd
def test_python_packs_archives_the_zstd_program_reads(
    site: dict[str, Any], tmp_path: Path
) -> None:
    path = tool_path(tmp_path, hide=("zstd",))
    manifest = export_ok(
        site, "final", "--pack", "--zstd", "python", env={"PATH": path}
    )
    assert sorted(manifest["archives"]) == ARCHIVES
    for name, digest in manifest["archives"].items():
        archive = site["out"] / name
        assert archive.stat().st_mode & 0o777 == 0o600
        assert hashlib.sha256(archive.read_bytes()).hexdigest() == digest
        with tarfile.open(fileobj=io.BytesIO(unzstd(archive))) as tar:
            names = tar.getnames()
        assert name.split(".")[0] in names


@needs_python_zstd
@pytest.mark.parametrize("mode", ["final", "backup"])
def test_auto_packs_with_python_without_the_zstd_program(
    site: dict[str, Any], tmp_path: Path, mode: str
) -> None:
    path = tool_path(tmp_path, hide=("zstd",))
    manifest = export_ok(site, mode, "--pack", env={"PATH": path})
    with tarfile.open(fileobj=io.BytesIO(unzstd(site["out"] / "site.tar.zst"))) as tar:
        assert "site/etc/gerrit.config" in tar.getnames()
    assert sorted(manifest["archives"]) == ARCHIVES


@pytest.mark.parametrize("choice", [(), ("--zstd", "auto"), ("--zstd", "python")])
def test_packing_without_zstd_names_both_remedies(
    site: dict[str, Any], tmp_path: Path, choice: tuple[str, ...]
) -> None:
    paths = ["--site", str(site["root"]), "--out", str(site["out"])]
    result = subprocess.run(
        [sys.executable, "-c", WITHOUT_PYTHON_ZSTD, str(SCRIPT), "final", "--pack"]
        + [*choice, *paths],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": tool_path(tmp_path, hide=("zstd",))},
        check=False,
    )
    assert result.returncode != 0
    assert "zstd" in result.stderr
    assert "--python 3.14" in result.stderr
    assert not site["out"].exists()


@pytest.mark.parametrize("mode", ["seed", "final", "backup"])
@pytest.mark.parametrize(
    "modules", [(), ("gerrit_export_git",), ("gerrit_export_host",)]
)
def test_every_mode_names_a_missing_module(
    site: dict[str, Any], tmp_path: Path, mode: str, modules: tuple[str, ...]
) -> None:
    (tmp_path / "lone").mkdir()
    for module in modules:
        shutil.copy(SCRIPT.parent / f"{module}.py", tmp_path / "lone")
    result = run_lone_copy(site, tmp_path, mode)
    assert result.returncode != 0
    errors = result.stderr.splitlines()
    assert len(errors) == 1, result.stderr
    assert errors[0].startswith("gerrit-site-export.py: error: ")
    for module in {"gerrit_export_git", "gerrit_export_host"} - set(modules):
        assert f"{module}.py" in errors[0]
    assert "every mode" in errors[0]
    assert not site["out"].exists()


@START_XFAIL
def test_every_mode_names_a_missing_start_module(
    site: dict[str, Any], tmp_path: Path
) -> None:
    (tmp_path / "lone").mkdir()
    for module in ("gerrit_export_git", "gerrit_export_host"):
        shutil.copy(SCRIPT.parent / f"{module}.py", tmp_path / "lone")
    result = run_lone_copy(site, tmp_path, "seed")
    assert result.returncode != 0
    assert "gerrit_export_start.py" in result.stderr
    assert not site["out"].exists()


@needs_zstd
def test_default_backup_of_a_chart_site_adds_no_manifest_keys(
    site: dict[str, Any],
) -> None:
    chart_links(site)
    manifest = export_ok(site, "backup")
    assert list(manifest) == [
        "schema",
        "created",
        "mode",
        "consistency",
        "gerrit_version",
        "site",
        "git",
        "ssh_host_keys",
        "excluded",
        "archives",
    ]
    hooks = site["out"] / "site" / "hooks"
    assert os.readlink(hooks / "change-merged") == "/opt/gerrit-tools/bin/change-merged"

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Fuzz site import's manifest.json checks.

The contracts, from ``K8S/charts/gerrit/files/scripts/site_import_archive.py``:

* ``load_manifest(path, pin)``: "Parse and check manifest.json; return
  it with its SHA-256." It refuses, with SiteImportError, a manifest
  whose SHA-256 is "not the expected" pin, one that "is not JSON", "not
  a schema 1 manifest", not a "final or backup" export, one that does
  not "list exactly git.tar.zst and site.tar.zst", that "lacks
  git.repositories or ssh_host_keys", or whose saml_profile "is not a
  SAML profile name".
* ``check_source_version(manifest, allow_unknown)``: "Refuse an export
  of a release older than site import supports", 3.7.0, the "oldest
  release whose site the image's init upgrades in one step"; a version
  it does not recognise passes only with allow_unknown.

The harness derives each verdict from the raw bytes on its own and
requires the code to reach the same one, raising nothing but
SiteImportError.

Input layout: the first byte modulo 3 picks the pin (none, the input's
SHA-256, or a SHA-256 that differs from it) and bit 3 of that byte
sets allow_unknown; the rest is manifest.json, byte for byte.

Run from the repository root, with Atheris installed:
``python tests/fuzz/fuzz_site_import_manifest.py [libFuzzer options] [dir|file ...]``.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parents[2] / "K8S/charts/gerrit/files/scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from site_import_archive import check_source_version, load_manifest  # noqa: E402
from site_import_common import SiteImportError  # noqa: E402

ARCHIVE_NAMES = {"git.tar.zst", "site.tar.zst"}
MODES = ("final", "backup")
OLDEST = (3, 7, 0)
PROFILE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")


class ContractBroken(AssertionError):
    """An input for which the code under test broke its contract."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ContractBroken(message)


def _profile_ok(value: object) -> bool:
    """None, or a name of [a-z0-9-] that starts and ends with [a-z0-9]."""
    if value is None:
        return True
    return (
        type(value) is str
        and value != ""
        and set(value) <= PROFILE_CHARS
        and value[0] != "-"
        and value[-1] != "-"
    )


def parse(raw: bytes) -> dict[str, Any] | None:
    """The manifest raw holds when it is a JSON object, else None."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def manifest_ok(data: dict[str, Any] | None) -> bool:
    """Whether a parsed manifest meets every check load_manifest documents."""
    if data is None:
        return False
    git = data.get("git")
    archives = data.get("archives")
    return (
        type(data.get("schema")) is int
        and data["schema"] == 1
        and type(data.get("mode")) is str
        and data["mode"] in MODES
        and type(archives) is dict
        and set(archives) == ARCHIVE_NAMES
        and type(git) is dict
        and type(git.get("repositories")) is dict
        and type(data.get("ssh_host_keys")) is dict
        and _profile_ok(data.get("saml_profile"))
    )


def same_json(left: object, right: object) -> bool:
    """Whether two parsed JSON values are equal in type, order and value.

    Iterative, since a value as deep as the parser allows would pass
    the recursion limit here; float.hex() tells NaN, -0.0 and 1.0 from
    1 apart, which == does not.
    """
    pending = [(left, right)]
    while pending:
        a, b = pending.pop()
        if type(a) is not type(b):
            return False
        if isinstance(a, dict) and isinstance(b, dict):
            if list(a) != list(b):
                return False
            pending.extend((a[k], b[k]) for k in a)
        elif isinstance(a, list) and isinstance(b, list):
            if len(a) != len(b):
                return False
            pending.extend(zip(a, b, strict=True))
        elif isinstance(a, float) and isinstance(b, float):
            if a.hex() != b.hex():
                return False
        elif a != b:
            return False
    return True


def check_manifest(
    raw: bytes, pin: str, outcome: tuple[dict[str, Any], str] | None
) -> None:
    """outcome is load_manifest's return value, None for SiteImportError."""
    digest = hashlib.sha256(raw).hexdigest()
    parsed = parse(raw)
    accept = (not pin or pin == digest) and manifest_ok(parsed)
    if not accept:
        _require(outcome is None, "accepted a manifest it must refuse")
        return
    _require(outcome is not None, "refused a valid manifest")
    assert outcome is not None
    data, returned = outcome
    _require(returned == digest, "digest is not the SHA-256 of the bytes")
    _require(same_json(data, parsed), "returned manifest differs from the file")


def _digits(text: str, start: int) -> tuple[str, int]:
    end = start
    while end < len(text) and text[end].isdecimal():
        end += 1
    return text[start:end], end


def expected_release(value: object) -> tuple[int, ...] | None:
    """The release ``v?N.N[.N]`` at the start of str(value or "").

    re's ``\\d`` matches any Unicode decimal digit; a part of more
    digits than int() converts is not a release site import recognises.
    """
    if isinstance(value, (list, dict)):
        # str() of either starts with [ or {, which no release does
        return None
    text = str(value or "")
    at = 1 if text.startswith("v") else 0
    major, at = _digits(text, at)
    if not major or text[at : at + 1] != ".":
        return None
    minor, at = _digits(text, at + 1)
    if not minor:
        return None
    patch = _digits(text, at + 1)[0] if text[at : at + 1] == "." else ""
    limit = sys.get_int_max_str_digits()
    parts = (major, minor, patch or "0")
    if limit and any(len(part) > limit for part in parts):
        return None
    return tuple(int("".join(str(unicodedata.decimal(c)) for c in p)) for p in parts)


def check_version(value: object, allow_unknown: bool, accepted: bool) -> None:
    """accepted is whether check_source_version returned for gerrit_version."""
    release = expected_release(value)
    if release is None:
        _require(accepted == allow_unknown, "unknown release verdict is wrong")
    else:
        _require(accepted == (release >= OLDEST), f"release {release} verdict")


def _load(path: Path, pin: str) -> tuple[dict[str, Any], str] | None:
    try:
        return load_manifest(path, pin)
    except SiteImportError:
        return None


def _version_accepted(manifest: dict[str, Any], allow_unknown: bool) -> bool:
    try:
        check_source_version(manifest, allow_unknown)
    except SiteImportError:
        return False
    return True


def check(data: bytes) -> None:
    """Run one input through both checks; raise ContractBroken on a breach."""
    if not data:
        return
    raw = data[1:]
    digest = hashlib.sha256(raw).hexdigest()
    pin = ("", digest, digest[::-1] if digest != digest[::-1] else "0")[data[0] % 3]
    allow_unknown = bool(data[0] & 8)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "manifest.json"
        path.write_bytes(raw)
        check_manifest(raw, pin, _load(path, pin))
    # A fresh parse, so check_source_version gets its own copy
    manifest = parse(raw)
    if manifest is not None:
        accepted = _version_accepted(manifest, allow_unknown)
        check_version(manifest.get("gerrit_version"), allow_unknown, accepted)


def _manifest(**changes: object) -> bytes:
    data: dict[str, object] = {
        "schema": 1,
        "mode": "final",
        "gerrit_version": "3.13.1",
        "archives": {"git.tar.zst": "0" * 64, "site.tar.zst": "0" * 64},
        "git": {"repositories": {"All-Projects.git": {"refs": 3}}},
        "ssh_host_keys": {"ssh_host_ed25519_key": "SHA256:x"},
        **changes,
    }
    return json.dumps(data).encode()


SEEDS: list[bytes] = [
    b"\x00" + _manifest(),
    b"\x01" + _manifest(mode="backup", saml_profile="lfx-1"),
    b"\x02" + _manifest(),
    b"\x09" + _manifest(gerrit_version="unknown"),
    b"\x00" + _manifest(gerrit_version="v3.6.8"),
    b"\x00" + _manifest(gerrit_version="3.10.0-rc1"),
    b"\x00" + _manifest(gerrit_version=3.7),
    b"\x00" + _manifest(gerrit_version="\u0663.\u0667"),
    b"\x09" + _manifest(gerrit_version="3." + "9" * 4400),
    b"\x00" + _manifest(schema=True),
    b"\x00" + _manifest(schema=1.0),
    b"\x00" + _manifest(saml_profile="-lfx"),
    b"\x00" + _manifest(saml_profile=None),
    b"\x00" + _manifest(archives={"git.tar.zst.age": "0", "site.tar.zst.age": "0"}),
    b"\x00" + _manifest(git={"repositories": []}),
    b"\x00" + _manifest(git={"repositories": {"r": [-0.0, 1.0, 1, True, None]}}),
    b"\x00" + _manifest()[:-1] + b', "n": ' + b"[" * 400 + b"NaN" + b"]" * 400 + b"}",
    b"\x00" + _manifest()[:-1] + b', "x": ' + b"[" * 600 + b"]" * 600 + b"}",
    b"\x00" + b"[" * 3000 + b"]" * 3000,
    b'\x00{"schema": ' + b"1" * 4400 + b"}",
    b"\x00\xef\xbb\xbf" + _manifest(),
    b"\x00\xff",
]


def _argv(argv: list[str]) -> list[str]:
    """argv, with a directory of SEEDS unless it names an input file."""
    if any(Path(arg).is_file() for arg in argv[1:] if not arg.startswith("-")):
        return argv
    seeds = Path(tempfile.mkdtemp(prefix="fuzz-site-import-manifest-"))
    for number, seed in enumerate(SEEDS):
        (seeds / f"seed-{number:03d}").write_bytes(seed)
    return [*argv, str(seeds)]


def main() -> None:
    import atheris  # type: ignore[import-not-found, unused-ignore]

    # basedpyright's bundled Atheris stubs omit instrument_all
    atheris.instrument_all()  # pyright: ignore[reportAttributeAccessIssue]
    atheris.Setup(_argv(sys.argv), check)
    atheris.Fuzz()


if __name__ == "__main__":
    main()

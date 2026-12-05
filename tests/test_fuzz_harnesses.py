# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Replay the fuzz harnesses' seeds and test their oracles.

The harnesses under tests/fuzz/ run under Atheris, which the test
environment does not install; each one's check() is plain Python, so
its seeds replay here, and each oracle must refuse a wrong result.
"""

from __future__ import annotations

import base64
import hashlib
import subprocess
import tarfile
from pathlib import Path
from types import ModuleType

import pytest

from tests.fuzz import (
    fuzz_g2p_inputs,
    fuzz_site_import_manifest,
    fuzz_site_import_unpack,
)

HARNESSES = (fuzz_g2p_inputs, fuzz_site_import_manifest, fuzz_site_import_unpack)
REPO = Path(__file__).resolve().parents[1]


def _ids(module: ModuleType) -> str:
    return module.__name__.rsplit(".", 1)[-1]


@pytest.mark.parametrize("harness", HARNESSES, ids=_ids)
def test_seeds_replay(harness: ModuleType) -> None:
    assert harness.SEEDS
    for seed in harness.SEEDS:
        harness.check(seed)


@pytest.mark.parametrize("harness", HARNESSES, ids=_ids)
def test_argv_adds_seeds_without_an_input_file(
    harness: ModuleType, tmp_path: Path
) -> None:
    argv = harness._argv(["fuzz", "-runs=0"])
    assert argv[:2] == ["fuzz", "-runs=0"]
    seeds = sorted(Path(argv[2]).iterdir())
    assert [s.read_bytes() for s in seeds] == harness.SEEDS
    crash = tmp_path / "crash"
    crash.write_bytes(b"x")
    assert harness._argv(["fuzz", str(crash)]) == ["fuzz", str(crash)]
    assert len(harness._argv(["fuzz", str(tmp_path)])) == 3


def test_only_harnesses_import_atheris() -> None:
    """The text that marks a harness appears in tests/fuzz/ alone."""
    marker = "import " + "atheris"
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "*.py"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    found = {p for p in listed if marker in (REPO / p).read_text(encoding="utf-8")}
    assert found == {f"tests/fuzz/{_ids(h)}.py" for h in HARNESSES}


class TestG2POracles:
    def test_org_tokens(self) -> None:
        harness = fuzz_g2p_inputs
        broken = harness.ContractBroken
        valid = base64.b64encode(b'[{"github_org": "a", "token": "t"}]').decode()
        assert harness.expected_org_tokens(valid) == {"a": "t"}
        assert harness.expected_org_tokens(valid[:-1]) is None
        with pytest.raises(broken):
            harness.check_org_tokens(" ", None)
        with pytest.raises(broken):
            harness.check_org_tokens("not-base64!!", {})
        with pytest.raises(broken):
            harness.check_org_tokens(valid, None)
        with pytest.raises(broken):
            harness.check_org_tokens(valid, {"a": "u"})
        with pytest.raises(broken):
            harness.check_planted_org_tokens([("a", "1")], {"a": "2"})

    def test_b64_excess_padding(self) -> None:
        b64_bytes = fuzz_g2p_inputs._b64_bytes
        assert b64_bytes("W10g=", excess_padding=True) == b"[] "
        assert b64_bytes("W10g===", excess_padding=True) == b"[] "
        assert b64_bytes("W10g=", excess_padding=False) is None
        for text in ("=", "==", "W10==", "W1=", "W10g=W10="):
            assert b64_bytes(text, excess_padding=True) is None
        assert b64_bytes("W10=", excess_padding=False) == b"[]"

    def test_comment_mappings(self) -> None:
        with pytest.raises(fuzz_g2p_inputs.ContractBroken):
            fuzz_g2p_inputs.check_comment_mappings('{"a": 1}', {"a": "1"})
        with pytest.raises(fuzz_g2p_inputs.ContractBroken):
            fuzz_g2p_inputs.check_comment_mappings('{"a": "b"}', None)

    def test_interval(self) -> None:
        with pytest.raises(fuzz_g2p_inputs.ContractBroken):
            fuzz_g2p_inputs.check_interval("2m", 2)
        with pytest.raises(fuzz_g2p_inputs.ContractBroken):
            fuzz_g2p_inputs.check_interval("2x", 2)

    def test_normalised(self) -> None:
        with pytest.raises(fuzz_g2p_inputs.ContractBroken):
            fuzz_g2p_inputs.check_normalised("/ /", "/ ")
        with pytest.raises(fuzz_g2p_inputs.ContractBroken):
            fuzz_g2p_inputs.check_normalised("/a/b", "/a")


class TestManifestOracles:
    def test_manifest(self) -> None:
        harness = fuzz_site_import_manifest
        valid = harness._manifest()
        parsed = harness.parse(valid)
        assert parsed is not None
        with pytest.raises(harness.ContractBroken):
            harness.check_manifest(b'{"schema": true}', "", ({}, ""))
        with pytest.raises(harness.ContractBroken):
            harness.check_manifest(valid, "", None)
        with pytest.raises(harness.ContractBroken):
            harness.check_manifest(valid, "", (parsed, "0" * 64))
        digest = hashlib.sha256(valid).hexdigest()
        harness.check_manifest(valid, "", (parsed, digest))
        altered = harness.parse(valid)
        assert altered is not None
        altered["archives"]["git.tar.zst"] = "1" * 64
        with pytest.raises(harness.ContractBroken):
            harness.check_manifest(valid, "", (altered, digest))
        altered = harness.parse(valid)
        assert altered is not None
        altered["git"]["repositories"]["All-Projects.git"]["refs"] = 3.0
        with pytest.raises(harness.ContractBroken):
            harness.check_manifest(valid, "", (altered, digest))
        altered = harness.parse(valid)
        assert altered is not None
        altered["git"]["repositories"].clear()
        with pytest.raises(harness.ContractBroken):
            harness.check_manifest(valid, "", (altered, digest))

    def test_same_json(self) -> None:
        same_json = fuzz_site_import_manifest.same_json
        deep: list[object] = []
        for _ in range(5000):
            deep = [deep]
        assert same_json(deep, deep)
        assert same_json([float("nan")], [float("nan")])
        assert not same_json([0.0], [-0.0])
        assert not same_json([True], [1])
        assert not same_json({"a": 1, "b": 2}, {"b": 2, "a": 1})
        assert not same_json([1, 2], [1, 2, 2])

    def test_version(self) -> None:
        harness = fuzz_site_import_manifest
        assert harness.expected_release("v3.9") == (3, 9, 0)
        with pytest.raises(harness.ContractBroken):
            harness.check_version("3.6.9", False, True)
        with pytest.raises(harness.ContractBroken):
            harness.check_version("unknown", False, True)


class TestUnpackOracles:
    def test_member(self, tmp_path: Path) -> None:
        harness = fuzz_site_import_unpack
        root = harness.resolve(str(tmp_path))
        assert root is not None
        (tmp_path / "site").mkdir()
        (tmp_path / "site" / "up").symlink_to("..")
        member = tarfile.TarInfo("site/up/x")
        harness.check_member(root, tmp_path, member, "site/up/x", "refused")
        with pytest.raises(harness.ContractBroken):
            harness.check_member(root, tmp_path, member, "site/up/x", "")
        link = tarfile.TarInfo("site/h")
        link.type = tarfile.LNKTYPE
        link.linkname = "git/x"
        with pytest.raises(harness.ContractBroken):
            harness.check_member(root, tmp_path, link, "site/h", "")
        on_path = tarfile.TarInfo("site/.config")
        on_path.type = tarfile.SYMTYPE
        on_path.linkname = "x"
        with pytest.raises(harness.ContractBroken):
            harness.check_member(root, tmp_path, on_path, "site/.config", "")
        (tmp_path / "site" / "x").symlink_to(".")
        (tmp_path / "site" / "a").symlink_to("x/index")
        through = tarfile.TarInfo("site/a")
        with pytest.raises(harness.ContractBroken):
            harness.check_member(root, tmp_path, through, "site/a", "")

    def test_resolve_follows_links_and_stops_at_loops(self, tmp_path: Path) -> None:
        harness = fuzz_site_import_unpack
        (tmp_path / "a").symlink_to("b/../c")
        (tmp_path / "p").symlink_to("q")
        (tmp_path / "q").symlink_to("p")
        assert harness.resolve(str(tmp_path / "a" / "d")) == harness.resolve(
            str(tmp_path / "c" / "d")
        )
        assert harness.resolve(str(tmp_path / "p" / "x")) is None

    def test_credential_link(self) -> None:
        harness = fuzz_site_import_unpack
        link = tarfile.TarInfo("site/.ssh/id")
        link.type = tarfile.SYMTYPE
        link.linkname = "../id"
        with pytest.raises(harness.ContractBroken):
            harness.check_credential_link(link, "site/.ssh/id", "")
        link.linkname = "keys/id"
        with pytest.raises(harness.ContractBroken):
            harness.check_credential_link(link, "site/.ssh/id", "refused")

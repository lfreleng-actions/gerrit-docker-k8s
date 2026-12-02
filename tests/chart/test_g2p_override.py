# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Tests for ``hooks.g2p.version`` and ``hooks.g2p.commit``.

Checks that the chart renders the ``g2p-install`` init container, and
the ``g2p-tools`` volume that shadows the image's gerrit-to-platform at
``/opt/gerrit-tools``, only when one of the two values is set; that a
change to either rolls the pod; and the render failures for bad
values. Then runs ``g2p-install.sh`` with stand-ins for ``uv`` and
``python3`` on ``PATH`` to check the ``uv`` calls it makes and that it
fails closed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from chart.test_hooks import REPLICATION, helm_fails
from chart.test_render import CHART, DEVELOPMENT_AUTH, IMAGE_TAG
from chart.test_replication import egress_ports, find, pod_spec, render
from chart.test_saml import container

needs_helm = pytest.mark.skipif(shutil.which("helm") is None, reason="needs helm")

G2P_INSTALL = CHART / "files" / "scripts" / "g2p-install.sh"
VERSION = "0.4.0"
COMMIT = "0f2841bfcac6381e7e7b5778ee009398b212d900"
REPOSITORY = "https://gerrit.linuxfoundation.org/infra/releng/gerrit_to_platform"
ENTRY_POINTS = ("change-merged", "comment-added", "patchset-created")
TOOLS = "/opt/gerrit-tools"


def g2p_values(**g2p: Any) -> dict[str, Any]:
    """Return values enabling gerrit-to-platform with *g2p* added."""
    return {
        "replication": REPLICATION,
        "hooks": {"enabled": True, "g2p": {"enabled": True, **g2p}},
    }


def init_names(docs: list[Any]) -> list[str]:
    """Return the Gerrit pod's init container names, in order."""
    return [c["name"] for c in pod_spec(docs)["initContainers"]]


def tools_mount(docs: list[Any], name: str) -> list[dict[str, Any]]:
    """Return container *name*'s mounts of the g2p-tools volume."""
    return [
        m for m in container(docs, name)["volumeMounts"] if m["name"] == "g2p-tools"
    ]


@needs_helm
@pytest.mark.parametrize("values", [None, g2p_values()])
def test_unset_renders_none_of_it(tmp_path: Path, values: Any) -> None:
    docs = render(tmp_path, values)
    assert "g2p-install" not in init_names(docs)
    assert all(v["name"] != "g2p-tools" for v in pod_spec(docs)["volumes"])
    for name in ("site-init", "gerrit"):
        assert tools_mount(docs, name) == []


def assert_installs(docs: list[Any], env: dict[str, str]) -> None:
    """Check the g2p-install container, its volume and their mounts."""
    names = init_names(docs)
    assert names.index("g2p-install") < names.index("site-init")
    install = container(docs, "g2p-install")
    assert install["command"] == ["sh", "/scripts/g2p-install.sh"]
    assert {e["name"]: e["value"] for e in install["env"]} == {
        "HOME": "/tmp",
        "UV_CACHE_DIR": "/tmp/uv-cache",
        **env,
    }
    assert install["securityContext"] == container(docs, "site-init")["securityContext"]
    assert install["securityContext"]["readOnlyRootFilesystem"] is True
    mounts = {m["mountPath"]: m["name"] for m in install["volumeMounts"]}
    assert mounts == {"/scripts": "scripts", "/tmp": "tmp", TOOLS: "g2p-tools"}
    for name in ("site-init", "gerrit"):
        assert tools_mount(docs, name) == [
            {"name": "g2p-tools", "mountPath": TOOLS, "readOnly": True}
        ]
    volumes = [v for v in pod_spec(docs)["volumes"] if v["name"] == "g2p-tools"]
    assert volumes == [{"name": "g2p-tools", "emptyDir": {}}]


@needs_helm
@pytest.mark.xfail(strict=True, reason="hooks.g2p.version not implemented yet")
def test_version_installs_from_pypi(tmp_path: Path) -> None:
    docs = render(tmp_path, g2p_values(version=VERSION))
    assert_installs(docs, {"GERRIT_G2P_VERSION": VERSION})


@needs_helm
@pytest.mark.xfail(strict=True, reason="hooks.g2p.commit not implemented yet")
def test_commit_installs_from_the_repository(tmp_path: Path) -> None:
    docs = render(tmp_path, g2p_values(commit=COMMIT))
    assert_installs(
        docs, {"GERRIT_G2P_COMMIT": COMMIT, "GERRIT_G2P_REPOSITORY": REPOSITORY}
    )


@needs_helm
@pytest.mark.xfail(strict=True, reason="hooks.g2p.version not implemented yet")
def test_changing_the_version_rolls_the_pod(tmp_path: Path) -> None:
    def template(version: str) -> Any:
        sts = find(
            render(tmp_path, g2p_values(version=version)), "StatefulSet", "gerrit"
        )
        assert sts is not None
        return sts["spec"]["template"]

    assert template("0.4.0") != template("0.4.1")


@needs_helm
@pytest.mark.xfail(strict=True, reason="hooks.g2p.version not implemented yet")
@pytest.mark.parametrize("version", ["0.5.0rc1", "0.4.1.post1", "1.0.dev2", "2"])
def test_version_accepts_a_release(tmp_path: Path, version: str) -> None:
    install = container(render(tmp_path, g2p_values(version=version)), "g2p-install")
    assert {"name": "GERRIT_G2P_VERSION", "value": version} in install["env"]


@needs_helm
@pytest.mark.xfail(strict=True, reason="hooks.g2p override not validated yet")
@pytest.mark.parametrize(
    ("values", "message"),
    [
        (
            g2p_values(version=VERSION, commit=COMMIT),
            "set hooks.g2p.version or hooks.g2p.commit, not both",
        ),
        (
            {"hooks": {"g2p": {"version": VERSION}}},
            "hooks.g2p.version needs hooks.g2p.enabled",
        ),
        (
            {"hooks": {"enabled": True, "g2p": {"commit": COMMIT}}},
            "hooks.g2p.commit needs hooks.g2p.enabled",
        ),
        (g2p_values(version=">=0.4"), 'hooks.g2p.version ">=0.4"'),
        (g2p_values(version="0.4 "), 'hooks.g2p.version "0.4 "'),
        (g2p_values(version="latest"), 'hooks.g2p.version "latest"'),
        (g2p_values(commit=COMMIT[:12]), "hooks.g2p.commit"),
        (g2p_values(commit=COMMIT.upper()), "hooks.g2p.commit"),
        (g2p_values(commit="main"), 'hooks.g2p.commit "main"'),
        (
            g2p_values(commit=COMMIT, repository=REPOSITORY.replace("https", "http")),
            "hooks.g2p.repository",
        ),
        (
            g2p_values(
                commit=COMMIT,
                repository="https://deploy@gerrit.example.org/g2p",
            ),
            "hooks.g2p.repository",
        ),
        (
            g2p_values(commit=COMMIT, repository="https://gerrit.example.org/g 2p"),
            "hooks.g2p.repository",
        ),
        (
            g2p_values(commit=COMMIT, repository=f"{REPOSITORY}?source=chart"),
            "hooks.g2p.repository",
        ),
        (
            g2p_values(commit=COMMIT, repository=f"{REPOSITORY}#source=chart"),
            "hooks.g2p.repository",
        ),
    ],
)
def test_invalid_override_fails(
    tmp_path: Path, values: dict[str, Any], message: str
) -> None:
    assert message in helm_fails(tmp_path, values)


@needs_helm
@pytest.mark.parametrize(
    ("g2p", "ports"),
    [
        ({"version": VERSION}, set()),
        ({"commit": COMMIT}, set()),
        ({"commit": COMMIT, "repository": "https://gerrit.example.org:443/g2p"}, set()),
        (
            {"version": VERSION, "repository": "https://gerrit.example.org:8443/g2p"},
            set(),
        ),
        pytest.param(
            {"commit": COMMIT, "repository": "https://gerrit.example.org:8443/g2p"},
            {8443},
            marks=pytest.mark.xfail(
                strict=True, reason="g2p repository egress not implemented yet"
            ),
        ),
    ],
)
def test_egress_reaches_the_repository(
    tmp_path: Path, g2p: dict[str, Any], ports: set[int]
) -> None:
    default = egress_ports(render(tmp_path, g2p_values()))
    assert egress_ports(render(tmp_path, g2p_values(**g2p))) == default | ports


@needs_helm
def test_helm_lint_with_an_override(tmp_path: Path) -> None:
    path = tmp_path / "values.yaml"
    path.write_text(json.dumps(g2p_values(version=VERSION)), encoding="utf-8")
    proc = subprocess.run(
        ["helm", "lint", str(CHART), *DEVELOPMENT_AUTH, *IMAGE_TAG, "-f", str(path)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


# Stands in for uv: records each call's arguments as one JSON line,
# makes the venv's python a link to python3 on PATH, installs the entry
# points not named in STUB_UV_SKIP, and fails "pip install" with
# STUB_UV_FAIL when set
STUB_UV = f"""#!{sys.executable}
import json, os, shutil, sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["STUB_UV_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
if args[0] == "venv":
    bin_dir = Path(args[-1]) / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "python").symlink_to(shutil.which("python3"))
elif args[:2] == ["pip", "install"]:
    if os.environ.get("STUB_UV_FAIL"):
        sys.exit(int(os.environ["STUB_UV_FAIL"]))
    bin_dir = Path(args[3]).parent
    skip = os.environ.get("STUB_UV_SKIP", "").split()
    for name in {list(ENTRY_POINTS)!r}:
        if name not in skip:
            (bin_dir / name).write_text("#!/bin/sh\\n", encoding="utf-8")
            (bin_dir / name).chmod(0o755)
elif args[:2] == ["pip", "freeze"]:
    print("gerrit-to-platform=={VERSION}")
"""
STUB_PYTHON = f"#!/bin/sh\necho {VERSION}\n"


@pytest.fixture
def stubs(tmp_path: Path) -> dict[str, str]:
    """``uv`` and ``python3`` stand-ins, and g2p-install's environment."""
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    for name, text in (("uv", STUB_UV), ("python3", STUB_PYTHON)):
        (bin_dir / name).write_text(text, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    venv = tmp_path / "gerrit-tools"
    venv.mkdir()
    base = {k: v for k, v in os.environ.items() if not k.startswith(("GERRIT_", "UV_"))}
    return {
        **base,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "STUB_UV_LOG": str(tmp_path / "uv.log"),
        "GERRIT_G2P_VENV": str(venv),
    }


def run_install(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run g2p-install.sh with *env*."""
    return subprocess.run(
        ["sh", str(G2P_INSTALL)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def uv_calls(env: dict[str, str]) -> list[list[str]]:
    """Return the arguments of each uv call the stub recorded."""
    log = Path(env["STUB_UV_LOG"])
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


@pytest.mark.xfail(strict=True, reason="g2p-install.sh not written yet")
@pytest.mark.parametrize(
    ("env", "requirement"),
    [
        ({"GERRIT_G2P_VERSION": VERSION}, f"gerrit-to-platform=={VERSION}"),
        (
            {"GERRIT_G2P_COMMIT": COMMIT, "GERRIT_G2P_REPOSITORY": REPOSITORY},
            f"gerrit-to-platform @ git+{REPOSITORY}@{COMMIT}",
        ),
        # A repository at the host root needs a path before @<commit>,
        # or the host reads as credentials and the SHA as the host
        (
            {
                "GERRIT_G2P_COMMIT": COMMIT,
                "GERRIT_G2P_REPOSITORY": "https://g.example.org",
            },
            f"gerrit-to-platform @ git+https://g.example.org/@{COMMIT}",
        ),
        (
            {
                "GERRIT_G2P_COMMIT": COMMIT,
                "GERRIT_G2P_REPOSITORY": "https://g.example.org:8443",
            },
            f"gerrit-to-platform @ git+https://g.example.org:8443/@{COMMIT}",
        ),
    ],
)
def test_install_passes_one_requirement(
    stubs: dict[str, str], env: dict[str, str], requirement: str
) -> None:
    venv = stubs["GERRIT_G2P_VENV"]
    # A venv left by an earlier run of the init container
    Path(venv, "bin").mkdir()
    Path(venv, "bin", "stale").write_text("", encoding="utf-8")
    proc = run_install({**stubs, **env})
    assert proc.returncode == 0, proc.stderr
    python = f"{venv}/bin/python"
    assert uv_calls(stubs) == [
        ["venv", "--python", "python3", venv],
        ["pip", "install", "--python", python, requirement],
        ["pip", "freeze", "--python", python],
    ]
    assert VERSION in proc.stdout
    assert f"gerrit-to-platform=={VERSION}" in proc.stdout
    if "GERRIT_G2P_COMMIT" in env:
        assert COMMIT in proc.stdout


@pytest.mark.xfail(strict=True, reason="g2p-install.sh not written yet")
def test_install_fails_on_a_missing_entry_point(stubs: dict[str, str]) -> None:
    env = {**stubs, "GERRIT_G2P_VERSION": VERSION, "STUB_UV_SKIP": "comment-added"}
    proc = run_install(env)
    assert proc.returncode != 0
    assert "comment-added" in proc.stderr


@pytest.mark.xfail(strict=True, reason="g2p-install.sh not written yet")
def test_install_fails_when_uv_fails(stubs: dict[str, str]) -> None:
    proc = run_install({**stubs, "GERRIT_G2P_VERSION": VERSION, "STUB_UV_FAIL": "3"})
    assert proc.returncode != 0
    assert [c[:2] for c in uv_calls(stubs)] == [
        ["venv", "--python"],
        ["pip", "install"],
    ]


@pytest.mark.xfail(strict=True, reason="g2p-install.sh not written yet")
@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({}, "set GERRIT_G2P_VERSION or GERRIT_G2P_COMMIT"),
        (
            {"GERRIT_G2P_VERSION": VERSION, "GERRIT_G2P_COMMIT": COMMIT},
            "set GERRIT_G2P_VERSION or GERRIT_G2P_COMMIT, not both",
        ),
        (
            {"GERRIT_G2P_COMMIT": COMMIT},
            "GERRIT_G2P_COMMIT needs GERRIT_G2P_REPOSITORY",
        ),
    ],
)
def test_install_refuses_an_unclear_request(
    stubs: dict[str, str], env: dict[str, str], message: str
) -> None:
    proc = run_install({**stubs, **env})
    assert proc.returncode != 0
    assert f"ERROR: {message}" in proc.stderr
    assert uv_calls(stubs) == []

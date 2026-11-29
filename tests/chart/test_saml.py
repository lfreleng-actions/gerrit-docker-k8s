# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Tests for the Gerrit chart's SAML single sign-on support.

Compares the ``gerrit.config`` the chart renders with ``auth.saml``
enabled, once per identity provider metadata source, with
``tests/chart/golden/saml-metadata-<source>.config``, and checks the
Secret, the mounts, the library, the NetworkPolicy egress and the
passwords ``render-config.sh`` writes to ``secure.config``. The default
render must carry none of it. With ``memberOfAttr`` set, the render
must match ``tests/chart/golden/saml-member-of-attr.config``. Other
``[saml]`` keys, such as ``useNameQualifier``, pass through from
``auth.saml``. No test needs a real keystore: the chart
never reads the keystore's contents.

After an intended change to the rendered output, regenerate the
goldens with ``UPDATE_GOLDEN=1 uv run pytest tests/chart`` and review
the diff.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from chart.test_render import (
    CHART,
    DEVELOPMENT_AUTH,
    GOLDEN,
    GOLDEN_HEADER,
    IMAGE_TAG,
    read_golden,
)
from chart.test_replication import (
    egress_ports,
    find,
    pod_spec,
    render,
    run_helm,
    site_init_env,
)
from chart.test_secure_config import SECRET_ENV, run_script

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="needs helm")

FILTER = "com.googlesource.gerrit.plugins.saml.SamlWebFilter"
MODULE = "com.googlesource.gerrit.plugins.saml.Module"
PASSWORD_ENV = ("GERRIT_SAML_KEYSTORE_PASSWORD", "GERRIT_SAML_PRIVATE_KEY_PASSWORD")
SECRET_KEYS = [
    "samlKeystore.jks",
    "keystore-password",
    "private-key-password",
    "idp-metadata.xml",
]
SAML_ATTRS: dict[str, Any] = {
    "userNameAttr": "uid",
    "displayNameAttr": "displayName",
    "emailAddressAttr": "mail",
    "firstNameAttr": None,
    "lastNameAttr": "",
}
SOURCES: dict[str, dict[str, Any]] = {
    "url": {"metadataUrl": "https://idp.example.org/app/sso/saml/metadata"},
    "secret": {"metadataFromSecret": True},
}


def saml_values(source: str, **extra: Any) -> dict[str, Any]:
    """Return values enabling SAML with the given metadata *source*.

    They turn off the development accounts these tests otherwise render
    with, which the chart refuses alongside SAML.
    """
    saml = {"enabled": True, **SAML_ATTRS, **SOURCES[source], **extra}
    return {"auth": {"allowDevelopmentAccounts": False, "saml": saml}}


def gerrit_config(docs: list[Any]) -> str:
    """Return the rendered ``gerrit.config``."""
    config = find(docs, "ConfigMap", "gerrit-config")
    assert config is not None
    text: str = config["data"]["gerrit.config"]
    return text


def container(docs: list[Any], name: str) -> dict[str, Any]:
    """Return the Gerrit pod's container or init container *name*."""
    spec = pod_spec(docs)
    found: list[dict[str, Any]] = [
        c for c in spec["containers"] + spec["initContainers"] if c["name"] == name
    ]
    assert len(found) == 1
    return found[0]


def saml_mounts(docs: list[Any]) -> list[dict[str, Any]]:
    """Return every SAML volume mount in the Gerrit pod."""
    spec = pod_spec(docs)
    return [
        m
        for c in spec["containers"] + spec["initContainers"]
        for m in c.get("volumeMounts", [])
        if m["name"] == "saml"
    ]


def test_disabled_renders_none_of_it(tmp_path: Path) -> None:
    docs = render(tmp_path)
    config = gerrit_config(docs)
    assert "[saml]" not in config
    assert "filterClass" not in config
    assert "type = DEVELOPMENT_BECOME_ANY_ACCOUNT" in config
    assert find(docs, "Secret", "gerrit-saml") is None
    assert all(v["name"] != "saml" for v in pod_spec(docs)["volumes"])
    assert saml_mounts(docs) == []
    assert "saml" not in site_init_env(docs)["GERRIT_LIBS"].split()
    env = [e["name"] for e in container(docs, "render-config")["env"]]
    assert not set(PASSWORD_ENV) & set(env)
    assert egress_ports(docs) == {53, 443}


@pytest.mark.parametrize("source", sorted(SOURCES))
def test_enabled_config_matches_golden(tmp_path: Path, source: str) -> None:
    config = gerrit_config(render(tmp_path, saml_values(source)))
    golden = GOLDEN / f"saml-metadata-{source}.config"
    if os.environ.get("UPDATE_GOLDEN"):
        golden.write_text(GOLDEN_HEADER + config, encoding="utf-8")
    assert config == read_golden(golden)


def test_member_of_attr_defaults_to_null() -> None:
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    saml = values["auth"]["saml"]
    assert "memberOfAttr" in saml
    assert saml["memberOfAttr"] is None


def test_member_of_attr_matches_golden(tmp_path: Path) -> None:
    values = saml_values("url", memberOfAttr="memberOf")
    config = gerrit_config(render(tmp_path, values))
    golden = GOLDEN / "saml-member-of-attr.config"
    if os.environ.get("UPDATE_GOLDEN"):
        golden.write_text(GOLDEN_HEADER + config, encoding="utf-8")
    assert config == read_golden(golden)
    path = tmp_path / "gerrit.config"
    path.write_text(config, encoding="utf-8")
    read = subprocess.run(
        ["git", "config", "-f", str(path), "saml.memberOfAttr"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert read.stdout == "memberOf\n"


@pytest.mark.parametrize("member_of", [None, ""])
@pytest.mark.parametrize("source", sorted(SOURCES))
def test_member_of_attr_unset_renders_no_key(
    tmp_path: Path, source: str, member_of: str | None
) -> None:
    config = gerrit_config(
        render(tmp_path, saml_values(source, memberOfAttr=member_of))
    )
    assert "[saml]" in config
    assert "memberofattr" not in config.lower()


@pytest.mark.parametrize(("value", "line"), [(False, "false"), (None, None)])
def test_use_name_qualifier_passes_through(
    tmp_path: Path, value: bool | None, line: str | None
) -> None:
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    assert values["auth"]["saml"]["useNameQualifier"] is None
    config = gerrit_config(render(tmp_path, saml_values("url", useNameQualifier=value)))
    path = tmp_path / "gerrit.config"
    path.write_text(config, encoding="utf-8")
    read = subprocess.run(
        ["git", "config", "-f", str(path), "--get-all", "saml.useNameQualifier"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert read.stdout.splitlines() == ([line] if line else [])
    assert ("usenamequalifier" in config.lower()) == (line is not None)


@pytest.mark.parametrize("source", sorted(SOURCES))
def test_enabled_installs_the_module(tmp_path: Path, source: str) -> None:
    config = gerrit_config(render(tmp_path, saml_values(source)))
    gerrit = config.split("[gerrit]\n", 1)[1].split("\n[", 1)[0]
    assert f"\tinstallModule = {MODULE}" in gerrit.splitlines()
    assert "httpdisplaynameheader" not in config.lower()


@pytest.mark.parametrize(
    "values",
    [
        {"auth": {"httpDisplaynameHeader": "X-Name"}},
        {"auth": {"httpdisplaynameheader": "X-Name"}},
        {"auth": {"httpDisplaynameHeader": ["X-Name"]}},
        {"auth": {"httpDisplaynameHeader": [""]}},
        {"auth": {"httpDisplaynameHeader": False}},
        {"gerrit": {"extraConfig": "[auth]\n\thttpDisplayNameHeader = X-Name\n"}},
        {"gerrit": {"extraConfig": "[auth] httpDisplaynameHeader = X-Name\n"}},
        {"gerrit": {"extraConfig": "[AUTH]\n  HTTPDISPLAYNAMEHEADER\n"}},
        {"gerrit": {"extraConfig": "[auth]\n\thttpDisplaynameHeader=X-Name # set\n"}},
        {"gerrit": {"extraConfig": '[auth "x"]\n[auth]\nhttpDisplaynameHeader =\n'}},
        {"gerrit": {"extraConfig": "[auth]\n\u2003httpDisplaynameHeader = X-Name\n"}},
        {"gerrit": {"extraConfig": "[auth]\u2003httpDisplaynameHeader\u2003= X\n"}},
        {"gerrit": {"extraConfig": "[auth]\n\rhttpDisplaynameHeader = X\n"}},
        {"gerrit": {"extraConfig": "[auth] a = b \\\nhttpDisplaynameHeader = X\n"}},
        {
            "gerrit": {
                "extraConfig": "[auth]\n\tlogoutUrl = a\\\\\nhttpDisplaynameHeader = X\n"
            }
        },
    ],
)
def test_display_name_header_is_refused(tmp_path: Path, values: dict[str, Any]) -> None:
    merged = saml_values("url")
    for key, value in values.items():
        merged.setdefault(key, {}).update(value)
    path = tmp_path / "values.yaml"
    path.write_text(yaml.safe_dump(merged), encoding="utf-8")
    proc = run_helm("-f", str(path))
    assert proc.returncode != 0
    assert "httpDisplaynameHeader is not compatible with SAML" in proc.stderr


@pytest.mark.parametrize("header", [None, "", []])
def test_empty_display_name_header_renders(tmp_path: Path, header: Any) -> None:
    values = saml_values("url")
    values["auth"]["httpDisplaynameHeader"] = header
    config = gerrit_config(render(tmp_path, values))
    assert f"\tfilterClass = {FILTER}\n" in config
    assert "httpdisplaynameheader" not in config.lower()


@pytest.mark.parametrize(
    "extra",
    [
        "# [auth] httpDisplaynameHeader = X-Name\n",
        '[plugin "x"]\n\tnote = "a] httpDisplaynameHeader = X-Name"\n',
        '[plugin "x"]\n\tnote = a ; [auth] httpDisplaynameHeader = X\n',
        '[auth "example"]\n\thttpDisplaynameHeader = X-Name\n',
        "[auth.example]\n\thttpDisplaynameHeader = X-Name\n",
        "[sendemail]\n\thttpDisplaynameHeader = X-Name\n",
        "httpDisplaynameHeader = X-Name\n",
    ],
)
def test_inactive_display_name_header_renders(tmp_path: Path, extra: str) -> None:
    values = saml_values("url")
    values["gerrit"] = {"extraConfig": extra}
    config = gerrit_config(render(tmp_path, values))
    assert f"\tfilterClass = {FILTER}\n" in config
    assert extra.rstrip("\n") in config


def test_display_name_header_is_kept_without_saml(tmp_path: Path) -> None:
    values = {"auth": {"httpDisplaynameHeader": "X-Name"}}
    assert "\thttpDisplaynameHeader = X-Name\n" in gerrit_config(
        render(tmp_path, values)
    )


def test_max_auth_lifetime_attr_is_not_a_key() -> None:
    files = [p for d in (CHART, GOLDEN) for p in d.rglob("*") if p.is_file()]
    assert files
    named = [p for p in files if b"maxAuthLifetimeAttr" in p.read_bytes()]
    assert named == []


def test_enabled_overrides_auth_type(tmp_path: Path) -> None:
    values = saml_values("url")
    values["auth"]["type"] = "LDAP"
    config = gerrit_config(render(tmp_path, values))
    assert "\ttype = HTTP\n" in config
    assert "LDAP" not in config
    assert f"\tfilterClass = {FILTER}\n" in config


def test_entity_id_may_be_set(tmp_path: Path) -> None:
    values = saml_values("url", serviceProviderEntityId="urn:example:gerrit")
    path = tmp_path / "gerrit.config"
    path.write_text(gerrit_config(render(tmp_path, values)), encoding="utf-8")
    read = subprocess.run(
        ["git", "config", "-f", str(path), "saml.serviceProviderEntityId"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert read.stdout == "urn:example:gerrit\n"


@pytest.mark.parametrize(
    ("source", "files"),
    [
        ("url", {"samlKeystore.jks": "samlKeystore.jks"}),
        (
            "secret",
            {
                "samlKeystore.jks": "samlKeystore.jks",
                "saml-idp-metadata.xml": "idp-metadata.xml",
            },
        ),
    ],
)
def test_secret_is_mounted_read_only_into_etc(
    tmp_path: Path, source: str, files: dict[str, str]
) -> None:
    docs = render(tmp_path, saml_values(source))
    gerrit = container(docs, "gerrit")
    mounts = [m for m in gerrit["volumeMounts"] if m["name"] == "saml"]
    assert mounts == [
        {
            "name": "saml",
            "mountPath": f"/var/gerrit/etc/{name}",
            "subPath": key,
            "readOnly": True,
        }
        for name, key in files.items()
    ]
    # site-import reads only the keystore, to compare it with an import's
    importer = container(docs, "site-import")
    assert [m for m in importer["volumeMounts"] if m["name"] == "saml"] == [
        {
            "name": "saml",
            "mountPath": "/saml/samlKeystore.jks",
            "subPath": "samlKeystore.jks",
            "readOnly": True,
        }
    ]
    assert len(saml_mounts(docs)) == len(mounts) + 1
    volume = [v for v in pod_spec(docs)["volumes"] if v["name"] == "saml"]
    assert volume == [
        {"name": "saml", "secret": {"secretName": "gerrit-saml", "defaultMode": 0o400}}
    ]


def test_chart_creates_an_empty_secret(tmp_path: Path) -> None:
    secret = find(render(tmp_path, saml_values("url")), "Secret", "gerrit-saml")
    assert secret is not None
    assert secret["data"] == dict.fromkeys(SECRET_KEYS, "")
    annotations = secret["metadata"]["annotations"]
    assert annotations["helm.sh/resource-policy"] == "keep"


def test_existing_secret_is_used(tmp_path: Path) -> None:
    docs = render(tmp_path, saml_values("secret", existingSecret="sso"))
    assert find(docs, "Secret", "gerrit-saml") is None
    volume = [v for v in pod_spec(docs)["volumes"] if v["name"] == "saml"]
    assert volume[0]["secret"]["secretName"] == "sso"
    env = container(docs, "render-config")["env"]
    refs = {
        e["name"]: e["valueFrom"]["secretKeyRef"]
        for e in env
        if e["name"] in PASSWORD_ENV
    }
    assert refs == {
        "GERRIT_SAML_KEYSTORE_PASSWORD": {"name": "sso", "key": "keystore-password"},
        "GERRIT_SAML_PRIVATE_KEY_PASSWORD": {
            "name": "sso",
            "key": "private-key-password",
        },
    }


def test_enabled_adds_the_library_once(tmp_path: Path) -> None:
    values: dict[str, Any] = {
        **saml_values("url"),
        "pluginCatalogue": {"libs": ["saml", "x"]},
    }
    listed = site_init_env(render(tmp_path, values))["GERRIT_LIBS"].split()
    assert sorted(listed) == ["saml", "x"]
    alone = site_init_env(render(tmp_path, saml_values("url")))["GERRIT_LIBS"]
    assert alone.split() == ["saml"]


@pytest.mark.parametrize(
    ("url", "ports"),
    [
        ("https://idp.example.org/metadata", set()),
        ("https://idp.example.org:8443/metadata", {8443}),
        ("http://idp.example.org/metadata", {80}),
        ("https://idp.example.org?metadata=1", set()),
        ("http://idp.example.org#metadata", {80}),
        ("https://idp.example.org:8443?metadata=1", {8443}),
        ("http://idp.example.org:8080#metadata", {8080}),
    ],
)
def test_egress_reaches_the_metadata_url(
    tmp_path: Path, url: str, ports: set[int]
) -> None:
    docs = render(tmp_path, saml_values("url", metadataUrl=url))
    assert egress_ports(docs) == {53, 443} | ports


def test_metadata_from_secret_needs_no_egress(tmp_path: Path) -> None:
    assert egress_ports(render(tmp_path, saml_values("secret"))) == {53, 443}


@pytest.mark.parametrize(
    ("saml", "message"),
    [
        ({}, "set metadataUrl or metadataFromSecret"),
        (
            {"metadataUrl": "https://idp.example.org/m", "metadataFromSecret": True},
            "not both",
        ),
        ({"metadataUrl": "idp.example.org/m"}, "must be an http"),
    ],
)
def test_invalid_metadata_fails(
    tmp_path: Path, saml: dict[str, Any], message: str
) -> None:
    path = tmp_path / "values.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "auth": {
                    "allowDevelopmentAccounts": False,
                    "saml": {"enabled": True, **saml},
                }
            }
        ),
        encoding="utf-8",
    )
    proc = run_helm("-f", str(path))
    assert proc.returncode != 0
    assert message in proc.stderr


@pytest.mark.parametrize("source", sorted(SOURCES))
def test_helm_lint(tmp_path: Path, source: str) -> None:
    path = tmp_path / "values.yaml"
    path.write_text(yaml.safe_dump(saml_values(source)), encoding="utf-8")
    proc = subprocess.run(
        ["helm", "lint", str(CHART), *DEVELOPMENT_AUTH, *IMAGE_TAG, "-f", str(path)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.fixture
def site(tmp_path: Path) -> Path:
    """A scratch site directory with an etc/ directory."""
    (tmp_path / "etc").mkdir()
    return tmp_path


def test_passwords_land_in_private_secure_config(site: Path) -> None:
    env = {
        **SECRET_ENV,
        "GERRIT_SAML_KEYSTORE_PASSWORD": "fixed keystore pass; with # marks",
        "GERRIT_SAML_PRIVATE_KEY_PASSWORD": "fixed-private-key-pass",
    }
    proc = run_script(site, env)
    assert proc.returncode == 0, proc.stderr
    secure = site / "etc" / "secure.config"
    assert stat.S_IMODE(secure.stat().st_mode) == 0o600
    read = subprocess.run(
        ["git", "config", "-f", str(secure), "--get-regexp", r"^saml\."],
        capture_output=True,
        text=True,
        check=True,
    )
    assert read.stdout.splitlines() == [
        "saml.keystorepassword fixed keystore pass; with # marks",
        "saml.privatekeypassword fixed-private-key-pass",
    ]


def test_empty_passwords_are_left_out(site: Path) -> None:
    env = dict.fromkeys(PASSWORD_ENV, "")
    proc = run_script(site, {**SECRET_ENV, **env})
    assert proc.returncode == 0, proc.stderr
    secure = (site / "etc" / "secure.config").read_text(encoding="utf-8")
    assert "[saml]" not in secure


PROFILES: dict[str, dict[str, Any]] = {
    # Its own Secret, a metadata URL on another port, and a key removed
    "lfx": {
        "metadataUrl": "https://idp-b.example.org:8443/metadata",
        "serviceProviderEntityId": "SAML2Client",
        "memberOfAttr": "Groups",
        "userNameAttr": None,
        "existingSecret": "lfx-saml",
    },
    # The default profile's Secret, with the metadata from it
    "fallback": {"metadataFromSecret": True, "displayNameAttr": "cn"},
}


def profile_values(**profiles: dict[str, Any]) -> dict[str, Any]:
    """Return SAML values from a metadata URL with the given profiles."""
    values = saml_values("url", memberOfAttr="memberOf")
    values["auth"]["saml"]["profiles"] = profiles or PROFILES
    return values


@pytest.mark.xfail(strict=True, reason="SAML profiles not yet implemented")
def test_profiles_leave_the_default_profile_unchanged(tmp_path: Path) -> None:
    without = render(tmp_path, saml_values("url", memberOfAttr="memberOf"))
    docs = render(tmp_path, profile_values())
    assert gerrit_config(docs) == gerrit_config(without)


@pytest.mark.xfail(strict=True, reason="SAML profiles not yet implemented")
@pytest.mark.parametrize("name", sorted(PROFILES))
def test_profile_section_matches_golden(tmp_path: Path, name: str) -> None:
    config = find(render(tmp_path, profile_values()), "ConfigMap", "gerrit-config")
    assert config is not None
    profiles = sorted(k for k in config["data"] if k.startswith("saml-profile-"))
    assert profiles == [f"saml-profile-{n}.config" for n in sorted(PROFILES)]
    text: str = config["data"][f"saml-profile-{name}.config"]
    golden = GOLDEN / f"saml-profile-{name}.config"
    if os.environ.get("UPDATE_GOLDEN"):
        golden.write_text(GOLDEN_HEADER + text, encoding="utf-8")
    assert text == read_golden(golden)


@pytest.mark.xfail(strict=True, reason="SAML profiles not yet implemented")
@pytest.mark.parametrize(
    ("default", "profile", "expected"),
    [
        (None, {"serviceProviderEntityId": None}, None),
        ("urn:example:a", {"serviceProviderEntityId": None}, None),
        ("urn:example:a", {}, "urn:example:a"),
        (None, {}, "https://gerrit.example.org/r/"),
    ],
)
def test_profile_null_entity_id_is_left_out(
    tmp_path: Path, default: str | None, profile: dict[str, Any], expected: str | None
) -> None:
    values = profile_values(lfx={"memberOfAttr": "Groups", **profile})
    if default:
        values["auth"]["saml"]["serviceProviderEntityId"] = default
    config = find(render(tmp_path, values), "ConfigMap", "gerrit-config")
    assert config is not None
    path = tmp_path / "saml-profile-lfx.config"
    path.write_text(config["data"]["saml-profile-lfx.config"], encoding="utf-8")
    read = subprocess.run(
        ["git", "config", "-f", str(path), "saml.serviceProviderEntityId"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert read.stdout == ("" if expected is None else f"{expected}\n")


@pytest.mark.xfail(strict=True, reason="SAML profiles not yet implemented")
def test_profile_secrets_are_mounted_and_passed(tmp_path: Path) -> None:
    docs = render(tmp_path, profile_values())
    gerrit = container(docs, "gerrit")
    mounts = [m for m in gerrit["volumeMounts"] if m["name"].startswith("saml")]
    assert mounts == [
        {
            "name": "saml",
            "mountPath": "/var/gerrit/etc/samlKeystore.jks",
            "subPath": "samlKeystore.jks",
            "readOnly": True,
        },
        {
            "name": "saml",
            "mountPath": "/var/gerrit/etc/saml-idp-metadata-fallback.xml",
            "subPath": "idp-metadata.xml",
            "readOnly": True,
        },
    ]
    # site-init copies the chosen profile's keystore into the site, so a
    # backup carries it, and site-import compares an archive's with it
    for name, path in (
        ("site-init", "/saml-keystores"),
        ("site-import", "/saml"),
    ):
        mounts = [
            m for m in container(docs, name)["volumeMounts"] if m["name"] == "saml-lfx"
        ]
        assert mounts == [
            {
                "name": "saml-lfx",
                "mountPath": f"{path}/samlKeystore-lfx.jks",
                "subPath": "samlKeystore.jks",
                "readOnly": True,
            }
        ]
    site_init = container(docs, "site-init")["env"]
    assert {"name": "GERRIT_SAML_KEYSTORES", "value": "/saml-keystores"} in site_init
    volumes = [v for v in pod_spec(docs)["volumes"] if v["name"].startswith("saml")]
    assert volumes == [
        {"name": "saml", "secret": {"secretName": "gerrit-saml", "defaultMode": 0o400}},
        {
            "name": "saml-lfx",
            "secret": {"secretName": "lfx-saml", "defaultMode": 0o400},
        },
    ]
    refs = {
        e["name"]: e["valueFrom"]["secretKeyRef"]
        for e in container(docs, "render-config")["env"]
        if e["name"].startswith("GERRIT_SAML_")
    }
    assert refs == {
        "GERRIT_SAML_KEYSTORE_PASSWORD": {
            "name": "gerrit-saml",
            "key": "keystore-password",
        },
        "GERRIT_SAML_PRIVATE_KEY_PASSWORD": {
            "name": "gerrit-saml",
            "key": "private-key-password",
        },
        "GERRIT_SAML_KEYSTORE_PASSWORD_LFX": {
            "name": "lfx-saml",
            "key": "keystore-password",
        },
        "GERRIT_SAML_PRIVATE_KEY_PASSWORD_LFX": {
            "name": "lfx-saml",
            "key": "private-key-password",
        },
    }


@pytest.mark.parametrize(
    ("profiles", "overrides", "mounted"),
    [
        pytest.param(
            True,
            True,
            True,
            marks=pytest.mark.xfail(
                strict=True, reason="SAML profiles not yet implemented"
            ),
        ),
        (True, False, False),
        (False, True, False),
    ],
)
def test_site_import_reads_the_profile_site_init_chooses(
    tmp_path: Path, profiles: bool, overrides: bool, mounted: bool
) -> None:
    # site-import refuses an archive exported with another profile than
    # the one chart.saml.profile selects for the next start
    values = profile_values() if profiles else saml_values("url")
    values["runtimeOverrides"] = {"enabled": overrides}
    importer = container(render(tmp_path, values), "site-import")
    env = {"name": "SITE_IMPORT_RUNTIME_OVERRIDES", "value": "/runtime-overrides"}
    mount = {
        "name": "runtime-overrides",
        "mountPath": "/runtime-overrides",
        "readOnly": True,
    }
    assert (env in importer["env"]) is mounted
    assert (mount in importer["volumeMounts"]) is mounted


@pytest.mark.xfail(strict=True, reason="SAML profiles not yet implemented")
@pytest.mark.parametrize("secret", ["1234", "true", "null"])
def test_profile_secret_name_stays_a_string(tmp_path: Path, secret: str) -> None:
    docs = render(tmp_path, profile_values(lfx={"existingSecret": secret}))
    volumes = [
        v["secret"]["secretName"]
        for v in pod_spec(docs)["volumes"]
        if v["name"] == "saml-lfx"
    ]
    refs = [
        e["valueFrom"]["secretKeyRef"]["name"]
        for e in container(docs, "render-config")["env"]
        if e["name"].endswith("_PASSWORD_LFX")
    ]
    assert volumes == [secret]
    assert refs == [secret, secret]


@pytest.mark.xfail(strict=True, reason="SAML profiles not yet implemented")
def test_egress_reaches_every_profile_metadata_url(tmp_path: Path) -> None:
    values = profile_values(
        **PROFILES, other={"metadataUrl": "http://idp-c.example.org/metadata"}
    )
    assert egress_ports(render(tmp_path, values)) == {53, 443, 80, 8443}


@pytest.mark.xfail(strict=True, reason="SAML profiles not yet implemented")
@pytest.mark.parametrize(
    ("profiles", "message"),
    [
        (
            {
                "lfx": {
                    "metadataUrl": "https://idp.example.org/m",
                    "metadataFromSecret": True,
                }
            },
            "auth.saml.profiles.lfx: set metadataUrl or metadataFromSecret, not both",
        ),
        (
            {"lfx": {"metadataUrl": "idp.example.org/m"}},
            "auth.saml.profiles.lfx.metadataUrl must be an http",
        ),
        ({"LFX": {}}, 'the name "LFX" must be lower-case'),
        ({"lfx_b": {}}, 'the name "lfx_b" must be lower-case'),
        ({"-lfx": {}}, 'the name "-lfx" must be lower-case'),
        ({"default": {}}, '"default" names the keys of auth.saml itself'),
        ({"lfx": {"enabled": False}}, "auth.saml.profiles.lfx cannot set enabled"),
        ({"lfx": "https://idp.example.org/m"}, "auth.saml.profiles.lfx must be a map"),
        ({"lfx": False}, "auth.saml.profiles.lfx must be a map"),
        ({"lfx": 0}, "auth.saml.profiles.lfx must be a map"),
        ({"lfx": ""}, "auth.saml.profiles.lfx must be a map"),
        ({"lfx": []}, "auth.saml.profiles.lfx must be a map"),
    ],
)
def test_invalid_profile_fails(
    tmp_path: Path, profiles: dict[str, Any], message: str
) -> None:
    path = tmp_path / "values.yaml"
    path.write_text(yaml.safe_dump(profile_values(**profiles)), encoding="utf-8")
    proc = run_helm("-f", str(path))
    assert proc.returncode != 0
    assert message in proc.stderr


@pytest.mark.parametrize(
    ("profile", "env", "expected"),
    [
        # A profile with its own Secret writes that Secret's passwords
        pytest.param(
            "lfx",
            {
                "GERRIT_SAML_KEYSTORE_PASSWORD_LFX": "lfx-keystore-pass",
                "GERRIT_SAML_PRIVATE_KEY_PASSWORD_LFX": "lfx-private-pass",
            },
            ["lfx-keystore-pass", "lfx-private-pass"],
            marks=pytest.mark.xfail(
                strict=True, reason="SAML profiles not yet implemented"
            ),
        ),
        # One sharing the default profile's Secret keeps its passwords
        ("fallback", {}, ["default-keystore-pass", "default-private-pass"]),
        (None, {}, ["default-keystore-pass", "default-private-pass"]),
    ],
)
def test_profile_passwords_land_in_secure_config(
    site: Path, profile: str | None, env: dict[str, str], expected: list[str]
) -> None:
    if profile:
        (site / ".chart").mkdir()
        (site / ".chart" / "saml-profile").write_text(f"{profile}\n", encoding="utf-8")
    proc = run_script(
        site,
        {
            **SECRET_ENV,
            "GERRIT_SAML_KEYSTORE_PASSWORD": "default-keystore-pass",
            "GERRIT_SAML_PRIVATE_KEY_PASSWORD": "default-private-pass",
            **env,
        },
    )
    assert proc.returncode == 0, proc.stderr
    secure = site / "etc" / "secure.config"
    read = subprocess.run(
        ["git", "config", "-f", str(secure), "--get-regexp", r"^saml\."],
        capture_output=True,
        text=True,
        check=True,
    )
    assert [line.split(" ", 1)[1] for line in read.stdout.splitlines()] == expected
    assert not any(value in proc.stdout + proc.stderr for value in expected)


@pytest.mark.xfail(strict=True, reason="SAML profiles not yet implemented")
def test_profile_passwords_keep_trailing_newlines(site: Path) -> None:
    (site / ".chart").mkdir()
    (site / ".chart" / "saml-profile").write_text("lfx\n", encoding="utf-8")
    env = {
        "GERRIT_SAML_KEYSTORE_PASSWORD_LFX": "lfx-keystore-pass\n\n",
        "GERRIT_SAML_PRIVATE_KEY_PASSWORD_LFX": "lfx-private-pass\n",
    }
    proc = run_script(site, {**SECRET_ENV, **env})
    assert proc.returncode == 0, proc.stderr
    secure = site / "etc" / "secure.config"
    read = subprocess.run(
        ["git", "config", "-f", str(secure), "--null", "--get-regexp", r"^saml\."],
        capture_output=True,
        text=True,
        check=True,
    )
    assert read.stdout.split("\0")[:-1] == [
        "saml.keystorepassword\nlfx-keystore-pass\n\n",
        "saml.privatekeypassword\nlfx-private-pass\n",
    ]

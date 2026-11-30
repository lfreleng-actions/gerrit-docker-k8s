# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Keep ``gerrit-site-export.py`` from mixing two starts of a chart site.

At every start the chart's site-init, which takes no lock, installs
``etc/gerrit.config``, chooses the SAML profile, rewriting
``.chart/saml-profile`` and the profile's keystore copy, and holds
``.chart/config-pending`` from the first step until the last. A live
export copies the configuration and keystore, then reads the record
for the manifest's ``saml_profile``: a start between the two, or one
that stopped part way, would pair one profile's identity with the
other's name, and a restore would then refuse the archive or compare
it with the wrong keystore Secret.

``snapshot`` refuses a site holding ``.chart/config-pending`` and
records each of FILES' content, inode and change time before the copy.
``saml_profile`` refuses when any of them changed since, and returns
the profile the record names, from the same reading: none when the
record is missing, empty, a link or in a linked ``.chart``, which the
export leaves out and its link checks pass over, so a record from
outside the site never reaches the manifest. A site without ``.chart``,
which the chart never started, passes unread, so editing its
``etc/gerrit.config`` during a long seed export fails nothing.

Failures raise StartError, an OSError the export tool reports like its
other failures. The tool loads this module, from its own directory, in
every mode. Standard library only, Python 3.8 or newer.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import List, Optional, Tuple

PENDING = ".chart/config-pending"
RECORD = ".chart/saml-profile"
FILES = (PENDING, RECORD, "etc/gerrit.config")
AGAIN = "export again once Gerrit has started"

Reading = List[Optional[Tuple[bytes, int, int]]]


class StartError(OSError):
    """A start of the site overlapped the export, or did not finish."""


def read(site: str) -> Reading:
    """Each of FILES' content, inode and change time; None for one that
    is missing, not a regular file, or reached through a link, and for
    all of them on a site without ``.chart``, which no start rewrites.
    """
    found: Reading = []
    for name in FILES if os.path.lexists(Path(site, ".chart")) else ():
        path = Path(site, name)
        try:
            info = path.lstat()
            linked = path.is_symlink() or path.parent.is_symlink()
            found.append(
                None
                if linked or not path.is_file()
                else (path.read_bytes(), info.st_ino, info.st_ctime_ns)
            )
        except FileNotFoundError:  # Missing, or removed by a start meanwhile
            found.append(None)
    return found or [None] * len(FILES)


def snapshot(site: str) -> Reading:
    """FILES as they stand before the copy; refuse an unfinished start."""
    found = read(site)
    if found[0] is not None:
        raise StartError(
            f"{Path(site, PENDING)} records a Gerrit start that has not finished"
            f" choosing the SAML profile; {AGAIN}"
        )
    return found


def saml_profile(site: str, before: Reading) -> str | None:
    """The profile the record names, if FILES are as they were before."""
    found = read(site)
    if found != before:
        names = ", ".join(str(Path(site, name)) for name in FILES)
        raise StartError(
            f"Gerrit started during the export, rewriting {names}, so the copy"
            f" may mix two SAML profiles; {AGAIN}"
        )
    record = found[1]
    return record[0].decode("latin-1").strip() or None if record else None

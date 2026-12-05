# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Fuzz site import's per-member archive checks.

The contracts, from ``K8S/charts/gerrit/files/scripts/site_import_unpack.py``:

* ``member_problem(member, name, dest)``: "Why a member may not be
  unpacked, or "" when it may." Through ``stays_in``, a member must
  stay in its top, ``site`` or ``git``, "through the links unpacked so
  far" and "must also miss SKIPPED"; a symlink may not lie "on the path
  of a skipped one", point at "an absolute path", or resolve "outside
  top/ or into a skipped path"; a hard link may not point "outside
  top/ or into a skipped path".
* ``credential_link(member, name)``: "Why a link in a CREDENTIALS path
  is refused, or "" if it is not." In the gerrit-to-platform directory
  only "site-init's G2P_REPLICATION_LINK" passes; in .ssh/, "a symlink
  below its top whose target is relative and holds no "..", and a hard
  link to a member of .ssh/ named without ".."". In LFS_SECURE "any
  link there is refused, as is any other link."

``unpack()`` pipes the archive through ``zstd``, so the harness runs
its loop's steps on an uncompressed tar instead: the same name
normalisation and preconditions, the same checks, and tarfile's own
streaming extraction with the ``data`` filter, so later members meet
the links earlier ones made. After every check that lets a member
through, an independent resolver, which follows each link with
``os.readlink`` and does not share ``os.path.realpath`` with the code,
must find it inside ``dest/<top>`` and outside every skipped path.

Input layout: members separated by newlines, at most MAX_MEMBERS of
them. A member's first character picks its type (``f`` file, ``d``
directory, ``s`` symlink, ``h`` hard link; any other by its code point
modulo 4); its name runs to the first NUL and its link name after it.
The text is decoded the way tarfile decodes member names, UTF-8 with
``surrogateescape``.

Run from the repository root, with Atheris installed:
``python tests/fuzz/fuzz_site_import_unpack.py [libFuzzer options] [dir|file ...]``.
"""

from __future__ import annotations

import io
import os
import sys
import tarfile
import tempfile
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[2] / "K8S/charts/gerrit/files/scripts"
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from site_import_unpack import credential_link, member_problem, skipped  # noqa: E402

MAX_MEMBERS = 24
# The same Linux limit as os.path.realpath and the kernel use
MAX_LINK_HOPS = 40
TYPES = (tarfile.REGTYPE, tarfile.DIRTYPE, tarfile.SYMTYPE, tarfile.LNKTYPE)
TYPE_CODES = "fdsh"
LFS_SECURE = ("site", "etc", "lfs.secure.config")
G2P_DIR = ("site", ".config", "gerrit_to_platform")
SSH_DIR = ("site", ".ssh")
G2P_LINK = (
    "site/.config/gerrit_to_platform/replication.config",
    "/var/gerrit/etc/replication.config",
)
SKIPPED_PATHS = (
    ("site", ".chart"),
    ("site", "index"),
    ("site", "cache"),
    ("site", "lost+found"),
    ("site", "bin"),
    ("site", "plugins"),
    ("site", "lib"),
    SSH_DIR,
    G2P_DIR,
    LFS_SECURE,
)


class ContractBroken(AssertionError):
    """An input for which the code under test broke its contract."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ContractBroken(message)


def _parts(path: str) -> list[str]:
    return [p for p in path.split("/") if p not in ("", ".")]


def resolve(path: str) -> list[str] | None:
    """The components of absolute path with every link followed.

    A component that does not exist is kept and a later ".." drops it,
    as realpath does outside strict mode. None for a link loop, where
    the kernel fails the lookup and nothing can be written.
    """
    pending = path.split("/")[::-1]
    current: list[str] = []
    hops = 0
    while pending:
        part = pending.pop()
        if part in ("", "."):
            continue
        if part == "..":
            if current:
                current.pop()
            continue
        try:
            target = os.readlink("/" + "/".join([*current, part]))
        except OSError:
            current.append(part)
            continue
        hops += 1
        if hops > MAX_LINK_HOPS:
            return None
        if target.startswith("/"):
            current = []
        pending.extend(target.split("/")[::-1])
    return current


def _within(prefix: tuple[str, ...], rel: list[str]) -> bool:
    return tuple(rel[: len(prefix)]) == prefix


def contained(root: list[str], top: str, path: list[str] | None) -> bool:
    """Whether path lies under root/top and outside every skipped path."""
    if path is None:
        return True
    if path[: len(root)] != root or len(path) <= len(root):
        return False
    rel = path[len(root) :]
    return rel[0] == top and not any(_within(s, rel) for s in SKIPPED_PATHS)


def check_member(
    root: list[str], dest: Path, member: tarfile.TarInfo, name: str, reason: str
) -> None:
    """A member member_problem let through (reason "") is safe to place."""
    if reason:
        return
    top = name.split("/")[0]
    parent = resolve(str(dest / os.path.dirname(name)))
    place = None if parent is None else [*parent, os.path.basename(name)]
    if parent is None or place is None:
        # A link loop on the way: the kernel refuses to place anything
        return
    _require(contained(root, top, place), f"{name} placed outside {top}/")
    # A link already at the name leads a file or directory on through it
    full = resolve("/" + "/".join(place))
    _require(contained(root, top, full), f"{name} resolves outside {top}/")
    if member.issym():
        _require(not member.linkname.startswith("/"), "absolute symlink")
        rel = place[len(root) :]
        on_path = any(
            len(s) > len(rel) and _within(tuple(rel), list(s)) for s in SKIPPED_PATHS
        )
        _require(not on_path, f"{name} is a symlink on a skipped path's way")
        target = resolve("/" + "/".join(parent) + "/" + member.linkname)
        _require(contained(root, top, target), f"{name} links outside {top}/")
    if member.islnk():
        # tarfile links to dest joined with the normalised link name
        linkname = os.path.normpath(member.linkname)
        _require(not linkname.startswith("/"), "absolute hard link")
        target = resolve(str(dest / linkname))
        _require(contained(root, top, target), f"{name} hard links outside {top}/")


def expected_credential_verdict(member: tarfile.TarInfo, name: str) -> bool:
    """Whether credential_link must let a member in a skipped path pass."""
    parts = tuple(_parts(name))
    if not (member.issym() or member.islnk()):
        return True
    target = member.linkname
    plain = target != "" and ".." not in target.split("/")
    if _within(LFS_SECURE, list(parts)):
        return False
    if _within(G2P_DIR, list(parts)):
        return member.issym() and (name, target) == G2P_LINK
    if not _within(SSH_DIR, list(parts)):
        return True
    if member.islnk():
        return plain and not target.startswith("/") and _within(SSH_DIR, _parts(target))
    return plain and parts != SSH_DIR and not target.startswith("/")


def check_credential_link(member: tarfile.TarInfo, name: str, reason: str) -> None:
    expected = expected_credential_verdict(member, name)
    _require(type(reason) is str, "reason is not a str")
    _require((reason == "") == expected, f"credential_link verdict for {name}")


def members(data: bytes) -> list[tarfile.TarInfo]:
    found = []
    text = data.decode("utf-8", "surrogateescape")
    for line in text.split("\n")[:MAX_MEMBERS]:
        if not line:
            continue
        code, rest = line[0], line[1:]
        name, _, linkname = rest.partition("\x00")
        index = TYPE_CODES.find(code)
        member = tarfile.TarInfo(name)
        member.type = TYPES[index if index >= 0 else ord(code) % len(TYPES)]
        member.linkname = linkname.replace("\x00", "")
        found.append(member)
    return found


def _tar(found: list[tarfile.TarInfo]) -> io.BytesIO:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for member in found:
            tar.addfile(member, io.BytesIO(b"") if member.isreg() else None)
    buffer.seek(0)
    return buffer


def check(data: bytes) -> None:
    """Unpack one input member by member; raise ContractBroken on a breach."""
    found = members(data)
    if not found:
        return
    try:
        buffer = _tar(found)
    except (ValueError, tarfile.TarError):
        # A name tarfile cannot write never reaches site import
        return
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "unpack"
        dest.mkdir()
        root = resolve(str(dest))
        assert root is not None
        try:
            with tarfile.open(fileobj=buffer, mode="r|") as tar:
                for member in tar:
                    if not _unpack_one(tar, member, root, dest):
                        return
        finally:
            remove_tree(str(dest))


def remove_tree(top: str) -> None:
    """Delete top without recursion, which a deep tree would exhaust.

    Python 3.11's shutil.rmtree recurses once per level, so the
    TemporaryDirectory cleanup alone fails on a tree the checks let
    through. Links are unlinked, never followed.
    """
    stack = [top]
    while stack:
        path = stack[-1]
        os.chmod(path, 0o700)
        below = []
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    below.append(entry.path)
                else:
                    os.unlink(entry.path)
        if below:
            stack.extend(below)
        else:
            os.rmdir(path)
            stack.pop()


def _unpack_one(
    tar: tarfile.TarFile, member: tarfile.TarInfo, root: list[str], dest: Path
) -> bool:
    """unpack()'s loop body for one member; False where it stops."""
    name = os.path.normpath(member.name)
    parts = Path(name).parts
    if not parts or parts[0] not in ("site", "git") or ".." in parts:
        return False
    if skipped(name):
        reason = credential_link(member, name)
        check_credential_link(member, name, reason)
        return reason == ""
    if name.endswith(".lock") and not member.isdir() and parts[:2] == ("site", "etc"):
        return True
    reason = member_problem(member, name, dest)
    check_member(root, dest, member, name, reason)
    if reason:
        return False
    member.name = name
    try:
        tar.extract(member, dest, filter="data")
    except (OSError, tarfile.TarError, RecursionError, KeyError):
        # Past the checks under test, unpack() stops here; a KeyError, a
        # hard link to a member the archive lacks, escapes it unwrapped
        return False
    return True


SEEDS: list[bytes] = [
    b"dsite\ndsite/etc\nfsite/etc/gerrit.config\nssite/etc/a\x00gerrit.config\n"
    b"hsite/h\x00site/etc/gerrit.config\ndgit\nfgit/All-Projects.git/HEAD",
    b"ssite/a\x00x/..\nssite/x\x00.\nfsite/a/git/f",
    b"ssite/a\x00x/../git/f\nssite/x\x00.\nfsite/a",
    b"ssite/a\x00x/index\nssite/x\x00.\nfsite/a\ndsite/a\nssite/a\x00y",
    b"ssite/.ssh/id\x00keys/id\nssite/.ssh/k\x00../keys\nhsite/.ssh/h\x00site/.ssh/id",
    b"ssite/.ssh\x00keys\nhsite/.ssh/x\x00/site/.ssh/id",
    b"ssite/.config/gerrit_to_platform/replication.config\x00"
    b"/var/gerrit/etc/replication.config\nssite/.config/gerrit_to_platform/x\x00y",
    b"ssite/etc/lfs.secure.config\x00x\nhsite/etc/lfs.secure.config\x00site/x",
    b"ssite/.config\x00x\nssite/b\x00/etc/passwd\nssite/c\x00../git",
    b"fgit/x\nssite/l\x00.\nhsite/h\x00site/l/../git/x",
    b"ssite/k\x00.chart\nssite/m\x00plugins/../index\nhsite/n\x00site/cache/x",
    b"dsite/etc\nfsite/etc/x.lock\nfsite/\xff\xfe\nfsite/" + b"a" * 300,
    b"ssite/p\x00q\nssite/q\x00p\nfsite/p/x\nssite/r\x00" + b"../" * 40 + b"etc",
    b"ssite/p\x00q\nssite/q\x00p\nssite/p/x\x00y",
    b"f/site/x\nf../site/x\nfsite/../git/x\nfother/x\nf.",
    b"dsite/" + b"d/" * 900 + b"\nssite/" + b"d/" * 900 + b"l\x00" + b"../" * 900,
    b"dsite/" + b"d/" * 600 + b"\ndsite/" + b"d/" * 1100,
]


def _argv(argv: list[str]) -> list[str]:
    """argv, with a directory of SEEDS unless it names an input file."""
    if any(Path(arg).is_file() for arg in argv[1:] if not arg.startswith("-")):
        return argv
    seeds = Path(tempfile.mkdtemp(prefix="fuzz-site-import-unpack-"))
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

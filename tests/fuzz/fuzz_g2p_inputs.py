# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

"""Fuzz the decoders that turn action inputs into configuration values.

The contracts, in the modules' own words:

* ``scripts/lib/g2p_config_inputs.py``: "Every decoder raises
  ConfigError with a message that names the offending action input,
  so a malformed value is reported in the operator's terms rather than
  as a stray parser traceback." ``decode_org_tokens`` returns a
  "Mapping of ``github_org`` to ``token``", typed ``dict[str, str]``,
  and its entries "must have 'github_org' and 'token' fields".
  ``_parse_comment_mappings`` returns the defaults for a blank input
  and refuses anything "not valid JSON or not a flat string→string
  object".
* ``scripts/lib/config_values.py``: ``parse_interval_to_seconds``
  parses ``<integer>[s|m|h]`` to seconds, "Plain integers ... are
  treated as seconds", and it "Raises ConfigError for invalid
  formats". ``_normalise_path`` "Ensures a leading /", strips
  trailing ``/`` and whitespace, and returns ``""`` for empty input or
  a bare ``/``.

Input layout: the first byte modulo 6 picks the target and the first
byte divided by 6 holds its flags; the rest is the input text, decoded
the way Python decodes an environment variable on Linux (UTF-8 with
``surrogateescape``). Targets 0, 2 and 4 derive the expected result or
refusal from the raw text with code of their own, Base64 included.
Targets 1 and 3 plant values: the text splits on
NUL into name and value pairs, the harness encodes them as the input
the decoder expects, and the decoder must return exactly those pairs.

Run from the repository root, with Atheris installed:
``python tests/fuzz/fuzz_g2p_inputs.py [libFuzzer options] [dir|file ...]``.
"""

from __future__ import annotations

import base64
import binascii
import json
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import TypeGuard

_LIB = Path(__file__).resolve().parents[2] / "scripts" / "lib"
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

from config_values import _normalise_path, parse_interval_to_seconds  # noqa: E402
from errors import ConfigError  # noqa: E402
from g2p_config_inputs import (  # noqa: E402
    DEFAULT_COMMENT_MAPPINGS,
    _parse_comment_mappings,
    decode_org_tokens,
)

TARGETS = 6
INTERVAL_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600}
B64_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"


class ContractBroken(AssertionError):
    """An input for which the code under test broke its contract."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ContractBroken(message)


def _is_str_map(value: object) -> TypeGuard[dict[str, str]]:
    return type(value) is dict and all(
        type(k) is str and type(v) is str for k, v in value.items()
    )


def _accepts_excess_padding() -> bool:
    """Whether this Python's strict decoder takes "=" after a quartet.

    CPython 3.11 and early 3.12 releases decode "AAAA=" in strict mode
    and ignore the trailing padding; later releases refuse it. The
    probe reads a fixed input, never one under test.
    """
    try:
        binascii.a2b_base64(b"AAAA=", strict_mode=True)
    except binascii.Error:
        return False
    return True


EXCESS_PADDING_OK = _accepts_excess_padding()


def _b64_bytes(text: str, excess_padding: bool = EXCESS_PADDING_OK) -> bytes | None:
    """text as padded RFC 4648 Base64, decoded here; None if it is not.

    Up to two "=" end the text, the data before them is a multiple of
    four characters once padded, and bits past the last byte are
    ignored, as Python's strict decoder does. With excess_padding, any
    run of "=" may also follow data that is a whole number of quartets.
    """
    data = text.rstrip("=")
    pad = len(text) - len(data)
    quartets = not len(data) % 4
    canonical = (quartets and not pad) or (pad <= 2 and len(data) % 4 + pad == 4)
    lenient = excess_padding and quartets and bool(data) and pad > 0
    if not (canonical or lenient):
        return None
    out = bytearray()
    acc = bits = 0
    for char in data:
        value = B64_ALPHABET.find(char)
        if value < 0:
            return None
        acc, bits = (acc << 6) | value, bits + 6
        if bits >= 8:
            bits -= 8
            out.append(acc >> bits)
            acc &= (1 << bits) - 1
    return bytes(out)


def expected_org_tokens(raw: str) -> dict[str, str] | None:
    """The map raw documents, or None where ConfigError is due.

    Whitespace anywhere is dropped before decoding; the decoded UTF-8
    JSON must be an array of objects whose github_org and token are
    both non-empty strings, and a later org replaces an earlier one.
    """
    if not raw.strip():
        return {}
    decoded = _b64_bytes("".join(raw.split()))
    if decoded is None:
        return None
    try:
        entries: object = json.loads(decoded.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if type(entries) is not list:
        return None
    expected: dict[str, str] = {}
    for entry in entries:
        if type(entry) is not dict:
            return None
        org, token = entry.get("github_org"), entry.get("token")
        if type(org) is not str or type(token) is not str or not org or not token:
            return None
        expected[org] = token
    return expected


def check_org_tokens(raw: str, result: dict[str, str] | None) -> None:
    """result is decode_org_tokens(raw), None for ConfigError."""
    expected = expected_org_tokens(raw)
    if expected is None:
        _require(result is None, "accepted a token map it must refuse")
        return
    _require(result is not None, "refused a valid token map")
    _require(_is_str_map(result), "result is not dict[str, str]")
    assert result is not None
    _require(list(result.items()) == list(expected.items()), "token map differs")


def check_planted_org_tokens(
    pairs: list[tuple[str, str]], result: dict[str, str] | None
) -> None:
    """The planted org and token pairs come back, a later org winning."""
    expected = dict(pairs)
    _require(result is not None, "planted token map refused")
    _require(_is_str_map(result), "result is not dict[str, str]")
    assert result is not None
    _require(list(result.items()) == list(expected.items()), "pairs differ")


def expected_comment_mappings(raw: str) -> dict[str, str] | None:
    """The mapping raw documents, or None where ConfigError is due."""
    if not raw.strip():
        return dict(DEFAULT_COMMENT_MAPPINGS)
    try:
        parsed: object = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return parsed if _is_str_map(parsed) else None


def check_comment_mappings(raw: str, result: dict[str, str] | None) -> None:
    expected = expected_comment_mappings(raw)
    if expected is None:
        _require(result is None, "accepted a mapping it must refuse")
        return
    _require(result is not None, "refused a flat string mapping")
    _require(_is_str_map(result), "result is not dict[str, str]")
    assert result is not None
    _require(list(result.items()) == list(expected.items()), "mapping differs")


def expected_seconds(raw: str) -> int | None:
    """Seconds for ``<decimal digits>[smhSMH]``, None where refused.

    re's ``\\d`` matches any Unicode decimal digit, and int() refuses a
    string of more digits than ``sys.get_int_max_str_digits()``.
    """
    text = raw.strip()
    unit = text[-1:] if text[-1:] in "smhSMH" else ""
    digits = text[: len(text) - len(unit)]
    if not digits or not all(c.isdecimal() for c in digits):
        return None
    limit = sys.get_int_max_str_digits()
    if limit and len(digits) > limit:
        return None
    ascii_digits = "".join(str(unicodedata.decimal(c)) for c in digits)
    return int(ascii_digits) * INTERVAL_UNITS[unit.lower()]


def check_interval(raw: str, result: int | None) -> None:
    expected = expected_seconds(raw)
    _require(type(result) is type(expected), "wrong verdict or type")
    # No f-string: a product past the digit limit has no str()
    _require(result == expected, "wrong number of seconds")


def _trimmed(text: str) -> bool:
    return not text or (text[-1] != "/" and not text[-1].isspace())


def check_normalised(raw: str, result: str) -> None:
    """result is raw stripped, given a leading / and trimmed at the end.

    Trimmed means as far as the last character that is neither / nor
    whitespace, so a bare / gives "" and the result is a fixed point.
    """
    text = raw.strip()
    rooted = text if not text or text.startswith("/") else "/" + text
    _require(type(result) is str, "result is not a str")
    _require(rooted.startswith(result), "result is not a prefix of the input")
    rest = rooted[len(result) :]
    _require(all(c == "/" or c.isspace() for c in rest), "trimmed too far")
    _require(_trimmed(result), "result ends in / or whitespace")
    _require(not result or result.startswith("/"), "no leading /")
    _require(_normalise_path(result) == result, "not idempotent")


def _pairs(text: str) -> list[tuple[str, str]]:
    fields = text.split("\x00")
    return list(zip(fields[0::2], fields[1::2], strict=False))


def _org_token_input(pairs: list[tuple[str, str]], flags: int) -> str:
    """The Base64 input for pairs, wrapped every flags // 2 characters."""
    entries = [{"github_org": org, "token": token} for org, token in pairs]
    text = json.dumps(entries, ensure_ascii=bool(flags & 1))
    # A lone surrogate has no UTF-8 form, so it travels escaped
    if any("\ud800" <= c <= "\udfff" for c in text):
        text = json.dumps(entries)
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    width = flags >> 1
    if not width:
        return encoded
    return "\n".join(encoded[i : i + width] for i in range(0, len(encoded), width))


def _org_tokens(raw: str) -> dict[str, str] | None:
    try:
        return decode_org_tokens(raw)
    except ConfigError:
        return None


def _comment_mappings(raw: str) -> dict[str, str] | None:
    try:
        return _parse_comment_mappings(raw)
    except ConfigError:
        return None


def _interval(raw: str) -> int | None:
    try:
        return parse_interval_to_seconds(raw)
    except ConfigError:
        return None


def check(data: bytes) -> None:
    """Run one input through its target; raise ContractBroken on a breach."""
    if not data:
        return
    target, flags = data[0] % TARGETS, data[0] // TARGETS
    text = data[1:].decode("utf-8", "surrogateescape")
    if target == 0:
        check_org_tokens(text, _org_tokens(text))
    elif target == 1:
        pairs = [(o, t) for o, t in _pairs(text) if o and t]
        check_planted_org_tokens(pairs, _org_tokens(_org_token_input(pairs, flags)))
    elif target == 2:
        check_comment_mappings(text, _comment_mappings(text))
    elif target == 3:
        raw = json.dumps(dict(_pairs(text)), ensure_ascii=bool(flags & 1))
        check_comment_mappings(raw, _comment_mappings(raw))
    elif target == 4:
        check_interval(text, _interval(text))
    else:
        check_normalised(text, _normalise_path(text))


def _b64(raw: bytes) -> bytes:
    return base64.b64encode(raw)


SEEDS: list[bytes] = [
    b"\x00" + _b64(b'[{"github_org": "org-a", "token": "<github-pat>"}]'),
    b"\x00   \n",
    b"\x00" + _b64(b'[{"github_org": ["org-a"], "token": "<github-pat>"}]'),
    b"\x00" + _b64(b'[{"github_org": 5, "token": "<github-pat>"}]'),
    b"\x00" + _b64(b'[{"github_org": "org-a", "token": true}]'),
    b"\x00" + _b64(b"[" * 3000 + b"]" * 3000),
    b"\x00" + _b64(b"[" + b"1" * 4400 + b"]"),
    b"\x00not-base64!!",
    b"\x00YQ",
    b"\x00YQ===",
    b"\x00YQ==YQ==",
    b"\x00W10g=",
    b"\x00W10g===",
    b"\x00W10==",
    b"\x00=W10g",
    b"\x00" + _b64(b'[{"github_org": "org-a", "token": "<github-pat>"}] ') + b"=",
    b"\x00W1 0\n=\t",
    b"\x00" + _b64(b"[]")[:2] + "\u3000".encode() + _b64(b"[]")[2:],
    b"\x00" + _b64(b'{"github_org": "org-a", "token": "<github-pat>"}'),
    b"\x00" + _b64(b'[["org-a", "<github-pat>"]]'),
    b"\x00" + _b64(b'[{"github_org": "org-a"}]'),
    b"\x00" + _b64(b'[{"github_org": "a", "token": "x"}, {"github_org": "a"}]'),
    b"\x00" + _b64(b'[{"github_org": "org-a", "token": "<github-pat>"}]\xff'),
    b"\x01org-a\x00<github-pat>\x00org-b\x00<github-pat-b>",
    bytes([1 + 6 * 9]) + "org-\u00e9\x00<github-pat>\x00org-a\x00x".encode(),
    b"\x01org-\xff\x00<github-pat>",
    b'\x02{"recheck": "verify"}',
    b"\x02",
    b'\x02{"recheck": 42}',
    b"\x02" + b"[" * 3000 + b"]" * 3000,
    b'\x02{"a": ' + b"1" * 4400 + b"}",
    b"\x03recheck\x00verify\x00remerge\x00merge",
    bytes([3 + 6]) + "r\u00e9sum\u00e9\x00\xff\x00\x00".encode() + b"\xfe",
    b"\x0460s",
    b"\x04 5M ",
    b"\x04" + "\u0663h".encode(),
    b"\x04" + b"9" * 4300 + b"s",
    b"\x04" + b"9" * 4300 + b"h",
    b"\x04" + b"9" * 4301,
    b"\x04-1s",
    b"\x05/r/ /",
    b"\x05 gerrit/ ",
    b"\x05/",
    b"\x05" + b"/ " * 3000 + b"x",
]


def _argv(argv: list[str]) -> list[str]:
    """argv, with a directory of SEEDS unless it names an input file."""
    if any(Path(arg).is_file() for arg in argv[1:] if not arg.startswith("-")):
        return argv
    seeds = Path(tempfile.mkdtemp(prefix="fuzz-g2p-inputs-"))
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

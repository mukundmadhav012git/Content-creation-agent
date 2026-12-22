"""Turn a model's near-JSON into JSON, deterministically.

A model asked for JSON mostly returns JSON. The failures are a small, repeating set:

  * the answer runs past the token ceiling and stops mid-structure, so the text ends after a
    comma and the parser reports "Expecting property name enclosed in double quotes" at the
    last character it reached;
  * a trailing comma is left before a closing brace or bracket;
  * keys arrive unquoted, or in single quotes, or in the curly quotes a model picks up from
    prose it has been reading;
  * Python spellings - True, False, None - or NaN and Infinity, which JSON has no words for;
  * the object is wrapped in a markdown fence, or has a sentence of preamble in front of it.

None of that needs a second model call to fix. A second call costs tokens, takes seconds, and
tends to fail the same way, because the prompt that produced the defect is unchanged. Repair is
deterministic and free, so it is tried first; only a truncated answer is worth asking for again,
and then with a bigger budget rather than the same one.

The repair never guesses at missing content. A truncated answer is closed off at the last
complete value, so the caller gets the records that did arrive instead of an exception, and
`loads` reports in `Salvage.note` what it had to do.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

__all__ = ["loads", "repair", "Salvage", "JSONUnsalvageable"]

_QUOTES = "\"'\u2018\u2019\u201c\u201d\u00ab\u00bb"          # straight, single, curly, guillemets
_CLOSERS = {"{": "}", "[": "]"}
_WORDS = {
    "true": "true", "false": "false", "null": "null",
    "True": "true", "False": "false", "None": "null",
    "NaN": "null", "nan": "null", "Infinity": "null", "-Infinity": "null",
    "inf": "null", "-inf": "null", "undefined": "null",
}


def _no_constant(name: str) -> None:
    """json.loads accepts NaN, Infinity and -Infinity. JSON has no such literals, and letting
    one through produces a float that cannot be written back out as JSON."""
    raise ValueError(f"{name} is not a JSON value")


def _loads_strict(text: str):
    return json.loads(text, parse_constant=_no_constant)


class JSONUnsalvageable(ValueError):
    """The text could not be read as JSON even after repair."""


@dataclass
class Salvage:
    data: Any
    note: str = ""          # empty when the text parsed as it stood

    @property
    def repaired(self) -> bool:
        return bool(self.note)


def loads(text: str, *, where: str = "response") -> Salvage:
    """Parse JSON, repairing it first if it needs it.

    Raises JSONUnsalvageable with the original parser message when nothing can be recovered.
    """
    if not text or not text.strip():
        raise JSONUnsalvageable(f"{where} was empty")
    try:
        return Salvage(_loads_strict(text))
    except ValueError as exc:
        first = exc                 # Python clears the name at the end of the except block

    fixed, note = repair(text)
    try:
        data = _loads_strict(fixed)
    except ValueError as second:
        raise JSONUnsalvageable(
            f"{where} is not JSON and could not be repaired: {second}; "
            f"as received: {str(first)}"
        ) from second
    log.info("repaired %s: %s", where, note)
    return Salvage(data, note or "reformatted")


def repair(text: str) -> tuple[str, str]:
    """Return (repaired text, a short note on what was done). The text is not parsed here."""
    notes: list[str] = []
    body = _unfence(text, notes)
    body = _from_first_bracket(body, notes)
    return _rebuild(body, notes), "; ".join(notes)


# ----------------------------------------------------------------------------- preparation
def _unfence(text: str, notes: list[str]) -> str:
    """Drop a markdown code fence around the whole answer."""
    s = text.strip()
    if not s.startswith("```"):
        return s
    nl = s.find("\n")
    if nl == -1:
        return s
    s = s[nl + 1:]
    end = s.rfind("```")
    if end != -1:
        s = s[:end]
    notes.append("removed a code fence")
    return s.strip()


def _from_first_bracket(text: str, notes: list[str]) -> str:
    """Drop any prose before the JSON. A model sometimes introduces its answer."""
    starts = [i for i in (text.find("{"), text.find("[")) if i != -1]
    if not starts:
        return text
    cut = min(starts)
    if cut:
        notes.append("dropped text before the opening bracket")
    return text[cut:]


# ----------------------------------------------------------------------------- the scanner
def _rebuild(text: str, notes: list[str]) -> str:
    """Walk the text once and write out well-formed JSON.

    Everything is decided from the characters, never from a regular expression over the whole
    string: a comma inside a string value is not a trailing comma, and a brace inside one is not
    a container. Only a scanner that knows where the strings are can tell the difference.
    """
    out: list[str] = []
    stack: list[tuple[str, int]] = []        # (closing bracket, index in out where it opened)
    i, n = 0, len(text)
    truncated_string = False
    fixed_quotes = fixed_keys = dropped_commas = 0

    while i < n:
        c = text[i]

        if c in " \t\r\n":
            out.append(c)
            i += 1
            continue

        if c == "/" and i + 1 < n and text[i + 1] in "/*":
            i = _skip_comment(text, i)
            if "removed comments" not in notes:
                notes.append("removed comments")
            continue

        if c in _QUOTES:
            value, i, closed = _read_string(text, i)
            if not closed:
                truncated_string = True
            elif c != '"':
                fixed_quotes += 1
            out.append(json.dumps(value))
            continue

        if c in "{[":
            stack.append((_CLOSERS[c], len(out)))
            out.append(c)
            i += 1
            continue

        if c in "}]":
            if _drop_trailing_comma(out):
                dropped_commas += 1
            if stack:
                # Close what is actually open. A model that writes ] for } has still told us
                # the container ended; honouring its bracket would produce invalid JSON.
                out.append(stack.pop()[0])
            i += 1
            continue

        if c in ",:":
            out.append(c)
            i += 1
            continue

        word, i = _read_word(text, i)
        if not word:
            i += 1                      # a stray character with no meaning; drop it
            continue
        if word in _WORDS:
            out.append(_WORDS[word])
        elif _is_number(word):
            out.append(word)
        else:
            out.append(json.dumps(word))    # an unquoted key, or an unquoted word as a value
            fixed_keys += 1

    if fixed_quotes:
        notes.append(f"requoted {fixed_quotes} string{'s' if fixed_quotes > 1 else ''}")
    if fixed_keys:
        notes.append(f"quoted {fixed_keys} bare word{'s' if fixed_keys > 1 else ''}")
    if dropped_commas:
        notes.append(f"dropped {dropped_commas} trailing comma{'s' if dropped_commas > 1 else ''}")

    if stack or truncated_string:
        _close_off(out, stack, truncated_string)
        notes.append("the answer stopped early and was closed at the last complete value")

    return "".join(out) or "null"


def _skip_comment(text: str, i: int) -> int:
    if text[i + 1] == "/":
        nl = text.find("\n", i)
        return n if (n := nl) != -1 else len(text)
    end = text.find("*/", i + 2)
    return len(text) if end == -1 else end + 2


def _read_string(text: str, i: int) -> tuple[str, int, bool]:
    """Read a quoted string, whatever quote opened it. Returns (value, next index, closed)."""
    opener = text[i]
    closers = {"\u2018": "\u2019", "\u201c": "\u201d", "\u00ab": "\u00bb"}
    closer = closers.get(opener, opener)
    i += 1
    chars: list[str] = []
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt in '"\\/bfnrt':
                chars.append(json.loads(f'"\\{nxt}"'))
                i += 2
                continue
            if nxt == "u" and i + 6 <= len(text):
                try:
                    chars.append(json.loads(f'"{text[i:i + 6]}"'))
                    i += 6
                    continue
                except ValueError:
                    pass
            chars.append(nxt)           # a stray backslash before an ordinary character
            i += 2
            continue
        if c == closer:
            return "".join(chars), i + 1, True
        if c == "\n" and opener == '"':
            # A raw newline cannot appear inside a JSON string. Keeping it as an escape is
            # closer to the model's intent than ending the string here.
            chars.append("\n")
            i += 1
            continue
        chars.append(c)
        i += 1
    return "".join(chars), i, False     # ran off the end: the answer was cut mid-string


def _read_word(text: str, i: int) -> tuple[str, int]:
    start = i
    while i < len(text) and text[i] not in " \t\r\n,:{}[]" and text[i] not in _QUOTES:
        i += 1
    return text[start:i].strip(), i


_NUMBER = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][-+]?\d+)?$")


def _is_number(word: str) -> bool:
    """JSON's own idea of a number, not Python's: 1_000, 1., 0x10 and inf are not numbers."""
    return bool(_NUMBER.match(word))


def _drop_trailing_comma(out: list[str]) -> bool:
    """Remove a comma that now sits immediately before a closing bracket."""
    j = len(out) - 1
    while j >= 0 and out[j].strip() == "":
        j -= 1
    if j >= 0 and out[j] == ",":
        del out[j]
        return True
    return False


def _last(out: list[str]) -> str:
    j = len(out) - 1
    while j >= 0 and out[j].strip() == "":
        j -= 1
    return out[j] if j >= 0 else ""


def _drop_last(out: list[str]) -> None:
    while out and out[-1].strip() == "":
        out.pop()
    if out:
        out.pop()


def _close_off(out: list[str], stack: list[tuple[str, int]], partial_value: bool) -> None:
    """Finish a truncated answer at its last complete value.

    Whatever was being written when the text ran out is incomplete, so it is removed rather
    than guessed at: a half-written string is not a value, and a key with no value is not a
    pair. A record inside a list is dropped whole, because a record that is missing the field
    the cut landed on is worse than one fewer record - it looks complete to everything
    downstream while being silently short.
    """
    if partial_value:
        _drop_last(out)                     # the string the text stopped in the middle of

    while True:
        tail = _last(out)
        if tail == ":":
            _drop_last(out)                 # the colon
            if _last(out) not in ("", "{", "[", ","):
                _drop_last(out)             # and the key it belonged to
            continue
        if tail == ",":
            _drop_last(out)
            continue
        break

    # An object still open inside a list was cut part-way through: drop the whole record.
    if len(stack) >= 2 and stack[-1][0] == "}" and stack[-2][0] == "]":
        del out[stack.pop()[1]:]
        if _last(out) == ",":
            _drop_last(out)

    while stack:
        out.append(stack.pop()[0])

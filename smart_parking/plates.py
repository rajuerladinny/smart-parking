"""Plate text normalisation and format validation.

OCR often confuses look-alike characters (O/0, B/8, S/5 ...). Because each
position of a plate format is known to be a letter or a digit, we can fix
those confusions per position, then check the result against the format.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional, Protocol

TO_LETTER = {"0": "O", "1": "I", "2": "Z", "4": "A", "5": "S", "6": "G", "7": "T", "8": "B"}
TO_DIGIT = {"O": "0", "Q": "0", "D": "0", "U": "0", "I": "1", "L": "1", "Z": "2",
            "S": "5", "G": "6", "T": "7", "B": "8", "A": "4"}


def normalize(text: str) -> str:
    """Uppercase and drop everything that is not A-Z or 0-9."""
    return re.sub(r"[^A-Z0-9]", "", (text or "").upper())


@dataclass(frozen=True)
class PlateMatch:
    plate: str          # normalised, corrected plate text
    corrections: int    # number of characters changed to fit the format


class PlateValidator(Protocol):
    def validate(self, text: str) -> Optional[PlateMatch]: ...


def _apply_template(text: str, template: str) -> Optional[PlateMatch]:
    """Fit `text` to a template of 'L' (letter) / 'D' (digit) positions."""
    if len(text) != len(template):
        return None
    out, fixes = [], 0
    for ch, kind in zip(text, template):
        if kind == "L":
            if ch.isalpha():
                out.append(ch)
            elif ch in TO_LETTER:
                out.append(TO_LETTER[ch]); fixes += 1
            else:
                return None
        else:
            if ch.isdigit():
                out.append(ch)
            elif ch in TO_DIGIT:
                out.append(TO_DIGIT[ch]); fixes += 1
            else:
                return None
    return PlateMatch("".join(out), fixes)


class IndiaPlateValidator:
    """Indian registration plates.

    Standard:  SS DD LLL NNNN  e.g. MH12AB1234, DL3CAF0001, KA011234
      SS   state / UT code (validated against the list below)
      DD   RTO district code, 1-2 digits
      LLL  series, 0-3 letters
      NNNN number, 4 digits
    Bharat series:  YY BH NNNN L(L)  e.g. 22BH1234AB
    """

    STATE_CODES = frozenset(
        "AN AP AR AS BR CG CH DD DL DN GA GJ HP HR JH JK KA KL LA LD MH ML MN MP "
        "MZ NL OD OR PB PY RJ SK TG TN TR TS UA UK UP WB".split()
    )

    def _candidates(self, text: str):
        n = len(text)
        for district in (2, 1):
            series = n - 2 - district - 4
            if 0 <= series <= 3:
                m = _apply_template(text, "LL" + "D" * district + "L" * series + "DDDD")
                if m and m.plate[:2] in self.STATE_CODES:
                    # prefer the 2-digit district reading on equal corrections
                    yield (m.corrections, 0 if district == 2 else 1), m
        for suffix in (1, 2):
            m = _apply_template(text, "DDLLDDDD" + "L" * suffix)
            if m and m.plate[2:4] == "BH":
                yield (m.corrections, 2), m

    def validate(self, text: str) -> Optional[PlateMatch]:
        text = normalize(text)
        if not 7 <= len(text) <= 11:
            return None
        best = min(self._candidates(text), key=lambda c: c[0], default=None)
        return best[1] if best else None


class GenericPlateValidator:
    """Fallback: 4-10 alphanumerics containing at least one digit."""

    def validate(self, text: str) -> Optional[PlateMatch]:
        text = normalize(text)
        if 4 <= len(text) <= 10 and any(c.isdigit() for c in text):
            return PlateMatch(text, 0)
        return None


VALIDATORS = {"india": IndiaPlateValidator, "generic": GenericPlateValidator}


def get_validator(name: str) -> PlateValidator:
    try:
        return VALIDATORS[name.lower()]()
    except KeyError:
        raise ValueError(f"Unknown plate format '{name}'. Options: {sorted(VALIDATORS)}") from None


def edit_distance(a: str, b: str) -> int:
    """Levenshtein distance, used for fuzzy exit matching."""
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]

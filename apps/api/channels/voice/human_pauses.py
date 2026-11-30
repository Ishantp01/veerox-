"""Human-sounding pauses and fillers for text on its way to Sarvam TTS.

Sarvam follows punctuation: a comma is a short breath, "..." a longer hesitation. This pass only adds
punctuation and, rarely, a leading filler. It never changes numbers, names or meaning, and never touches
stored transcripts (it runs inside the TTS session only).

* ``humanize_clause`` - one clause: dashes become commas, long clause gets a breath before a conjunction,
  a leading "haan/acha/ji/okay" gets a comma after it.
* ``maybe_filler`` - the first clause of a turn sometimes gets a short filler ("hmm,"), picked
  deterministically from the text (same text, same result) so behavior is testable and not random noise.
"""

from __future__ import annotations

import re
import zlib

_DASH_RE = re.compile(r"\s*[-–—]{1,2}\s+|\s+[-–—]{1,2}\s*")
_LEAD_RE = re.compile(
    r"^(haan|han|ji|jee|acha|achha|theek hai|okay|ok|sure|right|yes|हाँ|हां|जी|अच्छा|ठीक है)\s+(?=\S)",
    re.IGNORECASE,
)
_CONJ_RE = re.compile(
    r"(?<=[\wऀ-ॿ])\s+(aur|lekin|par|magar|toh|kyunki|isliye|agar|but|and|so|because|if|"
    r"और|लेकिन|पर|मगर|तो|क्योंकि|इसलिए|अगर)\s+",
    re.IGNORECASE,
)
_LONG_CLAUSE = 55  # a clause this long without a comma gets one breath inserted
_FILLER_MIN_LEN = 25
_HAS_DEVANAGARI = re.compile(r"[ऀ-ॿ]")
_STARTS_WITH_FILLER = re.compile(r"^(hmm|um|uh|अच्छा|हम्म|haan|han|ji|acha|okay|ok|hello|hi|namaste|नमस्ते)\b", re.I)
_FILLERS_ROM = ("hmm,", "acha,", "haan,")
_FILLERS_DEV = ("हम्म,", "अच्छा,", "हाँ,")


def humanize_clause(text: str) -> str:
    text = _DASH_RE.sub(", ", text.strip())
    text = _LEAD_RE.sub(lambda m: m.group(1) + ", ", text, count=1)
    if len(text) >= _LONG_CLAUSE and "," not in text:
        mid = len(text) // 2
        best = None
        for m in _CONJ_RE.finditer(text):
            if m.start() > 15 and (best is None or abs(m.start() - mid) < abs(best.start() - mid)):
                best = m
        if best is not None:
            text = text[: best.start()] + "," + text[best.start() :]
    return re.sub(r",\s*,", ",", text)


def maybe_filler(first_clause: str, *, every: int = 3) -> str:
    """Return the clause with a leading filler about one turn in ``every``; else unchanged."""
    s = first_clause.strip()
    if len(s) < _FILLER_MIN_LEN or s.endswith("?") or _STARTS_WITH_FILLER.match(s):
        return first_clause
    if zlib.crc32(s.encode("utf-8")) % every != 0:
        return first_clause
    dev = bool(_HAS_DEVANAGARI.search(s))
    pool = _FILLERS_DEV if dev else _FILLERS_ROM
    filler = pool[zlib.crc32(s[::-1].encode("utf-8")) % len(pool)]
    return f"{filler} {s}"

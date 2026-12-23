"""Hindi script in captions, written the way people in Pakistan type: "जी बिल्कुल" becomes "ji bilkul".

Spoken Urdu and Hindi sound the same, and a realtime voice picks a script for its captions by itself,
sometimes mid-sentence. Most Urdu speakers can't read Devanagari, so it is spelled out in Latin letters.
Agents whose language is set to Hindi keep it as it is."""

from __future__ import annotations

import re
from collections.abc import AsyncIterable, AsyncIterator

_NUKTA = "\u093c"
_VIRAMA = "\u094d"
_WORD = re.compile(r"[\u0900-\u0963\u0966-\u097f\u200c\u200d]+")
_TAIL = re.compile(r"[\u0900-\u0963\u0966-\u097f\u200c\u200d]+$")

_VOWELS = {
    "अ": "a", "आ": "aa", "इ": "i", "ई": "ee", "उ": "u", "ऊ": "oo", "ऋ": "ri", "ए": "e", "ऐ": "ai", "ओ": "o", "औ": "au",
    "ऑ": "o", "ऍ": "e", "ऎ": "e", "ऒ": "o",
}
_SIGNS = {
    "ा": "a", "ि": "i", "ी": "i", "ु": "u", "ू": "oo", "ृ": "ri", "े": "e", "ै": "ai", "ो": "o", "ौ": "au", "ॉ": "o", "ॅ": "e",
}
_CONSONANTS = {
    "क": "k", "ख": "kh", "ग": "g", "घ": "gh", "ङ": "n", "च": "ch", "छ": "chh", "ज": "j", "झ": "jh", "ञ": "n",
    "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh", "ण": "n", "त": "t", "थ": "th", "द": "d", "ध": "dh", "न": "n",
    "प": "p", "फ": "ph", "ब": "b", "भ": "bh", "म": "m", "य": "y", "र": "r", "ल": "l", "व": "w", "श": "sh",
    "ष": "sh", "स": "s", "ह": "h", "ळ": "l",
}  # fmt: skip
_WITH_NUKTA = {"क": "q", "ख": "kh", "ग": "gh", "ज": "z", "ड": "r", "ढ": "rh", "फ": "f"}
_COMPOSED = {"\u0958": "क", "\u0959": "ख", "\u095a": "ग", "\u095b": "ज", "\u095c": "ड", "\u095d": "ढ", "\u095e": "फ"}
_COMMON = {
    "में": "mein", "मैं": "main", "हम": "hum", "यह": "ye", "ये": "ye", "वह": "wo", "वो": "wo", "है": "hai", "हैं": "hain",
    "नहीं": "nahi", "हाँ": "haan", "हां": "haan", "और": "aur", "पर": "par", "को": "ko", "का": "ka", "की": "ki", "के": "ke",
}  # fmt: skip


def _word(word: str) -> str:
    if word in _COMMON:
        return _COMMON[word]
    # (sound, kind): kind "c" consonant, "v" vowel, "a" the unwritten "a" after a consonant
    out: list[tuple[str, str]] = []
    for ch in "".join(f"{_COMPOSED[c]}{_NUKTA}" if c in _COMPOSED else c for c in word):
        if ch in _CONSONANTS:
            out += [(_CONSONANTS[ch], "c"), ("a", "a")]
            last = ch
        elif ch == _NUKTA and len(out) >= 2 and out[-1][1] == "a":
            out[-2] = (_WITH_NUKTA.get(last, out[-2][0]), "c")
        elif ch in _SIGNS or ch == _VIRAMA:
            if out and out[-1][1] == "a":
                out.pop()
            if ch in _SIGNS:
                out.append((_SIGNS[ch], "v"))
        elif ch in _VOWELS:
            out.append((_VOWELS[ch], "v"))
        elif ch in "ंँ":
            out.append(("n", "c"))
        elif ch == "ः":
            out.append(("h", "c"))
        elif "०" <= ch <= "९":
            out.append((chr(ord(ch) - ord("०") + ord("0")), "v"))
    # The unwritten "a" is not spoken at the end of a word, nor between two spoken syllables ("karna").
    if len(out) > 2 and out[-1][1] == "a":
        out.pop()
    for i in range(len(out) - 3, 1, -1):
        if out[i][1] == "a" and out[i - 1][1] == "c" and out[i - 2][1] != "c" and out[i + 1][1] == "c" and out[i + 2][1] == "v":
            del out[i]
    return "".join(s for s, _ in out)


def romanize(text: str) -> str:
    """`text` with every word in Hindi script spelled out in Latin letters; the rest is untouched."""
    return _WORD.sub(lambda m: _word(m.group()), text).replace("।", ".") if _WORD.search(text) else text


async def romanize_stream(pieces: AsyncIterable[str]) -> AsyncIterator[str]:
    """The same for a reply that arrives in pieces: a word is spelled out once it is complete."""
    held = ""
    async for piece in pieces:
        text = held + piece
        tail = _TAIL.search(text)
        held = tail.group() if tail else ""
        ready = romanize(text[: len(text) - len(held)])
        if ready:
            yield ready
    if held:
        yield romanize(held)

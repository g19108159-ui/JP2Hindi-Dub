"""Turn machine-translated Hindi into natural spoken Hindi.

Three layers:
1. ``normalize`` - deterministic cleanup of NLLB artefacts (punctuation, spaces,
   repeated tokens, stray source-language fragments). Always runs.
2. ``colloquialise`` - formal -> spoken register swaps. Structural swaps (तथा ->
   और ...) always run; pronoun swaps (आप -> तुम) only when ``casual_pronouns`` is
   enabled, because they change the social relationship of the dialogue.
3. ``llm_rewrite`` - optional, uses any OpenAI-compatible local server (Ollama,
   llama.cpp, vLLM) to rewrite lines for natural dialogue while keeping meaning.
   The rewrite is validated (script, length ratio, line count) and rejected when
   it drifts.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass

import httpx

DEVANAGARI = re.compile(r"[\u0900-\u097F]")

# Meaning-preserving formal -> spoken swaps.
_COLLOQUIAL = [
    ("तथा", "और"),
    ("परंतु", "लेकिन"),
    ("किंतु", "लेकिन"),
    ("परन्तु", "लेकिन"),
    ("अतः", "इसलिए"),
    ("अतएव", "इसलिए"),
    ("यदि", "अगर"),
    ("वस्तुतः", "असल में"),
    ("अत्यंत", "बहुत"),
    ("अत्यधिक", "बहुत ज़्यादा"),
    ("इस प्रकार", "ऐसे"),
    ("तत्पश्चात", "उसके बाद"),
    ("तदनंतर", "उसके बाद"),
    ("समस्त", "सारे"),
    ("संपूर्ण", "पूरा"),
    ("कृपया", "ज़रा"),
    ("धन्यवाद", "शुक्रिया"),
    ("क्षमा करें", "माफ़ करना"),
    ("नहीं करना चाहिए", "मत करो"),
]

# Register swaps that assume an informal relationship between characters.
_CASUAL = [
    ("क्या आप", "क्या तुम"),
    ("आपको", "तुम्हें"),
    ("आपका", "तुम्हारा"),
    ("आपकी", "तुम्हारी"),
    ("आपके", "तुम्हारे"),
    ("आप", "तुम"),
]

_DROP_TOKENS = ("<unk>", "<pad>", "</s>", "<s>", "\u200b")

# Calques NLLB produces word-for-word from Japanese. Ordered, applied after
# normalisation; each entry must keep the meaning intact.
_LITERALISMS = [
    (re.compile(r"बुलबुल[ोंेा]*\s+के\s+(समय|ज़माने|दौर)"), "बबल के ज़माने"),
    (re.compile(r"बुलबुल[ोंेा]*"), "बबल"),
    (re.compile(r"की\s+तुलना\s+में\s+अधिक"), "से ज़्यादा"),
    (re.compile(r"के\s+बारे\s+में\s+बात\s+कर\s+रहे\s+हैं"), "की बात कर रहे हैं"),
    (re.compile(r"\bक्या\s+यह\s+भी\s+महत्वपूर्ण\s+है\s*\?"), "यह भी ज़रूरी है ना?"),
]

# Latin acronyms that survive translation; Hindi TTS reads raw Latin letter by
# letter, so spell them out in Devanagari instead.
_BORROWINGS = {
    "BGM": "बीजीएम",
    "OK": "ओके",
    "TV": "टीवी",
    "PC": "पीसी",
    "AI": "एआई",
    "ID": "आईडी",
    "SMS": "एसएमएस",
    "GPS": "जीपीएस",
    "USB": "यूएसबी",
    "CD": "सीडी",
    "DVD": "डीवीडी",
    "DNA": "डीएनए",
    "CEO": "सीईओ",
    "SNS": "एसएनएस",
    "YouTube": "यूट्यूब",
    "Instagram": "इंस्टाग्राम",
    "Twitter": "ट्विटर",
    "Facebook": "फेसबुक",
    "LINE": "लाइन",
    "Google": "गूगल",
}


@dataclass
class TranslateOptions:
    colloquial: bool = True
    casual_pronouns: bool = True
    llm_url: str = ""
    llm_model: str = ""
    timeout: float = 60.0


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFC", text or "")
    for token in _DROP_TOKENS:
        text = text.replace(token, " ")
    text = re.sub(r"[「」『』【】]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\b(\S+)(?:\s+\1\b){2,}", r"\1", text)
    for word, devanagari in _BORROWINGS.items():
        text = re.sub(rf"(?<![A-Za-z]){re.escape(word)}(?![A-Za-z])", devanagari, text)
    text = text.replace("、", ",").replace("。", "।")
    text = re.sub(r"\s+([,।?!])", r"\1", text)
    if text and text[-1] not in "।?!.…":
        text += "।"
    return text


_DEVANAGARI_LETTER = "\u0900-\u097F"


def _word_pattern(word: str) -> str:
    """Regex for ``word`` with Devanagari-aware boundaries.

    ``\b`` cannot be used: Hindi words usually end in a vowel sign (matra), which
    Python does not treat as a word character, so ``\bआप\b`` never matches.
    """
    return f"(?<![{_DEVANAGARI_LETTER}]){word}(?![{_DEVANAGARI_LETTER}])"


def colloquialise(text: str, casual_pronouns: bool = True) -> str:
    out = text
    for word, replacement in _COLLOQUIAL:
        out = re.sub(_word_pattern(word), replacement, out)
    if casual_pronouns:
        for word, replacement in _CASUAL:
            out = re.sub(_word_pattern(word), replacement, out)
    return re.sub(r"\s+", " ", out).strip()


def is_hindi(text: str) -> bool:
    if not text:
        return False
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return False
    devanagari = sum(1 for c in letters if DEVANAGARI.match(c))
    return devanagari / len(letters) >= 0.6


def de_calque(text: str) -> str:
    for pattern, replacement in _LITERALISMS:
        text = pattern.sub(replacement, text)
    return text


def polish(text: str, options: TranslateOptions) -> str:
    text = normalize(text)
    text = de_calque(text)
    if options.colloquial:
        text = colloquialise(text, options.casual_pronouns)
    return text


_SYSTEM_PROMPT = (
    "You are a professional Japanese-to-Hindi dubbing script writer. "
    "You receive numbered lines of Hindi machine translation of Japanese dialogue. "
    "Rewrite each line so it sounds like natural, everyday spoken Hindi for a dubbing artist. "
    "Rules: keep the exact meaning and speaker intent; do not add or remove information; "
    "do not merge or split lines; keep each line roughly the same length as the input; "
    "keep names as-is; output ONLY a JSON array of strings, one per input line, no commentary."
)


def llm_rewrite(lines: list[str], options: TranslateOptions, context: str = "") -> list[str]:
    """Rewrite lines with a local LLM. Returns the original lines on any doubt."""
    if not options.llm_url or not lines:
        return lines
    payload = {
        "model": options.llm_model or "qwen2.5:7b-instruct",
        "temperature": 0.2,
        "stream": False,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    (f"Scene context: {context}\n\n" if context else "")
                    + "\n".join(f"{i + 1}. {line}" for i, line in enumerate(lines))
                ),
            },
        ],
    }
    url = options.llm_url.rstrip("/")
    if not url.endswith("/v1/chat/completions"):
        url = url + "/v1/chat/completions"
    try:
        with httpx.Client(timeout=options.timeout) as client:
            response = client.post(url, json=payload)
            response.raise_for_status()
            content = response.json()["choices"][0]["message"]["content"]
    except Exception:
        return lines

    candidates = _parse_json_array(content)
    if len(candidates) != len(lines):
        return lines
    validated: list[str] = []
    for original, candidate in zip(lines, candidates):
        candidate = normalize(str(candidate))
        if not is_hindi(candidate):
            return lines
        ratio = len(candidate) / max(1, len(original))
        if not 0.45 <= ratio <= 1.9:
            return lines
        validated.append(candidate)
    return validated


def _parse_json_array(content: str) -> list[str]:
    content = content.strip()
    start = content.find("[")
    end = content.rfind("]")
    if start == -1 or end == -1:
        return []
    try:
        data = json.loads(content[start : end + 1])
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data]

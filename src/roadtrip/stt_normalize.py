"""Deterministic transcript normalization for offline STT (Vosk) errors.

This module sits *before* the rule parser / LLM rescue path and repairs a small,
conservative set of measured speech-to-text corruptions without changing intent.
It is pure Python, offline, side-effect free, and idempotent:

    normalize_transcript(normalize_transcript(text)) == normalize_transcript(text)

Rules are grounded in `docs/VOICE_FEASIBILITY.md` and
`docs/results/voice_bench.json` (Vosk clean / 10 dB / 5 dB transcripts) plus the
`stt_corruption`-tagged rows of `data/parser_suite_large_dev.json`. The full
rule table, provenance, and limitations are in `docs/STT_NORMALIZE_NOTES.md`.

Design constraints:

- **Never rewrite an ambiguous word globally.** Homophone fixes (`guess` -> `gas`,
  `hear` -> `here`, `ware` -> `where`, `brake` -> `break`, `root` -> `route`)
  only fire inside unambiguous multi-word contexts.
- **Never merge distinct categories.** `rest room` -> `restroom`, but
  `rest stop` and `rest area` are left alone because they are a different stop
  category (`rest_area`) than `restroom`.
- **Preserve negation cues.** Missing apostrophes are restored
  (`dont` -> `don't`, `doesnt` -> `doesnt` -> `doesn't`) so the parser's negation
  spans keep matching, and `know restroom needed` is repaired to
  `no restroom needed`.
- **Preserve untouched text.** Casing and wording outside a matched rule are
  returned exactly as received; only matched spans are rewritten.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Iterable


@dataclass(frozen=True)
class Rule:
    """One named normalization rule.

    ``name`` is stable and user-visible through :func:`list_rules`.
    ``description`` states the intent and the ambiguity guard.
    ``apply`` maps ``str -> str``. Rules must be idempotent.
    """

    name: str
    description: str
    apply: Callable[[str], str]


def _phrase_replacer(pattern: str, replacement: str, *, flags: int = 0) -> Callable[[str], str]:
    rx = re.compile(pattern, flags)

    def _apply(text: str) -> str:
        return rx.sub(replacement, text)

    return _apply


# ---------------------------------------------------------------------------
# Rule definitions (ordered; each rule is deterministic and idempotent).
# ---------------------------------------------------------------------------

def _fix_contract_apostrophes(text: str) -> str:
    """Restore dropped apostrophes in unambiguous contractions (negation-critical)."""

    table = {
        r"\bdont\b": "don't",
        r"\bdoesnt\b": "doesn't",
        r"\bdidnt\b": "didn't",
        r"\bisnt\b": "isn't",
        r"\barent\b": "aren't",
        r"\bwasnt\b": "wasn't",
        r"\bwerent\b": "weren't",
        r"\bhasnt\b": "hasn't",
        r"\bhavent\b": "haven't",
        r"\bhadnt\b": "hadn't",
        r"\bwouldnt\b": "wouldn't",
        r"\bcouldnt\b": "couldn't",
        r"\bshouldnt\b": "shouldn't",
        r"\bcant\b": "can't",
        r"\bwont\b": "won't",
        r"\bwheres\b": "where's",
        r"\bwhats\b": "what's",
        r"\bthats\b": "that's",
        r"\bim\b": "i'm",
        r"\bive\b": "i've",
        r"\byoure\b": "you're",
    }
    # Single regex pass so replacements do not re-trigger later patterns.
    rx = re.compile(
        r"\b(" + "|".join(k[2:-2] for k in table) + r")\b",
        re.IGNORECASE,
    )
    lookup = {k[2:-2]: v for k, v in table.items()}

    def _repl(m: re.Match) -> str:
        word = m.group(1)
        fixed = lookup[word.lower()]
        # Preserve capitalisation of the first character if the input had it.
        if word[:1].isupper():
            fixed = fixed[:1].upper() + fixed[1:]
        return fixed

    return rx.sub(lambda m: _repl(m), text)


def _fix_whitespace_and_unicode(text: str) -> str:
    """Curly quote/dash normalization and whitespace collapse (no punctuation drop)."""

    t = text.replace("\u2019", "'").replace("\u2018", "'")
    t = t.replace("\u2013", "-").replace("\u2014", "-")
    t = re.sub(r"[ \t\r\f\v]+", " ", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip()


_RULES: tuple[Rule, ...] = (
    Rule(
        "whitespace_unicode",
        "Normalize curly apostrophes/dashes to ASCII and collapse whitespace; strips outer spaces.",
        _fix_whitespace_and_unicode,
    ),
    Rule(
        "contraction_apostrophes",
        "Restore dropped apostrophes in unambiguous contractions (dont/doesnt/didnt/...). "
        "Negation-critical for the parser's don't-patterns.",
        _fix_contract_apostrophes,
    ),
    Rule(
        "rest_room_compound",
        "'rest room' -> 'restroom'. "
        "Does not touch 'rest stop' or 'rest area' (a different category).",
        _phrase_replacer(
            r"\brest[ ]+rooms?\b", "restroom", flags=re.IGNORECASE
        ),
    ),
    Rule(
        "bathroom_compound",
        "Split 'bath room' -> bathroom.",
        _phrase_replacer(r"\bbath[ ]+rooms?\b", "bathroom", flags=re.IGNORECASE),
    ),
    Rule(
        "washroom_compound",
        "Split 'wash room' -> washroom.",
        _phrase_replacer(r"\bwash[ ]+rooms?\b", "washroom", flags=re.IGNORECASE),
    ),
    Rule(
        "too_let_toilet",
        "'too-let' / 'too let' -> toilet.",
        _phrase_replacer(r"\btoo[- ]let\b", "toilet", flags=re.IGNORECASE),
    ),
    Rule(
        "mini_mart_compound",
        "'mini mart' -> 'mini-mart'; measured Vosk split 'minimum art' -> 'mini-mart'.",
        _phrase_replacer(r"\bmini[ ]?mart\b", "mini-mart", flags=re.IGNORECASE),
    ),
    Rule(
        "minimum_art_minimart",
        "'minimum art' -> 'mini-mart' (Vosk compound split of 'mini-mart').",
        _phrase_replacer(r"\bminimum[ ]+art\b", "mini-mart", flags=re.IGNORECASE),
    ),
    Rule(
        "guess_station_gas",
        "'guess station' -> 'gas station' (Vosk homophone for 'gas').",
        _phrase_replacer(r"\bguess[ ]+stations?\b", "gas station", flags=re.IGNORECASE),
    ),
    Rule(
        "guess_after_request_verb_gas",
        "'get/need/nearest/find/... guess' -> '... gas' (homophone in a fuel-request context). "
        "Does not rewrite standalone 'guess' or 'make a guess'.",
        _phrase_replacer(
            r"\b(get|gets|getting|need|needs|want|wants|nearest|find|grab|buy|"
            r"out of|ran out of|for|with)\s+guess\b",
            r"\1 gas",
            flags=re.IGNORECASE,
        ),
    ),
    Rule(
        "just_guess_ending_gas",
        "Sentence-final 'just guess' -> 'just gas' (matches measured 'we don't need a restroom just guess').",
        _phrase_replacer(
            r"\bjust[ ]+guess\b(?=[ ]*(?:$|[.,!?;]))",
            "just gas",
            flags=re.IGNORECASE,
        ),
    ),
    Rule(
        "be_for_before_temporal",
        "'be for <clock/noon/...>' -> 'before ...' (Vosk split of before). "
        "Does not rewrite 'be for lunch/dinner'.",
        _phrase_replacer(
            r"\bbe[ ]+for(?=[ ]+(?:\d{1,2}(?::\d{2})?[ ]*(?:am|pm)\b|"
            r"one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
            r"noon|midday|morning|afternoon|evening|night)\b)",
            "before",
            flags=re.IGNORECASE,
        ),
    ),
    Rule(
        "comes_be_for_before",
        "'comes be for' -> 'comes before' (split of 'before').",
        _phrase_replacer(r"\bcomes[ ]+be[ ]+for\b", "comes before", flags=re.IGNORECASE),
    ),
    Rule(
        "a_head_ahead",
        "Trailing/prepositional 'a head' -> 'ahead' (Vosk split of ahead). "
        "Does not rewrite 'a head injury' / 'a head start'.",
        _phrase_replacer(
            r"\ba[ ]+head\b(?=[ ]*(?:$|[.,!?;]|\b(?:and|then|without|on|in|near|"
            r"before|after|within)\b))",
            "ahead",
            flags=re.IGNORECASE,
        ),
    ),
    Rule(
        "with_and_within",
        "'with and' / 'with in' before a number -> 'within' (measured Vosk corruption of 'within').",
        _phrase_replacer(
            r"\bwith[ ]+(?:and|in)(?=[ ]+(?:\d|zero|one|two|three|four|five|six|"
            r"seven|eight|nine|ten|twenty|thirty|forty|fifty|sixty|ninety|half)\b)",
            "within",
            flags=re.IGNORECASE,
        ),
    ),
    Rule(
        "eye_five_interstate",
        "Spelled-out highway name 'eye five' / 'i five' / 'eye 5' / 'i 5' -> 'I-5'.",
        _phrase_replacer(
            r"\b(?:eye|i)[ ]+five\b|\b(?:eye|i)[ ]+5\b",
            "I-5",
            flags=re.IGNORECASE,
        ),
    ),
    Rule(
        "next_stuff_stop",
        "'next stuff' -> 'next stop' (measured Vosk substitution stop -> stuff).",
        _phrase_replacer(r"\bnext[ ]+stuff\b", "next stop", flags=re.IGNORECASE),
    ),
    Rule(
        "gas_stuff_stop",
        "'gas stuff' -> 'gas stop' (measured Vosk substitution stop -> stuff).",
        _phrase_replacer(r"\bgas[ ]+stuff\b", "gas stop", flags=re.IGNORECASE),
    ),
    Rule(
        "food_stamp_stop",
        "'food stamp' -> 'food stop' (measured Vosk substitution stop -> stamp).",
        _phrase_replacer(r"\bfood[ ]+stamp\b", "food stop", flags=re.IGNORECASE),
    ),
    Rule(
        "coffee_chop_shop",
        "'coffee chop' -> 'coffee shop' (measured Vosk substitution).",
        _phrase_replacer(r"\bcoffee[ ]+chops?\b", "coffee shop", flags=re.IGNORECASE),
    ),
    Rule(
        "refeel_refuel",
        "'refeel' -> 'refuel' (nonword Vosk corruption).",
        _phrase_replacer(r"\brefeel\b", "refuel", flags=re.IGNORECASE),
    ),
    Rule(
        "hear_here_context",
        "'around/over/right/from/come hear' -> '... here' (context-restricted homophone). "
        "Does not rewrite 'hear me' / 'I can hear'.",
        _phrase_replacer(
            r"\b(around|over|right|from|come|get|bring)[ ]+hear\b",
            r"\1 here",
            flags=re.IGNORECASE,
        ),
    ),
    Rule(
        "ware_where_context",
        "'ware we/can/I/you...' -> 'where ...' (context-restricted homophone). "
        "Does not rewrite 'software' or 'warehouse' (word boundaries).",
        _phrase_replacer(
            r"\bware(?=[ ]+(?:we|i|you|they|he|she|can|could|is|are|was|were|"
            r"the|a|an|to|do|does|did|will|would|should)\b)",
            "where",
            flags=re.IGNORECASE,
        ),
    ),
    Rule(
        "minuets_minutes",
        "'minuets' -> 'minutes' (homophone, non-driving sense ignored).",
        _phrase_replacer(r"\bminuets\b", "minutes", flags=re.IGNORECASE),
    ),
    Rule(
        "minits_mins_minutes",
        "'minits' / 'minuts' -> 'minutes' (nonword Vosk corruption).",
        _phrase_replacer(r"\bmin(?:its|uts)\b", "minutes", flags=re.IGNORECASE),
    ),
    Rule(
        "every_to_two",
        "'every to hours/minutes' -> 'every two hours/minutes' (Vosk two -> to).",
        _phrase_replacer(
            r"\bevery[ ]+to[ ]+(hours?|minutes?|mins?|days?)\b",
            r"every two \1",
            flags=re.IGNORECASE,
        ),
    ),
    Rule(
        "know_restroom_no",
        "'know restroom needed/required/necessary' -> 'no restroom needed...' "
        "(measured loss of negation cue). Does not rewrite other 'know'.",
        _phrase_replacer(
            r"\bknow[ ]+restroom[ ]+(needed|required|necessary)\b",
            r"no restroom \1",
            flags=re.IGNORECASE,
        ),
    ),
    Rule(
        "from_know_from_now",
        "'from know' -> 'from now' (measured Vosk homophone in preference request).",
        _phrase_replacer(r"\bfrom[ ]+know\b", "from now", flags=re.IGNORECASE),
    ),
    Rule(
        "negation_clause_comma",
        "Restore a missing comma between a negated clause and the following positive "
        "request ('we don't need a restroom just gas' -> '... restroom, just gas'), "
        "so the parser's negation span stops at the clause boundary. Only fires when "
        "an explicit negated object is followed by a clause starter (just/instead/we/find/...).",
        _phrase_replacer(
            r"\b((?:don't|do not|doesn't|never)[ ]+(?:need|want|require)\b"
            r"[^,.;]*?\b(?:restroom|bathroom|toilet|washroom|coffee|parking|"
            r"vegetarian|vegan)\b)"
            r"(?=[ ]+(?:just|instead|find|get|give|pick|look|we|i|us|need|want)\b)",
            r"\1,",
            flags=re.IGNORECASE,
        ),
    ),
    Rule(
        "negation_not_looking_comma",
        "Restore a missing comma after 'not looking for <object>' before the next "
        "positive clause ('not looking for parking we need gas' -> '... parking, we need gas').",
        _phrase_replacer(
            r"\b((?:not|isn't|aren't)[ ]+(?:looking[ ]+for|interested[ ]+in|after)\b"
            r"[^,.;]*?\b(?:parking|coffee|food|gas|fuel|restroom|bathroom|"
            r"restaurant|snacks?)\b)"
            r"(?=[ ]+(?:just|instead|find|get|give|pick|look|we|i|us|need|want)\b)",
            r"\1,",
            flags=re.IGNORECASE,
        ),
    ),
    Rule(
        "comming_coming",
        "'comming' -> 'coming' (nonword spelling corruption).",
        _phrase_replacer(r"\bcomming\b", "coming", flags=re.IGNORECASE),
    ),
    Rule(
        "take_a_brake_break",
        "'take a brake' -> 'take a break' (context-restricted homophone; leaves vehicle 'brake').",
        _phrase_replacer(r"\btake[ ]+a[ ]+brake\b", "take a break", flags=re.IGNORECASE),
    ),
    Rule(
        "exxit_exit",
        "'exxit(s)' -> 'exit(s)' (nonword spelling corruption).",
        lambda text: re.sub(
            r"\bexxit(s?)\b",
            lambda m: "exit" + m.group(1),
            text,
            flags=re.IGNORECASE,
        ),
    ),
    Rule(
        "root_route_context",
        "'along/on/off the root' -> '... the route' (context-restricted homophone).",
        _phrase_replacer(
            r"\b(along|on|off|down)[ ]+the[ ]+root\b",
            r"\1 the route",
            flags=re.IGNORECASE,
        ),
    ),
    Rule(
        "opshuns_options",
        "'opshuns' -> 'options' (nonword phonetic corruption).",
        _phrase_replacer(r"\bopshuns\b", "options", flags=re.IGNORECASE),
    ),
    Rule(
        "ellectric_electric",
        "'ellectric' -> 'electric' (nonword spelling corruption).",
        _phrase_replacer(r"\bellectric\b", "electric", flags=re.IGNORECASE),
    ),
)


def list_rules() -> list[dict[str, str]]:
    """Return metadata for every rule, in application order."""
    return [{"name": r.name, "description": r.description} for r in _RULES]


def normalize_transcript(
    text: str,
    *,
    disabled_rules: Iterable[str] | None = None,
) -> str:
    """Normalize an offline STT transcript deterministically.

    Parameters
    ----------
    text:
        Raw transcript string. ``None`` or empty input returns ``""``.
    disabled_rules:
        Optional iterable of rule names (from :func:`list_rules`) to skip.
        Useful for ablation in benchmarks/tests.

    Returns
    -------
    str
        Normalized transcript. The function is idempotent and leaves normal,
        already-clean sentences untouched apart from outer whitespace/whitespace
        collapsing and curly-quote normalization.
    """

    if not text:
        return ""
    if not isinstance(text, str):
        raise TypeError("normalize_transcript expects str")

    disabled = set(disabled_rules or ())
    unknown = disabled - {r.name for r in _RULES}
    if unknown:
        raise ValueError(f"unknown rule name(s): {', '.join(sorted(unknown))}")

    out = text
    for rule in _RULES:
        if rule.name in disabled:
            continue
        out = rule.apply(out)
    return out

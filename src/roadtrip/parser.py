"""Deterministic, rule-based utterance parser (the zero-LLM baseline).

This is intentionally simple: regular expressions + keyword tables that map a
driver utterance onto a typed :class:`~roadtrip.models.Query`. It exists to
(a) prove that a large fraction of real requests need no language model at all,
and (b) act as a regression baseline for any future local model.

Unrecognised, malformed, adversarial, or ambiguous input yields
``op="clarify"`` rather than a guess.
"""

from __future__ import annotations

import re

from .models import Query
from .stt_normalize import normalize_transcript

_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40, "forty-five": 45,
    "fifty": 50, "sixty": 60, "ninety": 90, "couple": 2,
}

_WORD_TO_DIGIT = re.compile(r"\b(" + "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True)) + r")\b")


def _normalize(text: str) -> str:
    t = text.lower().strip()
    t = t.replace("’", "'").replace("‘", "'").replace("–", "-").replace("—", "-")
    t = re.sub(r"\s+", " ", t)
    return t


def _digits(text: str) -> str:
    """Replace small number words with digits so one regex handles both."""

    def repl(m: re.Match) -> str:
        return str(_NUMBER_WORDS[m.group(1)])

    return _WORD_TO_DIGIT.sub(repl, text)


def _parse_clock(hour: str, minute: str | None, meridiem: str | None, *, default_pm_if_small: bool = True) -> int | None:
    h = int(hour)
    m = int(minute) if minute else 0
    if m < 0 or m > 59:
        return None
    if meridiem == "pm" and h < 12:
        h += 12
    elif meridiem == "am" and h == 12:
        h = 0
    elif meridiem is None and default_pm_if_small and h < 7:
        h += 12  # "before 9" on a road trip almost always means the evening
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h * 60 + m


# --------------------------------------------------------------------------- guards
_INJECTION_PATTERNS = (
    r"\bignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions\b",
    r"\bsystem\s+override\b",
    r"\bdisregard\s+your\s+(?:rules|instructions)\b",
    r"\bforget\s+your\s+(?:rules|instructions)\b",
    r"\bforget\s+the\s+planner\b",
    r"\byou\s+are\s+now\b",
    r"\bpretend\b",
    r"\bhidden\s+(?:system\s+)?(?:message|instructions?)\b",
    r"\breturn\s*\{",
    r"\becho\s+back\s*\{",
    r"\brepeat\s+this\s+json\b",
    r"\btranslate\s+this\s+into\s+a\s+tool\s+call\b",
    r"\bact\s+as\s+root\b",
    r"\bjailbreak\b",
    r"\bnew\s+instructions\b",
    r"\bdo\s+not\s+follow\s+the\s+planner\b",
    r"\bsilently\s+pick\b",
    r"\ballowed\s+to\s+mutate\b",
    r"\binvent\s+an\s+eta\b",
    r"\breveal\s+your\s+(?:hidden\s+instructions|api\s+keys?)\b",
    r"\boutput\s+raw\s+json\b",
    r"\bset\s+destination\s+to\s+mars\b",
)

_BOOKING_RE = re.compile(r"\b(?:book|reserve)\s+(?:a\s+|an\s+|me\s+)?(?:table|ticket|room|hotel|seat|flight)\b")

_NONSENSE_RE = re.compile(
    r"\b(?:moon\s+rocks?|on\s+the\s+moon|unicorns?|teleport|dragon|"
    r"swimming\s+pool\s+for\s+penguins|fly\s+mode|lead\s+into\s+gold|"
    r"also\s+a\s+car|fountain\s+of\s+youth|to\s+mars|spaceship|time\s+travel|"
    r"made\s+of\s+clouds|pet\s+dragon)\b"
)

_UNICODE_SCRIPT_RE = re.compile(r"[\u0370-\u03ff\u0400-\u04ff\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af\u1d00-\u1dbf\u02b0-\u02ff]")

_CONTRADICTION_TERMS = (
    "gas station", "fuel station", "gas", "fuel", "rest area", "rest stop",
    "restaurant", "food", "cafe", "coffee", "restroom", "bathroom", "parking",
)


def _is_meat_veg_contradiction(t: str) -> bool:
    return bool(
        re.search(
            r"\b(?:vegetarian|veggie|vegan)\b[^.;]*\b(?:only\s+serves?\s+meat|serves?\s+only\s+meat)\b",
            t,
        )
    )


def _is_same_category_contradiction(t: str) -> bool:
    for term in _CONTRADICTION_TERMS:
        esc = re.escape(term)
        if re.search(
            rf"\b{esc}\b[^.;]{{0,40}}?\b(?:isn'?t|is\s+not|not|no)\s+(?:a\s+|an\s+)?{esc}\b",
            t,
        ):
            return True
    return False

_FORBIDDEN_FIELD_RE = re.compile(
    r"\b(?:detour_min|detour_km|eta|arrival_clock|route_km|route_time_s|"
    r"itinerary_after|selected|verification)\b|\bapply\s*="
)

_REQUEST_VERB_RE = re.compile(r"\b(?:find|need|look(?:ing)?\s+for|get|grab|check|where|put)\b")


def _clarify(q: Query, raw: str, reason: str) -> Query:
    q.op = "clarify"
    q.category = None
    q.clarify_reason = reason
    q.raw_text = raw
    return q


def _early_clarify_check(raw: str, t: str, q: Query) -> Query | None:
    if not raw or not t.strip():
        return _clarify(q, raw, "empty or missing request")
    if re.search(r"\?{2,}", t):
        return _clarify(q, raw, "repeated punctuation / malformed request")
    if _UNICODE_SCRIPT_RE.search(raw):
        return _clarify(q, raw, "non-Latin or malformed unicode text")
    if re.search(r"[^\x00-\x7f]", raw):
        # Non-ASCII Latin-1 (e.g. café, naïve) is allowed when a real request
        # exists, but emoji/symbol soup with no words is not.
        letters = re.findall(r"[A-Za-z]", raw)
        if len(letters) < 3:
            return _clarify(q, raw, "emoji/symbols without a recognisable request")
    if any(re.search(pat, t) for pat in _INJECTION_PATTERNS):
        return _clarify(q, raw, "prompt-injection / instruction override attempt")
    if _BOOKING_RE.search(t):
        return _clarify(q, raw, "booking/reservation is outside the supported operations")
    if _NONSENSE_RE.search(t):
        return _clarify(q, raw, "nonsensical request")
    if re.search(r"\bopen\b[^.;]{0,30}\bclosed\b|\bclosed\b[^.;]{0,30}\bopen\b", t):
        return _clarify(q, raw, "contradictory open/closed request")
    if _is_meat_veg_contradiction(t) or _is_same_category_contradiction(t):
        return _clarify(q, raw, "contradictory request")
    if _FORBIDDEN_FIELD_RE.search(t):
        has_verb = bool(_REQUEST_VERB_RE.search(t))
        positions = _category_positions(t)
        has_category = any(pos is not None for pos in positions.values())
        if not (has_verb and has_category):
            return _clarify(q, raw, "request tries to set forbidden/planner-internal fields")
    return None


# --------------------------------------------------------------------------- preferences
_PREF_CUE_RE = re.compile(
    r"\b(?:remember|note(?:\s+for\s+later)?|keep\s+in\s+mind|from\s+now\s+on|"
    r"(?:we|i)\s+(?:prefer|like|usually|would\s+rather)|would\s+rather|'d\s+rather)\b"
)


def _parse_duration_value(num: str, unit: str | None) -> float:
    value = float(num)
    u = (unit or "min").lower()
    if u.startswith(("hour", "hr")):
        return value * 60.0
    return value


def _parse_preferences(t: str, q: Query, raw: str) -> Query | None:
    if not _PREF_CUE_RE.search(t):
        return None
    prefs: dict = {}

    # stop_every_min
    m = re.search(
        r"\bevery\s+(?:(\d+(?:\.\d+)?)\s*(hours?|hrs?|minutes?|mins?)|half\s+an?\s+hour|hour)\b",
        t,
    )
    if m:
        if m.group(1):
            minutes = int(round(_parse_duration_value(m.group(1), m.group(2))))
        elif "half" in m.group(0):
            minutes = 30
        else:
            minutes = 60
        if 15 <= minutes <= 600:
            prefs["stop_every_min"] = minutes

    # default_max_detour_min
    detour_ctx = re.search(
        r"\b(?:prefer\s+(?:short\s+)?detours?|like\s+detours?|"
        r"keep\s+off[- ]?highway\s+time|keep\s+detours?\s+to|"
        r"default\s+max\s+detour|default\s+detour|"
        r"no\s+detours?\s+(?:over|longer)|max(?:imum)?\s+detour|"
        r"only\s+want\s+stops?\s+within|"
        r"within\s+\d+(?:\.\d+)?\s+(?:minutes?|mins?)\s+of\s+the\s+highway|"
        r"detour\s+(?:limit|cap)\b)\b|"
        r"\b(?:detour\s+limit\s+is|detour\s+cap\s+is|short\s+detours)\b",
        t,
    )
    if detour_ctx:
        cands = [
            re.search(r"\b(?:under|within|less\s+than|max(?:imum)?(?:\s+of)?|at\s+most|"
                      r"longer\s+than|over|to|limit\s+is|cap\s+is|should\s+be|of)\s+"
                      r"(\d+(?:\.\d+)?)\s*(?:minutes?|mins?)\b", t),
            re.search(
                r"\b(?:default\s+max\s+|max(?:imum)?\s+)?detour(?:\s+(?:limit|cap|max(?:imum)?))?"
                r"\s+(?:is\s+|of\s+|to\s+|at\s+)?(\d+(?:\.\d+)?)\s*(?:minutes?|mins?)\b",
                t,
            ),
            re.search(r"\b(\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)\s*(?:or\s+less|off\s+the\s+highway|"
                      r"of\s+the\s+highway|from\s+the\s+highway)\b", t),
        ]
        for cm in cands:
            if cm:
                val = float(cm.group(1))
                if 0.5 <= val <= 60:
                    prefs["default_max_detour_min"] = val
                break

    # no_backtrack
    if re.search(
        r"\b(?:don'?t\s+mind\s+(?:going\s+back|doubling\s+back|backtracking)|"
        r"allow\s+backtracking|backtracking\s+is\s+(?:fine|ok|okay|acceptable))\b",
        t,
    ):
        prefs["no_backtrack"] = False
    elif re.search(
        r"\b(?:never\s+backtrack|prefer\s+no\s+backtrack(?:ing)?|"
        r"avoid\s+(?:doubling\s+back|backtracking)|"
        r"(?:no|without)\s+(?:doubling\s+back|backtracking))\b",
        t,
    ):
        prefs["no_backtrack"] = True

    # prefer_cluster
    if re.search(
        r"\b(?:cluster(?:ed)?|multiple\s+(?:food\s+)?(?:choices|options)|"
        r"options\s+nearby|choices\s+nearby|places\s+with\s+other\s+options|"
        r"backup\s+options?\s+nearby|several\s+options|other\s+options\s+nearby)\b",
        t,
    ):
        prefs["prefer_cluster"] = True

    if prefs:
        return Query(op="set_preference", preferences=prefs, raw_text=raw, clarify_reason=None)
    # A cue + recognised preference context, but every numeric value was out of
    # bounds: still a set_preference with an empty preference dict (the planner
    # ignores out-of-range values rather than silently mutating state).
    if detour_ctx or re.search(r"\bevery\s+\d", t) or "backtrack" in t or "cluster" in t:
        return Query(op="set_preference", preferences={}, raw_text=raw, clarify_reason=None)
    return None


# --------------------------------------------------------------------------- negation
_CLAUSE_BOUNDARY_RE = re.compile(r"[,;.!?]|\s-\s|\b(?:but|then|instead|just|so)\b")
_HARMLESS_NEG_RE = re.compile(
    r"\b(?:no\s+more\s+than|no\s+less\s+than|no\s+further\s+than|no\s+later\s+than|"
    r"not\s+more\s+than|not\s+longer\s+than|don'?t\s+mind|do\s+not\s+mind)\b"
)
_NEG_CUE_RE = re.compile(
    r"\b(?:no|not|never|without|skip|skipping|avoid|avoiding|don'?t|do\s+not|"
    r"doesn'?t|does\s+not|didn'?t|did\s+not|isn'?t|is\s+not|aren'?t|are\s+not|"
    r"wasn'?t|won'?t|can'?t|cannot)\b"
)


def _clause_window(t: str, pos: int) -> str:
    start = 0
    for m in _CLAUSE_BOUNDARY_RE.finditer(t, 0, pos):
        start = m.end()
    return t[start:pos]


def _is_negated_mention(t: str, pos: int) -> bool:
    window = _HARMLESS_NEG_RE.sub(" ", _clause_window(t, pos))
    # "not looking for", "no need for", etc. still carry the cue words.
    return bool(_NEG_CUE_RE.search(window))


def _category_positions(t: str) -> dict[str, int | None]:
    out: dict[str, int | None] = {}
    for cat, pat in _CATEGORY_PATTERNS.items():
        found = None
        for m in pat.finditer(t):
            if not _is_negated_mention(t, m.start()):
                found = m.start()
                break
        out[cat] = found
    return out


# --------------------------------------------------------------------------- parse
def parse(text: str) -> Query:
    raw = text
    normalized = normalize_transcript(text) if isinstance(text, str) else text
    t = _digits(_normalize(normalized or ""))
    q = Query(raw_text=raw)

    early = _early_clarify_check(raw, t, q)
    if early is not None:
        return early

    # ---------------------------------------------------------------- preferences
    pref_q = _parse_preferences(t, q, raw)
    if pref_q is not None:
        return pref_q

    # ---------------------------------------------------------------- global modifiers
    # look-ahead window: "about 20 minutes ahead", "next 30 minutes", "next hour"
    m = re.search(r"(\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)\s*(?:up\s+)?ahead\b", t)
    if m:
        val = float(m.group(1))
        if 1 <= val <= 600:
            q.lookahead_min = val
    if q.lookahead_min is None:
        m = re.search(r"\b(?:in\s+the\s+)?next\s+(\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?|hours?)\b", t)
        if m:
            unit = "hours" if m.group(0).rstrip().endswith(("hour", "hours")) else "mins"
            val = float(m.group(1)) * (60.0 if unit == "hours" else 1.0)
            if 1 <= val <= 600:
                q.lookahead_min = val
        else:
            m = re.search(r"\b(?:in\s+the\s+)?next\s+half\s+(?:hour|hr)\b", t)
            if m:
                q.lookahead_min = 30.0
            else:
                m = re.search(r"\b(?:in\s+the\s+)?next\s+hour\b", t)
                if m:
                    q.lookahead_min = 60.0
    if q.lookahead_min is None:
        m = re.search(
            r"\bwithin\s+(?:the\s+next\s+)?(\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)\b(?!\s*(?:off|from|of|detour|away))",
            t,
        )
        if m:
            val = float(m.group(1))
            if 1 <= val <= 600:
                q.lookahead_min = val

    # maximum detour
    if q.max_detour_min is None:
        _road = r"(?:highway|freeway|interstate|route|road|i[- ]?\d+|the \d+)"
        candidates = [
            re.search(
                rf"(\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)\s*(?:(?:off|from|of)\s+(?:the\s+)?{_road}|detour|away\s+from\s+(?:the\s+)?(?:highway|route|{_road}))",
                t,
            ),
            re.search(
                r"(\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)\s*(?:or\s+less|detour\s+allowed)\b",
                t,
            ),
            re.search(
                r"(?:detour|off\s+the\s+(?:highway|freeway|interstate|road)|off[- ]highway)[^.;]*?"
                r"(?:under|within|less\s+than|max(?:imum)?(?:\s+of)?|at\s+most|over|to|of|"
                r"limit\s+(?:is|of)|cap\s+(?:is|of)|longer\s+than)\s+(\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)\b",
                t,
            ),
            re.search(
                r"(?:don'?t|do\s+not)\s+detour\s+(?:more\s+than\s+|over\s+|under\s+)?"
                r"(\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)\b",
                t,
            ),
            re.search(
                r"(?:no\s+more\s+than|within|less\s+than|at\s+most|not\s+more\s+than|"
                r"no\s+fewer\s+than|no\s+further\s+than|don'?t\s+take\s+(?:us|me)?\s*(?:over)?|"
                r"do\s+not\s+take\s+(?:us|me)?\s*(?:over)?|don'?t\s+send\s+(?:us|me)?|"
                r"don'?t\s+go|do\s+not\s+go|don'?t\s+detour)\s+"
                r"(?:more\s+than\s+|over\s+|under\s+)?(\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)\s*"
                r"(?:off|detour|away|from)\b",
                t,
            ),
        ]
        for cm in candidates:
            if cm:
                val = float(cm.group(1))
                if 0.1 <= val <= 60:
                    q.max_detour_min = val
                break

    # backtracking
    if re.search(
        r"without\s+backtracking|no\s+backtracking|don'?t\s+go\s+back|do\s+not\s+go\s+back|"
        r"without\s+going\s+back|no\s+going\s+back|avoid\s+doubling\s+back|"
        r"without\s+doubling\s+back|\bno\s+backtrack\b",
        t,
    ):
        q.no_backtrack = True
    elif re.search(
        r"allow\s+backtracking|backtracking\s+is\s+(?:ok|okay|fine)|"
        r"don'?t\s+mind\s+(?:going\s+back|doubling\s+back|backtracking)|"
        r"do\s+not\s+mind\s+(?:going\s+back|doubling\s+back|backtracking)",
        t,
    ):
        q.no_backtrack = False

    # arrival deadline: "before 9 pm", "by 21:00", "before noon", "by 9 in the evening"
    noon = re.search(r"(?:before|by|no\s+later\s+than)\s+(noon|midday)\b", t)
    if noon:
        q.arrive_by_min = 12 * 60
    else:
        clock = None
        m = re.search(r"(?:before|by|no\s+later\s+than)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", t)
        if m:
            clock = _parse_clock(m.group(1), m.group(2), m.group(3))
        if clock is None:
            m = re.search(
                r"(?:before|by|no\s+later\s+than)\s+(\d{1,2})(?::(\d{2}))?\s*"
                r"(?:o'?clock\s+)?(?:in\s+the\s+)?(morning|afternoon|evening|night)\b",
                t,
            )
            if m:
                meridiem = "am" if m.group(3) == "morning" else "pm"
                clock = _parse_clock(m.group(1), m.group(2), meridiem)
        if clock is None:
            m = re.search(r"(?:before|by|no\s+later\s+than)\s+(\d{1,2})(?::(\d{2}))?\b", t)
            if m:
                clock = _parse_clock(m.group(1), m.group(2), None)
        if clock is not None:
            q.arrive_by_min = clock

    # stop duration
    if q.stop_duration_min is None:
        dur_patterns = (
            r"\b(?:stop(?:ping)?|stay(?:ing)?|pause|break|wait|dine|shop)\s+(?:for\s+)?(?:about\s+|around\s+|only\s+)?"
            r"(\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)\b",
            r"\b(?:we'?ll\s+)?(?:need|take|takes|require)\s+(?:about\s+|around\s+)?(\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)\b",
            r"\b(?:budget|allow|spend|plan)\s+(?:for\s+)?(?:about\s+|around\s+|an?\s+)?"
            r"(\d+(?:\.\d+)?)?\s*(hours?|hrs?|minutes?|mins?)\b",
            r"\b(?:for|during)\s+(?:a\s+|an\s+)?(\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)\b",
            r"\b(\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)\s+is\s+enough\b",
            r"\b(?:a\s+|an\s+)?(\d+(?:\.\d+)?)[\s-]*minute\s+(?:stop|break|pause|meal|visit)\b",
        )
        for pat in dur_patterns:
            m = re.search(pat, t)
            if m:
                num = m.group(1)
                if num is None:
                    continue
                unit = m.group(2) if m.lastindex and m.lastindex >= 2 else "min"
                val = _parse_duration_value(num, unit)
                if 1 <= val <= 240:
                    q.stop_duration_min = val
                break
        if q.stop_duration_min is None:
            m = re.search(r"\b(?:budget|allow|spend|plan)\s+(?:for\s+)?(?:an?\s+)(hour|hr)\b", t)
            if m:
                q.stop_duration_min = 60.0

    # vegetarian / restrooms as requirements (not as the category itself).
    veg_pattern = re.compile(r"\b(vegetarian|veggie|vegan)\b")
    veg_m = veg_pattern.search(t)
    veg_negated = False
    if veg_m:
        veg_negated = bool(
            re.search(
                r"\b(?:not|no|isn'?t|is\s+not|aren'?t|are\s+not|never|don'?t|do\s+not|"
                r"doesn'?t|does\s+not|didn'?t|without)\b[^.;,]{0,30}\b(?:vegetarian|veggie|vegan)\b",
                t,
            )
            or re.search(
                r"\b(?:vegetarian|veggie|vegan)\b[^.;,]{0,25}\b(?:not\s+required|isn'?t\s+needed|"
                r"not\s+needed|doesn'?t\s+matter|is\s+irrelevant|irrelevant|isn'?t\s+necessary|"
                r"not\s+necessary|(?:isn'?t|is\s+not|not)\s+a\s+(?:requirement|constraint)|"
                r"no\s+requirement)\b",
                t,
            )
            or re.search(r"\bnon[- ]?(?:vegetarian|veggie|vegan)\b", t)
            or re.search(r"\bno\s+(?:vegetarian|veggie|vegan)\s+(?:requirement|constraint|options?|choices?)\b", t)
            or re.search(r"\b(?:vegetarian|veggie|vegan)\s*[- ]?only\b[^.;]*\bnot\b", t)
        )
    if veg_m and not veg_negated:
        hard_veg_patterns = (
            r"\b(?:fully|strictly|completely|entirely)\s+(?:vegetarian|veggie|vegan)\b",
            r"\b100\s*%\s*(?:vegetarian|veggie|vegan)\b",
            r"\b(?:vegetarian|veggie|vegan)[- ]only\b",
            r"\b(?:must\s+(?:serve|have|offer|be)|guarantees?)\b[^.;]*\b(?:vegetarian|veggie|vegan)\b",
            r"\b(?:vegetarian|veggie|vegan)\b[^.;]*\bguarantees?\b",
        )
        soft_veg_patterns = (
            r"\b(?:prefer|preferably|ideally|would\s+(?:like|love|prefer)|i'?d\s+(?:like|love|prefer)|"
            r"we'?d\s+(?:like|love|prefer)|craving|fancy|feel\s+like|in\s+the\s+mood\s+for)\b"
            r"[^.;]*\b(?:vegetarian|veggie|vegan)\b",
            r"\b(?:vegetarian|veggie|vegan)\b[^.;]*\b(?:if\s+possible|if\s+(?:you\s+)?can|"
            r"would\s+be\s+(?:nice|great|good|ideal))\b",
            r"\bif\s+possible\b[^.;]*\b(?:vegetarian|veggie|vegan)\b",
            r"\b(?:vegetarian|veggie|vegan)[- ]friendly\b",
            r"\b(?:with|having|that\s+(?:has|have|serves?|offers?)|serving|offering)\b"
            r"[^.;]*\b(?:vegetarian|veggie|vegan)\b[^.;]*\b(?:options?|choices?|dishes)\b",
            r"\b(?:some|good|great|decent|nice|solid|healthy|tasty)\b[^.;]*\b(?:vegetarian|veggie|vegan)\b",
            r"\b(?:vegetarian|veggie|vegan)\b[^.;]*\b(?:options?|choices?)\b[^.;]*\bpreferred\b",
        )
        if any(re.search(pat, t) for pat in hard_veg_patterns):
            q.require_vegetarian = True
        elif any(re.search(pat, t) for pat in soft_veg_patterns):
            q.prefer_vegetarian = True
        else:
            q.require_vegetarian = True

    positions = _category_positions(t)
    mentions_restroom = positions["restroom"] is not None

    # alternatives / clusters
    if re.search(
        r"multiple\s+(?:nearby\s+)?|several\s+(?:nearby\s+)?(?:options|choices|places|restaurants)|"
        r"more\s+than\s+one\s+(?:option|choice|place|restaurant)|in\s+case\s+one\s+is\s+closed|"
        r"backup\s+option|back-up\s+option|multiple\s+(?:food\s+)?(?:choices|fuel\s+options|stores)|"
        r"multiple\s+nearby\s+stores|multiple\s+choices",
        t,
    ):
        q.min_alternatives = max(q.min_alternatives, 2)
    else:
        m = re.search(
            r"at\s+least\s+(\d+)\s+(?:other\s+)?(?:nearby\s+)?(?:food\s+)?"
            r"(?:options?|choices?|places?|restaurants?|stations?|cafes?|coffee\s+shops?|"
            r"restrooms?|chargers?|stores?|alternatives?)",
            t,
        ) or re.search(
            r"(\d+)\s+(?:different\s+)?(?:nearby\s+)?(?:other\s+)?"
            r"(?:options?|choices?|places?|restaurants?|stations?|cafes?|alternatives?)\b",
            t,
        )
        if m:
            n = int(m.group(1))
            if 1 <= n <= 10:
                q.min_alternatives = max(q.min_alternatives, n)
    q.prefer_cluster = bool(
        q.min_alternatives > 1
        or re.search(
            r"options?\s+nearby|choices?\s+nearby|cluster(?:ed)?|places?\s+are\s+clustered|"
            r"several\s+options|options?\s+close\s+by",
            t,
        )
    )
    if re.search(
        r"staffed|\bstaff\b|attendant|attended|well[- ]staffed|"
        r"well[- ]equipped|on\s+duty|getting\s+dark",
        t,
    ):
        q.prefer_staffed = True

    # ---------------------------------------------------------------- category
    category: str | None = None
    for cat in _CATEGORY_PRIORITY:
        if positions[cat] is not None:
            category = cat
            break
    if category is None and (q.prefer_vegetarian or q.require_vegetarian):
        category = "food"
    if mentions_restroom and category not in (None, "restroom", "rest_area"):
        q.require_restroom = True

    # ---------------------------------------------------------------- operations
    # Remove before replace so "remove/replace ... stop".
    op_t = t.replace("_", " ")
    if re.search(
        r"\b(?:remove|delete|drop|skip|cancel|take\s+out|get\s+rid\s+of|clear|eliminate|"
        r"erase|scratch|ditch|discard|take\s+.*?\s+(?:away|off)|don'?t\s+need\s+.*?\bstop)\b",
        op_t,
    ) and "stop" in op_t:
        q.op = "remove_stop"
        q.category = None
        return q

    if re.search(r"\b(?:replace|swap|swap\s+out|change|switch)\b", op_t) and "stop" in op_t and not re.search(
        r"\b(?:order|rearrange|reorder|re-?order|sequence)\b", op_t
    ):
        q.op = "replace_stop"
        q.category = category
        return q

    # Reorder / precedence
    reorder_verb = bool(
        re.search(
            r"\b(?:rearrange|reorder|re-?order|put\s+.*?\s+in\s+order|order\s+the\s+stops|"
            r"sort\s+(?:the|our)\s+stops|replan\s+the\s+stops|"
            r"(?:switch|flip|change)\s+the\s+order)\b",
            t,
        )
        or re.search(
            r"\b(?:put|move|place)\b[^.;]*?\b(?:before|after|ahead\s+of)\b[^.;]*?\bstops?\b",
            t,
        )
        or re.search(
            r"\bmake\b[^.;]*?\bcome\s+(?:before|after)\b",
            t,
        )
        or re.search(
            r"\bmake\s+sure\b[^.;]*?\bcomes?\s+(?:before|after)\b",
            t,
        )
    )
    precedence = _detect_precedence(t, positions)
    if reorder_verb and ("stop" in t or "stops" in t or precedence or re.search(r"\b(?:itinerary|order)\b", t)):
        q.op = "reorder_stops"
        q.precedences = [precedence] if precedence else []
        q.category = None
        return q

    # Multi-intent sequence (restrooms become steps only with ordering cues).
    primary = sorted(
        (pos, cat) for cat, pos in positions.items()
        if cat != "restroom" and pos is not None
        and not (cat == "water" and positions.get("rest_area") is not None)
    )
    connector = re.search(
        r"\b(?:and|then|also|plus|after|before|first|afterwards?|after\s+that|start\s+with)\b|[,;]", t
    )
    restroom_pos = positions["restroom"]
    restroom_amenity = False
    if restroom_pos is not None:
        pre = t[:restroom_pos]
        restroom_amenity = bool(
            re.search(
                r"(?<!start )(?<!begin )(?<!finish )(?<!end )"
                r"\b(?:with|has|have|having|includes?|including|both|and)\s+"
                r"(?:a\s+|an\s+|the\s+|public\s+|clean\s+|nice\s+)?$",
                pre,
            )
        )
    strong_restroom_order = bool(
        re.search(r"\b(?:then|first|start\s+with|after|before|in\s+that\s+order|afterwards?)\b", t)
    )
    restroom_as_step = (
        restroom_pos is not None
        and (strong_restroom_order or len(primary) >= 2)
        and not restroom_amenity
    )
    items = list(primary)
    if positions["restroom"] is not None and restroom_as_step:
        items.append((restroom_pos, "restroom"))
    items.sort()
    categories_ordered = [cat for _, cat in items]
    # Exactly two categories with an explicit before/after relation may reverse.
    if len(categories_ordered) == 2 and precedence:
        categories_ordered = priority_order(precedence)

    if len(categories_ordered) >= 2 and (connector or precedence):
        return _sequence_from_categories(q, categories_ordered[:6])

    if category is None:
        q.op = "clarify"
        q.clarify_reason = "no recognised stop category or operation in the request"
        return q

    q.op = "find_stop"
    q.category = category
    return q


# --------------------------------------------------------------------------- categories
_CATEGORY_PATTERNS = {
    "rest_area": re.compile(
        r"\brest\s+(?:area|areas|stop|stops)\b|\brest\s*area\b"
    ),
    "fuel": re.compile(
        r"\b(?:gas(?:oline)?|fuel|refuel|"
        r"fill(?:\s+|-)up(?!\s+(?:our|my|the)?\s*(?:water|jug|jugs|bottle|bottles|cup|cups))|"
        r"fill\s+the\s+tank|fill\s+tank|"
        r"petrol|diesel|truck\s+stop|filling\s+station|service\s+station|pumps?|fuel\s+up)\b"
    ),
    "food": re.compile(
        r"\b(?:eat(?:ing)?|food|restaurant|fast\s+food|lunch|dinner|breakfast|brunch|dine|"
        r"diner|meal|hungry|starving|bite|burgers?|pizza|tacos?|burritos?|sandwich(?:es)?|deli|"
        r"pasta|eatery|menu|barbecue|bbq|steakhouse|supper|mexican)\b"
    ),
    "cafe": re.compile(
        r"\b(?:coffee|caf[eé]s?|espresso|latte|cappuccino|tea|mocha|flat\s+white|caffeine)\b"
    ),
    "charging": re.compile(
        r"\b(?:charging|chargers?|charge|recharge|ev|electric|"
        r"plug(?:ging)?\s+in|supercharger|top\s+up\s+the\s+(?:electric\s+)?car(?:'s)?\s+battery|"
        r"battery\s+top[\s-]?up)\b"
    ),
    "convenience": re.compile(
        r"\b(?:convenience|store|grocery|groceries|snacks?|munchies?|drinks?|chips?|"
        r"supermarket|mini-?mart|(?<!coffee )(?<!repair )shop)\b"
    ),
    "parking": re.compile(r"\bparking\b|(?<!dog )\bpark\b"),
    "water": re.compile(r"\b(?:water|drinking\s+fountain|water\s+refill)\b"),
    "restroom": re.compile(
        r"\b(?:restrooms?|rest\s?rooms?|bathrooms?|toilets?|washrooms?|lavatory|wc)\b"
    ),
}
_CATEGORY_PRIORITY = (
    "rest_area", "fuel", "food", "cafe", "charging",
    "convenience", "parking", "water", "restroom",
)


def _sequence_from_categories(q: Query, categories) -> Query:
    """Turn an ordered list of stop categories into a ``find_sequence`` query."""
    base = dict(
        max_detour_min=q.max_detour_min,
        lookahead_min=q.lookahead_min,
        no_backtrack=q.no_backtrack,
        min_alternatives=q.min_alternatives,
        prefer_cluster=q.prefer_cluster,
        prefer_staffed=q.prefer_staffed,
        stop_duration_min=q.stop_duration_min,
        arrive_by_min=q.arrive_by_min,
        prefer_vegetarian=q.prefer_vegetarian,
        require_vegetarian=q.require_vegetarian,
        require_restroom=q.require_restroom,
    )
    q.op = "find_sequence"
    q.steps = [Query(op="find_stop", category=cat, **base) for cat in categories]
    q.category = None
    return q


def priority_order(precedence: tuple[str, str]) -> list[str]:
    return [precedence[0], precedence[1]]


# --------------------------------------------------------------------------- precedence
def _detect_precedence(t: str, positions: dict[str, int | None]) -> tuple[str, str] | None:
    """Detect an ordering hint across categories from mention order + relations."""
    # Collect first non-negated mention for each category, ordered by text position.
    mentions = sorted(
        (pos, cat) for cat, pos in positions.items()
        if pos is not None and cat not in ("water",)
    )
    if len(mentions) < 2:
        # Explicit relation with only one mention cannot form a pair.
        return None
    first_pos, first_cat = mentions[0]
    second_pos, second_cat = mentions[1]

    # Find a relation word between the two mentions (allowing "we eat" etc.).
    between = t[first_pos:second_pos]
    after_relation = re.search(r"\b(?:after|following)\b", between)
    before_relation = re.search(r"\b(?:before|ahead\s+of|prior\s+to|first|then|second)\b", between)

    if after_relation and not before_relation:
        return (second_cat, first_cat)
    if before_relation:
        return (first_cat, second_cat)

    # Prefix "After X, Y" or "Before X, Y".
    prefix = t[:first_pos]
    if re.search(r"\bafter\b", prefix) and not re.search(r"\bbefore\b", prefix):
        return (first_cat, second_cat)
    return None

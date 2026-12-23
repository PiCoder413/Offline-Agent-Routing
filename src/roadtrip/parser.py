"""Deterministic, rule-based utterance parser (the zero-LLM baseline).

This is intentionally simple: regular expressions + keyword tables that map a
driver utterance onto a typed :class:`~roadtrip.models.Query`. It exists to
(a) prove that a large fraction of real requests need no language model at all,
and (b) act as a regression baseline for any future local model.

Unrecognised or ambiguous input yields ``op="clarify"`` rather than a guess.
"""

from __future__ import annotations

import re

from .models import Query

_NUMBER_WORDS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40, "forty-five": 45,
    "fifty": 50, "sixty": 60, "ninety": 90, "couple": 2, "several": 3,
}

_WORD_TO_DIGIT = re.compile(r"\b(" + "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True)) + r")\b")


def _normalize(text: str) -> str:
    t = text.lower().strip()
    t = t.replace("’", "'").replace("–", "-").replace("—", "-")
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
    if meridiem == "pm" and h < 12:
        h += 12
    elif meridiem == "am" and h == 12:
        h = 0
    elif meridiem is None and default_pm_if_small and h < 7:
        h += 12  # "before 9" on a road trip almost always means the evening
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return h * 60 + m


def parse(text: str) -> Query:
    raw = text
    t = _digits(_normalize(text))
    q = Query(raw_text=raw)

    # ---------------------------------------------------------------- preferences
    remembers_pref = bool(re.search(
        r"\b(?:remember|note|keep in mind|from now on)\b|"
        r"\b(?:we|i)\s+(?:prefer|like|want|need|usually)\b",
        t,
    ))
    if remembers_pref:
        m = re.search(
            r"\b(?:stop(?:ping|s)?|breaks?|rests?)\b[^.;]{0,25}?\bevery\s+"
            r"(\d+(?:\.\d+)?)[\s-]*(hours?|hrs?|minutes?|mins?)\b",
            t,
        )
        if m:
            value = float(m.group(1))
            unit = m.group(2)
            minutes = int(round(value * 60)) if unit.startswith(("hour", "hr")) else int(round(value))
            return Query(op="set_preference", preferences={"stop_every_min": minutes}, raw_text=raw)

    # ---------------------------------------------------------------- global modifiers
    # look-ahead window: "about 20 minutes ahead", "20 min ahead", "next 30 minutes"
    m = re.search(r"(\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)\s*ahead", t)
    if m:
        q.lookahead_min = float(m.group(1))
    else:
        m = re.search(r"next (\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)", t)
        if m:
            q.lookahead_min = float(m.group(1))

    # maximum detour: "no more than 5 minutes off the highway" / "within 5 min detour"
    _road = r"(?:highway|freeway|interstate|route|road|i[- ]?\d+|the \d+)"
    m = re.search(
        rf"(\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)\s*(?:(?:off|from|of)\s+(?:the\s+)?{_road}|detour|away from (?:the )?(?:highway|route|{_road}))",
        t,
    )
    if m:
        q.max_detour_min = float(m.group(1))
    else:
        m = re.search(rf"(?:detour|off the (?:highway|freeway|interstate|road))[^.;]*?(?:under|within|less than|max(?:imum)?(?: of)?|at most) (\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)", t)
        if m:
            q.max_detour_min = float(m.group(1))
        else:
            m = re.search(r"(?:no more than|within|less than|at most) (\d+(?:\.\d+)?)[\s-]*(?:minutes?|mins?)\s*(?:detour|off)", t)
            if m:
                q.max_detour_min = float(m.group(1))

    # backtracking
    if re.search(r"without backtracking|no backtracking|don't go back|do not go back|without going back|no going back", t):
        q.no_backtrack = True
    elif re.search(r"allow backtracking|backtracking is (?:ok|fine)", t):
        q.no_backtrack = False

    # arrival deadline: "before 9 pm", "by 21:00", "before noon", "by 9 in the evening"
    noon = re.search(r"(?:before|by|no later than)\s+(noon|midday)\b", t)
    if noon:
        q.arrive_by_min = 12 * 60
    else:
        # Try the most specific forms first so a trailing period word is not
        # skipped by an optional group.
        clock = None
        m = re.search(r"(?:before|by|no later than)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", t)
        if m:
            clock = _parse_clock(m.group(1), m.group(2), m.group(3))
        if clock is None:
            m = re.search(
                r"(?:before|by|no later than)\s+(\d{1,2})(?::(\d{2}))?\s*"
                r"(?:o'?clock\s+)?(?:in the\s+)?(morning|afternoon|evening|night)\b",
                t,
            )
            if m:
                meridiem = "am" if m.group(3) == "morning" else "pm"
                clock = _parse_clock(m.group(1), m.group(2), meridiem)
        if clock is None:
            m = re.search(r"(?:before|by|no later than)\s+(\d{1,2})(?::(\d{2}))?\b", t)
            if m:
                clock = _parse_clock(m.group(1), m.group(2), None)
        if clock is not None:
            q.arrive_by_min = clock

    # vegetarian / restrooms as requirements (not as the category itself).
    # Soft requests ("prefer vegetarian", "good vegetarian options",
    # "vegetarian-friendly") may surface *likely* evidence labelled unverified;
    # everything else stays a hard verified-only requirement.
    if re.search(r"\b(vegetarian|veggie|vegan)\b", t):
        soft_veg_patterns = (
            r"\b(?:prefer|preferably|ideally|would (?:like|love|prefer)|i'?d (?:like|love|prefer)|"
            r"we'?d (?:like|love|prefer)|craving|fancy|feel like|in the mood for)\b"
            r"[^.;]*\b(?:vegetarian|veggie|vegan)\b",
            r"\b(?:vegetarian|veggie|vegan)\b[^.;]*\b(?:if possible|if (?:you )?can|"
            r"would be (?:nice|great|good|ideal))\b",
            r"\bif possible\b[^.;]*\b(?:vegetarian|veggie|vegan)\b",
            r"\b(?:vegetarian|veggie|vegan)[- ]friendly\b",
            r"\b(?:with|having|that (?:has|have|serves?|offers?)|serving|offering)\b"
            r"[^.;]*\b(?:vegetarian|veggie|vegan)\b[^.;]*\b(?:options?|choices?)\b",
            r"\b(?:some|good|great|decent|nice|solid|healthy|tasty)\b[^.;]*\b(?:vegetarian|veggie|vegan)\b",
            r"\b(?:vegetarian|veggie|vegan)\b[^.;]*\b(?:options?|choices?)\b[^.;]*\bpreferred\b",
        )
        if any(re.search(pat, t) for pat in soft_veg_patterns):
            q.prefer_vegetarian = True
        else:
            q.require_vegetarian = True
    positions = _category_positions(t)
    mentions_restroom = positions["restroom"] is not None

    # alternatives / clusters
    if re.search(r"multiple (?:nearby )?|several (?:nearby )?(?:options|choices|places|restaurants)|more than one (?:option|choice|place|restaurant)|in case one is closed|backup option|back-up option", t):
        q.min_alternatives = max(q.min_alternatives, 2)
    else:
        m = re.search(r"(\d+) (?:different )?(?:nearby )?(?:options|choices|places|restaurants)", t)
        if m:
            q.min_alternatives = max(q.min_alternatives, int(m.group(1)))
    q.prefer_cluster = q.min_alternatives > 1 or bool(re.search(r"options nearby|cluster", t))
    if re.search(r"staffed|attendant|well[- ]equipped|getting dark", t):
        q.prefer_staffed = True

    # ---------------------------------------------------------------- category
    # A restroom mentioned alongside a food/fuel request is a *requirement*,
    # not the primary category ("somewhere to eat with restrooms").
    category: str | None = None
    for cat in _CATEGORY_PRIORITY:
        if positions[cat] is not None:
            category = cat
            break
    if category is None and (q.prefer_vegetarian or q.require_vegetarian):
        # "Find a place with vegetarian options" has no explicit food noun,
        # but vegetarian/vegan requests imply a food stop.
        category = "food"
    if mentions_restroom and category not in (None, "restroom", "rest_area"):
        q.require_restroom = True

    # ---------------------------------------------------------------- operations
    if re.search(r"\b(replace|swap|change|switch)\b", t) and "stop" in t:
        # "replace our next stop with a gas station" -> new category (fuel)
        # "replace our next stop with something more convenient" -> category None (inherit)
        q.op = "replace_stop"
        q.category = category
        return q
    if re.search(r"\b(remove|delete|drop|skip|cancel|take out|get rid of|clear|eliminate)\b", t) and "stop" in t:
        q.op = "remove_stop"
        q.category = None
        return q

    reorder_words = re.search(
        r"\b(?:rearrange|reorder|re-?order|put .* in order|order the stops|sort the stops|replan the stops)\b|"
        r"\b(?:put|move|place)\b[^.;]*?\b(?:before|after|ahead of)\b[^.;]*?\bstops?\b",
        t,
    )
    precedence = _detect_precedence(t)

    if reorder_words and ("stop" in t or precedence):
        q.op = "reorder_stops"
        q.precedences = [precedence] if precedence else []
        q.category = None
        return q

    if precedence:
        # "eat first and get gas afterward" -> add the stops in that order
        return _sequence_from_categories(q, precedence)

    # Multi-intent without an explicit food/fuel ordering hint: "find gas and
    # something to eat" -> a sequence in the order the categories were mentioned.
    # Restrooms stay a requirement rather than becoming a separate stop.
    primary = sorted(
        (pos, cat) for cat, pos in positions.items()
        if cat != "restroom" and pos is not None
        # "rest area with water and restrooms" is one stop, not two: a rest
        # area's water/restrooms are amenities of that stop.
        and not (cat == "water" and positions.get("rest_area") is not None)
    )
    connector = re.search(
        r"\b(?:and|then|also|plus|after|before|first|afterwards?|after that)\b|[,;]", t
    )
    if len(primary) >= 2 and connector:
        return _sequence_from_categories(q, [cat for _, cat in primary])

    if category is None:
        q.op = "clarify"
        q.clarify_reason = "no recognised stop category or operation in the request"
        return q

    q.op = "find_stop"
    q.category = category
    return q


_CATEGORY_PATTERNS = {
    "rest_area": re.compile(r"\brest (?:area|stop|stops|areas)\b"),
    "fuel": re.compile(
        r"\b(?:gas(?:oline)?|fuel|refuel|fill up|fill-up|fill the tank|petrol|diesel|truck stop)\b"
    ),
    "food": re.compile(
        r"\b(?:eat|food|restaurant|fast food|lunch|dinner|breakfast|brunch|dine|meal|"
        r"hungry|bite|burgers?|pizza|tacos?|sandwich(?:es)?|deli)\b"
    ),
    "cafe": re.compile(r"\b(?:coffee|espresso|cafe|café|latte|cappuccino|tea)\b"),
    "charging": re.compile(r"\b(?:charging|chargers?|charge|recharge|ev|electric)\b"),
    "convenience": re.compile(
        r"\b(?:convenience|store|grocery|groceries|snacks?|supermarket|mini-?mart)\b"
    ),
    "parking": re.compile(r"\b(?:parking|park)\b"),
    "water": re.compile(r"\b(?:water|drinking fountain|water refill)\b"),
    "restroom": re.compile(
        r"\b(?:restrooms?|rest\s?rooms?|bathrooms?|toilets?|washrooms?|lavatory|wc)\b"
    ),
}
_CATEGORY_PRIORITY = (
    "rest_area", "fuel", "food", "cafe", "charging",
    "convenience", "parking", "water", "restroom",
)


def _category_positions(t: str) -> dict[str, int | None]:
    out: dict[str, int | None] = {}
    for cat, pat in _CATEGORY_PATTERNS.items():
        m = pat.search(t)
        out[cat] = m.start() if m else None
    return out


def _sequence_from_categories(q: Query, categories) -> Query:
    """Turn an ordered list of stop categories into a ``find_sequence`` query."""
    base = dict(
        max_detour_min=q.max_detour_min,
        lookahead_min=q.lookahead_min,
        no_backtrack=q.no_backtrack,
        min_alternatives=q.min_alternatives,
        prefer_cluster=q.prefer_cluster,
        prefer_staffed=q.prefer_staffed,
        arrive_by_min=q.arrive_by_min,
        prefer_vegetarian=q.prefer_vegetarian,
        require_vegetarian=q.require_vegetarian,
        require_restroom=q.require_restroom,
    )
    q.op = "find_sequence"
    q.steps = [Query(op="find_stop", category=cat, **base) for cat in categories]
    q.category = None
    return q


_FOOD_WORDS = r"(?:eat|food|dinner|lunch|breakfast|meal|restaurant)"
_FUEL_WORDS = r"(?:gas|fuel|refuel|fill up|fill-up)"


def _detect_precedence(t: str) -> tuple[str, str] | None:
    """Detect an ordering hint such as "eat first, then gas" -> ('food', 'fuel')."""
    food_then_fuel = (
        rf"\b{_FOOD_WORDS}\b[^.;]*?\bfirst\b[^.;]*?\b{_FUEL_WORDS}\b",
        rf"\b{_FOOD_WORDS}\b[^.;]*?\b(?:then|afterwards?|after that|before|prior to)\b[^.;]*?\b{_FUEL_WORDS}\b",
        rf"\b{_FUEL_WORDS}\b[^.;]*?\bafter\b[^.;]*?\b{_FOOD_WORDS}\b",   # "gas after we eat"
    )
    fuel_then_food = (
        rf"\b{_FUEL_WORDS}\b[^.;]*?\bfirst\b[^.;]*?\b{_FOOD_WORDS}\b",
        rf"\b{_FUEL_WORDS}\b[^.;]*?\b(?:then|afterwards?|after that|before|prior to)\b[^.;]*?\b{_FOOD_WORDS}\b",
        rf"\b{_FOOD_WORDS}\b[^.;]*?\bafter\b[^.;]*?\b{_FUEL_WORDS}\b",   # "eat after gas"
    )
    for pat in food_then_fuel:
        if re.search(pat, t):
            return ("food", "fuel")
    for pat in fuel_then_food:
        if re.search(pat, t):
            return ("fuel", "food")
    return None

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
    m = re.search(
        r"remember (?:that )?we (?:prefer|like|want) (?:to )?stop(?:ping)? (?:about |roughly |approximately )?every (\d+(?:\.\d+)?) (hours?|hrs?|minutes?|mins?)",
        t,
    )
    if m:
        value = float(m.group(1))
        unit = m.group(2)
        minutes = int(round(value * 60)) if unit.startswith(("hour", "hr")) else int(round(value))
        return Query(op="set_preference", preferences={"stop_every_min": minutes}, raw_text=raw)

    # ---------------------------------------------------------------- global modifiers
    # look-ahead window: "about 20 minutes ahead", "20 min ahead", "next 30 minutes"
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:minutes?|mins?)\s*ahead", t)
    if m:
        q.lookahead_min = float(m.group(1))
    else:
        m = re.search(r"next (\d+(?:\.\d+)?)\s*(?:minutes?|mins?)", t)
        if m:
            q.lookahead_min = float(m.group(1))

    # maximum detour: "no more than 5 minutes off the highway" / "within 5 min detour"
    m = re.search(
        r"(\d+(?:\.\d+)?)\s*(?:minutes?|mins?)\s*(?:(?:off|from|of)\s+(?:the\s+)?(?:highway|freeway|interstate|route|road)|detour|away from the (?:highway|route))",
        t,
    )
    if m:
        q.max_detour_min = float(m.group(1))
    else:
        m = re.search(r"(?:detour|off the highway|off the freeway)[^.;]*?(?:under|within|less than|max(?:imum)?(?: of)?|at most) (\d+(?:\.\d+)?)\s*(?:minutes?|mins?)", t)
        if m:
            q.max_detour_min = float(m.group(1))
        else:
            m = re.search(r"(?:no more than|within|less than|at most) (\d+(?:\.\d+)?)\s*(?:minutes?|mins?)\s*(?:detour|off)", t)
            if m:
                q.max_detour_min = float(m.group(1))

    # backtracking
    if re.search(r"without backtracking|no backtracking|don't go back|do not go back|without going back|no going back", t):
        q.no_backtrack = True
    elif re.search(r"allow backtracking|backtracking is (?:ok|fine)", t):
        q.no_backtrack = False

    # arrival deadline: "before 9 pm", "by 21:00", "before 9pm"
    m = re.search(r"(?:before|by|no later than)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", t)
    if m:
        clock = _parse_clock(m.group(1), m.group(2), m.group(3))
        if clock is not None:
            q.arrive_by_min = clock

    # vegetarian / restrooms as requirements (not as the category itself)
    if re.search(r"\b(vegetarian|veggie|vegan)\b", t):
        q.require_vegetarian = True
    mentions_restroom = bool(re.search(r"\b(restrooms?|bathrooms?|toilets?)\b", t))
    mentions_rest_area = bool(re.search(r"\brest (?:area|stop|stops|areas)\b", t))
    mentions_fuel = bool(re.search(r"\b(gas|fuel|refuel|fill up|fill-up|petrol)\b", t))
    mentions_food = bool(re.search(r"\b(eat|food|restaurant|fast food|lunch|dinner|breakfast|dine|meal)\b", t))
    mentions_cafe = bool(re.search(r"\b(coffee|espresso|cafe|café)\b", t))
    mentions_charging = bool(re.search(r"\b(charging|charger|charge|ev|electric)\b", t))
    mentions_convenience = bool(re.search(r"\b(convenience|store|grocery|snacks)\b", t))
    mentions_parking = bool(re.search(r"\b(parking|park)\b", t))

    # alternatives / clusters
    if re.search(r"multiple nearby|several (?:nearby )?(?:options|choices|places|restaurants)|more than one (?:option|choice|place|restaurant)|in case one is closed|backup option|back-up option", t):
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
    if mentions_rest_area:
        category = "rest_area"
    elif mentions_fuel:
        category = "fuel"
    elif mentions_food:
        category = "food"
    elif mentions_cafe:
        category = "cafe"
    elif mentions_charging:
        category = "charging"
    elif mentions_convenience:
        category = "convenience"
    elif mentions_parking:
        category = "parking"
    elif mentions_restroom:
        category = "restroom"
    if mentions_restroom and category not in (None, "restroom", "rest_area"):
        q.require_restroom = True

    # ---------------------------------------------------------------- operations
    if re.search(r"\b(replace|swap)\b", t) and "stop" in t:
        # "replace our next stop with a gas station" -> new category (fuel)
        # "replace our next stop with something more convenient" -> category None (inherit)
        q.op = "replace_stop"
        q.category = category
        return q
    if re.search(r"\b(remove|delete|drop|skip|cancel|take out|get rid of)\b", t) and "stop" in t:
        q.op = "remove_stop"
        q.category = None
        return q

    reorder_words = re.search(
        r"\b(rearrange|reorder|re-?order|put .* in order|order the stops|sort the stops|replan the stops)\b", t
    )
    precedence = _detect_precedence(t)

    if reorder_words and ("stop" in t or precedence):
        q.op = "reorder_stops"
        q.precedences = [precedence] if precedence else []
        q.category = None
        return q

    if precedence:
        # "eat first and get gas afterward" -> add the stops in that order
        base = dict(
            max_detour_min=q.max_detour_min,
            lookahead_min=q.lookahead_min,
            no_backtrack=q.no_backtrack,
            min_alternatives=q.min_alternatives,
            prefer_cluster=q.prefer_cluster,
            arrive_by_min=q.arrive_by_min,
        )
        q.op = "find_sequence"
        q.steps = [
            Query(op="find_stop", category=precedence[0], **base),
            Query(op="find_stop", category=precedence[1], **base),
        ]
        q.category = None
        return q

    if category is None:
        q.op = "clarify"
        q.clarify_reason = "no recognised stop category or operation in the request"
        return q

    q.op = "find_stop"
    q.category = category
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

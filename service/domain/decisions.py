"""Use structured domain evidence and preserve exact quoted provenance."""
from . import releases


def common_record(raw, required):
    releases.fields(raw, ("heading", "quotation", *required))
    return {"heading": releases.text(raw["heading"], 150), "quotation": releases.text(raw["quotation"], 1800)}


def common_query(raw, required):
    releases.fields(raw, ("words", *required))
    value = raw["words"]
    if not isinstance(value, str) or len(value) > 160:
        raise ValueError("words must be a string up to 160 characters")
    return {"words": releases.text(value, 160) if value.strip() else ""}


def choice(raw, choices):
    if raw not in choices:
        raise ValueError("Unknown value. Expected one of " + ", ".join(choices))
    return raw


def keys(raw, parser=releases.key, minimum=1, maximum=20):
    if not isinstance(raw, list) or not minimum <= len(raw) <= maximum:
        raise ValueError(f"Use between {minimum} and {maximum} list entries")
    normalized = [parser(item) for item in raw]
    if len(set(normalized)) != len(normalized):
        raise ValueError("Duplicate list entry")
    return sorted(normalized)


def interval(raw, low=0, high=3600):
    if not isinstance(raw, list) or len(raw) != 2:
        raise ValueError("Use a two-endpoint interval")
    left = releases.integer(raw[0], low, high - 1)
    return [left, releases.integer(raw[1], left + 1, high)]


def result(status, issuable, **details):
    return {"state": status, "issuable": issuable} | details


def unverified():
    return result("evidence_unavailable", False), []


def compile_answer(query, ranked, reader, channel, hidden, clock):
    decision, citations = decide(query, ranked, reader, channel, hidden, clock)
    eligible = {row["document"]: row for _, row in ranked}
    distinct = {row["document"]: row for row in citations}
    if any(eligible.get(name) != row for name, row in distinct.items()):
        raise RuntimeError("Citation must come from the visible evidence set")
    if len(distinct) > 64:
        return result("refinement_required", False), []
    if decision["issuable"] and not distinct:
        raise RuntimeError("An issuable decision requires at least one citation")
    return decision, list(distinct.values())


def union_spans(spans):
    """Coalesce ordered, half-open intervals for observed coverage and gap checks."""
    merged = []
    for left, right in sorted(spans):
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], right)
        else:
            merged.append([left, right])
    return merged


def span_length(spans):
    return sum(right - left for left, right in spans)


def intersection(first, second):
    left, right = max(first[0], second[0]), min(first[1], second[1])
    return [left, right] if left < right else None


def diagnosis(metric, expected, observed, checks):
    return {"metric": metric, "expected": expected, "observed": observed,
            "failed": [name for name, valid in checks if not valid],
            "violation_count": sum(not valid for _, valid in checks)}

CHANNELS = ("access-desk", "visitor-confirmation")
KINDS = ("maintenance-clearance", "assistance-permit", "temporary-hold")


def validate(raw):
    base = common_record(raw, ("facility", "pool", "lift", "season", "kind", "details"))
    kind, detail = choice(raw["kind"], KINDS), raw["details"]
    if kind == "maintenance-clearance":
        releases.fields(detail, ("days", "minutes", "inspection"))
        identity = {"inspection": releases.key(detail["inspection"])}
    elif kind == "assistance-permit":
        releases.fields(detail, ("days", "minutes", "visitor_group", "minimum_minutes"))
        identity = {"visitor_group": releases.key(detail["visitor_group"]),
                    "minimum_minutes": releases.integer(detail["minimum_minutes"], 1, 240)}
    else:
        releases.fields(detail, ("days", "minutes", "notice"))
        identity = {"notice": releases.key(detail["notice"])}
    return base | {name: releases.key(raw[name]) for name in ("facility", "pool", "lift", "season")} | {
        "kind": kind, "details": identity | {"days": interval(detail["days"], 1, 367), "minutes": interval(detail["minutes"], 0, 1440)}}


def query(raw):
    base = common_query(raw, ("facility", "pool", "lift", "season", "visitor_group", "day", "minutes", "required_minutes"))
    window = interval(raw["minutes"], 0, 1440)
    return base | {name: releases.key(raw[name]) for name in ("facility", "pool", "lift", "season", "visitor_group")} | {
        "day": releases.integer(raw["day"], 1, 366), "minutes": window,
        "required_minutes": releases.integer(raw["required_minutes"], 1, window[1] - window[0])}


def search_fields(row):
    return [(row[name], weight) for name, weight in (("facility", 4), ("pool", 5), ("lift", 7), ("season", 4), ("kind", 3))]


def relevance(question, row, clock):
    if any(question[name] != row[name] for name in ("facility", "pool", "lift", "season")):
        return None
    detail = row["details"]
    if row["kind"] == "assistance-permit" and detail["visitor_group"] != question["visitor_group"]:
        return None
    if detail["days"][0] <= question["day"] < detail["days"][1]:
        return 15
    return None


def narrow(scored):
    return scored


def _subtract(windows, holds):
    slots = union_spans(windows)
    for hold in holds:
        updated = []
        for slot in slots:
            clipped = intersection(slot, hold)
            if clipped is None:
                updated.append(slot)
            else:
                if slot[0] < clipped[0]:
                    updated.append([slot[0], clipped[0]])
                if clipped[1] < slot[1]:
                    updated.append([clipped[1], slot[1]])
        slots = updated
    return slots


def _project(request, groups):
    clipped = lambda kind: [span for record in groups[kind] if (span := intersection(record["minutes"], request["minutes"])) is not None]
    clearances = union_spans(clipped("maintenance-clearance"))
    permits = groups["assistance-permit"]
    holds = union_spans(clipped("temporary-hold"))
    results, lengths = [], []
    for permit in permits:
        common = [span for clearance in clearances if (span := intersection(clearance, permit["minutes"])) is not None]
        open_spans = _subtract(common, holds)
        lengths.extend(right-left for left, right in open_spans)
        needed = max(permit["minimum_minutes"], request["required_minutes"])
        results.extend((left, right, needed) for left, right in open_spans if right - left >= needed)
    return results, max(lengths, default=0), span_length(clearances), span_length(holds)


def decide(question, ranked, reader, channel, hidden, clock):
    if channel not in CHANNELS or hidden or not ranked:
        return unverified()
    groups = {kind: [] for kind in KINDS}
    for _, row in ranked:
        payload = row["payload"]
        groups[payload["kind"]].append(payload["details"])
    usable, longest, clear_minutes, hold_minutes = _project(question, groups)
    report = diagnosis("lift-assisted-booking-continuity", {"required_minutes": question["required_minutes"], "minimum_permits": 1},
        {"clearance_in_request_minutes": clear_minutes, "longest_permitted_minutes": longest,
         "scheduled_hold_minutes": hold_minutes, "relevant_permits": len(groups["assistance-permit"])}, [
            ("maintenance_clearance", clear_minutes > 0), ("visit_permit", bool(groups["assistance-permit"])),
            ("booking_window", bool(usable)),
        ])
    cited = [row for _, row in ranked]
    if report["failed"]:
        return result("lift_access_documentation_hold", False, diagnostic=report), cited
    left, _, needed = min(usable)
    return result("lift_access_summary_ready", True, pool=question["pool"], lift=question["lift"], day=question["day"],
                  booking=[left, left+needed], diagnostic=report), cited

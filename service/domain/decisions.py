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
            "failed": [name for name, valid in checks if not valid]}

KINDS = ("quiet-zone", "stepfree-guide", "temporary-closure")
CHANNELS = ("traveler-guide", "assistance-desk")
FEATURES = ("low-glare", "quiet", "seated", "near-restroom")


def _windows(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= 24:
        raise ValueError("Provide one to twenty-four daily time windows")
    intervals = sorted(interval(value, 0, 1440) for value in raw)
    if len({tuple(item) for item in intervals}) != len(intervals):
        raise ValueError("Duplicate daily time window")
    return intervals


def validate(raw):
    base = common_record(raw, ("airport", "terminal", "concourse", "space", "guide", "kind", "windows", "features", "stepfree"))
    if type(raw["stepfree"]) is not bool:
        raise ValueError("stepfree must be a boolean")
    kind = choice(raw["kind"], KINDS)
    features = keys(raw["features"], lambda val: choice(val, FEATURES), minimum=0)
    if kind != "quiet-zone" and features:
        raise ValueError("Sensory facility features belong on quiet zone guidance")
    return base | {name: releases.key(raw[name]) for name in ("airport", "terminal", "concourse", "space", "guide")} | {
        "kind": kind, "windows": _windows(raw["windows"]), "features": features, "stepfree": raw["stepfree"]}


def query(raw):
    base = common_query(raw, ("airport", "terminal", "concourse", "guide", "window", "required_minutes", "features", "stepfree"))
    if type(raw["stepfree"]) is not bool:
        raise ValueError("stepfree must be a boolean")
    window = interval(raw["window"], 0, 1440)
    return base | {name: releases.key(raw[name]) for name in ("airport", "terminal", "concourse", "guide")} | {
        "window": window, "required_minutes": releases.integer(raw["required_minutes"], 1, window[1] - window[0]),
        "features": keys(raw["features"], lambda val: choice(val, FEATURES), minimum=0), "stepfree": raw["stepfree"]}


def search_fields(record):
    return [(record["airport"], 4), (record["terminal"], 6), (record["concourse"], 4), (record["space"], 7),
            (record["guide"], 4), (" ".join(record["features"]), 3)]


def relevance(question, row, clock):
    if any(row[name] != question[name] for name in ("airport", "terminal", "concourse", "guide")):
        return None
    return 8 if row["kind"] == "temporary-closure" else 4


def narrow(scored):
    return scored


def _availability(rows, close):
    windows = union_spans(rows)
    for start, end in union_spans(close):
        remaining = []
        for left, right in windows:
            forbidden = intersection([left, right], [start, end])
            if forbidden is None:
                remaining.append([left, right])
                continue
            if left < forbidden[0]:
                remaining.append([left, forbidden[0]])
            if forbidden[1] < right:
                remaining.append([forbidden[1], right])
        windows = remaining
    return windows


def _windows_for_question(question, sources):
    clipped = [intersection(question["window"], span) for row in sources for span in row["payload"]["windows"]]
    return union_spans([span for span in clipped if span is not None])


def _inspect_space(question, rows):
    groups = {name: [] for name in KINDS}
    for row in rows:
        record = row["payload"]
        if record["kind"] == "quiet-zone" and not set(question["features"]).issubset(record["features"]):
            continue
        if record["kind"] == "stepfree-guide" and question["stepfree"] and not record["stepfree"]:
            continue
        groups[record["kind"]].append(row)
    zones, routes, closures = (_windows_for_question(question, groups[name]) for name in KINDS)
    common = [span for quiet in zones for route in routes if (span := intersection(quiet, route)) is not None]
    available = _availability(common, closures)
    longest = max((right - left for left, right in available), default=0)
    metrics = diagnosis("continuous-accessible-quiet-minutes", {"required_minutes": question["required_minutes"]},
        {"quiet_minutes": span_length(zones), "route_minutes": span_length(routes), "shared_minutes": span_length(common),
         "closure_minutes": span_length(common) - span_length(available), "longest_contiguous_minutes": longest}, [
            ("route_evidence", bool(groups["stepfree-guide"])),
            ("quiet_features", bool(groups["quiet-zone"])),
            ("continuous_window", longest >= question["required_minutes"]),
        ])
    return metrics, available, [row for group in groups.values() for row in group]


def decide(question, ranked, reader, channel, hidden, clock):
    if channel not in CHANNELS or hidden or not ranked:
        return unverified()
    groups = {}
    for _, row in ranked:
        groups.setdefault(row["payload"]["space"], []).append(row)
    evaluated = [(space, *_inspect_space(question, rows)) for space, rows in groups.items()]
    verified = [entry for entry in evaluated if not entry[1]["failed"]]
    if not verified:
        _, metrics, _, rows = min(evaluated, key=lambda item: (-item[1]["observed"]["longest_contiguous_minutes"], item[0]))
        return result("quiet_window_not_continuous", False, diagnostic=metrics), rows
    space, metrics, hours, rows = min(verified, key=lambda item: (-item[1]["observed"]["longest_contiguous_minutes"], item[0]))
    best = min(hours, key=lambda span: (span[0] - span[1], span[0]))
    return result("waiting_guide_ready", True, terminal=question["terminal"], space=space, window=best,
                  stepfree=question["stepfree"], diagnostic=metrics), rows

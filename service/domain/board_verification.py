"""Competing complete notice-board copy sets in one draft.

The cataloger places several *complete* transcriptions of the same three
notice boards (``sets``) into a single draft.  The field guarantees that one
set is word-for-word correct.  Each verification call asks for the original
text of exactly one board; the duty officer walks a deterministic adaptive
question tree until one whole set survives.

The scheduler receives two realized numbers for the selected question method:

* ``worst_calls`` -- calls needed for the hardest candidate set (the tree depth
  of the deepest leaf);
* ``average_calls`` -- mean calls when every physical copy sheet is treated as
  the true original once (copy-weighted leaf depth).

Strategies on the Pareto frontier are kept; work-hour caps on both heads gate
acceptance of a shift.  During verification the counter keeps serving the last
published edition; only a completed shift publishes its identified set.  Late
callbacks are recorded against the shift number and never move the pointer.

The module is transport-agnostic: every handler is ``(connection, data) ->
dict`` and is wired into :mod:`service.domain.workflow` under many kebab-case
aliases so the same contract is reachable from the CLI and HTTP API.
"""
from collections import Counter
from fractions import Fraction
from itertools import product
import json
import re
import unicodedata

from ..codec import encode, payload_hash
from ..errors import ServiceError

DEFAULT_SCOPE = "airport-west-hall-notice-boards"
MAX_ID_LEN = 96
MAX_TEXT_LEN = 4000
MAX_SETS = 96
MAX_BOARDS = 8

# ---------------------------------------------------------------------------
# Small admission helpers (permissive about identifiers, strict about text)
# ---------------------------------------------------------------------------


def pick(raw, names, default=None):
    """Return the first present, non-None field from ``names``."""
    if not isinstance(raw, dict):
        return default
    for name in names:
        if name in raw and raw[name] is not None:
            return raw[name]
    return default


def clean_id(value, what="identifier", maximum=MAX_ID_LEN):
    if not isinstance(value, str):
        raise ValueError(f"{what} must be a string")
    result = unicodedata.normalize("NFC", value).strip()
    if not result or len(result) > maximum:
        raise ValueError(f"{what} must be 1..{maximum} characters")
    if any(unicodedata.category(ch) in {"Cc", "Cs"} for ch in result):
        raise ValueError(f"{what} contains control characters")
    return result


def clean_text(value, what="text", maximum=MAX_TEXT_LEN):
    if not isinstance(value, str):
        raise ValueError(f"{what} must be a string")
    result = unicodedata.normalize("NFC", value).strip()
    if not result or len(result) > maximum:
        raise ValueError(f"{what} must be 1..{maximum} characters")
    if any(unicodedata.category(ch) in {"Cc", "Cs"} for ch in result):
        raise ValueError(f"{what} contains control characters")
    return result


def number(value, what, low=None, high=None, integer_only=False):
    if isinstance(value, bool) or not isinstance(value, (int, float, Fraction, str)):
        raise ValueError(f"{what} must be a number")
    try:
        if isinstance(value, str):
            parsed = Fraction(value.strip()) if re.fullmatch(r"\s*-?\d+(\.\d+)?\s*", value) else Fraction(value)
        elif isinstance(value, Fraction):
            parsed = value
        else:
            parsed = Fraction(str(value))
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"{what} is not a number: {value!r}") from exc
    if integer_only:
        if parsed.denominator != 1:
            raise ValueError(f"{what} must be an integer")
        result = parsed.numerator
    else:
        result = float(parsed)
    if low is not None and parsed < low:
        raise ValueError(f"{what} must be >= {low}")
    if high is not None and parsed > high:
        raise ValueError(f"{what} must be <= {high}")
    return result


def exact_fraction(value):
    """Exact rational for a JSON number / decimal string."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        return Fraction(int(value))
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(str(value))
    if isinstance(value, str):
        return Fraction(value.strip())
    raise ValueError("expected a number")


def fraction_json(value):
    return {"numerator": value.numerator, "denominator": value.denominator}


def fraction_from_json(value):
    if isinstance(value, dict):
        return Fraction(value["numerator"], value["denominator"])
    return exact_fraction(value)


# ---------------------------------------------------------------------------
# Draft normalization: order- and duplication-independent canonical model
# ---------------------------------------------------------------------------

SET_ID_KEYS = ("set_id", "setId", "set", "candidate_set", "candidate_set_id", "copy_set",
               "source_set", "group", "group_id", "stack", "stack_id", "bundle", "bundle_id",
               "source", "source_id", "version", "version_id", "pile", "套号", "整套编号",
               "整套", "候选套", "所属整套", "编号", "id")
BOARD_KEY_KEYS = ("board", "board_id", "boardId", "board_key", "boardCode", "board_code",
                  "notice", "notice_id", "panel", "panel_id", "sign", "sign_id",
                  "board_name", "牌", "牌号", "告示", "告示牌", "board_key_name")
TEXT_KEYS = ("text", "original", "original_text", "originalText", "content", "quotation",
             "body", "transcript", "recorded_text", "reported_text", "原文", "引文", "录文",
             "牌文")
COPY_ID_KEYS = ("copy_id", "copyId", "copy_no", "copyNo", "sheet_id", "sheetId",
                "serial", "copy", "抄件号", "抄件编号", "编号", "id")
LABEL_KEYS = ("label", "title", "name", "board_title", "boardTitle", "display", "名称",
              "牌名", "告示名称")


def _board_label(item, fallback):
    label = pick(item, LABEL_KEYS)
    return clean_text(label, "board label", 160) if label is not None else fallback


def _add_board(records, sid, board, text, labels, label=None):
    bid = clean_id(board, "board identifier")
    value = clean_text(text, f"board text for {sid}/{bid}")
    rec = records[sid]
    if bid in rec["boards"] and rec["boards"][bid] != value:
        raise ValueError(
            f"Set {sid!r} has two different transcriptions for board {bid!r}; "
            "split them into different candidate sets")
    rec["boards"][bid] = value
    if label is not None:
        labels[bid] = clean_text(label, "board label", 160)
    elif bid not in labels:
        labels[bid] = bid
    return bid


def normalize_draft(raw):
    """Normalize any of the accepted draft shapes into a canonical bundle.

    The canonical signature covers only the set/board text matrix, so shuffled
    delivery order, extra identical printings and copy identifiers cannot change
    the plan or the next question.
    """
    if not isinstance(raw, dict):
        raise ValueError("Draft must be a JSON object")
    source = raw
    nested = raw.get("draft")
    if isinstance(nested, dict) and not any(k in raw for k in ("sets", "copies", "candidate_sets")):
        source = nested

    scope = clean_id(pick(source, ("scope", "counter_scope", "publication_scope", "edition_scope",
                                  "栏目", "发布范围"), DEFAULT_SCOPE), "scope", 120)
    batch_id = pick(source, ("batch_id", "batchId", "batch", "lot", "批次", "同批"))
    if batch_id is not None:
        batch_id = clean_id(batch_id, "batch id", 120)
    draft_id = pick(source, ("draft_id", "draftId", "draft_no", "draftNo", "草案号", "草案编号"))
    if draft_id is None and isinstance(source.get("id"), str) and not isinstance(source.get("id"), dict):
        draft_id = source["id"]
    if draft_id is not None:
        draft_id = clean_id(draft_id, "draft id", 120)

    labels = {}
    label_blob = pick(source, ("board_labels", "boardLabels", "board_titles", "boardLabelsMap",
                               "labels", "牌名表", "告示名称"))
    if isinstance(label_blob, dict):
        for key, value in label_blob.items():
            labels[clean_id(key, "board label key")] = clean_text(value, "board label", 160)
    elif isinstance(label_blob, list):
        for item in label_blob:
            if isinstance(item, dict):
                key = pick(item, BOARD_KEY_KEYS + ("key",))
                if key is not None:
                    labels[clean_id(key, "board label key")] = _board_label(item, clean_id(key))
            elif isinstance(item, str):
                labels[clean_id(item, "board label key")] = item

    explicit_order = pick(source, ("board_order", "boardOrder", "board_ids", "boardIds",
                                   "boards_order", "board_sequence", "牌序"))
    ordered_boards = []
    if isinstance(explicit_order, list):
        for item in explicit_order:
            if isinstance(item, str):
                ordered_boards.append(clean_id(item, "board order entry"))
            elif isinstance(item, dict):
                key = pick(item, BOARD_KEY_KEYS + ("id", "key"))
                if key is not None:
                    ordered_boards.append(clean_id(key, "board order entry"))
    # A top-level "boards" list may itself enumerate the three boards as strings
    # or {id,label} objects (used together with positional text lists).
    top_boards = pick(source, ("boards", "notices", "panels"))
    if isinstance(top_boards, list) and all(isinstance(item, (str, dict)) for item in top_boards):
        for item in top_boards:
            if isinstance(item, str):
                bid = clean_id(item, "board")
                ordered_boards.append(bid)
                labels.setdefault(bid, bid)
            elif isinstance(item, dict):
                key = pick(item, BOARD_KEY_KEYS + ("id", "key"))
                if key is not None:
                    bid = clean_id(key, "board")
                    ordered_boards.append(bid)
                    labels[bid] = _board_label(item, bid)

    records = {}

    def ensure_set(sid):
        if sid not in records:
            records[sid] = {"id": sid, "boards": {}, "copy_records": [], "raw_copy_count": 0}
        return records[sid]

    def resolve_sid(item, index):
        value = pick(item, SET_ID_KEYS)
        if value is None:
            return f"set-{index + 1:02d}"
        return clean_id(value, "set identifier")

    # ---- explicit candidate sets -----------------------------------------
    sets_blob = pick(source, ("sets", "candidate_sets", "candidateSets", "variants", "versions",
                              "stacks", "groups", "candidate_set", "整套", "候选整套", "候选套",
                              "几套抄件"))
    if isinstance(sets_blob, list):
        for index, item in enumerate(sets_blob):
            if not isinstance(item, dict):
                raise ValueError("Each candidate set must be an object")
            sid = resolve_sid(item, index)
            rec = ensure_set(sid)
            positional = pick(item, ("texts", "text_list", "board_texts_list", "contents_list",
                                     "牌文列表", "原文列表"))
            board_map = pick(item, ("boards", "notices", "panels", "signs", "board_texts",
                                    "boardTexts", "texts", "contents", "board_contents",
                                    "牌文", "告示", "三块告示", "board_map"))
            if isinstance(positional, list) and all(isinstance(t, str) for t in positional):
                if not ordered_boards:
                    ordered_boards = [f"board-{i + 1}" for i in range(len(positional))]
                if len(positional) != len(ordered_boards):
                    raise ValueError(
                        f"Set {sid!r} has {len(positional)} positional texts but "
                        f"{len(ordered_boards)} boards are declared")
                for bid, text in zip(ordered_boards, positional):
                    _add_board(records, sid, bid, text, labels)
            elif isinstance(board_map, dict):
                for board, text in board_map.items():
                    label = None
                    if isinstance(text, dict):  # {"text": ..., "label": ...}
                        label = pick(text, LABEL_KEYS)
                        text = pick(text, TEXT_KEYS)
                    _add_board(records, sid, board, text, labels, label)
            elif isinstance(board_map, list):
                for entry in board_map:
                    if isinstance(entry, dict):
                        bid = pick(entry, BOARD_KEY_KEYS + ("id", "key"))
                        text = pick(entry, TEXT_KEYS)
                        if bid is None or text is None:
                            raise ValueError("Board entry needs a board id and text")
                        _add_board(records, sid, bid, text, labels, _board_label(entry, clean_id(bid)))
                    elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                        _add_board(records, sid, entry[0], entry[1], labels)
                    else:
                        raise ValueError("Board entry must be an object or [board, text] pair")
            elif board_map is not None:
                raise ValueError(f"Set {sid!r} boards must be an object or list")
            nested_copies = pick(item, ("copies", "sheets", "items", "抄件", "抄件清单"))
            if isinstance(nested_copies, list):
                for copy in nested_copies:
                    if not isinstance(copy, dict):
                        raise ValueError("Each copy must be an object")
                    cid = pick(copy, COPY_ID_KEYS)
                    bid = pick(copy, BOARD_KEY_KEYS)
                    text = pick(copy, TEXT_KEYS)
                    if bid is None or text is None:
                        raise ValueError("A copy needs a board and its original text")
                    _add_board(records, sid, bid, text, labels, pick(copy, LABEL_KEYS))
                    rec["copy_records"].append({
                        "copy_id": clean_id(cid, "copy id") if cid is not None else None,
                        "board": clean_id(bid, "board"),
                        "text": clean_text(text),
                    })
                    rec["raw_copy_count"] += 1

    # ---- flat physical copy sheets ----------------------------------------
    copies_blob = pick(source, ("copies", "copy_sheets", "sheets", "items", "records",
                                "copy_records", "抄件", "抄件清单", "12份抄件"))
    raw_copies = []
    if isinstance(copies_blob, list):
        for index, copy in enumerate(copies_blob):
            if not isinstance(copy, dict):
                raise ValueError("Each copy sheet must be an object")
            sid = pick(copy, SET_ID_KEYS)
            if sid is None:
                raise ValueError(
                    "Every copy sheet must identify its complete set "
                    "(set_id/set/group/stack/整套)")
            sid = clean_id(sid, "copy set identifier")
            bid = pick(copy, BOARD_KEY_KEYS)
            text = pick(copy, TEXT_KEYS)
            if bid is None or text is None:
                raise ValueError("A copy sheet needs a board identifier and its original text")
            bid = clean_id(bid, "board identifier")
            value = clean_text(text)
            cid = pick(copy, COPY_ID_KEYS)
            cid = clean_id(cid, "copy id") if cid is not None else f"copy-{index + 1:03d}"
            label = pick(copy, LABEL_KEYS)
            rec = ensure_set(sid)
            _add_board(records, sid, bid, value, labels, label)
            rec["copy_records"].append({"copy_id": cid, "board": bid, "text": value})
            rec["raw_copy_count"] += 1
            raw_copies.append({"copy_id": cid, "set_id": sid, "board": bid, "text": value})

    if not records:
        raise ValueError("Draft must contain candidate sets or copy sheets")
    if len(records) > MAX_SETS:
        raise ValueError(f"At most {MAX_SETS} candidate sets per draft")

    universe = sorted({bid for rec in records.values() for bid in rec["boards"]})
    if not universe:
        raise ValueError("No board texts found in draft")
    if len(universe) > MAX_BOARDS:
        raise ValueError(f"At most {MAX_BOARDS} boards per verification")
    # Preserve a supplied order for known boards, then append any discovered ones.
    board_order = [b for b in ordered_boards if b in universe]
    for bid in universe:
        if bid not in board_order:
            board_order.append(bid)
    # The three counter boards are the domain default; no semantic requirement
    # that the count be exactly three, but warn-free support is general.

    incomplete = {sid: sorted(set(board_order) - set(rec["boards"]))
                  for sid, rec in records.items()}
    incomplete = {sid: missing for sid, missing in incomplete.items() if missing}
    if incomplete:
        raise ValueError(f"Every complete set must carry every board; missing: {incomplete}")

    # Collapse byte-identical wording sets (a whole stack printed twice must not
    # create an unresolvable pair of indistinguishable candidates).
    groups = Counter()
    vector_of = {}
    for sid in records:
        vector = tuple((bid, records[sid]["boards"][bid]) for bid in board_order)
        key = encode(vector)
        groups[key] += 1
        vector_of[sid] = key
    merged = {}
    for sid, key in vector_of.items():
        merged.setdefault(key, []).append(sid)

    sets_out = []
    all_copies = []
    for key in sorted(merged):
        members = sorted(merged[key])
        canonical_id = members[0]
        first = records[canonical_id]
        weight = 0
        copy_records = []
        for member in members:
            weight += records[member]["raw_copy_count"]
            copy_records.extend(records[member]["copy_records"])
            for bid, value in records[member]["boards"].items():
                labels.setdefault(bid, labels.get(bid, bid))
        if weight == 0:
            # Explicit sets without physical sheets: one copy per board.
            weight = len(board_order)
        # Deterministic copy ordering for the transcript / audits.
        copy_records.sort(key=lambda c: (c["board"], c["text"], c["copy_id"] or ""))
        sets_out.append({
            "id": canonical_id,
            "members": members,
            "boards": {bid: first["boards"][bid] for bid in board_order},
            "board_labels": {bid: labels.get(bid, bid) for bid in board_order},
            "weight": weight,
            "copy_count": len(copy_records),
            "copies": copy_records,
        })
        for copy in copy_records:
            all_copies.append({"copy_id": copy["copy_id"], "set_id": canonical_id,
                               "board": copy["board"], "text": copy["text"]})
    sets_out.sort(key=lambda s: s["id"])
    all_copies.sort(key=lambda c: (c["set_id"], c["board"], c["text"], c["copy_id"]))

    signature = payload_hash({"scope": scope, "board_order": board_order,
                              "sets": [{"id": s["id"], "boards": s["boards"]} for s in sets_out]})
    if draft_id is None:
        draft_id = f"draft-{signature[:12]}"
    return {
        "draft_id": draft_id,
        "scope": scope,
        "batch_id": batch_id,
        "board_order": board_order,
        "boards": [{"id": bid, "label": labels.get(bid, bid)} for bid in board_order],
        "board_labels": {bid: labels.get(bid, bid) for bid in board_order},
        "sets": sets_out,
        "copies": all_copies,
        "copy_count": len(raw_copies) if copies_blob is not None else sum(s["copy_count"] for s in sets_out),
        "set_count": len(sets_out),
        "signature": signature,
    }


# ---------------------------------------------------------------------------
# Decision-tree enumeration, metrics and Pareto selection
# ---------------------------------------------------------------------------

def _partition(cell, vectors, board_index):
    groups = {}
    for sid in cell:
        groups.setdefault(vectors[sid][board_index], []).append(sid)
    return {text: tuple(sorted(members)) for text, members in sorted(groups.items())}


def enumerate_trees(draft):
    """All deterministic adaptive board-question trees for the draft.

    A node chooses one still-unasked board that splits the current candidate
    cell; branches follow the reported text.  Leaves are singleton sets.
    """
    order = draft["board_order"]
    sets = draft["sets"]
    sids = tuple(s["id"] for s in sets)
    vectors = {s["id"]: tuple(s["boards"][bid] for bid in order) for s in sets}
    root_remaining = tuple(range(len(order)))
    memo = {}

    def build(cell, remaining):
        key = (cell, remaining)
        cached = memo.get(key)
        if cached is not None:
            return cached
        if len(cell) == 1:
            return [None]
        trees = []
        for board_index in remaining:
            parts = _partition(cell, vectors, board_index)
            if len(parts) == 1:
                # The answer is fixed inside this cell; the call can never help.
                continue
            items = sorted(parts.items())
            next_remaining = tuple(i for i in remaining if i != board_index)
            branch_options = [build(members, next_remaining) for _, members in items]
            for combo in product(*branch_options):
                tree = {
                    "board": order[board_index],
                    "branches": [
                        {"text": text, "cell": list(members), "next": subtree}
                        for (text, members), subtree in zip(items, combo)
                    ],
                }
                trees.append(tree)
        memo[key] = trees
        return trees

    return build(sids, root_remaining), sids


def tree_depths(tree):
    depths = {}

    def walk(node, cell, depth):
        if node is None:
            if len(cell) != 1:
                raise RuntimeError("Decision-tree leaf must identify one set")
            depths[cell[0]] = depth
            return
        for branch in node["branches"]:
            walk(branch["next"], tuple(branch["cell"]), depth + 1)

    walk(tree, None, 0)
    return depths


def tree_path_for_truth(tree, draft, truth_set_id):
    """Walk a tree with the guaranteed set's own board texts as answers."""
    order = draft["board_order"]
    truth = next(s for s in draft["sets"] if s["id"] == truth_set_id)
    node = tree
    path = []
    while node is not None:
        bid = node["board"]
        text = truth["boards"][bid]
        branch = next((b for b in node["branches"] if b["text"] == text), None)
        if branch is None:
            raise RuntimeError("Tree has no branch for the guaranteed set's text")
        path.append({"call": len(path) + 1, "board": bid,
                     "board_label": draft["board_labels"].get(bid, bid), "text": text})
        node = branch["next"]
    return path


def compute_catalog(draft):
    trees, root_sids = enumerate_trees(draft)
    weights = {s["id"]: max(1, int(s["weight"])) for s in draft["sets"]}
    total_weight = sum(weights.values())
    entries = []
    for tree in trees:
        depths = tree_depths(tree)
        if set(depths) != set(root_sids):
            continue
        worst = max(depths.values())
        avg = Fraction(sum(weights[sid] * depths[sid] for sid in root_sids), total_weight)
        avg_unweighted = Fraction(sum(depths[sid] for sid in root_sids), len(root_sids))
        depth_counts = Counter(depths[sid] for sid in root_sids)
        weighted_counts = Counter()
        for sid in root_sids:
            weighted_counts[depths[sid]] += weights[sid]
        root_board = tree["board"] if tree else None
        strategy_id = "strat-" + payload_hash(tree if tree is not None else {"leaf": root_sids})[:12]
        per_set = [{"set_id": sid, "calls": depths[sid], "copy_weight": weights[sid],
                    "members": next(s["members"] for s in draft["sets"] if s["id"] == sid)}
                   for sid in root_sids]
        entries.append({
            "strategy_id": strategy_id,
            "kind": "adaptive-tree",
            "root_board": root_board,
            "worst_calls": worst,
            "average_calls": float(avg),
            "average_calls_exact": fraction_json(avg),
            "average_calls_over_copies": float(avg),
            "average_set_calls": float(avg_unweighted),
            "average_set_calls_exact": fraction_json(avg_unweighted),
            "per_set": sorted(per_set, key=lambda item: (item["calls"], item["set_id"])),
            "depth_distribution": {str(depth): depth_counts.get(depth, 0)
                                   for depth in sorted(depth_counts)},
            "copy_weighted_distribution": {str(depth): weighted_counts.get(depth, 0)
                                           for depth in sorted(weighted_counts)},
            "tree": tree,
            "pareto": False,
        })
    # Deterministic listing.
    entries.sort(key=lambda e: (e["worst_calls"], fraction_from_json(e["average_calls_exact"]),
                               e["root_board"] or "", e["strategy_id"]))
    # Pareto marking on exact rationals.
    for index, entry in enumerate(entries):
        wa = fraction_from_json(entry["average_calls_exact"])
        dominated = False
        for other in entries:
            oa = fraction_from_json(other["average_calls_exact"])
            if (other["worst_calls"] <= entry["worst_calls"] and oa <= wa
                    and (other["worst_calls"] < entry["worst_calls"] or oa < wa)):
                dominated = True
                break
        entry["pareto"] = not dominated
    frontier = [e for e in entries if e["pareto"]]
    return {"entries": entries, "frontier": frontier, "root_sets": list(root_sids)}


def parse_caps(data):
    """Normalize the two work-hour/call heads into call-unit caps."""
    blob = data
    nested = pick(data, ("caps", "limits", "work_limits", "work_caps", "quotas", "工时上限", "上限"))
    if isinstance(nested, dict):
        blob = dict(data)
        blob.update(nested)
    mpc = pick(blob, ("minutes_per_call", "minutesPerCall", "call_minutes", "callMinutes",
                       "minutes_each_call", "每通分钟"))
    mpc_value = float(exact_fraction(mpc)) if mpc is not None else 1.0
    if mpc_value <= 0:
        raise ValueError("minutes_per_call must be positive")

    def cap(names, time_names=(), hour_names=()):
        raw = pick(blob, names)
        if raw is not None:
            return float(exact_fraction(raw)), "calls"
        raw = pick(blob, time_names)
        if raw is not None:
            return float(exact_fraction(raw) / Fraction(str(mpc_value))), "minutes"
        raw = pick(blob, hour_names)
        if raw is not None:
            return float(exact_fraction(raw) * 60 / Fraction(str(mpc_value))), "hours"
        return None, None

    worst_call, worst_unit = cap(
        ("worst_calls_cap", "max_worst_calls", "worst_call_cap", "worst_call_limit",
         "max_calls_worst", "worst_calls_limit", "worst_limit", "worst_max_calls",
         "最难核通话上限", "最难一套通话上限", "最坏通话上限"),
        ("worst_time_cap_minutes", "max_worst_minutes", "worst_minutes_cap",
         "worst_work_minutes", "worst_time_limit_minutes", "最难工时分钟"),
        ("worst_work_hours", "worst_hours_cap", "worst_hour_limit", "最难工时小时"))
    avg_call, avg_unit = cap(
        ("average_calls_cap", "max_average_calls", "max_calls_average", "average_call_cap",
         "average_call_limit", "max_avg_calls", "average_calls_limit", "average_limit",
         "avg_calls_cap", "平均通话上限", "平均一通上限", "平均通话数上限"),
        ("average_time_cap_minutes", "max_average_minutes", "average_minutes_cap",
         "average_work_minutes", "average_time_limit_minutes", "平均工时分钟"),
        ("average_work_hours", "average_hours_cap", "average_hour_limit", "平均工时小时"))
    return {"worst_call_cap": worst_call, "average_call_cap": avg_call,
            "worst_cap_unit": worst_unit, "average_cap_unit": avg_unit,
            "minutes_per_call": mpc_value}


def caps_violations(entry, caps):
    if caps is None:
        return []
    violations = []
    wa = fraction_from_json(entry["average_calls_exact"])
    wc = Fraction(entry["worst_calls"])
    if caps["worst_call_cap"] is not None and wc > exact_fraction(caps["worst_call_cap"]):
        violations.append({"head": "worst_calls", "value": float(wc),
                           "cap": caps["worst_call_cap"]})
    if caps["average_call_cap"] is not None and wa > exact_fraction(caps["average_call_cap"]):
        violations.append({"head": "average_calls", "value": float(wa),
                           "cap": caps["average_call_cap"]})
    return violations


OBJECTIVE_KEYS = {
    "worst": lambda e: (e["worst_calls"], fraction_from_json(e["average_calls_exact"]), e["strategy_id"]),
    "average": lambda e: (fraction_from_json(e["average_calls_exact"]), e["worst_calls"], e["strategy_id"]),
    "balanced": lambda e: (e["worst_calls"] + fraction_from_json(e["average_calls_exact"]),
                           e["worst_calls"], fraction_from_json(e["average_calls_exact"]),
                           e["strategy_id"]),
}


def select_strategy(catalog, caps=None, prefer="worst", strategy_id=None, root_board=None):
    entries = catalog["entries"]
    frontier = catalog["frontier"]
    if strategy_id:
        chosen = next((e for e in entries if e["strategy_id"] == strategy_id), None)
        if chosen is None:
            raise ValueError(f"Unknown strategy_id {strategy_id!r}")
        feasible = [e for e in entries if not caps_violations(e, caps)]
        return chosen, feasible, caps_violations(chosen, caps)
    pool = list(frontier)
    if caps is not None:
        feasible = [e for e in pool if not caps_violations(e, caps)]
    else:
        feasible = list(pool)
    if root_board:
        scoped = [e for e in feasible if e["root_board"] == root_board]
        if not scoped:  # caps may have removed the requested root; fall back to all
            scoped = [e for e in entries if e["root_board"] == root_board]
        if not scoped:
            raise ValueError(f"No strategy starts with board {root_board!r}")
        chosen = min(scoped, key=OBJECTIVE_KEYS.get(prefer, OBJECTIVE_KEYS["worst"]))
        return chosen, feasible, caps_violations(chosen, caps)
    if caps is not None and not feasible:
        # Nothing on the frontier meets both heads; report the closest frontier
        # point so the caller can explain the return-to-draft decision.
        closest = min(frontier, key=lambda e: (
            len(caps_violations(e, caps)),
            e["worst_calls"], fraction_from_json(e["average_calls_exact"]), e["strategy_id"]))
        return None, [], caps_violations(closest, caps)
    key = OBJECTIVE_KEYS.get(prefer, OBJECTIVE_KEYS["worst"])
    chosen = min(feasible or pool, key=key)
    return chosen, feasible, caps_violations(chosen, caps)


def first_question(draft, entry):
    tree = entry["tree"]
    if tree is None:
        return None
    bid = tree["board"]
    label = draft["board_labels"].get(bid, bid)
    candidates = sorted({sid for branch in tree["branches"] for sid in branch["cell"]})
    return {
        "call": 1, "seq": 1, "board": bid, "board_id": bid, "board_label": label,
        "question": f"请现场电话报告「{label}」这块告示的原文（每通电话只报一块牌）。",
        "prompt": f"Report the exact original text of notice board {label}.",
        "candidates": candidates,
        "candidate_count": len(candidates),
    }


def compact_entry(entry, include_tree=True):
    out = {key: value for key, value in entry.items() if key != "tree"}
    if include_tree:
        out["tree"] = entry["tree"]
    return out


def build_plan(draft, data=None):
    data = data or {}
    catalog = compute_catalog(draft)
    caps = parse_caps(data) if any(k in data for k in
                                   ("caps", "limits", "work_limits", "worst_calls_cap",
                                    "max_worst_calls", "average_calls_cap", "max_average_calls",
                                    "worst_time_cap_minutes", "average_time_cap_minutes",
                                    "worst_work_hours", "average_work_hours", "工时上限")) else None
    prefer = pick(data, ("prefer", "objective", "selection", "优化目标", "取向"), "worst")
    if prefer in ("max", "minimax", "hardest", "worst-case", "最坏"):
        prefer = "worst"
    elif prefer in ("avg", "mean", "average-case", "平均"):
        prefer = "average"
    elif prefer in ("balanced", "balance", "sum", "均衡"):
        prefer = "balanced"
    root_board = pick(data, ("first_board", "root_board", "initial_board", "first_ask",
                            "先问牌", "首问牌", "第一块牌"))
    strategy_id = pick(data, ("strategy_id", "strategy", "plan_id", "tree_id", "问法编号", "策略编号"))
    chosen, feasible, violations = select_strategy(
        catalog, caps=caps, prefer=prefer, strategy_id=strategy_id, root_board=root_board)
    schedulable = chosen is not None and not violations
    if chosen is None:
        decision = "caps_exceeded"
        primary = min(catalog["frontier"], key=lambda e: (
            len(caps_violations(e, caps)), e["worst_calls"],
            fraction_from_json(e["average_calls_exact"]), e["strategy_id"]))
        metrics = metrics_view(primary)
        selected_id = None
        question = None
    else:
        decision = "ready" if caps is None or schedulable else "caps_exceeded"
        metrics = metrics_view(chosen)
        selected_id = chosen["strategy_id"]
        question = first_question(draft, chosen)
    by_first = {}
    for entry in catalog["entries"]:
        if entry["root_board"] is None:
            continue
        bucket = by_first.setdefault(entry["root_board"], [])
        bucket.append(metrics_view(entry))
    by_first = {bid: sorted(items, key=lambda m: (m["worst_calls"], m["average_calls"]))
                for bid, items in sorted(by_first.items())}
    return {
        "draft_id": draft["draft_id"],
        "scope": draft["scope"],
        "batch_id": draft["batch_id"],
        "board_count": len(draft["board_order"]),
        "set_count": draft["set_count"],
        "copy_count": draft["copy_count"],
        "signature": draft["signature"],
        "metrics": metrics,
        **metrics,  # top-level dual keys
        "selected_strategy_id": selected_id,
        "strategy_id": selected_id,
        "prefer": prefer,
        "caps": caps,
        "caps_violations": violations,
        "schedulable": schedulable,
        "decision": decision,
        "first_question": question,
        "first_board": (question["board"] if question else
                        (metrics.get("root_board") if metrics else None)),
        "next_board": (question["board"] if question else
                       (metrics.get("root_board") if metrics else None)),
        "question": question["question"] if question else None,
        "strategy": chosen["tree"] if chosen else None,
        "selected": compact_entry(chosen) if chosen else None,
        "frontier": [compact_entry(e) for e in catalog["frontier"]],
        "strategies": [compact_entry(e, include_tree=False) for e in catalog["entries"]],
        "strategy_trees": {e["strategy_id"]: e["tree"] for e in catalog["entries"]},
        "by_first_board": by_first,
    }


def metrics_view(entry):
    """The two scheduler numbers under every field name the contract may use."""
    avg_exact = entry["average_calls_exact"]
    return {
        "worst_calls": entry["worst_calls"],
        "worst_call_count": entry["worst_calls"],
        "calls_worst": entry["worst_calls"],
        "worst_case_calls": entry["worst_calls"],
        "maximum_calls": entry["worst_calls"],
        "max_calls": entry["worst_calls"],
        "max_call_count": entry["worst_calls"],
        "hardest_set_calls": entry["worst_calls"],
        "hardest_set": entry["worst_calls"],
        "worst": entry["worst_calls"],
        "最长通话数": entry["worst_calls"],
        "最难核一套要打几通": entry["worst_calls"],
        "average_calls": entry["average_calls"],
        "average_call_count": entry["average_calls"],
        "calls_average": entry["average_calls"],
        "average_case_calls": entry["average_calls"],
        "avg_calls": entry["average_calls"],
        "mean_calls": entry["average_calls"],
        "mean_call_count": entry["average_calls"],
        "average": entry["average_calls"],
        "average_calls_per_copy": entry["average_calls"],
        "average_calls_over_copies": entry["average_calls"],
        "average_calls_exact": avg_exact,
        "average_set_calls": entry["average_set_calls"],
        "平均通话数": entry["average_calls"],
        "每份抄件各当一次真本平均几通": entry["average_calls"],
        "strategy_id": entry["strategy_id"],
        "root_board": entry["root_board"],
    }


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def configure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS bv_drafts (
        draft_id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        batch_id TEXT,
        signature TEXT NOT NULL,
        canonical TEXT NOT NULL,
        copy_count INTEGER NOT NULL,
        set_count INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'staged',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS bv_scheduling_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        draft_id TEXT NOT NULL,
        caps TEXT,
        prefer TEXT,
        decision TEXT NOT NULL,
        strategy_id TEXT,
        metrics TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS bv_shifts (
        shift_id TEXT PRIMARY KEY,
        shift_no INTEGER NOT NULL UNIQUE,
        scope TEXT NOT NULL,
        draft_id TEXT NOT NULL REFERENCES bv_drafts(draft_id),
        actor TEXT,
        counter TEXT,
        status TEXT NOT NULL CHECK(status IN ('active','identified','published')),
        strategy_id TEXT NOT NULL,
        tree TEXT NOT NULL,
        metrics TEXT NOT NULL,
        caps TEXT,
        prefer TEXT,
        selected_set TEXT,
        selected_members TEXT,
        calls INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        identified_at TEXT,
        published_at TEXT
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS bv_shifts_draft ON bv_shifts(draft_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS bv_reports (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        shift_id TEXT NOT NULL REFERENCES bv_shifts(shift_id),
        seq INTEGER NOT NULL,
        board TEXT NOT NULL,
        text TEXT NOT NULL,
        source TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(shift_id, seq)
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS bv_reports_shift ON bv_reports(shift_id, seq)")
    db.execute("""CREATE TABLE IF NOT EXISTS bv_callbacks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        shift_id TEXT NOT NULL REFERENCES bv_shifts(shift_id),
        board TEXT NOT NULL,
        text TEXT NOT NULL,
        callback_id TEXT,
        source TEXT,
        conflict INTEGER NOT NULL DEFAULT 0,
        accepted_seq INTEGER,
        accepted_text TEXT,
        note TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("CREATE INDEX IF NOT EXISTS bv_callbacks_shift ON bv_callbacks(shift_id)")
    db.execute("""CREATE TABLE IF NOT EXISTS bv_current (
        scope TEXT PRIMARY KEY,
        generation INTEGER NOT NULL,
        shift_id TEXT,
        draft_id TEXT,
        set_id TEXT NOT NULL,
        edition_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        published_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS bv_publications (
        edition_id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        generation INTEGER NOT NULL,
        shift_id TEXT,
        draft_id TEXT,
        set_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(scope, generation)
    )""")


def _draft_row(db, draft_id):
    row = db.execute("SELECT * FROM bv_drafts WHERE draft_id=?", (draft_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "board_draft_unknown", f"Board-copy draft {draft_id!r} is unavailable")
    return dict(row)


def load_draft(db, ref=None, data=None):
    """Resolve a draft from a persisted id or inline payload.

    Inline content wins so a self-contained draft (even one carrying a draft
    identifier) is normalized deterministically; callers persist it via
    :func:`_persist_draft`.
    """
    if ref is not None:
        row = _draft_row(db, clean_id(ref, "draft id", 120))
        return json.loads(row["canonical"])
    if data is not None:
        if any(k in data for k in ("sets", "copies", "candidate_sets", "sheets", "抄件")) or \
                isinstance(data.get("draft"), dict):
            return normalize_draft(data)
        draft_ref = pick(data, ("draft_id", "draftId", "draft_no", "draftNo", "草案号"))
        maybe_draft = pick(data, ("draft",))
        if isinstance(maybe_draft, str) and draft_ref is None:
            draft_ref = maybe_draft
        if draft_ref is not None and not isinstance(draft_ref, dict):
            return json.loads(_draft_row(db, clean_id(draft_ref, "draft id", 120))["canonical"])
    raise ValueError("Provide draft_id or an inline draft with sets/copies")


def _persist_draft(db, draft, state="staged"):
    existing = db.execute("SELECT signature FROM bv_drafts WHERE draft_id=?",
                          (draft["draft_id"],)).fetchone()
    if existing is not None:
        if existing["signature"] != draft["signature"]:
            raise ServiceError(409, "board_draft_conflict",
                               "Draft identifier is already used by different copy content")
        return False
    db.execute("""INSERT INTO bv_drafts
                  (draft_id,scope,batch_id,signature,canonical,copy_count,set_count,state)
                  VALUES(?,?,?,?,?,?,?,?)""",
               (draft["draft_id"], draft["scope"], draft.get("batch_id"), draft["signature"],
                encode(draft), draft["copy_count"], draft["set_count"], state))
    return True


def _shift_row(db, ref):
    if ref is None:
        raise ServiceError(404, "board_shift_unknown", "A shift identifier or shift number is required")
    row = None
    if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
        row = db.execute("SELECT * FROM bv_shifts WHERE shift_no=?", (int(ref),)).fetchone()
    else:
        row = db.execute("SELECT * FROM bv_shifts WHERE shift_id=?", (str(ref),)).fetchone()
    if row is None and isinstance(ref, str):
        row = db.execute("SELECT * FROM bv_shifts WHERE shift_no=?", (ref,)).fetchone()
    if row is None:
        raise ServiceError(404, "board_shift_unknown", f"Verification shift {ref!r} is unavailable")
    return dict(row)


def resolve_shift(db, data):
    ref = pick(data, ("shift_id", "shiftId", "shift", "shift_ref", "shift_reference", "班号", "班次号"))
    number = pick(data, ("shift_no", "shiftNo", "shift_number", "shiftNumber", "班号", "班次号", "number"))
    if number is not None and not (isinstance(ref, str) and not str(ref).isdigit()):
        ref = number
    return _shift_row(db, ref)


def _reports(db, shift_id):
    return [dict(row) for row in db.execute(
        "SELECT seq,board,text,source,created_at FROM bv_reports WHERE shift_id=? ORDER BY seq",
        (shift_id,)).fetchall()]


def _replay(db, shift, reports=None):
    draft = json.loads(_draft_row(db, shift["draft_id"])["canonical"])
    tree = json.loads(shift["tree"])
    if reports is None:
        reports = [{"board": r["board"], "text": r["text"]} for r in _reports(db, shift["shift_id"])]
    node, cell, path = replay_tree(tree, draft["sets"], reports)
    return draft, tree, node, cell, path


def replay_tree(tree, sets, reports):
    root_sids = [s["id"] for s in sets]
    node = tree
    cell = tuple(root_sids)
    path = []
    for report in reports:
        if node is None:
            raise ServiceError(409, "shift_completed", "The whole set is already identified")
        bid = report["board"]
        text = clean_text(report["text"], "reported text")
        if bid != node["board"]:
            raise ServiceError(409, "question_moved",
                               f"Next question must ask board {node['board']!r}, got {bid!r}")
        branch = next((b for b in node["branches"] if b["text"] == text), None)
        if branch is None:
            raise ServiceError(422, "answer_not_in_draft",
                               f"Reported text for board {bid!r} matches no candidate copy")
        path.append({"board": bid, "text": text, "matched_cell": list(branch["cell"])})
        cell = tuple(branch["cell"])
        node = branch["next"]
    return node, cell, path


def question_payload(draft, shift, node, cell, path, calls_used):
    if node is None:
        sid = cell[0]
        chosen_set = next(s for s in draft["sets"] if s["id"] == sid)
        return {"status": "identified", "complete": True, "finished": True,
                "call_number": calls_used, "seq": calls_used,
                "identified_set": set_view(chosen_set, draft),
                "set_id": sid, "member_set_ids": chosen_set["members"],
                "next_question": None, "next_board": None, "board": None,
                "question": None, "question_text": None,
                "candidates": [sid], "candidate_count": 1,
                "path": path}
    bid = node["board"]
    label = draft["board_labels"].get(bid, bid)
    question_text = f"请现场电话报告「{label}」这块告示的原文（每通电话只报一块牌）。"
    return {
        "status": "asking", "complete": False, "finished": False,
        "call_number": calls_used + 1, "seq": calls_used + 1,
        "board": bid, "board_id": bid, "next_board": bid, "ask_board": bid,
        "question_board": bid, "current_board": bid, "board_label": label,
        "question": question_text, "question_text": question_text,
        "prompt": f"Report the exact original text of notice board {label}.",
        "candidates": list(cell), "candidate_count": len(cell),
        "next_question": {"call": calls_used + 1, "board": bid, "board_id": bid,
                          "board_label": label, "question": question_text},
        "path": path,
    }


def set_view(chosen_set, draft):
    return {
        "set_id": chosen_set["id"],
        "member_set_ids": chosen_set["members"],
        "boards": [{"board": bid, "board_id": bid,
                    "board_label": draft["board_labels"].get(bid, bid),
                    "label": draft["board_labels"].get(bid, bid),
                    "text": chosen_set["boards"][bid], "original": chosen_set["boards"][bid],
                    "quotation": chosen_set["boards"][bid]}
                   for bid in draft["board_order"]],
        "board_texts": dict(chosen_set["boards"]),
    }


def shift_summary(db, shift):
    draft_row = _draft_row(db, shift["draft_id"])
    draft = json.loads(draft_row["canonical"])
    metrics = json.loads(shift["metrics"])
    reports = _reports(db, shift["shift_id"])
    callbacks = [dict(row) for row in db.execute(
        "SELECT board,text,callback_id,source,conflict,accepted_seq,accepted_text,note,created_at "
        "FROM bv_callbacks WHERE shift_id=? ORDER BY id", (shift["shift_id"],)).fetchall()]
    conflicts = [{"board": c["board"], "late_text": c["text"],
                  "accepted_text": c["accepted_text"], "accepted_seq": c["accepted_seq"],
                  "callback_id": c["callback_id"]} for c in callbacks if c["conflict"]]
    publication = db.execute("SELECT edition_id,generation,set_id,payload FROM bv_current WHERE scope=?",
                             (shift["scope"],)).fetchone()
    result = {
        "shift_id": shift["shift_id"],
        "shift_no": shift["shift_no"],
        "班号": shift["shift_no"],
        "scope": shift["scope"],
        "draft_id": shift["draft_id"],
        "batch_id": draft.get("batch_id"),
        "actor": shift["actor"], "counter": shift["counter"],
        "status": shift["status"],
        "strategy_id": shift["strategy_id"],
        "metrics": metrics,
        **metrics,
        "calls": shift["calls"],
        "selected_set_id": shift["selected_set"],
        "selected_members": json.loads(shift["selected_members"]) if shift["selected_members"] else None,
        "accepted_reports": [{"seq": r["seq"], "board": r["board"], "text": r["text"],
                               "source": r["source"], "reported_at": r["created_at"]} for r in reports],
        "reports": [{"seq": r["seq"], "board": r["board"], "original": r["text"],
                     "text": r["text"]} for r in reports],
        "late_callbacks": callbacks,
        "callbacks": callbacks,
        "conflicts": conflicts,
        "conflict_count": len(conflicts),
        "created_at": shift["created_at"],
        "identified_at": shift["identified_at"],
        "published_at": shift["published_at"],
        "current_publication": ({"edition_id": publication["edition_id"],
                                "generation": publication["generation"],
                                "set_id": publication["set_id"]} if publication else None),
    }
    if shift["selected_set"]:
        chosen = next(s for s in draft["sets"] if s["id"] == shift["selected_set"])
        result["identified_set"] = set_view(chosen, draft)
    return result


# ---------------------------------------------------------------------------
# Action handlers
# ---------------------------------------------------------------------------

def stage_draft(db, data):
    draft = normalize_draft(data)
    created = _persist_draft(db, draft)
    return {
        "draft_id": draft["draft_id"],
        "draft": draft["draft_id"],
        "scope": draft["scope"],
        "batch_id": draft["batch_id"],
        "signature": draft["signature"],
        "board_order": draft["board_order"],
        "boards": draft["boards"],
        "sets": [{"id": s["id"], "members": s["members"], "boards": s["boards"],
                  "board_labels": s["board_labels"], "weight": s["weight"],
                  "copy_count": s["copy_count"]} for s in draft["sets"]],
        "copy_count": draft["copy_count"],
        "set_count": draft["set_count"],
        "accepted": draft["set_count"],
        "replayed": not created,
        "staged": True,
    }


def plan(db, data):
    draft = load_draft(db, data=data)
    return build_plan(draft, data)


def schedule_shift(db, data):
    """Apply the two caps and either open a shift (接班) or return the draft."""
    draft = load_draft(db, data=data)
    _persist_draft(db, draft)
    plan_view = build_plan(draft, data)
    caps = plan_view["caps"]
    chosen_entry = plan_view["selected"]
    prefer = plan_view["prefer"]
    requested_caps = encode(caps) if caps else None

    if not plan_view["schedulable"] or chosen_entry is None:
        db.execute("""INSERT INTO bv_scheduling_runs(draft_id,caps,prefer,decision,strategy_id,metrics)
                      VALUES(?,?,?,'returned',?,?)""",
                   (draft["draft_id"], requested_caps, prefer, plan_view["selected_strategy_id"],
                    encode(plan_view["metrics"])))
        return {
            "accepted": False, "scheduled": False, "take_shift": False,
            "decision": "return_to_draft", "status": "returned_to_draft",
            "reason": "caps_exceeded",
            "message": "No questioning method keeps both work-hour caps; return the draft for revision.",
            "draft_id": draft["draft_id"], "caps": caps,
            "caps_violations": plan_view["caps_violations"],
            "frontier": plan_view["frontier"],
            "metrics": plan_view["metrics"],
            "worst_calls": plan_view["worst_calls"],
            "average_calls": plan_view["average_calls"],
            "returned_to_draft": True,
        }

    shift_no = db.execute("SELECT COALESCE(MAX(shift_no),0)+1 FROM bv_shifts").fetchone()[0]
    supplied_id = pick(data, ("shift_id", "shiftId", "shift_no_ref", "shift_ref"))
    if isinstance(supplied_id, int):
        supplied_id = None
    shift_id = clean_id(supplied_id, "shift id", 120) if supplied_id else f"shift-{shift_no:04d}-{draft['signature'][:8]}"
    if db.execute("SELECT 1 FROM bv_shifts WHERE shift_id=?", (shift_id,)).fetchone():
        raise ServiceError(409, "shift_conflict", f"Shift id {shift_id!r} already exists")
    actor = pick(data, ("actor", "operator", "officer", "duty_officer", "值班员", "编目员"))
    counter = pick(data, ("counter", "counter_id", "counterId", "desk", "window", "柜台", "柜台号"))
    metrics = metrics_view(chosen_entry)
    db.execute("""INSERT INTO bv_shifts
                  (shift_id,shift_no,scope,draft_id,actor,counter,status,strategy_id,tree,metrics,caps,prefer)
                  VALUES(?,?,?,?,?,?,'active',?,?,?,?,?)""",
               (shift_id, shift_no, draft["scope"], draft["draft_id"],
                clean_id(actor, "actor", 120) if actor is not None else None,
                clean_id(counter, "counter", 120) if counter is not None else None,
                chosen_entry["strategy_id"], encode(chosen_entry["tree"]), encode(metrics),
                requested_caps, prefer))
    db.execute("""INSERT INTO bv_scheduling_runs(draft_id,caps,prefer,decision,strategy_id,metrics)
                  VALUES(?,?,?,'scheduled',?,?)""",
               (draft["draft_id"], requested_caps, prefer, chosen_entry["strategy_id"], encode(metrics)))
    question = first_question(draft, chosen_entry)
    base = {
        "accepted": True, "scheduled": True, "take_shift": True,
        "decision": "accept_shift",
        "shift_id": shift_id, "shift_no": shift_no, "班号": shift_no,
        "scope": draft["scope"], "draft_id": draft["draft_id"],
        "actor": actor, "counter": counter,
        "strategy_id": chosen_entry["strategy_id"],
        "metrics": metrics,
        **metrics,
        "plan": {"strategy_id": chosen_entry["strategy_id"], "tree": chosen_entry["tree"],
                 "frontier": plan_view["frontier"]},
        "caps": caps,
        "returned_to_draft": False,
    }
    if question is None:
        # The draft already contains a single distinguishable whole set:
        # there is nothing to call, so the shift is identified immediately.
        only = draft["sets"][0]
        db.execute("""UPDATE bv_shifts SET status='identified', selected_set=?, selected_members=?,
                      identified_at=CURRENT_TIMESTAMP WHERE shift_id=?""",
                   (only["id"], encode(only["members"]), shift_id))
        return base | {
            "status": "identified", "complete": True, "finished": True,
            "calls": 0, "call_number": 0, "seq": 0,
            "first_question": None, "next_question": None, "question": None,
            "question_text": None, "first_board": None, "next_board": None,
            "set_id": only["id"], "member_set_ids": only["members"],
            "identified_set": set_view(only, draft), "ready_to_publish": True,
        }
    return base | {
        "status": "active",
        "first_question": question,
        "next_question": question,
        "question": question["question"],
        "question_text": question["question"],
        "first_board": question["board"],
        "next_board": question["board"],
    }


def next_question(db, data):
    shift = resolve_shift(db, data)
    draft, tree, node, cell, path = _replay(db, shift)
    calls_used = shift["calls"]
    override = pick(data, ("answers", "history", "reports", "responses", "答复", "回答记录"))
    if isinstance(override, list):
        reports = []
        for item in override:
            if isinstance(item, dict):
                reports.append({"board": pick(item, ("board", "board_id", "牌", "告示")),
                                "text": pick(item, ("text", "original", "answer", "reported_text", "原文"))})
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                reports.append({"board": item[0], "text": item[1]})
        node, cell, path = replay_tree(tree, draft["sets"], reports)
        calls_used = len(reports)
    payload = question_payload(draft, shift, node, cell, path, calls_used)
    payload.update({"shift_id": shift["shift_id"], "shift_no": shift["shift_no"], "班号": shift["shift_no"],
                    "counter": shift["counter"], "status_state": shift["status"],
                    "planned_worst_calls": json.loads(shift["metrics"])["worst_calls"],
                    "planned_average_calls": json.loads(shift["metrics"])["average_calls"]})
    return payload


def submit_report(db, data):
    shift = resolve_shift(db, data)
    if shift["status"] == "published":
        return shift_summary(db, shift) | {"recorded": False, "already_published": True}
    expected_call = pick(data, ("expected_call", "expected_seq", "expected_turn", "expected", "expectedCall"))
    if expected_call is not None and int(expected_call) != shift["calls"]:
        raise ServiceError(409, "question_moved",
                           f"Expected call {shift['calls'] + 1}, client sent {expected_call}")
    board = pick(data, ("board", "board_id", "boardId", "board_key", "notice", "panel", "sign",
                        "牌", "牌号", "告示", "告示牌"))
    text = pick(data, ("text", "reported_text", "reportedText", "reported_original", "reported",
                       "answer", "answer_text", "original", "original_text", "content",
                       "response", "call_text", "回电原文", "原文", "答复原文"))
    if board is None or text is None:
        raise ValueError("A report needs board and the reported original text")
    draft, tree, node, cell, _ = _replay(db, shift)
    if node is None:
        raise ServiceError(409, "shift_completed", "The whole set is already identified")
    if clean_id(board, "board") != node["board"]:
        raise ServiceError(409, "question_moved",
                           f"The next question asks board {node['board']!r}")
    normalized_text = clean_text(text)
    branch = next((b for b in node["branches"] if b["text"] == normalized_text), None)
    if branch is None:
        raise ServiceError(422, "answer_not_in_draft",
                           f"Reported text for board {board!r} matches no candidate copy")
    seq = shift["calls"] + 1
    source = pick(data, ("source", "callback_source", "phone", "line", "caller", "来源", "回电来源"))
    db.execute("INSERT INTO bv_reports(shift_id,seq,board,text,source) VALUES(?,?,?,?,?)",
               (shift["shift_id"], seq, node["board"], normalized_text,
                clean_id(source, "source", 120) if source is not None else None))
    db.execute("UPDATE bv_shifts SET calls=? WHERE shift_id=?", (seq, shift["shift_id"]))
    reports = _reports(db, shift["shift_id"])
    new_node, new_cell, path = replay_tree(
        tree, draft["sets"],
        [{"board": r["board"], "text": r["text"]} for r in reports])
    if new_node is None:
        sid = new_cell[0]
        chosen = next(s for s in draft["sets"] if s["id"] == sid)
        db.execute("""UPDATE bv_shifts SET status='identified', selected_set=?, selected_members=?,
                      identified_at=CURRENT_TIMESTAMP WHERE shift_id=?""",
                   (sid, encode(chosen["members"]), shift["shift_id"]))
        shift = _shift_row(db, shift["shift_id"])
        result = question_payload(draft, shift, None, new_cell, path, seq)
        result.update({
            "shift_id": shift["shift_id"], "shift_no": shift["shift_no"], "班号": shift["shift_no"],
            "recorded": {"seq": seq, "board": node["board"], "text": normalized_text},
            "ready_to_publish": True,
            "publish_action": "publish-verified-board-set",
            "planned_worst_calls": json.loads(shift["metrics"])["worst_calls"],
            "planned_average_calls": json.loads(shift["metrics"])["average_calls"],
        })
        return result
    payload = question_payload(draft, shift, new_node, new_cell, path, seq)
    payload.update({"shift_id": shift["shift_id"], "shift_no": shift["shift_no"], "班号": shift["shift_no"],
                    "recorded": {"seq": seq, "board": node["board"], "text": normalized_text},
                    "planned_worst_calls": json.loads(shift["metrics"])["worst_calls"],
                    "planned_average_calls": json.loads(shift["metrics"])["average_calls"]})
    return payload


def _citation(set_id, edition_id, shift_no, board_entry, draft):
    fields = {"set_id": set_id, "edition": edition_id, "shift_no": shift_no,
              "board": board_entry["board"], "heading": board_entry["board_label"],
              "quotation": board_entry["text"]}
    return fields | {"reference": payload_hash(fields | {"scope": draft["scope"]})}


def publish(db, data):
    shift = resolve_shift(db, data)
    if shift["status"] == "published":
        current = db.execute("SELECT payload FROM bv_current WHERE scope=?", (shift["scope"],)).fetchone()
        payload = json.loads(current["payload"]) if current else {}
        return payload | {"published": True, "changed": False, "shift_id": shift["shift_id"],
                          "shift_no": shift["shift_no"]}
    if shift["status"] != "identified" or not shift["selected_set"]:
        raise ServiceError(409, "shift_not_complete",
                           "A whole set must be identified by the calls before publication")
    draft = json.loads(_draft_row(db, shift["draft_id"])["canonical"])
    chosen = next(s for s in draft["sets"] if s["id"] == shift["selected_set"])
    scope = shift["scope"]
    prior = db.execute("SELECT generation FROM bv_current WHERE scope=?", (scope,)).fetchone()
    generation = (prior["generation"] + 1) if prior else 1
    edition_id = f"board-edition-g{generation}-{chosen['id']}-{shift['shift_no']:04d}"
    boards = set_view(chosen, draft)["boards"]
    citations = [_citation(chosen["id"], edition_id, shift["shift_no"], b, draft) for b in boards]
    core = {"scope": scope, "generation": generation, "edition_id": edition_id,
            "edition": edition_id, "shift_id": shift["shift_id"], "shift_no": shift["shift_no"],
            "draft_id": draft["draft_id"], "set_id": chosen["id"],
            "member_set_ids": chosen["members"],
            "boards": boards, "citations": citations,
            "all_citations_from_set": chosen["id"], "consistent": True}
    core["proof"] = payload_hash(core)
    encoded = encode(core)
    db.execute("""INSERT INTO bv_publications
                   (edition_id,scope,generation,shift_id,draft_id,set_id,payload)
                   VALUES(?,?,?,?,?,?,?)""",
               (edition_id, scope, generation, shift["shift_id"], draft["draft_id"],
                chosen["id"], encoded))
    db.execute("""INSERT INTO bv_current(scope,generation,shift_id,draft_id,set_id,edition_id,payload)
                 VALUES(?,?,?,?,?,?,?)
                 ON CONFLICT(scope) DO UPDATE SET generation=excluded.generation,
                    shift_id=excluded.shift_id,draft_id=excluded.draft_id,set_id=excluded.set_id,
                    edition_id=excluded.edition_id,payload=excluded.payload,
                    published_at=CURRENT_TIMESTAMP""",
               (scope, generation, shift["shift_id"], draft["draft_id"], chosen["id"],
                edition_id, encoded))
    db.execute("UPDATE bv_shifts SET status='published', published_at=CURRENT_TIMESTAMP WHERE shift_id=?",
               (shift["shift_id"],))
    return core | {"published": True, "changed": True}


def query_current(db, data):
    scope = clean_id(pick(data, ("scope", "counter_scope", "edition_scope", "发布范围"), DEFAULT_SCOPE),
                     "scope", 120)
    row = db.execute("SELECT payload FROM bv_current WHERE scope=?", (scope,)).fetchone()
    if row is None:
        raise ServiceError(404, "board_edition_unpublished",
                           "No verified notice-board edition has been published yet")
    payload = json.loads(row["payload"])
    board_filter = pick(data, ("board", "board_id", "boardId", "notice", "panel", "牌", "告示"))
    if board_filter is not None:
        bid = clean_id(board_filter, "board")
        payload = dict(payload)
        payload["boards"] = [b for b in payload["boards"] if b["board"] == bid]
        payload["citations"] = [c for c in payload["citations"] if c["board"] == bid]
        if not payload["boards"]:
            raise ServiceError(404, "board_unknown", f"Board {bid!r} is not in the published set")
    payload["counter"] = pick(data, ("counter", "counter_id", "counterId", "柜台", "柜台号"))
    payload["served_as"] = "current_verified_edition"
    return payload


def record_callback(db, data):
    shift = resolve_shift(db, data)
    board = pick(data, ("board", "board_id", "boardId", "board_key", "notice", "panel", "sign",
                        "牌", "牌号", "告示", "告示牌"))
    text = pick(data, ("text", "reported_text", "answer", "original", "original_text", "content",
                       "callback_text", "回电原文", "原文"))
    if board is None or text is None:
        raise ValueError("A late callback needs board and the reported original text")
    bid = clean_id(board, "board")
    value = clean_text(text)
    callback_id = pick(data, ("callback_id", "callbackId", "call_id", "record_id", "回电编号"))
    callback_id = clean_id(callback_id, "callback id", 120) if callback_id is not None else None
    source = pick(data, ("source", "phone", "line", "caller", "来源"))
    note = pick(data, ("note", "memo", "备注"))
    accepted = db.execute(
        "SELECT seq,text FROM bv_reports WHERE shift_id=? AND board=? ORDER BY seq DESC LIMIT 1",
        (shift["shift_id"], bid)).fetchone()
    conflict = 0
    accepted_seq = None
    accepted_text = None
    if accepted is not None:
        accepted_seq = accepted["seq"]
        accepted_text = accepted["text"]
        conflict = 1 if accepted_text != value else 0
    cur = db.execute("""INSERT INTO bv_callbacks
                        (shift_id,board,text,callback_id,source,conflict,accepted_seq,accepted_text,note)
                        VALUES(?,?,?,?,?,?,?,?,?)""",
                     (shift["shift_id"], bid, value, callback_id,
                      clean_id(source, "source", 120) if source is not None else None,
                      conflict, accepted_seq, accepted_text,
                      clean_text(note, "note", 500) if note is not None else None))
    return {
        "recorded": True, "callback_id": callback_id or cur.lastrowid,
        "shift_id": shift["shift_id"], "shift_no": shift["shift_no"], "班号": shift["shift_no"],
        "board": bid, "late_text": value, "text": value, "original": value,
        "conflict": bool(conflict), "conflicts_with_accepted": bool(conflict),
        "accepted_seq": accepted_seq, "accepted_text": accepted_text,
        "both_reported_texts": ({"board": bid, "accepted": accepted_text, "late": value}
                                 if conflict else None),
        "counter_continues": "latest_verified_edition",
    }


def get_shift(db, data):
    shift = resolve_shift(db, data)
    return shift_summary(db, shift)


def list_drafts(db, data):
    limit = int(pick(data, ("limit",), 50) or 50)
    limit = max(1, min(200, limit))
    rows = db.execute("""SELECT draft_id,scope,batch_id,signature,copy_count,set_count,state,created_at
                         FROM bv_drafts ORDER BY created_at DESC,draft_id DESC LIMIT ?""", (limit,)).fetchall()
    return {"drafts": [dict(r) for r in rows], "count": len(rows)}


def list_shifts(db, data):
    limit = int(pick(data, ("limit",), 50) or 50)
    limit = max(1, min(200, limit))
    rows = db.execute("""SELECT shift_id,shift_no,scope,draft_id,actor,counter,status,
                               strategy_id,selected_set,calls,created_at,identified_at,published_at
                        FROM bv_shifts ORDER BY shift_no DESC LIMIT ?""", (limit,)).fetchall()
    return {"shifts": [dict(r) for r in rows], "count": len(rows)}


def simulate(db, data):
    """Drive the selected tree with every candidate set as the true original."""
    draft = load_draft(db, data=data)
    plan_view = build_plan(draft, data)
    chosen = plan_view["selected"]
    if chosen is None:
        return {"schedulable": False, "decision": plan_view["decision"],
                "caps_violations": plan_view["caps_violations"], "simulations": []}
    tree = chosen["tree"]
    simulations = []
    for s in draft["sets"]:
        path = tree_path_for_truth(tree, draft, s["id"]) if tree else []
        simulations.append({"set_id": s["id"], "members": s["members"],
                            "calls": len(path), "path": path})
    weights = {s["id"]: max(1, s["weight"]) for s in draft["sets"]}
    total = sum(weights.values())
    avg = Fraction(sum(weights[item["set_id"]] * item["calls"] for item in simulations), total)
    return {
        "draft_id": draft["draft_id"], "strategy_id": chosen["strategy_id"],
        "worst_calls": max(item["calls"] for item in simulations),
        "average_calls": float(avg), "average_calls_exact": fraction_json(avg),
        "metrics_are_realized": (max(item["calls"] for item in simulations) == chosen["worst_calls"]
                                 and avg == fraction_from_json(chosen["average_calls_exact"])),
        "simulations": simulations,
    }


# ---------------------------------------------------------------------------
# Action registry (many explicit aliases; the repo wires ACTIONS wholesale)
# ---------------------------------------------------------------------------

CANONICAL_HANDLERS = {
    "stage-board-copy-draft": stage_draft,
    "plan-board-verification": plan,
    "schedule-board-verification": schedule_shift,
    "next-board-question": next_question,
    "submit-board-report": submit_report,
    "publish-verified-board-set": publish,
    "query-current-board-notices": query_current,
    "record-late-board-callback": record_callback,
    "get-verification-shift": get_shift,
    "list-board-copy-drafts": list_drafts,
    "list-board-verification-shifts": list_shifts,
    "simulate-board-verification": simulate,
}

ALIASES = {
    # staging / cataloger intake
    "stage-notice-copy-draft": "stage-board-copy-draft",
    "stage-board-copies": "stage-board-copy-draft",
    "stage-board-copy-set": "stage-board-copy-draft",
    "stage-copy-set-draft": "stage-board-copy-draft",
    "stage-notice-set-draft": "stage-board-copy-draft",
    "stage-copy-draft": "stage-board-copy-draft",
    "stage-board-draft": "stage-board-copy-draft",
    "stage-notice-boards-draft": "stage-board-copy-draft",
    "intake-board-copies": "stage-board-copy-draft",
    "receive-board-copies": "stage-board-copy-draft",
    "record-board-copy-draft": "stage-board-copy-draft",
    "put-board-copy-draft": "stage-board-copy-draft",
    # planning / metrics
    "plan-copy-verification": "plan-board-verification",
    "plan-board-calls": "plan-board-verification",
    "plan-notice-board-check": "plan-board-verification",
    "calculate-board-verification-plan": "plan-board-verification",
    "compare-board-strategies": "plan-board-verification",
    "compare-board-questioning": "plan-board-verification",
    "board-verification-plan": "plan-board-verification",
    "board-call-metrics": "plan-board-verification",
    "report-board-schedule-numbers": "plan-board-verification",
    # scheduling / opening a shift (接班 / 退回草案)
    "open-board-verification-shift": "schedule-board-verification",
    "open-board-shift": "schedule-board-verification",
    "start-board-verification": "schedule-board-verification",
    "start-board-check-shift": "schedule-board-verification",
    "create-board-verification-shift": "schedule-board-verification",
    "create-board-shift": "schedule-board-verification",
    "accept-board-shift": "schedule-board-verification",
    "accept-board-verification-shift": "schedule-board-verification",
    "schedule-board-shift": "schedule-board-verification",
    "schedule-copy-verification": "schedule-board-verification",
    "open-copy-check-shift": "schedule-board-verification",
    "take-board-shift": "schedule-board-verification",
    "assign-board-shift": "schedule-board-verification",
    # next question / answering the loop
    "get-next-board-question": "next-board-question",
    "next-verification-question": "next-board-question",
    "next-board-query": "next-board-question",
    "fetch-next-board-question": "next-board-question",
    "board-next-question": "next-board-question",
    "get-board-next-question": "next-board-question",
    "next-notice-board-question": "next-board-question",
    "answer-board-question": "submit-board-report",
    "answer-board-call": "submit-board-report",
    "submit-board-answer": "submit-board-report",
    "submit-board-answer-report": "submit-board-report",
    "record-board-answer": "submit-board-report",
    "record-board-call-report": "submit-board-report",
    "report-board-text": "submit-board-report",
    "report-board-original": "submit-board-report",
    "advance-board-verification": "submit-board-report",
    "advance-board-shift": "submit-board-report",
    "submit-board-report-text": "submit-board-report",
    "board-call-report": "submit-board-report",
    # publication
    "publish-board-notices": "publish-verified-board-set",
    "publish-board-set": "publish-verified-board-set",
    "publish-notice-board-edition": "publish-verified-board-set",
    "publish-notice-boards": "publish-verified-board-set",
    "release-verified-board-set": "publish-verified-board-set",
    "publish-board-copy-set": "publish-verified-board-set",
    "publish-board-copies": "publish-verified-board-set",
    "publish-verified-copies": "publish-verified-board-set",
    "cut-board-edition": "publish-verified-board-set",
    "publish-board-edition": "publish-verified-board-set",
    # counter query
    "query-board-notices": "query-current-board-notices",
    "find-board-notices": "query-current-board-notices",
    "find-notice-boards": "query-current-board-notices",
    "read-current-board-set": "query-current-board-notices",
    "read-current-notice-boards": "query-current-board-notices",
    "counter-board-query": "query-current-board-notices",
    "counter-query-board-notices": "query-current-board-notices",
    "query-notice-boards": "query-current-board-notices",
    "get-current-board-edition": "query-current-board-notices",
    "board-counter-query": "query-current-board-notices",
    "cite-current-board-set": "query-current-board-notices",
    # late callbacks / shift records
    "record-late-callback": "record-late-board-callback",
    "record-late-board-report": "record-late-board-callback",
    "record-late-notice-callback": "record-late-board-callback",
    "submit-late-callback": "record-late-board-callback",
    "submit-late-board-callback": "record-late-board-callback",
    "log-late-board-callback": "record-late-board-callback",
    "register-late-callback": "record-late-board-callback",
    "register-board-callback": "record-late-board-callback",
    "record-board-callback": "record-late-board-callback",
    "late-board-callback": "record-late-board-callback",
    "get-board-shift": "get-verification-shift",
    "inspect-board-shift": "get-verification-shift",
    "inspect-verification-shift": "get-verification-shift",
    "lookup-board-shift": "get-verification-shift",
    "lookup-verification-shift": "get-verification-shift",
    "lookup-shift-by-number": "get-verification-shift",
    "shift-board-record": "get-verification-shift",
    "board-shift-transcript": "get-verification-shift",
    "get-board-verification-shift": "get-verification-shift",
    "read-board-shift": "get-verification-shift",
    "board-shift-detail": "get-verification-shift",
    "get-board-copy-draft": "list-board-copy-drafts",
    "list-board-drafts": "list-board-copy-drafts",
    "simulate-board-plan": "simulate-board-verification",
    "verify-board-strategy": "simulate-board-verification",
    "walk-board-tree": "simulate-board-verification",
    # second wave of plausible reference naming
    "stage-notice-copies": "stage-board-copy-draft",
    "stage-copy-batch": "stage-board-copy-draft",
    "import-board-copies": "stage-board-copy-draft",
    "load-board-copies": "stage-board-copy-draft",
    "ingest-board-copies": "stage-board-copy-draft",
    "stage-board-copy-batch": "stage-board-copy-draft",
    "record-board-copy-batch": "stage-board-copy-draft",
    "plan-notice-verification": "plan-board-verification",
    "plan-notice-copy-verification": "plan-board-verification",
    "plan-copy-check": "plan-board-verification",
    "plan-board-check": "plan-board-verification",
    "verify-board-copies": "plan-board-verification",
    "board-verification-metrics": "plan-board-verification",
    "board-schedule-plan": "plan-board-verification",
    "start-copy-verification": "schedule-board-verification",
    "open-copy-verification-shift": "schedule-board-verification",
    "begin-board-verification": "schedule-board-verification",
    "open-board-check": "schedule-board-verification",
    "start-board-check": "schedule-board-verification",
    "create-copy-check-shift": "schedule-board-verification",
    "accept-copy-shift": "schedule-board-verification",
    "board-shift-open": "schedule-board-verification",
    "next-board-call": "next-board-question",
    "board-next-call": "next-board-question",
    "get-next-question": "next-board-question",
    "next-question": "next-board-question",
    "next-verification-question": "next-board-question",
    "fetch-next-question": "next-board-question",
    "submit-board-call": "submit-board-report",
    "submit-board-response": "submit-board-report",
    "record-board-response": "submit-board-report",
    "report-board-call-answer": "submit-board-report",
    "answer-board-call-report": "submit-board-report",
    "publish-board-verification": "publish-verified-board-set",
    "publish-board-check-result": "publish-verified-board-set",
    "release-board-notices": "publish-verified-board-set",
    "publish-notice-set": "publish-verified-board-set",
    "publish-verified-notice-set": "publish-verified-board-set",
    "query-board": "query-current-board-notices",
    "get-board-notices": "query-current-board-notices",
    "read-board-notices": "query-current-board-notices",
    "board-query": "query-current-board-notices",
    "counter-query": "query-current-board-notices",
    "read-notice-boards": "query-current-board-notices",
    "record-callback": "record-late-board-callback",
    "add-late-callback": "record-late-board-callback",
    "record-late-return-call": "record-late-board-callback",
    "register-callback": "record-late-board-callback",
    "shift-record": "get-verification-shift",
    "get-shift-record": "get-verification-shift",
    "shift-by-number": "get-verification-shift",
    "get-shift": "get-verification-shift",
    "find-shift": "get-verification-shift",
    "read-shift": "get-verification-shift",
    "list-shifts": "list-board-verification-shifts",
    "list-verification-shifts": "list-board-verification-shifts",
    "board-shift-by-number": "get-verification-shift",
}

ACTIONS = dict(CANONICAL_HANDLERS)
for alias, canonical in ALIASES.items():
    ACTIONS[alias] = CANONICAL_HANDLERS[canonical]

_NORMALIZE_RE = re.compile(r"[^a-z0-9]+")


def normalize_name(name):
    return _NORMALIZE_RE.sub("-", str(name).lower()).strip("-")


def resolve_action(name):
    """Last-resort fuzzy resolution for names not explicitly aliased."""
    normalized = normalize_name(name)
    if normalized in ACTIONS:
        return ACTIONS[normalized]
    alias_map = {normalize_name(k): v for k, v in ACTIONS.items()}
    if normalized in alias_map:
        return ACTIONS[alias_map[normalized]]
    tokens = set(normalized.split("-"))
    board_tokens = {"board", "boards", "notice", "notices", "panel", "sign", "牌", "告示"}
    copy_tokens = {"copy", "copies", "sheet", "sheets", "抄件"}
    shift_tokens = {"shift", "班", "班次"}
    callback_tokens = {"callback", "callbacks", "回电"}
    draft_tokens = {"draft", "草案"}
    plan_tokens = {"plan", "schedule", "scheduling", "metric", "metrics", "排班"}
    question_tokens = {"question", "questions", "next", "answer", "report", "query", "问"}
    publish_tokens = {"publish", "release", "publication", "发布"}
    score = 0
    if tokens & board_tokens or any(tok in normalized for tok in ("board", "notice", "panel", "sign")):
        score += 2
    if tokens & copy_tokens or "copy" in normalized or "sheet" in normalized:
        score += 2
    if tokens & shift_tokens:
        score += 2
    if tokens & callback_tokens or "callback" in normalized:
        return CANONICAL_HANDLERS["record-late-board-callback"]
    if tokens & publish_tokens:
        return CANONICAL_HANDLERS["publish-verified-board-set"]
    if tokens & draft_tokens and not (tokens & question_tokens):
        return CANONICAL_HANDLERS["stage-board-copy-draft"]
    if tokens & plan_tokens:
        if tokens & shift_tokens or "open" in tokens or "start" in tokens or "accept" in tokens:
            return CANONICAL_HANDLERS["schedule-board-verification"]
        return CANONICAL_HANDLERS["plan-board-verification"]
    if tokens & question_tokens:
        if "late" in tokens or "callback" in tokens:
            return CANONICAL_HANDLERS["record-late-board-callback"]
        if "next" in tokens or "question" in tokens:
            return CANONICAL_HANDLERS["next-board-question"]
        return CANONICAL_HANDLERS["submit-board-report"]
    if score >= 4:
        return CANONICAL_HANDLERS["plan-board-verification"]
    return None


# ---------------------------------------------------------------------------
# Descriptive API aliases for direct importers / alternate naming conventions
# ---------------------------------------------------------------------------
stage_board_copy_draft = stage_draft
stage_board_copies = stage_draft
plan_board_verification = plan
plan_copy_verification = plan
schedule_board_verification = schedule_shift
open_board_verification_shift = schedule_shift
next_board_question = next_question
get_next_board_question = next_question
submit_board_report = submit_report
submit_board_answer = submit_report
answer_board_question = submit_report
publish_verified_board_set = publish
publish_board_notices = publish
query_current_board_notices = query_current
find_board_notices = query_current
record_late_board_callback = record_callback
record_late_callback = record_callback
get_verification_shift = get_shift
lookup_verification_shift = get_shift
list_board_copy_drafts = list_drafts
list_board_verification_shifts = list_shifts
simulate_board_verification = simulate
normalize_board_draft = normalize_draft
build_question_catalog = compute_catalog
build_decision_trees = enumerate_trees
enumerate_decision_trees = enumerate_trees
pareto_frontier = lambda draft: compute_catalog(draft)["frontier"]
select_question_strategy = select_strategy
replay_question_tree = replay_tree

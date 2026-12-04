from collections import Counter

from app.jsoncodec import digest, integer, text

# A route revision is the same catalog id across adjustments.  Receipts only
# move current ranking when the four ranking-relevant projections are identical
# to the version that was recommended when the verification was recorded.
# A rename (title/name/...) leaves this signature untouched.
RANK_FIELDS = ("from", "to", "minutes", "guides")
SIGNATURE_KEYS = ("route_signature", "route_sig", "route_fingerprint", "version_signature")


def route_signature(route):
    """Canonical projection of the fields that bind a receipt to a route version."""
    guides = route.get("guides")
    return {
        "from": route.get("from"),
        "to": route.get("to"),
        "minutes": route.get("minutes"),
        "guides": list(guides) if isinstance(guides, (list, tuple)) else guides,
    }


def signature_digest(signature):
    return digest(signature)


def _as_projection(value):
    if isinstance(value, dict):
        if all(field in value for field in ("from", "to", "minutes")) or "guides" in value:
            guides = value.get("guides")
            return {"from": value.get("from"), "to": value.get("to"),
                    "minutes": value.get("minutes"),
                    "guides": list(guides) if isinstance(guides, (list, tuple)) else guides}
        return None
    if isinstance(value, (list, tuple)) and len(value) == 4:
        guides = value[3]
        return {"from": value[0], "to": value[1], "minutes": value[2],
                "guides": list(guides) if isinstance(guides, (list, tuple)) else guides}
    return None


def signatures_match(bound, current):
    if isinstance(bound, str):
        return bound == signature_digest(current)
    projection = _as_projection(bound)
    if projection is None:
        return False
    return (projection["from"] == current["from"]
            and projection["to"] == current["to"]
            and projection["minutes"] == current["minutes"]
            and list(projection["guides"] or []) == list(current["guides"] or []))


def receipt_is_current(receipt, route):
    """Whether a recorded receipt belongs to this exact ranking-relevant route version."""
    if receipt.get("route") != route.get("id"):
        return False
    bound = None
    for key in SIGNATURE_KEYS:
        if receipt.get(key) is not None:
            bound = receipt[key]
            break
    if bound is None and all(f"route_{field}" in receipt for field in ("from", "to", "minutes")):
        bound = {field: receipt.get(f"route_{field}") for field in RANK_FIELDS}
        if "route_guides" in receipt:
            bound["guides"] = receipt["route_guides"]
    if bound is None:
        # Receipts written before version binding exist have no projection; keep
        # counting them by route identity (legacy evidence).
        return True
    return signatures_match(bound, route_signature(route))


def receipt_in_window(row, minute, lookback):
    observed = row.get("minute")
    return (row.get("kind") == "receipt"
            and type(observed) is int
            and minute - lookback < observed <= minute
            and type(row.get("arrived")) is bool
            and isinstance(row.get("route"), str))


def recent_evidence(records, minute, lookback):
    trials, arrivals = Counter(), Counter()
    for row in records:
        if not receipt_in_window(row, minute, lookback):
            continue
        trials[row["route"]] += 1
        arrivals[row["route"]] += row["arrived"]
    return trials, arrivals


def route_evidence(records, route, minute, lookback):
    """Count one vote per current receipt document bound to this route version."""
    trials = arrivals = 0
    for row in records:
        if not receipt_in_window(row, minute, lookback):
            continue
        if receipt_is_current(row, route):
            trials += 1
            arrivals += 1 if row["arrived"] else 0
    return trials, arrivals


def route_request(query):
    start = text(query.get("from"), "入口", 50)
    end = text(query.get("to"), "出口", 50)
    minute = integer(query.get("minute"), "查询分钟")
    requirements = query.get("required", [])
    if not isinstance(requirements, list) or len(requirements) > 8:
        raise ValueError("导引要求应为至多八项的列表")
    return start, end, minute, {text(value, "导引要求", 30) for value in requirements}


def parameters(policy):
    prior_tries = integer(policy.get("prior_tries"), "平滑回执数", 1, 100)
    prior_rate = policy.get("prior_rate")
    cost = policy.get("minute_cost")
    if any(type(value) not in (int, float) or not 0 <= value <= 1 for value in (prior_rate, cost)):
        raise ValueError("基础抵达率和每分钟代价须在 0–1 范围内")
    return prior_tries, prior_rate, cost, integer(policy.get("lookback"), "回执时间窗", 1, 60_000)

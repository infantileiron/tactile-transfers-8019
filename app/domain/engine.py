from .calibration import parameters, route_evidence, route_request


def evaluate(query, records, policy, context):
    start, end, minute, requirements = route_request(query)
    prior_tries, prior_rate, cost, lookback = parameters(policy)
    items = []
    degraded = 0
    for row in records:
        if row.get("kind") != "route" or (row.get("from"), row.get("to")) != (start, end):
            continue
        travel = row.get("minutes")
        guides = row.get("guides")
        if type(travel) is not int or travel <= 0 or not isinstance(guides, list) or not all(
            isinstance(value, str) for value in guides
        ):
            degraded += 1
            continue
        if row.get("available") is not True or requirements - set(guides):
            continue
        key = row["id"]
        trials, arrivals = route_evidence(records, row, minute, lookback)
        arrived = (arrivals + prior_tries * prior_rate) / (trials + prior_tries)
        items.append({"id": key, "title": row.get("title", key), "minutes": travel,
                      "guided_by": guides, "evidence": trials, "estimated_arrival": round(arrived, 6),
                      "basis": "local_receipts" if trials else "baseline",
                      "score": round(arrived - cost * travel, 6)})
    items.sort(key=lambda item: (-item["score"], item["minutes"], item["id"]))
    return {"items": items, "degraded_routes": degraded, "receipt_window_minutes": lookback}

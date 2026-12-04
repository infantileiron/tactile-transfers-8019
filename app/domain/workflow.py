from hashlib import sha256

from app.domain.calibration import route_signature
from app.jsoncodec import integer, text


def _receipt_id(actor, reference):
    return "TG-RC-" + sha256(f"{actor}\0{reference}".encode()).hexdigest()[:24]


def _binding_for(selected, records, context):
    """Signature of the recommended route version the receipt is attributed to."""
    signatures = context.get("route_signatures") if isinstance(context, dict) else None
    if isinstance(signatures, dict) and selected in signatures:
        signature = signatures[selected]
        return dict(signature) if isinstance(signature, dict) else signature
    route = next((row for row in records
                  if row.get("id") == selected and row.get("kind") == "route"), None)
    return route_signature(route) if route is not None else None


def apply(command, payload, records, policy, context):
    selected = text(payload.get("route"), "导引段", 70)
    route = next((row for row in records if row["id"] == selected and row.get("kind") == "route"), None)
    binding = _binding_for(selected, records, context)
    if route is None and binding is None:
        raise ValueError("没有该导引段")
    if command == "close-route":
        reason = text(payload.get("reason"), "停用原因", 100)
        return {"changes": [{**route, "available": False, "closure": reason}],
                "response": {"closed": selected}}
    if command != "verify-arrival":
        raise ValueError("未知导引操作")
    actor = context["actor"] if isinstance(context, dict) else context.get("actor")
    reference = text(payload.get("receipt"), "核验单号", 80)
    key = _receipt_id(actor, reference)
    minute = integer(payload.get("minute"), "到达实测分钟")
    arrived = payload.get("arrived")
    if type(arrived) is not bool:
        raise ValueError("抵达状态须为布尔值")
    observed = {"id": key, "kind": "receipt", "route": selected, "arrived": arrived, "minute": minute,
                "verified_by": actor}
    if binding is not None:
        # Bind the receipt to the ranking-relevant projection of the route
        # version recommended when the verification was archived.
        observed["route_signature"] = binding
    generation = context.get("generation") if isinstance(context, dict) else None
    if isinstance(generation, int):
        observed["attributed_generation"] = generation
    existing = next((row for row in records if row["id"] == key and row.get("kind") == "receipt"), None)
    if existing is None:
        return {"changes": [observed],
                "response": {"receipt_id": key, "duplicate": False, "corrected": False}}
    # The client-controlled verification facts identify a submission.  The
    # route_signature/attribution are server-side lineage captured at first
    # archival and stay attached to the receipt across status corrections.
    same_submission = (existing.get("arrived") == arrived
                       and existing.get("minute") == minute
                       and existing.get("route") == selected
                       and existing.get("verified_by") == actor)
    if same_submission:
        # Exact replay is a duplicate: no second vote and no overwrite of a
        # later correction (the service idempotency key normally short-circuits
        # this before apply, but the domain level stays idempotent too).
        return {"changes": [],
                "response": {"receipt_id": key, "duplicate": True, "corrected": False}}
    correctable = (existing.get("route") == selected
                   and existing.get("minute") == minute
                   and existing.get("verified_by") == actor
                   and type(existing.get("arrived")) is bool)
    if correctable:
        # Same receipt number correcting its arrival status becomes a new
        # revision of the SAME receipt id, so calibration still counts one
        # trial with the corrected state and the original version binding.
        corrected = {**existing, "arrived": arrived}
        return {"changes": [corrected],
                "response": {"receipt_id": key, "duplicate": True, "corrected": True}}
    raise ValueError("核验单号已有其他内容")

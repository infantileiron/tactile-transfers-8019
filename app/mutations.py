from app.domain import contracts
from app.domain.calibration import route_signature
from app.domain.contracts import COMMANDS
from app.domain.workflow import apply
from app.errors import BusinessError, Conflict
from app.inventory import (change_number, ingest, latest_route_bodies_from_changes,
                           rows_at_head, snapshot_digest)
from app.jsoncodec import dump, object_value, text
from app.policies import get, stage
from app.releases import checked_snapshot, latest_published_routes, publish, require_generation
from app.search import context_for, execute


def operate(db, actor, command, payload, expected):
    command = text(command, "command", 70)
    if command not in COMMANDS:
        raise BusinessError("Unknown business operation")
    if command not in getattr(contracts, "VIEWER_COMMANDS", ()):
        actor.require("edit")
    if any(piece in command for piece in ("publish", "activate", "kill", "rollback", "embargo",
                                          "blackout", "access", "permission", "retire", "revoke", "close",
                                          "halt", "release")) and command not in getattr(contracts, "VIEWER_COMMANDS", ()):
        actor.require("publish")
    request = object_value(payload, "operation payload")
    current = require_generation(db, expected)
    if current is None:
        raise BusinessError("Publish a catalog before applying operations")
    current_records = rows_at_head(db)
    draft_diverged = (current["high_water"] != change_number(db)
                      or current["checksum"] != snapshot_digest(current_records))
    receipt_command = command == "verify-arrival"
    # Receipts are evidence that must still be archived while a route revision is
    # unpublished or after a route has been pulled; they must not promote the
    # pending draft themselves.  Route mutations keep the explicit-publish guard.
    if draft_diverged and not receipt_command:
        raise Conflict("A draft differs from the live release. Publish it explicitly before operating.")
    revision = current["revision"]
    policy = get(db, revision)
    context = context_for(actor, current, request)
    apply_records = [row[2] for row in current_records]
    if receipt_command:
        published = checked_snapshot(db, current)
        # Attribute the receipt to the route version currently recommended by the
        # live release (the published projection of entry/exit/duration/guides).
        context["route_signatures"] = {
            body["id"]: route_signature(body)
            for _, _, body in published if body.get("kind") == "route"
        }
        # A route already tombstoned/withdrawn at head or absent from the live
        # snapshot can still be the subject of a late receipt; recover its last
        # published version so the record is accepted and correctly attributed.
        known_route_ids = {record.get("id") for record in apply_records
                           if record.get("kind") == "route"}
        apply_records = apply_records + [
            body for _, _, body in published
            if body.get("kind") == "route" and body.get("id") not in known_route_ids
        ]
        for route_id, body in latest_published_routes(db).items():
            context["route_signatures"].setdefault(route_id, route_signature(body))
            if route_id not in known_route_ids:
                apply_records.append(body)
                known_route_ids.add(route_id)
        for route_id, body in latest_route_bodies_from_changes(db).items():
            context["route_signatures"].setdefault(route_id, route_signature(body))
            if route_id not in known_route_ids:
                apply_records.append(body)
                known_route_ids.add(route_id)
    try:
        result = object_value(apply(command, request, apply_records, policy, context), "operation result")
    except (ValueError, TypeError, KeyError, OverflowError) as error:
        raise BusinessError(str(error)[:300]) from error
    changes = result.get("changes", [])
    if not isinstance(changes, list):
        raise BusinessError("Business operation must emit a list of changes")
    versions = {row[0]: row[1] for row in db.execute("SELECT id,sequence FROM documents")}
    events = []
    for row in changes:
        item = dict(object_value(row, "emitted record"))
        key = item.get("id")
        withdrawal = item.pop("withdrawn", False)
        sequence = versions.get(key, 0) + 1
        versions[key] = sequence
        events.append({"id": key, "sequence": sequence, "record": item, "withdrawn": withdrawal})
    if events:
        ingest(db, events)
    if "policy" in result:
        proposed = object_value(result["policy"], "emitted policy")
        revision = stage(db, proposed, actor.name)["revision"]
        if revision != current["revision"]:
            actor.require("publish")
    if events or revision != current["revision"]:
        # Validate supported query shapes before the atomic mutation is published.
        from app.domain.contracts import DEMOS
        updated = [row[2] for row in rows_at_head(db)]
        policy = get(db, revision)
        for query, _ in DEMOS:
            execute(query, updated, policy, context_for(actor, current, query))
        if not receipt_command:
            # Route/policy mutations are promoted through a new release.  Receipts
            # are evidence: they stay at head and live_search merges the latest
            # receipt state with the published route snapshot, so they affect the
            # next ranking without ever promoting an unpublished route draft.
            current = publish(db, revision, expected, actor.name)
    response = object_value(result.get("response", {}), "operation response")
    dump(response)
    return {"response": response, "changed": [event["id"] for event in events],
            "generation": current["generation"], "revision": current["revision"]}

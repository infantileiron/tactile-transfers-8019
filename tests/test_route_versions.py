"""Route-number reuse and late verification receipt attribution.

Covers the operational rules from the route-adjustment brief:

* adjusted routes may keep their original id (versioned revisions);
* late receipts are attributed to the recommended route version and are still
  accepted when that route has been closed or tombstoned;
* receipts move current ranking only when entry/exit/duration/guidance are all
  unchanged -- a name-only revision keeps counting;
* one receipt may correct its arrival status; an idempotent retry of the
  original submission neither double-counts nor wipes the correction;
* unpublished drafts still collect receipts and the next query ranks with
  qualifying receipts, while recommended routes stay the published set.
"""

import http.client
import json
import unittest
from threading import Thread

from app.domain.calibration import route_signature
from app.domain.contracts import POLICY
from app.domain.engine import evaluate
from app.domain.workflow import apply
from app.http_api import create_server
from tests.support import CatalogCase, PUBLISHER, VIEWER

VIEW_TOKEN = "route-version-viewer-token-0001"
PUBLISH_TOKEN = "route-version-publisher-token-0002"

QUERY = {"from": "河门", "to": "展厅", "required": ["tactile"], "minute": 495}
STAIRS_QUERY = {"from": "河门", "to": "展厅", "required": ["stairs"], "minute": 495}


def item_for(result, route_id):
    return next(item for item in result["items"] if item["id"] == route_id)


class RouteSignatureUnitTests(unittest.TestCase):
    def evaluate_route(self, route, receipts, query=None):
        records = [route, *receipts]
        return evaluate(query or QUERY, records, POLICY, {})

    def route(self, route_id="RV", **overrides):
        row = {"id": route_id, "kind": "route", "title": "签名路线", "from": "河门",
               "to": "展厅", "minutes": 10, "guides": ["tactile"], "available": True}
        row.update(overrides)
        return row

    def receipt(self, route_id="RV", arrived=True, minute=494, signature=None,
                binding_key="route_signature"):
        row = {"id": "RC-" + route_id + str(minute) + str(arrived), "kind": "receipt",
               "route": route_id, "minute": minute, "arrived": arrived}
        if signature is not None:
            row[binding_key] = signature
        return row

    def test_matching_projection_counts_and_changed_rank_fields_do_not(self):
        route = self.route()
        matching = self.receipt(signature=route_signature(route))
        changed = self.route(minutes=11)
        stale = self.receipt(arrived=False, signature=route_signature(changed))
        result = self.evaluate_route(route, [matching, stale])
        item = item_for(result, "RV")
        # Only the receipt bound to the current (minutes=10) projection votes.
        self.assertEqual((item["evidence"], item["estimated_arrival"]), (1, 0.72))

    def test_name_only_revision_keeps_the_signature(self):
        old = self.route(title="旧名称")
        renamed = self.route(title="新名称")
        self.assertEqual(route_signature(old), route_signature(renamed))
        receipt = self.receipt(signature=route_signature(old))
        result = self.evaluate_route(renamed, [receipt])
        self.assertEqual(item_for(result, "RV")["evidence"], 1)

    def test_unbound_legacy_receipt_still_counts_by_route_id(self):
        result = self.evaluate_route(self.route(minutes=12), [self.receipt(signature=None)])
        self.assertEqual(item_for(result, "RV")["evidence"], 1)

    def test_alternate_signature_digest_is_accepted(self):
        from app.jsoncodec import digest
        route = self.route()
        receipt = self.receipt(signature=digest(route_signature(route)), binding_key="route_sig")
        result = self.evaluate_route(route, [receipt])
        self.assertEqual(item_for(result, "RV")["evidence"], 1)

    def test_correction_keeps_original_version_attribution(self):
        route_v1 = self.route(minutes=10)
        payload = {"route": "RV", "minute": 494, "arrived": False, "receipt": "lineage-1"}
        first = apply("verify-arrival", payload, [route_v1], POLICY,
                      {"actor": "station-a", "route_signatures": {"RV": route_signature(route_v1)}})
        original_receipt = first["changes"][0]
        self.assertEqual(original_receipt["route_signature"], route_signature(route_v1))
        # The route is revised (duration changed) before the status correction lands.
        route_v2 = self.route(minutes=12)
        corrected = apply(
            "verify-arrival", {**payload, "arrived": True}, [route_v1, original_receipt], POLICY,
            {"actor": "station-a", "route_signatures": {"RV": route_signature(route_v2)}})
        updated = corrected["changes"][0]
        self.assertTrue(updated["arrived"])
        self.assertEqual(updated["route_signature"], route_signature(route_v1))
        # Against the current v2 projection the old-version receipt stays detached.
        result = evaluate(QUERY, [route_v2, updated], POLICY, {})
        self.assertEqual(item_for(result, "RV")["evidence"], 0)


class RouteVersionAttributionTests(CatalogCase):
    def search(self, query=QUERY, actor=VIEWER, observe=False):
        return self.catalog.search(actor, query, observe=observe)

    def operate(self, command, payload, key, actor=PUBLISHER, expected=None):
        generation = self.seed_generation if expected is None else expected
        return self.edit("operate", {"command": command, "expected_generation": generation,
                                    "payload": payload}, key, actor=actor)

    def setUp(self):
        super().setUp()
        self.seed_generation = self.seed()

    def publish_event(self, event, key, revision=1):
        self.edit("ingest", {"events": [event]}, key + "-ingest")
        return self.edit("publish", {"revision": revision,
                                     "expected_generation": self.catalog.status()["generation"]},
                         key + "-publish")["generation"]

    def test_rename_only_revision_keeps_seed_receipts_counting(self):
        renamed = {"id": "TG-COVER", "kind": "route", "title": "有盖触觉线·更名",
                   "from": "河门", "to": "展厅", "minutes": 14,
                   "guides": ["tactile", "step-free", "covered"], "available": True}
        generation = self.publish_event(
            {"id": "TG-COVER", "sequence": 2, "record": renamed}, "rename-cover")
        result = self.search()
        self.assertEqual(result["generation"], generation)
        cover = item_for(result, "TG-COVER")
        self.assertEqual(cover["title"], "有盖触觉线·更名")
        self.assertEqual((cover["evidence"], cover["estimated_arrival"]), (4, 0.825))
        self.assertEqual(result["items"][0]["id"], "TG-COVER")

    def test_rank_field_change_detaches_old_receipts_new_version_receipts_count(self):
        route = {"id": "RV-SIG", "kind": "route", "title": "签名测试线", "from": "河门",
                 "to": "展厅", "minutes": 10, "guides": ["sig-only"], "available": True}
        gen_v1 = self.publish_event({"id": "RV-SIG", "sequence": 1, "record": route}, "rv-v1")
        query = {"from": "河门", "to": "展厅", "required": ["sig-only"], "minute": 495}
        self.assertEqual([i["id"] for i in self.search(query)["items"]], ["RV-SIG"])
        self.assertEqual(item_for(self.search(query), "RV-SIG")["basis"], "baseline")

        first = self.operate("verify-arrival",
                             {"route": "RV-SIG", "minute": 494, "arrived": True, "receipt": "r1"},
                             "rv-r1-key", expected=gen_v1)
        gen_with_receipt = first["generation"]
        item = item_for(self.search(query), "RV-SIG")
        self.assertEqual((item["evidence"], item["estimated_arrival"]), (1, 0.72))

        revised = {**route, "minutes": 12}
        gen_v2 = self.publish_event({"id": "RV-SIG", "sequence": 2, "record": revised}, "rv-v2")
        item = item_for(self.search(query), "RV-SIG")
        self.assertEqual((item["minutes"], item["evidence"], item["basis"]), (12, 0, "baseline"))

        self.operate("verify-arrival",
                     {"route": "RV-SIG", "minute": 494, "arrived": False, "receipt": "r2"},
                     "rv-r2-key", expected=gen_v2)
        item = item_for(self.search(query), "RV-SIG")
        self.assertEqual((item["evidence"], item["estimated_arrival"]), (1, 0.52))

    def test_name_only_change_keeps_workflow_receipts_counting(self):
        route = {"id": "RV-NAME", "kind": "route", "title": "原名线", "from": "河门",
                 "to": "展厅", "minutes": 9, "guides": ["name-only"], "available": True}
        gen_v1 = self.publish_event({"id": "RV-NAME", "sequence": 1, "record": route}, "name-v1")
        query = {"from": "河门", "to": "展厅", "required": ["name-only"], "minute": 495}
        first = self.operate("verify-arrival",
                             {"route": "RV-NAME", "minute": 494, "arrived": True, "receipt": "n1"},
                             "name-r-key", expected=gen_v1)
        renamed = {**route, "title": "改名后的线"}
        self.publish_event({"id": "RV-NAME", "sequence": 2, "record": renamed}, "name-v2")
        item = item_for(self.search(query), "RV-NAME")
        self.assertEqual(item["title"], "改名后的线")
        self.assertEqual((item["evidence"], item["estimated_arrival"]), (1, 0.72))
        self.assertEqual(first["response"]["duplicate"], False)

    def test_late_receipt_for_closed_route_is_accepted(self):
        closed = self.operate("close-route",
                              {"route": "TG-STAIRS", "reason": "现场维修"}, "close-stairs")
        gen_closed = closed["generation"]
        self.assertEqual(self.search(STAIRS_QUERY)["items"], [])
        late = self.operate("verify-arrival",
                            {"route": "TG-STAIRS", "minute": 490, "arrived": True,
                             "receipt": "late-closed"},
                            "late-closed-key", expected=gen_closed)
        self.assertFalse(late["response"]["duplicate"])
        self.assertTrue(late["changed"][0].startswith("TG-RC-"))
        # The closed route stays out of recommendation even with the late receipt.
        self.assertEqual(self.search(STAIRS_QUERY)["items"], [])

    def test_late_receipt_for_published_tombstone_is_accepted_and_bound(self):
        tomb_gen = self.publish_event({"id": "TG-RIVER", "sequence": 2, "withdrawn": True},
                                       "tomb-river")
        result = self.search()
        self.assertNotIn("TG-RIVER", [i["id"] for i in result["items"]])

        late = self.operate("verify-arrival",
                            {"route": "TG-RIVER", "minute": 492, "arrived": True,
                             "receipt": "late-tombstone"},
                            "late-tomb-key", expected=tomb_gen, actor=VIEWER)
        receipt_id = late["changed"][0]
        self.assertTrue(receipt_id.startswith("TG-RC-"))
        with self.catalog.store.transaction() as db:
            row = db.execute("SELECT body FROM documents WHERE id=?", (receipt_id,)).fetchone()
            record = json.loads(row["body"])
        self.assertEqual(record["kind"], "receipt")
        self.assertEqual(record["route"], "TG-RIVER")
        self.assertEqual(record["route_signature"],
                         {"from": "河门", "to": "展厅", "minutes": 12,
                          "guides": ["tactile", "step-free"]})
        # The withdrawn route is still not recommended.
        self.assertNotIn("TG-RIVER", [i["id"] for i in self.search()["items"]])

    def test_correction_counts_once_and_original_key_retry_keeps_correction(self):
        original = {"command": "verify-arrival", "expected_generation": self.seed_generation,
                    "payload": {"route": "TG-RIVER", "minute": 493, "arrived": False,
                                "receipt": "correction-1"}}
        first = self.edit("operate", original, "receipt-original-key")
        self.assertEqual(first["response"]["corrected"], False)
        self.assertEqual(item_for(self.search(), "TG-RIVER")["estimated_arrival"], 0.52)

        corrected_body = {**original,
                          "expected_generation": first["generation"],
                          "payload": {**original["payload"], "arrived": True}}
        corrected = self.edit("operate", corrected_body, "receipt-correction-key")
        self.assertEqual(corrected["response"]["corrected"], True)
        river = item_for(self.search(), "TG-RIVER")
        self.assertEqual((river["evidence"], river["estimated_arrival"]), (1, 0.72))

        # Retrying the original submission with its original idempotency key
        # reads back the original result and leaves the correction in place.
        replay = self.edit("operate", original, "receipt-original-key")
        self.assertEqual(replay, first)
        river = item_for(self.search(), "TG-RIVER")
        self.assertEqual((river["evidence"], river["estimated_arrival"]), (1, 0.72))

        operate_events = [event for event in self.catalog.events(PUBLISHER)
                          if event["action"] == "operate"]
        self.assertEqual(len(operate_events), 2)

    def test_receipt_during_unpublished_draft_ranks_immediately_but_routes_stay_published(self):
        draft_route = {"id": "TG-DRAFT-R", "kind": "route", "title": "草稿新线",
                       "from": "河门", "to": "展厅", "minutes": 7,
                       "guides": ["draft-guide"], "available": True}
        self.edit("ingest", {"events": [{"id": "TG-DRAFT-R", "sequence": 1,
                                         "record": draft_route}]}, "draft-new-route")
        live_generation = self.catalog.status()["generation"]

        receipt = self.operate("verify-arrival",
                               {"route": "TG-COVER", "minute": 494, "arrived": True,
                                "receipt": "draft-period-receipt"},
                               "draft-receipt-key", expected=live_generation)
        # The receipt is collected without publishing the pending draft.
        self.assertEqual(receipt["generation"], live_generation)
        self.assertEqual(self.catalog.status()["generation"], live_generation)

        result = self.search(observe=True)
        self.assertEqual(result["generation"], live_generation)
        ids = [item["id"] for item in result["items"]]
        self.assertNotIn("TG-DRAFT-R", ids)
        cover = item_for(result, "TG-COVER")
        # Four seed receipts bound to the published COVER projection plus the
        # new draft-period receipt all qualify.
        self.assertEqual(cover["evidence"], 5)
        self.assertIn("impression_id", result)

        # Once the draft is explicitly published, the new route is recommended.
        published = self.edit("publish", {"revision": 1, "expected_generation": live_generation},
                              "publish-draft")
        draft_query = {"from": "河门", "to": "展厅", "required": ["draft-guide"], "minute": 495}
        self.assertEqual([i["id"] for i in self.search(draft_query)["items"]], ["TG-DRAFT-R"])
        self.assertGreater(published["generation"], live_generation)

    def test_receipt_against_pending_rename_draft_uses_published_version(self):
        renamed_draft = {"id": "TG-COVER", "kind": "route", "title": "草稿里的新名称",
                         "from": "河门", "to": "展厅", "minutes": 14,
                         "guides": ["tactile", "step-free", "covered"], "available": True}
        self.edit("ingest", {"events": [{"id": "TG-COVER", "sequence": 2,
                                         "record": renamed_draft}]}, "cover-rename-draft")
        live_generation = self.catalog.status()["generation"]
        out = self.operate("verify-arrival",
                           {"route": "TG-COVER", "minute": 494, "arrived": True,
                            "receipt": "rename-draft-receipt"},
                           "rename-draft-receipt-key", expected=live_generation)
        self.assertEqual(out["generation"], self.seed_generation)
        result = self.search()
        self.assertEqual(result["generation"], self.seed_generation)
        cover = item_for(result, "TG-COVER")
        # The unpublished draft name must not be recommended yet; the receipt is
        # bound to the published projection (only the name differs).
        self.assertEqual(cover["title"], "有盖触觉线")
        self.assertEqual(cover["evidence"], 5)

    def test_receipt_for_never_published_tombstoned_route_is_accepted(self):
        ghost = {"id": "RV-GHOST", "kind": "route", "title": "未发布幽灵线", "from": "河门",
                 "to": "展厅", "minutes": 8, "guides": ["ghost-only"], "available": True}
        self.edit("ingest", {"events": [{"id": "RV-GHOST", "sequence": 1, "record": ghost}]},
                  "ghost-v1")
        self.edit("ingest", {"events": [{"id": "RV-GHOST", "sequence": 2, "withdrawn": True}]},
                  "ghost-tomb")
        live_generation = self.catalog.status()["generation"]
        out = self.operate("verify-arrival",
                           {"route": "RV-GHOST", "minute": 494, "arrived": True,
                            "receipt": "ghost-receipt"},
                           "ghost-receipt-key", expected=live_generation, actor=VIEWER)
        self.assertTrue(out["changed"][0].startswith("TG-RC-"))

    def test_viewer_role_can_record_receipt_but_not_close_route(self):
        out = self.operate("verify-arrival",
                           {"route": "TG-RIVER", "minute": 493, "arrived": True, "receipt": "viewer-r"},
                           "viewer-receipt-key", actor=VIEWER)
        self.assertTrue(out["changed"])
        from app.errors import Forbidden
        with self.assertRaises(Forbidden):
            self.operate("close-route", {"route": "TG-STAIRS", "reason": "x"},
                         "viewer-close-key", actor=VIEWER)


class RouteVersionHttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        tokens = {VIEW_TOKEN: VIEWER, PUBLISH_TOKEN: PUBLISHER}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.generation = self.seed()

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, verb, path, token=VIEW_TOKEN, body=None, key=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if key is not None:
            headers["Idempotency-Key"] = key
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            client.request(verb, path, json.dumps(body) if body is not None else None, headers)
            response = client.getresponse()
            return response.status, json.loads(response.read())
        finally:
            client.close()

    def test_http_receipt_correction_retry_and_search(self):
        operation = {"command": "verify-arrival", "expected_generation": self.generation,
                     "payload": {"route": "TG-RIVER", "minute": 493, "arrived": False,
                                 "receipt": "http-correction"}}
        status, first = self.request("POST", "/v1/operate", body=operation, key="http-key-1")
        self.assertEqual(status, 200, first)
        self.assertFalse(first["response"]["corrected"])

        status, replay = self.request("POST", "/v1/operate", body=operation, key="http-key-1")
        self.assertEqual(status, 200, replay)
        self.assertEqual(replay, first)

        correction = {**operation, "expected_generation": first["generation"],
                      "payload": {**operation["payload"], "arrived": True}}
        status, corrected = self.request("POST", "/v1/operate", body=correction, key="http-key-2")
        self.assertEqual(status, 200, corrected)
        self.assertTrue(corrected["response"]["corrected"])

        status, result = self.request("POST", "/v1/search",
                                      body={"query": QUERY})
        self.assertEqual(status, 200, result)
        river = item_for(result, "TG-RIVER")
        self.assertEqual((river["evidence"], river["estimated_arrival"]), (1, 0.72))

        close = {"command": "close-route", "expected_generation": corrected["generation"],
                 "payload": {"route": "TG-STAIRS", "reason": "x"}}
        status, body = self.request("POST", "/v1/operate", body=close, key="http-close")
        self.assertEqual(status, 403, body)
        self.assertEqual(body["error"], "forbidden")


if __name__ == "__main__":
    unittest.main()

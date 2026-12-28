"""An explicit rejection invalidates the selected Drive handle, never an unrelated receipt."""
import unittest
from unittest import mock

import test_drive_optional_capabilities as fixtures


class SelectionInvalidationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.OptionalDriveCapabilityTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.client = self.fixture.client
        self.client._connection_ids.add("conn-2")
        self.client._selection_refs.update({"conn-1": {"selection-1", "selection-2"}, "conn-2": {"selection-1"}})
        self.payload = self.fixture._acquisition()

    def reject(self, reason, **fields):
        reply = {"httpStatus": 200, "isSuccess": False, "publication": {}, "reasonCodes": [reason], **fields}
        with mock.patch.object(self.client, "_request", return_value=reply):
            result = self.client.acquire_for_ticket(self.payload, fixtures.module.VerifiedReadControl())
        self.assertFalse(result["isSuccess"])
        return result["reasonCodes"]

    def prepare(self, selection="selection-1"):
        reply = {"httpStatus": 200, "scopeId": "scope", "invocationRef": "a" * 64, "rootJobId": "job",
                 "graphHash": "b" * 64, "expiresUtc": "2026-11-19T20:00:00Z"}
        with mock.patch.object(self.client, "_request", return_value=reply):
            self.assertTrue(self.client.execute("graphPrepareAcquire", {**self.payload, "selectionRef": selection})["isSuccess"])

    def assert_rejected_locally(self):
        with mock.patch.object(self.client, "_request") as send:
            for action in ("acquire", "graphPrepareAcquire"):
                with self.assertRaisesRegex(fixtures.DriveClientError, "^unknown_selection_reference$"):
                    self.client.execute(action, self.payload)
            send.assert_not_called()

    def seed_navigation(self):
        for owner in ("conn-1", "conn-2"):
            self.client._remember_collections({"collections": [{"collectionId": "folder", "kind": "folder"}]},
                                              owner, browse=True)
            self.client._asset_ids[owner] = {"file"}
        self.client._artifact_ids["conn-1"] = {"published"}

    def assert_listing_retired(self):
        self.assert_rejected_locally()
        self.assertEqual({"conn-2": {"selection-1"}}, self.client._selection_refs)
        self.assertEqual({"conn-2": {"folder"}}, self.client._collection_ids)
        self.assertEqual({"conn-2": {"file"}}, self.client._asset_ids)
        self.assertEqual({("conn-2", "folder"): ("folder", None)}, self.client._browse_locations)
        self.assertEqual({"published"}, self.client._artifact_ids["conn-1"])
        with self.assertRaisesRegex(fixtures.DriveClientError, "browse_location_invalid"):
            self.client._bound_body("browse", {"connectionId": "conn-1", "locationKind": "folder",
                                               "locationRef": "folder"})

    def test_changed_browse_binding_retires_all_old_choices_then_allows_a_fresh_root(self):
        self.seed_navigation()
        self.prepare("selection-2")
        reply = {"httpStatus": 200, "connectionId": "conn-1", "isSuccess": False,
                 "result": {"isSuccess": False, "collections": [], "assets": [],
                            "reasonCodes": ["cloud_browse_connection_changed"]}}
        with mock.patch.object(self.client, "_request", return_value=reply):
            result = self.client.execute("browse", {"connectionId": "conn-1"})
        self.assertFalse(result["isSuccess"])
        self.assert_listing_retired()
        self.assertTrue(result["connectionChanged"])
        self.assertNotIn("acquire", self.client._graph_bindings)
        page = self.fixture._file_selection_page(self.client, False, [{"selectionRef": "fresh"}])
        self.assertTrue(page["isSuccess"])
        self.assertEqual({"fresh"}, self.client._selection_refs["conn-1"])

    def test_download_binding_change_clears_both_cursor_positions_and_unsent_browse(self):
        self.seed_navigation()
        ticket = {"httpStatus": 200, "scopeId": "browse", "invocationRef": "b" * 64,
                  "rootJobId": "job", "graphHash": "c" * 64, "expiresUtc": "2026-11-19T20:00:00Z"}
        with mock.patch.object(self.client, "_request", return_value=ticket):
            self.assertTrue(self.client.execute("graphPrepareBrowse", {"connectionId": "conn-1"})["isSuccess"])
        self.client._browse_chain = fixtures.module._BrowseChain(False, "conn-1", {}, set(), "next")
        self.client._browse_retry = fixtures.module._BrowseChain(False, "conn-1", {}, set(), "prior")
        reply = {"httpStatus": 200, "isSuccess": False, "publication": {},
                 "reasonCodes": ["cloud_download_connection_changed"]}
        with mock.patch.object(self.client, "_request", return_value=reply):
            result = self.client.acquire_for_ticket(self.payload, fixtures.module.VerifiedReadControl())
        self.assert_listing_retired()
        self.assertTrue(result["connectionChanged"])
        self.assertIsNone(self.client._browse_chain)
        self.assertIsNone(self.client._browse_retry)
        self.assertNotIn("browse", self.client._graph_bindings)

    def test_ambiguous_or_foreign_browse_failure_cannot_disarm_current_choices(self):
        failure = {"isSuccess": False, "assets": [], "collections": [],
                   "reasonCodes": ["cloud_browse_connection_changed"]}
        for changes in ({"isSuccess": True}, {"httpStatus": 502}, {"providerId": "other"},
                        {"connectionId": "conn-2"}, {"connectionId": None}, {"tenantId": "other"},
                        {"reasonCodes": ["unrelated"]}, {"assets": [{}]}, {"items": [{}]},
                        {"httpStatus": 200.0, "reasonCodes": failure["reasonCodes"]},
                        {"result": {**failure, "continuationToken": "old"}},
                        {"result": {**failure, "connectionId": "conn-2"}},
                        {"result": {**failure, "isSuccess": True}}, {"result": {**failure, "assets": [{}]}}):
            with self.subTest(changes=changes):
                reply = {"httpStatus": 200, "connectionId": "conn-1", "isSuccess": False, "result": failure, **changes}
                with mock.patch.object(self.client, "_request", return_value=reply):
                    result = self.client.execute("browse", {"connectionId": "conn-1"})
                self.assertFalse(result.get("connectionChanged"))
                self.assertIn("selection-1", self.client._selection_refs["conn-1"])

    def test_submitted_job_and_unrelated_cursor_survive_a_changed_download_binding(self):
        self.fixture._pending_submit(self.client)
        self.client._connection_ids.add("conn-2")
        self.client._selection_refs["conn-1"].add("selection-2")
        binding = self.client._graph_bindings["acquire"]
        pending = dict(self.client._pending_receipts)
        chain = fixtures.module._BrowseChain(False, "conn-2", {}, set(), "next")
        self.client._browse_chain = chain
        self.payload.update(artifactId="other", selectionRef="selection-2")
        self.assertEqual(["cloud_download_connection_changed"], self.reject("cloud_download_connection_changed"))
        self.assertIs(binding, self.client._graph_bindings["acquire"])
        self.assertTrue(binding["submitted"])
        self.assertEqual(pending, self.client._pending_receipts)
        self.assertIs(chain, self.client._browse_chain)
        self.assertNotIn("conn-1", self.client._selection_refs)

    def test_http_errors_and_foreign_acquisition_failures_do_not_clear_navigation(self):
        for changes in ({"httpStatus": 502}, {"httpStatus": 403}, {"connectionId": "conn-2"},
                        {"httpStatus": 200.0}, {"retainedArtifactId": "other"},
                        {"reasonCodes": ["cloud_download_connection_changed", "unrelated"]},
                        {"publication": {"reasonCodes": ["unrelated"]}},
                        {"publication": {"record": {}}}, {"publication": {"tenantId": "other"}}):
            with self.subTest(changes=changes):
                self.reject("cloud_download_connection_changed", **changes)
                self.assertEqual({"selection-1", "selection-2"}, self.client._selection_refs["conn-1"])

    def test_late_download_refusal_cannot_retire_a_replacement_listing(self):
        def late_refusal(*args, **kwargs):
            changed = {"httpStatus": 200, "connectionId": "conn-1", "isSuccess": False,
                       "result": {"isSuccess": False, "collections": [], "assets": [],
                                  "reasonCodes": ["cloud_browse_connection_changed"]}}
            with mock.patch.object(self.client, "_request", return_value=changed):
                self.assertTrue(self.client.execute("browse", {"connectionId": "conn-1"})["connectionChanged"])
            page = self.fixture._file_selection_page(self.client, False, [{"selectionRef": "fresh"}])
            self.assertTrue(page["isSuccess"])
            return {"httpStatus": 200, "isSuccess": False, "publication": {},
                    "reasonCodes": ["cloud_download_connection_changed"]}
        with mock.patch.object(self.client, "_request", side_effect=late_refusal):
            result = self.client.acquire_for_ticket(self.payload, fixtures.module.VerifiedReadControl())
        self.assertFalse(result["isSuccess"])
        self.assertFalse(result.get("connectionChanged"))
        self.assertEqual({"fresh"}, self.client._selection_refs["conn-1"])

    def prepared_listing(self):
        self.client._graph_bindings.clear()
        self.client._pending_receipts.clear()
        self.client._selection_refs["conn-1"] = {"selection-1", "selection-2"}
        self.seed_navigation()
        self.prepare()
        return self.client._graph_bindings["acquire"]

    def test_browse_change_with_file_claims_cannot_clear_navigation(self):
        failure = {"isSuccess": False, "collections": [], "assets": [],
                   "reasonCodes": ["cloud_browse_connection_changed"]}
        for nested in (False, True):
            for key in ("selectionRef", "opaqueSelectionRef", "assetId", "record", "publication", "output"):
                with self.subTest(nested=nested, key=key):
                    ticket = self.prepared_listing()
                    reply = {"httpStatus": 200, "connectionId": "conn-1", "isSuccess": False,
                             "result": dict(failure)}
                    (reply["result"] if nested else reply)[key] = "cloud-selection:unrelated"
                    with mock.patch.object(self.client, "_request", return_value=reply):
                        result = self.client.execute("browse", {"connectionId": "conn-1"})
                    self.assertEqual(["engine_response_invalid"], result["reasonCodes"])
                    self.assertNotIn("connectionChanged", result)
                    self.assertIs(ticket, self.client._graph_bindings["acquire"])
                    self.assertEqual({"folder"}, self.client._collection_ids["conn-1"])
                    self.assertEqual({"selection-1", "selection-2"}, self.client._selection_refs["conn-1"])

    def test_download_refusal_with_a_foreign_file_cannot_disarm_either_preparation_or_listing(self):
        for reason in ("cloud_download_connection_changed", "cloud_download_source_changed"):
            for nested in (False, True):
                for key in ("opaqueSelectionRef", "assetId", "items", "assets", "result", "output",
                            "record", "artifactId", "retainedArtifactId"):
                    with self.subTest(reason=reason, nested=nested, key=key):
                        ticket = self.prepared_listing()
                        claims = {key: "cloud-selection:" + "f" * 64, "selectionRef": "selection-1"}
                        fields = {"publication": claims} if nested else claims
                        self.assertEqual(["engine_response_invalid"], self.reject(reason, **fields))
                        self.assertIs(ticket, self.client._graph_bindings["acquire"])
                        self.assertEqual({"folder"}, self.client._collection_ids["conn-1"])
                        self.assertEqual({"selection-1", "selection-2"}, self.client._selection_refs["conn-1"])

    def test_download_aliases_distinguish_matching_selectors_from_plain_asset_metadata(self):
        chosen, other = ("cloud-selection:" + digit * 64 for digit in "01")
        for nested in (False, True):
            for claims, valid in (({"assetId": chosen}, True), ({"opaqueSelectionRef": chosen}, True),
                                  ({"assetId": "provider-metadata"}, True), ({"assetId": False}, False),
                                  ({"assetId": "cloud-selection:"}, False), ({"assetId": other}, False),
                                  ({"opaqueSelectionRef": other}, False)):
                with self.subTest(nested=nested, claims=claims):
                    self.client._selection_refs["conn-1"] = {chosen, other}
                    self.payload.update(selectionRef=chosen)
                    self.prepare(chosen)
                    binding = self.client._graph_bindings["acquire"]
                    with mock.patch.object(self.client, "_request", side_effect=fixtures.DriveClientError("engine_unreachable")):
                        with self.assertRaisesRegex(fixtures.DriveClientError, "engine_unreachable"):
                            self.client.execute("graphSubmitAcquire", {"graphKind": "acquire"})
                    self.payload.update(artifactId="direct")
                    chain = self.client._browse_chain = fixtures.module._BrowseChain(False, "conn-1", {}, set(), "page")
                    retry = self.client._browse_retry = fixtures.module._BrowseChain(False, "conn-1", {}, set(), "retry")
                    fields = {"publication": claims} if nested else claims
                    reason = "cloud_download_connection_changed"
                    self.assertEqual([reason if valid else "engine_response_invalid"], self.reject(reason, **fields))
                    self.assertEqual(None if valid else {chosen, other}, self.client._selection_refs.get("conn-1"))
                    self.assertIs(None if valid else chain, self.client._browse_chain)
                    self.assertIs(None if valid else retry, self.client._browse_retry)
                    self.assertEqual(binding["invocationRef"], self.client._bound_body(
                        "graphStatus", {"graphKind": "acquire"})["__graphInvocationRef"])
                    self.assertIn("artifact-1", self.client._pending_receipts)
                self.client._graph_bindings.clear()
                self.client._pending_receipts.clear()
                self.payload = self.fixture._acquisition()

    def test_contradictory_failed_graph_keeps_the_file_and_original_recovery_ticket(self):
        for fields in ({"opaqueSelectionRef": "selection-2"}, {"assetId": "cloud-selection:" + "f" * 64},
                       {"output": {}}, {"output": False}, {"output": {"artifactId": "foreign"}},
                       {"isSuccess": True}, {"record": {"artifactId": "foreign"}}):
            with self.subTest(fields=fields):
                ticket = self.prepared_listing()
                failure = {"httpStatus": 200, "scopeId": "scope", "invocationRef": "a" * 64, "rootJobId": "job",
                           "graphHash": "b" * 64, "status": "Failed", "reasonCodes": ["cloud_download_source_changed"],
                           **fields}
                with mock.patch.object(self.client, "_request", return_value=failure):
                    result = self.client.execute("graphSubmitAcquire", {"graphKind": "acquire"})
                self.assertFalse(result.get("selectionRejected"))
                self.assertIn("selection-1", self.client._selection_refs["conn-1"])
                self.assertIn("artifact-1", self.client._pending_receipts)
                self.assertTrue(self.client._graph_bindings["acquire"]["submitted"])
                self.assertEqual(ticket["invocationRef"], self.client._bound_body(
                    "graphStatus", {"graphKind": "acquire"})["__graphInvocationRef"])

    def test_only_unambiguous_access_denial_can_retire_the_selected_file(self):
        for status, body in (
            (502, b'{"errorCode":"cloud_external_media_access_denied"}'),
            (403, b'{"errorCode":"cloud_external_media_access_denied","status":502}'),
            (403, b'{"errorCode":"cloud_external_media_access_denied","status":403.0}'),
            (403, b'{"errorCode":"cloud_external_media_access_denied","opaqueSelectionRef":"foreign"}'),
            (403, b'{"errorCode":"cloud_external_media_access_denied","connectionId":"conn-2"}'),
            (403, b'{"reasonCode":"cloud_external_media_access_denied"}'),
            (403, b'{"errorCode":"cloud_external_media_access_denied","isSuccess":true}'),
            (403, b'{"errorCode":"other","errorCode":"cloud_external_media_access_denied"}'),
        ):
            with self.subTest(status=status, body=body):
                ticket = self.prepared_listing()
                response = fixtures.module._project_http_error(body, status)
                with mock.patch.object(self.client, "_request", return_value=response):
                    result = self.client.acquire_for_ticket(self.payload, fixtures.module.VerifiedReadControl())
                self.assertFalse(result["isSuccess"])
                self.assertNotIn("cloud_external_media_access_denied", result["reasonCodes"])
                self.assertIs(ticket, self.client._graph_bindings["acquire"])
                self.assertIn("selection-1", self.client._selection_refs["conn-1"])

    def test_old_download_cannot_claim_reused_selector_after_binding_change(self):
        submit = self.client._submit_acquire

        def change_before_claim(*args, **kwargs):
            with self.client._read_lock:
                self.client._retire_listing("conn-1")
                self.client._selection_refs["conn-1"] = {"selection-1"}
            return submit(*args, **kwargs)

        with mock.patch.object(self.client, "_submit_acquire", side_effect=change_before_claim), \
                mock.patch.object(self.client, "_request", side_effect=AssertionError("old selection sent")) as send:
            with self.assertRaisesRegex(fixtures.DriveClientError, "^browse_listing_changed$"):
                self.client.execute("acquire", self.payload)
            send.assert_not_called()

    def test_binding_change_preserves_a_completed_publication_receipt(self):
        def late_success(*args, **kwargs):
            with self.client._read_lock:
                self.client._retire_listing("conn-1")
            record = {**self.fixture._inspection(), "tenantId": {"value": "tenant"},
                      "artifactId": {"value": "artifact-1"}, "metadata": fixtures.drive_provenance()}
            del record["httpStatus"]
            return {"httpStatus": 200, "isSuccess": True, "publication": {"record": record}}
        with mock.patch.object(self.client, "_request", side_effect=late_success):
            result = self.client.acquire_for_ticket(self.payload, fixtures.module.VerifiedReadControl())
        self.assertTrue(result["isSuccess"])
        self.assertIn("artifact-1", self.client._source_receipts)
        self.assertNotIn("conn-1", self.client._selection_refs)

    def test_binding_change_during_browse_preparation_cannot_install_an_old_ticket(self):
        def change_account(*args, **kwargs):
            self.reject("cloud_download_connection_changed")
            return {"httpStatus": 200, "scopeId": "browse", "invocationRef": "b" * 64,
                    "rootJobId": "job", "graphHash": "c" * 64, "expiresUtc": "2026-11-19T20:00:00Z"}
        with mock.patch.object(self.client, "_request", side_effect=change_account):
            result = self.client.execute("graphPrepareBrowse", {"connectionId": "conn-1"})
        self.assertFalse(result["isSuccess"])
        self.assertNotIn("browse", self.client._graph_bindings)
        self.assertNotIn("invocationRef", result)

    def test_source_rejection_is_scoped_and_a_new_listing_can_restore_eligibility(self):
        for code in ("cloud_download_source_changed", "cloud_download_source_changed_since_selection",
                     "cloud_retained_selection_ineligible", "cloud_retained_selection_invalid"):
            with self.subTest(code=code):
                self.assertEqual([code], self.reject(code))
                self.assertEqual({"conn-1": {"selection-2"}, "conn-2": {"selection-1"}}, self.client._selection_refs)
                self.assert_rejected_locally()
                page = self.fixture._file_selection_page(self.client, False, [{"selectionRef": "selection-1"}])
                self.assertTrue(page["isSuccess"])
                self.assertIn("selection-1", self.client._selection_refs["conn-1"])

    def test_denial_on_published_http_route_disarms_only_the_unsent_matching_ticket(self):
        self.prepare()
        response = fixtures.module._project_http_error(
            b'{"errorCode":"cloud_external_media_access_denied","detail":"private"}', 403)
        with mock.patch.object(self.client, "_request", return_value=response):
            result = self.client.acquire_for_ticket(self.payload, fixtures.module.VerifiedReadControl())
        self.assertEqual(["cloud_external_media_access_denied"], result["reasonCodes"])
        self.assertNotIn("private", str(result))
        with mock.patch.object(self.client, "_request") as send:
            with self.assertRaisesRegex(fixtures.DriveClientError, "^graph_not_prepared$"):
                self.client.execute("graphSubmitAcquire", {"graphKind": "acquire"})
            send.assert_not_called()
        self.assert_rejected_locally()
        self.prepare("selection-2")

    def test_other_file_and_already_submitted_ticket_survive_a_rejection(self):
        self.prepare("selection-2")
        other = self.client._graph_bindings["acquire"]
        self.reject("cloud_download_source_changed")
        self.assertIs(other, self.client._graph_bindings["acquire"])
        self.assertNotIn("selection-1", self.client._selection_refs["conn-1"])
        self.payload.update(selectionRef="selection-2", artifactId="another-artifact")
        with mock.patch.object(self.client, "_request", side_effect=fixtures.DriveClientError("engine_unreachable")):
            with self.assertRaisesRegex(fixtures.DriveClientError, "engine_unreachable"):
                self.client.execute("graphSubmitAcquire", {"graphKind": "acquire"})
        self.reject("cloud_retained_selection_invalid")
        self.assertNotIn("selection-2", self.client._selection_refs["conn-1"])
        self.assertTrue(other["submitted"])
        self.assertIs(other, self.client._graph_bindings["acquire"])
        self.assertIn("artifact-1", self.client._pending_receipts)
        self.assertEqual(other["invocationRef"], self.client._bound_body(
            "graphStatus", {"graphKind": "acquire"})["__graphInvocationRef"])

    def test_ambiguous_failure_keeps_original_selection_and_ticket_without_replay(self):
        self.prepare()
        original = self.client._graph_bindings["acquire"]
        for code in ("engine_request_timeout", "engine_request_interrupted", "cloud_external_media_operation_failed",
                     "cloud_download_checksum_mismatch", "fixture_private_code"):
            self.reject(code)
            self.assertIs(original, self.client._graph_bindings["acquire"])
            self.assertIn("selection-1", self.client._selection_refs["conn-1"])
        self.assertEqual(["engine_response_invalid"], self.reject("cloud_download_source_changed", tenantId="other"))
        self.assertIn("selection-1", self.client._selection_refs["conn-1"])

    def test_foreign_or_contradictory_rejection_cannot_evict_the_current_file(self):
        for claims in ({"connectionId": "conn-2"}, {"providerId": "another"}, {"selectionRef": "selection-2"},
                       {"publication": {"tenantId": "foreign"}}, {"publication": {"connectionId": "conn-2"}},
                       {"publication": {"isSuccess": True}}, {"publication": {"record": {"artifactId": "other"}}}):
            with self.subTest(claims=claims):
                self.assertEqual(["engine_response_invalid"], self.reject("cloud_download_source_changed", **claims))
                self.assertIn("selection-1", self.client._selection_refs["conn-1"])

    def test_rejected_graph_submit_retires_only_a_bound_selection_and_preserves_recovery(self):
        for case in ("changed", "denied", "other-invocation", "unbound", "ambiguous", "foreign"):
            with self.subTest(case=case):
                self.client._graph_bindings.clear()
                self.client._pending_receipts.clear()
                self.client._selection_refs["conn-1"].add("selection-1")
                self.prepare()
                code = "cloud_download_source_changed" if case == "changed" else "cloud_external_media_access_denied"
                reply = {"httpStatus": 200, "scopeId": "scope", "invocationRef": "a" * 64, "rootJobId": "job",
                         "graphHash": "b" * 64, "status": "Failed", "reasonCodes": [code]}
                if case == "other-invocation":
                    reply["invocationRef"] = "c" * 64
                if case == "unbound":
                    reply = {"httpStatus": 403, "isSuccess": False, "reasonCodes": [code]}
                if case == "ambiguous":
                    reply["reasonCodes"] = ["cloud_external_media_operation_failed"]
                if case == "foreign":
                    reply["connectionId"] = "conn-2"
                with mock.patch.object(self.client, "_request", return_value=reply):
                    result = self.client.execute("graphSubmitAcquire", {"graphKind": "acquire"})
                rejected = case in ("changed", "denied")
                self.assertFalse(result["isSuccess"])
                self.assertIs(result.get("selectionRejected", False), rejected)
                self.assertEqual("selection-1" in self.client._selection_refs["conn-1"], not rejected)
                self.assertTrue(self.client._graph_bindings["acquire"]["submitted"])
                self.assertIn("artifact-1", self.client._pending_receipts)
                self.assertEqual("a" * 64, self.client._bound_body(
                    "graphStatus", {"graphKind": "acquire"})["__graphInvocationRef"])

    def test_a_page_started_before_rejection_cannot_restore_the_old_choice(self):
        for graph in (False, True):
            with self.subTest(graph=graph):
                self.client._selection_refs["conn-1"].add("selection-1")
                owner = {"connectionId": "conn-1"}
                ticket = {"httpStatus": 200, "scopeId": "browse", "invocationRef": "b" * 64,
                          "rootJobId": "job", "graphHash": "c" * 64}
                if graph:
                    with mock.patch.object(self.client, "_request", return_value={
                            **ticket, "expiresUtc": "2026-11-19T20:00:00Z"}):
                        self.client.execute("graphPrepareBrowse", owner)

                def page(*args, **kwargs):
                    self.reject("cloud_download_source_changed")
                    output = {**owner, "isSuccess": True, "result": {"isSuccess": True, "collections": [],
                              "assets": [{"selectionRef": "selection-1"}], "continuationToken": "old"}}
                    return ({**ticket, "status": "Completed", "output": output} if graph
                            else {**output, "httpStatus": 200})
                with mock.patch.object(self.client, "_request", side_effect=page):
                    result = (self.client.execute("graphSubmitBrowse", {"graphKind": "browse"})
                              if graph else self.client.execute("browse", owner))
                self.assertEqual(["browse_listing_changed"], result["reasonCodes"])
                self.assertNotIn("assets", result)
                self.assertNotIn("selection-1", self.client._selection_refs["conn-1"])
                self.assertIsNone(self.client._browse_chain)
                if graph:
                    self.assertTrue(self.client._graph_bindings["browse"]["statusTerminal"])

    def test_failed_job_without_a_source_verdict_settles_only_the_pending_receipt(self):
        self.fixture._pending_submit(self.client)
        status = {"contractVersion": 1, "status": "Failed",
                  "nextCursor": fixtures.observation_cursor("scope-status"),
                  "projection": fixtures.observation_projection("scope-status", state="failed", artifacts=[])}
        # A status projection confirms job failure. An extra envelope field
        # cannot identify the file or explain why the provider refused it.
        response = {"contractVersion": 1, "httpStatus": 200, "status": status, "invocationRef": "6" * 64,
                    "reasonCodes": ["cloud_download_source_changed"]}
        with mock.patch.object(self.client, "_request", return_value=response):
            result = self.client.execute("graphStatus", {"graphKind": "acquire"})
        self.assertEqual(["external_media_graph_not_completed"], result["reasonCodes"])
        self.assertFalse(result.get("selectionRejected"))
        self.assertIn("selection-1", self.client._selection_refs["conn-1"])
        self.assertFalse(self.client._pending_receipts)

    def test_stale_response_cannot_evict_a_reused_selector_after_reset(self):
        def replace_owner(*args, **kwargs):
            self.client.clear_local_session()
            self.client._connection_ids.add("conn-1")
            self.client._selection_refs["conn-1"] = {"selection-1"}
            return {"httpStatus": 200, "isSuccess": False, "publication": {},
                    "reasonCodes": ["cloud_download_source_changed"]}
        with mock.patch.object(self.client, "_request", side_effect=replace_owner):
            response = self.client.execute("acquire", self.payload)
        self.assertEqual(["connection_binding_changed"], response["reasonCodes"])
        self.assertEqual({"selection-1"}, self.client._selection_refs["conn-1"])

    def test_an_overlapping_prepare_cannot_reinstall_the_rejected_selection(self):
        def reject_before_prepare_reply(*args, **kwargs):
            self.reject("cloud_download_source_changed")
            return {"httpStatus": 200, "scopeId": "scope", "invocationRef": "a" * 64, "rootJobId": "job",
                    "graphHash": "b" * 64, "expiresUtc": "2026-11-19T20:00:00Z"}
        with mock.patch.object(self.client, "_request", side_effect=reject_before_prepare_reply):
            result = self.client.execute("graphPrepareAcquire", self.payload)
        self.assertFalse(result["isSuccess"])
        self.assertNotIn("acquire", self.client._graph_bindings)
        self.assertNotIn("invocationRef", result)

    def test_direct_request_rechecks_selection_when_claiming_the_wait(self):
        submit = self.client._submit_acquire

        def rejected_between_validation_and_claim(*args, **kwargs):
            self.client._selection_refs["conn-1"].clear()
            return submit(*args, **kwargs)
        with mock.patch.object(self.client, "_submit_acquire", side_effect=rejected_between_validation_and_claim), \
                mock.patch.object(self.client, "_request", side_effect=AssertionError("stale request sent")) as request:
            with self.assertRaisesRegex(fixtures.DriveClientError, "^unknown_selection_reference$"):
                self.client.execute("acquire", self.payload)
            request.assert_not_called()

    def test_refuse_unreadable_artifact_ids_before_publication_or_prepare(self):
        with mock.patch.object(self.client, "_request", side_effect=AssertionError("publication dispatched")) as send:
            for action in ("acquire", "graphPrepareAcquire"):
                for value in ("/file", "a b", "alpha?beta", "a\n", ".", "a" * 161):
                    with self.subTest(action=action, value=value), self.assertRaises(fixtures.DriveClientError):
                        self.client.execute(action, {**self.payload, "artifactId": value})
            send.assert_not_called()

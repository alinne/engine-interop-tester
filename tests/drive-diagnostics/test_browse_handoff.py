"""Only a whole, current Engine page can supply navigation and acquisition handles."""
import hashlib
import json
import unittest
from unittest.mock import patch

import test_drive_optional_capabilities as fixtures


OWNER = {"connectionId": "conn-1", "locationKind": "shared_with_me"}
TICKET = {"httpStatus": 200, "scopeId": "browse", "invocationRef": "a" * 64,
          "rootJobId": "job", "graphHash": "b" * 64}
PREPARED = {**TICKET, "expiresUtc": "2026-11-19T20:00:00Z"}


def listing(prefix):
    return {"isSuccess": True, "connectionId": "conn-1", "result": {
        "isSuccess": True, "continuationToken": prefix + "-cursor",
        "collections": [{"collectionId": prefix + "-folder", "kind": "folder", "displayName": "Shared"}],
        "assets": [{"assetId": "cloud-selection:" + prefix, "displayName": "fixture.dcm"}],
    }}


class BrowseHandoffTests(unittest.TestCase):
    def client(self):
        fixture = fixtures.OptionalDriveCapabilityTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        return fixture.client

    def browse(self, client, envelope, graph):
        if not graph:
            with patch.object(client, "_request", return_value={**envelope, "httpStatus": 200}):
                return client.execute("browse", OWNER)
        with patch.object(client, "_request", side_effect=[
                PREPARED, {**TICKET, "status": "Completed", "output": envelope}]):
            self.assertTrue(client.execute("graphPrepareBrowse", OWNER)["isSuccess"])
            return client.execute("graphSubmitBrowse", {"graphKind": "browse"})

    def test_rejects_ambiguous_folder_rows_before_promoting_files_or_cursor(self):
        for graph in (False, True):
            for row in ({"collectionId": "old-folder", "kind": "folder"},
                        {"collectionId": "old-folder", "kind": "shared_drive", "driveId": "other"},
                        {"collectionId": "old\nfolder", "kind": "folder"},
                        {"collectionId": "other", "kind": "folder", "driveId": "d\n1"}):
                with self.subTest(graph=graph, row=row):
                    client, envelope = self.client(), listing("old")
                    envelope["result"]["collections"].append(row)
                    self.assert_rejected(client, self.browse(client, envelope, graph))

    def test_file_and_folder_handles_cannot_change_roles_between_browse_pages(self):
        for graph in (False, True):
            for folder_first in (False, True):
                with self.subTest(graph=graph, folder_first=folder_first):
                    client = self.client()
                    previous, incoming = listing("previous"), listing("incoming")
                    handle = "cloud-selection:" + ("incoming" if folder_first else "previous")
                    folder = previous if folder_first else incoming
                    folder["result"]["collections"][0]["collectionId"] = handle
                    self.assertTrue(self.browse(client, previous, not graph)["isSuccess"])
                    payload = {**fixtures.OptionalDriveCapabilityTests._acquisition(), "selectionRef": handle}
                    if not folder_first:
                        with patch.object(client, "_request", return_value={**PREPARED, "scopeId": "acquire",
                                                                          "invocationRef": "c" * 64}):
                            self.assertTrue(client.execute("graphPrepareAcquire", payload)["isSuccess"])
                    result = self.browse(client, incoming, graph)
                    self.assert_rejected(client, result)
                    self.assertEqual(["browse_handle_conflict"], result["reasonCodes"])
                    self.assertNotIn("acquire", client._graph_bindings)
                    if graph:
                        self.assertTrue(client._graph_bindings["browse"]["statusTerminal"])
                    with patch.object(client, "_request") as send:
                        for action in ("acquire", "graphPrepareAcquire"):
                            with self.assertRaisesRegex(fixtures.DriveClientError, "unknown_selection_reference"):
                                client.execute(action, payload)
                        for action in ("browse", "graphPrepareBrowse"):
                            with self.assertRaisesRegex(fixtures.DriveClientError, "browse_location_invalid"):
                                client.execute(action, {**OWNER, "locationKind": "folder", "locationRef": handle})
                        send.assert_not_called()
                    self.assertTrue(self.browse(client, listing("refreshed"), False)["isSuccess"])

    def test_conflict_on_continuation_preserves_other_accounts_and_submitted_receipts(self):
        client = self.client()
        fixtures.OptionalDriveCapabilityTests()._pending_submit(client)
        pending = dict(client._pending_receipts)
        job = client._graph_bindings["acquire"]
        client._connection_ids.add("conn-2")
        client._selection_refs["conn-2"] = {"old-folder"}
        first = self.browse(client, listing("old"), False)
        self.assertTrue(first["isSuccess"])
        page = listing("next")
        page["result"]["assets"].append({"assetId": "metadata", "opaqueSelectionRef": "old-folder"})
        continuation = {**OWNER, "continuationToken": first["continuationToken"],
                        "pageReceipt": first["pageReceipt"]}
        with patch.object(client, "_request", return_value={**page, "httpStatus": 200}):
            result = client.execute("browse", continuation)
        self.assertEqual(["browse_handle_conflict"], result["reasonCodes"])
        self.assertFalse({"assets", "collections", "continuationToken", "pageReceipt"} & result.keys())
        self.assertEqual({"conn-2": {"old-folder"}}, client._selection_refs)
        self.assertFalse(client._browse_chain or client._browse_retry or client._browse_locations)
        self.assertIs(job, client._graph_bindings["acquire"])
        self.assertEqual(pending, client._pending_receipts)
        with patch.object(client, "_request") as send:
            with self.assertRaisesRegex(fixtures.DriveClientError, "continuation_token_scope_mismatch"):
                client.execute("browse", {**continuation, "explicitRetry": True})
            send.assert_not_called()

    def test_legacy_explicit_selector_cannot_reuse_a_folder_but_provider_metadata_can(self):
        for key in ("assets", "items"):
            with self.subTest(key=key):
                client = self.client()
                self.assertTrue(self.browse(client, listing("old"), False)["isSuccess"])
                request = {"connectionId": "conn-1", "collectionRef": "old-folder"}
                row = {"assetId": "old-folder", "selectionRef": "other-file"}
                with patch.object(client, "_request", return_value={"isSuccess": True, key: [row]}):
                    self.assertTrue(client.execute("assets", request)["isSuccess"])
                    self.assertIn("other-file", client._selection_refs["conn-1"])
                    row["selectionRef"] = "old-folder"
                    self.assert_rejected(client, client.execute("assets", request))

    def test_only_nested_page_can_supply_pagination(self):
        for graph in (False, True):
            for field, value in (("hasMore", True), ("continuationToken", "extra"), ("nextPageToken", "extra")):
                with self.subTest(graph=graph, field=field):
                    client, envelope = self.client(), listing("old")
                    del envelope["result"]["continuationToken"]
                    envelope[field] = value
                    self.assert_rejected(client, self.browse(client, envelope, graph))

    def test_explicit_tenant_must_match_at_every_browse_boundary(self):
        for graph in (False, True):
            for index in range(4):
                with self.subTest(graph=graph, index=index):
                    client, envelope = self.client(), listing("old")
                    page = envelope["result"]
                    layers = [envelope, page, page["collections"][0], page["assets"][0]]
                    layers[index]["tenantId"] = {"value": "other"}
                    self.assert_rejected(client, self.browse(client, envelope, graph))
            envelope = listing("valid")
            envelope["tenantId"] = {"value": "tenant"}
            envelope["result"]["assets"][0]["tenantId"] = "tenant"
            self.assertTrue(self.browse(self.client(), envelope, graph)["isSuccess"])

    def test_graph_ticket_with_foreign_owner_cannot_prepare_or_supply_a_page(self):
        for phase in ("prepare", "submit"):
            for key in ("tenantId", "connectionId", "providerId"):
                with self.subTest(phase=phase, field=key):
                    client = self.client()
                    with patch.object(client, "_request", return_value={
                            **PREPARED, **({key: "other"} if phase == "prepare" else {})}):
                        result = client.execute("graphPrepareBrowse", OWNER)
                    if phase == "submit":
                        self.assertTrue(result["isSuccess"])
                        with patch.object(client, "_request", return_value={
                                **TICKET, key: "other", "status": "Completed", "output": listing("old")}):
                            result = client.execute("graphSubmitBrowse", {"graphKind": "browse"})
                        self.assertFalse(client._graph_bindings["browse"]["statusTerminal"])
                    else:
                        self.assertNotIn("browse", client._graph_bindings)
                    self.assert_rejected(client, result)

    def test_legacy_row_cannot_promote_a_foreign_tenant_handle(self):
        for action, field in (("collections", "collections"), ("assets", "assets"), ("assets", "items"),
                              ("browse", "assets"), ("browse", "collections"), ("browse", "items")):
            with self.subTest(action=action, field=field):
                client = self.client()
                client._collection_ids["conn-1"] = {"local"}
                row = {"tenantId": "other", "collectionId": "foreign", "kind": "folder", "selectionRef": "bad"}
                reply = {"isSuccess": True, field: [row]}
                payload = OWNER
                if action != "browse":
                    reply["httpStatus"] = 200
                    payload = {"connectionId": "conn-1", "collectionRef": "local"}
                with patch.object(client, "_request", return_value=reply):
                    result = client.execute(action, payload)
                self.assertFalse(result["isSuccess"])
                self.assertNotIn("foreign", json.dumps(result))
                self.assertEqual({"conn-1": {"local"}}, client._collection_ids)
                self.assertFalse(client._selection_refs)

    def assert_rejected(self, client, result):
        self.assertFalse(result["isSuccess"])
        self.assertTrue(result["reasonCodes"])
        self.assertFalse({"assets", "collections", "graphOutput", "continuationToken", "pageReceipt"} & result.keys())
        self.assertFalse(client._selection_refs or client._collection_ids or client._browse_locations
                         or client._browse_chain or client._browse_retry)

    def test_newer_direct_listing_supersedes_pending_graph_prepare_or_submit(self):
        for phase in ("prepare", "submit", "unbound-submit"):
            with self.subTest(phase=phase):
                client = self.client()
                if phase != "prepare":
                    with patch.object(client, "_request", return_value=PREPARED):
                        client.execute("graphPrepareBrowse", OWNER)
                replacement = {}

                def delayed(*args, **kwargs):
                    replacement.update(self.browse(client, listing("new"), False))
                    if phase == "prepare":
                        return PREPARED
                    ticket = TICKET if phase == "submit" else {**TICKET, "invocationRef": "f" * 64}
                    return {**ticket, "status": "Completed", "output": listing("old")}

                with patch.object(client, "_request", side_effect=delayed):
                    result = (client.execute("graphPrepareBrowse", OWNER) if phase == "prepare"
                              else client.execute("graphSubmitBrowse", {"graphKind": "browse"}))
                self.assertEqual(["browse_listing_changed"], result["reasonCodes"])
                self.assertNotIn("invocationRef", result)
                self.assertNotIn("assets", result)
                if phase == "prepare":
                    self.assertNotIn("browse", client._graph_bindings)
                else:
                    binding = client._graph_bindings["browse"]
                    self.assertEqual(TICKET["invocationRef"], binding["invocationRef"])
                    self.assertTrue(binding["submitted"])
                    self.assertIs(binding["statusTerminal"], phase == "submit")
                self.assertEqual({"conn-1": {"cloud-selection:new"}}, client._selection_refs)
                self.assertEqual({"conn-1": {"new-folder"}}, client._collection_ids)
                continuation = {**OWNER, "continuationToken": "new-cursor", "pageReceipt": replacement["pageReceipt"]}
                with patch.object(client, "_request", return_value={**listing("last"), "httpStatus": 200}):
                    self.assertTrue(client.execute("browse", continuation)["isSuccess"])

    def test_direct_listing_retires_only_unsent_browse_preparation(self):
        client = self.client()
        with patch.object(client, "_request", return_value=PREPARED):
            client.execute("graphPrepareBrowse", OWNER)
        self.assertTrue(self.browse(client, listing("new"), False)["isSuccess"])
        with patch.object(client, "_request") as send:
            with self.assertRaisesRegex(fixtures.DriveClientError, "graph_not_prepared"):
                client.execute("graphSubmitBrowse", {"graphKind": "browse"})
            send.assert_not_called()

    def test_another_connections_direct_listing_does_not_discard_my_preparation(self):
        client = self.client()
        client._connection_ids.add("conn-2")
        with patch.object(client, "_request", return_value=PREPARED):
            client.execute("graphPrepareBrowse", {**OWNER, "connectionId": "conn-2"})
        self.assertTrue(self.browse(client, listing("new"), False)["isSuccess"])
        self.assertEqual("conn-2", client._graph_bindings["browse"]["connectionId"])
        self.assertFalse(client._graph_bindings["browse"]["submitted"])

    def test_old_graph_cannot_publish_after_reset_reusing_the_connection_id(self):
        client = self.client()
        with patch.object(client, "_request", return_value=PREPARED):
            client.execute("graphPrepareBrowse", OWNER)

        def delayed(*args, **kwargs):
            client.clear_local_session()
            client._connection_ids.add("conn-1")
            return {**TICKET, "status": "Completed", "output": listing("old")}

        with patch.object(client, "_request", side_effect=delayed):
            result = client.execute("graphSubmitBrowse", {"graphKind": "browse"})
        self.assert_rejected(client, result)
        self.assertEqual(["connection_binding_changed"], result["reasonCodes"])
        self.assertNotIn("browse", client._graph_bindings)

    def test_direct_listing_preserves_terminal_ticket_for_observation(self):
        client = self.client()
        self.assertTrue(self.browse(client, listing("old"), True)["isSuccess"])
        self.assertTrue(self.browse(client, listing("new"), False)["isSuccess"])
        self.assertTrue(client._graph_bindings["browse"]["statusTerminal"])
        route = client._bound_body("graphStatus", {"graphKind": "browse"})
        self.assertEqual(TICKET["invocationRef"], route["__graphInvocationRef"])

    def test_late_submit_cannot_consume_a_reprepared_ticket_with_same_identifiers(self):
        client = self.client()
        with patch.object(client, "_request", return_value=PREPARED):
            client.execute("graphPrepareBrowse", OWNER)

        def delayed(*args, **kwargs):
            # A separate status observation settled the first submission.
            client._graph_bindings["browse"]["statusTerminal"] = True
            with patch.object(client, "_request", return_value=PREPARED):
                self.assertTrue(client.execute("graphPrepareBrowse", OWNER)["isSuccess"])
            return {**TICKET, "status": "Completed", "output": listing("old")}

        with patch.object(client, "_request", side_effect=delayed):
            result = client.execute("graphSubmitBrowse", {"graphKind": "browse"})
        self.assertEqual(["browse_listing_changed"], result["reasonCodes"])
        self.assertFalse(client._graph_bindings["browse"]["submitted"])
        self.assertFalse(client._selection_refs or client._collection_ids or client._browse_chain)

    def test_shortcut_handoff_uses_only_the_selected_handle_and_bound_publication(self):
        for graph in (False, True):
            for mismatch in (False, True):
                with self.subTest(graph=graph, mismatch=mismatch):
                    client, envelope = self.client(), listing("shortcut")
                    page = envelope["result"]
                    page["collections"].append({"collectionId": "second", "kind": "folder", "displayName": "Shared"})
                    page["assets"][0].update(isShortcut=True, resourceKey="private-key",
                                             rawRef={"providerItemId": "private-target"})
                    result = self.browse(client, envelope, graph)
                    self.assertTrue(result["isSuccess"])
                    self.assertEqual(2, len(result["collections"]))
                    handle = result["assets"][0]["assetId"]
                    fingerprint = hashlib.sha256(handle.encode()).hexdigest()
                    record = {"artifactId": "artifact-1", "tenantId": "tenant", "state": "Published",
                              "sizeBytes": 40, "revision": 1, "contentSha256": "c" * 64,
                              "metadata": {**fixtures.drive_provenance(handle),
                                           "sourceSelectionFingerprint": "0" * 64 if mismatch else fingerprint}}
                    reply = {"httpStatus": 200, "isSuccess": True, "publication": {"record": record}}
                    payload = {**fixtures.OptionalDriveCapabilityTests._acquisition(), "selectionRef": handle}
                    with patch.object(client, "_request", return_value=reply) as send:
                        acquired = client.execute("acquire", payload)
                    body = send.call_args.kwargs["body"]
                    self.assertEqual("cloud-selection:shortcut", body["selectionRef"])
                    self.assertNotIn("assetId", body)
                    self.assertNotIn("private-", json.dumps([result, body, acquired]))
                    self.assertEqual(not mismatch, acquired["isSuccess"])
                    self.assertEqual(not mismatch, "artifact-1" in client._source_receipts)

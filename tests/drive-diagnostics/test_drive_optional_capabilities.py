from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from threading import Event
import unittest
from unittest import mock


MODULE = Path(__file__).parents[2] / "src" / "drive-diagnostics" / "engine_client.py"
SPEC = importlib.util.spec_from_file_location("drive_optional_client", MODULE)
assert SPEC and SPEC.loader
module = importlib.util.module_from_spec(SPEC)
sys.modules["drive_optional_client"] = module
SPEC.loader.exec_module(module)
Config = module.Config
DriveClient = module.DriveClient
DriveClientError = module.DriveClientError


def drive_provenance(selection="selection-1", connection="conn-1"):
    return {
        "sourceKind": "external-media",
        "sourceProvider": "google-drive",
        "sourceConnectionId": connection,
        "sourceSelectionFingerprint": hashlib.sha256(selection.encode("utf-8")).hexdigest(),
    }


OPTIONAL_CONTRACTS = {
    "operations": {
        "browse": {"method": "POST", "path": "/engine/v1/cloud/media:browse"},
        "collections": {"method": "POST", "path": "/engine/v1/cloud/collections:list"},
        "assets": {"method": "POST", "path": "/engine/v1/cloud/assets:list"},
        "acquire": {"method": "POST", "path": "/engine/v1/cloud/media:acquire-retained"},
        "revoke": {"method": "POST", "path": "/engine/v1/cloud/connections/{connectionId}/revoke"},
        "inspect": {"method": "GET", "path": "/engine/v1/media/artifacts/{artifactId}"},
        "verify": {"method": "POST", "path": "/engine/v1/media/artifacts/{artifactId}:verify"},
        "delete": {"method": "POST", "path": "/engine/v1/media/artifacts/{artifactId}:delete"},
        "graphPrepareBrowse": {"method": "POST", "path": "/engine/v1/external-media/tenants/{tenantId}/prepare/browse"},
        "graphPrepareAcquire": {"method": "POST", "path": "/engine/v1/external-media/tenants/{tenantId}/prepare/acquire-retained"},
        "graphSubmitBrowse": {"method": "POST", "path": "/engine/v1/external-media/tenants/{tenantId}/scopes/{scopeId}/invocations/{invocationRef}/browse"},
        "graphSubmitAcquire": {"method": "POST", "path": "/engine/v1/external-media/tenants/{tenantId}/scopes/{scopeId}/invocations/{invocationRef}/acquire-retained"},
        "graphStatus": {"method": "GET", "path": "/engine/v1/graph-jobs/tenants/{tenantId}/scopes/{scopeId}/invocations/{invocationRef}/status"},
        "graphWatch": {"method": "POST", "path": "/engine/v1/graph-jobs/tenants/{tenantId}/scopes/{scopeId}/invocations/{invocationRef}/watch"},
        "graphCancel": {"method": "POST", "path": "/engine/v1/graph-jobs/tenants/{tenantId}/scopes/{scopeId}/invocations/{invocationRef}/cancel"},
    }
}


def observation_cursor(scope_id: str, *, tenant_id: str = "tenant", job_id: str = "job-1", after_sequence: int = 0) -> dict:
    return {
        "contractVersion": 1,
        "scope": {"contractVersion": 1, "tenantId": tenant_id, "scopeId": scope_id,
                  "graphFingerprint": "a" * 64, "rootJob": {"jobId": job_id},
                  "correlationId": "correlation-1", "graphSpecId": "graph-1"},
        "jobCursors": [{"schemaVersion": 1, "job": {"jobId": job_id}, "afterSequence": after_sequence}],
    }


def disposition_for(state: str) -> str:
    return state if state in {"succeeded", "failed", "cancelled", "timed_out", "lost", "superseded"} else "active"


def observation_projection(scope_id: str, *, tenant_id: str = "tenant", job_id: str = "job-1",
                           state: str = "running", artifacts: list[dict] | None = None) -> dict:
    return {
        "contractVersion": 1,
        "projectionId": "projection-1",
        "tenantId": tenant_id,
        "scopeId": scope_id,
        "correlationId": "correlation-1",
        "graphSpecId": "graph-1",
        "graphFingerprint": "a" * 64,
        "asOfUtc": "2026-11-19T20:00:00Z",
        "advisoryOnly": True,
        "jobs": [{
            "contractVersion": 1,
            "job": {"jobId": job_id}, "rootJob": {"jobId": job_id}, "sequence": 0,
            "currentState": state, "terminalDisposition": disposition_for(state),
            "artifacts": list(artifacts or []),
        }],
    }


class OptionalDriveCapabilityTests(unittest.TestCase):
    def setUp(self):
        self.contracts = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False)
        json.dump(OPTIONAL_CONTRACTS, self.contracts)
        self.contracts.close()
        self.addCleanup(lambda: Path(self.contracts.name).unlink(missing_ok=True))
        self.client = DriveClient(
            Config("http://127.0.0.1:8765", "token", "product", "env", "tenant", "workspace", "consumer", user_id="user"),
            self.contracts.name,
        )
        self.client._connection_ids = {"conn-1"}

    def test_missing_projection_is_unavailable_without_network_or_legacy_import(self):
        contracts = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False)
        json.dump({"operations": {}}, contracts)
        contracts.close()
        self.addCleanup(lambda: Path(contracts.name).unlink(missing_ok=True))
        client = DriveClient(self.client.config, contracts.name)
        with mock.patch.object(client, "_request") as request:
            result = client.execute("browse", {"connectionId": "conn-1", "view": "my-drive"})
        self.assertEqual(["capability_unavailable"], result["reasonCodes"])
        request.assert_not_called()

    def test_browse_is_explicit_metadata_only_and_continuation_stays_bound(self):
        response = {
            "isSuccess": True,
            "items": [{
                "selectionRef": "opaque-selection",
                "assetId": "legacy-asset",
                "displayName": "study.dcm",
                "mimeType": "application/dicom",
                "resourceKey": "provider-secret",
                "rawRef": "provider-file-id",
                "localPath": "/private/path",
            }],
            "continuationToken": "opaque-cursor",
        }
        with mock.patch.object(self.client, "_request", return_value=response) as request:
            result = self.client.execute("browse", {"connectionId": "conn-1", "locationKind": "shared_with_me"})
            self.assertTrue(result["isSuccess"])
            self.assertEqual("opaque-cursor", result["continuationToken"])
            self.assertNotIn("resourceKey", json.dumps(result))
            self.assertNotIn("rawRef", json.dumps(result))
            self.assertNotIn("localPath", json.dumps(result))
            self.client.execute("browse", {
                "connectionId": "conn-1", "locationKind": "shared_with_me", "continuationToken": result["continuationToken"]
            })
        self.assertEqual("opaque-cursor", request.call_args.kwargs["body"]["location"]["continuationToken"])
        self.assertEqual("shared_with_me", request.call_args.kwargs["body"]["location"]["locationKind"])

    def test_location_must_come_from_this_accounts_browse_result(self):
        c = self.client
        c._connection_ids.add("conn-2")
        ref = "cloud-selection:owned"
        row = {"collectionId": ref, "kind": "shared_drive", "driveId": "drive-one"}
        page = {"httpStatus": 200, "isSuccess": True, "connectionId": "conn-1",
                "result": {"isSuccess": True, "collections": [row], "assets": []}}
        root = {"connectionId": "conn-1", "locationKind": "shared_drives"}
        selected = {"connectionId": "conn-1", "locationKind": "shared_drive",
                    "locationRef": ref, "driveId": "drive-one"}
        with mock.patch.object(c, "_request", return_value=page) as request:
            self.assertTrue(c.execute("browse", root)["isSuccess"])
            request.reset_mock()
            for action in ("browse", "graphPrepareBrowse"):
                for changes in ({"connectionId": "conn-2"}, {"locationRef": "cloud-selection:invented"},
                                {"locationKind": "folder"}, {"locationKind": "my_drive_root"},
                                {"driveId": "unrelated-drive"}):
                    with self.subTest(action=action, changes=changes), self.assertRaisesRegex(
                            DriveClientError, "browse_location_invalid"):
                        c.execute(action, {**selected, **changes})
            request.assert_not_called()
            self.assertTrue(c.execute("browse", selected)["isSuccess"])
            c._clear_connection_bindings()
            c._connection_ids.add("conn-1")
            with self.assertRaisesRegex(DriveClientError, "browse_location_invalid"):
                c.execute("browse", selected)
            self.assertEqual(1, request.call_count)

    def test_legacy_or_conflicting_folders_cannot_authorize_graph_navigation(self):
        c = self.client
        location = {"connectionId": "conn-1", "locationKind": "folder", "locationRef": "opaque"}
        row = {"collectionRef": "opaque", "kind": "folder"}
        with mock.patch.object(c, "_request", return_value={"isSuccess": True, "collections": [row]}) as request:
            self.assertTrue(c.execute("collections", {"connectionId": "conn-1"})["isSuccess"])
            with self.assertRaisesRegex(DriveClientError, "browse_location_invalid"):
                c.execute("graphPrepareBrowse", location)
            for kind in ("folder", "shared_drive", "folder"):
                request.return_value = {"httpStatus": 200, "isSuccess": True, "connectionId": "conn-1",
                                        "result": {"isSuccess": True, "collections": [{"collectionId": "opaque", "kind": kind}],
                                                   "assets": []}}
                self.assertTrue(c.execute("browse", {"connectionId": "conn-1"})["isSuccess"])
            with self.assertRaisesRegex(DriveClientError, "browse_location_invalid"):
                c.execute("graphPrepareBrowse", location)
            self.assertEqual(4, request.call_count)

    def test_page_cursor_stays_with_origin_and_expires_after_refresh(self):
        client = self.client
        client._connection_ids.add("conn-2")
        start = {"connectionId": "conn-1", "locationKind": "folder", "locationRef": "f1",
                 "driveId": "drive-1", "pageSize": 20}
        client._remember_collections({"collections": [
            {"collectionId": "f1", "kind": "folder", "driveId": "drive-1"}]}, "conn-1", browse=True)
        follow = {**start, "continuationToken": "opaque"}
        page = {"isSuccess": True, "assets": [], "collections": [], "continuationToken": "opaque"}
        with mock.patch.object(client, "_request", return_value=page) as request:
            self.assertTrue(client.execute("browse", start)["isSuccess"])
            for changes in ({"connectionId": "conn-2"}, {"locationKind": "shared_drive"},
                            {"locationRef": "f2"}, {"driveId": "drive-2"}, {"pageSize": 30},
                            {"continuationToken": "other"}):
                with self.subTest(changes=changes), self.assertRaisesRegex(
                        DriveClientError, "continuation_token_scope_mismatch"):
                    client.execute("browse", {**follow, **changes})
            with self.assertRaisesRegex(DriveClientError, "continuation_token_scope_mismatch"):
                client.execute("graphPrepareBrowse", follow)
            client._clear_connection_bindings()
            client._connection_ids.add("conn-1")
            with self.assertRaisesRegex(DriveClientError, "continuation_token_scope_mismatch"):
                client.execute("browse", follow)
            self.assertEqual(1, request.call_count)

    def test_page_cursor_cycle_stops_before_remembering_rows(self):
        start = {"connectionId": "conn-1", "locationKind": "my_drive_root"}
        def page(cursor, assets=()):
            return {"isSuccess": True, "collections": [], "assets": list(assets), "continuationToken": cursor}
        with mock.patch.object(self.client, "_request", side_effect=[
                page("A"), page("B"), page("A", [{"selectionRef": "discard"}])]) as request:
            self.client.execute("browse", start)
            self.client.execute("browse", {**start, "continuationToken": "A"})
            with self.assertRaisesRegex(DriveClientError, "continuation_token_scope_mismatch"):
                self.client.execute("browse", {**start, "continuationToken": "A"})
            result = self.client.execute("browse", {**start, "continuationToken": "B"})
            self.assertFalse(result["isSuccess"])
            self.assertEqual(["continuation_token_repeated"], result["reasonCodes"])
            self.assertNotIn("discard", self.client._selection_refs.get("conn-1", set()))
            with self.assertRaisesRegex(DriveClientError, "continuation_token_scope_mismatch"):
                self.client.execute("browse", {**start, "continuationToken": "B"})
            self.assertEqual(3, request.call_count)

    def test_page_retry_requires_the_exact_live_listing_and_only_one_attempt(self):
        c = self.client
        c._connection_ids.add("conn-2")
        c._remember_collections({"collections": [
            {"collectionId": f, "kind": "folder", "driveId": "d"} for f in ("f1", "f2")
        ]}, "conn-1", browse=True)
        start = {"connectionId": "conn-1", "locationKind": "folder", "locationRef": "f1",
                 "driveId": "d", "pageSize": 20}
        first = {"isSuccess": True, "assets": [], "collections": [], "continuationToken": "A"}
        with mock.patch.object(c, "_request", side_effect=[
                first, DriveClientError("engine_unreachable"), DriveClientError("engine_unreachable"),
                first, first, first, {**first, "continuationToken": None}]) as request:
            follow = {**start, "continuationToken": "A", "pageReceipt": c.execute("browse", start)["pageReceipt"]}
            self.assertTrue(c.execute("browse", follow)["pageRetryable"])
            retry = {**follow, "explicitRetry": True}
            for changes in ({"connectionId": "conn-2"}, {"locationRef": "f2"}, {"driveId": "other"},
                            {"pageSize": 30}, {"continuationToken": "other"}, {"pageReceipt": "0" * 32}):
                with self.subTest(changes=changes), self.assertRaises(DriveClientError):
                    c.execute("browse", {**retry, **changes})
            with self.assertRaises(DriveClientError):
                c.execute("graphPrepareBrowse", retry)
            with self.assertRaises(DriveClientError):
                c.execute("browse", follow)
            self.assertEqual(2, request.call_count)
            self.assertFalse(c.execute("browse", retry).get("pageRetryable"))
            with self.assertRaises(DriveClientError):
                c.execute("browse", retry)
            # A fresh listing can legitimately receive the very same Engine token.
            root = {"connectionId": "conn-1", "locationKind": "shared_drives"}
            old = {**root, "continuationToken": "A", "pageReceipt": c.execute("browse", root)["pageReceipt"]}
            c.execute("browse", root)
            with self.assertRaises(DriveClientError):
                c.execute("browse", {**old, "explicitRetry": True})
            c._clear_connection_bindings()
            c._connection_ids.add("conn-1")
            fresh = c.execute("browse", root)
            with self.assertRaises(DriveClientError):
                c.execute("browse", old)
            # If the original never reached the bridge, the current receipt is still usable.
            self.assertTrue(c.execute("browse", {**old, "pageReceipt": fresh["pageReceipt"],
                                                 "explicitRetry": True})["isSuccess"])
            self.assertEqual(7, request.call_count)

    def test_page_retry_never_restores_refused_malformed_or_cyclic_continuations(self):
        start = {"connectionId": "conn-1", "locationKind": "shared_with_me"}
        page = {"isSuccess": True, "assets": [], "collections": [], "continuationToken": "A"}
        for invalid in (page, {**page, "incompleteSearch": True}, {**page, "httpStatus": 200},
                        {"isSuccess": False, "reasonCodes": ["cloud_pagination_cursor_invalid"]},
                        {"isSuccess": False, "reasonCodes": ["engine_unreachable"], "pageRetryable": True}):
            with self.subTest(invalid=invalid), mock.patch.object(
                    self.client, "_request", side_effect=[page, invalid]) as request:
                receipt = self.client.execute("browse", start)["pageReceipt"]
                follow = {**start, "continuationToken": "A", "pageReceipt": receipt}
                result = self.client.execute("browse", follow)
                self.assertFalse(result["isSuccess"])
                self.assertNotIn("pageRetryable", result)
                with self.assertRaises(DriveClientError):
                    self.client.execute("browse", {**follow, "explicitRetry": True})
                self.assertEqual(2, request.call_count)

    def test_page_retry_cannot_replace_a_newer_listing_on_late_completion(self):
        c = self.client
        start = {"connectionId": "conn-1", "locationKind": "my_drive_root"}
        page = {"isSuccess": True, "assets": [], "collections": [], "continuationToken": "A"}
        for interrupted in (False, True):
            def late(*args, **kwargs):
                with mock.patch.object(c, "_request", return_value=page):
                    replacement.update(c.execute("browse", start))
                if interrupted:
                    raise DriveClientError("engine_unreachable")
                return {**page, "assets": [{"selectionRef": "discard"}], "continuationToken": "old"}

            replacement = {}
            with self.subTest(interrupted=interrupted), mock.patch.object(c, "_request", return_value=page) as req:
                follow = {**start, "continuationToken": "A", "pageReceipt": c.execute("browse", start)["pageReceipt"]}
                req.side_effect = late
                result = c.execute("browse", follow)
                self.assertFalse(result["isSuccess"])
                self.assertFalse(result.get("pageRetryable"))
                self.assertNotIn("discard", c._selection_refs.get("conn-1", set()))
                with self.assertRaises(DriveClientError):
                    c.execute("browse", {**follow, "explicitRetry": True})
                req.side_effect = None
                req.return_value = {**page, "continuationToken": None}
                self.assertTrue(c.execute("browse", {**follow, "pageReceipt": replacement["pageReceipt"]})["isSuccess"])

    def test_page_cursor_late_response_cannot_rebind_same_connection(self):
        def late(*args, **kwargs):
            self.client._clear_connection_bindings()
            self.client._connection_ids.add("conn-1")
            return {"isSuccess": True, "assets": [{"selectionRef": "discard"}], "continuationToken": "late"}
        start = {"connectionId": "conn-1", "locationKind": "shared_with_me"}
        with mock.patch.object(self.client, "_request", side_effect=late) as request:
            result = self.client.execute("browse", start)
            self.assertFalse(result["isSuccess"])
            self.assertNotIn("discard", self.client._selection_refs.get("conn-1", set()))
            with self.assertRaisesRegex(DriveClientError, "continuation_token_scope_mismatch"):
                self.client.execute("browse", {**start, "continuationToken": "late"})
            self.assertEqual(1, request.call_count)

    def test_response_isolation_after_refresh_reuses_connection_id(self):
        target = {"connectionId": "conn-1"}
        record = {**self._inspection(), "tenantId": {"value": "tenant"}, "artifactId": {"value": "artifact-1"},
                  "metadata": drive_provenance()}
        del record["httpStatus"]
        for action, payload, reply in (
            ("collections", target, {"collections": [{"collectionId": "old-folder"}]}),
            ("assets", {**target, "collectionRef": "old-folder"}, {"assets": [{"selectionRef": "old-file"}]}),
            ("acquire", self._acquisition(), {"publication": {"record": record}}),
            ("revoke", target, {}),
        ):
            with self.subTest(action=action):
                c = DriveClient(self.client.config)
                c._connection_ids.add("conn-1")
                c._selection_refs["conn-1"] = {"selection-1"}
                c._collection_ids["conn-1"] = {"old-folder"}
                waiting, resume = Event(), Event()

                def transport(method, path, **kwargs):
                    if method == "GET":
                        ready = {**target, "providerId": "google-drive", "ownerScope": c.config.owner_scope,
                                 "mode": "user_oauth", "credentialState": "configured", "state": "ready",
                                 "hasCredentialRef": True}
                        return {"httpStatus": 200, "isSuccess": True, "connections": [ready]}
                    waiting.set()
                    self.assertTrue(resume.wait(5))
                    return {"httpStatus": 200, "isSuccess": True, **reply}

                with mock.patch.object(c, "_request", side_effect=transport), ThreadPoolExecutor(1) as worker:
                    old = worker.submit(c.execute, action, payload)
                    try:
                        self.assertTrue(waiting.wait(5))
                        self.assertEqual("conn-1", c.execute("connections")["connections"][0]["connectionId"])
                        c._collection_ids["conn-1"] = {"new-folder"}
                    finally:
                        resume.set()
                    result = old.result(timeout=5)
                self.assertEqual({"action": action, "isSuccess": False,
                                  "reasonCodes": ["connection_binding_changed"]}, result)
                self.assertEqual({"conn-1"}, c._connection_ids)
                self.assertEqual({"conn-1": {"new-folder"}}, c._collection_ids)
                self.assertEqual(({}, {}, {}, {}), (c._asset_ids, c._selection_refs, c._source_receipts, c._artifact_ids))

    def test_response_isolation_for_two_overlapping_folder_lists(self):
        c = self.client
        c._connection_ids.add("conn-2")

        def transport(method, path, *, body, **kwargs):
            owner = body["connectionId"]
            if owner == "conn-1":
                second = c.execute("collections", {"connectionId": "conn-2"})
                self.assertEqual("conn-2", second["connectionId"])
            return {"httpStatus": 200, "isSuccess": True, "collections": [{"collectionId": owner + "-folder"}]}

        with mock.patch.object(c, "_request", side_effect=transport):
            first = c.execute("collections", {"connectionId": "conn-1"})
            self.assertEqual("conn-1", first["connectionId"])
            with self.assertRaisesRegex(DriveClientError, "unknown_collection_reference"):
                c.execute("assets", {"connectionId": "conn-2", "collectionRef": "conn-1-folder"})
        self.assertEqual({"conn-1": {"conn-1-folder"}, "conn-2": {"conn-2-folder"}}, c._collection_ids)

    def test_response_isolation_rejects_conflicting_legacy_pages(self):
        for action, page in (
            ("collections", {"connectionId": "conn-2", "collections": [{"collectionId": "foreign"}]}),
            ("assets", {"providerId": "other", "assets": [{"selectionRef": "foreign"}]}),
            ("assets", {"items": [{"connectionId": "conn-2", "selectionRef": "foreign"}]}),
            ("assets", {"items": [{"providerId": "other", "assetId": "foreign"}]}),
            ("assets", {"incompleteSearch": True, "assets": [{"assetId": "foreign"}]}),
        ):
            with self.subTest(action=action, page=page):
                c = DriveClient(self.client.config)
                c._connection_ids.add("conn-1")
                c._collection_ids["conn-1"] = {"local"}
                reply = {"httpStatus": 200, "isSuccess": True, **page}
                with mock.patch.object(c, "_request", return_value=reply):
                    result = c.execute(action, {"connectionId": "conn-1", "collectionRef": "local"})
                self.assertFalse(result["isSuccess"])
                self.assertNotIn("foreign", json.dumps(result))
                self.assertEqual({"conn-1": {"local"}}, c._collection_ids)
                self.assertEqual(({}, {}), (c._asset_ids, c._selection_refs))

    def test_browse_projects_only_canonical_download_capability_from_metadata(self):
        response = {
            "isSuccess": True,
            "items": [
                {"displayName": "blocked.bin", "mimeType": "application/octet-stream",
                 "metadata": {"driveCanDownload": "false", "providerSecret": "must-not-leak"}},
                {"displayName": "allowed.bin", "mimeType": "application/octet-stream",
                 "metadata": {"driveCanDownload": "true"}},
                {"displayName": "unknown.bin", "mimeType": "application/octet-stream",
                 "metadata": {"driveCanDownload": "maybe"}},
            ],
        }
        with mock.patch.object(self.client, "_request", return_value=response):
            result = self.client.execute("browse", {"connectionId": "conn-1", "locationKind": "my_drive_root"})
        assets = result["items"]
        self.assertEqual(False, assets[0]["canDownload"])
        self.assertEqual(True, assets[1]["canDownload"])
        self.assertNotIn("canDownload", assets[2])
        self.assertNotIn("metadata", json.dumps(result))
        self.assertNotIn("providerSecret", json.dumps(result))

    def test_browse_normalizes_canonical_nested_result_and_preserves_inner_failure(self):
        success = {
            "httpStatus": 200,
            "isSuccess": True,
            "connectionId": "conn-1",
            "result": {
                "isSuccess": True,
                "collections": [{"collectionId": "folder-nested", "kind": "folder", "displayName": "Shared"}],
                "assets": [{"assetId": "asset-nested", "displayName": "study.dcm"}],
                "continuationToken": "cursor-nested",
            },
        }
        with mock.patch.object(self.client, "_request", return_value=success):
            result = self.client.execute("browse", {"connectionId": "conn-1", "locationKind": "my_drive_root"})
        self.assertTrue(result["isSuccess"])
        self.assertEqual("folder-nested", result["collections"][0]["collectionId"])
        self.assertEqual("asset-nested", result["assets"][0]["assetId"])
        self.assertEqual("cursor-nested", result["continuationToken"])

        failure = {
            "httpStatus": 200,
            "isSuccess": True,
            "connectionId": "conn-1",
            "result": {"isSuccess": False, "reasonCodes": ["cloud_collection_access_denied"]},
        }
        with mock.patch.object(self.client, "_request", return_value=failure):
            result = self.client.execute("browse", {"connectionId": "conn-1", "locationKind": "my_drive_root"})
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["cloud_collection_access_denied"], result["reasonCodes"])
        self.assertNotIn("collections", result)

        conflict = {
            "httpStatus": 200,
            "isSuccess": True,
            "connectionId": "conn-1",
            "result": {
                "isSuccess": True,
                "connectionId": "conn-2",
                "collections": [],
                "assets": [],
            },
        }
        with mock.patch.object(self.client, "_request", return_value=conflict):
            result = self.client.execute("browse", {"connectionId": "conn-1", "locationKind": "my_drive_root"})
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["engine_response_invalid"], result["reasonCodes"])

    def test_direct_canonical_browse_cloud_selection_roundtrips_with_account_binding(self):
        cloud_selection = "cloud-selection:conn-1:asset-direct"
        response = {
            "httpStatus": 200,
            "isSuccess": True,
            "connectionId": "conn-1",
            "result": {
                "isSuccess": True,
                "incompleteSearch": False,
                "collections": [{"collectionId": "folder-direct", "kind": "folder", "displayName": "Shared"}],
                "assets": [{"assetId": cloud_selection, "displayName": "study.dcm"}],
            },
        }
        with mock.patch.object(self.client, "_request", side_effect=[response, {"isSuccess": True}]) as request:
            result = self.client.execute("browse", {
                "connectionId": "conn-1", "locationKind": "my_drive_root",
            })
            self.assertTrue(result["isSuccess"])
            self.assertIn(cloud_selection, self.client._selection_refs["conn-1"])
            self.assertIn("folder-direct", self.client._collection_ids["conn-1"])
            self.client.execute("acquire", {
                "connectionId": "conn-1", "assetId": cloud_selection, "artifactId": "artifact-direct",
                "maximumBytes": 1000, "publication": {
                    "fileName": "study.dcm", "role": "source", "kind": "SourceMedia",
                    "classification": "Restricted", "subjectIds": [], "allowedPurposes": ["diagnostic"],
                    "consentRequiredPurposes": [], "retentionPolicyId": "policy:test",
                    "retentionClass": "Tier1_Operational", "idempotencyKey": "attempt-direct",
                },
            })
        self.assertEqual(cloud_selection, request.call_args.kwargs["body"]["selectionRef"])

        self.client._connection_ids = {"conn-1", "conn-2"}
        with self.assertRaisesRegex(DriveClientError, "unknown_asset_reference"):
            self.client.execute("acquire", {
                "connectionId": "conn-2", "assetId": cloud_selection, "artifactId": "artifact-cross-account",
                "maximumBytes": 1000, "publication": {
                    "fileName": "study.dcm", "role": "source", "kind": "SourceMedia",
                    "classification": "Restricted", "subjectIds": [], "allowedPurposes": ["diagnostic"],
                    "consentRequiredPurposes": [], "retentionPolicyId": "policy:test",
                    "retentionClass": "Tier1_Operational", "idempotencyKey": "attempt-cross-account",
                },
            })

    def test_browse_rejects_malformed_canonical_success_envelope(self):
        response = {
            "httpStatus": 200, "isSuccess": True, "connectionId": "conn-1", "result": {"assets": []},
        }
        with mock.patch.object(self.client, "_request", return_value=response):
            result = self.client.execute("browse", {"connectionId": "conn-1", "locationKind": "my_drive_root"})
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["engine_response_invalid"], result["reasonCodes"])

    @staticmethod
    def _acquisition():
        return {
            "connectionId": "conn-1", "selectionRef": "selection-1",
            "artifactId": "artifact-1", "maximumBytes": 4096,
            "publication": {
                "fileName": "fixture.dcm", "role": "source", "kind": "SourceMedia",
                "classification": "Restricted", "subjectIds": [], "allowedPurposes": ["diagnostic"],
                "consentRequiredPurposes": [], "retentionPolicyId": "policy:test",
                "retentionClass": "Tier1_Operational", "idempotencyKey": "attempt-fixture",
            },
        }

    def test_direct_and_graph_browse_require_canonical_typed_collections(self):
        ref = "cloud-selection:untrusted"
        ticket = {"invocationRef": "a" * 64, "scopeId": "scope", "rootJobId": "job",
                  "graphHash": "c" * 64, "httpStatus": 200}
        cases = {
            "missing-kind": {"collectionId": ref},
            "unsupported-kind": {"collectionId": ref, "kind": "album"},
            "missing-id": {"kind": "folder"},
            "blank-id": {"collectionId": " ", "kind": "folder"},
            "alias-only": {"collectionRef": ref, "kind": "folder"},
            "id-only": {"id": ref, "kind": "folder"},
            "conflict": {"collectionRef": ref, "collectionId": "different", "kind": "folder"},
        }
        for graph in (False, True):
            for name, row in cases.items():
                with self.subTest(graph=graph, case=name):
                    c = DriveClient(self.client.config, self.contracts.name)
                    c._connection_ids = {"conn-1"}
                    owner = {"connectionId": "conn-1"}
                    page = {"isSuccess": True, "collections": [{"collectionId": "good", "kind": "folder"}, row],
                            "assets": [{"assetId": "cloud-selection:sibling"}], "continuationToken": "next"}
                    envelope = {**owner, "isSuccess": True, "result": page}
                    replies = ([{**ticket, "expiresUtc": "2026-11-19T20:00:00Z"},
                                {**ticket, "status": "Completed", "output": envelope}]
                               if graph else [{**envelope, "httpStatus": 200}])
                    with mock.patch.object(c, "_request", side_effect=replies):
                        if graph:
                            c.execute("graphPrepareBrowse", owner)
                            result = c.execute("graphSubmitBrowse", {"graphKind": "browse"})
                        else:
                            result = c.execute("browse", owner)
                    self.assertFalse(result["isSuccess"])
                    self.assertNotIn("continuationToken", result)
                    self.assertFalse(c._browse_locations or c._collection_ids or c._selection_refs)
                    with mock.patch.object(c, "_request") as send:
                        for action in ("browse", "graphPrepareBrowse"):
                            reason = ("graph_reconciliation_required" if graph and action == "graphPrepareBrowse"
                                      else "browse_location_invalid")
                            for handle in (ref, "good"):
                                with self.assertRaisesRegex(DriveClientError, reason):
                                    c.execute(action, {**owner, "locationKind": "folder", "locationRef": handle})
                        send.assert_not_called()

    def _file_selection_page(self, client, graph, rows):
        owner = {"connectionId": "conn-1"}
        ticket = {"invocationRef": "a" * 64, "scopeId": "scope", "rootJobId": "job",
                  "graphHash": "c" * 64, "httpStatus": 200}
        page = {"isSuccess": True, "continuationToken": "next", "assets": rows,
                "collections": [{"collectionId": "cloud-selection:folder", "kind": "folder"}]}
        envelope = {**owner, "isSuccess": True, "result": page}
        replies = ([{**ticket, "expiresUtc": "2026-11-19T20:00:00Z"},
                    {**ticket, "status": "Completed", "output": envelope}]
                   if graph else [{**envelope, "httpStatus": 200}])
        with mock.patch.object(client, "_request", side_effect=replies):
            if graph:
                client.execute("graphPrepareBrowse", owner)
                return client.execute("graphSubmitBrowse", {"graphKind": "browse"})
            return client.execute("browse", owner)

    def test_file_selection_rejects_whole_ambiguous_page_before_installing_cursor_or_handles(self):
        sibling = {"assetId": "cloud-selection:first", "displayName": "same.dcm"}
        cases = [
            {}, {"assetId": " "}, {"assetId": "cloud-selection:"}, {"assetId": "x" * 4097},
            {"assetId": "cloud-selection:second", "selectionRef": "cloud-selection:first"},
            {"assetId": "cloud-selection:second", "opaqueSelectionRef": "other"},
            {"selectionRef": "first", "opaqueSelectionRef": "second"},
            {"selectionRef": "first", "opaqueSelectionRef": None},
            {"selectionRef": " first"}, {"selectionRef": "a\nb"}, {"selectionRef": ["first"]},
            {"assetId": "cloud-selection:first"}, {"opaqueSelectionRef": "cloud-selection:first"},
            {"assetId": "cloud-selection:folder"}, {"selectionRef": "cloud-selection:folder"},
        ]
        for graph in (False, True):
            for index, row in enumerate(cases):
                with self.subTest(graph=graph, case=index):
                    c = DriveClient(self.client.config, self.contracts.name)
                    c._connection_ids = {"conn-1"}
                    result = self._file_selection_page(c, graph, [sibling, row])
                    self.assertFalse(result["isSuccess"])
                    self.assertNotIn("continuationToken", result)
                    self.assertNotIn("assets", result)
                    self.assertFalse(c._browse_chain or c._browse_locations or c._collection_ids
                                     or c._asset_ids or c._selection_refs)

    def test_file_selection_requires_one_observed_handle_even_when_aliases_are_supplied(self):
        first, second = "cloud-selection:first", "cloud-selection:second"
        rows = [{"assetId": first, "selectionRef": first, "displayName": "same.dcm"},
                {"assetId": second, "displayName": "same.dcm"},
                {"assetId": "metadata-only", "displayName": "another.dcm"},
                {"assetId": "legacy-file", "opaqueSelectionRef": "opaque-file"}]
        for graph in (False, True):
            c = DriveClient(self.client.config, self.contracts.name)
            c._connection_ids = {"conn-1"}
            self.assertTrue(self._file_selection_page(c, graph, rows)["isSuccess"])
            request = self._acquisition()
            del request["selectionRef"]
            for action in ("acquire", "graphPrepareAcquire"):
                for ref in (first, second, "opaque-file"):
                    body = c._bound_body(action, {**request, "selectionRef": ref, "opaqueSelectionRef": ref})
                    self.assertEqual(ref, body["selectionRef"])
                    self.assertNotIn("assetId", body)
                for fields in ({"assetId": "metadata-only"}, {"selectionRef": "legacy-file"},
                               {"opaqueSelectionRef": "metadata-only"}, {"selectionRef": first, "assetId": second},
                               {"selectionRef": first, "opaqueSelectionRef": second},
                               {"selectionRef": "", "opaqueSelectionRef": first},
                               {"selectionRef": first, "opaqueSelectionRef": None}):
                    with self.subTest(graph=graph, action=action, fields=fields), mock.patch.object(
                            c, "_request", return_value={"isSuccess": False}) as send:
                        with self.assertRaisesRegex(DriveClientError, "unknown_(asset|selection)_reference"):
                            c.execute(action, {**request, **fields})
                        send.assert_not_called()

    def test_file_selection_legacy_list_cannot_promote_provider_ids_or_conflicting_aliases(self):
        c = self.client
        c._collection_ids["conn-1"] = {"folder"}
        for key in ("assets", "items"):
            for row in ({"assetId": "legacy"}, {"selectionRef": "a", "opaqueSelectionRef": "b"}):
                with self.subTest(key=key, row=row):
                    reply = {"httpStatus": 200, "isSuccess": True, key: [row]}
                    with mock.patch.object(c, "_request", return_value=reply):
                        result = c.execute("assets", {"connectionId": "conn-1", "collectionRef": "folder"})
                    self.assertEqual("assetId" in row, result["isSuccess"])
                    self.assertFalse(c._selection_refs.get("conn-1"))
                    with self.assertRaisesRegex(DriveClientError, "unknown_selection_reference"):
                        c._bound_body("acquire", {**self._acquisition(), "selectionRef": "legacy"})

    def test_direct_and_graph_browse_refuse_foreign_pages_before_saving_refs(self):
        for via_graph in (False, True):
            for scenario in ("outer", "missing", "asset", "folder", "provider", "failed", "inner", "long-token",
                             "token-alias", "incomplete", "incomplete-envelope", "invalid-completeness", "null-row",
                             *(("incomplete-job",) if via_graph else ())):
                with self.subTest(graph=via_graph, scenario=scenario):
                    c = DriveClient(self.client.config, self.contracts.name)
                    c._connection_ids = {"conn-1", "conn-2"}
                    asset = {"assetId": "cloud-selection:other", "connectionId": "conn-1"}
                    folder = {"collectionId": "folder-other", "connectionId": "conn-1", "kind": "folder"}
                    page = {"isSuccess": True, "assets": [asset], "collections": [folder],
                            "continuationToken": "cursor-other"}
                    envelope = {"connectionId": "conn-1", "isSuccess": True, "result": page}
                    if scenario == "outer":
                        envelope["connectionId"] = "conn-2"
                    elif scenario == "missing":
                        del envelope["connectionId"]
                    elif scenario == "asset":
                        asset["connectionId"] = "conn-2"
                    elif scenario == "folder":
                        folder["connectionId"] = "conn-2"
                    elif scenario == "provider":
                        asset["providerId"] = "unrelated"
                    elif scenario == "failed":
                        page["isSuccess"] = False
                    elif scenario == "inner":
                        page["connectionId"] = None
                    elif scenario == "long-token":
                        page["continuationToken"] = "x" * 4097
                    elif scenario == "token-alias":
                        page["nextPageToken"] = "different"
                    elif scenario == "incomplete":
                        page["incompleteSearch"] = True
                    elif scenario == "incomplete-envelope":
                        envelope["incompleteSearch"] = True
                    elif scenario == "invalid-completeness":
                        page["incompleteSearch"] = 0
                    elif scenario == "null-row":
                        page["assets"].append(None)
                    if via_graph:
                        ticket = {"invocationRef": "a" * 64, "scopeId": "scope", "rootJobId": "job",
                                  "graphHash": "c" * 64, "httpStatus": 200}
                        replies = [{**ticket, "expiresUtc": "2026-11-19T20:00:00Z"},
                                   {**ticket, "status": "Completed", "output": envelope}]
                        if scenario == "incomplete-job":
                            replies[1]["incompleteSearch"] = True
                        with mock.patch.object(c, "_request", side_effect=replies):
                            c.execute("graphPrepareBrowse", {"connectionId": "conn-1"})
                            result = c.execute("graphSubmitBrowse", {"graphKind": "browse"})
                        self.assertFalse(c._graph_bindings["browse"]["statusTerminal"])
                    else:
                        with mock.patch.object(c, "_request", return_value={**envelope, "httpStatus": 200}):
                            result = c.execute("browse", {"connectionId": "conn-1"})
                    self.assertFalse(result["isSuccess"])
                    self.assertNotIn("other", json.dumps(result))
                    self.assertEqual(({}, {}, {}), (c._collection_ids, c._selection_refs, c._asset_ids))

    def test_acquire_requires_one_bound_publication(self):
        cases = {
            "wrong-id": {"artifactId": {"value": "other"}},
            "tenant": {"tenantId": {"value": "other"}},
            "account": {"metadata": drive_provenance(connection="conn-2")},
            "provider": {"metadata": {**drive_provenance(), "sourceProvider": "other"}},
            "selection": {"metadata": drive_provenance("selection-2")},
            "state": {"state": "Publishing"}, "hash": {"contentSha256": "abc"},
            "oversize": {"sizeBytes": 4097}, "negative": {"sizeBytes": -1}, "boolean": {"sizeBytes": True},
            "alias": {}, "many": {}, "missing": {}, "empty": {}, "foreign-envelope": {},
        }
        for scenario, change in cases.items():
            with self.subTest(scenario=scenario):
                c = DriveClient(self.client.config, self.contracts.name)
                c._connection_ids = {"conn-1"}
                c._selection_refs["conn-1"] = {"selection-1"}
                record = {"artifactId": {"value": "artifact-1"}, "tenantId": {"value": "tenant"},
                          "state": "Published", "contentSha256": "d" * 64, "sizeBytes": 4096, "revision": 1,
                          "metadata": drive_provenance(), **change}
                response = {"httpStatus": 200, "isSuccess": True, "publication": {"record": record}}
                if scenario == "alias":
                    response["artifactId"] = "other"
                elif scenario == "many":
                    response["artifacts"] = [{"artifactId": "other"}]
                elif scenario == "missing":
                    del record["sizeBytes"]
                elif scenario == "empty":
                    del response["publication"]
                elif scenario == "foreign-envelope":
                    response["connectionId"] = "conn-2"
                with mock.patch.object(c, "_request", return_value=response):
                    result = c.execute("acquire", self._acquisition())
                self.assertFalse(result["isSuccess"])
                self.assertEqual(["engine_response_invalid"], result["reasonCodes"])
                self.assertNotIn("publication", result)
                self.assertNotIn("other", json.dumps(result))
                self.assertEqual({}, c._artifact_ids)

    def test_verify_never_overrides_a_contradictory_failure(self):
        for scenario, extra in {
            "mismatch": {"expectedSha256": "a" * 64, "actualSha256": "b" * 64},
            "failed": {"isSuccess": False}, "tenant": {"tenantId": {"value": "other"}},
        }.items():
            with self.subTest(scenario=scenario):
                response = {"httpStatus": 200, "artifactId": "artifact-1", "exists": True,
                            "verified": True, "reasonCode": "media_artifact_integrity_verified", **extra}
                with mock.patch.object(self.client, "_request", return_value=response):
                    result = self.client.execute("verify", {"artifactId": "artifact-1", "purpose": "diagnostic"})
                self.assertFalse(result["isSuccess"])
                self.assertNotIn("verified", result)

    def test_graph_recovery_checks_requested_handle_and_all_jobs_before_committing(self):
        for scenario in ("submit-id", "submit-scope", "submit-missing", "submit-root", "submit-hash",
                         "submit-failed", "submit-foreign", "different", "many", "bad-hash",
                         "algorithm", "oversize", "unknown-state", "late-failure", "wrong-graph", "different-ticket",
                         "contradiction", "ticket-alias", "status-alias", "extra-job-handle"):
            with self.subTest(scenario=scenario):
                c = DriveClient(self.client.config, self.contracts.name)
                c._connection_ids = {"conn-1"}
                c._selection_refs["conn-1"] = {"selection-1"}
                ticket = {"invocationRef": "a" * 64, "scopeId": "scope", "rootJobId": "job-1",
                          "graphHash": "a" * 64, "httpStatus": 200}
                with mock.patch.object(c, "_request", return_value={**ticket, "expiresUtc": "2026-11-19T20:00:00Z"}):
                    c.execute("graphPrepareAcquire", self._acquisition())
                binding = c._graph_bindings["acquire"]
                if scenario.startswith("submit-"):
                    reply = {**ticket, "status": "Completed", "output": {"artifactId": "artifact-1"}}
                    if scenario == "submit-id":
                        reply["output"]["artifactId"] = "other"
                    elif scenario == "submit-scope":
                        reply["scopeId"] = "other"
                    elif scenario == "submit-root":
                        reply["rootJobId"] = "other"
                    elif scenario == "submit-hash":
                        reply["graphHash"] = "f" * 64
                    elif scenario == "submit-failed":
                        reply["isSuccess"] = False
                    elif scenario == "submit-foreign":
                        reply["output"]["connectionId"] = "conn-2"
                    else:
                        del reply["output"]
                    with mock.patch.object(c, "_request", return_value=reply):
                        result = c.execute("graphSubmitAcquire", {"graphKind": "acquire"})
                else:
                    binding["submitted"] = True
                    artifact = {"artifactId": "artifact-1", "payloadSchemaId": "external-media.retained-handle.v1",
                                "contentHash": "d" * 64, "hashAlgorithm": "sha256", "byteSize": 4096}
                    projection = observation_projection("scope", state="succeeded", artifacts=[artifact])
                    cursor = observation_cursor("scope")
                    reply = {"contractVersion": 1, "httpStatus": 200, "invocationRef": ticket["invocationRef"], "status": {
                        "contractVersion": 1, "status": "Completed", "projection": projection, "nextCursor": cursor}}
                    if scenario == "different":
                        artifact["artifactId"] = "other"
                    elif scenario == "many":
                        projection["jobs"][0]["artifacts"].append({**artifact, "artifactId": "other"})
                    elif scenario == "bad-hash":
                        artifact["contentHash"] = "fake"
                    elif scenario == "algorithm":
                        artifact["hashAlgorithm"] = "md5"
                    elif scenario == "oversize":
                        artifact["byteSize"] += 1
                    elif scenario == "unknown-state":
                        del projection["jobs"][0]["currentState"]
                    elif scenario == "late-failure":
                        for n in range(2, 258):
                            job = {"jobId": f"job-{n}"}
                            cursor["jobCursors"].append({"schemaVersion": 1, "job": job, "afterSequence": 1})
                            projection["jobs"].append({"contractVersion": 1, "job": job, "artifacts": [],
                                                       "rootJob": {"jobId": "job-1"}, "sequence": 1,
                                                       "currentState": "failed" if n == 257 else "succeeded",
                                                       "terminalDisposition": "failed" if n == 257 else "succeeded"})
                    elif scenario == "contradiction":
                        reply["isSuccess"] = False
                    elif scenario == "ticket-alias":
                        reply["graphInvocationRef"] = "f" * 64
                    elif scenario == "status-alias":
                        reply["retainedArtifactId"] = "other"
                    elif scenario == "extra-job-handle":
                        entries = projection["jobs"][0]["artifacts"]
                        entries.extend({"payloadSchemaId": "unrelated"} for _ in range(255))
                        entries.append({**artifact, "artifactId": "other"})
                    elif scenario == "wrong-graph":
                        c._graph_bindings["browse"] = c._graph_bindings.pop("acquire")
                    elif scenario == "different-ticket":
                        c._graph_bindings["browse"] = {**binding, "invocationRef": "b" * 64}
                        reply["invocationRef"] = "b" * 64
                    kind = "browse" if scenario == "wrong-graph" else "acquire"
                    with mock.patch.object(c, "_request", return_value=reply):
                        result = c.execute("graphStatus", {"graphKind": kind})
                self.assertFalse(result["isSuccess"])
                self.assertNotIn("retainedArtifactId", result)
                self.assertNotIn("other", json.dumps(result))
                self.assertFalse(c._artifact_ids)
                if scenario != "late-failure":
                    self.assertNotIn("cursor", binding)
                    self.assertNotIn("graphNextCursor", result)
                    self.assertFalse(binding["statusTerminal"])

    def test_active_job_after_display_cutoff_never_settles_a_ticket(self):
        for via_watch in (False, True):
            with self.subTest(scenario="late-active", watch=via_watch):
                c = DriveClient(self.client.config, self.contracts.name)
                cursor = observation_cursor("scope")
                projection = observation_projection("scope", state="succeeded")
                for n in range(2, 258):
                    job = {"jobId": f"job-{n}"}
                    cursor["jobCursors"].append({"schemaVersion": 1, "job": job, "afterSequence": 1})
                    projection["jobs"].append({"contractVersion": 1, "job": job, "artifacts": [],
                                               "rootJob": {"jobId": "job-1"}, "sequence": 1,
                                               "currentState": "running" if n == 257 else "succeeded",
                                               "terminalDisposition": "active" if n == 257 else "succeeded"})
                body = {"graphKind": "browse", "graphScopeId": "scope", "graphInvocationRef": "a" * 64}
                snapshot = {"contractVersion": 1, "projection": projection, "nextCursor": cursor}
                if via_watch:
                    body["graphCursor"] = cursor
                    snapshot.update(cursor=cursor, changedJobs=[])
                response = {"contractVersion": 1, "invocationRef": "a" * 64, "httpStatus": 200,
                            "watch" if via_watch else "status": snapshot}
                with mock.patch.object(c, "_request", return_value=response):
                    result = c.execute("graphWatch" if via_watch else "graphStatus", body)
                self.assertTrue(result["isSuccess"])
                self.assertFalse(c._graph_bindings["browse"]["statusTerminal"])
                self.assertNotIn("retainedArtifact", result)

    def test_completed_prepared_status_accepts_only_bound_handle_and_stable_digest(self):
        c = self.client
        c._connection_ids = {"conn-1"}
        c._selection_refs["conn-1"] = {"selection-1"}
        ticket = {"invocationRef": "a" * 64, "scopeId": "scope", "rootJobId": "job-1",
                  "graphHash": "a" * 64, "httpStatus": 200, "expiresUtc": "2026-11-19T20:00:00Z"}
        with mock.patch.object(c, "_request", return_value=ticket):
            c.execute("graphPrepareAcquire", self._acquisition())
        binding = c._graph_bindings["acquire"]
        binding["submitted"] = True
        artifact = {"artifactId": "artifact-1", "payloadSchemaId": "external-media.retained-handle.v1",
                    "contentHash": "d" * 64, "hashAlgorithm": "sha256", "byteSize": 4096}
        projection = observation_projection("scope", state="succeeded", artifacts=[artifact])
        reply = {"contractVersion": 1, "httpStatus": 200, "invocationRef": ticket["invocationRef"], "status": {
            "contractVersion": 1, "status": "Completed", "projection": projection, "nextCursor": observation_cursor("scope")}}
        with mock.patch.object(c, "_request", return_value=reply):
            result = c.execute("graphStatus", {"graphKind": "acquire"})
            self.assertTrue(result["isSuccess"])
            self.assertEqual("artifact-1", result["retainedArtifactId"])
            self.assertEqual({"artifact-1"}, c._artifact_ids["conn-1"])
            self.assertTrue(binding["statusTerminal"])
            artifact["contentHash"] = "e" * 64
            reply["status"]["nextCursor"] = observation_cursor("scope", after_sequence=2)
            changed = c.execute("graphStatus", {"graphKind": "acquire"})
            self.assertFalse(changed["isSuccess"])
            self.assertNotIn("retainedArtifactId", changed)
            self.assertEqual(0, binding["cursor"]["jobCursors"][0]["afterSequence"])

    @staticmethod
    def _inspection():
        return {"httpStatus": 200, "artifactId": "artifact-1", "state": "Published",
                "contentSha256": module.hashlib.sha256(b"fixture-bytes").hexdigest(),
                "sizeBytes": 13, "contentType": "application/octet-stream",
                "revision": 9007199254740993, "deleteAfterUtc": None}

    def _catalog_client(self):
        # Match server.py's sibling import even under isolated unittest discovery.
        spec = importlib.util.spec_from_file_location("catalog_cli", MODULE.with_name("catalog_cli.py"))
        adapter = importlib.util.module_from_spec(spec)
        modules = mock.patch.dict(sys.modules, {"catalog_cli": adapter})
        modules.start()
        self.addCleanup(modules.stop)
        spec.loader.exec_module(adapter)
        from dataclasses import replace
        return DriveClient(replace(self.client.config, base_url="https://engine.invalid",
                                   certificate_sha256=module.hashlib.sha256(b"test-cert").hexdigest()))

    @staticmethod
    def _catalog_target():
        return {"retainedArtifactId": "artifact-1", "connectionId": "conn-1"}

    def _catalog_document(self):
        source = self._inspection()
        path = "private-member.dcm"
        return {"contractVersion": "dicom-verified-catalog-v1",
                "source": {"artifactId": "artifact-1", "revision": source["revision"],
                           "sha256": source["contentSha256"]},
                "inventory": {"status": "Supported", "profile": "iso9660-primary-single-session-v1",
                              "entries": [{"path": path, "length": 42, "isDirectory": False, "sha256": "a" * 64}]},
                "members": [{"path": path, "copyDisposition": "Copied",
                             "decodingDisposition": "NotAttempted", "displayDisposition": "NotAttempted"}],
                "inspection": {"contractVersion": "dicom-inspection-report-v1",
                               "profileId": "dicom-part10-explicit-vr-little-endian-v1",
                               "discoveredInstances": [{"path": path, "studyInstanceUid": "1.2.3",
                                   "seriesInstanceUid": "1.2.3.4", "sopInstanceUid": "1.2.3.4.5",
                                   "sha256": "a" * 64, "disposition": "Verified"}],
                               "directoryReports": [], "fileReports": [], "isComplete": True,
                               "studies": [{"studyInstanceUid": "1.2.3", "series": [
                                   {"seriesInstanceUid": "1.2.3.4", "instancePaths": [path]}]}]},
                "acceptance": {"metadataComplete": True, "pixelsDecoded": False, "displayVerified": False}}

    def _catalog_call(self, c, raw=None, *, before=None, after=None, headers=None, status=200,
                      interrupt=None, clock=None):
        import io
        raw = json.dumps(self._catalog_document()).encode() if raw is None else raw
        reply = mock.Mock(status=status)
        reply.getheader = {"Content-Type": "application/vnd.verified-dicom-catalog.v1+json",
                           "Content-Length": str(len(raw)), "Cache-Control": "no-store",
                           **(headers or {})}.get
        stream = io.BytesIO(raw)
        reply.read.side_effect = stream.read
        reply.read1.side_effect = stream.read1
        seen = []
        def response():
            if interrupt:
                interrupt()
            return reply
        def dispatch(method, path, **kw):
            if kw.get("identity_only"):
                self.assertEqual(("GET", c._operation("whoAmI")["path"]), (method, path))
                return {"httpStatus": 200, "tenantId": "tenant"}
            seen.append((method, path, kw))
            if method == "POST":
                return request(method, path, **kw)
            observation = before if len(seen) == 1 else after
            return dict(self._inspection() if observation is None else observation)
        request = c._request
        with mock.patch.object(c, "_request", side_effect=dispatch), \
                mock.patch.object(module.http.client, "HTTPSConnection") as tls, \
                mock.patch.object(module.time, "monotonic", side_effect=clock or (lambda: 0.0)):
            transport = tls.return_value
            transport.sock.getpeercert.return_value = b"test-cert"
            transport.getresponse.side_effect = response
            result = c.execute("dicomCatalog", self._catalog_target())
        if tls.called:
            transport.close.assert_called_once_with()
        return result, seen, transport, reply

    def test_catalog_private_revision_and_summary_only(self):
        c = self._catalog_client()
        self.assertTrue(self._publish_source(c)["isSuccess"])
        result, seen, transport, _ = self._catalog_call(c)
        self.assertEqual(["GET", "POST", "GET"], [x[0] for x in seen])
        self.assertEqual(seen[0], seen[2])
        operation = json.loads(MODULE.with_name("contracts.json").read_text())["operations"]["dicomCatalog"]
        sent = transport.request.call_args
        self.assertEqual(("POST", operation["path"].replace("{artifactId}", "artifact-1")), sent.args)
        self.assertEqual({"revision": 9007199254740993, "sourceSha256": self._inspection()["contentSha256"]},
                         json.loads(sent.kwargs["body"]))
        self.assertEqual("Bearer token", sent.kwargs["headers"]["Authorization"])
        self.assertEqual("application/vnd.verified-dicom-catalog.v1+json", sent.kwargs["headers"]["Accept"])
        self.assertEqual({"isSuccess": True, "action": "dicomCatalog", "reasonCodes": [],
                          "sourceBinding": "publicationRevision", "diagnosticOnly": True,
                          "openVerified": False, "pixelsDecoded": False, "displayVerified": False,
                          "reportedMetadataComplete": True, "inventoryEntryCount": 1, "memberCount": 1,
                          "instanceCount": 1, "studyCount": 1}, result)

    def test_catalog_requires_fresh_direct_pin_and_pinned_tls(self):
        for scenario in ("reload", "graph", "observed-graph", "refresh", "pending", "foreign",
                         "typed-id", "both", "override", "token", "plain", "unprojected"):
            with self.subTest(scenario=scenario):
                c = self._catalog_client()
                payload = self._catalog_target()
                if scenario == "plain":
                    c = DriveClient(self.client.config)
                if scenario == "unprojected":
                    c = DriveClient(c.config, self.contracts.name)
                if scenario in ("graph", "observed-graph"):
                    c._connection_ids = {"conn-1"}
                    c._bind_source("artifact-1", module._SourceReceipt(
                        "conn-1", self._inspection()["contentSha256"], 13,
                        9007199254740993 if scenario == "observed-graph" else None))
                elif scenario != "reload":
                    self.assertTrue(self._publish_source(c)["isSuccess"])
                if scenario == "refresh":
                    c._remember_connections({"connections": [{"connectionId": "conn-1", "providerId": "google-drive"}]})
                if scenario == "pending":
                    c._pending_receipts["artifact-1"] = ("conn-1", "invocation")
                if scenario == "foreign":
                    payload["connectionId"] = "conn-2"
                if scenario in ("typed-id", "both"):
                    payload["artifactId"] = "artifact-1"
                    if scenario == "typed-id":
                        del payload["retainedArtifactId"]
                if scenario == "override":
                    payload["revision"] = 3
                if scenario == "token":
                    payload["tokenFile"] = "untrusted"
                with mock.patch.object(c, "_request") as req:
                    self.assertIs(c.execute("dicomCatalog", payload)["isSuccess"], False)
                    req.assert_not_called()

    def test_catalog_revocation_source_drift_and_rebind_withhold_counts(self):
        for scenario in ("sizeBytes", "revision", "contentSha256", "artifactId", "denied",
                         "after-revision", "after-denied", "refresh-in-post", "rebind-in-post"):
            with self.subTest(scenario=scenario):
                c = self._catalog_client()
                self.assertTrue(self._publish_source(c)["isSuccess"])
                item = self._inspection()
                changes = {"revision": 9007199254740992, "sizeBytes": 14,
                           "contentSha256": "b" * 64, "artifactId": "other", "denied": 403}
                kwargs, expected = {}, 1
                if scenario.endswith("in-post"):
                    def reset():
                        c._clear_connection_bindings()
                        if scenario == "rebind-in-post":
                            self.assertTrue(self._publish_source(c)["isSuccess"])
                    kwargs["interrupt"] = reset
                    expected = 2
                else:
                    key = scenario.removeprefix("after-")
                    item["httpStatus" if key == "denied" else key] = changes[key]
                    expected = 3 if scenario.startswith("after-") else 1
                    kwargs["after" if expected == 3 else "before"] = item
                result, seen, _, _ = self._catalog_call(c, **kwargs)
                self.assertEqual(expected, len(seen))
                self.assertIs(result["isSuccess"], False)
                self.assertNotIn("instanceCount", result)

    def test_catalog_rejects_inexact_private_or_incomplete_responses(self):
        for scenario in ("float", "bool", "revision", "digest", "alias", "duplicate", "invalid-utf8",
                         "unsupported", "incomplete", "limit", "pixels", "display", "zero", "missing", "counts",
                         "wrong-contract", "nan", "garbage", "bad-body", "not-verified",
                         "uncopied", "non-object", "member-mismatch", "file-refused",
                         "inconsistent-study", "not-qualified", "coverage", "unknown-profile"):
            with self.subTest(scenario=scenario):
                c = self._catalog_client()
                self.assertTrue(self._publish_source(c)["isSuccess"])
                doc = self._catalog_document()
                if scenario in ("float", "bool", "revision"):
                    doc["source"]["revision"] = {"float": 9007199254740992.0, "bool": True, "revision": 1}[scenario]
                if scenario == "digest":
                    doc["source"]["sha256"] = "0" * 64
                if scenario == "alias":
                    doc["source"]["artifactId"] = "other"
                if scenario in ("unsupported", "limit"):
                    doc["inventory"]["status"] = "Unsupported" if scenario == "unsupported" else "LimitExceeded"
                if scenario == "incomplete":
                    doc["acceptance"]["metadataComplete"] = False
                if scenario in ("pixels", "display"):
                    doc["acceptance"]["pixelsDecoded" if scenario == "pixels" else "displayVerified"] = True
                if scenario == "zero":
                    doc["inspection"]["discoveredInstances"] = []
                if scenario == "missing":
                    del doc["inspection"]["studies"]
                if scenario == "counts":
                    doc["members"] = []
                if scenario == "not-verified":
                    doc["inspection"]["discoveredInstances"][0]["disposition"] = "UidHashConflict"
                if scenario == "uncopied":
                    doc["members"][0]["copyDisposition"] = "NotAttemptedMemberSizeLimit"
                if scenario == "non-object":
                    doc["inventory"]["entries"] = [None]
                if scenario == "member-mismatch":
                    doc["members"][0]["path"] = "unrelated"
                if scenario == "file-refused":
                    doc["inspection"]["fileReports"] = [{"disposition": "Malformed"}]
                if scenario == "inconsistent-study":
                    doc["inspection"]["studies"][0]["series"][0]["instancePaths"] = ["unrelated"]
                if scenario == "not-qualified":
                    doc["inspection"]["directoryReports"] = [{"isQualified": False}]
                if scenario == "coverage":
                    doc["inspection"]["studies"][0]["series"][0]["instancePaths"] = []
                if scenario == "unknown-profile":
                    doc["inventory"]["profile"] = "private-profile"
                if scenario == "wrong-contract":
                    doc["contractVersion"] = "other"
                if scenario == "nan":
                    doc["members"][0]["extra"] = float("nan")
                raw = json.dumps(doc).encode()
                if scenario == "duplicate":
                    raw = b'{"source":{},' + raw[1:]
                if scenario == "invalid-utf8":
                    raw = raw.decode().encode("utf-16")
                if scenario == "garbage":
                    raw += b"private-member"
                if scenario == "bad-body":
                    raw = b"null"
                result, seen, _, _ = self._catalog_call(c, raw)
                self.assertIs(result["isSuccess"], False)
                self.assertEqual(2, len(seen))
                self.assertNotIn("private", json.dumps(result))
                self.assertNotIn("studyCount", result)

    def test_catalog_deadline_covers_connect_send_and_headers(self):
        import io
        for scenario in ("connect", "send", "headers", "budget"):
            with self.subTest(scenario=scenario):
                c = self._catalog_client()
                c.timeout = 60.0
                self.assertTrue(self._publish_source(c)["isSuccess"])
                now = [0.0]
                observed = []
                data = json.dumps(self._catalog_document()).encode()
                stream = io.BytesIO(data)
                response = mock.Mock(status=200)
                response.getheader = {"Content-Type": "application/vnd.verified-dicom-catalog.v1+json",
                                      "Cache-Control": "no-store", "Content-Length": str(len(data))}.get
                response.read1.side_effect = stream.read1
                response.read.side_effect = stream.read
                def stage(name, budget):
                    observed.append((name, budget))
                    now[0] += 31.0 if scenario == name else 4.0
                request = c._request
                def dispatch(method, path, **kwargs):
                    if kwargs.get("identity_only"):
                        return {"httpStatus": 200, "tenantId": "tenant"}
                    return request(method, path, **kwargs) if method == "POST" else self._inspection()
                with mock.patch.object(c, "_request", side_effect=dispatch), \
                        mock.patch.object(module.time, "monotonic", side_effect=lambda: now[0]), \
                        mock.patch.object(module.http.client, "HTTPSConnection") as tls:
                    transport = tls.return_value
                    transport.sock.getpeercert.return_value = b"test-cert"
                    def budget():
                        return (transport.sock.settimeout.call_args.args[0]
                                if transport.sock.settimeout.called else tls.call_args.kwargs["timeout"])
                    transport.connect.side_effect = lambda: stage("connect", tls.call_args.kwargs["timeout"])
                    transport.request.side_effect = lambda *a, **kw: stage("send", budget())
                    def delayed_headers():
                        stage("headers", budget())
                        return response
                    transport.getresponse.side_effect = delayed_headers
                    result = c.execute("dicomCatalog", self._catalog_target())
                transport.close.assert_called_once_with()
                steps = {"connect": 1, "send": 2, "headers": 3, "budget": 3}[scenario]
                self.assertEqual([("connect", 30.0), ("send", 26.0), ("headers", 22.0)][:steps], observed)
                self.assertIs(result["isSuccess"], scenario == "budget")
                if scenario != "budget":
                    response.read1.assert_not_called()

    def test_ambiguous_engine_json_cannot_establish_artifact_identity(self):
        for scenario, body in (("nested", b'{"record":{"revision":1,"revision":2}}'),
                               ("conflicting", b'{"isSuccess":false,"isSuccess":true}'),
                               ("nan", b'{"isSuccess":true,"sizeBytes":NaN}'),
                               ("infinite", b'{"isSuccess":true,"sizeBytes":1e9999}')):
            with self.subTest(scenario=scenario):
                result = DriveClient._parse_response(body, 200)
                self.assertEqual({"httpStatus": 200, "reasonCodes": ["engine_invalid_response"],
                                  "isSuccess": False}, result)

    def test_catalog_contradictory_inventory_cannot_report_complete(self):
        for scenario in ("uid-hash-conflict", "negative-length", "bad-digest-case",
                         "missing-sop", "empty-reference", "invalid-directory"):
            with self.subTest(scenario=scenario):
                c = self._catalog_client()
                self.assertTrue(self._publish_source(c)["isSuccess"])
                doc = self._catalog_document()
                inspection = doc["inspection"]
                item = inspection["discoveredInstances"][0]
                entries = doc["inventory"]["entries"]
                if scenario == "negative-length":
                    entries[0]["length"] = -1
                if scenario == "bad-digest-case":
                    item["sha256"] = "A" * 64
                if scenario == "missing-sop":
                    del item["sopInstanceUid"]
                if scenario == "uid-hash-conflict":
                    entries.append({**entries[0], "path": "second", "sha256": "b" * 64})
                    doc["members"].append({**doc["members"][0], "path": "second"})
                    inspection["discoveredInstances"].append({**item, "path": "second", "sha256": "b" * 64})
                    inspection["studies"][0]["series"][0]["instancePaths"].append("second")
                if scenario in ("empty-reference", "invalid-directory"):
                    entries.append({**entries[0], "path": "DICOMDIR", "sha256": "b" * 64})
                    doc["members"].append({**doc["members"][0], "path": "DICOMDIR"})
                    inspection["directoryReports"] = [{"path": "DICOMDIR", "isQualified": True,
                        "references": [] if scenario == "empty-reference" else [
                            {"disposition": "Consistent", "referencedPath": item["path"], "sopInstanceUid": "9.9"}]}]
                result, _, _, _ = self._catalog_call(c, json.dumps(doc).encode())
                self.assertIs(result["isSuccess"], False)
                self.assertNotIn("instanceCount", result)

    def test_catalog_exact_framing_and_deadline(self):
        for scenario, headers in (("absent", {"Content-Length": None}), ("too-long", {"Content-Length": "16777217"}),
                 ("duplicate", {"Content-Length": "1, 1"}), ("overrun", {"Content-Length": "8"}),
                 ("short", {"Content-Length": "16384"}), ("wrong-type", {"Content-Type": "application/json"}),
                 ("cache", {"Cache-Control": "public"}), ("encoding", {"Content-Encoding": "gzip"}),
                 ("chunked", {"Transfer-Encoding": "chunked"}), ("denied", {}), ("redirect", {}),
                 ("timeout", {}), ("partial", {})):
            with self.subTest(scenario=scenario):
                c = self._catalog_client()
                self.assertTrue(self._publish_source(c)["isSuccess"])
                times = iter((0.0, 0.1, 100.0))
                result, seen, _, reply = self._catalog_call(
                    c, headers=headers, status={"denied": 403, "redirect": 302, "partial": 206}.get(scenario, 200),
                    clock=(lambda: next(times, 100.0)) if scenario == "timeout" else None)
                self.assertIs(result["isSuccess"], False)
                self.assertNotIn("memberCount", result)
                self.assertEqual(2, len(seen))
                if scenario not in ("short", "overrun", "timeout"):
                    reply.read.assert_not_called()
                    reply.read1.assert_not_called()

    def _publish_source(self, client, **changes):
        client._connection_ids = {"conn-1", "conn-2"}
        client._selection_refs["conn-1"] = {"selection-1"}
        record = {**self._inspection(), "tenantId": {"value": "tenant"},
                  "artifactId": {"value": "artifact-1"}, "metadata": drive_provenance(), **changes}
        del record["httpStatus"]
        response = {"httpStatus": 200, "isSuccess": True, "publication": {"record": record}}
        with mock.patch.object(client, "_request", return_value=response):
            return client.execute("acquire", self._acquisition())

    def _read_source(self, client, observed, *, alias=False):
        # A replacement can appear consistent across both inspections and the stream.
        target = ({"artifactId": "artifact-1"} if alias else
                  {"retainedArtifactId": "artifact-1", "connectionId": "conn-1"})
        stream = {"isSuccess": True, "verifiedBytesRead": observed["sizeBytes"],
                  "contentSha256": observed["contentSha256"]}
        with mock.patch.object(client, "_request", side_effect=[observed, stream, observed]) as transport:
            result = client.execute("verifiedRead", target)
        return result, transport.call_count

    def test_discard_read_never_supplies_open_or_acquisition_proof_on_reload(self):
        for origin in ("unbound", "refreshed", "direct", "graph", "direct-then-graph"):
            with self.subTest(origin=origin):
                c = DriveClient(self.client.config)
                if origin in ("refreshed", "direct", "direct-then-graph"):
                    self.assertTrue(self._publish_source(c)["isSuccess"])
                if origin == "refreshed":
                    with mock.patch.object(c, "_request", return_value={"httpStatus": 403, "isSuccess": False}):
                        c.execute("connections", {})
                if origin in ("graph", "direct-then-graph"):
                    self.assertTrue(self._recover_source(c)["isSuccess"])
                observed = self._inspection()
                unbound = origin in ("unbound", "refreshed")
                if unbound or origin == "graph":
                    # Same bytes may have been republished before the first inspection.
                    observed["revision"] += 1
                for _ in range(2):
                    read, calls = self._read_source(c, observed, alias=True)
                    self.assertIs(read["isSuccess"], True)
                    self.assertEqual(3, calls)
                    self.assertIs(read.get("diagnosticOnly"), True)
                    self.assertIs(read.get("openVerified"), False)
                    self.assertNotIn("retainedArtifactId", read)
                    expected = ("inspectionOnly" if unbound else
                                "graphContent" if origin == "graph" else "publicationRevision")
                    self.assertEqual(expected, read.get("sourceBinding"))
                    self.assertIs(read.get("acquisitionRevisionVerified"), expected == "publicationRevision")
                    if unbound:
                        self.assertNotIn("artifactId", read)
                        self.assertNotIn("artifact-1", c._source_receipts)
                        self.assertFalse(any("artifact-1" in ids for ids in c._artifact_ids.values()))

    def test_publication_and_stream_preserve_the_acquired_identity(self):
        for alias in (False, True):
            for scenario, change in (("stable", {}), ("hash", {"contentSha256": "b" * 64}),
                                     ("length", {"sizeBytes": 10}), ("revision", {"revision": 9007199254740992})):
                with self.subTest(alias=alias, scenario=scenario):
                    c = DriveClient(self.client.config)
                    original = self._inspection()
                    receipt = self._publish_source(c, contentSha256=original["contentSha256"].upper())
                    self.assertTrue(receipt["isSuccess"])
                    result, calls = self._read_source(c, {**original, **change}, alias=alias)
                    self.assertIs(result["isSuccess"], scenario == "stable")
                    self.assertEqual(3 if scenario == "stable" else 1, calls)
                    if scenario == "stable":
                        self.assertEqual("9007199254740993", result["revision"])
                        self.assertEqual(original["contentSha256"], result["contentSha256"])
                    else:
                        self.assertEqual(["engine_verified_read_source_changed"], result["reasonCodes"])
                        self.assertNotIn("contentSha256", result)

    def _pending_submit(self, client, symbol="6"):
        client._connection_ids = {"conn-1"}
        client._selection_refs["conn-1"] = {"selection-1"}
        ticket = {"httpStatus": 200, "invocationRef": symbol * 64, "scopeId": "scope-status",
                  "rootJobId": "job-1", "graphHash": "a" * 64}
        prepare = {**ticket, "expiresUtc": "2026-11-19T20:00:00Z"}
        submit = {**ticket, "status": "Completed", "output": {"artifactId": "artifact-1"}}
        with mock.patch.object(client, "_request", side_effect=[prepare, submit]):
            self.assertTrue(client.execute("graphPrepareAcquire", self._acquisition())["isSuccess"])
            self.assertTrue(client.execute("graphSubmitAcquire", {"graphKind": "acquire"})["isSuccess"])

    def test_pending_graph_only_releases_on_bound_failure_or_cancellation(self):
        for scenario in ("running", "contradictory", "wrong-ticket", "failed", "cancelled", "retry-graph"):
            with self.subTest(scenario=scenario):
                c = DriveClient(self.client.config)
                self._pending_submit(c)
                terminal = scenario in ("failed", "cancelled", "retry-graph")
                state = "running" if scenario in ("running", "contradictory") else "failed"
                label = "Running" if scenario == "running" else "Failed"
                if scenario == "cancelled":
                    state, label = "cancelled", "Cancelled"
                status = {"contractVersion": 1, "status": label, "nextCursor": observation_cursor("scope-status"),
                          "projection": observation_projection("scope-status", state=state, artifacts=[])}
                invocation = "7" * 64 if scenario == "wrong-ticket" else "6" * 64
                with mock.patch.object(c, "_request", return_value={"contractVersion": 1, "httpStatus": 200, "status": status,
                                                                   "invocationRef": invocation}):
                    result = c.execute("graphStatus", {"graphKind": "acquire"})
                self.assertEqual(scenario == "running", result["isSuccess"])
                self.assertIs(c._graph_bindings["acquire"]["statusTerminal"], terminal)
                if not terminal:
                    with self.assertRaisesRegex(DriveClientError, "graph_reconciliation_required"):
                        self._pending_submit(c, "8")
                    self.assertEqual(0, self._read_source(c, self._inspection())[1])
                    with mock.patch.object(c, "_request") as wire:
                        with self.assertRaisesRegex(DriveClientError, "graph_reconciliation_required"):
                            c.execute("acquire", self._acquisition())
                        wire.assert_not_called()
                    continue
                with self.assertRaisesRegex(DriveClientError, "unknown_artifact_reference"):
                    self._read_source(c, self._inspection())
                if scenario == "retry-graph":
                    self._pending_submit(c, "8")
                else:
                    self.assertTrue(self._publish_source(c)["isSuccess"])

    def test_graph_pins_first_matching_inspection_before_another_read(self):
        for scenario in ("read", "lost-body"):
            with self.subTest(scenario=scenario):
                c = DriveClient(self.client.config)
                self.assertTrue(self._recover_source(c)["isSuccess"])
                if scenario == "read":
                    self.assertTrue(self._read_source(c, self._inspection())[0]["isSuccess"])
                else:
                    with mock.patch.object(c, "_request", side_effect=[self._inspection(), {"isSuccess": False}]):
                        read = c.execute("verifiedRead", {"retainedArtifactId": "artifact-1", "connectionId": "conn-1"})
                    self.assertFalse(read["isSuccess"])
                changed = {**self._inspection(), "revision": 9007199254740994}
                result, calls = self._read_source(c, changed)
                self.assertFalse(result["isSuccess"])
                self.assertEqual(1, calls)
                self.assertEqual(["engine_verified_read_source_changed"], result["reasonCodes"])

    def test_lost_graph_reply_blocks_alias_and_direct_retry_until_bound_status(self):
        c = DriveClient(self.client.config)
        c._connection_ids = {"conn-1"}
        c._selection_refs["conn-1"] = {"selection-1"}
        ticket = {"httpStatus": 200, "invocationRef": "6" * 64, "scopeId": "scope-status",
                  "rootJobId": "job-1", "graphHash": "a" * 64, "expiresUtc": "2026-11-19T20:00:00Z"}
        with mock.patch.object(c, "_request", side_effect=[ticket, DriveClientError("engine_unreachable")]):
            self.assertTrue(c.execute("graphPrepareAcquire", self._acquisition())["isSuccess"])
            with self.assertRaisesRegex(DriveClientError, "engine_unreachable"):
                c.execute("graphSubmitAcquire", {"graphKind": "acquire"})
        result, calls = self._read_source(c, self._inspection(), alias=True)
        self.assertFalse(result["isSuccess"])
        self.assertEqual(0, calls)
        with mock.patch.object(c, "_request") as wire:
            with self.assertRaisesRegex(DriveClientError, "graph_reconciliation_required"):
                c.execute("acquire", self._acquisition())
            wire.assert_not_called()
        self._finish_source(c)

    def _finish_source(self, c):
        source = self._inspection()
        handle = {"payloadSchemaId": "external-media.retained-handle.v1", "artifactId": "artifact-1",
                  "hashAlgorithm": "sha256", "contentHash": source["contentSha256"], "byteSize": 13}
        status = {"contractVersion": 1, "status": "Completed", "nextCursor": observation_cursor("scope-status"),
                  "projection": observation_projection("scope-status", state="succeeded", artifacts=[handle])}
        with mock.patch.object(c, "_request", return_value={"contractVersion": 1, "httpStatus": 200, "status": status,
                                                           "invocationRef": "6" * 64}):
            self.assertTrue(c.execute("graphStatus", {"graphKind": "acquire"})["isSuccess"])
        self.assertTrue(c._graph_bindings["acquire"]["statusTerminal"])
        read, calls = self._read_source(c, source)
        self.assertTrue(read["isSuccess"])
        self.assertEqual(3, calls)

    def test_submit_then_status_then_verified_read_uses_one_ticket(self):
        c = DriveClient(self.client.config)
        self._pending_submit(c)
        self._finish_source(c)

    def test_id_only_submit_cannot_lose_the_ticket_to_a_new_prepare(self):
        c = DriveClient(self.client.config)
        self._pending_submit(c)
        with self.assertRaisesRegex(DriveClientError, "graph_reconciliation_required"):
            self._pending_submit(c, "9")

    def test_acquire_needs_a_publication_and_transport_status(self):
        for scenario in ("missing-status", "missing-revision"):
            with self.subTest(scenario=scenario):
                c = DriveClient(self.client.config)
                c._connection_ids = {"conn-1"}
                c._selection_refs["conn-1"] = {"selection-1"}
                record = {**self._inspection(), "tenantId": "tenant", "metadata": drive_provenance()}
                del record["httpStatus"]
                response = {"isSuccess": True, "httpStatus": 200, "publication": {"record": record}}
                if scenario == "missing-status":
                    del response["httpStatus"]
                else:
                    del record["revision"]
                with mock.patch.object(c, "_request", return_value=response):
                    result = c.execute("acquire", self._acquisition())
                self.assertFalse(result["isSuccess"])
                self.assertFalse(c._artifact_ids)

    def test_publication_rejects_invalid_revision_or_rebinding(self):
        for scenario, value in (("null", None), ("bool", True), ("negative", -1),
                                ("zero", 0), ("overflow", 1 << 63), ("float", 1.0), ("string", "1")):
            with self.subTest(scenario=scenario):
                c = DriveClient(self.client.config)
                self.assertFalse(self._publish_source(c, revision=value)["isSuccess"])
                self.assertFalse(c._artifact_ids)
        c = DriveClient(self.client.config)
        self.assertTrue(self._publish_source(c)["isSuccess"])
        self.assertTrue(self._publish_source(c)["isSuccess"])
        self.assertFalse(self._publish_source(c, revision=5)["isSuccess"])
        self.assertTrue(self._read_source(c, self._inspection())[0]["isSuccess"])
        with self.assertRaisesRegex(DriveClientError, "unknown_artifact_reference"):
            c.execute("verifiedRead", {"connectionId": "conn-2", "retainedArtifactId": "artifact-1"})
        with mock.patch.object(c, "_request", return_value={"httpStatus": 403, "isSuccess": False}):
            c.execute("connections")
        with self.assertRaises(DriveClientError):
            self._read_source(c, self._inspection())
        self.assertTrue(self._publish_source(c, revision=5)["isSuccess"])

    def _recover_source(self, c, *, digest=None, connection="conn-1"):
        invocation = "3" * 64
        c._connection_ids = {"conn-1", "conn-2"}
        c._graph_bindings["acquire"] = {"connectionId": connection, "tenantId": "tenant",
                                       "scopeId": "scope-status", "invocationRef": invocation,
                                       "requestBody": {"artifactId": {"value": "artifact-1"}, "maximumBytes": 4096},
                                       "submitted": True, "statusTerminal": False}
        handle = {"payloadSchemaId": "external-media.retained-handle.v1", "artifactId": "artifact-1",
                  "hashAlgorithm": "sha256", "contentHash": digest or self._inspection()["contentSha256"],
                  "byteSize": 13}
        status = {"contractVersion": 1, "status": "Completed", "nextCursor": observation_cursor("scope-status"),
                  "projection": observation_projection("scope-status", state="succeeded", artifacts=[handle])}
        with mock.patch.object(c, "_request", return_value={"contractVersion": 1, "httpStatus": 200, "invocationRef": invocation,
                                                           "status": status}):
            return c.execute("graphStatus", {"graphKind": "acquire"})

    def test_graph_recovery_pins_content_and_cannot_weaken_direct_revision(self):
        for scenario in ("stable", "digest", "size", "revision", "collision", "foreign"):
            with self.subTest(scenario=scenario):
                c = DriveClient(self.client.config)
                if scenario in ("revision", "collision", "foreign"):
                    self.assertTrue(self._publish_source(c)["isSuccess"])
                result = self._recover_source(c, digest="c" * 64 if scenario == "collision" else None,
                                              connection="conn-2" if scenario == "foreign" else "conn-1")
                if scenario in ("collision", "foreign"):
                    self.assertFalse(result["isSuccess"])
                    self.assertNotIn("cursor", c._graph_bindings["acquire"])
                    self.assertNotIn("retainedArtifactId", result)
                    self.assertTrue(self._read_source(c, self._inspection())[0]["isSuccess"])
                    continue
                self.assertTrue(result["isSuccess"])
                observed = self._inspection()
                if scenario == "digest":
                    observed["contentSha256"] = "b" * 64
                if scenario == "size":
                    observed["sizeBytes"] += 1
                if scenario == "revision":
                    observed["revision"] += 1
                read, calls = self._read_source(c, observed)
                self.assertIs(read["isSuccess"], scenario == "stable")
                self.assertEqual(3 if scenario == "stable" else 1, calls)

    def test_id_only_graph_submit_waits_for_content_receipt_before_binary_read(self):
        c = DriveClient(self.client.config)
        c._connection_ids = {"conn-1"}
        c._selection_refs["conn-1"] = {"selection-1"}
        invocation = "4" * 64
        prepare = {"invocationRef": invocation, "scopeId": "scope-acquire",
                   "rootJobId": "job-acquire", "graphHash": "b" * 64, "expiresUtc": "2026-11-19T20:00:00Z",
                   "httpStatus": 200}
        submit = {"isSuccess": True, "invocationRef": invocation, "scopeId": "scope-acquire",
                  "rootJobId": "job-acquire", "graphHash": "b" * 64, "status": "Completed",
                  "output": {"artifactId": "artifact-1"}}
        with mock.patch.object(c, "_request", side_effect=[prepare, submit]):
            self.assertTrue(c.execute("graphPrepareAcquire", self._acquisition())["isSuccess"])
            self.assertTrue(c.execute("graphSubmitAcquire", {"graphKind": "acquire"})["isSuccess"])
        for alias in (False, True):
            with self.subTest(scenario="id-only", alias=alias):
                read, calls = self._read_source(c, self._inspection(), alias=alias)
                self.assertFalse(read["isSuccess"])
                self.assertEqual(0, calls)
                self.assertEqual(["engine_verified_read_receipt_required"], read["reasonCodes"])

    def test_retained_check_rejects_consistent_replacement_and_preserves_original(self):
        for action in ("inspect", "verify"):
            for change in ({"revision": 9007199254740992}, {"contentSha256": "e" * 64}, {"sizeBytes": 14}):
                for explicit in (False, True):
                    with self.subTest(action=action, change=list(change), explicit=explicit):
                        client = DriveClient(self.client.config)
                        self.assertTrue(self._publish_source(client)["isSuccess"])
                        original = client._source_receipts["artifact-1"]
                        target = {"artifactId": "artifact-1"} if explicit else self._catalog_target()
                        def replaced(method, *args, **kwargs):
                            if method == "GET":
                                return {**self._inspection(), **change}
                            return self._verified_ack()
                        with mock.patch.object(client, "_request", side_effect=replaced) as request:
                            out = client.execute(action, {**target, "purpose": "diagnostic"})
                        self.assertEqual({"action": action, "isSuccess": False,
                                          "reasonCodes": ["engine_verified_read_source_changed"]}, out)
                        self.assertEqual(["GET"], [call.args[0] for call in request.call_args_list])
                        self.assertIs(original, client._source_receipts["artifact-1"])
                        self.assertIsNone(client._active_read)

    @staticmethod
    def _verified_ack():
        return {"httpStatus": 200, "artifactId": "artifact-1", "exists": True, "verified": True,
                "reasonCode": "media_artifact_integrity_verified"}

    def test_retained_check_graph_verification_requires_two_observations_without_upgrading_proof(self):
        for mode in ("stable", "changed", "digest", "late-retirement", "late-reset", "denied", "negative"):
            with self.subTest(mode=mode):
                client = DriveClient(self.client.config)
                self.assertTrue(self._recover_source(client)["isSuccess"])
                source = client._source_receipts["artifact-1"]
                self.assertIsNone(source.revision)
                def exchange(method, path, *, query, body, **kwargs):
                    if method == "GET":
                        self.assertEqual({"purpose": "diagnostic", "correlationId": "test"}, query)
                        self.assertIsNone(body)
                        doc = self._inspection()
                        if request.call_count == 3:
                            if mode == "changed":
                                doc["revision"] += 1
                            if mode == "denied":
                                return {"httpStatus": 403, "isSuccess": False, "reasonCodes": ["engine_http_error"]}
                        return doc
                    ack = self._verified_ack()
                    if mode == "digest":
                        ack.update(expectedSha256="a" * 64, actualSha256="a" * 64)
                    if mode == "late-retirement":
                        client._retire_artifact("artifact-1", client._binding_epoch)
                    if mode == "late-reset":
                        client.clear_local_session()
                    if mode == "negative":
                        ack.update(verified=False, reasonCode="media_artifact_integrity_mismatch")
                    return ack
                with mock.patch.object(client, "_request", side_effect=exchange) as request:
                    out = client.execute("verify", {**self._catalog_target(), "purpose": "diagnostic",
                                                    "correlationId": "test"})
                self.assertEqual(mode == "stable", out["isSuccess"])
                self.assertIsNone(client._active_read)
                self.assertIsNone(client._verified_graph_source)
                self.assertIsNone(source.revision)
                if mode in ("late-retirement", "late-reset"):
                    self.assertFalse(client._source_receipts)
                else:
                    self.assertIs(client._source_receipts["artifact-1"], source)
                if mode == "stable":
                    self.assertTrue(out["verified"])
                    self.assertEqual(["GET", "POST", "GET"], [call.args[0] for call in request.call_args_list])
                    controls = [call.kwargs["read_control"] for call in request.call_args_list]
                    self.assertIsNotNone(controls[0])
                    self.assertTrue(all(control is controls[0] for control in controls))
                elif mode == "negative":
                    self.assertIs(out["verified"], False)
                    self.assertEqual(["media_artifact_integrity_mismatch"], out["reasonCodes"])
                else:
                    self.assertNotIn("verified", out)
                    self.assertNotIn("artifactId", out)

    def test_retained_check_invalidates_graph_eligibility_even_on_transport_failure(self):
        for action in ("inspect", "verify"):
            for mode in ("changed", "denied", "lost"):
                with self.subTest(action=action, mode=mode):
                    client = DriveClient(self.client.config)
                    self.assertTrue(self._recover_source(client)["isSuccess"])
                    self.assertTrue(self._read_source(client, self._inspection())[0]["isSuccess"])
                    self.assertIsNotNone(client._verified_graph_source)
                    def reply(*args, **kwargs):
                        if mode == "lost":
                            raise DriveClientError("engine_unreachable")
                        if mode == "denied":
                            return {"httpStatus": 403, "isSuccess": False, "reasonCodes": ["engine_http_error"]}
                        return {**self._inspection(), "sizeBytes": 12}
                    with mock.patch.object(client, "_request", side_effect=reply):
                        try:
                            result = client.execute(action, {**self._catalog_target(), "purpose": "diagnostic"})
                            self.assertFalse(result["isSuccess"])
                        except DriveClientError as error:
                            self.assertEqual("lost", mode)
                            self.assertEqual("engine_unreachable", str(error))
                    self.assertIsNone(client._verified_graph_source)
                    self.assertIsNone(client._active_read)
                    self.assertTrue(self._read_source(client, self._inspection())[0]["isSuccess"])
                    self.assertIsNotNone(client._verified_graph_source)

    def test_retained_check_refuses_wrong_connection_and_pending_verification_without_dispatch(self):
        self.assertTrue(self._publish_source(self.client)["isSuccess"])
        with mock.patch.object(self.client, "_request") as request:
            for action in ("inspect", "verify"):
                with self.subTest(action=action), self.assertRaisesRegex(DriveClientError, "unknown_artifact_reference"):
                    self.client.execute(action, {"artifactId": "artifact-1", "connectionId": "conn-2",
                                                 "purpose": "diagnostic"})
            self.client._pending_receipts["pending"] = ("conn-1", "scope")
            result = self.client.execute("verify", {"artifactId": "pending", "purpose": "diagnostic"})
            self.assertEqual(["engine_verified_read_receipt_required"], result["reasonCodes"])
            request.assert_not_called()

    def test_inspect_projects_published_record_without_rounding_or_private_metadata(self):
        record = {**self._inspection(), "metadata": {"ignored": "must-not-project"}}
        with mock.patch.object(self.client, "_request", return_value=record):
            result = self.client.execute("inspect", {"artifactId": "artifact-1"})
        self.assertTrue(result["isSuccess"])
        self.assertEqual("9007199254740993", result.get("revision"))
        self.assertEqual(13, result["sizeBytes"])
        self.assertEqual(record["contentSha256"], result["contentSha256"])
        self.assertNotIn("must-not-project", json.dumps(result))

    def test_verified_read_binds_bytes_to_two_matching_inspections(self):
        for scenario in ("match", "corrupt", "short", "missing", "permission", "wrong-id", "tombstoned",
                         "changed", "digest-change", "after-denied", "bool-revision", "revision-overflow",
                         "bool-size", "oversized", "timeout", "lost-after-body", "optimistic"):
            with self.subTest(scenario=scenario):
                client = DriveClient(self.client.config)
                before, after = self._inspection(), self._inspection()
                body = b"fixture-bytes"
                if scenario == "corrupt":
                    body = b"fixture-other"
                elif scenario == "short":
                    body = body[:-1]
                elif scenario == "missing":
                    del before["revision"]
                elif scenario == "permission":
                    before = {"isSuccess": False, "httpStatus": 403, "reasonCodes": ["engine_http_error"]}
                elif scenario == "wrong-id":
                    before["artifactId"] = "other"
                elif scenario == "tombstoned":
                    before["state"] = "Tombstoned"
                elif scenario == "changed":
                    after["revision"] -= 1
                elif scenario == "digest-change":
                    after["contentSha256"] = "e" * 64
                elif scenario == "after-denied":
                    after = {"isSuccess": False, "httpStatus": 403, "reasonCodes": ["engine_http_error"]}
                elif scenario == "bool-revision":
                    before["revision"] = True
                elif scenario == "revision-overflow":
                    before["revision"] = 1 << 63
                elif scenario == "bool-size":
                    before["sizeBytes"] = True
                elif scenario == "oversized":
                    before["sizeBytes"] = module._MAX_VERIFIED_READ_BYTES + 1
                elif scenario == "optimistic":
                    before.update(isSuccess=True, contentSha256="invalid")

                inspections = iter((before, after))
                paths = []

                def transport(method, path, *, query, body=None, expect_binary=False, read_control=None):
                    paths.append(path)
                    self.assertEqual("GET", method)
                    self.assertEqual({"purpose": "test-read", "correlationId": "example"}, query)
                    self.assertIsNone(body)
                    if not expect_binary:
                        if scenario == "lost-after-body" and len(paths) == 3:
                            raise DriveClientError("engine_unreachable")
                        return next(inspections)
                    response = mock.Mock(status=200)
                    response.getheader.side_effect = lambda key, default=None: {
                        "Content-Length": str(len(data)), "Content-Type": "application/octet-stream",
                    }.get(key, default)
                    response.read.side_effect = TimeoutError if scenario == "timeout" else [data, b""]
                    return client._read_verified_response(mock.Mock(sock=None), response)

                data = body
                with mock.patch.object(client, "_request", side_effect=transport):
                    result = client.execute("verifiedRead", {"artifactId": "artifact-1", "purpose": "test-read",
                                                             "correlationId": "example"})
                metadata_path = "/engine/v1/media/artifacts/artifact-1"
                if scenario == "match":
                    self.assertTrue(result["isSuccess"])
                    self.assertEqual("9007199254740993", result.get("revision"))
                    self.assertEqual(before["contentSha256"], result["contentSha256"])
                    self.assertEqual(13, result["verifiedBytesRead"])
                    self.assertEqual([metadata_path, metadata_path + "/content", metadata_path], paths)
                else:
                    self.assertFalse(result["isSuccess"])
                    self.assertNotIn("verifiedBytesRead", result)
                    self.assertNotIn("contentSha256", result)
                    if scenario in ("missing", "permission", "wrong-id", "tombstoned", "bool-revision",
                                    "revision-overflow", "bool-size", "oversized", "optimistic"):
                        self.assertEqual([metadata_path], paths)
                self.assertNotIn("fixture-", json.dumps(result))

    def test_acquire_rejects_incomplete_or_contradictory_graph_settlement(self):
        for scenario in ("empty", "unrelated", "empty-watch", "failed-unknown", "failed-missing",
                         "failed-running", "failed-succeeded", "completed-failed", "mixed-failed-active",
                         "wrong-status-type"):
            with self.subTest(scenario=scenario):
                client = DriveClient(self.client.config, self.contracts.name)
                original = observation_cursor("scope", after_sequence=1)
                following = observation_cursor("scope", after_sequence=2)
                binding = {"scopeId": "scope", "invocationRef": "a" * 64, "connectionId": "conn-1",
                           "submitted": True, "statusTerminal": False, "cursor": original,
                           "requestBody": {"artifactId": "artifact-1", "maximumBytes": 4096}}
                client._graph_bindings["acquire"] = binding
                outer = "Failed" if scenario.startswith("failed-") else "Completed"
                projection = observation_projection("scope", state="succeeded")
                job = projection["jobs"][0]
                if scenario == "unrelated":
                    job["artifacts"] = [{"payloadSchemaId": "job.report.v1"}]
                elif scenario == "failed-missing":
                    del job["currentState"]
                elif scenario == "failed-unknown":
                    job["currentState"] = "unknown"
                elif scenario == "failed-running":
                    job.update(currentState="running", terminalDisposition="active")
                elif scenario == "completed-failed":
                    job.update(currentState="failed", terminalDisposition="failed")
                elif scenario == "wrong-status-type":
                    outer = True
                    job["artifacts"] = [{"payloadSchemaId": "external-media.retained-handle.v1",
                                         "artifactId": "artifact-1", "hashAlgorithm": "sha256",
                                         "contentHash": "d" * 64, "byteSize": 12}]
                elif scenario == "mixed-failed-active":
                    outer = "Failed"
                    job.update(currentState="failed", terminalDisposition="failed")
                    other = {"jobId": "job-2"}
                    projection["jobs"].append({"contractVersion": 1, "job": other,
                                               "rootJob": {"jobId": "job-1"}, "sequence": 1,
                                               "currentState": "running", "terminalDisposition": "active", "artifacts": []})
                    following["jobCursors"].append({"schemaVersion": 1, "job": other, "afterSequence": 1})
                response = {"contractVersion": 1, "httpStatus": 200, "invocationRef": "a" * 64}
                snapshot = {"contractVersion": 1, "projection": projection, "nextCursor": following}
                if scenario == "empty-watch":
                    response["watch"] = {**snapshot, "cursor": original, "changedJobs": [{"jobId": "job-1"}]}
                    action = "graphWatch"
                else:
                    response["status"] = {**snapshot, "status": outer}
                    action = "graphStatus"
                with mock.patch.object(client, "_request", return_value=response):
                    result = client.execute(action, {"graphKind": "acquire"})
                self.assertFalse(result["isSuccess"])
                self.assertFalse(binding["statusTerminal"])
                self.assertEqual(original, binding["cursor"])
                self.assertNotIn("retainedArtifact", result)
                self.assertNotIn("retainedArtifactId", binding)
                self.assertNotIn("graphNextCursor", result)
                self.assertFalse(client._artifact_ids.get("conn-1"))

    def test_binary_read_rejects_delayed_eof_and_unbounded_length_text(self):
        for scenario in ("late-eof", "long-length"):
            with self.subTest(scenario=scenario):
                response = mock.Mock(status=200)
                response.getheader.side_effect = lambda key, default=None: {
                    "Content-Type": "application/octet-stream",
                    "Content-Length": "1" if scenario == "late-eof" else "9" * 5000,
                }.get(key, default)
                now = [1.0]

                def read(length):
                    if response.read.call_count == 1:
                        return b"x"
                    now[0] += module._VERIFIED_READ_DEADLINE_SECONDS + 1
                    return b""

                response.read.side_effect = read
                with mock.patch.object(module.time, "monotonic", side_effect=lambda: now[0]):
                    try:
                        result = self.client._read_verified_response(mock.Mock(sock=None), response)
                    except ValueError:
                        self.fail("Invalid response length must be a bounded diagnostic failure")
                self.assertFalse(result["isSuccess"])
                self.assertNotIn("verifiedBytesRead", result)
                self.assertNotIn("contentSha256", result)
                if scenario == "long-length":
                    response.read.assert_not_called()
                else:
                    self.assertEqual(["engine_verified_read_timeout"], result["reasonCodes"])

    def test_acquire_projects_nested_publication_record_artifact(self):
        self.client._selection_refs["conn-1"] = {"selection-1"}
        response = {
            "httpStatus": 200,
            "isSuccess": True,
            "connectionId": "conn-1",
            "publication": {
                "record": {
                    "artifactId": {"value": "artifact-nested"},
                    "contentSha256": "a" * 64, "state": "Published", "tenantId": {"value": "tenant"},
                    "metadata": drive_provenance(),
                    "sizeBytes": 4096, "revision": 1,
                    "contentType": "application/dicom",
                },
                "contentDeduplicated": False,
                "reasonCode": "published",
            },
        }
        with mock.patch.object(self.client, "_request", return_value=response):
            result = self.client.execute("acquire", {
                "connectionId": "conn-1", "selectionRef": "selection-1", "artifactId": "artifact-nested",
                "maximumBytes": 4096, "publication": {
                    "fileName": "study.dcm", "role": "source", "kind": "SourceMedia",
                    "classification": "Restricted", "subjectIds": [], "allowedPurposes": ["diagnostic"],
                    "consentRequiredPurposes": [], "retentionPolicyId": "policy:test",
                    "retentionClass": "Tier1_Operational", "idempotencyKey": "attempt-nested",
                },
            })
        self.assertTrue(result["isSuccess"])
        self.assertEqual("artifact-nested", result["retainedArtifactId"])
        self.assertEqual("artifact-nested", self.client._artifact_ids["conn-1"].pop())

    def test_acquire_requires_asset_returned_by_browse_and_never_auto_acquires(self):
        with mock.patch.object(self.client, "_request", return_value={"isSuccess": True, "items": [{"selectionRef": "selection-1"}]}) as request:
            self.client.execute("browse", {"connectionId": "conn-1", "locationKind": "my_drive_root"})
            self.assertEqual(1, request.call_count)
            with self.assertRaisesRegex(DriveClientError, "unknown_asset_reference"):
                self.client.execute("acquire", {"connectionId": "conn-1", "assetId": "other"})
            self.assertEqual(1, request.call_count)
            request.return_value = {"isSuccess": True, "httpStatus": 200, "publication": {"record": {
                "tenantId": {"value": "tenant"}, "artifactId": {"value": "artifact-1"}, "state": "Published",
                "sizeBytes": 13, "revision": 1, "contentSha256": "a" * 64, "metadata": drive_provenance()}}}
            acquired = self.client.execute("acquire", {
                "connectionId": "conn-1", "selectionRef": "selection-1", "artifactId": "artifact-1",
                "maximumBytes": "1000", "publication": {
                    "fileName": "study.dcm", "role": "source", "kind": "SourceMedia",
                    "classification": "Restricted", "subjectIds": [], "allowedPurposes": ["diagnostic"],
                    "consentRequiredPurposes": [], "retentionPolicyId": "policy:test",
                    "retentionClass": "Tier1_Operational", "idempotencyKey": "attempt-1",
                }
            })
        self.assertEqual("/engine/v1/cloud/media:acquire-retained", request.call_args.args[1])
        self.assertEqual("selection-1", request.call_args.kwargs["body"]["selectionRef"])
        self.assertEqual({"value": "artifact-1"}, request.call_args.kwargs["body"]["artifactId"])
        self.assertEqual(1, request.call_args.kwargs["body"]["publication"]["kind"])
        self.assertNotIn("assetId", request.call_args.kwargs["body"])
        self.assertTrue(acquired["isSuccess"])

    def test_publication_kind_accepts_only_source_media_numeric_wire_value(self):
        valid = {
            "connectionId": "conn-1", "selectionRef": "selection-1", "artifactId": "artifact-kind",
            "maximumBytes": 1000, "publication": {
                "fileName": "study.dcm", "role": "source", "kind": "SourceMedia",
                "classification": "Restricted", "subjectIds": [], "allowedPurposes": ["diagnostic"],
                "consentRequiredPurposes": [], "retentionPolicyId": "policy:test",
                "retentionClass": "Tier1_Operational", "idempotencyKey": "attempt-kind",
            },
        }
        with mock.patch.object(self.client, "_request", return_value={"isSuccess": True}) as request:
            self.client._selection_refs["conn-1"] = {"selection-1"}
            self.client.execute("acquire", valid)
        self.assertEqual(1, request.call_args.kwargs["body"]["publication"]["kind"])

        for invalid_kind in ("DevelopedImage", 2, True):
            with self.subTest(invalid_kind=invalid_kind):
                invalid = {**valid, "publication": {**valid["publication"], "kind": invalid_kind}}
                with self.assertRaisesRegex(DriveClientError, "publication_metadata_invalid"):
                    self.client.execute("acquire", invalid)

    def test_revoke_and_artifact_routes_replace_only_bound_opaque_refs(self):
        self.client._artifact_ids = {"conn-1": {"artifact-1"}}
        with mock.patch.object(self.client, "_request", side_effect=[
            self._inspection(),
            {"isSuccess": True},
        ]) as request:
            inspected = self.client.execute("inspect", {"connectionId": "conn-1", "retainedArtifactId": "artifact-1"})
            result = self.client.execute("revoke", {"connectionId": "conn-1"})
        self.assertTrue(inspected["isSuccess"])
        self.assertTrue(result["isSuccess"])
        self.assertEqual("/engine/v1/media/artifacts/artifact-1", request.call_args_list[0].args[1])
        self.assertEqual("/engine/v1/cloud/connections/conn-1/revoke", request.call_args_list[1].args[1])
        self.assertIsNone(request.call_args_list[1].kwargs["body"])

        self.client._connection_ids = {"other-account-connection"}
        with self.assertRaisesRegex(DriveClientError, "unknown_connection_reference"):
            self.client.execute("revoke", {"connectionId": "conn-1"})

    def test_successful_revoke_invalidates_all_local_connection_and_graph_refs(self):
        self.client._collection_ids = {"conn-1": {"folder-1"}}
        self.client._asset_ids = {"conn-1": {"asset-1"}}
        self.client._selection_refs = {"conn-1": {"selection-1"}}
        self.client._artifact_ids = {"conn-1": {"artifact-1"}}
        self.client._graph_bindings = {
            "browse": {"connectionId": "conn-1", "scopeId": "scope-1"},
            "acquire": {"connectionId": "conn-1", "scopeId": "scope-2"},
        }
        with mock.patch.object(self.client, "_request", return_value={"isSuccess": True}):
            result = self.client.execute("revoke", {"connectionId": "conn-1"})
        self.assertTrue(result["isSuccess"])
        self.assertEqual(set(), self.client._connection_ids)
        self.assertEqual({}, self.client._collection_ids)
        self.assertEqual({}, self.client._asset_ids)
        self.assertEqual({}, self.client._selection_refs)
        self.assertEqual({}, self.client._artifact_ids)
        self.assertEqual({}, self.client._graph_bindings)
        with self.assertRaisesRegex(DriveClientError, "unknown_connection_reference"):
            self.client.execute("browse", {"connectionId": "conn-1", "locationKind": "my_drive_root"})

    def test_failed_revoke_preserves_local_connection_and_graph_refs(self):
        self.client._collection_ids = {"conn-1": {"folder-1"}}
        self.client._asset_ids = {"conn-1": {"asset-1"}}
        self.client._selection_refs = {"conn-1": {"selection-1"}}
        self.client._artifact_ids = {"conn-1": {"artifact-1"}}
        self.client._graph_bindings = {"browse": {"connectionId": "conn-1", "scopeId": "scope-1"}}
        with mock.patch.object(self.client, "_request", return_value={
            "isSuccess": False, "reasonCodes": ["revoke_failed"],
        }):
            result = self.client.execute("revoke", {"connectionId": "conn-1"})
        self.assertFalse(result["isSuccess"])
        self.assertEqual({"conn-1"}, self.client._connection_ids)
        self.assertEqual({"conn-1": {"folder-1"}}, self.client._collection_ids)
        self.assertEqual({"conn-1": {"asset-1"}}, self.client._asset_ids)
        self.assertEqual({"conn-1": {"selection-1"}}, self.client._selection_refs)
        self.assertEqual({"conn-1": {"artifact-1"}}, self.client._artifact_ids)
        self.assertEqual({"browse": {"connectionId": "conn-1", "scopeId": "scope-1"}}, self.client._graph_bindings)

    def test_artifact_inspect_uses_query_context_and_no_json_body(self):
        self.client._artifact_ids = {"conn-1": {"artifact-1"}}
        with mock.patch.object(self.client, "_request", return_value=self._inspection()) as request:
            result = self.client.execute("inspect", {
                "connectionId": "conn-1",
                "retainedArtifactId": "artifact-1",
                "purpose": "vault-diagnostics",
                "sessionId": "session-1",
                "correlationId": "correlation-1",
                "traceparent": "00-abc-def-01",
            })
        self.assertTrue(result["isSuccess"])
        self.assertEqual(
            {"purpose": "vault-diagnostics", "sessionId": "session-1", "correlationId": "correlation-1", "traceparent": "00-abc-def-01"},
            request.call_args.kwargs["query"],
        )
        self.assertIsNone(request.call_args.kwargs["body"])
        self.assertEqual("/engine/v1/media/artifacts/artifact-1", request.call_args.args[1])

    def test_artifact_post_routes_send_only_caller_metadata_and_bind_id_in_path(self):
        self.client._artifact_ids = {"conn-1": {"artifact-1"}}
        with mock.patch.object(self.client, "_request", return_value={"isSuccess": True}) as request:
            self.client.execute("verify", {
                "connectionId": "conn-1", "artifactId": "artifact-1", "purpose": "diagnostic"
            })
        self.assertEqual("/engine/v1/media/artifacts/artifact-1:verify", request.call_args.args[1])
        self.assertEqual({"purpose": "diagnostic"}, request.call_args.kwargs["body"])

    def test_materialize_requires_engine_acknowledgement_and_never_promotes_a_typed_id(self):
        client = self._catalog_client()
        payload = {"artifactId": "artifact-1", "purpose": "diagnostic", "relativeOutputPath": "output/synthetic.iso"}
        reply = {"httpStatus": 200, "artifactId": "artifact-1", "sha256": "A" * 64,
                 "sizeBytes": (1 << 63) - 1, "reasonCode": "media_artifact_integrity_verified"}
        with mock.patch.object(client, "_request", return_value=reply):
            result = client.execute("materialize", payload)
        self.assertTrue(result["isSuccess"])
        self.assertEqual(str((1 << 63) - 1), result["sizeBytes"])
        self.assertEqual("a" * 64, result["contentSha256"])
        self.assertFalse(result["openVerified"])
        self.assertFalse(client._artifact_ids or client._source_receipts or client._verified_graph_source)

    def test_materialize_rejects_ambiguous_success_and_private_fields(self):
        client = self._catalog_client()
        payload = {"artifactId": "artifact-1", "purpose": "diagnostic", "relativeOutputPath": "output/synthetic.iso"}
        reply = {"httpStatus": 200, "artifactId": "artifact-1", "sha256": "a" * 64,
                 "sizeBytes": 13, "reasonCode": "media_artifact_integrity_verified"}
        bad = [{"isSuccess": True}, {"httpStatus": 200, "isSuccess": True, "artifactId": "artifact-2"}]
        bad.extend({**reply, **fields} for fields in (
            {"artifactId": "artifact-2"}, {"artifactId": {"value": "artifact-1"}},
            {"httpStatus": 202}, {"httpStatus": 200.0}, {"httpStatus": 403, "isSuccess": True},
            {"isSuccess": False}, {"reasonCode": "media_artifact_integrity_mismatch"},
            {"sha256": "x" * 64}, {"sha256": None}, {"sizeBytes": False}, {"sizeBytes": -1},
            {"sizeBytes": 13.0}, {"sizeBytes": 1 << 63}, {"relativeOutputPath": "private"},
            {"retainedArtifactId": "artifact-2", "isSuccess": True}, {"items": [{"name": "private"}]},
        ))
        for index, response in enumerate(bad):
            with self.subTest(case=index), mock.patch.object(client, "_request", return_value=response):
                result = client.execute("materialize", payload)
                self.assertFalse(result["isSuccess"])
                self.assertEqual(["engine_response_invalid"], result["reasonCodes"])
                self.assertFalse(set(result) - {"action", "isSuccess", "reasonCodes", "httpStatus"})

    def test_materialize_pending_graph_cannot_dispatch_by_either_reference(self):
        client = self._catalog_client()
        client._connection_ids = {"conn-1"}
        client._artifact_ids = {"conn-1": {"artifact-1"}}
        client._pending_receipts["artifact-1"] = ("conn-1", "a" * 64)
        for key in ("artifactId", "retainedArtifactId"):
            with self.subTest(key=key), mock.patch.object(client, "_request") as request:
                result = client.execute("materialize", {key: "artifact-1", "connectionId": "conn-1",
                    "purpose": "diagnostic", "relativeOutputPath": "output/synthetic.iso"})
                request.assert_not_called()
                self.assertFalse(result["isSuccess"])
                self.assertEqual(["engine_verified_read_receipt_required"], result["reasonCodes"])

    def test_materialize_refuses_conflicting_targets_before_sending(self):
        client = self._catalog_client()
        client._connection_ids = {"conn-1", "conn-2"}
        client._bind_source("artifact-1", module._SourceReceipt("conn-1", "a" * 64, 13, 5))
        for target, reason in (
            ({**self._catalog_target(), "artifactId": "artifact-2"}, "artifact_id_invalid"),
            ({"connectionId": "conn-2", "artifactId": "artifact-1"}, "unknown_artifact_reference"),
        ):
            with self.subTest(reason=reason), mock.patch.object(client, "_request") as request:
                with self.assertRaisesRegex(DriveClientError, reason):
                    client.execute("materialize", {**target, "purpose": "diagnostic", "relativeOutputPath": "test.iso"})
                request.assert_not_called()

    def test_materialize_graph_pin_survives_and_rejects_length_and_late_replies(self):
        for mode in ("match", "length", "refresh", "retired"):
            client = self._catalog_client()
            client._connection_ids = {"conn-1"}
            source = module._SourceReceipt("conn-1", "a" * 64, 13, 5)
            client._bind_source("artifact-1", source)
            client._verified_graph_source = source
            def reply(*args, **kwargs):
                if mode == "refresh":
                    client._clear_connection_bindings()
                    client._connection_ids = {"conn-1"}
                elif mode == "retired":
                    client._retire_artifact("artifact-1", client._binding_epoch)
                return {"httpStatus": 200, "artifactId": "artifact-1", "sha256": "a" * 64,
                        "sizeBytes": 14 if mode == "length" else 13, "reasonCode": "media_artifact_integrity_verified"}
            with self.subTest(mode=mode), mock.patch.object(client, "_request", side_effect=reply):
                result = client.execute("materialize", {**self._catalog_target(), "purpose": "diagnostic",
                                                       "relativeOutputPath": "output/synthetic.iso"})
                self.assertIs(result["isSuccess"], mode == "match")
                if mode == "match":
                    self.assertIs(source, client._verified_graph_source)
                else:
                    self.assertTrue(result["reasonCodes"])
                    self.assertNotIn("artifactId", result)
                    self.assertIsNone(client._verified_graph_source)
                if mode in ("refresh", "retired"):
                    self.assertFalse(client._source_receipts)

    def test_verify_projects_published_consumer_result_instead_of_optimistic_success(self):
        self.client._artifact_ids = {"conn-1": {"artifact-1"}}
        response = {
            "httpStatus": 200,
            "artifactId": "artifact-1",
            "exists": True,
            "verified": True,
            "reasonCode": "media_artifact_integrity_verified",
            "expectedSha256": "A" * 64,
            "actualSha256": "a" * 64,
        }
        with mock.patch.object(self.client, "_request", return_value=response):
            result = self.client.execute("verify", {
                "connectionId": "conn-1", "retainedArtifactId": "artifact-1", "purpose": "diagnostic",
            })
        self.assertTrue(result["isSuccess"])
        self.assertTrue(result["exists"])
        self.assertTrue(result["verified"])
        self.assertEqual("media_artifact_integrity_verified", result["reasonCode"])
        self.assertEqual("artifact-1", result["artifactId"])
        self.assertEqual("a" * 64, result["expectedSha256"])
        self.assertEqual("a" * 64, result["actualSha256"])

    def test_verify_rejects_a_response_for_a_different_requested_artifact(self):
        self.client._artifact_ids = {"conn-1": {"artifact-1"}}
        with mock.patch.object(self.client, "_request", return_value={
            "httpStatus": 200,
            "artifactId": "artifact-2",
            "exists": True,
            "verified": True,
            "reasonCode": "media_artifact_integrity_verified",
        }):
            result = self.client.execute("verify", {
                "connectionId": "conn-1", "retainedArtifactId": "artifact-1", "purpose": "diagnostic",
            })
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["engine_response_invalid"], result["reasonCodes"])
        self.assertNotIn("artifactId", result)

    def test_verify_rejects_an_unknown_consumer_reason_code(self):
        self.client._artifact_ids = {"conn-1": {"artifact-1"}}
        with mock.patch.object(self.client, "_request", return_value={
            "httpStatus": 200,
            "artifactId": "artifact-1",
            "exists": True,
            "verified": True,
            "reasonCode": "provider-injected-private-detail",
        }):
            result = self.client.execute("verify", {
                "connectionId": "conn-1", "retainedArtifactId": "artifact-1", "purpose": "diagnostic",
            })
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["engine_response_invalid"], result["reasonCodes"])
        self.assertNotIn("reasonCode", result)

    def test_verify_projects_failed_consumer_result_and_never_assumes_http_200_success(self):
        self.client._artifact_ids = {"conn-1": {"artifact-1"}}
        response = {
            "httpStatus": 200,
            "artifactId": "artifact-1",
            "exists": True,
            "verified": False,
            "reasonCode": "media_artifact_integrity_mismatch",
        }
        with mock.patch.object(self.client, "_request", return_value=response):
            result = self.client.execute("verify", {
                "connectionId": "conn-1", "retainedArtifactId": "artifact-1", "purpose": "diagnostic",
            })
        self.assertFalse(result["isSuccess"])
        self.assertTrue(result["exists"])
        self.assertFalse(result["verified"])
        self.assertEqual(["media_artifact_integrity_mismatch"], result["reasonCodes"])

    def test_verify_rejects_inconsistent_success_and_integrity_reason(self):
        self.client._artifact_ids = {"conn-1": {"artifact-1"}}
        with mock.patch.object(self.client, "_request", return_value={
            "httpStatus": 200,
            "artifactId": "artifact-1",
            "exists": True,
            "verified": True,
            "reasonCode": "media_artifact_integrity_mismatch",
        }):
            result = self.client.execute("verify", {
                "connectionId": "conn-1", "retainedArtifactId": "artifact-1", "purpose": "diagnostic",
            })
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["engine_response_invalid"], result["reasonCodes"])
        self.assertNotIn("reasonCode", result)

    def test_verify_rejects_artifact_id_only_success_shape(self):
        self.client._artifact_ids = {"conn-1": {"artifact-1"}}
        with mock.patch.object(self.client, "_request", return_value={
            "httpStatus": 200, "artifactId": "artifact-1",
        }):
            result = self.client.execute("verify", {
                "connectionId": "conn-1", "retainedArtifactId": "artifact-1", "purpose": "diagnostic",
            })
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["engine_response_invalid"], result["reasonCodes"])

    def test_graph_prepare_replaces_only_a_reconciled_terminal_ticket(self):
        self.client._remember_collections({"collections": [
            {"collectionId": "folder-new", "kind": "folder"}]}, "conn-1", browse=True)
        first_invocation = "a" * 64
        second_invocation = "b" * 64
        first_prepare = {
            "httpStatus": 200, "invocationRef": first_invocation, "scopeId": "scope-old",
            "rootJobId": "job-1", "graphHash": "a" * 64, "expiresUtc": "2026-11-19T20:00:00Z",
        }
        first_submit = {
            "isSuccess": True, "invocationRef": first_invocation, "scopeId": "scope-old",
            "rootJobId": "job-1", "graphHash": "a" * 64, "status": "Running",
        }
        first_terminal = {
            "contractVersion": 1, "httpStatus": 200, "isSuccess": True, "invocationRef": first_invocation,
            "status": {
                "contractVersion": 1, "status": "Failed",
                "projection": observation_projection("scope-old", state="failed"),
                "nextCursor": observation_cursor("scope-old"),
            },
        }
        second_prepare = {
            "httpStatus": 200, "invocationRef": second_invocation, "scopeId": "scope-new",
            "rootJobId": "job-new", "graphHash": "d" * 64, "expiresUtc": "2026-11-19T20:05:00Z",
        }
        with mock.patch.object(
            self.client, "_request", side_effect=[first_prepare, first_submit, first_terminal, second_prepare]
        ):
            self.client.execute("graphPrepareBrowse", {"connectionId": "conn-1", "locationKind": "my_drive_root"})
            self.client.execute("graphSubmitBrowse", {"graphKind": "browse"})
            failed = self.client.execute("graphStatus", {"graphKind": "browse"})
            fresh = self.client.execute("graphPrepareBrowse", {
                "connectionId": "conn-1", "locationKind": "folder", "locationRef": "folder-new",
            })
        self.assertFalse(failed["isSuccess"])
        self.assertTrue(fresh["isSuccess"])
        self.assertEqual(second_invocation, self.client._graph_bindings["browse"]["invocationRef"])
        self.assertEqual("scope-new", self.client._graph_bindings["browse"]["scopeId"])
        self.assertFalse(self.client._graph_bindings["browse"]["submitted"])

    def test_graph_prepare_rejects_a_second_prepare_before_reconciliation(self):
        prepare = {
            "httpStatus": 200, "invocationRef": "a" * 64, "scopeId": "scope-prepared",
            "rootJobId": "job-prepared", "graphHash": "b" * 64,
            "expiresUtc": "2026-11-19T20:00:00Z",
        }
        with mock.patch.object(self.client, "_request", return_value=prepare) as request:
            first = self.client.execute("graphPrepareBrowse", {
                "connectionId": "conn-1", "locationKind": "my_drive_root",
            })
            with self.assertRaisesRegex(DriveClientError, "graph_reconciliation_required"):
                self.client.execute("graphPrepareBrowse", {
                    "connectionId": "conn-1", "locationKind": "shared_with_me",
                })
        self.assertTrue(first["isSuccess"])
        self.assertEqual(1, request.call_count)

    def test_cleanup_retires_only_the_named_source_after_a_bound_terminal_reply(self):
        for action, state in (("release", "Tombstoned"), ("delete", "Deleted"),
                              ("release", 2), ("delete", 3)):
            for explicit in (False, True):
                with self.subTest(action=action, state=state, explicit=explicit):
                    c = DriveClient(self.client.config)
                    self.assertTrue(self._publish_source(c)["isSuccess"])
                    other = module._SourceReceipt("conn-2", "b" * 64, 10)
                    self.assertTrue(c._bind_source("artifact-2", other))
                    c._graph_bindings["acquire"] = {"requestBody": {"artifactId": {"value": "artifact-2"}}}
                    payload = {"artifactId": "artifact-1"} if explicit else self._catalog_target()
                    response = {**self._inspection(), "state": state, "revision": 9007199254740994}
                    with mock.patch.object(c, "_request", return_value=response) as transport:
                        result = c.execute(action, {**payload, "purpose": "cleanup", "idempotencyKey": "cleanup-1"})
                        self.assertTrue(result["isSuccess"])
                        with self.assertRaisesRegex(DriveClientError, "unknown_artifact_reference"):
                            c.execute("verifiedRead", self._catalog_target())
                        transport.assert_called_once()
                    self.assertNotIn("artifact-1", c._source_receipts)
                    self.assertIs(other, c._source_receipts["artifact-2"])
                    self.assertIn("artifact-2", c._artifact_ids["conn-2"])
                    self.assertIn("acquire", c._graph_bindings)

    def test_cleanup_rejects_unconfirmed_or_wrong_artifact_replies_without_losing_the_binding(self):
        c = DriveClient(self.client.config)
        self.assertTrue(self._publish_source(c)["isSuccess"])
        initial = c._source_receipts["artifact-1"]
        for change in ({"state": "Published"}, {"state": "Tombstoned"}, {"state": True},
                       {"artifactId": "artifact-2"}, {"httpStatus": 409}, {"httpStatus": 202},
                       {"isSuccess": False}, {"revision": 0}, {"contentSha256": "invalid"}):
            with self.subTest(change=change):
                reply = {**self._inspection(), "state": "Deleted", "isSuccess": True, **change}
                with mock.patch.object(c, "_request", return_value=reply):
                    result = c.execute("delete", {**self._catalog_target(), "purpose": "cleanup",
                                                  "idempotencyKey": "cleanup-2"})
                self.assertFalse(result["isSuccess"])
                self.assertIs(initial, c._source_receipts["artifact-1"])
                self.assertIn("artifact-1", c._artifact_ids["conn-1"])

    def test_cleanup_retires_pending_acquisition_without_retiring_unrelated_graph(self):
        c = DriveClient(self.client.config)
        c._connection_ids = {"conn-1"}
        c._artifact_ids["conn-1"] = {"artifact-1"}
        c._pending_receipts["artifact-1"] = ("conn-1", "attempt")
        c._graph_bindings.update({"acquire": {"retainedArtifactId": "artifact-1"}, "browse": {}})
        with mock.patch.object(c, "_request", return_value={**self._inspection(), "state": "Deleted"}):
            result = c.execute("delete", {**self._catalog_target(), "purpose": "cleanup",
                                          "idempotencyKey": "cleanup-3"})
        self.assertTrue(result["isSuccess"])
        self.assertNotIn("artifact-1", c._pending_receipts)
        self.assertNotIn("artifact-1", c._artifact_ids["conn-1"])
        self.assertEqual({"browse": {}}, c._graph_bindings)

    def test_cleanup_cannot_retire_a_rebound_account_on_a_late_response(self):
        c = DriveClient(self.client.config)
        self.assertTrue(self._publish_source(c)["isSuccess"])
        rebound = module._SourceReceipt("conn-2", "c" * 64, 4)

        def change_account(*args, **kwargs):
            c._clear_collection_bindings()
            self.assertTrue(c._bind_source("artifact-1", rebound))
            return {**self._inspection(), "state": "Deleted", "isSuccess": True}

        with mock.patch.object(c, "_request", side_effect=change_account):
            result = c.execute("delete", {**self._catalog_target(), "purpose": "cleanup",
                                          "idempotencyKey": "cleanup-4"})
        self.assertFalse(result["isSuccess"])
        self.assertIs(rebound, c._source_receipts["artifact-1"])
        self.assertIn("artifact-1", c._artifact_ids["conn-2"])

    def _cleanup(self, client, action, reply, target=None):
        payload = {**(target or self._catalog_target()), "purpose": "cleanup", "idempotencyKey": "cleanup-5"}
        with mock.patch.object(client, "_request", return_value=reply) as send:
            result = client.execute(action, payload)
            send.assert_called_once()
        return result

    def test_cleanup_checks_content_and_newer_integer_revision_before_retirement(self):
        for action, state in (("release", 2), ("delete", "Deleted")):
            for change in ({"contentSha256": "c" * 64}, {"sizeBytes": 12},
                           {"revision": 9007199254740993}, {"revision": 9007199254740992}):
                with self.subTest(action=action, change=change):
                    c = DriveClient(self.client.config)
                    self.assertTrue(self._publish_source(c)["isSuccess"])
                    source = c._source_receipts["artifact-1"]
                    reply = {**self._inspection(), "state": state, "revision": 9007199254740994, **change}
                    target = {"artifactId": "artifact-1"} if action == "delete" else self._catalog_target()
                    result = self._cleanup(c, action, reply, target)
                    self.assertFalse(result["isSuccess"])
                    self.assertEqual(["engine_verified_read_source_changed"], result["reasonCodes"])
                    self.assertNotIn(reply["contentSha256"], str(result))
                    self.assertIs(source, c._source_receipts["artifact-1"])
                    self.assertIn("artifact-1", c._artifact_ids["conn-1"])

    def test_cleanup_checks_graph_content_without_inventing_a_revision(self):
        c = DriveClient(self.client.config)
        c._connection_ids = {"conn-1"}
        response = {**self._inspection(), "state": "Tombstoned"}
        source = module._SourceReceipt("conn-1", response["contentSha256"], 13)
        self.assertTrue(c._bind_source("artifact-1", source))
        c._verified_graph_source = source
        ticket = {"retainedArtifactId": "artifact-1", "connectionId": "conn-1"}
        c._graph_bindings["acquire"] = ticket
        for change in ({"sizeBytes": 0}, {"contentSha256": "e" * 64}):
            self.assertFalse(self._cleanup(c, "release", {**response, **change})["isSuccess"])
            self.assertIs(source, c._source_receipts["artifact-1"])
            self.assertIs(ticket, c._graph_bindings["acquire"])
            self.assertIsNone(c._verified_graph_source)
        response["contentSha256"] = source.digest.upper()
        self.assertTrue(self._cleanup(c, "release", response)["isSuccess"])
        self.assertNotIn("acquire", c._graph_bindings)

    def test_cleanup_explicit_id_cannot_override_known_account(self):
        for kind in ("published", "pending", "prepared"):
            with self.subTest(kind=kind):
                c = DriveClient(self.client.config)
                c._connection_ids = {"conn-1", "conn-2"}
                if kind == "published":
                    self.assertTrue(self._publish_source(c)["isSuccess"])
                elif kind == "pending":
                    c._pending_receipts["artifact-1"] = ("conn-1", "attempt")
                else:
                    c._graph_bindings["acquire"] = {
                        "connectionId": "conn-1", "requestBody": {"artifactId": {"value": "artifact-1"}}}
                with mock.patch.object(c, "_request", return_value={}) as send:
                    with self.assertRaisesRegex(DriveClientError, "unknown_artifact_reference"):
                        c.execute("delete", {"artifactId": "artifact-1", "connectionId": "conn-2",
                                             "purpose": "cleanup", "idempotencyKey": "cleanup-6"})
                    send.assert_not_called()

    def test_cleanup_reset_during_route_resolution_prevents_dispatch(self):
        c = DriveClient(self.client.config)
        self.assertTrue(self._publish_source(c)["isSuccess"])
        resolve = c._path

        def reset(*args, **kwargs):
            c._clear_collection_bindings()
            return resolve(*args, **kwargs)

        with mock.patch.object(c, "_path", side_effect=reset), mock.patch.object(c, "_request", return_value={}) as send:
            result = c.execute("release", {**self._catalog_target(), "purpose": "cleanup",
                                           "idempotencyKey": "cleanup-7"})
            self.assertFalse(result["isSuccess"])
            send.assert_not_called()

    def test_cleanup_late_reply_preserves_replacement_within_same_owner_view(self):
        for kind in ("published", "pending", "prepared"):
            with self.subTest(kind=kind):
                c = DriveClient(self.client.config)
                self.assertTrue(self._publish_source(c)["isSuccess"])
                ticket = {"connectionId": "conn-1", "requestBody": {"artifactId": "artifact-1"}}
                c._graph_bindings["acquire"] = ticket
                replacement = module._SourceReceipt("conn-1", self._inspection()["contentSha256"], 13)

                def replace_binding(*args, **kwargs):
                    if kind == "published":
                        c._source_receipts["artifact-1"] = replacement
                    elif kind == "pending":
                        c._pending_receipts["artifact-1"] = ("conn-1", "later")
                    else:
                        c._graph_bindings["acquire"] = dict(ticket)
                    return {**self._inspection(), "state": 3, "revision": 9007199254740994}

                with mock.patch.object(c, "_request", side_effect=replace_binding):
                    result = c.execute("delete", {**self._catalog_target(), "purpose": "cleanup",
                                                  "idempotencyKey": "cleanup-8"})
                self.assertFalse(result["isSuccess"])
                self.assertIn("artifact-1", c._artifact_ids["conn-1"])
                self.assertIn("acquire", c._graph_bindings)
                if kind == "published":
                    self.assertIs(replacement, c._source_receipts["artifact-1"])
                if kind == "pending":
                    self.assertEqual(("conn-1", "later"), c._pending_receipts["artifact-1"])

    def test_cleanup_tombstone_pins_followup_delete_without_granting_read_access(self):
        c = DriveClient(self.client.config)
        self.assertTrue(self._publish_source(c)["isSuccess"])
        tombstone = {**self._inspection(), "state": 2, "revision": 9007199254740994}
        explicit = {"artifactId": "artifact-1"}
        self.assertTrue(self._cleanup(c, "release", tombstone)["isSuccess"])
        self.assertTrue(self._cleanup(c, "release", tombstone, explicit)["isSuccess"])
        self.assertNotIn("artifact-1", c._source_receipts)
        self.assertNotIn("artifact-1", c._artifact_ids["conn-1"])
        deleted = {**tombstone, "state": 3, "revision": 9007199254740995}
        for change in ({"contentSha256": "d" * 64}, {"sizeBytes": 1}, {"revision": tombstone["revision"]}):
            self.assertFalse(self._cleanup(c, "delete", {**deleted, **change}, explicit)["isSuccess"])
        self.assertTrue(self._cleanup(c, "delete", deleted, explicit)["isSuccess"])

    def test_cleanup_cannot_be_undone_by_replayed_graph_or_acquisition(self):
        for action, state in (("release", 2), ("delete", 3)):
            with self.subTest(action=action):
                c = DriveClient(self.client.config)
                self.assertTrue(self._publish_source(c)["isSuccess"])
                terminal = {**self._inspection(), "state": state, "revision": 9007199254740994}
                self.assertTrue(self._cleanup(c, action, terminal)["isSuccess"])
                self.assertFalse(self._recover_source(c)["isSuccess"])
                self.assertNotIn("artifact-1", c._source_receipts)
                self.assertNotIn("artifact-1", c._artifact_ids["conn-1"])
                with mock.patch.object(c, "_request") as send:
                    with self.assertRaisesRegex(DriveClientError, "unknown_artifact_reference"):
                        c.execute("acquire", self._acquisition())
                    with self.assertRaisesRegex(DriveClientError, "unknown_artifact_reference"):
                        c.execute("verifiedRead", {"artifactId": "artifact-1"})
                    send.assert_not_called()

    def test_cleanup_deleted_record_refuses_rollback_or_different_replay(self):
        c = DriveClient(self.client.config)
        self.assertTrue(self._publish_source(c)["isSuccess"])
        terminal = {**self._inspection(), "state": 3, "revision": 9007199254740995}
        self.assertTrue(self._cleanup(c, "delete", terminal)["isSuccess"])
        explicit = {"artifactId": "artifact-1", "connectionId": "conn-1"}
        self.assertTrue(self._cleanup(c, "delete", terminal, explicit)["isSuccess"])
        self.assertFalse(self._cleanup(c, "delete", {**terminal, "sizeBytes": 12}, explicit)["isSuccess"])
        with mock.patch.object(c, "_request") as send:
            result = c.execute("release", {**explicit, "purpose": "cleanup", "idempotencyKey": "cleanup-9"})
            self.assertFalse(result["isSuccess"])
            send.assert_not_called()

    def test_cleanup_invalidates_inflight_explicit_checks_even_without_a_source_receipt(self):
        for action in ("inspect", "verify", "verifiedRead", "materialize"):
            with self.subTest(action=action):
                c = DriveClient(self.client.config)
                record = self._inspection()
                target = {"artifactId": "artifact-1"}
                def exchange(*args, **kwargs):
                    if action == "verifiedRead" and request.call_count == 1:
                        return record
                    if action == "verifiedRead" and request.call_count == 2:
                        return {"isSuccess": True, "contentSha256": record["contentSha256"], "verifiedBytesRead": 13}
                    self.assertTrue(self._cleanup(c, "delete", {**record, "state": 3}, target)["isSuccess"])
                    if action == "materialize":
                        return {"httpStatus": 200, **target, "sha256": record["contentSha256"], "sizeBytes": 13,
                                "reasonCode": "media_artifact_integrity_verified"}
                    return self._verified_ack() if action == "verify" else record

                with mock.patch.object(c, "_request", side_effect=exchange) as request:
                    result = c.execute(action, {**target, "purpose": "test", "relativeOutputPath": "synthetic.iso"})
                self.assertFalse(result["isSuccess"])
                self.assertEqual(["engine_verified_read_source_changed"], result["reasonCodes"])
                self.assertIsNone(c._active_read)

    def test_cleanup_barrier_discards_inflight_checks_even_if_the_reply_is_lost(self):
        record = self._inspection()
        for action in ("inspect", "verify", "verifiedRead", "materialize"):
            for mutation in ("release", "delete"):
                for retained in (True, False):
                    with self.subTest(action=action, mutation=mutation, retained=retained):
                        c = DriveClient(self.client.config)
                        if retained:
                            self.assertTrue(self._recover_source(c)["isSuccess"])
                        target = self._catalog_target() if retained else {"artifactId": "artifact-1"}
                        replies = [record]
                        if action == "verifiedRead":
                            replies += [{"isSuccess": True, "verifiedBytesRead": 13,
                                         "contentSha256": record["contentSha256"]}, record]
                        elif action == "verify":
                            replies = [record, self._verified_ack(), record] if retained else [self._verified_ack()]
                        elif action == "materialize":
                            replies = [{"httpStatus": 200, "artifactId": "artifact-1", "sizeBytes": 13,
                                        "sha256": record["contentSha256"],
                                        "reasonCode": "media_artifact_integrity_verified"}]

                        def exchange(*args, **kwargs):
                            response = replies.pop(0)
                            if not replies:
                                with mock.patch.object(c, "_request", side_effect=DriveClientError("engine_unreachable")):
                                    with self.assertRaisesRegex(DriveClientError, "engine_unreachable"):
                                        c.execute(mutation, {**target, "purpose": "test", "idempotencyKey": "cleanup-1"})
                            return response

                        with mock.patch.object(c, "_request", side_effect=exchange):
                            result = c.execute(action, {**target, "purpose": "test", "relativeOutputPath": "fixture.iso"})
                        self.assertFalse(replies)
                        self.assertFalse(result["isSuccess"])
                        self.assertEqual(["engine_verified_read_source_changed"], result["reasonCodes"])
                        self.assertIsNone(c._verified_graph_source)
                        self.assertIsNone(c._active_read)
                        self.assertNotIn("artifact-1", c._retired)
                        # A fresh check can reconcile the original identity.
                        self.assertTrue(self._read_source(c, record, alias=not retained)[0]["isSuccess"])

    def test_cleanup_barrier_refuses_new_checks_until_all_matching_requests_finish(self):
        c = DriveClient(self.client.config)
        self.assertTrue(self._publish_source(c)["isSuccess"])
        record = self._inspection()
        cleanup = {**self._catalog_target(), "purpose": "test", "idempotencyKey": "cleanup-2"}

        def while_pending(*args, **kwargs):
            for action in ("inspect", "verify", "verifiedRead", "materialize"):
                for target in (self._catalog_target(), {"artifactId": "artifact-1"}):
                    with self.subTest(action=action, target=target), mock.patch.object(c, "_request") as send:
                        result = c.execute(action, {**target, "purpose": "test", "relativeOutputPath": "fixture.iso"})
                        send.assert_not_called()
                        self.assertEqual(["engine_verified_read_source_changed"], result["reasonCodes"])
                        self.assertIsNone(c._active_read)
            with mock.patch.object(c, "_request", return_value={**record, "artifactId": "other"}):
                self.assertTrue(c.execute("inspect", {"artifactId": "other"})["isSuccess"])
            return {**record, "state": 2, "sizeBytes": 12, "revision": record["revision"] + 1}

        def first(*args, **kwargs):
            with mock.patch.object(c, "_request", side_effect=while_pending):
                self.assertFalse(c.execute("delete", {**cleanup, "idempotencyKey": "cleanup-3"})["isSuccess"])
            return while_pending()

        with mock.patch.object(c, "_request", side_effect=first):
            self.assertFalse(c.execute("release", cleanup)["isSuccess"])
        self.assertTrue(self._read_source(c, record)[0]["isSuccess"])

    def test_cleanup_barrier_checks_graph_identity_after_the_last_byte_observation(self):
        for change in ("wrong-confirmation", "replacement", "other"):
            c = DriveClient(self.client.config)
            self.assertTrue(self._recover_source(c)["isSuccess"])
            read = c._read_bound_artifact

            def after_check(*args):
                result, receipt = read(*args)
                self.assertTrue(result["isSuccess"])
                if change == "replacement":
                    c._source_receipts["artifact-1"] = module._SourceReceipt(
                        receipt.connection, receipt.digest, receipt.size, receipt.revision)
                else:
                    target = {"artifactId": "other"} if change == "other" else self._catalog_target()
                    self.assertFalse(self._cleanup(c, "release", self._inspection(), target)["isSuccess"])
                return result, receipt

            with self.subTest(change=change), mock.patch.object(c, "_read_bound_artifact", side_effect=after_check):
                result, calls = self._read_source(c, self._inspection())
                self.assertEqual(3, calls)
                self.assertIs(result["isSuccess"], change == "other")
                self.assertIs(c._verified_graph_source is not None, change == "other")
                if change != "other":
                    self.assertEqual(["engine_verified_read_source_changed"], result["reasonCodes"])
                    self.assertNotIn("verifiedBytesRead", result)

    def test_cleanup_tombstone_comparison_ends_at_account_reset(self):
        c = DriveClient(self.client.config)
        self.assertTrue(self._publish_source(c)["isSuccess"])
        tombstone = {**self._inspection(), "state": 2, "revision": 9007199254740994}
        self.assertTrue(self._cleanup(c, "release", tombstone)["isSuccess"])
        c._clear_collection_bindings()
        deleted = {**tombstone, "state": 3, "revision": 7, "contentSha256": "a" * 64}
        self.assertTrue(self._cleanup(c, "delete", deleted, {"artifactId": "artifact-1"})["isSuccess"])

    def test_explicit_artifact_id_supports_post_reload_access_without_in_process_binding(self):
        self.client._connection_ids.clear()
        reply = {**self._inspection(), "artifactId": "artifact-reloaded", "state": "Deleted"}
        with mock.patch.object(self.client, "_request", return_value=reply) as request:
            result = self.client.execute("delete", {
                "artifactId": "artifact-reloaded",
                "purpose": "vault-diagnostics.cleanup", "idempotencyKey": "delete-1",
            })
        self.assertTrue(result["isSuccess"])
        self.assertEqual("/engine/v1/media/artifacts/artifact-reloaded:delete", request.call_args.args[1])
        self.assertEqual(
            {"purpose": "vault-diagnostics.cleanup", "idempotencyKey": "delete-1"},
            request.call_args.kwargs["body"],
        )

    def test_browse_remembers_canonical_collections_for_assets_after_reload(self):
        response = {"isSuccess": True, "connectionId": "conn-1",
                    "collections": [{"collectionId": "folder-1", "kind": "folder", "connectionId": "conn-1",
                                     "providerId": "google-drive"}],
                    "assets": []}
        with mock.patch.object(self.client, "_request", side_effect=[response, {"isSuccess": True, "assets": []}]) as request:
            self.client.execute("browse", {"connectionId": "conn-1", "locationKind": "my_drive_root"})
            self.client.execute("assets", {"connectionId": "conn-1", "collectionRef": "folder-1"})
        self.assertEqual("/engine/v1/cloud/assets:list", request.call_args_list[1].args[1])
        self.assertEqual("folder-1", request.call_args_list[1].kwargs["body"]["collectionRef"])

    def test_graph_status_accepts_explicit_opaque_handle_after_restart_without_resubmit(self):
        invocation = "a" * 64
        cursor = observation_cursor("scope-recovered")
        response = {"contractVersion": 1, "httpStatus": 200, "invocationRef": invocation,
                    "status": {"contractVersion": 1, "status": "Running",
                               "projection": observation_projection("scope-recovered"),
                               "nextCursor": cursor}}
        recovered = DriveClient(self.client.config, self.contracts.name)
        with mock.patch.object(recovered, "_request", return_value=response) as request:
            result = recovered.execute("graphStatus", {
                "graphKind": "browse", "graphScopeId": "scope-recovered", "graphInvocationRef": invocation,
            })
        self.assertTrue(result["isSuccess"])
        self.assertEqual("/engine/v1/graph-jobs/tenants/tenant/scopes/scope-recovered/invocations/" + invocation + "/status", request.call_args.args[1])
        self.assertTrue(recovered._graph_bindings["browse"]["submitted"])
        self.assertEqual(1, request.call_count)

    def test_graph_watch_sends_canonical_cursor_bound_to_recovered_scope(self):
        invocation = "b" * 64
        cursor = observation_cursor("scope-watch")
        response = {"contractVersion": 1, "httpStatus": 200, "invocationRef": invocation,
                    "watch": {"contractVersion": 1, "cursor": cursor, "changedJobs": [],
                              "projection": observation_projection("scope-watch"),
                              "nextCursor": cursor}}
        recovered = DriveClient(self.client.config, self.contracts.name)
        with mock.patch.object(recovered, "_request", return_value=response) as request:
            result = recovered.execute("graphWatch", {
                "graphKind": "browse", "graphScopeId": "scope-watch", "graphInvocationRef": invocation,
                "graphCursor": cursor,
            })
        self.assertTrue(result["isSuccess"])
        self.assertEqual("/engine/v1/graph-jobs/tenants/tenant/scopes/scope-watch/invocations/" + invocation + "/watch", request.call_args.args[1])
        self.assertEqual(cursor, request.call_args.kwargs["body"])
        self.assertEqual(cursor, recovered._graph_bindings["browse"]["cursor"])

    def test_graph_watch_rejects_cursor_from_another_scope_before_network(self):
        self.client._graph_bindings["browse"] = {"scopeId": "scope-watch", "invocationRef": "c" * 64,
                                                   "submitted": True, "statusTerminal": False}
        cursor = {"contractVersion": 1, "scope": {"tenantId": "tenant", "scopeId": "other-scope"},
                  "jobCursors": [{"schemaVersion": 1, "job": {"jobId": "job-1"}, "afterSequence": 0}]}
        with mock.patch.object(self.client, "_request") as request:
            with self.assertRaisesRegex(DriveClientError, "graph_cursor_scope_mismatch"):
                self.client.execute("graphWatch", {"graphKind": "browse", "graphCursor": cursor})
        request.assert_not_called()

    def test_graph_watch_rejects_malformed_projection_without_advancing_cursor(self):
        invocation = "d" * 64
        original = observation_cursor("scope-watch")
        self.client._graph_bindings["browse"] = {
            "scopeId": "scope-watch", "invocationRef": invocation,
            "submitted": True, "statusTerminal": False, "cursor": original,
        }
        malformed_projection = observation_projection("scope-watch")
        malformed_projection.pop("contractVersion")
        response = {
            "contractVersion": 1, "httpStatus": 200, "invocationRef": invocation,
            "watch": {
                "contractVersion": 1, "cursor": original,
                "changedJobs": [],
                "projection": malformed_projection,
                "nextCursor": original,
            },
        }
        with mock.patch.object(self.client, "_request", return_value=response):
            result = self.client.execute("graphWatch", {"graphKind": "browse"})
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["graph_binding_mismatch"], result["reasonCodes"])
        self.assertEqual(original, self.client._graph_bindings["browse"]["cursor"])

    def test_graph_watch_requires_exact_invocation_binding(self):
        invocation = "e" * 64
        cursor = observation_cursor("scope-watch")
        self.client._graph_bindings["browse"] = {
            "scopeId": "scope-watch", "invocationRef": invocation,
            "submitted": True, "statusTerminal": False, "cursor": cursor,
        }
        response = {
            "contractVersion": 1, "httpStatus": 200, "invocationRef": "f" * 64,
            "watch": {
                "contractVersion": 1, "cursor": cursor, "changedJobs": [],
                "projection": observation_projection("scope-watch"), "nextCursor": cursor,
            },
        }
        with mock.patch.object(self.client, "_request", return_value=response):
            result = self.client.execute("graphWatch", {"graphKind": "browse"})
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["graph_binding_mismatch"], result["reasonCodes"])
        self.assertEqual(cursor, self.client._graph_bindings["browse"]["cursor"])

    def test_published_cancel_requires_control_tree_and_rows(self):
        invocation = "1" * 64
        self.client._graph_bindings["browse"] = {
            "scopeId": "scope-cancel", "invocationRef": invocation,
            "submitted": True, "statusTerminal": False,
        }
        response = {
            "httpStatus": 200,
            "operation": "cancel",
            "schemaVersion": 1,
            "tree": {"schemaVersion": 1, "rootJob": {"jobId": "root"}, "bindings": []},
            "rows": [],
        }
        with mock.patch.object(self.client, "_request", return_value=response):
            result = self.client.execute("graphCancel", {"graphKind": "browse", "idempotencyKey": "cancel-1"})
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["engine_response_invalid"], result["reasonCodes"])

    def _pending_watch(self, sequence=4):
        client = DriveClient(self.client.config, self.contracts.name)
        client._connection_ids = {"conn-1"}
        invocation = "e" * 64
        start = observation_cursor("scope-watch", after_sequence=sequence)
        handle = {"artifactId": "artifact-1", "hashAlgorithm": "sha256", "contentHash": "d" * 64,
                  "byteSize": 12, "payloadSchemaId": "external-media.retained-handle.v1"}
        projection = observation_projection("scope-watch", state="succeeded", artifacts=[handle])
        job = {"jobId": "job-1", "schemaVersion": 1, "jobKind": "external-media", "jobRevision": "1"}
        start["scope"].update(contractVersion=1, graphSpecId="graph-1", correlationId="correlation-1",
                              graphFingerprint="a" * 64, rootJob=deepcopy(job))
        start["jobCursors"][0]["job"] = deepcopy(job)
        projection["jobs"][0].update(job=deepcopy(job), rootJob=deepcopy(job), sequence=sequence)
        client._graph_bindings["acquire"] = {
            "scopeId": "scope-watch", "invocationRef": invocation, "connectionId": "conn-1",
            "rootJobId": "job-1", "graphHash": "A" * 64, "submitted": True, "statusTerminal": False,
            "cursor": deepcopy(start), "requestBody": {"artifactId": "artifact-1", "maximumBytes": 4096},
        }
        client._pending_receipts["artifact-1"] = ("conn-1", invocation)
        response = {"httpStatus": 200, "contractVersion": 1, "invocationRef": invocation, "watch": {
            "contractVersion": 1, "cursor": start, "nextCursor": deepcopy(start),
            "changedJobs": [], "projection": projection}}
        return client, response

    def test_graph_watch_refuses_substituted_or_malformed_terminal_observation(self):
        for case in ("substitution", "projection-job", "changed-identity", "version", "scope-version",
                     "cursor-version", "row-version", "projection-version", "job-version",
                     "max-overflow", "scope-correlation", "scope-spec", "scope-hash", "row-root",
                     "future-sequence", "failed-transport", "failed-response", "omitted-root",
                     "no-envelope-version", "no-watch-version", "response-alias", "missing-transport"):
            with self.subTest(case=case):
                c, response = self._pending_watch()
                before = deepcopy(c._graph_bindings)
                watch = response["watch"]
                projection = watch["projection"]
                row = projection["jobs"][0]
                nxt = watch["nextCursor"]["jobCursors"][0]
                if case == "substitution":
                    watch["cursor"]["jobCursors"][0]["afterSequence"] = nxt["afterSequence"] = 11
                elif case == "projection-job":
                    row["job"]["jobKind"] = "another"
                elif case == "changed-identity":
                    row["job"]["jobKind"] = nxt["job"]["jobKind"] = "another"
                elif case == "version":
                    response["contractVersion"] = True
                elif case == "scope-version":
                    for cursor in (watch["cursor"], watch["nextCursor"]):
                        cursor["scope"]["contractVersion"] = True
                elif case == "cursor-version":
                    watch["cursor"]["contractVersion"] = True
                elif case == "row-version":
                    nxt["schemaVersion"] = 1.0
                elif case == "projection-version":
                    projection["contractVersion"] = 1.0
                elif case == "job-version":
                    row["contractVersion"] = True
                elif case == "max-overflow":
                    nxt["afterSequence"] = 1 << 63
                    watch["changedJobs"] = [deepcopy(nxt["job"])]
                elif case == "scope-correlation":
                    projection["correlationId"] = "other"
                elif case == "scope-spec":
                    projection["graphSpecId"] = "other"
                elif case == "scope-hash":
                    projection["graphFingerprint"] = "f" * 64
                elif case == "row-root":
                    row["rootJob"]["jobId"] = "other"
                elif case == "future-sequence":
                    row["sequence"] = 5
                elif case == "failed-transport":
                    response.update(httpStatus=503, isSuccess=False)
                elif case == "failed-response":
                    response["isSuccess"] = False
                elif case == "omitted-root":
                    del row["rootJob"]
                elif case == "no-envelope-version":
                    del response["contractVersion"]
                elif case == "no-watch-version":
                    del watch["contractVersion"]
                elif case == "response-alias":
                    response["status"] = dict(watch)
                elif case == "missing-transport":
                    del response["httpStatus"]
                    response["isSuccess"] = True
                with mock.patch.object(c, "_request", return_value=response):
                    result = c.execute("graphWatch", {"graphKind": "acquire"})
                self.assertFalse(result["isSuccess"])
                self.assertNotIn("retainedArtifactId", result)
                self.assertNotIn("graphNextCursor", result)
                self.assertEqual(before, c._graph_bindings)
                self.assertEqual({"artifact-1": ("conn-1", "e" * 64)}, c._pending_receipts)
                self.assertFalse(c._source_receipts)

    def test_graph_watch_refuses_an_edited_checkpoint_before_dispatch(self):
        c, response = self._pending_watch()
        for sequence in (3, 5, 1 << 63):
            with self.subTest(sequence=sequence), mock.patch.object(c, "_request") as request:
                cursor = response["watch"]["cursor"]
                cursor["jobCursors"][0]["afterSequence"] = sequence
                with self.assertRaisesRegex(DriveClientError, "graph_cursor"):
                    c.execute("graphWatch", {"graphKind": "acquire", "graphCursor": cursor})
                request.assert_not_called()

    def test_graph_watch_commits_independent_int64_checkpoint_and_valid_handle(self):
        c, response = self._pending_watch(sequence=(1 << 63) - 2)
        nxt = response["watch"]["nextCursor"]["jobCursors"][0]
        nxt["afterSequence"] += 1
        response["watch"]["changedJobs"] = [deepcopy(nxt["job"])]
        with mock.patch.object(c, "_request", return_value=response) as request:
            result = c.execute("graphWatch", {"graphKind": "acquire"})
        self.assertTrue(result["isSuccess"])
        self.assertEqual((1 << 63) - 2, request.call_args.kwargs["body"]["jobCursors"][0]["afterSequence"])
        self.assertEqual("artifact-1", result["retainedArtifactId"])
        self.assertFalse(c._pending_receipts)
        self.assertIn("artifact-1", c._source_receipts)
        result["graphNextCursor"]["jobCursors"][0]["afterSequence"] = 0
        self.assertEqual((1 << 63) - 1, c._graph_bindings["acquire"]["cursor"]["jobCursors"][0]["afterSequence"])

    def test_graph_status_checks_ticket_before_first_observation_and_refuses_rewind(self):
        for case in ("root", "fingerprint", "regression", "scope-swap", "downgrade", "missing-job"):
            with self.subTest(case=case):
                c, response = self._pending_watch()
                binding = c._graph_bindings["acquire"]
                status = response["status"] = response.pop("watch")
                del status["cursor"], status["changedJobs"]
                if case in {"root", "fingerprint"}:
                    del binding["cursor"]
                    binding["rootJobId" if case == "root" else "graphHash"] = "b" * 64
                elif case == "regression":
                    status["nextCursor"]["jobCursors"][0]["afterSequence"] = 3
                    status["projection"]["jobs"][0]["sequence"] = 3
                elif case == "scope-swap":
                    status["nextCursor"]["scope"]["correlationId"] = status["projection"]["correlationId"] = "new"
                elif case == "downgrade":
                    status["nextCursor"]["scope"] = {"scopeId": "scope-watch", "tenantId": "tenant"}
                elif case == "missing-job":
                    binding["cursor"]["jobCursors"].append(
                        {"schemaVersion": 1, "job": {"jobId": "job-2"}, "afterSequence": 3})
                before = deepcopy(binding)
                with mock.patch.object(c, "_request", return_value=response):
                    result = c.execute("graphStatus", {"graphKind": "acquire"})
                self.assertFalse(result["isSuccess"])
                self.assertNotIn("graphNextCursor", result)
                self.assertEqual(before, binding)
                self.assertIn("artifact-1", c._pending_receipts)
                self.assertFalse(c._source_receipts)

    def test_graph_status_can_add_a_job_without_settling_the_pending_handle(self):
        c, response = self._pending_watch()
        status = response["status"] = response.pop("watch")
        del status["cursor"], status["changedJobs"]
        root = status["projection"]["jobs"][0]
        child = {**root["job"], "jobId": "job-2"}
        status["nextCursor"]["jobCursors"].append({"schemaVersion": 1, "job": child, "afterSequence": 2})
        status["projection"]["jobs"].append({
            "contractVersion": 1, "job": child, "parentJob": root["job"], "rootJob": root["job"],
            "sequence": 2, "currentState": "running", "terminalDisposition": "active", "artifacts": [],
        })
        with mock.patch.object(c, "_request", return_value=response):
            result = c.execute("graphStatus", {"graphKind": "acquire"})
        self.assertTrue(result["isSuccess"])
        self.assertEqual(["running"], result["graphStatuses"])
        self.assertFalse(c._graph_bindings["acquire"]["statusTerminal"])
        self.assertEqual(2, len(c._graph_bindings["acquire"]["cursor"]["jobCursors"]))
        self.assertIn("artifact-1", c._pending_receipts)
        self.assertFalse(c._source_receipts)

    def test_graph_watch_projects_terminal_state_for_reconciliation(self):
        invocation = "2" * 64
        cursor = observation_cursor("scope-watch", after_sequence=0)
        next_cursor = observation_cursor("scope-watch", after_sequence=1)
        self.client._graph_bindings["browse"] = {
            "scopeId": "scope-watch", "invocationRef": invocation,
            "submitted": True, "statusTerminal": False, "cursor": cursor,
        }
        response = {
            "contractVersion": 1, "httpStatus": 200,
            "invocationRef": invocation,
            "watch": {
                "contractVersion": 1, "cursor": cursor,
                "changedJobs": [{"jobId": "job-1"}],
                "projection": observation_projection("scope-watch", state="succeeded"),
                "nextCursor": next_cursor,
            },
        }
        with mock.patch.object(self.client, "_request", return_value=response):
            result = self.client.execute("graphWatch", {"graphKind": "browse"})
        self.assertTrue(result["isSuccess"])
        self.assertEqual(["succeeded"], result["graphStatuses"])
        self.assertTrue(self.client._graph_bindings["browse"]["statusTerminal"])
        self.assertEqual(next_cursor, self.client._graph_bindings["browse"]["cursor"])

    def test_explicit_artifact_id_rejects_path_or_control_characters(self):
        with mock.patch.object(self.client, "_request") as request:
            for artifact_id in ("../secret", "artifact/child", "artifact\nsecret", ""):
                with self.subTest(artifact_id=artifact_id):
                    with self.assertRaisesRegex(DriveClientError, "artifact_id_invalid"):
                        self.client.execute("inspect", {
                            "connectionId": "conn-1", "artifactId": artifact_id,
                        })
        request.assert_not_called()

    def test_browse_rejects_shared_folder_without_location_ref(self):
        with self.assertRaisesRegex(DriveClientError, "browse_location_reference_required"):
            self.client.execute("browse", {"connectionId": "conn-1", "locationKind": "folder"})

    def test_http_error_projects_exact_cloud_and_retained_transport_codes(self):
        cases = (
            ("cloud_external_media_access_denied", "errorCode"),
            ("cloud_external_media_operation_failed", "errorCode"),
            ("media_artifact_caller_unavailable", "reasonCode"),
        )
        for reason_code, field in cases:
            with self.subTest(reason_code=reason_code, field=field):
                result = module._project_http_error(
                    json.dumps({
                        field: reason_code,
                        "message": "secret detail",
                        "type": "https://internal.example/problem",
                        "providerId": "secret-provider",
                        "extensions": {"token": "secret-token"},
                    }).encode("utf-8"),
                    502,
                )
                self.assertFalse(result["isSuccess"])
                self.assertEqual(502, result["httpStatus"])
                self.assertEqual([reason_code], result["reasonCodes"])
                self.assertNotIn("secret", json.dumps(result))
                self.assertNotIn("providerId", result)

    def test_http_error_rejects_nonexact_transport_codes_and_nested_injections(self):
        for payload in (
            {"errorCode": "cloud_external_media_operation_failed.extra"},
            {"errorCode": "cloud_external_media_access_denied-secret"},
            {"errorCode": {"value": "cloud_external_media_operation_failed"}},
            {"reasonCode": "media_artifact_caller_unavailable", "errorCode": "secret-provider-code"},
            {"extensions": {"errorCode": "cloud_external_media_operation_failed"}},
        ):
            payload.update({"message": "secret detail", "providerId": "secret-provider"})
            with self.subTest(payload=payload):
                result = module._project_http_error(json.dumps(payload).encode("utf-8"), 403)
                self.assertFalse(result["isSuccess"])
                self.assertEqual(403, result["httpStatus"])
                self.assertEqual(["engine_http_error"], result["reasonCodes"])
                self.assertNotIn("secret", json.dumps(result))
                self.assertNotIn("providerId", result)

    def test_graph_prepare_submit_status_requires_reconciliation_before_new_attempt(self):
        prepare = {
            "httpStatus": 200, "invocationRef": "a" * 64, "scopeId": "scope-1",
            "rootJobId": "job-1", "graphHash": "a" * 64, "expiresUtc": "2026-11-19T20:00:00Z",
        }
        submit = {"isSuccess": True, "invocationRef": "a" * 64, "scopeId": "scope-1",
                  "rootJobId": "job-1", "graphHash": "a" * 64, "status": "Running"}
        running_status = {"contractVersion": 1, "httpStatus": 200, "isSuccess": True, "invocationRef": "a" * 64,
                          "status": {"contractVersion": 1, "status": "Running", "projection": observation_projection("scope-1"),
                                     "nextCursor": observation_cursor("scope-1")}}
        terminal_status = {"contractVersion": 1, "httpStatus": 200, "isSuccess": True, "invocationRef": "a" * 64,
                           "status": {"contractVersion": 1, "status": "Failed", "projection": observation_projection("scope-1", state="failed"),
                                      "nextCursor": observation_cursor("scope-1")}}
        with mock.patch.object(self.client, "_request", side_effect=[prepare, submit, running_status, terminal_status]) as request:
            self.client.execute("graphPrepareBrowse", {"connectionId": "conn-1", "locationKind": "my_drive_root"})
            self.client.execute("graphSubmitBrowse", {"graphKind": "browse"})
            with self.assertRaisesRegex(DriveClientError, "graph_reconciliation_required"):
                self.client.execute("graphSubmitBrowse", {"graphKind": "browse"})
            self.client.execute("graphStatus", {"graphKind": "browse"})
            # A terminal status is not permission to replay the old ticket;
            # the caller must explicitly prepare a fresh graph first.
            self.client.execute("graphStatus", {"graphKind": "browse"})
            with self.assertRaisesRegex(DriveClientError, "graph_retry_requires_new_prepare"):
                self.client.execute("graphSubmitBrowse", {"graphKind": "browse"})
        self.assertEqual(
            "/engine/v1/graph-jobs/tenants/tenant/scopes/scope-1/invocations/" + "a" * 64 + "/status",
            request.call_args_list[3].args[1],
        )

    def test_graph_prepare_strips_private_fields_and_rejects_unresolved_replacement(self):
        prepare = {
            "httpStatus": 200, "invocationRef": "a" * 64, "scopeId": "scope-prepare",
            "rootJobId": "job-prepare", "graphHash": "b" * 64,
            "expiresUtc": "2026-11-19T20:00:00Z",
        }
        with mock.patch.object(self.client, "_request", return_value=prepare) as request:
            self.client.execute("graphPrepareBrowse", {
                "connectionId": "conn-1", "locationKind": "my_drive_root",
            })
            sent_body = request.call_args.kwargs["body"]
            self.assertNotIn("__graphKind", sent_body)
            self.assertNotIn("__graphTenantId", sent_body)
            self.assertNotIn("__graphScopeId", sent_body)
            self.assertNotIn("__graphInvocationRef", sent_body)

            # A submitted ticket with no terminal status is an unknown outcome;
            # preparing over it would discard the reconciliation handle.
            self.client._graph_bindings["browse"]["submitted"] = True
            self.client._graph_bindings["browse"]["statusTerminal"] = False
            with self.assertRaisesRegex(DriveClientError, "graph_reconciliation_required"):
                self.client.execute("graphPrepareBrowse", {
                    "connectionId": "conn-1", "locationKind": "my_drive_root",
                })
        self.assertEqual(1, request.call_count)

    def test_graph_submit_transport_failure_consumes_ticket_until_reconciliation(self):
        prepare = {
            "httpStatus": 200, "invocationRef": "c" * 64, "scopeId": "scope-submit",
            "rootJobId": "job-submit", "graphHash": "d" * 64,
            "expiresUtc": "2026-11-19T20:00:00Z",
        }
        with mock.patch.object(
            self.client, "_request", side_effect=[prepare, DriveClientError("engine_unreachable")]
        ) as request:
            self.client.execute("graphPrepareBrowse", {
                "connectionId": "conn-1", "locationKind": "my_drive_root",
            })
            with self.assertRaisesRegex(DriveClientError, "engine_unreachable"):
                self.client.execute("graphSubmitBrowse", {"graphKind": "browse"})
            with self.assertRaisesRegex(DriveClientError, "graph_reconciliation_required"):
                self.client.execute("graphSubmitBrowse", {"graphKind": "browse"})
        self.assertEqual(2, request.call_count)

    def test_graph_submit_only_completed_status_is_success_and_failed_acquire_never_recovers(self):
        base = {
            "invocationRef": "e" * 64, "scopeId": "scope-status", "rootJobId": "job-status",
            "graphHash": "f" * 64, "output": {"artifactId": "must-not-bind"}, "httpStatus": 200,
        }
        for execution_status in ("Failed", "Cancelled", "CompletedWithFailures", "UnknownStatus"):
            with self.subTest(execution_status=execution_status):
                client = DriveClient(self.client.config, self.contracts.name)
                client._connection_ids = {"conn-1"}
                client._selection_refs["conn-1"] = {"selection-1"}
                prepare = {
                    "httpStatus": 200, "invocationRef": "e" * 64, "scopeId": "scope-status",
                    "rootJobId": "job-status", "graphHash": "f" * 64,
                    "expiresUtc": "2026-11-19T20:00:00Z",
                }
                with mock.patch.object(client, "_request", side_effect=[prepare, {**base, "status": execution_status}]):
                    client.execute("graphPrepareAcquire", {
                        "connectionId": "conn-1", "selectionRef": "selection-1", "artifactId": "requested",
                        "maximumBytes": 1000, "publication": {
                            "fileName": "study.dcm", "role": "source", "kind": "SourceMedia",
                            "classification": "Restricted", "subjectIds": [], "allowedPurposes": ["diagnostic"],
                            "consentRequiredPurposes": [], "retentionPolicyId": "policy:test",
                            "retentionClass": "Tier1_Operational", "idempotencyKey": "attempt-status",
                        },
                    })
                    result = client.execute("graphSubmitAcquire", {"graphKind": "acquire"})
                self.assertFalse(result["isSuccess"])
                self.assertNotIn("retainedArtifactId", result)
                self.assertNotIn("must-not-bind", client._artifact_ids.get("conn-1", set()))

        completed = DriveClient._normalize_published_shape(
            "graphSubmitBrowse", {
                "httpStatus": 200, "invocationRef": "w" * 64, "scopeId": "scope-status",
                "rootJobId": "job-status", "graphHash": "x" * 64, "status": "Completed",
            }
        )
        self.assertTrue(completed["isSuccess"])

    @staticmethod
    def _cancel_reply():
        job = {"jobId": "job-2"}
        binding = {"job": job, "rootJob": job}
        return {"httpStatus": 200, "operation": "cancel", "schemaVersion": 1,
                "tree": {"schemaVersion": 1, "rootJob": job, "bindings": [binding]},
                "rows": [{"binding": binding}]}

    def test_graph_cancel_requires_a_complete_root_bound_control_acknowledgement(self):
        valid = self._cancel_reply()
        tree, rows = valid["tree"], valid["rows"]
        for patch in ({"httpStatus": 202}, {"httpStatus": None, "isSuccess": True},
                      {"isSuccess": False}, {"schemaVersion": True}, {"tree": {}}, {"rows": []},
                      {"tree": {**tree, "rootJob": {}}},
                      {"tree": {**tree, "bindings": tree["bindings"] * 2}, "rows": rows * 2},
                      {"rows": [{"binding": {"job": {"jobId": []}}}]},
                      {"rows": [{"binding": {**tree["bindings"][0], "extra": 1}}]},
                      {"tree": {**tree, "schemaVersion": True}}, {"operation": "other"}):
            self.client._graph_bindings["browse"] = {"scopeId": "scope-2", "invocationRef": "c" * 64,
                                                     "rootJobId": "job-2"}
            with self.subTest(patch=patch), mock.patch.object(self.client, "_request", return_value={**valid, **patch}):
                result = self.client.execute("graphCancel", {"graphKind": "browse", "idempotencyKey": "cancel-1"})
                self.assertFalse(result["isSuccess"])
                self.assertNotIn("tree", result)
                self.assertNotIn("rows", result)

    def test_graph_cancel_sends_only_idempotency_intent_and_uses_bound_ticket(self):
        prepare = {"httpStatus": 200, "invocationRef": "c" * 64, "scopeId": "scope-2",
                   "rootJobId": "job-2", "graphHash": "d" * 64, "expiresUtc": "2026-11-19T20:00:00Z"}
        response = self._cancel_reply()
        with mock.patch.object(self.client, "_request", side_effect=[prepare, response]) as request:
            self.client.execute("graphPrepareBrowse", {"connectionId": "conn-1", "locationKind": "my_drive_root"})
            cancel_result = self.client.execute("graphCancel", {"graphKind": "browse", "idempotencyKey": "cancel-1"})
        self.assertEqual("/engine/v1/graph-jobs/tenants/tenant/scopes/scope-2/invocations/" + "c" * 64 + "/cancel", request.call_args_list[1].args[1])
        self.assertEqual({"idempotencyKey": "cancel-1"}, request.call_args_list[1].kwargs["body"])
        self.assertEqual("cancel", cancel_result["operation"])
        self.assertTrue(cancel_result["isSuccess"])
        self.assertNotIn("graphStatuses", cancel_result)

    def test_graph_cancel_requires_bounded_idempotency_intent(self):
        self.client._graph_bindings["browse"] = {"scopeId": "scope", "invocationRef": "e" * 64}
        with self.assertRaisesRegex(DriveClientError, "graph_cancel_idempotency_key_required"):
            self.client.execute("graphCancel", {"graphKind": "browse"})

    def test_page_graph_next_requires_new_ticket_and_exact_location(self):
        self.client._remember_collections({"collections": [
            {"collectionId": "drive-ref", "kind": "shared_drive", "driveId": "drive-1"}]}, "conn-1", browse=True)
        start = {"connectionId": "conn-1", "locationKind": "shared_drive",
                 "locationRef": "drive-ref", "driveId": "drive-1"}
        ticket = {"httpStatus": 200, "invocationRef": "a" * 64, "scopeId": "scope-browse",
                  "rootJobId": "job-browse", "graphHash": "b" * 64, "expiresUtc": "2026-11-19T20:00:00Z"}
        second = {**ticket, "invocationRef": "c" * 64, "rootJobId": "job-second"}
        def complete(prepared, status, token):
            return {**prepared, "status": status, "output": {"connectionId": "conn-1", "isSuccess": True,
                    "result": {"isSuccess": True, "assets": [], "collections": [], "continuationToken": token}}}
        def handle(prepared):
            return {"graphKind": "browse", "connectionId": "conn-1",
                    "graphScopeId": prepared["scopeId"], "graphInvocationRef": prepared["invocationRef"]}
        follow = {**start, "continuationToken": "next-page"}
        with mock.patch.object(self.client, "_request", side_effect=[
                ticket, complete(ticket, 0, "next-page"), second, complete(second, "Completed", None)]) as request:
            self.assertTrue(self.client.execute("graphPrepareBrowse", start)["isSuccess"])
            result = self.client.execute("graphSubmitBrowse", handle(ticket))
            self.assertTrue(result["isSuccess"], result)
            self.assertEqual("next-page", result["continuationToken"])
            for action, change in (("graphPrepareBrowse", {"driveId": "other"}), ("browse", {})):
                with self.assertRaisesRegex(DriveClientError, "continuation_token_scope_mismatch"):
                    self.client.execute(action, {**follow, **change})
            self.assertTrue(self.client.execute("graphPrepareBrowse", follow)["isSuccess"])
            with self.assertRaisesRegex(DriveClientError, "graph_binding_mismatch"):
                self.client.execute("graphSubmitBrowse", handle(ticket))
            self.assertTrue(self.client.execute("graphSubmitBrowse", handle(second))["isSuccess"])
            expected = {"connectionId": "conn-1", "location": {k: v for k, v in follow.items() if k != "connectionId"}}
            self.assertEqual(4, request.call_count)
            for call in request.call_args_list[2:]:
                self.assertEqual(expected, call.kwargs["body"])
            with self.assertRaisesRegex(DriveClientError, "continuation_token_scope_mismatch"):
                self.client.execute("graphPrepareBrowse", follow)

    def test_page_graph_reload_with_selected_connection_remains_observation_only(self):
        handle = {"graphKind": "browse", "graphScopeId": "scope-recovered",
                  "graphInvocationRef": "a" * 64, "connectionId": "conn-1"}
        cursor = observation_cursor("scope-recovered")
        snapshot = {"contractVersion": 1, "projection": observation_projection("scope-recovered"), "nextCursor": cursor}
        status = {"contractVersion": 1, "httpStatus": 200, "invocationRef": "a" * 64, "status": {**snapshot, "status": "Running"}}
        watch = {"contractVersion": 1, "httpStatus": 200, "invocationRef": "a" * 64,
                 "watch": {**snapshot, "cursor": cursor, "changedJobs": []}}
        with mock.patch.object(self.client, "_request", side_effect=[status, watch]) as request:
            self.assertTrue(self.client.execute("graphStatus", handle)["isSuccess"])
            self.assertTrue(self.client.execute("graphWatch", {**handle, "graphCursor": cursor})["isSuccess"])
            self.assertIsNone(self.client._graph_bindings["browse"]["connectionId"])
            with self.assertRaisesRegex(DriveClientError, "graph_binding_mismatch"):
                self.client.execute("graphStatus", {"graphKind": "browse", "connectionId": "conn-1"})
            for action in ("graphSubmitBrowse", "graphCancel"):
                with self.assertRaisesRegex(DriveClientError, "graph_not_prepared"):
                    self.client.execute(action, {**handle, "idempotencyKey": "cancel-1"})
            self.assertEqual(2, request.call_count)

    def test_page_graph_rejects_unbound_outer_cursor(self):
        ticket = {"httpStatus": 200, "invocationRef": "a" * 64, "scopeId": "scope-browse",
                  "rootJobId": "job-browse", "graphHash": "b" * 64, "expiresUtc": "2026-11-19T20:00:00Z"}
        response = {**ticket, "status": "Completed", "continuationToken": "unbound",
                    "output": {"connectionId": "conn-1", "isSuccess": True,
                               "result": {"isSuccess": True, "assets": [], "collections": []}}}
        with mock.patch.object(self.client, "_request", side_effect=[ticket, response]):
            self.client.execute("graphPrepareBrowse", {"connectionId": "conn-1"})
            result = self.client.execute("graphSubmitBrowse", {"graphKind": "browse"})
            self.assertFalse(result["isSuccess"])
            self.assertNotIn("continuationToken", result)
            self.assertIsNone(self.client._browse_chain)

    def test_page_graph_cross_account_operations_refused_before_dispatch(self):
        self.client._connection_ids.add("conn-2")
        ticket = {"httpStatus": 200, "invocationRef": "a" * 64, "scopeId": "scope-browse",
                  "rootJobId": "job-browse", "graphHash": "b" * 64, "expiresUtc": "2026-11-19T20:00:00Z"}
        with mock.patch.object(self.client, "_request", return_value=ticket) as request:
            self.client.execute("graphPrepareBrowse", {"connectionId": "conn-1"})
            for action in ("graphStatus", "graphWatch", "graphCancel", "graphSubmitBrowse"):
                with self.subTest(action=action), self.assertRaisesRegex(DriveClientError, "graph_binding_mismatch"):
                    self.client.execute(action, {"graphKind": "browse", "connectionId": "conn-2",
                                                 "idempotencyKey": "cancel-1"})
            self.assertFalse(self.client._graph_bindings["browse"]["submitted"])
            self.assertEqual(1, request.call_count)
            self.client._clear_connection_bindings()
            with self.assertRaisesRegex(DriveClientError, "graph_binding_mismatch"):
                self.client.execute("graphStatus", {"connectionId": "conn-2", "graphKind": "browse",
                                    "graphScopeId": "scope-browse", "graphInvocationRef": "a" * 64})
            self.assertFalse(self.client._graph_bindings)

    def test_graph_browse_output_projects_bound_page_and_remembers_selection(self):
        invocation = "f" * 64
        prepare = {"httpStatus": 200, "invocationRef": invocation, "scopeId": "scope-browse",
                   "rootJobId": "job-browse", "graphHash": "a" * 64, "expiresUtc": "2026-11-19T20:00:00Z"}
        submit = {
            "isSuccess": True, "invocationRef": invocation, "scopeId": "scope-browse",
            "rootJobId": "job-browse", "graphHash": "a" * 64, "status": "Completed",
            "output": {
                "isSuccess": True, "connectionId": "conn-1",
                "result": {
                    "isSuccess": True,
                    "collections": [{"collectionId": "folder-1", "kind": "folder", "displayName": "Shared",
                                     "resourceKey": "secret"}],
                    "assets": [{"selectionRef": "selection-graph", "displayName": "study.dcm",
                                "mimeType": "application/dicom", "sizeBytes": 64, "rawRef": "provider-id"}],
                    "continuationToken": "cursor-graph",
                    "providerPath": "/private/provider/path",
                },
            },
        }
        with mock.patch.object(self.client, "_request", side_effect=[prepare, submit]):
            self.client.execute("graphPrepareBrowse", {"connectionId": "conn-1", "locationKind": "my_drive_root"})
            result = self.client.execute("graphSubmitBrowse", {"graphKind": "browse"})
        self.assertTrue(result["isSuccess"])
        self.assertEqual("cursor-graph", result["continuationToken"])
        self.assertEqual("selection-graph", result["assets"][0]["selectionRef"])
        self.assertNotIn("resourceKey", json.dumps(result))
        self.assertNotIn("rawRef", json.dumps(result))
        self.assertNotIn("providerPath", json.dumps(result))
        self.assertIn("selection-graph", self.client._selection_refs["conn-1"])

    def test_graph_browse_cloud_selection_and_folder_refs_round_trip_to_acquire(self):
        invocation = "a" * 64
        prepare = {"httpStatus": 200, "invocationRef": invocation, "scopeId": "scope-roundtrip",
                   "rootJobId": "job-roundtrip", "graphHash": "b" * 64, "expiresUtc": "2026-11-19T20:00:00Z"}
        cloud_selection = "cloud-selection:conn-1:asset-1"
        submit = {
            "isSuccess": True, "invocationRef": invocation, "scopeId": "scope-roundtrip",
            "rootJobId": "job-roundtrip", "graphHash": "b" * 64, "status": "Completed",
            "output": {
                "isSuccess": True, "connectionId": "conn-1",
                "result": {
                    "isSuccess": True,
                    "collections": [{"collectionId": "folder-1", "kind": "folder", "displayName": "Shared",
                                     "driveId": "drive-1"}],
                    "assets": [{"assetId": cloud_selection, "displayName": "study.dcm",
                                "mimeType": "application/dicom", "sizeBytes": 64}],
                },
            },
        }
        with mock.patch.object(self.client, "_request", side_effect=[
                prepare, submit, {"isSuccess": True}, {**prepare, "invocationRef": "e" * 64, "scopeId": "scope-acquire"},
        ]) as request:
            self.client.execute("graphPrepareBrowse", {"connectionId": "conn-1", "locationKind": "my_drive_root"})
            result = self.client.execute("graphSubmitBrowse", {"graphKind": "browse"})
            self.assertTrue(result["isSuccess"])
            self.assertIn("folder-1", self.client._collection_ids["conn-1"])
            self.assertEqual("folder-1", self.client._bound_body("browse", {
                "connectionId": "conn-1", "locationKind": "folder", "locationRef": "folder-1",
                "driveId": "drive-1"})["location"]["locationRef"])
            self.assertIn(cloud_selection, self.client._asset_ids["conn-1"])
            self.assertIn(cloud_selection, self.client._selection_refs["conn-1"])

            self.client.execute("assets", {"connectionId": "conn-1", "collectionRef": "folder-1"})
            acquire = self.client.execute("graphPrepareAcquire", {
                "connectionId": "conn-1", "assetId": cloud_selection, "artifactId": "artifact-roundtrip",
                "maximumBytes": 1000, "publication": {
                    "fileName": "study.dcm", "role": "source", "kind": "SourceMedia",
                    "classification": "Restricted", "subjectIds": [], "allowedPurposes": ["diagnostic"],
                    "consentRequiredPurposes": [], "retentionPolicyId": "policy:test",
                    "retentionClass": "Tier1_Operational", "idempotencyKey": "attempt-roundtrip",
                },
            })
        self.assertTrue(acquire["isSuccess"])
        self.assertEqual("folder-1", request.call_args_list[2].kwargs["body"]["collectionRef"])
        self.assertEqual(cloud_selection, request.call_args_list[3].kwargs["body"]["selectionRef"])

    def test_graph_browse_rejects_malformed_page_shape_or_conflicting_connection(self):
        invocation = "b" * 64
        prepare = {"httpStatus": 200, "invocationRef": invocation, "scopeId": "scope-shape",
                   "rootJobId": "job-shape", "graphHash": "c" * 64, "expiresUtc": "2026-11-19T20:00:00Z"}
        for page in (
            {"isSuccess": True, "collections": {}, "assets": []},
            {"isSuccess": True, "connectionId": "conn-2", "collections": [], "assets": []},
        ):
            with self.subTest(page=page):
                client = DriveClient(self.client.config, self.contracts.name)
                client._connection_ids = {"conn-1"}
                submit = {
                    "isSuccess": True, "invocationRef": invocation, "scopeId": "scope-shape",
                    "rootJobId": "job-shape", "graphHash": "c" * 64, "status": "Completed",
                    "output": {"isSuccess": True, "connectionId": "conn-1", "result": page},
                }
                with mock.patch.object(client, "_request", side_effect=[prepare, submit]):
                    client.execute("graphPrepareBrowse", {"connectionId": "conn-1", "locationKind": "my_drive_root"})
                    result = client.execute("graphSubmitBrowse", {"graphKind": "browse"})
                self.assertFalse(result["isSuccess"])
                self.assertEqual(["graph_binding_mismatch"], result["reasonCodes"])
                self.assertNotIn("collections", result)
                self.assertNotIn("assets", result)

    def test_graph_submit_http_failure_preserves_sanitized_reason_and_requires_reconciliation(self):
        invocation = "e" * 64
        prepare = {"httpStatus": 200, "invocationRef": invocation, "scopeId": "scope-http",
                   "rootJobId": "job-http", "graphHash": "c" * 64, "expiresUtc": "2026-11-19T20:00:00Z"}
        failure = {
            "isSuccess": False,
            "reasonCodes": ["engine_http_error"],
            "httpStatus": 409,
            "retainedArtifactId": "must-not-leak",
        }
        with mock.patch.object(self.client, "_request", side_effect=[prepare, failure]):
            self.client.execute("graphPrepareBrowse", {"connectionId": "conn-1", "locationKind": "my_drive_root"})
            result = self.client.execute("graphSubmitBrowse", {"graphKind": "browse"})
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["engine_http_error"], result["reasonCodes"])
        self.assertEqual(409, result["httpStatus"])
        self.assertNotIn("retainedArtifactId", result)
        self.assertFalse(self.client._graph_bindings["browse"]["statusTerminal"])
        self.assertTrue(self.client._graph_bindings["browse"]["submitted"])

    def test_graph_submit_success_without_matching_invocation_still_fails_closed(self):
        invocation = "i" * 64
        self.client._graph_bindings["browse"] = {
            "connectionId": "conn-1", "tenantId": "tenant", "scopeId": "scope-success",
            "invocationRef": invocation, "requestBody": {"connectionId": "conn-1"},
            "submitted": False, "statusTerminal": False,
        }
        mismatched = {
            "isSuccess": True, "invocationRef": "j" * 64, "scopeId": "scope-success",
            "status": "Completed", "output": {"artifactId": "wrong-artifact"},
        }
        with mock.patch.object(self.client, "_request", return_value=mismatched):
            result = self.client.execute("graphSubmitBrowse", {"graphKind": "browse"})
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["graph_binding_mismatch"], result["reasonCodes"])
        self.assertNotIn("retainedArtifactId", result)

    def test_graph_acquire_output_remembers_only_matching_bound_artifact(self):
        invocation = "1" * 64
        self.client._selection_refs["conn-1"] = {"selection-graph"}
        prepare = {"httpStatus": 200, "invocationRef": invocation, "scopeId": "scope-acquire",
                   "rootJobId": "job-acquire", "graphHash": "b" * 64, "expiresUtc": "2026-11-19T20:00:00Z"}
        submit = {"isSuccess": True, "invocationRef": invocation, "scopeId": "scope-acquire",
                  "rootJobId": "job-acquire", "graphHash": "b" * 64, "status": "Completed",
                  "output": {"artifactId": "retained-graph"}}
        payload = {"connectionId": "conn-1", "selectionRef": "selection-graph", "artifactId": "retained-graph",
                   "maximumBytes": 1000, "publication": {"fileName": "study.dcm", "role": "source", "kind": "SourceMedia",
                   "classification": "Restricted", "subjectIds": [], "allowedPurposes": ["diagnostic"],
                   "consentRequiredPurposes": [], "retentionPolicyId": "policy:test", "retentionClass": "Tier1_Operational",
                   "idempotencyKey": "attempt-graph"}}
        with mock.patch.object(self.client, "_request", side_effect=[prepare, submit, {"isSuccess": True}]) as request:
            self.client.execute("graphPrepareAcquire", payload)
            result = self.client.execute("graphSubmitAcquire", {"graphKind": "acquire"})
            self.assertTrue(result["isSuccess"])
            self.assertEqual("retained-graph", result["retainedArtifactId"])
            self.client.execute("inspect", {"connectionId": "conn-1", "retainedArtifactId": "retained-graph"})
        self.assertEqual("/engine/v1/media/artifacts/retained-graph", request.call_args.args[1])

        self.client = DriveClient(self.client.config, self.contracts.name)
        self.client._connection_ids = {"conn-1"}
        self.client._selection_refs["conn-1"] = {"selection-graph"}
        mismatched = {"isSuccess": True, "invocationRef": "2" * 64, "scopeId": "scope-acquire",
                      "status": "Completed", "output": {"artifactId": "wrong-artifact"}}
        with mock.patch.object(self.client, "_request", side_effect=[prepare, mismatched]) as request:
            self.assertTrue(self.client.execute("graphPrepareAcquire", payload)["isSuccess"])
            result = self.client.execute("graphSubmitAcquire", {"graphKind": "acquire"})
            self.assertEqual(2, request.call_count)
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["graph_binding_mismatch"], result["reasonCodes"])
        self.assertNotIn("retainedArtifactId", result)
        self.assertFalse(self.client._graph_bindings["acquire"]["statusTerminal"])
        with self.assertRaisesRegex(DriveClientError, "unknown_artifact_reference"):
            self.client.execute("inspect", {"connectionId": "conn-1", "retainedArtifactId": "wrong-artifact"})

    def test_incomplete_graph_acquisition_cannot_reserve_or_dispatch(self):
        for invalid in ("artifact", "owner", "tenant", "disconnected"):
            with self.subTest(invalid=invalid):
                payload = self._acquisition()
                prepare = {"httpStatus": 200, "invocationRef": "1" * 64, "scopeId": "scope-acquire",
                           "rootJobId": "job-acquire", "graphHash": "b" * 64, "expiresUtc": "2099-01-01T00:00:00Z"}
                self.client._connection_ids.add("conn-1")
                self.client._selection_refs["conn-1"] = {"selection-1"}
                self.client._graph_bindings.clear()
                with mock.patch.object(self.client, "_request", return_value=prepare):
                    self.assertTrue(self.client.execute("graphPrepareAcquire", payload)["isSuccess"])
                binding = self.client._graph_bindings["acquire"]
                if invalid == "artifact":
                    del binding["requestBody"]["artifactId"]
                elif invalid == "owner":
                    binding["connectionId"] = "conn-2"
                elif invalid == "tenant":
                    binding["tenantId"] = "other"
                else:
                    self.client._connection_ids.clear()
                with mock.patch.object(self.client, "_request", return_value={}) as request:
                    with self.assertRaisesRegex(DriveClientError, "graph_binding_mismatch"):
                        self.client.execute("graphSubmitAcquire", {"graphKind": "acquire"})
                    request.assert_not_called()
                self.assertFalse(binding["submitted"])
                self.assertFalse(self.client._pending_receipts)
                self.assertIsNone(self.client._inline_wait)

    def test_graph_observation_only_after_recovery(self):
        scope, invocation = "scope-recovered", "3" * 64
        cursor = observation_cursor(scope)
        handle = {"artifactId": "observed-only", "contentHash": "a" * 64, "byteSize": 4096}
        for action in ("graphStatus", "graphWatch"):
            with self.subTest(action=action):
                client = DriveClient(self.client.config, self.contracts.name)
                client._connection_ids.add("conn-1")
                payload = {"graphKind": "acquire", "connectionId": "conn-1",
                           "graphScopeId": scope, "graphInvocationRef": invocation}
                artifact = {**handle, "payloadSchemaId": "external-media.retained-handle.v1",
                            "hashAlgorithm": "sha256", "providerPath": "/must-not-escape"}
                snapshot = {"contractVersion": 1, "nextCursor": cursor,
                            "projection": observation_projection(scope, state="succeeded", artifacts=[artifact])}
                response = {"contractVersion": 1, "httpStatus": 200, "invocationRef": invocation}
                if action == "graphWatch":
                    payload["graphCursor"] = cursor
                    response["watch"] = {**snapshot, "cursor": cursor, "changedJobs": []}
                else:
                    response["status"] = {**snapshot, "status": "Completed"}
                with mock.patch.object(client, "_request", return_value=response) as request:
                    result = client.execute(action, payload)
                    self.assertTrue(result["isSuccess"])
                    self.assertEqual(handle, result.get("observedArtifact"))
                    self.assertFalse({"retainedArtifact", "retainedArtifacts", "retainedArtifactId"} & result.keys())
                    self.assertNotIn("must-not-escape", json.dumps(result))
                    self.assertEqual(cursor, result["graphNextCursor"])
                    self.assertTrue(client._graph_bindings["acquire"]["statusTerminal"])
                    with self.assertRaisesRegex(DriveClientError, "unknown_artifact_reference"):
                        client.execute("inspect", {"connectionId": "conn-1", "retainedArtifactId": handle["artifactId"]})
                    self.assertEqual(1, request.call_count)
                    artifact["contentHash"] = "b" * 64
                    conflict = client.execute(action, payload)
                    self.assertFalse(conflict["isSuccess"])
                    self.assertEqual(["graph_binding_mismatch"], conflict["reasonCodes"])
                    self.assertNotIn("observedArtifact", conflict)
                    self.assertEqual(handle, client._graph_bindings["acquire"]["observedHandle"])

    def test_graph_status_recovers_bound_retained_handle_and_redacts_job_tree(self):
        invocation = "3" * 64
        self.client._graph_bindings["acquire"] = {"connectionId": "conn-1", "tenantId": "tenant",
                                                   "scopeId": "scope-status", "invocationRef": invocation,
                                                   "submitted": True, "statusTerminal": False}
        response = {"contractVersion": 1, "httpStatus": 200, "invocationRef": invocation, "status": {"contractVersion": 1, "status": "Completed",
            "projection": observation_projection("scope-status", state="succeeded", artifacts=[{"payloadSchemaId": "external-media.retained-handle.v1",
                "artifactId": "recovered-artifact", "hashAlgorithm": "sha256", "contentHash": "a" * 64, "byteSize": 4096,
                "providerPath": "/must-not-escape"}]),
            "nextCursor": observation_cursor("scope-status")}}
        with mock.patch.object(self.client, "_request", return_value=response):
            result = self.client.execute("graphStatus", {"graphKind": "acquire"})
        self.assertTrue(result["isSuccess"])
        self.assertEqual("recovered-artifact", result["retainedArtifactId"])
        self.assertNotIn("observedArtifact", result)
        self.assertEqual(4096, result["retainedArtifact"]["byteSize"])
        self.assertNotIn("providerPath", json.dumps(result))
        with mock.patch.object(self.client, "_request", return_value={"isSuccess": True}):
            self.client.execute("inspect", {"connectionId": "conn-1", "retainedArtifactId": "recovered-artifact"})

    def test_graph_status_wrong_scope_does_not_recover_artifact(self):
        invocation = "4" * 64
        self.client._graph_bindings["acquire"] = {"connectionId": "conn-1", "tenantId": "tenant",
                                                   "scopeId": "scope-status", "invocationRef": invocation,
                                                   "submitted": True, "statusTerminal": False}
        response = {"contractVersion": 1, "httpStatus": 200, "invocationRef": invocation, "status": {"contractVersion": 1, "status": "Completed",
            "projection": {"tenantId": "another-tenant", "scopeId": "scope-status", "jobs": [{"artifacts": [{"payloadSchemaId": "external-media.retained-handle.v1",
                "artifactId": "cross-account-artifact", "contentHash": "sha256:bad", "byteSize": 1}]}]},
            "nextCursor": {"scope": {"tenantId": "another-tenant", "scopeId": "scope-status"}}}}
        with mock.patch.object(self.client, "_request", return_value=response):
            result = self.client.execute("graphStatus", {"graphKind": "acquire"})
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["graph_binding_mismatch"], result["reasonCodes"])
        self.assertNotIn("graphNextCursor", result)
        self.assertNotIn("retainedArtifactId", result)
        with self.assertRaisesRegex(DriveClientError, "unknown_artifact_reference"):
            self.client.execute("inspect", {"connectionId": "conn-1", "retainedArtifactId": "cross-account-artifact"})

    def test_graph_status_failed_terminal_never_recovers_retained_handle(self):
        for terminal_status in ("Failed", "Cancelled", "CompletedWithFailures"):
            with self.subTest(terminal_status=terminal_status):
                invocation = "5" * 64
                client = DriveClient(self.client.config, self.contracts.name)
                client._graph_bindings["acquire"] = {
                    "connectionId": "conn-1", "tenantId": "tenant", "scopeId": "scope-status",
                    "invocationRef": invocation, "submitted": True, "statusTerminal": False,
                }
                response = {
                    "contractVersion": 1, "httpStatus": 200, "invocationRef": invocation,
                    "status": {
                        "contractVersion": 1, "status": terminal_status,
                        "projection": {
                            "tenantId": "tenant", "scopeId": "scope-status",
                            "jobs": [{"currentState": "failed", "artifacts": [{
                                "payloadSchemaId": "external-media.retained-handle.v1",
                                "artifactId": "must-not-recover", "contentHash": "sha256:bad", "byteSize": 1,
                            }]}],
                        },
                        "nextCursor": {"scope": {"tenantId": "tenant", "scopeId": "scope-status"}},
                    },
                }
                with mock.patch.object(client, "_request", return_value=response):
                    result = client.execute("graphStatus", {"graphKind": "acquire"})
                self.assertFalse(result["isSuccess"])
                self.assertNotIn("retainedArtifactId", result)
                self.assertNotIn("must-not-recover", client._artifact_ids.get("conn-1", set()))

    def test_wrong_scope_failed_status_cannot_settle_ticket(self):
        invocation = "6" * 64
        client = DriveClient(self.client.config, self.contracts.name)
        client._graph_bindings["browse"] = {
            "connectionId": "conn-1", "tenantId": "tenant", "scopeId": "scope-status",
            "invocationRef": invocation, "submitted": True, "statusTerminal": False,
            "requestBody": {"connectionId": "conn-1", "locationKind": "my_drive_root"},
        }
        response = {
            "contractVersion": 1, "httpStatus": 200, "invocationRef": invocation,
            "status": {
                "contractVersion": 1, "status": "Failed",
                "projection": {
                    "tenantId": "attacker-tenant", "scopeId": "scope-status",
                    "jobs": [{"currentState": "failed", "artifacts": []}],
                },
                "nextCursor": {"scope": {"tenantId": "attacker-tenant", "scopeId": "scope-status"}},
            },
        }
        with mock.patch.object(client, "_request", return_value=response):
            result = client.execute("graphStatus", {"graphKind": "browse"})
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["graph_binding_mismatch"], result["reasonCodes"])
        self.assertTrue(client._graph_bindings["browse"]["submitted"])
        self.assertFalse(client._graph_bindings["browse"]["statusTerminal"])
        with self.assertRaisesRegex(DriveClientError, "graph_reconciliation_required"):
            client.execute("graphPrepareBrowse", {
                "connectionId": "conn-1", "locationKind": "my_drive_root",
            })


if __name__ == "__main__":
    unittest.main()

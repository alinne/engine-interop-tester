"""Scripted graph replies over pinned local TLS. Engine execution and file opening need separate proof."""
from collections import deque
import hashlib
import json
import unittest

import test_drive_read_transport as transport
import test_frame_check as frames


CAPTURED = "2026-11-19T20:00:00Z"
PRIVATE = {"metadata": {"resourceKey": "private-canary", "driveId": "private-canary"}}


class GraphJourneys(unittest.TestCase):
    def setUp(self):
        # Compose the existing frame endpoint, without collecting its tests twice.
        self.frame = frames.FrameCheckTests()
        self.addCleanup(self.frame.doCleanups)
        self.frame.setUp()
        self.case, _ = self.frame._frame_server()
        self.case.client._clear_connection_bindings()
        self.pending = deque()
        self.bodies = []
        self.history = []
        outer = self

        class ScriptedGraph(self.case.srv.RequestHandlerClass):
            def transfer(self):
                if not outer.pending:
                    return super().transfer()
                name, expected, reply = outer.pending.popleft()
                path = self.path.split("?", 1)[0]
                self.server.calls.append(path)
                outer.assertEqual(expected, path)
                outer.assertEqual(transport.OPS[name]["method"], self.command)
                outer.assertEqual("Bearer fixture-token", self.headers.get("Authorization"))
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                outer.bodies.append(json.loads(body) if body else None)
                data = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)
                self.close_connection = True

        self.case.srv.RequestHandlerClass = ScriptedGraph
        self.post, self.bridge, _ = self.case.read_bridge("normal", acquire=False)
        self.queue("connections", {"connections": [transport.ready_connection(c) for c in ("conn-1", "conn-2")],
                                   "capturedAtUtc": CAPTURED})
        self.assertTrue(self.post("connections", {})["isSuccess"])

    def queue(self, name, reply, **ticket):
        path = transport.route(name).format(tenantId="tenant", **ticket)
        self.pending.append((name, path, reply))

    def page(self, index, location, *, folders=(), files=(), token=None):
        ticket = dict(scopeId=f"scope-page-{index}", invocationRef=str(index) * 64,
                      graphHash="a" * 64, rootJobId=f"job-{index}")
        page = dict(isSuccess=True, collections=list(folders), assets=list(files))
        if token:
            page["continuationToken"] = token
        output = {"isSuccess": True, "connectionId": "conn-1", "result": page}
        self.queue("graphPrepareBrowse", {**ticket, "expiresUtc": CAPTURED}, **ticket)
        self.queue("graphSubmitBrowse", {**ticket, "status": "Completed", "output": output}, **ticket)
        prep = self.post("graphPrepareBrowse", {"connectionId": "conn-1", **location})
        self.assertTrue(prep["isSuccess"], prep.get("reasonCodes"))
        result = self.post("graphSubmitBrowse", {
            "graphKind": "browse", "connectionId": "conn-1",
            "graphScopeId": prep["scopeId"], "graphInvocationRef": prep["invocationRef"],
        })
        self.assertTrue(result["isSuccess"], result.get("reasonCodes"))
        self.assertFalse(self.pending)
        self.assertEqual([{"connectionId": "conn-1", "location": location}] * 2, self.bodies[-2:])
        self.assertNotIn("private-canary", json.dumps(result))
        return result

    def refuse_other_account(self, action, payload, reason):
        before = self.case.srv.calls.copy()
        with self.assertRaisesRegex(transport.engine.DriveClientError, f"^{reason}$"):
            self.case.client.execute(action, {**payload, "connectionId": "conn-2"})
        self.assertEqual(before, self.case.srv.calls)

    def select(self, kind, extension):
        root = {"locationKind": kind}
        empty = self.page(1, root, token="next-drive")
        self.assertFalse(empty.get("collections") or empty.get("assets"))
        location = {**root, "continuationToken": empty["continuationToken"]}
        self.refuse_other_account("graphPrepareBrowse", location, "continuation_token_scope_mismatch")
        folder = dict(collectionId="cloud-selection:folder", kind="folder", displayName="Folder", **PRIVATE)
        if kind == "shared_drives":
            drive = dict(collectionId="cloud-selection:drive", kind="shared_drive", displayName="Archive", **PRIVATE)
            drives = self.page(2, location, folders=[drive])
            location = dict(locationKind="shared_drive", locationRef=drives["collections"][0]["collectionId"])
            self.refuse_other_account("graphPrepareBrowse", location, "browse_location_invalid")
            folders = self.page(3, location, folders=[folder])
        else:
            folders = self.page(2, location, folders=[folder])
        folder_location = dict(locationKind="folder", locationRef=folders["collections"][0]["collectionId"])
        self.refuse_other_account("graphPrepareBrowse", folder_location, "browse_location_invalid")
        # Identical display names must never turn a second-page choice into a first-page download.
        file = dict(displayName=f"fixture.{extension}", **PRIVATE,
                    mimeType="application/x-iso9660-image" if extension == "iso" else "application/dicom")
        first = self.page(4, folder_location, files=[dict(file, assetId="cloud-selection:decoy")], token="next-file")
        second = self.page(5, {**folder_location, "continuationToken": first["continuationToken"]},
                           files=[dict(file, assetId="cloud-selection:fixture")])
        self.assertEqual(first["assets"][0]["displayName"], second["assets"][0]["displayName"])
        request = self.frame.fixture._acquisition()
        request["selectionRef"] = second["assets"][0]["assetId"]
        request["publication"].update(fileName=file["displayName"],
                                      allowedPurposes=["storage", "drive-diagnostics.inspect", "production"])
        self.assertEqual("cloud-selection:fixture", request["selectionRef"])
        self.refuse_other_account("graphPrepareAcquire", request, "unknown_selection_reference")
        return request

    def acquire(self, request):
        ticket = dict(scopeId="scope-status", invocationRef="6" * 64, graphHash="a" * 64, rootJobId="job-1")
        handle = dict(payloadSchemaId="external-media.retained-handle.v1", artifactId="artifact-1",
                      hashAlgorithm="sha256", contentHash=hashlib.sha256(transport.PAYLOAD).hexdigest(),
                      byteSize=len(transport.PAYLOAD))
        status = dict(contractVersion=1, status="Completed", nextCursor=frames.fixtures.observation_cursor("scope-status"),
                      projection=frames.fixtures.observation_projection("scope-status", state="succeeded",
                                                                         artifacts=[handle]))
        self.queue("graphPrepareAcquire", {**ticket, "expiresUtc": CAPTURED}, **ticket)
        self.queue("graphSubmitAcquire", {**ticket, "status": "Completed", "output": {"artifactId": "artifact-1"}},
                   **ticket)
        self.queue("graphStatus", dict(contractVersion=1, invocationRef=ticket["invocationRef"], status=status), **ticket)
        self.assertTrue(self.post("graphPrepareAcquire", request)["isSuccess"])
        self.assertTrue(self.post("graphSubmitAcquire", {"graphKind": "acquire"})["isSuccess"])
        observed = self.post("graphStatus", {"graphKind": "acquire"})["retainedArtifact"]
        self.assertFalse(self.pending)
        self.assertEqual(self.bodies[-3], self.bodies[-2])
        self.assertEqual("cloud-selection:fixture", self.bodies[-3]["selectionRef"])
        self.assertEqual("conn-1", self.bodies[-3]["connectionId"])
        for key in ("byteSize", "contentHash", "artifactId"):
            self.assertEqual(handle[key], observed[key])
        return handle

    def read(self, action, payload, *, cancel=False):
        active = {"readId": self.post(action + "Begin", payload)["readId"]}
        try:
            if cancel:
                self.case.wait_ui_read(self.post, active, terminal=False)
                self.assertEqual({"state": "stopping"}, self.post("verifiedReadCancel", active))
            result = self.case.wait_ui_read(self.post, active)
            self.assertIsNone(self.bridge.current_read)
            self.assertIsNone(self.case.client._active_read)
            if cancel:
                self.post("verifiedReadProgress", active, status=404)
            return result
        finally:
            if cancel:
                self.case.srv.advance.set()

    def verify_and_recover(self, handle):
        target = {**self.case.target, "purpose": "drive-diagnostics.inspect"}
        server = self.case.srv

        def verified():
            server.mode = "normal"
            result = self.read("verifiedRead", target)
            self.assertTrue(result["isSuccess"])
            self.assertEqual(handle["contentHash"], result["contentSha256"])
            self.assertEqual(handle["byteSize"], result["verifiedBytesRead"])
            self.assertEqual("graphContent", result["sourceBinding"])
            self.assertFalse(result["acquisitionRevisionVerified"])
            self.assertFalse(result["openVerified"])

        verified()
        for mode, reason in (("corrupt", "integrity_mismatch"), ("revoked", "inspection_failed"),
                             ("changed", "source_changed"), ("partial", "incomplete"), ("cancel", "cancelled")):
            # The endpoint counts pre/post inspections within one read.
            self.history.extend(server.calls)
            server.calls.clear()
            server.mode = mode
            failed = self.read("verifiedRead", target, cancel=mode == "cancel")
            self.case.assert_refused(failed)
            self.assertEqual(["engine_verified_read_" + reason], failed["reasonCodes"])
            if mode in ("revoked", "changed"):
                self.assertEqual([transport.route(n) for n in ("inspect", "verifiedRead", "inspect")], server.calls)
            self.assert_catalog_blocked()
            verified()

    def assert_catalog_blocked(self):
        calls = self.case.srv.calls.copy()
        self.assertFalse(self.post("dicomCatalog", self.case.target)["isSuccess"])
        self.assertEqual(calls, self.case.srv.calls)

    def traverse(self, kind, extension):
        handle = self.acquire(self.select(kind, extension))
        self.verify_and_recover(handle)
        if extension == "iso":
            frame = self.read("dicomFrame", self.case.target)
            self.assertEqual("graphContent", frame["sourceBinding"])
            self.assertTrue(frame["frameDeliveryVerified"])
            self.assertFalse(frame["openVerified"])
            self.assertFalse(frame["displayVerified"])
        record = self.frame.fixture._inspection()
        del record["httpStatus"]
        self.queue("release", {**record, "state": "Tombstoned", "revision": record["revision"] + 1})
        release = {**self.case.target, "purpose": "cleanup", "idempotencyKey": "cleanup-1"}
        self.assertTrue(self.post("release", release)["isSuccess"])
        self.assertFalse(self.pending)
        self.assert_catalog_blocked()
        forbidden = ["browse", "acquire"]
        if extension == "dcm":
            forbidden.extend(["dicomFrame", "dicomCatalog"])
        for name in forbidden:
            self.assertNotIn(transport.route(name), self.history + self.case.srv.calls)

    def test_my_drive_iso(self):
        self.traverse("my_drive_root", "iso")

    def test_my_drive_dicom(self):
        self.traverse("my_drive_root", "dcm")

    def test_shared_with_me_iso(self):
        self.traverse("shared_with_me", "iso")

    def test_shared_with_me_dicom(self):
        self.traverse("shared_with_me", "dcm")

    def test_shared_drives_iso(self):
        self.traverse("shared_drives", "iso")

    def test_shared_drives_dicom(self):
        self.traverse("shared_drives", "dcm")

"""Two isolated views share one real loopback session and a synthetic TLS endpoint."""
import json
from pathlib import Path
import subprocess
import unittest
from unittest import mock

import test_drive_read_transport as transport


class ReplacementAccount(transport.Handler):
    """Only the second connection can select and acquire the replacement file."""

    def transfer(self):
        path = self.path.split("?", 1)[0]
        if path not in (transport.route("browse"), transport.route("acquire")):
            return super().transfer()
        self.server.calls.append(path)
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if (self.command != "POST" or self.headers.get("Authorization") != "Bearer fixture-token"
                or request["connectionId"] != "conn-2"):
            raise AssertionError("unexpected account")
        selection = "cloud-selection:replacement"
        if path == transport.route("browse"):
            if request["location"] != {"locationKind": "shared_with_me"}:
                raise AssertionError("unexpected location")
            asset = {"assetId": selection, "displayName": "replacement.dcm", "mimeType": "application/dicom"}
            reply = {"isSuccess": True, "connectionId": "conn-2",
                     "result": {"isSuccess": True, "assets": [asset], "collections": []}}
        else:
            if request["selectionRef"] != selection or request["artifactId"] != {"value": "artifact-2"}:
                raise AssertionError("stale acquisition")
            record = transport.fixtures.OptionalDriveCapabilityTests._inspection()
            record.pop("httpStatus")
            record.update(tenantId={"value": "tenant"}, artifactId={"value": "artifact-2"},
                          metadata=transport.fixtures.drive_provenance(selection, "conn-2"))
            reply = {"isSuccess": True, "publication": {"record": record}}
        data = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True


class AccountHandoffTests(unittest.TestCase):
    def test_signout_between_verified_read_and_render(self):
        self._switch("rotated")

    def test_lost_signout_check_withholds_inflight_success(self):
        self._switch("unavailable")

    def test_missing_signout_body_after_rotation_requires_reload(self):
        self._switch("lost-body")

    def test_missing_signout_reply_after_rotation_requires_reload(self):
        self._switch("lost-reply")

    def test_missing_signout_reply_and_revalidation_require_reload(self):
        self._switch("lost-both")

    def test_focus_check_precedes_render_without_broadcast(self):
        self._switch("focus")

    def test_history_restore_precedes_render_without_broadcast(self):
        self._switch("restore")

    def test_late_unchanged_session_cannot_settle_another_check(self):
        self._switch("overlap")

    def _switch(self, mode):
        case = transport.DriveReadTransport()
        case.server_tls, case.client_tls, case.pin = transport.contexts()
        case.addCleanup = self.addCleanup
        case.setUp()
        _, bridge, _ = case.read_bridge("progress")
        case.srv.RequestHandlerClass = ReplacementAccount
        dispatch = bridge.can_dispatch
        workers = []

        def observe_dispatch():
            # Release the TLS body only once the actual bridge refused dispatch.
            allowed = dispatch()
            if not allowed and case.srv.entered.is_set():
                workers.append(bridge.current_read.worker)
                case.srv.advance.set()
            return allowed

        acquisition = case.fixture._acquisition()
        acquisition.update(connectionId="conn-2", artifactId="artifact-2", selectionRef="cloud-selection:replacement")
        acquisition["publication"].update(fileName="replacement.dcm", idempotencyKey="second-attempt")
        with mock.patch.object(bridge, "can_dispatch", observe_dispatch):
            result = subprocess.run(
                ["node", str(Path(__file__).with_name("account_handoff.js")), str(bridge.server_port), mode],
                input=json.dumps({"next": acquisition, "original": {
                    "artifactId": "artifact-1", "contentHash": case.client._source_receipts["artifact-1"].digest,
                    "byteSize": len(transport.PAYLOAD),
                }}), capture_output=True, text=True, timeout=15)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual("handoff complete", result.stdout.strip())
        self.assertEqual(1, len(workers))
        self.assertFalse(workers[0].is_alive())
        self.assertIsNone(bridge.current_read)
        self.assertIsNone(case.client._active_read)
        self.assertEqual({"conn-2"}, case.client._connection_ids)
        self.assertEqual({"conn-2": {"artifact-2"}}, case.client._artifact_ids)
        self.assertEqual({"artifact-2"}, set(case.client._source_receipts))
        self.assertEqual("conn-2", case.client._source_receipts["artifact-2"].connection)
        self.assertEqual([transport.route(name) for name in (
            "inspect", "verifiedRead", "inspect", "start", "status", "connections", "browse", "acquire"
        )], case.srv.calls)

"""Real loopback requests to a synthetic Engine. No Google or medical data."""
from concurrent.futures import ThreadPoolExecutor, wait
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/drive-diagnostics"))
from engine_client import Config, DriveClient, DriveClientError
from server import make_server
import test_drive_optional_capabilities as fixtures


TICKET = {"connectionId": "conn-1", "graphKind": "acquire", "graphScopeId": "scope-status",
          "graphInvocationRef": "6" * 64}
CANCEL = {**TICKET, "idempotencyKey": "stop-1"}
BINDING = {"invocationRef": TICKET["graphInvocationRef"], "scopeId": TICKET["graphScopeId"],
           "rootJobId": "job-1", "graphHash": "a" * 64}


class Peer(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, body))
        if "/prepare/" in self.path:
            reply = {**BINDING, "expiresUtc": "2099-01-01T00:00:00Z"}
        elif self.path.endswith("/cancel"):
            self.server.cancel_received.set()
            self.server.answer_cancel.wait(4)
            reply = self.server.ack
        else:
            self.server.submitting.set()
            self.server.answer_submit.wait(4)
            return self.reply(self.server.submission, slow=self.server.slow_submit_body)
        self.reply(reply)

    def do_GET(self):
        if self.path.endswith("/status"):
            scope = BINDING["scopeId"]
            state = self.server.state
            self.reply({"contractVersion": 1, "invocationRef": self.server.observed_invocation,
                        "status": {"contractVersion": 1, "status": state,
                                   "nextCursor": fixtures.observation_cursor(scope),
                                   "projection": fixtures.observation_projection(scope, state=state.lower())}})
        else:
            self.reply({"isSuccess": True, "padding": "x" * 64}, slow=True)

    def reply(self, value, slow=False):
        data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        try:
            self.end_headers()
            if slow:
                for offset in range(0, len(data), 5):
                    self.wfile.write(data[offset:offset + 5])
                    time.sleep(.04)
            else:
                self.wfile.write(data)
        except OSError:
            pass


class InflightTests(unittest.TestCase):
    def start(self, server):
        thread = threading.Thread(target=server.serve_forever, args=(.02,))
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def setUp(self):
        self.peer = ThreadingHTTPServer(("127.0.0.1", 0), Peer)
        self.peer.daemon_threads = False
        self.peer.calls = []
        self.peer.state = "Cancelled"
        self.peer.observed_invocation = BINDING["invocationRef"]
        job = {"jobId": "job-1"}
        binding = {"job": job, "rootJob": job}
        self.peer.ack = {"operation": "cancel", "schemaVersion": 1,
                         "tree": {"schemaVersion": 1, "rootJob": job, "bindings": [binding]},
                         "rows": [{"binding": binding}]}
        self.peer.submission = {**BINDING, "status": "Cancelled"}
        self.peer.slow_submit_body = False
        for name in ("submitting", "answer_submit", "cancel_received", "answer_cancel"):
            setattr(self.peer, name, threading.Event())
        self.start(self.peer)
        self.client = DriveClient(Config(f"http://127.0.0.1:{self.peer.server_port}", "fixture", "product",
                                         "env", "tenant", "workspace", "consumer", user_id="user"))
        self.client._connection_ids.update({"conn-1", "conn-2"})
        self.client._selection_refs["conn-1"] = {"selection-1"}
        self.bridge = make_server(self.client, 0)
        self.start(self.bridge)
        self.headers = {"Origin": f"http://127.0.0.1:{self.bridge.server_port}", "Content-Type": "application/json"}
        self.request("/")
        self.headers["X-Drive-CSRF"] = self.request("/session")[1]["csrf"]
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.addCleanup(self.pool.shutdown)
        self.addCleanup(self.peer.answer_cancel.set)
        self.addCleanup(self.peer.answer_submit.set)

    def request(self, path, value=None):
        connection = HTTPConnection("127.0.0.1", self.bridge.server_port, timeout=3)
        try:
            connection.request("POST" if value else "GET", path, json.dumps(value) if value else None, self.headers)
            response = connection.getresponse()
            data = response.read()
            if path == "/":
                self.headers["Cookie"] = response.getheader("Set-Cookie").split(";")[0]
                return
            return response.status, json.loads(data)
        finally:
            connection.close()

    def post(self, action, payload):
        return self.request("/action", {"action": action, "payload": payload})

    def submit(self, seconds=60):
        payload = fixtures.OptionalDriveCapabilityTests._acquisition()
        payload["maximumDurationSeconds"] = seconds
        self.assertTrue(self.post("graphPrepareAcquire", payload)[1]["isSuccess"])
        future = self.pool.submit(self.post, "graphSubmitAcquire", TICKET)
        self.assertTrue(self.peer.submitting.wait(1))
        return future

    def direct(self, seconds=60, *, ticketed=False):
        payload = {**fixtures.OptionalDriveCapabilityTests._acquisition(), "maximumDurationSeconds": seconds}
        record = {**fixtures.OptionalDriveCapabilityTests._inspection(), "metadata": fixtures.drive_provenance(),
                  "tenantId": {"value": "tenant"}, "artifactId": {"value": "artifact-1"}}
        del record["httpStatus"]
        self.peer.submission = {"isSuccess": True, "publication": {"record": record}}
        if ticketed:
            status, result = self.post("acquireBegin", payload)
            self.assertEqual(200, status)
            self.assertEqual("pending", result["state"])
            wait = {"readId": result["readId"]}
        else:
            wait = self.pool.submit(self.post, "acquire", payload)
        self.assertTrue(self.peer.submitting.wait(1))
        return wait

    def closed(self, ticket):
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            status, reply = self.post("verifiedReadProgress", ticket)
            self.assertEqual(200, status)
            if reply["state"] == "closed":
                return reply["result"]
            time.sleep(.01)
        self.fail("worker did not close")

    def test_account_reset_interrupts_direct_wait_before_peer_replies(self):
        ticket = self.direct(ticketed=True)
        self.client.clear_local_session()
        self.assertEqual({"action": "acquire", "isSuccess": False,
                          "reasonCodes": ["connection_binding_changed"]}, self.closed(ticket))
        self.assertFalse(self.peer.answer_submit.is_set())
        self.assertIsNone(self.client._inline_wait)
        self.assertFalse(self.client._source_receipts)
        self.assertEqual(1, len(self.peer.calls))

    def test_account_reset_interrupts_graph_wait_without_remote_cancel(self):
        submission = self.submit()
        self.client.clear_local_session()
        self.assertTrue(wait([submission], timeout=1).done, "still waiting for the old account")
        self.assertEqual({"action": "graphSubmitAcquire", "isSuccess": False,
                          "reasonCodes": ["connection_binding_changed"]}, submission.result()[1])
        self.assertFalse(self.peer.answer_submit.is_set())
        self.assertFalse(self.peer.cancel_received.is_set())
        self.assertIsNone(self.client._inline_wait)
        self.assertFalse(self.client._graph_bindings or self.client._pending_receipts)
        self.assertEqual(2, len(self.peer.calls))

    def test_reset_after_validation_prevents_direct_dispatch_with_reused_ids(self):
        payload = fixtures.OptionalDriveCapabilityTests._acquisition()
        original = self.client._bound_body

        def switch(action, request):
            validated = original(action, request)
            self.client.clear_local_session()
            self.client._connection_ids.add("conn-1")
            self.client._selection_refs["conn-1"] = {"selection-1"}
            return validated

        self.peer.answer_submit.set()
        with patch.object(self.client, "_bound_body", side_effect=switch):
            result = self.client.execute("acquire", payload)
        self.assertEqual(["connection_binding_changed"], result["reasonCodes"])
        self.assertEqual([], self.peer.calls)

    def test_reset_after_validation_cannot_consume_reprepared_graph(self):
        payload = fixtures.OptionalDriveCapabilityTests._acquisition()
        self.assertTrue(self.client.execute("graphPrepareAcquire", payload)["isSuccess"])
        original = self.client._bound_body

        def switch(action, request, **kwargs):
            validated = original(action, request, **kwargs)
            if action == "graphSubmitAcquire":
                self.client.clear_local_session()
                self.client._connection_ids.add("conn-1")
                self.client._selection_refs["conn-1"] = {"selection-1"}
                self.assertTrue(self.client.execute("graphPrepareAcquire", payload)["isSuccess"])
            return validated

        self.peer.answer_submit.set()
        with patch.object(self.client, "_bound_body", side_effect=switch):
            result = self.client.execute("graphSubmitAcquire", TICKET)
        self.assertEqual(["connection_binding_changed"], result["reasonCodes"])
        self.assertFalse(self.client._graph_bindings["acquire"]["submitted"])
        self.assertFalse(self.client._pending_receipts)
        self.assertFalse(self.peer.submitting.is_set())
        self.assertEqual(2, len(self.peer.calls))

    def test_busy_acquisition_cannot_consume_prepared_graph(self):
        payload = fixtures.OptionalDriveCapabilityTests._acquisition()
        self.assertTrue(self.client.execute("graphPrepareAcquire", payload)["isSuccess"])
        self.direct(ticketed=True)
        with self.assertRaisesRegex(DriveClientError, "graph_submit_unavailable"):
            self.client.execute("graphSubmitAcquire", TICKET)
        self.assertFalse(self.client._graph_bindings["acquire"]["submitted"])
        self.assertFalse(self.client._pending_receipts)
        self.assertEqual(2, len(self.peer.calls))

    def test_reset_cannot_spend_the_new_accounts_browse_ticket(self):
        payload = {"connectionId": "conn-1", "locationKind": "shared_with_me"}
        ticket = {**TICKET, "graphKind": "browse"}
        self.assertTrue(self.client.execute("graphPrepareBrowse", payload)["isSuccess"])
        original = self.client._bound_body

        def switch(action, request, **kwargs):
            validated = original(action, request, **kwargs)
            if action == "graphSubmitBrowse":
                self.client.clear_local_session()
                self.client._connection_ids.add("conn-1")
                self.assertTrue(self.client.execute("graphPrepareBrowse", payload)["isSuccess"])
            return validated

        self.peer.answer_submit.set()
        with patch.object(self.client, "_bound_body", side_effect=switch):
            result = self.client.execute("graphSubmitBrowse", ticket)
        self.assertEqual(["connection_binding_changed"], result["reasonCodes"])
        self.assertFalse(self.client._graph_bindings["browse"]["submitted"])
        self.assertFalse(self.peer.submitting.is_set())
        self.assertEqual(2, len(self.peer.calls))

    def test_reset_refuses_stale_browse_or_prepare_without_losing_new_cursor(self):
        account = {"connectionId": "conn-1", "locationKind": "my_drive_root"}
        acquisition = fixtures.OptionalDriveCapabilityTests._acquisition()
        page = {"isSuccess": True, "assets": [], "collections": [], "continuationToken": "next"}
        original = self.client._bound_body
        for name, payload in (("browse", account), ("graphPrepareBrowse", account),
                              ("graphPrepareAcquire", acquisition)):
            with self.subTest(action=name), patch.object(self.client, "_request", return_value=page) as transport:
                switched = False

                def switch(action, request, **kwargs):
                    nonlocal switched
                    validated = original(action, request, **kwargs)
                    if action == name and not switched:
                        switched = True
                        self.client.clear_local_session()
                        self.client._connection_ids.add("conn-1")
                        self.client._selection_refs["conn-1"] = {"selection-1"}
                        self.assertTrue(self.client.execute("browse", account)["isSuccess"])
                    return validated

                with patch.object(self.client, "_bound_body", side_effect=switch):
                    result = self.client.execute(name, payload)
                self.assertEqual(["connection_binding_changed"], result["reasonCodes"])
                self.assertEqual(1, transport.call_count)
                self.assertEqual("next", self.client._browse_chain.cursor)

    def test_direct_wait_honors_transfer_time_and_preserves_publication_identity(self):
        self.client.timeout = .2
        wait = self.direct(seconds=2)
        self.assertFalse(self.peer.answer_submit.wait(.35))
        self.assertFalse(wait.done(), "inline transfer expired at the short control timeout")
        self.assertEqual(409, self.post("graphCancel", CANCEL)[0])
        self.peer.answer_submit.set()
        result = wait.result(1)[1]
        self.assertTrue(result["isSuccess"], result)
        self.assertEqual("artifact-1", result["retainedArtifactId"])
        receipt = self.client._source_receipts["artifact-1"]
        self.assertTrue(receipt.publication_revision)
        self.assertEqual((9007199254740993, 13), (receipt.revision, receipt.size))
        self.assertEqual(fixtures.OptionalDriveCapabilityTests._inspection()["contentSha256"], receipt.digest)
        self.assertEqual(1, len(self.peer.calls))

    def test_direct_body_still_has_short_deadline(self):
        self.client.timeout = .2
        self.peer.slow_submit_body = True
        wait = self.direct()
        self.peer.answer_submit.set()
        self.assertEqual(["engine_request_timeout"], wait.result(1)[1]["reasonCodes"])
        self.assertFalse(self.client._source_receipts)
        self.assertIsNone(self.client._inline_wait)

    def test_direct_deadline_never_replays_or_publishes_a_late_reply(self):
        self.client.timeout = .2
        wait = self.direct(seconds=1)
        self.assertFalse(self.peer.answer_submit.wait(.4))
        self.assertFalse(wait.done())
        self.assertEqual(["engine_request_timeout"], wait.result(2)[1]["reasonCodes"])
        self.peer.answer_submit.set()
        self.assertFalse(self.client._source_receipts)
        self.assertIsNone(self.client._inline_wait)
        self.assertEqual(1, len(self.peer.calls))

    def test_direct_ticket_exposes_only_bound_receipt_after_join(self):
        self.client.timeout = .2
        ticket = self.direct(ticketed=True)
        self.assertFalse(self.peer.answer_submit.wait(.35))
        self.assertEqual({"state": "pending", "bytesRead": 0, "totalBytes": 0},
                         self.post("verifiedReadProgress", ticket)[1])
        self.assertEqual(409, self.post("connections", {})[0])
        self.assertEqual(409, self.post("graphCancel", CANCEL)[0])
        self.peer.answer_submit.set()
        receipt = self.closed(ticket)
        self.assertEqual({"action": "acquire", "isSuccess": True, "reasonCodes": [],
                          "retainedArtifactId": "artifact-1", "byteSize": 13,
                          "contentSha256": fixtures.OptionalDriveCapabilityTests._inspection()["contentSha256"]},
                         receipt)
        self.assertEqual(404, self.post("verifiedReadProgress", ticket)[0])
        self.assertEqual(1, len(self.peer.calls))
        self.assertNotIn("readId", self.peer.calls[0][1])
        self.assertEqual(9007199254740993, self.client._source_receipts["artifact-1"].revision)

    def test_direct_stop_interrupts_only_the_matching_wait_without_remote_success(self):
        ticket = self.direct(ticketed=True)
        self.assertEqual(404, self.post("verifiedReadCancel", {"readId": "0" * 32})[0])
        self.assertEqual("pending", self.post("verifiedReadProgress", ticket)[1]["state"])
        self.assertEqual({"state": "stopping"}, self.post("verifiedReadCancel", ticket)[1])
        self.assertEqual({"action": "acquire", "isSuccess": False, "reasonCodes": ["engine_request_interrupted"]},
                         self.closed(ticket))
        self.peer.answer_submit.set()
        self.assertIsNone(self.client._inline_wait)
        self.assertFalse(self.client._source_receipts)
        self.assertFalse(self.client._pending_receipts)
        self.assertEqual(1, len(self.peer.calls))

    def test_direct_ticket_refuses_unknown_selection_and_wrong_publication(self):
        self.assertEqual(400, self.post("acquireBegin", {})[0])
        payload = {**fixtures.OptionalDriveCapabilityTests._acquisition(), "selectionRef": "other"}
        started = self.post("acquireBegin", payload)[1]
        result = self.closed({"readId": started["readId"]})
        self.assertEqual(["unknown_selection_reference"], result["reasonCodes"])
        self.assertFalse(self.peer.calls)
        ticket = self.direct(ticketed=True)
        self.peer.submission["publication"]["record"]["artifactId"] = {"value": "other"}
        self.peer.answer_submit.set()
        result = self.closed(ticket)
        self.assertFalse(result["isSuccess"])
        self.assertNotIn("retainedArtifactId", result)
        self.assertFalse(self.client._source_receipts)

    def test_direct_ticket_filters_provider_text_but_keeps_source_change(self):
        ticket = self.direct(ticketed=True)
        self.peer.submission = {"isSuccess": False, "publication": {}, "reasonCodes": [
            "fixture_private_identifier", "cloud_download_source_changed", "arbitrary:123"]}
        self.peer.answer_submit.set()
        self.assertEqual({"action": "acquire", "isSuccess": False,
                          "reasonCodes": ["cloud_download_source_changed"]}, self.closed(ticket))
        self.assertFalse(self.client._source_receipts)

    def test_direct_ticket_refuses_imprecise_limits_before_dispatch(self):
        self.peer.answer_submit.set()
        for limit in ("9007199254740993", "1_000", "1.5", "-1", "0"):
            payload = {**fixtures.OptionalDriveCapabilityTests._acquisition(), "maximumBytes": limit}
            started = self.post("acquireBegin", payload)[1]
            self.assertEqual(["maximum_bytes_invalid"], self.closed({"readId": started["readId"]})["reasonCodes"])
        self.assertFalse(self.peer.calls)

    def test_shutdown_joins_direct_worker_without_consuming_a_receipt(self):
        self.direct(ticketed=True)
        self.bridge.shutdown()
        self.bridge.server_close()
        self.assertIsNone(self.bridge.current_read)
        self.assertIsNone(self.client._inline_wait)
        self.assertFalse(self.client._source_receipts)
        self.assertEqual(1, len(self.peer.calls))

    def test_only_matching_cancel_can_overlap_and_ack_cannot_settle_the_submit(self):
        submit = self.submit()
        self.assertEqual(409, self.post("connections", {})[0])
        self.assertEqual(409, self.post("graphStatus", TICKET)[0])
        self.assertEqual(409, self.post("graphSubmitAcquire", TICKET)[0])
        for change in ({"connectionId": "conn-2"}, {"graphKind": "browse"}, {"graphScopeId": "other"},
                       {"graphInvocationRef": "5" * 64}, {"idempotencyKey": " "}, {"explicitRetry": True}):
            with self.subTest(change=change):
                self.assertFalse(self.post("graphCancel", {**CANCEL, **change})[1]["isSuccess"])
        self.assertFalse(self.post("graphCancel", {"graphKind": "acquire", "idempotencyKey": "stop"})[1]["isSuccess"])
        self.assertEqual(2, len(self.peer.calls))
        self.peer.answer_cancel.set()
        self.assertTrue(self.post("graphCancel", CANCEL)[1]["isSuccess"])
        self.assertFalse(self.post("graphCancel", {**CANCEL, "idempotencyKey": "second"})[1]["isSuccess"])
        self.assertFalse(submit.done())
        self.assertEqual(3, len(self.peer.calls))
        self.assertEqual(("/engine/v1/graph-jobs/tenants/tenant/scopes/scope-status/invocations/"
                          + TICKET["graphInvocationRef"] + "/cancel", {"idempotencyKey": "stop-1"}), self.peer.calls[-1])
        self.assertIn("artifact-1", self.client._pending_receipts)
        self.assertFalse(self.client._graph_bindings["acquire"]["statusTerminal"])
        self.peer.answer_submit.set()
        self.assertFalse(submit.result(2)[1]["isSuccess"])
        status = self.post("graphStatus", TICKET)[1]
        self.assertFalse(status["isSuccess"])
        self.assertTrue(self.client._graph_bindings["acquire"]["statusTerminal"])
        self.assertFalse(self.client._source_receipts)
        self.assertFalse(self.client._pending_receipts)
        self.assertFalse(self.post("graphSubmitAcquire", TICKET)[1]["isSuccess"])
        self.assertEqual(3, len(self.peer.calls))

    def test_late_cancel_cannot_overlap_a_new_account(self):
        submit = self.submit()
        cancel = self.pool.submit(self.post, "graphCancel", CANCEL)
        self.assertTrue(self.peer.cancel_received.wait(1))
        self.peer.answer_submit.set()
        self.assertFalse(submit.result(2)[1]["isSuccess"])
        self.assertEqual(409, self.post("connections", {})[0])
        self.assertEqual(409, self.post("graphCancel", CANCEL)[0])
        self.peer.answer_cancel.set()
        self.assertTrue(cancel.result(2)[1]["isSuccess"])
        self.assertFalse(self.post("graphCancel", {**CANCEL, "idempotencyKey": "again"})[1]["isSuccess"])
        self.assertEqual(3, len(self.peer.calls))
        self.assertEqual(200, self.post("graphStatus", TICKET)[0])
        self.assertFalse(self.post("graphCancel", CANCEL)[1]["isSuccess"])
        self.assertEqual(3, len(self.peer.calls))

    def test_ack_before_success_cannot_publish_or_cancel_twice(self):
        self.peer.submission = {**BINDING, "status": "Completed", "output": {"artifactId": "artifact-1"}}
        submit = self.submit()
        self.peer.answer_cancel.set()
        ack = self.post("graphCancel", CANCEL)[1]
        self.assertTrue(ack["isSuccess"])
        self.assertNotIn("tree", ack)
        self.peer.answer_submit.set()
        result = submit.result(2)[1]
        self.assertEqual(["graph_reconciliation_required"], result["reasonCodes"])
        self.assertNotIn("retainedArtifactId", result)
        self.assertIn("artifact-1", self.client._pending_receipts)
        self.assertFalse(self.post("graphCancel", CANCEL)[1]["isSuccess"])
        self.assertEqual(3, len(self.peer.calls))
        self.assertFalse(self.post("graphStatus", TICKET)[1]["isSuccess"])
        self.assertFalse(self.client._pending_receipts)
        self.assertFalse(self.client._source_receipts)

    def test_only_bound_running_status_rearms_a_cancel_request(self):
        submit = self.submit()
        self.peer.answer_cancel.set()
        self.assertTrue(self.post("graphCancel", CANCEL)[1]["isSuccess"])
        self.peer.answer_submit.set()
        self.assertFalse(submit.result(2)[1]["isSuccess"])
        self.peer.state = "Running"
        self.peer.observed_invocation = "5" * 64
        self.assertFalse(self.post("graphStatus", TICKET)[1]["isSuccess"])
        self.assertFalse(self.post("graphCancel", CANCEL)[1]["isSuccess"])
        self.assertEqual(3, len(self.peer.calls))
        self.peer.observed_invocation = BINDING["invocationRef"]
        self.assertTrue(self.post("graphStatus", TICKET)[1]["isSuccess"])
        self.assertTrue(self.post("graphCancel", {**CANCEL, "idempotencyKey": "retry"})[1]["isSuccess"])
        self.assertEqual(4, len(self.peer.calls))
        self.assertIn("artifact-1", self.client._pending_receipts)

    def test_json_deadline_includes_a_trickling_body_after_headers(self):
        self.client.timeout = .2
        with self.assertRaisesRegex(DriveClientError, "^engine_request_timeout$"):
            self.client._request("GET", "/slow", query={}, body=None)

    def test_inline_submit_response_body_has_its_own_short_deadline(self):
        self.peer.slow_submit_body = True
        self.client.timeout = .2
        submit = self.submit()
        self.peer.answer_submit.set()
        self.assertEqual(["engine_request_timeout"], submit.result(1)[1]["reasonCodes"])
        self.assertIn("artifact-1", self.client._pending_receipts)

    def test_expired_transfer_requires_status_before_retry(self):
        self.client.timeout = .2
        submit = self.submit(seconds=1)
        self.assertEqual(["engine_request_timeout"], submit.result(2)[1]["reasonCodes"])
        self.assertIn("artifact-1", self.client._pending_receipts)
        self.assertFalse(self.post("graphSubmitAcquire", TICKET)[1]["isSuccess"])
        self.assertEqual(2, len(self.peer.calls))
        self.peer.answer_submit.set()
        self.assertFalse(self.post("graphStatus", TICKET)[1]["isSuccess"])
        self.assertFalse(self.client._pending_receipts)

    def test_cancel_timeout_and_late_submit_success_stay_unresolved(self):
        self.peer.submission = {**BINDING, "status": "Completed", "output": {"artifactId": "artifact-1"}}
        self.client.timeout = .2
        submit = self.submit()
        self.assertEqual(["engine_request_timeout"], self.post("graphCancel", CANCEL)[1]["reasonCodes"])
        self.assertFalse(self.post("graphCancel", CANCEL)[1]["isSuccess"])
        self.peer.answer_submit.set()
        result = submit.result(1)[1]
        self.assertFalse(result["isSuccess"])
        self.assertNotIn("retainedArtifactId", result)
        self.assertIn("artifact-1", self.client._pending_receipts)
        self.assertFalse(self.client._source_receipts)
        self.assertEqual(3, len(self.peer.calls))

    def test_cancel_rejects_foreign_root_even_with_success_flag(self):
        submit = self.submit()
        self.peer.ack["isSuccess"] = True
        self.peer.ack["tree"]["rootJob"]["jobId"] = "another-job"
        self.peer.answer_cancel.set()
        self.assertFalse(self.post("graphCancel", CANCEL)[1]["isSuccess"])
        self.assertFalse(submit.done())

    def test_shutdown_joins_both_local_waits_without_settling_remote_job(self):
        submit = self.submit()
        cancel = self.pool.submit(self.post, "graphCancel", CANCEL)
        self.assertTrue(self.peer.cancel_received.wait(1))
        self.bridge.shutdown()
        self.bridge.server_close()
        for future in (submit, cancel):
            self.assertEqual(["engine_request_interrupted"], future.result(1)[1]["reasonCodes"])
        self.assertIsNone(self.bridge.active)
        self.assertFalse(self.bridge.cancelling)
        self.assertIsNone(self.client._inline_wait)
        self.assertFalse(self.client._source_receipts)
        self.assertIn("artifact-1", self.client._pending_receipts)
        self.assertFalse(self.client._graph_bindings["acquire"]["statusTerminal"])
        self.assertEqual(3, len(self.peer.calls))

    def test_incomplete_requests_are_bounded_and_release_slots(self):
        # Header or body fragments cannot reserve a command or reach Engine.
        self.bridge.input_seconds = .4
        def connect():
            sock = socket.create_connection(("127.0.0.1", self.bridge.server_port), timeout=1)
            self.addCleanup(sock.close)
            return sock
        sockets = [connect() for _ in range(6)]
        for sock in sockets:
            sock.sendall(b"POST /action HTTP/1.0\r\n")
        excess = connect()
        self.assertEqual(b"", excess.recv(1))
        for sock in sockets:
            self.assertNotIn(b"200 OK", sock.recv(512))
        self.assertFalse(self.peer.calls)
        self.assertEqual(200, self.request("/session")[0])

    def test_inline_submit_waits_for_transfer_budget_beyond_control_timeout(self):
        self.client.timeout = .2
        submit = self.submit()
        self.assertFalse(self.peer.answer_submit.wait(.35))
        self.assertFalse(submit.done())
        self.peer.answer_submit.set()
        self.assertIn("Cancelled", submit.result(2)[1]["graphStatuses"])

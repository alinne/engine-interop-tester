"""Real loopback requests to a synthetic Engine. No Google or medical data."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import sys
import threading
import time
import unittest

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

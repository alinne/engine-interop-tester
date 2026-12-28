"""Socket-level conformance checks using synthetic Drive bytes and isolated local TLS."""
from __future__ import annotations

import errno
import hashlib
import http.server
import importlib.util
import json
import os
from pathlib import Path
import select
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock


HERE = Path(__file__).parent
MODULE = HERE.parents[1] / "src" / "drive-diagnostics" / "engine_client.py"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


engine = load("drive_tls_client", MODULE)
fixtures = load("drive_tls_fixtures", HERE / "test_drive_optional_capabilities.py")
PAYLOAD = b"fixture-bytes"
OPS = json.loads(MODULE.with_name("contracts.json").read_text())["operations"]


def ready_connection(connection_id):
    return {"connectionId": connection_id, "providerId": "google-drive",
            "ownerScope": {"tenantId": "tenant", "workspaceId": "workspace", "userId": "fixture-user"},
            "state": "ready", "mode": "user_oauth", "credentialState": "configured", "hasCredentialRef": True}


def route(name):
    return OPS[name]["path"].replace("{artifactId}", "artifact-1")


def contexts():
    # Keep the self-signed fixture and private key in anonymous pipes. Only the
    # isolated client context trusts it. The OS trust store stays unchanged.
    tool = shutil.which("openssl")
    if os.name != "posix" or not Path("/dev/fd").is_dir() or not tool:
        raise unittest.SkipTest("TLS fixture requires POSIX /dev/fd and OpenSSL")
    issued = subprocess.run([tool, "req", "-x509", "-nodes", "-newkey", "ec", "-pkeyopt",
                             "ec_paramgen_curve:P-256", "-subj", "/CN=127.0.0.1", "-addext",
                             "subjectAltName=IP:127.0.0.1,DNS:localhost", "-days", "1", "-keyout", "-", "-out", "-"],
                            capture_output=True, timeout=5, check=True)
    key, sep, tail = issued.stdout.partition(b"-----BEGIN CERTIFICATE-----")
    if not sep or b"PRIVATE KEY" not in key:
        raise RuntimeError("invalid ephemeral certificate")
    cert = sep + tail
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    readers = []
    try:
        for part in (cert, key):
            r, w = os.pipe()
            readers.append(r)
            try:
                if len(part) > 3072 or os.write(w, part) != len(part):
                    raise RuntimeError("fixture write failed")
            finally:
                os.close(w)
        server.load_cert_chain(*(f"/dev/fd/{fd}" for fd in readers))
    finally:
        for fd in readers:
            os.close(fd)
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.load_verify_locations(cadata=cert.decode("ascii"))
    return server, client, hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.decode("ascii"))).hexdigest()


class LocalEndpoint(http.server.HTTPServer):
    def get_request(self):
        raw, addr = super().get_request()
        raw.settimeout(2)
        try:
            if self.mode == "held-handshake":
                # Wait for the client to enter TLS before permitting cancellation.
                if raw.recv(1, socket.MSG_PEEK):
                    self.entered.set()
                    self.done.wait(2)
                raise OSError("test endpoint did not complete TLS")
            if self.mode == "handshake":
                self.entered.set()
                self.done.wait(1.4)
                raise OSError("test endpoint held the handshake")
            return self.context.wrap_socket(raw, server_side=True), addr
        finally:
            raw.close()

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if not isinstance(error, (BrokenPipeError, ConnectionResetError, ssl.SSLError)):
            self.errors.append(type(error).__name__)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.transfer()

    def do_POST(self):
        self.transfer()

    def transfer(self):
        srv = self.server
        mode = srv.mode
        case = fixtures.OptionalDriveCapabilityTests()
        doc = case._inspection()
        doc.pop("httpStatus")
        path = self.path.split("?", 1)[0]
        srv.calls.append(path)
        if self.headers.get("Authorization") != "Bearer fixture-token":
            raise AssertionError("unexpected auth")
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        content = "application/json"
        status = 200
        if self.command == "POST" and path == route("acquire"):
            if json.loads(body)["connectionId"] != "conn-1":
                raise AssertionError("wrong connection")
            item = {**doc, "tenantId": {"value": "tenant"}, "artifactId": {"value": "artifact-1"},
                    "metadata": fixtures.drive_provenance()}
            data = json.dumps({"isSuccess": True, "publication": {"record": item}}).encode()
        elif self.command == "POST" and path == route("start"):
            data = json.dumps({"isSuccess": True, "state": "simulated", "providerId": "google-drive",
                               "status": "pending", "authorizationUrl":
                               "https://accounts.google.com/o/oauth2/v2/auth?state=simulated"}).encode()
        elif self.command == "GET" and path == route("status"):
            if self.path != route("status") + "?state=simulated":
                raise AssertionError("unexpected attempt")
            row = ready_connection("conn-2")
            data = json.dumps({"isSuccess": True, "state": "simulated", "providerId": "google-drive",
                               "status": "connected", "reasonCodes": [], "connection": {
                                   "connectionId": row["connectionId"], "providerId": row["providerId"],
                                   "ownerScope": row["ownerScope"], "credentialState": row["credentialState"],
                                   "signInMode": row["mode"]}}).encode()
        elif self.command == "GET" and path == route("connections"):
            data = json.dumps({"capturedAtUtc": "2026-11-18T12:00:00Z",
                               "connections": [ready_connection("conn-2")]}).encode()
        elif self.command == "POST" and path == route("browse"):
            request = json.loads(body)
            if request["connectionId"] != "conn-2" or request["location"] != {"locationKind": "shared_with_me"}:
                raise AssertionError("unexpected browse scope")
            data = json.dumps({"connectionId": "conn-2", "isSuccess": True,
                               "result": {"isSuccess": True, "collections": [{"collectionId": "folder-2", "kind": "folder"}],
                                          "assets": []}}).encode()
        elif self.command == "POST" and path == route("verify"):
            if json.loads(body) != {"purpose": "diagnostic"}:
                raise AssertionError("unexpected verification request")
            data = json.dumps({"artifactId": doc["artifactId"], "exists": True, "verified": True,
                               "reasonCode": "media_artifact_integrity_verified"}).encode()
        elif self.command == "POST" and path == route("release") and mode == "invalidate":
            self.close_connection = True  # Lose the reply after receiving the request.
            return
        elif self.command == "POST" and path == route("materialize"):
            if json.loads(body) != {"relativeOutputPath": "output/fixture.iso", "purpose": "diagnostic"}:
                raise AssertionError("unexpected materialization request")
            reply = {"artifactId": doc["artifactId"], "sha256": doc["contentSha256"].upper(),
                     "sizeBytes": doc["sizeBytes"], "reasonCode": "media_artifact_integrity_verified"}
            if mode == "materialize-denied":
                status = 403
                reply = {"errorCode": "media_artifact_caller_unavailable", "detail": "private-detail"}
            elif mode == "materialize-wrong-file":
                reply["sha256"] = "0" * 64
            data = json.dumps(reply).encode()
        elif self.command == "GET" and path == route("whoAmI"):
            if body or self.path != path or self.headers["Accept"] != "application/json":
                raise AssertionError("unexpected identity request")
            if self.headers.get("Cache-Control") != "no-store":
                raise AssertionError("identity must be fresh")
            content = "application/json; charset=utf-8"
            data = b'{"tenantId":"tenant","principal":"fixture-private","scopes":["private"]}'
            if mode == "identity-foreign":
                data = b'{"tenantId":"Tenant"}'
            elif mode == "identity-duplicate":
                data = b'{"tenantId":"other","tenan\\u0074Id":"tenant"}'
            elif mode == "identity-unknown":
                data = b'{"tenantId":"tenant","httpStatus":200}'
            elif mode == "identity-missing":
                data = b'{"principal":"fixture-private"}'
            elif mode == "identity-denied":
                status = 403
            elif mode == "identity-media":
                content = "text/html"
            elif mode == "identity-oversized":
                data += b" " * 1048576
        elif self.command == "GET" and path == route("inspect"):
            if ((mode == "drop-before" and srv.calls.count(path) == 1)
                    or (mode == "drop-after" and srv.calls.count(path) == 2)):
                self.close_connection = True
                return
            if srv.calls.count(path) == 2:
                if mode == "changed":
                    doc["revision"] += 1
                if mode == "revoked":
                    status = 403
            data = json.dumps(doc).encode()
        elif self.command == "GET" and path == route("verifiedRead"):
            content = "application/octet-stream"
            data = PAYLOAD if mode != "corrupt" else b"fixture-other"
        elif self.command == "POST" and path == route("dicomCatalog"):
            if json.loads(body) != {"revision": doc["revision"], "sourceSha256": doc["contentSha256"]}:
                raise AssertionError("catalog request identity")
            content = "application/vnd.verified-dicom-catalog.v1+json"
            data = json.dumps(case._catalog_document()).encode()
        else:
            raise AssertionError("unexpected route")
        read = path == route("verifiedRead")
        catalog = path == route("dicomCatalog")
        inspect = path == route("inspect")
        if ((read and mode == "slow-headers") or (catalog and mode == "catalog-headers")
                or (inspect and mode == "inspect-headers")
                or (inspect and mode == "post-headers" and srv.calls.count(path) == 2)):
            self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Finite: ")
            srv.entered.set()
            for _ in range(24):
                if srv.done.wait(0.05):
                    return
                self.wfile.write(b"x")
            self.wfile.write(b"\r\n")
        else:
            self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Type", content)
        self.send_header("Cache-Control", "no-store")
        if mode != "keep-alive":
            self.send_header("Connection", "close")
            self.close_connection = True
        if (read and mode == "encoded") or mode == "identity-encoded":
            self.send_header("Content-Encoding", "gzip")
        if read and mode == "ambiguous":
            self.send_header("Transfer-Encoding", "chunked")
        if (read or catalog) and mode == "range":
            # The bytes and digest still match. A response marked as one
            # fragment of a larger representation cannot prove a full read.
            self.send_header("Content-Range", f"bytes 0-{len(data) - 1}/{len(data) + 1}")
        self.end_headers()
        if mode == "identity-slow" and path == route("whoAmI"):
            self.wfile.write(data[:3])
            srv.entered.set()
            srv.done.wait(1.4)
        elif read and mode == "ambiguous":
            self.wfile.write(b"d\r\n" + data + b"\r\n0\r\n\r\n")
        elif read and mode in {"cancel", "invalidate", "partial", "progress"}:
            self.wfile.write(data[:4])
            srv.entered.set()
            if mode != "partial":
                srv.advance.wait(1.4)
                self.wfile.write(data[4:])
        elif read and mode == "slow-body":
            srv.entered.set()
            for byte in data:
                if srv.done.wait(0.08):
                    return
                self.wfile.write(bytes([byte]))
        else:
            self.wfile.write(data)


class DriveReadTransport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server_tls, cls.client_tls, cls.pin = contexts()

    def setUp(self):
        self.threads = set(threading.enumerate())
        self.srv = srv = LocalEndpoint(("127.0.0.1", 0), Handler)
        srv.context, srv.calls, srv.errors, srv.mode = self.server_tls, [], [], "normal"
        srv.entered, srv.done, srv.advance = threading.Event(), threading.Event(), threading.Event()
        worker = threading.Thread(target=srv.serve_forever, args=(0.01,))
        worker.start()
        def close():
            srv.done.set()
            srv.advance.set()
            srv.shutdown()
            worker.join(3)
            srv.server_close()
            self.assertFalse(worker.is_alive())
            self.assertFalse(srv.errors, srv.errors)
            self.assertFalse(set(threading.enumerate()) - self.threads)
        self.addCleanup(close)
        create = mock.patch.object(ssl, "create_default_context", return_value=self.client_tls)
        create.start()
        self.addCleanup(create.stop)
        self.client = self.make_client(self.pin)
        self.fixture = fixtures.OptionalDriveCapabilityTests()
        self.target = self.fixture._catalog_target()

    def make_client(self, pin, host="127.0.0.1"):
        cfg = engine.Config(f"https://{host}:{self.srv.server_port}", "fixture-token",
                            "product", "env", "tenant", "workspace", "consumer",
                            user_id="fixture-user", certificate_sha256=pin)
        client = engine.DriveClient(cfg, timeout=0.35)
        client._connection_ids = {"conn-1"}
        client._selection_refs["conn-1"] = {"selection-1"}
        return client

    def acquire(self):
        self.assertTrue(self.client.execute("acquire", self.fixture._acquisition())["isSuccess"])
        self.srv.calls.clear()

    def attempt(self, mode, **kwargs):
        self.srv.mode = mode
        return self.client.execute("verifiedRead", self.target, **kwargs)

    def assert_refused(self, result):
        self.assertIs(result["isSuccess"], False)
        self.assertEqual(set(result), {"action", "isSuccess", "reasonCodes"})
        self.assertNotIn("fixture", json.dumps(result))

    def test_complete(self):
        self.acquire()
        result = self.attempt("normal")
        self.assertTrue(result["isSuccess"])
        self.assertEqual(result["verifiedBytesRead"], len(PAYLOAD))
        self.assertEqual(result["contentSha256"], hashlib.sha256(PAYLOAD).hexdigest())
        self.assertTrue(result["diagnosticOnly"])
        self.assertFalse(result["openVerified"])
        self.assertEqual(self.srv.calls, [route("inspect"), route("verifiedRead"), route("inspect")])

    def test_keep_alive(self):
        self.acquire()
        self.assertTrue(self.attempt("keep-alive")["isSuccess"])

    def test_success_status_with_range_cannot_prove_complete_bytes_or_catalog(self):
        with mock.patch.dict(sys.modules):
            load("catalog_cli", MODULE.with_name("catalog_cli.py"))
            for action, expected in (("verifiedRead", ("inspect", "verifiedRead")),
                                     ("dicomCatalog", ("whoAmI", "inspect", "dicomCatalog"))):
                with self.subTest(action=action):
                    self.client = self.make_client(self.pin)
                    self.acquire()
                    self.srv.mode = "range"
                    self.assert_refused(self.client.execute(action, self.target))
                    self.assertEqual([route(name) for name in expected], self.srv.calls)
                    self.assertIsNone(self.client._active_read)

    def test_lost_catalog_inspection_requires_a_bound_reread_before_another_iso_action(self):
        with mock.patch.dict(sys.modules):
            load("catalog_cli", MODULE.with_name("catalog_cli.py"))
            load("frame_check", MODULE.with_name("frame_check.py"))
            for mode, expected in (("drop-before", ("whoAmI", "inspect")),
                                   ("drop-after", ("whoAmI", "inspect", "dicomCatalog", "inspect"))):
                with self.subTest(mode=mode):
                    self.client = self.make_client(self.pin)
                    self.acquire()
                    self.srv.mode = mode
                    failed = self.client.execute("dicomCatalog", self.target)
                    self.assert_refused(failed)
                    self.assertEqual(["catalog_transport_failed"], failed["reasonCodes"])
                    self.assertEqual([route(name) for name in expected], self.srv.calls)
                    self.assertIsNone(self.client._active_read)
                    self.srv.mode = "normal"
                    self.srv.calls.clear()
                    for action in ("dicomCatalog", "dicomFrame"):
                        blocked = self.client.execute(action, self.target)
                        self.assertEqual(["catalog_publication_required"], blocked["reasonCodes"])
                        self.assertEqual([], self.srv.calls)
                    self.assertTrue(self.attempt("normal")["isSuccess"])
                    self.assertTrue(self.client.execute("dicomCatalog", self.target)["isSuccess"])

    def test_bad_pin_never_sends_request(self):
        bad = self.make_client("0" * 64)
        with self.assertRaisesRegex(engine.DriveClientError, "pin_mismatch"):
            bad.execute("acquire", self.fixture._acquisition())
        self.assertEqual(self.srv.calls, [])

    def test_retained_check_binds_four_field_verify_ack_to_same_revision_over_tls(self):
        self.acquire()
        for mode in ("normal", "changed", "revoked", "normal"):
            with self.subTest(mode=mode):
                self.srv.calls.clear()
                self.srv.mode = mode
                result = self.client.execute("verify", {**self.target, "purpose": "diagnostic"})
                self.assertEqual(mode == "normal", result["isSuccess"])
                if mode == "normal":
                    self.assertTrue(result["verified"])
                else:
                    self.assertNotIn("verified", result)
                    self.assertNotIn("artifactId", result)
                self.assertEqual([route("inspect"), route("verify"), route("inspect")], self.srv.calls)
                self.assertIsNone(self.client._active_read)

    def test_retained_check_times_out_waiting_for_final_observation(self):
        self.acquire()
        self.srv.mode = "post-headers"
        result = self.client.execute("verify", {**self.target, "purpose": "diagnostic"})
        self.assertTrue(self.srv.entered.is_set())
        self.assert_refused(result)
        self.assertEqual(["engine_verified_read_timeout"], result["reasonCodes"])
        self.assertIsNone(self.client._active_read)

    def test_wrong_and_incomplete_bytes(self):
        self.acquire()
        for mode in ("corrupt", "partial", "revoked", "changed", "ambiguous", "encoded"):
            with self.subTest(mode=mode):
                self.srv.calls.clear()
                self.assert_refused(self.attempt(mode))

    def test_early_timeout(self):
        self.acquire()
        self.srv.mode = "handshake"
        start = time.monotonic()
        out = self.client.execute("dicomCatalog", self.target)
        self.assertTrue(self.srv.entered.is_set())
        self.assert_refused(out)
        self.assertEqual(out["reasonCodes"], ["engine_verified_read_timeout"])
        self.assertLess(time.monotonic() - start, 0.85)

    def check_limit(self, mode):
        self.acquire()
        self.srv.mode = mode
        start = time.monotonic()
        with mock.patch.object(engine, "_VERIFIED_READ_DEADLINE_SECONDS", 0.35):
            result = (self.client.execute("dicomCatalog", self.target) if mode == "catalog-headers"
                      else self.attempt(mode))
        elapsed = time.monotonic() - start
        self.assertTrue(self.srv.entered.is_set())
        self.assertLess(elapsed, 0.85, mode)
        self.assert_refused(result)
        self.assertEqual(["engine_verified_read_timeout"], result["reasonCodes"])
        expected = {"inspect-headers": ("inspect",), "catalog-headers": ("whoAmI", "inspect", "dicomCatalog")}
        self.assertEqual(self.srv.calls, [route(k) for k in expected.get(mode, ("inspect", "verifiedRead"))])

    def test_catalog_headers(self):
        self.check_limit("catalog-headers")

    def test_binary_headers(self):
        self.check_limit("slow-headers")

    def test_inspect_headers(self):
        self.check_limit("inspect-headers")

    def test_binary_body(self):
        self.check_limit("slow-body")

    def test_medical_identity_refusal_precedes_artifact_access(self):
        self.acquire()
        with mock.patch.dict(sys.modules):
            load("catalog_cli", MODULE.with_name("catalog_cli.py"))
            load("frame_check", MODULE.with_name("frame_check.py"))
            for action in ("dicomCatalog", "dicomFrame"):
                for mode in ("foreign", "missing", "duplicate", "unknown", "denied", "media", "encoded", "oversized"):
                    with self.subTest(action=action, mode=mode):
                        self.srv.calls.clear()
                        self.srv.mode = "identity-" + mode
                        out = self.client.execute(action, self.target)
                        self.assert_refused(out)
                        self.assertEqual(["catalog_source_unavailable"], out["reasonCodes"])
                        self.assertEqual([route("whoAmI")], self.srv.calls)

    def test_medical_identity_is_internal_and_never_cached(self):
        self.acquire()
        with self.assertRaisesRegex(engine.DriveClientError, "unsupported_drive_action"):
            self.client.execute("whoAmI")
        with mock.patch.dict(sys.modules):
            load("catalog_cli", MODULE.with_name("catalog_cli.py"))
            first = self.client.execute("dicomCatalog", self.target)
            self.assertTrue(first["isSuccess"])
            self.assertNotIn("private", json.dumps(first))
            self.srv.mode = "identity-foreign"
            self.assert_refused(self.client.execute("dicomCatalog", self.target))
        self.assertEqual([route(key) for key in ("whoAmI", "inspect", "dicomCatalog", "inspect", "whoAmI")],
                         self.srv.calls)

    def test_medical_identity_missing_or_invalid_projection_disables_iso_only(self):
        self.acquire()
        real = self.client._operation
        for change in (None, {"method": "POST"}, {"visibility": "internal"},
                       {"operationId": "other"}, {"path": "/identity?tenant=other"},
                       {"path": "/v1/auth/other"}, {"path": "/v1/auth/whoami/extra"}):
            with self.subTest(change=change):
                def lookup(action):
                    if action != "whoAmI":
                        return real(action)
                    if change is None:
                        raise engine.DriveClientError("engine_contract_unavailable")
                    return {**real(action), **change}

                with mock.patch.object(self.client, "_operation", side_effect=lookup):
                    out = self.client.execute("dicomCatalog", self.target)
                self.assert_refused(out)
                self.assertEqual(["capability_unavailable"], out["reasonCodes"])
                self.assertEqual([], self.srv.calls)
        self.assertTrue(self.attempt("normal")["isSuccess"])

    def test_medical_identity_restricts_tenant_wire_shape(self):
        def parse(tenant):
            document = {"tenantId": tenant, "principal": "private", "sessionId": "private"}
            return engine.DriveClient._parse_response(json.dumps(document).encode(), 200, identity_only=True)

        for bad in (None, True, {"value": "tenant"}, "", "team a", "tenant\x00", "\ud800", "é" * 129):
            with self.subTest(kind=type(bad).__name__):
                self.assertNotIn("tenantId", parse(bad))
        self.assertEqual({"tenantId": "é" * 128, "httpStatus": 200}, parse("é" * 128))

    def test_medical_identity_slow_body_uses_original_deadline(self):
        self.acquire()
        self.srv.mode = "identity-slow"
        start = time.monotonic()
        out = self.client.execute("dicomCatalog", self.target)
        self.assertTrue(self.srv.entered.is_set())
        self.assertLess(time.monotonic() - start, 0.85)
        self.assert_refused(out)
        self.assertEqual(["engine_verified_read_timeout"], out["reasonCodes"])
        self.assertEqual([route("whoAmI")], self.srv.calls)
        self.assertIsNone(self.client._active_read)

    def test_medical_identity_slow_body_honors_read_cancellation(self):
        self.acquire()
        self.client.timeout = 2.0
        self.srv.mode = "identity-slow"
        read = self.client.new_read_control()
        replies = []
        worker = threading.Thread(target=lambda: replies.append(
            self.client.execute("dicomCatalog", self.target, read_control=read)))
        worker.start()
        try:
            self.assertTrue(self.srv.entered.wait(0.8))
            read.cancel()
            worker.join(0.55)
            self.assertFalse(worker.is_alive())
            self.assertEqual([route("whoAmI")], self.srv.calls)
            self.assert_refused(replies[0])
            self.assertEqual(["engine_verified_read_cancelled"], replies[0]["reasonCodes"])
            self.assertEqual((0, 0), read.progress)
            self.assertIsNone(self.client._active_read)
        finally:
            self.srv.done.set()
            worker.join(2)

    def test_catalog_complete(self):
        self.acquire()
        # Isolated discovery must not depend on another suite adding the server path.
        with mock.patch.dict(sys.modules):
            load("catalog_cli", MODULE.with_name("catalog_cli.py"))
            out = self.client.execute("dicomCatalog", self.target)
        self.assertIs(out["isSuccess"], True)
        self.assertTrue(out["reportedMetadataComplete"])
        self.assertFalse(out["openVerified"])
        self.assertNotIn("private-member", json.dumps(out))

    def test_invalidation(self):
        self.acquire()
        def clear():
            if self.srv.entered.wait(1):
                self.client._clear_connection_bindings()
            self.srv.advance.set()
        t = threading.Thread(target=clear)
        t.start()
        try:
            result = self.attempt("invalidate")
        finally:
            t.join(2)
        self.assertTrue(self.srv.entered.is_set())
        self.assert_refused(result)
        self.assertNotIn(route("inspect"), self.srv.calls[2:])

    def test_cancel_before_request(self):
        self.acquire()
        read = engine.VerifiedReadControl()
        read.cancel()
        result = self.attempt("normal", read_control=read)
        self.assert_refused(result)
        self.assertEqual(result["reasonCodes"], ["engine_verified_read_cancelled"])
        self.assertEqual(self.srv.calls, [])

    def running_read(self, mode):
        self.acquire()
        read = engine.VerifiedReadControl()
        self.client.timeout = 2.0
        samples = []
        def observer():
            if not self.srv.entered.wait(1):
                return
            until = time.monotonic() + 0.55
            while time.monotonic() < until:
                pair = read.progress
                if pair == (4, len(PAYLOAD)):
                    samples.append(pair)
                    break
                time.sleep(0.005)
            if mode == "cancel":
                read.cancel()
            else:
                self.srv.advance.set()
        t = threading.Thread(target=observer)
        t.start()
        start = time.monotonic()
        try:
            out = self.attempt(mode, read_control=read)
            elapsed = time.monotonic() - start
        finally:
            self.srv.advance.set()
            t.join(2)
        self.assertEqual(samples, [(4, len(PAYLOAD))])
        self.assertLess(elapsed, 0.85)
        self.assertEqual(self.srv.calls.count(route("verifiedRead")), 1)
        if mode == "cancel":
            self.assert_refused(out)
            self.assertEqual(out["reasonCodes"], ["engine_verified_read_cancelled"])
            self.assertEqual(len(self.srv.calls), 2)
            self.assertEqual(read.progress, samples[0])
        else:
            self.assertTrue(out["isSuccess"])
            self.assertEqual(read.progress, (len(PAYLOAD), len(PAYLOAD)))
        with self.assertRaisesRegex(engine.DriveClientError, "control_used"):
            self.attempt("normal", read_control=read)

    def test_progress(self):
        self.running_read("progress")

    def test_cancel_during_read(self):
        self.running_read("cancel")

    def test_cleanup_barrier_interrupts_a_partial_tls_body_despite_lost_release_reply(self):
        self.acquire()
        self.client.timeout = 3.0
        control = engine.VerifiedReadControl()
        results = []

        def read():
            try:
                results.append(self.attempt("invalidate", read_control=control))
            finally:
                # The single-threaded peer cannot receive cleanup until this
                # check closes or its finite fixture wait expires.
                self.srv.advance.set()

        worker = threading.Thread(target=read)
        worker.start()
        try:
            self.assertTrue(self.srv.entered.wait(1))
            until = time.monotonic() + 0.55
            while control.progress[0] != 4 and time.monotonic() < until:
                time.sleep(0.005)
            self.assertEqual(control.progress, (4, len(PAYLOAD)))
            with self.assertRaisesRegex(engine.DriveClientError, "engine_unreachable"):
                self.client.execute("release", {**self.target, "purpose": "test", "idempotencyKey": "cleanup-1"})
        finally:
            self.srv.advance.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(results), 1)
        self.assert_refused(results[0])
        self.assertEqual(["engine_verified_read_source_changed"], results[0]["reasonCodes"])
        self.assertEqual(control.progress, (4, len(PAYLOAD)))
        self.assertEqual(self.srv.calls, [route("inspect"), route("verifiedRead"), route("release")])
        self.assertIsNone(self.client._active_read)
        self.assertNotIn("artifact-1", self.client._retired)
        self.assertTrue(self.attempt("normal")["isSuccess"])

    def test_cancel_during_post_inspection(self):
        self.acquire()
        read = engine.VerifiedReadControl()
        self.client.timeout = 2.0

        def stop():
            if self.srv.entered.wait(1):
                read.cancel()

        t = threading.Thread(target=stop)
        t.start()
        start = time.monotonic()
        try:
            out = self.attempt("post-headers", read_control=read)
        finally:
            t.join(2)
        self.assertTrue(self.srv.entered.is_set())
        self.assertLess(time.monotonic() - start, 0.85)
        self.assert_refused(out)
        self.assertEqual(out["reasonCodes"], ["engine_verified_read_cancelled"])
        self.assertEqual(read.progress, (len(PAYLOAD), len(PAYLOAD)))
        self.assertEqual(self.srv.calls, [route("inspect"), route("verifiedRead"), route("inspect")])

    def test_read_control_is_local_only(self):
        self.acquire()
        with self.assertRaisesRegex(engine.DriveClientError, "control_invalid"):
            self.client.execute("connections", {}, read_control=engine.VerifiedReadControl())
        self.assertEqual(self.srv.calls, [])

    def test_catalog_invalidation_interrupts_delayed_response(self):
        self.acquire()
        self.client.timeout = 2.0
        self.srv.mode = "catalog-headers"
        values = []

        def inspect():
            values.append(self.client.execute("dicomCatalog", self.target))

        worker = threading.Thread(target=inspect)
        worker.start()
        try:
            self.assertTrue(self.srv.entered.wait(0.8))
            self.client._clear_connection_bindings()
            worker.join(0.55)
            self.assertFalse(worker.is_alive())
            self.assertEqual(len(values), 1)
            self.assert_refused(values[0])
            self.assertEqual(values[0]["reasonCodes"], ["engine_verified_read_source_changed"])
            self.assertEqual(self.srv.calls, [route("whoAmI"), route("inspect"), route("dicomCatalog")])
        finally:
            self.srv.done.set()
            worker.join(2)

    def test_single_owner_until_request_close(self):
        self.acquire()
        self.client.timeout = 2.0
        read = engine.VerifiedReadControl()
        inside, release = threading.Event(), threading.Event()
        original = engine.http.client.HTTPSConnection.close
        values = []

        def pause(connection):
            original(connection)
            if self.srv.entered.is_set():
                inside.set()
                release.wait(1.5)

        def run():
            values.append(self.attempt("cancel", read_control=read))

        worker = threading.Thread(target=run)
        with mock.patch.object(engine.http.client.HTTPSConnection, "close", pause):
            worker.start()
            try:
                self.assertTrue(self.srv.entered.wait(0.8))
                read.cancel()
                self.srv.advance.set()
                self.assertTrue(inside.wait(0.8))
                for action in ("verifiedRead", "dicomCatalog"):
                    result = self.client.execute(action, self.target)
                    self.assert_refused(result)
                    self.assertEqual(result["reasonCodes"], ["engine_read_in_progress"])
                self.assertEqual(self.srv.calls, [route("inspect"), route("verifiedRead")])
            finally:
                release.set()
                self.srv.advance.set()
                worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(values), 1)
        self.assert_refused(values[0])
        self.assertEqual(values[0]["reasonCodes"], ["engine_verified_read_cancelled"])
        self.srv.calls.clear()
        self.assertTrue(self.attempt("normal")["isSuccess"])

    def test_read_control_cannot_overlap_itself(self):
        self.acquire()
        self.client.timeout = 2.0
        read = engine.VerifiedReadControl()
        received = []

        def first():
            received.append(self.attempt("progress", read_control=read))

        worker = threading.Thread(target=first)
        worker.start()
        try:
            self.assertTrue(self.srv.entered.wait(0.8))
            with self.assertRaisesRegex(engine.DriveClientError, "control_used"):
                self.client.execute("verifiedRead", self.target, read_control=read)
        finally:
            self.srv.advance.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(received), 1)
        self.assertTrue(received[0]["isSuccess"])
        read.cancel()
        self.assertEqual(read.progress, (len(PAYLOAD), len(PAYLOAD)))
        self.assertEqual(self.srv.calls, [route("inspect"), route("verifiedRead"), route("inspect")])

    def read_bridge(self, mode, *, acquire=True):
        from http.client import HTTPConnection
        if acquire:
            self.acquire()
        self.client.timeout = 2.0
        self.srv.mode = mode
        bridge = load("drive_loopback_bridge", MODULE.with_name("server.py"))
        server = bridge.make_server(self.client, 0)
        owner = threading.Thread(target=server.serve_forever, args=(0.01,))
        owner.start()

        def close():
            server.shutdown()
            owner.join(3)
            self.assertFalse(owner.is_alive())
            server.server_close()
        self.addCleanup(close)

        host = f"127.0.0.1:{server.server_port}"
        cookie = {}
        def request(action=None, payload=None, *, path="/action", status=200, headers=None):
            conn = HTTPConnection(host, timeout=2)
            try:
                fields = {**cookie, **(headers or {})}
                if action:
                    conn.request("POST", path, json.dumps(dict(action=action, payload=payload)),
                                 {**fields, "Content-Type": "application/json"})
                else:
                    conn.request("GET", path, headers=fields)
                response = conn.getresponse()
                data = response.read()
                self.assertEqual(status, response.status, (action, response.status))
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                if path == "/":
                    cookie["Cookie"] = response.getheader("Set-Cookie").split(";")[0]
                elif "application/json" in response.getheader("Content-Type"):
                    return json.loads(data)
            finally:
                conn.close()
        request(path="/")
        def refresh_session():
            cookie.update({"Origin": "http://" + host, "X-Drive-CSRF": request(path="/session")["csrf"]})
        request.refresh_session = refresh_session
        refresh_session()
        return request, server, owner

    def test_server_materialization_checks_selected_source_without_opening_or_retrying(self):
        post, _, _ = self.read_bridge("normal")
        payload = {**self.target, "relativeOutputPath": "output/fixture.iso", "purpose": "diagnostic"}
        receipt = self.client._source_receipts["artifact-1"]
        for index, (mode, reasons) in enumerate((
            ("normal", []), ("materialize-wrong-file", ["engine_verified_read_source_changed"]),
            ("materialize-denied", ["media_artifact_caller_unavailable"]),
        ), 1):
            with self.subTest(mode=mode):
                self.srv.mode = mode
                result = post("materialize", payload)
                self.assertEqual(self.srv.calls, [route("materialize")] * index)
                self.assertIs(self.client._source_receipts["artifact-1"], receipt)
                self.assertNotIn("private", json.dumps(result))
                self.assertNotIn("fixture", json.dumps(result))
                self.assertIs(result["isSuccess"], not reasons)
                self.assertEqual(result["reasonCodes"], reasons)
                if reasons:
                    self.assertNotIn("artifactId", result)
                    self.assertNotIn("contentSha256", result)
                else:
                    self.assertEqual(result, {"action": "materialize", "isSuccess": True, "reasonCodes": [],
                        "httpStatus": 200, "artifactId": "artifact-1", "contentSha256": receipt.digest,
                        "sizeBytes": str(len(PAYLOAD)), "materialized": True, "openVerified": False})

    def begin_ui_read(self, mode):
        post, server, owner = self.read_bridge(mode)
        started = post("verifiedReadBegin", self.target)
        self.assertEqual(set(started), {"readId", "state"})
        self.assertEqual(started["state"], "pending")
        self.assertRegex(started["readId"], r"^[0-9a-f]{32}$")
        return post, {"readId": started["readId"]}, server, owner

    def wait_ui_read(self, post, handle, *, terminal=True):
        until = time.monotonic() + 1
        while time.monotonic() < until:
            state = post("verifiedReadProgress", handle)
            if state["state"] == "closed":
                self.assertTrue(terminal)
                self.assertEqual(set(state), {"state", "result"})
                return state["result"]
            self.assertEqual(set(state), {"state", "bytesRead", "totalBytes"})
            self.assertEqual(state["state"], "pending")
            if not terminal and state["bytesRead"] == 4:
                self.assertEqual(state["totalBytes"], len(PAYLOAD))
                return
            time.sleep(0.005)
        self.fail("verified read did not reach the expected state")

    def cancel_setup(self, entered, release):
        control = engine.VerifiedReadControl()
        self.client.timeout = 2.0
        results = []
        worker = threading.Thread(target=lambda: results.append(
            self.attempt("normal", read_control=control)))
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            control.cancel()
            worker.join(0.5)
            self.assertFalse(worker.is_alive(), "cancel did not interrupt connection setup")
            self.assert_refused(results[0])
            self.assertEqual(results[0]["reasonCodes"], ["engine_verified_read_cancelled"])
            self.assertIsNone(self.client._active_read)
            self.assertEqual(self.srv.calls, [])
        finally:
            release.set()
            worker.join(3)

    def test_cancel_during_tcp_setup(self):
        self.acquire()
        entered, release = threading.Event(), threading.Event()

        def blocking(*args):
            entered.set()
            release.wait(2)
            raise TimeoutError()

        def pending(read, write, error, timeout):
            entered.set()
            release.wait(min(2, timeout))
            return [], [], []

        with mock.patch.object(socket.socket, "connect", blocking), \
                mock.patch.object(socket.socket, "connect_ex", return_value=errno.EINPROGRESS), \
                mock.patch.object(select, "select", pending):
            self.cancel_setup(entered, release)
        self.assertTrue(self.attempt("normal")["isSuccess"])

    def test_cancel_during_hostname_resolution_joins_resolver(self):
        self.client = self.make_client(self.pin, "localhost")
        self.acquire()
        entered, release = threading.Event(), threading.Event()
        children = []
        launch = subprocess.Popen

        def blocking(*args):
            entered.set()
            release.wait(2)
            raise TimeoutError()

        def stalled(argv, **kwargs):
            self.assertNotIn("localhost", " ".join(argv))
            self.assertFalse(any(k.startswith("ENGINE_") for k in kwargs["env"]))
            child = launch([sys.executable, "-I", "-S", "-B", "-c", "import time; time.sleep(3)"],
                           **kwargs)
            children.append(child)
            entered.set()
            return child

        with mock.patch.object(socket, "getaddrinfo", blocking), \
                mock.patch.object(subprocess, "Popen", stalled):
            self.cancel_setup(entered, release)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)
        self.assertTrue(children[0].stdout.closed)
        self.assertTrue(self.attempt("normal")["isSuccess"])

    def test_setup_guard_natural_resolver_exit_preserves_deadline(self):
        # Simulate an OS reporting child exit between the pending poll and kill.
        budget = mock.Mock(side_effect=[1.0, TimeoutError()])
        with mock.patch.object(subprocess, "Popen") as launch:
            child = launch.return_value.__enter__.return_value
            child.poll.return_value = None
            child.kill.side_effect = ProcessLookupError()
            with self.assertRaises(TimeoutError):
                engine._read_addresses("localhost", self.srv.server_port, budget)
            child.communicate.assert_called_once_with()

    def test_setup_guard_missing_connection_hook_refuses_before_dial(self):
        self.acquire()
        transport = mock.Mock(spec_set=["connect", "close", "request", "sock", "_create_connection"])
        transport._create_connection = None
        transport.connect.side_effect = OSError("unexpected dial")
        with mock.patch.object(engine.http.client, "HTTPSConnection", return_value=transport):
            result = self.attempt("normal")
        self.assert_refused(result)
        self.assertEqual(result["reasonCodes"], ["engine_unreachable"])
        transport.connect.assert_not_called()
        transport.request.assert_not_called()
        transport.close.assert_called_once_with()
        self.assertIsNone(self.client._active_read)

    def test_hostname_lookup_timeout_reaps_resolver_before_retry(self):
        self.client = self.make_client(self.pin, "localhost")
        self.acquire()
        children = []
        launch = subprocess.Popen

        def stalled(argv, **kwargs):
            child = launch([sys.executable, "-I", "-S", "-B", "-c", "import time; time.sleep(3)"],
                           **kwargs)
            children.append(child)
            return child

        with mock.patch.object(subprocess, "Popen", stalled):
            result = self.attempt("normal")
        self.assert_refused(result)
        self.assertEqual(result["reasonCodes"], ["engine_verified_read_timeout"])
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)
        self.assertTrue(children[0].stdout.closed)
        self.assertIsNone(self.client._active_read)
        self.assertEqual(self.srv.calls, [])
        self.assertTrue(self.attempt("normal")["isSuccess"])

    def test_verified_read_checks_pin_before_sending_after_setup(self):
        self.acquire()
        from dataclasses import replace
        original = self.client.config
        with mock.patch.object(self.client, "_config", replace(original, certificate_sha256="0" * 64)):
            with self.assertRaisesRegex(engine.DriveClientError, "pin_mismatch"):
                self.attempt("normal")
        self.assertEqual(self.srv.calls, [])
        self.assertIsNone(self.client._active_read)
        self.assertTrue(self.attempt("normal")["isSuccess"])

    def test_browser_cancel_during_tls_setup_releases_reader_before_peer_returns(self):
        post, handle, server, _ = self.begin_ui_read("held-handshake")
        try:
            self.assertTrue(self.srv.entered.wait(1))
            worker = server.current_read.worker
            self.assertEqual(post("verifiedReadCancel", handle), {"state": "stopping"})
            worker.join(0.5)
            self.assertFalse(worker.is_alive(), "cancel left the reader blocked in TLS")
            stopped = self.wait_ui_read(post, handle)
            self.assert_refused(stopped)
            self.assertEqual(stopped["reasonCodes"], ["engine_verified_read_cancelled"])
            self.assertIsNone(self.client._active_read)
            self.assertIsNone(server.current_read)
            self.assertEqual(self.srv.calls, [])
        finally:
            self.srv.mode = "normal"
            self.srv.done.set()
        new = post("verifiedReadBegin", self.target)["readId"]
        self.assertTrue(self.wait_ui_read(post, {"readId": new})["isSuccess"])

    def test_browser_cancel_interrupts_verified_socket_and_rejects_old_handle(self):
        post, handle, _, _ = self.begin_ui_read("cancel")
        self.wait_ui_read(post, handle, terminal=False)
        post("verifiedReadBegin", self.target, status=409)
        post("connections", {}, status=409)
        post("verifiedReadCancel", {"readId": "0" * 32}, status=404)
        post("verifiedReadCancel", handle, headers={"X-Drive-CSRF": "wrong"}, status=403)
        post("verifiedReadCancel", handle, headers={"Origin": "https://example.invalid"}, status=403)
        post("verifiedReadProgress", handle, headers={"Cookie": ""}, status=403)
        post("verifiedReadCancel", {**handle, "connectionId": "conn-1"}, status=400)
        post("verifiedReadCancel", {"readId": ["bad"]}, status=400)
        self.assertEqual(post("verifiedReadCancel", handle), {"state": "stopping"})
        stopped = self.wait_ui_read(post, handle)
        self.assert_refused(stopped)
        self.assertEqual(stopped["reasonCodes"], ["engine_verified_read_cancelled"])
        self.assertEqual(self.srv.calls, [route("inspect"), route("verifiedRead")])
        self.assertIsNone(self.client._active_read)
        post("verifiedReadProgress", handle, status=404)
        self.srv.advance.set()
        self.srv.mode = "normal"
        new = post("verifiedReadBegin", self.target)["readId"]
        self.assertNotEqual(new, handle["readId"])
        post("verifiedReadCancel", handle, status=404)
        self.assertTrue(self.wait_ui_read(post, {"readId": new})["isSuccess"])

    def test_browser_signin_requires_fresh_roster_before_browsing_over_tls(self):
        post, _, _ = self.read_bridge("normal", acquire=False)
        self.assertTrue(post("start", {})["isSuccess"])
        # A saved account could have been loaded in another tab during consent.
        self.assertNotIn("signedInConnectionId", post("connections", {}))
        result = post("status", {})
        self.assertTrue(result["isSuccess"], result)
        self.assertEqual(result["connection"]["connectionId"], "conn-2")
        location = {"locationKind": "shared_with_me", "connectionId": "conn-2"}
        self.assertFalse(post("browse", location)["isSuccess"])
        roster = post("connections", {})
        self.assertEqual(roster["signedInConnectionId"], "conn-2")
        self.assertNotIn("ownerScope", json.dumps([result, roster]))
        self.assertFalse(post("browse", {**location, "connectionId": "conn-1"})["isSuccess"])
        self.assertTrue(post("browse", location)["isSuccess"])
        self.assertEqual(self.srv.calls, [route(name) for name in
                         ("start", "connections", "status", "connections", "browse")])

    def test_local_signout_waits_for_reader_then_requires_a_fresh_account_over_tls(self):
        post, ticket, server, _ = self.begin_ui_read("progress")
        self.wait_ui_read(post, ticket, terminal=False)
        worker = server.current_read.worker
        try:
            post("clearLocalSession", {}, headers={"X-Drive-CSRF": "wrong"}, status=403)
            post("clearLocalSession", {}, headers={"Origin": "https://example.invalid"}, status=403)
            post("clearLocalSession", {"connectionId": "conn-1"}, status=400)
            busy = post("clearLocalSession", {}, status=409)
            self.assertEqual(busy["reasonCodes"], ["engine_read_in_progress"])
            self.assertTrue(worker.is_alive())
        finally:
            self.srv.advance.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertTrue(server.current_read.result["isSuccess"])
        before = list(self.srv.calls)
        self.assertEqual(post("clearLocalSession", {}),
                         {"action": "clearLocalSession", "isSuccess": True, "reasonCodes": []})
        post("verifiedReadProgress", ticket, status=403)
        post("connections", {}, status=403)
        post.refresh_session()
        post("verifiedReadProgress", ticket, status=404)
        self.assertFalse(self.client._connection_ids or self.client._selection_refs or
                         self.client._source_receipts or self.client._artifact_ids)
        self.assertFalse(post("browse", {"locationKind": "my_drive_root", "connectionId": "conn-1"})["isSuccess"])
        self.assertEqual(self.srv.calls, before)
        self.assertTrue(post("start", {})["isSuccess"])
        self.assertEqual(post("status", {})["connection"]["connectionId"], "conn-2")
        self.assertEqual(post("connections", {})["signedInConnectionId"], "conn-2")
        page = post("browse", {"locationKind": "shared_with_me", "connectionId": "conn-2"})
        self.assertEqual(page["collections"][0]["collectionId"], "folder-2")
        rebound = post("verifiedReadBegin", {**self.target, "connectionId": "conn-2"})
        self.assert_refused(self.wait_ui_read(post, {"readId": rebound["readId"]}))
        self.assertEqual(self.srv.calls[len(before):], [route(a) for a in ("start", "status", "connections", "browse")])

    def test_browser_switch_after_abandoned_read_forgets_old_result_and_receipts(self):
        post, ticket, server, _ = self.begin_ui_read("progress")
        self.wait_ui_read(post, ticket, terminal=False)
        worker = server.current_read.worker
        self.assertIs(post(path="/session")["readBusy"], True)
        for action in ("start", "connections"):
            self.assertEqual(post(action, {}, status=409)["reasonCodes"], ["engine_read_in_progress"])
        # No progress query collects the terminal payload after selection changes.
        post("verifiedReadCancel", ticket)
        self.srv.advance.set()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertIs(post(path="/session")["readBusy"], False)
        self.assertTrue(post("start", {})["isSuccess"])
        post("verifiedReadProgress", ticket, status=404)
        self.assertFalse(self.client._source_receipts or self.client._artifact_ids or self.client._selection_refs)
        # The local peer now returns only the second synthetic connection.
        connections = post("connections", {})["connections"]
        self.assertEqual([row["connectionId"] for row in connections], ["conn-2"])
        location = {"locationKind": "shared_with_me"}
        self.assertFalse(post("browse", {**location, "connectionId": "conn-1"})["isSuccess"])
        page = post("browse", {**location, "connectionId": "conn-2"})
        self.assertTrue(page["isSuccess"])
        self.assertEqual(page["collections"][0]["collectionId"], "folder-2")
        rebound = {**self.target, "connectionId": "conn-2"}
        current = post("verifiedReadBegin", rebound)
        self.assert_refused(self.wait_ui_read(post, {"readId": current["readId"]}))
        self.assertEqual(self.srv.calls, [route(action) for action in
                         ("inspect", "verifiedRead", "start", "connections", "browse")])

    def test_browser_progress_waits_for_post_read_source_check(self):
        post, handle, _, _ = self.begin_ui_read("progress")
        self.wait_ui_read(post, handle, terminal=False)
        self.srv.advance.set()
        out = self.wait_ui_read(post, handle)
        self.assertEqual(out["verifiedBytesRead"], len(PAYLOAD))
        self.assertTrue(out["isSuccess"])
        self.assertIs(out["openVerified"], False)
        self.assertIsNone(self.client._active_read)
        self.assertEqual(self.srv.calls, [route("inspect"), route("verifiedRead"), route("inspect")])

    def test_browser_full_length_does_not_suppress_changed_source(self):
        post, handle, _, _ = self.begin_ui_read("changed")
        out = self.wait_ui_read(post, handle)
        self.assert_refused(out)
        self.assertEqual(out["reasonCodes"], ["engine_verified_read_source_changed"])

    def test_browser_abandoned_read_and_shutdown_close_worker(self):
        post, handle, server, owner = self.begin_ui_read("post-headers")
        self.assertTrue(self.srv.entered.wait(1))
        self.assertEqual(post("verifiedReadProgress", handle)["bytesRead"], len(PAYLOAD))
        server.shutdown()
        owner.join(2)
        server.server_close()
        self.assertIsNone(self.client._active_read)
        self.assertFalse(owner.is_alive())

    def test_browser_control_rejects_ambiguous_routes_and_missing_target(self):
        post, _, _ = self.read_bridge("normal")
        for invalid in ({}, {**self.target, "artifactId": "artifact-1"},
                        {**self.target, "readId": "a" * 32}, {**self.target, "graphKind": "acquire"},
                        {**self.target, "connectionId": ""}):
            post("verifiedReadBegin", invalid, status=400)
        self.assertEqual([], self.srv.calls)

    def test_browser_orphaned_progress_handle_expires_and_frees_client(self):
        post, handle, server, _ = self.begin_ui_read("cancel")
        self.wait_ui_read(post, handle, terminal=False)
        worker = server.current_read.worker
        server.read_idle_seconds = 0.03
        until = time.monotonic() + 0.7
        while server.current_read is not None and time.monotonic() < until:
            time.sleep(0.01)
        self.assertIsNone(self.client._active_read)
        self.assertIsNone(server.current_read)
        self.assertFalse(worker.is_alive())
        self.assertEqual(post("verifiedReadProgress", handle)["result"]["reasonCodes"], ["verified_read_expired"])
        post("verifiedReadProgress", handle, status=404)
        self.assertEqual(self.srv.calls, [route("inspect"), route("verifiedRead")])

    def test_browser_explicit_reload_does_not_claim_acquisition(self):
        post, _, _ = self.read_bridge("normal")
        self.client._clear_connection_bindings()
        payload = {"connectionId": "", "artifactId": "artifact-1"}
        handle = {"readId": post("verifiedReadBegin", payload)["readId"]}
        result = self.wait_ui_read(post, handle)
        self.assertTrue(result["isSuccess"])
        self.assertIs(result["diagnosticOnly"], True)
        self.assertIs(result["openVerified"], False)
        self.assertEqual(result["sourceBinding"], "inspectionOnly")
        self.assertIs(result["acquisitionRevisionVerified"], False)
        self.assertEqual(result["revision"], "9007199254740993")
        self.assertNotIn("artifactId", result)
        self.assertFalse(self.client._source_receipts)

    def test_browser_cancel_after_all_bytes_before_final_inspection(self):
        post, handle, _, _ = self.begin_ui_read("post-headers")
        self.assertTrue(self.srv.entered.wait(1))
        self.assertEqual(post("verifiedReadProgress", handle),
                         {"state": "pending", "bytesRead": len(PAYLOAD), "totalBytes": len(PAYLOAD)})
        self.assertEqual(post("verifiedReadCancel", handle), {"state": "stopping"})
        out = self.wait_ui_read(post, handle)
        self.assert_refused(out)
        self.assertEqual(out["reasonCodes"], ["engine_verified_read_cancelled"])
        self.assertIsNone(self.client._active_read)

    def test_browser_failed_or_misbound_read_cannot_report_success(self):
        post, _, _ = self.read_bridge("normal")
        for invalid in (None, [], True, {**self.target, "connectionId": 12},
                        {**self.target, "purpose": ""}, {**self.target, "purpose": "x" * 129}):
            post("verifiedReadBegin", invalid, status=400)
        for key, value in (("connectionId", "other"), ("retainedArtifactId", "other")):
            handle = {"readId": post("verifiedReadBegin", {**self.target, key: value})["readId"]}
            self.assert_refused(self.wait_ui_read(post, handle))
        self.assertEqual([], self.srv.calls)

    def test_browser_bad_bytes_and_post_read_revocation_are_refused(self):
        post, server, _ = self.read_bridge("corrupt")
        for mode in ("corrupt", "revoked"):
            self.srv.mode = mode
            self.srv.calls.clear()
            handle = {"readId": post("verifiedReadBegin", self.target)["readId"]}
            self.assert_refused(self.wait_ui_read(post, handle))
            self.assertIsNone(server.current_read)
            self.assertIsNone(self.client._active_read)

    def test_browser_completed_read_cancel_race_gets_original_terminal(self):
        post, handle, server, _ = self.begin_ui_read("normal")
        self.assertTrue(server.current_read.joined(1))
        post("verifiedReadCancel", handle)
        out = self.wait_ui_read(post, handle)
        self.assertEqual(out["revision"], "9007199254740993")
        self.assertTrue(out["isSuccess"])
        self.assertEqual(out["sourceBinding"], "publicationRevision")
        self.assertTrue(out["acquisitionRevisionVerified"])
        self.assertEqual(out["artifactId"], "artifact-1")
        self.assertIsNone(server.current_read)

    def test_browser_idle_worker_keeps_ownership_until_actual_exit(self):
        post, server, _ = self.read_bridge("normal")
        def assert_busy(expected):
            session = post(path="/session")
            self.assertEqual(set(session), {"csrf", "readBusy"})
            self.assertIs(session["readBusy"], expected)

        assert_busy(False)
        done, release = threading.Event(), threading.Event()
        original = self.client.execute

        def hold_after_client_cleanup(*args, **kwargs):
            result = original(*args, **kwargs)
            done.set()
            if not release.wait(3):
                raise RuntimeError("fixture timeout")
            return result

        with mock.patch.object(self.client, "execute", side_effect=hold_after_client_cleanup):
            ticket = {"readId": post("verifiedReadBegin", self.target)["readId"]}
            worker = server.current_read.worker
            try:
                self.assertTrue(done.wait(1))
                self.assertIsNone(self.client._active_read)
                last_seen = server.current_read.last_seen
                assert_busy(True)
                self.assertEqual(server.current_read.last_seen, last_seen)
                server.read_idle_seconds = 0.02
                time.sleep(0.06)
                self.assertTrue(worker.is_alive())
                assert_busy(True)
                self.assertEqual(post("verifiedReadProgress", ticket), {"state": "stopping"})
                post("verifiedReadBegin", self.target, status=409)
                post("verifiedReadProgress", {"readId": "0" * 32}, status=404)
                self.assertIs(server.current_read.worker, worker)
            finally:
                release.set()
            worker.join(1)
            self.assertFalse(worker.is_alive())
            assert_busy(False)
            ended = post("verifiedReadProgress", ticket)
            self.assertEqual(ended, {"state": "closed", "result": {"action": "verifiedRead",
                             "isSuccess": False, "reasonCodes": ["verified_read_expired"]}})
            self.assertIsNone(server.current_read)
            post("verifiedReadProgress", ticket, status=404)
        server.read_idle_seconds = 15
        fresh = {"readId": post("verifiedReadBegin", self.target)["readId"]}
        self.assertTrue(self.wait_ui_read(post, fresh)["isSuccess"])

    def test_browser_shutdown_cannot_claim_an_unjoined_worker(self):
        post, server, owner = self.read_bridge("normal")
        handle = {"readId": post("verifiedReadBegin", self.target)["readId"]}
        current = server.current_read
        self.assertTrue(current.joined(1))
        server.shutdown()
        owner.join(1)
        with mock.patch.object(current, "joined", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "verified_read_shutdown_unconfirmed"):
                server.server_close()
        self.assertIs(server.current_read, current)
        self.assertEqual(current.ticket, handle["readId"])
        server.server_close()
        self.assertIsNone(server.current_read)

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, build_opener, HTTPCookieProcessor
from http.cookiejar import CookieJar

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/drive-diagnostics"))
from server import make_server
from engine_client import Config, DriveClient, DriveClientError


class FakeClient:
    def __init__(self):
        self.calls = []

    def execute(self, action, payload):
        self.calls.append((action, payload))
        return {"isSuccess": True, "reasonCodes": [], "action": action}


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        self.server = make_server(self.client, 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.opener = build_opener(HTTPCookieProcessor(CookieJar()))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def bootstrap(self):
        with self.opener.open(self.url + "/") as response:
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertIn("HttpOnly", response.headers["Set-Cookie"])
        with self.opener.open(self.url + "/session") as response:
            return json.load(response)["csrf"]

    def post(self, payload, origin=None, csrf=None):
        headers = {"Content-Type": "application/json", "Origin": origin or self.url}
        if csrf:
            headers["X-Drive-CSRF"] = csrf
        return self.opener.open(Request(self.url + "/action", data=json.dumps(payload).encode(), headers=headers))

    def test_signout_rotates_only_after_confirmed_local_clear(self):
        previous = self.bootstrap()
        self.client.clear_local_session = mock.Mock(side_effect=[ValueError("busy"), None])
        with self.post({"action": "clearLocalSession"}, csrf=previous) as response:
            self.assertFalse(json.load(response)["isSuccess"])
            self.assertIsNone(response.headers.get("X-Drive-CSRF"))
        with self.post({"action": "clearLocalSession"}, csrf=previous) as response:
            self.assertTrue(json.load(response)["isSuccess"])
            fresh = response.headers.get("X-Drive-CSRF")
            self.assertTrue(fresh and fresh != previous)
            self.assertIn("no-store", response.headers["Cache-Control"])
        with self.opener.open(self.url + "/session") as response:
            self.assertTrue(fresh == json.load(response)["csrf"])
        for action in ("connections", "verifiedReadCancel", "clearLocalSession"):
            with self.assertRaises(HTTPError) as stale:
                self.post({"action": action}, csrf=previous)
            self.assertEqual(stale.exception.code, 403)
            stale.exception.close()
        self.assertEqual(self.client.clear_local_session.call_count, 2)
        self.assertEqual(self.client.calls, [])
        with self.post({"action": "connections"}, csrf=fresh) as response:
            self.assertTrue(json.load(response)["isSuccess"])
            self.assertIsNone(response.headers.get("X-Drive-CSRF"))

    def test_callback_reaching_the_bridge_after_signout_never_reaches_engine(self):
        token = self.bootstrap()
        client = DriveClient(Config("http://127.0.0.1:8765", "token", "product", "env",
                                    "tenant", "workspace", "consumer", user_id="user"))
        self.client.complete_callback = client.complete_callback
        self.client.clear_local_session = client.clear_local_session
        pending = {"httpStatus": 200, "isSuccess": True, "providerId": "google-drive",
                   "state": "before", "status": "pending",
                   "authorizationUrl": "https://accounts.google.com/o/oauth2/v2/auth?client_id=test&state=before"}
        with mock.patch.object(client, "_request", return_value=pending) as engine:
            self.assertTrue(client.execute("start")["isSuccess"])
            with self.post({"action": "clearLocalSession"}, csrf=token) as response:
                self.assertTrue(json.load(response)["isSuccess"])
            with self.assertRaises(HTTPError) as rejected:
                self.opener.open(self.url + "/oauth/callback/google-drive?state=before&code=synthetic")
            with rejected.exception as response:
                self.assertEqual(400, response.code)
                self.assertNotIn(b"synthetic", response.read())
            self.assertEqual(engine.call_count, 1)

    def test_signout_invalidates_prechecked_requests_before_dispatch(self):
        self.client.clear_local_session = mock.Mock()
        dispatch = self.server.dispatch
        for action in ("connections", "verifiedReadProgress"):
            with self.subTest(action=action):
                token = self.bootstrap()
                entered, resume = threading.Event(), threading.Event()

                def delayed(name):
                    if name == action:
                        entered.set()
                        if not resume.wait(4):
                            raise TimeoutError()
                    return dispatch(name)

                def old_post():
                    try:
                        with self.post({"action": action, "payload": {}}, csrf=token) as response:
                            return response.status
                    except HTTPError as error:
                        error.close()
                        return error.code

                with mock.patch.object(self.server, "dispatch", side_effect=delayed), ThreadPoolExecutor(1) as pool:
                    waiting = pool.submit(old_post)
                    try:
                        self.assertTrue(entered.wait(2))
                        with self.post({"action": "clearLocalSession"}, csrf=token) as response:
                            self.assertTrue(json.load(response)["isSuccess"])
                    finally:
                        resume.set()
                    self.assertEqual(waiting.result(timeout=3), 403)
        self.assertEqual(self.client.calls, [])

    def test_page_retry_invalid_shape_is_refused_before_dispatch(self):
        csrf = self.bootstrap()
        page = {"continuationToken": "A", "pageReceipt": "a" * 32}
        for action, payload in [
            ("graphPrepareBrowse", page),
            ("connections", page),
            ("browse", {"pageReceipt": page["pageReceipt"]}),
            ("browse", {**page, "continuationToken": ""}),
            ("browse", {**page, "pageReceipt": "a" * 32 + "\n"}),
            ("browse", {**page, "pageReceipt": None}),
            ("browse", {"continuationToken": "A", "explicitRetry": True}),
        ]:
            with self.subTest(action=action, keys=sorted(payload)):
                with self.assertRaises(HTTPError) as refused:
                    with self.post({"action": action, "payload": payload}, csrf=csrf):
                        pass
                self.assertEqual(400, refused.exception.code)
                refused.exception.close()
        self.assertEqual([], self.client.calls)

    def test_interrupted_page_rechecks_engine_through_loopback_once(self):
        csrf = self.bootstrap()
        client = DriveClient(Config("http://127.0.0.1:8765", "token", "product", "env",
                                    "tenant", "workspace", "consumer", user_id="user"))
        client._connection_ids.add("conn-1")
        self.client.execute = client.execute
        location = {"connectionId": "conn-1", "locationKind": "shared_with_me"}

        def browse(**fields):
            with self.post({"action": "browse", "payload": {**location, **fields}}, csrf=csrf) as response:
                return json.load(response)

        def page(cursor, name):
            return {"isSuccess": True, "assets": [{"selectionRef": name}], "collections": [],
                    "continuationToken": cursor}

        for failure in ("lost-reply", "engine_unreachable", "engine_request_timeout"):
            with self.subTest(failure=failure), mock.patch.object(client, "_request", side_effect=[
                    page("A", "first"),
                    page("B", "lost") if failure == "lost-reply" else DriveClientError(failure),
                    page("B", "fresh"), page(None, "final")]) as engine:
                first = browse()
                fields = {"continuationToken": first["continuationToken"], "pageReceipt": first["pageReceipt"]}
                interrupted = browse(**fields)
                if failure != "lost-reply":
                    self.assertEqual([failure], interrupted["reasonCodes"])
                    self.assertTrue(interrupted.get("pageRetryable"))
                # Discard the reply as a browser would after losing the connection.
                recovered = browse(**fields, explicitRetry=True)
                self.assertTrue(recovered["isSuccess"], recovered)
                self.assertEqual("fresh", recovered["assets"][0]["selectionRef"])
                self.assertNotEqual(first["pageReceipt"], recovered["pageReceipt"])
                self.assertFalse(browse(**fields, explicitRetry=True)["isSuccess"])
                self.assertTrue(browse(continuationToken="B", pageReceipt=recovered["pageReceipt"])["isSuccess"])
                self.assertEqual(4, engine.call_count)
                self.assertEqual(engine.call_args_list[1], engine.call_args_list[2])
                for call in engine.call_args_list:
                    self.assertNotIn("pageReceipt", str(call))
                    self.assertNotIn("explicitRetry", str(call))

    def test_callback_allows_cross_site_navigation_but_never_reflects_secrets(self):
        calls = []
        def callback(query):
            calls.append(query)
            return {"isSuccess": True, "code": "private-code"}
        self.client.complete_callback = callback
        request = Request(self.url + "/oauth/callback/google-drive?state=s&code=private-code&scope=drive",
                          headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"})
        with self.opener.open(request) as response:
            body = response.read().decode()
            self.assertIn("return to the test app", body)
            self.assertNotIn("private-code", body)
            self.assertNotIn("Set-Cookie", response.headers)
        self.assertEqual([{"state": "s", "code": "private-code"}], calls)

    def test_callback_forwards_denial_without_informational_provider_fields(self):
        calls = []
        self.client.complete_callback = lambda query: calls.append(query) or {"isSuccess": False}
        with self.assertRaises(HTTPError) as error:
            self.opener.open(self.url + "/oauth/callback/google-drive?state=s&error=access_denied&error_description=private-detail&error_uri=https%3A%2F%2Fexample.com")
        self.assertEqual(400, error.exception.code)
        body = error.exception.read().decode()
        self.assertIn("Google sign-in did not complete", body)
        self.assertNotIn("private-detail", body)
        error.exception.close()
        self.assertEqual([{"state": "s", "error": "access_denied"}], calls)

    def test_interrupted_callback_checks_original_status_without_replaying_consent(self):
        csrf = self.bootstrap()
        client = DriveClient(Config("http://127.0.0.1:8765", "token", "product", "env",
                                    "tenant", "workspace", "consumer", user_id="user"))
        self.client.execute = client.execute
        self.client.complete_callback = client.complete_callback
        reply = {"httpStatus": 200, "isSuccess": True, "providerId": "google-drive", "state": "attempt"}
        pending = {**reply, "status": "pending",
                   "authorizationUrl": "https://accounts.google.com/o/oauth2/v2/auth?client_id=test&state=attempt"}
        connection = {"connectionId": "current", "providerId": "google-drive",
                      "ownerScope": client.config.owner_scope, "credentialState": "configured"}
        connected = {**reply, "status": "connected", "connection": {**connection, "signInMode": "user_oauth"}}
        roster = {"httpStatus": 200, "isSuccess": True,
                  "connections": [{**connection, "mode": "user_oauth", "state": "ready", "hasCredentialRef": True}]}

        def action(name):
            with self.post({"action": name, "payload": {}}, csrf=csrf) as response:
                return json.load(response)

        for failure in (DriveClientError("engine_request_timeout"), DriveClientError("engine_unreachable"),
                        {"isSuccess": False, "reasonCodes": ["engine_invalid_response"]}):
            with self.subTest(failure=failure), mock.patch.object(client, "_request", side_effect=[
                    pending, failure, connected, roster]) as engine:
                self.assertTrue(action("start")["isSuccess"])
                for _ in range(2):
                    with self.assertRaises(HTTPError) as error:
                        self.opener.open(self.url + "/oauth/callback/google-drive?state=attempt&code=private-code")
                    with error.exception as response:
                        self.assertEqual(400, response.code)
                        body = response.read().decode()
                        self.assertIn("Check sign-in result", body)
                        self.assertNotIn("private-code", body)
                        self.assertNotIn("Set-Cookie", response.headers)
                self.assertEqual(2, engine.call_count)
                self.assertTrue(action("status")["isSuccess"])
                self.assertEqual({"state": "attempt"}, engine.call_args.kwargs["query"])
                self.assertEqual("current", action("connections")["signedInConnectionId"])
                self.assertEqual(4, engine.call_count)

    def test_denial_with_lost_relay_reply_requires_current_state(self):
        client = DriveClient(Config("http://127.0.0.1:8765", "token", "product", "env",
                                    "tenant", "workspace", "consumer", user_id="user"))
        self.client.complete_callback = client.complete_callback
        pending = {"httpStatus": 200, "isSuccess": True, "providerId": "google-drive",
                   "state": "current", "status": "pending",
                   "authorizationUrl": "https://accounts.google.com/o/oauth2/v2/auth?client_id=test&state=current"}
        with mock.patch.object(client, "_request", side_effect=[pending, DriveClientError("engine_request_timeout")]) as engine:
            self.assertTrue(client.execute("start")["isSuccess"])
            for state, expected in (("old", "Check sign-in result"), ("current", "sign in again"),
                                    ("current", "Check sign-in result")):
                with self.assertRaises(HTTPError) as error:
                    self.opener.open(self.url + "/oauth/callback/google-drive?state=" + state + "&error=access_denied")
                with error.exception as response:
                    self.assertEqual(400, response.code)
                    body = response.read().decode()
                    self.assertIn(expected, body)
                    self.assertNotIn("access_denied", body)
            self.assertEqual(2, engine.call_count)

    def test_callback_accepts_google_issuer_without_forwarding_it(self):
        calls = []
        self.client.complete_callback = lambda query: calls.append(query) or {"isSuccess": True}
        with self.opener.open(self.url + "/oauth/callback/google-drive?state=s&code=c&iss=https%3A%2F%2Faccounts.google.com&scope=drive") as response:
            self.assertEqual(200, response.status)
        self.assertEqual([{"state": "s", "code": "c"}], calls)

    def test_callback_rejects_unexpected_or_duplicate_issuers(self):
        calls = []
        self.client.complete_callback = lambda query: calls.append(query) or {"isSuccess": True}
        for issuer in ("https%3A%2F%2Fevil.invalid", "", "https%3A%2F%2Faccounts.google.com&iss=https%3A%2F%2Faccounts.google.com"):
            with self.subTest(issuer=issuer):
                with self.assertRaises(HTTPError) as error:
                    self.opener.open(self.url + "/oauth/callback/google-drive?state=s&code=c&iss=" + issuer)
                self.assertEqual(400, error.exception.code)
                error.exception.close()
        self.assertEqual([], calls)

    def test_callback_rejects_duplicate_keys_bad_hosts_and_subresource_requests(self):
        calls = []
        self.client.complete_callback = lambda query: calls.append(query) or {"isSuccess": True}
        for path, headers in (("?state=s&state=t&code=c", {}),
                              ("?state=s&code=c", {"Host": "evil.invalid"}),
                              ("?state=s&code=c", {"Sec-Fetch-Mode": "no-cors"}),
                              ("?state=s&code=c&unexpected=x", {}),
                              ("?state=s&code=" + "x" * 17000, {})):
            with self.subTest(headers=headers, length=len(path)):
                with self.assertRaises(HTTPError) as error:
                    self.opener.open(Request(self.url + "/oauth/callback/google-drive" + path, headers=headers))
                error.exception.close()
        self.assertEqual([], calls)

    def test_callback_failure_and_exception_do_not_report_success(self):
        for behavior in (lambda query: {"isSuccess": False}, lambda query: {"isSuccess": "true"}):
            self.client.complete_callback = behavior
            with self.assertRaises(HTTPError) as error:
                self.opener.open(self.url + "/oauth/callback/google-drive?state=s&code=c")
            self.assertEqual(400, error.exception.code)
            self.assertNotIn("c=", error.exception.read().decode())
            error.exception.close()

    def test_real_loopback_request_reaches_client(self):
        csrf = self.bootstrap()
        with self.post({"action": "readiness", "payload": {}}, csrf=csrf) as response:
            self.assertTrue(json.load(response)["isSuccess"])
        self.assertEqual([("readiness", {})], self.client.calls)

    def test_canonical_browse_payload_reaches_client_without_legacy_view(self):
        csrf = self.bootstrap()
        payload = {
            "action": "browse",
            "payload": {
                "connectionId": "connection:opaque",
                "locationKind": "folder",
                "locationRef": "folder:opaque",
                "driveId": "drive:opaque",
                "pageSize": "100",
                "continuationToken": "cursor:opaque",
            },
        }
        with self.post(payload, csrf=csrf) as response:
            self.assertTrue(json.load(response)["isSuccess"])
        self.assertEqual([("browse", payload["payload"])], self.client.calls)

    def test_canonical_acquire_publication_payload_is_allowlisted(self):
        csrf = self.bootstrap()
        publication = {
            "fileName": "study.dcm",
            "role": "source",
            "kind": "SourceMedia",
            "classification": "Restricted",
            "subjectIds": [],
            "allowedPurposes": ["diagnostic"],
            "consentRequiredPurposes": [],
            "retentionPolicyId": "policy:test",
            "retentionClass": "Tier1_Operational",
            "idempotencyKey": "attempt:test",
        }
        payload = {"action": "acquire", "payload": {
            "connectionId": "connection:opaque", "selectionRef": "selection:opaque",
            "maximumBytes": "1024", "maximumDurationSeconds": "60", "artifactId": "artifact:test",
            "publication": publication,
        }}
        with self.post(payload, csrf=csrf) as response:
            self.assertTrue(json.load(response)["isSuccess"])
        self.assertEqual([("acquire", payload["payload"])], self.client.calls)

    def test_publication_nested_unknown_property_is_rejected_before_client(self):
        csrf = self.bootstrap()
        payload = {"action": "acquire", "payload": {
            "selectionRef": "selection:opaque",
            "publication": {"fileName": "x", "providerToken": "secret"},
        }}
        with self.assertRaises(HTTPError) as error:
            self.post(payload, csrf=csrf)
        self.assertEqual(400, error.exception.code)
        error.exception.close()
        self.assertEqual([], self.client.calls)

    def test_cross_origin_request_never_reaches_engine(self):
        csrf = self.bootstrap()
        with self.assertRaises(HTTPError) as error:
            self.post({"action": "start"}, "https://evil.invalid", csrf)
        self.assertEqual(403, error.exception.code)
        error.exception.close()
        self.assertEqual([], self.client.calls)

    def test_missing_csrf_never_reaches_engine(self):
        self.bootstrap()
        with self.assertRaises(HTTPError) as error:
            self.post({"action": "start"})
        self.assertEqual(403, error.exception.code)
        error.exception.close()

    def test_dns_rebinding_host_is_rejected(self):
        with self.assertRaises(HTTPError) as error:
            self.opener.open(Request(self.url + "/", headers={"Host": "attacker.invalid"}))
        self.assertEqual(403, error.exception.code)
        error.exception.close()

    def test_oversized_request_is_rejected(self):
        csrf = self.bootstrap()
        with self.assertRaises(HTTPError) as error:
            self.post({"action": "assets", "payload": {"collectionRef": "x" * 70000}}, csrf=csrf)
        self.assertEqual(413, error.exception.code)
        error.exception.close()

    def test_graph_cancel_idempotency_intent_is_allowlisted(self):
        csrf = self.bootstrap()
        payload = {"action": "graphCancel", "payload": {"graphKind": "browse", "idempotencyKey": "cancel-1"}}
        with self.post(payload, csrf=csrf) as response:
            self.assertTrue(json.load(response)["isSuccess"])
        self.assertEqual([("graphCancel", payload["payload"])], self.client.calls)

    def test_graph_watch_accepts_bounded_cursor_and_scope_handle(self):
        csrf = self.bootstrap()
        cursor = {
            "contractVersion": 1,
            "scope": {"tenantId": "tenant", "scopeId": "scope"},
            "jobCursors": [{"schemaVersion": 1, "job": {"jobId": "job"}, "afterSequence": 0}],
        }
        payload = {"action": "graphWatch", "payload": {
            "graphKind": "browse", "graphScopeId": "scope",
            "graphInvocationRef": "a" * 64, "graphCursor": cursor,
        }}
        with self.post(payload, csrf=csrf) as response:
            self.assertTrue(json.load(response)["isSuccess"])
        self.assertEqual([("graphWatch", payload["payload"])], self.client.calls)

    def test_graph_watch_rejects_unstructured_cursor_before_client(self):
        csrf = self.bootstrap()
        with self.assertRaises(HTTPError) as error:
            self.post({"action": "graphWatch", "payload": {"graphCursor": "not-json-object"}}, csrf=csrf)
        self.assertEqual(400, error.exception.code)
        error.exception.close()
        self.assertEqual([], self.client.calls)

    def test_graph_cancel_rejects_unknown_control_plan_or_non_string_intent(self):
        csrf = self.bootstrap()
        for payload in ({"graphKind": "browse", "controlPlan": {"operation": "cancel"}},
                        {"graphKind": "browse", "idempotencyKey": True}):
            with self.subTest(payload=payload):
                with self.assertRaises(HTTPError) as error:
                    self.post({"action": "graphCancel", "payload": payload}, csrf=csrf)
                self.assertEqual(400, error.exception.code)
                error.exception.close()
        self.assertEqual([], self.client.calls)

    def test_delete_requires_explicit_artifact_reference_and_metadata(self):
        csrf = self.bootstrap()
        for payload, reason in (
            ({}, "retained_artifact_id_required"),
            ({"artifactId": "artifact-1"}, "delete_purpose_required"),
            ({"artifactId": "artifact-1", "purpose": "cleanup"}, "delete_idempotency_key_required"),
            ({"artifactId": "bad/id", "purpose": "cleanup", "idempotencyKey": "delete-1"}, "retained_artifact_id_required"),
        ):
            with self.subTest(reason=reason):
                with self.assertRaises(HTTPError) as error:
                    self.post({"action": "delete", "payload": payload}, csrf=csrf)
                self.assertEqual(400, error.exception.code)
                self.assertIn(reason, error.exception.read().decode())
                error.exception.close()
        payload = {"artifactId": "artifact-1", "purpose": "cleanup", "idempotencyKey": "delete-1"}
        with self.post({"action": "delete", "payload": payload}, csrf=csrf) as response:
            self.assertTrue(json.load(response)["isSuccess"])
        self.assertEqual([("delete", payload)], self.client.calls)

    def test_catalog_needs_only_the_current_account_and_acquired_reference(self):
        csrf = self.bootstrap()
        target = {"connectionId": "fixture-a", "retainedArtifactId": "fixture-1"}
        for payload in ({"artifactId": "fixture-1"}, {"retainedArtifactId": "fixture-1"},
                        {**target, "artifactId": "fixture-2"}, {**target, "revision": 4},
                        {**target, "purpose": "untrusted"}, {**target, "connectionId": ""},
                        {**target, "retainedArtifactId": "bad/id"}):
            with self.subTest(payload=payload):
                with self.assertRaises(HTTPError) as rejected:
                    self.post({"action": "dicomCatalog", "payload": payload}, csrf=csrf)
                self.assertEqual(400, rejected.exception.code)
                rejected.exception.close()
        self.assertEqual([], self.client.calls)
        with self.post({"action": "dicomCatalog", "payload": target}, csrf=csrf) as response:
            self.assertEqual("no-store", response.headers["Cache-Control"])
            self.assertIs(json.load(response)["isSuccess"], True)
        self.assertEqual([("dicomCatalog", target)], self.client.calls)

    def test_frame_needs_only_the_current_account_and_acquired_reference(self):
        csrf = self.bootstrap()
        target = {"connectionId": "fixture-a", "retainedArtifactId": "fixture-1"}
        for payload in ({**target, "memberPath": "untrusted"}, {**target, "selectionGeneration": 1},
                        {"artifactId": "fixture-1"}, {"retainedArtifactId": "fixture-1"},
                        {**target, "artifactId": "fixture-2"}, {**target, "revision": 4},
                        {**target, "purpose": "untrusted"}, {**target, "connectionId": ""},
                        {**target, "retainedArtifactId": "bad/id"}):
            with self.subTest(payload=payload):
                with self.assertRaises(HTTPError) as rejected:
                    self.post({"action": "dicomFrame", "payload": payload}, csrf=csrf)
                self.assertEqual(400, rejected.exception.code)
                rejected.exception.close()
        self.assertEqual([], self.client.calls)
        with self.post({"action": "dicomFrame", "payload": target}, csrf=csrf) as response:
            self.assertEqual("no-store", response.headers["Cache-Control"])
            self.assertIs(json.load(response)["isSuccess"], True)
        self.assertEqual([("dicomFrame", target)], self.client.calls)

    def test_unknown_action_is_rejected(self):
        csrf = self.bootstrap()
        with self.assertRaises(HTTPError) as error:
            self.post({"action": "not-an-action"}, csrf=csrf)
        self.assertEqual(400, error.exception.code)
        error.exception.close()
        self.assertEqual([], self.client.calls)

    def test_payload_cannot_override_scope_or_exceed_schema(self):
        csrf = self.bootstrap()
        for payload in ({"tenantId": "other"}, {"assetId": "x" * 4097}, {"connectionId": 3}):
            with self.subTest(payload_type=list(payload)):
                with self.assertRaises(HTTPError) as error:
                    self.post({"action": "assets", "payload": payload}, csrf=csrf)
                self.assertEqual(400, error.exception.code)
                error.exception.close()
        self.assertEqual([], self.client.calls)

    def test_unknown_request_property_is_rejected(self):
        csrf = self.bootstrap()
        with self.assertRaises(HTTPError) as error:
            self.post({"action": "readiness", "baseUrl": "https://evil.invalid"}, csrf=csrf)
        self.assertEqual(400, error.exception.code)
        error.exception.close()
        self.assertEqual([], self.client.calls)

    def test_session_requires_cookie(self):
        with self.assertRaises(HTTPError) as error:
            self.opener.open(self.url + "/session")
        self.assertEqual(403, error.exception.code)
        error.exception.close()

    def test_engine_exception_is_not_exposed(self):
        def fail(*args):
            raise RuntimeError("access_token=private")
        self.client.execute = fail
        csrf = self.bootstrap()
        with self.post({"action": "readiness"}, csrf=csrf) as response:
            body = response.read().decode()
        self.assertNotIn("private", body)
        self.assertIn("diagnostic_request_failed", body)

    def test_sanitized_client_validation_reason_reaches_ui(self):
        self.client.execute = lambda action, payload: (_ for _ in ()).throw(ValueError("graph_cancel_idempotency_key_required"))
        csrf = self.bootstrap()
        with self.post({"action": "graphCancel", "payload": {"graphKind": "browse", "idempotencyKey": "cancel-1"}}, csrf=csrf) as response:
            body = response.read().decode()
        self.assertIn("graph_cancel_idempotency_key_required", body)
        self.assertNotIn("ValueError", body)


if __name__ == "__main__":
    unittest.main()

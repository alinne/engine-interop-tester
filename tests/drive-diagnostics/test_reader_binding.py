"""Synthetic role separation at the real loopback HTTPS transport boundary."""
from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest import mock

import test_drive_read_transport as transport
import test_frame_check as frames

engine, route = transport.engine, transport.route
CATALOG = "ENGINE_DICOM_CATALOG_ACCESS_TOKEN"
FRAME = "ENGINE_DICOM_FRAME_ACCESS_TOKEN"
DRIVE = "ENGINE_ACCESS_TOKEN"
INSTANCE = "d937bd49-f632-4b5e-be82-df3d035da0ee"
PRINCIPALS = {"inspect": "principal-inspect", "dicomCatalog": "isolated-dicom-catalog",
              "dicomFrame": "isolated-dicom-frame"}
PROFILES = {
    "inspect": ("fixture-token", "Integration", "media-artifact.read"),
    "dicomCatalog": ("fixture-catalog", "DicomCatalogReader", "media-artifact.dicom-catalog.read"),
    "dicomFrame": ("fixture-frame", "DicomFrameReader", "media-artifact.dicom-frame.read"),
}


def environment(config):
    return {"ENGINE_BASE_URL": config.base_url, "ENGINE_CERTIFICATE_SHA256": config.certificate_sha256,
            "ENGINE_CONSUMER_ID": config.consumer_id, "ENGINE_PRODUCT_ID": config.product_id,
            "ENGINE_ENVIRONMENT_ID": config.environment_id, "ENGINE_TENANT_ID": config.tenant_id,
            "ENGINE_WORKSPACE_ID": config.workspace_id, "ENGINE_USER_ID": config.user_id,
            DRIVE: PROFILES["inspect"][0], CATALOG: PROFILES["dicomCatalog"][0], FRAME: PROFILES["dicomFrame"][0]}


class ReaderBindingTests(unittest.TestCase):
    def setUp(self):
        harness = frames.FrameCheckTests()
        self.addCleanup(harness.doCleanups)
        harness.setUp()
        case, _ = harness._frame_server()
        self.case = case
        self.env = environment(case.client.config)
        self.calls = []
        self.mutations = {}
        self.setup_client(self.env)
        case.srv.medical_auth = {route(key): "Bearer " + profile[0] for key, profile in PROFILES.items()}
        calls, mutations = self.calls, self.mutations
        now = datetime.now(timezone.utc)

        class RoleHandler(case.srv.RequestHandlerClass):
            def transfer(self):
                path = self.path.split("?", 1)[0]
                slot = next((name for name, (token, _, _) in PROFILES.items()
                             if self.headers.get_all("Authorization") == ["Bearer " + token]), None)
                if self.headers.get("X-Linnaeus-Consumer-Id") != "consumer" or slot is None:
                    raise AssertionError("unrecognized synthetic caller")
                if path != route("whoAmI"):
                    calls.append((slot, path))
                    if slot != "inspect" and path != route(slot):
                        raise AssertionError("reader sent to unrelated operation")
                    if path not in self.server.medical_auth or self.headers["Authorization"] == self.server.medical_auth[path]:
                        return super().transfer()
                    status, data = 403, b""
                else:
                    if self.command != "GET" or self.path != path or self.headers.get("Cache-Control") != "no-store":
                        raise AssertionError("unexpected identity request")
                    calls.append((slot, path))
                    _, role, scope = PROFILES[slot]
                    identity = {"principal": PRINCIPALS[slot], "role": role, "scopes": [scope],
                                "sessionId": "session-" + slot, "tenantId": "tenant", "instanceId": INSTANCE,
                                "issuedAtUtc": (now - timedelta(minutes=1)).isoformat(),
                                "expiresAtUtc": (now + timedelta(minutes=5)).isoformat()}
                    edit = mutations.get((slot, calls.count((slot, path))), {})
                    if callable(edit):
                        edit = edit()
                    status = 403 if edit is None else 200
                    data = json.dumps({**identity, **(edit or {})}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()
                self.wfile.write(data)

        case.srv.RequestHandlerClass = RoleHandler

    def setup_client(self, env):
        client = engine.DriveClient(engine.Config.from_env(env), timeout=2)
        client._connection_ids = {"conn-1"}
        client._selection_refs["conn-1"] = {"selection-1"}
        self.case.client = client

    def check(self, action="dicomFrame", *, success=False, control=None, **payload):
        result = self.case.client.execute(action, {**self.case.target, **payload}, read_control=control)
        self.assertIsNone(self.case.client._active_read)
        self.assertIsNone(self.case.client._active_iso)
        self.assertIs(result["isSuccess"], success, result)
        if not success:
            self.assertEqual(set(result), {"action", "isSuccess", "reasonCodes"})
        for private in ("fixture", "principal-", "isolated-", "session-", INSTANCE, "private-member", "DicomFrameReader"):
            self.assertNotIn(private, json.dumps(result))
        return result

    def test_roles_are_bound_to_exact_paths_and_source_is_rechecked(self):
        self.case.acquire()
        self.assertTrue(self.case.attempt("normal")["isSuccess"])
        self.assertTrue(all(slot == "inspect" for slot, _ in self.calls))
        self.calls.clear()
        answer = self.check(success=True)
        self.assertTrue(answer["frameDeliveryVerified"])
        self.assertFalse(answer["displayVerified"] or answer["openVerified"])
        self.assertEqual([(name, route(name)) for name in
                          ("inspect", "dicomCatalog", "inspect", "dicomFrame", "inspect")],
                         [(s, p) for s, p in self.calls if p != route("whoAmI")])
        for name in PROFILES:
            reads = [i for i, pair in enumerate(self.calls) if pair == (name, route(name))]
            checks = [i for i, pair in enumerate(self.calls) if pair == (name, route("whoAmI"))]
            self.assertLess(min(checks), min(reads))
            self.assertGreater(max(checks), max(reads))

    def test_catalog_only_never_uses_a_different_credential_for_frame(self):
        self.setup_client({k: v for k, v in self.env.items() if k != FRAME})
        self.case.acquire()
        self.check("dicomCatalog", success=True)
        self.calls.clear()
        self.check()
        self.assertEqual([], self.calls)

    def test_frame_without_catalog_is_rejected_at_startup(self):
        with self.assertRaisesRegex(engine.DriveClientError, "invalid_engine_reader_configuration"):
            self.setup_client({k: v for k, v in self.env.items() if k != CATALOG})
        self.assertEqual([], self.calls)

    def test_config_rejects_ambiguous_or_unsafe_slots_and_redacts_secrets(self):
        for updates in ({FRAME: ""}, {CATALOG: " "}, {CATALOG: "trailing "}, {FRAME: "a\r\nb"},
                        {FRAME: self.env[DRIVE]}, {CATALOG: self.env[FRAME]}, {CATALOG: "a"*8193},
                        {FRAME: "π"}, {"ENGINE_BASE_URL": "http://127.0.0.1"},
                        {"ENGINE_CERTIFICATE_SHA256": ""}):
            with self.subTest(fields=list(updates)), self.assertRaises(engine.DriveClientError):
                engine.Config.from_env({**self.env, **updates})
        self.assertNotIn("fixture-token", repr(self.case.client.config))
        self.assertNotIn("fixture-catalog", repr(self.case.client.config))
        self.assertNotIn("fixture-frame", repr(self.case.client.config))

    def test_identity_before_read_is_same_tenant_instance_and_distinct_session(self):
        self.case.acquire()
        for slot in PROFILES:
            for change in (None, {"tenantId": "Tenant"}, {"instanceId": None}, {"principal": ""},
                           {"sessionId": ""}, {"scopes": []}, {"expiresAtUtc": "2020-01-01T00:00:00Z"},
                           {"issuedAtUtc": "unknown"}, {"issuedAtUtc": "2020-01-01T00:00:00+00:61"},
                           {"role": "MediaArtifactPublisher"}, {"role": "mediaartifactpublisher"}):
                with self.subTest(slot=slot, change=change):
                    self.calls.clear()
                    self.mutations[(slot, 1)] = change
                    self.check()
                    self.assertNotIn((slot, route(slot)), self.calls)
                    self.mutations.clear()
        for slot in ("dicomCatalog", "dicomFrame"):
            for change in ({"instanceId": "04c26978-0bc7-42f9-b63e-8047351e64d7"},
                           {"scopes": [PROFILES[slot][2], "media-artifact.write"]},
                           {"role": "DicomSelectedOriginalReader"}, {"sessionId": "session-inspect"},
                           {"principal": "principal-inspect"}):
                with self.subTest(slot=slot, change=change):
                    self.calls.clear()
                    self.mutations[(slot, 1)] = change
                    self.check()
                    self.assertNotIn((slot, route(slot)), self.calls)
                    self.mutations.clear()

    def test_changed_post_read_identity_withholds_success_and_does_not_cache(self):
        self.case.acquire()
        for slot in PROFILES:
            for field, value in (("sessionId", "changed"), ("principal", "changed"), ("tenantId", "changed"),
                                 ("instanceId", "04c26978-0bc7-42f9-b63e-8047351e64d7"),
                                 ("issuedAtUtc", "2020-01-01T00:00:00Z"),
                                 ("expiresAtUtc", "2099-01-01T00:00:00Z")):
                with self.subTest(slot=slot, field=field):
                    self.calls.clear()
                    self.mutations[(slot, 2)] = {field: value}
                    self.check()
                    self.assertIn((slot, route(slot)), self.calls)
                    self.mutations.clear()
                    self.check(success=True)

    def test_authorization_denial_does_not_retry_with_another_role(self):
        self.case.acquire()
        for key, mode in (("dicomCatalog", "deny-catalog"), ("dicomFrame", "deny-frame")):
            self.calls.clear()
            self.case.srv.mode = mode
            self.check()
            self.assertEqual([key], [s for s, path in self.calls if path == route(key)])
            if key == "dicomCatalog":
                self.assertFalse(any(p == route("dicomFrame") for _, p in self.calls))

    def test_wrong_reader_route_or_browser_supplied_selector_never_dispatches(self):
        self.case.acquire()
        self.calls.clear()
        self.check(reader="dicomFrame")
        self.assertFalse(self.calls)
        original = self.case.client._operation
        for slot in PROFILES:
            for change in ({"path": route("acquire") + "/{artifactId}"}, {"visibility": "private"},
                           {"operationId": "other"}):
                def corrupt(name):
                    return {**original(name), **(change if name == slot else {})}
                with self.subTest(slot=slot, change=change), mock.patch.object(self.case.client, "_operation", corrupt):
                    self.calls.clear()
                    self.check()
                    self.assertFalse(self.calls)

    def test_session_reset_during_reader_identification_stops_before_post(self):
        self.case.acquire()

        def reset():
            self.case.client.clear_local_session()
            return {}
        self.mutations[("dicomCatalog", 1)] = reset
        self.check()
        self.assertIn(("dicomCatalog", route("whoAmI")), self.calls)
        self.assertFalse(any(path in (route("dicomCatalog"), route("dicomFrame")) for _, path in self.calls))

    def test_cancel_during_reader_identity_closes_slot_and_requires_fresh_identity(self):
        self.case.acquire()
        for slot in ("dicomCatalog", "dicomFrame"):
            control = engine.VerifiedReadControl()
            self.calls.clear()

            def cancel():
                control.cancel()
                return {}
            self.mutations[(slot, 1)] = cancel
            answer = self.check(control=control)
            self.assertEqual(["engine_verified_read_cancelled"], answer["reasonCodes"])
            self.assertIn((slot, route("whoAmI")), self.calls)
            self.assertFalse(any(path == route(slot) for _, path in self.calls))
            self.mutations.clear()
            self.calls.clear()
            self.check(success=True)
            self.assertIn((slot, route("whoAmI")), self.calls)

    def test_changed_source_or_permission_loss_stops_before_frame_reader(self):
        self.case.acquire()
        for mode in ("changed", "revoked"):
            self.calls.clear()
            self.case.srv.calls.clear()
            self.case.srv.mode = mode
            self.check()
            self.assertIn(("dicomCatalog", route("dicomCatalog")), self.calls)
            self.assertNotIn(("dicomFrame", route("whoAmI")), self.calls)
            self.assertFalse(any(path == route("dicomFrame") for _, path in self.calls))
            self.calls.clear()
            self.check()
            self.assertEqual([], self.calls)
            self.case.srv.calls.clear()
            self.assertTrue(self.case.attempt("normal")["isSuccess"])
            self.check(success=True)

    def test_inspection_may_have_drive_access_but_no_medical_read_scope(self):
        self.case.acquire()
        for extra in ("read_cloud_media", PROFILES["dicomCatalog"][2], PROFILES["dicomFrame"][2]):
            self.calls.clear()
            for index in (1, 2):
                self.mutations[("inspect", index)] = {"scopes": ["media-artifact.read", extra]}
            allowed = extra == "read_cloud_media"
            self.check(success=allowed)
            if not allowed:
                self.assertEqual([("inspect", route("whoAmI"))], self.calls)

    def test_role_and_scope_cannot_substitute_for_the_expected_reader_principal(self):
        self.case.acquire()
        for slot in PROFILES:
            wrong = ("isolated-iso-publisher", PRINCIPALS["dicomFrame"]) if slot == "inspect" else (
                "another-reader", PRINCIPALS[slot].upper(),
                PRINCIPALS["dicomFrame" if slot == "dicomCatalog" else "dicomCatalog"])
            for principal in wrong:
                with self.subTest(slot=slot, principal=principal):
                    self.calls.clear()
                    self.mutations.clear()
                    for index in (1, 2):
                        self.mutations[(slot, index)] = {"principal": principal}
                    self.check()
                    self.assertIn((slot, route("whoAmI")), self.calls)
                    self.assertNotIn((slot, route(slot)), self.calls)

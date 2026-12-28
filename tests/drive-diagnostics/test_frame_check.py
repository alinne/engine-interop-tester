"""Synthetic correspondence checks. No media, Engine runtime or external account needed."""
import base64
import hashlib
import io
import json
import sys
import time
import unittest
from dataclasses import replace
from unittest import mock

import test_drive_optional_capabilities as fixtures


module = fixtures.module
GENERATION = 2**63 - 1
SOP = "1.2.840.10008.5.1.4.1.1.7"
SYNTAX = "1.2.840.10008.1.2.1"
FRAME_TYPE = "application/vnd.verified-dicom-frame.v1+json"
PIXELS = bytes([0, 1, 254, 255])


class FrameCheckTests(unittest.TestCase):
    def setUp(self):
        self.enter_path = mock.patch.object(sys, "path", [str(fixtures.MODULE.parent), *sys.path])
        self.enter_path.start()
        self.addCleanup(self.enter_path.stop)
        f = self.fixture = fixtures.OptionalDriveCapabilityTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.client = f._catalog_client()
        self.assertTrue(f._publish_source(self.client)["isSuccess"])
        self.catalog = f._catalog_document()
        self.instance = self.catalog["inspection"]["discoveredInstances"][0]
        self.instance.update(sopClassUid=SOP, transferSyntaxUid=SYNTAX, reportedModality="OT",
                             reportedNumberOfFrames=1)

    def envelope(self):
        metadata = {k: v for k, v in self.instance.items() if k != "reportedNumberOfFrames"}
        metadata["disposition"] = 0
        frame = {"schemaVersion": 1, "profileId": "dicom-part10-evrle-sc-uint8-mono2-single-frame-v1",
                 "selection": {"memberPath": metadata["path"], "memberSha256": metadata["sha256"],
                               "studyInstanceUid": "1.2.3", "seriesInstanceUid": "1.2.3.4",
                               "sopInstanceUid": "1.2.3.4.5", "frameIndex": 0},
                 "sopClassUid": SOP, "transferSyntaxUid": SYNTAX, "width": 2, "height": 2,
                 "rowStrideBytes": 2, "pixelByteCount": 4, "pixelSha256": hashlib.sha256(PIXELS).hexdigest()}
        return {"contractVersion": "dicom-verified-local-frame-delivery-v1",
                "descriptor": {"schemaVersion": 1, "source": {"tenantId": "tenant", **self.catalog["source"]},
                               "selectionGeneration": GENERATION, "metadata": metadata, "frame": frame},
                "pixels": base64.b64encode(PIXELS).decode()}

    @staticmethod
    def response(raw, content, headers=None):
        stream = io.BytesIO(raw)
        reply = mock.Mock(status=200)
        reply.getheader = {"Content-Type": content, "Content-Length": str(len(raw)),
                           "Cache-Control": "no-store", "Pragma": "no-cache",
                           "X-Content-Type-Options": "nosniff", **(headers or {})}.get
        reply.read.side_effect = stream.read
        reply.read1.side_effect = stream.read1
        return reply

    def check(self, *, raw=None, headers=None, inspect=None, interrupt=None):
        replies = [self.response(json.dumps(self.catalog).encode(), "application/vnd.verified-dicom-catalog.v1+json"),
                   self.response(json.dumps(self.envelope()).encode() if raw is None else raw, FRAME_TYPE, headers)]
        real = self.client._request
        self.calls = []
        control = self.client.new_read_control()

        def dispatch(method, path, **kwargs):
            self.assertIs(kwargs["read_control"], control)
            if kwargs.get("identity_only"):
                self.assertEqual(("GET", self.client._operation("whoAmI")["path"]), (method, path))
                return {"httpStatus": 200, "tenantId": "tenant"}
            self.calls.append(method)
            if method == "POST":
                return real(method, path, **kwargs)
            if callable(inspect):
                return inspect(len(self.calls))
            return (inspect or {}).get(len(self.calls), self.fixture._inspection())

        def response():
            if interrupt:
                interrupt(len(self.calls), control)
            return replies[self.calls.count("POST") - 1]

        with mock.patch.object(self.client, "_request", side_effect=dispatch), \
                mock.patch.object(module.http.client, "HTTPSConnection") as tls, \
                mock.patch.object(module.secrets, "randbelow", return_value=GENERATION - 1):
            transport = tls.return_value
            transport.sock.getpeercert.return_value = b"test-cert"
            transport.getresponse.side_effect = response
            result = self.client.execute("dicomFrame", self.fixture._catalog_target(), read_control=control)
        self.posts = transport.request.call_args_list
        self.assertEqual(len(self.posts), transport.close.call_count)
        for reply in replies[:len(self.posts)]:
            reply.close.assert_called_once_with()
        self.assertIsNone(self.client._active_read)
        self.assertTrue(control._closed)
        return result

    def refused(self, **kwargs):
        result = self.check(**kwargs)
        self.assertIs(result["isSuccess"], False)
        self.assertEqual({"isSuccess", "action", "reasonCodes"}, set(result))
        self.assertEqual("dicomFrame", result["action"])
        self.assertNotIn("private-member", str(result))
        return result["reasonCodes"]

    def test_graph_acquisition_read_catalog_and_frame_keep_observed_revision_distinct(self):
        f = self.fixture
        self.client = f._catalog_client()
        f._pending_submit(self.client)
        self.assertEqual(["catalog_publication_required"], self.refused())
        self.assertEqual([], self.calls)
        f._finish_source(self.client)
        result, calls, _, _ = f._catalog_call(self.client)
        self.assertTrue(result["isSuccess"], result)
        self.assertEqual("graphContent", result["sourceBinding"])
        self.assertFalse(result["openVerified"])
        self.assertEqual(["GET", "POST", "GET"], [call[0] for call in calls])
        frame = self.check()
        self.assertEqual({"action": "dicomFrame", "isSuccess": True, "reasonCodes": [],
                          "sourceBinding": "graphContent", "diagnosticOnly": True,
                          "frameDeliveryVerified": True, "displayVerified": False, "openVerified": False}, frame)
        for post in self.posts:
            body = json.loads(post.kwargs["body"])
            self.assertEqual(9007199254740993, body["revision"])
            self.assertEqual(self.catalog["source"]["sha256"], body["sourceSha256"])
        self.client._clear_connection_bindings()
        self.refused()
        self.assertEqual([], self.calls)

    def test_graph_only_completed_bound_stream_unlocks_iso_checks(self):
        f = self.fixture
        for case in ("unread", "typed", "failed", "cancel-at-close", "retired", "changed", "denied"):
            with self.subTest(case=case):
                self.client = f._catalog_client()
                self.assertTrue(f._recover_source(self.client)["isSuccess"])
                if case != "unread":
                    read, _ = f._read_source(self.client, f._inspection(), alias=case == "typed")
                    self.assertTrue(read["isSuccess"])
                    self.assertFalse(read["acquisitionRevisionVerified"])
                if case == "failed":
                    read, _ = f._read_source(self.client, {**f._inspection(), "revision": 42})
                    self.assertFalse(read["isSuccess"])
                if case == "cancel-at-close":
                    real = self.client._read_bound_artifact
                    def cancel(*args, **kwargs):
                        result = real(*args, **kwargs)
                        self.client._active_read.cancel()
                        return result
                    with mock.patch.object(self.client, "_read_bound_artifact", side_effect=cancel):
                        read, _ = f._read_source(self.client, f._inspection())
                    self.assertEqual(["engine_verified_read_cancelled"], read["reasonCodes"])
                if case == "retired":
                    self.assertTrue(self.client._retire_artifact("artifact-1", self.client._binding_epoch))
                    self.assertTrue(f._recover_source(self.client)["isSuccess"])
                if case in ("changed", "denied"):
                    observation = {"httpStatus": 403} if case == "denied" else {**f._inspection(), "revision": 42}
                    self.assertEqual(["catalog_source_unavailable"], self.refused(inspect={3: observation}))
                    self.assertEqual(["GET", "POST", "GET"], self.calls)
                self.assertEqual(["catalog_publication_required"], self.refused())
                self.assertEqual([], self.calls)

    def _wrong_copy(self, client, *, during=None):
        def copy(*args, **kwargs):
            if during:
                during()
            return {"httpStatus": 200, "artifactId": "artifact-1", "sizeBytes": 13,
                    "sha256": "0" * 64, "reasonCode": "media_artifact_integrity_verified"}

        with mock.patch.object(client, "_request", side_effect=copy):
            return client.execute("materialize", {**self.fixture._catalog_target(), "purpose": "diagnostic",
                                                   "relativeOutputPath": "output/fixture.iso"})

    def test_direct_source_failures_require_a_new_bound_read(self):
        f = self.fixture
        for action in ("inspect", "verify", "materialize", "cancel-at-close"):
            with self.subTest(action=action):
                c = self.client = f._catalog_client()
                self.assertTrue(f._publish_source(c)["isSuccess"])
                if action == "materialize":
                    failure = self._wrong_copy(c)
                elif action == "cancel-at-close":
                    original = c._read_bound_artifact

                    def cancel(*args, **kwargs):
                        value = original(*args, **kwargs)
                        c._active_read.cancel()
                        return value

                    with mock.patch.object(c, "_read_bound_artifact", side_effect=cancel):
                        failure, _ = f._read_source(c, f._inspection())
                    self.assertEqual(["engine_verified_read_cancelled"], failure["reasonCodes"])
                else:
                    replies = ([{**f._inspection(), "revision": 42}] if action == "inspect" else
                               [f._inspection(), {**f._verified_ack(), "verified": False,
                                                 "reasonCode": "media_artifact_integrity_mismatch"}])
                    with mock.patch.object(c, "_request", side_effect=replies):
                        failure = c.execute(action, {**f._catalog_target(), "purpose": "diagnostic"})
                self.assertFalse(failure["isSuccess"])
                self.assertTrue(f._publish_source(c)["isSuccess"])
                with mock.patch.object(c, "_request", return_value=f._inspection()):
                    self.assertTrue(c.execute("inspect", f._catalog_target())["isSuccess"])
                self.assertEqual(["catalog_publication_required"], self.refused())
                self.assertEqual([], self.calls)
                self.assertTrue(f._read_source(c, f._inspection())[0]["isSuccess"])
                self.assertTrue(self.check()["isSuccess"])

    def test_late_failure_does_not_block_a_replacement_receipt_in_the_same_session(self):
        f = self.fixture
        for operation in ("materialize", "inspect", "verifiedRead"):
            with self.subTest(operation=operation):
                c = self.client = f._catalog_client()
                self.assertTrue(f._publish_source(c)["isSuccess"])
                original = c._source_receipts["artifact-1"]

                def rebind(*args, **kwargs):
                    self.assertTrue(c._bind_source("artifact-1", replace(original)))
                    self.assertIsNot(c._source_receipts["artifact-1"], original)
                    return {"httpStatus": 403, "isSuccess": False}

                if operation == "materialize":
                    failure = self._wrong_copy(c, during=rebind)
                else:
                    with mock.patch.object(c, "_request", side_effect=rebind):
                        failure = c.execute(operation, f._catalog_target())
                self.assertFalse(failure["isSuccess"])
                self.assertTrue(self.check()["isSuccess"])

    def test_wrong_copy_invalidates_only_the_overlapping_source_and_owner(self):
        f = self.fixture
        for overlap in ("read", "graph-read", "frame", "other", "reset"):
            with self.subTest(overlap=overlap):
                c = self.client = f._catalog_client()
                if overlap == "graph-read":
                    self.assertTrue(f._recover_source(c)["isSuccess"])
                else:
                    self.assertTrue(f._publish_source(c)["isSuccess"])
                if overlap == "reset":
                    def reset():
                        c.clear_local_session()
                        self.assertTrue(f._publish_source(c)["isSuccess"])

                    self.assertFalse(self._wrong_copy(c, during=reset)["isSuccess"])
                    self.assertTrue(self.check()["isSuccess"])
                    continue
                if overlap == "other":
                    source = replace(c._source_receipts["artifact-1"], connection="conn-2")
                    self.assertTrue(c._bind_source("other", source))
                    with mock.patch.object(c, "_request", return_value={"httpStatus": 403}):
                        self.assertFalse(c.execute("inspect", {"artifactId": "other"})["isSuccess"])
                    self.assertTrue(self.check()["isSuccess"])
                    continue
                method = "_inspect_iso" if overlap == "frame" else "_read_bound_artifact"
                original = getattr(c, method)

                def before_close(*args, **kwargs):
                    result = original(*args, **kwargs)
                    self.assertTrue((result if overlap == "frame" else result[0])["isSuccess"])
                    self.assertFalse(self._wrong_copy(c)["isSuccess"])
                    return result

                with mock.patch.object(c, method, side_effect=before_close):
                    result = self.check() if overlap == "frame" else f._read_source(c, f._inspection())[0]
                self.assertFalse(result["isSuccess"])
                self.assertEqual(["catalog_publication_required"], self.refused())
                self.assertEqual([], self.calls)
                self.assertTrue(f._read_source(c, f._inspection())[0]["isSuccess"])
                self.assertTrue(self.check()["isSuccess"])

    def test_iso_close_rechecks_the_original_source_after_last_inspection(self):
        f = self.fixture
        for graph in (False, True):
            for action in ("dicomCatalog", "dicomFrame"):
                for transition in ("release", "delete", "replacement", "unrelated", "unconfirmed"):
                    with self.subTest(graph=graph, action=action, transition=transition):
                        c = self.client = f._catalog_client()
                        if graph:
                            f._pending_submit(c)
                            f._finish_source(c)
                        else:
                            self.assertTrue(f._publish_source(c)["isSuccess"])
                        inspect = c._inspect_iso

                        def change_before_close(*args, **kwargs):
                            checked = inspect(*args, **kwargs)
                            self.assertTrue(checked["isSuccess"])
                            self.assertIsNotNone(c._active_read)
                            if transition == "replacement":
                                # A new receipt can have equal values without being the original read.
                                source = c._source_receipts["artifact-1"]
                                c._source_receipts["artifact-1"] = replace(source)
                            elif transition == "unrelated":
                                self.assertTrue(c._retire_artifact("other", c._binding_epoch))
                            else:
                                cleanup = "delete" if transition == "delete" else "release"
                                state = "Deleted" if cleanup == "delete" else "Tombstoned"
                                reply = {**f._inspection(), "state": state, "revision": 9007199254740994}
                                if transition == "unconfirmed":
                                    reply["sizeBytes"] += 1
                                result = f._cleanup(c, cleanup, reply)
                                self.assertEqual(transition != "unconfirmed", result["isSuccess"])
                            return checked

                        with mock.patch.object(c, "_inspect_iso", side_effect=change_before_close):
                            result = self.check() if action == "dicomFrame" else f._catalog_call(c)[0]
                        self.assertIsNone(c._active_read)
                        if transition == "unrelated":
                            self.assertTrue(result["isSuccess"])
                        else:
                            self.assertEqual({"action": action, "isSuccess": False,
                                              "reasonCodes": ["catalog_source_unavailable"]}, result)
                            self.assertIsNone(c._verified_graph_source)

    def test_iso_close_blocks_new_checks_until_matching_cleanup_settles(self):
        c, f = self.client, self.fixture
        payload = {**f._catalog_target(), "purpose": "cleanup", "idempotencyKey": "cleanup-5"}
        original = c._request

        def delayed(*args, **kwargs):
            with mock.patch.object(c, "_request", original):
                result, calls, _, _ = f._catalog_call(c)
                self.assertEqual(["catalog_source_unavailable"], result["reasonCodes"])
                self.assertEqual([], calls)
                self.assertEqual(["catalog_source_unavailable"], self.refused())
                self.assertEqual([], self.calls)
            raise module.DriveClientError("engine_request_interrupted")

        with mock.patch.object(c, "_request", side_effect=delayed):
            with self.assertRaises(module.DriveClientError):
                c.execute("delete", payload)
        # A later direct check must inspect the source afresh.
        self.assertTrue(self.check()["isSuccess"])
        self.assertEqual(["GET", "POST", "GET", "POST", "GET"], self.calls)

    def test_pinned_frame_only_projects_a_diagnostic_verdict(self):
        self.assertEqual({"action": "dicomFrame", "isSuccess": True, "reasonCodes": [],
                          "sourceBinding": "publicationRevision", "diagnosticOnly": True,
                          "frameDeliveryVerified": True, "displayVerified": False, "openVerified": False},
                         self.check())
        self.assertEqual(["GET", "POST", "GET", "POST", "GET"], self.calls)
        operation = json.loads(fixtures.MODULE.with_name("contracts.json").read_text())["operations"]["dicomFrame"]
        sent = self.posts[1]
        self.assertEqual(("POST", operation["path"].replace("{artifactId}", "artifact-1")), sent.args)
        self.assertEqual(FRAME_TYPE, sent.kwargs["headers"]["Accept"])
        self.assertEqual({"memberPath": self.instance["path"], "selectionGeneration": GENERATION,
                          "revision": 9007199254740993, "sourceSha256": self.catalog["source"]["sha256"]},
                         json.loads(sent.kwargs["body"]))

    def test_no_member_or_generation_from_the_browser_and_no_foreign_receipt(self):
        target = self.fixture._catalog_target()
        with mock.patch.object(self.client, "_request") as call:
            for changes in ({"memberPath": "untrusted"}, {"selectionGeneration": 1}, {"connectionId": "conn-2"}):
                result = self.client.execute("dicomFrame", {**target, **changes})
                self.assertFalse(result["isSuccess"])
            self.client._clear_connection_bindings()
            self.assertFalse(self.client.execute("dicomFrame", target)["isSuccess"])
            call.assert_not_called()

    def test_unsupported_or_incomplete_catalog_never_dispatches_frame(self):
        for changes in ({"sopClassUid": "1.2"}, {"transferSyntaxUid": "1.2"}, {"reportedNumberOfFrames": 2},
                        {"reportedNumberOfFrames": True}, {"disposition": "Refused"}, {"sha256": "b"*64},
                        {"reportedModality": "bad\n"}):
            with self.subTest(changes=changes), mock.patch.dict(self.instance, changes):
                self.refused()
                self.assertEqual(1, len(self.posts))
        with mock.patch.dict(self.catalog["acceptance"], metadataComplete=False):
            self.refused()
            self.assertEqual(1, len(self.posts))

    def test_unchanged_pixels_cannot_substitute_a_different_source_or_member(self):
        for path, value in (("source.tenantId", "foreign"), ("source.artifactId", "other"),
                            ("source.revision", 9007199254740992), ("source.sha256", "f"*64),
                            ("selectionGeneration", GENERATION - 1), ("schemaVersion", True),
                            ("metadata.disposition", False), ("metadata.reportedModality", "CT"),
                            ("metadata.seriesInstanceUid", "1.2.3.9"), ("frame.selection.memberPath", "another"),
                            ("frame.selection.frameIndex", False), ("frame.selection.memberSha256", "b"*64),
                            ("frame.selection.sopInstanceUid", "1.2.3.4.9"), ("frame.sopClassUid", "1.2"),
                            ("frame.profileId", "other"), ("frame.width", 1.0), ("frame.height", -2),
                            ("frame.rowStrideBytes", 3), ("frame.pixelByteCount", 5),
                            ("frame.pixelSha256", "a"*64), ("frame.extra", "private-member")):
            with self.subTest(path=path):
                envelope = self.envelope()
                target = envelope["descriptor"]
                *parts, key = path.split(".")
                for part in parts:
                    target = target[part]
                target[key] = value
                self.refused(raw=json.dumps(envelope).encode())
                self.assertEqual(2, len(self.posts))
        envelope = self.envelope()
        envelope["descriptor"]["metadata"]["sha256"] = "d"*64
        envelope["descriptor"]["frame"]["selection"]["memberSha256"] = "d"*64
        self.refused(raw=json.dumps(envelope).encode())

    def test_envelope_encoding_declared_size_and_transport_guards(self):
        raw = json.dumps(self.envelope()).encode()
        for corrupt in (raw.replace(b"AAH+/w==", b"AAH+/x=="), raw.replace(b"AAH+/w==", b"AAA+/w=="),
                        raw.replace(b"AAH+/w==", b"AAH+\\/w=="), raw.replace(b"AAH+/w==", b"/w=="),
                        raw.replace(b'"width":', b'"width": 2, "width":'), raw + b"{}"):
            self.assertNotEqual(raw, corrupt)
            self.refused(raw=corrupt)
        for headers in ({"Content-Type": "application/json"}, {"Cache-Control": "public"},
                        {"Pragma": ""}, {"X-Content-Type-Options": "wrong"},
                        {"Content-Encoding": "gzip"}, {"Transfer-Encoding": "chunked"},
                        {"Content-Length": str(len(raw)-1)}, {"Content-Length": str(len(raw)+1)},
                        {"Content-Length": str(12*1024*1024+1)}):
            with self.subTest(headers=headers):
                self.refused(headers=headers)

    def test_partial_representation_cannot_prove_frame_delivery(self):
        self.assertEqual(["frame_read_refused"], self.refused(headers={"Content-Range": "bytes 0-99/200"}))
        self.assertEqual(["GET", "POST", "GET", "POST"], self.calls)

    def test_interrupted_frame_inspection_blocks_only_the_original_receipt(self):
        f = self.fixture
        for index in (1, 3, 5):
            for replaced in (False, True):
                with self.subTest(index=index, replaced=replaced):
                    self.client = f._catalog_client()
                    self.assertTrue(f._publish_source(self.client)["isSuccess"])

                    def inspect(at):
                        if at != index:
                            return f._inspection()
                        if replaced:
                            source = self.client._source_receipts["artifact-1"]
                            self.client._source_receipts["artifact-1"] = replace(source)
                        raise module.DriveClientError("engine_unreachable")

                    self.assertEqual(["frame_transport_failed"], self.refused(inspect=inspect))
                    self.assertEqual(index // 2, len(self.posts))
                    if not replaced:
                        self.assertEqual(["catalog_publication_required"], self.refused())
                        self.assertEqual([], self.calls)
                        self.assertTrue(f._read_source(self.client, f._inspection())[0]["isSuccess"])
                    self.assertTrue(self.check()["isSuccess"])

    def test_recheck_between_posts_and_before_return(self):
        for index in (1, 3, 5):
            for changed in ({"httpStatus": 403}, {**self.fixture._inspection(), "revision": 9007199254740994}):
                with self.subTest(index=index, changed=changed.get("revision")):
                    self.assertEqual(["catalog_source_unavailable"], self.refused(inspect={index: changed}))
                    self.assertEqual(index // 2, len(self.posts))
                    self.assertEqual(["catalog_publication_required"], self.refused())
                    self.assertEqual([], self.calls)
                    self.assertTrue(self.fixture._read_source(self.client, self.fixture._inspection())[0]["isSuccess"])

    def test_cancellation_timeout_and_account_change_withhold_the_verdict(self):
        for index in (2, 4):
            def cancel(at, control):
                if at == index:
                    control.cancel()
            self.assertEqual(["engine_verified_read_cancelled"], self.refused(interrupt=cancel))
            self.assertEqual(index // 2, len(self.posts))
        def expire(at, control):
            if at == 4:
                control._deadline = 0
        self.assertEqual(["engine_verified_read_timeout"], self.refused(interrupt=expire))
        self.refused(interrupt=lambda at, _: self.client._clear_connection_bindings() if at == 2 else None)
        self.assertEqual(1, len(self.posts))

    def test_only_the_final_base64_block_may_be_padded(self):
        prefix, suffix = bytes(49151), b'abc'
        pixels = prefix + suffix
        envelope = self.envelope()
        envelope["descriptor"]["frame"].update(width=2, height=len(pixels)//2, rowStrideBytes=2,
            pixelByteCount=len(pixels), pixelSha256=hashlib.sha256(pixels).hexdigest())
        envelope["pixels"] = base64.b64encode(pixels).decode()
        self.assertTrue(self.check(raw=json.dumps(envelope).encode())["isSuccess"])
        envelope["pixels"] = (base64.b64encode(prefix) + base64.b64encode(suffix)).decode()
        self.refused(raw=json.dumps(envelope).encode())

    def test_first_member_refusal_cannot_silently_substitute_another(self):
        from frame_check import FrameCheck
        # The catalog has already passed the full correspondence check at this boundary.
        first = {**self.instance, "path": "A.dcm", "reportedNumberOfFrames": 2}
        self.catalog["inspection"]["discoveredInstances"].append(first)
        self.catalog["inventory"]["entries"].append({"path": first["path"], "length": 4})
        check = FrameCheck("tenant", "artifact", 1, "a"*64)
        check.select(self.catalog)
        self.assertIsNone(check.request())
        first["reportedNumberOfFrames"] = 1
        check.select(self.catalog)
        self.assertEqual("A.dcm", check.request()["memberPath"])
        check.close()
        self.assertIsNone(check.request())

    def _frame_server(self):
        import test_drive_read_transport as transport

        case = transport.DriveReadTransport()
        case.server_tls, case.client_tls, case.pin = transport.contexts()
        case.addCleanup = self.addCleanup
        case.setUp()
        outer = self
        class FrameHandler(transport.Handler):
            def transfer(self):
                is_frame = self.path == transport.route("dicomFrame")
                if not is_frame and self.path != transport.route("dicomCatalog"):
                    return super().transfer()
                self.server.calls.append(self.path)
                outer.assertEqual("POST", self.command)
                expected_auth = getattr(self.server, "medical_auth", {}).get(self.path, "Bearer fixture-token")
                outer.assertEqual(expected_auth, self.headers["Authorization"])
                outer.assertEqual("no-store", self.headers["Cache-Control"])
                media_type = FRAME_TYPE if is_frame else "application/vnd.verified-dicom-catalog.v1+json"
                outer.assertEqual(media_type, self.headers["Accept"])
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                expected = {"revision": 9007199254740993, "sourceSha256": outer.catalog["source"]["sha256"]}
                document = outer.catalog
                if is_frame:
                    generation = request["selectionGeneration"]
                    outer.assertIs(type(generation), int)
                    outer.assertTrue(0 < generation < 2**63)
                    expected.update(memberPath=outer.instance["path"], selectionGeneration=generation)
                    document = outer.envelope()
                    document["descriptor"]["selectionGeneration"] = generation
                    if self.server.mode == "substitution":
                        document["descriptor"]["metadata"]["seriesInstanceUid"] = "1.2.3.9"
                outer.assertEqual(expected, request)
                if self.server.mode == ("deny-frame" if is_frame else "deny-catalog"):
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.close_connection = True
                    self.end_headers()
                    return
                data = json.dumps(document).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Type", media_type)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Pragma", "no-cache")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()
                if self.server.mode == ("hold" if is_frame else "hold-catalog"):
                    self.wfile.write(data[:10])
                    self.server.entered.set()
                    self.server.advance.wait(1.5)
                    return
                self.wfile.write(data)

        case.srv.RequestHandlerClass = FrameHandler
        return case, transport

    def _shared_selection(self, transport, case, responses, **ticket):
        case.client._clear_connection_bindings()
        responses = {
            "connections": {"connections": [transport.ready_connection("conn-1")],
                            "capturedAtUtc": "2026-11-19T20:00:00Z"},
            "browse": {"isSuccess": True, "connectionId": "conn-1", "result": {
                "isSuccess": True, "collections": [],
                "assets": [{"assetId": "cloud-selection:fixture", "displayName": "fixture.iso"}]}},
            **responses,
        }
        paths = {transport.route(name).format(tenantId="tenant", **ticket): name for name in responses}
        outer = self

        class SelectionHandler(case.srv.RequestHandlerClass):
            def transfer(self):
                path = self.path.split("?", 1)[0]
                if path not in paths:
                    return super().transfer()
                self.server.calls.append(path)
                name = paths[path]
                outer.assertEqual(transport.OPS[name]["method"], self.command)
                outer.assertEqual("Bearer fixture-token", self.headers["Authorization"])
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if name == "browse":
                    outer.assertEqual({"locationKind": "shared_with_me"}, json.loads(body)["location"])
                if name in ("acquire", "graphPrepareAcquire"):
                    outer.assertIn(b"cloud-selection:fixture", body)
                data = json.dumps(responses[name]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()
                self.wfile.write(data)

        case.srv.RequestHandlerClass = SelectionHandler
        post, server, _ = case.read_bridge("normal", acquire=False)

        def read(action, payload):
            start = post(action + "Begin", payload)
            result = case.wait_ui_read(post, {"readId": start["readId"]})
            self.assertIsNone(server.current_read)
            self.assertIsNone(case.client._active_read)
            return result

        self.assertTrue(post("connections", {})["isSuccess"])
        page = post("browse", {"connectionId": "conn-1", "locationKind": "shared_with_me"})
        request = self.fixture._acquisition()
        request["selectionRef"] = page["assets"][0]["assetId"]
        request["publication"].update(fileName="fixture.iso", allowedPurposes=["storage", "drive-diagnostics.inspect", "production"])
        return post, read, request, list(paths)

    def test_direct_shared_selection_integrity_recovery_and_release_over_tls(self):
        case, transport = self._frame_server()
        record = self.fixture._inspection()
        del record["httpStatus"]
        published = {**record, "tenantId": {"value": "tenant"}, "artifactId": {"value": "artifact-1"},
                     "metadata": fixtures.drive_provenance("cloud-selection:fixture")}
        post, read, request, paths = self._shared_selection(transport, case, {
            "acquire": {"isSuccess": True, "publication": {"record": published}},
            "release": {**record, "state": "Tombstoned", "revision": record["revision"] + 1},
        })
        acquired = read("acquire", request)
        self.assertEqual(paths[:-1], case.srv.calls)
        self.assertEqual(record["contentSha256"], acquired["contentSha256"])
        self.assertEqual(record["sizeBytes"], acquired["byteSize"])
        target = {"retainedArtifactId": acquired["retainedArtifactId"], "connectionId": request["connectionId"]}
        retained = {**target, "purpose": "drive-diagnostics.inspect"}
        case.srv.mode = "corrupt"
        self.assertEqual(["engine_verified_read_integrity_mismatch"], read("verifiedRead", retained)["reasonCodes"])
        case.srv.mode = "normal"

        def blocked():
            before = case.srv.calls.copy()
            self.assertEqual(["catalog_publication_required"], post("dicomCatalog", target)["reasonCodes"])
            self.assertEqual(["catalog_publication_required"], read("dicomFrame", target)["reasonCodes"])
            self.assertEqual(before, case.srv.calls)

        blocked()
        typed = {"artifactId": target["retainedArtifactId"], "connectionId": target["connectionId"],
                 "purpose": retained["purpose"]}
        self.assertTrue(read("verifiedRead", typed)["isSuccess"])
        blocked()
        verified = read("verifiedRead", retained)
        self.assertEqual(record["contentSha256"], verified["contentSha256"])
        self.assertEqual(record["sizeBytes"], verified["verifiedBytesRead"])
        self.assertTrue(verified["acquisitionRevisionVerified"])
        frame = read("dicomFrame", target)
        self.assertEqual("publicationRevision", frame["sourceBinding"])
        self.assertTrue(frame["frameDeliveryVerified"])
        self.assertFalse(frame["displayVerified"] or frame["openVerified"])
        self.assertTrue(post("release", {**target, "purpose": "cleanup", "idempotencyKey": "cleanup-1"})["isSuccess"])
        self.assertEqual(paths[-1], case.srv.calls[-1])
        blocked()

    def test_graph_shared_selection_through_bridge_and_pinned_transport(self):
        case, transport = self._frame_server()
        ticket = {"scopeId": "scope-status", "invocationRef": "6"*64, "graphHash": "a"*64, "rootJobId": "job-1"}
        handle = {"payloadSchemaId": "external-media.retained-handle.v1", "artifactId": "artifact-1",
                  "hashAlgorithm": "sha256", "contentHash": hashlib.sha256(transport.PAYLOAD).hexdigest(),
                  "byteSize": len(transport.PAYLOAD)}
        status = {"contractVersion": 1, "status": "Completed", "nextCursor": fixtures.observation_cursor("scope-status"),
                  "projection": fixtures.observation_projection("scope-status", state="succeeded", artifacts=[handle])}
        post, read, request, paths = self._shared_selection(transport, case, {
            "graphPrepareAcquire": {**ticket, "expiresUtc": "2026-11-19T20:00:00Z"},
            "graphSubmitAcquire": {**ticket, "status": "Completed", "output": {"artifactId": "artifact-1"}},
            "graphStatus": {"contractVersion": 1, "invocationRef": ticket["invocationRef"], "status": status},
        }, **ticket)
        self.assertTrue(post("graphPrepareAcquire", request)["isSuccess"])
        self.assertTrue(post("graphSubmitAcquire", {"graphKind": "acquire"})["isSuccess"])
        observed = post("graphStatus", {"graphKind": "acquire"})["retainedArtifact"]
        for key in ("contentHash", "byteSize"):
            self.assertEqual(handle[key], observed[key])
        self.assertEqual(paths, case.srv.calls)
        target = {**case.target, "purpose": "drive-diagnostics.inspect"}
        case.srv.mode = "corrupt"
        self.assertEqual(["engine_verified_read_integrity_mismatch"], read("verifiedRead", target)["reasonCodes"])
        self.assertEqual(["catalog_publication_required"], post("dicomCatalog", case.target)["reasonCodes"])
        self.assertNotIn(transport.route("dicomCatalog"), case.srv.calls)
        case.srv.mode = "normal"
        verified = read("verifiedRead", target)
        self.assertEqual(handle["contentHash"], verified["contentSha256"])
        self.assertFalse(verified["acquisitionRevisionVerified"])
        # The broker chooses the medical purpose. Neither an inspect permission
        # nor a verified byte stream overrides a medical route's refusal.
        for mode, reason in (("identity-foreign", "catalog_source_unavailable"),
                             ("deny-catalog", "catalog_read_refused"), ("deny-frame", "frame_read_refused")):
            case.srv.mode = mode
            start = len(case.srv.calls)
            denied = read("dicomFrame", case.target)
            if mode == "identity-foreign":
                self.assertEqual([transport.route("whoAmI")], case.srv.calls[start:])
            self.assertEqual([reason], denied["reasonCodes"])
            self.assertFalse(denied["isSuccess"])
            calls = case.srv.calls.copy()
            self.assertEqual(["catalog_publication_required"], post("dicomCatalog", case.target)["reasonCodes"])
            self.assertEqual(calls, case.srv.calls)
            case.srv.mode = "normal"
            self.assertTrue(read("verifiedRead", target)["isSuccess"])
        catalog = read("dicomCatalog", case.target)
        self.assertEqual("graphContent", catalog["sourceBinding"])
        frame = read("dicomFrame", case.target)
        self.assertEqual("graphContent", frame["sourceBinding"])
        self.assertTrue(frame["frameDeliveryVerified"])
        self.assertFalse(frame["displayVerified"] or frame["openVerified"])
        self.assertNotIn(transport.route("acquire"), case.srv.calls)
        self.assertTrue(post("connections", {})["isSuccess"])
        calls = case.srv.calls.copy()
        self.assertFalse(post("dicomCatalog", case.target)["isSuccess"])
        self.assertEqual(calls, case.srv.calls)

    def test_catalog_ticket_cancels_stalled_body_before_slot_reuse(self):
        case, transport = self._frame_server()
        post, server, _ = case.read_bridge("hold-catalog")
        case.srv.calls.clear()
        for extra in ("purpose", "memberPath", "artifactId"):
            post("dicomCatalogBegin", {**case.target, extra: "injected"}, status=400)
        started = post("dicomCatalogBegin", case.target)
        self.assertEqual({"state", "readId"}, set(started))
        handle = {"readId": started["readId"]}
        try:
            self.assertTrue(case.srv.entered.wait(1))
            until = time.monotonic() + 0.5
            while True:
                progress = post("verifiedReadProgress", handle)
                if progress.get("bytesRead") == 10 or time.monotonic() >= until:
                    break
                time.sleep(0.005)
            self.assertEqual({"state": "pending", "bytesRead": 10,
                              "totalBytes": len(json.dumps(self.catalog).encode())}, progress)
            post("connections", {}, status=409)
            post("dicomCatalogBegin", case.target, status=409)
            self.assertEqual({"state": "stopping"}, post("verifiedReadCancel", handle))
            self.assertEqual({"action": "dicomCatalog", "isSuccess": False,
                              "reasonCodes": ["engine_verified_read_cancelled"]}, case.wait_ui_read(post, handle))
            self.assertIsNone(server.current_read)
            self.assertIsNone(case.client._active_read)
            self.assertEqual([transport.route(key) for key in ("whoAmI", "inspect", "dicomCatalog")], case.srv.calls)
        finally:
            case.srv.advance.set()
        case.srv.mode = "normal"
        case.srv.calls.clear()
        retry = post("dicomCatalogBegin", case.target)
        self.assertNotEqual(retry["readId"], handle["readId"])
        post("verifiedReadCancel", handle, status=404)
        result = case.wait_ui_read(post, {"readId": retry["readId"]})
        self.assertEqual("dicomCatalog", result["action"])
        self.assertTrue(result["isSuccess"] and result["reportedMetadataComplete"])
        self.assertFalse(result["openVerified"] or result["pixelsDecoded"] or result["displayVerified"])
        self.assertEqual({"action", "isSuccess", "reasonCodes", "sourceBinding", "diagnosticOnly", "openVerified",
                          "pixelsDecoded", "displayVerified", "reportedMetadataComplete", "inventoryEntryCount",
                          "memberCount", "instanceCount", "studyCount"}, set(result))
        self.assertEqual([transport.route(key) for key in ("whoAmI", "inspect", "dicomCatalog", "inspect")], case.srv.calls)
        self.assertTrue(post("connections", {})["isSuccess"])
        post("verifiedReadProgress", {"readId": retry["readId"]}, status=404)

    def test_catalog_timeout_and_frame_preparation_have_distinct_progress(self):
        for action in ("dicomCatalog", "dicomFrame"):
            with self.subTest(action=action):
                case, transport = self._frame_server()
                post, server, _ = case.read_bridge("hold-catalog")
                case.client.timeout = 0.5
                case.srv.calls.clear()
                started = post(action + "Begin", case.target)
                handle = {"readId": started["readId"]}
                try:
                    self.assertTrue(case.srv.entered.wait(1))
                    worker = server.current_read
                    self.assertTrue(worker.joined(1))
                    expected = (10, len(json.dumps(self.catalog).encode())) if action == "dicomCatalog" else (0, 0)
                    self.assertEqual(expected, worker.control.progress)
                    result = case.wait_ui_read(post, handle)
                    self.assertEqual({"action": action, "isSuccess": False,
                                      "reasonCodes": ["engine_verified_read_timeout"]}, result)
                    self.assertIsNone(case.client._active_read)
                    self.assertIsNone(server.current_read)
                    self.assertEqual([transport.route(key) for key in ("whoAmI", "inspect", "dicomCatalog")], case.srv.calls)
                finally:
                    case.srv.advance.set()

    def test_browser_bridge_over_pinned_https_and_cancel_during_body(self):
        case, transport = self._frame_server()
        post, server, _ = case.read_bridge("normal")
        wanted = [transport.route(key) for key in ("whoAmI", "inspect", "dicomCatalog", "inspect", "dicomFrame", "inspect")]
        post("dicomFrameBegin", {**case.target, "memberPath": "injected"}, status=400)
        for mode in ("normal", "substitution", "hold"):
            with self.subTest(mode=mode):
                case.srv.mode = mode
                case.srv.calls.clear()
                started = post("dicomFrameBegin", case.target)
                self.assertEqual({"state", "readId"}, set(started))
                handle = {"readId": started["readId"]}
                if mode == "hold":
                    self.assertTrue(case.srv.entered.wait(1))
                    until = time.monotonic() + 0.5
                    while time.monotonic() < until:
                        progress = post("verifiedReadProgress", handle)
                        if progress.get("bytesRead") == 10:
                            break
                        time.sleep(0.005)
                    self.assertEqual(10, progress["bytesRead"])
                    self.assertGreater(progress["totalBytes"], 10)
                    post("connections", {}, status=409)
                    self.assertEqual({"state": "stopping"}, post("verifiedReadCancel", handle))
                result = case.wait_ui_read(post, handle)
                self.assertIsNone(server.current_read)
                self.assertIsNone(case.client._active_read)
                post("verifiedReadProgress", handle, status=404)
                self.assertEqual("dicomFrame", result["action"])
                self.assertEqual(wanted if mode == "normal" else wanted[:-1], case.srv.calls)
                self.assertNotIn("private-member", str(result))
                self.assertNotIn("pixels", str(result))
                if mode == "normal":
                    self.assertTrue(result["frameDeliveryVerified"])
                    self.assertFalse(result["displayVerified"])
                    self.assertFalse(result["openVerified"])
                else:
                    self.assertFalse(result["isSuccess"])
                    reason = "frame_read_refused" if mode == "substitution" else "engine_verified_read_cancelled"
                    self.assertEqual([reason], result["reasonCodes"])


    def test_optional_modality_matches_only_an_unreported_catalog_value(self):
        envelope = self.envelope()
        del envelope["descriptor"]["metadata"]["reportedModality"]
        self.refused(raw=json.dumps(envelope).encode())
        del self.instance["reportedModality"]
        self.assertTrue(self.check(raw=json.dumps(envelope).encode())["isSuccess"])
        envelope["descriptor"]["metadata"]["reportedModality"] = None
        self.assertTrue(self.check(raw=json.dumps(envelope).encode())["isSuccess"])

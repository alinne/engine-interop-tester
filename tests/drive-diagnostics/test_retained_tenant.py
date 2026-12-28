"""Retained artifact replies must agree with the configured tenant before projection."""
import unittest
from unittest import mock

import test_drive_optional_capabilities as fixtures


class RetainedTenantTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.OptionalDriveCapabilityTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.client = self.f._catalog_client()
        self.target = self.f._catalog_target()
        self.record = self.f._inspection()
        self.foreign = {**self.record, "tenantId": {"value": "another-tenant"}}
        self.ack = {"httpStatus": 200, "artifactId": "artifact-1", "exists": True,
                    "verified": True, "reasonCode": "media_artifact_integrity_verified"}

    def publish(self):
        self.assertTrue(self.f._publish_source(self.client)["isSuccess"])

    def _acquire_record(self, fields, *, selection="selection-1", deduplicated=False):
        self.client._connection_ids = {"conn-1"}
        self.client._selection_refs["conn-1"] = {"selection-1", "selection-2"}
        record = {**self.record, "tenantId": {"value": "tenant"}, **fields}
        del record["httpStatus"]
        publication = {"record": record, "contentDeduplicated": deduplicated,
                       "reasonCode": "media_artifact_published"}
        reply = {"httpStatus": 200, "isSuccess": True, "publication": publication}
        with mock.patch.object(self.client, "_request", return_value=reply) as send:
            result = self.client.execute("acquire", {**self.f._acquisition(), "selectionRef": selection})
        send.assert_called_once()
        self.assertNotIn("metadata", str(result))
        self.assertNotIn("sourceSelectionFingerprint", str(result))
        self.assertNotIn(fixtures.drive_provenance()["sourceSelectionFingerprint"], str(result))
        return result

    def test_acquire_requires_complete_direct_drive_provenance(self):
        identity = fixtures.drive_provenance()
        cases = {"absent": {}, "empty": {"metadata": {}}, "malformed": {"metadata": []},
                 "wrong-kind": {"metadata": {**identity, "sourceKind": "other"}}}
        for key in identity:
            cases["missing-" + key] = {"metadata": {k: v for k, v in identity.items() if k != key}}
            cases["redacted-" + key] = {"metadata": {**identity, key: "[redacted]"}}
        for scenario, fields in cases.items():
            with self.subTest(scenario=scenario):
                self.client = fixtures.DriveClient(self.client.config)
                result = self._acquire_record(fields)
                self.assertFalse(result["isSuccess"])
                self.assertEqual(["engine_response_invalid"], result["reasonCodes"])
                self.assertNotIn("publication", result)
                self.assertFalse(self.client._source_receipts)
                self.assertFalse(self.client._artifact_ids)

    def test_acquire_binds_matching_source_on_publication_replay_and_deduplication(self):
        for deduplicated in (False, True):
            with self.subTest(deduplicated=deduplicated):
                self.client = fixtures.DriveClient(self.client.config)
                for _ in range(2):
                    result = self._acquire_record({"metadata": fixtures.drive_provenance()},
                                                  deduplicated=deduplicated)
                    self.assertTrue(result["isSuccess"])
                    self.assertEqual("artifact-1", result["retainedArtifactId"])
                    self.assertEqual(self.record["revision"], self.client._source_receipts["artifact-1"].revision)

    def test_same_bytes_from_another_selection_cannot_rebind_the_original_receipt(self):
        fields = {"metadata": fixtures.drive_provenance()}
        self.assertTrue(self._acquire_record(fields)["isSuccess"])
        original = self.client._source_receipts["artifact-1"]
        for replay in (fields, {}):
            with self.subTest(provenance=bool(replay)):
                result = self._acquire_record(replay, selection="selection-2")
                self.assertFalse(result["isSuccess"])
                self.assertEqual(["engine_response_invalid"], result["reasonCodes"])
                self.assertNotIn("publication", result)
                self.assertIs(original, self.client._source_receipts["artifact-1"])

    def test_acquire_rejects_conflicting_envelopes_before_binding_the_source(self):
        for level in ("response", "publication"):
            with self.subTest(level=level):
                client = fixtures.DriveClient(self.client.config)
                client._connection_ids = {"conn-1"}
                client._selection_refs["conn-1"] = {"selection-1"}
                record = {**self.record, "tenantId": {"value": "tenant"}, "metadata": fixtures.drive_provenance()}
                del record["httpStatus"]
                reply = {"httpStatus": 200, "isSuccess": True, "publication": {"record": record}}
                envelope = reply if level == "response" else reply["publication"]
                envelope["tenantId"] = "another-tenant"
                with mock.patch.object(client, "_request", return_value=reply):
                    result = client.execute("acquire", self.f._acquisition())
                self.assertEqual(["engine_response_invalid"], result["reasonCodes"])
                self.assertNotIn("another-tenant", str(result))
                self.assertNotIn("publication", result)
                self.assertFalse(client._source_receipts)
                self.assertFalse(client._artifact_ids)

    def test_explicit_checks_reject_malformed_or_foreign_claims_without_a_local_receipt(self):
        for action, reply in (("inspect", self.record), ("verify", self.ack)):
            for tenant in (None, False, "", "another-tenant", {"value": "tenant", "alias": "other"}):
                with self.subTest(action=action, tenant=tenant):
                    with mock.patch.object(self.client, "_request", return_value={**reply, "tenantId": tenant}):
                        result = self.client.execute(action, {"artifactId": "artifact-1", "purpose": "check"})
                    self.assertFalse(result["isSuccess"])
                    self.assertEqual(["engine_response_invalid"], result["reasonCodes"])
                    self.assertNotIn("another-tenant", str(result))
                    self.assertNotIn("artifactId", result)

    def test_precheck_stops_the_byte_read_and_a_fresh_matching_inspection_can_recover(self):
        self.publish()
        result, count = self.f._read_source(self.client, self.foreign)
        self.assertEqual(1, count)
        self.assertEqual(["engine_verified_read_inspection_failed"], result["reasonCodes"])
        self.assertNotIn("another-tenant", str(result))
        result, count = self.f._read_source(self.client, self.record)
        self.assertEqual(3, count)
        self.assertTrue(result["isSuccess"])

    def test_postcheck_discards_byte_and_integrity_verdicts(self):
        self.publish()
        stream = {"isSuccess": True, "verifiedBytesRead": self.record["sizeBytes"],
                  "contentSha256": self.record["contentSha256"]}
        for action, reply in (("verifiedRead", stream), ("verify", self.ack)):
            with self.subTest(action=action):
                with mock.patch.object(self.client, "_request", side_effect=[self.record, reply, self.foreign]) as send:
                    result = self.client.execute(action, {**self.target, "purpose": "check"})
                self.assertEqual(3, send.call_count)
                self.assertFalse(result["isSuccess"])
                for field in ("verifiedBytesRead", "verified", "artifactId", "contentSha256", "tenantId"):
                    self.assertNotIn(field, result)

    def test_catalog_checks_the_inspection_tenant_before_and_after_dispatch(self):
        self.publish()
        for phase, expected in (("before", ["GET"]), ("after", ["GET", "POST", "GET"])):
            with self.subTest(phase=phase):
                result, calls, _, _ = self.f._catalog_call(self.client, **{phase: self.foreign})
                self.assertEqual(expected, [call[0] for call in calls])
                self.assertEqual(["catalog_source_unavailable"], result["reasonCodes"])
                self.assertNotIn("reportedMetadataComplete", result)
                blocked, calls, _, _ = self.f._catalog_call(self.client)
                self.assertEqual(["catalog_publication_required"], blocked["reasonCodes"])
                self.assertEqual([], calls)
                self.assertTrue(self.f._read_source(self.client, self.record)[0]["isSuccess"])

    def test_cleanup_never_retires_a_source_on_a_foreign_confirmation(self):
        for action, state in (("release", "Tombstoned"), ("delete", "Deleted")):
            with self.subTest(action=action):
                client = fixtures.DriveClient(self.client.config)
                self.assertTrue(self.f._publish_source(client)["isSuccess"])
                source = client._source_receipts["artifact-1"]
                reply = {**self.foreign, "state": state, "revision": self.record["revision"] + 1}
                result = self.f._cleanup(client, action, reply)
                self.assertEqual(["engine_response_invalid"], result["reasonCodes"])
                self.assertIs(source, client._source_receipts["artifact-1"])
                self.assertNotIn("artifact-1", client._retired)
                self.assertIn("artifact-1", client._artifact_ids["conn-1"])

    def test_safe_projection_and_matching_explicit_claims_are_accepted_but_never_echoed(self):
        for extra in ({}, {"tenantId": "tenant"}, {"tenantId": {"value": "tenant"}}):
            with self.subTest(extra=extra):
                client = fixtures.DriveClient(self.client.config)
                self.assertTrue(self.f._publish_source(client)["isSuccess"])
                inspected = {**self.record, **extra}
                with mock.patch.object(client, "_request", side_effect=[inspected, {**self.ack, **extra}, self.record]):
                    verified = client.execute("verify", {**self.target, "purpose": "check"})
                deleted = self.f._cleanup(client, "delete", {**inspected, "state": "Deleted",
                                                             "revision": inspected["revision"] + 1})
                for result in (verified, deleted):
                    self.assertTrue(result["isSuccess"], result)
                    self.assertNotIn("tenantId", result)
                self.assertNotIn("artifact-1", client._source_receipts)

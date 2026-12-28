"""Only the requested account, file and job may authorize a graph result."""
from copy import deepcopy
import unittest
from unittest.mock import patch

import test_drive_optional_capabilities as fixtures


TICKET = {"httpStatus": 200, "invocationRef": "6" * 64, "scopeId": "scope-status",
          "rootJobId": "job-1", "graphHash": "A" * 64, "expiresUtc": "2099-01-01T00:00:00.1234567+00:00"}
OWNER = {"tenantId": "tenant", "providerId": "google-drive", "connectionId": "conn-1"}
CONFLICTS = ({"tenantId": "foreign"}, {"connectionId": "conn-2"}, {"providerId": "foreign"},
             {"selectionRef": "selection-2"}, {"opaqueSelectionRef": "selection-2"},
             {"assetId": "cloud-selection:foreign"})


class GraphTicketBindingTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.OptionalDriveCapabilityTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def client(self):
        c = fixtures.DriveClient(self.fixture.client.config, self.fixture.contracts.name)
        c._connection_ids = {"conn-1", "conn-2"}
        c._selection_refs["conn-1"] = {"selection-1", "selection-2"}
        return c

    def test_acquire_prepare_cannot_attach_another_account_or_file(self):
        for claims in CONFLICTS:
            with self.subTest(claims=claims):
                c = self.client()
                valid = {**TICKET, **OWNER, "selectionRef": "selection-1", "assetId": "provider-metadata"}
                with patch.object(c, "_request", side_effect=[{**TICKET, **claims}, valid]) as send:
                    response = c.execute("graphPrepareAcquire", self.fixture._acquisition())
                    self.assertFalse(response["isSuccess"])
                    self.assertNotIn("invocationRef", response)
                    self.assertNotIn("acquire", c._graph_bindings)
                    with self.assertRaisesRegex(fixtures.DriveClientError, "graph_not_prepared"):
                        c.execute("graphSubmitAcquire", {"graphKind": "acquire"})
                    self.assertTrue(c.execute("graphPrepareAcquire", self.fixture._acquisition())["isSuccess"])
                    self.assertEqual(2, send.call_count)

    def test_optimistic_success_cannot_install_an_invalid_ticket(self):
        for kind, payload in (("Browse", {"connectionId": "conn-1"}), ("Acquire", self.fixture._acquisition())):
            for change in ({"httpStatus": 403}, {"httpStatus": None}, {"scopeId": "scope/other"},
                           {"invocationRef": "g" * 64}, {"graphInvocationRef": "b" * 64}, {"rootJobId": " "},
                           {"graphHash": "short"}, {"expiresUtc": "later"}, {"expiresUtc": "2099-01-01T01:00:00+01:00"},
                           {"reasonCodes": ["engine_http_error"]}, {"output": {"artifactId": "private"}}):
                c = self.client()
                with self.subTest(kind=kind, change=change), patch.object(
                        c, "_request", return_value={**TICKET, "isSuccess": True, **change}):
                    result = c.execute("graphPrepare" + kind, payload)
                    self.assertFalse(result["isSuccess"])
                    self.assertNotIn("invocationRef", result)
                    self.assertFalse(c._graph_bindings)

    def test_conflicting_observation_cannot_settle_or_publish_then_same_ticket_recovers(self):
        for action in ("graphStatus", "graphWatch"):
            for layer in ("envelope", "snapshot", "projection"):
                for claims in CONFLICTS:
                    with self.subTest(action=action, layer=layer, claims=claims):
                        c, reply = self.fixture._pending_watch()
                        binding = c._graph_bindings["acquire"]
                        binding["requestBody"]["selectionRef"] = "selection-1"
                        binding["cancelPending"] = True
                        before = deepcopy(binding)
                        pending = deepcopy(c._pending_receipts)
                        if action == "graphStatus":
                            watch = reply.pop("watch")
                            reply["status"] = {"contractVersion": 1, "status": "Completed",
                                               "projection": watch["projection"], "nextCursor": watch["nextCursor"]}
                        bad = deepcopy(reply)
                        snapshot = bad["watch" if action == "graphWatch" else "status"]
                        target = {"envelope": bad, "snapshot": snapshot, "projection": snapshot["projection"]}[layer]
                        target.update(claims)
                        with patch.object(c, "_request", side_effect=[bad, {**reply, **OWNER, "selectionRef": "selection-1"}]):
                            rejected = c.execute(action, {"graphKind": "acquire"})
                            self.assertFalse(rejected["isSuccess"])
                            self.assertNotIn("graphNextCursor", rejected)
                            self.assertNotIn("retainedArtifactId", rejected)
                            self.assertEqual(before, binding)
                            self.assertEqual(pending, c._pending_receipts)
                            self.assertFalse(c._source_receipts)
                            accepted = c.execute(action, {"graphKind": "acquire"})
                            self.assertTrue(accepted["isSuccess"])
                            self.assertEqual("artifact-1", accepted["retainedArtifactId"])
                            self.assertTrue(binding["statusTerminal"])
                            self.assertFalse(c._pending_receipts)

    def test_cancel_cannot_acknowledge_another_account_or_file(self):
        for claims in (*CONFLICTS, {"scopeId": "another"}, {"graphInvocationRef": "b" * 64}):
            c, _ = self.fixture._pending_watch()
            binding = c._graph_bindings["acquire"]
            binding["requestBody"]["selectionRef"] = "selection-1"
            binding["rootJobId"] = "job-2"
            with self.subTest(claims=claims), patch.object(c, "_request", return_value={
                    **self.fixture._cancel_reply(), **claims}):
                result = c.execute("graphCancel", {"graphKind": "acquire", "idempotencyKey": "stop-1"})
                self.assertFalse(result["isSuccess"])
                self.assertTrue(binding["cancelPending"])
                self.assertIn("artifact-1", c._pending_receipts)

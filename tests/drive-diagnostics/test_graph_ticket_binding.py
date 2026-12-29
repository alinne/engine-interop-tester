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

    @staticmethod
    def observation(template, action, state, *, advance=False):
        reply = deepcopy(template)
        watch = reply["watch"]
        row = watch["projection"]["jobs"][0]
        row["currentState"] = state
        if state != "succeeded":
            row["artifacts"] = []
        if advance:
            row["sequence"] += 1
            watch["nextCursor"]["jobCursors"][0]["afterSequence"] += 1
            watch["changedJobs"] = [deepcopy(row["job"])]
        if action == "graphStatus":
            reply["status"] = reply.pop("watch")
            del watch["cursor"], watch["changedJobs"]
            watch["status"] = "Completed" if state == "succeeded" else state
        return reply

    def test_terminal_observation_cannot_be_reversed_or_reopened(self):
        for first, later in (("cancelled", "succeeded"), ("failed", "succeeded"),
                             ("succeeded", "failed"), ("succeeded", "running"), ("failed", "running")):
            for action, other in (("graphStatus", "graphWatch"), ("graphWatch", "graphStatus")):
                for advance in (False, True):
                    with self.subTest(first=first, later=later, action=action, advance=advance):
                        c, template = self.fixture._pending_watch()
                        ticket = {"graphKind": "acquire"}
                        replies = [self.observation(template, action, first),
                                   self.observation(template, other, later, advance=advance),
                                   self.observation(template, other, first, advance=True)]
                        with patch.object(c, "_request", side_effect=replies):
                            settled = c.execute(action, ticket)
                            binding = c._graph_bindings["acquire"]
                            self.assertTrue(binding["statusTerminal"])
                            self.assertIs(settled["isSuccess"], first == "succeeded")
                            self.assertFalse(c._pending_receipts)
                            before = deepcopy(binding)
                            sources = dict(c._source_receipts)
                            stale = c.execute(other, ticket)
                            self.assertEqual(["graph_binding_mismatch"], stale["reasonCodes"])
                            self.assertFalse(stale["isSuccess"])
                            self.assertFalse({"retainedArtifactId", "observedArtifact", "graphNextCursor"} & stale.keys())
                            self.assertEqual(before, binding)
                            self.assertEqual(sources, c._source_receipts)
                            self.assertFalse(c._pending_receipts)
                            repeat = c.execute(other, ticket)
                            self.assertEqual(settled["reasonCodes"], repeat["reasonCodes"])
                            self.assertEqual(settled.get("retainedArtifact"), repeat.get("retainedArtifact"))
                            self.assertEqual(5, binding["cursor"]["jobCursors"][0]["afterSequence"])

    def test_observation_settles_only_its_kind_and_scope(self):
        c, reply = self.fixture._pending_watch()
        browse = {"scopeId": "other-scope", "invocationRef": reply["invocationRef"],
                  "submitted": True, "statusTerminal": False}
        c._graph_bindings["browse"] = browse
        before = deepcopy(browse)
        with patch.object(c, "_request", return_value=reply):
            self.assertTrue(c.execute("graphWatch", {"graphKind": "acquire"})["isSuccess"])
        self.assertTrue(c._graph_bindings["acquire"]["statusTerminal"])
        self.assertEqual(before, browse)

    def test_a_preparation_alone_cannot_publish_a_source(self):
        c = self.client()
        with patch.object(c, "_request", return_value=TICKET):
            self.assertTrue(c.execute("graphPrepareAcquire", self.fixture._acquisition())["isSuccess"])
        handle = {"artifactId": "artifact-1", "hashAlgorithm": "sha256", "contentHash": "d" * 64,
                  "byteSize": 12, "payloadSchemaId": "external-media.retained-handle.v1"}
        completed = {"contractVersion": 1, "httpStatus": 200, "invocationRef": TICKET["invocationRef"],
                     "status": {"contractVersion": 1, "status": "Completed",
                                "nextCursor": fixtures.observation_cursor(TICKET["scopeId"]),
                                "projection": fixtures.observation_projection(
                                    TICKET["scopeId"], state="succeeded", artifacts=[handle])}}
        with patch.object(c, "_request", return_value=completed):
            result = c.execute("graphStatus", {"graphKind": "acquire"})
        self.assertEqual(["graph_binding_mismatch"], result["reasonCodes"])
        self.assertFalse(c._source_receipts or c._pending_receipts)
        self.assertNotIn("cursor", c._graph_bindings["acquire"])

    def test_completed_browse_submit_rejects_a_later_running_job(self):
        c = self.client()
        page = {"isSuccess": True, "connectionId": "conn-1", "result": {
            "isSuccess": True, "collections": [], "assets": []}}
        running = {"contractVersion": 1, "httpStatus": 200, "invocationRef": TICKET["invocationRef"],
                   "status": {"contractVersion": 1, "status": "Running",
                              "nextCursor": fixtures.observation_cursor(TICKET["scopeId"]),
                              "projection": fixtures.observation_projection(TICKET["scopeId"], state="running")}}
        with patch.object(c, "_request", side_effect=[
                TICKET, {**TICKET, "status": "Completed", "output": page}, running]):
            self.assertTrue(c.execute("graphPrepareBrowse", {"connectionId": "conn-1"})["isSuccess"])
            self.assertTrue(c.execute("graphSubmitBrowse", {"graphKind": "browse"})["isSuccess"])
            self.assertTrue(c._graph_bindings["browse"]["statusTerminal"])
            result = c.execute("graphStatus", {"graphKind": "browse"})
            self.assertEqual(["graph_binding_mismatch"], result["reasonCodes"])
            self.assertTrue(c._graph_bindings["browse"]["statusTerminal"])
            self.assertNotIn("cursor", c._graph_bindings["browse"])

    def test_cancel_before_submit_can_reconcile_without_granting_an_acquisition(self):
        c = self.client()
        ticket = {"graphKind": "acquire"}
        scope = TICKET["scopeId"]
        prepared = {**TICKET, "rootJobId": "job-2"}

        def status(state):
            return {"contractVersion": 1, "httpStatus": 200, "invocationRef": TICKET["invocationRef"],
                    "status": {"contractVersion": 1, "status": state,
                               "nextCursor": fixtures.observation_cursor(scope, job_id="job-2"),
                               "projection": fixtures.observation_projection(scope, job_id="job-2", state=state)}}

        fabricated = status("succeeded")
        fabricated["status"]["projection"]["jobs"][0]["artifacts"] = [
            {"artifactId": "artifact-1", "hashAlgorithm": "sha256", "contentHash": "d" * 64,
             "byteSize": 12, "payloadSchemaId": "external-media.retained-handle.v1"}]
        with patch.object(c, "_request", side_effect=[
                prepared, self.fixture._cancel_reply(), status("running"), fabricated, status("cancelled")]):
            self.assertTrue(c.execute("graphPrepareAcquire", self.fixture._acquisition())["isSuccess"])
            self.assertTrue(c.execute("graphCancel", {**ticket, "idempotencyKey": "stop-1"})["isSuccess"])
            self.assertTrue(c.execute("graphStatus", ticket)["isSuccess"])
            with self.assertRaisesRegex(fixtures.DriveClientError, "graph_reconciliation_required"):
                c.execute("graphSubmitAcquire", ticket)
            self.assertEqual(["graph_binding_mismatch"], c.execute("graphStatus", ticket)["reasonCodes"])
            self.assertFalse(c._source_receipts)
            self.assertEqual(["external_media_graph_not_completed"], c.execute("graphStatus", ticket)["reasonCodes"])
            with self.assertRaisesRegex(fixtures.DriveClientError, "graph_retry_requires_new_prepare"):
                c.execute("graphSubmitAcquire", ticket)
        self.assertFalse(c._source_receipts or c._pending_receipts)
        self.fixture._pending_submit(c, "8")

    def test_delayed_preparation_cannot_replace_an_acquisition_already_submitted(self):
        c = self.client()
        active = {}

        def delayed(*args, **kwargs):
            self.fixture._pending_submit(c, "8")
            active["ticket"] = c._graph_bindings["acquire"]
            return TICKET

        with patch.object(c, "_request", side_effect=delayed):
            result = c.execute("graphPrepareAcquire", self.fixture._acquisition())
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["graph_binding_mismatch"], result["reasonCodes"])
        self.assertIs(active["ticket"], c._graph_bindings["acquire"])
        self.assertTrue(active["ticket"]["submitted"])

    def test_late_cancel_acknowledgement_cannot_confirm_a_replacement(self):
        c, _ = self.fixture._pending_watch()
        c._graph_bindings["acquire"]["rootJobId"] = "job-2"
        replacement = deepcopy(c._graph_bindings["acquire"])
        before = deepcopy(replacement)

        def delayed(*args, **kwargs):
            c._graph_bindings["acquire"] = replacement
            return self.fixture._cancel_reply()

        with patch.object(c, "_request", side_effect=delayed):
            result = c.execute("graphCancel", {"graphKind": "acquire", "idempotencyKey": "stop-1"})
        self.assertFalse(result["isSuccess"])
        self.assertEqual(["graph_binding_mismatch"], result["reasonCodes"])
        self.assertEqual(before, replacement)

    def test_status_sent_before_cancel_cannot_rearm_a_cancel_attempt(self):
        c, template = self.fixture._pending_watch()
        ticket = {"graphKind": "acquire"}
        request = {**ticket, "idempotencyKey": "stop-1"}
        running = self.observation(template, "graphStatus", "running")

        def delayed(*args, **kwargs):
            with patch.object(c, "_request", return_value={"httpStatus": 503}):
                self.assertFalse(c.execute("graphCancel", request)["isSuccess"])
            return running

        with patch.object(c, "_request", side_effect=delayed):
            result = c.execute("graphStatus", ticket)
        self.assertFalse(result["isSuccess"])
        self.assertTrue(c._graph_bindings["acquire"]["cancelPending"])
        with patch.object(c, "_request", return_value=running):
            self.assertTrue(c.execute("graphStatus", ticket)["isSuccess"])
        self.assertNotIn("cancelPending", c._graph_bindings["acquire"])

    def test_rearming_cancel_does_not_restore_the_original_submit_as_a_receipt_source(self):
        c = self.client()
        ticket = {"graphKind": "acquire"}
        with patch.object(c, "_request", return_value=TICKET):
            self.assertTrue(c.execute("graphPrepareAcquire", self.fixture._acquisition())["isSuccess"])

        def delayed(*args, **kwargs):
            running = {"contractVersion": 1, "httpStatus": 200, "invocationRef": TICKET["invocationRef"],
                       "status": {"contractVersion": 1, "status": "Running",
                                  "nextCursor": fixtures.observation_cursor(TICKET["scopeId"]),
                                  "projection": fixtures.observation_projection(TICKET["scopeId"], state="running")}}
            with patch.object(c, "_request", side_effect=[{"httpStatus": 503}, running]):
                self.assertFalse(c.execute("graphCancel", {**ticket, "idempotencyKey": "stop-1"})["isSuccess"])
                self.assertTrue(c.execute("graphStatus", ticket)["isSuccess"])
            return {**TICKET, "status": "Completed", "output": {"artifactId": "artifact-1"}}

        with patch.object(c, "_request", side_effect=delayed):
            result = c.execute("graphSubmitAcquire", ticket)
        self.assertEqual(["graph_reconciliation_required"], result["reasonCodes"])
        self.assertNotIn("retainedArtifactId", result)
        self.assertFalse(c._source_receipts)
        self.assertIn("artifact-1", c._pending_receipts)

    def test_late_observation_cannot_bind_a_replacement_even_if_ids_are_reused(self):
        for action in ("graphStatus", "graphWatch"):
            c, template = self.fixture._pending_watch()
            replacement = deepcopy(c._graph_bindings["acquire"])
            before = deepcopy(replacement)

            def delayed(*args, **kwargs):
                c._graph_bindings["acquire"] = replacement
                return self.observation(template, action, "succeeded")

            with self.subTest(action=action), patch.object(c, "_request", side_effect=delayed):
                result = c.execute(action, {"graphKind": "acquire"})
                self.assertEqual(["graph_binding_mismatch"], result["reasonCodes"])
                self.assertFalse(c._source_receipts)
                self.assertIn("artifact-1", c._pending_receipts)
                self.assertEqual(before, replacement)

    def test_late_submit_cannot_reserve_artifact_after_confirmed_cancellation(self):
        c = self.client()
        ticket = {"graphKind": "acquire"}
        with patch.object(c, "_request", return_value=TICKET):
            self.assertTrue(c.execute("graphPrepareAcquire", self.fixture._acquisition())["isSuccess"])

        def delayed(*args, **kwargs):
            cancelled = {"contractVersion": 1, "httpStatus": 200, "invocationRef": TICKET["invocationRef"],
                         "status": {"contractVersion": 1, "status": "Cancelled",
                                    "nextCursor": fixtures.observation_cursor(TICKET["scopeId"]),
                                    "projection": fixtures.observation_projection(TICKET["scopeId"], state="cancelled")}}
            with patch.object(c, "_request", return_value=cancelled):
                result = c.execute("graphStatus", ticket)
                self.assertEqual(["external_media_graph_not_completed"], result["reasonCodes"])
                self.assertFalse(c._pending_receipts)
            return {**TICKET, "status": "Completed", "output": {"artifactId": "artifact-1"}}

        with patch.object(c, "_request", side_effect=delayed):
            result = c.execute("graphSubmitAcquire", ticket)
        self.assertFalse(result["isSuccess"])
        self.assertNotIn("retainedArtifactId", result)
        self.assertTrue(c._graph_bindings["acquire"]["statusTerminal"])
        self.assertFalse(c._source_receipts or c._pending_receipts)
        self.fixture._pending_submit(c, "8")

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

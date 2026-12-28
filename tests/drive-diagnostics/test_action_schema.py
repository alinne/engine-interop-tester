"""The loopback action schema describes presentation requests, never Engine authority."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src/drive-diagnostics"))
import server

SCHEMA = ROOT / "schemas/json/drive-diagnostics-action.v1.schema.json"
TICKET = "a" * 32
RETAINED = {"connectionId": "connection-a", "retainedArtifactId": "retained:1"}
VALIDATE = r"""
$ErrorActionPreference = 'Stop'
$batch = [Console]::In.ReadToEnd() | ConvertFrom-Json -AsHashtable
$results = foreach ($item in $batch.items) {
    $ok = Test-Json -Json $item -Schema $batch.schema -ErrorAction SilentlyContinue -ErrorVariable problems
    foreach ($problem in $problems) {
        if ($problem.FullyQualifiedErrorId -notlike 'InvalidJsonAgainstSchema*') { throw $problem }
    }
    $ok
}
ConvertTo-Json -Compress -InputObject @($results)
"""


class DiagnosticSchemaTests(unittest.TestCase):
    def setUp(self):
        self.schema = json.loads(SCHEMA.read_text(encoding="utf-8"))

    def test_local_surface_tracks_the_bridge(self):
        self.assertCountEqual(self.schema["properties"]["action"]["enum"], server.ACTIONS)
        definitions = self.schema["$defs"]
        self.assertEqual(set(definitions["payload"]["properties"]), server.PAYLOAD_KEYS)
        self.assertEqual(set(definitions["publication"]["properties"]), server._PUBLICATION_KEYS)
        self.assertEqual(set(definitions["readQuery"]["properties"]), {"readId"})

    def check_cases(self, cases, response=False):
        schema = self.schema
        if response:
            schema = {"$schema": schema["$schema"], "$defs": schema["$defs"], "$ref": "#/$defs/readReply"}
        batch = {"schema": json.dumps(schema), "items": [json.dumps(item) for _, item in cases]}
        proc = subprocess.run(
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", VALIDATE],
            input=json.dumps(batch), text=True, capture_output=True, check=True, timeout=30,
        )
        results = json.loads(proc.stdout)
        self.assertEqual(len(results), len(cases))
        for index, ((expected, item), actual) in enumerate(zip(cases, results)):
            with self.subTest(index=index, action=item.get("action", item.get("state"))):
                self.assertIs(actual, expected)

    def test_action_shapes(self):
        valid = {
            "browse": {"locationKind": "shared_with_me", "pageSize": 25, "continuationToken": "opaque"},
            "acquire": {"selectionRef": "selection-1", "maximumBytes": "4000",
                        "publication": {"subjectIds": ["fixture"], "retentionPolicyId": "fixture"}},
            "graphPrepareBrowse": {"graphKind": "browse", "graphScopeId": "scope:1"},
            "graphSubmitAcquire": {"graphKind": "acquire", "explicitRetry": False},
            "graphWatch": {"graphInvocationRef": "ref", "graphCursor": {"position": 2}},
            "delete": {**RETAINED, "purpose": "synthetic", "idempotencyKey": "fixture"},
            "verifiedReadCancel": {"readId": TICKET},
            "verifiedReadProgress": {"readId": TICKET},
        }
        valid["acquireBegin"] = valid["acquire"]
        for name in ("inspect", "verifiedRead", "verifiedReadBegin", "verify", "materialize", "release", "dicomCatalog", "dicomCatalogBegin", "dicomFrame", "dicomFrameBegin"):
            valid[name] = RETAINED
        cases = [(True, {"action": name, "payload": valid.get(name, {})}) for name in sorted(server.ACTIONS)]
        cases += [
            (True, {"action": "clearLocalSession"}),
            (False, {"action": "clearLocalSession", "payload": {"connectionId": "old"}}),
            (True, {"action": "readiness"}),
            (True, {"action": "dicomCatalogBegin", "payload": RETAINED}),
            (False, {"action": "dicomCatalogBegin"}),
            (True, {"action": "verifiedReadBegin", "payload": {"connectionId": "", "artifactId": "post-reload"}}),
            (True, {"action": "verifiedReadBegin", "payload": {**RETAINED, "purpose": "fixture"}}),
            (True, {"action": "acquire", "payload": {"assetId": "id"}}),
            (True, {"action": "acquire", "payload": {"opaqueSelectionRef": "ref"}}),
            (False, {"action": "readiness", "extra": True}),
            (False, {"action": "unknown"}),
            (False, {"action": "verifiedReadBegin"}),
            (False, {"action": "verifiedReadCancel"}),
            (False, {"action": "acquire"}),
            (False, {"action": "acquireBegin"}),
            (False, {"action": "acquireBegin", "payload": {"selectionRef": ""}}),
        ]
        for action, payload in [
            ("verifiedReadBegin", {"retainedArtifactId": "a"}),
            ("verifiedReadBegin", {"artifactId": "a"}),
            ("verifiedReadBegin", {**RETAINED, "connectionId": " "}),
            ("verifiedReadBegin", {**RETAINED, "purpose": "\t"}),
            ("verifiedReadBegin", {**RETAINED, "purpose": "x" * 129}),
            ("verifiedReadBegin", {**RETAINED, "driveId": "unrelated"}),
            ("verifiedReadBegin", {**RETAINED, "artifactId": "other"}),
            ("dicomFrameBegin", {**RETAINED, "purpose": "unexpected"}),
            ("dicomFrame", {**RETAINED, "memberPath": "unexpected"}),
            ("dicomFrame", {**RETAINED, "selectionGeneration": 1}),
            ("dicomFrame", {"retainedArtifactId": "artifact"}),
            ("dicomCatalogBegin", {**RETAINED, "purpose": "unexpected"}),
            ("dicomCatalogBegin", {**RETAINED, "memberPath": "unexpected"}),
            ("dicomCatalogBegin", {"retainedArtifactId": "artifact"}),
            ("dicomCatalog", {**RETAINED, "purpose": "unexpected"}),
            ("dicomCatalog", {**RETAINED, "connectionId": ""}),
            ("dicomCatalog", {"artifactId": "id", "connectionId": "a"}),
            ("verifiedReadProgress", {"readId": TICKET + "\n"}),
            ("verifiedReadProgress", {"readId": TICKET, "connectionId": "a"}),
            ("verifiedReadCancel", {"readId": TICKET.upper()}),
            ("verifiedReadCancel", {"readId": TICKET[1:]}),
            ("verifiedReadCancel", {"readId": 0}),
            ("connections", {"readId": TICKET}),
            ("inspect", {"artifactId": "a\n"}),
            ("inspect", {"artifactId": "../a"}),
            ("verify", {}),
            ("delete", RETAINED),
            ("delete", {**RETAINED, "purpose": "test", "idempotencyKey": ""}),
            ("browse", {"locationKind": "elsewhere"}),
            ("browse", {"pageSize": True}),
            ("browse", {"accessToken": "disallowed"}),
            ("acquire", {"selectionRef": ""}),
            ("acquire", {"assetId": "a", "publication": {"subjectIds": [""]}}),
            ("acquire", {"assetId": "a", "publication": {"unknown": "x"}}),
            ("graphPrepareBrowse", {"graphScopeId": "invalid/path"}),
            ("graphSubmitBrowse", {"explicitRetry": "false"}),
            ("graphWatch", {"graphCursor": []}),
        ]:
            cases.append((False, {"action": action, "payload": payload}))
        self.check_cases(cases)

    def test_page_retry_shapes(self):
        page = {"continuationToken": "opaque", "pageReceipt": TICKET}
        cases = [
            (True, {"action": "browse", "payload": page}),
            (True, {"action": "browse", "payload": {**page, "explicitRetry": True}}),
            (True, {"action": "graphSubmitBrowse", "payload": {"explicitRetry": True}}),
            (False, {"action": "graphPrepareBrowse", "payload": page}),
            (False, {"action": "connections", "payload": page}),
            (False, {"action": "browse", "payload": {"pageReceipt": TICKET}}),
            (False, {"action": "browse", "payload": {**page, "continuationToken": ""}}),
            (False, {"action": "browse", "payload": {"continuationToken": "opaque", "explicitRetry": True}}),
        ]
        for value in (None, 1, TICKET.upper(), TICKET[1:], TICKET + "\n"):
            cases.append((False, {"action": "browse", "payload": {**page, "pageReceipt": value}}))
        self.check_cases(cases)

    def test_read_reply_envelopes(self):
        failure = {"action": "verifiedRead", "isSuccess": False, "reasonCodes": ["verified_read_expired"]}
        success = {"action": "verifiedRead", "isSuccess": True, "reasonCodes": [], "diagnosticOnly": True,
                   "openVerified": False, "sourceBinding": "publicationRevision", "artifactId": "artifact",
                   "acquisitionRevisionVerified": True, "revision": "9007199254740993",
                   "contentSha256": "b" * 64, "verifiedBytesRead": 13}
        frame = {"action": "dicomFrame", "isSuccess": True, "reasonCodes": [], "diagnosticOnly": True,
                 "openVerified": False, "sourceBinding": "publicationRevision",
                 "frameDeliveryVerified": True, "displayVerified": False}
        catalog = {"action": "dicomCatalog", "isSuccess": True, "reasonCodes": [], "diagnosticOnly": True,
                   "openVerified": False, "sourceBinding": "publicationRevision", "pixelsDecoded": False,
                   "displayVerified": False, "reportedMetadataComplete": True, "inventoryEntryCount": 2,
                   "memberCount": 2, "instanceCount": 2, "studyCount": 1}
        acquired = {"action": "acquire", "isSuccess": True, "reasonCodes": [],
                    "retainedArtifactId": "retained:1", "byteSize": 13, "contentSha256": "a" * 64}
        # Probe both sides of each prefix of the signed maximum. Revisions
        # are text on the wire so a floating-point round trip cannot mask drift.
        maximum = (1 << 63) - 1
        probes = {"1", "0", "01", "-1", "1\n", "9" * 18, "1" + "0" * 19, str(maximum)}
        for power in range(19):
            width = 10 ** power
            floor = maximum // width * width
            probes.update(map(str, (floor - 1, floor, floor + width - 1, floor + width)))
        self.check_cases([
            (value.isascii() and value.isdecimal() and not value.startswith("0") and int(value) <= maximum,
             {"state": "closed", "result": {**success, "revision": value}})
            for value in sorted(probes)
        ], response=True)
        self.check_cases([
            (True, {"state": "pending", "readId": TICKET}),
            (True, {"state": "pending", "bytesRead": 0, "totalBytes": 0}),
            (True, {"state": "stopping"}),
            (True, {"state": "closed", "result": failure}),
            (True, {"state": "closed", "result": {**failure, "action": "dicomFrame"}}),
            (True, {"state": "closed", "result": {**failure, "action": "acquire"}}),
            (True, {"state": "closed", "result": acquired}),
            (False, {"state": "closed", "result": {**acquired, "contentSha256": "bad"}}),
            (False, {"state": "closed", "result": {**acquired, "byteSize": -1}}),
            (False, {"state": "closed", "result": {**acquired, "selectionRef": "hidden"}}),
            (True, {"state": "closed", "result": catalog}),
            (True, {"state": "closed", "result": {**catalog, "sourceBinding": "graphContent"}}),
            (True, {"state": "closed", "result": {**failure, "action": "dicomCatalog"}}),
            (False, {"state": "closed", "result": {**catalog, "sourceBinding": "inspectionOnly"}}),
            (False, {"state": "closed", "result": {**catalog, "pixelsDecoded": True}}),
            (False, {"state": "closed", "result": {**catalog, "memberPath": "private"}}),
            (False, {"state": "closed", "result": {**catalog, "memberCount": 1_000_001}}),
            (False, {"state": "closed", "result": {**catalog, "reportedMetadataComplete": False}}),
            (True, {"state": "closed", "result": frame}),
            (True, {"state": "closed", "result": {**frame, "sourceBinding": "graphContent"}}),
            (False, {"state": "closed", "result": {**frame, "sourceBinding": "inspectionOnly"}}),
            (False, {"state": "closed", "result": {**frame, "sourceBinding": "graphContent", "pixels": "private"}}),
            (False, {"state": "closed", "result": {**frame, "displayVerified": True}}),
            (False, {"state": "closed", "result": {**frame, "pixels": "private"}}),
            (True, {"state": "closed", "result": success}),
            (False, {"state": "pending", "readId": TICKET, "totalBytes": 1}),
            (False, {"state": "pending", "bytesRead": -1, "totalBytes": 1}),
            (False, {"state": "stopping", "result": success}),
            (False, {"state": "closed"}),
            (False, {"state": "closed", "result": {**failure, "reasonCodes": []}}),
            (False, {"state": "closed", "result": {**success, "openVerified": True}}),
            (False, {"state": "closed", "result": {**success, "revision": 1}}),
            (False, {"state": "closed", "result": {**success, "acquisitionRevisionVerified": False}}),
            (False, {"state": "closed", "result": {**success, "sourceBinding": "inspectionOnly"}}),
        ], response=True)

"""Synthetic report correspondence only. No Engine export, runtime or Catalog writes."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


FIXTURES = Path(__file__).resolve().parent / "workflows"
RAW = FIXTURES / "raw-drafts"
CHECK = FIXTURES.parent / "check_workflow_reports.py"
BROWSE = "external-media-browse"
VERIFY = "retained-media-verify"
COMBINED = "external-media-acquire-retained-verify"
COMMIT, ASSEMBLY, REGISTRY = "1" * 40, "2" * 64, "3" * 64


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, obj):
    path.write_bytes(json.dumps(obj).encode())


def edit(path, update):
    value = json.loads(path.read_bytes())
    update(value)
    save(path, value)


class WorkflowReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.catalog = self.root / "catalog"
        self.reports = self.root / "reports"
        self.reports.mkdir()
        (self.catalog / "flows").mkdir(parents=True)
        self.project = self.catalog / "project.json"
        self.project.write_bytes((FIXTURES / "project.draft.json").read_bytes())
        for row in json.loads(self.project.read_bytes())["flows"]:
            self.simulate(row["id"])

    def portable(self, flow):
        return self.catalog / "flows" / (flow + ".graphspec.json")

    def simulate(self, flow, projection=REGISTRY, *, graph_pin=None, manifest_pin=None):
        raw = RAW / (flow + ".raw.graphspec.json")
        graph = json.loads(raw.read_bytes())
        # Distinct test sentinels, not Engine's canonical hashing algorithm.
        graph_pin = graph_pin or hashlib.sha256(f"test-graph-{flow}".encode()).hexdigest()
        manifest_pin = manifest_pin or hashlib.sha256(f"test-manifest-{flow}".encode()).hexdigest()
        manifest = dict(schemaId="linnaeus.graphspec.reproducibility.v1", graphSchemaVersion=1,
                        graphSha256=graph_pin, nodeSchemaProjectionSha256=projection,
                        nodeSchemaAuthorityId="linnaeus.node-type-schema.native.v1",
                        seeds={}, modelArtifacts=[], deterministicLimits=[], manifestSha256=manifest_pin)
        save(self.portable(flow), dict(documentSchema="linnaeus.graphspec.portable.v1",
                                       graphSha256=manifest["graphSha256"], graph=graph, reproducibility=manifest))
        binary_digest = digest(self.portable(flow))
        nodes = [dict(nodeId=n["nodeId"], nodeTypeId=n["nodeTypeId"], schemaVersion=1,
                      requiredCapabilities=[n["nodeTypeId"]]) for n in graph["nodes"]]
        edges = [] if flow != COMBINED else [
            dict(edgeId="acquire-to-verify", fromNodeId="acquire", fromPortId="retained",
                 toNodeId="verify", toPortId="handle")]
        steps = ["author", "import"] + (["handle.import"] if flow == VERIFY else [])
        for step in steps:
            author = step == "author"
            port = "handle" if step == "handle.import" else "request"
            save(self.reports / f"{flow}.{step}.json", dict(
                format="linnaeus.workflow-author-result.v1", engineCommit=COMMIT, engineGraphsSha256=ASSEMBLY,
                origin="authored" if author else "import", inputSha256=digest(raw) if author else binary_digest,
                graphId=graph["graphId"], graphSha256=manifest["graphSha256"], portableSha256=binary_digest,
                schemaProjectionSha256=projection, nodeCount=len(nodes), handoffCount=len(edges),
                nodes=nodes, handoffs=edges, externalInputs=[dict(NodeId=nodes[0]["nodeId"], PortId=port)],
                bindingIssues=[], registry="built-in", allowedModelIds=[], reviewOnly=False,
                completedDraftContainers=0, requiredInputsValid=True, runtimeQualification="not-run",
                outputWritten=author))

    def check(self, flow=None, *, accept=False, checker=CHECK):
        cmd = [sys.executable, "-I", "-B", str(checker), "--catalog", str(self.catalog),
               "--reports", str(self.reports), "--engine-commit", COMMIT, "--engine-graphs-sha256", ASSEMBLY]
        if flow is not None:
            cmd.extend(["--flow", flow])
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        self.assertEqual(0 if accept else 1, result.returncode, result.stderr)
        if accept:
            self.assertIn("correspondence", result.stdout)
            self.assertIn("Runtime not verified", result.stdout)
            self.assertIn(digest(self.portable(flow or COMBINED)), result.stdout)
        else:
            self.assertIn("REFUSED", result.stderr)
            self.assertNotIn("sensitive-example", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual("", result.stdout)  # No partial success on a failed set.

    def test_all_eight_flows_and_nine_bindings(self):
        self.assertEqual(8, len(list((self.catalog / "flows").iterdir())))
        self.assertEqual(9, len(list(RAW.glob("*.external-inputs.json"))))
        self.check(accept=True)

    def isolated_drafts(self):
        checker = self.root / CHECK.name
        shutil.copyfile(CHECK, checker)
        fixtures = self.root / "workflows"
        shutil.copytree(FIXTURES, fixtures, symlinks=True)
        self.assertFalse(any(path.is_symlink() for path in fixtures.rglob("*")))
        return checker, fixtures / "raw-drafts"

    def preflight(self, checker, *, accept=False, extra=()):
        result = subprocess.run([sys.executable, "-I", "-B", str(checker), "--check-drafts", *extra],
                                capture_output=True, text=True, timeout=10)
        if accept:
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn("8 drafts and 9 input sets", result.stdout)
            self.assertIn("Engine validation not verified", result.stdout)
        else:
            self.assertNotEqual(0, result.returncode)
            self.assertIn("REFUSED", result.stderr)
            self.assertNotIn("sensitive-example", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual("", result.stdout)

    def test_matching_reports_cannot_hide_a_lost_acquire_verify_edge(self):
        checker, raw = self.isolated_drafts()
        graph = raw / f"{COMBINED}.raw.graphspec.json"
        self.check(COMBINED, accept=True, checker=checker)
        edit(graph, lambda g: g.update(edges=[]))
        portable = self.portable(COMBINED)
        edit(portable, lambda doc: doc.update(graph=json.loads(graph.read_bytes())))
        for step, source in [("author", graph), ("import", portable)]:
            edit(self.reports / f"{COMBINED}.{step}.json",
                 lambda r: r.update(handoffs=[], handoffCount=0, inputSha256=digest(source),
                                    portableSha256=digest(portable)))
        self.check(COMBINED, checker=checker)
        self.check(checker=checker)

    def test_preflight_preserves_line_endings_and_both_verify_options(self):
        checker, raw = self.isolated_drafts()
        self.preflight(checker, accept=True)
        for path in raw.iterdir():
            path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
        self.preflight(checker, accept=True)
        self.preflight(checker, extra=("--flow", COMBINED))
        (raw / f"{VERIFY}.handle-alternative.external-inputs.json").unlink()
        self.preflight(checker)

    def test_extra_entries_cannot_extend_the_reviewed_inventory(self):
        checker, raw = self.isolated_drafts()
        for directory in (raw.parent, raw):
            with self.subTest(directory=directory.name):
                extra = directory / "sensitive-example.json"
                save(extra, {})
                self.preflight(checker)
                self.check(COMBINED, checker=checker)
                extra.unlink()
        (raw / "unexpected").mkdir()
        self.preflight(checker)

    def test_preflight_refuses_unreviewed_wiring_before_engine_authoring(self):
        checker, raw = self.isolated_drafts()
        req = dict(nodeId="verify", portId="request")
        handle = dict(nodeId="verify", portId="handle")
        for flow, rows in [(VERIFY, []), (VERIFY, [req, handle]),
                           (COMBINED, [dict(nodeId="acquire", portId="request"), req]),
                           (VERIFY, [req, dict(nodeId="verify", portId="unknown")]),
                           (VERIFY, [dict(nodeId="sensitive-example", portId="request")])]:
            with self.subTest(flow=flow, rows=rows):
                path = raw / f"{flow}.external-inputs.json"
                original = path.read_bytes()
                save(path, rows)
                self.preflight(checker)
                path.write_bytes(original)
        edit(raw / f"{COMBINED}.raw.graphspec.json", lambda g: g.update(edges=[]))
        self.preflight(checker)

    def test_reviewed_input_set_has_not_drifted_with_the_simulator(self):
        # Preserve reviewed IDs, edges, inputs and config independently of the simulator.
        files = sorted(FIXTURES.rglob("*.json"), key=lambda p: p.relative_to(FIXTURES).as_posix())
        self.assertEqual(18, len(files))
        bundle = hashlib.sha256()
        for path in files:
            bundle.update(path.relative_to(FIXTURES).as_posix().encode() + b"\0")
            bundle.update(hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).digest())
        self.assertEqual("e8529b40d628fa6fc31f95dc4bef43d4b4b2b1ad052a4549e39d9f17758de5f9",
                         bundle.hexdigest())

    def test_one_flow_can_be_checked_before_project_assembly(self):
        self.project.unlink()
        self.portable(BROWSE).unlink()
        self.check(COMBINED, accept=True)
        self.check()

    def test_mixed_registry_projection_even_when_one_flow_is_internally_consistent(self):
        self.simulate(VERIFY, "9" * 64)
        self.check(VERIFY, accept=True)
        self.check()

    def test_distinct_flows_cannot_reuse_another_graph_or_manifest_digest(self):
        other = json.loads(self.portable(BROWSE).read_bytes())["reproducibility"]
        for field, pin in (("graph_pin", other["graphSha256"]), ("manifest_pin", other["manifestSha256"])):
            with self.subTest(field=field):
                # All three Verify reports agree with their own document, including
                # its new byte digest. Only a project-wide comparison can catch this.
                self.simulate(VERIFY, **{field: pin})
                self.check(VERIFY, accept=True)
                self.check()

    def test_full_staging_check_refuses_an_undeclared_portable_document(self):
        self.portable("sensitive-example").write_bytes(self.portable(BROWSE).read_bytes())
        self.check(BROWSE, accept=True)
        self.check()

    def test_v1_report_cannot_add_a_second_binding_or_qualification_claim(self):
        for step in ("author", "import", "handle.import"):
            with self.subTest(step=step):
                self.simulate(VERIFY)
                edit(self.reports / f"{VERIFY}.{step}.json",
                     lambda r: r.update(ExternalInputs=[], runtimeVerified=True))
                self.check(VERIFY)

    def test_verify_requires_both_separate_import_proofs(self):
        alternate = self.reports / f"{VERIFY}.handle.import.json"
        alternate.unlink()
        self.check(VERIFY)
        alternate.write_bytes((self.reports / f"{VERIFY}.import.json").read_bytes())
        self.check(VERIFY)
        edit(alternate, lambda r: r["externalInputs"].append(dict(NodeId="verify", PortId="handle")))
        self.check(VERIFY)

    def test_stale_or_unbound_reports(self):
        path = self.reports / f"{COMBINED}.import.json"
        original = path.read_bytes()
        for field, bad in [
                ("engineCommit", "f" * 40), ("engineGraphsSha256", "f" * 64),
                ("inputSha256", "e" * 64), ("graphSha256", "6" * 64),
                ("schemaProjectionSha256", "7" * 64), ("origin", "authored"),
                ("reviewOnly", True), ("outputWritten", True), ("requiredInputsValid", 1),
                ("bindingIssues", ["sensitive-example"]), ("runtimeQualification", "passed"),
                ("externalInputs", []), ("externalInputs", [dict(NodeId="verify", PortId="request")]),
                ("handoffCount", True), ("nodeCount", 1), ("registry", "other")]:
            with self.subTest(field=field):
                path.write_bytes(original)
                edit(path, lambda r: r.update({field: bad}))
                self.check(COMBINED)

    def test_altered_instance_port_schema_or_capability(self):
        path = self.reports / f"{COMBINED}.author.json"
        original = path.read_bytes()
        for group, key, value in [("handoffs", "toPortId", "request"), ("handoffs", "fromPortId", "page"),
                                  ("nodes", "nodeId", "other"), ("nodes", "schemaVersion", 2),
                                  ("nodes", "requiredCapabilities", [])]:
            with self.subTest(key=key):
                path.write_bytes(original)
                edit(path, lambda r: r[group][0].update({key: value}))
                self.check(COMBINED)

    def test_raw_input_or_substituted_config_cannot_pass_with_matching_byte_pins(self):
        path = self.portable(BROWSE)
        for raw in (True, False):
            with self.subTest(raw=raw):
                self.simulate(BROWSE)
                if raw:
                    path.write_bytes((RAW / f"{BROWSE}.raw.graphspec.json").read_bytes())
                else:
                    edit(path, lambda p: p["graph"]["nodes"][0]["config"].update(effectPolicy="artifact-write"))
                for step in ("author", "import"):
                    updates = {"portableSha256": digest(path)}
                    if step == "import":
                        updates["inputSha256"] = digest(path)
                    edit(self.reports / f"{BROWSE}.{step}.json", lambda r: r.update(updates))
                self.check(BROWSE)

    def test_portable_reserialization_and_author_input_drift(self):
        path = self.portable(BROWSE)
        path.write_bytes(path.read_bytes() + b"\n")
        self.check(BROWSE)
        self.simulate(BROWSE)
        edit(self.reports / f"{BROWSE}.author.json", lambda r: r.update(inputSha256=digest(path)))
        self.check(BROWSE)

    def test_unreviewed_manifest_or_envelope_with_matching_report_pins(self):
        path = self.portable(BROWSE)
        for key, bad in [("modelArtifacts", ["sensitive-example"]), ("seeds", {"slot": 4}),
                         ("deterministicLimits", ["other"]), ("unexpected", True), ("envelope", 1)]:
            with self.subTest(key=key):
                self.simulate(BROWSE)
                edit(path, lambda p: (p if key == "envelope" else p["reproducibility"]).update({key: bad}))
                local = digest(path)
                edit(self.reports / f"{BROWSE}.author.json", lambda r: r.update(portableSha256=local))
                edit(self.reports / f"{BROWSE}.import.json",
                     lambda r: r.update(portableSha256=local, inputSha256=local))
                self.check(BROWSE)

    def test_project_must_cover_exact_reviewed_set(self):
        edit(self.project, lambda p: p["flows"].pop())
        self.check()

    def test_duplicate_keys_nonfinite_large_and_missing_fields_are_refused(self):
        path = self.reports / f"{VERIFY}.import.json"
        original = path.read_bytes()
        for malformed in (b'{"reviewOnly":true,' + original[1:], b'{"extra":NaN,' + original[1:],
                          b" " * 1_048_577 + original, b'{}', b'["sensitive-example"]'):
            path.write_bytes(malformed)
            self.check(VERIFY)

    def test_linked_report_is_not_an_input(self):
        path = self.reports / f"{BROWSE}.import.json"
        outside = self.root / "sensitive-example"
        path.rename(outside)
        try:
            path.symlink_to(outside)
        except OSError:
            self.skipTest("File symlinks unsupported")
        self.check(BROWSE)

    def test_unknown_flow_never_becomes_a_path(self):
        self.check("../sensitive-example")

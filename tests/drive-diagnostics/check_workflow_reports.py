"""Compare selected author-graph.ps1 results with the reviewed Drive inputs.

Read-only consumer check. Only Engine can export a portable graph, resolve its
schema or validate executable wiring. Reports must come from trusted runs.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import NamedTuple


FIXTURES = Path(__file__).resolve().parent / "workflows"
RAW = FIXTURES / "raw-drafts"
VERIFY = "retained-media-verify"
REVIEWED_INPUTS = "e8529b40d628fa6fc31f95dc4bef43d4b4b2b1ad052a4549e39d9f17758de5f9"


class FlowEvidence(NamedTuple):
    portable: str
    projection: str
    graph_id: str
    graph: str
    manifest: str


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def match(actual, expected, field):
    # Python equality alone accepts 1 for true and 1.0 for schema version 1.
    require(json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True), field)


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate property")
    return obj


def invalid_number(_):
    raise ValueError("unexpected number")


def read(path, limit=1_048_576, *, fixture_hashes=None):
    path = path.absolute()
    for part in [*reversed(path.parents), path]:
        info = part.lstat()
        require(not stat.S_ISLNK(info.st_mode) and
                not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                "linked input")
    require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= limit, "input bounds")
    with path.open("rb") as stream:
        require(os.path.samestat(info, os.fstat(stream.fileno())), "file changed")
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        require(after.st_mtime_ns == info.st_mtime_ns and after.st_size == info.st_size, "file changed")
    require(len(data) == info.st_size, "input size")
    value = json.loads(data.decode("utf-8"), object_pairs_hook=unique,
                       parse_constant=invalid_number, parse_float=invalid_number)
    if fixture_hashes is not None:
        # Only the reviewed bundle tolerates checkout line endings. Author and
        # import receipts must still identify the exact bytes read below.
        name = path.relative_to(FIXTURES).as_posix()
        fixture_hashes[name] = hashlib.sha256(data.replace(b"\r\n", b"\n")).digest()
    return value, hashlib.sha256(data).hexdigest()


def check_inventory(directory, expected):
    # Only list known directories after read() has checked their ancestors.
    # Reject an unexpected name without opening it or descending into it.
    with os.scandir(directory) as entries:
        for entry in entries:
            require(entry.name in expected, "unexpected entry")
            expected.remove(entry.name)
    require(not expected, "incomplete inventory")


def reviewed_drafts():
    # Compare reports against the same bytes we checked. Matching changes to
    # a draft, its export and both reports cannot redefine the reviewed wiring.
    hashes = {}
    fixtures = {}

    def load(path, limit=1_048_576):
        fixtures[path] = read(path, limit, fixture_hashes=hashes)
        return fixtures[path][0]

    project = load(FIXTURES / "project.draft.json")
    flows = [row["id"] for row in project["flows"]]
    require(len(set(flows)) == len(flows) == 8 and VERIFY in flows and
            all(re.fullmatch("[a-z0-9-]{1,100}", name) for name in flows), "fixture inventory")
    for flow in flows:
        load(RAW / f"{flow}.raw.graphspec.json")
        load(RAW / f"{flow}.external-inputs.json", 65536)
    load(RAW / f"{VERIFY}.handle-alternative.external-inputs.json", 65536)
    check_inventory(FIXTURES, {"project.draft.json", RAW.name})
    check_inventory(RAW, {path.name for path in fixtures if path.parent == RAW})
    bundle = hashlib.sha256()
    for name, digest in sorted(hashes.items()):
        bundle.update(name.encode() + b"\0")
        bundle.update(digest)
    require(len(hashes) == 18 and bundle.hexdigest() == REVIEWED_INPUTS, "reviewed fixtures")
    return project, flows, fixtures


def pin(value, length=64):
    require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{%d}" % length, value), "digest")
    return value


def check_flow(args, flow, fixtures):
    draft, source_hash = fixtures[RAW / f"{flow}.raw.graphspec.json"]
    portable, digest = read(args.catalog / "flows" / f"{flow}.graphspec.json", 8_388_608)
    require(set(portable) == {"documentSchema", "graphSha256", "graph", "reproducibility"} and
            portable["documentSchema"] == "linnaeus.graphspec.portable.v1", "portable document")
    match(portable["graph"], draft, "authored graph")
    manifest = portable["reproducibility"]
    graph_hash = pin(portable["graphSha256"])
    projection = pin(manifest["nodeSchemaProjectionSha256"])
    # These reviewed flows use no models, seed overrides or determinism exceptions.
    # Engine owns the canonical graph and manifest hash algorithms.
    match(manifest, dict(schemaId="linnaeus.graphspec.reproducibility.v1",
                         graphSchemaVersion=draft["schemaVersion"], graphSha256=graph_hash,
                         nodeSchemaAuthorityId="linnaeus.node-type-schema.native.v1",
                         nodeSchemaProjectionSha256=projection, modelArtifacts=[], seeds={},
                         deterministicLimits=[], manifestSha256=pin(manifest["manifestSha256"])), "manifest")

    nodes = [dict(nodeId=node["nodeId"], nodeTypeId=node["nodeTypeId"], schemaVersion=1,
                  requiredCapabilities=[node["nodeTypeId"]]) for node in draft["nodes"]]
    edges = [dict(edgeId=edge["edgeId"], fromNodeId=edge["source"]["nodeId"],
                  fromPortId=edge["source"]["portId"], toNodeId=edge["target"]["nodeId"],
                  toPortId=edge["target"]["portId"]) for edge in draft["edges"]]
    expected = dict(format="linnaeus.workflow-author-result.v1", engineCommit=args.engine_commit,
                    engineGraphsSha256=args.engine_graphs_sha256, registry="built-in",
                    graphId=draft["graphId"], graphSha256=graph_hash, portableSha256=digest,
                    schemaProjectionSha256=projection, nodeCount=len(nodes), nodes=nodes,
                    handoffCount=len(edges), handoffs=edges, bindingIssues=[], allowedModelIds=[],
                    requiredInputsValid=True, reviewOnly=False, completedDraftContainers=0,
                    runtimeQualification="not-run")
    steps = ["author", "import"]
    if flow == VERIFY:
        steps.append("handle.import")
    for step in steps:
        author = step == "author"
        alternate = step == "handle.import"
        variant = ".handle-alternative" if alternate else ""
        inputs, _ = fixtures[RAW / f"{flow}{variant}.external-inputs.json"]
        # The combined flow binds Verify.handle on its edge. Standalone
        # Verify exercises each alternative in its own import of identical bytes.
        port = "handle" if alternate else "request"
        instance = nodes[0]["nodeId"]
        match(inputs, [{"nodeId": instance, "portId": port}], "input fixture")
        report, _ = read(args.reports / f"{flow}.{step}.json")
        fields = dict(expected, origin="authored" if author else "import", outputWritten=author,
                      inputSha256=source_hash if author else digest,
                      externalInputs=[dict(NodeId=instance, PortId=port)])
        # Compare the entire reviewed v1 report so a second binding or
        # qualification claim cannot hide behind the expected fields.
        match(report, fields, "author/import report")
    return FlowEvidence(digest, projection, draft["graphId"], graph_hash, manifest["manifestSha256"])


def check_project(directory, results):
    check_inventory(directory, {f"{flow}.graphspec.json" for flow in results})
    evidence = list(results.values())
    require(len({row.projection for row in evidence}) == 1, "mixed registry projections")
    # Engine includes graphId in the graph hash and the graph hash in the
    # manifest. These eight distinct graphs share only the registry projection.
    require(len({row.graph_id for row in evidence}) == len(results), "repeated graph ID")
    require(len({row.graph for row in evidence}) == len(results), "repeated graph digest")
    require(len({row.manifest for row in evidence}) == len(results), "repeated manifest digest")


def check(args):
    pin(args.engine_commit, 40)
    pin(args.engine_graphs_sha256)
    project, flows, fixtures = reviewed_drafts()
    if args.flow is not None:
        require(args.flow in flows, "unknown flow")
        flows = [args.flow]
    else:
        match(read(args.catalog / "project.json")[0], project, "project declaration")
    results = {flow: check_flow(args, flow, fixtures) for flow in flows}
    if args.flow is None:
        check_project(args.catalog / "flows", results)
    for flow, evidence in results.items():
        print(flow, evidence.portable)
    print(f"Checked report correspondence for {len(flows)} flow(s). Runtime not verified.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--check-drafts", action="store_true", help="Check only the reviewed fixture bundle")
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--reports", type=Path)
    parser.add_argument("--engine-commit")
    parser.add_argument("--engine-graphs-sha256")
    parser.add_argument("--flow", help="Check one flow before assembling the project declaration")
    try:
        args = parser.parse_args()
        if args.check_drafts:
            require(len(sys.argv) == 2, "draft preflight only")
            reviewed_drafts()
            print("Checked 8 drafts and 9 input sets against the reviewed project. Engine validation not verified.")
        else:
            if None in (args.catalog, args.reports, args.engine_commit, args.engine_graphs_sha256):
                parser.error("report checks require --catalog, --reports, --engine-commit and --engine-graphs-sha256")
            check(args)
    except (ValueError, OSError, KeyError, TypeError, RecursionError):
        # Report contents and local paths are outside the diagnostic output contract.
        sys.exit("REFUSED: Check the reviewed flow, exact pins, portable file and author/import reports.")

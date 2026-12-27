import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class IdentityBoundaryTests(unittest.TestCase):
    """Exercise the real shell guard without touching the committed projection."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.script = root / "scripts/verify-shell-boundary.ps1"
        self.script.parent.mkdir()
        shutil.copyfile(ROOT / "scripts" / self.script.name, self.script)
        self.projection = root / "src/drive-diagnostics/contracts.json"
        self.projection.parent.mkdir(parents=True)
        (self.projection.parent / "consumer.py").touch()
        (self.projection.parent / "fixture.csproj").write_text("<Project />")
        self.contract = json.loads((ROOT / self.projection.relative_to(root)).read_bytes())

    def verify(self):
        self.projection.write_text(json.dumps(self.contract))
        return subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-File", str(self.script)],
                              capture_output=True, text=True, timeout=15)

    def test_accepts_projected_identity_read(self):
        result = self.verify()
        self.assertEqual(0, result.returncode, result.stderr)

    def test_refuses_identity_substitutions(self):
        operations = self.contract["operations"]
        identity = operations.pop("whoAmI")
        for name, override in (("whoAmI", {"method": "POST"}),
                               ("whoAmI", {"path": "/v1/auth/other"}),
                               ("whoAmI", {"path": "/engine/v1/cloud/other"}),
                               ("whoAmI", {"operationId": "auth.other"}),
                               ("whoAmI", {"visibility": "internal"}),
                               ("whoAmI", {"path": [identity["path"]]}),
                               ("whoami", {}),
                               ("other", {"path": "/engine/v1/cloud/other"}),
                               ("other", {})):
            with self.subTest(name=name, override=override):
                operations[name] = {**identity, **override}
                result = self.verify()
                self.assertNotEqual(0, result.returncode)
                self.assertIn("Drive projection", result.stderr)
                del operations[name]

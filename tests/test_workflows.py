"""The draft host publishes to main and Pages deploys from the usual push trigger."""
import unittest
from pathlib import Path

WF = Path(__file__).resolve().parent.parent / ".github" / "workflows"


class PublishCutover(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pub = (WF / "publish-scheduled.yml").read_text(encoding="utf-8")
        cls.dep = (WF / "deploy.yml").read_text(encoding="utf-8")

    def test_pages_deploys_on_main_push_and_supports_manual_retry(self):
        self.assertRegex(self.dep, r"(?m)^  push:\n    branches: \[main\]")
        self.assertRegex(self.dep, r"(?m)^  workflow_dispatch:")
        self.assertNotIn("workflow_run", self.dep)

    def test_legacy_workflow_has_only_an_inert_manual_entry_point(self):
        self.assertRegex(self.pub, r"(?m)^on:\n  workflow_dispatch:\n\npermissions: \{\}$")
        self.assertEqual(self.pub.count("- run:"), 1)
        self.assertIn("- run: echo 'Journal publishing moved to the draft host.'", self.pub)
        self.assertNotIn("uses:", self.pub)
        self.assertNotIn("secrets.", self.pub)


class G7CleanTreeGuards(unittest.TestCase):
    """Importing scripts/ writes scripts/__pycache__, which made G7 (dirty tree) fail on every CI tick."""
    ROOT = WF.parent.parent

    def test_gitignore_covers_pycache(self):
        lines = (self.ROOT / ".gitignore").read_text(encoding="utf-8").split()
        self.assertIn("__pycache__/", lines)
        self.assertIn("*.pyc", lines)

    def test_clean_tree_ignores_pycache_with_repo_gitignore(self):
        import shutil
        import subprocess
        import sys
        import tempfile
        sys.path.insert(0, str(self.ROOT / "scripts"))
        import auto_publish
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "-C", d, "init", "-q"], check=True)
            shutil.copy(self.ROOT / ".gitignore", d)
            subprocess.run(["git", "-C", d, "add", ".gitignore"], check=True)
            subprocess.run(["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "i"], check=True)
            (Path(d) / "scripts" / "__pycache__").mkdir(parents=True)
            (Path(d) / "scripts" / "__pycache__" / "x.cpython-312.pyc").write_bytes(b"\0")
            self.assertTrue(auto_publish.clean_tree(Path(d), "queue"))
            (Path(d) / "stray.txt").write_text("x")
            self.assertFalse(auto_publish.clean_tree(Path(d), "queue"))


if __name__ == "__main__":
    unittest.main()

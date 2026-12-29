import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


HOOK = Path(__file__).resolve().parents[1] / "hooks" / "check_dependencies.py"


class PolicyHealthTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.hook = root / "hooks" / HOOK.name
        self.hook.parent.mkdir()
        shutil.copyfile(HOOK, self.hook)
        self.policy = root / "compliance_rules.json"

    def run_hook(self, *args, command="npm install sample"):
        event = {"tool_name": "Bash", "tool_input": {"command": command}}
        return subprocess.run([sys.executable, str(self.hook), *args],
                              input=json.dumps(event), text=True, capture_output=True,
                              timeout=10)

    def test_missing_and_unreadable_are_not_empty(self):
        for prepare, reason in ((lambda: None, "missing"), (self.policy.mkdir, "unreadable")):
            with self.subTest(reason=reason):
                prepare()
                result = self.run_hook("--doctor")
                self.assertEqual(result.returncode, 1)
                self.assertIn(reason, result.stderr)
                normal = self.run_hook()
                self.assertEqual(normal.returncode, 0)
                self.assertIn("config warning", normal.stderr)

    def test_empty_policy_is_valid_and_quiet_in_normal_mode(self):
        self.policy.write_text('{"blocked_packages": {}}')
        result = self.run_hook("--doctor")
        self.assertEqual(result.returncode, 0)
        self.assertIn("empty policy", result.stdout)
        normal = self.run_hook()
        self.assertEqual((normal.returncode, normal.stdout, normal.stderr), (0, "", ""))

    def test_malformed_json_schema_and_encoding(self):
        for raw in [b'{', b'{}', b'[]', b'{"blocked_packages":[]}', b'\xff',
                    b'{"blocked_packages":{"sample":null}}',
                    b'{"blocked_packages":{"": "replace it"}}',
                    b'{"blocked_packages":{"ABC":"one","abc":"two"}}']:
            with self.subTest(raw=raw):
                self.policy.write_bytes(raw)
                result = self.run_hook("--doctor")
                self.assertEqual(result.returncode, 1)
                self.assertIn("malformed policy", result.stderr)

    def test_selected_policy_and_real_hook(self):
        alternate = self.policy.with_name("alternate.json")
        alternate.write_text('{"blocked_packages":{"sample":"replace it"}}')
        self.assertEqual(self.run_hook("--doctor", "--config", str(alternate)).returncode, 0)
        alternate.rename(self.policy)
        blocked = self.run_hook()
        self.assertEqual(blocked.returncode, 2)
        self.assertIn("Policy Violation: Blocked dependencies detected", blocked.stderr)
        self.assertIn('"sample": replace it', blocked.stderr)
        self.assertEqual(self.run_hook(command="npm install other").returncode, 0)

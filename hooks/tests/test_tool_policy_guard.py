"""tool-policy-guard: each rule denies its case, lets the neighbouring case through, and an unreadable
policy is announced instead of looking enforced."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HOOK = pathlib.Path(__file__).resolve().parents[1] / "tool-policy-guard.py"
POLICY = {"rules": [
    {"id": "wait-50m", "tool": "ScheduleWakeup", "field": "delaySeconds", "op": "gt", "value": 3000,
     "reason": "one wait is at most 50 minutes"},
    {"id": "no-chat-files", "tool": "SendUserFile", "op": "always", "reason": "open the folder instead"},
    {"id": "no-image-read", "tool": "Read", "field": "file_path", "op": "suffix_in",
     "value": [".png", ".jpg", ".jpeg", ".webp", ".gif"], "reason": "images go to the owner's folder"},
    {"id": "no-fable-agent", "tool": "Agent", "field": "model", "op": "in", "value": ["fable"],
     "reason": "subagents run on Haiku or Opus"},
]}


def run(event: dict, policy) -> tuple[int, str]:
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ)
        env.pop("CLAUDE_ALLOW_TOOL_POLICY", None)
        env["TOOL_POLICY_FILE"] = str(pathlib.Path(tmp) / "policy.json")
        if policy is not None:
            pathlib.Path(env["TOOL_POLICY_FILE"]).write_text(
                policy if isinstance(policy, str) else json.dumps(policy), encoding="utf-8")
        r = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(event).encode(),
                           capture_output=True, env=env, timeout=30)
        return r.returncode, r.stdout.decode("utf-8", "replace")


def denied(out: str) -> bool:
    return any(json.loads(line).get("decision") == "block" for line in out.splitlines() if line.strip())


class ToolPolicyGuard(unittest.TestCase):
    CASES = [
        ({"tool_name": "ScheduleWakeup", "tool_input": {"delaySeconds": 3600}}, True),
        ({"tool_name": "ScheduleWakeup", "tool_input": {"delaySeconds": 3000}}, False),
        ({"tool_name": "ScheduleWakeup", "tool_input": {"delaySeconds": "soon"}}, True),
        ({"tool_name": "SendUserFile", "tool_input": {"files": ["a.png"]}}, True),
        ({"tool_name": "Read", "tool_input": {"file_path": "C:/x/sheet.JPG"}}, True),
        ({"tool_name": "Read", "tool_input": {"file_path": "C:/x/sheet.json"}}, False),
        ({"tool_name": "Agent", "tool_input": {"model": "Fable"}}, True),
        ({"tool_name": "Agent", "tool_input": {"model": "haiku"}}, False),
        ({"tool_name": "Agent", "tool_input": {}}, False),
        ({"tool_name": "Bash", "tool_input": {"command": "ls"}}, False),
    ]

    def test_rules(self):
        for event, want in self.CASES:
            rc, out = run(event, POLICY)
            self.assertEqual(rc, 0, event)
            self.assertIs(denied(out), want, (event, out))

    def test_missing_policy_allows_silently(self):
        rc, out = run({"tool_name": "SendUserFile", "tool_input": {}}, None)
        self.assertEqual((rc, out.strip()), (0, ""))

    def test_broken_policy_is_announced_not_silent(self):
        rc, out = run({"tool_name": "SendUserFile", "tool_input": {}}, "{not json")
        self.assertEqual(rc, 0)
        self.assertFalse(denied(out))
        self.assertIn("NO tool-policy rule is enforced", out)

    def test_unknown_op_is_announced_and_other_rules_still_hold(self):
        policy = {"rules": POLICY["rules"] + [{"id": "x", "tool": "Bash", "field": "command", "op": "regex", "value": "rm"}]}
        rc, out = run({"tool_name": "SendUserFile", "tool_input": {}}, policy)
        self.assertTrue(denied(out))
        self.assertIn("NOT enforced", out)

    def test_incomplete_rules_are_announced(self):
        for bad in ({"id": "nofield", "tool": "Read", "op": "gt"},
                    {"id": "novalue", "tool": "Read", "op": "gt", "field": "x"},
                    {"id": "notool", "op": "always"},
                    "not a dict"):
            rc, out = run({"tool_name": "Bash", "tool_input": {}}, {"rules": [bad]})
            self.assertIn("NOT enforced", out, bad)


if __name__ == "__main__":
    unittest.main()

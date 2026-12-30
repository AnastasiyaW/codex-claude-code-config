#!/usr/bin/env python3
"""PreToolUse: deny tool calls that a machine-local JSON policy forbids.

Prose rules such as "never wait longer than 50 minutes" or "never send files to the chat" lose to
task pressure; a policy file turns each of them into a check. The code is generic; the rules live in
`~/.claude/local/tool-policy.json` (override: TOOL_POLICY_FILE), so owner-specific limits never ship
in this public repository.

Policy shape:
    {"rules": [{"id": "...", "tool": "ScheduleWakeup", "field": "delaySeconds",
                "op": "gt", "value": 3000, "reason": "..."}]}
ops: "always" (no field), "gt" (number), "in" (case-insensitive string list),
     "suffix_in" (case-insensitive path suffix list).

Exit is always 0; a deny is a JSON block verdict. A missing policy file allows silently (the guard
is opt-in). A policy that does not parse, or a rule this code does not understand, is announced as a
systemMessage on every call: an unenforced rule must not look like an enforced one.
Bypass for one session: CLAUDE_ALLOW_TOOL_POLICY=1.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from safety_common import allow, block, bypass_env, log, read_event  # noqa: E402

OPS = {"always", "gt", "in", "suffix_in"}


def policy_path() -> Path:
    return Path(os.environ.get("TOOL_POLICY_FILE") or Path.home() / ".claude" / "local" / "tool-policy.json")


def load_rules(path: Path) -> tuple[list[dict], str]:
    """Return (rules, problem). problem is '' when every rule is understood."""
    if not path.is_file():
        return [], ""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        rules = data["rules"]
        assert isinstance(rules, list)
    except Exception as exc:  # noqa: BLE001 - any parse failure means nothing is enforced
        return [], f"tool-policy {path} does not parse ({exc!r}); NO tool-policy rule is enforced"
    good, bad = [], []
    for r in rules:
        ok = (isinstance(r, dict) and r.get("tool") and r.get("op") in OPS
              and (r["op"] == "always" or ("field" in r and "value" in r)))
        (good if ok else bad).append(r)
    problem = f"tool-policy {path}: {len(bad)} rule(s) not understood and NOT enforced: {bad!r}"[:600] if bad else ""
    return good, problem


def matches(rule: dict, tool_input: dict) -> bool:
    op = rule["op"]
    if op == "always":
        return True
    value = tool_input.get(rule["field"])
    if value is None:
        return False
    if op == "gt":
        try:
            return float(value) > float(rule["value"])
        except (TypeError, ValueError):
            return True  # an unreadable number cannot be shown to be within the limit
    text = str(value).strip().lower()
    wanted = [str(v).lower() for v in rule["value"]]
    if op == "in":
        return text in wanted
    return any(text.endswith(s) for s in wanted)


def decide(event: dict, rules: list[dict]) -> dict | None:
    tool = event.get("tool_name", "")
    tool_input = event.get("tool_input") or {}
    for rule in rules:
        if rule["tool"] == tool and matches(rule, tool_input):
            return rule
    return None


def main() -> None:
    event = read_event()
    rules, problem = load_rules(policy_path())
    if problem:
        print(json.dumps({"systemMessage": problem}, ensure_ascii=False))
    hit = decide(event, rules)
    if hit is None:
        allow()
    target = json.dumps(event.get("tool_input") or {}, ensure_ascii=False)
    if bypass_env("CLAUDE_ALLOW_TOOL_POLICY"):
        log("WARN", "tool_policy_guard", "bypass", hit.get("id", ""), target)
        allow()
    log("BLOCK", "tool_policy_guard", "deny", hit.get("id", ""), target)
    block(f"tool-policy rule '{hit.get('id', '?')}': {hit.get('reason', 'denied by policy')}")


if __name__ == "__main__":
    main()

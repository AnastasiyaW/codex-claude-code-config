# -*- coding: utf-8 -*-
"""precompact-handoff-guard: chronicle reminder before compaction.

Measured 2026-12-04 over 30 days of one hub: 1870 compactions, a chronicle
written before only 8. The hook reminds only for a project that already keeps
.claude/chronicles/<slug>.md and only when that chronicle has gone quiet.
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

HOOK = pathlib.Path(__file__).resolve().parents[1] / "precompact-handoff-guard.py"
FAILS: list[str] = []


def check(name: str, condition: bool, detail: object = "") -> None:
    if not condition:
        FAILS.append(f"{name}: {detail}")


def make_hub(root: pathlib.Path, slug: str, chronicle_age_h: float | None) -> None:
    stamp = time.strftime("%Y-%m-%d_%H-%M")
    (root / ".claude" / "handoffs" / slug).mkdir(parents=True)
    (root / ".claude" / "handoffs" / slug / f"{stamp}_abcd1234.md").write_text("# h\n", encoding="utf-8")
    if chronicle_age_h is not None:
        chron = root / ".claude" / "chronicles" / f"{slug}.md"
        chron.parent.mkdir(parents=True)
        chron.write_text("# chronicle\n", encoding="utf-8")
        old = time.time() - chronicle_age_h * 3600
        os.utime(chron, (old, old))


def run(root: pathlib.Path) -> str:
    proc = subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps({"cwd": str(root), "trigger": "auto"}),
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    check("hook exits 0 without stderr", proc.returncode == 0 and not proc.stderr.strip(), proc.stderr[-300:])
    return proc.stdout


def case(slug: str, chronicle_age_h: float | None) -> str:
    with tempfile.TemporaryDirectory() as temp:
        root = pathlib.Path(temp)
        make_hub(root, slug, chronicle_age_h)
        return run(root)


out = case("alpha", 30)
check("quiet chronicle -> reminder", "CHRONICLE: project 'alpha'" in out, out)
check("handoff path still OK", "[precompact] OK" in out, out)

out = case("alpha", 0.5)
check("fresh chronicle -> silent", "CHRONICLE" not in out, out)

out = case("alpha", None)
check("no chronicle -> silent (narrow)", "CHRONICLE" not in out and "[precompact] OK" in out, out)

out = case("codex-auto", 30)
check("auto-draft slug is ignored", "CHRONICLE" not in out, out)

with tempfile.TemporaryDirectory() as temp:
    root = pathlib.Path(temp)
    make_hub(root, "alpha", None)
    (root / ".claude" / "chronicles").write_text("not a folder", encoding="utf-8")
    real_reminder_failure = run(root)
check("reminder fault keeps the handoff check", "[precompact] OK" in real_reminder_failure, real_reminder_failure)

if FAILS:
    print("FAIL")
    for f in FAILS:
        print("  " + f)
    sys.exit(1)
print("OK: 5 cases")

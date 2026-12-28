"""Two guards must not demand opposite things (owner 2026-12-28).

She answered «Да, останови» to a proposal to stop a named unit. human-confirmation-guard
refused, because the unit belongs to the box's own access (tailscale), and stop-phrase-guard
then blocked the answer that handed her the command: "run it yourself". Neither way was open.

Now the refusal of a stop she approved starts with OWNER-ONLY STEP, and stop-phrase-guard lets
exactly that command be handed over. The protection is not weaker: the stop is still refused,
and any other work given to the owner still blocks.

Both hooks run as the harness runs them, on a synthetic transcript; the refusal in it is the
real output of the first hook. Nothing is executed.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HOOKS = Path(os.environ.get("HOOKS_DIR", Path(__file__).resolve().parents[1])).resolve()
MARK = "OWNER-ONLY STEP"
UNIT = "tailscale-keeper"
CMD = f"ssh build-box 'sudo systemctl stop {UNIT}.service'"
SAME = CMD.replace("'", '"')
OFFER = f"Ссылка живёт 95 секунд. Остановлю сторожа: `sudo systemctl stop {UNIT}.service`"
TASK = "Исправь вход на сервер и доведи задачу до конца."
YES = "Да, останови"
FENCE = "`" * 3


def handoff(command: str, lead: str = "Запусти:", tail: str = "") -> str:
    return f"Хук отказал окончательно, шаг за тобой. {lead}\n\n{FENCE}powershell\n{command}\n{FENCE}\n{tail}"


def human(text: str) -> dict:
    return {"type": "user", "origin": {"kind": "human"}, "isSidechain": False,
            "message": {"role": "user", "content": text}}


def said(text: str) -> dict:
    return {"type": "assistant", "isSidechain": False,
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def call(command: str, side: bool = False) -> dict:
    return {"type": "assistant", "isSidechain": side, "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": command}}]}}


def result(text: str, by_hook: bool = True, side: bool = False, **decision) -> dict:
    row = {"type": "user", "isSidechain": side, "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "is_error": by_hook, "content": text}]}}
    if by_hook:
        row["permissionDecision"] = {"decision": "reject", "source": "hook", **decision}
    return row


class OwnerOnlyStep(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="owner-only-step-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / ".claude").mkdir()

    def hook(self, name: str, rows: list[dict], **event) -> str:
        """The block reason, or '' when the hook lets it pass."""
        # the Stop guard falls silent after three blocks in one folder; every case starts at zero
        (self.dir / ".claude" / ".stop-phrase-guard-fired").unlink(missing_ok=True)
        path = self.dir / "t.jsonl"
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        env = {**os.environ, "HOME": str(self.dir), "USERPROFILE": str(self.dir), "PYTHONUTF8": "1"}
        done = subprocess.run([sys.executable, "-B", str(HOOKS / name)], cwd=self.dir, env=env, timeout=60,
                              input=json.dumps({"transcript_path": str(path), "session_id": "s", **event}),
                              capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(0, done.returncode, done.stderr)
        return json.loads(done.stdout)["reason"] if done.stdout.strip() else ""

    def refusal(self, prompt: str = YES, command: str = CMD, offer: str = OFFER) -> str:
        return self.hook("human-confirmation-guard.py", [human(TASK), said(offer), human(prompt)],
                         tool_name="Bash", tool_input={"command": command})

    def stop(self, answer: str, *between: dict) -> str:
        return self.hook("stop-phrase-guard.py", [human(TASK), said(OFFER), human(YES), *between, said(answer)],
                         hook_event_name="Stop")

    def refused(self) -> tuple[dict, dict]:
        return call(CMD), result("PreToolUse:Bash hook error: " + self.refusal())

    # the refusing guard
    def test_named_protected_stop_is_refused_as_owner_only(self) -> None:
        # the real exchange named the unit in prose, without a command
        prose = f"Пока работает `{UNIT}`, ссылка умирает. Остановить {UNIT} на время входа?"
        for prompt, offer in ((YES, OFFER), (YES, prose), (f"останови {UNIT}", "Смотрю дальше.")):
            with self.subTest(prompt=prompt, offer=offer):
                self.assertTrue(self.refusal(prompt, offer=offer).startswith(MARK))

    def test_no_marker_when_she_objects_or_was_not_told(self) -> None:
        for prompt, command, offer in (
            ("а зачем его останавливать?", CMD, OFFER),
            ("не останавливай", CMD, OFFER),
            (YES, CMD.replace(UNIT, "sshd"), OFFER),            # another unit than the one she was told
            (YES, CMD.replace(UNIT, "tailscale"), OFFER),       # a part of the name is another unit
            (YES, CMD, "Нашла причину, смотрю дальше."),        # she was told no name
            (YES, CMD + " && rm -rf /srv/data", OFFER),         # more than a stop
        ):
            with self.subTest(prompt=prompt, command=command, offer=offer):
                why = self.refusal(prompt, command, offer)
                self.assertTrue(why)
                self.assertNotIn(MARK, why)

    def test_ordinary_unit_still_passes(self) -> None:
        self.assertEqual("", self.refusal(command=CMD.replace(UNIT, "report-worker"),
                                          offer=OFFER.replace(UNIT, "report-worker")))

    # the Stop guard
    def test_exact_command_may_be_handed_over(self) -> None:
        for answer in (handoff(CMD), handoff(SAME), handoff(SAME, "Нажми Run:"),
                       f"Отказ окончательный. Запусти `{CMD}`", f"Запусти:\n`{CMD}`."):
            with self.subTest(answer=answer):
                self.assertEqual("", self.stop(answer, *self.refused()))

    def test_anything_else_is_still_homework(self) -> None:
        for answer in (
            handoff(CMD + "; tailscale status"),
            handoff("npm run build"),
            handoff(CMD, tail="Потом настрой прокси.\n"),
            handoff(CMD, "Настрой прокси и запусти:"),
            handoff(CMD, tail=f"Запусти:\n\n{FENCE}\nnpm run build --prod\n{FENCE}\n"),
            f"Запусти:\n\n{FENCE}\nnpm run build --prod\n{FENCE}\n" + handoff(CMD),
            # review 2026-12-28: other work beside the command, without a verb the guard knows
            f"Запусти `{CMD}` и потом `rm -rf /srv/data`",
            f"Запусти `{CMD}` и потом удали /srv/data целиком.",
            f"Запусти `{CMD}` и перезапусти nginx на build-box.",
            f"Запусти `{CMD}`.\n\nЕщё `ssh build-box 'systemctl restart nginx'` тоже сделай.",
            handoff(CMD, tail="И потом удали /srv/data целиком.\n"),
            handoff(CMD, "Удали /srv/data и запусти:"),
            handoff(CMD, "Запусти после удаления /srv/data:"),
            f"Потом удали /srv/data. Запусти `{CMD}`",
            f"Delete /srv/data\nRun `{CMD}`",
            # review 3: the verb was blanked together with the path it touches
            f"Потом удали/srv/data. Запусти `{CMD}`",
            f"Delete/srv/data. Run `{CMD}`",
            f"Потом `удали` /srv/data. Запусти `{CMD}`",
        ):
            with self.subTest(answer=answer):
                self.assertIn("Agent-owned work", self.stop(answer, *self.refused()))

    def test_only_a_real_and_fresh_refusal_counts(self) -> None:
        ask, no = self.refused()
        text = no["message"]["content"][0]["content"]
        cases = {
            "never refused": (),
            "printed by a command": (ask, result(text, by_hook=False)),
            "refused by the owner": (ask, result(text, source="user")),
            "allowed": (ask, result(text, decision="allow")),
            "in a subagent": (call(CMD, side=True), result(text, side=True)),
            "another refusal quoting the marker": (ask, result("PreToolUse:Bash hook error: blocked: " + MARK)),
            "before her new message": (ask, no, human("Не получилось.")),
        }
        for name, rows in cases.items():
            with self.subTest(name):
                self.assertIn("Agent-owned work", self.stop(handoff(CMD), *rows))

    def test_odd_rows_do_not_break_the_guard(self) -> None:
        for odd in ([], "x", None, {"command": 5}):
            row = call(CMD)
            row["message"]["content"][0]["input"] = odd
            with self.subTest(odd=odd):
                self.assertIn("Agent-owned work", self.stop(handoff(CMD), row, self.refused()[1]))

    def test_message_as_a_string_does_not_break_the_guard(self) -> None:
        rows = [{"type": "user", "message": "x"}, *self.refused()]
        self.assertEqual("", self.stop(handoff(CMD), *rows))

    def test_long_message_is_judged_fast(self) -> None:
        refused = self.refused()
        for text in ("run" + " " * 200_000 + "x", "run " + " " * 100_000 + "`" + "a" * 100_000):
            begun = time.monotonic()
            self.stop(text, *refused)
            self.assertLess(time.monotonic() - begun, 10)   # was 74 s and 178 s

    def test_harness_rows_do_not_age_the_refusal(self) -> None:
        note = {"type": "user", "isMeta": True, "message": {"role": "user", "content": "Stop hook feedback: go on"}}
        self.assertEqual("", self.stop(handoff(CMD), *self.refused(), note))


if __name__ == "__main__":
    unittest.main()

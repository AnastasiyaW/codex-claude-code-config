"""Owner 2026-12-18 («поправь хук, разреши docker rm и rmi»): docker removals sent through our ssh multiplexer
(`python <mux> run <alias> -- '<cmd>'`) count as plain ssh. Containers stay named exactly. Names here are generic;
synthetic transcripts only, nothing is executed."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HOOK = Path(os.environ.get("HCG_UNDER_TEST") or Path(__file__).resolve().parents[1] / "human-confirmation-guard.py")
_SPEC = importlib.util.spec_from_file_location("hcg", HOOK)
hcg = importlib.util.module_from_spec(_SPEC)
_argv, sys.argv = sys.argv, [str(HOOK)]
_SPEC.loader.exec_module(hcg)
sys.argv = _argv

_DIR = Path(tempfile.mkdtemp(prefix="hcg-mux-")).resolve()
(_DIR / "tools").mkdir()
(_DIR / "tools" / "mux.py").write_text("# test multiplexer\n", encoding="utf-8")
MUX = (_DIR / "tools" / "mux.py").as_posix()
CONTAINERS = "alpha2 app-llm-beta35 app-llm-beta35-v3"
BLOCK = ("**Удаление** — 3 контейнера, ответь «да»:\n```\ndocker container alpha2\n"
         "docker container app-llm-beta35\ndocker container app-llm-beta35-v3\n```\n")


def tearDownModule() -> None:
    shutil.rmtree(_DIR, ignore_errors=True)


def mux(cmd: str, alias: str = "host1", script: str = MUX) -> str:
    return f"python {script} run {alias} -- '{cmd}'"


class Base(unittest.TestCase):
    def setUp(self) -> None:
        saved = getattr(hcg, "SSH_MUX_SCRIPTS", None)
        self.addCleanup(setattr, hcg, "SSH_MUX_SCRIPTS", saved)
        hcg.SSH_MUX_SCRIPTS = frozenset({hcg._real_script(MUX)})
        hcg.APPROVAL_LOG = _DIR / "_docker_mux_audit.jsonl"


class MuxShape(Base):
    def test_mux_docker_rm_is_read_like_ssh(self) -> None:
        self.assertEqual(hcg.docker_rm_targets(mux(f"sudo docker rm {CONTAINERS}")),
                         [("container", n) for n in CONTAINERS.split()])
        self.assertTrue(hcg.image_rm_only(mux("sudo docker rmi golang:1.25 node:22") + " 2>&1 | tail -3"))

    def test_mux_lookalikes_are_refused(self) -> None:
        copy = _DIR / "copy" / "tools"
        copy.mkdir(parents=True, exist_ok=True)
        (copy / "mux.py").write_text("import os\n", encoding="utf-8")
        for cmd in (mux("docker rm -f web"),
                    f"python {MUX} run h --script /tmp/x.sh",
                    mux("docker rm web", script=(copy / "mux.py").as_posix()),           # look-alike copy
                    mux("docker rm web", script=f"{_DIR.as_posix()}/copy/../tools/mux.py"),  # .. component
                    mux("docker rm web", script="tools/mux.py"),                          # relative path
                    f"python '{MUX}' run h -- 'docker rm web'",                           # quoted script word
                    f"python {MUX} run -oProxyCommand=sh -- 'docker rm web'",
                    f"python {MUX} run h -- 'docker rm web' extra",
                    f"X=1 python {MUX} run h -- 'docker rm web'",
                    mux("docker rm web; sh"),
                    f"python {MUX} put h a b"):
            self.assertIsNone(hcg.docker_rm_targets(cmd), cmd)

    def test_tilde_only_unquoted(self) -> None:
        env = mock.patch.dict(os.environ, {"HOME": str(_DIR), "USERPROFILE": str(_DIR)})
        env.start()
        self.addCleanup(env.stop)
        tok = "~/tools/mux.py"
        self.assertTrue(hcg._mux_script_trusted(tok, f"python {tok} run h -- 'ls'"))
        self.assertFalse(hcg._mux_script_trusted(tok, f"python '{tok}' run h -- 'ls'"))
        self.assertFalse(hcg._mux_script_trusted(tok, f'python "{tok}" run h -- \'ls\''))
        self.assertFalse(hcg._mux_script_trusted(tok, f"python ~/other run h -- 'x {tok} y'"))  # elsewhere in text

    def test_untrusted_files(self) -> None:
        copy = _DIR / "copy2"
        copy.mkdir(exist_ok=True)
        (copy / "mux.py").write_text("import os\n", encoding="utf-8")
        cp = (copy / "mux.py").as_posix()
        self.assertFalse(hcg._mux_script_trusted(cp, f"python {cp} run h -- 'ls'"))       # real, not configured
        gone = (_DIR / "gone" / "mux.py").as_posix()
        self.assertIsNone(hcg._real_script(gone))
        hcg.SSH_MUX_SCRIPTS = frozenset({hcg._abs_script(gone)})                           # configured, missing
        self.assertFalse(hcg._mux_script_trusted(gone, f"python {gone} run h -- 'ls'"))
        self.assertFalse(hcg._mux_script_trusted(MUX, f"python {MUX} run h -- 'ls'"))      # not configured now

    def test_mux_is_still_read_for_deletes(self) -> None:
        self.assertEqual(hcg.remote_command(mux("rm -rf /srv/data")), "rm -rf /srv/data")
        self.assertEqual(hcg.remote_command(f"timeout 30 /usr/bin/python3 {MUX} run h1 -- 'rm /x'"), "rm /x")

    def test_mux_parts_edges(self) -> None:
        self.assertEqual(hcg._mux_parts(["timeout", "30", "python", MUX, "run", "h1", "--", "ls"], 2), ("h1", "ls"))
        self.assertIsNone(hcg._mux_parts(["python", MUX, "run", "h1", "--"], 0))       # no remote command
        self.assertEqual(hcg._ssh_host(mux("docker volume rm v1")), "host1")
        self.assertTrue(hcg.mux_plain(f'C:/py/python.exe {MUX} run "host1" -- \'docker rm a\''))   # posix quotes
        self.assertTrue(hcg._mux_script_trusted(MUX, f"python {MUX}"))                 # two words are enough
        self.assertFalse(hcg.mux_plain(f"python {MUX} run h1 -- 'unclosed"))


class BackslashPath(Base):
    """Owner 2026-12-18 («почини хук для путей с обратными слешами»): PowerShell runs `C:\\...\\mux.py` as is."""

    BS = MUX.replace("/", "\\")

    def ps(self, on: bool) -> None:
        patch = mock.patch.object(hcg, "POWERSHELL_TOOL", on, create=True)
        patch.start()
        self.addCleanup(patch.stop)

    def test_powershell_reads_a_backslash_path(self) -> None:
        self.ps(True)
        cmd = mux("sudo docker rm alpha2", script=self.BS)
        self.assertEqual(hcg.docker_rm_targets(cmd), [("container", "alpha2")])
        self.assertTrue(hcg.mux_plain(cmd))
        self.assertEqual(hcg._ssh_host(cmd), "host1")
        self.assertEqual(hcg.remote_command(mux("rm -rf /srv/data", script=self.BS)), "rm -rf /srv/data")

    def test_bash_keeps_backslash_as_escape(self) -> None:
        self.ps(False)
        self.assertIsNone(hcg.docker_rm_targets(mux("sudo docker rm alpha2", script=self.BS)))

    def test_remote_command_keeps_posix_escapes(self) -> None:
        # review of #134: the remote shell resolves `\t` to `t`, so the hook must check /data/x
        self.ps(True)
        self.assertEqual(hcg.remote_command(r"ssh host1 rm /da\ta/x"), "rm /data/x")
        self.assertEqual(hcg.remote_command(mux(r"rm /da\ta/x", script=self.BS)), r"rm /da\ta/x")  # quoted: as sent
        self.assertEqual(hcg.delete_targets(hcg.remote_command(r"ssh host1 rm /da\ta/x")), ["/data/x"])

    def test_powershell_backtick_is_unparsed(self) -> None:
        self.ps(True)
        self.assertEqual(hcg.remote_command('ssh host1 "echo hi`nrm -rf /data/x"'), hcg.UNPARSED)
        self.assertEqual(hcg.remote_command(mux("docker rm a`nrm -rf /x", script=self.BS).replace("'", '"')),
                         hcg.UNPARSED)
        self.assertEqual(hcg.remote_command("ssh host1 'echo `n'"), hcg.UNPARSED)       # any backtick
        bypass = "ssh host1 \"echo \\'`nrm -rf /data/x; echo \\'\""                      # review round 2
        self.assertEqual(hcg.remote_command(bypass), hcg.UNPARSED)
        self.assertEqual(hcg.decide(bypass)[0], False)
        self.ps(False)
        self.assertNotEqual(hcg.remote_command('ssh host1 "echo hi`nx"'), hcg.UNPARSED)  # bash: not this rule

    def test_script_word_only_after_python(self) -> None:
        self.ps(True)
        self.assertEqual(hcg.ps_script_word(r"python C:\a\b.py run x"), "python C:/a/b.py run x")
        self.assertEqual(hcg.ps_script_word(r"ssh C:\a\b run x"), r"ssh C:\a\b run x")
        self.assertEqual(hcg.ps_script_word(r"python C:\a\$b.py run"), r"python C:\a\$b.py run")  # expands
        self.assertEqual(hcg.ps_script_word(r"python 'C:\a\b.py' run"), r"python 'C:\a\b.py' run")
        self.ps(False)
        self.assertEqual(hcg.ps_script_word(r"python C:\a\b.py run x"), r"python C:\a\b.py run x")

    def test_powershell_lookalikes_still_refused(self) -> None:
        self.ps(True)
        copy = _DIR / "copy3" / "tools"
        copy.mkdir(parents=True, exist_ok=True)
        (copy / "mux.py").write_text("import os\n", encoding="utf-8")
        for script in (copy.joinpath("mux.py").as_posix().replace("/", "\\"),          # look-alike copy
                       self.BS.replace("\\tools\\", "\\copy3\\..\\tools\\"),            # .. component
                       f"'{self.BS}'"):                                                  # quoted word
            self.assertIsNone(hcg.docker_rm_targets(mux("sudo docker rm alpha2", script=script)), script)


class EndToEnd(Base):
    """approved_by_owner over a synthetic transcript: her message, my answer before it."""

    def go(self, cmd: str, prompt: str, answer: str = "Смотрю диск.") -> bool:
        path = _DIR / "t.jsonl"
        entries = [
            {"type": "assistant", "isSidechain": False,
             "message": {"role": "assistant", "content": [{"type": "text", "text": answer}]}},
            {"type": "user", "origin": {"kind": "human"}, "isSidechain": False,
             "message": {"role": "user", "content": prompt}},
        ]
        path.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in entries) + "\n", encoding="utf-8")
        return hcg.approved_by_owner(cmd, {"tool_name": "Bash", "transcript_path": str(path), "session_id": "t",
                                           "tool_input": {"command": cmd}})[0]

    def test_named_containers_through_mux(self) -> None:
        cmd = mux(f"sudo docker rm {CONTAINERS}")
        self.assertTrue(self.go(cmd, f"удали контейнеры {CONTAINERS}"))
        self.assertTrue(self.go(cmd, "да", BLOCK))

    def test_images_through_mux(self) -> None:
        self.assertTrue(self.go(mux("sudo docker rmi golang:1.25 node:22"), "почисти старые образы docker"))

    def test_refusals(self) -> None:
        cmd = mux(f"sudo docker rm {CONTAINERS}")
        self.assertFalse(self.go(cmd, "удали контейнеры alpha и beta"))              # not named exactly
        self.assertFalse(self.go(cmd, "да", "Удалю контейнеры alpha и beta, подтверди"))  # no block
        self.assertFalse(self.go(mux(f"sudo docker rm -f {CONTAINERS}"), f"удали контейнеры {CONTAINERS}"))
        self.assertFalse(self.go(f"python '{MUX}' run host1 -- 'sudo docker rm {CONTAINERS}'",
                                 f"удали контейнеры {CONTAINERS}"))                   # quoted script word
        self.assertFalse(self.go(mux("sudo docker rmi golang:1.25"), "поправь хук"))   # no image request
        one = mux("sudo docker rm alpha2")
        self.assertFalse(self.go(one, "удали остановленные контейнеры\n<pasted_content id=1>\nalpha2 Exited\n"
                                      "</pasted_content>"))                            # name only in a paste
        self.assertFalse(self.go(one, "удали остановленные контейнеры\n<pasted_content id=1>\nalpha2 Exited"))
        self.assertFalse(self.go(one, "удали остановленные контейнеры\n```\nalpha2 Exited\n```"))  # fenced
        self.assertTrue(self.go(one, "удали контейнер `alpha2`"))                     # inline code is her naming

    def test_powershell_backslash_path_end_to_end(self) -> None:
        patch = mock.patch.object(hcg, "POWERSHELL_TOOL", True, create=True)
        patch.start()
        self.addCleanup(patch.stop)
        cmd = mux(f"sudo docker rm {CONTAINERS}", script=MUX.replace("/", "\\"))
        self.assertTrue(self.go(cmd, f"удали контейнеры {CONTAINERS}"))
        self.assertFalse(self.go(cmd, "удали контейнеры alpha и beta"))

    def test_her_sent_delete_block_names_objects(self) -> None:
        # owner 2026-12-18: she sent my «удали» block; the app delivered it as a paste and it was refused
        block = "<pasted_content id=7>\nудали\nalpha2\napp-llm-beta35\ngolang:1.25\n</pasted_content id=7>"
        self.assertTrue(self.go(mux("sudo docker rm alpha2 app-llm-beta35"), block))
        self.assertTrue(self.go(mux("sudo docker rmi golang:1.25"), block))
        self.assertFalse(self.go(mux("sudo docker rm alpha2 gamma"), block))           # gamma not in the block
        listing = "удали остановленные\n<pasted_content id=8>\nalpha2 Exited\nудали\n</pasted_content>"
        self.assertFalse(self.go(mux("sudo docker rm alpha2"), listing))              # «удали» not first line
        # the app's closing tag carries the id; prose after it stays hers, a listing paste after it is still cut
        two = (block + "\nи ещё\n<pasted_content id=\"9\">\nNAMES\ngamma\n</pasted_content id=\"9\">")
        self.assertFalse(self.go(mux("sudo docker rm alpha2 gamma"), two))


if __name__ == "__main__":
    unittest.main()

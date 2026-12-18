"""Owner 2026-12-18 («поправь хук, разреши docker rm и rmi»): docker removals sent through our ssh multiplexer
(`python <mux> run <alias> -- '<cmd>'`) count as plain ssh, and her own words about containers name a
container by a part of its name (alpha -> alpha2). Names here are generic."""
from __future__ import annotations

import importlib.util
import os
import unittest
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "hcg", Path(os.environ.get("HCG_UNDER_TEST") or Path(__file__).resolve().parents[1] / "human-confirmation-guard.py"))
hcg = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(hcg)

MUX = "/opt/tools/mux.py"
CONTAINERS = "alpha2 app-llm-beta35 app-llm-beta35-v3 app-llm-beta35-v4 app-llm-beta35-8063"
ASK = "удали остановленные контейнеры alpha и beta"


def mux(cmd: str, alias: str = "host1") -> str:
    return f"python {MUX} run {alias} -- '{cmd}'"


class Base(unittest.TestCase):
    def setUp(self) -> None:
        saved = getattr(hcg, "SSH_MUX_SCRIPTS", None)
        self.addCleanup(setattr, hcg, "SSH_MUX_SCRIPTS", saved)
        hcg.SSH_MUX_SCRIPTS = frozenset({hcg._abs_script(MUX)})
        hcg.APPROVAL_LOG = Path(__file__).with_name("_docker_mux_audit.jsonl")
        self.addCleanup(hcg.APPROVAL_LOG.unlink, missing_ok=True)

    def docker_go(self, cmd: str, prompt: str, answer: str = "") -> bool:
        targets = hcg.docker_rm_targets(cmd)
        return targets is not None and hcg._docker_rm_approval(targets, cmd, prompt, answer, {})[0]


class MuxShape(Base):
    def test_mux_docker_rm_is_read_like_ssh(self) -> None:
        self.assertEqual(hcg.docker_rm_targets(mux(f"sudo docker rm {CONTAINERS}")),
                         [("container", n) for n in CONTAINERS.split()])
        self.assertTrue(hcg.image_rm_only(mux("sudo docker rmi golang:1.25 node:22") + " 2>&1 | tail -3"))

    def test_mux_lookalikes_are_refused(self) -> None:
        for cmd in (f"python {MUX} run h -- 'docker rm -f web'",
                    f"python {MUX} run h --script /tmp/x.sh",
                    f"python /tmp/evil/mux.py.bak run h -- 'docker rm web'",
                    f"python /tmp/x{MUX} run h -- 'docker rm web'",          # look-alike copy, same suffix
                    "python mux.py run h -- 'docker rm web'",                  # relative path
                    f"python {MUX} run -oProxyCommand=sh -- 'docker rm web'",
                    f"python {MUX} run h -- 'docker rm web' extra",
                    f"X=1 python {MUX} run h -- 'docker rm web'",
                    f"python {MUX} run h -- 'docker rm web; sh'",
                    f"python {MUX} put h a b"):
            self.assertIsNone(hcg.docker_rm_targets(cmd), cmd)

    def test_mux_is_still_read_for_deletes(self) -> None:
        self.assertEqual(hcg.remote_command(mux("rm -rf /srv/data")), "rm -rf /srv/data")
        self.assertEqual(hcg.remote_command(f"timeout 30 /usr/bin/python3 {MUX} run h1 -- 'rm /x'"), "rm /x")

    def test_mux_parts_edges(self) -> None:
        self.assertEqual(hcg._mux_parts(["timeout", "30", "python", MUX, "run", "h1", "--", "ls"], 2), ("h1", "ls"))
        self.assertIsNone(hcg._mux_parts(["python", MUX, "run", "h1", "--"], 0))       # no remote command
        self.assertEqual(hcg._ssh_host(mux("docker volume rm v1")), "host1")
        self.assertTrue(hcg.mux_plain(f'C:/py/python.exe {MUX} run "host1" -- \'docker rm a\''))
        self.assertFalse(hcg.mux_plain(f"python {MUX} run h1 -- 'unclosed"))


class ContainerStem(Base):
    def test_her_words_name_containers_by_part(self) -> None:
        self.assertTrue(self.docker_go(mux(f"sudo docker rm {CONTAINERS}"), ASK))

    def test_stem_refusals(self) -> None:
        cmd = mux(f"sudo docker rm {CONTAINERS}")
        self.assertFalse(self.docker_go(cmd, "удали alpha и beta"))                     # no container word
        self.assertFalse(self.docker_go(cmd, "удали остановленные контейнеры alpha"))     # beta not named
        self.assertFalse(self.docker_go(cmd, "не удаляй контейнеры alpha и beta"))
        self.assertFalse(self.docker_go(cmd, "да", "Удалю контейнеры alpha и beta, подтверди"))  # bare yes, no block
        self.assertFalse(self.docker_go(mux("sudo docker rm llm-a"), "удали контейнеры llm"))    # under 4 letters
        self.assertFalse(self.docker_go(mux("sudo docker volume rm beta35-cache"), ASK))        # volumes stay exact
        self.assertFalse(self.docker_go(mux("sudo docker rm betax"), ASK))                      # not a whole part


if __name__ == "__main__":
    unittest.main()

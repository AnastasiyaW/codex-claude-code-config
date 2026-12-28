"""Owner 2026-12-06: asking to clean unnamed images approves a dangling-only `docker image prune -f`."""
from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "hcg", Path(__file__).resolve().parents[1] / "human-confirmation-guard.py")
hcg = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(hcg)

PRUNE = "docker image prune -f"


class ImagePruneShape(unittest.TestCase):
    def test_dangling_prune_shapes(self) -> None:
        for cmd in (PRUNE, "docker image prune --force", "sudo docker image prune -f",
                    f"tailscale ssh ws@vm1 '{PRUNE}'", f"ssh host1 '{PRUNE}; docker system df; df -h /'",
                    f"ssh host1 '{PRUNE} 2>&1 | tail -3'"):
            self.assertTrue(hcg.image_prune_only(cmd), cmd)

    def test_other_prunes_are_refused(self) -> None:
        for cmd in ("docker image prune", "docker image prune -af", "docker image prune -a -f",
                    "docker image prune -f -a", "docker image prune --all --force",
                    "docker image prune -f --filter until=24h", "docker image prune -f --filter label=x",
                    "docker system prune -f", "docker system prune -af", "docker volume prune -f",
                    "docker container prune -f", "docker builder prune -af",
                    f"{PRUNE}; docker volume prune -f", f"{PRUNE} && rm -rf /srv/data", f"{PRUNE} | sh",
                    f"ssh host1 '{PRUNE}; docker rm db'", f"ssh -o ProxyCommand=sh h1 '{PRUNE}'",
                    f"ssh -F /tmp/cfg h1 '{PRUNE}'", f"ssh -J jump h1 '{PRUNE}'"):
            self.assertFalse(hcg.image_prune_only(cmd), cmd)


class ImagePruneApproval(unittest.TestCase):
    def go(self, prompt: str) -> bool:
        hcg.APPROVAL_LOG = Path(__file__).with_name("_image_prune_audit.jsonl")
        try:
            return hcg._image_prune_approval(PRUNE, prompt, "", {})[0]
        finally:
            hcg.APPROVAL_LOG.unlink(missing_ok=True)

    def test_request_naming_unnamed_images_approves(self) -> None:
        self.assertTrue(self.go("да, почисти безымянные образы"))
        self.assertTrue(self.go("удали висящие образы на машинках"))
        self.assertTrue(self.go("clean dangling images"))

    def test_other_requests_are_refused(self) -> None:
        for prompt in ("да", "да, поправь хук", "почисти старые образы", "почисти безымянные тома",
                       "не удаляй безымянные образы", "почистить безымянные образы?",
                       "безымянные образы пока не трогай"):
            self.assertFalse(self.go(prompt), prompt)

    def test_owner_route_reaches_prune(self) -> None:
        hcg.APPROVAL_LOG = Path(__file__).with_name("_image_prune_audit.jsonl")
        try:
            ok, _ = hcg._approved_by_owner(f"tailscale ssh ws@vm1 '{PRUNE}'", {}, "почисти безымянные образы",
                                           "", "почисти безымянные образы")
            self.assertTrue(ok)
            ok, _ = hcg._approved_by_owner("tailscale ssh ws@vm1 'docker image prune -af'", {},
                                           "почисти безымянные образы", "", "почисти безымянные образы")
            self.assertFalse(ok)
        finally:
            hcg.APPROVAL_LOG.unlink(missing_ok=True)


class FullImageIdRemoval(unittest.TestCase):
    def test_full_sha256_id_counts_as_exact_reference(self) -> None:
        full = "sha256:" + "0" * 64
        self.assertTrue(hcg.image_rm_only(f"tailscale ssh ws@vm1 'docker rmi {full}'"))
        self.assertFalse(hcg.image_rm_only("docker rmi 3c78e161c588"))
        self.assertFalse(hcg.image_rm_only("docker rmi sha256:3c78e161c588"))
        self.assertFalse(hcg.image_rm_only("docker rmi sha256:" + "0" * 65))
        self.assertTrue(hcg.image_rm_only("docker rmi app-staging:v1 sha256:" + "a" * 64))


if __name__ == "__main__":
    unittest.main()

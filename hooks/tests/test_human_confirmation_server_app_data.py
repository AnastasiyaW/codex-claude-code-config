"""Owner 2026-12-05: her «удали /var/lib/ci-runner/vmstore/vm-01/golden/warm-old» on a server
was refused as a protected location. Inside ssh, a path at least two levels below an application's folder in
/var/lib now goes when she names its full path herself. /var/lib itself, an application's folder and its direct
children, OS/package/container/database/VM-disk folders, unnamed paths, a bare yes and a local command stay refused.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_HOOKS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_HOOKS))
_SPEC = importlib.util.spec_from_file_location("hcg", _HOOKS / "human-confirmation-guard.py")
hcg = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(hcg)

RM = "r" + "m -rf"
WARM = "/var/lib/ci-runner/vmstore/vm-01/golden/warm-old"


class ServerAppData(unittest.TestCase):
    def setUp(self) -> None:
        self.work = Path(tempfile.mkdtemp(prefix="hcg-server-app-data-"))
        hcg.APPROVAL_LOG = self.work / "audit.jsonl"
        self.saved = hcg.SERVER_APP_DATA_DIRS
        hcg.SERVER_APP_DATA_DIRS = frozenset({"ci-runner", "myapp"})

    def tearDown(self) -> None:
        hcg.SERVER_APP_DATA_DIRS = self.saved
        shutil.rmtree(self.work, ignore_errors=True)

    def test_unlisted_app_and_double_slash_refused(self) -> None:
        # review 2026-12-06: databases and VM disks under names a denylist would miss
        for p in ("/var/lib/mongo/x/y", "/var/lib/postgres/data/base", "/var/lib/vz/images/100",
                  "/var/lib/ceph/osd/ceph-0", "/var/lib/barman/pg/base", "/var/lib/rancher/k3s/server"):
            self.assertFalse(self.ok(f"ssh h '{RM} {p}'", f"удали {p}"), p)
        for p in ("/var//lib/docker/a/b", "/var//lib/postgresql/16/main"):
            self.assertFalse(self.ok(f"ssh h '{RM} {p}'", f"удали {p}"), p)
        hcg.SERVER_APP_DATA_DIRS = frozenset()
        self.assertFalse(self.ok(f"ssh h '{RM} {WARM}'", f"удали {WARM}"))                         # no config

    def test_drive_double_slash_still_protected(self) -> None:
        # re-review 2026-12-06: repeated slashes after a drive letter slipped past PROTECTED
        for p in ("C://Windows//System32/drivers/x", "/c//Windows/System32/x", "C:///Windows/System32"):
            self.assertIsNotNone(hcg.target_hard_limit(p, True), p)

    def event(self, prompt: str, answer: str = "") -> dict:
        rows = []
        if answer:
            rows.append({"type": "assistant", "message": {"content": [{"type": "text", "text": answer}]}})
        rows.append({"type": "user", "origin": {"kind": "human"}, "message": {"content": prompt}})
        path = self.work / f"t{len(list(self.work.iterdir()))}.jsonl"
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
        return {"transcript_path": str(path), "tool_name": "Bash", "session_id": "test"}

    def ok(self, cmd: str, prompt: str, answer: str = "") -> bool:
        return hcg.approved_by_owner(cmd, self.event(prompt, answer))[0]

    def test_named_app_data_goes(self) -> None:
        self.assertTrue(self.ok(f"ssh srv1 '{RM} {WARM}'", f"удали {WARM}"))
        self.assertTrue(self.ok(f"ssh h 'sudo -n {RM} /var/lib/myapp/cache/old'", "удали /var/lib/myapp/cache/old"))

    def test_refused(self) -> None:
        self.assertFalse(self.ok(f"ssh h '{RM} /var/lib/ci-runner/vmstore/other'", f"удали {WARM}"))   # not named
        self.assertFalse(self.ok(f"ssh h '{RM} /var/lib/ci-runner/vmstore'", "удали /var/lib/ci-runner/vmstore"))
        self.assertFalse(self.ok(f"ssh h '{RM} /var/lib/ci-runner'", "удали /var/lib/ci-runner"))
        self.assertFalse(self.ok(f"ssh h '{RM} /var/lib'", "удали /var/lib"))
        for p in ("/var/lib/dpkg/info/x", "/var/lib/docker/volumes/v/_data", "/var/lib/postgresql/16/main",
                  "/var/lib/libvirt/images/vm.qcow2", "/var/lib/tailscale/x/y", "/var/lib/systemd/x/y"):
            self.assertFalse(self.ok(f"ssh h '{RM} {p}'", f"удали {p}"), p)
        self.assertFalse(self.ok(f"ssh h '{RM} /var/lib/app/x/.ssh'", "удали /var/lib/app/x/.ssh"))
        self.assertFalse(self.ok(f"{RM} {WARM}", f"удали {WARM}"))                                # local, not ssh
        self.assertFalse(self.ok(f"ssh h '{RM} {WARM}'", "да", f"Удалю {WARM}, ответь «да»"))      # bare yes
        self.assertFalse(self.ok(f"ssh h '{RM} {WARM}'", f"не удаляй {WARM}"))                    # negation


if __name__ == "__main__":
    unittest.main()

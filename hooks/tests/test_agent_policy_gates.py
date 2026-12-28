"""agent_policy_gates, driven as the harness drives it: JSON on stdin, verdict on stdout."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "agent_policy_gates.py"
POLICY = {
    "human_owned": ["AGENTS.md", "docs/INCIDENTS.md", ".github/agent-policy.json"],
    "pr_max_added_lines": 20,
    "pr_size_ignore": ["*.svg"],
    "pr_required_sections": ["## Зачем", "## Кто за что отвечает", "## Проверка"],
    "widget_test_paths": ["tools/widget-common"],
}
GOOD_BODY = "## Зачем\nx\n## Кто за что отвечает\nx\n## Проверка\nx\n"


FAKE_GH = """import json, os, subprocess, sys
args = sys.argv[1:]
if args[:2] == ["pr", "list"]:
    print(os.environ.get("FAKE_GH_LIST", "[]"))
elif args[:1] == ["api"] and "/contents/" in args[1] and os.environ.get("FAKE_GH_CONTENTS_ERROR"):
    sys.stderr.write(os.environ["FAKE_GH_CONTENTS_ERROR"])
    sys.exit(1)
elif args[:1] == ["api"] and "/contents/" in args[1]:
    slug = args[1].split("repos/", 1)[1].split("/contents/", 1)[0]
    if slug in os.environ.get("FAKE_GH_POLICY_REPOS", "owner/repo").split(","):
        print("abc")
    else:
        sys.stderr.write("gh: Not Found (HTTP 404)\\n")
        sys.exit(1)
elif args[:1] == ["api"] and "/git/ref/heads/" not in args[1]:
    out = subprocess.run(["git", "--git-dir", os.environ["FAKE_GH_BARE"], "symbolic-ref", "--short", "HEAD"],
                         capture_output=True, text=True)
    print(os.environ.get("FAKE_GH_DEFAULT") or out.stdout.strip())
elif args[:1] == ["api"]:
    branch = args[1].split("/git/ref/heads/", 1)[1]
    forged = json.loads(os.environ.get("FAKE_GH_REFS", "{}"))
    if branch in forged:
        print(forged[branch])
    else:
        out = subprocess.run(["git", "--git-dir", os.environ["FAKE_GH_BARE"], "rev-parse", "--verify", "-q",
                              "refs/heads/" + branch], capture_output=True, text=True)
        if out.returncode:
            sys.exit(1)
        print(out.stdout.strip())
else:
    sys.exit(2)
"""
GITHUB = "https://github.com/owner/repo.git"


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True,
                   stdin=subprocess.DEVNULL)  # the harness's stdin may not be inheritable


class Gates(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="policy-gates-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"
        self.home = Path(tmp.name) / "home"
        (self.root / ".github").mkdir(parents=True)
        (self.root / "docs").mkdir()
        (self.root / "tools" / "widget-common").mkdir(parents=True)
        (self.root / ".github" / "agent-policy.json").write_text(json.dumps(POLICY), encoding="utf-8")
        (self.root / "AGENTS.md").write_text("# agents\n", encoding="utf-8")
        (self.root / "README.md").write_text("# readme\n", encoding="utf-8")
        (self.root / ".github" / "pull_request_template.md").write_text(
            "## Зачем\n\n<!-- why -->\n\n## Кто за что отвечает\n\n| Сущность | Отвечает за |\n"
            "|---|---|\n|  |  |\n\n## Проверка\n\n<!-- what ran -->\n", encoding="utf-8")
        git(self.root, "init", "-q", "-b", "master")
        git(self.root, "config", "user.email", "t@example.invalid")
        git(self.root, "config", "user.name", "t")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "base")
        no_hooks = self.root.parent / "no-hooks"  # the machine's global git hooks are not under test
        no_hooks.mkdir()
        git(self.root, "config", "core.hooksPath", str(no_hooks))
        self.origin = self.root.parent / "owner" / "repo.git"
        self.origin.mkdir(parents=True)
        git(self.origin, "init", "-q", "--bare")
        # origin is configured as GitHub; git is pointed at the local bare repo underneath.
        git(self.root, "remote", "add", "origin", GITHUB)
        git(self.root, "config", f"url.{self.origin.as_posix()}.insteadOf", GITHUB)
        git(self.root, "push", "-q", "origin", "master")
        git(self.root, "fetch", "-q", "origin")
        git(self.root, "checkout", "-qb", "feature")
        bin_dir = self.root.parent / "bin"
        bin_dir.mkdir()
        (bin_dir / "fake_gh.py").write_text(FAKE_GH, encoding="utf-8")
        (bin_dir / "gh.cmd").write_text(f'@"{sys.executable}" "%~dp0fake_gh.py" %*\n', encoding="utf-8")
        self.extra_env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                          "FAKE_GH_BARE": str(self.origin)}

    def hook(self, event: dict) -> str:
        """The verdict: "block: <reason>" or "allow"."""
        env = {**os.environ, "USERPROFILE": str(self.home), "HOME": str(self.home),
               **getattr(self, "extra_env", {})}
        event = {"session_id": "s1", "cwd": str(self.root), **event}
        out = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(event), env=env,
                             capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        if not out.stdout.strip():
            return "allow"
        verdict = json.loads(out.stdout)
        return f"{verdict['decision']}: {verdict['reason']}"

    def prompt(self, text: str) -> None:
        self.assertEqual(self.hook({"hook_event_name": "UserPromptSubmit", "prompt": text}), "allow")

    def write(self, rel: str) -> str:
        return self.hook({"hook_event_name": "PreToolUse", "tool_name": "Edit",
                          "tool_input": {"file_path": str(self.root / rel)}})

    def bash(self, command: str) -> str:
        return self.hook({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                          "tool_input": {"command": command}})


class HumanOwnedTest(Gates):
    def test_an_agent_edit_of_a_human_owned_doc_is_refused(self) -> None:
        self.prompt("почини тесты")
        self.assertTrue(self.write("AGENTS.md").startswith("block:"))

    def test_other_files_stay_open(self) -> None:
        self.prompt("почини тесты")
        self.assertEqual(self.write("README.md"), "allow")

    def test_the_owner_naming_the_file_unlocks_it_for_that_turn(self) -> None:
        self.prompt("допиши в AGENTS.md раздел про тесты")
        self.assertEqual(self.write("AGENTS.md"), "allow")
        self.assertTrue(self.write("docs/INCIDENTS.md").startswith("block:"), "only the named file")
        self.prompt("спасибо, дальше сама")
        self.assertTrue(self.write("AGENTS.md").startswith("block:"), "the next prompt resets it")

    def test_a_file_named_only_in_pasted_text_stays_locked(self) -> None:
        self.prompt('внедри это <pasted_content id="1">Только люди редактируют AGENTS.md'
                    '</pasted_content id="1">')
        self.assertTrue(self.write("AGENTS.md").startswith("block:"))

    def test_a_shell_write_to_a_human_owned_doc_is_refused_and_a_read_is_not(self) -> None:
        self.prompt("почини тесты")
        self.assertTrue(self.bash("echo x >> AGENTS.md").startswith("block:"))
        self.assertTrue(self.bash("sed -i 's/a/b/' docs/INCIDENTS.md").startswith("block:"))
        self.assertEqual(self.bash("cat AGENTS.md"), "allow")

    def test_a_codex_apply_patch_to_a_human_owned_doc_is_refused(self) -> None:
        # Codex names the files only in the patch headers, relative to its cwd.
        def body_for(*files: str) -> str:
            return "*** Begin Patch\n" + "".join(
                f"*** Update File: {f}\n@@\n-x\n+y\n" for f in files) + "*** End Patch\n"

        def patch(*files: str) -> str:
            return self.hook({"hook_event_name": "PreToolUse", "tool_name": "apply_patch",
                              "tool_input": {"command": body_for(*files)}})
        self.prompt("почини тесты")
        self.assertEqual(patch("README.md"), "allow")
        self.assertTrue(patch("README.md", "docs/INCIDENTS.md").startswith("block:"))
        rename = ("*** Begin Patch\r\n*** Update File: README.md\r\n*** Move to: docs/INCIDENTS.md\r\n"
                  "@@\r\n-x\r\n+y\r\n*** End Patch\r\n")
        self.assertTrue(self.hook({"hook_event_name": "PreToolUse", "tool_name": "apply_patch",
                                   "tool_input": {"command": rename}}).startswith("block:"),
                        "renaming a file onto a protected path overwrites it")
        as_string = json.dumps({"command": body_for("docs/INCIDENTS.md")})
        self.assertTrue(self.hook({"hook_event_name": "PreToolUse", "tool_name": "apply_patch",
                                   "tool_input": as_string}).startswith("block:"),
                        "tool_input sent as a JSON string")
        forged = self.home / ".claude" / "state" / "human-owned-unlocks" / "s1.json"
        move_in = f"*** Begin Patch\n*** Update File: README.md\n*** Move to: {forged}\n*** End Patch\n"
        self.assertTrue(self.hook({"hook_event_name": "PreToolUse", "tool_name": "apply_patch",
                                   "tool_input": {"command": move_in}}).startswith("block:"),
                        "a rename cannot forge an unlock record")
        self.prompt("допиши в docs/INCIDENTS.md разбор")
        self.assertEqual(patch("docs/INCIDENTS.md"), "allow")

    def test_the_unlock_records_cannot_be_forged_by_the_agent(self) -> None:
        forged = self.home / ".claude" / "state" / "human-owned-unlocks" / "s1.json"
        self.assertTrue(self.hook({"hook_event_name": "PreToolUse", "tool_name": "Write",
                                   "tool_input": {"file_path": str(forged)}}).startswith("block:"))

    def test_a_repo_without_a_policy_is_left_alone(self) -> None:
        (self.root / ".github" / "agent-policy.json").unlink()
        self.assertEqual(self.write("AGENTS.md"), "allow")


class PrCreateTest(Gates):
    def commit_lines(self, n: int, push: bool = True) -> None:
        (self.root / "code.py").write_text("x = 1\n" * n, encoding="utf-8")
        git(self.root, "add", "code.py")
        git(self.root, "commit", "-qm", "change")
        if push:
            git(self.root, "push", "-qf", "origin", "HEAD")

    def body_file(self, text: str) -> Path:
        path = self.root.parent / "body.md"
        path.write_text(text, encoding="utf-8")
        return path

    def test_a_small_pr_with_the_template_passes(self) -> None:
        self.commit_lines(5)
        self.assertEqual(self.bash(f'gh pr create --title t --body-file "{self.body_file(GOOD_BODY)}"'),
                         "allow")

    def test_an_unquoted_windows_body_file_path_is_read(self) -> None:
        self.commit_lines(5)
        path = str(self.body_file(GOOD_BODY)).replace("/", "\\")
        self.assertEqual(self.bash(f"gh pr create --title t --body-file {path}"), "allow")

    def test_a_pr_over_the_cap_is_refused(self) -> None:
        self.commit_lines(30)
        verdict = self.bash(f'gh pr create --title t --body-file "{self.body_file(GOOD_BODY)}"')
        self.assertIn("adds 30 lines, the cap is 20", verdict)

    def create(self, extra: str = "", publish: bool = True) -> str:
        if publish:  # the PR opens the branch as GitHub holds it
            git(self.root, "push", "-qf", "origin", "HEAD")
        return self.bash(f'gh pr create --title t --body-file "{self.body_file(GOOD_BODY)}" {extra}')

    def test_a_diff_attribute_does_not_hide_lines(self) -> None:
        (self.root / ".gitattributes").write_text("*.py -diff\n", encoding="utf-8")
        git(self.root, "add", ".gitattributes")
        self.commit_lines(30)
        self.assertIn("adds 31 lines, the cap is 20", self.create())

    def test_a_replace_ref_does_not_hide_lines(self) -> None:
        self.commit_lines(30)
        real = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL).stdout.strip()
        git(self.root, "checkout", "-qb", "fake", "origin/master")
        self.commit_lines(1)
        git(self.root, "replace", real, "fake")
        git(self.root, "checkout", "-q", "feature")
        self.assertIn("adds 30 lines, the cap is 20", self.create())

    def test_a_name_is_counted_as_written(self) -> None:
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.root, input="y = 2\n" * 30,
                              capture_output=True, text=True).stdout.strip()
        git(self.root, "-c", "core.protectNTFS=false", "update-index", "--add", "--cacheinfo",
            f"100644,{blob},payload.svg}}")  # the old parser stripped "}" and read *.svg
        git(self.root, "commit", "-qm", "arrow")
        self.assertIn("adds 30 lines, the cap is 20", self.create())

    def test_a_big_file_threshold_does_not_hide_lines(self) -> None:
        git(self.root, "config", "core.bigFileThreshold", "100")
        self.commit_lines(30)
        self.assertIn("adds 30 lines, the cap is 20", self.create())

    def test_an_inherited_git_dir_does_not_redirect_the_count(self) -> None:
        self.commit_lines(5)
        other = self.root.parent / "other"
        git(self.root.parent, "clone", "-q", str(self.root), str(other))
        self.commit_lines(30)
        self.extra_env["GIT_DIR"] = str(other / ".git")
        # gh would inherit GIT_DIR and read the other clone: refused, never measured there (review 19).
        self.assertTrue(self.create().startswith("block:"))

    def test_a_repeated_head_takes_the_last_value(self) -> None:
        self.commit_lines(5)
        self.assertIn("--head big is not the checked-out branch", self.create("--head feature --head big"))

    def test_a_branch_switch_before_create_is_refused(self) -> None:
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        verdict = self.bash(f'git switch big && gh pr create --title t --body-file "{path}"')
        self.assertIn("as its own command", verdict)

    def test_a_second_create_in_one_command_is_refused(self) -> None:
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        verdict = self.bash(f'gh pr create --title t --body-file "{path}" ; gh pr new --head big')
        self.assertIn("as its own command", verdict)

    def test_a_leading_cd_is_allowed(self) -> None:
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        self.assertEqual(self.bash(f'cd "{self.root}" && gh pr create --title t --body-file "{path}"'), "allow")

    def test_the_new_alias_and_exe_are_gated(self) -> None:
        self.commit_lines(30)
        path = self.body_file(GOOD_BODY)
        for gh in ("gh pr new", "gh.exe pr create"):
            self.assertIn("adds 30 lines, the cap is 20", self.bash(f'{gh} --title t --body-file "{path}"'))

    def test_a_utf16_file_is_counted_by_its_lines(self) -> None:
        (self.root / "run.ps1").write_bytes(("Write-Host 1\n" * 30).encode("utf-16"))
        git(self.root, "add", "run.ps1")
        git(self.root, "commit", "-qm", "ps1")
        self.assertIn("adds 31 lines, the cap is 20", self.create())

    def test_a_real_binary_still_counts_zero(self) -> None:
        self.commit_lines(5)
        (self.root / "img.bin").write_bytes(bytes(range(256)) * 8)
        git(self.root, "add", "-f", "img.bin")
        git(self.root, "commit", "-qm", "bin")
        self.assertEqual(self.create(), "allow")

    def test_repo_flags_before_the_subcommand_are_gated(self) -> None:
        self.commit_lines(30)
        path = self.body_file(GOOD_BODY)
        for gh in ("gh pr -R owner/repo create", "gh pr --repo=owner/repo new"):
            self.assertIn("adds 30 lines, the cap is 20", self.bash(f'{gh} --title t --body-file "{path}"'))

    def test_a_body_file_that_is_not_utf8_still_gets_the_size_check(self) -> None:
        self.commit_lines(30)
        path = self.root.parent / "bad.md"
        path.write_bytes(GOOD_BODY.encode("utf-8") + b"\xe9\n")
        self.assertIn("adds 30 lines, the cap is 20", self.bash(f'gh pr create --title t --body-file "{path}"'))

    def test_a_forged_local_base_leaves_the_size_unmeasured(self) -> None:
        self.commit_lines(30)
        git(self.root, "update-ref", "refs/remotes/origin/master", "HEAD")
        self.assertIn("could not be measured", self.create())

    def test_a_second_remote_without_repo_flag_is_unmeasured(self) -> None:
        self.commit_lines(5)
        git(self.root, "remote", "add", "upstream", self.origin.as_posix())
        self.assertIn("could not be measured", self.create())
        self.assertEqual(self.create("-R owner/repo"), "allow")

    def test_a_disguised_create_is_refused(self) -> None:
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        for gh in ('gh pr "create"', 'gh "pr" create', "gh pr cr''eate", "gh pr c\\reate",
                   "$(command -v gh) pr create", "$G pr create"):
            self.assertIn("plain", self.bash(f'{gh} --title t --body-file "{path}"'), gh)
        mixed = f'gh pr create --title t --body-file "{path}" && gh pr "create" -R other/repo --title t --body-file "{path}"'
        self.assertIn("plain", self.bash(mixed))

    def test_shell_expansions_around_the_subcommand_are_refused(self) -> None:
        # Review 8: each of these runs `gh pr create` in bash.
        self.commit_lines(30)
        for cmd in ("gh pr cre$()ate", "gh pr cre$@ate", "gh pr $'create'", "gh pr $'\\x63reate'",
                    "gh pr $(echo create)", "gh pr {create,}", "gh pr cre${X:-}ate",
                    'f(){ gh "$@"; }; f pr create', "echo create | xargs -I{} gh pr {}",
                    "gh alias set pc 'pr create'", "gh pc"):
            self.assertIn("plain", self.bash(f"{cmd} --title t --body x"), cmd)

    def test_a_title_mentioning_gh_pr_create_counts_as_a_second_call(self) -> None:
        # Accepted cost of review 9: any `gh` token counts, so the text "gh pr create" inside an
        # argument reads as a second call. Rephrasing the title is cheap; a missed wrapper is not.
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        self.assertIn("own command", self.bash(f'gh pr create --title "fix: gh pr create gate" --body-file "{path}"'))
        self.assertEqual(self.bash(f'gh pr create --title "fix: pr gate" --body-file "{path}"'), "allow")

    def test_wrappers_around_gh_are_seen(self) -> None:
        # Review 9: each of these runs `gh pr create` and passed v9 unseen.
        self.commit_lines(30)
        for cmd in ("timeout 120 gh pr create", "nice -n 5 gh pr create", "stdbuf -oL gh pr create",
                    "bash -c 'gh pr create", 'powershell -Command "gh pr create', "cmd /c gh pr create",
                    '& "C:\\Program Files\\GitHub CLI\\gh.exe" pr create',
                    "bash -c 'gh pr cre\"\"ate"):
            self.assertTrue(self.bash(f"{cmd} --title t --body x").startswith("block:"), cmd)
        self.assertTrue(self.bash("Start-Process gh -ArgumentList 'pr','create'").startswith("block:"))

    def test_a_local_branch_behind_github_is_unmeasured(self) -> None:
        # Review 10: 30 lines on GitHub, the local branch reset to 5 unpushed lines.
        self.commit_lines(30)
        git(self.root, "reset", "-q", "--hard", "HEAD~1")
        self.commit_lines(5, push=False)
        self.assertIn("could not be measured", self.create(publish=False))

    def test_review_11_argument_forms_are_refused(self) -> None:
        # Each of these makes gh open another head, base or repo than the one measured.
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        for extra in ("-dHbig", "-dH big", "-dBbig", "-dRother/repo", "-Hbig", "--he\\ad big",
                      "--title a\\;b --head big", "$(echo --head) big", "{--head,big}", "--head big*",
                      "@splat", "positional", "--hed big", "--head-ref big",
                      '"$(echo --head)" big', '--title "a$HOME"'):
            verdict = self.bash(f'gh pr create --title t --body-file "{path}" {extra}')
            self.assertIn("plain literal words", verdict, extra)

    def test_review_12_shell_divergent_forms_are_refused(self) -> None:
        # Each passes `--head big` to gh in bash or PowerShell while reading as one word here.
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        for extra in ("--title C:\\; --head big", "--title C:\\& --head big",
                      "--title C:\\| --head big", "--title C:\\\n --head big",
                      "--title \u201c'\u201d --head big --title \u201c'\u201d",
                      "--title \u2018x\u2019 --head big",
                      "--title \"a\u201d --head big \u201cb\"", "--title 'a\u2019 --head big \u2018b'",
                      "--title x\u00a0--head\u00a0big", "--title x\u2003--head\u2003big",
                      "--title 'x'--head=big", '--title "x"--head=big', "--title x'y'",
                      "--label a,--head,big", "--title %HEAD%", "--title a^b"):
            verdict = self.bash(f'gh pr create --title t --body-file "{path}" {extra}')
            self.assertIn("plain literal words", verdict, repr(extra))

    def test_review_13_words_after_a_redirection_are_read(self) -> None:
        # bash, PowerShell and cmd pass `--head big` to gh after `> out.txt`; v13 stopped reading at >.
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        for extra in ("> out.txt --head big", ">out.txt --head big", ">> o --head big", "<f --head big",
                      "&>o --base x", "2> e.txt --head big", "2>&1 --head big", ">o -R e/r",
                      "> --head big", ">", "*>o --head big", "> $(x) --head big", "<(x) --head big"):
            verdict = self.bash(f'gh pr create --title t --body-file "{path}" {extra}')
            self.assertTrue(verdict.startswith("block:"), repr(extra))
        # Bare @me is a PowerShell splat of $me.
        verdict = self.bash(f'gh pr create --title t --body-file "{path}" --assignee @me')
        self.assertIn("plain literal words", verdict)

    def test_review_14_glued_redirections_and_concurrent_commands_are_refused(self) -> None:
        # `>&2-H` is a redirection into the file 2-H in bash; v14 read -H as gh's flag.
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=self.root, check=True,
                                capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout.strip()
        for extra in (f"--head big >&2-H >&2{branch}", ">&-x -d", "2>&1x", "--head 7>o -d", "-d 12>o",
                      "--title a7>o", "*>o", "*>&1", "-d & git switch big", "-d | git switch big",
                      "-d |git switch big", ">o>p -d"):
            verdict = self.bash(f'gh pr create --title t --body-file "{path}" {extra}')
            self.assertTrue(verdict.startswith("block:"), repr(extra))

    def test_review_15_flag_values_and_backgrounded_pipes_are_refused(self) -> None:
        # gh takes the word after --title as its value; v15 read -H<branch> inside it as the head.
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=self.root, check=True,
                                capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout.strip()
        for extra in (f"--head big --title -H{branch}", f"--head big --title --head={branch}",
                      "--base release --title -Bmaster", "-d | cat & git switch big",
                      "-d 2>&1 | tee log.txt & git checkout big", "-d | tee o | cat & git switch big"):
            verdict = self.bash(f'gh pr create --title t --body-file "{path}" {extra}')
            self.assertTrue(verdict.startswith("block:"), repr(extra))
        self.assertEqual(self.bash(f'gh pr create --title t --body-file "{path}" -d | tee o | cat'), "allow")

    def test_review_16_background_cd_and_default_base(self) -> None:
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        # `&>` sends gh to the background in PowerShell 7.
        for extra in ("&>o.txt; git switch big", "&>>o.txt"):
            verdict = self.bash(f'gh pr create --title t --body-file "{path}" {extra}')
            self.assertTrue(verdict.startswith("block:"), repr(extra))
        # The shell resolves ~, $HOME and `cd -` elsewhere than the literal path.
        for lead in ("cd ~/repo && ", "cd $HOME/repo && ", "cd - && ", "pushd . && ", "cd '~' && "):
            verdict = self.bash(f'{lead}gh pr create --title t --body-file "{path}"')
            self.assertIn("change directory", verdict, lead)
        # A folder literally named ~ exists, but an unquoted ~ still goes home in the shell.
        (self.root / "~").mkdir()
        self.assertIn("change directory", self.bash(f'cd ~ && gh pr create --title t --body-file "{path}"'))
        # Without --base gh takes branch.<b>.gh-merge-base before the policy's base.
        branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=self.root, check=True,
                                capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout.strip()
        git(self.root, "config", f"branch.{branch}.gh-merge-base", "release")
        self.assertIn("gh would open it against release", self.bash(f'gh pr create --title t --body-file "{path}"'))
        self.assertEqual(self.bash(f'gh pr create --title t --body-file "{path}" --base master'), "allow")

    def test_review_17_push_target_empty_words_host_and_insteadof(self) -> None:
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        cmd = f'gh pr create --title t --body-file "{path}" --base master'
        branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=self.root, check=True,
                                capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout.strip()
        # Windows PowerShell 5.1 drops '' and "": `-t '' -t --head=big` reaches gh as -t --head=big.
        for extra in ("-t '' -t --head=big", '-t "" -t --head=big'):
            self.assertIn("plain literal words", self.bash(f"{cmd} {extra}"), extra)
        # A host prefix is another server.
        self.assertTrue(self.bash(f"{cmd} -R ghe.example.com/owner/repo").startswith("block:"))
        # Without --head gh opens from <branch>@{push}: here the upstream name `big`.
        git(self.root, "config", f"branch.{branch}.merge", "refs/heads/big")
        git(self.root, "config", f"branch.{branch}.remote", "origin")
        git(self.root, "config", "push.default", "upstream")
        self.assertIn("push target", self.bash(cmd))
        self.assertEqual(self.bash(f"{cmd} --head {branch}"), "allow")
        git(self.root, "config", "--unset", "push.default")
        git(self.root, "config", "--unset", f"branch.{branch}.merge")
        git(self.root, "config", f"branch.{branch}.pushRemote", "fork")
        self.assertIn("push target", self.bash(cmd))
        git(self.root, "config", "--unset", f"branch.{branch}.pushRemote")
        self.assertEqual(self.bash(cmd), "allow")
        # url.insteadOf rewrites origin to another GitHub repo for gh.
        url = subprocess.run(["git", "config", "--get", "remote.origin.url"], cwd=self.root, check=True,
                             capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout.strip()
        git(self.root, "config", "--unset", f"url.{self.origin.as_posix()}.insteadOf")
        git(self.root, "config", "url.https://github.com/other/repo.insteadOf", url)
        self.assertTrue(self.bash(cmd).startswith("block:"))

    def test_review_18_branch_remote_gh_host_and_cdpath(self) -> None:
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        cmd = f'gh pr create --title t --body-file "{path}" --base master'
        branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=self.root, check=True,
                                capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout.strip()
        # `git push -u <url> b` stores the URL as the branch remote; @{push} fails and gh opens from it.
        git(self.root, "config", f"branch.{branch}.remote", "https://github.com/other/repo.git")
        git(self.root, "config", f"branch.{branch}.merge", f"refs/heads/{branch}")
        self.assertIn("push target", self.bash(cmd))
        git(self.root, "config", f"branch.{branch}.remote", "fork")
        self.assertIn("push target", self.bash(cmd))
        # origin with another upstream name: @{push} fails under push.default=simple, gh uses the local name.
        git(self.root, "config", f"branch.{branch}.remote", "origin")
        git(self.root, "config", f"branch.{branch}.merge", "refs/heads/master")
        self.assertEqual(self.bash(cmd), "allow")
        git(self.root, "config", "push.default", "tracking")
        self.assertIn("push target", self.bash(cmd))
        # Without a fetch refspec @{push} fails; gh's fallback then takes the merge ref under tracking.
        git(self.root, "config", "--unset-all", "remote.origin.fetch")
        self.assertIn("push target", self.bash(cmd))
        git(self.root, "config", "--unset", "push.default")
        self.assertNotIn("push target", self.bash(cmd))
        git(self.root, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
        git(self.root, "config", "--unset", f"branch.{branch}.remote")
        git(self.root, "config", "--unset", f"branch.{branch}.merge")
        self.assertEqual(self.bash(cmd), "allow")
        # GH_HOST sends OWNER/REPO to another server.
        self.extra_env["GH_HOST"] = "ghe.example.com"
        self.assertIn("could not be measured", self.bash(cmd))
        self.assertIn("could not be measured", self.bash(f"{cmd} -R owner/repo"))
        self.extra_env["GH_HOST"] = "github.com"
        self.assertEqual(self.bash(cmd), "allow")
        del self.extra_env["GH_HOST"]
        # bash resolves a bare `cd name` through CDPATH first.
        (self.root / "sub").mkdir()
        self.assertIn("CDPATH", self.bash(f"cd sub && {cmd}"))
        self.assertNotIn("CDPATH", self.bash(f"cd ./sub && {cmd}"))

    def test_review_19_cd_separator_default_base_git_env_token_url(self) -> None:
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        cmd = f'gh pr create --title t --body-file "{path}" --head feature'
        root = str(self.root)
        # A failed cd before `;` runs gh in the old folder.
        self.assertIn("change directory", self.bash(f'cd "{root}" ; {cmd} --base master'))
        self.assertEqual(self.bash(f'cd "{root}" && {cmd} --base master'), "allow")
        # Bash drops unquoted backslashes; PowerShell does not map /c/x.
        msys = "/" + root[0].lower() + root[2:].replace("\\", "/")
        self.assertEqual(self.bash(f"cd {msys} && {cmd} --base master"), "allow")
        if "\\" in root:
            self.assertIn("change directory", self.bash(f"cd {root} && {cmd} --base master"))
        self.assertIn("change directory", self.hook({"hook_event_name": "PreToolUse", "tool_name": "PowerShell", "tool_input": {"command": f"cd {msys} && {cmd} --base master"}}))
        # Without --base the default branch is GitHub's, not what origin's URL points at.
        self.assertEqual(self.bash(cmd), "allow")
        self.extra_env["FAKE_GH_DEFAULT"] = "release"
        self.assertIn("against release", self.bash(cmd))
        del self.extra_env["FAKE_GH_DEFAULT"]
        # Session-level git steering that gh would inherit.
        for key in ("GIT_DIR", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"):
            self.extra_env[key] = "1" if key == "GIT_CONFIG_COUNT" else str(self.root / ".git")
            self.assertTrue(self.bash(f"{cmd} --base master").startswith("block:"), key)
            del self.extra_env[key]
        # A token in the remote URL is an ordinary origin.
        tokened = "https://x-access-token:t0" + "@" + "github.com/owner/repo.git"
        git(self.root, "remote", "set-url", "origin", tokened)
        git(self.root, "config", f"url.{self.origin.as_posix()}.insteadOf", tokened)
        self.assertEqual(self.bash(f"{cmd} --base master"), "allow")

    def test_review_20_glued_pr_flags_empty_values_push_url_and_ps51_quotes(self) -> None:
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        tail = f'--title t --body-file "{path}" --head feature'
        # A glued value before the subcommand: gh takes repo/head from it.
        for gh in ("gh pr -Rother/repo create", "gh pr -Hfeat/big create", "gh pr --head=big create"):
            self.assertTrue(self.bash(f"{gh} {tail} --base master").startswith("block:"), gh)
        # An empty --base= lets gh pick its own default base.
        self.extra_env["FAKE_GH_DEFAULT"] = "release"
        for empty in ("--base=", "--base=''", '--base=""'):
            self.assertTrue(self.bash(f"gh pr create {tail} {empty}").startswith("block:"), empty)
        del self.extra_env["FAKE_GH_DEFAULT"]
        # Windows PowerShell 5.1 splits a single-quoted value that holds a double quote.
        self.assertIn("plain literal words",
                      self.bash(f"""gh pr create {tail} --base master -t 'x\\" --head big --title \\"y'"""))
        self.assertEqual(self.bash(f"gh pr create {tail} --base master -t 'it is fine'"), "allow")
        # A push URL to another GitHub repo while fetch goes to a local mirror.
        git(self.root, "config", "remote.origin.pushurl", "https://github.com/other/repo.git")
        self.assertIn("could not be measured", self.bash(f"gh pr create {tail} --base master"))
        git(self.root, "config", "remote.origin.pushurl", GITHUB)
        git(self.root, "config", f"url.{self.origin.as_posix()}.pushInsteadOf", GITHUB)
        self.assertEqual(self.bash(f"gh pr create {tail} --base master"), "allow")

    def test_review_21_trailing_backslash_variable_pulls_reopen_and_wildcard_cd(self) -> None:
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        tail = f'--title t --body-file "{path}"'
        # PowerShell 5.1 turns 'a b\\' into "a b\\" and the next words join the title.
        self.assertIn("plain literal words",
                      self.bash(f"gh pr create {tail} -t 'a b\\' --head feature --base master"))
        # A POST to the pulls collection with the repo in a variable or $().
        for cmd in ("REPO=owner/repo; gh api -X POST repos/$REPO/pulls -f head=feature -f base=master",
                    'gh api -X POST "repos/$(gh repo view --json nameWithOwner -q .nameWithOwner)/pulls" -f head=big',
                    "curl -X POST https://api.github.com/repos/$GITHUB_REPOSITORY/pulls -d x"):
            self.assertIn("pulls endpoint", self.bash(cmd), cmd)
        self.assertEqual(self.bash("gh api repos/owner/repo/pulls/5/comments"), "allow")
        # Re-opening a closed PR.
        self.assertIn("reopen", self.bash("gh pr reopen 12"))
        self.assertIn("re-opening", self.bash("gh api -X PATCH repos/o/r/pulls/12 -f state=open"))
        self.assertEqual(self.bash("gh api -X PATCH repos/o/r/pulls/12 -f state=closed"), "allow")
        # Set-Location reads [ ] as a wildcard.
        (self.root / "sub[1]").mkdir()
        verdict = self.hook({"hook_event_name": "PreToolUse", "tool_name": "PowerShell",
                             "tool_input": {"command": f"cd '{self.root}/sub[1]' && gh pr create {tail}"}})
        self.assertIn("change directory", verdict)

    def test_review_22_target_repo_policy_url_forms_and_origin_policy(self) -> None:
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        outside = self.root.parent / "plain"
        outside.mkdir()

        def from_outside(command: str) -> str:
            return self.hook({"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(outside),
                              "tool_input": {"command": command}})
        # From a folder with no policy, a PR into a repo that has one.
        for cmd in (f'gh pr create -R owner/repo --head big --base master --title t --body-file "{path}"',
                    "gh api -X POST repos/owner/repo/pulls -f head=big -f base=master",
                    "gh pr reopen 12 -R owner/repo",
                    "REPO=owner/repo; gh api -X POST repos/$REPO/pulls -f head=big"):
            self.assertTrue(from_outside(cmd).startswith("block:"), cmd)
        self.assertEqual(from_outside(f'gh pr create -R someone/free --title t --body-file "{path}"'), "allow")
        self.assertEqual(from_outside("gh pr reopen 3 -R someone/free"), "allow")
        # The word "reopen" in a comment body or a search is not a reopen (review 23).
        self.assertEqual(from_outside("gh pr comment 5 -R owner/repo --body 'please reopen'"), "allow")
        self.assertEqual(from_outside("gh pr list -R owner/repo --search reopen"), "allow")
        self.assertTrue(from_outside("gh -R owner/repo pr reopen 5").startswith("block:"))
        self.assertEqual(from_outside("gh pr view 3 -R owner/repo"), "allow")
        # A repository named through a variable cannot be checked; a failed read is not a 404.
        self.assertTrue(from_outside(f'R=someone/free; gh pr create -R $R --title t --body-file "{path}"')
                        .startswith("block:"))
        self.extra_env["FAKE_GH_CONTENTS_ERROR"] = "gh: Server Error (HTTP 503) request id 404\n"
        self.assertTrue(from_outside("gh pr reopen 3 -R someone/free").startswith("block:"))
        del self.extra_env["FAKE_GH_CONTENTS_ERROR"]
        # Other URL forms of GitHub that gh reads as another repo.
        cmd = f'gh pr create --title t --body-file "{path}" --head feature --base master'
        url = subprocess.run(["git", "config", "--get", "remote.origin.url"], cwd=self.root, check=True,
                             capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout.strip()
        for other in ("http://github.com/other/repo", "https://www.github.com/other/repo",
                      "git://github.com/other/repo", "ssh://github.com/other/repo",
                      "https://github.com:443/other/repo"):
            git(self.root, "config", "remote.origin.pushurl", other)
            self.assertTrue(self.bash(cmd).startswith("block:"), other)
        # A URL that reads neither as a GitHub URL nor as a local path is refused.
        git(self.root, "config", "remote.origin.pushurl", "github.com/other/repo")
        self.assertTrue(self.bash(cmd).startswith("block:"))
        git(self.root, "config", "--unset", "remote.origin.pushurl")
        self.assertEqual(self.bash(cmd), "allow", url)
        # A looser policy in the working tree does not override origin's.
        policy = self.root / ".github" / "agent-policy.json"
        loose = json.loads(policy.read_text(encoding="utf-8"))
        loose["pr_max_added_lines"] = 100000
        policy.write_text(json.dumps(loose), encoding="utf-8")
        self.commit_lines(30)
        self.assertIn("the cap is 20", self.bash(cmd))

    def test_literal_argument_forms_pass(self) -> None:
        self.commit_lines(5)
        path = self.body_file(GOOD_BODY)
        for extra in ("-d", "--draft --assignee '@me'", "--label=bug -l docs", "--title 'a (b) $c'",
                      '--title "fix: pr gate"', "-B master", "--base=master", '--title="x y"',
                      "2>&1", "> out.txt", "2>&1 --label bug", ">o.txt 2>&1 -d", ">$null", "2>$null -d",
                      ">|o", "| tee o", "2>&1 | Tee-Object o", "-d && git status", "3>&1",
                      "--title '\u041f\u0440\u0430\u0432\u043a\u0430 (\u0444\u0438\u043a\u0441)'"):
            self.assertEqual(self.bash(f'gh pr create --title t --body-file "{path}" {extra}'), "allow", extra)

    def test_review_11_graphql_from_a_file_is_refused(self) -> None:
        for cmd in ("curl -H x -d" "@q.json https://api.github.com/graphql",
                    "Invoke-RestMethod -Uri https://api.github.com/graphql -Method Post -InFile q.json",
                    'gh api graphql -f query="$(cat q.gql)"'):
            self.assertTrue(self.bash(cmd).startswith("block:"), cmd)

    def test_a_branch_without_the_policy_is_still_gated(self) -> None:
        # Review 11 B4: the base's policy binds a branch that lacks the file.
        git(self.root, "rm", "-q", ".github/agent-policy.json")
        self.commit_lines(30)
        self.assertIn("adds 30 lines, the cap is 20", self.create())

    def test_review_10_api_spellings_are_refused(self) -> None:
        for cmd in ("gh api repos/owner/repo/pulls -fhead=feature -fbase=master -ftitle=t",
                    "gh api repos/owner/repo/pulls -Fhead=feature",
                    "gh api repos/owner/repo/pulls --input=body.json",
                    "gh api https://api.github.com/repos/owner/repo/pulls -f head=feature -f base=master",
                    "gh api 'repos/owner/repo/pulls?per_page=1' -f head=feature",
                    "gh api graphql -F query=@q.graphql", "gh api graphql --input q.json",
                    "curl -s -d @b.json https://api.github.com/repos/owner/repo/pulls",
                    'curl -d @b.json "https://api.github.com/repos/owner/repo/pulls?x=1"',
                    "curl --json @b.json https://api.github.com/repos/owner/repo/pulls",
                    "Invoke-RestMethod -Method Post -Uri https://api.github.com/repos/owner/repo/pulls -Body $b",
                    "irm https://api.github.com/repos/owner/repo/pulls -Method POST"):
            self.assertTrue(self.bash(cmd).startswith("block:"), cmd)

    def test_gh_api_cannot_open_a_pr(self) -> None:
        self.assertIn("pulls endpoint", self.bash("gh api repos/owner/repo/pulls -X POST -f head=feature -f base=master"))
        self.assertIn("pulls endpoint", self.bash("gh api repos/owner/repo/pulls -f head=feature -f base=master"))
        self.assertIn("createPullRequest", self.bash("gh api graphql -f query='mutation { createPullRequest(input: {}) { x } }'"))
        self.assertIn("pulls endpoint", self.bash(
            'curl -X POST -H "Authorization: token x" https://api.github.com/repos/owner/repo/pulls -d @b.json'))
        self.assertTrue(self.bash("gh api repos/owner/repo/pulls -X GET -f state=open").startswith("block:"))
        for cmd in ("gh api -X POST repos/owner/repo/pulls", "gh api --method=PUT repos/owner/repo/pulls",
                    "gh api -XPOST repos/owner/repo/pulls", "gh api repos/owner/repo/pulls --method POST"):
            self.assertTrue(self.bash(cmd).startswith("block:"), cmd)
        for cmd in ("gh api repos/owner/repo/pulls", "gh api repos/owner/repo/pulls -X GET",
                    "gh api repos/owner/repo/pulls/5/reviews -f event=COMMENT -f body=ok",
                    "gh api -X PATCH repos/owner/repo/pulls/5 -f title=t",
                    "gh api repos/owner/repo/pulls/5/comments -X POST -f body=ok"):
            self.assertEqual(self.bash(cmd), "allow", cmd)

    def test_ordinary_gh_calls_pass(self) -> None:
        for cmd in ("gh pr view 5", "gh pr list --state open", "gh pr -R owner/repo checks 5",
                    "gh ext list", "gh copilot explain x", "gh --version", "timeout 60 gh pr view 5",
                    'echo "run gh auth later"', "git log --grep high"):
            self.assertEqual(self.bash(cmd), "allow", cmd)

    def test_a_mention_of_gh_pr_create_in_text_is_refused(self) -> None:
        # Accepted cost of review 9 (see the title test).
        self.assertTrue(self.bash('git commit -m "docs: mention gh pr create usage"').startswith("block:"))
        self.assertTrue(self.bash('echo "run gh later"').startswith("block:"))

    def test_gh_alias_is_refused(self) -> None:
        self.assertIn("plain", self.bash("gh alias list"))

    def test_a_policy_that_does_not_parse_blocks_a_pr(self) -> None:
        self.commit_lines(5)
        (self.root / ".github" / "agent-policy.json").write_text("{broken", encoding="utf-8")
        path = self.body_file(GOOD_BODY)
        self.assertIn("does not parse", self.bash(f'gh pr create --title t --body-file "{path}"'))

    def test_gh_default_repo_elsewhere_is_unmeasured(self) -> None:
        self.commit_lines(5)
        git(self.root, "config", "remote.origin.gh-resolved", "other/repo")
        self.assertIn("could not be measured", self.create())

    def test_an_origin_that_is_not_github_is_unmeasured(self) -> None:
        self.commit_lines(5)
        git(self.root, "remote", "set-url", "origin", self.origin.as_posix())
        verdict = self.create("-R owner/repo")
        self.assertTrue("could not be measured" in verdict or "reads from GitHub" in verdict, verdict)

    def test_a_forged_origin_is_checked_against_github(self) -> None:
        self.commit_lines(30)
        real = subprocess.run(["git", "rev-parse", "origin/master"], cwd=self.root, capture_output=True,
                              text=True, check=True, stdin=subprocess.DEVNULL).stdout.strip()
        git(self.root, "push", "-q", "-f", "origin", "HEAD:master")
        git(self.root, "fetch", "-q", "origin")
        self.extra_env["FAKE_GH_REFS"] = json.dumps({"master": real})
        self.assertIn("could not be measured", self.create())

    def test_a_decoy_git_folder_does_not_hide_the_policy(self) -> None:
        self.commit_lines(30)
        (self.root / "sub" / ".git").mkdir(parents=True)
        path = self.body_file(GOOD_BODY)
        self.assertIn("adds 30 lines, the cap is 20",
                      self.bash(f'cd ./sub && gh pr create --title t --body-file "{path}"'))

    def test_gh_repo_elsewhere_is_unmeasured(self) -> None:
        self.commit_lines(5)
        self.extra_env["GH_REPO"] = "other/repo"
        self.assertIn("could not be measured", self.create())

    def test_a_repo_attributes_file_leaves_the_size_unmeasured(self) -> None:
        self.commit_lines(5)
        info = self.root / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("*.py -diff\n", encoding="utf-8")
        self.assertIn("could not be measured", self.create())

    def test_an_unknown_base_leaves_the_size_unmeasured(self) -> None:
        self.commit_lines(5)
        self.assertIn("could not be measured against origin/nosuch", self.create("--base=nosuch"))

    def test_a_head_glued_to_its_flag_is_read(self) -> None:
        self.commit_lines(5)
        self.assertIn("plain literal words", self.create("-Hother"))

    def test_a_description_without_the_sections_is_refused(self) -> None:
        self.commit_lines(5)
        verdict = self.bash('gh pr create --title t --body "fixes stuff"')
        self.assertIn("## Кто за что отвечает", verdict)

    def test_no_description_at_all_is_refused(self) -> None:
        self.commit_lines(5)
        self.assertIn("no description", self.bash("gh pr create --fill"))

    def test_the_untouched_template_is_refused(self) -> None:
        self.commit_lines(5)
        template = self.root / ".github" / "pull_request_template.md"
        verdict = self.bash(f'gh pr create --title t --body-file "{template}"')
        self.assertIn("(empty)", verdict)

    def test_an_ignored_file_with_a_non_ascii_name_is_not_counted(self) -> None:
        # Quoted by git without -z, "иконка.svg" did not match "*.svg" (review 25.09).
        (self.root / "иконка.svg").write_text("<svg/>\n" * 30, encoding="utf-8")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "icon")
        self.assertEqual(self.create(), "allow")


class OwnerCommandsTest(Gates):
    RESET = "python scripts/ci_local.py --reset-review-rounds"

    def test_the_review_round_reset_is_the_owners_call(self) -> None:
        self.prompt("почини тесты")
        self.assertIn("owner", self.bash(self.RESET))
        self.prompt("нашла причину, сбрось счётчик: --reset-review-rounds")
        self.assertEqual(self.bash(self.RESET), "allow")

    def test_other_spellings_of_the_reset_are_the_owners_call_too(self) -> None:
        # python -c "... q.reset_rounds(...)" reset the rounds past the flag check (review 25.09).
        self.prompt("почини тесты")
        self.assertIn("owner", self.bash('python -c "import quality_gates as q; q.reset_rounds(0)"'))
        self.assertIn("owner", self.bash("gh pr comment 5 --body '<!-- quality-review-reset -->'"))


class WriteShapesTest(Gates):
    """Review 25.09: writes the guard missed, and a read it refused."""

    def test_a_python_write_is_refused_and_a_read_with_stderr_redirect_is_not(self) -> None:
        self.prompt("почини тесты")
        self.assertTrue(self.bash("python -c \"open('AGENTS.md','w').write('')\"").startswith("block:"))
        self.assertEqual(self.bash("grep -n x AGENTS.md 2>/dev/null"), "allow")

    def test_a_patch_that_touches_a_human_owned_doc_is_refused(self) -> None:
        self.prompt("почини тесты")
        patch = self.root / "change.diff"
        patch.write_text("--- a/AGENTS.md\n+++ b/AGENTS.md\n@@ -1 +1 @@\n-# agents\n+# x\n",
                         encoding="utf-8")
        self.assertTrue(self.bash("git apply change.diff").startswith("block:"))


class WidgetTestsTest(Gates):
    def test_a_bare_widget_suite_is_refused_with_the_right_command(self) -> None:
        verdict = self.bash("cd tools/widget-common && .venv/Scripts/python.exe -m unittest discover")
        self.assertIn("hidden_run.py", verdict)

    def test_the_hidden_runners_pass(self) -> None:
        self.assertEqual(self.bash("python scripts/ci_local.py --job widgets"), "allow")
        self.assertEqual(self.bash("python scripts/hidden_run.py --cwd tools/widget-common -- "
                                   "python -m unittest test_desk"), "allow")

    def test_a_test_file_run_directly_is_refused_and_staging_it_is_not(self) -> None:
        # `python test_desk.py` ran unittest.main() on the owner's screen (review 25.09).
        self.assertIn("hidden_run.py", self.bash("cd tools/widget-common && python test_desk.py"))
        self.assertIn("hidden_run.py", self.bash("cd tools/widget-common && python -munittest test_desk"))
        self.assertEqual(self.bash("git add tools/widget-common/test_desk.py"), "allow")

    def test_other_tests_are_not_touched(self) -> None:
        self.assertEqual(self.bash("cd bot && python -m pytest -q"), "allow")






class TrainTest(Gates):
    """A `train/*` PR is measured by the lines it adds beyond the open PRs it merges."""

    def setUp(self) -> None:
        super().setUp()
        self.prs: list[dict] = []
        self.pr_head = self.open_pr("feature", "code.py", "x = 1\n", 18)
        git(self.root, "checkout", "-qb", "train/t", "origin/master")
        git(self.root, "merge", "-q", "--no-ff", "-m", "train: merge feature", "feature")

    def rev(self, ref: str = "HEAD") -> str:
        return subprocess.run(["git", "rev-parse", ref], cwd=self.root, check=True, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL).stdout.strip()

    def open_pr(self, branch: str, name: str, line: str, n: int, draft: bool = False,
                base: str = "master", listed: bool = True) -> str:
        git(self.root, "checkout", "-qB", branch, f"origin/{base}")
        (self.root / name).write_text(line * n, encoding="utf-8")
        git(self.root, "add", name)
        git(self.root, "commit", "-qm", f"PR {branch}")
        git(self.root, "push", "-q", "-f", "origin", branch)
        git(self.root, "fetch", "-q", "origin")
        head = self.rev()
        if listed:
            self.prs.append({"headRefOid": head, "headRefName": branch, "baseRefName": base,
                             "isDraft": draft})
        return head

    def glue(self, n: int) -> None:
        (self.root / "glue.py").write_text("y = 2\n" * n, encoding="utf-8")
        git(self.root, "add", "glue.py")
        git(self.root, "commit", "-qm", "glue")

    def create(self, extra: str = "", publish: bool = True) -> str:
        if publish:
            git(self.root, "push", "-q", "-f", "origin", "HEAD")
        self.extra_env["FAKE_GH_LIST"] = json.dumps(self.prs)
        path = self.root.parent / "body.md"
        path.write_text(GOOD_BODY, encoding="utf-8")
        return self.bash(f'gh pr create --title t --body-file "{path}" {extra}')

    def merge_into_train(self, branch: str) -> None:
        git(self.root, "checkout", "-q", "train/t")
        git(self.root, "merge", "-q", "--no-ff", "-m", f"train: merge {branch}", branch)

    def test_a_train_of_open_prs_with_small_glue_passes(self) -> None:
        self.glue(5)
        self.assertEqual(self.create(), "allow")

    def test_a_train_with_glue_over_the_cap_is_refused(self) -> None:
        self.glue(25)
        self.assertIn("adds 25 lines beyond the open PRs", self.create())

    def test_a_draft_pr_earns_no_credit(self) -> None:
        self.prs[0]["isDraft"] = True
        self.glue(5)
        self.assertIn("adds 23 lines beyond the open PRs", self.create())

    def test_a_pr_over_the_cap_earns_no_credit(self) -> None:
        self.open_pr("big", "big.py", "b = 1\n", 30)
        self.merge_into_train("big")
        self.assertIn("adds 30 lines beyond the open PRs", self.create())

    def test_a_small_pr_stacked_on_an_unreviewed_branch_earns_no_credit(self) -> None:
        self.open_pr("big", "big.py", "b = 1\n", 30, listed=False)
        self.open_pr("tiny", "tiny.py", "t = 1\n", 1, base="big")
        self.merge_into_train("tiny")
        self.assertIn("adds 31 lines beyond the open PRs", self.create())

    def test_a_stack_of_small_prs_earns_credit(self) -> None:
        self.open_pr("step1", "s1.py", "a = 1\n", 15)
        self.open_pr("step2", "s2.py", "b = 1\n", 15, base="step1")
        self.merge_into_train("step2")
        self.glue(6)  # step2 own 15 + 6 would exceed the cap if step2 got no credit
        self.assertEqual(self.create(), "allow")

    def test_a_second_remote_is_unmeasured(self) -> None:
        git(self.root, "remote", "add", "upstream", (self.root.parent / "owner" / "repo.git").as_posix())
        self.glue(5)
        self.assertIn("could not be measured", self.create())

    def test_a_utf16_file_in_a_pr_earns_no_credit(self) -> None:
        git(self.root, "checkout", "-qB", "wide", "origin/master")
        (self.root / "run.ps1").write_bytes(("Write-Host 1\n" * 30).encode("utf-16"))
        git(self.root, "add", "run.ps1")
        git(self.root, "commit", "-qm", "PR wide")
        git(self.root, "push", "-q", "-f", "origin", "wide")
        git(self.root, "fetch", "-q", "origin")
        self.prs.append({"headRefOid": self.rev(), "headRefName": "wide", "baseRefName": "master",
                         "isDraft": False})
        self.merge_into_train("wide")
        self.assertIn("the cap is 20", self.create())

    def test_a_branch_not_named_train_gets_the_plain_cap(self) -> None:
        git(self.root, "checkout", "-qb", "feature-2")
        self.glue(5)
        self.assertIn("adds 23 lines, the cap is 20", self.create())

    def test_a_head_other_than_the_checked_out_branch_is_refused(self) -> None:
        self.glue(5)
        self.assertIn("is not the checked-out branch", self.create("--head someone:train/t"))

    def test_an_orphan_root_in_glue_is_counted(self) -> None:
        git(self.root, "config", "log.showRoot", "false")
        git(self.root, "checkout", "-q", "--orphan", "orphan")
        git(self.root, "rm", "-rqf", ".")
        (self.root / "root.py").write_text("r = 1\n" * 25, encoding="utf-8")
        git(self.root, "add", "root.py")
        git(self.root, "commit", "-qm", "orphan root")
        git(self.root, "checkout", "-qf", "train/t")
        git(self.root, "merge", "-q", "--no-ff", "--allow-unrelated-histories", "-m", "train: orphan", "orphan")
        self.assertIn("adds 25 lines beyond the open PRs", self.create())

    def test_merging_an_older_commit_of_a_credited_pr_gets_the_plain_cap(self) -> None:
        git(self.root, "checkout", "-qB", "sneak", "origin/master")
        (self.root / "payload.py").write_text("p = 1\n" * 30, encoding="utf-8")
        git(self.root, "add", "payload.py")
        git(self.root, "commit", "-qm", "payload")
        old = self.rev()
        git(self.root, "rm", "-q", "payload.py")
        (self.root / "s.py").write_text("s = 1\n", encoding="utf-8")
        git(self.root, "add", "s.py")
        git(self.root, "commit", "-qm", "net one line")
        git(self.root, "push", "-q", "-f", "origin", "sneak")
        self.prs.append({"headRefOid": self.rev(), "headRefName": "sneak", "baseRefName": "master",
                         "isDraft": False})
        git(self.root, "checkout", "-q", "train/t")
        git(self.root, "merge", "-q", "--no-ff", "-m", "train: merge old sneak", old)
        self.assertIn("adds 48 lines, the cap is 20", self.create())

    def test_a_glue_name_is_counted_as_written(self) -> None:
        blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.root, input="y = 2\n" * 25,
                              capture_output=True, text=True).stdout.strip()
        git(self.root, "-c", "core.protectNTFS=false", "update-index", "--add", "--cacheinfo",
            f"100644,{blob},payload.svg}}")  # the old parser stripped "}" and read *.svg
        git(self.root, "commit", "-qm", "arrow")
        self.assertIn("adds 25 lines beyond the open PRs", self.create())

    def test_an_unpushed_train_gets_the_plain_cap(self) -> None:
        git(self.root, "push", "-q", "-f", "origin", "train/t")
        self.glue(5)
        # GitHub holds an older train/t than HEAD: the PR would open that one (review 10).
        self.assertIn("could not be measured", self.create(publish=False))

    def test_another_repo_is_unmeasured(self) -> None:
        self.glue(5)
        self.assertIn("could not be measured", self.create("-R other/repo"))

    def test_a_commit_that_is_no_open_prs_head_earns_no_credit(self) -> None:
        git(self.root, "checkout", "-q", "feature")
        (self.root / "code.py").write_text("x = 1\n" * 18 + "z = 3\n" * 25, encoding="utf-8")
        git(self.root, "commit", "-qam", "unlisted follow-up")
        self.merge_into_train("feature")
        self.assertIn("adds 25 lines beyond the open PRs", self.create())

    def test_a_conflict_resolution_counts_as_glue(self) -> None:
        self.open_pr("other", "code.py", "w = 0\n", 18)
        git(self.root, "checkout", "-q", "train/t")
        subprocess.run(["git", "merge", "-q", "--no-ff", "other"], cwd=self.root,
                       capture_output=True, stdin=subprocess.DEVNULL)  # conflicts on code.py
        (self.root / "code.py").write_text("v = 9\n" * 25, encoding="utf-8")
        git(self.root, "add", "code.py")
        git(self.root, "commit", "-qm", "train: merge other, resolved")
        self.assertIn("adds 25 lines beyond the open PRs", self.create())

    def test_an_octopus_merge_gets_the_plain_cap(self) -> None:
        self.open_pr("a", "a.py", "a = 1\n", 3)
        self.open_pr("b", "b.py", "b = 1\n", 3)
        git(self.root, "checkout", "-q", "train/t")
        git(self.root, "merge", "-q", "--no-ff", "-m", "octopus", "a", "b")
        self.assertIn("the cap is 20: split it", self.create())


if __name__ == "__main__":
    unittest.main()

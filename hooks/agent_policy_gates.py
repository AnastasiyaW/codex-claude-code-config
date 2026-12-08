#!/usr/bin/env python3
"""Agent policy gates: the Claude-side half of a repo's `.github/agent-policy.json`.

Adopted 2026-09-25 from «блекпилл недели» (a CTO's rules for teams where agents
write most of the code): rules that live in a prompt are not followed, so every
rule that can be a check becomes one. The repo's local CI checks the finished
branch (`scripts/quality_gates.py`); this hook stops the three things an agent
does *during* the work that CI sees too late or not at all:

  * editing a human-owned document (AGENTS.md, the incident log, the policy);
  * opening a PR that is too big to review or has no template description;
  * running the widget test suites bare, so their Tk windows flash on the
    owner's screen (25.09: «окна чата открываются и закрываются по кругу»).

Only repos that declare a policy are affected; elsewhere the hook is silent.
Wired the same way on Codex (~/.codex/hooks.json), where file edits arrive as
`apply_patch` and name their files only in the patch headers.

Human-owned documents. The hook cannot verify a human's approval (same limit as
human-confirmation-guard), but UserPromptSubmit carries the human's own words: a
prompt that names a protected file (path or file name) unlocks exactly that file
for that turn. Text inside <pasted_content> does not count — pasted material is
data, not the owner's instruction — and the next prompt resets the unlock.

Fail-open on the hook's own errors (a broken hook must not wedge every session);
fail-closed on a match.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from safety_common import allow, bash_command, block, file_path, log, read_event  # noqa: E402

HOOK = "agent_policy_gates"
POLICY = Path(".github") / "agent-policy.json"
UNLOCKS = Path.home() / ".claude" / "state" / "human-owned-unlocks"
PASTED = re.compile(r"<pasted_content\b[^>]*>.*?</pasted_content\b[^>]*>", re.S | re.I)
# `pr`'s own flags (-R/--repo) may stand before the subcommand: `gh pr -R x create` (review 6).
_PR_FLAGS = r"(?:\s+-{1,2}[\w-]+(?:=\S*|\s+(?!create\b|new\b)[^\s;&|-]\S*)?)*"
# A `gh` token anywhere: at the start, or after a space, quote, path separator or shell operator.
_GH = r"(?<![^\s\"'/\\&;|(`{=])gh(?:\.exe)?[\"']?"
PR_CREATE_CALL = re.compile(_GH + r"\s+pr" + _PR_FLAGS + r"\s+(?:create|new)\b", re.I)
PR_CREATE = re.compile(r"(?P<gh>" + _GH + r")\s+pr(" + _PR_FLAGS + r")\s+(?:create|new)\b(.*)", re.S | re.I)
GH_CALL = re.compile(_GH + r"(?=[\s;&|)`}]|$)([^;&|\n)`}]*)", re.I)
GH_COMMANDS = {"pr", "issue", "repo", "run", "workflow", "api", "auth", "release", "gist", "search",
               "browse", "label", "secret", "variable", "cache", "codespace", "cs", "extension", "ext",
               "copilot", "ssh-key", "gpg-key", "status", "project", "ruleset", "attestation", "config",
               "completion", "help", "org", "version", "--version", "--help", "-h"}
# `repos/<o>/<r>/pulls` not followed by `/<more>`: the collection, where POST opens a PR.
# The owner/repo part may be a variable or `$(...)` with spaces (review 21): anything on the line.
PULLS_COLLECTION = re.compile(r"repos/[^\n]*?/pulls/?(?![\w/-])", re.I)
# Re-opening a closed PR brings back commits nobody measured (review 21).
REOPEN = re.compile(r"pulls/[^\s/\"']+[^\n]*\bstate\b[\"']?\s*[=:]\s*[\"']?open\b", re.I)
# What the shell would run once quotes, escapes and `$(command -v gh)` are resolved: any
# `pr create` call reached only this way is refused, since its arguments cannot be read (review 7).
_SHELL_NOISE = re.compile(r"[\"'\\`]")
_GH_SUBST = re.compile(r"\$\([^()]*\bgh(?:\.exe)?\b[^()]*\)|\$\{?\w+\}?")
PR_CREATE_LOOSE = re.compile(r"(?<![^\s/\\&;|(`{=])gh(?:\.exe)?\s+pr" + _PR_FLAGS + r"\s+(?:create|new)\b", re.I)


def gh_shape_problem(command: str) -> str | None:
    """Why a `gh` call cannot be read as written, or None. Any shell expansion in its subcommand
    (quotes, $(), $VAR, braces, a wrapper function's "$@") or an alias may become `pr create`."""
    for match in GH_CALL.finditer(command):
        words = match.group(1).split()
        if not words:
            continue
        if words[0] not in GH_COMMANDS:
            return f"`gh {words[0]}` is not a plain gh command (aliases and expansions hide what runs)"
        if words[0] == "pr":
            rest = words[1:]
            while rest and rest[0].startswith("-"):  # pr's own flags: -R x, --repo x, --repo=x
                if rest[0] in {"-R", "--repo"}:
                    rest = rest[2:]
                elif rest[0].startswith("--repo="):
                    rest = rest[1:]
                else:
                    return (f"`gh pr {rest[0]}` before the subcommand: write `-R owner/repo` apart, "
                            "or put flags after the subcommand")
            if rest and rest[0] == "reopen":
                return "`gh pr reopen` brings back a PR without the size check: open a new PR with `gh pr create`"
            if not rest or not re.fullmatch(r"[a-z][a-z-]*", rest[0]):
                return f"`gh pr {rest[0] if rest else ''}`: write the subcommand as a plain word"
    if re.search(r"createpullrequest", command, re.I):
        return "the GraphQL createPullRequest mutation skips the size check: use `gh pr create`"
    if re.search(r"graphql", command, re.I) and re.search(r"--input|@|-infile|-body\b|\$|`", command, re.I):
        return "`gh api graphql` from a file cannot be read here: use `gh pr create`"
    if REOPEN.search(command):
        return "re-opening a PR through the API skips the size check: open a new PR with `gh pr create`"
    if PULLS_COLLECTION.search(command) and not _gh_api_read_only(command):
        return ("a command on the pulls endpoint (`repos/o/r/pulls`) can open a PR without the size "
                "check: use `gh pr create`, or `gh pr list` to read")
    return None


def _gh_api_read_only(command: str) -> bool:
    """The one allowed use of the pulls collection: a single plain `gh api <path>` GET."""
    calls = list(GH_CALL.finditer(command))
    if len(calls) != 1 or len(PULLS_COLLECTION.findall(command)) != 1:
        return False
    words = calls[0].group(1).split()
    if not words or words[0] != "api" or not PULLS_COLLECTION.search(calls[0].group(1)):
        return False
    for i, word in enumerate(words[1:], 1):
        if word.startswith(("-f", "-F", "--field", "--raw-field", "--input")):
            return False
        method = None
        if word in {"-X", "--method"}:
            method = words[i + 1] if i + 1 < len(words) else ""
        elif word.startswith("--method="):
            method = word.split("=", 1)[1]
        elif word.startswith("-X"):
            method = word[2:]
        if method is not None and method.strip("\"'").upper() != "GET":
            return False
    return True


def _plain(command: str) -> str:
    return _GH_SUBST.sub("gh", _SHELL_NOISE.sub("", command))


def mentions_pr_create(command: str) -> bool:
    return bool(PR_CREATE_CALL.search(command) or PR_CREATE_LOOSE.search(_plain(command))
                or GH_CALL.search(command))


# A literal target only: ~, $, %, ` and `cd -` resolve elsewhere in the shell (review 16).
CD_PREFIX = re.compile(r"""^\s*(?:cd|Set-Location)\s+(?!-(?:\s|$))("[^"~$%`]+"|'[^'~$%`]+'|[^\s;&|~$%`'"]+)\s*(?:&&|;)""",
                       re.I)
CHANGE_DIR = re.compile(r"^\s*(?:cd|chdir|sl|Set-Location|pushd|Push-Location)(?:\s|;|&|$)", re.I)
WRITES = (r"(?:\btee\b|\bsed\s+-i|Set-Content|Add-Content|Out-File|Copy-Item|Move-Item|"
          r"Rename-Item|Remove-Item|\bcp\b|\bmv\b|\brm\b|\bunlink\b|\bdel\b|os\.remove|"
          r"write_text|write_bytes|WriteAllText|git\s+(?:checkout|restore)\b)")
# A redirect INTO the file; `2>/dev/null` next to a read is not a write (review 25.09).
REDIRECT = r"(?<![0-9&])>>?\s*[\"']?[^\s\"'|;&]*"
TEST_RUN = re.compile(r"-m\s*(?:unittest|pytest)\b|\bpytest\b|python\S*\s+(?:-\S+\s+)*\S*test_\w+\.py")
FILE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit", "apply_patch"}
# Codex edits files through apply_patch: no file_path, the targets are the patch's
# section headers. `*** Move to:` counts too: renaming a file onto a protected path
# overwrites it (measured 2026-09-28: without it that rename passed the guard).
PATCH_FILE = re.compile(r"(?m)^[ \t]*\*\*\* (?:(?:Add|Update|Delete) File|Move to): (?P<path>.+?)\s*$")
# Read by scripts/check_harness_parity.py: the tools this hook acts on, both harnesses.
HARNESS_ACCEPTED_TOOLS = FILE_TOOLS | {"Bash", "PowerShell"}
# Commands only the owner may start: her prompt must name the flag. The other
# spellings reach the same reset without it (review 25.09: python -c ... reset_rounds).
OWNER_COMMAND = "--reset-review-rounds"
TRAIN_BUDGET = 120.0  # s; the Bash|PowerShell entry of this hook has timeout 300 (settings.json)
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
# Line counts must come from what the files hold. `*.py -diff` in .gitattributes, a global
# attributes file or a `git replace` ref each made numstat report 0 for 500 lines
# (review 2026-12-07); real binaries still count 0 by git's own content check.
# Repo config does the same: core.bigFileThreshold=100 counted 500 lines as 0, log.showRoot=false
# hid an orphan root commit, a forged commit-graph can hide parents (review 2026-12-07).
# Command-line -c outranks every config file; GIT_* from the environment is dropped.
GIT_COUNT = ["git", "--no-replace-objects", f"--attr-source={EMPTY_TREE}", "-c", "core.attributesFile=",
             "-c", "core.bigFileThreshold=2047m", "-c", "core.commitGraph=false", "-c", "log.showRoot=true"]
COUNT_ENV = {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_ATTR_NOSYSTEM": "1", "GIT_NO_LAZY_FETCH": "1"}


GIT_STEERING = frozenset({"GIT_DIR", "GIT_WORK_TREE", "GIT_NAMESPACE", "GIT_COMMON_DIR"})


def count_env() -> dict[str, str]:
    return {**{k: v for k, v in os.environ.items()
               if not k.upper().startswith("GIT_") and k.upper() not in {"GH_HOST", "GH_REPO"}}, **COUNT_ENV}
OWNER_SPELLINGS = (OWNER_COMMAND, "reset_rounds(", "quality-review-reset")


# ---------- repo and policy ----------

def windows_path(text: str) -> Path:
    """`/d/x` (Git Bash) -> `D:/x`; quotes stripped."""
    text = text.strip("\"'")
    match = re.match(r"^/([a-zA-Z])/(.*)$", text)
    return Path(f"{match.group(1).upper()}:/{match.group(2)}") if match else Path(text)


def repo_root(start: Path) -> Path | None:
    """The nearest folder with a `.git` (directory, or file in a worktree).

    A walk, not `git rev-parse`: under load git outran its 5 s timeout, the hook
    failed open, and a human-owned file went unprotected (25.09, hook suite)."""
    probe = start if start.is_dir() else start.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    for folder in (probe, *probe.parents):
        if (folder / ".git").exists():
            return folder.resolve()
    return None


def load_policy(root: Path | None) -> dict | None:
    if root is None or not (root / POLICY).is_file():
        return None
    return json.loads((root / POLICY).read_text(encoding="utf-8"))


def origin_policy(root: Path | None) -> dict | None:
    """The policy as origin's default branch holds it: a branch cut before it, or one that
    dropped it, is still bound by it (review 11)."""
    if root is None:
        return None
    for ref in ("origin/HEAD", "origin/master", "origin/main"):
        shown = subprocess.run([*GIT_COUNT, "-C", str(root), "show", f"{ref}:{POLICY.as_posix()}"],
                               capture_output=True, text=True, encoding="utf-8", timeout=30,
                               stdin=subprocess.DEVNULL, env=count_env())
        if not shown.returncode:
            try:
                return json.loads(shown.stdout)
            except ValueError as err:
                block(f"`gh pr create`: {ref}:{POLICY.as_posix()} does not parse ({err}).")
    return None


REPO_WORD = re.compile(r"(?:^|\s)(?:-R|--repo)(?:=|\s+)?[\"']?([^\s\"';&|]+)")
PULLS_TARGET = re.compile(r"repos/([^/\s\"']+)/([^/\s\"']+)/pulls\b", re.I)


def creates_or_reopens_pr(command: str) -> bool:
    return bool(PR_CREATE_LOOSE.search(_plain(command)) or REOPEN.search(command)
                or re.search(r"\bgh(?:\.exe)?\s+(?:(?:-R|--repo)(?:=|\s+)\S+\s+)*pr\s+"
                             r"(?:(?:-R|--repo)(?:=|\s+)\S+\s+)*reopen\b", command)
                or (PULLS_COLLECTION.search(command) and not _gh_api_read_only(command)))


def target_policy_gate(command: str, root: Path | None) -> None:
    """Outside a repository with a policy, a PR may still land in one: `-R owner/repo`, GH_REPO,
    an API path (review 22). Each target repo's policy is read from GitHub; a repo with a policy
    takes its PRs only from a clone of it, where the size is measured."""
    named = [m.group(1) for m in REPO_WORD.finditer(command)]
    named += [f"{m.group(1)}/{m.group(2)}" for m in PULLS_TARGET.finditer(command)]
    if os.environ.get("GH_REPO"):
        named.append(os.environ["GH_REPO"])
    if any(re.search(r"[$`(%]", name) for name in named) or (
            PULLS_COLLECTION.search(command) and not PULLS_TARGET.search(command)):
        block("Name the repository literally (`-R owner/repo`, `repos/owner/repo/pulls`): a PR into a "
              "repository with .github/agent-policy.json is opened only from a clone of it.")
    slugs = set()
    for name in named:
        found = re.fullmatch(r"(?:(?:https?://)?(?:www\.)?github\.com/)?([^/\s:]+/[^/\s:]+?)(?:\.git)?/?",
                             name.strip(), re.I)
        if found:
            slugs.add(found.group(1).lower())
    if root is not None and not named:
        slug = origin_slug(root)
        if slug:
            slugs.add(slug)
    gh = shutil.which("gh") or "gh"
    for slug in sorted(slugs):
        try:
            read = subprocess.run([gh, "api", f"repos/{slug}/contents/{POLICY.as_posix()}", "--jq", ".sha"],
                                  capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
                                  env=count_env())
        except (OSError, subprocess.SubprocessError) as err:
            block(f"The policy of {slug} could not be read ({type(err).__name__}): open its PR from a clone of it.")
        if read.returncode == 0:
            log("BLOCK", HOOK, "pr-create", "policy repo from outside", slug)
            block(f"{slug} has {POLICY.as_posix()}: open or reopen its PR from an up-to-date clone of {slug} "
                  "(`cd <clone> && gh pr create ...`), where the size check runs.")
        if read.returncode == 0 or "(HTTP 404)" not in read.stderr:
            block(f"The policy of {slug} could not be read (gh exited {read.returncode}): "
                  "open its PR from a clone of it.")


def relative(root: Path, path: Path) -> str | None:
    try:
        return path.resolve().relative_to(root).as_posix().lower()
    except ValueError:
        return None


def protected(policy: dict) -> list[str]:
    return [p.replace("\\", "/").lower() for p in policy.get("human_owned", [])]


def named_in(text: str, paths: list[str]) -> list[str]:
    """Protected paths the text names, by full path or by file name."""
    low = text.lower().replace("\\", "/")
    return [p for p in paths
            if p in low or re.search(rf"(?<![\w.-]){re.escape(p.rsplit('/', 1)[-1])}(?![\w-])", low)]


# ---------- human-owned documents ----------

def unlock_file(session: str) -> Path:
    return UNLOCKS / (re.sub(r"[^\w.-]", "_", session or "unknown") + ".json")


def on_prompt(event: dict) -> None:
    """Every prompt rewrites the session's unlock: what this prompt names, nothing more."""
    root = repo_root(Path(event.get("cwd") or "."))
    policy = load_policy(root)
    if policy is None:
        return
    words = PASTED.sub(" ", str(event.get("prompt", "")))
    record = {"root": str(root), "paths": named_in(words, protected(policy)),
              "commands": [OWNER_COMMAND] if OWNER_COMMAND in words else [], "at": time.time()}
    UNLOCKS.mkdir(parents=True, exist_ok=True)
    unlock_file(event.get("session_id", "")).write_text(json.dumps(record), encoding="utf-8")


def unlocked(event: dict, root: Path, rel: str, field: str = "paths") -> bool:
    path = unlock_file(event.get("session_id", ""))
    if not path.is_file():
        return False
    record = json.loads(path.read_text(encoding="utf-8"))
    return record.get("root") == str(root) and rel in record.get(field, [])


def refuse_owned(rel: str, how: str) -> None:
    log("BLOCK", HOOK, "human-owned", rel, how)
    block(f"`{rel}` is a human-owned document (.github/agent-policy.json → human_owned). "
          "Agents do not edit it. Write the proposed text in the chat or in a "
          "`docs/*-proposed.md` file for a human to apply; if the owner asks for this "
          "exact edit, her message names the file and this turn is unlocked for it.")


def edited_files(event: dict) -> list[Path]:
    """Files a Claude file tool or a Codex apply_patch is about to change.

    tool_input may arrive as a JSON string or as the bare patch text; reading it
    only as a dict crashed the hook, and a crashed hook blocks nothing (review 28.09).
    """
    tool_input = event.get("tool_input") or {}
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            tool_input = {"command": tool_input}
    if not isinstance(tool_input, dict):
        tool_input = {}
    raw = [file_path(tool_input) or str(tool_input.get("notebook_path", ""))]
    for key in ("command", "input", "patch"):
        raw += PATCH_FILE.findall(str(tool_input.get(key) or ""))
    cwd = Path(event.get("cwd") or ".")
    paths = [windows_path(item) for item in raw if item]
    return [path if path.is_absolute() else cwd / path for path in paths]


def guard_file_tool(event: dict) -> None:
    for target in edited_files(event):
        if UNLOCKS.resolve() in target.resolve().parents:
            block("Unlock records are written only by the prompt hook, from the owner's own words.")
        root = repo_root(target)
        policy = load_policy(root)
        if policy is None:
            continue
        rel = relative(root, target)
        if rel in protected(policy) and not unlocked(event, root, rel):
            refuse_owned(rel, event.get("tool_name", ""))


def guard_owner_commands(event: dict, command: str, root: Path) -> None:
    """The review-round reset is the owner's decision after she found a root cause;
    an agent resetting it would restart the very loop the limit exists to break."""
    spelling = next((s for s in OWNER_SPELLINGS if s in command), None)
    if spelling and not unlocked(event, root, OWNER_COMMAND, "commands"):
        log("BLOCK", HOOK, "owner-command", spelling, command[:200])
        block(f"Resetting review rounds (`{spelling}`) is the owner's call (docs/agent-quality.md: "
              "ESCALATE). Report the ESCALATE and its root cause to her; if she asks for the reset, "
              f"her message names `{OWNER_COMMAND}` and this turn is unlocked for it.")


def patched_paths(command: str, cwd: Path) -> list[str]:
    """Files a `git apply`/`git am` in the command would change, read from the patch:
    the command itself never names them (review 25.09)."""
    found = []
    for match in re.finditer(r"git\s+(?:apply|am)\b([^\n|;&]*)", command):
        for arg in match.group(1).split():
            patch = windows_path(arg)
            patch = patch if patch.is_absolute() else cwd / patch
            if patch.is_file():
                text = patch.read_text(encoding="utf-8", errors="replace")
                found += re.findall(r"^\+\+\+ b/(\S+)", text, re.M)
    return [path.lower() for path in found]


def writes_to(command: str, rel: str) -> bool:
    """A write verb and the file in one command segment, a redirect into it, or open(..., 'w')."""
    name = re.escape(rel.rsplit("/", 1)[-1])
    return bool(re.search(rf"{WRITES}[^\n|;&]*{name}|{name}[^\n|;&]*{WRITES}|{REDIRECT}{name}"
                          rf"|open\([^)]*{name}[^)]*,\s*[\"'][wax]", command, re.I))


def guard_command_writes(event: dict, command: str, cwd: Path, root: Path, policy: dict) -> None:
    if "human-owned-unlocks" in command.lower():
        block("Unlock records are written only by the prompt hook, from the owner's own words.")
    owned = protected(policy)
    targets = [rel for rel in named_in(command, owned) if writes_to(command, rel)]
    targets += [rel for rel in patched_paths(command, cwd) if rel in owned]
    for rel in targets:
        if not unlocked(event, root, rel):
            refuse_owned(rel, command[:200])


# ---------- gh pr create ----------

class _Unmeasured(Exception):
    """The size could not be measured."""


def _utf16_lines(data: bytes) -> int | None:
    """Lines of a UTF-16 text blob; None when the blob is not UTF-16 text. git reads UTF-16 as
    binary (NUL bytes) and numstat gives it 0: a 500-line run.ps1 passed the cap (review 5)."""
    head = data[:64]
    if head[:2] in (b"\xff\xfe", b"\xfe\xff"):
        codec = "utf-16"
    elif len(head) >= 4 and not any(head[1::2]) and all(head[0::2]):
        codec = "utf-16-le"
    elif len(head) >= 4 and not any(head[0::2]) and all(head[1::2]):
        codec = "utf-16-be"
    else:
        return None
    return data.decode(codec, errors="replace").count("\n") + 1


def _numstat_added(text: str, ignore: list[str], binary=None) -> int:
    """Sum of `-z --numstat` output. A binary entry is counted by `binary(name)`; without
    that resolver it leaves the size unmeasured. -z: without it a name is quoted or split on " => ", and
    "иконка.svg" escaped "*.svg", "evil.py => x.svg" read as x.svg (review 2026-12-07)."""
    tokens, total, i = text.split("\0"), 0, 0
    while i < len(tokens):
        token, i = tokens[i], i + 1
        if not token.strip():  # `log` separates commits with empty records
            continue
        parts = token.lstrip("\n").split("\t", 2)
        if len(parts) != 3:
            raise _Unmeasured(f"unreadable numstat record {token[:40]!r}")
        added, _deleted, name = parts
        if not name:  # a rename: old and new names follow as their own tokens
            if i + 1 >= len(tokens):
                raise _Unmeasured("truncated rename record")
            name, i = tokens[i + 1], i + 2
        if any(fnmatch.fnmatch(Path(name).name, pat) for pat in ignore):
            continue
        if added.isdigit():
            total += int(added)
        elif binary is None:
            raise _Unmeasured(f"binary {name!r}")
        else:
            total += binary(name)
    return total


def _binary_counter(root: Path, rev: str, deadline: float):
    """Counts a binary numstat entry at `rev`: UTF-16 text by its lines, other binaries as 0."""
    def count(name: str) -> int:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _Unmeasured("time budget spent")
        out = subprocess.run([*GIT_COUNT, "-C", str(root), "cat-file", "blob", f"{rev}:{name}"],
                             capture_output=True, timeout=remaining, stdin=subprocess.DEVNULL,
                             env=count_env())
        if out.returncode:
            return 0  # gone at rev: nothing added
        return _utf16_lines(out.stdout) or 0
    return count


def _count_overrides(root: Path) -> str | None:
    """What could still change a count: $GIT_DIR/info/attributes, grafts, a shallow history."""
    for rel in ("info/attributes", "info/grafts", "shallow"):
        out = subprocess.run([*GIT_COUNT, "-C", str(root), "rev-parse", "--git-path", rel],
                             capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
                             env=count_env())
        path = Path(out.stdout.strip())
        path = path if path.is_absolute() else root / path
        if out.returncode or (path.is_file() and path.stat().st_size):
            return rel
    return None


GITHUB_URL = re.compile(r"^(?:https://(?:[^@/\s]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
                        r"([\w.-]+/[\w.-]+?)(?:\.git)?/?$", re.I)


def gh_url_slug(url: str) -> str | None:
    """owner/repo when gh would read this URL as a github.com repo, "" for another host or a
    local path, None when it does not parse (the caller refuses). Any scheme, a port, `www.`
    and scp-like `user@host:path` count, as in gh's ghrepo.FromURL (review 22)."""
    url = url.strip()
    if url.lower().startswith("file:") or re.match(r"^(?:[A-Za-z]:)?[/\\]", url):
        return ""
    found = re.match(r"^[A-Za-z][\w.+-]*://(?:[^@/]*@)?([^/:?#]+)(?::\d*)?(/[^?#]*)", url)
    if not found:
        found = re.match(r"^(?:[^@/:]+@)?([^/:]{2,}):(?!//)([^?#]+)$", url)
    if not found:
        return None
    host, path = found.group(1).lower(), found.group(2)
    host = host[4:] if host.startswith("www.") else host
    if host != "github.com":
        return ""
    parts = [part for part in path.split("/") if part]
    if len(parts) < 2:
        return None
    return f"{parts[0]}/{re.sub(r'(?i)[.]git$', '', parts[1])}".lower()


def origin_slug(root: Path) -> str:
    """owner/repo of origin's configured GitHub URL; "" for any other URL. The configured value,
    not `remote get-url`: url.insteadOf may point that at a local repo (review 7)."""
    out = subprocess.run(["git", "-C", str(root), "config", "--get", "remote.origin.url"], capture_output=True,
                         text=True, timeout=30, stdin=subprocess.DEVNULL, env=count_env())
    found = GITHUB_URL.match(out.stdout.strip()) if not out.returncode else None
    if not found:
        return ""
    # gh reads remotes through `git remote -v`, which applies url.insteadOf: a rewrite to
    # another GitHub repo would send the PR there (review 17).
    used = subprocess.run(["git", "-C", str(root), "remote", "get-url", "origin"], capture_output=True,
                          text=True, timeout=30, stdin=subprocess.DEVNULL, env=count_env())
    if used.returncode:
        return ""
    pushed = subprocess.run(["git", "-C", str(root), "remote", "get-url", "--push", "--all", "origin"],
                            capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, env=count_env())
    if pushed.returncode:
        return ""
    # gh also takes origin's push URL (pushurl, pushInsteadOf) when the fetch URL is not GitHub.
    for url in [used.stdout.strip(), *pushed.stdout.split()]:
        rewritten = gh_url_slug(url)
        if rewritten is None or (rewritten and rewritten != found.group(1).lower()):
            return ""
    return found.group(1).lower()


def github_ref(root: Path, slug: str, branch: str, deadline: float) -> str:
    """The commit GitHub itself holds for the branch: a local or forged remote cannot answer."""
    gh = shutil.which("gh") or "gh"
    oid = _run([gh, "api", f"repos/{slug}/git/ref/heads/{branch}", "--jq", ".object.sha"],
               root, deadline).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", oid):
        raise _Unmeasured(f"no commit for {slug}:{branch}")
    return oid


def _base_is_live(root: Path, base: str, deadline: float) -> bool:
    """origin/{base} is a local ref an earlier command can point at HEAD (review 6), and origin
    itself can be a local repo (review 7): it counts only when it equals the branch on GitHub."""
    slug = origin_slug(root)
    local = subprocess.run([*GIT_COUNT, "-C", str(root), "rev-parse", "--verify", "-q", f"origin/{base}^{{commit}}"],
                           capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, env=count_env())
    return bool(slug) and not local.returncode and github_ref(root, slug, base, deadline) == local.stdout.strip()


def _head_is_pushed(root: Path, deadline: float) -> bool:
    """The PR opens the branch as GitHub holds it: the measured HEAD must be that commit."""
    branch = _run(["git", "branch", "--show-current"], root, deadline).strip()
    head = _run(["git", "rev-parse", "HEAD"], root, deadline).strip()
    slug = origin_slug(root)
    return bool(branch and slug) and github_ref(root, slug, branch, deadline) == head


def _targets_origin(root: Path, args: list[str]) -> bool:
    """The size is measured against origin; a PR into another repo (-R, upstream, a gh default)
    would carry commits origin already has (review 6)."""
    remotes = subprocess.run(["git", "-C", str(root), "remote"], capture_output=True, text=True,
                             timeout=30, stdin=subprocess.DEVNULL, env=count_env())
    slug = origin_slug(root)
    repo = _arg(args, "--repo", "-R") or os.environ.get("GH_REPO")
    resolved = subprocess.run(["git", "-C", str(root), "config", "--get-regexp", r"^remote\..*\.gh-resolved$"],
                              capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, env=count_env())
    if remotes.returncode or not slug or any(line.split()[-1:] != ["base"] or not line.startswith("remote.origin.")
                                             for line in resolved.stdout.splitlines()):
        return False
    # gh resolves OWNER/REPO and every API call against GH_HOST: another host is another server
    # even when the slug matches (review 18).
    if os.environ.get("GH_HOST", "github.com").strip().lower() != "github.com":
        return False
    # The hook reads config with GIT_* stripped; gh inherits them, so a session-level GIT_DIR or
    # GIT_CONFIG_* would steer gh's remotes and @{push} away from what was read (review 19).
    if any(k.upper() in GIT_STEERING or k.upper().startswith("GIT_CONFIG") for k in os.environ):
        return False
    if repo:
        return _repo_is(repo, slug)
    return remotes.stdout.split() == ["origin"]


def added_lines(root: Path, base: str, ignore: list[str]) -> int | None:
    """None: not measured (the caller refuses rather than passing an unmeasured PR)."""
    deadline = time.monotonic() + 60
    try:
        if _count_overrides(root) or not _base_is_live(root, base, deadline) or not _head_is_pushed(root, deadline):
            return None
        out = subprocess.run([*GIT_COUNT, "-C", str(root), "diff", "-z", "--numstat", f"origin/{base}...HEAD"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
                             stdin=subprocess.DEVNULL, env=count_env())
        if out.returncode:
            return None
        return _numstat_added(out.stdout, ignore, _binary_counter(root, "HEAD", deadline))
    except (_Unmeasured, OSError, subprocess.SubprocessError):  # a timeout must not let the PR through
        return None


def _arg(args: list[str], *names: str) -> str | None:
    """The flag's value as gh reads it: a repeated flag takes its last value (pflag).
    Taking the first let `--head small --head big` measure small (review 5). Only flag positions
    are read: in `--title -Hsmall` the -Hsmall is the title's value, not a head (review 15)."""
    value, i = None, 0
    while i < len(args):
        arg = args[i]
        if arg in names and i + 1 < len(args):
            value, i = args[i + 1], i + 2
            continue
        for name in names:
            if name.startswith("--") and arg.startswith(name + "="):
                value = arg.split("=", 1)[1]
            elif not name.startswith("--") and arg.startswith(name) and len(arg) > len(name):
                value = arg[len(name):]  # -Hbranch
        takes_value = ((arg in _PR_LONG and arg not in _PR_LONG_BOOL)
                       or (arg in _PR_SHORT and arg not in _PR_SHORT_BOOL))
        i += 2 if takes_value else 1
    return value


def gh_default_base(root: Path, branch: str, slug: str) -> str | None:
    """The base `gh pr create` takes without --base: the branch's gh-merge-base, else the
    repository's default branch as GitHub reports it (gh reads the API; `ls-remote origin` follows
    url.insteadOf to whatever origin points at, review 19). None = not read (the caller refuses)."""
    def git(*argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(root), *argv], capture_output=True, text=True,
                              timeout=30, stdin=subprocess.DEVNULL, env=count_env())
    try:
        merge_base = git("config", "--get", f"branch.{branch}.gh-merge-base")
        if merge_base.returncode == 0 and merge_base.stdout.strip():
            return merge_base.stdout.strip()
        if not slug:
            return None
        api = subprocess.run([shutil.which("gh") or "gh", "api", f"repos/{slug}", "--jq", ".default_branch"],
                             cwd=str(root), capture_output=True, text=True, timeout=60,
                             stdin=subprocess.DEVNULL, env=count_env())
    except (OSError, subprocess.SubprocessError):
        return None
    name = api.stdout.strip()
    return name if api.returncode == 0 and re.fullmatch(r"[\w./-]+", name) else None


def gh_default_head_is(root: Path, branch: str) -> bool:
    """Without --head gh opens the PR from `<branch>@{push}` (push.default=upstream, pushRemote,
    remote.pushDefault, push refspecs), not always from the checked-out name (review 17,
    gh pr/shared/find_refs_resolution.go). True only when that is origin/<branch>."""
    def git(*argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(root), *argv], capture_output=True, text=True,
                              timeout=30, stdin=subprocess.DEVNULL, env=count_env())
    try:
        for key in (f"branch.{branch}.pushRemote", "remote.pushDefault"):
            value = git("config", "--get", key)
            if value.returncode == 0 and value.stdout.strip() != "origin":
                return False
        if git("config", "--get-all", "remote.origin.push").stdout.strip():
            return False
        # A branch whose remote is a URL or a remote without tracking refs makes @{push} fail;
        # gh then opens from that remote, another repo than measured (review 18).
        remote = git("config", "--get", f"branch.{branch}.remote")
        if remote.returncode == 0 and remote.stdout.strip() != "origin":
            return False
        target = git("rev-parse", "--symbolic-full-name", f"{branch}@{{push}}")
        if target.returncode == 0:
            return target.stdout.strip() == f"refs/remotes/origin/{branch}"
        # gh falls back to the local name; only push.default upstream/tracking takes the merge ref.
        if git("config", "--get", "push.default").stdout.strip().lower() not in ("upstream", "tracking"):
            return True
        merge = git("config", "--get", f"branch.{branch}.merge").stdout.strip()
        return merge in ("", f"refs/heads/{branch}")
    except (OSError, subprocess.SubprocessError):
        return False


def _run(argv: list[str], root: Path, deadline: float) -> str:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _Unmeasured("time budget spent")
    if argv[0] == "git":
        argv = [*GIT_COUNT, *argv[1:]]
    out = subprocess.run(argv, cwd=str(root), capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=remaining, stdin=subprocess.DEVNULL,
                         env=count_env())
    # A partial clone lacking a blob still exits 0 from `log --remerge-diff`: any fatal/error
    # line means part of the train went unmeasured.
    if out.returncode or re.search(r"(?m)^(?:fatal|error):", out.stderr or ""):
        raise _Unmeasured(f"{argv[:3]} exited {out.returncode}")
    return out.stdout


def _repo_is(repo: str, slug: str) -> bool:
    """`-R`/GH_REPO names origin: OWNER/REPO, or with github.com. Another host prefix
    (`ghe.example.com/owner/repo`) is another server even when owner/repo match (review 17)."""
    found = re.fullmatch(r"(?:(?:https://)?github\.com/)?([^/\s:]+/[^/\s:]+?)(?:\.git)?/?", repo.strip(), re.I)
    return bool(found) and found.group(1).lower() == slug


def _present(root: Path, oid: str, deadline: float) -> bool:
    try:
        _run(["git", "-C", str(root), "cat-file", "-e", f"{oid}^{{commit}}"], root, deadline)
        return True
    except _Unmeasured:
        return False


def _credited_heads(root: Path, slug: str, base: str, cap: int, ignore: list[str],
                    deadline: float) -> list[str]:
    """Heads of open, non-draft PRs whose content was reviewable as one PR.

    A PR earns credit when its diff, counted here rather than taken from GitHub, is within
    the cap: from its parent's head if it is stacked on a credited PR, otherwise from the
    train's base. GitHub's own count is against the PR's base branch, so a 1-line PR stacked
    on an unreviewed branch would credit that whole branch (review 2026-12-07)."""
    gh = shutil.which("gh") or "gh"
    listing = json.loads(_run([gh, "pr", "list", "-R", slug, "--state", "open", "--limit", "300",
                               "--json", "headRefOid,headRefName,baseRefName,isDraft"],
                              root, deadline) or "[]")
    prs = [pr for pr in listing if pr.get("isDraft") is False
           and re.fullmatch(r"[0-9a-f]{40}", str(pr.get("headRefOid")))
           and isinstance(pr.get("headRefName"), str) and isinstance(pr.get("baseRefName"), str)]
    credited: dict[str, str] = {}  # head branch -> head oid
    progress = True
    while progress:
        progress = False
        for pr in prs:
            if pr["headRefName"] in credited:
                continue
            # Stacked on a credited PR: only its own step counts. On anything else (the base,
            # a merged or an unreviewed branch) it is measured whole against the base.
            parent = credited.get(pr["baseRefName"], f"origin/{base}")
            if not _present(root, pr["headRefOid"], deadline):
                continue
            diff = _run(["git", "-C", str(root), "diff", "-z", "--numstat", f"{parent}...{pr['headRefOid']}"],
                        root, deadline)
            if _numstat_added(diff, ignore, _binary_counter(root, pr["headRefOid"], deadline)) <= cap:
                credited[pr["headRefName"]] = pr["headRefOid"]
                progress = True
    return list(credited.values())


def _glue(root: Path, base: str, args: list[str], cap: int, ignore: list[str]) -> int | None:
    deadline = time.monotonic() + TRAIN_BUDGET
    git = ["git", "-C", str(root)]
    branch = _run([*git, "branch", "--show-current"], root, deadline).strip()
    head = _arg(args, "--head", "-H") or branch
    if not branch.startswith("train/") or head != branch:
        return None  # `owner:train/x` or a --head other than the checked-out branch
    local = _run([*git, "rev-parse", "HEAD"], root, deadline).strip()
    slug = origin_slug(root)
    if not slug or github_ref(root, slug, branch, deadline) != local:
        return None  # what is measured must be what the PR will show, read from GitHub
    repo = _arg(args, "--repo", "-R") or os.environ.get("GH_REPO")
    if not slug or (repo and not _repo_is(repo, slug)):
        return None
    # Without -R, gh may pick another remote (upstream, `gh repo set-default`): credit read
    # from origin's PRs would then vouch for a PR in another repo (review 5).
    if not repo and _run([*git, "remote"], root, deadline).split() != ["origin"]:
        return None
    if _count_overrides(root):
        return None
    heads = _credited_heads(root, slug, base, cap, ignore, deadline)
    rev = _run([*git, "rev-list", "--parents", f"origin/{base}..HEAD", *["^" + h for h in heads]],
               root, deadline)
    commits = [line.split() for line in rev.splitlines() if line.strip()]
    if any(len(c) > 3 for c in commits):
        return None  # git skips --remerge-diff for octopus merges: unmeasurable
    if not commits:
        return 0
    # Credit is for a PR's content, which enters only through its head. Merging an older
    # commit of a credited PR (500 lines added, later deleted by the head) would bring
    # content no review saw (review 2026-12-07): every edge from the train into credited
    # history must land exactly on a credited head.
    glue = {c[0] for c in commits}
    ahead = set(_run([*git, "rev-list", f"origin/{base}..HEAD"], root, deadline).split())
    if any(p in ahead and p not in glue and p not in heads for c in commits for p in c[1:]):
        return None
    shown = _run([*git, "log", "-z", "--root", "--no-walk=unsorted", "--remerge-diff", "--numstat", "--format=",
                  *[c[0] for c in commits]], root, deadline)
    return _numstat_added(shown, ignore)


def train_glue_lines(root: Path, base: str, args: list[str], cap: int,
                     ignore: list[str]) -> int | None:
    """Lines a `train/*` PR adds beyond the open PRs it merges; None = not a train or unmeasured.

    Owner 2026-12-07 («пиары сливай, чтобы быстрее шли»): a train of already-open PRs is
    measured by what was not reviewed in those PRs: the train's own commits plus each
    merge's conflict resolution (`--remerge-diff`, the change against git's automatic merge).
    Credit rules: _credited_heads.
    Accepted limits: credit means "open as its own PR", not "approved": N PRs of cap lines
    each can ride one train, each visible in the PR list (the owner's repos have no approving
    reviewers to require). A small PR opened outside this hook (web, `gh api`) still earns
    credit. Pushes to the train after `gh pr create` are not gated here (safe_merge checks
    CI on the final head). Any error or overrun returns None: the plain cap applies.
    """
    try:
        return _glue(root, base, args, cap, ignore)
    except Exception:  # noqa: BLE001 - fail closed: an unmeasured train gets the plain cap
        return None


_PR_SHORT_BOOL = {"-d", "-e", "-f", "-w"}
_PR_SHORT = _PR_SHORT_BOOL | {"-a", "-B", "-b", "-F", "-H", "-l", "-m", "-p", "-r", "-T", "-t", "-R"}
_PR_LONG_BOOL = {"--draft", "--dry-run", "--editor", "--fill", "--fill-first", "--fill-verbose",
                 "--no-maintainer-edit", "--web"}
_PR_LONG = _PR_LONG_BOOL | {"--assignee", "--base", "--body", "--body-file", "--head", "--label",
                            "--milestone", "--project", "--recover", "--reviewer", "--template",
                            "--title", "--repo"}
_WORD_END = " \t;&|\n<>"


_BARE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._/:=+-")
# PowerShell reads these as quotes, even inside a '...' or "..." string (review 12).
_SMART_QUOTES = re.compile("[\u2018-\u201f]")


# bash, PowerShell and cmd all keep reading arguments after a redirection (review 13: `> o --head big`).
# Stream numbers 1-6 only: PowerShell passes `7>o` to the program as a word (review 14). `*>` is a
# glob in bash, so it is refused.
# No `&>`: in PowerShell 7 the & sends gh to the background (review 16); write `>f 2>&1`.
_REDIRECT = re.compile(r"[1-6]?(?:>>|>\||>|<)(?:&(?:[0-9]|-))?")
# A pipeline runs its commands at the same time: `gh pr create | git switch big` races the measured
# branch (review 14 for `&`). Only these readers may follow the pipe.
_PIPE_READERS = frozenset({"tee", "head", "tail", "cat", "grep", "findstr", "more", "out-file",
                           "out-null", "out-string", "tee-object", "select-object", "write-output"})


def _literal_word(text: str, i: int) -> tuple[str, int] | None:
    """One word starting at i, by the allowlist of literal_args; None = refuse."""
    n, word = len(text), ""
    while i < n and text[i] not in _WORD_END:
        c = text[i]
        if c in "'\"":
            if word and not word.endswith("="):
                return None
            end = text.find(c, i + 1)
            if end < 0:
                return None
            inner = text[i + 1:end]
            if c == '"' and re.search(r'[$`]|\\(?:[\\"\n$`]|$)', inner):
                return None
            if c == "'" and ('"' in inner or inner.endswith("\\")):
                return None  # PowerShell 5.1 passes 'x\" --head big' as several words (review 20)
            word, i = word + inner, end + 1
            if i < n and text[i] not in _WORD_END:
                return None  # 'x'--head is two words in PowerShell, one in bash
        elif (c == "\\" and re.fullmatch(r"[A-Za-z]:(?:[^\\]*\\)*[^\\]*", word)
              and i + 1 < n and re.match(r"[A-Za-z0-9._-]", text[i + 1])):
            word, i = word + "/", i + 1  # a Windows path separator, not an escape
        elif c in _BARE:
            word, i = word + c, i + 1
        else:
            return None  # @ included: a bare @name is a PowerShell splat (review 13); quote '@me'
    if not word:
        return None  # Windows PowerShell 5.1 drops '' and "": `-t '' -t --head=big` (review 17)
    if i < n and text[i] in "<>":
        return None  # `a7>o`: bash splits it into a word and a redirection, PowerShell may not
    return word, i


def literal_args(text: str) -> list[str] | None:
    """The words up to the end of the command, redirections skipped, or None unless bash,
    PowerShell and cmd would all pass them to gh exactly as read here. Review 12 showed that
    refusing known-dangerous characters loses (escapes before ;, smart quotes, Unicode spaces,
    'x'--head), so this is an allowlist. Outside quotes: ASCII letters, digits and . _ / : = + -,
    and a Windows path backslash followed by a word character (D:\\x). A quote opens only at the
    start of a word or right after =, and its closing quote must end the word. Inside "...": no
    $, ` or escaping backslash. A redirection (`>f`, `2>&1`, `&>f`, `<f`) is skipped together
    with its target and reading goes on. Smart quotes anywhere refuse the whole command."""
    if _SMART_QUOTES.search(text):
        return None
    words: list[str] = []
    i, n = 0, len(text)
    while True:
        while i < n and text[i] in " \t":
            i += 1
        redirect = _REDIRECT.match(text, i)
        if redirect:
            i = redirect.end()
            if "&" in redirect.group().lstrip("&"):
                if i < n and text[i] not in _WORD_END:
                    return None  # `>&2-H`: bash writes to the file 2-H (review 14)
                continue  # 2>&1, >&2, 3>&-: no target word
            while i < n and text[i] in " \t":
                i += 1
            if re.match(r"\$null(?![^" + re.escape(_WORD_END) + "])", text[i:], re.I):
                i += 5  # PowerShell's discard; in bash an empty target fails before gh runs
                continue
            target = _literal_word(text, i)
            if target is None or not target[0]:
                return None
            i = target[1]
            continue
        if i < n and text[i] == "&" and text[i:i + 2] != "&&":
            return None  # `gh pr create & git switch big`: runs in the background (review 14)
        if i < n and text[i] == "|" and text[i:i + 2] != "||":
            reader = re.match(r"\|\s*([A-Za-z-]+)", text[i:])
            if not reader or reader.group(1).lower() not in _PIPE_READERS:
                return None
            # The reader's own words obey the same rules, so `| cat & git switch big` is refused (review 15).
            return words if literal_args(text[i + reader.end():]) is not None else None
        if i >= n or text[i] in _WORD_END or text[i] == "#":
            return words
        parsed = _literal_word(text, i)
        if parsed is None:
            return None
        word, i = parsed
        words.append(word)


def pr_create_args(text: str) -> list[str] | None:
    """`gh pr create`'s arguments when each is a known flag written on its own; else None.
    gh reads `-dHbig` as -d -H big, so a short flag must stand alone and take its value apart."""
    args = literal_args(text)
    if args is None:
        return None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("--"):
            key = arg.split("=", 1)[0]
            if key not in _PR_LONG or arg.endswith("="):
                return None
            step = 1 if "=" in arg or key in _PR_LONG_BOOL else 2
        elif arg in _PR_SHORT:
            step = 1 if arg in _PR_SHORT_BOOL else 2
        else:
            return None  # gh pr create takes no positional argument
        if i + step > len(args):
            return None
        i += step
    return args


def pr_body(args: list[str], root: Path) -> str | None:
    for i, arg in enumerate(args):
        if arg in ("--body-file", "-F") and i + 1 < len(args):
            path = windows_path(args[i + 1])
            path = path if path.is_absolute() else root / path
            return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        if arg in ("--body", "-b") and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(("--body=", "--body-file=")):
            key, value = arg.split("=", 1)
            if key == "--body":
                return value
            path = windows_path(value)
            path = path if path.is_absolute() else root / path
            return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    return None


def sections(body: str) -> dict[str, list[str]]:
    """`#`/`##` heading -> its lines, comments and blanks dropped.
    Same rule as the repo's scripts/quality_gates.py (sections / missing_sections)."""
    text = re.sub(r"<!--.*?-->", "", body, flags=re.S)
    found: dict[str, list[str]] = {}
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        if re.match(r"#{1,2}\s", line):
            current = line
            found[current] = []
        elif current is not None and line:
            found[current].append(line)
    return found


def unfilled(body: str, required: list[str], template: str) -> list[str]:
    """Required sections absent or holding only the template's own lines: the untouched
    template passed `gh pr create` (review 25.09)."""
    have = sections(body)
    stock = {line for lines in sections(template).values() for line in lines}
    missing = []
    for section in required:
        heading = next((h for h in have if h.startswith(section)), None)
        if heading is None:
            missing.append(section)
        elif all(line in stock for line in have[heading]):
            missing.append(f"{section} (empty)")
    return missing


def pr_gate(command: str, root: Path, policy: dict) -> None:
    shape = gh_shape_problem(command)
    if shape:
        log("BLOCK", HOOK, "pr-create", "gh shape", command[:200])
        block(f"{shape}. In this repository gh runs with plain words only, so the PR size check "
              "can read what it does.")
    found = PR_CREATE.search(command)
    loose = PR_CREATE_LOOSE.findall(_plain(command))
    if not found and not loose:
        return
    calls = PR_CREATE_CALL.findall(command)
    if not found or len(loose) != len(calls):
        log("BLOCK", HOOK, "pr-create", "disguised", command[:200])
        block("Write `gh pr create` plainly, without quotes, escapes or `$(...)` around `gh`, `pr` "
              "or `create`: its arguments are read from the command text.")
    # The size is measured on the repo and branch as they are now. Anything run before
    # `gh pr create` in the same command (git switch, a second create) changes what the PR
    # opens from after this check (review 5). Only a leading `cd <repo> &&` is resolved.
    before = command[:found.start("gh")]
    lead = CD_PREFIX.match(before)
    before = before[lead.end():] if lead else before
    if before.strip() or len(calls) > 1:
        log("BLOCK", HOOK, "pr-create", "not alone", command[:200])
        block("Run `gh pr create` as its own command (a leading `cd <repo> &&` is allowed): "
              "its size is measured on the branch checked out now.")
    # POSIX shlex drops an unquoted backslash, so an unquoted Windows path such as
    # --body-file D:\tmp\pr.md became "D:tmppr.md", was not found, and a filled
    # description was refused as missing (2026-10-23). Read such backslashes as path separators.
    args = pr_create_args(found.group(2) + " " + found.group(3))
    if args is None:
        log("BLOCK", HOOK, "pr-create", "args not literal", command[:200])
        block("Write `gh pr create`'s flags as plain literal words: each a flag gh pr create knows, "
              "short flags alone (`-d -H x`, not `-dHx`), values plain or in quotes without $, ` or \\, "
              "nothing the shell expands ($(), {a,b}, globs, escapes), `'@me'` and values with commas quoted, no `&`, "
              "a pipe only into tee/head/tail/grep/Tee-Object, redirections as `>f` or `2>&1`.")
    problems = []
    base = _arg(args, "--base", "-B") or policy.get("base_branch", "master")
    cap = int(policy.get("pr_max_added_lines", 2000))
    head = _arg(args, "--head", "-H")
    current = subprocess.run(["git", "-C", str(root), "branch", "--show-current"], capture_output=True,
                             text=True, timeout=30, stdin=subprocess.DEVNULL).stdout.strip()
    size = added_lines(root, base, policy.get("pr_size_ignore", [])) if _targets_origin(root, args) else None
    if head is not None and head != current:
        # The size is measured on the checked-out HEAD: a PR of another branch went unmeasured.
        problems.append(f"--head {head} is not the checked-out branch {current or '(detached)'}: "
                        "open the PR from that branch")
    elif head is None and not gh_default_head_is(root, current):
        problems.append(f"without --head gh would open it from the branch's push target, not {current}: "
                        f"pass --head {current} or push {current} to origin under its own name")
    elif _arg(args, "--base", "-B") is None and (gh_base := gh_default_base(root, current, origin_slug(root))) != base:
        # Without --base gh takes branch.<b>.gh-merge-base, then the default branch (review 16).
        problems.append(f"gh would open it against {gh_base or 'a base it reads from GitHub'}, the size "
                        f"is measured against {base}: pass --base {base}")
    elif size is None:
        problems.append(f"its size could not be measured against origin/{base}: push the branch "
                        "(GitHub must hold the checked-out HEAD), fetch the base, "
                        "open the PR from a full, unshallow clone whose only remote is origin "
                        "(or pass -R equal to origin)")
    elif size > cap:
        glue = train_glue_lines(root, base, args, cap, policy.get("pr_size_ignore", []))
        if glue is not None and glue <= cap:
            log("ALLOW", HOOK, "pr-train", f"{size} lines, {glue} beyond open PRs", command[:200])
        elif glue is not None:
            problems.append(f"this train adds {glue} lines beyond the open PRs it merges, "
                            f"the cap is {cap}")
        else:
            problems.append(f"it adds {size} lines, the cap is {cap}: split it into reviewable PRs")
    body = pr_body(args, root)
    required = policy.get("pr_required_sections", [])
    if body is None:
        problems.append("no description: pass --body-file written from "
                        ".github/pull_request_template.md")
    else:
        template_path = root / ".github" / "pull_request_template.md"
        template = template_path.read_text(encoding="utf-8") if template_path.is_file() else ""
        missing = unfilled(body, required, template)
        if missing:
            problems.append("the description lacks " + ", ".join(missing))
    if problems:
        log("BLOCK", HOOK, "pr-create", "; ".join(problems), command[:200])
        block("This PR does not meet .github/agent-policy.json: " + "; ".join(problems) + ".")


# ---------- widget tests ----------

def widget_test_gate(command: str, cwd: Path, root: Path, policy: dict) -> None:
    paths = [p.replace("\\", "/").lower() for p in policy.get("widget_test_paths", [])]
    if not paths or not TEST_RUN.search(command):
        return
    low = command.lower().replace("\\", "/")
    if "ci_local.py" in low or "hidden_run.py" in low:
        return
    inside = relative(root, cwd) or ""
    hit = next((p for p in paths if p.rsplit("/", 1)[-1] in low
                or inside == p or inside.startswith(p + "/")), None)
    if hit:
        log("BLOCK", HOOK, "widget-tests-visible", hit, command[:200])
        block(f"Widget tests run bare open real windows on the owner's screen. Run them on "
              f"the hidden desktop: `python scripts/ci_local.py --job widgets`, or one test: "
              f"`python scripts/hidden_run.py --cwd {hit} -- <python> -m unittest <test>`.")


# ---------- commit checks ----------

# git global options that take a value (`git -C dir commit`, `git -c k=v commit`)
GIT_GLOBAL_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path", "--config-env"}
# commit options whose value is the next token (or the rest of a short cluster)
COMMIT_VALUE_LONG = {"--message", "--file", "--author", "--date", "--reuse-message", "--reedit-message",
                     "--fixup", "--squash", "--template", "--cleanup", "--trailer", "--pathspec-from-file"}
COMMIT_VALUE_SHORT = set("mFCct")
# A shell handed the commit as a string still commits (PROBLEMS.md 2026-09-26 14:40).
INNER_SHELLS = {"bash", "sh", "zsh", "dash"}
# git never lets an alias shadow a built-in, so these need no alias lookup.
GIT_BUILTINS = {"add", "status", "log", "diff", "push", "pull", "fetch", "checkout", "switch", "branch",
                "show", "rev-parse", "config", "worktree", "stash", "merge", "rebase", "reset", "tag",
                "clone", "init", "remote", "commit-tree", "ls-files", "restore", "rm", "mv",
                "cherry-pick", "blame", "grep", "revert"}


def _git_alias(repo: Path | None, name: str) -> str | None:
    """The definition of `alias.<name>` as git would read it in `repo`, or None."""
    if repo is None or name in GIT_BUILTINS or not re.fullmatch(r"[\w.-]+", name):
        return None
    try:
        result = subprocess.run(["git", "-C", str(repo), "config", "--get", f"alias.{name}"],
                                capture_output=True, text=True, timeout=10,
                                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _inner_payload(seg: list[str]) -> str | None:
    """`bash [-x|--norc|-o opt] -c '<cmd>'` / `powershell -Command <cmd>`: the command string, else None."""
    name = Path(seg[0]).name.lower().removesuffix(".exe") if seg else ""
    if name in INNER_SHELLS:
        k, has_c = 1, False
        while k < len(seg) and seg[k][:1] in "-+" and len(seg[k]) > 1:
            if seg[k] in {"-o", "+o", "-O", "+O"}:
                k += 1                      # the option name is the next token
            elif not seg[k].startswith("--") and "c" in seg[k][1:]:
                has_c = True                # -c, -ce, -xc
            k += 1
        return seg[k] if has_c and k < len(seg) else None
    if name in {"powershell", "pwsh"}:
        for k, tok in enumerate(seg[1:], start=1):
            if tok.lower() in {"-c", "-command"}:
                return " ".join(seg[k + 1:]) or None
    return None
# Total time the checks may take; the hook entry's own timeout in settings.json is above it.
COMMIT_CHECK_BUDGET = 240


def _drop_redirections(seg: list[str]) -> list[str]:
    """Remove `2>&1`, `>out`, and a bare `>` / `>>` / `<` together with its target."""
    out, skip = [], False
    for tok in seg:
        if skip:
            skip = False
            continue
        if tok in ("(", ")"):
            continue
        m = re.match(r"^\d*(?:>>?|<)(&\d+)?(.*)$", tok)
        if m:
            skip = not m.group(1) and not m.group(2)  # bare operator: its target is the next token
            continue
        out.append(tok)
    return out


VAR_REF = re.compile(r"\$\{(\w+)\}|\$((?:env:)?\w+)")
PS_ASSIGN = re.compile(r"^\$(\w+)=(.+)$")
SH_ASSIGN = re.compile(r"^(\w+)=(.*)$")


def _expand(text: str, assigned: dict[str, str | None]) -> str | None:
    """`$r` / `${r}` replaced by a literal assigned earlier in the same command;
    None when any reference stays unknown (an env var, a subshell, a loop)."""
    unknown = False

    def sub(m: re.Match) -> str:
        nonlocal unknown
        value = assigned.get(m.group(1) or m.group(2))
        if value is None:
            unknown = True
            return ""
        return value

    out = VAR_REF.sub(sub, text)
    return None if unknown else out


def _record_assignment(seg: list[str], assigned: dict[str, str | None]) -> bool:
    """`$r='C:/x'`, `$r = "C:/x"` (PowerShell) or a bare `r=/c/x` (sh) segment."""
    if len(seg) == 3 and seg[1] == "=" and re.match(r"^\$\w+$", seg[0]):
        assigned[seg[0][1:]] = _expand(seg[2], assigned)
        return True
    if len(seg) == 1 and PS_ASSIGN.match(seg[0]):
        name, value = PS_ASSIGN.match(seg[0]).groups()
        assigned[name] = _expand(value, assigned)
        return True
    if seg and all(SH_ASSIGN.match(tok) for tok in seg):  # `VAR=x git ...` is an env prefix, not this
        for tok in seg:
            name, value = SH_ASSIGN.match(tok).groups()
            assigned[name] = _expand(value, assigned)
        return True
    return False


def _step(base: Path | None, raw: str, assigned: dict[str, str | None]) -> Path | None:
    text = _expand(raw, assigned)
    if text is None:
        return None
    step = windows_path(text)
    if step.is_absolute():
        return step
    return None if base is None else base / step


def commit_invocations(command: str, cwd: Path) -> list[tuple[Path | None, bool]]:
    """(target dir, records the working tree?) for every `git ... commit` in the command.

    Tokens, not a regex over raw text (review 2026-09-26): quoted text never counts,
    global options are skipped generically, `-C dir` retargets the repo, and
    `-a` / `--all` / `-i` / `-o` / a pathspec mean git records the working tree.
    `--dry-run` records nothing.

    A variable in `-C` / `cd` resolves through an assignment earlier in the same
    command (2026-10-04: `$r='...claude-code-private'; git -C $r commit` was judged
    as a relative dir `$r` under the session cwd, so another repo's 38 C++ functions
    blocked it). A reference that does not resolve gives target None: unknown,
    never the cwd's repo.
    """
    # posix shlex eats Windows backslashes; a newline separates commands like `;` (review round 2)
    lex = shlex.shlex(command.replace("\\", "/").replace("\r", ""), posix=True,
                      punctuation_chars=";&|\n")
    lex.whitespace_split = True
    lex.whitespace = " \t"
    try:
        tokens = list(lex)
    except ValueError:
        return []
    segments, seg = [], []
    for tok in tokens:
        if tok and set(tok) <= set(";&|\n"):
            segments.append(seg)
            seg = []
        else:
            seg.append(tok)
    segments.append(seg)
    found = []
    here: Path | None = cwd
    assigned: dict[str, str | None] = {}
    for seg in segments:
        seg = _drop_redirections(seg)
        if _record_assignment(seg, assigned):
            continue
        while seg and (seg[0] in {"env", "time", "command", "nohup"} or re.match(r"^\w+=", seg[0])):
            seg = seg[1:]
        if seg and seg[0].lower() in {"cd", "set-location", "pushd"} and len(seg) > 1:
            here = _step(here, seg[1], assigned)
            continue
        payload = _inner_payload(seg)
        if payload is not None:
            inner = commit_invocations(payload, here if here is not None else cwd)
            found += inner if here is not None else [(None, worktree) for _, worktree in inner]
            continue
        if not seg or Path(seg[0]).name.lower() not in {"git", "git.exe"}:
            continue
        target, i = here, 1
        while i < len(seg) and seg[i].startswith("-"):
            opt = seg[i].split("=", 1)[0]
            if opt in GIT_GLOBAL_VALUE and "=" not in seg[i]:
                if opt == "-C" and i + 1 < len(seg):
                    target = _step(target, seg[i + 1], assigned)
                i += 2
            else:
                i += 1
        if i >= len(seg):
            continue
        args = seg[i + 1:]
        if seg[i] != "commit":
            alias = _git_alias(target, seg[i])
            if alias is None:
                continue
            if alias.startswith("!"):
                found += commit_invocations(" ".join([alias[1:], *args]), target)
                continue
            words = alias.split()
            if words[:1] != ["commit"]:
                continue
            args = words[1:] + args
        if "--dry-run" in args:
            continue
        worktree, j = False, 0
        while j < len(args):
            a = args[j]
            if a == "--":
                worktree = worktree or j + 1 < len(args)
                break
            if a.startswith("--"):
                name = a.split("=", 1)[0]
                if name in {"--all", "--include", "--only"}:
                    worktree = True
                if name in COMMIT_VALUE_LONG and "=" not in a:
                    j += 1
            elif a.startswith("-") and len(a) > 1:
                for k, ch in enumerate(a[1:]):
                    if ch in "aio":
                        worktree = True
                    if ch in COMMIT_VALUE_SHORT:
                        if k == len(a) - 2:
                            j += 1  # value is the next token
                        break      # value is the rest of this cluster
            else:
                worktree = True  # a pathspec: git commits those files from the working tree
            j += 1
        found.append((target, worktree))
    return found


def commit_gate(command: str, cwd: Path) -> None:
    """Run the target repo's `commit_checks` on exactly what this commit records.

    Adopted 2026-09-26 (the same CTO post: the hardest checks sit at commit time,
    so slop is seen before review, not after). `--staged` judges the index; when
    git records the working tree (-a, -i, -o, pathspec) the check gets
    `--base HEAD` instead. Any non-zero exit blocks, including 2 (tool missing):
    a check that could not run is not a pass.
    """
    deadline = time.monotonic() + COMMIT_CHECK_BUDGET
    for target, worktree in commit_invocations(command, cwd):
        if target is None:
            log("BLOCK", HOOK, "commit-target-unknown", "unresolved -C/cd target", command[:200])
            block("Cannot tell which repository this `git commit` targets: its `-C` / `cd` path "
                  "uses a variable this command does not assign. Write the path literally, or "
                  "assign it in the same command (`$r='C:/repo'; git -C $r commit ...`), so the "
                  "right repo's commit checks run; a check on a guessed repo is not a pass.")
        root = repo_root(target)
        policy = load_policy(root)
        checks = (policy or {}).get("commit_checks") or []
        for check in checks:
            _run_commit_check(check, root, worktree, deadline)


def _run_commit_check(check: list[str], root: Path, worktree: bool, deadline: float) -> None:
    argv = [sys.executable if part == "python" else part for part in check]
    if worktree and "--staged" in argv:
        at = argv.index("--staged")
        argv[at:at + 1] = ["--base", "HEAD"]  # the working tree is what gets recorded
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        block(f"Commit checks exceeded {COMMIT_CHECK_BUDGET}s before `{' '.join(check)}` ran; "
              "a check that did not run is not a pass.")
    try:
        result = subprocess.run(argv, cwd=str(root), capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=remaining,
                                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as err:
        log("BLOCK", HOOK, "commit-check-error", " ".join(check), repr(err)[:200])
        block(f"Commit check `{' '.join(check)}` could not run ({err!r}); "
              "a check that did not run is not a pass.")
    if result.returncode != 0:
        tail = "\n".join((result.stdout or result.stderr).strip().splitlines()[-15:])
        log("BLOCK", HOOK, "commit-check", " ".join(check), tail[:300])
        block(f"Commit check `{' '.join(check)}` failed (exit {result.returncode}):\n{tail}\n\n"
              "Fix the code (split the function / flatten the nesting) and commit again.")


# ---------- entry ----------

def on_tool(event: dict) -> None:
    tool = event.get("tool_name")
    if tool in FILE_TOOLS:
        guard_file_tool(event)
        return
    if tool not in {"Bash", "PowerShell"}:
        return
    command = bash_command(event.get("tool_input", {}))
    cwd = Path(event.get("cwd") or ".")
    prefix = CD_PREFIX.match(command)
    bare_name = False
    shell_mismatch = False
    if prefix:
        raw = prefix.group(1)
        shell_mismatch = (not prefix.group(0).rstrip().endswith("&&")
                          or (tool == "Bash" and raw[:1] not in "'\"" and "\\" in raw)
                          or (tool == "PowerShell" and (re.match(r"^['\"]?/[a-zA-Z]/", raw) is not None
                                                        or re.search(r"[\[\]]", raw) is not None)))
        target = windows_path(prefix.group(1))
        # bash looks a bare relative name up in CDPATH first (review 18): only absolute or `.`-led.
        bare_name = not target.is_absolute() and not prefix.group(1).strip("'" + '"').startswith(".")
        cwd = target if target.is_absolute() else cwd / target
    if mentions_pr_create(command) and (
            (prefix and (bare_name or shell_mismatch or not cwd.is_dir()))
            or (not prefix and CHANGE_DIR.match(command))):
        # `cd ~/repo`, `cd $HOME/repo`, `cd -`: the shell goes elsewhere than the literal path,
        # so the PR would be measured in another repository or not at all (review 16).
        block("Before `gh pr create`, change directory with `cd <absolute path or ./relative path> &&`: "
              "`&&`, not `;` (a failed cd would run gh in the old folder); a Windows path in quotes under "
              "Bash, no /c/ paths under PowerShell; no ~, $, %, `, `cd -` or a bare name (CDPATH).")
    commit_gate(command, cwd)  # resolves its own target repo (`git -C other commit`)
    root = repo_root(cwd)
    if mentions_pr_create(command):
        try:
            top = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"], capture_output=True,
                                 text=True, timeout=60, stdin=subprocess.DEVNULL, env=count_env())
        except (OSError, subprocess.SubprocessError) as err:
            block(f"`gh pr create`: the repository could not be resolved ({type(err).__name__}).")
        if not top.returncode and top.stdout.strip():
            root = Path(top.stdout.strip()).resolve()
    try:
        policy = load_policy(root)
    except ValueError as err:
        if mentions_pr_create(command):
            block(f"`gh pr create`: {POLICY.as_posix()} does not parse ({err}); fix it before opening a PR.")
        raise
    if mentions_pr_create(command):
        policy = origin_policy(root) or policy
    if policy is None:
        if creates_or_reopens_pr(command):
            target_policy_gate(command, root)
        return
    try:
        pr_gate(command, root, policy)
    except Exception as err:  # noqa: BLE001 - an unchecked PR must not pass (review 6)
        log("BLOCK", HOOK, "pr-create", "error", type(err).__name__, str(err)[:200])
        block(f"`gh pr create` could not be checked ({type(err).__name__}): open the PR again "
              "as its own command from a full clone of origin.")
    widget_test_gate(command, cwd, root, policy)
    guard_owner_commands(event, command, root)
    guard_command_writes(event, command, cwd, root, policy)


def main() -> None:
    event = read_event()
    try:
        if event.get("hook_event_name") == "UserPromptSubmit":
            on_prompt(event)
        else:
            on_tool(event)
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        log("ERROR", HOOK, "fail-open", type(err).__name__, str(err)[:300])
    allow()


if __name__ == "__main__":
    main()
